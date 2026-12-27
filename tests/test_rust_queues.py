"""The ported queue series against its golden and the people digest.

Compares the extension's queues() with the golden recorded from the retired
Python view on the synthetic fixture (both levels and a bucket), and checks
the people digest reads the same stream. Skips when the extension is absent.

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

from analysis import ballcourt
from server import app as app_module
from server import digest as digest_view
from server import rust_compute
from tests.support import golden, reference

EXTENSION = rust_compute.available()


def _build_store():
    from tests.support.store_fixture import build_store
    return build_store


def micros(value):
    return (value - datetime(1970, 1, 1)) // timedelta(microseconds=1)


@unittest.skipUnless(EXTENSION, "the msp_insights extension is not installed")
class RustQueueSeriesTests(unittest.TestCase):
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
            cls.delivery = app_module._delivery_payload(
                inputs, cls.tenant, cls.store, 1882, None)
        cls.window = ballcourt.window_from_events(cls.court, 1882.0)
        cls.handle = rust_compute._handle(str(cls.store), cls.tenant, cls.paths)

    @classmethod
    def tearDownClass(cls):
        for patch in reversed(cls.patches):
            patch.stop()
        cls.tmp.cleanup()

    def test_the_queue_payload_matches_the_golden(self):
        for level in ("person", "queue"):
            for bucket_hours in (None, 12.0):
                key = f"{level}:{bucket_hours if bucket_hours is not None else 'none'}"
                with self.subTest(level=level, bucket_hours=bucket_hours):
                    got = self.handle.queues(
                        (micros(self.window[0]), micros(self.window[1])),
                        None, level, bucket_hours, None,
                    )
                    want = self.GOLD["queues"][key]
                    self.assertEqual(golden.entry(got)["sha256"], want["sha256"], key)
                    self.assertEqual(golden.entry(got)["bytes"], want["bytes"], key)
                    self.assertEqual(sorted(got), want["keys"])

    def test_the_folded_legend_matches_the_python_definition(self):
        window = (micros(self.window[0]), micros(self.window[1]))
        got = self.handle.queues(window, None, "person", None, None, True)
        want = ballcourt.person_legend(self.court, self.jira.stories, window=self.window)
        self.assertEqual(got["legend"], want)
        self.assertIn("legend", got)

    def test_the_people_digest_reads_the_same_streams(self):
        rust_queues = self.handle.queues(
            (micros(self.window[0]), micros(self.window[1])),
            None, "person", None, None,
        )
        want = self.GOLD["queues"]["person:none"]
        self.assertEqual(golden.entry(rust_queues)["sha256"], want["sha256"])
        aging = self.GOLD["aging"]["people_story_live"]
        body = digest_view.people(
            tenant=self.tenant, court=self.court, delivery=self.delivery,
            aging=aging, jira=self.jira, days=1882, queues=rust_queues,
        )
        self.assertEqual(
            golden.entry(body, drop_clock=True),
            self.GOLD["people_queues"],
        )
