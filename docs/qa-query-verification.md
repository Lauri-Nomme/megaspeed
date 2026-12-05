# Verification — query layer v0.47.1

Subject: live `http://127.0.0.1:8766` (v0.47.1, default tenant `demo-tlla`,
snapshot `2026-11-22T05:00:44Z`), checked through `tools.megaspeed.*`, direct
HTTP, the plugin's own `createProtocolTools` (temp titles CSV) and a read-only
second-process recompute. Read-only; the only repo write is this file.
Identifiers are scrubbed to `DEMO-…`, `DEMO/widget`, `demo-tlla`.

## Verdict

**Ship with caveats.** All **5 blockers** and **12 of 13 majors** are fixed
live and reproduce the page's numbers. **M11 is partly fixed**: `row_limit` is
now rejected with a path, but the tool loader still strips *arbitrary* unknown
top-level keys before the plugin sees them, so a typo (`filterss`, `wheree`)
returns an unfiltered 200 while the same document is a 400 at the wire. That is
the one remaining major and the only caveat on the closed document. Two new
label/ergonomics minors were found; no new blocker, no wrong number in a
well-formed document, no regression in the ten corpus questions.

Counts: **17 fixed, 1 partly, 0 not fixed** (5/5 blockers, 12/13 majors).
New: **0 blocker, 1 major residual (M11), 3 minors**.

## Blocker/major resolution

| finding | status | live evidence |
|---|---|---|
| **B1** `cycle` declined as completed | **fixed** | 28 d `{"n":77,"p50":6.18,"p85":20.84}`, `page_equal:true` = `/api/insights`; `state:declined` → `n:0` |
| **B2** `first_review` hides reviewed-open PRs | **fixed** | 28 d `n:84, p50 0.96` = page `n:84`; `cohort:open` = 8 (no review yet), `censored:true` |
| **B3** holder point archaeological | **fixed** | snapshot: 8 rows, 0 stale, `S353`-era open PRs only; `#11021 phase "review"`, `#11030 "rebasing"`; past instant `#10771` at 2026-10-20 → 3 holders, `stale:false`; after close `#10002` at 2026-07-08+1 h → 0 rows; live gap `#10397` at 2026-09-20 → `stale:true`, `gap_since 2026-09-18T10:31:28Z` |
| **B4** epic rows 169 | **fixed** | `rows_total:71` (also 71 with `has_target:false`), no orphan keys; `gaps` + `pending:true`; matches `/api/epics` 71 |
| **B5** summary units/labels | **fixed** | `count_distinct 95 items`; `r=0.119, … coverage 1.00`; `74 of 286 over 6.09 h (p85)`; `pr rows: 1 of 1`; `holder point: 8 of 8`; `for epic DEMO-52121`; censored/pending/suppressed/compare blocks omitted |
| **M1** `page_equal` overclaim | **fixed** | false for grouped, filtered, open, WIP quantiles, `size_wait`, clipped and compare blocks; true for the default review/cycle aggregate (residual below) |
| **M2** exact counts suppressed | **fixed** | `review_wait count group_by person` at 3650 d: 48 groups, 25 returned, `suppressed_omitted:0`; zero window `n:0` unsuppressed; WIP snapshot 6/6 rows with `last` |
| **M3** ignored rows/point keys | **fixed** | rows `filters state=merged` → 2393 = `where`; `group_by`/`min_n` rows and `group_by` point → 400 `invalid_document`; unknown row filter → 400 `unknown_field` |
| **M4** PR rows were the open queue | **fixed** | 2,574 rows all-time: 2,393 merged, 173 declined, 8 open; `waiting_hours:null` for merged; `state` filters applied |
| **M5** holder phase | **fixed** | `#11021` → `review` (page `review`); `#11030` → `rebasing` (page `rebasing`) |
| **M6** `merged_open` 2 vs 1 | **fixed** | query 1, story row 1, `/api/digest/hygiene` 1 |
| **M7** values truncation | **fixed** | person 80/80 (`has_more:false`); sprint 32/106, active `S353` first, `has_more:true` (offset gap in New issues) |
| **M8** count compare in hours | **fixed** | `story_count cohort:completed compare previous` → 200, left 29 / right 19, no `immature_compare` |
| **M9** three-stat budget | **fixed** | 3 statistics → 400 `budget` with "two S9 statistics fit … send corr+histogram and share_over as two queries"; corr+hist 2,710 B, corr+share 2,990 B |
| **M10** `gap` unreachable | **fixed** | tool `gap:"drop"` → 11 points; `gap:"zero"` → empty buckets `p85:0` |
| **M11** stripped removed/unknown keys | **partly** | `row_limit` → 400 `path:"row_limit"`; but `filterss`/`wheree` → 200 with 2,574 unfiltered rows (wire 400) — see residual |
| **M12** timestamp range | **fixed** | numeric bound → 400 `bad_filter` ("ISO-8601 strings"); ISO range → 72 rows |
| **M13** `size_wait` page equality | **fixed** | `page_equal:false` + "the page's own size correlation is size vs cycle" note |

Post-fix corpus: Q1 1,626 B (wait 71/0.56/3.28/6.14; WIP 29), Q2 286/1.24/8,
Q3 13 weekly points with partial edges, Q5 1 row, Q6 176 vs 286, Q7 9 epic
groups, Q8 25 groups, Q9 corr 263/0.119, Q10 open 8 censored. All under 4 KB.

## New issues

**Major — M11 residual: arbitrary unknown top-level keys are still stripped.**
`tools.megaspeed.query({shape:"rows", entity:"pr", fields:["pr","state"],
filterss:{state:{eq:"merged"}}})` returns 200 with `rows_total:2574` (all rows);
the same with `wheree` also 2,574. The raw wire returns 400 `unknown field(s)`.
The v0.47.1 fix declares only `row_limit`, so the plugin's `validateDocument`
still cannot see any other unknown key; a misspelled filter is a silent
unfiltered answer. Component: tool loader + the `REMOVED_KEYS` mitigation in
`deploy/opencode-plugin/lib/query.js`. Fix by declaring common aliases or
rejecting unlisted keys in the loader.

**Minor — `describe.values` offset is advertised but not reachable.**
`describe({what:"values",name:"sprint",offset:40})` returns `offset:0` (the
tool schema has no `offset`, so the loader strips it), while
`GET /api/query/catalog?section=values&name=sprint&offset=40` returns
`offset:40`, first `S318`. The first page is enough for "this sprint", but the
hint "page the rest with offset" cannot be followed through the tool.

**Minor — `page_equal` is still aggregate-blind.**
`review_wait aggs:["p85"]` (only) says `page_equal:true`; the page's
`reviewer_responsiveness` has n/median but no p85. Conversely `wip
aggs:["count","mean"]` says false although the mean is the page's `mean_wip`
(`PAGE_EQUAL_AGGS` allows only `mean`, so `count` disqualifies it). Population
labels are right; the flag is coarse.

**Minor — the active sprint's `end` is null in `values`.**
`describe.values sprint` first entry `S353` has `end:null` (the stored end is
null); the page's `/api/sprint/18568` has `band_end` = snapshot. A model must
use `as_of` as the end for a "this sprint" window.

**Nit — the P1 `filters` description is stale.** It says "Dimension filters
only (aggregate/series/point)", but rows now accept row-field `filters`
(`state`, `waiting_hours`, …), and the server applies them.

## Remaining minors/nits

Spot-checked, none blocking, none a regression: `order_by:["count"]` still 400
(the column is `n`); 84 days still 13 weekly points; a 59-day daily 2-agg
series is still `budget`; grouped `rows_total` is groups, not the sum of `n`;
`wip` returns 29 samples for 28 days; `story_count open` 238 vs `state:open`
239; `rounds` 84 vs page 92 (open excluded); `first_review` p50 0.96 vs page
median 0.97 (nearest-rank vs mean-of-middle, 0.01 h); `describe.index` 3,960 B
and `dimensions` 3,959 B of 4,096; `filters range` on a string dimension still
matches nothing; `in_flight_age` p50 2.82 uses `ceil(q·n)−1` while the aging
page uses `round(q·(n−1))`; `titles.rows` is the title-map size. The "1 rows"
nit is fixed (`pr rows: 1 of 1`); `describe.index.entities` still omits
`holder`/`wip`.

## Not tested

- Server restart and a cold main-store bundle (both tenants were warm).
- `429 busy` under a genuinely concurrent slow body (normal queries serialize).
- Annotation compare (store has none); a catalog/definition version bump.
- Multi-tenant LRU beyond 2; a multi-repo store; `basis:"wall"` (no calendar).
- A real operator title file (the titles run uses a synthetic CSV).
- 10 heavy all-time queries (5 tested; the 15 s transport cap is the risk).
- The live gap case was found and exercised (`#10397`); the test fixture also
  covers a gap while open.
