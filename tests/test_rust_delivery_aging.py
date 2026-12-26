"""The ported delivery list and aging payload, and the views they feed.

Compares `ballcourt.delivery_list` (including the prd/102 person/direction
filter) and `aging.payload` (both kinds, a stage, the mode and the limit) with
the extension on the synthetic fixture, pins the wrapper's fallback, and checks
the two digests read the same payloads. Skips when the extension is absent.

    python -m pytest tests/test_rust_delivery_aging.py
"""

from __future__ import annotations

import importlib.util
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from analysis import aging as aging_view
from analysis import ballcourt
from tests.query_support import AS_OF, Fixture
from server import app as app_module
from server import digest as digest_view
from server import rust_compute

EXTENSION = rust_compute.available()


def _build_store():
    path = Path(__file__).with_name("test_analysis_cache.py")
    spec = importlib.util.spec_from_file_location("_analysis_cache_fixture", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.build_store


def micros(value):
    return (value - datetime(1970, 1, 1)) // timedelta(microseconds=1)


def window_us(window):
    return (micros(window[0]), micros(window[1]))


@unittest.skipUnless(EXTENSION, "the msp_insights extension is not installed")
class RustDeliveryAgingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name).resolve()
        cls.store = _build_store()(cls.dir / "fixture.duckdb")
        cls.tenant = cls.store.stem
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
        with app_module.store_conn(cls.store) as con:
            bundle = app_module._analysis_bundle(con, cls.tenant, cls.store)
            cls.court = bundle.court
            cls.jira = bundle.jira(con)
        cls.done = app_module.jira_analysis.done_keys(cls.jira)
        cls.window = ballcourt.window_from_events(cls.court, 1882.0)
        cls.aging_window = aging_view.window_for(cls.court, cls.jira, 1882.0)
        cls.handle = rust_compute._handle(
            str(cls.store), cls.tenant, app_module.CALENDAR_CONFIG,
            cls.dir, app_module.REPO_ROOT,
        )

    @classmethod
    def tearDownClass(cls):
        for patch in reversed(cls.patches):
            patch.stop()
        cls.tmp.cleanup()

    def test_the_delivery_payload_matches_python(self):
        cases = [(None, "owes")]
        for row in ballcourt.delivery_list(
                self.court, self.window, done_tickets=self.done)["rows"]:
            if row.get("waiting_on"):
                person = row["waiting_on"][0]
                cases = [(person, "owes"), (person, "waits")]
                break
        for person, direction in cases:
            with self.subTest(person=person, direction=direction):
                want = ballcourt.delivery_list(
                    self.court, self.window, done_tickets=self.done,
                    person=person, direction=direction,
                )
                got = self.handle.delivery(
                    window_us(self.window), None, None, person, direction,
                )
                self.assertEqual(got, want)

    def test_the_page_matches_the_route_payload(self):
        """`page=True` is the whole body the route used to assemble in Python."""
        for days in (1882, 28):
            window = ballcourt.window_from_events(self.court, float(days))
            with self.subTest(days=days):
                got = self.handle.delivery(
                    window_us(window), None, None, None, None, True,
                )
                want = self._python_page(window)
                self.assertEqual(got, want)
                # the two extras and the identity fields travel with it
                self.assertIn("done_open", got)
                for row in got["rows"]:
                    self.assertIn("open_threads", row)
                self.assertEqual(got["calendar_id"], self.court.calendar_id)
                self.assertIsNone(got["repo"])

    def test_an_unknown_person_is_a_lookup_error(self):
        with self.assertRaises(LookupError):
            self.handle.delivery(
                window_us(self.window), None, None, "ZZZZ", "owes", True,
            )
        with mock.patch.dict(os.environ, {rust_compute.FLAG: "1"}):
            # the wrapper falls back, so the Python path owns the 404 body
            self.assertIsNone(rust_compute.delivery(
                window=self.window, person="ZZZZ", page=True,
                tenant=self.tenant, path=self.store,
            ))

    def _python_page(self, window):
        """`_delivery_payload`'s Python assembly, without the extension."""
        done = app_module.jira_analysis.done_keys(self.jira)
        payload = ballcourt.delivery_list(
            self.court, window, done_tickets=done)
        payload["done_open"] = app_module.ticket_view.done_but_open(
            self.court, self.jira, payload)
        with app_module.store_conn(self.store) as con:
            rows = app_module._analysis_bundle(
                con, self.tenant, self.store).threads(con)
        open_threads = {}
        for thread in rows:
            if thread.get("closed_at") is not None:
                continue
            pair = (thread.get("repo"), thread.get("pr_id"))
            open_threads[pair] = open_threads.get(pair, 0) + 1
        for row in payload["rows"]:
            row["open_threads"] = open_threads.get(
                (row["repo"], row["number"]), 0)
        payload["calendar_id"] = self.court.calendar_id
        payload["repo"] = None
        return payload

    def test_the_aging_payload_matches_python(self):
        stages = aging_view.stages_for(
            "story", self.court, self.jira, self.aging_window)
        stage = next(
            (name for name in stages if name not in ("cycle", "story_cycle")),
            None,
        )
        cases = [
            ("story", None, "all", None, None),
            ("story", None, "live", None, None),
            ("story", stage, "live", None, None),
            ("pr", None, "all", None, None),
            ("pr", "cycle", "live", None, None),
            ("story", None, "all", 3, None),
            ("pr", None, "all", None, "fixed"),
        ]
        for kind, wanted_stage, only, limit, mode in cases:
            with self.subTest(kind=kind, stage=wanted_stage, only=only,
                              limit=limit, mode=mode):
                want = aging_view.payload(
                    self.court, self.jira, kind=kind, stage=wanted_stage,
                    only=only, limit=limit, window=self.aging_window,
                    mode=mode,
                )
                got = self.handle.aging(
                    window_us(self.aging_window), None, kind, wanted_stage,
                    only, limit, mode, None,
                )
                self.assertEqual(got, want)

    def test_the_wrappers_fall_back_when_the_flag_is_off(self):
        with mock.patch.dict(os.environ, {rust_compute.FLAG: "0"}):
            self.assertIsNone(rust_compute.delivery(
                window=self.window, tenant=self.tenant, path=self.store,
            ))
            self.assertIsNone(rust_compute.aging(
                window=self.aging_window, tenant=self.tenant, path=self.store,
            ))

    def test_an_unknown_stage_is_the_python_refusal(self):
        with mock.patch.dict(os.environ, {rust_compute.FLAG: "1"}):
            with self.assertRaises(ValueError):
                rust_compute.aging(
                    window=self.aging_window, stage="nope", tenant=self.tenant,
                    path=self.store,
                )

    def test_the_people_digest_reads_the_same_payloads(self):
        with app_module.store_conn(self.store) as con:
            python_delivery = app_module._delivery_payload(
                app_module._BundleInputs(
                    app_module._analysis_bundle(con, self.tenant, self.store),
                    con,
                ),
                self.tenant, self.store, 1882, None)
        rust_delivery = self.handle.delivery(
            window_us(self.window), None, None, None, None,
        )
        # The route's payload is the list plus the ticket layer's `done_open`,
        # the thread counts and the identity fields; the rows are the same.
        self.assertEqual(rust_delivery, ballcourt.delivery_list(
            self.court, self.window, done_tickets=self.done))
        self.assertEqual(
            [row["object_id"] for row in python_delivery["rows"]],
            [row["object_id"] for row in rust_delivery["rows"]],
        )
        python_aging = aging_view.payload(
            self.court, self.jira, kind="story", only="live",
            window=self.aging_window,
        )
        rust_aging = self.handle.aging(
            window_us(self.aging_window), None, "story", None, "live", None,
            None, None,
        )
        self.assertEqual(rust_aging, python_aging)
        kwargs = dict(
            tenant=self.tenant, court=self.court, jira=self.jira, days=1882,
            queues=ballcourt.queue_series(self.court, "person", self.window),
        )
        self.assertEqual(
            digest_view.people(
                delivery=python_delivery, aging=python_aging, **kwargs),
            digest_view.people(
                delivery=rust_delivery, aging=rust_aging, **kwargs),
        )


@unittest.skipUnless(EXTENSION, "the msp_insights extension is not installed")
class RustDeliveryPageTests(unittest.TestCase):
    """The page's two extras on a store that really has both.

    The generated fixture has no open PRs, so `done_open` and the thread counts
    are empty there. This one keeps a merged PR, an open PR whose ticket is Done
    (the "Done in Jira, PR open" row) and an open thread on each.
    """

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name).resolve()
        fx = Fixture()
        fx.pr(1, "AaAa", AS_OF - timedelta(days=10), state="merged",
              closed=AS_OF - timedelta(days=8), tickets=("DEMO-1",))
        fx.review_comment(1, "RrRr", 4)
        fx.story("DEMO-1", AS_OF - timedelta(days=10),
                 done=AS_OF - timedelta(days=8))
        # opened after its ticket was closed: the stronger "cannot have been
        # part of the delivered story" row
        fx.pr(90, "CcCc", AS_OF - timedelta(days=1), tickets=("DEMO-90",))
        fx.review_comment(90, "RrRr", 2)
        fx.story("DEMO-90", AS_OF - timedelta(days=4),
                 done=AS_OF - timedelta(days=2))
        cls.store = fx.write(cls.dir / "fixture.duckdb")
        cls.tenant = cls.store.stem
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
        with app_module.store_conn(cls.store) as con:
            bundle = app_module._analysis_bundle(con, cls.tenant, cls.store)
            cls.court = bundle.court
            cls.jira = bundle.jira(con)
            cls.python_page = app_module._delivery_payload(
                app_module._BundleInputs(bundle, con), cls.tenant, cls.store,
                1882, None)
        cls.window = ballcourt.window_from_events(cls.court, 1882.0)
        cls.handle = rust_compute._handle(
            str(cls.store), cls.tenant, app_module.CALENDAR_CONFIG,
            cls.dir, app_module.REPO_ROOT,
        )

    @classmethod
    def tearDownClass(cls):
        for patch in reversed(cls.patches):
            patch.stop()
        cls.tmp.cleanup()

    def test_the_page_carries_done_open_and_the_thread_counts(self):
        got = self.handle.delivery(
            window_us(self.window), None, None, None, None, True)
        self.assertEqual(got, self.python_page)
        # the fixture is chosen so both extras are non-empty
        self.assertEqual(got["done_open"]["count"], 1)
        self.assertEqual(got["done_open"]["rows"][0]["key"], "DEMO-90")
        self.assertEqual(got["done_open"]["rows"][0]["opened_after_close"], True)
        row = next(row for row in got["rows"] if row["number"] == 90)
        self.assertEqual(row["open_threads"], 1)
        self.assertEqual(got["calendar_id"], self.court.calendar_id)
