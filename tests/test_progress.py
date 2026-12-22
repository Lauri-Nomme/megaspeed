"""Progress-line wording and cadence (prd/14).

The reporter is shared by both scrape halves, so the noun must come from the
caller: Bitbucket walks **PRs**, Jira walks **issues**. A Jira run used to print
"57 PRs seen", which reads as if it had scraped pull requests.

    python3 -m unittest tests.test_progress -v
"""

from __future__ import annotations

import io
import unittest

from ingest.progress import ProgressReporter, format_elapsed


class ProgressLineTests(unittest.TestCase):
    def reporter(self) -> ProgressReporter:
        return ProgressReporter(stream=io.StringIO(), interval=0)

    def line(self, **kwargs) -> str:
        return self.reporter().line(
            prs_seen=57, prs_kept=57, prs_skipped=0, requests=90, events=402,
            elapsed=30, **kwargs,
        )

    def test_the_bitbucket_half_calls_them_prs(self):
        text = self.line()
        self.assertIn("57 PRs seen", text)
        self.assertIn("1.9 PR/s", text)
        self.assertNotIn("issue", text)

    def test_the_jira_half_calls_them_issues(self):
        text = self.line(unit="issue")
        self.assertIn("57 issues seen", text)
        self.assertIn("1.9 issue/s", text)
        self.assertNotIn("PRs", text)
        self.assertNotIn("PR/s", text)

    def test_a_plural_unit_is_not_doubled(self):
        self.assertIn("57 stories seen", self.line(unit="stories"))


class TickTests(unittest.TestCase):
    def test_the_interval_gate_and_the_noun(self):
        now = [100.0]
        stream = io.StringIO()
        reporter = ProgressReporter(stream=stream, interval=30, clock=lambda: now[0])
        counts = dict(prs_seen=10, prs_kept=10, prs_skipped=0, requests=12, events=30)

        self.assertFalse(reporter.tick(unit="issue", **counts))   # too early
        now[0] += 31
        self.assertTrue(reporter.tick(unit="issue", **counts))
        self.assertIn("10 issues seen", stream.getvalue())

    def test_a_disabled_reporter_prints_nothing(self):
        stream = io.StringIO()
        reporter = ProgressReporter(stream=stream, interval=0)
        self.assertFalse(reporter.tick(
            prs_seen=1, prs_kept=1, prs_skipped=0, requests=1, events=1
        ))
        self.assertEqual(stream.getvalue(), "")


class ElapsedTests(unittest.TestCase):
    def test_the_clock_shape(self):
        self.assertEqual(format_elapsed(0), "00:00")
        self.assertEqual(format_elapsed(135), "02:15")
        self.assertEqual(format_elapsed(3725), "1:02:05")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()

    # -- prd/104: progress with a denominator --------------------------------
    def test_a_known_total_adds_a_share_and_an_eta(self):
        text = self.reporter().line(
            prs_seen=120, prs_kept=6, prs_skipped=114, requests=14, events=31,
            elapsed=60, done=3, total=10,
        )
        self.assertIn("3/10 (30%)", text)
        # 7 left at 3 per minute = 140 s
        self.assertIn("ETA ~02:20", text)

    def test_no_total_means_no_percentage_and_no_eta(self):
        text = self.reporter().line(
            prs_seen=120, prs_kept=6, prs_skipped=114, requests=14, events=31,
            elapsed=60,
        )
        self.assertNotIn("%", text)
        self.assertNotIn("ETA", text)

    def test_a_stale_done_cannot_claim_more_than_the_total(self):
        text = self.reporter().line(
            prs_seen=1, prs_kept=1, prs_skipped=0, requests=1, events=1,
            elapsed=10, done=12, total=10,
        )
        self.assertIn("10/10 (100%)", text)
        self.assertNotIn("ETA", text)

    def test_nothing_done_yet_has_no_eta_to_show(self):
        text = self.reporter().line(
            prs_seen=1, prs_kept=0, prs_skipped=1, requests=1, events=0,
            elapsed=5, done=0, total=10,
        )
        self.assertIn("0/10 (0%)", text)
        self.assertNotIn("ETA", text)

    def test_tick_forwards_the_denominator(self):
        stream = io.StringIO()
        reporter = ProgressReporter(stream=stream, interval=0)
        reporter.tick(
            prs_seen=2, prs_kept=1, prs_skipped=1, requests=2, events=3,
            done=1, total=4,
        )
        self.assertIn("1/4 (25%)", stream.getvalue())

