"""The batched metrics call and the digests' metric reads.

The extension's `metrics(names, window=...)` builds one substrate for every
requested block; the digest functions call it once per window. These tests
compare the batched blocks and the four digest bodies with the checked-in
goldens recorded from the retired Python implementation, and skip when the
extension is absent.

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
from tests.support import golden, reference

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
    GOLD = golden.load("small_parity.json")["batch"]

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

    def test_the_batched_blocks_match_the_goldens(self):
        names = list(self.GOLD["blocks"])
        blocks = self.handle.metrics(
            names, (micros(self.window[0]), micros(self.window[1])),
            None, None, None,
        )
        for name in names:
            with self.subTest(block=name):
                self.assertEqual(
                    golden.entry(blocks[name]),
                    self.GOLD["blocks"][name], name)

    def test_the_pr_size_distribution_matches_the_golden(self):
        want = golden.load("small_parity.json")["pr_size_distribution"]
        got = rust_compute.pr_size_distribution(
            tenant=self.tenant, path=self.store,
            window=app_module.insights_rules.window_for(
                self.court, None, self.jira),
            paths=self.paths,
        )
        self.assertEqual(golden.normalise(got), want)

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

    def test_the_digest_metric_reads_match_the_goldens(self):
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
                body = function(path=self.store, **kwargs)
                self.assertEqual(
                    golden.entry(body, drop_clock=True),
                    self.GOLD["digests"][function.__name__],
                )
