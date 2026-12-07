"""prd/100 — cohort-qualified dimensions and the deprecated alias path.

Every number names its population (P1) and a rename is a versioned move with an
alias, never a silent redefinition (P4). Pinned here:

* ``sprint_member`` (the sprint's story set: every sprint a story was attached
  to during its window) and ``sprint_primary`` (the story's sprint field as the
  store keeps it) are **both** obtainable and give different numbers for a
  carried story — the defect the PRD opens with;
* the bare names ``sprint``/``epic``/``state`` still work, resolve to the
  primary cohort, are echoed in ``dimension_cohorts`` and marked deprecated in
  a caveat;
* a membership cohort is many-valued: grouping it needs ``count_distinct`` and
  ``fanout: explode``, and asking for ``primary`` is refused rather than
  silently equalised with the field;
* ``state_at_close`` is refused with ``unsupported_cohort`` because the store
  does not keep a per-ticket state-at-close history (the sprint digest carries
  that cohort for sprint aggregates instead);
* the catalog projection of the new names and aliases is exposed for the
  registry to publish.
"""

from __future__ import annotations

import unittest

from server import query_layer
from tests.query_support import join_fixture
from tests.test_query_api import ApiCase


class CohortDimensionCase(ApiCase):
    """The join fixture: DEMO-93 is carried from sprint 1 to sprint 2."""

    def build(self):
        return {"demo": join_fixture()}

    def aggregate(self, aggs, *, group_by=None, filters=None, **extra):
        document = {
            "shape": "aggregate",
            "metrics": [{"name": "story_count", "aggs": aggs}],
            "window": {"days": 3650},
        }
        if group_by:
            document["group_by"] = group_by
        if filters:
            document["filters"] = filters
        document.update(extra)
        return self.post(document)

    def counts(self, reply, key):
        block = reply.json()["blocks"][0]
        return {row[key]: row["count_distinct"] if "count_distinct" in row
                else row["n"] for row in block["rows"]}


class SprintCohortTests(CohortDimensionCase):
    def test_member_and_primary_are_two_answers_not_one(self):
        primary = self.aggregate(["count"], group_by=[{"dim": "sprint_primary"}])
        member = self.aggregate(
            ["count_distinct"], group_by=[{"dim": "sprint_member"}],
        )
        current = self.aggregate(["count"], group_by=[{"dim": "sprint_current"}])
        self.assertEqual(primary.status, 200, primary.body)
        self.assertEqual(member.status, 200, member.body)
        self.assertEqual(current.status, 200, current.body)
        primary_rows = self.counts(primary, "sprint_primary")
        member_rows = self.counts(member, "sprint_member")
        current_rows = self.counts(current, "sprint_current")
        # sprint 2 holds DEMO-5 (its field) and DEMO-93 (carried from 1):
        # membership counts both, the primary field counts only DEMO-5, and
        # "attached today" moves DEMO-93 to sprint 2 (5 → 4 in sprint 1)
        self.assertEqual(primary_rows[2], 1)
        self.assertEqual(member_rows[2], 2)
        self.assertEqual(current_rows[2], 2)
        self.assertEqual(current_rows[1], 4)
        # the answers are distinguishable, each labels its own population
        self.assertEqual(
            primary.json()["dimension_cohorts"]["sprint_primary"],
            {"resolved": "sprint_primary", "cohort": "primary",
             "deprecated": False},
        )
        self.assertEqual(
            member.json()["dimension_cohorts"]["sprint_member"]["cohort"],
            "member",
        )
        self.assertEqual(member.json()["blocks"][0]["fanout"],
                         [{"dim": "sprint_member", "policy": "explode",
                           "multiplicity": "many"}])
        self.assertEqual(
            current.json()["dimension_cohorts"]["sprint_current"]["cohort"],
            "current",
        )
        self.assertEqual(current.json()["blocks"][0]["fanout"],
                         [{"dim": "sprint_current", "policy": "primary",
                           "multiplicity": "one"}])

    def test_bare_sprint_is_a_deprecated_alias_that_still_answers(self):
        reply = self.aggregate(["count"], group_by=[{"dim": "sprint"}])
        self.assertEqual(reply.status, 200, reply.body)
        body = reply.json()
        # back-compat: the column keeps the name the caller asked for
        self.assertIn("sprint", body["blocks"][0]["rows"][0])
        self.assertEqual(
            body["dimension_cohorts"],
            {"sprint": {"resolved": "sprint_primary", "cohort": "primary",
                        "deprecated": True}},
        )
        self.assertTrue(
            any("'sprint' is deprecated" in caveat
                and "'sprint_primary'" in caveat
                for caveat in body["caveats"]),
            body["caveats"],
        )
        # the naming layer's version travels, so an old document is identifiable
        self.assertEqual(body["cohort_version"], query_layer.COHORT_VERSION)
        # the alias resolves to the primary cohort, not to the membership
        resolved = self.aggregate(["count"],
                                  group_by=[{"dim": "sprint_primary"}])
        self.assertEqual(self.counts(reply, "sprint"),
                         self.counts(resolved, "sprint_primary"))

    def test_a_membership_filter_matches_any_attachment(self):
        # DEMO-93 was attached to sprints 1 and 2; both selects find it
        for sid, expected in ((1, 5), (2, 2)):
            reply = self.aggregate(
                ["count"], filters={"sprint_member": {"eq": sid}},
            )
            self.assertEqual(reply.status, 200, reply.body)
            block = reply.json()["blocks"][0]
            self.assertEqual(block["rows"][0]["n"], expected, sid)
        # "attached today" is one value: DEMO-93 is in sprint 2, not sprint 1
        today = self.aggregate(["count"], filters={"sprint_current": {"eq": 1}})
        self.assertEqual(today.json()["blocks"][0]["rows"][0]["n"], 4)
        self.assertEqual(
            today.json()["blocks"][0]["rows"][0]["n"],
            self.aggregate(["count"],
                           filters={"sprint_member": {"eq": 1}}
                           ).json()["blocks"][0]["rows"][0]["n"] - 1,
        )

    def test_membership_primary_fanout_is_refused(self):
        reply = self.aggregate(
            ["count_distinct"],
            group_by=[{"dim": "sprint_member", "fanout": "primary"}],
        )
        self.assertEqual(reply.status, 400, reply.body)
        body = reply.json()
        self.assertEqual(body["code"], "fanout_not_allowed")
        self.assertIn("sprint_primary", body["hint"])

    def test_membership_needs_a_distinct_count(self):
        reply = self.aggregate(["count"],
                               group_by=[{"dim": "sprint_member"}])
        self.assertEqual(reply.status, 400, reply.body)
        self.assertEqual(reply.json()["code"], "fanout_not_allowed")

    def test_epic_member_and_primary_differ_for_a_two_ticket_pr(self):
        # in_flight_age samples per PR, so PR 90 (two tickets, two epics) is
        # the many-to-one case: membership counts it under both epics, the
        # primary field only under its canonical ticket's epic (DEMO-200).
        member = self.post({
            "shape": "aggregate",
            "metrics": [{"name": "in_flight_age", "aggs": ["count_distinct"]}],
            "window": {"days": 3650},
            "group_by": [{"dim": "epic_member"}],
        })
        primary = self.post({
            "shape": "aggregate",
            "metrics": [{"name": "in_flight_age", "aggs": ["count"]}],
            "window": {"days": 3650},
            "group_by": [{"dim": "epic_primary"}],
        })
        self.assertEqual(member.status, 200, member.body)
        self.assertEqual(primary.status, 200, primary.body)
        member_rows = self.counts(member, "epic_member")
        primary_rows = self.counts(primary, "epic_primary")
        self.assertEqual(member_rows, {"DEMO-100": 3, "DEMO-200": 1,
                                       "DEMO-999": 1})
        self.assertEqual(primary_rows, {"DEMO-100": 2, "DEMO-200": 1,
                                        "DEMO-999": 1})
        self.assertEqual(
            member.json()["blocks"][0]["rows"][0].get("epic_state"),
            "open",
        )

    def test_state_now_answers_and_state_at_close_is_refused(self):
        now = self.aggregate(["count"], group_by=[{"dim": "state_now"}])
        self.assertEqual(now.status, 200, now.body)
        self.assertEqual(self.counts(now, "state_now"),
                         {"done": 7, "open": 7})
        self.assertEqual(
            now.json()["dimension_cohorts"]["state_now"]["cohort"], "now",
        )
        closed = self.aggregate(["count"], group_by=[{"dim": "state_at_close"}])
        self.assertEqual(closed.status, 400, closed.body)
        body = closed.json()
        self.assertEqual(body["code"], "unsupported_cohort")
        self.assertIn("state-at-close", body["error"])
        self.assertIn("prd/93", body["error"])
        # the same refusal applies to a filter, never a silent ignore
        filtered = self.aggregate(
            ["count"], filters={"state_at_close": {"eq": "done"}},
        )
        self.assertEqual(filtered.status, 400, filtered.body)
        self.assertEqual(filtered.json()["code"], "unsupported_cohort")

    def test_one_cohort_is_asked_once(self):
        reply = self.aggregate(
            ["count"],
            group_by=[{"dim": "sprint"}, {"dim": "sprint_primary"}],
        )
        self.assertEqual(reply.status, 400, reply.body)
        self.assertEqual(reply.json()["code"], "invalid_document")
        self.assertIn("same cohort", reply.json()["error"])

    def test_a_plain_dimension_carries_no_cohort_block(self):
        reply = self.post({
            "shape": "aggregate",
            "metrics": [{"name": "in_flight_age", "aggs": ["count"]}],
            "window": {"days": 3650},
            "group_by": [{"dim": "repo"}],
        })
        self.assertEqual(reply.status, 200, reply.body)
        self.assertNotIn("dimension_cohorts", reply.json())


class CohortCatalogProjectionTests(unittest.TestCase):
    def test_the_rename_is_recorded_with_its_aliases(self):
        projection = query_layer.catalog_cohort_dimensions()
        self.assertGreaterEqual(projection["cohort_version"], 1)
        for name in ("sprint_member", "sprint_primary", "sprint_current",
                     "epic_member", "epic_primary", "state_now",
                     "state_at_close"):
            self.assertIn(name, projection["dimensions"])
        self.assertEqual(
            projection["aliases"]["sprint"],
            {"resolves_to": "sprint_primary", "deprecated": True},
        )
        self.assertFalse(
            projection["dimensions"]["state_at_close"]["available"],
        )
        # every cohort name resolves to its registered base dimension
        for name, meta in query_layer.COHORT_DIMENSIONS.items():
            resolved, record = query_layer.resolve_dimension(name)
            self.assertEqual(resolved, name)
            self.assertEqual(record["base"], meta["base"])


if __name__ == "__main__":
    unittest.main()
