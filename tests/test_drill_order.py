"""prd/73: a drill-down's order is a function of its rows, not of the hash seed.

`_drill_order` sorts by impact, then `affected`, then identity. A row per
(person, PR) ties on the object id with another reviewer of the same PR and the
same hours, so before the person term the order fell through to the dict's
insertion order -- which is hash order, and the same request answered in a
different order under a different `PYTHONHASHSEED`.
"""

import itertools
import unittest

from tests.support.insights_reference import _drill_order


def row(person: str, object_id: str = "PR:demo/widget#1", hours: float = 4.0,
        affected: bool = False) -> dict:
    return {"person": person, "object_id": object_id, "hours": hours,
            "affected": affected}


class DrillOrderTieBreakTests(unittest.TestCase):
    def test_equal_rows_are_ordered_by_person_whatever_the_input_order(self):
        people = ["CcCc", "AaAa", "BbBb"]
        for perm in itertools.permutations(people):
            ordered = _drill_order([row(person) for person in perm])
            self.assertEqual(
                [r["person"] for r in ordered], sorted(people),
                f"input order {perm} produced {[r['person'] for r in ordered]}",
            )

    def test_a_different_object_id_still_leads_the_person(self):
        rows = [row("AaAa", object_id="PR:demo/widget#2"), row("BbBb", object_id="PR:demo/widget#1")]
        self.assertEqual(
            [r["object_id"] for r in _drill_order(rows)],
            ["PR:demo/widget#1", "PR:demo/widget#2"],
        )

    def test_impact_still_leads_and_affected_still_breaks_the_hour_tie(self):
        rows = [row("AaAa", hours=1.0, affected=True), row("BbBb", hours=9.0),
                row("CcCc", hours=1.0)]
        self.assertEqual(
            [r["person"] for r in _drill_order(rows)], ["BbBb", "AaAa", "CcCc"],
        )


if __name__ == "__main__":
    unittest.main()
