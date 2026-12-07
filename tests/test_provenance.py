"""Every command names its target before it works (prd/101 §4).

The failure this pins: ``--verify`` on a box with a second store silently loaded
a default config and reported "contract VIOLATED" for a database the operator
had not touched. Provenance is printed (or carried in ``--json``'s ``meta``)
*before* the work, and a database that belongs to another tenant than
``MEGASPEED_TENANT`` names is refused.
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

from ingest import fixtures
from ingest.config import Config
from ingest.importer import import_bundle
from ingest.scrape import scrape
from ingest.transport import FixtureTransport


class CliProvenanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        cls.cfg = Config(
            db_path=cls.root / "demo.duckdb",
            identity_path=cls.root / "identity.json",
            ticket_regex=r"\b[A-Z]+-\d+\b",
            key_shape=r"^[A-Z][A-Z0-9_]{0,9}-\d{1,6}$",
            repos=[("ENG", "platform"), ("ENG", "mobile")],
            ticket_projects=("PROJ", "OPS", "ARCH"),
        )
        cls.tgz = cls.root / "demo.tgz"
        scrape(
            cls.cfg,
            FixtureTransport(fixtures.generate(n=4, seed=53)),
            "fixture",
            out=cls.tgz,
            state_dir=cls.root / "demo.state",
        )
        import_bundle(cls.cfg, cls.tgz)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def _env(self, **extra):
        base = {
            "MEGASPEED_CONFIG": str(self.root / "no-config.toml"),
            "MEGASPEED_DB": str(self.cfg.db_path),
            "MEGASPEED_IDENTITY": str(self.root / "identity.json"),
            "MEGASPEED_TENANT": "",
        }
        base.update(extra)
        return mock.patch.dict(os.environ, base)

    def _main(self, argv):
        from ingest.__main__ import main

        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_verify_names_the_store_config_and_tenant_first(self):
        with self._env():
            code, out, err = self._main(["--verify"])
        self.assertEqual(code, 0, err)
        first = out.splitlines()[0]
        self.assertTrue(first.startswith("store"), first)
        self.assertIn(str(self.cfg.db_path), first)
        self.assertIn("tenant demo", first)
        self.assertIn("config", out)
        self.assertIn(str(self.cfg.identity_path), out)

    def test_verify_json_carries_meta_and_the_scope(self):
        with self._env():
            code, out, err = self._main(["--verify", "--json"])
        self.assertEqual(code, 0, err)
        report = json.loads(out)
        meta = report["meta"]
        self.assertEqual(meta["db"], str(self.cfg.db_path))
        self.assertEqual(meta["tenant"], "demo")
        self.assertEqual(meta["identity"], str(self.cfg.identity_path))
        self.assertEqual(meta["config_source"], "MEGASPEED_CONFIG")
        self.assertFalse(meta["config_exists"])
        self.assertGreater(report["scope"]["n"], 0)

    def test_import_json_carries_meta(self):
        from ingest.importer import main as import_main

        db = self.root / "imported-demo.duckdb"
        out, err = io.StringIO(), io.StringIO()
        with self._env():
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = import_main([str(self.tgz), "--db", str(db), "--json"])
        self.assertEqual(code, 0, err.getvalue())
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["meta"]["db"], str(db.resolve()))
        self.assertEqual(payload["meta"]["tenant"], "imported-demo")
        self.assertEqual(payload["meta"]["db_source"], "--db")
        self.assertGreater(payload["scope"]["n"], 0)

    def test_a_database_for_another_tenant_is_refused(self):
        with self._env(MEGASPEED_TENANT="other-tenant"):
            code, out, err = self._main(["--verify", "--json"])
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("MEGASPEED_TENANT", err)
        self.assertIn("other-tenant", err)
        self.assertIn("tenant 'demo'", err)

    def test_the_scrape_cli_refuses_before_writing_a_bundle(self):
        from ingest.scrape_cli import main as scrape_main

        out_path = self.root / "refused.tgz"
        state = self.root / "refused.state"
        out, err = io.StringIO(), io.StringIO()
        with self._env(
            MEGASPEED_TENANT="other-tenant",
            MEGASPEED_REPOS="ENG/platform,ENG/mobile",
        ):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = scrape_main([
                    "--fixture", "--n", "2", "--out", str(out_path),
                    "--state-dir", str(state), "--quiet",
                ])
        self.assertEqual(code, 2)
        self.assertFalse(out_path.exists(), "a refused run must write no bundle")
        self.assertIn("MEGASPEED_TENANT", err.getvalue())

    def test_the_scrape_cli_prints_provenance_and_embeds_it_in_json(self):
        from ingest.scrape_cli import main as scrape_main

        json_out = self.root / "json.tgz"
        out, err = io.StringIO(), io.StringIO()
        with self._env(MEGASPEED_REPOS="ENG/platform,ENG/mobile"):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = scrape_main([
                    "--fixture", "--n", "2", "--out", str(json_out),
                    "--state-dir", str(self.root / "json.state"), "--quiet", "--json",
                ])
        self.assertEqual(code, 0, err.getvalue())
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["meta"]["tenant"], "demo")
        self.assertEqual(payload["meta"]["db"], str(self.cfg.db_path))

        prose_out = self.root / "prose.tgz"
        out, err = io.StringIO(), io.StringIO()
        with self._env(MEGASPEED_REPOS="ENG/platform,ENG/mobile"):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = scrape_main([
                    "--fixture", "--n", "2", "--out", str(prose_out),
                    "--state-dir", str(self.root / "prose.state"), "--quiet",
                ])
        self.assertEqual(code, 0, err.getvalue())
        text = out.getvalue()
        self.assertIn(f"config         {self.root / 'no-config.toml'}", text)
        self.assertIn(f"db             {self.cfg.db_path}", text)
        self.assertIn("tenant         demo", text)


if __name__ == "__main__":
    unittest.main()
