/* Tests for the titles file and the plugin's registration. */

import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { test } from 'node:test';

import { createTitleSource, normalizeTitleKey, parseCsv, parseTitlesCsv } from '../lib/titles.js';

test('normalizeTitleKey strips the object prefix and validates', () => {
  assert.equal(normalizeTitleKey('DEMO-1'), 'DEMO-1');
  assert.equal(normalizeTitleKey('story:demo-1'), 'DEMO-1');
  assert.equal(normalizeTitleKey('TICKET:DEMO-2'), 'DEMO-2');
  assert.equal(normalizeTitleKey('  demo-3  '), 'DEMO-3');
  assert.equal(normalizeTitleKey('created_ready'), '');
  assert.equal(normalizeTitleKey('DEMO-'), '');
  assert.equal(normalizeTitleKey(''), '');
});

test('parseCsv handles RFC 4180 quoting, doubled quotes and embedded newlines', () => {
  const csv = 'key,summary\nDEMO-1,"one, two"\nDEMO-2,"a ""quote"""\nDEMO-3,"line one\nline two"\n';
  assert.deepEqual(parseCsv(csv), [
    ['key', 'summary'],
    ['DEMO-1', 'one, two'],
    ['DEMO-2', 'a "quote"'],
    ['DEMO-3', 'line one\nline two'],
  ]);
});

test('parseCsv accepts CRLF, a BOM and a trailing record without a newline', () => {
  const csv = '\uFEFFkey,summary\r\nDEMO-1,One\r\nDEMO-2,Two';
  assert.deepEqual(parseCsv(csv), [['key', 'summary'], ['DEMO-1', 'One'], ['DEMO-2', 'Two']]);
});

test('parseTitlesCsv builds a map, skips malformed keys and counts them', () => {
  const parsed = parseTitlesCsv([
    'key,summary,issuetype',
    'DEMO-1,One,story',
    'STORY:DEMO-2,Two,subtask',
    'not-a-key,Three,story',
    ',Four,story',
    'DEMO-5,,story',
    'DEMO-1,One again,story',
  ].join('\n'));
  assert.equal(parsed.map.get('DEMO-1').summary, 'One again', 'last row wins');
  assert.equal(parsed.map.get('DEMO-2').issuetype, 'subtask');
  assert.equal(parsed.rows, 2);
  assert.equal(parsed.skipped, 3, 'bad key, empty key, empty summary');
  assert.equal(parsed.duplicates, 1);
  assert.equal(parsed.error, null);
});

test('a file without key/summary columns is an error with an empty map', () => {
  const parsed = parseTitlesCsv('id,title\n1,One\n');
  assert.equal(parsed.rows, 0);
  assert.equal(parsed.map.size, 0);
  assert.match(parsed.error, /header must be key,summary,issuetype/);
});

test('an empty file is not a map', () => {
  const parsed = parseTitlesCsv('');
  assert.equal(parsed.rows, 0);
  assert.equal(parsed.error, 'empty file');
});

test('unknown columns are ignored and a blank line is not a skipped row', () => {
  const parsed = parseTitlesCsv('key,summary,issuetype,updated\nDEMO-1,One,story,2026-01-01\n\n');
  assert.equal(parsed.rows, 1);
  assert.equal(parsed.skipped, 0);
});

test('createTitleSource reads lazily, re-reads on mtime change, and reports age', async (t) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'megaspeed-titles-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const file = path.join(dir, 'titles.csv');
  fs.writeFileSync(file, 'key,summary,issuetype\nDEMO-1,Old title,story\n');

  let clock = fs.statSync(file).mtimeMs + 1000;
  const source = createTitleSource({ path: file, fs, now: () => clock });
  assert.equal(source.configured, true);
  assert.equal(source.get('DEMO-1').summary, 'Old title');
  assert.equal(source.get('DEMO-999'), undefined);

  clock += 3 * 36e5;
  const before = source.stats();
  assert.ok(before.ageMs >= 3 * 36e5 - 1000);

  fs.writeFileSync(file, 'key,summary,issuetype\nDEMO-1,New title,story\n');
  const future = new Date(Date.now() + 5000);
  fs.utimesSync(file, future, future);
  assert.equal(source.get('DEMO-1').summary, 'New title', 'mtime change wins');

  const missing = createTitleSource({ path: path.join(dir, 'nope.csv'), fs });
  assert.match(missing.stats().error, /not found/);
  const unconfigured = createTitleSource({});
  assert.equal(unconfigured.configured, false);
  assert.match(unconfigured.stats().error, /not configured/);
});
