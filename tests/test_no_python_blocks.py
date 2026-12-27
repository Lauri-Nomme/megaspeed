"""The ported block functions are gone from the shipped Python.

The extension is the only source for the metric blocks; the trend and the
policy lab read them through a block provider backed by `rust_compute.metrics`.
A shipped module must neither define nor call the deleted Python copies.
"""
from __future__ import annotations

import ast
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

DELETED = {
    "analysis.rules": {
        "cycle_time", "flow_efficiency", "review_cost", "comment_tax",
        "rework_loops", "time_to_first_review", "pr_size",
        "thread_label_disclosure",
    },
    "analysis.jira": {
        "waiting_time_decomposition", "worklog_cross_check", "conformance",
        "point_churn", "carry_over", "rework", "refinement_cost",
        "stability", "metrics", "first_pass_yield",
    },
}


def _module_path(module: str) -> Path:
    return ROOT / Path(*module.split(".")).with_suffix(".py")


class NoShippedPythonBlocksTests(unittest.TestCase):
    def test_the_deleted_blocks_are_not_defined(self):
        for module, names in DELETED.items():
            tree = ast.parse(_module_path(module).read_text())
            defined = {
                node.name for node in tree.body
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            }
            self.assertEqual(defined & names, set(), module)

    def test_no_shipped_module_calls_a_deleted_block(self):
        for path in sorted(
            list((ROOT / "analysis").glob("*.py"))
            + list((ROOT / "server").glob("*.py"))
        ):
            tree = ast.parse(path.read_text())
            for module, names in DELETED.items():
                leaf = module.rsplit(".", 1)[1]
                aliases = set()
                for node in ast.walk(tree):
                    if isinstance(node, ast.ImportFrom) and node.module == "analysis":
                        for alias in node.names:
                            if alias.name == leaf:
                                aliases.add(alias.asname or alias.name)
                    if isinstance(node, ast.Import):
                        for alias in node.names:
                            if alias.name == module:
                                aliases.add(alias.asname or alias.name.split(".")[0])
                for node in ast.walk(tree):
                    if (
                        isinstance(node, ast.Attribute)
                        and isinstance(node.value, ast.Name)
                        and node.value.id in aliases
                        and node.attr in names
                    ):
                        self.fail(
                            f"{path.relative_to(ROOT)}:{node.lineno} calls "
                            f"{leaf}.{node.attr}"
                        )
                    if (
                        isinstance(node, ast.ImportFrom)
                        and node.module == module
                    ):
                        for alias in node.names:
                            self.assertNotIn(
                                alias.name, names,
                                f"{path.relative_to(ROOT)} imports {alias.name}",
                            )


if __name__ == "__main__":
    unittest.main()
