"""prd/96 phases 1–3 — ``GET /api/query/catalog`` and ``POST /api/query``.

Run against the real ASGI app with temp tenants (no running server, no
``data/``). Pinned:

* S1 aggregates and S2 quantiles by person/repo/state, with the registry
  defaults echoed;
* completed vs open cohorts (``censored`` labelled);
* window kinds (created/overlapped/closed_in/sampled) anchored at the snapshot;
* filters (eq/in/range/exists), boolean ``required`` and the S8 absence
  predicates (their definitions live in ``tests/test_query_absence.py``);
* ``min_n`` suppression (first 3 kept, the rest counted), ordering/tie-break,
  ``limit``;
* series buckets, gaps, partial flags, the 60-point cap and whole-or-refused
  budgets;
* byte trimming by tail rows only;
* determinism, error codes and ``valid``;
* tenant boundary, same-origin, busy, cache version and observability;
* point/compare execute (phase 3/4); S9 still ``not_implemented`` with its phase.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock
from urllib.parse import urlencode

from analysis import query_registry
from server import app as app_module
from server import rust_compute
from tests.support import court_fixture
from server import query_layer
from tests.query_support import AS_OF, REPO, T0, Fixture

HOST = b"127.0.0.1:8766"
JSON = [(b"content-type", b"application/json")]


def demo_fixture(repo: str = REPO) -> Fixture:
    fx = Fixture()
    for index, wait in enumerate((10, 20, 30, 40, 50), start=1):
        opened = T0 + timedelta(days=index - 1)
        fx.pr(index, "AaAa", opened, state="merged",
              closed=opened + timedelta(days=4), tickets=(f"DEMO-{index}",),
              repo=repo)
        fx.review_comment(index, "RrRr", wait)
        fx.event(index, "pr_pushed", "AaAa", wait + 6, push_class="content")
    # one open PR still pending on the reviewer (open/censored cohort)
    fx.pr(90, "CcCc", AS_OF - timedelta(days=3), tickets=("DEMO-90",), repo=repo)
    fx.event(90, "reviewer_changed", "CcCc", 2, people=("RrRr",), change="added")
    # one merged PR whose reviewer never answered: required=false (unrequired)
    fx.pr(91, "DdDd", T0, state="merged", closed=T0 + timedelta(days=2),
          tickets=("DEMO-91",), repo=repo)
    fx.event(91, "reviewer_changed", "DdDd", 0, people=("RrRr",), change="added")
    # four single-episode reviewers for the suppression cohort
    for index, person in enumerate(("EeEe", "FfFf", "GgGg", "HhHh"), start=30):
        fx.pr(index, "AaAa", T0, state="merged", closed=T0 + timedelta(days=3),
              tickets=(f"DEMO-{index}",), repo="DEMO/suppress")
        fx.review_comment(index, person, 4 + index)
    # created before the explicit window below, merged inside it: the two
    # window kinds select different populations
    fx.pr(98, "AaAa", datetime(2025, 12, 20, 9, 0), state="merged",
          closed=datetime(2026, 1, 3, 9, 0), tickets=("DEMO-98",), repo=repo)
    for index in (1, 2, 3):
        created = T0 + timedelta(days=index)
        fx.story(f"DEMO-{index}", created, done=created + timedelta(days=3),
                 epic="DEMO-100",
                 events=[(created + timedelta(hours=8), "status_changed",
                          "in_review", "AaAa")])
    fx.story("DEMO-4", T0 + timedelta(days=4), epic="DEMO-100",
             events=[(T0 + timedelta(days=5), "status_changed", "in_review", "AaAa")])
    fx.epic("DEMO-100")
    return fx


def tie_fixture() -> Fixture:
    fx = Fixture()
    number = 1
    for repo in ("DEMO/aaa", "DEMO/zzz"):
        for wait in (10, 20, 30, 40, 50):
            fx.pr(number, "AaAa", T0, state="merged", closed=T0 + timedelta(days=4),
                  tickets=(f"DEMO-{number}",), repo=repo)
            fx.review_comment(number, "RrRr", wait)
            number += 1
    return fx


def other_fixture() -> Fixture:
    fx = Fixture()
    for number in (1, 2):
        fx.pr(number, "ZzZz", T0, state="merged", closed=T0 + timedelta(days=2),
              tickets=(f"DEMO-{number}",), repo="DEMO/other")
        fx.review_comment(number, "YyYy", 12)
    return fx


class Reply:
    def __init__(self, status: int, headers: dict, body: bytes):
        self.status = status
        self.headers = headers
        self.body = body

    def json(self):
        return json.loads(self.body.decode())

    @property
    def text(self):
        return self.body.decode(errors="replace")


async def _call_asgi(path: str, *, method: str = "GET", query: str = "",
                     body: bytes = b"", headers=None) -> Reply:
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "method": method, "scheme": "http", "path": path,
        "raw_path": path.encode(), "query_string": query.encode(),
        "root_path": "", "headers": [(b"host", HOST), *(headers or [])],
        "client": ("127.0.0.1", 4321), "server": ("127.0.0.1", 8766),
    }
    sent: list[dict] = []

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message):
        sent.append(message)

    await app_module.app(scope, receive, send)
    start = next(m for m in sent if m["type"] == "http.response.start")
    payload = b"".join(m.get("body", b"") for m in sent
                       if m["type"] == "http.response.body")
    return Reply(
        start["status"],
        {k.decode().lower(): v.decode() for k, v in start["headers"]},
        payload,
    )


def call(path: str, **kwargs) -> Reply:
    return asyncio.run(_call_asgi(path, **kwargs))


class ApiCase(unittest.TestCase):
    stores: dict[str, Fixture] = {}

    def build(self) -> dict[str, Fixture]:
        pronly = Fixture()
        pronly.pr(1, "AaAa", T0, state="merged", closed=T0 + timedelta(days=2),
                  tickets=("DEMO-1",))
        return {"demo": demo_fixture(), "other": other_fixture(),
                "tie": tie_fixture(), "pronly": pronly}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        for name, fixture in self.build().items():
            fixture.write(self.root / f"{name}.duckdb")
        self.patches = [
            mock.patch.object(app_module, "TENANTS_DIR", self.root),
            mock.patch.object(app_module, "DEFAULT_TENANT", ""),
            mock.patch.object(app_module, "LOG", False),
            # no calendar: a business hour is one elapsed hour, so the hand
            # numbers in this file are exact
            mock.patch.object(app_module, "CALENDAR_CONFIG",
                              self.root / "missing-calendar.yaml"),
            # the extension reads its own config dict; keep the two in sync
            mock.patch.dict(rust_compute._CONFIG, {
                "calendar": self.root / "missing-calendar.yaml",
                "data_dir": self.root,
                "service_root": app_module.REPO_ROOT,
            }),
        ]
        for patch in self.patches:
            patch.start()
        app_module._query_result_cache.clear()
        app_module._query_bundle_cache.clear()

    def tearDown(self):
        for patch in reversed(self.patches):
            patch.stop()
        app_module._query_result_cache.clear()
        app_module._query_bundle_cache.clear()
        self.tmp.cleanup()

    # -- helpers ------------------------------------------------------------ #
    def get(self, section="index", name=None, tenant="demo", **extra) -> Reply:
        params = {"section": section}
        if name:
            params["name"] = name
        if tenant:
            params["tenant"] = tenant
        params.update(extra)
        return call("/api/query/catalog", query=urlencode(params))

    def post(self, document, tenant="demo", headers=None) -> Reply:
        query = urlencode({"tenant": tenant}) if tenant else ""
        return call(
            "/api/query", method="POST", query=query,
            body=json.dumps(document).encode(),
            headers=headers if headers is not None else JSON,
        )

    def agg(self, metrics, *, tenant="demo", **extra):
        document = {"shape": "aggregate", "metrics": metrics,
                    "window": {"days": 3650}}
        document.update(extra)
        return self.post(document, tenant=tenant)

    def series(self, metrics, *, bucket="week", days=90, tenant="demo", **extra):
        document = {"shape": "series", "metrics": metrics,
                    "window": {"days": days}, "bucket": bucket}
        document.update(extra)
        return self.post(document, tenant=tenant)


# --------------------------------------------------------------------------- #
# catalog
# --------------------------------------------------------------------------- #
class CatalogTests(ApiCase):
    def test_index_metric_dimensions_and_shapes(self):
        index = self.get()
        self.assertEqual(index.status, 200)
        body = index.json()
        self.assertTrue(body["ok"])
        self.assertEqual(len(body["metrics"]), 10)
        # prd/102 §1: the holder point gained `direction` (default owes), so the
        # wire document version moved to 2. The five shapes and keys did not.
        self.assertEqual(body["document_version"], 2)
        self.assertEqual(body["tenant"], "demo")
        self.assertLessEqual(len(index.body), 4096)
        self.assertEqual(index.headers.get("x-tenant"), "demo")

        metric = self.get("metric", "review_wait").json()
        self.assertEqual(metric["metric"]["name"], "review_wait")
        self.assertEqual(metric["metric"]["cohorts"], ["completed", "open"])
        # QA 2026-12-22: the quantile estimator, stated where a caller reads an
        # aggregate. `p50` is nearest-rank (the lower middle for an even n) and a
        # page's `median` is the midpoint of the two, so the two can differ by one
        # sample; a model comparing them is told so here.
        quantiles = metric["metric"]["quantiles"]
        # round 3: the names are the metric's own, never the whole vocabulary —
        # no metric declares p95, so it cannot sit beside an aggs list that
        # refuses it (listed but unanswerable)
        self.assertEqual(quantiles["names"],
                         [name for name in ("p50", "p75", "p85", "p90", "p95")
                          if name in metric["metric"]["aggs"]])
        self.assertNotIn("p95", quantiles["names"])
        self.assertIn("nearest-rank", quantiles["estimator"])
        self.assertIn("lower middle", quantiles["p50_note"])
        self.assertIn("median", quantiles["p50_note"])
        # the note travels with every metric that can answer a quantile, and
        # with none that cannot
        for name in ("cycle", "review_wait", "segment_hours"):
            self.assertIn("quantiles", self.get("metric", name).json()["metric"], name)
        self.assertNotIn("quantiles", self.get("metric", "story_count").json()["metric"])
        self.assertLessEqual(len(self.get("metric", "review_wait").body), 4096)

        dims = self.get("dimensions").json()["dimensions"]
        names = {row["name"] for row in dims}
        self.assertIn("epic", names)
        self.assertIn("has_target", names)
        self.assertLessEqual(len(self.get("dimensions").body), 4096)

        shapes = self.get("shapes").json()
        self.assertEqual(len(shapes["shapes"]), 5)
        self.assertEqual(len(shapes["capabilities"]), 4)

    def test_entity_values_and_annotations(self):
        for entity in ("pr", "story", "thread", "worklog", "sprint", "epic",
                       "handover"):
            reply = self.get("entity", entity)
            self.assertEqual(reply.status, 200, entity)
            body = reply.json()
            self.assertEqual(body["section"], "entity")
            self.assertEqual(body["entity"], entity)
            self.assertTrue(body["fields"])
            self.assertLessEqual(len(reply.body), 4096, entity)
        unknown = self.get("entity", "no_such_entity")
        self.assertEqual(unknown.status, 400)
        self.assertEqual(unknown.json()["code"], "invalid_document")
        self.assertIn("pr", unknown.json()["valid"])

        people = self.get("values", "person")
        self.assertEqual(people.status, 200)
        self.assertIsInstance(people.json()["values"], list)
        self.assertLessEqual(len(people.body), 4096)
        sprints = self.get("values", "sprint")
        self.assertEqual(sprints.status, 200)
        for sprint in sprints.json()["values"]:
            self.assertIn("start", sprint)
            self.assertIn("end", sprint)
        self.assertLessEqual(len(sprints.body), 4096)

        # phase 4: the annotation catalogue reads the store; with none it says
        # so explicitly instead of pretending a fake empty list is a fact
        listed = self.get("annotations")
        self.assertEqual(listed.status, 200)
        self.assertTrue(listed.json()["ok"])
        self.assertEqual(listed.json()["annotations"], [])
        self.assertEqual(listed.json()["total"], 0)
        self.assertIn("no annotations", listed.json()["reason"])
        values = self.get("values", "annotation")
        self.assertEqual(values.status, 200)
        self.assertEqual(values.json()["values"], [])
        self.assertLessEqual(len(listed.body), 4096)
        self.assertLessEqual(len(values.body), 4096)

    def test_unknown_metric_and_section(self):
        reply = self.get("metric", "nope")
        self.assertEqual(reply.status, 400)
        self.assertEqual(reply.json()["code"], "unknown_metric")
        self.assertIn("valid", reply.json())
        bad = self.get("nonsense")
        self.assertEqual(bad.status, 400)
        self.assertIn("valid", bad.json())

    def test_unknown_tenant_is_404_and_default_is_flagged(self):
        self.assertEqual(self.get(tenant="missing").status, 404)
        reply = call("/api/query/catalog", query="section=index")
        body = reply.json()
        self.assertEqual(body["tenant_source"], "default")
        self.assertTrue(body["caveats"])


# --------------------------------------------------------------------------- #
# S1 / S2 — aggregate and quantiles
# --------------------------------------------------------------------------- #
class AggregateTests(ApiCase):
    def test_group_by_repo_count_mean_and_quantiles(self):
        reply = self.agg(
            [{"name": "review_wait", "aggs": ["count", "mean", "p50", "p75", "p85"]}],
            group_by=[{"dim": "repo"}],
        )
        self.assertEqual(reply.status, 200)
        body = reply.json()
        block = body["blocks"][0]
        self.assertEqual(block["cohort"], "completed")
        self.assertEqual(block["window_kind"], "overlapped")
        self.assertEqual(block["columns"], ["repo", "n", "mean", "p50", "p75", "p85"])
        row = next(row for row in block["rows"] if row["repo"] == REPO)
        self.assertEqual(row["n"], 5)
        self.assertEqual(row["mean"], 30.0)
        self.assertEqual(row["p50"], 30.0)
        self.assertEqual(row["p75"], 40.0)
        self.assertEqual(row["p85"], 50.0)

    def test_group_by_person_and_state(self):
        person = self.agg(
            [{"name": "review_wait", "aggs": ["count"]}],
            group_by=[{"dim": "person"}],
        ).json()["blocks"][0]
        # exact counts are never suppressed, so every person is a real row
        by_person = {row["person"]: row["n"] for row in person["rows"]}
        self.assertEqual(by_person["RrRr"], 5)
        self.assertEqual(by_person["EeEe"], 1)
        state = self.agg(
            [{"name": "first_review", "aggs": ["count"]}],
            group_by=[{"dim": "state"}],
        ).json()["blocks"][0]
        merged = next(row for row in state["rows"] if row["state"] == "merged")
        self.assertEqual(merged["n"], 9)

    def test_open_cohort_is_censored(self):
        body = self.agg(
            [{"name": "review_wait", "cohort": "open", "aggs": ["count", "mean"]}],
        ).json()
        block = body["blocks"][0]
        self.assertEqual(block["cohort"], "open")
        self.assertTrue(block["censored"])
        self.assertEqual(block["rows"][0]["n"], 1)

    def test_exact_aggregates_survive_the_floor(self):
        body = self.agg(
            [{"name": "wip", "cohort": "snapshot",
              "aggs": ["count", "mean", "p50", "last"]}],
        ).json()["blocks"][0]
        row = body["rows"][0]
        self.assertEqual(row["n"], 1)
        self.assertIsNotNone(row["last"])
        self.assertIsNone(row["mean"])
        self.assertIsNone(row["p50"])
        self.assertTrue(row.get("suppressed"))

    def test_count_distinct_and_sum(self):
        distinct = self.agg(
            [{"name": "review_wait", "aggs": ["count_distinct"]}],
        ).json()["blocks"][0]["rows"][0]
        self.assertEqual(distinct["n"], 9)
        self.assertEqual(distinct["count_distinct"], 9)
        throughput = self.agg(
            [{"name": "throughput", "aggs": ["count", "sum"]}],
        ).json()["blocks"][0]["rows"][0]
        self.assertEqual(throughput["n"], throughput["sum"])

    def test_unknown_metric_aggregate_and_dimension_errors(self):
        unknown = self.post({
            "shape": "aggregate", "metrics": [{"name": "nope"}],
            "window": {"days": 28},
        }).json()
        self.assertEqual(unknown["code"], "unknown_metric")
        self.assertIn("review_wait", unknown["valid"])
        agg = self.post({
            "shape": "aggregate",
            "metrics": [{"name": "review_wait", "aggs": ["p99"]}],
            "window": {"days": 28},
        }).json()
        self.assertEqual(agg["code"], "unknown_aggregate")
        self.assertEqual(agg["path"], "metrics[0].aggs[0]")
        self.assertEqual(agg["valid"], query_registry.METRICS["review_wait"]["aggs"])
        dim = self.agg([{"name": "review_wait"}],
                       group_by=[{"dim": "no_such_dim"}]).json()
        self.assertEqual(dim["code"], "unknown_dimension")
        self.assertIn("valid", dim)

    def test_defaults_are_echoed_not_computed_by_the_client(self):
        body = self.agg([{"name": "cycle"}]).json()
        block = body["blocks"][0]
        self.assertEqual(block["window_kind"], "created")
        self.assertIn("n", block["columns"])
        self.assertEqual(block["columns"], ["n", "mean", "p50", "p85"])

    def test_errors_are_bounded_and_carry_a_path(self):
        reply = self.post({
            "shape": "aggregate", "metrics": [{"name": "review_wait"}],
            "window": {"days": 0},
        })
        self.assertEqual(reply.status, 400)
        body = reply.json()
        self.assertFalse(body["ok"])
        self.assertEqual(body["code"], "bad_window")
        self.assertEqual(body["path"], "window.days")
        self.assertLessEqual(len(body.get("valid", [])), 20)


class WindowTests(ApiCase):
    def test_snapshot_anchor_and_explicit_window(self):
        body = self.agg([{"name": "review_wait"}]).json()
        self.assertEqual(body["window"]["end"], body["as_of"])
        self.assertEqual(body["window"]["label"], "3650 days")
        explicit = self.post({
            "shape": "aggregate", "metrics": [{"name": "review_wait"}],
            "window": {"start": "2026-01-01T00:00:00Z",
                       "end": "2026-02-01T00:00:00Z"},
        }).json()
        self.assertEqual(explicit["window"]["start"], "2026-01-01T00:00:00Z")
        self.assertNotIn("days", explicit["window"])

    def test_created_versus_closed_in(self):
        # PR 1 was created at T0 (2026-01-05) and merged four days later; a
        # 28-day window ending at the snapshot excludes its creation and
        # includes its close only if both are aligned, so compare the two
        # kinds on the same window.
        window = {"start": "2026-01-01T00:00:00Z", "end": "2026-01-10T00:00:00Z"}
        created = self.post({
            "shape": "aggregate",
            "metrics": [{"name": "cycle", "cohort": "completed",
                         "window_kind": "created", "aggs": ["count"]}],
            "window": window, "filters": {"pr": {"eq": "DEMO/widget#98"}},
        }).json()["blocks"][0]["rows"][0]["n"]
        closed = self.post({
            "shape": "aggregate",
            "metrics": [{"name": "cycle", "cohort": "completed",
                         "window_kind": "closed_in", "aggs": ["count"]}],
            "window": window, "filters": {"pr": {"eq": "DEMO/widget#98"}},
        }).json()["blocks"][0]["rows"][0]["n"]
        self.assertEqual(created, 0)
        self.assertEqual(closed, 1)

    def test_overlapped_discloses_straddlers(self):
        body = self.post({
            "shape": "aggregate",
            "metrics": [{"name": "review_wait", "aggs": ["count"]}],
            "window": {"start": "2026-01-07T00:00:00Z",
                       "end": "2026-01-08T00:00:00Z"},
        }).json()["blocks"][0]
        self.assertEqual(body["window_kind"], "overlapped")
        self.assertIn("straddling_n", body)
        self.assertGreaterEqual(body["straddling_n"], 1)

    def test_sampled_window_uses_the_snapshot(self):
        body = self.agg([{"name": "in_flight_age", "aggs": ["count", "p50"]}]).json()
        block = body["blocks"][0]
        self.assertEqual(block["window_kind"], "sampled")
        self.assertEqual(block["rows"][0]["n"], 1)
        self.assertEqual(body["as_of"], body["window"]["end"])

    def test_bad_windows(self):
        for window in ({"days": 0}, {"days": 3651},
                       {"start": "2026-02-01T00:00:00Z",
                        "end": "2026-01-01T00:00:00Z"},
                       {"start": "2026-01-01T00:00:00Z",
                        "end": "2027-01-01T00:00:00Z"}):
            reply = self.post({
                "shape": "aggregate", "metrics": [{"name": "review_wait"}],
                "window": window,
            })
            self.assertEqual(reply.status, 400, window)
            self.assertEqual(reply.json()["code"], "bad_window", window)


# --------------------------------------------------------------------------- #
# filters
# --------------------------------------------------------------------------- #
class FilterTests(ApiCase):
    def test_eq_and_in(self):
        eq = self.agg(
            [{"name": "review_wait", "aggs": ["count"]}],
            filters={"person": {"eq": "RrRr"}},
        ).json()["blocks"][0]["rows"][0]["n"]
        self.assertEqual(eq, 5)
        members = self.agg(
            [{"name": "review_wait", "aggs": ["count"]}],
            group_by=[{"dim": "person"}],
            filters={"person": {"in": ["RrRr", "EeEe"]}},
        ).json()["blocks"][0]["rows"]
        self.assertEqual({row["person"] for row in members}, {"RrRr", "EeEe"})

    def test_boolean_required(self):
        # PR 91's reviewer was still pending at merge: required=false
        rows = self.agg(
            [{"name": "review_wait", "aggs": ["count"]}],
            filters={"required": {"eq": False}},
        ).json()["blocks"][0]["rows"][0]
        self.assertEqual(rows["n"], 1)
        # the default filter excludes it from an unfiltered query
        default = self.agg(
            [{"name": "review_wait", "aggs": ["count"]}],
            filters={"repo": {"eq": REPO}},
        ).json()["blocks"][0]["rows"][0]
        self.assertEqual(default["n"], 5)

    def test_exists_and_range_are_typed(self):
        exists = self.agg(
            [{"name": "review_wait", "aggs": ["count"]}],
            filters={"ticket": {"exists": True}},
        ).json()["blocks"][0]["rows"][0]
        self.assertEqual(exists["n"], 9)
        # a range over a non-numeric dimension matches nothing rather than
        # silently ignoring the bound
        ranged = self.agg(
            [{"name": "review_wait", "aggs": ["count"]}],
            filters={"person": {"range": {"gte": 1}}},
        ).json()["blocks"][0]["rows"][0]
        self.assertEqual(ranged["n"], 0)
        bad = self.agg(
            [{"name": "review_wait"}],
            filters={"person": {"range": {"gte": "one"}}},
        ).json()
        self.assertEqual(bad["code"], "bad_filter")

    def test_absence_predicates_filter_on_page_facts(self):
        # every demo story is named by a PR (`has_pr` true); false is an exact
        # zero on a store that has PRs, not a refused predicate
        present = self.agg(
            [{"name": "story_count", "cohort": "all", "aggs": ["count"]}],
            filters={"has_pr": {"eq": True}},
        ).json()["blocks"][0]["rows"][0]
        self.assertEqual(present["n"], 4)
        absent = self.agg(
            [{"name": "story_count", "cohort": "all", "aggs": ["count"]}],
            filters={"has_pr": {"eq": False}},
        ).json()["blocks"][0]["rows"][0]
        self.assertEqual(absent["n"], 0)
        not_boolean = self.agg(
            [{"name": "story_count", "cohort": "all"}],
            filters={"has_pr": {"eq": "yes"}},
        ).json()
        self.assertEqual(not_boolean["code"], "bad_filter")

    def test_filter_on_a_dimension_the_metric_lacks(self):
        reply = self.agg(
            [{"name": "cycle"}], filters={"required": {"eq": True}},
        )
        self.assertEqual(reply.status, 400)
        self.assertEqual(reply.json()["code"], "bad_filter")


# --------------------------------------------------------------------------- #
# min_n, ordering, limit
# --------------------------------------------------------------------------- #
class RowPolicyTests(ApiCase):
    def test_min_n_keeps_the_first_three_suppressed_and_counts_the_rest(self):
        body = self.agg(
            [{"name": "review_wait", "aggs": ["count", "mean", "p50"]}],
            group_by=[{"dim": "person"}], order_by=["n"],
        ).json()["blocks"][0]
        self.assertEqual(body["rows_total"], 5)
        self.assertEqual(body["rows"][0]["person"], "RrRr")
        self.assertNotIn("suppressed", body["rows"][0])
        suppressed = [row for row in body["rows"] if row.get("suppressed")]
        self.assertEqual(len(suppressed), 3)
        self.assertEqual(body["suppressed_omitted"], 1)
        for row in suppressed:
            self.assertIsNone(row["mean"])
            self.assertIsNone(row["p50"])
            self.assertIn("below min_n", row["reason"])
            self.assertEqual(row["n"], 1)

    def test_order_by_and_group_key_tie_break(self):
        body = self.post({
            "shape": "aggregate",
            "metrics": [{"name": "review_wait", "aggs": ["count", "p50"]}],
            "window": {"days": 3650},
            "group_by": [{"dim": "repo"}],
            "order_by": ["p50"],
        }, tenant="tie").json()["blocks"][0]
        self.assertEqual([row["repo"] for row in body["rows"]],
                         ["DEMO/aaa", "DEMO/zzz"])
        reversed_body = self.post({
            "shape": "aggregate",
            "metrics": [{"name": "review_wait", "aggs": ["count", "p50"]}],
            "window": {"days": 3650},
            "group_by": [{"dim": "repo"}],
            "order_by": ["repo"],
        }, tenant="tie").json()["blocks"][0]
        self.assertEqual([row["repo"] for row in reversed_body["rows"]],
                         ["DEMO/aaa", "DEMO/zzz"])

    def test_limit_and_truncated(self):
        body = self.agg(
            [{"name": "review_wait", "aggs": ["count"]}],
            group_by=[{"dim": "person"}], limit=2,
        ).json()["blocks"][0]
        self.assertEqual(body["rows_returned"], 2)
        self.assertEqual(body["rows_total"], 5)
        self.assertTrue(body["truncated"])

    def test_order_by_an_unreturned_column_is_rejected(self):
        body = self.agg(
            [{"name": "review_wait", "aggs": ["count"]}],
            group_by=[{"dim": "person"}], order_by=["p99"],
        ).json()
        self.assertEqual(body["code"], "invalid_document")
        self.assertEqual(body["path"], "order_by[0]")


# --------------------------------------------------------------------------- #
# S3 — series
# --------------------------------------------------------------------------- #
class SeriesTests(ApiCase):
    def test_series_buckets_are_chronological_and_partial(self):
        body = self.series(
            [{"name": "review_wait", "aggs": ["count", "p50", "p85"]}],
            bucket="week", days=90,
        ).json()
        block = body["blocks"][0]
        self.assertEqual(block["bucket"], "week")
        self.assertEqual(block["gap"], "null")
        self.assertIn("partial_first", block)
        self.assertIsInstance(block["partial_last"], bool)
        points = block["series"][0]["points"]
        self.assertEqual(points, sorted(points, key=lambda point: point["start"]))
        self.assertLessEqual(len(points), 60)
        # a week with no review episode is a null point, not an omitted one
        self.assertTrue(any(point["n"] == 0 for point in points))

    def test_gap_policies(self):
        dropped = self.series(
            [{"name": "review_wait", "aggs": ["count", "p50"]}],
            bucket="week", days=90, gap="drop",
        ).json()["blocks"][0]["series"][0]["points"]
        self.assertFalse(any(point["n"] == 0 for point in dropped))
        zeroed = self.series(
            [{"name": "review_wait", "aggs": ["count", "p50"]}],
            bucket="week", days=90, gap="zero",
        ).json()["blocks"][0]["series"][0]["points"]
        empty = [point for point in zeroed if point["n"] == 0]
        self.assertTrue(empty)
        self.assertTrue(all(point["p50"] == 0.0 for point in empty))

    def test_sixty_point_budget_names_a_coarser_bucket(self):
        reply = self.series(
            [{"name": "review_wait", "aggs": ["count"]}],
            bucket="day", days=90,
        )
        self.assertEqual(reply.status, 400)
        body = reply.json()
        self.assertEqual(body["code"], "budget")
        self.assertIn("week", body.get("valid", []))
        month = self.series(
            [{"name": "review_wait", "aggs": ["count"]}],
            bucket="month", days=3650,
        )
        self.assertEqual(month.json()["code"], "budget")

    def test_sixty_points_fit_and_sixty_one_do_not(self):
        # the cap is on the bucket count, before the byte budget (§7.3/§9.7)
        court = type("Court", (), {"snapshot": AS_OF})()
        window = query_layer.Window(
            start=AS_OF - timedelta(days=59), end=AS_OF, days=59, label="59 days",
        )
        self.assertEqual(len(query_layer._buckets(window, "day", court, None)), 60)
        over_window = query_layer.Window(
            start=AS_OF - timedelta(days=60), end=AS_OF, days=60, label="60 days",
        )
        buckets = query_layer._buckets(over_window, "day", court, None)
        self.assertEqual(len(buckets), 61)
        with self.assertRaises(query_layer.QueryError) as caught:
            raise query_layer._budget_points("day", len(buckets))
        self.assertEqual(caught.exception.code, "budget")
        self.assertIn("week", caught.exception.valid)

    def test_series_with_a_group(self):
        body = self.series(
            [{"name": "review_wait", "aggs": ["count"]}],
            bucket="week", days=90, group_by=[{"dim": "repo"}],
            limit=5,
        ).json()["blocks"][0]
        groups = [row["group"] for row in body["series"]]
        self.assertIn({"repo": REPO}, groups)

    def test_series_byte_budget_is_refused_not_trimmed(self):
        # Many groups × 60 points cannot fit; the server names the budget
        # rather than returning a partial series.
        reply = self.series(
            [{"name": "review_wait", "aggs": ["count", "p50", "p85"]}],
            bucket="day", days=59, group_by=[{"dim": "repo"}],
        )
        self.assertEqual(reply.status, 400)
        self.assertEqual(reply.json()["code"], "budget")


# --------------------------------------------------------------------------- #
# budget, determinism, errors
# --------------------------------------------------------------------------- #
class BudgetTests(ApiCase):
    def test_trim_drops_only_tail_rows(self):
        envelope = {
            "ok": True, "shape": "aggregate", "tenant": "demo",
            "blocks": [{
                "metric": "review_wait", "shape": "aggregate",
                "rows_total": 40, "rows_returned": 40, "truncated": False,
                "rows": [
                    {"person": f"PERSON-{index:02d}", "n": 5,
                     "mean": 1.25, "p50": 1.0, "p85": 2.0}
                    for index in range(40)
                ],
            }],
        }
        query_layer.trim_to_budget(envelope, 400)
        block = envelope["blocks"][0]
        self.assertEqual(block["rows"][0], {
            "person": "PERSON-00", "n": 5, "mean": 1.25, "p50": 1.0, "p85": 2.0,
        })
        self.assertTrue(block["truncated"])
        self.assertTrue(envelope["truncated"])
        self.assertLessEqual(query_layer.json_bytes(envelope), 400)

    def test_endpoint_keeps_the_wire_cap(self):
        body = self.agg(
            [{"name": "review_wait", "aggs": ["count", "mean", "p50", "p85"]}],
            group_by=[{"dim": "person"}, {"dim": "state"}], limit=25,
        )
        self.assertEqual(body.status, 200)
        self.assertLessEqual(body.json()["bytes"], query_layer.WIRE_BYTES)
        self.assertLessEqual(len(body.body), query_layer.WIRE_BYTES)

    def test_the_point_cap_is_sixty_positions(self):
        """The series cap is a number the plugin's describe quotes.

        The folded-axis tests already prove the *behaviour* (a 31-position fold
        is never refused, a 91-position day series is); what they pin is the
        sentence, which any cap re-derives. The number itself is the contract.
        """
        self.assertEqual(query_layer.MAX_POINTS, 60,
                         "the series cap the registry documents")

        # one over the cap is refused for its *points*, before any wire check
        sixty_one = self.series([{"name": "review_wait", "aggs": ["count"]}],
                                bucket="month", days=3650)
        self.assertEqual(sixty_one.status, 400, sixty_one.body)
        error = sixty_one.json()
        self.assertEqual(error["code"], "budget")
        self.assertIn("point", error["error"])
        self.assertNotIn("wire", error["error"])

    def test_a_rows_page_is_capped_at_twenty_five(self):
        """MAX_LIMIT is a page size a model pays for: 25 fits, 26 is refused."""
        self.assertEqual(query_layer.MAX_LIMIT, 25)
        document = {
            "shape": "rows", "entity": "pr",
            "fields": ["pr", "age_hours"], "limit": 26,
        }
        refused = self.post(document)
        self.assertEqual(refused.status, 400, refused.body)
        self.assertEqual(refused.json()["path"], "limit")

        document["limit"] = 25
        allowed = self.post(document)
        self.assertEqual(allowed.status, 200, allowed.body)

    def test_a_series_over_the_wire_cap_is_refused_whole(self):
        """§7.3: a series is returned whole or refused, never silently cut."""
        points = [
            {"at": f"2026-01-{index + 1:02d}T00:00:00Z", "n": index,
             "value": index * 1.5, "label": "day " + "x" * 60}
            for index in range(40)
        ]
        envelope = {
            "ok": True, "shape": "series", "tenant": "demo",
            "blocks": [{"metric": "review_wait", "shape": "series",
                        "series": [{"group": {}, "points": points}]}],
        }
        self.assertGreater(query_layer.json_bytes(envelope), query_layer.WIRE_BYTES)
        with self.assertRaises(query_layer.QueryError) as caught:
            query_layer.trim_to_budget(envelope)
        self.assertEqual(caught.exception.code, "budget")
        self.assertEqual(query_layer.WIRE_BYTES, 3584,
                         "the cap the plugin's own 8 KB budget mirrors")

    def test_the_wire_budget_reserves_room_for_the_envelope(self):
        """The reserve is what keeps the *final* payload inside the wire cap."""
        rows = [
            {"person": f"PERSON-{index:02d}", "n": 5, "mean": 1.25,
             "p50": 1.0, "p85": 2.0}
            for index in range(60)
        ]
        envelope = {
            "ok": True, "shape": "aggregate", "tenant": "demo",
            "blocks": [{"metric": "review_wait", "shape": "aggregate",
                        "rows_total": len(rows), "rows_returned": len(rows),
                        "truncated": False, "rows": rows}],
        }
        # exactly what the endpoint does before the app adds its own fields
        query_layer.trim_to_budget(
            envelope, query_layer.WIRE_BYTES - query_layer.ENVELOPE_RESERVE,
        )
        final = query_layer.finalize(
            envelope, query_id="0" * 16, server_ms=9999,
        )
        self.assertLessEqual(query_layer.json_bytes(final), query_layer.WIRE_BYTES)
        self.assertTrue(final.get("truncated"), "it had to trim to get there")

    def test_determinism_across_cache_and_cold_runs(self):
        document = {
            "shape": "aggregate",
            "metrics": [{"name": "review_wait", "aggs": ["count", "p50", "p85"]}],
            "window": {"days": 3650}, "group_by": [{"dim": "repo"}],
        }
        first = self.post(document).json()
        app_module._query_result_cache.clear()
        second = self.post(document).json()
        for payload in (first, second):
            for key in ("query_id", "server_ms", "bytes"):
                payload.pop(key, None)
        self.assertEqual(first, second)

    def test_the_cache_key_carries_how_the_tenant_was_chosen(self):
        """A defaulted answer must not be served to a caller who named one."""
        document = {
            "shape": "aggregate",
            "metrics": [{"name": "review_wait", "aggs": ["count"]}],
            "window": {"days": 28},
        }
        app_module._query_result_cache.clear()
        explicit = self.post(document, tenant="demo").json()
        self.assertEqual(explicit["tenant_source"], "request")
        self.assertFalse(any("defaulted" in caveat for caveat in explicit["caveats"]))

        # same document, no ?tenant= - the answer must be the defaulted one
        defaulted = self.post(document, tenant=None).json()
        self.assertEqual(defaulted["tenant_source"], "default")
        self.assertTrue(any("defaulted" in caveat for caveat in defaulted["caveats"]),
                        defaulted["caveats"])

    def test_result_cache_key_includes_catalog_version(self):
        key_one = app_module._query_cache_key(
            "demo", ("k",), {"shape": "aggregate"},
        )
        with mock.patch.object(query_layer.registry, "CATALOG_VERSION", "other"):
            key_two = app_module._query_cache_key(
                "demo", ("k",), {"shape": "aggregate"},
            )
        self.assertNotEqual(key_one, key_two)
        self.assertIn(query_registry.CATALOG_VERSION, key_one)

    def test_catalog_version_bumps_the_response_and_the_key(self):
        document = {"shape": "aggregate", "metrics": [{"name": "review_wait"}],
                    "window": {"days": 28}}
        first = self.post(document).json()
        with mock.patch.object(query_layer.registry, "CATALOG_VERSION", "test-2"):
            second = self.post(document).json()
        self.assertEqual(first["catalog_version"], query_registry.CATALOG_VERSION)
        self.assertEqual(second["catalog_version"], "test-2")
        self.assertNotEqual(first["query_id"], second["query_id"])

    def test_deadline_is_a_503_between_stages(self):
        con_doc = {"shape": "aggregate",
                   "metrics": [{"name": "review_wait"}],
                   "window": {"days": 28}}
        from ingest.store import connect
        con = connect(self.root / "demo.duckdb", read_only=True)
        try:
            court = court_fixture.load(con)
            data = court_fixture.load_jira(con, court)
        finally:
            con.close()
        with self.assertRaises(query_layer.QueryError) as caught:
            query_layer.execute(
                con_doc, court=court, data=data, snapshot=court.snapshot,
                tenant="demo", deadline=time.monotonic() - 1,
            )
        self.assertEqual(caught.exception.status, 503)
        self.assertEqual(caught.exception.code, "deadline_exceeded")


# --------------------------------------------------------------------------- #
# protocol, concurrency, tenancy, observability
# --------------------------------------------------------------------------- #
class ProtocolTests(ApiCase):
    def test_s9_reference_executes_and_share_needs_it(self):
        # S9 is available: a reference threshold is computed, not refused
        reference = self.agg(
            [{"name": "review_wait"}],
            reference={"metric": "review_wait", "quantile": 0.85},
        )
        self.assertEqual(reference.status, 200)
        body = reference.json()
        self.assertIn("reference", body)
        self.assertEqual(body["reference"]["quantile_name"], "p85")
        self.assertEqual(body["reference"]["population"], "previous")
        # a share without a reference has nothing to count over
        share = self.agg(
            [{"name": "review_wait", "aggs": ["count", "share_over"]}],
        )
        self.assertEqual(share.status, 400)
        self.assertEqual(share.json()["code"], "invalid_document")
        self.assertEqual(share.json()["path"], "reference")
        point = self.post({"shape": "point", "entity": "holder"})
        self.assertEqual(point.status, 200)
        compare = self.post({
            "shape": "compare", "metrics": [{"name": "review_wait"}],
            "window": {"days": 28}, "compare": {"mode": "previous"},
        })
        self.assertEqual(compare.status, 200)

    def test_a_fanout_on_a_single_valued_dimension_is_refused(self):
        explode = self.agg([{"name": "review_wait"}],
                           group_by=[{"dim": "repo", "fanout": "explode"}])
        self.assertEqual(explode.status, 400)
        self.assertEqual(explode.json()["code"], "fanout_not_allowed")
        primary = self.agg([{"name": "review_wait"}],
                           group_by=[{"dim": "repo", "fanout": "primary"}])
        self.assertEqual(primary.json()["code"], "fanout_not_allowed")

    def test_story_count_open_is_a_current_state_count_in_the_window(self):
        body = self.agg(
            [{"name": "story_count", "cohort": "open", "aggs": ["count"]}],
        ).json()["blocks"][0]
        self.assertEqual(body["rows"][0]["n"], 1)

    def test_version_and_closed_grammar(self):
        # prd/102 P3: the move to 2 is additive, so a saved v1 document still
        # answers — under the current grammar, which the response echoes.
        v1 = self.post({
            "shape": "aggregate", "metrics": [{"name": "review_wait"}],
            "window": {"days": 28}, "v": 1,
        })
        self.assertEqual(v1.status, 200, v1.body)
        self.assertEqual(v1.json()["document_version"], 2)
        version = self.post({
            "shape": "aggregate", "metrics": [{"name": "review_wait"}],
            "window": {"days": 28}, "v": 3,
        }).json()
        self.assertEqual(version["code"], "unknown_version")
        self.assertEqual(version["valid"], [1, 2])
        unknown = self.post({
            "shape": "aggregate", "metrics": [{"name": "review_wait"}],
            "window": {"days": 28}, "sql": "select 1",
        }).json()
        self.assertEqual(unknown["code"], "invalid_document")
        self.assertEqual(unknown["path"], "document")
        self.assertIn("shape", unknown["valid"])

    def test_cohort_not_allowed(self):
        body = self.agg([{"name": "throughput", "cohort": "open"}]).json()
        self.assertEqual(body["code"], "cohort_not_allowed")
        self.assertEqual(body["valid"], ["completed"])

    def test_same_origin_rules(self):
        document = {"shape": "aggregate", "metrics": [{"name": "review_wait"}],
                    "window": {"days": 28}}
        mismatched = self.post(
            document, headers=[(b"content-type", b"application/json"),
                               (b"origin", b"http://evil.example")],
        )
        self.assertEqual(mismatched.status, 403)
        self.assertEqual(mismatched.json()["code"], "bad_origin")
        matching = self.post(
            document, headers=[(b"content-type", b"application/json"),
                               (b"origin", b"http://127.0.0.1:8766")],
        )
        self.assertEqual(matching.status, 200)

    def test_busy_is_429(self):
        class Busy:
            def acquire(self, blocking=False):
                return False

            def release(self):
                raise AssertionError("release without acquire")

        with mock.patch.object(app_module, "_query_semaphore", Busy()):
            reply = self.post({"shape": "aggregate",
                               "metrics": [{"name": "review_wait"}],
                               "window": {"days": 28}})
        self.assertEqual(reply.status, 429)
        self.assertEqual(reply.json()["code"], "busy")
        self.assertIn("retry_after_ms", reply.json())

    def test_tenant_boundary_and_unknown_tenant(self):
        demo = self.agg([{"name": "review_wait", "aggs": ["count"]}]).json()
        other = self.agg([{"name": "review_wait", "aggs": ["count"]}],
                         tenant="other").json()
        self.assertEqual(demo["blocks"][0]["rows"][0]["n"], 9)
        self.assertEqual(other["blocks"][0]["rows"][0]["n"], 2)
        self.assertEqual(other["tenant"], "other")
        reply = self.agg([{"name": "review_wait"}], tenant="missing")
        self.assertEqual(reply.status, 404)

    def test_default_tenant_is_warned(self):
        reply = self.agg([{"name": "review_wait"}], tenant="")
        body = reply.json()
        self.assertEqual(body["tenant_source"], "default")
        self.assertTrue(body["caveats"])

    def test_one_log_line_and_no_filter_values(self):
        document = {
            "shape": "aggregate", "metrics": [{"name": "review_wait"}],
            "window": {"days": 28},
            "filters": {"person": {"eq": "SecretPerson"}},
        }
        stream = io.StringIO()
        with mock.patch.object(app_module, "LOG", True), \
                contextlib.redirect_stderr(stream):
            reply = self.post(document)
        self.assertEqual(reply.status, 200)
        text = stream.getvalue()
        self.assertIn("megaspeed: query", text)
        self.assertNotIn("SecretPerson", text)
        line = [row for row in text.splitlines() if "megaspeed: query" in row][0]
        payload = json.loads(line.split("megaspeed: query ", 1)[1])
        self.assertEqual(payload["shape"], "aggregate")
        self.assertEqual(payload["metrics"], ["review_wait"])
        self.assertEqual(payload["code"], "ok")
        self.assertIn("ms", payload)
        self.assertIn("bytes", payload)

    def test_a_window_before_the_store_says_so_in_gaps(self):
        """QA 2026-12-22: a window entirely before the first event answered with
        every row suppressed and ``gaps: []`` — a number with no explanation, in
        the one list the plugin tells a model to quote."""
        before = {"shape": "aggregate", "metrics": [{"name": "cycle"}],
                  "window": {"start": "2001-01-01", "end": "2001-06-01"}}
        body = self.post(before).json()
        self.assertTrue(body["ok"])
        block = body["blocks"][0]
        self.assertEqual(block["rows"][0]["n"], 0)
        self.assertTrue(block["rows"][0]["suppressed"])
        window_gap = [gap for gap in body["gaps"] if gap.get("field") == "window"]
        self.assertEqual(len(window_gap), 1, body["gaps"])
        self.assertIn("before the store's first measured instant", window_gap[0]["why"])

        # a window that overlaps the store keeps an empty gaps list
        body = self.agg([{"name": "cycle"}]).json()
        self.assertEqual([gap for gap in body["gaps"] if gap.get("field") == "window"], [])

    def test_gaps_when_an_emitter_cannot_answer(self):
        # a PR-only store (no STORY objects) cannot measure segment_hours
        body = self.agg([{"name": "segment_hours", "aggs": ["count"]}],
                        tenant="pronly").json()
        block = body["blocks"][0]
        self.assertFalse(block["available"])
        self.assertTrue(block["reason"])
        self.assertEqual(body["gaps"][0]["metric"], "segment_hours")


if __name__ == "__main__":
    unittest.main()
