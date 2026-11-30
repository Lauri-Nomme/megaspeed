# QA — UI-17…UI-20 invariants audit (2026-11-30)

**Measured:** v0.37.0, commit `7819e11`, live server `http://127.0.0.1:8766`,
tenant `demo-tlla` (substitution; the real store key is only in the `/tmp` scripts),
headless Chromium via Playwright, viewports 1024/1280/1600 × 900.

**Read-only:** no code changes, no commits, no restart initiated by this audit. Every
finding below was produced by loading a URL, operating a control, or moving the pointer.

**Tree moved during the audit.** The live tree was `41094d4` when I started, `c7a0f91`
after the lane/tooltip/legend merge, and `7819e11` (v0.37.0) when the server was
restarted. All numbers below were re-run after `7819e11`; the pre-merge numbers are not
used. App JS is identical between `c7a0f91` and `7819e11` (only VERSION/STATE changed).

---

## 1. Verdict

### Per-view scorecard

`✓` holds, `~` partial / disclosed, `✗` violated, `n/a` no such surface.

| View | UI-17 a control changes something | UI-18 view is about the window | UI-19 tooltip only on target | UI-20 chrome budget |
|---|---|---|---|---|
| Overview | ✓ | ✓ | n/a | ✓ |
| Delivery (All/Oldest/Aging/Blocked) | ✓ | ✓ (open-now cohort; overlaps every window) | n/a | ✓ |
| Timeline | **✗** hover crash | **~** PR/events windowed; story counter mixed | **✗** stale card after crash | **✗ marginal** 16.1 % |
| Trend | ✓ | ✓ | ✓ (no visible data tip) | ✓ |
| Blocking | ✓ | ✓ | ✓ | ✓ |
| Queue | ✓ | ✓ | ✓ | ✓ |
| Rules | ✓ | ✓ | n/a | ✓ |
| Policy lab | ✓ (run disabled, explained) | ✓ | n/a | ✓ |
| Sources | ✓ (inert, disclosed) | n/a | n/a | ✓ |
| Epics | ✓ URL/range only | **✗** 71 rows at every tf | n/a | ✓ |
| Epic (one) | ✓ URL/range only | **~** identity correct; tf ignored | ✓ | ✓ (chrome) |
| Sprint (active + closed) | ✓ | **~** identity correct; tf ignored | ✓ | ✓ (chrome) |
| Ticket | ✓ URL/range only | **~** tf ignored | n/a | ✓ |
| Titles | ✓ | n/a | n/a | ✓ |

Counts: **UI-17 13/14 views** (Timeline fails on hover, not on a click);
**UI-18 7/14** clean, 4 partial, 1 fail, 2 n/a; **UI-19 10/11 chart surfaces** clean,
Timeline fails; **UI-20 10/11** measured views clean, Timeline marginal at 16 %.

### Three worst

1. **Timeline: hovering the event histogram throws on every mouse move and leaves the
   previous tooltip card on screen.** `TypeError: Cannot read properties of undefined
   (reading 'id')` at `timeline.js:1275` (`lifecycle`), called from `showHover` via
   `phases`. The histogram strip is a normal, visible part of the chart (y ≈ 45–70 of a
   557 px canvas, full plot width). 3 of 16 4×4 sweep positions threw; a second sweep
   hit it at 7 of 8 y-values. If an event card was already open, it stays visible over
   the histogram — a card whose subject is not under the pointer. (UI-17 extreme case +
   UI-19.)
2. **Epics ignores the timeframe.** At `tf=1w` the range chip says
   `15 Nov 05:00 → 22 Nov 05:00`, but the table is the same 71 rows as `All`, including
   epics created in 2022–2024. 22 epics overlap the 1w window; 71 are drawn. Nothing on
   the page says "all time". (UI-18.)
3. **The timeline sprint strip draws 32 sprints that are not in the window, including
   future sprints, and calls them "dates unknown".** At `tf=1w` the header reads
   `SPRINTS IN THIS WINDOW · 2 · S352–S353 · 32 WITH DATES UNKNOWN` and the strip then
   renders 32 chips (`S7564, S354, S355, …`). The API exposes `start` for S354 and
   S355 (27 Nov and 11 Dec) even though it marks `date_known:false`; both starts are
   after the 22 Nov window. The same 32 chips are drawn at 1q and All. (UI-18 + a
   stale header.)

---

## 2. No-op / crash table

117 action instances across 14 views were attempted (scope, timeframe, lane mode, tabs,
level selects, metric/bucket, sort headers twice, zoom/fit, legend, sprint strip,
sprint/epic presets, Titles, Tt/theme/density, ⓘ). Nine were harness selector
mistakes (listed at the end of this section); the remaining 108 were operated.

**Result: no click or select was a silent no-op.** Every control changed URL, rendered
data, an `aria-*` state, or visible status. The only product-level handler failure is
the hover crash. The rows below are the exceptions and the stale-state pairings; the
harness false negatives are listed at the end of this section so they are not mistaken
for defects.

| View | Control → action | Δ URL | Δ data | Δ state | Error | Stale / contradiction |
|---|---|---|---|---|---|---|
| Timeline | hover histogram (any x, y≈45–70) | — | — | — | **TypeError** | previous event card stays visible |
| Timeline | timeframe `All` (fresh load) | ✓ | 40 000 of 81 119 events | ✓ | — | `#range` ends 21 Nov; canvas aria/axis ends 14 Dec |
| Timeline | lanes `stories` at 1w/4w/1q | — | 186/357/341 | ✓ | — | wider window shows fewer "story lanes" |
| Epics | timeframe 1w/4w/1q/All | ✓ | **none** (71 rows) | range only | — | range says 1w; list is all-time |
| Epic | timeframe 1w | ✓ | **none** | range only | — | page spans Jun–Dec under a 1w chip |
| Sprint | timeframe 1w | ✓ | **none** | range only | — | page is S352/S353 regardless |
| Ticket | timeframe 1w | ✓ | **none** | range only | — | page is May–Aug under a 1w chip |
| Timeline sprint strip | any tf | — | in-window 2/2/7/101 (All uses a density strip) | ✓ | — | 32 out-of-window chips at every tf |
| Delivery | tab `Aging 6` | ✓ | 30 rows (1w), 105 (1q), 239 (All) | ✓ | — | badge says 6; panel says "6 open" |
| Overview | Copy as Markdown | — | — | status "copied as Markdown" | — | fine |
| Delivery/Trend | Copy as Markdown | — | — | status | — | fine |
| Titles | Titles on/off chip | ✓ | text | ✓ | — | cache empty (0 of 2 391), so no title text changes |
| Policy | Run scenario | — | — | button `disabled` | click times out | "baseline failed" explains why; not a dead control |
| Epics | sort EPIC ×3 | — | rows reorder | `ascending → descending → none` | — | third click returns to no sort (UI-4 describes asc⇄desc, not a reset) |
| Blocking | canvas ArrowRight | ✓ | navigates to Queue scoped `role:review` | — | — | focus leaves the canvas; Enter no longer reaches the text twin |
| Queue | canvas ArrowRight | ✓ | scopes to `ViTa` (23→1 streams) | ✓ | — | silent global scope change, no announcement |

**Harness false negatives** (verified working after correcting the selector): `scope
all` (the option value is `all:all`, not `all`); trend `bucket=week` (already week);
timeline legend chip (the popover button was already "all on"); `#sprint-strip-toggle`
(no such id — the button is `.sprint-strip-toggle`); queue row click (works at a row
coordinate, scopes to `ViTa`); Rules "Show all rules" (works); epic row click (the rows
are not clickable; the key is an `<a>`).

Timeframe on Sources/Epics/Epic/Sprint/Ticket changes only URL + range + `aria-pressed`;
this is recorded as URL-only rather than a strict no-op, because UI-17 lists URL as a
delta. The stale pairing (range says 1w, data does not) is the actual defect.

---

## 3. UI-18 — drawn vs windowed

Window truth: `as_of = 2026-11-22T05:00:44Z`; 1w/4w/1q = 7/28/90 days ending at the
snapshot. PRs overlap if `created ≤ end` and (`closed` is null or `≥ start`); stories
are counted from `STORY` objects with the same overlap plus stories named by events.

| View / surface | 1w drawn / window | 4w drawn / window | 1q drawn / window | All drawn / window | Result |
|---|---|---|---|---|---|
| Timeline PR lanes | 25 / 25 | 120 / 119 | 292 / 290 | 2 574 / 2 574 | **holds** (1 extra lane = a PR with an event but no bar) |
| Timeline events | 647 / 647 | 3 390 / 3 390 | 8 950 / 8 950 | 40 000 / 81 119 | All is capped; disclosed in `#meta` + "Load the full range" |
| Timeline story rows | 186 (incl. nested PRs) / ≥247 stories | 357 (incl. nested PRs) / 282 | 341 (incl. epic headers) / 357 | 2 429 / 2 320 | **fails as a count**: mixed rows, non-monotone |
| Delivery rows | 8 / 8 open | 8 / 8 | 8 / 8 | 8 / 8 | **holds** (open-now queue; all overlap) |
| Trend points | 2 / 2 | 5 / 5 | 13 / 13 | 269 / 269 | **holds** |
| Blocking nodes / edges | 3 / 4 | 3 / 4 | 3 / 4 | 3 / 4 | **holds** (matches windowed API) |
| Queue streams | 10 / 10 | 14 / 14 | 23 / 23 | 70 / 70 | **holds** |
| Rules cohort (PRs opened) | 16 / 16 | 92 / 92 | 286 / 286 | 2 574 / 2 574 | **holds** |
| Policy calibrated | 16 / 16 | 92 / 92 | 286 / 286 | 2 574 / 2 574 | **holds** |
| Overview completed stories | 6 / 8 closed | 29 / 43 | 88 / 118 | 1 143 / 2 081 | **holds in shape**; "completed" is a narrower definition than `STORY.closed` (documented) |
| **Epics portfolio** | **71 / 22** | **71 / 22** | **71 / 28** | 71 / 71 | **FAIL** |
| **Sprint strip in-window** | **2 / 2** | **2 / 2** | 7 / 7 | 101 / 101 | **FAIL**: + 32 out-of-window chips at every tf (All renders a density strip) |
| Epic page | 31 stories / 31 (identity) | 31 / 31 | 31 / 31 | 31 / 31 | identity holds; the page ignores tf (draws Jun–Dec at 1w) |
| Sprint active (S353) | 41 / 41 | 41 / 41 | 41 / 41 | 41 / 41 | identity holds; tf ignored |
| Sprint closed (S352) | 61 / 61 | 61 / 61 | 61 / 61 | 61 / 61 | identity holds; tf ignored |

Notes:

- **Epics**: `?view=epics&tf=1w` → `71 epics · 22 still open`, range
  `15 Nov 05:00 → 22 Nov 05:00`; row 1 is `DEMO-52121` (created 20 May), and the list
  continues into 2022 epics (`DEMO-990`, …). 22 epics overlap the week. `#meta` and
  `#honesty` are byte-identical (`71 epics · 22 still open`), so there is not even a
  caveat line.
- **Sprint strip**: header says "2 in this window" at 1w, but 32 `.sprint-unknown-chip`
  elements are rendered. S354 (start 27 Nov) and S355 (start 11 Dec) are future
  sprints; the API returns their starts, yet the strip labels them "dates unknown".
  The same 32 chips appear at 1q and All, so they are not windowed at all.
- **Timeline story rows**: at 4w the span (28 d) is below `STORY_NEST_SPAN` (45 d), so
  each story adds its PR child rows; at 1q the span is above it, so epic header rows
  appear instead. The counter and aria call all of these "story lanes". The result
  (186 → 357 → 341) is neither a story count nor monotone in the window, even though
  the underlying story membership is windowed (zooming in does drop rows).
- **Timeline All**: fresh load is the newest 40 000 of 81 119 events; `#meta` says so
  and the toolbar offers "Load the full range · 40k of 75.3k events". After clicking it:
  75 287 events, 182 actor lanes, and the button disappears. The text twin at All says
  "40k events in the window", and the canvas aria says "40000 of 40000 events" — true
  of the loaded slice, false of the window.
- At All the canvas domain is padded by 1.5 %, ending **14 Dec 2026**, while `#range`
  is clamped to **21 Nov 2026**; the aria label repeats the padded end. Two window
  statements disagree by 22 days.

---

## 4. UI-19 — pointer sweeps

4×4 grid over each chart (queue: 6×6 because the canvas is 1 474 px tall and several
rows fall below a 900 px viewport; a 1 800 px viewport was used for that sweep).

| Chart | Positions | Tips shown | Wrong-subject / empty-space cards | Notes |
|---|---|---|---|---|
| Timeline canvas (1q, actors) | 16 | 2 event cards | 0 wrong; **3 positions throw** | histogram strip y≈45–70: `TypeError`, no card; a prior event card stays visible (stale). Sprint band: 0 cards in the plot at y=200–400. |
| Timeline sprint band (4w) | 7 y-levels × 4 x | 4/4 at y=80–100 | 0 below y=100 | Band target confined to its header strip; the old full-stripe card is gone. |
| Blocking canvas (1q) | 16 | 3 edge cards | 0 | Card subjects match the edge under the pointer; empty space shows nothing. |
| Queue canvas (1q) | 36 | 30 stream cards | 0 | Every tip is a stream row value at that x; gaps show nothing. |
| Trend SVG (1q) | 16 | 12 whole-chart labels | 0 data claims | Root `<title>` "Flow efficiency per week" over the plot; no per-x readout (`[data-crosshair-readout]` stays empty — UI-14 gap, outside this audit). |
| Epic Gantt | 16 | 2 segment titles | 0 | Row backgrounds have no title. |
| Epic burn-up | 16 | 14 crosshair readouts | 0 | x-based readout, correct values. |
| Sprint burn-up | 16 | 15 crosshair readouts | 0 | x-based readout; one position below the plot shows nothing. |
| Sprint scope chart | 16 | 0 | 0 | No tooltip at all. |
| Sprint Gantt | 16 | 0 | 0 | Grid hit row backgrounds only; segment titles unverified. |
| Rules worklog spark | 16 | 0 | 0 | No title/readout at all (UI-3 gap, outside this audit). |

Keyboard: focus the canvas and arrow. Timeline pans (aria-label changes, no live
announcement). Blocking: one ArrowRight leaves the canvas and navigates to
`?view=queue&scope=role:review`; focus is lost (BODY) and the advertised Enter path no
longer works. Queue: one ArrowRight scopes the whole app to `ViTa` and collapses 23
streams to 1, with no announcement. None of the three announces the new value.

---

## 5. UI-20 — chrome budget

Definition used: **control block** = the page's `.toolbar`/`.tabs` above the primary
visual; **visual top** is the first content visual (canvas/table/chart card), both
relative to the viewport and to the content area (`.page` top = 173 px). 900 px tall.

| View | Control block 1024 | 1280 | 1600 | Visual top 1024 | 1280 | 1600 | Result |
|---|---|---|---|---|---|---|---|
| Overview | 0 | 0 | 0 | 173 | 173 | 173 | ✓ |
| Delivery | 93 (10.3 %) | 65 (7.2 %) | 65 (7.2 %) | 239 | 212 | 212 | ✓ |
| **Timeline** | **145 (16.1 %)** | **145 (16.1 %)** | **143 (15.9 %)** | **318** | **318** | **315** | **✗ marginal** |
| Trend | 81 (9.0 %) | 65 (7.2 %) | 37 (4.1 %) | 253 | 237 | 210 | ✓ |
| Blocking | 65 (7.2 %) | 65 (7.2 %) | 37 (4.1 %) | 237 | 237 | 210 | ✓ |
| Queue | 37 (4.1 %) | 37 | 37 | 210 | 210 | 210 | ✓ |
| Rules | 117 (13.0 %) | 73 (8.1 %) | 37 (4.1 %) | 289 | 246 | 210 | ✓ |
| Policy | 37 | 37 | 37 | 210 | 210 | 210 | ✓ |
| Epics | 37 | 37 | 37 | 210 | 210 | 210 | ✓ |
| Epic | 0 (head card) | 0 | 0 | 173 | 173 | 173 | ✓ chrome; Gantt at 346 |
| Sprint | 0 (head card) | 0 | 0 | 173 | 173 | 173 | ✓ chrome; burn-up at 468/452/452 |

Timeline is the only over-budget control block: 145 px at 1024/1280, 143 px at 1600
(the 15 % line is 135 px). The second toolbar is 108 px at 1024/1280: the **phase
legend** (8 items) wraps to 42 px and the hint adds another row; at 1600 that toolbar
is 56 px and the **activity legend** is inline at 74 px. The 17-chip activity legend
itself is correctly collapsed to `Filters · 17 · all on` at 1024/1280 — the UI-16 fix
works — but the phase legend still costs 42 px and the combined block is over budget.

The second clause (visual within ~200 px of the content area) passes everywhere except
if the sprint burn-up is taken as the primary visual (295 px below the content top,
after the head card and three explanatory sentences). Epic's Gantt is 172 px below the
content top. Both are content, not chrome.

---

## 6. Coherence findings (human "this makes no sense", ranked)

1. **Overview, 1280 (default): the verdict's four pools collide.** `OWED NOW 62 h on 5
   stories` is painted under `TAIL ≈1.4k h (above p85 80 h)`, and `HOLDERS … top
   reviewer MaRa 610 h` runs past the panel's right edge. At 1024 the same row is
   unreadable. Measured: each `.vrow` is 156–294 px wide but its `dd` is 154–217 px and
   overflows into the next row; the `HOLDERS` `dd` ends at x=1039 in a 1010 px pool
   (15 px past the 1024 viewport). Screenshot: `/tmp/opencode/qa-ui/overview-1280.png`.
2. **Top bar at 1024/1280: the scope select overlaps the TIMEFRAME label.** Select
   right edge 404 vs timeframe block left 350 at 1024 (54 px), 13 px at 1280; the
   screenshot reads `everythingEFRAME`. The window range collapses to **0 px** at 1024
   and 45/99 px at 1280, with no `title`, so the only window statement is unreadable on
   non-timeline views. (UI-10, not UI-20.)
3. **Timeline histogram hover crash** (§1/§4): the blue event histogram at the top of
   the canvas is the one region that throws; a stale event card can remain over it.
4. **Epics at 1w**: 71 epics, 22 in the window, 2022–2024 epics in the list, range chip
   says one week, no "all time" statement.
5. **Sprint strip at 1w**: header says "2 in this window" and the strip shows 32 chips,
   including future sprints S354/S355, labelled "dates unknown" although the API has
   their starts.
6. **Timeline lane story count**: 186 at 1w, 357 at 4w, 341 at 1q; the label says
   "story lanes" but the number mixes stories with nested PRs or epic headers.
7. **Epic/Sprint/Ticket pages ignore the timeframe**: at 1w the range chip says
   `15 Nov → 22 Nov` while the epic Gantt spans Jun–Dec, the sprint page shows S352
   (16 Oct → 18 Nov) or S353 (to 27 Nov), and the ticket page shows a May–Aug cycle.
8. **Timeline "no events" advice is wrong for an unloaded window**: zoom into 2024 at
   All and the empty overlay says "Zoom out, press Home, or pick a wider timeframe",
   while the fix is the visible "Load the full range" button (the store has events
   there; only the newest 40k are loaded).
9. **Aging tab badge vs rows**: `Aging 6` renders 30 rows at 1w, 105 at 1q, 239 at All,
   and the panel says "6 open". A reader cannot tell what the 6 counts.
10. **Keyboard arrows change the app, not the chart**: Blocking ArrowRight navigates to
    Queue scoped to `role:review` and drops focus; Queue ArrowRight scopes to `ViTa`.
    Neither is announced; the Blocking canvas advertises Enter for its text twin, which
    is unreachable after the first arrow.
11. **Sprint/Epic visual depth**: the sprint burn-up starts 468 px down (52 % of the
    viewport) after the head card and three sentences; Epic's Gantt starts 346 px down.
    The page answers in prose before it shows the picture.
12. **Person scope on views that ignore it**: Trend and Rules keep the same chart/table
    and say "not filtered" in the banner while the top-bar select still looks active;
    Epics/Sources/Titles/Epic/Sprint/Ticket do the same. Disclosed, but the control is
    visually identical to an active filter.
13. **Timeline All domain**: canvas ends 14 Dec 2026, range chip ends 21 Nov 2026
    (1.5 % padding on a five-year span).
14. **Epics `#meta` == `#honesty`** (`71 epics · 22 still open`), so the page has no
    independent caveat; UI-13 says the two must differ.
15. **Rules worklog spark** has no `<title>`, no readout, and no focusable datum
    (UI-3, outside UI-17…20).

---

## 7. Method limits and unverified items

- **The tree moved under me.** Started at `41094d4`, merged to `c7a0f91` and released
  `7819e11` during the run; the server was restarted at v0.37.0. Early measurements of
  the 2 574 PR / 4 350 story lanes were against the pre-fix tree and are **not** used;
  the post-fix numbers are 120/357 at 4w and 25/186 at 1w.
- **One transient fetch failure** on Delivery at 4w during the first collection
  (`could not reach the API: Failed to fetch`); 8/8 re-runs were clean. Recorded as
  unreproduced, not a finding.
- **Native SVG tooltips** cannot be read as DOM. I classified a tip by the hovered
  element's own `<title>` child; a `<title>` on an ancestor SVG root was treated as a
  chart label, not a data card. Sprint Gantt segment titles and the Rules spark were
  not individually enumerated; they are marked unverified.
- **UI-20's "primary visual"** is ambiguous on epic/sprint pages (head card vs chart).
  I reported chrome (toolbar) and both tops; the Gantt/burn-up depths are in the
  coherence list.
- **UI-18 story truth** is a union of `STORY`-object overlap and stories named by
  events; a story that is still open but has no event and no PR in the window is
  counted as "no activity hidden" by the page, not as a violation. The portfolio and
  strip counts are exact.
- **The Overview pool collision** is a UI-10 defect, not one of UI-17…20; it is in §6
  because it is the most visible ten-second defect at 1280.
- **No server logs** were read; all conclusions are from the DOM, aria state, the JSON
  API and screenshots under `/tmp/opencode/qa-ui/`.
- **Not tested:** tenant switch (would change the dataset), the mobile/phone layout,
  clipboard contents (only the "copied as Markdown" status), the Titles importer
  actually writing IndexedDB, and the full 81k-event load beyond one click.
