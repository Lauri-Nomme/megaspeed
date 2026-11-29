# 89 — UI conformance: the eight defects a manual review caught

Status: **draft; dispatch immediately after prd/83 lands (same files).**

Every rule below is from `docs/ui-rules.md`, which exists because these defects
were caught **by hand, after shipping**, and by no test. The PRDs for the epic
and sprint pages listed what those pages must contain; nothing said that a key
owes its title, that a chart owes its values, or that a toggle owes a visible
state. That is the process defect this PRD closes.

## The defects, as reported

| # | defect | rule | where |
|---|---|---|---|
| D1 | Gantt rows show the key only — no title, no hover title | UI-1 | `app/epic.js`, `app/sprint.js` row labels |
| D2 | The epic page head shows `DEMO-…` with no title | UI-1 | `epicHead` |
| D3 | The Epics index shows keys only | UI-1 | `portfolioMarkup` |
| D4 | An in-page `← Epics` backlink sits beside the YAH bar, and the bar does not register epic/sprint | UI-2 | `epic.js`, `yah.js`, `main.js` |
| D5 | The burn-up has no hover and no values; other visuals share the habit | UI-3 | `sprint.js` burn-up, scope strip |
| D6 | Epics index: a column sorts one way only (no inverse) | UI-4 | `portfolioRows`/`portfolioMarkup` |
| D7 | Epic keys sort textually (`DEMO-1010` before `DEMO-999`) | UI-4 | `portfolioRows` |
| D8 | The `Tt` toggle gives no visible indication of its state | UI-5 | `renderTitlesToggle`, `style.css` |

## D1–D3 — titles everywhere

Titles come from `state.titles` (prd/80: browser-local, never the store), already
available to every renderer in `main.js`.

- **Inline, clipped, never widening**: the Gantt's label column keeps its current
  width; the title is appended as ` · <abbrev>` and ellipsized at the same
  character budget the key already had. The SVG row label is one `<text>` with a
  `textLength`/clip that cannot exceed the label width; the now column is
  HTML and uses `text-overflow: ellipsis`.
- **Prefix stripping, auto-detected**: compute the longest common prefix across
  the **visible** titles that ends at `:`/`-`/`|`/`—`, ≥ 3 chars, shared by
  ≥ 60 % of them; strip it. The live tenant's titles all begin `extLoad:`, so
  that disappears without a hard-coded string. Expose it as one function
  (`titlePrefix(titles)`), tested with 0/1/N titles and with no common prefix.
- **Hover/focus**: the label element gets `data-ticket="KEY"`, which the existing
  `wireTitlePopover` already handles (prd/80), plus a native `title` with the
  full key and summary. Titles off ⇒ no title text and no `data-ticket`
  annotation beyond what exists today.
- The **epic head** renders `DEMO-56715 · Extend the loader` with the same
  clipping; the **Epics index** row renders the title after the key in its own
  cell with ellipsis, with the same popover.

## D4 — one location bar

- Extend `yahPath` with an **entity level** for `epic` and `sprint`
  (`{kind: 'epic', key}` / `{kind: 'sprint', no}`) so the bar reads
  `dataset · Epics · DEMO-56715`, and `dataset · Sprint · S353`. The first
  segment stays the **dataset** level (prd/83 renamed it so the tenant is not
  named twice, UI-6) — its href is unchanged.
- Remove the in-page `← Epics` / `← …` backlinks from the epic and sprint pages.
- A source guard: no `app/*.js` view module may render `← ` backlinks except the
  PRD-48 history control.

## D5 — values on every visual

- The burn-up gets per-point hit targets (invisible `rect`s or `<circle>`s with
  `pointer-events`), each with a `<title>`, an `aria-label`, and `tabindex="0"` so
  keyboard users get the same readout: `27 Nov · scope 61 · done 38 of 61`.
- The scope strip's ticks get the same (`19 Oct · DEMO-56577 adopted · scope 27`).
- The Gantt already has a per-row title; verify each segment has one.
- Every visual keeps its `<details>` text table.

## D6–D7 — sorting

- A click on a sortable `<th>` toggles `aria-sort` between `ascending` and
  `descending`; a third click returns to the default (`trouble`) or is not
  offered — pick one and state it in the header's `title`.
- Ticket keys compare **typed**: project prefix, then integer id
  (`DEMO-9 < DEMO-10`); ties broken by project.
- One comparator module, used by the Epics index and any other key sort.

## D8 — a toggle you can see

- `Tt` keeps `aria-pressed`, and gains a **visible on-state**: accent background
  (`--accent-veil`/`--info-accent` border) and full-contrast text when on; muted
  when off. The same treatment applies to every top-bar toggle (theme, density).
- Hover still gives the sentence ("titles on — click to hide").

## Acceptance

- **Titles**: with titles on, each Gantt row label contains the key and a title
  fragment; the label column's pixel width is identical with titles on and off
  (measured); the common prefix is absent from every row; hovering a row opens
  the same popover as the ticket page; with titles off, the page is
  byte-identical to v0.28.0.
- **YAH**: `?view=epic&epic=X` shows `tenant · Epics · X`; `?view=sprint&sprint=N`
  shows `tenant · Sprint · S353`; no in-page backlink remains.
- **Burn-up**: every point is focusable and its tooltip carries the exact values;
  the text table has one line per point.
- **Sort**: a second click flips `aria-sort`; `DEMO-9` sorts before `DEMO-10`.
- **Toggle**: on/off differ in computed background, not only in `title`.
- **No regression**: prd/83's measured chrome budget still holds; all suites
  green **after the last edit**; harness overflow = 0 at 1600 and 1280 px on
  Overview, Delivery, Timeline, Epics, epic, sprint, ticket.

## Tests

- `titlePrefix` (0/1/N titles, no common prefix, prefix exactly at the delimiter).
- `rowLabel` clipping: same character budget on/off, `data-ticket` present.
- `yahPath` for epic/sprint levels; a source guard against `← ` backlinks.
- `portfolioRows`: numeric key order; `aria-sort` toggling; default restored.
- Burn-up point count == text-line count == hit-target count.
- `renderTitlesToggle`: `aria-pressed` **and** the `on` class.
- Harness: computed background differs on/off; overflow 0 on the seven views.
