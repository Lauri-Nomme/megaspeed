/* prd/89 — UI conformance: the eight defects a manual review caught.
 *
 * Every rule in docs/ui-rules.md names its test, and these are the ones for the
 * defects that shipped because no test existed:
 *
 *   UI-1  a key never appears without its title — `titlePrefix`, `rowLabel`,
 *         the Gantt's clipped `<text>`, the epic head, the Epics-index cell,
 *         and titles-off being byte-identical to the pre-89 markup;
 *   UI-2  one location bar — `yahPath`'s epic/sprint entity level, plus a
 *         source guard that no view module renders a `← …` backlink;
 *   UI-3  values on every visual — one hit target per burn-up point, one text
 *         line per point, a `<title>` on every Gantt mark;
 *   UI-4  sortable and typed — `DEMO-9 < DEMO-10`, `aria-sort` toggling;
 *   UI-5  every toggle shows its state — the `on` class *and* a rule that
 *         paints it (the harness measures the computed background).
 *
 * Run: node --disable-warning=MODULE_TYPELESS_PACKAGE_JSON --test app/test/
 */
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, readdirSync } from 'node:fs';

import {
  LABEL_ELLIPSIS, clipLabel, forgetTitlePrefix, rememberedTitlePrefix,
  rememberTitlePrefix, rowLabel, stripTitlePrefix, titlePrefix,
} from '../titles.js';
import {
  GANTT_LABEL_CHARS, GANTT_LABEL_CHAR_PX, GANTT_LABEL_CHARS_TITLED,
  GANTT_LABEL_WIDTH, GANTT_LABEL_WIDTH_TITLED, GANTT_PLOT_MIN_SHARE,
  GANTT_TITLE_MIN_CHARS, GANTT_WIDTH, ganttGeometry, ganttMarkup, ganttText,
} from '../gantt.js';
import {
  PORTFOLIO_DIRS, epicBurnup, epicGantt, epicHead, epicMarkup, nextSortState,
  portfolioMarkup, portfolioRows,
} from '../epic.js';
import {
  burnupPoints, burnupSeries, sprintBurnup, sprintGantt, sprintGanttGeometry,
  sprintMarkup, sprintScopeStrip,
} from '../sprint.js';
import { yahPath } from '../yah.js';
import { compareTicketKeys, keyParts, sortByKey } from '../keys.js';

const APP = new URL('../', import.meta.url);
const read = (path) => readFileSync(new URL(path, APP), 'utf8');
const readApp = (file) => read(file);

const NOW = Date.parse('2026-11-22T05:00:00Z');
const DAY = 24 * 60 * 60 * 1000;

/* ------------------------------------------------------------------ UI-1 -- */

/* 0/1/N titles, no common prefix, a prefix that is the whole title, a prefix
 * without a delimiter. */
test('UI-1: titlePrefix finds the longest shared prefix, and nothing else', () => {
  assert.equal(titlePrefix([]), '');
  assert.equal(titlePrefix(null), '');
  assert.equal(titlePrefix(['']), '');

  // one title: its own prefix is the shared one
  assert.equal(titlePrefix(['extLoad: Fix the retry']), 'extLoad:');
  // N titles with the same prefix, in the shape the cache holds
  const many = new Map([
    ['DEMO-1', { summary: 'extLoad: Fix the retry', type: 'bug' }],
    ['DEMO-2', { summary: 'extLoad: Drop the cache', type: 'story' }],
    ['DEMO-3', { summary: 'extLoad: Rotate the shard', type: 'task' }],
  ]);
  assert.equal(titlePrefix(many), 'extLoad:');
  // the same rows as an array (`[...map]` / a Jira export)
  assert.equal(titlePrefix([...many.values()]), 'extLoad:');
  assert.equal(titlePrefix([...many.entries()]), 'extLoad:');

  // no common prefix at all
  assert.equal(titlePrefix(['Fix the retry', 'Drop the cache']), '');
  // a prefix without one of the four delimiters is not a prefix
  assert.equal(titlePrefix(['extLoad fix the retry', 'extLoad drop the cache']), '');
  // a prefix that is the whole title leaves nothing to strip
  assert.equal(titlePrefix(['extLoad:', 'extLoad:']), '');
  assert.equal(titlePrefix(['extLoad:']), '');
  // 3 characters including the delimiter is the minimum
  assert.equal(titlePrefix(['a: one', 'a: two']), '');
  assert.equal(titlePrefix(['ab: one', 'ab: two']), 'ab:');
  assert.equal(titlePrefix(['abc: one', 'abc: two']), 'abc:');
  // an en/em dash is a delimiter too
  assert.equal(titlePrefix(['Loader — fix it', 'Loader — ship it']), 'Loader —');
});

test('UI-1: the prefix threshold is 60 % of the visible titles', () => {
  const shared = (n, total) => {
    const list = [];
    for (let index = 0; index < n; index += 1) list.push(`extLoad: story ${index}`);
    for (let index = n; index < total; index += 1) list.push(`Unrelated work ${index}`);
    return titlePrefix(list);
  };
  // 3 of 5 = 60 % — shared, so stripped
  assert.equal(shared(3, 5), 'extLoad:');
  // 2 of 5 = 40 % — not shared, so the prefix is not a property of the page
  assert.equal(shared(2, 5), '');
  assert.equal(shared(4, 5), 'extLoad:');
  // stripTitlePrefix is the one place the prefix is removed
  assert.equal(stripTitlePrefix('extLoad: Fix the retry', 'extLoad:'), 'Fix the retry');
  assert.equal(stripTitlePrefix('Anything else', 'extLoad:'), 'Anything else');
  assert.equal(stripTitlePrefix('  extLoad:  spaced  ', 'extLoad:'), 'spaced');
});

test('UI-1: rowLabel is `KEY · title`, clipped to the budget it always had', () => {
  const titles = new Map([['DEMO-56715', { summary: 'extLoad: Extend the loader', type: 'epic' }]]);
  const full = rowLabel('DEMO-56715', titles);
  assert.equal(full.hasTitle, true);
  assert.equal(full.text, 'DEMO-56715 · extLoad: Extend the loader');
  assert.equal(full.full, full.text);
  // the prefix is the caller's (computed over the visible set), never per row
  const stripped = rowLabel('DEMO-56715', titles, { prefix: 'extLoad:' });
  assert.equal(stripped.text, 'DEMO-56715 · Extend the loader');

  // clipped: never longer than the budget, and it says so
  const clipped = rowLabel('DEMO-56715', titles, { prefix: 'extLoad:', budget: 16 });
  assert.equal(clipped.clipped, true);
  assert.equal(clipped.text.length, 16);
  assert.ok(clipped.text.startsWith('DEMO-56715 ·'));
  assert.ok(clipped.text.endsWith(LABEL_ELLIPSIS));
  // a short label is not padded or mangled
  assert.equal(clipLabel('short', 16), 'short');
  assert.equal(clipLabel('abcdefghij', 5), 'abcd…');

  // titles off: the key alone, with no annotation and no placeholder
  for (const none of [null, new Map(), {}, []]) {
    const off = rowLabel('DEMO-56715', none, { budget: 16, prefix: 'extLoad:' });
    assert.equal(off.hasTitle, false);
    assert.equal(off.text, 'DEMO-56715');
    assert.equal(off.full, 'DEMO-56715');
  }
});

test('UI-1: a session remembers the prefix a multi-title view detected', () => {
  // 2026-11-29 QA §3.3: the ticket head is a one-title surface, so it never
  // sees the 60 % of a set that detection needs. A multi-title view decides
  // once, and the decision is reused — only where the title starts with it.
  forgetTitlePrefix();
  const one = new Map([['DEMO-58511', { summary: 'extLoad: sprint story 33' }]]);
  // with nothing remembered, a single title is left alone
  assert.equal(rememberedTitlePrefix(), '');
  assert.equal(rowLabel('DEMO-58511', one).text, 'DEMO-58511 · extLoad: sprint story 33');

  // three titles are a set: the shared prefix is detected and remembered
  const many = new Map([
    ['DEMO-1', { summary: 'extLoad: Fix the retry' }],
    ['DEMO-2', { summary: 'extLoad: Drop the cache' }],
    ['DEMO-3', { summary: 'extLoad: Rotate the shard' }],
  ]);
  assert.equal(rememberTitlePrefix(many), 'extLoad:');
  assert.equal(rememberedTitlePrefix(), 'extLoad:');

  // ... and the one-title context now strips it, with a single-title map
  assert.equal(rowLabel('DEMO-58511', one).text, 'DEMO-58511 · sprint story 33');
  // a title that does not start with it is never touched
  const other = new Map([['DEMO-6', { summary: 'Loader — ship it' }]]);
  assert.equal(rowLabel('DEMO-6', other).text, 'DEMO-6 · Loader — ship it');
  // an explicit caller prefix still wins over the remembered one
  assert.equal(
    rowLabel('DEMO-58511', one, { prefix: 'Loader —' }).text,
    'DEMO-58511 · extLoad: sprint story 33',
  );

  // fewer than three titles cannot supply a prefix (a set of one is not a set)
  forgetTitlePrefix();
  assert.equal(rememberTitlePrefix([...one.values()]), '');
  assert.equal(rememberedTitlePrefix(), '');
  // and detection over a set with no shared prefix remembers nothing
  assert.equal(rememberTitlePrefix(['Fix the retry', 'Drop the cache', 'Ship it']), '');
  assert.equal(rememberedTitlePrefix(), '');
  forgetTitlePrefix();
});

/** A story row the Gantt can draw. */
function story(overrides = {}) {
  return {
    key: 'DEMO-1',
    state: 'open',
    points: 3,
    censored: true,
    created: '2026-10-20T09:00:00Z',
    closed: null,
    boundaries: {
      created: '2026-10-20T09:00:00Z',
      ready: '2026-10-22T09:00:00Z',
      sprint: '2026-10-24T09:00:00Z',
      started: '2026-10-26T09:00:00Z',
      pr_open: '2026-10-28T09:00:00Z',
      first_review: '2026-10-30T09:00:00Z',
      approval: null, merged: null, done: null,
    },
    segments: [{ key: 'created_ready', hours: 16 }],
    current: {
      segment: 'pr_open_first_review',
      since: '2026-10-30T09:00:00Z',
      hours: 240,
    },
    prs: { count: 1, merged: 0, rows: [] },
    ...overrides,
  };
}

function epicPayload(overrides = {}) {
  return {
    ok: true,
    key: 'DEMO-56715',
    snapshot: '2026-11-22T05:00:00Z',
    epic: { key: 'DEMO-56715', state: 'open', created: '2026-10-20T09:00:00Z' },
    stories: [
      story({ key: 'DEMO-56701', assignee: 'AaAa' }),
      story({
        key: 'DEMO-56702',
        state: 'closed',
        censored: false,
        closed: '2026-11-10T09:00:00Z',
        boundaries: {
          created: '2026-10-21T09:00:00Z',
          ready: '2026-10-23T09:00:00Z',
          sprint: '2026-10-25T09:00:00Z',
          started: '2026-10-27T09:00:00Z',
          pr_open: '2026-10-29T09:00:00Z',
          first_review: '2026-10-31T09:00:00Z',
          approval: '2026-11-02T09:00:00Z',
          merged: '2026-11-04T09:00:00Z',
          done: '2026-11-10T09:00:00Z',
        },
      }),
    ],
    sprints: [],
    segment_medians: {},
    notes: {},
    ...overrides,
  };
}

function epicTitles() {
  return new Map([
    ['DEMO-56715', { summary: 'extLoad: Extend the loader', type: 'epic' }],
    ['DEMO-56701', { summary: 'extLoad: Fix the retry', type: 'bug' }],
    ['DEMO-56702', { summary: 'extLoad: Drop the cache', type: 'story' }],
  ]);
}

test('UI-1: the titled gutter spends plot width, never page width', () => {
  const payload = epicPayload();
  const off = epicGantt(payload);
  const on = epicGantt(payload, { titles: epicTitles() });
  const window = { from: NOW - 40 * DAY, to: NOW };

  const plain = ganttGeometry({ rows: payload.stories, window, now: NOW });
  const titled = ganttGeometry({ rows: payload.stories, window, now: NOW, titles: epicTitles() });

  // The SVG is the *same size* either way — the card never grows and the page
  // never scrolls. Only the split between gutter and plot moves (prd/89
  // follow-up). The row pitch is untouched.
  assert.equal(plain.width, GANTT_WIDTH);
  assert.equal(titled.width, GANTT_WIDTH);
  assert.equal(titled.height, plain.height);
  assert.equal(titled.rowHeight, plain.rowHeight);

  // Titles off: the gutter the key always had, byte-identical output.
  assert.equal(plain.labelWidth, GANTT_LABEL_WIDTH);
  assert.equal(plain.scale.x0, GANTT_LABEL_WIDTH);
  assert.doesNotMatch(off, /data-ticket/);
  assert.doesNotMatch(off, /gantt-label-clip/);
  assert.doesNotMatch(off, /class="gantt-key titled"/);
  assert.match(off, /<text class="gantt-key" x="6"/);
  assert.equal(off, epicGantt(payload, { titles: new Map() }));

  // Titles on: the gutter grows and the plot still owns ≥ 60 % of the SVG.
  assert.equal(titled.labelWidth, GANTT_LABEL_WIDTH_TITLED);
  const plot = titled.scale.x1 - titled.scale.x0;
  assert.ok(plot >= GANTT_PLOT_MIN_SHARE * titled.width,
    `plot ${plot}px is below ${GANTT_PLOT_MIN_SHARE * 100} % of ${titled.width}px`);
  assert.ok(titled.labelWidth < titled.width * (1 - GANTT_PLOT_MIN_SHARE) + 1);
  // the plot starts where the gutter ends, and the SVG is clipped to it
  assert.equal(titled.scale.x0, GANTT_LABEL_WIDTH_TITLED);
  assert.match(on, new RegExp(`<rect x="0" y="0" width="${GANTT_LABEL_WIDTH_TITLED}"`));

  // the character budget fits *this* gutter too (10.5 px mono, x = 6)
  assert.ok(
    GANTT_LABEL_CHARS * GANTT_LABEL_CHAR_PX <= GANTT_LABEL_WIDTH - 6,
    `${GANTT_LABEL_CHARS} chars at ${GANTT_LABEL_CHAR_PX}px overflows ${GANTT_LABEL_WIDTH}px`,
  );
  assert.ok(
    GANTT_LABEL_CHARS_TITLED * GANTT_LABEL_CHAR_PX <= GANTT_LABEL_WIDTH_TITLED - 6,
    `${GANTT_LABEL_CHARS_TITLED} chars at ${GANTT_LABEL_CHAR_PX}px overflows ${GANTT_LABEL_WIDTH_TITLED}px`,
  );

  // every labelled row carries the key *and* a title fragment, within budget
  const labelled = titled.rows.filter((row) => row.hasTitle);
  assert.equal(labelled.length, payload.stories.length);
  for (const row of labelled) {
    assert.ok(row.label.startsWith(row.key), row.label);
    assert.ok(row.label.length <= GANTT_LABEL_CHARS_TITLED, row.label);
  }
  assert.ok(labelled[0].label.includes('·'));
  // the shared prefix is gone from every row
  for (const row of labelled) assert.doesNotMatch(row.label, /extLoad:/);
  // the full sentence survives for the tooltip
  assert.match(labelled[0].labelFull, /DEMO-56701 · Fix the retry/);

  // the SVG clips the label and makes it the popover's anchor
  const svg = on.match(/<text class="gantt-key titled"[^>]*>.*?<\/text>/g) || [];
  assert.equal(svg.length, payload.stories.length);
  for (const node of svg) {
    assert.match(node, /data-ticket="DEMO-567\d+"/);
    assert.match(node, /clip-path="url\(#gantt-label-clip\)"/);
    assert.match(node, /<title>DEMO-567\d+ · /);
  }
  assert.match(on, /<clipPath id="gantt-label-clip"/);

  // ... and the text alternative is unchanged either way
  assert.equal(
    ganttText(ganttGeometry({ rows: payload.stories, window, now: NOW })),
    ganttText(titled),
  );
});

test('UI-1: an 11-character key still shows a readable title, not a stub', () => {
  // The live keys are 11 characters (`DEMO-567015`); the titled gutter must fit
  // the key, the separator and a real fragment of the title — the whole point of
  // the follow-up. Asserted on the produced *text*, not on a pixel guess.
  const rows = [
    story({ key: 'DEMO-567015' }),
    story({ key: 'DEMO-567016' }),
  ];
  const titles = new Map([
    ['DEMO-567015', { summary: 'extLoad: Extend the loader for the retry path', type: 'epic' }],
    ['DEMO-567016', { summary: 'extLoad: Drop the stale cache on restart', type: 'story' }],
  ]);
  for (const key of rows.map((row) => row.key)) {
    assert.equal(key.length, 11);
  }
  const geometry = ganttGeometry({
    rows, window: { from: NOW - 40 * DAY, to: NOW }, now: NOW, titles,
  });
  const first = geometry.rows[0];
  assert.equal(first.key.length, 11);
  const shown = first.label.slice('DEMO-567015 · '.length);
  const body = shown.endsWith(LABEL_ELLIPSIS) ? shown.slice(0, -1) : shown;
  // the floor the follow-up names ...
  assert.ok(body.length >= 8, `only ${body.length} title characters: ${first.label}`);
  // ... and the budget this gutter is sized for
  assert.ok(body.length >= GANTT_TITLE_MIN_CHARS,
    `only ${body.length} title characters: ${first.label}`);
  assert.equal(body, 'Extend the loader for');
  assert.equal(first.label, 'DEMO-567015 · Extend the loader for…');
  // the prefix is stripped, and both rows get the same treatment
  assert.doesNotMatch(geometry.rows.map((row) => row.label).join('|'), /extLoad:/);
  assert.match(geometry.rows[1].label, /DEMO-567016 · Drop the stale cache/);
  // and the plot is still the majority of the chart
  assert.ok(
    geometry.scale.x1 - geometry.scale.x0 >= GANTT_PLOT_MIN_SHARE * geometry.width,
  );
});

test('UI-1: the sprint Gantt rows carry the title too', () => {
  const payload = sprintPayload();
  const svg = sprintGantt(payload, { titles: sprintTitles() });
  const nodes = svg.match(/<text class="gantt-key titled"[^>]*>.*?<\/text>/g) || [];
  assert.equal(nodes.length, payload.stories.length);
  for (const node of nodes) assert.match(node, /data-ticket="DEMO-10\d"/);
  // titles off: no annotation at all
  assert.doesNotMatch(sprintGantt(payload), /class="gantt-key titled"/);
});

test('UI-1: the epic head shows the key and the title, and nothing when off', () => {
  const payload = epicPayload();
  const on = epicHead(payload, { titles: epicTitles() });
  assert.match(on, /DEMO-56715 · Extend the loader/);
  assert.match(on, /data-ticket="DEMO-56715"/);
  assert.match(on, /title="DEMO-56715 — extLoad: Extend the loader"/);
  assert.match(on, /class="epic-head-title"/);

  const off = epicHead(payload);
  assert.doesNotMatch(off, /epic-head-title/);
  assert.doesNotMatch(off, /data-ticket/);
  // byte-identical: no titles map, an empty map, an empty object
  assert.equal(off, epicHead(payload, { titles: null }));
  assert.equal(off, epicHead(payload, { titles: new Map() }));
  assert.equal(off, epicHead(payload, { titles: {} }));
  assert.match(off, /<h2 class="mono">DEMO-56715<\/h2>/);
  // and the whole page is unaffected when off
  assert.equal(epicMarkup(payload), epicMarkup(payload, { titles: new Map() }));
});

/* ---------------------------------------------------------------- UI-1/4 -- */

function indexPayload() {
  return {
    ok: true,
    count: 4,
    owner_kind_known: false,
    rows: [
      // deliberately out of numeric order: text sorting puts 1010 and 999 wrong
      { key: 'DEMO-1010', state: 'open', stories_done: 1, stories_total: 3, points_done: 2, points_total: 8, oldest_wait_hours: 5 },
      { key: 'DEMO-999', state: 'open', stories_done: 2, stories_total: 4, points_done: 4, points_total: 9, oldest_wait_hours: 50 },
      { key: 'DEMO-9', state: 'done', stories_done: 3, stories_total: 3, points_done: 6, points_total: 6, oldest_wait_hours: null },
      { key: 'DEMO-10', state: 'open', stories_done: 0, stories_total: 2, points_done: 0, points_total: 5, oldest_wait_hours: 12 },
    ],
  };
}

test('UI-1: the portfolio header and its first row line up column for column', () => {
  // 2026-11-29 QA §3.1: the title `<th>` was appended after the four sort
  // headers while the body cell sat at index 1, so `POINTS` showed stories-done
  // and `OLDEST WAIT` showed points. The check that would have caught it: the
  // `<th>` class sequence equals the first row's `<td>` class sequence
  // (ignoring the `num`/`on` modifiers, which describe rendering not identity).
  const titles = new Map([
    ['DEMO-1010', { summary: 'extLoad: portfolio epic 1', type: 'epic' }],
    ['DEMO-999', { summary: 'extLoad: portfolio epic 2', type: 'epic' }],
    ['DEMO-9', { summary: 'extLoad: portfolio epic 3', type: 'epic' }],
    ['DEMO-10', { summary: 'extLoad: portfolio epic 4', type: 'epic' }],
  ]);
  const norm = (raw) => raw.split(/\s+/)
    .filter((cls) => cls && cls !== 'num' && cls !== 'on')
    .join(' ');
  const check = (html, label) => {
    const head = [...html.matchAll(/<th class="([^"]+)"/g)].map((m) => norm(m[1]));
    const body = html.slice(html.indexOf('<tbody>'));
    const firstRow = body.slice(0, body.indexOf('</tr>'));
    const cells = [...firstRow.matchAll(/<td class="([^"]+)"/g)].map((m) => norm(m[1]));
    assert.deepEqual(head, cells, `${label}: a header is over the wrong cell`);
    // the reading order this page promises (no title column when titles are off)
    const titled = head.includes('c-title');
    const owned = head.includes('c-who');
    assert.deepEqual(
      head,
      ['c-key', ...(titled ? ['c-title'] : []), 'c-done', 'c-points', 'c-wait',
        ...(owned ? ['c-who'] : []), 'c-state'],
      `${label}: epic · title · done · points · wait · owner · state`,
    );
  };
  check(portfolioMarkup(indexPayload(), { sort: 'key', titles }), 'titles on');
  check(portfolioMarkup(indexPayload(), { sort: 'trouble' }), 'titles off');
  // an owner column, when the store splits the two owners, keeps the order
  check(
    portfolioMarkup({ ...indexPayload(), owner_kind_known: true }, { sort: 'key', titles }),
    'owner known',
  );
});

test('UI-1: titles off is byte-identical on both store shapes (pre-86 and modern)', () => {
  // prd/86 split assignee from reporter; the epic payload says which shape it is.
  const pre = epicPayload();
  const modern = epicPayload({
    owner_kind_known: true,
    target_known: true,
    epic: {
      key: 'DEMO-56715',
      state: 'open',
      created: '2026-10-20T09:00:00Z',
      owner_kind: 'reporter',
      reporter: 'AaAa',
      target_start: '2026-11-01T09:00:00Z',
      target_end: '2026-12-01T09:00:00Z',
    },
  });
  for (const [name, payload] of [['pre-86', pre], ['modern', modern]]) {
    const off = epicMarkup(payload);
    assert.equal(off, epicMarkup(payload, { titles: null }), name);
    assert.equal(off, epicMarkup(payload, { titles: new Map() }), name);
    assert.doesNotMatch(off, /data-ticket="DEMO-56715"/, name);
    // and turning them on only adds: the same key still leads its row
    const on = epicMarkup(payload, { titles: epicTitles() });
    assert.match(on, /data-ticket="DEMO-56715"/, name);
  }
  const index = indexPayload();
  const modernIndex = { ...index, owner_kind_known: true };
  for (const payload of [index, modernIndex]) {
    assert.equal(portfolioMarkup(payload), portfolioMarkup(payload, { titles: new Map() }));
    assert.doesNotMatch(portfolioMarkup(payload), /c-title/);
  }
});

test('UI-1/UI-4: the Epics index has a title cell, and off is byte-identical', () => {
  const payload = indexPayload();
  const off = portfolioMarkup(payload);
  assert.equal(off, portfolioMarkup(payload, { titles: null }));
  assert.equal(off, portfolioMarkup(payload, { titles: new Map() }));
  assert.doesNotMatch(off, /c-title/);

  const titles = new Map([
    ['DEMO-1010', { summary: 'extLoad: Ten ten', type: 'epic' }],
    ['DEMO-999', { summary: 'extLoad: Nine nine', type: 'epic' }],
    ['DEMO-9', { summary: 'extLoad: Nine', type: 'epic' }],
  ]);
  const on = portfolioMarkup(payload, { titles });
  assert.match(on, /<th class="c-title">title<\/th>/);
  assert.match(on, /<td class="c-title"><span class="epic-title-cell" data-ticket="DEMO-1010"/);
  assert.match(on, /DEMO-1010 · Ten ten/);
  // the shared prefix is stripped once, never per cell — the *shown* text has
  // none, while the native tooltip keeps the full summary (UI-1's rule)
  const shown = [...on.matchAll(/class="epic-title-cell"[^>]*>([^<]*)</g)].map((m) => m[1]);
  assert.equal(shown.length, 3);
  for (const text of shown) assert.doesNotMatch(text, /extLoad:/);
  // 2026-11-29 QA §3.2: the key is the row's *first* cell, so the title cell
  // shows the title only — it used to repeat `DEMO-1010 · Ten ten`.
  for (const text of shown) assert.doesNotMatch(text, /^DEMO-\d+ · /);
  assert.deepEqual(shown.sort(), ['Nine', 'Nine nine', 'Ten ten']);
  // the full `KEY · title` survives for the tooltip (and the popover)
  assert.match(on, /title="DEMO-1010 · Ten ten — extLoad: Ten ten"/);
  // a row with no cached title keeps the key, an empty cell, and its alignment
  assert.equal((on.match(/class="epic-title-cell"/g) || []).length, 3);
  assert.equal((on.match(/<td class="c-title">/g) || []).length, 4);
});

test('UI-4: ticket keys compare by project then integer id', () => {
  assert.deepEqual(keyParts('DEMO-9'), { project: 'DEMO', id: 9, valid: true, raw: 'DEMO-9' });
  assert.ok(compareTicketKeys('DEMO-9', 'DEMO-10') < 0);
  assert.ok(compareTicketKeys('DEMO-999', 'DEMO-1010') < 0);
  assert.ok(compareTicketKeys('DEMO-10', 'DEMO-9') > 0);
  // the project is the first field: DEMO sorts before WIDGET
  assert.ok(compareTicketKeys('DEMO-999', 'WIDGET-1') < 0);
  // identical keys compare equal; a different spelling is the documented
  // raw-text tie-break (total order, never an unstable 0)
  assert.equal(compareTicketKeys('DEMO-9', 'DEMO-9'), 0);
  assert.ok(compareTicketKeys('DEMO-9', 'demo-9') < 0);
  assert.deepEqual(
    sortByKey([{ key: 'DEMO-1010' }, { key: 'DEMO-9' }, { key: 'DEMO-999' }]).map((row) => row.key),
    ['DEMO-9', 'DEMO-999', 'DEMO-1010'],
  );
  // the portfolio's key column uses it, ascending by default
  assert.deepEqual(
    portfolioRows(indexPayload(), 'key').map((row) => row.key),
    ['DEMO-9', 'DEMO-10', 'DEMO-999', 'DEMO-1010'],
  );
  // and descending is the same comparator reversed
  assert.deepEqual(
    portfolioRows(indexPayload(), 'key', { dir: 'desc' }).map((row) => row.key),
    ['DEMO-1010', 'DEMO-999', 'DEMO-10', 'DEMO-9'],
  );
});

test('UI-4: a second click flips aria-sort, a third returns to the default', () => {
  const payload = indexPayload();
  // a new column: its default direction
  let state = nextSortState({ sort: 'trouble', dir: null }, 'key');
  assert.deepEqual(state, { sort: 'key', dir: 'asc' });
  assert.match(portfolioMarkup(payload, state), /<th class="c-key on" aria-sort="ascending">/);
  // second click: flipped
  state = nextSortState(state, 'key');
  assert.deepEqual(state, { sort: 'key', dir: 'desc' });
  assert.match(portfolioMarkup(payload, state), /<th class="c-key on" aria-sort="descending">/);
  assert.deepEqual(
    portfolioRows(payload, state.sort, { dir: state.dir }).map((row) => row.key),
    ['DEMO-1010', 'DEMO-999', 'DEMO-10', 'DEMO-9'],
  );
  // third click: the default order, and the header says so
  state = nextSortState(state, 'key');
  assert.deepEqual(state, { sort: 'trouble', dir: PORTFOLIO_DIRS.trouble });
  // every sortable header is a button whose title states the default
  const html = portfolioMarkup(payload, { sort: 'trouble' });
  for (const column of ['key', 'done', 'points', 'wait']) {
    assert.match(html, new RegExp(`<button type="button" class="sort-btn" data-epic-sort="${column}"`));
  }
  assert.equal((html.match(/aria-sort="none"/g) || []).length, 4);
  assert.match(html, /title="sort by epic — click to sort ascending, then descending \(default: open points × oldest wait\)"/);
});

/* ------------------------------------------------------------------ UI-2 -- */

test('UI-2: the location bar registers the epic and the sprint as levels', () => {
  const epic = yahPath({
    tenant: 'demo-tlla',
    view: 'epics',
    viewLabel: 'Epics',
    entity: { kind: 'epic', key: 'DEMO-56715' },
  });
  assert.deepEqual(epic.map((step) => step.label), ['dataset', 'Epics', 'DEMO-56715']);
  // the first level is the *dataset* level, not the tenant's name twice (UI-6)
  assert.equal(epic[0].href, '/?tenant=demo-tlla&view=overview');
  assert.match(epic[1].href, /view=epics/);
  assert.match(epic[2].href, /view=epic&epic=DEMO-56715/);
  assert.equal(epic[2].level, 'entity');

  const sprint = yahPath({
    tenant: 'demo-tlla',
    view: 'sprint',
    viewLabel: 'Sprint',
    entity: { kind: 'sprint', no: 353, id: 4201 },
  });
  // the sprint's own page names its parent list, never the sprint again: the
  // timeline, whose lens is this sprint (v0.32.1 YAH routing)
  assert.deepEqual(sprint.map((step) => step.label), ['dataset', 'Timeline', 'S353']);
  assert.match(sprint[1].href, /view=timeline&sprint=4201/);
  assert.match(sprint[2].href, /view=sprint&sprint=4201/);
  // the entity level is the current one, so nothing below it is drawn
  assert.equal(sprint[sprint.length - 1].level, 'entity');
  // a malformed entity is no level at all, never a blank segment
  assert.equal(yahPath({ tenant: 'demo-tlla', view: 'epics', entity: { kind: 'epic', key: '' } }).length, 2);
  assert.equal(yahPath({ tenant: 'demo-tlla', view: 'timeline', entity: { kind: 'sprint' } }).length, 2);
});

test('UI-2: no view module renders a `← …` backlink; the shell has exactly the history control', () => {
  const files = readdirSync(APP).filter((file) => file.endsWith('.js') && file !== 'test');
  // comments explain the rule (this repo's `←/→` keyboard note); only emitted
  // markup counts, so comment lines are dropped before the scan.
  const codeOnly = (src) => src.split('\n')
    .filter((line) => !/^\s*(\/\*|\*|\/\/)/.test(line))
    .join('\n');
  for (const file of files) {
    const src = codeOnly(readApp(file));
    // a backlink is the arrow inside a template string the module emits
    for (const match of src.matchAll(/`[^`]*←[^`]*`/g)) {
      assert.fail(`${file} renders a backlink beside the location bar: ${match[0].slice(0, 90)}`);
    }
  }
  // The one ← left is the shell's PRD-48 history control, and it is the only
  // one: the ticket page's `#ticket-back` chip duplicated the YAH's middle
  // level and is gone (2026-11-29 QA §3.4).
  const html = read('index.html');
  const arrows = [...html.matchAll(/←/g)];
  assert.equal(arrows.length, 1, 'exactly one ← in the shell: the PRD-48 history control');
  assert.match(html, /class="history-back" id="history-back"[\s\S]{0,120}←<\/button>/);
  assert.doesNotMatch(html, /id="ticket-back"/);
  // the epic and sprint pages have no back control left in the shell either
  assert.doesNotMatch(html, /id="epic-back"/);
  assert.doesNotMatch(html, /id="sprint-back"/);
});

/* ------------------------------------------------------------------ UI-3 -- */

function sprintTitles() {
  return new Map([
    ['DEMO-101', { summary: 'extLoad: Committed story', type: 'story' }],
    ['DEMO-105', { summary: 'extLoad: Adopted late', type: 'story' }],
    ['DEMO-106', { summary: 'extLoad: Also adopted', type: 'task' }],
  ]);
}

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
    key: 'DEMO-101',
    state: 'open',
    points: 3,
    actor: 'AaAa',
    censored: true,
    created: '2026-10-20T09:00:00Z',
    closed: null,
    boundaries: boundaries(),
    segments: [{ key: 'created_ready', hours: 22 }],
    current: {
      segment: 'pr_open_first_review',
      since: '2026-11-16T09:00:00Z',
      hours: 120,
    },
    prs: { count: 1, merged: 0, rows: [] },
    active_sprint: true,
    at_start: true,
    added: '2026-11-13T01:00:00Z',
    answer: 'Still open in Jira, with the PR open too (right-censored).',
    last_event: '2026-11-20T09:00:00Z',
    ...overrides,
  };
}

function sprintPayload(overrides = {}) {
  return {
    ok: true,
    snapshot: '2026-11-22T05:00:00Z',
    sprint: {
      sprint_id: 4201,
      sprint_no: 353,
      state: 'active',
      open: true,
      start: '2026-11-13T01:00:00Z',
      planned_end: '2026-11-27T16:00:00Z',
      band_end: '2026-11-22T05:00:00Z',
      story_count: 6,
      points: 30,
      committed: 4,
      adopted: 2,
      done_by_end: 2,
      done_points: 9,
      committed_stories: ['DEMO-101', 'DEMO-102', 'DEMO-103', 'DEMO-104'],
    },
    clock: {
      plan_end: '2026-11-27T16:00:00Z',
      day: 9,
      days: 15,
      business_days_left: 4,
    },
    at_risk: { count: 3, points_at_risk: 9 },
    stories: [
      member({ key: 'DEMO-101' }),
      member({
        key: 'DEMO-105',
        at_start: false,
        added: '2026-11-18T09:00:00Z',
        points: 5,
        boundaries: boundaries({ done: '2026-11-20T09:00:00Z' }),
        censored: false,
        outcome: 'by_end',
      }),
      member({
        key: 'DEMO-106',
        at_start: false,
        added: '2026-11-21T09:00:00Z',
        points: 1,
      }),
    ],
    forecast: null,
    carry_over: { in: [], out: [], count_in: 0, count_out: 0 },
    history: { recent: [], all: [] },
    notes: {},
    ...overrides,
  };
}

/* prd/90 (UI-14): the point sentence lists every series with its unit, so the
 * crosshair readout and the `<title>` are the same string. */
const BURNUP_SENTENCE = String.raw`\d{1,2} [A-Z][a-z]{2} · scope \d+ stories`
  + String.raw` · done \d+ of \d+ stories · ideal \d+ stories`;

test('UI-3: the burn-up has one hit target, one text line, one point', () => {
  const payload = sprintPayload();
  const series = burnupSeries(payload, { unit: 'stories' });
  const points = burnupPoints(series);
  assert.ok(points.length >= series.scope.length, 'every scope step is a point');
  // both series at one instant: the sentence the reader gets
  for (const point of points) {
    assert.match(point.text, new RegExp(`^${BURNUP_SENTENCE}$`));
  }
  const html = sprintBurnup(payload);
  const hits = html.match(/class="burnup-hit"/g) || [];
  const lines = (html.match(/data-burnup-lines="(\d+)"/) || [])[1];
  assert.equal(hits.length, points.length);
  assert.equal(Number(lines), points.length);
  assert.match(html, new RegExp(`data-burnup-points="${points.length}"`));
  const pre = html.match(/<pre class="mono">([\s\S]*?)<\/pre>/);
  assert.equal(pre[1].split('\n').length, points.length);

  // every hit target is focusable, labelled and titled with the same sentence
  const targets = html.match(/<circle class="burnup-hit"[^>]*>.*?<\/circle>/g) || [];
  assert.equal(targets.length, points.length);
  for (const target of targets) {
    assert.match(target, /tabindex="0"/);
    assert.match(target, new RegExp(`aria-label="${BURNUP_SENTENCE}"`));
    assert.match(target, new RegExp(`<title>${BURNUP_SENTENCE}<\\/title>`));
    assert.match(target, /pointer-events="all"/);
  }
  // the text table repeats exactly the aria sentences (no second phrasing)
  const aria = targets.map((target) => target.match(/aria-label="([^"]+)"/)[1]);
  assert.deepEqual(pre[1].split('\n'), aria);
});

test('UI-3: the epic burn-up carries its values too', () => {
  const payload = epicPayload();
  const html = epicBurnup(payload);
  const hits = html.match(/class="epic-burnup-hit"/g) || [];
  const lines = (html.match(/data-burnup-lines="(\d+)"/) || [])[1];
  const pre = html.match(/<pre class="mono">([\s\S]*?)<\/pre>/);
  assert.ok(hits.length >= 1);
  assert.equal(Number(lines), hits.length);
  assert.equal(pre[1].split('\n').length, hits.length);
  for (const target of html.match(/<circle class="epic-burnup-hit"[^>]*>.*?<\/circle>/g)) {
    assert.match(target, /tabindex="0"/);
    assert.match(target, /<title>\d{1,2} [A-Z][a-z]{2} · \d+ of \d+ stories<\/title>/);
  }
});

test('UI-3: the scope strip ticks carry a value, on hover and on focus', () => {
  const html = sprintScopeStrip(sprintPayload());
  const ticks = html.match(/<g class="scope-tick"[^>]*>[\s\S]*?<\/g>/g) || [];
  assert.equal(ticks.length, 2);
  for (const tick of ticks) {
    assert.match(tick, /tabindex="0"/);
    assert.match(tick, /role="img"/);
    assert.match(tick, /aria-label="\d{1,2} [A-Z][a-z]{2} · DEMO-10\d adopted · scope \d+"/);
    assert.match(tick, /<title>\d{1,2} [A-Z][a-z]{2} · DEMO-10\d adopted · scope \d+<\/title>/);
  }
  assert.match(html, /18 Nov · DEMO-105 adopted · scope 2/);
});

test('UI-3: every Gantt mark carries a <title>', () => {
  const marks = (svg) => {
    const found = [];
    for (const match of svg.matchAll(
      /<(rect|line|path|circle|polygon)[^>]*class="(gantt-[^"]*)"[^>]*>([\s\S]*?)<\/\1>/g,
    )) {
      found.push({ cls: match[2], body: match[3] });
    }
    return found.filter((mark) => !/gantt-(band|plan|row-bg|tick|hatch|now|axis)/.test(mark.cls));
  };
  const cases = [
    ['the epic page', epicGantt(epicPayload(), { titles: epicTitles() })],
    ['the sprint page', sprintGantt(sprintPayload(), { titles: sprintTitles() })],
  ];
  for (const [name, svg] of cases) {
    const found = marks(svg);
    assert.ok(found.length > 0, `${name} draws no mark`);
    for (const mark of found) {
      assert.match(mark.body, /<title>/, `${name}: ${mark.cls} has no <title>`);
    }
  }
  // the sprint's own marks (lead-in / adoption / future / done tick) are covered
  const sprint = sprintGantt(sprintPayload(), { showDone: true });
  assert.match(sprint, /class="gantt-lead-in"[\s\S]*?<title>/);
  assert.match(sprint, /class="gantt-adopted"[\s\S]*?<title>/);
});

/* ------------------------------------------------------------------ UI-5 -- */

test('UI-5: the titles toggle has a state class and a rule that paints it', () => {
  const main = read('main.js');
  // aria-pressed *and* the class, from one function
  assert.match(main, /button\.setAttribute\('aria-pressed', String\(on\)\)/);
  assert.match(main, /button\.classList\.toggle\('on', on\)/);
  const css = read('style.css');
  const onRule = css.match(/\.titles-toggle\.on \{[^}]*\}/);
  assert.ok(onRule, 'no .titles-toggle.on rule');
  assert.match(onRule[0], /background: var\(--accent-veil\)/);
  assert.match(onRule[0], /border-color: var\(--info-accent\)/);
  // off stays muted, so on and off cannot look alike
  assert.match(css, /\.titles-toggle\[aria-pressed="false"\] \{[^}]*color: var\(--text-tertiary\)/);
  // the audit: theme and density already differ on/off, so they are untouched
  assert.match(css, /\.theme-toggle\[aria-pressed="true"\] \{[^}]*background: var\(--primary-tint-bg\)/);
  assert.match(css, /\.density button\.on \{[^}]*background: var\(--bg-control-active\)/);
});

test('UI-5: the wiring passes the titles into every surface it labels', () => {
  const main = read('main.js');
  // the epic page, its Gantt repaint, the portfolio and the sprint Gantt
  assert.match(main, /titles: state\.titlesEnabled \? state\.titles : null/);
  assert.match(main, /function renderTitledViews\(\)/);
  // the YAH registers the entity (UI-2) rather than a ticket level
  assert.match(main, /entity,/);
  assert.match(main, /kind: 'epic', key: state\.epicKey/);
  // and the sprint page's hand-off no longer points at a backlink
  assert.match(read('index.html'), /id="sprint-body"/);
});

test('UI-1: the sprint page renders with and without titles', () => {
  const payload = sprintPayload();
  const off = sprintMarkup(payload);
  const on = sprintMarkup(payload, { titles: sprintTitles() });
  assert.ok(off.length > 0);
  assert.ok(on.length > off.length);
  assert.match(on, /DEMO-105 · Adopted late/);
  // UI-1: the *visible* label strips the shared prefix. The native tooltip is
  // the raw summary (`KEY — extLoad: …`), which is the documented behaviour
  // hydration has always had (`annotateLabel`), so the guard reads the text
  // with the attribute values removed.
  assert.doesNotMatch(on.replace(/ title="[^"]*"/g, ''), /extLoad:/);
  for (const page of [off, on]) {
    assert.doesNotMatch(page, /undefined|NaN|null/);
  }
  // the burn-up is identical either way: a chart has no key labels
  assert.equal(
    sprintMarkup(payload).match(/class="burnup-hit"/g).length,
    sprintMarkup(payload, { titles: sprintTitles() }).match(/class="burnup-hit"/g).length,
  );
});

test('UI-10: the new title text is clipped in CSS, never widened', () => {
  const css = read('style.css');
  assert.match(css, /\.epic-head-title \{[^}]*text-overflow: ellipsis/s);
  assert.match(css, /\.epic-title-cell \{[^}]*text-overflow: ellipsis/s);
  assert.match(css, /\.epic-title-cell \{[^}]*overflow: hidden/s);
});
