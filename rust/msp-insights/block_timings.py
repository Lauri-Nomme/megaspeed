#!/usr/bin/env python3
"""Time each rules block on its own, over the real store.

The payload's cost is the sum of these calls, so the ranking that matters is
this one, measured three times per block and reported as a median.

    .venv/bin/python rust/msp-insights/block_timings.py --store <path> --runs 3
"""
from __future__ import annotations

import argparse
import statistics
import sys
import time
from pathlib import Path

SERVICE_ROOT = Path("/vokk/home/lauri/dev/megaspeed")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--store", required=True, type=Path)
    ap.add_argument("--tenant", default=None)
    ap.add_argument("--days", type=int, default=1882)
    ap.add_argument("--level", default="team")
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--root", default=str(SERVICE_ROOT))
    args = ap.parse_args()
    sys.path.insert(0, args.root)
    tenant = args.tenant or args.store.stem

    import duckdb

    import analysis.jira as jira_mod
    import analysis.rules as rules
    import analysis.stack as stack_mod
    import server.app as srv

    con = duckdb.connect(str(args.store), read_only=True)
    bundle = srv._analysis_bundle(con, tenant, args.store)
    jira = bundle.jira(con)
    threads = bundle.threads(con)
    bots = bundle.bots(con)
    sizes = bundle.sizes(con)
    court = bundle.court
    window = rules.window_for(court, args.days, jira)
    caps = rules.size_caps({"commits": None, "lines": None})
    cross = srv._advice_payload(con, tenant, args.store, court, jira, window, None)
    aging = srv._rule_thresholds(tenant, args.store, window, None, "auto")
    done = jira_mod.done_keys(jira)

    blocks = {
        "time_to_first_review": lambda: rules.time_to_first_review(court, window),
        "cycle_time": lambda: rules.cycle_time(court, window),
        "flow_efficiency": lambda: rules.flow_efficiency(court, window),
        "survival": lambda: rules.time_to_merge(court, window),
        "reviewer_responsiveness": lambda: rules.reviewer_responsiveness(court, window),
        "rework_loops": lambda: rules.rework_loops(court, window),
        "rebase_waste": lambda: rules.rebase_waste(court, window),
        "comment_tax": lambda: rules.comment_tax(court, threads, window),
        "conformance": lambda: rules.conformance(court, window),
        "sentinel_queue": lambda: rules.sentinel_queue(court, window),
        "sentinel_tail": lambda: rules.sentinel_tail(
            court, window, threshold=aging.get("sentinel_tail")
        ),
        "stale_prs": lambda: rules.stale_prs(
            court, window, done, threshold=aging.get("stale_prs")
        ),
        "pr_size": lambda: rules.pr_size(court, window, sizes, caps=caps),
        "vacation_blocking": lambda: rules.vacation_blocking(court, window),
        "stacked_cascade": lambda: stack_mod.metrics(court, window),
        "review_cost": lambda: rules.review_cost(court, window),
        "yield": lambda: jira_mod.first_pass_yield(
            court, jira, window, implied=(cross or {}).get("implied_yield")
        ),
        "stability": lambda: jira_mod.stability(court, jira, window),
        "waiting_time_decomposition": lambda: jira_mod.waiting_time_decomposition(
            court, jira, window
        ),
        "sprint_delivery": lambda: __import__(
            "server.rust_compute", fromlist=["x"]
        ).metrics(names=["sprint_delivery"], tenant=tenant, path=args.store,
                  window=window)["sprint_delivery"],
        "carry_over": lambda: jira_mod.carry_over(court, jira, window),
        "point_churn": lambda: jira_mod.point_churn(court, jira, window),
        "worklog_cross_check": lambda: jira_mod.worklog_cross_check(court, jira, window),
        "jira_conformance": lambda: jira_mod.conformance(court, jira, window),
        "refinement_cost": lambda: jira_mod.refinement_cost(court, jira, window),
        "jira_metrics_total": lambda: jira_mod.metrics(court, jira, window),
        "metrics_total": lambda: rules.metrics(
            court, threads, window, sizes=sizes, jira=jira, caps=caps,
            implied=(cross or {}).get("implied_yield"), aging=aging,
        ),
    }

    timings: list[tuple[str, float]] = []
    for name, call in blocks.items():
        samples: list[float] = []
        for _ in range(max(1, args.runs)):
            started = time.perf_counter()
            call()
            samples.append(time.perf_counter() - started)
        timings.append((name, statistics.median(samples)))

    timings.sort(key=lambda item: -item[1])
    print(f"{'block':28s} {'median s':>10s}   runs")
    for name, seconds in timings:
        print(f"{name:28s} {seconds:10.4f}   {args.runs}")
    con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
