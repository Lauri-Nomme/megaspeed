"""The extension's build identity and the startup check (docs/port-review.md §6.1).

A stale ``.so`` used to be undetectable: the module had no version at all, so
source and binary could diverge silently after a partial build. The build now
bakes its identity into the module, and the server compares it with the
repository's HEAD at import:

* the module reports a non-empty ``__version__`` and a complete ``build_info()``;
* ``/api/meta`` carries the ``engine`` block beside the app's own identity;
* a SHA that is not HEAD (or a dirty build) logs one clear warning;
* ``MEGASPEED_STRICT_ENGINE=1`` turns that warning into a refusal;
* a module with no identity at all, and a host with no ``.git``, degrade rather
  than fail.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import msp_insights

from server import app as app_module
from server import rust_compute
from server import version as version_module
from tests.test_version import _call_asgi

ROOT = Path(__file__).resolve().parents[1]


class ModuleIdentityTests(unittest.TestCase):
    """What the built module says about itself."""

    def test_the_extension_reports_a_version_and_a_complete_identity(self):
        self.assertTrue(msp_insights.__version__)
        self.assertIsInstance(msp_insights.__version__, str)
        info = msp_insights.build_info()
        self.assertEqual(
            set(info), {"version", "engine_version", "sha", "dirty", "built_at", "duckdb"}
        )
        self.assertTrue(info["version"])
        self.assertTrue(info["engine_version"])
        self.assertIsInstance(info["dirty"], bool)
        self.assertTrue(info["built_at"].endswith("Z"), info["built_at"])
        # The module links a DuckDB; the C API reports its version.
        self.assertTrue(info["duckdb"])
        # A source copy (no git) bakes `unknown` instead of failing the build.
        self.assertTrue(info["sha"] == "unknown" or len(info["sha"]) >= 7, info["sha"])

    def test_the_version_string_carries_the_sha(self):
        info = msp_insights.build_info()
        self.assertTrue(msp_insights.__version__.startswith(info["version"]))
        self.assertIn(f"+{info['sha']}", msp_insights.__version__)
        if info["dirty"]:
            self.assertTrue(msp_insights.__version__.endswith(".dirty"))

    def test_the_status_names_the_repository_head(self):
        status = rust_compute.engine_status(ROOT)
        self.assertTrue(status["installed"])
        self.assertEqual(status["sha"], status["head"])
        self.assertIs(status["match"], True)


class MetaEngineTests(unittest.TestCase):
    """`/api/meta` answers with the engine beside the app's own identity."""

    def test_meta_carries_the_engine_block(self):
        status, body = _call_asgi("/api/meta")
        self.assertEqual(status, 200)
        engine = body["engine"]
        expected = msp_insights.build_info()
        self.assertEqual(engine["sha"], expected["sha"])
        self.assertEqual(engine["version"], expected["version"])
        self.assertEqual(engine["built_at"], expected["built_at"])
        self.assertEqual(engine["duckdb"], expected["duckdb"])
        self.assertTrue(engine["installed"])
        # The app's identity is unchanged beside it.
        self.assertEqual(body["sha"], version_module.VERSION_INFO["sha"])
        self.assertEqual(body["version"], version_module.VERSION_INFO["version"])

    def test_the_engine_matches_a_clean_repository(self):
        _status, body = _call_asgi("/api/meta")
        engine = body["engine"]
        if engine["dirty"] or engine["sha"] == "unknown":
            self.skipTest("the installed engine was built from a dirty tree")
        self.assertEqual(engine["head"], version_module.VERSION_INFO["sha"][:8])
        self.assertIs(engine["match"], True)
        self.assertEqual(engine["problems"], [])


class StartupCheckTests(unittest.TestCase):
    """The mismatch is visible by default and fatal only under the strict flag."""

    def _stale(self, **overrides):
        info = {
            "version": "0.1.0",
            "engine_version": "0.1.0",
            "sha": "deadbeef",
            "dirty": False,
            "built_at": "2026-01-01T00:00:00Z",
            "duckdb": "v2.0.0",
        }
        info.update(overrides)
        return mock.patch.object(rust_compute, "engine_build_info", return_value=info)

    def test_a_stale_sha_logs_a_warning_with_both_shas(self):
        head = rust_compute.repo_head(ROOT)
        self.assertTrue(head)
        with self._stale(), self.assertLogs("megaspeed.rust_compute", "WARNING") as logs:
            status = rust_compute.check_engine(ROOT, strict=False)
        self.assertIs(status["match"], False)
        self.assertEqual(status["head"], head)
        text = "\n".join(logs.output)
        self.assertIn("deadbeef", text)
        self.assertIn(head, text)
        self.assertIn("stale", text)
        # Default mode runs: a deliberate hotfix build is possible, never silent.
        self.assertEqual(len(status["problems"]), 1)

    def test_a_dirty_build_logs_a_warning(self):
        head = rust_compute.repo_head(ROOT)
        with self._stale(sha=head, dirty=True), self.assertLogs(
            "megaspeed.rust_compute", "WARNING"
        ) as logs:
            status = rust_compute.check_engine(ROOT, strict=False)
        self.assertIs(status["match"], True)
        self.assertTrue(status["dirty"])
        self.assertIn("dirty tree", "\n".join(logs.output))

    def test_strict_engine_turns_the_warning_into_a_refusal(self):
        with self._stale():
            with self.assertRaises(RuntimeError) as caught:
                rust_compute.check_engine(ROOT, strict=True)
        self.assertIn(rust_compute.STRICT_ENV, str(caught.exception))
        self.assertIn("deadbeef", str(caught.exception))

    def test_the_environment_variable_is_the_switch(self):
        with self._stale(), mock.patch.dict(
            os.environ, {rust_compute.STRICT_ENV: "1"}
        ):
            with self.assertRaises(RuntimeError):
                rust_compute.check_engine(ROOT)
        with self._stale(), mock.patch.dict(
            os.environ, {rust_compute.STRICT_ENV: "0"}
        ), self.assertLogs("megaspeed.rust_compute", "WARNING"):
            status = rust_compute.check_engine(ROOT)
        self.assertFalse(status["match"])

    def test_a_module_without_an_identity_is_reported_not_trusted(self):
        with mock.patch.object(rust_compute, "engine_build_info", return_value=None), \
                self.assertLogs("megaspeed.rust_compute", "WARNING") as logs:
            status = rust_compute.check_engine(ROOT, strict=False)
        self.assertFalse(status["installed"])
        self.assertEqual(status["sha"], "unknown")
        self.assertIn("no build identity", "\n".join(logs.output))

    def test_an_engine_built_without_git_is_reported_against_the_repo(self):
        # A tarball/airgapped build bakes `unknown`; the repository exists here,
        # so the module cannot be placed and that is a warning, not a match.
        head = rust_compute.repo_head(ROOT)
        with self._stale(sha="unknown"), self.assertLogs(
            "megaspeed.rust_compute", "WARNING"
        ) as logs:
            status = rust_compute.check_engine(ROOT, strict=False)
        self.assertIsNone(status["match"])
        self.assertEqual(status["sha"], "unknown")
        self.assertIn("no git identity", "\n".join(logs.output))
        self.assertIn(head, "\n".join(logs.output))

    def test_no_repository_means_nothing_to_compare(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(rust_compute.repo_head(tmp))
            with self._stale(dirty=False):
                status = rust_compute.check_engine(tmp, strict=False)
        self.assertIsNone(status["head"])
        self.assertIsNone(status["match"])
        self.assertEqual(status["problems"], [])

    def test_a_worktree_pointer_file_resolves(self):
        # A linked worktree's `.git` is a file with `gitdir:`; the refs live in
        # the common directory it points at.
        head = rust_compute.repo_head(ROOT)
        self.assertTrue(head)
        real = rust_compute._git_dir(ROOT)
        self.assertIsNotNone(real)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".git").write_text(f"gitdir: {real}\n", encoding="utf-8")
            self.assertEqual(rust_compute.repo_head(root), head)


class StrictStartupTests(unittest.TestCase):
    """The refusal is on the import path, not only in the helper."""

    def _shim(self, tmp: Path) -> Path:
        """A module named `msp_insights` that re-exports the real one with a
        stale SHA, so a subprocess sees a mismatched engine without rebuilding."""
        shim = tmp / "msp_insights.py"
        shim.write_text(
            "import importlib.util, pathlib, sys\n"
            "real_path = None\n"
            "for entry in sys.path:\n"
            "    candidate = pathlib.Path(entry) / 'msp_insights.so'\n"
            "    if candidate.is_file():\n"
            "        real_path = candidate\n"
            "        break\n"
            "me = sys.modules.pop('msp_insights', None)\n"
            "spec = importlib.util.spec_from_file_location('msp_insights', real_path)\n"
            "real = importlib.util.module_from_spec(spec)\n"
            "sys.modules['msp_insights'] = real\n"
            "spec.loader.exec_module(real)\n"
            "sys.modules['msp_insights'] = me\n"
            "globals().update({k: v for k, v in vars(real).items() if not k.startswith('__')})\n"
            "__version__ = real.__version__\n"
            "def build_info():\n"
            "    return {**real.build_info(), 'sha': 'deadbeef', 'dirty': False}\n",
            encoding="utf-8",
        )
        return shim

    def _run(self, tmp: Path, env: dict[str, str]):
        return subprocess.run(
            [sys.executable, "-c", "from server import app"],
            cwd=str(ROOT),
            env=dict(os.environ, PYTHONPATH=str(tmp), **env),
            capture_output=True,
            text=True,
            timeout=180,
        )

    def test_a_mismatch_warns_but_imports_by_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._shim(Path(tmp))
            proc = self._run(Path(tmp), {})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("engine identity:", proc.stderr)
        self.assertIn("deadbeef", proc.stderr)

    def test_strict_engine_refuses_to_import(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._shim(Path(tmp))
            proc = self._run(Path(tmp), {rust_compute.STRICT_ENV: "1"})
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn(f"{rust_compute.STRICT_ENV}=1", proc.stderr)
        self.assertIn("deadbeef", proc.stderr)


if __name__ == "__main__":  # pragma: no cover - manual run
    unittest.main()
