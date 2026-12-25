# The row pipeline: push, select, emit

A design for the remaining structural problem in the port: every metric builds
its full drill-down row list, ~90 % of it is discarded one pass later, and the
discarded part is the peak memory of the whole request.

This document is the design, the constraints it has to keep, and the order to
build it in. It is deliberately not code yet.

## The problem, measured

Peak RSS of `msp-insights --json --days 1882`, sampled per phase
(`VmRSS` every 2 ms, cross-checked with `ru_maxrss`):

```
court load       239 MB
store inputs     322 MB   (jira, threads, sizes)
metrics()        457 MB   <- the peak
end of body      458 MB
```

`metrics()` is where it happens, and it is not the JSON writer: the body is
streamed already (`json::Out`), so nothing is duplicated at the end. The peak
is **41,028 uncapped drill-down rows** (v0.57.1 store, days=1882; 38,270 before
the sentinel flag added `sentinel_queue`'s 1,504):

| | |
|---|---:|
| rows built across the 27 metric keys | 41,028 |
| encoded size, uncapped | 12.8 MB |
| encoded size after the cap | 1.23 MB |
| memory as `serde_json::Value` objects | ~135 MB |
| cost per field | ~235 bytes |

For comparison, the same rows in Python cost ~52 MB: a dict shares its `str`
keys and values with nothing, but it also has no per-node map overhead. The
port's rows are `serde_json::Map<String, Value>` — a `BTreeMap` node, an owned
`String` key and a 32-byte `Value` per field — which is why a 12.8 MB document
costs 135 MB while it is alive.

The same shape exists in the Python: `metrics()` builds the full rows, then
`cap_drill_down` throws away everything past the prefix the page renders.

## Why the current shape exists

`metrics()` returns one dict whose blocks each carry `rows`. Those rows serve
four consumers:

1. **the block's own numbers** — `n`, medians, shares, `affected` counts — are
   derived by walking the same rows;
2. **the rule layer** — `templates()` reads rows for examples and affected
   lists;
3. **`cap_drill_down`** — keeps the top 200 rows per rendered scope, by a
   per-metric selection key, and re-sorts the survivors into the metric's wire
   order;
4. **the body** — the capped rows are what ships.

The cap runs after the suggestions because it needs their scopes. That is the
cycle: rows → numbers → suggestions → scopes → which rows to keep. It looks
like it forces the full list to exist, but it does not — see below.

## The proposal

A push pipeline with registration, where the item is a typed row and JSON only
exists at the edge.

```
producer (block)  --Item-->  sinks (consumers)
```

### Items

An item is the row's data, not a JSON node:

```rust
struct Item {
    drill:  DrillKey,   // (-hours, not affected, id, person)  -- wire order
    render: RenderKey,  // (not affected, -impact)              -- selection
    scope:  Scope,      // ("person", p) / ("sprint", s) / team
    fields: SmallVec<[(FieldId, Scalar); 12]>,  // what the row carries
}
```

`Scalar` is `Str(&str) | I64 | F64 | Bool | Null`; `FieldId` is a closed enum
per metric. The keys are computed **once per item**, not once per comparison —
the same lesson `drill_order` already learned (`51f6c58` and the O(n log n) →
O(n) key-build change).

### Sinks

A sink is registered on the producer before the scan and is fed every item:

```rust
enum Flow { Continue, Enough }

trait Sink {
    fn feed(&mut self, item: &Item) -> Flow;
    fn wants_all(&self) -> bool;      // aggregates: true; selections: false
}
```

* **AggregateSink** — never says `Enough`. Sums, counters, and the numeric
  series the exact statistics need (`median`, `p90` are exact in the Python, so
  they stay exact: 5,686 `f64` is 45 KB, not a problem).
* **TopKSink(cap)** — a bounded heap under `RenderKey`; `Enough` when it holds
  `cap` items and the new one ranks worse. This is the team-scope drill.
* **TopKPerScopeSink(cap)** — the same, one heap per scope seen on the way. The
  scope is a field of the item, so this needs nothing from the suggestions.
* **CountSink** — `rows_total`, `rows_affected`, and per-scope totals, for the
  honest denominators.

### Producers

A producer is the existing block's loop, rewritten to build `Item`s and feed
them instead of pushing rows into a `Vec<Json>`. It ends when the data ends; it
does **not** stop when the selections are satisfied, because an aggregate sink
is always attached. `Flow::Enough` is a retention signal, not a traversal
signal.

This is the one correction to the obvious "stop when all consumers have
dropped": in this pipeline the aggregates consume every item, so the scan
always runs to completion. Early stop buys *memory*, not *work*. A producer
that stopped on the first `Enough` would silently truncate `n`, the medians and
the `affected` counts.

### Emission

When the scan is done, the suggestions exist (they needed only the aggregates),
and `cap_drill_down` becomes the emit step rather than a post-processing pass:

1. for each metric, the kept set is `team_topk ∪ (scope_topk for every scope a
   rule names)`;
2. the survivors are sorted by `DrillKey` — a total order, so sorting only the
   survivors equals taking their positions in the full drill-sorted list;
3. each survivor is written as JSON through `json::Out`, then dropped.

No full row list is ever materialised; JSON exists for 1.23 MB of output, not
12.8 MB of input.

## Semantics that must not move

The port's whole value is that these are the reference's semantics, not a
re-derivation. From `analysis/rules.py` (v0.57.1):

```python
# selection, per metric (impact differs by metric)
_render_key(row, metric) = (not row.get("affected", False), -_drill_impact(row, metric))
_render_prefix(rows, metric, cap) = heapq.nsmallest(cap, rows, key=_render_key)

# wire order, total
_drill_order(row) = (-hours, not affected, id, person)

# what the cap keeps, per metric
kept = team_prefix ∪ { prefix of rows matching person:p  for p in scopes }
kept.sort(key=position in the full drill-sorted list)
block["rows_total"]    = len(rows)
block["rows_affected"] = sum(row.affected)
block["rows_scopes"]   = {"person:p": {"total": n, "affected": k}}
```

Three invariants follow, and each has already bitten this port once:

* **the kept set must be exactly the prefix the page draws** — a heap that
  compares on a partial key will keep a different 200;
* **the wire order is total** — `person` is the last term because a per-(person,
  PR) row ties on everything else (`tests/test_drill_order.py`);
* **the counts are over the full stream** — `rows_total` and `rows_affected`
  are what the drill-down says ("showing the first N of M"), so they cannot be
  taken from the survivors.

## Worked example: `reviewer_responsiveness`

6,268 rows at days=1882 (the largest is `comment_tax` at 7,566), and its scope
is a person — it exercises everything:

* producer: the review episodes (already in the substrate) → one `Item` per
  (person, PR) episode with `scope = person:<p>`, `render = (not affected,
  -hours)`, `drill = (-hours, not affected, object_id, person)`;
* sinks: `AggregateSink` (review_n, medians, `unrequired_*`), `TopKSink(200)`,
  `TopKPerScopeSink(200)`, `CountSink`;
* emit: union, sort by `drill`, write.

If the machinery holds here it holds for the rest: the other row producers are
the same shape with a different item and key.

## Migration order

One metric at a time, each gated by the same checks:

1. `reviewer_responsiveness` (6,268 rows, person scope) — **done**, see below;
2. `comment_tax` (7,566 thread rows, no scope heap) — needs the tiebreak below;
3. `stale_prs` + `delivery_list` (the only cross-metric row dependency:
   `stale_prs` reads the rows `delivery_list` built — one producer, two
   consumers);
4. the sprint/story blocks (`carry_over`, `sprint_delivery`, `jira_conformance`,
   `sentinel_queue`, `worklog_cross_check`, `rework_loops`, `pr_size`, …);
5. the aggregate-only keys (`cycle_time`, `survival`, `yield`, `flow_efficiency`)
   need no items — they never materialise rows.

Keep the existing block functions until the last step: `block_dump.py` compares
a block's return value, and it stays the per-block oracle while the streaming
path is built beside it. Drift between the two is invisible until the body
diff catches it, so both are run at each step.

## Gates

Every step:

* **block diff 0** — `block_dump.py --block X` vs `--block X`, both windows;
* **body diff 0** — the four configurations (days=28/1882 × team/person),
  `generated_at` dropped, parsed-value comparison with type equality;
* **peak RSS before/after** — the number this exists to move;
* **time before/after** — the win here is expected to be small; the change must
  not cost time.

## Progress, measured

Every step is gated on the same four-config body diff (0 at each), the per-block
diffs (0 at days=28 and 1882), and kept ids **and order** equal to the reference.

| step | what | peak RSS | body build | rows no longer materialised |
|---|---|---:|---:|---:|
| — | value path | 444 MB | 0.330 s | — |
| 1 | `reviewer_responsiveness` | 428 MB | 0.320 s | 3,286 |
| 2 | `comment_tax` (+ `seq` tiebreak) | 413 MB | 0.290 s | 7,366 |
| 3 | the eight PR-row metrics | 365 MB | 0.238 s | 16,541 |
| 4 | the story/Jira family | 349 MB | 0.217 s | 7,698 |
| 5 | `delivery_list` → `stale_prs` (one walk, two consumers) | 349 MB | 0.207 s | 0 (20 rows) |

After step 5 no row list is materialised at all, and
the peak is the court itself (~300 MB of the 349). The rows are no longer where
the memory is; the substrate is — see `docs/court-and-folds.md`.

## The fused PR pass

The eight PR-row metrics (`time_to_first_review`, `cycle_time`,
`flow_efficiency`, `survival`, `rework_loops`, `pr_size`, `rebase_waste`,
`conformance`) now share one `metrics::cohort` walk in `src/prpass.rs`. Each
metric keeps its own accumulator state, selection key and emitted fields; the
shared walk owns only the traversal and one event scan per PR (the first review,
the attribution candidate, the flow touch counts against the PR's active spans,
and the rebase lost-approval causes). The finish step (`*_emit`) builds the
block numbers and the bounded row set in the same body order as before, and the
per-metric `--block` path still runs its own loop over the same fold.

Measured on the store at days=1882 (medians of three, `MSP_BUILD_TIMING=1`):

| | before | after |
|---|---:|---:|
| sum of the eight timers | 23.6 ms | 22.4 ms (pass 15.7 + finishes 6.6) |
| whole body build | 0.138 s | 0.138 s |

The fusion is a real but small win on the eight's own work (~1.2 ms, 5 %),
almost all of it one event pass where there used to be two and the two
`Vec<&Event>` touch collects that are now counts. It is not visible in the whole
body: the eight are about 16 % of 139 ms and run-to-run noise is ±4 ms. An
instrumented pass shows where the rest is: `flow_pr`'s interval scan is 6.0 ms
of the 16.1 ms pass — 34,721 `Interval::hours()` calls, each a format-and-parse
`pyr`. Caching the rounded hours on the interval is the next lever, and it is a
model change, not a metric one.

## One producer for the eight PR-row metrics (`8ac9cfa`)

The eight PR-row metrics now share one cohort walk (`src/prpass.rs`): per PR it
does the shared work once — one facts lookup, one interval scan, one event scan
answering first-review, flow touches and rebase causes — then feeds each
metric's own fold. Each keeps its selection key, counters and fields; nothing
else joined.

Measured honestly: the eight metrics' own timers go 22.8 → 22.4 ms, and the whole
body stays at 0.138 s — below the body measurement's ±4 ms noise. The duplications
the fusion removed (cohort collection, two `Vec<&Event>` collects, one of three
event passes) were simply not where the time was.

It was kept for the shape, not the speed: the eight metric modules no longer
carry a cohort loop and the per-PR predicates have one implementation. Its real
value was diagnostic: the instrumented pass showed that 6.0 of its 16.1 ms was
34,721 `Interval::hours()` calls, each a `pyr` format-and-parse. Caching the
rounded hours at load (`8348089`) then took the pass 16.2 -> 11.0 ms and the body
0.138 -> 0.127 s — a request makes **103,493** `hours()` calls, and they were all
doing format-and-parse.

## Step 1, measured (`reviewer_responsiveness`, commit `fe65c57`)

| | before | after |
|---|---:|---:|
| rows build for the block | 6,268 | 6,268 |
| rows retained | 6,268 | 2,982 (200 team + 200 per person × 14 reachable) |
| peak RSS, whole body | 444 MB | 428 MB |
| body build | 0.330 s | 0.320 s |

Both gates at 0 (block diff at 28 and 1882; body diff at four configurations),
kept ids and their order identical to the reference, counts identical. The peak
moved 17 MB, not the ~100 MB the rows cost, because this metric's team prefix
plus its per-person prefixes still retain 2,982 rows — the machinery is correct
and the *scope breadth* is what limits the win.

### What step 1 found: the wire key is not always total

`comment_tax` has 7,566 rows but only **2,001 distinct wire keys** — 1,302 tie
groups, the largest 52 rows — because thread rows carry the PR's `id` and have
no `person`, so `(-hours, affected, id, person)` ties. The reference's order
there is the stable insertion order. Any heap or sort on that key therefore
needs a **sequence number as the final tiebreak**; the design's "the wire order
is total" holds only for per-PR and per-person rows. This is a required
addition before step 2, not a detail.

## Expected effect

| | now | after |
|---|---:|---:|
| rows materialised at peak | 41,028 | ≤ 200 × scopes |
| row memory | ~135 MB | a few MB |
| peak RSS | 444 MB | ~320 MB |
| peak vs Python (400 MB) | worse | better |

Time: neutral to slightly better. The uncapped rows are not serialised today
(the cap runs first), so the saving is allocation, not encoding — the 12.8 MB
figure is what the rows *would* cost if emitted, not work being done twice.

## Risks

* **Selection drift.** A heap with the wrong comparator keeps a plausible but
  different set; only the body diff sees it. Pin the kept set for one metric
  with a test that names the expected ids.
* **Count drift.** `rows_total`/`rows_affected`/`rows_scopes` must be counted
  before retention; a sink that counts what it kept is wrong by construction.
* **Cross-metric rows.** `delivery_list → stale_prs` is a real dependency and
  must be one producer with two consumers, never two producers.
* **Two implementations.** During migration both paths exist; a divergence is
  silent until a diff runs, so the diffs run at every step, not at the end.
* **Exact statistics.** Medians stay exact by keeping the numeric series; a
  sketch would change answers and is out of scope.

## Alternatives considered

* **Cap earlier with a heuristic (stop at 200 immediately).** Not exact: the
  cap is per scope, and a row that ranks 201st for the team can be first for a
  person. Would change the payload.
* **Two passes (aggregate pass, then a filtered row pass).** Correct, but pays
  the block's walk twice; the bounded-heap single pass gets the same memory
  with the same traversal.
* **A more compact `Json` representation (`Vec<(Box<str>, Json)>` rows).**
  Helps ~2-3×, still keeps every row alive, and touches every block anyway —
  the wrong axis.
* **Interning the court's interval strings.** Worth doing on its own (the
  court is 239 MB), but it is orthogonal: it does not touch the 135 MB of rows.
