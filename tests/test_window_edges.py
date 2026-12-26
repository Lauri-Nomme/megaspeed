"""Round 3: the window and the catalogue must agree with the routes.

Every test here answers one question two ways. The numbers are hand-computable
from the fixture (no calendar, so a business hour is one elapsed hour), and the
window rule is stated in one place, analysis.ballcourt.window_bounds:

* both ends are inclusive;
* days=N is the requested interval [snapshot - N days, snapshot], even when the
  store is younger than N days;
* "all time" runs from the first observation to the snapshot;
* a window has positive length (a zero-length window is bad_window), while an
  event range may be degenerate.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock
from urllib.parse import urlencode

from analysis import aging, ballcourt, query_registry, rules
from ingest.timeutil import iso, iso_precise
from server import app as app_module
from server import rust_compute
from tests.query_support import AS_OF, Fixture, T0

HOST = b"127.0.0.1:8766"
JSON = [(b"content-type", b"application/json")]
DAY = timedelta(days=1)


async def _call_asgi(path: str, *, method: str = "GET", query: str = "",
                     body: bytes = b"", headers=None):
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "method": method, "scheme": "http", "path": path,
        "raw_path": path.encode(), "query_string": query.encode(),
        "root_path": "", "headers": [(b"host", HOST), *(headers or [])],
        "client": ("127.0.0.1", 4321), "server": ("127.0.0.1", 8766),
    }
    sent = []

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message):
        sent.append(message)

    await app_module.app(scope, receive, send)
    start = next(m for m in sent if m["type"] == "http.response.start")
    payload = b"".join(m.get("body", b"") for m in sent
                       if m["type"] == "http.response.body")
    return (
        start["status"],
        {k.decode().lower(): v.decode() for k, v in start["headers"]},
        payload,
    )


class Reply:
    def __init__(self, status: int, headers: dict, body: bytes):
        self.status = status
        self.headers = headers
        self.body = body

    def json(self):
        return json.loads(self.body.decode())


def call(path: str, **kwargs) -> Reply:
    status, headers, body = asyncio.run(_call_asgi(path, **kwargs))
    return Reply(status, headers, body)


def get(path: str, **query) -> Reply:
    return call(path, query=urlencode(query))


def post_query(document: dict, tenant: str = "demo") -> Reply:
    return call(
        "/api/query", method="POST",
        query=urlencode({"tenant": tenant}) if tenant else "",
        body=json.dumps(document).encode(), headers=JSON,
    )


def young_fixture() -> Fixture:
    """Five merged PRs, all opened five days before the snapshot."""
    fx = Fixture()
    for index in range(1, 6):
        opened = AS_OF - 5 * DAY + timedelta(hours=index)
        fx.pr(index, "AaAa", opened, state="merged",
              closed=opened + timedelta(hours=10 * index),
              tickets=(f"DEMO-{index}",))
        fx.review_comment(index, "RrRr", 2 * index)
        fx.story(f"DEMO-{index}", opened + timedelta(hours=1),
                 done=opened + timedelta(hours=10 * index))
    return fx


WS = datetime(2026, 2, 1, 0, 0)
WE = datetime(2026, 2, 10, 0, 0)
MICRO = timedelta(microseconds=1)


def edges_fixture() -> Fixture:
    """PRs exactly at each window edge and one microsecond outside each."""
    fx = Fixture()
    for number, opened in enumerate(
        (WS - MICRO, WS, WS + DAY, WE, WE + MICRO), start=1,
    ):
        fx.pr(number, "AaAa", opened, state="merged",
              closed=opened + timedelta(hours=10),
              tickets=(f"DEMO-{number}",))
        fx.event(number, "pr_pushed", "AaAa", 2, push_class="content")
    return fx


def epics_fixture(count: int) -> Fixture:
    """One open epic per story, plus one PR so the activity window has a floor."""
    fx = Fixture()
    fx.pr(900, "AaAa", T0, state="merged", closed=T0 + timedelta(days=2))
    for index in range(count):
        key = f"DEMO-{200 + index}"
        fx.epic(key)
        fx.story(f"DEMO-{300 + index}", T0 + timedelta(days=index),
                 done=T0 + timedelta(days=index, hours=8), epic=key)
    return fx


class WindowCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "demo"
        self.root.mkdir(parents=True)
        self.patches = [
            mock.patch.object(app_module, "TENANTS_DIR", self.root),
            mock.patch.object(app_module, "DEFAULT_TENANT", ""),
            mock.patch.object(app_module, "LOG", False),
            mock.patch.object(app_module, "CALENDAR_CONFIG",
                              self.root / "missing-calendar.yaml"),
            mock.patch.dict(rust_compute._CONFIG, {
                "calendar": self.root / "missing-calendar.yaml",
                "data_dir": self.root,
                "service_root": app_module.REPO_ROOT,
            }),
        ]
        for patch in self.patches:
            patch.start()
        self.reset_caches()

    def tearDown(self):
        for patch in reversed(self.patches):
            patch.stop()
        self.reset_caches()
        self.tmp.cleanup()

    @staticmethod
    def reset_caches():
        app_module._query_result_cache.clear()
        app_module._query_bundle_cache.clear()
        app_module._analysis_cache = None

    def load(self, fixture: Fixture):
        fixture.write(self.root / "demo.duckdb")
        self.reset_caches()
        return fixture.load(self.root / "demo.duckdb")


class WindowRuleTests(WindowCase):
    """The rule itself, in the one place every route reads it."""

    def test_the_requested_length_survives_a_young_store(self):
        court, data = self.load(young_fixture())
        expected = (AS_OF - 28 * DAY, AS_OF)
        self.assertEqual(rules.window_for(court, 28, data), expected)
        self.assertEqual(aging.window_for(court, data, 28), expected)
        self.assertEqual(ballcourt.window_from_events(court, 28), expected)

    def test_all_time_never_inverts_when_the_snapshot_precedes_the_data(self):
        # a store whose ingest run says it was captured before its own events:
        # every route must report a well-formed window, never start > end
        fx = young_fixture()
        fx.as_of = AS_OF - 30 * DAY
        for event in fx.events:
            event["as_of"] = fx.as_of
        court, data = self.load(fx)
        start, end = rules.window_for(court, None, data)
        self.assertLessEqual(start, end)
        start, end = aging.window_for(court, data, 28)
        self.assertEqual(end, fx.as_of)
        self.assertEqual(start, fx.as_of - 28 * DAY)


class WindowRouteAgreementTests(WindowCase):
    """The same request names the same interval on four surfaces."""

    def test_young_store_reports_the_same_window_everywhere(self):
        self.load(young_fixture())
        expected_start = iso(AS_OF - 28 * DAY)
        expected_end = iso(AS_OF)

        insights = get("/api/insights", tenant="demo", days=28).json()
        self.assertEqual(insights["window"]["start"], expected_start)
        self.assertEqual(insights["window"]["end"], expected_end)
        self.assertEqual(insights["window"]["days"], 28.0)

        aging_body = get("/api/aging", tenant="demo", days=28).json()
        self.assertEqual(aging_body["window"]["start"], expected_start)
        self.assertEqual(aging_body["window"]["end"], expected_end)

        queues = get("/api/queues", tenant="demo", days=28).json()
        self.assertEqual(queues["window"]["start"], expected_start)
        self.assertEqual(queues["window"]["end"], expected_end)

        query = post_query({
            "shape": "aggregate",
            "metrics": [{"name": "cycle", "aggs": ["count", "p50"]}],
            "window": {"days": 28},
        }).json()
        self.assertEqual(query["window"]["start"], expected_start)
        self.assertEqual(query["window"]["end"], expected_end)

        flow = get("/api/digest/flow", tenant="demo", days=28).json()
        self.assertEqual(flow["as_of"], expected_end)
        self.assertEqual(flow["window"]["days"], 28.0)
        cycle = {kpi["label"]: kpi for kpi in flow["kpis"]}["cycle median"]
        self.assertEqual(cycle["n"], 5)
        # five samples is an odd n: the nearest-rank p50 and the digest's
        # midpoint median are the same number, so the routes must agree
        self.assertEqual(cycle["value"], query["blocks"][0]["rows"][0]["p50"])

    def test_a_snapshot_before_the_data_is_empty_and_well_formed(self):
        fx = young_fixture()
        fx.as_of = AS_OF - 30 * DAY
        for event in fx.events:
            event["as_of"] = fx.as_of
        self.load(fx)
        expected_start = iso(fx.as_of - 28 * DAY)
        for path in ("/api/insights", "/api/aging", "/api/queues"):
            body = get(path, tenant="demo", days=28).json()
            if path != "/api/queues":
                self.assertEqual(body["as_of"], iso(fx.as_of))
            self.assertEqual(body["window"]["start"], expected_start)
            self.assertEqual(body["window"]["end"], iso(fx.as_of))
            self.assertLess(body["window"]["start"], body["window"]["end"])
        flow = get("/api/digest/flow", tenant="demo", days=28).json()
        kpis = {kpi["label"]: kpi for kpi in flow["kpis"]}
        self.assertEqual(kpis["cycle median"]["n"], 0)
        self.assertIsNone(kpis["cycle median"]["value"])
        query = post_query({
            "shape": "aggregate",
            "metrics": [{"name": "cycle", "aggs": ["count"]}],
            "window": {"days": 28},
        }).json()
        self.assertEqual(query["blocks"][0]["rows"][0]["n"], 0)


class EdgeInclusivityTests(WindowCase):
    """An instant on the edge is in; one microsecond outside is out."""

    def setUp(self):
        super().setUp()
        self.load(edges_fixture())

    def test_created_window_includes_both_edges(self):
        body = post_query({
            "shape": "aggregate",
            "metrics": [{"name": "cycle", "aggs": ["count"]}],
            "window": {"start": iso(WS), "end": iso(WE)},
            "min_n": 1,
        }).json()
        # PR 2 (WS), PR 3 (WS+1d), PR 4 (WE); PR 1 and PR 5 are one microsecond out
        self.assertEqual(body["blocks"][0]["rows"][0]["n"], 3)

    def test_a_bucket_series_still_sums_to_the_window_total(self):
        body = post_query({
            "shape": "series",
            "metrics": [{"name": "cycle", "aggs": ["count"]}],
            "window": {"start": iso(WS), "end": iso(WE)},
            "bucket": "week", "min_n": 1,
        }).json()
        points = body["blocks"][0]["series"][0]["points"]
        self.assertEqual(sum(point["n"] for point in points), 3)

    def test_events_use_the_same_inclusive_rule(self):
        inside = get("/api/events", tenant="demo",
                     **{"from": iso(WS), "to": iso(WE)})
        self.assertEqual(inside.headers["x-total-count"], "6")
        # iso() emits whole seconds, so the microsecond edges are sent
        # precisely: the wire accepts them even though its own echo rounds
        before_end = get("/api/events", tenant="demo",
                         **{"from": iso(WS), "to": iso_precise(WE - MICRO)})
        self.assertEqual(before_end.headers["x-total-count"], "5")
        after_start = get("/api/events", tenant="demo",
                          **{"from": iso_precise(WS + MICRO), "to": iso(WE)})
        # PR 1's push (01:59:59.999999) is still inside; PR 2's open is not
        self.assertEqual(after_start.headers["x-total-count"], "5")

    def test_zero_length_window_is_refused_but_an_instant_range_is_not(self):
        refused = post_query({
            "shape": "aggregate",
            "metrics": [{"name": "cycle", "aggs": ["count"]}],
            "window": {"start": iso(WS), "end": iso(WS)},
        })
        self.assertEqual(refused.status, 400)
        self.assertEqual(refused.json()["code"], "bad_window")
        instant = get("/api/events", tenant="demo",
                      **{"from": iso(WS), "to": iso(WS)})
        self.assertEqual(instant.status, 200)
        self.assertEqual(instant.headers["x-total-count"], "1")


def quantile_aggs(aggs):
    return [name for name in ("p50", "p75", "p85", "p90", "p95")
            if name in aggs]


class CataloguePromiseTests(WindowCase):
    """What describe advertises is what query answers."""

    def test_quantile_names_are_the_metrics_own(self):
        for name, record in query_registry.METRICS.items():
            projection = query_registry.catalog("metric", name)["metric"]
            if "quantiles" not in projection:
                self.assertFalse(quantile_aggs(record["aggs"]), name)
                continue
            named = projection["quantiles"]["names"]
            self.assertEqual(named, quantile_aggs(record["aggs"]), name)
            self.assertTrue(set(named).issubset(record["aggs"]), name)

    def test_no_metric_promises_p95(self):
        # nothing declares it; the catalogue used to name it beside an aggs list
        # that refused it (round 3: listed but unanswerable)
        projection = query_registry.catalog("metric", "cycle")["metric"]
        self.assertNotIn("p95", projection["quantiles"]["names"])
        self.load(edges_fixture())
        refused = post_query({
            "shape": "aggregate",
            "metrics": [{"name": "cycle", "aggs": ["p95"]}],
            "window": {"days": 28},
        })
        self.assertEqual(refused.status, 400)
        self.assertEqual(refused.json()["code"], "unknown_aggregate")

    def test_every_advertised_quantile_answers(self):
        self.load(edges_fixture())
        for quantile in quantile_aggs(query_registry.METRICS["cycle"]["aggs"]):
            reply = post_query({
                "shape": "aggregate",
                "metrics": [{"name": "cycle", "aggs": [quantile]}],
                "window": {"days": 3650}, "min_n": 1,
            })
            self.assertEqual(reply.status, 200, quantile)
            self.assertIn(
                quantile, reply.json()["blocks"][0]["rows"][0], quantile,
            )


class DigestCapTests(WindowCase):
    """A page-level top-N slice is never silent about what it dropped."""

    def test_epics_states_the_cap_and_keeps_the_population(self):
        self.load(epics_fixture(12))
        body = get("/api/digest/epics", tenant="demo", days=3650).json()
        self.assertEqual(body["rows_total"], 12)
        self.assertEqual(len(body["rows"]), 10)
        self.assertTrue(
            any(caveat.startswith("rows are 10 of 12 open epics")
                for caveat in body["caveats"]),
            body["caveats"],
        )

    def test_a_list_that_fits_carries_no_cap_note(self):
        self.load(epics_fixture(3))
        body = get("/api/digest/epics", tenant="demo", days=3650).json()
        self.assertEqual(body["rows_total"], 3)
        self.assertEqual(len(body["rows"]), 3)
        self.assertFalse(
            any(caveat.startswith("rows are ") for caveat in body["caveats"]),
            body["caveats"],
        )


if __name__ == "__main__":
    unittest.main()
