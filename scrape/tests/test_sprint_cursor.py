"""prd/44 NFR-2 — the sprint-membership cursor.

The Jira scrape used to read every sprint's membership on every run: one
``/rest/agile/1.0/sprint/{id}/issue`` request per sprint, forever, even though a
closed sprint's membership cannot change once its ``completeDate`` is final.
This pins the fix:

* the first (bootstrap) run reads every sprint;
* an incremental run reads only active/future sprints — **zero** closed-sprint
  membership requests;
* a closed sprint whose ``completeDate`` moves is re-read;
* the cache lives in the state dir, next to the issue cursor.

    python3 -m unittest discover -s scrape/tests -v
"""

from __future__ import annotations

import re
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from ingest import jira_fixtures
from ingest.config import Config
from ingest.scrape_jira import (
    SPRINT_STATE_FILE,
    SPRINT_WATERMARK_DAYS,
    _sprint_membership_candidates,
    scrape,
)
from ingest.transport import FixtureJiraTransport

SPRINT_ISSUE = re.compile(r"^/rest/agile/1\.0/sprint/(?P<id>\d+)/issue$")
SOURCE = "jira-fixture"


class RecordingJiraTransport:
    """The real fixture transport, plus the sprint-issue request log."""

    def __init__(self, bundle: dict):
        self.inner = FixtureJiraTransport(bundle)
        self.paths: list[str] = []

    def get(self, path: str, params: dict | None = None) -> dict:
        self.paths.append(path)
        return self.inner.get(path, params)

    def sprint_ids(self) -> list[int]:
        return [int(match["id"]) for path in self.paths
                if (match := SPRINT_ISSUE.match(path))]


class SprintMembershipCursorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cfg = Config(
            db_path=self.root / "store.duckdb",
            identity_path=self.root / "identity.json",
            ticket_regex=r"\b[A-Z]+-\d+\b",
            key_shape=r"^[A-Z][A-Z0-9_]{0,9}-\d{1,6}$",
            repos=[],
            ticket_projects=("PROJ",),
            jira_projects=("PROJ",),
            # This suite exercises the opt-in board walk; the default reads the
            # ticket's own Sprint field and makes no /sprint/{id}/issue calls.
            jira_sprint_membership="api",
        )
        self.out = self.root / "export" / "jira.tgz"
        self.state_dir = self.root / "export" / "jira.state"
        self.fixture = jira_fixtures.generate()

    def tearDown(self):
        self.tmp.cleanup()

    def run_scrape(self, fixture: dict | None = None) -> RecordingJiraTransport:
        transport = RecordingJiraTransport(fixture or self.fixture)
        self.last_report = scrape(self.cfg, transport, SOURCE, out=self.out,
                                  state_dir=self.state_dir)
        return transport

    def test_an_incremental_run_does_not_refetch_closed_sprint_memberships(self):
        first = self.run_scrape()
        self.assertEqual(sorted(first.sprint_ids()), [1, 2, 3])
        self.assertTrue((self.state_dir / SPRINT_STATE_FILE).exists())

        second = self.run_scrape()
        # only the active sprint's membership is re-read (S3); S1/S2 are closed
        # and their completeDate did not move, so they come from the cache.
        self.assertEqual(second.sprint_ids(), [3])

        # a third unchanged run is still one request, not three
        third = self.run_scrape()
        self.assertEqual(third.sprint_ids(), [3])

    def test_a_closed_sprint_whose_completion_moved_is_re_read(self):
        self.run_scrape()
        moved = jira_fixtures.generate()
        sprint = next(row for row in moved["sprints"] if int(row["id"]) == 2)
        sprint["completeDate"] = "2026-10-10T09:00:00.000Z"
        transport = self.run_scrape(moved)
        # S2 moved -> re-read; S3 is active -> always read; S1 is untouched.
        self.assertEqual(sorted(transport.sprint_ids()), [2, 3])

    def test_a_full_run_re_reads_every_sprint(self):
        self.run_scrape()
        transport = RecordingJiraTransport(self.fixture)
        scrape(self.cfg, transport, SOURCE, out=self.out,
               state_dir=self.state_dir, full=True)
        self.assertEqual(sorted(transport.sprint_ids()), [1, 2, 3])

    def test_the_report_says_which_sprints_were_walked(self):
        """The decision must be observable without a custom transport.

        ``walked_sprint_ids`` is the run report's answer to "did this run replay
        the cache or read the board?": bootstrap reads every sprint, an unchanged
        run replays the closed ones and reads only the open one, and a sprint
        whose ``completeDate`` moved is read again -- exactly that sprint.
        """
        self.run_scrape()
        self.assertEqual(sorted(self.last_report["walked_sprint_ids"]), [1, 2, 3])

        self.run_scrape()
        self.assertEqual(self.last_report["walked_sprint_ids"], [3],
                         "an unchanged run replays the closed sprints (no request)")

        moved = jira_fixtures.generate()
        sprint = next(row for row in moved["sprints"] if int(row["id"]) == 2)
        sprint["completeDate"] = "2026-10-10T09:00:00.000Z"
        self.run_scrape(moved)
        self.assertEqual(sorted(self.last_report["walked_sprint_ids"]), [2, 3],
                         "the sprint whose completion moved is re-read, and only it")


class SprintCandidateUnitTests(unittest.TestCase):
    """``_sprint_membership_candidates`` is the whole freshness rule, pure.

    The board-level tests above only ever see three sprints (two closed, one
    active), which is inside every window and keep-list the function has. These
    pin the decisions directly: the age cutoff, the recent-closed keep list, the
    "never seen" branch, the open-sprint branch and the moved-completion branch.
    """

    def sprint(self, sid, state, start, complete=None):
        return {"id": sid, "state": state, "startDate": start, "completeDate": complete}

    def walked(self, sprints, cached, *, watermark, bootstrap=False):
        return [int(row["id"]) for row in _sprint_membership_candidates(
            sprints, cached, watermark=watermark, bootstrap=bootstrap)]

    def test_bootstrap_reads_every_sprint(self):
        sprints = [self.sprint(1, "closed", "2025-01-01T00:00:00.000Z"),
                   self.sprint(2, "active", "2026-12-01T00:00:00.000Z")]
        self.assertEqual(self.walked(sprints, {}, watermark=None, bootstrap=True), [1, 2])

    def test_an_old_closed_sprint_outside_the_keep_list_is_replayed(self):
        # seven closed sprints: the keep list is the six NEWEST, so sprint 1 is
        # neither recent nor inside the 30-day window.
        complete = "2026-01-01T00:00:00.000Z"
        sprints = [self.sprint(sid, "closed", f"2026-{month:02d}-01T00:00:00.000Z",
                               complete)
                   for sid, month in zip(range(1, 8), range(6, 13))]
        sprints[0] = self.sprint(1, "closed", "2025-01-01T00:00:00.000Z", complete)
        watermark = datetime(2027, 1, 10)
        # sprint 1 is neither in the keep list nor inside the window
        self.assertEqual(self.walked(sprints, {}, watermark=watermark),
                         [2, 3, 4, 5, 6, 7])
        # and with every sprint in the cache and nothing moved, none are read
        cached = {str(sid): {"complete_date": complete} for sid in range(1, 8)}
        self.assertEqual(self.walked(sprints, cached, watermark=watermark), [])

    def test_the_keep_list_is_the_newest_closed_sprints_not_the_oldest(self):
        sprints = [self.sprint(idx, "closed", date)
                   for idx, date in enumerate(
                       [f"2025-{month:02d}-01T00:00:00.000Z" for month in range(1, 8)], 1)]
        # never seen, and the watermark puts every startDate outside the window:
        # only the keep list can select them, and it must be the last six.
        self.assertEqual(self.walked(sprints, {}, watermark=datetime(2027, 1, 10)),
                         [2, 3, 4, 5, 6, 7])

    def test_a_never_seen_sprint_inside_the_window_is_read(self):
        sprints = [self.sprint(9, "closed", "2026-12-20T00:00:00.000Z")]
        self.assertEqual(self.walked(sprints, {}, watermark=datetime(2027, 1, 10)), [9])

    def test_a_never_seen_sprint_with_no_watermark_is_read(self):
        sprints = [self.sprint(9, "closed", "2025-01-01T00:00:00.000Z")]
        self.assertEqual(self.walked(sprints, {}, watermark=None), [9])

    def test_an_active_or_future_sprint_is_always_read_even_unseen(self):
        sprints = [self.sprint(4, "active", "2025-01-01T00:00:00.000Z"),
                   self.sprint(5, "future", "2025-01-01T00:00:00.000Z")]
        self.assertEqual(self.walked(sprints, {}, watermark=datetime(2027, 1, 10)), [4, 5])

    def test_a_cached_active_sprint_is_read_once(self):
        # a cached active sprint whose completion moved: appended by the
        # open-sprint branch and again by the moved-completion branch unless the
        # first one continues.
        sprints = [self.sprint(3, "active", "2026-12-01T00:00:00.000Z",
                               "2026-12-02T00:00:00.000Z")]
        cached = {"3": {"complete_date": "2026-12-01T00:00:00.000Z"}}
        self.assertEqual(self.walked(sprints, cached, watermark=datetime(2027, 1, 10)), [3])

    def test_the_keep_list_is_the_newest_by_start_date_even_out_of_order(self):
        # the board returns sprints in its own order, not in start-date order:
        # the six kept must be the six with the LATEST start dates.
        complete = "2026-01-01T00:00:00.000Z"
        dates = [f"2025-{month:02d}-01T00:00:00.000Z" for month in range(1, 8)]
        sprints = [self.sprint(idx, "closed", date, complete)
                   for idx, date in enumerate(dates, 1)]
        board_order = list(reversed(sprints))
        # the walk set is reported in board order; what matters is WHICH six
        self.assertEqual(sorted(self.walked(board_order, {}, watermark=datetime(2027, 1, 10))),
                         [2, 3, 4, 5, 6, 7])

    def test_a_never_seen_sprint_starting_exactly_on_the_window_is_read(self):
        watermark = datetime(2027, 1, 10)
        cutoff = (watermark - timedelta(days=SPRINT_WATERMARK_DAYS)).isoformat()
        complete = "2026-01-01T00:00:00.000Z"
        # six newer closed sprints own the keep list, so only the window can
        # select this one -- and it sits exactly on the boundary.
        newer = [self.sprint(10 + idx, "closed", f"2026-12-{20 + idx}T00:00:00.000Z",
                             complete) for idx in range(1, 7)]
        on_window = self.sprint(9, "closed", cutoff, complete)
        self.assertEqual(self.walked([on_window, *newer], {}, watermark=watermark),
                         [9, 11, 12, 13, 14, 15, 16])

    def test_a_never_seen_closed_sprint_without_a_start_date_is_not_guessed_at(self):
        # no startDate, outside the keep list (six newer sprints hold it): nothing
        # says when it ran, so it is not read -- and the string "None" must not
        # compare as if it were a date.
        complete = "2026-01-01T00:00:00.000Z"
        newer = [self.sprint(10 + idx, "closed", f"2026-12-{20 + idx}T00:00:00.000Z",
                             complete) for idx in range(1, 7)]
        unknown = self.sprint(9, "closed", None, complete)
        self.assertEqual(self.walked([unknown, *newer], {}, watermark=datetime(2027, 1, 10)),
                         [11, 12, 13, 14, 15, 16])

    def test_a_cached_future_sprint_is_read(self):
        sprints = [self.sprint(5, "future", "2026-12-01T00:00:00.000Z")]
        cached = {"5": {"complete_date": None}}
        self.assertEqual(self.walked(sprints, cached, watermark=datetime(2027, 1, 10)),
                         [5])

    def test_a_cached_closed_sprint_with_the_same_completion_is_replayed(self):
        sprints = [self.sprint(2, "closed", "2026-10-01T00:00:00.000Z",
                               "2026-10-10T00:00:00.000Z")]
        cached = {"2": {"complete_date": "2026-10-10T00:00:00.000Z"}}
        self.assertEqual(self.walked(sprints, cached, watermark=datetime(2027, 1, 10)), [])

    def test_a_cached_closed_sprint_whose_completion_moved_is_read(self):
        sprints = [self.sprint(2, "closed", "2026-10-01T00:00:00.000Z",
                               "2026-10-11T00:00:00.000Z")]
        cached = {"2": {"complete_date": "2026-10-10T00:00:00.000Z"}}
        self.assertEqual(self.walked(sprints, cached, watermark=datetime(2027, 1, 10)), [2])


if __name__ == "__main__":
    unittest.main()
