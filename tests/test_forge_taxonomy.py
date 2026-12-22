"""prd/104's two vocabulary additions, pinned.

The forge change needs names the DC activity list never had: a reopened PR and a
draft transition. Both are closed-vocabulary additions, so the store's verifier
must accept them and reject anything outside the set.
"""

from __future__ import annotations

import unittest

from ingest import taxonomy


class ForgeActivityTests(unittest.TestCase):
    def test_a_reopened_and_a_draft_transition_are_in_the_vocabulary(self):
        self.assertIn("pr_reopened", taxonomy.ACTIVITIES)
        self.assertIn("pr_draft_changed", taxonomy.ACTIVITIES)

    def test_a_draft_transition_carries_its_state(self):
        self.assertEqual(
            taxonomy.check_attributes({"draft": False}), {"draft": False}
        )
        with self.assertRaises(taxonomy.TaxonomyError):
            taxonomy.check_attributes({"draft": "no"})

    def test_a_push_says_how_it_was_learned(self):
        for value in ("timeline", "snapshot"):
            self.assertEqual(
                taxonomy.check_attributes({"observed": value}), {"observed": value}
            )
        with self.assertRaises(taxonomy.TaxonomyError):
            taxonomy.check_attributes({"observed": "maybe"})

    def test_an_unknown_attribute_is_still_rejected(self):
        with self.assertRaises(taxonomy.TaxonomyError):
            taxonomy.check_attributes({"force_push": True})


if __name__ == "__main__":
    unittest.main()
