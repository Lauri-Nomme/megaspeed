/* The copy path as a contract (2026-12-22 exploration, round 3).
 *
 * "Copy as Markdown" is the only way a reader gets these rows out of the page,
 * and nothing tested that the copied table still said what the screen said.
 * Every case is a value the store can legitimately hold, put where the
 * delivery table interpolates it:
 *
 *   - a **pipe** ends a cell and a **newline** ends a row, so either one
 *     silently reshaped the copy: `a|b` in a repository name turned a
 *     6-column row into 7 cells, and `line1\nline2` turned one row into two
 *     so the rest of that row's fields moved under a bogus first cell;
 *   - a measured **zero** impact copied as the em dash UI-8 had already
 *     retired from the screen, so the export said "unknown" for 19 of the 20
 *     live rows while the table beside it said "none";
 *   - a leading '='/'+'/'-'/'@' must survive verbatim: GFM has no cell quoting
 *     to neutralise it with, and the spreadsheet habit of a leading
 *     apostrophe would corrupt a value a reader meant literally.
 *
 * The comparison is mechanical: render the table, read the cell the field
 * lives in, parse the copied pipe table back with the dialect's own escapes
 * undone, and require the two strings to be equal.
 *
 * Run with: node --test app/test/
 */
import test from 'node:test';
import assert from 'node:assert/strict';

import { deliveryMarkdown, deliveryTable } from '../tables.js';
import { mdCell } from '../format.js';

function row(overrides = {}) {
  return {
    object_id: 'PR:demo/web#52',
    repo_short: 'web',
    number: 52,
    ticket: 'DEMO-197',
    tickets: ['DEMO-197'],
    author: 'AlNg',
    state: 'open',
    ball: 'review',
    ball_label: 'review',
    phase: 'review',
    waiting_since: '2026-11-13T12:07:00Z',
    waiting_hours: 200,
    age_hours: 400,
    blocked: false,
    dependents: 0,
    impact_hours: 0,
    commits: 2,
    ...overrides,
  };
}

const HOSTILE = [
  { name: 'a pipe', value: 'a|b', exact: true },
  { name: 'a newline', value: 'line1\nline2', exact: true },
  { name: 'a carriage return', value: 'line1\rline2', exact: true },
  { name: 'a tab', value: 'a\tb', exact: true },
  { name: 'a double quote', value: 'say "hi"', exact: true },
  { name: 'a comma', value: 'a,b', exact: true },
  { name: 'a leading =', value: '=1+1', exact: true },
  { name: 'a leading +', value: '+1', exact: true },
  { name: 'a leading -', value: '-3 d', exact: true },
  { name: 'a leading @', value: '@SUM(A1)', exact: true },
  { name: 'a backslash-pipe', value: 'a\\|b', exact: true },
  { name: 'unicode', value: 'Gruesse \u00b7 \u0394 3 h', exact: true },
  { name: 'an emoji', value: 'ok \u2705 done', exact: true },
  { name: 'right-to-left text', value: '\u05e9\u05dc\u05d5\u05dd', exact: true },
  { name: '5000 characters', value: 'x'.repeat(5000), exact: true },
  { name: 'leading and trailing spaces', value: '  padded  ', exact: false },
];

const ENTITIES = { '&amp;': '&', '&lt;': '<', '&gt;': '>', '&quot;': '"' };

function decode(html) {
  // The HTML parser normalises CRLF and a lone CR to LF before any script sees
  // the text, so the rendered side is compared on the same line endings the
  // copy's `<br>` stands for.
  return html.replace(/\r\n|\r/g, '\n')
    .replace(/[&][a-z]+;/g, (entity) => (Object.prototype.hasOwnProperty.call(ENTITIES, entity) ? ENTITIES[entity] : entity));
}

const stripTags = (html) => decode(html.replace(/<[^>]*>/g, ''));

/** The rendered text of the cell carrying `label` (the table's own data-label). */
function cellByLabel(html, label) {
  const pattern = new RegExp('<td[^>]*data-label="' + label + '"[^>]*>([\\s\\S]*?)</td>');
  const found = html.match(pattern);
  return found ? stripTags(found[1]) : null;
}

/** The rendered text of a span by class, e.g. the repository name. */
function spanByClass(html, cls) {
  const pattern = new RegExp('<span class="' + cls + '">([\\s\\S]*?)</span>');
  const found = html.match(pattern);
  return found ? stripTags(found[1]) : null;
}

/** The pipe table parsed back, with the dialect's own escapes undone. */
function copiedRows(markdown) {
  return markdown.split('\n')
    .filter((line) => line.trim().startsWith('|'))
    // the header's separator, not a data row
    .filter((line) => !/^\|[\s:|-]+\|$/.test(line.trim()))
    .map((line) => {
      let body = line.trim();
      if (body.startsWith('|')) body = body.slice(1);
      if (body.endsWith('|') && !body.endsWith('\\|')) body = body.slice(0, -1);
      const cells = [];
      let current = '';
      for (let i = 0; i < body.length; i += 1) {
        const ch = body[i];
        if (ch === '\\' && (body[i + 1] === '|' || body[i + 1] === '\\')) {
          current += body[i + 1];
          i += 1;
          continue;
        }
        if (ch === '|') { cells.push(current); current = ''; continue; }
        current += ch;
      }
      cells.push(current);
      return cells.map((cell) => cell.trim().replace(/<br>/g, '\n'));
    });
}

const COLUMNS = ['status', 'ticket / PR', 'waiting on', 'since', 'waiting', 'impact'];

test('the copied delivery table parses back to the rendered cells', () => {
  for (const { name, value, exact } of HOSTILE) {
    const data = { rows: [row({ repo_short: value, dependents: 1, impact_hours: 3 })], counts: { all: 1 } };
    const html = deliveryTable(data, 'all');

    const table = copiedRows(deliveryMarkdown(data.rows, 'meta', '', { tab: 'all', counts: { all: 1 } }));
    const header = table[0];
    const copied = table[table.length - 1];
    assert.deepEqual(header, COLUMNS, `${name}: the header names the six columns`);
    assert.equal(copied.length, COLUMNS.length, `${name}: six cells, not ${copied.length}`);

    // the neighbouring fields, compared exactly
    assert.equal(copied[0], cellByLabel(html, 'status'), `${name}: status`);
    assert.equal(copied[2], cellByLabel(html, 'waiting on'), `${name}: waiting on`);
    assert.equal(copied[3], cellByLabel(html, 'waiting since'), `${name}: since`);
    assert.equal(copied[4], cellByLabel(html, 'waiting'), `${name}: waiting`);
    assert.equal(copied[5], cellByLabel(html, 'impact'), `${name}: impact`);

    // the id cell: the link, the number, then the repository exactly as rendered
    const repo = spanByClass(html, 'repo');
    const literal = value.replace(/\r\n|\r/g, '\n');
    // GFM trims a cell and squeezes its runs of whitespace, so a value that is
    // only spaces is compared on its words rather than on its padding.
    const norm = (text) => text.replace(/\s+/g, ' ').trim();
    assert.equal(exact ? repo : norm(repo), exact ? literal : norm(literal),
      `${name}: the rendered repository is the value`);
    const suffix = `#52 ${repo}`;
    assert.ok(exact ? copied[1].endsWith(suffix) : norm(copied[1]).endsWith(norm(suffix)),
      `${name}: the copied id cell ends with "${suffix}", got "${copied[1]}"`);
  }
});

test('a pipe or a newline in a name cannot reshape the copied table', () => {
  const rows = [
    row({ object_id: 'PR:demo/web#1', number: 1, repo_short: 'a|b' }),
    row({ object_id: 'PR:demo/web#2', number: 2, repo_short: 'line1\nline2' }),
    row({ object_id: 'PR:demo/web#3', number: 3, waiting_on: ['Al|Ng'] }),
  ];
  const table = copiedRows(deliveryMarkdown(rows, 'meta', '', { tab: 'all', counts: { all: 3 } }));
  assert.equal(table.length, 4, `a header and three rows, not ${table.length}`);
  assert.equal(table[0].length, 6, 'the header has six columns');
  for (const line of table.slice(1)) {
    assert.equal(line.length, 6, `every copied row has six cells, not ${line.length}`);
  }
  assert.equal(table[1][1], '[DEMO-197](#ticket/DEMO-197) #1 a|b', 'the pipe stayed inside the id cell');
  assert.equal(table[2][1], '[DEMO-197](#ticket/DEMO-197) #2 line1\nline2', 'the two-line name is one cell, with its break');
  assert.equal(table[3][2], 'Al|Ng', 'the pipe stayed inside the holder cell');
});

test('a measured zero impact copies as "none", not as an unknown', () => {
  const nothing = deliveryMarkdown([row({ dependents: 0, impact_hours: 0 })], 'meta');
  assert.equal(copiedRows(nothing).pop().pop(), 'none', 'zero dependents is a measured fact, as the screen says');

  const unknown = deliveryMarkdown([row({ dependents: 2, impact_hours: null })], 'meta');
  assert.equal(copiedRows(unknown).pop().pop(), 'unknown', 'a missing factor is not an estimate');

  const known = deliveryMarkdown([row({ dependents: 2, impact_hours: 3 })], 'meta');
  assert.equal(copiedRows(known).pop().pop(), '\u22483 h', 'a measured estimate keeps its value');
});

test('a null field copies as nothing, never as the word "null"', () => {
  // `esc(null)` renders an empty cell, so the copy owes the same: interpolating
  // the raw value printed "null" in the id column for a row with no repository.
  const html = deliveryTable({ rows: [row({ repo_short: null, number: null })], counts: { all: 1 } }, 'all');
  const copied = copiedRows(deliveryMarkdown([row({ repo_short: null, number: null })], 'meta')).pop();
  assert.equal(spanByClass(html, 'repo'), '', 'the screen shows nothing');
  assert.equal(copied[1], '[DEMO-197](#ticket/DEMO-197) #', 'and so does the copy');
  assert.doesNotMatch(copied.join(' '), /null|undefined/);
});

test('the numeric edges copy as the formatter renders them', () => {
  // zero, a negative, a huge, and the same value twice: all formatter output,
  // so both sides must agree character for character.
  const cases = [
    row({ number: 0, waiting_hours: 0, dependents: 0, impact_hours: 0 }),
    row({ number: -1, waiting_hours: -5, dependents: 1, impact_hours: -2 }),
    row({ number: 2 ** 53, waiting_hours: 1e21, dependents: 1, impact_hours: 1e21 }),
    row({ number: 7, waiting_hours: 200, dependents: 2, impact_hours: 3 }),
  ];
  const data = { rows: cases, counts: { all: cases.length } };
  const html = deliveryTable(data, 'all');
  const copied = copiedRows(deliveryMarkdown(cases, 'meta', '', { tab: 'all', counts: { all: cases.length } })).slice(1);
  const rendered = [...html.matchAll(/<tr tabindex="0"[\s\S]*?<\/tr>/g)].map((match) => match[0]);
  assert.equal(rendered.length, cases.length);
  copied.forEach((cells, index) => {
    assert.equal(cells[4], cellByLabel(rendered[index], 'waiting'), `row ${index}: waiting`);
    assert.equal(cells[5], cellByLabel(rendered[index], 'impact'), `row ${index}: impact`);
  });
  // a duplicated value keeps both rows, and both read the same
  const twin = deliveryMarkdown([cases[3], cases[3]], 'meta', '', { tab: 'all', counts: { all: 2 } });
  const twins = copiedRows(twin).slice(1);
  assert.equal(twins.length, 2, 'a duplicate value is two rows, not one');
  assert.deepEqual(twins[0], twins[1], 'and both copy the same way');
});

test('mdCell escapes the dialect, not the value', () => {
  assert.equal(mdCell('a|b'), 'a\\|b');
  assert.equal(mdCell('a\nb'), 'a<br>b');
  assert.equal(mdCell('a\r\nb'), 'a<br>b');
  assert.equal(mdCell('a\\|b'), 'a\\\\\\|b', 'a backslash is escaped before the pipe');
  assert.equal(mdCell(null), '');
  assert.equal(mdCell(undefined), '');
  assert.equal(mdCell(0), '0');
  assert.equal(mdCell('=1+1'), '=1+1', 'a leading = is data, not a formula');
  assert.equal(mdCell('  padded  '), '  padded  ');
});
