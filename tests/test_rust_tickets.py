"""The ticket/epic pages on the column adapters, against the Python loader.

`/api/ticket`, `/api/epic`, `/api/epics` and the two digests now read a court
and a `JiraData` rebuilt from the extension's columns; there is no bundle to
compare against any more (the loaders live in `tests/support/court_fixture.py`
as the independent reference). These tests pin:

* the three payloads equal the ones the Python loader objects produce;
* the adapter's inputs carry the loader's objects (stories, PRs, events);
* the route opens no DuckDB connection once the adapters are cached.

Skips when the extension is absent.

    python -m pytest tests/test_rust_tickets.py
"""

from __future__ import annotations

from tests.support import insights_reference

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from analysis import rules as insights_rules
from analysis import tickets as ticket_view
from server import app as app_module
from server import rust_compute
from tests.support import court_fixture
from tests.support import reference
from tests.support.store_fixture import build_store

EXTENSION = rust_compute.available()


def _drop_caches() -> None:
    app_module._ticket_cache.clear()
    app_module._epic_cache.clear()
    app_module._epics_cache.clear()


class _ReferenceInputs:
    """The Python loader's objects, shaped like `StoreInputs` for the views."""

    adapted = False

    def __init__(self, court, jira, threads, sizes, benchmarks, epic_actors):
        self.court = court
        self.jira = jira
        self.threads = threads
        self.open_threads = threads
        self.sizes = sizes
        self.epic_actors = epic_actors
        self._benchmarks = benchmarks

    @property
    def bots(self):
        return self.court.bots

    @property
    def gaps(self):
        return self.jira

    def benchmarks(self):
        return self._benchmarks


@unittest.skipUnless(EXTENSION, "the msp_insights extension is not installed")
class RustTicketAdapterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name).resolve()
        cls.store = build_store(cls.dir / "fixture.duckdb")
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
            cls.court = court_fixture.load(
                con, calendar=reference.calendar(cls.tenant))
            cls.jira = court_fixture.load_jira(con, cls.court)
            cls.threads = insights_reference.load_threads(con)
            cls.sizes = insights_rules.load_pr_sizes(con)
            cls.benchmarks = ticket_view.benchmark_cohorts(cls.court, cls.jira)
            cls.key = cls.jira.stories[0].key
            cls.epic = cls.jira.stories[0].epic_key
            cls.epic_actors = {
                str(object_id): actor
                for object_id, actor in con.execute(
                    "SELECT object_id, actor FROM objects"
                    " WHERE object_type = 'EPIC' AND actor IS NOT NULL"
                ).fetchall()
            }

    @classmethod
    def tearDownClass(cls):
        for patch in reversed(cls.patches):
            patch.stop()
        cls.tmp.cleanup()

    def reference_inputs(self):
        return _ReferenceInputs(
            self.court, self.jira, self.threads, self.sizes,
            self.benchmarks, self.epic_actors,
        )

    def reference_payloads(self) -> dict:
        inputs = self.reference_inputs()
        _drop_caches()
        return {
            "ticket": app_module._ticket_payload(
                inputs, self.tenant, self.store, self.key),
            "epic": app_module._epic_payload(
                inputs, self.tenant, self.store, self.epic),
            "epics": app_module._epics_payload(
                inputs, self.tenant, self.store),
        }

    def adapter_payloads(self) -> dict:
        _drop_caches()
        with app_module._store_inputs(self.tenant, self.store) as inputs:
            return {
                "ticket": app_module._ticket_payload(
                    inputs, self.tenant, self.store, self.key),
                "epic": app_module._epic_payload(
                    inputs, self.tenant, self.store, self.epic),
                "epics": app_module._epics_payload(
                    inputs, self.tenant, self.store),
            }

    def test_the_payloads_match_the_loader_objects(self):
        expected = self.reference_payloads()
        got = self.adapter_payloads()
        for name in expected:
            with self.subTest(payload=name):
                self.assertEqual(got[name], expected[name])

    def test_the_adapter_inputs_carry_the_loader_objects(self):
        adapted = rust_compute.store_inputs(
            tenant=self.tenant, path=self.store)
        self.assertIsNotNone(adapted)
        self.assertEqual(
            [(story.key, story.epic_key) for story in adapted.jira.stories],
            [(story.key, story.epic_key) for story in self.jira.stories],
        )
        self.assertEqual(
            [pr.pr["object_id"] for pr in adapted.court.prs],
            [pr.pr["object_id"] for pr in self.court.prs],
        )
        self.assertEqual(
            [(event["_ts"], event["activity"])
             for event in adapted.court.prs[0].events],
            [(event["_ts"], event["activity"])
             for event in self.court.prs[0].events],
        )
        self.assertEqual(adapted.court.snapshot, self.court.snapshot)
        self.assertEqual(adapted.sizes, self.sizes)

    def test_the_store_connection_is_not_opened_once_cached(self):
        self.adapter_payloads()  # fills the adapter cache

        def refuse(path):
            raise AssertionError("store_conn opened on the adapter path")

        with mock.patch.object(app_module, "store_conn", refuse):
            self.adapter_payloads()
