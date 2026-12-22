"""The one guard a recorded fixture cannot give: is the GraphQL query legal?

A fixture replay answers whatever the query asks; the live schema is the only
thing that says whether the query may ask it. `tools/gh_probe.py --schema` is
that check, and this test pins the decision it makes.
"""

from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def _probe():
    spec = importlib.util.spec_from_file_location("gh_probe", REPO / "tools" / "gh_probe.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _StubClient:
    def __init__(self, body):
        self.body = body
        self.calls = []

    def graphql(self, query, variables):
        self.calls.append((query, variables))
        return 200, {}, self.body


class SchemaReportTests(unittest.TestCase):
    def test_a_legal_query_reports_ok(self):
        probe = _probe()
        client = _StubClient({"data": {"repository": {"p1": None}}})
        report = probe.schema_report("query { x }", "demo-org", "demo-repo", client)
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["errors"], [])
        self.assertEqual(client.calls[0][1], {"owner": "demo-org", "name": "demo-repo"})

    def test_a_schema_error_is_not_ok_and_its_code_is_named(self):
        probe = _probe()
        client = _StubClient({"errors": [{
            "message": "Field 'databaseId' doesn't exist on type 'Actor'",
            "extensions": {"code": "undefinedField", "typeName": "Actor"},
        }]})
        report = probe.schema_report("query { x }", "demo-org", "demo-repo", client)
        self.assertFalse(report["ok"])
        self.assertEqual(report["codes"], ["undefinedField"])

    def test_the_ingest_query_is_what_gets_validated(self):
        probe = _probe()
        from ingest.github import detail_query

        client = _StubClient({"data": {}})
        report = probe.schema_report(detail_query([1]), "demo-org", "demo-repo", client)
        self.assertEqual(report["query_bytes"], len(detail_query([1])))
        self.assertTrue(report["ok"])


if __name__ == "__main__":
    unittest.main()
