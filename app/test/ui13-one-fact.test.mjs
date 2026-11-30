/* UI-13 — a fact appears once per screen (2026-11-29 QA, the user's complaint).
 *
 * Measured on the live sprint page: `41 stories` **four** times (#meta, #honesty
 * — byte-identical to #meta minus the snapshot chip — the head card, and the
 * page toolbar's stats strip) and `S353` four times; the epic page's #honesty
 * was a verbatim copy of its #meta, printed again in its head.
 *
 * The rule (docs/ui-rules.md UI-13): the page head frames the view, the view's
 * own head card owns its counts, `#meta` carries session context only (the
 * snapshot chip, prd/83) and `#honesty` carries a caveat the owning component
 * does *not* state — never a copy of `#meta`.
 *
 * What `node --test` can own is the markup and the wiring: the count appears
 * once in the rendered page, the duplicated strips are gone, the export sits
 * with the card it exports, and no view's honesty line restates its head. The
 * per-view `#meta`/`#honesty` lengths and the `4 → 1` count were measured in the
 * browser (see the commit that added this file for the numbers).
 *
 * Run: node --disable-warning=MODULE_TYPELESS_PACKAGE_JSON --test app/test/
 */
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

import { sprintCommitment, sprintHead, sprintMarkup } from '../sprint.js';
import { epicHead, epicKpis, epicMarkup, epicToolbar } from '../epic.js';

const read = (path) => readFileSync(new URL(`../${path}`, import.meta.url), 'utf8');

/** The visible text of a page build: no tags, no SVG `<title>`, no `<pre>`. */
function visibleText(html) {
  return String(html)
    .replace(/<svg[\s\S]*?<\/svg>/g, ' ')
    .replace(/<pre[\s\S]*?<\/pre>/g, ' ')
    .replace(/<[^>]+>/g, ' ')
    .replace(/&[a-z]+;/g, ' ')
    .replace(/\s+/g, ' ')
    .trim();
}

const count = (haystack, needle) => haystack.split(needle).length - 1;

/* ------------------------------------------------------------- fixtures -- */

function boundaries(overrides = {}) {
  return {
    created: '2026-10-20T09:00:00Z',
    ready: '2026-10-21T09:00:00Z',
    sprint: '2026-11-13T09:00:00Z',
    started: '2026-11-14T09:00:00Z',
    pr_open: '2026-11-16T09:00:00Z',
    first_review: null, approval: null, merged: null, done: null,
    ...overrides,
  };
}

function member(overrides = {}) {
  return {
    key: 'DEMO-101', state: 'open', points: 3, actor: 'AaAa', censored: true,
    created: '2026-10-20T09:00:00Z', closed: null, boundaries: boundaries(),
    segments: [{ key: 'created_ready', hours: 22 }],
    current: { segment: 'pr_open_first_review', since: '2026-11-16T09:00:00Z', hours: 120 },
    prs: { count: 1, merged: 0, rows: [] },
    active_sprint: true, at_start: true, added: '2026-11-13T01:00:00Z',
    answer: 'Still open in Jira, with the PR open too (right-censored).',
    last_event: '2026-11-20T09:00:00Z',
    ...overrides,
  };
}

function sprintPayload() {
  return {
    ok: true,
    snapshot: '2026-11-22T05:00:00Z',
    sprint: {
      sprint_id: 4201, sprint_no: 353, state: 'active', open: true,
      start: '2026-11-13T01:00:00Z', planned_end: '2026-11-27T16:00:00Z',
      band_end: '2026-11-22T05:00:00Z',
      story_count: 6, points: 30, committed: 4, adopted: 2,
      done_by_end: 2, done_points: 9,
      committed_stories: ['DEMO-101', 'DEMO-102', 'DEMO-103', 'DEMO-104'],
    },
    clock: {
      plan_end: '2026-11-27T16:00:00Z', day: 9, days: 15, business_days_left: 4,
    },
    at_risk: { count: 3, points_at_risk: 9 },
    stories: [
      member({ key: 'DEMO-101' }),
      member({
        key: 'DEMO-105', at_start: false, added: '2026-11-18T09:00:00Z', points: 5,
        boundaries: boundaries({ done: '2026-11-20T09:00:00Z' }),
        censored: false, outcome: 'by_end',
      }),
      member({ key: 'DEMO-106', at_start: false, added: '2026-11-21T09:00:00Z', points: 1 }),
    ],
    forecast: null,
    carry_over: { in: [], out: [], count_in: 0, count_out: 0 },
    history: { recent: [], all: [] },
    notes: {},
  };
}

function epicPayload() {
  const stories = Array.from({ length: 17 }, (_, index) => ({
    key: `DEMO-57${String(100 + index)}`,
    state: index < 6 ? 'done' : 'open',
    censored: index >= 6,
    points: 2,
    prs: { count: 1, merged: 1, rows: [] },
    boundaries: {
      created: '2026-09-10T00:00:00Z',
      done: index < 6 ? '2026-10-01T00:00:00Z' : null,
    },
    current: index >= 6 ? { segment: 'in_progress_first_review', hours: 100 } : null,
  }));
  return {
    ok: true,
    key: 'DEMO-56715',
    snapshot: '2026-11-22T05:00:00Z',
    epic: {
      key: 'DEMO-56715', state: 'open', created: '2026-09-09T00:00:00Z',
      points: 38, points_done: 16, assignee: 'RaPa',
    },
    stories,
    notes: {},
  };
}

/* --------------------------------------------------------- the head card -- */

test('UI-13: the sprint commitment prints its total once, and the card owns it', () => {
  const payload = sprintPayload();
  // UI-20/§6.11 (2026-12-01 QA): the counts moved below the burn-up with the
  // rest of the prose; the card still owns them, once.
  const text = visibleText(sprintCommitment(payload));
  // `6 stories` is the card's total, printed exactly once...
  assert.equal(count(text, '6 stories'), 1, 'the head restates its own total');
  // ...because the at-risk tile says `of 6`, not `of 6 stories`
  assert.match(text, /at risk 3 of 6 \(50%\) · 9 pts/);
  assert.doesNotMatch(text, /of 6 stories/);
  // and the whole page adds no second copy of the total in its prose
  const page = visibleText(sprintMarkup(payload));
  assert.equal(count(page, '6 stories'), 1, 'a section repeats the head total');
});

test('UI-13: the epic KPI row is the only place the epic counts appear', () => {
  const payload = epicPayload();
  const text = visibleText(`${epicHead(payload)} ${epicKpis(payload)}`);
  assert.equal(count(text, '17 stories'), 1);
  assert.match(text, /6 of 17 stories done/);
  // the page's prose adds no second total (the at-risk table counts open rows,
  // the gap lists name keys — neither restates `17 stories`)
  const page = visibleText(epicMarkup(payload));
  assert.equal(count(page, '17 stories'), 1);
});

test('UI-13: the duplicated stats strips and their wiring are gone', () => {
  const html = read('index.html');
  assert.doesNotMatch(html, /id="sprint-stats"/);
  assert.doesNotMatch(html, /id="epic-stats"/);
  const main = read('main.js');
  assert.doesNotMatch(main, /sprintStatsLine|epicStatsLine/);
  assert.doesNotMatch(main, /\$\('sprint-stats'\)|\$\('epic-stats'\)/);
  // the sprint page has no page toolbar left to float the export in
  const sprintPage = html.slice(html.indexOf('id="page-sprint"'), html.indexOf('id="page-blocking"'));
  assert.doesNotMatch(sprintPage, /class="toolbar"|stats-strip/);
  // the epic page neither (its export lives in the Gantt's own toolbar)
  const epicPage = html.slice(html.indexOf('id="page-epic"'), html.indexOf('id="page-sprint"'));
  assert.doesNotMatch(epicPage, /stats-strip/);
  assert.match(epicToolbar(), /id="epic-copy"/);
});

test('UI-13: Copy as Markdown sits inside the card it exports', () => {
  const head = sprintCommitment(sprintPayload());
  const actions = /<p class="sprint-head-actions">([\s\S]*?)<\/p>/.exec(head);
  assert.ok(actions, 'the head has no action row');
  assert.match(actions[1], /id="sprint-copy"/);
  assert.match(actions[1], />Copy as Markdown</);
  // one button on the page, and it is that one
  assert.equal(count(head, 'id="sprint-copy"'), 1);
  assert.doesNotMatch(read('index.html'), /id="sprint-copy"/);
});

/* ----------------------------------------------------- one honesty line -- */

/** The `renderXPage` function body, from its declaration to the next one. */
function functionBody(source, name) {
  const at = source.indexOf(`function ${name}(`);
  assert.ok(at >= 0, `no ${name}`);
  const end = source.indexOf('\nfunction ', at + 1);
  return source.slice(at, end < 0 ? source.length : end);
}

test('UI-13: on epic and sprint #honesty is a caveat, never the head again', () => {
  const main = read('main.js');
  const sprint = functionBody(main, 'renderSprintPage');
  // the success path states nothing: the card already said all of it
  assert.match(sprint, /setHonesty\(''\)/);
  assert.doesNotMatch(sprint, /member stories/);
  assert.doesNotMatch(sprint, /at risk'/);
  const epic = functionBody(main, 'renderEpicPage');
  // only the caveat the KPI row does not state — rows with no measured segment
  assert.match(epic, /no measured boundary/);
  assert.doesNotMatch(epic, /setHonesty\(\s*`\$\{rows\.length\} stor/);
  assert.doesNotMatch(epic, /· \$\{done\} done/);
});

test('UI-13: #meta is the snapshot chip alone, and can never equal #honesty', () => {
  const html = read('index.html');
  const meta = /<div class="meta" id="meta">([\s\S]*?)<\/div>\s*\n\s*<!-- Timeline -->/.exec(html);
  assert.ok(meta, 'no #meta block');
  // the chip is a child of #meta, so #meta always carries text #honesty lacks
  assert.match(meta[1], /id="provenance"/);
  assert.match(meta[1], /id="honesty"/);
  const main = read('main.js');
  // no honesty line quotes the chip's sentence (that would make the two equal)
  for (const match of main.matchAll(/setHonesty\(([\s\S]{0,400}?)\);/g)) {
    assert.doesNotMatch(match[1], /snapshotChip|calendar days .* old/);
  }
});
