# 85 — The sprint surface: a commitment instrument, not a zoomed timeline

Status: **implemented (v0.28.0).** Depends on prd/84 for the shared
`storyGantt` component (extended, not forked: day-axis ticks plus opt-in row
markings).

## Problem

Sprint status exists only as a card list inside Timeline: **134 cards, 5,691 px**,
the active sprint at card 103, and the one table that names who owes what 5,417 px
down the page. A sprint is the unit a team commits to, and it has no surface of
its own. `S353` today: 41 stories, 61 points, **33 committed / 8 adopted (20%)**,
2 done, **39 at risk**, forecast refusing (throughput CV 0.87).

## First question: is this "Timeline scoped to a sprint", or its own view?

Both were prototyped on paper against the questions below. The timeline is an
**event-flow** instrument (10k events, semantic LOD, lanes of people, zoom/pan);
a sprint is a **commitment** instrument (scope, plan vs actual, burn, risk). They
share a vocabulary (segments, sprint bands, at-risk rows) but not a question.

| criterion | Timeline scoped to a sprint | Dedicated **Sprint** view |
|---|---|---|
| "what is in this sprint?" | the band filter shows stories, but the canvas shows events per person | one row per story, the sprint's scope **is** the page |
| "will we finish?" | no burn-up anywhere in the timeline | burn-up + forecast is the first thing on the page |
| "was the scope planned?" | adoption is invisible; the band just contains the stories | adoption staircase + a scope-change strip date-stamped |
| "what carried in / out?" | not represented | explicit in/out lists |
| "what does this sprint cost vs the last?" | read 134 cards | a 12-sprint history strip |
| event-level "what happened on day 3?" | **its strength** | link out to the timeline scoped here |
| implementation | reuse the canvas (heavy, LOD rules) | reuse `storyGantt` (light) |

**Decision: a dedicated Sprint view**, with an explicit "open the timeline scoped
to this sprint" link for the event-level question. The timeline keeps its sprint
*cards* for the flow reading; the Sprint view answers the commitment questions
and does not duplicate the LOD machinery.

## The questions the page must answer

| # | question | element |
|---|---|---|
| 1 | What is in this sprint, and was it planned? | head tiles + scope strip (§3) |
| 2 | How much is done, and is the pace on plan? | burn-up (§4) |
| 3 | Will we finish? | forecast tile, or its refusal (§5) |
| 4 | What is at risk, and **who owns it**? | risk table (§6) |
| 5 | Where is the remaining work — in a queue or in review? | gantt now-columns + segment split (§7) |
| 6 | What carried in from previous sprints, what will carry out? | carry-over (§8) |
| 7 | How does this sprint compare to the last 12? | history strip (§9) |
| 8 | Did the sprint run long? | head: `planned_end` vs `end` (§3) |
| 9 | Who is overloaded **in this sprint**? | risk table grouped by owner (§6) |
| 10 | What changed since the sprint started? | scope strip + adoption counts (§3) |

## 3. The head: the facts a DM says out loud

```
┌ S353 · 13 Nov – 27 Nov (planned end 27 Nov) · day 9 of 15 · 6 business days left ─┐
│ 41 stories · 61 pts   committed 30 · adopted 11 (27%)   done 2 (5%) · 56 pts open │
│ at risk 39 stories (95%) · 56 pts      forecast: not enough history (3 of 8 weeks)│
└───────────────────────────────────────────────────────────────────────────────────┘
```

- **Headline counts are stories**, points secondary: points do not track time in
  this store (r ≈ −0.05, measured), and a sprint headline that moves with points
  would be a lie.
- **Adopted** is shown separately from **committed** (`memberships[].at_start =
  false`). It is a fact, not a scolding: the strip below says *when* each was
  added.
- **Running long** is surfaced, not hidden: `planned_end 27 Nov`, actual `end`
  when closed; a sprint whose `days` exceeds `planned_days` shows "18 d vs 14.6
  planned".

## 4. Burn-up: scope, done, ideal — and the adoption staircase

```
pts
 61 ┤                                         ╭── scope (committed + adopted)
    │                                   ╭─────╯
 45 ┤                        ╭──────╮───╯
    │                 ╭──────╯      ╰── … ideal (linear to planned end)
 30 ┤          ╭──────╯                 ╱
    │   ╭──────╯        done ╱─────────╯
  2 ┤───●════════════════════════════════════════════
    └────┬─────┬─────┬─────┬─────┬─────┬─────┬────  day
         1     5     9(now) 12    15
```

- Three lines: **scope** (a step per adoption, at its adoption date), **done**
  (cumulative, stories by default), **ideal** (straight from 0 at start to the
  committed scope at `planned_end`).
- When the forecast is available, a **cone** to the sprint end replaces the ideal
  line, with its P50/P85.
- Hover a scope step → the story key and its adoption timestamp.

## 5. Forecast: refuse, do not guess

`/api/forecast?target=sprint:<id>` already applies the rule (≥ 8 weeks of
throughput history; 10,000 resamples). Today it returns **"Not enough history to
forecast: 3 weeks observed, 8 needed"** — the tile prints that sentence with the
method's n. It never falls back to a percentage or a point estimate.

When it is available the tile shows `P50 / P85 stories by <date>` plus the
backtest note; the history strip carries the same refusal per sprint.

## 6. The risk table — ranked, owned, and grouped

`/api/sprints` → `at_risk` returns 39 of 41 stories (95%). A list that flags
everything ranks nothing, so:

- **rank** by `points × age_in_current_segment × (1 if in sprint else 0)`, with
  rows in the *same* now-segment grouped under a subhead (`in review · 6`,
  `ready→sprint · 4`);
- **columns**: `story · now segment · age · assignee · why · carried in?`;
- `why` is the first clause of the ticket's own `answer` ("no human review remark
  on its PRs"), never a new sentence;
- **group by owner** toggle, which answers "who is overloaded in this sprint"
  with a count per person rather than a guess;
- rows with **no assignee** sort first under `unassigned` — there is nobody to
  chase, which is a different action from chasing. Until prd/86 lands the field
  is `actor` (`assignee or reporter`), so the column says `assigned?` rather
  than claiming an owner.

## 7. The sprint Gantt — the same component, a different axis

The epic page's `storyGantt` (prd/84), with `x = sprint day 1…N` instead of
calendar time:

```
 day      1    2    3    4    5    6    7    8    9(now) 10 … 15
 58511    ████████████████████▓▓▓▓▓░░░░░░░░░███████░░░░░░░░░░
 58509    ██████████████████████████████████████████▒▒▒▒▒▒▒▒▒
 58510    ██████████████████████████████████████████████████  (not started)
```

- Segments are clipped to the sprint window; the part of a story that predates
  the sprint is a **grey lead-in** (it is why the story arrives late), and the
  part after `now` is hatched.
- Rows whose membership `at_start = false` carry an **adopted** tick at their
  adoption day.
- Done rows collapse to a single green tick at their done day (a sprint board
  does not need the history of finished work); a "show done" toggle expands them.

## 8. Carry-over, in and out

Two columns, counts and keys: **carried in** (`carried_in`, from earlier sprints,
with their first sprint) and **will carry out** (open stories now, with the
segment they are stuck in). This is the sentence a DM says: "we took in 4 from
S352 and 7 of these 39 will move on".

## 9. History strip

The last 12 sprints as small bars: delivery share (`done_by_end / stories`),
committed vs adopted stacked, and a **refusal mark** where the forecast cannot
run. Click switches the view; the full list (136) is a scrollable rail with a
number search. No card wall.

## 10. Data

| element | source | status |
|---|---|---|
| scope, committed/adopted, `added_after_start` | `/api/sprints` → `sprints[]` | **available** |
| adoption date per story | `/api/ticket/<story>` → `sprints.memberships[].added` | **available** (one call per row; use the `added` field on the sprint row where present) |
| done / done_by_end / late / never / unmerged | same | **available** |
| planned vs actual end, `length_outlier` | same | **available** |
| at-risk rows with reason | `/api/sprints` → `at_risk` | **available** |
| forecast + its refusal | `/api/forecast?target=sprint:<id>` | **available** |
| carry-over in/out | `carried_in` / `carried_out` | **available** |
| per-story segments (the gantt) | `/api/ticket/<story>` per row, or a new `/api/sprint/<id>` payload | **gap** — 41 calls; add one payload like prd/84's `/api/epic/{key}` |
| assignee, and `unassigned` as a state | `actor` today (`assignee or reporter`, conflated); prd/86 splits it | **available / prd/86** |
| remaining estimate | — | **missing** (burn-up is done-vs-total, never "remaining work") |
| sprint goal text | `goal_class` (closed vocabulary) | **by design** (prd/02) |

## 10b. Graceful absence

Same rule as prd/84: the surface ships before prd/86/87 land, so
`assignee`/`owner_kind`/`links` are optional. Without them the risk table's owner
column says `actor` with its honest label; without `links` there is no
"waiting outside the sprint" claim. A sprint whose `dates_known` is false renders
with its numbers and a single "dates unknown" note rather than a broken axis. A
pre-85 fixture must render the page with no exception and no `null`/`NaN`.

## 11. Honesty

- **Stories, not points**, as the headline; the points toggle states why.
- **Adopted ≠ committed** is a fact with a date; never folded into one number.
- **Forecast refuses** below 8 weeks; the refusal is the tile.
- **`done_by_end` on an active sprint** means "done at the snapshot" and says so.
- **Long sprints** are shown (`days` vs `planned_days`), not normalised away.
- **Carry-over is counted, not inferred**: `carried_in` comes from memberships
  across sprints, not from "still open".

## 12. Acceptance

- A sprint with adopted stories shows the staircase step at the adoption date and
  `adopted 11 (27%)` in the head; a sprint with none shows a flat line.
- The forecast tile prints the refusal sentence verbatim when unavailable, and a
  P50/P85 cone when available; there is no in-between.
- The risk table ranks by the stated formula, groups by segment, and puts
  unassigned rows first; every row names a segment and either a person or
  `unassigned`.
- The gantt clips at the sprint window, greys the pre-sprint lead-in, hatches the
  post-now tail, and marks adopted rows at their adoption day.
- Carry-over in/out counts equal the payload's counts (asserted).
- URL `?view=sprint&sprint=<id>` round-trips; the history strip switches it.
- A screen-reader text alternative lists every row as a sentence, and the same
  list backs "copy as Markdown" (a canvas without one is the defect the UI QA
  found on the WIP map).
- Node tests: the ranking formula, the staircase, adoption ticks, the refusal
  path, carry-over equality, and `?view=sprint` parsing.
- No new endpoint is required for P1; `/api/sprint/<id>` is the P2 that removes
  the 41-call fan-out.

## 13. Non-goals

Editing or moving stories between sprints (read-only product), a team-velocity
forecast across sprints (that is Trend + prd/60), a per-person capacity model
(no capacity data), and any Jira write-back.
