"""The batched metrics call and the digests' switched metric reads.

The extension's `metrics(names, window=...)` builds one substrate for every
requested block; the digest functions call it once per window and fall back to
the Python metrics when it is unavailable. These tests compare both against the
Python calls on the synthetic fixture and skip when the extension is absent.

    python -m pytest tests/test_rust_batch.py
"""

from __future__ import annotations

from tests.support import insights_reference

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
from tests.support import reference

EXTENSION = rust_compute.available()


def _build_store():
    from tests.support.store_fixture import build_store
    return build_store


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
            "conformance": insights_reference.conformance(self.court, self.window),
            "rebase_waste": insights_reference.rebase_waste(self.court, self.window),
        }
        for name, want in python.items():
            self.assertEqual(blocks[name], want, name)

    def test_an_unported_name_is_a_refusal_not_a_python_metric(self):
        with self.assertRaises(ValueError):
            self.handle.metrics(
                ["not_a_metric"],
                (micros(self.window[0]), micros(self.window[1])),
                None, None, None,
            )
        with self.assertRaises(rust_compute.EngineUnavailable) as caught:
            rust_compute.metrics(
                names=["not_a_metric"], tenant=self.tenant, path=self.store,
                window=self.window, paths=self.paths,
            )
        self.assertIn("not ported", caught.exception.reason)
        self.assertFalse(caught.exception.retryable)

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
                # the production caller passes the extension's keys; the Python
                # function is the oracle here, so this comparison still checks
                # the batched reads against it (and pins that the digest has no
                # Python `done_keys` fallback of its own)
                done=jira_analysis.done_keys(self.jira),
            )),
        ]
        for function, kwargs in cases:
            with self.subTest(function.__name__):
                python_body = function(**kwargs)
                rust_body = function(path=self.store, **kwargs)
                self.assertEqual(python_body, rust_body)
