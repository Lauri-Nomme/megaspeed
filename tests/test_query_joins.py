"""prd/96 phase 3 — S7 joined dimensions, fan-out, and ``clip: true``.

Multiplicity is per dimension **and sample kind**: ``epic`` is many for a PR
sample and one for a story sample; ``sprint`` is many for a story across
carries and one for a PR sample. ``explode`` repeats samples and is therefore
legal only with ``count_distinct``; every block echoes the policy and
``n_basis``. ``clip: true`` prices only the hours inside the window and is
labelled non-page-equal.
"""

from __future__ import annotations

import unittest

from analysis import ballcourt, rules
from tests.query_support import join_fixture
from tests.test_query_api import ApiCase
from tests.support import court_fixture


class JoinCase(ApiCase):
    def build(self):
        return {"demo": join_fixture()}

    def aggregate(self, metric, aggs, *, group_by=None, cohort=None, **extra):
        item = {"name": metric, "aggs": aggs}
        if cohort is not None:
            item["cohort"] = cohort
        document = {"shape": "aggregate", "metrics": [item],
                    "window": {"days": 3650}}
        if group_by:
            document["group_by"] = group_by
        document.update(extra)
        return self.post(document)


class EpicJoinTests(JoinCase):
    def test_pr_epic_primary_counts_a_multi_ticket_pr_once(self):
        block = self.aggregate(
            "in_flight_age", ["count"],
            group_by=[{"dim": "epic", "fanout": "primary"}],
        ).json()["blocks"][0]
        counts = {row["epic"]: row["n"] for row in block["rows"]}
        # PR 90 carries two tickets (DEMO-100 and DEMO-200); the canonical
        # ticket is DEMO-91, so primary puts it under DEMO-200 only
        self.assertEqual(counts, {"DEMO-100": 2, "DEMO-200": 1, "DEMO-999": 1})
        self.assertEqual(block["fanout"],
                         [{"dim": "epic", "policy": "primary",
                           "multiplicity": "many"}])
        self.assertEqual(block["n_basis"], "samples")

    def test_pr_epic_explode_repeats_and_needs_count_distinct(self):
        block = self.aggregate(
            "in_flight_age", ["count_distinct"],
            group_by=[{"dim": "epic", "fanout": "explode"}],
        ).json()["blocks"][0]
        counts = {row["epic"]: row["count_distinct"] for row in block["rows"]}
        # PR 90 now appears under both epics; the distinct count is unchanged
        self.assertEqual(counts, {"DEMO-100": 3, "DEMO-200": 1, "DEMO-999": 1})
        self.assertEqual(block["n_basis"], "joined_rows")
        self.assertFalse(block["page_equal"])
        self.assertEqual(block["fanout"][0]["policy"], "explode")

    def test_wait_by_epic_with_the_fanout_stated(self):
        primary = self.aggregate(
            "review_wait", ["count"],
            group_by=[{"dim": "epic"}],
        ).json()["blocks"][0]
        self.assertEqual(primary["fanout"][0]["policy"], "primary")
        self.assertEqual(
            {row["epic"]: row["n"] for row in primary["rows"]},
            {"DEMO-100": 4, "DEMO-200": 2, "DEMO-999": 1},
        )
        exploded = self.aggregate(
            "review_wait", ["count_distinct"],
            group_by=[{"dim": "epic", "fanout": "explode"}],
        ).json()["blocks"][0]
        self.assertEqual(
            {row["epic"]: row["count_distinct"] for row in exploded["rows"]},
            {"DEMO-100": 5, "DEMO-200": 2, "DEMO-999": 1},
        )

    def test_unknown_epic_key_is_a_left_join_with_missing_state(self):
        block = self.aggregate(
            "story_count", ["count"], cohort="all",
            group_by=[{"dim": "epic"}],
        ).json()["blocks"][0]
        states = {row["epic"]: row["epic_state"] for row in block["rows"]}
        self.assertEqual(states["DEMO-999"], "missing")
        self.assertEqual(states["DEMO-100"], "open")
        self.assertEqual(states["DEMO-200"], "closed")

    def test_a_joined_dimension_can_filter(self):
        block = self.aggregate(
            "story_count", ["count"], cohort="all",
            filters={"epic": {"eq": "DEMO-200"}},
        ).json()["blocks"][0]
        self.assertEqual(block["rows"][0]["n"], 2)

    def test_story_epic_is_single_valued(self):
        block = self.aggregate(
            "story_count", ["count"], cohort="all",
            group_by=[{"dim": "epic"}],
        ).json()["blocks"][0]
        self.assertEqual(
            {row["epic"]: row["n"] for row in block["rows"]},
            {"DEMO-100": 10, "DEMO-200": 2, "DEMO-999": 2},
        )
        refused = self.aggregate(
            "story_count", ["count"], cohort="all",
            group_by=[{"dim": "epic", "fanout": "explode"}],
        ).json()
        self.assertEqual(refused["code"], "fanout_not_allowed")
        self.assertEqual(refused["path"], "group_by[0].fanout")


class SprintJoinTests(JoinCase):
    def test_carried_story_primary_versus_explode(self):
        primary = self.aggregate(
            "story_count", ["count"], cohort="all",
            group_by=[{"dim": "sprint", "fanout": "primary"}],
        ).json()["blocks"][0]
        self.assertEqual(
            {row["sprint"]: row["n"] for row in primary["rows"]},
            {1: 5, 2: 1, None: 8},
        )
        exploded = self.aggregate(
            "story_count", ["count_distinct"], cohort="all",
            group_by=[{"dim": "sprint", "fanout": "explode"}],
        ).json()["blocks"][0]
        # DEMO-93 was carried 1 → 2 and now counts once in each sprint
        self.assertEqual(
            {row["sprint"]: row["count_distinct"] for row in exploded["rows"]},
            {1: 5, 2: 2, None: 8},
        )
        self.assertEqual(exploded["n_basis"], "joined_rows")

    def test_sprint_on_a_pr_sample_is_single_valued(self):
        refused = self.aggregate(
            "in_flight_age", ["count_distinct"],
            group_by=[{"dim": "sprint", "fanout": "explode"}],
        ).json()
        self.assertEqual(refused["code"], "fanout_not_allowed")


class FanoutRejectionTests(JoinCase):
    def test_explode_refuses_every_aggregate_that_is_not_a_distinct_count(self):
        for aggs in (["sum"], ["mean"], ["p50"], ["p85"], ["count"],
                     ["count", "mean"]):
            body = self.aggregate(
                "rounds" if "sum" in aggs else "review_wait", aggs,
                group_by=[{"dim": "epic", "fanout": "explode"}],
            ).json()
            self.assertEqual(body["code"], "fanout_not_allowed", aggs)
            self.assertIn("count_distinct", body.get("valid", []))

    def test_a_fanout_on_a_single_valued_dimension_is_refused(self):
        for policy in ("primary", "explode"):
            body = self.aggregate(
                "review_wait", ["count"],
                group_by=[{"dim": "repo", "fanout": policy}],
            ).json()
            self.assertEqual(body["code"], "fanout_not_allowed", policy)
            self.assertEqual(body["path"], "group_by[0].fanout")

    def test_an_unknown_fanout_value_is_a_document_error(self):
        body = self.aggregate(
            "review_wait", ["count"],
            group_by=[{"dim": "epic", "fanout": "split"}],
        ).json()
        self.assertEqual(body["code"], "invalid_document")
        self.assertEqual(body["path"], "group_by[0].fanout")


class ClipTests(JoinCase):
    def load(self):
        from ingest.store import connect
        con = connect(self.root / "demo.duckdb", read_only=True)
        try:
            court = court_fixture.load(con)
        finally:
            con.close()
        return court

    def episode(self, pr):
        court = self.load()
        window = (court.snapshot.replace(month=1, day=1, hour=0), court.snapshot)
        for sample in rules._episodes(court, window, "review"):
            if sample["object_id"] == f"PR:DEMO/widget#{pr}":
                return sample
        self.fail(f"no review episode for PR #{pr}")

    def test_clip_prices_only_the_hours_inside_the_window(self):
        sample = self.episode(1)
        window = {"start": "2026-01-05T12:00:00Z", "end": "2026-01-05T15:00:00Z"}
        document = {
            "shape": "aggregate",
            "metrics": [{"name": "review_wait", "aggs": ["count", "mean"]}],
            "window": window, "min_n": 1,
            "filters": {"pr": {"eq": "DEMO/widget#1"}},
        }
        whole = self.post(document).json()["blocks"][0]
        self.assertFalse(whole["clip"])
        # a pr filter is a slice of the page's population, so page_equal is
        # false even unclipped (M1); clip is a second reason
        self.assertFalse(whole["page_equal"])
        self.assertIn("filtered", whole["page_equal_note"])
        self.assertEqual(whole["rows"][0]["mean"], round(sample["hours"], 2))
        clipped = self.post({**document, "clip": True}).json()["blocks"][0]
        self.assertTrue(clipped["clip"])
        self.assertFalse(clipped["page_equal"])
        self.assertIn("clipped", clipped["page_equal_note"])
        self.assertEqual(clipped["rows"][0]["mean"], 3.0)
        self.assertEqual(whole["rows"][0]["mean"], 10.0)
        self.assertEqual(clipped["straddling_n"], whole["straddling_n"])
        self.assertEqual(clipped["straddling_n"], 1)

    def test_an_episode_inside_the_window_is_unchanged(self):
        # the same episode, a window that contains it whole
        window = {"start": "2026-01-05T00:00:00Z", "end": "2026-01-05T23:59:00Z"}
        document = {
            "shape": "aggregate",
            "metrics": [{"name": "review_wait", "aggs": ["count", "mean"]}],
            "window": window, "min_n": 1,
            "filters": {"pr": {"eq": "DEMO/widget#1"}},
        }
        whole = self.post(document).json()["blocks"][0]
        clipped = self.post({**document, "clip": True}).json()["blocks"][0]
        self.assertEqual(whole["rows"][0]["mean"], clipped["rows"][0]["mean"])
        self.assertEqual(whole["straddling_n"], 0)

    def test_clip_is_capped_at_the_window_edges(self):
        window = {"start": "2026-01-05T12:00:00Z", "end": "2026-01-05T15:00:00Z"}
        document = {
            "shape": "aggregate",
            "metrics": [{"name": "review_wait", "aggs": ["count", "mean"]}],
            "window": window, "min_n": 1, "clip": True,
        }
        block = self.post(document).json()["blocks"][0]
        # every surviving episode is priced at or below its whole span
        self.assertLessEqual(block["rows"][0]["mean"], 24.0)

    def test_clip_is_refused_where_it_has_no_meaning(self):
        # a metric with no overlapped window
        no_overlap = self.aggregate("cycle", ["mean"], clip=True).json()
        self.assertEqual(no_overlap["code"], "invalid_document")
        self.assertEqual(no_overlap["path"], "clip")
        # the wrong window kind for an overlapped metric
        wrong_kind = self.aggregate(
            "review_wait", ["mean"], clip=True, window_kind="closed_in",
        ).json()
        self.assertEqual(wrong_kind["code"], "invalid_document")
        # rows and series select, they do not price a span
        rows = self.post({"shape": "rows", "entity": "pr", "fields": ["pr"],
                          "clip": True}).json()
        self.assertEqual(rows["code"], "invalid_document")
        series = self.post({
            "shape": "series",
            "metrics": [{"name": "review_wait", "aggs": ["mean"]}],
            "window": {"days": 28}, "bucket": "week", "clip": True,
        }).json()
        self.assertEqual(series["code"], "invalid_document")


if __name__ == "__main__":
    unittest.main()
