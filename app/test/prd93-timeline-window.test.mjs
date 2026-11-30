/* prd/93 — the timeline draws the window, and only the window.
 *
 * Two defects measured on the live page: at `tf=4w` the PR and story lanes
 * were every object in the store (2,574 / 4,350 lanes) although 119 PRs
 * overlapped the window; and a pointer sweep showed the sprint band card at 5
 * of 6 positions because the band hit test covered the whole stripe.
 *
 * `laneWindow()` and `hitTest()` are pure, so both rules are tested without a
 * canvas; the integration cases drive `Timeline.laneRows()` and the band hit
 * box with a stub canvas.
 *
 * Run: node --disable-warning=MODULE_TYPELESS_PACKAGE_JSON --test app/test/
 */
import test from 'node:test';
import assert from 'node:assert/strict';

import { Timeline, hitTest, laneHiddenNote, laneWindow, timelineMarksText } from '../timeline.js';

const DAY = 86_400_000;
const T0 = Date.parse('2026-09-01T09:00:00Z');
const at = (days) => T0 + days * DAY;

/* ---- a stub canvas + scroll container (no browser needed) --------------- */

function stubContext() {
  const ctx = {
    calls: 0,
    setTransform() {}, clearRect() {}, fillRect() { ctx.calls += 1; },
    beginPath() {}, moveTo() {}, lineTo() {}, stroke() {}, fill() {},
    fillText() {}, save() {}, restore() {}, setLineDash() {}, arc() {},
    closePath() {}, rect() {}, clip() {},
    measureText: (t) => ({ width: String(t).length * 6.6 }),
  };
  return ctx;
}

function stubTimeline({ width = 1600, height = 900 } = {}) {
  const ctx = stubContext();
  const canvas = {
    width: 0,
    height: 0,
    style: {},
    getContext: () => ctx,
    addEventListener() {},
    setAttribute() {},
    classList: { add() {}, remove() {} },
    parentElement: { clientWidth: width, clientHeight: height, addEventListener() {} },
  };
  const scroller = { clientHeight: height, scrollTop: 0, addEventListener() {} };
  const spacer = { style: {} };
  globalThis.ResizeObserver = class { observe() {} disconnect() {} };
  globalThis.requestAnimationFrame = () => 1;
  globalThis.window = { devicePixelRatio: 1, addEventListener() {}, innerWidth: width };
  const timeline = new Timeline({ canvas, tip: { hidden: true }, scroller, spacer });
  return { timeline, canvas, ctx };
}

/* ---- fixtures ----------------------------------------------------------- */

function pr(number, created, closed, ticket = `DEMO-${number}`) {
  return {
    id: `PR:DEMO/widget#${number}`,
    object_id: `PR:DEMO/widget#${number}`,
    object_type: 'PR',
    repo: 'DEMO/widget',
    pr_id: number,
    number,
    created,
    closed,
    state: closed == null ? 'open' : 'merged',
    ticket,
    keys: [ticket],
    events: [],
  };
}

function event(prNumber, t, activity = 'pr_pushed', objects = []) {
  return {
    key: `e${prNumber}-${t}`,
    ts: new Date(t).toISOString(),
    t,
    activity,
    actor: 'AaAa',
    repo: 'DEMO/widget',
    pr_id: prNumber,
    objects,
    attributes: {},
  };
}

function objectsOf(prs) {
  return prs.map((row) => ({
    object_id: row.object_id,
    object_type: 'PR',
    repo: row.repo,
    pr_id: row.number,
    ticket_keys: row.keys,
    created_at: new Date(row.created).toISOString(),
    closed_at: row.closed == null ? null : new Date(row.closed).toISOString(),
    state: row.state,
    actor: 'AaAa',
  }));
}

/* --------------------------------------------------------------- laneWindow */

test('prd/93: a PR lane is in when its bar overlaps the window', () => {
  const prs = [
    pr(1, at(-10), at(-5)),   // September, wholly before the window
    pr(2, at(0), at(3)),      // straddles the window start
    pr(3, at(2), at(4)),      // wholly inside
    pr(4, at(3.5), null),     // opens inside, right-censored at the snapshot
    pr(5, at(30), null),      // after the window
  ];
  const window = { start: at(1), end: at(4) };
  const { lanes, hidden } = laneWindow({ lanes: prs, mode: 'object', window, now: at(31) });
  assert.deepEqual(lanes.map((row) => row.number), [2, 3, 4]);
  assert.equal(hidden, 2);

  // a bar that closed exactly on the window start still overlaps it
  const edge = laneWindow({
    lanes: [pr(6, at(-3), at(1))], mode: 'object', window, now: at(31),
  });
  assert.equal(edge.lanes.length, 1);
});

test('prd/93: an event in the window keeps a PR lane even without overlap', () => {
  // a synthetic row whose bar does not overlap but whose log does: the OR rule
  const odd = { ...pr(7, at(20), at(40)), events: [event(7, at(2))] };
  const { lanes } = laneWindow({
    lanes: [odd], mode: 'object', window: { start: at(1), end: at(4) }, now: at(41),
  });
  assert.equal(lanes.length, 1);
});

test('prd/93: a story lane needs its own event or an overlapping PR', () => {
  const stories = [
    { story: 'DEMO-A', events: [], prs: [pr(1, at(-10), at(-5))] },
    { story: 'DEMO-B', events: [event(null, at(2), 'status_change', ['STORY:DEMO-B'])], prs: [] },
    { story: 'DEMO-C', events: [], prs: [pr(2, at(0), at(3))] },
    { story: 'DEMO-D', events: [], prs: [] },
  ];
  const window = { start: at(1), end: at(4) };
  const { lanes, hidden } = laneWindow({
    lanes: stories, mode: 'story', window, now: at(31),
  });
  assert.deepEqual(lanes.map((row) => row.story), ['DEMO-B', 'DEMO-C']);
  assert.equal(hidden, 2);
});

test('prd/93: a bare story key is answered by the flat log and PR list', () => {
  const prs = [pr(1, at(0), at(3), 'DEMO-A'), pr(2, at(30), null, 'DEMO-Z')];
  const events = [event(null, at(2), 'status_change', ['STORY:DEMO-B'])];
  const { lanes } = laneWindow({
    lanes: ['DEMO-A', 'DEMO-B', 'DEMO-C'],
    mode: 'story',
    window: { start: at(1), end: at(4) },
    events,
    prs,
    now: at(31),
  });
  assert.deepEqual(lanes, ['DEMO-A', 'DEMO-B']);
});

test('prd/93: no window (or an empty one) still answers honestly', () => {
  const prs = [pr(1, at(-10), at(-5)), pr(2, at(30), null)];
  assert.deepEqual(
    laneWindow({ lanes: prs, mode: 'object', window: null }).lanes.map((row) => row.number),
    [1, 2],
  );
  assert.equal(laneWindow({ lanes: prs, mode: 'object', window: null }).hidden, 0);
  // `tf=All` is the whole domain — every lane still shows
  const all = laneWindow({ lanes: prs, mode: 'object', window: { start: at(-100), end: at(100) }, now: at(31) });
  assert.equal(all.lanes.length, 2);
  assert.equal(all.hidden, 0);

  const empty = laneWindow({
    lanes: prs, mode: 'object', window: { start: at(10), end: at(20) }, now: at(31),
  });
  assert.deepEqual(empty.lanes, []);
  assert.equal(empty.hidden, 2);
});

test('prd/93: the hidden sentence names PRs or stories, silent at zero', () => {
  assert.equal(laneHiddenNote('object', 2), '2 PRs with no activity in this window hidden');
  assert.equal(laneHiddenNote('object', 1), '1 PR with no activity in this window hidden');
  assert.equal(laneHiddenNote('story', 3), '3 stories with no activity in this window hidden');
  assert.equal(laneHiddenNote('story', 1), '1 story with no activity in this window hidden');
  assert.equal(laneHiddenNote('object', 0), '');
  assert.equal(laneHiddenNote('queue', 4), '');
});

test('prd/93: the text twin draws the same windowed PR set as the canvas', () => {
  const prs = [
    pr(1, at(-10), at(-5)),
    pr(2, at(0), at(3)),
    pr(3, at(30), null),
  ];
  const window = { start: at(1), end: at(4) };
  const { lanes } = laneWindow({ lanes: prs, mode: 'object', window, now: at(31) });
  const { bars } = timelineMarksText({ prs, view: window, now: at(31) });
  assert.equal(bars, lanes.length);
  assert.equal(bars, 1);
});

/* ------------------------------------------------------------- integration */

test('prd/93: the object lane list is the windowed set, with the hidden count', () => {
  const prs = [pr(1, at(-10), at(-5)), pr(2, at(0), at(3)), pr(3, at(30), null)];
  const { timeline } = stubTimeline();
  timeline.setData([], objectsOf(prs), {
    as_of: new Date(at(40)).toISOString(),
  });
  timeline.dim = 'object';
  timeline.view = { start: at(1), end: at(4) };
  assert.deepEqual(timeline.laneRows().map((row) => row.pr.number), [2]);
  assert.equal(timeline.hiddenLanes(), 2);
  assert.equal(timeline.hiddenNote(), '2 PRs with no activity in this window hidden');

  // the window is part of the cache key: a pan rebuilds the list
  timeline.view = { start: at(-20), end: at(-1) };
  assert.deepEqual(timeline.laneRows().map((row) => row.pr.number), [1]);
  assert.equal(timeline.hiddenLanes(), 2);

  // tf=All: the whole domain, nothing hidden
  timeline.view = { start: at(-100), end: at(100) };
  assert.equal(timeline.laneRows().length, 3);
  assert.equal(timeline.hiddenLanes(), 0);
});

test('prd/93: the story lane list is carried by events or overlapping PRs', () => {
  const prs = [pr(1, at(-10), at(-5), 'DEMO-A'), pr(2, at(0), at(3), 'DEMO-C')];
  const events = [event(null, at(2), 'status_change', ['STORY:DEMO-B'])];
  const objects = objectsOf(prs).concat([
    { object_id: 'STORY:DEMO-B', object_type: 'STORY', ticket_keys: ['DEMO-B'], attributes: {} },
  ]);
  const { timeline } = stubTimeline();
  timeline.setData(events, objects, { as_of: new Date(at(40)).toISOString() });
  timeline.dim = 'story';
  // a wide zoom (no PR nesting) keeps the story rows only
  timeline.view = { start: at(1), end: at(4) };
  const rows = timeline.laneRows().filter((row) => row.kind === 'story');
  assert.deepEqual(rows.map((row) => row.story).sort(), ['DEMO-B', 'DEMO-C']);
  assert.equal(timeline.hiddenLanes(), 1, 'DEMO-A is outside the window');
  assert.equal(timeline.hiddenNote(), '1 story with no activity in this window hidden');
});

/* ----------------------------------------------------------------- hitTest */

test('prd/93: a lane mark beats the band, and the band only answers in its header', () => {
  const hits = [
    { kind: 'sprint', x0: 0, x1: 100, y0: 10, y1: 22, sprint: { id: 1 } },
    { kind: 'bar', x0: 20, x1: 30, y0: 30, y1: 40, pr: { number: 2 } },
  ];
  assert.equal(hitTest(25, 35, { hits }).kind, 'bar');
  assert.equal(hitTest(25, 15, { hits }).kind, 'sprint');
  // the plot body under the band's x-range is empty: no sprint card
  assert.equal(hitTest(25, 50, { hits }), null);
  assert.equal(hitTest(25, 26, { hits }), null);
  // outside the band's x-range the header is empty too
  assert.equal(hitTest(150, 15, { hits }), null);
});

test('prd/93: the priority does not depend on draw order', () => {
  const hits = [
    { kind: 'bar', x0: 20, x1: 30, y0: 10, y1: 22, pr: { number: 2 } },
    { kind: 'sprint', x0: 0, x1: 100, y0: 10, y1: 22, sprint: { id: 1 } },
  ];
  assert.equal(hitTest(25, 15, { hits }).kind, 'bar');
});

test('prd/93: event markers are circles, dead hits are skipped, empty is null', () => {
  const hits = [
    { kind: 'event', x: 50, y: 50, r: 5, event: { key: 'e' } },
    { kind: 'bar', x0: 0, x1: 10, y0: 0, y1: 10, pr: {}, dead: true },
  ];
  assert.equal(hitTest(52, 52, { hits }).kind, 'event');
  assert.equal(hitTest(50, 60, { hits }), null);
  assert.equal(hitTest(5, 5, { hits }), null);
  assert.equal(hitTest(5, 5, { hits: [] }), null);
});

test('prd/93: the band hit box is the header strip, not the plot height', () => {
  const { timeline, ctx } = stubTimeline();
  timeline.setData([], objectsOf([pr(1, at(0), at(3))]), {
    as_of: new Date(at(40)).toISOString(),
  });
  timeline.setSprints({
    available: true,
    sprints: [{
      sprint_id: 352, name: 'Sprint 352', state: 'closed',
      band_start: new Date(at(-2)).toISOString(), band_end: new Date(at(5)).toISOString(),
      story_count: 1, points: 2,
    }],
    rows: [],
  });
  timeline.view = { start: at(-3), end: at(6) };
  const g = timeline.layout();
  timeline.hits = [];
  timeline.drawSprintBands(ctx, g);
  const band = timeline.hits.find((hit) => hit.kind === 'sprint');
  assert.ok(band, 'no band hit');
  assert.equal(band.y1 - band.y0, g.headerH, 'the band hit box is one header row');
  assert.equal(band.y0, g.axisH + g.histH);
  assert.ok(band.y1 <= g.laneTop);
});
