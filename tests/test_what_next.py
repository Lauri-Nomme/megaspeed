"""prd/98 Part B — the ``what_next`` morning brief.

The brief is a digest: the PR/ticket facts are the query layer's own rows, the
score is the fixed product rule from §B4, and the payload is deterministic and
≤ 4 KB. These tests pin:

* the six blocker kinds, their exact scores and the documented tie-break;
* ``blockers`` as a real parameter (default 3, 1/3/10, ``blocker_total``);
* the per-person priority, alternates and idle list (§B5);
* honesty: every ``why`` number exists in its item, gaps for a missing owner,
  the snapshot age/freshness, no titles, empty and no-Jira stores;
* agreement: the brief's PR/ticket facts equal ``POST /api/query`` rows;
* the cold-start fix: a slow first bundle build no longer trips the query
  deadline for the digest (or for the query itself).
"""

from __future__ import annotations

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
        repo: str = "DEMO/widget") -> None:
    """One PR opened ``age_h`` before the snapshot, with its reviewers."""
    fx.pr(
        number, author, AS_OF - timedelta(hours=age_h), state=state,
        closed=(
            AS_OF - timedelta(hours=age_h - 2)
            if state != "open" else None
        ),
        tickets=(ticket,), repo=repo,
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
        if key in ("tickets", "prs", "people"):
            add(len(value))
        elif key != "actions":
            add(value)
    return allowed


class BlockerRankingTests(WhatNextCase):
    def test_defaults_are_echoed_and_the_three_kinds(self):
        body = self.brief().json()
        self.assertEqual(body["blockers_requested"], 3)
        self.assertEqual(body["blocker_total"], 6)
        self.assertEqual(len(body["blockers"]), 3)
        self.assertEqual(body["window"], {"days": 28, "label": "28 days"})
        self.assertEqual(
            [row["kind"] for row in body["blockers"]],
            ["duplicate_ticket", "stale_done_pr", "blocked_review"],
        )
        self.assertEqual([row["rank"] for row in body["blockers"]], [1, 2, 3])

    def test_one_three_and_ten_are_all_the_parameter(self):
        for count, expected in ((1, 1), (3, 3), (10, 6)):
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
             "no_reviewer", "oldest_open", "stacked_ticket"],
        )

    def test_the_scores_are_the_documented_rule(self):
        body = self.brief(blockers=10).json()
        scores = {row["kind"]: row["score"] for row in body["blockers"]}
        self.assertEqual(scores["duplicate_ticket"], 120)   # 100+10·1+5·2
        self.assertEqual(scores["stale_done_pr"], 105)       # 90+80/8+5·1
        self.assertEqual(scores["blocked_review"], 104)      # 80+10·2+96/24
        self.assertEqual(scores["no_reviewer"], 65)          # 60+40/8
        self.assertEqual(scores["oldest_open"], 62.5)        # 50+300/24
        self.assertEqual(scores["stacked_ticket"], 40)       # 40+5·0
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
        self.assertEqual(first["people"], ["EeEe", "RrRr"])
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
        self.assertEqual(by_kind["oldest_open"]["prs"], ["DEMO/widget#95"])
        self.assertEqual(by_kind["oldest_open"]["age_h"], 300)
        self.assertEqual(by_kind["stacked_ticket"]["prs"],
                         by_kind["duplicate_ticket"]["prs"])

    def test_every_why_number_is_in_its_item(self):
        body = self.brief(blockers=10).json()
        for blocker in body["blockers"]:
            with self.subTest(kind=blocker["kind"]):
                missing = numbers(blocker["why"]) - allowed_numbers(blocker)
                self.assertFalse(missing, (blocker["why"], missing))

    def test_payload_is_under_four_kilobytes(self):
        for tenant in ("demo", "people"):
            reply = self.brief(tenant=tenant, blockers=10, include_idle="true")
            self.assertEqual(reply.status, 200, reply.body)
            self.assertLessEqual(len(reply.body), 4096, tenant)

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
        self.assertEqual(sorted(pending), duplicate["people"])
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
            100 + 10 * (ticket["open_prs"] - 2) + 5 * len(duplicate["people"]),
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

        stacked = by_kind["stacked_ticket"]
        ticket = self.rows(
            "ticket", ["key", "open_prs"],
            where={"key": {"eq": "DEMO-1"}},
        )["rows"][0]
        self.assertEqual(
            stacked["score"], 40 + 5 * (ticket["open_prs"] - 3),
        )


class ColdStartTests(WhatNextCase):
    """prd/98: a 72 MB store needs ~4 s for its first bundle; the 2 s deadline
    must price the query, not that one-time build."""

    def test_cold_build_does_not_exceed_the_digest_budget(self):
        original = app_module._analysis_bundle

        def slow(*args, **kwargs):
            time.sleep(0.05)
            return original(*args, **kwargs)

        app_module._analysis_cache = None
        app_module._query_bundle_cache.clear()
        with mock.patch.object(app_module, "_analysis_bundle", side_effect=slow):
            reply = self.brief(blockers=1)
        self.assertEqual(reply.status, 200, reply.body)
        self.assertTrue(reply.json()["ok"])
        self.assertNotEqual(
            reply.json().get("code"), "deadline_exceeded",
        )

    def test_cold_build_does_not_exceed_the_query_budget(self):
        original = app_module._query_bundle

        def slow(*args, **kwargs):
            time.sleep(0.2)
            return original(*args, **kwargs)

        app_module._analysis_cache = None
        app_module._query_bundle_cache.clear()
        app_module._query_result_cache.clear()
        with mock.patch.object(app_module, "_query_bundle", side_effect=slow), \
                mock.patch.object(app_module, "QUERY_BUDGET_SECONDS", 0.05):
            reply = self.post(
                {"shape": "aggregate",
                 "metrics": [{"name": "throughput", "aggs": ["count"]}],
                 "window": {"days": 28}},
            )
        self.assertEqual(reply.status, 200, reply.body)
        self.assertNotEqual(reply.json().get("code"), "deadline_exceeded")


if __name__ == "__main__":
    unittest.main()
