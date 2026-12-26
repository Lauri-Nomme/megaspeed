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

Or let the harness own the processes:

    .venv/bin/python tools/parity_sweep.py --cold --query --invalidate

``--cold`` starts both servers itself (same env, the flags differing), measures
each route's *first* request after a restart against its warm time, then runs
the matrix. ``--invalidate`` touches the store's and the calendar's mtime and
asserts both sides rebuild and still answer identically, then restores the
timestamps. ``--query`` posts real query documents (built from the server's own
catalog) to both. ``--bench`` runs the OpenCode plugin's bench against both and
diffs the tool answers.

Exit code 0 only when every case matches (status and body). Failures print the
route, the parameters, and the first few leaf differences.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Iterator

#: A query answer's per-run fields: ids, the server's own timing and the wire
#: size. Everything else is the answer.
QUERY_VOLATILE = ("query_id", "server_ms", "bytes")

REPO_ROOT = Path(__file__).resolve().parents[1]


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


def post_json(base: str, path: str, params: dict, document: Any,
              timeout: float) -> tuple[int, Any]:
    url = f"{base}{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    request = urllib.request.Request(
        url,
        data=json.dumps(document).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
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


def drop_query(body: Any) -> Any:
    if isinstance(body, dict):
        body = {key: value for key, value in body.items()
                if key not in QUERY_VOLATILE}
    return drop_clock(body)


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
                       "hygiene", "sprints", "epics", "what-next"):
            yield f"/api/digest/{digest}", {"days": days}
        if person:
            yield f"/api/digest/person/{person}", {"days": days}
        yield "/api/sprints", {"days": days}
        yield "/api/epics", {"days": days}
        yield "/api/verdict", {"days": days}
        yield "/api/trend", {"days": days}
        for metric in ("story_cycle", "cycle_median"):
            yield "/api/trend/compare", {
                "days": days, "metric": metric, "split": "2025-01-01",
            }
        yield "/api/forecast", {"days": days}
        yield "/api/blocking", {"days": days}
        # the policy lab (Monte Carlo) — the slowest case in the matrix, so one
        # baseline per window rather than one per scenario
        yield "/api/simulate", {"days": days}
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
    # the ticket/epic pages: a story and an epic the store itself holds
    if base.get("ticket"):
        yield f"/api/ticket/{base['ticket']}", {}
        for days in windows:
            yield f"/api/digest/ticket/{base['ticket']}", {"days": days}
    if base.get("epic"):
        for days in windows:
            yield f"/api/digest/epic/{base['epic']}", {"days": days}
    # the sprint page's all-time answer takes a different path: no `days`, so
    # the bands are unfiltered and the portfolio has no window to apply
    yield "/api/sprints", {}
    yield "/api/ticket/unknown-key", {}
    yield "/api/insights", {"days": 1882, "level": "bogus"}
    yield "/api/delivery", {"days": 1882, "direction": "waits"}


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
    # a real story key: the aging page lists the store's own tickets
    status, body = fetch(base, "/api/aging", {"days": 1882, "kind": "story"},
                         timeout)
    if status == 200 and isinstance(body, dict):
        rows = body.get("rows") or []
        if rows and rows[0].get("key"):
            found["ticket"] = rows[0]["key"]
    status, body = fetch(base, "/api/sprints", {}, timeout)
    if status == 200 and isinstance(body, dict):
        ids = [
            band.get("sprint_id") for band in body.get("sprints") or ()
            if band.get("sprint_id") is not None
        ]
        if ids:
            found["sprint"] = ids[-1]
    return found


# --------------------------------------------------------------------------- #
# the query API: real documents, built from the server's own catalog
# --------------------------------------------------------------------------- #
def query_documents(catalog: dict, person: str | None) -> list[tuple[str, dict]]:
    """A handful of real documents covering the catalog's shapes.

    Each is built only when the catalog names the metric/entity it needs, so a
    store with a different registry gets a smaller but still real matrix rather
    than fabricated requests.
    """
    metrics = {metric.get("name"): metric for metric in catalog.get("metrics") or ()}
    entities = {entity if isinstance(entity, str) else entity.get("name")
                for entity in catalog.get("entities") or ()}
    documents: list[tuple[str, dict]] = []

    def dims(name: str) -> set:
        return set((metrics.get(name) or {}).get("dims") or ())

    if "cycle" in metrics:
        documents.append((
            "aggregate group_by repo",
            {
                "shape": "aggregate",
                "metrics": [{"name": "cycle", "aggs": ["count", "p50", "p85"]}],
                "window": {"days": 1882},
                "group_by": [{"dim": "repo"}],
            },
        ))
    if "review_wait" in metrics and "state" in dims("review_wait"):
        documents.append((
            "aggregate filter state=merged",
            {
                "shape": "aggregate",
                "metrics": [{"name": "review_wait", "aggs": ["count", "p50", "p85"]}],
                "window": {"days": 1882},
                "filters": {"state": {"eq": "merged"}},
            },
        ))
    if "cycle" in metrics:
        documents.append((
            "series week 90d",
            {
                "shape": "series",
                "metrics": [{"name": "cycle", "aggs": ["p50"]}],
                "window": {"days": 90},
                "bucket": "week",
            },
        ))
        documents.append((
            "compare previous 28d",
            {
                "shape": "compare",
                "metrics": [{"name": "cycle", "aggs": ["count", "p50"]}],
                "window": {"days": 28},
                "compare": {"mode": "previous"},
            },
        ))
    # The heavy sample emitters: their documents are what the port moved, so
    # the matrix carries one per ported metric family.
    if "wip" in metrics:
        documents.append((
            "aggregate wip by person",
            {
                "shape": "aggregate",
                "metrics": [{"name": "wip", "aggs": ["count", "mean"]}],
                "window": {"days": 365},
                "group_by": [{"dim": "person"}],
            },
        ))
    if "in_flight_age" in metrics:
        documents.append((
            "aggregate in_flight_age",
            {
                "shape": "aggregate",
                "metrics": [{"name": "in_flight_age", "aggs": ["count", "p50"]}],
                "window": {"days": 90},
            },
        ))
    if "review_wait" in metrics:
        documents.append((
            "series review_wait week",
            {
                "shape": "series",
                "metrics": [{"name": "review_wait", "aggs": ["count", "p50"]}],
                "window": {"days": 90},
                "bucket": "week",
            },
        ))
    if "throughput" in metrics:
        documents.append((
            "compare throughput previous",
            {
                "shape": "compare",
                "metrics": [{"name": "throughput", "aggs": ["count"]}],
                "window": {"days": 28},
                "compare": {"mode": "previous"},
            },
        ))
    if "segment_hours" in metrics:
        documents.append((
            "aggregate segment_hours",
            {
                "shape": "aggregate",
                "metrics": [{"name": "segment_hours", "aggs": ["count", "p50"]}],
                "window": {"days": 1882},
            },
        ))
    if "author_wait" in metrics:
        documents.append((
            "aggregate author_wait",
            {
                "shape": "aggregate",
                "metrics": [{"name": "author_wait", "aggs": ["count", "p50"]}],
                "window": {"days": 1882},
            },
        ))
    if "rounds" in metrics:
        documents.append((
            "aggregate rounds (fallback)",
            {
                "shape": "aggregate",
                "metrics": [{"name": "rounds", "aggs": ["count", "p50"]}],
                "window": {"days": 1882},
            },
        ))
    if "first_review" in metrics:
        documents.append((
            "aggregate first_review (fallback)",
            {
                "shape": "aggregate",
                "metrics": [{"name": "first_review", "aggs": ["count", "p50"]}],
                "window": {"days": 1882},
            },
        ))
    if "pr" in entities:
        documents.append((
            "rows pr",
            {
                "shape": "rows",
                "entity": "pr",
                "fields": ["pr", "age_hours", "waiting_hours"],
                "limit": 5,
            },
        ))
    if "holder" in entities:
        point: dict = {"shape": "point", "entity": "holder"}
        if person and "person" in dims("in_flight_age"):
            point["filters"] = {"person": {"eq": person}}
        documents.append(("point holder", point))
    return documents


def catalog_requests(catalog: dict) -> list[dict]:
    """Every catalog projection the registry offers: index, metric, entity, values."""
    requests: list[dict] = [{"section": "index"}]
    for metric in catalog.get("metrics") or ():
        requests.append({"section": "metric", "name": metric.get("name")})
    for entity in catalog.get("entities") or ():
        name = entity if isinstance(entity, str) else entity.get("name")
        requests.append({"section": "entity", "name": name})
    for values in catalog.get("values") or ():
        name = values if isinstance(values, str) else values.get("name")
        requests.append({"section": "values", "name": name})
    return requests


def run_catalog_cases(python: str, rust: str, catalog: dict, timeout: float,
                      max_diffs: int) -> tuple[int, int]:
    """Compare each catalog projection (the registry the plugin's describe reads)."""
    matched = 0
    failed = 0
    for params in catalog_requests(catalog):
        py_status, py_body = fetch(python, "/api/query/catalog", params, timeout)
        rs_status, rs_body = fetch(rust, "/api/query/catalog", params, timeout)
        label = f"/api/query/catalog {params}"
        if py_status != rs_status:
            print(f"FAIL status  {label}: {py_status} vs {rs_status}")
            failed += 1
            continue
        diffs = leaves(py_body, rs_body)
        if diffs:
            print(f"FAIL body    {label}: {len(diffs)} differences")
            for diff in diffs[:max_diffs]:
                print(f"             {diff}")
            failed += 1
        else:
            matched += 1
    return matched, failed


def run_query_cases(python: str, rust: str, catalog: dict, person: str | None,
                    timeout: float, max_diffs: int) -> tuple[int, int, list[str]]:
    """POST each real document to both servers, compare the parsed answers."""
    matched = 0
    failed = 0
    shapes: list[str] = []
    for name, document in query_documents(catalog, person):
        py_status, py_body = post_json(python, "/api/query", {}, document, timeout)
        rs_status, rs_body = post_json(rust, "/api/query", {}, document, timeout)
        label = f"/api/query {name}"
        shapes.append(f"{document['shape']}:{name}")
        if py_status != rs_status:
            print(f"FAIL status  {label}: {py_status} vs {rs_status}")
            failed += 1
            continue
        diffs = leaves(drop_query(py_body), drop_query(rs_body))
        if diffs:
            print(f"FAIL body    {label}: {len(diffs)} differences")
            for diff in diffs[:max_diffs]:
                print(f"             {diff}")
            failed += 1
        else:
            matched += 1
    return matched, failed, shapes


# --------------------------------------------------------------------------- #
# cold process: the first request after a restart, on both sides
# --------------------------------------------------------------------------- #
@contextlib.contextmanager
def two_servers(ports: tuple[int, int], timeout: float, log_dir: Path):
    """Start both servers ourselves (same env, the flags differing) and stop them."""
    processes = []
    try:
        for flag, port in (("0", ports[0]), ("1", ports[1])):
            env = dict(os.environ)
            env["MEGASPEED_RUST_INSIGHTS"] = flag
            log = (log_dir / f"server-{port}.log").open("w")
            processes.append(subprocess.Popen(
                [sys.executable, "-m", "server", "--port", str(port)],
                cwd=str(REPO_ROOT), env=env, stdout=log, stderr=subprocess.STDOUT,
            ))
        deadline = time.monotonic() + timeout
        for port in ports:
            while time.monotonic() < deadline:
                try:
                    status, _body = fetch(
                        f"http://127.0.0.1:{port}", "/api/health", {}, 5)
                except (urllib.error.URLError, OSError):
                    status = 0
                if status == 200:
                    break
                time.sleep(0.2)
            else:
                raise RuntimeError(f"server on {port} never became healthy")
        yield (f"http://127.0.0.1:{ports[0]}", f"http://127.0.0.1:{ports[1]}")
    finally:
        for process in processes:
            process.terminate()
        for process in processes:
            try:
                process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                process.kill()


#: Routes whose first request is a POST body (the cold measurement needs a
#: document, not a query string).
COLD_DOCUMENTS: dict[str, dict] = {
    "/api/query": {
        "shape": "aggregate",
        "metrics": [{"name": "wip", "aggs": ["count", "mean"]}],
        "window": {"days": 1882},
    },
}


def cold_fetch(base: str, route: str, params: dict, timeout: float) -> tuple[int, Any]:
    document = COLD_DOCUMENTS.get(route)
    if document is None:
        return fetch(base, route, params, timeout)
    return post_json(base, route, params, document, timeout)


def cold_report(routes: list[str], ports: tuple[int, int], params: dict,
                timeout: float, log_dir: Path, named: dict | None = None) -> None:
    """A fresh pair of servers per route: first request vs warm, side by side."""
    print("\ncold process (first request after a restart, then warm):")
    for route in routes:
        try:
            route = route.format(**(named or {}))
        except KeyError:
            # a store without that object (no story, no epic) has no such page
            continue
        # the keyed pages take no query string; `days` would be a 400
        route_params = (
            {} if route.startswith((
                "/api/ticket/", "/api/epic/", "/api/digest/ticket/",
                "/api/digest/epic/", "/api/sprint/", "/api/digest/sprint/",
            )) or route == "/api/pr-size"
            else params
        )
        with two_servers(ports, timeout, log_dir) as (python, rust):
            row = []
            for base in (python, rust):
                started = time.perf_counter()
                status, body = cold_fetch(base, route, route_params, timeout)
                first = (time.perf_counter() - started) * 1000.0
                warm = []
                for _ in range(3):
                    tick = time.perf_counter()
                    warm_status, warm_body = cold_fetch(
                        base, route, route_params, timeout)
                    warm.append((time.perf_counter() - tick) * 1000.0)
                    if warm_status != status or canon(warm_body) != canon(body):
                        warm.append(float("nan"))
                row.append((first, min(warm), status, body))
            (py_first, py_warm, py_status, py_body) = row[0]
            (rs_first, rs_warm, rs_status, rs_body) = row[1]
            # a POST body carries the run's own query id and timing
            same = py_status == rs_status and canon(drop_query(py_body)) == \
                canon(drop_query(rs_body))
            print(
                f"  {route:24} first  python {py_first:8.1f} ms  rust {rs_first:8.1f} ms"
                f"   warm  python {py_warm:6.1f} ms  rust {rs_warm:6.1f} ms"
                f"   bodies equal {same}"
            )


# --------------------------------------------------------------------------- #
# cache invalidation: touch both inputs, assert both rebuild, restore
# --------------------------------------------------------------------------- #
def _stamp(path: Path) -> tuple[int, int, int]:
    info = path.stat()
    return (info.st_atime_ns, info.st_mtime_ns, info.st_size)


@contextlib.contextmanager
def touched(paths: list[Path]) -> Iterator[dict]:
    """Change only each path's mtime; restore it (and the atime) on exit.

    Content is never written: a stamp both caches key on moves, which is all a
    rebuild needs. The exit checks that the timestamps and sizes are what they
    were, so a failed restore is an error, not a silent mutation.
    """
    before = {path: _stamp(path) for path in paths}
    sizes = {path: path.stat().st_size for path in paths}
    now = max(time.time_ns(), max(stamp[1] for stamp in before.values()) + 1)
    try:
        for path in paths:
            os.utime(path, ns=(before[path][0], now))
        yield before
    finally:
        for path in paths:
            atime, mtime, _size = before[path]
            os.utime(path, ns=(atime, mtime))
        for path in paths:
            after = _stamp(path)
            if (after[1] != before[path][1] or after[2] != before[path][2]
                    or path.stat().st_size != sizes[path]):
                raise RuntimeError(f"restore failed for {path}")


def invalidate_report(python: str, rust: str, store: Path, calendar: Path,
                      route: str, params: dict, timeout: float) -> bool:
    """Touch the store and the calendar (content untouched), assert a rebuild.

    Both sides key their caches on the files' stamps, so a new mtime must make
    each one re-open the court and still answer the identical body. The first
    post-touch request is timed against the next one: a rebuild is seconds, a
    cache hit is tens of milliseconds.
    """
    paths = [store, calendar]
    py_status, py_body = fetch(python, route, params, timeout)
    rs_status, rs_body = fetch(rust, route, params, timeout)
    print("\ncache invalidation (touch mtime of the store and the calendar):")
    print(f"  before: python {py_status} rust {rs_status}"
          f" bodies equal {canon(drop_clock(py_body)) == canon(drop_clock(rs_body))}")
    after: dict = {}
    with touched(paths):
        for label, base in (("python", python), ("rust", rust)):
            started = time.perf_counter()
            status, body = fetch(base, route, params, timeout)
            first = (time.perf_counter() - started) * 1000.0
            tick = time.perf_counter()
            warm_status, warm_body = fetch(base, route, params, timeout)
            warm = (time.perf_counter() - tick) * 1000.0
            after[label] = (status, body, first, warm, warm_status, warm_body)
    py = after["python"]
    rs = after["rust"]
    same_before_after = (
        py[0] == py_status and canon(drop_clock(py[1])) == canon(drop_clock(py_body))
        and rs[0] == rs_status and canon(drop_clock(rs[1])) == canon(drop_clock(rs_body))
    )
    same_sides = py[0] == rs[0] and \
        canon(drop_clock(py[1])) == canon(drop_clock(rs[1]))
    rebuilt = all(entry[2] > entry[3] * 2 for entry in (py, rs))
    stable = all(entry[4] == entry[0] and canon(drop_clock(entry[5])) ==
                 canon(drop_clock(entry[1])) for entry in (py, rs))
    print(f"  after touch: {route}"
          f"  python first {py[2]:8.1f} ms / warm {py[3]:6.1f} ms"
          f"  rust first {rs[2]:8.1f} ms / warm {rs[3]:6.1f} ms")
    print(f"  rebuilt (first > 2x warm) {rebuilt};"
          f" body unchanged {same_before_after}; sides equal {same_sides};"
          f" warm stable {stable}")
    print(f"  timestamps restored and verified by touched();"
          f" {len(paths)} file(s) unchanged in content")
    return rebuilt and same_before_after and same_sides and stable


# --------------------------------------------------------------------------- #
# the plugin bench: the end-to-end consumer, against both servers
# --------------------------------------------------------------------------- #
def bench_report(plugin: Path, python: str, rust: str, tenant: str | None,
                 epic: str | None, timeout: float) -> bool:
    """Run `node bench.mjs` against both servers and diff the tool answers."""
    print("\nplugin bench (deploy/opencode-plugin, the end-to-end consumer):")
    results: dict[str, dict] = {}
    with tempfile.TemporaryDirectory() as tmp:
        for label, base in (("python", python), ("rust", rust)):
            dump = Path(tmp) / f"bench-{label}.json"
            env = dict(os.environ)
            env.update({"MEGASPEED_URL": base, "MEGASPEED_BENCH_JSON": str(dump)})
            if tenant:
                env["MEGASPEED_TENANT"] = tenant
            if epic:
                env["MEGASPEED_EPIC"] = epic
            result = subprocess.run(
                ["node", "bench.mjs"], cwd=str(plugin), env=env,
                capture_output=True, text=True, timeout=timeout,
            )
            summary = [line for line in result.stdout.splitlines()
                       if line.startswith(("answered ", "calls ", "ticket ",
                                           "skipped "))]
            print(f"  {label}: exit {result.returncode}")
            for line in summary:
                print(f"    {line}")
            if result.returncode not in (0, 1) or not dump.exists():
                print(f"    blocked: {result.stderr.strip()[:400]}")
                return False
            results[label] = json.loads(dump.read_text())
    py = results["python"]
    rs = results["rust"]
    if py.get("ticket") != rs.get("ticket"):
        print(f"  FAIL ticket resolved differently: {py.get('ticket')} vs {rs.get('ticket')}")
        return False
    diffs = 0
    for left, right in zip(py.get("rows") or (), rs.get("rows") or ()):
        if left.get("tool") != right.get("tool") or left.get("n") != right.get("n"):
            print(f"  FAIL row order: {left.get('n')} {left.get('tool')}"
                  f" vs {right.get('n')} {right.get('tool')}")
            diffs += 1
            continue
        for key in ("ok", "semantic", "over", "gaps", "path", "answer"):
            if left.get(key) != right.get(key):
                print(f"  FAIL row {left.get('n')} {left.get('tool')} {key}:"
                      f" {left.get(key)!r} vs {right.get(key)!r}")
                diffs += 1
        body_diffs = leaves(drop_clock(left.get("body")), drop_clock(right.get("body")))
        for diff in body_diffs[:3]:
            print(f"  FAIL row {left.get('n')} {left.get('tool')} body {diff}")
        diffs += 1 if body_diffs else 0
    if len(py.get("rows") or ()) != len(rs.get("rows") or ()):
        print("  FAIL row count differs")
        diffs += 1
    print(f"  {len(py.get('rows') or ())} tool answers compared,"
          f" {diffs} difference(s), ticket {py.get('ticket')}")
    return diffs == 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--python", help="base URL, flag off")
    ap.add_argument("--rust", help="base URL, flag on")
    ap.add_argument("--days", default="1882,28")
    ap.add_argument("--repo", default=None)
    ap.add_argument("--person", default=None)
    ap.add_argument("--timeout", type=float, default=180.0)
    ap.add_argument("--max-diffs", type=int, default=5)
    ap.add_argument("--cold", action="store_true",
                    help="start both servers here and measure first-request vs warm")
    ap.add_argument("--cold-ports", default="8795,8796")
    ap.add_argument(
        "--cold-routes",
        default=(
            "/api/delivery,/api/query,/api/digest/sprints,/api/insights,"
            "/api/ticket/{ticket},/api/epic/{epic},"
            "/api/digest/flow,/api/digest/reviews,/api/digest/people,"
            "/api/digest/hygiene,/api/digest/worklog,/api/digest/what-next,"
            "/api/blocking,/api/queues,/api/aging,"
            "/api/digest/overview,/api/verdict,/api/pr-size,/api/forecast,"
            "/api/trend,/api/simulate,/api/sprint/{sprint},"
            "/api/digest/sprint/{sprint}"
        ),
    )
    ap.add_argument("--cold-params", default="days=1882")
    ap.add_argument("--query", action="store_true",
                    help="POST real query documents (built from the catalog)")
    ap.add_argument("--invalidate", action="store_true",
                    help="touch the store/calendar mtime, assert both rebuild")
    ap.add_argument("--store", default=os.environ.get("MEGASPEED_DB"),
                    help="store file for --invalidate (default $MEGASPEED_DB)")
    ap.add_argument("--calendar", default=os.environ.get("MEGASPEED_CALENDAR_CONFIG"),
                    help="calendar config for --invalidate "
                         "(default $MEGASPEED_CALENDAR_CONFIG)")
    ap.add_argument("--invalidate-route", default="/api/delivery")
    ap.add_argument("--bench", action="store_true",
                    help="run deploy/opencode-plugin/bench.mjs against both")
    ap.add_argument("--plugin", default=str(REPO_ROOT / "deploy" / "opencode-plugin"))
    args = ap.parse_args()

    windows = [int(value) for value in args.days.split(",") if value.strip()]
    cold_params = dict(
        pair.split("=", 1) for pair in args.cold_params.split(",") if pair
    )
    cold_params = {key: (int(value) if value.isdigit() else value)
                   for key, value in cold_params.items()}

    log_dir = Path(tempfile.mkdtemp(prefix="parity-sweep-"))
    ports = tuple(int(value) for value in args.cold_ports.split(","))
    stack = contextlib.ExitStack()
    started: tuple[str, str] | None = None
    if args.cold:
        routes = [route for route in args.cold_routes.split(",") if route]
        cold_base: dict = {}
        try:
            # The keyed cold routes need a real key, and discovery needs a
            # server: read it off one short-lived pair first.
            if any("{" in route for route in routes):
                with two_servers(ports, args.timeout, log_dir) as (python, _):
                    cold_base = discover(python, args.timeout)
            cold_report(routes, ports, cold_params, args.timeout, log_dir,
                        named=cold_base)
            # The cold report starts a pair per route; the matrix runs against
            # one pair that stays up.
            started = stack.enter_context(
                two_servers(ports, args.timeout, log_dir))
        except Exception as exc:  # noqa: BLE001 - the harness owns the failure
            print(f"cold mode failed: {exc}")
            stack.close()
            return 1
        print(f"  (server logs under {log_dir})")

    python = args.python or (started[0] if started else None)
    rust = args.rust or (started[1] if started else None)
    if not python or not rust:
        ap.error("--python and --rust are required unless --cold starts the servers")

    discovered = discover(python, args.timeout)
    matrix = list(cases(discovered, args.repo, args.person, windows))
    print(f"cases: {len(matrix)} (sprint={discovered.get('sprint')!r}, "
          f"epic={discovered.get('epic')!r})")

    failed = 0
    same = 0
    extras: list[str] = []
    for path, params in matrix:
        py_status, py_body = fetch(python, path, params, args.timeout)
        rs_status, rs_body = fetch(rust, path, params, args.timeout)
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

    if args.query:
        status, catalog = fetch(python, "/api/query/catalog", {}, args.timeout)
        if status != 200 or not isinstance(catalog, dict):
            print(f"FAIL query   catalog {status}; query cases skipped")
            failed += 1
        else:
            cat_matched, cat_broken = run_catalog_cases(
                python, rust, catalog, args.timeout, args.max_diffs,
            )
            same += cat_matched
            failed += cat_broken
            requests = catalog_requests(catalog)
            print(f"catalog projections: {len(requests)}"
                  f" (index, {sum(1 for r in requests if r.get('section') == 'metric')}"
                  f" metric, {sum(1 for r in requests if r.get('section') == 'entity')}"
                  f" entity, {sum(1 for r in requests if r.get('section') == 'values')}"
                  f" values) — {cat_matched} matched, {cat_broken} failed")
            matched, broken, shapes = run_query_cases(
                python, rust, catalog, args.person, args.timeout, args.max_diffs,
            )
            same += matched
            failed += broken
            print(f"query documents: {len(shapes)} ({', '.join(shapes)})"
                  f" — {matched} matched, {broken} failed")
            extras.append(f"{len(requests)} catalog projections")
            extras.append(f"{len(shapes)} query documents")

    if args.invalidate:
        if not args.store or not args.calendar:
            print("FAIL invalidation: --store and --calendar (or MEGASPEED_DB / "
                  "MEGASPEED_CALENDAR_CONFIG) are required")
            failed += 1
        else:
            ok = invalidate_report(
                python, rust, Path(args.store), Path(args.calendar),
                args.invalidate_route, {"days": 1882}, args.timeout,
            )
            if ok:
                same += 1
                extras.append("cache invalidation")
            else:
                failed += 1

    if args.bench:
        ok = bench_report(
            Path(args.plugin), python, rust,
            os.environ.get("MEGASPEED_TENANT"), discovered.get("epic"),
            args.timeout,
        )
        if ok:
            same += 1
            extras.append("plugin bench")
        else:
            failed += 1

    stack.close()
    suffix = f" + {', '.join(extras)}" if extras else ""
    print(f"\n{same} matched, {failed} failed, {len(matrix)} read cases{suffix}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
