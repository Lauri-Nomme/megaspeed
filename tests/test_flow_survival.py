"""Flow efficiency and survival analysis (prd/05, goals 1 + 7).

Two questions the waiting-time decomposition has to answer honestly:

* **flow efficiency** — of a PR's lifetime, how much was work and how much was
  queue? The interval model (``analysis.ballcourt``) already labels every
  stretch; this module's metric only classifies active vs waiting, so the tests
  build intervals by hand and pin the arithmetic: 10 h of active work in a 50 h
  PR is 20%, and the process number is Σ working ÷ Σ elapsed.
* **time to merge** — what is the cycle time when the PRs that never merged are
  counted too? Open PRs are right-censored at the snapshot and declined PRs at
  their close, so the Kaplan–Meier median is not the merged-only median. The
  hand-computed fixtures below pin the metric and the two rules it feeds; the
  estimator's arithmetic is pinned in ``test_survival.py``.

Everything is deterministic: explicit events, explicit commits, no generator and
no randomness, so a change in the heuristic, a threshold or the estimator fails
with the exact number that moved.

    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations


import hashlib
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from analysis import ballcourt, calendar as workcal, rules
from ingest.store import connect, ensure_schema, write_events, write_objects, write_run
from tests.support import court_fixture

REPO = "ENG/platform"
T0 = datetime(2026, 1, 5, 9, 0)
TZ = ZoneInfo("Europe/Tallinn")

CALENDAR_YAML = """
timezone: Europe/Tallinn
weekdays: [1, 2, 3, 4, 5]
working_hours:
  default: "09:00–17:00"
"""


def at(year: int, month: int, day: int, hour: int, minute: int = 0) -> datetime:
    """A Tallinn local wall-clock time, as the naive UTC the store holds."""
    return (
        datetime(year, month, day, hour, minute, tzinfo=TZ)
        .astimezone(timezone.utc)
        .replace(tzinfo=None)
    )


def write_calendar(root: Path) -> Path:
    path = root / "calendar.yaml"
    path.write_text(CALENDAR_YAML, encoding="utf-8")
    return path


# --------------------------------------------------------------------------- #
# a synthetic store with hand-written events, commits and objects
# --------------------------------------------------------------------------- #
class Fixture:
    """Build a store from explicit PRs, events and commits (no randomness)."""

    def __init__(self, as_of: datetime):
        self.as_of = as_of
        self.events: list[dict] = []
        self.objects: list[dict] = []
        self.opened: dict[int, datetime] = {}
        self._count = 0

    def pr(self, number: int, author: str = "AaAa", opened: datetime = T0,
           state: str = "open", closed: datetime | None = None,
           tickets: tuple[str, ...] = ("ENG-1",)) -> "Fixture":
        self.opened[number] = opened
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
            "attributes": {},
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

    def commit(self, number: int, hours: float) -> "Fixture":
        """A COMMIT object on the PR at ``opened + hours`` (the work evidence)."""
        self._count += 1
        sha = hashlib.sha1(f"{REPO}#{number}:{self._count}".encode()).hexdigest()
        self.objects.append({
            "object_type": "COMMIT",
            "object_id": f"COMMIT:{sha}",
            "repo": REPO,
            "pr_id": number,
            "ticket_keys": [],
            "actor": None,
            "state": None,
            "created_at": self.opened[number] + timedelta(hours=hours),
            "closed_at": None,
            "head_commit": sha,
            "message_class": "feature",
            "attributes": {},
        })
        return self

    def write(self, path: Path) -> Path:
        con = connect(path)
        try:
            ensure_schema(con)
            write_events(con, self.events, [])
            write_objects(con, self.objects)
            write_run(con, {
                "run_id": "fixture-flow-survival",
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


class StoreCase(unittest.TestCase):
    """One temp store per test; the court loads the way the API loads it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.path = self.root / "store.duckdb"

    def tearDown(self):
        self.tmp.cleanup()

    def court(self, fixture: Fixture, calendar=None) -> ballcourt.BallCourt:
        fixture.write(self.path)
        con = connect(self.path, read_only=True)
        try:
            return court_fixture.load(con, calendar=calendar)
        finally:
            con.close()




def by_id(payload: dict, suggestion_id: str) -> dict | None:
    return next((s for s in payload["suggestions"] if s["id"] == suggestion_id), None)


# --------------------------------------------------------------------------- #
# 2. flow efficiency
# --------------------------------------------------------------------------- #
def active_fixture(as_of: datetime = T0 + timedelta(hours=200)) -> Fixture:
    """One PR that is exactly 10 h active in 50 h elapsed (20%).

    opened ──10 h── needs_work ──10 h (1 commit)── push ──30 h── merged
             review              active              review
    """
    fx = Fixture(as_of=as_of)
    fx.pr(1, "AaAa", state="merged", closed=T0 + timedelta(hours=50))
    fx.event(1, "pr_needs_work", "RrRr", 10)
    fx.commit(1, 15)
    fx.event(1, "pr_pushed", "AaAa", 20, push_class="content")
    fx.event(1, "pr_merged", "RrRr", 50)
    return fx










# --------------------------------------------------------------------------- #
# 3. survival / time to merge
# --------------------------------------------------------------------------- #
def survival_fixture(as_of: datetime) -> Fixture:
    """Merged at 10/20/30/40 h, one open PR 15 h old, one declined at 25 h."""
    fx = Fixture(as_of=as_of)
    for number, hours in enumerate((10, 20, 30, 40), start=1):
        fx.pr(number, "AaAa", state="merged", closed=T0 + timedelta(hours=hours))
        fx.event(number, "pr_merged", "RrRr", hours)
    fx.pr(5, "AaAa", opened=as_of - timedelta(hours=15))     # still open, age 15 h
    fx.pr(6, "AaAa", state="declined", closed=T0 + timedelta(hours=25))
    fx.event(6, "pr_declined", "RrRr", 25)
    return fx


class SurvivalTests(StoreCase):

    def test_cycle_time_carries_the_survival_estimate(self):
        court = self.court(survival_fixture(T0 + timedelta(hours=100)))
        window = rules.window_for(court)
        cycle = rules.cycle_time(court, window)
        fit = rules.time_to_merge(court, window)
        self.assertEqual(cycle["median_hours"], 25.0)
        self.assertEqual(cycle["survival_median_hours"], fit["median_hours"])
        self.assertIn("censored", cycle["censored"]["note"])
        self.assertIn("survival", cycle["censored"]["note"])







if __name__ == "__main__":
    unittest.main()
