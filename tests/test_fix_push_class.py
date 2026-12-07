"""The bundle corrector must never overwrite an existing --out."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def test_it_refuses_an_existing_out_before_any_work(tmp_path):
    out = tmp_path / "out.tgz"
    out.write_bytes(b"keep me")
    proc = subprocess.run(
        [sys.executable, "tools/fix_push_class.py", "--bundle", "missing.tgz",
         "--out", str(out)],
        cwd=REPO, capture_output=True, text=True,
    )
    assert proc.returncode == 2
    assert "refusing to overwrite" in proc.stderr
    assert out.read_bytes() == b"keep me"


def test_help_lists_the_contract(tmp_path):
    proc = subprocess.run(
        [sys.executable, "tools/fix_push_class.py", "--help"],
        cwd=REPO, capture_output=True, text=True,
    )
    assert proc.returncode == 0
    assert "--bundle" in proc.stdout and "--out" in proc.stdout


def _tool_module():
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "fix_push_class_tool", REPO / "tools" / "fix_push_class.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_a_bundle_that_gains_nothing_is_not_written(tmp_path):
    """A byte-identical output looks exactly like a successful correction."""
    from types import SimpleNamespace
    from unittest import mock

    tool = _tool_module()
    out = tmp_path / "out.tgz"
    bundle_file = tmp_path / "in.tgz"
    bundle_file.write_bytes(b"not really a bundle")
    bundle = SimpleNamespace(manifest={}, events=[], objects=[], relations=[])
    cfg = SimpleNamespace(
        base_url="http://bb.example", auth_token="", auth_user="", auth_password="",
        page_limit=25,
    )
    classifier = mock.Mock()
    classifier.report.return_value = {"reasons": {"repo_unavailable": 2}}

    with mock.patch.object(tool, "read_bundle", return_value=bundle), \
         mock.patch.object(tool, "load_config", return_value=cfg), \
         mock.patch.object(tool, "HttpTransport", return_value=object()), \
         mock.patch.object(tool, "BitbucketClient", return_value=object()), \
         mock.patch.object(tool.PushClassifier, "for_scrape", return_value=classifier), \
         mock.patch.object(sys, "argv", [
             "fix_push_class.py", "--bundle", str(bundle_file), "--out", str(out),
         ]):
        assert tool.main() == 3

    assert not out.exists()
