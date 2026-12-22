/* prd/85: the sprint surface answers today's store and the richer one.
 *
 * Two payload fixtures drive every assertion: one shaped like the **live
 * pre-86/87 store** (no `owner_kind` on the rows, no links) and the same one
 * with those fields. The first must render with no exception, no
 * "null"/"undefined"/"NaN" in the text, the risk table's honest `assigned?`
 * header and no unassigned claim invented from the actor; the second must show
 * the real owner, additively. That is the PRD's "graceful absence" table.
 *
 * The rest pins the rules the PRD makes non-negotiable: the head counts
 * **stories** (points secondary), a sprint that ran long says so, the burn-up's
 * scope is a step per adoption at its adoption time, the Gantt carries an
 * adoption tick and a grey lead-in, the forecast refusal is printed **verbatim**
 * with no number beside it, the risk table ranks by the stated formula and puts
 * unassigned rows first, carry-over counts equal the payload's, and
 * `?view=sprint&sprint=` round-trips.
 *
 * Run: node --disable-warning=MODULE_TYPELESS_PACKAGE_JSON --test app/test/
 */
import test from 'node:test';
import assert from 'node:assert/strict';

import {
  SPRINT_GROUPS, SPRINT_UNITS, burnupCone, burnupFrame, burnupIdealAt, burnupPoints,
  burnupSeries, riskGroups, riskRows, riskScore,
  sprintBurnup, sprintCarry, sprintCommitment, sprintGantt, sprintGanttGeometry,
  sprintHead, sprintHistory, sprintMarkup, sprintRisk, sprintScopeStrip, sprintText,
} from '../sprint.js';
import { readFileSync } from 'node:fs';
import { parseRoute, serializeRoute, ROUTE_VIEWS } from '../route.js';

const readMain = () => readFileSync(new URL('../main.js', import.meta.url), 'utf8');
import { ganttTs } from '../gantt.js';

const SNAPSHOT = '2026-11-22T05:00:00Z';
const START = '2026-11-13T01:00:00Z';
const PLAN_END = '2026-11-27T16:00:00Z';

function segments(hours = {}) {
  return [
    'created_ready', 'ready_sprint', 'sprint_in_progress', 'in_progress_pr_open',
    'pr_open_first_review', 'review_rounds', 'final_approval_merge', 'merge_done',
  ].map((key) => ({ key, hours: hours[key] ?? null }));
}

function bounds(overrides = {}) {
  return {
    created: '2026-10-20T11:00:00Z', ready: '2026-10-21T09:00:00Z',
    sprint: START, started: '2026-11-14T09:00:00Z',
    pr_open: '2026-11-16T09:00:00Z', first_review: null, approval: null,
    merged: null, done: null,
    ...overrides,
  };
}

function member(overrides = {}) {
  return {
    key: 'DEMO-101', state: 'open', points: 3, actor: 'AaAa', censored: true,
    created: '2026-10-20T11:00:00Z', closed: null, cycle_hours: 500,
    cycle_benchmark: { available: false, median: 48, multiple: null, n: 900 },
    boundaries: bounds(),
    segments: segments({ created_ready: 22, sprint_in_progress: 12 }),
    current: { segment: 'pr_open_first_review', boundary: 'pr_open', since: '2026-11-16T09:00:00Z', hours: 243 },
    prs: {
      count: 1, merged: 0, open: 1, declined: 0, max_lines: 90, rounds_total: 2,
      rows: [{
        number: 53, repo: 'DEMO/widget', state: 'open',
        opened: '2026-11-16T09:00:00Z', merged: null, closed: null,
        censored: true, lines: 90, rounds: 2,
        first_review_hours: 30, cycle_hours: null,
      }],
    },
    active_sprint: true,
    links: { out: [], in: [] },
    answer: 'Still open in Jira, with PR #53 open too (right-censored).',
    answer_kind: 'partial',
    last_event: '2026-11-20T09:00:00Z',
    merged_prs: 0,
    added: '2026-11-13T02:00:00Z',
    at_start: true,
    outcome: 'never',
    in_sprint: true,
    ...overrides,
  };
}

function doneMember(overrides = {}) {
  return member({
    key: 'DEMO-102', state: 'done', points: 2, censored: false,
    closed: '2026-11-19T12:00:00Z',
    boundaries: bounds({
      done: '2026-11-19T12:00:00Z', merged: '2026-11-19T10:00:00Z',
      approval: '2026-11-19T09:00:00Z', first_review: '2026-11-18T09:00:00Z',
    }),
    current: { segment: null, boundary: 'done', since: '2026-11-19T12:00:00Z', hours: 0 },
    prs: {
      count: 1, merged: 1, open: 0, declined: 0, max_lines: 40, rounds_total: 1,
      rows: [{
        number: 51, repo: 'DEMO/widget', state: 'merged',
        opened: '2026-11-17T09:00:00Z', merged: '2026-11-19T10:00:00Z',
        closed: '2026-11-19T10:00:00Z', censored: false, lines: 40, rounds: 1,
        first_review_hours: 6, cycle_hours: 24,
      }],
    },
    answer: 'DEMO-102 took 3 d 1 h from created to done.',
    answer_kind: 'measured',
    merged_prs: 1,
    outcome: 'by_end',
    ...overrides,
  });
}

function adoptedMember(overrides = {}) {
  return member({
    key: 'DEMO-105', points: 5, added: '2026-11-18T14:30:00Z', at_start: false,
    created: '2026-11-10T11:00:00Z',
    answer: 'Still open; no human review remark on its PRs.',
    ...overrides,
  });
}

function historyRow(id, no, overrides = {}) {
  return {
    sprint_id: id, sprint_no: no, state: 'closed', open: false,
    start: `2026-0${1 + (no % 9)}-01T00:00:00Z`, band_end: `2026-0${1 + (no % 9)}-14T00:00:00Z`,
    planned_end: `2026-0${1 + (no % 9)}-15`, stories: 30, points: 40,
    done_by_end: 18, done_points: 22, committed: 25, adopted: 5, unmerged: 0,
    days: 14, planned_days: 14, length_outlier: false, dates_known: true,
    history_weeks: 40, forecast_refusal: null, selected: false,
    ...overrides,
  };
}

/** Today's live shape: no `owner_kind`, no assignee, no links. */
function payload({ modern = false, forecast = null, runningLong = false } = {}) {
  const rows = [
    member(), doneMember(),
    member({
      key: 'DEMO-103', points: 8, actor: 'BbBb',
      current: { segment: 'sprint_in_progress', boundary: 'started', since: '2026-11-14T09:00:00Z', hours: 190 },
      answer: 'Still open in Jira (right-censored).',
    }),
    member({
      key: 'DEMO-104', points: 3, actor: 'CcCc', created: '2026-11-15T09:00:00Z',
      current: { segment: 'created_ready', boundary: 'created', since: '2026-11-15T09:00:00Z', hours: 168 },
      answer: 'The store cannot say where its time went.',
    }),
    adoptedMember(),
    adoptedMember({ key: 'DEMO-106', points: 0, actor: null, added: '2026-11-21T08:00:00Z' }),
  ];
  const known = modern
    ? rows.map((row) => ({ ...row, owner_kind: row.actor ? 'assignee' : 'none', assignee: row.actor || undefined }))
    : rows;
  const recent = Array.from({ length: 12 }, (__, index) =>
    historyRow(19000 + index, 340 + index, {
      forecast_refusal: index === 3 ? 'Not enough history to forecast: 2 weeks observed, 8 needed.' : null,
    }));
  recent[recent.length - 1] = {
    ...recent[recent.length - 1],
    sprint_id: 7, sprint_no: 353, state: 'active', open: true,
    start: START, band_end: SNAPSHOT, stories: 6, points: 21,
    done_by_end: 2, committed: 4, adopted: 2, forecast_checked: true,
    forecast_available: false, forecast_refusal: 'Throughput is erratic (CV 0.87): the range would be too wide.',
  };
  const payloadForecast = forecast || {
    available: false,
    forecast: null,
    delegate: null,
    assess: {
      available: false,
      reasons: [{
        code: 'erratic',
        sentence: 'Throughput is erratic (CV 0.87): the range would be too wide.',
      }],
    },
    note: 'Throughput is erratic (CV 0.87): the range would be too wide.',
    request: { n: 6, by: '2026-11-27', target: 'sprint:7', horizon_weeks: 26 },
    throughput: { n: 260 },
    min_weeks: 8,
    backtest: false,
  };
  return {
    ok: true, kind: 'sprint', available: true, snapshot: SNAPSHOT,
    hours_mode: 'business',
    assumption: 'business hours (Mon–Fri 09:00-17:00 Europe/Tallinn)',
    tenant: 'del',
    active: 7,
    sprint: {
      sprint_id: 7, sprint_no: 353, state: 'active', open: true, closed: false,
      start: START, end: null, band_start: START, band_end: SNAPSHOT,
      planned_end: '2026-11-27', goal_class: 'other',
      days: runningLong ? 20.4 : 9.2, planned_days: 14.6,
      length_outlier: runningLong, length_note: runningLong
        ? 'planned 14.6 calendar days vs 5–6 for the other sprints' : null,
      stories: known.map((row) => row.key),
      current_stories: known.map((row) => row.key),
      committed_stories: ['DEMO-101', 'DEMO-102', 'DEMO-103', 'DEMO-104'],
      adopted_stories: ['DEMO-105', 'DEMO-106'],
      committed: 4, adopted: 2, added_after_start: 2,
      committed_points: 16, adopted_points: 5,
      points: 21, done_points: 2, done: 2, done_by_end: 2, done_late: 0,
      never_done: 4, unmerged: 0, open_stories: 4,
      story_count: 6, current_count: 6, committed_share: 0.67, done_share: 0.33,
      carried_in: ['DEMO-101'], carried_out: [],
      forecast_url: '/api/forecast?target=sprint:7',
    },
    clock: {
      day: 10, days: 15, business_days_left: 5, plan_end: PLAN_END,
      measured_days: runningLong ? 20.4 : 9.2, planned_days: 14.6,
      running_long: runningLong,
    },
    stories: known,
    at_risk: {
      // the set the head counts: every member story not delivered by the close
      available: true, count: 5, points_at_risk: 19, share: 0.83,
      rows: [
        { key: 'DEMO-101', reason: 'stuck-on', label: 'stuck on a person', who: ['AaAa'], points: 3, waiting_hours: 243, verdict: 'never' },
        { key: 'DEMO-103', reason: 'no-live-pr', label: 'no live PR', who: [], points: 8, waiting_hours: 190, verdict: 'never' },
      ],
      basis: 'every member story this sprint did not deliver',
    },
    delivery: {
      available: true, target_share: 0.8, min_stories: 3, closed_sprints: 99,
      measured_sprints: 98, on_time_sprints: 0, stories: 3562, done_by_end: 1955,
      committed: 2114, adopted: 1448, unmerged: 0, done_late: 1347,
      never_done: 260, late_hours: 2174088.57,
    },
    carry_over: {
      in: [{ key: 'DEMO-101', first_sprint: 5, first_sprint_no: 350, added: '2026-11-04T07:57:36Z' }],
      out: [{ key: 'DEMO-103', segment: 'sprint_in_progress', hours: 190, state: 'open' }],
      count_in: 1, count_out: 1,
      in_basis: 'committed to an earlier closed sprint, not done by its close',
      out_basis: 'open at the snapshot — the segment each is stuck in',
    },
    history: {
      recent,
      all: [...recent, historyRow(18000, 330)],
      count: recent.length + 1, active: 7, bars: 12,
      mark_basis: 'fewer than 8 settled weeks of throughput history at the sprint\'s start',
    },
    segment_medians: {
      pr_open_first_review: { median: 120, n: 220 },
      sprint_in_progress: { median: 80, n: 220 },
    },
    owner_kind_known: modern,
    links_known: false,
    notes: {
      owner: modern ? null
        : 'this store does not split assignee from reporter, so the owner column is the store\'s actor (assignee or reporter)',
      links: 'this store has never seen an issue link on these stories',
    },
    forecast: payloadForecast,
  };
}

/** The same payload with an available forecast (the cone path). */
function availableForecast() {
  return {
    available: true, forecast: null, delegate: null, backtest: false,
    assess: { available: true, reasons: [] },
    request: { n: 6, by: '2026-11-27', target: 'sprint:7', horizon_weeks: 26 },
    throughput: { n: 260 },
    forecast: {
      how_many: { p15: 3, p50: 4, p85: 5 },
      uncapped: { p15: 3, p50: 4, p85: 5 },
      p_reach_target: 0.31,
      p_reach_curve: [{ n: 6, p: 0.31 }],
      trials: 10000,
      seed: 1234,
      when: { p50_date: '2026-11-27', p85_date: '2026-11-27', horizon_weeks: 26, unfinished_share: 0.1 },
    },
    note: null,
  };
}

/* ------------------------------------------------------------------ head -- */

test('prd/85 §3: the head is identity; the commitment card states the day and the refusal', () => {
  // UI-20/§6.11 (2026-12-01 QA): the identity line is all that stands above the
  // burn-up — which sprint, which dates, which day.
  const head = sprintHead(payload());
  assert.match(head, /S353/);
  // the plan is the window a reader expects; the band stops at the snapshot
  assert.match(head, /13 Nov → 27 Nov/);
  assert.match(head, /day 10 of 15/);
  assert.match(head, /5 business days left/);
  assert.doesNotMatch(head, /<b>6<\/b> stories/);
  // the counts (and the prose that qualifies them) sit below the chart
  const html = sprintCommitment(payload());
  // stories are the headline; points are the secondary fact
  assert.match(html, /<b>6<\/b> stories · 21 pts/);
  assert.match(html, /<b>4<\/b> committed · <b>2<\/b> adopted \(33%\)/);
  assert.match(html, /<b>2<\/b> done \(33%\) · 19 pts open/);
  // UI-13 (2026-11-29): the card prints the total ("6 stories") once, so the
  // at-risk tile says "of 6" — the percentage still carries its n (UI-7).
  assert.match(html, /at risk <b>5<\/b> of 6 \(83%\) · 19 pts/);
  // the reason the headline is stories, in the page's own words
  assert.match(html, /points do not track time in this store \(r ≈ −0\.05\)/);
  // the refusal is the endpoint's sentence, verbatim, and carries no number
  assert.match(html, /data-forecast="refused"/);
  assert.match(html, /Throughput is erratic \(CV 0\.87\): the range would be too wide\./);
  assert.doesNotMatch(html, /P50 \d+/);
  // no broken value leaks into the text
  for (const bad of ['undefined', 'NaN', '>null<']) assert.doesNotMatch(html, new RegExp(bad));
});

test('prd/85 §3: the timeline hand-off carries the sprint lens, not a second scope', () => {
  // UI-20/§6.11: the hand-off is record prose, below the chart it complements
  const html = sprintCommitment(payload());
  assert.match(html, /data-sprint-timeline/);
  assert.match(html, /data-sprint-start="\d+"/);
  assert.match(html, /data-sprint-end="\d+"/);
  assert.match(html, /data-sprint-id="7"/);
  assert.match(html, /open the timeline scoped to this sprint/);
  // the strip's own row handler owns those attributes; the page adds no new one
  const main = readMain();
  assert.match(main, /openSprintOnTimeline/);
  assert.match(main, /scopeToSprint\(\{ id, start, end \}\)/);
});

test('prd/85 §3: a sprint that ran longer than planned says so', () => {
  const html = sprintHead(payload({ runningLong: true }));
  assert.match(html, /ran 20\.4 calendar days vs 14\.6 planned/);
  // and never an ad-hoc day string
  assert.doesNotMatch(html, /20\.4 d\b/);
});

test('prd/85 §5: an available forecast shows P50/P85 and the by-date', () => {
  const html = sprintCommitment(payload({ forecast: availableForecast() }));
  assert.match(html, /data-forecast="available"/);
  assert.match(html, /P50 4 · P85 5 of 6/);
  assert.match(html, /by 27 Nov/);
  assert.doesNotMatch(html, /erratic/);
});

/* --------------------------------------------------------------- burn-up -- */

test('prd/85 §4: the scope is a step per adoption at its adoption time', () => {
  const data = payload();
  const series = burnupSeries(data);
  // committed at the start, then one step per adopted story
  assert.equal(series.scope.length, 3);
  assert.equal(series.scope[0].value, 4);
  assert.equal(series.scope[0].step, 'committed');
  const demos = series.scope.slice(1).map((step) => step.key);
  assert.deepEqual(demos, ['DEMO-105', 'DEMO-106']);
  // the step is plotted at the membership timestamp, not at the sprint start
  assert.equal(ganttTs(series.scope[1].at), ganttTs('2026-11-18T14:30:00Z'));
  assert.equal(ganttTs(series.scope[2].at), ganttTs('2026-11-21T08:00:00Z'));
  assert.equal(series.doneTotal, 1);
  assert.equal(series.total, 6);
  // points mode weighs the same steps in points
  const points = burnupSeries(data, { unit: 'points' });
  assert.equal(points.scope[0].value, 16);
  assert.equal(points.total, 21);
});

test('prd/85 §4: the ideal is committed scope at the planned end; the cone replaces it', () => {
  const refused = sprintBurnup(payload());
  assert.match(refused, /data-cone="false"/);
  assert.doesNotMatch(refused, /burnup-cone"/);
  const available = sprintBurnup(payload({ forecast: availableForecast() }));
  assert.match(available, /data-cone="true"/);
  assert.match(available, /class="burnup-cone"/);
  assert.match(available, /P15–P85 3–5 of 6 by 27 Nov/);
  // the cone replaces the ideal line: two futures on one chart is two claims
  assert.match(refused, /class="burnup-ideal"/);
  assert.doesNotMatch(available, /class="burnup-ideal"/);
});

test('prd/85 §4: hovering a scope step names the story and the adoption time', () => {
  const html = sprintBurnup(payload());
  assert.match(html, /data-step="DEMO-105"/);
  assert.match(html, /DEMO-105 adopted 18 Nov/);
  // the now line is drawn, and the unit toggle is on stories
  assert.match(html, /class="burnup-now"/);
  assert.match(html, /data-sprint-unit="stories" aria-pressed="true"/);
  assert.match(html, /data-sprint-unit="points" aria-pressed="false"/);
});

/* ----------------------------------------------------------- scope strip -- */

test('prd/85 §3: the scope strip ticks each adopted story at its adoption date', () => {
  const html = sprintScopeStrip(payload());
  assert.match(html, /data-sprint-scope="2"/);
  assert.match(html, /data-scope-key="DEMO-105"/);
  assert.match(html, /data-scope-key="DEMO-106"/);
  // prd/89 §D5: a tick reads date · key · what happened · the scope after it
  assert.match(html, /18 Nov · DEMO-105 adopted · scope 5/);
  assert.doesNotMatch(html, /data-scope-key="DEMO-101"/);
  // a sprint with no adoption is one flat line, not an empty chart
  const data = payload();
  data.stories = data.stories.map((row) => ({ ...row, at_start: true }));
  data.sprint.adopted = 0;
  assert.match(sprintScopeStrip(data), /the scope never moved/);
});

/* ----------------------------------------------------------------- gantt -- */

test('prd/85 §7: the Gantt uses the sprint-day axis, not calendar time', () => {
  const geometry = sprintGanttGeometry(payload());
  assert.equal(geometry.axis.step, 'day');
  assert.ok(geometry.axis.ticks.length > 0);
  for (const tick of geometry.axis.ticks) assert.match(tick.label, /^day \d+$/);
  // the window is the sprint's own start → its planned end (active sprints
  // stop their *band* at the snapshot; the chart's question is the sprint)
  assert.equal(geometry.window.from, ganttTs(START));
  assert.equal(geometry.window.to, ganttTs(PLAN_END));
});

test('prd/85 §7: adopted rows carry a tick, done rows collapse to one tick', () => {
  const geometry = sprintGanttGeometry(payload());
  const byKey = new Map(geometry.rows.map((row) => [row.key, row]));
  const adopted = byKey.get('DEMO-105');
  assert.ok(adopted.adopted, 'DEMO-105 has an adoption tick');
  assert.equal(adopted.adopted.x, adopted.adopted.x);
  assert.match(adopted.adopted.title, /joined this window/);
  // at_start rows have no tick
  assert.equal(byKey.get('DEMO-101').adopted, undefined);
  // the done row is one tick by default, and its segments are not drawn
  const done = byKey.get('DEMO-102');
  assert.ok(done.doneTick);
  assert.equal(done.segments.length, 0);
  assert.match(done.doneTick.title, /done 19 Nov 2026/);
});

test('prd/85 §7: work before the sprint is a grey lead-in; after now is hatched', () => {
  const geometry = sprintGanttGeometry(payload());
  const row = geometry.rows.find((item) => item.key === 'DEMO-101');
  assert.ok(row.leadIn, 'created in October, so the row predates the sprint');
  assert.ok(row.future, 'open rows hatch the part after the snapshot');
  const markup = sprintGantt(payload());
  assert.match(markup, /class="gantt-lead-in"/);
  assert.match(markup, /class="gantt-future"/);
  assert.match(markup, /class="gantt-done-tick"/);
  // "show done" expands the done row's history
  const shown = sprintGantt(payload(), { showDone: true });
  assert.match(shown, /data-sprint-showdone="1"/);
  // a story created inside the sprint has no lead-in
  const inside = sprintGanttRowsFor(payload(), 'DEMO-104');
  assert.equal(inside.lead_in, null, 'created inside the sprint, so no lead-in');
});

/** The row shape the Gantt hands the geometry for one key. */
function sprintGanttRowsFor(data, key) {
  const geometry = sprintGanttGeometry(data, { showDone: true });
  const core = geometry.rows.find((row) => row.key === key);
  return { lead_in: core.leadIn ? 'yes' : null, key: core.key };
}

/* ------------------------------------------------------------------ risk -- */

test('prd/85 §6: the ranking formula is points × age in the current segment', () => {
  assert.equal(riskScore({ points: 3, current: { hours: 243 } }), 3 * 243);
  assert.equal(riskScore({ points: 3, current: { hours: 243 } }, false), 0);
  // an unmeasured age scores 0 rather than a negative or NaN
  assert.equal(riskScore({ points: 3, current: { hours: null } }), 0);
  assert.equal(riskScore({ points: null }), 0);
  const ranked = riskRows(payload()).sort((a, b) => b.score - a.score);
  assert.equal(ranked[0].key, 'DEMO-103', '8 pts × 190 h is the worst row');
});

test('prd/85 §6: rows with no assignee sort first, under `unassigned`', () => {
  const groups = riskGroups(payload(), { groupBy: 'owner' });
  assert.equal(groups[0].id, 'unassigned');
  assert.equal(groups[0].rows[0].key, 'DEMO-106');
  // every row names a segment and either a person or unassigned
  for (const group of groups) {
    for (const item of group.rows) {
      assert.ok(item.segmentLabel);
      assert.ok(item.owner || item.ownerId === 'unassigned');
    }
  }
});

test('prd/85 §6/§7b: a pre-86 store prints the actor with its honest label', () => {
  const html = sprintRisk(payload());
  assert.match(html, /assigned\?/);
  assert.match(html, /class="sprint-actor"[^>]*title="actor \(assignee or reporter\) — this store does not split them"/);
  assert.match(html, /AaAa/);
  assert.match(html, /unassigned/);
  assert.doesNotMatch(html, /<th class="c-who">assignee<\/th>/);
  // the modern store has the real owner and says `assignee`
  const modern = sprintRisk(payload({ modern: true }));
  assert.match(modern, /<th class="c-who">assignee<\/th>/);
  assert.doesNotMatch(modern, /class="sprint-actor"/);
});

test('prd/85 §6: the risk set is the rows the sprint did not deliver', () => {
  const data = payload();
  const rows = riskRows(data);
  // DEMO-102 was done by the close: delivered is not a chase
  assert.equal(rows.length, data.at_risk.count);
  assert.ok(!rows.some((row) => row.key === 'DEMO-102'));
  assert.match(sprintRisk(data), /what to chase · 5 of 6 member stories/);
  // a sprint that delivered everything says so instead of drawing an empty table
  const allDone = payload();
  allDone.stories = allDone.stories.map((row) => ({ ...row, outcome: 'by_end' }));
  allDone.at_risk = { ...allDone.at_risk, count: 0, rows: [] };
  assert.match(sprintRisk(allDone), /nothing to chase/);
});

test('prd/85 §6: the risk table groups by current segment and names why', () => {
  const html = sprintRisk(payload());
  assert.match(html, /data-sprint-grouped="segment"/);
  assert.match(html, /sprint-risk-group/);
  // `why` is the ticket's own first clause, not a new sentence
  assert.match(html, /Still open in Jira, with PR #53 open too \(right-censored\)/);
  assert.match(html, /data-risk-key="DEMO-101"/);
  // the grouping toggle exists for both modes
  for (const mode of SPRINT_GROUPS) assert.match(html, new RegExp(`data-sprint-group="${mode}"`));
});

/* ------------------------------------------------------------ carry-over -- */

test('prd/85 §8: carry-over counts equal the payload and name the keys', () => {
  const data = payload();
  const html = sprintCarry(data);
  assert.match(html, /carried in · 1/);
  assert.match(html, /will carry out · 1/);
  assert.match(html, /data-carry="in"[\s\S]*DEMO-101[\s\S]*from S350/);
  assert.match(html, /data-carry="out"[\s\S]*DEMO-103[\s\S]*sprint → in progress/);
  // the counts are the payload's own (the acceptance asserts equality)
  assert.equal(data.carry_over.count_in, 1);
  assert.equal(data.carry_over.count_out, 1);
});

/* --------------------------------------------------------------- history -- */

test('prd/85 §9: the history strip has 12 bars, a refusal mark and a rail', () => {
  const html = sprintHistory(payload());
  assert.match(html, /data-sprint-history="13"/);
  assert.equal((html.match(/data-sprint-open=/g) || []).length >= 12, true);
  // the selected sprint is marked, and the refusal sentence is the title
  assert.match(html, /class="sprint-hist-bar[^"]*selected/);
  assert.match(html, /Throughput is erratic \(CV 0\.87\)/);
  assert.match(html, /sprint-hist-mark/);
  // the rail lists every sprint and has a number search
  assert.match(html, /every sprint \(13\)/);
  assert.match(html, /data-sprint-search="1"/);
  assert.match(html, /data-sprint-open="18000"/);
});

/* ------------------------------------------------------------ text list -- */

test('prd/85 §12: the text alternative lists every row as a sentence', () => {
  const text = sprintText(payload());
  const rows = payload().stories;
  for (const row of rows) assert.match(text, new RegExp(row.key));
  assert.match(text, /forecast: Throughput is erratic/);
  assert.match(text, /unit: stories/);
  // the same text backs the details block and the copy button
  const html = sprintMarkup(payload());
  assert.match(html, /<details class="sprint-text"/);
  assert.match(html, /data-sprint-text="6"/);
});

/* ---------------------------------------------------------------- page --- */

test('prd/85: the page renders both store shapes with no broken value', () => {
  for (const modern of [false, true]) {
    const html = sprintMarkup(payload({ modern }), { base: '?tenant=del' });
    assert.ok(html.length > 4000);
    for (const bad of ['undefined', 'NaN', '>null<', 'null pts']) {
      assert.doesNotMatch(html, new RegExp(bad), `${bad} leaked in the ${modern ? 'modern' : 'pre-86'} page`);
    }
    // every section is present, in the PRD's order
    const order = ['sprint-head', 'sprint-burnup', 'sprint-scope', 'sprint-gantt-block',
      'sprint-risk', 'sprint-carry-block', 'sprint-history', 'sprint-text'];
    let at = -1;
    for (const marker of order) {
      const found = html.indexOf(marker);
      assert.ok(found > at, `${marker} is out of order`);
      at = found;
    }
  }
});

test('prd/85: a dateless sprint renders its numbers and one honest note', () => {
  const data = payload();
  data.sprint.start = null;
  data.sprint.band_end = null;
  data.sprint.dates_known = false;
  data.clock = { day: null, days: null, business_days_left: null, plan_end: null, running_long: false };
  const html = sprintMarkup(data);
  assert.match(html, /dates unknown/);
  assert.match(html, /no axis to burn up against/);
  for (const bad of ['NaN', 'undefined']) assert.doesNotMatch(html, new RegExp(bad));
});

/* ----------------------------------------------------------------- route -- */

test('prd/85: ?view=sprint&sprint=<id> round-trips, and a bare view is a place', () => {
  assert.ok(ROUTE_VIEWS.includes('sprint'));
  const href = serializeRoute({ tenant: 'del', view: 'sprint', sprint: 18568 });
  assert.equal(href, '?tenant=del&view=sprint&sprint=18568');
  const parsed = parseRoute(href, '');
  assert.equal(parsed.view, 'sprint');
  assert.equal(parsed.sprint, 18568);
  // no id: the page opens the sprint in flight
  assert.equal(parseRoute('?view=sprint', '').view, 'sprint');
  assert.equal(parseRoute('?view=sprint', '').sprint, null);
  // an id that is not a number is no opinion, never trusted
  assert.equal(parseRoute('?view=sprint&sprint=two', '').sprint, null);
  // the shape has no extra key: prd/85 reuses the lens' own `sprint` parameter
  assert.deepEqual(Object.keys(parseRoute('', '')).sort(), [
    'bucket', 'epic', 'from', 'metric', 'policy', 'scope', 'sprint', 'strip',
    'tab', 'tenant', 'theme', 'ticket', 'timeframe', 'titles', 'to', 'view',
  ]);
});

/* ------------------------------------------------------------- constants -- */

test('prd/85: the unit and grouping vocabularies are closed', () => {
  assert.deepEqual(SPRINT_UNITS, ['stories', 'points']);
  assert.deepEqual(SPRINT_GROUPS, ['segment', 'owner']);
});

/* ------------------------------------------- the chart's numbers and its order */

test('no cone is drawn for a forecast the store refused', () => {
  // The payload says `available: false` *and still carries numbers* - the
  // shape a refusal has when the assess block measured something. The flag is
  // then the only thing between a refusal and three plotted percentiles.
  const refused = { ...availableForecast(), available: false };
  const payloadRefused = payload({ forecast: refused });
  assert.equal(burnupCone(payloadRefused, burnupSeries(payloadRefused)), null);
  // the same numbers with `available: true` do draw it (the guard, not the
  // payload, is what the assertion above rests on)
  const payloadLive = payload({ forecast: availableForecast() });
  assert.ok(burnupCone(payloadLive, burnupSeries(payloadLive)), 'the cone path works');
});

test('no cone is drawn when the store delegates the target', () => {
  const delegated = { ...availableForecast(), delegate: { reason: 'a 3-item set is a risk question' } };
  const payloadDelegated = payload({ forecast: delegated });
  assert.equal(burnupCone(payloadDelegated, burnupSeries(payloadDelegated)), null);
});

test('the burn-up frame is scaled to the whole scope, adoptions included', () => {
  const series = burnupSeries(payload());
  const frame = burnupFrame(series);
  // `total` is the scope after every adoption; `committedTotal` is only the
  // plan at day 1, so scaling to it would clip the adopted points off the top.
  assert.ok(series.total > series.committedTotal, 'the fixture adopted work');
  assert.equal(frame.max, series.total);
});

test('the ideal line rounds to the nearest whole story', () => {
  const series = {
    start: Date.parse('2026-11-13T00:00:00Z'),
    end: Date.parse('2026-11-23T00:00:00Z'),
    committedTotal: 43,
  };
  // halfway through 43 stories is 21.5: the readout says 22, not 21
  const middle = series.start + (series.end - series.start) / 2;
  assert.equal(burnupIdealAt(series, middle), 22);
  assert.equal(burnupIdealAt(series, series.start), 0);
  assert.equal(burnupIdealAt(series, series.end), 43);
});

test('a story done in the same second as an adoption plots after it', () => {
  const series = {
    start: Date.parse('2026-11-13T00:00:00Z'),
    end: Date.parse('2026-11-27T00:00:00Z'),
    total: 10, committedTotal: 8, unit: 'stories',
    scope: [
      { at: Date.parse('2026-11-13T00:00:00Z'), value: 8, key: null },
      { at: Date.parse('2026-11-18T09:00:00Z'), value: 10, key: 'DEMO-105' },
    ],
    done: [
      { at: Date.parse('2026-11-13T00:00:00Z'), value: 0, key: null },
      { at: Date.parse('2026-11-18T09:00:00Z'), value: 1, key: 'DEMO-102' },
    ],
  };
  const points = burnupPoints(series);
  const same = points.filter((point) => point.at === Date.parse('2026-11-18T09:00:00Z'));
  assert.equal(same.length, 2);
  assert.equal(same[0].scope, 10, 'the scope step is read first');
  assert.equal(same[1].done, 1, 'then the story that landed');
});

test('unassigned risk rows sort first inside their group', () => {
  const live = payload({ modern: true });
  const groups = riskGroups(live, { groupBy: 'owner' });
  const unassigned = groups.find((group) => group.id === 'unassigned');
  assert.ok(unassigned, 'the fixture has an unowned row');
  assert.equal(groups[0].id, 'unassigned', 'nobody to chase is the first group');

  // ... and *inside* a segment group that mixes owned and unowned rows, the
  // unowned row is still first: "nobody to chase" is a different action from
  // "chase X", so it must not be buried behind an owner.
  const segments = riskGroups(live, { groupBy: 'segment' });
  let mixed = 0;
  for (const group of segments) {
    const owners = group.rows.map((row) => (row.owner ? 1 : 0));
    if (!owners.includes(1) || !owners.includes(0)) continue;
    mixed += 1;
    assert.equal(owners[0], 0,
                 `group ${group.id} starts with its unowned row`);
    assert.equal(owners.slice(1).every((owned) => owned === 1), true,
                 `group ${group.id} keeps the unowned rows together at the top`);
  }
  assert.ok(mixed > 0, 'the fixture has a segment with both kinds of row');
  assert.ok(riskRows(live).length > 0);
});

/* QA 2026-12-22: an absent state is not "closed". */

test('a sprint payload with no state renders unknown, never closed', () => {
  // The header's one claim about whether the work is over was invented from an
  // absent field: `sprint.state || (sprint.open ? 'active' : 'closed')` made a
  // payload with no state read as finished.
  const bare = payload();
  delete bare.sprint.state;
  delete bare.sprint.open;
  delete bare.sprint.closed;
  const head = sprintHead(bare);
  assert.match(head, /· unknown ·|unknown/);
  assert.doesNotMatch(head, /closed/);
  assert.doesNotMatch(sprintText(bare), /· closed ·/);

  // the store's own boolean still decides when it is present
  assert.match(sprintHead({ ...payload(), sprint: { ...bare.sprint, open: true } }), /active/);
  assert.match(sprintHead({ ...payload(), sprint: { ...bare.sprint, state: 'closed' } }), /closed/);
});
