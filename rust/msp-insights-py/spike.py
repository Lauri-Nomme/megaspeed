#!/usr/bin/env python3
"""The PyO3 seam spike: column views vs the Python views, values and time.

The extension owns one loaded court; the views below read only flat columns.
The same numbers are computed by the reference Python functions on the same
store and window. Everything is timed on this process.

Run with the built extension on the path, or point at it explicitly:

    MSP_INSIGHTS_SO=.../libmsp_insights.so python spike.py

Paths can be overridden with MSP_STORE / MSP_TENANT / MSP_DAYS / MSP_REFERENCE.
"""

import importlib.util
import os
import sys
import time
from collections import defaultdict
from pathlib import Path

REFERENCE = Path(os.environ.get("MSP_REFERENCE", "/vokk/home/lauri/dev/megaspeed"))
STORE = os.environ.get(
    "MSP_STORE", "/vokk/personal/work/megaspeed/demo-tlla.duckdb"
)
TENANT = os.environ.get("MSP_TENANT", "demo-tlla")
DAYS = float(os.environ.get("MSP_DAYS", "1882"))

sys.path.insert(0, str(REFERENCE))
import duckdb  # noqa: E402
from analysis import ballcourt, calendar as workcal, rules  # noqa: E402


def load_extension():
    path = os.environ.get("MSP_INSIGHTS_SO")
    if path:
        spec = importlib.util.spec_from_file_location("msp_insights", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    import msp_insights

    return msp_insights


def best(fn, repeat=3):
    """Return (best seconds, result), running the function `repeat` times."""
    times = []
    result = None
    for _ in range(repeat):
        started = time.perf_counter()
        result = fn()
        times.append(time.perf_counter() - started)
    return min(times), result


def median_of(values, digits):
    ordered = sorted(values)
    if not ordered:
        return None
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return round(ordered[middle], digits)
    return round((ordered[middle - 1] + ordered[middle]) / 2.0, digits)


def cycle_view(prs):
    """The cycle-time median from PR columns: merged cohort PRs only."""
    values = [
        hours
        for hours, state in zip(prs["closed_hours"], prs["state"])
        if state == "merged" and hours is not None
    ]
    return {"n": len(values), "median_hours": median_of(values, 2)}


def flow_view(prs, intervals):
    """The flow-efficiency numbers from interval columns + the PR touch credit.

    active and elapsed are summed from the interval rows (the PR's intervals,
    in court order); the point-in-time touch credit cannot come from interval
    durations, so it is a PR column (0.5 h per credited touch, the same rule).
    """
    active = defaultdict(float)
    for index, phase, hours in zip(
        intervals["pr"], intervals["phase"], intervals["hours"]
    ):
        if phase in ("active", "rebasing"):
            active[index] += hours
    efficiencies = []
    elapsed_total = 0.0
    working_total = 0.0
    for index, elapsed in enumerate(prs["elapsed_hours"]):
        work = active.get(index, 0.0)
        working = work + prs["touch_hours"][index]
        if working > elapsed:
            working = elapsed
        elapsed_total += elapsed
        working_total += working
        if elapsed > 0.0:
            efficiencies.append(round(working / elapsed, 4))
    return {
        "n": len(efficiencies),
        "median_efficiency": median_of(efficiencies, 4),
        "aggregate_efficiency": (
            round(working_total / elapsed_total, 4) if elapsed_total > 0.0 else None
        ),
    }


def columns_size(columns):
    """Python-object footprint of the returned columns."""
    total = 0
    for column in columns.values():
        total += sys.getsizeof(column)
        for value in column:
            total += sys.getsizeof(value)
    return total


def main():
    msp = load_extension()

    print(f"store    {STORE}")
    print(f"tenant   {TENANT}   days {DAYS:g}")
    print()

    # -- Rust: one court, opened once -------------------------------------- #
    open_seconds, handle = best(lambda: msp.open(STORE, TENANT), repeat=1)
    print(f"extension open                 {open_seconds:8.3f} s  "
          f"prs {handle.prs} intervals {handle.intervals}")

    pr_seconds, prs = best(lambda: handle.pr_rows(DAYS))
    iv_seconds, intervals = best(lambda: handle.interval_rows(DAYS))
    # the batched call is the live surface: the single-block `metric()` is gone
    # (docs/port-review.md §6.7), and one substrate builds both blocks
    metric_seconds, metric_blocks = best(
        lambda: handle.metrics(["flow_efficiency", "cycle_time"], None, DAYS)
    )
    flow_metric_seconds = cycle_metric_seconds = metric_seconds
    flow_metric = metric_blocks["flow_efficiency"]
    cycle_metric = metric_blocks["cycle_time"]

    print(f"pr_rows                        {pr_seconds:8.4f} s  "
          f"{len(prs['object_id'])} rows x {len(prs)} columns")
    print(f"interval_rows                  {iv_seconds:8.4f} s  "
          f"{len(intervals['pr'])} rows x {len(intervals)} columns")
    print(f"metric(flow_efficiency)        {flow_metric_seconds:8.4f} s")
    print(f"metric(cycle_time)             {cycle_metric_seconds:8.4f} s")

    pr_bytes = columns_size(prs)
    iv_bytes = columns_size(intervals)
    print(f"pr_rows returned footprint     {pr_bytes / 1e6:8.2f} MB "
          f"({pr_bytes / max(1, len(prs['object_id'])):.0f} B/row)")
    print(f"interval_rows footprint        {iv_bytes / 1e6:8.2f} MB "
          f"({iv_bytes / max(1, len(intervals['pr'])):.0f} B/row)")

    # -- boundary: one call and one row ------------------------------------ #
    started = time.perf_counter()
    for _ in range(200_000):
        handle.prs
    per_call = (time.perf_counter() - started) / 200_000
    print(f"PyO3 attribute call            {per_call * 1e9:8.0f} ns")
    print(f"pr_rows per 1,000 rows         {pr_seconds / max(1, len(prs['object_id'])) * 1000 * 1e3:8.2f} ms")
    print(f"interval_rows per 1,000 rows   {iv_seconds / max(1, len(intervals['pr'])) * 1000 * 1e3:8.2f} ms")
    print()

    # -- the column views --------------------------------------------------- #
    column_cycle_seconds, column_cycle = best(lambda: cycle_view(prs))
    column_flow_seconds, column_flow = best(lambda: flow_view(prs, intervals))
    print(f"column cycle view              {column_cycle_seconds * 1e3:8.2f} ms  "
          f"n {column_cycle['n']} median {column_cycle['median_hours']}")
    print(f"column flow view               {column_flow_seconds * 1e3:8.2f} ms  "
          f"n {column_flow['n']} aggregate {column_flow['aggregate_efficiency']} "
          f"median {column_flow['median_efficiency']}")
    print()

    # -- Python: the bundle and the same views ------------------------------ #
    config = REFERENCE / "config" / "calendar.default.yaml"
    calendar_seconds, calendar = best(
        lambda: workcal.load(
            tenant=TENANT,
            tenants_dir=Path(STORE).parent,
            config_path=config,
        )
    )
    con = duckdb.connect(STORE, read_only=True)
    bundle_seconds, court = best(lambda: ballcourt.load(con, calendar=calendar), repeat=1)
    print(f"python calendar load           {calendar_seconds:8.4f} s")
    print(f"python bundle load             {bundle_seconds:8.3f} s  "
          f"prs {len(court.prs)} intervals {len(court.intervals)}")

    window = rules.window_for(court, DAYS)
    py_cycle_seconds, py_cycle = best(lambda: rules.cycle_time(court, window))
    py_flow_seconds, py_flow = best(lambda: rules.flow_efficiency(court, window))
    print(f"python cycle_time              {py_cycle_seconds * 1e3:8.2f} ms  "
          f"n {py_cycle['n']} median {py_cycle['median_hours']}")
    print(f"python flow_efficiency         {py_flow_seconds * 1e3:8.2f} ms  "
          f"n {py_flow['n']} aggregate {py_flow['aggregate_efficiency']} "
          f"median {py_flow['median_efficiency']}")

    def shared_views():
        pass_ = rules._CourtPass(court, window)
        return (
            rules.cycle_time(court, window, shared=pass_),
            rules.flow_efficiency(court, window, shared=pass_),
        )

    py_shared_seconds, (py_shared_cycle, py_shared_flow) = best(shared_views)
    print(f"python shared pass (both)      {py_shared_seconds * 1e3:8.2f} ms  "
          f"cycle {py_shared_cycle['median_hours']} "
          f"flow {py_shared_flow['aggregate_efficiency']}")
    print()

    # -- the GIL: a Python thread must run while the extension is busy ----- #
    import threading

    ticks = [0]
    stop = threading.Event()

    def spin():
        while not stop.is_set():
            ticks[0] += 1
            time.sleep(0.0001)

    thread = threading.Thread(target=spin)
    thread.start()
    time.sleep(0.05)
    ticks[0] = 0
    second_open_seconds, second = best(lambda: msp.open(STORE, TENANT), repeat=1)
    stop.set()
    thread.join()
    print(f"second open (no global cache)  {second_open_seconds:8.3f} s  "
          f"python thread ticks during it {ticks[0]}")
    del second
    print()

    # -- equality ----------------------------------------------------------- #
    checks = [
        ("cycle n", column_cycle["n"], py_cycle["n"]),
        ("cycle median", column_cycle["median_hours"], py_cycle["median_hours"]),
        ("flow n", column_flow["n"], py_flow["n"]),
        ("flow aggregate", column_flow["aggregate_efficiency"], py_flow["aggregate_efficiency"]),
        ("flow median", column_flow["median_efficiency"], py_flow["median_efficiency"]),
        ("rust metric flow n", flow_metric["n"], py_flow["n"]),
        ("rust metric flow aggregate", flow_metric["aggregate_efficiency"], py_flow["aggregate_efficiency"]),
        ("rust metric flow median", flow_metric["median_efficiency"], py_flow["median_efficiency"]),
        ("rust metric cycle n", cycle_metric["n"], py_cycle["n"]),
        ("rust metric cycle median", cycle_metric["median_hours"], py_cycle["median_hours"]),
        ("rust metric cycle p85", cycle_metric["p85_hours"], py_cycle["p85_hours"]),
        ("rust metric cycle p90", cycle_metric["p90_hours"], py_cycle["p90_hours"]),
    ]
    failed = 0
    for name, got, want in checks:
        same = got == want
        failed += 0 if same else 1
        print(f"  {'OK  ' if same else 'FAIL'} {name:28} {got!r} vs {want!r}")

    # -- the body from the same handle ------------------------------------- #
    insights_seconds, body = best(lambda: handle.insights(DAYS, level="team"), repeat=1)
    body_cycle = body["metrics"]["cycle_time"]
    body_flow = body["metrics"]["flow_efficiency"]
    print(f"insights body                  {insights_seconds:8.3f} s  "
          f"keys {len(body)}")
    body_checks = [
        ("body cycle median", body_cycle["median_hours"], py_cycle["median_hours"]),
        ("body flow aggregate", body_flow["aggregate_efficiency"], py_flow["aggregate_efficiency"]),
        ("body flow median", body_flow["median_efficiency"], py_flow["median_efficiency"]),
    ]
    for name, got, want in body_checks:
        same = got == want
        failed += 0 if same else 1
        print(f"  {'OK  ' if same else 'FAIL'} {name:28} {got!r} vs {want!r}")

    print()
    print(f"values: {'EQUAL' if failed == 0 else f'{failed} DIFFERENT'}")
    print(f"open:   extension {open_seconds:.3f} s vs python bundle {bundle_seconds:.3f} s")
    print(f"views:  column {(column_cycle_seconds + column_flow_seconds) * 1e3:.2f} ms vs "
          f"python {(py_cycle_seconds + py_flow_seconds) * 1e3:.2f} ms")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
