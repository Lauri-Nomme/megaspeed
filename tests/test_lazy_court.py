"""The lazy court: a route pays for the part of it that it reads.

Port-review-2 rec 9: every analysis route built the whole Python court before
its first extension call, even the routes that read nothing off it (the answer
came from the Rust block alone). `StoreInputs.court` is a build-on-first-read
proxy now:

* the cheap half (`rust_court.shell`: snapshot, calendar, sentinels, bots,
  forge facts, event count) is answered without the object graph, so the routes
  that only read a window's snapshot or a payload's `calendar_id` never build
  it — `/api/delivery`, `/api/insights`, `/api/blocking?days=…`,
  `/api/aging?days=…`;
* the first graph read (`prs`, `intervals`, `repos`, …) builds the real
  `BallCourt` once, under the store inputs' lock, and every later read gets
  that same object — the identity and the per-store cache are the ones the
  eager build produced.

And the window helpers only read the first-observation floor for an all-time
window: an explicit `days` anchors at the snapshot and discards it, so the graph
the floor would have come from is not read (answers unchanged; pinned here).

    python -m pytest tests/test_lazy_court.py
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from analysis import aging as aging_view
from analysis import ballcourt, rules
from server import app as app_module
from server import rust_compute, rust_court, rust_tickets
from tests.support.store_fixture import build_store
from tests.test_rust_routes import get

EXTENSION = rust_compute.available()


@unittest.skipUnless(EXTENSION, "the msp_insights extension is not installed")
class LazyCourtTests(unittest.TestCase):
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

    def setUp(self):
        self.forget()

    def tearDown(self):
        self.forget()

    @staticmethod
    def forget() -> None:
        app_module._aging_cache.clear()
        app_module._verdict_cache.clear()
        app_module._advice_cache.clear()
        with rust_compute._lock:
            rust_compute._handles.clear()
        with rust_compute._inputs_lock:
            rust_compute._store_inputs.clear()

    def inputs(self):
        """The store inputs the routes would get, without a request."""
        return rust_compute.store_inputs(
            tenant="del", path=self.store, paths=app_module.engine_paths())

    # ---- a route that reads only the extension never builds the court ------ #
    def test_routes_that_read_no_court_field_never_build_it(self):
        def refuse(handle, window, repo=None, base=None):
            raise AssertionError("the Python court was built")

        routes = (
            # the whole answer is a Rust block; the court is passed nowhere
            ("/api/delivery", {"days": 28}),
            ("/api/delivery", {"days": 1882}),
            ("/api/delivery", {}),
            # these read the snapshot/calendar and nothing from the graph:
            # the window is snapshot-anchored and the payload's `calendar_id`
            # comes from the calendar shim. `/api/queues` folds its legend in
            # the extension now, so it no longer builds the Python Jira/court
            # adapters for an explicit `days` either.
            ("/api/blocking", {"days": 28}),
            ("/api/blocking", {"days": 1882}),
            ("/api/aging", {"days": 28}),
            ("/api/queues", {"days": 28}),
            ("/api/queues", {"days": 1882}),
            # repo validation reads the handle's in-memory repos, not the
            # Python court graph; an explicit window needs no scoped court.
            ("/api/blocking", {"days": 28, "repo": "DEL/web"}),
            ("/api/aging", {"days": 28, "repo": "DEL/web"}),
            ("/api/queues", {"days": 28, "repo": "DEL/web"}),
            ("/api/queues", {"days": 1882, "repo": "DEL/web"}),
        )
        for route, query in routes:
            with self.subTest(route=route, query=query):
                self.forget()
                expected = get(route, **query)
                self.assertEqual(expected.status, 200, expected.body)
                self.forget()
                with mock.patch.object(rust_court, "build", refuse):
                    got = get(route, **query)
                self.assertEqual(got.status, 200, got.body)
                self.assertEqual(got.json(), expected.json(), route)

    def test_repo_validation_does_not_build_the_court(self):
        inputs = self.inputs()
        with mock.patch.object(
            rust_court, "build",
            side_effect=AssertionError("the Python court was built"),
        ):
            self.assertEqual(inputs.repos, ["DEL/web"])
            self.assertEqual(inputs.court.repos, ["DEL/web"])

    def test_an_all_time_blocking_window_still_reads_the_graph(self):
        """No `days` means the floor is the first interval: the court is read."""
        calls = []
        original = rust_court.build

        def counted(handle, window, repo=None, base=None):
            calls.append(window)
            return original(handle, window, repo=repo, base=base)

        with mock.patch.object(rust_court, "build", counted):
            reply = get("/api/blocking")
        self.assertEqual(reply.status, 200, reply.body)
        self.assertEqual(len(calls), 1)

    # ---- a route that does read it pays the same and gets the same object -- #
    def test_the_graph_is_built_once_and_shared(self):
        calls = []
        original = rust_court.build

        def counted(handle, window, repo=None, base=None):
            calls.append(window)
            return original(handle, window, repo=repo, base=base)

        # all-time queues reads the first interval for its floor, so it is
        # the one queues shape that builds the graph; the explicit-days shapes
        # are in the no-build list above
        with mock.patch.object(rust_court, "build", counted):
            first = get("/api/queues")
            self.assertEqual(first.status, 200, first.body)
            second = get("/api/queues")
            self.assertEqual(second.status, 200, second.body)
        # one build for both requests: the per-store cache still holds it
        self.assertEqual(len(calls), 1)
        self.assertEqual(first.json(), second.json())

        inputs = self.inputs()
        court = inputs.court.resolve()
        self.assertIsInstance(court, ballcourt.BallCourt)
        self.assertIs(court, inputs._full_court())
        self.assertIs(court, inputs.court.resolve())
        self.assertIs(inputs, self.inputs(), "the per-store cache changed")

    def test_the_cached_court_is_the_one_the_builder_makes(self):
        """The identity must be the eager build's object, not a copy."""
        inputs = self.inputs()
        court = inputs.court.resolve()
        handle = rust_compute._handle(
            str(self.store), "del", app_module.engine_paths())
        direct = rust_court.build(handle, inputs._window)
        self.assertEqual(len(court.prs), len(direct.prs))
        self.assertEqual(len(court.intervals), len(direct.intervals))
        self.assertEqual(court.snapshot, direct.snapshot)
        self.assertEqual(court.calendar_id, direct.calendar_id)
        # the proxy resolved to the object `_full_court` cached, twice
        self.assertIs(court, inputs._full_court())

    # ---- the cheap half is the same court's cheap half --------------------- #
    def test_the_shell_equals_the_courts_cheap_half(self):
        handle = rust_compute._handle(
            str(self.store), "del", app_module.engine_paths())
        shell = rust_court.shell(handle)
        full = rust_court.build(handle, self.inputs()._window)
        for name in ("snapshot", "sentinels", "bots", "sources", "source_facts",
                     "events", "calendar_id", "hours_mode", "assumption",
                     "calendar_error", "sentinel_after_peers"):
            with self.subTest(field=name):
                self.assertEqual(getattr(shell, name), getattr(full, name))
        self.assertEqual(shell.calendar_warning(), full.calendar_warning())
        self.assertEqual(shell.calendar.describe(), full.calendar.describe())
        self.assertEqual(shell.calendar.default_window,
                         full.calendar.default_window)
        person = next(iter(shell.bots), None) or "AaAa"
        stamp = shell.snapshot - timedelta(days=1)
        self.assertEqual(
            shell.business_hours(person, stamp, shell.snapshot),
            full.business_hours(person, stamp, full.snapshot),
        )
        # the graph itself is the only difference
        self.assertEqual(shell.prs, [])
        self.assertEqual(shell.intervals, [])

    # ---- the window helpers read the floor only when they need it ---------- #
    def test_window_helpers_do_not_read_the_floor_for_an_explicit_window(self):
        snapshot = datetime(2026, 1, 20, 12)

        class Unread:
            """A court whose graph must not be touched at an explicit `days`."""

            def __init__(self):
                self.snapshot = snapshot

            @property
            def intervals(self):
                raise AssertionError("the intervals were read")

            @property
            def prs(self):
                raise AssertionError("the PRs were read")

        court = Unread()
        want = (snapshot - timedelta(days=28), snapshot)
        self.assertEqual(ballcourt.window_from_events(court, 28), want)
        self.assertEqual(rules.window_for(court, 28), want)
        self.assertEqual(aging_view.window_for(court, None, 28), want)
        # ... and all time does read the floor, so the branch is real
        with self.assertRaises(AssertionError):
            ballcourt.window_from_events(court, None)
        with self.assertRaises(AssertionError):
            rules.window_for(court, None)
        with self.assertRaises(AssertionError):
            aging_view.window_for(court, None, None)

    # ---- the lazy path keeps the ingest-lock classification ---------------- #
    def test_a_lock_in_the_lazy_court_build_is_a_retryable_503(self):
        lock = RuntimeError(
            'IO Error: Could not set lock on file "store.duckdb": '
            "Conflicting lock is held in /usr/bin/python3 (PID 4242) by user x"
        )
        for route, query, patch in (
            ("/api/queues", {},
             mock.patch.object(rust_court, "build", side_effect=lock)),
            ("/api/blocking", {"days": 28},
             mock.patch.object(rust_court, "shell", side_effect=lock)),
        ):
            with self.subTest(route=route):
                self.forget()
                with patch:
                    got = get(route, **query)
                self.assertEqual(got.status, 503, got.body)
                body = got.json()
                self.assertIs(body.get("retryable"), True, body)
                self.assertIn("being written", body["error"])
                # the driver's text (path, PID, user) never reaches the body
                self.assertNotIn("store.duckdb", got.body.decode())

    def test_a_lock_in_the_lazy_jira_build_is_still_classified(self):
        def locked(self):
            raise RuntimeError("Conflicting lock is held in /usr/bin/python3")

        with mock.patch.object(rust_tickets.StoreInputs, "_jira_columns", locked):
            with self.assertRaises(rust_compute.StoreLocked):
                self.inputs().jira.stories

    def test_every_lazy_adapter_build_classifies_a_lock(self):
        lock = RuntimeError(
            'IO Error: Could not set lock on file "store.duckdb": '
            "Conflicting lock is held in /usr/bin/python3 (PID 4242) by user x"
        )

        class LockedHandle:
            def jira_adapter(self, with_events=True):
                raise lock

            def thread_rows(self):
                raise lock

            def open_thread_rows(self):
                raise lock

            def pr_sizes(self):
                raise lock

        for name, read in (
            ("gaps", lambda inputs: inputs.gaps),
            ("epic_actors", lambda inputs: inputs.epic_actors),
            ("threads", lambda inputs: inputs.threads),
            ("open_threads", lambda inputs: inputs.open_threads),
            ("sizes", lambda inputs: inputs.sizes),
        ):
            with self.subTest(field=name):
                inputs = rust_tickets.StoreInputs(LockedHandle(), None)
                with self.assertRaises(rust_compute.StoreLocked):
                    read(inputs)

    def test_warm_routes_classify_a_writer_lock(self):
        """A separate process holds the writer lock after the handle is warm.

        The lazy adapter opens happen inside the route body after the handle
        and cheap court were cached; every one of them must answer the same
        retryable lock 503 as a cold open, never a generic RuntimeError.
        """
        holder = (
            "import duckdb, sys\n"
            "con = duckdb.connect(sys.argv[1])\n"
            "print('locked', flush=True)\n"
            "sys.stdin.readline()\n"
            "con.close()\n"
        )
        # After a warm delivery the hygiene digest is fully served from the
        # handle's in-memory ticket layer, threads and court columns: the
        # batched metrics no longer scan the PR sizes for a metric batch that
        # does not read them, so there is no store open left to refuse (it
        # answers 200 under the writer lock instead). The routes that still
        # read a lazy adapter keep the retryable 503.
        cases = (
            ("/api/ticket/DEL-167", {}, False, 503),
            ("/api/digest/reviews", {"days": 28}, False, 503),
            ("/api/digest/worklog", {"days": 28}, False, 503),
            ("/api/digest/hygiene", {"days": 28}, True, 200),
        )
        for route, query, warm_delivery, expected in cases:
            with self.subTest(route=route):
                self.forget()
                app_module._ticket_cache.clear()
                # The handle and cheap court are in memory; the lazy adapter
                # the route reads next is not.
                warm = get("/api/blocking", days=28)
                self.assertEqual(warm.status, 200, warm.body)
                if warm_delivery:
                    delivered = get("/api/delivery", days=28)
                    self.assertEqual(delivered.status, 200, delivered.body)
                process = subprocess.Popen(
                    [sys.executable, "-c", holder, str(self.store)],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                try:
                    ready = process.stdout.readline().strip()
                    if ready != "locked":
                        self.fail(
                            f"writer process did not lock: {ready!r} "
                            f"{process.stderr.read()!r}"
                        )
                    got = get(route, **query)
                finally:
                    try:
                        process.stdin.write("\n")
                        process.stdin.flush()
                    except (OSError, ValueError):
                        pass
                    try:
                        process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=10)
                if expected == 200:
                    self.assertEqual(got.status, 200, got.body)
                    continue
                self.assertEqual(got.status, expected, got.body)
                body = got.json()
                self.assertIs(body.get("retryable"), True, body)
                self.assertIn("being written", body["error"])
                self.assertNotIn("store read failed", got.body.decode())
                self.assertNotIn(self.store.name, got.body.decode())
                self.assertNotIn("4242", got.body.decode())
