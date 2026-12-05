"""A hand-written store for the query-layer tests (no fixture generator).

Same shape as ``tests/test_rules.py``'s fixture: explicit PRs, events, threads
and stories, so every expected number can be recomputed by hand. PRD/96 tests
use ``DEMO/widget`` and ``DEMO-…`` keys — never a production identifier.
"""

from __future__ import annotations

import hashlib
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

from analysis import ballcourt, jira
from ingest.store import connect, ensure_schema, write_events, write_objects, write_run

REPO = "DEMO/widget"
T0 = datetime(2026, 1, 5, 9, 0)
AS_OF = datetime(2026, 3, 1, 12, 0)


class Fixture:
    def __init__(self, as_of: datetime = AS_OF):
        self.as_of = as_of
        self.events: list[dict] = []
        self.objects: list[dict] = []
        self.relations: list[tuple[str, str, str]] = []
        self.opened: dict[int, datetime] = {}
        self.repo_for: dict[int, str] = {}
        self._count = 0

    # -- PRs ---------------------------------------------------------------- #
    def pr(self, number: int, author: str, opened: datetime = T0, *,
           state: str = "open", closed: datetime | None = None,
           tickets: tuple[str, ...] = ("DEMO-1",), repo: str = REPO) -> "Fixture":
        self.opened[number] = opened
        self.repo_for[number] = repo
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
            "attributes": {},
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
              sprint: str | None = None) -> "Fixture":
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
            "attributes": {"points": points, "epic_key": epic},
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

    # -- materialise / load ------------------------------------------------- #
    def write(self, path: Path) -> Path:
        con = connect(path)
        try:
            ensure_schema(con)
            write_events(con, self.events, self.relations)
            write_objects(con, self.objects)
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
            court = ballcourt.load(con)
            data = jira.load(con, court)
            return court, data
        finally:
            con.close()


def temp_store(fixture: Fixture):
    """A TemporaryDirectory + written store, for a pytest/unittest fixture."""
    tmp = tempfile.TemporaryDirectory()
    path = Path(tmp.name) / "demo.duckdb"
    fixture.write(path)
    return tmp, path
