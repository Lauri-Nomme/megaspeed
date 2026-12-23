# msp-insights — the insights payload in Rust

A reimplementation of the /api/insights compute path over the same DuckDB store
the Python service reads, measured against it block by block and phase by phase.

## What this buys, in numbers

Quiet box (28 cores, load 5.5), same store, same request (days=1882, level=team),
release build with LTO, min of 5 unless a row says otherwise:

| piece | python | rust | ratio |
|---|---|---|---|
| court reconstruction (the load) | 1.00 s | 0.48 s | 2.1x |
| metrics: 7 of 27 keys ported | 0.340 s | 0.170 s | 2.0x |
| *coverage of metrics_total (0.579 s)* | 59 % | | |
| cold /api/insights, compute | 2.38 s | 1.85 s | 1.29x |
| warm /api/insights, load port only | 0.97 s | 0.97 s | 1.0x |
| warm /api/insights, 7 keys in rust | 0.97 s | 0.80 s | 1.21x |

The load port alone does not move the warm request: the bundle is cached per
store version, so the warm path never pays for it. What it buys is 0.53 s of the
cold request (22 %); the blocks are what buy on the warm path, 0.17 s of every
call at the current 59 % coverage. The same 0.5 s is available in Python by fixing
three phases (see "The load", below) — this port's value is that it is done and
verified, not that the language was the only lever.

## The load, phase by phase

Cold, fresh process, interleaved python/rust, min of 5:
python `_analysis_bundle` 1.0004 s (median 1.0146) against rust open 0.020 +
load 0.4721 s (median 0.4837) — 2.10x on the load itself.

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

Cold request, modelled from measured parts (`_analysis_bundle`, `jira`,
`threads`, the first `metrics` call before the story-cycle cache is warm, and
the aging rule), fresh process each:

| step | python today | rust load, rest python |
|---|---|---|
| court | 1.00 | 0.48 |
| jira | 0.18 | 0.18 |
| threads | 0.05 | 0.05 |
| metrics, first call (cycles cold) | 1.12 | 1.12 |
| aging rule | 0.02 | 0.02 |
| total compute | 2.38 | 1.85 |

Warm, the same request is 0.58 s of metrics (the story-cycle memo is warm) plus
~0.35 s of JSON encode and HTTP, which the load does not touch.

## Coverage and the shared pass

`--blocks` runs every ported block over one pass. Python times are the block
functions called on the same store and window, min of 5; rust is the marginal
cost of the fold, min of 3.

| block | rows | python 28 | python 1882 | rust 28 | rust 1882 | ratio 28 / 1882 |
|---|---|---|---|---|---|---|
| reviewer_responsiveness | 13,575 | 0.0171 | 0.1018 | 0.0065 | 0.0412 | 2.6 / 2.5 |
| flow_efficiency | 5,686 | 0.0064 | 0.0658 | 0.0018 | 0.0299 | 3.6 / 2.2 |
| stale_prs | 56 | 0.0860 | 0.0833 | 0.0306 | 0.0320 | 2.8 / 2.6 |
| waiting_time_decomposition | 2,401 | 0.0014 | 0.0581 | 0.0005 | 0.0139 | 2.8 / 4.2 |
| sprint_outcomes (shared facts) | — | 0.0104 | 0.0120 | 0.0033 | 0.0034 | 3.2 / 3.5 |
| sprint_delivery | 3,374 | 0.0098 | 0.0114 | 0.0097 | 0.0088 | 1.0 / 1.3 |
| carry_over | 7,240 | 0.0004 | 0.0058 | 0.0001 | 0.0058 | 4.0 / 1.0 |
| jira_conformance | 4,987 | 0.0002 | 0.0016 | 0.0001 | 0.0036 | 2.0 / 0.44 |
| **sum** (7 keys + shared facts) | | **0.1317** | **0.3398** | **0.0528** | **0.1407** | **2.5 / 2.4** |
| substrate (one pass, rust) | | | | 0.0044 | 0.0288 | |
| **rust blocks + pass** | | | | **0.0572** | **0.1695** | **2.30 / 2.00** |

    metrics_total (python)      0.5793   27 keys
    ported blocks (python sum)  0.3398   7 keys 0.3278 + shared sprint facts 0.0120
                                         coverage 58.7 %
    ported blocks (rust sum)    0.1695   ratio 2.0x  (min of 6 runs: 0.1695-0.1865)
    shared pass                 0.0288   read by 6 blocks
    projected warm total        0.4090   = 0.5793 - (0.3398 - 0.1695)

The ratios are flat between the two windows, which is the shape of the work: a
fold over the window's intervals on both sides, no quadratic left to exploit.
The two exceptions say why: `sprint_delivery` (1.0-1.3x) is store-scoped and
mostly dict building on both sides, and `jira_conformance` is 2.2x *slower* in
rust at the wide window — 4,987 response dicts, where its 0.0036 s is 2 ms of
absolute cost. Neither is worth another pass.

The substrate (by_pr grouping, review/author episodes, per-PR facts,
pending_at_close, parent keys) is built once per request and read by six blocks;
its store-scoped half is lazy, so a days=28 request pays 0.0044 s, not 0.0288.

## Equality target: the parsed value, not the bytes

A block is equal when its return value matches the Python function's on the same
store, window, level and caps: the same keys and nesting, the same types, the
same rows **in the same order** (so the same PRs and people by identity), nulls
and empties where it emits them, and numbers equal after the Python's own
rounding (or within 1e-9 relative where it does not round). `semantic_diff.py`
implements exactly that and is the check; it walks lists positionally, so an
order change is a failure, not a tie.

`block_dump.py` prints one Python block's return value; `--block <name>` prints
the rust one. All eight, re-diffed after the load refactor (the substrate cost
is rust-only: it replaces work the Python pays inside those same blocks, so it
is not added to the coverage numerator):

| block | rows | differences |
|---|---|---|
| reviewer_responsiveness | 13,575 | 0 |
| flow_efficiency | 5,686 | 0 |
| stale_prs | 56 | 0 |
| waiting_time_decomposition | 2,401 | 0 |
| delivery_list (not in metrics; /api/delivery) | 163 | 0 |
| sprint_delivery | 3,374 | 0 |
| carry_over | 7,240 | 0 |
| jira_conformance | 4,987 | 0 |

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

The rest is language and container (typed rows instead of dicts, a `BTreeMap`
where the Python scans a list): real, and the reason the walk is 3.4x.

## Shipping shapes: what a call would cost

Per request at days=1882, from the numbers above plus the bridge costs measured
on this branch (a 1.2 MB document across pyo3 and across a pipe: 0.02 s and
0.03 s):

| shape | per request | note |
|---|---|---|
| pyo3, court resident in the extension | 0.19 s | 0.17 compute + 0.02 marshal; the court never crosses as a Python object — it is an opaque handle the extension owns, and only the block results cross |
| pyo3, court rebuilt per call | 0.65 s | the 0.48 s load per request kills it |
| sidecar, fresh process per call | 0.68 s | rebuild + start + JSON out; worse than Python's own 0.58 s warm metrics |
| sidecar, long-lived (court resident) | 0.20 s | same as pyo3 with 0.01 more for the pipe |
| batch mode, N windows one process | 0.27 / 0.19 / 0.15 s at 4 / 10 / 50 | amortises the load; for a dashboard that wants several windows at once, not for one page |

The crossover: the bridge costs 0.02 s (pyo3) or 0.03 s (JSON) per request,
which is 3.4 % / 5.2 % of a warm metrics (0.58 s) and 1.8 % / 2.7 % of a cold
one (1.12 s). A port covering less than that share of the request cannot pay for
its own bridge — so pyo3 only makes sense once the covered share is above ~5 %
of the warm cost, which 59 % clears by an order of magnitude.

I would pick **pyo3 with the court resident** (0.19 s). If the service must not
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
| metrics (27 keys) | 7 ported, the rest absent |
| rework, suggestions, at_stake, note, tenant, calendar_id, repo, legend | not ported |

The binary prints what it has and names the missing blocks on stderr rather than
shipping a shorter body that would look complete. `compare.py` (the byte
comparator from the earlier phase) is kept for the record but is not the judge
any more.

The remaining unported keys are ~0.24 s of the 0.579 s metrics — a long tail
whose largest member is 0.030 s (`worklog_cross_check`), then `rework_loops`
0.029, `pr_size` 0.025, `comment_tax` 0.024. At the observed 2-3x per block a
further round buys ~0.02 s (3 %): linear, small, and not worth the churn unless
completeness matters more than speed.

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
