/* prd/91 (UI-15): column widths follow content, not an even split.
 *
 * The 2026-11-29 measurement of `?view=epics` at 1600 × 1000: a 1420 px table
 * split 250 / 250 / 250 / 250 / 250 / 168 while TITLE — the only long content —
 * was ellipsized in all 71 rows. ~630 px of air sat on numbers.
 *
 * These tests hold the replacement budget: the six column widths (the JS map and
 * the stylesheet, which must not drift), TITLE's ≥ 40 % floor at both measured
 * widths, the short header + full `title`/`aria-label` rule, the per-cell
 * `title="N of M stories|points"`, and the character budget the CSS ellipsis
 * boundary implies. Sorting (UI-4) is asserted again here because the headers
 * changed shape.
 *
 * Run: node --disable-warning=MODULE_TYPELESS_PACKAGE_JSON --test app/test/
 */
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

import {
  PORTFOLIO_HEADS, PORTFOLIO_TITLE_CHARS, PORTFOLIO_TITLE_FLOOR, PORTFOLIO_WIDTHS,
  nextSortState, portfolioMarkup, portfolioRows,
} from '../epic.js';
import { compareTicketKeys } from '../keys.js';

const read = (path) => readFileSync(new URL(`../${path}`, import.meta.url), 'utf8');
const CSS = read('style.css');

const SIX = ['key', 'title', 'done', 'points', 'wait', 'state'];

/** The px width a `.epic-table .c-<class>` rule declares, or null. */
function cssWidth(cls) {
  const block = CSS.slice(CSS.indexOf('.epic-table { table-layout: fixed'));
  const match = block.match(new RegExp(
    `\\.epic-table \\.c-${cls}[^{]*\\{[^}]*width:\\s*(\\d+)(?:px|%)`,
  ));
  return match ? Number(match[1]) : null;
}

/** The px sum of the fixed columns; the title column takes the remainder. */
function fixedSum({ owner = false } = {}) {
  const { title, ...fixed } = PORTFOLIO_WIDTHS;
  assert.equal(title, undefined);
  return Object.entries(fixed)
    .filter(([name]) => name !== 'who' || owner)
    .reduce((sum, [, width]) => sum + width, 0);
}

function indexPayload() {
  return {
    ok: true,
    count: 4,
    snapshot: '2026-02-20T12:00:00Z',
    hours_mode: 'business',
    owner_kind_known: false,
    rows: [
      { key: 'DEMO-1', state: 'open', stories_done: 1, stories_total: 10, points_done: 3, points_total: 20, oldest_wait_hours: 40 },
      { key: 'DEMO-2', state: 'done', stories_done: 9, stories_total: 9, points_done: 30, points_total: 30, oldest_wait_hours: null },
      { key: 'DEMO-3', state: 'open', stories_done: 2, stories_total: 4, points_done: 4, points_total: 8, oldest_wait_hours: 200 },
      { key: 'DEMO-4', state: 'wont_do', stories_done: 0, stories_total: 2, points_done: 0, points_total: 5, oldest_wait_hours: null },
    ],
  };
}

/** Three titles: two inside the budget, one over it (the ellipsis boundary). */
const FITS_A = 'Extend the batch loader so a failed shard reports which chunk it dropped and why';
const FITS_B = 'Retry the upload queue on a 503 without duplicating a partially written object';
const OVER = `${'reconciliation delta per tenant on the operations dashboard '.repeat(3)}`.trim();

function titledPayload() {
  return {
    ...indexPayload(),
    rows: [
      { ...indexPayload().rows[0], key: 'DEMO-7' },
      { ...indexPayload().rows[1], key: 'DEMO-8' },
      { ...indexPayload().rows[2], key: 'DEMO-9' },
    ],
  };
}

const TITLES = new Map([
  ['DEMO-7', { summary: FITS_A, type: 'epic' }],
  ['DEMO-8', { summary: FITS_B, type: 'epic' }],
  ['DEMO-9', { summary: OVER, type: 'epic' }],
]);

/* ------------------------------------------------------------ the budget -- */

test('UI-15: the six column classes carry the budget, and the stylesheet agrees', () => {
  // The JS map is the declaration; the stylesheet is the implementation. These
  // two drifting apart is exactly how the even split came back before.
  assert.deepEqual(Object.keys(PORTFOLIO_WIDTHS), ['key', 'done', 'points', 'wait', 'who', 'state']);
  for (const [cls, width] of Object.entries(PORTFOLIO_WIDTHS)) {
    assert.equal(cssWidth(cls), width, `.epic-table .c-${cls} disagrees with PORTFOLIO_WIDTHS`);
  }
  // prd/91's table: EPIC 120, done 95, pts 95, wait 120, state 90.
  assert.equal(PORTFOLIO_WIDTHS.key, 120);
  assert.equal(PORTFOLIO_WIDTHS.done, 95);
  assert.equal(PORTFOLIO_WIDTHS.points, 95);
  assert.equal(PORTFOLIO_WIDTHS.wait, 120);
  assert.equal(PORTFOLIO_WIDTHS.state, 90);
  // TITLE is the flexible one: no px width, it takes the remainder.
  assert.equal(cssWidth('title'), null);
  assert.match(CSS, /\.epic-table \{[^}]*table-layout: fixed/s);
  assert.match(CSS, /\.epic-table \.c-title \{[^}]*width: auto/s);
});

test('UI-15: TITLE keeps ≥ 40 % at 1420 (1600 px) and at a 1024 px table', () => {
  assert.equal(PORTFOLIO_TITLE_FLOOR, 0.4);
  assert.equal(fixedSum(), 520, 'the six-column budget must sum to 520 px');

  const share = (table, options) => (table - fixedSum(options)) / table;

  // The measured table is 1420 px at 1600 × 1000: TITLE = 900 px = 63.4 %.
  assert.equal(1420 - fixedSum(), 900);
  assert.ok(share(1420) >= PORTFOLIO_TITLE_FLOOR);
  assert.ok(Math.abs(share(1420) - 0.634) < 0.005, `1420 gives ${share(1420)}`);

  // prd/91: at 1024 the fixed columns still sum 520 → TITLE 504 = 49 %.
  assert.equal(1024 - fixedSum(), 504);
  assert.ok(share(1024) >= PORTFOLIO_TITLE_FLOOR);

  // The optional owner column (a modern store) is inside the same floor.
  assert.ok(share(1024, { owner: true }) >= PORTFOLIO_TITLE_FLOOR,
    `owner column drops 1024 to ${share(1024, { owner: true })}`);
});

/* ------------------------------------------------- headers and their cells -- */

test('UI-15: every numeric header is short, and its full meaning is in title/aria-label', () => {
  // titles on: the six-column shape the budget is written for
  const html = portfolioMarkup(titledPayload(), { titles: TITLES });
  const headers = [...html.matchAll(/<th class="c-([a-z]+)[^"]*"([^>]*)>/g)];
  assert.deepEqual(headers.map((m) => m[1]), SIX);
  // titles off: the same five sortable headers, no title column
  const untitled = [...portfolioMarkup(indexPayload()).matchAll(/<th class="c-([a-z]+)[^"]*"([^>]*)>/g)];
  assert.deepEqual(untitled.map((m) => m[1]), SIX.filter((cls) => cls !== 'title'));
  const attr = (id) => headers.find((m) => m[1] === id)[2];

  // the short label is what a 95 px column can hold
  assert.equal(PORTFOLIO_HEADS.done.label, 'done');
  assert.equal(PORTFOLIO_HEADS.points.label, 'pts');
  assert.equal(PORTFOLIO_HEADS.wait.label, 'wait');
  assert.match(html, /data-epic-sort="done"[^>]*>done/);
  assert.match(html, /data-epic-sort="points"[^>]*>pts/);
  assert.match(html, /data-epic-sort="wait"[^>]*>wait/);

  // the full meaning is on the header and on the sort button
  for (const [id, full] of [
    ['done', 'stories done / total stories'],
    ['points', 'points done / total points'],
    ['wait', 'oldest current wait'],
  ]) {
    assert.match(attr(id), new RegExp(`aria-label="${full}"`), `${id} header aria-label`);
    assert.match(html, new RegExp(`data-epic-sort="${id}"[^>]*title="sort by ${full} `),
      `${id} button title`);
  }
  // EPIC/TITLE/STATE are unchanged, and only the numerics gained aria-label
  assert.doesNotMatch(attr('key'), /aria-label/);
  assert.match(html, /<th class="c-title">title<\/th>/);
  assert.match(html, /<th class="c-state">state<\/th>/);
});

test('UI-15: every numeric cell says "N of M stories|points" and names the wait clock', () => {
  const html = portfolioMarkup(indexPayload());
  assert.match(html, /<td class="c-done num" title="1 of 10 stories">1\/10<\/td>/);
  assert.match(html, /<td class="c-points num" title="3 of 20 points">3\/20<\/td>/);
  assert.match(html, /<td class="c-done num" title="9 of 9 stories">9\/9<\/td>/);
  // UI-7: the tooltip names the clock the duration is priced in
  assert.match(html, /<td class="c-wait num" title="oldest current wait — [^"]+, business hours">/);
  // a settled epic and an unmeasured one are words, not blanks or dashes
  assert.match(html, /title="settled — all 9 stories done, nothing is waiting">settled</);
  assert.match(html, /title="no open story has a measured wait">no open wait</);
  // the header count and the cell count are the same cells
  assert.equal((html.match(/<td class="c-done num" title=/g) || []).length, 4);
  assert.equal((html.match(/<td class="c-points num" title=/g) || []).length, 4);
});

/* ------------------------------------------------------- the title column -- */

test('UI-15: three long titles — the character budget and the ellipsis boundary', () => {
  const html = portfolioMarkup(titledPayload(), { titles: TITLES });
  const cells = [...html.matchAll(
    /<span class="epic-title-cell" data-ticket="([^"]+)" title="([^"]+)">([^<]*)</g,
  )].map((m) => ({ key: m[1], full: m[2], shown: m[3] }));

  // the prefix strip is per view, so the fixture keeps the whole summary
  assert.equal(cells.length, 3);
  const shown = new Map(cells.map((cell) => [cell.key, cell.shown]));
  assert.equal(shown.get('DEMO-7'), FITS_A);
  assert.equal(shown.get('DEMO-8').length, FITS_B.length);
  assert.equal(shown.get('DEMO-9'), OVER);

  // the character budget: two fit, one is longer than the cell can show
  assert.ok(FITS_A.length <= PORTFOLIO_TITLE_CHARS, `${FITS_A.length} > budget`);
  assert.ok(FITS_B.length <= PORTFOLIO_TITLE_CHARS, `${FITS_B.length} > budget`);
  assert.ok(OVER.length > PORTFOLIO_TITLE_CHARS, `${OVER.length} <= budget`);

  // the budget is the 900 px column at ≈ 5.8 px/char minus the cell's padding
  const titleWidth = 1420 - fixedSum();
  assert.ok(PORTFOLIO_TITLE_CHARS * 5.8 + 20 <= titleWidth,
    'the character budget does not fit the measured column');

  // the ellipsis is CSS at the column edge, never a hand-truncated string:
  // the full text is in the DOM (and in the tooltip) whichever way it renders
  assert.match(html, new RegExp(`title="DEMO-9 · ${OVER} — ${OVER.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}"`));
  assert.doesNotMatch(CSS, /\.epic-table \.c-title \{[^}]*max-width/s);
  assert.doesNotMatch(CSS, /\.epic-title-cell \{[^}]*max-width:\s*\d+ch/s);
  assert.match(CSS, /\.epic-title-cell \{[^}]*max-width: 100%/s);
  assert.match(CSS, /\.epic-title-cell \{[^}]*text-overflow: ellipsis/s);
  assert.match(CSS, /\.epic-title-cell \{[^}]*overflow: hidden/s);
});

test('UI-15: titles off still emits no title column, and the budget does not move', () => {
  const off = portfolioMarkup(titledPayload());
  assert.doesNotMatch(off, /c-title/);
  assert.match(off, /<td class="c-done num" title="1 of 10 stories">/);
});

/* --------------------------------------------------------------- UI-4 ---- */

test('UI-4: the short headers are still buttons that toggle aria-sort', () => {
  const payload = indexPayload();
  const html = portfolioMarkup(payload, { sort: 'done', dir: 'desc' });
  assert.match(html, /<th class="c-done num on" aria-label="stories done \/ total stories" aria-sort="descending">/);
  assert.match(html, /data-epic-sort="done" data-epic-dir="desc" title="[^"]*" *>done ↓<\/button>/);
  // second click: the same header, ascending — never stuck
  const flipped = nextSortState({ sort: 'done', dir: 'desc' }, 'done');
  assert.deepEqual(flipped, { sort: 'done', dir: 'asc' });
  assert.match(portfolioMarkup(payload, flipped),
    /<th class="c-done num on"[^>]*aria-sort="ascending">/);
  // and the typed comparator is untouched: DEMO-9 before DEMO-10
  assert.ok(compareTicketKeys('DEMO-9', 'DEMO-10') < 0);
  assert.deepEqual(
    portfolioRows({
      rows: [{ key: 'DEMO-10' }, { key: 'DEMO-9' }],
    }, 'key').map((row) => row.key),
    ['DEMO-9', 'DEMO-10'],
  );
});
