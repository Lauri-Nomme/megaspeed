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







# --------------------------------------------------------------------------- #
# 1. waiting-time decomposition (prd/21 §1)
# --------------------------------------------------------------------------- #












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






# --------------------------------------------------------------------------- #
# prd/40: the ticket view's review_rounds is the documented definition
# --------------------------------------------------------------------------- #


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


    def base(self) -> Fixture:
        fx = Fixture()
        fx.person(self.BOT, "bot")
        fx.story("ENG-1", T0, state="open")
        fx.pr(1, "AaAa", T0 + timedelta(hours=10), state="open")
        return fx










if __name__ == "__main__":
    unittest.main()
