# 96 — The flexible query layer: two protocols

Status: **design revision 4, delta-confirmed. Phases 0/1/2 and joins/clip are
implemented in full (v0.44.0 core + tools, v0.45.0 rows/absence/joins/clip,
v0.46.0 point/compare, v0.47.0 S9, v0.47.1–v0.47.2 the query QA passes; QA-confirmed with two label nits).** `docs/review-96.md` found five critical gaps; every finding in
that review is resolved below (§17 maps them). No implementation.

Two protocols, deliberately separate:

- **P1, the tool protocol** — how the model talks to the plugin (`describe`,
  `query`). Closed JSON, validated at the tool boundary, a small envelope, and
  the **plugin-side title augmentation**.
- **P2, the wire protocol** — how the plugin talks to the service (`GET
  /api/query/catalog`, `POST /api/query`). The authoritative grammar, the
  registry, execution, limits.

They share **one AST**. P1 is a projection of P2: the plugin adds no metric
semantics, no arithmetic and no defaults — only the configured tenant, the wire
version, the byte cap, the catalog cache, the mechanical summary, and the titles
it alone can see.

## 1. The test that failed

A lead asked:

> "What is one reviewer's WIP and the wait on them at the 50th, 75th and 85th
> percentile?"

The 11-tool catalogue could not answer it: `people` has mean WIP and median wait,
`reviews` is process-wide, `raw` cannot reach the 1.1 MB insights payload, and the
answer required a throwaway script calling the episode function by hand.

Measured: 8,968 review-wait episodes over 67 people in 0.04 s once the bundle is
warm (build 1.57 s). The data and compute were never the problem; the surface was.
**Implemented in v0.44.0:** the same question is one `query` call, 1,612 B, with
p50/p75/p85 for both metrics.

## 2. What the bundle already holds

Built once per (tenant, store stamp, calendar), shared by every request.

| slot | grain | live size |
|---|---|---:|
| `court.intervals` | PR × holder × phase × **time span**, with roster, pending, approved, author-debt, ready, CI, abandoned, per-holder business hours | **32,237** |
| `court.prs` | PR header + events + commits + intervals | 2,574 PRs, 16,605 commits, 5,545 pushes |
| `jira.stories` | story + events + PR links + cycle memo: state, points, epic, issue type, target window, assignee/reporter, links | 2,320 |
| `jira.sprints` | dates, length, goal class, committed/adopted, done by close, carry | 106 |
| `jira.epic_objects` | epic key/state/timestamps; **151 distinct `epic_key` values exist against 71 epic objects** | 71 |
| `threads` | review threads with kind, outcome, classifier, severity, anchor | 12,938 |
| worklogs | `worklogged` events with seconds and logger | 14,368 |
| `sizes` | diff lines when captured | optional, partial |
| `benchmarks` | segment cohort p50/p85 thresholds | derived |
| annotations | intervention windows (separate read) | 0 on this store |

Not in the bundle: titles (plugin file, §8), comment text (never), target/link
facts (fields exist, **not ingested** on this store: 0 of 2,320 stories carry
either).

## 3. Shapes and capabilities

**Five response shapes** cover all ten question shapes; the rest are declared
capabilities. `distribution` is not a shape: quantiles are aggregates.

| # | question shape | expressed as | capability |
|---|---|---|---|
| S1 | aggregate by dimension | `shape: aggregate` | — |
| S2 | distribution / quantiles | `shape: aggregate` with quantile aggs | — |
| S3 | bucketed series | `shape: series` | `bucket` |
| S4 | point-in-time / overlap | `shape: point` | `at` (default snapshot) |
| S5 | entity rows / timeline | `shape: rows` | `entity` + `fields` |
| S6 | compare | `shape: compare` | same-cohort compare |
| S7 | joined dimensions | any shape | dimension `join` + `fanout` |
| S8 | absence predicate | any shape | boolean dimension in `filters` |
| S9 | correlation / histogram / threshold | aggregate (phase 4) | `corr`/`histogram`/`reference` |
| S10 | survival / censoring | any metric shape | per-metric `cohort` |

S9 is specified in §7.9 but deferred to phase 4; v1 ships S1–S8 and S10.
The four capabilities are joins (S7), absence (S8), S9 and cohorts (S10);
`window_kinds` is a metric property and the query selects one, not a capability.
Survival curves stay in the digests.

## 4. Design principles

1. **One AST, two projections.** The plugin forwards; it does not interpret.
2. **The registry owns semantics**, and every metric has a **sample emitter**
   proved against the page function that defines it (acceptance 2, §13).
3. **Closed vocabulary.** No SQL, no expressions, no free-form paths.
4. **Push computation down.** Filters before joins; joins before aggregation.
5. **Explicit hard semantics.** Fan-out, window kind, cohort, clipping, absence
   and compare populations are declared in the metric and echoed in the block.
6. **No number without its population.** Every aggregate carries `n` and
   `n_basis`; below `min_n` the value is null with a reason.
7. **Digests stay** for narrative and inference.
8. **Read-only.** POST is transport; no writes, no jobs, no LLM.
9. **Titles are plugin-side** and never reach the service.

GraphQL is a projection language without standard aggregation, grouping or
quantiles; expressing this design in it would recreate the registry inside
resolvers. **GraphQL is out, including as a later facade.**

## 5. The registry

The registry is the contract and the safety boundary. It is **seeded** from the
three existing catalogues but is not identical to them:

- `analysis/trend.py` — 11 series ids with units and `min_n`; the quantile is
  baked into the id (`cycle_median`, `cycle_p85`) and it yields points, not
  samples;
- `rules.metrics()` — 27 hand-written blocks with their own cohorts inside each
  function; `jira.metrics()` merges into the same dict;
- neither yields the **samples** a generic aggregate needs.

Therefore every v1 metric gets a **sample emitter** plus an equality test against
the block the page renders. "Agreement is structural" was false and is not claimed
here.

### 5.1 v1 metric set (ten metrics, phase 0)

| metric | sample | window_kinds | cohorts (default) | equality source |
|---|---|---|---|---|
| `review_wait` | episode | overlapped, closed_in | completed, open (completed) | `rules.reviewer_responsiveness` |
| `author_wait` | episode | overlapped, closed_in | completed, open (completed) | the author side of the same function |
| `wip` | gauge_day | sampled | gauge_day, snapshot (gauge_day) | interval overlap; its `mean` equals the queue series' mean WIP, quantiles have no page equivalent |
| `in_flight_age` | snapshot | sampled (snapshot) | all (all) | `aging.in_flight` |
| `cycle` | pr | created, closed_in | completed, open (completed) | `rules.cycle_time` |
| `segment_hours` | story segment | created, closed_in | completed, open (completed) | `jira.segment_hours` |
| `throughput` | pr/story | closed_in | completed (completed) | cycle cohort / sprint delivery |
| `first_review` | pr | created, closed_in | completed, open (completed) | `rules.time_to_first_review` |
| `rounds` | pr | created, closed_in | completed (completed) | `rules.rework_loops` |
| `story_count` | story | created | all, completed, open (all) | `jira.cohort` |

Each emits samples with a stable `sample_id` (so `count_distinct` is possible), a
unit and a basis; a count may have `min_n: 0` because a zero is exact. `queue_wait`
is deferred to phase 2 if the corpus needs it.

### 5.2 Metric record

```yaml
review_wait:
  label: Review wait (a reviewer's ball)
  description: Hours a PR sat with a reviewer; not PR opened → merged (cycle).
  unit: h
  basis: business              # preferred; the response reports the actual basis
  sample: episode              # episode | interval | pr | story | sprint
                               # | thread | worklog | handover | gauge_day | snapshot
  sample_id: [person, pr]
  window_kinds: [overlapped, closed_in]  # created | overlapped | closed_in | sampled
  clip: false                  # default; see §11.2
  cohorts: [completed, open]
  censored_cohorts: [open]
  default_cohort: completed
  default_filters: {required: true}   # unrequired episodes are not blame
  min_n: 5
  dims: [person, person_kind, role, repo, pr, ticket, required, state]
  aggs: [count, count_distinct, mean, p50, p75, p85, p90, max]
  default_aggs: [count, mean, p50, p85]
  n_basis: samples             # samples | joined_rows | buckets
  computes: rules.reviewer_responsiveness
```

A gauge metric declares its daily samples explicitly:

```yaml
wip:
  unit: items
  sample: gauge_day
  window_kinds: [sampled]
  min_n: 5
  cohorts: [gauge_day, snapshot]
  default_cohort: gauge_day
  aggs: [count, mean, p50, p75, p85, last]
```

`field_pending` lives on **dimensions**, not on metrics: whether the store ever
saw targets or links is a store fact the server detects per query (§5.5).

### 5.3 Dimension record

```yaml
epic:
  type: string
  cardinality: high
  title_bearing: true
  multiplicity:
    pr: many               # via ticket_keys: 136 of 2,574 PRs carry >1 ticket
    story: one             # story.epic_key
  join:
    from: pr
    via: ticket_keys
    to: story.epic_key
    to_objects: epic_objects  # left join; unknown keys keep epic_state: "missing"
    fanout: primary         # default; explode allowed only with count_distinct
  field_pending: false    # default; the server detects the real value per store
```

Multiplicity is per dimension **and per sample kind**. **`epic`** is
multi-valued for PR samples (via tickets) and single-valued for story samples
(`story.epic_key`); **`sprint`** is multi-valued for stories across carries
(3,777 `sprint_added`, 1,969 `sprint_removed`) and single-valued for PR samples.
Default `primary` (first ticket's epic / the committed sprint); `explode` is
legal only where the dimension is many **and** only with `count_distinct`.
Every other dimension is single-valued per sample.

`primary` may undercount and is stated in the block; `explode` repeats samples and
is stated too. `split` is **removed**: dividing hours rewrites the sample and
biases every quantile.

### 5.4 Cohorts

One vocabulary; each metric declares which apply and which are censored:

| cohort | meaning |
|---|---|
| `all` | every sample the window selects, whatever its state (arrival counts) |
| `completed` | finished sample: merged/declined PR, done story, answered episode |
| `open` | unfinished at the snapshot; values are **elapsed so far** and censored |
| `gauge_day` | one sample per person per day inside the window |
| `snapshot` | the gauge value at the snapshot (current WIP, queue length) |

`window_kind` (created/overlapped/closed_in/sampled) selects samples in time;
`cohort` selects their state — they are orthogonal, not aliases. `open` is legal
when listed; it is labelled `censored: true`, and a completion metric that does
not list it rejects the request with `cohort_not_allowed`. Compare uses each
metric's declared cohort for both sides by construction (one `metrics` list), so a
cohort difference is not expressible in one call; ask two queries. The tool
schema's cohort string is described as "see `describe`"; the server derives the
allowed set from the registry.

### 5.5 Absence and pending facts

Boolean dimensions computed by the page's own functions:

`has_pr`, `has_target`, `has_links`, `merged_open`, `boundary_missing`,
`unobserved`, `abandoned`, `never_reviewed`, `required`.

`has_target` and `has_links` are **dimension** flags, and the server detects
per store whether the fact was ever ingested. A query using one on this store
returns the count **plus** `gaps:[{field:"target_end",why:"not ingested yet"}]`
and `block.pending: true`; "71 of 71 epics unplannable" is never presented as a
fact.

### 5.6 Aggregates

- `count` (samples), `count_distinct` (distinct `sample_id`), `mean`, `sum`,
  `min`, `max`, `last` (latest sample; the current gauge);
- quantiles `p50`, `p75`, `p85`, `p90`, `p95` — **nearest-rank**;
- phase 4: `corr`, `slope`, `histogram`, `share_over` (with `reference`).

`count`, `count_distinct` and `last` are exact and exempt from `min_n`; `mean` and the quantiles
use the metric's floor, so a one-point `snapshot` gauge still returns its current
value while its quantiles are null. `sum`/`mean`/quantiles are refused under an
`explode` join
(`fanout_not_allowed`); only `count_distinct` and dimensions are legal, because an
exploded sample is repeated. `n_basis` says whether `n` counts samples, joined
rows or buckets.

### 5.7 Buckets

`day` (UTC calendar day), `week` (Monday 00:00 UTC), `sprint` (its band),
`month`. Gap policy per request (`null`, `zero`, `drop`), default `null`.
Partial first/last buckets are flagged. Business-day series use the tenant
calendar and say so; wall-clock series say so. The response reports the actual
`basis`, which is `wall` when no calendar loaded, even if the metric prefers
business.

## 6. Protocol 1 — the tool protocol (model ↔ plugin)

### 6.1 `describe`

```json
{"what": "index", "name": "review_wait"}
```

`what` is one of:

- `index` (default): **metric families** (not 100 atomic ids) with unit, sample,
  `min_n`, dimension **names**, shape names, limits, `document_version`,
  `catalog_version`, and the plugin's `titles` state. ≤ 4 KB.
- `metric` + `name`: one metric record, its dimensions with join/fan-out, aggs,
  cohorts, `window_kinds`, defaults, two example queries.
- `dimensions`: names, types, join, cardinality, `title_bearing`, `field_pending`.
- `shapes`: the five shapes and the four capabilities (joins, absence, S9, cohorts) with one example.
- `entity` + `name`: the allowlisted fields of one row entity (`pr`, `story`, …)
  with types and units — so the model does not guess `owner` and retry.
- `values` + `name`: the ids for a high-value dimension: `person`, `sprint`,
  `annotation` (≤ 4 KB; if larger, the first 50 with a count). `sprint` returns
  each id with its start/end band; `annotation` returns its id, kind and window.
- `annotations`: ids, kinds, windows (empty on this store; says so).

### 6.2 `query`

```json
{
  "type": "object",
  "required": ["shape"],
  "additionalProperties": false,
  "properties": {
    "shape": {"enum": ["aggregate", "series", "rows", "point", "compare"]},
    "metrics": {
      "type": "array", "minItems": 1, "maxItems": 3,
      "items": {
        "type": "object", "required": ["name"], "additionalProperties": false,
        "properties": {
          "name": {"type": "string"},
          "aggs": {"type": "array", "items": {"type": "string"}},
          "cohort": {"type": "string"},
          "window_kind": {"enum": ["created", "overlapped", "closed_in", "sampled"]}
        }
      }
    },
    "entity": {"enum": ["pr", "story", "thread", "worklog", "sprint", "epic", "handover", "holder", "wip"]},
    "window": {
      "oneOf": [
        {"type": "object", "required": ["days"], "additionalProperties": false, "properties": {"days": {"type": "integer", "minimum": 1, "maximum": 3650}}},
        {"type": "object", "required": ["start", "end"], "additionalProperties": false, "properties": {"start": {"type": "string"}, "end": {"type": "string"}}}
      ]
    },
    "at": {"type": "string", "description": "ISO instant or \"snapshot\""},
    "bucket": {"enum": ["day", "week", "sprint", "month"]},
    "group_by": {
      "type": "array", "maxItems": 2,
      "items": {
        "type": "object", "required": ["dim"], "additionalProperties": false,
        "properties": {"dim": {"type": "string"}, "fanout": {"enum": ["primary", "explode"]}}
      }
    },
    "clip": {"type": "boolean", "description": "overlapped metrics only; default from the metric"},
    "filters": {
      "type": "object", "description": "dimension filters only",
      "additionalProperties": {
        "type": "object", "additionalProperties": false,
        "properties": {
          "eq": {}, "in": {"type": "array", "items": {}},
          "range": {"type": "object", "additionalProperties": false,
                    "properties": {"gte": {}, "gt": {}, "lte": {}, "lt": {}}},
          "exists": {"type": "boolean"}
        }
      }
    },
    "where": {
      "type": "object", "description": "rows shape: allowlisted field filters",
      "additionalProperties": {
        "type": "object", "additionalProperties": false,
        "properties": {
          "eq": {}, "in": {"type": "array", "items": {}},
          "range": {"type": "object", "additionalProperties": false,
                    "properties": {"gte": {}, "gt": {}, "lte": {}, "lt": {}}}
        }
      }
    },
    "compare": {
      "type": "object", "required": ["mode"], "additionalProperties": false,
      "properties": {
        "mode": {"enum": ["previous", "window", "annotation"]},
        "window": {"type": "object", "required": ["start", "end"], "additionalProperties": false,
                   "properties": {"start": {"type": "string"}, "end": {"type": "string"}}},
        "id": {"type": "integer"}
      }
    },
    "reference": {
      "type": "object", "required": ["metric", "quantile"], "additionalProperties": false,
      "properties": {"metric": {"type": "string"}, "quantile": {"type": "number"},
                     "population": {"type": "string"}}
    },
    "order_by": {"type": "array", "items": {"type": "string"}},
    "limit": {"type": "integer", "minimum": 1, "maximum": 25},
    "fields": {"type": "array", "items": {"type": "string"}},
    "min_n": {"type": "integer", "minimum": 1}
  }
}
```

Rules: `distribution` is gone (use aggregate + quantiles); `row_limit` is gone
(one `limit`); `filters` are dimensions only, `where` is rows only; `group_by`
carries an optional `fanout`; defaults are applied by the **server** and echoed
in the response.

The tool description carries two examples (the percentile question; "PRs waiting
> 40 h") and: *call `describe` when a name, field or value is rejected; never
fetch a page payload to post-process it.*

### 6.3 Model-facing response

```json
{
  "ok": true,
  "summary": "review_wait for DEMO/widget: n=241, mean 4.10 h, p50 1.20 h, p85 8.00 h (28 days).",
  "as_of": "2026-11-22T05:00:44Z",
  "window": {"days": 28, "label": "28 days", "start": "…", "end": "…"},
  "blocks": [{"metric": "review_wait", "shape": "aggregate", "rows_returned": 1,
              "rows_total": 1, "rows": [{"repo": "DEMO/widget", "n": 241,
              "mean": 4.10, "p50": 1.20, "p85": 8.00}]}],
  "titles": {"attached": 1, "rows": 211, "skipped": 0, "duplicates": 0, "file_age_h": 3},
  "caveats": [],
  "gaps": [],
  "truncated": false,
  "catalog_version": "2026-12-05.1",
  "document_version": 1,
  "server_ms": 12,
  "bytes": 640
}
```

`summary` is generated only for a **single-block** response; for `compare` it is
omitted unless both `n`s appear. It never contains a title. `window.label` follows
the QA convention: `days: 28` → `"28 days"` (not "4 weeks").

### 6.4 Errors

```json
{"ok": false, "code": "unknown_aggregate",
 "error": "unknown aggregate \"p99\" for review_wait",
 "path": "metrics[0].aggs[2]",
 "hint": "valid: count, count_distinct, mean, p50, p75, p85, p90, max",
 "valid": ["count", "count_distinct", "mean", "p50", "p75", "p85", "p90", "max"]}
```

The tool passes `code`, `path` and `valid` through (QA M13 showed why); it never
throws.

### 6.5 Budgets

- Wire payload ≤ **3,584 B**; the plugin's title allowance is **512 B**, total
  tool response ≤ **4,096 B**.
- `limit` ≤ 25 groups; a series may have ≤ 60 points, and if the complete series
  does not fit the byte budget a `budget` error names a coarser bucket (never
  silent down-sampling or trimming).
- Per block: `rows_returned`, `rows_total`, `points_returned`, `points_total`,
  `truncated`, `suppressed_omitted`. Envelope `truncated` is any-block.
- Suppressed rows (n < `min_n`) are returned for the first 3; beyond that they are
  dropped with `suppressed_omitted: n` so they cannot push out real rows.
- `describe` ≤ 4 KB, paginated by `what`/`name`.
- timeouts: 15 s transport, 2 s server budget with cooperative deadline checks.

## 7. Shape specifications

### 7.1 Conditional requirements

| shape | required | forbidden | defaults |
|---|---|---|---|
| `aggregate` | `metrics`, `window` | `at`, `entity`, `bucket`, `where` | `group_by: []`, aggs from metric, `window_kind` = metric default |
| `series` | `metrics`, `window`, `bucket` | `at`, `entity`, `where` | `group_by: []`, gap `null`, `window_kind` = metric default |
| `rows` | `entity`, `fields` | `metrics`, `bucket`, `at`, `window_kind` | window = all time, `limit: 20` |
| `point` | `entity` (holder/wip) | `metrics`, `window`, `bucket`, `where` | `at: "snapshot"` |
| `compare` | `metrics`, `compare`; `window` unless mode=annotation | `at`, `entity`, `bucket`, `where` | `group_by: []`, `window_kind` = `closed_in` when the metric has it, else the metric default |

### 7.2 S1/S2 — aggregate and quantiles

```json
{"shape": "aggregate", "metrics": [{"name": "review_wait", "aggs": ["count", "mean", "p50", "p85"]}],
 "window": {"days": 28}, "group_by": [{"dim": "repo"}], "order_by": ["p85"], "limit": 10}
```

Response block:

```json
{"metric": "review_wait", "shape": "aggregate", "unit": "h", "basis": "business",
 "sample": "episode", "cohort": "completed", "window_kind": "overlapped",
 "window": {"start": "2026-10-25", "end": "2026-11-22"},
 "clip": false, "straddling_n": 13, "fanout": [], "min_n": 5,
 "n_basis": "samples", "rows_returned": 3, "rows_total": 3,
 "columns": ["repo", "n", "mean", "p50", "p85"],
 "rows": [{"repo": "DEMO/widget", "n": 241, "mean": 4.1, "p50": 1.2, "p85": 8.0}]}
```

Numbers here are illustrative **review-wait** values; the design's earlier
cycle-time copy was a mis-paired label and is gone. Rules: group empty after
filtering → omitted; `order_by` a returned column; tie-break group keys ascending;
suppressed rows per §6.5; `clip` and `straddling_n` make the window rule visible.

### 7.3 S3 — series

```json
{"shape": "series", "metrics": [{"name": "review_wait", "aggs": ["p50", "p85"]}],
 "window": {"days": 90}, "bucket": "week", "group_by": [{"dim": "repo"}]}
```

Block: `bucket`, `gap`, `basis`, `series: [{group, points_total, points_returned,
points:[{start,end,n,p50,p85}]}]`, `partial_first`, `partial_last`. Rules:
alignment; partial buckets flagged; per-bucket `min_n`; more than 60 points per
series is a `budget` error naming a coarser bucket — a 3,650-day window at month
grain (≈121 points) is refused rather than silently down-sampled; business-day
buckets use the calendar. A series is either returned whole or refused; it is
never trimmed. With `group_by`, the byte cap binds before the point cap (about
five groups fit at 60 points each), so the server returns `budget` rather than a
partial set: ask for fewer groups or a coarser bucket.

### 7.4 S4 — point

```json
{"shape": "point", "entity": "holder", "at": "snapshot",
 "filters": {"pr": {"in": ["DEMO/widget#123"]}},
 "fields": ["pr", "tickets", "holders", "pending", "approved", "phase"]}
```

Response:

```json
{"shape": "point", "at": "2026-11-22T05:00:44Z", "requested_at": "snapshot",
 "as_of": "2026-11-22T05:00:44Z",
 "blocks": [{"entity": "holder", "snapshot": "2026-11-22T05:00:44Z",
   "rows_total": 1, "rows": [{"pr": "DEMO/widget#123", "tickets": ["DEMO-1"],
     "holders": ["AbCd"], "pending": ["AbCd", "EfGh"], "approved": ["IjKl"],
     "phase": "review", "stale_interval": false}]}]}
```

Rules: `at` defaults to `"snapshot"`; a future explicit instant is
`point_after_snapshot` (400) with the snapshot in the message. A point inside an
interval gap returns the **preceding** interval with `stale_interval: true` and
`gap_since` (95 such gaps across 87 PRs on this store), so "who had it last" is
answerable; if no preceding interval exists the block is empty with a reason.
`entity: wip` returns per-person holder counts at `at` by exact interval overlap.
This is not the page's `mean_wip` (a bucketed average), and a quantile of a daily
gauge has no page number to agree with; the block says which basis it used. No
quantiles, no window; `as_of` stays the snapshot.

### 7.5 S5 — rows

```json
{"shape": "rows", "entity": "pr", "window": {"days": 28},
 "where": {"waiting_hours": {"range": {"gte": 40}}},
 "fields": ["pr", "tickets", "state", "waiting_hours", "holders", "stale"],
 "order_by": ["waiting_hours"], "limit": 20}
```

Rules: one entity per call; `fields` from the entity allowlist (available through
`describe.what=entity`); `where` only on allowlisted fields; no comment text or
event `attributes`; `order_by` an allowlisted field or derived age; top-N only,
`rows_total` true population; no pagination in v1. Timeline: `entity: story`,
`fields: ["ts","activity","actor","state"]`, `order_by: ["ts"]`.

Field names are standardised on the store's names (`waiting_hours`, not
`waiting_h`). The example row is a single unassigned wait of exactly 40 h.

### 7.6 S6 — compare

```json
{"shape": "compare", "metrics": [{"name": "review_wait", "aggs": ["p50", "p85"]}],
 "window": {"days": 28}, "compare": {"mode": "previous"}, "group_by": [{"dim": "repo"}]}
```

Response: `left`, `right` (each a full block with its own `window`, `n`, `clip`,
`straddling_n`), and `delta` with `n_left`, `n_right`. Modes:

- `previous` — same length immediately before; relative windows end at the
  snapshot;
- `window` — explicit `{start,end}`;
- `annotation` — before/after an annotation id; `window` **forbidden**;
  `describe.what=annotations` lists ids; an annotation extending past the
  snapshot is clipped with a caveat; this mode is untestable on this store.

Rules: `left` is always the older/before side and `right` the newer/after side —
`previous` puts the previous window on the left and the current on the right;
annotation puts before on the left and after on the right; `delta` is
`right − left`. The metric cohort applies to both sides; groups align by key,
missing = null (not zero); delta null if either side below `min_n`; straddling
episodes are disclosed on both sides; series comparison is out of scope in v1.

Compare defaults to the metric's `closed_in` window kind when it has one (merged
or done inside each window), so a recent window is not biased by items that have
not completed yet. A metric with a **`completed` cohort and no `closed_in` kind**,
or an explicit `created` choice with a `completed` cohort, is refused with
`immature_compare` unless the window ends at least one p85 before the snapshot.
Metrics without a completion cohort (`wip`, `in_flight_age`, `story_count`)
compare on their own window kind and are not refused. A `closed_in` compare is a
completed-in-window cohort, not the page's created cohort: the block is labelled
non-page-equal, exactly like `clip: true`.

### 7.7 S7 — joined dimensions

`group_by`: `{"dim":"epic","fanout":"primary"}` or `"explode"`. Default comes from
the dimension. `explode` is legal only with `count_distinct` (or no aggregates);
`sum`/`mean`/quantiles are refused with `fanout_not_allowed`. The block reports the
policy used. `split` does not exist. `primary` undercounts multi-ticket PRs and
says so; `explode` repeats them and says so. A `fanout` on a single-valued
dimension (or for a metric where it is single-valued) is `fanout_not_allowed`
(400) rather than silently ignored.

### 7.8 S8 — absence

Boolean dimensions (§5.5), e.g. stories with no PR by epic:

```json
{"shape": "aggregate",
 "metrics": [{"name": "story_count", "cohort": "open", "aggs": ["count"]}],
 "window": {"days": 3650}, "group_by": [{"dim": "epic"}],
 "filters": {"has_pr": {"eq": false}}}
```

The boolean comes from the hygiene function, so query and page cannot drift. A
pending fact (`has_target`, `has_links`) adds `gaps` and `block.pending: true`.
`story_count` with `cohort: open` is a **current-state count gated by the
window**: it means "open stories created in the window". The 3,650-day maximum
covers this store's whole history (its first event is ≈1,890 days before the
snapshot), so the S8 question is answerable; the block says so.

### 7.9 S9 — correlation, histogram, threshold (phase 4)

Deferred, with the contract fixed now:

- `corr` only for registry-pinned pairs (`rounds_cycle`, `size_wait`), with the
  page's exclusions named; returns `r`, `n`, coverage for partial diff sizes;
- `histogram` uses versioned page bins; the response returns `edges` and counts;
- `reference` is `{metric, quantile, population}` and returns `reference_value`,
  `reference_n`; `share_over` names both populations (threshold cohort vs counted
  cohort) so ≈15 % by construction cannot be mistaken for a finding.

`share`/`ratio` are not v1 aggregates.

### 7.10 S10 — cohort and censoring

Per §5.4. A quantile over `open` is elapsed-so-far, labelled `censored: true`;
`summary` must not call it a completion. A completion metric that does not declare
`open` rejects it. Survival curves remain a digest.

## 8. Title augmentation (plugin only)

### 8.1 Principle

The server returns keys. The plugin reads the operator's `titles_csv` and attaches
`summary`/`issuetype` as additive fields labelled `title_source: "user-file"`. No
title reaches the service, a filter, or a metric.

### 8.2 Where

Registry `title_bearing: true` on `ticket`/`epic`; row entity allowlists declare
key fields:

| field / dimension | annotation |
|---|---|
| group dimension `ticket` | `ticket_title` |
| group dimension `epic` | `epic_title` |
| row field `key` | `title` |
| row field `ticket` | `ticket_title` |
| row field `epic` / `epic_key` | `epic_title` |
| row field `tickets` / `ticket_keys` (array) | `<field>_titles` map `{key: title}` |
| digest top-level `ticket` argument | `title` |

Field-name allowlist **and** ticket-shaped value (`^[A-Z][A-Z0-9]*-\d+$`,
`STORY:`/`TICKET:` stripped, upper-cased). No guessing; no title invented.

Both `title` and `issuetype` attach (matching prd/95), each with
`title_source: "user-file"` **on the row/object**. The top-level `titles` block
carries counts only — `{attached, rows, skipped, duplicates, file_age_h, mtime,
warning?}` — never a second `source` label. `file_age_h` is the **file's** mtime
age, not the data's age.

### 8.3 Size and truncation

- Each title is capped at **120 characters**; a cut title sets
  `title_truncated: true`.
- The wire cap is 3,584 B; the plugin allows **512 B** for titles, total 4,096 B.
- Annotations are applied after the server cap. If the total exceeds 4,096 B,
  titles are omitted from the largest rows first (`titles_omitted: n`) — never a
  number. Tail rows are dropped only when the server payload **alone** is over
  budget; `truncated`/`rows_dropped` report it.
- `attached` counts only titles that survive the trim.
- Multi-key maps are capped at the first 5 keys per row; the rest are reported in
  `titles_omitted`.

### 8.4 Files, staleness, tenant

The plugin reads at setup and on mtime change. Missing/malformed/unreadable:
`titles: {available: false, reason}`; the query still answers. A stale file is used
as-is and `file_age_h` reports it.

The export filename is `megaspeed-titles-<tenant>-<YYYYMMDD>.csv`. If the parsed
tenant differs from the configured tenant, **titles are not attached**
(`titles: {warning: "file tenant … ≠ configured …"}`); an unparseable filename
attaches with the same warning. Keys are tenant-local, so this is the only safe
default.

### 8.5 Discoverability

`describe.index` reports `titles` state (available, rows, file_age_h, warning) and
`describe.metric` marks `title_bearing` dimensions. The tool description says
titles are optional and come from the operator's file.

## 9. Protocol 2 — the wire protocol (plugin ↔ service)

### 9.1 Catalog

`GET /api/query/catalog?section=index|metric|dimensions|shapes|entity|values|annotations&name=…&tenant=…`
returns the registry projection, `catalog_version`, `document_version`, limits,
and the snapshot time. The plugin forwards it as `describe`.

A grammar change bumps `document_version`; the server accepts the current and the
previous version for one release, and a query using the previous version gets a
caveat. `catalog_version` changes whenever a definition or allowed value changes.

### 9.2 Query

`POST /api/query?tenant=…` with the document from §6.2; the plugin adds `v`
(the current `document_version`) to the body.

Security and tenancy:

- same-origin only: `Host` must be loopback, `Content-Type: application/json`,
  and an `Origin` header, if present, must match the request host; cross-site
  POSTs are refused (`bad_origin`);
- `tenant` is the boundary; when omitted the server uses its default and returns
  `tenant_source: "default"` plus a caveat (the plugin normally sends it);
- read-only, idempotent, no redirects followed, no cookies.

### 9.3 Response

Envelope: `ok`, `shape`, `catalog_version`, `document_version`, `as_of`,
`window` (with start/end), `group_by` (dimension names; the request uses objects),
`fanout`, `blocks`, `caveats`,
`gaps`, `server_ms`, `bytes`, `query_id`, `tenant`, `tenant_source`.

Per block: `metric`/`entity`, `shape`, `unit`, `basis` (actual), `sample`,
`cohort`, `censored`, `window_kind`, `window` (start/end; compare blocks differ),
`clip`, `straddling_n` (overlapped only), `fanout`, `min_n`,
`n_basis`, `rows_returned`, `rows_total`, `points_returned`, `points_total`,
`truncated`, `suppressed_omitted`, `pending`, then `rows`/`points`/`series`/
`delta`.

Responses may contain repo slugs, ticket keys and person pseudonyms — the
identifiers the pages show. They never contain comment text, titles, annotation
text or event `attributes`; titles are attached only by the plugin (§8).

### 9.4 Errors

Validation errors are `400` with `{ok:false, code, error, path, valid?}`. Codes:
`invalid_document`, `unknown_version`, `unknown_metric`, `unknown_dimension`,
`unknown_aggregate`, `unknown_field`, `bad_window`, `bad_point`,
`point_after_snapshot`, `cohort_not_allowed`, `immature_compare`, `bad_filter`,
`fanout_not_allowed`, `budget`. Cross-origin is `403 bad_origin`; excess
concurrency is `429 busy`; unknown tenant is `404`; an unreadable store or a
deadline is `503`. `valid` ≤ 20 entries.

### 9.5 Execution

1. validate; resolve tenant and the bundle identity (store stamp + calendar key);
2. resolve window (anchor = snapshot) and each metric's cohort/`window_kind`;
3. apply dimension `filters` **before** joins;
4. join declared dimensions with the chosen fan-out;
5. group, aggregate, quantiles, `min_n`; apply `where` only for rows;
6. order (group key ascending as tie-break), limit, trim, apply budget;
7. envelope with the facts above; cache;
8. return.

No LLM, no direct DuckDB outside emitters, no writes.

### 9.6 Concurrency, deadlines, cache

- Semaphore **2** for queries; excess returns `429 busy` with a retry hint. Python
  cannot cancel a running metric function, so the deadline is checked **between**
  stages; a stage that overruns fails the query rather than returning a partial
  number.
- Bundle cache: per-tenant entries, LRU 2, built under a per-key single-flight
  lock (two cold queries must not build twice). The bundle identity captured at
  step 1 is the cache key.
- Result cache: `(tenant, bundle identity, catalog_version, canonical document)`.
  A definition change bumps `catalog_version` and cannot serve a stale answer.
- `server_ms`, `bytes`, `query_id`; one structured log line per query (shape,
  metric names, code, ms, bytes) with **no filter values**.

### 9.7 Limits

3 metrics, 2 group dims, `limit` 25 for groups and entity rows, series 60
points/series, window 3,650 days, 3,584 B wire, 2 s budget. A series is returned
whole or refused with `budget`; it is never trimmed. `describe` 4 KB.

### 9.8 Efficiency

Warm targets p95 < 200 ms; cold within the bundle build. Materialise only if the
target misses:

| table | rows | grain |
|---|---:|---|
| `fact_holder_interval` | 32,237 | PR × holder × phase × span |
| `fact_wait_episode` | ~9,000 | person × PR × wait |
| `fact_pr` / `fact_story` / `fact_story_segment` | 2,574 / 2,320 / ~10× | unit |
| `fact_sprint` / `fact_thread` / `fact_worklog` | 106 / 12,938 / 14,368 | unit |
| `gauge_wip_daily` | people × days | person × day |

The tables are a backend, never an exposed schema.

## 10. How the protocols map

| P1 field | P2 field | owner |
|---|---|---|
| `shape` | `shape` | registry |
| `metrics[].name/aggs/cohort` | same | registry |
| `entity`, `fields`, `where` | same | registry (entity allowlist) |
| `window` / `at` | same | server (snapshot anchor) |
| `bucket` | same | server (bucket catalogue) |
| `group_by[].dim/fanout` | same | registry (join, default fanout) |
| `filters` | same | registry (dimensions only) |
| `compare` / `reference` | same | server + registry |
| `order_by`/`limit`/`min_n` | same | server |
| — | `v` | plugin (`document_version`) |
| tenant option | `?tenant=` | plugin (boundary; server warns when defaulted) |
| `summary` | — | plugin (single block only) |
| `titles` | — | plugin (file only; never sent) |

Defaults are applied by the server and echoed; the plugin's schema only rejects
malformed shapes. The plugin validates unknown top-level keys in code (the JSON
Schema is not enforceable for nested `filters`/`compare` at the tool surface, QA
m-10), and never computes a default.

## 11. The hard semantics

### 11.1 Fan-out

Default per dimension; query may override with `primary`/`explode`. `explode`
only with `count_distinct`; `sum`/`mean`/quantiles refused. `split` removed. The
block reports the policy and `n_basis`; `primary` undercounts and says so.

### 11.2 Windows and clipping

**One window rule.** A window has two bounds, and **both are inclusive**: an
event, episode or sample stamped exactly at `start` or exactly at `end`
belongs to the window, and the point one microsecond outside does not. A
relative window (`{days: N}`) is the **requested** interval
`[snapshot − N days, snapshot]` — the store's first event does not shorten it,
because a store younger than the request still answered the question that was
asked; "all time" runs from the first observation to the snapshot. A window
must have positive length (`end > start`), so a zero-length window is a
`bad_window`; an event *range* (`/api/events?from=&to=`) is not a window and
may be degenerate, selecting the single instant. Every route that resolves a
window (`/api/query`, `/api/insights`, `/api/aging`, `/api/digest/*`,
`/api/queues`) uses `analysis.ballcourt.window_bounds`, so the same request
names the same interval everywhere.

`window_kind` per metric; relative windows end at the **snapshot**, never at
request time:

| kind | sample included when | values |
|---|---|---|
| `created` | its creation timestamp is inside the window | may use events after the end (a cycle completed later) |
| `overlapped` | its span intersects the window | whole span by default (`clip: false`), `straddling_n` disclosed; `clip: true` counts only the intersection and is labelled non-page-equal |
| `closed_in` | its completion timestamp is inside the window | the completed span (throughput cohort) |
| `sampled` | its sample time is inside the window | the gauge value at that time |

Compare uses the same kind and clip setting on both sides and discloses
straddlers; an episode crossing the boundary is never silently counted twice.

### 11.3 Cohorts

Per §5.4. One vocabulary; `open` is censored. Compare applies each metric's
declared cohort to both sides by construction; a cohort difference needs two
queries.

### 11.4 Absence

Boolean dimensions; pending facts produce `gaps`, never bare negatives.

### 11.5 Determinism and ordering

`order_by` then group key ascending; series chronological; no ties left to chance.

### 11.6 Person facts

`person` excludes the declared bots (`court.bots`). A `person_kind` dimension exposes
`human|bot|sentinel`; the sentinel's synthetic queue is not a person. This matches
prd/95 Q17.

## 12. What stays a digest

Verdict/lever, sprint forecast and refusal, policy lab, before/after inference,
narrative compositions. Rule: a decision about what matters is a digest; a slice
of a declared fact is a query.

## 13. Corpus and acceptance

| shape | question |
|---|---|
| S1 | median wait by repo, 28 d |
| S2 | one reviewer's wait at p50/p75/p85, and WIP at the same quantiles |
| S3 | weekly p85 wait, last 12 weeks |
| S4 | who holds PR #123 now; WIP at the sprint midpoint |
| S5 | PRs waiting > 40 h with owner and ticket |
| S6 | wait this sprint vs last; before/after the annotation |
| S7 | wait by epic with the fan-out stated |
| S8 | open stories with no PR by epic (maximum window); epics with no target (with the gap) |
| S9 | phase 4: size vs wait; share over p85 |
| S10 | time to merge, completed and censored, stated |

Acceptance:

1. every corpus question answerable with **≤ 2 `describe` calls** and one query;
2. every v1 metric's emitter equals the block function (fixture + live sample);
3. ≤ 4 KB after titles; warm p95 < 200 ms; `limit` and series caps enforced;
4. invalid documents return `code` + `path` + bounded `valid`;
5. `explode` + `sum` refused; compare uses one cohort and reports both `n`s;
6. pending facts return `gaps`, not a bare negative;
7. point defaults to the snapshot, and a gap returns the preceding interval with
   `stale_interval`;
8. no request reaches raw events, comment text, titles, another tenant, or a write;
9. titles are `user-file`, capped, tenant-checked, and never in a filter/metric.

## 14. Phases

| phase | what | effort |
|---|---|---|
| 0 | ten v1 metrics with sample emitters + equality tests; registry records; catalog endpoint; `document_version` | 2 days |
| 1 | `/api/query` S1/S2/S3; windows/cohorts/clipping; concurrency, cache, observability | 2 days |
| 2 | S8 boolean dimensions + S5 rows with entity allowlists and `where` | 1 day |
| 3 | S4 point (snapshot default, gaps) + S7 join/fan-out | 1 day |
| 4 | S6 compare (previous/window/annotation) | 1 day |
| 5 | plugin `describe`/`query`, schemas, errors, budgets, summary, titles | 1½ days |
| 6 | S9 correlation/histogram/reference | 1 day |
| 7 | materialised facts only if p95 misses | 1 day |

## 15. Open questions

1. **Metric count in the index:** families now, but how many atomic metrics can
   `describe.metric` expose before the index needs a second level?
2. **Annotation compare** is designed but untestable on this store; is a synthetic
   fixture enough to ship it?
3. **Row entities** are agent-only or product surface? The allowlists decide.
4. **Tenant default:** keep the warning-only default for loopback, or require an
   explicit tenant on `/api/query`?
5. **Named queries** if the corpus shows repeated boilerplate; not before.

## 16. One incidental finding

`BallCourt.open_prs` checks `pr.get("closed_at")` while PR dicts carry
`closed_ts`; the property returns every PR as open. Unused today; do not copy it
into a fact table. One-line fix later.

## 17. Review resolution

| finding | resolution |
|---|---|
| C1 fan-out not expressible; count/quantiles inflate; split biases | `group_by[].fanout` (`primary|explode`); explode only with `count_distinct`; `split` removed; epic/sprint multiplicities declared; block echoes policy |
| C2 one window, several populations, no anchor | `window_kind` per metric; snapshot anchor; `clip` + `straddling_n`; compare discloses both |
| C3 cohort contradictions | one cohort table; `cohorts`/`censored_cohorts`/`default_cohort`; `open` legal when declared; compare same-cohort; enum derived from registry |
| C4 point fails now/gaps | `at` optional, defaults to snapshot; future instant 400; gap returns preceding interval with `stale_interval`/`gap_since` |
| C5 "structural agreement", phase 0 fiction | v1 = ten metrics with sample emitters + equality tests; index lists families; "structural" removed |
| M1 filters mix namespaces | `filters` = dimensions; `where` = rows only; no measure filters on aggregates |
| M2 budget vs limits; series; per-block trim | `limit` 25; 60 points/series, `budget` error (no trim); per-block counters; first 3 suppressed then omit |
| M3 title re-trim, long titles | 120-char cap; 3,584 B wire + 512 B titles; omit titles before numbers, then drop tail rows only if the payload alone exceeds budget; `attached` after trim |
| M4 title consistency/tenant/age | attaches `issuetype`; per-row `title_source`, top-level counts only; filename-tenant check; `file_age_h` |
| M5 pending facts assert negatives | `field_pending`; `gaps` + `block.pending` |
| M6 annotation compare underspecified | `describe.annotations`; window forbidden; clip at snapshot; marked untestable here |
| M7 S9 ambiguous | deferred to phase 4 with pinned pairs, `reference_value`/`reference_n`, both populations |
| M8 wire gaps | origin/Host check; tenant source; semaphore 2 + `busy`; deadline between stages; per-tenant LRU single-flight; cache key includes `catalog_version` |
| M9 ergonomics | `describe entity/values/annotations`; index names; distribution merged; one `limit`; `code`/`path`; ≤2 describe calls |
| M10 closed schema/defaults | nested schemas closed; plugin checks unknown keys; server defaults echoed |
| M11 observability | `server_ms`, `bytes`, `query_id`, structured log |
| m1 time/basis | actual basis in block; business vs UTC stated |
| m2 n semantics | `n_basis`; `count_distinct` |
| m3 determinism | group-key tie-break |
| m4 error taxonomy | dedicated codes; `busy` 429, `bad_origin` 403, `cohort_not_allowed`, `point_after_snapshot` |
| m5 WIP | interval-overlap vs gauge stated; no page-equality claim for gauge quantiles |
| m6 epic join | `to_objects` left join; unknown epic_state |
| m7 field names | `waiting_hours`; attributes excluded |
| m8 bots/sentinel | bots excluded from person; `person_kind` |
| m9 compare summary | omitted unless both n |
| m10 privacy | repo/ticket/pseudonyms visible; titles plugin-only; no free text |
| m11 v bump | document version; previous accepted; catalog_version in key/response |
| n1 label | "28 days" |
| n2 group_by shape | request objects, response names |
| n3 rows example | single unassigned wait, clarified |

## 18. Verification resolution (revision 3)

`docs/review-96-verification.md` confirmed 29 of 30 original findings fixed and
raised two new majors plus eleven smaller items. Revision 3 resolves them:

| finding | resolution |
|---|---|
| N1 gauge metrics had no cohort (WIP quantiles were n=1) | added `gauge_day` (one sample per person per day) and `snapshot`; `wip` declares `[gauge_day, snapshot]`, default `gauge_day`, agg `last` |
| N2 v1 could not count stories; S8 example used `throughput` | added `story_count` (`sample: story`, cohorts `all/completed/open`, `jira.cohort`); the S8 example now counts open stories with `has_pr:false` |
| N3 `opened`/`merged` duplicated window kinds | cohort vocabulary is `all`, `completed`, `open`, `gauge_day`, `snapshot`; window kind is orthogonal and carries arrival/completion |
| N4 titles could displace numeric rows | titles are omitted from the largest rows first for every block; rows are dropped only when the server payload alone exceeds budget |
| N5 pending flag was static and duplicated | `field_pending` lives on dimensions; the server detects per store whether the fact was ingested |
| N6 multiplicity was not per sample kind; code name inverted | dimension `multiplicity` is per sample kind (`epic`: many for PR, one for story); `fanout_not_allowed` |
| N7 `rows 50`, `busy`/`bad_origin` as 400, `v` vs `document_version` | limit 25 for rows; 429 busy, 403 bad_origin; `v` only in the request, response carries `document_version` |
| N8 `clip` was not in the schema | `clip` is a documented query field for overlapped metrics |
| N9 compare of created+completed is censored | `immature_compare`; completion metrics compare on `closed_in` |
| N10 sprint values lacked bands | `describe values sprint` returns id + start/end; annotations return kind + window |
| N11 example `n` contradicted its cohort/filter | example changed to an illustrative 241 with the label stated |
| cross-refs, capability count, S6 label, compare.window schema, cohort mismatch, bot count, straddling scope, annotation sides, series ceiling | corrected; `cohort_mismatch` removed (one metrics list fixes the cohort); `straddling_n` is overlapped-only; series is returned whole or refused; the 240-point ceiling is gone |

## 19. Round-3 minors (revision 4)

`docs/review-96-verification-2.md` found no blocker and four minors; revision 4
closes them and the seven nits:

| item | resolution |
|---|---|
| A summary disagreed with its only block | the §6.3 summary and row now both say DEMO/widget, n=241, mean/p50/p85 |
| B compare window kind not selectable (N9 residual) | metrics declare `window_kinds`; the query may choose one; compare defaults to `closed_in` and labels it non-page-equal; `created` + `completed` is `immature_compare` unless mature |
| C gauge `min_n` unstated | `count`/`last` are exempt from the floor; `wip` declares `min_n: 5`, so a one-point snapshot returns its value and null quantiles |
| D left/right orientation | left = older/before, right = newer/after for every mode; delta = right − left; the example is previous→current |
| round-3 residual | compare refusal is limited to metrics with a `completed` cohort and no `closed_in`; `wip`/`in_flight_age`/`story_count` compare on their own kind; `count_distinct` joins the `min_n` exemption; `window_kinds` is described as a metric property with a per-query choice |
| nits | wip source names `mean`, not `mean_wait`; `closed_in` compares labelled non-page-equal; `story_count open` says "created in the window"; `field_pending` comment says the server overrides; `where` is forbidden outside `rows`; §17's M3 row states the new title order; series with `group_by` says the byte cap binds (about five groups) |

## Decision

Adopt the two-protocol design with the five shape payloads and declared
capabilities. Keep the digests for narrative and inference; add a unified registry
with **sample emitters**, a versioned JSON query document executed server-side over
the cached bundle, and exactly two tools. The plugin adds no semantics: it
forwards, caps, summarises a single block, and attaches titles from the operator's
file — the only information the service does not and must not hold.

GraphQL is out.
