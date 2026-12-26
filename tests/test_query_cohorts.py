"""QA follow-up — page cohorts, exact counts and the ``page_equal`` claim.

Regression tests for ``docs/qa-query.md`` B1, B2, M1, M2, M6, M8, M9 and M13:

* ``cycle``'s completed sample is **merged** only (a declined PR is not a
  delivered cycle), matching ``rules.cycle_time``;
* ``first_review`` completes at the review, so an open PR already reviewed is
  in the completed cohort; ``open`` means "no human review yet";
* ``page_equal`` is one definition over cohort, window kind, filters,
  grouping, clip, explosion and aggregate, not just ``clip or explode``;
* exact aggregates (count/count_distinct/last) are never hidden by ``min_n``;
* ``merged_open`` uses the canonical ticket, the same fact
  ``/api/delivery.done_open`` prints;
* the completion-bias guard is duration-only (a ``story_count`` compare is
  not priced in hours);
* the three-statistic S9 answer is refused with a hint that two fit, never a
  silently dropped block;
* ``size_wait`` is a registry pair with no page-equal counterpart.
"""

from __future__ import annotations

import unittest
from datetime import timedelta
from urllib.parse import urlencode

from analysis import ballcourt, jira, rules
from ingest.store import connect
from tests.query_support import AS_OF, REPO, T0, Fixture
from tests.test_query_api import ApiCase, call
from tests.support import court_fixture


def cohort_fixture() -> Fixture:
    """Merged, declined, reviewed-open and unreviewed-open PRs."""
    fx = Fixture()
    # PR 1 — merged and reviewed: a completed cycle and a completed wait
    fx.pr(1, "AaAa", T0, state="merged", closed=T0 + timedelta(days=4),
          tickets=("DEMO-1",), diff_size=120)
    fx.review_comment(1, "RrRr", 10)
    # PR 2 — declined but reviewed: not a completed cycle; its wait is real
    fx.pr(2, "AaAa", T0 + timedelta(days=1), state="declined",
          closed=T0 + timedelta(days=2), tickets=("DEMO-2",), diff_size=200)
    fx.review_comment(2, "RrRr", 20)
    # PR 3 — open but reviewed: the review completes the wait (B2)
    fx.pr(3, "BbBb", T0 + timedelta(days=2), tickets=("DEMO-3",),
          diff_size=80)
    fx.review_comment(3, "RrRr", 30)
    # PR 4 — open with no human review yet: the only `open` first-review sample
    fx.pr(4, "CcCc", T0 + timedelta(days=3), tickets=("DEMO-4",))
    for index in (1, 2, 3):
        fx.story(f"DEMO-{index}", T0 + timedelta(days=index),
                 done=T0 + timedelta(days=index + 2), epic="DEMO-100")
    fx.epic("DEMO-100")
    return fx


def canonical_fixture() -> Fixture:
    """One Done ticket with an open PR (canonical) and one non-canonical decoy.

    PR 1 names Done ``DEMO-1`` next to open ``DEMO-2``; the store's canonical
    ticket is the live story (``primary_ticket``), so DEMO-1 is **not**
    "Done in Jira, PR open". PR 2 names Done ``DEMO-3`` and is the real one.
    """
    fx = Fixture()
    fx.story("DEMO-1", T0, done=T0 + timedelta(days=1))
    fx.story("DEMO-2", T0, state="open")
    fx.story("DEMO-3", T0, done=T0 + timedelta(days=1))
    fx.pr(1, "AaAa", T0 + timedelta(days=2), tickets=("DEMO-1", "DEMO-2"))
    fx.pr(2, "BbBb", T0 + timedelta(days=2), tickets=("DEMO-3",))
    return fx


class CohortCase(ApiCase):
    def build(self):
        stores = super().build()
        stores["cohort"] = cohort_fixture()
        stores["canonical"] = canonical_fixture()
        return stores

    def load(self, tenant):
        con = connect(self.root / f"{tenant}.duckdb", read_only=True)
        try:
            court = court_fixture.load(con)
            data = court_fixture.load_jira(con, court)
        finally:
            con.close()
        return court, data

    def cycle(self, cohort=None, **extra):
        # the page's own cycle aggregates: n / median / p85 / p90
        metric = {"name": "cycle", "aggs": ["count", "p50", "p85"]}
        if cohort is not None:
            metric["cohort"] = cohort
        document = {
            "shape": "aggregate",
            "metrics": [metric],
            "window": {"days": 3650},
            "min_n": 1,
        }
        document.update(extra)
        return self.post(document, tenant="cohort")

    def compare(self, metrics, *, tenant="cohort", **document):
        document.setdefault("shape", "compare")
        document["metrics"] = metrics
        return self.post(document, tenant=tenant)


class CycleCohortTests(CohortCase):
    def test_completed_cycle_is_merged_only(self):
        court, _ = self.load("cohort")
        page = rules.cycle_time(
            court, (AS_OF - timedelta(days=3650), AS_OF),
        )
        block = self.cycle().json()["blocks"][0]
        row = block["rows"][0]
        # the declined PR 2 is not a completed sample
        self.assertEqual(row["n"], page["n"])
        self.assertEqual(row["n"], 1)
        self.assertEqual(row["p50"], 96.0)
        self.assertEqual(page["censored"]["declined"], 1)
        self.assertTrue(block["page_equal"])

    def test_the_open_cohort_is_the_two_unmerged_prs(self):
        block = self.cycle(cohort="open").json()["blocks"][0]
        self.assertEqual(block["rows"][0]["n"], 2)
        self.assertTrue(block["censored"])
        self.assertFalse(block["page_equal"])
        self.assertIn("cohort", block["page_equal_note"])


class FirstReviewCohortTests(CohortCase):
    def test_a_reviewed_open_pr_is_a_completed_wait(self):
        court, _ = self.load("cohort")
        page = rules.time_to_first_review(
            court, (AS_OF - timedelta(days=3650), AS_OF),
        )
        body = self.post({
            "shape": "aggregate",
            "metrics": [{"name": "first_review", "aggs": ["count"],
                         "cohort": "completed"}],
            "window": {"days": 3650},
            "group_by": [{"dim": "state"}],
        }, tenant="cohort").json()
        block = body["blocks"][0]
        counts = {row["state"]: row["n"] for row in block["rows"]}
        # merged PR 1, declined PR 2 and reviewed-open PR 3 are all completed
        self.assertEqual(counts, {"merged": 1, "declined": 1, "open": 1})
        self.assertEqual(sum(counts.values()), page["n"])

    def test_open_means_no_human_review_yet(self):
        block = self.post({
            "shape": "aggregate",
            "metrics": [{"name": "first_review", "cohort": "open",
                         "aggs": ["count", "mean"]}],
            "window": {"days": 3650},
        }, tenant="cohort").json()["blocks"][0]
        self.assertTrue(block["censored"])
        self.assertEqual(block["rows"][0]["n"], 1)  # PR 4 only
        self.assertFalse(block["page_equal"])


class PageEqualTests(CohortCase):
    def test_a_default_aggregate_is_the_page_number(self):
        block = self.cycle().json()["blocks"][0]
        self.assertTrue(block["page_equal"])
        self.assertNotIn("page_equal_note", block)
        story = self.agg(
            [{"name": "story_count", "aggs": ["count"]}], tenant="cohort",
        ).json()["blocks"][0]
        self.assertTrue(story["page_equal"])

    def test_filters_grouping_clip_and_explode_are_slices(self):
        filtered = self.cycle(
            filters={"repo": {"eq": REPO}},
        ).json()["blocks"][0]
        self.assertFalse(filtered["page_equal"])
        self.assertIn("filtered", filtered["page_equal_note"])
        grouped = self.cycle(
            group_by=[{"dim": "repo"}],
        ).json()["blocks"][0]
        self.assertFalse(grouped["page_equal"])
        self.assertIn("grouped", grouped["page_equal_note"])
        # the default required filter is the page population, not a slice
        default = self.agg(
            [{"name": "review_wait", "aggs": ["count"]}],
            filters={"required": {"eq": True}}, tenant="cohort",
        ).json()["blocks"][0]
        self.assertTrue(default["page_equal"])
        clipped = self.agg(
            [{"name": "review_wait", "aggs": ["count"]}],
            clip=True, tenant="cohort",
        ).json()["blocks"][0]
        self.assertFalse(clipped["page_equal"])
        self.assertIn("clipped", clipped["page_equal_note"])
        exploded = self.agg(
            [{"name": "in_flight_age", "aggs": ["count_distinct"]}],
            group_by=[{"dim": "epic", "fanout": "explode"}],
        ).json()["blocks"][0]
        self.assertFalse(exploded["page_equal"])
        self.assertIn("exploded", exploded["page_equal_note"])

    def test_gauge_quantiles_have_no_page_equivalent(self):
        block = self.agg(
            [{"name": "wip", "aggs": ["count", "mean", "p50", "p85"]}],
            tenant="cohort",
        ).json()["blocks"][0]
        self.assertFalse(block["page_equal"])
        self.assertIn("renders mean only", block["page_equal_note"])
        mean_only = self.agg(
            [{"name": "wip", "aggs": ["mean"]}], tenant="cohort",
        ).json()["blocks"][0]
        self.assertTrue(mean_only["page_equal"])

    def test_a_closed_in_compare_is_not_page_equal(self):
        block = self.compare(
            [{"name": "cycle", "aggs": ["count"]}],
            window={"days": 28}, compare={"mode": "previous"},
            tenant="cohort",
        ).json()["blocks"][0]
        self.assertFalse(block["page_equal"])
        self.assertFalse(block["left"]["page_equal"])
        self.assertIn("created cohort", block["left"]["page_equal_note"])


#: The page's aggregate truth, one request per cell: does asking for this
#: aggregate **alone** keep the block a page number? (QA minor "aggregate-blind")
PAGE_EQUAL_TRUTH = {
    # reviewer_responsiveness: n + median; the queue's response table adds p90.
    # No p85, no mean, no p75.
    "review_wait": {
        "count": True, "p50": True, "p90": True,
        "mean": False, "p75": False, "p85": False, "max": False,
    },
    # cycle_time: n + median + p85 + p90; the mean/p75 are not rendered.
    "cycle": {
        "count": True, "p50": True, "p85": True, "p90": True,
        "mean": False, "p75": False,
    },
    # mean_wip only: the gauge's quantiles and the sample count are a slice.
    "wip": {
        "mean": True,
        "count": False, "count_distinct": False,
        "p50": False, "p75": False, "p85": False, "p90": False,
    },
    # time_to_first_review: n + median + p85 + p90.
    "first_review": {
        "count": True, "p50": True, "p85": True, "p90": True,
        "mean": False, "p75": False,
    },
    # rework_loops: n + mean + total + median + p90 (no p75/p85).
    "rounds": {
        "count": True, "mean": True, "sum": True, "p50": True, "p90": True,
        "p75": False, "p85": False,
    },
}


class PageEqualAggregateTests(CohortCase):
    """QA minor — ``page_equal`` depends on the aggregates requested (M1)."""

    def test_each_metric_aggregate_has_the_page_truth(self):
        for metric, table in PAGE_EQUAL_TRUTH.items():
            for agg, expected in table.items():
                with self.subTest(metric=metric, agg=agg):
                    reply = self.agg(
                        [{"name": metric, "aggs": [agg]}], tenant="cohort",
                    )
                    self.assertEqual(reply.status, 200, reply.text)
                    block = reply.json()["blocks"][0]
                    self.assertEqual(
                        block["page_equal"], expected,
                        f"{metric} [{agg}]: {block.get('page_equal_note')}",
                    )
                    if expected:
                        self.assertNotIn("page_equal_note", block)
                    else:
                        self.assertIn("no page equivalent", block["page_equal_note"])

    def test_one_non_page_aggregate_makes_a_mixed_block_false(self):
        mixed = self.agg(
            [{"name": "wip", "aggs": ["mean", "count"]}], tenant="cohort",
        ).json()["blocks"][0]
        self.assertFalse(mixed["page_equal"])
        self.assertIn("count", mixed["page_equal_note"])
        cycle = self.agg(
            [{"name": "cycle", "aggs": ["count", "p50", "mean"]}],
            tenant="cohort",
        ).json()["blocks"][0]
        self.assertFalse(cycle["page_equal"])
        self.assertIn("mean", cycle["page_equal_note"])

    def test_the_note_names_the_page_aggregates(self):
        block = self.agg(
            [{"name": "review_wait", "aggs": ["p85"]}], tenant="cohort",
        ).json()["blocks"][0]
        self.assertFalse(block["page_equal"])
        note = block["page_equal_note"]
        self.assertIn("review_wait p85", note)
        self.assertIn("count, p50, p90", note)

    def test_cycle_p85_is_a_page_number(self):
        # the registry's equality source, rules.cycle_time, renders p85_hours
        # (and the cycle_p85 trend), so p85 is not an overclaim for cycle
        court, _ = self.load("cohort")
        page = rules.cycle_time(court, (AS_OF - timedelta(days=3650), AS_OF))
        self.assertIsNotNone(page["p85_hours"])
        block = self.agg(
            [{"name": "cycle", "aggs": ["p85"]}], tenant="cohort",
        ).json()["blocks"][0]
        self.assertTrue(block["page_equal"])


class ExactCountTests(CohortCase):
    def test_an_empty_count_is_zero_not_suppressed(self):
        row = self.post({
            "shape": "aggregate",
            "metrics": [{"name": "review_wait", "cohort": "open",
                         "aggs": ["count"]}],
            "window": {"days": 28},
        }, tenant="cohort").json()["blocks"][0]["rows"][0]
        self.assertEqual(row["n"], 0)
        self.assertNotIn("suppressed", row)

    def test_a_small_exact_count_group_is_returned(self):
        block = self.post({
            "shape": "aggregate",
            "metrics": [{"name": "review_wait", "aggs": ["count"]}],
            "window": {"days": 3650},
            "group_by": [{"dim": "person"}],
            "min_n": 5,
        }, tenant="cohort").json()["blocks"][0]
        self.assertEqual(block["rows_total"], 1)
        self.assertEqual(block["rows_returned"], 1)
        self.assertEqual(block["suppressed_omitted"], 0)
        self.assertEqual(block["rows"][0]["person"], "RrRr")
        self.assertEqual(block["rows"][0]["n"], 3)
        self.assertNotIn("suppressed", block["rows"][0])

    def test_count_distinct_and_last_survive_the_floor(self):
        row = self.post({
            "shape": "aggregate",
            "metrics": [{"name": "review_wait",
                         "aggs": ["count", "count_distinct"]}],
            "window": {"days": 3650},
            "min_n": 5,
        }, tenant="cohort").json()["blocks"][0]["rows"][0]
        self.assertEqual(row["n"], 3)
        self.assertEqual(row["count_distinct"], 3)
        self.assertNotIn("suppressed", row)
        last = self.agg(
            [{"name": "in_flight_age", "aggs": ["count", "last"]}],
            tenant="cohort",
        ).json()["blocks"][0]["rows"][0]
        self.assertEqual(last["n"], 2)  # the two open PRs
        self.assertIsNotNone(last["last"])
        self.assertNotIn("suppressed", last)


class CanonicalMergedOpenTests(CohortCase):
    def count(self, key=None):
        filters = {"merged_open": {"eq": True}}
        if key is not None:
            filters["ticket"] = {"eq": key}
        return self.agg(
            [{"name": "story_count", "cohort": "all", "aggs": ["count"]}],
            filters=filters, tenant="canonical",
        ).json()["blocks"][0]["rows"][0]["n"]

    def test_merged_open_uses_the_canonical_ticket(self):
        self.assertEqual(self.count(), 1)

    def test_the_non_canonical_done_ticket_is_not_flagged(self):
        self.assertEqual(self.count("DEMO-1"), 0)
        self.assertEqual(self.count("DEMO-3"), 1)

    def test_it_equals_the_delivery_done_open_panel(self):
        reply = call("/api/delivery", query=urlencode({"tenant": "canonical"}))
        self.assertEqual(reply.status, 200)
        self.assertEqual(reply.json()["done_open"]["count"], self.count())


class CountCompareMaturityTests(CohortCase):
    def test_a_story_count_compare_is_not_priced_in_hours(self):
        reply = self.compare(
            [{"name": "story_count", "cohort": "completed",
              "aggs": ["count"]}],
            window={"days": 28}, compare={"mode": "previous"}, tenant="demo",
        )
        self.assertEqual(reply.status, 200, reply.text)
        block = reply.json()["blocks"][0]
        self.assertEqual(block["window_kind"], "created")
        self.assertIn("n_left", block["delta"])


class SizeWaitPageEqualityTests(CohortCase):
    def test_size_wait_has_no_page_equal_counterpart(self):
        block = self.post({
            "shape": "aggregate",
            "metrics": [{"name": "first_review", "aggs": ["corr"]}],
            "window": {"days": 3650},
        }, tenant="cohort").json()["blocks"][0]
        self.assertEqual(block["pair"], "size_wait")
        self.assertFalse(block["page_equal"])
        self.assertIn("cycle", block["page_equal_note"])
        self.assertIn("cycle", block["definition"])


class StatisticBudgetTests(CohortCase):
    def test_three_statistics_say_two_fit(self):
        reply = self.post({
            "shape": "aggregate",
            "metrics": [
                {"name": "first_review", "aggs": ["corr"]},
                {"name": "first_review", "aggs": ["histogram"]},
                {"name": "review_wait",
                 "aggs": ["count", "p85", "share_over"]},
            ],
            "window": {"days": 3650},
            "reference": {"metric": "first_review", "quantile": 0.85},
        }, tenant="cohort")
        if reply.status == 200:
            body = reply.json()
            self.assertLessEqual(body["bytes"], 8192)
            self.assertEqual(len(body["blocks"]), 3)
            return
        self.assertEqual(reply.status, 400)
        body = reply.json()
        self.assertEqual(body["code"], "budget")
        self.assertIn("two S9 statistics", body["hint"])


if __name__ == "__main__":
    unittest.main()
