# QA — megaspeed tools, v0.42.0

Commit measured: `95e2432` (worktree `qa-tools`). Live server: `http://127.0.0.1:8766`,
v0.42.0, tenant `demo-tlla`, store snapshot `2026-11-22T05:00:44Z`.
Ticket/epic keys below are shown as `DEMO-…`; repo names as `DEMO/widget`.

## Verdict

**Fix first.** The namespace is well built — eleven tools, one envelope, 25/25 plugin
tests, every digest under the 4 KB budget — but three ordinary questions return a
wrong number or a wrong sentence, and `raw` lets a model read a different tenant
than the configured one. The wrong answers are not exotic edge cases: an open
ticket is described as having "taken N h from created to done"; 40 of 71 epics are
done yet `open epics` is 71; and a flow window with no current PRs still reports a
"Δ cycle median" computed against zero. Until those are fixed a lead cannot trust
a number from this tool set; after them it is a credible read-only layer.

## Method

- Read `prd/95-megaspeed-agent-tool.md`, `STATE.md` (v0.41.0/v0.42.0),
  `server/digest.py`, `deploy/opencode-plugin/{README.md,index.js,bench.mjs,lib/*.js}`.
- Ran `bench.mjs` from the main checkout (for `node_modules`) against the live
  server with a real epic key: `MEGASPEED_EPIC=DEMO-52121 node bench.mjs`.
- Used the session's real `tools.megaspeed.*` for edge cases, and direct
  `curl`/`fetch` plus Python JSON comparisons for agreement and payload inspection.
- Wrote four throwaway scripts under `/tmp/opencode/qa/`: a stub-`fetch` counter for
  `raw` refusals; a temporary `titles_csv` catalogue; a dead-port/30 ms-timeout/
  10-concurrent harness; and a second raw-path probe.
- Read-only: no service restart/stop, no store write, no global config edit, no
  worktree code change. Only `/tmp` and `docs/qa-tools.md`.
- Node 24.22.2. Plugin tests: **25/25 pass** with
  `node --test test/*.mjs`; the README's `node --test test` fails with
  `MODULE_NOT_FOUND` on this Node (nit).

## Bench

24 executed calls, all `ok: true`; no failures, none over budget. The runner's list
is **not** the PRD's 24 questions: it calls `ticket` zero times and omits PRD Q23
("Why is DEMO-347 late?"); its #23 is `hygiene`, #24 is `raw` (finding M16).
Answers are abbreviated; gaps are field names only.

| # | tool | ok | bytes | ms | answer (abridged) | gaps |
|---|---|---|---|---|---|---|
| 1 | overview | ✓ | 1574 | 2485 | The constraint is Approval gate with 13306.82 h removable … top lever sprint-on-time at 504082.9 h | target_end, links, assignee, titles |
| 2 | overview | ✓ | 1574 | 1038 | same as #1 | target_end, links, assignee, titles |
| 3 | flow | ✓ | 2273 | 664 | Cycle is 2.95 h median and 16 h p85 over 2393 merged PRs; 328 past p85 … | flow.delta, target_end, links, assignee, titles |
| 4 | flow | ✓ | 2273 | 611 | same as #3 | flow.delta, target_end, links, assignee, titles |
| 5 | flow | ✓ | 2273 | 749 | same as #3 | flow.delta, target_end, links, assignee, titles |
| 6 | flow | ✓ | 2273 | 609 | same as #3 | flow.delta, target_end, links, assignee, titles |
| 7 | epic | ✓ | 1837 | 64 | 16 of 31 stories and 34 of 61 points are done; 8 open stories past their median … | links, target_end, assignee, titles |
| 8 | epic | ✓ | 1837 | 17 | same as #7 | links, target_end, assignee, titles |
| 9 | epic | ✓ | 1837 | 17 | same as #7 | links, target_end, assignee, titles |
| 10 | epics | ✓ | 1863 | 21 | 71 epics, 71 with no target window; DEMO-52121 carries the most open points (27) … | target_end, links, assignee, titles |
| 11 | epics | ✓ | 1863 | 18 | same as #10 | target_end, links, assignee, titles |
| 12 | epic | ✓ | 1837 | 16 | same as #7 | links, target_end, assignee, titles |
| 13 | sprint | ✓ | 2008 | 979 | day 10 of 15: 2 of 33 committed stories are done and 39 are at risk (56 points) | assignee, forecast, target_end, links, titles |
| 14 | sprint | ✓ | 2008 | 16 | same as #13 | assignee, forecast, target_end, links, titles |
| 15 | sprint | ✓ | 2008 | 15 | same as #13 | assignee, forecast, target_end, links, titles |
| 16 | sprint | ✓ | 2008 | 15 | same as #13 | assignee, forecast, target_end, links, titles |
| 17 | people | ✓ | 1740 | 526 | 3 PRs owed across 8 review slots by 32 people; oldest wait 0 h; MaRa 0.75 WIP | target_end, links, assignee, titles |
| 18 | people | ✓ | 1740 | 537 | same as #17 | target_end, links, assignee, titles |
| 19 | reviews | ✓ | 1443 | 100 | First human review waits 0.15 h median over 2496 PRs; 748 over cap; +3.1 h/round | target_end, links, assignee, titles |
| 20 | reviews | ✓ | 1443 | 104 | same as #19 | target_end, links, assignee, titles |
| 21 | reviews | ✓ | 1443 | 244 | same as #19 | target_end, links, assignee, titles |
| 22 | worklog | ✓ | 1448 | 137 | 21299.58 h logged against 11406.44 h of visible PR work; 6.2% late | target_end, links, assignee, titles |
| 23 | hygiene | ✓ | 2421 | 213 | 1 Done ticket has an open PR, 12 Done with only unmerged PRs, 1139 no PR; 10977 boundaries | target_end, links, assignee, titles |
| 24 | raw | ✓ | 1113 | 41 | `/api/health` body | — |

**Totals:** answered 24/24 (24 calls; 23 PRD questions + raw), failed 0, over budget 0,
largest 2,421 B (`hygiene`), sum 44,137 B, sum 9,236 ms.
Cold vs warm: the first `overview` was 2,485 ms and the second 1,038 ms; `epic`
dropped 64 → 17 ms, `sprint` 979 → 15 ms. Warm single calls are 15–104 ms.
Five tools in one Code Mode execution (`overview+flow+epics+sprint+hygiene`):
**10,139 B, 2,159 ms** wall. Ten concurrent calls: 10/10 ok, 1,658–4,920 ms,
4,920 ms wall (the server serialises the shared analysis bundle).

## Question verdicts

Judged as a model consuming the JSON: can the question be answered from the payload,
and is the answer self-contained?

### Q1 — "How is the project doing — what's the constraint?" (`overview`)
Quote: *"The constraint is Approval gate with 13306.82 h removable across 1143
completed stories; the top lever is sprint-on-time at 504082.9 h."*
**Partly answerable.** The constraint, hours and population are in `kpis`; the
lever is in `rows` with `n: 15`. But the window is `{"days":null,"label":"all"}` —
a five-year total — while the description says "the one lever to pull this week";
the answer never says so. 504,082.9 h is 57.5 years and is the page's own
`sprint_delivery.late_hours`, not a weekly opportunity; the answer gives no
cohort or "what it does not fix". Missing: live/tail split in the sentence (kpis
have live 62.07 h, n=5), and a window word.

### Q3 — "What's our cycle time, and where's the tail?" (`flow`)
Quote: *"Cycle is 2.95 h median and 16 h p85 over 2393 merged PRs; 328 sit past p85
and their queue is mostly review (95.3% of their waiting); the largest story
segment is created → ready at 39% of measured story time."*
**Answerable.** Median, p85, tail count, tail share and the segment all appear in
`kpis`; the caveat says the cycle is merged-PR-only and open PRs are censored.
The tail itself is not listable (no tail rows), but the question asks "where",
and review is named. Good.

### Q7 — "How is that epic doing?" (`epic`)
Quote: *"16 of 31 stories and 34 of 61 points are done; 8 open stories are past
their segment median, the oldest 539.26 h in created_ready."*
**Partly answerable.** Stories/points match the page exactly. But the answer says
8 stories are stuck and only 6 rows come back; `rows_total` is 15 (all open
children), not 8. Two of the six rows (`DEMO-58743`, `DEMO-54291`, both
`merge_done`) are **not** stuck by the digest's own rule, and four actually
stuck children are omitted. A model asked "what's stuck, who owns it" gets the
wrong six. Missing: target (gap) and a truthful at-risk list.

### Q10 — "Which epic should I look at first?" (`epics`)
Quote: *"71 epics, 71 with no target window; DEMO-52121 carries the most open
points (27) with its oldest wait at 539.26 h."*
**Answerable for the top, wrong about "open".** `/api/epics` has 71 rows:
**40 done, 22 open, 6 won't-do, 3 duplicate**. The digest's `open epics` kpi is
71 because it treats every state except the non-existent `closed` as open. The
top row is a real open epic, but row 10 is a done epic (`DEMO-1010`, `0/1`,
`open_points: 0`); a model can be pointed at finished work. Missing: a correct
state breakdown and an open-only ranking.

### Q13 — "How is the sprint going — will it land?" (`sprint`)
Quote: *"This sprint is day 10 of 15: 2 of 33 committed stories are done and 39
are at risk (56 points)."*
**Partly answerable.** The clock, committed/done/at-risk numbers are all in
`kpis`. But "39 at risk" is out of 41 (33 committed + 8 adopted), so the sentence
reads as 39 of 33; adopted is only in `kpis`. The forecast refusal is in
`caveats`/`gaps` ("Throughput is erratic (CV 0.87)…"), not in the answer. The
payload never names the sprint id or number, so a model cannot confirm it is
`S353`. Missing: adopted in the sentence, refusal in the answer, sprint identity.

### Q17 — "Who owes reviews now, and how old are they?" (`people`)
Quote: *"3 PRs are owed across 8 review slots by 32 people; the oldest wait is 0 h,
and MaRa carries the most WIP (0.75 open PRs)."*
**Not answerable as written.** 32 is the count of people with any queue/WIP/story;
only **6** have `reviews > 0` (the 3 PRs / 8 slots). "0.75 open PRs" is
`queues.summary.mean_wip` — an average concurrency over the window, not a count;
MaRa has 485 items in the queue series. "Oldest wait 0 h" is true for the three
just-assigned reviews, while `/api/delivery` holds an open PR waiting **40 h**
with no pending reviewer (invisible here). Missing: the 6 actual debtors, current
open counts, and the unassigned wait.

### Q19 — "Is our review process healthy?" (`reviews`)
Quote: *"First human review waits 0.15 h median over 2496 PRs; 748 PRs are over
the size cap and an extra round costs about 3.1 h."*
**Partly answerable.** First-review median, oversize count and marginal cost are
present. The description promises a **rounds distribution**; the payload only
has `median rounds 0.0` (and `hours per round`). Insights has `p90_rounds 6`,
target 2, 682 over target — none in the digest. No pass/fail; a lead cannot say
whether the process is healthy, only two facts.

### Q20 — "How fast is the first human review, honestly?" (`reviews`)
Quote: same payload as Q19.
**Partly answerable, wrong quantile.** Q20 and the tool description ask for the
median/p85 by the prd/81 definition. The payload has `first review median 0.15 h`
and `first review p90 4.03 h`; `/api/insights` has no p85 field at all. A model
asked for p85 has to invent it or report p90 as if it were the asked-for number.

### Q23 — "Why is DEMO-347 late?" (`ticket`)
Measured story quote: *"The ticket took 488.45 h from created to done; most went
to ready → sprint (323.85 h, 66.3% of measured)."* — **answerable**; cycle and
segment match `/api/ticket`.
Open story quote (`DEMO-59919`): *"The ticket took 24 h from created to done…"*
while the same payload's caveat says *"Still open in Jira … (right-censored)."*
And `DEMO-56577`: *"took 432.04 h from created to done"* with caveat *"the story
is still open"*. **Not trustworthy for open tickets**: the template says "to
done" whenever `cycle_hours` is non-null, and for a censored story that number is
elapsed-so-far. For a ticket with no measurable segment (`DEMO-55844`) the answer
is honest ("cannot decompose"), with the missing boundary named in `gaps`; there
is no target, so "late" itself cannot be known.

### Q24 — "What's inconsistent in the data?" (`hygiene`)
Quote: *"1 Done ticket has an open PR, 12 are Done with only unmerged PRs and
1139 stories have no PR at all; 10977 boundaries are missing."*
**Partly answerable.** The four counts are in `kpis` and the boundary sum matches
`/api/insights` (`missing_boundaries` sums to 10977). But the window is ignored
for the three story counts (days=1 returns the same 1/12/1139), `label no-fit`
6199 is not a page label (it is `considered − classified`, and the label kinds
sum to 12938), and `rows_total` 1164 mixes 1 merged-open + 12 closed-unmerged +
1139 no-PR + 12 boundary kinds. Missing: a window that means what it says and
per-kind populations.

## Agreement sample

| metric | digest | page | result |
|---|---|---|---|
| overview cycle median | 2.95 h, n=2393 | `/api/insights` `cycle_time.median_hours` 2.95, n=2393 | agree |
| overview flow efficiency | 58.8 %, n=2354 | `0.5879 × 100` = 58.8 | agree |
| overview rolled yield | 31.4 %, n=2081 | `0.314 × 100` = 31.4 | agree |
| overview constraint removable/live | 13306.82 h / 62.07 h | `/api/verdict.constraint` 13306.82 / 62.07 | agree |
| epic stories/points | 16/31, 34/61 | `/api/epic` `stories_done` 16, `story_count` 31, `points_done` 34, `points` 61 | agree |
| epic stuck count | 8 | recomputed 8 from `censored` children × `segment_medians` | agree (but rows disagree, M3) |
| sprint committed/adopted/done/at risk/points | 33 / 8 / 2 / 39 / 56 | `/api/sprint/{id}` same | agree |
| sprint carry in/out | 18 / 39 | `/api/sprint` `carry_over` 18 / 39 | agree |
| ticket cycle / largest segment | 488.45 h / 323.85 h | `/api/ticket` `segments.cycle_hours` 488.45, `ready_sprint` 323.85 | agree |
| people PRs owed / slots | 3 / 8 | `/api/delivery` rows with `waiting_on`: 3 PRs, 2+3+3 = 8 slots | agree |
| reviews first median / large PRs / h per round | 0.15 h / 748 / 3.1 h | `/api/insights` 0.15, 748, 3.1 | agree |
| hygiene merged-open / missing boundaries | 1 / 10977 | `/api/delivery.done_open.count` 1; sum of `missing_boundaries` 10977 | agree |
| epics "open epics" | **71** | **22 open** (40 done, 6 won't-do, 3 duplicate) | **disagree — B3** |
| people "32 people" / "0.75 open PRs" | **32 / 0.75** | 6 people with `reviews > 0`; MaRa `mean_wip` 0.75 | **disagree — M5** |
| hygiene "label no-fit" | **6199** | `comment_tax.classified` 6739 of `threads` 12938; kinds sum 12938 | **disagree — M8** |
| flow days=2 Δ cycle median | **−3.83 h, n=5** | current `cycle_time` n=0, median null | **disagree — B1** |

## Findings

### BLOCKER — B1: `flow` invents a previous-window delta when the current window has no PRs
- **Repro**: `GET /api/digest/flow?days=2` (or `tools.megaspeed.flow({days:2})`).
- **Expected**: no delta, or a gap naming both populations, when either window is
  below `MIN_DELTA_N = 5` and the current median is null.
- **Actual**: `cycle median = null, n=0`, yet `Δ cycle median = -3.83 h, n=5` and
  `Δ cycle p85 = -13.47 h, n=5`; the answer says *"The window has no merged PR
  cycle to quote"*. The delta is `(null or 0) − previous.median`.
- **Evidence**:
  ```json
  {"label":"cycle median","value":null,"unit":"h","n":0}
  {"label":"Δ cycle median","value":-3.83,"unit":"h","n":5}
  {"label":"Δ cycle p85","value":-13.47,"unit":"h","n":5}
  ```
- **Component**: digest (`server/digest.py` `flow`, the `previous_cycle.n >= MIN_DELTA_N`
  guard does not check the current window or a null current median).

### BLOCKER — B2: `ticket` says an open ticket "took N h from created to done"
- **Repro**: `tools.megaspeed.ticket({key:"DEMO-59919"})` and `DEMO-56577`.
- **Expected**: "open for 24 h so far; cycle incomplete (right-censored)".
- **Actual**: *"The ticket took 24 h from created to done"* (DEMO-59919) and
  *"took 432.04 h from created to done"* (DEMO-56577), while each payload's own
  caveat says *"Still open in Jira … (right-censored)"* / *"the story is still
  open"*. `cycle` is elapsed-for-open, not a completed cycle.
- **Evidence**:
  ```
  answer: The ticket took 24 h from created to done; most went to created → ready (22.01 h, 91.7% of measured).
  caveat: Still open in Jira, with PR #… open too (right-censored). ...
  ```
- **Component**: digest (`ticket`, the `if biggest and cycle_hours is not None`
  branch does not check `story.censored`).

### BLOCKER — B3: `epics` reports 71 open epics when 40 are done
- **Repro**: `GET /api/digest/epics` vs `GET /api/epics`.
- **Expected**: 22 open (state vocabulary: open/done/wont_do/duplicate), or a
  state breakdown; only open epics ranked.
- **Actual**: `open epics: 71`, `epics: 71`; `/api/epics` has 40 done, 22 open,
  6 won't-do, 3 duplicate. The digest's filter is `state != "closed"`, and no row
  ever has `closed`. Row 10 of the portfolio is a done epic.
- **Evidence**:
  ```json
  digest kpis: [["epics",71],["open epics",71],["unplannable",71],["open points",87]]
  page states: {"done":40,"open":22,"wont_do":6,"duplicate":3}
  row 10: {"key":"DEMO-1010","state":"done","open_points":0,"done":"1/1"}
  ```
- **Component**: digest (`epics`, `open_epics = state != "closed"`).

### MAJOR — M1: `overview` names a constraint when the verdict says there is none
- **Repro**: `GET /api/digest/overview?days=2`; compare `/api/verdict?days=2`
  (`available: false`, note *"no verdict: the window has 2 completed stories
  (needs 20)"*).
- **Expected**: refuse/qualify the constraint at the statistical minimum.
- **Actual**: the answer is *"The constraint is Approval gate with 62.07 h
  removable across 2 completed stories"*, while its own caveat says *"no verdict:
  the window has 2 completed stories (needs 20)"*. At `days=1` the answer says
  "no ranked lever" but the kpis still show `constraint removable 62.07 h`.
- **Component**: digest (`overview` ignores `verdict.available`).

### MAJOR — M2: the default window is the whole store, but the tool says "this week"
- **Repro**: `overview()` vs `overview({days:28})`.
- **Expected**: the default should be the page's weekly/28-day window, or the
  answer should say "all time".
- **Actual**: default `window: {"days":null,"label":"all"}`; answer 13,306.82 h
  across 1,143 completed stories. At `days=28`: 450.45 h across 29 stories. The
  description says *"the one lever to pull this week"*. A model reading only the
  answer will present five years as this week.
- **Component**: docs (`overview` description) + digest (default `days=None`).

### MAJOR — M3: `epic`'s rows are not the at-risk population the answer counts
- **Repro**: `GET /api/digest/epic/DEMO-52121`; compare `/api/epic/DEMO-52121`.
- **Expected**: rows = the 8 stuck children (top N), `rows_total` = 8.
- **Actual**: answer says *"8 open stories are past their segment median"*; rows
  are the 6 open children with the largest current hours. Two rows
  (`DEMO-58743` 96.88 h, `DEMO-54291` 57.18 h, both `merge_done`) are **not**
  stuck; four actually stuck children (`DEMO-59724`, `DEMO-59766`, `DEMO-59996`,
  `DEMO-60050`) are absent. `rows_total` is 15 (all open), not 8.
- **Evidence**:
  ```json
  answer: "... 8 open stories are past their segment median ..."
  rows: DEMO-55844, DEMO-57732, DEMO-57953, DEMO-58743, DEMO-54291, DEMO-59665
  rows_total: 15
  ```
- **Component**: digest (`epic` builds `rows` from `open_children[:6]`, not `stuck`).

### MAJOR — M4: `people` conflates "people active" with "people who owe" and calls mean WIP a count
- **Repro**: `tools.megaspeed.people({})` vs `/api/delivery` and `/api/queues`.
- **Expected**: "3 PRs in 8 review slots, owed by 6 people; 32 people active;
  MaRa's mean concurrent WIP 0.75".
- **Actual**: *"3 PRs are owed across 8 review slots by 32 people … MaRa carries
  the most WIP (0.75 open PRs)"*. Only 6 rows have `reviews > 0`; 32 is
  `len(rows)` after the WIP/story union; 0.75 is `queues.summary.mean_wip`
  (MaRa has 485 items in the series).
- **Component**: digest (`people` answer grammar + `wip` field) and description
  ("open PRs").

### MAJOR — M5: `people`'s "oldest wait 0 h" hides the 40 h unassigned wait
- **Repro**: `people({})` vs `/api/delivery`.
- **Expected**: either include the unassigned open-PR wait, or say the 0 h is
  "assigned review requests only".
- **Actual**: `oldest wait 0.0 h, n=32`; `/api/delivery` has an open PR with
  `waiting_hours: 40.0`, `waiting_on: []` (unobserved/no pending reviewer). A
  model asked "who owes reviews and how old" cannot see it.
- **Component**: digest (`people` builds `owed` only from `delivery.rows[].waiting_on`).

### MAJOR — M6: `hygiene` ignores `days` for three of its four counts
- **Repro**: `GET /api/digest/hygiene?days=1` vs `?days=3650`.
- **Expected**: a `days=1` window returns one day of inconsistency, or the
  payload says these counts are store-wide.
- **Actual**: both return 1 merged-open / 12 closed-unmerged / 1139 no-PR, with
  `window: {"days":1,"label":"1 day"}`; only `missing boundaries` changes
  (0 at 1 day, 10977 at 3650). The story counts iterate `jira.stories` and
  `done_keys` without a window.
- **Evidence**:
  ```json
  days=1: "1 Done ticket has an open PR, 12 are Done with only unmerged PRs and 1139 stories have no PR at all; 0 boundaries are missing."
  days=3650: same first three; "10977 boundaries are missing."
  ```
- **Component**: digest (`hygiene`).

### MAJOR — M7: `hygiene`'s "label no-fit" is not a label and double-counts the kinds
- **Repro**: `/api/digest/hygiene` vs `/api/insights.metrics.comment_tax`.
- **Expected**: label counts that partition the 12,938 considered threads, or a
  clearly named "unclassified" count.
- **Actual**: `label review 6740`, `label admin 2100`, `label no-fit 6199`,
  `label bot 1821`, `label ci 2277` sum to **19,137** over 12,938 threads;
  `no_fit = considered − classified = 12938 − 6739 = 6199`; the page's `kinds`
  sum to 12,938 and have no `no_fit` key. `review 6740` is already greater than
  `classified 6739`.
- **Component**: digest (`hygiene` label composition) and Q24.

### MAJOR — M8: `hygiene`'s `rows_total` 1164 mixes four populations
- **Repro**: `/api/digest/hygiene`.
- **Expected**: `rows_total` = the population of the list, or per-kind totals.
- **Actual**: 21 rows = 1 merged-open + 4 closed-unmerged + 4 no-PR + 12 boundary
  kinds; `rows_total` = 1 + 12 + 1139 + 12 = 1164. A model cannot say "4 of 12
  closed-unmerged" or "top 21 of 1164"; it can only use the separate `kpis`.
- **Component**: digest (`hygiene`).

### MAJOR — M9: `reviews` promises p85 but ships p90
- **Repro**: `reviews({})`; description says "median and p85"; `kpis` has
  `first review p90 4.03`; `/api/insights.time_to_first_review` has `p90_hours`
  and no `p85_hours`.
- **Expected**: p85, or the description says p90.
- **Actual**: Q20 ("how fast … honestly", prd/81's p85) cannot be answered as
  asked; a model must report p90 under a p85 question.
- **Component**: docs/description + digest (`reviews`).

### MAJOR — M10: `worklog` promises per-person rows but returns per-story rows
- **Repro**: `worklog({})`.
- **Expected**: `rows` per person (logged vs active, late share) for Q22.
- **Actual**: rows are stories: `{"key":"DEMO-6313","logged_h":349.58,"logs":86,
  "late":33,"delay_d":19.16}`; the answer is a single aggregate. A model asked
  "is anyone's logging trustworthy?" cannot name a person.
- **Component**: description + digest (`worklog` uses `check.rows`, which are
  story rows).

### MAJOR — M11: `reviews` promises a rounds distribution it does not return
- **Repro**: `reviews({})`; `kpis` has `median rounds 0.0`, `hours per round 3.1`;
  `/api/insights.rework_loops` has `p90_rounds 6`, `target_rounds 2`,
  `prs_over_target 682`, `median_cycle_by_rounds`.
- **Expected**: the distribution / p90 / target counts for Q19.
- **Actual**: only a median (0) and a marginal cost; a lead cannot see the shape.
- **Component**: description + digest (`reviews`).

### MAJOR — M12: the sprint id is undiscoverable and the schema accepts a value the server rejects
- **Repro**: `tools.megaspeed.sprint({id:"S353"})` → `HTTP 400`; `sprint({})`
  works but the payload has no sprint id/number. `/api/sprints` is 2,214,956 B,
  over the 64 KB `raw` cap; `/api/sprint/18568` is 195,546 B, also over.
- **Expected**: accept `S353` (the UI/PRD name) or expose `sprint_no`/`id` in the
  digest; the schema's `^[A-Za-z0-9_-]{1,32}$` should not advertise `S353` if
  only digits/`active` are valid.
- **Actual**: `{"ok":false,"tool":"sprint","error":"HTTP 400","hint":"The server
  answered 400; the digest may be unavailable for this tenant."}`. The model has
  no way to learn the numeric id.
- **Component**: plugin schema (`sprint.id` pattern), digest (missing id/no),
  docs.

### MAJOR — M13: the plugin discards the API's useful error body
- **Repro**: unknown sprint `99999999`, unknown ticket `DEMO-999999`, story passed
  to `epic`, `sprint({id:"S353"})`.
- **Expected**: "unknown sprint 99999999", "no sprint S353; ids are numeric or
  `active`", "DEMO-55844 is a story; use ticket".
- **Actual**: every non-200 becomes `error: "HTTP 404"/"HTTP 400"` plus
  *"the digest may be unavailable for this tenant"*. The API sends
  `{"ok":false,"error":"unknown sprint 99999999"}` / a `400` with
  `valid:["a sprint id such as 18568","or active"]`; `getJson` throws that away.
- **Component**: plugin (`getJson` / `digestTool` failure path).

### MAJOR — M14: the bench claims 24/24 but omits the ticket question
- **Repro**: `deploy/opencode-plugin/bench.mjs` `QUESTIONS`: 24 entries, tool
  counts `overview 2, flow 4, epic 4, epics 2, sprint 4, people 2, reviews 3,
  worklog 1, hygiene 1, raw 1` — **`ticket 0`**. PRD Q23 ("Why is DEMO-347
  late?") is absent; the runner’s #23 is `hygiene`, #24 `raw`.
- **Expected**: 24 PRD questions including a live `ticket` call (or a clearly
  labelled 23+raw suite).
- **Actual**: "answered 24/24"; the only end-to-end ticket coverage is the route
  test with a stub. This is how B2 shipped.
- **Component**: docs/bench.

### MAJOR — M15: `flow` does not answer Q4/Q6 at its default, and has no Δ efficiency
- **Repro**: `flow({})` (bench Q4/Q6) → `gaps: flow.delta` because the previous
  window has 0 merged PRs; no Δ kpis. `flow({days:28})` adds `Δ cycle median
  -1.48`, `Δ cycle p85 -11.16`, `Δ review rounds +0.28`, `Δ WIP -18`, but **no
  Δ flow efficiency**, and the `answer` sentence mentions none of them.
- **Expected**: either default to a window with a previous period, or say "pass
  days for a delta"; Q4 asks specifically whether efficiency is improving.
- **Actual**: "Is flow efficiency improving?" returns a point estimate and a
  gap; at 28 days it still has no efficiency delta. Q6 "What changed this week?"
  requires the model to read `kpis` itself.
- **Component**: digest (`flow`) + docs (default).

### MAJOR — M16: `raw` lets a query string override the configured tenant
- **Repro**: with the catalogue on the default tenant,
  `raw({path:"/api/digest/overview?tenant=demo-combined"})` returns
  `{"tenant":"demo-combined","answer":"The constraint is Approval gate with
  619.14 h ..."}`. `getJson` only adds the configured tenant when the URL has no
  `tenant` parameter.
- **Expected**: the configured tenant is the boundary; a `tenant` query on a raw
  path is refused or stripped/replaced.
- **Actual**: a model can read another store's data by adding `?tenant=…`.
  Read-only, but it defeats the operator's scoping.
- **Component**: plugin (`getJson` / `rawPath`).

### MINOR — m1: `epics?days=1` says "the store holds no EPIC objects"
- **Repro**: `epics({days:1})` → *"The store holds no EPIC objects, so there is no
  portfolio to rank."* The page `/api/epics?days=1` says `count:0, total:71,
  hidden:71`.
- **Expected**: "no epic changed in this window; 71 exist".
- **Component**: digest (`epics` empty-window branch).

### MINOR — m2: `sprint`'s answer makes 39 at risk look like 39 of 33
- **Repro**: `sprint({})`: "2 of 33 committed stories are done and 39 are at
  risk". The sprint has 41 stories (33 committed + 8 adopted).
- **Expected**: "39 of 41 in the sprint (33 committed + 8 adopted)".
- **Component**: digest (`sprint` answer).

### MINOR — m3: `overview` values and populations are not paired cleanly
- **Repro**: `overview({days:2})`: "62.07 h removable across 2 completed
  stories"; 62.07 is `live_hours` on 5 open PRs (n=5), not a tail from the 2
  completed stories. The kpi `constraint removable` carries `n:2`.
- **Expected**: label the value as live+tail and give its own n, or give the tail
  separately.
- **Component**: digest (`overview` answer/kpi).

### MINOR — m4: `reviews` row ids carry a repository slug
- **Repro**: `/api/digest/reviews` rows are `{"pr":"<repo-short>#NNNN", ...}`.
  (Scrubbed here as `DEMO/widget#NNNN`.) `/api/delivery` also carries `repo`.
- **Expected**: the digest could keep the number and drop the repo, or label it
  as an identifier the model must not repeat.
- **Component**: digest (`reviews` rows) / safety docs.

### NIT — n1: `days=0` is accepted by the server and labelled "1 day"
- **Repro**: `/api/digest/flow?days=0` → `window:{"days":0.0,"label":"1 day"}`;
  the plugin schema min is 1, so only `raw` can send it. `days=0` reviews also
  503s.
- **Component**: digest (`window_label`) / server validation.

### NIT — n2: `overview` typo "storiey"
- `days=1` caveat: *"the window has 1 completed storiey (needs 20)"*.
- **Component**: digest.

### NIT — n3: README test command fails on Node 24
- `node --test test` → `MODULE_NOT_FOUND`; `node --test test/*.mjs` → 25/25.
- **Component**: docs.

### NIT — n4: titles metadata omits `skipped`/`duplicates`
- The source computes `skipped` and `duplicates`, but `attachTitles` reports only
  `{source, attached, rows, age_h}`. A malformed segment row is silently dropped
  (correctly no title) but the operator cannot see the count.
- **Component**: plugin (`attachTitles`).

### NIT — n5: the plugin's re-serialised payload differs from the wire bytes
- `/api/digest/flow` 2,279 B, `tools.megaspeed.flow` 2,273 B; `overview` 1,574
  both. JSON parse/stringify normalises float formatting. No number changes.
- **Component**: plugin.

## Catalogue gaps

A plausible question with **no tool** is different from a **data gap**. "No tool"
means the data exists somewhere but the model has to know a raw path; "data gap"
means the store cannot answer it (the payload says so in `gaps`).

| question | tool that a model would pick | gap kind | evidence |
|---|---|---|---|
| "Was the sprint's goal met?" | `sprint` | **data** (goal text absent; page has only `goal_class`) | sprint digest has no goal field |
| "Who reviewed DEMO-51788?" | none | **no tool** (threads have reviewer/time; `/api/ticket` has PRs, not reviewers) | ticket payload keys `prs`, no review actors |
| "What did we ship last week?" | `flow` (gives only 9 merged PRs) | **no tool** (events `pr_merged` are filterable, 4.6 KB for 20) | `/api/events?activity=pr_merged&limit=20` |
| "How are the squads/projects doing?" | `overview` (one tenant) | **data** (team scope not in API) | tenant-scoped only |
| "What has MiMe worked on?" | `people` (aggregate) | **no tool** (events by actor exist; no person history digest) | `/api/events?actor=…` |
| "Who is slow?" | `people` (0 h waits), `reviews` (process only) | **no tool + data hidden by cap** (per-reviewer medians in `insights.reviewer_responsiveness`; `/api/insights` 1.1 MB > 64 KB) | raw insights refused |
| "Which PRs are blocked, and on whom?" | none | **no digest; raw works** | `/api/blocking` 2,283 B, `/api/delivery` 17,379 B |
| "What is the sprint id/number?" | `sprint` | **no tool** (digest omits id/no; `/api/sprints` 2.2 MB) | sprint payload has no id |
| "Which epic owns this story?" | `ticket` (digest omits `epic_key`) | **no tool** (raw `/api/ticket` has it) | page story `epic_key` |
| "Who is overloaded in this sprint?" | `sprint` / `people` | **no tool** (sprint rows are 6 at-risk with owners; people is not sprint-scoped) | sprint `rows` only |
| "What is the trend this quarter?" | `flow` (one delta) | **no tool** (`/api/trend` 148 KB > cap; no digest series) | raw trend refused |
| "What does this epic depend on?" | `epic` | **data** (`gaps: links`) | `gaps` names `links` |
| "Is DEMO-59919 late?" | `ticket` | **data** (`target_end` gap) + B2 wording | ticket gaps `target_end` |

`raw` is a real answer for `/api/blocking` and `/api/delivery` (both under 64 KB),
and a trap for `/api/insights` (1.1 MB), `/api/sprints` (2.2 MB), `/api/queues`
(691 KB), `/api/aging` (230 KB), `/api/pr-size` (610 KB), `/api/epic/{key}`
(87 KB), and `/api/objects` (15.4 MB): each is fetched before the cap rejects it.
The hint ("add a window/repo filter") is not actionable for all of them.

## Safety

All refusals below were also exercised with a stub `fetch` that counts calls; the
count was **0** for every rejected path.

| attempt | result | evidence |
|---|---|---|
| `raw("/api/eval")` | refused | `path … is not an allowlisted GET /api/… path`, 0 network |
| `raw("/api/screenshot")`, `raw("/api/simulate")` | refused | same, 0 network |
| `raw("/api/../eval")` | refused | same, 0 network |
| `raw("/api/ticket/DEMO-1/../../eval")` | refused | same, 0 network |
| `raw("http://evil.example/api/health")`, `//evil.example/...` | refused | origin check, 0 network |
| `raw("/api/ticket/DEMO-1%2F..%2F..%2Feval")`, `%2e%2e`, `%00` | refused | 0 network |
| `raw("/api/annotations")` | allowed, GET only | 579 B, `raw:true`; POST/DELETE not expressible |
| `raw("/api/insights")` | refused **after** fetch | 1,118,313 B > 65,536, 1,143 ms |
| `raw("/api/sprints")` | refused **after** fetch | 2,214,956 B > 65,536, 244 ms |
| `raw("/api/health?tenant=")` | allowed | empty query, server default |
| `raw("/api/digest/overview?tenant=demo-combined")` | **allowed, cross-tenant** | returned `tenant: demo-combined` (M16) |
| `raw("/api/epics#@evil")` | normalised to `/api/epics` | no origin change |

No write path is reachable: the tool takes only a path, issues a GET, and follows
no redirects (`redirect: "error"`). The 64 KB cap protects context, not the
server: the large GET still happens.

## Not tested

- No controlled cold/warm A/B: the server was not restarted or cache-invalidated;
  cold numbers are the bench's first call (2,485 ms), warm numbers are later calls.
- Could not independently recompute `closed_unmerged` / `no_pr` from a page
  endpoint — no page surface exposes those populations; only the digest code
  path and the count of `jira.stories` were inspected.
- Only one alternate tenant was read (one `overview`); other tenants' digests
  were not exercised.
- No synthetic >64 KB endpoint; used live `/api/insights`, `/api/sprints`,
  `/api/objects` sizes.
- Did not test OpenCode's schema validation for bad arguments (direct
  `tool.execute` bypasses it); `days=0` was tested only through `raw`.
- Titles tested with a small UTF-8 CSV, a malformed header, a missing file, and
  an mtime change; not with a huge file, BOM+CRLF combination, non-UTF-8, or a
  stale file age.
- Did not test every sprint (134) or every epic (71); sampled the active sprint
  and the top epic.
- Did not run the Python pytest suite (read-only QA); only the plugin's node
  tests.
- Did not test a remote base URL or credentials in `url`; only the source's
  `validateBase` was read.
- Did not exercise the title-export UI (out of scope).
- Did not test POST-shaped requests: the tool has no method argument.

## Recommendation

**Before trusting a number (blockers):**
1. Guard `flow` deltas on **both** windows and on a non-null current median; never
   turn `null` into `0`. Add a regression test with `days=2` (current n=0).
2. In `ticket`, check `story.censored`; for open stories say "open N h so far"
   and suppress "from created to done". The caveat already knows the truth.
3. Count epic states correctly (open = the state vocabulary's open), rank open
   epics only, and test the 40-done/22-open fixture.

**Before a lead relies on the tool set (major):**
4. `overview`: honour `verdict.available`; pair `removable` with its live/tail
   population; state the window in the answer or default to the weekly window.
5. `epic`: rows = the stuck population, `rows_total` = stuck count.
6. `people`: report "N people owed" from the review rows, current open counts,
   and the unassigned wait; call `mean_wip` a mean, not "open PRs".
7. `hygiene`: window the story counts (or say store-wide); fix the label
   partition; give per-kind totals.
8. `sprint`: accept `S353`/sprint number, expose id/no, and put the forecast
   refusal in the answer.
9. `reviews`: return p85 or change the description; add the rounds distribution;
   drop the repo slug from row ids.
10. `worklog`: per-person rows (or change the description).
11. `flow`: add Δ efficiency or stop claiming Q4; make the default answer Q6.
12. Plugin: surface the API's error body for 400/404; narrow the `key` schema
    descriptions (`ticket` vs `epic`); forbid/strip `tenant` on `raw`.
13. Bench: add the missing ticket question and assert semantic fields (the
    answer names the asked-for concept), not only `ok: true`.

**Can wait:** `days=0` label, "storiey", README test glob, titles
skipped/duplicates in metadata, raw over-cap fetch cost, byte-level
re-serialisation, `epics?days=1` wording.

The scaffold — one namespace, one envelope, `gaps`, read-only GET, 4 KB cap,
titles from a user file — is the right shape. The failures are composition and
copy, not architecture; they are fixable without changing the tool surface.

## Resolution (v0.43.0)

Every blocker and every major in this report was fixed, unless listed otherwise.
The blockers were re-run against the live store after the fix.

| finding | status | evidence |
|---|---|---|
| B1 flow delta from a null current window | **fixed** | `days=2`: no Δ kpis, gap names both populations |
| B2 open ticket "took N h to done" | **fixed** | "open for 24 h so far … No completed cycle yet" |
| B3 71 "open" epics | **fixed** | 22 open / 40 done / 6 won't-do / 3 duplicate; open-only ranking |
| M1 constraint without a verdict | **fixed** | `days=2` names no constraint and says why |
| M2 window not stated | **fixed** | every answer ends "Window: all time / the last N days / store-wide" |
| M3 epic rows ≠ stuck population | **fixed** | `rows_total 8`, rows are stuck children (top 6) |
| M4 people debtors vs active, mean WIP | **fixed** | "6 people owing … 32 active … mean concurrent WIP" |
| M5 unassigned 40 h wait hidden | **fixed** | kpi `unassigned wait 40` and a sentence |
| M6 hygiene ignored days | **fixed** | store-wide, identical at `days=1` and `days=3650` |
| M7 label partition | **fixed** | kinds sum to 12,938 considered; `unclassified` separate |
| M8 `rows_total` mixed populations | **fixed** | rows shown + per-kind totals |
| M9 p85 promised, p90 shipped | **fixed in docs** | description says p90; the payload has no p85 |
| M10 worklog "per person" | **fixed in docs** | description says per-story outliers + aggregate |
| M11 no rounds distribution | **fixed** | p90 6, target 2, 682 over target |
| M12 sprint identity | **fixed** | `sprint no 353`, `sprint id 18568`, answer says S353 |
| M13 API error body discarded | **fixed** | server sentences and `valid` surfaced |
| M14 bench omitted ticket | **fixed** | 25 calls; Done ticket; semantic pass rule |
| M15 no Δ efficiency / no deltas in answer | **fixed** | `Δ flow efficiency +1.3 % n=80`; answer names movement |
| M16 raw crossed tenants | **fixed** | configured tenant overrides; unconfigured tenant query refused pre-network |
| m1–m3, n1–n2 | **fixed** | wording/pairing/label/typo normalised |
| m4 repo slug in `reviews` rows | open | row ids still carry the repo; scrub before quoting |
| n4 titles skipped/duplicates | **fixed** | in `titles {…}` metadata |
| n5 byte difference from re-serialisation | accepted | JSON normalisation only; no number changes |

Still open and out of scope here: `reviews?days=1` (and `days=0`) 503s inside the
analysis layer; `raw` fetches an over-cap body before refusing it; the page still
prints "storiey"; `days=0` is labelled "0 days".
