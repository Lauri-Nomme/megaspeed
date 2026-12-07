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
