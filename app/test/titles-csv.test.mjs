/* prd/95 § The titles file / § The export — the browser cache as `titles_csv`.
 *
 * The file is the input for the megaspeed plugin's `titles_csv` option, so the
 * header, the sort and the RFC 4180 quoting are a **contract**: these tests
 * assert exact bytes, not just "contains". The panel test drives the real
 * `wireTitlesPanel` click path over a tiny fake DOM and stubs
 * `URL.createObjectURL`, so a download that silently called `fetch` or built
 * the wrong filename would fail.
 *
 * Run with: node --test app/test/
 */
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

import {
  TITLES_CSV_COLUMNS, TITLES_CSV_HEADER, csvField, csvTicketKey, exportTitlesCsv,
  parseCsv, titlesCsvFilename,
} from '../titles.js';
import { memoryStore, mergeTitles, titlesOf } from '../titles-cache.js';
import { titlesMarkup, wireTitlesPanel } from '../titles-panel.js';

const read = (path) => readFileSync(new URL(`../${path}`, import.meta.url), 'utf8');
const PANEL_SOURCE = read('titles-panel.js');

const NOW = Date.UTC(2026, 11, 4, 12, 0, 0); // 2026-12-04

/* ------------------------------------------------------------- the contract */

test('the header is the plugin contract: key,summary,issuetype', () => {
  assert.deepEqual(TITLES_CSV_COLUMNS, ['key', 'summary', 'issuetype']);
  assert.equal(TITLES_CSV_HEADER, 'key,summary,issuetype');
});

test('header + one row per title, sorted by key', () => {
  const file = exportTitlesCsv([
    { key: 'DEMO-2', summary: 'Second', type: 'Story' },
    { key: 'DEMO-10', summary: 'Tenth', type: 'Task' },
    { key: 'DEMO-1', summary: 'First', type: 'Bug' },
  ], { tenant: 'acme', now: NOW });
  assert.equal(file.csv,
    'key,summary,issuetype\n'
    + 'DEMO-1,First,bug\n'
    + 'DEMO-10,Tenth,task\n'
    + 'DEMO-2,Second,story\n');
  assert.equal(file.rows, 3);
  assert.equal(file.skipped, 0);
  // UTF-8, no BOM, \n line endings
  assert.equal(file.csv.charCodeAt(0), 'k'.charCodeAt(0));
  assert.equal(file.csv.includes('\r'), false);
  assert.equal(file.csv.endsWith('\n'), true);
});

test('RFC 4180: comma, quote, newline and all three at once — exact bytes', () => {
  const file = exportTitlesCsv([
    { key: 'DEMO-1', summary: 'queue, retried', type: 'Bug' },
    { key: 'DEMO-2', summary: 'say "hi"', type: 'Story' },
    { key: 'DEMO-3', summary: 'line one\nline two', type: 'Task' },
    { key: 'DEMO-4', summary: 'a, "b"\nc', type: 'Spike' },
  ], { tenant: 'acme', now: NOW });
  assert.equal(file.csv,
    'key,summary,issuetype\n'
    + 'DEMO-1,"queue, retried",bug\n'
    + 'DEMO-2,"say ""hi""",story\n'
    + 'DEMO-3,"line one\nline two",task\n'
    + 'DEMO-4,"a, ""b""\nc",Spike\n');
  // the type is canonical where known and the raw name otherwise
  assert.match(file.csv, /DEMO-4,"a, ""b""\nc",Spike\n$/);
  // "Other" is in the closed vocabulary; an unknown name is not flattened into it
  assert.equal(csvField('Spike'), 'Spike');
  assert.equal(exportTitlesCsv([{ key: 'DEMO-5', summary: 'x', type: 'Other' }]).csv,
    'key,summary,issuetype\nDEMO-5,x,other\n');
});

test('csvField quotes only what RFC 4180 requires', () => {
  assert.equal(csvField('plain'), 'plain');
  assert.equal(csvField('a, b'), '"a, b"');
  assert.equal(csvField('a"b'), '"a""b"');
  assert.equal(csvField('a\nb'), '"a\nb"');
  assert.equal(csvField('a\rb'), '"a\rb"');
  assert.equal(csvField(null), '');
  assert.equal(csvField(0), '0');
});

test('keys are normalised (`STORY:` prefix, lowercase) and a bad key is skipped and counted', () => {
  const file = exportTitlesCsv([
    { key: 'STORY:DEMO-1', summary: 'Story prefixed', type: 'Story' },
    { key: 'demo-2', summary: 'lowercase', type: 'Bug' },
    { key: 'TICKET:DEMO-10', summary: 'Ticket prefixed', type: 'Task' },
    { key: 'DROP TABLE', summary: 'not a key', type: 'Bug' },
    { key: '', summary: 'empty key', type: 'Bug' },
  ], { tenant: 'acme', now: NOW });
  assert.equal(file.rows, 3);
  assert.equal(file.skipped, 2);
  assert.equal(file.csv,
    'key,summary,issuetype\n'
    + 'DEMO-1,Story prefixed,story\n'
    + 'DEMO-10,Ticket prefixed,task\n'
    + 'DEMO-2,lowercase,bug\n');
  assert.equal(csvTicketKey('STORY:DEMO-1'), 'DEMO-1');
  assert.equal(csvTicketKey('demo-1'), 'DEMO-1');
  assert.equal(csvTicketKey('STORY:not a key'), '');
});

test('empty input is the header alone — a valid file, no invented row', () => {
  const file = exportTitlesCsv([], { tenant: 'acme', now: NOW });
  assert.equal(file.csv, 'key,summary,issuetype\n');
  assert.equal(file.rows, 0);
  assert.equal(file.skipped, 0);
  assert.equal(exportTitlesCsv(null).csv, 'key,summary,issuetype\n');
});

test('the exported file parses back through the app’s own CSV reader', () => {
  const rows = [
    { key: 'DEMO-3', summary: 'queue, "retried"\nand done', type: 'Bug' },
    { key: 'STORY:DEMO-1', summary: 'plain', type: 'Story' },
  ];
  const file = exportTitlesCsv(rows, { tenant: 'acme', now: NOW });
  const parsed = parseCsv(file.csv);
  assert.equal(parsed.skipped, 0);
  assert.deepEqual(parsed.rows, [
    { key: 'DEMO-1', summary: 'plain', type: 'story' },
    { key: 'DEMO-3', summary: 'queue, "retried"\nand done', type: 'bug' },
  ]);
});

test('the filename is megaspeed-titles-<tenant>-<YYYYMMDD>.csv, tenant sanitised', () => {
  assert.equal(titlesCsvFilename('acme', NOW), 'megaspeed-titles-acme-20261204.csv');
  assert.equal(titlesCsvFilename('acme/widget one', NOW),
    'megaspeed-titles-acme-widget-one-20261204.csv');
  assert.equal(titlesCsvFilename('../etc/passwd', NOW),
    'megaspeed-titles-etc-passwd-20261204.csv');
  // a Date and a timestamp name the same file; single-digit months/days pad
  assert.equal(titlesCsvFilename('acme', new Date(Date.UTC(2026, 0, 5, 1))),
    'megaspeed-titles-acme-20260105.csv');
  assert.equal(titlesCsvFilename('', NOW), 'megaspeed-titles-dataset-20261204.csv');
  // the export carries the same name it will be downloaded as
  assert.equal(exportTitlesCsv([], { tenant: 'acme', now: NOW }).filename,
    'megaspeed-titles-acme-20261204.csv');
});

/* ------------------------------------------------------------------- panel */

/* A tiny tree: only what `wireTitlesPanel` touches (id lookup, status text,
 * an `<a>` it creates and clicks). No HTML parser — the markup string is
 * asserted separately. */

function fakeElement(doc, tag) {
  const el = {
    ownerDocument: doc,
    tagName: String(tag).toUpperCase(),
    id: '',
    disabled: false,
    textContent: '',
    attrs: {},
    children: [],
    parentElement: null,
    clicked: 0,
    setAttribute(name, value) { this.attrs[String(name)] = String(value); },
    getAttribute(name) { return name in this.attrs ? this.attrs[name] : null; },
    removeAttribute(name) { delete this.attrs[name]; },
    appendChild(child) { child.parentElement = this; this.children.push(child); return child; },
    removeChild(child) {
      const at = this.children.indexOf(child);
      if (at >= 0) this.children.splice(at, 1);
      child.parentElement = null;
      return child;
    },
    click() { this.clicked += 1; },
    closest(selector) {
      if (selector === '[id^="titles-"]') return this.id.startsWith('titles-') ? this : null;
      return null;
    },
  };
  return el;
}

function fakePanel() {
  const doc = { created: [] };
  doc.createElement = (tag) => {
    const el = fakeElement(doc, tag);
    doc.created.push(el);
    return el;
  };
  doc.body = fakeElement(doc, 'body');
  const byId = new Map();
  const root = {
    ownerDocument: doc,
    listeners: {},
    addEventListener(name, fn) { root.listeners[name] = fn; },
    removeEventListener(name) { delete root.listeners[name]; },
    add(id) {
      const el = fakeElement(doc, 'div');
      el.id = id;
      byId.set(id, el);
      el.parentElement = root;
      return el;
    },
    querySelector(selector) {
      return selector.startsWith('#') ? byId.get(selector.slice(1)) || null : null;
    },
  };
  return { doc, root, byId };
}

async function seed(tenant, rows) {
  const store = memoryStore();
  const merged = await mergeTitles(tenant, rows, store, { now: NOW });
  assert.equal(merged.skipped, 0);
  return store;
}

test('the Titles panel renders the export beside the coverage line', () => {
  const html = titlesMarkup({ coverageText: '2 of 4 keys have a title', titleCount: 2 });
  assert.match(html, /id="titles-download-csv"/);
  assert.match(html, /Download titles CSV/);
  assert.match(html, /2 cached titles/);
  // beside the coverage line, in the same row
  assert.match(html, /titles-csv-row[\s\S]*id="titles-coverage"[\s\S]*titles-download-csv/);
  assert.doesNotMatch(html, /id="titles-download-csv"[\s\S]{0,120}\bdisabled\b/);
});

test('an empty cache disables the button with "no titles to export"', async () => {
  const empty = titlesMarkup({ titleCount: 0 });
  assert.match(empty, /no titles to export/);
  assert.match(empty, /id="titles-download-csv"[^>]*\bdisabled\b/);
  assert.doesNotMatch(titlesMarkup({ titleCount: 1 }),
    /id="titles-download-csv"[^>]*\bdisabled\b/);

  // … and the live control re-reads the cache rather than trusting the paint
  const { doc, root } = fakePanel();
  const button = root.add('titles-download-csv');
  const hint = root.add('titles-csv-hint');
  button.disabled = false;
  const panel = wireTitlesPanel(root, {
    store: memoryStore(),
    state: () => ({ tenant: 'acme' }),
    now: () => NOW,
    fetch: () => { throw new Error('the export must not fetch'); },
  });
  assert.equal(await panel.refreshCsv(), 0);
  assert.equal(button.disabled, true);
  assert.equal(hint.textContent, 'no titles to export');
  // a programmatic click on the empty cache writes nothing at all
  await panel.downloadCsv();
  assert.equal(doc.created.length, 0);
  assert.equal(doc.body.children.length, 0);
});

test('the click builds a Blob and an <a download>, and never fetches', async () => {
  const tenant = 'acme';
  const store = await seed(tenant, [
    { key: 'DEMO-1', summary: 'queue, retried', type: 'Bug' },
    { key: 'DEMO-2', summary: 'plain', type: 'Story' },
  ]);
  assert.equal((await titlesOf(tenant, store)).length, 2);

  const { doc, root } = fakePanel();
  const button = root.add('titles-download-csv');
  root.add('titles-csv-hint');
  root.add('titles-export-line');

  let fetches = 0;
  let blobs = [];
  const realCreate = URL.createObjectURL;
  const realRevoke = URL.revokeObjectURL;
  URL.createObjectURL = (blob) => { blobs.push(blob); return 'blob:megaspeed-titles'; };
  URL.revokeObjectURL = () => {};
  try {
    const panel = wireTitlesPanel(root, {
      store,
      state: () => ({ tenant }),
      now: () => NOW,
      fetch: () => { fetches += 1; return Promise.reject(new Error('no network in the export')); },
    });
    assert.equal(await panel.refreshCsv(), 2);
    assert.equal(button.disabled, false);

    // the real delegated handler, exactly as a browser click reaches it
    const file = await root.listeners.click({ target: button });
    assert.equal(file.csv,
      'key,summary,issuetype\n'
      + 'DEMO-1,"queue, retried",bug\n'
      + 'DEMO-2,plain,story\n');
    assert.equal(file.filename, 'megaspeed-titles-acme-20261204.csv');

    // one Blob with the file's bytes, through a stubbed object URL
    assert.equal(blobs.length, 1);
    assert.ok(blobs[0] instanceof Blob);
    assert.equal(blobs[0].type, 'text/csv;charset=utf-8');
    assert.equal(await blobs[0].text(), file.csv);

    // … and one anchor, named by the download attribute, clicked then removed
    const anchor = doc.created.filter((el) => el.tagName === 'A').pop();
    assert.ok(anchor, 'no anchor was created');
    assert.equal(anchor.download, 'megaspeed-titles-acme-20261204.csv');
    assert.equal(anchor.href, 'blob:megaspeed-titles');
    assert.equal(anchor.clicked, 1);
    assert.equal(doc.body.children.length, 0, 'the temporary anchor must be removed');
    assert.equal(doc.body.children.includes(anchor), false);

    // no request anywhere on the path
    assert.equal(fetches, 0);
  } finally {
    URL.createObjectURL = realCreate;
    URL.revokeObjectURL = realRevoke;
  }
});

test('the export path in the panel contains no fetch and no server URL', () => {
  const at = PANEL_SOURCE.indexOf('async function onDownloadCsv');
  const end = PANEL_SOURCE.indexOf('async function onFile', at);
  assert.ok(at > 0 && end > at, 'onDownloadCsv not found');
  const chunk = PANEL_SOURCE.slice(at, end);
  assert.doesNotMatch(chunk, /\bfetch\s*\(/);
  assert.doesNotMatch(chunk, /\/api\//);
  assert.match(chunk, /exportTitlesCsv/);
  assert.match(chunk, /createObjectURL/);
});
