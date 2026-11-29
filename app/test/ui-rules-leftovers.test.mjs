/* The four recorded UI leftovers (v0.34.0 → v0.34.x), one test per rule.
 *
 * The 2026-11-29 QA pass and its verification left these open, each against a
 * rule in docs/ui-rules.md:
 *
 *   UI-2   `#ticket/<EPIC>` renders the epic page but the address bar stays on
 *          `?view=ticket#ticket/<EPIC>`, so a reload/copied link bounces again;
 *   UI-1   the Overview verdict sentence names a cached key with no title
 *          (`#11021 (DEMO-58511)`);
 *   UI-3/9 the Queue WIP canvas and the Blocking map answer on hover only — the
 *          Timeline got the label + Enter/Space path in v0.32.0;
 *   UI-15  the Epics table with titles off has no flexible column, so
 *          `width: 100%` spread its five columns evenly (328/259/259/328/246).
 *
 * Run: node --disable-warning=MODULE_TYPELESS_PACKAGE_JSON --test app/test/
 */
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

import { createHistory, planSync, routeKey } from '../history.js';
import { parseRoute, serializeRoute } from '../route.js';
import { constraintSentence } from '../verdict.js';
import { constraintSentenceMarkup } from '../verdict-title.js';
import { esc } from '../format.js';
import { PORTFOLIO_WIDTHS, portfolioMarkup } from '../epic.js';
import { queueCanvasLabel, wipTextTable } from '../queues.js';
import { blockingCanvasLabel, blockingText } from '../graph.js';

const read = (path) => readFileSync(new URL(`../${path}`, import.meta.url), 'utf8');

/* ================================================================= UI-2 == */

test('UI-2: an epic under #ticket/ redirects to the epic URL, as a replace', () => {
  // The target the address bar must end on — the shareable epic form, no hash.
  const href = serializeRoute({ tenant: 'demo', view: 'epic', epic: 'DEMO-100' });
  assert.equal(href, '?tenant=demo&view=epic&epic=DEMO-100');
  // A reload / copied link parses back to the epic page, not the ticket route.
  const route = parseRoute(href, '');
  assert.equal(route.view, 'epic');
  assert.equal(route.epic, 'DEMO-100');
  assert.equal(route.ticket, null);

  // A second render of the same state keeps the bar: no push, no bounce.
  const nav = createHistory();
  const key = routeKey({ tenant: 'demo', view: 'epic' });
  nav.seed(href, key);
  assert.deepEqual(
    planSync(nav, { href, current: href, key }).action,
    'keep',
    'a second render must not move the address bar',
  );
  // …and the redirect's own sync is the restoring/replace branch, not a push.
  const main = read('main.js');
  const at = main.indexOf("state.ticket.kind === 'epic'");
  assert.ok(at > 0, 'no epic redirect');
  const block = main.slice(at, at + 900);
  assert.match(block, /restoringRoute = true/);
  assert.match(block, /restoringRoute = wasRestoring/);
  assert.doesNotMatch(block, /pushState/);
  assert.match(block, /await openEpic\(target, \{ from: state\.ticketFrom \}\)/);
});

/* ================================================================= UI-1 == */

const VERDICT = {
  available: true,
  as_of: '2026-11-22T05:00:00Z',
  constraint: {
    station: 'review',
    label: 'approval gate',
    wait_label: 'review',
    removable_hours: 619,
    live_hours: 238,
    tail_hours: 381,
    open_n: 4,
    items: [{ pr: '#11021', key: 'DEMO-58511', hours: 144, holders: ['FrMo'] }],
  },
};

const TITLES = new Map([
  ['DEMO-58511', { summary: 'extLoad: sprint story 33', type: 'story', fetched_at: 1 }],
]);

test('UI-1: the verdict prose names the key with its title, through rowLabel', () => {
  const plain = constraintSentence(VERDICT);
  assert.match(plain, /#11021 \(DEMO-58511\) has been in review/);

  const html = constraintSentenceMarkup(VERDICT, { titles: TITLES });
  // the key is the same inline ticket surface every list cell uses…
  assert.match(html, /data-ticket="DEMO-58511"/);
  // …already baked from the cache, with the bare key saved so Tt-off restores it
  assert.match(html, /data-title-key="DEMO-58511"/);
  // …with the full title on the anchor (UI-1: a native title beside the popover)
  assert.match(html, /title="DEMO-58511 — extLoad: sprint story 33"/);
  // …and the shared prefix stripped in the visible label, in the sentence
  assert.match(html,
    /#11021 \(<a [^>]*>DEMO-58511<span class="key-title"> · sprint story 33<\/span><\/a>\) has been in review/);
  assert.doesNotMatch(html, />DEMO-58511 · extLoad:/);
});

test('UI-1: titles off (or no cached title) is the pre-fix sentence byte for byte', () => {
  const plain = esc(constraintSentence(VERDICT));
  assert.equal(constraintSentenceMarkup(VERDICT), plain);
  assert.equal(constraintSentenceMarkup(VERDICT, { titles: null }), plain);
  // a cache that does not hold this key changes nothing either
  const other = new Map([['DEMO-1', { summary: 'extLoad: another', type: 'story' }]]);
  assert.equal(constraintSentenceMarkup(VERDICT, { titles: other }), plain);
  assert.doesNotMatch(plain, /<a /);
});

/* ============================================================= UI-3/UI-9 == */

function wipStreams(n = 3) {
  return Array.from({ length: n }, (_, index) => ({
    id: index === 0 ? 'MaRa' : `Q${index}`,
    role: index === 0 ? 'person' : 'queue',
    people: index === 0 ? ['MaRa'] : [],
    wip: [1, 2],
    arrivals: [1, 0],
    completions: [0, 1],
    summary: {
      diagnosis: 'healthy', mean_wip: 1.2 + index, mean_wait_hours: 3.5,
      throughput_per_day: 0.21, items: 19, peak_wip: 3,
    },
  }));
}

const BLOCKING = {
  nodes: [
    { id: 'review', kind: 'role', hours: 300, out_hours: 12, count: 4, wip_now: 2 },
    { id: 'FrMo', kind: 'person', role: 'sentinel', hours: 200, out_hours: 9, count: 3, wip_now: 1 },
  ],
  edges: [
    { from: 'review', to: 'ready', hours: 100, count: 4, mean_hours: 9.4 },
    { from: 'author', to: 'review', hours: 60, count: 3, mean_hours: 4 },
  ],
};

test('UI-3/UI-9: both canvases say where their values are, and name the keystroke', () => {
  const queue = queueCanvasLabel({ bucket_hours: 24, window: { days: 90 } }, wipStreams(23));
  assert.match(queue, /23 streams/);
  assert.match(queue, /24 h buckets over 90 calendar days/);
  assert.match(queue, /text view/);
  assert.match(queue, /press Enter to open it/);

  const blocking = blockingCanvasLabel(BLOCKING);
  assert.match(blocking, /2 nodes · 2 edges/);
  assert.match(blocking, /text view/);
  assert.match(blocking, /press Enter to open it/);

  // the static markup carries the same promise before the first frame draws
  const html = read('index.html');
  for (const id of ['queues', 'blocking']) {
    const canvas = new RegExp(`<canvas id="${id}"[^>]*aria-label="([^"]+)"`).exec(html);
    assert.ok(canvas, `no ${id} canvas`);
    assert.match(canvas[1], /text view/);
    assert.match(canvas[1], /Enter/);
    assert.match(html, new RegExp(`<canvas id="${id}" tabindex="0"`));
  }
});

test('UI-3/UI-9: Enter and Space on either canvas open the twin and focus its summary', () => {
  const main = read('main.js');
  const at = main.indexOf("document.addEventListener('keydown'");
  assert.ok(at > 0, 'no keydown listener');
  const handler = main.slice(at, main.indexOf('async function copyMarkdown', at));
  assert.match(handler, /event\.target\.id === 'queues' \|\| event\.target\.id === 'blocking'/);
  assert.match(handler, /openCanvasText\(event\.target\.id === 'queues'/);
  // the shared opener is the Timeline's old body, now one function
  const openAt = main.indexOf('function openCanvasText(hostId)');
  assert.ok(openAt > 0, 'no openCanvasText');
  const body = main.slice(openAt, main.indexOf('\n}\n', openAt));
  assert.match(body, /details\.open = true/);
  assert.match(body, /const summary = details\.querySelector\('summary'\)/);
  assert.match(body, /target\.focus\(\)/);
  // the Timeline path still paints its debounced twin first, then opens it
  assert.match(main, /function openTimelineText\(\) \{[\s\S]{0,400}openCanvasText\('timeline-text'\)/);
  // the summary is natively focusable, and its ring is visible (UI-9)
  const css = read('style.css');
  assert.match(css, /\.view-text > summary:focus-visible/);
  assert.match(css, /outline: 2px solid var\(--focus-ring\)/);
});

test('UI-3: each twin has one line per item, and its counts are the canvas counts', () => {
  const streams = wipStreams(23);
  const data = { bucket_hours: 24, window: { days: 90 } };
  const wip = wipTextTable(streams, data);
  assert.match(wip, /data-wip-lines="23"/);
  const pre = /<pre class="mono">([\s\S]*?)<\/pre>/.exec(wip)[1];
  const lines = pre.split('\n');
  assert.equal(lines.length, streams.length);
  // the first line is the first row the canvas draws, with the same numbers
  assert.match(lines[0], /^MaRa · person · ≈healthy · mean 1\.2 wip · ≈3\.5 h mean wait · 0\.21\/d · 19 PRs · peak 3$/);
  assert.match(wip, /23 streams · 24 h buckets over 90 calendar days/);

  const blocking = blockingText(BLOCKING, 'hours');
  assert.match(blocking, /text view — 2 nodes · 2 edges/);
  const nodeRows = [...blocking.matchAll(/<tr>\s*<td class="mono">([^<]+)<\/td>/g)].map((m) => m[1]);
  assert.deepEqual(nodeRows.sort(), ['FrMo', 'review']);
  const edgeRows = [...blocking.matchAll(/<td class="mono muted">([^<]+)<\/td>/g)];
  assert.equal(edgeRows.length, BLOCKING.edges.length);
  // the canvas label and the twin's first line are built from the same payload
  assert.match(blockingCanvasLabel(BLOCKING), /2 nodes · 2 edges/);
});

/* ================================================================ UI-15 == */

function indexPayload() {
  return {
    ok: true,
    count: 3,
    snapshot: '2026-02-20T12:00:00Z',
    hours_mode: 'business',
    owner_kind_known: false,
    rows: [
      { key: 'DEMO-1', state: 'open', stories_done: 16, stories_total: 31, points_done: 34, points_total: 61, oldest_wait_hours: 1609 },
      { key: 'DEMO-2', state: 'done', stories_done: 9, stories_total: 9, points_done: 30, points_total: 30, oldest_wait_hours: null },
      { key: 'DEMO-3', state: 'wont_do', stories_done: 0, stories_total: 2, points_done: 0, points_total: 5, oldest_wait_hours: null },
    ],
  };
}

const TITLED = new Map([['DEMO-1', { summary: 'extLoad: portfolio epic 1', type: 'epic' }]]);

test('UI-15: titles off shrink-wraps the five columns to their budget', () => {
  const off = portfolioMarkup(indexPayload());
  // no flexible column exists, so the table is the budget, not the pane
  assert.match(off, /class="table compact epic-table epic-table-budget"/);
  assert.doesNotMatch(off, /c-title/);
  // titles on keeps the flexible TITLE column and the full-width table
  const on = portfolioMarkup(indexPayload(), { titles: TITLED });
  assert.match(on, /class="table compact epic-table"/);
  assert.doesNotMatch(on, /epic-table-budget/);
  assert.match(on, /<th class="c-title">title<\/th>/);

  const css = read('style.css');
  // the table is auto anyway; only the budget-only shape stops being full width
  assert.match(css, /\.epic-table \{ table-layout: fixed; width: 100%; \}/);
  assert.match(css, /\.epic-table\.epic-table-budget \{ width: auto; \}/);
  // the five columns still declare the content budget, and it sums to 520
  const five = ['key', 'done', 'points', 'wait', 'state']
    .reduce((sum, cls) => sum + PORTFOLIO_WIDTHS[cls], 0);
  assert.equal(five, 520);
  // measured before the fix: 328 + 259 + 259 + 328 + 246 = 1420, i.e. every
  // content column was handed its share of a 900 px surplus
  assert.notEqual(five, 1420);
  assert.ok(five < 1420, 'the budget must be smaller than the stretched table');
});
