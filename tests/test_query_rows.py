"""prd/96 phase 2 — S5 entity rows and the ``describe entity`` allowlists.

One entity per call, fields from the typed allowlist, ``where`` only on those
fields, ``limit``/``rows_total`` top-N (no pagination), no comment text, no
event ``attributes`` and no title. The story timeline is the one event-shaped
mode: ``ts``/``activity``/``actor``/``state`` only.

Run against the real ASGI app with the hand-written ``join_fixture`` (§13 S5:
"PRs waiting > 40 h with owner and ticket").
"""

from __future__ import annotations

import unittest

from tests.query_support import AS_OF, join_fixture, targeted_fixture
from tests.test_query_api import ApiCase


class RowsCase(ApiCase):
    def build(self):
        return {"demo": join_fixture(), "targeted": targeted_fixture()}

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
        self.assertEqual(everything["rows_total"], 4)
        self.assertEqual(everything["rows_returned"], 4)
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
        self.assertEqual(block["rows_total"], 4)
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

    def test_epic_rows_include_a_key_with_no_object(self):
        block = self.rows("epic", ["epic", "state", "stories"]).json()["blocks"][0]
        states = {row["epic"]: row["state"] for row in block["rows"]}
        self.assertEqual(states["DEMO-100"], "open")
        self.assertEqual(states["DEMO-999"], "missing")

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


if __name__ == "__main__":
    unittest.main()
