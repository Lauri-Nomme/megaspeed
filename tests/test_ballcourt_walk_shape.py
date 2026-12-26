"""The walk's shape, asserted by counting rather than timing (prd/73).

The loader's cost is per *row* and per *interval*, so the invariants worth
pinning are counts, not stopwatch readings:

* the state machine walks each PR's events exactly once;
* an event that no PR claims is counted for the payload's event total and never
  parsed into a row dict, because no projection reads it;
* a PR's intervals are priced once - one default-window figure, one figure per
  holder - and the flat list only re-orders that work;
* every PR shares one frozen bot set;
* the events reach the walk already ordered by (ts, event_key), which is what
  lets the walk skip a per-PR sort;
* a PR's commits are counted from a single cursor over its sorted list, which
  is what each interval's own commit count must still find by brute force.

All of it is deterministic: the stores are synthetic and small, and nothing here
measures elapsed time.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from analysis import ballcourt
from analysis.vocabulary import SNAPSHOT_PHASE
from ingest.store import connect, ensure_schema, write_events, write_objects, write_run
from tests.support import court_fixture

REPO = "ENG/platform"
T0 = datetime(2026, 1, 5, 9, 0)
AS_OF = datetime(2026, 3, 1, 12, 0)


class Store:
    """A tiny explicit store written through the real schema/write path."""

    def __init__(self) -> None:
        self.events: list[dict] = []
        self.relations: list[tuple[str, str, str]] = []
        self.objects: list[dict] = []
        self._count = 0

    def pr(self, number: int, commits: int = 1) -> "Store":
        self.objects.append({
            "object_type": "PR",
            "object_id": f"PR:{REPO}#{number}",
            "repo": REPO,
            "pr_id": number,
            "ticket_keys": [f"ENG-{number}"],
            "actor": "AaAa",
            "state": "open",
            "created_at": T0,
            "closed_at": None,
            "head_commit": "a" * 40,
            "message_class": None,
            "attributes": {},
        })
        for step in range(commits):
            self.commit(number, T0 + timedelta(minutes=30 + step * 10))
        return self.event(number, "pr_opened", "AaAa", 0)

    def commit(self, number: int, when: datetime) -> None:
        self.objects.append({
            "object_type": "COMMIT",
            "object_id": f"COMMIT:{REPO}#{number}@{when.isoformat()}",
            "repo": REPO,
            "pr_id": number,
            "ticket_keys": [],
            "actor": "AaAa",
            "state": None,
            "created_at": when,
            "closed_at": None,
            "head_commit": "b" * 40,
            "message_class": "feature",
            "attributes": {},
        })

    def person(self, name: str, kind: str = "human") -> None:
        self.objects.append({
            "object_type": "PERSON",
            "object_id": f"PERSON:{name}",
            "repo": None,
            "pr_id": None,
            "ticket_keys": [],
            "actor": name,
            "state": None,
            "created_at": None,
            "closed_at": None,
            "head_commit": None,
            "message_class": None,
            "attributes": {"actor_kind": kind},
        })

    def event(self, number: int, activity: str, actor: str, hours: float,
              links: tuple[tuple[str, str], ...] = (), repo: str | None = None,
              pr_id: int | None = None, **attributes) -> "Store":
        self._count += 1
        key = f"{repo if repo is not None else REPO}#{number}:{self._count}"
        attributes["_row"] = key
        self.events.append({
            "event_key": key,
            "ts": T0 + timedelta(hours=hours),
            "activity": activity,
            "actor": actor,
            "repo": REPO if repo is None else repo,
            "pr_id": number if pr_id is None else pr_id,
            "attributes": attributes,
            "classifier_version": "deterministic-v1",
            "content_hash": key,
            "as_of": AS_OF,
        })
        for object_type, object_id in links:
            self.relations.append((key, object_type, object_id))
        return self

    def write(self, path: Path) -> Path:
        con = connect(path)
        try:
            ensure_schema(con)
            write_events(con, self.events, self.relations)
            write_objects(con, self.objects)
            write_run(con, {
                "run_id": "fixture-walk-shape",
                "source": "fixture",
                "as_of": AS_OF,
                "source_watermark": AS_OF,
                "classifier_version": "deterministic-v1",
                "prs_seen": 3,
                "prs_kept": 3,
                "prs_dropped": 0,
                "events_written": len(self.events),
                "events_skipped": 0,
            })
        finally:
            con.close()
        return path


def walk_store() -> Store:
    """Three PRs with several spans each, plus one row no PR claims."""
    store = Store()
    store.person("AaAa")
    store.person("RrRr")
    store.person("BbBb", kind="bot")
    for number in (1, 2, 3):
        store.pr(number, commits=3)
        store.event(number, "pr_pushed", "AaAa", 4, push_class="content")
        store.event(number, "pr_approved", "RrRr", 8)
        store.event(number, "pr_pushed", "AaAa", 12, push_class="content")
        store.event(number, "pr_approved", "RrRr", 16)
    # a story's own log: a real row of the event table that belongs to no PR
    store.event(0, "worklogged", "RrRr", 2, repo=None, pr_id=None, minutes=30)
    return store


class CountingJson:
    def __init__(self, real) -> None:
        self.real = real
        self.payloads: list[str] = []

    def loads(self, text, *args, **kwargs):
        self.payloads.append(text)
        return self.real.loads(text, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self.real, name)


class CountingCalendar:
    """A calendar stand-in that records every pair it is asked to price."""

    def __init__(self) -> None:
        self.calls: list[tuple[str | None, datetime, datetime]] = []

    def business_hours(self, person, t1, t2, ignore_vacations=False) -> float:
        self.calls.append((person, t1, t2))
        return max(0.0, (t2 - t1).total_seconds()) / 3600.0


class WalkShapeCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "store.duckdb"
        walk_store().write(self.path)
        self.con = connect(self.path, read_only=True)

    def tearDown(self) -> None:
        self.con.close()
        self.tmp.cleanup()

    def load(self, con=None, **kwargs):
        return court_fixture.load(con if con is not None else self.con, **kwargs)


class OneVisitPerPrTests(WalkShapeCase):
    def test_the_walk_runs_once_for_each_pr_object(self) -> None:
        seen: list[str] = []
        walk = court_fixture._timeline

        def counting(state, *args, **kwargs):
            seen.append(state.pr["object_id"])
            return walk(state, *args, **kwargs)

        with mock.patch.object(court_fixture, "_timeline", counting):
            court = self.load()
        self.assertEqual(len(court.prs), 3)
        self.assertEqual(seen, [state.pr["object_id"] for state in court.prs])
        self.assertEqual(sorted(seen), sorted(set(seen)), "a PR was walked twice")

    def test_the_events_arrive_in_timeline_order_so_the_walk_need_not_sort_them(self) -> None:
        handed: dict[str, list[tuple]] = {}
        walk = court_fixture._timeline

        def recording(state, *args, **kwargs):
            handed[state.pr["object_id"]] = [
                (event["_ts"], event["key"]) for event in state.events
            ]
            return walk(state, *args, **kwargs)

        with mock.patch.object(court_fixture, "_timeline", recording):
            self.load()
        self.assertTrue(handed)
        for object_id, stamps in handed.items():
            self.assertEqual(
                stamps, sorted(stamps),
                f"{object_id} reached the walk out of order",
            )

    def test_every_pr_shares_one_frozen_bot_set(self) -> None:
        court = self.load()
        self.assertEqual(len({id(state.bots) for state in court.prs}), 1,
                         "a bot set was rebuilt per PR")
        self.assertIn("BbBb", court.prs[0].bots)


class UnclaimedRowTests(WalkShapeCase):
    def test_a_row_no_pr_claims_is_counted_and_not_materialised(self) -> None:
        shim = CountingJson(json)
        with mock.patch.object(ballcourt, "json", shim):
            court = self.load()
        self.assertEqual([p for p in shim.payloads if "worklogged" in p], [])
        self.assertEqual(sum(len(state.events) for state in court.prs), 15)
        # the payload still quotes the whole live log, the unclaimed row included
        self.assertEqual(court.events, 16)

    def test_an_unclaimed_row_still_declares_a_sentinel(self) -> None:
        store = walk_store()
        store.event(0, "worklogged", "SsSs", 3, repo=None, pr_id=None, sentinel=True)
        store.person("SsSs")
        path = Path(self.tmp.name) / "sentinel.duckdb"
        store.write(path)
        con = connect(path, read_only=True)
        try:
            court = self.load(con)
        finally:
            con.close()
        self.assertIn("SsSs", court.sentinels)


class PricingTests(WalkShapeCase):
    def test_each_interval_is_priced_once_plus_once_per_holder(self) -> None:
        calendar = CountingCalendar()
        court = self.load(calendar=calendar)
        intervals = court.intervals
        holders = sum(len(interval.holders) for interval in intervals)
        self.assertEqual(len(calendar.calls), len(intervals) + holders)
        self.assertEqual(
            len([call for call in calendar.calls if call[0] is None]), len(intervals)
        )
        bounds = {(interval.start, interval.end) for interval in intervals}
        for _, start, end in calendar.calls:
            self.assertIn((start, end), bounds)

    def test_no_span_of_one_pr_is_priced_twice(self) -> None:
        store = Store()
        store.person("AaAa")
        store.person("RrRr")
        store.pr(7, commits=2)
        store.event(7, "pr_pushed", "AaAa", 4, push_class="content")
        store.event(7, "pr_approved", "RrRr", 8)
        path = Path(self.tmp.name) / "single.duckdb"
        store.write(path)
        con = connect(path, read_only=True)
        try:
            calendar = CountingCalendar()
            self.load(con, calendar=calendar)
        finally:
            con.close()
        pairs = Counter(calendar.calls)
        self.assertEqual([key for key, count in pairs.items() if count > 1], [])

    def test_the_holder_figures_are_the_ones_the_calendar_gave(self) -> None:
        calendar = CountingCalendar()
        court = self.load(calendar=calendar)
        for interval in court.intervals[:40]:
            for person in interval.holders:
                self.assertEqual(
                    interval.holder_hours[person],
                    calendar.business_hours(person, interval.start, interval.end),
                )


class CommitCursorTests(WalkShapeCase):
    def test_each_interval_counts_the_commits_between_its_own_bounds(self) -> None:
        court = self.load()
        checked = 0
        for state in court.prs:
            commits = state.commits
            for interval in state.intervals:
                if interval.phase in ("closed", SNAPSHOT_PHASE):
                    # the tail is a censoring stretch, never a measured phase
                    self.assertEqual(interval.commits, 0)
                    continue
                expected = sum(
                    1 for stamp in commits
                    if interval.start < stamp <= interval.end
                )
                self.assertEqual(interval.commits, expected)
                checked += 1
        self.assertGreater(checked, 0)

    def test_a_commit_lands_in_exactly_one_interval(self) -> None:
        court = self.load()
        for state in court.prs:
            counted = sum(
                interval.commits for interval in state.intervals
                if interval.phase not in ("closed", SNAPSHOT_PHASE)
            )
            self.assertEqual(counted, len(state.commits))


class HoldersTests(WalkShapeCase):
    def test_holders_are_sorted_and_distinct(self) -> None:
        court = self.load()
        for interval in court.intervals:
            self.assertEqual(
                list(interval.ball_people), sorted(set(interval.ball_people))
            )

    def test_a_reviewer_holding_with_the_author_keeps_both(self) -> None:
        court = self.load()
        for interval in court.intervals:
            if interval.author_open and interval.ball_people:
                self.assertIn(interval.author, interval.ball_people)


if __name__ == "__main__":
    unittest.main()
