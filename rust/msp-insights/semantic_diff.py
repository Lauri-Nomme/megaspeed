#!/usr/bin/env python3
"""Semantic diff of two JSON documents: keys, nesting, order, types, numbers.

Equality rules for this port:
  * the same keys, the same nesting, the same types (an int stays an int);
  * lists: the same elements in the same order (so "the same rows by identity");
  * numbers: equal after Python's own rounding when both sides are rounded,
    otherwise within 1e-9 relative (|a-b| <= 1e-9 * max(1, |a|));
  * null is null, empty is empty.

    python semantic_diff.py python.json rust.json [--first 5]
"""
from __future__ import annotations

import argparse
import json
import sys


def numeric_equal(left, right) -> tuple[bool, str]:
    if isinstance(left, int) and isinstance(right, int) and not isinstance(left, bool):
        return left == right, "int"
    if isinstance(left, bool) or isinstance(right, bool):
        return left is right, "bool"
    a, b = float(left), float(right)
    if a == b:
        return True, "exact"
    tolerance = 1e-9 * max(1.0, abs(a), abs(b))
    if abs(a - b) <= tolerance:
        return True, "1e-9"
    return False, "differ"


def walk(left, right, path: str, out: list, ident: str = "") -> None:
    if isinstance(left, dict) and isinstance(right, dict):
        for key in left:
            if key not in right:
                out.append(("only-python", f"{path}.{key}", left[key], None))
            else:
                walk(left[key], right[key], f"{path}.{key}", out)
        for key in right:
            if key not in left:
                out.append(("only-rust", f"{path}.{key}", None, right[key]))
        return
    if isinstance(left, list) and isinstance(right, list):
        if len(left) != len(right):
            out.append(
                ("length", f"{path}[]", len(left), len(right))
            )
        for index in range(min(len(left), len(right))):
            walk(left[index], right[index], f"{path}[{index}]", out)
        return
    if isinstance(left, bool) or isinstance(right, bool):
        if left is not right:
            out.append(("differ", path, left, right))
        return
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        if isinstance(left, int) and isinstance(right, float):
            out.append(("type", path, "int", "float"))
            return
        if isinstance(left, float) and isinstance(right, int):
            out.append(("type", path, "float", "int"))
            return
        equal, _how = numeric_equal(left, right)
        if not equal:
            out.append(("differ", path, left, right))
        return
    if type(left) is not type(right):
        out.append(("type", path, type(left).__name__, type(right).__name__))
        return
    if left != right:
        out.append(("differ", path, left, right))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("python_json")
    ap.add_argument("rust_json")
    ap.add_argument("--first", type=int, default=5)
    ap.add_argument("--ident-key", default="key")
    args = ap.parse_args()
    left = json.load(open(args.python_json))
    right = json.load(open(args.rust_json))
    out: list = []
    walk(left, right, "$", out)

    def rows_of(value) -> int:
        total = 0
        if isinstance(value, list):
            total += len(value)
            for item in value:
                total += rows_of(item)
        elif isinstance(value, dict):
            for item in value.values():
                total += rows_of(item)
        return total

    print(f"python rows {rows_of(left)}   rust rows {rows_of(right)}")
    counts: dict[str, int] = {}
    for kind, *_rest in out:
        counts[kind] = counts.get(kind, 0) + 1
    print("differences", sum(counts.values()), counts if counts else "")
    for kind, path, a, b in out[: args.first]:
        print(f"  {kind:12s} {path}")
        print(f"    python {json.dumps(a)[:300]}")
        print(f"    rust   {json.dumps(b)[:300]}")
    return 0 if not out else 1


if __name__ == "__main__":
    raise SystemExit(main())
