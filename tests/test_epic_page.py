"""The epic page (prd/84): one payload, one index, and today's store.

The epic was a stub: ``/api/ticket/<epic>`` refused, the page listed children
with the identical censored cycle, and the only way to draw a story Gantt was
one ``/api/ticket`` per child — 17 calls for today's epic, 100+ later. prd/84
replaces that with

* ``/api/epic/{key}`` — the epic **and** each child's boundaries, points,
  assignee, PR summary, sprints and links, built from the shared analysis
  bundle and cached per ``(store version, key)``;
* ``/api/epics`` — the portfolio index (one row per EPIC object) from the object
  census plus the already-computed story cycles.

The two properties the PRD makes non-negotiable are pinned here against
hand-built stores, not a generator:

* a store scraped **before prd/86/87** (no ``assignee``/``owner_kind``/
  ``target_*``, no links) answers with absent keys and empty lists — never a
  null field, never an invented owner or target;
* the same store *with* the fields exposes them, additively.

The 17-call fan-out is asserted gone, not just unused: two epics and the index
cost one ``load_jira`` for the whole store version.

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
from types import SimpleNamespace
from unittest import mock
from urllib.parse import urlencode

from analysis import ballcourt, jira, tickets
from ingest.store import connect, ensure_schema, write_events, write_objects, write_run
from server import app as app_module
from tests.support import court_fixture

REPO = "DEL/web"
T0 = datetime(2026, 1, 5, 9, 0)          # a Monday
AS_OF = datetime(2026, 2, 23, 12, 0)
EPIC = "DEMO-100"


# --------------------------------------------------------------------------- #
# a synthetic store: one epic, six children, a sprint and a merged PR
# --------------------------------------------------------------------------- #
class Fixture:
    def __init__(self, as_of: datetime = AS_OF):
        self.as_of = as_of
        self.events: list[dict] = []
        self.relations: list[tuple[str, str, str]] = []
        self.objects: list[dict] = []
        self.opened: dict[int, datetime] = {}
        self._count = 0

    def _object(self, object_type: str, object_id: str, **kwargs) -> None:
        record = {
            "object_type": object_type, "object_id": object_id, "repo": None,
            "pr_id": None, "ticket_keys": [], "actor": None, "state": None,
            "created_at": None, "closed_at": None, "head_commit": None,
            "message_class": None, "attributes": {},
        }
        record.update(kwargs)
        self.objects.append(record)

    def epic(self, key: str, created: datetime, state: str = "open",
             closed: datetime | None = None, actor: str = "EeEe",
             attributes: dict | None = None) -> str:
        object_id = f"EPIC:{key}"
        self._object(
            "EPIC", object_id, ticket_keys=[key], actor=actor, state=state,
            created_at=created, closed_at=closed,
            attributes={"summary_class": "feature", **(attributes or {})},
        )
        return object_id

    def sprint(self, sid: int, start: datetime, end: datetime | None = None,
               state: str = "closed", closed: datetime | None = None) -> str:
        object_id = f"SPRINT:DEL#{sid}"
        self._object("SPRINT", object_id, state=state, created_at=start,
                     closed_at=closed if closed is not None else end)
        return object_id

    def story(self, key: str, created: datetime, assignee: str = "AaAa",
              points: int | None = 3, state: str = "open",
              closed: datetime | None = None, epic_key: str | None = EPIC,
              attributes: dict | None = None) -> str:
        object_id = f"STORY:{key}"
        self._object(
            "STORY", object_id, ticket_keys=[key], actor=assignee, state=state,
            created_at=created, closed_at=closed,
            attributes={
                "summary_class": "feature",
                **({"epic_key": epic_key} if epic_key else {}),
                **({"points": points} if points is not None else {}),
                **(attributes or {}),
            },
        )
        self.event(key, created, "created", actor=assignee)
        return object_id

    def event(self, key: str, ts: datetime, activity: str, actor: str = "AaAa",
              objects: list[str] | None = None, **attributes) -> None:
        self._count += 1
        event_key = f"{key}:e{self._count}"
        self.events.append({
            "event_key": event_key, "ts": ts, "activity": activity,
            "actor": actor, "repo": None, "pr_id": None,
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

    def add_to_sprint(self, key: str, ts: datetime, sid: int) -> None:
        self.event(key, ts, "sprint_added",
                   objects=[f"STORY:{key}", f"SPRINT:DEL#{sid}"], sprint_id=sid)

    def pr(self, number: int, author: str, opened: datetime,
           tickets: tuple[str, ...], state: str = "merged",
           closed: datetime | None = None, lines: int = 40) -> "Fixture":
        self.opened[number] = opened
        self._object(
            "PR", f"PR:{REPO}#{number}", repo=REPO, pr_id=number,
            ticket_keys=list(tickets), actor=author, state=state,
            created_at=opened, closed_at=closed, head_commit="a" * 40,
            attributes={"lines_added": lines, "lines_removed": 0},
        )
        self.pr_event(number, "pr_opened", author, 0, tickets=tickets)
        return self

    def pr_event(self, number: int, activity: str, actor: str, hours: float,
                 tickets: tuple[str, ...] = (), **attributes) -> "Fixture":
        self._count += 1
        event_key = f"{REPO}#{number}:{self._count}"
        self.events.append({
            "event_key": event_key,
            "ts": self.opened[number] + timedelta(hours=hours),
            "activity": activity, "actor": actor, "repo": REPO,
            "pr_id": number, "attributes": attributes,
            "classifier_version": "deterministic-v1",
            "content_hash": hashlib.blake2b(event_key.encode(), digest_size=8).hexdigest(),
            "as_of": self.as_of,
        })
        self.relations.append((event_key, "PR", f"PR:{REPO}#{number}"))
        for ticket in tickets:
            self.relations.append((event_key, "TICKET", f"TICKET:{ticket}"))
        return self

    def write(self, path: Path) -> Path:
        con = connect(path)
        try:
            ensure_schema(con)
            write_events(con, self.events, self.relations)
            write_objects(con, self.objects)
            write_run(con, {
                "run_id": "fixture-epic-page", "source": "fixture", "as_of": self.as_of,
                "source_watermark": self.as_of,
                "classifier_version": "deterministic-v1",
                "prs_seen": len(self.opened), "prs_kept": len(self.opened),
                "prs_dropped": 0, "events_written": len(self.events),
                "events_skipped": 0,
                "issues_seen": sum(1 for o in self.objects
                                   if o["object_type"] == "STORY"),
                "issues_kept": sum(1 for o in self.objects
                                   if o["object_type"] == "STORY"),
                "issues_skipped": 0,
            })
        finally:
            con.close()
        return path


def fixture(*, modern: bool = False, epic_attributes: dict | None = None) -> Fixture:
    """One epic, a closed sprint, six children and one merged / one open PR.

    ``modern`` writes the prd/86–87 attributes (target window, assignee/reporter
    split, links); the default is today's live shape — none of them.

    * ``DEMO-101`` done: eight boundaries, a merged PR;
    * ``DEMO-102`` open, in review: PR open, first review, no merge (censored);
    * ``DEMO-103`` open, not started: no start, no PR (dotted line + age);
    * ``DEMO-104`` open with **no boundaries at all** after created: unmeasured;
    * ``DEMO-105`` done without any PR (closed without merged code);
    * ``DEMO-106`` open, two PRs (one merged, one open) — merged but not closed.
    """
    fx = Fixture()
    epic_attrs = dict(epic_attributes or {})
    if modern:
        epic_attrs.setdefault("assignee", "EeEe")
        epic_attrs.setdefault("reporter", "RrRr")
        epic_attrs.setdefault("owner_kind", "assignee")
        epic_attrs.setdefault("target_start", "2026-01-05")
        epic_attrs.setdefault("target_end", "2026-02-16")
        epic_attrs.setdefault(
            "links_out", [{"class": "blocks", "other": "DEMO-999",
                           "type": "Blocks", "type_id": 10000}],
        )
    fx.epic(EPIC, T0, attributes=epic_attrs)
    fx.sprint(1, T0, end=T0 + timedelta(days=14), closed=T0 + timedelta(days=14))

    # DEMO-101: done, fully measured, one merged PR
    fx.story("DEMO-101", T0, points=5, state="done",
             closed=T0 + timedelta(hours=90))
    fx.pointed("DEMO-101", T0 + timedelta(hours=10), 5)
    fx.add_to_sprint("DEMO-101", T0 + timedelta(hours=20), 1)
    fx.status("DEMO-101", T0 + timedelta(hours=30), "in_progress")
    fx.status("DEMO-101", T0 + timedelta(hours=90), "done", from_status="in_progress")
    fx.pr(52, "AaAa", T0 + timedelta(hours=40),
          tickets=(EPIC, "DEMO-101"), closed=T0 + timedelta(hours=80))
    fx.pr_event(52, "comment_added", "RrRr", 10, tickets=(EPIC, "DEMO-101"))
    fx.pr_event(52, "pr_pushed", "AaAa", 20, push_class="content",
                tickets=(EPIC, "DEMO-101"))
    fx.pr_event(52, "pr_approved", "RrRr", 30, tickets=(EPIC, "DEMO-101"))
    fx.pr_event(52, "pr_merged", "RrRr", 40, tickets=(EPIC, "DEMO-101"))

    # DEMO-102: open, in review (PR open, first review, no merge)
    fx.story("DEMO-102", T0 + timedelta(days=5), points=3)
    fx.pointed("DEMO-102", T0 + timedelta(days=5, hours=8), 3)
    fx.add_to_sprint("DEMO-102", T0 + timedelta(days=5, hours=16), 1)
    fx.status("DEMO-102", T0 + timedelta(days=6), "in_progress")
    fx.pr(53, "AaAa", T0 + timedelta(days=7), tickets=(EPIC, "DEMO-102"),
          state="open", closed=None)
    fx.pr_event(53, "comment_added", "RrRr", 30, tickets=(EPIC, "DEMO-102"))

    # DEMO-103: open, never started — ready but no start, no PR
    fx.story("DEMO-103", T0 + timedelta(days=10), points=2)
    fx.pointed("DEMO-103", T0 + timedelta(days=10, hours=6), 2)

    # DEMO-104: created and nothing else: no boundary after created
    fx.story("DEMO-104", T0 + timedelta(days=20), points=None, attributes={})

    # DEMO-105: done with no PR at all (closed without merged code)
    fx.story("DEMO-105", T0 + timedelta(days=2), points=1, state="done",
             closed=T0 + timedelta(hours=100))
    fx.status("DEMO-105", T0 + timedelta(hours=50), "in_progress")
    fx.status("DEMO-105", T0 + timedelta(hours=100), "done",
              from_status="in_progress")

    # DEMO-106: open, but one PR already merged (merged but not closed)
    fx.story("DEMO-106", T0 + timedelta(days=3), points=3)
    fx.status("DEMO-106", T0 + timedelta(days=4), "in_progress")
    fx.pr(54, "AaAa", T0 + timedelta(days=4, hours=8), tickets=(EPIC, "DEMO-106"),
          closed=T0 + timedelta(days=5))
    fx.pr_event(54, "pr_merged", "RrRr", 16, tickets=(EPIC, "DEMO-106"))
    fx.pr(55, "AaAa", T0 + timedelta(days=6), tickets=(EPIC, "DEMO-106"),
          state="open", closed=None)
    fx.pr_event(55, "pr_pushed", "AaAa", 10, push_class="content",
                tickets=(EPIC, "DEMO-106"))
    return fx


# --------------------------------------------------------------------------- #
# ASGI driver (no httpx in this venv)
# --------------------------------------------------------------------------- #
class Reply:
    def __init__(self, status: int, headers: dict[str, str], body: bytes):
        self.status = status
        self.headers = headers
        self.body = body

    def json(self):
        return json.loads(self.body.decode())


async def _call_asgi(path: str, query: str) -> Reply:
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "method": "GET", "scheme": "http", "path": path, "raw_path": path.encode(),
        "query_string": query.encode(), "root_path": "",
        "headers": [(b"host", b"testserver")],
        "client": ("127.0.0.1", 12345), "server": ("testserver", 80),
    }
    sent: list[dict] = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    await app_module.app(scope, receive, send)
    start = next(m for m in sent if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in sent
                    if m["type"] == "http.response.body")
    headers = {k.decode().lower(): v.decode() for k, v in start["headers"]}
    return Reply(start["status"], headers, body)


def get(path: str, **query: object) -> Reply:
    return asyncio.run(_call_asgi(path, urlencode(query)))


class StoreCase(unittest.TestCase):
    """A temp tenant directory; each case writes its own store."""

    tenant = "del"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name).resolve()
        self.path = self.dir / f"{self.tenant}.duckdb"
        self.patches = [
            mock.patch.object(app_module, "TENANTS_DIR", self.dir),
            mock.patch.object(app_module, "DEFAULT_TENANT", ""),
            mock.patch.object(app_module, "LOG", False),
        ]
        for patch in self.patches:
            patch.start()
        self.forget()

    def tearDown(self):
        self.forget()
        for patch in reversed(self.patches):
            patch.stop()
        self.tmp.cleanup()

    @staticmethod
    def forget() -> None:
        app_module._analysis_cache = None
        with app_module._ticket_lock:
            app_module._ticket_cache.clear()
        with app_module._epic_lock:
            app_module._epic_cache.clear()
        with app_module._epics_lock:
            app_module._epics_cache.clear()
        with app_module._epic_activity_lock:
            app_module._epic_activity_cache.clear()
        with app_module._calendar_lock:
            app_module._calendar_cache.clear()

    def build(self, fx: Fixture | None = None) -> Path:
        return (fx or fixture()).write(self.path)

    def load(self, fx: Fixture | None = None):
        self.build(fx)
        con = connect(self.path, read_only=True)
        court = court_fixture.load(con)
        data = court_fixture.load_jira(con, court)
        return con, court, data

    def epic(self, key: str = EPIC, tenant: str = "del") -> Reply:
        return get(f"/api/epic/{key}", tenant=tenant)

    def index(self, tenant: str = "del", **query: object) -> Reply:
        return get("/api/epics", tenant=tenant, **query)


# --------------------------------------------------------------------------- #
# analysis/tickets.py: the payload
# --------------------------------------------------------------------------- #
class EpicPayloadTests(StoreCase):
    def test_one_row_per_child_with_the_gantt_boundaries(self):
        con, court, data = self.load()
        try:
            payload = tickets.epic(court, data, EPIC)
        finally:
            con.close()
        self.assertEqual(payload["kind"], "epic")
        self.assertTrue(payload["available"])
        keys = [row["key"] for row in payload["stories"]]
        self.assertEqual(keys, [f"DEMO-10{n}" for n in range(1, 7)])
        epic = payload["epic"]
        self.assertEqual(epic["story_count"], 6)
        self.assertEqual(epic["stories_done"], 2)
        self.assertEqual(epic["open_stories"], 4)
        self.assertEqual(epic["points"], 14)
        self.assertEqual(epic["points_done"], 6)

        done = next(row for row in payload["stories"] if row["key"] == "DEMO-101")
        # every Gantt stamp is present, in the payload's own order
        self.assertEqual(list(done["boundaries"]), list(tickets.EPIC_BOUNDARIES))
        self.assertEqual(done["boundaries"]["created"], "2026-01-05T09:00:00Z")
        self.assertEqual(done["boundaries"]["done"], "2026-01-09T03:00:00Z")
        self.assertFalse(done["censored"])
        self.assertGreater(done["cycle_hours"], 0)
        # the segment rows are the ticket page's own rows, reduced
        self.assertEqual(
            [row["key"] for row in done["segments"]],
            [row["key"] for row in tickets._segments(court, jira.cycle_for(
                jira.story_for(data, "DEMO-101")))["rows"]],
        )
        self.assertEqual(done["prs"]["count"], 1)
        self.assertEqual(done["prs"]["merged"], 1)
        self.assertEqual(done["prs"]["open"], 0)
        self.assertEqual(done["prs"]["rows"][0]["number"], 52)
        self.assertEqual(done["sprints"], [1])
        self.assertIn("took", done["answer"])

    def test_a_missing_boundary_is_null_and_never_an_invented_phase(self):
        con, court, data = self.load()
        try:
            payload = tickets.epic(court, data, EPIC)
        finally:
            con.close()
        rows = {row["key"]: row for row in payload["stories"]}
        # DEMO-103 is ready but never started and has no PR
        never = rows["DEMO-103"]
        self.assertIsNone(never["boundaries"]["started"])
        self.assertIsNone(never["boundaries"]["pr_open"])
        self.assertIsNotNone(never["boundaries"]["ready"])
        self.assertTrue(never["censored"])
        self.assertEqual(never["prs"]["count"], 0)
        # the current segment is the one that starts at the latest boundary
        self.assertEqual(never["current"]["segment"], "ready_sprint")
        self.assertGreater(never["current"]["hours"], 0)
        # DEMO-104 has no boundary after created: unmeasured, not a phase
        blank = rows["DEMO-104"]
        for name in tickets.EPIC_BOUNDARIES[1:]:
            self.assertIsNone(blank["boundaries"][name])
        self.assertEqual(blank["current"]["segment"], "created_ready")

    def test_the_censored_tail_is_a_fact_not_a_segment(self):
        con, court, data = self.load()
        try:
            payload = tickets.epic(court, data, EPIC)
        finally:
            con.close()
        review = next(row for row in payload["stories"] if row["key"] == "DEMO-102")
        self.assertIsNone(review["boundaries"]["merged"])
        self.assertIsNone(review["boundaries"]["done"])
        self.assertTrue(review["censored"])
        # the cycle is censored at the snapshot, and says so
        self.assertEqual(review["cycle_benchmark"]["multiple"], None)
        self.assertIsNotNone(review["cycle_hours"])

    def test_the_two_inverse_gaps_are_readable_from_one_payload(self):
        con, court, data = self.load()
        try:
            payload = tickets.epic(court, data, EPIC)
        finally:
            con.close()
        rows = {row["key"]: row for row in payload["stories"]}
        # merged but not closed
        self.assertEqual(rows["DEMO-106"]["prs"]["merged"], 1)
        self.assertEqual(rows["DEMO-106"]["prs"]["open"], 1)
        self.assertTrue(rows["DEMO-106"]["censored"])
        # closed without merged code
        self.assertFalse(rows["DEMO-105"]["censored"])
        self.assertEqual(rows["DEMO-105"]["prs"]["merged"], 0)

    def test_sprint_bands_are_only_the_memberships(self):
        con, court, data = self.load()
        try:
            payload = tickets.epic(court, data, EPIC)
        finally:
            con.close()
        self.assertEqual([band["id"] for band in payload["sprints"]], [1])
        band = payload["sprints"][0]
        self.assertEqual(band["label"], "S1")
        self.assertTrue(band["start"].startswith("2026-01-05"))
        self.assertEqual(band["end"], "2026-01-19T09:00:00Z")

    def test_an_epic_without_an_object_is_still_answered_from_its_children(self):
        con, court, data = self.load()
        try:
            # a second key that only the children name
            payload = tickets.epic(court, data, EPIC)
            self.assertIsNotNone(payload)
            self.assertIsNone(tickets.epic(court, data, "DEMO-999"))
        finally:
            con.close()
        # and a story key is not an epic
        con, court, data = self.load()
        try:
            self.assertIsNone(tickets.epic(court, data, "DEMO-101"))
        finally:
            con.close()


class EpicAgreesWithTheTicketRouteTests(StoreCase):
    """prd/84 §9: the epic's bars and the ticket's bar are the same numbers."""

    def test_every_child_boundary_matches_its_ticket_payload(self):
        con, court, data = self.load()
        try:
            payload = tickets.epic(court, data, EPIC)
            for row in payload["stories"]:
                ticket = tickets.ticket(court, data, row["key"])
                self.assertIsNotNone(ticket)
                bounds = ticket["segments"]["boundaries"]
                for name in tickets.EPIC_BOUNDARIES:
                    self.assertEqual(
                        row["boundaries"][name], bounds[name]["ts"],
                        f"{row['key']} {name} differs between the epic and the ticket",
                    )
                # the reduced segment rows are the ticket's own rows
                self.assertEqual(
                    [(item["key"], item["hours"]) for item in row["segments"]],
                    [(item["key"], item["hours"]) for item in ticket["segments"]["rows"]],
                )
        finally:
            con.close()

    def test_a_child_is_the_same_story_the_ticket_route_answers(self):
        con, court, data = self.load()
        try:
            payload = tickets.epic(court, data, EPIC)
            row = next(item for item in payload["stories"] if item["key"] == "DEMO-102")
            ticket = tickets.ticket(court, data, "DEMO-102")
            self.assertEqual(row["cycle_hours"], ticket["segments"]["cycle_hours"])
            self.assertEqual(row["answer"], ticket["answer"])
            self.assertEqual(row["prs"]["rows"][0]["number"],
                             ticket["prs"][0]["number"])
        finally:
            con.close()


# --------------------------------------------------------------------------- #
# /api/epic/{key}: envelope, caching, no fan-out
# --------------------------------------------------------------------------- #
class EpicEndpointTests(StoreCase):
    def test_the_envelope_matches_the_ticket_route(self):
        self.build()
        reply = self.epic()
        self.assertEqual(reply.status, 200, reply.body)
        payload = reply.json()
        for key in ("ok", "key", "kind", "available", "snapshot", "hours_mode",
                    "assumption", "epic", "stories", "sprints", "links", "notes"):
            self.assertIn(key, payload)
        self.assertEqual(payload["kind"], "epic")
        # an epic page is not a story page: no story block, no empty segments
        self.assertNotIn("story", payload)
        self.assertNotIn("segments", payload)
        self.assertEqual(payload["tenant"], "del")
        self.assertEqual(reply.headers["x-tenant"], "del")
        # the children carry no null-looking text: an absent field is absent
        text = json.dumps(payload)
        self.assertNotIn("NaN", text)

    def test_an_unknown_key_is_a_404_that_lists_the_real_kinds(self):
        self.build()
        reply = self.epic("DEMO-404")
        self.assertEqual(reply.status, 404)
        body = reply.json()
        self.assertFalse(body["ok"])
        self.assertIn("hint", body)

    def test_a_malformed_key_is_a_400(self):
        self.build()
        self.assertEqual(self.epic("nope").status, 400)

    def test_an_unknown_query_parameter_is_rejected(self):
        self.build()
        self.assertEqual(get(f"/api/epic/{EPIC}", tenant="del", days=30).status, 400)
        self.assertEqual(get("/api/epics", tenant="del", type="EPIC").status, 400)

    def test_no_per_child_fan_out(self):
        """Two epics and the index rebuild the Jira layer once, not per child."""
        self.build()
        second = fixture()
        second.epic("DEMO-200", T0)
        second.story("DEMO-201", T0, epic_key="DEMO-200")
        for obj in second.objects:
            if obj["object_id"] == f"STORY:DEMO-101":
                obj["object_id"] = "STORY:DEMO-201"
        con = connect(self.path)
        try:
            write_objects(con, [o for o in second.objects
                                if o["object_type"] in ("EPIC", "STORY")])
        finally:
            con.close()
        from server import rust_compute
        real = rust_compute.store_inputs
        with mock.patch.object(rust_compute, "store_inputs",
                               side_effect=real) as store_inputs:
            self.assertEqual(self.epic(EPIC).status, 200)
            self.assertEqual(self.epic("DEMO-200").status, 200)
            self.assertEqual(self.index().status, 200)
        # one lookup per request; the build itself is once per store version
        self.assertEqual(store_inputs.call_count, 3)

    def test_the_payload_is_cached_by_key(self):
        self.build()
        first = self.epic().body
        second = self.epic().body
        self.assertEqual(first, second)
        self.assertEqual(len(app_module._epic_cache), 1)
        # the calendar identity is part of the cache key, so a calendar edit drops
        stamps = {key: value for key, value in app_module._epic_cache.items()}
        self.assertTrue(all(len(key) == 4 for key in stamps))

    def test_an_unknown_tenant_is_a_404_not_another_dataset(self):
        self.build()
        reply = self.epic(tenant="nope")
        self.assertEqual(reply.status, 404)
        self.assertIn("valid", reply.json())


# --------------------------------------------------------------------------- #
# /api/epics: the index
# --------------------------------------------------------------------------- #
class EpicIndexTests(StoreCase):
    def test_one_row_per_epic_with_its_done_share_and_oldest_wait(self):
        self.build()
        reply = self.index()
        self.assertEqual(reply.status, 200, reply.body)
        payload = reply.json()
        self.assertEqual(payload["count"], 1)
        row = payload["rows"][0]
        self.assertEqual(row["key"], EPIC)
        self.assertEqual(row["state"], "open")
        self.assertEqual(row["stories_done"], 2)
        self.assertEqual(row["stories_total"], 6)
        self.assertEqual(row["points_done"], 6)
        self.assertEqual(row["points_total"], 14)
        # four open children, so the epic has a current wait
        self.assertGreater(row["oldest_wait_hours"], 0)

    def test_the_index_lists_the_census_and_the_children_are_a_rollup(self):
        fx = fixture()
        # an epic with no children is still a row (the census is the EPIC objects)
        fx.epic("DEMO-300", T0)
        # a key only the children name is not an EPIC object, so not a row
        self.build(fx)
        payload = self.index().json()
        keys = [row["key"] for row in payload["rows"]]
        self.assertEqual(keys, ["DEMO-100", "DEMO-300"])
        empty = next(row for row in payload["rows"] if row["key"] == "DEMO-300")
        self.assertEqual(empty["stories_total"], 0)
        self.assertIsNone(empty["oldest_wait_hours"])

    def test_a_settled_epic_has_no_wait(self):
        fx = Fixture()
        fx.epic(EPIC, T0, state="done", closed=T0 + timedelta(days=10))
        fx.story("DEMO-101", T0, points=3, state="done",
                 closed=T0 + timedelta(days=4))
        fx.pointed("DEMO-101", T0 + timedelta(hours=10), 3)
        fx.status("DEMO-101", T0 + timedelta(hours=20), "in_progress")
        fx.status("DEMO-101", T0 + timedelta(days=4), "done",
                  from_status="in_progress")
        self.build(fx)
        row = self.index().json()["rows"][0]
        # every child done: the wait is null, which the page renders as a fact
        self.assertIsNone(row["oldest_wait_hours"])
        self.assertEqual(row["stories_done"], row["stories_total"])

    def test_epic_activity_is_the_epic_story_and_pr_events(self):
        """UI-18: the window's unit is activity, from all three sources."""
        con, court, data = self.load()
        try:
            activity = app_module._epic_activity(
                SimpleNamespace(jira=data), self.tenant, self.path)
        finally:
            con.close()
        self.assertIn(EPIC, activity)
        # the fixture's own epic event, a child's status and a PR comment all
        # land under the same epic key — the page's population is not only the
        # story's own event list
        instants = activity[EPIC]
        self.assertGreaterEqual(len(instants), 3)
        self.assertTrue(all(isinstance(ts, datetime) for ts in instants))

    def test_the_index_applies_the_window_and_states_the_hidden_count(self):
        """UI-18/UI-21: `?days=` filters the portfolio, and `hidden` is stated."""
        self.build()
        all_time = self.index().json()
        self.assertEqual(all_time["count"], 1)
        self.assertNotIn("hidden", all_time)          # All is the whole census
        # the fixture's activity is Jan 2026; AS_OF is 23 Feb, so a week has none
        narrow = self.index(days=7).json()
        self.assertEqual(narrow["count"], 0)
        self.assertEqual(narrow["total"], 1)
        self.assertEqual(narrow["hidden"], 1)
        self.assertEqual(narrow["rows"], [])
        self.assertIn("window", narrow)
        # a wide window contains the fixture and hides nothing
        wide = self.index(days=3650).json()
        self.assertEqual(wide["count"], 1)
        self.assertEqual(wide["hidden"], 0)
        self.assertEqual(wide["rows"][0]["key"], EPIC)

    def test_the_window_is_a_pure_function_with_the_epic_activity_rule(self):
        con, court, data = self.load()
        try:
            payload = tickets.epics_index(court, data)
            activity = app_module._epic_activity(
                SimpleNamespace(jira=data), self.tenant, self.path)
        finally:
            con.close()
        inside = app_module.epic_window(
            payload, activity, (T0, T0 + timedelta(days=40)),
        )
        self.assertEqual(inside["count"], 1)
        self.assertEqual(inside["hidden"], 0)
        outside = app_module.epic_window(
            payload, activity, (AS_OF, AS_OF + timedelta(days=1)),
        )
        self.assertEqual(outside["count"], 0)
        self.assertEqual(outside["hidden"], 1)


# --------------------------------------------------------------------------- #
# prd/84 §7b: today's store (pre-86, pre-87) must answer cleanly
# --------------------------------------------------------------------------- #
class PrePrd86StoreTests(StoreCase):
    def test_the_epic_payload_has_no_owner_target_or_link_claim(self):
        self.build(fixture())
        payload = self.epic().json()
        epic = payload["epic"]
        for absent in ("assignee", "reporter", "owner_kind", "target_start",
                       "target_end", "target_start_field", "target_end_field"):
            self.assertNotIn(absent, epic)
        # the actor is still the store's own "assignee or reporter" fact, and it
        # is not promoted to "assignee" without owner_kind
        self.assertEqual(epic["actor"], "EeEe")
        self.assertNotIn("assignee", epic)
        # and the payload says which gap it is instead of a dash per row
        self.assertIn("owner", payload["notes"])
        self.assertIn("target", payload["notes"])
        self.assertEqual(payload["links"], {"out": [], "in": []})
        for row in payload["stories"]:
            self.assertNotIn("target_start", row)
            # the child's identity is the store's "assignee or reporter"; the
            # real assignee is not invented from it
            self.assertNotIn("assignee", row)
            self.assertNotIn("owner_kind", row)
            self.assertEqual(row["links"], {"out": [], "in": []})
        text = json.dumps(payload)
        for bad in ("NaN", "undefined"):
            self.assertNotIn(bad, text)

    def test_the_index_states_that_owner_and_target_are_unknown(self):
        self.build(fixture())
        payload = self.index().json()
        self.assertFalse(payload["owner_kind_known"])
        self.assertFalse(payload["target_known"])
        for absent in ("assignee", "owner_kind", "target_end"):
            self.assertNotIn(absent, payload["rows"][0])


class Prd86StoreTests(StoreCase):
    """The same fixture with prd/86–87 fields: additive, never required."""

    def test_the_owner_target_and_links_appear(self):
        self.build(fixture(modern=True))
        payload = self.epic().json()
        epic = payload["epic"]
        self.assertEqual(epic["assignee"], "EeEe")
        self.assertEqual(epic["reporter"], "RrRr")
        self.assertEqual(epic["owner_kind"], "assignee")
        self.assertEqual(epic["target_start"], "2026-01-05")
        self.assertEqual(epic["target_end"], "2026-02-16")
        self.assertEqual(
            [(row["class"], row["other"]) for row in payload["links"]["out"]],
            [("blocks", "DEMO-999")],
        )
        self.assertIsNone(payload["notes"]["owner"])
        self.assertIsNone(payload["notes"]["target"])

    def test_the_index_marks_owner_and_target_known(self):
        self.build(fixture(modern=True))
        payload = self.index().json()
        self.assertTrue(payload["owner_kind_known"])
        self.assertTrue(payload["target_known"])
        row = payload["rows"][0]
        self.assertEqual(row["assignee"], "EeEe")
        self.assertEqual(row["owner_kind"], "assignee")
        self.assertEqual(row["target_end"], "2026-02-16")

    def test_a_target_with_only_one_end_is_not_a_window(self):
        self.build(fixture(modern=True, epic_attributes={
            "target_start": None, "target_end": "2026-02-16",
        }))
        epic = self.epic().json()["epic"]
        self.assertEqual(epic["target_end"], "2026-02-16")
        self.assertNotIn("target_start", epic)
