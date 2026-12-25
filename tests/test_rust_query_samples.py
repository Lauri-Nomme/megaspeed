"""The query layer's ported sample emitters.

Compares `analysis.query_facts.emit` with the extension's `query_samples` for
every ported metric (window, cohort, value and dims), and pins the wrapper's
fallback outside a query session. Skips when the extension is absent.

    python -m pytest tests/test_rust_query_samples.py
"""

from __future__ import annotations

import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from analysis import query_facts as facts
from analysis import query_registry as registry
from analysis import ballcourt
from server import app as app_module
from server import rust_compute

EXTENSION = rust_compute.available()


def _build_store():
    path = Path(__file__).with_name("test_analysis_cache.py")
    spec = importlib.util.spec_from_file_location("_analysis_cache_fixture", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.build_store


@unittest.skipUnless(EXTENSION, "the msp_insights extension is not installed")
class RustQuerySampleTests(unittest.TestCase):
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
            mock.patch.object(facts, "SAMPLE_SOURCE", rust_compute.query_samples),
        ]
        for patch in cls.patches:
            patch.start()
        with app_module.store_conn(cls.store) as con:
            bundle = app_module._analysis_bundle(con, cls.tenant, cls.store)
            cls.court = bundle.court
            cls.jira = bundle.jira(con)
        cls.window = ballcourt.window_from_events(cls.court, 1882.0)

    @classmethod
    def tearDownClass(cls):
        for patch in reversed(cls.patches):
            patch.stop()
        cls.tmp.cleanup()

    def test_every_portable_metric_matches_python(self):
        for metric in facts.RUST_SAMPLES:
            kind = registry.METRICS[metric]["default_window_kind"]
            with self.subTest(metric=metric):
                with mock.patch.dict(os.environ, {rust_compute.FLAG: "0"}):
                    want = facts.emit(metric, self.court, self.jira, self.window, kind)
                with mock.patch.dict(os.environ, {rust_compute.FLAG: "1"}):
                    with rust_compute.query_session(
                            self.tenant, self.store, (metric,)):
                        got = facts.emit(
                            metric, self.court, self.jira, self.window, kind)
                self.assertEqual(got, want)
                self.assertEqual(got.available, want.available)
                self.assertEqual(got.reason, want.reason)

    def test_a_multi_metric_batch_is_one_fetch(self):
        """Two metrics in one session share the handle's batch."""
        with mock.patch.dict(os.environ, {rust_compute.FLAG: "1"}):
            with mock.patch.object(
                    rust_compute, "_handle", wraps=rust_compute._handle) as spy:
                with rust_compute.query_session(
                        self.tenant, self.store, ("cycle", "throughput")):
                    facts.emit("cycle", self.court, self.jira, self.window, "created")
                    facts.emit(
                        "throughput", self.court, self.jira, self.window, "closed_in")
                # one handle resolution for both metrics
                self.assertEqual(spy.call_count, 1)

    def test_the_source_answers_none_outside_a_session(self):
        with mock.patch.dict(os.environ, {rust_compute.FLAG: "1"}):
            self.assertIsNone(rust_compute.query_samples(
                facts.RUST_SAMPLES, self.window))
        # and a plain emit without a session is the Python path
        with mock.patch.dict(os.environ, {rust_compute.FLAG: "0"}):
            again = facts.emit("cycle", self.court, self.jira, self.window, "created")
        self.assertTrue(again.available)
