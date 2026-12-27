"""The ported sprint portfolio and the digest view that presents it.

Compares the extension's `sprint_portfolio()` and sprint lens with the golden
recorded from the retired Python reference on the synthetic fixture, and checks
`/api/digest/sprints`' view reads the same payload. Skips when the extension is absent.

    python -m pytest tests/test_rust_sprint_portfolio.py
"""

from __future__ import annotations

import importlib.util
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from analysis import jira as jira_analysis
from analysis import rules as insights_rules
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


@unittest.skipUnless(EXTENSION, "the msp_insights extension is not installed")
class RustSprintPortfolioTests(unittest.TestCase):
    GOLD = golden.load("small_parity.json")["portfolio"]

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
        cls.window = insights_rules.window_for(cls.court, 1882.0, cls.jira)
        cls.handle = rust_compute._handle(str(cls.store), cls.tenant, cls.paths)

    @classmethod
    def tearDownClass(cls):
        for patch in reversed(cls.patches):
            patch.stop()
        cls.tmp.cleanup()

    def _window(self, days):
        if days is None:
            return self.window
        return insights_rules.window_for(self.court, days, self.jira)

    def _span(self, window):
        return (micros(window[0]), micros(window[1]))

    def test_the_portfolio_matches_the_golden(self):
        for key, days in (("1882", 1882.0), ("28", 28.0), ("all", None)):
            window = self._window(days)
            with self.subTest(days=key):
                got = self.handle.sprint_portfolio(
                    self._span(window), None, None,
                )
                want = self.GOLD["windows"][key]["portfolio"]
                self.assertEqual(golden.entry(got)["sha256"], want["sha256"])
                self.assertEqual(golden.entry(got)["bytes"], want["bytes"])

    def test_the_sprint_lens_matches_the_golden(self):
        """The lens payload (bands, scope, carry-over, at-risk) across windows."""
        for key, days in (("1882", 1882.0), ("28", 28.0), ("all", None)):
            window = self._window(days)
            with self.subTest(days=key):
                got = self.handle.sprints(
                    self._span(window), None, None,
                )
                want = self.GOLD["windows"][key]
                self.assertEqual(
                    golden.entry(got)["sha256"], want["lens"]["sha256"])
                self.assertEqual(
                    golden.entry(got)["bytes"], want["lens"]["bytes"])
                self.assertEqual(got["count"], len(got["sprints"]))
                self.assertEqual(len(got["sprints"]), want["bands"])
                portfolio = self.handle.sprint_portfolio(
                    self._span(window), None, None, days is not None,
                )
                self.assertEqual(
                    portfolio["current"], got["active"],
                    "the active sprint is the same answer in both payloads",
                )

    def test_the_outcome_facts_match_the_golden(self):
        """The minimal SprintFacts map the Python views read (recorded from
        the Python sprint_outcomes before it was retired)."""
        want = golden.load("small_parity.json")["sprint_outcomes"]
        got = rust_compute.sprint_outcomes(
            tenant=self.tenant, path=self.store, paths=self.paths)
        self.assertEqual(golden.normalise(got), want)

    def test_the_filtered_portfolio_matches_the_sprint_route(self):
        """`bands_in_window` is the route's own filter over the lens bands."""
        for key, days in (("1882", 1882.0), ("28", 28.0)):
            window = self._window(days)
            lens = self.handle.sprints(self._span(window), None, None)
            bands = lens.get("sprints") or []
            bands = app_module._sprint_bands_in_window(bands, window)
            with self.subTest(days=key):
                got = self.handle.sprint_portfolio(
                    self._span(window), None, None, True)
                want = self.GOLD["windows"][key]["filtered"]
                self.assertEqual(golden.entry(got)["sha256"], want["sha256"])
                self.assertEqual(golden.entry(got)["bytes"], want["bytes"])
                self.assertEqual(got["rows_total"], len(got["rows"]))
                unfiltered = self.handle.sprint_portfolio(
                    self._span(window), None, None, False)
                self.assertLessEqual(got["rows_total"], unfiltered["rows_total"])
                port = self.GOLD["windows"][key]["portfolio"]
                self.assertEqual(
                    golden.entry(unfiltered)["sha256"], port["sha256"])

    def test_the_digest_reads_the_same_portfolio(self):
        got = self.handle.sprint_portfolio(
            self._span(self.window), None, None,
        )
        page = digest_view.sprints(
            portfolio=got, tenant=self.tenant, court=self.court,
            jira=self.jira, days=1882,
        )
        self.assertEqual(
            golden.entry(page, drop_clock=True),
            self.GOLD["digest_page"],
        )

