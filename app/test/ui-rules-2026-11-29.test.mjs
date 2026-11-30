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

import {
  BLOCKED_DEFINITION, deliveryTable, impactCell, overviewMarkup,
} from '../tables.js';
import { responseTable, wipTextTable } from '../queues.js';
import { carryInCell, carryInIndex, sprintRisk } from '../sprint.js';
import { blockingText } from '../graph.js';
import { timelineMarksText, timelineTextTable } from '../timeline.js';
import { trendChart } from '../trend.js';
import { policyMarkup } from '../policy.js';
import { epicGantt } from '../epic.js';
import { sprintStrip } from '../sprints.js';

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
  // UI-18: the number is what is loaded, never "events in the window" — the
  // window can hold 81k while the cap loads 40k.
  assert.match(html, /the canvas as text · 1 sprint band · 1 PR bar · 46 lanes · 8950 events loaded/);
  const capped = timelineTextTable({
    sprints, prs, view, lanes: 46, events: 8950, eventTotal: 81119, eventCapped: true,
  });
  assert.match(capped, /newest 8950 of 81\.1k events loaded/);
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

/* ----------------------------------------------------------------- UI-10 -- */

function epicPayload() {
  return {
    ok: true,
    key: 'DEMO-56715',
    snapshot: '2026-11-22T05:00:00Z',
    epic: { key: 'DEMO-56715', state: 'open', created: '2026-10-20T09:00:00Z' },
    stories: [{
      key: 'DEMO-56701', state: 'open', points: 3, censored: true,
      created: '2026-10-20T09:00:00Z',
      boundaries: {
        created: '2026-10-20T09:00:00Z', ready: '2026-10-22T09:00:00Z',
        sprint: '2026-10-24T09:00:00Z', started: '2026-10-26T09:00:00Z',
        pr_open: '2026-10-28T09:00:00Z', first_review: '2026-10-30T09:00:00Z',
        approval: null, merged: null, done: null,
      },
      segments: [{ key: 'created_ready', hours: 16 }],
      current: { segment: 'pr_open_first_review', since: '2026-10-30T09:00:00Z', hours: 240 },
      prs: { count: 1, merged: 0, rows: [] },
    }],
    sprints: [],
    segment_medians: {},
    notes: {},
  };
}

test('UI-10: the epic now-cell keeps its full sentence on hover', () => {
  const html = epicGantt(epicPayload());
  assert.match(html, /<span class="epic-now-seg" title="PR open → first review for 30 d 0 h">PR open → first review for 30 d 0 h<\/span>/);
});

test('UI-10: the at-risk note cell carries its full value', async () => {
  const { atRiskMarkup } = await import('../sprints.js');
  const html = atRiskMarkup({ at_risk: { available: true, rows: [{
    key: 'DEMO-58743', reason: 'no-live-pr', label: 'no live PR', points: 3,
    waiting_hours: 30,
    detail: { prs: [11069, 11070, 11071, 11072, 11073, 11074, 11075, 11076] },
  }] } });
  assert.match(html, /class="c-note"[^>]*title="#11069, #11070/);
  assert.match(html, />#11069, #11070/);
});

/* ------------------------------------------------------------------ UI-7 -- */

function overviewPayload(blockingOverrides = {}) {
  return {
    delivery: {
      rows: [{ object_id: 'PR:1', number: 1, repo_short: 'widget', ticket: 'DEMO-1', blocked: false, waiting_hours: 2 }],
      counts: { open: 1, blocked: 0, waiting_week_hours: 40 },
      done_open: { available: true, count: 0, rows: [] },
    },
    queues: null,
    blocking: {
      hours_mode: 'business',
      window: { days: 90 },
      totals: { hours: 2610.3, nodes: 3, edges: 4 },
      edges: [
        { from: 'author', to: 'review', hours: 100, count: 60 },
        { from: 'review', to: 'ready', hours: 50, count: 20 },
      ],
      ...blockingOverrides,
    },
  };
}

test('UI-7: the measured-wait tile carries a clock, a window and an n', () => {
  const html = overviewMarkup(overviewPayload());
  assert.match(html, /data-kpi="wait"/);
  assert.match(html, /measured wait/);
  assert.match(html, /business hours/);
  assert.match(html, /over 90 calendar days/);
  assert.match(html, /80 measured waits/);
  // the wording is the graph's own basis, never "response time"
  assert.match(html, /each handover once/);
});

test('UI-7: the sprint on-time count names the population it measures', () => {
  const html = sprintStrip({
    available: true,
    sprints: [
      { sprint_id: 1, sprint_no: 351, state: 'closed', object_id: 'SPRINT:DEMO#1', band_start: '2026-10-01T00:00:00Z', band_end: '2026-10-15T00:00:00Z' },
      { sprint_id: 2, sprint_no: 352, state: 'closed', band_start: '2026-10-15T00:00:00Z', band_end: '2026-10-29T00:00:00Z' },
    ],
    delivery: { measured_sprints: 1, closed_sprints: 2, min_stories: 3, on_time_sprints: 0, target_share: 0.8 },
    scope: {},
  });
  assert.match(html, /0\/1 closed sprints on time/);
  assert.match(html, /1 of 2 closed sprints clear the 3-story floor/);
  assert.match(html, /2 sprint ids in the sprint lens: 1 with a SPRINT object, 1 membership-only/);
});

test('UI-7: a percentage headline on the verdict ladder keeps its n', async () => {
  const { ladderMarkup } = await import('../verdict.js');
  const html = ladderMarkup({
    ladder: [{
      step: 'exploit', state: 'open',
      rules: [
        { id: 'jira-waiting-time', title: 'The team spends 31% of ticket cycle time in the created → ready segment', n: 139 },
        { id: 'stale-prs', title: '4 stale PRs — 3 open past 1 d 3 h', n: 4 },
      ],
      labs: [],
    }],
  });
  // the percentage carries its cohort...
  assert.match(html, /31% of ticket cycle time[^<]*<span class="muted rung-rule-n"[^>]*> n=139<\/span>/);
  // ...a count that is not a percentage does not need a badge
  assert.equal((html.match(/rung-rule-n/g) || []).length, 1);
});

test('UI-7: the blocking honesty line states the clock of its wait', () => {
  // the wait is computed in main.js; the guard is that the statement names the
  // clock the payload reports (UI-7), next to the window in the assumption line.
  const main = read('main.js');
  assert.match(main, /measured wait` \+\n\s+\(data\.hours_mode === 'business' \? ' \(business hours\)' : ' \(wall-clock hours\)'\)/);
  assert.match(main, /data\.window\.days\} calendar days in view/);
});

/* ----------------------------------------------------------------- UI-12 -- */

test('UI-12: "nothing blocked" defines blocked and where it is set', () => {
  assert.match(BLOCKED_DEFINITION, /requested change/);
  assert.match(BLOCKED_DEFINITION, /code host/);
  assert.match(BLOCKED_DEFINITION, /not by a Jira status/);
  assert.match(BLOCKED_DEFINITION, /waiting for a review is not blocked/);
  const overview = overviewMarkup(overviewPayload());
  assert.match(overview, /data-kpi="blocked"/);
  assert.match(overview, /data-blocked-definition/);
  assert.match(overview, /blocked = a requested change/);
  const empty = deliveryTable({
    rows: [], counts: { open: 0, blocked: 0 },
    done_open: { available: true, count: 0, rows: [] },
  }, 'blocked');
  assert.match(empty, /Nothing blocked/);
  assert.match(empty, /Blocked means a requested change/);
  assert.match(empty, /code host/);
});

test('UI-12: Run scenario is disabled with its reason while the baseline fails', () => {
  const failed = policyMarkup({
    available: true,
    validation: { ok: false, status: 'failed', predicted_median_hours: 29, historical_median_hours: 5.7, percent_off: 400, tolerance: 0.2 },
    calibration: {}, baseline: { ok: false, predicted: {} },
  }, null);
  const button = failed.match(/<button[^>]*id="policy-run"[^>]*>/)[0];
  assert.match(button, /disabled/);
  assert.match(button, /aria-describedby="policy-run-why"/);
  assert.match(button, /title="the baseline failed validation/);
  assert.match(failed, /id="policy-run-why"/);
  assert.match(failed, /Run is disabled: the baseline failed validation/);
  // a validated baseline leaves the button live
  const ok = policyMarkup({
    available: true,
    validation: { ok: true, status: 'validated', predicted_median_hours: 6, historical_median_hours: 5.7, percent_off: 5, tolerance: 0.2 },
    calibration: {}, baseline: { ok: true, predicted: { spread: {} } },
  }, null);
  assert.doesNotMatch(ok.match(/<button[^>]*id="policy-run"[^>]*>/)[0], /disabled/);
  assert.doesNotMatch(ok, /policy-run-why/);
});
