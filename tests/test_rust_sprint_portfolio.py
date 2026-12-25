"""The ported sprint portfolio and the digest view that presents it.

Compares `server.app._sprint_portfolio` (the sprint lens plus the two cycle
trends) with the extension's `sprint_portfolio()` on the synthetic fixture,
pins the wrapper's fallback, and checks `/api/digest/sprints`' view reads the
same payload. Skips when the extension is absent.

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

EXTENSION = rust_compute.available()


def _build_store():
    path = Path(__file__).with_name("test_analysis_cache.py")
    spec = importlib.util.spec_from_file_location("_analysis_cache_fixture", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.build_store


def micros(value):
    return (value - datetime(1970, 1, 1)) // timedelta(microseconds=1)


@unittest.skipUnless(EXTENSION, "the msp_insights extension is not installed")
class RustSprintPortfolioTests(unittest.TestCase):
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
        cls.window = insights_rules.window_for(cls.court, 1882.0, cls.jira)
        cls.handle = rust_compute._handle(
            str(cls.store), cls.tenant, app_module.CALENDAR_CONFIG,
            cls.dir, app_module.REPO_ROOT,
        )

    @classmethod
    def tearDownClass(cls):
        for patch in reversed(cls.patches):
            patch.stop()
        cls.tmp.cleanup()

    def _python(self, window=None):
        window = window or self.window
        lens = jira_analysis.sprints(self.court, self.jira, window)
        return app_module._sprint_portfolio(
            self.court, self.jira, window, lens.get("sprints") or [])

    def test_the_portfolio_matches_python(self):
        for days in (1882.0, 28.0):
            window = insights_rules.window_for(self.court, days, self.jira)
            with self.subTest(days=days):
                want = self._python(window)
                got = self.handle.sprint_portfolio(
                    (micros(window[0]), micros(window[1])), None, None,
                )
                self.assertEqual(got, want)

    def test_the_sprint_lens_matches_python(self):
        """The lens payload (bands, scope, carry-over, at-risk) across windows."""
        for days in (1882.0, 28.0, None):
            window = insights_rules.window_for(self.court, days, self.jira)
            with self.subTest(days=days):
                want = jira_analysis.sprints(self.court, self.jira, window)
                got = self.handle.sprints(
                    (micros(window[0]), micros(window[1])), None, None,
                )
                self.assertEqual(got, want)
                self.assertEqual(got["count"], len(got["sprints"]))
                # the lens and the portfolio read the same bands
                portfolio = self.handle.sprint_portfolio(
                    (micros(window[0]), micros(window[1])), None, None,
                    days is not None,
                )
                self.assertEqual(
                    portfolio["current"], got["active"],
                    "the active sprint is the same answer in both payloads",
                )

    def test_the_filtered_portfolio_matches_the_sprint_route(self):
        """`bands_in_window` is the route's own filter over the lens bands."""
        for days in (1882.0, 28.0, None):
            window = insights_rules.window_for(self.court, days, self.jira)
            lens = jira_analysis.sprints(self.court, self.jira, window)
            bands = lens.get("sprints") or []
            if days is not None:
                bands = app_module._sprint_bands_in_window(bands, window)
            with self.subTest(days=days):
                want = app_module._sprint_portfolio(
                    self.court, self.jira, window, bands)
                got = self.handle.sprint_portfolio(
                    (micros(window[0]), micros(window[1])), None, None,
                    days is not None,
                )
                self.assertEqual(got, want)
                self.assertEqual(got["rows_total"], len(got["rows"]))
                # the filter is a real restriction: the windowed answer is
                # never larger than the unfiltered one
                unfiltered = self.handle.sprint_portfolio(
                    (micros(window[0]), micros(window[1])), None, None, False)
                self.assertLessEqual(got["rows_total"], unfiltered["rows_total"])

    def test_the_digest_reads_the_same_portfolio(self):
        want = self._python()
        got = self.handle.sprint_portfolio(
            (micros(self.window[0]), micros(self.window[1])), None, None,
        )
        kwargs = dict(
            tenant=self.tenant, court=self.court, jira=self.jira, days=1882,
        )
        self.assertEqual(
            digest_view.sprints(portfolio=want, **kwargs),
            digest_view.sprints(portfolio=got, **kwargs),
        )

    def test_the_wrapper_falls_back_when_the_flag_is_off(self):
        with mock.patch.dict(os.environ, {rust_compute.FLAG: "0"}):
            self.assertIsNone(rust_compute.sprint_portfolio(
                window=self.window, tenant=self.tenant, path=self.store,
            ))
