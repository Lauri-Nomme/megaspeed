"""The Rust insights body against its independent Python reference (prd/73).

``/api/insights`` is answered by the PyO3 extension. These tests pin the
contract:

* the extension body equals ``tests.support.insights_reference.insights`` --
  the moved Python implementation, fed by ``tests.support.reference.build``
  (the Python loader), never by the engine -- on the same store for
  days=28/1882 x team/person, for a repo scope and for non-default PR-size caps
  (the clock reading is the only field dropped);
* stubbing ``rust_compute.insights`` does not change the Python body, so the
  oracle cannot silently become a delegate again;
* the route always takes the extension, and its scope/caps reach the body
  unchanged.

The two inputs the reference cannot compute are the ones the lab owns: the
policy-lab report (a calibrated simulation persisted under ``.cache/advice``,
which the extension reads from the same file) and the step yield that report
implies. Everything else -- the court, the ticket layer, the threads, the PR
sizes, the window, the aging thresholds -- is computed by the Python side.

The whole module skips when the extension is not installed, so a machine
without the build keeps the suite green. ``rust/msp-insights-py/build.sh``
builds and installs it.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock
from urllib.parse import urlencode

from analysis import rules
from ingest.store import connect, ensure_schema, write_events, write_objects, write_run
from server import app as app_module
from server import rust_compute
from tests.support import insights_reference, reference

EXTENSION = rust_compute.available()


REPO = "DEL/web"
T0 = datetime(2026, 1, 5, 9, 0)          # a Monday
AS_OF = datetime(2026, 2, 1, 12, 0)
KEYS = ("DEL-167", "DEL-176", "DEL-181", "DEL-190", "DEL-201")


# --------------------------------------------------------------------------- #
# a synthetic store with several stories (no fixture generator, no randomness)
# --------------------------------------------------------------------------- #
class Fixture:
    """The minimum a store needs for both halves: stories, a sprint, two PRs."""

    def __init__(self, keys: tuple[str, ...] = KEYS, as_of: datetime = AS_OF):
        self.keys = keys
        self.as_of = as_of
        self.events: list[dict] = []
        self.relations: list[tuple[str, str, str]] = []
        self.objects: list[dict] = []
        self.opened: dict[int, datetime] = {}
        self._count = 0

    def object(self, object_type: str, object_id: str, **kwargs) -> None:
        record = {
            "object_type": object_type,
            "object_id": object_id,
            "repo": None,
            "pr_id": None,
            "ticket_keys": [],
            "actor": None,
            "state": None,
            "created_at": None,
            "closed_at": None,
            "head_commit": None,
            "message_class": None,
            "attributes": {},
        }
        record.update(kwargs)
        self.objects.append(record)

    def event(self, key: str, ts: datetime, activity: str, actor: str = "AaAa",
              objects: list[str] | None = None, **attributes) -> None:
        self._count += 1
        event_key = f"{key}:e{self._count}"
        self.events.append({
            "event_key": event_key,
            "ts": ts,
            "activity": activity,
            "actor": actor,
            "repo": None,
            "pr_id": None,
            "attributes": attributes,
            "classifier_version": "deterministic-v1",
            "content_hash": hashlib.blake2b(event_key.encode(), digest_size=8).hexdigest(),
            "as_of": self.as_of,
        })
        for object_id in objects or [f"STORY:{key}"]:
            self.relations.append((event_key, object_id.split(":", 1)[0], object_id))

    def story(self, key: str, offset_hours: int, points: int | None = 3) -> None:
        created = T0 + timedelta(hours=offset_hours)
        self.object(
            "STORY", f"STORY:{key}", ticket_keys=[key], actor="AaAa", state="done",
            created_at=created, closed_at=created + timedelta(hours=90),
            attributes={
                "summary_class": "feature",
                "epic_key": "DEL-1",
                **({"points": points} if points is not None else {}),
            },
        )
        self.event(key, created, "created")
        if points is not None:
            self.event(key, created + timedelta(hours=10), "pointed", points=points)
        self.event(key, created + timedelta(hours=20), "sprint_added",
                   objects=[f"STORY:{key}", "SPRINT:DEL#1"], sprint_id=1)
        self.event(key, created + timedelta(hours=30), "status_changed",
                   **{"from_status": "backlog", "to_status": "in_progress"})
        self.event(key, created + timedelta(hours=90), "status_changed",
                   **{"from_status": "in_progress", "to_status": "done"})

    def pr(self, number: int, opened: datetime, tickets: tuple[str, ...],
           closed: datetime, merge_hours: int = 40) -> None:
        """One merged PR; ``merge_hours`` moves the merge (and nothing else)."""
        self.opened[number] = opened
        self.object(
            "PR", f"PR:{REPO}#{number}", repo=REPO, pr_id=number,
            ticket_keys=list(tickets), actor="AaAa", state="merged",
            created_at=opened, closed_at=closed, head_commit="a" * 40,
        )
        for hours, activity, actor in (
            (0, "pr_opened", "AaAa"),
            (10, "comment_added", "RrRr"),
            (20, "pr_pushed", "AaAa"),
            (30, "pr_approved", "RrRr"),
            (merge_hours, "pr_merged", "RrRr"),
        ):
            self._count += 1
            event_key = f"{REPO}#{number}:{self._count}"
            self.events.append({
                "event_key": event_key,
                "ts": opened + timedelta(hours=hours),
                "activity": activity,
                "actor": actor,
                "repo": REPO,
                "pr_id": number,
                "attributes": {"push_class": "content"} if activity == "pr_pushed" else {},
                "classifier_version": "deterministic-v1",
                "content_hash": hashlib.blake2b(event_key.encode(), digest_size=8).hexdigest(),
                "as_of": self.as_of,
            })
            self.relations.append((event_key, "PR", f"PR:{REPO}#{number}"))
            for ticket in tickets:
                self.relations.append((event_key, "TICKET", f"TICKET:{ticket}"))

    def run(self, run_id: str = "fixture-analysis-cache") -> dict:
        return {
            "run_id": run_id,
            "source": "fixture",
            "as_of": self.as_of,
            "source_watermark": self.as_of,
            "classifier_version": "deterministic-v1",
            "prs_seen": len(self.opened),
            "prs_kept": len(self.opened),
            "prs_dropped": 0,
            "events_written": len(self.events),
            "events_skipped": 0,
            "issues_seen": len(self.keys),
            "issues_kept": len(self.keys),
            "issues_skipped": 0,
        }

    def write(self, path: Path) -> Path:
        con = connect(path)
        try:
            ensure_schema(con)
            write_events(con, self.events, self.relations)
            write_objects(con, self.objects)
            write_run(con, self.run())
        finally:
            con.close()
        return path


def build_store(path: Path, keys: tuple[str, ...] = KEYS) -> Path:
    """``keys`` stories in one sprint, with a merged PR for the first two."""
    fx = Fixture(keys)
    fx.object("SPRINT", "SPRINT:DEL#1", state="closed", created_at=T0,
              closed_at=T0 + timedelta(days=14), attributes={"end_date": "2026-01-19"})
    for offset, key in enumerate(keys):
        fx.story(key, offset * 2)
    for number, key in ((52, keys[0]), (53, keys[1] if len(keys) > 1 else keys[0])):
        opened = T0 + timedelta(hours=40)
        fx.pr(number, opened, (key,), opened + timedelta(hours=40))
    return fx.write(path)


def build_pr_only_store(path: Path) -> Path:
    """Two merged PRs and no stories: the ticket layer is empty."""
    fx = Fixture(keys=())
    opened = T0 + timedelta(hours=40)
    for number, key in ((52, KEYS[0]), (53, KEYS[1])):
        fx.pr(number, opened, (key,), opened + timedelta(hours=40))
    return fx.write(path)


def build_slow_store(path: Path) -> Path:
    """A PR that waits 240 h for its merge: flow efficiency below 25%."""
    fx = Fixture(keys=())
    opened = T0 + timedelta(hours=40)
    fx.pr(54, opened, (KEYS[0],), opened + timedelta(hours=240),
          merge_hours=240)
    fx.pr(55, opened, (KEYS[1],), opened + timedelta(hours=40))
    return fx.write(path)




# --------------------------------------------------------------------------- #
# ASGI driver (no httpx in this venv)
# --------------------------------------------------------------------------- #
class Reply:
    def __init__(self, status: int, headers: dict[str, str], body: bytes):
        self.status = status
        self.headers = headers
        self.body = body

    def json(self):
        return json.loads(self.body.decode())


async def _call_asgi(path: str, query: str) -> Reply:
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": query.encode(),
        "root_path": "",
        "headers": [(b"host", b"testserver")],
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }
    sent: list[dict] = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    await app_module.app(scope, receive, send)
    start = next(m for m in sent if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    headers = {k.decode().lower(): v.decode() for k, v in start["headers"]}
    return Reply(start["status"], headers, body)


def get(path: str, **query: object) -> Reply:
    return asyncio.run(_call_asgi(path, urlencode(query)))


def without_clock(body: dict) -> dict:
    """Parsed values minus the request-clock reading."""
    body = dict(body)
    body.pop("generated_at", None)
    return body


CONFIGS = ((28, "team"), (28, "person"), (1882, "team"), (1882, "person"))




@unittest.skipUnless(EXTENSION, "the msp_insights extension is not installed")
class RustInsightsParityTests(unittest.TestCase):
    """The extension is a drop-in for ``_insights_payload`` on the default scope."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name).resolve()
        cls.store = build_store(cls.dir / "del.duckdb")
        cls.patches = [
            mock.patch.object(app_module, "TENANTS_DIR", cls.dir),
            mock.patch.object(app_module, "DEFAULT_TENANT", ""),
            mock.patch.object(app_module, "LOG", False),
        ]
        for patch in cls.patches:
            patch.start()

    @classmethod
    def tearDownClass(cls):
        for patch in reversed(cls.patches):
            patch.stop()
        cls.tmp.cleanup()

    def policy_lab(self, con, days, repo=None, store=None):
        """The persisted lab report for this request's key, parsed.

        The one input the reference cannot compute: a calibrated simulation
        (``analysis/simulation.py``) the route persists under ``.cache/advice``
        and the extension reads from the **same file**. It is a lab output both
        sides consume, not a value copied from the engine's body.
        """
        store = store or self.store
        with app_module._store_inputs("del", store) as inputs:
            app_module._ensure_policy_lab(
                con, inputs, "del", store, days, repo)
            court, jira = app_module._repo_scope(inputs.court, inputs.jira, repo)
            window = rules.window_for(court, app_module._days(days), jira)
            # the key `_ensure_policy_lab` (and the extension) file it under
            key = (
                "del", str(store), app_module._file_stamp(store),
                app_module._calendar_key("del"), window[0], window[1],
                repo or "",
            )
        path = app_module._advice_disk_path(key)
        return json.loads(path.read_text(encoding="utf-8"))

    def python_body(self, days, level, repo=None, caps=None, store=None):
        """The moved Python implementation, built from the Python loader.

        Every input the reference can compute is computed here, from the
        Python reconstruction (``tests/support/reference.build``): the court,
        the ticket layer, the threads, the PR sizes, the window and the aging
        thresholds. Only the lab's report and the yield it implies come from
        the artefact, because the lab is a simulation and both engines read its
        file.
        """
        store = store or self.store
        with app_module.store_conn(store) as con:
            lab = self.policy_lab(con, days, repo, store=store)
            inputs = reference.build(
                con, tenant="del", paths=app_module.engine_paths())
            # prd/49: the same repo scope the route applies, in Python
            court, jira = app_module._repo_scope(
                inputs.court, inputs.jira, repo)
            window = rules.window_for(court, app_module._days(days), jira)
            body = insights_reference.insights(
                court, inputs.threads, window, level=level,
                bots=inputs.bots, sizes=inputs.sizes, jira=jira,
                caps=caps or rules.default_size_caps(),
                policy_lab=lab,
                # prd/62: the lab-implied step yield (warning dot only)
                implied=(lab or {}).get("implied_yield"),
                # prd/59: the reference's own self-calibrated thresholds
                aging=app_module.aging_view.rule_thresholds(court, jira, window),
            )
            # the four keys the route adds to the body it returns
            body["tenant"] = "del"
            body["calendar_id"] = court.calendar_id
            body["repo"] = repo
            body["legend"] = app_module.analyse.person_legend(
                court, jira.stories if jira else None, window=window)
            return body

    def rust_body(self, days, level, repo=None, caps=None, store=None):
        return rust_compute.insights(
            days=days,
            level=level,
            tenant="del",
            path=store or self.store,
            repo=repo,
            caps=caps or rules.default_size_caps(),
            paths=rust_compute.Paths(
                calendar=app_module.CALENDAR_CONFIG, data_dir=self.dir,
                service_root=app_module.REPO_ROOT,
            ),
        )

    def store_repo(self):
        """A repo the fixture store holds, read from the store (never pinned)."""
        with app_module.store_conn(self.store) as con:
            court = reference.build(con).court
        return sorted(court.repos)[0]

    def test_extension_body_equals_the_python_body(self):
        """Four configurations, parsed values, only the clock dropped."""
        for days, level in CONFIGS:
            with self.subTest(days=days, level=level):
                python_body = self.python_body(days, level)
                rust = self.rust_body(days, level)
                self.assertIsNotNone(rust, "the extension refused a default request")
                self.assertEqual(without_clock(python_body), without_clock(rust))

    def test_the_python_body_is_not_a_delegate_to_the_engine(self):
        """Stubbing the engine must not change the Python body.

        The parity test used to call ``app._insights_payload``, which since
        ``bdddaca`` is a one-line delegate to ``rust_compute.insights``: a stub
        made the "Python" side the stub, so the comparison was the engine
        against itself. The oracle is the moved reference now, and this fails
        if a later refactor points it back at the engine.
        """
        with mock.patch.object(
            rust_compute, "insights",
            return_value={"engine_was_here": True},
        ):
            body = self.python_body(1882, "team")
        self.assertNotIn("engine_was_here", body)
        # the whole payload, not just a corner of it
        self.assertEqual(len(body), 22, sorted(body))
        for key in ("metrics", "suggestions", "at_stake", "legend",
                    "policy_lab", "dataset", "targets", "rework"):
            self.assertIn(key, body)
        # the whole metrics tree, including the blocks only the body exposes
        self.assertEqual(len(body["metrics"]), 27, sorted(body["metrics"]))

    def test_a_pr_only_store_states_the_same_notes(self):
        """An empty ticket layer is the store's own note, on every block.

        `carry_over` and `jira_conformance` used to state their local "no …
        event in this window" reason while the Python layer reports the store's
        own "no Jira data in this store" — a real body divergence on a PR-only
        store, invisible while the parity test compared the engine with itself.
        """
        store = build_pr_only_store(self.dir / "pr-only.duckdb")
        for days, level in CONFIGS:
            with self.subTest(days=days, level=level):
                python_body = self.python_body(days, level, store=store)
                rust = self.rust_body(days, level, store=store)
                self.assertIsNotNone(rust, "the extension refused a PR-only store")
                self.assertEqual(without_clock(python_body), without_clock(rust))

    def test_the_flow_efficiency_rule_prices_rows_past_the_pipeline(self):
        """The rule's excess is summed over every PR, not the streamed rows.

        `flow_efficiency_emit` moves the per-PR rows into the push pipeline, so
        the block the suggestions read has no `prs` array; the rule summed an
        empty list and priced the rule at zero on the reference store at
        days=1882 (found by this oracle on `del-combined.duckdb`).
        """
        store = build_slow_store(self.dir / "slow.duckdb")
        for days, level in CONFIGS:
            with self.subTest(days=days, level=level):
                python_body = self.python_body(days, level, store=store)
                rust = self.rust_body(days, level, store=store)
                self.assertIsNotNone(rust, "the extension refused a slow store")
                python_rule = next(
                    suggestion for suggestion in python_body["suggestions"]
                    if suggestion["id"] == "flow-efficiency"
                )
                rust_rule = next(
                    suggestion for suggestion in rust["suggestions"]
                    if suggestion["id"] == "flow-efficiency"
                )
                self.assertGreater(
                    python_rule["impact_hours"], 0,
                    "the fixture does not fire the flow-efficiency rule")
                self.assertEqual(python_rule, rust_rule)
                self.assertEqual(without_clock(python_body), without_clock(rust))

    def test_the_route_always_takes_the_extension(self):
        """There is one engine: every /api/insights request reads the extension."""
        real = rust_compute.insights
        calls = []

        def counted(**kwargs):
            calls.append(kwargs)
            return real(**kwargs)

        with mock.patch.object(rust_compute, "insights", side_effect=counted):
            for days, level in CONFIGS:
                with self.subTest(days=days, level=level):
                    # the first request computes and persists the policy-lab
                    # artefact the extension reads; the second reuses it
                    first = get(
                        "/api/insights", tenant="del", days=days, level=level
                    )
                    self.assertEqual(first.status, 200, first.body)
                    second = get(
                        "/api/insights", tenant="del", days=days, level=level
                    )
                    self.assertEqual(second.status, 200, second.body)
                    self.assertEqual(
                        without_clock(first.json()), without_clock(second.json())
                    )
        self.assertEqual(len(calls), 2 * len(CONFIGS),
                         "the route did not take the extension")

    def test_a_repo_scoped_body_equals_the_python_body(self):
        """The scoped court/ticket layer reproduce all four configurations."""
        repo = self.store_repo()
        for days, level in CONFIGS:
            with self.subTest(days=days, level=level):
                python_body = self.python_body(days, level, repo=repo)
                rust = self.rust_body(days, level, repo=repo)
                self.assertIsNotNone(rust, "the extension refused a repo scope")
                self.assertEqual(without_clock(python_body), without_clock(rust))

    def test_requested_size_caps_match_the_python_body(self):
        """Caps travel into the block and the body carries the caps it used."""
        cases = (
            {"commits": 5, "lines": 200},
            {"commits": rules.SIZE_CAP_MIN, "lines": rules.SIZE_CAP_MIN},
            {"commits": rules.SIZE_CAP_MAX, "lines": rules.SIZE_CAP_MAX},
        )
        for caps in cases:
            with self.subTest(caps=caps):
                python_body = self.python_body(1882, "team", caps=caps)
                rust = self.rust_body(1882, "team", caps=caps)
                self.assertIsNotNone(rust, "the extension refused the caps")
                self.assertEqual(without_clock(python_body), without_clock(rust))
                self.assertEqual(rust["metrics"]["pr_size"]["caps"], caps)

    def test_the_route_scopes_and_caps_like_the_python_body(self):
        """The route's scope and caps reach the extension's body unchanged."""
        repo = self.store_repo()
        cases = (
            ({"days": 1882, "repo": repo}, dict(repo=repo), None),
            ({"days": 28, "repo": repo}, dict(repo=repo), None),
            ({"days": 1882, "size_commits": 5, "size_lines": 200}, {},
             {"commits": 5, "lines": 200}),
            ({"days": 1882, "size_commits": rules.SIZE_CAP_MAX,
              "size_lines": rules.SIZE_CAP_MAX}, {},
             {"commits": rules.SIZE_CAP_MAX, "lines": rules.SIZE_CAP_MAX}),
        )
        for query, scope, caps in cases:
            with self.subTest(**query):
                body = get("/api/insights", tenant="del", **query)
                self.assertEqual(body.status, 200, body.body)
                expected = self.python_body(
                    query["days"], "team", repo=scope.get("repo"), caps=caps)
                self.assertEqual(
                    without_clock(expected), without_clock(body.json())
                )

    def test_an_unknown_repo_is_the_same_400(self):
        query = {"tenant": "del", "days": 1882, "repo": "NOPE/none"}
        default = get("/api/insights", **query)
        rust = get("/api/insights", **query)
        self.assertEqual(default.status, 400, default.body)
        self.assertEqual(rust.status, 400, rust.body)
        self.assertEqual(default.json(), rust.json())

    def test_a_missing_extension_is_explicit(self):
        """The wrapper raises with the reason; it never returns a body."""
        with mock.patch.object(rust_compute, "_extension", None):
            with self.assertRaises(rust_compute.EngineUnavailable) as caught:
                rust_compute.insights(
                    days=1882,
                    level="team",
                    tenant="del",
                    path=self.store,
                    repo=None,
                    caps=rules.default_size_caps(),
                    paths=rust_compute.Paths(
                        calendar=app_module.CALENDAR_CONFIG, data_dir=self.dir,
                        service_root=app_module.REPO_ROOT,
                    ),
                )
        self.assertIn("not installed", caught.exception.reason)
        self.assertFalse(caught.exception.retryable)
