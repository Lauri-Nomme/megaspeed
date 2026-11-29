/* UI-10 at 1280 / 1024, and the Timeline canvas's keyboard path (UI-3/UI-9).
 *
 * 2026-11-29 QA F20: at an emulated 1280, the Overview's **People diagnosis**
 * table was 1343 px inside a 367 px `overflow: hidden` panel — the mean-wait
 * column was cut with no scroller — and the sprint/epic Gantt was 1120 px in a
 * 1100 px pane. F24: the Timeline canvas answered on hover only, so a keyboard
 * user's focus + arrows left `.tip` hidden.
 *
 * The harness cannot resize (`innerWidth` stays 1600), so the measurement was
 * taken with `document.documentElement.style.width = '1280px'` / `'1024px'`
 * plus one dispatched `resize` (which is what makes the Gantt re-draw at the
 * new frame width), comparing every element's `getBoundingClientRect().right`
 * against the app box's right edge. The browser numbers are recorded with the
 * commit; what `node --test` owns below is the **CSS arithmetic** those numbers
 * follow — the widest fixed table and the Gantt frame fit inside 1024 — plus the
 * keyboard wiring.
 *
 * Run: node --disable-warning=MODULE_TYPELESS_PACKAGE_JSON --test app/test/
 */
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

import { GANTT_WIDTH, ganttGeometry } from '../gantt.js';
import { sprintGantt } from '../sprint.js';
import { epicGantt } from '../epic.js';

const read = (path) => readFileSync(new URL(`../${path}`, import.meta.url), 'utf8');

/** The declared `width` of one rule, in px, from style.css. */
function widthOf(css, selector) {
  const pattern = new RegExp(`${selector.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}\\s*\\{([^}]*)\\}`);
  const rule = pattern.exec(css);
  assert.ok(rule, `no rule for ${selector}`);
  const width = /(?:^|;|\s)width:\s*([^;]+);/.exec(rule[1]);
  assert.ok(width, `${selector} declares no width`);
  return width[1].trim();
}

/* --------------------------------------------------------- the arithmetic -- */

test('UI-10: the widest fixed panel table fits inside the 1280 grid', () => {
  const css = read('style.css');
  // the layout the arithmetic rests on, from the stylesheet itself
  const sidebar = parseFloat(widthOf(css, '.sidebar'));            // 180
  assert.equal(sidebar, 180);
  assert.match(css, /\.overview-grid \{\s*\n\s*display: grid;\s*\n\s*grid-template-columns: repeat\(3, minmax\(0, 1fr\)\);/);
  // the three-column grid only exists above 1180: at 1024 the panels stack, so
  // the narrow case is a *full-width* panel, not a 281 px third. (This test's
  // anchor was the 281 px third until the 2026-11-29 final pass; the rule's
  // floor is a viewport, and the grid's own breakpoint decides the panel.)
  const collapse = css.indexOf('.overview-grid { grid-template-columns: minmax(0, 1fr); }');
  assert.ok(collapse > 0, 'no single-column overview');
  assert.ok(css.lastIndexOf('@media (max-width: 1180px)', collapse) > 0,
    'the single-column grid is not inside the 1180 breakpoint');
  // at 1280 the main column is 1280 − sidebar, split three ways
  const panel = Math.floor((1280 - sidebar) / 3);
  assert.equal(panel, 366);

  // the diagnosis table: id and number content-sized, the text takes the rest
  const who = parseFloat(widthOf(css, '.panel .table.diagnosis .c-who'));
  const dur = parseFloat(widthOf(css, '.panel .table.diagnosis .c-dur'));
  assert.equal(widthOf(css, '.panel .table.diagnosis .c-state'), 'auto');
  // before the fix the panel's generic 170 + 150 + 110 = 430 px overflowed it
  const generic = parseFloat(widthOf(css, '.panel .table .c-who'))
    + parseFloat(widthOf(css, '.panel .table .c-state'))
    + parseFloat(widthOf(css, '.panel .table .c-dur'));
  assert.equal(generic, 430);
  assert.ok(generic > panel, 'the reported overflow is no longer reproducible');
  // …and the scoped columns do fit, with the text column keeping ≥ 40 %
  assert.ok(who + dur < panel, `${who} + ${dur} exceeds the ${panel} px panel`);
  assert.ok((panel - who - dur) / panel >= 0.4,
    `the diagnosis column is ${Math.round(((panel - who - dur) / panel) * 100)} % of the panel`);
  // UI-10 (2026-11-29 final pass): the number column holds the widest value the
  // store writes — `≈7 h 36 min` measured at 102 px — so it cannot clip at the
  // rule's wide floor (1600) either.
  assert.ok(dur >= 102, `the mean-wait column is ${dur} px for 102 px of content`);

  // the widest *fixed* table anywhere else is the triage table, and it lives in
  // a horizontal scroller (`.table-wrap`), which UI-10 allows for 1024
  assert.match(css, /\.table-wrap \{ min-width: 0; overflow-x: auto; \}/);
});

test('UI-10: the Gantt frame follows the pane, and 1024 is the case it fixes', () => {
  const css = read('style.css');
  // the belt-and-braces: a frame wider than the pane scales in, never overflows
  assert.match(css, /\.sprint-gantt svg\.gantt \{[^}]*max-width: 100%;[^}]*height: auto;/s);
  assert.match(css, /\.epic-plot svg\.gantt \{[^}]*max-width: 100%;[^}]*height: auto;/s);
  // the frame the charts were designed at really does overflow a 1024 pane
  const sidebar = parseFloat(widthOf(css, '.sidebar'));
  assert.ok(GANTT_WIDTH > 1024 - sidebar, 'the 1024 case is not real any more');
  // the now column's grid track and main.js's constant cannot drift
  assert.match(css, /\.epic-gantt-body \{ display: grid; grid-template-columns: minmax\(0, 1fr\) 232px;/);
  assert.match(read('main.js'), /const EPIC_NOW_WIDTH = 232;/);
});

test('UI-10: a caller can draw the Gantt at the measured pane width', () => {
  // the pure builder takes the width and puts it in the SVG's own frame
  const payload = {
    sprint: {
      sprint_id: 1, sprint_no: 353, state: 'active', open: true,
      start: '2026-11-13T01:00:00Z', planned_end: '2026-11-27T16:00:00Z',
      band_end: '2026-11-22T05:00:00Z', story_count: 1,
    },
    snapshot: '2026-11-22T05:00:00Z',
    stories: [{
      key: 'DEMO-1', state: 'open', censored: true, points: 3,
      boundaries: { created: '2026-10-20T09:00:00Z' },
      current: { segment: 'pr_open_first_review', hours: 12 },
    }],
  };
  assert.match(sprintGantt(payload), new RegExp(`width="${GANTT_WIDTH}"`));
  assert.match(sprintGantt(payload, { width: 900 }), /width="900"/);
  const geometry = ganttGeometry({ rows: [], width: 900 });
  assert.equal(geometry.width, 900);
  // the epic path takes the same option (its plot pane is main − 232)
  const epic = epicGantt({
    epic: { key: 'DEMO-56715', created: '2026-09-09T00:00:00Z' },
    key: 'DEMO-56715',
    snapshot: '2026-11-22T05:00:00Z',
    stories: [{ key: 'DEMO-1', state: 'open', censored: true }],
  }, { width: 868 });
  assert.match(epic, /width="868"/);
});

test('UI-10: the wiring measures the pane, and a resize redraws it', () => {
  const main = read('main.js');
  assert.match(main, /function mainPaneWidth\(offset = 0\)/);
  assert.match(main, /function ganttFrameWidth\(nowColumn = 0\)/);
  // min(frame, pane): the chart never grows past the frame it was designed at
  assert.match(main, /return Math\.min\(GANTT_WIDTH, pane\);/);
  const sprint = main.slice(main.indexOf('function renderSprintPage('));
  assert.match(sprint.slice(0, 2400), /width: ganttFrameWidth\(\)/);
  const epic = main.slice(main.indexOf('function renderEpicPage('));
  assert.match(epic.slice(0, 2400), /width: ganttFrameWidth\(EPIC_NOW_WIDTH\)/);
  // and the window's own resize redraws only when the frame actually changed
  assert.match(main, /function refitGantt\(\)/);
  const resize = main.slice(main.indexOf("window.addEventListener('resize'"));
  assert.match(resize.slice(0, 400), /refitGantt\(\);/);
  assert.match(main, /Number\(svg\.getAttribute\('width'\)\) === target/);
});

/* ------------------------------------------------------- the keyboard path -- */

test('UI-3: the timeline canvas says where the values are', () => {
  // the static markup (before the first frame) and the frame's own label
  const html = read('index.html');
  const canvas = /<canvas id="timeline"[^>]*aria-label="([^"]+)"/.exec(html);
  assert.ok(canvas, 'no timeline canvas');
  assert.match(canvas[1], /text view/);
  assert.match(canvas[1], /Enter/);
  assert.match(html, /<canvas id="timeline" tabindex="0"/);
  const timeline = read('timeline.js');
  assert.match(timeline, /press Enter to open it/);
  // the frame label keeps the pan/zoom contract it always had
  assert.match(timeline, /Arrow keys pan, plus and minus zoom, Home fits\./);
});

test('UI-3: Enter and Space on the canvas open the text twin, and focus it', () => {
  const main = read('main.js');
  const at = main.indexOf("document.addEventListener('keydown'");
  assert.ok(at > 0, 'no keydown listener');
  const handler = main.slice(at, main.indexOf('async function copyMarkdown', at));
  assert.match(handler, /event\.target\.id === 'timeline'/);
  assert.match(handler, /event\.key === 'Enter' \|\| event\.key === ' '/);
  assert.match(handler, /openTimelineText\(\);/);
  const at2 = main.indexOf('function openTimelineText()');
  assert.ok(at2 > 0, 'no openTimelineText');
  const body = main.slice(at2, main.indexOf('\n}\n', at2));
  assert.match(body, /paintTimelineText\(timelineTextStats\)/);
  // the twin-opening body is shared with the Queue and Blocking canvases now
  assert.match(body, /openCanvasText\('timeline-text'\)/);
  const at3 = main.indexOf('function openCanvasText(hostId)');
  assert.ok(at3 > 0, 'no openCanvasText');
  const shared = main.slice(at3, main.indexOf('\n}\n', at3));
  assert.match(shared, /details\.open = true/);
  assert.match(shared, /target\.focus\(\)/);
  assert.match(shared, /const summary = details\.querySelector\('summary'\)/);
  // the debounced painter and the keystroke share one builder, so the text the
  // keyboard opens is the text the chart last drew
  assert.match(main, /function paintTimelineText\(stats\)/);
  assert.match(main, /setTimeout\(\(\) => paintTimelineText\(stats\), 250\)/);
});
