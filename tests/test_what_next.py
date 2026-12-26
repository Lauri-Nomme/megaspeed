"""prd/98 Part B — the ``what_next`` morning brief.

The brief is a digest: the PR/ticket facts are the query layer's own rows, the
score is the fixed product rule from §B4, and the payload is deterministic and
≤ 8 KB (prd/98 §B3's explicit exception). These tests pin:

* the blocker kinds, their exact scores and the documented tie-break;
* ``blockers`` as a real parameter (default 3, 1/3/10, ``blocker_total``) and
  the post-QA amendments: every active person at every count, one diagnosis per
  PR/ticket, duplicate authors + waiting reviewers, a Done ticket in the
  per-person action, an owner for the ownerless kinds and the two totals;
* the per-person priority, alternates and idle list (§B5);
* honesty: every ``why`` number exists in its item, gaps for a missing owner,
  the snapshot age/freshness, no titles, empty and no-Jira stores;
* agreement: the brief's PR/ticket facts equal ``POST /api/query`` rows;
* the cold-start fix: a slow first bundle build no longer trips the query
  deadline for the digest (or for the query itself).
"""

from __future__ import annotations

import json
import re
import time
import unittest
from datetime import timedelta
from unittest import mock
from urllib.parse import urlencode

from server import app as app_module
from server import what_next as what_next_view
from tests.query_support import AS_OF, Fixture
from tests.test_query_api import ApiCase, call

TENANT = "demo"


def _pr(fx: Fixture, number: int, author: str, age_h: float, *,
        ticket: str, state: str = "open", reviewers=(), approved=(),
        repo: str = "DEMO/widget", extra_tickets=()) -> None:
    """One PR opened ``age_h`` before the snapshot, with its reviewers."""
    fx.pr(
        number, author, AS_OF - timedelta(hours=age_h), state=state,
        closed=(
            AS_OF - timedelta(hours=age_h - 2)
            if state != "open" else None
        ),
        tickets=(ticket, *extra_tickets), repo=repo,
    )
    for person in reviewers:
        fx.event(number, "reviewer_changed", author, 1,
                 people=(person,), change="added")
    for person in approved:
        fx.event(number, "pr_approved", person, 2)


def ranking_fixture() -> Fixture:
    """All six blocker kinds, with scores a reader can recompute by hand.

    * DEMO-1 — three open PRs (#21 48 h, approved; #91 24 h, two pending;
      #92 12 h, one pending): ``duplicate_ticket`` 100+10+5·2 = 120 and
      ``stacked_ticket`` 40;
    * DEMO-2 — Done, PR #30 open 80 h, one pending: 90+10+5 = 105;
    * DEMO-5 — PR #69 open 96 h, two pending, no approval: 80+20+4 = 104;
    * DEMO-3 — PR #88 open 40 h, no reviewer: 60+5 = 65;
    * DEMO-4 — PR #95 open 300 h, one pending and one approval: the oldest
      uncovered PR, 50+12.5 = 62.5.
    """
    fx = Fixture()
    fx.epic("DEMO-100")
    fx.story("DEMO-1", AS_OF - timedelta(hours=500), epic="DEMO-100")
    fx.story("DEMO-2", AS_OF - timedelta(hours=500),
             done=AS_OF - timedelta(hours=100), epic="DEMO-100")
    fx.story("DEMO-3", AS_OF - timedelta(hours=500), epic="DEMO-100")
    fx.story("DEMO-4", AS_OF - timedelta(hours=500), epic="DEMO-100")
    fx.story("DEMO-5", AS_OF - timedelta(hours=500), epic="DEMO-100")
    _pr(fx, 21, "AaAa", 48, ticket="DEMO-1", reviewers=("RrRr",),
        approved=("RrRr",))
    _pr(fx, 91, "BbBb", 24, ticket="DEMO-1",
        reviewers=("RrRr", "EeEe"))
    _pr(fx, 92, "CcCc", 12, ticket="DEMO-1", reviewers=("RrRr",))
    _pr(fx, 30, "DdDd", 80, ticket="DEMO-2", reviewers=("JjJj",))
    _pr(fx, 69, "EeEe", 96, ticket="DEMO-5",
        reviewers=("FfFf", "GgGg"))
    _pr(fx, 88, "HhHh", 40, ticket="DEMO-3")
    _pr(fx, 95, "IiIi", 300, ticket="DEMO-4", reviewers=("LlLl",),
        approved=("RrRr",))
    return fx


def people_fixture() -> Fixture:
    """Per-person priorities, alternates, idle and the missing-owner gap.

    * AaAa: pending on #11 (approved, 20 h) and #10 (10 h); authored #12
      (no reviewer), #13 (Done ticket), #14 (approved) — next is #11 and the
      alternates are #10 then #12;
    * BbBb: authored approved #15 → merge;
    * CcCc: authored #16 on a Done ticket → resolve;
    * DdDd: authored #17 with no reviewer → assign;
    * EeEe: pending on #18 whose ticket is Done → check with the author;
    * FfFf/GgGg: no debt (merged PR / story actor) → idle.
    """
    fx = Fixture()
    fx.epic("DEMO-100")
    for key, done in (
        ("DEMO-10", False), ("DEMO-11", False), ("DEMO-12", False),
        ("DEMO-13", True), ("DEMO-14", False), ("DEMO-15", False),
        ("DEMO-16", True), ("DEMO-17", False), ("DEMO-18", True),
        ("DEMO-19", False),
    ):
        fx.story(
            key, AS_OF - timedelta(hours=600),
            done=AS_OF - timedelta(hours=200) if done else None,
            epic="DEMO-100", actor="GgGg" if key == "DEMO-19" else "AaAa",
        )
    _pr(fx, 10, "PpAa", 10, ticket="DEMO-10", reviewers=("AaAa",))
    _pr(fx, 11, "PpBb", 20, ticket="DEMO-11", reviewers=("AaAa",),
        approved=("QqAa",))
    _pr(fx, 12, "AaAa", 5, ticket="DEMO-12")
    _pr(fx, 13, "AaAa", 30, ticket="DEMO-13")
    _pr(fx, 14, "AaAa", 40, ticket="DEMO-14", approved=("QqBb",))
    _pr(fx, 15, "BbBb", 30, ticket="DEMO-15", approved=("QqCc",))
    _pr(fx, 16, "CcCc", 60, ticket="DEMO-16")
    _pr(fx, 17, "DdDd", 7, ticket="DEMO-17")
    _pr(fx, 18, "PpCc", 70, ticket="DEMO-18", reviewers=("EeEe",))
    fx.pr(19, "FfFf", AS_OF - timedelta(hours=90), state="merged",
          closed=AS_OF - timedelta(hours=88), tickets=("DEMO-19",))
    return fx


def active_fixture() -> Fixture:
    """Nine active people in the live brief's three post-QA shapes.

    * DEMO-30 — two open PRs: #101 approved by ReA1 (author FuSu), #102 by
      MaRa pending ReA1/ReA2/FuSu and approved by QqZz. ``duplicate_ticket``;
      its ``people`` are the authors FuSu/MaRa, the reviewers wait;
    * DEMO-33 (open) + DEMO-31 (Done) — PR #103 by LaNo names both and is
      pending MaPo/YeAk. The primary ticket is DEMO-33, but the person's action
      must name the **Done** DEMO-31;
    * DEMO-32 — PR #104 by MaPa, no current reviewer, 8 h: owned by MaPa;
    * DEMO-34 — PR #105 by OlPe, no reviewer, 20 h: ``no_reviewer`` selects it,
      leaving #104 as the oldest uncovered PR, still owned by MaPa.
    """
    fx = Fixture()
    fx.epic("DEMO-100")
    for key, done in (
        ("DEMO-30", False), ("DEMO-31", True), ("DEMO-32", False),
        ("DEMO-33", False), ("DEMO-34", False),
    ):
        fx.story(
            key, AS_OF - timedelta(hours=900),
            done=AS_OF - timedelta(hours=400) if done else None,
            epic="DEMO-100",
        )
    _pr(fx, 101, "FuSu", 40, ticket="DEMO-30", approved=("ReA1",))
    _pr(fx, 102, "MaRa", 20, ticket="DEMO-30",
        reviewers=("ReA1", "ReA2", "FuSu"), approved=("QqZz",))
    _pr(fx, 103, "LaNo", 10, ticket="DEMO-33",
        extra_tickets=("DEMO-31",), reviewers=("MaPo", "YeAk"))
    _pr(fx, 104, "MaPa", 8, ticket="DEMO-32")
    _pr(fx, 105, "OlPe", 20, ticket="DEMO-34")
    return fx


def stacked_fixture() -> Fixture:
    """Two different duplicate tickets: one is the blocker, the other stacked.

    * DEMO-40 — two open PRs with four pending reviewers: the best duplicate;
    * DEMO-41 — three open PRs with no reviewer: ``duplicate_ticket`` already
      covers its PRs as a candidate, so it is returned as ``stacked_ticket``,
      never as the same PR set twice.
    """
    fx = Fixture()
    fx.epic("DEMO-100")
    for key in ("DEMO-40", "DEMO-41"):
        fx.story(key, AS_OF - timedelta(hours=900), epic="DEMO-100")
    _pr(fx, 200, "StAa", 30, ticket="DEMO-40",
        reviewers=("Rr01", "Rr02"))
    _pr(fx, 201, "StBb", 25, ticket="DEMO-40",
        reviewers=("Rr03", "Rr04"))
    _pr(fx, 210, "StCc", 50, ticket="DEMO-41")
    _pr(fx, 211, "StDd", 45, ticket="DEMO-41")
    _pr(fx, 212, "StEe", 40, ticket="DEMO-41")
    return fx


def empty_fixture() -> Fixture:
    """No PRs at all; one story gives the store a human to call idle."""
    fx = Fixture()
    fx.story("DEMO-90", AS_OF - timedelta(hours=200), actor="AaAa")
    return fx


def prs_only_fixture() -> Fixture:
    """A store with PRs but no Jira layer (prd/98 §B8's fallback)."""
    fx = Fixture()
    _pr(fx, 7, "AaAa", 5, ticket="DEMO-7")
    return fx


class WhatNextCase(ApiCase):
    def build(self):
        return {
            "demo": ranking_fixture(),
            "people": people_fixture(),
            "active": active_fixture(),
            "stacked": stacked_fixture(),
            "empty": empty_fixture(),
            "prs": prs_only_fixture(),
        }

    def setUp(self):
        super().setUp()
        app_module._analysis_cache = None

    def tearDown(self):
        app_module._analysis_cache = None
        super().tearDown()

    def brief(self, tenant=TENANT, **params):
        params = {"tenant": tenant, **params}
        return call("/api/digest/what-next", query=urlencode(params))

    def rows(self, entity, fields, *, tenant=TENANT, **extra):
        document = {"shape": "rows", "entity": entity, "fields": fields}
        document.update(extra)
        reply = self.post(document, tenant=tenant)
        self.assertEqual(reply.status, 200, reply.body)
        return reply.json()["blocks"][0]


def numbers(text: str) -> set[str]:
    return set(re.findall(r"\d+(?:\.\d+)?", text))


def allowed_numbers(item: dict) -> set[str]:
    """Every number a blocker item carries as a field or a list length."""
    allowed: set[str] = set()

    def add(value) -> None:
        if isinstance(value, bool) or value is None:
            return
        if isinstance(value, (int, float)):
            allowed.add(str(value))
            allowed.add(f"{value:g}")
        elif isinstance(value, str):
            allowed.update(numbers(value))

    for key, value in item.items():
        if key in ("tickets", "prs", "people", "waiting"):
            add(len(value))
        elif key != "actions":
            add(value)
    return allowed


class BlockerRankingTests(WhatNextCase):
    def test_defaults_are_echoed_and_the_three_kinds(self):
        body = self.brief().json()
        self.assertEqual(body["blockers_requested"], 3)
        self.assertEqual(body["blocker_total"], 5)
        self.assertEqual(len(body["blockers"]), 3)
        self.assertEqual(body["window"], {"days": 28, "label": "28 days"})
        self.assertEqual(
            [row["kind"] for row in body["blockers"]],
            ["duplicate_ticket", "stale_done_pr", "blocked_review"],
        )
        self.assertEqual([row["rank"] for row in body["blockers"]], [1, 2, 3])

    def test_one_three_and_ten_are_all_the_parameter(self):
        for count, expected in ((1, 1), (3, 3), (10, 5)):
            with self.subTest(blockers=count):
                body = self.brief(blockers=count).json()
                self.assertEqual(body["blockers_requested"], count)
                self.assertEqual(len(body["blockers"]), expected)
                self.assertEqual(
                    [row["rank"] for row in body["blockers"]],
                    list(range(1, expected + 1)),
                )
        self.assertEqual(
            [row["kind"] for row in self.brief(blockers=10).json()["blockers"]],
            ["duplicate_ticket", "stale_done_pr", "blocked_review",
             "no_reviewer", "oldest_open"],
        )

    def test_the_scores_are_the_documented_rule(self):
        body = self.brief(blockers=10).json()
        scores = {row["kind"]: row["score"] for row in body["blockers"]}
        self.assertEqual(scores["duplicate_ticket"], 120)   # 100+10·1+5·2
        self.assertEqual(scores["stale_done_pr"], 105)       # 90+80/8+5·1
        self.assertEqual(scores["blocked_review"], 104)      # 80+10·2+96/24
        self.assertEqual(scores["no_reviewer"], 65)          # 60+40/8
        self.assertEqual(scores["oldest_open"], 62.5)        # 50+300/24
        # stacked is suppressed: DEMO-1's three PRs are already the duplicate.
        self.assertNotIn("stacked_ticket", scores)
        self.assertEqual(
            [row["score"] for row in body["blockers"]],
            sorted((row["score"] for row in body["blockers"]), reverse=True),
        )

    def test_duplicate_is_first_and_the_done_pr_second(self):
        body = self.brief(blockers=3).json()
        first, second, third = body["blockers"]
        self.assertEqual(first["kind"], "duplicate_ticket")
        self.assertEqual(first["tickets"], ["DEMO-1"])
        self.assertEqual(
            first["prs"], ["DEMO/widget#21", "DEMO/widget#91",
                           "DEMO/widget#92"],
        )
        # The people are the PR authors (the deciders), not the reviewers.
        self.assertEqual(first["people"], ["AaAa", "BbBb", "CcCc"])
        self.assertEqual(
            [row["person"] for row in first["waiting"]],
            ["EeEe", "RrRr"],
        )
        self.assertTrue(all(
            row["action"] == "hold until the duplicate is resolved"
            for row in first["waiting"]
        ))
        self.assertTrue(all(
            row["action"] == "decide the canonical PR"
            for row in first["actions"]
        ))
        self.assertEqual(first["open_prs"], 3)
        self.assertEqual(second["kind"], "stale_done_pr")
        self.assertEqual(second["prs"], ["DEMO/widget#30"])
        self.assertEqual(second["tickets"], ["DEMO-2"])
        self.assertEqual(third["kind"], "blocked_review")
        self.assertEqual(third["prs"], ["DEMO/widget#69"])
        self.assertEqual(third["pending"], 2)

    def test_done_ticket_action_checks_with_the_author(self):
        body = self.brief(blockers=10).json()
        blocker = next(
            row for row in body["blockers"] if row["kind"] == "stale_done_pr"
        )
        self.assertEqual(
            blocker["actions"],
            [{"person": "JjJj",
              "action": "check with the author before reviewing"}],
        )
        person = next(row for row in body["people"] if row["person"] == "JjJj")
        self.assertEqual(person["next"]["kind"], "check_with_author")
        self.assertIn("check with the author", person["next"]["why"])
        self.assertEqual(person["next"]["ticket_state"], "done")
        self.assertEqual(person["wip"], 1)

    def test_no_reviewer_and_oldest_are_the_remaining_open_prs(self):
        body = self.brief(blockers=10).json()
        by_kind = {row["kind"]: row for row in body["blockers"]}
        self.assertEqual(by_kind["no_reviewer"]["prs"], ["DEMO/widget#88"])
        self.assertEqual(by_kind["no_reviewer"]["age_h"], 40)
        self.assertEqual(by_kind["no_reviewer"]["pending"], 0)
        # Ownerless kinds carry an owner and an action (QA M7).
        self.assertEqual(by_kind["no_reviewer"]["people"], ["HhHh"])
        self.assertEqual(
            by_kind["no_reviewer"]["actions"],
            [{"person": "HhHh", "action": "assign a reviewer"}],
        )
        self.assertEqual(by_kind["oldest_open"]["prs"], ["DEMO/widget#95"])
        self.assertEqual(by_kind["oldest_open"]["age_h"], 300)
        self.assertEqual(by_kind["oldest_open"]["people"], ["IiIi"])
        self.assertEqual(
            by_kind["oldest_open"]["actions"],
            [{"person": "IiIi", "action": "push or close this PR"}],
        )
        # DEMO-1's three PRs are the duplicate, not a second stacked item.
        self.assertNotIn("stacked_ticket", by_kind)

    def test_one_diagnosis_per_pr_and_the_two_totals(self):
        body = self.brief(blockers=10).json()
        seen: set[str] = set()
        for blocker in body["blockers"]:
            overlap = seen & set(blocker["prs"])
            self.assertFalse(
                overlap, (blocker["kind"], sorted(overlap)),
            )
            seen.update(blocker["prs"])
        self.assertEqual(body["blocker_total"], len(body["blockers"]))
        self.assertEqual(body["blocker_total"], 5)
        self.assertEqual(body["blocker_instances_total"], 5)

    def test_a_different_stacked_ticket_is_still_a_diagnosis(self):
        body = self.brief(tenant="stacked", blockers=10).json()
        by_kind = {row["kind"]: row for row in body["blockers"]}
        self.assertEqual(set(by_kind), {"duplicate_ticket", "stacked_ticket"})
        self.assertEqual(by_kind["duplicate_ticket"]["tickets"], ["DEMO-40"])
        self.assertEqual(by_kind["stacked_ticket"]["tickets"], ["DEMO-41"])
        self.assertFalse(
            set(by_kind["duplicate_ticket"]["prs"])
            & set(by_kind["stacked_ticket"]["prs"])
        )
        # Two duplicate candidates (DEMO-40 selected, DEMO-41 covered by
        # stacked) and one stacked instance: kinds 2, instances 3.
        self.assertEqual(body["blocker_total"], 2)
        self.assertEqual(body["blocker_instances_total"], 3)

    def test_every_active_person_is_present_at_one_three_and_ten(self):
        expected = {
            "FuSu", "MaRa", "LaNo", "MaPa", "OlPe",
            "ReA1", "ReA2", "MaPo", "YeAk",
        }
        for count in (1, 3, 10):
            with self.subTest(blockers=count):
                body = self.brief(tenant="active", blockers=count).json()
                names = {row["person"] for row in body["people"]}
                self.assertEqual(names, expected)
                self.assertIn("MaRa", names)
                self.assertIn("LaNo", names)
                self.assertTrue(all(
                    row["next"]["kind"] != "none" for row in body["people"]
                ))

    def test_duplicate_authors_decide_and_reviewers_wait(self):
        body = self.brief(tenant="active", blockers=3).json()
        duplicate = next(
            row for row in body["blockers"] if row["kind"] == "duplicate_ticket"
        )
        self.assertEqual(duplicate["tickets"], ["DEMO-30"])
        self.assertEqual(duplicate["people"], ["FuSu", "MaRa"])
        self.assertEqual(
            duplicate["actions"],
            [{"person": "FuSu", "action": "decide the canonical PR"},
             {"person": "MaRa", "action": "decide the canonical PR"}],
        )
        self.assertEqual(
            [row["person"] for row in duplicate["waiting"]], ["ReA1", "ReA2"],
        )
        self.assertFalse(
            set(duplicate["people"]) & {row["person"] for row in duplicate["waiting"]}
        )
        # MaRa is an author of the duplicate's second PR and must be a person
        # at the default count, not trimmed away.
        people = {row["person"]: row for row in body["people"]}
        self.assertEqual(people["MaRa"]["next"]["kind"], "merge")

    def test_stale_person_action_names_the_done_ticket(self):
        body = self.brief(tenant="active", blockers=10).json()
        blocker = next(
            row for row in body["blockers"] if row["kind"] == "stale_done_pr"
        )
        self.assertEqual(blocker["prs"], ["DEMO/widget#103"])
        self.assertEqual(blocker["tickets"], ["DEMO-31"])
        people = {row["person"]: row for row in body["people"]}
        for person in ("MaPo", "YeAk"):
            nxt = people[person]["next"]
            self.assertEqual(nxt["kind"], "check_with_author")
            self.assertEqual(nxt["tickets"], ["DEMO-31"])
            self.assertEqual(nxt["ticket_state"], "done")
            self.assertIn("Done", nxt["why"])
            self.assertNotIn("DEMO-33", nxt["tickets"])

    def test_every_why_number_is_in_its_item(self):
        body = self.brief(blockers=10).json()
        for blocker in body["blockers"]:
            with self.subTest(kind=blocker["kind"]):
                missing = numbers(blocker["why"]) - allowed_numbers(blocker)
                self.assertFalse(missing, (blocker["why"], missing))

    def test_payload_is_inside_the_shared_tool_budget(self):
        for tenant in ("demo", "people", "active", "stacked"):
            reply = self.brief(tenant=tenant, blockers=10, include_idle="true")
            self.assertEqual(reply.status, 200, reply.body)
            self.assertLessEqual(len(reply.body), 16 * 1024, tenant)
            # the soft line: growing past 8 KB should be a deliberate act, not
            # something the higher ceiling invites
            self.assertLessEqual(len(reply.body), 8 * 1024, tenant)
        # one budget for every tool surface: the brief, the digests and describe
        self.assertEqual(what_next_view.BUDGET_BYTES, 16 * 1024)
        self.assertEqual(app_module.digest_view.BUDGET_BYTES, 16 * 1024)

    def test_budget_failure_never_drops_an_active_person(self):
        payload = {
            "blockers": [{"why": "a blocker", "actions": []}],
            "people": [{
                "person": "AaAa", "alternates": [], "authored": [],
                "next": {"kind": "review", "why": "waiting on your review"},
            }],
            "idle": {"count": 0},
            "blocker_total": 1,
            "caveats": [],
        }
        with self.assertRaises(what_next_view.BudgetExceeded):
            what_next_view._fit(payload, budget=64)
        self.assertEqual(payload["people"][0]["person"], "AaAa")
        self.assertIn("next", payload["people"][0])

    def test_the_payload_is_deterministic(self):
        frozen = AS_OF + timedelta(hours=2)
        with mock.patch.object(what_next_view, "_now", return_value=frozen):
            first = self.brief(blockers=10, include_idle="true").body
            second = self.brief(blockers=10, include_idle="true").body
        self.assertEqual(first, second)


class PeopleTests(WhatNextCase):
    def test_primary_and_alternates_follow_the_priority(self):
        body = self.brief(tenant="people").json()
        people = {row["person"]: row for row in body["people"]}
        self.assertEqual(
            set(people),
            {"AaAa", "BbBb", "CcCc", "DdDd", "EeEe",
             "PpAa", "PpBb", "PpCc"},
        )
        aa = people["AaAa"]
        self.assertEqual(aa["wip"], 5)
        self.assertEqual(aa["next"]["kind"], "review")
        self.assertEqual(aa["next"]["pr"], "DEMO/widget#11")
        self.assertEqual(aa["next"]["approvals"], 1)
        self.assertEqual(
            aa["alternates"],
            [{"kind": "review", "pr": "DEMO/widget#10"},
             {"kind": "assign_reviewer", "pr": "DEMO/widget#12"}],
        )
        self.assertEqual(
            [row["pr"] for row in aa["authored"]],
            ["DEMO/widget#14", "DEMO/widget#13", "DEMO/widget#12"],
        )
        self.assertEqual(people["BbBb"]["next"]["kind"], "merge")
        self.assertEqual(people["CcCc"]["next"]["kind"], "resolve_stale")
        self.assertEqual(people["DdDd"]["next"]["kind"], "assign_reviewer")
        self.assertEqual(people["EeEe"]["next"]["kind"], "check_with_author")

    def test_idle_is_a_count_and_only_listed_when_asked(self):
        body = self.brief(tenant="people").json()
        self.assertNotIn("people", body["idle"])
        self.assertGreaterEqual(body["idle"]["count"], 2)
        self.assertIn("suggestion", body["idle"])
        listed = self.brief(tenant="people", include_idle="true").json()
        self.assertIn("people", listed["idle"])
        self.assertEqual(listed["idle"]["count"], len(listed["idle"]["people"]))
        self.assertTrue({"FfFf", "GgGg"} <= set(listed["idle"]["people"]))
        active = {row["person"] for row in listed["people"]}
        self.assertFalse(active & set(listed["idle"]["people"]))

    def test_include_idle_lists_people_at_every_blocker_count(self):
        for count in (1, 3, 10):
            with self.subTest(blockers=count):
                body = self.brief(
                    tenant="people", blockers=count, include_idle="true",
                ).json()
                self.assertTrue(body["idle"]["people"])
                self.assertEqual(
                    body["idle"]["count"], len(body["idle"]["people"]),
                )

    def test_include_idle_is_a_bounded_page_with_the_population(self):
        with mock.patch.object(what_next_view, "MAX_IDLE_PEOPLE", 2):
            body = self.brief(
                tenant="people", blockers=3, include_idle="true",
            ).json()
        self.assertEqual(body["idle"]["count"], 4)
        self.assertEqual(len(body["idle"]["people"]), 2)
        self.assertTrue(body["idle"]["truncated"])

    def test_missing_assignee_is_a_gap_not_a_null(self):
        body = self.brief(tenant="people").json()
        fields = {gap["field"] for gap in body["gaps"]}
        self.assertIn("assignee", fields)
        self.assertIn("target_end", fields)
        self.assertIn("links", fields)
        self.assertNotIn("titles", fields)


class EmptyAndFallbackTests(WhatNextCase):
    def test_empty_store_is_an_empty_brief_with_one_caveat(self):
        body = self.brief(tenant="empty").json()
        self.assertEqual(body["blockers"], [])
        self.assertEqual(body["blocker_total"], 0)
        self.assertEqual(body["people"], [])
        self.assertEqual(body["idle"]["count"], 1)
        self.assertIn("no open PRs at the snapshot", body["caveats"])
        listed = self.brief(tenant="empty", include_idle="true").json()
        self.assertEqual(listed["idle"]["people"], ["AaAa"])

    def test_store_without_jira_says_so_and_never_invents_a_state(self):
        body = self.brief(tenant="prs").json()
        gaps = {gap["field"] for gap in body["gaps"]}
        self.assertIn("stories", gaps)
        self.assertEqual(body["blockers"][0]["kind"], "no_reviewer")
        person = body["people"][0]
        self.assertEqual(person["next"]["kind"], "assign_reviewer")
        self.assertIsNone(person["next"]["ticket_state"])

    def test_parameters_are_validated(self):
        for params in ({"blockers": 0}, {"blockers": 11}, {"blockers": "x"},
                       {"days": 0}, {"days": 3651}, {"days": "x"},
                       {"include_idle": "maybe"}, {"nope": 1}):
            with self.subTest(params=params):
                reply = self.brief(**params)
                self.assertEqual(reply.status, 400, reply.body)
                self.assertFalse(reply.json()["ok"])
        self.assertEqual(
            self.brief(blockers=7, days=7).json()["window"],
            {"days": 7, "label": "7 days"},
        )

    def test_freshness_is_honest(self):
        with mock.patch.object(
            what_next_view, "_now",
            return_value=AS_OF + timedelta(hours=1),
        ):
            fresh = self.brief().json()
        self.assertTrue(fresh["fresh"])
        self.assertEqual(fresh["snapshot_age_h"], 1)
        self.assertFalse(
            any("snapshot is" in caveat for caveat in fresh["caveats"])
        )
        with mock.patch.object(
            what_next_view, "_now",
            return_value=AS_OF + timedelta(days=10),
        ):
            stale = self.brief().json()
        self.assertFalse(stale["fresh"])
        self.assertEqual(stale["snapshot_age_h"], 240)
        self.assertIn("store snapshot is 240 h old", stale["caveats"])

    def test_tenant_header_and_unknown_tenant(self):
        reply = self.brief()
        self.assertEqual(reply.headers.get("x-tenant"), TENANT)
        missing = self.brief(tenant="missing")
        self.assertEqual(missing.status, 404)


class AgreementTests(WhatNextCase):
    PR_FIELDS = [
        "pr", "author", "tickets", "ticket_states", "primary_ticket_state",
        "stale", "stale_reasons", "has_reviewer", "reviewers_pending",
        "reviewers_approved", "approved", "waiting_on", "age_hours",
    ]

    def test_pr_and_ticket_facts_agree_with_the_query_rows(self):
        rows = {
            row["pr"]: row
            for row in self.rows(
                "pr", self.PR_FIELDS, window={"days": 3650},
                order_by=["pr"], limit=25,
            )["rows"]
        }
        brief = self.brief(blockers=10).json()
        by_kind = {row["kind"]: row for row in brief["blockers"]}

        duplicate = by_kind["duplicate_ticket"]
        group = [rows[key] for key in duplicate["prs"]]
        pending = set()
        for row in group:
            pending.update(set(row["waiting_on"]) - {row["author"]})
        authors = {row["author"] for row in group}
        self.assertEqual(sorted(authors), duplicate["people"])
        self.assertEqual(
            sorted(pending - authors),
            [row["person"] for row in duplicate["waiting"]],
        )
        ticket = self.rows(
            "ticket", ["key", "open_prs", "prs"],
            where={"key": {"eq": "DEMO-1"}},
        )["rows"][0]
        self.assertEqual(ticket["open_prs"], len(duplicate["prs"]))
        self.assertEqual(
            sorted(ticket["prs"]), duplicate["prs"],
        )
        self.assertEqual(
            duplicate["score"],
            100 + 10 * (ticket["open_prs"] - 2)
            + 5 * len(duplicate["waiting"]),
        )

        done = by_kind["stale_done_pr"]
        row = rows[done["prs"][0]]
        self.assertEqual(row["ticket_states"]["DEMO-2"], "done")
        self.assertEqual(
            done["score"],
            90 + row["age_hours"] / 8 + 5 * row["reviewers_pending"],
        )

        blocked = by_kind["blocked_review"]
        row = rows[blocked["prs"][0]]
        self.assertGreaterEqual(row["reviewers_pending"], 2)
        self.assertEqual(row["reviewers_approved"], 0)
        self.assertEqual(
            blocked["score"],
            80 + 10 * row["reviewers_pending"] + row["age_hours"] / 24,
        )

        unreviewed = by_kind["no_reviewer"]
        row = rows[unreviewed["prs"][0]]
        self.assertFalse(row["has_reviewer"])
        self.assertEqual(
            unreviewed["score"], 60 + row["age_hours"] / 8,
        )

        oldest = by_kind["oldest_open"]
        row = rows[oldest["prs"][0]]
        self.assertEqual(oldest["score"], 50 + row["age_hours"] / 24)
        self.assertEqual(oldest["age_h"], row["age_hours"])

        self.assertNotIn("stacked_ticket", by_kind)


class ColdStartTests(WhatNextCase):
    """prd/98: a 72 MB store needs ~4 s for its first bundle; the 2 s deadline
    must price the query, not that one-time build."""

    def test_cold_build_does_not_exceed_the_digest_budget(self):
        """The digest's budget prices the request, not the store's first build."""
        from server import rust_compute
        original = rust_compute.store_inputs

        def slow(*args, **kwargs):
            time.sleep(0.05)
            return original(*args, **kwargs)

        with rust_compute._inputs_lock:
            rust_compute._store_inputs.clear()
        with mock.patch.object(rust_compute, "store_inputs", side_effect=slow):
            reply = self.brief(blockers=1)
        self.assertEqual(reply.status, 200, reply.body)
        self.assertTrue(reply.json()["ok"])
        self.assertNotEqual(
            reply.json().get("code"), "deadline_exceeded",
        )

    def test_cold_build_does_not_exceed_the_query_budget(self):
        """The query's deadline prices the document, not the first build."""
        from server import rust_compute
        original = rust_compute.store_inputs

        def slow(*args, **kwargs):
            time.sleep(0.2)
            return original(*args, **kwargs)

        with rust_compute._inputs_lock:
            rust_compute._store_inputs.clear()
        app_module._query_result_cache.clear()
        with mock.patch.object(rust_compute, "store_inputs", side_effect=slow), \
                mock.patch.object(app_module, "QUERY_BUDGET_SECONDS", 0.05):
            reply = self.post(
                {"shape": "aggregate",
                 "metrics": [{"name": "throughput", "aggs": ["count"]}],
                 "window": {"days": 28}},
            )
        self.assertEqual(reply.status, 200, reply.body)
        self.assertNotEqual(reply.json().get("code"), "deadline_exceeded")


class VocabularyTests(unittest.TestCase):
    """The brief's words and its one-word policy switches (prd/98/102).

    These are the strings a model quotes and the classification a reader acts
    on: a duplicate told to "review this PR" sends a reviewer to decide another
    team's duplicate, and a `structural` action labelled `personal` makes the
    brief's own advice unactionable.
    """

    def test_action_kind_says_whose_move_it_is(self):
        self.assertEqual(what_next_view._action_kind("duplicate_ticket"), "structural")
        self.assertEqual(what_next_view._action_kind("stacked_ticket"), "structural")
        for personal in ("blocked_review", "no_reviewer", "oldest_open", "stale_done_pr"):
            self.assertEqual(what_next_view._action_kind(personal), "personal", personal)

    def test_every_kind_has_its_own_verb(self):
        verbs = {
            "duplicate_ticket": "decide the canonical PR",
            "stacked_ticket": "decide the canonical PR",
            "stale_done_pr": "check with the author before reviewing",
            "blocked_review": "review this PR",
            "no_reviewer": "assign a reviewer",
            "oldest_open": "push or close this PR",
        }
        for kind, verb in verbs.items():
            self.assertEqual(
                what_next_view._actions(kind, ["AaAa"]),
                [{"person": "AaAa", "action": verb}],
                kind,
            )

    def test_the_unfocused_reviewer_threshold_is_three(self):
        # prd/102 §5: three pending reviewers is where the *set* is the problem.
        self.assertEqual(what_next_view.UNFOCUSED_REVIEWERS, 3)
        self.assertEqual(what_next_view.STRUCTURAL_ACTION, "narrow the reviewer set")

    def test_a_waiting_reviewer_is_told_to_hold_not_to_review(self):
        self.assertEqual(
            what_next_view._waiting(["BbBb"]),
            [{"person": "BbBb", "action": "hold until the duplicate is resolved"}],
        )
        self.assertNotIn("review", what_next_view.WAITING_ACTION)

    def test_the_window_label_agrees_with_its_number(self):
        self.assertEqual(what_next_view._label(1), "1 day")
        self.assertEqual(what_next_view._label(28), "28 days")
        self.assertEqual(what_next_view._window(1), {"days": 1, "label": "1 day"})
        self.assertEqual(what_next_view._window(28), {"days": 28, "label": "28 days"})

    def test_a_better_instance_wins_on_score_then_age_then_key(self):
        def item(score, age, key):
            return {"score": score, "age_h": age, "_key": key}

        better = what_next_view._better
        self.assertTrue(better(item(90, 1, "b"), item(80, 99, "a")), "score first")
        self.assertTrue(better(item(90, 5, "b"), item(90, 1, "a")), "then age")
        self.assertTrue(better(item(90, 5, "a"), item(90, 5, "b")), "then the key")
        self.assertFalse(better(item(90, 5, "b"), item(90, 5, "a")))
        self.assertTrue(better(item(0, 0, "z"), None), "nothing beats an empty list")

    def test_per_person_counts_only_the_people_the_request_named(self):
        rows = [
            {"people": ["AaAa", "BbBb"], "waiting": [{"person": "CcCc"}], "actions": []},
            {"people": ["AaAa"], "actions": []},
        ]
        self.assertEqual(
            what_next_view._per_person(rows),
            [{"person": "AaAa", "blockers": 2},
             {"person": "BbBb", "blockers": 1},
             {"person": "CcCc", "blockers": 1}],
        )
        self.assertEqual(
            what_next_view._per_person(rows, only={"AaAa"}),
            [{"person": "AaAa", "blockers": 2}],
            "a person scope tallies the named people, not everyone they name",
        )


class EndpointParamTests(WhatNextCase):
    """The URL the model calls: the args a survivor could drop on the floor."""

    def test_include_idle_false_is_false(self):
        off = self.brief(include_idle="false").json()
        self.assertNotIn("people", off["idle"], "false means no page")
        on = self.brief(include_idle="true").json()
        self.assertIsInstance(on["idle"].get("people"), list)

    def test_a_comma_separated_people_filter_names_both(self):
        body = self.brief(people="AaAa,BbBb").json()
        self.assertEqual(body["scope"]["kind"], "person")
        self.assertEqual(body["scope"]["people"], ["AaAa", "BbBb"],
                         "a comma splits into two names, not one")
        # the returned blockers keep the *team's* people on purpose (a selected
        # row must not be re-labelled); the narrowed tally is per_person.
        tally = {entry["person"] for entry in body["per_person"]}
        self.assertTrue(tally, "the selection names at least one person")
        self.assertTrue(tally <= {"AaAa", "BbBb"}, tally)
        self.assertEqual(body["instances_matched"], len(body["blockers"]),
                         "a person scope returns every matched instance")

    def test_the_people_filter_changes_the_answer(self):
        team = self.brief().json()
        scoped = self.brief(people="AaAa").json()
        self.assertEqual(team["scope"]["kind"], "team")
        self.assertEqual(scoped["scope"]["kind"], "person")
        self.assertEqual(scoped["people"], team["people"],
                         "the roster is unfiltered either way")


class FreshnessTests(WhatNextCase):
    def test_fresh_flips_at_forty_eight_hours_and_carries_the_caveat(self):
        snapshot = AS_OF
        with mock.patch.object(what_next_view, "_now",
                               return_value=snapshot + timedelta(hours=47)):
            fresh = self.brief().json()
        self.assertTrue(fresh["fresh"], "47 h is still fresh")
        self.assertEqual(fresh["snapshot_age_h"], 47)
        self.assertFalse(any("h old" in caveat for caveat in fresh["caveats"]))

        with mock.patch.object(what_next_view, "_now",
                               return_value=snapshot + timedelta(hours=49)):
            stale = self.brief().json()
        self.assertFalse(stale["fresh"], "49 h is not fresh (48 h is the rule)")
        self.assertEqual(stale["snapshot_age_h"], 49)
        self.assertTrue(any("49 h old" in caveat for caveat in stale["caveats"]),
                        stale["caveats"])


class FitOrderTests(unittest.TestCase):
    """`_fit`'s trim order (prd/98 §B3), which no other test reaches.

    The docstring claims one order — idle list -> alternates -> authored details
    -> why prose — and one invariant: the person list is never shortened. A
    sweep over budgets asserts the *order as a prefix property* on every payload
    size, which is stronger than one hand-tuned budget and cannot be satisfied
    by trimming the wrong list.
    """

    ORDER = ("idle", "alternates", "authored", "why")

    def payload(self) -> dict:
        return {
            "ok": True,
            "blockers": [
                {"kind": "no_reviewer", "prs": ["PR:demo/widget#1"], "why": "w" * 80},
                {"kind": "oldest_open", "prs": ["PR:demo/widget#2"], "why": "v" * 80},
            ],
            "people": [
                {
                    "person": "AaAa", "wip": 2, "person_kind": "human",
                    "alternates": [{"kind": "review", "pr": "PR:demo/widget#3"},
                                   {"kind": "merge", "pr": "PR:demo/widget#4"}],
                    "authored": [{"pr": "PR:demo/widget#1"}, {"pr": "PR:demo/widget#5"}],
                    "next": {"kind": "review", "why": "waiting on your review"},
                },
                {
                    "person": "BbBb", "wip": 2, "person_kind": "human",
                    "alternates": [{"kind": "review", "pr": "PR:demo/widget#6"},
                                   {"kind": "merge", "pr": "PR:demo/widget#7"}],
                    "authored": [{"pr": "PR:demo/widget#2"}, {"pr": "PR:demo/widget#8"}],
                    "next": {"kind": "assign_reviewer", "why": "no reviewer has been asked"},
                },
            ],
            "idle": {"count": 40, "suggestion": "pair",
                     "people": [f"Pp{index:02d}" for index in range(40)]},
            "blocker_total": 2,
            "caveats": [],
        }

    def size(self, payload: dict) -> int:
        return what_next_view.digest_view.size(payload)

    def spent(self, payload: dict) -> list[str]:
        """Which sections have given something up, in the documented order."""
        out: list[str] = []
        if payload["idle"].get("truncated") or "people" not in payload["idle"]:
            out.append("idle")
        if any(len(row["alternates"]) < 2 for row in payload["people"]):
            out.append("alternates")
        if any(len(row["authored"]) < 2 for row in payload["people"]):
            out.append("authored")
        if (any("why" not in row["next"] for row in payload["people"])
                or any("why" not in item for item in payload["blockers"])):
            out.append("why")
        return out

    def fully_trimmed(self) -> dict:
        """The payload once every optional section has gone — the fit's floor."""
        payload = self.payload()
        payload["idle"].pop("people")
        payload["idle"]["truncated"] = True
        for row in payload["people"]:
            row["alternates"] = []
            row["authored"] = []
            row["next"].pop("why")
        for item in payload["blockers"]:
            item.pop("why")
        payload["truncated"] = True
        payload["caveats"].append(
            what_next_view._truncation_caveat(
                ["idle list", "alternates", "authored details", "why prose"]
            )
        )
        return payload

    def test_the_sections_are_spent_in_the_documented_order(self):
        full = self.payload()
        top = self.size(full)
        floor = self.size(self.fully_trimmed())
        self.assertLess(floor + 64, top, "the case has optional bytes to spend")
        # A sweep from "it all fits" to "everything optional is gone": at every
        # budget the spent set must be a prefix of the order, never a gap.
        for budget in range(top + 64, floor, -37):
            payload = self.payload()
            what_next_view._fit(payload, budget=budget)
            spent = self.spent(payload)
            self.assertEqual(
                spent, list(self.ORDER[:len(spent)]),
                f"budget {budget} spent {spent} out of order",
            )
            self.assertEqual(
                payload.get("truncated") is True, bool(spent),
                f"budget {budget}: the flag matches what was spent",
            )
            if budget >= top:
                self.assertEqual(spent, [], f"budget {budget} trims nothing")

    def test_everything_optional_can_go_and_no_person_does(self):
        payload = self.payload()
        what_next_view._fit(payload, budget=self.size(self.fully_trimmed()) + 8)
        self.assertNotIn("people", payload["idle"])
        self.assertEqual([row["alternates"] for row in payload["people"]], [[], []])
        self.assertEqual([row["authored"] for row in payload["people"]], [[], []])
        self.assertEqual([row["person"] for row in payload["people"]], ["AaAa", "BbBb"],
                         "every active person is mandatory")
        self.assertEqual([row["next"]["kind"] for row in payload["people"]],
                         ["review", "assign_reviewer"], "the action survives its reason")
        self.assertTrue(all("why" not in item for item in payload["blockers"]))
        self.assertEqual(payload["blocker_total"], 2, "blocker_total is not prose")
        self.assertTrue(payload["truncated"])
        self.assertEqual(
            payload["caveats"][-1],
            "trimmed for the 8 KB budget: idle list, alternates, authored details, why prose",
        )

    def test_alternates_are_trimmed_from_the_last_person_backwards(self):
        # The last person carries one fat alternate (500 bytes, above
        # TRIM_RESERVE) so spending it alone is enough. A fit that walks the
        # person list forwards spends the first person's context instead.
        payload = self.payload()
        payload["idle"].pop("people")
        payload["people"][1]["alternates"] = [
            {"kind": "review", "pr": "PR:demo/widget#6"},
            {"kind": "merge", "pr": "PR:" + "x" * 500},
        ]
        full = self.size(payload)
        what_next_view._fit(payload, budget=full - 460 + what_next_view.TRIM_RESERVE)
        self.assertEqual(len(payload["people"][1]["alternates"]), 1,
                         "the last person's fat alternate went")
        self.assertEqual(len(payload["people"][0]["alternates"]), 2,
                         "the first person keeps the most context")

    def lean(self) -> dict:
        """A payload whose only optional bytes are the ones a test is about."""
        payload = self.payload()
        payload["idle"].pop("people")
        for row in payload["people"]:
            row["alternates"] = []
        return payload

    def test_authored_details_are_trimmed_from_the_last_person_backwards(self):
        payload = self.lean()
        payload["people"][1]["authored"] = [
            {"pr": "PR:demo/widget#2"},
            {"pr": "PR:" + "y" * 500},
        ]
        full = self.size(payload)
        what_next_view._fit(payload, budget=full - 460 + what_next_view.TRIM_RESERVE)
        self.assertEqual(len(payload["people"][1]["authored"]), 1,
                         "the last person's fat authored row went")
        self.assertEqual(len(payload["people"][0]["authored"]), 2,
                         "the first person's authored detail is untouched")

    def test_why_prose_is_trimmed_from_the_last_person_backwards(self):
        payload = self.lean()
        for row in payload["people"]:
            row["authored"] = []
        for item in payload["blockers"]:
            item.pop("why")
        payload["people"][1]["next"]["why"] = "z" * 500
        full = self.size(payload)
        what_next_view._fit(payload, budget=full - 460 + what_next_view.TRIM_RESERVE)
        self.assertNotIn("why", payload["people"][1]["next"],
                         "the last person's reason went")
        self.assertEqual(payload["people"][0]["next"].get("why"),
                         "waiting on your review",
                         "the first person keeps their reason")
        self.assertEqual(payload["people"][0]["next"]["kind"], "review",
                         "the action is never prose")

    def test_a_brief_that_fits_is_returned_untouched(self):
        payload = self.payload()
        before = json.loads(json.dumps(payload))
        self.assertIs(what_next_view._fit(payload), payload)
        self.assertEqual(payload, before)
        self.assertNotIn("truncated", payload)


if __name__ == "__main__":
    unittest.main()
