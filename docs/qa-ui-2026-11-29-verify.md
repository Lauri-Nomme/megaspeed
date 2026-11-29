# Verification pass — the 2026-11-29 UI-rules findings, on v0.31.0

**Scope:** the running app **v0.31.0** (`46a2cc53`), tenant `demo-tlla`, snapshot 2026-11-22 05:00 UTC,
headless Chromium at 1600 × 1000, DPR 1. Identifiers substituted per the public-repo rule; the DOM
was read with real keys and this file renames them (`DEMO-…`, `demo-tlla`, `DEMO/widget#…`).
**What this pass is:** a re-measurement of `docs/qa-ui-2026-11-29.md` (24 findings) and
`docs/ui-rules.md` (12 rules) against the v0.30.0/v0.31.0 fixes. **Not** a hunt for new work — every
claim below is either a re-run of a 2026-11-29 repro or a rule the pass is required to walk.
**Method:** sidebar clicks, tab clicks, the `go to ticket…` box, row/key clicks; each view was
allowed to paint (marker element + text-length stable for three polls, then a settle) before anything
was read. Instruments: `getBoundingClientRect()`, `getComputedStyle()`, `aria-sort`, `scrollWidth`,
`checkVisibility({contentVisibilityAuto})`, `document.activeElement`, and one `location.href` full
navigation for the deep-link check. No screenshot is used as evidence below.
**Titles cache in this profile:** 57 keys, 55 of them prefixed `extLoad:`, oldest 2 days, newest
today. A bare key is a defect only when the key is cached; uncached keys are called out separately.
**Footprint:** server not restarted, store read-only, no tracked file changed; the only browser-side
state I left is the profile's own (sort reset to the default `trouble`, dark theme, density M,
titles on).

---

## 1. Verdict

**21 of the 24 findings are fixed, 1 is partly fixed, 2 are open.**

- **Fixed (measured):** the Epics header/enumeration (F1), the ticket head prefix (F4), the `←`
  backlink (F5), the Queue and Timeline text twins (F6/F7), focusable Trend dots (F8), the Blocking
  text view (F9), the four lone numbers (F10–F13), the three dash columns (F14–F16), the 1600 px
  Delivery overflow (F17), the two clipped cells (F18/F19), the three empty states (F21–F23). See §2
  for the value behind each.
- **Partly fixed:** F3 (titles in list cells). On **first paint** every cached key on all 11 page
  states either prints `KEY · title` inline or carries `KEY — title` on the anchor/cell plus the
  `data-ticket` popover — the only exception is one cached key in the Overview's verdict prose. But
  the inline labels are re-applied by `renderTitles()` only at the end of a *page* render, so the
  in-page controls that call `renderSprintPage()` / `renderEpicPage()` / the Delivery Aging branch
  re-render the markup without it: on the sprint page a unit click drops **96 of 137** keys back to
  the bare key (native title gone), on the epic page an order click drops the 5 at-risk inline
  labels, and the Delivery **Aging** tab loses all 5 (the aging branch returns before
  `renderTitles()`). The popover itself still opens on hover/focus from the cache, so no title is
  unreachable — but the inline + native-title obligation the release claims is lost after one click.
- **Open:** F20 (1280 px overflow — the known item: the Overview "People diagnosis" table is
  1343 px inside a 367 px `overflow: hidden` panel, so its last column is cut at 1280; the sprint
  and epic Gantt is 1120 px in a 1100 px pane) and F24 (the Timeline canvas still gives a value on
  hover only; keyboard focus leaves the tooltip hidden — the new text twin is the keyboard path).

**The 12 rules on the pages checked:** 9 hold — **UI-2, UI-4, UI-5, UI-6, UI-7, UI-8, UI-9,
UI-11, UI-12**. **UI-3 is partial** (every visual has a value and a text twin, but the canvases do
not give a value on *focus*). **UI-1 fails on interaction** (F3 above). **UI-10 fails at 1280**
(passes at 1600 on all 14 page states: the 12 sidebar views plus epic and ticket). Matrix in §2.1.

---

## 2. Findings table

`fixed` = the 2026-11-29 repro no longer reproduces, measured; `partial`/`open` = it does. The
report's 24 violations are the ones its own fix commits group as UI-1 ×4, UI-2 ×1, UI-3/9 ×5 (the
Timeline canvas had two distinct defects), UI-7 ×4, UI-8 ×3, UI-10 ×4, UI-12 ×3.

| id | claim (2026-11-29) | measured on v0.31.0 | status |
|---|---|---|---|
| F1 | Epics portfolio's header row is one column left of its data | `table.epic-table` `thead th` = `[c-key epic, c-title title, c-done stories done, c-points points, c-wait oldest wait, c-state state]`; first row `td` classes in the same order; row DEMO-1010 reads `DEMO-1010 \| portfolio epic 2 \| 1/1 \| 3/3 \| settled \| done` | **fixed** |
| F2 | The Epics title cell repeats the key | title cell text is the title only (`portfolio epic 2`); `title` = `DEMO-1010 — extLoad: portfolio epic 2`; 7 of 71 rows cached → 7 titled cells, 64 empty (no cache, correct) | **fixed** |
| F3 | List cells render the key alone (8 surfaces) | first paint: Overview 3 with a title in the text + 4 with it on hover; Delivery All/Blocked/Oldest all hover-only; Timeline 39/39 hover-only; Rules 6 cached (1 text + 5 hover); epic at-risk 12 cached (5 hydrated inline labels + 7 Gantt labels with the title in the text); sprint 137 anchors, **98 with a title in the text** (57 hydrated inline + 41 Gantt-baked) and 39 hover-only; Epics 7 inline title cells. **After an in-page control:** sprint unit click → 96/137 bare, native title 0/137; epic order click → 5 cached at-risk keys lose inline + all 12 lose the native title; Delivery Aging tab click → 0/5 resolved (0 inline, generic tooltip). **Prose:** `p.verdict-sentence` on Overview prints `#11021 (DEMO-58511)` with no title (DEMO-58511 is cached) | **partial** |
| F4 | Ticket head keeps the `extLoad:` prefix | `#page-title` = `DEMO-58511`, `.ticket-title-sub` = `sprint story 33`, its `title` = `DEMO-58511 — extLoad: sprint story 33`. A full navigation to `?…&fresh=…#ticket/DEMO-58511` (cold session, same profile) renders `sprint story 33` with **no** `extLoad:`; `localStorage.megaspeed.titlePrefix` = `{"demo-tlla":"extLoad:"}` | **fixed** |
| F5 | `← Delivery list` chip beside the YAH on the ticket page | `#ticket-back` absent; `#main` contains **0** `←` text nodes on every page checked; the only `←` is `.history-back` in the topbar (`inMain: false`, title `back — …`), the allowed PRD-48 control | **fixed** |
| F6 | Queue canvas has no text alternative | `#queue-wip-text details` summary `the WIP chart as text · 23 streams · 24 h buckets over 90 calendar days`, `<pre>` **23 lines** (one per stream); hover gives `ViTa · person · at 2026-08-29 03:41 UTC · wip 0 · waiting · arrived 0 · left 0 · mean wait ≈2 d 1 h · solo 42 min · 1 %` | **fixed** |
| F7 | Timeline canvas has no text alternative | `#timeline-text details` summary `the canvas as text · 8 sprint bands · 290 PR bars · 46 lanes · 8950 events in the window`, `<pre>` **298 lines**; hover gives e.g. `8 events ≤ 1 h 45 min apart · lane FuSu · window 2026-09-11 09:57 → 10:41 UTC` | **fixed** |
| F8 | Trend's 13 dots are not focusable | 13 `circle.trend-dot`, **13** with `tabindex="0"`, `role="img"`, `aria-label`/`<title>` (`24 Aug: 44.6%`); `table.trend-table` 13 rows with `bucket \| flow efficiency \| n` | **fixed** |
| F9 | Blocking text view is 178 px rows and repeats `WIP now` | 3 nested `<details>` (`text view — 28 nodes · 192 edges`, `nodes · 28`, `edges · 192`); every row **26 px**; headers unique: `node, kind, waited on, waits, waits on others, WIP now` (no duplicate) | **fixed** |
| F10 | Overview wait has no window, no n, no clock | `[data-kpi=wait]`: `≈326 d 2 h measured wait … business hours · over 90 calendar days · 3469 measured waits` | **fixed** |
| F11 | `31%` carries no n | verdict rung: `The team spends 31% of ticket cycle time in the created → ready segment n=139` | **fixed** |
| F12 | `0/98 sprints on time` has three unreconciled denominators | `.sprint-ontime` title: `98 of 99 closed sprints clear the 3-story floor · 134 sprint ids in the sprint lens: 106 with a SPRINT object, 28 membership-only · target 80 %` | **fixed** |
| F13 | Blocking's `720 d 5 h` names no clock | `#meta`: `… 720 d 5 h measured wait (business hours) …` | **fixed** |
| F14 | Queue `PEER → SENTINEL` is `—` in 19/19 rows | no such `<th>`; response columns are `person, median, mean, p90, never`; one sentence above: `this store records no peer approval followed by the sentinel's on the same request, so the peer → sentinel column is not shown…` | **fixed** |
| F15 | Sprint `carried in?` is `—` in 39/39 rows | 39 rows, **0** dashes; cells read `yes · S351`, `no`, `yes` | **fixed** |
| F16 | Delivery `IMPACT` is `–` in 7/8 rows | 0 dashes; cells read `none` (with the "no dependents" reason in the drill) and `≈54 min`; no all-dash column anywhere in any visible table (census over 10 views) | **fixed** |
| F17 | Delivery table 1120 px in a 1048 px pane at 1600 | `table.delivery` **1048** in `.table-wrap` **1048**; `th.c-impact` right **1228** = pane right; `scrollWidth 1048 / clientWidth 1048` | **fixed** |
| F18 | Timeline at-risk note cell clips 16+ PRs with no title | 39 note cells, 1 clipped (`1551/467`), **39/39** carry the full value in `title` | **fixed** |
| F19 | Six epic `now` segments clip with no title | 6 clipped (`183/96`, `147/101`, `160/102`, `115/100` …), **6/6** carry the full sentence in `title` | **fixed** |
| F20 | At 1280 px, content runs past the viewport | see §2.2. Emulated 1280: Overview `People diagnosis` table right **1343**, in a **367 px** `section.panel` with `overflow: hidden` → the `≈2 d 1 h` column is cut 63 px with no scroller; sprint and epic Gantt `svg` **1120** right **1300** (20 px past, inside an `overflow-x: auto` pane). 1024: Overview +149, Delivery +174, Sprint/Epic +276, Queue +96, Ticket +255 | **open** |
| F21 | `0 blocked / nothing blocked` defines nothing | visible `p.panel-note.overview-blocked-definition`: `blocked = a requested change, a withdrawn approval, or an open blocker comment on the PR — set on the PR in the code host, not by a Jira status; waiting for a review is not blocked`; the KPI's `.stat-note` also carries it as `title` | **fixed** |
| F22 | Delivery `Blocked 0` empty state names no meaning/setting | `Nothing blocked — good. Blocked means a requested change, a withdrawn approval, or an open blocker comment on the PR — set on the PR in the code host, not by a Jira status; waiting for a review is not blocked.` | **fixed** |
| F23 | Policy `Run scenario` is enabled and inert | `#policy-run.disabled = true`, `aria-disabled="true"`, `title` = `the baseline failed validation, so a scenario result would be withheld — there is nothing to run until the model reproduces this store`; the banner prints `baseline failed … scenario numbers are withheld` | **fixed** |
| F24 | Timeline canvas focus + ArrowRight show/hide nothing (keyboard reads no value) | canvas `tabindex=0 role=application aria-label="Event timeline, 24 Aug … 46 actor lanes …"`; focus leaves `.tip` hidden (measured after clearing hover); the keyboard path is the 298-line text twin | **open (mitigated)** |

### 2.1 Rule matrix

`ok` = measured on all applicable pages; `part`/`VIOLATION` name the page.

| rule | verdict | measured |
|---|---|---|
| UI-1 | **VIOLATION** | first paint ok on 10 of 11 page states; Delivery Aging tab-click loses 5/5; sprint/epic in-page controls drop 96/137 and 5/12; Overview verdict prose mentions `DEMO-58511` with no title |
| UI-2 | ok | YAH = `dataset · Epics · DEMO-990`, `dataset · Sprint · S353`, `dataset · Delivery list · DEMO-58511`; 0 `←` in `#main`; first level is `dataset`, not the tenant |
| UI-3 | **part** | text twins: Queue 23 lines, Timeline 298, Blocking 28+192 rows @26 px, Trend 13-row table, burn-up 11 lines; hover values on all five; **focus values**: Trend/burn-up have `aria-label` only, Queue/Timeline/Blocking canvases give no tooltip on focus (aria-label is the canvas sentence) |
| UI-4 | ok | Epics `aria-sort` cycles `ascending → descending → none` on a real `<button>`; key asc = `DEMO-990, DEMO-1010, DEMO-1415` (typed), desc = `DEMO-58300 …`; points asc/desc numeric (open points) |
| UI-5 | ok | Tt on `rgba(104,192,252,.14)` + accent border vs transparent + grey; theme dark `body` vs light `rgb(243,245,248)`; density S/M/L → rows 24/30/36 px, selected pill `rgb(59,63,66)` vs `rgb(47,49,50)` |
| UI-6 | ok (fact noted) | `#meta` lengths: Overview 81, Delivery 99, Epics 60, Sprint 88, Timeline 108, Trend 88, Blocking 112, Queue 106, Rules 107, Policy 85, Sources 90, Titles 35 — all ≤ 120. Tenant in the picker once; Sources prints it twice more in the Provenance block (`tenant demo-tlla`, `store megaspeed/demo-tlla.duckdb`), so that one screen carries the string three times — the fact the earlier pass recorded. `1 d = 8 h` appears **only** in the ⓘ panel (0/14 page states: 12 sidebar views + epic + ticket) |
| UI-7 | ok (minor) | wait/31 %/sprint count/blocking clock all carry companions (F10–F13); one spacing inconsistency remains on the ticket: `100% of the change unmerged` in the header vs `100 % of the change` in the prose |
| UI-8 | ok | no all-`—`/`–` column in any visible table on 10 views; Delivery impact computed (`none`), Sprint carried-in `yes · S351`/`no`, Queue column dropped with a sentence |
| UI-9 | ok | focus ring `2px rgb(104,192,252)` on the sort button, Gantt row, title links; popover opens on `focusin` and Esc closes (`aria-expanded` true→false); ⓘ opens on click and closes on Esc; Trend/burn-up are in the tab order |
| UI-10 | **VIOLATION at 1280** | 1600: `scrollWidth − innerWidth = 0` on all 14 states, worst right edge = 1600, one clipped Timeline cell keeps its `title`; 1280: Overview 63 px clipped (no scroller), sprint/epic 20 px (scroller); 1024 worse (§2.2) |
| UI-11 | ok | no added `#rrggbb` in the whole `app/` diff v0.29.0→v0.31.0 (`git diff … | grep '^+.*#rrggbb'` → empty); the only literals remain the pre-existing Jira type-glyph palette in `titles.js` |
| UI-12 | ok | the three flagged empty states now say what to do (F21–F23); no other empty state was in scope |

### 2.2 1280 / 1024 — how it was measured, and what it says

`window.resizeTo(1280, 900)` changed `outerWidth` 1600 → **800** while `innerWidth` stayed
**1600** — headless Chromium here has no resize channel, so a *real* 1280 viewport was still not
available. Fallback (the previous pass's method, re-checked with both spellings): set
`#app.style.width = '1280px'` (and separately `document.documentElement.style.width = '1280px'`,
same numbers), then compare every visible element's `getBoundingClientRect().right` against the
app box's right edge (**1280**), not `innerWidth` (still 1600). Media queries do not react, so the
byte-level layout at a true 1280 may differ — but the Overview clip is `overflow: hidden` on the
panel, which is width-independent.

| view | 1280: worst right | over the 1280 cap | 1024: over the 1024 cap |
|---|---|---|---|
| Overview | 1343 (`td.c-dur` in the **People diagnosis** table) | **63, clipped by `section.panel { overflow: hidden }`** | 149 |
| Sprint | 1300 (`svg`, 1120 wide) | 20 (inside `div.sprint-gantt { overflow-x: auto }`) | 276 |
| Epic (DEMO-56715) | 1300 (`svg`) | 20 | 276 (pane scrolls) |
| Delivery | 1280 | 0 | 174 (table 1018 in an 844 pane, scroller) |
| Queue | 1280 | 0 | 96 (table 940 in an 844 pane) |
| Ticket | 1280 | 0 | 255 (`p.context` 1083 px) |
| Epics, Timeline, Trend, Blocking, Rules, Policy, Sources, Titles | 1280 | 0 | 0 |

Measurement detail for the worst one: the panel is 367 px wide (right 1280); the table's three
cells end at 1083 / 1233 / **1343**; the third column (`≈2 d 1 h` mean wait) has 47 px past the
clip. `documentElement.scrollWidth` stays 1600 because the emulated body is 1600 wide — this is a
*content* overflow, not a page scrollbar, which is why it is a clip rather than a scroll.

---

## 3. Remaining work, ranked

1. **UI-10 at 1280 — the Overview "People diagnosis" table is clipped (63 px, no scroller); the
   sprint/epic Gantt is 20 px too wide.** Smallest fix: give `.panel` `overflow-x: auto` (or make
   the diagnosis table `table-layout: fixed; width: 100%`), and give the Gantt SVG `max-width:
   100%` with its existing `viewBox` so the 1120 px frame scales into the 1100 px pane. The
    ticket/queue/delivery overflows at 1024 are the same class but outside the rule's 1280 floor.
2. **Titles vanish after an in-page control (UI-1).** Sprint `stories/points`, group and
   show-done; epic zoom/order/state/burn-up; Delivery Aging tab. Smallest fix: in those click
   handlers replace the bare `renderSprintPage()` / `renderEpicPage()` with
   `renderTitlesChrome()` (it re-renders the titled view and then hydrates; calling `renderTitles()`
   *inside* the render functions would recurse through `renderTitledViews`), and move
   `renderTitles()` above the early `return` in the `aging` branch of `renderDeliveryPage()`.
   Assert in the harness that a unit click leaves `[data-title-resolved]` at the same count.
3. **The Overview verdict prose mentions a cached key with no title.** `p.verdict-sentence` prints
   `#11021 (DEMO-58511)`. Smallest fix: wrap the key in `n(key, { titles: 'inline' })` (or give the
   sentence a `data-ticket` on the key) so UI-1's "inline mentions" covers it; the sentence is
   already built from the cache.
4. **Timeline canvas keyboard value (UI-3/UI-9).** Focus + arrows still leave `.tip` hidden; the
   text twin is the only keyboard path. Smallest fix: on `focus` move a readout element to the
   focused lane/band's sentence (or make the twin the documented answer and put its link in the
   canvas `aria-description`). The same gap exists on the Queue and Blocking canvases.
5. **Two at-risk rows still read `stuck on 0 people`** (DEMO-58509, DEMO-60089) on the Timeline —
   the 2026-11-28 F14 residual, unchanged by this release. Smallest fix: when the holder set is
   empty say `no holder recorded` (UI-8's "state the absence once"), not a count of zero people.
6. **The epic at-risk inline label clips the only distinguishing part.** The 190 px column renders
   `DEMO-58510 · sprint…` — every story is `sprint story N`, so the fragment says nothing. Raise
   `EPIC_ATRISK_CHARS` or clip the *key-side* less and put the remainder in the title (the full
   `KEY — title` is already on the anchor).
7. **One spacing convention on the ticket:** `100% of the change unmerged` (header) vs
   `100 % of the change` (prose). Pick one; the rest of the page uses the spaced form.
8. **The Blocking text twin is open by default:** 3 `<details open>` make the page 6,761 px
   (text view 5,882 px). Collapse the outer one; the canvas stays above the fold.

---

## 4. Method limits

- **Viewport.** `window.resizeTo` does not change `innerWidth` in this headless attach (outerWidth
  went to 800, innerWidth stayed 1600). 1280/1024 were emulated by constraining `#app` (and
  `documentElement`) and measuring content right edges against the 1280/1024 box; media queries do
  not fire under either method. The 1600 numbers are real. Treat the 1024 row as indicative; the
  Overview 1280 clip is unconditional because its panel is `overflow: hidden`.
- **Focus synthesis.** Focus was set with `element.focus()`; Chromium does not match
  `:focus-visible` for programmatic focus, so the `:focus-visible` rings on `circle.trend-dot` and
  `circle.burnup-hit` are asserted from the rule (CSS exists) but not observed. No real Tab
  traversal was driven; activation was measured by calling `.click()` on a focused `<button>`
  (Enter/Space key dispatch alone cannot be isolated from the click handler).
- **Hover.** Canvas tooltips were produced with synthetic `mousemove` at measured coordinates; the
  native SVG `<title>` tooltips are not inspectable from the DOM, so "hover gives a value" is
  claimed from the `title`/`aria-label` text, not from a painted tooltip.
- **The deep-link check** is a full `location.href` navigation in the same profile (same
  `localStorage`), which is what a fresh tab shares; it is not a new browser profile. Tenant-keyed
  persistence is therefore verified for `demo-tlla` directly and for "another tenant restores
  nothing" only from the stored map shape (`{"demo-tlla": …}`) and the unit tests, not by switching
  tenants.
- **Drawer Esc** remains unverified: a synthetic row click selects the row and opens the inspector,
  not `.drawer`, so the overlay-close path was not exercised. The ⓘ panel's Esc and the title
  popover's Esc were exercised.
- **Titles cache.** 57 keys / 55 `extLoad:` / 0–2 days old; stale-title rendering and the import
  transports were not re-run (not part of the 24).
- **One browser, three websocket clients.** The page reloaded once mid-run (a fresh navigation I
  asked for, plus one automatic reconnect); the helper object was re-installed after each reload and
  no measurement spans a reload.
- **Screenshots** are orientation only and are not cited as evidence anywhere in this file.

---

## 5. What still works, worth keeping

The two text twins are genuinely readable (23 and 298 lines), the Trend table is 26 px rows with the
full censoring sentence kept on one line, the ticket head strips the learned prefix even on a cold
deep link, the Epics portfolio reads its values under the right labels, and the three former dash
columns are now one sentence each. The queue/timeline hover readouts carry units and windows, and the
epic at-risk table names holder + sprint + reason on every row it renders.
