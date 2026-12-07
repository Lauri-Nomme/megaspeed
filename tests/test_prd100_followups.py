"""prd/100 follow-ups: the closed sprint's page clock, the cohort catalog, the
sprint portfolio digest.

The three pieces the two implementation units had to leave out by file scope:
the sprint *page* clock (``analysis/tickets.py``), the cohort section the
registry does not own (served from the query layer's single table), and the
``sprints`` digest the plugin needs for its tool.
"""

from __future__ import annotations

from tests.test_digests import get
from tests.test_prd100_sprint_surface import (
    SPRINT_ACTIVE, SPRINT_DONE, SprintSurfaceCase, kpis,
)


class SprintPageClockTests(SprintSurfaceCase):
    """A closed page must not render as a live one either (prd/100 §2)."""

    def test_a_closed_page_has_no_day_counter_and_names_its_close(self):
        page = self.page(SPRINT_DONE)
        clock = page["clock"]
        self.assertIsNone(clock.get("day"), clock)
        self.assertIsNone(clock.get("business_days_left"), clock)
        self.assertEqual(clock.get("closed_on"), page["sprint"].get("end"))

    def test_the_active_page_keeps_its_day_counter(self):
        page = self.page(SPRINT_ACTIVE)
        clock = page["clock"]
        self.assertIsNotNone(clock.get("day"), clock)
        self.assertIsNotNone(clock.get("business_days_left"), clock)
        self.assertNotIn("closed_on", clock)


class CohortCatalogTests(SprintSurfaceCase):
    """The cohort vocabulary is a catalog section, not a footnote in a PRD."""

    def test_the_index_names_the_cohorts(self):
        body = get("/api/query/catalog", tenant="demo").json()
        for expected in ("sprint_member", "sprint_primary", "sprint_current",
                         "epic_member", "epic_primary", "state_now",
                         "state_at_close"):
            self.assertIn(expected, body["dimensions"])
        # names only: the full block is its own section (4 KB describe budget)
        self.assertNotIn("cohorts", body)

    def test_the_cohorts_section_is_its_own_projection(self):
        body = get("/api/query/catalog", section="cohorts", tenant="demo").json()
        self.assertEqual(body["section"], "cohorts")
        self.assertEqual(body["cohort_version"], 1)
        self.assertFalse(body["dimensions"]["state_at_close"]["available"])
        self.assertTrue(body["dimensions"]["sprint_member"]["available"])
        aliases = body["aliases"]
        self.assertEqual(aliases["sprint"]["resolves_to"], "sprint_primary")
        self.assertTrue(aliases["sprint"]["deprecated"])



class SprintPortfolioDigestTests(SprintSurfaceCase):
    """One call for "how did the last N sprints go" (prd/100 §4)."""

    def digest(self) -> dict:
        reply = get("/api/digest/sprints", tenant="demo", days=90)
        self.assertEqual(reply.status, 200, reply.body)
        return reply.json()

    def test_every_sprint_in_the_window_is_one_row(self):
        body = self.digest()
        labels = [row["label"] for row in body["rows"]]
        self.assertIn("S1", labels)
        self.assertIn("S2", labels)
        self.assertIn("S3", labels)
        self.assertEqual(body["rows_total"], len(labels))
        # a placeholder future sprint carries no work: not a row
        self.assertNotIn("S7564", labels)

    def test_a_closed_row_carries_its_outcome_and_an_active_row_does_not(self):
        rows = {row["label"]: row for row in self.digest()["rows"]}
        self.assertEqual(rows["S1"]["state"], "closed")
        self.assertIsNotNone(rows["S1"]["closed_on"])
        self.assertGreaterEqual(rows["S1"]["done"], 1)
        self.assertTrue(rows["S3"]["current"])
        self.assertIsNone(rows["S3"]["carry_out"])

    def test_the_envelope_labels_its_clock_and_cohorts(self):
        body = self.digest()
        self.assertRegex(str(body["clock"]["basis"]), r"close|snapshot")
        self.assertIn("cohorts", body)
        # the cycle population is named, because the sprint digest's p50 is a
        # different cohort (opened vs closed in the sprint)
        self.assertIn("cycle", body["definitions"])
        self.assertEqual(body["rows"][0]["cycle_basis"], "prs opened in the sprint")
        labels = kpis(body)
        self.assertIn("sprints", labels)
        self.assertIn("closed", labels)
