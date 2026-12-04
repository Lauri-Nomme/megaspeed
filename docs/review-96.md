# Review — prd/96 flexible query layer

Status: **addressed in the revised prd/96 (revision 2); verification pending.**

Reviewed: `prd/96-flexible-query-layer.md` at `34e2965`, against prd/95, both QA
rounds, and the analysis/plugin code. Read-only checks: the analysis layer loaded
from the live store path (never printed), four `curl` reads of the live server on
`127.0.0.1:8766`. Scripts in `/tmp/opencode/review96/`. Keys are `DEMO-…`, the
repo is `DEMO/widget`.

## Verdict

**Approve with changes — but not as "design complete".** The direction is right
and worth keeping: one closed document, one server-side registry, two tools, the
plugin as a forwarder. What is not right is the claim that six shapes and a
registry "cover S1–S10". Five things block implementation: the fan-out policy
cannot be expressed in the document (C1); one `window` field hides at least three
population rules (C2); the cohort rules contradict each other and the schema
(C3); the point shape fails on "right now" and on 87 PRs with interval gaps (C4);
and "agreement is structural" is false while the pages call the old block
functions (C5). The design's own S1 and S6 examples quote cycle-time numbers
under `review_wait` — the mis-paired label class the last two QA rounds fixed.
Seven must-fixes, all additive to the design; none needs a rethink.

## What is strong

- One AST, server-authoritative names, a bounded `valid` list on every rejection
  (§6.4, §9.4): this is the recovery path that was missing in QA M13.
- "No number without its population" carried into the envelope, compare deltas
  with both `n`s, and null-not-zero for a missing group (§4.6, §7.7).
- Fan-out named as a first-class hard semantic, even though the mechanism is
  incomplete (C1).
- Censoring labelled in the block rather than inferred by the reader (§7.11).
- Titles stay out of the service, and a title can never reach a filter or a
  metric because the server never receives one.
- The §2 bundle counts are real: 32,237 intervals, 2,574 PRs, 16,605 commits,
  2,320 stories, 106 sprints, 71 epics, and 8,968 episodes over 67 people in
  0.047 s (recomputed offline).

## Findings

### Critical

**C1 — The fan-out policy cannot be chosen, and only two aggregates are protected.**
§7.8: the server "rejects `sum`/`mean` over an exploded dimension with
`fanout_required` and names `primary`/`split`". The document has nowhere to put
the answer: `group_by` items are `{"dim": …}` only (§6.2 l.255–258) and §11.1
says "the default is declared by the dimension, not chosen by the model". Open
question 4 asks who chooses; §7.8 presumes the query does. Corpus S7 ("wait by
epic, with the fan-out stated") is therefore not answerable in one call.
Separately, `count`, the quantiles and `share` are allowed under `explode`: a PR
with three tickets becomes three samples, so `count` triple-counts and p50 is
weighted toward multi-ticket PRs (136 of 2,574 PRs carry more than one ticket).
`split` is worse: it rewrites sample values (hours ÷ k), which breaks §4.2 ("no
query re-implements a metric") and biases every quantile downward.
*Fix:* add `group_by[].fanout` (`primary|explode`), make `explode` legal only
with `count_distinct`-style aggregates or none, drop `split` from v1, and put the
policy in every block. Sprint is also multi-valued for stories (3,777
`sprint_added` against 1,969 `sprint_removed` events = carry), so it needs the
same declaration as `epic`.

**C2 — One `window` field, at least three population rules, and no anchor.**
`rules.window_for` documents the page cohort as "items *created* inside it";
`rules._episodes` selects by interval **overlap** and adds whole-interval hours
(`interval.hours_for(person)`, no clipping). Measured at 28 days: 395 episodes,
13 of which started before the window and carry their full length. A third rule
applies to throughput (`merged` inside the bucket) and a fourth to gauges. The
document never says which rule a metric uses, whether samples are clipped, or
that a relative window ends at the store snapshot (2026-11-22, 13 days before
this review) rather than at request time. Compare inherits the problem: an
episode straddling the boundary is counted in full on both sides. Acceptance 2
("agrees with the page/function that defines it") cannot be tested without this.
*Fix:* add `window_kind: created|overlapped|closed_in|sampled` to the metric
record, a clipping rule per kind, state the snapshot anchor in §9.2, and put
`start`/`end` in every block.

**C3 — Cohort rules contradict each other and the schema.**
§5.1 gives `review_wait` `cohorts: [completed, open]`; §7.11 says an `open`
quantile on a completion metric is legal when declared and is labelled
`censored`; §11.2 says "Asking for `cohort: open` on a completion metric is a
400". The P1 enum is `[completed, open, opened, merged]` (l.242) but §7.11 says
flow metrics declare `[snapshot, gauge_day]` — values the tool schema rejects.
"Compare of two different cohorts is refused" (§7.11) cannot be expressed:
cohorts are per metric and `compare` is `{}`. §3's table row "S6 | compare /
cohort" and the S10 heading say the opposite of the rule. The function the
record names (`computes: rules.reviewer_responsiveness`) has no cohort notion
and already excludes 2,169 unrequired episodes from its median (all-time
`review_n` 6,799 + `unrequired_n` 2,169 = the 8,968 the design quotes).
*Fix:* one cohort table per `sample` kind; every metric declares `cohorts` and
`censored_cohorts`; the P1 enum is derived from the registry; delete the cohort
row from S6 and the refusal from §7.11 (it is a validation error, not a compare
rule); make `required` an explicit default filter on `review_wait`.

**C4 — The point shape fails its own corpus question.**
"Who holds PR #123 right now" needs `at`, and "`at` must be … at or before the
snapshot; a future point is a 400" (§7.5). With a snapshot 13 days old, "right
now" is a 400 and the model has no way to learn the snapshot time before its
first query. "The answer is the interval row that contains `at`" is also false
for some PRs: the live court has **95 gaps between consecutive intervals across
87 PRs** (median 12.4 h, longest 12,404 h), where no row contains `at`.
*Fix:* `at` is optional and defaults to the snapshot (`at: "snapshot"`); a point
in a gap returns the preceding interval with `stale_interval: true` and its age,
or an empty block with a reason — state which.

**C5 — "Agreement is structural" is not true, and phase 0 is sized for a fiction.**
§5 says three catalogues exist and must be unified. `trend.METRICS` is a
catalogue of 11 ids with the quantile baked into the id (`cycle_median`,
`cycle_p85`, unit `hours`); `rules.metrics()` is a bag of 27 hand-written blocks
with 10–25 fields each (`pr_size` 18, `rework_loops` 24) and their own cohorts
inside the function; `jira.metrics()` is merged into that same dict. None yields
samples. Every query metric therefore needs a new sample emitter, and the page
keeps calling the old block — so agreement is re-tested, not structural, unless
the pages are refactored (open question 7 defers that). "Unify … ½ day" is not
credible. The index also cannot fit: ~27 blocks flatten to well over 100 atomic
metrics; at ~80 B each that is over 4 KB before dimensions.
*Fix:* phase 0 becomes "pick 8–10 v1 metrics, write a sample emitter for each,
prove equality against the block, and route the digest through the emitter where
it is cheap"; the index lists metric *families*; drop "structural".

### Major

**M1 — Measure filters are undefined.** S5 filters on `waiting_h`
(`{"range": {"gte": 40}}`), which is not a dimension. For aggregate shapes the
same filter would be a HAVING, not the WHERE of §9.5 step 3 ("push down before
any join"). `filters` also mixes three namespaces (dimension, entity field,
measure). *Fix:* `filters` = dimensions only; `where` (rows only) = allowlisted
fields; no measure filter on aggregate shapes in v1.

**M2 — The 4 KB budget contradicts the limits, and trimming is under-specified.**
`limit` max 100 and two group dimensions cannot fit in 4 KB (≈25 rows do); a
3650-day daily series is ~3,650 points (≈255 KB), a weekly one ~521; nothing
says whether that is a `budget` error or a trim, and dropping "tail rows" from a
series silently removes the latest or oldest points. `too_many_groups` (§9.4)
contradicts "`limit` bounds groups … `rows_total` says how many existed"
(§7.2). `truncated` exists only in the P1 envelope (§6.3) though the server does
the trimming (§9.3 has no such field), and with up to three blocks it is unclear
which block was trimmed. Suppressed rows (nulls) consume budget and can push out
real rows. *Fix:* per-block `rows_returned`/`points_total`; series cap by
`points ≤ 60` with `every` down-sampling or a `budget` error; `limit` max 25;
suppress-and-drop beyond the first few.

**M3 — Title budget after annotation changes which numbers are visible.**
§8.5 lets the plugin drop rows after the server chose them, so the same query
returns fewer rows when a titles file exists. No per-title length cap exists;
QA m-7 showed a 5,000-character title, and `compare.delta`/`point` blocks are
"never trimmed", so one long title makes the answer over budget with no remedy.
`attached` does not say whether it counts dropped rows (QA m-7, still open).
*Fix:* cap a title at ~120 characters with `title_truncated`; server cap 3.5 KB
plus a fixed 0.5 KB title allowance; count `attached` after trimming.

**M4 — Titles: three inconsistencies with prd/95 and with itself.** The table in
§8.2 attaches only a title; prd/95 and `attachTitles` also attach `issuetype`.
§8.1 says every attached title is labelled `title_source`; §8.3 says one
top-level block. §8.7 defers the tenant column: keys are only unique per tenant,
so a file from another tenant silently attaches a wrong summary, and the plugin
already knows the configured tenant and the export's filename convention.
`age_h` is the file's mtime age, not the data's age — a re-saved year-old export
reads `age_h: 0`. *Fix:* state `issuetype` yes/no; per-row label or top-level,
not both; warn when the filename's tenant differs from the configured one.

**M5 — Absence dimensions assert a negative the store cannot know.** §5.3
declares `has_links` and `has_target`. `analysis/jira.py` (l.333–335) says an
empty link list "is not 'no dependencies', it is 'this store has never seen a
link'", and 0 of 2,320 stories carry a target. "Epics with no target" (S8) would
return 71 of 71 as a fact. The query envelope has `gaps`, but no rule says when
the server fills it; prd/95 requires it on every tool. *Fix:* a registry flag
`field_pending` on those dimensions; a query touching one gets the prd/95 `gaps`
entry and a caveat, never a bare count.

**M6 — Compare by annotation is untestable and under-specified.** The live store
has zero annotations; annotation ids are not in `describe`; `window` is required
for compare (§7.1) yet derived in annotation mode; truncation when the
annotation is near the snapshot is unstated. *Fix:* `describe` gains
`what: annotations` (ids and kinds); `window` is forbidden in `annotation`
mode; state the truncation rule; mark the mode untestable on this store.

**M7 — S9 mixes a missing aggregate with an ambiguous population.** `share_over`
is not in §5.4 or in any metric record. "Share over p85" has two populations
(threshold cohort, counted cohort); if the threshold comes from the same
filtered window the answer is ≈15 % by construction. The "declared pairs" are
bespoke definitions, not generic aggregates: the page's rounds–cycle r = 0.551
(n = 2,393) excludes pure rebases, push-unapprovals and pre-first-review events.
Diff sizes are partial (§2). *Fix:* either drop S9 from v1 or define `reference`
with `reference_population`, its own `n`, and registry-pinned pair definitions
plus a coverage count for size.

**M8 — Wire-level gaps.** (a) `/api/query` is the first POST that is a read; the
server's only POST guard is `_write_denied` (origin check). A cross-site page
can make the server compute. (b) The tenant boundary is plugin-only; with no
tenant configured the server answers with its default tenant, which changes when
a store is added. (c) No concurrency cap: queries are pure Python under the GIL,
the "warm p95 < 200 ms" target is for an idle server, and QA round 1 already saw
10 concurrent calls serialised at 4.9 s wall. (d) "2 s budget" has no
enforcement design; Python cannot cancel the metric function. (e) The bundle
cache is a single entry (`_analysis_cache`, "switching tenants rebuilds"), and
the cold build runs outside `_analysis_lock`, so two cold requests build twice.
(f) The result cache key omits `catalog_version`; a deploy that changes a
definition serves stale answers until the store stamp moves. A result computed
from the old bundle must not be cached under a stamp read after the reload.
*Fix:* origin check on the POST; a semaphore (2) with a `busy` code; cooperative
deadline checks between stages; bundle identity captured at step 1 is the cache
key; `catalog_version` in the key.

**M9 — Model ergonomics: the corpus is not answerable after one `describe`.**
Person ids, sprint ids and annotation ids are undiscoverable; the per-entity
field allowlist is not in `describe` (the model will send `owner`, get
`unknown_field`, retry); the index gives a dimension *count*, not names, so the
first `group_by` is a guess; `limit` and `row_limit` are two names for one idea;
`distribution` and `aggregate` differ only by default aggregates; the P1 error
drops `code` and `path` (§6.4 against §9.4), which the model needs to react to
`fanout_required`. "Wait" is ambiguous between `review_wait` and `cycle`.
*Fix:* acceptance 1 becomes "≤ 2 `describe` calls"; `describe` gains
`what: entity` (fields) and `what: values` (person/sprint/annotation ids);
`row_limit` → `limit` everywhere; merge `distribution` into `aggregate`; pass
`code`/`path` through; metric descriptions say "wait on a reviewer" versus
"PR opened → merged".

**M10 — The schema is not closed where it matters, and stage-1 validation is not
enforced.** `filters`, `compare`, `reference` are bare objects and `group_by`
items lack `additionalProperties: false`, against "closed … at every level"
(§6.2). QA m-10 (open) showed the real tool surface coerces `days:"7"` and
ignores extra properties. §7.1 defaults (`aggs: metric.default_aggs`) need the
catalog, so whichever side applies them holds semantics. *Fix:* the plugin
validates in code before sending (it owns the catalog); defaults are applied by
the server and echoed in the response; give `compare` and `reference` real
schemas.

**M11 — Nothing observes a query.** No `server_ms`, no query id, no log of
rejected documents, no size field. Rejection logs are how the registry is meant
to grow ("let the corpus decide", open question 6). *Fix:* `server_ms` and
`bytes` in the envelope; one structured log line per query (shape, metric ids,
code, ms) with no filter values.

### Minor

- **m1 Time and basis.** `day` is a UTC calendar day (§5.5) while business hours
  follow the tenant calendar; `basis: business` is hard-coded in the record, but
  `hours_mode` is wall-clock when no calendar loads. Basis is a response fact.
- **m2 `n` semantics.** `mean` of a pooled sample weights busy reviewers more
  than a mean of per-person medians; under `explode`, `n` counts joins, not
  samples. Say which `n` each aggregate counts.
- **m3 Determinism.** No tie-breaker for `order_by`; add "then group key
  ascending" or two calls can differ in row order.
- **m4 Error taxonomy.** `bad_filter` for a cohort mismatch, `bad_point` for a
  future `at` (a recoverable default), `too_many_groups` versus trimming.
- **m5 WIP.** Interval-overlap WIP (§7.5) is not the page's `mean_wip`, and p85
  of a daily gauge has no page number to agree with; say so in the block.
- **m6 `epic` dimension.** Stories name 151 distinct `epic_key` values against 71
  epic objects; grouping by `epic` includes non-epic keys. Declare the join.
- **m7 Field names.** `waiting_h` (S5) versus `waiting_hours` on `/api/delivery`;
  timeline fields `ts/activity/actor/state` exist on story events, but
  `attributes` is not addressed (free text?).
- **m8 Bots and the sentinel.** The registry never says `person` excludes bots
  (`court.bots`, 4 on this store) or how a synthetic queue label appears in
  `holders`. prd/95 Q17 requires "bots excluded".
- **m9 `summary` for compare.** "Generated from the first block" quotes one side
  only; omit it for `compare` unless both `n`s are quoted.
- **m10 Privacy.** `group_by: repo` puts repo slugs in model context (QA m4,
  open); the design says nothing about identifier values in responses.
- **m11 `v` is added by the plugin.** A plugin older than the server sends
  `v: 1` for a changed grammar; say that a catalog/grammar change bumps `v` and
  the server keeps accepting the previous one.

### Nit

- n1 §6.3 `window.label` "4 weeks" for `days: 28` — keep the label rule from the
  QA fixes (`28 days`), one convention.
- n2 §9.3 response `group_by` is `["person"]` while the request takes objects.
- n3 §7.6's example row has `waiting_h: 40.0` under `gte: 40` and
  `rows_total: 3`; fine, but label it as the single unassigned wait it is.

## Answers to the ten questions

1. **Shape coverage.** Not quite. Falls between shapes: any current-state
   question ("right now", C4); wait-by-epic (C1); before/after an annotation
   (M6); share over a threshold (M7). S3 groups+buckets is fine but cannot fit
   the budget (M2). S5 needs `where` separate from `filters` (M1). S6 group
   alignment is fine; its windows are not (C2, M6). S7/S10 are declared
   capabilities with no syntax (C1, C3). S8 needs a pending-field rule (M5).
   S9 should leave v1.
2. **Protocol boundary.** Mostly a projection. Leaks into the plugin: the
   post-annotation re-trim (M3), defaults that need the catalog (M10), the
   summary's "must not call it a completion" rule (a semantic rule in the
   plugin). Leaks out: nothing, which is right. Two-stage validation is coherent
   only if the plugin validates in code (M10).
3. **Registry model.** Missing: window kind per metric (C2), sample emitters
   (C5), derived metrics and ratios with numerator/denominator records, fan-out
   beyond PR→tickets (C1), per-tenant basis and time zone (m1), bot exclusion
   (m8), annotations as a filter, `n` per aggregate (m2), metric versioning
   beyond a hand-written date string (M8f), pending fields (M5).
4. **Title augmentation.** Rules are safe for numbers and filters (the server
   never sees a title) but not for *which rows* are visible (M3). The re-trim
   can drop the row the user asked for (`point`, one-row answers) unless titles
   are length-capped. Multi-key maps are large and unnecessary in v1. Collisions
   are handled. Staleness and tenant scope are weaker than §8.7 implies (M4).
5. **Wire protocol.** Two concurrent cold requests build the bundle twice; a
   reload mid-query can cache an old result under a new stamp; a 3650-day series
   cannot be answered within 4 KB; no origin check, no concurrency cap, no
   timing field (M8, M11).
6. **Model ergonomics.** A model would get wrong on first attempt: shape choice
   (`distribution` vs `aggregate`), `review_wait` vs `cycle`, the fan-out
   retry, `at` for "now", `owner` as a field, sprint/annotation ids (M9).
7. **Feasibility.** Confirmed: interval counts, episode count and timing, the
   S5 fields in some form, S8 booleans computable, rounds–cycle pair exists.
   Not supported: "the interval row that contains `at`" (95 gaps), "agreement
   is structural" (C5), index ≤ 4 KB, and the S1/S6 examples' numbers (they are
   cycle time: live `flow?days=28` gives 6.18 / 20.84, n = 77). Latency is
   plausible for interval metrics only; story-segment metrics were not measured.
8. **Missing entirely.** Origin/auth on the POST, rate limit, query log and
   timing, pagination statement (forbidden, with the workaround), result-cache
   bounds, schema evolution and deprecation, multi-tenant bundle behaviour,
   export, property tests (fan-out sums, `n` = sample count, quantile
   monotonicity, title stripping leaves other bytes equal), and the rule for
   digest-versus-query disagreement (the digests do not go through the registry).
9. **Simplification test.** See below.
10. **Consistency.** Contradictions: C1, C3, M2 (`too_many_groups`), M6
    (`window`), M10 (closed schema). Misleading examples: §7.2 and §7.7 (cycle
    numbers under `review_wait`), §7.4 (one point shown for a 90-day window, no
    `points_total`). Undefined: window anchor, measure filters,
    `left`/`right`, `title_source` placement, when `gaps` is filled.

## Simplification test

Two shapes and a `describe` with two sections deliver most of the value:

- **`aggregate`**: `metrics`, `group_by` (with `fanout`), `filters`, `window`
  **or** `at`, optional `bucket` (that is the series), optional
  `compare: {mode}`. `distribution` is this shape with quantile aggregates.
- **`rows`**: `entity`, `fields`, `where`, `window` or `at` (that is the point
  shape for holders; `at` on `aggregate` covers WIP per person).

Cut from v1: `split` fan-out, `share`/`ratio`, all of S9, annotation compare,
multi-key title maps, the index/dimensions/shapes sections. Keep: the registry
as a plain table (metric → sample emitter, window kind, cohorts, dims, aggs),
the bounded `valid` lists, both `n`s on a delta, and titles as single-key,
length-capped fields. That removes four of the five criticals by deletion
rather than by design.

## Must-fix before implementation

1. Add `fanout` to `group_by[]`; restrict `explode`; drop `split`; declare
   sprint and epic multi-valued (C1).
2. Add `window_kind` and a clipping rule per metric; state the snapshot anchor;
   fix compare straddling (C2).
3. One cohort table; derive the P1 enum from it; remove the contradictory 400
   and the S6 "cohort" row (C3).
4. `at` defaults to the snapshot; define the in-gap answer (C4).
5. Rescope phase 0 to 8–10 metrics with sample emitters and equality tests;
   delete "agreement is structural" (C5).
6. Per-block truncation fields, series point cap, `limit` ≤ 25 (M2).
7. Correct the §7.2/§7.7 examples and add the `gaps` rule for pending fields
   (C3 evidence, M5).

## Not verified / assumptions

- Offline loads used no calendar, so recomputed hours are wall-clock and were
  compared only by `n`; the live digest was used for business-hour figures.
- The court-only build was 0.99 s offline; the design's 1.57 s (with calendar and
  slots) was not reproduced.
- No latency measured for story-segment, yield or sprint metrics; the 2 s
  budget is untested for them.
- Concurrency and reload behaviour are read from `server/app.py`, not exercised
  (no load was put on the live service).
- DuckDB was opened read-only in a second process while the server ran; no
  error was raised, but this is not a statement about ingest-time behaviour.
- Titles were assessed from `titles.js`/`tools.js` and the QA reports; no file
  was supplied in this review.
- Exact per-metric flattening count is an estimate from the 27 top-level blocks
  and their field counts, not a count of a registry that does not exist yet.
