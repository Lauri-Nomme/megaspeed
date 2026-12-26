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
| court reconstruction (the load) | 0.68 s | 0.33 s | 2.0x |
| court + jira load | 0.94 s | 0.45 s | 2.1x |
| **body build, warm, the whole payload (1882)** | **0.574 s** | **0.127 s** | **4.5x** |
| cold /api/insights, compute (1882) | 1.92 s | 0.60 s | 3.2x |
| peak RSS, full request | 400 MB | 202 MB | 2.0x |

The load port does not move the warm request: the bundle is cached per store
version, so the warm path never pays for it. What it buys is 0.35 s of the cold
request; the request itself is what buys on the warm path, and it now buys on all
of it: `--json` emits the whole body (22 top-level keys, 27 metric keys, the
ranked suggestions, the at-stake attribution, the legend), so the 3.8x is the
whole compute path.

The numbers moved a long way during the row and court work: peak RSS 444 -> 202 MB
and the warm body 0.330 -> 0.127 s, with the payload semantically identical at
every step (31 blocks x 2 windows, four body configurations, all 0).

The warm numbers are `server.app._insights_payload` against
`msp-insights --json --repeat`, both with the store-scoped inputs already built
(the Python's `_AnalysisBundle`, this binary's `payload::Inputs`): that is the
request, and it is the split the service has. At days=1882 the medians of five
are 0.659 s and 0.312 s (2.11x); the mins are in the table, and the box was
carrying load 2.4-2.9 while they were taken.

The same algorithmic wins were available in Python and were taken (v0.57.0,
v0.57.1) — this port's value is that it is done and verified, not that the
language was the only lever.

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

Cold request at v0.57.1, measured parts (`bench_insights.py`, fresh process each;
the rust column is the same phases of this binary at that measurement):

| step | python | rust |
|---|---|---|
| court | 0.68 | 0.47 |
| jira | 0.27 | 0.13 |
| threads | 0.05 | 0.05 |
| sizes | 0.01 | 0.01 |
| aging rule (first call) | 0.16 | 0.02 |
| the request (all 27 keys + suggestions in rust) | 0.72 | 0.32 |
| legend | 0.02 | 0.01 |
| total compute | **1.91** | **1.06** |

With all 27 keys and the suggestion layer, the cold compute is 0.49 (court) +
0.10 (store inputs) + 0.12-0.37 (the body, by window) plus process start; the
compare is the warm row in the first table, where the store-scoped work is
already cached on both sides.

Warm, the request is 0.53-0.66 s of Python compute and 0.31 s of rust at
days=1882 (0.18 vs 0.11 at days=28). Cold, the same request is 0.97 s against
1.91 s. Warm HTTP adds ~0.02 s of encode and the server round trip.

## Memory: the one place Python wins

Peak RSS for the same work, fresh process, `ru_maxrss` cross-checked against
`VmRSS` sampled every 2 ms:

| phase | python | rust |
|---|---:|---:|
| interpreter / runtime only | 67 MB | ~10 MB |
| after court load | 269 MB | 179 MB |
| after Jira load | 348 MB | — |
| whole body | 400 MB | **202 MB** |

The port started this work at 445 MB for the body; the row pipeline took it to
349 MB and the court work to 202 MB. The levers, in the order they were measured:
typed rows with a bounded prefix selection instead of 41,028 uncapped JSON rows
(-95 MB), one owner for the intervals instead of a full copy (-55 MB), event
attributes projected to the keys the analysis reads (-38 MB), interned interval
strings and one identity per PR (-33 MB), and the load transients streamed
(-26 MB between the event and object fetches).

The Rust port is **not** a memory win, and the gap is representation, not
language: every `Interval` owns its own `String` for `object_id`, `repo`,
`author`, `phase`, `ball`, `by`, `kind`, `evidence` and `activity` plus four
`Vec<String>`, so 34,721 intervals cost ~8.9 KB each, and the flatten makes a
second owner of every one. Python's dict holds *references* to the same `str`
objects, so a PR's identity is stored once per PR, not once per interval —
~5.8 KB per interval. Measured per interval, the court is the payload's
dominant allocation on both sides.

What the load did fix, with the peak attributed per phase (406 MB before):
the events query was collected into `Vec<Vec<Val>>` before parsing, so the raw
rows and the structs were resident together (64 MB); `by_pr` cloned every event
while the list was alive (35 MB); the thread maps outlived their one reader.
Streaming, moving and dropping took the load peak **406 -> 321 MB** with the
court dump unchanged.

The body is now **streamed**, and that did not move the peak — which is the
useful measurement. `json::Out<W>` writes each top-level key as it is finished
and drops it, `metrics` entry by entry, `suggestions` row by row; the whole-body
`serde_json::to_vec` is gone. Emit went 0.004 s -> 0.006 s inside the stream and
the peak stayed at 445 MB, because the peak is *inside* `metrics()`:
**38,270 uncapped drill-down rows** (12.8 MB encoded, 1.23 MB after the cap) cost
~135 MB as `serde_json::Value` objects — ~235 bytes per field — and that happens
before a single body byte is written, in both versions. The court is 239 MB,
store inputs take it to 322 MB, `metrics()` to 457 MB.

So the remaining memory work is not the writer, it is the row representation:
rows would have to stay in a compact typed form through `cap_drill_down` and be
converted only for the ~10 % the cap keeps. That is a pipeline change (the cap
needs the suggestion list, which needs the metric *aggregates*, not their rows),
and the measured target is a peak near 320 MB — below Python's 400 MB.

The design for it — a push pipeline of typed items into registered sinks, with
the cap as the emit step — is in [`docs/row-pipeline.md`](docs/row-pipeline.md).
The substrate those rows come from, why it is a shared working set rather than a
stream, and what the flatten and the 27 folds cost are in
[`docs/court-and-folds.md`](docs/court-and-folds.md).

Why replacing the insights route deleted no Python, why gRPC and CPython-in-WASM
do not fix that, and the PyO3 shape where Rust owns the data and only flat
columns cross is in [`docs/pyo3-seam.md`](docs/pyo3-seam.md).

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
| stability | 296 | — | 0.0048 | — | 0.0030 | — / 1.6 |
| stacked_cascade | 41 | — | 0.0047 | — | 0.0044 | — / 1.1 |
| aging (thresholds) | — | — | 0.1580 | — | 0.0252 | — / 6.3 |
| rework (top level) | 369 | — | 0.0520 | — | 0.0034 | — / 15 |
| legend (top level) | 79 | — | 0.0233 | — | 0.0096 | — / 2.4 |
| vacation_blocking | 0 | — | 0.0002 | — | 0.0001 | — / 2.0 |
| sentinel_queue | 1,504 | — | 0.0000 | — | 0.0000 | — |
| sentinel_tail | 0 | — | 0.0000 | — | 0.0000 | — |
| **sum** (18 keys, both windows) | | **0.2040** | **0.5627** | **0.0567** | **0.2063** | **3.6 / 2.7** |
| **all 27 keys at 1882** | | | **0.6206** | | **0.2254** | **2.8x** |
| shared facts: sprint outcomes | | | | 0.0034 | 0.0037 | |
| shared facts: per-PR facts | | | | 0.0050 | 0.0051 | |
| **blocks (shared substrate)** | | | | **0.0718** | **0.2546** | **3.2 / 2.4** |
| substrate (one pass, rust) | | | | 0.0044 | 0.0299 | |
| **rust blocks + pass** | | | | **0.0763** | **0.2832** | |

The six keys added in the last round were measured at `days=1882` only, so
their `days=28` columns are dashes rather than guesses. `aging` and `rework` both
need every story's cycle; the age threshold is priced first, so `rework`'s own
row is the marginal cost of the fold. The Python pays for these inside the same
`metrics()` call, so they are part of its 0.62 s `metrics_total`, not extra.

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
    ported keys, in-request cost         0.5164   18 keys   (at 85.3 %)
    rust, all 27 keys, one shared pass   0.2832              (see below)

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

## Complete: what the body carries, and what it still refuses

All 27 `metrics` keys, all 22 top-level keys. `--json` emits the Python's whole
body for the same store/window/level, and `--block`/`--blocks` still print any
single block for a diff. The last round added `stability`, `stacked_cascade`,
`vacation_blocking`, `sentinel_queue`, `sentinel_tail`, `aging` (the calibrated
thresholds), the `jira` summary dict, `rework`, `legend`, and the layer above the
metrics that Python builds in one chain:

    metrics() -> rules.templates() -> rules.rank() -> advice.attach()
              -> rules.attribute_at_stake() -> rules.cap_drill_down()

The order matters: `cap_drill_down` truncates each rule's drill rows to
`DRILL_CAP` (200), so the `metrics` dict the body carries is the *capped* one,
and the `suggestions` list is ranked twice — once measured, once with the
policy lab's contradictions demoted. Emitting any of those out of order would be
a different value, not a subset.

Three things it still refuses rather than approximates, and says so:

* `?repo=` scoping (`_repo_scope`). The binary has no `--repo`; given one it
  fails instead of answering the unscoped store.
* `policy_lab` comes from the artefact the server persists (keyed by store,
  calendar and window, `data/.cache/advice/<hash>.json`). If it is absent the
  binary fails: the Python would run the calibrated simulation, which this port
  does not implement.
* A malformed tenant calendar is an error here. The Python falls back to
  wall-clock hours and carries `calendar_error`; this binary will not silently
  price a calendar it could not read.

Nothing else in the payload is missing, and the "not ported" stderr list is now
empty (`Built::missing`); it stays in the binary so a future gap is named
instead of shipped as a placeholder.

The sentinel path is **populated** in these diffs, not just exercised empty: the
store's own user was marked as the sentinel (the `sentinel` attribute on their
2,787 `pr_approved` events, the same flag ingest writes from
`review.sentinel_slugs`). That turned `sentinel_queue` from 0 to 1,504 waits
(74 at `days=28`), and the four whole-body configurations stayed at 0
differences. It also found a real type bug the empty path could not: Python's
`round(sum(...), 2)` over an empty tail is the **int** `0`, so a measured-empty
`sentinel_tail` emits `0` where the port emitted `0.0`.

## Equality target: the parsed value, not the bytes

A block is equal when its return value matches the Python function's on the same
store, window, level and caps: the same keys and nesting, the same types, the
same rows **in the same order** (so the same PRs and people by identity), nulls
and empties where it emits them, and numbers equal after the Python's own
rounding (or within 1e-9 relative where it does not round). `semantic_diff.py`
implements exactly that and is the check; it walks lists positionally, so an
order change is a failure, not a tie.

`block_dump.py` prints one Python block's return value; `--block <name>` prints
the rust one. All twenty-nine, re-diffed at both windows after the last change to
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
| stability | 94 | 0 / 0 |
| stacked_cascade | 76 | 0 / 0 |
| vacation_blocking | 0 | 0 / 0 |
| sentinel_queue | 1,504 | 0 / 0 |
| sentinel_tail | 0 (measured, threshold 44.75 h) | 0 / 0 |
| aging (the rule thresholds) | 0 | 0 / 0 |
| jira (the summary dict) | 0 | 0 / 0 |
| rework | 369 | 0 / 0 |
| legend | 79 | 0 / 0 |

The row counts are the days=1882 window; the days=28 counts differ (e.g.
`comment_tax` 1,808, `rework_loops` 543, `yield` 25 — a 28-day window has fewer
than the 10 deliveries a rate needs there, and both sides say so with
`rate: null`).

`stale_prs` reads the rows `delivery_list` built — the same builder, not a
second walk — so the rule and the delivery page cannot quote a different fact.

`point_churn` and `refinement_cost` are ported and equal, but they are the one
place the port is *slower* than Python at the same work: at 1-4 ms the per-call
constant is the whole signal (0.0026 vs 0.0012 and 0.0039 vs 0.0022 when they
were first written). They stay in the body because a complete body is the point;
no rule reads them in the hot path.

The whole body, all four configurations (`days` 28 and 1882 × `level` team and
person), diffed with `semantic_diff.py` after dropping `generated_at`: 0
differences each. `generated_at` is the request clock, taken from the Python
body and passed with `--generated-at`.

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
  twenty-nine diffs stayed 0.
* **per-PR facts and the survival fit are built once per request.** The Python's
  `_PrFacts` and `pass_.survival()` are per-request memos; `src/facts.rs` and
  the substrate's `OnceCell` are the same memos, so `cycle_time` and `survival`
  pay one Kaplan–Meier fit and eight blocks share one event scan per PR.

* **the whole store's cycles derived once, and read by both ticket aggregates.**
  `rework` and the aging thresholds both walk every story (2,361), which is
  `O(stories)` cycle derivations each. The Python memoises `_cycle` per `Story`,
  so it pays once too; here the memo is `Substrate::all_cycles` (`OnceCell`) and
  the second block reads it for free: `rework` 0.020 -> 0.003 s once `aging` has
  built the map.
* **one scan of a story's status history for all three stability rates.** The
  lens asks `_status_flips` three times per story (`reopen`,
  `failed_verification`, `review_bounce`); the fold derives the three counts in
  one pass over the already-sorted events (same algorithm, one pass instead of
  three dict lookups per story).
* **one segment priced, not eleven.** `jira.segment_cohort` prices every
  segment of every story and the aging threshold reads one key
  (`review_rounds`). `aging::review_segment_cohort` prices that one:
  `O(11 x stories)` -> `O(stories)` calendar calls in that block.
* **the sentinel tail reads the court's own interval order.** The Python sorts
  each PR's intervals (`sorted(intervals, key=start)`) inside the loop; the
  substrate's per-PR lists are already in start order, so the reversed walk is
  the same order without the sort (`O(prs x k log k)` -> `O(prs x k)`).
* **store-scoped inputs hoisted out of the request.** The Python's bundle caches
  the ticket layer, the thread rows and the PR sizes per store version;
  `payload::Inputs` is that split, so `--repeat` measures the request rather
  than re-reading 96,805 attribute blobs per run.

The rest is language and container (typed rows instead of dicts, a `BTreeMap`
where the Python scans a list): real, and the reason the walk is 3.4x.

## Shipping shapes: what a call would cost

Per request at days=1882, from the numbers above plus the bridge costs measured
on this branch (a 1.2 MB document across pyo3 and across a pipe: 0.02 s and
0.03 s):

| shape | per request | note |
|---|---|---|
| pyo3, court resident in the extension | 0.15 s | 0.127 warm body + 0.02 marshal; the court never crosses as a Python object — it is an opaque handle the extension owns, and only the body crosses |
| pyo3, court rebuilt per call | 0.50 s | the 0.33 s load per request, plus the 0.152 s body and the marshal |
| sidecar, fresh process per call | 0.50 s | rebuild + start + JSON out; now close to the 0.574 s Python it replaces, still not a win |
| sidecar, long-lived (court resident) | 0.17 s | same as pyo3 with 0.01 more for the pipe |
| batch mode, N windows one process | 0.22 / 0.17 / 0.15 s at 4 / 10 / 50 | amortises the store-scoped load; for a dashboard that wants several windows at once, not for one page |

The crossover: the bridge costs 0.02 s (pyo3) or 0.03 s (JSON) per request,
which is 16 % / 24 % of the warm 0.127 s and 3.3 % / 5.0 % of the cold 0.60 s.
The port covers the whole request, so the bridge is paid by all of it — but at
this speed the bridge is a larger share than it was, which is the honest tension
of a faster backend.

I would pick **pyo3 with the court resident** (0.15 s). If the service must not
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
| envelope: `ok` through `dataset`, `sample`, `targets` | emitted and equal |
| metrics (27 keys, capped the way the payload caps them) | 27 ported, 0 absent |
| rework, suggestions, at_stake, note, tenant, calendar_id, repo, legend | ported and equal |
| `policy_lab` | read from the artefact the server persists |

`--json` emits the Python's whole body, with 0 semantic differences in all four
configurations. The binary still names anything it cannot port on stderr
(`Built::missing`), which is now empty; `repo` scoping, the policy-lab
computation and a broken calendar are the three loud failures listed above.
`compare.py` (the byte comparator from the earlier phase) is kept for the
record but is not the judge: byte identity was never the goal.

## Why the DuckDB crate is not used

The store is written by DuckDB 2.0.0 (storage version 999). The newest duckdb
crate on crates.io bundles DuckDB 1.2.1, and its reader stops at storage
version 65:

    Error: unable to open database: IO Error: Trying to read a database file
    with version number 999, but we can only read versions between 64 and 65.

So this crate links the official DuckDB 2.0.0 shared library and speaks its C
API (`src/duck.rs`: open read-only, query, chunk/vector reads). Get the library
with `tools/fetch-duckdb.sh` (it defaults to `<repo>/duckdb`, the directory both
build scripts resolve when `MSP_DUCKDB_DIR` is unset), then either run
`rust/msp-insights-py/build.sh` or:

    cargo build --release          # build.rs links the default and bakes in an rpath
    # or: export MSP_DUCKDB_DIR=/path/to/libduckdb-dir && cargo build --release

## Modes

    msp-insights --store S --probe        # counts + library version
    msp-insights --store S --load         # open + court reconstruction, timed
    msp-insights --store S --court-dump   # one line per interval
    msp-insights --store S --json --timing \
        [--generated-at ISO] [--repeat N] [--service-root DIR] [--data-dir DIR]
    msp-insights --store S --block <name> [--repeat N --timing]
    msp-insights --store S --block templates --metrics-file m.json --level person
    msp-insights --store S --blocks [--days N]
    msp-insights --store S --calendar-id       # the fingerprint the body carries

`--load` is the like-for-like partner of `_analysis_bundle`: no request, no
blocks, no JSON. `MSP_LOAD_TIMING=1` prints the phase split above.
`--block` prints one ported block so it can be compared with the Python
function's own return value instead of through the payload; `--blocks` prints
them together and reports the pass and each fold.

`--service-root` must point at the checkout the service runs from, because the
advice-cache key includes the calendar config's path; `--data-dir` is the
tenants directory (the store's own directory by default), where the tenant
calendar and `.cache/advice` live. `MSP_BUILD_TIMING=1` prints the per-key split
of one body build.

`--block templates --metrics-file` runs the suggestion templates over a metrics
document instead of the store's own: it is how the rule ids this store never
triggers (a sentinel queue, a vacation, an SLA breach) are diffed against the
Python's `templates` on the same input, and how a template edit is checked
without a store.

## Drill-down row order

Every metric that lists rows uses `rules._drill_order`, whose key is total but
caller-defined: impact descending, then affected, then the row's id/key/
object_id, then person. Rebuilding it from that same key is not optional — a
per-person row tied on the object id was ordered by insertion until the fix
landed, and the semantic diff would blame the port for it.
