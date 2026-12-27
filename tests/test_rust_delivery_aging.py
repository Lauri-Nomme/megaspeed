"""The ported delivery list and aging payload against checked-in goldens.

The extension's delivery list (including the prd/102 person/direction filter)
and aging payload (both kinds, a stage, the mode and the limit) are compared
with ``tests/support/golden/small_parity.json``, recorded from the retired
Python views on the synthetic fixture. The people digest is checked on the
same payloads. Skips when the extension is absent.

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
from tests.support import golden, reference

EXTENSION = rust_compute.available()


def _build_store():
    from tests.support.store_fixture import build_store
    return build_store


def micros(value):
    return (value - datetime(1970, 1, 1)) // timedelta(microseconds=1)


def window_us(window):
    return (micros(window[0]), micros(window[1]))


@unittest.skipUnless(EXTENSION, "the msp_insights extension is not installed")
class RustDeliveryAgingTests(unittest.TestCase):
    GOLD = golden.load("small_parity.json")

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name).resolve()
        cls.store = _build_store()(cls.dir / "fixture.duckdb")
        cls.tenant = cls.store.stem
        cls.paths = rust_compute.Paths(
            calendar=app_module.CALENDAR_CONFIG, data_dir=cls.dir,
            service_root=app_module.REPO_ROOT,
        )
        cls.patches = [
            mock.patch.object(app_module, "TENANTS_DIR", cls.dir),
            mock.patch.object(app_module, "DEFAULT_TENANT", ""),
            mock.patch.object(app_module, "LOG", False),
        ]
        for patch in cls.patches:
            patch.start()
        with app_module.store_conn(cls.store) as con:
            inputs = reference.build(con, paths=cls.paths)
            cls.court = inputs.court
            cls.jira = inputs.jira
        cls.window = ballcourt.window_from_events(cls.court, 1882.0)
        cls.aging_window = aging_view.window_for(cls.court, cls.jira, 1882.0)
        cls.handle = rust_compute._handle(str(cls.store), cls.tenant, cls.paths)

    @classmethod
    def tearDownClass(cls):
        for patch in reversed(cls.patches):
            patch.stop()
        cls.tmp.cleanup()

    def test_the_delivery_payload_matches_the_golden(self):
        cases = self.GOLD["delivery"]["cases"]
        self.assertTrue(cases)
        for case in cases:
            with self.subTest(person=case["person"],
                              direction=case["direction"]):
                got = self.handle.delivery(
                    window_us(self.window), None, None,
                    case["person"], case["direction"],
                )
                self.assertEqual(golden.normalise(got), case["payload"])

    def test_the_page_matches_the_route_golden(self):
        """`page=True` is the whole body the route assembles."""
        for days in (1882, 28):
            window = ballcourt.window_from_events(self.court, float(days))
            with self.subTest(days=days):
                got = self.handle.delivery(
                    window_us(window), None, None, None, None, True,
                )
                self.assertEqual(
                    golden.normalise(got),
                    self.GOLD["delivery"]["page"][str(days)],
                )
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
        # the wrapper re-raises it; the route turns it into the 404 body
        with self.assertRaises(LookupError):
            rust_compute.delivery(
                window=self.window, person="ZZZZ", page=True,
                tenant=self.tenant, path=self.store, paths=self.paths,
            )

    def test_the_aging_payload_matches_the_golden(self):
        cases = self.GOLD["aging"]["cases"]
        self.assertEqual(len(cases), 7)
        for case in cases:
            with self.subTest(kind=case["kind"], stage=case["stage"],
                              only=case["only"], limit=case["limit"],
                              mode=case["mode"]):
                got = self.handle.aging(
                    window_us(self.aging_window), None, case["kind"],
                    case["stage"], case["only"], case["limit"],
                    case["mode"], None,
                )
                self.assertEqual(golden.normalise(got), case["payload"])

    def test_an_unknown_stage_is_the_python_refusal(self):
        with self.assertRaises(ValueError):
            rust_compute.aging(
                window=self.aging_window, stage="nope", tenant=self.tenant,
                path=self.store, paths=self.paths,
            )

    def test_the_people_digest_reads_the_same_payloads(self):
        page = self.handle.delivery(
            window_us(self.window), None, None, None, None, True,
        )
        aging = self.handle.aging(
            window_us(self.aging_window), None, "story", None, "live", None,
            None, None,
        )
        queues = self.handle.queues(
            window_us(self.window), None, "person", None, None,
        )
        body = digest_view.people(
            tenant=self.tenant, court=self.court, delivery=page,
            aging=aging, jira=self.jira, days=1882, queues=queues,
        )
        self.assertEqual(
            golden.entry(body, drop_clock=True),
            self.GOLD["delivery"]["people"],
        )


@unittest.skipUnless(EXTENSION, "the msp_insights extension is not installed")
class RustDeliveryPageTests(unittest.TestCase):
    GOLD = golden.load("small_parity.json")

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
        cls.paths = rust_compute.Paths(
            calendar=app_module.CALENDAR_CONFIG, data_dir=cls.dir,
            service_root=app_module.REPO_ROOT,
        )
        cls.patches = [
            mock.patch.object(app_module, "TENANTS_DIR", cls.dir),
            mock.patch.object(app_module, "DEFAULT_TENANT", ""),
            mock.patch.object(app_module, "LOG", False),
        ]
        for patch in cls.patches:
            patch.start()
        with app_module.store_conn(cls.store) as con:
            inputs = reference.build(con, paths=cls.paths)
            cls.court = inputs.court
            cls.jira = inputs.jira
            cls.window = ballcourt.window_from_events(cls.court, 1882.0)
        cls.handle = rust_compute._handle(str(cls.store), cls.tenant, cls.paths)

    @classmethod
    def tearDownClass(cls):
        for patch in reversed(cls.patches):
            patch.stop()
        cls.tmp.cleanup()

    def test_the_page_carries_done_open_and_the_thread_counts(self):
        got = self.handle.delivery(
            window_us(self.window), None, None, None, None, True)
        self.assertEqual(
            golden.normalise(got), self.GOLD["delivery"]["page_custom"])
        # the fixture is chosen so both extras are non-empty
        self.assertEqual(got["done_open"]["count"], 1)
        self.assertEqual(got["done_open"]["rows"][0]["key"], "DEMO-90")
        self.assertEqual(got["done_open"]["rows"][0]["opened_after_close"], True)
        row = next(row for row in got["rows"] if row["number"] == 90)
        self.assertEqual(row["open_threads"], 1)
        self.assertEqual(got["calendar_id"], self.court.calendar_id)
