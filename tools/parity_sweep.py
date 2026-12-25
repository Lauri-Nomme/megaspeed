#!/usr/bin/env python3
"""Parity sweep: run the Python and Rust implementations side by side.

The per-unit gates prove the pieces a unit changed. This proves the *surface*:
two servers — one with ``MEGASPEED_RUST_INSIGHTS`` off (Python) and one on
(Rust) — are asked the same parameterised requests, and every answer is
compared as a parsed body (``generated_at`` dropped, ints stay ints, 1e-9
relative for floats). It is the precondition for deleting any Python.

    # two servers, same store and env, different flags
    MEGASPEED_RUST_INSIGHTS=0 python -m server --port 8791 &
    MEGASPEED_RUST_INSIGHTS=1 python -m server --port 8766 &

    .venv/bin/python tools/parity_sweep.py --python http://127.0.0.1:8791 \
        --rust http://127.0.0.1:8766 --repo-from-store /path/to/store.duckdb

Exit code 0 only when every case matches (status and body). Failures print the
route, the parameters, and the first few leaf differences.
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Iterator


def canon(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def fetch(base: str, path: str, params: dict, timeout: float) -> tuple[int, Any]:
    url = f"{base}{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            raw = response.read()
            return response.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            return exc.code, json.loads(raw) if raw else None
        except json.JSONDecodeError:
            return exc.code, raw.decode("utf-8", "replace")


def leaves(left: Any, right: Any, path: str = "", out: list | None = None) -> list:
    if out is None:
        out = []
    if type(left) is not type(right):
        out.append((path, left, right))
        return out
    if isinstance(left, dict):
        for key in left:
            if key not in right:
                out.append((f"{path}.{key}", left[key], "<missing>"))
            else:
                leaves(left[key], right[key], f"{path}.{key}", out)
        for key in right:
            if key not in left:
                out.append((f"{path}.{key}", "<missing>", right[key]))
    elif isinstance(left, list):
        if len(left) != len(right):
            out.append((f"{path}.len", len(left), len(right)))
        else:
            for index, (a, b) in enumerate(zip(left, right)):
                leaves(a, b, f"{path}[{index}]", out)
    elif isinstance(left, bool) or left is None:
        if left is not right:
            out.append((path, left, right))
    elif isinstance(left, (int, float)):
        if abs(left - right) > 1e-9 * max(1.0, abs(left), abs(right)):
            out.append((path, left, right))
    elif left != right:
        out.append((path, left, right))
    return out


def drop_clock(body: Any) -> Any:
    if isinstance(body, dict):
        body = dict(body)
        body.pop("generated_at", None)
    return body


def discover(base: str, timeout: float) -> dict:
    """A real epic key and sprint address from the store under test.

    The sprint and epic surfaces are addressed by the store's own objects, so
    the sweep reads them off the server instead of carrying ids for one store.
    """
    found: dict = {}
    status, body = fetch(base, "/api/epics", {}, timeout)
    if status == 200 and isinstance(body, dict):
        rows = body.get("rows") or body.get("epics") or []
        if rows and rows[0].get("key"):
            found["epic"] = rows[0]["key"]
    status, body = fetch(base, "/api/sprints", {}, timeout)
    if status == 200 and isinstance(body, dict):
        ids = [
            band.get("sprint_id") for band in body.get("sprints") or ()
            if band.get("sprint_id") is not None
        ]
        if ids:
            found["sprint"] = ids[-1]
    return found


def cases(base: dict, repo: str | None, person: str | None,
          windows: list[int]) -> Iterator[tuple[str, dict]]:
    """The matrix: every route the servers answer, parameterised."""
    for days in windows:
        yield "/api/insights", {"days": days}
        yield "/api/insights", {"days": days, "level": "person"}
        yield "/api/insights", {"days": days, "size_commits": 5, "size_lines": 200}
        yield "/api/insights", {"days": days, "repo": "NOPE/none"}
        if repo:
            yield "/api/insights", {"days": days, "repo": repo}
            yield "/api/insights", {"days": days, "repo": repo, "level": "person"}
        for digest in ("overview", "flow", "people", "reviews", "worklog",
                       "hygiene", "sprints", "epics"):
            yield f"/api/digest/{digest}", {"days": days}
        yield "/api/sprints", {"days": days}
        yield "/api/epics", {"days": days}
        yield "/api/verdict", {"days": days}
        yield "/api/trend", {"days": days}
        yield "/api/forecast", {"days": days}
        yield "/api/blocking", {"days": days}
        yield "/api/pr-size", {"days": days}
        yield "/api/delivery", {"days": days}
        yield "/api/delivery", {"days": days, "direction": "waits",
                                **({"person": person} if person else {})}
        for kind in ("story", "pr"):
            yield "/api/aging", {"days": days, "kind": kind}
        yield "/api/aging", {"days": days, "kind": "pr", "stage": "review"}
        yield "/api/aging", {"days": days, "kind": "story", "only": "live"}
        yield "/api/aging", {"days": days, "kind": "story", "thresholds": "fixed"}
        yield "/api/aging", {"days": days, "kind": "bogus"}
        for level in ("queue", "person"):
            yield "/api/queues", {"days": days, "level": level}
        yield "/api/queues", {"days": days, "level": "queue", "bucket_hours": 12}
    # the sprint and epic surfaces are addressed by the store's own objects
    # (`discover` reads one of each off the server), so the matrix does not
    # carry ids for one store; `active`/`latest` exist on any store with a
    # sprint in flight and answer identically when it has none.
    for address in ("active", "latest"):
        yield f"/api/digest/sprint/{address}", {}
        yield f"/api/sprint/{address}", {}
    if base.get("sprint") is not None:
        yield f"/api/digest/sprint/{base['sprint']}", {}
        yield f"/api/sprint/{base['sprint']}", {}
    if base.get("epic"):
        yield f"/api/epic/{base['epic']}", {}
    yield "/api/ticket/unknown-key", {}
    yield "/api/insights", {"days": 1882, "level": "bogus"}
    yield "/api/delivery", {"days": 1882, "direction": "waits"}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--python", required=True, help="base URL, flag off")
    ap.add_argument("--rust", required=True, help="base URL, flag on")
    ap.add_argument("--days", default="1882,28")
    ap.add_argument("--repo", default=None)
    ap.add_argument("--person", default=None)
    ap.add_argument("--timeout", type=float, default=180.0)
    ap.add_argument("--max-diffs", type=int, default=5)
    args = ap.parse_args()

    windows = [int(value) for value in args.days.split(",") if value.strip()]
    discovered = discover(args.python, args.timeout)
    matrix = list(cases(discovered, args.repo, args.person, windows))
    print(f"cases: {len(matrix)} (sprint={discovered.get('sprint')!r}, "
          f"epic={discovered.get('epic')!r})")

    failed = 0
    same = 0
    for path, params in matrix:
        py_status, py_body = fetch(args.python, path, params, args.timeout)
        rs_status, rs_body = fetch(args.rust, path, params, args.timeout)
        label = f"{path} {params}" if params else path
        if py_status != rs_status:
            print(f"FAIL status  {label}: {py_status} vs {rs_status}")
            failed += 1
            continue
        if py_status >= 400:
            # error bodies carry the same message; compare as text
            if canon(py_body) != canon(rs_body):
                print(f"FAIL error   {label}: bodies differ")
                for diff in leaves(py_body, rs_body)[: args.max_diffs]:
                    print(f"             {diff}")
                failed += 1
            else:
                same += 1
            continue
        py_body = drop_clock(py_body)
        rs_body = drop_clock(rs_body)
        diffs = leaves(py_body, rs_body)
        if diffs:
            print(f"FAIL body    {label}: {len(diffs)} differences")
            for diff in diffs[: args.max_diffs]:
                print(f"             {diff}")
            failed += 1
        else:
            same += 1
    print(f"\n{same} matched, {failed} failed, {len(matrix)} cases")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
