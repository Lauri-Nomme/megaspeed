"""Jira-layer analysis (prd/21): segments, carry-over, churn, worklogs, conformance.

Every metric is pinned against a **synthetic store with hand-computed
timestamps** — no fixture generator, no randomness — so a change in a boundary,
a share or an accounting rule fails with the exact number that moved. The
fixture below is deliberately small: one story with eight known boundaries is
enough to assert all eight segments, because the decomposition is additive.

The last class runs the *real* pipelines (Bitbucket fixture + Jira fixture) into
one store, which is the only way to prove the ticket→PR join: the story key on
the PR object is the join key, and both sides have to resolve it to the same
ticket.

    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

from tests.support import insights_reference

import asyncio
import hashlib
import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock
from urllib.parse import urlencode

from analysis import ballcourt, calendar, jira, rules
from analysis.vocabulary import SEGMENTS, SEGMENT_KEYS
from ingest.store import connect, ensure_schema, verify, write_events, write_objects, write_run
from server import app as app_module
from tests.support import court_fixture

REPO = "ENG/platform"
T0 = datetime(2026, 1, 5, 9, 0)
AS_OF = datetime(2026, 3, 1, 12, 0)


# --------------------------------------------------------------------------- #
# a synthetic store: explicit stories, sprints, worklogs and PRs
# --------------------------------------------------------------------------- #
class Fixture:
    """Build a store from explicit Jira objects/events plus optional PRs."""

    def __init__(self, as_of: datetime = AS_OF):
        self.as_of = as_of
        self.events: list[dict] = []
        self.relations: list[tuple[str, str, str]] = []
        self.objects: list[dict] = []
        self.opened: dict[tuple[str, int], datetime] = {}
        self._count = 0

    # -- objects ------------------------------------------------------------ #
    def _object(self, object_type: str, object_id: str, **kwargs) -> None:
        record = {
            "object_type": object_type,
            "object_id": object_id,
            "repo": None,
            "pr_id": None,
            "ticket_keys": [],
            "actor": None,
            "state": None,
            "created_at": None,
            "closed_at": None,
            "head_commit": None,
            "message_class": None,
            "attributes": {},
        }
        record.update(kwargs)
        self.objects.append(record)

    def sprint(self, sid: int, start: datetime, end: datetime | None = None,
               state: str = "closed", closed: datetime | None = None,
               sprint_no: int | None = None) -> str:
        object_id = f"SPRINT:ENG#{sid}"
        self._object(
            "SPRINT", object_id, state=state, created_at=start, closed_at=closed,
            attributes={
                "goal_class": "feature",
                **({"end_date": end.strftime("%Y-%m-%d")} if end else {}),
                # prd/70 F-16: the number the scrape parsed from the name
                **({"sprint_no": sprint_no} if sprint_no is not None else {}),
            },
        )
        return object_id

    def story(self, key: str, created: datetime, assignee: str = "AaAa",
              points: int | None = 3, state: str = "open",
              closed: datetime | None = None) -> str:
        object_id = f"STORY:{key}"
        self._object(
            "STORY", object_id, ticket_keys=[key], actor=assignee, state=state,
            created_at=created, closed_at=closed,
            attributes={
                "summary_class": "feature",
                "epic_key": "ENG-1",
                **({"points": points} if points is not None else {}),
            },
        )
        self.event(key, created, "created", actor=assignee)
        return object_id

    # -- Jira events -------------------------------------------------------- #
    def event(self, key: str, ts: datetime, activity: str, actor: str = "AaAa",
              objects: list[str] | None = None, **attributes) -> None:
        self._count += 1
        event_key = f"{key}:e{self._count}"
        self.events.append({
            "event_key": event_key,
            "ts": ts,
            "activity": activity,
            "actor": actor,
            "repo": None,
            "pr_id": None,
            "attributes": attributes,
            "classifier_version": "deterministic-v1",
            "content_hash": hashlib.blake2b(event_key.encode(), digest_size=8).hexdigest(),
            "as_of": self.as_of,
        })
        for object_id in objects or [f"STORY:{key}"]:
            self.relations.append((event_key, object_id.split(":", 1)[0], object_id))

    def pointed(self, key: str, ts: datetime, points: int) -> None:
        self.event(key, ts, "pointed", points=points)

    def status(self, key: str, ts: datetime, to_status: str,
               from_status: str = "backlog") -> None:
        self.event(key, ts, "status_changed",
                   **{"from_status": from_status, "to_status": to_status})

    def add_to_sprint(self, key: str, ts: datetime, sid: int,
                      at_start: bool = False) -> None:
        self.event(
            key, ts, "sprint_added", objects=[f"STORY:{key}", f"SPRINT:ENG#{sid}"],
            sprint_id=sid, **({"at_start": True} if at_start else {}),
        )

    def worklog(self, key: str, created: datetime, hours: float,
                delay_hours: float = 0.0, bucket: str = "same_day",
                actor: str = "AaAa") -> None:
        self.event(
            key, created, "worklogged", actor=actor,
            time_spent_seconds=int(hours * 3600),
            log_delay_seconds=int(delay_hours * 3600),
            log_delay_bucket=bucket,
        )

    # -- PRs ---------------------------------------------------------------- #
    def pr(self, number: int, author: str, opened: datetime,
           tickets: tuple[str, ...] = ("ENG-1",), state: str = "merged",
           closed: datetime | None = None, repo: str = REPO) -> "Fixture":
        self.opened[(repo, number)] = opened
        self._object(
            "PR", f"PR:{repo}#{number}", repo=repo, pr_id=number,
            ticket_keys=list(tickets), actor=author, state=state,
            created_at=opened, closed_at=closed, head_commit="a" * 40,
        )
        self.pr_event(number, "pr_opened", author, 0, repo=repo)
        return self

    def pr_event(self, number: int, activity: str, actor: str, hours: float,
                 repo: str = REPO, thread: str | None = None,
                 **attributes) -> "Fixture":
        self._count += 1
        event_key = f"{repo}#{number}:{self._count}"
        self.events.append({
            "event_key": event_key,
            "ts": self.opened[(repo, number)] + timedelta(hours=hours),
            "activity": activity,
            "actor": actor,
            "repo": repo,
            "pr_id": number,
            "attributes": attributes,
            "classifier_version": "deterministic-v1",
            "content_hash": hashlib.blake2b(event_key.encode(), digest_size=8).hexdigest(),
            "as_of": self.as_of,
        })
        self.relations.append((event_key, "PR", f"PR:{repo}#{number}"))
        if thread is not None:
            self.relations.append((event_key, "THREAD", thread))
        return self

    def pr_thread(self, number: int, index: int, kind: str = "review",
                  repo: str = REPO) -> str:
        """A THREAD object on the PR with its closed-vocabulary label (prd/75)."""
        object_id = f"THREAD:{repo}#{number}:{index}"
        self._object(
            "THREAD", object_id, repo=repo, pr_id=number, state="resolved",
            created_at=self.opened[(repo, number)],
            attributes={"severity": "suggestion", "anchor_class": "general",
                        "comment_kind": kind},
        )
        return object_id

    def pr_review(self, number: int, actor: str, hours: float,
                  kind: str = "review", repo: str = REPO) -> "Fixture":
        """A comment event linked to a labelled THREAD (prd/81).

        Only a ``review`` thread makes it a first review; use :meth:`pr_event`
        directly for an unlabelled comment.
        """
        index = len(self.events) + 1
        thread = self.pr_thread(number, index, kind, repo=repo)
        return self.pr_event(number, "comment_added", actor, hours,
                             repo=repo, thread=thread)

    def person(self, pseudonym: str, kind: str = "human") -> "Fixture":
        """A PERSON object with the store's ``actor_kind`` (prd/02)."""
        self._object("PERSON", f"PERSON:{pseudonym}",
                     attributes={"actor_kind": kind})
        return self

    # -- materialise -------------------------------------------------------- #
    def write(self, path: Path) -> Path:
        con = connect(path)
        try:
            ensure_schema(con)
            write_events(con, self.events, self.relations)
            write_objects(con, self.objects)
            write_run(con, {
                "run_id": "fixture-jira-analysis",
                "source": "fixture",
                "as_of": self.as_of,
                "source_watermark": self.as_of,
                "classifier_version": "deterministic-v1",
                "prs_seen": len(self.opened),
                "prs_kept": len(self.opened),
                "prs_dropped": 0,
                "events_written": len(self.events),
                "events_skipped": 0,
                "issues_seen": sum(1 for o in self.objects if o["object_type"] == "STORY"),
                "issues_kept": sum(1 for o in self.objects if o["object_type"] == "STORY"),
                "issues_skipped": 0,
            })
        finally:
            con.close()
        return path


def balanced_fixture() -> Fixture:
    """One story, eight boundaries 10 h apart, and a merged PR in the middle.

    created +0 · pointed +10 · sprint_added +20 · in progress +30 · PR open +40 ·
    first review +50 · push +60 · approval +70 · merge +80 · done +90
    """
    fx = Fixture()
    fx.sprint(1, T0, end=T0 + timedelta(days=14), closed=T0 + timedelta(days=14))
    fx.story("ENG-1", T0, points=3, state="done", closed=T0 + timedelta(hours=90))
    fx.pointed("ENG-1", T0 + timedelta(hours=10), 3)
    fx.add_to_sprint("ENG-1", T0 + timedelta(hours=20), 1)
    fx.status("ENG-1", T0 + timedelta(hours=30), "in_progress")
    fx.status("ENG-1", T0 + timedelta(hours=90), "done", from_status="in_progress")
    # 4 h of work logged inside the sprint→in-progress segment (started +24)
    fx.worklog("ENG-1", T0 + timedelta(hours=25), 4.0, delay_hours=1.0,
               bucket="same_day")
    fx.pr(1, "AaAa", T0 + timedelta(hours=40), closed=T0 + timedelta(hours=80))
    fx.pr_review(1, "RrRr", 10)
    fx.pr_event(1, "pr_pushed", "AaAa", 20, push_class="content")
    fx.pr_event(1, "pr_approved", "RrRr", 30)
    fx.pr_event(1, "pr_merged", "RrRr", 40)
    return fx


class StoreCase(unittest.TestCase):
    """One temp store per test; load it the way the API does."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.path = self.root / "store.duckdb"

    def tearDown(self):
        self.tmp.cleanup()

    def load(self, fixture: Fixture, days: float | None = None):
        fixture.write(self.path)
        con = connect(self.path, read_only=True)
        try:
            court = court_fixture.load(con)
            data = court_fixture.load_jira(con, court)
            window = rules.window_for(court, days, data)
            threads = insights_reference.load_threads(con)
            bots = rules.load_bots(con)
            sizes = rules.load_pr_sizes(con)
            return court, data, window, threads, bots, sizes
        finally:
            con.close()

    def metric(self, fixture: Fixture, name: str, days: float | None = None):
        court, data, window, threads, _bots, sizes = self.load(fixture, days)
        return insights_reference.metrics(court, threads, window, sizes, data)[name]

    def payload(self, fixture: Fixture, level: str = "team", days: float | None = None):
        court, data, window, threads, bots, sizes = self.load(fixture, days)
        return insights_reference.insights(
            court, threads, window, level=level, bots=bots, sizes=sizes, jira=data
        )


def by_id(payload: dict, suggestion_id: str) -> dict | None:
    return next((s for s in payload["suggestions"] if s["id"] == suggestion_id), None)


# --------------------------------------------------------------------------- #
# 1. waiting-time decomposition (prd/21 §1)
# --------------------------------------------------------------------------- #
class WaitingTimeTests(StoreCase):
    def test_the_segments_are_measured_exactly(self):
        metric = self.metric(balanced_fixture(), "waiting_time_decomposition")
        self.assertTrue(metric["available"])
        self.assertEqual(metric["stories"], 1)
        self.assertEqual(metric["stories_decomposed"], 1)
        hours = {key: entry["hours"] for key, entry in metric["segments"].items()}
        self.assertEqual(hours, {
            "created_ready": 10.0,
            "ready_sprint": 10.0,
            "sprint_in_progress": 10.0,
            "in_progress_pr_open": 10.0,
            # prd/63 V-C6: reviewers are on the roster at open in this fixture,
            # so the "waiting for a reviewer" interval is a measured zero.
            "pr_open_reviewer_added": 0.0,
            "pr_open_first_review": 10.0,
            "review_rounds": 20.0,          # first review +50 → approval +70
            "final_approval_merge": 10.0,
            "merge_done": 10.0,
        })
        self.assertEqual(metric["total_hours"], 90.0)
        self.assertEqual(metric["cycle_hours"], 90.0)
        self.assertEqual(metric["explained_share"], 1.0)
        self.assertEqual(metric["largest"], "review_rounds")
        self.assertEqual(metric["largest_hours"], 20.0)
        self.assertEqual(metric["largest_share"], round(20 / 90, 4))
        self.assertEqual(metric["segments"]["review_rounds"]["share"],
                         round(20 / 90, 4))
        self.assertEqual(metric["segments"]["created_ready"]["share"],
                         round(10 / 90, 4))
        # prd/29: no workflow map, so the review/QA stages do not exist -- the
        # two stage boundaries are honestly reported missing, and the eight
        # segments (with ``merge_done``) are unchanged.
        self.assertEqual(
            metric["missing_boundaries"], {"in_review": 1, "in_verification": 1}
        )
        self.assertEqual(metric["order"], list(SEGMENT_KEYS))

    def test_flow_efficiency_is_per_segment(self):
        metric = self.metric(balanced_fixture(), "waiting_time_decomposition")
        segments = metric["segments"]
        # 4 h of logged work inside a 10 h sprint→in-progress wait
        self.assertEqual(segments["sprint_in_progress"]["active_hours"], 4.0)
        self.assertEqual(segments["sprint_in_progress"]["efficiency"], 0.4)
        # the push at +60 fills the first half of the review round: 10 of 20 h
        self.assertEqual(segments["review_rounds"]["active_hours"], 10.0)
        self.assertEqual(segments["review_rounds"]["efficiency"], 0.5)
        # a segment with no evidence of work is 0% — not "unknown"
        self.assertEqual(segments["created_ready"]["active_hours"], 0.0)
        self.assertEqual(segments["created_ready"]["efficiency"], 0.0)
        self.assertEqual(metric["clamped"], 0)

    def test_a_dominant_segment_emits_the_plain_language_template(self):
        fx = Fixture()
        fx.sprint(1, T0, end=T0 + timedelta(days=14))
        fx.story("ENG-1", T0, state="done", closed=T0 + timedelta(hours=80))
        fx.pointed("ENG-1", T0 + timedelta(hours=5), 3)
        fx.add_to_sprint("ENG-1", T0 + timedelta(hours=5), 1)
        fx.status("ENG-1", T0 + timedelta(hours=55), "in_progress")   # 50 h wait
        fx.status("ENG-1", T0 + timedelta(hours=80), "done", from_status="in_progress")
        fx.pr(1, "AaAa", T0 + timedelta(hours=60), closed=T0 + timedelta(hours=75))
        fx.pr_event(1, "pr_approved", "RrRr", 5)
        fx.pr_event(1, "pr_merged", "RrRr", 15)
        payload = self.payload(fx)
        metric = payload["metrics"]["waiting_time_decomposition"]
        self.assertEqual(metric["largest"], "sprint_in_progress")
        self.assertEqual(metric["largest_hours"], 50.0)
        self.assertEqual(metric["largest_share"], round(50 / 80, 4))
        suggestion = by_id(payload, "jira-waiting-time")
        self.assertIsNotNone(suggestion)
        self.assertEqual(suggestion["metric"], "waiting_time_decomposition")
        self.assertEqual(suggestion["severity"], "critical")   # 62% ≥ 40%
        self.assertEqual(
            suggestion["title"],
            "The team spends 62% of ticket cycle time in the sprint → in progress segment",
        )
        self.assertEqual(suggestion["impact_hours"], 25.0)     # half the 50 h wait
        self.assertEqual(suggestion["evidence"]["segment"], "sprint → in progress")
        self.assertEqual(suggestion["evidence"]["stories"], 1)
        self.assertIn("Start committed work on day one", suggestion["suggestion"])

    def test_a_balanced_cycle_emits_no_waiting_rule(self):
        # the largest segment is 22% of the cycle: below the 25% target
        payload = self.payload(balanced_fixture())
        self.assertIsNone(by_id(payload, "jira-waiting-time"))

    def test_two_segments_within_a_point_are_a_stated_tie(self):
        """prd/41 B4(a): "the largest segment" is not a ranking when it ties."""
        fx = Fixture()
        fx.sprint(1, T0, end=T0 + timedelta(days=14), closed=T0 + timedelta(days=14))
        fx.story("ENG-1", T0, points=3, state="done", closed=T0 + timedelta(hours=120))
        fx.pointed("ENG-1", T0 + timedelta(hours=30), 3)          # created_ready 30
        fx.add_to_sprint("ENG-1", T0 + timedelta(hours=40), 1)    # ready_sprint 10
        fx.status("ENG-1", T0 + timedelta(hours=50), "in_progress")
        fx.status("ENG-1", T0 + timedelta(hours=120), "done", from_status="in_progress")
        fx.pr(1, "AaAa", T0 + timedelta(hours=60), closed=T0 + timedelta(hours=110))
        fx.pr_review(1, "RrRr", 10)  # +70
        fx.pr_event(1, "pr_approved", "RrRr", 40)                           # +100
        fx.pr_event(1, "pr_merged", "RrRr", 50)                             # +110
        payload = self.payload(fx)
        metric = payload["metrics"]["waiting_time_decomposition"]
        self.assertEqual(metric["largest_hours"], 30.0)
        self.assertEqual(metric["runner_up_hours"], 30.0)
        self.assertTrue(metric["tied"])
        self.assertLessEqual(metric["tie_points"], metric["tie_threshold_points"])
        suggestion = by_id(payload, "jira-waiting-time")
        self.assertIsNotNone(suggestion)
        self.assertIn("statistically tied", suggestion["suggestion"])
        self.assertIn("tied with", suggestion["title"])
        self.assertTrue(suggestion["evidence"]["tied"])
        self.assertEqual(suggestion["evidence"]["runner_up_share"], 0.25)

    def test_the_at_stake_figure_is_labelled_an_assumption(self):
        """prd/41 B4(b): half the largest segment is an assumption, not a saving."""
        fx = Fixture()
        fx.sprint(1, T0, end=T0 + timedelta(days=14))
        fx.story("ENG-1", T0, state="done", closed=T0 + timedelta(hours=80))
        fx.pointed("ENG-1", T0 + timedelta(hours=5), 3)
        fx.add_to_sprint("ENG-1", T0 + timedelta(hours=5), 1)
        fx.status("ENG-1", T0 + timedelta(hours=55), "in_progress")
        fx.status("ENG-1", T0 + timedelta(hours=80), "done", from_status="in_progress")
        fx.pr(1, "AaAa", T0 + timedelta(hours=60), closed=T0 + timedelta(hours=75))
        fx.pr_event(1, "pr_approved", "RrRr", 5)
        fx.pr_event(1, "pr_merged", "RrRr", 15)
        suggestion = by_id(self.payload(fx), "jira-waiting-time")
        self.assertTrue(suggestion["evidence"]["impact_assumed"])
        self.assertTrue(
            suggestion["evidence"]["impact_basis"].startswith("assumption")
        )
        self.assertIn("not a measured saving", suggestion["evidence"]["impact_basis"])

    def test_missing_boundaries_are_counted_not_guessed(self):
        fx = Fixture()
        # no pointed event and no PR: four segments have no boundary
        fx.sprint(1, T0, end=T0 + timedelta(days=14))
        fx.story("ENG-1", T0, state="done", closed=T0 + timedelta(hours=40))
        fx.add_to_sprint("ENG-1", T0 + timedelta(hours=10), 1)
        fx.status("ENG-1", T0 + timedelta(hours=20), "in_progress")
        fx.status("ENG-1", T0 + timedelta(hours=40), "done", from_status="in_progress")
        metric = self.metric(fx, "waiting_time_decomposition")
        self.assertTrue(metric["available"])                 # 2 of 8 are measured
        self.assertEqual(metric["segments"]["sprint_in_progress"]["hours"], 10.0)
        self.assertEqual(metric["segments"]["merge_done"]["n"], 0)
        self.assertEqual(metric["segments"]["created_ready"]["missing"], 1)
        self.assertEqual(metric["missing_boundaries"]["ready"], 1)
        self.assertEqual(metric["missing_boundaries"]["pr_open"], 1)
        self.assertEqual(metric["explained_share"], round(10 / 40, 4))

    def test_a_jira_only_store_still_has_a_window(self):
        # no PRs at all: "all time" must not collapse to the snapshot
        fx = balanced_fixture()
        fx.objects = [o for o in fx.objects if o["object_type"] != "PR"]
        fx.events = [e for e in fx.events if e["repo"] is None]
        court, data, window, _threads, _bots, _sizes = self.load(fx)
        self.assertEqual(window[0], T0)
        metric = jira.waiting_time_decomposition(court, data, window)
        self.assertTrue(metric["available"])
        self.assertEqual(metric["stories"], 1)

    def test_an_out_of_order_boundary_is_clamped_and_flagged_as_a_quirk(self):
        """prd/46 §1: DEL-185's sprint starts before the story was created.

        Drawn literally, ``sprint → in progress`` covered time before the cycle
        and the shares summed to 200 %. The clamp makes the segments tile the
        cycle (≤ 100 %) and the boundary is named as a data quirk, not a finding.
        """
        fx = Fixture()
        fx.sprint(1, T0, end=T0 + timedelta(days=14),
                  closed=T0 + timedelta(days=14))
        fx.story("ENG-1", T0 + timedelta(hours=100), points=3, state="done",
                 closed=T0 + timedelta(hours=200))
        # the membership event is projected at the sprint's start, 90 h *before*
        # the story existed — exactly the DEL-185 shape
        fx.add_to_sprint("ENG-1", T0 + timedelta(hours=10), 1, at_start=True)
        fx.pointed("ENG-1", T0 + timedelta(hours=110), 3)
        fx.status("ENG-1", T0 + timedelta(hours=120), "in_progress")
        fx.status("ENG-1", T0 + timedelta(hours=200), "done",
                  from_status="in_progress")
        metric = self.metric(fx, "waiting_time_decomposition")
        self.assertTrue(metric["available"])
        self.assertLessEqual(metric["explained_share"], 1.0)
        self.assertLessEqual(metric["total_hours"], metric["cycle_hours"])
        self.assertEqual(metric["out_of_order_stories"], 1)
        self.assertEqual(metric["out_of_order_examples"], ["ENG-1"])
        # the raw sprint boundary (T0 + 10 h) predates created (+100 h); the
        # segment is measured inside the cycle, never from the earlier stamp.
        self.assertLessEqual(metric["segments"]["sprint_in_progress"]["hours"], 20.0)
        court, data, window, _t, _b, _s = self.load(fx)
        cycle = jira.cycle_for(jira.story_for(data, "ENG-1"))
        self.assertEqual(len(cycle.out_of_order), 1)
        quirk = cycle.out_of_order[0]
        self.assertEqual(quirk["boundary"], "sprint")
        self.assertEqual(quirk["reason"], "before_cycle")
        self.assertGreaterEqual(
            cycle.segment_bounds["sprint"], cycle.boundaries["created"]
        )

    def test_a_pr_opened_before_the_ticket_started_is_inverted_not_negative(self):
        fx = balanced_fixture()
        # move the PR open to +25, i.e. before the story moved to in progress
        for event in fx.events:
            if event["repo"] is not None:
                event["ts"] -= timedelta(hours=15)
        for obj in fx.objects:
            if obj["object_type"] == "PR":
                obj["created_at"] -= timedelta(hours=15)
                obj["closed_at"] -= timedelta(hours=15)
        metric = self.metric(fx, "waiting_time_decomposition")
        segment = metric["segments"]["in_progress_pr_open"]
        self.assertEqual(segment["inverted"], 1)
        self.assertEqual(segment["hours"], 0.0)
        self.assertEqual(metric["segments"]["sprint_in_progress"]["inverted"], 0)
        conformance = self.metric(fx, "jira_conformance")
        self.assertEqual(conformance["pr_opened_before_start"], 1)

    def test_days_filters_the_story_cohort(self):
        fx = balanced_fixture()
        fx.story("ENG-2", AS_OF - timedelta(days=2), state="done",
                 closed=AS_OF - timedelta(days=1))
        fx.pointed("ENG-2", AS_OF - timedelta(days=2, hours=-10), 2)
        full = self.metric(fx, "carry_over", days=None)
        week = self.metric(fx, "carry_over", days=7)
        self.assertEqual(full["stories"], 2)
        self.assertEqual(week["stories"], 1)


# --------------------------------------------------------------------------- #
# 2. carry-over (prd/21 §2)
# --------------------------------------------------------------------------- #
class CarryOverTests(StoreCase):
    """prd/37 §1: carry-over is "committed but not done by the sprint's close".

    The old definition counted only an explicit re-add into a second sprint, so
    a story that finished *late* (or never) while still attached to the sprint
    it missed was invisible — the "0 carried over" that hid the late stories.
    """

    def fixture(self) -> Fixture:
        fx = Fixture()
        # sprint 1 closes at T0 + 14 d; sprint 2 is closed too (no end recorded,
        # so its boundary is the snapshot)
        fx.sprint(1, T0, end=T0 + timedelta(days=14), closed=T0 + timedelta(days=14))
        fx.sprint(2, T0 + timedelta(days=14), end=T0 + timedelta(days=28))
        # ENG-1: committed to sprint 1, reached done two days after its close
        fx.story("ENG-1", T0, state="done", closed=T0 + timedelta(days=16))
        fx.add_to_sprint("ENG-1", T0, 1, at_start=True)
        fx.status("ENG-1", T0 + timedelta(days=15), "in_progress")
        fx.status("ENG-1", T0 + timedelta(days=16), "done", from_status="in_progress")
        # ENG-2: committed to sprint 1, done before the close — not carried
        fx.story("ENG-2", T0, state="done", closed=T0 + timedelta(days=10))
        fx.add_to_sprint("ENG-2", T0, 1, at_start=True)
        fx.status("ENG-2", T0 + timedelta(days=1), "in_progress")
        fx.status("ENG-2", T0 + timedelta(days=10), "done", from_status="in_progress")
        # ENG-3: committed to sprint 1, never done — carried (never)
        fx.story("ENG-3", T0)
        fx.add_to_sprint("ENG-3", T0, 1, at_start=True)
        fx.add_to_sprint("ENG-3", T0 + timedelta(days=3), 1)
        # ENG-4: never in a sprint
        fx.story("ENG-4", T0)
        return fx

    def test_carry_over_is_committed_but_not_done_by_the_close(self):
        metric = self.metric(self.fixture(), "carry_over")
        self.assertTrue(metric["available"])
        self.assertEqual(metric["stories"], 4)
        self.assertEqual(metric["stories_in_a_sprint"], 3)
        # ENG-1 finished late, ENG-3 never finished; ENG-2 made the close
        self.assertEqual(metric["carried_over"], 2)
        self.assertEqual(metric["late"], 1)
        self.assertEqual(metric["never"], 1)
        self.assertEqual(
            sorted(row["key"] for row in metric["rows"]), ["ENG-1", "ENG-3"]
        )
        self.assertEqual(metric["share"], round(2 / 3, 4))
        # an explicit re-add into the same sprint is not a second sprint, and is
        # reported as context only
        self.assertEqual(metric["readded_same_sprint"], 1)
        self.assertEqual(metric["explicit_readds"], 0)
        # slip: sprint 1 close → done (2 days = 48 wall-clock hours, no calendar)
        eng1 = next(row for row in metric["rows"] if row["key"] == "ENG-1")
        self.assertEqual(eng1["status"], "late")
        self.assertEqual(eng1["wait_hours"], 48.0)
        self.assertEqual(eng1["missed_sprints"], [1])

    def test_emits_the_carry_over_template(self):
        payload = self.payload(self.fixture())
        suggestion = by_id(payload, "jira-carry-over")
        self.assertIsNotNone(suggestion)
        # prd/67 W-05: the title names the window's sprint count and the
        # denominator, so the carried count cannot be read as a store total.
        days = payload["metrics"]["carry_over"]["window"]["days"]
        self.assertEqual(
            suggestion["title"],
            f"2 of 3 stories committed in the 1 sprint closed in this "
            f"{days}-day window were not done by its close",
        )
        self.assertEqual(suggestion["severity"], "critical")   # 2 of 3 ≥ 25%
        self.assertEqual(suggestion["evidence"]["carried_over"], 2)
        self.assertEqual(suggestion["evidence"]["late"], 1)
        self.assertEqual(suggestion["evidence"]["never"], 1)
        self.assertEqual(suggestion["evidence"]["sprints"], 1)
        # prd/67 W-05: the window's sprint count and the store's scope travel
        # with the number. Sprint 2 closed with no members, so it is in neither
        # count: the store scope names only the sprint the delivery rows cover.
        self.assertEqual(suggestion["evidence"]["window_sprints"], 1)
        self.assertEqual(suggestion["evidence"]["store_carried_over"], 2)
        self.assertEqual(suggestion["evidence"]["store_sprints"], 1)
        self.assertIn("The whole store carries 2 across 1 closed sprint",
                      suggestion["suggestion"])

    def test_the_rule_states_the_window_it_counts(self):
        """prd/41 B8: the sprint lens (27/20/90) and the rule (24/18/75) differ
        only by window; the rule says which cohort it counted."""
        payload = self.payload(self.fixture(), days=90)
        suggestion = by_id(payload, "jira-carry-over")
        self.assertIsNotNone(suggestion)
        metric = payload["metrics"]["carry_over"]
        self.assertIsNotNone(metric["window"]["start"])
        self.assertIsNotNone(metric["window"]["end"])
        # the window is clamped to the data, and the rule quotes the clamped one
        days = metric["window"]["days"]
        self.assertEqual(suggestion["evidence"]["window_days"], days)
        self.assertIn(f"created in the {days}-day window", suggestion["suggestion"])
        self.assertIn("sprint lens counts every story", suggestion["suggestion"])

    def test_no_carry_over_means_no_rule(self):
        fx = Fixture()
        fx.sprint(1, T0, end=T0 + timedelta(days=14))
        # the story is done before the sprint closes: the plan held
        fx.story("ENG-1", T0, state="done", closed=T0 + timedelta(days=10))
        fx.add_to_sprint("ENG-1", T0, 1, at_start=True)
        fx.status("ENG-1", T0 + timedelta(days=1), "in_progress")
        fx.status("ENG-1", T0 + timedelta(days=10), "done", from_status="in_progress")
        payload = self.payload(fx)
        metric = payload["metrics"]["carry_over"]
        self.assertTrue(metric["available"])
        self.assertEqual(metric["carried_over"], 0)
        self.assertIsNone(by_id(payload, "jira-carry-over"))


class CarryOverScopeTests(StoreCase):
    """prd/67 W-05: the carried count is window-scoped, and says so.

    Two closed sprints — one inside the 28-day window, one long before it — each
    with a carried-over story. The rule quotes the window (1 sprint, 1 story)
    while `store_carried_over` counts both, and the all-time view shows the
    store total. No number changes: the window count, the share and the hours at
    stake are the ones the old card already stated.
    """

    def fixture(self) -> Fixture:
        fx = Fixture()
        # sprint 1 closed 70 days ago; sprint 2 closed 10 days ago (inside 28 d)
        old_close = AS_OF - timedelta(days=70)
        recent_close = AS_OF - timedelta(days=10)
        fx.sprint(1, old_close - timedelta(days=14), end=old_close, closed=old_close)
        fx.sprint(2, recent_close - timedelta(days=14), end=recent_close,
                 closed=recent_close)
        # ENG-2 was created before the window and missed the old sprint
        fx.story("ENG-2", AS_OF - timedelta(days=90))
        fx.add_to_sprint("ENG-2", AS_OF - timedelta(days=83), 1, at_start=True)
        # ENG-1 was created inside the window and missed the recent sprint
        fx.story("ENG-1", AS_OF - timedelta(days=20))
        fx.add_to_sprint("ENG-1", AS_OF - timedelta(days=20), 2, at_start=True)
        return fx

    def test_the_window_count_and_the_store_total_are_side_by_side(self):
        metric = self.metric(self.fixture(), "carry_over", days=28)
        self.assertEqual(metric["carried_over"], 1)
        self.assertEqual(metric["stories_in_a_sprint"], 1)
        self.assertEqual(metric["window_sprints"], 1)
        self.assertEqual(metric["store_carried_over"], 2)
        self.assertEqual(metric["store_sprints"], 2)
        # the store half is the delivery rows' own accounting, not a re-walk
        delivery = self.metric(self.fixture(), "sprint_delivery", days=28)
        self.assertEqual(
            metric["store_carried_over"],
            delivery["done_late"] + delivery["never_done"],
        )
        self.assertEqual(metric["store_sprints"], delivery["closed_sprints"])

        suggestion = by_id(self.payload(self.fixture(), days=28), "jira-carry-over")
        self.assertIsNotNone(suggestion)
        days = metric["window"]["days"]
        self.assertEqual(
            suggestion["title"],
            f"1 of 1 story committed in the 1 sprint closed in this {days}-day "
            "window was not done by its close",
        )
        self.assertEqual(suggestion["evidence"]["window_sprints"], 1)
        self.assertEqual(suggestion["evidence"]["store_carried_over"], 2)
        self.assertEqual(suggestion["evidence"]["store_sprints"], 2)
        # the impact is unchanged: the window's late hours, not the store's
        self.assertEqual(suggestion["impact_hours"], metric["late_hours"])

    def test_no_window_shows_the_store_total(self):
        metric = self.metric(self.fixture(), "carry_over")
        self.assertEqual(metric["carried_over"], 2)
        self.assertEqual(metric["window_sprints"], 2)
        self.assertEqual(metric["store_carried_over"], 2)
        self.assertEqual(metric["store_sprints"], 2)
        suggestion = by_id(self.payload(self.fixture()), "jira-carry-over")
        self.assertIsNotNone(suggestion)
        self.assertTrue(suggestion["title"].startswith(
            "2 of 2 stories committed in the 2 sprints closed in this "
        ), suggestion["title"])
        self.assertEqual(suggestion["evidence"]["carried_over"], 2)
        self.assertEqual(suggestion["evidence"]["store_carried_over"], 2)

    def test_a_store_without_a_closed_sprint_has_no_store_scope(self):
        fx = Fixture()
        fx.sprint(1, AS_OF - timedelta(days=7), state="active")
        fx.story("ENG-1", AS_OF - timedelta(days=20))
        fx.add_to_sprint("ENG-1", AS_OF - timedelta(days=20), 1, at_start=True)
        metric = self.metric(fx, "carry_over", days=28)
        self.assertTrue(metric["available"])
        self.assertEqual(metric["carried_over"], 0)
        self.assertEqual(metric["window_sprints"], 0)
        self.assertIsNone(metric["store_carried_over"])
        self.assertIsNone(metric["store_sprints"])


# --------------------------------------------------------------------------- #
# 2c. sprint on-time delivery (prd/37 §1)
# --------------------------------------------------------------------------- #
class SprintDeliveryTests(StoreCase):
    def fixture(self) -> Fixture:
        fx = Fixture()
        fx.sprint(1, T0, end=T0 + timedelta(days=14), closed=T0 + timedelta(days=14))
        # ENG-1 done before the close; ENG-2 finished late; ENG-3 never done
        fx.story("ENG-1", T0, points=3, state="done", closed=T0 + timedelta(days=10))
        fx.add_to_sprint("ENG-1", T0, 1, at_start=True)
        fx.status("ENG-1", T0 + timedelta(days=1), "in_progress")
        fx.status("ENG-1", T0 + timedelta(days=10), "done", from_status="in_progress")
        fx.story("ENG-2", T0, points=5, state="done", closed=T0 + timedelta(days=16))
        fx.add_to_sprint("ENG-2", T0, 1, at_start=True)
        fx.status("ENG-2", T0 + timedelta(days=15), "in_progress")
        fx.status("ENG-2", T0 + timedelta(days=16), "done", from_status="in_progress")
        fx.story("ENG-3", T0, points=2)
        fx.add_to_sprint("ENG-3", T0, 1, at_start=True)
        return fx

    def test_done_by_end_late_and_never_are_three_outcomes(self):
        metric = self.metric(self.fixture(), "sprint_delivery")
        self.assertTrue(metric["available"])
        self.assertEqual(metric["closed_sprints"], 1)
        self.assertEqual(metric["done_by_end"], 1)
        self.assertEqual(metric["done_late"], 1)
        self.assertEqual(metric["never_done"], 1)
        self.assertEqual(metric["worst"]["sprint_id"], 1)
        self.assertEqual(metric["worst"]["done_share"], round(1 / 3, 4))
        # the late story's slip is measured from the close, not from "today"
        self.assertEqual(metric["late_hours"], 48.0)
        self.assertEqual([row["key"] for row in metric["rows"]],
                         ["ENG-2", "ENG-3"])
        self.assertEqual(metric["rows"][0]["status"], "late")

    def test_velocity_counts_work_finished_in_the_sprint_dates(self):
        """prd/63 V-A9/V-C3: membership is not the team's output.

        A story finished inside the sprint's dates but never committed to it is
        credited to the *window* (and counted as a carry-in), while the
        membership verdict stays what it was.
        """
        fx = self.fixture()
        # finished inside sprint 1's dates, committed to nothing here
        fx.story("ENG-4", T0, points=8, state="done",
                 closed=T0 + timedelta(days=12))
        fx.status("ENG-4", T0 + timedelta(days=2), "in_progress")
        fx.status("ENG-4", T0 + timedelta(days=12), "done",
                  from_status="in_progress")
        metric = self.metric(fx, "sprint_delivery")
        row = metric["sprints"][0]
        self.assertEqual(row["done_by_end"], 1)          # membership verdict
        self.assertEqual(row["window_done"], 2)          # ENG-1 + ENG-4
        self.assertEqual(row["window_own"], 1)
        self.assertEqual(row["window_carry_in"], 1)
        self.assertEqual(row["window_points"], 11)
        self.assertEqual(row["window_carry_in_points"], 8)
        # the rule states both, so "1 of 3" cannot read as "1 shipped"
        payload = self.payload(fx)
        suggestion = by_id(payload, "sprint-on-time")
        self.assertIsNotNone(suggestion)
        self.assertIn("the team finished 2 stories (11 pts) in its dates",
                      suggestion["title"])
        self.assertEqual(suggestion["evidence"]["window_done"], 2)
        self.assertEqual(suggestion["evidence"]["window_carry_in"], 1)

    def test_done_by_end_excludes_a_story_whose_prs_never_merged(self):
        """prd/43 §5: Jira Done is not delivery.

        ENG-2 is done by the close but its PR is still open, so the sprint
        delivered 1 of 2 (not 2 of 2); the excluded story is reported as its own
        `unmerged` count (and drill-down row), never silently dropped.
        """
        fx = Fixture()
        fx.sprint(1, T0, end=T0 + timedelta(days=14),
                  closed=T0 + timedelta(days=14))
        fx.story("ENG-1", T0, points=3, state="done",
                 closed=T0 + timedelta(days=10))
        fx.add_to_sprint("ENG-1", T0, 1, at_start=True)
        fx.status("ENG-1", T0 + timedelta(days=1), "in_progress")
        fx.status("ENG-1", T0 + timedelta(days=10), "done",
                  from_status="in_progress")
        fx.pr(1, "AaAa", T0 + timedelta(days=1), tickets=("ENG-1",),
              state="merged", closed=T0 + timedelta(days=9))
        fx.story("ENG-2", T0, points=5, state="done",
                 closed=T0 + timedelta(days=11))
        fx.add_to_sprint("ENG-2", T0, 1, at_start=True)
        fx.status("ENG-2", T0 + timedelta(days=1), "in_progress")
        fx.status("ENG-2", T0 + timedelta(days=11), "done",
                  from_status="in_progress")
        fx.pr(2, "AaAa", T0 + timedelta(days=2), tickets=("ENG-2",),
              state="open", closed=None)
        # a third committed story so the sprint is a measured sample
        fx.story("ENG-3", T0, points=2)
        fx.add_to_sprint("ENG-3", T0, 1, at_start=True)

        metric = self.metric(fx, "sprint_delivery")
        self.assertEqual(metric["stories"], 3)
        self.assertEqual(metric["done_by_end"], 1)
        self.assertEqual(metric["worst"]["done_by_end_jira"], 2)
        self.assertEqual(metric["worst"]["unmerged"], 1)
        self.assertEqual(metric["worst"]["done_share"], round(1 / 3, 4))
        unmerged = [row for row in metric["rows"] if row["status"] == "unmerged"]
        self.assertEqual([row["key"] for row in unmerged], ["ENG-2"])
        self.assertEqual(unmerged[0]["unmerged_prs"], [f"PR:{REPO}#2"])
        # the rules page says which story was finished only on paper
        suggestion = by_id(self.payload(fx), "sprint-on-time")
        self.assertEqual(suggestion["evidence"]["done_by_end"], 1)
        self.assertEqual(suggestion["evidence"]["done_by_end_jira"], 2)
        self.assertEqual(suggestion["evidence"]["unmerged"], 1)
        self.assertIn("1 Done in Jira with an unmerged PR", suggestion["title"])

    def test_emits_the_on_time_delivery_rule(self):
        payload = self.payload(self.fixture())
        suggestion = by_id(payload, "sprint-on-time")
        self.assertIsNotNone(suggestion)
        self.assertEqual(suggestion["metric"], "sprint_delivery")
        self.assertEqual(
            suggestion["title"],
            "S1 delivered 1 of 3 committed stories (33%) by its close "
            "(30% of points delivered) — 1 finished late, 1 still open",
        )
        self.assertEqual(suggestion["severity"], "critical")
        self.assertEqual(suggestion["impact_hours"], 48.0)
        self.assertEqual(suggestion["evidence"]["done_by_end"], 1)
        self.assertEqual(suggestion["evidence"]["target_share"], 0.8)
        # prd/41 B8: the headline names S1, so the drill-down is S1's items
        self.assertEqual(suggestion["scope"], {"kind": "sprint", "sprint": 1})

    def test_a_closed_sprint_outside_the_window_is_not_listed(self):
        """prd/55 §6: a 1-week window must not show S1's six-week-old close."""
        payload = self.payload(self.fixture(), days=7)
        self.assertIsNone(by_id(payload, "sprint-on-time"))
        # the metric still measures it; the rule simply does not present it
        self.assertTrue(payload["metrics"]["sprint_delivery"]["available"])
        self.assertEqual(payload["sample"]["prs"],
                         payload["dataset"]["prs_in_window"])
        self.assertGreaterEqual(payload["dataset"]["prs_outside_window"], 0)

    def test_committed_is_the_scope_at_the_sprint_start(self):
        """prd/46 §4: a story added mid-sprint was adopted, not committed."""
        fx = Fixture()
        fx.sprint(1, T0, end=T0 + timedelta(days=14),
                  closed=T0 + timedelta(days=14))
        # three stories in the plan at the start, all delivered by the close
        for index, key in enumerate(("ENG-1", "ENG-2", "ENG-3"), 1):
            fx.story(key, T0, points=1, state="done",
                     closed=T0 + timedelta(days=5))
            fx.add_to_sprint(key, T0, 1, at_start=True)
            fx.status(key, T0 + timedelta(days=1), "in_progress")
            fx.status(key, T0 + timedelta(days=5), "done",
                      from_status="in_progress")
        # two stories adopted mid-sprint; neither finished by the close
        for key in ("ENG-4", "ENG-5"):
            fx.story(key, T0, points=1)
            fx.add_to_sprint(key, T0 + timedelta(days=5), 1)
        metric = self.metric(fx, "sprint_delivery")
        row = metric["sprints"][0]
        self.assertEqual(row["stories"], 5)
        self.assertEqual(row["committed"], 3)
        self.assertEqual(row["adopted"], 2)
        self.assertEqual(row["committed_points"], 3)
        self.assertEqual(row["adopted_points"], 2)
        self.assertEqual(row["done_by_end"], 3)
        self.assertEqual(metric["committed"], 3)
        self.assertEqual(metric["adopted"], 2)
        suggestion = by_id(self.payload(fx), "sprint-on-time")
        self.assertIsNotNone(suggestion)
        self.assertIn("only 3 were committed at the start", suggestion["title"])
        self.assertIn("2 adopted mid-sprint", suggestion["title"])
        self.assertEqual(suggestion["evidence"]["committed"], 3)
        self.assertEqual(suggestion["evidence"]["adopted"], 2)

    def test_a_start_day_add_is_committed_not_adopted(self):
        """prd/63 C13: the split uses the sprint's start *day*.

        S2 added three stories at 09:30 to a sprint that started at 09:00; the
        old strict timestamp counted them as "adopted mid-sprint". A story
        added the next day is still adopted.
        """
        fx = Fixture()
        fx.sprint(1, T0, end=T0 + timedelta(days=14),
                  closed=T0 + timedelta(days=14))
        for key, delay in (
            ("ENG-1", timedelta(0)),
            ("ENG-2", timedelta(minutes=30)),
            ("ENG-3", timedelta(days=1)),
        ):
            fx.story(key, T0, points=1, state="done",
                     closed=T0 + timedelta(days=5))
            fx.add_to_sprint(key, T0 + delay, 1)
            fx.status(key, T0 + timedelta(days=1), "in_progress")
        metric = self.metric(fx, "sprint_delivery")
        row = metric["sprints"][0]
        self.assertEqual(row["committed"], 2)
        self.assertEqual(row["adopted"], 1)

    def test_the_drill_down_matches_the_headline_sprint(self):
        """prd/41 B8: rule 04 said "S1 …" but listed S1 + S2's 3 items."""
        fx = self.fixture()
        fx.sprint(2, T0 + timedelta(days=15),
                  end=T0 + timedelta(days=29), closed=T0 + timedelta(days=29))
        fx.story("ENG-4", T0 + timedelta(days=15), points=2)
        fx.add_to_sprint("ENG-4", T0 + timedelta(days=15), 2, at_start=True)
        payload = self.payload(fx)
        metric = payload["metrics"]["sprint_delivery"]
        suggestion = by_id(payload, "sprint-on-time")
        self.assertIsNotNone(suggestion)
        self.assertEqual(
            suggestion["scope"],
            {"kind": "sprint", "sprint": metric["worst"]["sprint_id"]},
        )
        # the metric keeps every closed sprint's rows; the rule scopes them
        self.assertGreaterEqual(
            len({row["sprint_id"] for row in metric["rows"]}), 2
        )
        scoped = [
            row for row in metric["rows"]
            if row["sprint_id"] == suggestion["scope"]["sprint"]
        ]
        self.assertLess(len(scoped), len(metric["rows"]))

    def test_an_active_sprint_has_no_verdict_yet(self):
        fx = Fixture()
        fx.sprint(1, T0, state="active")
        fx.story("ENG-1", T0)
        fx.add_to_sprint("ENG-1", T0, 1, at_start=True)
        payload = self.payload(fx)
        metric = payload["metrics"]["sprint_delivery"]
        self.assertFalse(metric["available"])
        self.assertIsNone(by_id(payload, "sprint-on-time"))


# --------------------------------------------------------------------------- #
# 3. point churn (prd/21 §3)
# --------------------------------------------------------------------------- #
class PointChurnTests(StoreCase):
    def fixture(self) -> Fixture:
        fx = Fixture()
        fx.sprint(1, T0, end=T0 + timedelta(days=14))
        # ENG-1: pointed at refinement (+10), then re-pointed after start (+50)
        fx.story("ENG-1", T0)
        fx.pointed("ENG-1", T0 + timedelta(hours=10), 3)
        fx.status("ENG-1", T0 + timedelta(hours=30), "in_progress")
        fx.pointed("ENG-1", T0 + timedelta(hours=50), 8)
        # ENG-2: the estimate is set before the start and never moves
        fx.story("ENG-2", T0)
        fx.pointed("ENG-2", T0 + timedelta(hours=5), 2)
        fx.status("ENG-2", T0 + timedelta(hours=20), "in_progress")
        return fx

    def test_a_point_change_after_start_is_churn(self):
        metric = self.metric(self.fixture(), "point_churn")
        self.assertTrue(metric["available"])
        self.assertEqual(metric["stories"], 2)
        self.assertEqual(metric["stories_pointed"], 2)
        self.assertEqual(metric["churned"], 1)
        self.assertEqual(metric["churned_events"], 1)
        self.assertEqual([row["key"] for row in metric["rows"]], ["ENG-1"])
        self.assertEqual(metric["rows"][0]["points"], 8)
        self.assertEqual(metric["share"], 0.5)

    def test_emits_the_point_churn_template(self):
        payload = self.payload(self.fixture())
        suggestion = by_id(payload, "jira-point-churn")
        self.assertIsNotNone(suggestion)
        self.assertEqual(suggestion["title"], "1 story re-pointed after work started")
        self.assertEqual(suggestion["severity"], "critical")   # 1 of 2 stories ≥ 25%
        # the impact basis is the measured refinement cost: median(10 h, 5 h)
        self.assertEqual(suggestion["evidence"]["hours_per_refinement"], 7.5)
        self.assertEqual(suggestion["impact_hours"], 7.5)

    def test_points_set_before_start_are_not_churn(self):
        fx = Fixture()
        fx.story("ENG-1", T0)
        fx.pointed("ENG-1", T0 + timedelta(hours=5), 3)
        fx.status("ENG-1", T0 + timedelta(hours=20), "in_progress")
        payload = self.payload(fx)
        self.assertEqual(payload["metrics"]["point_churn"]["churned"], 0)
        self.assertIsNone(by_id(payload, "jira-point-churn"))


# --------------------------------------------------------------------------- #
# 4. worklog cross-check (prd/21 §4)
# --------------------------------------------------------------------------- #
class WorklogTests(StoreCase):
    def fixture(self) -> Fixture:
        fx = Fixture()
        fx.sprint(1, T0, end=T0 + timedelta(days=14))
        fx.story("ENG-1", T0, state="done", closed=T0 + timedelta(hours=90))
        fx.pointed("ENG-1", T0 + timedelta(hours=10), 3)
        fx.status("ENG-1", T0 + timedelta(hours=30), "in_progress")
        fx.status("ENG-1", T0 + timedelta(hours=90), "done", from_status="in_progress")
        # one worklog per log_delay_bucket
        fx.worklog("ENG-1", T0 + timedelta(hours=40), 1.0, delay_hours=1.0,
                   bucket="same_day")
        fx.worklog("ENG-1", T0 + timedelta(hours=41), 1.0, delay_hours=26.0,
                   bucket="next_day")
        fx.worklog("ENG-1", T0 + timedelta(hours=42), 1.0, delay_hours=120.0,
                   bucket="within_week")
        fx.worklog("ENG-1", T0 + timedelta(hours=43), 1.0, delay_hours=61 * 24.0,
                   bucket="late")
        fx.pr(1, "AaAa", T0 + timedelta(hours=40), closed=T0 + timedelta(hours=80))
        fx.pr_review(1, "RrRr", 10)
        fx.pr_event(1, "pr_pushed", "AaAa", 20, push_class="content")
        fx.pr_event(1, "pr_approved", "RrRr", 30)
        fx.pr_event(1, "pr_merged", "RrRr", 40)
        return fx

    def test_bucket_distribution_and_delay_statistics(self):
        metric = self.metric(self.fixture(), "worklog_cross_check")
        self.assertTrue(metric["available"])
        self.assertEqual(metric["worklogs"], 4)
        self.assertEqual(metric["logged_hours"], 4.0)
        self.assertEqual(metric["buckets"], {
            "same_day": 1, "next_day": 1, "within_week": 1, "late": 1,
        })
        self.assertEqual(metric["bucket_shares"]["late"], 0.25)
        # prd/36 §5: "a week late" is the late bucket only; within_week is 2–7 d
        self.assertEqual(metric["late_share"], 0.25)
        self.assertEqual(metric["untrusted_hours"], 1.0)
        self.assertEqual(metric["buckets"]["within_week"], 1)
        # (1 + 26 + 120 + 1464) h / 4 / 24
        self.assertEqual(metric["mean_delay_days"], 16.78)
        self.assertEqual(metric["median_delay_days"], 3.04)   # (26 + 120) / 2 h
        self.assertEqual(metric["p90_delay_days"], 61.0)

    def test_logged_hours_are_cross_checked_against_pr_activity(self):
        metric = self.metric(self.fixture(), "worklog_cross_check")
        # the only active PR interval is the push at +60 → [50, 60)
        self.assertEqual(metric["active_hours"], 10.0)
        self.assertEqual(metric["logged_to_active_ratio"], 0.4)
        self.assertEqual(metric["logged_to_cycle_ratio"], round(4 / 90, 2))

    def test_the_headline_is_the_effort_gap_and_lateness_is_secondary(self):
        """prd/46 §5: lateness is the minor problem; the gap is the headline."""
        payload = self.payload(self.fixture())
        suggestion = by_id(payload, "jira-worklog-mismatch")
        self.assertIsNotNone(suggestion)
        self.assertEqual(
            suggestion["title"],
            "Logged hours are 40 % of active PR time (0.4×) — the team logs "
            "about 60 % less than the PRs show",
        )
        self.assertEqual(suggestion["severity"], "warning")
        self.assertEqual(suggestion["evidence"]["ratio"], 0.4)
        # lateness is present, but as a secondary line on the same card
        self.assertIn("secondary", suggestion["evidence"]["lateness"])
        self.assertIn("16.8 d mean delay", suggestion["evidence"]["lateness"])
        self.assertIsNone(by_id(payload, "jira-worklog-noise"))

    def test_a_large_mismatch_emits_the_ratio_template(self):
        payload = self.payload(self.fixture())
        suggestion = by_id(payload, "jira-worklog-mismatch")
        self.assertIsNotNone(suggestion)
        self.assertEqual(
            suggestion["title"],
            "Logged hours are 40 % of active PR time (0.4×) — the team logs "
            "about 60 % less than the PRs show",
        )
        self.assertEqual(suggestion["severity"], "warning")
        self.assertEqual(suggestion["evidence"]["ratio"], 0.4)

    def test_the_points_correlation_leads_the_headline(self):
        """prd/46 §5: r(points, logged) is the honesty signal, not lateness."""
        fx = Fixture()
        fx.sprint(1, T0, end=T0 + timedelta(days=14))
        for index, (points, hours) in enumerate(
            ((1, 4.0), (2, 4.0), (3, 3.0), (5, 5.0), (8, 4.0), (13, 4.0)), 1
        ):
            key = f"ENG-{index}"
            fx.story(key, T0, points=points, state="done",
                     closed=T0 + timedelta(hours=80))
            fx.status(key, T0 + timedelta(hours=10), "in_progress")
            fx.status(key, T0 + timedelta(hours=80), "done",
                      from_status="in_progress")
            # logged hours fall as the story grows: the inverse of effort
            fx.worklog(key, T0 + timedelta(hours=20), hours, delay_hours=1.0,
                       bucket="same_day")
        payload = self.payload(fx)
        metric = payload["metrics"]["worklog_cross_check"]
        self.assertEqual(metric["points_logged_n"], 6)
        self.assertLess(abs(metric["points_logged_correlation"]), 0.3)
        suggestion = by_id(payload, "jira-worklog-mismatch")
        self.assertIsNotNone(suggestion)
        self.assertIn("don't track story points", suggestion["title"])
        self.assertIn(
            f"r = {metric['points_logged_correlation']:g}",
            suggestion["title"],
        )
        self.assertEqual(suggestion["evidence"]["points_logged_n"], 6)
        self.assertIn("secondary", suggestion["evidence"]["lateness"])

    def test_a_clean_store_with_timely_matching_logs_is_silent(self):
        fx = Fixture()
        fx.sprint(1, T0, end=T0 + timedelta(days=14))
        fx.story("ENG-1", T0, state="done", closed=T0 + timedelta(hours=90))
        fx.pointed("ENG-1", T0 + timedelta(hours=10), 3)
        fx.status("ENG-1", T0 + timedelta(hours=30), "in_progress")
        fx.status("ENG-1", T0 + timedelta(hours=90), "done", from_status="in_progress")
        fx.worklog("ENG-1", T0 + timedelta(hours=40), 20.0, delay_hours=1.0,
                   bucket="same_day")
        fx.pr(1, "AaAa", T0 + timedelta(hours=40), closed=T0 + timedelta(hours=80))
        fx.pr_event(1, "pr_pushed", "AaAa", 20, push_class="content")
        fx.pr_event(1, "pr_merged", "RrRr", 40)
        payload = self.payload(fx)
        metric = payload["metrics"]["worklog_cross_check"]
        self.assertEqual(metric["late_share"], 0.0)
        self.assertEqual(metric["logged_to_active_ratio"], 1.0)
        self.assertIsNone(by_id(payload, "jira-worklog-noise"))
        self.assertIsNone(by_id(payload, "jira-worklog-mismatch"))


# --------------------------------------------------------------------------- #
# 5. conformance, Jira side (prd/21 §5)
# --------------------------------------------------------------------------- #
class JiraConformanceTests(StoreCase):
    def fixture(self) -> Fixture:
        fx = Fixture()
        fx.sprint(1, T0, end=T0 + timedelta(days=14))
        # ENG-1: started (+30) before the estimate was set (+40)
        fx.story("ENG-1", T0)
        fx.status("ENG-1", T0 + timedelta(hours=30), "in_progress")
        fx.pointed("ENG-1", T0 + timedelta(hours=40), 5)
        # ENG-2: no pointed event at all — unknown, not a violation
        fx.story("ENG-2", T0)
        fx.status("ENG-2", T0 + timedelta(hours=20), "in_progress")
        # ENG-3: refined first, then started — conforming
        fx.story("ENG-3", T0)
        fx.pointed("ENG-3", T0 + timedelta(hours=5), 2)
        fx.status("ENG-3", T0 + timedelta(hours=20), "in_progress")
        return fx

    def test_counts_the_violations_it_can_prove(self):
        metric = self.metric(self.fixture(), "jira_conformance")
        self.assertTrue(metric["available"])
        self.assertEqual(metric["stories"], 3)
        self.assertEqual(metric["stories_started"], 3)
        self.assertEqual(metric["started_before_refined"], 1)
        self.assertEqual(metric["started_unrefined"], 1)   # not a violation
        self.assertEqual(metric["started_before_refined_share"], round(1 / 3, 4))
        self.assertEqual(metric["examples"], ["ENG-1"])
        self.assertEqual(metric["unrefined_examples"], ["ENG-2"])
        # ENG-1 was pointed only after it started, so it is churn as well
        self.assertEqual(metric["points_changed_after_start"], 1)
        self.assertEqual(metric["carried_over"], 0)

    def test_emits_the_conformance_template(self):
        payload = self.payload(self.fixture())
        suggestion = by_id(payload, "jira-conformance")
        self.assertIsNotNone(suggestion)
        self.assertEqual(
            suggestion["title"],
            "1 story started before refinement; 1 re-pointed after start",
        )
        self.assertEqual(suggestion["severity"], "critical")   # 33% unrefined starts
        self.assertEqual(suggestion["evidence"]["started_unrefined"], 1)
        # the median created→ready segment here is 22.5 h (40 h and 5 h)
        self.assertEqual(suggestion["evidence"]["hours_per_refinement"], 22.5)
        self.assertEqual(suggestion["impact_hours"], 45.0)    # 2 × refinement cost

    def test_a_conforming_store_is_silent(self):
        fx = Fixture()
        fx.story("ENG-1", T0)
        fx.pointed("ENG-1", T0 + timedelta(hours=5), 2)
        fx.status("ENG-1", T0 + timedelta(hours=20), "in_progress")
        payload = self.payload(fx)
        self.assertIsNone(by_id(payload, "jira-conformance"))


# --------------------------------------------------------------------------- #
# no Jira data: a stated result, not zeroes
# --------------------------------------------------------------------------- #
class NoJiraTests(StoreCase):
    def pr_only(self) -> Fixture:
        fx = Fixture()
        fx.pr(1, "AaAa", T0, closed=T0 + timedelta(hours=60))
        fx.pr_event(1, "pr_approved", "RrRr", 40)
        fx.pr_event(1, "pr_merged", "RrRr", 60)
        return fx

    def test_every_jira_metric_reports_unavailable(self):
        payload = self.payload(self.pr_only())
        self.assertFalse(payload["jira"]["available"])
        self.assertIn("no Jira data", payload["jira"]["note"])
        for name in ("waiting_time_decomposition", "carry_over", "point_churn",
                     "worklog_cross_check", "jira_conformance"):
            with self.subTest(metric=name):
                metric = payload["metrics"][name]
                self.assertFalse(metric["available"])
                self.assertIn("no Jira data", metric["note"])
        self.assertEqual(payload["sample"]["stories"], 0)
        self.assertFalse(payload["sample"]["jira_available"])

    def test_no_jira_suggestion_is_emitted(self):
        payload = self.payload(self.pr_only())
        ids = {suggestion["id"] for suggestion in payload["suggestions"]}
        self.assertFalse({i for i in ids if i.startswith("jira-")}, ids)
        # the PR-side metrics still work
        self.assertEqual(payload["metrics"]["cycle_time"]["n"], 1)
        self.assertIsNotNone(by_id(payload, "review-sla") or by_id(payload, "cycle-time"))

    def test_the_contract_still_holds_with_jira_objects(self):
        fx = balanced_fixture()
        fx.write(self.path)
        con = connect(self.path, read_only=True)
        try:
            report = verify(con, ticket_projects=("ENG",))
        finally:
            con.close()
        self.assertTrue(report["ok"], report["problems"])


# --------------------------------------------------------------------------- #
# the API (real ASGI app, temp tenant directory)
# --------------------------------------------------------------------------- #
class Reply:
    def __init__(self, status: int, headers: dict[str, str], body: bytes):
        self.status = status
        self.headers = headers
        self.body = body

    def json(self):
        return json.loads(self.body.decode())


async def _call_asgi(app, path: str, query: str) -> Reply:
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": query.encode(),
        "root_path": "",
        "headers": [(b"host", b"testserver")],
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }
    sent: list[dict] = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    await app(scope, receive, send)
    start = next(m for m in sent if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    headers = {k.decode().lower(): v.decode() for k, v in start["headers"]}
    return Reply(start["status"], headers, body)


def get(path: str, **query: object) -> Reply:
    return asyncio.run(_call_asgi(app_module.app, path, urlencode(query)))


class JiraInsightsApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name).resolve()
        cls.store = balanced_fixture().write(cls.dir / "del.duckdb")
        cls.env = [
            mock.patch.object(app_module, "TENANTS_DIR", cls.dir),
            mock.patch.object(app_module, "DEFAULT_TENANT", ""),
            mock.patch.object(app_module, "LOG", False),
        ]
        for patch in cls.env:
            patch.start()

    @classmethod
    def tearDownClass(cls):
        for patch in reversed(cls.env):
            patch.stop()
        cls.tmp.cleanup()

    def setUp(self):
        app_module._analysis_cache = None

    def test_insights_expose_the_ticket_layer(self):
        reply = get("/api/insights", tenant="del", level="team", days=3650)
        self.assertEqual(reply.status, 200)
        body = reply.json()
        self.assertTrue(body["jira"]["available"])
        self.assertEqual(body["jira"]["stories"], 1)
        self.assertEqual(body["sample"]["stories"], 1)
        self.assertEqual(body["sample"]["stories_decomposed"], 1)
        decomposition = body["metrics"]["waiting_time_decomposition"]
        # the calendar is attached by the server, so the segments are business
        # hours: strictly less than the 90 wall-clock hours the fixture spans
        self.assertEqual(body["hours_mode"], "business")
        self.assertGreater(decomposition["total_hours"], 0.0)
        self.assertLess(decomposition["total_hours"], 90.0)
        self.assertEqual(
            round(sum(entry["hours"] for entry in decomposition["segments"].values()), 2),
            decomposition["total_hours"],
        )
        self.assertGreater(decomposition["segments"]["review_rounds"]["share"], 0.0)
        # the ticket-layer rule is wired through the API, and its evidence names
        # a real segment (business hours compress the waits, so which one
        # dominates is a property of the calendar, not of the fixture)
        suggestion = next(
            (s for s in body["suggestions"] if s["id"] == "jira-waiting-time"), None
        )
        if suggestion is not None:
            self.assertEqual(suggestion["metric"], "waiting_time_decomposition")
            self.assertIn(suggestion["evidence"]["segment"],
                          [label for _key, label in SEGMENTS])


# --------------------------------------------------------------------------- #
# the real pipelines: Bitbucket + Jira in one store (the join, end to end)
# --------------------------------------------------------------------------- #
class CombinedFixtureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from ingest import fixtures, jira_fixtures
        from ingest.config import Config
        from ingest.importer import import_bundle
        from ingest.pipeline import run
        from ingest.scrape_jira import scrape
        from ingest.transport import FixtureJiraTransport, FixtureTransport

        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        cls.cfg = Config(
            db_path=root / "combined.duckdb",
            identity_path=root / "identity.json",
            ticket_regex=r"\b[A-Z]+-\d+\b",
            key_shape=r"^[A-Z][A-Z0-9_]{0,9}-\d{1,6}$",
            repos=[("ENG", "platform"), ("ENG", "mobile")],
            ticket_projects=("PROJ", "OPS", "ARCH"),
            jira_projects=("PROJ",),
        )
        # 1. the Bitbucket half: PRs, commits, review events
        run(cls.cfg, FixtureTransport(fixtures.generate(n=40, seed=20261115)),
            source="fixture")
        # 2. the Jira half: epic, stories, sprints, worklogs
        bundle = root / "jira.tgz"
        scrape(
            cls.cfg, FixtureJiraTransport(jira_fixtures.generate()), "jira-fixture",
            out=bundle, state_dir=root / "jira.state",
        )
        import_bundle(cls.cfg, bundle)
        cls.con = connect(cls.cfg.db_path, read_only=True)
        # the committed calendar (prd/19): the same one the server attaches
        cls.calendar = calendar.load()
        cls.court = court_fixture.load(cls.con, calendar=cls.calendar)
        cls.data = court_fixture.load_jira(cls.con, cls.court)
        cls.window = rules.window_for(cls.court, None, cls.data)
        cls.payload = insights_reference.insights(
            cls.court, insights_reference.load_threads(cls.con), cls.window,
            bots=rules.load_bots(cls.con), sizes=rules.load_pr_sizes(cls.con),
            jira=cls.data,
        )

    @classmethod
    def tearDownClass(cls):
        cls.con.close()
        cls.tmp.cleanup()

    def test_both_halves_are_in_one_store(self):
        self.assertTrue(self.data.available)
        self.assertEqual(len(self.data.stories), 12)
        self.assertEqual(self.data.epics, 1)
        self.assertEqual(len(self.data.sprints), 3)
        self.assertTrue(self.court.prs)

    def test_the_ticket_to_pr_join_resolves(self):
        joined = [story for story in self.data.stories if story.prs]
        self.assertTrue(joined, "no story resolved to a PR: the key join is broken")
        # every joined PR names the story's key
        for story in joined:
            for state in story.prs:
                self.assertIn(story.key, state.pr["ticket_keys"])
        decomposition = self.payload["metrics"]["waiting_time_decomposition"]
        # the PR-side segments are measurable only because of the join
        self.assertGreater(decomposition["segments"]["in_progress_pr_open"]["n"], 0)
        self.assertGreater(decomposition["segments"]["pr_open_first_review"]["n"], 0)

    def test_the_jira_metrics_are_populated(self):
        metrics = self.payload["metrics"]
        self.assertTrue(metrics["waiting_time_decomposition"]["available"])
        self.assertGreater(metrics["waiting_time_decomposition"]["total_hours"], 0)
        # PROJ-105 is carried from sprint 1 to sprint 2 by the fixture
        self.assertGreaterEqual(metrics["carry_over"]["carried_over"], 1)
        self.assertIn("PROJ-105", [row["key"] for row in metrics["carry_over"]["rows"]])
        # the fixture covers all four worklog buckets by construction
        self.assertEqual(
            {name for name, count in metrics["worklog_cross_check"]["buckets"].items()
             if count},
            {"same_day", "next_day", "within_week", "late"},
        )
        self.assertEqual(self.payload["hours_mode"], "business")


# --------------------------------------------------------------------------- #
# prd/40: the ticket view's review_rounds is the documented definition
# --------------------------------------------------------------------------- #
class ReviewRoundDefinitionTests(StoreCase):
    def test_the_ticket_cycle_uses_the_same_round_definition_as_rules(self):
        fx = Fixture()
        fx.sprint(1, T0, end=T0 + timedelta(days=14))
        fx.story("ENG-1", T0, state="done", closed=T0 + timedelta(hours=100))
        fx.pr(1, "AaAa", T0, closed=T0 + timedelta(hours=100))
        fx.pr_event(1, "pr_pushed", "AaAa", 1, push_class="content")   # setup
        fx.pr_review(1, "RrRr", 5)
        fx.pr_event(1, "pr_pushed", "AaAa", 10, push_class="content")
        fx.pr_event(1, "pr_pushed", "AaAa", 20, push_class="pure_rebase")
        fx.pr_event(1, "pr_unapproved", "RrRr", 30, cause="push")
        fx.pr_event(1, "pr_unapproved", "RrRr", 40, cause="manual")
        fx.pr_event(1, "pr_approved", "RrRr", 50)
        fx.pr_event(1, "pr_merged", "RrRr", 100)
        court, data, window, *_ = self.load(fx)
        story = jira.story_for(data, "ENG-1")
        self.assertIsNotNone(story)
        cycle = jira._cycle(story)
        # content push + manual unapproval = 2; the pure rebase lost nothing and
        # the cause=push unapproval is the push's own round.
        self.assertEqual(cycle.review_rounds, 2)
        metric = rules.rework_loops(court, window)
        self.assertEqual(metric["total_rounds"], cycle.review_rounds)
        self.assertEqual(metric["excluded_pre_first_review"], 1)
        self.assertEqual(metric["excluded_pure_rebase"], 1)
        self.assertEqual(metric["excluded_push_unapprovals"], 1)


# --------------------------------------------------------------------------- #
# prd/81: a first review is a human review remark, not a bot comment
# --------------------------------------------------------------------------- #
class FirstReviewIsHumanTests(StoreCase):
    """The analysis-level rule and the boundaries it moves.

    A first review is the earliest event that is all of: by a human (not in
    ``court.bots``), not the author, and either a ``pr_approved`` or a
    ``comment_added`` whose THREAD is labelled ``review``. A bot's CI comment,
    an admin/CI thread and a comment with no label are not reviews.
    """

    BOT = "CaGi41"

    def cycle_for(self, fx: Fixture):
        court, data, window, threads, bots, sizes = self.load(fx)
        story = jira.story_for(data, "ENG-1")
        self.assertIsNotNone(story)
        return court, jira._cycle(story), window, insights_reference.metrics(
            court, threads, window, sizes, data
        )

    def base(self) -> Fixture:
        fx = Fixture()
        fx.person(self.BOT, "bot")
        fx.story("ENG-1", T0, state="open")
        fx.pr(1, "AaAa", T0 + timedelta(hours=10), state="open")
        return fx

    def test_a_bot_only_comment_is_not_a_review(self):
        fx = self.base()
        fx.pr_event(1, "comment_added", self.BOT, 1)
        court, cycle, _window, _metrics = self.cycle_for(fx)
        state = court.prs[0]
        self.assertIn(self.BOT, court.bots)
        self.assertIsNone(jira._first_review(state))
        self.assertIsNone(jira.first_review(state))
        self.assertIsNone(cycle.boundaries["first_review"])
        self.assertIn("first_review", cycle.missing)

    def test_a_bot_comment_then_a_human_review_uses_the_human_timestamp(self):
        fx = self.base()
        fx.pr_event(1, "comment_added", self.BOT, 1)      # the CI bot, +11
        fx.pr_review(1, "RrRr", 20)                      # a human, +30
        court, cycle, _window, _metrics = self.cycle_for(fx)
        event = jira._first_review(court.prs[0])
        self.assertIsNotNone(event)
        self.assertEqual(event["actor"], "RrRr")
        self.assertEqual(event["comment_kind"], "review")
        self.assertEqual(jira.first_review(court.prs[0]),
                         T0 + timedelta(hours=30))
        self.assertEqual(cycle.boundaries["first_review"],
                         T0 + timedelta(hours=30))

    def test_the_authors_own_comment_is_never_a_review(self):
        fx = self.base()
        # even a review-labelled thread by the author is not a review of itself
        fx.pr_review(1, "AaAa", 5)
        court, cycle, _window, _metrics = self.cycle_for(fx)
        self.assertIsNone(jira._first_review(court.prs[0]))
        self.assertIsNone(cycle.boundaries["first_review"])

    def test_admin_bot_request_and_ci_notices_are_not_reviews(self):
        fx = self.base()
        fx.pr_review(1, "RrRr", 2, kind="admin")
        fx.pr_review(1, "RrRr", 4, kind="bot_request")
        fx.pr_review(1, "RrRr", 6, kind="ci_notice")
        fx.pr_review(1, "RrRr", 8, kind="ci_finding")
        fx.pr_review(1, "RrRr", 10, kind="bot")
        fx.pr_review(1, "RrRr", 12, kind="review")
        court, _cycle, _window, _metrics = self.cycle_for(fx)
        event = jira._first_review(court.prs[0])
        self.assertIsNotNone(event)
        self.assertEqual(event["_ts"], T0 + timedelta(hours=22))  # +12 after open

    def test_a_human_approval_with_no_thread_is_a_review(self):
        fx = self.base()
        fx.pr_event(1, "pr_approved", "RrRr", 7)   # no THREAD, still a review
        court, cycle, _window, _metrics = self.cycle_for(fx)
        event = jira._first_review(court.prs[0])
        self.assertIsNotNone(event)
        self.assertEqual(event["activity"], "pr_approved")
        self.assertIsNone(event["comment_kind"])
        self.assertEqual(cycle.boundaries["first_review"],
                         T0 + timedelta(hours=17))

    def test_an_unlabeled_comment_is_not_a_review(self):
        fx = self.base()
        fx.pr_event(1, "comment_added", "RrRr", 4)   # no THREAD link at all
        court, cycle, _window, _metrics = self.cycle_for(fx)
        event = court.prs[0].events[-1]
        self.assertIsNone(event["comment_kind"])
        self.assertIsNone(jira._first_review(court.prs[0]))
        self.assertIsNone(cycle.boundaries["first_review"])

    def test_the_first_review_segment_is_missing_not_zero_for_bots_only(self):
        fx = self.base()
        fx.pr_event(1, "comment_added", self.BOT, 1)
        fx.pr_event(1, "pr_pushed", "AaAa", 2, push_class="content")
        _court, cycle, _window, metrics = self.cycle_for(fx)
        # prd/36 §2 / prd/81: no human review means the segment has no boundary;
        # it must read as missing, never as a measured 0 h wait.
        self.assertIsNone(cycle.segment_bounds["first_review"])
        segment = metrics["waiting_time_decomposition"]["segments"]["pr_open_first_review"]
        self.assertEqual(segment["n"], 0)
        self.assertEqual(segment["missing"], 1)
        self.assertIsNone(
            metrics["waiting_time_decomposition"]["rows"][0]["segments"]["pr_open_first_review"]
        )

    def test_review_rounds_start_at_the_human_review(self):
        fx = self.base()
        fx.pr_event(1, "comment_added", self.BOT, 1)          # +11
        fx.pr_event(1, "pr_pushed", "AaAa", 2, push_class="content")  # setup
        fx.pr_review(1, "RrRr", 5)                            # +15 boundary
        fx.pr_event(1, "pr_pushed", "AaAa", 6, push_class="content")  # a round
        fx.pr_event(1, "pr_unapproved", "RrRr", 7, cause="manual")    # a round
        fx.pr_event(1, "pr_approved", "RrRr", 8)
        _court, cycle, window, metrics = self.cycle_for(fx)
        self.assertEqual(cycle.boundaries["first_review"],
                         T0 + timedelta(hours=15))
        self.assertEqual(cycle.review_rounds, 2)
        round_metric = rules.rework_loops(_court, window)
        self.assertEqual(round_metric["total_rounds"], 2)
        self.assertEqual(round_metric["excluded_pre_first_review"], 1)
        # and the wait for the human is the segment, not the bot's speed
        decomposition = metrics["waiting_time_decomposition"]
        self.assertEqual(
            decomposition["segments"]["pr_open_first_review"]["hours"], 5.0
        )


if __name__ == "__main__":
    unittest.main()
