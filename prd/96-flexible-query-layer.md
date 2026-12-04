# 96 — a query layer the tools can push down to

Status: **analysis / draft. No implementation.**

Companion: **prd/97** inventories the analysis bundle and asks whether this
design's vocabulary is wide enough for it — it is not (three of ten shapes).

## The test that failed

A lead asked, in plain words:

> "What is one reviewer's WIP and the wait on them at the 50th, 75th and 85th percentile?"

That is one ordinary question. The 11-tool catalogue could not answer it:

- `people` reports per-person **mean** WIP and **median** wait; no quantiles.
- `reviews` reports the process-wide median/p90; no per-person distribution.
- `raw` cannot reach `/api/insights` (1,118,313 B) because the cap is 64 KB, and
  even if it could, the model would hold ~1.1 MB to read one row.
- Answering it honestly required a **throwaway Python script** importing the
  analysis layer and calling `_episodes()` by hand.

Measured after the fact: once the analysis bundle is loaded, the full review-wait
episode set is **8,968 episodes across 67 people in 0.04 s** (bundle build 1.57 s,
cached thereafter). The data and the compute were never the problem. The
**surface** was: the catalogue has eleven fixed questions and no way to express
"this metric, grouped by that dimension, at these quantiles, in this window".

This is the gap the next layer has to close.

## What "flexible" has to mean

Not "arbitrary SQL". A bounded set of **question shapes** covers the corpus:

| shape | example | today |
|---|---|---|
| scalar | "median cycle, 28 d" | digest |
| ranked groups | "top reviewers by p85 wait" | digest (fixed ranks) |
| **distribution** | "one reviewer's wait, p50/p75/p85" | **missing** |
| **grouped distribution** | "p85 wait by repo" | **missing** |
| trend/series | "weekly p50 wait" | missing (trend digest is fixed) |
| filtered list | "PRs waiting > 40 h, with owner" | partially (`people`, `sprint`) |
| composition | "why is this epic late" | digest (correctly fixed) |

The missing column is one shape: **aggregate a declared metric over a declared
dimension, in a declared window, at declared quantiles**. That is a semantic-layer
query, not a graph traversal and not free-form analytics.

## Why the current protocol cannot express it

1. The plugin is a 1:1 proxy to ten digest routes. Its flexibility is the union of
   their arguments (`days`, `key`, `id`).
2. The digests are compositions, not primitives: they answer a narrative question
   and choose their own population, quantiles and top-N. There is no way to ask
   for a different grouping or a different quantile without a new route.
3. The one "flexible" escape hatch, `raw`, is a byte pipe: it fetches whole page
   payloads and caps at 64 KB. It pushes **none** of the computation down.
4. Adding one route per question does not scale: each new percentile × dimension ×
   window is a new endpoint, test and release.

## Options

| option | expressiveness | pushes computation down | safety | model ergonomics | verdict |
|---|---|---|---|---|---|
| A. more parameters on the 11 tools (`person`, `quantiles`) | low — each metric still fixed | yes | good | good | useful stop-gap, combinatorial |
| B. **GraphQL** in plugin → API | medium for graphs, weak for aggregates | only via custom resolvers | more surface (depth, aliases, per-field auth) | a second language inside a tool argument | **no** as the foundation |
| C. **JSON query document + metric registry** | high for the shapes above | **yes** — server owns execution | closed vocabulary, validatable | native to tool calling | **recommended** |
| D. read-only SQL over views | maximal | yes (DuckDB) | schema leak, cost/DoS, model errors, pseudonymity boundary | models write SQL badly | operator-only escape hatch, not a tool |
| E. Malloy / PRQL | high | yes (compiler → SQL) | needs the semantic layer anyway | new language to learn | overkill |
| F. OData `$filter`/`$expand` | low | partly | okay | verbose | no aggregations/quantiles |

### GraphQL, examined properly

What it would buy:

- one typed schema and introspection, so a client can discover fields;
- selection sets and aliases, so one round trip can shape the response;
- nesting (`person → PRs → reviews`) without bespoke endpoints;
- schema evolution without URL versioning.

Why it does not fit this problem:

- **GraphQL has no standard aggregation, grouping or quantiles.** You add
  arguments and custom fields (`person(name: "X") { wait(window: 28) { p85 } }`),
  at which point the "query language" is a bespoke DSL wearing GraphQL syntax.
- **Resolvers fan out.** A `groupBy` or a per-person quantile either becomes one
  resolver call per person (N+1) or a batch loader that reimplements the registry
  anyway. GraphQL does not push down; the registry does.
- **The model pays for syntax.** Today the tool arguments are JSON validated by a
  JSON Schema. A GraphQL query is an opaque string inside a tool argument: no
  schema validation at the tool boundary, longer error messages, and a new class
  of mistakes (selection sets, fragments) that have nothing to do with the
  question.
- **Caching and limits become bespoke.** Query documents arrive as POST bodies;
  depth/complexity/cost limits are all custom; per-field authorisation is more
  surface than one read-only query document.
- **It solves a problem we do not have.** There is one client (the plugin), one
  local service, and aggregate-heavy questions. GraphQL's strengths are many
  clients and partial projections of an entity graph.

Where GraphQL *could* appear later: as a thin facade over the same registry
resolvers, if a second client (web/IDE) needs typed entity graphs. It should not
be the foundation, and it should not replace the registry.

## The recommended design

**A versioned JSON query document, executed server-side against a metric
registry; two plugin tools (`describe` and `query`); the eleven digests stay for
narrative questions.**

The plugin stays a thin, dumb proxy: it validates the document shape, forwards
it, caps the response and never encodes metric semantics. The server owns the
vocabulary, the populations and the execution.

### 1. The registry

Each metric declares what it is and what may be asked of it:

```yaml
review_wait:
  unit: h
  basis: business          # hours_mode
  sample: episode          # one sample per (person, PR) wait run
  min_n: 5
  dims: [person, role, repo, pr, ticket, required, state]
  aggs: [count, mean, p50, p75, p85, p90, max]

wip:
  unit: items
  basis: items
  sample: day              # one sample per person-day gauge
  min_n: 7
  dims: [person, role, repo, date]
  aggs: [mean, p50, p75, p85, max, last]
```

The registry is the contract. It is also the **safety boundary**: nothing that is
not a declared metric × declared dimension × declared aggregate can be requested.

Start with the metrics that already exist as functions and answer the missing
shapes: `review_wait`, `author_wait`, `queue_wait`, `wip`, `wip_age`, `cycle`,
`segment_hours`, `first_review`, `rounds`, `throughput`. Dimensions from the
closed vocabularies: `person`, `role`, `repo`, `ticket`, `epic`, `sprint`,
`segment`, `state`, `required`, `label`, `day`/`week`.

The distinction that matters and the current API blurs: **`sample: episode`
versus `sample: day`**. A wait distribution is over episodes; a WIP distribution
is over daily gauges. They cannot share a row; the response must not pretend they
do.

### 2. The query document

```json
{
  "version": 1,
  "metrics": [
    {"name": "review_wait", "aggs": ["count", "mean", "p50", "p75", "p85"]},
    {"name": "wip", "aggs": ["mean", "p50", "p75", "p85", "last"]}
  ],
  "window": {"days": 28},
  "group_by": ["person"],
  "filters": {"person": ["AbCd"]},
  "min_n": 5,
  "limit": 50
}
```

Rules:

- `window` is `{days}` or `{start, end}`; the response echoes the resolved window
  and the `as_of`.
- `group_by` may be empty (one row), one dimension, or two (bounded cardinality).
- `filters` are equality/`in` only, on declared dimensions; no expressions.
- `aggs` are a subset of the metric's declared aggregates; `p*` uses the repo's
  **nearest-rank** rule, documented in the response.
- `min_n` is per metric; below it the aggregate is `null` with a `gap`, never a
  number over three samples.
- `limit` bounds groups; `rows_total` reports how many existed.

### 3. The response

Blocks, because metrics have different sample units:

```json
{
  "ok": true,
  "as_of": "2026-12-04T…Z",
  "window": {"days": 28, "label": "4 weeks"},
  "group_by": ["person"],
  "blocks": [
    {"metric": "review_wait", "unit": "h", "basis": "business", "sample": "episode",
     "min_n": 5, "rows_total": 1,
     "columns": ["person", "n", "mean", "p50", "p75", "p85"],
     "rows": [{"person": "AbCd", "n": 63, "mean": 4.78, "p50": 1.24, "p75": 6.54, "p85": 8.0}]},
    {"metric": "wip", "unit": "items", "basis": "items", "sample": "day",
     "min_n": 7, "rows_total": 1,
     "columns": ["person", "n", "mean", "p50", "p75", "p85", "last"],
     "rows": [{"person": "AbCd", "n": 29, "mean": 2.17, "p50": 1, "p75": 4, "p85": 5, "last": 1}]}
  ],
  "caveats": [],
  "gaps": []
}
```

That question becomes **one call, ~400 bytes**, instead of 1.1 MB or a script.

### 4. Efficiency: where the push-down actually comes from

GraphQL would not make this faster; **reusing the cached analysis bundle and
aggregating near the data** does.

- The service already caches one bundle per (tenant, store stamp, calendar). The
  first build is ~1.6 s; after that it is memory.
- The all-time review episodes are 8,968 rows in 0.04 s; sorting one person's 63
  values is free. A warm query should be **< 50 ms**; cold is the existing bundle
  cost, the same as any page.
- Scale path, only if needed: materialise `fact_review_episode`, `fact_author_wait`,
  `gauge_wip_daily`, `fact_segment` at ingest (or lazily per store stamp) and let
  DuckDB do `group by` + `quantile_cont`. Then the Python aggregation disappears
  and the cold cost becomes a table scan of ~10⁴–10⁶ rows.
- Cache key: `(tenant, store stamp, calendar stamp, canonical query JSON)`; LRU.
  Quantile requests are cheap enough that caching is an optimisation, not a
  correctness requirement.

### 5. The protocol surface

- `GET /api/query/catalog` — registry version, metrics, dims, aggs, sample units,
  min_n, units. Internal, ≤ 4 KB; used by `describe`.
- `POST /api/query` — the document above. POST because the document is structured
  and may be long; the operation is **read-only and idempotent**, and follows no
  redirects.
- Errors: `400` with `ok:false`, a sentence, and a bounded `valid` list
  (`unknown metric "wait"`, `valid: review_wait, author_wait, queue_wait`).
- Budget: server trims groups to 4 KB; never trims a number out of a returned
  row. `rows_total` and `truncated` keep the reader honest.

### 6. Why not just SQL

A read-only SQL view would be more expressive, and DuckDB would execute it fast.
It is rejected as a **tool** because:

- it exposes the store's schema and invites joins the pseudonymity/allowlist
  contract never agreed to;
- cost control becomes query planning (scans, cartesian joins) rather than a
  registry;
- the model is materially worse at writing correct SQL than at filling a closed
  JSON schema, and every mistake is a failed turn;
- "no SQL, no store access" is a stated invariant of the tool layer (prd/95).

SQL remains a legitimate **execution backend** behind the registry, invisible to
the model, and an operator-only escape hatch outside the tool surface if it ever
earns its keep.

## What this does not replace

The digests are not made redundant. They answer composed, opinionated questions:
the constraint and the lever; the sprint forecast or its refusal; the epic's stuck
list; the hygiene composition. Those are **narratives with chosen populations**,
and choosing the population is the analysis. A query layer returns slices; it
should not guess which slice is the story.

The rule of thumb:

- **query** when the question names a metric, a slice and a shape;
- **digest** when the question asks "what matters" or "why".

## Evaluation: a flex corpus

Add 20–30 questions of the missing shapes, with expected answer shapes, to the
existing 24:

1. one person's wait at p50/p75/p85 (the test that started this);
2. top 5 reviewers by p85 first-review wait, `n ≥ 10`;
3. WIP distribution by role over 28 days;
4. longest review waits by repo (median/p85);
5. story cycle by epic at p50/p85;
6. segment hours by sprint;
7. weekly p50/p85 wait trend;
8. PRs waiting > 40 h, with owner and ticket;
9. throughput by repo and week;
10. "who owes the most right now" as a current gauge.

Acceptance:

- each corpus question answerable in **one** `query` call after one `describe`;
- every returned number agrees with the page/analysis function that defines it;
- response ≤ 4 KB, warm latency < 200 ms (p95), cold within the bundle cost;
- invalid metric/dimension/aggregate returns a sentence and a bounded `valid` list;
- no request can reach raw events, comments, titles or another tenant.

## Phases

| phase | what | effort |
|---|---|---|
| 0 | flex corpus + registry draft (10 metrics, 8 dims) | ½ day |
| 1 | `/api/query` + catalog for `review_wait`, `wip`, `queue_wait`; person/repo; quantiles; pytest agreement | 1½ days |
| 2 | plugin `describe` + `query`, JSON schema, error surface, 4 KB cap; node tests | ½ day |
| 3 | flex bench (coverage, bytes, latency) + fuzz invalid documents | ½ day |
| 4 | expand metrics and row lists; optionally re-implement digests on the registry | 1–2 days |
| 5 | materialised facts + DuckDB quantiles **only if** p95 latency misses the target | 1 day |

## Open questions

1. **One call, many metrics?** The blocks model assumes different sample units in
   one response; the alternative is one metric per call (simpler, more round trips).
2. **Dynamic tool schema?** The plugin can fetch the catalog at setup and generate
   enums for `query` (better validation) at the cost of a startup dependency and a
   reload when the catalog changes.
3. **Row-level lists.** "Which PRs" needs ids, tickets, ages, owners. Which fields
   are allowlisted, and is a top-N list still a digest-shaped answer?
4. **Quantile rule.** nearest-rank is already the repo's rule (`_percentile`);
   continuous interpolation would change p85 values. Stick to nearest-rank and say so.
5. **min_n per metric**, not global: 5 episodes and 7 daily gauges are different
   populations; the registry must carry it.
6. **Named queries.** A tiny server-side library ("owed reviews", "top wait")
   would save tokens and mistakes, but it is the fixed catalogue again. Prefer the
   registry; add named queries only if the corpus shows repeated boilerplate.
7. **Does the UI get the query API too?** If the registry is the semantic layer,
   the pages could eventually read from it; that is a larger migration and not
   required for the tools.
8. **GraphQL later?** If a second client needs typed entity graphs, a GraphQL
   facade over the same resolvers is cheap. It should not own the aggregates.

## Decision

Adopt **C**. Keep the digests, add a **versioned JSON query document + registry**
executed server-side over the cached analysis bundle, and expose exactly two new
tools: `describe` (the vocabulary) and `query` (the slice). Reject GraphQL as the
foundation; it is a projection language without aggregation, and the push-down we
need lives in the registry and the cached data, not in the wire format.
