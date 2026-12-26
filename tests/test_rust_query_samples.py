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
from server import query_layer
from tests.support import reference
from server import rust_compute

EXTENSION = rust_compute.available()


def _build_store():
    from tests.support.store_fixture import build_store
    return build_store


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
            inputs = reference.build(con)
            cls.court = inputs.court
            cls.jira = inputs.jira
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
                want = facts.emit(metric, self.court, self.jira, self.window, kind)
                with rust_compute.query_session(
                        self.tenant, self.store, (metric,)):
                    got = facts.emit(
                        metric, self.court, self.jira, self.window, kind)
                self.assertEqual(got, want)
                self.assertEqual(got.available, want.available)
                self.assertEqual(got.reason, want.reason)

    def test_a_multi_metric_batch_is_one_fetch(self):
        """Two metrics in one session share the handle's batch."""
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
        self.assertIsNone(rust_compute.query_samples(
            facts.RUST_SAMPLES, self.window))
        # and a plain emit without a session is the Python path
        again = facts.emit("cycle", self.court, self.jira, self.window, "created")
        self.assertTrue(again.available)


@unittest.skipUnless(EXTENSION, "the msp_insights extension is not installed")
class SampleOnlyQueryTests(unittest.TestCase):
    """The fast path: a sample-only document never builds the DuckDB bundle."""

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
            inputs = reference.build(con)
            cls.court = inputs.court
            cls.jira = inputs.jira

    @classmethod
    def tearDownClass(cls):
        for patch in reversed(cls.patches):
            patch.stop()
        cls.tmp.cleanup()

    def test_the_guard_takes_the_sampled_documents_only(self):
        sample = {
            "shape": "aggregate",
            "metrics": [{"name": "wip", "aggs": ["count"]}],
            "window": {"days": 1882},
        }
        self.assertTrue(app_module._sample_document(sample))
        self.assertTrue(app_module._sample_document({
            **sample, "group_by": [{"dim": "person"}]}))
        # metrics the samples do not build
        self.assertFalse(app_module._sample_document({
            **sample, "metrics": [{"name": "rounds", "aggs": ["count"]}]}))
        # dimensions that need the court/ticket layer
        self.assertFalse(app_module._sample_document({
            **sample, "group_by": [{"dim": "epic"}]}))
        # clip, reference and the annotation compare read the court
        self.assertFalse(app_module._sample_document({**sample, "clip": True}))
        self.assertFalse(app_module._sample_document({
            **sample, "reference": {"metric": "cycle", "population": "all",
                                    "threshold": 1}}))
        # not a sample shape
        self.assertFalse(app_module._sample_document({
            "shape": "rows", "entity": "pr", "fields": ["pr"]}))

    def test_the_fast_path_matches_the_bundle(self):
        document = {
            "shape": "aggregate",
            "metrics": [{"name": "wip", "aggs": ["count", "mean"]}],
            "window": {"days": 1882},
            "group_by": [{"dim": "person"}],
        }
        app_module._query_result_cache.clear()
        fast = app_module._query_sample_envelope(
            document, self.tenant, self.store, "request", ["wip"])
        full = query_layer.execute(
            document, court=self.court, data=self.jira,
            snapshot=self.court.snapshot, tenant=self.tenant,
        )
        for body in (fast, full):
            for key in ("query_id", "server_ms", "bytes"):
                body.pop(key, None)
        self.assertEqual(fast, full)

