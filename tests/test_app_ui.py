"""UI-level regression tests for the browser app (``app/*.js``).

The app is vanilla ES modules with no build step and no framework, so the parts
that decide what a label says (ticket keys), what the scope banner admits
(per-view filtering) and how a queue row is classified (role vs person) are
pure functions in ``app/tickets.js`` and ``app/scope.js``. Node's test runner
exercises them directly, plus a few source-level guards for the wiring that
only exists in the page (the honesty-line guard, the level selects, the
newest-first event paging and the "load the full range" affordance).

Node is optional in the deployment image, so the test skips when it is absent
rather than failing the suite:

    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import re
import shutil
import subprocess
import unittest
from pathlib import Path
from analysis.vocabulary import SEGMENT_LABEL

ROOT = Path(__file__).resolve().parents[1]
APP_TESTS = ROOT / "app" / "test"


class AppUiTests(unittest.TestCase):
    def test_segment_labels_match_the_analysis_vocabulary(self):
        """prd/82: the UI's segment labels are the analysis labels, verbatim.

        `app/ticket.js` carries a label map that nothing renders — the legend
        uses the payload's `row.label` — but a reader of the source reads it
        first. It said "refinement" for created → ready, which reads as the work
        rather than the wait for it (concepts.md §5 forbids exactly that), and
        that phrasing produced a wrong conclusion in an analysis review. One
        vocabulary, asserted, so the two sides cannot drift.
        """
        from analysis import jira

        source = (ROOT / "app" / "ticket.js").read_text(encoding="utf-8")
        start = source.index("export const SEGMENT_PHASE")
        block = source[start:source.index("};", start)]
        found = dict(re.findall(r"([a-z_]+): \{[^}]*?label: '([^']*)'", block))
        self.assertTrue(found, "no SEGMENT_PHASE labels found in app/ticket.js")
        for key, label in SEGMENT_LABEL.items():
            self.assertIn(key, found, f"app/ticket.js has no {key} label")
            self.assertEqual(
                found[key], label,
                f"{key}: app/ticket.js says {found[key]!r}, analysis says {label!r}",
            )
        for stale in ("refinement", "unscheduled", "committed"):
            self.assertNotIn(
                f"label: '{stale}'", block,
                f"{stale!r} is not a segment label (prd/82, concepts.md §5)",
            )

    def test_app_scripts_parse(self):
        """Every browser module must at least parse.

        main.js is read as *text* by most app tests (it is DOM-wired, not
        importable), so a stray brace can pass `node --test` and only fail in
        the browser — exactly what happened during prd/83. `node --check` is the
        one guard that parses every module without running it.
        """
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed; app/*.js needs it to parse")
        for path in sorted((ROOT / "app").glob("*.js")):
            proc = subprocess.run(
                [node, "--check", str(path)],
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(
                proc.returncode, 0,
                f"app/{path.name} does not parse:\n{proc.stderr}",
            )

    def test_app_unit_suite(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed; app/*.js unit tests need it")
        files = sorted(str(path) for path in APP_TESTS.glob("*.test.mjs"))
        self.assertTrue(files, f"no app tests found in {APP_TESTS}")
        proc = subprocess.run(
            [node, "--disable-warning=MODULE_TYPELESS_PACKAGE_JSON", "--test", *files],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=180,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        # A silently skipped suite would also exit 0; require the pass count.
        self.assertIn("fail 0", proc.stdout)
        self.assertNotIn("pass 0", proc.stdout)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
