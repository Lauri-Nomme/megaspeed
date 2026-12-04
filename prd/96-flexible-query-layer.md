# 96 — The flexible query layer: two protocols

Status: **design complete, no implementation.** Merges the former prd/97 (bundle
inventory and shape coverage) into this document.

The design has two protocols, deliberately separate:

- **P1, the tool protocol** — how the model talks to the plugin (`describe`,
  `query`). Closed JSON, validated at the tool boundary, small response envelope.
- **P2, the wire protocol** — how the plugin talks to the service (`GET
  /api/query/catalog`, `POST /api/query`). The authoritative grammar, the registry,
  the execution contract.

They share **one AST**. P1 is a projection of P2: the plugin adds no metric
semantics, no arithmetic and no defaults. That is what keeps a tool answer and a
page from disagreeing.

## 1. The test that failed

A lead asked, in plain words:

> "What is one reviewer's WIP and the wait on them at the 50th, 75th and 85th
> percentile?"

That is one ordinary question. The 11-tool catalogue could not answer it:

- `people` reports per-person **mean** WIP and **median** wait; no quantiles.
- `reviews` reports the process-wide median/p90; no per-person distribution.
- `raw` cannot reach `/api/insights` (1,118,313 B) because the cap is 64 KB, and
  even then the model would hold ~1.1 MB to read one row.
- Answering it honestly required a **throwaway Python script** importing the
  analysis layer and calling the episode function by hand.

Measured after the fact: once the analysis bundle is loaded, the full review-wait
episode set is **8,968 episodes across 67 people in 0.04 s** (bundle build 1.57 s,
cached thereafter). The data and the compute were never the problem. The
**surface** was: eleven fixed questions and no way to say "this metric, grouped by
that dimension, at these quantiles, in this window".

## 2. What the bundle already holds

The bundle is built once per (tenant, store stamp, calendar) and shared by every
request. It is not just page input; it is a set of facts.

| slot | grain | live size |
|---|---|---:|
| `court.intervals` | PR × holder × phase × **time span**, with roster, pending set, approved set, author-debt, ready, CI, abandoned, per-holder business hours | **32,237** |
| `court.prs` | PR header + events + commit timestamps + intervals | 2,574 PRs, 16,605 commits, 5,545 pushes |
| `jira.stories` | story header + events + PR links + cycle memo: state, points, epic, issue type, target window, assignee/reporter split, links in/out | 2,320 stories |
| `jira.sprints` | dates, length, goal class, committed/adopted, done by close, carry | 106 sprints |
| `jira.epic_objects` | epic key/state/timestamps | 71 epics |
| `threads` | review threads: `comment_kind`, `thread_outcome`, classifier version, severity, anchor, PR/repo/times | 12,938 |
| worklogs | `worklogged` events with seconds and logger | 14,368 |
| `sizes` | diff lines when captured | optional, partial |
| `benchmarks` | per-segment cohort p50/p85 thresholds | derived |

Not in the bundle: titles (browser-only), comment text (never), annotations (read
separately), and the two pending ingest fields (targets, dependencies) which exist
as fields but are empty on this store.

The **interval grain** matters most: who held what, when, for how long, alongside
whom, and whether they were still required. It is the reason a per-person
percentile is cheap.

## 3. The ten shapes

The layer must express these; the current design covers the first two and half of
the third.

| # | shape | example from these facts |
|---|---|---|
| S1 | aggregate by dimension | median wait by person/repo |
| S2 | distribution / quantiles | one reviewer's p50/p75/p85 wait |
| S3 | bucketed series | weekly p85 wait; sprint-on-sprint delivery |
| S4 | point-in-time / overlap | who held PR X on date D; WIP at 14:00; pending at merge |
| S5 | entity rows / timeline | PRs waiting > 40 h with owner; a story's event trail |
| S6 | compare / cohort | this window vs previous; before/after an annotation; sprint N vs N−1 |
| S7 | joined dimensions / graph | wait by epic (PR → ticket → epic); story → sprint → goal class |
| S8 | absence / negative predicate | stories with no PR; Done with an open PR; epics with no target |
| S9 | correlation / histogram / threshold | size vs wait; rounds histogram; share over p85 |
| S10 | survival / censoring | time-to-merge including open PRs; story cycle with censoring |

S10 is exposed as a **declared cohort** on the aggregate shapes, not as a curve;
survival curves themselves stay in the digests.

## 4. Design principles

1. **One AST, two projections.** P1 and P2 carry the same document; the plugin
   only validates, forwards and caps.
2. **The registry owns semantics.** A metric names the function that computes it;
   no query re-implements a metric.
3. **Closed vocabulary.** No SQL, no expressions, no free-form paths. Only
   declared metrics × dimensions × aggregates × filters.
4. **Push computation down.** The service resolves, filters, joins, groups and
   aggregates; the model receives a table, never a payload to post-process.
5. **Explicit hard semantics.** Fan-out, censoring, bucket gaps, absence and
   compare populations are declared, not inferred by the reader.
6. **No number without its population.** Every aggregate carries `n`; ratios carry
   numerator and denominator; below `min_n` the value is null with a reason.
7. **Digests stay.** Narrative questions ("what matters", "why") are still fixed
   compositions; query returns slices.
8. **Read-only.** POST is the transport of a read; no writes, no jobs, no LLM.

### Why not GraphQL

GraphQL is a projection language, not an aggregation language: no standard
`group by`, no quantiles, no cohorts. You would add resolver arguments and custom
fields until the query is a bespoke DSL inside GraphQL syntax. Grouped quantiles
become N+1 resolver calls or a batch loader that reimplements the registry; the
model hands over an opaque string with no JSON-Schema validation at the tool
boundary; depth/complexity/cost limiting and per-field authorisation all become
custom. It also solves problems we do not have (many clients, partial projections
of an entity graph). A future GraphQL facade over the same resolvers is
reasonable; it should not own the aggregates.

## 5. The registry

The registry is the contract and the safety boundary. It already exists in three
places and must be **unified**, not duplicated:

- `analysis/trend.py` — metric ids, labels, units, `higher_is_better`,
  definitions, `min_n`, bucket kinds and per-metric × bucket floors;
- `rules.metrics()` — ~27 metric blocks with `available`, `n`, basis notes, rows;
- `jira.metrics()` — the Jira-side metric catalogue.

Each registry metric names the function that computes it, so agreement is
structural rather than re-tested field by field.

### 5.1 Metric record

```yaml
review_wait:
  label: Review wait
  unit: h
  basis: business            # business | wall | items | count | ratio
  sample: episode            # episode | interval | pr | story | sprint | thread
                             # | worklog | handover | gauge_day | snapshot
  cohorts: [completed, open] # what counts as a sample; see §8.2
  default_cohort: completed
  min_n: {default: 5}
  dims: [person, role, repo, pr, ticket, required, state]
  aggs: [count, mean, p50, p75, p85, p90, max]
  default_aggs: [count, mean, p50, p85]
  computes: rules.reviewer_responsiveness
```

### 5.2 Dimension record

```yaml
epic:
  type: string
  cardinality: high
  join:
    from: pr
    via: ticket_keys        # multi-valued on the PR side
    to: story.epic_key
    fanout: explode         # explode | primary | split
```

The fan-out policy is part of the dimension, because a PR naming three tickets
must not silently triple its wait hours:

- `explode` — the row appears once per joined value; sums are forbidden across an
  exploded dimension.
- `primary` — the first/owning ticket only; may undercount.
- `split` — hours divided by the number of joined values; the only policy under
  which summing a decomposed dimension is defensible.

### 5.3 Absence dimensions

Half of hygiene is a negative, so absence is declared as boolean dimensions
computed by the same functions the page uses:

`has_pr`, `has_target`, `has_links`, `merged_open`, `boundary_missing`,
`unobserved`, `abandoned`, `never_reviewed`.

`filters: {"has_pr": {"eq": false}}` is then a legitimate, testable query; no
`not_exists` join language is needed in phase 1.

### 5.4 Aggregates

- `count`, `sum`, `mean`, `min`, `max`;
- quantiles `p50`, `p75`, `p85`, `p90`, `p95` — **nearest-rank**, the repo's rule;
- `share` (count ÷ population), `ratio` (declared numerator ÷ denominator);
- phase 4: `histogram` (page bins, versioned), `corr`, `slope`.

Every aggregate declares the sample it counts. A ratio is never summed.

### 5.5 Buckets

`day` (UTC calendar day, store tz), `week` (Monday 00:00), `sprint` (its band),
`month`. Every bucket declares a gap policy (`null`, `zero`, `drop`) and inherits
the trend catalogue's `min_n` floor for that metric × bucket. Business-day
series use the tenant calendar; wall-clock series say so.

## 6. Protocol 1 — the tool protocol (model ↔ plugin)

Two tools, no more. The vocabulary grows; the surface does not.

### 6.1 `describe`

```json
{
  "what": "index" | "metric" | "dimensions" | "shapes",
  "name": "review_wait"
}
```

- `index` (default): metric names with unit, sample, `min_n`, dimension count;
  dimension names with type; shape names; limits; `catalog_version`. ≤ 4 KB.
- `metric` + `name`: one metric's record, its dimensions with join/fan-out, its
  aggregates, cohorts, and two example queries. ≤ 4 KB.
- `dimensions`: the dimension catalogue with join paths and cardinality.
- `shapes`: the ten shapes with one example each.

The index is the "introspection" GraphQL would have given us, except it is a tool
call whose result the model can cache mentally for the session.

### 6.2 `query`

Input (JSON Schema, `additionalProperties: false` at every level):

```json
{
  "type": "object",
  "required": ["shape", "metrics"],
  "additionalProperties": false,
  "properties": {
    "shape": {"enum": ["aggregate", "distribution", "series", "rows", "point", "compare"]},
    "metrics": {
      "type": "array", "minItems": 1, "maxItems": 3,
      "items": {
        "type": "object", "required": ["name"], "additionalProperties": false,
        "properties": {
          "name": {"type": "string"},
          "aggs": {"type": "array", "items": {"type": "string"}},
          "cohort": {"enum": ["completed", "open", "opened", "merged"]}
        }
      }
    },
    "window": {
      "oneOf": [
        {"type": "object", "required": ["days"], "properties": {"days": {"type": "integer", "minimum": 1, "maximum": 3650}}},
        {"type": "object", "required": ["start", "end"], "properties": {"start": {"type": "string"}, "end": {"type": "string"}}}
      ]
    },
    "at": {"type": "string", "description": "point shape only"},
    "bucket": {"enum": ["day", "week", "sprint", "month"]},
    "group_by": {
      "type": "array", "maxItems": 2,
      "items": {"type": "object", "properties": {"dim": {"type": "string"}}, "required": ["dim"]}
    },
    "filters": {"type": "object"},
    "compare": {"type": "object"},
    "reference": {"type": "object"},
    "order_by": {"type": "array", "items": {"type": "string"}},
    "limit": {"type": "integer", "minimum": 1, "maximum": 100},
    "row_limit": {"type": "integer", "minimum": 1, "maximum": 50},
    "fields": {"type": "array", "items": {"type": "string"}},
    "min_n": {"type": "integer", "minimum": 1}
  }
}
```

The tool description carries the two canonical examples (the percentile question;
"PRs waiting > 40 h") and the rule: *call `describe` when a name or an aggregate is
rejected; never fetch a page payload to post-process it.*

### 6.3 Model-facing response

The same blocks as P2, plus a mechanical `summary` and minus server internals:

```json
{
  "ok": true,
  "summary": "review_wait for AbCd: n=63, p50 1.24 h, p75 6.54 h, p85 8.00 h (28 d).",
  "as_of": "2026-12-04T…Z",
  "window": {"days": 28, "label": "4 weeks"},
  "blocks": [ … ],
  "caveats": [],
  "gaps": [],
  "truncated": false,
  "catalog_version": "2026-12-05.1"
}
```

`summary` is generated from the first block and must satisfy the same rule as every
digest answer: every number it quotes appears in the block. For multi-metric or
multi-row responses it is omitted rather than guessed.

### 6.4 Tool errors

A tool never throws. A rejected document returns:

```json
{"ok": false, "error": "unknown aggregate \"p99\" for review_wait",
 "hint": "valid: count, mean, p50, p75, p85, p90, max",
 "valid": ["count", "mean", "p50", "p75", "p85", "p90", "max"]}
```

The server's error text is surfaced verbatim (prd/95 M13); the plugin adds only the
transport hint when there is no server sentence.

### 6.5 Budgets at the tool boundary

- query response ≤ **4 KB**; the server trims group rows to fit and sets
  `truncated` / `rows_total`; a number inside a returned row is never trimmed.
- `describe` ≤ 4 KB; index pagination is by `what`, not by truncation.
- timeout 15 s (the plugin default), server budget 2 s for the query itself.
- the plugin does not cache results; it may cache the catalog by
  `catalog_version`.

## 7. Protocol 2 — the wire protocol (plugin ↔ service)

Internal, unversioned publicly, versioned in the document. Read-only.

### 7.1 Catalog

`GET /api/query/catalog?section=index|metric|dimensions|shapes&name=…&tenant=…`

Returns the registry projection, an `ETag`/`catalog_version`, and the limits. The
plugin forwards it as `describe`; the UI may use it later to build a query form.
The catalog is generated from the three existing metric catalogues plus the
dimension table; it is not hand-maintained twice.

### 7.2 Query

`POST /api/query?tenant=…` with:

```json
{
  "v": 1,
  "shape": "distribution",
  "metrics": [
    {"name": "review_wait", "aggs": ["count", "mean", "p50", "p75", "p85"]},
    {"name": "wip", "aggs": ["mean", "p50", "p75", "p85"]}
  ],
  "window": {"days": 28},
  "group_by": [{"dim": "person"}],
  "filters": {"person": {"in": ["AbCd"]}}
}
```

Rules:

- `v` must be known; unknown versions are a 400, not a best-effort parse.
- `window` is required for S1/S2/S3/S6; `at` is required for S4 and forbidden for
  the others; `bucket` is required for S3 and forbidden elsewhere; `fields` and
  `row_limit` are required for S5.
- `filters` are `{"eq": …}`, `{"in": […] }`, `{"range": {"gte": …, "lt": …}}` and,
  for boolean dimensions, `{"eq": true|false}`. No expressions.
- `order_by` names an aggregate or dimension in the block; `limit` bounds groups;
  `row_limit` bounds entity rows.
- `min_n` may only raise a metric's floor, never lower it.

### 7.3 Response blocks

One block per metric, because sample units differ and must not be merged into one
row:

```json
{
  "metric": "review_wait",
  "shape": "distribution",
  "unit": "h",
  "basis": "business",
  "sample": "episode",
  "cohort": "completed",
  "min_n": 5,
  "rows_total": 1,
  "columns": ["person", "n", "mean", "p50", "p75", "p85"],
  "rows": [
    {"person": "AbCd", "n": 63, "mean": 4.78, "p50": 1.24, "p75": 6.54, "p85": 8.0}
  ]
}
```

Other shapes reuse the block with different payloads:

- `series` — `bucket`, `columns`, `points: [{start, end, values, n}]`;
- `rows` — `entity`, `fields`, `rows`, `rows_total`;
- `point` — `at`, `rows` (the holder/roster snapshot);
- `compare` — `left`, `right`, each a block, plus `delta` with both `n`s.

### 7.4 Errors

`400` with `{ok:false, code, error, path, valid?}`. Codes:
`invalid_document`, `unknown_version`, `unknown_metric`, `unknown_dimension`,
`unknown_aggregate`, `unknown_field`, `bad_window`, `bad_filter`,
`fanout_required`, `too_many_groups`, `budget`. `404` for unknown tenant; `503`
for a store that cannot be read. The `valid` list is bounded (≤ 20 entries).

### 7.5 Execution pipeline

1. validate document, resolve tenant and the cached bundle;
2. resolve window/point and each metric's cohort;
3. apply filters on the fact family (push down before any join);
4. join declared dimensions in their declared fan-out mode;
5. group, aggregate, compute quantiles, apply `min_n`;
6. order, limit, trim to budget;
7. envelope with `as_of`, window, caveats, gaps, `catalog_version`;
8. cache by `(tenant, store stamp, canonical document)`; the catalog by version.

No step calls an LLM, reads DuckDB directly outside the metric functions, or
writes anything. `POST` is transport, not mutation.

### 7.6 Cost and limits

- max 3 metrics, 2 group dimensions, 100 groups, 50 entity rows, 3,650-day window;
- one query budget of 2 s; a query that exceeds it is a 503-class failure with a
  sentence, not a partial number;
- byte cap 4 KB (the plugin's cap is the same);
- no query may touch raw events, comment text, titles, annotations text, or
  another tenant.

### 7.7 Efficiency

The warm bundle makes the common case cheap: 32k intervals, 9k wait episodes in
0.04 s. Targets: **warm p95 < 200 ms**, cold within the bundle build (~1.6 s).
Only if that misses, materialise per fact family and let DuckDB aggregate:

| table | rows | grain |
|---|---:|---|
| `fact_holder_interval` | 32,237 | PR × holder × phase × span |
| `fact_wait_episode` | ~9,000 | person × PR × contiguous wait |
| `fact_pr` | 2,574 | PR |
| `fact_story` | 2,320 | story |
| `fact_story_segment` | ~10 × stories | story × segment |
| `fact_sprint` | 106 | sprint |
| `fact_thread` | 12,938 | thread |
| `fact_worklog` | 14,368 | worklog |
| `gauge_wip_daily` | people × days | person × day |

The tables are a backend, never an exposed schema.

## 8. How the two protocols map

| P1 tool field | P2 document field | owner of the meaning |
|---|---|---|
| `shape` | `shape` | registry (valid shapes per metric) |
| `metrics[].name` | `metrics[].name` | registry |
| `metrics[].aggs` | `metrics[].aggs` | registry |
| `metrics[].cohort` | `metrics[].cohort` | registry |
| `window` / `at` | same | server (resolves to timestamps) |
| `bucket` | same | server (bucket catalogue) |
| `group_by[].dim` | same | registry (join + fan-out) |
| `filters` | same | registry (types, allowed values) |
| `compare` | same | server (populations) |
| `reference` | same | registry + server |
| `order_by`/`limit`/`row_limit` | same | server |
| `fields` | same | registry (allowlist) |
| `min_n` | same | registry (floor is a minimum) |
| — | `v` | plugin adds `1` |
| tenant option | `?tenant=` | plugin (configured tenant is the boundary) |
| summary | — | plugin (mechanical, from the first block) |

Responsibilities:

- **plugin**: validate shape against its schema, add `v`, apply the configured
  tenant, forward, cap bytes, surface server errors, generate `summary`, cache the
  catalog by version. Nothing else.
- **server**: everything semantic — metric resolution, cohorts, joins, fan-out,
  filters, aggregation, quantiles, trimming, caching, limits.

Validation is two-stage by design: the tool schema stops malformed shapes before a
round trip; the server is authoritative for names, values and floors.

## 9. The four hard semantics

### 9.1 Fan-out

`group_by: epic` on PR waits must choose `explode`, `primary` or `split` (§5.2).
The default is declared by the dimension, not chosen by the model. `explode` with
`sum`/`mean` is rejected: the server returns `fanout_required` and names the
alternatives. This is the class of error that produced doubled numbers in earlier
iterations; it must be impossible to make silently.

### 9.2 Censoring

Every metric declares its cohort. Open PRs and open stories are `open`, not
`completed`; a quantile over `completed` says so in the block. Asking for
`cohort: open` on a completion metric is a 400 with the valid cohorts listed. A
survival curve is a digest, not a query.

### 9.3 Absence

Declared boolean dimensions, computed by the page's own functions, filtered with
`eq`. This keeps "stories with no PR" and "Done with an open PR" agreeing with the
hygiene page by construction, instead of re-deriving a negative join.

### 9.4 Buckets and compare

Series require a bucket and a gap policy; compare requires both populations and
returns their `n` beside the delta. A delta without its two populations is the
round-1 B1 bug in a new place and is rejected by the envelope tests.

## 10. What stays a digest

Query returns **slices**. These need a decision about what matters, or inference,
and stay fixed:

- the constraint verdict and lever ranking;
- the sprint forecast and its refusal;
- the policy-lab simulation;
- before/after **inference** (bootstrap CI, Mann-Whitney) — the comparison table
  may come from S6, the verdict does not;
- narrative compositions: the epic's stuck five, hygiene's four lists, "why late".

Rule: if the answer needs *choosing the population*, it is a digest; if it needs a
*slice of a declared fact*, it is a query.

## 11. Corpus and acceptance

Add one or two questions per shape to the 24-question corpus:

| shape | question |
|---|---|
| S1 | median wait by repo, 28 d |
| S2 | one reviewer's wait at p50/p75/p85 |
| S3 | weekly p85 wait, last 12 weeks |
| S4 | who holds PR #123 right now; WIP at the sprint midpoint |
| S5 | PRs waiting > 40 h with owner and ticket |
| S6 | wait this sprint vs last; before/after the annotation |
| S7 | wait by epic, with the multi-ticket fan-out stated |
| S8 | stories with no PR, by epic; epics with no target |
| S9 | PR size vs first-review wait; share of reviews over p85 |
| S10 | time to merge, completed and censored, stated |

Acceptance:

1. every corpus question answerable in **one** `query` after one `describe`;
2. every number agrees with the page/function that defines it;
3. responses ≤ 4 KB, warm p95 < 200 ms;
4. invalid documents return a code, a sentence and a bounded `valid` list;
5. `explode` + `sum` is refused; a compare block carries both `n`s; a cohort
   mismatch is refused;
6. no request reaches raw events, comment text, titles, another tenant, or a write.

## 12. Phases

| phase | what | effort |
|---|---|---|
| 0 | unify the three catalogues; registry records; `shape`/`cohort`/`v`; catalog endpoint | ½ day |
| 1 | `/api/query` for S1/S2/S3 over holder intervals + PR/story facts; person/repo; quantiles; agreement tests | 1½ days |
| 2 | S8 boolean dimensions + S5 rows with field allowlists | 1 day |
| 3 | S4 point/overlap + S7 join/fan-out policy | 1 day |
| 4 | S6 compare + S9 reference/histogram/corr | 1 day |
| 5 | plugin `describe`/`query`, schemas, errors, 4 KB cap, summary; node tests | 1 day |
| 6 | materialised facts only if p95 latency misses | 1 day |

## 13. Open questions

1. **One call, many metrics?** Blocks assume different sample units in one
   response; the alternative is one metric per call.
2. **Dynamic tool schema:** generate `query` enums from the catalog at plugin
   setup (better validation, startup dependency) or keep strings and rely on the
   server's `valid` list?
3. **Row entities:** which fields are allowlisted per entity, and is a row list a
   product surface or an agent-only convenience?
4. **Fan-out default** per dimension: `primary` is least surprising for per-ticket
   reporting; `explode` for per-ticket workload. Should the metric or the query
   choose?
5. **Histogram bins:** reuse and version the page's bins; never accept edges from
   the model.
6. **Named queries:** a small server-side library would save tokens but recreates
   the fixed catalogue; let the corpus decide.
7. **Does the UI consume the query API?** If the registry is the semantic layer,
   pages could eventually read from it; a larger migration, not required for the
   tools.
8. **GraphQL facade later?** Cheap over the same resolvers if a second client
   needs typed entity graphs; it must not own aggregates.

## 14. One incidental finding

`BallCourt.open_prs` checks `pr.get("closed_at")`, but PR dicts carry `closed_ts`
— so the property returns every PR as open. Nothing calls it today, which is why
it has not mattered; a new fact table must not copy it. One-line fix in a later
change.

## Decision

Adopt the two-protocol design. Keep the eleven digests for narrative and
inference; add a **unified metric registry** and a **versioned JSON query
document** executed server-side over the cached bundle (materialised facts only if
latency demands), exposed to the model as exactly two tools: `describe` and
`query`. One AST, two projections; the plugin adds no semantics; the registry owns
every definition, population, join and floor.
