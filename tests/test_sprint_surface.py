"""The sprint surface (prd/85): one payload, and today's store must answer it.

A sprint is the unit a team commits to, and it had no surface: status lived as
134 cards inside Timeline, and drawing one sprint as a Gantt cost one
``/api/ticket`` per member (41 calls) on top of ``/api/sprints`` and
``/api/forecast``. prd/85 replaces that with

* ``analysis.tickets.sprint_detail`` — the sprint lens' own band, one row per
  member story (boundaries, segments, PRs, answer, and that membership's
  ``added``/``at_start``), prd/52's at-risk rows, the carry-over lists and the
  history strip's bars;
* ``GET /api/sprint/{id}`` — the same, plus the **forecast endpoint's own
  answer** (fetched, or its refusal sentence verbatim), cached per
  ``(tenant, store + calendar version, sprint)`` like the epic page.

The two properties the PRD makes non-negotiable are pinned here against
hand-built stores:

* a store scraped **before prd/86/87** (no ``assignee``/``owner_kind``, no
  links) answers with absent keys and empty lists — never a null field, never
  an invented owner;
* the numbers cannot disagree with ``/api/sprints``: the band is that payload's
  own row, and carry-over counts equal the lists the page prints.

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

from analysis import ballcourt, jira, rules, tickets
from ingest.store import connect, ensure_schema, write_events, write_objects, write_run
from server import app as app_module
from tests.support import court_fixture, rust_sprint

REPO = "DEL/web"
T0 = datetime(2026, 1, 5, 9, 0)          # a Monday
AS_OF = datetime(2026, 1, 26, 12, 0)
S1 = 1                                    # closed: T0 → T0+7
S2 = 2                                    # active: T0+7 → plan T0+21


# --------------------------------------------------------------------------- #
# a synthetic store: two sprints, a done / adopted / carried member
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

    def sprint(self, sid: int, start: datetime, end: datetime | None = None,
               state: str = "closed", no: int | None = None,
               planned_end: str | None = None) -> str:
        object_id = f"SPRINT:DEL#{sid}"
        self._object(
            "SPRINT", object_id, state=state, created_at=start,
            closed_at=end,
            attributes={
                "sprint_no": no if no is not None else 350 + sid,
                "end_date": planned_end,
                "goal_class": "other",
            },
        )
        return object_id

    def story(self, key: str, created: datetime, actor: str = "AaAa",
              points: int | None = 3, state: str = "open",
              closed: datetime | None = None,
              attributes: dict | None = None) -> str:
        object_id = f"STORY:{key}"
        self._object(
            "STORY", object_id, ticket_keys=[key], actor=actor, state=state,
            created_at=created, closed_at=closed,
            attributes={
                "summary_class": "feature",
                **({"points": points} if points is not None else {}),
                **(attributes or {}),
            },
        )
        self.event(key, created, "created", actor=actor)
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

    def add_to_sprint(self, key: str, ts: datetime, sid: int,
                      at_start: bool = True) -> None:
        self.event(key, ts, "sprint_added",
                   objects=[f"STORY:{key}", f"SPRINT:DEL#{sid}"],
                   sprint_id=sid, at_start=at_start)

    def pr(self, number: int, author: str, opened: datetime,
           tickets: tuple[str, ...], state: str = "merged",
           closed: datetime | None = None, lines: int = 40) -> "Fixture":
        self.opened[number] = opened
        self._object(
            "PR", f"PR:{REPO}#{number}", repo=REPO, pr_id=number,
            ticket_keys=list(tickets), actor=author, state=state,
            created_at=opened, closed_at=closed, head_commit="b" * 40,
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
                "run_id": "fixture-sprint-surface", "source": "fixture",
                "as_of": self.as_of, "source_watermark": self.as_of,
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


def fixture(*, modern: bool = False) -> Fixture:
    """Two sprints and five stories: done, in review, adopted, carried, unplanned.

    ``modern`` writes the prd/86 attributes (assignee/reporter split); the
    default is today's live shape — none of them.

    * ``DEMO-201`` committed at the start of S2, open in review (5 pts);
    * ``DEMO-202`` committed at the start of S2, done inside it (3 pts);
    * ``DEMO-203`` **adopted** into S2 on day 4, open with no PR (2 pts);
    * ``DEMO-204`` carried: committed to S1, missed its close, re-added to S2;
    * ``DEMO-205`` never in a sprint (out of every band).
    """
    fx = Fixture()
    fx.sprint(S1, T0, end=T0 + timedelta(days=7), state="closed", no=350,
              planned_end=(T0 + timedelta(days=7)).date().isoformat())
    fx.sprint(S2, T0 + timedelta(days=7), end=None, state="active", no=351,
              planned_end=(T0 + timedelta(days=21)).date().isoformat())
    attrs = {"assignee": "AaAa", "reporter": "RrRr", "owner_kind": "assignee"} \
        if modern else {}

    # DEMO-201: committed, in review at the snapshot
    fx.story("DEMO-201", T0 + timedelta(days=1), points=5, attributes=attrs)
    fx.pointed("DEMO-201", T0 + timedelta(days=1, hours=3), 5)
    fx.add_to_sprint("DEMO-201", T0 + timedelta(days=7, hours=2), S2)
    fx.status("DEMO-201", T0 + timedelta(days=8), "in_progress")
    fx.pr(70, "AaAa", T0 + timedelta(days=10), tickets=("DEMO-201",),
          state="open", closed=None)
    fx.pr_event(70, "comment_added", "RrRr", 20, tickets=("DEMO-201",))

    # DEMO-202: committed, done inside the sprint
    fx.story("DEMO-202", T0 + timedelta(days=1, hours=4), points=3,
             state="done", closed=T0 + timedelta(days=10), attributes=attrs)
    fx.pointed("DEMO-202", T0 + timedelta(days=1, hours=6), 3)
    fx.add_to_sprint("DEMO-202", T0 + timedelta(days=7, hours=1), S2)
    fx.status("DEMO-202", T0 + timedelta(days=8, hours=4), "in_progress")
    fx.status("DEMO-202", T0 + timedelta(days=10), "done",
              from_status="in_progress")
    fx.pr(71, "AaAa", T0 + timedelta(days=9), tickets=("DEMO-202",),
          closed=T0 + timedelta(days=9, hours=6))
    fx.pr_event(71, "pr_merged", "AaAa", 6, tickets=("DEMO-202",))

    # DEMO-203: adopted into S2 on day 4, never started
    fx.story("DEMO-203", T0 + timedelta(days=9), points=2, attributes=attrs)
    fx.pointed("DEMO-203", T0 + timedelta(days=9, hours=2), 2)
    fx.add_to_sprint("DEMO-203", T0 + timedelta(days=11), S2, at_start=False)

    # DEMO-204: carried from S1 into S2
    fx.story("DEMO-204", T0, points=1, attributes=attrs)
    fx.add_to_sprint("DEMO-204", T0 + timedelta(hours=2), S1)
    fx.add_to_sprint("DEMO-204", T0 + timedelta(days=7, hours=3), S2)

    # DEMO-205: never committed to a sprint
    fx.story("DEMO-205", T0 + timedelta(days=12), points=4, attributes=attrs)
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
        for cache, lock in (
            (app_module._ticket_cache, app_module._ticket_lock),
            (app_module._epic_cache, app_module._epic_lock),
            (app_module._sprint_cache, app_module._sprint_lock),
            (app_module._forecast_series_cache, app_module._forecast_lock),
            (app_module._forecast_cache, app_module._forecast_lock),
        ):
            with lock:
                cache.clear()
        with app_module._epics_lock:
            app_module._epics_cache.clear()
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

    def sprint(self, sid: int | str = S2, tenant: str = "del") -> Reply:
        return get(f"/api/sprint/{sid}", tenant=tenant)

    def detail(self, court, data, sprint_id):
        window = rules.window_for(court, None, data)
        return tickets.sprint_detail(
            court, data, sprint_id,
            lens=rust_sprint.lens(self.path, window),
            facts=rust_sprint.facts(self.path),
        )

    def lens(self, tenant: str = "del") -> dict:
        reply = get("/api/sprints", tenant=tenant)
        self.assertEqual(reply.status, 200, reply.body)
        return reply.json()


# --------------------------------------------------------------------------- #
# analysis/tickets.py: the payload
# --------------------------------------------------------------------------- #
class SprintDetailTests(StoreCase):
    def test_the_band_is_the_sprint_lens_own_row(self):
        con, court, data = self.load()
        try:
            detail = self.detail(court, data, S2)
            lens = rust_sprint.lens(self.path, rules.window_for(court, None, data))
        finally:
            con.close()
        band = next(row for row in lens["sprints"] if row["sprint_id"] == S2)
        # the payload is that row plus the prd/60 forecast link the endpoint adds
        self.assertEqual(detail["sprint"]["forecast_url"], "/api/forecast?target=sprint:2")
        self.assertEqual(
            {k: v for k, v in detail["sprint"].items() if k != "forecast_url"}, band,
        )
        # the numbers the head prints are the band's, not a second count
        self.assertEqual(detail["sprint"]["story_count"], 4)
        self.assertEqual(detail["sprint"]["committed"], 3)
        self.assertEqual(detail["sprint"]["adopted"], 1)
        self.assertEqual(detail["sprint"]["done_by_end"], 1)
        self.assertEqual(detail["active"], S2)

    def test_one_row_per_member_with_its_membership(self):
        con, court, data = self.load()
        try:
            detail = self.detail(court, data, S2)
        finally:
            con.close()
        rows = {row["key"]: row for row in detail["stories"]}
        self.assertEqual(sorted(rows), ["DEMO-201", "DEMO-202", "DEMO-203", "DEMO-204"])
        adopted = rows["DEMO-203"]
        self.assertFalse(adopted["at_start"])
        self.assertEqual(adopted["added"], "2026-01-16T09:00:00Z")
        self.assertEqual(adopted["outcome"], "never")
        committed = rows["DEMO-201"]
        self.assertTrue(committed["at_start"])
        self.assertEqual(committed["added"], "2026-01-12T11:00:00Z")
        # the row is the ticket page's own facts
        self.assertTrue(committed["censored"])
        self.assertEqual(committed["current"]["segment"], "pr_open_first_review")
        self.assertEqual(committed["prs"]["count"], 1)
        self.assertEqual(committed["prs"]["open"], 1)
        self.assertTrue(committed["boundaries"]["created"])
        self.assertIn("segments", committed)
        self.assertTrue(committed["answer"])
        # the every-sprint history belongs to the ticket page, not this payload
        self.assertNotIn("sprints", committed)

    def test_the_adopted_rows_are_the_bands_own_adopted_count(self):
        """prd/85 §3/§11: the staircase and the head cannot disagree."""
        con, court, data = self.load()
        try:
            detail = self.detail(court, data, S2)
        finally:
            con.close()
        adopted = [row for row in detail["stories"] if row["at_start"] is False]
        self.assertEqual(len(adopted), detail["sprint"]["adopted"])
        self.assertEqual([row["key"] for row in adopted], ["DEMO-203"])
        # the membership timestamp travels with the row (the staircase's x)
        self.assertEqual(adopted[0]["added"], "2026-01-16T09:00:00Z")

    def test_a_done_member_is_not_censored_and_has_its_close(self):
        con, court, data = self.load()
        try:
            detail = self.detail(court, data, S2)
        finally:
            con.close()
        row = next(item for item in detail["stories"] if item["key"] == "DEMO-202")
        self.assertFalse(row["censored"])
        self.assertEqual(row["boundaries"]["done"], "2026-01-15T09:00:00Z")
        self.assertEqual(row["outcome"], "by_end")

    def test_at_risk_is_this_sprints_undelivered_rows(self):
        con, court, data = self.load()
        try:
            detail = self.detail(court, data, S2)
        finally:
            con.close()
        risk = detail["at_risk"]
        self.assertTrue(risk["available"])
        self.assertEqual(risk["count"], 3)          # 201, 203, 204 — not the done 202
        keys = {row["key"] for row in risk["rows"]}
        self.assertEqual(keys, {"DEMO-201", "DEMO-203", "DEMO-204"})
        self.assertEqual(risk["points_at_risk"], 5 + 2 + 1)
        # every row names a reason from the closed prd/52 vocabulary
        for row in risk["rows"]:
            self.assertIn(row["reason"], (
                "done-but-unmerged", "stuck-on", "approved-unmerged", "no-live-pr",
            ))

    def test_carry_over_counts_equal_the_lists(self):
        con, court, data = self.load()
        try:
            detail = self.detail(court, data, S2)
        finally:
            con.close()
        carry = detail["carry_over"]
        self.assertEqual(carry["count_in"], len(carry["in"]))
        self.assertEqual(carry["count_out"], len(carry["out"]))
        self.assertEqual(carry["in"][0]["key"], "DEMO-204")
        self.assertEqual(carry["in"][0]["first_sprint"], S1)
        # the active sprint's carry-out is the open set, with its segment
        self.assertEqual(carry["count_out"], 3)
        for row in carry["out"]:
            self.assertIn("segment", row)
        # and the band's own lists are the same facts
        self.assertEqual(detail["sprint"]["carried_in"], ["DEMO-204"])

    def test_a_closed_sprint_reports_its_measured_miss(self):
        con, court, data = self.load()
        try:
            detail = self.detail(court, data, S1)
        finally:
            con.close()
        self.assertEqual(detail["sprint"]["state"], "closed")
        # DEMO-204 was committed to S1 and not done by its close
        self.assertEqual(detail["sprint"]["carried_out"], ["DEMO-204"])
        out = detail["carry_over"]["out"]
        self.assertEqual([row["key"] for row in out], ["DEMO-204"])
        self.assertIn(out[0]["outcome"], ("never", "late"))

    def test_history_has_at_most_twelve_bars_and_every_sprint(self):
        con, court, data = self.load()
        try:
            detail = self.detail(court, data, S2)
        finally:
            con.close()
        history = detail["history"]
        self.assertLessEqual(len(history["recent"]), history["bars"])
        self.assertEqual(history["count"], len(history["all"]))
        selected = [row for row in history["recent"] if row["sprint_id"] == S2]
        self.assertEqual(len(selected), 1)
        # the store is weeks old, so the at-start rule refuses every sprint
        for row in history["recent"]:
            self.assertTrue(row["dates_known"])
            self.assertTrue(row["forecast_refusal"])

    def test_an_unknown_sprint_is_none_and_active_resolves(self):
        con, court, data = self.load()
        try:
            self.assertIsNone(self.detail(court, data, 99999))
            active = self.detail(court, data, "active")
        finally:
            con.close()
        self.assertEqual(active["sprint"]["sprint_id"], S2)

    def test_no_sprint_layer_answers_none(self):
        fx = Fixture()
        fx.story("DEMO-301", T0)
        con, court, data = self.load(fx)
        try:
            self.assertIsNone(self.detail(court, data, 1))
            self.assertIsNone(self.detail(court, data, "active"))
        finally:
            con.close()


# --------------------------------------------------------------------------- #
# /api/sprint/{id}: envelope, forecast, caching, no fan-out
# --------------------------------------------------------------------------- #
class SprintEndpointTests(StoreCase):
    def test_the_envelope_carries_every_section(self):
        self.build()
        reply = self.sprint()
        self.assertEqual(reply.status, 200, reply.body)
        payload = reply.json()
        for key in ("ok", "kind", "available", "snapshot", "hours_mode",
                    "assumption", "active", "sprint", "clock", "stories",
                    "at_risk", "delivery", "carry_over", "history", "forecast",
                    "segment_medians", "notes"):
            self.assertIn(key, payload)
        self.assertEqual(payload["kind"], "sprint")
        self.assertEqual(payload["tenant"], "del")
        self.assertEqual(reply.headers["x-tenant"], "del")
        # the delivery summary is not the 462 KB drill-down the Rules page owns
        self.assertNotIn("rows", payload["delivery"])
        self.assertNotIn("sprints", payload["delivery"])
        text = json.dumps(payload)
        for bad in ("NaN", "Infinity", "undefined"):
            self.assertNotIn(bad, text)

    def test_the_head_clock_is_the_sprints_own(self):
        self.build()
        clock = self.sprint().json()["clock"]
        # 5 Jan sprint 1, sprint 2 starts 12 Jan, plan ends 26 Jan, snapshot 26 Jan
        self.assertEqual(clock["days"], 15)
        self.assertEqual(clock["day"], 15)
        self.assertTrue(13.5 < clock["planned_days"] < 15.0)
        self.assertFalse(clock["running_long"])
        self.assertEqual(clock["business_days_left"], 0)

    def test_the_forecast_is_the_endpoints_own_answer_verbatim(self):
        self.build()
        payload = self.sprint().json()
        separate = get("/api/forecast", tenant="del", target=f"sprint:{S2}")
        self.assertEqual(separate.status, 200, separate.body)
        other = separate.json()
        self.assertEqual(payload["forecast"]["available"], other["available"])
        self.assertEqual(payload["forecast"]["note"], other["note"])
        # a four-item sprint is a risk question, not a throughput question: the
        # endpoint delegates and prints its own reason, with no interval at all
        self.assertIsNone(payload["forecast"]["forecast"])
        self.assertTrue(payload["forecast"]["delegate"])
        self.assertIn("risk question, not a throughput question",
                      payload["forecast"]["note"])
        self.assertIsNone(payload["forecast"]["adjust"])
        self.assertIn("risk question", payload["forecast"]["delegate"]["reason"])
        # the selected history bar carries the same sentence
        selected = next(row for row in payload["history"]["all"]
                        if row["sprint_id"] == S2)
        self.assertTrue(selected["forecast_checked"])
        self.assertFalse(selected["forecast_available"])
        self.assertEqual(selected["forecast_refusal"],
                         payload["forecast"]["delegate"]["reason"])
        # the history bar's own at-start rule is a separate, cheaper fact
        self.assertTrue(selected["history_weeks"] < 8)

    def test_active_is_the_sprint_in_flight(self):
        self.build()
        reply = self.sprint("active")
        self.assertEqual(reply.status, 200, reply.body)
        self.assertEqual(reply.json()["sprint"]["sprint_id"], S2)

    def test_an_unknown_sprint_is_a_404_and_a_malformed_id_a_400(self):
        self.build()
        missing = self.sprint(99999)
        self.assertEqual(missing.status, 404)
        self.assertFalse(missing.json()["ok"])
        self.assertIn("hint", missing.json())
        self.assertEqual(self.sprint("nope").status, 400)
        self.assertEqual(get(f"/api/sprint/{S2}", tenant="del", days=30).status, 400)

    def test_an_unknown_tenant_is_a_404_not_another_dataset(self):
        self.build()
        reply = self.sprint(S2, tenant="nope")
        self.assertEqual(reply.status, 404)
        self.assertIn("valid", reply.json())

    def test_the_payload_is_cached_by_sprint(self):
        self.build()
        first = self.sprint().body
        second = self.sprint().body
        self.assertEqual(first, second)
        self.assertEqual(len(app_module._sprint_cache), 1)
        self.assertTrue(all(len(key) == 4 for key in app_module._sprint_cache))
        # a second sprint is a second entry, not a replacement
        self.assertEqual(self.sprint(S1).status, 200)
        self.assertEqual(len(app_module._sprint_cache), 2)

    def test_no_per_member_fan_out(self):
        """Two sprint pages rebuild the Jira layer once, not per member."""
        self.build()
        from server import rust_compute
        with rust_compute._inputs_lock:
            rust_compute._store_inputs.clear()
        real = rust_compute.store_inputs
        with mock.patch.object(rust_compute, "store_inputs",
                               side_effect=real) as store_inputs:
            self.assertEqual(self.sprint(S1).status, 200)
            self.assertEqual(self.sprint(S2).status, 200)
        self.assertEqual(store_inputs.call_count, 2)

    def test_a_membership_without_a_sprint_object_still_answers(self):
        """prd/68 F-02: the membership is real; the SPRINT object is missing."""
        fx = fixture()
        fx.add_to_sprint("DEMO-205", T0 + timedelta(days=12, hours=2), 999)
        self.build(fx)
        reply = self.sprint(999)
        self.assertEqual(reply.status, 200, reply.body)
        payload = reply.json()
        self.assertEqual(payload["sprint"]["sprint_id"], 999)
        self.assertEqual([row["key"] for row in payload["stories"]], ["DEMO-205"])
        # no scope to forecast: one stated reason, no number, no 503
        self.assertIsNone(payload["forecast"]["forecast"])
        self.assertIn("no SPRINT object", payload["forecast"]["note"])
        self.assertIsNone(payload["clock"]["day"])

    def test_a_store_without_sprints_answers_active_with_a_reason(self):
        fx = Fixture()
        fx.story("DEMO-301", T0)
        self.build(fx)
        reply = self.sprint("active")
        self.assertEqual(reply.status, 404)
        self.assertIn("no sprint in flight", reply.json()["error"])


# --------------------------------------------------------------------------- #
# prd/85 §10b: today's store (pre-86, pre-87) must answer cleanly
# --------------------------------------------------------------------------- #
class PrePrd86SprintTests(StoreCase):
    def test_members_carry_the_actor_and_no_assignee_claim(self):
        self.build(fixture())
        payload = self.sprint().json()
        self.assertFalse(payload["owner_kind_known"])
        self.assertFalse(payload["links_known"])
        self.assertIsNotNone(payload["notes"]["owner"])
        self.assertIsNotNone(payload["notes"]["links"])
        for row in payload["stories"]:
            self.assertNotIn("assignee", row)
            self.assertNotIn("owner_kind", row)
            self.assertEqual(row["actor"], "AaAa")
            self.assertEqual(row["links"], {"out": [], "in": []})
        text = json.dumps(payload)
        for bad in ("NaN", "null pts", "undefined"):
            self.assertNotIn(bad, text)

    def test_the_page_still_has_every_section(self):
        self.build(fixture())
        payload = self.sprint().json()
        self.assertGreater(len(payload["stories"]), 0)
        self.assertGreater(payload["history"]["count"], 0)
        self.assertGreater(len(payload["at_risk"]["rows"]), 0)
        self.assertIsNotNone(payload["forecast"]["note"])


class Prd86SprintTests(StoreCase):
    """The same fixture with prd/86 fields: additive, never required."""

    def test_the_owner_split_appears(self):
        self.build(fixture(modern=True))
        payload = self.sprint().json()
        self.assertTrue(payload["owner_kind_known"])
        self.assertIsNone(payload["notes"]["owner"])
        row = next(item for item in payload["stories"] if item["key"] == "DEMO-201")
        self.assertEqual(row["assignee"], "AaAa")
        self.assertEqual(row["owner_kind"], "assignee")
        self.assertEqual(row["reporter"], "RrRr")


if __name__ == "__main__":
    unittest.main()
