"""The shared window pass (prd/73): one walk per request, the same numbers.

``insights_reference.metrics`` used to call ~20 block functions and each one walked the same
intervals to build its own grouping, its own episode runs and its own per-PR
facts. The blocks now read one :class:`analysis.rules._CourtPass` per request.
These tests pin *the shape* — one court walk, one episode run-walk for both ball
kinds, one sort per cohort — with counters instead of a clock, and pin *the
numbers* by checking that a block called on its own and the same block inside
``metrics`` answer identically.

Deterministic: a synthetic store, no wall-clock threshold, no fixture generator.
"""

from __future__ import annotations

from tests.support import insights_reference

from datetime import timedelta

from analysis import aging as aging_analysis
from analysis import rules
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

    def court_window(self, fixture: Fixture):
        court, threads, sizes, bots = self.load(fixture)
        return court, threads, sizes, bots, rules.window_for(court, None)

    def block(self, fixture: Fixture, name: str):
        """One block, called on its own as another page would call it."""
        court, _threads, _sizes, _bots, window = self.court_window(fixture)
        return getattr(insights_reference, name)(court, window)


class PassShapeTests(PassCase):
    """How much work one request does, counted rather than timed."""

    def test_one_walk_of_the_court_per_request(self):
        insights_reference.reset_pass_counters()
        self.insights(self.fixture())
        self.assertEqual(insights_reference.pass_counters()["court_passes"], 1)

    def test_a_block_on_its_own_walks_the_court_at_most_once(self):
        insights_reference.reset_pass_counters()
        self.block(self.fixture(), "flow_efficiency")
        self.assertEqual(insights_reference.pass_counters()["court_passes"], 1)

    def test_one_episode_walk_for_both_ball_kinds(self):
        insights_reference.reset_pass_counters()
        self.block(self.fixture(), "reviewer_responsiveness")
        self.assertEqual(insights_reference.pass_counters()["episode_walks"], 1)

    def test_a_request_builds_the_episode_runs_once(self):
        insights_reference.reset_pass_counters()
        self.insights(self.fixture())
        self.assertEqual(insights_reference.pass_counters()["episode_walks"], 1)

    def test_one_sort_per_cohort_for_every_statistic_asked_of_it(self):
        values = [float(index % 11) for index in range(50)]
        insights_reference.reset_pass_counters()
        series = rules._Series(values)
        series.median()
        series.percentile(0.85)
        series.p90()
        self.assertEqual(insights_reference.pass_counters()["cohort_sorts"], 1)

    def test_a_median_and_a_p90_of_one_cohort_cost_one_sort(self):
        insights_reference.reset_pass_counters()
        metric = self.block(self.fixture(), "time_to_first_review")
        # the latency cohort (median + p90 = one sort) and RrRr's own cohort
        self.assertEqual(insights_reference.pass_counters()["cohort_sorts"], 2)
        self.assertEqual(metric["n"], 1)
        self.assertEqual(metric["median_hours"], 10.0)
        self.assertEqual(metric["p90_hours"], 10.0)

    def test_the_series_reads_the_same_values_as_the_old_helpers(self):
        values = [3.0, 1.0, 2.0, 9.0, 4.0]
        series = rules._Series(values)
        self.assertEqual(series.median(), rules._median(values))
        self.assertEqual(series.median(4), rules._median(values, 4))
        self.assertEqual(series.percentile(0.85), insights_reference._percentile(values, 0.85))
        self.assertEqual(series.p90(), rules._p90(values))
        self.assertIsNone(rules._median([]))
        self.assertIsNone(rules._p90([]))


class PassNumbersTests(PassCase):
    """The hoist must not move a number: shared and standalone agree."""

    def blocks(self):
        return {
            "time_to_first_review": lambda c, t, s, w, th: rules.time_to_first_review(c, w),
            "cycle_time": lambda c, t, s, w, th: rules.cycle_time(c, w),
            "flow_efficiency": lambda c, t, s, w, th: rules.flow_efficiency(c, w),
            "survival": lambda c, t, s, w, th: rules.time_to_merge(c, w),
            "reviewer_responsiveness": lambda c, t, s, w, th: insights_reference.reviewer_responsiveness(c, w),
            "rework_loops": lambda c, t, s, w, th: rules.rework_loops(c, w),
            "rebase_waste": lambda c, t, s, w, th: insights_reference.rebase_waste(c, w),
            "conformance": lambda c, t, s, w, th: insights_reference.conformance(c, w),
            "review_cost": lambda c, t, s, w, th: rules.review_cost(c, w),
            "pr_size": lambda c, t, s, w, th: rules.pr_size(c, w, s),
            "sentinel_queue": lambda c, t, s, w, th: insights_reference.sentinel_queue(c, w),
            "vacation_blocking": lambda c, t, s, w, th: insights_reference.vacation_blocking(c, w),
            "comment_tax": lambda c, t, s, w, th: rules.comment_tax(c, t, w),
            # the two rules that take the calibrated threshold read it twice,
            # so the comparison has to hand both sides the same one
            "stale_prs": lambda c, t, s, w, th: insights_reference.stale_prs(
                c, w, set(), threshold=th.get("stale_prs"),
            ),
            "sentinel_tail": lambda c, t, s, w, th: insights_reference.sentinel_tail(
                c, w, threshold=th.get("sentinel_tail"),
            ),
        }

    def test_every_block_reads_the_same_through_the_shared_pass(self):
        fx = self.fixture()
        court, threads, sizes, _bots, window = self.court_window(fx)
        thresholds = aging_analysis.rule_thresholds(court, None, window)
        shared = insights_reference.metrics(court, threads, window, sizes, aging=thresholds)
        for name, call in self.blocks().items():
            with self.subTest(block=name):
                self.assertEqual(
                    shared[name], call(court, threads, sizes, window, thresholds),
                    f"{name} changed when it read the shared pass",
                )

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


class DrillCapTests(StoreCase):
    """The cap keeps the rows the page renders, out of one partial sort."""

    def test_the_cap_keeps_the_rendered_prefix_of_a_long_list(self):
        rows = [
            {
                "id": f"ENG#n{index}",
                "object_id": f"PR:{index}",
                "hours": float(index % 7),
                "affected": index % 3 == 0,
            }
            for index in range(500)
        ]
        capped = insights_reference.cap_drill_down({"stale_prs": {"rows": list(rows)}}, [], cap=20)
        block = capped["stale_prs"]
        expected = insights_reference._render_order(rows, "stale_prs")[:20]
        self.assertEqual(
            [row["object_id"] for row in block["rows"]],
            [row["object_id"] for row in expected],
        )
        self.assertEqual(block["rows_total"], 500)
        self.assertEqual(block["rows_affected"], sum(1 for row in rows if row["affected"]))

    def test_a_short_list_is_left_in_the_metrics_own_order(self):
        rows = [
            {"id": f"ENG#n{index}", "object_id": f"PR:{index}",
             "hours": float(index), "affected": index == 0}
            for index in range(5)
        ]
        capped = insights_reference.cap_drill_down({"stale_prs": {"rows": list(rows)}}, [], cap=200)
        self.assertEqual(
            [row["object_id"] for row in capped["stale_prs"]["rows"]],
            [row["object_id"] for row in rows],
        )
