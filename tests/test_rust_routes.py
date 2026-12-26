"""The digest and page routes on the adapters (no `_analysis_bundle`).

Every route that used to build the store's analysis bundle for its own inputs
now reads the same court/Jira layer from the extension's columns when
`MEGASPEED_RUST_INSIGHTS` is on. These tests pin the two properties that
matter: the body is byte-identical to the bundle path's, and the bundle is
never built on the adapter path (the patch makes it raise).

`/api/digest/overview` and `/api/digest/sprint/{id}` are not here: they call
`_verdict_payload`/`_sprint_payload`, which still build the bundle (the next
unit). Skips when the extension is absent.

    python -m pytest tests/test_rust_routes.py
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import urlencode

from server import app as app_module
from server import rust_compute

EXTENSION = rust_compute.available()


def _fixture():
    path = Path(__file__).with_name("test_analysis_cache.py")
    spec = importlib.util.spec_from_file_location("_analysis_cache_fixture", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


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
        fixture = _fixture()
        cls.store = fixture.build_store(cls.dir / "del.duckdb")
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
        """Drop every per-store cache, so both paths build from scratch."""
        app_module._analysis_cache = None
        app_module._aging_cache.clear()
        app_module._aging_threshold_cache.clear()
        app_module._ticket_cache.clear()
        app_module._epic_cache.clear()
        app_module._epics_cache.clear()
        app_module._epic_activity_cache.clear()
        app_module._verdict_cache.clear()
        app_module._advice_cache.clear()
        app_module._calendar_cache.clear()
        with app_module._query_bundle_lock:
            app_module._query_bundle_cache.clear()
        with rust_compute._lock:
            rust_compute._handles.clear()
        with rust_compute._inputs_lock:
            rust_compute._store_inputs.clear()

    #: the routes this unit moved; the ticket/epic ones have their own tests
    ROUTES = (
        ("/api/digest/flow", {}),
        ("/api/digest/sprints", {}),
        ("/api/digest/people", {}),
        ("/api/digest/person/DEL-167", {}),
        ("/api/digest/reviews", {}),
        ("/api/digest/worklog", {}),
        ("/api/digest/hygiene", {}),
        ("/api/digest/what-next", {}),
        ("/api/blocking", {}),
        ("/api/queues", {}),
        ("/api/delivery", {}),
        ("/api/aging", {}),
    )

    def test_the_bodies_match_and_the_bundle_is_not_built(self):
        for route, query in self.ROUTES:
            for days in (1882, 28):
                params = dict(query, days=days)
                with self.subTest(route=route, days=days):
                    self.forget()
                    with mock.patch.dict(os.environ,
                                         {rust_compute.FLAG: "0"}):
                        expected = get(route, **params)
                    self.forget()

                    def refuse(*args, **kwargs):
                        raise AssertionError(
                            f"the bundle was built for {route}")

                    with mock.patch.dict(os.environ,
                                         {rust_compute.FLAG: "1"}), \
                            mock.patch.object(app_module, "_analysis_bundle",
                                              refuse):
                        got = get(route, **params)
                    self.assertEqual(got.status, expected.status, route)
                    self.assertEqual(got.json(), expected.json(), route)
                    if route != "/api/delivery":
                        # byte-identical too; the delivery page's
                        # `phase_benchmarks` order comes from its own builder
                        # (the Rust page vs the Python fallback), a difference
                        # the delivery port has always had and canon ignores
                        self.assertEqual(got.body, expected.body, route)

    def test_the_delivery_body_matches_as_a_dict(self):
        """`/api/delivery` compares as a dict: its phase keys are ordered per builder."""
        self.forget()
        with mock.patch.dict(os.environ, {rust_compute.FLAG: "0"}):
            expected = get("/api/delivery", days=28)
        self.forget()

        def refuse(*args, **kwargs):
            raise AssertionError("the bundle was built for /api/delivery")

        with mock.patch.dict(os.environ, {rust_compute.FLAG: "1"}), \
                mock.patch.object(app_module, "_analysis_bundle", refuse):
            got = get("/api/delivery", days=28)
        self.assertEqual(got.status, 200)
        self.assertEqual(got.json(), expected.json())

    #: the routes the last unit moved off the bundle: they read the whole
    #: court/ticket layer (insights, the verdict ladder, the lab, the sprint
    #: page, trends) but through `_store_inputs`, never `_analysis_bundle`
    #: `/api/insights` is deliberately absent: its Rust path reads the persisted
    #: policy-lab artefact, and when the lab's report is not cacheable (a small
    #: fixture store) the Python path is the correct answer — so "the bundle must
    #: raise" is not a claim that route can make here. With the artefact present
    #: it is covered by ``tests/test_rust_compute.py``.
    HEAVY_ROUTES = (
        ("/api/verdict", {"days": 1882}),
        ("/api/verdict", {"days": 28}),
        ("/api/digest/overview", {"days": 1882}),
        ("/api/digest/overview", {"days": 28}),
        ("/api/pr-size", {"days": 1882}),
        ("/api/pr-size", {"days": 28}),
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

    def test_the_heavy_routes_answer_without_the_bundle(self):
        for route, params in self.HEAVY_ROUTES:
            with self.subTest(route=route, params=params):
                self.forget()
                with mock.patch.dict(os.environ, {rust_compute.FLAG: "0"}):
                    expected = get(route, **params)
                self.forget()

                def refuse(*args, **kwargs):
                    raise AssertionError(f"the bundle was built for {route}")

                with mock.patch.dict(os.environ,
                                     {rust_compute.FLAG: "1"}), \
                        mock.patch.object(app_module, "_analysis_bundle",
                                          refuse):
                    got = get(route, **params)
                self.assertEqual(got.status, expected.status, route)
                self.assertEqual(got.json(), expected.json(), route)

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
                    with mock.patch.dict(os.environ,
                                         {rust_compute.FLAG: "0"}):
                        expected = get(route, days=days)
                    self.forget()
                    with mock.patch.dict(os.environ,
                                         {rust_compute.FLAG: "1"}), \
                            mock.patch.object(rust_tickets.StoreInputs,
                                              "_full_jira", refuse):
                        got = get(route, days=days)
                    self.assertEqual(got.status, 200, route)
                    self.assertEqual(got.json(), expected.json(), route)

    def test_the_error_paths_are_unchanged(self):
        self.forget()
        with mock.patch.dict(os.environ, {rust_compute.FLAG: "0"}):
            expected = get("/api/aging", days=28, kind="bogus")
        self.forget()

        def refuse(*args, **kwargs):
            raise AssertionError("the bundle was built for the 400 path")

        with mock.patch.dict(os.environ, {rust_compute.FLAG: "1"}), \
                mock.patch.object(app_module, "_analysis_bundle", refuse):
            got = get("/api/aging", days=28, kind="bogus")
        self.assertEqual(got.status, 400)
        self.assertEqual(got.body, expected.body)
