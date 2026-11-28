# Epic cycle report — DEMO-56715

**Snapshot:** 2026-11-22 05:00 UTC · **store version:** v0.25.2 · **tenant:** `demo-tlla`
**Hours:** business (Mon–Fri 09:00–17:00, holidays and vacations excluded)
**Source:** `/api/ticket/DEMO-56715` and its 17 child stories; PR events from the same store.
Identifiers are substituted (prd/02): the epic, its stories and the repository are
`DEMO-…` / `DEMO/widget`; actors and bots are already pseudonyms.

## Verdict

> **77% of this epic's elapsed time is queue, 15% is review churn, 6% is work.**
> It is not slow per story — it is slow to *start*, and when it starts it lands in
> PRs too large to review, at twice the team's review-round rate.

The queue is not "unrefined work waiting for a sprint": every story that was
sprinted had been **refined first** (see the boundary trace below). All eleven
open stories were created on the **same day**, and the epic then drip-fed them
through refinement and sprint intake over the following four weeks. The cost is
the *throughput of those two queues*, not a discipline problem.

1,821 business hours across 17 stories (6 done, 11 open at the snapshot).

| segment | hours | share | team share |
|---|---:|---:|---:|
| refinement (created → ready) | 647 | 36% | 39% |
| unscheduled (ready → sprint) | 557 | **31%** | 19% |
| committed, not started | 202 | 11% | 21% |
| **review rounds** | 267 | **15%** | 9.5% |
| **work (in progress)** | 112 | **6%** | 4% |
| in review (first human review) | 25 | 1% | 0.1% |
| awaiting a reviewer | 8 | 0% | 0.1% |
| verification + merge | 3 | 0% | 7% |

Per story the epic is **faster** than the team average (107 h vs 151 h of elapsed
time per story, both skewed by a long tail). The problem is composition, not
speed: **1.7× the team's unscheduled share and 1.6× its review-churn share.**

## Where the review time goes

28 distinct PRs (21 merged, 4 open, 3 declined). Reviews *start* fast — the
corrected first-review metric puts the team median at **9 minutes** (p90 4 h) —
and then churn:

- **mean 3.9 review rounds per merged PR vs the team's 1.9**, and 2× the 2-round
  target (`review_cost`: 3.1 h of elapsed time per extra round);
- **20 of 28 PRs are over the 400-line review cap — 67% vs 29% team-wide**;
- the worst single artifact: `DEMO/widget#10638`, **19,774 changed lines, 17
  rounds, 3.7 days** — one PR carrying a quarter of the epic's churn on its own.

Review-remark latency is not the cause: the 85th percentile of a human review
remark team-wide is 4 h, not days. Size is.

## Stuck at the snapshot

| item | state |
|---|---|
| `DEMO/widget#11030` (author LaNo) — 3,867 lines | **9.2 days open, 0 review rounds** — never reviewed at all |
| `DEMO/widget#11021` (FuSu) — 2,982 lines | 9.8 days, **10 rounds** |
| `DEMO/widget#11091` (MaRa) — 1,307 lines | 1.8 days, 5 rounds |
| `DEMO/widget#11088` (FuSu) — 1,104 lines | 2.6 days, 1 round |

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
3. **Two stories are refined and still unscheduled** (`DEMO-58512`,
   `DEMO-58513`: ready 10-26, no sprint four weeks later). Their post-ready time
   is **not measured at all** — no `sprint_added`, so the `ready → sprint`
   segment is missing, and the epic total is an *undercount*, not an overcount.

Three stories (`DEMO-58514`, `DEMO-58515`, `DEMO-58518`) have **merged PRs while
still open**: the epic's progress figure reads worse than the shipped code, and
the gap pads carry-over.

## Method and caveats

- **Story hours overlap.** Five PRs serve two or three stories each
  (`#11002`, `#11003`, `#11004`, `#11015`, `#11016`), so 1,821 h is
  elapsed-per-story, not effort. Summing it as effort would double-count.
- **Snapshot, not live.** Six days of state are not in this store; a Jira
  refresh moves the open-item numbers.
- **Verification ≈ 0% is a configuration gap, not a process skip.** This
  project has no `[jira.stages]` map, so `in_review` and `in_verification` never
  exist as boundaries ("a [jira.stages] map must name the workflow's review
  status"); the store collapsed those stages into three categories. The 6.9%
  team-wide figure comes from projects that do map them — the two are not
  comparable until the map is configured.
- **First review means a human review remark** (prd/81): bots, `admin`,
  `bot_request` and CI notices are excluded. Before v0.25.2 this metric priced a
  CI bot and reported a 1.8-minute median — those figures are retired.

## What would move it

1. **Split `#11030` and `#11021`** (3,867 and 2,982 lines). The epic's own
   history says the alternative is 10–17 rounds.
2. **Assign a reviewer to `#11030`.** Nine days with zero rounds is invisibility,
   not churn — a different failure from the fat PRs.
3. **Close the three stories whose PRs merged**, then decide whether the four
   unrefined stories belong in the epic at all.
4. **Fix the two queue hand-offs, not the discipline.** Refinement takes 6–17
   days after creation, and `ready → sprint` another 2–3 weeks. Committing more
   stories cannot help while intake is the constraint. Two stories
   (`DEMO-58512`, `DEMO-58513`) have been refined and unscheduled for four
   weeks — that wait is currently invisible in the metric because the segment
   has no `sprint` boundary.
