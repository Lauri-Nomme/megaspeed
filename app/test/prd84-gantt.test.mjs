/* prd/84 §4.2: the shared story Gantt — geometry, order, text, markup.
 *
 * The component is pure (no fetch, no DOM, no clock), so every rule the PRD
 * makes non-negotiable is asserted here against hand-written rows: a missing
 * boundary is a dotted line and never a bar, a censored tail is hatched, the
 * plan window with one end is an edge marker, the risk dot needs an active
 * sprint *and* a cohort median with n, and the row order is the chase order.
 *
 * Run: node --disable-warning=MODULE_TYPELESS_PACKAGE_JSON --test app/test/
 */
import test from 'node:test';
import assert from 'node:assert/strict';

import {
  GANTT_BOUNDARIES, GANTT_SVG_ROWS, GANTT_SPANS, ganttGeometry, ganttMarkup,
  ganttText, ganttTs, ganttWindow, orderRows, riskFor, riskTitle, rowSentence,
  scaleX, spanLabel, sprintBandsFrom, zoomWindow,
} from '../gantt.js';
import { SEGMENT_PHASE } from '../ticket.js';

const NOW = Date.parse('2026-02-01T00:00:00Z');
const WINDOW = { from: Date.parse('2026-01-01T00:00:00Z'), to: NOW };

function row(overrides = {}) {
  return {
    key: 'DEMO-1',
    state: 'open',
    assignee: 'AaAa',
    points: 3,
    censored: true,
    created: '2026-01-01T00:00:00Z',
    closed: null,
    boundaries: {
      created: '2026-01-01T00:00:00Z',
      ready: '2026-01-03T00:00:00Z',
      sprint: '2026-01-05T00:00:00Z',
      started: '2026-01-07T00:00:00Z',
      pr_open: '2026-01-09T00:00:00Z',
      first_review: '2026-01-10T00:00:00Z',
      approval: null,
      merged: null,
      done: null,
    },
    segments: [
      { key: 'created_ready', hours: 16 },
      { key: 'ready_sprint', hours: 16 },
    ],
    current: { segment: 'pr_open_first_review', boundary: 'first_review', since: '2026-01-10T00:00:00Z', hours: 120 },
    prs: { count: 1, rows: [{ number: 9, repo: 'DEMO/widget', state: 'open', opened: '2026-01-09T00:00:00Z', merged: null, closed: null, censored: true, lines: 1200, rounds: 2 }] },
    active_sprint: false,
    ...overrides,
  };
}

test('prd/84: the nine boundaries and eight spans are one contract', () => {
  assert.deepEqual(GANTT_BOUNDARIES, [
    'created', 'ready', 'sprint', 'started', 'pr_open', 'first_review',
    'approval', 'merged', 'done',
  ]);
  assert.equal(GANTT_SPANS.length, 8);
  // every span starts where the previous one ends: the bars tile the row
  for (let index = 1; index < GANTT_SPANS.length; index += 1) {
    assert.equal(GANTT_SPANS[index].from, GANTT_SPANS[index - 1].to);
  }
  // and every span colours itself from the ticket page's one palette
  for (const span of GANTT_SPANS) {
    assert.ok(SEGMENT_PHASE[span.key], `${span.key} has no SEGMENT_PHASE colour`);
  }
});

test('prd/84: segment geometry comes from the boundaries, to the day', () => {
  const geometry = ganttGeometry({ rows: [row()], window: WINDOW, now: NOW });
  const [first] = geometry.rows;
  const perDay = (geometry.scale.x1 - geometry.scale.x0)
    / ((WINDOW.to - WINDOW.from) / (24 * 60 * 60 * 1000));
  // created -> ready is two calendar days wide
  assert.equal(first.segments[0].key, 'created_ready');
  assert.ok(Math.abs(first.segments[0].width - perDay * 2) < 1, first.segments[0].width);
  // created sits at the left edge of the plot
  assert.equal(first.segments[0].x, geometry.scale.x0);
  // the segment hours travel with the bar for the tooltip
  assert.equal(first.segments[0].hours, 16);
  // x maps back to the boundary within a pixel
  const x = scaleX(geometry, '2026-01-03T00:00:00Z');
  assert.ok(Math.abs(x - (first.segments[0].x + first.segments[0].width)) < 1);
});

test('prd/84: a missing boundary is a 1 px dotted line, never a bar', () => {
  const geometry = ganttGeometry({
    rows: [row({
      boundaries: {
        created: '2026-01-01T00:00:00Z', ready: '2026-01-03T00:00:00Z',
        sprint: null, started: '2026-01-07T00:00:00Z',
      },
    })],
    window: WINDOW, now: NOW,
  });
  const [first] = geometry.rows;
  // no span crosses the gap: only created -> ready is a measured bar
  assert.deepEqual(first.segments.map((segment) => segment.key), ['created_ready']);
  // the missing boundary is marked where the row stops being measured
  assert.ok(first.missing.some((gap) => gap.key === 'sprint'));
  const marker = first.missing.find((gap) => gap.key === 'sprint');
  assert.match(marker.title, /no sprint boundary/);
  // never a zero-width bar for the missing phase
  assert.ok(first.segments.every((segment) => segment.width >= 1));
});

test('prd/84: a censored tail is hatched and says what it is not', () => {
  const geometry = ganttGeometry({ rows: [row()], window: WINDOW, now: NOW });
  const [first] = geometry.rows;
  assert.ok(first.tail, 'a censored row has a tail');
  assert.match(first.tail.title, /no measured boundary after first review/);
  // the tail starts at the last measured boundary and ends at the snapshot
  const x = scaleX(geometry, '2026-01-10T00:00:00Z');
  assert.ok(Math.abs(first.tail.x - x) < 1);
  assert.ok(Math.abs((first.tail.x + first.tail.width) - geometry.now.x) < 1);
  // a done row has no tail: its timeline ends at done
  const done = ganttGeometry({
    rows: [row({
      state: 'done', censored: false, closed: '2026-01-20T00:00:00Z',
      boundaries: { ...row().boundaries, done: '2026-01-20T00:00:00Z' },
    })],
    window: WINDOW, now: NOW,
  });
  assert.equal(done.rows[0].tail, null);
});

test('prd/84: the plan window is a band, and one end is an edge marker', () => {
  const band = ganttGeometry({
    rows: [row({ target_start: '2026-01-04', target_end: '2026-01-24' })],
    window: WINDOW, now: NOW,
  });
  assert.equal(band.rows[0].plan.single, false);
  assert.ok(band.rows[0].plan.width > 1);
  const edge = ganttGeometry({
    rows: [row({ target_start: null, target_end: '2026-01-24' })],
    window: WINDOW, now: NOW,
  });
  assert.equal(edge.rows[0].plan.single, true);
  assert.equal(edge.rows[0].plan.width, 1);
  const none = ganttGeometry({ rows: [row()], window: WINDOW, now: NOW });
  assert.equal(none.rows[0].plan, null);
});

test('prd/84: the risk dot needs an active sprint and a real cohort median', () => {
  const medians = { pr_open_first_review: { median: 40, n: 42 } };
  assert.equal(riskFor(row({ active_sprint: false }), medians), false);
  assert.equal(riskFor(row({ active_sprint: true }), medians), true);
  // younger than the median is not a risk
  assert.equal(riskFor(row({
    active_sprint: true, current: { segment: 'pr_open_first_review', hours: 5 },
  }), medians), false);
  // a one-story "median" is not a benchmark (prd/57: below 10 it is noise)
  assert.equal(riskFor(row({ active_sprint: true }), {
    pr_open_first_review: { median: 1, n: 1 },
  }), false);
  // no measured segment, no dot
  assert.equal(riskFor(row({
    active_sprint: true, current: { segment: null, hours: 99 },
  }), medians), false);
  assert.match(riskTitle(row({ active_sprint: true }), medians), /cohort median/);
  assert.equal(riskTitle(row({ active_sprint: false }), medians), '');
});

test('prd/84: the default order is the chase order', () => {
  const rows = [
    row({ key: 'DEMO-9', state: 'done', censored: false, closed: '2026-01-20T00:00:00Z' }),
    row({ key: 'DEMO-2', current: { segment: 'created_ready', hours: 10 } }),
    row({ key: 'DEMO-3', current: { segment: 'created_ready', hours: 900 } }),
    row({ key: 'DEMO-4', censored: false, state: 'done', closed: '2026-01-10T00:00:00Z' }),
    row({ key: 'DEMO-5', current: { segment: null, hours: 30 } }),
  ];
  assert.deepEqual(orderRows(rows).map((item) => item.key),
    ['DEMO-3', 'DEMO-5', 'DEMO-2', 'DEMO-4', 'DEMO-9']);
  // the input is not mutated
  assert.equal(rows[0].key, 'DEMO-9');
  // created order is chronological, so the batch intake reads top-to-bottom
  assert.deepEqual(orderRows([
    row({ key: 'B', created: '2026-01-02T00:00:00Z' }),
    row({ key: 'A', created: '2026-01-01T00:00:00Z' }),
  ], 'created').map((item) => item.key), ['A', 'B']);
  // points order puts the biggest first and keeps ties stable by key
  assert.deepEqual(orderRows([
    row({ key: 'A', points: 2 }), row({ key: 'B', points: 8 }), row({ key: 'C', points: 2 }),
  ], 'points').map((item) => item.key), ['B', 'A', 'C']);
  // state groups open before done
  assert.deepEqual(orderRows([
    row({ key: 'A', state: 'done', censored: false }),
    row({ key: 'B' }),
  ], 'state').map((item) => item.key), ['B', 'A']);
});

test('prd/84: the text alternative is one sentence per row', () => {
  const geometry = ganttGeometry({ rows: [row()], window: WINDOW, now: NOW });
  const text = ganttText(geometry);
  assert.equal(text, 'DEMO-1, open, PR open → first review for 15 d 0 h, '
    + 'assignee AaAa, no measured done boundary');
  // a done row reads as its cycle, not as a segment
  assert.match(rowSentence({
    key: 'DEMO-2', state: 'done', censored: false, cycle_hours: 24,
    current: { segment: null, hours: 0 },
  }), /^DEMO-2, done, cycle 3 d 0 h/);
  // no rows is stated, not an empty string
  assert.equal(ganttText({ rows: [] }), 'no story rows');
});

test('prd/84: the SVG is bounded, labelled and slices rather than drops', () => {
  const many = Array.from({ length: 130 }, (_, index) => row({
    key: `DEMO-${index + 1}`, created: `2026-01-0${(index % 9) + 1}T00:00:00Z`,
  }));
  const geometry = ganttGeometry({ rows: many, window: WINDOW, now: NOW });
  const svg = ganttMarkup(geometry, { title: 'DEMO-100' });
  assert.match(svg, /^<svg [^>]*viewBox=/);
  assert.match(svg, /role="img"/);
  assert.match(svg, /aria-label="DEMO-100 · 130 rows, showing 1–80/);
  assert.match(svg, /data-window="0:80"/);
  assert.match(svg, /data-total="130"/);
  // the slice is explicit and the second window starts where the first ended
  const second = ganttMarkup(geometry, { from: 80, to: 130 });
  assert.match(second, /data-window="80:130"/);
  assert.match(second, /showing 81–130/);
  // a small chart draws every row and claims no slice
  const small = ganttMarkup(ganttGeometry({ rows: [row()], window: WINDOW, now: NOW }));
  assert.match(small, /data-window="0:1"/);
  assert.doesNotMatch(small, /showing/);
  assert.ok(GANTT_SVG_ROWS === 80);
});

test('prd/84: every data string in the SVG is escaped', () => {
  const geometry = ganttGeometry({
    rows: [row({ key: 'DEMO-"><script>', assignee: 'Aa & Bb' })],
    window: WINDOW, now: NOW,
  });
  const svg = ganttMarkup(geometry);
  assert.doesNotMatch(svg, /<script>/);
  assert.match(svg, /DEMO-&quot;&gt;&lt;script&gt;/);
  // every interpolated value is entity-escaped, so no data string is markup
  assert.match(svg, /assignee Aa &amp; Bb/);
});

test('prd/84: sprint bands clip to the window and survive a missing date', () => {
  const bands = sprintBandsFrom({ sprints: [
    { id: 1, label: 'S352', state: 'closed', start: '2025-12-01T00:00:00Z', end: '2026-01-10T00:00:00Z' },
    { id: 2, label: 'S353', state: 'closed', start: null, end: null },
  ] });
  assert.equal(bands.length, 2);
  const geometry = ganttGeometry({ rows: [row()], window: WINDOW, now: NOW, bands });
  assert.equal(geometry.bands.length, 1);
  assert.equal(geometry.bands[0].x, geometry.scale.x0);   // clipped at the left edge
  assert.equal(geometry.bands[0].label, 'S352');
});

test('prd/84: an empty or inverted window is refused, never divided by', () => {
  const geometry = ganttGeometry({
    rows: [row()], window: { from: NOW, to: NOW }, now: NOW,
  });
  assert.ok(geometry.window.to > geometry.window.from);
  assert.ok(Number.isFinite(geometry.now.x));
  // no rows at all is still a geometry, not a crash
  const blank = ganttGeometry({ rows: [], window: null, now: NOW });
  assert.equal(blank.rows.length, 0);
  assert.ok(blank.window.to > blank.window.from);
});

test('prd/84: the zoom presets are the epic, a quarter and the last 30 days', () => {
  const created = '2026-01-01T00:00:00Z';
  const epic = zoomWindow('epic', { created, now: NOW });
  assert.equal(epic.from, Date.parse(created));
  // two weeks of slack after the snapshot, so "now" is not the last pixel
  assert.equal(epic.to - NOW, 14 * 24 * 60 * 60 * 1000);
  const quarter = zoomWindow('quarter', { created, now: NOW });
  assert.equal((quarter.to - quarter.from) / (24 * 60 * 60 * 1000), 90);
  const month = zoomWindow('month', { created, now: NOW });
  assert.equal((month.to - month.from) / (24 * 60 * 60 * 1000), 30);
  // no snapshot, no window (the page then falls back to the row extent)
  assert.equal(zoomWindow('epic', { created, now: null }), null);
});

test('prd/84: timestamps accept ISO, ms and nothing else', () => {
  assert.equal(ganttTs('2026-01-01T00:00:00Z'), Date.parse('2026-01-01T00:00:00Z'));
  assert.equal(ganttTs(1000), 1000);
  assert.equal(ganttTs(null), null);
  assert.equal(ganttTs(''), null);
  assert.equal(ganttTs('not a date'), null);
  assert.equal(ganttTs(undefined), null);
});

test('prd/84: the row window is one rule for the SVG and its sibling column', () => {
  const rows = Array.from({ length: 90 }, (_, index) => row({ key: `K-${index}` }));
  const geometry = ganttGeometry({ rows, window: WINDOW, now: NOW });
  assert.deepEqual(ganttWindow(geometry), { from: 0, to: 80, total: 90, virtual: true });
  assert.deepEqual(ganttWindow(geometry, { from: 10, to: 20 }),
    { from: 10, to: 20, total: 90, virtual: true });
  // an out-of-range request clamps instead of inventing rows
  assert.deepEqual(ganttWindow(geometry, { from: 85 }),
    { from: 85, to: 90, total: 90, virtual: true });
  // an all-rows request over a big list keeps the 80-row budget explicit
  assert.deepEqual(ganttWindow(geometry, { from: 0, to: 90 }),
    { from: 0, to: 90, total: 90, virtual: false });
});

test('prd/84: a span label says what the payload can know', () => {
  // the epic payload has no reviewer_added stamp, so the span is the whole wait
  assert.equal(spanLabel('pr_open_first_review'), 'PR open → first review');
  // the ticket page's own names fill the gaps
  assert.equal(spanLabel('created_ready'), 'created → ready');
  assert.equal(spanLabel('merge_verification'), 'merge → verification');
});

test('prd/84: PR ticks carry open, merged and declined (not a phase)', () => {
  const geometry = ganttGeometry({
    rows: [row({
      prs: { count: 3, rows: [
        { number: 1, repo: 'DEMO/widget', state: 'merged', opened: '2026-01-02T00:00:00Z', merged: '2026-01-05T00:00:00Z', closed: '2026-01-05T00:00:00Z', censored: false, lines: 300 },
        { number: 2, repo: 'DEMO/widget', state: 'open', opened: '2026-01-06T00:00:00Z', merged: null, closed: null, censored: true, lines: 40 },
        { number: 3, repo: 'DEMO/widget', state: 'declined', opened: '2026-01-07T00:00:00Z', merged: null, closed: '2026-01-08T00:00:00Z', censored: false, lines: 90 },
      ] },
    })],
    window: WINDOW, now: NOW,
  });
  const ticks = geometry.rows[0].prs;
  assert.deepEqual(ticks.map((tick) => tick.kind), ['merged', 'open', 'declined']);
  assert.match(ticks[0].title, /DEMO\/widget#1 · 300 lines · merged/);
  // a merged tick spans open -> merge, an open one runs to the snapshot
  assert.ok(ticks[0].width > 1);
  assert.ok(ticks[1].width > 100);
  // the markup marks each kind so CSS can fill, hollow or cross it
  const svg = ganttMarkup(geometry);
  assert.match(svg, /class="gantt-pr merged"/);
  assert.match(svg, /class="gantt-pr open"/);
  assert.match(svg, /class="gantt-pr declined"/);
});

test('prd/84/85: the axis step and its label are options, not a fork', () => {
  // prd/85's sprint-day axis: one tick per calendar day, labelled by the caller
  const geometry = ganttGeometry({
    rows: [row()],
    window: { from: Date.parse('2026-01-05T00:00:00Z'), to: Date.parse('2026-01-09T00:00:00Z') },
    now: NOW,
    axis: { step: 'day', label: (ms) => `d${Math.round((ms - Date.parse('2026-01-05T00:00:00Z')) / (24 * 60 * 60 * 1000))}` },
  });
  assert.equal(geometry.axis.step, 'day');
  assert.deepEqual(geometry.axis.ticks.map((tick) => tick.label), ['d0', 'd1', 'd2', 'd3', 'd4']);
  // the default is weekly for a short span and monthly for a long one
  assert.equal(ganttGeometry({ rows: [row()], window: WINDOW, now: NOW }).axis.step, 'week');
  assert.equal(ganttGeometry({
    rows: [row()],
    window: { from: Date.parse('2024-01-01T00:00:00Z'), to: NOW }, now: NOW,
  }).axis.step, 'month');
});
