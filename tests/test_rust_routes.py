"""The digest and page routes on the extension's store adapters.

Every analysis route reads the extension's court/Jira layer; there is no
Python bundle to compare against (the deletion is final here). These tests pin
the properties that remain meaningful:

* every route answers on a real store (and the 400/404 paths still say what
  they said);
* the four light routes (`reviews`, `worklog`, `hygiene`, `aging`) never build
  the full `JiraData` — the stories-only layer plus the ported `done_keys` and
  `thresholds` are everything they read;
* a refusing extension is a 503, not a silent Python path.

The cross-engine body parity lives in the sweep (two servers, same tree) and in
the `test_rust_*` reference tests. Skips when the extension is absent.

    python -m pytest tests/test_rust_routes.py
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import urlencode

from server import app as app_module
from server import rust_compute
from tests.support.store_fixture import build_store

EXTENSION = rust_compute.available()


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
    body = b"".join(
        m.get("body", b"") for m in sent if m["type"] == "http.response.body"
    )
    headers = {k.decode().lower(): v.decode() for k, v in start["headers"]}
    return Reply(start["status"], headers, body)


def get(path: str, **query: object) -> Reply:
    return asyncio.run(_call_asgi(path, urlencode(query)))


@unittest.skipUnless(EXTENSION, "the msp_insights extension is not installed")
class RustRouteInputTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name).resolve()
        cls.store = build_store(cls.dir / "del.duckdb")
        cls.patches = [
            mock.patch.object(app_module, "TENANTS_DIR", cls.dir),
            mock.patch.object(app_module, "DEFAULT_TENANT", ""),
            mock.patch.object(app_module, "LOG", False),
            mock.patch.dict(rust_compute._CONFIG, {
                "calendar": app_module.CALENDAR_CONFIG,
                "data_dir": cls.dir,
                "service_root": app_module.REPO_ROOT,
            }),
        ]
        for patch in cls.patches:
            patch.start()

    @classmethod
    def tearDownClass(cls):
        for patch in reversed(cls.patches):
            patch.stop()
        cls.tmp.cleanup()

    def setUp(self):
        self.forget()

    def tearDown(self):
        self.forget()

    @staticmethod
    def forget() -> None:
        """Drop every per-store cache, so each case builds from scratch."""
        app_module._aging_cache.clear()
        app_module._aging_threshold_cache.clear()
        app_module._ticket_cache.clear()
        app_module._epic_cache.clear()
        app_module._epics_cache.clear()
        app_module._epic_activity_cache.clear()
        app_module._verdict_cache.clear()
        app_module._advice_cache.clear()
        app_module._calendar_cache.clear()
        with rust_compute._lock:
            rust_compute._handles.clear()
        with rust_compute._inputs_lock:
            rust_compute._store_inputs.clear()

    #: the routes this unit moved; the ticket/epic ones have their own tests
    ROUTES = (
        ("/api/digest/flow", {}),
        ("/api/digest/sprints", {}),
        ("/api/digest/people", {}),
        ("/api/digest/person/AaAa", {}),
        ("/api/digest/reviews", {}),
        ("/api/digest/worklog", {}),
        ("/api/digest/hygiene", {}),
        ("/api/digest/what-next", {}),
        ("/api/blocking", {}),
        ("/api/queues", {}),
        ("/api/delivery", {}),
        ("/api/aging", {}),
    )

    #: the routes the last unit moved: they read the whole court/ticket layer
    #: (insights, the verdict ladder, the lab, the sprint page, trends).
    #: `/api/insights` is covered by `test_rust_compute` (it needs the policy-lab
    #: artefact and its own comparison).
    HEAVY_ROUTES = (
        ("/api/verdict", {"days": 1882}),
        ("/api/verdict", {"days": 28}),
        ("/api/digest/overview", {"days": 1882}),
        ("/api/digest/overview", {"days": 28}),
        ("/api/pr-size", {}),
        ("/api/sprints", {"days": 1882}),
        ("/api/sprints", {"days": 28}),
        ("/api/sprints", {}),
        ("/api/sprint/active", {}),
        ("/api/digest/sprint/active", {}),
        ("/api/forecast", {"days": 1882}),
        ("/api/forecast", {"days": 28}),
        ("/api/trend", {"days": 1882}),
        ("/api/trend", {"days": 28}),
        ("/api/trend/compare", {"days": 1882, "split": "2026-01-20"}),
        ("/api/trend/compare", {"days": 28, "split": "2026-01-20"}),
        ("/api/simulate", {"days": 1882}),
        ("/api/simulate", {"days": 28}),
    )

    def test_every_route_answers(self):
        for route, query in self.ROUTES:
            for days in (1882, 28):
                with self.subTest(route=route, days=days):
                    self.forget()
                    got = get(route, **dict(query, days=days))
                    self.assertEqual(got.status, 200, got.body)
        for route, params in self.HEAVY_ROUTES:
            with self.subTest(route=route, params=params):
                self.forget()
                got = get(route, **params)
                # a fixture store has no sprint in flight: the sprint page's
                # 404 is its own answer, not a failure
                expected = 404 if "active" in route else 200
                self.assertEqual(got.status, expected, got.body)

    def test_the_four_light_routes_never_build_the_full_layer(self):
        """reviews/worklog/hygiene/aging read stories, gaps and the Rust blocks.

        The four used to force the adapter's full `JiraData` (37k event dicts)
        and the extension built its own copy beside it. The light layer
        (`store_gaps`' fields, the joined PRs, `created`) and the ported
        `done_keys`/`aging` blocks are everything they read, so the full layer
        must not be touched at all.
        """
        from server import rust_tickets

        def refuse(self):
            raise AssertionError("the full JiraData was built")

        routes = (
            "/api/digest/reviews",
            "/api/digest/worklog",
            "/api/digest/hygiene",
            "/api/aging",
        )
        for route in routes:
            for days in (1882, 28):
                with self.subTest(route=route, days=days):
                    self.forget()
                    expected = get(route, days=days)
                    self.forget()
                    with mock.patch.object(rust_tickets.StoreInputs,
                                           "_full_jira", refuse):
                        got = get(route, days=days)
                    self.assertEqual(got.status, 200, route)
                    self.assertEqual(got.json(), expected.json(), route)

    def test_the_error_paths_are_unchanged(self):
        self.forget()
        got = get("/api/aging", days=28, kind="bogus")
        self.assertEqual(got.status, 400)
        self.assertIn("kind must be one of", got.json()["error"])

    def test_a_refusing_extension_is_a_503(self):
        self.forget()
        with mock.patch.object(rust_compute, "store_inputs",
                               return_value=None):
            got = get("/api/digest/flow", days=28)
        self.assertEqual(got.status, 503)
        self.assertEqual(got.json()["reason"], "StoreUnavailable")
