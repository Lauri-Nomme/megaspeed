"""The column-backed court adapter and the extension's two new reads.

Compares `server.rust_court.build` with the DuckDB-backed court on the pieces
the policy lab reads (sentinels, hours, the window, the interval/event
surface), runs `simulation.calibrate` on both, and checks the ported blocking
graph and the sentinel set. Skips when the extension is absent.

    python -m pytest tests/test_rust_court.py
"""

from __future__ import annotations

import importlib.util
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from analysis import ballcourt
from analysis import simulation as policy_lab
from server import app as app_module
from server import rust_compute
from tests.support import reference
from tests.support.engine_blocks import blocks_for
from server import rust_court

EXTENSION = rust_compute.available()


def _build_store():
    from tests.support.store_fixture import build_store
    return build_store


def micros(value):
    return (value - datetime(1970, 1, 1)) // timedelta(microseconds=1)


@unittest.skipUnless(EXTENSION, "the msp_insights extension is not installed")
class RustCourtAdapterTests(unittest.TestCase):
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
        cls.handle = rust_compute._handle(str(cls.store), cls.tenant, cls.paths)
        cls.adapter = rust_court.build(cls.handle, cls.window)

    @classmethod
    def tearDownClass(cls):
        for patch in reversed(cls.patches):
            patch.stop()
        cls.tmp.cleanup()

    def test_the_adapter_presents_the_court_the_lab_reads(self):
        self.assertEqual(len(self.adapter.prs), len(self.court.prs))
        self.assertEqual(len(self.adapter.intervals), len(self.court.intervals))
        self.assertEqual(self.adapter.sentinels, self.court.sentinels)
        self.assertEqual(self.adapter.bots, self.court.bots)
        self.assertEqual(self.adapter.snapshot, self.court.snapshot)
        self.assertEqual(self.adapter.hours_mode, self.court.hours_mode)
        self.assertEqual(self.adapter.assumption, self.court.assumption)
        self.assertEqual(
            ballcourt.window_from_events(self.adapter, 1882.0), self.window)
        for person in (None, *sorted(self.court.sentinels)):
            self.assertEqual(
                self.adapter.business_hours(person, *self.window),
                self.court.business_hours(person, *self.window),
            )

    def test_the_ported_analysis_agrees_on_the_adapter(self):
        from tests.support import golden
        gold = golden.load("small_parity.json")["batch"]["blocks"]
        blocks = self.handle.metrics(
            ["cycle_time", "flow_efficiency"],
            (micros(self.window[0]), micros(self.window[1])), None, None, None,
        )
        for name in ("cycle_time", "flow_efficiency"):
            with self.subTest(name=name):
                self.assertEqual(golden.entry(blocks[name]), gold[name])

    def test_the_lab_calibrates_identically(self):
        blocks = blocks_for(self.store, self.tenant, paths=self.paths)
        with app_module.store_conn(self.store) as con:
            want = policy_lab.calibrate(
                self.court, self.window, conn=con, blocks=blocks)
            got = policy_lab.calibrate(
                self.adapter, self.window, conn=con, blocks=blocks)
        self.assertEqual(got, want)

    def test_the_blocking_graph_matches_python(self):
        for level in ("queue", "person"):
            with self.subTest(level=level):
                want = app_module.analyse.blocking_graph(
                    self.court, level, self.window)
                got = self.handle.blocking_graph(
                    (micros(self.window[0]), micros(self.window[1])),
                    None, level, None,
                )
                self.assertEqual(got, want)

    def test_the_sentinels_match_the_court(self):
        self.assertEqual(
            sorted(self.handle.sentinels()), sorted(self.court.sentinels))

