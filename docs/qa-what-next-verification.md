# Verification — what_next v0.49.1

Subject: live `http://127.0.0.1:8766` (v0.49.1, default tenant `demo-tlla`,
snapshot `2026-11-22T05:00:44Z`, 333 h old), checked through
`tools.megaspeed.what_next`, the plugin's `whatNextTool` with a counting stub and
a temp titles CSV, `GET /api/digest/what-next`, and the query enrichments.
Read-only; the only repo write is this file. Keys are scrubbed to `DEMO-…` /
`DEMO/widget`.

## Verdict

**Ship with caveats.** The blocker is fixed: blockers 1/3/10 each return **all
8 active people** (LaNo and MaRa present), every `next` intact, **3,890 / 4,661 /
5,176 B** under the 8 KB cap; `include_idle:true` lists all 72 idle people.
M2–M7 are fixed live. **M1 is partly fixed**: `foo`/`blocker` are rejected with
`invalid_document`/path and zero requests, but the real loader still **coerces
`blockers:"3"` to 3** and the tool returns 200 (the plugin's own validator
rejects it only when called directly). **M8 is partly fixed**: the live b10
returns disjoint PRs and 5 kinds / 6 instances, but the repo's active fixture
gives 4 kinds / 5 instances with `#104` both a `no_reviewer` instance and
`oldest_open`; `covered` records only the best instance of duplicate/blocked/
no_reviewer. No new blocker; the two partials are the only remaining majors.

Fixed/partly/not: **7 fixed, 2 partly, 0 not fixed** (B1, M2–M7 fixed; M1, M8
partly).

## B1/M1–M8

| finding | status | live evidence |
|---|---|---|
| **B1** lost active people | **fixed** | blockers 1/3/10 → 1/3/5 returned, `people` **8 / 8 / 8** (`FuSu, JaKu, MaPa, MiMe, MaPo, YeAk, LaNo, MaRa`), every `next` present (LaNo `resolve_stale #11030`, MaRa `merge #11091`); bytes **3,890/4,661/5,176**; `include_idle:true` at 3 → 72 idle names, 5,176 B, no active trimmed |
| **M1** unknown/string arguments | **partly** | `what_next({foo:1})` and `{blocker:5}` → `invalid_document, path "foo"/"blocker"`, 0 stub calls; **`{blockers:"3"}` → 200** at the real tool (loader coerces the declared integer); the plugin's `validateWhatNextArgs` rejects the string with 0 calls when invoked directly |
| **M2** query offset | **fixed** | `rows ticket offset:2` → `offset:2, next_offset:5`, rows `DEMO-1233…`; `point wip offset:2` → `offset:2, next:5`, total 6; aggregate/series/compare → `invalid_document, path:"offset"` |
| **M3** include_idle | **fixed** | `{blockers:3, include_idle:true}` lists 72 idle names (`AlAl…WoTo`), 5,176 B; the idle list is real, not a caveat |
| **M4** duplicate actions | **fixed** | duplicate `DEMO-58511`: `people ["FuSu","MaRa"]` (the authors), `waiting` JaKu/MiMe with "hold until the duplicate is resolved", `actions` "decide the canonical PR" for both authors; score 110 = 100 + 5·2 waiting |
| **M5** stale per-person ticket | **fixed** | MaPo/YeAk `next #11096` → `tickets:["DEMO-9714"], ticket_state:"done"`, why "the ticket is Done"; LaNo `#11030` → `DEMO-57507, done` |
| **M6** ticket flags | **fixed** | `DEMO-57507`: `merged_open:true, done_with_open_pr:true`; `DEMO-9714`: `merged_open:false, done_with_open_pr:true`; `where done_with_open_pr:true` returns both, `where merged_open:true` only `DEMO-57507` (page hygiene 1) |
| **M7** ownerless kinds | **fixed** | `no_reviewer #11088` → `people ["FuSu"]`, action "assign a reviewer"; `oldest_open #11093` → `people ["MaPa"]`, action "push or close"; MaPa's alternate is `assign_reviewer #11093` |
| **M8** one diagnosis / totals | **partly** | live b10: PR sets disjoint, `blocker_total 5`, `blocker_instances_total 6` (second stale `#11030` covered); the repo `active` fixture: kinds 4 / instances 5, `#104` is both a `no_reviewer` candidate and `oldest_open`; the `stacked` fixture: 2 kinds / 3 instances with a second duplicate ticket's PRs returned as stacked |

Scores unchanged in order: duplicate 110, stale 105, blocked 100.86, no reviewer
61.13, oldest 50.05; the duplicate base is now 5 × **waiting** reviewers (2),
not the author-inclusive pending. Warm 219–375 ms, server 4,570 B at blockers 3;
5 parallel ~1.37 s, all 200, no 429; three calls byte-identical.

## New issues

- **No new blocker.**
- **Remaining major (M1)** — a string `blockers` is still accepted at the real
  tool surface (200). The loader-open/validator-closed pattern fixes *unknown*
  keys but not *type coercion* of a declared integer; declare `blockers` as
  `integer|string` in the loader schema so the string reaches the validator.
- **Remaining major (M8)** — `_blockers` updates `covered` with only the best
  `duplicate_ticket` / `blocked_review` / `no_reviewer` item, so a lower-scored
  instance can still be returned by `oldest_open` (and is counted in
  `blocker_instances_total`). The repo's `active` fixture reproduces it with
  `#104`; the live 8-PR snapshot has one candidate per kind and is disjoint.
  Update `covered` with **all** items of a kind, or count distinct PRs.

## Remaining minors

- **days wording** — the property description still says "the historical age
  frame"; the ranks are snapshot-only and the tool description says "sets the
  stated window". The label itself is correct (1/28/3650 days).
- **limits.offset** — `describe.index.limits.offset` is still `0`, the pager
  default shown beside the maxima; the query tool now has the real `offset`
  field (M2 fixed).
- **per-person `wip`** — still a distinct-PR count (FuSu 4), not the page's mean
  concurrent WIP (0.48); the field has no note.
- **unique titles fixed** — with 7 file rows the blockers=10 brief reports
  `attached 6, omitted 0, rows 7`; long titles 7,885 B, no blocker dropped. No
  remaining title issue.
- The `blocker_instances_total` semantics (M8) and the string `blockers` (M1)
  are the two partials above, not extra minors.

Not tested: cold start (both tenants warm; STATE reports 2.7 s), a no-Jira/empty
store, more than 8 active people, a real operator title file, 429 (the digest
route has no semaphore), browser rendering.
