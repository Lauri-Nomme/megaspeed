"""The ported queue series and the two views that read it.

Compares `ballcourt.queue_series` with the extension's queues() on the
synthetic fixture (both levels), pins the wrapper's fallback, and checks the
people digest reads the same streams. Skips when the extension is absent.

    python -m pytest tests/test_rust_queues.py
"""

from __future__ import annotations

import importlib.util
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from analysis import aging as aging_view
from analysis import ballcourt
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
class RustQueueSeriesTests(unittest.TestCase):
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
            cls.delivery = app_module._delivery_payload(
                app_module._BundleInputs(bundle, con), cls.tenant, cls.store,
                1882, None)
        cls.window = ballcourt.window_from_events(cls.court, 1882.0)
        cls.handle = rust_compute._handle(
            str(cls.store), cls.tenant, app_module.CALENDAR_CONFIG,
            cls.dir, app_module.REPO_ROOT,
        )

    @classmethod
    def tearDownClass(cls):
        for patch in reversed(cls.patches):
            patch.stop()
        cls.tmp.cleanup()

    def test_the_queue_payload_matches_python(self):
        for level in ("person", "queue"):
            for bucket_hours in (None, 12.0):
                with self.subTest(level=level, bucket_hours=bucket_hours):
                    want = ballcourt.queue_series(
                        self.court, level, self.window, bucket_hours)
                    got = self.handle.queues(
                        (micros(self.window[0]), micros(self.window[1])),
                        None, level, bucket_hours, None,
                    )
                    self.assertEqual(got, want)

    def test_the_wrapper_falls_back_when_the_flag_is_off(self):
        with mock.patch.dict(os.environ, {rust_compute.FLAG: "0"}):
            self.assertIsNone(rust_compute.queues(
                window=self.window, tenant=self.tenant, path=self.store,
            ))

    def test_the_people_digest_reads_the_same_streams(self):
        python_queues = ballcourt.queue_series(self.court, "person", self.window)
        rust_queues = self.handle.queues(
            (micros(self.window[0]), micros(self.window[1])),
            None, "person", None, None,
        )
        self.assertEqual(rust_queues, python_queues)
        aging = aging_view.payload(
            self.court, self.jira, kind="story", only="live",
            window=aging_view.window_for(self.court, self.jira, 1882.0),
        )
        kwargs = dict(
            tenant=self.tenant, court=self.court, delivery=self.delivery,
            aging=aging, jira=self.jira, days=1882,
        )
        self.assertEqual(
            digest_view.people(queues=python_queues, **kwargs),
            digest_view.people(queues=rust_queues, **kwargs),
        )
