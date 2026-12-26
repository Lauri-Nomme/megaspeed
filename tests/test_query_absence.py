"""prd/96 phase 2 — S8 absence predicates computed by the page's own facts.

The boolean dimensions cannot drift from the page: the expected numbers are
recomputed here from the same functions the delivery/hygiene/jira/aging views
read (``aging.liveness``, ``ballcourt.first_review``, ``jira._cycle``,
``jira.done_keys``). A pending fact (``has_target``/``has_links``) returns the
count **plus** a gap and ``block.pending`` — never a bare negative (§5.5).
"""

from __future__ import annotations

from tests.support import insights_reference

import unittest

from analysis import aging, ballcourt, jira, rules
from tests.query_support import join_fixture, targeted_fixture
from tests.test_query_api import ApiCase
from tests.support import court_fixture


class AbsenceCase(ApiCase):
    def build(self):
        return {"demo": join_fixture(), "targeted": targeted_fixture()}

    def load(self, tenant="demo"):
        from ingest.store import connect
        con = connect(self.root / f"{tenant}.duckdb", read_only=True)
        try:
            court = court_fixture.load(con)
            data = court_fixture.load_jira(con, court)
            threads = insights_reference.load_threads(con)
        finally:
            con.close()
        return court, data, threads

    def count(self, dimension, value=True, *, metric="story_count",
              tenant="demo", **extra):
        filters = {dimension: {"eq": value}}
        reply = self.agg(
            [{"name": metric, "cohort": "all", "aggs": ["count"]}],
            tenant=tenant, filters=filters, **extra,
        )
        return reply.json()

    def rows(self, body):
        block = body["blocks"][0]
        return block, (block["rows"][0]["n"] if block["rows"] else 0)


class AbsenceTests(AbsenceCase):
    def test_has_pr_equals_the_hygiene_definition(self):
        _, data, _ = self.load()
        expected = sum(1 for story in data.stories if not story.prs)
        body = self.count("has_pr", False)
        block, count = self.rows(body)
        self.assertEqual(count, expected)
        self.assertEqual(count, 2)
        self.assertFalse(block.get("pending"))
        # the complement partitions the cohort
        _, present = self.rows(self.count("has_pr", True))
        _, total = self.rows(self.agg(
            [{"name": "story_count", "cohort": "all", "aggs": ["count"]}],
        ).json())
        self.assertEqual(present + count, total)

    def test_abandoned_and_unobserved_equal_aging_liveness(self):
        court, data, _ = self.load()
        dead = unobserved = 0
        for story in data.stories:
            done = jira.story_done_at(story)
            status = aging.liveness(court, story, done=done is not None)
            if done is not None:
                continue
            dead += status["state"] == "dead"
            unobserved += status["state"] == "unobserved"
        self.assertEqual(self.rows(self.count("abandoned", True))[1], dead)
        self.assertEqual(self.rows(self.count("unobserved", True))[1], unobserved)
        self.assertEqual(dead, 1)          # DEMO-301: idle for months
        self.assertEqual(unobserved, 2)    # DEMO-300 recent + DEMO-93 merged PR

    def test_merged_open_is_a_done_ticket_with_an_open_pr(self):
        court, data, _ = self.load()
        done = jira.done_keys(data)
        expected = sum(
            1 for story in data.stories
            if story.key in done
            and any(state.pr.get("closed_ts") is None for state in story.prs)
        )
        self.assertEqual(self.rows(self.count("merged_open", True))[1], expected)
        self.assertEqual(expected, 1)      # DEMO-97

    def test_boundary_missing_equals_the_cycle_census(self):
        _, data, _ = self.load()
        expected = {
            story.key: bool(jira._cycle(story).missing) for story in data.stories
        }
        body = self.rows(self.count("boundary_missing", True))[0]
        self.assertEqual(body["rows"][0]["n"], sum(expected.values()))
        block = self.post({
            "shape": "rows", "entity": "story",
            "fields": ["key", "boundary_missing"], "limit": 25,
        }).json()["blocks"][0]
        for row in block["rows"]:
            self.assertEqual(row["boundary_missing"], expected[row["key"]])

    def test_never_reviewed_equals_first_review_missing(self):
        court, _, _ = self.load()
        expected = sum(
            1 for state in court.prs
            if state.pr.get("closed_ts") is None
            and ballcourt.first_review(state) is None
        )
        body = self.agg(
            [{"name": "in_flight_age", "aggs": ["count"]}],
            filters={"never_reviewed": {"eq": True}},
        ).json()
        self.assertEqual(self.rows(body)[1], expected)
        self.assertEqual(expected, 3)      # PRs 96, 97, 98; PR 90 was reviewed

    def test_group_by_a_boolean_dimension(self):
        block = self.agg(
            [{"name": "story_count", "cohort": "all", "aggs": ["count"]}],
            group_by=[{"dim": "has_pr"}],
        ).json()["blocks"][0]
        counts = {row["has_pr"]: row["n"] for row in block["rows"]}
        self.assertEqual(counts, {True: 12, False: 2})

    def test_the_boolean_type_is_enforced(self):
        for value in ("yes", 1, None):
            body = self.count("has_pr", value)
            self.assertEqual(body["code"], "bad_filter", value)
        body = self.agg(
            [{"name": "story_count", "cohort": "all"}],
            filters={"has_pr": {"in": ["yes"]}},
        ).json()
        self.assertEqual(body["code"], "bad_filter")


class PendingFactTests(AbsenceCase):
    def test_has_target_and_has_links_are_pending_not_a_bare_negative(self):
        for dimension, field in (("has_target", "target_end"),
                                 ("has_links", "links")):
            body = self.count(dimension, False)
            block, count = self.rows(body)
            # the count is still returned, but it is labelled as a store gap
            self.assertEqual(count, 14)
            self.assertTrue(block["pending"], dimension)
            gap = next(g for g in body["gaps"] if g["dimension"] == dimension)
            self.assertEqual(gap["field"], field)
            self.assertIn("not ingested", gap["why"])

    def test_a_store_that_has_the_fact_is_not_pending(self):
        body = self.count("has_target", True, tenant="targeted")
        block, count = self.rows(body)
        self.assertEqual(count, 1)
        self.assertFalse(block.get("pending"))
        self.assertEqual(body["gaps"], [])
        links = self.count("has_links", True, tenant="targeted")
        self.assertEqual(self.rows(links)[1], 1)
        self.assertFalse(self.rows(links)[0].get("pending"))

    def test_rows_also_disclose_a_pending_field(self):
        block = self.post({
            "shape": "rows", "entity": "story",
            "fields": ["key", "has_target"],
            "where": {"has_target": {"eq": False}},
        }).json()
        self.assertTrue(block["blocks"][0]["pending"])
        self.assertTrue(block["gaps"])


if __name__ == "__main__":
    unittest.main()
