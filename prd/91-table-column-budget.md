# 91 — Column widths follow content, not an even split

Status: **implemented (v0.34.0).** One leftover: with titles **off** there is no
flexible column, so the five columns spread evenly again (328/259/259/328/246 in
the 1420 px table). Nothing clips and the defect this PRD names is the titles-on
case, but UI-15 still applies — the table should shrink-wrap to its content budget
like the Queue table now does, or grow the key column. Follow-up, not shipped.

## Problem

The Epics index splits its width **evenly** and gives the flexible text column
exactly as much as a two-number cell. Measured at 1600 × 1000 (`view=epics`, 71
rows, table 1420 px):

| column | width | widest content | waste |
|---|---:|---|---:|
| EPIC | 250 px | `DEMO-56715` ≈ 85 px | 165 px |
| **TITLE** | **250 px** | long titles — **ellipsized** | 0 (starved) |
| STORIES DONE | 250 px | `16/31` ≈ 40 px | 210 px |
| POINTS | 250 px | `34/61` ≈ 40 px | 210 px |
| OLDEST WAIT | 250 px | `67 d 3 h` ≈ 60 px | 190 px |
| STATE | 168 px | `open` ≈ 35 px | 133 px |

~**630 px of horizontal space is spent on numbers** while the title — the only
column whose content is long — is truncated. The page exists to answer "which epic
should I look at first", and it cannot show what the epics are.

The same anti-pattern is worth checking elsewhere: any table where a numeric
column is as wide as a text column, or where a clipped text cell has a neighbour
with 200 px of air.

## Rule (UI-15)

1. **Fixed layout, explicit budget.** Numeric columns are sized to their widest
   plausible content (≤ 10 ch + padding); the flexible text column takes the
   remainder and must be **≥ 40 %** of the table.
2. **Short headers, full meaning in the title.** A 90 px column cannot hold
   `STORIES DONE`; it holds `done` with `title="stories done / total stories"` and
   `aria-label` the same. The cell gets `title="16 of 31 stories"`.
3. **No column shows less than its content while another has air.**
4. **Merge before shrinking further.** If the budget still starves the text column
   at 1024, merge two related numerics into one cell (`stories · points`) with a
   header that names the format, rather than clipping a third of the title.
5. **Every table gets this audit**, not just this one.

## The Epics budget

| column | width | content |
|---|---:|---|
| EPIC | 120 px | the key, mono |
| **TITLE** | **flex ≈ 900 px (63 %)** | the summary, ellipsized only at the edge |
| done | 95 px | `6/17`, title `6 of 17 stories` |
| pts | 95 px | `16/38`, title `16 of 38 points` |
| wait | 120 px | `23 d 2 h` |
| state | 90 px | the chip |

At 1024 the fixed columns still sum to 520 px, leaving the title 49 % — above the
floor, so no merge is needed yet.

## Acceptance

- Measured at 1600: the title column is **≥ 40 %** of the table (target ≈ 63 %),
  and the five fixed columns are within ±10 % of the budget above.
- A title that fits in the new width renders **without** an ellipsis (pick three
  live titles and measure `scrollWidth == clientWidth`).
- Every numeric header carries the full meaning in `title`/`aria-label`, and every
  numeric cell carries `title="N of M stories|points"`.
- The same audit table is produced for Delivery, Queue, Aging, Rules and the
  epic/sprint risk tables: for each, the widest content vs the column width, and
  the columns that were rebalanced.
- Sorting still works from the header button (UI-4), `aria-sort` still toggles.
- No overflow at 1600 or 1280; the `#meta` budget and UI-13's "once per screen"
  still hold.

## Tests

- A width table in a node test for the Epics builder (the class → width map).
- `portfolioMarkup` emits `title`/`aria-label` on every numeric header and cell.
- A rendering test with three long titles: no ellipsis at 1600 (assert the
  measured `scrollWidth ≤ clientWidth` in the harness, and the character budget in
  the unit test).
