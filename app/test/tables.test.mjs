/* Markup-level tests for the ticket-labelled surfaces (QA round 2, B2/B19).
 *
 * `tables.js` returns strings, so the delivery table, detail panel and impact
 * sentence can be asserted without a browser. Run: node --test app/test/
 */
import test from 'node:test';
import assert from 'node:assert/strict';

import { annotateRow, epicKeySet } from '../tickets.js';
import {
  deliveryTable, detailMarkup, entityMarkdown, impactSentence, matchesScope,
  overviewCounts, reviewStateLine, rowState, rowStateText, tabCounts, tabRows, weekLabel,
} from '../tables.js';

function openRow(overrides = {}) {
  return annotateRow({
    object_id: 'PR:DEL/delivery-web#52',
    repo_short: 'delivery-web',
    number: 52,
    tickets: ['DEL-1', 'DEL-197'],
    author: 'AlNg',
    state: 'open',
    ball: 'review',
    ball_label: 'review',
    phase: 'review',
    kind: 'pr_approved',
    waiting_since: '2026-11-13T12:07:00Z',
    waiting_hours: 2.9,
    age_hours: 16.4,
    blocked: false,
    dependents: 1,
    impact_hours: 2.9,
    commits: 2,
    ...overrides,
  }, epicKeySet([['DEL-1', 'DEL-197'], ['DEL-1', 'DEL-167'], ['DEL-1', 'DEL-176'], ['DEL-1', 'DEL-198']]));
}

test('the impact sentence names the PR key and agrees in number', () => {
  const one = impactSentence(openRow({ dependents: 1 }));
  assert.match(one, /1 other open PR shares ticket DEL-197/);
  const two = impactSentence(openRow({ dependents: 2, impact_hours: 5.8 }));
  assert.match(two, /2 other open PRs share ticket DEL-197/);
  const none = impactSentence(openRow({ dependents: 0, impact_hours: 0 }));
  assert.match(none, /no other open PR shares ticket DEL-197/);
});

test('the delivery table shows the story key, never the epic key', () => {
  const html = deliveryTable({ rows: [openRow()] }, 'all');
  assert.match(html, />DEL-197</);
  assert.doesNotMatch(html, />DEL-1</);
  assert.match(html, /#52/);
});

test('the detail panel and markdown name the story key and keep the epic separate', () => {
  const row = openRow();
  const detail = detailMarkup({
    row,
    facts: [['ticket', 'DEL-197'], ['epic', 'DEL-1']],
    children: ['DEL-197', 'DEL-1'],
  });
  assert.match(detail, /DEL-197 #52 delivery-web<\/a>/);
  assert.match(detail, /data-ticket="DEL-197"/);
  assert.match(detail, /DEL-1/); // epic fact / related chip, never the name
  const markdown = entityMarkdown({ row });
  assert.match(markdown, /## \[DEL-197\]\(#ticket\/DEL-197\) #52 delivery-web/);
  assert.match(markdown, /- epic: DEL-1/);
});

/* prd/41 B3: one waiting-week threshold (40 business hours) everywhere. */
test('the oldest tab and the week label read the payload threshold', async () => {
  const { tabRows, weekLabel, reviewStateLine, waitingLabel } = await import('../tables.js');
  const data = {
    counts: { open: 5, oldest_waiting: 3, waiting_over_week: 3,
      waiting_week_hours: 40, waiting_week_days: 5 },
    rows: [
      openRow({ object_id: 'PR:a#1', number: 1, waiting_hours: 168 }),
      openRow({ object_id: 'PR:a#2', number: 2, waiting_hours: 152 }),
      openRow({ object_id: 'PR:a#3', number: 3, waiting_hours: 132 }),
      openRow({ object_id: 'PR:a#4', number: 4, waiting_hours: 20 }),
      openRow({ object_id: 'PR:a#5', number: 5, waiting_hours: 16 }),
    ],
  };
  assert.equal(weekLabel(data), '5 d = 40 h');
  assert.deepEqual(tabRows(data, 'oldest').map((row) => row.number), [1, 2, 3]);
  // a row just past the 40 h week is "waiting 1w+", never at 168 h
  const justOver = openRow({ waiting_hours: 41 });
  assert.equal(tabRows({ rows: [justOver], counts: data.counts }, 'oldest').length, 1);
});

/* prd/41 B6: #53 is 0/2 approved, and both reviewers owe a verdict. */
test('the state line says 0/2 approved and names every pending reviewer', async () => {
  const { reviewStateLine, waitingLabel } = await import('../tables.js');
  const row = openRow({
    ball: 'review', ball_label: 'review', waiting_on: ['CaOs', 'FrMo'],
    reviewers_total: 2, reviewers_pending: 2, reviewers_approved: 0,
  });
  assert.equal(reviewStateLine(row), '0/2 approved · 2/2 reviewers pending');
  assert.equal(waitingLabel(row), 'CaOs + FrMo');
  // a single named holder keeps its name
  assert.equal(waitingLabel(openRow({ ball_label: 'FrMo', waiting_on: ['FrMo'] })), 'FrMo');
  // prd/63 D: the author-debt row names the same holder set as "who owes" —
  // DEL-183 #66 reads "BoFe + FrMo" on both surfaces, never "author".
  assert.equal(waitingLabel(openRow({ ball: 'author', ball_label: 'author',
    waiting_on: ['BoFe', 'FrMo'] })), 'BoFe + FrMo');
});

/* ------------------------------------------------------------ status pill */

test('the status pill says what the row is waiting on, in one branch order', () => {
  // `rowState` renders the first column of the Delivery table and the Overview
  // card. Its branch order is the whole answer: a blocked row must never reach
  // the "ready to merge" branch, and a week-old row must be flagged before its
  // phase is described.
  const cases = [
    [{ ball: 'ready' }, /class="pill healthy"/, /ready to merge/],
    [{ blocked: true, ball: 'review', kind: 'pr_needs_work' }, /class="pill blocked"/, /blocked/],
    [{ waiting_hours: 41 }, /class="pill waiting"/, /waiting 1w\+/],
    [{ phase: 'review', waiting_hours: 2 }, /class="pill neutral"/, /in review/],
    [{ phase: 'active', waiting_hours: 2 }, /class="pill neutral"/, /in progress/],
    [{ phase: 'waiting', waiting_hours: 2 }, /class="pill neutral"/, /waiting/],
  ];
  for (const [row, klass, text] of cases) {
    const html = rowState(openRow(row));
    assert.match(html, klass, JSON.stringify(row));
    assert.match(html, text, JSON.stringify(row));
  }

  // `ready` is the server's own verdict and outranks the flag, exactly as
  // `rowStateText` orders it: a ready ball is a merge click, blocked or not.
  const ready = rowState(openRow({ ball: 'ready', blocked: true }));
  assert.match(ready, /class="pill healthy"/);

  // and waiting a week outranks the phase it is waiting in
  const week = rowState(openRow({ waiting_hours: 200, phase: 'review' }));
  assert.match(week, /class="pill waiting"/);
  assert.doesNotMatch(week, /in review/);
});

test('the text state calls a working week 40 hours, not a day', () => {
  // concepts.md §1: a working week is 5 d = 40 business hours. A 39-hour wait
  // is still "in review"; one hour later it is "waiting 1w+".
  assert.equal(rowStateText(openRow({ phase: 'review', waiting_hours: 39 })), 'in review');
  assert.equal(rowStateText(openRow({ phase: 'review', waiting_hours: 40 })), 'waiting 1w+');
  assert.equal(rowStateText(openRow({ phase: 'review', waiting_hours: 41 })), 'waiting 1w+');
});

test('a blocked row never renders the green ready pill in the table', () => {
  const html = deliveryTable({
    rows: [openRow({ blocked: true, ball: 'review', waiting_hours: 3 })],
    counts: { blocked: 1, oldest_waiting: 0, all: 1, waiting_week_hours: 40 },
  }, 'blocked');
  assert.match(html, /class="pill blocked"/);
  assert.doesNotMatch(html, /ready to merge/);
});

/* ------------------------------------------------------- the exact threshold */

test('a row waiting exactly one working week is past it', () => {
  // 40 business hours IS the week (concepts.md §1), so `>= week` belongs in
  // both the tab and the tile; `>` hides the very row the tab is for.
  const exactly = openRow({ waiting_hours: 40, blocked: false });
  // `all` is deliberately larger than `oldest_waiting`: the tab badge quotes the
  // oldest population, not every open row.
  const data = { rows: [exactly], counts: { blocked: 0, oldest_waiting: 1, all: 3, waiting_week_hours: 40 } };
  assert.deepEqual(tabRows(data, 'oldest').map((row) => row.number), [52]);
  assert.deepEqual(tabCounts(data), { blocked: 0, oldest: 1, aging: 0, all: 3 });
  assert.equal(overviewCounts(data).oldest_waiting, 1);
});

test('the week threshold falls back to 40 hours, not a calendar day', () => {
  // A payload from an older server carries no counts.waiting_week_hours, so the
  // tab falls back to the working week. A 30-hour wait is *under* that week:
  // a 24-hour fallback would call it "oldest" and put a day-old PR at the top.
  const short = { rows: [openRow({ waiting_hours: 30, blocked: false })] };
  assert.deepEqual(tabRows(short, 'oldest').map((row) => row.number), []);
  const long = { rows: [openRow({ waiting_hours: 41, blocked: false })] };
  assert.deepEqual(tabRows(long, 'oldest').map((row) => row.number), [52]);
  assert.equal(weekLabel(long), '5 d = 40 h');
});

test('an all-scope matches every row', () => {
  assert.equal(matchesScope(openRow(), null), true);
  assert.equal(matchesScope(openRow(), { kind: 'all', value: null }), true);
  // a person scope is "waiting on", never "authored by" (prd/34 §3)
  assert.equal(matchesScope(openRow(), { kind: 'person', value: 'AlNg' }), false);
  assert.equal(
    matchesScope(openRow({ waiting_on: ['BbBb'] }), { kind: 'person', value: 'BbBb' }),
    true,
  );
});

test('a PR with no reviewers never claims a 0/0 approval', () => {
  const line = reviewStateLine(openRow({
    ball: 'author', ball_label: 'author', reviewers_total: 0,
    reviewers_pending: 0, reviewers_approved: 0,
  }));
  assert.doesNotMatch(line, /approved/);
});

/* QA 2026-12-22: one status, two renderings — they used to disagree. */

test('the pill and the copied text agree on every state, stale included', () => {
  // `rowState` renders the table's status cell; `rowStateText` renders the same
  // row in the copy-as-markdown table. `rowState` had no `stale` branch, so a
  // stale PR was badged "in review" on screen and "stale" when copied.
  const cases = [
    { ball: 'ready' },
    { blocked: true, kind: 'pr_needs_work' },
    { stale: true, phase: 'review', waiting_hours: 2 },
    { stale: true, stale_reasons: ['no commit', 'no review'], phase: 'review' },
    { waiting_hours: 40, phase: 'review' },
    { phase: 'review', waiting_hours: 39 },
    { phase: 'active' },
    {},
  ];
  for (const row of cases) {
    const pillText = rowState(openRow(row)).replace(/<[^>]*>/g, '');
    assert.equal(pillText, rowStateText(openRow(row)),
      `the pill and the text disagree for ${JSON.stringify(row)}`);
  }
  // and the stale branch is the one that used to be missing
  assert.match(rowState(openRow({ stale: true, phase: 'review' })), /class="pill waiting"/);
  assert.match(rowState(openRow({ stale: true, phase: 'review' })), />stale</);
});

test('a missing row is the defined state unknown, not a TypeError', () => {
  for (const absent of [null, undefined]) {
    assert.equal(rowStateText(absent), 'unknown');
    assert.match(rowState(absent), />unknown</);
  }
  // a row with no phase is not a blank pill
  assert.equal(rowStateText({}), 'unknown');
  assert.match(rowState({}), />unknown</);
  assert.doesNotMatch(rowState({}), /<span class="pill neutral"><\/span>/);
});
