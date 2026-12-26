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

from analysis import ballcourt
from ingest.store import iso
from tests.query_support import AS_OF, REPO, Fixture, temp_store
from tests.support import query_reference
from server import digest as digest_view
from server import what_next as what_next_view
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
    # PR 105 — every reviewer answered: the merge click is a service court.
    fx.pr(105, "GgGg", AS_OF - 10 * HOUR, tickets=("DEMO-105",))
    fx.event(105, "reviewer_changed", "GgGg", 1, people=("HhHh",), change="added")
    fx.event(105, "pr_approved", "HhHh", 2)
    # PR 106 — a build is running and nobody holds a ball: the CI court.
    fx.pr(106, "IiIi", AS_OF - 8 * HOUR, tickets=("DEMO-106",))
    fx.event(106, "build_status", "CiBo", 1, result="running")
    # a human with no debt at all: the person digest's zero (not a 404)
    fx.story("DEMO-110", AS_OF - 30 * HOUR, actor="ZzZz")
    # a declared bot: addressable, kind: bot, never a human debt
    fx.person("BoTt", kind="bot")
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
        # the author's debt is `waiting` on both: the ball is with the author,
        # but no committed work is evidence of it (prd/40), and the last
        # measured interval was a review one — never an invented `active`
        self.assertEqual(delivery[104]["phase"], "waiting")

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


def _interval(phase: str, *, author_open: bool = False, commits: int = 0,
              pending: tuple[str, ...] = (), ci: bool = False,
              ball: str = "author", hours: float = 5.0):
    """One hand-built interval, so a phase test states only what it varies."""
    return ballcourt.Interval(
        object_id="PR:DEMO/widget#1", repo="DEMO/widget", number=1,
        tickets=(), author="AaAa", start=AS_OF - timedelta(hours=hours),
        end=AS_OF, phase=phase, ball=ball, ball_person=None, by="AaAa",
        kind="test", evidence="none", commits=commits, open=True,
        pending_all=pending, author_open=author_open, ci=ci,
    )


class PhaseOfTests(unittest.TestCase):
    """prd/102 P5: the author branch is evidence, never an invented `active`."""

    def test_an_author_held_tail_is_active_only_with_commit_evidence(self):
        tail = _interval("unobserved", author_open=True)
        for phase in ("review", "waiting", "ci"):
            with self.subTest(last=phase):
                self.assertEqual(
                    ballcourt.phase_of(
                        tail, _interval(phase, author_open=True),
                    ),
                    "waiting",
                )
        self.assertEqual(
            ballcourt.phase_of(tail, _interval("active", commits=0)), "waiting",
        )
        self.assertEqual(
            ballcourt.phase_of(tail, _interval("active", commits=2)), "active",
        )
        self.assertEqual(
            ballcourt.phase_of(tail, _interval("rebasing")), "rebasing",
        )
        self.assertEqual(ballcourt.phase_of(tail, None), "waiting")

    def test_the_other_branches_are_unchanged(self):
        tail = _interval("unobserved")
        self.assertEqual(
            ballcourt.phase_of(_interval("unobserved", pending=("RrRr",))),
            "review",
        )
        self.assertEqual(
            ballcourt.phase_of(_interval("unobserved", ci=True)), "ci",
        )
        self.assertEqual(
            ballcourt.phase_of(_interval("unobserved", ball="ready")), "review",
        )
        self.assertEqual(ballcourt.phase_of(_interval("review")), "review")
        self.assertEqual(ballcourt.phase_of(None), "no events")


class EpisodePinningTests(unittest.TestCase):
    """prd/102 P6: the open charge and the open cohort are one walker."""

    def test_the_open_charge_equals_the_open_review_wait_sample(self):
        fx = axis_fixture()
        tmp, path = temp_store(fx)
        self.addCleanup(tmp.cleanup)
        court, data = fx.load(path)
        charges = ballcourt.open_charges(court)
        window = (AS_OF - timedelta(hours=400), AS_OF)
        samples = {
            sample.sample_id: sample
            for sample in query_reference.emit("review_wait", court, data, window).samples
            if sample.cohort == "open"
        }
        object_id = "PR:DEMO/widget#100"
        sample = samples[f"ReVw|{object_id}|open"]
        charge = charges[(object_id, "ReVw")]
        self.assertEqual(charge.hours, sample.value)
        self.assertEqual(charge.asked_since, sample.start)
        self.assertEqual(charge.hours, 40)


# --------------------------------------------------------------------------- #
# unit 2 — direction and scope
# --------------------------------------------------------------------------- #
#: prd/102 §1: the typed row allowlist is exported by the builder (P9).
ROW_FIELDS = digest_view.PERSON_ROW_FIELDS


class PersonDigestTests(AxisCase):
    def reply(self, person: str, **query):
        return call(
            f"/api/digest/person/{person}",
            query=urlencode({"tenant": "axis", **query}),
        )

    def digest(self, person: str, **query) -> dict:
        reply = self.reply(person, **query)
        assert reply.status == 200, reply.text
        return reply.json()

    def test_the_digest_is_one_flat_rows_list_with_typed_rows(self):
        body = self.digest("ReVw", days=28)
        self.assertEqual(body["person"], "ReVw")
        self.assertEqual(body["person_kind"], "human")
        self.assertEqual(
            body["scope"],
            {"kind": "person", "population": "open PRs", "of": 7},
        )
        self.assertIsInstance(body["rows"], list)
        self.assertGreater(len(body["rows"]), 0)
        self.assertTrue(all(row["direction"] in ("owes", "waits")
                            for row in body["rows"]))
        for row in body["rows"]:
            self.assertIn(row["row_type"], ROW_FIELDS)
            self.assertTrue(set(row) <= ROW_FIELDS[row["row_type"]], row)

    def test_a_reviewer_owes_with_their_own_clock(self):
        body = self.digest("ReVw")
        rows = {row["pr"]: row for row in body["rows"]}
        row = rows[f"{REPO}#100"]
        self.assertEqual(row["row_type"], "review_owed")
        self.assertEqual(row["direction"], "owes")
        self.assertEqual(row["role"], "reviewer")
        self.assertEqual(row["turn_h"], 40)
        self.assertEqual(row["asked_since"], iso(AS_OF - 40 * HOUR))
        self.assertTrue(row["charged"])
        self.assertEqual(row["open_h"], 60)
        self.assertEqual(row["phase_h"], 20)
        self.assertFalse(row["author_owed"])
        self.assertEqual(row["reviewers_pending"], 1)
        self.assertEqual(row["reviewers_total"], 1)
        # the kind is the brief's own diagnosis for the PR, never a second
        # opinion re-derived here (prd/102 P1)
        self.assertIn(row["kind"], {"oldest_open", "blocked_review", "review"})

    def test_an_author_waiting_carries_blocked_by_h_and_never_turn_h(self):
        """acceptance: author waiting — blocked_by_h set, no turn_h field."""
        body = self.digest("AaAa")
        rows = {row["pr"]: row for row in body["rows"]}
        first = rows[f"{REPO}#100"]
        self.assertEqual(first["row_type"], "author_waiting")
        self.assertEqual(first["direction"], "waits")
        self.assertEqual(first["blocked_by_h"], 40)      # ReVw's own charge
        self.assertEqual(first["blocked_on"], ["ReVw"])
        self.assertNotIn("turn_h", first)
        self.assertNotIn("asked_since", first)
        # five pending reviewers on someone else's PR: the longest pending
        # charge, not a sum, and still no turn_h
        five = {
            row["pr"]: row for row in self.digest("BbBb")["rows"]
        }[f"{REPO}#101"]
        self.assertEqual(five["blocked_by_h"], 45)
        self.assertEqual(
            five["blocked_on"], ["Fv01", "Fv02", "Fv03", "Fv04", "Fv05"],
        )
        self.assertNotIn("turn_h", five)

    def test_the_authors_own_debt_is_their_own_charge(self):
        """the author_open run: 28 h since the reviewer's needs-work."""
        body = self.digest("EeEe")
        rows = {row["pr"]: row for row in body["rows"]}
        row = rows[f"{REPO}#104"]
        self.assertEqual(row["row_type"], "review_owed")
        self.assertEqual(row["direction"], "owes")
        self.assertTrue(row["author_owed"])
        self.assertEqual(row["role"], "author")
        self.assertEqual(row["turn_h"], 28)      # needs-work at +2 h of a 30 h PR
        self.assertEqual(row["asked_since"], iso(AS_OF - 28 * HOUR))
        self.assertTrue(row["charged"])
        # the brief's own diagnosis, not a re-derived one (P1)
        self.assertEqual(row["kind"], "no_reviewer")
        self.assertEqual(row["action"], "assign a reviewer")

    def test_a_ready_or_ci_item_is_a_service_wait_with_a_court(self):
        ready = self.digest("GgGg")["rows"]
        self.assertEqual(len(ready), 1)
        self.assertEqual(ready[0]["row_type"], "service_wait")
        self.assertEqual(ready[0]["court"], "ready")
        self.assertIsNone(ready[0]["kind"])
        self.assertNotIn("turn_h", ready[0])
        ci = self.digest("IiIi")["rows"]
        self.assertEqual(ci[0]["row_type"], "service_wait")
        self.assertEqual(ci[0]["court"], "ci")
        self.assertNotIn("turn_h", ci[0])

    def test_a_gated_sentinel_owes_with_no_clock_and_says_why(self):
        body = self.digest("SnTl")
        rows = {row["pr"]: row for row in body["rows"]}
        row = rows[f"{REPO}#102"]
        self.assertEqual(row["row_type"], "review_owed")
        self.assertEqual(row["direction"], "owes")
        self.assertFalse(row["charged"])
        self.assertIsNone(row["asked_since"])
        self.assertIsNone(row["turn_h"])
        self.assertEqual(row["role"], "sentinel")
        self.assertTrue(any("gate" in caveat for caveat in body["caveats"]))

    def test_a_person_with_no_debt_is_a_zero_over_a_stated_population(self):
        """acceptance: person with no debt — owes 0 over a stated population."""
        body = self.digest("ZzZz")
        kpis = {kpi["label"]: kpi for kpi in body["kpis"]}
        self.assertEqual(kpis["owes"]["value"], 0)
        self.assertEqual(kpis["owes"]["of"], 7)
        self.assertEqual(kpis["waits"]["value"], 0)
        self.assertEqual(kpis["waits"]["of"], 0)
        self.assertEqual(body["rows"], [])
        self.assertEqual(body["rows_total"], 0)
        self.assertIn("nothing is blocked on them", body["answer"])

    def test_an_unknown_person_is_a_404_with_the_address_forms(self):
        """acceptance: person('Nobody') — 404 with prd/99's forms in the hint."""
        reply = self.reply("Nobody")
        self.assertEqual(reply.status, 404)
        body = reply.json()
        self.assertEqual(body["code"], "unaddressable")
        self.assertEqual(body["path"], "person")
        self.assertEqual(body["valid"], ["pseudonym"])
        # the forms are named, never a pasted value set
        self.assertIn("pseudonym", body["hint"])
        self.assertIn("values", body["hint"])
        self.assertIn("/api/delivery", body["hint"])
        # nothing uppercases a pseudonym: case is data both ways
        self.assertEqual(self.reply("aAaA").status, 404)
        self.assertEqual(self.reply("AaAa").status, 200)

    def test_a_bot_is_addressable_but_holds_no_human_debt(self):
        body = self.digest("BoTt")
        self.assertEqual(body["person_kind"], "bot")
        self.assertEqual(body["rows"], [])
        self.assertTrue(any("bot" in caveat for caveat in body["caveats"]))

    def test_the_digest_fits_the_digest_envelope_and_the_4_kb_line(self):
        reply = self.reply("AaAa", days=28)
        self.assertEqual(reply.status, 200)
        self.assertLessEqual(len(reply.body), 4096)
        body = reply.json()
        for key in (
            "ok", "as_of", "tenant", "window", "hours_mode", "answer", "kpis",
            "rows", "rows_total", "caveats", "gaps",
        ):
            self.assertIn(key, body)
        self.assertEqual(body["tenant"], "axis")

    def test_owes_never_carries_a_zero_clock_without_an_explanation(self):
        for person in ("ReVw", "SnTl", "Fv01"):
            reply = self.reply(person)
            # outside the subTest: a 404 must fail the test, not just a subtest
            self.assertEqual(reply.status, 200, reply.text)
            body = reply.json()
            self.assertIsInstance(body.get("rows"), list)
            with self.subTest(person=person):
                for row in body["rows"]:
                    if row["row_type"] != "review_owed":
                        continue
                    if row["turn_h"] == 0:
                        self.assertIsNotNone(row["asked_since"])
                    if row["turn_h"] is None:
                        self.assertFalse(row["charged"])


def brief_fixture() -> Fixture:
    """prd/102 §2: a duplicate group and two blocked reviews ReVw is named in.

    * DEMO-1 — two open PRs (#300, #301) with ReVw/ErRr pending: the team's
      ``duplicate_ticket``, and its reviewers are ``waiting`` (they cannot
      decide the canonical PR);
    * DEMO-2 — #302, 96 h, ReVw + DdDd pending, no approval: the *best*
      ``blocked_review`` instance;
    * DEMO-3 — #303, 80 h, ReVw + FfFf pending: a blocked-review **instance**
      that is not the kind's best (the person brief must still see it);
    * DEMO-4 — #304, 60 h, no reviewer, authored by ReVw: ``no_reviewer``.
    """
    fx = Fixture()
    fx.epic("DEMO-100")
    for key in ("DEMO-1", "DEMO-2", "DEMO-3", "DEMO-4"):
        fx.story(key, AS_OF - 500 * HOUR, epic="DEMO-100")

    def pr(number: int, author: str, age_h: float, ticket: str,
           reviewers: tuple[str, ...] = ()) -> None:
        fx.pr(number, author, AS_OF - age_h * HOUR, tickets=(ticket,))
        for person in reviewers:
            fx.event(number, "reviewer_changed", author, 0.5,
                     people=(person,), change="added")

    pr(300, "AaAa", 30, "DEMO-1", ("ReVw",))
    pr(301, "BbBb", 20, "DEMO-1", ("ErRr",))
    pr(302, "CcCc", 96, "DEMO-2", ("ReVw", "DdDd"))
    pr(303, "EeEe", 80, "DEMO-3", ("ReVw", "FfFf"))
    pr(304, "ReVw", 60, "DEMO-4")
    # an idle human: an actor the team brief never names
    fx.story("DEMO-5", AS_OF - 400 * HOUR, epic="DEMO-100", actor="ZzZz")
    return fx


def many_debtors_fixture() -> Fixture:
    """Eleven authors and eleven reviewers: more people than the top-10 cap."""
    fx = Fixture()
    for index in range(11):
        number = 500 + index
        author = f"Aa{index:02d}"
        fx.pr(number, author, AS_OF - (20 + index) * HOUR,
              tickets=(f"DEMO-{number}",))
        fx.event(number, "reviewer_changed", author, 0.5,
                 people=(f"Rv{index:02d}",), change="added")
    return fx


def stalled_fixture() -> Fixture:
    """prd/102 §5: ten merged PRs give the `review` phase a 22 h median.

    * the cohort: ten merged PRs whose review phase is 22 h (the 1 h before
      enlistment and the 20 h until the reviewer answered are both review
      intervals), so the threshold is ``3 × 22 = 66 h`` — above the 40 h floor;
    * PR 600, 90 h old with one pending reviewer: 89 h stopped, ``stalled``;
    * PR 601, 20 h old with one pending reviewer: 19 h stopped, not stalled;
    * PR 602, 100 h old with no events at all: no phase median to quote, so the
      floor applies and the item is stalled.
    """
    fx = Fixture()
    for index in range(10):
        number = 550 + index
        opened = AS_OF - 400 * HOUR + index * HOUR
        fx.pr(number, "AaAa", opened, state="merged",
              closed=opened + 23 * HOUR, tickets=(f"DEMO-{number}",))
        fx.event(number, "reviewer_changed", "AaAa", 1,
                 people=("ReVw",), change="added")
        fx.review_comment(number, "ReVw", 21)
        fx.event(number, "pr_pushed", "AaAa", 22, push_class="content")
        fx.event(number, "pr_merged", "ReVw", 23)
    fx.pr(600, "BbBb", AS_OF - 90 * HOUR, tickets=("DEMO-600",))
    fx.event(600, "reviewer_changed", "BbBb", 1, people=("ReVw",), change="added")
    fx.pr(601, "CcCc", AS_OF - 20 * HOUR, tickets=("DEMO-601",))
    fx.event(601, "reviewer_changed", "CcCc", 1, people=("ReVw",), change="added")
    fx.pr(602, "DdDd", AS_OF - 100 * HOUR, tickets=("DEMO-602",))
    # PR 603 is old (stale) but never stops: last push 1 h before the snapshot
    fx.pr(603, "EeEe", AS_OF - 90 * HOUR, tickets=("DEMO-603",))
    for index in range(1, 10):
        fx.event(603, "pr_pushed", "EeEe", index * 10 - 1,
                 push_class="content")
    return fx


def unfocused_fixture() -> Fixture:
    """prd/102 §5: three reviewers, no approval — a structural cause."""
    fx = Fixture()
    fx.story("DEMO-7", AS_OF - 500 * HOUR)
    fx.pr(700, "AaAa", AS_OF - 50 * HOUR, tickets=("DEMO-7",))
    for person in ("Rr01", "Rr02", "Rr03"):
        fx.event(700, "reviewer_changed", "AaAa", 0.5,
                 people=(person,), change="added")
    return fx


class BriefCase(ApiCase):
    def build(self) -> dict[str, Fixture]:
        return {"axis": axis_fixture(), "brief": brief_fixture(),
                "many": many_debtors_fixture(),
                "stalled": stalled_fixture(),
                "unfocused": unfocused_fixture()}

    def brief(self, **params) -> dict:
        if isinstance(params.get("people"), (list, tuple)):
            params["people"] = ",".join(params["people"])
        reply = call(
            "/api/digest/what-next", query=urlencode({"tenant": "brief", **params}),
        )
        assert reply.status == 200, reply.text
        return reply.json()


class WhatNextSelectionTests(BriefCase):
    def test_the_team_brief_names_its_scope_and_reconciles_its_counts(self):
        """acceptance: team what_next() — rows, meaning and roster untouched."""
        team = self.brief()
        self.assertEqual(
            team["scope"],
            {"kind": "team", "people": [], "population": "open PRs", "of": 5},
        )
        self.assertEqual(team["instances_matched"], len(team["blockers"]))
        self.assertEqual(team["kinds_matched"], 3)
        self.assertEqual(
            team["blocker_total"], 4,  # duplicate, blocked, no_reviewer, oldest
        )
        self.assertEqual(team["blocker_instances_total"], 5)
        self.assertEqual(
            [row["kind"] for row in team["blockers"]],
            ["duplicate_ticket", "blocked_review", "no_reviewer"],
        )

    def test_a_person_scope_counts_only_the_named_people(self):
        """`per_person` must not name the other reviewers a structural row names."""
        team = self.brief(blockers=10)
        structural = next(
            row for row in team["blockers"] if row["kind"] == "blocked_review"
        )
        self.assertGreater(len(structural["people"]), 1)
        named = structural["people"][0]
        person = self.brief(people=[named], blockers=10)
        self.assertEqual(person["scope"]["people"], [named])
        self.assertEqual([row["person"] for row in person["per_person"]], [named])
        self.assertTrue(
            any("ranked blockers only" in caveat for caveat in person["caveats"]),
            person["caveats"],
        )

    def test_a_person_brief_keeps_the_team_kind_on_a_duplicated_pr(self):
        """acceptance: duplicated PR — same kind as the team, never contradicting."""
        team = self.brief(blockers=10)
        team_row = next(
            row for row in team["blockers"] if row["kind"] == "duplicate_ticket"
        )
        person = self.brief(people=["ErRr"], blockers=1)
        self.assertEqual(person["scope"]["kind"], "person")
        self.assertEqual(person["scope"]["people"], ["ErRr"])
        rows = [row for row in person["blockers"] if "DEMO/widget#301" in row["prs"]]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["kind"], team_row["kind"])
        # the reviewer is `waiting` — the team's own action — not told to review
        self.assertIn(
            {"person": "ErRr", "action": what_next_view.WAITING_ACTION},
            rows[0]["waiting"],
        )
        self.assertNotEqual(rows[0]["kind"], "blocked_review")
        self.assertNotIn("review this PR", [a["action"] for a in rows[0]["actions"]])

    def test_instances_matched_is_exactly_the_rows_and_kinds_is_their_span(self):
        """acceptance: instances_matched == len(rows), kinds_matched ≤ that."""
        person = self.brief(people=["ReVw"], blockers=1)
        self.assertEqual(person["instances_matched"], len(person["blockers"]))
        self.assertEqual(person["instances_matched"], 4)
        self.assertEqual(person["kinds_matched"], 3)
        self.assertLessEqual(person["kinds_matched"], person["instances_matched"])
        self.assertEqual(
            {row["kind"] for row in person["blockers"]},
            {"duplicate_ticket", "blocked_review", "no_reviewer"},
        )
        # the non-best blocked-review instance is still visible
        self.assertEqual(
            [row["rank"] for row in person["blockers"]], [1, 2, 3, 4],
        )
        self.assertEqual(
            person["per_person"][0], {"person": "ReVw", "blockers": 4},
        )

    def test_the_roster_and_the_roster_counts_are_not_filtered(self):
        team = self.brief()
        person = self.brief(people=["ReVw"])
        self.assertEqual(person["people"], team["people"])
        self.assertEqual(person["idle"], team["idle"])
        self.assertEqual(person["blockers_requested"], 3)

    def test_a_person_the_team_list_does_not_name_is_stated_not_silent(self):
        person = self.brief(people=["AaAa"])
        # AaAa decides the duplicate, so this one is named; GgGg is a story
        # actor with no blocker at all.
        self.assertGreaterEqual(person["instances_matched"], 1)
        empty = self.brief(people=["ZzZz"])
        self.assertEqual(empty["instances_matched"], 0)
        self.assertEqual(empty["blockers"], [])
        self.assertTrue(any("team blocker names" in c for c in empty["caveats"]))
        self.assertEqual(empty["people"], self.brief()["people"])

    def test_an_unknown_person_is_a_404_not_an_empty_brief(self):
        reply = call(
            "/api/digest/what-next",
            query=urlencode({"tenant": "brief", "people": "Nobody"}),
        )
        self.assertEqual(reply.status, 404)
        self.assertEqual(reply.json()["code"], "unaddressable")
        self.assertIn("pseudonym", reply.json()["hint"])


class PersonBriefAgreementTests(BriefCase):
    """prd/102 P1: the person answer carries the brief's diagnosis, never its own."""

    def _check(self, tenant: str, persons: list[str]) -> int:
        brief = call(
            "/api/digest/what-next",
            query=urlencode({"tenant": tenant, "blockers": 10}),
        )
        self.assertEqual(brief.status, 200, brief.text)
        by_pr: dict[str, dict] = {}
        for item in brief.json()["blockers"]:
            for pr in item["prs"]:
                by_pr[pr] = item
        checked = 0
        for person in persons:
            reply = call(
                f"/api/digest/person/{person}",
                query=urlencode({"tenant": tenant}),
            )
            self.assertEqual(reply.status, 200, reply.text)
            for row in reply.json()["rows"]:
                if row["row_type"] == "service_wait":
                    # the service court is the person answer's own family
                    continue
                item = by_pr.get(row["pr"])
                if item is None:
                    continue
                self.assertEqual(
                    row["kind"], item["kind"], (person, row["pr"]),
                )
                self.assertEqual(
                    row["action"], what_next_view.action_for(item, person),
                    (person, row["pr"]),
                )
                checked += 1
        return checked

    def test_the_axis_fixture_agrees_with_the_brief(self):
        checked = self._check(
            "axis", ["AaAa", "BbBb", "ReVw", "EeEe", "IiIi", "SnTl"],
        )
        self.assertGreaterEqual(checked, 3)

    def test_the_brief_fixture_agrees_with_the_brief(self):
        checked = self._check("brief", ["AaAa", "ErRr", "ReVw"])
        self.assertGreaterEqual(checked, 5)


class VocabularyTests(BriefCase):
    def test_stalled_is_no_movement_past_the_phases_own_median(self):
        """acceptance: `stalled` beside `stale`; unobserved consumers unchanged."""
        body = call(
            "/api/delivery", query=urlencode({"tenant": "stalled", "days": 28}),
        ).json()
        rows = {row["number"]: row for row in body["rows"]}
        # the cohort's review phase is 22 h, so 3×22 = 66 h beats the 40 h floor
        self.assertEqual(rows[600]["stalled_threshold_h"], 66.0)
        self.assertEqual(rows[600]["stalled_h"], 89.0)
        self.assertTrue(rows[600]["stalled"])
        # old but stopped only 19 h: unobserved is true, stalled is not
        self.assertTrue(rows[601]["unobserved"])
        self.assertEqual(rows[601]["stalled_h"], 19.0)
        self.assertFalse(rows[601]["stalled"])
        # no phase cohort at all: the absolute floor is the threshold
        self.assertEqual(rows[602]["stalled_threshold_h"], 40.0)
        self.assertTrue(rows[602]["stalled"])
        # the shipped fields are unchanged for existing consumers
        for number in (600, 601, 602):
            self.assertIn("unobserved_since", rows[number])
            self.assertTrue(rows[number]["unobserved_since"])
            self.assertTrue(rows[number]["unobserved"])
        self.assertEqual(body["counts"]["stalled"], 2)
        self.assertEqual(body["counts"]["unobserved"], 4)
        self.assertIn("stalled = no event since unobserved_since",
                      body["stalled_note"])

    def test_stalled_never_equals_stale(self):
        body = call(
            "/api/delivery", query=urlencode({"tenant": "stalled", "days": 28}),
        ).json()
        rows = {row["number"]: row for row in body["rows"]}
        # the flags discriminate: `stale` is age, `stalled` is movement
        self.assertTrue(rows[603]["stale"])
        self.assertFalse(rows[603]["stalled"])
        self.assertTrue(rows[600]["stalled"])
        self.assertTrue(all(
            row["unobserved"] for row in body["rows"] if row["stalled"]
        ))

    def test_a_spread_review_is_a_structural_cause_and_keeps_the_personal_next(self):
        """acceptance: ≥3 reviewers, 0 approvals — structural action + personal next."""
        brief = call(
            "/api/digest/what-next",
            query=urlencode({"tenant": "unfocused"}),
        ).json()
        blocker = brief["blockers"][0]
        self.assertEqual(blocker["kind"], "blocked_review")
        self.assertEqual(blocker["cause"], "reviewer_set_unfocused")
        self.assertEqual(blocker["action_kind"], "structural")
        # prd/102 P8: `actions` stays per-person (prd/98's shape); the
        # structural fix rides beside it
        self.assertEqual(
            blocker["actions"],
            [
                {"person": "Rr01", "action": "review this PR"},
                {"person": "Rr02", "action": "review this PR"},
                {"person": "Rr03", "action": "review this PR"},
            ],
        )
        self.assertEqual(
            blocker["structural_action"],
            {"action": "narrow the reviewer set"},
        )
        self.assertEqual(blocker["pending"], 3)
        # the personal next the brief guarantees is still there for each reviewer
        reviewers = {row["person"]: row for row in brief["people"]}
        self.assertTrue({"Rr01", "Rr02", "Rr03"} <= set(reviewers))
        for person in ("Rr01", "Rr02", "Rr03"):
            # a personal next, not "none": the stale PR routes it through the
            # author first, but the reviewer is still told what to do
            self.assertNotEqual(reviewers[person]["next"]["kind"], "none")
            self.assertEqual(reviewers[person]["next"]["pr"], "DEMO/widget#700")

    def test_cause_refines_kind_and_action_kind_says_whose_move(self):
        team = call(
            "/api/digest/what-next",
            query=urlencode({"tenant": "brief", "blockers": 10}),
        ).json()
        self.assertEqual(
            {row["kind"]: row["cause"] for row in team["blockers"]},
            {
                "duplicate_ticket": "duplicate_ticket",
                "blocked_review": "blocked_review",
                "no_reviewer": "no_reviewer",
                "oldest_open": "oldest_open",
            },
        )
        kinds = {row["kind"]: row["action_kind"] for row in team["blockers"]}
        self.assertEqual(kinds["duplicate_ticket"], "structural")
        self.assertEqual(kinds["blocked_review"], "personal")
        self.assertEqual(kinds["no_reviewer"], "personal")
        self.assertEqual(kinds["oldest_open"], "personal")

    def test_blocking_states_its_direction_window_and_tense(self):
        """acceptance: direction + window + current:false in the payload."""
        body = call(
            "/api/blocking", query=urlencode({"tenant": "axis", "level": "person"}),
        ).json()
        self.assertEqual(body["direction"], "waits_on")
        self.assertFalse(body["current"])
        self.assertIn("start", body["window"])
        self.assertIn("end", body["window"])
        self.assertIn("days", body["window"])
        self.assertIn("from -> to", body["direction_note"])

    def test_stalled_is_published_on_the_pr_row_entity_too(self):
        reply = self.post({
            "shape": "rows", "entity": "pr",
            "fields": ["pr", "stale", "stalled", "unobserved"],
        }, tenant="stalled")
        self.assertEqual(reply.status, 200, reply.body)
        rows = {row["pr"]: row for row in reply.json()["blocks"][0]["rows"]}
        stalled = {pr for pr, row in rows.items() if row["stalled"]}
        self.assertEqual(len(stalled), 2)
        self.assertTrue(rows["DEMO/widget#603"]["stale"])
        self.assertFalse(rows["DEMO/widget#603"]["stalled"])

    def test_assignee_owned_work_with_no_pr_is_a_named_gap(self):
        body = call(
            "/api/digest/person/ZzZz", query=urlencode({"tenant": "axis"}),
        ).json()
        fields = {gap["field"]: gap["why"] for gap in body["gaps"]}
        self.assertIn("assignee_work", fields)
        self.assertIn("no open PR", fields["assignee_work"])
        # a person with no such story does not carry the gap
        other = call(
            "/api/digest/person/GgGg", query=urlencode({"tenant": "axis"}),
        ).json()
        self.assertNotIn(
            "assignee_work", {gap["field"] for gap in other["gaps"]},
        )


class PeopleCapTests(BriefCase):
    def test_the_top_ten_cap_is_stated_with_the_population(self):
        body = call(
            "/api/digest/people", query=urlencode({"tenant": "many", "days": 28}),
        ).json()
        self.assertEqual(len(body["rows"]), 10)
        # eleven reviewers owe; the tenth row is the cap, and the population
        # is stated instead of silently short
        self.assertEqual(body["rows_total"], 11)
        self.assertTrue(body["capped"])


class DeliveryFilterTests(AxisCase):
    def query(self, **params) -> dict:
        reply = call("/api/delivery", query=urlencode({"tenant": "axis", **params}))
        return reply.json(), reply.status

    def test_no_filter_keeps_the_whole_list(self):
        body, status = self.query(days=28)
        self.assertEqual(status, 200)
        self.assertEqual(body["person_filter"], None)
        self.assertEqual(len(body["rows"]), 7)

    def test_person_and_direction_filter_the_rows_and_state_the_population(self):
        owes, status = self.query(person="ReVw")
        self.assertEqual(status, 200)
        self.assertEqual(
            body_scope := owes["person_filter"],
            {"person": "ReVw", "direction": "owes", "population": "open PRs",
             "rows": 1, "of": 7},
        )
        self.assertEqual({row["number"] for row in owes["rows"]}, {100})
        self.assertEqual(owes["counts"]["open"], 1)
        waits, _ = self.query(person="AaAa", direction="waits")
        self.assertEqual({row["number"] for row in waits["rows"]}, {100})
        for row in waits["rows"]:
            self.assertEqual(row["author"], "AaAa")
            self.assertNotIn("AaAa", row["waiting_on"])
        other, _ = self.query(person="BbBb", direction="waits")
        self.assertEqual({row["number"] for row in other["rows"]}, {101})

    def test_direction_needs_a_person_and_only_two_values(self):
        body, status = self.query(direction="waits")
        self.assertEqual(status, 400)
        body, status = self.query(person="AaAa", direction="sideways")
        self.assertEqual(status, 400)
        self.assertIn("owes", body["error"])
        self.assertIn("waits", body["error"])

    def test_an_unknown_person_is_a_404_not_an_empty_list(self):
        body, status = self.query(person="Nobody")
        self.assertEqual(status, 404)
        self.assertEqual(body["code"], "unaddressable")
        self.assertIn("pseudonym", body["hint"])


#: The holder-point fields that shipped before prd/102 (the additive claim).
HOLDER_BASE_FIELDS = {
    "pr", "tickets", "author", "holders", "pending", "approved", "phase",
    "ball", "waiting_since", "age_hours", "stale_interval", "ticket_states",
    "ticket_states_more", "primary_ticket_state", "stale_reasons",
    "has_reviewer", "reviewers_total", "reviewers_pending",
    "reviewers_approved",
    # present only when the instant falls in a gap (shipped by prd/96)
    "gap_since",
}
HOLDER_ADDED_FIELDS = {
    "direction", "turn_h", "asked_since", "charged", "phase_h", "open_h",
}


class HolderDirectionTests(AxisCase):
    def holder(self, **document) -> dict:
        document.setdefault("shape", "point")
        document.setdefault("entity", "holder")
        return self.post(document, tenant="axis").json()

    def test_no_direction_is_owes_and_returns_todays_rows(self):
        plain = self.holder(filters={"person": {"eq": "ReVw"}})
        explicit = self.holder(filters={"person": {"eq": "ReVw"},
                                        "direction": {"eq": "owes"}})
        self.assertEqual(plain["blocks"][0]["rows"], explicit["blocks"][0]["rows"])
        row = plain["blocks"][0]["rows"][0]
        self.assertEqual(row["direction"], "owes")

    def test_owes_carries_the_named_persons_own_clock(self):
        block = self.holder(filters={"pr": {"eq": f"{REPO}#100"},
                                     "person": {"eq": "ReVw"}})["blocks"][0]
        row = block["rows"][0]
        self.assertEqual(row["turn_h"], 40)
        self.assertEqual(row["asked_since"], iso(AS_OF - 40 * HOUR))
        self.assertTrue(row["charged"])
        self.assertEqual(row["phase_h"], 20)
        self.assertEqual(row["open_h"], 60)
        # no person named: there is no one clock to quote
        unnamed = self.holder(
            filters={"pr": {"eq": f"{REPO}#100"}},
        )["blocks"][0]["rows"][0]
        self.assertIsNone(unnamed["turn_h"])
        self.assertIsNone(unnamed["asked_since"])
        self.assertIsNone(unnamed["charged"])

    def test_waits_finds_the_author_awaiting_reviewers(self):
        block = self.holder(filters={"person": {"eq": "AaAa"},
                                     "direction": {"eq": "waits"}})["blocks"][0]
        rows = {row["pr"]: row for row in block["rows"]}
        self.assertEqual(set(rows), {f"{REPO}#100"})
        for row in rows.values():
            self.assertEqual(row["direction"], "waits")
            self.assertEqual(row["author"], "AaAa")
            self.assertNotIn("AaAa", row["holders"])
            self.assertIsNone(row["turn_h"])

    def test_direction_waits_without_a_person_is_still_a_direction(self):
        block = self.holder(
            filters={"direction": {"eq": "waits"}},
            fields=["pr", "author", "holders", "direction"],
        )["blocks"][0]
        rows = {row["pr"]: row for row in block["rows"]}
        # PR 104's author holds the ball (needs-work), so it is not a wait
        self.assertNotIn(f"{REPO}#104", rows)
        self.assertIn(f"{REPO}#100", rows)
        self.assertIn(f"{REPO}#105", rows)          # the merge-click court
        for row in rows.values():
            self.assertNotIn(row["author"], row["holders"])
            self.assertEqual(row["direction"], "waits")

    def test_direction_is_validated_by_name(self):
        reply = self.post({
            "shape": "point", "entity": "holder",
            "filters": {"direction": {"eq": "sideways"}},
        }, tenant="axis")
        self.assertEqual(reply.status, 400)
        self.assertEqual(reply.json()["code"], "bad_filter")

    def test_a_holder_row_adds_exactly_the_documented_fields(self):
        """acceptance: a holder row without `direction` is today's row + 6."""
        row = self.holder(filters={"pr": {"eq": f"{REPO}#100"}})["blocks"][0]["rows"][0]
        self.assertEqual(set(row) - HOLDER_ADDED_FIELDS, HOLDER_BASE_FIELDS)
        self.assertEqual(HOLDER_ADDED_FIELDS - set(row), set())

    def test_the_catalog_publishes_the_new_field_and_dimension(self):
        catalog = self.get("entity", "holder", tenant="axis").json()
        names = {field["name"] for field in catalog["fields"]}
        self.assertIn("direction", names)
        self.assertIn("turn_h", names)
        self.assertIn("open_h", names)
        self.assertIn("direction", catalog["filter_dims"])
