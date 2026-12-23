# msp-insights — the insights payload in Rust

A reimplementation of the /api/insights compute path over the same DuckDB store
the Python service reads, measured against it block by block.

## Shape, not just language

Three changes in this port are algorithmic, not constant-factor, and each was
measured:

* **business hours O(days) -> O(1).** The Python walks every day between the two
  timestamps; a five-year cycle is 1,900 iterations per call, and the ticket
  decomposition makes nine such calls per story. src/calendar.rs now builds a
  day table once (business micros per local day plus a prefix) and answers in
  two lookups. Verified with `--check-calendar` (20,000 random spans against the
  day walk: 0 mismatches) and by the court dump (34,723 intervals, 0 diff lines).
* **benchmark cohorts sorted once, not per row.** `benchmark.contrast` calls
  `stats`, which calls `median`, which sorts the whole cohort — for every row
  and every phase it quotes. delivery_list now sorts each cohort once
  (O(rows x cohort log cohort) -> O(cohort log cohort + rows)).
* **cycles for the window's cohort only, and store-scoped work on demand.**
  `_cycle` is lazy per story in the Python, so a days=28 request derives ~50
  cycles; the substrate filters to the cohort. The parent-key set and the
  pending-at-close map walk the whole store, so they are built on first use
  (`OnceCell`) instead of on every request — a block that does not read them
  must not pay for them. The dead per-PR fact map (2,758 event scans nobody
  read) is gone.

The substrate itself is store-scoped (parent keys, per-PR facts), which is why a
single block at days=28 can look slow: the Python pays that work once in the
bundle, outside any block's clock. The like-for-like number is `--blocks`.

### Scaling, days=28 vs days=1882 (min of 5, rust marginal, python whole block)

| block | python 28 | python 1882 | rust 28 | rust 1882 | ratio 28 / 1882 |
|---|---|---|---|---|---|
| reviewer_responsiveness | 0.0172 | 0.1008 | 0.0055 | 0.0323 | 0.32 / 0.32 |
| flow_efficiency | 0.0064 | 0.0634 | 0.0017 | 0.0258 | 0.27 / 0.41 |
| stale_prs | 0.0852 | 0.0844 | 0.0290 | 0.0300 | 0.34 / 0.36 |
| waiting_time_decomposition | 0.0015 | 0.0579 | 0.0005 | 0.0134 | 0.33 / 0.23 |
| sprint_delivery | 0.0091 | 0.0107 | 0.0089 | 0.0087 | 0.98 / 0.81 |
| carry_over | 0.0004 | 0.0049 | 0.0001 | 0.0050 | 0.25 / 1.0 |
| jira_conformance | 0.0002 | 0.0016 | 0.0001 | 0.0029 | 0.5 / 1.8 |
| sprint_outcomes (shared facts) | 0.0092 | 0.0092 | 0.0035 | 0.0036 | 0.38 / 0.39 |
| delivery_list | 0.0922 | 0.0919 | 0.0326 | 0.0607 | 0.35 / 0.66 |

Aggregate (one pass + nine folds): 0.0537 s at days=28 against Python's 0.1291 s
(2.4x); 0.1519 s at days=1882 against 0.3338 s (2.2x). carry_over and
conformance are the two that do not beat the Python at the wide window — they
are folds over rows the Python already had in hand, and their cost is building
the response dicts, not the computation.

## Equality target: the parsed value, not the bytes

A block is equal when its return value matches the Python function's on the same
store, window, level and caps: the same keys and nesting, the same types, the
same rows **in the same order** (so the same PRs and people by identity), nulls
and empties where it emits them, and numbers equal after the Python's own
rounding (or within 1e-9 relative where it does not round). `semantic_diff.py`
implements exactly that and is the check; it walks lists positionally, so an
order change is a failure, not a tie.

Blocks ported so far, verified against the code the service runs:

| block | rows | python | rust (own pass) | rust (shared pass) | semantic diff |
|---|---|---|---|---|---|
| reviewer_responsiveness | 13,575 | 0.1035 s | — | 0.0303 s | 0 differences |
| flow_efficiency | 5,686 | 0.0650 s | — | 0.0258 s | 0 differences |
| stale_prs | 56 | 0.0883 s | — | 0.0388 s | 0 differences |
| waiting_time_decomposition | 2,361 stories / 8 segments | 0.0610 s | 0.0721 s | 0.0259 s | 0 differences |
| delivery_list (not in metrics; /api/delivery) | 56 open PRs, full rows + envelope | 0.0848 s | 0.0740 s | — | 0 differences |
| point_churn | 216 | 0.0012 s | 0.0026 s | — | stays in Python |
| refinement_cost | 0 | 0.0022 s | 0.0039 s | — | stays in Python |

The court-side blocks read one shared pass (src/substrate.rs: by_pr grouping,
review/author episodes, per-PR facts, pending_at_close, parent keys, PR meta)
built once per request; the ticket blocks read the cycles it also derives (one
per story, src/cycle.rs). The pass costs 0.036 s for 34,723 intervals and 1,315
stories and four blocks read it. Aggregate: Python 0.3177 s (36 % of
metrics_total 0.8809) against Rust 0.1579 s, 2.0x.

`delivery_list` is whole: every row field the /api/delivery payload carries
(charges, phase runs, wait and phase benchmarks, unobserved/stalled, dependents,
commits, in_window) plus the envelope (parent keys, counts, notes, window).
`stale_prs` prices the same rows, so the rule and the delivery page cannot
disagree.

`stale_prs` reads the rows `delivery_list` built — the same builder, not a
second walk — so the rule and the delivery page can never quote a different
fact.

The two 1-4 ms jira blocks stay in Python: at that size the constant per-call
overhead is the whole signal, and the Rust fold was measurably slower. A hybrid
is the honest result there, not a missing port.

## Output and the emit phase

Documents are serde_json values written through `serde_json::to_vec` into a
buffered stdout (src/json.rs holds the `jstr`/`jobject` builders and a
`set()` helper, no encoder). Key order is not tracked: the diff compares parsed
values and only array order matters.

The emit phase, timed on its own on the 4.3 MB four-block document:

| writer | median of 5 |
|---|---|
| former bespoke CPython-compatible encoder | 0.014 s |
| serde_json | 0.007 s |

So the writer was not free, it was *slower*: 7 ms saved per 4.3 MB. The block
construction is unchanged within run-to-run noise (±0.02 s).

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
| ball-court reconstruction (34,723 intervals) | matches Python line for line |
| envelope through `thread_labels`, `dataset` | emitted and equal |
| `sample`, `targets` | not ported |
| metrics (28 blocks) | 4 ported, the rest absent |
| rework, suggestions, at_stake, note, tenant, calendar_id, repo, legend | not ported |

The binary prints what it has and reports the missing blocks on stderr rather
than shipping a shorter body that would look complete. `compare.py` (the byte
comparator) is kept for the record but is not the judge any more.

## Why the DuckDB crate is not used

The store is written by DuckDB 2.0.0 (storage version 999). The newest duckdb
crate on crates.io bundles DuckDB 1.2.1, and its reader stops at storage
version 65:

    Error: unable to open database: IO Error: Trying to read a database file
    with version number 999, but we can only read versions between 64 and 65.

So this crate links the official DuckDB 2.0.0 shared library and speaks its C
API (src/duck.rs: open read-only, query, chunk/vector reads). Get the library
with tools/fetch-duckdb.sh, then:

    export MSP_DUCKDB_DIR=/path/to/libduckdb-dir
    cargo build --release          # build.rs links it and bakes in an rpath

## Modes

    msp-insights --store S --probe        # counts + library version
    msp-insights --store S --court-dump   # one line per interval
    msp-insights --store S --json --timing \
        [--generated-at ISO] [--repeat N] [--service-root DIR]
    msp-insights --store S --block <name> [--repeat N --timing]
    msp-insights --store S --blocks       # every ported block over one pass

--block prints one ported block, so it can be compared with the Python
function's own return value instead of through the payload; --blocks prints
them together and reports the pass and each fold.

--service-root must point at the checkout the service runs from, because the
advice-cache key includes the calendar config's path.

## Drill-down row order

Every metric that lists rows uses rules._drill_order, whose key is total but
caller-defined: impact descending, then affected, then the row's id/key/
object_id, then person. Rebuilding it from that same key is not optional — a
per-person row tied on the object id was ordered by insertion until the fix
landed, and the semantic diff would blame the port for it.

## Timings (same store, same machine, release + LTO)

| request | Python cold | Python warm | Rust cold | Rust warm |
|---|---|---|---|---|
| days=1882, level=team | 3.30 s | 0.97 s | 0.66 s | 0.04 s |

The Rust figures cover the store read, the ball-court reconstruction, the shared
pass and the four ported blocks. They are not like-for-like with Python's total:
the unported 22 of 26 rule blocks, which are the bulk of its warm cost, do not
run here, so no end-to-end speed claim follows from this table.
