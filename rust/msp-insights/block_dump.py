#!/usr/bin/env python3
"""Dump one rules/jira block's return value as JSON, for the semantic diff.

    .venv/bin/python rust/msp-insights/block_dump.py --store <p> --block point_churn
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# The reference is the code the service runs, so default to the service checkout
# and let --root override it. The worktree copy can lag behind main (the
# _drill_order fix is an example: the old key was not total).
SERVICE_ROOT = Path("/vokk/home/lauri/dev/megaspeed")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--store", required=True, type=Path)
    ap.add_argument("--tenant", default=None)
    ap.add_argument("--days", type=int, default=1882)
    ap.add_argument("--block", required=True)
    ap.add_argument("--level", default="team")
    ap.add_argument(
        "--metrics-file", default=None,
        help="a metrics JSON to run templates() over, instead of the store's own",
    )
    ap.add_argument("--root", default=str(SERVICE_ROOT))
    args = ap.parse_args()
    sys.path.insert(0, args.root)
    tenant = args.tenant or args.store.stem

    import duckdb

    import analysis.jira as jira_mod
    import analysis.rules as rules
    import server.app as srv

    con = duckdb.connect(str(args.store), read_only=True)
    bundle = srv._analysis_bundle(con, tenant, args.store)
    court = bundle.court
    window = rules.window_for(court, args.days, bundle.jira(con))
    data = bundle.jira(con)
    threads = bundle.threads(con)
    caps = rules.size_caps({"commits": None, "lines": None})
    sizes = bundle.sizes(con)
    blocks = {
        "point_churn": lambda: jira_mod.point_churn(court, data, window),
        "refinement_cost": lambda: jira_mod.refinement_cost(court, data, window),
        "carry_over": lambda: jira_mod.carry_over(court, data, window),
        "sprint_delivery": lambda: __import__(
            "server.rust_compute", fromlist=["x"]
        ).metrics(names=["sprint_delivery"], tenant=tenant, path=args.store,
                  window=window)["sprint_delivery"],
        "jira_conformance": lambda: jira_mod.conformance(court, data, window),
        "worklog_cross_check": lambda: jira_mod.worklog_cross_check(court, data, window),
        "waiting_time_decomposition": lambda: jira_mod.waiting_time_decomposition(
            court, data, window
        ),
        "stability": lambda: jira_mod.stability(court, data, window),
        "yield": lambda: jira_mod.first_pass_yield(court, data, window),
        "reviewer_responsiveness": lambda: rules.reviewer_responsiveness(court, window),
        "flow_efficiency": lambda: rules.flow_efficiency(court, window),
        "stale_prs": lambda: rules.stale_prs(court, window, jira_mod.done_keys(data)),
        "delivery_list": lambda: __import__(
            "analysis.ballcourt", fromlist=["x"]
        ).delivery_list(court, window, done_tickets=jira_mod.done_keys(data)),
        "comment_tax": lambda: rules.comment_tax(court, threads, window),
        "rework_loops": lambda: rules.rework_loops(court, window),
        "cycle_time": lambda: rules.cycle_time(court, window),
        "time_to_first_review": lambda: rules.time_to_first_review(court, window),
        "conformance": lambda: rules.conformance(court, window),
        "pr_size": lambda: rules.pr_size(court, window, sizes, caps=caps),
        "rebase_waste": lambda: rules.rebase_waste(court, window),
        "survival": lambda: rules.time_to_merge(court, window),
        "review_cost": lambda: rules.review_cost(court, window),
        "vacation_blocking": lambda: rules.vacation_blocking(court, window),
        "stacked_cascade": lambda: __import__(
            "analysis.stack", fromlist=["x"]
        ).metrics(court, window),
        "rework": lambda: jira_mod.rework(court, data),
        "jira": lambda: data.summary(),
        "templates": lambda: rules.templates(
            json.load(open(args.metrics_file)),
            args.level,
            json.load(open(args.metrics_file))["review_cost"]["hours_per_round"],
            court.bots,
            window=window,
        ),
        "insights": lambda: insights(),
        "sentinel_queue": lambda: rules.sentinel_queue(court, window),
        "sentinel_tail": lambda: rules.sentinel_tail(court, window),
        "aging": lambda: __import__(
            "server.rust_compute", fromlist=["x"]
        ).metrics(
            names=["aging"], tenant=tenant, path=args.store, window=window,
        )["aging"],
        "legend": lambda: __import__("analysis.ballcourt", fromlist=["x"]).person_legend(
            court, [story for story in data.stories] if data else None, window=window
        ),
    }
    def insights() -> dict:
        """rules.insights minus the envelope and the policy lab.

        The same chain the payload builds, in the same order: metrics ->
        templates -> rank -> attribute_at_stake -> cap_drill_down. The lab note
        is skipped (it needs the server's advice artefact); a request whose
        cross-check is unavailable attaches nothing, which is this case.
        """
        computed = rules.metrics(
            court, threads, window, sizes=sizes, jira=data, caps=caps
        )
        suggestions = rules.rank(
            rules.templates(
                computed, args.level,
                computed["review_cost"]["hours_per_round"], court.bots,
                window=window,
            )
        )
        at_stake = rules.attribute_at_stake(suggestions)
        return {
            "metrics": rules.cap_drill_down(computed, suggestions),
            "suggestions": suggestions,
            "at_stake": at_stake,
        }

    call = blocks.get(args.block)
    if call is None:
        print(f"unknown block {args.block}; known: {sorted(blocks)}", file=sys.stderr)
        return 2
    print(json.dumps(call(), sort_keys=False, default=str))
    con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
