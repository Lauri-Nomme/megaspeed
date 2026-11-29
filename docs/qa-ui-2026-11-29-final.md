# Final verification pass — the UI work of v0.30.0 … v0.35.0

**Scope:** the running app **v0.35.0** (`23ac42e`), tenant `demo-tlla`, store snapshot 2026-11-22 05:00:44 UTC,
headless Chromium 1600 × 1000, DPR 1, one persistent profile. Identifiers substituted per the public-repo rule;
the DOM was read with the real keys and this file renames them (`DEMO-…`, `demo-tlla`, `DEMO/widget#…`).
**What this pass is:** the final measurement of the six UI releases (`v0.30.0` … `v0.35.0`) against
`docs/ui-rules.md` (UI-1…UI-15), `docs/qa-ui-2026-11-29.md`, `docs/qa-ui-2026-11-29-verify.md` and the numbers
those releases claim in `STATE.md`. Read-only: no tracked file changed, the server was not restarted, the store
was opened read-only.
**Method:** navigation the way a user does it — sidebar clicks, Delivery tab clicks, the `go to ticket…` box, an
Epics row click, a sprint history-strip click, and two full `location.href` loads where load order matters. Every
view was allowed to paint before anything was read: `#main`'s `innerText.length + innerHTML.length` stable for 8
consecutive 120 ms polls (the first visit to a view fetches, and a shorter wait reads the placeholder — that
mistake produced one bogus “0 tables” reading here, discarded). Instruments: `getBoundingClientRect`,
`getComputedStyle`, `checkVisibility({contentVisibilityAuto, opacityProperty, visibilityProperty})` (so a closed
`<details>` is not counted), `scrollWidth`/`clientWidth`, `aria-sort`/`aria-pressed`, `elementFromPoint`,
`document.activeElement`, synthetic `PointerEvent`/`MouseEvent`/`KeyboardEvent`, and the app's own
`window.__megaspeed` state for cache membership. **No screenshot is used as evidence anywhere below.**
**Titles cache in this profile:** 57 keys, 55 of them prefixed `extLoad:`, newest today. A bare key is a defect
only when the key is cached; uncached keys are called out where they occur (Rules: 3).
**Footprint I left:** theme dark, density M, titles on, Blocking level `role/queue`, sprint selection S348 (from
the closed-sprint test), Delivery tab `All`. One profile-local artefact is a QA probe title
(`DEMO-57507` → `a hovered title`), not a product defect.

---

## 1. Verdict

**9 of the 15 rules hold as written; 6 do not.**

- **Holding (all pages they apply to): UI-2, UI-4, UI-5, UI-6, UI-7, UI-9, UI-11, UI-12, UI-14.** Each is a
  measurement, not an inference — the crumb table in §4.3, the sort cycle in §4.4, the toggle backgrounds, the
  `#meta` lengths, the crosshair readout == `<title>` equality, the token-resolved fills.
- **Not holding: UI-1** (a 99-row list on Delivery · Aging renders 33 cached keys with no title at all),
  **UI-10** and **UI-15** (the same defect: 5 numeric cells on Overview are narrower than their own value, at the
  accepted 1600 width), **UI-13** (the Aging tab states “99 no live PR” twice), **UI-8** (2 Timeline rows still
  say `stuck on 0 people` beside a `—` holder), **UI-3** (canvas values are hover-only; the keyboard path is
  Enter → text twin, not a focus tooltip).
- **Worst remaining item:** **UI-1 on Delivery → Aging.** `#aging-replan` (“No live PR — close or re-plan”)
  renders **99** `<a class="keys">` anchors, **33** of them cached keys, with **no `data-ticket`**, **no native
  `title`** and no inline label — so neither the inline form nor the popover nor the native tooltip exists for a
  third of that list. It is the rule's headline obligation, on a page a delivery manager works daily, and it is
  the only surface where the v0.31/v0.32 title work never landed.

The two releases' headline claims do reproduce: titles survive every in-page control (0 of 137 sprint keys lost,
0 of 18 epic keys lost, 5/5 on the Aging table), the crosshair readout is byte-equal to each sample's `<title>`,
the YAH routes every crumb, and the epic redirect leaves a correct URL that survives a reload.

---

## 2. Matrix

`ok` = measured on that page; a number = the measured value; `—` = the page has no surface the rule applies to
(no keys / no visual / no sortable header), counted as ok by absence; **VIOL** = the rule is broken there.
Page states, 20: **Ov** Overview · **D-A / D-G / D-B / D-O** Delivery All / Aging / Blocked / Oldest ·
**Tl** Timeline · **Tr** Trend · **Bk-r / Bk-p** Blocking role-queue / people · **Q** Queue · **Ru** Rules ·
**Po** Policy lab · **So** Sources · **Ti** Titles · **Ep** Epics · **Ep1** epic DEMO-52121 ·
**Sp** Sprint S353 (active) · **Sp-c** Sprint S348 (closed) · **Tk** Ticket DEMO-58511 · **Rd** epic redirect.

### 2.1 UI-1 … UI-8

| page | UI-1 titles | UI-2 YAH / `←` | UI-3 values | UI-4 sort | UI-5 toggles | UI-6 env once | UI-7 numbers | UI-8 absent |
|---|---|---|---|---|---|---|---|---|
| Ov | ok 8/8 cached, 0 bare, 4 inline + 4 hover-with-title | ok `dataset · Overview`, 0 `←` | — no chart | — | ok Tt `rgba(104,192,252,.14)` + accent border | ok meta 81, tenant ×1, `1 d = 8 h` ×0 | ok `≈326 d 2 h … business hours · over 90 calendar days · 3469 measured waits`; `31% … n=139` | ok 0 dash columns; blocked defined |
| D-A | ok 9 anchors, 8 cached, 8/8 `KEY — title` | ok | — | — | ok tab `.on` bg `rgb(59,63,66)` | ok 99 | ok `median × unavailable — cohort too small (N=8 < 10)` | ok `IMPACT` = `≈54 min` / `none` / `≈0 min`, 0 dashes |
| D-G | **VIOL 33 of 99 bare** (replan list); aging table 5/5 titled | ok | ok `svg.aging-plot` role=img + 6 `<title>` | — | ok | ok 112 | ok holders named, `×p85` titled | ok |
| D-B | ok 1/1 | ok | — | — | ok | ok 99 | ok | ok empty state names meaning + setting |
| D-O | ok 2/2 (+1 replan row titled) | ok | — | — | ok | ok 99 | ok | ok |
| Tl | ok 39/39 cached, 0 bare, 39 hover-with-title | ok | part: twin **298 lines**, hover value; **focus + → gives no tooltip** | — | ok lanes/actors segs distinct | ok 108 | ok `0/98 closed sprints on time` + 134/106/28 title | **VIOL** 2 rows `stuck on 0 people` + holder `—` |
| Tr | — 0 keys | ok | ok 13 dots `tabindex=0`, `role=img`, aria == `<title>`, 13-row table | — | ok week/sprint pills differ | ok 88 | ok `n=30` carriers | ok |
| Bk-r | — | ok | ok canvas + 2 tables; Enter → twin | — | ok level select synced | ok 109 | ok `326 d 2 h … (business hours)` | ok 0 dashes |
| Bk-p | — | ok | ok 28 nodes / 192 edges; twins **open by default** (page 6,761 px) | — | ok | ok 112 | ok | ok |
| Q | — | ok | ok twin **23 lines**, first line = first stream, Enter opens + focuses summary | — | ok level toggle | ok 106 | ok `sampled every 24 h over 90 calendar days` | ok column dropped with a sentence |
| Ru | ok 117 keys / 6 cached (5 hover + 1 inline) / 3 bare **uncached** | ok | ok sparkline `role=img` + 8 `<title>` | — drill tables not sortable | ok rule-level toggle | ok 107 | ok `92 % 77 / 84` yields | ok 0 dash columns |
| Po | — | ok | — | — | ok preset pills | ok 85 | ok `≈1 d 5 h`, `tolerance ±20 %` | ok `baseline failed` with the reason |
| So | — | ok | — | — | ok | **tenant ×3** (picker + `tenant demo-tlla` + `store …/demo-tlla.duckdb`) — the recorded provenance exception | ok | ok |
| Ti | — | ok | — | — | ok `Titles on` pressed | ok 33 | ok `57 of 2392 keys have a title` | ok 4 numbered steps |
| Ep | ok 7 inline title cells + 56 cells with `KEY — title` | ok `dataset · Epics` | — | ok `none → ascending → descending → none`, typed (`DEMO-990 < DEMO-1010 < DEMO-1415 < DEMO-1966`) | ok | ok 33 | ok `16/31` + cell titles `16 of 31 stories` | ok |
| Ep1 | ok 26 keys / 18 cached / **all inline**, 0 lost after order+zoom | ok `dataset · Epics · DEMO-52121` | ok burn-up 16 points / **16 lines**; Gantt 31 rows / 32 lines; 62 `now` segments 62 titled | — | ok zoom/order/state chips | ok 33 | ok `12 % of the cycle is unmeasured` | ok 8 ellipsized `now` segments, 8/8 titled |
| Sp | ok 137/137 cached, 0 bare, 39 hover-with-title; **0 lost** after points/stories/owner/segment/show-done | ok `dataset · Timeline · …S353` | ok burn-up 11 points / 11 lines, 29 Gantt rows `tabindex=0` + aria | — risk table not sortable | ok stories/points + group pills | ok 33, `#honesty` empty | ok `39 of 41 (95%)`, `33 committed · 8 adopted (20%)` | ok `carried in?` `yes · S351`/`no`, 0 dashes |
| Sp-c | ok 46 keys / 12 cached / 3 hover, 0 bare | ok | ok burn-up **32 points / 32 lines** | — | ok | ok 33 | ok | ok |
| Tk | ok head `sprint story 33` on a **cold** deep link (prefix stripped) | ok `dataset · Delivery list · DEMO-58511`; **both crumbs route**; 0 `←` | ok segment table + boundaries | — | ok benchmark toggle | ok 88 | **minor** `100% of the change unmerged` vs `100 % of the change` (1 each) | ok 0 dash cells |
| Rd | — | redirect leaves `?view=epic&epic=DEMO-1010` | — | — | — | ok | — | — |

### 2.2 UI-9 … UI-15

| page | UI-9 keyboard | UI-10 overflow | UI-11 palette | UI-12 empty state | UI-13 fact once | UI-14 crosshair | UI-15 columns |
|---|---|---|---|---|---|---|---|
| Ov | ok ⓘ opens, Esc closes; focus ring `solid 2px rgb(104,192,252)`, `:focus-visible` matched | **1600 ok** (Δ0); 1280 max right **1280**; **VIOL 5 `c-dur` cells clip 102→88** | ok | ok blocked definition | ok | — | **VIOL** numeric 88 px < 102 px content |
| D-A/G/B/O | ok rows focusable, tabs `role=tab` | ok Δ0; 1280 Δ0 | ok | ok | **VIOL (G)** `99 no live PR` ×2 | — | ok 1048 in 1048 pane; columns 191/229/175/95/154/103/101 |
| Tl | ok canvas `tabindex=0`, Enter → twin, Esc on popover | ok Δ0; 1280 max 1280, 2 note cells ellipsize w/ title | ok | ok | ok | — (canvas, not a line chart) | ok 467/150/170/110/467 |
| Tr | ok dots focusable | ok Δ0 | ok | ok | ok | — | ok 720 wide, 3 cols |
| Bk-r/p | ok canvas `tabindex=0`, Enter/Space → summary focused | ok Δ0; 1280 1100 in 1100 | ok | ok | ok | — | ok |
| Q | ok canvas Enter opens twin | ok Δ0; 1280 1010 | ok | ok | ok | — | ok **200/310/130/130/240** = 1010 |
| Ru | ok `<details>` drills keyboard-openable | ok Δ0 @1600 (1402 in 1420); 1280 1082, 1 clipped cell w/ title | ok | ok | ok | — | ok |
| Po | ok `Run scenario` `disabled` + `aria-disabled` + reason | ok | ok | ok | ok | — | n/a |
| So | ok | ok | ok | — | tenant ×3 (see UI-6) | — | ok |
| Ti | ok toggles/inputs labelled | ok | ok | ok 4 steps | ok | — | n/a |
| Ep | ok sort buttons carry the full meaning (`th[aria-label]` “stories done / total stories”) | ok Δ0; 1280 table 1100 | ok | — | ok | — | **ok** 120/900/95/95/120/90 = 1420, title **63.4 %**, 0 clipped; titles off 120/95/95/120/90 = 520 |
| Ep1 | ok Gantt rows/segments focusable | ok Δ0; 1280 1280 max, 4 at-risk cells w/ title | ok | ok “no target window for this epic” | ok `16 of 31` ×1 | — | ok |
| Sp | ok 29 Gantt rows focusable, 2 px ring | ok Δ0; **1280 Gantt 1100 in 1100**, one `now` label 2 px past (1282) | ok | ok forecast withheld with reason | ok `41 stories` ×1, `S353` ×3 | **ok** overlay **92 % × 79 %** of the SVG, 3 markers, readout == `<title>` at 15/50/85 %, ←/→/Home/End/Esc, no re-render | ok risk table 1420 |
| Sp-c | ok | ok Δ0 | ok | ok | ok `29 stories` ×1 | ok same widget | ok |
| Tk | ok | ok Δ0, bar fits | ok | ok `No ticket DEMO-99999 … Check the key, or switch to a dataset that holds it` | ok | — | ok |
| Rd | ok | ok | ok | — | — | — | — |

Full `#meta` lengths (UI-6, all ≤ 120): Ov 81 · D-A 99 · D-G 112 · D-B 99 · D-O 99 · Tl 108 · Tr 88 ·
Bk-r 109 · Bk-p 112 · Q 106 · Ru 107 · Po 85 · So 90 · Ti 33 · Ep 33 · Ep1 33 · Sp 33 · Sp-c 33 · Tk 88.
`1 d = 8 h` occurrences outside the ⓘ panel: **0** on all 20 states; the ⓘ panel itself prints it (1,201 chars
of context) and Esc closes it.

---

## 3. Violations, ranked

### 3.1 UI-1 — the Delivery · Aging “close or re-plan” list renders 33 cached keys with no title (**worst**)

**Evidence.** `#aging-replan` → `table.compact` 99 rows, third column `c-id`. Every key cell is
`<a class="keys" href="…#ticket/DEMO-38566">DEMO-38566</a>`: measured **99** anchors, **0** with a `title`
attribute, **0** with `data-ticket`, **0** with an inline title. **33** of the 99 are keys present in
`state.titles` (e.g. `DEMO-38566`, `DEMO-47870`, `DEMO-49031`, `DEMO-53752`). Because there is no `data-ticket`,
`wireTitlePopover` cannot open either — hover gives the browser's nothing.
The rest of the same page is correct: `table.aging` has 6 rows and its 5 cached keys carry
`KEY — title` before and after a tab switch.
Source: `app/aging.js:350` — `` `<a class="keys" href="${esc(item.href)}">${esc(item.ticket || item.pr ||
item.object_id)}</a>` `` — the one remaining hand-built key anchor in the app; `app/tables.js` uses
`ticketLink()`, which is why the All tab's equivalent list (8 rows) is fully titled.

**Smallest fix.** Replace that anchor with
`ticketLink(item.ticket || item.pr || item.object_id, { base, cls: 'keys', titles: 'hover', titleMap })` (the
same call `tables.js:262` already makes), and add the harness assertion the v0.32 note asked for: a tab click
leaves `[data-title-resolved]` at the same count **and** `[data-ticket]` count unchanged.

### 3.2 UI-10 + UI-15 — the Overview “People diagnosis” mean-wait column is narrower than its value (at 1600)

**Evidence.** At the accepted 1600 × 1000: `table.compact.diagnosis` is 473 px; its `td.c-dur.num` measures
`clientWidth 88` against `scrollWidth 102` in **5 of 8 rows**, so `≈7 h 36 min` / `≈7 h 34 min` / `≈7 h 24 min` …
are visibly cut. The cell carries `title="≈7 h 36 min mean queue wait — person-hours from …"`, so the value is
recoverable, but the number itself is not readable — which is what UI-15 asks for (“numeric columns sized to
their content”) and what UI-10 asks for (“no table clips a column”).
This is the residue of the v0.32 1280 fix: the table went 1343 px → **367 px** at 1280 and the value column was
pinned at 88 px; before the fix the same cell had room. Same table at 1280: still 88 px, same 5 cells.
(The other UIs' numerics are fine: Queue 130/130, Delivery 103/101/95, Timeline 110, Epics 95/95/120.)

**Smallest fix.** Give `.diagnosis .c-dur` a `min-width: 112px` (102 px content + 10 px padding) and let the
`c-who` text column absorb it — at 367 px the panel has 72/207/88, so 72+195+112 still fits. Add a harness
assertion `td.scrollWidth <= td.clientWidth` on that table, which is what would have caught it.

### 3.3 UI-8 — two Timeline at-risk rows still say `stuck on 0 people` beside a `—` holder

**Evidence.** `table.at-risk-table`, 39 rows. `DEMO-58509` and `DEMO-60089` read
`stuck on 0 people | — | 5 h 3 min` (and `0 min`); the other 37 read `stuck on 2 people | JaKu + MaPa`. A count
of zero people is not a holder set, and a `—` in the holder cell is the dash UI-8 forbids. Recorded as
remaining work item 5 in `docs/qa-ui-2026-11-29-verify.md`; unchanged since the 2026-11-28 F14 residual.

**Smallest fix.** Where the holder set is empty, emit `no holder recorded` in the `WHO OWES` cell and
`waiting on nobody` (or omit the phrase) instead of `stuck on 0 people`.

### 3.4 UI-13 — Delivery · Aging states `99 no live PR` twice

**Evidence.** `#meta` = `snapshot 6 calendar days 23 h old · 6 in flight · 6 live · 0 past p85 · 99 no live PR ·
story clock · whole team`; the same screen's `span.aging-counts` = `6 open · 0 past p85 · 99 no live PR`. Counted
in `document.body.innerText`: `99 no live PR` **2**, `0 past p85` **2**. Every other view states its counts once
(Blocking `3 nodes` ×1, Queue `23 streams` ×1). UI-13 was fixed on epic and sprint in v0.32 and not generalised
to the view whose meta carries the most counts.

**Smallest fix.** Drop the `aging-counts` span (the tab labels already carry `Aging 6`, `All 8`), or move the
four counts out of `#meta` and keep the span.

### 3.5 UI-3 — canvas values are hover-only; the keyboard path is Enter → the text twin

**Evidence (unchanged in kind, improved in reach).** Timeline: a synthetic `pointermove` at the canvas centre
fills `.tip` with `S351 sprint · closed band … scope 26 stories · 46 points · 6 done by end · 10 late`; after
`canvas.focus()` + `ArrowRight` the `.tip` stays hidden. Queue: hover gives
`ViTa · person · at 2026-09-18 22:09 UTC · wip 1 · waiting · arrived 0 · left 0 · mean wait ≈2 d 1 h · solo 42
min · 1 %`; focus yields nothing. Blocking: same shape. The **v0.35 mitigation works and is measured**: all three
canvases carry `tabindex="0"`, `role="application"`, and an aria-label ending
“… Every value here is in the text view below; press Enter to open it.”; Enter on Queue opened
`<details>` and moved focus to its `<summary>`, Enter/Space on Blocking focused the summary of
`TEXT VIEW — 3 NODES · 4 EDGES`. So a keyboard user reaches the *same numbers* in one keypress, just not as a
tooltip.

**Smallest fix (if the rule is to be met literally).** On `focus`, write the focused lane/stream's sentence into
the existing `.tip` (the timeline already computes it on `pointermove`); one handler, no new markup.

### 3.6 UI-10 at 1280 — residual, cosmetic

Emulated the way the last report did (`#app.style.width = '1280px'`, then every visible element's
`getBoundingClientRect().right` against **1280**; `innerWidth` stays 1600, media queries do not fire). Measured on
all 15 page states:

- **No element passes 1280** on 14 of 15 states (`maxRight = 1280 = #app`'s right edge) — the 1343 px Overview
  clip of v0.31 is gone, and the sprint/epic Gantt is **1100 px in a 1100 px pane**.
- **Sprint:** one SVG `<text>` (`now`) ends at **1282** — 2 px inside the pane's `overflow-x: auto`.
- **16 cells ellipsize at 1280**: Overview 3 `c-id` (full value in `title`) + 5 `c-dur` (see §3.2) + 1 `c-who`
  (**no title**, `PRs waited for merge after approval`, 251→222), Timeline 2 `c-note` (titled), Epic 4 (titled),
  Rules 1 (titled). v0.34's “at 1280 every table has zero clipped cells” is therefore not exact; “no table leaves
  its pane” is.

### 3.7 Papercuts (not rule failures, recorded so they are not lost)

- **Ticket spacing:** `100% of the change unmerged` (header) vs `100 % of the change` (prose) — 1 each; the page
  otherwise uses the spaced form. Fifth QA round this has been seen.
- **Blocking text twin is open by default:** 3 `<details open>`; at role level the page is 1,223 px, at people
  level **6,761 px** with the canvas above the fold. Rules' 4 reliability drills are likewise open (page 5,786 px).
- **Epic “now” segments:** 62 segments, 8 ellipsize their own sentence, **62/62** carry the full sentence in
  `title` (rule satisfied; the fragment is still short).
- **`DEMO-… · sprint story N` fragments** on the epic at-risk column remain indistinguishable from each other
  (`sprint story 5` vs `sprint story 9`), though the full `KEY — title` is on the anchor.

---

## 4. Confirmed `STATE.md` claims, with the number I measured

### 4.1 v0.30.0 — the UI-rules QA pass, fixed

| claim | measured |
|---|---|
| Epics header and body share `epic · title · done · points · wait · state` | `thead th` classes `[c-key, c-title, c-done, c-points, c-wait, c-state]` **==** first row `td` classes; row `DEMO-990` reads `DEMO-990 | portfolio epic 1 | 0/0 | 0/0 | no open wait | done` |
| the `← Delivery list` chip is gone | `#main` contains **0** leaf nodes with `←` on all 20 states; the only `←` is `#history-back` in the topbar |
| Queue `PEER → SENTINEL` removed with one sentence | `table.response-table` headers `person · median · mean · p90 · never` (5), 19 rows, 0 dashes |
| Sprint `carried in?` reads `no` / `yes · S351` | 0 dash cells in the sprint risk table |
| Delivery `IMPACT` says `none`, no `–` | values `≈54 min, none ×6, ≈0 min`; 0 dash cells |
| Queue and Timeline canvases have a text twin | `the WIP chart as text · 23 streams · 24 h buckets over 90 calendar days` → `<pre>` **23 lines**; `the canvas as text · 8 sprint bands · 290 PR bars · 46 lanes · 8950 events` → **298 lines** |
| Trend's 13 dots are focusable | 13 `circle.trend-dot`, **13** `tabindex="0"`, `role="img"`, `aria-label` == `<title>` (`24 Aug: 44.6%`), `table.trend-table` 13 rows |
| Blocking text rows 178 → 26 px, no duplicate `WIP now` | node table 3 rows / edge table 4 rows at role level; headers `NODE · KIND · WAITED ON · WAITS · WAITS ON OTHERS · WIP NOW` (unique) |
| Delivery's table fits its 1048 px pane | `table.delivery` **1048** in `.table-wrap` **1048**, right edge = pane right |
| Overview wait states hours, window, `n` | `≈326 d 2 h MEASURED WAIT … business hours · over 90 calendar days · 3469 measured waits` |
| the 31 % rule carries `n` | `The team spends 31% of ticket cycle time in the created → ready segment n=139` |
| `0/98 closed sprints on time` names its population | `title` = `98 of 99 closed sprints clear the 3-story floor · 134 sprint ids in the sprint lens: 106 with a SPRINT object, 28 membership-only · target 80 %` |
| `0 blocked` is defined | visible `p.overview-blocked-definition`: `blocked = a requested change, a withdrawn approval, or an open blocker comment on the PR — set on the PR in the code host, not by a Jira status; waiting for a review is not blocked` |
| Policy `Run scenario` disabled with the reason | `disabled = true`, `aria-disabled="true"`, `title` = `the baseline failed validation, so a scenario result would be withheld …`; banner `baseline failed … scenario numbers are withheld (+139.9 %, tolerance ±20 %)` |

### 4.2 v0.31.0 / v0.34.0 — widths and the learned prefix

| claim | measured |
|---|---|
| the learned prefix persists per tenant, cold deep link | full load of `?…&view=ticket#ticket/DEMO-58511`: `.ticket-title-sub` = `sprint story 33` (no `extLoad:`), `localStorage['megaspeed.titlePrefix']` = `{"demo-tlla":"extLoad:"}`; **0** occurrences of `extLoad:` in `body.innerText` on Sprint, Epic, Epics, Overview |
| the Epics title cell no longer repeats the key | `td.c-title` = `portfolio epic 2`; `title` = `DEMO-1010 — extLoad: portfolio epic 2` |
| Trend rows are 26 px | 26 px on every bucket (Epics rows 26 px at density M) |
| Epics widths `120/900/95/95/120/90`, title 63.4 %, table 1420 | exactly `[120, 900, 95, 95, 120, 90]`, table **1420**, title **900/1420 = 63.4 %**, 0 clipped cells, page overflow 0 |
| headers shortened, full meaning in `title`/`aria-label`, each numeric cell titled | `th.c-done[aria-label="stories done / total stories"]`, `th.c-points[… "points done / total points"]`, `th.c-wait[… "oldest current wait"]`; cells `title="16 of 31 stories"`, `"34 of 61 points"`, `"no open story has a measured wait"` |
| Queue columns `200/310/130/130/240` = 1010 | exactly `[200, 310, 130, 130, 240]`, table 1010 |
| sorting untouched: `DEMO-990` before `DEMO-1010` | asc `DEMO-990, DEMO-1010, DEMO-1415, DEMO-1966`; desc `DEMO-58300 …`; `done` desc → asc → default |

### 4.3 v0.32.0 — one fact per screen, titles that survive a click, 1280

| claim | measured |
|---|---|
| sprint `41 stories` **1×**, `S353` **3×** | `body.innerText` counts: `41 stories` **1**, `S353` **3**; closed sprint S348: `29 stories` **1**, `S348` **3** |
| `#meta` = the snapshot chip alone (33 chars), `#honesty` empty | Sprint **33**, Epic **33**, Epics **33**, Titles **33**; `#honesty` = `""` on all four |
| 0 bare / 137 native after each in-page control | 137 anchors, 137 cached, **0** lost native title after `points`, `stories`, `group by owner`, `group by segment`, `show done` (each measured separately); 39 hover-only remain (risk table, full title on anchor + cell + popover) |
| epic `12/12` after an order/zoom click | epic DEMO-52121: 26 keys, 18 cached, **all inline**, 0 lost after `created`, `points`, `oldest now first`, `quarter`, `last 30 days` |
| the Delivery Aging tab keeps its titles | 5/5 cached anchors carry `KEY — title` on first paint and after `All → Aging → Blocked → Oldest → All` |
| Overview diagnosis 367/367 at 1280 | at emulated 1280 the table is **367** in a **367** panel, columns 72/207/88 (the value column cost is §3.2) |
| Gantt follows its pane: 1100 at 1280 | sprint Gantt **1100** in a **1100** pane at 1280; 1100 in 1420 at 1600 |

### 4.4 v0.33.0 — crosshair charts, a YAH that navigates

| claim | measured (closed sprint S348, 32 samples) |
|---|---|
| readout at 15 / 50 / 85 % | `24 Aug · scope 25 stories · done 0 of 29 stories · ideal 6 stories` / `27 Aug · scope 28 stories · done 6 of 29 stories · ideal 11 stories` / `2 Sep · scope 29 stories · done 8 of 29 stories · ideal 20 stories` |
| every series marks its intersection | 3 `circle.crosshair-dot`, distinct `cy` per series at each x (e.g. `14.6 / 114.7 / 91.9` at 50 %) |
| the readout equals the sample's `<title>` | at all three positions `titles.indexOf(readout) >= 0` (indices 1, 10, 13) |
| overlay covers the plot rect (92 % × 79 %) | overlay **659 × 149** in a **720 × 189** SVG = **92 % × 79 %**; `elementFromPoint` returns `rect.crosshair-overlay` at every tested x |
| keyboard steps, `aria-live`, Esc | `focus` + `→` → `3 Sep … done 9` → `3 Sep … done 10`, `←` back, `End` → `4 Sep … done 20`, `Home` → `21 Aug … done 0`, `Escape` → readout empty, `data-active="0"`, layer `display:none`; `#sprint-burnup-readout[aria-live="polite"]` |
| `pointerleave` restores the last-sample marker | after leave `crosshair-last` is visible at `cx=628` and the readout clears |
| scrubbing does not re-render | 10 moves in 203 ms: `svg.innerHTML.length` 17208 → 17216 (text nodes only), same nodes |
| every YAH crumb routes by its own href | **6 of 6** clicks change the URL and land on the named view: epic `dataset → ?view=overview`, `Epics → ?view=epics`; ticket `dataset → ?view=overview`, `Delivery list → ?view=delivery`; sprint `dataset → ?view=overview`, `Timeline → ?view=timeline&sprint=<id>&from=…&to=…` (the sprint keeps its lens) |

### 4.5 v0.35.0 — the recorded UI leftovers

| claim | measured |
|---|---|
| `#ticket/<EPIC>` no longer leaves the wrong URL | full load of `?tenant=demo-tlla&tf=1q#ticket/DEMO-1010` renders `?tenant=demo-tlla&view=epic&tf=1q&epic=DEMO-1010&scope=all`, `state.page = epic`; a **reload** stays on the epic |
| Back returns to the view you came from in one step | Delivery → `#ticket/DEMO-1010` → browser `history.back()` lands on `?view=delivery&tab=oldest…` (`Delivery list`) in one step. The **in-app** `#history-back` is disabled on that path (`{depth: 1, index: 0, canBack: false}`), so “Back” is the browser's, not the chip's |
| the verdict prose carries the title | `#11021 (<a data-ticket="DEMO-58511" title="DEMO-58511 — extLoad: sprint story 33" data-title-resolved="1">DEMO-58511<span class="key-title"> · sprint story 33</span></a>)` |
| Queue and Blocking canvases get the keyboard path | Queue Enter → `<details>` open, focus on `SUMMARY`, 23 lines, first line = the first drawn stream (`ViTa · person · ≈slow · mean 0.1 wip …`); Blocking Enter/Space → focus on `TEXT VIEW — 3 NODES · 4 EDGES` summary, aria-label names the drawn counts |
| the Epics table with titles off shrink-wraps to `120/95/95/120/90` = 520, 0 clipped | exactly `[120, 95, 95, 120, 90]`, table **520**, 0 clipped cells, titles on restored to `[120, 900, 95, 95, 120, 90]` = 1420 |
| 875 node tests | `node --test app/test/*.mjs` → **875 pass, 0 fail** |

### 4.6 Not a claim, but worth auditing

- **UI-11 source guard:** `git diff v0.29.0..HEAD -- app/*.js | grep '^+.*#rrggbb'` → **0**; the only match was a
  comment containing `#11021`. Computed fills of the newer widgets all resolve to tokens:
  `crosshair-dot` `#238FF9` (`--series-default`), `#94B4D4` (`--link`), `#73CF55` (`--cat-1`);
  `gantt-seg` `#53C9DF` (`--cat-2`), `#E8B84A` (`--phase-waiting` / `--cat-5`), `#8A8D93` (`--phase-closed`);
  `crosshair-last` / `trend-dot` `#238FF9`.
- **UI-9:** 27 `:focus-visible` rules in the sheet; programmatic focus **did** match `:focus-visible` here, so the
  ring is observed (`solid 2px rgb(104,192,252)`), and the title popover opened on `focusin`
  (`.title-pop` → `STORY DEMO-59919 · extLoad: sprint story 35 · from your Jira session · not stored`) and closed
  on Esc (`aria-expanded` true → false).

---

## 5. Unverified, and why

1. **A true 1280 / 1024 viewport.** This headless attach has no resize channel (`window.resizeTo` moves
   `outerWidth`, not `innerWidth`), so 1280 was emulated by constraining `#app` to 1280 px and comparing right
   edges against 1280 — the same method the previous report used. Media queries did not fire, so the *byte-level*
   1280 layout may differ; the numbers in §3.6 are content geometry under a 1280 box.
2. **The `1024 px` column** of the earlier report (Overview 281/281) was not re-measured; the rule's floor is 1280.
3. **Title popovers and tooltips as painted pixels.** Hover/focus values were read from the DOM
   (`.title-pop`, `.tip`, `title`/`aria-label`) after synthetic `PointerEvent`s; the native browser tooltip for a
   `title` attribute is not inspectable, so “the tooltip says X” means “the element carries X”.
4. **A real Tab traversal.** Tab order was not driven with real key presses; the tabbable list was read from the
   DOM (`skip-link` first). `:focus-visible` did match on `element.focus()` in this build.
5. **The drawer's Esc.** Row navigation works, but a harness-dispatched click selected a row without opening
   `.drawer`, so the overlay-close path was not exercised (unchanged from the previous pass).
6. **Titles-off byte-equality against a no-title store.** Checked structurally — with Tt off, Timeline 39/39 and
   Delivery 9/9 anchors render the bare key with the generic `open the ticket detail page for …` title, 0
   `KEY — title`, and the Epics title column is dropped (5 columns, 520 px) — but there is no second store with no
   titles to diff `outerHTML` against.
7. **Titles import / stale titles / cache TTL.** The profile's cache is fresh (newest today, oldest 2 days); the
   CSV, bookmarklet and OAuth transports and the stale-title rendering were not re-run.
8. **Phone layout** (`@media (max-width: 640px)`) was not measured.
9. **Boot-time console errors** were not captured (the harness attaches after load).
10. **One unreproducible observation, recorded as such:** twice, after in-app navigation, the Blocking page drew
    the **people** graph (28 nodes / 192 edges / `720 d 5 h`) while `#blocking-level` read `role / queue` and
    `state.blockingLevel` was `queue`; re-dispatching the `change` event redrew 3 nodes / 4 edges, and a fresh
    load of `?view=blocking` renders the role graph correctly, as does a load with `blockingLevel: "person"`
    (28 nodes, select `person`). It did **not** reproduce with a render-wait, so it is a suspicion about a stale
    payload, not a finding.

---

## 6. Screenshots index

Orientation only — every number in this file comes from the DOM above, and full-page `.app` captures are the
stitched kind that have produced artefacts twice. All under
`/data/personal/work/megaspeed/shots/qa-ui/` (never copied into the repo).

| file | shows |
|---|---|
| `final-01-overview.png` | Overview: verdict prose with the inline title, `0 BLOCKED` + its definition, the diagnosis panel |
| `final-02-delivery-aging.png` | Delivery · Aging: the aging table (holders, `×p85`), the `6 open · 0 past p85 · 99 no live PR` chip row |
| `final-03-replan.png` | `#aging-replan` alone: the 99-row “No live PR — close or re-plan” list — §3.1's evidence surface |
| `final-04-epics.png` | Epics portfolio: `EPIC · TITLE · DONE · PTS · WAIT · STATE` under its data, title 63 % |
| `final-05-sprint-crosshair.png` | Sprint burn-up with the crosshair at 55 % and the readout `27 Aug · scope 28 stories · done 6 of 29 stories · ideal 11 stories` |
| `final-06-epic.png` | Epic DEMO-52121: head card, Gantt, at-risk table |
| `final-07-ticket.png` | Ticket DEMO-58511: YAH `dataset · Delivery list · DEMO-58511`, segment bar, boundaries |
