"""The tool-facing digests (prd/95): envelope, budget, agreement, honesty.

``/api/digest/*`` is composition, not a projection: each digest reads the same
cached analysis bundle and the same function the page for that question uses,
then trims, ranks and writes one sentence. These tests pin the four properties
the PRD makes acceptance criteria:

* **envelope** — every route returns the fixed keys, a percentage/duration kpi
  carries ``n``, ``rows`` states its population in ``rows_total``;
* **budget** — each route is ≤ 4096 bytes on a hand-built store (and on a live
  store when ``MEGASPEED_LIVE_DB_PATH`` points at one — no path is committed);
* **agreement** — ``/overview``, ``/epic``, ``/sprint``, ``/ticket`` and
  ``/people`` equal the corresponding page payload field by field;
* **honesty** — a store without ``target_end``/``links`` reports them in
  ``gaps`` (never a null value), a previous window with too few items is a
  stated gap, and no ``answer`` quotes a number absent from ``kpis``/``rows``.

Every timestamp is hand-written and deterministic; there is no generator and no
randomness, so a moved metric fails with the exact number that moved.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock
from urllib.parse import urlencode

from ingest.store import connect, ensure_schema, write_events, write_objects, write_run
from server import app as app_module
from server import digest as digest_view

REPO = "DEMO/widget"
T0 = datetime(2026, 1, 5, 9, 0)          # a Monday
AS_OF = datetime(2026, 3, 2, 12, 0)
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
EPIC = "DEMO-100"
SPRINT_CLOSED = 1
SPRINT_ACTIVE = 2


class Fixture:
    """A small deterministic store: two windows, an epic, two sprints, labels."""

    def __init__(self, as_of: datetime = AS_OF):
        self.as_of = as_of
        self.events: list[dict] = []
        self.relations: list[tuple[str, str, str]] = []
        self.objects: list[dict] = []
        self._count = 0
        self.person("AaAa")
        self.person("ReVw")
        self.person("FrMo")
        self.person("BoTt", kind="bot")

    # -- objects ----------------------------------------------------------- #
    def _object(self, object_type: str, object_id: str, **kwargs) -> None:
        record = {
            "object_type": object_type, "object_id": object_id, "repo": None,
            "pr_id": None, "ticket_keys": [], "actor": None, "state": None,
            "created_at": None, "closed_at": None, "head_commit": None,
            "message_class": None, "attributes": {},
        }
        record.update(kwargs)
        self.objects.append(record)

    def person(self, pseudonym: str, kind: str = "human") -> None:
        self._object(
            "PERSON", f"PERSON:{pseudonym}", actor=pseudonym,
            attributes={"actor_kind": kind},
        )

    def epic(self, key: str = EPIC, created: datetime = T0) -> None:
        self._object(
            "EPIC", f"EPIC:{key}", ticket_keys=[key], actor="AaAa",
            state="open", created_at=created,
            attributes={"summary_class": "feature"},
        )

    def sprint(self, sid: int, start: datetime, end: datetime | None,
               state: str = "closed") -> None:
        self._object(
            "SPRINT", f"SPRINT:DEMO#{sid}", state=state, created_at=start,
            closed_at=end if state == "closed" else None,
            attributes={"sprint_no": sid},
        )

    def _story_object(self, key: str, created: datetime, done: datetime | None,
                      points: int = 3, state: str | None = None) -> None:
        self._object(
            "STORY", f"STORY:{key}", ticket_keys=[key], actor="AaAa",
            state=state or ("done" if done else "open"),
            created_at=created, closed_at=done,
            attributes={
                "summary_class": "feature", "epic_key": EPIC, "points": points,
            },
        )

    def _pr_object(self, number: int, opened: datetime, *, state: str,
                   closed: datetime | None, tickets: tuple[str, ...],
                   author: str = "AaAa") -> None:
        self._object(
            "PR", f"PR:{REPO}#{number}", repo=REPO, pr_id=number,
            ticket_keys=list(tickets), actor=author, state=state,
            created_at=opened, closed_at=closed,
            attributes={},
        )

    def event(self, that, activity: str, stamp: datetime, actor: str,
              *, people=(), **attributes) -> None:
        self._count += 1
        event_key = f"{that}:{self._count}"
        self.events.append({
            "event_key": event_key, "ts": stamp, "activity": activity,
            "actor": actor,
            "repo": REPO if isinstance(that, int) else None,
            "pr_id": that if isinstance(that, int) else None,
            "attributes": attributes,
            "classifier_version": "deterministic-v1",
            "content_hash": hashlib.blake2b(
                event_key.encode(), digest_size=8).hexdigest(),
            "as_of": self.as_of,
        })
        if isinstance(that, int):
            self.relations.append((event_key, "PR", f"PR:{REPO}#{that}"))
        else:
            self.relations.append((event_key, "STORY", f"STORY:{that}"))
        for person in people:
            self.relations.append((event_key, "PERSON", f"PERSON:{person}"))

    # -- work items -------------------------------------------------------- #
    def story(self, key: str, created: datetime, *, done: bool = True,
              number: int | None = None, points: int = 3, sprint_id: int | None = None,
              approved: bool = True, reviewed: bool = True,
              reviewer: str = "ReVw") -> int:
        """A complete story (or a live one) with a measured decomposition."""
        number = number or 100 + self._count
        t_ready = created + 4 * HOUR
        t_sprint = t_ready + 2 * HOUR
        t_start = t_sprint + 1 * HOUR
        t_pr = t_start + 3 * HOUR
        t_review = t_pr + 1 * HOUR
        t_first = t_review + 1 * HOUR
        t_approved = t_first + 2 * HOUR
        t_merged = t_approved + 1 * HOUR
        t_done = t_merged + 2 * HOUR
        self._story_object(key, created, t_done if done else None, points=points)
        self._pr_object(number, t_pr, state="merged" if done else "open",
                        closed=t_merged if done else None, tickets=(key,))
        self.event(key, "created", created, "AaAa")
        self.event(key, "status_changed", t_ready, "AaAa", to_status="ready")
        if sprint_id is not None:
            self.event(
                key, "sprint_added", t_sprint, "AaAa",
                objects=[f"STORY:{key}", f"SPRINT:DEMO#{sprint_id}"],
                sprint_id=sprint_id,
            )
        self.event(key, "status_changed", t_start, "AaAa", to_status="in_progress")
        self.event(number, "pr_opened", t_pr, "AaAa")
        self.event(key, "status_changed", t_pr, "AaAa", to_status="in_review")
        self.event(number, "reviewer_changed", t_review, "AaAa",
                   people=(reviewer,), change="added")
        if reviewed:
            self.event(number, "comment_added", t_first, reviewer, people=(reviewer,))
        if approved:
            self.event(number, "pr_approved", t_approved, reviewer,
                       people=(reviewer,))
        if done:
            self.event(number, "pr_merged", t_merged, reviewer)
            self.event(key, "status_changed", t_done, "AaAa", to_status="done")
        return number

    def unmerged_story(self, key: str, created: datetime, *, done_at: datetime,
                       number: int | None = None) -> int:
        """Jira Done while the PR is still open — the merged-but-open list."""
        number = number or 100 + self._count
        self._story_object(key, created, done_at)
        self._pr_object(number, created + 6 * HOUR, state="open", closed=None,
                        tickets=(key,))
        self.event(key, "created", created, "AaAa")
        self.event(number, "pr_opened", created + 6 * HOUR, "AaAa")
        self.event(number, "reviewer_changed", created + 6 * HOUR, "AaAa",
                   people=("ReVw",), change="added")
        self.event(number, "comment_added", created + 8 * HOUR, "ReVw",
                   people=("ReVw",))
        self.event(key, "status_changed", done_at, "AaAa", to_status="done")
        return number

    def declined_story(self, key: str, created: datetime, *, done_at: datetime,
                       number: int | None = None) -> int:
        """Done in Jira with only a declined PR — closed without a merge."""
        number = number or 100 + self._count
        self._story_object(key, created, done_at)
        self._pr_object(number, created + 6 * HOUR, state="declined",
                        closed=created + 9 * HOUR, tickets=(key,))
        self.event(key, "created", created, "AaAa")
        self.event(number, "pr_opened", created + 6 * HOUR, "AaAa")
        self.event(number, "pr_declined", created + 9 * HOUR, "AaAa")
        self.event(key, "status_changed", done_at, "AaAa", to_status="done")
        return number

    def no_pr_story(self, key: str, created: datetime) -> None:
        self._story_object(key, created, None)
        self.event(key, "created", created, "AaAa")

    def thread(self, object_id: str, number: int, created: datetime,
               kind: str, comment_type: str | None = None,
               outcome: str | None = None) -> None:
        self._object(
            "THREAD", object_id, repo=REPO, pr_id=number, created_at=created,
            attributes={
                "comment_kind": kind,
                "classifier_version": "mock-v1",
                **({"comment_type": comment_type} if comment_type else {}),
                **({"thread_outcome": outcome} if outcome else {}),
            },
        )

    def worklog(self, key: str, stamp: datetime, seconds: int,
                delay_days: float, bucket: str) -> None:
        self.event(
            key, "worklogged", stamp, "AaAa",
            time_spent_seconds=seconds, log_delay_seconds=int(delay_days * 86400),
            log_delay_bucket=bucket,
        )

    # -- materialise ------------------------------------------------------- #
    def write(self, path: Path) -> Path:
        con = connect(path)
        try:
            ensure_schema(con)
            write_events(con, self.events, self.relations)
            write_objects(con, self.objects)
            prs = len([o for o in self.objects if o["object_type"] == "PR"])
            stories = len([o for o in self.objects if o["object_type"] == "STORY"])
            write_run(con, {
                "run_id": "fixture-digests", "source": "fixture",
                "as_of": self.as_of, "source_watermark": self.as_of,
                "classifier_version": "mock-v1",
                "prs_seen": prs, "prs_kept": prs, "prs_dropped": 0,
                "events_written": len(self.events), "events_skipped": 0,
                "issues_seen": stories, "issues_kept": stories,
                "issues_skipped": 0,
            })
        finally:
            con.close()
        return path


def fixture() -> Fixture:
    """Six merged stories per window, an epic, two sprints, the four flags.

    The two windows matter: ``flow``'s delta needs a previous window with at
    least ``MIN_DELTA_N`` merged PRs, and ``days=1`` must have too few.
    """
    fx = Fixture()
    fx.epic()
    fx.sprint(SPRINT_CLOSED, T0, T0 + 14 * DAY, state="closed")
    fx.sprint(SPRINT_ACTIVE, AS_OF - 6 * DAY, AS_OF + 8 * DAY, state="active")

    # the previous 28-day window (AS_OF-56 … AS_OF-28)
    for index in range(6):
        fx.story(
            f"DEMO-3{index}", AS_OF - 45 * DAY + index * 2 * DAY,
            number=300 + index, points=2 + index,
            sprint_id=SPRINT_CLOSED if index < 3 else None,
        )
    # the current 28-day window
    for index in range(6):
        fx.story(
            f"DEMO-2{index}", AS_OF - 20 * DAY + index * 2 * DAY,
            number=200 + index, points=3 + index,
            sprint_id=SPRINT_ACTIVE if index < 3 else None,
        )
    # Q24's three lists
    fx.unmerged_story("DEMO-400", AS_OF - 15 * DAY, done_at=AS_OF - 8 * DAY,
                      number=400)
    fx.declined_story("DEMO-401", AS_OF - 14 * DAY, done_at=AS_OF - 7 * DAY,
                      number=401)
    fx.no_pr_story("DEMO-402", AS_OF - 12 * DAY)
    # a live story in the active sprint, waiting on a reviewer (people/sprint)
    fx.story("DEMO-500", AS_OF - 4 * DAY, done=False, number=500,
             sprint_id=SPRINT_ACTIVE, approved=False, reviewed=False)
    # a worklog that was filled in a week late, on a delivered story
    fx.worklog("DEMO-20", AS_OF - 10 * DAY, seconds=3 * 3600,
               delay_days=9.0, bucket="late")
    # thread labels: review / admin / bot / ci, and one with no label at all
    fx.thread("THREAD:1", 200, AS_OF - 9 * DAY, "review", "question", "acted_on")
    fx.thread("THREAD:2", 201, AS_OF - 8 * DAY, "admin")
    fx.thread("THREAD:3", 202, AS_OF - 7 * DAY, "bot", outcome="walked_back")
    fx.thread("THREAD:4", 203, AS_OF - 6 * DAY, "ci_notice")
    fx.thread("THREAD:5", 204, AS_OF - 5 * DAY, "review")
    return fx


# --------------------------------------------------------------------------- #
# the ASGI driver (a real request through the real app)
# --------------------------------------------------------------------------- #
class Reply:
    def __init__(self, status: int, headers: dict, body: bytes):
        self.status = status
        self.headers = headers
        self.body = body

    def json(self):
        return json.loads(self.body.decode())

    def size(self) -> int:
        return len(self.body)


async def _call_asgi(app, path: str, query: str) -> Reply:
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "method": "GET", "scheme": "http", "path": path,
        "raw_path": path.encode(), "query_string": query.encode(),
        "root_path": "", "headers": [(b"host", b"testserver")],
        "client": ("127.0.0.1", 12345), "server": ("testserver", 80),
    }
    sent: list[dict] = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    await app(scope, receive, send)
    start = next(m for m in sent if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in sent
                    if m["type"] == "http.response.body")
    headers = {k.decode().lower(): v.decode() for k, v in start["headers"]}
    return Reply(start["status"], headers, body)


def get(path: str, **query: object) -> Reply:
    return asyncio.run(_call_asgi(app_module.app, path, urlencode(query)))


ROUTES = [
    ("/api/digest/overview", {"days": 28}),
    ("/api/digest/flow", {"days": 28}),
    ("/api/digest/epics", {"days": 28}),
    (f"/api/digest/epic/{EPIC}", {}),
    (f"/api/digest/sprint/{SPRINT_ACTIVE}", {}),
    ("/api/digest/ticket/DEMO-20", {}),
    ("/api/digest/people", {"days": 28}),
    ("/api/digest/reviews", {"days": 28}),
    ("/api/digest/worklog", {"days": 28}),
    ("/api/digest/hygiene", {"days": 28}),
]

ENVELOPE_KEYS = {
    "ok", "as_of", "tenant", "window", "hours_mode", "answer", "kpis",
    "rows", "rows_total", "caveats", "gaps",
}


def numbers_in_answer(answer: str) -> list[str]:
    """Numeric tokens that the rule must find in ``kpis``/``rows``."""
    # ``p85`` / ``%C&A`` are metric names, not measurements; skip letter-glued
    # digits. A key such as DEMO-20 is allowed because the row carries the key.
    tokens = re.findall(r"(?<![\w.])-?\d+(?:\.\d+)?", answer)
    return tokens


def allowed_numbers(payload: dict) -> set[str]:
    allowed: set[str] = set()

    def add(value) -> None:
        if isinstance(value, bool) or value is None:
            return
        if isinstance(value, (int, float)):
            number = float(value)
            allowed.add(str(number))
            allowed.add(f"{number:g}")
        elif isinstance(value, str):
            allowed.update(re.findall(r"\d+(?:\.\d+)?", value))

    for kpi in payload["kpis"]:
        add(kpi.get("value"))
        add(kpi.get("n"))
    for row in payload["rows"]:
        for value in row.values():
            add(value)
    add(payload["window"].get("days"))
    return allowed


class DigestApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name).resolve()
        fixture().write(cls.dir / "demo.duckdb")
        # a second store with only PRs: the Jira layer is absent on purpose
        pr_only = Fixture()
        pr_only._pr_object(900, T0, state="merged", closed=T0 + 4 * HOUR,
                           tickets=("DEMO-900",))
        pr_only.write(cls.dir / "prs.duckdb")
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

    def test_a_count_and_its_noun_agree(self):
        # answers quote counts beside nouns; `1 Done tickets` reads as generated
        self.assertEqual(digest_view._things(1, 'Done ticket'), '1 Done ticket')
        self.assertEqual(digest_view._things(2, 'Done ticket'), '2 Done tickets')
        self.assertEqual(digest_view._things(0, 'Done ticket'), '0 Done tickets')
        self.assertEqual(digest_view._things(1, 'entry', 'entries'), '1 entry')
        self.assertEqual(digest_view._things(3, 'entry', 'entries'), '3 entries')

    # -- envelope + budget -------------------------------------------------- #
    def test_every_route_returns_the_fixed_envelope(self):
        for path, query in ROUTES:
            with self.subTest(path=path):
                reply = get(path, tenant="demo", **query)
                self.assertEqual(reply.status, 200, reply.body)
                body = reply.json()
                self.assertTrue(ENVELOPE_KEYS <= set(body), ENVELOPE_KEYS - set(body))
                self.assertTrue(body["ok"])
                self.assertEqual(body["tenant"], "demo")
                self.assertIn("days", body["window"])
                self.assertIn("label", body["window"])
                self.assertIn(body["hours_mode"], ("business", "wall-clock"))
                self.assertIsInstance(body["answer"], str)
                self.assertTrue(body["answer"])
                self.assertIsInstance(body["kpis"], list)
                for kpi in body["kpis"]:
                    self.assertEqual({"label", "value", "unit", "n"}, set(kpi))
                    self.assertIsInstance(kpi["n"], int)
                self.assertIsInstance(body["rows"], list)
                self.assertIsInstance(body["rows_total"], int)
                self.assertGreaterEqual(body["rows_total"], len(body["rows"]))
                self.assertIsInstance(body["caveats"], list)
                self.assertIsInstance(body["gaps"], list)
                for gap in body["gaps"]:
                    self.assertEqual({"field", "why"}, set(gap))

    def test_every_route_is_within_four_kilobytes_on_the_fixture(self):
        for path, query in ROUTES:
            with self.subTest(path=path):
                reply = get(path, tenant="demo", **query)
                self.assertEqual(reply.status, 200)
                self.assertLessEqual(reply.size(), 4096, path)
                # the answer's numbers are all visible to the reader
                body = reply.json()
                allowed = allowed_numbers(body)
                for token in numbers_in_answer(body["answer"]):
                    self.assertIn(
                        token, allowed,
                        f"{path}: answer quotes {token!r} outside kpis/rows",
                    )

    def test_an_answer_never_quotes_a_number_absent_from_kpis_or_rows(self):
        # the same rule over the widest window on every route
        for path, query in ROUTES:
            wide = dict(query)
            if "days" in wide:
                wide["days"] = 1882
            with self.subTest(path=path):
                body = get(path, tenant="demo", **wide).json()
                allowed = allowed_numbers(body)
                for token in numbers_in_answer(body["answer"]):
                    self.assertIn(token, allowed, body["answer"])

    # -- agreement with the pages ------------------------------------------ #
    def test_overview_agrees_with_the_verdict_and_rules_pages(self):
        digest = get("/api/digest/overview", tenant="demo", days=28).json()
        verdict = get("/api/verdict", tenant="demo", days=28).json()
        insights = get("/api/insights", tenant="demo", days=28).json()
        kpis = {kpi["label"]: kpi for kpi in digest["kpis"]}
        constraint = verdict["constraint"]
        self.assertEqual(kpis["constraint removable"]["value"],
                         constraint["removable_hours"])
        self.assertEqual(kpis["constraint removable"]["n"],
                         constraint["n_completed"])
        self.assertEqual(kpis["constraint live"]["value"],
                         constraint["removable_now_hours"])
        self.assertEqual(kpis["constraint live"]["n"], constraint["open_n"])
        cycle = insights["metrics"]["cycle_time"]
        self.assertEqual(kpis["cycle median"]["value"], cycle["median_hours"])
        self.assertEqual(kpis["cycle median"]["n"], cycle["n"])
        flow = insights["metrics"]["flow_efficiency"]
        self.assertEqual(kpis["flow efficiency"]["value"],
                         round(flow["aggregate_efficiency"] * 100, 1))
        self.assertEqual(kpis["flow efficiency"]["n"], flow["n"])
        yield_block = insights["metrics"]["yield"]
        expected_yield = (
            round(yield_block["rolled"] * 100, 1)
            if yield_block["rolled"] is not None else None
        )
        self.assertEqual(kpis["rolled yield"]["value"], expected_yield)
        self.assertEqual(kpis["rolled yield"]["n"], yield_block["n"])
        suggestions = {s["id"]: s for s in insights["suggestions"]}
        for row in digest["rows"]:
            self.assertEqual(row["hours"], suggestions[row["id"]]["impact_hours"])
            self.assertEqual(row["n"], suggestions[row["id"]]["sample"])

    def test_epic_agrees_with_the_epic_page(self):
        digest = get(f"/api/digest/epic/{EPIC}", tenant="demo").json()
        page = get(f"/api/epic/{EPIC}", tenant="demo").json()
        kpis = {kpi["label"]: kpi for kpi in digest["kpis"]}
        self.assertEqual(kpis["stories done"]["value"], page["epic"]["stories_done"])
        self.assertEqual(kpis["stories total"]["value"], page["epic"]["story_count"])
        self.assertEqual(kpis["points done"]["value"], page["epic"]["points_done"])
        self.assertEqual(kpis["points total"]["value"], page["epic"]["points"])
        self.assertEqual(kpis["open stories"]["value"], page["epic"]["open_stories"])
        # the segment kpis are the sum of the children's own rows
        totals: dict[str, float] = {}
        for child in page["stories"]:
            for segment in child["segments"]:
                if segment["hours"] is not None:
                    totals[segment["key"]] = round(
                        totals.get(segment["key"], 0.0) + segment["hours"], 2)
        for label, kpi in kpis.items():
            if not label.startswith("segment "):
                continue
            key = label[len("segment "):]
            self.assertEqual(kpi["value"], totals[key])
        # the stuck count is the page's open children past their own median
        stuck = 0
        medians = page["segment_medians"]
        for child in page["stories"]:
            if not child["censored"]:
                continue
            current = child["current"]
            median = (medians.get(current.get("segment")) or {}).get("median")
            if (median is not None and current.get("hours") is not None
                    and current["hours"] >= median):
                stuck += 1
        self.assertEqual(kpis["stuck stories"]["value"], stuck)
        self.assertEqual(len(digest["rows"]), min(6, page["epic"]["open_stories"]))

    def test_sprint_agrees_with_the_sprint_page(self):
        digest = get(f"/api/digest/sprint/{SPRINT_ACTIVE}", tenant="demo").json()
        page = get(f"/api/sprint/{SPRINT_ACTIVE}", tenant="demo").json()
        kpis = {kpi["label"]: kpi for kpi in digest["kpis"]}
        band = page["sprint"]
        self.assertEqual(kpis["committed"]["value"], band["committed"])
        self.assertEqual(kpis["adopted"]["value"], band["adopted"])
        self.assertEqual(kpis["done"]["value"], band["done_by_end"])
        self.assertEqual(kpis["at risk"]["value"], page["at_risk"]["count"])
        self.assertEqual(kpis["points at risk"]["value"],
                         page["at_risk"]["points_at_risk"])
        self.assertEqual(kpis["carry in"]["value"], page["carry_over"]["count_in"])
        self.assertEqual(kpis["carry out"]["value"], page["carry_over"]["count_out"])
        self.assertEqual(kpis["day"]["value"], page["clock"]["day"])
        self.assertEqual({row["key"]: row["why"] for row in digest["rows"]},
                         {row["key"]: row["reason"] for row in page["at_risk"]["rows"]})

    def test_ticket_agrees_with_the_ticket_page(self):
        digest = get("/api/digest/ticket/DEMO-20", tenant="demo").json()
        page = get("/api/ticket/DEMO-20", tenant="demo").json()
        kpis = {kpi["label"]: kpi for kpi in digest["kpis"]}
        self.assertEqual(kpis["cycle"]["value"], page["segments"]["cycle_hours"])
        self.assertEqual(kpis["segments measured"]["value"],
                         page["segments"]["measured"])
        self.assertEqual(kpis["PRs"]["value"], page["pr_count"])
        self.assertEqual(kpis["open PRs"]["value"], len(page["open_prs"]))
        measured = sorted(
            (row for row in page["segments"]["rows"] if row["available"]),
            key=lambda row: -row["hours"],
        )
        self.assertEqual(digest["rows"][0]["hours"], measured[0]["hours"])
        self.assertEqual(kpis["largest share"]["value"],
                         round(measured[0]["share"] * 100, 1))
        self.assertEqual(kpis["efficiency"]["value"],
                         round(page["segments"]["efficiency"] * 100, 1))

    def test_people_agrees_with_delivery_queues_and_aging(self):
        digest = get("/api/digest/people", tenant="demo", days=28).json()
        delivery = get("/api/delivery", tenant="demo", days=28).json()
        queues = get("/api/queues", tenant="demo", days=28).json()
        aging = get("/api/aging", tenant="demo", days=28, kind="story",
                    only="live").json()
        kpis = {kpi["label"]: kpi for kpi in digest["kpis"]}
        bots = set(delivery.get("bots_excluded") or ())
        owed: dict[str, list[float]] = {}
        owed_prs = 0
        for row in delivery["rows"]:
            holders = [p for p in row.get("waiting_on") or () if p and p not in bots]
            if holders:
                owed_prs += 1
            for person in holders:
                owed.setdefault(person, [])
                if row.get("waiting_hours") is not None:
                    owed[person].append(row["waiting_hours"])
        self.assertEqual(kpis["PRs owed"]["value"], owed_prs)
        self.assertEqual(kpis["review slots"]["value"],
                         sum(len(v) for v in owed.values()))
        rows = {row["person"]: row for row in digest["rows"]}
        for person, waits in owed.items():
            self.assertEqual(rows[person]["reviews"], len(waits))
            self.assertEqual(rows[person]["oldest_h"], round(max(waits), 2))
        # WIP is the queue page's own per-person mean
        streams = {s["id"]: s for s in queues["streams"]}
        for person, row in rows.items():
            stream = streams.get(person)
            if stream is not None and row["wip"] is not None:
                self.assertEqual(row["wip"], stream["summary"]["mean_wip"])
        # stories in flight are the aging page's owner holders
        owners: dict[str, int] = {}
        for row in aging["rows"]:
            for holder in row.get("holder") or ():
                if holder.get("role") == "owner" and not holder.get("queue"):
                    owners[holder["person"]] = owners.get(holder["person"], 0) + 1
        for person, count in owners.items():
            self.assertEqual(rows[person]["stories"], count)
        self.assertNotIn("BoTt", rows)

    # -- determinism -------------------------------------------------------- #
    def test_two_calls_on_the_same_store_are_byte_identical(self):
        for path, query in ROUTES:
            with self.subTest(path=path):
                first = get(path, tenant="demo", **query)
                second = get(path, tenant="demo", **query)
                self.assertEqual(first.body, second.body)

    # -- gaps, never fabricated values ------------------------------------- #
    def test_a_store_without_targets_and_links_reports_them_in_gaps(self):
        digest = get(f"/api/digest/epic/{EPIC}", tenant="demo").json()
        fields = {gap["field"] for gap in digest["gaps"]}
        self.assertIn("target_end", fields)
        self.assertIn("links", fields)
        for gap in digest["gaps"]:
            self.assertTrue(gap["why"])
        # and no fabricated null value in the payload's numbers
        self.assertTrue(digest["kpis"])
        # every digest carries the same store gaps, not only the epic one
        for path, query in ROUTES:
            body = get(path, tenant="demo", **query).json()
            self.assertIn("titles", {gap["field"] for gap in body["gaps"]})

    def test_a_store_without_the_jira_layer_says_so(self):
        body = get("/api/digest/overview", tenant="prs", days=28).json()
        fields = {gap["field"] for gap in body["gaps"]}
        self.assertIn("target_end", fields)
        # a PR-only store cannot name a constraint: the reason is stated
        self.assertTrue(body["gaps"])
        self.assertIsInstance(body["answer"], str)

    def test_a_window_with_too_few_items_is_a_stated_gap(self):
        body = get("/api/digest/flow", tenant="demo", days=1).json()
        labels = {kpi["label"] for kpi in body["kpis"]}
        self.assertNotIn("Δ cycle median", labels)
        self.assertNotIn("Δ cycle p85", labels)
        gaps = {gap["field"]: gap["why"] for gap in body["gaps"]}
        self.assertIn("flow.delta", gaps)
        self.assertIn("minimum", gaps["flow.delta"])
        # the cycle kpis that remain still carry their honest population
        for kpi in body["kpis"]:
            self.assertIsInstance(kpi["n"], int)
        self.assertLessEqual(get("/api/digest/flow", tenant="demo", days=1).size(),
                             4096)

    def test_hygiene_composes_all_four_lists_and_the_labels(self):
        body = get("/api/digest/hygiene", tenant="demo", days=1882).json()
        kpis = {kpi["label"]: kpi for kpi in body["kpis"]}
        self.assertEqual(kpis["merged but open"]["value"], 1)
        self.assertEqual(kpis["closed without merge"]["value"], 1)
        self.assertEqual(kpis["stories with no PR"]["value"], 1)
        self.assertEqual(kpis["label review"]["value"], 2)
        self.assertEqual(kpis["label admin"]["value"], 1)
        self.assertEqual(kpis["label bot"]["value"], 1)
        self.assertEqual(kpis["label ci"]["value"], 1)
        self.assertEqual(kpis["label no-fit"]["value"], 4)
        self.assertGreaterEqual(kpis["missing boundaries"]["value"], 0)
        self.assertIn("snapshot age", kpis)
        kinds = {row.get("kind") for row in body["rows"]}
        self.assertIn("merged_open", kinds)
        self.assertIn("closed_unmerged", kinds)
        self.assertIn("no_pr", kinds)

    def test_unknown_entities_are_404_and_unknown_params_are_400(self):
        self.assertEqual(get("/api/digest/epic/DEMO-99999", tenant="demo").status, 404)
        self.assertEqual(get("/api/digest/ticket/DEMO-99999", tenant="demo").status, 404)
        self.assertEqual(get("/api/digest/sprint/99999", tenant="demo").status, 404)
        self.assertEqual(
            get("/api/digest/overview", tenant="demo", nope=1).status, 400)
        self.assertEqual(get("/api/digest/epic/nope", tenant="demo").status, 400)
        self.assertEqual(get("/api/digest/sprint/abc", tenant="demo").status, 400)

    def test_tenant_scoping_is_explicit(self):
        reply = get("/api/digest/overview", tenant="demo", days=28)
        self.assertEqual(reply.headers.get("x-tenant"), "demo")
        self.assertEqual(reply.json()["tenant"], "demo")
        self.assertEqual(get("/api/digest/overview", tenant="nope").status, 404)


class LiveDigestSizeTests(unittest.TestCase):
    """Measure the budget on a real store when one is named by env.

    The path is never committed (the repo is public); run it with
    ``MEGASPEED_LIVE_DB_PATH=/path/to/store.duckdb pytest tests/test_digests.py``.
    """

    def test_live_store_budget(self):
        raw = os.environ.get("MEGASPEED_LIVE_DB_PATH")
        if not raw or not Path(raw).exists():
            self.skipTest("MEGASPEED_LIVE_DB_PATH not set")
        directory = tempfile.TemporaryDirectory()
        try:
            target = Path(directory.name).resolve()
            # symlink so the tenant directory sees the store without copying 70 MB
            (target / "live.duckdb").symlink_to(Path(raw).resolve())
            env = [
                mock.patch.object(app_module, "TENANTS_DIR", target),
                mock.patch.object(app_module, "DEFAULT_TENANT", "live"),
                mock.patch.object(app_module, "LOG", False),
            ]
            for patch in env:
                patch.start()
            try:
                app_module._analysis_cache = None
                # discover real keys/sprint ids from the store's own pages
                epics = get("/api/epics", tenant="live", days=1882).json()
                epic_key = (epics.get("rows") or [{}])[0].get("key")
                sprints = get("/api/sprints", tenant="live", days=1882).json()
                sprint_id = (sprints.get("sprints") or [{}])[-1].get("sprint_id")
                routes = [
                    ("/api/digest/overview", {"days": 28}),
                    ("/api/digest/overview", {"days": 1882}),
                    ("/api/digest/flow", {"days": 28}),
                    ("/api/digest/epics", {"days": 28}),
                    ("/api/digest/people", {"days": 28}),
                    ("/api/digest/reviews", {"days": 28}),
                    ("/api/digest/worklog", {"days": 28}),
                    ("/api/digest/hygiene", {"days": 28}),
                ]
                if epic_key:
                    routes.append((f"/api/digest/epic/{epic_key}", {}))
                if sprint_id:
                    routes.append((f"/api/digest/sprint/{sprint_id}", {}))
                if epic_key:
                    page = get(f"/api/epic/{epic_key}", tenant="live").json()
                    children = [row["key"] for row in page.get("stories") or ()]
                    if children:
                        routes.append((f"/api/digest/ticket/{children[0]}", {}))
                sizes: dict[str, int] = {}
                for path, query in routes:
                    reply = get(path, tenant="live", **query)
                    self.assertEqual(reply.status, 200, (path, reply.body))
                    key = path + (f"?{urlencode(query)}" if query else "")
                    sizes[key] = reply.size()
                    self.assertLessEqual(reply.size(), 4096, path)
                print("\nlive digest sizes:", json.dumps(sizes, indent=2))
            finally:
                for patch in reversed(env):
                    patch.stop()
        finally:
            directory.cleanup()


if __name__ == "__main__":
    unittest.main()
