"""The live smoke gate's decisions, pinned without a network.

`tools/gh_smoke.py` is the one check a recorded fixture cannot replace: it runs
the real API once and asserts that the run read something, produced events and
accounted for every row. These tests pin the *decisions*; the network run is the
operator's, behind an env var.
"""

from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def _smoke():
    spec = importlib.util.spec_from_file_location("gh_smoke", REPO / "tools" / "gh_smoke.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _report(**overrides) -> dict:
    base = {
        "source": "github", "prs_seen": 4, "prs_kept": 2, "prs_dropped": 1,
        "prs_skipped_settled": 0, "prs_skipped_watermark": 1,
        "prs_skipped_resumed": 0, "prs_failed": 0, "events": 37, "requests": 9,
    }
    base.update(overrides)
    return base


class SmokeGateTests(unittest.TestCase):
    def test_a_healthy_report_passes_every_check(self):
        smoke = _smoke()
        self.assertTrue(all(ok for _name, ok, _note in smoke.checks(_report())))

    def test_a_run_that_kept_nothing_fails_even_if_it_accounts_for_it(self):
        smoke = _smoke()
        report = _report(prs_kept=0, prs_dropped=3, events=0)
        results = dict((name, ok) for name, ok, _note in smoke.checks(report))
        self.assertFalse(results["read something"])
        self.assertFalse(results["produced events"])
        self.assertTrue(results["counters reconcile"])

    def test_a_run_that_read_something_but_stored_nothing_fails(self):
        results = dict((name, ok) for name, ok, _note
                       in _smoke().checks(_report(events=0)))
        self.assertTrue(results["read something"])
        self.assertFalse(results["produced events"])

    def test_an_unaccounted_row_fails(self):
        smoke = _smoke()
        ok, note = smoke.reconcile(_report(prs_seen=9))
        self.assertFalse(ok)
        self.assertIn("seen=9", note)

    def test_a_failure_is_never_ok(self):
        results = dict((name, ok) for name, ok, _note
                       in _smoke().checks(_report(prs_failed=1, prs_kept=1)))
        self.assertFalse(results["nothing failed"])

    def test_no_requests_is_not_a_pass(self):
        results = dict((name, ok) for name, ok, _note
                       in _smoke().checks(_report(requests=0)))
        self.assertFalse(results["requests happened"])


if __name__ == "__main__":
    unittest.main()
