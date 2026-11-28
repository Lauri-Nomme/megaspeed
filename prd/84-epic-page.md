# 84 — The epic page: a story Gantt, and a "now" column

Status: **implemented (v0.27.0).** Deferred by design: the `blocks` column
(prd/87 data reaches the payload; the consumer is a later unit), a "since I last
looked" marker, and titles inside the Gantt (prd/80's client-only rule).

## Problem

An epic is the unit a delivery manager actually manages, and today it is a stub:
`/api/ticket/<epic>` returns `kind: epic` with a one-sentence refusal ("an epic is
a parent grouping… open a child story"), and the page renders a child table whose
`CYCLE` column prints the **identical censored `23 d 2 h`** for all 11 open
stories. There is no owner, no sprint, no dependency, no risk and no visual: the
epic cannot be read as a whole.

The store already holds everything the page needs except two things, both
scheduled (see §7):
each child's boundaries (created → ready → sprint → started → PR open → first
review → approval → merged → done), its points, its assignee, its sprint
memberships, its PRs with rounds and sizes, and a cohort benchmark per child.

## The questions the page must answer

A delivery manager or the epic's lead, in the order they ask them:

| # | question | answered by |
|---|---|---|
| 1 | What is this epic, and how big is it? | head: state, created, stories/points done vs total |
| 2 | **Where is each story in its life, and how do they overlap?** | the **story Gantt** (§4.2) |
| 2b | Who owns the epic, and is it unassigned? | head: owner chip (assignee, per prd/86), `unassigned` otherwise |
| 3 | **What is stuck right now, for how long, and who owns it?** | the **now column** (§4.2) + the risk table (§4.5) |
| 4 | Where does the epic's time go in aggregate? | the two-bar decomposition (§4.3) |
| 5 | Is it accelerating or stalling? | burn-up (§4.4), only when the data supports a rate |
| 6 | What has merged but is not closed, or closed without merged code? | §4.6 |
| 7 | Is the review churn normal for this repo? | review inset (§4.7) |
| 8 | What changed since I last looked? | the "since" marker on the now column + burn-up slope |
| 9 | Which epic should I look at first? | the Epics index (§4.1) |

## 4.1 Entry point: the Epics index

71 epics exist and none is listed. A portfolio table under **React → Epics**:
one row per epic with `key · (title) · stories done/total · points · open in active
sprint · oldest current wait · state`. Sortable; default sort = **open points ×
oldest wait** (the trouble score). Row click → the epic page. Memory is per
tenant; no extra endpoint — `/api/objects?type=EPIC` plus one `/api/ticket` per
visible row is too many calls, so the index needs a small aggregate endpoint
(`/api/epics`) or a cached rollup; see §7.

## 4.2 The story Gantt (the centrepiece)

```
┌─ DEMO-56715 ─────────────────────────────────────────── epic · open · created 9 Sep ─┐
│ 17 stories · 38 pts · 6 done (12 pts) · 11 open · oldest wait 23 d · cohort ×0.9      │
├──────────────────────────────────────────────────────────────────────────────────────┤
│            S352 ░░░░░░░░░░░  S353 ░░░░░░░░░░░░  S354 ░░░░░░░░░░                      │
│            10 Oct           13 Nov            27 Nov          │ now                   │
│  STORY      ├──created──▸ready─▸sprint─▸work─▸PR─▸rev─▸merged─┤ NOW                    │
│  DEMO-58511 ▌███████████▓▓▓▓▓░▒▒▒▒░░░░░░░░░███░░░░░░░░░░░░░░ │ in review 3 d  FuSu ● │
│  DEMO-58509 ▌█████▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▒▒▒░░░░░░░████████───────── │ ready→sprint 14 d FuSu ●│
│  DEMO-58510 ▌███████▓▓▓▓▓▓▓▓▓▓▓▓▓▒▒▒░░░░░░░░░░░░───────────── │ not started 9 d  FuSu ● │
│  DEMO-58519 ▌░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░───────────── │ unmeasured 39 d  —     │
│  ── done ──────────────────────────────────────────────────────────────────────────── │
│  DEMO-57507 ▌███████▓▓▓▓▓▒▒▒▒███████░░░░███░░███────────────── │ 275 h  ×0.31         │
└──────────────────────────────────────────────────────────────────────────────────────┘
   ██ waiting   ▓▓ committed   ▒▒ work   ██ review   ░░ unmeasured   ▒▒ hatched tail = censored
```

- **One row per story**, default order: **open first, by age in the current
  segment (oldest at the top)**, then done stories by close date. Toggles:
  creation order (shows the batch intake), points, state.
- **x = calendar time.** Default span = epic created → now + 2 weeks of slack.
  Zoom presets: *epic*, *quarter*, *last 30 days*. Weekly ticks; sprint bands
  alternate in the background with `S<n>` labels; a **now** line at the snapshot.
- **Segments come from the child's `boundaries`**, drawn in the ticket page's own
  colours (`SEGMENT_PHASE`), so a bar here and a bar on the ticket page mean the
  same thing. An absent boundary is a **1 px dotted line**, not a 74 px block
  (the ticket page's current bug, see prd/83).
- **Censored tail**: hatched from the last measured boundary to `now` — never
  painted as a phase.
- **PR ticks** under the row baseline: open = hollow, merged = filled, declined =
  ✕, spanning open→merge; hover gives `DEMO/widget#11030 · 3,867 lines`.
- **The now column** (pinned right, ~220 px, does not scroll horizontally):
  `segment · age` for open rows, `cycle h · ×multiple` for done rows, then the
  assignee, then a risk dot (●) when the row is in the active sprint and its age
  exceeds the cohort median for that segment. This column is the page's answer to
  "what do I chase"; it is the only column that is always visible.
- **Row click** → expand inline (the ticket's boundary chips); **↗ / double
  click** → the ticket page. **Segment click** → the ticket page anchored to that
  segment.
- **Keyboard**: the Gantt is a focusable grid; ↑/↓ moves rows, ←/→ moves between
  segments, Enter opens. Each row exposes an `aria-label` sentence
  ("DEMO-58511, open, in review for 3 days, assignee FuSu"), because a canvas has
  no text for a screen reader (the existing WIP canvas has this defect).
- **Rendering**: SVG below 80 rows (crisp text, real focus targets), canvas above
  it with a virtualised window. 17 rows today; the design must not assume 17.

## 4.3 Time decomposition — two bars, deliberately

```
sum of story-hours   ████████████░ created→ready 647 h (36%)
                     █████████ ready→sprint 557 h (31%)
                     ████ review 267 h (15%)  ███ committed 202 h (11%)
                     ██ work 112 h (6%)   · 1,821 h measured of 2,918 h elapsed
wall-clock epic span █████████████████████████████████████████████ 2,918 h · 88 d
```

The two bars exist to stop the classic error: story hours **overlap** (six PRs
serve two or three stories here), so summing them overstates work and understates
elapsed. Showing both, with the gap labelled, makes the difference legible
instead of a footnote nobody reads. Each segment shows `n` measured.

## 4.4 Burn-up — only when it is honest

Cumulative **points done** against time, with the sprint bands and a projection
from the epic's own measured rate. Rules:

- projection needs ≥ 8 completed stories **and** ≥ 4 weeks; otherwise the tile
  says "not enough history to project" (the same rule `/api/forecast` already
  applies — it refused at 3 weeks today).
- no target line is drawn: **the store has no epic due date** (§7). The line
  would be an invention; a dashed "at this rate, done by …" with its n and its
  spread is honest, a target is not.
- stories-vs-points toggle, because points do not track time in this store
  (r ≈ −0.05, measured) — the default is **stories**, and the toggle says why.

## 4.5 At-risk table (below the Gantt)

Columns: `story · now segment · age · assignee · sprint · why · last event`.
"It" is ranked by (in active sprint) × age in the current segment. `why` is the
first clause of the ticket's own `answer` ("the sprint boundary is missing"), not
a new sentence invented here. **No "blocks N" column**: story-to-story
dependencies are not in the store (§7) — a fabricated critical path is worse than
none.

## 4.6 The two inverse gaps

Two small sections, each a count and a list:

- **merged but not closed** — a story state `open` whose PRs are merged (three
  here). The epic's progress reads worse than shipped code.
- **closed without merged code** — state `done`, no merged PR (the ticket view
  already computes the unmerged share of the change).

## 4.7 Review inset

A compact strip: rounds-per-PR histogram, median PR size against the 400-line
cap, median first-review, and the epic's mean multiple of the cohort. Every
number with its n. This is where "twice the team's churn" becomes visible rather
than asserted.

## 7. Data: available, and the three gaps

| element | source | status |
|---|---|---|
| per-child boundaries, points, cycle, census | `/api/ticket/<epic>` → `epic.stories` + one `/api/ticket/<story>` per child | **available** (17 calls; cache per store version) |
| assignee | `/api/ticket/<story>` → `story.assignee` | **available** |
| sprint memberships, at_start | `/api/ticket/<story>` → `sprints.memberships` | **available** |
| PR size / rounds / merge | `/api/ticket/<story>` → `prs` | **available** |
| cohort benchmark per child | `epic.stories[].cycle_benchmark` | **available** |
| **epic owner** | the EPIC object's `actor` (`assignee or reporter`) | **available, but conflated** — prd/86 splits `assignee`/`reporter` and adds `owner_kind`, so the page can say *unassigned* instead of naming the reporter |
| **epic target window** (`target_start` → `target_end`) | — | **prd/86** (probed on the live site: `customfield_17802`/`17803`, present on epics *and* stories; `target_changed` history) |
| **story → story dependencies** | `/api/blocking` is person/role only; `level=ticket` is rejected | **prd/87** (issue links with a closed class) |
| one call per child | — | 17 calls today, 100+ later → needs `/api/epic/{key}` (one payload, cached) |

The page **must render with whatever is present and state the rest once**, not a
dash per row:

- **owner** — show the assignee when `owner_kind = assignee`; when the ticket is
  unassigned, say **`unassigned`** (with the reporter as secondary context).
  Until prd/86 lands, the field is `actor`, which is `assignee or reporter`, so
  the page must label it "owner (assignee or reporter)" rather than pretend.
- **target window** — until prd/86 lands: no band, no chip, no `—`. Once it
  lands, the epic's own `target_start → target_end` is a **band** across the
  whole Gantt (not a single line), and each story's own target window is a thin
  band inside its row — the actual segment bar sits *inside or over* the plan,
  which is the comparison a reader makes without arithmetic. No "on track"
  verdict is added: that would need a forecast the store does not always have.
- **dependencies** — no `blocks` column until prd/87 lands; then the at-risk
  table gains "blocks N / blocked by N" with the same censoring rules.

## 7b. Graceful absence — the page must work on today's store

The epic page ships **before** prd/86 (owner split, target) and prd/87
(dependencies) reach the store; Monday's re-scrape is the first store that has
them. Therefore every element is gated on the payload, never assumed:

| missing | the page does |
|---|---|
| `assignee` / `owner_kind` (pre-86 store) | renders the owner cell from `actor` **labelled** "owner (assignee or reporter)", or omits the cell entirely — it never says `unassigned` without `owner_kind` |
| `due` (pre-86) | no target line, no "target" chip, no empty column, no `—` |
| `links` (pre-87) | no `blocks` column, no dependency panel, no `0 dependencies` |
| a child's boundaries (pre-existing, common) | dotted line + `unmeasured` in the now column (already required) |
| all of the above | the page equals today's epic page plus the Gantt — nothing else changes |

A test renders the page from a **pre-84 fixture** (no `due`, no `assignee`, no
`links`, no `owner_kind`) and asserts: no exception, no `null`/`undefined`/`NaN`
in the text, no target line, no blocks column. The same fixture with the fields
present asserts they appear. Additive data, additive UI.

## 8. Performance and reuse

- One shared **`storyGantt`** component (pure: `rows`, `window`, `bands`,
  `now`, `order` → geometry + labels), used by the epic page, the sprint page
  (prd/85) and — in single-row form — the ticket page. Three surfaces, one
  component, one test suite.
- `/api/epic/{key}`: one payload = the epic + each child's boundaries, points,
  assignee, sprint memberships, PR summary. Bounded like `_ticket_payload`, cached
  per (store version, key). The 17-call fan-out is not acceptable at 100 children.
- 80-row SVG budget; canvas + virtualisation above it; the now column is sticky,
  the header sticky, no reflow on hover.

## 9. Acceptance

- An epic with open and done children renders one row per child, with segments
  matching `/api/ticket/<child>` boundaries within 1 px per day, and the now
  column naming segment, age and assignee for every open row.
- A child with a missing boundary shows a dotted line and `unmeasured` — never a
  zero-width bar and never an invented phase.
- The censored tail is hatched and the tooltip says "no measured boundary after
  X".
- The two bars disagree on purpose; both carry `n` and the overlap sentence.
- The owner is rendered as `unassigned` when there is no assignee — never as the
  reporter — and the label says which field it is until prd/86 lands.
- No target band and no dependency edge is rendered until prd/86 / prd/87
  supply them; the gap is stated once, not per row.
- A target window with only one end present draws a single edge marker, never a
  band from an invented bound.
- Keyboard: ↑/↓/←/→ traverse rows and segments; every row has an `aria-label`
  sentence; the Gantt exposes a text summary (a `<details>` list) for screen
  readers and for "copy as Markdown".
- Node tests: ordering rules, segment geometry from boundaries, censored tails,
  the risk-dot rule, the "no projection below 8 stories" rule, the text summary,
  and the absence of `blocks`/`owner`/`target` fields in the payload path.
- `/api/epic/{key}` returns in the same envelope style as `/api/ticket` and is
  cached; the fan-out path is gone.

## 10. Non-goals

Editing anything, a Jira write-back, a dependency graph (no data), a portfolio
burndown across epics (prd/85 owns sprints; a program view is a later PRD), and
any free-text title storage (prd/80's rule: titles come from the browser, not the
store — if the titles feature is on, the Gantt rows may show them as a client-side
label and nothing else).
