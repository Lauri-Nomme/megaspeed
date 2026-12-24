# msp-insights — the insights payload in Rust

A reimplementation of the /api/insights compute path over the same DuckDB store
the Python service reads, measured against it block by block and phase by phase.

## What this buys, in numbers

Quiet box (28 cores, load 3-5), same store, same request (days=1882, level=team),
release build with LTO, min of 5 unless a row says otherwise. The Python column is
**v0.57.1**, not the tree this port started from: the Python side took the same
algorithmic wins the port found (the loader, the calendar, one court pass), so the
ratios below are against the shipped code, not against what it used to be. The
earlier 2.1x on the load was against the pre-optimisation loader and is gone.

| piece | python | rust | ratio |
|---|---|---|---|
| court reconstruction (the load) | 0.67 s | 0.47 s | 1.45x |
| court + jira load | 0.94 s | 0.61 s | 1.6x |
| metrics: 18 of 27 keys ported | 0.516 s | 0.250 s | 2.1x |
| *coverage of metrics_total (0.605 s)* | 85 % | | |
| warm /api/insights, load port only | 0.61 s | 0.61 s | 1.0x |
| warm /api/insights, 18 keys in rust (projected) | 0.61 s | 0.34 s | 1.8x |
| cold /api/insights, compute (projected) | 1.91 s | 1.29 s | 1.5x |

The load port alone does not move the warm request: the bundle is cached per
store version, so the warm path never pays for it. What it buys is 0.21 s of the
cold request; the blocks are what buy on the warm path, 0.27 s of every call at
the current 85 % coverage. The same algorithmic wins were available in Python and
were taken (v0.57.0, v0.57.1) — this port's value is that it is done and verified,
not that the language was the only lever.

## The load, phase by phase

Cold, fresh process, interleaved python/rust, min of 5, measured on v0.57.1:
python `_analysis_bundle` 0.67-0.71 s against rust open 0.020 + load 0.469-0.497 s
(median 0.474) — **1.45x** on the load itself. The Python loader was 1.00 s when
this port started; its own optimisation (parse once, one walk per PR, integer
calendar) took it to 0.67 s, which is most of the ratio the port used to own.

The phase table below is the measurement that produced the original 2.10x, with
the Python column as it was *before* that optimisation. It is kept because it
still attributes the remaining gap (the interval walk and the calendar); the
current Python total is 0.67 s and the current rust total is 0.47 s.

Shared phases, python by wrapping what `load()` calls (no file edits), rust by
`MSP_LOAD_TIMING=1 --load`:

| phase | python | rust | ratio |
|---|---|---|---|
| DuckDB read + row materialisation, all tables | 0.169 | 0.159 | 1.1x |
| attribute JSON: 96,805 blobs (79,626 events) | 0.173 | 0.069 | 2.5x |
| timeline walk: 2,758 PRs → 34,721 intervals | 0.340 | 0.101 | 3.4x |
| business-hours pricing: 91,778 spans | 0.130 | 0.015 | 8.9x |
| grouping, sort, row building, thread links | 0.252 | 0.128 | 2.0x |
| ingest_runs source facts | 0.004 | — | not read |

Two things a reader should take from that table:

* **The DuckDB read is a wash** (1.1x). Both sides pay the same C API for the
  same rows; the crate wrapper loses nothing measurable to the Python client.
  A port that only rebuilt the loader would win nothing.
* **The 2.1x is in the compute**, and it is one phase at a time: the interval
  walk (3.4x, typed events and no per-interval dict), the calendar (8.9x, a day
  table instead of a day walk — the same trick Python's own `_DayTable` already
  has, used here from the start), and the grouping (2.0x).

The first shape of the flatten priced the court's flat interval list and then
cloned it *back* per PR — two clones of all 34,721 intervals, 48 ms of the load.
Pricing each PR's list in place before the flatten costs one clone instead and
the phase went 0.048 → 0.042 s, with the pricing itself 0.052 → 0.015 s (it now
runs on the per-PR lists while they are still in cache). The court dump is
byte-identical across that change (`--court-dump`, 34,721 intervals).

Cold request at v0.57.1, measured parts (`bench_insights.py`, fresh process each):

| step | python | rust load + 18 blocks |
|---|---|---|
| court | 0.68 | 0.47 |
| jira | 0.27 | 0.13 |
| threads | 0.05 | 0.05 |
| sizes | 0.01 | 0.01 |
| aging rule (first call) | 0.16 | 0.16 |
| rules.insights (18 of 27 keys in rust) | 0.72 | 0.45 |
| legend | 0.02 | 0.02 |
| total compute | **1.91** | **1.29** |

Warm, the same request is 0.61 s of compute, all of it `rules.insights` (every
other phase is cached per store version); with 18 of the 27 keys in rust 0.27 s of
that 0.61 s is gone. Warm HTTP adds ~0.02 s of encode and the server round trip
(measured 0.62 s end to end).

## Coverage and the shared pass

`--blocks` runs every ported block over one pass. Python times are the block
functions called on the same store and window (`block_timings.py --runs 5`),
rust is the marginal cost of the fold inside `--blocks`, min of 3. Both windows
of the scaling pair, so the ratio can be read against the work's shape:

| block | rows | python 28 | python 1882 | rust 28 | rust 1882 | ratio 28 / 1882 |
|---|---|---|---|---|---|---|
| reviewer_responsiveness | 13,575 | 0.0143 | 0.0909 | 0.0059 | 0.0329 | 2.4 / 2.8 |
| stale_prs | 56 | 0.0825 | 0.0810 | 0.0314 | 0.0321 | 2.6 / 2.5 |
| waiting_time_decomposition | 2,401 | 0.0016 | 0.0561 | 0.0005 | 0.0144 | 3.2 / 3.9 |
| flow_efficiency | 5,686 | 0.0056 | 0.0522 | 0.0017 | 0.0282 | 3.3 / 1.9 |
| jira_conformance † | 4,987 | 0.0329 | 0.0392 | 0.0001 | 0.0036 | 329 / 10.9 |
| carry_over † | 7,240 | 0.0314 | 0.0341 | 0.0001 | 0.0058 | 314 / 5.9 |
| rework_loops | 7,456 | 0.0019 | 0.0290 | 0.0005 | 0.0062 | 3.8 / 4.7 |
| worklog_cross_check | 3,938 | 0.0006 | 0.0252 | 0.0003 | 0.0132 | 2.0 / 1.9 |
| pr_size | 5,686 | 0.0015 | 0.0249 | 0.0004 | 0.0062 | 3.8 / 4.0 |
| comment_tax | 15,685 | 0.0047 | 0.0205 | 0.0042 | 0.0190 | 1.1 / 1.1 |
| sprint_delivery † | 3,374 | 0.0211 | 0.0194 | 0.0095 | 0.0096 | 2.2 / 2.0 |
| conformance | 1,103 | 0.0009 | 0.0161 | 0.0001 | 0.0011 | 9.0 / 14.6 |
| review_cost † | 0 | 0.0010 | 0.0151 | 0.0000 | 0.0002 | — / 75 |
| cycle_time ‡ | 5,686 | 0.0010 | 0.0145 | 0.0010 | 0.0150 | 1.0 / 1.0 |
| time_to_first_review | 5,691 | 0.0009 | 0.0136 | 0.0005 | 0.0071 | 1.8 / 1.9 |
| yield | 982 | 0.0008 | 0.0125 | 0.0001 | 0.0050 | 8.0 / 2.5 |
| survival ‡ | 5,727 | 0.0008 | 0.0097 | 0.0001 | 0.0017 | 8.0 / 5.7 |
| rebase_waste | 2,204 | 0.0005 | 0.0087 | 0.0003 | 0.0050 | 1.7 / 1.7 |
| **sum** (18 keys) | | **0.2040** | **0.5627** | **0.0567** | **0.2063** | **3.6 / 2.7** |
| shared facts: sprint outcomes | | | | 0.0034 | 0.0037 | |
| shared facts: per-PR facts | | | | 0.0050 | 0.0051 | |
| **blocks (shared substrate)** | | | | **0.0660** | **0.2194** | **3.1 / 2.6** |
| substrate (one pass, rust) | | | | 0.0044 | 0.0299 | |
| **rust blocks + pass** | | | | **0.0705** | **0.2497** | |

† These blocks read state the Python's `jira_metrics_total` builds once and
hands down (the sprint facts, the delivery rows, the carry metrics). Called on
its own the Python rebuilds them, so its standalone number is the *upper* bound
and the ratio flatters rust. `review_cost` is the extreme case: 15 ms of the
Python's 15.1 ms is the `_CourtPass` and facts it has to build, against 0.2 ms
here because the facts already exist.

‡ `cycle_time` quotes the survival fit, so it builds it; `survival` then reads
the same `OnceCell` for 1.7 ms. In Python the same memo is `pass_.survival()`.
`cycle_time` is the one block that is **not** faster (1.0x): both sides build the
5,686-row survival block inside it, and the row building is the cost.

    metrics_total (python, shared pass)  0.6053   27 keys
    ported keys, in-request cost         0.5164   18 keys
                                         coverage 85.3 %

The coverage is measured on the shared-pass basis (`-CourtPass` handed to every
block, the way one request pays for it), not by summing the standalone table:
at days=28 the standalone sum (0.2040) exceeds the whole request (0.1509)
because the Python's jira blocks each rebuild the sprint facts when called
alone. At days=1882 the in-request per-key costs are: reviewer_responsiveness
0.089, stale_prs 0.082, waiting_time_decomposition 0.058, flow_efficiency 0.051,
jira_conformance 0.041, carry_over 0.035, worklog_cross_check 0.026,
rework_loops 0.023, sprint_delivery 0.022, comment_tax 0.021,
time_to_first_review 0.016, yield 0.015, cycle_time 0.014, rebase_waste 0.009,
conformance 0.008, pr_size 0.007, review_cost 0.001, survival 0.000.

## Not ported, and why

Nine of the 27 `metrics` keys are still Python, and `--blocks`/`--json` name
them on stderr rather than shipping a shorter body that looks complete:
`stability` (0.006), `stacked_cascade` (0.006), `refinement_cost` (0.002),
`point_churn` (0.002), `vacation_blocking` (0.0002), `sentinel_queue`,
`sentinel_tail`, `aging` (the calibrated thresholds), and the `jira` summary
dict. Together they are 0.016 s of the 0.605 s request; the rest of the
difference is `done_keys` and the orchestration both sides pay once. `metrics`
itself is not assembled in `payload.rs` because the blocks above it (the
suggestion engine, `at_stake`, the legend) are not ported; the blocks are
reachable through `--block` and `--blocks` only, and `--json` refuses to emit a
body that omits them.

## Equality target: the parsed value, not the bytes

A block is equal when its return value matches the Python function's on the same
store, window, level and caps: the same keys and nesting, the same types, the
same rows **in the same order** (so the same PRs and people by identity), nulls
and empties where it emits them, and numbers equal after the Python's own
rounding (or within 1e-9 relative where it does not round). `semantic_diff.py`
implements exactly that and is the check; it walks lists positionally, so an
order change is a failure, not a tie.

`block_dump.py` prints one Python block's return value; `--block <name>` prints
the rust one. All eighteen, re-diffed at both windows after the last change to
`drill_order` (the key is computed once per row now; the order is unchanged, and
the diffs are the check):

| block | rows | differences (28 / 1882) |
|---|---|---|
| reviewer_responsiveness | 13,575 | 0 / 0 |
| flow_efficiency | 5,686 | 0 / 0 |
| stale_prs | 56 | 0 / 0 |
| waiting_time_decomposition | 2,401 | 0 / 0 |
| delivery_list (not in metrics; /api/delivery) | 163 | 0 / 0 |
| sprint_delivery | 3,374 | 0 / 0 |
| carry_over | 7,240 | 0 / 0 |
| jira_conformance | 4,987 | 0 / 0 |
| time_to_first_review | 5,691 | 0 / 0 |
| rework_loops | 7,456 | 0 / 0 |
| rebase_waste | 2,204 | 0 / 0 |
| conformance | 1,103 | 0 / 0 |
| comment_tax | 15,685 | 0 / 0 |
| review_cost | 0 | 0 / 0 |
| cycle_time | 5,686 | 0 / 0 |
| survival | 5,727 | 0 / 0 |
| pr_size | 5,686 | 0 / 0 |
| yield | 982 | 0 / 0 |
| worklog_cross_check | 3,938 | 0 / 0 |

The row counts are the days=1882 window; the days=28 counts differ (e.g.
`comment_tax` 1,808, `rework_loops` 543, `yield` 25 — a 28-day window has fewer
than the 10 deliveries a rate needs there, and both sides say so with
`rate: null`).

`stale_prs` reads the rows `delivery_list` built — the same builder, not a
second walk — so the rule and the delivery page cannot quote a different fact.

`point_churn` and `refinement_cost` stay in Python: at 1-4 ms the per-call
constant is the whole signal and the rust fold measured slower (0.0026 vs
0.0012, 0.0039 vs 0.0022). A hybrid is the honest result there.

## Shape, not just language

Three changes are algorithmic, not constant-factor, and each was measured:

* **business hours O(days) -> O(1).** The Python walks every day between the two
  timestamps; a five-year cycle is 1,900 iterations per call, and the ticket
  decomposition makes nine such calls per story. `src/calendar.rs` builds a day
  table once (business micros per local day plus a prefix) and answers in two
  lookups. Verified with `--check-calendar` (20,000 random spans against the day
  walk: 0 mismatches) and by the court dump (0 diff lines).
* **benchmark cohorts sorted once, not per row.** `benchmark.contrast` calls
  `stats`, which calls `median`, which sorts the whole cohort — for every row
  and every phase it quotes. `delivery_list` sorts each cohort once
  (O(rows x cohort log cohort) -> O(cohort log cohort + rows)). That is the
  1.3x on `delivery_list`; what is left is dict building.
* **cycles for the window's cohort only, and store-scoped work on demand.**
  `_cycle` is lazy per story in the Python, so a days=28 request derives ~50
  cycles; the substrate filters to the cohort. The parent-key set and the
  pending-at-close map walk the whole store, so they are built on first use
  (`OnceCell`) instead of every request.
* **a drill key computed once per row.** `drill_order` used to rebuild the
  identity string (and read four maps) on every one of the n log n comparisons;
  5,686 rows cost 19 ms, more than the block that produced them. The key is now
  decorated once per row (O(n log n) key builds -> O(n)): `cycle_time` 0.019 ->
  0.015 s, `comment_tax` 0.024 -> 0.019 s, `reviewer_responsiveness` 0.041 ->
  0.033 s. The key is total, so the order is bit-for-bit the same and all
  eighteen diffs stayed 0.
* **per-PR facts and the survival fit are built once per request.** The Python's
  `_PrFacts` and `pass_.survival()` are per-request memos; `src/facts.rs` and
  the substrate's `OnceCell` are the same memos, so `cycle_time` and `survival`
  pay one Kaplan–Meier fit and eight blocks share one event scan per PR.

The rest is language and container (typed rows instead of dicts, a `BTreeMap`
where the Python scans a list): real, and the reason the walk is 3.4x.

## Shipping shapes: what a call would cost

Per request at days=1882, from the numbers above plus the bridge costs measured
on this branch (a 1.2 MB document across pyo3 and across a pipe: 0.02 s and
0.03 s):

| shape | per request | note |
|---|---|---|
| pyo3, court resident in the extension | 0.36 s | 0.34 warm compute + 0.02 marshal; the court never crosses as a Python object — it is an opaque handle the extension owns, and only the block results cross |
| pyo3, court rebuilt per call | 0.83 s | the 0.47 s load per request kills it |
| sidecar, fresh process per call | 0.98 s | rebuild + start + JSON out; worse than the 0.61 s Python it would replace |
| sidecar, long-lived (court resident) | 0.37 s | same as pyo3 with 0.01 more for the pipe |
| batch mode, N windows one process | 0.46 / 0.39 / 0.35 s at 4 / 10 / 50 | amortises the store-scoped load; for a dashboard that wants several windows at once, not for one page |

The crossover: the bridge costs 0.02 s (pyo3) or 0.03 s (JSON) per request,
which is 3.3 % / 4.9 % of a warm 0.61 s and 1.0 % / 1.6 % of a cold 1.91 s. A
port covering less than that share of the request cannot pay for its own bridge
— so pyo3 only makes sense once the covered share is above ~5 % of the warm
cost, which 85 % clears by an order of magnitude.

I would pick **pyo3 with the court resident** (0.29 s). If the service must not
link Rust, the long-lived sidecar is 0.01 s worse and keeps the boundary honest.
The per-call sidecar is not worth building: it is slower than the Python it
replaces.

## Output and the emit phase

Documents are serde_json values written through `serde_json::to_vec` into a
buffered stdout (`src/json.rs` holds the `jstr`/`jobject` builders and a `set()`
helper, no encoder). Key order is not tracked: the diff compares parsed values
and only array order matters.

The emit phase, timed on its own on the 4.3 MB four-block document:

| writer | median of 5 |
|---|---|
| former bespoke CPython-compatible encoder | 0.014 s |
| serde_json | 0.007 s |

So the writer was not free, it was *slower*: 7 ms saved per 4.3 MB. The block
construction is unchanged within run-to-run noise.

Two numeric helpers survive, and the diffs are the reason:

* `pyr` (round to N digits) cannot be `(x * 100).round() / 100`: Rust rounds
  half away from zero and Python half to even on the binary value, and on this
  store that moved 0.01-valued fields (`age_business_days` 1.12 vs 1.13) and
  reordered drill rows. It formats and parses, which is Python's rule.
* `py_sum` stays compensated (CPython 3.12's Neumaier). A plain fold differs by
  ~1e-16 and that was enough to flip the 4th decimal of a flow-efficiency
  ratio, which changed row *order*: 35 differences.

## Status of the body

| piece | state |
|---|---|
| store read (same file, same tables, read-only) | done |
| ball-court reconstruction (34,721 intervals) | matches Python line for line |
| envelope through `thread_labels`, `dataset` | emitted and equal |
| `sample`, `targets` | not ported |
| metrics (27 keys) | 18 ported, 9 absent |
| rework, suggestions, at_stake, note, tenant, calendar_id, repo, legend | not ported |

The binary prints what it has and names the missing blocks on stderr rather than
shipping a shorter body that would look complete. `compare.py` (the byte
comparator from the earlier phase) is kept for the record but is not the judge
any more.

The nine unported keys are 0.016 s of the 0.605 s metrics — and part of that is
the port's own cost, not Python's: `point_churn` and `refinement_cost` measured
*slower* in rust at 1-4 ms (the per-call constant is the whole signal), so they
stay in Python deliberately. The rest (`stability`, `stacked_cascade`,
`vacation_blocking`, `sentinel_queue`, `sentinel_tail`, `aging`, the `jira`
summary) were simply not reached. At the observed ratios another round would buy
~0.01 s: linear, small, and not worth the churn unless completeness matters more
than speed.

## Why the DuckDB crate is not used

The store is written by DuckDB 2.0.0 (storage version 999). The newest duckdb
crate on crates.io bundles DuckDB 1.2.1, and its reader stops at storage
version 65:

    Error: unable to open database: IO Error: Trying to read a database file
    with version number 999, but we can only read versions between 64 and 65.

So this crate links the official DuckDB 2.0.0 shared library and speaks its C
API (`src/duck.rs`: open read-only, query, chunk/vector reads). Get the library
with `tools/fetch-duckdb.sh`, then:

    export MSP_DUCKDB_DIR=/path/to/libduckdb-dir
    cargo build --release          # build.rs links it and bakes in an rpath

## Modes

    msp-insights --store S --probe        # counts + library version
    msp-insights --store S --load         # open + court reconstruction, timed
    msp-insights --store S --court-dump   # one line per interval
    msp-insights --store S --json --timing \
        [--generated-at ISO] [--repeat N] [--service-root DIR]
    msp-insights --store S --block <name> [--repeat N --timing]
    msp-insights --store S --blocks [--days N]

`--load` is the like-for-like partner of `_analysis_bundle`: no request, no
blocks, no JSON. `MSP_LOAD_TIMING=1` prints the phase split above.
`--block` prints one ported block so it can be compared with the Python
function's own return value instead of through the payload; `--blocks` prints
them together and reports the pass and each fold.

`--service-root` must point at the checkout the service runs from, because the
advice-cache key includes the calendar config's path.

## Drill-down row order

Every metric that lists rows uses `rules._drill_order`, whose key is total but
caller-defined: impact descending, then affected, then the row's id/key/
object_id, then person. Rebuilding it from that same key is not optional — a
per-person row tied on the object id was ordered by insertion until the fix
landed, and the semantic diff would blame the port for it.
