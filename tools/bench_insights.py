#!/usr/bin/env python3
"""Time one /api/insights payload, cold and warm, against a real store (prd/73).

The number that matters is the *cold* one: a fresh process answering its first
request. Run it from the repo root with the repo interpreter:

    .venv/bin/python tools/bench_insights.py --store <path> --days 1882 [--repeat 3]

It builds the payload through the same function the route calls, so no HTTP
server, no JSON encoding and no gzip are in the way: this is compute. Compare
two builds by running the same command on each; the output is stable text so a
diff shows the change.

```
cold      _analysis_bundle      1.26
cold      bundle.jira           0.28
...
cold total                     3.26
warm total                     1.27  (median of 2)
```
"""
from __future__ import annotations

import argparse
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import duckdb  # noqa: E402

import analysis.rules as insights_rules  # noqa: E402
import server.app as srv  # noqa: E402


def phases(con, tenant: str, store: Path, days: int, level: str) -> dict:
    """Every phase of the route, timed separately, in the order it runs."""
    out: dict[str, float] = {}

    def timed(name: str, fn):
        start = time.perf_counter()
        value = fn()
        out[name] = time.perf_counter() - start
        return value

    caps = insights_rules.size_caps({"commits": None, "lines": None})
    bundle = timed("_analysis_bundle", lambda: srv._analysis_bundle(con, tenant, store))
    jira = timed("bundle.jira", lambda: bundle.jira(con))
    threads = timed("bundle.threads", lambda: bundle.threads(con))
    bots = timed("bundle.bots", lambda: bundle.bots(con))
    sizes = timed("bundle.sizes", lambda: bundle.sizes(con))
    window = timed("window_for", lambda: insights_rules.window_for(bundle.court, days, jira))
    cross = timed(
        "advice",
        lambda: srv._advice_payload(con, tenant, store, bundle.court, jira, window, None),
    )
    aging = timed(
        "aging",
        lambda: srv._aging_thresholds(
            tenant, store, bundle.court, jira, window, None, "auto"
        ),
    )
    payload = timed(
        "rules.insights",
        lambda: insights_rules.insights(
            bundle.court, threads, window, level=level, bots=bots, sizes=sizes,
            jira=jira, caps=caps, policy_lab=cross,
            implied=(cross or {}).get("implied_yield"), aging=aging,
        ),
    )
    timed(
        "legend",
        lambda: srv.analyse.person_legend(
            bundle.court, jira.stories if jira else None, window=window
        ),
    )
    out["payload_mb"] = len(str(payload)) / 1e6
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--store", required=True, type=Path)
    ap.add_argument("--tenant", default=None, help="defaults to the store's stem")
    ap.add_argument("--days", type=int, default=1882)
    ap.add_argument("--level", default="team", choices=("team", "person"))
    ap.add_argument("--repeat", type=int, default=2, help="warm runs after the cold one")
    args = ap.parse_args()

    tenant = args.tenant or args.store.stem
    con = duckdb.connect(str(args.store), read_only=True)
    try:
        cold = phases(con, tenant, args.store, args.days, args.level)
        for name, seconds in cold.items():
            if name != "payload_mb":
                print(f"cold      {name:20s} {seconds:7.2f}")
        cold_total = sum(v for k, v in cold.items() if k != "payload_mb")
        print(f"cold total{'':20s} {cold_total:7.2f}")
        print(f"payload{'':23s} {cold['payload_mb']:7.2f} MB")

        warm: list[float] = []
        for _ in range(max(1, args.repeat)):
            start = time.perf_counter()
            phases(con, tenant, args.store, args.days, args.level)
            warm.append(time.perf_counter() - start)
        print(f"warm total{'':20s} {statistics.median(warm):7.2f}  (median of {len(warm)})")
    finally:
        con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
