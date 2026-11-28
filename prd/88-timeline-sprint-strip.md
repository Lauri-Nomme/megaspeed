# 88 — The Timeline sprint strip: bound by the timeframe, collapsible, with LOD

Status: **implemented (v0.26.0).**

## Problem

`app/sprints.js:sprintStrip()` renders **every** sprint in the store, ignoring the
page's timeframe:

- **136 rows, 5,691 px** of card list on Timeline;
- the **active** sprint is card **103** — you scroll past 102 finished sprints to
  reach the one sprint that is not history;
- the forecast card, which answers the page's actual question, is above this wall
  and pushed off-screen by it;
- the same wall appears on any timeframe: `1w`, `1q` and `All` all render 136
  rows, so the timeframe control visibly does nothing to this block.

The cards themselves are good (scope, done-by-end / late / never, carry-over).
The defect is that the strip is **not windowed** and **not collapsible**.

## 2. Window the strip

`sprintStrip(data, {window: {from, to}, focus, …})`:

- render a sprint when its `[band_start, band_end]` **intersects** the visible
  window (`from`/`to` in ms; a missing bound is unbounded);
- **always include** the active sprint, and the `focus` sprint (the one selected
  by the row/lens) even when it falls outside the window — a lens that is on
  screen must be explained on screen;
- sprints that intersect the window but have **no stories in the current scope**
  are **dimmed, not hidden**, with the reason in one word (`out of scope`). The
  honesty rule: the sprint exists in this timeframe; the scope excludes it;
- a boundary row above and below: `‹ S343 earlier` / `later S354 ›` when sprints
  exist outside the window, so the strip is a windowed view and not a lie about
  the dataset.

## 3. Collapse

- A header row: `Sprints in this window · 6 · S349–S354` with a chevron.
  `aria-expanded`, keyboard operable, no `<details>`-only fallback (the strip
  carries links).
- **Collapsed by default when the windowed row count exceeds 8.** At the default
  `1q` window that is ~6 rows, so the default experience is "visible"; `All`
  opens collapsed with the density strip (§4).
- The expanded/collapsed choice is remembered per browser (a preference, like
  density) and mirrored as `?strip=open|closed` so a shared link shows the same
  page.

## 4. Level of detail

Two representations, chosen by the number of **windowed** sprints:

| windowed sprints | representation |
|---|---|
| ≤ 20 | one card per sprint, as today |
| > 20 | a **density strip**: one row, one 10 px bar per sprint, height ∝ story count, colour = delivery share (the existing palette), with the **active** sprint and the `focus` sprint expanded as normal cards underneath. Hover/focus a bar → `S352 · 43/87 done · 7 adopted`; click selects it (the existing lens behaviour) |

Cap: the expanded cards inside a density strip are ≤ 3 (active + focus + the
hovered/selected one), so `All` never re-creates the wall — a hard ceiling of
~220 px for the whole block.

### 4b. A data defect is a chip, not a card

`length_outlier` alone is **not** the test for "ignore this object". On the live
store **11** sprints carry that flag and **10 are real** — `S352` is flagged
(33 days against a 28.6-day cohort) and it delivered 61 stories. Demoting every
flagged sprint would have turned the sprint that just closed into a chip.

The defect shape is narrower: **`length_outlier` and no sprint number and no
stories and a window longer than a quarter**. On the live store that is exactly
one object (`458 days`, no number, 0 stories) — the import could not date it.
It renders as a named, selectable chip (`length outlier · 458 d · 0 stories`) in
the same group as the dateless sprints, it is excluded from the card count, the
header range and the density bars, and an **open** sprint is never demoted (the
sprint you are in stays a card whatever its length).

Without this, `1q` showed 8 cards and the header range started a year early
(`S5800–S353`); with it, 7 cards and `S347–S353`.

## 5. What must not change

- The canvas **sprint bands** and the lens/filter behaviour (`sprintBands`,
  `sprintScopeLine`) are untouched: this is the strip below the canvas.
- The forecast card stays above the strip and is never inside the collapse.
- `app/ticket.js:sprintStrip` (a story's own sprint history) is a **different**
  function and is out of scope.
- The scope disclosure line (`sprintScopeLine`) stays visible when collapsed: a
  collapsed block must not hide how many stories were committed outside a sprint.

## 6. Acceptance

- Default `tf=1q`: ≤ 6 rows, active sprint among them, no scroll needed to reach
  it.
- `tf=All`: collapsed by default, density strip + at most 3 expanded cards, total
  block ≤ 220 px.
- `tf=1w`: 1–2 rows.
- Switching the timeframe re-windows the strip without a reload (the same render
  path), and the URL keeps `tf`.
- A sprint outside the window that is `focus`ed stays visible with a `‹outside
  the window›` marker.
- Collapse state persists across reloads and is honoured from `?strip=`.
- Keyboard: the header toggles with Enter/Space (`aria-expanded`), bars are
  focusable with a label, and the selected sprint is announced.
- Screen reader / text alternative: collapsed state summarises "12 sprints in
  this window, S343–S354; 3 outside the window".
- Node tests (`app/test/sprints.test.mjs`): intersection filtering, active
  always present, focus always present, dim-not-hide rule, the > 20 threshold,
  the ≤ 3 expanded cap, collapse default at > 8, and `?strip=` parsing.
- Robustness: a sprint with `dates_known: false` (no usable band) is **always
  listed** at the window's edge rather than silently dropped — an unknown date
  must not hide a sprint; an empty `sprints` list renders no header at all; a
  window with no intersecting sprint shows the two edge anchors and the active
  sprint.

## 7. Non-goals

No redesign of the cards, no change to what a sprint card measures, no change to
the canvas bands, and no new endpoint — `/api/sprints` already returns every
sprint and the window is a client-side filter.

## 8. Why this is its own PRD

It is a one-file change in a pure module with its own tests, it is independent of
the epic/sprint surfaces (prd/84, prd/85), and it removes the single worst
scrolling experience in the product. It can ship before, after or beside them.
