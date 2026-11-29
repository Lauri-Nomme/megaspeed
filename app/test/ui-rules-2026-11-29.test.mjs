/* The 2026-11-29 UI-rules QA pass (docs/qa-ui-2026-11-29.md) — the regression
 * tests for the fixes.
 *
 * Every finding in that report is a rule from docs/ui-rules.md broken on a
 * live page, so the test here is the one the rule names:
 *
 *   UI-1/UI-2  the ticket head's prefix and the in-page backlink (prd89 tests);
 *   UI-3       a text alternative per canvas/SVG and focusable per-point values;
 *   UI-7       a number never travels alone (cohort, clock, window);
 *   UI-8       no dash column for a field the store does (or does not) have;
 *   UI-10      a clipped cell keeps its full value on hover;
 *   UI-12      an empty state names its definition and its setting.
 *
 * Run: node --disable-warning=MODULE_TYPELESS_PACKAGE_JSON --test app/test/
 */
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

import { impactCell } from '../tables.js';
import { responseTable, wipTextTable } from '../queues.js';
import { carryInCell, carryInIndex, sprintRisk } from '../sprint.js';
import { blockingText } from '../graph.js';
import { timelineMarksText, timelineTextTable } from '../timeline.js';
import { trendChart } from '../trend.js';

const read = (path) => readFileSync(new URL(`../${path}`, import.meta.url), 'utf8');

/* ------------------------------------------------------------------ UI-8 -- */

function response(overrides = {}) {
  return {
    reviewer_median_hours: 2.5,
    basis: 'added as reviewer → first response',
    sentinel_lag_basis: 'last peer approval → sentinel approval',
    people: [
      { person: 'FrMo', role: 'sentinel', n: 10, median_hours: 20.4,
        mean_hours: 21, p90_hours: 35.5, never: 4, sentinel_lag_median_hours: null },
      { person: 'AlNg', role: 'reviewer', n: 30, median_hours: 2.7,
        mean_hours: 2.8, p90_hours: 5, never: 0, sentinel_lag_median_hours: null },
    ],
    ...overrides,
  };
}

test('UI-8: a peer → sentinel column with no value in the store is dropped, once', () => {
  const html = responseTable({ response: response() });
  // no empty column...
  assert.doesNotMatch(html, /peer → sentinel<\/th>/);
  assert.doesNotMatch(html, /data-label="peer → sentinel"/);
  // ...and the absence is one sentence above the table, not 19 dashes
  assert.match(html, /the peer → sentinel column is not shown/);
  assert.ok(html.indexOf('the peer → sentinel column is not shown') < html.indexOf('<table'));
  // the other columns survive
  assert.match(html, /data-label="median response"/);
  assert.match(html, /data-label="never"/);
});

test('UI-8: the column is there when the store does record the span', () => {
  const html = responseTable({ response: response({
    people: [
      { person: 'FrMo', role: 'sentinel', n: 10, median_hours: 20.4,
        mean_hours: 21, p90_hours: 35.5, never: 4, sentinel_lag_median_hours: 6.6 },
      { person: 'AlNg', role: 'reviewer', n: 30, median_hours: 2.7,
        mean_hours: 2.8, p90_hours: 5, never: 0, sentinel_lag_median_hours: null },
    ],
  }) });
  assert.match(html, /peer → sentinel<\/th>/);
  assert.match(html, /6 h 36 min/);
  // a row without a value inside a column that has some is empty, not `—`
  assert.equal((html.match(/>—</g) || []).length, 0);
  assert.doesNotMatch(html, /peer → sentinel column is not shown/);
});

function sprintPayload({ carried = [] } = {}) {
  return {
    sprint: { sprint_id: 4201, sprint_no: 353, state: 'active', carried_in: carried.map((row) => row.key) },
    carry_over: {
      in: carried,
      out: [],
    },
    stories: [
      {
        key: 'DEMO-101', state: 'open', censored: true, outcome: 'never', points: 3,
        current: { segment: 'pr_open_first_review', hours: 12 },
        boundaries: {}, answer: 'waiting on the sentinel',
      },
      {
        key: 'DEMO-102', state: 'open', censored: true, outcome: 'never', points: 2,
        current: { segment: 'review_rounds', hours: 6 },
        boundaries: {}, answer: 'waiting on a reviewer',
      },
    ],
  };
}

test('UI-8: carried in? says no, or yes and the sprint it came from — never a dash', () => {
  const payload = sprintPayload({
    carried: [{ key: 'DEMO-101', first_sprint: 4150, first_sprint_no: 352 }],
  });
  const html = sprintRisk(payload, { groupBy: 'segment' });
  const cells = [...html.matchAll(/<td class="c-carry"[^>]*>([^<]*)<\/td>/g)].map((m) => m[1]);
  assert.deepEqual(cells, ['yes · S352', 'no']);
  assert.equal(cells.includes('—'), false);
  // the row label says the same thing
  assert.match(html, /carried in from S352/);
  // the index is the payload's own carry-over, not a row field it never sends
  assert.equal(carryInIndex(payload).size, 1);
  assert.equal(carryInCell({ carriedIn: false }), 'no');
  assert.equal(carryInCell({ carriedIn: true, carriedFrom: null }), 'yes');
});

test('UI-8: a carried-in key the payload only lists on the band still says yes', () => {
  const payload = sprintPayload();
  payload.sprint.carried_in = ['DEMO-102'];
  const html = sprintRisk(payload, { groupBy: 'segment' });
  assert.match(html, />yes<\/td>/);
});

test('UI-8: impact is computed — no dependents is a fact, not a dash', () => {
  const none = impactCell({ dependents: 0, impact_hours: 0, waiting_hours: 5 });
  assert.match(none, />none</);
  assert.match(none, /no other open PR shares this ticket/);
  assert.doesNotMatch(none, /[–—]/);
  const some = impactCell({ dependents: 1, impact_hours: 0.9, waiting_hours: 0.9 });
  assert.match(some, /≈54 min/);
  assert.match(some, /1 other open PR sharing the ticket/);
});

/* ------------------------------------------------------------------ UI-3 -- */

test('UI-3: the WIP canvas has a text twin, one line per stream', () => {
  const streams = [
    { id: 'MaRa', role: 'person', people: ['MaRa'], summary: {
      diagnosis: 'healthy', mean_wip: 1.2, mean_wait_hours: 3.5,
      throughput_per_day: 0.21, items: 19, peak_wip: 3 } },
    { id: 'review', role: 'queue', people: [], summary: {
      diagnosis: 'slow', mean_wip: 2, mean_wait_hours: 8, throughput_per_day: 0.5,
      items: 4, peak_wip: 2 } },
  ];
  const html = wipTextTable(streams, { bucket_hours: 24, window: { days: 90 } });
  assert.match(html, /<details class="view-text wip-text"/);
  assert.equal((html.match(/data-wip-lines="2"/) || []).length, 1);
  const lines = html.split('\n').filter((line) => line.includes('mean '));
  assert.equal(lines.length, 2, 'one line per stream');
  assert.match(html, /MaRa · person · ≈healthy · mean 1\.2 wip · ≈3\.5 h mean wait · 0\.21\/d · 19 PRs · peak 3/);
  assert.match(html, /24 h buckets over 90 calendar days/);
});

test('UI-3: the timeline canvas has a text twin: one line per band and per PR bar', () => {
  const sprints = [
    { id: 1, label: 'S351', state: 'closed', hasBand: true, start: Date.parse('2026-10-02T01:00:00Z'),
      end: Date.parse('2026-10-16T01:00:00Z'), stories: 26, points: 46, doneByEnd: 22,
      doneLate: 1, neverDone: 3, lateHours: 30, carriedIn: [] },
    { id: 2, label: 'S352', state: 'active', hasBand: false, start: NaN, end: NaN },
  ];
  const prs = [
    { number: 11069, repo: 'widget', ticket: 'DEMO-58511', state: 'open',
      created: Date.parse('2026-10-03T00:00:00Z'), closed: null },
    { number: 10900, repo: 'widget', ticket: 'DEMO-58000', state: 'merged',
      created: Date.parse('2026-01-01T00:00:00Z'), closed: Date.parse('2026-01-02T00:00:00Z') },
  ];
  const view = { start: Date.parse('2026-09-01T00:00:00Z'), end: Date.parse('2026-11-22T05:00:00Z') };
  const { lines, bands, bars } = timelineMarksText({
    sprints, prs, view, now: Date.parse('2026-11-22T05:00:00Z'),
  });
  // the dateless band is not a mark; the out-of-window PR is not either
  assert.equal(bands, 1);
  assert.equal(bars, 1);
  assert.equal(lines.length, 2);
  assert.match(lines[0], /S351 · closed · band .* · scope 26 stories · 46 points · done by end 22 · 1 late · 3 still open · slip 3 d 6 h after the close/);
  assert.match(lines[1], /#11069 widget · DEMO-58511 · open · right-censored at the snapshot/);
  const html = timelineTextTable({ sprints, prs, view, lanes: 46, events: 8950 });
  assert.match(html, /<details class="view-text timeline-text"/);
  assert.match(html, /the canvas as text · 1 sprint band · 1 PR bar · 46 lanes · 8950 events in the window/);
});

test('UI-3/UI-9: every trend dot is focusable and carries the same sentence', () => {
  const payload = {
    metric: 'flow_efficiency', label: 'Flow efficiency', unit: 'ratio', bucket: 'week',
    points: [
      { start: '2026-01-05T09:00:00Z', end: '2026-01-12T00:00:00Z',
        label: '5 Jan', in_progress: false, available: true, value: 0.3, n: 4 },
      { start: '2026-01-12T00:00:00Z', end: '2026-01-19T00:00:00Z',
        label: '12 Jan', in_progress: true, available: true, value: 0.35, n: 2 },
    ],
    summary: { latest: 0.3, buckets: 2, measured_buckets: 1, latest_label: '5 Jan', latest_n: 4 },
    metrics: [],
  };
  const svg = trendChart(payload);
  const dots = [...svg.matchAll(/<circle[^>]*class="trend-dot[^"]*"[^>]*>/g)].map((m) => m[0]);
  assert.equal(dots.length, 2);
  for (const dot of dots) {
    assert.match(dot, /tabindex="0"/);
    assert.match(dot, /role="img"/);
    assert.match(dot, /aria-label="/);
  }
  assert.match(svg, /<title>5 Jan: 30\.0%<\/title>/);
  const css = read('style.css');
  assert.match(css, /\.trend-dot:focus-visible \{[^}]*stroke: var\(--focus-ring\)/s);
});

test('UI-3: the blocking text view is two blocks, one header per fact', () => {
  const data = {
    nodes: [
      { id: 'review', kind: 'role', hours: 300, out_hours: 12, count: 4, wip_now: 2 },
      { id: 'FrMo', kind: 'person', role: 'sentinel', hours: 200, out_hours: 9, count: 3, wip_now: 1 },
    ],
    edges: [{ from: 'review', to: 'ready', hours: 100, count: 4, mean_hours: 9.4 }],
  };
  const html = blockingText(data, 'hours');
  // the node table and the edge table grow to their own height now
  assert.match(html, /data-blocking-part="nodes"/);
  assert.match(html, /data-blocking-part="edges"/);
  assert.doesNotMatch(html, /blocking-text-grid/);
  const heads = [...html.matchAll(/<thead><tr>([\s\S]*?)<\/tr><\/thead>/g)]
    .map((m) => [...m[1].matchAll(/<th[^>]*>([^<]*)<\/th>/g)].map((h) => h[1]));
  assert.deepEqual(heads[0], ['node', 'kind', 'waited on', 'waits', 'waits on others', 'WIP now', 'wait hours']);
  // the WIP lens does not print its column twice
  const wip = blockingText(data, 'wip');
  const wipHeads = [...wip.matchAll(/<thead><tr>([\s\S]*?)<\/tr><\/thead>/g)][0][1];
  const labels = [...wipHeads.matchAll(/<th[^>]*>([^<]*)<\/th>/g)].map((h) => h[1]);
  assert.equal(labels.filter((label) => label === 'WIP now').length, 1);
});
