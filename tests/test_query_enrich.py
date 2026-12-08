"""prd/98 Part A — the query enrichments that make the morning question cheap.

A1/A3 — a PR row (and the holder point) carries the ticket context: the state
per ticket key, the canonical ticket's state, the delivery page's stale
reasons, the approval names and ``has_reviewer``. The point and the row for the
same PR are asserted **equal** to each other and to ``ballcourt.delivery_list``
/ ``tickets.done_but_open``, so the query and the pages cannot drift.

A2 — ``entity: ticket`` is the same STORY object as ``entity: story`` under the
word the question uses, with ``open_prs`` so a duplicate ticket is one filter.

A4 — rows and point page with ``limit`` + ``offset`` and echo
``rows_total``/``next_offset``; the pages neither overlap nor omit a row.

A5 — story rows name the current workflow segment and how long the story has
waited there; the cycle is the memoised one, and an unmeasurable story says why.

A6 — ``describe.index.entities`` lists point entities and ``ticket``.
"""

from __future__ import annotations

import unittest
from datetime import timedelta

from analysis import ballcourt, jira, tickets
from ingest.timeutil import iso
from tests.query_support import (
    AS_OF,
    T0,
    duplicate_fixture,
    join_fixture,
    segment_fixture,
    values_fixture,
    wip_fixture,
)
from tests.test_query_api import ApiCase


class EnrichCase(ApiCase):
    def build(self):
        stores = super().build()
        stores["join"] = join_fixture()
        stores["duplicate"] = duplicate_fixture()
        stores["segment"] = segment_fixture()
        stores["values"] = values_fixture()
        stores["wip"] = wip_fixture()
        self.fixtures = stores
        return stores

    def rows(self, entity, fields, *, tenant="duplicate", **extra):
        document = {"shape": "rows", "entity": entity, "fields": fields}
        document.update(extra)
        return self.post(document, tenant=tenant)

    def point(self, *, tenant="duplicate", **document):
        document.setdefault("shape", "point")
        return self.post(document, tenant=tenant)


def _delivery(fixture, root, tenant):
    """The page's own delivery rows and Done-but-open list for one fixture."""
    court, data = fixture.load(root / f"{tenant}.duckdb")
    delivery = ballcourt.delivery_list(
        court, done_tickets=set(jira.done_keys(data)),
    )
    by_pr = {row["object_id"]: row for row in delivery.get("rows") or ()}
    done = tickets.done_but_open(court, data, delivery)
    return court, data, delivery, by_pr, done


# --------------------------------------------------------------------------- #
# A1/A3 — PR rows and the holder point carry the same ticket context
# --------------------------------------------------------------------------- #
CONTEXT_FIELDS = [
    "pr", "state", "author", "ticket", "tickets", "ticket_states",
    "ticket_states_more", "primary_ticket_state", "stale", "stale_reasons",
    "has_reviewer", "reviewers_total", "reviewers_pending",
    "reviewers_approved", "approved",
]
#: the same facts the holder point carries (no PR state/ticket/stale column)
POINT_CONTEXT_FIELDS = [
    "pr", "author", "tickets", "ticket_states", "ticket_states_more",
    "primary_ticket_state", "stale_reasons", "has_reviewer", "reviewers_total",
    "reviewers_pending", "reviewers_approved", "approved",
]


class PrTicketContextTests(EnrichCase):
    def test_rows_match_delivery_and_hygiene_for_the_same_prs(self):
        block = self.rows(
            "pr", CONTEXT_FIELDS, tenant="join",
        ).json()["blocks"][0]
        _court, _data, _delivery_payload, delivery, done = _delivery(
            self.fixtures["join"], self.root, "join",
        )
        matched = 0
        for row in block["rows"]:
            number = row["pr"].partition("#")[2]
            page = delivery.get(f"PR:DEMO/widget#{number}")
            if page is None:
                continue  # a merged/declined row has no delivery row
            matched += 1
            self.assertEqual(row["author"], page["author"], row["pr"])
            self.assertEqual(row["stale"], page["stale"], row["pr"])
            self.assertEqual(row["stale_reasons"], page["stale_reasons"],
                             row["pr"])
            self.assertEqual(row["reviewers_pending"],
                             page["reviewers_pending"], row["pr"])
            self.assertEqual(row["reviewers_approved"],
                             page["reviewers_approved"], row["pr"])
            self.assertEqual(row["approved"], sorted(page["approved"]),
                             row["pr"])
            self.assertEqual(row["has_reviewer"],
                             bool(page["reviewers_pending"]), row["pr"])
        self.assertGreaterEqual(matched, 4)  # the open rows, hand-counted
        # hygiene's Done-but-open list is the same set the row's canonical
        # ticket state names (open PRs only; a merged PR's ticket is Done too)
        open_done = {
            row["pr"] for row in block["rows"]
            if row["state"] == "open" and row["primary_ticket_state"] == "done"
        }
        self.assertEqual(
            {f"DEMO/widget#{row['number']}" for row in done["rows"]},
            open_done,
        )
        self.assertEqual(open_done, {"DEMO/widget#97"})

    def test_ticket_states_and_primary_state(self):
        block = self.rows(
            "pr", CONTEXT_FIELDS,
            where={"pr": {"in": ["DEMO/widget#90", "DEMO/widget#97",
                                 "DEMO/widget#96"]}},
            tenant="join",
        ).json()["blocks"][0]
        rows = {row["pr"]: row for row in block["rows"]}
        stacked = rows["DEMO/widget#90"]
        self.assertEqual(stacked["tickets"], ["DEMO-90", "DEMO-91"])
        self.assertEqual(
            stacked["ticket_states"],
            {"DEMO-90": "open", "DEMO-91": "open"},
        )
        self.assertEqual(stacked["ticket_states_more"], 0)
        # primary_ticket prefers the live story with the higher number
        self.assertEqual(stacked["ticket"], "DEMO-91")
        self.assertEqual(stacked["primary_ticket_state"], "open")
        done_row = rows["DEMO/widget#97"]
        self.assertEqual(done_row["ticket_states"], {"DEMO-97": "done"})
        self.assertEqual(done_row["primary_ticket_state"], "done")
        self.assertIn("Done in Jira", " ".join(done_row["stale_reasons"]))

    def test_zero_reviewer_prs_are_filterable(self):
        block = self.rows(
            "pr", ["pr", "state", "has_reviewer", "reviewers_pending",
                   "reviewers_approved", "never_reviewed"],
            filters={"state": {"eq": "open"}},
            where={"has_reviewer": {"eq": False}},
            tenant="join",
        ).json()["blocks"][0]
        zero = {row["pr"] for row in block["rows"]}
        # #96 was opened and never touched, #98 has no events at all
        self.assertIn("DEMO/widget#96", zero)
        self.assertIn("DEMO/widget#98", zero)
        self.assertNotIn("DEMO/widget#90", zero)  # RrRr is pending
        for row in block["rows"]:
            self.assertEqual(row["reviewers_pending"], 0)
            self.assertFalse(row["has_reviewer"])

    def test_a_stacked_prs_ticket_map_is_bounded_and_counted(self):
        row = self.rows(
            "pr", ["pr", "tickets", "ticket_states", "ticket_states_more",
                   "primary_ticket_state"],
            where={"pr": {"eq": "DEMO/widget#50"}}, tenant="duplicate",
        ).json()["blocks"][0]["rows"][0]
        self.assertEqual(len(row["tickets"]), 10)
        self.assertEqual(len(row["ticket_states"]), 8)
        self.assertEqual(
            list(row["ticket_states"]),
            [f"DEMO-{200 + index}" for index in range(8)],
        )
        self.assertEqual(row["ticket_states_more"], 2)
        self.assertEqual(row["primary_ticket_state"], "open")

    def test_approvals_are_named_and_counted(self):
        block = self.rows(
            "pr", ["pr", "approved", "reviewers_approved",
                   "reviewers_pending", "has_reviewer"],
            where={"pr": {"eq": "DEMO/widget#21"}}, tenant="duplicate",
        ).json()["blocks"][0]
        row = block["rows"][0]
        self.assertEqual(row["approved"], ["RrRr"])
        self.assertEqual(row["reviewers_approved"], 1)
        self.assertEqual(row["reviewers_pending"], 0)
        # nobody is *pending* on an approved PR; the count tells the two
        # zero cases apart (approved vs never reviewed)
        self.assertFalse(row["has_reviewer"])

    def test_the_holder_point_carries_the_same_context_as_the_row(self):
        holder = self.point(
            entity="holder",
            fields=POINT_CONTEXT_FIELDS + ["pending", "phase"],
            tenant="duplicate",
        ).json()["blocks"][0]
        rows_block = self.rows("pr", CONTEXT_FIELDS, tenant="duplicate").json()[
            "blocks"
        ][0]
        by_pr = {row["pr"]: row for row in rows_block["rows"]}
        self.assertTrue(holder["rows"])
        for point_row in holder["rows"]:
            row = by_pr[point_row["pr"]]
            for field in POINT_CONTEXT_FIELDS:
                self.assertEqual(point_row[field], row[field],
                                 f"{point_row['pr']}.{field}")

    def test_a_past_point_does_not_quote_todays_stale_reasons(self):
        row = self.point(
            entity="holder", at="2026-01-05T12:00:00Z",
            fields=["pr", "stale_reasons", "has_reviewer"],
            tenant="duplicate",
        ).json()["blocks"][0]["rows"][0]
        self.assertIsNone(row["stale_reasons"])

    def test_context_rows_fit_the_wire_budget(self):
        reply = self.rows("pr", CONTEXT_FIELDS, tenant="join", limit=25)
        self.assertEqual(reply.status, 200, reply.text)
        self.assertLessEqual(len(reply.body), 8192)
        for row in reply.json()["blocks"][0]["rows"]:
            self.assertEqual(set(row), set(CONTEXT_FIELDS))


# --------------------------------------------------------------------------- #
# A2 — entity: ticket
# --------------------------------------------------------------------------- #
TICKET_FIELDS = [
    "key", "state", "issue_type", "points", "epic", "epic_state", "sprint",
    "created", "age_hours", "prs", "open_prs", "merged_open",
    "done_with_open_pr", "has_pr", "has_target", "has_links",
]


class TicketEntityTests(EnrichCase):
    def test_a_ticket_row_lists_its_prs_and_counts_the_open_ones(self):
        block = self.rows(
            "ticket", TICKET_FIELDS,
            where={"key": {"in": ["DEMO-1", "DEMO-2", "DEMO-3", "DEMO-4"]}},
        ).json()["blocks"][0]
        rows = {row["key"]: row for row in block["rows"]}
        self.assertEqual(set(rows), {"DEMO-1", "DEMO-2", "DEMO-3", "DEMO-4"})
        duplicate = rows["DEMO-1"]
        self.assertEqual(duplicate["open_prs"], 2)
        self.assertEqual(
            duplicate["prs"], ["DEMO/widget#21", "DEMO/widget#91"],
        )
        self.assertEqual(duplicate["state"], "open")
        self.assertTrue(duplicate["has_pr"])
        self.assertEqual(rows["DEMO-2"]["open_prs"], 1)
        self.assertTrue(rows["DEMO-2"]["merged_open"])
        self.assertTrue(rows["DEMO-2"]["done_with_open_pr"])
        self.assertEqual(rows["DEMO-2"]["state"], "done")
        self.assertEqual(rows["DEMO-3"]["open_prs"], 0)
        self.assertEqual(rows["DEMO-3"]["prs"], ["DEMO/widget#40"])
        self.assertFalse(rows["DEMO-3"]["merged_open"])
        self.assertFalse(rows["DEMO-3"]["done_with_open_pr"])
        self.assertFalse(rows["DEMO-4"]["has_pr"])
        self.assertEqual(rows["DEMO-4"]["prs"], [])

    def test_a_duplicate_ticket_is_one_range_filter(self):
        block = self.rows(
            "ticket", ["key", "open_prs", "prs"],
            where={"open_prs": {"range": {"gte": 2}}},
        ).json()["blocks"][0]
        self.assertEqual(block["rows_total"], 1)
        self.assertEqual(block["rows"][0]["key"], "DEMO-1")
        self.assertEqual(block["rows"][0]["open_prs"], 2)

    def test_a_done_ticket_with_an_open_pr_is_filterable(self):
        block = self.rows(
            "ticket", ["key", "state", "open_prs", "merged_open"],
            where={"merged_open": {"eq": True}},
        ).json()["blocks"][0]
        self.assertEqual(
            [(row["key"], row["state"]) for row in block["rows"]],
            [("DEMO-2", "done")],
        )

    def test_done_with_any_open_pr_is_a_separate_flag(self):
        block = self.rows(
            "ticket", ["key", "state", "open_prs", "merged_open", "done_with_open_pr"],
            where={"done_with_open_pr": {"eq": True}},
        ).json()["blocks"][0]
        self.assertEqual(
            [(row["key"], row["state"]) for row in block["rows"]],
            [("DEMO-2", "done")],
        )

    def test_a_vs_story_is_an_alias_over_one_source(self):
        ticket = self.get("entity", "ticket").json()
        self.assertEqual(ticket["alias_of"], "story")
        self.assertIn("story", ticket["note"])
        self.assertEqual(ticket["key"], "key")
        story = self.get("entity", "story")
        self.assertEqual(story.status, 200)
        ticket_fields = {field["name"] for field in ticket["fields"]}
        story_fields = {field["name"] for field in story.json()["fields"]}
        # the ticket projection is the story allowlist plus its own PR count
        self.assertTrue(ticket_fields - {"open_prs", "done_with_open_pr"} <= story_fields)
        self.assertIn("open_prs", ticket_fields)
        self.assertNotIn("open_prs", story_fields)
        # and the rows agree row for row
        story_rows = self.rows(
            "story", ["key", "state", "created", "epic"],
            where={"key": {"in": ["DEMO-1", "DEMO-2"]}},
        ).json()["blocks"][0]["rows"]
        ticket_rows = self.rows(
            "ticket", ["key", "state", "created", "epic"],
            where={"key": {"in": ["DEMO-1", "DEMO-2"]}},
        ).json()["blocks"][0]["rows"]
        self.assertEqual(
            sorted(story_rows, key=lambda row: row["key"]),
            sorted(ticket_rows, key=lambda row: row["key"]),
        )

    def test_describe_ticket_fits_the_budget(self):
        reply = self.get("entity", "ticket")
        self.assertEqual(reply.status, 200)
        self.assertLessEqual(len(reply.body), 8192)


# --------------------------------------------------------------------------- #
# A4 — offset
# --------------------------------------------------------------------------- #
class OffsetTests(EnrichCase):
    def test_rows_page_without_overlap_or_omission(self):
        def page(offset):
            return self.rows(
                "pr", ["pr"], order_by=["pr"], limit=25, offset=offset,
                tenant="values",
            ).json()["blocks"][0]

        first = page(0)
        second = page(first["next_offset"])
        third = page(second["next_offset"])
        self.assertEqual(first["rows_total"], 60)
        self.assertEqual(first["offset"], 0)
        self.assertEqual(first["next_offset"], 25)
        self.assertTrue(first["truncated"])
        self.assertEqual(len(first["rows"]), 25)
        self.assertEqual(second["offset"], 25)
        self.assertEqual(second["next_offset"], 50)
        self.assertEqual(len(second["rows"]), 25)
        self.assertEqual(third["offset"], 50)
        self.assertEqual(len(third["rows"]), 10)
        self.assertFalse(third["truncated"])
        self.assertNotIn("next_offset", third)
        seen = [row["pr"] for block in (first, second, third)
                for row in block["rows"]]
        self.assertEqual(len(seen), 60)
        self.assertEqual(len(set(seen)), 60)
        self.assertEqual(seen, sorted(seen))

    def test_offset_past_the_end_is_an_empty_page_not_an_error(self):
        block = self.rows(
            "pr", ["pr"], limit=25, offset=10_000, tenant="values",
        ).json()["blocks"][0]
        self.assertEqual(block["rows_total"], 60)
        self.assertEqual(block["rows"], [])
        self.assertFalse(block["truncated"])
        self.assertEqual(block["offset"], 60)  # clamped to the population

    def test_point_wip_pages_too(self):
        def page(offset):
            return self.point(
                entity="wip", fields=["person", "wip"], limit=10,
                offset=offset, tenant="wip",
            ).json()["blocks"][0]

        first = page(0)
        second = page(first["next_offset"])
        third = page(second["next_offset"])
        self.assertEqual(first["rows_total"], 30)
        self.assertEqual(first["next_offset"], 10)
        people = [row["person"] for block in (first, second, third)
                  for row in block["rows"]]
        self.assertEqual(len(people), 30)
        self.assertEqual(len(set(people)), 30)
        self.assertFalse(third["truncated"])

    def test_offset_is_validated_and_only_on_paging_shapes(self):
        for bad in (-1, "1", 1.5, True, 2_000_000_000):
            reply = self.rows("pr", ["pr"], offset=bad)
            self.assertEqual(reply.status, 400, bad)
            self.assertEqual(reply.json()["path"], "offset", bad)
        aggregate = self.post({
            "shape": "aggregate",
            "metrics": [{"name": "cycle", "aggs": ["count"]}],
            "window": {"days": 28}, "offset": 1,
        })
        self.assertEqual(aggregate.status, 400)
        self.assertEqual(aggregate.json()["path"], "offset")
        compare = self.post({
            "shape": "compare",
            "metrics": [{"name": "cycle", "aggs": ["count"]}],
            "window": {"days": 28}, "offset": 1,
            "compare": {"mode": "previous"},
        })
        self.assertEqual(compare.status, 400)
        self.assertEqual(compare.json()["path"], "offset")


# --------------------------------------------------------------------------- #
# A5 — story segment and waiting
# --------------------------------------------------------------------------- #
class StorySegmentTests(EnrichCase):
    def segment_rows(self):
        return {
            row["key"]: row for row in self.rows(
                "story", ["key", "segment", "segment_label", "waiting_since",
                          "waiting_hours", "segment_note"],
                tenant="segment",
            ).json()["blocks"][0]["rows"]
        }

    def test_a_completed_story_names_its_last_segment(self):
        row = self.segment_rows()["DEMO-500"]
        self.assertEqual(row["segment"], "merge_done")
        self.assertEqual(row["segment_label"], "merge → done")
        self.assertEqual(row["waiting_since"], iso(T0 + timedelta(hours=8)))
        self.assertEqual(row["waiting_hours"], 1.0)
        self.assertIsNone(row["segment_note"])

    def test_a_censored_segment_waits_to_the_snapshot_with_a_note(self):
        row = self.segment_rows()["DEMO-501"]
        self.assertEqual(row["segment"], "in_progress_pr_open")
        self.assertEqual(row["segment_label"], "in progress → PR open")
        self.assertEqual(row["waiting_since"], iso(T0 + timedelta(hours=1)))
        expected = round(
            (AS_OF - (T0 + timedelta(hours=1))).total_seconds() / 3600.0, 2,
        )
        self.assertEqual(row["waiting_hours"], expected)
        self.assertIn("censored", row["segment_note"])

    def test_an_unmeasurable_story_says_why_instead_of_guessing(self):
        row = self.segment_rows()["DEMO-502"]
        self.assertIsNone(row["segment"])
        self.assertIsNone(row["segment_label"])
        self.assertIsNone(row["waiting_since"])
        self.assertIsNone(row["waiting_hours"])
        self.assertIn("no cycle boundary", row["segment_note"])

    def test_segment_is_a_story_field_only(self):
        reply = self.rows("ticket", ["key", "segment"], tenant="segment")
        self.assertEqual(reply.status, 400)
        self.assertEqual(reply.json()["code"], "unknown_field")
        # the story row still refuses to invent an owner
        story = self.rows("story", ["key", "assignee"], tenant="segment")
        self.assertEqual(story.status, 200)
        self.assertIn("assignee", story.json()["blocks"][0]["columns"])


# --------------------------------------------------------------------------- #
# A6 — the catalog names every entity
# --------------------------------------------------------------------------- #
class CatalogEntityTests(EnrichCase):
    def test_index_names_the_point_entities_and_ticket(self):
        reply = self.get("index")
        self.assertEqual(reply.status, 200)
        body = reply.json()
        self.assertEqual(
            body["entities"],
            ["pr", "story", "ticket", "thread", "worklog", "sprint", "epic",
             "handover", "holder", "wip"],
        )
        self.assertEqual(body["limits"]["limit"], 25)
        self.assertEqual(body["limits"]["offset"], 0)
        self.assertLessEqual(len(reply.body), 8192)

    def test_holder_and_wip_describe(self):
        for entity, key in (("holder", "pr"), ("wip", "person")):
            body = self.get("entity", entity).json()
            self.assertTrue(body["point"], entity)
            self.assertEqual(body["key"], key)
            self.assertEqual(body["field_count"], len(body["fields"]))
        holder = self.get("entity", "holder").json()
        names = {field["name"] for field in holder["fields"]}
        for name in ("author", "ticket_states", "primary_ticket_state",
                     "stale_reasons", "has_reviewer", "reviewers_pending",
                     "reviewers_approved", "approved"):
            self.assertIn(name, names)
        unknown = self.get("entity", "nope")
        self.assertEqual(unknown.status, 400)
        self.assertIn("ticket", unknown.json()["valid"])
        self.assertIn("holder", unknown.json()["valid"])
        self.assertIn("wip", unknown.json()["valid"])


if __name__ == "__main__":
    unittest.main()
