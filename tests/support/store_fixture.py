"""A synthetic store fixture: stories, a sprint and PRs (no randomness).

Moved out of the deleted `test_analysis_cache.py` (the per-store bundle cache it
tested no longer exists). Every Rust parity test and the API fixtures build
their store here.
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta
from pathlib import Path

from ingest.store import connect, ensure_schema, write_events, write_objects, write_run


REPO = "DEL/web"
T0 = datetime(2026, 1, 5, 9, 0)          # a Monday
AS_OF = datetime(2026, 2, 1, 12, 0)
KEYS = ("DEL-167", "DEL-176", "DEL-181", "DEL-190", "DEL-201")


# --------------------------------------------------------------------------- #
# a synthetic store with several stories (no fixture generator, no randomness)
# --------------------------------------------------------------------------- #
class Fixture:
    """The minimum a store needs for both halves: stories, a sprint, two PRs."""

    def __init__(self, keys: tuple[str, ...] = KEYS, as_of: datetime = AS_OF):
        self.keys = keys
        self.as_of = as_of
        self.events: list[dict] = []
        self.relations: list[tuple[str, str, str]] = []
        self.objects: list[dict] = []
        self.opened: dict[int, datetime] = {}
        self._count = 0

    def object(self, object_type: str, object_id: str, **kwargs) -> None:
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

    def story(self, key: str, offset_hours: int, points: int | None = 3) -> None:
        created = T0 + timedelta(hours=offset_hours)
        self.object(
            "STORY", f"STORY:{key}", ticket_keys=[key], actor="AaAa", state="done",
            created_at=created, closed_at=created + timedelta(hours=90),
            attributes={
                "summary_class": "feature",
                "epic_key": "DEL-1",
                **({"points": points} if points is not None else {}),
            },
        )
        self.event(key, created, "created")
        if points is not None:
            self.event(key, created + timedelta(hours=10), "pointed", points=points)
        self.event(key, created + timedelta(hours=20), "sprint_added",
                   objects=[f"STORY:{key}", "SPRINT:DEL#1"], sprint_id=1)
        self.event(key, created + timedelta(hours=30), "status_changed",
                   **{"from_status": "backlog", "to_status": "in_progress"})
        self.event(key, created + timedelta(hours=90), "status_changed",
                   **{"from_status": "in_progress", "to_status": "done"})

    def pr(self, number: int, opened: datetime, tickets: tuple[str, ...],
           closed: datetime) -> None:
        self.opened[number] = opened
        self.object(
            "PR", f"PR:{REPO}#{number}", repo=REPO, pr_id=number,
            ticket_keys=list(tickets), actor="AaAa", state="merged",
            created_at=opened, closed_at=closed, head_commit="a" * 40,
        )
        for hours, activity, actor in (
            (0, "pr_opened", "AaAa"),
            (10, "comment_added", "RrRr"),
            (20, "pr_pushed", "AaAa"),
            (30, "pr_approved", "RrRr"),
            (40, "pr_merged", "RrRr"),
        ):
            self._count += 1
            event_key = f"{REPO}#{number}:{self._count}"
            self.events.append({
                "event_key": event_key,
                "ts": opened + timedelta(hours=hours),
                "activity": activity,
                "actor": actor,
                "repo": REPO,
                "pr_id": number,
                "attributes": {"push_class": "content"} if activity == "pr_pushed" else {},
                "classifier_version": "deterministic-v1",
                "content_hash": hashlib.blake2b(event_key.encode(), digest_size=8).hexdigest(),
                "as_of": self.as_of,
            })
            self.relations.append((event_key, "PR", f"PR:{REPO}#{number}"))
            for ticket in tickets:
                self.relations.append((event_key, "TICKET", f"TICKET:{ticket}"))

    def run(self, run_id: str = "fixture-analysis-cache") -> dict:
        return {
            "run_id": run_id,
            "source": "fixture",
            "as_of": self.as_of,
            "source_watermark": self.as_of,
            "classifier_version": "deterministic-v1",
            "prs_seen": len(self.opened),
            "prs_kept": len(self.opened),
            "prs_dropped": 0,
            "events_written": len(self.events),
            "events_skipped": 0,
            "issues_seen": len(self.keys),
            "issues_kept": len(self.keys),
            "issues_skipped": 0,
        }

    def write(self, path: Path) -> Path:
        con = connect(path)
        try:
            ensure_schema(con)
            write_events(con, self.events, self.relations)
            write_objects(con, self.objects)
            write_run(con, self.run())
        finally:
            con.close()
        return path


def build_store(path: Path, keys: tuple[str, ...] = KEYS) -> Path:
    """``keys`` stories in one sprint, with a merged PR for the first two."""
    fx = Fixture(keys)
    fx.object("SPRINT", "SPRINT:DEL#1", state="closed", created_at=T0,
              closed_at=T0 + timedelta(days=14), attributes={"end_date": "2026-01-19"})
    for offset, key in enumerate(keys):
        fx.story(key, offset * 2)
    for number, key in ((52, keys[0]), (53, keys[1] if len(keys) > 1 else keys[0])):
        opened = T0 + timedelta(hours=40)
        fx.pr(number, opened, (key,), opened + timedelta(hours=40))
    return fx.write(path)


