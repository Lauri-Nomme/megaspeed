# 92 — Filters never push the data off-screen

Status: **implemented** — the legend collapses to a single line (`.legend-toggle`, "prd/92 / UI-16" in `app/style.css`).

## Problem

The Timeline's activity legend is 16 chips with counts (`pr_opened 388`,
`pr_pushed 955`, …). It is a `flex-wrap` row, so it is fine when there is width
and catastrophic when there is not. Measured on the live page
(`view=timeline&strip=open&tf=4w`):

| viewport | legend height | toolbar height |
|---:|---:|---:|
| 1600 | 100 px | 113 px |
| 1440 | 126 px | 139 px |
| 1280 | 152 px | 165 px |
| **1024** | **412 px** — one chip per row, 16 rows | **425 px** |

At 1024 the filter list is **half the screen** and the canvas starts below the
fold. The legend's job is to let a reader isolate an activity; it should never
cost more than the chart it filters.

## Design

Two modes, chosen by the width available to the toolbar (not by device):

1. **Inline** (≥ 1440, i.e. the chips fit in ≤ 2 rows today): unchanged — the
   chips stay visible at 100–126 px. This is the good case and it stays.
2. **Collapsed** (< 1440): one control in the toolbar —
   `Filters · 16 · 3 off` (the count is of activities switched **off**; `all on`
   when none) — which opens a **popover** with the same 16 chips in two columns,
   each with its swatch, name and count, plus `all on` / `all off`.
   - The popover **overlays** the page (position: absolute/fixed under the
     button); it must not shift the canvas down.
   - ≤ 240 px tall, two columns of eight.
   - `aria-expanded` on the button, `role="dialog"` + a label on the popover,
     focus moves to the first chip, Esc closes and returns focus, outside click
     closes, Tab cycles inside.
   - Toggling a chip updates the chart immediately and the summary's `N off`.

No filtering behaviour changes: the same activities, the same counts, the same
click semantics. Only where they live at narrow widths.

## Rule (UI-16)

A filter control may not push the data it filters below the fold. When its
inline form does not fit, it collapses to a summary control with a count, and the
full set opens in an overlay — never in a block that reflows the page.

**Tested by**: `legendMode(width)` (`inline` | `collapsed`), the summary text for
0/3/16 off, the popover listing all 16 activities with their counts, the
`aria-expanded`/Esc/focus behaviour, and a harness measurement of the toolbar
height and the canvas's top offset at 1024/1280/1600.

## Acceptance (measured)

- At 1600: inline, legend ≤ 130 px (unchanged).
- At 1440, 1280, 1024: the filter block is **≤ 32 px**; the popover, when open,
  is ≤ 240 px and **does not move the canvas** (its `getBoundingClientRect().top`
  is identical open and closed); Esc closes it and focus returns to the button.
- All 16 activities and their counts are present in the popover at every width;
  none is unreachable.
- Toggling one chip changes the drawn events and the summary count; `all off`
  then `all on` restores the original.
- No overflow at 1024/1280/1600; `#meta` ≤ 120; one fact once.

## Tests

- `legendMode(availWidth)` → `inline` ≥ 1440 else `collapsed`; boundary at 1439.
- `legendSummary(counts)` → `Filters · 16 · 3 off` / `Filters · 16 · all on`.
- The popover markup contains one chip per activity with its count (16/16).
- `aria-expanded` flips; Esc closes; the first chip receives focus.
- A stylesheet assertion that the collapsed control is one line (≤ 32 px at the
  declared font sizes).
