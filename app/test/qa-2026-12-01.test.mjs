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
import { portfolioMarkup } from '../epic.js';
import { QueueChart, queueCanvasLabel, queueStreamReadout } from '../queues.js';
import { unloadedRangeNote } from '../timeline.js';
import {
  trendPointText, trendReadoutDefault, trendSparkline, wireTrendSpark,
} from '../worklog.js';

const read = (path) => readFileSync(new URL(`../${path}`, import.meta.url), 'utf8');
const MAIN = read('main.js');
const CSS = read('style.css');

/** The source of one `function name()` in main.js (the qa-2026-11-30 pattern). */
function functionSource(name) {
  const start = MAIN.indexOf(`function ${name}(`);
  assert.ok(start >= 0, `main.js has no function ${name}()`);
  const end = MAIN.indexOf('\n}\n', start);
  assert.ok(end > start, `main.js function ${name}() never closes`);
  return MAIN.slice(start, end + 2);
}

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

/* ----------------------------------------------------------- item 11 -- */

/** One exported builder's source text (a top-level `export function`). */
function builderOf(source, name) {
  const match = new RegExp(`export function ${name}\\([\\s\\S]*?\\n\\}\\n`).exec(source);
  assert.ok(match, `no export function ${name}()`);
  return match[0];
}

test('UI-20: the sprint burn-up follows the identity line, before the prose', () => {
  const sprint = read('sprint.js');
  // identity → chart → commitment (counts and prose) → the rest of the page
  assert.match(
    sprint,
    /return `\$\{sprintHead\(payload\)\}\n\s*\$\{sprintBurnup\(payload, \{ unit \}\)\}\n\s*\$\{sprintCommitment\(payload\)\}/,
  );
  const head = builderOf(sprint, 'sprintHead');
  const commitment = builderOf(sprint, 'sprintCommitment');
  for (const marker of ['sprint-counts', 'sprint-honesty', 'sprint-gap', 'sprint-handoff', 'sprint-copy']) {
    assert.doesNotMatch(head, new RegExp(marker), `${marker} is still above the chart`);
    assert.match(commitment, new RegExp(marker), `${marker} is not in the commitment card`);
  }
  // the identity keeps what the chart cannot say: which sprint, which day
  assert.match(head, /sprintLabel\(sprint\)/);
  assert.match(head, /day \$\{esc\(clock\.day\)\} of/);
  // and the measured gap above the burn-up is the compact one
  assert.match(CSS, /\.sprint-head \+ \.sprint-burnup \{ margin-top: 8px; \}/);
});

test('UI-20: the epic masthead is identity; Gantt, KPIs then record prose', () => {
  const epic = read('epic.js');
  assert.match(
    epic,
    /return `\$\{epicHead\(payload, \{ titles, prose: false \}\)\}\n\s*\$\{epicToolbar\(\{ order, zoom \}\)\}\n\s*\$\{epicGantt\(payload, \{ order, zoom, from, to, titles, width \}\)\}\n\s*\$\{epicKpis\(payload\)\}\n\s*\$\{epicRecord\(payload\)\}/,
  );
  const head = builderOf(epic, 'epicHead');
  assert.match(head, /prose = true/, 'a caller can still ask for the one-block head');
  assert.doesNotMatch(head, /epic-gap/, 'the gap note is record prose, not identity');
  const record = builderOf(epic, 'epicRecord');
  assert.match(record, /ownerCell\(epic\)/);
  assert.match(record, /epic-gap/);
  // the page passes prose: false, so the head above the chart is identity only
  assert.doesNotMatch(epic, /epicHead\(payload, \{ titles \}\)\}\n\s*\$\{epicKpis/);
});

/* ----------------------------------------------------------- item 12 -- */

test('UI-17: a scope the view ignores says so beside the control', () => {
  const html = read('index.html');
  assert.match(html, /<span class="scope-state" id="scope-state" hidden><\/span>/);
  // the select carries the state as data, a class and a title; it stays usable
  assert.match(MAIN, /control\.dataset\.scopeApplies = applies \? 'true' : 'false'/);
  assert.match(MAIN, /const note = \$\('scope-state'\)/);
  assert.match(MAIN, /note\.hidden = applies/);
  assert.match(MAIN, /note\.textContent = applies \? '' : '· not applied here'/);
  assert.doesNotMatch(MAIN, /control\.disabled = !applies/);
  // muted by token, focus restores it, and the note is hidden with the state
  assert.match(CSS, /#scope\[data-scope-applies="false"\] \{ opacity: \.55; \}/);
  assert.match(CSS, /#scope\[data-scope-applies="false"\]:focus \{ opacity: 1; \}/);
  assert.match(CSS, /\.scope-state\[hidden\] \{ display: none; \}/);
  // the banner still states it once, in the view's own words
  assert.match(MAIN, /scopeBanner\(state\.scope, state\.page\)/);
  assert.match(read('scope.js'), /not filtered — it still shows the whole team/);
});

/* ----------------------------------------------------------- item 14 -- */

test('UI-13: the Epics table owns its count; #honesty stops repeating #meta', () => {
  const payload = {
    rows: [
      { key: 'DEMO-1', closed: false },
      { key: 'DEMO-2', closed: true },
    ],
    window: { days: 7 },
    owner_kind_known: true,
  };
  const html = portfolioMarkup(payload);
  assert.match(html, /data-portfolio-summary="2">2 epics with activity in this window · 1 still open</);
  assert.equal((html.match(/data-portfolio-summary/g) || []).length, 1);
  // `All` is the census: no window clause, and the singular reads right
  assert.match(
    portfolioMarkup({ rows: [{ key: 'DEMO-1', closed: false }] }),
    /data-portfolio-summary="1">1 epic · 1 still open</,
  );
  // main.js sets honesty to nothing on the epics page, and no epics sentence
  const epics = functionSource('renderEpicsPage');
  assert.match(epics, /if \(data\) setHonesty\(''\)/);
  assert.doesNotMatch(epics, /still open/);
});

/* ----------------------------------------------------------- item 15 -- */

test('UI-3: the Rules spark gives every measured week a title and a focus target', () => {
  const points = [
    { index: 0, week: '2026-08-31', label: '31 Aug', stories: 4, correlation: 0.65, current: false },
    { index: 1, week: '2026-09-07', label: '7 Sep', stories: 10, correlation: null, current: false },
    { index: 2, week: '2026-09-14', label: '14 Sep', stories: 6, correlation: 0.42, current: true },
  ];
  const svg = trendSparkline(points);
  assert.equal((svg.match(/<title>/g) || []).length, 2, 'one title per measured week');
  assert.equal((svg.match(/tabindex="0"/g) || []).length, 2, 'one focus target per week');
  assert.equal((svg.match(/role="img"/g) || []).length, 3, 'the chart and both weeks');
  assert.match(svg, /aria-label="31 Aug · r = 0\.65 · 4 stories"/);
  assert.match(svg, /aria-label="14 Sep · r = 0\.42 · 6 stories"/);
  // one sentence shared by the title, the label and the readout
  assert.ok(svg.includes(`<title>${trendPointText(points[0])}</title>`));
  assert.equal(trendReadoutDefault(points), '14 Sep · r = 0.42 · 6 stories');
  assert.equal(trendReadoutDefault([{ label: '31 Aug', stories: 1, correlation: null }]),
    'no week has an r yet');
  assert.equal(trendPointText({ label: '31 Aug', stories: 1, correlation: 0.5 }),
    '31 Aug · r = 0.50 · 1 story');
  // the card renders the readout as a live region
  assert.match(read('worklog.js'), /data-worklog-readout aria-live="polite"/);
  // and a Rules render wires it
  assert.match(MAIN, /wireTrendSpark\(\$\('rules-list'\)\)/);
});

test('UI-3: focusing a spark week writes its sentence; leaving restores the last', () => {
  const readout = { textContent: '', dataset: { default: '14 Sep · r = 0.42 · 6 stories' } };
  const listeners = {};
  const block = {
    dataset: {},
    querySelector: (selector) => (selector === '[data-worklog-readout]' ? readout : null),
    addEventListener: (type, fn) => { listeners[type] = fn; },
  };
  const root = { querySelectorAll: () => [block] };
  assert.equal(wireTrendSpark(root), 1);
  assert.equal(wireTrendSpark(root), 0, 'a rebuilt block is wired once');
  const dot = { dataset: { trendText: '31 Aug · r = 0.65 · 4 stories' } };
  listeners.focusin({ target: { closest: () => dot } });
  assert.equal(readout.textContent, '31 Aug · r = 0.65 · 4 stories');
  listeners.focusout({ target: { closest: () => null } });
  assert.equal(readout.textContent, '14 Sep · r = 0.42 · 6 stories');
});
