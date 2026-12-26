"""The stability strip: the ported payload and the consumers' switch.

The strip is the first analysis (not a view) that moved to Rust. These tests
compare it with `analysis.stability.payload` on the synthetic fixture, pin the
wrapper's fallback, and compare the digest/trend views with the Python path.
The class skips when the extension is not installed.

    python -m pytest tests/test_rust_stability.py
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
from analysis import rules
from analysis import stability as stability_view
from analysis import trend as trend_view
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
class RustStabilityTests(unittest.TestCase):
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
            cls.sizes = bundle.sizes(con)
            cls.threads = bundle.threads(con)
            cls.delivery = app_module._delivery_payload(
                app_module._BundleInputs(bundle, con), cls.tenant, cls.store,
                1882, None)
        cls.window = rules.window_for(cls.court, 1882, cls.jira)
        cls.handle = rust_compute._handle(
            str(cls.store), cls.tenant, app_module.CALENDAR_CONFIG,
            cls.dir, app_module.REPO_ROOT,
        )

    @classmethod
    def tearDownClass(cls):
        for patch in reversed(cls.patches):
            patch.stop()
        cls.tmp.cleanup()

    def test_the_strip_matches_the_python_payload(self):
        for bucket in ("week", "sprint"):
            with self.subTest(bucket=bucket):
                want = stability_view.payload(
                    self.court, self.jira, self.window, bucket=bucket)
                got = self.handle.stability(
                    (micros(self.window[0]), micros(self.window[1])),
                    None, bucket, None,
                )
                self.assertEqual(got, want)

    def test_the_wrapper_falls_back_when_the_flag_is_off(self):
        with mock.patch.dict(os.environ, {rust_compute.FLAG: "0"}):
            self.assertIsNone(rust_compute.stability(
                window=self.window, tenant=self.tenant, path=self.store,
            ))

    def test_the_digest_flow_uses_the_same_strip(self):
        span = self.window[1] - self.window[0]
        previous = (self.window[0] - span, self.window[0])
        kwargs = dict(
            tenant=self.tenant, court=self.court, jira=self.jira,
            window=self.window, previous_window=previous, days=1882,
        )
        with mock.patch.dict(os.environ, {rust_compute.FLAG: "0"}):
            python_body = digest_view.flow(**kwargs)
        with mock.patch.dict(os.environ, {rust_compute.FLAG: "1"}):
            rust_body = digest_view.flow(path=self.store, **kwargs)
        self.assertEqual(python_body, rust_body)

    def test_the_trend_carries_the_same_strip(self):
        for bucket in ("week", "sprint"):
            with self.subTest(bucket=bucket):
                want = trend_view.trend(
                    self.court, self.jira, self.window,
                    metric="flow_efficiency", bucket=bucket,
                )
                strip = stability_view.payload(
                    self.court, self.jira, self.window, bucket=bucket)
                got = trend_view.trend(
                    self.court, self.jira, self.window,
                    metric="flow_efficiency", bucket=bucket,
                    stability=strip,
                )
                self.assertEqual(got, want)
