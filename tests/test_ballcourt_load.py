"""The loader reads each row once (prd/73).

Four structural facts, and no stopwatch:

* every JSON attribute payload is parsed **once** per load, however many
  consumers want a key out of it - the PR's ref digests (prd/22) and its line
  counts (prd/63 V-A6) used to run the same query and parse the same row twice;
* no read pulls the whole objects table: each statement names one object_type,
  so the ticket_keys list column is not converted for the THREAD/COMMIT/STORY
  rows that never carry it;
* analysis.ballcourt._state_after advances its state in place, so a PR's
  history does not copy the roster, the status vector, the debt and the
  answered set once per event;
* the timestamp string an event carries is the one ingest.timeutil.iso
  produces, byte for byte, which is what lets the short path skip the offset
  round-trip.

The stores here are synthetic: the assertions are about the number of reads and
parses, not about how long they take.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from analysis import ballcourt
from ingest.store import connect, ensure_schema, iso, write_events, write_objects, write_run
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

    def pr(self, number: int, sentinel: bool = False) -> "Store":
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
            # distinct per row, so a payload parsed twice is visible as a count
            "attributes": {
                "source_ref": f"digest-source-{number}",
                "target_ref": f"digest-target-{number}",
                "lines_added": number * 10,
                "lines_removed": number,
            },
        })
        self.commit(number, T0 + timedelta(hours=1))
        return self.event(number, "pr_opened", "AaAa", 0, sentinel=sentinel)

    def commit(self, number: int, when: datetime) -> None:
        self.objects.append({
            "object_type": "COMMIT",
            "object_id": f"COMMIT:{REPO}#{number}@abc",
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
            "attributes": {"actor_kind": kind, "_row": f"person-{name}"},
        })

    def thread(self, number: int, outcome: str = "rejected") -> None:
        object_id = f"THREAD:{REPO}#{number}"
        self.objects.append({
            "object_type": "THREAD",
            "object_id": object_id,
            "repo": REPO,
            "pr_id": number,
            "ticket_keys": [],
            "actor": "RrRr",
            "state": None,
            "created_at": None,
            "closed_at": None,
            "head_commit": None,
            "message_class": None,
            "attributes": {
                "thread_outcome": outcome, "comment_kind": "review",
                "_row": object_id,
            },
        })
        self.event(
            number, "comment_added", "RrRr", 3, severity="mandatory",
            links=(("THREAD", object_id), ("PERSON", "PERSON:RrRr")),
        )

    def event(self, number: int, activity: str, actor: str, hours: float,
              links: tuple[tuple[str, str], ...] = (), **attributes) -> "Store":
        self._count += 1
        key = f"{REPO}#{number}:{self._count}"
        # a unique marker per row, so "parsed twice" is visible as a count
        attributes["_row"] = key
        self.events.append({
            "event_key": key,
            "ts": T0 + timedelta(hours=hours),
            "activity": activity,
            "actor": actor,
            "repo": REPO,
            "pr_id": number,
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
                "run_id": "fixture-loader",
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


def review_store() -> Store:
    """Three PRs, one of them a sentinel's, each with a comment thread."""
    store = Store()
    for number in (1, 2, 3):
        store.pr(number, sentinel=(number == 1))
    store.person("AaAa")
    store.person("RrRr")
    store.person("BbBb", kind="bot")
    for number in (1, 2, 3):
        store.thread(number)
        store.event(number, "pr_approved", "RrRr", 6)
    return store


class CountingJson:
    """Stand-in for the json module that records every payload parsed."""

    def __init__(self, real) -> None:
        self.real = real
        self.payloads: list[str] = []

    def loads(self, text, *args, **kwargs):
        self.payloads.append(text)
        return self.real.loads(text, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self.real, name)


class RecordingConnection:
    """Every statement the loader runs, in order."""

    def __init__(self, con) -> None:
        self.con = con
        self.statements: list[str] = []

    def execute(self, sql, *args):
        self.statements.append(sql)
        return self.con.execute(sql, *args)


class LoaderCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "store.duckdb"
        review_store().write(self.path)
        self.con = connect(self.path, read_only=True)

    def tearDown(self) -> None:
        self.con.close()
        self.tmp.cleanup()

    def load(self, con=None):
        return court_fixture.load(con if con is not None else self.con)


class ReadsEachRowOnceTests(LoaderCase):
    def test_no_attribute_payload_is_parsed_twice(self) -> None:
        shim = CountingJson(json)
        with mock.patch.object(court_fixture, "json", shim):
            self.load()
        # Rows that store no attributes share the text "{}"; only a payload
        # that identifies one row may be counted.
        duplicates = {
            payload: count
            for payload, count in Counter(shim.payloads).items()
            if count > 1 and payload not in ("", "{}")
        }
        self.assertEqual(duplicates, {}, "an attribute row was parsed more than once")

    def test_the_pr_refs_and_line_counts_come_from_one_parse(self) -> None:
        shim = CountingJson(json)
        with mock.patch.object(court_fixture, "json", shim):
            court = self.load()
        prs = len(court.prs)
        self.assertEqual(prs, 3)
        # one payload per PR carries the ref digests *and* the line counts
        self.assertEqual(
            sum(1 for payload in shim.payloads if '"source_ref"' in payload), prs
        )
        self.assertEqual(
            sum(1 for payload in shim.payloads if '"lines_added"' in payload), prs
        )

    def test_the_line_counts_still_reach_the_pr(self) -> None:
        court = self.load()
        by_number = {state.pr["pr_id"]: state.pr for state in court.prs}
        self.assertEqual(by_number[2]["lines_added"], 20)
        self.assertEqual(by_number[2]["lines_removed"], 2)
        self.assertEqual(by_number[2]["source_ref"], "digest-source-2")

    def test_no_read_pulls_the_whole_objects_table(self) -> None:
        recorder = RecordingConnection(self.con)
        self.load(recorder)
        whole_table = [
            sql for sql in recorder.statements
            if " FROM objects" in " ".join(sql.split())
            and "object_type =" not in " ".join(sql.split())
        ]
        self.assertEqual(whole_table, [], "an objects read is not narrowed to one type")



class StateMachineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.pr = {"actor": "AaAa", "object_id": "PR:ENG/platform#1"}

    def event(self, activity: str, actor: str = "RrRr", hours: float = 1,
              people: tuple[str, ...] = (), **attributes):
        return {
            "key": "e-" + activity + "-" + str(hours),
            "ts": iso(T0 + timedelta(hours=hours)),
            "_ts": T0 + timedelta(hours=hours),
            "activity": activity,
            "actor": actor,
            "attributes": attributes,
            "people": people,
            "thread_outcome": None,
            "comment_kind": None,
        }

    def test_the_state_is_advanced_in_place(self) -> None:
        state: dict = {}
        first = court_fixture._state_after(self.pr, state, self.event("pr_opened", "AaAa"))
        self.assertIs(first, state)
        second = court_fixture._state_after(
            self.pr, first,
            self.event("reviewer_changed", "AaAa", 2, change="added", people=("RrRr",)),
        )
        self.assertIs(second, state)
        self.assertEqual(state["reviewers"], {"RrRr"})
        self.assertEqual(state["pending"], frozenset({"RrRr"}))

    def test_a_terminal_event_ends_the_state(self) -> None:
        state = court_fixture._state_after(self.pr, {}, self.event("pr_opened", "AaAa"))
        self.assertIs(
            court_fixture._state_after(self.pr, state, self.event("pr_merged", "AaAa", 2)),
            None,
        )

    def test_the_derived_sets_are_snapshots_not_live_views(self) -> None:
        state = court_fixture._state_after(self.pr, {}, self.event("pr_opened", "AaAa"))
        state = court_fixture._state_after(
            self.pr, state,
            self.event("reviewer_changed", "AaAa", 2, change="added", people=("RrRr",)),
        )
        pending = state["pending"]
        state = court_fixture._state_after(self.pr, state, self.event("pr_approved", "RrRr", 3))
        # the earlier interval's snapshot must not have changed underneath it
        self.assertEqual(pending, frozenset({"RrRr"}))
        self.assertEqual(state["pending"], frozenset())


class EventTimestampTests(LoaderCase):
    def test_the_short_timestamp_path_equals_the_shared_iso(self) -> None:
        naive = datetime(2026, 2, 27, 23, 59, 59)
        self.assertEqual(court_fixture._event_ts(naive), iso(naive))
        aware = naive.replace(tzinfo=timezone.utc)
        self.assertEqual(court_fixture._event_ts(aware), iso(aware))

    def test_every_loaded_event_carries_the_shared_iso_string(self) -> None:
        court = self.load()
        for state in court.prs:
            for event in state.events:
                self.assertEqual(event["ts"], iso(event["_ts"]))


if __name__ == "__main__":
    unittest.main()
