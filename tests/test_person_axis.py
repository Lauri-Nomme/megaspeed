"""prd/102 — the person axis: two directions, two clocks, one population.

The bug this PRD fixes is a clock: ``people`` reported ``oldest_h: 0`` for a
person whose most important PR had been open 40 hours, because
``waiting_hours`` prices the **last handover**, not the person's own charge.
Every test here is hand-written so the expected hour is the number a reader can
recompute from the fixture:

* unit 1 — the person's open **episode** (``turn_h``/``asked_since``/
  ``charged``), one shared ``phase_of``, ``phase_h`` and ``open_h``;
* unit 2 — direction and scope: the holder point, the ``person`` digest and its
  tool, ``person``/``direction`` on ``/api/delivery``, and ``what_next(people)``
  as **selection** over the team's own candidates;
* unit 3 — the vocabulary: ``stalled``, ``cause``/``action_kind``, ``court``,
  the blocking-edge sentence and the assignee gap.

No calendar: a business hour is one elapsed hour (the ApiCase convention), so
the numbers below are exact.
"""

from __future__ import annotations

import json
import unittest
from datetime import timedelta
from urllib.parse import urlencode

from ingest.store import iso
from tests.query_support import AS_OF, Fixture
from tests.test_query_api import ApiCase, call

HOUR = timedelta(hours=1)


def axis_fixture() -> Fixture:
    """The prd/102 acceptance shapes, all in one store.

    * PR 100 — a reviewer asked **40 h** ago with **two handovers** since
      (opened 60 h ago): ``turn_h`` 40, ``waiting_hours`` 20, ``open_h`` 60;
    * PR 101 — **five** pending reviewers asked at 45/40/30/20/10 h: each owes
      their own episode, and the PR's clock (10 h) is not copied;
    * PR 102 — a **gated sentinel** the delivery row already names as pending:
      ``charged: false`` and ``asked_since: null`` until the peers answer;
    * PR 103 — a reviewer removed and re-added: the charge restarts at the
      re-add (20 h), it is not the first enlistment (50 h);
    * PR 104 — the author owes a fix (needs-work): the phase is ``active`` on
      both the delivery page and the holder point;
    * ``ZzZz`` — a story actor with **zero** debt, the person digest's zero.
    """
    fx = Fixture()
    # PR 100 — the reported bug: 40 h of the reviewer's own time, two handovers.
    fx.pr(100, "AaAa", AS_OF - 60 * HOUR, tickets=("DEMO-100",))
    fx.event(100, "reviewer_changed", "AaAa", 20, people=("ReVw",), change="added")
    fx.event(100, "pr_pushed", "AaAa", 30, push_class="content")
    fx.event(100, "pr_pushed", "AaAa", 40, push_class="content")
    # PR 101 — five pending reviewers, five enlistment instants.
    fx.pr(101, "BbBb", AS_OF - 50 * HOUR, tickets=("DEMO-101",))
    for person, at in (
        ("Fv01", 5), ("Fv02", 10), ("Fv03", 20), ("Fv04", 30), ("Fv05", 40),
    ):
        fx.event(101, "reviewer_changed", "BbBb", at,
                 people=(person,), change="added")
    # PR 102 — RrRr never answered, so the sentinel's gate is still closed; the
    # delivery row names SnTl (pending_all) but nobody has charged them.
    fx.pr(102, "CcCc", AS_OF - 20 * HOUR, tickets=("DEMO-102",))
    fx.event(102, "reviewer_changed", "CcCc", 1, people=("RrRr",), change="added")
    fx.event(102, "reviewer_changed", "CcCc", 1, people=("SnTl",), change="added")
    fx.event(102, "comment_added", "SnTl", 2, people=("SnTl",), sentinel=True)
    # PR 103 — removed and asked again: the clock restarts at the re-add.
    fx.pr(103, "DdDd", AS_OF - 60 * HOUR, tickets=("DEMO-103",))
    fx.event(103, "reviewer_changed", "DdDd", 10, people=("XxXx",), change="added")
    fx.event(103, "reviewer_changed", "DdDd", 30, people=("XxXx",), change="removed")
    fx.event(103, "reviewer_changed", "DdDd", 40, people=("XxXx",), change="added")
    # PR 104 — the reviewer answered with needs-work: the author owes the ball.
    fx.pr(104, "EeEe", AS_OF - 30 * HOUR, tickets=("DEMO-104",))
    fx.event(104, "reviewer_changed", "EeEe", 1, people=("ReVw",), change="added")
    fx.event(104, "pr_needs_work", "ReVw", 2)
    # a human with no debt at all: the person digest's zero (not a 404)
    fx.story("DEMO-110", AS_OF - 30 * HOUR, actor="ZzZz")
    return fx


def charge_of(row: dict, person: str) -> dict:
    found = [
        charge for charge in row.get("charges") or ()
        if charge.get("person") == person
    ]
    assert len(found) == 1, (person, row.get("charges"))
    return found[0]


class AxisCase(ApiCase):
    def build(self) -> dict[str, Fixture]:
        return {"axis": axis_fixture()}

    def delivery(self) -> dict:
        reply = call("/api/delivery", query=urlencode({"tenant": "axis"}))
        assert reply.status == 200, reply.text
        return reply.json()

    def delivery_row(self, number: int) -> dict:
        rows = {row["number"]: row for row in self.delivery()["rows"]}
        return rows[number]

    def point(self, **document) -> dict:
        document.setdefault("shape", "point")
        return self.post(document, tenant="axis").json()


# --------------------------------------------------------------------------- #
# unit 1 — the clock
# --------------------------------------------------------------------------- #
class ClockTests(AxisCase):
    def test_a_reviewer_asked_forty_hours_ago_keeps_the_episode(self):
        """acceptance: 40 h ago, two handovers since — turn_h ≈ 40."""
        row = self.delivery_row(100)
        # the PR's own clock: the last handover was 20 h ago
        self.assertEqual(row["waiting_hours"], 20)
        charge = charge_of(row, "ReVw")
        self.assertEqual(charge["turn_h"], 40)
        self.assertEqual(charge["asked_since"], iso(AS_OF - 40 * HOUR))
        self.assertTrue(charge["charged"])
        self.assertEqual(charge["role"], "reviewer")
        # open_h is since created and phase_h is the current phase's run; the
        # PRD requires them named separately, never age_hours.
        self.assertEqual(row["open_h"], 60)
        self.assertEqual(row["open_h"], row["age_hours"])
        # the phase run is its own clock: the two pushes are `active`, so only
        # the 20 h since the last handover is review time
        self.assertEqual(row["phase_h"], 20)
        self.assertNotEqual(charge["turn_h"], row["waiting_hours"])

    def test_five_pending_reviewers_each_carry_their_own_episode(self):
        """acceptance: five pending reviewers — the PR's clock is not copied."""
        row = self.delivery_row(101)
        self.assertEqual(row["waiting_hours"], 10)
        turns = {
            person: charge_of(row, person)["turn_h"]
            for person in ("Fv01", "Fv02", "Fv03", "Fv04", "Fv05")
        }
        self.assertEqual(
            turns, {"Fv01": 45, "Fv02": 40, "Fv03": 30, "Fv04": 20, "Fv05": 10},
        )
        self.assertEqual(len(set(turns.values())), 5)
        self.assertNotIn(10, [turns["Fv01"], turns["Fv03"]])

    def test_the_charge_restarts_on_a_remove_and_re_add(self):
        charge = charge_of(self.delivery_row(103), "XxXx")
        self.assertEqual(charge["turn_h"], 20)      # re-added 20 h ago
        self.assertEqual(charge["asked_since"], iso(AS_OF - 20 * HOUR))

    def test_a_gated_sentinel_is_named_pending_but_uncharged(self):
        """acceptance: gated sentinel — owes, charged: false, asked_since null."""
        row = self.delivery_row(102)
        self.assertIn("SnTl", row["waiting_on"])
        self.assertIn("RrRr", row["waiting_on"])
        sentinel = charge_of(row, "SnTl")
        self.assertFalse(sentinel["charged"])
        self.assertIsNone(sentinel["asked_since"])
        self.assertIsNone(sentinel["turn_h"])
        self.assertEqual(sentinel["role"], "sentinel")
        peer = charge_of(row, "RrRr")
        self.assertTrue(peer["charged"])
        self.assertEqual(peer["turn_h"], 19)

    def test_people_reads_the_episode_not_waiting_hours(self):
        """`people`'s oldest_h is the person's own charge (the reported bug)."""
        body = call("/api/digest/people", query=urlencode({"tenant": "axis"})).json()
        rows = {row["person"]: row for row in body["rows"]}
        self.assertEqual(rows["ReVw"]["oldest_h"], 40)   # not the 20 h handover
        self.assertEqual(rows["Fv01"]["oldest_h"], 45)
        self.assertEqual(rows["Fv05"]["oldest_h"], 10)
        self.assertEqual(rows["Fv05"]["median_h"], 10)
        self.assertEqual(rows["Fv01"]["reviews"], 1)
        # the now-false caveat is gone and the new one names the episode
        caveats = " ".join(body["caveats"])
        self.assertNotIn("concurrent holders share the same wait", caveats)
        self.assertIn("own open charge", caveats)

    def test_the_holder_point_and_the_delivery_page_agree_on_phase(self):
        """One `phase_of`: the point row and `phase_now` cannot disagree."""
        delivery = {row["number"]: row for row in self.delivery()["rows"]}
        for number in sorted(delivery):
            with self.subTest(pr=number):
                block = self.point(
                    entity="holder",
                    filters={"pr": {"eq": f"DEMO/widget#{number}"}},
                )["blocks"][0]
                self.assertEqual(
                    block["rows"][0]["phase"], delivery[number]["phase"],
                )
        # the author's debt is `active` on both (the interval before the
        # needs-work was a review interval; the ball is with the author now)
        self.assertEqual(delivery[104]["phase"], "active")

    def test_phase_h_walks_the_derived_phase_through_the_unobserved_tail(self):
        """A raw comparison would stop at the tail's literal `unobserved`."""
        # PR 102: two measured review intervals (2 h) and an 18 h tail. The
        # walk continues through the tail because each interval's phase is
        # derived from the ball (review), so the run is the whole 20 h.
        row = self.delivery_row(102)
        self.assertEqual(row["phase"], "review")
        self.assertEqual(row["phase_h"], 20)
        # PR 100 shows the opposite: its phase run is 20 h, not open_h (60) and
        # not the reviewer's 40 h charge — three clocks, three names.
        other = self.delivery_row(100)
        self.assertEqual(other["phase_h"], 20)
