"""The batched metrics call and the digests' switched metric reads.

The extension's `metrics(names, window=...)` builds one substrate for every
requested block; the digest functions call it once per window and fall back to
the Python metrics when it is unavailable. These tests compare both against the
Python calls on the synthetic fixture and skip when the extension is absent.

    python -m pytest tests/test_rust_batch.py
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
    return int(
        (value - datetime(1970, 1, 1)).total_seconds() * 1_000_000
        + value.microsecond
    )


@unittest.skipUnless(EXTENSION, "the msp_insights extension is not installed")
class RustBatchMetricsTests(unittest.TestCase):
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

    def test_the_batched_blocks_equal_the_python_blocks(self):
        names = [
            "cycle_time", "flow_efficiency", "rework_loops",
            "waiting_time_decomposition", "time_to_first_review",
            "pr_size", "review_cost", "comment_tax", "worklog_cross_check",
            "conformance", "rebase_waste",
        ]
        blocks = self.handle.metrics(
            names, (micros(self.window[0]), micros(self.window[1])),
            None, None, None,
        )
        python = {
            "cycle_time": rules.cycle_time(self.court, self.window),
            "flow_efficiency": rules.flow_efficiency(self.court, self.window),
            "rework_loops": rules.rework_loops(self.court, self.window),
            "waiting_time_decomposition":
                jira_analysis.waiting_time_decomposition(
                    self.court, self.jira, self.window),
            "time_to_first_review":
                rules.time_to_first_review(self.court, self.window),
            "pr_size": rules.pr_size(self.court, self.window, self.sizes),
            "review_cost": rules.review_cost(self.court, self.window),
            "comment_tax": rules.comment_tax(
                self.court, self.threads, self.window),
            "worklog_cross_check": jira_analysis.worklog_cross_check(
                self.court, self.jira, self.window),
            "conformance": rules.conformance(self.court, self.window),
            "rebase_waste": rules.rebase_waste(self.court, self.window),
        }
        for name, want in python.items():
            self.assertEqual(blocks[name], want, name)

    def test_an_unported_name_is_a_valueerror_and_the_wrapper_falls_back(self):
        with self.assertRaises(ValueError):
            self.handle.metrics(
                ["not_a_metric"],
                (micros(self.window[0]), micros(self.window[1])),
                None, None, None,
            )
        with mock.patch.dict(os.environ, {rust_compute.FLAG: "1"}):
            with self.assertLogs("megaspeed.rust_compute", level="WARNING") as logs:
                self.assertIsNone(rust_compute.metrics(
                    names=["not_a_metric"], tenant=self.tenant, path=self.store,
                    window=self.window,
                ))
        self.assertTrue(any("batched metrics refused" in line for line in logs.output))

    def test_the_digest_metric_reads_match_the_python_path(self):
        span = self.window[1] - self.window[0]
        previous = (self.window[0] - span, self.window[0])
        cases = [
            (digest_view.flow, dict(
                tenant=self.tenant, court=self.court, jira=self.jira,
                window=self.window, previous_window=previous, days=1882,
            )),
            (digest_view.reviews, dict(
                tenant=self.tenant, court=self.court, jira=self.jira,
                sizes=self.sizes, window=self.window, days=1882,
            )),
            (digest_view.worklog, dict(
                tenant=self.tenant, court=self.court, jira=self.jira,
                window=self.window, days=1882,
            )),
            (digest_view.hygiene, dict(
                tenant=self.tenant, court=self.court, jira=self.jira,
                threads=self.threads, delivery=self.delivery,
                window=self.window, days=1882,
            )),
        ]
        for function, kwargs in cases:
            with self.subTest(function.__name__):
                with mock.patch.dict(os.environ, {rust_compute.FLAG: "0"}):
                    python_body = function(**kwargs)
                with mock.patch.dict(os.environ, {rust_compute.FLAG: "1"}):
                    rust_body = function(path=self.store, **kwargs)
                self.assertEqual(python_body, rust_body)
