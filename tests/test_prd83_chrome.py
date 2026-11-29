"""prd/83 — the chrome says the environment once.

The UI relocation itself is node-tested (``app/test/prd83.test.mjs`` enumerates
every moved string and its ``aria-describedby`` link). This module guards the
two cross-language facts Python owns:

* the impact formula the Delivery footnote now shortens lives in
  ``analysis/ballcourt.py`` as one sentence; ``app/context.js`` splits it into
  the context panel's formula and this view's caveat. If either side drifts,
  the page would show a caveat for a formula it no longer quotes.
* the session context panel is markup, and the old count line and footer counts
  must not come back to the chrome.

No API, analysis or store behaviour changes here: the test only reads source.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


class ImpactNoteContract(unittest.TestCase):
    def test_the_panel_formula_and_the_caveat_are_the_api_sentence(self):
        """`impact_note` is `formula; caveat` — both halves are still rendered."""
        ballcourt = read("analysis/ballcourt.py")
        match = re.search(
            r'"impact_note": \(\s*"(?P<first>[^"]+)"\s*(?:"(?P<rest>[^"]*)"\s*)?\)',
            ballcourt,
        )
        self.assertIsNotNone(match, "analysis/ballcourt.py has no impact_note")
        note = (match.group("first") + (match.group("rest") or "")).strip()
        formula, _, caveat = note.partition(";")
        self.assertTrue(formula.startswith("impact = other OPEN PRs"))
        self.assertIn("a PR counts once", caveat)

        context = read("app/context.js")
        self.assertIn(formula.strip(), context)
        self.assertIn(caveat.strip(), context)
        self.assertIn("export function impactParts", context)


class ChromeStructureTests(unittest.TestCase):
    def test_the_context_panel_is_the_one_home_for_the_environment(self):
        html = read("app/index.html")
        for element in (
            'id="context-toggle"', 'id="context-panel"', 'id="ctx-tenant"',
            'id="ctx-snapshot"', 'id="ctx-hours"', 'id="ctx-counts"',
            'id="ctx-dropped"', 'id="ctx-store"', 'id="ctx-sources-link"',
        ):
            self.assertIn(element, html)
        # keyboard: a real button that controls a focusable dialog, closed by default
        self.assertRegex(html, r'id="context-toggle"[\s\S]{0,300}aria-expanded="false"')
        self.assertRegex(html, r'id="context-panel" role="dialog"[\s\S]{0,120}tabindex="-1" hidden')
        # the panel describes itself with the whole context
        self.assertRegex(
            html,
            r'aria-describedby="ctx-tenant ctx-snapshot ctx-snapshot-meaning '
            r'ctx-hours ctx-calendar ctx-counts ctx-dropped ctx-store"',
        )

    def test_the_old_count_lines_did_not_come_back(self):
        main = read("app/main.js")
        self.assertNotIn("id=\"nav-count\"", read("app/index.html"))
        self.assertNotIn("$('nav-count')", main)
        # the retired provenance sentence (counts + dropped PRs) is in context.js now
        self.assertNotIn("PRs in the dataset", main)
        self.assertNotIn("PRs without a ticket key dropped", main)
        self.assertIn("PRs in the dataset", read("app/context.js"))
        self.assertIn("PRs without a ticket key dropped", read("app/context.js"))
        # the picker is identity, not a report
        self.assertNotIn("tenant.prs} PRs · ${tenant.events} events", main)

    def test_the_route_notice_is_still_inline_and_immediate(self):
        """A fallback is an event, not context: it must never move behind a click."""
        main = read("app/main.js")
        self.assertIn("function setNotice(", main)
        block = main.split("function setNotice(", 1)[1].split("\n}\n", 1)[0]
        self.assertIn("el.hidden = !state.notice", block)
        self.assertIn("el.textContent = state.notice", block)
        self.assertNotIn("context", block)
        html = read("app/index.html")
        self.assertRegex(
            html,
            r'<div class="routenotice" id="route-notice" role="status" hidden>',
        )

    def test_the_snapshot_chip_keeps_its_warn_state(self):
        css = read("app/style.css")
        self.assertIn(".snapshot-chip.warn", css)
        context = read("app/context.js")
        self.assertIn("SNAPSHOT_WARN_MS = DAY", context)
        self.assertIn("stale: age > SNAPSHOT_WARN_MS", context)

    def test_the_exports_keep_the_long_clock(self):
        ticket = read("app/ticket.js")
        self.assertIn(
            "durations are business hours on the team calendar",
            ticket,
        )
        self.assertIn("clockNoteShort(payload)", ticket)
        self.assertIn("clockNote(payload) ? ['', `_${clockNote(payload)}_`] : []", ticket)
        # the Delivery Markdown already carries the payload's own long assumption
        self.assertIn(
            "data ? `${data.assumption}; snapshot ${data.snapshot}` : ''",
            read("app/main.js"),
        )


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
