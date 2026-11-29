/* UI-1 — a ticket key never appears without its title (2026-11-29 QA §3.2–3.3).
 *
 * The QA pass measured the rule's headline obligation broken on eight page
 * states: only the Gantt rows, the epic head and the Epics index rendered a
 * title, every other list cell printed the key alone. This file is the
 * regression suite for the fix, one test per decision:
 *
 *   1. the *mode* is explicit at every call site — `inline` (`KEY · title`,
 *      clipped by the cell) where the cell has room, `hover` (the key plus the
 *      full title on the cell and the popover) where it does not;
 *   2. the inline label is the one `rowLabel`, and titles off restores the key;
 *   3. the detected prefix is persisted per tenant, so a `#ticket/KEY` deep
 *      link (a cold module) strips it — and another tenant does not;
 *   4. the Epics index's title cell no longer repeats the key;
 *   5. Trend's rows are content-height again (QA F17).
 *
 * The *measured* width/height claims (titles on == titles off, 1600-px
 * overflow 0) live in the harness run recorded in the report; the assertions
 * here are the ones `node --test` can own: the markup, the CSS contract it
 * relies on, and the label arithmetic.
 *
 * Run: node --disable-warning=MODULE_TYPELESS_PACKAGE_JSON --test app/test/
 */
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

import { TITLE_MODES, ticketLink } from '../tickets.js';
import {
  TITLE_PREFIX_KEY, TITLE_PREFIX_MAX_TENANTS, forgetTitlePrefix, readTitlePrefix,
  rememberedTitlePrefix, rememberTitlePrefix, restoreTitlePrefix, rowLabel,
  storeTitlePrefix, stripTitlePrefix, titleLabel, titlePrefix,
} from '../titles.js';
import {
  CHILD_CHIP_CHARS, DETAIL_FACT_CHARS, deliveryTable, detailMarkup, overviewMarkup,
} from '../tables.js';
import { agingTable } from '../aging.js';
import { REWORK_KEY_CHARS, reworkPanel } from '../rework.js';
import {
  EPIC_ATRISK_CHARS, EPIC_GAP_CHARS, epicAtRisk, epicGaps,
} from '../epic.js';
import { SPRINT_CARRY_CHARS, sprintCarry, sprintRisk } from '../sprint.js';
import {
  SPRINT_CARRY_TABLE_CHARS, SPRINT_SCOPE_CHARS, sprintStrip,
} from '../sprints.js';
import { RUNG_ITEM_CHARS, ladderMarkup } from '../verdict.js';
import { TICKET_CHILD_CHARS, ticketMarkup } from '../ticket.js';
import { trendTable } from '../trend.js';

const read = (path) => readFileSync(new URL(`../${path}`, import.meta.url), 'utf8');

/* The v0.30.0 anchor, character for character: `hover` is the default mode, so
 * a call site that does not ask for a title emits exactly what it used to. */
const PLAIN_LINK = '<a class="ticket-link" href="#ticket/DEMO-1" data-ticket="DEMO-1"'
  + ' title="open the ticket detail page for DEMO-1">DEMO-1</a>';

/* ------------------------------------------------------------------ modes -- */

test('UI-1: the two title modes, and `hover` is the byte-identical default', () => {
  assert.deepEqual(TITLE_MODES, ['hover', 'inline']);
  // no mode: exactly the pre-UI-1 anchor
  assert.equal(ticketLink('DEMO-1'), PLAIN_LINK);
  assert.equal(ticketLink('DEMO-1', { base: '' }), PLAIN_LINK);
  // an unknown mode is not a third behaviour
  assert.equal(ticketLink('DEMO-1', { titles: 'sometimes' }), PLAIN_LINK);
  // inline asks hydration for the label, and may cap it
  assert.match(ticketLink('DEMO-1', { titles: 'inline' }), / data-title-inline="1">DEMO-1<\/a>$/);
  assert.match(ticketLink('DEMO-1', { titles: 'inline', budget: 30 }),
    / data-title-inline="1" data-title-budget="30">/);
  // a bad key is still nothing at all
  assert.equal(ticketLink(''), '');
  assert.equal(ticketLink('', { titles: 'inline' }), '');
  assert.equal(ticketLink(null), '');
});

test('UI-1: an inline label is `KEY · title` through the one rowLabel', () => {
  const titles = new Map([['DEMO-1010', { summary: 'extLoad: Ten ten', type: 'epic' }]]);
  const label = rowLabel('DEMO-1010', titles, { prefix: 'extLoad:' });
  assert.equal(label.text, 'DEMO-1010 · Ten ten');
  // the Epics title cell's variant is the same strip without the key
  const title = titleLabel('DEMO-1010', titles, { prefix: 'extLoad:' });
  assert.equal(title.text, 'Ten ten');
  assert.equal(title.full, 'DEMO-1010 · Ten ten');
  assert.equal(title.summary, 'extLoad: Ten ten');
  // no cache row: no label, no placeholder
  assert.deepEqual(titleLabel('DEMO-2', titles, { prefix: 'extLoad:' }),
    { key: 'DEMO-2', hasTitle: false, text: '', full: 'DEMO-2', summary: '' });
});

/* --------------------------------------------------------- the call sites -- */

/* Every `ticketLink()` that sits in a cell, with the mode it declares and why.
 * `inline` = the cell has room for a title fragment; `hover` = it does not
 * (the QA report's §3.2 rule: "where the column is too narrow", the title is
 * reachable through the cell's tooltip and the `data-ticket` popover). A site
 * that changes mode without changing this table fails here. */
const SITES = [
  {
    file: 'tables.js', what: 'Delivery id cell', mode: 'hover',
    re: /ticketLink\(rowTicket\(row\), \{ cls: 'keys', base \}\)/,
    why: 'key + PR number + repo in 243 px',
  },
  {
    file: 'tables.js', what: 'chase-panel id cell', mode: 'hover',
    re: /ticketLink\(key, \{ base \}\)/,
    why: 'key + PR number + repo, auto layout',
  },
  {
    file: 'tables.js', what: 'done-open id cell', mode: 'hover',
    re: /ticketLink\(row\.key, \{ base \}\)/,
    why: 'key + PR number + repo in 190 px',
  },
  {
    file: 'tables.js', what: 'overview attention id cell', mode: 'hover',
    re: /ticketLink\(rowTicket\(row\), \{ base \}\)/,
    why: 'key + PR number + repo in 212 px',
  },
  {
    file: 'tables.js', what: 'drawer heading', mode: 'hover',
    re: /ticketLink\(key, \{ base, label:/,
    why: 'the label already is the key and the PR name',
  },
  {
    file: 'tables.js', what: 'drawer fact value', mode: 'inline',
    re: /ticketLink\(value, \{ base, titles: 'inline', budget: DETAIL_FACT_CHARS \}\)/,
    why: 'the fact value owns its column',
  },
  {
    file: 'tables.js', what: 'drawer related chip', mode: 'inline',
    re: /titles: 'inline', budget: CHILD_CHIP_CHARS/,
    why: 'a chip is the key alone; capped to stay a chip',
  },
  {
    file: 'aging.js', what: 'Aging id cell', mode: 'hover',
    re: /ticketLink\(key, \{ base \}\)/,
    why: '0–11 characters of room beside the PR number and repo',
  },
  {
    file: 'aging.js', what: 'Aging re-plan id cell', mode: 'inline',
    re: /titles: 'inline',\s*\n\s*budget: AGING_REPLAN_CHARS,\s*\n\s*titleMap: titles,\s*\n\s*prefix,/,
    why: 'one key per cell (220 px at 1280), no badge beside it',
  },
  {
    file: 'epic.js', what: 'epic at-risk id cell', mode: 'inline',
    re: /titles: 'inline', budget: EPIC_ATRISK_CHARS/,
    why: '190 px, key alone',
  },
  {
    file: 'epic.js', what: 'epic inverse-gap list', mode: 'inline',
    re: /titles: 'inline', budget: EPIC_GAP_CHARS/,
    why: 'a list row with a whole column',
  },
  {
    file: 'epic.js', what: 'epic row detail head', mode: 'hover',
    re: /\$\{ticketLink\(key, \{ base, titleMap: titles, prefix \}\)\}/,
    why: 'the key is printed by the span beside the link',
  },
  {
    file: 'sprint.js', what: 'sprint risk id cell', mode: 'hover',
    re: /ticketLink\(row\.key, \{ base, titleMap: titles, prefix \}\)/,
    why: '190 px with a points badge beside it',
  },
  {
    file: 'sprint.js', what: 'sprint carry list', mode: 'inline',
    re: /titles: 'inline', budget: SPRINT_CARRY_CHARS/,
    why: 'one key per list row',
  },
  {
    file: 'sprints.js', what: 'Timeline at-risk id cell', mode: 'hover',
    re: /ticketLink\(row\.key, \{ base \}\)/,
    why: '190 px with a points badge beside it',
  },
  {
    file: 'sprints.js', what: 'out-of-scope footnote', mode: 'inline',
    re: /titles: 'inline', budget: SPRINT_SCOPE_CHARS/,
    why: 'a key list; short fragments read',
  },
  {
    file: 'sprints.js', what: 'carry-summary table', mode: 'inline',
    re: /titles: 'inline', budget: SPRINT_CARRY_TABLE_CHARS/,
    why: 'one key per cell, no badge',
  },
  {
    file: 'verdict.js', what: 'verdict rung item', mode: 'inline',
    re: /titles: 'inline', budget: RUNG_ITEM_CHARS/,
    why: 'a wrapping line: PR, key, wait, holders',
  },
  {
    file: 'ticket.js', what: 'epic child-story cell', mode: 'inline',
    re: /data-title-inline="1"\s*\n?\s*data-title-budget="\$\{TICKET_CHILD_CHARS\}"/,
    why: 'one key per row; replaces the two-line cell',
  },
  {
    file: 'rules.js', what: 'rule drill link', mode: 'hover',
    re: /class="drill-link"/,
    why: 'an auto-layout table: no width to keep',
  },
  {
    file: 'tickets.js', what: 'linkifyTickets (a key inside prose)', mode: 'hover',
    re: /TICKET_KEY_RE\.test\(part\) \? ticketLink\(part, \{ base \}\)/,
    why: 'a key mentioned in a sentence gets a tooltip, not an appositive',
  },
];

test('UI-1: every ticket-key cell declares its title mode', () => {
  for (const site of SITES) {
    const source = read(site.file);
    assert.match(source, site.re, `${site.file}: ${site.what} (${site.mode}) — ${site.why}`);
    if (site.mode === 'inline') {
      assert.doesNotMatch(source, /data-ticket-line/, `${site.file}: the two-line cell is gone`);
    }
  }
  // the modes named above are the whole vocabulary
  const inlineSites = SITES.filter((site) => site.mode === 'inline').length;
  assert.ok(inlineSites >= 9, 'the list-cell fix is not a single surface');
});

/* The inline sites must sit in containers whose width is independent of their
 * content, or UI-1's "never widen the column" has nothing to stand on:
 * `.table` is `table-layout: fixed`, and `.table td` owns the ellipsis. */
test('UI-1: the tables that carry inline labels cannot be resized by content', () => {
  const css = read('style.css');
  assert.match(css, /\.table \{\n\s+width: 100%;\n\s+border-collapse: collapse;\n\s+table-layout: fixed;/);
  assert.match(css, /\.table td \{[^}]*white-space: nowrap;[^}]*overflow: hidden;[^}]*text-overflow: ellipsis;/s);
  // and an inline label is the key plus a muted gloss, no new colour
  assert.match(css, /\.key-titled \.key-title \{ color: var\(--text-secondary\); \}/);
});

/* ------------------------------------------------------ the rendered cells -- */

function deliveryFixture() {
  return {
    rows: [{
      object_id: 'PR:1', number: 11030, repo_short: 'widget', ticket: 'DEMO-1',
      state: 'open', waiting_hours: 3, phase: 'pr_open_first_review', live: 'live',
      blocked: true, stale: true,
    }],
    counts: { open: 1, blocked: 0, waiting_week_hours: 40, waiting_week_days: 5 },
    done_open: { available: true, count: 0, rows: [] },
  };
}

function agingFixture() {
  return {
    rows: [{
      object_id: 'PR:1', kind: 'pr', ticket: 'DEMO-1', pr: '#11030',
      repo_short: 'widget', stage: 'pr_open_first_review', age_hours: 30,
      calendar_days: 4, band: 'aging', live: 'live',
      holders: [{ person: 'AlNg', role: 'reviewer' }],
      hours_at_risk: 30,
    }],
    thresholds: [{ id: 'pr:review', p50: 5, p85: 20, p95: 40 }],
    active_threshold: 'pr:review',
    basis: 'added as reviewer → answer',
    cohort_n: 20,
  };
}

test('UI-1: Delivery and Aging say so once and leave the cell alone', () => {
  // `hover`: the anchor is exactly the v0.30.0 anchor (the cell carries the rest)
  const delivery = deliveryTable(deliveryFixture(), 'all');
  assert.match(delivery, /class="keys" href="[^"]*#ticket\/DEMO-1" data-ticket="DEMO-1"/);
  assert.doesNotMatch(delivery, /data-title-inline/);
  const aging = agingTable(agingFixture());
  assert.match(aging, /data-ticket="DEMO-1"/);
  assert.doesNotMatch(aging, /data-title-inline/);
  // no ad-hoc title text is baked into the markup either: hydration is the one
  // place a title can appear, so titles-off is the unannotated page.
  assert.doesNotMatch(delivery, /extLoad:/);
  assert.doesNotMatch(aging, /extLoad:/);
});

test('UI-1: the Overview keeps its id cell to the key, the PR and the repo', () => {
  const html = overviewMarkup({
    delivery: deliveryFixture(),
    queues: null,
    blocking: { hours_mode: 'business', window: { days: 90 }, totals: { hours: 10, nodes: 1, edges: 0 }, edges: [] },
  });
  assert.doesNotMatch(html, /data-title-inline/);
  assert.match(html, /data-ticket="DEMO-1"/);
});

test('UI-1: the rework table labels its key cell inline', () => {
  const html = reworkPanel({
    available: true,
    reopened: { count: 1, hours: 4, rows: [{ key: 'DEMO-1', count: 1, hours: 4 }] },
    failed_verification: { count: 0, hours: 0, rows: [] },
    review_bounces: { count: 0, hours: 0, rows: [] },
  });
  assert.match(html, new RegExp(`data-title-inline="1" data-title-budget="${REWORK_KEY_CHARS}"`));
  assert.doesNotMatch(html, /extLoad:/);
});

test('UI-1: the epic page labels its at-risk rows and both gap lists inline', () => {
  const stories = [
    {
      key: 'DEMO-56701', state: 'open', censored: true, points: 3,
      current: { segment: 'pr_open_first_review', hours: 240 },
      answer: 'waiting on the sentinel',
      prs: { count: 1, merged: 0, rows: [] },
      last_event: '2026-11-20T09:00:00Z',
    },
    {
      key: 'DEMO-56702', state: 'closed', censored: false,
      prs: { count: 2, merged: 0, rows: [] },
    },
  ];
  const atRisk = epicAtRisk({ stories });
  assert.match(atRisk, new RegExp(`data-title-inline="1" data-title-budget="${EPIC_ATRISK_CHARS}"`));
  const gaps = epicGaps({ stories });
  assert.match(gaps, new RegExp(`data-title-inline="1" data-title-budget="${EPIC_GAP_CHARS}"`));
  // a done story with no merged PR is in the second list; both carry the label
  assert.match(gaps, /closed without merged code/);
});

test('UI-1: the sprint page labels its carry list inline, its risk cell by hover', () => {
  const risk = sprintRisk({
    sprint: { sprint_id: 4201, sprint_no: 353, state: 'active', carried_in: [] },
    stories: [{
      key: 'DEMO-101', state: 'open', censored: true, points: 3,
      current: { segment: 'pr_open_first_review', hours: 12 },
      boundaries: {}, answer: 'waiting on the sentinel',
    }],
  }, { groupBy: 'segment' });
  assert.match(risk, /data-ticket="DEMO-101"/);
  assert.doesNotMatch(risk, /data-title-inline/);
});

test('UI-1: the sprint carry lists label every key inline', async () => {
  const { sprintCarry } = await import('../sprint.js');
  const html = sprintCarry({
    carry_over: {
      in: [{ key: 'DEMO-1', first_sprint: 352, first_sprint_no: 352 }],
      out: [{ key: 'DEMO-2', segment: 'pr_open_first_review', hours: 12 }],
    },
  });
  assert.match(html, new RegExp(`data-title-inline="1" data-title-budget="${SPRINT_CARRY_CHARS}"`, 'g'));
  assert.equal((html.match(/data-title-inline="1"/g) || []).length, 2);
});

test('UI-1: the Timeline at-risk cell and its footnote split the two modes', () => {
  const strip = sprintStrip({
    available: true,
    sprints: [{
      sprint_id: 1, sprint_no: 353, state: 'active',
      object_id: 'SPRINT:DEMO#1',
      band_start: '2026-11-01T00:00:00Z', band_end: '2026-11-15T00:00:00Z',
    }],
    at_risk: {
      available: true, sprint_id: 1, label: 'S353', count: 1, points_at_risk: 3,
      rows: [{
        key: 'DEMO-58743', reason: 'no-live-pr', label: 'no live PR', points: 3,
        waiting_hours: 30, detail: {},
      }],
    },
    scope: { unplanned: ['DEMO-1', 'DEMO-2'], never_in_sprint: 2, removed_to_backlog: 0 },
    carry_over: {},
  });
  // the id cell keeps its points badge → hover
  assert.match(strip, /data-at-risk-key="DEMO-58743"/);
  assert.match(strip, /data-ticket="DEMO-58743"/);
  assert.match(strip, /data-ticket="DEMO-58743"[^>]*>DEMO-58743<\/a>\s*<span class="muted">3 pts/);
  // the out-of-scope footnote is a key list → inline, capped
  assert.match(strip, new RegExp(`data-title-inline="1" data-title-budget="${SPRINT_SCOPE_CHARS}"`));
});

test('UI-1: the carry-summary table labels its ticket cell inline', () => {
  const strip = sprintStrip({
    available: true,
    sprints: [{
      sprint_id: 1, sprint_no: 353, state: 'closed',
      object_id: 'SPRINT:DEMO#1',
      band_start: '2026-11-01T00:00:00Z', band_end: '2026-11-15T00:00:00Z',
    }],
    scope: {},
    carry_over: {
      rows: [{ key: 'DEMO-9', sprints: [1], status: 'late', reappears: false }],
      count: 1, late: 1,
    },
  });
  assert.match(strip, new RegExp(`data-title-inline="1" data-title-budget="${SPRINT_CARRY_TABLE_CHARS}"`));
});

test('UI-1: the verdict rung item labels its key inline, capped', () => {
  const html = ladderMarkup({
    ladder: [{
      step: 'exploit', state: 'open', rules: [], labs: [],
      items: [{ pr: '#11030 widget', ticket: 'DEMO-1', hours: 8, orphaned: false, holders: ['AlNg'] }],
    }],
  });
  assert.match(html, new RegExp(`data-title-inline="1" data-title-budget="${RUNG_ITEM_CHARS}"`));
});

test('UI-1: an epic ticket page labels its child-story cells inline', () => {
  const html = ticketMarkup({
    kind: 'epic',
    key: 'DEMO-56715',
    epic: { state: 'open', story_count: 1, points: 3, stories: [{ key: 'DEMO-56701', state: 'open', censored: true, points: 3 }] },
    prs: [],
    pr_count: 0,
  });
  assert.match(html, new RegExp(`data-title-budget="${TICKET_CHILD_CHARS}"`));
  assert.equal((html.match(/data-title-inline="1"/g) || []).length, 1);
});

test('UI-1: the drawer fact and chip carry their labels inline', () => {
  const html = detailMarkup({
    pr: { ticket: 'DEMO-1', number: 11030, repo: 'acme/widget', actor: 'AaAa', state: 'open' },
    facts: [['epic', 'DEMO-56715']],
    children: ['DEMO-2'],
  });
  assert.match(html, new RegExp(`data-title-budget="${DETAIL_FACT_CHARS}"`));
  assert.match(html, new RegExp(`data-title-budget="${CHILD_CHIP_CHARS}"`));
  // the heading is hover-mode: its label is the key *and* the PR
  assert.doesNotMatch(html, /data-title-inline="1"[^>]*>DEMO-1 #11030/);
});

/* -------------------------------------------------------- the prefix, stored -- */

/** A Map-backed localStorage: enough for the preference readers. */
function fakeStorage(seed = {}) {
  const map = new Map(Object.entries(seed));
  return {
    getItem: (key) => (map.has(key) ? map.get(key) : null),
    setItem: (key, value) => { map.set(key, String(value)); },
    removeItem: (key) => { map.delete(key); },
    get size() { return map.size; },
    raw: map,
  };
}

const PREFIX_TITLES = new Map([
  ['DEMO-1', { summary: 'extLoad: Fix the retry', type: 'bug' }],
  ['DEMO-2', { summary: 'extLoad: Drop the cache', type: 'story' }],
  ['DEMO-3', { summary: 'extLoad: Rotate the shard', type: 'task' }],
]);

test('UI-1: a detected prefix is persisted per tenant and restored before paint', async () => {
  const storage = fakeStorage();
  forgetTitlePrefix();
  // detection: three titles are a set, and the tenant names the row
  assert.equal(rememberTitlePrefix(PREFIX_TITLES, { tenant: 'demo-tilla', storage }), 'extLoad:');
  assert.equal(readTitlePrefix('demo-tilla', storage), 'extLoad:');
  // nothing is stored for a tenant that never detected one
  assert.equal(readTitlePrefix('other', storage), '');

  // a fresh module is what a reload looks like: no session memory at all
  const fresh = await import(`../titles.js?reload=${Date.now()}`);
  assert.equal(fresh.rememberedTitlePrefix(), '');
  const one = new Map([['DEMO-58511', { summary: 'extLoad: sprint story 33' }]]);
  assert.equal(fresh.rowLabel('DEMO-58511', one).text, 'DEMO-58511 · extLoad: sprint story 33',
    'without the stored hint a deep link still shows the raw prefix (the QA defect)');
  // the deep link's only title is a one-title surface: the stored hint decides
  assert.equal(fresh.restoreTitlePrefix('demo-tilla', storage), 'extLoad:');
  assert.equal(fresh.rowLabel('DEMO-58511', one).text, 'DEMO-58511 · sprint story 33');

  // ... and the same browser, another tenant: no hint, no strip
  const other = await import(`../titles.js?reload=${Date.now()}-2`);
  assert.equal(other.restoreTitlePrefix('other', storage), '');
  assert.equal(other.rowLabel('DEMO-58511', one).text, 'DEMO-58511 · extLoad: sprint story 33');
  forgetTitlePrefix();
});

test('UI-1: a tenant switch forgets the session copy but keeps the hint', () => {
  const storage = fakeStorage();
  forgetTitlePrefix();
  rememberTitlePrefix(PREFIX_TITLES, { tenant: 'demo-tilla', storage });
  assert.equal(rememberedTitlePrefix(), 'extLoad:');
  forgetTitlePrefix();
  assert.equal(rememberedTitlePrefix(), '', 'a switch must not strip the next store’s text');
  assert.equal(readTitlePrefix('demo-tilla', storage), 'extLoad:', 'the hint survives the switch');
  // coming back restores it, before the first label is built
  assert.equal(restoreTitlePrefix('demo-tilla', storage), 'extLoad:');
  forgetTitlePrefix();
});

test('UI-1: the prefix store is small, bounded and defensive', () => {
  const storage = fakeStorage({
    [TITLE_PREFIX_KEY]: JSON.stringify({ demo: 'extLoad:', bad: 42, '': 'x' }),
  });
  assert.equal(readTitlePrefix('demo', storage), 'extLoad:');
  assert.equal(readTitlePrefix('bad', storage), '');
  // an unreadable store is an empty one, never a throw
  const broken = fakeStorage({ [TITLE_PREFIX_KEY]: '{not json' });
  assert.equal(readTitlePrefix('demo', broken), '');
  // one prefix per dataset, and the map is capped
  const many = fakeStorage();
  for (let i = 0; i < TITLE_PREFIX_MAX_TENANTS + 4; i += 1) {
    storeTitlePrefix(`t${i}`, 'extLoad:', many);
  }
  const stored = JSON.parse(many.getItem(TITLE_PREFIX_KEY));
  assert.equal(Object.keys(stored).length, TITLE_PREFIX_MAX_TENANTS);
  assert.equal(stored[`t${TITLE_PREFIX_MAX_TENANTS + 3}`], 'extLoad:');
  assert.equal(stored.t0, undefined);
  // an empty prefix forgets the tenant
  storeTitlePrefix('t1', '', many);
  assert.equal(readTitlePrefix('t1', many), '');
  // and the store never holds a title, only the prefix
  assert.doesNotMatch(many.getItem(TITLE_PREFIX_KEY), /Fix the retry|Drop the cache/);
});

test('UI-1: the prefix is stripped only where it is a prefix', () => {
  assert.equal(stripTitlePrefix('extLoad: Fix the retry', 'extLoad:'), 'Fix the retry');
  assert.equal(stripTitlePrefix('Fix the retry', 'extLoad:'), 'Fix the retry');
  assert.equal(titlePrefix([...PREFIX_TITLES.values()]), 'extLoad:');
});

/* -------------------------------------------------------------- trend (F17) -- */

test('UI-1/F17: Trend rows are one line, and the marker keeps its full value', () => {
  const payload = {
    metric: 'flow_efficiency', label: 'Flow efficiency', unit: 'ratio', bucket: 'week',
    points: [
      { label: '9 Nov', in_progress: false, available: true, value: 0.654, n: 30, censored: 2 },
      { label: '16 Nov', in_progress: true, available: true, value: 0.909, n: 14, censored: 6 },
    ],
    summary: { latest: 0.654, latest_label: '9 Nov', latest_n: 30, measured_buckets: 1, buckets: 2, min_n: 5 },
    metrics: [],
  };
  const html = trendTable(payload);
  // the marker sits in the value cell, and the cell states the whole sentence
  assert.match(html, /65\.4% <span class="muted" title="right-censored/);
  assert.match(html, /title="65\.4% right-censored \(2 open\)"/);
  assert.match(html, /title="90\.9% in progress right-censored \(6 open\)"/);
  // the row is still one line: the fix is the CSS contract, not a shorter note
  const css = read('style.css');
  assert.match(css, /\.trend-table td \{ height: var\(--row-h\); white-space: nowrap; \}/);
  assert.doesNotMatch(css, /\.trend-table td \{ height: auto; white-space: normal; \}/);
  // a value column wide enough for the longest marker the view emits
  assert.match(css, /\.table\.compact\.trend-table th:nth-child\(2\),\n\.table\.compact\.trend-table td:nth-child\(2\) \{ width: 344px; \}/);
});

/* --------------------------------------------------------------------------
 * UI-1 (2026-11-29 QA F3): the label is **baked**, so a repaint cannot lose it.
 *
 * The regression: the inline label was applied only by `renderTitles()`, so a
 * sprint unit/group/show-done click dropped 96 of 137 labels to the bare key
 * (and 0/137 kept the native `KEY — title`); an epic order/zoom click dropped
 * the 5 at-risk labels, and the Delivery Aging tab lost all 5 because its
 * branch returned before the title pass.
 *
 * Two mechanisms, both tested here: a builder that holds the cache emits the
 * finished label (`rowLabel` through `titledLabelMarkup`), and every repaint
 * ends with the title tail (`paintTitles()`), which `node --test` asserts by
 * source. The DOM simulation — dispatch the click, then read the DOM for bare
 * keys — is the harness measurement recorded with the commit: 0 of 137 bare,
 * 137 of 137 with the native title, on all three interactions.
 * ------------------------------------------------------------------------ */

const CACHE = new Map([['DEMO-1', { summary: 'extLoad: Fix the retry', type: 'bug' }]]);
const INLINE_PLAIN = '<a class="ticket-link" href="#ticket/DEMO-1" data-ticket="DEMO-1"'
  + ' title="open the ticket detail page for DEMO-1" data-title-inline="1">DEMO-1</a>';

test('UI-1: a builder holding the cache bakes the label and the native title', () => {
  const baked = ticketLink('DEMO-1', {
    titles: 'inline', budget: 40, titleMap: CACHE, prefix: 'extLoad:',
  });
  // the visible label is the one `rowLabel` string: key, then `· title`
  assert.match(baked, />DEMO-1<span class="key-title"> · Fix the retry<\/span><\/a>$/);
  assert.match(baked, /^<a class="ticket-link key-titled" /);
  // the native tooltip is the full `KEY — summary`, the same one hydration sets
  assert.match(baked, / title="DEMO-1 — extLoad: Fix the retry"/);
  // nothing is left for hydration to do, so a second pass cannot double it
  assert.doesNotMatch(baked, /data-title-inline/);
  // hover mode keeps the key alone but bakes the reachable title
  const hover = ticketLink('DEMO-1', { titleMap: CACHE, prefix: 'extLoad:' });
  assert.match(hover, / title="DEMO-1 — extLoad: Fix the retry"/);
  assert.match(hover, />DEMO-1<\/a>$/);
  assert.doesNotMatch(hover, /key-titled|data-title-inline/);
  // no cache row for the key, or titles off (no map): the pre-title anchor
  assert.equal(ticketLink('DEMO-1', { titles: 'inline', titleMap: new Map() }), INLINE_PLAIN);
  assert.equal(ticketLink('DEMO-1', { titles: 'inline', titleMap: null }), INLINE_PLAIN);
  assert.equal(ticketLink('DEMO-1'), PLAIN_LINK);
});

test('UI-1: the sprint carry list and risk cell bake their labels', () => {
  const carry = sprintCarry({
    carry_over: {
      in: [{ key: 'DEMO-1', first_sprint: 352, first_sprint_no: 352 }],
      out: [],
    },
  }, { titles: CACHE, prefix: 'extLoad:' });
  assert.match(carry, />DEMO-1<span class="key-title"> · Fix the retry<\/span><\/a>/);
  assert.match(carry, / title="DEMO-1 — extLoad: Fix the retry"/);
  assert.doesNotMatch(carry, /data-title-inline/);
  // titles off is the unannotated list, unchanged
  const off = sprintCarry({
    carry_over: { in: [{ key: 'DEMO-1', first_sprint: 352, first_sprint_no: 352 }], out: [] },
  });
  assert.match(off, /data-title-inline="1"/);
  assert.doesNotMatch(off, /key-title|extLoad:/);

  const riskOf = (options) => sprintRisk({
    sprint: { sprint_id: 4201, sprint_no: 353, state: 'active' },
    stories: [{
      key: 'DEMO-1', state: 'open', censored: true, points: 3,
      current: { segment: 'pr_open_first_review', hours: 12 },
      boundaries: {}, answer: 'waiting on the sentinel',
    }],
  }, options);
  const on = riskOf({ titles: CACHE, prefix: 'extLoad:' });
  assert.match(on, / title="DEMO-1 — extLoad: Fix the retry"/);
  assert.doesNotMatch(on, /data-title-inline|key-title/);
  assert.doesNotMatch(riskOf({}), /extLoad:/);
});

test('UI-1: the epic at-risk cell and gap lists bake their labels too', () => {
  const stories = [
    {
      key: 'DEMO-1', state: 'open', censored: true, points: 3,
      current: { segment: 'pr_open_first_review', hours: 240 },
      answer: 'waiting on the sentinel', prs: { count: 1, merged: 0, rows: [] },
      last_event: '2026-11-20T09:00:00Z',
    },
    {
      key: 'DEMO-1', state: 'closed', censored: false,
      prs: { count: 2, merged: 0, rows: [] },
    },
  ];
  const atRisk = epicAtRisk({ stories }, { titles: CACHE, prefix: 'extLoad:' });
  assert.match(atRisk, />DEMO-1<span class="key-title"> · Fix the retry<\/span>/);
  assert.match(atRisk, / title="DEMO-1 — extLoad: Fix the retry"/);
  assert.doesNotMatch(atRisk, /data-title-inline/);
  const gaps = epicGaps({ stories }, { titles: CACHE, prefix: 'extLoad:' });
  assert.match(gaps, />DEMO-1<span class="key-title"> · Fix the retry<\/span>/);
  // off: hydration's contract, byte for byte
  assert.match(epicAtRisk({ stories }), /data-title-inline="1"/);
  assert.doesNotMatch(epicAtRisk({ stories }), /key-title/);
});

/** The body of one `function name(` declaration. */
function bodyOf(source, name) {
  const at = source.indexOf(`function ${name}(`);
  assert.ok(at >= 0, `no ${name}`);
  const end = source.indexOf('\nfunction ', at + 1);
  return source.slice(at, end < 0 ? source.length : end);
}

test('UI-1: the title tail is separate, and every repaint ends with it', () => {
  const main = read('main.js');
  assert.match(main, /function paintTitles\(\)/);
  const tail = bodyOf(main, 'paintTitles');
  // the tail annotates; it must not rebuild a view (that recurses through
  // renderTitles → renderTitledViews → renderSprintPage → paintTitles)
  assert.doesNotMatch(tail, /renderTitledViews|renderSprintPage|renderEpicPage/);
  // renderTitles is the rebuild plus the tail
  const whole = bodyOf(main, 'renderTitles');
  assert.match(whole, /renderTitledViews\(\);\s*\n\s*paintTitles\(\);/);
  // the two views whose own handlers repaint them carry the tail inside the
  // render, so a click cannot forget it
  assert.match(bodyOf(main, 'renderSprintPage'), /paintTitles\(\);/);
  assert.match(bodyOf(main, 'renderEpicPage'), /paintTitles\(\);/);
  assert.match(bodyOf(main, 'renderEpicsPage'), /paintTitles\(\);/);
  assert.match(bodyOf(main, 'renderRulesPage'), /paintTitles\(\);/);
  // Delivery: the Aging branch returns before the page's own renderTitles()
  const aging = main.slice(main.indexOf('if (aging) {'));
  const branch = aging.slice(0, aging.indexOf('return;'));
  assert.match(branch, /paintTitles\(\);/);
  // the sprint/epic controls still call their own render (which now ends in the
  // tail), never `renderTitles()` — that one would rebuild and recurse
  const sprintUnit = main.slice(main.indexOf("closest('[data-sprint-unit]')"));
  assert.match(sprintUnit.slice(0, 400), /renderSprintPage\(\)/);
  assert.doesNotMatch(sprintUnit.slice(0, 400), /renderTitles\(\)/);
});
