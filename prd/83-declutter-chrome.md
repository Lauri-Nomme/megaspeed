# 83 — Declutter the chrome: say it once

Status: **implemented (v0.29.0).**

## Problem

Every view opens with the same 300–400 characters of environment text, then
repeats a units line, then (on some views) a definitional footnote that restates
the same thing again. The information is correct and it is the same information
on every page; a reader learns it once and then reads it forever.

Measured on the live app (v0.25.3, 1600×1000, per view, `document.body.innerText`):

| view | tenant shown | "business hours" | "1 d = 8 h" | provenance line | meta line | body text |
|---|---:|---:|---:|---:|---:|---:|
| Delivery | 4× | 3× | 1× | 1× | 297 ch | 14,575 ch |
| Timeline | 4× | 3× | 1× | 1× | ~430 ch | 33,196 ch |
| Blocking | 4× | 3× | 2× | 1× | 399 ch | 15,154 ch |
| Queue | 4× | 2× | 1× | 1× | 335 ch | 6,979 ch |
| Rules / Policy / Sources | 4× | 2–3× | 1× | 1× | 300–400 ch | — |

The tenant is also in the picker at top-left and again in the live status at
top-right. The dataset counts (81,119 events · 2,574 PRs · 16,605 commits) appear
in the provenance line **and** in the sidebar footer. The sidebar footer carries
the same counts as the header.

The cost is not cosmetic: at 1600×1000 the Delivery list spends its first
2–3 lines on text that never changes, and the one number that *does* change the
reading (the snapshot is **6 days old**) is buried mid-sentence between the
tenant name and a commit count.

## Principle: three tiers, one home each

| tier | what | where | how often |
|---|---|---|---|
| **T1 — session context** | tenant, snapshot age, hours mode, `1 d = 8 h`, dataset counts, dropped-PR counts, read-only/pseudonymised | a **context panel** (ⓘ in the topbar, next to the density control) + the Sources page for the full story | once per session; the panel is the single source |
| **T2 — view facts** | cohort n, censoring, aggregation level, fallback, window | one line directly under the page head, **≤ 90 characters**, only the claims that change *this* view's reading | once per view |
| **T3 — element facts** | a card's denominator, "no benchmark (n<10)", "x of y events", "≈ estimate" | adjacent to the number, in the existing compact form | per element, never a sentence |

## Rules

1. **If a string appears on more than one view, it is not a card's job.** It
   belongs to T1 or T2.
2. **Chrome sentences are ≤ 90 characters.** The long form moves to the context
   panel with the **same text** — relocation, never deletion (prd/10 honesty).
3. **The tenant is shown once per screen: the picker.** Not in the status
   readout, not in the meta line, not in the sidebar.
4. **Units are stated once per session.** A view may show a unit only where its
   clock differs from the session default (Timeline's canvas is calendar time
   while its table is business hours — that one stays, in short form).
5. **Nothing prd/10 or prd/63 requires is deleted.** Fallbacks, censoring,
   "cohort too small", "≈ estimate" all survive: T2 if they change this view,
   T1 if they are context. `#route-notice` stays inline and immediate — it is an
   *event*, not context, and it must never move behind a click.
6. **Footnote budget:** ≤ 1 per view; ≤ 3 on the views that define novel metrics
   (Rules, Sources).
7. **A relocation stays reachable.** The context panel is keyboard-focusable,
   every moved string keeps its `aria-describedby` link to the element it
   qualifies, and the text stays in the DOM. A test enumerates the moved strings
   and fails if one is gone.

## Per-view inventory and disposition

### Every view

| element | today | disposition |
|---|---|---|
| `#provenance` | `demo-tlla · Snapshot from 6 calendar days 16 h ago: 81119 events, 2574 PRs in the dataset, 16605 commits · hans, 8159 PRs without a ticket key dropped` | tenant → picker only; counts and drop counts → T1 panel; **snapshot age → a small chip** (`snapshot 6 d old`, warn tone when > 24 h), because staleness changes the reading |
| `#timebasis` | `business hours · 1 d = 8 h` | T1 panel. A view shows a unit only on a clock mismatch (Timeline canvas) |
| topbar right | `live 40,000 of 81,119 events loaded · demo-tlla` | drop the tenant; keep `40k/75k loaded` **only** while the load is partial (a real censoring fact), else `live` |
| sidebar footer (`#nav-count`) | `81119 events · 2574 PRs` | counts → T1; keep only the build identity (`v0.25.3 · 6e4152ac`, prd/32) |
| `#route-notice` | one line, fallback explanation | **unchanged** — inline, immediate |

### Delivery list

- Bottom footnote repeats the units and the impact formula
  (`impact = dependents × current wait (±)`); the formula moves to T1, the
  caveat "shared parent/epic keys are excluded, a PR counts once" stays in short
  form (it changes the count).
- The "Done in Jira, PR open" caption is a full sentence per section; keep one
  short line, the definition to T1.
- **Content bug surfaced by the clutter:** `WHO OWES —` renders a dash. A dash
  reads as *missing data*; it means **unassigned**. Say `unassigned`. (This is
  the row that shows the epic's oldest wait and gives nobody to chase.)

### Timeline

`#honesty` carries four claims in one comma chain: aggregation level, censoring,
`8950 of 40000 events in view`, canvas-vs-table units, and `only the newest 40k
of 75.3k loaded`. Keep the two that change the reading — censoring and the
40k cap — in one ≤ 90-char line; the aggregation level and the unit mismatch go
to T1 (or to a `2 h buckets` chip next to the zoom control, where it belongs).

### Blocking map

The meta line and the panel note both explain person-hours and both state
`1 d = 8 h`. Keep **one** short line: "person level charges every concurrent
holder, so it exceeds the role total". Units and the edge definition → T1.

### Queue / Aging

`Ages are business hours on the holder’s calendar; a person on vacation accrues
none` — the *calendar* part changes the number (it is why some waits look short),
so keep it; drop the parenthetical unit restatement.

### Rules / Policy

Rules carries two definitional footnotes (`%C&A` and the rework proxy). The
rework-proxy note is the *honesty* one ("not DORA's rework rate: this store has
no deploy or incident data") — keep it. `%C&A`'s definition moves to the card's
ⓘ. Policy's "predictions, not measurements" stays: it is the whole caveat for a
simulated number.

### Sources

**Keep it as it is** — this page's job *is* provenance, and it becomes the
canonical target the context panel links to. Its three paragraphs are the one
place where the long form belongs.

### Ticket page

`timestamps are UTC · durations are business hours on the team calendar` appears
in the page footer and again inside both Markdown exports. The page keeps one
short version; **the exports keep the long form** (a pasted export must stand
alone).

## Cross-check with the UI QA (`docs/qa-ui-2026-11-28.md`)

The browser QA found four *noise* defects that belong in this PRD (the rest are functional
gaps, below):

- **Blocking map:** single-line rows render **178 px** tall (measured), and `WIP now` appears
  **3 times** in the DOM — a duplicated header. Both are pure noise: the table's density hides
  the data it exists to show.
- **"Blocked" is overloaded.** Delivery says `Blocked 0 / Nothing blocked — good`, while 7 of
  8 rows are waiting on a person; the Blocking map means dependency-blocked, the Queue means
  person-waiting. The definition appears **only in the empty state**. One word, three meanings:
  name the kind (`dependency-blocked` vs `waiting on X`) or pick one and say so in T2.
- **`WHO OWES —`** (already in this PRD) — a dash where "unassigned" is meant.
- **Epic child table:** the `CYCLE` column prints the identical censored `23 d 2 h` for all 11
  open stories. Honest, but it distinguishes nothing; show the *current segment* or nothing.

Out of scope here, and the honest headline of that QA pass: **there is no epic-level or
sprint-level status surface** — 71 epics, no index; the active sprint is card 103 of 134 inside
Timeline, and the only "who owes what" table sits 5,417 px down. That is a functional gap, not
chrome, and belongs in its own PRD (84).

## Acceptance

Measured on the running app, per view (the same probe that produced the table
above):

- `#meta` text ≤ **120** characters (today 297–399).
- tenant occurrences in `document.body.innerText` = **1** (the picker) — today 4.
- `business hours` ≤ 1 per view, and only on the clock-mismatch views;
  `1 d = 8 h` = 0 outside the context panel.
- dataset counts (`81119`, `2574`) ≤ 1 per view — today 3.
- The snapshot age is visible without opening anything, with a warn state past
  24 h.
- Every relocated string is still in the DOM: a test enumerates them
  (provenance, unit line, drop counts, impact formula, `%C&A` definition) and
  fails if one disappears, with `aria-describedby` pointing at the element it
  qualifies.
- `#route-notice` behaviour is unchanged (one line, inline, immediate).
- `tests/`, `app/test`, `scrape/tests` green; no API, analysis or store change.

## Risks

- **Honesty regression** — mitigated by rule 5 and the relocation test: the
  words move, they do not vanish.
- **A screenshot loses the caveats** — accepted, and covered by the exports
  keeping the long form; a DM who pastes a number into a deck still gets the
  caveat in the copied Markdown.
- **Discoverability of the ⓘ** — it sits beside the density control (a control
  the same reader already uses), is keyboard reachable, and carries a
  `title`/`aria-label` with the one-line summary.

## Non-goals

No visual redesign, no new views, no change to scope/timeframe/density/theme
controls, no change to what any view measures, and no change to the Sources
content.
