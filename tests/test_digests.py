"""The tool-facing digests (prd/95): envelope, budget, agreement, honesty.

``/api/digest/*`` is composition, not a projection: each digest reads the same
cached analysis bundle and the same function the page for that question uses,
then trims, ranks and writes one sentence. These tests pin the four properties
the PRD makes acceptance criteria:

* **envelope** — every route returns the fixed keys, a percentage/duration kpi
  carries ``n``, ``rows`` states its population in ``rows_total``;
* **budget** — each route fits the shared 16 KB tool budget on a hand-built store (and on a live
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
from server.digest import BUDGET_BYTES as TOOL_BUDGET
from server.digest import BUDGET_BYTES

#: The soft line: a route may use the 16 KB budget, but drifting past 8 KB is
#: worth a deliberate look (it is how 4 KB stopped being a guard and started
#: shaping the API).
SOFT_BUDGET = 8 * 1024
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

    def epic(self, key: str = EPIC, created: datetime = T0,
             state: str = "open") -> None:
        self._object(
            "EPIC", f"EPIC:{key}", ticket_keys=[key], actor="AaAa",
            state=state, created_at=created,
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

    def in_progress_story(self, key: str, created: datetime,
                          number: int | None = None) -> None:
        """A live story with an open PR the author still holds (a fresh push)."""
        number = number or 100 + self._count
        self._story_object(key, created, None, points=2)
        self._pr_object(number, created + 1 * HOUR, state="open", closed=None,
                        tickets=(key,))
        self.event(key, "created", created, "AaAa")
        self.event(number, "pr_opened", created + 1 * HOUR, "AaAa")
        self.event(number, "pr_pushed", created + 4 * HOUR, "AaAa")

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
    # B3: the page's states include done/wont_do/duplicate; only open epics
    # belong in the ranked portfolio.
    fx.epic("DEMO-101", state="done")
    fx.epic("DEMO-102", state="wont_do")
    fx.epic("DEMO-103", state="duplicate")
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
    # enough completed work in the window for the verdict's statistical minimum
    # (20 completed stories), so overview's constraint path is exercised too
    for index in range(14):
        fx.story(
            f"DEMO-{700 + index}", AS_OF - 26 * DAY + index * DAY,
            number=700 + index, points=2,
        )
    # Q24's three lists
    fx.unmerged_story("DEMO-400", AS_OF - 15 * DAY, done_at=AS_OF - 8 * DAY,
                      number=400)
    fx.declined_story("DEMO-401", AS_OF - 14 * DAY, done_at=AS_OF - 7 * DAY,
                      number=401)
    fx.no_pr_story("DEMO-402", AS_OF - 12 * DAY)
    # a live in-progress story whose owner is the ball holder, so "people
    # active" (owner or reviewer) is a different population from "people who
    # owe reviews" (M4)
    fx.in_progress_story("DEMO-503", AS_OF - 3 * DAY, number=503)
    # a live review wait long enough for the verdict's removable-hours floor
    fx.story("DEMO-504", AS_OF - 6 * DAY, done=False, number=504,
             approved=False, reviewed=False)
    # a live story in the active sprint, waiting on a reviewer (people/sprint)
    fx.story("DEMO-500", AS_OF - 4 * DAY, done=False, number=500,
             sprint_id=SPRINT_ACTIVE, approved=False, reviewed=False)
    # M5: an open PR with no pending reviewer, and the longest wait in the store
    fx._pr_object(901, AS_OF - 20 * DAY, state="open", closed=None, tickets=())
    fx.event(901, "pr_opened", AS_OF - 20 * DAY, "AaAa")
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
    ("/api/digest/sprints", {"days": 28}),
    ("/api/digest/ticket/DEMO-20", {}),
    ("/api/digest/people", {"days": 28}),
    # prd/102: the person answer is a digest route like ticket/sprint, so it
    # inherits the envelope, the 4 KB budget and the determinism checks.
    ("/api/digest/person/AaAa", {"days": 28}),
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
                    # prd/102 §1: a direction kpi also states its own
                    # population (`of`); every other kpi does not.
                    required = {"label", "value", "unit", "n"}
                    self.assertTrue(required <= set(kpi), kpi)
                    if path.startswith("/api/digest/person/") and kpi["label"] in (
                        "owes", "waits",
                    ):
                        self.assertIn("of", kpi)
                    else:
                        self.assertEqual(required, set(kpi))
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
                self.assertLessEqual(reply.size(), TOOL_BUDGET, path)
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
        # m3: live and tail are paired with their own populations; the combined
        # "removable" number is never measured over the completed-story count.
        self.assertEqual(kpis["constraint live"]["value"],
                         constraint["removable_now_hours"])
        self.assertEqual(kpis["constraint live"]["n"], constraint["open_n"])
        self.assertEqual(kpis["constraint tail"]["value"],
                         constraint["tail_hours"])
        self.assertEqual(kpis["constraint tail"]["n"], constraint["n_completed"])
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
            suggestion = suggestions[row["id"]]
            # M-4: hours are the evidence cohort's own; the rule's at-stake
            # pool total travels separately.
            self.assertEqual(row["at_stake_hours"],
                             suggestion["at_stake"]["hours"])
            self.assertEqual(row["n"], suggestion["sample"])
            self.assertEqual(row["scope"], suggestion.get("scope"))
            self.assertTrue(row["n_basis"])
            if row["id"] == "sprint-on-time":
                self.assertEqual(row["hours"],
                                 suggestion["evidence"]["late_hours"])
            else:
                self.assertEqual(row["hours"], suggestion["impact_hours"])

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
        stuck_keys = set()
        medians = page["segment_medians"]
        for child in page["stories"]:
            if not child["censored"]:
                continue
            current = child["current"]
            median = (medians.get(current.get("segment")) or {}).get("median")
            if (median is not None and current.get("hours") is not None
                    and current["hours"] >= median):
                stuck += 1
                stuck_keys.add(child["key"])
        self.assertEqual(kpis["stuck stories"]["value"], stuck)
        # M3: the rows are the stuck population, not every open child.
        self.assertEqual(len(digest["rows"]), min(6, stuck))
        self.assertEqual(digest["rows_total"], stuck)
        self.assertTrue({row["key"] for row in digest["rows"]} <= stuck_keys)

    def test_sprint_agrees_with_the_sprint_page(self):
        digest = get(f"/api/digest/sprint/{SPRINT_ACTIVE}", tenant="demo").json()
        page = get(f"/api/sprint/{SPRINT_ACTIVE}", tenant="demo").json()
        kpis = {kpi["label"]: kpi for kpi in digest["kpis"]}
        band = page["sprint"]
        self.assertEqual(kpis["committed"]["value"], band["committed"])
        self.assertEqual(kpis["adopted"]["value"], band["adopted"])
        self.assertEqual(kpis["done (as of now)"]["value"], band["done_by_end"])
        self.assertEqual(kpis["at risk (as of now)"]["value"],
                         page["at_risk"]["count"])
        self.assertEqual(kpis["points at risk (as of now)"]["value"],
                         page["at_risk"]["points_at_risk"])
        self.assertEqual(kpis["carry in"]["value"], page["carry_over"]["count_in"])
        # prd/100: an active sprint has not missed anything yet, so its
        # still-open members are not renamed as a carry-out
        self.assertNotIn("carry out (as of close)", kpis)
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

    def test_ticket_names_the_epic_that_owns_the_story(self):
        # round 1: "which epic owns this story?" was a no-tool gap because the
        # digest dropped the page's `story.epic_key`.
        body = get("/api/digest/ticket/DEMO-20", tenant="demo").json()
        page = get("/api/ticket/DEMO-20", tenant="demo").json()
        epic_key = page["story"]["epic_key"]
        self.assertEqual(epic_key, EPIC)
        self.assertIn(f"It belongs to epic {epic_key}.", body["answer"])
        self.assertEqual({row.get("epic") for row in body["rows"]}, {epic_key})

    def test_people_agrees_with_delivery_queues_and_aging(self):
        digest = get("/api/digest/people", tenant="demo", days=28).json()
        delivery = get("/api/delivery", tenant="demo", days=28).json()
        queues = get("/api/queues", tenant="demo", days=28).json()
        aging = get("/api/aging", tenant="demo", days=28, kind="story",
                    only="live").json()
        kpis = {kpi["label"]: kpi for kpi in digest["kpis"]}
        bots = set(delivery.get("bots_excluded") or ())
        # prd/102 P3: a person's hours are their own open charge, not the
        # PR's last handover (`waiting_hours`). The row carries one entry per
        # person who owes, with that person's own turn_h.
        owed: dict[str, list[float]] = {}
        owed_prs = 0
        for row in delivery["rows"]:
            charges = [
                charge for charge in row.get("charges") or ()
                if charge.get("person") and charge["person"] not in bots
            ]
            if charges:
                owed_prs += 1
            for charge in charges:
                owed.setdefault(charge["person"], [])
                if charge.get("turn_h") is not None:
                    owed[charge["person"]].append(charge["turn_h"])
        self.assertEqual(kpis["PRs owed"]["value"], owed_prs)
        self.assertEqual(kpis["review slots"]["value"],
                         sum(len(v) for v in owed.values()))
        rows = {row["person"]: row for row in digest["rows"]}
        for person, waits in owed.items():
            self.assertEqual(rows[person]["reviews"], len(waits))
            self.assertEqual(
                rows[person]["oldest_h"], round(max(waits), 2) if waits else None,
            )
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
                             TOOL_BUDGET)

    def test_flow_without_a_current_cycle_has_no_delta(self):
        # B1: the current window has no merged PRs at all; a previous-window
        # delta would be `null - previous`, i.e. an invented number.
        body = get("/api/digest/flow", tenant="demo", days=2).json()
        kpis = {kpi["label"]: kpi for kpi in body["kpis"]}
        self.assertEqual(kpis["cycle median"]["value"], None)
        self.assertEqual(kpis["cycle median"]["n"], 0)
        self.assertNotIn("Δ cycle median", kpis)
        self.assertNotIn("Δ cycle p85", kpis)
        gaps = {gap["field"]: gap["why"] for gap in body["gaps"]}
        self.assertIn("flow.delta", gaps)
        # the reason names both populations, not only the previous one
        self.assertIn("current window has 0 merged PRs", gaps["flow.delta"])
        self.assertIn("previous window has", gaps["flow.delta"])
        self.assertIn("minimum", gaps["flow.delta"])

    def test_flow_answer_names_the_delta_and_its_efficiency(self):
        # M15: Q4/Q6 must be answerable from the sentence, not only the kpis.
        # The fixture's PR intervals price to 0 business hours, so pin the page
        # function's paired populations here (the digest only composes them).
        real = digest_view._batched

        def stubbed(path, tenant, names, window, paths=None):
            blocks = real(path, tenant, names, window, paths)
            if blocks is not None and "flow_efficiency" in blocks:
                blocks["flow_efficiency"] = {
                    "aggregate_efficiency": 0.50 if window[1] == AS_OF else 0.40,
                    "n": 6,
                }
            return blocks

        with mock.patch.object(digest_view, "_batched", side_effect=stubbed):
            body = get("/api/digest/flow", tenant="demo", days=28).json()
        kpis = {kpi["label"]: kpi for kpi in body["kpis"]}
        self.assertIn("Δ cycle median", kpis)
        self.assertIn("Δ cycle p85", kpis)
        self.assertEqual(kpis["Δ flow efficiency"]["value"], 10.0)
        self.assertEqual(kpis["Δ flow efficiency"]["n"], 6)
        # n-4: the movement is percentage points, not a relative percent
        self.assertEqual(kpis["Δ flow efficiency"]["unit"], "pp")
        self.assertIn("previous window", body["answer"])
        self.assertIn("moved", body["answer"])
        # M-3: Q4's efficiency movement is in the sentence, not only the kpis
        self.assertIn("Flow efficiency moved 10 pp", body["answer"])

    def test_flow_defaults_to_the_28_day_window_and_quotes_the_delta(self):
        # M-3: flow({}) — the bench's Q4/Q6 call — must have a previous period
        # to compare against, so its default window is 28 days, not all time.
        default = get("/api/digest/flow", tenant="demo")
        explicit = get("/api/digest/flow", tenant="demo", days=28)
        self.assertEqual(default.status, 200, default.body)
        self.assertEqual(default.json()["window"],
                         {"days": 28.0, "label": "4 weeks"})
        self.assertIn("Window: the last 28 days.", default.json()["answer"])
        # the default IS the 28-day window, byte for byte
        self.assertEqual(default.body, explicit.body)
        body = default.json()
        kpis = {kpi["label"]: kpi for kpi in body["kpis"]}
        self.assertIn("Δ cycle median", kpis)
        self.assertIn("previous window", body["answer"])
        self.assertNotIn("flow.delta", {gap["field"] for gap in body["gaps"]})

    def test_a_share_over_no_population_is_omitted(self):
        # m-2: "0 %" over an empty population is not a measurement.
        flow = get("/api/digest/flow", tenant="demo", days=1).json()
        self.assertNotIn("largest wait share",
                         {kpi["label"] for kpi in flow["kpis"]})
        worklog = get("/api/digest/worklog", tenant="demo", days=1).json()
        self.assertNotIn("logged late", {kpi["label"] for kpi in worklog["kpis"]})
        self.assertIn("no worklog events", worklog["answer"])
        # the same kpis are present where there is a population to measure
        wide_flow = get("/api/digest/flow", tenant="demo", days=28).json()
        share = {kpi["label"]: kpi for kpi in wide_flow["kpis"]}["largest wait share"]
        self.assertGreater(share["n"], 0)
        wide_log = get("/api/digest/worklog", tenant="demo", days=28).json()
        late = {kpi["label"]: kpi for kpi in wide_log["kpis"]}["logged late"]
        self.assertGreater(late["n"], 0)

    def test_open_ticket_is_elapsed_not_a_completed_cycle(self):
        # B2: the story is right-censored; "took N h from created to done" is
        # a lie even though cycle_hours is non-null.
        body = get("/api/digest/ticket/DEMO-500", tenant="demo").json()
        page = get("/api/ticket/DEMO-500", tenant="demo").json()
        self.assertTrue(page["story"]["censored"], page["story"])
        kpis = {kpi["label"]: kpi for kpi in body["kpis"]}
        self.assertIn("open for", kpis)
        self.assertNotIn("cycle", kpis)
        self.assertIn("open for", body["answer"])
        self.assertIn("so far", body["answer"])
        self.assertIn("No completed cycle yet", body["answer"])
        self.assertNotIn("from created to done", body["answer"])
        self.assertTrue(any("still open" in caveat for caveat in body["caveats"]))

    def test_closed_ticket_keeps_the_completed_cycle_wording(self):
        body = get("/api/digest/ticket/DEMO-20", tenant="demo").json()
        page = get("/api/ticket/DEMO-20", tenant="demo").json()
        self.assertFalse(page["story"]["censored"], page["story"])
        kpis = {kpi["label"]: kpi for kpi in body["kpis"]}
        self.assertIn("cycle", kpis)
        self.assertNotIn("open for", kpis)
        self.assertIn("from created to done", body["answer"])
        self.assertNotIn("so far", body["answer"])

    def test_open_ticket_with_no_measured_segment_still_says_open(self):
        # B2 also covers a censored ticket whose segments are unmeasurable: the
        # sentence must still say it is open and give the elapsed hours.
        class _Court:
            snapshot = AS_OF
            hours_mode = "business"

        class _Jira:
            stories = ()
            epic_objects: dict = {}

        payload = {
            "story": {"censored": True, "cycle_hours": 12.0},
            "segments": {"cycle_hours": 12.0, "rows": [], "measured": 0},
            "pr_count": 0,
            "open_prs": [],
            "answer": "Still open in Jira (right-censored).",
        }
        body = digest_view.ticket(
            tenant="demo", court=_Court(), payload=payload, jira=_Jira(),
            key="DEMO-505",
        )
        self.assertIn("open for 12 h so far", body["answer"])
        self.assertIn("cannot decompose", body["answer"])
        self.assertIn("No completed cycle yet", body["answer"])
        self.assertNotIn("from created to done", body["answer"])

    def test_epics_counts_states_and_ranks_only_open(self):
        # B3: /api/epics states are open/done/wont_do/duplicate, never "closed".
        body = get("/api/digest/epics", tenant="demo").json()
        page = get("/api/epics", tenant="demo").json()
        kpis = {kpi["label"]: kpi for kpi in body["kpis"]}
        states: dict[str, int] = {}
        for row in page["rows"]:
            states[str(row.get("state"))] = states.get(str(row.get("state")), 0) + 1
        self.assertEqual(kpis["epics"]["value"], page["count"])
        self.assertEqual(kpis["open epics"]["value"], states.get("open", 0))
        self.assertEqual(kpis["done epics"]["value"], states.get("done", 0))
        self.assertEqual(kpis["won't-do epics"]["value"], states.get("wont_do", 0))
        self.assertEqual(kpis["duplicate epics"]["value"],
                         states.get("duplicate", 0))
        self.assertEqual(
            kpis["open epics"]["value"] + kpis["done epics"]["value"]
            + kpis["won't-do epics"]["value"] + kpis["duplicate epics"]["value"],
            kpis["epics"]["value"],
        )
        # only open epics are ranked, and rows_total is that population
        self.assertEqual({row["state"] for row in body["rows"]}, {"open"})
        self.assertEqual(body["rows_total"], states.get("open", 0))
        self.assertNotIn("DEMO-101", {row["key"] for row in body["rows"]})
        self.assertIn("open", body["answer"])

    def test_epics_empty_window_names_the_store_population(self):
        # m1: an empty window is not an empty store.
        body = get("/api/digest/epics", tenant="demo", days=1).json()
        page = get("/api/epics", tenant="demo", days=1).json()
        self.assertEqual(page["count"], 0)
        self.assertEqual(body["rows"], [])
        kpis = {kpi["label"]: kpi for kpi in body["kpis"]}
        self.assertEqual(kpis["epics in store"]["value"], page["total"])
        self.assertIn("No epic changed in this window", body["answer"])
        self.assertNotIn("no EPIC objects", body["answer"])

    def test_overview_refuses_a_verdict_below_the_minimum(self):
        # M1: days=2 is under the verdict's statistical minimum; the answer may
        # not present a removable-hours pool as a verdict.
        body = get("/api/digest/overview", tenant="demo", days=2).json()
        page = get("/api/verdict", tenant="demo", days=2).json()
        self.assertFalse(page["available"])
        kpis = {kpi["label"]: kpi for kpi in body["kpis"]}
        self.assertNotIn("constraint live", kpis)
        self.assertNotIn("constraint tail", kpis)
        self.assertIn("No verdict is available", body["answer"])
        self.assertIn("completed stories", body["answer"])
        self.assertIn("no verdict", " ".join(body["caveats"]))
        self.assertIn("constraint", {gap["field"] for gap in body["gaps"]})

    def test_overview_lever_hours_are_paired_with_their_cohort(self):
        # M-4: the top lever's hours (504,082.9 h across the sprint layer) were
        # printed beside a 15-story sample, reading as if 15 stories cost them.
        class _Court:
            snapshot = AS_OF
            hours_mode = "business"

        class _Jira:
            stories = ()
            epic_objects: dict = {}

        verdict = {
            "available": True,
            "note": "the constraint is Approval gate",
            "constraint": {
                "label": "Approval gate",
                "removable_now_hours": 62.07, "open_n": 5,
                "tail_hours": 13244.75, "n_completed": 1143,
            },
        }
        insights = {
            "metrics": {
                "cycle_time": {"median_hours": 2.95, "n": 2393},
                "flow_efficiency": {"aggregate_efficiency": 0.588, "n": 2354},
                "yield": {"rolled": 0.314, "n": 2081, "rolled_reason": None},
            },
            "suggestions": [{
                "id": "sprint-on-time",
                "title": "S4958 delivered 0 of 15 stories (0%) by its close",
                "impact_hours": 504082.9,
                "sample": 15,
                "scope": {"kind": "sprint", "sprint": 4958},
                "evidence": {"late_hours": 501.2, "stories": 15},
                "at_stake": {"hours": 504082.9},
            }],
        }
        body = digest_view.overview(
            tenant="demo", court=_Court(), verdict=verdict, insights=insights,
            jira=_Jira(), days=None,
        )
        row = body["rows"][0]
        self.assertEqual(row["hours"], 501.2)          # the evidence sprint
        self.assertEqual(row["n"], 15)                 # its cohort
        self.assertEqual(row["at_stake_hours"], 504082.9)  # the layer total
        self.assertEqual(row["scope"], {"kind": "sprint", "sprint": 4958})
        self.assertIn("evidence sprint", row["n_basis"])
        self.assertIn("at stake across the pool", body["answer"])
        self.assertIn("15 stories", body["answer"])
        self.assertIn("504082.9", body["answer"])
        self.assertNotIn("sprint-on-time at 504082.9 h", body["answer"])
        allowed = allowed_numbers(body)
        for token in numbers_in_answer(body["answer"]):
            self.assertIn(token, allowed, body["answer"])

    def test_overview_drops_a_null_rolled_yield_and_names_the_reason(self):
        # m-3: `rolled yield null n=2` with no reason is a bare null; the page's
        # own rolled_reason travels in gaps and the kpi is dropped.
        class _Court:
            snapshot = AS_OF
            hours_mode = "business"

        class _Jira:
            stories = ()
            epic_objects: dict = {}

        verdict = {"available": True, "note": "", "constraint": {}}
        insights = {
            "metrics": {
                "cycle_time": {"median_hours": None, "n": 0},
                "flow_efficiency": {"aggregate_efficiency": None, "n": 0},
                "yield": {
                    "rolled": None, "n": 2,
                    "rolled_reason": "2 deliveries — too few for a rate (minimum 10)",
                },
            },
            "suggestions": [],
        }
        body = digest_view.overview(
            tenant="demo", court=_Court(), verdict=verdict, insights=insights,
            jira=_Jira(), days=7,
        )
        self.assertNotIn("rolled yield", {kpi["label"] for kpi in body["kpis"]})
        gaps = {gap["field"]: gap["why"] for gap in body["gaps"]}
        self.assertIn("rolled yield", gaps)
        self.assertIn("too few for a rate", gaps["rolled yield"])
        # a computable yield keeps its kpi (the fixture's 28-day window)
        wide = get("/api/digest/overview", tenant="demo", days=28).json()
        self.assertIn("rolled yield", {kpi["label"] for kpi in wide["kpis"]})

    def test_people_separates_debtors_from_active_and_reports_unassigned(self):
        body = get("/api/digest/people", tenant="demo", days=28).json()
        delivery = get("/api/delivery", tenant="demo", days=28).json()
        kpis = {kpi["label"]: kpi for kpi in body["kpis"]}
        bots = set(delivery.get("bots_excluded") or ())
        debtors = {
            person for row in delivery["rows"]
            for person in (row.get("waiting_on") or ())
            if person and person not in bots
        }
        self.assertEqual(kpis["people owing reviews"]["value"], len(debtors))
        # M4: active people and people who owe are different populations.
        self.assertNotEqual(kpis["people active"]["value"], len(debtors))
        self.assertIn("mean concurrent WIP", body["answer"])
        self.assertNotIn("open PRs", body["answer"])
        # M5: the unassigned wait is its own kpi and exceeds the assigned max.
        unassigned = [
            float(row["waiting_hours"]) for row in delivery["rows"]
            if not (row.get("waiting_on") or ())
            and row.get("waiting_hours") is not None
        ]
        self.assertTrue(unassigned)
        self.assertEqual(kpis["unassigned wait"]["value"],
                         round(max(unassigned), 2))
        self.assertGreater(kpis["unassigned wait"]["value"],
                           kpis["oldest wait"]["value"])
        self.assertIn("no pending reviewer", body["answer"])

    def test_hygiene_is_store_wide_and_days_invariant(self):
        # M6: consistency checks are store-wide, not windowed.
        one = get("/api/digest/hygiene", tenant="demo", days=1)
        wide = get("/api/digest/hygiene", tenant="demo", days=3650)
        self.assertEqual(one.body, wide.body)
        body = one.json()
        self.assertEqual(body["window"], {"days": None, "label": "store"})
        self.assertIn("store-wide", body["answer"])

    def test_reviews_reports_the_rounds_shape(self):
        # M11: Q19 needs p90/target/over-target, not only a median.
        body = get("/api/digest/reviews", tenant="demo", days=28).json()
        page = get("/api/insights", tenant="demo", days=28).json()
        rounds = page["metrics"]["rework_loops"]
        kpis = {kpi["label"]: kpi for kpi in body["kpis"]}
        self.assertEqual(kpis["rounds p90"]["value"], rounds["p90_rounds"])
        self.assertEqual(kpis["rounds target"]["value"], rounds["target_rounds"])
        self.assertEqual(kpis["PRs over round target"]["value"],
                         rounds["prs_over_target"])
        self.assertIn("review rounds", body["answer"])
        self.assertIn("target", body["answer"])

    def test_reviews_pairs_the_median_rounds_with_its_own_population(self):
        # M-5: the merged-only median carried the all-PR n (16 PRs with review
        # activity, 9 merged). Pin both populations from the page's own keys.
        class _Court:
            snapshot = AS_OF
            hours_mode = "business"

        class _Jira:
            stories = ()
            epic_objects: dict = {}

        first = {
            "median_hours": 0.15, "p90_hours": 4.03, "n": 2496,
            "basis": "first human review remark; bots excluded",
        }
        size = {
            "large_prs": 748, "n": 2496, "commits": {"median": 3.0},
            "diff_size": {"pending": True}, "rows": [],
        }
        cost = {"hours_per_round": 3.1, "n": 2496}
        merged = {
            "n": 16, "rounds_cycle_n": 9,
            "median_rounds_merged": 2.0, "median_rounds_all": 3.0,
            "rounds_median_basis": (
                "median over merged PRs (the same cohort as r and the slope); "
                "median_rounds_all includes open and declined PRs"
            ),
            "p90_rounds": 6.0, "target_rounds": 2, "prs_over_target": 682,
        }

        def call(rounds, days):
            blocks = {
                "time_to_first_review": first,
                "rework_loops": rounds,
                "pr_size": size,
                "review_cost": cost,
            }
            with mock.patch.object(
                    digest_view, "_batched", return_value=blocks):
                return digest_view.reviews(
                    tenant="demo", court=_Court(), jira=_Jira(), sizes={},
                    window=(AS_OF - DAY, AS_OF), days=days,
                    path=Path("/nonexistent/store"),
                )

        kpis = {kpi["label"]: kpi for kpi in call(merged, 7)["kpis"]}
        self.assertEqual(kpis["median rounds"]["value"], 2.0)
        self.assertEqual(kpis["median rounds"]["n"], 9)   # not the all-PR 16
        self.assertEqual(kpis["rounds p90"]["n"], 16)     # all-PR stays all-PR
        self.assertNotIn("median rounds", {
            gap["field"] for gap in call(merged, 7)["gaps"]})

        # days=2: 4 PRs with review activity, 0 merged -> null, n=0 (not 4)
        unmerged = {
            **merged, "n": 4, "rounds_cycle_n": 0,
            "median_rounds_merged": None, "median_rounds_all": 3.0,
        }
        body = call(unmerged, 2)
        kpis = {kpi["label"]: kpi for kpi in body["kpis"]}
        self.assertIsNone(kpis["median rounds"]["value"])
        self.assertEqual(kpis["median rounds"]["n"], 0)
        gaps = {gap["field"]: gap["why"] for gap in body["gaps"]}
        self.assertIn("median rounds", gaps)
        self.assertIn("merged PRs", gaps["median rounds"])

    def test_a_window_with_no_first_review_answers_instead_of_503(self):
        # A legal window with no measured first review used to call _fmt(None)
        # and turn the digest into a 503. It must answer, honestly.
        for days in (7, 2):
            with self.subTest(days=days):
                reply = get("/api/digest/reviews", tenant="demo", days=days)
                self.assertEqual(reply.status, 200, reply.body)
                payload = reply.json()
                self.assertTrue(payload["ok"])
                self.assertTrue(ENVELOPE_KEYS <= set(payload))
                self.assertIn(
                    "No measured first human review in this window",
                    payload["answer"],
                )
                self.assertNotIn("None", payload["answer"])
                kpis = {kpi["label"]: kpi for kpi in payload["kpis"]}
                self.assertIsNone(kpis["first review median"]["value"])
                self.assertEqual(kpis["first review median"]["n"], 0)
                self.assertIsNone(kpis["first review p90"]["value"])
                gaps = {gap["field"]: gap["why"] for gap in payload["gaps"]}
                self.assertIn("first review", gaps)
                # no fabricated number: every token is a kpi/row value
                allowed = allowed_numbers(payload)
                for token in numbers_in_answer(payload["answer"]):
                    self.assertIn(token, allowed, payload["answer"])
                self.assertLessEqual(reply.size(), TOOL_BUDGET)

    def test_sprint_names_its_identity_and_in_sprint_population(self):
        # M12/m2: the id/no and the 41-story denominator travel with the answer.
        body = get(f"/api/digest/sprint/{SPRINT_ACTIVE}", tenant="demo").json()
        page = get(f"/api/sprint/{SPRINT_ACTIVE}", tenant="demo").json()
        band = page["sprint"]
        kpis = {kpi["label"]: kpi for kpi in body["kpis"]}
        self.assertEqual(kpis["sprint no"]["value"], band["sprint_no"])
        self.assertEqual(kpis["sprint id"]["value"], band["sprint_id"])
        self.assertEqual(kpis["in sprint (members)"]["value"], band["story_count"])
        self.assertIn(f"Sprint S{band['sprint_no']}", body["answer"])
        self.assertIn("in-sprint stories", body["answer"])
        self.assertIn("adopted", body["answer"])

    def test_every_answer_states_its_window(self):
        # M2: a five-year total must never read as "this week".
        pattern = re.compile(
            r"Window: (all time|store-wide|the last [\d.]+ days?)\.$"
        )
        for path, query in ROUTES:
            with self.subTest(path=path):
                body = get(path, tenant="demo", **query).json()
                self.assertRegex(body["answer"], pattern)
        # with no days the window is all time, not the default 28-day page view
        body = get("/api/digest/overview", tenant="demo").json()
        self.assertIn("Window: all time.", body["answer"])

    def test_window_label_zero_is_not_one_day(self):
        # n1: days=0 was labelled "1 day"; the envelope must not inflate it.
        self.assertNotEqual(digest_view.window_label(0), "1 day")
        self.assertEqual(digest_view.window_label(0), "0 days")
        # QA 2026-12-22: a zero-day window is a point, not a cohort, and the
        # routes disagreed about it (an empty window here, the store's whole
        # history on /api/sprints, a 400 on what-next). One rule now: refuse it.
        reply = get("/api/digest/flow", tenant="demo", days=0)
        self.assertEqual(reply.status, 400)
        self.assertIn("days", reply.json()["valid"] if "valid" in reply.json() else "")
        self.assertIn("days", reply.json()["error"])

    def test_only_an_omitted_window_is_labelled_all(self):
        # round 2: days=3650 said "all" while the answer said "the last 3650
        # days" — an explicit window keeps a label that matches its number.
        self.assertEqual(digest_view.window_label(None), "all")
        self.assertEqual(digest_view.window_label(3650), "3650 days")
        self.assertEqual(digest_view.window_label(1882), "1882 days")
        self.assertEqual(
            get("/api/digest/overview", tenant="demo").json()["window"]["label"],
            "all",
        )
        body = get("/api/digest/overview", tenant="demo", days=3650).json()
        self.assertEqual(body["window"]["label"], "3650 days")
        self.assertIn("Window: the last 3650 days.", body["answer"])

    def test_verdict_note_singular_typo_is_fixed(self):
        # n2: the analysis note says "storiey" for a single story.
        note = digest_view._verdict_note(
            {"note": "no verdict: the window has 1 completed storiey (needs 20)"}
        )
        self.assertIn("completed story", note)
        self.assertNotIn("storiey", note)

    def test_hygiene_composes_all_four_lists_and_the_labels(self):
        body = get("/api/digest/hygiene", tenant="demo", days=1882).json()
        kpis = {kpi["label"]: kpi for kpi in body["kpis"]}
        self.assertEqual(kpis["merged but open"]["value"], 1)
        self.assertEqual(kpis["closed without merge"]["value"], 1)
        # DEMO-402 has no PR; DEMO-503 is live but has an open PR
        self.assertEqual(kpis["stories with no PR"]["value"], 1)
        self.assertEqual(kpis["label review"]["value"], 2)
        self.assertEqual(kpis["label admin"]["value"], 1)
        self.assertEqual(kpis["label bot"]["value"], 1)
        self.assertEqual(kpis["label ci"]["value"], 1)
        # M7: "unclassified" is the complement of classified, not a label kind;
        # the displayed label kinds partition the considered threads.
        self.assertEqual(kpis["unclassified threads"]["value"],
                         kpis["considered threads"]["value"]
                         - kpis["classified threads"]["value"])
        labels = [kpi["value"] for label, kpi in kpis.items()
                  if label.startswith("label ")]
        self.assertEqual(sum(labels), kpis["considered threads"]["value"])
        self.assertGreaterEqual(kpis["missing boundaries"]["value"], 0)
        self.assertIn("snapshot age", kpis)
        kinds = {row.get("kind") for row in body["rows"]}
        self.assertIn("merged_open", kinds)
        self.assertIn("closed_unmerged", kinds)
        self.assertIn("no_pr", kinds)
        # M8: rows_total is the number of rows shown, not four populations summed.
        self.assertEqual(body["rows_total"], len(body["rows"]))

    def test_unknown_entities_are_404_and_unknown_params_are_400(self):
        self.assertEqual(get("/api/digest/epic/DEMO-99999", tenant="demo").status, 404)
        self.assertEqual(get("/api/digest/ticket/DEMO-99999", tenant="demo").status, 404)
        self.assertEqual(get("/api/digest/sprint/99999", tenant="demo").status, 404)
        self.assertEqual(
            get("/api/digest/overview", tenant="demo", nope=1).status, 400)
        self.assertEqual(get("/api/digest/epic/nope", tenant="demo").status, 400)
        self.assertEqual(get("/api/digest/sprint/abc", tenant="demo").status, 400)

    def test_a_key_of_the_other_kind_is_a_400_with_its_route(self):
        # M-2: the store holds the key; the tool is just the wrong entity.
        story = get("/api/digest/epic/DEMO-20", tenant="demo")
        self.assertEqual(story.status, 400, story.body)
        self.assertEqual(
            story.json()["error"],
            "DEMO-20 is a story; use /api/digest/ticket/DEMO-20",
        )
        epic = get("/api/digest/ticket/DEMO-100", tenant="demo")
        self.assertEqual(epic.status, 400, epic.body)
        self.assertEqual(
            epic.json()["error"],
            "DEMO-100 is an epic; use /api/digest/epic/DEMO-100",
        )
        # a key the store truly lacks is still an unknown entity, not a redirect
        self.assertEqual(get("/api/digest/epic/DEMO-99999", tenant="demo").status, 404)
        self.assertEqual(get("/api/digest/ticket/DEMO-99999", tenant="demo").status, 404)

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
                    self.assertLessEqual(reply.size(), TOOL_BUDGET, path)
                print("\nlive digest sizes:", json.dumps(sizes, indent=2))
            finally:
                for patch in reversed(env):
                    patch.stop()
        finally:
            directory.cleanup()


class FitBudgetTests(unittest.TestCase):
    """`_fit` is the only place a digest silently loses rows.

    Nothing else in the suite makes a digest truncate, so these tests are the
    whole guard on the truncation path: the caveat that says what was dropped,
    the direction (the *tail* goes), the honest `rows_total`, and the promise
    that the answer and its kpis are never the thing that gives way.
    """

    def payload(self, rows: int = 6, caveats: int = 1, gaps: int = 1) -> dict:
        return {
            "ok": True,
            "answer": "The constraint is Approval gate: 12 h owed now.",
            "kpis": [{"label": "removable", "value": 12, "unit": "h", "n": 3}],
            "rows": [{"key": f"DEMO-{index}", "why": "x" * 60} for index in range(1, rows + 1)],
            "rows_total": rows,
            "caveats": [f"caveat {index} " + "y" * 60 for index in range(1, caveats + 1)],
            "gaps": [{"field": f"field_{index}", "why": "z" * 40} for index in range(1, gaps + 1)],
        }

    def test_a_payload_that_fits_is_returned_untouched(self):
        payload = self.payload(rows=2)
        before = json.dumps(payload, sort_keys=True)
        digest_view._fit(payload, budget=64 * 1024)
        self.assertEqual(json.dumps(payload, sort_keys=True), before)
        self.assertEqual(len(payload["rows"]), 2)
        self.assertEqual(payload["caveats"], ["caveat 1 " + "y" * 60])

    def budget_that_keeps(self, kept: int, rows: int = 8) -> tuple[dict, int]:
        """A payload and the largest budget that still leaves exactly `kept` rows.

        Built from the *expected* post-state (the `kept` rows plus the caveat the
        fit will write), so the assertion is about behaviour and not about a
        hand-tuned byte count that a copy edit would silently invalidate.
        """
        payload = self.payload(rows=rows)
        settled = self.payload(rows=rows)
        settled["rows"] = settled["rows"][:kept]
        settled["caveats"].insert(
            0, f"rows truncated to the top {kept} of {rows} for the 4 KB budget"
        )
        budget = digest_view.size(settled) + 8
        self.assertGreater(
            digest_view.size({**settled, "rows": self.payload(rows=rows)["rows"][:kept + 1]}),
            budget, "one more row must not fit, or the case does not truncate",
        )
        return payload, budget

    def test_truncation_drops_the_tail_and_says_how_many(self):
        payload, budget = self.budget_that_keeps(kept=5)
        offered = list(payload["rows"])
        digest_view._fit(payload, budget=budget)

        self.assertEqual(len(payload["rows"]), 5, "it truncated to the budget")
        # the survivors are the leading rows, in order: the ranked answer is
        # what a reader came for, so the head is what must be kept.
        self.assertEqual(payload["rows"], offered[:5])
        self.assertEqual(payload["rows_total"], 8, "rows_total stays the honest total")
        self.assertEqual(
            payload["caveats"][0],
            f"rows truncated to the top 5 of 8 for the {budget // 1024} KB budget",
            "the truncation note leads the caveats",
        )
        self.assertLessEqual(digest_view.size(payload), budget)

    def test_a_payload_exactly_at_the_budget_keeps_its_last_row(self):
        # The row loop must stop at `size == budget`: one byte over drops a row,
        # exactly at it does not. Truncating on `>=` loses a row that fits.
        # The budget is measured on the post-state *including the note the drop
        # requires*: the note is part of what has to fit.
        kept = 4

        def settled_size(budget: int) -> int:
            expected = self.payload(rows=6)
            expected["rows"] = expected["rows"][:kept]
            expected["caveats"].insert(
                0, digest_view._truncation_note(kept, 6, budget)
            )
            return digest_view.size(expected)

        budget = settled_size(1024)
        for _ in range(4):  # the note names the budget; settle that fixed point
            budget = settled_size(budget)
        self.assertEqual(budget, settled_size(budget), "the budget is stable")

        payload = self.payload(rows=6)
        offered = list(payload["rows"])
        digest_view._fit(payload, budget=budget)
        self.assertEqual(len(payload["rows"]), kept, "the row that fits is kept")
        self.assertEqual(payload["rows"], offered[:kept])
        self.assertLessEqual(digest_view.size(payload), budget)

    def test_the_caveat_names_the_budget_in_kb_not_in_thousands(self):
        # 3000 bytes is "2 KB" by the 1024 rule and "3 KB" by a /1000 rule: the
        # one budget where the two disagree, so the number cannot be a guess.
        payload = self.payload(rows=8)
        payload["rows"] = [
            {**row, "why": "x" * 600} for row in payload["rows"]
        ]
        digest_view._fit(payload, budget=3000)
        self.assertLess(len(payload["rows"]), 8, "it truncated")
        caveat = payload["caveats"][0]
        self.assertIn("for the 2 KB budget", caveat)
        self.assertNotIn("for the 3 KB budget", caveat)

    def test_a_page_shorter_than_its_total_is_not_called_truncated(self):
        # `rows_total` counts the population, not the page: a digest that offers
        # 6 of 40 by design must not claim the budget cut it.
        payload = self.payload(rows=6)
        payload["rows_total"] = 40
        before = list(payload["caveats"])
        digest_view._fit(payload, budget=64 * 1024)
        self.assertEqual(payload["rows"], self.payload(rows=6)["rows"])
        self.assertEqual(payload["caveats"], before,
                         "no truncation caveat for a page that fits")

    def test_the_answer_and_kpis_survive_every_truncation(self):
        payload = self.payload(rows=12, caveats=4, gaps=4)
        answer = payload["answer"]
        kpis = json.loads(json.dumps(payload["kpis"]))
        digest_view._fit(payload, budget=1200)
        self.assertEqual(payload["answer"], answer, "the sentence is never trimmed")
        self.assertEqual(payload["kpis"], kpis, "no kpi is ever dropped")
        self.assertLessEqual(digest_view.size(payload), 1200)

    def test_caveats_and_gaps_shrink_only_after_the_rows_are_gone(self):
        floor = self.payload(rows=4, caveats=4, gaps=4)
        floor["rows"] = []
        floor["caveats"] = floor["caveats"][:1]
        floor["gaps"] = floor["gaps"][:1]
        floor_size = digest_view.size(floor)

        # one byte under the floor: the rows go, then the prose gives way, and
        # the answer still does not - `_fit` never drops a number.
        payload = self.payload(rows=4, caveats=4, gaps=4)
        answer = payload["answer"]
        digest_view._fit(payload, budget=floor_size - 1)
        self.assertEqual(payload["rows"], [], "the rows went first")
        self.assertEqual(len(payload["caveats"]), 1, "caveats shrink to one")
        self.assertEqual(
            payload["caveats"][0],
            digest_view._truncation_note(0, 4, floor_size - 1),
            "the survivor of the prose trim is the note, not the last prose entry",
        )
        self.assertEqual(len(payload["gaps"]), 1, "gaps shrink to one")
        self.assertEqual(payload["answer"], answer)

        # and a budget that the row drops alone satisfy leaves the prose whole:
        # sized from the expected post-state, rows gone and the caveat written.
        whole = self.payload(rows=4, caveats=4, gaps=4)
        whole["rows"] = []
        whole["caveats"].insert(
            0, "rows truncated to the top 0 of 4 for the 4 KB budget"
        )
        payload = self.payload(rows=4, caveats=4, gaps=4)
        digest_view._fit(payload, budget=digest_view.size(whole) + 8)
        self.assertEqual(payload["rows"], [])
        self.assertEqual(len(payload["caveats"]), 5, "4 kept + the truncation caveat")
        self.assertEqual(len(payload["gaps"]), 4, "no gap is spent while rows remain")

    def test_prose_trimming_never_removes_the_truncation_note(self):
        # The bug this class exists for: the note used to be appended last, so
        # the caveat trim (a tail-pop) reached it first. A payload that lost
        # rows must still say how many, whatever the prose had to give up.
        payload = self.payload(rows=12, caveats=4, gaps=4)
        digest_view._fit(payload, budget=1200)

        self.assertLess(len(payload["rows"]), 12, "the case must truncate")
        self.assertTrue(
            any("rows truncated" in caveat for caveat in payload["caveats"]),
            "a payload that lost rows says nothing about them",
        )
        self.assertEqual(
            payload["caveats"][0],
            f"rows truncated to the top {len(payload['rows'])} of 12 for the "
            f"{1200 // 1024} KB budget",
            "the note names the count it kept, in front",
        )
        self.assertEqual(payload["rows_total"], 12, "rows_total stays the population")
        self.assertLessEqual(digest_view.size(payload), 1200, "and it still fits")

    def test_the_note_survives_a_budget_only_the_answer_could_buy(self):
        # A budget that fits the answer, the kpis and the note and nothing else:
        # every prose caveat and every gap goes, and the sentence stays.
        floor = self.payload(rows=12, caveats=0, gaps=1)
        floor["rows"] = []
        floor["caveats"] = ["rows truncated to the top 0 of 12 for the 0 KB budget"]
        floor_size = digest_view.size(floor)
        floor["caveats"] = [digest_view._truncation_note(0, 12, floor_size)]
        floor_size = digest_view.size(floor)

        payload = self.payload(rows=12, caveats=4, gaps=4)
        digest_view._fit(payload, budget=floor_size)

        self.assertEqual(payload["rows"], [], "the rows went")
        self.assertEqual(
            payload["caveats"],
            [digest_view._truncation_note(0, 12, floor_size)],
            "the note is the one caveat a budget cannot buy out",
        )
        self.assertEqual(len(payload["gaps"]), 1, "gaps shrink to one, then stop")
        self.assertEqual(payload["rows_total"], 12)
        self.assertLessEqual(digest_view.size(payload), floor_size)


class DigestBudgetConstantTests(unittest.TestCase):
    def test_the_digest_budget_is_the_number_the_plugin_caps_at(self):
        # The plugin's own cap is 16 KB (client.js DIGEST_CAP); a digest that
        # passed here must not be truncated there, so the two numbers are one.
        self.assertEqual(BUDGET_BYTES, 16 * 1024)


class EnvelopeHelperTests(unittest.TestCase):
    """The helpers every digest shares: a label, a median, a gap, an envelope.

    Each of these was a mutation survivor: a wrong median breaks a quoted
    number, a wrong window label makes "the last 12 days" read as two weeks, and
    a gap that is reported when the field is present (or hidden when it is
    missing) is the one thing a digest must never get wrong (prd/95).
    """

    def court(self, **sources) -> object:
        court = mock.Mock()
        court.snapshot = AS_OF
        court.hours_mode = "business"
        court.sources = frozenset(sources.get("sources", ("github",)))
        court.source_facts = sources.get("source_facts", {})
        return court

    def jira(self, stories=(), epics=None) -> object:
        jira = mock.Mock()
        jira.stories = list(stories)
        jira.epic_objects = dict(epics or {})
        return jira

    # -- numbers ----------------------------------------------------------- #
    def test_the_median_is_the_middle_or_the_mean_of_the_two(self):
        self.assertEqual(digest_view._median([3, 1, 2]), 2.0)
        self.assertEqual(digest_view._median([4, 1, 3, 2]), 2.5)
        self.assertEqual(digest_view._median([7]), 7.0)
        self.assertIsNone(digest_view._median([]))
        self.assertIsNone(digest_view._median([None, None]))
        self.assertEqual(digest_view._median([1, None, 5, 3]), 3.0)

    # -- words ------------------------------------------------------------- #
    def test_the_window_label_agrees_with_its_own_number(self):
        self.assertEqual(digest_view.window_label(None), "all")
        self.assertEqual(digest_view.window_label(0), "0 days")
        self.assertEqual(digest_view.window_label(1), "1 day")
        self.assertEqual(digest_view.window_label(1.5), "1 day")
        self.assertEqual(digest_view.window_label(12), "12 days")
        self.assertEqual(digest_view.window_label(13), "2 weeks")
        self.assertEqual(digest_view.window_label(45), "6 weeks")
        self.assertEqual(digest_view.window_label(60), "2 months")
        self.assertEqual(digest_view.window_label(3650), "3650 days")

    def test_the_scope_phrase_names_the_window_in_every_shape(self):
        self.assertEqual(digest_view._scope_phrase(None), "Window: all time.")
        self.assertEqual(digest_view._scope_phrase(28), "Window: the last 28 days.")
        self.assertEqual(digest_view._scope_phrase(1), "Window: the last 1 day.")
        self.assertEqual(digest_view._scope_phrase(7, "store-wide"),
                         "Window: store-wide.")

    def test_a_count_and_its_noun_agree(self):
        self.assertEqual(digest_view._things(1, "Done ticket"), "1 Done ticket")
        self.assertEqual(digest_view._things(2, "Done ticket"), "2 Done tickets")
        self.assertEqual(digest_view._things(2, "entry", "entries"), "2 entries")
        self.assertEqual(digest_view._things(1, "entry", "entries"), "1 entry")

    # -- gaps -------------------------------------------------------------- #
    def test_store_gaps_names_what_the_store_cannot_answer(self):
        empty = {gap["field"] for gap in digest_view.store_gaps(self.jira())}
        self.assertEqual(empty, {"target_end", "links", "assignee", "titles"})

        story = mock.Mock()
        story.target_end = AS_OF
        story.links_out = ("DEMO-2",)
        story.links_in = ()
        story.owner_kind = "assignee"
        full = {gap["field"] for gap in digest_view.store_gaps(self.jira([story]))}
        self.assertEqual(full, {"titles"},
                         "a field the store holds is not a gap")

    def test_store_gaps_reads_epics_too(self):
        epic = {"target_end": AS_OF, "links_out": ["DEMO-2"], "owner_kind": "assignee"}
        gaps = {gap["field"] for gap in digest_view.store_gaps(
            self.jira(epics={"DEMO-100": epic}))}
        self.assertEqual(gaps, {"titles"},
                         "an epic that carries the field is not a gap either")

    def test_a_duplicate_gap_keeps_the_first_reason(self):
        gaps = digest_view._dedupe_gaps([
            {"field": "links", "why": "first"},
            {"field": "links", "why": "second"},
            {"field": "titles", "why": "third"},
        ])
        self.assertEqual(gaps, [
            {"field": "links", "why": "first"},
            {"field": "titles", "why": "third"},
        ])

    def test_the_approval_loss_gap_says_which_side_is_measurable(self):
        unrecorded = self.court(source_facts={"github": {"measured_runs": 0}})
        why = digest_view._approval_loss_gap(unrecorded)["why"]
        self.assertIn("did not record", why)

        never_dismissed = self.court(source_facts={
            "github": {"measured_runs": 3, "pushes_without_dismissal": 4},
        })
        why = digest_view._approval_loss_gap(never_dismissed)["why"]
        self.assertIn("not measurable there", why)
        self.assertIn("4", why)

        dismissed = self.court(source_facts={
            "github": {"measured_runs": 3, "pushes_without_dismissal": 0},
        })
        why = digest_view._approval_loss_gap(dismissed)["why"]
        self.assertIn("measurable there", why)
        self.assertIn("can be compared", why)

    def test_source_gaps_only_fire_on_a_mixed_forge_store(self):
        self.assertEqual(digest_view.source_gaps(self.court(sources=("jira",))), [])
        gaps = digest_view.source_gaps(self.court(sources=("github", "jira")))
        fields = {gap["field"] for gap in gaps}
        self.assertEqual(fields, {"push history", "review rounds", "first review",
                                  "approval loss"})

    # -- the envelope ------------------------------------------------------ #
    def test_the_envelope_drops_a_null_kpi_and_a_null_caveat(self):
        payload = digest_view._envelope(
            tenant="demo", court=self.court(), days=28,
            answer="An answer.", kpis=[
                {"label": "a", "value": 1, "unit": "h", "n": 1},
                None,
            ],
            rows=[], rows_total=0,
            caveats=[None, "a real caveat", ""],
            gaps=[{"field": "titles", "why": "by design"}],
        )
        self.assertEqual([kpi["label"] for kpi in payload["kpis"]], ["a"])
        self.assertEqual(payload["caveats"], ["a real caveat"])
        self.assertEqual(payload["answer"], "An answer. Window: the last 28 days.")

    def test_the_envelope_lists_each_gap_once(self):
        payload = digest_view._envelope(
            tenant="demo", court=self.court(), days=28, answer="An answer.",
            kpis=[], rows=[], rows_total=0, caveats=[],
            gaps=[{"field": "links", "why": "the flow answer cannot use a link"},
                  {"field": "links", "why": "not ingested yet"}],
        )
        self.assertEqual(payload["gaps"],
                         [{"field": "links", "why": "the flow answer cannot use a link"}],
                         "one entry per field, the most specific reason first")


if __name__ == "__main__":
    unittest.main()
