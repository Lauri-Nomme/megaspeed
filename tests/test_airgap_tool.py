"""tools/airgap.py — the repeatable laptop→server loop.

The test drives the real script against a synthetic hans capture: `check`,
`run --dry-run`, one real `run --only hans` (offline scrape → bundle →
manifest), and `apply` that imports the manifest into a fresh store and
verifies it. The capture build and the real run are class-level fixtures; the
per-test copies are cheap.
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from ingest.bundle import read_bundle
from ingest.store import connect
from tests.test_hans_import import build_scrape

REPO = Path(__file__).resolve().parents[1]


def _tool():
    spec = importlib.util.spec_from_file_location("airgap_tool", REPO / "tools" / "airgap.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _call(tool, argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = tool.main(argv)
    return code, out.getvalue(), err.getvalue()


def _write_config(base: Path, capture: Path, *, identity: str = "identity.json",
                  keys_only: bool = False, token: str = "secret-token-value",
                  name: str = "airgap") -> Path:
    path = base / f"{name}.toml"
    path.write_text(
        f"""
[paths]
base = "{base.as_posix()}"
export_dir = "export"
state_dir = "export/demo.state"
identity = "{identity}"
hans_state_dir = "export/demo-hans.state"

[jira]
base_url = "https://demo.invalid"
token = "{token}"
project = "DEMO"
ticket_projects = "DEMO"
team = ""
team_field = ""
checkpoint_every = 10

[hans]
capture = "{capture.as_posix()}"
keys_only = {str(keys_only).lower()}
full = false

[github]
base_url = "https://api.github.invalid"
token = "ghp-secret-token-value"
repos = ["demo-org/demo-repo"]
since = "2026-12-15"
concurrency = 2
"""
    )
    return path


class AirgapToolTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tool = _tool()
        # one synthetic capture and one real hans run for the whole class: the
        # capture builds a git repo and the scrape reads it through the mirror
        cls._tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls._tmp.name)
        cls.capture = build_scrape(cls.root / "capture")
        (cls.root / "identity.json").write_text(json.dumps({"actors": {}}))
        cls.cfg = _write_config(cls.root, cls.capture)
        code, out, err = _call(cls.tool, ["run", "-c", str(cls.cfg), "--only", "hans", "--label", "shared"])
        if code != 0:
            raise RuntimeError(f"shared run failed ({code}): {err}\n{out}")
        cls.transfer = cls.root / "export" / "airgap-shared"

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def _copy_transfer(self) -> Path:
        target = self.root / "transfer"
        if target.exists():
            shutil.rmtree(target)
        shutil.copytree(self.transfer, target)
        return target

    def test_check_reports_ok_for_a_complete_config(self):
        code, out, err = _call(self.tool, ["check", "-c", str(self.cfg)])
        self.assertEqual(code, 0, err + out)
        self.assertIn("[ok  ] identity", out)
        self.assertIn("[ok  ] hans capture", out)
        self.assertIn("DEMO/widget", out)

    def test_check_fails_without_an_identity_map(self):
        cfg = _write_config(self.root, self.capture, identity="missing-identity.json", name="missing")
        code, out, _ = _call(self.tool, ["check", "-c", str(cfg)])
        self.assertEqual(code, 1)
        self.assertIn("[FAIL] identity", out)

    def test_config_error_is_loud_and_named(self):
        path = self.root / "bad.toml"
        path.write_text('[jira]\nbase_url = "https://x.invalid"\n')
        code, _, err = _call(self.tool, ["check", "-c", str(path)])
        self.assertEqual(code, 2)
        self.assertIn("jira.project is required", err)
        self.assertIn("credentials", err)

    def test_a_github_only_check_does_not_need_jira_credentials(self):
        cfg = self.root / "gh-only.toml"
        cfg.write_text(f"""
[paths]
base = "{self.root.as_posix()}"
identity = "identity.json"
github_state_dir = "export/gh.state"

[jira]
ticket_projects = "DEMO"

[github]
token = "ghp-secret-token-value"
repos = ["demo-org/demo-repo"]
""")
        code, out, err = _call(self.tool, ["check", "-c", str(cfg), "--only", "github"])
        self.assertEqual(code, 0, err + out)
        self.assertIn("[ok  ] github", out)
        self.assertNotIn("jira auth", out)

    def test_the_check_reports_the_github_source(self):
        code, out, err = _call(self.tool, ["check", "-c", str(self.cfg)])
        self.assertEqual(code, 0, err + out)
        self.assertIn("[ok  ] github", out)
        self.assertIn("1 repo(s)", out)
        self.assertNotIn("ghp-secret-token-value", out)

    def test_a_github_dry_run_names_the_source_and_hides_the_token(self):
        code, out, err = _call(self.tool, ["run", "-c", str(self.cfg), "--only", "github", "--dry-run"])
        self.assertEqual(code, 0, err + out)
        self.assertIn("scrape --github", out)
        self.assertIn("MEGASPEED_GH_REPOS=demo-org/demo-repo", out)
        self.assertIn("MEGASPEED_GH_CONCURRENCY=2", out)
        self.assertNotIn("ghp-secret-token-value", out)
        self.assertIn("MEGASPEED_GH_TOKEN=***", out)

    def test_dry_run_plans_without_writing_or_leaking_the_token(self):
        code, out, _ = _call(self.tool, ["run", "-c", str(self.cfg), "--only", "jira", "--dry-run"])
        self.assertEqual(code, 0)
        self.assertIn("ingest", out)
        self.assertNotIn("secret-token-value", out)
        self.assertIn("MEGASPEED_JIRA_CLOUD_TOKEN=***", out)

    def test_run_only_hans_produces_a_bundle_and_a_manifest(self):
        manifest = json.loads((self.transfer / "manifest.json").read_text())
        self.assertEqual(manifest["schema"], "airgap-manifest/1")
        self.assertEqual([b["kind"] for b in manifest["bundles"]], ["hans"])
        bundle = manifest["bundles"][0]
        path = self.transfer / bundle["file"]
        self.assertEqual(bundle["sha256"], hashlib.sha256(path.read_bytes()).hexdigest())
        self.assertEqual(bundle["bytes"], path.stat().st_size)
        self.assertTrue((self.transfer / "SHA256SUMS").is_file())
        read_bundle(path)                       # it is a real bundle
        self.assertEqual(manifest["ticket_projects"], ["DEMO"])

    def test_apply_imports_the_manifest_and_verifies(self):
        transfer = self._copy_transfer()
        db = self.root / "store-apply.duckdb"
        code, out, err = _call(
            self.tool,
            ["apply", str(transfer), "--db", str(db), "--verify-projects", "DEMO"],
        )
        self.assertEqual(code, 0, err + out)
        self.assertIn("contract       OK", out)
        con = connect(db, read_only=True)
        try:
            events = con.execute("SELECT count(*) FROM events").fetchone()[0]
            runs = con.execute("SELECT count(*) FROM ingest_runs").fetchone()[0]
        finally:
            con.close()
        self.assertGreater(events, 0)
        self.assertEqual(runs, 1)

    def test_apply_refuses_a_tampered_bundle_before_touching_anything(self):
        transfer = self._copy_transfer()
        manifest = json.loads((transfer / "manifest.json").read_text())
        bundle = transfer / manifest["bundles"][0]["file"]
        bundle.write_bytes(bundle.read_bytes() + b"\0")
        db = self.root / "store-tamper.duckdb"
        code, out, err = _call(
            self.tool,
            ["apply", str(transfer), "--db", str(db), "--verify-projects", "DEMO"],
        )
        self.assertEqual(code, 1)
        self.assertIn("bundle check failed", err)
        self.assertFalse(db.exists(), "nothing may be imported after a failed check")

    def test_dry_run_apply_checks_hashes_and_changes_nothing(self):
        transfer = self._copy_transfer()
        db = self.root / "store-dry.duckdb"
        code, out, err = _call(self.tool, ["apply", str(transfer), "--db", str(db), "--dry-run"])
        self.assertEqual(code, 0, err + out)
        self.assertIn("would import", out)
        self.assertFalse(db.exists())


if __name__ == "__main__":
    unittest.main()
