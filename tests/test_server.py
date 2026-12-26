"""The round-1 API contract, pinned against the real ASGI app (G9).

Round-1 QA drove the server with a curl matrix and found real bugs in it
(BUG-07 store lock, BUG-08 eval/screenshot, BUG-09 date-only ``to``, BUG-13
silently ignored filters). The fixes landed, but the matrix was never promoted
to a test, so nothing stopped the contract from regressing. This file is that
matrix, run in-process against ``server.app`` — no running server, no ``data/``,
no ``httpx``: the app is driven through its ASGI interface so routing, query
parsing, headers and the error shapes are all exercised.

What is pinned:

* ``?tenant=`` answers from the named store and an unknown name is a 404 that
  lists the real ones (never a fallback — prd/12);
* every event filter is real: ``repo``, ``actor``, ``ticket``, ``activity``,
  ``pr_id``; an unknown parameter, an out-of-vocabulary activity or a bad
  ``order``/``limit`` is a 400 that lists the valid values (BUG-13);
* ``limit``/``offset``/``order`` page the log and ``X-Total-Count`` counts every
  matching row, not the page (GAP-04);
* a date-only ``to=`` includes that whole final day, and ``from == to`` (both
  date-only) is that day, not an empty range (BUG-09);
* ``POST /api/eval`` and ``POST /api/screenshot`` are a 401 without the harness
  token, and the token is what opens them (SEC-2);
* ``/api/events/counts`` returns a dense histogram whose totals agree with the
  log and the window totals (GAP-04).

    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import asyncio
import base64
import gzip
import json
import os
import tempfile
import unittest
from datetime import date, datetime, time, timedelta
from pathlib import Path
from unittest import mock
from urllib.parse import urlencode

from ingest import fixtures, taxonomy
from ingest.config import Config
from ingest.pipeline import run
from ingest.store import connect, ensure_schema, iso, summary, write_events, write_run
from ingest.transport import FixtureTransport
from server import app as app_module
from server import rust_compute
from server import query as query_views
from server.harness import BrowserBridge

TOKEN = "test-server-token"
TOKEN_HEADER = b"x-megaspeed-token"
#: prd/76: ``/api/events`` hides nested replies by default; a store summary
#: (``/api/health``) still reports the whole log. Every API total in this file
#: is the non-reply count.
NOT_REPLY = (
    "coalesce(json_extract_string(attributes, '$.reply'), 'false') <> 'true'"
)


def api_events(db: Path) -> int:
    con = connect(db, read_only=True)
    try:
        return int(
            con.execute(f"SELECT count(*) FROM events WHERE {NOT_REPLY}").fetchone()[0]
        )
    finally:
        con.close()


def api_span(db: Path) -> tuple[datetime, datetime]:
    con = connect(db, read_only=True)
    try:
        first, last = con.execute(
            f"SELECT min(ts), max(ts) FROM events WHERE {NOT_REPLY}"
        ).fetchone()
        return first, last
    finally:
        con.close()

# a 1x1 PNG: enough for the screenshot endpoint's base64 decode round-trip
PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmM"
    "IQAAAABJRU5ErkJggg=="
)


# --------------------------------------------------------------------------- #
# ASGI driver (no httpx in this venv: starlette's TestClient is unavailable)
# --------------------------------------------------------------------------- #
class Reply:
    """The parts of an ASGI response these tests assert on."""

    def __init__(self, status: int, headers: dict[str, str], body: bytes):
        self.status = status
        self.headers = headers
        self.body = body

    def json(self):
        return json.loads(self.body.decode())

    @property
    def text(self) -> str:
        return self.body.decode(errors="replace")


async def _call_asgi(path: str, *, method: str = "GET", query: str = "",
                     body: bytes = b"", headers=None,
                     client=("127.0.0.1", 4321),
                     host=b"127.0.0.1:8766") -> Reply:
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": query.encode(),
        "root_path": "",
        "headers": [(b"host", host), *(headers or [])],
        "client": client,
        "server": (host.decode().split(":")[0], 8766),
    }
    sent: list[dict] = []

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message):
        sent.append(message)

    await app_module.app(scope, receive, send)
    start = next(m for m in sent if m["type"] == "http.response.start")
    payload = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return Reply(
        start["status"],
        {k.decode().lower(): v.decode() for k, v in start["headers"]},
        payload,
    )


def call(path: str, **kwargs) -> Reply:
    return asyncio.run(_call_asgi(path, **kwargs))


def get(path: str, **query: object) -> Reply:
    """One GET through the real app; ``query`` values become the query string."""
    qs = urlencode({key: value for key, value in query.items()})
    return call(path, query=qs)


def post(path: str, payload: object = None, headers=None) -> Reply:
    body = json.dumps(payload).encode() if payload is not None else b""
    return call(
        path,
        method="POST",
        body=body,
        headers=[(b"content-type", b"application/json"), *(headers or [])],
    )


# --------------------------------------------------------------------------- #
# a temp tenant directory with two fixture stores
# --------------------------------------------------------------------------- #
def make_store(root: Path, name: str, n: int, seed: int) -> Path:
    """Ingest a fixture bundle into ``root/<name>.duckdb`` and return the store."""
    db = root / f"{name}.duckdb"
    cfg = Config(
        db_path=db,
        identity_path=root / f"identity-{name}.json",
        ticket_regex=r"\b[A-Z]+-\d+\b",
        key_shape=r"^[A-Z][A-Z0-9_]{0,9}-\d{1,6}$",
        repos=[("ENG", "platform"), ("ENG", "mobile")],
    )
    report = run(cfg, FixtureTransport(fixtures.generate(n=n, seed=seed)), source="fixture")
    assert report["verified"], report["problems"]
    return db


class ServerContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name).resolve()
        # two datasets of different sizes: a mixed-up tenant answer is visible
        # in the totals even when the row shapes match
        cls.alpha = make_store(cls.dir, "alpha", n=12, seed=101)
        cls.beta = make_store(cls.dir, "beta", n=5, seed=202)
        cls.alpha_summary = summary(cls._connect(cls.alpha))
        cls.beta_summary = summary(cls._connect(cls.beta))
        cls.alpha_api_events = api_events(cls.alpha)
        cls.beta_api_events = api_events(cls.beta)
        cls.alpha_span = api_span(cls.alpha)
        cls.con = cls._connect(cls.alpha)

        cls.patches = [
            # TENANTS_DIR / DEFAULT_TENANT are import-time constants
            mock.patch.object(app_module, "TENANTS_DIR", cls.dir),
            mock.patch.object(app_module, "DEFAULT_TENANT", ""),
            mock.patch.object(app_module, "bridge", BrowserBridge()),
            mock.patch.object(app_module, "LOG", False),
            mock.patch.dict(os.environ, {
                app_module.HARNESS_TOKEN_ENV: TOKEN,
                app_module.HARNESS_TOKEN_FILE_ENV: str(cls.dir / ".harness-token"),
            }),
        ]
        for patch in cls.patches:
            patch.start()

    @classmethod
    def tearDownClass(cls):
        for patch in reversed(cls.patches):
            patch.stop()
        cls.con.close()
        cls.tmp.cleanup()

    @staticmethod
    def _connect(path: Path):
        return connect(path, read_only=True)

    # -- small helpers ------------------------------------------------------ #
    def count(self, sql: str, params: list | None = None) -> int:
        return int(self.con.execute(sql, params or []).fetchone()[0])

    def events(self, **query) -> Reply:
        return get("/api/events", **query)

    # -- tenant scoping (prd/12) ------------------------------------------- #
    def test_tenant_param_selects_the_store_and_defaults_to_the_first(self):
        for name, expected in (("alpha", self.alpha_api_events), ("beta", self.beta_api_events)):
            with self.subTest(tenant=name):
                reply = self.events(tenant=name)
                self.assertEqual(reply.status, 200, reply.text)
                self.assertEqual(reply.headers["x-tenant"], name)
                self.assertEqual(reply.headers["x-total-count"], str(expected))
                self.assertEqual(len(reply.json()), expected)

        # no ?tenant= (and an empty one) reads the default: first store by name
        for query in ({}, {"tenant": ""}):
            with self.subTest(query=query):
                reply = self.events(**query)
                self.assertEqual(reply.status, 200, reply.text)
                self.assertEqual(reply.headers["x-tenant"], "alpha")
                self.assertEqual(
                    reply.headers["x-total-count"], str(self.alpha_api_events)
                )
        # the two fixtures really differ, or scoping proves nothing
        self.assertNotEqual(self.alpha_api_events, self.beta_api_events)

    def test_an_unknown_tenant_is_a_404_that_lists_the_real_ones(self):
        for name in ("nope", "..", "../alpha", "alpha/../beta", "/etc/passwd", ".hidden"):
            with self.subTest(tenant=name):
                reply = self.events(tenant=name)
                self.assertEqual(reply.status, 404, reply.text)
                body = reply.json()
                self.assertFalse(body["ok"])
                self.assertEqual(body["valid"], ["alpha", "beta"])
                self.assertIn(name, body["error"])

    # -- filters are real (BUG-13) ----------------------------------------- #
    def test_each_filter_narrows_the_log_to_matching_rows(self):
        cases = {
            "repo": ("ENG/mobile", "repo"),
            "actor": ("LaNo", "actor"),
            "activity": ("pr_merged", "activity"),
            "pr_id": (103, "pr_id"),
        }
        for param, (value, column) in cases.items():
            with self.subTest(param=param):
                expected = self.count(
                    f"SELECT count(*) FROM events WHERE {column} = ? AND {NOT_REPLY}",
                    [value],
                )
                self.assertGreater(expected, 0, f"fixture has no {param}={value}")
                reply = self.events(**{param: value})
                self.assertEqual(reply.status, 200, reply.text)
                self.assertEqual(reply.headers["x-total-count"], str(expected))
                rows = reply.json()
                self.assertEqual(len(rows), expected)
                self.assertTrue(
                    all(row[column] == value for row in rows), rows[:3]
                )

    def test_the_ticket_filter_returns_the_story_and_its_pr_events(self):
        key = self.con.execute(
            "SELECT object_id FROM event_objects WHERE object_type = 'TICKET'"
            " ORDER BY object_id LIMIT 1"
        ).fetchone()[0].split(":", 1)[1]
        wanted = {f"TICKET:{key}", f"STORY:{key}"}
        expected = self.count(
            "SELECT count(*) FROM events e WHERE EXISTS ("
            " SELECT 1 FROM event_objects eo WHERE eo.event_key = e.event_key"
            " AND eo.object_type IN ('TICKET', 'STORY')"
            " AND eo.object_id IN (?, ?))",
            sorted(wanted),
        )
        self.assertGreater(expected, 0)

        for value in (key, f"TICKET:{key}", f"STORY:{key}"):
            with self.subTest(ticket=value):
                reply = self.events(ticket=value)
                self.assertEqual(reply.status, 200, reply.text)
                self.assertEqual(reply.headers["x-total-count"], str(expected))
                for row in reply.json():
                    self.assertTrue(wanted & set(row["objects"]), row)

    def test_an_unknown_parameter_is_a_400_that_lists_the_valid_ones(self):
        for path in ("/api/events", "/api/events/counts"):
            with self.subTest(path=path):
                reply = get(path, bogus="1")
                self.assertEqual(reply.status, 400, reply.text)
                body = reply.json()
                self.assertFalse(body["ok"])
                self.assertIn("bogus", body["error"])
                self.assertIn("tenant", body["valid"])
                self.assertIn("repo", body["valid"])

    def test_the_event_page_is_bounded(self):
        """QA 2026-12-22: a bare GET returned the whole log (85 895 rows, ~26 MB
        on the live store) and `limit=200000` was accepted. A page is a page; the
        census is in X-Total-Count."""
        reply = self.events(limit=20000)
        self.assertEqual(reply.status, 400, reply.text)
        self.assertIn("limit", reply.json()["error"])

        default = self.events()
        self.assertEqual(default.status, 200)
        self.assertLessEqual(len(default.json()), query_views.EVENT_PAGE_ROWS)
        self.assertEqual(int(default.headers["x-limit"]), query_views.EVENT_PAGE_ROWS)
        # the total is still the population, so paging is never a guess
        self.assertGreaterEqual(int(default.headers["x-total-count"]), len(default.json()))

        last = self.events(limit=1, offset=1)
        self.assertEqual(len(last.json()), 1)
        self.assertEqual(last.headers["x-offset"], "1")

    def test_an_inverted_range_is_a_400_not_an_empty_log(self):
        """QA 2026-12-22: `from` after `to` answered `200 []`, which is
        indistinguishable from "no events happened" — and every other bad bound
        on this route is a 400."""
        reply = self.events(**{"from": "2026-01-01", "to": "2025-01-01"})
        self.assertEqual(reply.status, 400, reply.text)
        body = reply.json()
        self.assertFalse(body["ok"])
        self.assertIn("after", body["error"])
        # the same range the right way round is still a 200
        self.assertEqual(
            self.events(**{"from": "2025-01-01", "to": "2026-01-01"}).status, 200)

    def test_a_parameter_outside_the_closed_vocabulary_is_a_400(self):
        bad_activity = self.events(activity="deployed_to_prod")
        self.assertEqual(bad_activity.status, 400)
        self.assertEqual(bad_activity.json()["valid"], sorted(taxonomy.ACTIVITIES))

        for value in ("sideways", "ASC ", "descending"):
            with self.subTest(order=value):
                reply = self.events(order=value)
                self.assertEqual(reply.status, 400, reply.text)
                self.assertEqual(reply.json()["valid"], ["asc", "desc"])

        for param, value in (("limit", "0"), ("limit", "many"), ("offset", "-1"),
                             ("pr_id", "abc")):
            with self.subTest(param=param, value=value):
                reply = self.events(**{param: value})
                self.assertEqual(reply.status, 400, reply.text)
                self.assertIn(param, reply.json()["error"])

    # -- paging (GAP-04) ---------------------------------------------------- #
    def test_limit_offset_and_order_page_the_log_and_total_counts_every_row(self):
        total = self.alpha_api_events
        full = self.events()
        self.assertEqual(full.headers["x-total-count"], str(total))
        rows = full.json()
        self.assertEqual(len(rows), total)

        first = self.events(limit=5)
        self.assertEqual(first.status, 200)
        self.assertEqual(len(first.json()), 5)
        self.assertEqual(first.headers["x-total-count"], str(total), "total is not the page")
        self.assertEqual(first.headers["x-limit"], "5")
        self.assertEqual(first.headers["x-offset"], "0")
        self.assertEqual(first.json(), rows[:5])

        second = self.events(limit=5, offset=5)
        self.assertEqual(len(second.json()), 5)
        self.assertEqual(second.headers["x-total-count"], str(total))
        self.assertEqual(second.headers["x-offset"], "5")
        self.assertEqual(second.json(), rows[5:10])
        self.assertFalse(
            {row["key"] for row in first.json()} & {row["key"] for row in second.json()},
            "a page must not repeat rows",
        )

        tail = self.events(offset=total - 2)
        self.assertEqual(len(tail.json()), 2)

        descending = self.events(limit=5, order="desc")
        self.assertEqual(len(descending.json()), 5)
        self.assertEqual(descending.headers["x-total-count"], str(total))
        self.assertEqual(descending.json(), list(reversed(rows[-5:])))
        # order is case-insensitive, and the whole log reverses too
        self.assertEqual(self.events(order="DESC").json(), list(reversed(rows)))

    def test_a_broken_store_is_not_reported_as_a_missing_one(self):
        missing = app_module._store_error(FileNotFoundError())
        self.assertEqual(missing.status_code, 503)
        self.assertIn("no tenant stores", json.loads(missing.body)["error"])

        broken = app_module._store_error(RuntimeError("boom"))
        self.assertEqual(broken.status_code, 503)
        body = json.loads(broken.body)
        self.assertEqual(body["error"], "store read failed")
        self.assertEqual(body["reason"], "RuntimeError")

    def test_the_result_cache_evicts_the_oldest_entry(self):
        app_module._query_result_cache.clear()
        size = app_module.QUERY_CACHE_SIZE
        for index in range(size + 1):
            app_module._query_result_put(("key", index), {"n": index})
        self.assertIsNone(app_module._query_result_get(("key", 0)),
                          "the oldest entry is the one evicted")
        self.assertEqual(app_module._query_result_get(("key", size)), {"n": size},
                         "the newest entry survives")
        app_module._query_result_cache.clear()

    # -- the order is the store's own, not another answer's (#mutation) ------ #
    def test_the_default_page_is_chronological_against_the_store(self):
        """The default order is ascending, measured against the log itself.

        The paging test above proves that `order=desc` reverses *the default*,
        which is true of an inverted default too. This pins the default against
        the store's own `ts`, so a global inversion cannot pass.
        """
        rows = self.events().json()
        self.assertGreater(len(rows), 1)
        stamps = [row["ts"] for row in rows]
        self.assertEqual(stamps, sorted(stamps), "the default page is oldest-first")

        from_store = [
            iso(row[0]) for row in self.con.execute(
                f"SELECT ts FROM events e WHERE {NOT_REPLY} ORDER BY e.ts ASC, e.event_key ASC"
            ).fetchall()
        ]
        self.assertEqual(len(from_store), len(rows))
        self.assertEqual([row["ts"] for row in rows], from_store,
                         "the page follows the store's own timestamps")

    def test_two_events_on_the_same_second_break_the_tie_by_key(self):
        """`(ts, event_key)` is the page order, and the tie-break is observable.

        The fixtures this class ingests never put two events on one second, so
        this builds the smallest store that does: two rows with the same `ts`,
        inserted in the *reverse* of their key order.
        """
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        directory = Path(tmp.name).resolve()
        stamp = datetime(2026, 1, 5, 9, 0)
        as_of = datetime(2026, 1, 6, 0, 0)
        con = connect(directory / "tie.duckdb")
        try:
            ensure_schema(con)
            write_events(con, [
                {
                    "event_key": event_key, "ts": stamp, "activity": activity,
                    "actor": "AaAa", "repo": None, "pr_id": None,
                    "attributes": {}, "classifier_version": "deterministic-v1",
                    "content_hash": event_key, "as_of": as_of,
                }
                for event_key, activity in (("tie:2", "created"), ("tie:1", "created"))
            ], [])
            write_run(con, {
                "run_id": "tie", "source": "fixture", "as_of": as_of,
                "source_watermark": as_of, "classifier_version": "deterministic-v1",
                "prs_seen": 0, "prs_kept": 0, "prs_dropped": 0,
                "events_written": 2, "events_skipped": 0,
                "issues_seen": 0, "issues_kept": 0, "issues_skipped": 0,
            })
        finally:
            con.close()

        with mock.patch.object(app_module, "TENANTS_DIR", directory), \
                mock.patch.object(app_module, "DEFAULT_TENANT", None):
            ascending = get("/api/events").json()
            descending = get("/api/events", order="desc").json()

        self.assertEqual([row["key"] for row in ascending], ["tie:1", "tie:2"],
                         "same-second rows are ordered by event_key, ascending")
        self.assertEqual([row["key"] for row in descending], ["tie:2", "tie:1"],
                         "and the tie-break reverses with the page")

    def test_from_includes_an_event_on_that_exact_instant(self):
        """`from` is inclusive: an event exactly at the bound is in the window."""
        stamp = self.con.execute(
            f"SELECT ts FROM events e WHERE {NOT_REPLY} ORDER BY e.ts LIMIT 1"
        ).fetchone()[0]
        expected = self.count(
            f"SELECT count(*) FROM events WHERE ts >= ? AND {NOT_REPLY}", [stamp]
        )
        reply = self.events(**{"from": iso(stamp)})
        self.assertEqual(reply.status, 200, reply.body)
        self.assertEqual(reply.headers["x-total-count"], str(expected))
        self.assertEqual(len(reply.json()), expected)

    # -- date-only upper bound (BUG-09) ------------------------------------- #
    def test_a_date_only_to_includes_that_whole_day(self):
        last = self.con.execute("SELECT max(ts) FROM events").fetchone()[0]
        day = last.date()
        next_day = day + timedelta(days=1)
        inclusive = self.count(
            f"SELECT count(*) FROM events WHERE ts < ? AND {NOT_REPLY}", [next_day]
        )
        midnight = self.count(
            f"SELECT count(*) FROM events WHERE ts <= ? AND {NOT_REPLY}",
            [datetime.combine(day, time())],
        )
        self.assertLess(midnight, inclusive, "the last day must hold events")

        reply = self.events(to=day.isoformat())
        self.assertEqual(reply.status, 200, reply.text)
        self.assertEqual(reply.headers["x-total-count"], str(inclusive))

        # the old behaviour dropped the whole final day; an explicit end-of-day
        # timestamp must agree with the date-only form
        self.assertEqual(
            self.events(to=f"{day.isoformat()}T23:59:59").headers["x-total-count"],
            str(inclusive),
        )
        self.assertLess(
            int(self.events(to=f"{day.isoformat()}T00:00:00").headers["x-total-count"]),
            inclusive,
        )

    def test_a_single_date_only_day_range_is_that_day(self):
        day = self.con.execute(
            "SELECT date_trunc('day', ts) FROM events"
            " GROUP BY 1 ORDER BY count(*) DESC, 1 LIMIT 1"
        ).fetchone()[0].date()
        next_day = day + timedelta(days=1)
        expected = self.count(
            f"SELECT count(*) FROM events WHERE ts >= ? AND ts < ? AND {NOT_REPLY}",
            [day, next_day],
        )
        self.assertGreater(expected, 1)

        reply = self.events(**{"from": day.isoformat(), "to": day.isoformat()})
        self.assertEqual(reply.status, 200, reply.text)
        self.assertEqual(reply.headers["x-total-count"], str(expected))
        rows = reply.json()
        self.assertEqual(len(rows), expected)
        self.assertTrue(all(row["ts"].startswith(day.isoformat()) for row in rows))

        # from == to on the last day is that day, not an empty range
        last_day = self.con.execute("SELECT max(ts) FROM events").fetchone()[0].date()
        last_day_count = self.count(
            f"SELECT count(*) FROM events WHERE ts >= ? AND ts < ? AND {NOT_REPLY}",
            [last_day, last_day + timedelta(days=1)],
        )
        self.assertEqual(
            self.events(**{"from": last_day.isoformat(), "to": last_day.isoformat()})
            .headers["x-total-count"],
            str(last_day_count),
        )

    # -- the histogram (GAP-04) --------------------------------------------- #
    def test_event_counts_histogram_totals_agree_with_the_log(self):
        reply = get("/api/events/counts")
        self.assertEqual(reply.status, 200, reply.text)
        body = reply.json()
        total = self.alpha_api_events

        self.assertEqual(body["tenant"], "alpha")
        self.assertEqual(body["granularity"], "day")
        self.assertEqual(body["bucket_ms"], 86_400_000)
        self.assertEqual(body["total"], total)
        self.assertEqual(sum(bucket["count"] for bucket in body["buckets"]), total)
        self.assertEqual(sum(body["by_activity"].values()), total)
        self.assertEqual(sum(body["by_repo"].values()), total)
        self.assertEqual(body["first_ts"], iso(self.alpha_span[0]))
        self.assertEqual(body["last_ts"], iso(self.alpha_span[1]))
        self.assertEqual(body["activity_vocabulary"], sorted(taxonomy.ACTIVITIES))
        self.assertTrue(set(body["by_activity"]) <= set(taxonomy.ACTIVITIES))

        # dense buckets: every day between the first and the last, no gaps
        first = date.fromisoformat(body["first_ts"][:10])
        last = date.fromisoformat(body["last_ts"][:10])
        self.assertEqual(len(body["buckets"]), (last - first).days + 1)
        days = [bucket["t"][:10] for bucket in body["buckets"]]
        self.assertEqual(days, [(first + timedelta(days=i)).isoformat()
                                for i in range(len(days))])

        weekly = get("/api/events/counts", granularity="week").json()
        self.assertEqual(weekly["granularity"], "week")
        self.assertEqual(weekly["bucket_ms"], 604_800_000)
        self.assertEqual(weekly["total"], total)
        hourly = get("/api/events/counts", granularity="hour").json()
        self.assertEqual(hourly["bucket_ms"], 3_600_000)
        self.assertEqual(hourly["total"], total)

    def test_event_counts_honours_filters_and_tenants(self):
        filtered = get("/api/events/counts", repo="ENG/mobile").json()
        expected = self.count(
            f"SELECT count(*) FROM events WHERE repo = ? AND {NOT_REPLY}", ["ENG/mobile"]
        )
        self.assertEqual(filtered["total"], expected)
        self.assertEqual(filtered["by_repo"], {"ENG/mobile": expected})
        self.assertEqual(sum(bucket["count"] for bucket in filtered["buckets"]), expected)

        beta = get("/api/events/counts", tenant="beta").json()
        self.assertEqual(beta["tenant"], "beta")
        self.assertEqual(beta["total"], self.beta_api_events)

        bad = get("/api/events/counts", granularity="fortnight")
        self.assertEqual(bad.status, 400)
        self.assertIn("granularity", bad.json()["error"])

    # -- the harness bridge gate (SEC-2) ------------------------------------ #
    def test_eval_and_screenshot_are_401_without_the_harness_token(self):
        for path, payload in (
            ("/api/eval", {"code": "1+1"}),
            ("/api/screenshot", {"selector": ".app"}),
        ):
            with self.subTest(path=path):
                reply = post(path, payload)
                self.assertEqual(reply.status, 401, reply.text)
                body = reply.json()
                self.assertFalse(body["ok"])
                self.assertIn("token", body["error"])
        # nothing reached the browser: the gate is before the bridge
        self.assertEqual(app_module.bridge.clients, 0)

    def test_the_harness_token_is_what_opens_the_bridge(self):
        with mock.patch.object(
            app_module.bridge, "eval",
            mock.AsyncMock(return_value={"ok": True, "data": 2, "error": None}),
        ) as ev, mock.patch.object(
            app_module.bridge, "screenshot",
            mock.AsyncMock(return_value={"ok": True, "data": PNG_B64}),
        ):
            evaluated = post("/api/eval", {"code": "1+1"},
                             headers=[(TOKEN_HEADER, TOKEN.encode())])
            shot = post("/api/screenshot", {"selector": ".app"},
                        headers=[(TOKEN_HEADER, TOKEN.encode())])
        self.assertEqual(evaluated.status, 200, evaluated.text)
        self.assertEqual(evaluated.json()["data"], 2)
        ev.assert_awaited_once_with("1+1", 10.0)
        self.assertEqual(shot.status, 200, shot.text)
        self.assertTrue(shot.json()["ok"])
        self.assertEqual(shot.json()["mime"], "image/png")
        self.assertEqual(shot.json()["bytes"], len(base64.b64decode(PNG_B64)))


# --------------------------------------------------------------------------- #
# prd/33 #5 (gzip) and #8 (/api/ticket cache): the server-side performance fixes
# --------------------------------------------------------------------------- #
def decompressed(reply: Reply) -> bytes:
    """The body as the client sees it: gunzipped when the server compressed it."""
    if reply.headers.get("content-encoding") == "gzip":
        return gzip.decompress(reply.body)
    return reply.body


class ServerPerformanceTests(unittest.TestCase):
    """Compression and caching, pinned against the real ASGI app."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name).resolve()
        cls.alpha = make_store(cls.dir, "alpha", n=12, seed=101)
        cls.patches = [
            mock.patch.object(app_module, "TENANTS_DIR", cls.dir),
            mock.patch.object(app_module, "DEFAULT_TENANT", ""),
            mock.patch.object(app_module, "bridge", BrowserBridge()),
            mock.patch.object(app_module, "LOG", False),
            mock.patch.dict(os.environ, {
                app_module.HARNESS_TOKEN_ENV: TOKEN,
                app_module.HARNESS_TOKEN_FILE_ENV: str(cls.dir / ".harness-token"),
            }),
        ]
        for patch in cls.patches:
            patch.start()

    @classmethod
    def tearDownClass(cls):
        for patch in reversed(cls.patches):
            patch.stop()
        cls.tmp.cleanup()

    def setUp(self):
        app_module._analysis_cache = None
        with app_module._ticket_lock:
            app_module._ticket_cache.clear()

    # -- helpers ------------------------------------------------------------ #
    def ticket_key(self) -> str:
        con = connect(self.alpha, read_only=True)
        try:
            object_id = con.execute(
                "SELECT object_id FROM event_objects WHERE object_type = 'TICKET'"
                " ORDER BY object_id LIMIT 1"
            ).fetchone()[0]
        finally:
            con.close()
        return object_id.split(":", 1)[1]

    @staticmethod
    def bump(path: Path) -> None:
        """A new store version: a write/touch changes the (mtime_ns, size) stamp."""
        info = path.stat()
        os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000_000))

    # -- #5 gzip ------------------------------------------------------------ #
    def test_a_large_json_body_is_gzip_encoded_when_offered(self):
        plain = get("/api/events", limit=200)
        self.assertEqual(plain.status, 200, plain.text)
        self.assertNotIn("content-encoding", plain.headers)
        self.assertGreater(len(plain.body), 1024)

        zipped = call(
            "/api/events", query="limit=200",
            headers=[(b"accept-encoding", b"gzip")],
        )
        self.assertEqual(zipped.status, 200)
        self.assertEqual(zipped.headers.get("content-encoding"), "gzip")
        self.assertIn("accept-encoding", zipped.headers.get("vary", "").lower())
        # byte-identical once decoded, and actually smaller on the wire
        self.assertEqual(decompressed(zipped), plain.body)
        self.assertLess(len(zipped.body), len(plain.body))

    def test_a_small_reply_is_left_alone(self):
        plain = get("/api/meta")
        self.assertLess(len(plain.body), 1024)
        zipped = call("/api/meta", headers=[(b"accept-encoding", b"gzip")])
        self.assertNotIn("content-encoding", zipped.headers)
        self.assertEqual(zipped.body, plain.body)

    def test_the_harness_bridge_still_answers_a_gzip_client(self):
        payload = {"ok": True, "data": "x" * 4000, "error": None}
        with mock.patch.object(
            app_module.bridge, "eval", mock.AsyncMock(return_value=payload)
        ), mock.patch.object(
            app_module.bridge, "screenshot",
            mock.AsyncMock(return_value={"ok": True, "data": PNG_B64}),
        ):
            evaluated = post(
                "/api/eval", {"code": "'x'"},
                headers=[(TOKEN_HEADER, TOKEN.encode()),
                         (b"accept-encoding", b"gzip")],
            )
            shot = post(
                "/api/screenshot", {"selector": ".app"},
                headers=[(TOKEN_HEADER, TOKEN.encode()),
                         (b"accept-encoding", b"gzip")],
            )
        self.assertEqual(evaluated.status, 200, evaluated.text)
        self.assertEqual(evaluated.headers.get("content-encoding"), "gzip")
        self.assertEqual(json.loads(decompressed(evaluated))["data"], "x" * 4000)
        self.assertEqual(shot.status, 200, shot.text)
        self.assertTrue(json.loads(decompressed(shot))["ok"])

    # -- #8 /api/ticket cache ----------------------------------------------- #
    def test_a_repeated_ticket_request_is_served_from_cache(self):
        key = self.ticket_key()
        real = app_module.ticket_view.ticket
        with mock.patch.object(
            app_module.ticket_view, "ticket", side_effect=real
        ) as ticket:
            first = call(f"/api/ticket/{key}")
            second = call(f"/api/ticket/{key}")
            self.assertEqual(first.status, 200, first.text)
            self.assertEqual(second.body, first.body)
            self.assertEqual(ticket.call_count, 1)   # one build, not two

            # a new store version drops the entry (same invalidation as the court)
            self.bump(self.alpha)
            third = call(f"/api/ticket/{key}")
            self.assertEqual(third.body, first.body)
            self.assertEqual(ticket.call_count, 2)

    def test_an_unknown_ticket_is_cached_too(self):
        real = app_module.ticket_view.ticket
        with mock.patch.object(
            app_module.ticket_view, "ticket", side_effect=real
        ) as ticket:
            first = call("/api/ticket/ENG-999999")
            second = call("/api/ticket/ENG-999999")
        self.assertEqual(first.status, 404)
        self.assertEqual(second.status, 404)
        self.assertEqual(first.body, second.body)
        self.assertEqual(ticket.call_count, 1)

    def test_the_calendar_edit_invalidates_the_calendar_and_its_memo(self):
        path = self.dir / "alpha" / app_module.workcal.TENANT_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        monday = datetime(2026, 3, 2, 9)      # a Monday, naive UTC
        path.write_text(
            'timezone: UTC\nworking_hours:\n  default: "09:00-17:00"\n',
            encoding="utf-8",
        )
        os.utime(path, ns=(1_000_000_000, 1_000_000_000))
        first, error = app_module._calendar_for("alpha")
        self.assertIsNone(error)
        self.assertEqual(
            first.business_hours(None, monday, monday + timedelta(hours=8)), 8.0
        )
        # the same file version is answered from the cache (and its memo)
        self.assertIs(app_module._calendar_for("alpha")[0], first)

        path.write_text(
            'timezone: UTC\nworking_hours:\n  default: "10:00-14:00"\n',
            encoding="utf-8",
        )
        os.utime(path, ns=(2_000_000_000, 2_000_000_000))
        second, error = app_module._calendar_for("alpha")
        self.assertIsNone(error)
        self.assertIsNot(second, first)       # a new version, a new memo
        self.assertEqual(
            second.business_hours(None, monday, monday + timedelta(hours=8)), 4.0
        )


class AgingEndpointTests(unittest.TestCase):
    """prd/59: ``/api/aging`` — payload, scoping, cache and the stated fallback."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name).resolve()
        cls.alpha = make_store(cls.dir, "alpha", n=12, seed=101)
        cls.beta = make_store(cls.dir, "beta", n=5, seed=202)
        cls.patches = [
            mock.patch.object(app_module, "TENANTS_DIR", cls.dir),
            mock.patch.object(app_module, "DEFAULT_TENANT", ""),
            mock.patch.object(app_module, "bridge", BrowserBridge()),
            mock.patch.object(app_module, "LOG", False),
            mock.patch.dict(os.environ, {
                app_module.HARNESS_TOKEN_ENV: TOKEN,
                app_module.HARNESS_TOKEN_FILE_ENV: str(cls.dir / ".harness-token"),
            }),
        ]
        for patch in cls.patches:
            patch.start()

    @classmethod
    def tearDownClass(cls):
        for patch in reversed(cls.patches):
            patch.stop()
        cls.tmp.cleanup()

    def aging(self, **query):
        return get("/api/aging", **query)

    def test_the_payload_names_its_clock_cohort_and_chase_feed(self):
        reply = self.aging(tenant="alpha", kind="pr")
        self.assertEqual(reply.status, 200, reply.text)
        payload = reply.json()
        self.assertTrue(payload["ok"])
        self.assertEqual(reply.headers["x-tenant"], "alpha")
        self.assertEqual(payload["tenant"], "alpha")
        for key in ("as_of", "hours_mode", "window", "thresholds", "rows",
                    "counts", "review_p75", "feed", "note", "bands", "min_n"):
            self.assertIn(key, payload)
        self.assertEqual(payload["kind"], "pr")
        self.assertEqual(payload["active_threshold"], "review_time")
        self.assertEqual(payload["bands"],
                         ["normal", "watch", "aging", "very_old", "insufficient"])
        # the selector is complete whatever cohort is on screen (prd/59)
        self.assertIn("cycle", payload["story_stages"])
        self.assertEqual(payload["min_n"], 20)
        self.assertIn("threshold_source", payload["feed"])
        self.assertIn("stale_prs", payload["rule_thresholds"])
        self.assertIn("sentinel_tail", payload["rule_thresholds"])
        for row in payload["rows"]:
            self.assertIn(row["band"], payload["bands"])
            self.assertTrue(row["href"].startswith("#ticket/"))

    def test_a_small_cohort_says_insufficient_instead_of_a_percentile(self):
        payload = self.aging(tenant="alpha", kind="pr").json()
        threshold = next(t for t in payload["thresholds"] if t["id"] == "review_time")
        if threshold["n"] < 20:
            self.assertFalse(threshold["available"])
            self.assertIsNone(threshold["p85"])
            self.assertIn("insufficient history", threshold["note"])
            # the rules fall back to the old constant, with the reason visible
            self.assertIn("insufficient history",
                          payload["rule_thresholds"]["stale_prs"]["source"])

    def test_each_tenant_is_answered_from_its_own_store(self):
        alpha = self.aging(tenant="alpha", kind="pr").json()
        beta = self.aging(tenant="beta", kind="pr").json()
        self.assertEqual(alpha["tenant"], "alpha")
        self.assertEqual(beta["tenant"], "beta")
        # the two fixtures differ in size, so the cohorts cannot be the same
        self.assertNotEqual(alpha["counts"]["open"], beta["counts"]["open"])

    def test_the_story_clock_is_the_default_and_the_stage_selector_is_answered(self):
        payload = self.aging(tenant="alpha").json()
        self.assertEqual(payload["kind"], "story")
        self.assertEqual(payload["active_threshold"], "story_cycle")
        self.assertIn("cycle", payload["stages"])
        stage = payload["stages"][-1]
        staged = self.aging(tenant="alpha", kind="story", stage=stage)
        self.assertEqual(staged.status, 200, staged.text)
        self.assertEqual(staged.json()["stage"], stage)

    def test_an_unknown_stage_or_kind_is_a_400_listing_the_valid_ones(self):
        for query in ({"stage": "nope"}, {"kind": "nope"}, {"only": "nope"}):
            with self.subTest(query=query):
                reply = self.aging(tenant="alpha", **query)
                self.assertEqual(reply.status, 400, reply.text)
                body = reply.json()
                self.assertFalse(body["ok"])
                self.assertIn("valid", body)

    def test_an_unknown_parameter_is_rejected_not_ignored(self):
        reply = self.aging(tenant="alpha", sort="age")
        self.assertEqual(reply.status, 400, reply.text)
        self.assertIn("sort", reply.json()["error"])

    def test_only_live_and_limit_narrow_the_rows_not_the_counts(self):
        full = self.aging(tenant="alpha", kind="pr", only="all").json()
        live = self.aging(tenant="alpha", kind="pr", only="live").json()
        self.assertLessEqual(len(live["rows"]), len(full["rows"]))
        self.assertTrue(all(row["live"] in ("live", "unmerged") for row in live["rows"]))
        # the fixture store is fully closed, so this pins the contract, not a
        # row count: the table is capped, the counts describe the whole cohort
        limited = self.aging(tenant="alpha", kind="story", limit=1).json()
        self.assertLessEqual(len(limited["rows"]), 1)
        unlimited = self.aging(tenant="alpha", kind="story").json()
        self.assertEqual(limited["counts"]["open"], unlimited["counts"]["open"])

    def test_a_repeated_request_is_served_from_cache(self):
        real = rust_compute.aging
        with mock.patch.object(
            rust_compute, "aging", side_effect=real,
        ) as aging:
            first = self.aging(tenant="alpha", kind="pr", days=30)
            second = self.aging(tenant="alpha", kind="pr", days=30)
            self.assertEqual(first.status, 200, first.text)
            self.assertEqual(second.body, first.body)
            self.assertEqual(aging.call_count, 1)     # one build, not two
            # a different clock is a different answer (and a different key)
            third = self.aging(tenant="alpha", kind="pr", stage="cycle", days=30)
            self.assertEqual(third.status, 200, third.text)
            self.assertEqual(aging.call_count, 2)

    def test_the_fixed_threshold_source_restores_the_constants(self):
        payload = self.aging(tenant="alpha", kind="pr", thresholds="fixed").json()
        self.assertEqual(payload["thresholds_mode"], "fixed")
        self.assertIn("fixed", payload["rule_thresholds"]["stale_prs"]["source"])
        self.assertEqual(payload["rule_thresholds"]["stale_prs"]["threshold_hours"], 40.0)


class SummaryRunTests(unittest.TestCase):
    """prd/38 #18: PR counts come from the run that saw PRs, not the latest run.

    A combined tenant has a Bitbucket run (PRs) followed by a Jira run (issues).
    The Jira run is the latest snapshot and legitimately reports 0 PRs seen;
    Sources used to print "131 kept of 0 seen" because it read that run.
    """

    def test_pr_counts_come_from_the_pr_bearing_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = make_store(root, "combined", n=8, seed=11)
            con = connect(db)
            try:
                pr_run = con.execute(
                    "SELECT as_of, prs_seen, prs_kept FROM ingest_runs"
                    " ORDER BY as_of DESC LIMIT 1"
                ).fetchone()
                later = pr_run[0] + timedelta(hours=2)
                write_run(con, {
                    "run_id": "fixture-jira-after",
                    "source": "jira-cloud",
                    "as_of": later,
                    "source_watermark": later,
                    "classifier_version": "deterministic-v1",
                    "prs_seen": 0,
                    "prs_kept": 0,
                    "prs_dropped": 0,
                    "events_written": 0,
                    "events_skipped": 0,
                    "issues_seen": 3,
                    "issues_kept": 3,
                    "issues_skipped": 0,
                })
                result = summary(con)
            finally:
                con.close()
            self.assertEqual(result["source"], "jira-cloud")   # snapshot is latest
            self.assertEqual(result["prs_seen"], int(pr_run[1]))
            self.assertEqual(result["prs_kept"], int(pr_run[2]))
            self.assertGreater(result["prs_seen"], 0)
            # prd/63 F27: every source run is reported, not only the latest.
            self.assertGreaterEqual(len(result["runs"]), 2)
            self.assertEqual(result["runs"][-1]["source"], "jira-cloud")
            self.assertTrue(all(row["source"] for row in result["runs"]))

    def test_a_store_with_no_pr_run_reports_zero_not_a_crash(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = make_store(root, "jira-only", n=4, seed=12)
            con = connect(db)
            try:
                con.execute("UPDATE ingest_runs SET prs_seen = 0, prs_kept = 0, prs_dropped = 0")
                result = summary(con)
            finally:
                con.close()
            self.assertEqual(result["prs_seen"], 0)
            self.assertEqual(result["prs_kept"], 0)
            self.assertEqual(result["prs_dropped"], 0)


# --------------------------------------------------------------------------- #
# prd/61: annotations + before/after through the real app
# --------------------------------------------------------------------------- #
class AnnotationEndpointTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name).resolve()
        make_store(cls.dir, "cmp", n=24, seed=777)
        cls.patches = [
            mock.patch.object(app_module, "TENANTS_DIR", cls.dir),
            mock.patch.object(app_module, "DEFAULT_TENANT", ""),
            mock.patch.object(app_module, "LOG", False),
            mock.patch.object(
                app_module, "CALENDAR_CONFIG", cls.dir / "no-calendar.yaml",
            ),
        ]
        for patch in cls.patches:
            patch.start()

    @classmethod
    def tearDownClass(cls):
        for patch in reversed(cls.patches):
            patch.stop()
        cls.tmp.cleanup()

    def setUp(self):
        app_module._analysis_cache = None
        app_module._trend_cache.clear()
        app_module._compare_cache.clear()
        con = connect(self.dir / "cmp.duckdb")
        try:
            con.execute("DELETE FROM annotations")
        finally:
            con.close()

    def _post(self, payload) -> Reply:
        return call(
            "/api/annotations", method="POST", query="tenant=cmp",
            body=json.dumps(payload).encode(),
            headers=[(b"content-type", b"application/json")],
        )

    def _split(self) -> str:
        body = get("/api/health", tenant="cmp").json()
        first = datetime.fromisoformat(body["first_ts"].replace("Z", ""))
        last = datetime.fromisoformat(body["last_ts"].replace("Z", ""))
        middle = first + (last - first) / 2
        return middle.date().isoformat()

    def test_an_unknown_kind_is_a_400_and_lists_the_closed_vocabulary(self):
        reply = self._post({"date": self._split(), "kind": "deploy_freeze"})
        self.assertEqual(reply.status, 400, reply.body)
        self.assertIn("review_sla", reply.json()["valid"])

    def test_compare_validation_names_the_metric_and_the_split(self):
        bad_metric = get("/api/trend/compare", tenant="cmp",
                         metric="nope", split=self._split())
        self.assertEqual(bad_metric.status, 400)
        self.assertIn("metric must be one of", bad_metric.json()["error"])
        bad_split = get("/api/trend/compare", tenant="cmp",
                        metric="cycle_median", split="yesterday")
        self.assertEqual(bad_split.status, 400)
        self.assertIn("split", bad_split.json()["error"])
        missing = get("/api/trend/compare", tenant="cmp", metric="cycle_median")
        self.assertEqual(missing.status, 400)

    def test_a_repeat_compare_is_cached(self):
        split = self._split()
        first = get("/api/trend/compare", tenant="cmp",
                    metric="cycle_median", split=split)
        second = get("/api/trend/compare", tenant="cmp",
                     metric="cycle_median", split=split)
        self.assertEqual(first.status, 200, first.body)
        self.assertEqual(first.body, second.body)
        self.assertTrue(app_module._compare_cache)
        body = first.json()
        self.assertIn("outcome", body)
        self.assertIn(body["outcome"],
                      ("better", "worse", "no_clear_change", "cant_tell"))
        self.assertIn("ci", body)
        self.assertIn("basis", body)

    def test_an_annotation_write_invalidates_the_compare_cache(self):
        split = self._split()
        before = get("/api/trend/compare", tenant="cmp",
                     metric="cycle_median", split=split).json()
        self.assertIsNone(before["annotation"])
        created = self._post({"date": split, "kind": "review_sla", "value": 4})
        self.assertEqual(created.status, 201, created.body)
        after = get("/api/trend/compare", tenant="cmp",
                    metric="cycle_median", split=split).json()
        self.assertEqual(after["annotation"]["label"], "review SLA 4 h")


if __name__ == "__main__":
    unittest.main()


class VerdictEndpointTests(unittest.TestCase):
    """prd/58: ``/api/verdict`` — one constraint, the ladder, cache, 400s."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name).resolve()
        # prd/58 needs a *ticket* cohort (20+ completed stories), which the
        # Bitbucket fixture generator does not produce — use the verdict
        # fixture's hand-written store for the available path, and the small
        # PR-only store for the refusal.
        from tests.test_verdict import ranked_store

        cls.big = ranked_store().write(cls.dir / "ranked.duckdb")
        cls.small = make_store(cls.dir, "small", n=5, seed=404)
        cls.patches = [
            mock.patch.object(app_module, "TENANTS_DIR", cls.dir),
            mock.patch.object(app_module, "DEFAULT_TENANT", ""),
            mock.patch.object(app_module, "bridge", BrowserBridge()),
            mock.patch.object(app_module, "LOG", False),
            mock.patch.dict(os.environ, {
                app_module.HARNESS_TOKEN_ENV: TOKEN,
                app_module.HARNESS_TOKEN_FILE_ENV: str(cls.dir / ".harness-token"),
            }),
        ]
        for patch in cls.patches:
            patch.start()

    @classmethod
    def tearDownClass(cls):
        for patch in reversed(cls.patches):
            patch.stop()
        cls.tmp.cleanup()

    def verdict(self, **query):
        return get("/api/verdict", **query)

    def test_the_payload_is_one_constraint_a_clock_and_a_ladder(self):
        reply = self.verdict(tenant="ranked")
        self.assertEqual(reply.status, 200, reply.text)
        payload = reply.json()
        self.assertTrue(payload["ok"])
        self.assertEqual(reply.headers["x-tenant"], "ranked")
        self.assertEqual(payload["tenant"], "ranked")
        self.assertTrue(payload["available"])
        self.assertIsNotNone(payload["constraint"])
        for key in ("as_of", "hours_mode", "window", "constraint", "pools",
                    "holders", "adjacent", "exploit", "ladder", "next",
                    "available", "note", "basis", "rule_rungs", "current_rung"):
            self.assertIn(key, payload)
        self.assertIn(payload["constraint"]["station"],
                      ("refine", "plan", "start", "develop", "review", "verify"))
        # one clock per concept: the pool is the story clock, the holders the
        # PR ball clock — never summed, and both labelled
        self.assertEqual(payload["constraint"]["clock"], "story")
        self.assertEqual(payload["constraint"]["hours_kind"], "story")
        self.assertEqual(payload["holders"]["clock"], "pr-holder")
        self.assertIn("story clock", payload["basis"])
        self.assertIn("PR ball clock", payload["basis"])
        self.assertEqual([row["step"] for row in payload["ladder"]],
                         ["exploit", "subordinate", "elevate"])
        for rung in payload["ladder"]:
            self.assertIn(rung["state"], ("open", "blocked", "done"))
            self.assertIn("note", rung)
            # a blocked elevation is always the exploit rung's consequence
            if rung["step"] == "elevate" and rung["state"] == "blocked":
                exploit = next(item for item in payload["ladder"]
                               if item["step"] == "exploit")
                self.assertEqual(exploit["state"], "open")
                self.assertIn("exploit first", rung["reason"])

    def test_a_window_under_min_n_refuses_with_a_stated_reason(self):
        payload = self.verdict(tenant="small").json()
        self.assertFalse(payload["available"])
        self.assertIn("needs 20", payload["note"])
        # a refusal is not a zero-filled card: the ranking and the ladder stay
        self.assertTrue(payload["pools"])
        self.assertEqual(payload["ladder"][0]["step"], "exploit")

    def test_an_unknown_repo_is_a_400_listing_the_repos(self):
        reply = self.verdict(tenant="ranked", repo="nope/nope")
        self.assertEqual(reply.status, 400, reply.text)
        body = reply.json()
        self.assertFalse(body["ok"])
        self.assertIn("repo must be one of", body["error"])

    def test_an_unknown_parameter_is_rejected_not_ignored(self):
        reply = self.verdict(tenant="ranked", level="person")
        self.assertEqual(reply.status, 400, reply.text)
        self.assertIn("level", reply.json()["error"])

    def test_every_percentage_rule_carries_its_cohort(self):
        """UI-7: a headline like "The team spends 31% …" never travels alone.

        The ladder's rule titles are the Rules page's headlines verbatim; the
        suggestion each came from already carries `sample`, so the endpoint
        copies it as `n` instead of computing a second cohort.
        """
        payload = {"ladder": [{"step": "exploit", "rules": [
            {"id": "jira-waiting-time",
             "title": "The team spends 31% of ticket cycle time in the created → ready segment"},
            {"id": "stale-prs", "title": "4 stale PRs — 3 open past 1 d 3 h"},
        ]}]}
        app_module._attach_rule_samples(payload, [
            {"id": "jira-waiting-time", "sample": 139},
            {"id": "stale-prs"},
        ])
        rules = payload["ladder"][0]["rules"]
        self.assertEqual(rules[0]["n"], 139)
        self.assertNotIn("n", rules[1], "a rule without a sample gets no invented cohort")
        # no suggestions at all is a no-op, never a crash
        self.assertEqual(
            app_module._attach_rule_samples({"ladder": []}, None), {"ladder": []},
        )

    def test_the_second_request_is_cached_and_the_lab_runs_once(self):
        # a fresh (store, window) so the assertion measures this test's calls
        with app_module._verdict_lock:
            app_module._verdict_cache.clear()
        with app_module._advice_lock:
            app_module._advice_cache.clear()
        real_verdict = app_module.verdict_view.verdict
        real_advice = app_module._advice_payload
        with mock.patch.object(
            app_module.verdict_view, "verdict", side_effect=real_verdict,
        ) as built, mock.patch.object(
            app_module, "_advice_payload", side_effect=real_advice,
        ) as advice:
            first = self.verdict(tenant="ranked", days=31)
            second = self.verdict(tenant="ranked", days=31)
            self.assertEqual(first.status, 200, first.text)
            self.assertEqual(second.body, first.body)
            self.assertEqual(built.call_count, 1)      # one build, not two
            self.assertEqual(advice.call_count, 1)     # the lab's report is shared
