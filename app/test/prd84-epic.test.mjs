/* prd/84 §4 + §7b: the epic page answers today's store, and the richer one.
 *
 * Two payload fixtures drive every assertion: one shaped like the **live
 * pre-86/87 store** (no assignee/owner_kind/target_*, no links) and the same
 * one with those fields. The first must render with no exception, no
 * "null"/"undefined"/"NaN" in the text, no target band, no owner claim and no
 * dependency column; the second must show them, additively. That is the PRD's
 * "graceful absence" table, not a nicety: the page ships before the scrape that
 * fills those fields.
 *
 * Run: node --disable-warning=MODULE_TYPELESS_PACKAGE_JSON --test app/test/
 */
import test from 'node:test';
import assert from 'node:assert/strict';

import {
  AT_RISK_LIMIT, BURNUP_MIN_STORIES, EPIC_SIZE_CAP, PORTFOLIO_SORTS,
  canProject, epicAtRisk, epicBurnup, epicDecomposition, epicGaps, epicGantt,
  epicHead, epicKpis, epicMarkup, epicReview, epicText, firstClause,
  portfolioMarkup, portfolioRows, troubleScore,
} from '../epic.js';

const SNAPSHOT = '2026-02-20T12:00:00Z';
const EPIC = {
  key: 'DEMO-100',
  object_id: 'EPIC:DEMO-100',
  state: 'open',
  created: '2026-01-05T09:00:00Z',
  actor: 'EeEe',
  story_count: 6,
  open_stories: 4,
  stories_done: 2,
  points: 14,
  points_done: 6,
};

const SEGMENT_KEYS = [
  'created_ready', 'ready_sprint', 'sprint_in_progress', 'in_progress_pr_open',
  'pr_open_reviewer_added', 'pr_open_first_review', 'review_rounds',
  'final_approval_merge', 'merge_done',
];

function segments(hours = {}) {
  return SEGMENT_KEYS.map((key) => ({ key, hours: hours[key] ?? null }));
}

function child(overrides = {}) {
  return {
    key: 'DEMO-101',
    state: 'done',
    points: 5,
    actor: 'AaAa',
    censored: false,
    created: '2026-01-05T09:00:00Z',
    closed: '2026-01-09T03:00:00Z',
    cycle_hours: 30,
    cycle_benchmark: { available: true, median: 48, multiple: 0.62, n: 2081 },
    boundaries: {
      created: '2026-01-05T09:00:00Z', ready: '2026-01-05T19:00:00Z',
      sprint: '2026-01-06T05:00:00Z', started: '2026-01-06T15:00:00Z',
      pr_open: '2026-01-07T01:00:00Z', first_review: '2026-01-08T07:00:00Z',
      approval: '2026-01-08T07:00:00Z', merged: '2026-01-08T17:00:00Z',
      done: '2026-01-09T03:00:00Z',
    },
    segments: segments({ created_ready: 6, sprint_in_progress: 8, pr_open_first_review: 8, final_approval_merge: 8 }),
    current: { segment: null, boundary: 'done', since: '2026-01-09T03:00:00Z', hours: 0 },
    prs: {
      count: 1, merged: 1, open: 0, declined: 0, max_lines: 40, rounds_total: 1,
      rows: [{ number: 52, repo: 'DEMO/widget', state: 'merged', opened: '2026-01-07T01:00:00Z', merged: '2026-01-08T17:00:00Z', closed: '2026-01-08T17:00:00Z', censored: false, lines: 40, rounds: 1, first_review_hours: 8, cycle_hours: 12 }],
    },
    sprints: [1], active_sprint: false,
    links: { out: [], in: [] },
    answer: 'DEMO-101 took 3 d 6 h from created to done: most of it went to sprint → in progress. 13% of the measured time was active work.',
    answer_kind: 'measured',
    last_event: '2026-01-09T03:00:00Z',
    merged_prs: 1,
    ...overrides,
  };
}

function openChild(overrides = {}) {
  return child({
    key: 'DEMO-102', state: 'open', points: 3, censored: true, closed: null,
    cycle_hours: 245,
    cycle_benchmark: { available: false, median: 48, multiple: null, n: 2081, note: 'no measured value to compare' },
    boundaries: {
      created: '2026-01-10T09:00:00Z', ready: '2026-01-10T17:00:00Z',
      sprint: '2026-01-11T01:00:00Z', started: '2026-01-11T09:00:00Z',
      pr_open: '2026-01-12T09:00:00Z', first_review: null, approval: null,
      merged: null, done: null,
    },
    segments: segments({ created_ready: 0, in_progress_pr_open: 2 }),
    current: { segment: 'pr_open_first_review', boundary: 'pr_open', since: '2026-01-12T09:00:00Z', hours: 243 },
    prs: {
      count: 1, merged: 0, open: 1, declined: 0, max_lines: 900, rounds_total: 5,
      rows: [{ number: 53, repo: 'DEMO/widget', state: 'open', opened: '2026-01-12T09:00:00Z', merged: null, closed: null, censored: true, lines: 900, rounds: 5, first_review_hours: 30, cycle_hours: null }],
    },
    sprints: [1], active_sprint: true,
    answer: 'Still open in Jira, with PR #53 open too (right-censored). 100 % of the story\'s change is in an unmerged PR, so this is not a shipped change.',
    answer_kind: 'partial',
    last_event: '2026-01-11T09:00:00Z',
    merged_prs: 0,
    ...overrides,
  });
}

function payload(overrides = {}) {
  return {
    ok: true,
    key: 'DEMO-100',
    kind: 'epic',
    available: true,
    snapshot: SNAPSHOT,
    hours_mode: 'business',
    assumption: 'business hours (Mon–Fri 09:00-17:00 Europe/Tallinn)',
    tenant: 'del',
    epic: { ...EPIC },
    links: { out: [], in: [] },
    stories: [
      child(),
      openChild(),
      openChild({
        key: 'DEMO-103', points: 2, current: { segment: 'created_ready', boundary: 'created', since: '2026-01-15T09:00:00Z', hours: 213 },
        sprints: [], active_sprint: false, prs: { count: 0, merged: 0, open: 0, declined: 0, max_lines: 0, rounds_total: 0, rows: [] },
        answer: '97 % of the cycle is unmeasured. The store cannot say how long the ready → sprint segment took.', merged_prs: 0,
      }),
      child({
        key: 'DEMO-105', state: 'done', points: 1, closed: '2026-01-09T13:00:00Z',
        prs: { count: 1, merged: 0, open: 0, declined: 1, max_lines: 20, rounds_total: 0, rows: [{ number: 60, repo: 'DEMO/widget', state: 'declined', opened: '2026-01-07T09:00:00Z', merged: null, closed: '2026-01-08T09:00:00Z', censored: false, lines: 20, rounds: 0 }] },
        answer: "the store cannot say where DEMO-105's time went because no segment has both boundaries.", merged_prs: 0,
      }),
      openChild({
        key: 'DEMO-106', points: 3, active_sprint: false,
        prs: {
          count: 2, merged: 1, open: 1, declined: 0, max_lines: 300, rounds_total: 3,
          rows: [
            { number: 54, repo: 'DEMO/widget', state: 'merged', opened: '2026-01-09T17:00:00Z', merged: '2026-01-10T09:00:00Z', closed: '2026-01-10T09:00:00Z', censored: false, lines: 300, rounds: 2, first_review_hours: 4 },
            { number: 55, repo: 'DEMO/widget', state: 'open', opened: '2026-01-11T09:00:00Z', merged: null, closed: null, censored: true, lines: 80, rounds: 1 },
          ],
        },
        answer: 'Still open in Jira, with PR #55 open too (right-censored).', merged_prs: 1,
      }),
      openChild({
        key: 'DEMO-104', points: null, current: { segment: 'created_ready', boundary: 'created', since: '2026-01-25T09:00:00Z', hours: 165 },
        sprints: [], active_sprint: false, prs: { count: 0, merged: 0, open: 0, declined: 0, max_lines: 0, rounds_total: 0, rows: [] },
        answer: "the store cannot say where DEMO-104's time went because no segment has both boundaries.", merged_prs: 0,
      }),
    ],
    sprints: [
      { id: 1, label: 'S352', state: 'closed', start: '2026-01-05T09:00:00Z', end: '2026-01-19T09:00:00Z', open: false },
    ],
    segment_medians: {
      created_ready: { median: 4, n: 2100 },
      pr_open_first_review: { median: 100, n: 1800 },
    },
    boundary_order: [
      'created', 'ready', 'sprint', 'started', 'pr_open', 'first_review',
      'approval', 'merged', 'done',
    ],
    notes: {
      owner: 'this store does not split assignee from reporter, so the owner is the reporter when nobody is assigned',
      target: 'the store has no target window for this epic',
      links: 'this store has never seen an issue link on this epic',
    },
    ...overrides,
  };
}

function modern(payloadBase = payload()) {
  const base = payloadBase;
  return {
    ...base,
    epic: {
      ...base.epic,
      assignee: 'EeEe', reporter: 'RrRr', owner_kind: 'assignee',
      target_start: '2026-01-05', target_end: '2026-02-16',
    },
    links: { out: [{ class: 'blocks', other: 'DEMO-999', known: true }], in: [] },
    notes: { owner: null, target: null, links: null },
    stories: base.stories.map((row, index) => ({
      ...row,
      ...(index === 0
        ? { assignee: 'AaAa', owner_kind: 'assignee' }
        : { owner_kind: 'reporter' }),
    })),
  };
}

/** The rendered text without markup: what a reader actually sees. */
function textOf(html) {
  return html
    .replace(/<[^>]*>/g, ' ')
    .replace(/&[a-z]+;/g, ' ')
    .replace(/\s+/g, ' ')
    .trim();
}

function assertClean(html, label) {
  assert.doesNotMatch(String(html), /\bundefined\b/, `${label} renders "undefined"`);
  assert.doesNotMatch(textOf(html), /\bnull\b/, `${label} renders "null"`);
  assert.doesNotMatch(textOf(html), /\bNaN\b/, `${label} renders "NaN"`);
}

/* ------------------------------------------------------------------ §7b -- */
test('prd/84 §7b: today\'s store renders the page with no claim it cannot make', () => {
  const html = epicMarkup(payload());
  assertClean(html, 'the pre-86 epic page');
  // an owner chip from `actor`, labelled as the conflated field it is
  assert.match(html, /data-epic-owner="actor"/);
  assert.match(html, /owner \(assignee or reporter\) EeEe/);
  // never the word "unassigned" without owner_kind
  assert.doesNotMatch(html, /unassigned/);
  // no target chip and no plan band in the SVG
  assert.doesNotMatch(html, /data-epic-target/);
  assert.doesNotMatch(html, /gantt-plan/);
  // no dependency column or panel
  assert.doesNotMatch(html, /blocks/i);
  assert.doesNotMatch(html, /dependenc/i);
  // the gap is stated once, in the head, not a dash per row
  assert.match(html, /data-epic-missing=/);
  assert.equal((html.match(/data-epic-missing=/g) || []).length, 1);
  assert.equal((html.match(/the store has no target window for this epic/g) || []).length, 1);
  // and the owner cell names the conflated field it came from
  assert.match(html, /this store does not split assignee from reporter/);
});

test('prd/84 §7b: the same payload with prd/86-87 fields shows them', () => {
  const html = epicMarkup(modern());
  assertClean(html, 'the modern epic page');
  assert.match(html, /data-epic-owner="assignee"/);
  assert.match(html, /owner EeEe/);
  assert.doesNotMatch(html, /assignee or reporter/);
  // the target window is a chip and a band across the chart
  assert.match(html, /data-epic-target="band"/);
  assert.match(html, /target 5 Jan → 16 Feb/);
  assert.match(html, /<rect class="gantt-plan/);
  // and still no dependency column (prd/87 data exists; the consumer is later)
  assert.doesNotMatch(html, /data-epic-blocks/);
  // a row with owner_kind and no assignee reads as unassigned, never as the actor
  assert.match(html, /title="unassigned — the store splits/);
});

test('prd/84 §7b: an unassigned epic says unassigned, not the reporter', () => {
  const base = payload();
  const html = epicMarkup({
    ...base,
    epic: {
      ...base.epic, reporter: 'RrRr', owner_kind: 'reporter',
    },
    notes: { owner: null, target: base.notes.target, links: base.notes.links },
  });
  assert.match(html, /data-epic-owner="unassigned"/);
  assert.match(html, />unassigned</);
  assert.match(html, /reporter RrRr/);
  // the reporter is context, never labelled the owner
  assert.doesNotMatch(html, /owner RrRr/);
});

test('prd/84: a one-ended target window is an edge marker, not a band', () => {
  const base = payload();
  const html = epicMarkup({
    ...base,
    epic: { ...base.epic, assignee: 'EeEe', owner_kind: 'assignee', target_end: '2026-02-16' },
    notes: { owner: null, target: null, links: base.notes.links },
  });
  assert.match(html, /data-epic-target="edge"/);
  assert.match(html, /target to 16 Feb/);
  assert.match(html, /<rect class="gantt-plan single"/);
});

/* ------------------------------------------------------------------ head -- */
test('prd/84: the head and the KPI strip count what the payload holds', () => {
  const base = payload();
  const head = epicHead(base);
  assert.match(head, /DEMO-100/);
  assert.match(head, /open · created/);
  const kpis = epicKpis(base);
  assert.match(kpis, /<b>2<\/b> of 6 stories done/);
  assert.match(kpis, /<b>6<\/b> of 14 points/);
  assert.match(kpis, /<b>4<\/b> open/);
  // the oldest current wait is the largest business-hour age (243 h over 8 h/d)
  assert.match(kpis, /oldest wait <b>30 d 3 h<\/b>/);
  // a settled epic says so instead of showing an empty number
  const settled = epicKpis({
    ...base,
    stories: [child()],
    epic: { ...base.epic, stories_done: 1, open_stories: 0 },
  });
  assert.match(settled, /no open wait/);
});

/* ----------------------------------------------------------------- gantt -- */
test('prd/84 §4.2: the Gantt draws every child and pins a now column', () => {
  const base = payload();
  const html = epicGantt(base);
  // one row group per story in the SVG
  const rows = html.match(/class="gantt-row"/g) || [];
  assert.equal(rows.length, base.stories.length);
  // the now column has one row per story, aligned by the same row pitch
  const nowRows = html.match(/class="epic-now-row/g) || [];
  assert.equal(nowRows.length, base.stories.length);
  assert.match(html, /class="epic-now-head"/);
  // the now line (the snapshot) is drawn
  assert.match(html, /class="gantt-now"/);
  // a censored row's tail is hatched, an absent boundary is dotted
  assert.match(html, /class="gantt-tail"/);
  assert.match(html, /class="gantt-missing"/);
  // the sprint band is behind the rows
  assert.match(html, /class="gantt-band/);
  assert.match(html, /S352/);
  // the risk dot: in the active sprint and older than the segment median
  assert.match(html, /class="epic-now-risk"/);
  assert.equal((html.match(/class="epic-now-risk"/g) || []).length, 1);
  // and the row that is NOT old enough carries no dot
  assert.match(html, /title="older in PR open → first review than the cohort median 12 d 4 h over 1800 completed stories"/);
});

test('prd/84: the ordering toggle reorders rows, the now column follows', () => {
  const base = payload();
  const created = epicGantt(base, { order: 'created' });
  // the first data-key in the SVG is the oldest created story
  const first = created.match(/class="gantt-row" data-key="([^"]+)"/);
  assert.equal(first[1], 'DEMO-101');
  const now = epicGantt(base, { order: 'now' });
  const firstNow = now.match(/class="gantt-row" data-key="([^"]+)"/);
  // the chase order starts with the oldest open row (DEMO-102 at 243 h)
  assert.equal(firstNow[1], 'DEMO-102');
});

test('prd/84 §4.3: the two bars disagree on purpose, both with n', () => {
  const html = epicDecomposition(payload());
  assert.match(html, /sum of story-hours/);
  assert.match(html, /wall-clock epic span/);
  assert.match(html, /n=1|n=2|n=3/);
  // the overlap sentence is present once
  assert.match(html, /overlap/);
  // the sum bar stacks the segments that measured something
  const segs = html.match(/class="epic-decomp-seg"/g) || [];
  assert.ok(segs.length >= 3);
  // the elapsed bar is the epic's own span, and it is not a sum of story hours
  assert.match(html, /calendar day/);
  // a payload with no measured segment says so instead of drawing an empty bar
  const none = epicDecomposition({ ...payload(), stories: [] });
  assert.match(none, /no child story has two measured boundaries/);
});

test('prd/84 §4.4: no projection below 8 stories or 4 weeks', () => {
  assert.equal(canProject(7, 40 * 24 * 60 * 60 * 1000), false);
  assert.equal(canProject(8, 27 * 24 * 60 * 60 * 1000), false);
  assert.equal(canProject(8, 28 * 24 * 60 * 60 * 1000), true);
  const small = epicBurnup(payload());
  assert.match(small, /data-allowed="false"/);
  assert.match(small, /not enough history to project/);
  assert.match(small, /the rule needs 8 stories/);
  // no target line is ever drawn (the note says so; nothing draws one)
  assert.doesNotMatch(small, /class="[^"]*target/);
  // the default unit is stories, and the toggle says why
  assert.match(small, /data-epic-burnup="stories"/);
  assert.match(small, /points do\s+not track time/);
});

test('prd/84 §4.4: 8 stories over 4 weeks earn a projection with its n', () => {
  const base = payload();
  const done = Array.from({ length: 9 }, (_, index) => child({
    key: `DEMO-20${index}`,
    points: 2,
    closed: `2026-01-${String(10 + index).padStart(2, '0')}T09:00:00Z`,
  }));
  const open = Array.from({ length: 3 }, (_, index) => openChild({ key: `DEMO-30${index}` }));
  const html = epicBurnup({
    ...base,
    stories: [...done, ...open],
    epic: { ...base.epic, created: '2026-01-05T09:00:00Z', points: 30, points_done: 18 },
  });
  assert.match(html, /data-allowed="true"/);
  assert.match(html, /at this rate, done by/);
  assert.match(html, /from 8 intervals/);
  assert.match(html, /3 stories left/);
  // the projection never draws a target line (only the plan band is a target)
  assert.doesNotMatch(html, /class="[^"]*target[^"]*"/);
});

test('prd/84 §4.5: the at-risk table ranks sprint work and quotes the answer', () => {
  const html = epicAtRisk(payload());
  assert.match(html, /data-epic-atrisk="4"/);
  // the active-sprint row sorts first
  const first = html.match(/<tr data-key="([^"]+)" class="row">/);
  assert.equal(first[1], 'DEMO-102');
  // why = the first clause of the store's own answer, not a new sentence
  assert.ok(html.includes('Still open in Jira, with PR #53 open too (right-censored)'));
  assert.ok(!html.includes("100 % of the story's change"));
  // no blocks column, ever
  assert.doesNotMatch(html, /blocks/i);
  assert.doesNotMatch(html, /blocked by/i);
  // an all-done epic has nothing to chase and says so
  const settled = epicAtRisk({ ...payload(), stories: [child()] });
  assert.match(settled, /no open child story/);
});

test('prd/84: firstClause cuts at the first sentence without inventing one', () => {
  assert.equal(firstClause('a took 3 d from created to done: most of it went to review. 13 % active.'),
    'a took 3 d from created to done: most of it went to review');
  assert.equal(firstClause('Still open in Jira; PR #2 is open.'), 'Still open in Jira');
  assert.equal(firstClause(''), '');
  assert.equal(firstClause(null), '');
  const long = firstClause(`${'x'.repeat(200)} tail`);
  assert.ok(long.endsWith('…'));
  assert.ok(long.length <= 141);
});

test('prd/84 §4.6: the two inverse gaps list by key', () => {
  const html = epicGaps(payload());
  assert.match(html, /merged but not closed · 1/);
  // DEMO-105 (a declined PR) and DEMO-103 / DEMO-104 (no PR at all)
  assert.match(html, /closed without merged code · 1/);
  // merged-but-open names the open story whose code shipped
  assert.match(html, /data-epic-gap="merged-open"[\s\S]*DEMO-106/);
  // closed-without-merged names the done story with no merged PR
  assert.match(html, /data-epic-gap="closed-unmerged"[\s\S]*DEMO-105/);
  // an *open* story with no PR is not "closed without merged code"
  assert.doesNotMatch(html, /data-epic-gap="closed-unmerged"[\s\S]*DEMO-103/);
});

test('prd/84 §4.7: the review inset carries an n on every number', () => {
  const html = epicReview(payload());
  assert.match(html, /rounds per PR/);
  assert.match(html, /data-review="rounds"/);
  // rounds histogram bins incl. 4+
  assert.match(html, />4\+</);
  // PR size against the 400-line cap, with n and the over-cap count
  assert.match(html, new RegExp(`PR size vs the ${EPIC_SIZE_CAP}-line cap`));
  assert.match(html, /median lines · n=5/);
  assert.match(html, /1 of 5 over the cap/);
  // median first review in business hours, with its n
  assert.match(html, /median first review/);
  assert.match(html, /n=3/);
  // the epic's mean multiple of the cohort, with its n
  assert.match(html, /mean cycle multiple · n=2/);
  // no PR at all is stated, not a zero
  assert.match(epicReview({ ...payload(), stories: [openChild({ prs: { count: 0, rows: [] } })] }),
    /no pull request names a child story/);
});

test('prd/84: the text export is one sentence per row plus the headline', () => {
  const text = epicText(payload());
  const lines = text.split('\n');
  assert.equal(lines.length, 7);
  assert.match(lines[0], /^DEMO-100 · open · 2\/6 stories done · 6\/14 points/);
  assert.match(lines[1], /DEMO-102, open, PR open → first review for 30 d 3 h, actor \(assignee or reporter\) AaAa/);
  // the <details> block holds the same text
  const html = epicMarkup(payload());
  assert.match(html, /<details class="epic-text"/);
  assert.match(html, /the Gantt as text · 6 rows/);
});

/* -------------------------------------------------------------- portfolio -- */
function indexPayload() {
  return {
    ok: true,
    count: 3,
    snapshot: SNAPSHOT,
    owner_kind_known: false,
    target_known: false,
    rows: [
      { key: 'DEMO-1', state: 'open', created: '2026-01-01T09:00:00Z', stories_done: 1, stories_total: 10, points_done: 3, points_total: 20, oldest_wait_hours: 40 },
      { key: 'DEMO-2', state: 'open', created: '2026-01-02T09:00:00Z', stories_done: 9, stories_total: 9, points_done: 30, points_total: 30, oldest_wait_hours: null },
      { key: 'DEMO-3', state: 'open', created: '2026-01-03T09:00:00Z', stories_done: 2, stories_total: 4, points_done: 4, points_total: 8, oldest_wait_hours: 200 },
      { key: 'DEMO-4', state: 'open', created: '2026-01-04T09:00:00Z', stories_done: 0, stories_total: 2, points_done: 0, points_total: 5, oldest_wait_hours: null },
    ],
  };
}

test('prd/84 §4.1: the portfolio defaults to open points × oldest wait', () => {
  assert.deepEqual(PORTFOLIO_SORTS, ['trouble', 'wait', 'points', 'done', 'key']);
  const rows = portfolioRows(indexPayload());
  // DEMO-3: 4 open points × 200 h = 800; DEMO-1: 17 × 40 = 680; DEMO-2: 0
  assert.deepEqual(rows.map((row) => row.key),
    ['DEMO-3', 'DEMO-1', 'DEMO-2', 'DEMO-4']);
  assert.equal(troubleScore(rows[0]), 800);
  assert.equal(troubleScore({ points_total: 5, points_done: 5, oldest_wait_hours: 99 }), 0);
  // the other orders are explicit
  assert.deepEqual(portfolioRows(indexPayload(), 'wait').map((row) => row.key),
    ['DEMO-3', 'DEMO-1', 'DEMO-2', 'DEMO-4']);
  assert.deepEqual(portfolioRows(indexPayload(), 'points').map((row) => row.key),
    ['DEMO-1', 'DEMO-4', 'DEMO-3', 'DEMO-2']);
  assert.deepEqual(portfolioRows(indexPayload(), 'key').map((row) => row.key),
    ['DEMO-1', 'DEMO-2', 'DEMO-3', 'DEMO-4']);
  // the payload array is not mutated
  assert.equal(indexPayload().rows[0].key, 'DEMO-1');
});

test('prd/84 §4.1: the table lists every epic, sortable, without an owner column on a pre-86 store', () => {
  const html = portfolioMarkup(indexPayload());
  assertClean(html, 'the portfolio table');
  assert.match(html, /data-epic-count="4"/);
  // the table states its order; the sort *controls* are the only
  // `data-epic-sort` elements (a row must never match its own table)
  assert.match(html, /data-epic-sorted="trouble"/);
  assert.match(html, /data-epic-sort="wait"/);
  assert.equal((html.match(/<tr class="row"/g) || []).length, 4);
  // no owner header without the split, and the note says why once
  assert.doesNotMatch(html, /c-who/);
  assert.match(html, /does not split assignee from reporter/);
  // a settled epic says "settled", never a blank cell
  assert.match(html, /settled/);
  // an epic whose open stories have no measured segment says so
  assert.match(html, /no open wait/);
});

test('prd/84 §4.1: the modern store gets an owner column with unassigned rows', () => {
  const base = indexPayload();
  const html = portfolioMarkup({
    ...base,
    owner_kind_known: true,
    rows: base.rows.map((row, index) => (index === 0
      ? { ...row, assignee: 'AaAa', owner_kind: 'assignee' }
      : { ...row, owner_kind: 'reporter' })),
  });
  assert.match(html, /c-who/);
  assert.match(html, />AaAa</);
  assert.match(html, /unassigned/);
  assert.doesNotMatch(html, /does not split assignee from reporter/);
});

test('prd/84: an empty store renders an honest empty list, not an exception', () => {
  assert.match(portfolioMarkup({ ok: true, count: 0, rows: [] }), /no EPIC object/);
  const blank = epicMarkup({
    ok: true, key: 'DEMO-9', kind: 'epic', available: true, snapshot: SNAPSHOT,
    hours_mode: 'business', epic: { key: 'DEMO-9' }, stories: [], sprints: [],
    segment_medians: {}, notes: {},
  });
  assertClean(blank, 'an epic with no children');
  assert.match(textOf(blank), /0 of 0 stories done/);
  assert.match(blank, /no open child story/);
});

test('prd/84: a missing payload is stated, not a blank screen', () => {
  assert.match(epicMarkup(null), /Loading the epic/);
});

test('prd/84: the at-risk table caps its rows and says how many it hid', () => {
  const base = payload();
  const many = Array.from({ length: AT_RISK_LIMIT + 3 }, (_, index) => openChild({
    key: `DEMO-30${index}`,
    current: { segment: 'created_ready', boundary: 'created', since: '2026-01-01T00:00:00Z', hours: 100 + index },
  }));
  const html = epicAtRisk({ ...base, stories: many });
  assert.match(html, /the 12 oldest of 15/);
  assert.equal((html.match(/<tr data-key=/g) || []).length, AT_RISK_LIMIT);
});

/* ---------------------------------------------------------------- wiring -- */
/* Source-level guards for the wiring that only exists in the browser (the same
 * kind of test app-source.test.mjs keeps for the earlier views): the epic page
 * is a real route, the ticket redirect is in place, and the interactions the
 * PRD lists have handlers. */
import { readFileSync } from 'node:fs';

const read = (path) => readFileSync(new URL(`../${path}`, import.meta.url), 'utf8');

test('prd/84: the page, the route and the redirect are wired', () => {
  const main = read('main.js');
  const html = read('index.html');
  const route = read('route.js');
  // the views exist, in the sidebar and in the router
  assert.match(html, /data-page="epics"/);
  assert.match(html, /id="page-epic"/);
  assert.match(html, /id="page-epics"/);
  assert.match(route, /'epics', 'epic',/);
  // the epic route is serialised and parsed, and a key-less `view=epic` is not
  assert.match(main, /epic: state\.page === 'epic' \? state\.epicKey : null/);
  assert.match(main, /route\.view === 'epic' && route\.epic/);
  // the ticket route redirects an epic payload instead of rendering the stub
  assert.match(main, /state\.ticket\.kind === 'epic'/);
  assert.match(main, /await openEpic\(target, \{ from: state\.ticketFrom \}\)/);
  // the interactions the PRD lists
  assert.match(main, /function toggleEpicRow/);
  assert.match(main, /data-epic-zoom/);
  assert.match(main, /data-epic-order/);
  assert.match(main, /data-epic-sort/);
  assert.match(main, /data-epic-burnup-mode/);
  assert.match(main, /data-segment\]\[data-key\]/);
  assert.match(main, /g\.gantt-row\[data-key\]/);
  assert.match(main, /ArrowRight/);
  // one fetch for the whole epic, never one per child
  assert.match(main, /\/api\/epic\/\$\{encodeURIComponent\(wanted\)\}/);
  assert.doesNotMatch(main, /\/api\/ticket\/\$\{encodeURIComponent\([^)]*\)\}[^\n]*forEach/);
  // the portfolio is one aggregate call, and UI-18 adds the window
  assert.match(main, /getJSON\(withTenant\(`\/api\/epics\$\{query\}`\)\)/);
  assert.match(main, /const query = days \? `\?days=\$\{days\}` : '';/);
});

/* ---- prd/86 + prd/84 §4.5: one owner rule on the whole page ----
 *
 * The at-risk table used to read `row.assignee` directly, so on the live
 * pre-Monday store (actor only, no assignee) it printed "—" while the now column
 * beside it named the actor. Two renderings of the same fact must not disagree.
 */
test('the at-risk table names the actor on a pre-86 store, never a dash', () => {
  const html = epicAtRisk(payload());
  // the fixture's open rows carry `actor` and no `owner_kind`
  const rows = payload().stories.filter((row) => row.censored);
  assert.ok(rows.some((row) => row.actor && !row.owner_kind), 'fixture needs a pre-86 row');
  for (const row of rows.filter((r) => r.actor && !r.owner_kind)) {
    assert.match(html, new RegExp(`>${row.actor}<`), `${row.key} shows its actor`);
  }
  assert.doesNotMatch(html, /<td class="c-who"[^>]*>—<\/td>/);
});

test('with the split in the store, no assignee is "unassigned" and the reporter is not promoted', () => {
  const data = payload({
    stories: payload().stories.map((row) => (row.censored
      ? { ...row, actor: 'RePo', owner_kind: 'reporter', assignee: undefined }
      : row)),
  });
  const html = epicAtRisk(data);
  assert.match(html, />unassigned</);
  assert.doesNotMatch(html, />RePo</);
});

test('with the split in the store, the assignee is the owner', () => {
  const data = payload({
    stories: payload().stories.map((row) => (row.censored
      ? { ...row, actor: 'AsSi', owner_kind: 'assignee', assignee: 'AsSi' }
      : row)),
  });
  const html = epicAtRisk(data);
  assert.match(html, />AsSi</);
  assert.doesNotMatch(html, />unassigned</);
});
