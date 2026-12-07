"""prd/100 — the sprint payload on two clocks, and the sprints portfolio.

The PRD's two opening defects are pinned here:

* **a closed sprint rendered as live** — "day 34 of 34" and "business days
  left" for a sprint that closed weeks ago. A closed sprint now answers
  ``clock.basis: close`` with ``closed_at``, carries ``closed_on`` and its own
  length, and emits no day counters at all;
* **one word, two facts** — "in sprint" is both the sprint's story set and the
  story's current field. Both numbers travel, each with its cohort name, and
  they are not equal for a story pulled out of the sprint.

Also pinned: the closed-cohort KPIs (committed/adopted/done/done points/carry
out) are the state at the close, ``at risk (as of now)`` is explicitly the
snapshot cohort, ``carry_out`` names the destination sprint, and
``GET /api/sprints?days=N`` returns one labelled row per sprint while keeping
prd/26's bands/scope/carry-over payload intact for the sprint page (prd/85).
"""

from __future__ import annotations

import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

from server import app as app_module
from tests.test_digests import AS_OF, DAY, T0, Fixture, get

SPRINT_DONE = 1     # closed, holds a delivered story and a carried-out one
SPRINT_NEXT = 2     # closed, the carry-out destination
SPRINT_ACTIVE = 3   # in flight, with a member pulled back to the backlog


def sprint_fixture() -> Fixture:
    """Three sprints, a carry 1 → 2, and a story removed from the active sprint.

    * ``DEMO-60`` — committed to S1 and done before its close (a normal member);
    * ``DEMO-77`` — committed to S1, added to S2, done inside S2: late for S1,
      delivered for S2, so S1's carry-out has a named destination;
    * ``DEMO-79`` — in the active sprint S3, done at the snapshot;
    * ``DEMO-78`` — added to S3 and then removed: a **member** of S3 that is no
      longer in its current field, so the two sprint populations differ.
    """
    fx = Fixture()
    fx.epic()
    fx.sprint(SPRINT_DONE, T0, T0 + 14 * DAY, state="closed")
    fx.sprint(SPRINT_NEXT, T0 + 14 * DAY, T0 + 28 * DAY, state="closed")
    fx.sprint(SPRINT_ACTIVE, AS_OF - 6 * DAY, None, state="active")

    # a plain committed story delivered inside S1
    fx.story("DEMO-60", T0 + 1 * DAY, number=60, points=3,
             sprint_id=SPRINT_DONE)

    # carried out of S1 into S2 and finished there
    fx._story_object("DEMO-77", T0 + 2 * DAY, T0 + 20 * DAY, points=5)
    fx.event("DEMO-77", "created", T0 + 2 * DAY, "AaAa")
    fx.event("DEMO-77", "sprint_added", T0 + 2 * DAY, "AaAa",
             sprint_id=SPRINT_DONE, at_start=True)
    fx.event("DEMO-77", "sprint_added", T0 + 15 * DAY, "AaAa",
             sprint_id=SPRINT_NEXT)
    fx.event("DEMO-77", "status_changed", T0 + 20 * DAY, "AaAa",
             to_status="done")

    # the active sprint: one delivered member, one pulled back to the backlog
    fx.story("DEMO-79", AS_OF - 5 * DAY, number=79, points=2,
             sprint_id=SPRINT_ACTIVE)
    fx._story_object("DEMO-78", AS_OF - 4 * DAY, None, points=2)
    fx.event("DEMO-78", "created", AS_OF - 4 * DAY, "AaAa")
    fx.event("DEMO-78", "sprint_added", AS_OF - 3 * DAY, "AaAa",
             sprint_id=SPRINT_ACTIVE)
    fx.event("DEMO-78", "sprint_removed", AS_OF - 2 * DAY, "AaAa",
             sprint_id=SPRINT_ACTIVE)
    return fx


def kpis(body: dict) -> dict:
    return {kpi["label"]: kpi for kpi in body["kpis"]}


class SprintSurfaceCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name).resolve()
        sprint_fixture().write(cls.dir / "demo.duckdb")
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

    def digest(self, sprint_id) -> dict:
        reply = get(f"/api/digest/sprint/{sprint_id}", tenant="demo")
        self.assertEqual(reply.status, 200, reply.body)
        return reply.json()

    def page(self, sprint_id) -> dict:
        reply = get(f"/api/sprint/{sprint_id}", tenant="demo")
        self.assertEqual(reply.status, 200, reply.body)
        return reply.json()


class ClosedSprintClockTests(SprintSurfaceCase):
    def test_closed_sprint_no_longer_renders_as_day_n_of_m(self):
        # the defect: sprint(17988) said "day 34 of 34" for a sprint closed
        # three weeks earlier. The fix is the clock, not a smaller day count.
        body = self.digest(SPRINT_DONE)
        labels = kpis(body)
        self.assertNotIn("day", labels)
        self.assertNotIn("business days left", labels)
        self.assertNotRegex(body["answer"], r"day \d+ of")
        self.assertNotIn("business days left", body["answer"])

    def test_closed_sprint_states_its_close_and_its_length(self):
        body = self.digest(SPRINT_DONE)
        page = self.page(SPRINT_DONE)
        band = page["sprint"]
        self.assertEqual(body["clock"]["basis"], "close")
        self.assertEqual(body["clock"]["closed_at"], band["end"])
        self.assertEqual(body["clock"]["labels"]["kpis"], "as of close")
        self.assertEqual(body["clock"]["labels"]["rows"], "as of now")
        self.assertEqual(body["sprint"]["state"], "closed")
        self.assertEqual(body["sprint"]["closed_on"], band["end"])
        self.assertEqual(body["sprint"]["start"], band["start"])
        self.assertGreater(body["sprint"]["calendar_days"], 0)
        self.assertGreater(body["sprint"]["business_days"], 0)
        labels = kpis(body)
        self.assertEqual(labels["calendar days"]["value"],
                         body["sprint"]["calendar_days"])
        self.assertEqual(labels["business days"]["value"],
                         body["sprint"]["business_days"])
        self.assertIn("closed after", body["answer"])

    def test_closed_kpis_are_the_state_at_close(self):
        body = self.digest(SPRINT_DONE)
        band = self.page(SPRINT_DONE)["sprint"]
        labels = kpis(body)
        self.assertEqual(labels["committed"]["value"], band["committed"])
        self.assertEqual(labels["adopted"]["value"], band["adopted"])
        self.assertEqual(labels["done (as of close)"]["value"],
                         band["done_by_end"])
        self.assertEqual(labels["done points (as of close)"]["value"],
                         band["done_points"])
        self.assertEqual(labels["carry out (as of close)"]["value"],
                         len(band["carried_out"]))
        self.assertEqual(body["cohorts"]["done"]["state"], "state_at_close")

    def test_carry_out_names_the_destination_sprint(self):
        body = self.digest(SPRINT_DONE)
        carry = body["carry_out"]
        self.assertEqual(carry["basis"], "as of close")
        self.assertEqual(carry["total"],
                         len(self.page(SPRINT_DONE)["sprint"]["carried_out"]))
        rows = {row["key"]: row for row in carry["rows"]}
        self.assertIn("DEMO-77", rows)
        self.assertEqual(rows["DEMO-77"]["destination"], "S2")
        self.assertEqual(rows["DEMO-77"]["destination_sprint_id"], SPRINT_NEXT)
        self.assertTrue(rows["DEMO-77"]["reappears"])
        self.assertGreaterEqual(carry["named"], 1)

    def test_at_risk_now_is_the_snapshot_cohort_and_says_so(self):
        body = self.digest(SPRINT_DONE)
        page = self.page(SPRINT_DONE)
        labels = kpis(body)
        self.assertEqual(labels["at risk (as of now)"]["value"],
                         page["at_risk"]["count"])
        self.assertEqual(body["clock"]["labels"]["at_risk_now"], "as of now")
        self.assertEqual(body["cohorts"]["at_risk_now"]["basis"], "snapshot")
        self.assertEqual(body["cohorts"]["at_risk_now"]["label"], "as of now")


class ActiveSprintClockTests(SprintSurfaceCase):
    def test_active_sprint_keeps_the_snapshot_clock_and_day_counters(self):
        body = self.digest(SPRINT_ACTIVE)
        page = self.page(SPRINT_ACTIVE)
        labels = kpis(body)
        self.assertEqual(body["clock"]["basis"], "snapshot")
        self.assertNotIn("closed_at", body["clock"])
        self.assertEqual(labels["day"]["value"], page["clock"]["day"])
        self.assertIn("business days left", labels)
        self.assertEqual(body["sprint"]["state"], "active")
        self.assertIsNone(body["sprint"]["closed_on"])
        self.assertIn("is day", body["answer"])

    def test_an_active_sprint_has_no_carry_out(self):
        body = self.digest(SPRINT_ACTIVE)
        self.assertNotIn("carry out", " ".join(kpis(body)))
        self.assertNotIn("carry_out", body)

    def test_the_two_sprint_populations_are_both_labelled(self):
        body = self.digest(SPRINT_ACTIVE)
        band = self.page(SPRINT_ACTIVE)["sprint"]
        labels = kpis(body)
        self.assertEqual(labels["in sprint (members)"]["value"],
                         band["story_count"])
        self.assertEqual(labels["in sprint (current field)"]["value"],
                         band["current_count"])
        # DEMO-78 was added to the sprint and removed: a member, not a field
        self.assertNotEqual(labels["in sprint (members)"]["value"],
                            labels["in sprint (current field)"]["value"])
        self.assertEqual(body["cohorts"]["in_sprint"]["dimension"],
                         "sprint_member")
        self.assertEqual(body["cohorts"]["in_sprint_now"]["dimension"],
                         "sprint_current")


class SprintPortfolioTests(SprintSurfaceCase):
    def portfolio(self, days=60) -> dict:
        reply = get("/api/sprints", tenant="demo", days=days)
        self.assertEqual(reply.status, 200, reply.body)
        return reply.json()

    def test_prd_26_payload_is_still_there(self):
        body = self.portfolio()
        for key in ("sprints", "scope", "carry_over", "active", "delivery",
                    "window", "ok", "tenant"):
            self.assertIn(key, body)

    def test_one_row_per_sprint_sorted_by_start_with_the_current_marked(self):
        body = self.portfolio()
        rows = body["portfolio"]["rows"]
        ids = [row["sprint_id"] for row in rows]
        self.assertEqual(ids, sorted(ids))
        self.assertEqual({row["sprint_id"] for row in rows},
                         {SPRINT_DONE, SPRINT_NEXT, SPRINT_ACTIVE})
        current = [row for row in rows if row["current"]]
        self.assertEqual([row["sprint_id"] for row in current], [SPRINT_ACTIVE])
        self.assertEqual(body["portfolio"]["current"], SPRINT_ACTIVE)
        self.assertEqual(
            {row["sprint_id"]: row["label"] for row in rows}[SPRINT_DONE], "S1",
        )

    def test_each_row_carries_its_clock_and_cohorts(self):
        rows = {row["sprint_id"]: row
                for row in self.portfolio()["portfolio"]["rows"]}
        closed = rows[SPRINT_DONE]
        active = rows[SPRINT_ACTIVE]
        self.assertEqual(closed["state"], "closed")
        self.assertEqual(closed["clock"]["basis"], "close")
        self.assertEqual(closed["clock"]["closed_at"],
                         self.page(SPRINT_DONE)["sprint"]["end"])
        self.assertEqual(closed["cohorts"]["done"]["state"], "state_at_close")
        self.assertIsNotNone(closed["carry_out"])
        self.assertEqual(active["state"], "active")
        self.assertEqual(active["clock"]["basis"], "snapshot")
        self.assertNotIn("closed_at", active["clock"])
        self.assertIsNone(active["carry_out"])
        self.assertEqual(active["cohorts"]["at_risk_now"]["label"], "as of now")

    def test_rows_disclose_the_two_sprint_populations(self):
        rows = {row["sprint_id"]: row
                for row in self.portfolio()["portfolio"]["rows"]}
        active = rows[SPRINT_ACTIVE]
        band = self.page(SPRINT_ACTIVE)["sprint"]
        self.assertEqual(active["in_sprint"], band["story_count"])
        self.assertEqual(active["in_sprint_now"], band["current_count"])
        self.assertNotEqual(active["in_sprint"], active["in_sprint_now"])
        self.assertIn("sprint_member",
                      self.portfolio()["portfolio"]["cohorts"]["in_sprint"])

    def test_each_row_ids_its_length_cycle_and_throughput(self):
        row = {row["sprint_id"]: row
               for row in self.portfolio()["portfolio"]["rows"]}[SPRINT_DONE]
        band = self.page(SPRINT_DONE)["sprint"]
        self.assertEqual(row["committed"], band["committed"])
        self.assertEqual(row["adopted"], band["adopted"])
        self.assertEqual(row["done"], band["done_by_end"])
        self.assertEqual(row["calendar_days"],
                         self.digest(SPRINT_DONE)["sprint"]["calendar_days"])
        for key in ("cycle_p50", "cycle_p85", "cycle_p50_n", "cycle_p85_n",
                    "throughput", "throughput_total"):
            self.assertIn(key, row)
        self.assertEqual(row["throughput_total"], sum(row["throughput"].values()))

    def test_a_short_window_drops_the_old_sprints(self):
        self.assertEqual(len(self.portfolio(days=60)["portfolio"]["rows"]), 3)
        narrow = self.portfolio(days=7)["portfolio"]["rows"]
        self.assertEqual([row["sprint_id"] for row in narrow], [SPRINT_ACTIVE])


if __name__ == "__main__":
    unittest.main()
