"""prd/96 phase 0 — the unified registry and its catalog projection.

Pinned here: the ten v1 metric records exist and carry every field the server
validates against; every record has an emitter and every emitter has a record;
the dimension catalogue declares joins, multiplicity and pending facts; and the
catalog projections fit the 4 KB ``describe`` budget.
"""

from __future__ import annotations

import json
import unittest

from analysis import query_facts, query_registry


class RegistryTests(unittest.TestCase):
    def test_the_ten_v1_metrics_are_declared(self):
        self.assertEqual(
            set(query_registry.METRICS),
            {
                "review_wait", "author_wait", "wip", "in_flight_age", "cycle",
                "segment_hours", "throughput", "first_review", "rounds",
                "story_count",
            },
        )
        query_registry.validate_registry()

    def test_every_record_carries_the_contract_fields(self):
        required = {
            "name", "label", "description", "unit", "basis", "sample",
            "sample_id", "window_kinds", "cohorts", "censored_cohorts",
            "default_cohort", "default_window_kind", "default_filters",
            "min_n", "dims", "aggs", "default_aggs", "n_basis", "computes",
        }
        for name, record in query_registry.METRICS.items():
            self.assertTrue(required <= set(record), name)
            self.assertEqual(record["name"], name)
            self.assertIn(record["sample"], query_registry.SAMPLE_KINDS)
            self.assertTrue(record["window_kinds"], name)
            self.assertTrue(record["dims"], name)
            self.assertTrue(record["default_aggs"], name)
            self.assertLessEqual(set(record["default_aggs"]), set(record["aggs"]))
            self.assertIn(record["default_cohort"], record["cohorts"])
            self.assertTrue(set(record["censored_cohorts"]) <= set(record["cohorts"]))
            self.assertTrue(record["sample_id"], name)
            for dim in record["dims"]:
                self.assertIn(dim, query_registry.DIMENSIONS, f"{name}.{dim}")

    def test_counts_are_exact_and_durations_have_a_floor(self):
        self.assertEqual(query_registry.METRICS["throughput"]["min_n"], 0)
        self.assertEqual(query_registry.METRICS["story_count"]["min_n"], 0)
        self.assertEqual(query_registry.METRICS["review_wait"]["min_n"], 5)
        self.assertEqual(query_registry.METRICS["wip"]["min_n"], 5)
        self.assertEqual(
            set(query_registry.METRICS["wip"]["cohorts"]),
            {"gauge_day", "snapshot"},
        )

    def test_every_metric_has_an_emitter_and_vice_versa(self):
        self.assertEqual(set(query_registry.EMITTERS), set(query_registry.METRICS))
        self.assertEqual(set(query_facts.EMITTERS), set(query_registry.METRICS))
        for name, function_name in query_registry.EMITTERS.items():
            self.assertEqual(query_facts.EMITTERS[name].__name__, function_name)

    def test_dimension_catalogue_declares_join_and_multiplicity(self):
        epic = query_registry.DIMENSIONS["epic"]
        self.assertEqual(epic["multiplicity"], {"pr": "many", "story": "one"})
        self.assertTrue(epic["title_bearing"])
        self.assertEqual(epic["join"]["via"], "ticket_keys")
        self.assertEqual(epic["join"]["to"], "story.epic_key")
        self.assertEqual(epic["join"]["fanout"], "primary")
        self.assertFalse(epic["available"], "joined epic arrives in phase 3")
        sprint = query_registry.DIMENSIONS["sprint"]
        self.assertEqual(sprint["multiplicity"], {"story": "many", "pr": "one"})
        self.assertTrue(query_registry.DIMENSIONS["has_target"]["field_pending"])
        self.assertTrue(query_registry.DIMENSIONS["has_links"]["field_pending"])
        for absent in query_registry.ABSENCE_DIMENSIONS:
            self.assertFalse(query_registry.DIMENSIONS[absent]["available"])

    def test_catalog_sections_fit_and_are_closed(self):
        index = query_registry.catalog("index")
        self.assertEqual(index["section"], "index")
        self.assertEqual(len(index["metrics"]), 10)
        self.assertLessEqual(len(json.dumps(index).encode()), 4096)

        metric = query_registry.catalog("metric", "review_wait")["metric"]
        self.assertEqual(metric["name"], "review_wait")
        self.assertEqual(metric["computes"], "rules.reviewer_responsiveness")
        self.assertLessEqual(len(json.dumps(metric).encode()), 4096)

        dims = query_registry.catalog("dimensions")["dimensions"]
        self.assertEqual(len(dims), len(query_registry.DIMENSIONS))
        self.assertLessEqual(len(json.dumps({"dimensions": dims}).encode()), 4096)

        shapes = query_registry.catalog("shapes")
        self.assertEqual(
            [shape["name"] for shape in shapes["shapes"]],
            ["aggregate", "series", "rows", "point", "compare"],
        )
        self.assertEqual(len(shapes["capabilities"]), 4)

    def test_unimplemented_catalog_sections_say_so(self):
        for section in ("entity", "values", "annotations"):
            projection = query_registry.catalog(section)
            self.assertFalse(projection["implemented"])
            self.assertEqual(projection["code"], "not_implemented")

    def test_unknown_metric_and_section_are_rejected(self):
        with self.assertRaises(KeyError):
            query_registry.catalog("metric", "not_a_metric")
        with self.assertRaises(KeyError):
            query_registry.catalog("nonsense")
        with self.assertRaises(ValueError):
            query_registry.catalog("metric")


if __name__ == "__main__":
    unittest.main()
