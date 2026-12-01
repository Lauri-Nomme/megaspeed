# 90 — Line charts are read with a crosshair, not by hitting dots

Status: **implemented (v0.40.0)** — sprint and epic burn-ups (v0.33.0), Trend line (v0.40.0).

## Problem

The sprint burn-up (and the epic burn-up that reuses its geometry) exposes a value
per **plot point**: an 18 px circle you have to find with the pointer. On a closed
sprint the chart has 15–20 points on a 800 px plot, so reading `scope 61 at
27 Nov` is pixel-chasing, and a keyboard user gets nothing at all. The same is
true of every other line chart in the app.

Financial charting solved this decades ago: the pointer (or arrow keys) selects an
**x**, not a point. A vertical rule snaps to the nearest sample, every series
marks the intersection with a coloured circle, and one readout lists the values.

## Requirement

For every line/step chart (sprint burn-up, epic burn-up, Trend series, and any
future one built on the same helper):

1. **Vertical crosshair at the snapped x.** `pointermove` anywhere over the plot
   area — the whole rect, not the dots — snaps to the nearest sample and draws a
   1 px rule in `--canvas-mean`, full plot height.
2. **Intersections marked.** At that x, each series gets a filled circle of its
   own colour on its line (4 px radius, 1.5 px surface ring). No circle → the
   series has no value at that x (do not interpolate a fake one).
3. **One readout, every series.** A small box pinned to the plot's top-left
   (flipped to the right/top near the edges) showing the bucket and one line per
   series: `27 Nov · scope 61 pts · done 38 of 61 stories · ideal 52 pts` — the
   same sentence the per-point `<title>` produces, from one formatter, so the two
   can never disagree.
4. **Leaving restores context.** `pointerleave`/`blur` hides the crosshair and
   leaves the last sample's marker visible (the chart still reads as a chart).
5. **Keyboard is a first-class path.** The plot is focusable; ←/→ step one sample
   (Home/End jump to the ends); the readout is `aria-live="polite"` so it is
   announced; Esc clears. The `<details>` text table stays as the full alternative.
6. **Touch** drags to scrub (same snapping), and a tap outside hides.
7. **Cheap.** One transparent overlay rect captures the pointer; per move, update
   a transform, the circle `cy`/`cx` and the readout's text nodes — never re-render
   the SVG. No layout read inside the move handler (cache the plot rect on
   `resize`/`ResizeObserver`).

## Scope

- **In:** the sprint burn-up and the epic burn-up (they share `burnupPoints` /
  `ganttGeometry` — build the helper once, `app/crosshair.js`), then Trend's line
  if it uses the same builder.
- **Out:** the Gantt (rows already carry per-segment `<title>`), the canvases
  (their text twins are the keyboard path per UI-3).

## Acceptance (measured, not eyeballed)

- Moving the pointer to any x over the plot selects the **nearest** sample: for
  every sample in a 15-point chart, a pointer at `sampleX ± 20 px` selects that
  sample (assert `crosshairAt(geometry, x).index`).
- For the selected x, the number of marker circles equals the number of series
  with a value there, and each `cy` equals that series' y at x (within 0.5 px).
- The readout string equals the per-point `<title>` of the same sample.
- With the pointer outside the plot, zero markers and zero rules are visible; the
  last-sample marker remains.
- Keyboard: focus, then ←/→ move by one sample and the `aria-live` region changes.
- No pixel-chasing: the hit area is the full plot rect (≥ 90 % of the chart width
  and height), verified with `elementFromPoint` at the plot's corners and centre.
- No re-render: a counter on `ganttMarkup`/`burnupMarkup` does not change while
  scrubbing.

## Tests

- `crosshairAt(geometry, x)` — snapping, edges (first/last sample), an x between
  two samples, a series missing at that x.
- `crosshairReadout(sample)` — the exact string, with units, from the same
  formatter as the `<title>`.
- `crosshairMarkers(geometry, index)` — one marker per present series, at the
  right y; none for an absent one.
- Keyboard step + Home/End; `aria-live` text after a step.
- Touch: `pointerdown`+`pointermove` selects; `pointerup` outside clears.

## Why this is a rule, not a page detail

It is written as **UI-14** in `docs/ui-rules.md`: a line chart that can only be
read by hitting its dots is a defect on every page it appears on, and every new
chart will inherit the helper. One implementation, one test suite, no chart
invents its own interaction.
