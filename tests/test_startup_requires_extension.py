"""The extension is a hard dependency: the service refuses to start without it.

The Python reconstruction is gone, so `server.app` checks `msp_insights` at
import and raises one clear error instead of answering 503 per request. This
pins the contract, since a silently degraded service is worse than one that
will not start.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class StartupRequiresExtensionTests(unittest.TestCase):
    def test_import_fails_with_a_named_reason(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "msp_insights.py").write_text(
                'raise ImportError("simulated: msp_insights is not installed")\n'
                , encoding="utf-8",
            )
            env = dict(os.environ, PYTHONPATH=tmp)
            proc = subprocess.run(
                [sys.executable, "-c", "from server import app"],
                cwd=str(ROOT), env=env, capture_output=True, text=True,
                timeout=180,
            )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn(
            "megaspeed requires the msp_insights extension", proc.stderr)

    def test_the_server_process_refuses_to_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "msp_insights.py").write_text(
                'raise ImportError("simulated: msp_insights is not installed")\n'
                , encoding="utf-8",
            )
            env = dict(os.environ, PYTHONPATH=tmp)
            proc = subprocess.run(
                [sys.executable, "-m", "server", "--port", "0"],
                cwd=str(ROOT), env=env, capture_output=True, text=True,
                timeout=180,
            )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn(
            "megaspeed requires the msp_insights extension", proc.stderr)
