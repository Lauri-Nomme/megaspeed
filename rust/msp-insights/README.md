# msp-insights — the insights payload in Rust

A reimplementation of the /api/insights compute path over the same DuckDB store
the Python service reads. The target is not "similar numbers": it is the **same
response body, byte for byte** — cmp between the two must print nothing.

    MSP_STORE=/path/to/demo-tlla.duckdb \
      .venv/bin/python rust/msp-insights/compare.py --days 1882 --level team

## Semantic equality (the current target)

The body is no longer compared byte for byte. A block is equal when its return
value matches the Python function's on the same store, window, level and caps:
the same keys and nesting, the same types, the same rows in the same order (so
the same PRs and people by identity), nulls and empties where it emits them, and
numbers equal after the Python's own rounding (or within 1e-9 relative where it
does not round). `semantic_diff.py` implements exactly that and is the check.

Blocks ported so far, verified against the code the service runs:

| block | rows | python | rust (own pass) | rust (shared pass) | semantic diff |
|---|---|---|---|---|---|
| reviewer_responsiveness | 13,575 | 0.0981 s | — | 0.0243 s | 0 differences |
| flow_efficiency | 5,686 | 0.0631 s | — | 0.0200 s | 0 differences |
| stale_prs | 56 | 0.0839 s | 0.0551 s | 0.0035 s | 0 differences |
| waiting_time_decomposition | 2,361 stories / 8 segments | 0.0582 s | 0.0721 s | 0.0235 s | 0 differences |
| point_churn | 216 | 0.0012 s | 0.0026 s | — | stays in Python |
| refinement_cost | 0 | 0.0022 s | 0.0039 s | — | stays in Python |

The court-side blocks read one shared pass (src/substrate.rs: by_pr grouping,
review/author episodes, per-PR facts, pending_at_close, parent keys, PR meta)
built once per request; the ticket blocks read the cycles it also derives (one
per story, src/cycle.rs). The pass costs 0.036 s for 34,723 intervals and 1,315
stories and four blocks read it. In aggregate: Python 0.3033 s against Rust
0.1071 s, 2.8x.

`stale_prs` reads `ballcourt.delivery_list`'s row slice, not the whole
function: the fields the rule prices (age, wait, stale reasons, identity) — the
charges, benchmarks, phase runs and stalled verdict the `/api/delivery` payload
also carries are not ported.

The two 1-4 ms jira blocks stay in Python: at that size the constant per-call
overhead is the whole signal, and the Rust fold was measurably slower. A hybrid
is the honest result there, not a missing port.

## Status

| piece | state |
|---|---|
| store read (same file, same tables, read-only) | done |
| ball-court reconstruction (34,723 intervals) | **byte-identical to Python** |
| payload envelope through `thread_labels` | **byte-identical: 3,393 bytes** (days=1882), 3,380 (days=28) |
| `dataset` | **byte-identical: offset now 3,555** (days=1882) |
| `sample`, `targets` | not ported |
| metrics (28 blocks, 1.06 MB) | not ported |
| rework, suggestions, at_stake, note, tenant, calendar_id, repo, legend | not ported |

compare.py reports the first differing byte and the block it falls in; it
currently says:

    identical      3555 bytes
    first diff     byte 3555
    block          sample (next block)

The next offset-moving step is `sample`, and every one of its thirteen fields
must be right at once: `stories_decomposed` comes from
`analysis/jira.py`'s story-cycle decomposition, so the ticket engine is a
precondition for that block, not a later nicety.

dataset, sample and targets are projections of metrics (they quote
cycle_time.n, cycle_time.censored, time_to_first_review.n,
comment_tax.classified, flow_efficiency.n, survival.n,
stacked_cascade.stacked_prs, waiting_time_decomposition.stories and
review_cost.hours_per_round), so no byte after thread_labels can be right until
the rule engine is ported. The binary therefore stops there and says so on
stderr instead of shipping a shorter body that would merely look complete.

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

## Matching Python's bytes

Three things decide whether cmp passes, and each has its own module:

* src/json.rs — an ordered JSON writer plus format_float, which reproduces
  CPython's repr(float): shortest round-trip digits, plain notation while the
  decimal exponent is in [-4, 16), 1e+21 / 1e-07 style outside it, .0 on
  integral values. serde_json writes 1e21 and 1e-7; the unit tests pin the
  adversarial cases (0.1+0.2, 1e21, 1e-7, -0.0, 2**53, 1/3, 5e-324). Objects
  are ordered key/value vectors, never a map, because the payload's bytes are
  the dict's insertion order.
* src/load.rs — the ball-court reconstruction, mirroring analysis/ballcourt.py
  transition for transition (participant-status vector, sentinel precedence
  gate, bot exclusion, the tail to the snapshot). court_dump.py and
  --court-dump print one line per interval; diff of the two is empty.
* src/calendar.rs — business hours, including the detail that Python subtracts
  local naive datetimes, so a DST day inside a working window still counts the
  displayed clock rather than the elapsed seconds.

policy_lab is read from the same artefact the server persists (prd/77's cache),
keyed exactly as server.app._advice_disk_path keys it, because that block is a
calibrated simulation result and the cache is part of the input.

## Modes

    msp-insights --store S --probe        # counts + library version
    msp-insights --store S --court-dump   # one line per interval
    msp-insights --store S --json --timing \
        [--generated-at ISO] [--repeat N] [--service-root DIR]
    msp-insights --store S --block reviewer_responsiveness [--repeat N --timing]
    msp-insights --store S --block point_churn
    msp-insights --store S --block refinement_cost

--block prints one ported block, so it can be compared with the Python
function's own return value instead of through the payload.

generated_at is the request's wall clock: every other byte of the body is a
function of (store, days, level, caps), that one is not. The binary takes
--generated-at (default: now) so the comparison can pass the exact value the
reference body carries; the field is emitted normally and the byte comparison
stays exact. Two Python runs would differ on it too.

--service-root must point at the checkout the service runs from, because the
advice-cache key includes the calendar config's path.

## Drill-down row order

Every metric that lists rows uses rules._drill_order, whose key is total but
caller-defined: impact descending, then affected, then the row's id/key/
object_id, then person. It has to be rebuilt from that same key — a per-person
row tied on the object id was ordered by insertion until the fix landed, which
is exactly the kind of non-determinism a byte comparison would blame on the
port.

## Timings (same store, same machine, release + LTO)

| request | Python cold | Python warm | Rust cold | Rust warm |
|---|---|---|---|---|
| days=1882, level=team | 2.81 s | 0.72 s | 0.659 s | 0.040 s |

The Rust figures cover the store read, the ball-court reconstruction and the
payload blocks that are ported (3,393 bytes). They are not like-for-like with
Python's total: the 1.06 MB rule engine, which is the bulk of Python's warm
cost, is not implemented yet, so no speed claim follows from this table.
