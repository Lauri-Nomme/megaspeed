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
from tests.support import golden, reference
from tests.support.engine_blocks import blocks_for

EXTENSION = rust_compute.available()


def _build_store():
    from tests.support.store_fixture import build_store
    return build_store


def micros(value):
    return (value - datetime(1970, 1, 1)) // timedelta(microseconds=1)


@unittest.skipUnless(EXTENSION, "the msp_insights extension is not installed")
class RustStabilityTests(unittest.TestCase):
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
            cls.sizes = inputs.sizes
            cls.threads = inputs.threads
            cls.delivery = app_module._delivery_payload(
                inputs, cls.tenant, cls.store, 1882, None)
        cls.window = rules.window_for(cls.court, 1882, cls.jira)
        cls.handle = rust_compute._handle(str(cls.store), cls.tenant, cls.paths)

    @classmethod
    def tearDownClass(cls):
        for patch in reversed(cls.patches):
            patch.stop()
        cls.tmp.cleanup()

    def test_the_strip_matches_the_golden(self):
        for bucket in ("week", "sprint"):
            with self.subTest(bucket=bucket):
                got = self.handle.stability(
                    (micros(self.window[0]), micros(self.window[1])),
                    None, bucket, None,
                )
                want = self.GOLD["stability"][bucket]
                self.assertEqual(golden.entry(got)["sha256"], want["sha256"])
                self.assertEqual(golden.entry(got)["bytes"], want["bytes"])
                self.assertEqual(sorted(got), want["keys"])
                # the Python stability view is still a shipped reference view
                self.assertEqual(
                    golden.normalise(stability_view.payload(
                        self.court, self.jira, self.window, bucket=bucket)),
                    golden.normalise(got),
                )

    def test_the_digest_flow_uses_the_same_strip(self):
        span = self.window[1] - self.window[0]
        previous = (self.window[0] - span, self.window[0])
        kwargs = dict(
            tenant=self.tenant, court=self.court, jira=self.jira,
            window=self.window, previous_window=previous, days=1882,
        )
        body = digest_view.flow(path=self.store, **kwargs)
        self.assertEqual(
            golden.entry(body, drop_clock=True),
            self.GOLD["stability"]["flow_digest"],
        )

    def test_the_trend_matches_the_golden(self):
        blocks = blocks_for(self.store, self.tenant, paths=self.paths)
        for days in (1882, 28):
            window = rules.window_for(self.court, float(days), self.jira)
            for metric in ("flow_efficiency", "cycle_median", "on_time"):
                for bucket in ("week", "sprint"):
                    with self.subTest(days=days, metric=metric, bucket=bucket):
                        got = trend_view.trend(
                            self.court, self.jira, window,
                            metric=metric, bucket=bucket, blocks=blocks,
                        )
                        self.assertEqual(
                            golden.entry(got, drop_clock=True),
                            self.GOLD["trend"][
                                f"{days}:{metric}:{bucket}"],
                        )

    def test_the_trend_carries_the_same_strip(self):
        for bucket in ("week", "sprint"):
            with self.subTest(bucket=bucket):
                blocks = blocks_for(
                    self.store, self.tenant, paths=self.paths)
                want = trend_view.trend(
                    self.court, self.jira, self.window,
                    metric="flow_efficiency", bucket=bucket,
                    blocks=blocks,
                )
                strip = stability_view.payload(
                    self.court, self.jira, self.window, bucket=bucket)
                got = trend_view.trend(
                    self.court, self.jira, self.window,
                    metric="flow_efficiency", bucket=bucket,
                    blocks=blocks, stability=strip,
                )
                self.assertEqual(got, want)
