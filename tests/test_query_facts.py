"""prd/96 phase 0 — sample emitters agree with the page function they name.

Each metric is measured on a **hand-written** store: explicit PRs, review
remarks, author debts and stories, no fixture generator and no calendar (so a
business hour equals one elapsed hour and the recompute is exact). The
equality assertion is against the page function named in the registry:

* ``review_wait`` / ``author_wait`` — ``insights_reference.reviewer_responsiveness``
* ``wip`` — ``ballcourt.queue_series``' per-person mean WIP
* ``in_flight_age`` — ``aging.in_flight``'s row ages
* ``cycle`` — ``rules.cycle_time``
* ``segment_hours`` — ``jira.segment_cohort``
* ``throughput`` — ``aging.pr_cycle_cohort`` / ``aging.story_cycle_cohort``
* ``first_review`` — ``rules.time_to_first_review``
* ``rounds`` — ``rules.rework_loops`` (merged median)
* ``story_count`` — ``jira.cohort``

The live read-only check runs only when ``MEGASPEED_QUERY_TEST_STORE`` names a
store; it never writes and never hard-codes an operator path.
"""

from __future__ import annotations

from tests.support import insights_reference

import os
import statistics
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from analysis import aging, ballcourt, jira, query_facts, query_registry, rules
from ingest.store import connect
from tests.query_support import AS_OF, REPO, T0, Fixture
from tests.support import court_fixture
from tests.support import query_reference


def rich_fixture() -> Fixture:
    fx = Fixture()
    # five merged PRs with one review remark and one post-review push each
    for index, wait in enumerate((10, 20, 30, 40, 50), start=1):
        opened = T0 + timedelta(days=index - 1)
        closed = opened + timedelta(days=4)
        fx.pr(index, "AaAa", opened, state="merged", closed=closed,
              tickets=(f"DEMO-{index}",))
        fx.review_comment(index, "RrRr", wait)
        fx.event(index, "pr_pushed", "AaAa", wait + 6, push_class="content")
    # five more merged PRs carrying a measured author debt (5, 7, 9, 11, 13 h)
    for index, debt in enumerate((5, 7, 9, 11, 13), start=20):
        opened = T0 + timedelta(days=index - 20)
        fx.pr(index, "BbBb", opened, state="merged",
              closed=opened + timedelta(days=4), tickets=(f"DEMO-{index}",))
        fx.event(index, "reviewer_changed", "BbBb", 0,
                 people=("RrRr",), change="added")
        fx.event(index, "pr_needs_work", "RrRr", 10)
        fx.event(index, "pr_pushed", "BbBb", 10 + debt, push_class="content")
    # one open PR still pending on the reviewer — the censored episode
    fx.pr(90, "CcCc", AS_OF - timedelta(days=3), tickets=("DEMO-90",))
    fx.event(90, "reviewer_changed", "CcCc", 2, people=("RrRr",), change="added")
    # stories: three completed segments, one still open
    for index in (1, 2, 3):
        created = T0 + timedelta(days=index)
        fx.story(f"DEMO-{index}", created, done=created + timedelta(days=3),
                 epic="DEMO-100",
                 events=[(created + timedelta(hours=8), "status_changed",
                          "in_review", "AaAa")])
    fx.story("DEMO-4", T0 + timedelta(days=4), epic="DEMO-100",
             events=[(T0 + timedelta(days=5), "status_changed", "in_review", "AaAa")])
    fx.epic("DEMO-100")
    return fx


def emit_metric(name, court, data, window, kind=None):
    """One metric's samples from the Python side: kept emitter or moved reference."""
    record = query_registry.METRICS[name]
    kind = kind or record["default_window_kind"]
    if name in query_reference.EMITTERS:
        return query_reference.emit(name, court, data, window, kind)
    return query_facts.emit(name, court, data, window, kind)


class EmitterCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.path = Path(cls.tmp.name) / "demo.duckdb"
        rich_fixture().write(cls.path)
        con = connect(cls.path, read_only=True)
        try:
            cls.court = court_fixture.load(con)
            cls.data = court_fixture.load_jira(con, cls.court)
        finally:
            con.close()
        cls.window = (T0 - timedelta(days=1), cls.court.snapshot)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def emit(self, name, cohort=None, window=None):
        result = emit_metric(
            name, self.court, self.data, window or self.window)
        self.assertTrue(result.available, result.reason)
        samples = result.samples
        if cohort is not None:
            samples = [s for s in samples if s.cohort == cohort]
        return samples

    # -- equality against the page functions -------------------------------- #
    def test_review_wait_equals_reviewer_responsiveness(self):
        page = insights_reference.reviewer_responsiveness(self.court, self.window)
        samples = self.emit("review_wait", cohort="completed")
        # the default filter is required: unrequired episodes are not blame
        samples = [s for s in samples if s.dims.get("required")]
        self.assertEqual(len(samples), page["review_n"])
        self.assertAlmostEqual(
            statistics.median([s.value for s in samples]),
            page["review_median_hours"], places=2,
        )

    def test_author_wait_equals_the_author_side(self):
        page = insights_reference.reviewer_responsiveness(self.court, self.window)
        samples = self.emit("author_wait", cohort="completed")
        self.assertEqual(len(samples), page["author_n"])
        self.assertAlmostEqual(
            statistics.median([s.value for s in samples]),
            page["author_median_hours"], places=2,
        )

    def test_wip_mean_equals_the_queue_series(self):
        page = ballcourt.queue_series(
            self.court, level="person", window=self.window, bucket_hours=24.0,
        )
        ours: dict[str, list[float]] = {}
        for sample in self.emit("wip", cohort="gauge_day"):
            ours.setdefault(sample.dims["person"], []).append(sample.value)
        people = [p for p in page["streams"] if p["role"] == "person"]
        self.assertTrue(people)
        for person in people:
            self.assertAlmostEqual(
                statistics.mean(ours[person["id"]]),
                person["summary"]["mean_wip"], places=2,
            )

    def test_in_flight_age_equals_aging_in_flight(self):
        page = aging.in_flight(self.court, self.data, kind="pr", stage="review")
        samples = self.emit("in_flight_age")
        self.assertEqual(
            sorted(s.value for s in samples),
            sorted(row["age_hours"] for row in page),
        )

    def test_cycle_equals_cycle_time(self):
        page = rules.cycle_time(self.court, self.window)
        samples = self.emit("cycle", cohort="completed")
        self.assertEqual(len(samples), page["n"])
        self.assertAlmostEqual(
            statistics.median([s.value for s in samples]),
            page["median_hours"], places=2,
        )

    def test_segment_hours_equals_segment_cohort(self):
        page = jira.segment_cohort(self.court, self.data)
        ours: dict[str, list[float]] = {}
        for sample in self.emit("segment_hours", cohort="completed"):
            ours.setdefault(sample.dims["segment"], []).append(sample.value)
        for segment, values in page.items():
            self.assertEqual(sorted(values), sorted(ours.get(segment, [])), segment)

    def test_throughput_equals_the_closed_in_cohorts(self):
        prs = aging.pr_cycle_cohort(self.court, self.window)
        stories = aging.story_cycle_cohort(self.court, self.data, self.window)
        samples = self.emit("throughput", cohort="completed")
        self.assertEqual(sum(1 for s in samples if s.sample_id.startswith("pr:")), len(prs))
        self.assertEqual(
            sum(1 for s in samples if s.sample_id.startswith("story:")), len(stories),
        )
        self.assertEqual(sum(s.value for s in samples), float(len(prs) + len(stories)))

    def test_first_review_equals_time_to_first_review(self):
        page = rules.time_to_first_review(self.court, self.window)
        samples = self.emit("first_review", cohort="completed")
        self.assertEqual(len(samples), page["n"])
        self.assertAlmostEqual(
            statistics.median([s.value for s in samples]),
            page["median_hours"], places=2,
        )

    def test_rounds_equals_rework_loops_merged_median(self):
        page = rules.rework_loops(self.court, self.window)
        samples = self.emit("rounds", cohort="completed")
        merged = [
            sample for sample in samples if sample.dims.get("state") == "merged"
        ]
        self.assertAlmostEqual(
            statistics.median([s.value for s in merged]),
            page["median_rounds_merged"], places=2,
        )

    def test_story_count_equals_jira_cohort(self):
        page = jira.cohort(self.data, self.window)
        samples = self.emit("story_count")
        self.assertEqual(len(samples), len(page))
        self.assertEqual(
            sorted(s.sample_id for s in samples), sorted(s.key for s in page),
        )

    # -- population honesty ------------------------------------------------- #
    def test_the_open_cohort_is_censored_and_labelled(self):
        samples = self.emit("review_wait", cohort="open")
        self.assertEqual(len(samples), 1)
        self.assertEqual(samples[0].cohort, "open")
        self.assertEqual(samples[0].dims["person"], "RrRr")
        self.assertGreaterEqual(samples[0].end, self.court.snapshot)

    def test_sample_ids_are_unique_per_metric(self):
        for name in query_registry.METRICS:
            samples = self.emit(name)
            ids = [sample.sample_id for sample in samples]
            self.assertEqual(len(ids), len(set(ids)), name)

    def test_every_emitted_sample_carries_the_declared_sample_id_dims(self):
        for name, record in query_registry.METRICS.items():
            for sample in self.emit(name):
                for part in record["sample_id"]:
                    if part == "day":
                        self.assertTrue(sample.sample_id)
                    elif part == "id":
                        self.assertTrue(sample.sample_id)
                    else:
                        self.assertIn(part, sample.dims, f"{name}.{part}")

    def test_an_unavailable_store_says_why(self):
        empty = ballcourt.BallCourt(
            intervals=[], prs=[], snapshot=AS_OF, sentinels=set(), events=0,
        )
        empty_jira = jira.JiraData()
        for name in ("review_wait", "author_wait", "wip", "in_flight_age",
                     "cycle", "first_review", "rounds"):
            result = emit_metric(name, empty, empty_jira, self.window)
            self.assertFalse(result.available, name)
            self.assertTrue(result.reason, name)
        for name in ("segment_hours", "story_count"):
            result = emit_metric(name, self.court, empty_jira, self.window)
            self.assertFalse(result.available, name)
            self.assertTrue(result.reason, name)


LIVE_STORE = os.environ.get("MEGASPEED_QUERY_TEST_STORE")


@unittest.skipUnless(LIVE_STORE, "set MEGASPEED_QUERY_TEST_STORE to a read-only store")
class LiveEmitterTests(unittest.TestCase):
    """Read-only shape check against a real store; never a fabricated sample."""

    @classmethod
    def setUpClass(cls):
        con = connect(Path(LIVE_STORE), read_only=True)
        try:
            cls.court = court_fixture.load(con)
            cls.data = court_fixture.load_jira(con, cls.court)
        finally:
            con.close()
        cls.window = (cls.court.snapshot - timedelta(days=28), cls.court.snapshot)

    def test_every_metric_is_available_or_says_why(self):
        for name in query_registry.METRICS:
            result = emit_metric(name, self.court, self.data, self.window)
            if result.available:
                ids = [sample.sample_id for sample in result.samples]
                self.assertEqual(len(ids), len(set(ids)), name)
            else:
                self.assertTrue(result.reason, name)

    def test_review_wait_matches_the_live_page_number(self):
        page = insights_reference.reviewer_responsiveness(self.court, self.window)
        result = query_facts.emit("review_wait", self.court, self.data, self.window)
        required = [
            s for s in result.samples
            if s.cohort == "completed" and s.dims.get("required")
        ]
        self.assertEqual(len(required), page["review_n"])

    def test_cycle_completed_is_the_merged_page_cohort(self):
        page = rules.cycle_time(self.court, self.window)
        result = query_facts.emit("cycle", self.court, self.data, self.window)
        completed = [s for s in result.samples if s.cohort == "completed"]
        self.assertEqual(len(completed), page["n"])
        self.assertEqual(
            statistics.median([s.value for s in completed]),
            page["median_hours"],
        )
        # a declined PR is closed but never a completed cycle
        self.assertFalse(any(
            s.dims.get("state") == "declined" for s in completed
        ))

    def test_first_review_completed_matches_the_page_cohort(self):
        page = rules.time_to_first_review(self.court, self.window)
        result = emit_metric(
            "first_review", self.court, self.data, self.window,
        )
        completed = [s for s in result.samples if s.cohort == "completed"]
        self.assertEqual(len(completed), page["n"])
        # an open PR whose review already happened is completed for this metric
        self.assertTrue(any(
            s.dims.get("state") == "open" for s in completed
        ))


if __name__ == "__main__":
    unittest.main()
