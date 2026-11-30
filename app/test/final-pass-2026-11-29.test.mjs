/* The 2026-11-29 final pass — the last five findings, one test per rule.
 *
 * The pass closed:
 *
 *   1. **UI-1** — Delivery → Aging's `#aging-replan` rendered 99 hand-built
 *      `<a class="keys">` anchors with no `data-ticket`, no native title and no
 *      label; 33 of those keys were in the browser's cache, so a third of the
 *      list had a title nothing could reach.
 *   2. **UI-10** — the Overview's People-diagnosis mean-wait cell clipped at
 *      **1600** (≈102 px of `≈7 h 36 min` in 88 px, 5 of 8 rows) — the residue
 *      of the 1280 fit.
 *   3. **UI-8** — two Timeline at-risk rows read `stuck on 0 people` beside a
 *      `—` holder: a count that says "nobody is stuck" next to a real wait.
 *   4. **UI-13** — the Aging tab stated `99 no live PR` three times (the chip
 *      row, the honesty line beside #meta, the re-plan panel's head).
 *   5. **UI-10/15** — an ellipsized cell with no `title` (the rework detail
 *      column), and the Gantt's `now` label hanging 2 px past the frame.
 *
 * The browser numbers behind each (measured from a throwaway server on the
 * worktree, 1280 × 900 and 1600 × 1000, titles cache primed with 33 keys) are
 * recorded with the commit; `node --test` owns the markup and the arithmetic.
 *
 * Run: node --disable-warning=MODULE_TYPELESS_PACKAGE_JSON --test app/test/
 */
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

import { AGING_REPLAN_CHARS, agingMarkup } from '../aging.js';
import { atRiskMarkup } from '../sprints.js';
import { overviewMarkup } from '../tables.js';
import { reworkPanel } from '../rework.js';
import { GANTT_NOW_LABEL_PAD, ganttGeometry, ganttMarkup, nowLabelX } from '../gantt.js';

const read = (path) => readFileSync(new URL(`../${path}`, import.meta.url), 'utf8');

/* ---------------------------------------------------------------- fixtures -- */

const HOLDER = (person, hours = 120) => [{ person, role: 'owner', hours }];

function block() {
  return {
    id: 'story_cycle', p50: 90, p75: 104, p85: 120, p95: 172,
    n: 40, min_n: 20, available: true,
    source: 'self-calibrated', source_label: 'self-calibrated (p85 of 40 stories)',
    basis: 'holder-priced, business hours',
  };
}

function storyRow(id, { live = 'dead', hours = 400 } = {}) {
  return {
    kind: 'story', object_id: `STORY:${id}`, ticket: id, key: id, pr: null,
    stage: 'cycle', age_hours: hours, calendar_days: Math.round(hours / 8),
    band: 'very_old', multiple: hours / 120, cohort_n: 40,
    holder: HOLDER('LaNo'), live, open_prs: [], dependents: 0, hours_at_risk: 0,
    href: `#ticket/${id}`, basis: 'story cycle',
  };
}

function replanItem(id, { live = 'dead' } = {}) {
  return {
    object_id: `STORY:${id}`, kind: 'story', ticket: id, pr: null, age_hours: 400,
    reason: 'no open PR and no human event for 10 business days',
    holder: HOLDER('LaNo'), live, href: `#ticket/${id}`,
  };
}

function agingPayload({ rows = [], replan = [] } = {}) {
  return {
    ok: true, kind: 'story', stage: 'cycle', active_threshold: 'story_cycle',
    thresholds: [block()], rows,
    counts: {
      open: rows.length, live: rows.filter((row) => row.live === 'live').length,
      dead: rows.filter((row) => row.live === 'dead').length,
      no_live_pr: replan.length, over_p50: 0, over_p85: 0, over_p95: 0,
      insufficient: 0, chase: 0, min_n: 20,
    },
    hidden: { outside_window: 0, no_live_pr: 0, total: 0, note: null },
    window: { start: '2026-08-24T00:14:11Z', end: '2026-11-22T00:14:11Z' },
    story_stages: ['cycle', 'in_progress'],
    feed: {
      chase: [], items: [], replan, hours_at_risk: 0,
      threshold_source: 'p85 of 40 stories (120 h)', threshold_hours: 120,
    },
  };
}

/** The rows inside `#aging-replan`, so a count cannot pick up another table. */
function replanSection(html) {
  const at = html.indexOf('id="aging-replan"');
  assert.ok(at > 0, 'the re-plan section did not render');
  return html.slice(at);
}

/* ------------------------------------------------------------------- UI-1 -- */

const CACHE = new Map([
  ['DEMO-101', { summary: 'extLoad: Fix the retry', type: 'bug' }],
  ['DEMO-102', { summary: 'extLoad: Drop the cache', type: 'story' }],
  ['DEMO-103', { summary: 'extLoad: Rotate the shard', type: 'task' }],
]);

test('UI-1: every re-plan anchor carries `data-ticket`, and a cached key its title', () => {
  const replan = [101, 102, 103, 104, 105, 106].map((number) => replanItem(`DEMO-${number}`));
  const html = agingMarkup(agingPayload({ replan }), { titles: CACHE, prefix: 'extLoad:' });
  const section = replanSection(html);

  // six items, six anchors — and every one is the shared doorway, so the
  // popover and the title hydrator can both key on it
  assert.equal((section.match(/data-replan=/g) || []).length, 6);
  assert.equal((section.match(/<a class="keys[^"]*" href="[^"]*#ticket\/DEMO-10\d"/g) || []).length, 6);
  assert.equal((section.match(/data-ticket="DEMO-10\d"/g) || []).length, 6);

  // the cached keys are exactly the titled ones — the pre-fix markup had 0 of 6
  const cached = [...CACHE.keys()];
  assert.equal((section.match(/title="DEMO-10\d — extLoad:/g) || []).length, cached.length);
  assert.equal((section.match(/class="key-title"/g) || []).length, cached.length);

  // the label is `KEY · title` with the page's prefix stripped, not `extLoad:`
  assert.match(section, /DEMO-101<span class="key-title"> · Fix the retry<\/span>/);
  assert.doesNotMatch(section, / · extLoad:/);
  // an uncached key keeps the bare key: nothing is invented for it
  assert.match(section, /data-ticket="DEMO-106"[^>]*>DEMO-106<\/a>/);
});

test('UI-1: titles off is the unannotated re-plan list, byte for byte', () => {
  const replan = [101, 102].map((number) => replanItem(`DEMO-${number}`));
  const html = agingMarkup(agingPayload({ replan }));
  const section = replanSection(html);
  // no summary text, no baked label — the anchor hydration would have written
  assert.doesNotMatch(section, /extLoad:|key-title/);
  assert.match(section, /data-ticket="DEMO-101" title="open the ticket detail page for DEMO-101" data-title-inline="1" data-title-budget="\d+">DEMO-101<\/a>/);
  // and the hand-built anchor is gone from the module for good
  assert.doesNotMatch(read('aging.js'), /<a class="keys" href=/);
  assert.match(read('aging.js'), /titles: 'inline',\s*\n\s*budget: AGING_REPLAN_CHARS/);
  assert.equal(AGING_REPLAN_CHARS, 26);
});

/* ------------------------------------------------------------------ UI-10 -- */

function streamOf(id, hours, diagnosis = 'healthy') {
  return {
    id,
    role: 'person',
    people: [id],
    summary: {
      diagnosis, mean_wip: 1.2, mean_wait_hours: hours, throughput_per_day: 0.4,
      items: 20, peak_wip: 3,
    },
  };
}

test('UI-10: the People-diagnosis mean wait is sized for its widest value', () => {
  // the widest value the store writes: ≈7 h 36 min, measured at 102 px with the
  // cell's own padding, inside a declared 88 px — 5 of 8 rows clipped at 1600
  const streams = [
    streamOf('ViTa', 49), streamOf('MaRa', 24), streamOf('AlKr', 7.6),
    streamOf('FuSu', 7.4), streamOf('JaKu', 6.5), streamOf('MiMe', 5.9),
    streamOf('LaNo', 3.5), streamOf('YeAk', 2),
  ];
  const html = overviewMarkup({
    delivery: { counts: { open: 0, blocked: 0, oldest_waiting: 0 }, rows: [] },
    queues: { level: 'person', streams },
  });
  const cells = [...html.matchAll(/<td class="c-dur num" data-label="mean wait"[^>]*>([^<]*)<\/td>/g)];
  assert.equal(cells.length, 8);
  // every mean-wait cell states its own full value, so the column's ellipsis
  // (at any viewport) can never take the number away
  for (const cell of cells) {
    assert.match(cell[0], / title="≈[^"]* mean queue wait/);
  }
  // the declared width holds the widest of those values — see inspect: 102 px
  const css = read('style.css');
  const dur = /\.panel \.table\.diagnosis \.c-dur \{ width: (\d+)px; \}/.exec(css);
  assert.ok(dur, 'the diagnosis number column declares no width');
  assert.ok(Number(dur[1]) >= 102, `${dur[1]} px is narrower than the widest value (102 px)`);
});

/* ------------------------------------------------------------------- UI-8 -- */

test('UI-8: a stuck row with no holder says so in words, never `0 people` and a dash', () => {
  const html = atRiskMarkup({
    at_risk: {
      available: true, sprint_id: 1, sprint_no: 353, count: 3, points_at_risk: 9,
      done_by_end: 2, stories: 6,
      rows: [
        { key: 'DEMO-1', reason: 'stuck-on', who: [], points: 3, waiting_hours: 30, detail: { prs: [11088] } },
        { key: 'DEMO-2', reason: 'stuck-on', who: ['FrMo'], points: 2, waiting_hours: 20, detail: { prs: [11089] } },
        { key: 'DEMO-3', reason: 'stuck-on', who: ['FrMo', 'AlNg'], points: 1, waiting_hours: 10, detail: { prs: [11090] } },
      ],
      basis: 'the active sprint’s not-delivered stories',
    },
  }, { base: '' });

  assert.doesNotMatch(html, /stuck on 0 people/);
  // the reason and the holder both say the honest state, and the dash is gone
  assert.match(html, /data-at-risk-key="DEMO-1"[\s\S]*?>unassigned<\/span>/);
  assert.match(html, /data-at-risk-key="DEMO-1"[\s\S]*?<td class="c-who" data-label="who owes">no reviewer named<\/td>/);
  assert.doesNotMatch(html, /data-at-risk-key="DEMO-1"[\s\S]*?<td class="c-who"[^>]*>—<\/td>/);
  // a named holder and a named set are unchanged
  assert.match(html, /stuck on FrMo/);
  assert.match(html, /stuck on 2 people/);
});

/* ------------------------------------------------------------------ UI-13 -- */

test('UI-13: the Aging tab states its no-live-PR population once, in its own panel', () => {
  const replan = Array.from({ length: 7 }, (_, index) => replanItem(`DEMO-${200 + index}`));
  const html = agingMarkup(agingPayload({
    rows: [storyRow('DEMO-201', { live: 'live' })],
    replan,
  }));
  // UI-13/UI-21 (2026-12-01 QA §6.9): the chip counts every row the tab draws
  // — the ranked live list plus the re-plan tail — and names the split, so the
  // badge and the body cannot disagree (this assertion read `1 open` while the
  // chip counted the ranked list alone).
  assert.match(html, /data-aging-counts>8 open · 7 in re-plan · 0 past p85/);
  assert.doesNotMatch(html, /data-aging-counts>[^<]*no live PR/);
  // the panel that owns the list states it — once on the page
  assert.equal((html.match(/7 items not waiting on a nudge/g) || []).length, 1);
  assert.equal((html.match(/not waiting on a nudge/g) || []).length, 1);
  // and the honesty line beside #meta does not restate it either
  const main = read('main.js');
  const branch = main.slice(main.indexOf('if (aging) {'));
  const honesty = branch.slice(0, branch.indexOf('return;'));
  assert.doesNotMatch(honesty, /no live PR/);
  assert.match(honesty, /in flight · \$\{c\.live/);
});

/* -------------------------------------------------------------- UI-10/15 -- */

test('UI-10: an ellipsized cell carries its full value in `title`', () => {
  // the rework detail column is the flexible one: `approved by A + B · closed by
  // C` measured 453 px in 391 px at 1280, and it carried no title at all
  const rework = reworkPanel({
    available: true,
    count: 1,
    hours: 18,
    reopened: { label: 'reopened', count: 0, stories: 0, hours: 0, rows: [] },
    failed_verification: { label: 'failed verification', count: 0, stories: 0, hours: 0, rows: [] },
    review_bounces: { label: 'review bounces', count: 0, stories: 0, hours: 0, rows: [] },
    approved_unmerged: {
      label: 'approved but never merged', count: 1, stories: 1, hours: 18,
      rows: [{
        key: 'DEMO-161', number: 34, repo_short: 'widget', count: 1, hours: 18,
        state: 'declined', approved_by: ['DaKo', 'FrMo', 'LaNo', 'MaRa', 'MiMe'],
        closed_by: 'FuSu', bot_closed: false,
      }],
    },
  });
  assert.match(rework,
    /<td class="c-note" data-label="detail" title="approved by DaKo \+ FrMo \+ LaNo \+ MaRa \+ MiMe · closed by FuSu">/);

  // the Overview's attention cell holds key + PR + repo in 106 px at 1280, so
  // the row's own title ("open PR #… in the drawer") is not the full value
  const overview = overviewMarkup({
    delivery: {
      counts: { open: 1, blocked: 1, oldest_waiting: 1, waiting_week_hours: 40 },
      rows: [{
        object_id: 'PR:1', number: 11030, repo_short: 'widget', ticket: 'DEMO-1',
        state: 'open', waiting_hours: 300, phase: 'review', live: 'live',
        blocked: true, stale: true, tickets: ['DEMO-1'],
      }],
    },
    queues: null,
    blocking: null,
  });
  assert.match(overview, /<td class="c-id" data-label="" title="DEMO-1 #11030 widget">/);

  // and the "Where waits accumulate" row the pass named: `PRs waited for merge
  // after approval` measured 251 px in 222 px at 1280 with no title of its own
  // (the row's title explains the jargon, it is not the cell's value)
  const waits = overviewMarkup({
    delivery: { counts: { open: 0, blocked: 0, oldest_waiting: 0 }, rows: [] },
    queues: null,
    blocking: {
      hours_mode: 'business', window: { days: 90 },
      totals: { hours: 10, nodes: 1, edges: 1 },
      edges: [{ from: 'sentinel', to: 'ready', hours: 10, count: 4 }],
    },
  });
  assert.match(waits,
    /<td class="c-who" data-label="handover" title="PRs waited for merge after approval"><span>PRs waited for merge after approval<\/span><\/td>/);
});

test('UI-10: the Gantt’s `now` label stays inside the frame', () => {
  // the measured failure: the epic's `quarter` zoom ends its window at the
  // snapshot, so the line sits at the frame's right edge and the centred label
  // ran 2 px past it (right 1050 against a frame ending at 1048)
  assert.equal(GANTT_NOW_LABEL_PAD, 12);
  assert.equal(nowLabelX(860, 868), 856, 'the label is pulled inside, the line is not moved');
  assert.equal(nowLabelX(400, 868), 400, 'a label with room keeps the line’s x');
  assert.equal(nowLabelX(0, 868), 0);
  assert.equal(nowLabelX(900, 100), 88, 'a frame narrower than the pad does not go negative');

  const DAY = 86_400_000;
  const from = Date.parse('2026-08-24T00:00:00Z');
  const to = from + 90 * DAY;
  const geometry = ganttGeometry({ rows: [], width: 868, window: { from, to }, now: to });
  // the frame's plot ends at width − 8, which is where the measured line sat
  assert.equal(geometry.now.x, 860);
  const markup = ganttMarkup(geometry);
  const label = /<text class="gantt-now-label" x="([\d.]+)"/.exec(markup);
  assert.ok(label, 'the now label did not render');
  assert.ok(Number(label[1]) <= 868 - GANTT_NOW_LABEL_PAD + 0.1,
    `the label’s x (${label[1]}) is outside the 868 px frame`);
  assert.ok(Number(label[1]) > geometry.now.x - GANTT_NOW_LABEL_PAD - 0.1,
    'the label is pulled inside, not moved with the line');
});
