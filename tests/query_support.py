"""A hand-written store for the query-layer tests (no fixture generator).

Same shape as ``tests/test_rules.py``'s fixture: explicit PRs, events, threads
and stories, so every expected number can be recomputed by hand. PRD/96 tests
use ``DEMO/widget`` and ``DEMO-…`` keys — never a production identifier.

``join_fixture`` adds the phase-2/3 facts (epics, sprints with a carry, open
stories with no PR, a two-ticket PR) and ``targeted_fixture`` is the small
counter-case whose tickets really do carry targets and links.
"""

from __future__ import annotations

import hashlib
import tempfile
import uuid
from datetime import datetime, timedelta
from pathlib import Path

from analysis import ballcourt, jira
from ingest.store import connect, ensure_schema, write_events, write_objects, write_run
from tests.support import court_fixture

REPO = "DEMO/widget"
T0 = datetime(2026, 1, 5, 9, 0)
AS_OF = datetime(2026, 3, 1, 12, 0)


class Fixture:
    def __init__(self, as_of: datetime = AS_OF):
        self.as_of = as_of
        self.events: list[dict] = []
        self.objects: list[dict] = []
        self.relations: list[tuple[str, str, str]] = []
        self.annotations: list[dict] = []
        self.opened: dict[int, datetime] = {}
        self.repo_for: dict[int, str] = {}
        self._count = 0

    # -- PRs ---------------------------------------------------------------- #
    def pr(self, number: int, author: str, opened: datetime = T0, *,
           state: str = "open", closed: datetime | None = None,
           tickets: tuple[str, ...] = ("DEMO-1",), repo: str = REPO,
           diff_size: int | None = None,
           lines_added: int | None = None,
           lines_removed: int | None = None,
           attributes: dict | None = None) -> "Fixture":
        self.opened[number] = opened
        self.repo_for[number] = repo
        extra = dict(attributes or {})
        if diff_size is not None:
            extra["diff_size"] = diff_size
        if lines_added is not None or lines_removed is not None:
            extra["lines_added"] = lines_added or 0
            extra["lines_removed"] = lines_removed or 0
        self.objects.append({
            "object_type": "PR",
            "object_id": f"PR:{repo}#{number}",
            "repo": repo,
            "pr_id": number,
            "ticket_keys": list(tickets),
            "actor": author,
            "state": state,
            "created_at": opened,
            "closed_at": closed,
            "head_commit": "a" * 40,
            "message_class": None,
            "attributes": extra,
        })
        self.event(number, "pr_opened", author, 0)
        return self

    def event(self, number: int, activity: str, actor: str, hours: float,
              people: tuple[str, ...] = (), thread: str | None = None,
              **attributes) -> "Fixture":
        self._count += 1
        ts = self.opened[number] + timedelta(hours=hours)
        repo = self.repo_for.get(number, REPO)
        key = f"{repo}#{number}:{self._count}"
        self.events.append({
            "event_key": key,
            "ts": ts,
            "activity": activity,
            "actor": actor,
            "repo": repo,
            "pr_id": number,
            "attributes": attributes,
            "classifier_version": "deterministic-v1",
            "content_hash": hashlib.blake2b(key.encode(), digest_size=8).hexdigest(),
            "as_of": self.as_of,
        })
        for person in people:
            self.relations.append((key, "PERSON", f"PERSON:{person}"))
        if thread is not None:
            self.relations.append((key, "THREAD", thread))
        return self

    def review_comment(self, number: int, actor: str, hours: float,
                       kind: str = "review") -> "Fixture":
        """A comment linked to a THREAD labelled ``kind`` (prd/81)."""
        self._count += 1
        repo = self.repo_for.get(number, REPO)
        thread_id = f"THREAD:{repo}#{number}:c{self._count}"
        self.event(number, "comment_added", actor, hours, thread=thread_id)
        self.objects.append({
            "object_type": "THREAD",
            "object_id": thread_id,
            "repo": repo,
            "pr_id": number,
            "ticket_keys": [],
            "actor": None,
            "state": "resolved",
            "created_at": self.opened[number] + timedelta(hours=hours),
            "closed_at": None,
            "head_commit": None,
            "message_class": None,
            "attributes": {"comment_kind": kind},
        })
        return self

    def person(self, pseudonym: str, kind: str = "human") -> "Fixture":
        self.objects.append({
            "object_type": "PERSON",
            "object_id": f"PERSON:{pseudonym}",
            "repo": None,
            "pr_id": None,
            "ticket_keys": [],
            "actor": pseudonym,
            "state": None,
            "created_at": None,
            "closed_at": None,
            "head_commit": None,
            "message_class": None,
            "attributes": {"actor_kind": kind},
        })
        return self

    # -- Jira --------------------------------------------------------------- #
    def story(self, key: str, created: datetime, *, done: datetime | None = None,
              actor: str = "AaAa", points: int = 3, epic: str | None = None,
              state: str | None = None,
              events: list[tuple[datetime, str, str]] | None = None,
              sprint: str | None = None,
              target_start: str | None = None,
              target_end: str | None = None,
              links_out: list[dict] | None = None) -> "Fixture":
        self.objects.append({
            "object_type": "STORY",
            "object_id": f"STORY:{key}",
            "repo": None,
            "pr_id": None,
            "ticket_keys": [key],
            "actor": actor,
            "state": state or ("done" if done else "open"),
            "created_at": created,
            "closed_at": done,
            "head_commit": None,
            "message_class": None,
            "attributes": {
                "points": points, "epic_key": epic,
                "target_start": target_start, "target_end": target_end,
                "links_out": list(links_out or ()),
            },
        })
        rows = [(created, "created", None, actor)]
        if done:
            rows.append((done, "status_changed", "done", actor))
        rows.extend(events or [])
        for stamp, activity, stage, who in rows:
            self._count += 1
            key_event = f"STORY:{key}:{self._count}"
            attributes = {"to_status": stage} if stage else {}
            self.events.append({
                "event_key": key_event,
                "ts": stamp,
                "activity": activity,
                "actor": who,
                "repo": None,
                "pr_id": None,
                "attributes": attributes,
                "classifier_version": "deterministic-v1",
                "content_hash": hashlib.blake2b(
                    key_event.encode(), digest_size=8,
                ).hexdigest(),
                "as_of": self.as_of,
            })
            self.relations.append((key_event, "STORY", f"STORY:{key}"))
            if sprint and activity in ("sprint_added", "created_added"):
                self.relations.append((key_event, "SPRINT", sprint))
        return self

    def sprint(self, sprint_id: str, start: datetime, end: datetime | None,
               state: str = "closed") -> "Fixture":
        self.objects.append({
            "object_type": "SPRINT",
            "object_id": sprint_id,
            "repo": None,
            "pr_id": None,
            "ticket_keys": [],
            "actor": None,
            "state": state,
            "created_at": start,
            "closed_at": end,
            "head_commit": None,
            "message_class": None,
            "attributes": {},
        })
        return self

    def sprint_event(self, key: str, sprint_id: int, ts: datetime,
                     activity: str = "sprint_added",
                     at_start: bool = False) -> "Fixture":
        """A sprint membership event (the store's own ``sprint_keys`` source)."""
        self._count += 1
        event_key = f"STORY:{key}:{self._count}"
        self.events.append({
            "event_key": event_key,
            "ts": ts,
            "activity": activity,
            "actor": "AaAa",
            "repo": None,
            "pr_id": None,
            "attributes": {"sprint_id": sprint_id, "at_start": at_start},
            "classifier_version": "deterministic-v1",
            "content_hash": hashlib.blake2b(
                event_key.encode(), digest_size=8,
            ).hexdigest(),
            "as_of": self.as_of,
        })
        self.relations.append((event_key, "STORY", f"STORY:{key}"))
        self.relations.append((event_key, "SPRINT", f"SPRINT:DEMO#{sprint_id}"))
        return self

    def worklog(self, key: str, ts: datetime, actor: str, seconds: int,
                delay_seconds: int = 0) -> "Fixture":
        """A ``worklogged`` event: the worklog entity's own fact, no text."""
        self._count += 1
        event_key = f"STORY:{key}:{self._count}"
        self.events.append({
            "event_key": event_key,
            "ts": ts,
            "activity": "worklogged",
            "actor": actor,
            "repo": None,
            "pr_id": None,
            "attributes": {
                "time_spent_seconds": seconds,
                "log_delay_seconds": delay_seconds,
            },
            "classifier_version": "deterministic-v1",
            "content_hash": hashlib.blake2b(
                event_key.encode(), digest_size=8,
            ).hexdigest(),
            "as_of": self.as_of,
        })
        self.relations.append((event_key, "STORY", f"STORY:{key}"))
        return self

    def bare_story(self, key: str, state: str = "open") -> "Fixture":
        """A STORY object with no created instant and no events (A5's null)."""
        self.objects.append({
            "object_type": "STORY",
            "object_id": f"STORY:{key}",
            "repo": None,
            "pr_id": None,
            "ticket_keys": [key],
            "actor": None,
            "state": state,
            "created_at": None,
            "closed_at": None,
            "head_commit": None,
            "message_class": None,
            "attributes": {"points": None},
        })
        return self

    def epic(self, key: str, state: str = "open") -> "Fixture":
        self.objects.append({
            "object_type": "EPIC",
            "object_id": f"EPIC:{key}",
            "repo": None,
            "pr_id": None,
            "ticket_keys": [key],
            "actor": None,
            "state": state,
            "created_at": T0,
            "closed_at": None,
            "head_commit": None,
            "message_class": None,
            "attributes": {},
        })
        return self

    def annotation(self, kind: str, date: str, value: float | None = None,
                   scope: str | None = None) -> "Fixture":
        """One first-party annotation row (prd/61) for the compare tests."""
        self.annotations.append({
            "annotation_id": uuid.uuid4().hex,
            "created_at": self.as_of,
            "date": date,
            "kind": kind,
            "value": value,
            "note": None,
            "scope": scope,
        })
        return self

    # -- materialise / load ------------------------------------------------- #
    def write(self, path: Path) -> Path:
        con = connect(path)
        try:
            ensure_schema(con)
            write_events(con, self.events, self.relations)
            write_objects(con, self.objects)
            for entry in self.annotations:
                con.execute(
                    "INSERT INTO annotations"
                    " (annotation_id, created_at, date, kind, value, note, scope)"
                    " VALUES (?, ?, CAST(? AS DATE), ?, ?, ?, ?)",
                    [entry["annotation_id"], entry["created_at"], entry["date"],
                     entry["kind"], entry["value"], entry["note"], entry["scope"]],
                )
            write_run(con, {
                "run_id": "fixture-query",
                "source": "fixture",
                "as_of": self.as_of,
                "source_watermark": self.as_of,
                "classifier_version": "deterministic-v1",
                "prs_seen": len(self.opened),
                "prs_kept": len(self.opened),
                "prs_dropped": 0,
                "events_written": len(self.events),
                "events_skipped": 0,
            })
        finally:
            con.close()
        return path

    def load(self, path: Path):
        con = connect(path, read_only=True)
        try:
            court = court_fixture.load(con)
            data = court_fixture.load_jira(con, court)
            return court, data
        finally:
            con.close()


def temp_store(fixture: Fixture):
    """A TemporaryDirectory + written store, for a pytest/unittest fixture."""
    tmp = tempfile.TemporaryDirectory()
    path = Path(tmp.name) / "demo.duckdb"
    fixture.write(path)
    return tmp, path


def join_fixture() -> Fixture:
    """prd/96 S5/S7/S8: epics, sprints (with a carry), absence and boundary spans.

    Hand-written like ``demo_fixture``: the numbers are recomputable by hand and
    every key is ``DEMO-…`` on ``DEMO/widget``.

    * PRs 1–4: one ticket each, epic DEMO-100, committed to sprint 1;
    * PR 5: epic DEMO-200, sprint 2;
    * PR 90: **two** tickets (DEMO-90 → DEMO-100, DEMO-91 → DEMO-200), the
      many-to-one case the fan-out is about; the store's canonical ticket is
      DEMO-91, so ``primary`` is DEMO-200;
    * PR 95: its story names epic DEMO-999, which has no EPIC object (unknown);
    * PR 96: open and never reviewed;  PR 97: open while its ticket is Done;
    * DEMO-93: carried across sprint 1 → sprint 2 (multi-valued for a story);
    * DEMO-300: open, no PR, a recent human event (``unobserved``);
    * DEMO-301: open, no PR, idle (``abandoned``).
    """
    fx = Fixture()
    fx.sprint("SPRINT:DEMO#1", T0 - timedelta(days=21), T0 - timedelta(days=7))
    fx.sprint("SPRINT:DEMO#2", T0 - timedelta(days=7), T0 + timedelta(days=7))
    fx.epic("DEMO-100", state="open")
    fx.epic("DEMO-200", state="closed")
    for index, wait in enumerate((10, 20, 30, 40), start=1):
        opened = T0 + timedelta(days=index - 1)
        fx.pr(index, "AaAa", opened, state="merged",
              closed=opened + timedelta(days=3), tickets=(f"DEMO-{index}",))
        fx.review_comment(index, "RrRr", wait)
        fx.event(index, "pr_pushed", "AaAa", wait + 6, push_class="content")
        fx.story(f"DEMO-{index}", opened + timedelta(hours=1),
                 done=opened + timedelta(days=3), epic="DEMO-100",
                 events=[(opened + timedelta(hours=8), "status_changed",
                          "in_review", "AaAa")])
        fx.sprint_event(f"DEMO-{index}", 1, opened, at_start=True)
    # PR 5 — a second epic and the second sprint
    fx.pr(5, "AaAa", T0 + timedelta(days=4), state="merged",
          closed=T0 + timedelta(days=7), tickets=("DEMO-5",))
    fx.review_comment(5, "RrRr", 10)
    fx.event(5, "pr_pushed", "AaAa", 16, push_class="content")
    fx.story("DEMO-5", T0 + timedelta(days=4, hours=1),
             done=T0 + timedelta(days=7), epic="DEMO-200",
             events=[(T0 + timedelta(days=4, hours=8), "status_changed",
                      "in_review", "AaAa")])
    fx.sprint_event("DEMO-5", 2, T0 + timedelta(days=4), at_start=True)
    # PR 90 — two tickets, both epics: the fan-out sample (open, reviewed)
    fx.pr(90, "BbBb", T0 + timedelta(days=10), tickets=("DEMO-90", "DEMO-91"))
    fx.review_comment(90, "RrRr", 3)
    fx.event(90, "reviewer_changed", "BbBb", 2, people=("RrRr",), change="added")
    fx.story("DEMO-90", T0 + timedelta(days=9), epic="DEMO-100")
    fx.story("DEMO-91", T0 + timedelta(days=9), epic="DEMO-200")
    # PR 95 — an epic key with no EPIC object (left join, epic_state missing)
    fx.pr(95, "AaAa", T0 + timedelta(days=2), state="merged",
          closed=T0 + timedelta(days=5), tickets=("DEMO-95",))
    fx.review_comment(95, "RrRr", 6)
    fx.event(95, "pr_pushed", "AaAa", 12, push_class="content")
    fx.story("DEMO-95", T0 + timedelta(days=2, hours=1),
             done=T0 + timedelta(days=5), epic="DEMO-999")
    # PR 96 — open, never reviewed
    fx.pr(96, "CcCc", T0 + timedelta(days=11), tickets=("DEMO-96",))
    fx.story("DEMO-96", T0 + timedelta(days=11), epic="DEMO-100")
    # PR 97 — open while its ticket is Done (`merged_open`)
    fx.pr(97, "DdDd", T0 + timedelta(days=12), tickets=("DEMO-97",))
    fx.story("DEMO-97", T0 + timedelta(days=12), done=T0 + timedelta(days=13),
             epic="DEMO-100")
    # PR 98 — an open PR whose story names an epic with no EPIC object
    fx.pr(98, "EeEe", T0 + timedelta(days=13), tickets=("DEMO-98",))
    fx.story("DEMO-98", T0 + timedelta(days=13), epic="DEMO-999")
    # DEMO-93 — carried across two sprints
    fx.pr(93, "AaAa", T0 + timedelta(days=3), state="merged",
          closed=T0 + timedelta(days=6), tickets=("DEMO-93",))
    fx.story("DEMO-93", T0 + timedelta(days=3, hours=1),
             epic="DEMO-100",
             events=[(AS_OF - timedelta(days=1), "status_changed",
                      "in_review", "AaAa")])
    fx.sprint_event("DEMO-93", 1, T0 + timedelta(days=3), at_start=True)
    fx.sprint_event("DEMO-93", 2, T0 + timedelta(days=9))
    # DEMO-300 — no PR, a human acted recently (`unobserved`)
    fx.story("DEMO-300", T0 + timedelta(days=2), epic="DEMO-100",
             events=[(AS_OF - timedelta(days=1), "status_changed",
                      "in_review", "AaAa")])
    # DEMO-301 — no PR, idle for months (`abandoned`)
    fx.story("DEMO-301", T0 + timedelta(days=1), epic="DEMO-100")
    # a worklog (its own entity, no text)
    fx.worklog("DEMO-1", T0 + timedelta(days=1, hours=2), "AaAa", 7200, 1800)
    return fx


def targeted_fixture() -> Fixture:
    """A small store that **does** carry targets and links (the pending counter-case)."""
    fx = Fixture()
    fx.pr(1, "AaAa", T0, state="merged", closed=T0 + timedelta(days=2),
          tickets=("DEMO-1",))
    fx.story("DEMO-1", T0, done=T0 + timedelta(days=2), epic="DEMO-1",
             target_start="2026-01-05", target_end="2026-01-16",
             links_out=[{"type": "relates", "key": "DEMO-2"}])
    fx.epic("DEMO-1")
    return fx


def s5_fixture() -> Fixture:
    """The prd/96 §7.5 example verbatim: one unassigned PR waiting exactly 40 h.

    * PR 7 opened 40 h before the snapshot and never touched: an **unassigned**
      wait of exactly 40.0 h on the wall clock (the tests run without a
      calendar), created inside a 28-day window;
    * PR 8 opened 40 days before the snapshot with a pending reviewer: outside
      that window (the rows window anchors on the entity's creation), so the
      verbatim example keeps its single row while a wider query can show a
      named holder;
    * one story with a created and a status_changed event, for the timeline
      row mode (``ts/activity/actor/state``).
    """
    fx = Fixture()
    fx.pr(7, "AaAa", AS_OF - timedelta(hours=40), tickets=("DEMO-7",))
    fx.pr(8, "BbBb", AS_OF - timedelta(days=40), tickets=("DEMO-8",))
    fx.event(8, "reviewer_changed", "BbBb", 1, people=("RrRr",),
             change="added")
    fx.story("DEMO-7", AS_OF - timedelta(days=3), epic="DEMO-100",
             events=[(AS_OF - timedelta(days=2), "status_changed",
                      "in_review", "AaAa")])
    fx.epic("DEMO-100")
    return fx


def point_fixture() -> Fixture:
    """prd/96 S4: two holder instants, a closed PR's gap and a bot reviewer.

    * PR 1: opened by AaAa; RrRr added at +2 h (holds until +6 h); a
      needs-work at +6 h puts the author's debt on AaAa (+6 h to +10 h); a
      content push at +10 h returns the ball to RrRr.
    * PR 2: BbBb opens; RrRr added at +1 h and holds to the snapshot. So at
      +3 h RrRr holds two items and AaAa none; at +8 h each holds one.
    * PR 3: the only reviewer is ZzBot (a bot): it never counts as a person.
    * PR 4: merged at +5 h; a point at +6 h is **after** its close, so the PR
      is not in flight and contributes no holder (B3).
    * PR 5: opened ten days after T0, so a point at +1 h is before the PR
      existed (no row).
    """
    fx = Fixture()
    T = T0
    fx.pr(1, "AaAa", T, tickets=("DEMO-1",))
    fx.event(1, "reviewer_changed", "AaAa", 2, people=("RrRr",), change="added")
    fx.event(1, "pr_needs_work", "RrRr", 6)
    fx.event(1, "pr_pushed", "AaAa", 10, push_class="content")
    fx.pr(2, "BbBb", T, tickets=("DEMO-2",))
    fx.event(2, "reviewer_changed", "BbBb", 1, people=("RrRr",), change="added")
    fx.pr(3, "CcCc", T, tickets=("DEMO-3",))
    fx.person("ZzBot", kind="bot")
    fx.event(3, "reviewer_changed", "CcCc", 1, people=("ZzBot",), change="added")
    fx.pr(4, "DdDd", T, state="merged", closed=T + timedelta(hours=5),
          tickets=("DEMO-4",))
    fx.event(4, "reviewer_changed", "DdDd", 1, people=("RrRr",), change="added")
    fx.review_comment(4, "RrRr", 3)
    fx.pr(5, "EeEe", T + timedelta(days=10), tickets=("DEMO-5",))
    return fx


def point_scope_fixture() -> Fixture:
    """prd/96 S4 scope (B3/M5): who is in flight, and what phase they are in.

    * PR 10 (#11021 equivalent): a human reviewer approved, a **bot** reviewer
      is still ``none``. The tail's human ``pending_all`` is empty and the ball
      is ``review``; the page labels it ``review`` (the last measured phase),
      never ``unobserved``.
    * PR 11 (#11030 equivalent): no reviewer roster; a pure-rebase push is the
      last measured interval. The tail's ball is ``review`` and the page labels
      it ``rebasing`` — the fallback is the last measured phase.
    * PR 20: open, one pending human reviewer (a live holder at the snapshot).
    * PR 21: merged at +5 h, so a point at +2 h is inside its lifespan and a
      point at +6 h (or at the snapshot) is not.
    * PR 22: the PR object says open but its stored timeline ends at a
      ``pr_merged`` event (+2 h): a real gap **while still open**, so the point
      falls back to the preceding interval with ``stale_interval``.
    * PR 23: declined at +3 h (closed at the snapshot).
    """
    fx = Fixture()
    T = T0
    fx.person("ZzBot", kind="bot")
    # PR 10 — the review ball with a bot still pending (the #11021 shape)
    fx.pr(10, "AaAa", T, tickets=("DEMO-10",))
    fx.event(10, "reviewer_changed", "AaAa", 1, people=("RrRr",), change="added")
    fx.event(10, "reviewer_changed", "AaAa", 1.5, people=("ZzBot",),
             change="added")
    fx.event(10, "pr_approved", "RrRr", 2)
    # PR 11 — the rebasing tail with no roster (the #11030 shape)
    fx.pr(11, "BbBb", T, tickets=("DEMO-11",))
    fx.event(11, "pr_pushed", "BbBb", 1, push_class="pure_rebase")
    # PR 20 — a live holder at the snapshot
    fx.pr(20, "CcCc", T, tickets=("DEMO-20",))
    fx.event(20, "reviewer_changed", "CcCc", 1, people=("RrRr",),
             change="added")
    # PR 21 — merged, in flight only before +5 h
    fx.pr(21, "DdDd", T, state="merged", closed=T + timedelta(hours=5),
          tickets=("DEMO-21",))
    fx.event(21, "reviewer_changed", "DdDd", 1, people=("RrRr",),
             change="added")
    # PR 22 — open in the store, but the timeline stops at a merge event
    fx.pr(22, "EeEe", T, tickets=("DEMO-22",))
    fx.event(22, "reviewer_changed", "EeEe", 1, people=("RrRr",),
             change="added")
    fx.event(22, "pr_merged", "EeEe", 2)
    # PR 23 — declined
    fx.pr(23, "FfFf", T, state="declined", closed=T + timedelta(hours=3),
          tickets=("DEMO-23",))
    return fx


def pr_table_fixture() -> Fixture:
    """prd/96 S5 PR rows (M4): closed PRs are rows, windowed on creation.

    Snapshot 2026-03-01 12:00, so the 28-day window starts 2026-02-01 12:00.
    PR 104 closed inside the window but was created 40 days ago: the anchor is
    creation, so it stays outside. PR 102 is the same shape (created 60 d ago).
    """
    fx = Fixture()
    # inside the 28-day creation window
    fx.pr(100, "AaAa", AS_OF - timedelta(days=10), state="merged",
          closed=AS_OF - timedelta(days=8), tickets=("DEMO-100",))
    fx.event(100, "reviewer_changed", "AaAa", 1, people=("RrRr",),
             change="added")
    fx.pr(101, "BbBb", AS_OF - timedelta(days=5), state="declined",
          closed=AS_OF - timedelta(days=4), tickets=("DEMO-101",))
    fx.pr(103, "CcCc", AS_OF - timedelta(days=3), tickets=("DEMO-103",))
    fx.event(103, "reviewer_changed", "CcCc", 2, people=("RrRr",),
             change="added")
    fx.pr(105, "DdDd", AS_OF - timedelta(days=2), state="declined",
          closed=AS_OF - timedelta(days=1), tickets=("DEMO-105",))
    # outside it: created long ago, even when the close is recent
    fx.pr(102, "EeEe", AS_OF - timedelta(days=60), state="merged",
          closed=AS_OF - timedelta(days=58), tickets=("DEMO-102",))
    fx.pr(104, "FfFf", AS_OF - timedelta(days=40), state="merged",
          closed=AS_OF - timedelta(days=2), tickets=("DEMO-104",))
    for number in (100, 101, 102, 104, 105):
        fx.event(number, "pr_merged" if number in (100, 102, 104)
                 else "pr_declined", "AaAa", 1)
    return fx


def duplicate_fixture() -> Fixture:
    """prd/98 A2/A3: a duplicate ticket, a Done-ticket PR and a zero-reviewer PR.

    * DEMO-1 — **two open PRs** (#21 approved by RrRr, #91 pending on RrRr):
      the duplicate the morning question is about;
    * DEMO-2 — its ticket is Done while PR #30 is still open (``merged_open``);
    * DEMO-3 — its only PR merged (``open_prs`` 0);
    * DEMO-4 — an open ticket with no PR at all.
    """
    fx = Fixture()
    fx.epic("DEMO-100")
    fx.pr(21, "AaAa", T0, tickets=("DEMO-1",))
    fx.review_comment(21, "RrRr", 2)
    fx.event(21, "pr_approved", "RrRr", 3)
    fx.pr(91, "BbBb", T0 + timedelta(days=1), tickets=("DEMO-1",))
    fx.event(91, "reviewer_changed", "BbBb", 1, people=("RrRr",),
             change="added")
    fx.story("DEMO-1", T0, epic="DEMO-100")
    fx.pr(30, "CcCc", T0 + timedelta(days=2), tickets=("DEMO-2",))
    fx.story("DEMO-2", T0 + timedelta(days=1), done=T0 + timedelta(days=2),
             epic="DEMO-100")
    fx.pr(40, "DdDd", T0 + timedelta(days=3), state="merged",
          closed=T0 + timedelta(days=4), tickets=("DEMO-3",))
    fx.story("DEMO-3", T0 + timedelta(days=3), done=T0 + timedelta(days=4),
             epic="DEMO-100")
    fx.story("DEMO-4", T0 + timedelta(days=5), epic="DEMO-100")
    # DEMO-50: a stacked PR naming ten tickets — the bounded map's counter-case
    fx.pr(50, "EeEe", T0, tickets=tuple(f"DEMO-{200 + i}" for i in range(10)))
    for index in range(10):
        fx.story(f"DEMO-{200 + index}", T0 + timedelta(days=6),
                 epic="DEMO-100")
    return fx


def segment_fixture() -> Fixture:
    """prd/98 A5: story rows can say which segment a story is in.

    * DEMO-500 — a completed story with every boundary in order (created,
      ready, sprint, in progress, PR open, reviewer added, first review,
      approval, merge, done): its current segment is ``merge_done``;
    * DEMO-501 — open, created and in progress, no PR: the current segment is
      censored (no right boundary), with hours to the snapshot and a note;
    * DEMO-502 — a STORY object with no created instant and no events: the
      segment fields are null and the note says why, never a guessed segment.
    """
    fx = Fixture()
    fx.epic("DEMO-100")
    created = T0
    opened = created + timedelta(hours=4)
    fx.pr(500, "AaAa", opened, state="merged",
          closed=created + timedelta(hours=8), tickets=("DEMO-500",))
    fx.event(500, "reviewer_changed", "AaAa", 1, people=("RrRr",),
             change="added")
    fx.review_comment(500, "RrRr", 2)
    fx.event(500, "pr_approved", "RrRr", 3)
    fx.story("DEMO-500", created, done=created + timedelta(hours=9),
             epic="DEMO-100",
             events=[
                 (created + timedelta(hours=1), "status_changed", "ready",
                  "AaAa"),
                 (created + timedelta(hours=3), "status_changed", "in_progress",
                  "AaAa"),
             ])
    fx.sprint_event("DEMO-500", 1, created + timedelta(hours=2))
    fx.story("DEMO-501", T0, epic="DEMO-100",
             events=[(T0 + timedelta(hours=1), "status_changed", "in_progress",
                      "AaAa")])
    fx.bare_story("DEMO-502")
    return fx


def wip_fixture() -> Fixture:
    """prd/98 A4: 30 people each holding one PR at the snapshot (point paging)."""
    fx = Fixture()
    for index in range(30):
        number = 600 + index
        fx.pr(number, "AaAa", T0, tickets=(f"DEMO-{number}",))
        fx.event(number, "reviewer_changed", "AaAa", 1,
                 people=(f"Pp{index:02d}",), change="added")
    return fx


def month_ramp_fixture() -> Fixture:
    """prd/103: a known within-month ramp, repeated in every month of Q1 2026.

    A folded axis exists to see a *recurring* shape that a day-by-day series
    hides. Every week of the month carries a PR, opened at 09:00 UTC with a
    review wait of ``100 - 3*(day-1)`` hours — high at the start of a month
    (days 1–5: 100…88 h), low at its end (days 25–31: 28…10 h) — so both
    ``monthday`` and ``monthweek`` show a monotone ramp. Because the same ramp
    repeats in January, February and March, ``monthday`` position 1 aggregates
    three observations (one per month) while a ``day`` series carries one point
    per date with no fold.

    A second repo, ``DEMO/aisle``, has one PR on the 1st and one on the 2nd of
    each month (wait 40 h): the ``group_by`` counter-case. Snapshot 2026-04-01
    12:00, so an explicit window over Q1 is whole and the 1st/31st day counts
    are the real ones (February 2026 has 28 days).
    """
    fx = Fixture(as_of=datetime(2026, 4, 1, 12, 0))
    number = 100
    for month in (1, 2, 3):
        for day in (*range(1, 6), *range(8, 11), *range(15, 18),
                    *range(22, 32)):
            try:
                opened = datetime(2026, month, day, 9, 0)
            except ValueError:
                continue  # February has no 29th-31st
            fx.pr(number, "AaAa", opened, tickets=(f"DEMO-{number}",))
            fx.review_comment(number, "RrRr", 100 - 3 * (day - 1))
            number += 1
        for day in (1, 2):
            opened = datetime(2026, month, day, 9, 0)
            fx.pr(number, "BbBb", opened, tickets=(f"DEMO-{number}",),
                  repo="DEMO/aisle")
            fx.review_comment(number, "RrRr", 40)
            number += 1
    return fx


def values_fixture() -> Fixture:
    """prd/96 describe.values (M7): 60 people and 61 sprints.

    The people all fit one page (~1 KB), so all 60 must travel — the old cap
    hid ten of them. The sprint list does not fit 3.6 KB, so it pages newest
    first; the **active** sprint is deliberately older than every closed one,
    proving "active first" is not just "newest start", and it has **no stored
    end** so ``values`` must return the snapshot as its band end.
    """
    fx = Fixture()
    for index in range(60):
        number = 200 + index
        opened = T0 + timedelta(days=index)
        fx.pr(number, f"Pp{index:02d}", opened, state="merged",
              closed=opened + timedelta(hours=2),
              tickets=(f"DEMO-{number}",))
    for index in range(60):
        start = T0 + timedelta(days=index)
        fx.sprint(f"SPRINT:DEMO#{300 + index}", start,
                  start + timedelta(days=14))
    fx.sprint("SPRINT:DEMO#400", T0 - timedelta(days=30), None,
              state="active")
    return fx


def compare_fixture() -> Fixture:
    """prd/96 S6: two closed_in cohorts, one per repo, plus an annotation.

    ``cycle`` (a PR created → merged) is the compare metric; the server's
    compare default is the ``closed_in`` window kind. The left window
    (2026-01-14 → 2026-01-25) merges two DEMO/old PRs; the right window
    (2026-01-25 → 2026-02-05) merges three DEMO/widget PRs, so a grouped
    delta has a missing side on each row (null, never zero). The annotation
    sits nine days before the snapshot, so both annotation sides clip to nine
    days and carry the caveat.
    """
    fx = Fixture()
    # left window: 48 h and 72 h cycles in DEMO/old
    fx.pr(1, "AaAa", datetime(2026, 1, 16, 9, 0), state="merged",
          closed=datetime(2026, 1, 18, 9, 0), tickets=("DEMO-1",),
          repo="DEMO/old")
    fx.pr(2, "AaAa", datetime(2026, 1, 18, 9, 0), state="merged",
          closed=datetime(2026, 1, 21, 9, 0), tickets=("DEMO-2",),
          repo="DEMO/old")
    # right window: 24 h cycles in DEMO/widget
    for number, created in ((3, datetime(2026, 1, 29, 9, 0)),
                            (4, datetime(2026, 1, 31, 9, 0)),
                            (5, datetime(2026, 2, 1, 9, 0))):
        fx.pr(number, "BbBb", created, state="merged",
              closed=created + timedelta(hours=24),
              tickets=(f"DEMO-{number}",), repo="DEMO/widget")
    # annotation sides (split 2026-02-20, snapshot 2026-03-01 → nine days)
    fx.pr(6, "CcCc", datetime(2026, 2, 12, 9, 0), state="merged",
          closed=datetime(2026, 2, 14, 9, 0), tickets=("DEMO-6",))
    fx.pr(7, "CcCc", datetime(2026, 2, 24, 9, 0), state="merged",
          closed=datetime(2026, 2, 26, 9, 0), tickets=("DEMO-7",))
    # two old cycles, for an explicit created+completed window that is mature
    # (the window ends more than one p85 before the snapshot)
    for number, created in ((8, datetime(2025, 11, 2, 9, 0)),
                            (9, datetime(2025, 11, 4, 9, 0))):
        fx.pr(number, "DdDd", created, state="merged",
              closed=created + timedelta(hours=48),
              tickets=(f"DEMO-{number}",))
    fx.annotation("review_sla", "2026-02-20", value=4)
    return fx
