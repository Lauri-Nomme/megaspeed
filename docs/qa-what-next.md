# QA — what_next v0.49.0

Subject: live `http://127.0.0.1:8766` (v0.49.0, default tenant `demo-tlla`,
snapshot `2026-11-22T05:00:44Z`, 332 h old), checked through
`tools.megaspeed.what_next`, the plugin's `whatNextTool` with a temp titles CSV,
`GET /api/digest/what-next`, and the v0.48 query enrichments. Read-only; the only
repo write is this file. Keys are scrubbed to `DEMO-…` / `DEMO/widget`.

## Verdict

**Fix first.** The brief is deterministic, the fixed score reproduces the
documented ranking, and the blockers=1/3/10 contract is exact. But at the
**default `blockers=3` it returns 6 of 8 active people** (5 of 8 at 10), and the
two lost people have real actions (LaNo: resolve stale `DEMO/widget#11030`;
MaRa: merge approved `DEMO/widget#11091`). That is the one **blocker**. Eight
majors follow: the new tool silently drops unknown arguments, query `offset` is
unreachable, `include_idle` is ineffective at the default, the duplicate
blocker's actions go to reviewers rather than the deciding authors, the
per-person stale-Done action names the primary *open* ticket, a zero-current-
reviewer authored PR gets no assign action, the ticket entity's `merged_open`
contradicts its own state and the brief, and duplicate+stacked can double-count
one ticket's PRs.

## Brief verdicts

**Blockers 1 / 3 / 10 — exact count, but not the whole brief.** Live
`blockers_requested` 1/3/10, returned **1/3/5** (`blocker_total` 5), bytes
**3,727 / 3,693 / 3,838** (≤ 4,096), ranks 1…n, kinds `duplicate_ticket`,
`stale_done_pr`, `blocked_review`, `no_reviewer`, `oldest_open`. The blocker
list is correct; the per-person list shrinks as blockers grow: **8 / 6 / 5**
active people, with the caveat "people truncated to the top 6/5 of 8".

**Ranking — correct, traceable.** Rank 1 duplicate `DEMO-58511` with
`#11021/#11091` (`score 115 = 100 + 5·3`, `open_prs 2`, `approved_prs 2`,
`people 3`); rank 2 stale Done `DEMO-9714` / `#11096` (`105 = 90 + 0/8 + 5·3`,
`age_h 0`, `pending 3`); rank 3 blocked review `DEMO-59919` / `#11069`
(`100.86 = 80 + 10·2 + 20.75/24`); rank 4 no reviewer `#11088`
(`61.13 = 60 + 9.07/8`); rank 5 oldest uncovered `#11093`
(`50.05 = 50 + 1.21/24`). All `why` numbers exist on the item. The duplicate
`why` says "2 of them already have approvals" (the two PRs, not the three
people) — a wording nit.

**Per-person — fail at the default.** `blockers=1` lists all eight with the
right actions (FuSu review `#11091`, MaPa review `#11069`, MaPo/YeAk
check-with-author `#11096`, LaNo resolve `#11030`, MaRa merge `#11091`) and
alternates. `blockers=3` drops LaNo and MaRa; `blockers=10` drops three (LaNo,
MaRa and one more), and every `alternates` array is empty (trimmed) with a
caveat that names only people. `idle.count 72` / suggestion is correct;
`include_idle:true` at `blockers=1` lists 68/72, at `blockers=3` lists **none**.
The `gaps` include `assignee` ("not split from reporter yet") and no action
invents an owner; the `assign_reviewer`/no-reviewer cases have no person.

**Freshness — honest.** `as_of 2026-11-22T05:00:44Z`, `snapshot_age_h 332`,
`fresh:false`, caveat "store snapshot is 332 h old"; no "today" claim. The
`window` says 28 days; `days:3650` changes the label only (ranks are current).

**Titles — budget-safe.** With a temp `titles_csv`: short titles (7 rows,
`blockers=3`) → 4,045 B, `attached 4 / omitted 5`, 3 blockers and 6 people kept;
long titles → 3,933 B, `attached 1 / omitted 8`, 120-char cap on the one
attached, no blocker or number dropped. The top blocker keeps its
`tickets_titles` and `title_source`; `titles.rows 7`. The counts are per title
**placement**, not unique titles (short 4+5=9 > rows 7; long 1+8=9), so the
`omitted` number exceeds the file's unique rows.

## Findings

### Blocker

**B1 — the default brief loses active people.** `what_next({blockers:3})` returns
6 of 8 active people; `{blockers:10}` 5 of 8. LaNo (authored stale Done
`#11030` and `#11096`) and MaRa (authored approved `#11091`) are absent at 3,
though both have next actions at `blockers=1` (`resolve_stale #11030`,
`merge #11091`). The caveat discloses "top 6 of 8", but the task's
"every active person has a next action" fails; the same 4 KB trim empties every
`alternates` array and, when `include_idle` is asked, the idle list. Repro:
compare the `people` arrays at 1 vs 3 vs 10. Component:
`server/what_next.py:_fit` (people trim) and the blocker-action/`why` payload
size.

### Major

**M1 — the new tool silently strips unknown arguments.** `what_next({foo:1})`
returns 200 with `blockers_requested:3`; a typo (`blocker`, `include_idle`)
would silently use defaults. The `WHAT_NEXT_SCHEMA` is closed
(`additionalProperties:false`, and the unit asserts it), so the OpenCode loader
drops the key before `validateWhatNextArgs` can reject it — the exact M11 class
v0.47.2 fixed for `query`/`describe`. Component:
`deploy/opencode-plugin/lib/what_next.js:34–57`; test line 126 pins the bug.

**M2 — query `offset` is unreachable through the tool.** `rows entity:ticket`
with `offset:2` and `point entity:wip` with `offset:2` return
`invalid_document, path:"offset"` (the query schema has no `offset`); the same
POST at the wire returns `offset:2, next_offset:5`, 2,320 ticket rows / 6 WIP
rows. PRD §A4 and STATE v0.48 claim rows/point paging. Component:
`deploy/opencode-plugin/lib/query.js` `querySchema` (no `offset`) vs
`server/query_layer.py:TOP_LEVEL`.

**M3 — `include_idle:true` does nothing at the default.** `{blockers:3,
include_idle:true}` returns 3,693 B, the same 6 people and **no `idle.people`**,
with a caveat that says only "people truncated"; `{blockers:1,include_idle:true}`
returns 68 of the 72 idle people with a generic "alternates, idle details or
blocker actions trimmed" caveat. A caller asking for idle people at the default
cannot tell the list was trimmed or get it. Component:
`server/what_next.py:_fit` (`idle_people.pop()` first) and
`_truncation_caveat`.

**M4 — the duplicate blocker's actions target reviewers, not the deciders.**
The `duplicate_ticket` item lists `people:["FuSu","JaKu","MiMe"]` (the pending
reviewers on `#11091`) and gives each `"decide the canonical PR"`; the authors
are FuSu (`#11021`) and MaRa (`#11091`), and MaRa is not in the item. FuSu is
told to "decide" in the blocker and "review #11091" in `people.next`; JaKu/MiMe
cannot decide a PR they merely review. Component:
`server/what_next.py:_blockers` (duplicate people = pending) + `_actions`.

**M5 — the per-person stale-Done action names the wrong ticket.** MaPo and YeAk
`next` = `{pr:"DEMO/widget#11096", tickets:["DEMO-60130"], ticket_state:"open",
why:"the ticket is Done; check with the author…"}`; the Done ticket is
`DEMO-9714` (the blocker item lists it), while the primary ticket is open.
`_tickets_of` prefers the primary ticket; the Done secondary is hidden in the
person action. Component: `server/what_next.py:_tickets_of` / `_next_candidate`.

**M6 — `entity ticket` says `merged_open:false` for a Done ticket with an open PR.**
`rows entity:ticket` for `DEMO-9714` returns `state:"done", open_prs:1,
prs:["DEMO/widget#11096","DEMO/widget#2188"], merged_open:false`; the field note
says "the ticket is Done while a PR is still open", and the brief's
`stale_done_pr` uses exactly that fact. The page's canonical merged-but-open is
1 / `DEMO-57507` (`#11030`), while the brief's stale Done is the non-canonical
`DEMO-9714`; the page's Done PR `#11030` is only in LaNo's `next` at blockers=1
and lost at 3. Component: `analysis/query_facts.py:_rows_ticket` (canonical
`merged_open` flag) / `server/what_next.py:_pr_facts` (`done_keys` any).

**M7 — a zero-current-reviewer authored PR gets no assign action.** `#11093`
has `has_reviewer:false`, `reviewers_pending:0`, `reviewers_approved:0`, but
`reviewers_total:1`; MaPa's authored row shows `has_reviewer:false`, yet
`people.next` is only `#11069` and `alternates:[]`; the `no_reviewer` kind skips
it (`reviewers_total > 0`) and `oldest_open` returns it with `people:[],
actions:[]`. The rule uses a historical roster rather than the current pending
set. Component: `server/what_next.py:_person_actions` (assign condition) and
`_blockers` no_reviewer.

**M8 — duplicate and stacked double-count one ticket's PRs.** A ticket with
≥3 open PRs matches both `duplicate_ticket` and `stacked_ticket`; the unit
asserts `stacked.prs == duplicate.prs`, so `blockers=10` returns two items for
the same PR set (the live store has no 3-PR ticket; the fixture does). The task's
"two blockers covering the same PR should not double count" fails; `diagnosed`
excludes stale/blocked/no_reviewer but not stacked. Component:
`server/what_next.py:_blockers`.

### Minor / nit

- **m1** `what_next({blockers:"3"})` is coerced to 3 by the loader (200); the
  tool's own `validateWhatNextArgs` would reject it. `blockers:3.5` and
  `days:0` are loader-thrown. M11-adjacent, narrower.
- **m2** `days` only relabels the window; `days=1` and `3650` return identical
  ranks. The tool description says "historical age frame" but the frame is not
  used.
- **m3** `limits.offset:0` in `describe.index` is the pager default in a map of
  maxima; the query tool has no offset at all (M2).
- **m4** `titles.attached/omitted` count placements, not unique titles; with 7
  file rows the live short brief reports 4+5=9 and the long one 1+8=9, so
  `omitted` can exceed `titles.rows`.
- **m5** `no_reviewer` and `oldest_open` blockers carry `people:[],
  actions:[]`; the item says "assign a reviewer" only in the verb table, not in
  the payload, so the Slack post must choose an owner.
- **m6** `blocker_total` counts **kinds**, not instances: the page's second
  Done-ticket PR `#11030` is diagnosed but not a returned blocker, and the
  `blocker_total 5` does not say so.
- **m7** the per-person `wip` is a distinct-PR count (FuSu 4), not the page's
  mean concurrent WIP (FuSu 0.48); the label invites the metric reading.
- **m8** the duplicate `why` "2 of them already have approvals" uses "them" for
  PRs while the same sentence counts three people.

## Edge matrix

| probe | result |
|---|---|
| `blockers` 1 / 3 / 10 | 1 / 3 / 5 returned, `blocker_total 5`, exact min; PASS |
| `blockers` 0 / 11 / 3.5 | loader rejects (thrown); PASS |
| `blockers:"3"` | 200, coerced (m1) |
| `days` 0 / 3650 | 0 rejected; 3650 label only, ranks same (m2) |
| `include_idle` true at 1 / 3 | 68/72 listed / none listed (M3) |
| `include_idle:"true"` / unknown `foo` | coerced / **200, key stripped** (M1) |
| `GET` `blockers=0/11/abc`, `days=0`, `include_idle=maybe`, `foo=1` | 400 with `valid`; PASS |
| tenant unknown | 404 with the other tenant names; PASS |
| duplicate ticket with one PR | not a blocker (ticket `open_prs` filter 1); PASS |
| Done ticket + no reviewer | stale_done outranks no_reviewer; PASS |
| zero-reviewer young / old | `#11095` 0 h and `#11093` 1.21 h not `no_reviewer`; `#11088` 9.07 h is; PASS by rule |
| stacked 3+ / duplicate+stacked | same PRs, two items (M8, fixture only) |
| stale_done + blocked same PR | `diagnosed` excludes; PASS |
| oldest already covered | excluded; PASS |
| ties | score/age/key deterministic; PASS |
| per-person pending+author | FuSu next review + authored; PASS |
| self-review (author pending) | no live case; code excludes + caveat |
| person with only approved authored | MaRa merge at 1, lost at 3 (B1) |
| person with no debt | idle count 72; PASS |
| >25 people / idle list | 72 idle, b1 lists 68 with a caveat; M3 |
| PR/holder `ticket_states`, `primary_ticket_state`, `stale_reasons`, `has_reviewer`, counts | present and page-agreeing; PASS |
| ticket `open_prs`, `prs`, duplicate filter | DEMO-58511 `open_prs 2`; PASS |
| rows/point `offset` | server PASS, tool FAIL (M2) |
| story `segment`, `segment_label`, `waiting_hours`, `waiting_since`, `assignee` | present; `assignee:null` gap; PASS |

## Agreement

| brief fact | query / page | result |
|---|---|---|
| duplicate `DEMO-58511`, `#11021/#11091`, `open_prs 2`, `approved_prs 2` | ticket row `open_prs 2, prs 2`; PR rows approvals 5/1 | PASS |
| stale `DEMO-9714`, `#11096`, pending 3 | PR row `ticket_states {DEMO-9714:"done"}`, `stale_reasons`; ticket row `state done, open_prs 1` | PASS on the map; **`merged_open:false`** (M6) |
| blocked `DEMO-59919`, `#11069`, pending 2, approvals 0 | PR row; PASS |
| no reviewer `#11088`, 0 pending/approved/total, 9.07 h | PR row; PASS |
| oldest `#11093`, 1.21 h, uncovered | PR row; PASS |
| people FuSu wip 4, next `#11091`, authored `#11021/#11088` | open PR rows; PASS |
| MaPo/YeAk next `#11096`, tickets `DEMO-60130`, state open, why Done | PR row `tickets [DEMO-60130, DEMO-9714]`; the Done one is missing | **FAIL** (M5) |
| LaNo / MaRa actions | rows; PASS at blockers=1, **absent** at 3/10 (B1) |
| page `merged but open` 1 / `DEMO-57507` (`#11030`) | the brief's stale is `DEMO-9714`; `#11030` only in LaNo's b1 action | **PARTIAL** (M6) |
| brief `score`/`why` numbers | item fields (`open_prs`, `approved_prs`, `people`, `age_h`, `pending`) | PASS (duplicate pronoun m8) |
| title maps / `title_source` | temp CSV; PASS; counts per placement (m4) |

## Cost and automation fit

Warm server: **214–354 ms**, 3,602 B raw; the tool adds the titles block
(3,693 B at blockers=3). Five parallel calls: ~1.6 s wall, all 200, no 429 (the
digest route has no semaphore). Repeated calls are deterministic (same bytes,
age, ranks). The cold start is not exercised; STATE v0.49 reports 2.7 s on a
cold build. The `what_next` b1 + `include_idle` is 4,068 B and b1 + short titles
is 4,081 B; long titles omit, never a blocker.

The JSON is structured enough for a renderer: `fresh`/`snapshot_age_h`/
`caveats` are prominent, `blocker_total` gives the kind count, `window`/`as_of`
are explicit, and the `why`/`actions` are sentences. A Slack post still has to:
say "6 of 8 people" (B1), pick an owner for `no_reviewer`/`oldest` (m5), keep
the two `people` lists straight (M3), and not repeat the duplicate
"decide" action to reviewers (M4). `blocker_total` is **kinds**, not PRs; the
page's second Done PR `#11030` is not visible at the default (M6).

## Not tested

- Self-review (author pending) and stacked 3+ on the live store (neither
  exists); both are fixture-covered.
- Cold start (both tenants warm), an empty/no-Jira store, multi-repo.
- A real operator titles file (synthetic CSV), a file from another tenant.
- More than 8 active people (the >25 case is the 72 idle names only).
- Browser page rendering of the brief (API/tool only).

## Recommendation

1. **B1**: make the default brief fit all active people. The blocker `actions`
   (8 entries, redundant with `people.next`) and the long `why` strings are the
   cheapest bytes; either drop the per-blocker action list or compress it, and
   keep `people`/`alternates` complete at 3/10 (a `people_total`/`people_truncated`
   pair would at least be explicit). `include_idle` must either list or say
   "idle list trimmed" (M3).
2. **M1**: open the what_next loader schema like `query`/`describe` and keep
   `validateWhatNextArgs` closed; add the `filterss` zero-POST test.
3. **M2**: add `offset` to the query tool schema for rows/point (and make
   `limits.offset` a max or document it).
4. **M4**: address the duplicate action to the deciding authors (FuSu/MaRa),
   not only the pending reviewers.
5. **M5/M6**: use the Done ticket in the per-person stale action ("a linked
   ticket is Done"), and align `entity ticket.merged_open` with the liveness
   note or the brief.
6. **M7**: use `has_reviewer`/pending + approvals for the assign action, not a
   historical `reviewers_total`.
7. **M8**: suppress `stacked_ticket` when the duplicate ticket covers the same
   PRs, or merge the two kinds.
