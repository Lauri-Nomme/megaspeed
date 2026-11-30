/* The 2026-12-01 QA report's remaining findings (§6 items 8–12, 14, 15).
 *
 * Seven surfaces said one thing and did another:
 *   8. the Timeline's empty overlay told an unloaded-window reader to zoom out
 *      while the "Load the full range" button was the fix;
 *   9. the Aging tab badge said 6 while the tab drew 30 rows at 1w (105 at 1q,
 *      239 at All) — 6 was the ranked live list, the rest the re-plan tail;
 *  10. arrows on the Blocking/Queue canvases navigated or changed the scope
 *      instead of inspecting the chart (and made Enter → text twin unreachable);
 *  11. the sprint burn-up and the epic Gantt started below 300 px of prose;
 *  12. a scope the view ignores looked identical to an active filter;
 *  14. the Epics page's `#honesty` repeated its `#meta` line;
 *  15. the Rules worklog spark had values in `<title>` only — no readout and no
 *      focusable datum.
 *
 * main.js is the wired page, not an importable module: its decision functions
 * are extracted from source and exercised with stubs (the same pattern as the
 * prd/64, prd/70 and qa-2026-11-30 guards).
 *
 * Run: node --disable-warning=MODULE_TYPELESS_PACKAGE_JSON --test app/test/
 */
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

import {
  agingMarkup, agingTabCounts, scopedAgingPayload,
} from '../aging.js';
import { BlockingMap, blockingCanvasLabel } from '../graph.js';
import { QueueChart, queueCanvasLabel, queueStreamReadout } from '../queues.js';
import { unloadedRangeNote } from '../timeline.js';
import { trendSparkline } from '../worklog.js';

const read = (path) => readFileSync(new URL(`../${path}`, import.meta.url), 'utf8');
const MAIN = read('main.js');
const CSS = read('style.css');

/* ------------------------------------------------------------ item 8 -- */

test('UI-17/UI-21: an unloaded older window names the cap and the button', () => {
  const oldest = Date.parse('2024-12-01T00:00:00Z');
  const note = unloadedRangeNote({
    loaded: 40000,
    total: 75300,
    windowEnd: Date.parse('2024-06-01T00:00:00Z'),
    oldest,
  });
  assert.match(note, /newest 40k of 75\.3k events/);
  assert.match(note, /older than that slice/);
  assert.match(note, /Load the full range/);

  // a window inside the loaded slice: the zoom advice is the truth
  assert.equal(unloadedRangeNote({
    loaded: 40000, total: 75300, windowEnd: oldest + 1, oldest,
  }), null);
  // an uncapped timeline is never told to load anything
  assert.equal(unloadedRangeNote({
    loaded: 100, total: 100, windowEnd: oldest - 1, oldest,
  }), null);
  // a window after the newest event is a future window, not a cap
  assert.equal(unloadedRangeNote({
    loaded: 40000, total: 75300, windowEnd: oldest + 1, oldest,
  }), null);

  // main.js asks the helper in the no-visible-events branch only, and falls
  // back to the zoom advice when it returns null
  assert.match(MAIN, /const note = unloadedRangeNote\(\{/);
  assert.match(MAIN, /const oldest = state\.events\.length \? Date\.parse\(state\.events\[0\]\.ts\) : null/);
  assert.match(MAIN, /empty\.querySelector\('\.muted'\)\.textContent = note\n?\s*\|\| 'Zoom out, press Home, or pick a wider timeframe\.'/);
});

/* ------------------------------------------------------------ item 9 -- */

function agingPayload({ rows = 0, replan = 0 } = {}) {
  const make = (index) => ({
    kind: 'story',
    object_id: `STORY:DEMO-${index}`,
    ticket: `DEMO-${index}`,
    key: `DEMO-${index}`,
    pr: null,
    stage: 'cycle',
    age_hours: 100 + index,
    calendar_days: 20,
    band: 'normal',
    multiple: 1,
    cohort_n: 40,
    holder: [],
    live: 'live',
    open_prs: [],
    dependents: 0,
    hours_at_risk: 10,
    href: `#ticket/DEMO-${index}`,
    basis: 'story cycle',
  });
  return {
    ok: true,
    kind: 'story',
    stage: 'cycle',
    active_threshold: 'story_cycle',
    thresholds: [{
      id: 'story_cycle', p50: 90, p85: 120, n: 40, min_n: 20,
      available: true, source: 'self-calibrated', source_label: 'p85 of 40 stories',
      basis: 'holder-priced, business hours',
    }],
    rows: Array.from({ length: rows }, (_, index) => make(index + 1)),
    counts: { open: rows, live: rows, dead: 0, over_p85: 0, insufficient: 0, chase: 0 },
    hidden: { outside_window: 0, no_live_pr: replan, total: replan, note: null },
    feed: {
      chase: [],
      items: [],
      replan: Array.from({ length: replan }, (_, index) => ({
        object_id: `STORY:DEMO-${900 + index}`,
        ticket: `DEMO-${900 + index}`,
        age_hours: 300,
        // the server gives every re-plan item its row's holder block, which is
        // what a person scope filters on (`scopedAgingPayload`)
        holder: [{ person: 'FrMo', role: 'owner', hours: 300 }],
        live: 'dead',
        reason: 'no open PR and no human event for 10 business days',
        href: `#ticket/DEMO-${900 + index}`,
      })),
    },
  };
}

test('UI-13/UI-21: the Aging badge counts every row the tab draws', () => {
  const payload = agingPayload({ rows: 6, replan: 24 });
  assert.deepEqual(agingTabCounts(payload), { open: 30, ranked: 6, replan: 24 });
  assert.deepEqual(agingTabCounts({ rows: [], feed: { replan: [] } }), {
    open: 0, ranked: 0, replan: 0,
  });
  // the chip states the split, so 6 ranked rows + 24 re-plan = the 30 on screen
  const html = agingMarkup(payload);
  assert.match(html, /data-aging-counts>30 open · 24 in re-plan · 0 past p85/);
  assert.equal((html.match(/class="aging-row"/g) || []).length, 6);
  assert.equal((html.match(/data-replan=/g) || []).length, 24);
  // a payload with no re-plan tail keeps the old sentence (nothing to split)
  assert.match(agingMarkup(agingPayload({ rows: 3 })), /data-aging-counts>3 open · 0 past p85/);
  // the badge is the same count through the page's one scoped payload
  assert.equal(agingTabCounts(scopedAgingPayload(payload, { rowFilter: () => true })).open, 30);
  // and main.js reads that helper, not the ranked list length
  assert.match(MAIN, /const agingTotal = agingTabCounts\(scopedAgingPayloadNow\(sprintKeys\)\)\.open/);
  assert.doesNotMatch(MAIN, /function scopedAgingRows/);
});

/* ----------------------------------------------------------- item 10 -- */

/** A canvas stub that records its listeners and swallows drawing calls. */
function fakeCanvas() {
  const listeners = {};
  return {
    listeners,
    addEventListener: (type, fn) => { listeners[type] = fn; },
    setAttribute() {},
    classList: { add() {}, remove() {}, toggle() {} },
    style: {},
    parentElement: { clientWidth: 1000 },
    getContext: () => new Proxy({}, { get: () => () => {} }),
  };
}

// both canvases observe their stage for a refit; node has no ResizeObserver
globalThis.ResizeObserver = class {
  observe() {}

  disconnect() {}

  unobserve() {}
};

function key(canvas, name) {
  let prevented = false;
  canvas.listeners.keydown({
    key: name,
    preventDefault() { prevented = true; },
  });
  return prevented;
}

test('UI-3/UI-17: arrows on the Blocking canvas inspect; they never navigate', () => {
  const canvas = fakeCanvas();
  const picked = [];
  const inspected = [];
  const map = new BlockingMap({
    canvas,
    tip: { hidden: true },
    onSelect: (node) => picked.push(node.id),
    onInspect: (node) => inspected.push(node ? node.id : null),
  });
  map.schedule = () => {};
  map.nodes = [{ id: 'review' }, { id: 'FrMo' }];

  assert.equal(key(canvas, 'ArrowRight'), true, 'the arrow is consumed');
  assert.deepEqual(inspected, ['review'], 'the first node is inspected');
  assert.deepEqual(picked, [], 'a click-only drill-down did not fire');
  assert.equal(map.selected, 'review');
  key(canvas, 'ArrowRight');
  assert.deepEqual(inspected, ['review', 'FrMo']);
  key(canvas, 'ArrowLeft');
  assert.deepEqual(inspected, ['review', 'FrMo', 'review'], 'left wraps back');
  key(canvas, 'Escape');
  assert.deepEqual(inspected.at(-1), null, 'Escape clears the readout');
  assert.equal(map.selected, null);

  // the click path still drills down (the onSelect wiring is untouched)
  assert.match(MAIN, /onSelect: \(node\) => \{[\s\S]{0,200}openNodeQueue\(node\)/);
  assert.match(MAIN, /onInspect: \(node\) => \{[\s\S]{0,160}renderBlockingStats\(\)/);
  // the map's label advertises the arrow contract, not just Enter
  assert.match(blockingCanvasLabel({ nodes: [1, 2], edges: [1] }), /arrow keys move the selection/);
  assert.match(blockingCanvasLabel({ nodes: [1, 2], edges: [1] }), /press Enter to open it/);
});

test('UI-3/UI-17: arrows on the Queue chart inspect; the scope stays put', () => {
  const canvas = fakeCanvas();
  const picked = [];
  const inspected = [];
  const chart = new QueueChart({
    canvas,
    tip: { hidden: true },
    onSelect: (stream) => picked.push(stream.id),
    onInspect: (stream) => inspected.push(stream ? stream.id : null),
  });
  chart.schedule = () => {};
  chart.streams = [
    { id: 'MaRa', summary: {} },
    { id: 'ViTa', summary: {} },
  ];

  assert.equal(key(canvas, 'ArrowRight'), true);
  assert.deepEqual(inspected, ['MaRa']);
  assert.deepEqual(picked, [], 'the scope handler did not fire');
  key(canvas, 'ArrowDown');
  assert.deepEqual(inspected, ['MaRa', 'ViTa']);
  key(canvas, 'Escape');
  assert.deepEqual(inspected.at(-1), null);
  assert.equal(chart.selected, null);

  // the click still scopes (the page's own handler), the arrow does not
  assert.match(MAIN, /onSelect: \(stream\) => \{[\s\S]{0,120}setScopeFromQueue\(stream\)/);
  assert.match(MAIN, /onInspect: \(stream\) => setQueueReadout\(stream\)/);
  assert.doesNotMatch(MAIN, /onInspect\([^)]*\)[^;]{0,80}setScopeFromQueue/);
  // the row readout uses the canvas's own numbers and units
  const sentence = queueStreamReadout({
    id: 'MaRa',
    role: 'person',
    people: ['MaRa'],
    summary: { diagnosis: 'healthy', mean_wip: 2, mean_wait_hours: 3.5, items: 9, peak_wip: 4 },
  });
  assert.match(sentence, /^MaRa · person · ≈healthy · 2\.0 wip · ≈ 3 h 30 min mean wait · 9 PRs · peak 4$/);
  // and the label advertises the arrow contract
  assert.match(queueCanvasLabel({ bucket_hours: 24, window: { days: 90 } }, [1]), /arrow keys move the selection/);
});

test('UI-3: the queue readout is a live region and empty until inspected', () => {
  const html = read('index.html');
  assert.match(html, /<p class="chart-readout" id="queue-readout" role="status" aria-live="polite"><\/p>/);
  // the blocking map already has a visible stats strip; it is the live region
  assert.match(html, /<div class="stats-strip" id="blocking-stats" role="status" aria-live="polite"><\/div>/);
  assert.match(CSS, /\.chart-readout:empty \{ display: none; \}/);
});
