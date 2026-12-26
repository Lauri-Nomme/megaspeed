"""The optional Rust insights path (prd/73).

``/api/insights`` can be answered by the PyO3 extension when
``MEGASPEED_RUST_INSIGHTS=1``. These tests pin the contract:

* the extension body equals ``server.app._insights_payload`` on the same store
  for days=28/1882 x team/person (the clock reading is the only field dropped);
* the route with the flag on returns the same JSON as the default path;
* every unsupported request -- a repo scope, non-default PR-size caps, a
  missing extension -- takes the Python path *and says so* in a warning.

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
           closed: datetime) -> None:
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
            (40, "pr_merged", "RrRr"),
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

    def python_body(self, days, level, repo=None, caps=None):
        with app_module._store_inputs("del", self.store) as inputs, \
                app_module.store_conn(self.store) as con:
            return app_module._insights_payload(
                inputs, con, "del", self.store, days, level, repo,
                caps or rules.default_size_caps(),
            )

    def rust_body(self, days, level, repo=None, caps=None):
        return rust_compute.insights(
            days=days,
            level=level,
            tenant="del",
            path=self.store,
            repo=repo,
            caps=caps or rules.default_size_caps(),
            calendar=app_module.CALENDAR_CONFIG,
            data_dir=self.dir,
            service_root=app_module.REPO_ROOT,
        )

    def store_repo(self):
        """A repo the fixture store holds, read from the store (never pinned)."""
        with app_module.store_conn(self.store) as con:
            court = app_module._analysis_bundle(con, "del", self.store).court
        return sorted(court.repos)[0]

    def test_extension_body_equals_the_python_body(self):
        """Four configurations, parsed values, only the clock dropped."""
        for days, level in CONFIGS:
            with self.subTest(days=days, level=level):
                python_body = self.python_body(days, level)
                rust = self.rust_body(days, level)
                self.assertIsNotNone(rust, "the extension refused a default request")
                self.assertEqual(without_clock(python_body), without_clock(rust))

    def test_the_route_with_the_flag_uses_rust_and_matches_the_default(self):
        """The flag changes the engine, not the answer."""
        real = rust_compute.insights
        calls = []

        def counted(**kwargs):
            calls.append(kwargs)
            return real(**kwargs)

        with mock.patch.object(rust_compute, "insights", side_effect=counted):
            for days, level in CONFIGS:
                with self.subTest(days=days, level=level):
                    # the default path first: it computes and persists the
                    # policy-lab artefact the extension then reads.
                    with mock.patch.dict(os.environ, {rust_compute.FLAG: "0"}):
                        default = get(
                            "/api/insights", tenant="del", days=days, level=level
                        )
                    self.assertEqual(default.status, 200, default.body)
                    with mock.patch.dict(os.environ, {rust_compute.FLAG: "1"}):
                        rust = get(
                            "/api/insights", tenant="del", days=days, level=level
                        )
                    self.assertEqual(rust.status, 200, rust.body)
                    self.assertEqual(
                        without_clock(default.json()), without_clock(rust.json())
                    )
        self.assertEqual(len(calls), len(CONFIGS), "the route did not take the Rust path")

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

    def test_the_route_scopes_and_caps_like_the_default_path(self):
        repo = self.store_repo()
        caps = {"commits": 5, "lines": 200}
        cases = (
            {"days": 1882, "repo": repo},
            {"days": 28, "repo": repo},
            {"days": 1882, "size_commits": 5, "size_lines": 200},
            {"days": 1882, "size_commits": rules.SIZE_CAP_MAX,
             "size_lines": rules.SIZE_CAP_MAX},
        )
        real = rust_compute.insights
        answers = []

        def counted(**kwargs):
            body = real(**kwargs)
            answers.append(body)
            return body

        with mock.patch.object(rust_compute, "insights", side_effect=counted):
            for query in cases:
                with self.subTest(**query):
                    with mock.patch.dict(os.environ, {rust_compute.FLAG: "0"}):
                        default = get("/api/insights", tenant="del", **query)
                    self.assertEqual(default.status, 200, default.body)
                    with mock.patch.dict(os.environ, {rust_compute.FLAG: "1"}):
                        rust = get("/api/insights", tenant="del", **query)
                    self.assertEqual(rust.status, 200, rust.body)
                    self.assertEqual(
                        without_clock(default.json()), without_clock(rust.json())
                    )
        self.assertEqual(len(answers), len(cases))
        self.assertTrue(all(body is not None for body in answers),
                        "a request fell back to Python")

    def test_an_unknown_repo_is_the_same_400(self):
        query = {"tenant": "del", "days": 1882, "repo": "NOPE/none"}
        with mock.patch.dict(os.environ, {rust_compute.FLAG: "0"}):
            default = get("/api/insights", **query)
        with mock.patch.dict(os.environ, {rust_compute.FLAG: "1"}):
            rust = get("/api/insights", **query)
        self.assertEqual(default.status, 400, default.body)
        self.assertEqual(rust.status, 400, rust.body)
        self.assertEqual(default.json(), rust.json())

    def test_a_missing_extension_is_explicit(self):
        """The wrapper says why it cannot answer; it never returns a body."""
        with mock.patch.object(rust_compute, "_extension", None):
            with self.assertLogs("megaspeed.rust_compute", level="WARNING") as logs:
                body = rust_compute.insights(
                    days=1882,
                    level="team",
                    tenant="del",
                    path=self.store,
                    repo=None,
                    caps=rules.default_size_caps(),
                    calendar=app_module.CALENDAR_CONFIG,
                    data_dir=self.dir,
                    service_root=app_module.REPO_ROOT,
                )
        self.assertIsNone(body)
        self.assertTrue(any("not installed" in line for line in logs.output), logs.output)
