# Epic cycle report — DEMO-56715

**Snapshot:** 2026-11-22 05:00 UTC · **store version:** v0.25.3 · **tenant:** `demo-tlla`
**Corrected 2026-11-28 after QA** — see `docs/qa-epic-2026-11-28.md` (C1–C16).
The segment hours reproduce to the hour; the sentences around them did not.
**Hours:** business (Mon–Fri 09:00–17:00, holidays and vacations excluded)
**Source:** `/api/ticket/DEMO-56715` and its 17 child stories; PR events from the same store.
Identifiers are substituted (prd/02): the epic, its stories and the repository are
`DEMO-…` / `DEMO/widget`; actors and bots are already pseudonyms.

## Verdict

> **48% of this epic's elapsed time is queue, 9% is review churn, 4% is work —
> and 38% of the elapsed time has no measured segment at all.**
> It is slow to *start*, it is slower than the median story, and when it starts
> it lands in PRs too large to review, at twice the team's review-round rate.

The queue is not "unrefined work waiting for a sprint": the sprinted stories had
been refined first (with one exception whose `ready` is unmeasured, not absent,
see C11). All eleven open stories were created on the **same day**, and the epic
then drip-fed them through refinement and sprint intake over the following four
weeks. The cost is the *throughput of those two queues*, not a discipline problem.

**2,917.5 business hours elapsed across 17 stories**, of which **1,820.7 h
(62.4%) is measured**; 1,096.7 h (37.6%) has no segment because a boundary is
missing. The shares below are of the **measured** part — say so when quoting
them.

| segment | hours | share of measured | team share |
|---|---:|---:|---:|
| created → ready | 647 | 36% | 39% |
| ready → sprint | 557 | **31%** | 19% |
| sprint → in progress | 202 | 11% | 21% |
| **review rounds** | 267 | **15%** | 9.5% |
| **in progress → PR open** | 112 | **6%** | 4% |
| reviewer added → first review | 25 | 1% | 0.1% |
| waiting for a reviewer | 8 | 0% | 0.1% |
| merge → done (verification split) | 3 | 0% | 7% |

Labels are the segment's boundaries (prd/82), not the work that may happen
inside them: "created → ready" is the wait *until* refinement, and reading it as
"refinement" is what produced the withdrawn claim below.

Per story the epic is **slower than the median**, not faster: its elapsed time
per story is **171.6 h** (all 17, censored) and **143.5 h** for the six done
stories, against a team median of **48 h** (n = 2,081 completed stories) — about
the **70th percentile** (QA, C2). The earlier "107 h vs 151 h" compared mean
*measured segment* hours, not elapsed time, and is withdrawn.
Composition still matters: **1.64× the team's unscheduled share and 1.54× its
review-churn share.**

## Where the review time goes

28 distinct PRs (21 merged, 4 open, 3 declined). Reviews *start* fast — the
corrected first-review metric puts the team median at **9 minutes** (p90 4 h) —
and then churn:

- **mean 3.9 review rounds per merged PR vs the team's 1.9**, and 2× the 2-round
  target (`review_cost`: 3.1 h of elapsed time per extra round);
- **19 of 28 PRs are over the 400-line review cap — 68% vs 26% team-wide**
  (20 and 29% if the commit cap counts too);
- the worst single artifact: `DEMO/widget#10638`, **19,774 changed lines, 17
  rounds, 3.7 days** — 18% of the epic's 94 rounds on its own.

Review-remark latency is not the cause: the 85th percentile of a human review
remark team-wide is **2.14 h** (p90 4.03 h), not days. Size is. Note that this
*epic's* reviews do start slower than the team's: median **3.25 h** (n = 23)
against the team's 9 minutes.

## Stuck at the snapshot

| item | state |
|---|---|
| `DEMO/widget#11030` (author LaNo) — 3,867 lines | **9.2 days open, 0 review rounds** — never reviewed at all |
| `DEMO/widget#11021` (FuSu) — 2,982 lines | 9.8 days, **10 rounds** |
| `DEMO/widget#11091` (MaRa) — 1,307 lines | 1.8 days, **2 rounds** (5 pushes) |
| `DEMO/widget#11088` (FuSu) — 1,104 lines | 2.6 days, **0 rounds** (1 push) |

Round counts are the prd/81 boundary (v0.25.3); the earlier 5 and 1 were the
**push** counts, and the pre-v0.25.2 boundary counted pre-review pushes as
rounds.

**Boundary trace for the eleven open stories** (from `/api/ticket/<key>`
`segments.boundaries`; `–` means the boundary does not exist in the store):

| story | created | ready | sprint | started | PR open |
|---|---|---|---|---|---|
| DEMO-58509 | 10-20 | 10-26 | 11-13 | 11-18 | 11-19 |
| DEMO-58510 | 10-20 | 10-30 | 11-13 | 11-18 | – |
| DEMO-58511 | 10-20 | 10-26 | 11-04 | 11-05 | 11-12 |
| DEMO-58514 | 10-20 | 10-30 | 11-13 | 11-20 | 11-20 |
| DEMO-58512 | 10-20 | 10-26 | – | – | – |
| DEMO-58513 | 10-20 | 10-26 | – | – | – |
| DEMO-58516 | 10-20 | **11-06** | – | – | – |
| DEMO-58517 | 10-20 | **11-06** | – | – | – |
| DEMO-58518 | 10-20 | 11-06 | – | – | 11-10 (merged) |
| DEMO-58515 | 10-20 | – | – | – | 11-10 (merged) |
| DEMO-58519 | 10-20 | – | – | – | – |

What this trace says, and three corrections to an earlier reading of the same
table:

1. **The stories were refined before they were sprinted, not committed
   unrefined.** `DEMO-58509` was ready on 10-26 and sprinted on 11-13; every
   sprinted story has a `ready` before its `sprint`. There is no evidence of
   unrefined commitments in this epic.
2. **The refinement wait is real and long**: 6 days for most, **17 days** for
   `DEMO-58516`/`DEMO-58517`, never for `DEMO-58519`. That wait *is* the 647 h
   `created → ready` bucket, measured to the day someone pointed/readied the
   story — not an "unrefined backlog" that persists now.
3. **Five stories are refined and still unscheduled** (`DEMO-58512`,
   `DEMO-58513`, `DEMO-58516`, `DEMO-58517`, `DEMO-58518`): each has a `ready`
   boundary and no `sprint_added`. Their post-ready time is **not measured at
   all**, so the epic total is an *undercount*, not an overcount.

Three stories (`DEMO-58514`, `DEMO-58515`, `DEMO-58518`) have **merged PRs while
still open**: the epic's progress figure reads worse than the shipped code, and
the gap pads carry-over.

## Method and caveats

- **Story hours overlap.** Five PRs serve two or three stories each
  (`#11002`, `#11003`, `#11004`, `#11015`, `#11016`), so 1,821 h is
  elapsed-per-story, not effort. Summing it as effort would double-count.
- **Snapshot, not live.** The store is complete *as of* the snapshot; what is
  missing is the six days since. A refresh moves the open-item numbers.
- **Verification ≈ 0% is a real absence, not a configuration gap.** An earlier
  version of this note claimed the project has no `[jira.stages]` map; that is
  false in the same store (905 `in_verification` transitions, `verification_done`
  measured on 871 of 2,320 stories). **15 of these 17 stories never entered the
  QA status**; two did. The generic "a [jira.stages] map must name…" string is
  the fallback reason for "no such transition", not evidence about the map.
- **First review means a human review remark** (prd/81): bots, `admin`,
  `bot_request` and CI notices are excluded. Before v0.25.2 this metric priced a
  CI bot and reported a 1.8-minute median — those figures are retired.

## What would move it

1. **Split `#11030` and `#11021`** (3,867 and 2,982 lines). The epic's own
   history says the alternative is 10–17 rounds.
2. **Assign a reviewer to `#11030`.** 40 business hours with zero rounds and no
   named reviewer is invisibility, not churn — the queue is empty, so this is
   unassigned work, not a person who owes you a review.
3. **Close the three stories whose PRs merged**, then decide whether the four
   unrefined stories belong in the epic at all.
4. **Fix the two queue hand-offs, not the discipline.** Refinement takes 6–17
   days after creation, and `ready → sprint` another 2–3 weeks. Committing more
   stories cannot help while intake is the constraint. Two stories
   (`DEMO-58512`, `DEMO-58513`) have been refined and unscheduled for four
   weeks — that wait is currently invisible in the metric because the segment
   has no `sprint` boundary.
