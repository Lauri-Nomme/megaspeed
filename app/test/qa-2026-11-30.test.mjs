/* The 2026-11-30 QA report's P1 fixes (UI-17/UI-18).
 *
 * Three views said one thing about time and drew another:
 *   · Epics ignored the timeframe (71 rows at 1w) — the server now windows the
 *     portfolio by activity and the page states the hidden count
 *     (`epicHiddenNote`), tested against the pure rule in tests/test_epic_page.py;
 *   · Epic / Sprint / Ticket are whole-cycle pages — the timeframe control is
 *     disabled with the reason and `#range` prints the page's own span, tested
 *     here through `pageSpan`;
 *   · the Timeline's story lane number was a mixed row count — the split is
 *     `storyLaneSplitText`, carried by the text twin and the aria-label.
 *
 * main.js is the wired page, not an importable module: the decision functions
 * are extracted from its source and exercised with stubs (the same pattern as
 * the prd/64 and prd/70 guards).
 *
 * Run: node --disable-warning=MODULE_TYPELESS_PACKAGE_JSON --test app/test/
 */
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

import { epicHiddenNote } from '../epic.js';

const MAIN = readFileSync(new URL('../main.js', import.meta.url), 'utf8');

function functionSource(name) {
  const start = MAIN.indexOf(`function ${name}(`);
  assert.ok(start >= 0, `main.js has no function ${name}()`);
  const end = MAIN.indexOf('\n}\n', start);
  assert.ok(end > start, `main.js function ${name}() never closes`);
  return MAIN.slice(start, end + 2);
}

function compile(name, scope = {}) {
  const names = Object.keys(scope);
  const values = names.map((key) => scope[key]);
  return new Function(...names, `${functionSource(name)}; return ${name};`)(...values);
}

const AS_OF = '2026-11-22T05:00:00Z';

/* ------------------------------------------------------- UI-18: Epics -- */

test('UI-18: the portfolio hidden sentence names the count, silent at zero', () => {
  assert.equal(epicHiddenNote(49), '49 epics with no activity in this window hidden');
  assert.equal(epicHiddenNote(1), '1 epic with no activity in this window hidden');
  assert.equal(epicHiddenNote(0), '');
  assert.equal(epicHiddenNote(null), '');
  // the same words the timeline lanes use, so the two pages cannot disagree
  assert.match(epicHiddenNote(2), /with no activity in this window hidden$/);
});

test('UI-18: the Epics fetch carries the timeframe and All asks for no window', () => {
  // the cache key names the timeframe; `All` is the census, not `days=3650`
  assert.match(MAIN, /const key = `epics:\$\{tenant\}:\$\{state\.timeframe\}:\$\{stamp\}`/);
  assert.match(MAIN, /const query = days \? `\?days=\$\{days\}` : ''/);
  assert.match(MAIN, /getJSON\(withTenant\(`\/api\/epics\$\{query\}`\)\)/);
  // the page states the window in the honesty line and the hidden count
  assert.match(MAIN, /with activity in this window/);
  assert.match(MAIN, /const hiddenNote = epicHiddenNote\(hidden\)/);
});

/* -------------------------------------- UI-17: whole-cycle pages ------ */

test('UI-17: an epic, a sprint and a ticket show their own span, not the preset', () => {
  const state = {
    page: 'epic',
    meta: { as_of: AS_OF },
    epic: {
      epic: { created: '2023-06-01T09:00:00Z', closed: '2024-02-01T09:00:00Z' },
      snapshot: AS_OF,
    },
  };
  const run = (fixture) => {
    const fn = compile('pageSpan', {
      state: fixture,
      momentMs: (value) => (value ? Date.parse(value) : null),
    });
    return fn();
  };
  // a closed epic ends at its close
  assert.deepEqual(run(state), {
    start: Date.parse('2023-06-01T09:00:00Z'),
    end: Date.parse('2024-02-01T09:00:00Z'),
  });
  // an open epic runs to the snapshot
  assert.equal(
    run({ ...state, epic: { epic: { created: '2025-01-01T00:00:00Z', closed: null }, snapshot: AS_OF } }).end,
    Date.parse(AS_OF),
  );
  // the active sprint: start → its measured band end (the snapshot)
  assert.deepEqual(run({
    page: 'sprint',
    meta: { as_of: AS_OF },
    sprintData: {
      snapshot: AS_OF,
      sprint: { start: '2026-11-13T01:00:00Z', band_end: AS_OF, end: null, closed: false },
    },
  }), {
    start: Date.parse('2026-11-13T01:00:00Z'),
    end: Date.parse(AS_OF),
  });
  // a closed sprint: start → end, never its planned end
  assert.deepEqual(run({
    page: 'sprint',
    sprintData: {
      snapshot: AS_OF,
      sprint: {
        start: '2026-10-16T01:00:00Z', band_end: '2026-11-18T16:00:00Z',
        end: '2026-11-18T16:00:00Z', closed: true,
      },
    },
  }), {
    start: Date.parse('2026-10-16T01:00:00Z'),
    end: Date.parse('2026-11-18T16:00:00Z'),
  });
  // a ticket: created → closed (or the snapshot while it is open)
  assert.deepEqual(run({
    page: 'ticket',
    meta: { as_of: AS_OF },
    ticket: {
      snapshot: AS_OF,
      story: { created: '2026-05-01T00:00:00Z', closed: '2026-08-01T00:00:00Z' },
    },
  }), {
    start: Date.parse('2026-05-01T00:00:00Z'),
    end: Date.parse('2026-08-01T00:00:00Z'),
  });
  assert.equal(run({ page: 'ticket', ticket: null }), null);
  assert.equal(run({ page: 'overview' }), null);
});

test('UI-17: the whole-cycle control is disabled with the reason', () => {
  assert.match(MAIN, /const WHOLE_CYCLE_PAGES = new Set\(\['epic', 'sprint', 'ticket'\]\)/);
  assert.match(
    MAIN,
    /const WHOLE_CYCLE_REASON =\s*\n?\s*'this view shows the whole cycle; the timeframe does not apply'/,
  );
  const render = functionSource('renderTimeframe');
  assert.match(render, /button\.disabled = cycle/);
  assert.match(render, /button\.title = WHOLE_CYCLE_REASON/);
  assert.match(render, /seg\.title = WHOLE_CYCLE_REASON/);
  assert.match(render, /range\.title = 'the whole cycle this view shows — the timeframe does not apply'/);
  // no preset is pressed on a page that does not query it
  assert.match(render, /const active = !cycle && !custom && button\.dataset\.tf === state\.timeframe/);
});
