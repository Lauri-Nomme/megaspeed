"""The parity sweep's own pieces: comparison, catalog-driven documents, restore.

The sweep is the deletion gate's harness, so its comparison rules, its document
builder and its timestamp restore are checked here without a server. The live
matrix is run by ``tools/parity_sweep.py`` against two servers.

    python -m pytest tests/test_parity_sweep.py
"""

from __future__ import annotations

import importlib.util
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
