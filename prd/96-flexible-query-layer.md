# 96 — The flexible query layer: two protocols

Status: **design draft — not implementation-ready.** An independent review
(`docs/review-96.md`) found five critical gaps (fan-out cannot be chosen, window
population rules, cohort contradictions, point shape vs a stale snapshot, and a
registry claim that does not hold); the must-fixes are open. No implementation.
Supersedes the former prd/97, which is folded in here.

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
it alone can see. That is what keeps a tool answer and a page from disagreeing.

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

Not in the bundle: titles (browser-only, and the plugin's file — §8), comment
text (never), annotations (read separately), and the two pending ingest fields
(targets, dependencies) that exist as fields but are empty on this store.

The **interval grain** is the reason a per-person percentile is cheap: who held
what, when, for how long, alongside whom, and whether they were still required.

## 3. Shapes and capabilities

Six **response shapes** are enough for all ten question shapes; the other four
are orthogonal capabilities, not new response types. Keeping them separate is
what stops the grammar from becoming a pile of special cases.

| # | question shape | expressed as | capability |
|---|---|---|---|
| S1 | aggregate by dimension | `shape: aggregate` | — |
| S2 | distribution / quantiles | `shape: distribution` | — |
| S3 | bucketed series | `shape: series` | `bucket` |
| S4 | point-in-time / overlap | `shape: point` | `at` |
| S5 | entity rows / timeline | `shape: rows` | `entity` + `fields` |
| S6 | compare / cohort | `shape: compare` | `compare` |
| S7 | joined dimensions | any aggregate/series/rows | dimension `join` + `fanout` |
| S8 | absence predicate | any shape | boolean dimension in `filters` |
| S9 | correlation / histogram / threshold | aggregate/distribution | `aggs: corr/histogram`, `reference` |
| S10 | survival / censoring | any metric shape | per-metric `cohort` |

S10 is a **declared cohort**, not a curve: survival curves themselves stay in the
digests. S7 and S8 are properties of the registry (dimensions), not syntax the
model invents.

## 4. Design principles

1. **One AST, two projections.** P1 and P2 carry the same document; the plugin
   only validates, forwards, caps and annotates titles.
2. **The registry owns semantics.** A metric names the function that computes it;
   no query re-implements a metric.
3. **Closed vocabulary.** No SQL, no expressions, no free-form paths. Only
   declared metrics × dimensions × aggregates × filters × fields.
4. **Push computation down.** The service resolves, filters, joins, groups and
   aggregates; the model receives a table, never a payload to post-process.
5. **Explicit hard semantics.** Fan-out, censoring, bucket gaps, absence and
   compare populations are declared, never inferred by the reader.
6. **No number without its population.** Every aggregate carries `n`; ratios carry
   numerator and denominator; below `min_n` the value is null with a reason.
7. **Digests stay.** Narrative questions ("what matters", "why") are still fixed
   compositions; query returns slices.
8. **Read-only.** POST is the transport of a read; no writes, no jobs, no LLM.
9. **Titles are plugin-side.** The service never sees one (§8).

### Why not GraphQL

GraphQL is a projection language, not an aggregation language: no standard
`group by`, no quantiles, no cohorts. You would add resolver arguments and custom
fields until the query is a bespoke DSL inside GraphQL syntax; grouped quantiles
become N+1 resolver calls or a batch loader that reimplements the registry; the
model hands over an opaque string with no JSON-Schema validation at the tool
boundary. **A GraphQL facade is out of scope, including as a later option.**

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
  cohorts: [completed, open] # what counts as a sample; see §7.3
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
  title_bearing: true        # the plugin may attach a title (§8)
  join:
    from: pr
    via: ticket_keys        # multi-valued on the PR side
    to: story.epic_key
    fanout: explode         # explode | primary | split
```

Fan-out is part of the dimension, because a PR naming three tickets must not
silently triple its wait hours:

- `explode` — the row appears once per joined value; sums are forbidden across an
  exploded dimension;
- `primary` — the first/owning ticket only; may undercount;
- `split` — hours divided by the number of joined values; the only policy under
  which summing a decomposed dimension is defensible.

### 5.3 Absence dimensions

Half of hygiene is a negative, so absence is declared as boolean dimensions
computed by the same functions the page uses:

`has_pr`, `has_target`, `has_links`, `merged_open`, `boundary_missing`,
`unobserved`, `abandoned`, `never_reviewed`.

`filters: {"has_pr": {"eq": false}}` is then a legitimate, testable query; no
`not_exists` join language is needed in v1.

### 5.4 Aggregates

- `count`, `sum`, `mean`, `min`, `max`;
- quantiles `p50`, `p75`, `p85`, `p90`, `p95` — **nearest-rank**, the repo's rule;
- `share` (count ÷ population), `ratio` (declared numerator ÷ denominator);
- phase 4: `histogram` (page bins, versioned), `corr`, `slope`.

Every aggregate declares the sample it counts. A ratio is never summed.

### 5.5 Buckets

`day` (UTC calendar day), `week` (Monday 00:00), `sprint` (its band), `month`.
Every bucket declares a gap policy (`null`, `zero`, `drop`) and inherits the trend
catalogue's `min_n` floor for that metric × bucket. Business-day series use the
tenant calendar; wall-clock series say so. Partial first/last buckets are flagged,
never silently treated as full.

## 6. Protocol 1 — the tool protocol (model ↔ plugin)

Two tools, no more. The vocabulary grows; the surface does not.

### 6.1 `describe`

```json
{"what": "index", "name": "review_wait"}
```

`what` is one of `index` (default), `metric`, `dimensions`, `shapes`; `name` is
required for `metric` and ignored otherwise.

- `index` (default): metric names with unit, sample, `min_n`, dimension count;
  dimension names with type and `title_bearing`; shape names; limits;
  `catalog_version`; and the plugin's own `titles` state (§8.6). ≤ 4 KB.
- `metric` + `name`: one metric's record, its dimensions with join/fan-out, its
  aggregates, cohorts, and two example queries. ≤ 4 KB.
- `dimensions`: the dimension catalogue with join paths and cardinality.
- `shapes`: the six shapes and the four capabilities with one example each.

The index is the introspection GraphQL would have given us, except it is a tool
call whose result the model can keep for the session.

### 6.2 `query`

Input (JSON Schema; `additionalProperties: false` at every level; conditional
requirements per shape — §7.1):

```json
{
  "type": "object",
  "required": ["shape"],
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
    "entity": {"enum": ["pr", "story", "thread", "worklog", "sprint", "epic", "handover", "holder", "wip"]},
    "window": {
      "oneOf": [
        {"type": "object", "required": ["days"], "properties": {"days": {"type": "integer", "minimum": 1, "maximum": 3650}}},
        {"type": "object", "required": ["start", "end"], "properties": {"start": {"type": "string"}, "end": {"type": "string"}}}
      ]
    },
    "at": {"type": "string"},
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

The same blocks as P2, plus a mechanical `summary`, the plugin-side `titles`
metadata, and minus server internals:

```json
{
  "ok": true,
  "summary": "review_wait for AbCd: n=63, p50 1.24 h, p75 6.54 h, p85 8.00 h (28 d).",
  "as_of": "2026-12-04T…Z",
  "window": {"days": 28, "label": "4 weeks"},
  "blocks": [ … ],
  "titles": {"source": "user-file", "attached": 1, "rows": 211, "age_h": 3},
  "caveats": [],
  "gaps": [],
  "truncated": false,
  "catalog_version": "2026-12-05.1"
}
```

`summary` is generated from the first block and must satisfy the same rule as every
digest answer: every number it quotes appears in the block. It never quotes a
title. For multi-metric or multi-row responses it is omitted rather than guessed.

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
- Title annotation is applied **after** the server cap; the plugin then re-checks
  the annotated size and trims tail rows if titles pushed it over (§8.5).
- `describe` ≤ 4 KB; index pagination is by `what`, not by truncation.
- timeout 15 s (the plugin default), server budget 2 s for the query itself.
- the plugin does not cache results; it may cache the catalog by
  `catalog_version`.

## 7. The shape specifications (S1–S10)

Every subsection states: the ask, the required fields, the registry constraints,
one request and response, the semantics that are easy to get wrong, and where the
plugin may attach titles.

The six response shapes share the envelope; only the block payload differs.

### 7.1 Conditional requirements

| shape | required | forbidden | defaults |
|---|---|---|---|
| `aggregate` | `metrics`, `window` | `at`, `entity`, `fields` | `group_by: []`, `aggs: metric.default_aggs` |
| `distribution` | `metrics`, `window` | `at`, `entity`, `bucket` | aggs p50/p75/p85 + count, `group_by: []` |
| `series` | `metrics`, `window`, `bucket` | `at`, `entity` | `group_by: []`, gap `null` |
| `rows` | `entity` (pr/story/thread/worklog/sprint/epic/handover), `fields` | `metrics`, `bucket`, `at` | window omitted = all time, `row_limit: 20` |
| `point` | `entity` (holder/wip), `at` | `metrics`, `window`, `bucket` | `fields` per entity |
| `compare` | `metrics`, `window`, `compare` | `at`, `entity` | `group_by: []` |

`metrics` is absent for `rows` and `point`: those return facts, not aggregates.
`metrics` is present for `compare`: a comparison of aggregates.

### 7.2 S1 — aggregate by dimension

**Ask:** "median wait by repo", "open stories by epic".

```json
{"shape": "aggregate", "metrics": [{"name": "review_wait", "aggs": ["count", "mean", "p50", "p85"]}],
 "window": {"days": 28}, "group_by": [{"dim": "repo"}], "order_by": ["p85"], "limit": 10}
```

```json
{"shape": "aggregate", "blocks": [{"metric": "review_wait", "unit": "h", "basis": "business",
 "sample": "episode", "cohort": "completed", "min_n": 5, "rows_total": 3,
 "columns": ["repo", "n", "mean", "p50", "p85"],
 "rows": [{"repo": "DEMO/widget", "n": 77, "mean": 9.4, "p50": 6.18, "p85": 20.84}]}]}
```

Rules: at most two group dimensions; groups empty after filtering are omitted and
`rows_total` says how many existed; `order_by` names a returned column; `limit`
bounds groups only; a suppressed group (n < min_n) is returned with null
aggregates and `suppressed: true`, never dropped silently.

**Titles:** if a group dimension is `ticket` or `epic`, the group value is a key and
the plugin annotates it (`ticket_title` / `epic_title`).

### 7.3 S2 — distribution

**Ask:** the percentile question; "rounds histogram" via S9.

```json
{"shape": "distribution",
 "metrics": [{"name": "review_wait", "aggs": ["count", "mean", "p50", "p75", "p85"]},
             {"name": "wip", "aggs": ["mean", "p50", "p75", "p85"]}],
 "window": {"days": 28}, "group_by": [{"dim": "person"}],
 "filters": {"person": {"in": ["AbCd"]}}}
```

Two blocks, because their sample units differ (`episode` vs `gauge_day`); each
block has the shape shown in §7.2 and carries `n` and its quantiles.

Rules: nearest-rank quantiles; `min_n` applies per group; a group below the floor
returns null values with `suppressed` and a reason; `cohort` picks completed/open
samples and a quantile over `open` is labelled as censored, never described as a
completed cycle.

**Titles:** rows grouped by `ticket`/`epic` as in S1; otherwise none.

### 7.4 S3 — bucketed series

**Ask:** "weekly p85 wait", "delivery share by sprint".

```json
{"shape": "series", "metrics": [{"name": "review_wait", "aggs": ["p50", "p85"]}],
 "window": {"days": 90}, "bucket": "week", "group_by": [{"dim": "repo"}]}
```

```json
{"shape": "series", "blocks": [{"metric": "review_wait", "bucket": "week",
 "series": [{"group": {"repo": "DEMO/widget"},
             "points": [{"start": "2026-09-07", "end": "2026-09-14", "n": 18, "p50": 4.1, "p85": 12.0}]}],
 "gap": "null", "partial_first": true, "partial_last": false}]}
```

Rules: bucket alignment (Monday 00:00 for week; sprint band for sprint);
`gap` decides whether an empty bucket is `null`, `zero` or dropped; partial buckets
at the window edges are flagged; the trend catalogue's `min_n` floor applies per
bucket, so a two-PR week is suppressed; business-day buckets use the calendar,
wall-clock buckets say so. `group_by` is at most one dimension besides the bucket.

**Titles:** none (time buckets).

### 7.5 S4 — point-in-time and overlap

**Ask:** "who is holding PR #123 right now", "WIP at the sprint midpoint",
"how many were pending when it merged".

```json
{"shape": "point", "entity": "holder", "at": "2026-11-20T14:00:00Z",
 "filters": {"pr": {"in": ["DEMO/widget#123"]}},
 "fields": ["pr", "tickets", "holders", "pending", "approved", "phase"]}
```

```json
{"shape": "point", "at": "2026-11-20T14:00:00Z", "as_of": "2026-11-22T05:00:44Z",
 "blocks": [{"entity": "holder", "rows_total": 1,
 "rows": [{"pr": "DEMO/widget#123", "tickets": ["DEMO-1"],
           "holders": ["AbCd"], "pending": ["AbCd", "EfGh"], "approved": ["IjKl"],
           "phase": "review"}]}]}
```

Rules: `at` must be within the store's event span and at or before the snapshot;
a future point is a 400, a point before the first event is an empty result with a
reason. The answer is the **interval row** that contains `at`, not a daily gauge;
`holders` is `ball_people`, `pending` is `pending_all`, `approved` is the verdict
set. `as_of` stays the store snapshot and the response says the point is historical.
`entity: wip` returns per-person holder counts at `at` (exact interval overlap, not
the daily gauge). No quantiles, no window.

**Titles:** holder rows carry ticket keys, annotated per §8.

### 7.6 S5 — entity rows and timelines

**Ask:** "PRs waiting > 40 h with owner and ticket", "this story's event trail".

```json
{"shape": "rows", "entity": "pr", "window": {"days": 28},
 "filters": {"waiting_h": {"range": {"gte": 40}}},
 "fields": ["pr", "tickets", "state", "waiting_h", "holders", "stale"],
 "order_by": ["waiting_h"], "row_limit": 20}
```

```json
{"shape": "rows", "blocks": [{"entity": "pr", "rows_total": 3,
 "fields": ["pr", "tickets", "state", "waiting_h", "holders", "stale"],
 "rows": [{"pr": "DEMO/widget#123", "tickets": ["DEMO-1"], "state": "open",
           "waiting_h": 40.0, "holders": [], "stale": true}]}]}
```

Rules: one entity per call; `fields` must come from the entity's allowlist; no
comment text, no titles from the server; `order_by` on an allowlisted field or a
derived age; top-N only, `row_limit` ≤ 50, `rows_total` is the true population;
pagination is out of scope in v1. Timeline is `entity: story` with
`fields: ["ts","activity","actor","state"]` and `order_by: ["ts"]`; the event fields
are allowlisted, never free text.

**Titles:** `pr` and `story` rows carry `tickets`; `epic` rows carry `key`; all are
annotated per §8.

### 7.7 S6 — compare and cohort

**Ask:** "wait this sprint vs last", "before and after the annotation".

```json
{"shape": "compare", "metrics": [{"name": "review_wait", "aggs": ["p50", "p85"]}],
 "window": {"days": 28}, "compare": {"mode": "previous"}, "group_by": [{"dim": "repo"}]}
```

```json
{"shape": "compare", "compare": {"mode": "previous"},
 "left":  {"window": {"start": "2026-10-25", "end": "2026-11-22"}, "block": { … }},
 "right": {"window": {"start": "2026-09-27", "end": "2026-10-25"}, "block": { … }},
 "delta": [{"repo": "DEMO/widget", "metric": "review_wait", "p50": -1.48, "p85": -11.16,
            "n_left": 77, "n_right": 74}]}
```

Modes:

- `previous` — the same-length window immediately before;
- `window` — an explicit `{start,end}` supplied by the caller (paired cohort);
- `annotation` — before/after an intervention window id, with the same length on
  each side.

Rules: groups align by key; a group missing on one side gets null, not zero; the
delta is null if either side is below `min_n`, with a reason; `cohort` differences
are **not** a compare mode (completed vs open are different populations, not a
trend); series comparison is out of scope in v1 (ask two series).

**Titles:** group keys as in S1.

### 7.8 S7 — joined dimensions (capability)

Not a shape; a property of `group_by`/`filters`. A dimension declares `join` and
`fanout` (§5.2). Example: "wait by epic" over PR episodes joins PR → ticket →
epic. With `fanout: explode` a PR with three tickets appears three times; the
server rejects `sum`/`mean` over an exploded dimension with `fanout_required` and
names `primary`/`split`. The response block carries the fan-out policy it used, so
a reader can see whether hours were divided or repeated.

### 7.9 S8 — absence predicates (capability)

Not a shape; boolean dimensions from §5.3. Examples: "stories with no PR, by
epic" is `shape: aggregate`, `metrics: [{name:"story_count"}]`,
`group_by: [{"dim":"epic"}]`, `filters: {"has_pr": {"eq": false}}`. The boolean is
computed by the hygiene function, so the query and the page cannot drift. No
`not_exists` language; if a future absence is not covered, add a dimension, not a
join operator.

### 7.10 S9 — correlation, histogram, threshold (capability)

Aggregates on S1/S2, with their own `min_n` (higher than a mean):

- `corr` — Pearson r over paired samples, returned with `n` and the x/y units; the
  pair must be declared in the registry (size vs wait, rounds vs cycle).
- `histogram` — bins from the page's definition, versioned in the registry; the
  response returns `edges` and counts, never model-chosen bins.
- `reference` — `{"metric":"review_wait","quantile":0.85}` plus
  `aggs:["share_over"]`; the server computes the cohort threshold and returns it
  in `reference_value`, so "share over p85" is one number with one population
  instead of two calls the model compares itself.

### 7.11 S10 — cohort and censoring (capability)

Not a shape; a per-metric field that names **which population the sample comes
from**. Completion metrics (`cycle`, `review_wait`, `segment_hours`) declare
`cohorts: [completed, open]` with `default_cohort: completed`; flow metrics
(`wip`, `queue_length`) declare `[snapshot, gauge_day]`; throughput declares
`[opened, merged]`.

```json
{"shape": "distribution", "metrics": [{"name": "cycle", "aggs": ["p50", "p85"], "cohort": "open"}],
 "window": {"days": 90}}
```

Rules:

- a quantile over `open` is **elapsed so far**, not a cycle; the block says
  `cohort: "open"` and `censored: true`, and the summary must not call it a
  completion;
- a completion metric asked for `open` is legal only if the metric declares it;
  otherwise a 400 lists the valid cohorts;
- a compare of two different cohorts is refused (`bad_filter`): completed vs open
  is not a trend, it is two populations;
- survival curves (median with censoring, Kaplan-Meier) remain a digest; the
  query layer only labels the cohort it sampled.

## 8. Title augmentation (plugin only)

Titles are the one thing the service does not have and must never receive. The
plugin already reads the operator's exported `titles_csv` for the digests; query
responses use the same file and the same source labelling.

### 8.1 Principle

The server returns **keys**. The plugin, which alone can read the operator's file,
attaches `summary`/`issuetype` as additive fields labelled `title_source:
"user-file"`. No title is ever sent to the service, cached server-side, or used in
a metric. A query answer with titles is still a query answer; it is not a digest.

### 8.2 Where titles attach

The registry declares `title_bearing: true` on the `ticket` and `epic`
dimensions; row entity allowlists declare their key fields. The plugin annotates
only:

| field / dimension | annotation |
|---|---|
| group dimension `ticket` | `ticket_title` on the row |
| group dimension `epic` | `epic_title` on the row |
| row field `key` | `title` |
| row field `ticket` | `ticket_title` |
| row field `epic` / `epic_key` | `epic_title` |
| row field `tickets` / `ticket_keys` (array) | `<field>_titles` object `{key: title}` |
| top-level `ticket` argument (digest tools) | `title` |

It does **not** guess from arbitrary strings: a field must be on the allowlist
**and** the value must be ticket-shaped (`^[A-Z][A-Z0-9]*-\d+$`), normalised like
the exporter (`STORY:` prefixes stripped, upper-cased). A row with no resolved title
gets no field; nothing is fabricated.

### 8.3 Labels and metadata

Every attached title carries `title_source: "user-file"`. The response carries
one top-level block:

```json
"titles": {"source": "user-file", "attached": 3, "rows": 211, "skipped": 0,
           "duplicates": 0, "age_h": 3}
```

`rows` is the file's title count; `skipped`/`duplicates` are the parser's counts;
`age_h` is the file's mtime age. When the file is absent or unconfigured:

```json
"titles": {"source": "none"}
```

When it is configured but broken (missing path, malformed header, unreadable):

```json
"titles": {"source": "none", "error": "titles_csv not found (…)"}
```

No per-query `gaps` entry is added for titles — it would appear on every query and
drown the real gaps; the metadata is the disclosure, and `describe` reports the
same state.

### 8.4 Multi-key rows and collisions

An array of tickets becomes a `{key: title}` map, because converting strings to
objects would change the payload's meaning. A map only includes keys that
resolved. Existing fields are never overwritten: if a future metric column is
named `title`, the annotation uses `ticket_title`/`epic_title` instead.

### 8.5 Budget after annotation

The server's 4 KB cap applies to its own payload. Titles add roughly 20–60 bytes
per annotated row, so the plugin:

1. annotates the returned rows;
2. measures the final content;
3. if it exceeds **4096 bytes**, drops **tail rows** until it fits, sets
   `truncated: true` and `rows_dropped`, and keeps every number inside a kept row;
4. never trims the `summary`, a block's `n`, a `columns` list, or a scalar block
   like `compare.delta`.

A titled row dropped by the budget is reported like any other trimmed row; the
metadata still says how many titles the file holds.

### 8.6 Discoverability and staleness

`describe.index` includes the plugin's `titles` state, so a model can see whether
titles are available before asking for them. `describe.metric` says which
dimensions are title-bearing. The file is re-read when its mtime changes (the
existing behaviour); a stale file is used as-is and its age is reported, never
silently hidden.

### 8.7 Tenant scope and privacy

The file is operator-scoped, one export per tenant; the plugin option is
configured per project/tenant. Keys are only unique within a tenant, so a file
from another tenant could attach a wrong summary — the documented contract is
"one file for the configured tenant", and a future exporter may add an optional
`tenant` column (backward compatible) for multi-tenant files. Titles are display
data: read-only, never uploaded, never used in filters or metrics.

## 9. Protocol 2 — the wire protocol (plugin ↔ service)

Internal, unversioned publicly, versioned in the document. Read-only.

### 9.1 Catalog

`GET /api/query/catalog?section=index|metric|dimensions|shapes&name=…&tenant=…`

Returns the registry projection, an `ETag`/`catalog_version`, and the limits. The
plugin forwards it as `describe`; the UI may use it later to build a query form.
The catalog is generated from the three existing metric catalogues plus the
dimension table; it is not hand-maintained twice.

### 9.2 Query

`POST /api/query?tenant=…` with the document from §7. Rules:

- `v` (added by the plugin) must be known; unknown versions are a 400.
- Filters are `{"eq": …}`, `{"in": […] }`, `{"range": {"gte": …, "lt": …}}` and,
  for boolean dimensions, `{"eq": true|false}`. No expressions.
- `order_by` names an aggregate or an allowlisted entity field; `limit` bounds
  groups; `row_limit` bounds entity rows.
- `min_n` may only raise a metric's floor, never lower it.

### 9.3 Response

```json
{
  "ok": true,
  "shape": "distribution",
  "v": 1,
  "catalog_version": "2026-12-05.1",
  "as_of": "2026-12-04T…Z",
  "window": {"days": 28, "label": "4 weeks", "start": "…", "end": "…"},
  "group_by": ["person"],
  "fanout": [],
  "blocks": [ … ],
  "caveats": [],
  "gaps": []
}
```

Each block carries `metric` (or `entity`), `shape`, `unit`, `basis`, `sample`,
`cohort`, `min_n`, `rows_total`/`points_total`, `columns`/`fields`, and its
payload: `rows`, `points`, `series` or `delta`. `fanout` lists any joined
dimension and its policy.

### 9.4 Errors

`400` with `{ok:false, code, error, path, valid?}`. Codes:
`invalid_document`, `unknown_version`, `unknown_metric`, `unknown_dimension`,
`unknown_aggregate`, `unknown_field`, `bad_window`, `bad_point`, `bad_filter`,
`fanout_required`, `too_many_groups`, `budget`. `404` for unknown tenant; `503`
for a store that cannot be read. `valid` is bounded (≤ 20 entries).

### 9.5 Execution pipeline

1. validate document, resolve tenant and the cached bundle;
2. resolve window or point, and each metric's cohort;
3. apply filters on the fact family (push down before any join);
4. join declared dimensions in their declared fan-out mode;
5. group, aggregate, compute quantiles, apply `min_n`;
6. order, limit, trim to budget;
7. envelope with `as_of`, window, fan-out, caveats, gaps, `catalog_version`;
8. cache by `(tenant, store stamp, canonical document)`; catalog by version.

No step calls an LLM, reads DuckDB outside the metric functions, or writes
anything. `POST` is transport, not mutation.

### 9.6 Limits and safety

- 3 metrics, 2 group dimensions, 100 groups, 50 entity rows, 3,650-day window;
- 2 s query budget; a timeout is a failure with a sentence, never a partial number;
- 4 KB byte cap on the wire; the plugin applies its own cap after titles;
- no raw events, comment text, titles, annotations text, or another tenant;
- the configured tenant is the boundary: an explicit `tenant` query is refused or
  overridden exactly as the digest tools already do.

### 9.7 Efficiency

Warm bundle: 32k intervals, 9k wait episodes in 0.04 s. Targets: **warm p95 < 200
ms**, cold within the bundle build (~1.6 s). Only if that misses, materialise per
fact family and let DuckDB aggregate:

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

## 10. How the two protocols map

| P1 tool field | P2 document field | owner of the meaning |
|---|---|---|
| `shape` | `shape` | registry (valid shapes per metric) |
| `metrics[].name` | `metrics[].name` | registry |
| `metrics[].aggs` | `metrics[].aggs` | registry |
| `metrics[].cohort` | `metrics[].cohort` | registry |
| `entity`, `fields` | same | registry (entity allowlist) |
| `window` / `at` | same | server |
| `bucket` | same | server (bucket catalogue) |
| `group_by[].dim` | same | registry (join + fan-out) |
| `filters` | same | registry (types, allowed values) |
| `compare` / `reference` | same | server + registry |
| `order_by`/`limit`/`row_limit` | same | server |
| `min_n` | same | registry (floor is a minimum) |
| — | `v` | plugin adds `1` |
| tenant option | `?tenant=` | plugin (configured tenant is the boundary) |
| `summary` | — | plugin (mechanical, from the first block) |
| `titles` | — | plugin (from the operator's file; never sent) |

Validation is two-stage by design: the tool schema stops malformed shapes before a
round trip; the server is authoritative for names, values, joins and floors.

## 11. The four hard semantics

### 11.1 Fan-out

`group_by: epic` on PR waits must choose `explode`, `primary` or `split` (§5.2).
The default is declared by the dimension, not chosen by the model. `explode` with
`sum`/`mean` is rejected with `fanout_required`; the response names the policy it
used. This is the class of error that produced doubled numbers in earlier
iterations; it must be impossible to make silently.

### 11.2 Censoring

Every metric declares its cohort. Open PRs and open stories are `open`, not
`completed`; a quantile over `completed` says so in the block. Asking for
`cohort: open` on a completion metric is a 400 with the valid cohorts listed. A
survival curve is a digest, not a query; the query layer only labels the cohort
it sampled.

### 11.3 Absence

Declared boolean dimensions, computed by the page's own functions, filtered with
`eq`. "Stories with no PR" and "Done with an open PR" agree with hygiene by
construction instead of re-deriving a negative join.

### 11.4 Buckets and compare

Series require a bucket and a gap policy; compare requires both populations and
returns their `n` beside the delta. A delta without its two populations is the
round-1 B1 bug in a new place and is rejected by the envelope tests.

## 12. What stays a digest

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

## 13. Corpus and acceptance

One or two questions per shape:

| shape | question |
|---|---|
| S1 | median wait by repo, 28 d |
| S2 | one reviewer's wait at p50/p75/p85 (and WIP at the same quantiles) |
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
3. responses ≤ 4 KB (including titles after §8.5), warm p95 < 200 ms;
4. invalid documents return a code, a sentence and a bounded `valid` list;
5. `explode` + `sum` is refused; a compare block carries both `n`s; a cohort
   mismatch is refused;
6. no request reaches raw events, comment text, titles, another tenant, or a write;
7. every title attached comes from the file and is labelled `user-file`; a query
   with no file still answers, with `titles: {"source": "none"}`.

## 14. Phases

| phase | what | effort |
|---|---|---|
| 0 | unify the three catalogues; registry records; `shape`/`cohort`/`v`; catalog endpoint | ½ day |
| 1 | `/api/query` for S1/S2/S3 over holder intervals + PR/story facts; person/repo; quantiles; agreement tests | 1½ days |
| 2 | S8 boolean dimensions + S5 rows with field allowlists | 1 day |
| 3 | S4 point/overlap + S7 join/fan-out policy | 1 day |
| 4 | S6 compare + S9 reference/histogram/corr | 1 day |
| 5 | plugin `describe`/`query`, schemas, errors, 4 KB cap, summary, title augmentation, catalog cache; node tests | 1 day |
| 6 | materialised facts only if p95 latency misses | 1 day |

## 15. Open questions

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
8. **Titles for rows with many tickets:** a map of every key can be large; should
   the plugin annotate the first N keys in a row, or only the dimension used in
   the query?

## 16. One incidental finding

`BallCourt.open_prs` checks `pr.get("closed_at")`, but PR dicts carry `closed_ts`
— so the property returns every PR as open. Nothing calls it today, which is why
it has not mattered; a new fact table must not copy it. One-line fix in a later
change.

## Decision

Adopt the two-protocol design. Keep the eleven digests for narrative and
inference; add a **unified metric registry** and a **versioned JSON query
document** executed server-side over the cached bundle (materialised facts only if
latency demands), exposed to the model as exactly two tools: `describe` and
`query`. Six response shapes and four declared capabilities cover S1–S10. The
plugin adds no semantics: it forwards the document, caps the bytes, generates a
mechanical summary, and attaches titles from the operator's file — the only
information the service does not and must not hold. GraphQL is out.
