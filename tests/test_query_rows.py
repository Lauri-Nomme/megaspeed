"""prd/96 phases 2–3 — S5 entity rows and the ``describe entity`` allowlists.

One entity per call, fields from the typed allowlist, ``where`` only on those
fields, ``limit``/``rows_total`` top-N (no pagination), no comment text, no
event ``attributes`` and no title. The story timeline is the one event-shaped
mode: ``ts``/``activity``/``actor``/``state`` only.

The PRD's own §7.5 example is run **verbatim** (``fields`` includes
``holders``): the design is the contract, so the entity carries the exact word.
"""

from __future__ import annotations

import unittest

from tests.query_support import (
    AS_OF, join_fixture, pr_table_fixture, s5_fixture, targeted_fixture,
    values_fixture,
)
from tests.test_query_api import ApiCase
from ingest.timeutil import iso


class RowsCase(ApiCase):
    def build(self):
        return {
            "demo": join_fixture(), "targeted": targeted_fixture(),
            "s5": s5_fixture(), "prtable": pr_table_fixture(),
            "values": values_fixture(),
        }

    def rows(self, entity, fields, *, tenant="demo", **extra):
        document = {"shape": "rows", "entity": entity, "fields": fields}
        document.update(extra)
        return self.post(document, tenant=tenant)


class PrRowsTests(RowsCase):
    def test_waiting_prs_with_owner_and_ticket(self):
        body = self.rows(
            "pr",
            ["pr", "tickets", "author", "waiting_hours", "waiting_on",
             "holder_label", "stale"],
            where={"waiting_hours": {"range": {"gte": 40}}},
            order_by=["waiting_hours"], limit=25,
        ).json()
        self.assertTrue(body["ok"])
        block = body["blocks"][0]
        self.assertEqual(block["entity"], "pr")
        self.assertEqual(block["columns"],
                         ["pr", "tickets", "author", "waiting_hours",
                          "waiting_on", "holder_label", "stale"])
        self.assertEqual(block["rows_total"], block["rows_returned"])
        self.assertGreaterEqual(block["rows_total"], 3)
        waits = [row["waiting_hours"] for row in block["rows"]]
        self.assertEqual(waits, sorted(waits, reverse=True))
        top = block["rows"][0]
        self.assertEqual(top["pr"], "DEMO/widget#90")
        self.assertEqual(top["tickets"], ["DEMO-90", "DEMO-91"])
        self.assertEqual(top["author"], "BbBb")
        for row in block["rows"]:
            self.assertEqual(set(row), set(block["columns"]))

    def test_where_runs_before_ordering_and_limit(self):
        everything = self.rows("pr", ["pr", "waiting_hours"]).json()["blocks"][0]
        self.assertEqual(everything["rows_total"], 11)  # open, merged, declined
        self.assertEqual(everything["rows_returned"], 11)
        filtered = self.rows(
            "pr", ["pr", "waiting_hours"],
            where={"repo": {"eq": "DEMO/widget"},
                   "waiting_hours": {"range": {"gte": 1080}}},
            order_by=["waiting_hours"], limit=2,
        ).json()["blocks"][0]
        self.assertEqual(filtered["rows_total"], 1)
        self.assertEqual(filtered["rows_returned"], 1)
        self.assertEqual(filtered["rows"][0]["pr"], "DEMO/widget#90")
        self.assertFalse(filtered["truncated"])

    def test_limit_and_rows_total_are_top_n(self):
        block = self.rows("pr", ["pr"], limit=2).json()["blocks"][0]
        self.assertEqual(block["rows_total"], 11)
        self.assertEqual(block["rows_returned"], 2)
        self.assertTrue(block["truncated"])

    def test_limit_is_capped_at_25(self):
        reply = self.rows("pr", ["pr"], limit=26)
        self.assertEqual(reply.status, 400)
        self.assertEqual(reply.json()["code"], "invalid_document")
        self.assertEqual(reply.json()["path"], "limit")

    def test_unknown_and_forbidden_fields(self):
        for field in ("title", "summary", "stale_reasons", "attributes",
                      "comment", "description"):
            reply = self.rows("pr", [field])
            self.assertEqual(reply.status, 400, field)
            self.assertEqual(reply.json()["code"], "unknown_field", field)
        self.assertEqual(
            self.rows("pr", ["pr"], where={"owner": {"eq": "AaAa"}}).json()["code"],
            "unknown_field",
        )
        self.assertEqual(
            self.rows("pr", ["pr"], order_by=["owner"]).json()["path"],
            "order_by[0]",
        )
        self.assertEqual(
            self.rows("pr", ["pr"], where={"pr": {"exists": True}}).json()["code"],
            "bad_filter",
        )

    def test_rows_document_is_closed(self):
        for extra in ({"metrics": [{"name": "cycle"}]}, {"bucket": "week"},
                      {"at": "snapshot"}, {"clip": True}):
            document = {"shape": "rows", "entity": "pr", "fields": ["pr"]}
            document.update(extra)
            reply = self.post(document)
            self.assertEqual(reply.status, 400, extra)
            self.assertEqual(reply.json()["code"], "invalid_document", extra)
        self.assertEqual(
            self.post({"shape": "rows", "entity": "pr"}).json()["code"],
            "invalid_document",
        )
        self.assertEqual(
            self.post({"shape": "rows", "entity": "nope", "fields": ["pr"]}).json()["path"],
            "entity",
        )


class PrdExampleTests(RowsCase):
    """The §7.5 example, character for character."""

    DOCUMENT = {
        "shape": "rows", "entity": "pr", "window": {"days": 28},
        "where": {"waiting_hours": {"range": {"gte": 40}}},
        "fields": ["pr", "tickets", "state", "waiting_hours", "holders",
                   "stale"],
        "order_by": ["waiting_hours"], "limit": 20,
    }

    def test_the_example_returns_the_documented_row(self):
        reply = self.post(self.DOCUMENT, tenant="s5")
        self.assertEqual(reply.status, 200, reply.text)
        body = reply.json()
        block = body["blocks"][0]
        self.assertEqual(block["columns"],
                         ["pr", "tickets", "state", "waiting_hours",
                          "holders", "stale"])
        self.assertEqual(block["rows_total"], 1)
        self.assertEqual(block["rows_returned"], 1)
        self.assertFalse(block["truncated"])
        # the PRD's own row: a single unassigned wait of exactly 40 h
        self.assertEqual(block["rows"], [{
            "pr": "DEMO/widget#7",
            "tickets": ["DEMO-7"],
            "state": "open",
            "waiting_hours": 40.0,
            "holders": [],
            "stale": False,
        }])
        self.assertEqual(body["shape"], "rows")
        self.assertEqual(body["window"]["days"], 28)
        self.assertEqual(block["entity"], "pr")

    def test_the_example_is_top_n_with_a_true_population(self):
        # drop the window: both open PRs are eligible; limit keeps the top one
        # but rows_total still names the whole population
        document = {**self.DOCUMENT, "limit": 1}
        document.pop("window")
        block = self.post(document, tenant="s5").json()["blocks"][0]
        self.assertEqual(block["rows_total"], 2)
        self.assertEqual(block["rows_returned"], 1)
        self.assertTrue(block["truncated"])
        self.assertEqual([row["pr"] for row in block["rows"]],
                         ["DEMO/widget#8"])  # the older wait is longer

    def test_the_window_anchor_is_creation_and_the_catalog_says_so(self):
        entity = self.get("entity", "pr").json()
        self.assertEqual(entity["window_anchor"], "created")
        self.assertIn(
            "created", [field["name"] for field in entity["fields"]]
        )

    def test_holders_names_the_same_persons_as_waiting_on(self):
        block = self.rows(
            "pr", ["pr", "ticket", "tickets", "holders", "waiting_on",
                   "holder_label", "holder_role"],
            where={"pr": {"eq": "DEMO/widget#8"}}, tenant="s5",
        ).json()["blocks"][0]
        row = block["rows"][0]
        self.assertEqual(row["holders"], ["RrRr"])
        self.assertEqual(row["waiting_on"], row["holders"])
        self.assertEqual(row["ticket"], "DEMO-8")
        self.assertEqual(row["tickets"], ["DEMO-8"])
        # an unassigned PR is an empty array, never null and never a queue name
        unassigned = self.rows(
            "pr", ["pr", "holders", "holder_label"],
            where={"pr": {"eq": "DEMO/widget#7"}}, tenant="s5",
        ).json()["blocks"][0]["rows"][0]
        self.assertEqual(unassigned["holders"], [])
        self.assertEqual(unassigned["holder_label"], "review queue")

    def test_describe_entity_documents_holders_and_ticket(self):
        entity = self.get("entity", "pr").json()
        fields = {field["name"]: field for field in entity["fields"]}
        self.assertEqual(fields["holders"]["type"], "string[]")
        self.assertIn("waiting_on", fields["holders"]["note"])
        self.assertEqual(fields["ticket"]["type"], "string")
        self.assertIn("canonical", fields["ticket"]["note"])
        # the alias stays for compatibility
        self.assertIn("waiting_on", fields)
        self.assertIn("holder_label", fields)
        self.assertIn("holder_role", fields)

    def test_the_timeline_row_mode(self):
        body = self.post({
            "shape": "rows", "entity": "story",
            "fields": ["ts", "activity", "actor", "state"],
            "order_by": ["ts"], "limit": 25,
        }, tenant="s5").json()
        block = body["blocks"][0]
        self.assertTrue(block["timeline"])
        self.assertEqual(block["columns"],
                         ["ts", "activity", "actor", "state"])
        self.assertEqual(block["rows_total"], block["rows_returned"])
        self.assertTrue(all(set(row) == {"ts", "activity", "actor", "state"}
                            for row in block["rows"]))
        stamps = [row["ts"] for row in block["rows"]]
        self.assertEqual(stamps, sorted(stamps))
        states = {row["activity"]: row["state"] for row in block["rows"]}
        self.assertEqual(states["status_changed"], "in_review")
        self.assertIsNone(states["created"])


class StoryRowsTests(RowsCase):
    def test_open_stories_without_a_pr(self):
        block = self.rows(
            "story",
            ["key", "epic", "epic_state", "sprint", "sprints", "has_pr",
             "unobserved", "abandoned", "age_hours"],
            where={"has_pr": {"eq": False}},
            order_by=["age_hours"],
        ).json()["blocks"][0]
        self.assertEqual(block["rows_total"], 2)
        rows = {row["key"]: row for row in block["rows"]}
        self.assertEqual(set(rows), {"DEMO-300", "DEMO-301"})
        self.assertTrue(rows["DEMO-300"]["unobserved"])
        self.assertFalse(rows["DEMO-300"]["abandoned"])
        self.assertTrue(rows["DEMO-301"]["abandoned"])
        for row in block["rows"]:
            self.assertFalse(row["has_pr"])
            self.assertEqual(row["epic"], "DEMO-100")
            self.assertEqual(row["epic_state"], "open")

    def test_window_defaults_to_all_time_and_prunes_when_given(self):
        all_time = self.rows("story", ["key"]).json()
        self.assertEqual(all_time["window"]["label"], "all time")
        self.assertEqual(all_time["blocks"][0]["rows_total"], 14)
        recent = self.rows("story", ["key"], window={"days": 6}).json()
        self.assertNotEqual(recent["window"]["label"], "all time")
        self.assertLess(recent["blocks"][0]["rows_total"], 14)

    def test_story_sprints_are_the_carried_membership(self):
        block = self.rows(
            "story", ["key", "sprint", "sprints"],
            where={"key": {"eq": "DEMO-93"}},
        ).json()["blocks"][0]
        row = block["rows"][0]
        self.assertEqual(row["sprint"], 1)
        self.assertEqual(row["sprints"], [1, 2])

    def test_timeline_exposes_only_the_four_event_fields(self):
        body = self.rows(
            "story", ["ts", "activity", "actor", "state"],
            order_by=["ts"], limit=10,
        ).json()
        block = body["blocks"][0]
        self.assertTrue(block["timeline"])
        self.assertEqual(set(block["rows"][0]), {"ts", "activity", "actor", "state"})
        stamps = [row["ts"] for row in block["rows"]]
        self.assertEqual(stamps, sorted(stamps))
        self.assertTrue(any(row["activity"] == "status_changed"
                            for row in block["rows"]))
        bad = self.rows("story", ["ts", "ticket"])
        self.assertEqual(bad.status, 400)
        self.assertEqual(bad.json()["code"], "unknown_field")


class EntityRowsTests(RowsCase):
    def test_every_entity_returns_its_allowlisted_rows(self):
        cases = {
            "thread": ["id", "pr", "state", "comment_kind", "age_hours"],
            "worklog": ["ts", "actor", "key", "seconds", "hours"],
            "sprint": ["sprint_id", "state", "start", "end", "stories"],
            "epic": ["epic", "state", "stories", "open_stories"],
            "handover": ["from", "to", "hours", "count"],
        }
        for entity, fields in cases.items():
            body = self.rows(entity, fields, limit=5).json()
            self.assertTrue(body["ok"], entity)
            block = body["blocks"][0]
            self.assertEqual(block["entity"], entity)
            self.assertGreater(block["rows_total"], 0, entity)
            self.assertTrue(block["rows"], entity)
            for row in block["rows"]:
                self.assertEqual(set(row), set(fields), entity)

    def test_thread_rows_carry_no_comment_text(self):
        block = self.rows(
            "thread", ["id", "comment_kind", "thread_outcome", "severity"],
        ).json()["blocks"][0]
        for row in block["rows"]:
            self.assertEqual(row["comment_kind"], "review")

    def test_worklog_is_priced_from_the_store_fact(self):
        block = self.rows(
            "worklog", ["key", "seconds", "hours", "log_delay_hours"],
        ).json()["blocks"][0]
        row = block["rows"][0]
        self.assertEqual(row["key"], "DEMO-1")
        self.assertEqual(row["seconds"], 7200)
        self.assertEqual(row["hours"], 2.0)
        self.assertEqual(row["log_delay_hours"], 0.5)

    def test_epic_rows_are_epic_objects_not_orphan_keys(self):
        """Only EPIC objects are epics; a bare story.epic_key is not one."""
        block = self.rows(
            "epic", ["epic", "state", "stories", "has_target"],
        ).json()["blocks"][0]
        states = {row["epic"]: row["state"] for row in block["rows"]}
        self.assertEqual(set(states), {"DEMO-100", "DEMO-200"})
        self.assertEqual(states["DEMO-100"], "open")
        self.assertEqual(states["DEMO-200"], "closed")
        self.assertNotIn("DEMO-999", states)  # an orphan story.epic_key
        self.assertNotIn("missing", states.values())
        self.assertEqual(block["rows_total"], 2)
        untargeted = self.rows(
            "epic", ["epic", "has_target"],
            where={"has_target": {"eq": False}},
        ).json()["blocks"][0]
        self.assertEqual(untargeted["rows_total"], 2)
        self.assertTrue(all(row["has_target"] is False
                            for row in untargeted["rows"]))

    def test_describe_entity_and_values_fit_the_budget(self):
        for entity in ("pr", "story", "thread", "worklog", "sprint", "epic",
                       "handover"):
            reply = self.get("entity", entity)
            self.assertEqual(reply.status, 200, entity)
            self.assertLessEqual(len(reply.body), 4096, entity)
            body = reply.json()
            self.assertEqual(body["entity"], entity)
            self.assertEqual(body["field_count"], len(body["fields"]))
            self.assertIn(body["key"], [field["name"] for field in body["fields"]])
        for name in ("person", "sprint"):
            reply = self.get("values", name)
            self.assertEqual(reply.status, 200, name)
            self.assertLessEqual(len(reply.body), 4096, name)
            self.assertIn("values", reply.json())
        sprints = self.get("values", "sprint").json()["values"]
        self.assertTrue(all("start" in row and "end" in row for row in sprints))


class PrTableTests(RowsCase):
    """M4 — the PR entity is the store's PR table, anchored on creation."""

    def test_merged_and_declined_prs_are_rows(self):
        block = self.rows(
            "pr", ["pr", "state", "created"], window={"days": 28},
            tenant="prtable",
        ).json()["blocks"][0]
        self.assertEqual(block["rows_total"], 4)  # 100, 101, 103, 105
        states = {row["pr"]: row["state"] for row in block["rows"]}
        self.assertEqual(states, {
            "DEMO/widget#100": "merged",
            "DEMO/widget#101": "declined",
            "DEMO/widget#103": "open",
            "DEMO/widget#105": "declined",
        })
        # the open row is first: waiting_hours is a live number, a closed row
        # has no current wait and sorts last
        self.assertEqual(block["rows"][0]["pr"], "DEMO/widget#103")

    def test_where_state_merged_in_28_days_is_not_zero(self):
        block = self.rows(
            "pr", ["pr", "state", "created", "phase", "holders",
                   "waiting_hours"],
            window={"days": 28}, where={"state": {"eq": "merged"}},
            tenant="prtable",
        ).json()["blocks"][0]
        self.assertEqual(block["rows_total"], 1)
        row = block["rows"][0]
        self.assertEqual(row["pr"], "DEMO/widget#100")
        self.assertEqual(row["state"], "merged")
        self.assertEqual(row["phase"], "closed")  # finished, not a gap
        self.assertEqual(row["holders"], [])
        self.assertIsNone(row["waiting_hours"])

    def test_declined_rows_and_the_creation_anchor(self):
        declined = self.rows(
            "pr", ["pr", "state"], window={"days": 28},
            where={"state": {"eq": "declined"}}, tenant="prtable",
        ).json()["blocks"][0]
        self.assertEqual(declined["rows_total"], 2)
        everything = self.rows(
            "pr", ["pr", "state"], tenant="prtable",
        ).json()["blocks"][0]
        self.assertEqual(everything["rows_total"], 6)
        merged = self.rows(
            "pr", ["pr", "state"], where={"state": {"eq": "merged"}},
            tenant="prtable",
        ).json()["blocks"][0]
        # 104 closed two days ago but was created 40 days ago: the window is
        # anchored on creation, so only #100 is inside the 28-day slice
        self.assertEqual(merged["rows_total"], 3)
        self.assertIn("DEMO/widget#104",
                      {row["pr"] for row in merged["rows"]})
        recent = self.rows(
            "pr", ["pr"], window={"days": 28},
            where={"state": {"eq": "merged"}}, tenant="prtable",
        ).json()["blocks"][0]
        self.assertNotIn("DEMO/widget#104",
                         {row["pr"] for row in recent["rows"]})


class RowsFiltersTests(RowsCase):
    """M3 — a supplied control is honoured or rejected, never ignored."""

    def test_filters_narrow_the_population_before_rows_total(self):
        everything = self.rows("pr", ["pr", "state"]).json()["blocks"][0]
        merged = self.rows(
            "pr", ["pr", "state"], filters={"state": {"eq": "merged"}},
        ).json()["blocks"][0]
        self.assertEqual(merged["rows_total"], 7)
        self.assertLess(merged["rows_total"], everything["rows_total"])
        self.assertEqual({row["state"] for row in merged["rows"]}, {"merged"})
        both = self.rows(
            "pr", ["pr", "state"],
            filters={"state": {"in": ["merged", "declined"]}},
        ).json()["blocks"][0]
        self.assertEqual(both["rows_total"], 7)  # join_fixture has no declined
        # a filter also narrows the open queue
        open_only = self.rows(
            "pr", ["pr", "state"], filters={"state": {"eq": "open"}},
        ).json()["blocks"][0]
        self.assertEqual(open_only["rows_total"], 4)

    def test_group_by_and_min_n_on_rows_are_rejected_by_name(self):
        group = self.rows("pr", ["pr"], group_by=["state"])
        self.assertEqual(group.status, 400)
        self.assertEqual(group.json()["code"], "invalid_document")
        self.assertEqual(group.json()["path"], "group_by")
        self.assertIn("shape rows", group.json()["error"])
        min_n = self.rows("pr", ["pr"], min_n=2)
        self.assertEqual(min_n.status, 400)
        self.assertEqual(min_n.json()["path"], "min_n")
        self.assertIn("shape rows", min_n.json()["error"])

    def test_filters_are_eq_in_only_and_name_a_row_field(self):
        bad_op = self.rows(
            "pr", ["pr"], filters={"state": {"range": {"gte": 1}}},
        )
        self.assertEqual(bad_op.status, 400)
        self.assertEqual(bad_op.json()["code"], "bad_filter")
        self.assertEqual(bad_op.json()["path"], "filters.state")
        unknown = self.rows(
            "pr", ["pr"], filters={"owner": {"eq": "AaAa"}},
        )
        self.assertEqual(unknown.status, 400)
        self.assertEqual(unknown.json()["code"], "unknown_field")
        self.assertEqual(unknown.json()["path"], "filters.owner")


class TimestampRangeTests(RowsCase):
    """M12 — a timestamp range takes ISO strings, never a silent numeric zero."""

    def test_a_numeric_timestamp_bound_is_bad_filter(self):
        reply = self.rows(
            "pr", ["pr"], where={"created": {"range": {"gte": 0}}},
        )
        self.assertEqual(reply.status, 400)
        body = reply.json()
        self.assertEqual(body["code"], "bad_filter")
        self.assertEqual(body["path"], "where.created.range")
        self.assertIn("ISO-8601", body["error"])

    def test_an_iso_timestamp_range_matches(self):
        block = self.rows(
            "pr", ["pr", "created"],
            where={"created": {"range": {"gte": "2026-02-01T00:00:00Z"}}},
            tenant="s5",
        ).json()["blocks"][0]
        self.assertEqual(block["rows_total"], 1)
        self.assertEqual(block["rows"][0]["pr"], "DEMO/widget#7")
        before = self.rows(
            "pr", ["pr", "created"],
            where={"created": {"range": {"lt": "2026-02-01T00:00:00Z"}}},
            tenant="s5",
        ).json()["blocks"][0]
        self.assertEqual(before["rows_total"], 1)
        self.assertEqual(before["rows"][0]["pr"], "DEMO/widget#8")


class ValuesTests(RowsCase):
    """M7 — values return everything that fits, newest/active first."""

    def test_all_people_travel_when_they_fit(self):
        reply = self.get("values", "person", tenant="values")
        self.assertEqual(reply.status, 200)
        body = reply.json()
        self.assertEqual(body["total"], 60)
        self.assertEqual(len(body["values"]), 60)
        self.assertFalse(body["has_more"])
        self.assertIn("Pp59", body["values"])  # the old 50-cap hid the tail
        self.assertLessEqual(len(reply.body), 4096)
        self.assertEqual(body["order"], "name ascending")

    def test_sprints_are_active_first_then_newest(self):
        body = self.get("values", "sprint", tenant="values").json()
        self.assertEqual(body["total"], 61)
        self.assertTrue(body["has_more"])
        self.assertIn("next_offset", body)
        self.assertEqual(body["values"][0]["id"], 400)  # active, though older
        self.assertEqual(body["values"][0]["state"], "active")
        # QA minor: the active sprint's stored end is null; values must return
        # the page's band end (the snapshot), not a null that reads unbounded
        self.assertEqual(body["values"][0]["end"], iso(AS_OF))
        starts = [row["start"] for row in body["values"][1:]]
        self.assertEqual(starts, sorted(starts, reverse=True))
        for row in body["values"]:
            self.assertIn("start", row)
            self.assertIn("end", row)
            self.assertIsNotNone(row["end"])
        page_two = self.get(
            "values", "sprint", tenant="values", offset=body["next_offset"],
        ).json()
        self.assertFalse(
            {row["id"] for row in page_two["values"]}
            & {row["id"] for row in body["values"]},
        )
        self.assertFalse(page_two["has_more"])
        self.assertEqual(
            len(body["values"]) + len(page_two["values"]), body["total"],
        )

    def test_values_offset_is_an_integer(self):
        bad = self.get("values", "sprint", tenant="values", offset="nope")
        self.assertEqual(bad.status, 400)
        wrong_section = self.get("index", tenant="values", offset=1)
        self.assertEqual(wrong_section.status, 400)
        self.assertEqual(wrong_section.json()["path"], "offset")


if __name__ == "__main__":
    unittest.main()
