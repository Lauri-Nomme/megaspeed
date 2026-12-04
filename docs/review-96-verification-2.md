# Verification 2 — prd/96 revision 3

Status: **no blocker; the four minors and seven nits are closed in revision 4; delta confirmation pending.**

Verified `prd/96-flexible-query-layer.md` at `589ef16` against the two majors,
eleven smaller issues and ten nits in `docs/review-96-verification.md`, then
spot-checked the 30 original findings for regressions. Statuses come from the
body, not from §18. Read-only checks: all 11 complete `json` blocks parse (one
further block is an explicit excerpt); all 12 `§` cross-references resolve to an
existing section; the analysis layer was loaded from the live store path (never
printed) to test the illustrative `n`. Keys are `DEMO-…`.

## Verdict

**Verified — implementation-ready.** N1 and N2 are resolved in the body: a WIP
quantile is now a legal query (`gauge_day` cohort, `sampled` window kind), and
"open stories with no PR by epic" is answered by a counting metric instead of a
flow metric. Of the eleven smaller issues, ten are fixed and one (N9) is partly
fixed: the `immature_compare` guard exists, but the design gives no way to
choose the `closed_in` window kind it tells the caller to use. That residual
and four other small items are minors; none blocks implementation. No original
finding regressed.

## N1–N11

| finding | status | evidence |
|---|---|---|
| N1 gauge metrics had no cohort | fixed | `gauge_day` and `snapshot` cohorts (§5.4 l.213–214); `wip` record declares both, default `gauge_day`, `aggs` including `last` (§5.2 l.160–168); `last` added to §5.6; `window_kind: sampled` and cohort stated as orthogonal (l.216–217) |
| N2 v1 could not count stories | fixed | `story_count` in the v1 table: `sample: story`, `window_kind: created`, cohorts `all, completed, open`, equality source `jira.cohort` (§5.1 l.127); the S8 example uses it with `cohort: open` and `has_pr: false` (§7.8 l.564–567); corpus S8 reworded (l.840) |
| N3 `opened`/`merged` duplicated window kinds | fixed | vocabulary is `all, completed, open, gauge_day, snapshot` (§5.4); `cohort_mismatch` absent from §9.4; §5.4 and §11.3 say a cohort difference needs two queries |
| N4 titles could displace rows | fixed | titles omitted from the largest rows first for every block; tail rows only when the server payload alone is over budget (§8.3 l.629–632) |
| N5 pending flag static and duplicated | fixed | "`field_pending` lives on dimensions, not on metrics" with per-store detection (§5.2 l.170–171, §5.5 l.232–233) |
| N6 multiplicity; inverted code name | fixed | `multiplicity: {pr: many, story: one}` (§5.3 l.180–182, l.192–198); `fanout_not_allowed` in §5.6, §7.7 (including "for a metric where it is single-valued", l.555–557) and §9.4 |
| N7 `rows 50`; `busy`/`bad_origin` as 400; `v` vs `document_version` | fixed | `limit` 25 for groups and rows (§6.2 l.358, §9.7 l.738); `403 bad_origin`, `429 busy` (§9.4 l.705–706); `v` added to the request only (§9.2 l.669–670), response carries `document_version` (§9.3 l.683) |
| N8 `clip` not in the schema | fixed | `clip` is a query field, "overlapped metrics only; default from the metric" (§6.2 l.319); the open question is closed |
| N9 compare of `created` + `completed` is truncated | **partly** | `immature_compare` exists (§7.6 l.543–547, §9.4). But the caller cannot "use its `closed_in` window kind": the metric record has one `window_kind` (§5.2 l.144), the `cycle` row lists two (l.122), and the document has no field for it. See new issue B |
| N10 sprint values lacked bands | fixed | `sprint` returns each id with its start/end band; annotations return kind and window (§6.1 l.278–281) |
| N11 example `n` contradicted its cohort | fixed | `n: 241` (§7.2 l.454) is below the unfiltered 395 and the required 286. Measured: 28-day required episodes ≈ 289, of which ≈ 281 completed and 8 open, so a completed count of 241 for one repo is plausible |

**Totals: 10 fixed, 1 partly, 0 not fixed.**

Round-2 nits, all addressed: cross-references (12 of 12 resolve); "four
capabilities" named (l.75–76, l.275); S6 relabelled "same-cohort compare"
(l.68); `compare.window` closed (l.347–348); `cohort_mismatch` removed; bot
count removed (l.819); `straddling_n` marked overlapped-only (l.690);
annotation sides stated (l.547); series "returned whole or refused" with the
3,650-day case named (l.471–475, l.739–740); the 240-point ceiling is gone.

## Original findings (any regression?)

None. Checked where revision 3 touched them:

- **C1** — `explode` still legal only with `count_distinct`; `split` still
  absent; the block still reports the policy.
- **C2, C3** — four window kinds unchanged; `open` legal only when declared
  (§5.4 l.217–219); acceptance 5 now reads "compare uses one cohort".
- **C5** — still ten metrics (`queue_wait` deferred, `story_count` added).
- **M2, M3** — series is never trimmed; titles are omitted before any row.
- **M8, m4, m11** — 403/429 statuses; `v` in the request only.
- **M10** — every nested schema object is closed, including `compare.window`.
- Examples: §7.2 and §7.6 still label their numbers as review wait.

## New issues

No critical or major issues.

**Minor**

- **A — The §6.3 example breaks its own summary rule.** The summary quotes
  "n=63, p50 1.24 h, p75 6.54 h, p85 8.00 h" for one person (l.379), while the
  only block row is `{"repo": …, "n": 241}` with no quantile values and a
  different `n` (l.382–383). Round 3 inserted `n: 241` into a response whose
  summary was written for a per-person block. Make the row and summary agree.
- **B — Compare window kind is not selectable (N9 residual).** §7.6 refuses a
  `created` compare and says to "use its `closed_in` window kind", but no
  document field or record rule chooses it. Also, relative windows end at the
  snapshot (§11.2), so `previous` mode is refused for every `created` +
  `completed` metric without a `closed_in` kind (`first_review`, `rounds`,
  `segment_hours`). And the bias follows cohort `completed`, not window kind
  `created`: `review_wait` (`overlapped` + `completed`) is allowed with the
  same truncation. Decide: server selects `closed_in` for compare and says so,
  or add `window_kind` to `metrics[]`; state the refusal for metrics that have
  no `closed_in` kind; add a caveat for `overlapped` + `completed`.
- **C — `min_n` for gauges is unstated.** The `wip` record has no `min_n`
  (l.160–168). Under `snapshot` grouped by person, `n = 1`, so whether `last`
  and `count` are exempt from the floor decides if "current WIP" is ever
  non-null. §5.1 exempts only counts ("a count may have `min_n: 0`").
- **D — `left`/`right` orientation is inconsistent.** Annotation mode says
  "`left` is before and `right` is after" (l.547); the round-1 example had
  `left` as the current window and `right` as the previous one, and §7.6 does
  not define the sides for `previous`.

## Remaining blockers

None.

## Non-blocking nits

- `mean_wait` in the `wip` row (l.120) is not an aggregate name; the record's
  aggregate is `mean`.
- `cycle` compared on `closed_in` is a different population from the page's
  `created` cohort; label such compare blocks non-page-equal, as `clip: true`
  is.
- `story_count` with `cohort: open` is a current-state count gated by creation
  date. The 3,650-day window covers this store (first event ≈ 1,890 days before
  the snapshot), but the block should say "open stories created in the window".
- `field_pending: false` is still written as a static value in the `epic`
  record beside "the server also detects it per store" (l.189).
- §7.1 does not list `where` as forbidden for `compare`; §6.2 says it is rows
  only.
- §17's M3 row still reads "trim tail rows" before "omit titles"; §8.3 now says
  the opposite order. §17 is history, but it will be read as the rule.
- A series with `group_by` is whole-or-refused: 60 points × 25 groups cannot fit
  3,584 B, so in practice about five groups fit. Worth one sentence.

## Not verified

- No emitter exists yet; the equality sources `jira.cohort` and
  `jira.segment_hours` exist as functions, but no sample was compared.
- The completed/open split used for N11 (≈ 281 / 8) is my own re-derivation of
  the episode rule, not the design's emitter.
- Concurrency, cache, deadline and budget behaviour were read as text.
- Titles were assessed from the text; no file was supplied.
