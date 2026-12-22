/* The copy contract for every Markdown table (2026-12-22, round 3).
 *
 * The delivery export learned this first: mdCell (format.js) escapes the
 * pipe-table dialect, so a value with a "|" or a line break stays one cell and
 * parses back to the same string. Every other exporter still interpolated raw
 * payload strings into pipe rows, so a repository name with a pipe added a
 * column and a two-line name split a row - silently, because the copy still
 * looked like a table. Auditing today's store found only closed-vocabulary
 * values, so the break was latent, not live; it is still one value away from
 * being a live one.
 *
 * This file drives the same hostile values through every exporter that builds a
 * pipe row, parses the produced Markdown back the way a reader's viewer does
 * (split on an unescaped pipe, undo the backslash escapes and <br>), and
 * requires:
 *
 *   - the header and every body row of a table carry the same cell count;
 *   - the table has the same number of rows the payload asked for;
 *   - the cell that carries the value holds it exactly, with its pipe and its
 *     line break still inside it.
 *
 * One string cannot round-trip and is not probed: a literal <br> in a value is
 * indistinguishable from the dialect's own break, and GFM has no escape for it
 * (the reason is stated at mdCell in format.js). A carriage return parses back
 * as a newline for the same reason - a break is a break.
 *
 * Run with: node --test app/test/
 */
import test from 'node:test';
import assert from 'node:assert/strict';

import { mdCell } from '../format.js';
import { agingMarkdown } from '../aging.js';
import { beforeAfterMarkdown } from '../intervention.js';
import { policyMarkdown } from '../policy.js';
import { epicMarkdown, ticketMarkdown } from '../ticket.js';
import { trendMarkdown } from '../trend.js';
import { verdictMarkdown } from '../verdict.js';
import { yieldMarkdown } from '../yield.js';

/* ------------------------------------------------------------------ dialect */

/** The value as the table will hold it: a CR is a break, and a break is LF. */
const held = (value) => String(value).replace(/\r\n|\r/g, '\n');

/** One row of a pipe table, with the dialect's own escapes undone. */
function parseRow(line) {
  let body = line.trim();
  if (body.startsWith('|')) body = body.slice(1);
  if (body.endsWith('|') && !body.endsWith('\\|')) body = body.slice(0, -1);
  const cells = [];
  let cell = '';
  for (let i = 0; i < body.length; i += 1) {
    const ch = body[i];
    if (ch === '\\' && (body[i + 1] === '|' || body[i + 1] === '\\')) {
      cell += body[i + 1];
      i += 1;
      continue;
    }
    if (ch === '|') { cells.push(cell); cell = ''; continue; }
    cell += ch;
  }
  cells.push(cell);
  // GFM pads a row's cells with a space on each side and trims the result.
  return cells.map((text) => text.trim().replace(/<br>/g, '\n'));
}

/** Every pipe table in a copy: a header, its delimiter (skipped) and the rows. */
function copies(markdown) {
  const groups = [];
  let group = null;
  for (const line of markdown.split('\n')) {
    if (!line.trim().startsWith('|')) { group = null; continue; }
    if (!group) { group = []; groups.push(group); }
    group.push(line.trim());
  }
  return groups.map((lines) => ({
    header: parseRow(lines[0]),
    rows: lines.slice(2).map(parseRow),
  }));
}

/** Short enough to read in a failure message, long enough to recognise. */
const show = (text) => (String(text).length > 120
  ? '"' + String(text).slice(0, 60) + '" ... "' + String(text).slice(-24)
    + '" (' + String(text).length + ' chars)'
  : JSON.stringify(text));

function same(actual, expected, message) {
  assert.ok(actual === expected,
    message + ': expected ' + show(expected) + ', parsed ' + show(actual));
}

/* --------------------------------------------------------------- the values */

const HOSTILE = [
  ['a pipe', 'a|b'],
  ['a newline', 'line1\nline2'],
  ['a carriage return', 'line1\rline2'],
  ['a backslash-pipe', 'a\\|b'],
  ['a leading =', '=1+1'],
  ['5000 characters', 'x'.repeat(5000)],
  ['an emoji', 'a\u{1F642}b'],
];

/* ------------------------------------------------------------- the payloads */

const verdictPayload = () => ({
  ok: true,
  available: true,
  as_of: '2026-11-18T00:10:44Z',
  hours_mode: 'business',
  constraint: {
    station: 'review', label: 'Approval gate', wait_label: 'review',
    removable_hours: 619.1, live_hours: 237.54, tail_hours: 381.56,
    n_completed: 87, p85_hours: 70.78, open_n: 4, clock: 'story',
    tied_with: [],
  },
  holders: {
    clock: 'story', available: true, note: '',
    people: [{ person: 'AaAa', role: 'reviewer', hours: 78 }],
    peer_range: null,
  },
  ladder: [],
  pool_note: '',
});

const yieldPayload = () => ({
  available: true, cohort: 'completed stories', n: 87, rolled: 0.086,
  basis: '', note: '', clean_joint: 8, joint_rate: 0.092, no_pr: 0,
  steps: [
    {
      id: 'refine', label: 'Refined', clean_n: 87, n: 87, rate: 1,
      available: true, signals: ['ready -> backlog'],
    },
    {
      id: 'develop', label: 'Developed', clean_n: 66, n: 87, rate: 0.759,
      available: true, signals: ['a'],
    },
  ],
});

const epicPayload = () => ({
  key: 'DEMO-56715',
  kind: 'epic',
  answer: 'DEMO-56715 is an epic - a parent grouping of 2 stories.',
  hours_mode: 'business',
  snapshot: '2026-11-22T00:14:11Z',
  epic: {
    state: 'open', story_count: 2, points: 5,
    stories: [
      { key: 'DEMO-58515', state: 'done', censored: true, points: 2, cycle_hours: 20 },
      { key: 'DEMO-58516', state: 'open', censored: true, points: 3, cycle_hours: null },
    ],
  },
  prs: [],
  pr_count: 0,
});

const ticketPayload = () => ({
  key: 'DEMO-57062',
  answer: 'DEMO-57062 took 5 d 2 h from created to done',
  hours_mode: 'business',
  snapshot: '2026-11-22T00:14:11Z',
  story: {
    points: 3, epic_key: 'DEMO-12350', assignee: 'AaAa',
    created: '2026-08-01T09:00:00Z',
  },
  segments: {
    rows: [{ label: 'In progress', available: true, hours: 3, share: 0.25, efficiency: 0.5 }],
  },
  prs: [],
  pr_count: 0,
  sprints: { memberships: [] },
  worklog: {},
  yield: { available: true, steps: [], rolled_clean: true },
});

const trendPayload = () => ({
  ok: true, metric: 'flow_efficiency', label: 'Flow efficiency', unit: 'ratio',
  higher_is_better: true, bucket: 'week',
  definition: 'active / elapsed over the PRs opened in the bucket',
  available: true,
  points: [
    { label: '5 Jan', in_progress: false, value: 0.25, n: 5 },
    { label: '12 Jan', in_progress: false, value: 0.3, n: 4 },
  ],
  summary: { min_n_basis: 'n', min_n: 1 },
  metrics: [],
  note: null,
});

const agingPayload = () => ({
  kind: 'pr', stage: 'review', active_threshold: 'self',
  thresholds: [{
    id: 'self', available: true, n: 286, p50: 60, p85: 120, p95: 200,
    source: 'self', source_label: 'calibrated',
  }],
  counts: { open: 1, over_p85: 0 }, hidden: {}, window: {},
  rows: [{
    object_id: 'PR:#11021', kind: 'pr', ticket: 'DEMO-58511', pr: '#11021',
    stage: 'review', age_hours: 130, calendar_days: 8, band: 'aging',
    live: 'live', holder: [{ person: 'AaAa' }], multiple: 1.2,
    hours_at_risk: 130, dependents: 0,
  }],
  feed: { replan: [] },
});

const policyPayload = () => ({
  ok: true,
  available: true,
  hours_mode: 'business',
  provenance: 'calibrated from 131 PRs',
  baseline: {
    ok: true,
    predicted: {
      cycle_hours: { median: 22.43, p90: 36.04 },
      flow_efficiency: { aggregate: 0.15 },
      throughput_per_day: 1.74,
      throughput_work_per_day: 12.4,
      work_unit: 'commits',
      lead_hours: { median: 22.43 },
    },
    bottleneck: { person: 'AaAa', utilisation: 0.48 },
  },
  validation: { ok: true, status: 'validated', percent_off: -9.4 },
  scenario: null,
  compare: {
    cycle_median_hours: { percent: -12.5, verdict: 'better' },
    cycle_p90_hours: { percent: -8, verdict: 'better' },
    flow_efficiency: { percent: 4, verdict: 'similar' },
    throughput_work_per_day: { percent: 6, verdict: 'better' },
    throughput_per_day: { percent: 2, verdict: 'packaging' },
    lead_hours: { percent: -11, verdict: 'better' },
    verdict: 'a shorter queue',
    within_noise: false,
  },
});

const comparePayload = () => ({
  metric: 'cycle_median', label: 'PR cycle', unit: 'hours',
  basis: 'PRs created before/after the split, created -> merged',
  before: { n: 63, p50: 24.79, p85: 32 },
  after: { n: 43, p50: 24.74, p85: 36.18 },
  diff: -0.05,
  ci: [-3.49, 3.63],
  p_value: 0.7379,
  outcome: 'no_clear_change',
  censored_before: 0,
  censored_after: 8,
  buckets_before: 8,
  buckets_after: 6,
  trials: 10000,
  annotation: null,
});

/* ------------------------------------------------------------- the exporters */

const EXPORTERS = [
  {
    name: 'verdictMarkdown',
    render: (payload) => verdictMarkdown(payload),
    table: 0,
    header: ['', ''],
    rows: 4,
    channels: [{
      name: 'the holder row',
      payload: verdictPayload,
      put: (payload, value) => { payload.holders.people[0].person = value; },
      row: 3,
      cell: 1,
      expect: (value) => 'top reviewer ' + value + ' 78 h',
    }],
  },
  {
    name: 'yieldMarkdown',
    render: (payload) => yieldMarkdown({ yield: payload }).join('\n'),
    table: 0,
    header: ['step', '%C&A', 'clean / n', 'signals'],
    rows: 2,
    channels: [
      {
        name: 'a step label',
        payload: yieldPayload,
        put: (payload, value) => { payload.steps[1].label = value; },
        row: 1,
        cell: 0,
        expect: (value) => value,
      },
      {
        name: 'a signal list',
        payload: yieldPayload,
        put: (payload, value) => { payload.steps[1].signals = ['a', value]; },
        row: 1,
        cell: 3,
        expect: (value) => 'a, ' + value,
      },
    ],
  },
  {
    name: 'epicMarkdown',
    render: (payload) => epicMarkdown(payload),
    table: 0,
    header: ['epic', 'state', 'stories', 'points'],
    rows: 1,
    channels: [
      {
        name: 'the epic state',
        payload: epicPayload,
        put: (payload, value) => { payload.epic.state = value; },
        row: 0,
        cell: 1,
        expect: (value) => value,
      },
      {
        name: 'the epic points',
        payload: epicPayload,
        put: (payload, value) => { payload.epic.points = value; },
        row: 0,
        cell: 3,
        expect: (value) => String(value),
      },
    ],
  },
  {
    name: 'epicMarkdown (the child table)',
    render: (payload) => epicMarkdown(payload),
    table: 1,
    header: ['story', 'state', 'points', 'cycle'],
    rows: 2,
    channels: [
      {
        name: 'a child key link',
        payload: epicPayload,
        put: (payload, value) => { payload.epic.stories[0].key = value; },
        row: 0,
        cell: 0,
        expect: (value, raw) => '[' + value + '](#ticket/' + encodeURIComponent(raw) + ')',
      },
      {
        name: 'a child state with its suffix',
        payload: epicPayload,
        put: (payload, value) => { payload.epic.stories[0].state = value; },
        row: 0,
        cell: 1,
        expect: (value) => value + ' \u00b7 open',
      },
      {
        name: 'a child points value',
        payload: epicPayload,
        put: (payload, value) => { payload.epic.stories[0].points = value; },
        row: 0,
        cell: 2,
        expect: (value) => String(value),
      },
    ],
  },
  {
    name: 'ticketMarkdown',
    render: (payload) => ticketMarkdown(payload),
    table: 0,
    header: ['segment', 'hours', 'share', 'active'],
    rows: 1,
    channels: [{
      name: 'the segment label',
      payload: ticketPayload,
      put: (payload, value) => { payload.segments.rows[0].label = value; },
      row: 0,
      cell: 0,
      expect: (value) => value,
    }],
  },
  {
    name: 'trendMarkdown',
    render: (payload) => trendMarkdown(payload),
    table: 0,
    header: ['bucket', 'Flow efficiency', 'n'],
    rows: 2,
    channels: [
      {
        name: 'the header cell that names the metric',
        payload: trendPayload,
        put: (payload, value) => { payload.label = value; },
        header: (value) => ['bucket', value, 'n'],
        row: 'header',
        cell: 1,
        expect: (value) => value,
      },
      {
        name: 'a bucket label',
        payload: trendPayload,
        put: (payload, value) => { payload.points[1].label = value; },
        row: 1,
        cell: 0,
        expect: (value) => value,
      },
      {
        name: 'a cohort count',
        payload: trendPayload,
        put: (payload, value) => { payload.points[1].n = value; },
        row: 1,
        cell: 2,
        expect: (value) => String(value),
      },
    ],
  },
  {
    name: 'agingMarkdown',
    render: (payload) => agingMarkdown(payload, { base: 'http://127.0.0.1:8766/' }),
    table: 0,
    header: ['band', 'kind', 'ticket / PR', 'stage', 'age', '\u00d7p85', 'holder', 'state'],
    rows: 1,
    channels: [
      {
        name: 'the kind',
        payload: agingPayload,
        put: (payload, value) => { payload.rows[0].kind = value; },
        row: 0,
        cell: 1,
        expect: (value) => value,
      },
      {
        name: 'an id with no key',
        payload: agingPayload,
        put: (payload, value) => { payload.rows[0].ticket = ''; payload.rows[0].object_id = value; },
        row: 0,
        cell: 2,
        expect: (value) => value + ' #11021',
      },
      {
        name: 'the stage',
        payload: agingPayload,
        put: (payload, value) => { payload.rows[0].stage = value; },
        row: 0,
        cell: 3,
        expect: (value) => value,
      },
      {
        name: 'the holder',
        payload: agingPayload,
        put: (payload, value) => { payload.rows[0].holder = [{ person: value }]; },
        row: 0,
        cell: 6,
        expect: (value) => value,
      },
      {
        name: 'the live state',
        payload: agingPayload,
        put: (payload, value) => { payload.rows[0].live = value; },
        row: 0,
        cell: 7,
        expect: (value) => value,
      },
    ],
  },
  {
    name: 'policyMarkdown',
    render: (payload) => policyMarkdown(payload),
    table: 0,
    header: ['metric', 'baseline', 'scenario', '\u0394', 'verdict'],
    rows: 7,
    channels: [
      {
        name: 'a verdict',
        payload: policyPayload,
        put: (payload, value) => { payload.compare.cycle_median_hours.verdict = value; },
        row: 0,
        cell: 4,
        expect: (value) => value,
      },
      {
        name: 'the work unit in a label cell',
        payload: policyPayload,
        put: (payload, value) => { payload.baseline.predicted.work_unit = value; },
        row: 3,
        cell: 0,
        expect: (value) => 'delivered work \u00b7 ' + value + ' / d',
      },
      {
        name: 'the bottleneck person',
        payload: policyPayload,
        put: (payload, value) => { payload.baseline.bottleneck.person = value; },
        row: 6,
        cell: 1,
        expect: (value) => value,
      },
    ],
  },
  {
    name: 'beforeAfterMarkdown',
    render: (payload) => beforeAfterMarkdown(payload),
    table: 0,
    header: ['', 'n', 'p50', 'p85'],
    rows: 2,
    channels: [
      {
        name: 'the before count',
        payload: comparePayload,
        put: (payload, value) => { payload.before.n = value; },
        row: 0,
        cell: 1,
        expect: (value) => String(value),
      },
      {
        name: 'the after count',
        payload: comparePayload,
        put: (payload, value) => { payload.after.n = value; },
        row: 1,
        cell: 1,
        expect: (value) => String(value),
      },
    ],
  },
];

/* ------------------------------------------------------------------ the test */

test('mdCell leaves a value with nothing to escape untouched', () => {
  // The premise every exact-output test rests on: the helper may not rewrite a
  // plain value, so escaping a cell cannot change a copy that was already right.
  const plain = [
    'DEMO-197', 'demo/widget', '1 h', '3 h', 'AaAa', 'a b',
    'x'.repeat(5000), 'a\u{1F642}b',
  ];
  for (const value of plain) {
    assert.equal(mdCell(value), value, show(value) + ' is returned unchanged');
  }
});

for (const exporter of EXPORTERS) {
  test(exporter.name + ': a hostile value cannot reshape the copied table', () => {
    for (const [valueName, value] of HOSTILE) {
      for (const channel of exporter.channels) {
        const what = valueName + ' in ' + channel.name;
        const payload = channel.payload();
        channel.put(payload, value);
        const tables = copies(exporter.render(payload));
        assert.ok(exporter.table < tables.length,
          what + ': the copy has ' + tables.length + ' table(s)');
        const table = tables[exporter.table];
        const header = channel.header
          ? channel.header(held(value))
          : exporter.header;
        assert.deepEqual(table.header, header, what + ': the header row');
        same(table.rows.length, exporter.rows, what + ': the table kept its rows');
        for (const [index, row] of table.rows.entries()) {
          assert.equal(row.length, table.header.length,
            what + ': row ' + index + ' has ' + row.length + ' cells, the header '
            + table.header.length);
        }
        const row = channel.row === 'header' ? table.header : table.rows[channel.row];
        assert.ok(row, what + ': the row carrying the value is there');
        same(row[channel.cell], channel.expect(held(value), value),
          what + ': the value stayed in cell ' + channel.cell);
      }
    }
  });
}
