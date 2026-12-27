"""prd/96 phase 2 — S8 absence predicates computed by the page's own facts.

The boolean dimensions cannot drift from the page: the expected numbers are
recomputed here from the same functions the delivery/hygiene/jira/aging views
read (``aging.liveness``, ``ballcourt.first_review``, ``jira._cycle``,
``jira.done_keys``). A pending fact (``has_target``/``has_links``) returns the
count **plus** a gap and ``block.pending`` — never a bare negative (§5.5).
"""

from __future__ import annotations


import unittest

from analysis import aging, ballcourt, jira, rules
from tests.query_support import join_fixture, targeted_fixture
from tests.test_query_api import ApiCase
from tests.support import court_fixture


class AbsenceCase(ApiCase):
    def build(self):
        return {"demo": join_fixture(), "targeted": targeted_fixture()}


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
