"""The parity sweep's own pieces: comparison, catalog-driven documents, restore.

The sweep is the deletion gate's harness, so its comparison rules, its document
builder and its timestamp restore are checked here without a server. The live
matrix is run by ``tools/parity_sweep.py`` against two servers.

    python -m pytest tests/test_parity_sweep.py
"""

from __future__ import annotations

import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load():
    path = ROOT / "tools" / "parity_sweep.py"
    spec = importlib.util.spec_from_file_location("_parity_sweep", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sweep = _load()


class ComparisonTests(unittest.TestCase):
    def test_types_are_not_coerced(self):
        # 1 and True are different answers; so are 0 and None.
        self.assertTrue(sweep.leaves(1, True))
        self.assertTrue(sweep.leaves(0, None))
        self.assertFalse(sweep.leaves(1, 1))

    def test_floats_agree_within_the_relative_tolerance(self):
        self.assertFalse(sweep.leaves(1.0, 1.0 + 1e-12))
        self.assertTrue(sweep.leaves(1.0, 1.0001))

    def test_collections_compare_by_length_then_element(self):
        self.assertTrue(sweep.leaves([1, 2], [1, 2, 3]))
        self.assertTrue(sweep.leaves({"a": 1}, {}))
        self.assertFalse(sweep.leaves({"a": [1, {"b": 2}]}, {"a": [1, {"b": 2}]}))

    def test_a_query_answer_drops_only_its_run_fields(self):
        body = {
            "ok": True, "query_id": "abc", "server_ms": 12, "bytes": 99,
            "generated_at": "now", "blocks": [],
        }
        self.assertEqual(sweep.drop_query(body), {"ok": True, "blocks": []})


class QueryDocumentTests(unittest.TestCase):
    CATALOG = {
        "metrics": [
            {"name": "cycle", "dims": ["repo", "state"]},
            {"name": "review_wait", "dims": ["state", "person"]},
            {"name": "in_flight_age", "dims": ["person"]},
        ],
        "entities": ["pr", "story", "holder", "wip"],
    }

    def test_the_documents_cover_every_shape(self):
        documents = sweep.query_documents(self.CATALOG, person="MiMe")
        shapes = {document["shape"] for _name, document in documents}
        self.assertEqual(shapes, {"aggregate", "series", "rows", "point", "compare"})
        names = [name for name, _document in documents]
        # the heavy sample emitters travel with the matrix
        self.assertIn("aggregate in_flight_age", names)
        self.assertIn("series review_wait week", names)
        self.assertEqual(len(documents), 8)
        holder = next(doc for name, doc in documents if name == "point holder")
        self.assertEqual(holder["entity"], "holder")
        self.assertEqual(holder["filters"], {"person": {"eq": "MiMe"}})

    def test_a_thinner_catalog_builds_fewer_real_documents(self):
        thin = {
            "metrics": [{"name": "cycle", "dims": []}],
            "entities": [],
        }
        documents = sweep.query_documents(thin, person=None)
        # cycle alone: aggregate, series and compare; no rows/point entity.
        self.assertEqual(
            sorted(document["shape"] for _name, document in documents),
            ["aggregate", "compare", "series"],
        )

    def test_every_catalog_projection_is_requested(self):
        requests = sweep.catalog_requests(self.CATALOG)
        self.assertEqual(requests[0], {"section": "index"})
        self.assertIn({"section": "metric", "name": "cycle"}, requests)
        self.assertIn({"section": "entity", "name": "pr"}, requests)
        self.assertEqual(len(requests), 1 + 3 + 4)

    def test_documents_never_name_a_metric_the_catalog_lacks(self):
        documents = sweep.query_documents(self.CATALOG, person=None)
        known = {metric["name"] for metric in self.CATALOG["metrics"]}
        for _name, document in documents:
            for metric in document.get("metrics") or ():
                self.assertIn(metric["name"], known)


class SnapshotTests(unittest.TestCase):
    """The checked-in baseline's shape: canonical digests, no volatile fields."""

    def test_a_recorded_answer_is_its_digest(self):
        entry = sweep.snapshot(
            200, {"ok": True, "generated_at": "2026-12-26T10:00:00Z", "n": 1},
            query=False)
        self.assertEqual(set(entry), {"status", "sha256", "bytes"})
        self.assertNotIn("generated_at", json.dumps(entry))
        self.assertEqual(sweep._compare("x", {
            "status": 200,
            "body": {"ok": True, "generated_at": "2026-12-27T10:00:00Z", "n": 1},
        }, entry, query=False, max_diffs=5), [])

    def test_any_leaf_change_changes_the_digest(self):
        first = sweep.snapshot(200, {"rows": [{"n": 1}]}, query=False)
        second = sweep.snapshot(200, {"rows": [{"n": 2}]}, query=False)
        self.assertNotEqual(first["sha256"], second["sha256"])
        # the byte count is a size, not a change signal: equal lengths are fine
        self.assertEqual(first["bytes"], second["bytes"])
        diffs = sweep._compare(
            "x", {"status": 200, "body": {"rows": [{"n": 2}]}}, first,
            query=False, max_diffs=5)
        self.assertEqual(len(diffs), 2)
        self.assertIn("sha256", diffs[0])

    def test_the_briefs_wall_clock_age_is_dropped(self):
        # server/what_next ages the store with datetime.now(); the hourly
        # reading must not make a checked-in baseline expire
        one = sweep.normalise({
            "as_of": "2026-01-07T12:00:00Z",
            "snapshot_age_h": 8470,
            "fresh": False,
            "caveats": ["store snapshot is 8470 h old", "another caveat"],
        }, query=False)
        two = sweep.normalise({
            "as_of": "2026-01-07T12:00:00Z",
            "snapshot_age_h": 8471,
            "fresh": False,
            "caveats": ["store snapshot is 8471 h old", "another caveat"],
        }, query=False)
        self.assertEqual(one, two)
        self.assertEqual(one["caveats"], ["another caveat"])
        self.assertNotIn("snapshot_age_h", one)
        self.assertNotIn("fresh", one)

    def test_the_hygiene_snapshot_age_kpi_is_dropped(self):
        # /api/digest/hygiene states the store's age in days; it moves with the
        # UTC date and must not make the checked-in baseline expire
        one = sweep.normalise({
            "kpis": [{"label": "merged but open", "value": 3},
                     {"label": "snapshot age", "value": 353, "unit": "d"},
                     {"label": "missing boundaries", "value": 10}],
        }, query=False)
        two = sweep.normalise({
            "kpis": [{"label": "merged but open", "value": 3},
                     {"label": "snapshot age", "value": 354, "unit": "d"},
                     {"label": "missing boundaries", "value": 10}],
        }, query=False)
        self.assertEqual(one, two)
        self.assertEqual([k["label"] for k in one["kpis"]],
                         ["merged but open", "missing boundaries"])

    def test_a_query_digest_drops_the_run_fields(self):
        first = sweep.snapshot(200, {
            "ok": True, "query_id": "a", "server_ms": 9, "bytes": 10,
            "generated_at": "2026-12-26T10:00:00Z", "rows": [],
        }, query=True)
        second = sweep.snapshot(200, {
            "ok": True, "query_id": "b", "server_ms": 1, "bytes": 99,
            "generated_at": "2026-12-27T10:00:00Z", "rows": [],
        }, query=True)
        self.assertEqual(first["sha256"], second["sha256"])

    def test_record_bodies_still_diffs_leaf_by_leaf(self):
        want = sweep.snapshot(
            200, {"rows": [{"n": 1}], "generated_at": "2026-12-26T10:00:00Z"},
            query=False, bodies=True)
        self.assertIn("body", want)
        diffs = sweep._compare(
            "x", {"status": 200, "body": {
                "rows": [{"n": 2}],
                "generated_at": "2026-12-27T10:00:00Z"}},
            want, query=False, max_diffs=5)
        self.assertEqual(len(diffs), 1)
        self.assertEqual(diffs[0][0], ".rows[0].n")


class TouchRestoreTests(unittest.TestCase):
    def test_only_the_mtime_moves_and_it_is_restored(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = Path(tmp) / "store.duckdb"
            second = Path(tmp) / "calendar.yaml"
            first.write_bytes(b"store content")
            second.write_text("calendar: {}\n", encoding="utf-8")
            before = {path: sweep._stamp(path) for path in (first, second)}
            sizes = {path: path.stat().st_size for path in (first, second)}
            with sweep.touched([first, second]):
                for path in (first, second):
                    self.assertNotEqual(sweep._stamp(path)[1], before[path][1])
                    self.assertEqual(path.stat().st_size, sizes[path])
            for path in (first, second):
                self.assertEqual(sweep._stamp(path)[1], before[path][1])
                self.assertEqual(sweep._stamp(path)[2], before[path][2])
            self.assertEqual(first.read_bytes(), b"store content")
            self.assertEqual(second.read_text(encoding="utf-8"), "calendar: {}\n")


if __name__ == "__main__":
    unittest.main()
