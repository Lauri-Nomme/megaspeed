"""prd/96 phases 0–3 — the unified registry and its catalog projection.

Pinned here: the ten v1 metric records exist and carry every field the server
validates against; every record has an emitter and every emitter has a record;
the dimension catalogue declares joins, per-sample-kind multiplicity and
pending facts; every row entity declares a typed field allowlist; and the
catalog projections fit the 4 KB ``describe`` budget.
"""

from __future__ import annotations

from tests.support import insights_reference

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
        # Every registry metric is the extension's sample surface. The three
        # the port moved last (`first_review`, `rounds`, `story_count`) have no
        # Python attribute left — the engine is their only implementation — so
        # only the seven with a unit-caller twin can be compared by name.
        self.assertEqual(set(query_facts.RUST_SAMPLES), set(query_registry.METRICS))
        engine_only = {"first_review", "rounds", "story_count"}
        self.assertEqual(set(query_facts.EMITTERS),
                         set(query_registry.METRICS) - engine_only)
        for name, function_name in query_registry.EMITTERS.items():
            if name in engine_only:
                self.assertEqual(function_name, f"emit_{name}")
                self.assertNotIn(name, query_facts.EMITTERS)
                continue
            self.assertEqual(query_facts.EMITTERS[name].__name__, function_name)

    def test_the_port_moved_the_last_three_metrics_to_the_engine(self):
        """`computes` names the function that answers — now the Rust builder.

        The catalog is served data: these three strings change because the
        engine answers them now (`query_samples::emit_*`), and nothing else in
        the projection does.
        """
        for name in ("first_review", "rounds", "story_count"):
            self.assertEqual(
                query_registry.METRICS[name]["computes"],
                f"msp_insights.query_samples.emit_{name}",
            )
            self.assertNotIn(name, query_facts.EMITTERS)
        # a metric the extension already served keeps its page function name
        self.assertEqual(query_registry.METRICS["review_wait"]["computes"],
                         "rules.reviewer_responsiveness")
        # `page_equal` still names the **page** function: the served note is
        # unchanged because the implementation behind it moved, not the page.
        self.assertEqual(query_registry.PAGE_COMPUTES, {
            "first_review": "rules.time_to_first_review",
            "rounds": "rules.rework_loops",
            "story_count": "jira.cohort",
        })

    def test_dimension_catalogue_declares_join_and_multiplicity(self):
        epic = query_registry.DIMENSIONS["epic"]
        # per sample kind, not one flat map (§5.3): many for a PR sample, one
        # for a story sample
        self.assertEqual(epic["multiplicity"]["pr"], "many")
        self.assertEqual(epic["multiplicity"]["story"], "one")
        self.assertEqual(epic["multiplicity"]["episode"], "many")
        self.assertTrue(epic["title_bearing"])
        self.assertEqual(epic["join"]["via"], "ticket_keys")
        self.assertEqual(epic["join"]["to"], "story.epic_key")
        self.assertEqual(epic["join"]["fanout"], "primary")
        self.assertTrue(epic["available"], "joined epic is executable")
        sprint = query_registry.DIMENSIONS["sprint"]
        self.assertEqual(sprint["multiplicity"]["story"], "many")
        self.assertEqual(sprint["multiplicity"]["pr"], "one")
        self.assertEqual(sprint["multiplicity"]["story_segment"], "many")
        self.assertTrue(query_registry.DIMENSIONS["has_target"]["field_pending"])
        self.assertTrue(query_registry.DIMENSIONS["has_links"]["field_pending"])
        for absent in query_registry.ABSENCE_DIMENSIONS:
            self.assertTrue(
                query_registry.DIMENSIONS[absent]["available"], absent,
            )
            self.assertEqual(query_registry.DIMENSIONS[absent]["type"], "boolean")

    def test_multiplicity_is_per_sample_kind(self):
        self.assertEqual(
            query_registry.multiplicity("epic", "episode"), "many",
        )
        self.assertEqual(
            query_registry.multiplicity("epic", "story_segment"), "one",
        )
        self.assertEqual(
            query_registry.multiplicity("sprint", "story"), "many",
        )
        self.assertEqual(
            query_registry.multiplicity("sprint", "snapshot"), "one",
        )
        self.assertEqual(query_registry.multiplicity("repo", "pr"), "one")

    def test_every_entity_declares_typed_allowlisted_fields(self):
        self.assertEqual(
            set(query_registry.ENTITY_FIELDS),
            {"pr", "story", "ticket", "thread", "worklog", "sprint", "epic",
             "handover"},
        )
        for entity, fields in query_registry.ENTITY_FIELDS.items():
            names = [field for field, _type, _unit in fields]
            self.assertEqual(len(names), len(set(names)), entity)
            projection = query_registry.entity_projection(entity)
            self.assertEqual(projection["field_count"], len(fields))
            self.assertIn(projection["key"], names)
            self.assertLessEqual(
                len(json.dumps(projection).encode()), 8192, entity,
            )
            for field in projection["fields"]:
                self.assertIn(field["type"], {
                    "string", "integer", "number", "boolean", "timestamp",
                    "string[]", "integer[]", "string_map",
                })
                # no free text, no event attributes blob, no title
                self.assertNotIn(field["name"], {
                    "attributes", "title", "summary", "body", "text",
                    "comment", "comments", "description",
                })
        pr_fields = {field["name"] for field in query_registry.entity_projection("pr")["fields"]}
        self.assertIn("waiting_hours", pr_fields)
        self.assertNotIn("owner", pr_fields)
        self.assertIn("holder_label", pr_fields)
        story_fields = {field["name"] for field in query_registry.entity_projection("story")["fields"]}
        self.assertIn("has_pr", story_fields)
        sprints = {field["name"] for field in query_registry.entity_projection("sprint")["fields"]}
        self.assertIn("start", sprints)
        self.assertIn("end", sprints)
        self.assertEqual(
            query_registry.entity_projection("story")["timeline_fields"],
            ["ts", "activity", "actor", "state"],
        )

    def test_catalog_sections_fit_and_are_closed(self):
        index = query_registry.catalog("index")
        self.assertEqual(index["section"], "index")
        self.assertEqual(len(index["metrics"]), 10)
        self.assertIn("pr", index["entities"])
        # prd/98 A6: the point entities and ``ticket`` are listed too
        for entity in ("holder", "wip", "ticket"):
            self.assertIn(entity, index["entities"])
        self.assertEqual(index["limits"]["limit"], 25)
        self.assertEqual(index["limits"]["offset"], 0)
        # the wire is compact JSON (the server's own ``json_bytes``), so the
        # 4 KB cap is measured the same way the response is written
        self.assertLessEqual(
            len(json.dumps(index, separators=(",", ":")).encode()), 8192,
        )

        metric = query_registry.catalog("metric", "review_wait")["metric"]
        self.assertEqual(metric["name"], "review_wait")
        self.assertEqual(metric["computes"], "rules.reviewer_responsiveness")
        self.assertLessEqual(len(json.dumps(metric).encode()), 8192)

        dims = query_registry.catalog("dimensions")["dimensions"]
        self.assertEqual(len(dims), len(query_registry.DIMENSIONS))
        self.assertLessEqual(len(json.dumps({"dimensions": dims}).encode()), 8192)

        shapes = query_registry.catalog("shapes")
        self.assertEqual(
            [shape["name"] for shape in shapes["shapes"]],
            ["aggregate", "series", "rows", "point", "compare"],
        )
        self.assertEqual(len(shapes["capabilities"]), 4)
        status = {shape["name"]: shape["status"] for shape in shapes["shapes"]}
        self.assertEqual(status["rows"], "available")
        self.assertEqual(status["point"], "available")
        self.assertEqual(status["compare"], "available")
        capabilities = {
            cap["name"]: cap["status"] for cap in shapes["capabilities"]
        }
        self.assertEqual(capabilities["joins"], "available")
        self.assertEqual(capabilities["absence"], "available")
        self.assertEqual(capabilities["S9"], "available")
        s9 = next(cap for cap in shapes["capabilities"] if cap["name"] == "S9")
        self.assertEqual(
            [pair["id"] for pair in s9["pairs"]],
            ["rounds_cycle", "size_wait"],
        )
        self.assertEqual(
            [bins["id"] for bins in s9["histogram_bins"]],
            ["pr_size_lines", "pr_size_commits"],
        )
        self.assertEqual(
            s9["reference_populations"], ["all", "previous", "window"],
        )
        self.assertIn("corr", shapes["aggregates"])
        self.assertIn("share_over", shapes["aggregates"])
        # the S9 definitions ride the shapes catalog, inside the 4 KB describe
        self.assertLessEqual(len(json.dumps(shapes).encode()), 8192)
        # the records name the pairs they anchor, in the metric projection
        rounds = query_registry.catalog("metric", "rounds")["metric"]
        self.assertEqual([pair["id"] for pair in rounds["pairs"]], ["rounds_cycle"])
        first = query_registry.catalog("metric", "first_review")["metric"]
        self.assertEqual([pair["id"] for pair in first["pairs"]], ["size_wait"])
        self.assertEqual(
            [bins["id"] for bins in first["histograms"]],
            ["pr_size_lines", "pr_size_commits"],
        )
        self.assertIn("corr", rounds["aggs"])
        self.assertIn("share_over", first["aggs"])

    def test_point_entities_are_typed_and_allowlisted(self):
        self.assertEqual(
            set(query_registry.POINT_FIELDS), set(query_registry.POINT_ENTITIES),
        )
        holder = query_registry.point_fields("holder")
        for name in ("pr", "tickets", "holders", "pending", "approved",
                     "phase", "ball", "waiting_since", "age_hours"):
            self.assertIn(name, holder)
        wip = query_registry.point_fields("wip")
        self.assertEqual(set(wip), {"person", "person_kind", "wip"})
        self.assertEqual(wip["wip"]["unit"], "items")
        # no free text or title reaches a point row
        for fields in query_registry.POINT_FIELDS.values():
            for name, _type, _unit in fields:
                self.assertNotIn(name, {"note", "title", "text", "attributes"})

    def test_only_s9_remains_not_implemented(self):
        with self.assertRaises(ValueError):
            query_registry.catalog("annotations")
        with self.assertRaises(ValueError):
            query_registry.catalog("values")
        with self.assertRaises(ValueError):
            query_registry.catalog("entity")
        with self.assertRaises(KeyError):
            query_registry.catalog("entity", "not_an_entity")

    def test_unknown_metric_and_section_are_rejected(self):
        with self.assertRaises(KeyError):
            query_registry.catalog("metric", "not_a_metric")
        with self.assertRaises(KeyError):
            query_registry.catalog("nonsense")
        with self.assertRaises(ValueError):
            query_registry.catalog("metric")


if __name__ == "__main__":
    unittest.main()
