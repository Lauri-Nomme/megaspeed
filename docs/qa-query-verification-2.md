# Delta verification — query layer v0.47.2

Subject: live `http://127.0.0.1:8766` (v0.47.2, default tenant `demo-tlla`),
checked through `tools.megaspeed.*`, the plugin's `createProtocolTools` with a
counting stub, direct HTTP and a read-only recompute. Read-only; the only repo
write is this file. Keys are scrubbed to `DEMO-…` / `DEMO/widget`.

## Verdict

**Confirmed with nits.** M11 is fixed: misspelled top-level keys and nested
unknown keys now reach the closed validator, return `invalid_document` with a
path, and make **zero POSTs**; `row_limit` is still rejected. The required
`page_equal` cases, the `describe.values` offset, the active sprint band and the
`filters`/`where` descriptions all pass live. No blockers, no majors, no
behavioral regression in aggregate/series/rows/point/compare/S9, budgets,
validation or titles. One nit in the new page_equal map (`first_review p85` is
listed as a page aggregate although the page exposes p90 only) and the known
prior nit that `describe.index.entities` omits `holder`/`wip`.

## M11 and the minors

**M11 — fixed.** Real tool surface, v0.47.2: `filterss` and `wheree` →
`{ok:false, code:"invalid_document", path:"filterss"|"wheree"}` with the
"unknown keys are rejected, not ignored" hint; nested `filters.repo.neq` →
`path:"filters.repo.neq"`; `row_limit` → `path:"row_limit"` with the alias hint.
A stub `fetchImpl` with the plugin's tools counted **0 POSTs and 0 GETs** for
all four. Wire control: the same `filterss` body → `400 unknown field(s)`.
Before/after: v0.47.1 returned 200 with 2,574 rows; v0.47.2 rejects locally.
The loader schema is opened (`QUERY_SCHEMA.additionalProperties:true`, nested
`metrics.items`/`filters` open), while `validateDocument` still uses the closed
`querySchema`; `row_limit` remains declared only so the loader forwards it to
the validator. Confirmed.

**page_equal — required cases pass.** `review_wait p85` → `false` (note:
"p85 has no page equivalent: rules.reviewer_responsiveness renders count, p50,
p90 only"); `review_wait p50+p90` → `true`; `wip mean` → `true`; `wip count` →
`false` (note: queue_series renders mean only); `cycle p85` → `true` (the page
has `p85_hours`); mixed `review_wait count+p50+p85` → `false` and the note names
`p85`. The p90 review wait is the queues page's own column (`app/queues.js`).
One nit: `first_review p85` → `true`, but `/api/insights` `time_to_first_review`
and the `reviews` digest expose `n/median/p90` and no p85; the map comment
("renders n, median, p85, p90") overstates the page. This is a label nit, not a
wrong number; the p85 is a query-only quantile.

**describe.values — fixed.** First page: sprint total 106, offset 0,
`has_more:true`, `S353` first with `start 2026-11-13T01:00:00Z` and
`end 2026-11-22T05:00:44Z` (the page's snapshot band, not null). Second page
`offset:40` → `offset:40`, first `S318` (older), next 72; third `offset:80` →
`S278`, `has_more:false`. Person `offset:40` returns 40/80 with the right
`offset`; annotation `offset` is refused by the server ("values person/sprint"
only). The offset is in the P1 schema and the cache key.

**Nits.** `filters` description now says dimension filters and "not for entity
rows"; `where` says row fields and "use filters for dimensions" — fixed. The
prior `describe.index.entities` list still omits `holder`/`wip` (a known nit,
not claimed by v0.47.2).

## Regressions

**None found in the touched areas.** Spot checks: Q1 1,626 B with the same
71/0.56/3.28/6.14 and WIP 29; Q2 286/1.24/8; Q5 one row; Q7 nine epic groups
with the group-key summary; Q9 corr 263/0.119; Q10 cycle 77/6.18/20.84
`page_equal:true`; the 3-stat S9 document still gives the "two fit" hint; a
59-day daily series and a 3,650-day monthly series still 400 `budget`; gap
`drop` still works; 25-row story 3,170 B; titles still attach (cap, map,
`titles_omitted`, `title_truncated`). 71/71 plugin tests and the query pytest
files pass (4 live tests skipped).

The only label-level regression is the `first_review p85` map entry above; no
number, shape, validation or byte-budget change was observed.

## Remaining

- **Nit** — `first_review p85` page_equal true; the page/API exposes p90 (and
  no p85). Remove p85 from the `first_review` page set or document the
  client-side computation if one exists.
- **Nit** — `describe.index.entities` still omits `holder`/`wip` (known prior).
- No blocker, no major, no partly fixed item remains.
