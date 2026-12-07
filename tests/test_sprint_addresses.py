"""Sprint addresses (prd/99 §2): label, number, id and the relative forms.

Every case runs against a real DuckDB store built by the same fixture shape the
other sprint tests use. The store deliberately separates the store's own ids
from the team's sprint numbers (id 2 is label ``S352``), so a test that passes by
"the number happened to equal the id" cannot exist here.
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

from ingest.store import connect, ensure_schema, write_events, write_objects, write_run
from server import app as app_module

REPO = "DEMO/widget"
T0 = datetime(2026, 1, 5, 9, 0)          # a Monday
AS_OF = datetime(2026, 3, 2, 12, 0)
DAY = timedelta(days=1)


class Fixture:
    """Sprints on the clock, with ids that never equal the sprint numbers."""

    def __init__(self, as_of: datetime = AS_OF):
        self.as_of = as_of
        self.events: list[dict] = []
        self.relations: list[tuple[str, str, str]] = []
        self.objects: list[dict] = []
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

    def sprint(self, sid: int, start: datetime, *, number: int,
               state: str = "closed", end: datetime | None = None) -> None:
        self._object(
            "SPRINT", f"SPRINT:DEMO#{sid}", state=state, created_at=start,
            closed_at=end if state == "closed" else None,
            attributes={"sprint_no": number},
        )

    def story(self, key: str, sprint_id: int, created: datetime) -> None:
        self._object(
            "STORY", f"STORY:{key}", ticket_keys=[key], actor="AaAa",
            state="open", created_at=created,
            attributes={"summary_class": "feature", "epic_key": "DEMO-1"},
        )
        self._count += 1
        event_key = f"{key}:{self._count}"
        self.events.append({
            "event_key": event_key, "ts": created + timedelta(hours=1),
            "activity": "sprint_added", "actor": "AaAa", "repo": None, "pr_id": None,
            "attributes": {"sprint_id": sprint_id},
            "classifier_version": "deterministic-v1",
            "content_hash": hashlib.blake2b(event_key.encode(), digest_size=8).hexdigest(),
            "as_of": self.as_of,
        })
        self.relations.append((event_key, "STORY", f"STORY:{key}"))
        self.relations.append((event_key, "SPRINT", f"SPRINT:DEMO#{sprint_id}"))

    def write(self, path: Path) -> Path:
        con = connect(path)
        try:
            ensure_schema(con)
            write_events(con, self.events, self.relations)
            write_objects(con, self.objects)
            write_run(con, {
                "run_id": "fixture-sprint-addresses", "source": "fixture",
                "as_of": self.as_of, "source_watermark": self.as_of,
                "classifier_version": "deterministic-v1",
                "prs_seen": 0, "prs_kept": 0, "prs_dropped": 0,
                "events_written": len(self.events), "events_skipped": 0,
                "issues_seen": 1, "issues_kept": 1, "issues_skipped": 0,
            })
        finally:
            con.close()
        return path


def fixture() -> Fixture:
    fx = Fixture()
    # S351/S352: two closed sprints whose ids are not their numbers.
    fx.sprint(1, T0, number=351, state="closed", end=T0 + 14 * DAY)
    fx.sprint(2, T0 + 15 * DAY, number=352, state="closed", end=T0 + 29 * DAY)
    # S353: the sprint in flight at AS_OF.
    fx.sprint(3, AS_OF - 13 * DAY, number=353, state="active")
    # S354: a planned sprint that starts after the snapshot.
    fx.sprint(4, AS_OF + 7 * DAY, number=354, state="future")
    # Two boards with the same number: a label/number must not pick one.
    fx.sprint(10, T0 - 60 * DAY, number=400, state="closed", end=T0 - 46 * DAY)
    fx.sprint(11, T0 - 45 * DAY, number=400, state="closed", end=T0 - 31 * DAY)
    # id 5 is also another sprint's number: a numeric address is ambiguous.
    fx.sprint(5, T0 - 100 * DAY, number=500, state="closed", end=T0 - 86 * DAY)
    fx.sprint(6, T0 - 80 * DAY, number=5, state="closed", end=T0 - 66 * DAY)
    # a membership for a sprint object the store never kept (prd/68 F-02)
    fx.story("DEMO-1", 999, AS_OF - 20 * DAY)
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


class SprintAddressTests(unittest.TestCase):
    tenant = "demo"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name).resolve()
        fixture().write(self.dir / f"{self.tenant}.duckdb")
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
            (app_module._sprint_cache, app_module._sprint_lock),
            (app_module._forecast_series_cache, app_module._forecast_lock),
            (app_module._forecast_cache, app_module._forecast_lock),
        ):
            with lock:
                cache.clear()
        with app_module._calendar_lock:
            app_module._calendar_cache.clear()

    def sprint(self, address: str, tenant: str | None = None) -> Reply:
        return get(f"/api/sprint/{address}", tenant=tenant or self.tenant)

    def digest(self, address: str, tenant: str | None = None) -> Reply:
        return get(f"/api/digest/sprint/{address}", tenant=tenant or self.tenant)

    # -- label / number / id ------------------------------------------------ #
    def test_label_number_and_id_reach_the_same_sprint(self):
        for address, form in (("S352", "label"), ("s352", "label"),
                              ("352", "number"), ("2", "id")):
            reply = self.sprint(address)
            self.assertEqual(reply.status, 200, (address, reply.body))
            resolved = reply.json()["resolved"]
            self.assertEqual(resolved, {"id": 2, "label": "S352", "form": form},
                             address)
            self.assertEqual(reply.json()["sprint"]["sprint_id"], 2, address)
            self.assertEqual(reply.json()["sprint"]["sprint_no"], 352, address)

    def test_the_digest_route_resolves_the_same_addresses(self):
        for address in ("S352", "352", "2"):
            reply = self.digest(address)
            self.assertEqual(reply.status, 200, (address, reply.body))
            self.assertEqual(reply.json()["resolved"]["id"], 2, address)
            self.assertEqual(reply.json()["resolved"]["label"], "S352", address)

    def test_a_membership_without_a_sprint_object_resolves_by_id(self):
        reply = self.sprint("999")
        self.assertEqual(reply.status, 200, reply.body)
        self.assertEqual(reply.json()["sprint"]["sprint_id"], 999)
        self.assertEqual(reply.json()["resolved"],
                         {"id": 999, "label": "S999", "form": "id"})

    # -- relative forms ----------------------------------------------------- #
    def test_relative_addresses_resolve_against_the_sprint_clock(self):
        cases = {
            "active": (3, "S353"),
            "latest": (3, "S353"),      # S354 starts after the snapshot
            "next": (4, "S354"),
            "previous": (2, "S352"),
        }
        for word, (sid, label) in cases.items():
            reply = self.sprint(word)
            self.assertEqual(reply.status, 200, (word, reply.body))
            self.assertEqual(reply.json()["resolved"],
                             {"id": sid, "label": label, "form": word}, word)

    def test_latest_is_not_the_newest_row(self):
        # S354 (id 4) is the newest row by id and start, but it has not started
        # at the snapshot; `latest` is the sprint the clock is actually in.
        self.assertEqual(self.sprint("latest").json()["resolved"]["id"], 3)
        self.assertEqual(self.sprint("next").json()["resolved"]["id"], 4)

    # -- failures ----------------------------------------------------------- #
    def test_an_unknown_address_is_404_with_the_forms_in_the_hint(self):
        for path in ("S9999", "99999"):
            reply = self.sprint(path)
            self.assertEqual(reply.status, 404, path)
            body = reply.json()
            self.assertFalse(body["ok"])
            self.assertEqual(body["code"], "unaddressable")
            self.assertEqual(body["path"], "address")
            self.assertEqual(body["valid"], ["id", "label", "number", "state"])
            for form in ("id", "label", "number", "state"):
                self.assertIn(form, body["hint"], path)

    def test_a_malformed_address_is_400_invalid_value(self):
        for route in (self.sprint, self.digest):
            reply = route("abc")
            self.assertEqual(reply.status, 400, reply.body)
            body = reply.json()
            self.assertEqual(body["code"], "invalid_value")
            self.assertEqual(body["path"], "address")
            self.assertEqual(body["valid"], ["id", "label", "number", "state"])

    def test_an_ambiguous_label_is_409_with_its_candidates(self):
        for address in ("S400", "400"):
            reply = self.sprint(address)
            self.assertEqual(reply.status, 409, (address, reply.body))
            body = reply.json()
            self.assertEqual(body["code"], "ambiguous")
            self.assertEqual({row["id"] for row in body["candidates"]}, {10, 11})
            self.assertEqual({row["label"] for row in body["candidates"]}, {"S400"})

    def test_a_numeric_address_that_is_both_an_id_and_a_number_is_ambiguous(self):
        reply = self.sprint("5")
        self.assertEqual(reply.status, 409, reply.body)
        body = reply.json()
        self.assertEqual(body["code"], "ambiguous")
        self.assertEqual({row["id"] for row in body["candidates"]}, {5, 6})

    def test_active_without_a_sprint_in_flight_is_a_stated_404(self):
        second = Fixture()
        second.sprint(1, T0, number=351, state="closed", end=T0 + 14 * DAY)
        second.write(self.dir / "noactive.duckdb")
        self.forget()
        reply = self.sprint("active", tenant="noactive")
        self.assertEqual(reply.status, 404)
        self.assertIn("no sprint in flight", reply.json()["error"])


if __name__ == "__main__":
    unittest.main()
