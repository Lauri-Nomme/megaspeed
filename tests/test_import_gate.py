"""The import is a gate, not an auditor (SEC-1).

A tgz crosses the airgap from the *less trusted* side. It must be checked for
content class (pseudonyms, hashes, identifiers, closed attribute bags) **before**
the store is opened for writing, and the merge itself must be transactional.
These tests tamper with an otherwise-valid bundle and assert that:

* the import is rejected (non-zero CLI exit), and
* not one row -- not even the database file -- was created.

    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ingest import fixtures, importer
from ingest.bundle import read_bundle, write_bundle
from ingest.config import Config
from ingest.importer import ImportRejected, import_bundle
from ingest.scrape import scrape
from ingest.store import (
    connect,
    ensure_schema,
    utcnow,
    write_objects,
    write_run,
)
from ingest.transport import FixtureTransport


class ImportGateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        cls.cfg = Config(
            db_path=cls.root / "source.duckdb",
            identity_path=cls.root / "identity.json",
            ticket_regex=r"\b[A-Z]+-\d+\b",
            key_shape=r"^[A-Z][A-Z0-9_]{0,9}-\d{1,6}$",
            repos=[("ENG", "platform"), ("ENG", "mobile")],
            ticket_projects=("PROJ", "OPS", "ARCH"),
        )
        cls.source = cls.root / "export" / "valid.tgz"
        scrape(
            cls.cfg,
            FixtureTransport(fixtures.generate(n=8, seed=41)),
            "fixture",
            out=cls.source,
            state_dir=cls.root / "export" / "valid.state",
        )

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def _tampered(self, mutate, *, name: str) -> Path:
        bundle = read_bundle(self.source)
        objects = [dict(obj) for obj in bundle.objects]
        events = [dict(event) for event in bundle.events]
        manifest = dict(bundle.manifest)
        mutate(objects=objects, events=events, manifest=manifest)
        path = self.root / f"tampered-{name}.tgz"
        write_bundle(
            path,
            manifest=manifest,
            events=events,
            objects=objects,
            relations=bundle.relations,
        )
        return path

    def _fresh_config(self, name: str) -> Config:
        return Config(
            db_path=self.root / f"import-{name}.duckdb",
            identity_path=self.root / f"import-{name}.json",
            ticket_regex=self.cfg.ticket_regex,
            key_shape=self.cfg.key_shape,
            repos=list(self.cfg.repos),
            ticket_projects=self.cfg.ticket_projects,
        )

    def assert_rejected_without_writing(self, path: Path, name: str) -> None:
        cfg = self._fresh_config(name)
        with self.assertRaises(ImportRejected):
            import_bundle(cfg, path)
        self.assertFalse(cfg.db_path.exists(), "a rejected bundle must not create a store")

    def test_a_raw_human_name_in_objects_actor_is_rejected_before_writing(self):
        def mutate(*, objects, **_):
            pr = next(obj for obj in objects if obj["object_type"] == "PR")
            pr["actor"] = "LauriNomme"

        path = self._tampered(mutate, name="actor")
        self.assert_rejected_without_writing(path, "actor")

    def test_a_branch_name_in_head_commit_is_rejected_before_writing(self):
        def mutate(*, objects, **_):
            commit = next(obj for obj in objects if obj["object_type"] == "COMMIT")
            commit["head_commit"] = "feature/secret-acquisition-q4"

        path = self._tampered(mutate, name="head")
        self.assert_rejected_without_writing(path, "head")

    def test_prose_event_key_and_run_id_are_rejected_before_writing(self):
        def mutate(*, events, manifest, **_):
            events[0]["event_key"] = "feature/secret-acquisition-q4"
            manifest.setdefault("run", {})["run_id"] = "Lauri Nomme run"

        path = self._tampered(mutate, name="keys")
        self.assert_rejected_without_writing(path, "keys")

    def test_the_cli_exits_non_zero_and_leaves_no_store(self):
        def mutate(*, objects, **_):
            pr = next(obj for obj in objects if obj["object_type"] == "PR")
            pr["actor"] = "Lauri Nomme"

        path = self._tampered(mutate, name="cli")
        db = self.root / "import-cli.duckdb"
        env = {
            "MEGASPEED_REPOS": "ENG/platform,ENG/mobile",
            "MEGASPEED_TICKET_PROJECTS": "PROJ,OPS,ARCH",
        }
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = importer.main([str(path), "--db", str(db)])
        self.assertNotEqual(code, 0)
        self.assertIn("pseudonymisation contract", err.getvalue())
        self.assertFalse(db.exists())

    def test_the_valid_bundle_still_imports(self):
        cfg = self._fresh_config("valid")
        report = import_bundle(cfg, self.source)
        self.assertTrue(report["verified"], report["problems"])
        self.assertGreater(report["events_new"], 0)


class MixedScopeStoreTests(unittest.TestCase):
    """A scoped bundle imported **after** a prefix-scoped scrape.

    The store then holds PR ticket keys that a Jira team scope never asked for
    (they came from PRs). The bundle's own rows are checked against its scope
    before the merge; the store-wide audit must fall back to the configured
    project prefixes instead of rejecting the existing rows.
    """

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        cls.cfg = Config(
            db_path=cls.root / "mixed.duckdb",
            identity_path=cls.root / "identity.json",
            ticket_regex=r"\b[A-Z]+-\d+\b",
            key_shape=r"^[A-Z][A-Z0-9_]{0,9}-\d{1,6}$",
            repos=[("ENG", "platform"), ("ENG", "mobile")],
            ticket_projects=("PROJ", "OPS", "ARCH"),
        )
        cls.full = cls.root / "full.tgz"
        scrape(
            cls.cfg,
            FixtureTransport(fixtures.generate(n=8, seed=43)),
            "fixture",
            out=cls.full,
            state_dir=cls.root / "full.state",
        )

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def _one_pr_bundle(self, path: Path) -> list[str]:
        """Re-emit the fixture bundle as a scoped bundle holding one PR."""
        bundle = read_bundle(self.full)
        first = next(e for e in bundle.events if e.get("repo"))
        target = (first["repo"], first["pr_id"])
        events = [e for e in bundle.events
                  if (e.get("repo"), e.get("pr_id")) == target]
        wanted = {oid for event in events for oid in event.get("objects") or ()}
        objects = [obj for obj in bundle.objects if obj["object_id"] in wanted]
        keys = sorted({
            obj["object_id"].partition(":")[2]
            for obj in objects if obj["object_type"] == "TICKET"
        })
        manifest = dict(bundle.manifest)
        manifest["ticket_keys"] = keys
        write_bundle(path, manifest=manifest, events=events, objects=objects,
                     relations=bundle.relations)
        return keys

    def test_a_narrow_bundle_imports_into_a_mixed_store(self):
        import_bundle(self.cfg, self.full)          # prefix-scoped run
        narrow = self.root / "narrow.tgz"
        keys = self._one_pr_bundle(narrow)
        self.assertTrue(keys)

        report = import_bundle(self.cfg, narrow)    # used to be rejected
        self.assertTrue(report["verified"], report["problems"])
        # prd/101 §2: the gate checked the artifact's own keys, the audit checked
        # the store against the broad criterion and says so.
        self.assertEqual(report["artifact_scope"]["criterion"], "ticket_keys")
        self.assertGreater(report["artifact_scope"]["n"], 0)
        self.assertEqual(report["scope"]["criterion"], "projects")
        self.assertEqual(report["scope"]["source"], "store-runs")
        self.assertGreater(report["scope"]["n"], 0)


class OutOfScopeGateTests(unittest.TestCase):
    """An out-of-scope row is rejected by the pre-merge gate, not the audit."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        cls.cfg = Config(
            db_path=cls.root / "source.duckdb",
            identity_path=cls.root / "identity.json",
            ticket_regex=r"\b[A-Z]+-\d+\b",
            key_shape=r"^[A-Z][A-Z0-9_]{0,9}-\d{1,6}$",
            repos=[("ENG", "platform")],
            ticket_projects=("PROJ", "OPS", "ARCH"),
        )
        cls.source = cls.root / "source.tgz"
        scrape(
            cls.cfg,
            FixtureTransport(fixtures.generate(n=4, seed=47)),
            "fixture",
            out=cls.source,
            state_dir=cls.root / "source.state",
        )

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_an_out_of_scope_row_is_rejected_before_the_store_opens(self):
        bundle = read_bundle(self.source)
        objects = [dict(obj) for obj in bundle.objects]
        pr = next(obj for obj in objects if obj["object_type"] == "PR")
        pr["ticket_keys"] = ["OTHER-1"]
        path = self.root / "out-of-scope.tgz"
        write_bundle(
            path,
            manifest=dict(bundle.manifest),
            events=[dict(event) for event in bundle.events],
            objects=objects,
            relations=bundle.relations,
        )
        cfg = Config(
            db_path=self.root / "rejected.duckdb",
            identity_path=self.root / "rejected.json",
            ticket_regex=self.cfg.ticket_regex,
            key_shape=self.cfg.key_shape,
            repos=list(self.cfg.repos),
            ticket_projects=self.cfg.ticket_projects,
        )

        with self.assertRaises(ImportRejected) as caught:
            import_bundle(cfg, path)

        message = str(caught.exception)
        self.assertIn("objects.ticket_keys", message)
        self.assertIn("outside the configured scope", message)
        self.assertFalse(cfg.db_path.exists())


class ScopeResolutionTests(unittest.TestCase):
    """Per-run scopes -> effective scope (prd/101 §2), as a function."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.con = connect(self.root / "scope.duckdb")
        ensure_schema(self.con)
        self.cfg = Config(
            db_path=self.root / "scope.duckdb",
            identity_path=self.root / "identity.json",
            ticket_regex=r"\b[A-Z]+-\d+\b",
            key_shape=r"^[A-Z][A-Z0-9_]{0,9}-\d{1,6}$",
            repos=[("DEMO", "demo")],
            ticket_projects=("DEMO", "PROJ"),
        )
        write_objects(self.con, [{
            "object_type": "PR", "object_id": "PR:DEMO/demo#1",
            "repo": "DEMO/demo", "pr_id": 1, "ticket_keys": ["DEMO-1"],
            "attributes": {},
        }])

    def tearDown(self):
        self.con.close()
        self.tmp.cleanup()

    def _run(self, run_id: str, keys: tuple[str, ...]) -> None:
        write_run(self.con, {
            "run_id": run_id, "source": "fixture", "as_of": utcnow(),
            "source_watermark": None, "classifier_version": "deterministic-v2",
            "ticket_keys": list(keys), "prs_seen": 1, "prs_kept": 1,
            "prs_dropped": 0, "events_written": 1, "events_skipped": 0,
        })

    def test_runs_that_agree_on_one_set_keep_it(self):
        self._run("run-1", ("DEMO-1",))
        self._run("run-2", ("DEMO-1",))

        scope = importer.effective_store_scope(self.con, self.cfg)

        self.assertEqual(scope.criterion, "ticket_keys")
        self.assertEqual(scope.values, ("DEMO-1",))
        self.assertEqual(scope.source, "store-runs")
        self.assertEqual(scope.n, 1)

    def test_a_prefix_scoped_run_makes_the_broad_criterion_apply(self):
        self._run("run-1", ())
        self._run("run-2", ("DEMO-1",))

        scope = importer.effective_store_scope(self.con, self.cfg)

        self.assertEqual(scope.criterion, "projects")
        self.assertEqual(scope.values, ("DEMO", "PROJ"))
        self.assertEqual(scope.n, 1)

    def test_two_different_sets_are_not_a_union(self):
        self._run("run-1", ("DEMO-1",))
        self._run("run-2", ("PROJ-9",))

        scope = importer.effective_store_scope(self.con, self.cfg)

        self.assertEqual(scope.criterion, "projects")
        self.assertEqual(scope.values, ("DEMO", "PROJ"))

    def test_no_runs_falls_back_to_the_configured_prefixes(self):
        scope = importer.effective_store_scope(self.con, self.cfg)

        self.assertEqual(scope.criterion, "projects")
        self.assertEqual(scope.source, "config")
        self.assertEqual(scope.n, 1)

    def test_a_store_with_no_rows_is_reported_as_n_zero(self):
        con = connect(self.root / "empty.duckdb")
        try:
            ensure_schema(con)
            scope = importer.effective_store_scope(con, self.cfg)
        finally:
            con.close()

        self.assertEqual(scope.n, 0)

    def test_an_empty_store_verify_is_not_a_pass(self):
        """prd/101 §2: a check that examined zero rows is a failure."""
        from ingest.__main__ import main

        db = self.root / "empty-verify.duckdb"
        con = connect(db)
        ensure_schema(con)
        con.close()
        env = {
            "MEGASPEED_CONFIG": str(self.root / "no-config.toml"),
            "MEGASPEED_DB": str(db),
            "MEGASPEED_TENANT": "",
        }
        out = io.StringIO()
        with mock.patch.dict(os.environ, env):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                code = main(["--verify", "--json"])
        self.assertEqual(code, 1, out.getvalue())
        report = json.loads(out.getvalue())
        self.assertEqual(report["scope"]["n"], 0)
        self.assertFalse(report["ok"])


if __name__ == "__main__":
    unittest.main()
