# 73 — Performance long-tail v2

Status: **dispatched 2026-12-23** in three file-disjoint units (loader, calendar,
jira). Acceptance is a measured budget per phase, not a code shape.

## Already fixed (do not re-open)

- checkpoint rewrites (the incremental spool) — 1.1;
- serial LLM classification (worker pool) — 1.4;
- `/api/insights` 12 MB payload (drill cap) — 4.1 (payload only; compute still open);
- rules drill-down payload size — 5.3 (row building may remain);
- **the policy-lab cold start (old P8)** — prd/77's cache answers it in 0.00 s. The
  33.5 s in the 2026-11-24 profile no longer exists and that figure must not be
  quoted as current.

## Measured 2026-12-23 (`tools/bench_insights.py`, live store)

Cold means a fresh process answering its first request, which is what a user
meets. Live store: 77 MB, 85,895 events, 2,758 PRs, 1,315 tickets.

| measurement | value |
|---|---|
| `/api/insights?days=1882`, first touch after a restart | **13.56 s** |
| the same, fresh process, page cache warm | **3.40 s** |
| the same, same process (warm) | **1.27 s** |
| payload | 1.22 MB |

Cold breakdown: `_analysis_bundle` 1.26 · `bundle.jira` 0.30 · aging 0.23 ·
`rules.insights` 1.47 · legend 0.03.

The 13.56 s is the operating system reading 77 MB of DuckDB, not Python: with the
page cache warm the first request is 3.40 s. It moves only if the loader reads
less of the store, which is also why the window pushdown matters beyond CPU.

Self time, one cold call:

| calls | function | cumulative |
|---:|---|---:|
| 162,756 | `analysis/calendar.py:277 business_hours` | 1.26 s |
| 532,578 | `analysis/calendar.py:388 _window_for_day` | 0.24 s |
| 154,381 | `json.loads` | 0.60 s |
| 2,758 | `analysis/ballcourt.py:872 _timeline` | 0.77 s |
| 45,103 | `analysis/ballcourt.py:599 _state_after` | 0.31 s |
| 151,952 | `ingest/timeutil.py:45 iso` | 0.26 s |
| 25,985 | `analysis/jira.py:954 _cycle` | 0.27 s |
| 12,543 | `analysis/jira.py:1142 _active_hours` | 0.27 s |
| 193,035 | `analysis/jira.py:3862 week_floor` | 0.15 s |

Each of those is a recomputation, not a cost of the data: a calendar's day window
is a pure function of (date, calendar) over at most ~1,900 distinct days, one
row's attributes JSON is parsed more than once, and `_timeline` builds 2,758
per-PR lists before any window exists.

## Candidates, as they now stand

| id | area | item | verdict |
|---|---|---|---|
| P1 | analysis | `queue_series` WIP sampling | not visible in this profile — dropped |
| P2 | server | "recomputes the same panels 58×" | dead: warm is 1.27 s |
| P8 | analysis | policy-lab cold start | dead: cached since prd/77 |
| P3 | server | `/api/ticket/{key}` rebuilds the Jira layer | unmeasured; out of scope here |
| P4 | server | bulk `/api/events` relation lookup | unmeasured; out of scope here |
| P5 | UI | canvas 65,535 px cliff | UI, not dispatched here |
| P6 | UI | rules drill-down O(n²) row building | UI, after the cap |
| P7 | UI/server | initial load caps 40k of 76k events | product decision, not a profile |

## Dispatched units (2026-12-23)

File-disjoint, one branch each, budgets measured with `tools/bench_insights.py`:

| unit | owns | budget |
|---|---|---|
| `perf73-loader` | `analysis/ballcourt.py`, `_analysis_bundle` in `server/app.py` | cold ≤ 1.8 s at days=1882; days=28 materially cheaper |
| `perf73-calendar` | `analysis/calendar.py`, `ingest/timeutil.py` | calendar + iso self time −60 %; cold ≤ 2.6 s |
| `perf73-jira` | `analysis/jira.py` | `rules.insights` ≤ 0.8 s cold; warm ≤ 0.7 s |

## Method

1. Measure with the committed harness, not by feel: `tools/bench_insights.py`
   prints the cold phase breakdown and the warm median.
2. Profile the cold call (`cProfile`, sorted by cumulative and by self time) and
   keep only the rows that still bite.
3. Optimise the algorithm: parse once, index once, stop rebuilding what the
   window already answered. Caches are allowed only inside one process and only
   when the key holds everything that changes the value (store path + mtime or
   as_of, window, level, caps, tenant, calendar id, hours mode).
4. **The numbers must not change.** The parity goldens and the recorded `v:2`
   answers decide whether an optimisation is one.
5. A performance fix carries a deterministic test: a call count, a build count,
   never a wall-clock threshold.

## Non-goals

No schema changes, no new store tables, no behaviour change in the numbers, no
pre-warming, no background threads, no fewer simulation runs to look faster.
