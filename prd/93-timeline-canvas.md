# 93 — The timeline canvas shows the window, and only the window

Status: **implemented** — `laneWindow` in `app/timeline.js` builds the object and story lanes from the window, and states the hidden count.

## Defect 1 — the PR and story lanes are not windowed

At `tf=4w` (25 Oct 05:00 → 21 Nov 22:38) the canvas reports **2,574 PR lanes**
and **4,350 story lanes** — every object in the store — while only **119 PRs**
overlap the window and 92 of those started inside it. The actor lanes are
already windowed (`27 lanes`, "88 people with no activity in this window
hidden"), so the filtering exists and the other two modes simply do not use it.
The result is a canvas where 95–99 % of the rows are empty for the chosen
timeframe, which is exactly the "tickets that have nothing to do with it"
complaint.

**Fix:** build the `object` and `story` lane lists from the **in-window** set,
the same way actors are built:
- a PR lane: a PR whose `opened ≤ window end` and `closed_or_now ≥ window start`
  (overlap), or with at least one event in the window;
- a story lane: a story with at least one event in the window, or a PR
  overlapping it (the story is carried by that PR);
- state the hidden count in the same place the actor sentence does
  (`N PRs with no activity in this window hidden`, `N stories …`);
- a lane list may never exceed, say, 400 rows of *empty* lanes — if the windowed
  set is still huge, the canvas virtualises as it already does.

## Defect 2 — the sprint band tooltip follows the mouse

A pointer sweep at six positions over the canvas produced the
`S352 sprint · closed BAND …` card at **five** of them. The band's hit test
covers the whole vertical stripe, so any empty plot space inside a sprint's
x-range shows the band card; only a lane mark takes precedence.

**Fix — hit-test priority, then a narrower band target:**
1. a lane **mark** (event/PR bar) under the pointer wins, as today;
2. the band is a target **only in its header strip** (the top band row that
   carries `S352` / `S353 · active`), not in the plot body;
3. empty plot space shows either nothing or a **time-only** readout (the date at
   the cursor), never a sprint card.

The band header keeps its full card (label, state, start/end, counts).

## Acceptance

- `tf=4w`: `lanes: PRs` draws **≤ 130** lanes and `stories` draws only
  stories with in-window activity or an overlapping PR; the hidden counts are
  stated; `tf=1w` shrinks again; `tf=All` still shows everything.
- Pointer sweep (8 positions, including empty plot space inside a band): the
  sprint card appears **only** over the band header; zero appearances in the
  plot body; lane marks still show their own tooltip.
- The text twin's counts equal what the canvas draws (lanes, PR bars, events).
- No regression: sprint bands, the lens, the strip and the legend
  (prd/92) behave as before.

## Tests

- `laneWindow({lanes, mode, window, events, prs})` as a pure function: overlap
  rule, event-in-window rule, hidden counts, empty-window edge.
- `hitTest(x, y, layout)` as a pure function: mark beats band, band only in the
  header strip, empty space returns `null` (or `{kind: 'time'}`).
- Header-strip geometry: the band card's hit box height equals the band header
  height, not the plot height.
