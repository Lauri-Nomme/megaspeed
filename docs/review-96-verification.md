# Verification — prd/96 revision 2

Status: **addressed in prd/96 revision 3; second verification pending.**

Verified `prd/96-flexible-query-layer.md` at `930255f` against the 30 findings
in `docs/review-96.md`. Every status below comes from the body of the revised
design, not from its §17 table. Read-only checks: all 12 `json` blocks parsed;
two live reads (`/api/health`, digest figures already on record); the analysis
layer loaded from the live store path (never printed). Keys are `DEMO-…`.
All 11 complete `json` blocks in the design parse (one further block is an
explicit excerpt).

## Verdict

**Verified with remaining issues — not yet implementation-ready.** 29 of the 30
findings are fixed in the body and one is partly fixed (M3); none is unfixed.
The five criticals are genuinely resolved: fan-out is in the document and
`explode` is confined to `count_distinct`, windows carry a kind and a clipping
rule, cohorts have one vocabulary, the point shape defaults to the snapshot and
defines the in-gap answer, and the registry is now ten metrics with sample
emitters and equality tests. What blocks is new: the revision's cohort table has
no entry for gauge-day samples, so the WIP half of the question that motivates
the design (§1, S2) cannot be asked; and the v1 metric set cannot count
stories, while the S8 example answers a stock question with a flow metric.
Both are small, local fixes. Eleven smaller new issues and a handful of nits
follow.

## Resolution table

| finding | status | evidence |
|---|---|---|
| C1 fan-out not expressible; inflation; `split` | fixed | `group_by[].fanout` enum (§6.2 l.286); `explode` only with `count_distinct` (§5.3, §5.6, §7.7); `split` removed; epic and sprint declared multi-valued with counts. Residual: multiplicity is per sample kind (N6) |
| C2 one window, several populations, no anchor | fixed | `window_kind` with four kinds and a value rule each (§11.2); `clip` default false; `straddling_n` in the block (§7.2, §9.3); snapshot anchor (§9.5 step 2, §11.2); compare discloses straddlers on both sides (§7.6) |
| C3 cohort contradictions | fixed | one table (§5.4); `cohorts`/`censored_cohorts`/`default_cohort` (§5.2); `open` legal when declared, in §5.4, §7.10 and §11.3 alike; `cohort_not_allowed` code; schema cohort is a string validated by the server. Residual: no gauge cohort (N1) |
| C4 point fails "now" and in gaps | fixed | `at` defaults to `"snapshot"` (§7.1, §7.4); future instant is `point_after_snapshot`; a gap returns the preceding interval with `stale_interval`/`gap_since` |
| C5 "structural agreement", phase 0 | fixed | ten v1 metrics (§5.1); "every v1 metric gets a sample emitter plus an equality test" (§5); "structural" withdrawn in the body; index lists families (§6.1); phase 0 is 2 days |
| M1 filters mix namespaces | fixed | `filters` dimensions only, `where` rows only (§6.2, §7.5, §10); `where` forbidden on aggregate and series (§7.1) |
| M2 budget vs limits; series; per-block trim | fixed | `limit` ≤ 25; 60 points per series, 240 total, else `budget`; six per-block counters; envelope `truncated` is any-block (§6.5); `too_many_groups` removed from §9.4 |
| M3 title re-trim, long titles | **partly** | 120-character cap, 3,584 B wire + 512 B titles, `attached` after trim, titles omitted before numbers for `compare.delta`/`point` (§8.3). But for ordinary row blocks the stated remedy is still "drops tail rows" (l.584–586), so titles can still displace numeric rows (N4) |
| M4 title consistency, tenant, age | fixed | `issuetype` attaches; `title_source` on the row, counts at top level (§8.2); `file_age_h` named as the file's age; filename-tenant check (§8.4) |
| M5 pending facts assert negatives | fixed | `field_pending`; `gaps` plus `block.pending` (§5.2, §5.5, §7.8); acceptance 6. Residual: where pending-ness is decided (N5) |
| M6 annotation compare | fixed | `describe.what=annotations`; `window` forbidden in annotation mode (§7.1, §7.6); clipped at the snapshot; marked untestable |
| M7 S9 ambiguity | fixed | deferred to phase 4 with pinned pairs, `reference_value`/`reference_n` and both populations (§7.9); `share`/`ratio` dropped from v1 |
| M8 wire gaps | fixed | origin and loopback-Host check (§9.2); `tenant_source`; semaphore 2 with `busy`; deadline between stages; per-tenant LRU with single-flight build; cache key includes bundle identity and `catalog_version` (§9.6) |
| M9 model ergonomics | fixed | `describe` gains `entity`, `values`, `annotations`; index lists dimension names; `distribution` merged; one `limit`; `code`/`path` passed through (§6.4); "≤ 2 `describe` calls" |
| M10 closed schema, defaults | fixed | `filters`, `where`, `compare`, `reference`, `group_by` items and both `window` branches are closed; defaults applied by the server and echoed; plugin checks unknown keys in code (§10). Residual: `compare.window` (nit) |
| M11 observability | fixed | `server_ms`, `bytes`, `query_id`, one log line without filter values (§9.6) |
| m1 time and basis | fixed | actual `basis` in the block; wall when no calendar loaded (§5.7) |
| m2 `n` semantics | fixed | `n_basis` per metric (§5.2, §5.6) |
| m3 determinism | fixed | group key ascending as tie-break (§7.2, §11.5) |
| m4 error taxonomy | fixed | dedicated codes; `bad_filter` no longer used for cohorts (§9.4) |
| m5 WIP definition | fixed | interval overlap distinguished from `mean_wip` (§7.4) |
| m6 epic join | fixed | `to_objects` left join, `epic_state: "missing"` (§5.3) |
| m7 field names | fixed | `waiting_hours`; event `attributes` excluded (§7.5) |
| m8 bots and sentinel | fixed | `person` excludes bots; `person_kind` (§11.6) |
| m9 compare summary | fixed | omitted unless both `n`s appear (§6.3) |
| m10 privacy | fixed | identifier values acknowledged, free text excluded (§9.3) |
| m11 version bump | fixed | `document_version`; previous version accepted for one release (§9.1) |
| n1 window label | fixed | `"28 days"` (§6.3) |
| n2 `group_by` shape | fixed | request objects, response names (§9.3) |
| n3 rows example | fixed | labelled as the single unassigned 40 h wait (§7.5) |

**Totals: 29 fixed, 1 partly, 0 not fixed.**

Checked and found consistent: five shapes with S2 mapped to `aggregate` plus
quantile aggregates and S9 to a phase-4 capability (§3); `window` required for
compare except in annotation mode (§7.1 and §7.6 agree); `clip`/`straddling_n`
present in the block field list and the §7.2 example; 3,584 + 512 = 4,096;
all complete `json` blocks parse, including the schema block.

## New issues

**Major**

- **N1 — Gauge metrics have no cohort.** The §1 and S2 question asks for "WIP
  at the same quantiles" over a window. §5.4's vocabulary offers `snapshot`
  ("gauge value at the snapshot") for gauges — one value, so `n = 1`, below
  `min_n`, and every quantile is null. `gauge_day` appears as a `sample` kind
  (l.129) and as the `sampled` window kind (l.750) but not as a cohort, and the
  design does not say whether `cohort` may be empty for a metric. *Fix:* add
  `gauge_day` ("one sample per person per day in the window") or state that
  gauge metrics take no cohort.
- **N2 — v1 cannot count stories, and the S8 example changes the question.**
  The S8 example (§7.8) answers "stories with no PR by epic" with
  `metrics: [{"name": "throughput"}]`, a flow metric over stories completed in
  the window. That counts delivered stories without a PR, not stories without a
  PR (1,305 of 2,320 stories are done; 1,139 have no PR at all). None of the
  ten v1 metrics (§5.1) has a story as its counting unit, so "open stories by
  epic" also has no aggregate. *Fix:* add a `story_count` metric
  (`sample: story`, `window_kind: sampled`) or rewrite the example as a
  `rows` query and drop S8's "by epic" from the corpus.

**Minor**

- **N3** — Cohorts `opened` and `merged` (§5.4) repeat window kinds `created`
  and `closed_in` (§11.2). A metric declared `overlapped` with `cohort: merged`
  has no defined meaning. Keep cohorts to `completed`, `open` and the gauge
  entry; let `window_kind` carry arrival and completion.
- **N4** — Title remedy order (M3 residual). §8.3 drops tail rows for ordinary
  blocks but omits titles first only for `compare.delta` and `point`. Apply
  "omit titles from the largest rows first" to every block; tail rows should go
  only when the server payload alone is over budget.
- **N5** — Pending-ness is a fact about the store ("0 of 2,320"), but
  `field_pending` sits in the static metric record (l.142) and again on
  dimensions (§6.1). State that the server detects it per store and put the
  flag on the dimension only.
- **N6** — Multiplicity is per dimension **and** sample kind: `epic` is
  multi-valued for PR samples and single-valued for story samples
  (`story.epic_key`). So "a `fanout` on a single-valued dimension is
  `fanout_required`" (l.513) depends on the metric. The code name is also
  inverted: it is raised when a fan-out is disallowed, never when required.
- **N7** — Small wire inconsistencies: `rows 50` (§9.7) against `limit` max 25
  (§6.2); `busy` and `bad_origin` are listed under `400` (429 and 403 fit
  better, and the plugin treats 400 as the caller's mistake); the envelope
  carries both `v` and `document_version` with no stated difference.
- **N8** — `clip: true` is described as a labelled mode (l.748) but the schema
  has no `clip` field, so it exists only if a metric sets it. Say so, or close
  open question 2 by deferring it.
- **N9** — A compare of a `created` + `completed` metric on windows that touch
  the snapshot is right-truncated: slow items in the recent window have not
  completed yet, so the recent median is biased low. Add a caveat, or default
  compare to `closed_in` for completion metrics.
- **N10** — `describe values sprint` returns ids only; "WIP at the sprint
  midpoint" and "this sprint vs last" need the sprint's start and end. Return
  the band with each id.
- **N11** — The §7.2 example row shows `n: 395`, which is the unfiltered
  pooled episode count at 28 days (286 required + 109 unrequired). The block
  declares `cohort: completed` and the metric defaults to `required: true`, so
  its `n` must be lower. The figures are labelled illustrative, but this one
  contradicts the block it sits in.

## Remaining blockers

1. N1 — a cohort (or an explicit no-cohort rule) for gauge-day samples.
2. N2 — a story-counting metric, or an S8 example that does not substitute
   `throughput`.

## Non-blocking nits

- Stale cross-references after renumbering: titles are §8, not §9 (l.52); S9
  is §7.9, not §8.10 (l.74); emitter equality is acceptance 2, not §6.6 (l.81);
  clipping is §11.2, not §12.2 (l.132); pending facts are §5.5, not §12.4
  (l.148).
- "Five shapes and four capabilities" (§6.1) — §3 no longer enumerates four.
- §3 l.68 still labels S6 "compare / cohort"; §7.6 requires the same cohort.
- `compare.window` is a bare object (l.316); every other nested schema is closed.
- `cohort_mismatch` cannot fire: one `metrics` list serves both sides.
- "the 4 declared bots" (§11.6) is a store count in a design document.
- `straddling_n` has no stated value for `created`, `closed_in` and `sampled`.
- Annotation mode does not say which side is `left`.
- With 60 points per series, a 3,650-day series fails at every bucket (month
  gives about 121 points); the window maximum is unreachable for `series`.
- 240 total points is roughly 17 KB, far over the 3,584 B wire cap, so either
  the point cap or the byte cap binds; which one trims is unstated.

## Not verified

- Emitters: `review_wait`, `author_wait`, `cycle`, `first_review`, `rounds`
  and a WIP gauge (`queue_series`) have an obvious page function to equal;
  no function named for `queue_wait` or `in_flight_age` was found by name
  (`aging.in_flight` is the likely one), and `segment_hours` was not checked.
- No latency, concurrency, or cache behaviour was exercised; §9.6 is read as
  text. The single-flight, per-tenant bundle cache replaces the single-entry
  cache the pages share today; that change is implied, not called out.
- Annotation compare has no data on this store, as the design says.
- Titles were assessed from the text; no file was supplied.
