# QA — query layer v0.47.0

Subject: live `http://127.0.0.1:8766`, app `v0.47.0`, default tenant `demo-tlla`,
snapshot `2026-11-22T05:00:44Z` (13 days old). Keys are scrubbed to `DEMO-…`, the
repo to `DEMO/widget`, the tenant to `demo-tlla`; `<person>` is a store pseudonym.

## Verdict

**Fix first.** The registry, closed wire document, byte budget, titles layer and
S9 arithmetic are strong, and four of the ten scripted questions pass outright
(three more are usable with caveats). But
two metrics answer with a **page-wrong default population** (`cycle` includes
declined PRs; `first_review` excludes open PRs whose first review is complete),
the `holder` point at "now" returns **every PR ever, all stale**, the `epic` row
entity returns **169 rows for 71 epics**, and the mechanical summary **misstates
units and populations**. Those are wrong numbers/sentences, not caveats.

## Method

Read-only. Model-facing answers through the installed plugin
(`tools.megaspeed.describe/query`); wire/API through direct `fetch`/`curl`.
Titles tested by running the plugin's own `createProtocolTools` in a throwaway
Node process with a temp CSV in `/tmp/opencode` (no global config touched). The
analysis layer was loaded read-only in a second process to recompute the page
functions. No restart/stop, no store write, no push/tag; the only repo write is
this file. Calls: ~70 tool `query`/`describe`, ~30 raw HTTP probes, 4 Node runs,
2 direct recomputes; 10 corpus questions, 40 validation edges, 20 semantic
probes, 8 title probes, 5 budget/latency probes, 16 page agreements. Sizes are
the tool's `metadata.bytes` (wire + titles). Store: 2,574 PRs, 2,320 stories, 71
epic objects, 80 persons.

## Question verdicts

**1. One reviewer's wait and WIP at p50/p75/p85 — PASS (1,466 B).** `review_wait`
row `{"n":71,"p50":0.56,"p75":3.28,"p85":6.14}`, `wip` row
`{"n":29,"p50":0,"p75":2,"p85":2}`; both state `28 days`, `cohort completed`,
`overlapped/sampled`, `straddling_n:2`. The wait matches the page's review_n 286
pooled median 1.24. WIP says `page_equal:true` although gauge quantiles have no
page equivalent (M1).

**2. Median/p85 wait by repo, 28 d — PASS (1,209 B).** Row
`{"repo":"DEMO/widget","n":286,"p50":1.24,"p85":8}`; summary names the slice and
window. One repo, so complete but trivial; multi-repo untested.

**3. Weekly p85 wait, last 12 weeks — PASS (2,203 B, 13 points).** First/last
points carry `partial:true` (`n:6,p85:8`, `n:52,p85:7.36`); summary `13 of 13
points`. The 12-week ask returns 13 buckets (12 full + two partial edges); flags
are honest, the count is a wording trap (m3).

**4. Who holds a given PR now; WIP at a past instant — FAIL (holder), PASS (wip).**
`filters:{pr:{eq:"DEMO/widget#11030"}}` → `holders:[]`, `phase:"unobserved"`,
`stale_interval:false`; the page says `phase:"rebasing"`, `ball:"review"`,
`holder_label:"review queue"`. The unfiltered snapshot point returns
`rows_total:2574`, all 22 visible rows `stale_interval:true` (e.g. `gap_since`
in June): every closed PR is "held" (B3). The `wip` point at
`2026-11-10T00:00:00Z` is right: 7 people, top `FuSu wip 3`, `page_equal:false`
with the overlap caveat.

**5. PRs waiting > 40 h with owner and ticket — PARTIAL (1,004 B).** Only row
`{"pr":"DEMO/widget#11030","tickets":["DEMO-56715","DEMO-57507"],"state":"open",
"waiting_hours":40,"holders":[]}`; the page agrees there is one. "Owner" is
empty (the queue holds it) and `holder_label` was not requested; summary `pr for
open: waiting_hours 40.` uses the state as subject (B5). `pr` rows are the open
delivery queue only: `where state=merged` → 0 rows though 2,574 PRs exist (M4).

**6. Wait this sprint/window vs previous, both n's — PASS (2,409 B).** `previous`
→ left `n=176, p50 0.64, p85 5.05`, right `n=286, p50 1.24, p85 8`, delta
`+0.6/+2.95`, older side left, `page_equal:false` on `closed_in`. Explicit sprint
windows (144 vs 68) work. Discovery is weak: `describe.values sprint` shows the
**oldest 40 of 106** bands (2022-09 to 2024-05); the current sprint is invisible
(M7).

**7. Wait by epic (primary and explode), fan-out stated — PARTIAL (1,755/1,862 B).**
Primary `{"epic":"DEMO-52121","epic_state":"open","n":92,...}` plus a `null`
group `n=46`; explode `{"epic":"DEMO-52121","n":95,"count_distinct":95}`,
`n_basis:"joined_rows"`, `page_equal:false`. Fan-out is stated, but primary never
says it undercounts multi-ticket PRs, the `null` group is `epic_state:"missing"`
as if a key existed, and the summary says `review_wait for open: n=92` — `open`
is the state, not the epic (B5).

**8. Open stories with no PR by epic; epics with no target — PARTIAL.**
No-PR half: 25 epic groups, top `86`, includes the `null` group; `rows_total` is
groups, no total `n` (m5). No-target half is **wrong**: `rows entity epic` with
`has_target:false` → `rows_total:169` while `/api/epics` reports **71** (B4). The
gap (`not ingested yet`) and `pending:true` are present, but 169 is labelled as
the epic population.

**9. PR size vs first-review wait (corr+coverage), histogram, share over previous p85 — PARTIAL.**
Corr `{"n":263,"r":0.119,"slope_h_per_100_lines":0.09,"coverage":1}`; histogram
`n=286, eligible=286, coverage=1`, counts/edges sum to 286; share
`{"n":286,"p85":8,"over":74,"share":0.259}`, `reference_value 6.09,
reference_n 185`, `threshold_circular:false`. Arithmetic and the all-time
histogram (byte-equal to `/api/pr-size`: `1904,543,93,…`, max `20557`) pass.
Summaries are wrong (`r 0.119 h`, `coverage 1 h`, `over 74 h, share 0.259 h` —
B5); `size_wait` claims `page_equal:true` though the page only has size-vs-cycle
`r=0.322` (M13); all three parts cannot be one call: 3 blocks → `400 budget`
(M9).

**10. Time to merge, completed vs censored (cohort stated) — FAIL.** Completed
`{"n":84,"mean":11.27,"p50":6.34,"p85":21.59}` vs the page's `cycle_time
n=77, median 6.18, p85 20.84`; the 7 declined PRs are counted as "completed"
(`state:declined` → `{"n":7,"p50":16}`), while `/api/digest/flow` says "declined
PRs never enter the sample" (B1). Open `n=8, censored:true` is right and labelled
in the block, not the summary.

**Tally: 4 pass (1, 2, 3, 6), 3 partial (5, 7, 9), 3 fail (4, 8, 10).**

## Agreement sample

| # | query | page | result |
|---|---|---|---|
| 1 | review_wait 28 d n=286, p50 1.24 | `review_n 286`, median 1.24 | PASS |
| 2 | author_wait 28 d n=49, p50 0.07 | `author_n 49`, median 0.07 | PASS |
| 3 | cycle 28 d n=84, p50 6.34 | `cycle_time n=77`, median 6.18 | **FAIL** |
| 4 | first_review 28 d n=80, p50 0.96 | `time_to_first_review n=84`, 0.97 | **FAIL** |
| 5 | rounds corr 28 d r=0.533, n=77 | `rounds_cycle_correlation 0.533` | PASS |
| 6 | histogram all-time counts/edges | `/api/pr-size` lines counts/edges | PASS |
| 7 | story_count 28 d n=57 | insights `stories 57` | PASS |
| 8 | no-PR stories all-time n=1139 | hygiene `1139` | PASS |
| 9 | in_flight_age n=8 | aging `open 8` | PASS |
| 10 | wip mean `<person>` 28 d 0.86 | queues `mean_wip 0.86` | PASS |
| 11 | cycle open n=8 | `censored.open 8` | PASS |
| 12 | reference all n=6799 | all-time `review_n 6799` | PASS |
| 13 | merged_open n=2 | hygiene `merged but open 1` | **FAIL** |
| 14 | epic rows 169 | `/api/epics` 71 | **FAIL** |
| 15 | epic state=open rows 22 | digest epics `22 open` | PASS |
| 16 | pr rows 8 | delivery rows 8 | PASS |

Twelve numeric agreements pass; the four failures are the blockers/majors below.

## Findings

### Blocker

**B1 — `cycle` counts declined PRs as completed.** `{"shape":"aggregate",
"metrics":[{"name":"cycle","aggs":["count","mean","p50","p85"]}],"window":
{"days":28}}` → `n=84, mean 11.27, p50 6.34, p85 21.59`, `page_equal:true`;
expected the metric's own "created → merged" and `rules.cycle_time` → `n=77,
6.18, 20.84`. `emit_cycle` sets `cohort="completed"` for every `closed_ts`;
`state:declined` isolates 7, p50 16 h. Component:
`analysis/query_facts.py:416–423`. **Blocker.**

**B2 — `first_review` hides open PRs whose first review is complete.** Default
28 d → `n=80, p50 0.96`; page → `n=84, 0.97`. The wait ends at the first human
review, so an open PR with that review is a completed measurement (and the page
counts it). `emit_first_review` labels any PR without `closed_ts` `open`; the
default `completed` drops 4 samples and `cohort:open` returns 4, never 84.
Component: `analysis/query_facts.py:545–553`. **Blocker.**

**B3 — `point entity:holder` at the snapshot returns every closed PR as a stale
holder.** `{"shape":"point","entity":"holder","at":"snapshot","fields":["pr",
"holders","phase","stale_interval"]}` → `rows_total:2574`, all 22 visible rows
`stale_interval:true`, e.g. `{"pr":"DEMO/widget#10011","holders":["BeWo"],
"phase":"review","gap_since":"2026-06-26T07:18:41Z"}`. A merged PR is finished,
not a gap. Expected: in-flight PRs at `at` (8 open), stale preceding intervals
only for open PRs with a gap, and a state/closed field. Component:
`analysis/query_facts.py:1497–1514`, `server/query_layer.py:1646–1658`. **Blocker.**

**B4 — `rows entity:epic` is 169 rows, not the 71 epics.** `{"shape":"rows",
"entity":"epic","where":{"has_target":{"eq":false}},"fields":["epic","state",
"has_target","stories"]}` → `rows_total:169, pending:true`; rows include
`{"epic":"DEMO-25961","state":"missing","stories":240}` plus 98 more
`story.epic_key` values without an epic object. `/api/epics` and
`/api/digest/epics` say 71 (22 open / 40 done / 6 won't-do / 3 duplicate).
Component: `analysis/query_facts.py:_rows_epic` (union of objects and keys).
**Blocker.**

**B5 — the summary misstates units, populations and censoring.** Observed:
`count_distinct 95 h`, `r 0.119 h`, `coverage 1 h`, `over 74 h, share 0.259 h`,
`review_wait for open: n=92`, `story_count for missing: n=86`, `pr for open:
waiting_hours 40`, `throughput for pr: n=101, sum 101 items`. Numbers are in the
block; the sentences are wrong. Expected: per-aggregate units, the group key as
label, "top group", omission for grouped/censored/pending/suppressed.
Component: `deploy/opencode-plugin/lib/query.js:425–483`. **Blocker.**

### Major

**M1 — `page_equal:true` is overclaimed.** It is `not (clip or explode)`, so it
is true for an `open` censored cohort, WIP gauge quantiles ("no page equivalent"
in the registry), any filtered/grouped slice, `size_wait`, and a `cycle` block
that includes declined PRs. Only `_corr_block` conditions on filters.
Component: `server/query_layer.py:_base_block`.

**M2 — exact `count`/`last`/`count_distinct` rows are suppressed.**
`review_wait aggs:["count"] group_by person` at 3650 d → `rows_total:48,
rows_returned:25, suppressed_omitted:23`; 23 people vanish from an exact count.
A zero group is always suppressed, so "who did 0 reviews" cannot be listed.
`wip cohort:snapshot group_by person` returns 3 of 6 rows as `suppressed` with
`last` populated; the other 3 are omitted. `min_n:1` is an undiscoverable
workaround. Component: `server/query_layer.py:_aggregate`.

**M3 — filters/group_by/min_n on `rows`, and group_by on `point`, are silently
ignored.** `rows entity:pr filters:{"state":{"eq":"merged"}}` → 200 with the same
8 open rows as no filter; the matching `where` correctly returns 0. `group_by`/
`min_n` on rows and `group_by` on point are accepted and dropped. A filter that
is silently ignored is worse than a 400. Component:
`server/query_layer.py:_validate_rows_document` / `_validate_point_document`.

**M4 — `rows entity:pr` is the open delivery queue, not a PR table.** `where
state=merged` → `rows_total:0` though 101 PRs merged in 28 d. Rows come from
`delivery_list(..., snapshot-90d, snapshot)` (open PRs only), then filter on
`created`; a merged PR, or an open PR older than 90 d, is invisible while
`state`/`closed` fields imply otherwise. Component:
`analysis/query_facts.py:_rows_pr`.

**M5 — the holder point's phase disagrees with the page.** For
`DEMO/widget#11021` (open, 5 approvals, 0 pending) the point says
`phase:"unobserved"`; Delivery says `review` / `ball:"review"` /
`holder_label:"review queue"`. `#11030` says `unobserved`, the page says
`rebasing`. `_point_phase` maps only `ball == READY` to review, never the
`review` ball. Component: `analysis/query_facts.py:_point_phase`.

**M6 — `merged_open` is 2 vs the hygiene page's 1.** `story_count cohort:all
filter merged_open:true` → `n:2` (`DEMO-57507` and a story whose PR names it but
whose **canonical** ticket is another open story). `hygiene` uses `done_but_open`
+ `primary_ticket`. Component: `analysis/query_facts.py:_ensure_story_flags` vs
`analysis/tickets.py`.

**M7 — value lists truncate in the wrong direction.** `describe.values person`
returns 50 of 80 even though 80 ids fit (~1 KB); no page 2. `describe.values
sprint` returns 40 of 106 **oldest first** (2022-09 to 2024-05), so the current
sprint is absent; "this sprint vs last" cannot be discovered from `describe`.
Component: `analysis/query_facts.py:describe_values` (`values[:50]`, ascending).

**M8 — a `story_count` completed compare is refused as if a count were a
duration.** `story_count cohort:completed compare previous` → `400
immature_compare ... less than one p85 (1.0 h) before the snapshot`. The sample
value is 1.0 (a story), not an hour; maturity should apply only to durations.
`cohort:all` and `throughput` compare fine. Component:
`server/query_layer.py:_check_maturity`.

**M9 — the S9 question cannot be one query.** `[first_review corr, first_review
histogram, review_wait share_over]` + `reference` → `400 budget`; corr+histogram
(2,377 B) and corr+share (2,657 B) fit. The budget hint mentions groups/buckets,
not "fewer metrics". Component: `server/query_layer.py:trim_to_budget`.

**M10 — `gap:zero|drop` exists at the wire but not at the tool.** Raw POST: 15
points `p85:null`; `zero` → `p85:0`; `drop` → 11 points. Through the tool the
`gap` key is absent from the P1 schema, so the loader strips it and every series
is `null`; §5.7 says "gap policy per request". Component:
`deploy/opencode-plugin/lib/query.js:42–176`.

**M11 — removed/unknown top-level keys are stripped, not rejected, at the tool
surface.** `tools.megaspeed.query({... ,"row_limit":5})` returns a normal 200;
the same document at the wire is `400 unknown field(s): row_limit`. The plugin's
`validateDocument` does reject it, but the loader drops the key before
`execute`; the closed-document guarantee is dead at the only model surface.
Component: loader + `lib/query.js:343–357`.

**M12 — a timestamp `where` range silently returns zero rows.** `rows entity:pr
where:{created:{range:{gte:0}}}` → 200, `rows_total:0`; `created` is a timestamp
and `_row_matches` does `float(value)`, which fails for every row. A model asking
"created after X" gets an empty list with no error. Component:
`server/query_layer.py:_row_matches`.

**M13 — `size_wait` claims page equality it cannot have.** Block
`page_equal:true, coverage_reported:true`; the page's size correlation is size
vs **cycle** (`/api/pr-size` `lines 0.322, n=2393`), not size vs first review
(`r 0.119`). The block's own `page_equal_note` is absent. Component:
`server/query_layer.py:_corr_block`, registry `CORR_PAIRS`.

### Minor

- **m1** `order_by:["count"]` rejected; the column is `n`. Most common sort.
- **m2** Summary label picks the first digit-free string field, so grouped
  epic/PR/point answers lose their subject (part of B5).
- **m3** 84 days = 13 weekly points; "12 weeks" is not 12 points (partials flagged).
- **m4** A 59-day daily 2-agg series (60 points) is `budget`; practical ceiling
  ~30 points, not 60.
- **m5** Grouped `rows_total` = groups, not the sum of `n`; the 1,139 no-PR total
  needs a second query, and `rows_total:25` reads like 25 stories.
- **m6** `wip` gauge returns 29 samples for a 28-day window (inclusive buckets);
  page-equal, but `n` looks off by one.
- **m7** `story_count cohort:open` = 238 while `state:open` rows = 239; one
  reopened story (`state open`, `done_at` set) is labelled completed.
- **m8** The `null`/orphan epic group is `state:"missing"`; the 98 extra keys
  are not epics (B4).
- **m9** `primary` reports `multiplicity:"many"` but never says it undercounts
  multi-ticket PRs.
- **m10** `rounds` default `n=84` vs page `n=92` (open excluded; median still 1).
- **m11** The plugin has no configured tenant, so every answer carries
  `tenant_source:"default"` and "pass ?tenant=…", a remedy the tool cannot use.
- **m12** `point holder` has no `state`/`closed` field, so a stale row cannot be
  told from a live gap (label half of B3).

### Nit

- `"1 rows"` in a one-row point/rows summary.
- `describe.index` omits `holder`/`wip` from `entities` (only the point example).
- `epic` rows order `stories` descending; "top" is not chronological.

## Edge matrix

Validation (pass unless noted):

| probe | result |
|---|---|
| `distribution` shape | 400 at wire; tool loader rejects the enum (thrown) |
| `row_limit` | 400 at wire; **tool silently accepts** (M11) |
| unknown top-level key | 400 at wire; **tool strips** (M11) |
| unknown metric/agg/field | 400 with `code`/`path`/`valid` |
| unknown nested metric/group key | 400 `invalid_document` |
| filter unknown operator/measure dim | 400 `bad_filter` / `unknown_dimension` |
| `where` on aggregate | 400 |
| `filters`/`group_by`/`min_n` on rows | **200, silently ignored** (M3) |
| `group_by` on point | **200, silently ignored** (M3) |
| fanout single-valued / explode+sum | 400 `fanout_not_allowed` |
| series without bucket | 400 |
| compare without window / annotation+window | 400 |
| future `at` | 400 `point_after_snapshot` |
| `days` 0/3651, `limit` 0/26 | 400; 1/3650 and 1/25 → 200 |
| clip on non-overlapped / created | 400 |
| reference on series | 400 |
| story_count completed compare | **400 immature, p85 1.0 h** (M8) |
| `gap:zero|drop` | works at wire; **tool strips** (M10) |
| `v` 2 / `v` string | 400 `unknown_version` / `invalid_document` |
| bad Origin / foreign Host / wrong type | 403 / 403 / 400 |
| empty count cohort | `n:0, suppressed:true` (M2) |

Semantics:

| probe | result |
|---|---|
| open cohort → `censored:true` | PASS (`cycle open 8`, `review_wait open 8`) |
| window_kind selection | PASS (`closed_in` skips open) |
| `clip:true` vs false | PASS (4.50 vs 4.96, p50 1.23 vs 1.24, `page_equal:false`) |
| straddling disclosed | PASS (`straddling_n:9`) |
| epic primary/explode + count_distinct | PASS (95 vs 92, `joined_rows`) |
| pending has_target/has_links | PASS (`gaps`, `pending:true`) |
| min_n / exact count/last | **FAIL** (M2) |
| S9 pairs/exclusions/coverage | PASS (0.533/0.119; `excluded`; coverage 1) |
| reference populations/circularity | PASS (`all` 3.64/6799; `window` 18.5%) |
| `page_equal` | **FAIL** (M1, M13) |
| cycle / first_review cohorts | **FAIL** (B1, B2) |
| point holder at snapshot / phase | **FAIL** (B3, M5) |
| merged_open | **FAIL 2 vs 1** (M6) |
| story_count open vs state | **FAIL 238 vs 239** (m7) |

Titles (Node harness, temp CSV): tenant mismatch → warning + 0 attached; 120-char
cap → `title_truncated:true`, length 120; multi-key `tickets_titles` → 2 keys; 19
of 25 long-title rows with 7 titles attached, `titles_omitted:6`, rows not
dropped for titles; no file → `available:false, reason`; query still answers.
Wire: `catalog_version 2026-12-05.5`, `document_version 1`, `query_id` unique
per response (cache hit `server_ms` 13 vs 36), `bytes` recomputed, `X-Tenant`,
error bodies with `code`/`path`/`valid`; log line has shape/metrics/code/ms/
bytes/tenant and no filter values.

## Cost and latency

Warm: 28 d aggregate 13–34 ms; rows 90–110 ms; story_count 3650 d + epic 1,055
ms; all-time wip 1,410 ms (252k samples); three wip metrics at 3650 d → `503
deadline_exceeded` after 3.4 s (valid document, honest no-partial refusal). Ten
light parallel queries: 291 ms wall, all 200, serialized (no 429; `execute`
blocks the event loop); five all-time wip parallel: 7.0 s wall, each `server_ms`
1.4 s (the budget excludes queue time). Cold second tenant: 119 ms. Largest
answer 3,334 B (3 metrics × 2 dims, 13 rows); 25-row story 3,247 B; long-title
group 3,913 B; `describe.index` 3,960 B, `metric` 3,312 B, `dimensions` 3,882 B,
`shapes` 3,670 B. All under 4,096; the index has 136 B of headroom.

## Catalogue fit

One `describe.index` gives metric families, dims, window kinds, cohorts, limits,
versions, titles — enough for Q1–Q3, Q6, Q7, Q9, Q10 names. Not enough alone for
row/point field names (`owner` vs `holders`), person ids (50/80, no page 2),
current sprint ids (oldest 40/106), S9 pairs/bins and `share_over` (2nd call).
The two-call budget holds for the corpus, but the value truncation means "ask
about a specific person" and "this sprint vs last" can still fail.

Still digest/raw material: people debtors and mean WIP by person, sprint
at-risk/forecast, flow efficiency delta, hygiene's closed-without-merge
partition, verdict/constraint, narrative. Consistent with §12, but the layer is
not a replacement for the 13-tool catalogue.

## Not tested

- Server restart; cold main-store bundle (both tenants warm; second 119 ms).
- `429 busy` under a genuinely concurrent slow body (normal queries serialize).
- Annotation compare (store has none); catalog/definition bump; store-error paths.
- Multi-tenant LRU beyond 2; title maps >5 keys; a real operator title file.
- A multi-repo store; `basis:"wall"`; a genuine interval gap on the holder point.
- 10 heavy all-time queries (5 tested; the 15 s transport cap is the risk).

## Recommendation

Fix the five blockers, then the majors in one pass.

1. `cycle` completed = merged only (or a `closed` cohort for declined); re-run
   the equality test with a declined PR in the fixture. `first_review` completed
   = has a first review, regardless of closure; add an open reviewed PR.
2. `point holder` excludes PRs closed at/before `at`; stale only for an open PR
   with a gap; expose `state`/`closed` and `holder_label`.
3. `rows entity epic` = epic objects only; orphan `story.epic_key` values become
   a named unlinked count, not the epic population.
4. Summary: per-aggregate units, group-key label, "top group", omit for
   grouped/censored/pending/clipped/suppressed; never quote `n` as a value.
5. `page_equal` false for filtered/grouped/open/gauge/size_wait blocks; echo the
   default `required:true` filter.

Then: do not suppress exact counts (M2); reject ignored keys (M3); give `pr`
rows a real population or rename it (M4); map the review ball (M5); use the
canonical ticket for `merged_open` (M6); complete/recent `values` (M7); limit
`immature_compare` to durations (M8); allow the S9 three-part answer or say
"split it" (M9); add `gap` to the tool schema (M10); stop the loader stripping
unknown keys (M11); reject timestamp ranges (M12); fix the `size_wait` equality
claim (M13).

The registry/validation/wire work is worth keeping: the 40-probe matrix is clean
apart from the three ignored-key holes, the titles layer behaved exactly as
specified, the byte budget held, and the twelve passing agreements are
field-for-field. This is a strong layer with a bad default cohort, one broken
shape and a summary that is not yet trustworthy.
