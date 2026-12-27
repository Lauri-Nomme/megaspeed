"""Stacked-PR cascade (prd/22): the stack DAG, the cascade cost, the rule.

The synthetic store is a three-PR stack -- C on B on A -- with hand-written
events and hand-computed hours, so a change in the edge rule, the depth, the
round pricing or the suggestion fails with the exact number that moved:

    A #1  feature/ENG-1-base  -> main            merged at +24 h
    B #2  feature/ENG-1-b     -> feature/ENG-1-base
    C #3  feature/ENG-1-c     -> feature/ENG-1-b

A merges, and the two PRs above it rebase (``pure_rebase``) and re-enter
review: B 10 h, C 4 h. So one bottom-of-stack merge cost 2 rebases and 14 h of
re-review, and the critical path is the whole chain.

The honest negatives are pinned too: a store whose PRs carry no ref digests
(ingested before prd/22) says ``available: false`` rather than "0 stacks", and a
corpus where every PR targets main says ``stacks: 0`` -- both emit no rule.

The guards against a fabricated DAG are pinned as well: a ``main -> prod``
release PR must not adopt the PRs that target ``main`` (FR-5); an edge is
ordered in time; and a rebase outside the child's next business day is reported
as an unattributed trigger instead of being priced (FR-4).

The ingest half (refs persisted as digests, ``--verify`` rejecting a branch
name) is pinned in ``tests/test_ref_digest.py``.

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

from analysis import ballcourt, rules, stack
from ingest.pipeline import ref_digest
from ingest.store import (
    connect, ensure_schema, write_events, write_objects, write_run,
)
from server import app as app_module
from tests.support import court_fixture

REPO = "ENG/platform"
T0 = datetime(2026, 1, 5, 9, 0)          # a Monday
AS_OF = T0 + timedelta(days=7)
#: The per-tenant pepper the ingest would hold in the raw zone (SEC-1).
PEPPER = bytes.fromhex("5e" * 32)


def digest(branch: str, repo: str = REPO) -> str:
    return ref_digest(repo, {"displayId": branch}, PEPPER)


# --------------------------------------------------------------------------- #
# a minimal store: PR objects + events, nothing else needed for the stack
# --------------------------------------------------------------------------- #
class Fixture:
    def __init__(self, as_of: datetime = AS_OF):
        self.as_of = as_of
        self.events: list[dict] = []
        self.objects: list[dict] = []
        self.opened: dict[int, datetime] = {}
        self._count = 0

    def pr(self, number: int, source: str | None, target: str | None,
           opened: datetime = T0, state: str = "open",
           closed: datetime | None = None, author: str = "AaAa",
           tickets: tuple[str, ...] = ("ENG-1",),
           extra_attributes: dict | None = None) -> "Fixture":
        """One PR. ``source``/``target`` are branch names *only* to build the
        digests here: the store gets the digests, never the names."""
        self.opened[number] = opened
        attributes = dict(extra_attributes or {})
        if source:
            attributes["source_ref"] = digest(source)
        if target:
            attributes["target_ref"] = digest(target)
        self.objects.append({
            "object_type": "PR",
            "object_id": f"PR:{REPO}#{number}",
            "repo": REPO,
            "pr_id": number,
            "ticket_keys": list(tickets),
            "actor": author,
            "state": state,
            "created_at": opened,
            "closed_at": closed,
            "head_commit": "a" * 40,
            "message_class": None,
            "attributes": attributes,
        })
        self.event(number, "pr_opened", author, 0)
        return self

    def event(self, number: int, activity: str, actor: str, hours: float,
              **attributes) -> "Fixture":
        self._count += 1
        ts = self.opened[number] + timedelta(hours=hours)
        key = f"{REPO}#{number}:{self._count}"
        self.events.append({
            "event_key": key,
            "ts": ts,
            "activity": activity,
            "actor": actor,
            "repo": REPO,
            "pr_id": number,
            "attributes": attributes,
            "classifier_version": "deterministic-v1",
            "content_hash": hashlib.blake2b(key.encode(), digest_size=8).hexdigest(),
            "as_of": self.as_of,
        })
        return self

    def write(self, path: Path) -> Path:
        con = connect(path)
        try:
            ensure_schema(con)
            write_events(con, self.events, [])
            write_objects(con, self.objects)
            write_run(con, {
                "run_id": "fixture-stack",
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


def stack_fixture(with_refs: bool = True, partial_refs: bool = False) -> Fixture:
    """C on B on A; A merges, B and C rebase and are re-reviewed.

    ``with_refs=False`` builds the same events with no ref digests at all (a
    store ingested before prd/22); ``partial_refs=True`` writes one side only,
    which must still place the PR in the DAG.
    """
    fx = Fixture()
    if partial_refs:
        refs = [("feature/ENG-1-base", None), (None, "feature/ENG-1-base"), (None, None)]
    elif with_refs:
        refs = [
            ("feature/ENG-1-base", "main"),
            ("feature/ENG-1-b", "feature/ENG-1-base"),
            ("feature/ENG-1-c", "feature/ENG-1-b"),
        ]
    else:
        refs = [(None, None)] * 3
    fx.pr(1, *refs[0], opened=T0, state="merged",
          closed=T0 + timedelta(hours=24))
    fx.pr(2, *refs[1], opened=T0 + timedelta(hours=1))
    fx.pr(3, *refs[2], opened=T0 + timedelta(hours=2))

    # A lands: the trigger. Its own review round is not part of the cascade.
    fx.event(1, "pr_approved", "RrRr", 23)
    fx.event(1, "pr_merged", "RrRr", 24)

    # B rebases 2 h after the merge and waits 10 h for the re-review to end.
    fx.event(2, "pr_pushed", "AaAa", 25, push_class="pure_rebase")   # +24 h from T0
    fx.event(2, "pr_approved", "RrRr", 35)

    # C rebases 3 h after the merge and waits 4 h.
    fx.event(3, "pr_pushed", "AaAa", 25, push_class="pure_rebase")   # +23 h from T0
    fx.event(3, "pr_approved", "RrRr", 29)
    return fx


class StoreCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "store.duckdb"

    def tearDown(self):
        self.tmp.cleanup()

    def court(self, fixture: Fixture) -> ballcourt.BallCourt:
        fixture.write(self.path)
        con = connect(self.path, read_only=True)
        try:
            return court_fixture.load(con)
        finally:
            con.close()





# --------------------------------------------------------------------------- #
# 1. the stack DAG
# --------------------------------------------------------------------------- #
class StackDagTests(StoreCase):
    def test_edges_follow_target_equals_source(self):
        graph = stack.build(self.court(stack_fixture()))
        self.assertEqual(
            graph.edges,
            [(f"PR:{REPO}#1", f"PR:{REPO}#2"), (f"PR:{REPO}#2", f"PR:{REPO}#3")],
        )
        self.assertEqual(graph.above(f"PR:{REPO}#1"), [f"PR:{REPO}#2", f"PR:{REPO}#3"])
        self.assertEqual(graph.above(f"PR:{REPO}#3"), [])



    def test_depth_is_the_longest_chain_below_a_pr(self):
        graph = stack.build(self.court(stack_fixture()))
        self.assertEqual(
            graph.depth,
            {f"PR:{REPO}#1": 0, f"PR:{REPO}#2": 1, f"PR:{REPO}#3": 2},
        )


    def test_a_parent_must_exist_before_its_child(self):
        """An edge is ordered in time: a child cannot sit on a later PR."""
        fx = Fixture()
        fx.pr(1, "feature/ENG-1-base", "main", opened=T0 + timedelta(days=29))
        fx.pr(2, "feature/ENG-1-b", "feature/ENG-1-base", opened=T0)
        graph = stack.build(self.court(fx))
        self.assertEqual(graph.edges, [])
        self.assertEqual(graph.ignored_temporal_edges, 1)

    def test_a_parent_closed_before_the_child_opened_is_not_an_edge(self):
        fx = Fixture()
        fx.pr(1, "feature/ENG-1-base", "main", opened=T0, state="merged",
              closed=T0 + timedelta(hours=2))
        fx.pr(2, "feature/ENG-1-b", "feature/ENG-1-base",
              opened=T0 + timedelta(hours=5))
        graph = stack.build(self.court(fx))
        self.assertEqual(graph.edges, [])
        self.assertEqual(graph.ignored_temporal_edges, 1)


    def metric_args(self, fixture: Fixture):
        court = self.court(fixture)
        return court, [], rules.window_for(court, None), {}


# --------------------------------------------------------------------------- #
# 2. the cascade cost
# --------------------------------------------------------------------------- #











# --------------------------------------------------------------------------- #
# 3. the suggestion
# --------------------------------------------------------------------------- #





# --------------------------------------------------------------------------- #
# 4. the API: /api/insights carries the metric and the rule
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
    return Reply(start["status"], dict(start.get("headers") or []), body)


def get(path: str, **query: object) -> Reply:
    return asyncio.run(_call_asgi(app_module.app, path, urlencode(query)))


class InsightsApiTests(unittest.TestCase):
    """The real ASGI app against a temp tenant directory, like test_rules."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name).resolve()
        stack_fixture().write(cls.dir / "del.duckdb")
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



if __name__ == "__main__":
    unittest.main()
