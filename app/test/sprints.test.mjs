/* The sprint lens in the UI (prd/26 P6): bands, scope, carry-over, strip.
 *
 * The canvas bands are drawn from `sprintBands`; the strip is pure markup. Both
 * are asserted without a browser, including the sprint-row window attributes
 * that make a row set the timeframe, and the out-of-scope / carry-over lists
 * that are ticket links.
 *
 * Run: node --test app/test/
 */
import test from 'node:test';
import assert from 'node:assert/strict';

import { sprintBands, sprintScopeLine, sprintStrip, atRiskMarkup, sprintWindowClass } from '../sprints.js';

function payload(overrides = {}) {
  return {
    ok: true,
    available: true,
    count: 3,
    active: 3,
    sprints: [
      {
        sprint_id: 1, object_id: 'SPRINT:DEL#1', state: 'closed', open: false,
        start: '2026-08-17T09:00:00Z', end: '2026-09-10T16:00:00Z',
        band_start: '2026-08-17T09:00:00Z', band_end: '2026-09-10T16:00:00Z',
        planned_end: '2026-09-10', days: 24.3,
        story_count: 30, current_count: 30, points: 112, done: 26,
        done_by_end: 26, done_late: 4, never_done: 0, done_share: 0.867,
        late_hours: 30, stories: ['DEL-100', 'DEL-101'],
        open_stories: 0, carried_in: [], carried_out: ['DEL-101'],
      },
      {
        sprint_id: 2, object_id: 'SPRINT:DEL#2', state: 'closed', open: false,
        start: '2026-09-11T09:00:00Z', end: '2026-10-07T16:00:00Z',
        band_start: '2026-09-11T09:00:00Z', band_end: '2026-10-07T16:00:00Z',
        planned_end: '2026-10-07', days: 26.3,
        story_count: 30, current_count: 30, points: 118, done: 27,
        done_by_end: 15, done_late: 12, never_done: 3, done_share: 0.5,
        late_hours: 448, stories: ['DEL-110', 'DEL-111'],
        open_stories: 3, carried_in: ['DEL-101'], carried_out: [],
      },
      {
        sprint_id: 3, object_id: 'SPRINT:DEL#3', state: 'active', open: true,
        start: '2026-10-08T09:00:00Z', end: null,
        band_start: '2026-10-08T09:00:00Z', band_end: '2026-11-17T02:25:45Z',
        planned_end: '2026-11-27', days: 39.7,
        story_count: 30, current_count: 30, points: 125, done: 28,
        done_by_end: 28, done_late: 0, never_done: 2, done_share: 0.933,
        late_hours: 0, stories: ['DEL-120', 'DEL-121'],
        open_stories: 2, carried_in: [], carried_out: [],
      },
    ],
    scope: {
      stories: 100, in_sprint: 90, out_of_sprint: 10,
      in_share: 0.9, out_share: 0.1,
      never_in_sprint: 10, removed_to_backlog: 0,
      unplanned: ['DEL-190', 'DEL-191'],
    },
    delivery: {
      target_share: 0.8, measured_sprints: 2, on_time_sprints: 0,
      done_by_end: 41, done_late: 16, never_done: 3, late_hours: 478,
    },
    carry_over: {
      count: 1, share: 0.01, stories: ['DEL-101'], sprints_involved: 2,
      late: 1, never: 0,
      rows: [{ key: 'DEL-101', sprints: [1, 2], status: 'late' }],
    },
    rows: [],
    note: null,
    ...overrides,
  };
}

test('a band spans its measured window in milliseconds', () => {
  const bands = sprintBands(payload());
  assert.equal(bands.length, 3);
  assert.equal(bands[0].label, 'S1');
  assert.equal(bands[0].start, Date.parse('2026-08-17T09:00:00Z'));
  assert.equal(bands[0].end, Date.parse('2026-09-10T16:00:00Z'));
  // the active sprint's band ends at the snapshot, not at its planned end
  assert.equal(bands[2].open, true);
  assert.equal(bands[2].end, Date.parse('2026-11-17T02:25:45Z'));
  assert.notEqual(bands[2].end, Date.parse('2026-11-27T23:59:59Z'));
  assert.equal(bands[2].plannedEnd, Date.parse('2026-11-27T23:59:59Z'));
});

test('a payload without sprint data yields no bands and no strip', () => {
  assert.deepEqual(sprintBands(null), []);
  assert.deepEqual(sprintBands({ available: false, sprints: [] }), []);
  assert.equal(sprintStrip(null), '');
  assert.equal(sprintStrip({ available: false }), '');
  assert.equal(sprintScopeLine({ available: false }), '');
});

test('the scope line counts in, out and carried over', () => {
  assert.equal(
    sprintScopeLine(payload()),
    '3 sprints · 90 of 100 stories in a sprint · 10 out of scope · 1 carried over · 1 finished late · active S3',
  );
});

test('the strip is one dense row per sprint with its own scope', () => {
  const html = sprintStrip(payload());
  assert.match(html, /class="sprint-strip"/);
  assert.match(html, /3 sprints · 90 of 100 stories in a sprint/);
  // every sprint is a row, and each row carries the window it sets
  assert.equal((html.match(/data-sprint-id=/g) || []).length, 3);
  assert.match(html, /data-sprint-id="1"/);
  assert.match(html, /data-sprint-start="\d+"/);
  assert.match(html, /data-sprint-end="\d+"/);
  assert.match(html, /30 stor(?:y|ies) · 112 pts/);
  assert.match(html, /26 of 30 by end/);
  assert.match(html, /4 late/);
  // the active sprint is marked, and its plan is stated separately
  assert.match(html, /sprint-row open/);
  assert.match(html, /plan 2026-11-27/);
  // prd/37: the strip states the on-time verdict of the closed sprints
  // UI-7 (2026-11-29 QA §3.7): the population is spelled out in the label now.
  assert.match(html, /0\/2 closed sprints on time/);
  assert.match(html, /title="[^"]*closed sprints clear the 3-story floor/);
});

test('the sprint lens marks the selected sprint and offers a clear', () => {
  const html = sprintStrip(payload(), { focus: 2 });
  // the selected row is a pressed toggle, not just a highlighted button
  assert.match(html, /class="sprint-row[^"]*selected"/);
  assert.match(html, /aria-pressed="true"/);
  assert.match(html, /data-sprint-focus="2"/);
  assert.match(html, /S2 lens/);
  assert.match(html, /data-sprint-clear/);
  // the other rows are not pressed
  assert.match(html, /data-sprint-id="1"[\s\S]*?aria-pressed="false"/);
});

test('a band carries the stories the lens filters the lanes to', () => {
  const bands = sprintBands(payload());
  assert.deepEqual(bands[0].stories, ['DEL-100', 'DEL-101']);
  assert.equal(bands[0].doneByEnd, 26);
  assert.equal(bands[0].doneLate, 4);
  assert.equal(bands[1].doneShare, 0.5);
});

test('carry-over is marked on the sprint and listed with links', () => {
  const html = sprintStrip(payload(), { base: 'http://x/' });
  assert.match(html, /↻ 1 out/);            // sprint 1 carried DEL-101 out
  assert.match(html, /↻ 1 in/);             // sprint 2 carried it in
  // the mark on the story lane is explained, not left as a mystery glyph
  assert.match(html, /committed but not done by the close/);
  // prd/63 V-B: the run-on is a counted summary + a table.
  assert.match(html, /<details class="sprint-carry-summary"/);
  assert.match(html, /<table class="table compact sprint-carry-table">/);
  assert.match(html, /href="http:\/\/x\/#ticket\/DEL-101"/);
  // prd/70 F-16: the path is the same labels the strip rows print
  assert.match(html, /S1 → S2/);
});

test('no carry-over means no mark and no legend', () => {
  const data = payload({
    carry_over: { count: 0, share: 0, stories: [], sprints_involved: 0, rows: [] },
    sprints: payload().sprints.map((sprint) => ({
      ...sprint, carried_in: [], carried_out: [],
    })),
  });
  const html = sprintStrip(data);
  assert.doesNotMatch(html, /↻/);
  assert.doesNotMatch(html, /marked on the story lane/);
});

test('out-of-scope stories are listed with their two reasons', () => {
  const html = sprintStrip(payload(), { base: '' });
  assert.match(html, /2 stories out of sprint scope/);
  assert.match(html, /10 never planned · 0 removed to the backlog/);
  assert.match(html, /href="#ticket\/DEL-190"/);
  assert.match(html, /href="#ticket\/DEL-191"/);
});

/* ------------------------------------------------------------------------- */
/* sprint-at-risk (prd/52)                                                    */
/* ------------------------------------------------------------------------- */
function atRisk(overrides = {}) {
  return {
    available: true,
    sprint_id: 3,
    planned_end: '2026-11-27',
    band_end: '2026-11-17T02:25:45Z',
    stories: 30,
    done_by_end: 25,
    points: 125,
    count: 3,
    points_at_risk: 15,
    basis: 'the active sprint\'s not-delivered stories, priced to the snapshot',
    rows: [
      {
        key: 'DEL-167', points: 8, reason: 'done-but-unmerged',
        who: ['CaOs', 'FrMo'], waiting_hours: 168,
        detail: { prs: [53], done_at: '2026-10-19T12:38:42Z' },
      },
      {
        key: 'DEL-176', points: 5, reason: 'stuck-on',
        who: ['FrMo'], waiting_hours: 131,
        detail: { prs: [60] },
      },
      {
        key: 'DEL-161', points: 2, reason: 'approved-unmerged',
        who: ['ErLi'], waiting_hours: 300,
        detail: {
          pr: 34, state: 'declined', approved_by: ['DaKo', 'FrMo'],
          closed_by: 'BiBi', bot_closed: true,
        },
      },
    ],
    ...overrides,
  };
}

test('at-risk names each open story, why, and who owes it', () => {
  const html = atRiskMarkup({ at_risk: atRisk() }, { base: '' });
  assert.match(html, /id="sprint-at-risk"/);
  // prd/70 F-16: the heading uses the shared sprint label
  assert.match(html, /S3 at risk/);
  assert.match(html, /3 stor(?:y|ies) · 15 pts/);
  assert.match(html, /25 of 30 delivered by the snapshot/);
  assert.match(html, /plan ends 2026-11-27/);
  // each row is a ticket link with its own reason and holder set
  assert.match(html, /data-at-risk-key="DEL-167" data-risk="done-but-unmerged"/);
  assert.match(html, /data-at-risk-key="DEL-176" data-risk="stuck-on"/);
  assert.match(html, /data-at-risk-key="DEL-161" data-risk="approved-unmerged"/);
  assert.match(html, /href="#ticket\/DEL-167"/);
  assert.match(html, /Done in Jira, PR unmerged/);
  // the stuck story names the person, not a generic queue
  assert.match(html, /stuck on FrMo/);
  assert.match(html, /data-risk-who="FrMo"/);
  // the orphan names both approvals and the bot that closed it
  assert.match(html, /approved by DaKo \+ FrMo · closed by the bot BiBi/);
  assert.match(html, /waiting|168 h/);
});

test('a delivered sprint has no at-risk section body', () => {
  assert.equal(atRiskMarkup({}), '');
  assert.equal(atRiskMarkup({ at_risk: { available: false, rows: [] } }), '');
  const html = atRiskMarkup({ at_risk: atRisk({ count: 0, points_at_risk: 0, rows: [] }) });
  assert.match(html, /Every story in the active sprint is done and its code merged/);
});

test('the at-risk table rides the sprint strip', () => {
  const html = sprintStrip(payload({ at_risk: atRisk() }), { base: 'http://x/' });
  assert.match(html, /id="sprint-at-risk"/);
  assert.match(html, /href="http:\/\/x\/#ticket\/DEL-176"/);
  assert.match(html, /stuck on FrMo/);
});

/* ------------------------------------------------------------------------- */
/* prd/88: the strip is a windowed, collapsible view with a density level.    */
/* ------------------------------------------------------------------------- */
const DAY = 86400000;
const BASE = Date.parse('2026-01-05T09:00:00Z');

/** A store of consecutive closed sprints, five days each, seven apart. */
function chain(n, { active = null, overrides = () => ({}) } = {}) {
  const sprints = Array.from({ length: n }, (_, i) => ({
    sprint_id: i + 1,
    sprint_no: i + 1,
    state: 'closed',
    open: false,
    closed: true,
    band_start: new Date(BASE + i * 7 * DAY).toISOString(),
    band_end: new Date(BASE + i * 7 * DAY + 5 * DAY).toISOString(),
    story_count: 5 + (i % 5),
    points: 10,
    done_by_end: 3,
    done_late: 1,
    never_done: 1,
    done_share: 0.6,
    adopted: 2,
    stories: [`DEMO-${i + 1}`],
    ...overrides(i),
  }));
  return {
    available: true,
    count: n,
    active,
    sprints,
    scope: { stories: n, in_sprint: n, out_of_sprint: 0, unplanned: [] },
    carry_over: { count: 0, rows: [] },
    delivery: {},
    rows: [],
  };
}

/** The window that contains every sprint of `chain(n)`. */
function fullWindow(n) {
  return { from: BASE - DAY, to: BASE + n * 7 * DAY + DAY };
}

test('prd/88 §2: a sprint outside the window is absent, one straddling stays', () => {
  const data = payload({ active: null });
  // sprint 2 (11 Sep → 7 Oct) alone; 1 ends before, 3 starts after
  const around = {
    from: Date.parse('2026-09-12T00:00:00Z'),
    to: Date.parse('2026-10-06T00:00:00Z'),
  };
  const html = sprintStrip(data, { window: around });
  assert.match(html, /data-sprint-row="2"/);
  assert.doesNotMatch(html, /data-sprint-row="1"/);
  assert.doesNotMatch(html, /data-sprint-row="3"/);
  // the window edge still says the dataset continues on both sides
  assert.match(html, /data-sprint-edge="earlier"/);
  assert.match(html, /S1<\/span> earlier/);
  assert.match(html, /data-sprint-edge="later"/);
  assert.match(html, /S3<\/span> later/);
  // a sprint that straddles an edge is inside the window
  const straddle = {
    from: Date.parse('2026-09-09T00:00:00Z'),
    to: Date.parse('2026-09-12T00:00:00Z'),
  };
  const both = sprintStrip(data, { window: straddle });
  assert.match(both, /data-sprint-row="1"/);
  assert.match(both, /data-sprint-row="2"/);
  assert.doesNotMatch(both, /data-sprint-row="3"/);
});

test('prd/88 §2: the active and the focused sprint are always present', () => {
  const data = payload();
  // the active sprint (3, 8 Oct → 17 Nov) is outside a September window
  const html = sprintStrip(data, {
    window: { from: Date.parse('2026-09-01T00:00:00Z'), to: Date.parse('2026-09-30T00:00:00Z') },
  });
  assert.match(html, /data-sprint-row="3"/);
  assert.match(html, /outside the window/);
  // the focused sprint (1) is outside an October window and still explained
  const focused = sprintStrip(data, {
    focus: 1,
    window: { from: Date.parse('2026-10-09T00:00:00Z'), to: Date.parse('2026-10-20T00:00:00Z') },
  });
  assert.match(focused, /data-sprint-row="1"/);
  assert.match(focused, /S1 lens/);
  assert.match(focused, /outside the window/);
  // both are still only one row each, never a duplicate
  assert.equal((focused.match(/data-sprint-row="1"/g) || []).length, 1);
});

test('prd/88 §6: a dateless sprint is always listed, at the window edge', () => {
  const data = payload({
    active: null,
    sprints: [
      ...payload().sprints,
      {
        sprint_id: 9, state: null, open: false, dates_known: false,
        band_start: null, band_end: null, story_count: 2,
        stories: ['DEL-900'], points: 5,
      },
    ],
  });
  const html = sprintStrip(data, {
    window: { from: Date.parse('2026-09-12T00:00:00Z'), to: Date.parse('2026-10-06T00:00:00Z') },
  });
  // the window hides sprints 1 and 3, but never the dateless 9
  assert.doesNotMatch(html, /data-sprint-row="1"/);
  assert.match(html, /data-sprint-id="9"/);
  assert.match(html, /dates unknown/);
  assert.doesNotMatch(html, /NaN/);
  assert.doesNotMatch(html, /undefined →/);
});

test('prd/88 §2: an out-of-scope sprint is dimmed with its reason, not hidden', () => {
  const data = payload({ active: null });
  const html = sprintStrip(data, {
    window: { from: Date.parse('2026-09-12T00:00:00Z'), to: Date.parse('2026-10-06T00:00:00Z') },
    scopeKeys: new Set(['DEL-999']),
  });
  assert.match(html, /data-sprint-row="2"/);
  assert.match(html, /class="sprint-row[^"]*out-of-scope/);
  assert.match(html, /out of scope/);
  // in scope: no dim mark on the row
  const inScope = sprintStrip(data, {
    window: { from: Date.parse('2026-09-12T00:00:00Z'), to: Date.parse('2026-10-06T00:00:00Z') },
    scopeKeys: new Set(['DEL-110']),
  });
  assert.doesNotMatch(inScope, /sprint-dim-reason/);
});

test('prd/88 §4: 20 windowed sprints are cards, 21 are one density strip', () => {
  const cards = sprintStrip(chain(20), { window: fullWindow(20) });
  assert.doesNotMatch(cards, /class="sprint-density"/);
  assert.equal((cards.match(/data-sprint-row=/g) || []).length, 20);

  const dense = sprintStrip(chain(21, { active: 21 }), { window: fullWindow(21) });
  assert.match(dense, /class="sprint-density"/);
  assert.equal((dense.match(/data-sprint-bar=/g) || []).length, 21);
  // at most three expanded cards: active + focus + the selected one
  assert.ok((dense.match(/data-sprint-row=/g) || []).length <= 3);
  // a bar names its sprint and the numbers the label promises
  assert.match(dense, /aria-label="S21 · 3\/\d+ done · 2 adopted"/);
  assert.match(dense, /sprint-bar warning/);
  // the density strip never re-creates the wall
  assert.doesNotMatch(dense, /data-sprint-row="1"/);
});

test('prd/88 §4: the expanded cards inside the density strip cap at three', () => {
  const data = chain(25, { active: 1 });
  const html = sprintStrip(data, { window: fullWindow(25), focus: 2 });
  const cards = html.match(/data-sprint-row=/g) || [];
  assert.ok(cards.length <= 3, `got ${cards.length} cards`);
  assert.equal((html.match(/data-sprint-bar=/g) || []).length, 25);
  assert.match(html, /data-sprint-row="1"/);
  assert.match(html, /data-sprint-row="2"/);
});

test('prd/88 §3: the strip collapses above 8 rows unless told otherwise', () => {
  const eight = sprintStrip(chain(8), { window: fullWindow(8) });
  assert.match(eight, /aria-expanded="true"/);
  assert.doesNotMatch(eight, /sprint-strip-body hidden/);
  const nine = sprintStrip(chain(9), { window: fullWindow(9) });
  assert.match(nine, /aria-expanded="false"/);
  assert.match(nine, /id="sprint-strip-body" hidden/);
  // the scope line and the header stay outside the fold
  assert.match(nine, /sprint-scope-line/);
  // an explicit choice — the preference or ?strip= — always wins
  assert.match(sprintStrip(chain(9), { window: fullWindow(9), strip: 'open' }), /aria-expanded="true"/);
  assert.match(sprintStrip(chain(2), { window: fullWindow(2), strip: 'closed' }), /aria-expanded="false"/);
  assert.match(sprintStrip(chain(2), { window: fullWindow(2), strip: true }), /aria-expanded="true"/);
});

test('prd/88 §3: the header states the windowed count and range', () => {
  const html = sprintStrip(chain(6), { window: fullWindow(6) });
  assert.match(html, /Sprints in this window · 6 · S1–S6/);
  assert.match(html, /data-strip-toggle/);
  assert.doesNotMatch(html, /<details/);
});

test('prd/88 §6: empty, dateless and empty windows never throw or print NaN', () => {
  const empty = sprintStrip({ available: true, sprints: [] });
  assert.equal(empty, '');
  const dateless = sprintStrip({
    available: true,
    active: null,
    sprints: [{ sprint_id: 7, dates_known: false, band_start: null, band_end: null, stories: [] }],
    scope: {},
    carry_over: {},
  }, { window: { from: BASE, to: BASE + DAY } });
  assert.doesNotMatch(dateless, /NaN|undefined/);
  assert.match(dateless, /data-sprint-id="7"/);
  // a window with zero intersections: both edge anchors and the active sprint
  const noHits = sprintStrip(payload(), {
    window: { from: Date.parse('2027-01-01T00:00:00Z'), to: Date.parse('2027-02-01T00:00:00Z') },
  });
  assert.match(noHits, /data-sprint-edge="earlier"/);
  assert.match(noHits, /S2<\/span> earlier/);
  assert.doesNotMatch(noHits, /data-sprint-edge="later"/);
  assert.match(noHits, /data-sprint-row="3"/);
  assert.match(noHits, /outside the window/);
  assert.doesNotMatch(noHits, /NaN|undefined/);
});

/* ---- prd/88 §4b: an outlier-length sprint is a chip, not a card ---- */
test('an outlier sprint is a compact chip and stays selectable', () => {
  const data = payload({
    sprints: [
      ...payload().sprints,
      {
        sprint_id: 9, object_id: 'SPRINT:DEL#9', state: 'closed', open: false,
        sprint_no: null, start: '2025-05-31T00:00:00Z', end: '2026-09-02T00:00:00Z',
        band_start: '2025-05-31T00:00:00Z', band_end: '2026-09-02T00:00:00Z',
        days: 458, planned_days: 458, length_outlier: true, story_count: 0,
        stories: [], done_by_end: 0, done: 0, done_share: null,
      },
    ],
  });
  const html = sprintStrip(data, { window: { from: Date.parse('2026-08-01'), to: Date.parse('2026-11-30') } });
  // it is present and named, but not a full card
  assert.match(html, /data-sprint-id="9"/);
  assert.match(html, /length outlier/);
  assert.equal(/class="sprint-row[^"]*"[^>]*data-sprint-start/.test(
    html.split('data-sprint-id="9"')[0].slice(-400)), false);
  // the header counts cards, not the chip, and its range is not stretched a year
  assert.match(html, /Sprints in this window · 3/);
  assert.match(html, /1 length outlier/);
  assert.equal(html.includes('S5800'), false);
});

test('an open outlier sprint stays a card (the sprint you are in is never demoted)', () => {
  const data = payload({
    sprints: [{
      sprint_id: 7, object_id: 'SPRINT:DEL#7', state: 'active', open: true,
      band_start: '2026-10-08T09:00:00Z', band_end: '2026-11-22T00:00:00Z',
      planned_end: '2026-11-27', days: 45, planned_days: 50, length_outlier: true,
      story_count: 30, stories: ['DEL-100'], done_by_end: 2, done: 2, done_share: 0.07,
    }],
  });
  const html = sprintStrip(data, { window: { from: Date.parse('2026-10-01'), to: Date.parse('2026-11-30') } });
  assert.match(html, /class="sprint-row[^"]* open/);
  assert.match(html, /length outlier/);
});

test('UI-18: a future sprint is not "dates unknown" — the header and the group say so', () => {
  // 2026-11-30 QA §2/§3: the strip drew 32 chips under "dates unknown" although
  // S354 started 27 Nov (after a 22 Nov snapshot) — a date the API exposes.
  assert.equal(sprintWindowClass({ dates_known: false, start: '2026-11-27T01:00:00Z' }, {
    from: Date.parse('2026-11-15T00:00:00Z'), to: Date.parse('2026-11-22T00:00:00Z'),
  }), 'future');
  assert.equal(sprintWindowClass({ dates_known: false, start: null }, {
    from: Date.parse('2026-11-15T00:00:00Z'), to: Date.parse('2026-11-22T00:00:00Z'),
  }), 'undated');
  assert.equal(sprintWindowClass({
    dates_known: true,
    band_start: '2026-11-01T00:00:00Z', band_end: '2026-11-20T00:00:00Z',
  }, { from: 0, to: Date.parse('2026-11-22T00:00:00Z') }), 'dated');

  const data = payload({
    active: null,
    sprints: [
      ...payload().sprints,
      {
        sprint_id: 354, sprint_no: 354, state: 'future', open: false, closed: false,
        date_known: false, dates_known: false,
        start: '2026-11-27T01:00:00Z', end: null,
        band_start: null, band_end: null, story_count: 0, stories: [],
      },
      {
        sprint_id: 9, state: null, open: false, dates_known: false,
        band_start: null, band_end: null, story_count: 2,
        stories: ['DEL-900'], points: 5,
      },
    ],
  });
  const html = sprintStrip(data, {
    window: { from: Date.parse('2026-09-12T00:00:00Z'), to: Date.parse('2026-10-06T00:00:00Z') },
  });
  // the header states every group it renders, and the future group is separate
  assert.match(html, /Sprints in this window · 1/);
  assert.match(html, /1 with dates unknown/);
  assert.match(html, /1 future — not windowed/);
  assert.match(html, /<span class="sprint-unknown-title muted">future — not windowed<\/span>/);
  assert.match(html, /S354 · future · starts 27 Nov/);
  // the truly undated sprint keeps the old group and label
  assert.match(html, /<span class="sprint-unknown-title muted">dates unknown<\/span>/);
  // no chip is rendered without a header group that accounts for it
  const chips = (html.match(/class="sprint-unknown-chip/g) || []).length;
  assert.equal(chips, 2);
});
