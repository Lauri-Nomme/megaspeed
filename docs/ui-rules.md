# UI rules — the cross-cutting requirements every page owes

**Read this before implementing any UI change in this repo.** A PRD describes a
page; these rules describe what *every* page owes regardless of its PRD. They
exist because a page can satisfy its own PRD and still be wrong in the same way
as the last one: keys without titles, an in-page backlink beside a location bar,
a chart you cannot read a value from, a sort that only goes one way, a toggle
you cannot see the state of.

Each rule states what it forbids, what it looks like when satisfied, and **how it
is tested**. A rule without a test is a suggestion; these are requirements.

---

## UI-1 — A ticket key never appears without its title

**When titles are on** (prd/80: the browser-local cache, `state.titles`), every
place that renders a ticket key renders the title too: Gantt row labels, page
heads, list cells, chips, inline mentions. When titles are off, output is
byte-identical to a store with no titles.

- **Inline, never widening**: the label is clipped to the width the column
  already had (ellipsis), so a title can never resize a table or a Gantt.
- **Common prefixes are stripped, auto-detected**: if ≥ 60 % of the visible
  titles share a prefix ending at `:` / `-` / `|` / `—` (≥ 3 chars), strip it
  (`extLoad: Fix the retry` → `Fix the retry`). Never a hand-maintained list.
- **Hover/focus shows the full title** through the same popover the ticket page
  uses (`wireTitlePopover`, keyed by `data-ticket`); the element also carries a
  native `title` with the full text.
- The **epic/sprint page head** shows it too: `DEMO-56715 · Extend the loader`.

**Tested by**: node tests on the label builder (prefix stripped, truncated to the
same character budget, `data-ticket` present), and a harness check that a row
label's width is unchanged with titles on vs off.

## UI-2 — One location bar, no in-page backlinks

The YAH bar (prd/48) owns "where am I": `<dataset> · <view> · <entity> · <PR>`.
It must register **every** page's entity — ticket **and epic and sprint** — as a
level with its own href (`dataset · Epics · DEMO-56715`,
`dataset · Timeline · S353`). The first level is a *dataset* level, not the tenant's
name repeated: UI-6 says the tenant is named once, in the picker, so that segment
reads `dataset` with the tenant's href. A page that adds its own `← back to X`
link next to the YAH bar is a duplicate; remove it. Deep pages are reachable
upward through YAH.

**Every level routes by its own `href`.** A crumb is a link, not decoration: the
click handler reads the level's serialized route instead of re-deriving it from
`state`, and the *view* level of an entity page points at the owning list
(`epic → epics`, `sprint → timeline`), never at the entity view without its id —
so the crumb that says `Epics` lands on the portfolio, and the one that says
`Timeline` lands on the timeline with that sprint as its lens. A level whose
click does nothing — measured on v0.32.0 for the `Epics` crumb on an epic page,
which re-opened the epic it sat on — is a violation, not a cosmetic gap.

**Tested by**: `yahPath` unit tests for each entity kind; a harness test that
clicks **every** crumb on the ticket, epic and sprint pages and asserts the URL
changes (and lands on the expected view); a source guard that `yahJump` routes
by href (so no `data-yah` level can lack a handler); plus a guard that no view
module renders a `← …` backlink.

## UI-3 — Every visual exposes its values

No chart, bar, sparkline, burn-up or Gantt segment may show a shape without a
readable value.

- **SVG charts** (line, burn-up, Gantt) give the values on hover **and** keyboard
  focus, with the exact numbers and their unit (`scope 61 pts at 27 Nov · done 38
  of 61`); a line chart additionally offers the crosshair (UI-14).
- **Canvases** (the timeline, the WIP map, the blocking map) are not required to
  expose per-datum focus — a raster has no focusable datum. They owe a
  **one-keystroke text twin** instead: the canvas is focusable, its label names
  what it draws and says the values are in the text view, and Enter/Space opens
  the twin and focuses its summary. One line per item.
- Either way the `<details>` text table repeats the values and an element with no
  text alternative is a defect even if the picture is pretty.

**Tested by**: node tests that each visual's builder emits a `<title>`/tooltip
per data point and that the text alternative has one line per point.

## UI-4 — Sortable means toggleable, and typed

A sortable column is a `<button>` in the `<th>` with `aria-sort` cycling
`ascending` ⇄ `descending` (**never stuck at descending**), and the comparator is
**typed**: ticket keys compare by project then **numeric** id (`DEMO-9` before
`DEMO-10`), dates by timestamp, numbers numerically, text with a collator.

**Tested by**: unit tests per comparator (`DEMO-9 < DEMO-10`) and a test that a
second click flips `aria-sort`.

## UI-5 — Every toggle shows its state

`aria-pressed` is necessary and not sufficient: a toggle must be **visibly**
different when on (background, border, or accent — not only its tooltip). This
covers `Tt` (titles), theme, density, and every page-level toggle.

**Tested by**: a node test that the state class is toggled, and a harness check
that the computed background differs between on and off.

## UI-6 — Say the environment once (prd/83)

Tenant, snapshot age, hours mode, units and dataset counts are stated once per
session (the context panel), not repeated in every view's meta line. A view keeps
only what changes *its* reading (censoring, cohort n, a clock mismatch).

**Tested by**: the measured acceptance in prd/83 (`#meta` ≤ 120 chars, tenant
once per screen, `1 d = 8 h` only in the panel).

## UI-7 — A number never travels alone

A percentage carries its **n**; a duration carries its **clock** (business vs
calendar); a benchmark carries its **cohort size**; an estimate carries `≈`. If
the data cannot supply the companion, the number is not shown.

**Tested by**: existing conformance tests (`test_a_self_calibrated_threshold…`)
plus the metric-level tests.

## UI-8 — Absent data is stated once, never faked

No `—` repeated down a column for a field the store does not have; say it once
above the table, or omit the column. Never fabricate an owner (reporter ≠
assignee), a target, or a dependency. A pre-ingest store must render the page
without the field, not with a placeholder pretending to be one.

**Tested by**: the "graceful absence" fixtures (prd/84 §7b, prd/85 §10b).

## UI-9 — Keyboard parity

Every interactive element is reachable, activatable (Enter/Space), and closable
(Esc for overlays); focus is visible; the tab order follows the reading order.
Canvas/SVG surfaces always have a focusable, label-bearing fallback.

## UI-10 — Nothing overflows its container

At 1280 and 1600 px, no element's right edge exceeds the viewport
(`getBoundingClientRect().right > innerWidth`), no table clips a column, and long
text ellipsizes with the full value on hover.

**Tested by**: the harness probe `overflow === 0` on every view (already used in
the prd/84–85 reviews).

## UI-11 — Palette discipline

Colours come from the existing tokens (`--cat-*`, `--phase-*`, `--series-*`,
`--info-accent`). A new hex value in a view module needs a reason and a token.

**Tested by**: a source guard on `#rrggbb` literals outside `style.css`/`theme.js`.

## UI-12 — An empty state says what to do

"Nothing blocked" names what blocked would mean and where the setting lives;
"no titles" points at the Titles panel. An empty state is a sentence with a next
step, not a shrug.

## UI-13 — A fact appears once per screen

A page states each fact in exactly one place: the component that owns it. The
page head (`h1` + question) frames the view; a view's own head card (the epic and
sprint pages have one) owns its counts; `#meta` carries only **session context**
(the snapshot chip, prd/83); `#honesty` carries a **caveat the owning component
does not state** — never a copy of `#meta`.

Measured on v0.31.0: the sprint page printed `41 stories` four times (meta,
honesty — byte-identical to meta minus the chip — the head card, and the title
line) and `S353` four times; the epic page printed `17 stories · 6 done` twice in
adjacent lines and again in its head. Both pages set `#meta` and `#honesty` to the
same sentence, which is the specific bug this rule names.

**Tested by**: `#meta` text ≠ `#honesty` text on every view; on `view=epic` and
`view=sprint`, `#meta` is the snapshot chip alone (≤ 60 chars, no story/point
count); a per-view count of the head card's numbers in `document.body.innerText`
is 1 (the card) and not 2+.

## UI-14 — A line chart is read with a crosshair, not by hitting dots

A chart whose only readout is a per-point hover target forces the reader to chase
an 18 px circle, and a keyboard user gets nothing. Financial charting solved it:
the pointer — or ←/→ — selects an **x**, not a point.

- A vertical rule snaps to the nearest sample anywhere over the **plot rect**.
- Each series marks its intersection with a coloured circle; a series with no
  value at that x gets no circle (never interpolate one).
- One readout lists every series at that x, from the **same formatter** as the
  per-point `<title>`, so the two cannot disagree.
- `pointerleave`/`blur` hides it and restores the last-sample marker.
- Keyboard: focus the plot, ←/→ step a sample, Home/End jump, `aria-live` announces
  the readout, Esc clears. The `<details>` table stays as the full alternative.
- Scrubbing must not re-render the chart: move a transform, the circles and the
  text nodes only.

Implemented once (`app/crosshair.js`, prd/90) and used by every line/step chart.

**Tested by**: `crosshairAt` snapping for every sample (± 20 px), marker count and
`cy` per series, the readout string equal to the sample's `<title>`, keyboard
stepping with `aria-live`, and a render counter that does not move while
scrubbing.

## UI-15 — Column widths follow content, not an even split

A table's numeric columns are sized to their content (≤ 10 ch + padding) and the
flexible text column takes the remainder — **at least 40 % of the table**. Short
headers with the full meaning in `title`/`aria-label` (`done` →
"stories done / total stories"), and each numeric cell carries its own
`title` ("16 of 31 stories"). If the budget still starves the text column, merge
two related numerics into one cell rather than clipping a third of the text.

Measured on `view=epics` (v0.31.0): three 250 px columns held ≈ 40 px of digits
each — ~630 px of air — while TITLE, the only long content, was truncated at
250 px. Every table gets this audit, not just that one.

At a narrower viewport a text cell **may** ellipsize — that is the column doing
its job, not a violation — provided every ellipsized cell carries its full value
in `title` (UI-10). The floor is about *budget*, not about never clipping.

**Tested by**: a class → width map in the page's node test, `title`/`aria-label`
on every numeric header and cell, and a title column ≥ 40 % of the table measured
in the harness.

## UI-16 — A filter never pushes the data off-screen

A filter control may not take more room than the thing it filters. When its
inline form does not fit, it collapses to a **summary control with a count**
(`Filters · 16 · 3 off`) and the full set opens in an **overlay** — never in a
block that reflows the page and pushes the chart below the fold.

Measured on `view=timeline` (v0.36.0): the 16-chip activity legend is 100 px at
1600, 126 at 1440, 152 at 1280 and **412 px at 1024** — one chip per row, half the
screen — while the toolbar grows to 425 px.

**Tested by**: `legendMode(width)`, the summary text for 0/3/16 off, the popover
listing every item with its count, `aria-expanded` + Esc + focus return, and a
harness measurement of the toolbar height and the canvas top offset at
1024/1280/1600.

## UI-17 — A control changes something

Every interactive control, operated once, must change at least one of: the URL,
the rendered data, or a visible state — and must leave no other control or banner
describing the old state. A control that looks dead is a defect even when the
underlying data is fine, and a thrown exception inside a handler is the extreme
case of it.

**Why it exists.** The scope select on the Queue page threw
`ReferenceError: streamIsQueue is not defined` (`main.js` called an export it
never imported). The select changed, `setScope` aborted before `syncUrl`, and the
banner still read "Scope person LaNo" — from the outside: "clicking everything
does nothing". No test operated a control in a browser.

**Tested by**: a browser matrix that, for every view, operates every control and
asserts (a) no `pageerror`, (b) an observable delta (URL, content hash, or an
`aria-*` state), (c) no stale banner/select value.

## UI-18 — The view is about the window

Everything a view draws or lists must be inside the selected timeframe or
**overlap** it, and the count of items with *zero* presence in the window must be
zero unless the UI says "including carry-over" (or the timeframe is `All`).

**Why it exists.** At `tf=4w` the timeline drew **2,574 PR lanes** and **4,350
story lanes** — every object in the store — against 119 PRs overlapping the
window. The actor lanes were already windowed, so the filter existed; two modes
never used it.

**Tested by**: per-view `*Window(...)` pure functions (lane, row, bar, tile) with
the overlap and in-window-event rules; and a browser check that the drawn count
≤ the windowed count and that the hidden count is stated.

## UI-19 — A tooltip is only on its target

A visible tooltip must correspond to the element under the pointer. Empty space
shows no card — at most a time-only readout — and a background element (a sprint
band, a weekend stripe) is a target only in its own label strip, never across the
plot.

**Why it exists.** The sprint band's hit test covered the entire vertical stripe,
so `S352 sprint · closed BAND …` followed the pointer at **5 of 6** sweep
positions.

**Tested by**: `hitTest(x, y, layout)` as a pure function (mark beats band, band
only in its header strip, empty ⇒ `null`/time), and a browser sweep asserting
every visible tip's box contains the pointer.

## UI-20 — Chrome has a budget

Controls above the primary visual may not exceed ~15 % of the viewport height, and
the primary visual must begin within ~200 px of the top of the content area, at
1024, 1280 and 1600.

**Why it exists.** The 16-chip activity legend measured 100 px at 1600, 126 at
1440, 152 at 1280 and **412 px at 1024** (one chip per row; toolbar 425) — the
filter list was half the screen and pushed the canvas below the fold.

**Tested by**: the legend/control-block height and the primary visual's
`getBoundingClientRect().top` at the three widths.

## UI-21 — A filter applies where it derives

Every list, chart or tile either applies the active scope / window / level, or
states in one line that it ignores it. No surface may derive from a different
population than the control names.

**Why it exists** (the most common class in the history, 8 commits): the timeline
drew 2,574 PR lanes at `tf=4w` while only 119 overlapped; the aging list was not
window-scoped; the forecast ignored the timeframe; the Overview ignored the scope.
Each was a filter implemented at one layer and expected to hold at another.

**Tested by**: per-view `*Window(...)` pure functions and a browser check that the
drawn count ≤ the windowed count, with the hidden count stated.

## UI-22 — One canonical identity

When an object carries several identifiers — a PR with three ticket keys, a key
that is both a TICKET row and an EPIC row, a person with a name and an id — the
rule that picks *the* canonical one is defined **once** and imported everywhere.
"First in the list" is never the rule.

**Why it exists** (6 commits): a multi-key PR was labelled by whichever key came
first; a TICKET row downgraded an EPIC; a comma-form name reversed a pseudonym;
Cloud teams were compared by name instead of id.

**Tested by**: one `canonical*()` helper with fixtures for the ambiguous shapes,
and the label surfaces asserted against it.

## UI-23 — One state, every representation

Acting on the state updates the URL, the controls, the banner and every dependent
view **atomically**. No representation may describe the old state — a select that
shows the new value beside a banner naming the old one is a bug, not latency.

**Why it exists** (6 commits): the epic redirect left `?view=ticket#ticket/…` in
the bar; a YAH crumb re-opened the page it was on; a level select did not follow
the route; a banner kept the previous scope.

**Tested by**: the control matrix — after each action, URL, content and banner
agree; no `pageerror` in between.

---

## How these are enforced

1. **AGENTS.md** points here; every UI dispatch cites the rules it touches.
2. **Tests**: each rule above names its test. The rules that cannot be asserted
   in `node --test` are measured by the harness probe in `UI-10`/`UI-5`.
3. **QA pass**: the browser QA agent walks this list per page (titles on/off,
   YAH levels, hover values, sort toggle, toggle states, overflow) — not only the
   PRD's questions. A finding that does not reproduce with a render-wait is
   recorded as unreproduced, never fixed blind.
