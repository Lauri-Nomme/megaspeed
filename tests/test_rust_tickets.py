"""The ticket/epic pages on the column adapters (no `_analysis_bundle`).

`/api/ticket`, `/api/epic`, `/api/epics` and the two digests used to build the
store's analysis bundle — the DuckDB ballcourt plus `load_jira` — even with the
extension on. They now read a court and a `JiraData` rebuilt from the
extension's columns, and the bundle is not built at all on that path.

These tests pin the two properties that matter: the payloads are the same as
the bundle path's, and the bundle (and the store connection it needs) is never
touched once the adapters are cached. Skips when the extension is absent.

    python -m pytest tests/test_rust_tickets.py
"""

from __future__ import annotations

import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from server import app as app_module
from server import rust_compute

EXTENSION = rust_compute.available()


def _build_store():
    path = Path(__file__).with_name("test_analysis_cache.py")
    spec = importlib.util.spec_from_file_location("_analysis_cache_fixture", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.build_store


def _drop_caches() -> None:
    app_module._ticket_cache.clear()
    app_module._epic_cache.clear()
    app_module._epics_cache.clear()


@unittest.skipUnless(EXTENSION, "the msp_insights extension is not installed")
class RustTicketAdapterTests(unittest.TestCase):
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
            cls.key = cls.jira.stories[0].key
            cls.epic = cls.jira.stories[0].epic_key
            cls.benchmarks = bundle.benchmarks(con)
            cls.threads = bundle.threads(con)

    @classmethod
    def tearDownClass(cls):
        for patch in reversed(cls.patches):
            patch.stop()
        cls.tmp.cleanup()

    def bundle_payloads(self) -> dict:
        """The three payloads the bundle path builds, with its own objects."""
        with app_module.store_conn(self.store) as con:
            bundle = app_module._analysis_bundle(con, self.tenant, self.store)
            inputs = app_module._BundleInputs(bundle, con)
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
        with app_module._ticket_inputs(self.tenant, self.store) as inputs:
            return {
                "ticket": app_module._ticket_payload(
                    inputs, self.tenant, self.store, self.key),
                "epic": app_module._epic_payload(
                    inputs, self.tenant, self.store, self.epic),
                "epics": app_module._epics_payload(
                    inputs, self.tenant, self.store),
            }

    def test_the_payloads_match_the_bundle_path(self):
        expected = self.bundle_payloads()
        with mock.patch.dict(os.environ, {rust_compute.FLAG: "1"}):
            got = self.adapter_payloads()
        for name in expected:
            with self.subTest(payload=name):
                self.assertEqual(got[name], expected[name])

    def test_the_adapter_inputs_carry_the_loader_objects(self):
        with mock.patch.dict(os.environ, {rust_compute.FLAG: "1"}):
            adapted = rust_compute.ticket_adapters(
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
            [(event["_ts"], event["activity"]) for event in adapted.court.prs[0].events],
            [(event["_ts"], event["activity"]) for event in self.court.prs[0].events],
        )
        self.assertEqual(adapted.court.snapshot, self.court.snapshot)

    def test_the_bundle_is_not_built(self):
        expected = self.bundle_payloads()

        def refuse(*args, **kwargs):
            raise AssertionError("the bundle was built on the adapter path")

        with mock.patch.dict(os.environ, {rust_compute.FLAG: "1"}), \
                mock.patch.object(app_module, "_analysis_bundle", refuse):
            got = self.adapter_payloads()
        self.assertEqual(got["ticket"], expected["ticket"])
        self.assertEqual(got["epics"], expected["epics"])

    def test_the_store_connection_is_not_opened_once_cached(self):
        with mock.patch.dict(os.environ, {rust_compute.FLAG: "1"}):
            self.adapter_payloads()  # fills the adapter cache

            def refuse(path):
                raise AssertionError("store_conn opened on the adapter path")

            with mock.patch.object(app_module, "store_conn", refuse):
                self.adapter_payloads()

    def test_a_refusing_extension_falls_back_to_the_bundle(self):
        expected = self.bundle_payloads()
        with mock.patch.dict(os.environ, {rust_compute.FLAG: "1"}), \
                mock.patch("server.rust_tickets.build",
                           side_effect=RuntimeError("no")):
            got = self.adapter_payloads()
        self.assertEqual(got["ticket"], expected["ticket"])

    def test_the_flag_off_path_keeps_the_bundle(self):
        with mock.patch.dict(os.environ, {rust_compute.FLAG: "0"}):
            self.assertIsNone(rust_compute.ticket_adapters(
                tenant=self.tenant, path=self.store))
            with app_module._ticket_inputs(self.tenant, self.store) as inputs:
                self.assertIsInstance(inputs, app_module._BundleInputs)
