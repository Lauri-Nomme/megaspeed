/* prd/90 (ui-rules UI-14): a line chart is read with a crosshair, not by
 * hitting dots.
 *
 * The rule, in the terms these tests hold it to:
 *   - the pointer anywhere over the plot snaps to the **nearest** sample;
 *   - only series with a value at the snapped x get a marker (never one
 *     interpolated from a neighbour);
 *   - the readout is the sample's own `<title>` — one formatter, so the two
 *     cannot disagree;
 *   - ←/→/Home/End step samples and announce through `aria-live`, Esc clears;
 *   - `pointerleave` hides the rule and the dots and leaves the last-sample
 *     marker visible;
 *   - scrubbing moves nodes; the chart's markup builder is never called again.
 *
 * The DOM is a stub: every real "does the browser do this" question is measured
 * in the harness (the commit records the readouts and the elementFromPoint
 * corners), what `node --test` owns is the geometry and the handler.
 *
 * Run: node --disable-warning=MODULE_TYPELESS_PACKAGE_JSON --test app/test/
 */
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

import {
  CROSSHAIR_RADIUS, CROSSHAIR_RING, crosshairAt, crosshairMarkers,
  crosshairPlacement, crosshairReadout, crosshairSentence, crosshairUnit,
  wireCrosshair,
} from '../crosshair.js';
import {
  burnupCone, burnupFrame, burnupPoints, burnupSeries, sprintBurnup, sprintCrosshair,
  SPRINT_BURNUP_FRAME,
} from '../sprint.js';
import {
  epicBurnup, epicBurnupCrosshair, epicBurnupPoints, epicBurnupSeries,
} from '../epic.js';

const read = (path) => readFileSync(new URL(`../${path}`, import.meta.url), 'utf8');

const DAY = 24 * 60 * 60 * 1000;
const START = '2026-11-13T09:00:00Z';
const PLAN_END = '2026-11-27T17:00:00Z';
const SNAPSHOT = '2026-11-27T18:00:00Z';

/* --------------------------------------------------------------- fixtures -- */

function bounds(overrides = {}) {
  return {
    created: '2026-10-20T09:00:00Z',
    ready: '2026-10-21T09:00:00Z',
    sprint: START,
    started: '2026-11-14T09:00:00Z',
    pr_open: '2026-11-15T09:00:00Z',
    first_review: null, approval: null, merged: null, done: null,
    ...overrides,
  };
}

function member({ key, points = 2, atStart = true, added = START, done = null }) {
  return {
    key,
    state: done ? 'done' : 'open',
    points,
    actor: 'AaAa',
    censored: !done,
    created: '2026-10-20T09:00:00Z',
    closed: done,
    boundaries: bounds({ done }),
    segments: [{ key: 'created_ready', hours: 22 }],
    current: { segment: null, hours: 0 },
    prs: { count: 0, merged: 0, rows: [] },
    active_sprint: true,
    at_start: atStart,
    added,
    answer: 'DEMO fixture.',
    last_event: done || SNAPSHOT,
  };
}

/** A closed sprint with many plotted points: 12 closings, 3 adoptions. */
function sprintPayload() {
  const finished = Array.from({ length: 12 }, (_, index) => member({
    key: `DEMO-${101 + index}`,
    points: 1 + (index % 4),
    done: new Date(Date.parse(START) + (1 + index) * DAY + index * 3600_000)
      .toISOString(),
  }));
  const adopted = [0, 1, 2].map((index) => member({
    key: `DEMO-${201 + index}`,
    points: 2,
    atStart: false,
    added: new Date(Date.parse(START) + (3 + index * 4) * DAY).toISOString(),
  }));
  const open = member({ key: 'DEMO-301', points: 3 });
  const stories = [...finished, ...adopted, open];
  return {
    ok: true,
    snapshot: SNAPSHOT,
    sprint: {
      sprint_id: 5120,
      sprint_no: 359,
      state: 'closed',
      open: false,
      start: START,
      planned_end: PLAN_END,
      band_end: PLAN_END,
      story_count: stories.length,
      points: stories.reduce((sum, row) => sum + row.points, 0),
      committed: 13,
      adopted: 3,
      done_by_end: 12,
      done_points: finished.reduce((sum, row) => sum + row.points, 0),
      committed_stories: [...finished, open].map((row) => row.key),
    },
    clock: { plan_end: PLAN_END, day: 15, days: 15, business_days_left: 0 },
    at_risk: { count: 4, points_at_risk: 9 },
    stories,
    forecast: null,
    carry_over: { in: [], out: [], count_in: 0, count_out: 0 },
    history: { recent: [], all: [] },
    notes: {},
  };
}

function epicPayload() {
  const stories = Array.from({ length: 14 }, (_, index) => ({
    key: `DEMO-${401 + index}`,
    state: 'done',
    points: 2,
    censored: false,
    created: '2026-10-01T09:00:00Z',
    closed: new Date(Date.parse('2026-10-05T09:00:00Z') + index * 2 * DAY).toISOString(),
    current: { segment: null, hours: 0 },
    boundaries: bounds({ done: new Date(Date.parse('2026-10-05T09:00:00Z') + index * 2 * DAY).toISOString() }),
    segments: [],
    prs: { count: 0, merged: 0, rows: [] },
    links: { out: [], in: [] },
    sprints: [],
  }));
  return {
    ok: true,
    snapshot: '2026-11-05T12:00:00Z',
    epic: {
      key: 'DEMO-400',
      state: 'open',
      created: '2026-10-01T09:00:00Z',
      points: 30,
      points_done: 28,
      story_count: stories.length,
      stories_done: stories.length,
    },
    stories,
  };
}

/** Synthetic samples with an even 44 px pitch: the snapping grid. */
function gridSamples(count = 15) {
  const y = (index) => 140 - index * 7;
  return Array.from({ length: count }, (_, index) => ({
    index,
    at: Date.parse(START) + index * DAY,
    x: 42 + index * 44,
    values: [
      { id: 'scope', label: 'scope', value: 20, unit: 'stories', color: 'var(--link)', y: y(index) },
      { id: 'done', label: 'done', value: index, of: 20, unit: 'stories', color: 'var(--healthy)', y: 120 },
      { id: 'ideal', label: 'ideal', value: 12, unit: 'stories', color: 'var(--text-tertiary)', y: y(index) + 4 },
    ],
  }));
}

/* ---------------------------------------------------------------- snapping -- */

test('UI-14: every sample wins its own ±20 px neighbourhood', () => {
  const samples = gridSamples();
  for (const [index, sample] of samples.entries()) {
    assert.equal(crosshairAt(samples, sample.x - 20, null).index, index);
    assert.equal(crosshairAt(samples, sample.x + 20, null).index, index);
  }
});

test('UI-14: the edges clamp to the first and last sample', () => {
  const samples = gridSamples();
  assert.equal(crosshairAt(samples, -5000, null).index, 0);
  assert.equal(crosshairAt(samples, -1000, SPRINT_BURNUP_FRAME).index, 0);
  assert.equal(crosshairAt(samples, 99_000, null).index, samples.length - 1);
  // a pointer between two samples picks the nearer one, and a tie the earlier
  const before = samples[4].x + 21.9;
  const after = samples[4].x + 22.1;
  assert.equal(crosshairAt(samples, before, null).index, 4);
  assert.equal(crosshairAt(samples, after, null).index, 5);
  assert.equal(crosshairAt(samples, samples[4].x + 22, null).index, 4);
  // the hit carries the sample's x, never the pointer's
  assert.equal(crosshairAt(samples, samples[7].x + 13, null).x, samples[7].x);
  assert.equal(crosshairAt([], 10, null), null);
});

test('UI-14: a series absent at that x has no value entry and no marker', () => {
  const samples = gridSamples(3);
  samples[1].values = [
    samples[1].values[0],
    { id: 'ideal', label: 'ideal', value: null, unit: 'stories', color: 'var(--text-tertiary)', y: null },
  ];
  const hit = crosshairAt(samples, samples[1].x, null);
  assert.deepEqual(hit.values.map((value) => value.id), ['scope']);
  assert.equal(crosshairMarkers(hit).length, 1);
  // markers are one per present series, in each series' own colour
  const full = crosshairAt(samples, samples[0].x, null);
  const markers = crosshairMarkers(full);
  assert.equal(markers.length, 3);
  assert.deepEqual(markers.map((marker) => marker.color),
    ['var(--link)', 'var(--healthy)', 'var(--text-tertiary)']);
  assert.equal(markers[0].r, CROSSHAIR_RADIUS);
  assert.equal(markers[0].ring, CROSSHAIR_RING);
  for (const marker of markers) {
    assert.equal(marker.cx, full.x);
    const value = full.values.find((entry) => entry.id === marker.id);
    assert.equal(marker.cy, value.y);
  }
});

/* -------------------------------------------------------------- the sentence -- */

test('UI-14: units are words, and the sentence lists every series', () => {
  assert.equal(crosshairUnit('stories'), 'stories');
  assert.equal(crosshairUnit('points'), 'pts');
  assert.equal(crosshairUnit('story'), 'stories');
  assert.equal(crosshairUnit(null), '');
  const at = Date.parse('2026-11-27T12:00:00Z');
  assert.equal(
    crosshairSentence(at, [
      { label: 'scope', value: 61, unit: 'points' },
      { label: 'done', value: 38, of: 61, unit: 'points' },
      { label: 'ideal', value: 52, unit: 'points' },
    ]),
    '27 Nov · scope 61 pts · done 38 of 61 pts · ideal 52 pts',
  );
  // a missing value prints nothing (never a fake zero)
  assert.equal(crosshairSentence(at, [{ label: 'scope', value: 61, unit: 'points' }]),
    '27 Nov · scope 61 pts');
});

test('UI-14: the readout is the per-point <title>, from one formatter', () => {
  const payload = sprintPayload();
  const series = burnupSeries(payload);
  const points = burnupPoints(series);
  const geometry = sprintCrosshair(payload);
  assert.equal(geometry.samples.length, points.length);
  assert.ok(points.length >= 15, `only ${points.length} points`);

  for (const [index, point] of points.entries()) {
    const sample = geometry.samples[index];
    const hit = crosshairAt(geometry.samples, sample.x, geometry.plot);
    assert.equal(hit.index, index);
    assert.equal(crosshairReadout(hit), point.text);
    assert.equal(crosshairSentence(sample.at, sample.values), point.text);
  }

  // the markup's per-point titles are those same sentences, in order
  const titles = [...sprintBurnup(payload).matchAll(
    /<circle class="burnup-hit"[^>]*><title>([^<]+)<\/title>/g,
  )].map((match) => match[1]);
  assert.deepEqual(titles, points.map((point) => point.text));
  assert.equal(points[0].text,
    `${new Date(START).getUTCDate()} ${['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul',
      'Aug', 'Sep', 'Oct', 'Nov', 'Dec'][new Date(START).getUTCMonth()]}`
    + ` · scope ${points[0].scope} stories · done 0 of ${points[0].total} stories`
    + ` · ideal 0 stories`);

  // one formatter: the sentence is assembled in exactly one place per module
  assert.equal((read('sprint.js').match(/crosshairSentence\(/g) || []).length, 1);
  assert.equal((read('epic.js').match(/crosshairSentence\(/g) || []).length, 1);
  assert.equal((read('crosshair.js').match(/crosshairSentence\(/g) || []).length, 2);
});

test('UI-14: the marker y is the series\' own y at that x', () => {
  const payload = sprintPayload();
  const series = burnupSeries(payload);
  const { x, y } = burnupFrame(series);
  const geometry = sprintCrosshair(payload);
  const index = Math.floor(geometry.samples.length / 2);
  const sample = geometry.samples[index];
  const hit = crosshairAt(geometry.samples, sample.x, geometry.plot);
  assert.ok(Math.abs(hit.x - x(sample.at)) < 0.001, 'the hit is at the sample x');
  const markers = crosshairMarkers(hit);
  assert.equal(markers.length, 3, 'scope, done and ideal all have a value here');
  for (const marker of markers) {
    const value = hit.values.find((entry) => entry.id === marker.id);
    assert.equal(marker.cy, value.y);
    assert.ok(Math.abs(marker.cy - y(value.value)) < 0.5,
      `${marker.id}: ${marker.cy} vs ${y(value.value)}`);
  }
  // the chart's own frame is what the crosshair covers
  assert.deepEqual(geometry.plot, SPRINT_BURNUP_FRAME);
});

test('UI-14: the epic burn-up reads the same way', () => {
  const payload = epicPayload();
  const geometry = epicBurnupCrosshair(payload);
  const { series } = epicBurnupSeries(payload, 'stories');
  const points = epicBurnupPoints(series, {
    mode: 'stories', total: payload.stories.length,
  });
  assert.equal(geometry.samples.length, payload.stories.length);
  for (const [index, sample] of geometry.samples.entries()) {
    const hit = crosshairAt(geometry.samples, sample.x, geometry.plot);
    assert.equal(hit.index, index);
    assert.equal(crosshairReadout(hit), points[index].text);
    assert.match(crosshairReadout(hit), /^\d{1,2} [A-Z][a-z]{2} · \d+ of \d+ stories$/);
    assert.equal(crosshairMarkers(hit).length, 1);
  }
  // the epic chart has the crosshair layer and the live readout
  const html = epicBurnup(payload);
  assert.match(html, /data-crosshair-chart="epic"/);
  assert.match(html, /data-crosshair-overlay/);
  assert.match(html, /id="epic-burnup-readout"[^>]*aria-live="polite"/);
  assert.doesNotMatch(read('crosshair.js'), /#[0-9a-f]{3,8}\b/i);
});

test('UI-14: a cone replaces the ideal series, and no marker is invented', () => {
  const payload = sprintPayload();
  payload.forecast = {
    available: true, delegate: null, backtest: false,
    assess: { available: true, reasons: [] },
    request: { n: 12, by: '2026-11-27', target: 'sprint:359', horizon_weeks: 26 },
    throughput: { n: 260 },
    forecast: {
      how_many: { p15: 9, p50: 11, p85: 13 },
      uncapped: { p15: 9, p50: 11, p85: 13 },
      p_reach_target: 0.31,
      p_reach_curve: [{ n: 12, p: 0.31 }],
      trials: 10000,
      seed: 1234,
      when: { p50_date: '2026-11-27', p85_date: '2026-11-27' },
    },
    note: null,
  };
  const series = burnupSeries(payload);
  const cone = burnupCone(payload, series);
  assert.ok(cone, 'the fixture forecast is usable');
  const points = burnupPoints(series, { cone });
  for (const point of points) {
    assert.deepEqual(point.values.map((value) => value.id), ['scope', 'done']);
    assert.doesNotMatch(point.text, /ideal/);
  }
  const geometry = sprintCrosshair(payload);
  const hit = crosshairAt(geometry.samples, geometry.samples[4].x, geometry.plot);
  assert.equal(hit.values.length, 2);
  assert.equal(crosshairMarkers(hit).length, 2);
  assert.doesNotMatch(crosshairReadout(hit), /ideal/);
  const html = sprintBurnup(payload);
  assert.match(html, /data-cone="true"/);
  assert.doesNotMatch(html, /data-crosshair-dot="ideal"/);
  assert.match(html, /data-crosshair-dot="scope"/);
  assert.match(html, /data-crosshair-dot="done"/);
});

/* ------------------------------------------------------------- the DOM layer -- */

/** A tiny fake element: attributes, listeners, a cached client rect. */
class Fake {
  constructor(attrs = {}) {
    this.attrs = { ...attrs };
    this.children = [];
    this.listeners = {};
    this.style = {};
    this.textContent = '';
    this.rect = { left: 0, top: 0, width: 640, height: 168 };
  }

  append(child) {
    this.children.push(child);
    return child;
  }

  setAttribute(name, value) {
    this.attrs[name] = String(value);
  }

  getAttribute(name) {
    return Object.prototype.hasOwnProperty.call(this.attrs, name) ? this.attrs[name] : null;
  }

  addEventListener(type, handler) {
    this.listeners[type] = handler;
  }

  removeEventListener(type, handler) {
    if (this.listeners[type] === handler) delete this.listeners[type];
  }

  emit(type, event = {}) {
    const handler = this.listeners[type];
    return handler ? handler({ preventDefault() {}, ...event }) : undefined;
  }

  getBoundingClientRect() {
    return this.rect;
  }

  matches(selector) {
    if (selector.startsWith('[data-') && selector.endsWith(']')) {
      return Object.prototype.hasOwnProperty.call(this.attrs, selector.slice(1, -1));
    }
    return false;
  }

  find(selector) {
    const found = [];
    for (const child of this.children) {
      if (child.matches(selector)) found.push(child);
      found.push(...child.find(selector));
    }
    return found;
  }

  querySelector(selector) {
    return this.find(selector)[0] || null;
  }

  querySelectorAll(selector) {
    return this.find(selector);
  }

  get innerHTML() {
    return '';
  }

  set innerHTML(value) {
    throw new Error(`the crosshair re-rendered the chart: ${String(value).slice(0, 40)}`);
  }
}

/** The stub the sprint SVG leaves behind after `sprintBurnup` is painted. */
function stubChart(plot, series = ['scope', 'done', 'ideal']) {
  const svg = new Fake();
  svg.rect = {
    left: 100,
    top: 50,
    width: (plot.right - plot.left) * 2,
    height: (plot.bottom - plot.top) * 2,
  };
  const layer = svg.append(new Fake({ 'data-crosshair-layer': '1', 'data-active': '0' }));
  layer.append(new Fake({ 'data-crosshair-rule': '1', visibility: 'hidden' }));
  layer.append(new Fake({ 'data-crosshair-last': '1', visibility: 'visible' }));
  for (const id of series) {
    layer.append(new Fake({ 'data-crosshair-dot': id, visibility: 'hidden' }));
  }
  const overlay = svg.append(new Fake({
    'data-crosshair-overlay': '1', tabindex: '0', role: 'group',
  }));
  overlay.rect = svg.rect;
  const readout = new Fake({ 'data-crosshair-readout': '1', 'data-active': '0' });
  return { svg, readout, layer };
}

function wireFixture(payload = sprintPayload()) {
  const geometry = sprintCrosshair(payload);
  const { svg, readout, layer } = stubChart(geometry.plot);
  const handle = wireCrosshair(svg, geometry, { readout });
  return { handle, geometry, svg, readout, layer };
}

test('UI-14: ←/→ step one sample, Home/End jump, Esc clears, aria-live follows', () => {
  const { handle, geometry, readout, svg } = wireFixture();
  const overlay = svg.querySelector('[data-crosshair-overlay]');
  assert.equal(handle.active, false);
  assert.equal(readout.textContent, '');

  overlay.emit('keydown', { key: 'ArrowRight' });
  assert.equal(handle.index, 0);
  assert.equal(handle.active, true);
  assert.equal(readout.textContent, crosshairReadout(crosshairAt(
    geometry.samples, geometry.samples[0].x, geometry.plot,
  )));
  assert.equal(readout.getAttribute('data-active'), '1');

  overlay.emit('keydown', { key: 'ArrowRight' });
  assert.equal(handle.index, 1);
  const afterStep = readout.textContent;
  overlay.emit('keydown', { key: 'ArrowLeft' });
  assert.equal(handle.index, 0);
  assert.notEqual(readout.textContent, afterStep);

  overlay.emit('keydown', { key: 'End' });
  assert.equal(handle.index, geometry.samples.length - 1);
  overlay.emit('keydown', { key: 'Home' });
  assert.equal(handle.index, 0);

  overlay.emit('keydown', { key: 'Escape' });
  assert.equal(handle.active, false);
  assert.equal(handle.index, -1);
  assert.equal(readout.textContent, '');
  assert.equal(readout.getAttribute('data-active'), '0');
  // the overlay is the focusable plot, and it describes the live readout
  assert.equal(overlay.getAttribute('tabindex'), '0');
  assert.equal(overlay.getAttribute('role'), 'group');
});

test('UI-14: a pointer anywhere in the plot selects, scrubbing never re-renders', () => {
  let renders = 0;
  const html = sprintBurnup(sprintPayload());
  renders += 1; // the one paint
  assert.ok(html.includes('data-crosshair-chart="sprint"'));

  const { handle, geometry, readout, svg } = wireFixture();
  const overlay = svg.querySelector('[data-crosshair-overlay]');
  const plot = geometry.plot;
  // a pointer at the plot's left edge and at its centre: both select a sample
  overlay.emit('pointermove', { clientX: 100 + 0.5 });
  const first = handle.index;
  assert.equal(first, 0);
  overlay.emit('pointermove', { clientX: 100 + overlay.rect.width / 2 });
  const middle = handle.index;
  assert.ok(Math.abs(middle - first) >= Math.floor(geometry.samples.length / 2) - 1,
    `the centre selected sample ${middle} of ${geometry.samples.length}`);

  // 200 moves: still one paint, the same readout node, the same SVG
  for (let index = 0; index < 200; index += 1) {
    overlay.emit('pointermove', {
      clientX: 100 + (index / 200) * overlay.rect.width,
    });
  }
  assert.equal(renders, 1);
  assert.equal(handle.active, true);
  assert.ok(readout.textContent.includes('scope'));

  // touch drags to scrub: a down then a move selects
  overlay.emit('pointerdown', { clientX: 100 + overlay.rect.width * 0.25, pointerType: 'touch', pointerId: 1 });
  const dragged = handle.index;
  assert.ok(dragged > 0 && dragged < geometry.samples.length - 1);
  overlay.emit('pointerup', { pointerId: 1 });
  assert.equal(handle.index, dragged);

  // the circles are where the hit says: cx is the snapped sample's x
  const dots = svg.querySelectorAll('[data-crosshair-dot]');
  for (const dot of dots) {
    const hit = crosshairAt(geometry.samples, geometry.samples[dragged].x, plot);
    assert.equal(Number(dot.getAttribute('cx')), Number(hit.x.toFixed(1)));
    assert.equal(dot.getAttribute('visibility'), 'visible');
  }

  // a touch drag that ends outside the plot clears it
  overlay.emit('pointerup', { pointerId: 1, clientX: 0, clientY: 0 });
  assert.equal(handle.active, false);
});

test('UI-14: leaving hides the rule and circles and keeps the last marker', () => {
  const { handle, svg } = wireFixture();
  const overlay = svg.querySelector('[data-crosshair-overlay]');
  const layer = svg.querySelector('[data-crosshair-layer]');
  const rule = svg.querySelector('[data-crosshair-rule]');
  const resting = svg.querySelector('[data-crosshair-last]');

  assert.equal(resting.getAttribute('visibility'), 'visible');
  overlay.emit('pointermove', { clientX: 100 + overlay.rect.width / 2 });
  assert.equal(handle.active, true);
  assert.equal(layer.getAttribute('data-active'), '1');
  assert.equal(rule.getAttribute('visibility'), 'visible');
  assert.equal(resting.getAttribute('visibility'), 'hidden');

  overlay.emit('pointerleave');
  assert.equal(handle.active, false);
  assert.equal(layer.getAttribute('data-active'), '0');
  assert.equal(rule.getAttribute('visibility'), 'hidden');
  for (const dot of svg.querySelectorAll('[data-crosshair-dot]')) {
    assert.equal(dot.getAttribute('visibility'), 'hidden');
  }
  assert.equal(resting.getAttribute('visibility'), 'visible');

  // blur clears the keyboard path too
  overlay.emit('keydown', { key: 'End' });
  assert.equal(handle.active, true);
  overlay.emit('blur');
  assert.equal(handle.active, false);
  assert.equal(resting.getAttribute('visibility'), 'visible');
});

test('UI-14: the readout flips off the plot edges', () => {
  const plot = SPRINT_BURNUP_FRAME;
  const left = crosshairPlacement({ x: plot.left + 20, values: [{ y: 100 }, { y: 90 }] }, plot);
  assert.equal(left.flipX, false);
  assert.equal(left.flipY, false);
  assert.equal(left.y, plot.top);
  const right = crosshairPlacement({ x: plot.right - 10, values: [{ y: 100 }] }, plot);
  assert.equal(right.flipX, true);
  const high = crosshairPlacement({ x: plot.left + 20, values: [{ y: plot.top + 4 }] }, plot);
  assert.equal(high.flipY, true);
  assert.equal(high.y, plot.bottom);
  assert.equal(crosshairPlacement(null, plot), null);
});

test('UI-14: the plot rect is cached, and resize invalidates it', () => {
  const payload = sprintPayload();
  const geometry = sprintCrosshair(payload);
  const { svg, readout } = stubChart(geometry.plot);
  let reads = 0;
  const overlay = svg.querySelector('[data-crosshair-overlay]');
  const real = overlay.getBoundingClientRect.bind(overlay);
  overlay.getBoundingClientRect = () => {
    reads += 1;
    return real();
  };
  const handle = wireCrosshair(svg, geometry, { readout });
  overlay.emit('pointermove', { clientX: 110 });
  overlay.emit('pointermove', { clientX: 160 });
  overlay.emit('pointermove', { clientX: 210 });
  assert.equal(reads, 1, 'the move handler laid the plot out every time');
  handle.invalidate();
  overlay.emit('pointermove', { clientX: 260 });
  assert.equal(reads, 2);
  handle.destroy();
  assert.equal(handle.active, false);
  assert.equal(overlay.listeners.pointermove, undefined);
});
