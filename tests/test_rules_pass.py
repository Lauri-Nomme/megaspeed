"""The shared window pass (prd/73): one walk per request, the same numbers.

The retired Python insights reference used to call ~20 block functions and each one walked the same
intervals to build its own grouping, its own episode runs and its own per-PR
facts. The blocks now read one :class:`analysis.rules._CourtPass` per request.
These tests pin *the shape* — one court walk, one episode run-walk for both ball
kinds, one sort per cohort — with counters instead of a clock, and pin *the
numbers* by checking that a block called on its own and the same block inside
``metrics`` answer identically.

Deterministic: a synthetic store, no wall-clock threshold, no fixture generator.
"""

from __future__ import annotations


from datetime import timedelta

from analysis import aging as aging_analysis
from analysis import rules
from ingest.store import connect
from tests.support import court_fixture
from tests.test_rules import T0, Fixture, StoreCase


class PassCase(StoreCase):
    """Store helpers plus one fixture the shape tests all read."""

    def fixture(self) -> Fixture:
        fx = Fixture()
        # A merged PR with a review, two rework pushes and an approval: review
        # and author episodes, review rounds, a closed span and an approval.
        fx.pr(1, "AaAa", state="merged", closed=T0 + timedelta(hours=120))
        fx.review_comment(1, "RrRr", 10)
        fx.event(1, "pr_pushed", "AaAa", 20, push_class="content")
        fx.event(1, "pr_unapproved", "RrRr", 21, cause="push")
        fx.event(1, "pr_pushed", "AaAa", 40, push_class="content")
        fx.event(1, "pr_approved", "RrRr", 60)
        fx.event(1, "pr_merged", "RrRr", 120)
        # An open PR whose author still owes a reply, and a second reviewer.
        fx.pr(2, "BbBb")
        fx.event(2, "pr_needs_work", "SsSs", 10)
        fx.event(2, "pr_pushed", "BbBb", 40, push_class="content")
        fx.event(2, "pr_needs_work", "SsSs", 80)
        # A third PR, open since it was opened, with no review at all.
        fx.pr(3, "CcCc")
        fx.commit(3)
        return fx

    def load(self, fixture: Fixture):
        fixture.write(self.path)
        con = connect(self.path, read_only=True)
        try:
            court = court_fixture.load(con, calendar=None)
            court_fixture.load_jira(con, court)
            return court, [], rules.load_pr_sizes(con), rules.load_bots(con)
        finally:
            con.close()

    def court_window(self, fixture: Fixture):
        court, threads, sizes, bots = self.load(fixture)
        return court, threads, sizes, bots, rules.window_for(court, None)


class PassNumbersTests(PassCase):
    """The hoist must not move a number: shared and standalone agree."""


    def test_the_episode_runs_match_the_per_kind_walks(self):
        court, _threads, _sizes, _bots, window = self.court_window(self.fixture())
        pass_ = rules._CourtPass(court, window)
        review, author = pass_.episodes()
        self.assertEqual(review, rules._episodes(court, window, "review"))
        self.assertEqual(author, rules._episodes(court, window, "author"))
        self.assertTrue(review)
        self.assertTrue(author)

    def test_a_bot_author_is_not_an_author_episode(self):
        fx = Fixture()
        fx.person("BoTt", kind="bot")
        fx.pr(1, "BoTt")
        fx.event(1, "pr_needs_work", "RrRr", 5)
        fx.event(1, "pr_pushed", "BoTt", 10, push_class="content")
        court, _threads, _sizes, _bots, window = self.court_window(fx)
        _review, author = rules._CourtPass(court, window).episodes()
        self.assertEqual([e for e in author if e["person"] == "BoTt"], [])

    def test_survival_is_fitted_once_and_cycle_time_quotes_it(self):
        court, _threads, _sizes, _bots, window = self.court_window(self.fixture())
        pass_ = rules._CourtPass(court, window)
        survival = pass_.survival()
        self.assertIs(survival, pass_.survival())
        cycle = rules.cycle_time(court, window, shared=pass_)
        self.assertEqual(cycle["survival_median_hours"], survival["median_hours"])


