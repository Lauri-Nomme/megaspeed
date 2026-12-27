#!/usr/bin/env python3
"""The surface sweep: one server, checked against a recorded baseline.

There is one analysis engine. This asks a running server the whole
parameterised surface and compares every answer with a baseline recorded from
another tree (``--record`` / ``--baseline``) — a regression gate across
commits, which is the only comparison that means anything once the Python path
is gone. Without a baseline each case is fetched twice and must be identical
(a determinism check).

    # record a baseline from the tree you trust
    .venv/bin/python tools/parity_sweep.py --server http://127.0.0.1:8781 \
        --query --record /tmp/baseline.json

    # check this tree against it
    .venv/bin/python tools/parity_sweep.py --server http://127.0.0.1:8782 \
        --query --baseline /tmp/baseline.json

A recorded answer is its **canonical digest**: the parsed body with the
request clock (and a query answer's own run fields) removed, serialised with
sorted keys and hashed with SHA-256. That is what makes a baseline small enough
to check in — the generated large store's `/api/insights` body alone is ~1 MB,
so 121 answers are ~12 MB verbatim and ~20 kB as digests. `--record-bodies`
keeps the verbatim bodies instead, which `--baseline` compares leaf by leaf;
use it on a scratch file when a digest mismatch needs diagnosing.

``--cold`` starts a server itself (one port) and measures each route's *first*
request after a restart against its warm time. ``--invalidate`` touches the
store's and the calendar's mtime and asserts the next request rebuilds and
still answers the identical body, then restores the timestamps. ``--query``
posts real query documents built from the server's own catalog. ``--bench``
runs the OpenCode plugin's bench against the server.

Exit code 0 only when every case matches. Failures print the route, the
parameters, and the first few leaf differences (or the answer's digest when the
baseline carries no bodies).
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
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

#: The morning brief ages the store against the wall clock (`server/what_next`
#: `_now()`), so its age reading and the caveat that repeats it move with the
#: hour. They are clock, not answer, and are dropped like `generated_at`; the
#: brief's own ranking is the store snapshot's and stays in the baseline.
AGE_CAVEAT = re.compile(r"^store snapshot is \d+ h old$")

#: The hygiene digest states the store snapshot's age in days against the wall
#: clock (`server.digest.hygiene`), so the KPI moves at midnight. It is clock,
#: not answer, and is dropped like the brief's age; the other KPIs stay.
AGE_KPI = "snapshot age"

#: The checked-in baseline is a digest per answer, not the bodies: the large
#: fixture's `/api/insights` body alone is ~1 MB, so 121 answers are 12 MB
#: verbatim and ~20 kB as canonical SHA-256. `--record-bodies` keeps the
#: verbatim form for debugging a mismatch (the comparison still works either
#: way; see `_compare`).
DIGEST = "sha256"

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
        # what-next's wall-clock reading (see AGE_CAVEAT); no other body has it
        if "snapshot_age_h" in body:
            body.pop("snapshot_age_h", None)
            body.pop("fresh", None)
            caveats = body.get("caveats")
            if isinstance(caveats, list):
                body["caveats"] = [
                    caveat for caveat in caveats
                    if not (isinstance(caveat, str) and AGE_CAVEAT.match(caveat))
                ]
        kpis = body.get("kpis")
        if isinstance(kpis, list):
            body["kpis"] = [
                kpi for kpi in kpis
                if not (isinstance(kpi, dict) and kpi.get("label") == AGE_KPI)
            ]
    return body


def drop_query(body: Any) -> Any:
    if isinstance(body, dict):
        body = {key: value for key, value in body.items()
                if key not in QUERY_VOLATILE}
    return drop_clock(body)


def normalise(body: Any, *, query: bool) -> Any:
    """The answer a baseline may compare: run fields and the clock removed."""
    return drop_query(body) if query else drop_clock(body)


def snapshot(status: int, body: Any, *, query: bool,
             bodies: bool = False) -> dict:
    """One baseline entry: status + the canonical answer's digest.

    The digest (not the body) is what a checked-in baseline carries: the
    surface's answers total ~12 MB verbatim. ``bodies=True`` keeps the body too
    (``--record-bodies``) so a failure can still print leaf differences.
    """
    normal = normalise(body, query=query)
    text = canon(normal)
    entry = {
        "status": status,
        DIGEST: hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "bytes": len(text.encode("utf-8")),
    }
    if bodies:
        entry["body"] = normal
    return entry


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
            "aggregate rounds",
            {
                "shape": "aggregate",
                "metrics": [{"name": "rounds", "aggs": ["count", "p50"]}],
                "window": {"days": 1882},
            },
        ))
    if "first_review" in metrics:
        documents.append((
            "aggregate first_review",
            {
                "shape": "aggregate",
                "metrics": [{"name": "first_review", "aggs": ["count", "p50"]}],
                "window": {"days": 1882},
            },
        ))
    if "story_count" in metrics:
        documents.append((
            "aggregate story_count by person",
            {
                "shape": "aggregate",
                "metrics": [{"name": "story_count", "aggs": ["count"]}],
                "window": {"days": 1882},
                "group_by": [{"dim": "person"}],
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


def run_catalog_cases(base: str, catalog: dict, timeout: float,
                      max_diffs: int, record: dict | None = None,
                      baseline: dict | None = None,
                      bodies: bool = False) -> tuple[int, int]:
    """Check each catalog projection against the baseline (or itself)."""
    matched = 0
    failed = 0
    for params in catalog_requests(catalog):
        status, body = fetch(base, "/api/query/catalog", params, timeout)
        label = f"/api/query/catalog {params}"
        if record is not None:
            record[label] = snapshot(status, body, query=False, bodies=bodies)
            matched += 1
            continue
        want = (baseline or {}).get(label)
        if want is None:
            # no baseline: the same request twice is the determinism check
            status2, body2 = fetch(base, "/api/query/catalog", params, timeout)
            want = {"status": status2, "body": body2}
        if status != want["status"]:
            print(f"FAIL status  {label}: {status} vs {want['status']}")
            failed += 1
            continue
        diffs = _compare(label, {"status": status, "body": body}, want,
                         query=False, max_diffs=max_diffs)
        if diffs:
            print(f"FAIL body    {label}: {len(diffs)} differences")
            for diff in diffs[:max_diffs]:
                print(f"             {diff}")
            failed += 1
        else:
            matched += 1
    return matched, failed
def run_query_cases(base: str, catalog: dict, person: str | None,
                    timeout: float, max_diffs: int,
                    record: dict | None = None,
                    baseline: dict | None = None,
                    bodies: bool = False) -> tuple[int, int, list[str]]:
    """POST each real document and check it against the baseline (or itself)."""
    matched = 0
    failed = 0
    shapes: list[str] = []
    for name, document in query_documents(catalog, person):
        status, body = post_json(base, "/api/query", {}, document, timeout)
        label = f"/api/query {name}"
        shapes.append(f"{document['shape']}:{name}")
        if record is not None:
            record[label] = snapshot(status, body, query=True, bodies=bodies)
            matched += 1
            continue
        want = (baseline or {}).get(label)
        if want is None:
            status2, body2 = post_json(base, "/api/query", {}, document, timeout)
            want = {"status": status2, "body": body2}
        if status != want["status"]:
            print(f"FAIL status  {label}: {status} vs {want['status']}")
            failed += 1
            continue
        diffs = _compare(label, {"status": status, "body": body}, want,
                         query=True, max_diffs=max_diffs)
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
def one_server(port: int, timeout: float, log_dir: Path):
    """Start one server ourselves and stop it on exit.

    There is no second implementation to start: the flag that once selected
    the Python path is gone, so a "pair" would be two copies of the same
    engine. Cross-commit equality comes from ``--record``/``--baseline``.
    """
    log = (log_dir / f"server-{port}.log").open("w")
    process = subprocess.Popen(
        [sys.executable, "-m", "server", "--port", str(port)],
        cwd=str(REPO_ROOT), env=dict(os.environ),
        stdout=log, stderr=subprocess.STDOUT,
    )
    try:
        deadline = time.monotonic() + timeout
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
        yield f"http://127.0.0.1:{port}"
    finally:
        process.terminate()
        try:
            process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            process.kill()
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


def cold_report(routes: list[str], port: int, params: dict,
                timeout: float, log_dir: Path, named: dict | None = None) -> None:
    """A fresh server per route: the first request vs warm, and they agree."""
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
        # a POST answer carries its own query id and timings
        normalise = drop_query if route in COLD_DOCUMENTS else drop_clock
        with one_server(port, timeout, log_dir) as base:
            started = time.perf_counter()
            status, body = cold_fetch(base, route, route_params, timeout)
            first = (time.perf_counter() - started) * 1000.0
            warm = []
            stable = True
            for _ in range(3):
                tick = time.perf_counter()
                warm_status, warm_body = cold_fetch(base, route, route_params, timeout)
                warm.append((time.perf_counter() - tick) * 1000.0)
                if warm_status != status or \
                        canon(normalise(warm_body)) != canon(normalise(body)):
                    stable = False
            print(
                f"  {route:24} first {first:8.1f} ms   warm {min(warm):6.1f} ms"
                f"   cold == warm {stable}"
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


def invalidate_report(base: str, store: Path, calendar: Path,
                      route: str, params: dict, timeout: float) -> bool:
    """Touch the store and the calendar (content untouched), assert a rebuild.

    The cache is keyed on the files' stamps, so a new mtime must make the
    server re-open the court and answer the identical body. The first
    post-touch request is timed against the next one: a rebuild is seconds, a
    cache hit is tens of milliseconds.
    """
    paths = [store, calendar]
    status, body = fetch(base, route, params, timeout)
    print("\ncache invalidation (touch mtime of the store and the calendar):")
    print(f"  before: {status}")
    after: dict = {}
    with touched(paths):
        started = time.perf_counter()
        after_status, after_body = fetch(base, route, params, timeout)
        first = (time.perf_counter() - started) * 1000.0
        tick = time.perf_counter()
        warm_status, warm_body = fetch(base, route, params, timeout)
        warm = (time.perf_counter() - tick) * 1000.0
    unchanged = (
        after_status == status
        and canon(drop_clock(after_body)) == canon(drop_clock(body))
    )
    rebuilt = first > warm * 2
    stable = warm_status == after_status and \
        canon(drop_clock(warm_body)) == canon(drop_clock(after_body))
    print(f"  after touch: {route}  first {first:8.1f} ms / warm {warm:6.1f} ms")
    print(f"  rebuilt (first > 2x warm) {rebuilt}; body unchanged {unchanged};"
          f" warm stable {stable}")
    print(f"  timestamps restored and verified by touched();"
          f" {len(paths)} file(s) unchanged in content")
    return rebuilt and unchanged and stable
# --------------------------------------------------------------------------- #
# the plugin bench: the end-to-end consumer, against both servers
# --------------------------------------------------------------------------- #
def bench_report(plugin: Path, base: str, tenant: str | None,
                 epic: str | None, timeout: float) -> bool:
    """Run `node bench.mjs` against the server (a smoke test, not a diff)."""
    print("\nplugin bench (deploy/opencode-plugin, the end-to-end consumer):")
    with tempfile.TemporaryDirectory() as tmp:
        dump = Path(tmp) / "bench.json"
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
                   if line.startswith(("answered ", "calls ", "ticket ", "skipped "))]
        print(f"  exit {result.returncode}")
        for line in summary:
            print(f"    {line}")
        if result.returncode not in (0, 1) or not dump.exists():
            print(f"  blocked: {result.stderr.strip()[:400]}")
            return False
        payload = json.loads(dump.read_text())
        print(f"  {len(payload.get('rows') or ())} tool answers,"
              f" ticket {payload.get('ticket')}")
        return all(row.get("ok") for row in payload.get("rows") or ())
def _compare(label: str, got: dict, want: dict, *, query: bool,
             max_diffs: int) -> list[str]:
    """The differences between one answer and its baseline.

    A baseline entry is either a digest (the checked-in form) or a full body
    (`--record-bodies`). A digest proves equality without carrying ~12 MB; a
    body lets the failure name the changed leaf. Both compare after the same
    normalisation, so a digest baseline and a body baseline agree.
    """
    if got["status"] != want["status"]:
        return [f"status {got['status']} vs {want['status']}"]
    if "body" in want:
        return leaves(normalise(got["body"], query=query),
                      normalise(want["body"], query=query))
    live = snapshot(got["status"], got["body"], query=query)
    if live[DIGEST] != want.get(DIGEST):
        return [f"sha256 {live[DIGEST]} vs {want.get(DIGEST)}",
                f"bytes {live['bytes']} vs {want.get('bytes')}"]
    return []


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--server", help="base URL of a running server")
    ap.add_argument("--days", default="1882,28")
    ap.add_argument("--repo", default=None)
    ap.add_argument("--person", default=None)
    ap.add_argument("--timeout", type=float, default=180.0)
    ap.add_argument("--max-diffs", type=int, default=5)
    ap.add_argument("--record", default=None,
                    help="write every answer to this JSON file (a baseline)")
    ap.add_argument("--record-bodies", action="store_true",
                    help="with --record, keep each answer body verbatim instead"
                         " of the canonical digest (large; for debugging)")
    ap.add_argument("--baseline", default=None,
                    help="compare every answer with a --record file")
    ap.add_argument("--cold", action="store_true",
                    help="start a server here and measure first-request vs warm")
    ap.add_argument("--cold-port", default="8795")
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
                    help="touch the store/calendar mtime, assert a rebuild")
    ap.add_argument("--store", default=os.environ.get("MEGASPEED_DB"),
                    help="store file for --invalidate (default $MEGASPEED_DB)")
    ap.add_argument("--calendar", default=os.environ.get("MEGASPEED_CALENDAR_CONFIG"),
                    help="calendar config for --invalidate "
                         "(default $MEGASPEED_CALENDAR_CONFIG)")
    ap.add_argument("--invalidate-route", default="/api/delivery")
    ap.add_argument("--bench", action="store_true",
                    help="run deploy/opencode-plugin/bench.mjs against the server")
    ap.add_argument("--plugin", default=str(REPO_ROOT / "deploy" / "opencode-plugin"))
    args = ap.parse_args()

    if args.record and args.baseline:
        ap.error("--record writes a baseline; --baseline reads one")

    windows = [int(value) for value in args.days.split(",") if value.strip()]
    cold_params = dict(
        pair.split("=", 1) for pair in args.cold_params.split(",") if pair
    )
    cold_params = {key: (int(value) if value.isdigit() else value)
                   for key, value in cold_params.items()}

    log_dir = Path(tempfile.mkdtemp(prefix="parity-sweep-"))
    port = int(args.cold_port)
    stack = contextlib.ExitStack()
    started: str | None = None
    if args.cold:
        routes = [route for route in args.cold_routes.split(",") if route]
        cold_base: dict = {}
        try:
            if any("{" in route for route in routes):
                with one_server(port, args.timeout, log_dir) as base:
                    cold_base = discover(base, args.timeout)
            cold_report(routes, port, cold_params, args.timeout, log_dir,
                        named=cold_base)
            started = stack.enter_context(one_server(port, args.timeout, log_dir))
        except Exception as exc:  # noqa: BLE001 - the harness owns the failure
            print(f"cold mode failed: {exc}")
            stack.close()
            return 1
        print(f"  (server logs under {log_dir})")

    base = args.server or started
    if not base:
        ap.error("--server, or --cold to start one here")

    record: dict | None = {} if args.record else None
    baseline: dict | None = None
    if args.baseline:
        baseline = json.loads(Path(args.baseline).read_text(encoding="utf-8"))

    def check(label: str, got: dict, *, query: bool, refetch) -> bool:
        if record is not None:
            record[label] = snapshot(
                got["status"], got["body"], query=query,
                bodies=args.record_bodies)
            return True
        want = (baseline or {}).get(label)
        if want is None:
            # no baseline for this case: the same request twice is the
            # determinism check (same engine, same store, same env)
            want = refetch()
        diffs = _compare(label, got, want, query=query, max_diffs=args.max_diffs)
        if diffs:
            print(f"FAIL {label}: {len(diffs)} difference(s)")
            for diff in diffs[: args.max_diffs]:
                print(f"             {diff}")
            return False
        return True

    discovered = discover(base, args.timeout)
    matrix = list(cases(discovered, args.repo, args.person, windows))
    print(f"cases: {len(matrix)} (sprint={discovered.get('sprint')!r}, "
          f"epic={discovered.get('epic')!r})")

    failed = 0
    same = 0
    extras: list[str] = []
    for path, params in matrix:
        label = f"{path} {params}" if params else path
        status, body = fetch(base, path, params, args.timeout)
        if check(label, {"status": status, "body": body}, query=False,
                 refetch=lambda p=path, q=params: dict(zip(
                     ("status", "body"), fetch(base, p, q, args.timeout)))):
            same += 1
        else:
            failed += 1

    if args.query:
        status, catalog = fetch(base, "/api/query/catalog", {}, args.timeout)
        if status != 200 or not isinstance(catalog, dict):
            print(f"FAIL query   catalog {status}; query cases skipped")
            failed += 1
        else:
            cat_matched, cat_broken = run_catalog_cases(
                base, catalog, args.timeout, args.max_diffs,
                record=record, baseline=baseline,
                bodies=args.record_bodies)
            same += cat_matched
            failed += cat_broken
            requests = catalog_requests(catalog)
            print(f"catalog projections: {len(requests)}"
                  f" (index, {sum(1 for r in requests if r.get('section') == 'metric')}"
                  f" metric, {sum(1 for r in requests if r.get('section') == 'entity')}"
                  f" entity, {sum(1 for r in requests if r.get('section') == 'values')}"
                  f" values) — {cat_matched} matched, {cat_broken} failed")
            matched, broken, shapes = run_query_cases(
                base, catalog, args.person, args.timeout, args.max_diffs,
                record=record, baseline=baseline,
                bodies=args.record_bodies)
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
                base, Path(args.store), Path(args.calendar),
                args.invalidate_route, {"days": 1882}, args.timeout,
            )
            if ok:
                same += 1
                extras.append("cache invalidation")
            else:
                failed += 1

    if args.bench:
        ok = bench_report(
            Path(args.plugin), base,
            os.environ.get("MEGASPEED_TENANT"), discovered.get("epic"),
            args.timeout,
        )
        if ok:
            same += 1
            extras.append("plugin bench")
        else:
            failed += 1

    stack.close()
    if record is not None:
        Path(args.record).write_text(
            json.dumps(record, indent=1, sort_keys=True, default=str),
            encoding="utf-8")
        print(f"\nrecorded {len(record)} answers to {args.record}")
    suffix = f" + {', '.join(extras)}" if extras else ""
    kind = "recorded" if record is not None else (
        "matched the baseline" if baseline else "matched itself (determinism)")
    print(f"\n{same} {kind}, {failed} failed, {len(matrix)} read cases{suffix}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
