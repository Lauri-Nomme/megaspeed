/* Hardening pins: the boundaries a byte budget, an allowlist and a redirect
 * live or die by, each one found by mutation testing (the survivor list in the
 * report). Every test here fails on a mutant that shipped green before it:
 *
 *   - `byteLength` measured in UTF-16 units instead of bytes (so every cap in
 *     `client.js` — DIGEST_CAP, RAW_CAP, QUERY_WIRE_CAP — is wrong by the
 *     multibyte ratio of the payload);
 *   - `fitRows` trimming from the head instead of the tail, or treating
 *     "exactly at the cap" as over;
 *   - `redirect: 'error'` weakened to `'follow'`, which turns an allowlisted
 *     read into a request to wherever the 30x points;
 *   - the `/raw` allowlist losing its `$` anchor (a path *suffix* then passes)
 *     or its backslash guard (a backslash survives inside a query string);
 *   - `validateBase` accepting credentials in the base URL;
 *   - `parseTitlesCsv` accepting a header with no `summary` column, where
 *     `record[-1]` silently makes the *last* column the title.
 *
 * No network: the stubs are local `http` servers on 127.0.0.1.
 */

import assert from 'node:assert/strict';
import http from 'node:http';
import { test } from 'node:test';

import { byteLength, fitRows, validateBase } from '../lib/client.js';
import { attachTitles, catalog, rawPath } from '../lib/tools.js';
import { parseTitlesCsv } from '../lib/titles.js';
import { trimServerPayload, QUERY_WIRE_CAP } from '../lib/query.js';

/* ------------------------------------------------------------------ stubs */

/** A server that answers one fixed reply and records every URL it was asked. */
async function stub(reply) {
  const requests = [];
  const server = http.createServer((req, res) => {
    requests.push(req.url);
    res.writeHead(reply.status || 200, { 'content-type': 'application/json' });
    res.end(typeof reply.body === 'string' ? reply.body : JSON.stringify(reply.body || {}));
  });
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const { port } = server.address();
  return {
    url: `http://127.0.0.1:${port}`,
    requests,
    close: () => new Promise((resolve) => server.close(resolve)),
  };
}

function call(tools, name, input = {}) {
  const tool = tools.find((entry) => entry.name === name);
  return tool.execute(input, {});
}

function parse(result) {
  return JSON.parse(result.content);
}

/* --------------------------------------------------------------- byteLength */

test('byteLength counts UTF-8 bytes, not UTF-16 units', () => {
  // The characters the digests actually carry: Δ in a kpi label, → in a
  // window, · in a summary, ≈ in an impact estimate, — in a title.
  const answer = 'Δ cycle median · 3.2 h → 4.1 h';
  assert.equal(answer.length, 30, 'the string is 30 UTF-16 units');
  assert.equal(byteLength(answer), 34, 'and 34 UTF-8 bytes');

  assert.equal(byteLength('→'), 3);
  assert.equal(byteLength('—'), 3);
  assert.equal(byteLength('a'), 1);
  assert.equal(byteLength(''), 0);
  assert.equal(byteLength(undefined), 0);
  assert.equal(byteLength(null), 0);
});

/* ------------------------------------------------------------------ fitRows */

test('fitRows trims to a byte budget, not a UTF-16 budget', () => {
  // Each 'Δ' is 3 bytes but 1 UTF-16 unit, so a cap between the two measures
  // is only enforced by a byte-honest fitRows.
  const rows = ['DEMO-1', 'DEMO-2', 'DEMO-3', 'DEMO-4'].map(
    (key) => ({ key, segment: 'review', age_h: 40 }),
  );
  const payload = {
    ok: true, answer: `${'Δ'.repeat(8)} cycle median · 3.2 h → 4.1 h`, kpis: [],
    rows, rows_total: rows.length, caveats: [], gaps: [],
  };
  const utf16 = JSON.stringify(payload).length;
  const utf8 = byteLength(JSON.stringify(payload));
  const cap = utf16 + Math.floor((utf8 - utf16) / 2);
  assert.ok(utf16 <= cap, `the UTF-16 count (${utf16}) says it fits inside ${cap}`);
  assert.ok(utf8 > cap, `the byte count (${utf8}) says it does not`);

  const fitted = fitRows(payload, cap);
  assert.ok(fitted.dropped >= 1, 'a byte-honest fit drops at least one row');
  assert.equal(fitted.payload.rows.length, payload.rows.length - fitted.dropped);
  assert.equal(fitted.payload.rows_dropped, fitted.dropped);
  assert.equal(fitted.payload.truncated, true);
  assert.equal(fitted.payload.rows_total, 4, 'the total stays the honest total');
  assert.ok(fitted.bytes <= cap, `trimmed to ${fitted.bytes} bytes for a ${cap}-byte cap`);
  assert.equal(fitted.over, false);
});

test('fitRows keeps the top rows and drops the tail', () => {
  const rows = ['DEMO-1', 'DEMO-2', 'DEMO-3', 'DEMO-4'].map(
    (key) => ({ key, segment: 'review', age_h: 40 }),
  );
  const payload = {
    ok: true, answer: 'x'.repeat(200), kpis: [], rows, rows_total: rows.length,
    caveats: [], gaps: [],
  };
  // A cap that forces at least one drop: measure the whole payload, then take
  // 40 bytes off.
  const full = byteLength(JSON.stringify(payload));
  const fitted = fitRows(payload, full - 40);
  assert.ok(fitted.dropped >= 1);
  assert.deepEqual(
    fitted.payload.rows.map((row) => row.key),
    rows.slice(0, fitted.payload.rows.length).map((row) => row.key),
    'the surviving rows are the first N, in order',
  );
});

test('a payload exactly at the cap is not trimmed and not "over"', () => {
  const payload = {
    ok: true, answer: 'x', kpis: [], rows: [{ key: 'DEMO-1' }],
    rows_total: 1, caveats: [], gaps: [],
  };
  const exact = byteLength(JSON.stringify(payload));
  const atCap = fitRows(payload, exact);
  assert.equal(atCap.dropped, 0, 'exactly at the cap fits');
  assert.equal(atCap.over, false, 'exactly at the cap is not over');
  assert.equal(atCap.bytes, exact);
  assert.equal(atCap.payload.truncated, undefined);

  const overByOne = fitRows(payload, exact - 1);
  assert.equal(overByOne.dropped, 1, 'one byte over drops one row');
  assert.equal(overByOne.payload.rows.length, 0);
  assert.ok(overByOne.over, 'and the result says it still does not fit');
});

/* --------------------------------------------------------------- redirects */

test('a redirect is refused, never followed off-origin', async (t) => {
  const target = await stub({ body: { ok: true, secret: 'not for this origin' } });
  t.after(() => target.close());
  const redirecting = await stub({
    status: 302, body: '', location: `${target.url}/api/health`,
  });
  t.after(() => redirecting.close());
  // `stub` cannot set headers, so do it the plain way: a hand-rolled server.
  const server = http.createServer((req, res) => {
    res.writeHead(302, { location: `${target.url}/api/health` });
    res.end();
  });
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  t.after(() => new Promise((resolve) => server.close(resolve)));
  const { port } = server.address();

  const { tools } = catalog({ url: `http://127.0.0.1:${port}`, tenant: 'demo', titles: null });
  const body = parse(await call(tools, 'raw', { path: '/api/health' }));

  assert.equal(body.ok, false, 'a redirect is a failure, not an answer');
  assert.deepEqual(target.requests, [], 'the redirect target is never requested');
});

/* ------------------------------------------------------------ /raw allowlist */

test('the /raw allowlist is anchored: a path with a suffix is refused', () => {
  // Each of these matches a RAW_PATHS pattern *as a prefix*; only the `$`
  // anchor refuses it. The shapes are the ones a proxy or a hand-written
  // route would happily serve.
  // (a `..` is refused outright by the next-but-one test; here the shape is a
  // legitimate pathname with something appended, which only the `$` anchor
  // refuses.)
  for (const refused of [
    '/api/sprint/18568/admin',
    '/api/epics/more',
    '/api/health/extra',
    '/api/objects/all',
  ]) {
    assert.equal(rawPath(refused), null, `${JSON.stringify(refused)} is refused`);
  }
  // and the anchored forms still pass
  assert.equal(rawPath('/api/sprint/18568'), '/api/sprint/18568');
  assert.equal(rawPath('/api/health'), '/api/health');
  assert.equal(rawPath('/api/epics'), '/api/epics');
  assert.equal(rawPath('/api/digest/overview'), '/api/digest/overview');
  // the digest family takes one id segment by design (`/api/digest/sprint/18568`)
  assert.equal(rawPath('/api/digest/sprint/18568'), '/api/digest/sprint/18568');
});

test('the /raw allowlist refuses a backslash anywhere in the path', () => {
  // A backslash is a path separator to WHATWG URL, so `\` must be refused
  // before the allowlist sees the normalised pathname; inside a query string
  // it survives normalisation entirely and the guard is the only thing left.
  for (const refused of [
    '/api/health?\\x',
    '/api/health?name=a\\b',
    '/api/sprint/1\\..\\eval',
    '/api/health\\..\\eval',
    '/api/objects\\',
  ]) {
    assert.equal(rawPath(refused), null, `${JSON.stringify(refused)} is refused`);
  }
  assert.equal(rawPath('/api/health?name=ab'), '/api/health?name=ab');
});

test('traversal shapes are refused, however they are encoded', () => {
  for (const refused of [
    '/api/ticket/DEMO-1/../../admin',
    '/api/ticket/DEMO-1/../admin',
    '/api/ticket/DEMO-1%2e%2e%2fadmin',
    '/api/../eval',
    '/api/sprint/../../admin',
    '//evil.example/api/health',
    'http://evil.example/api/health',
  ]) {
    assert.equal(rawPath(refused), null, `${JSON.stringify(refused)} is refused`);
  }
});

test('a path is never rewritten into a different allowlisted route', () => {
  // `new URL` resolves `.`/`..`/`%2e%2e` *before* the allowlist runs, so these
  // used to be normalised onto a route the caller never named and answered
  // from it: `/api/digest/A/../health` came back as `/api/digest/health` with
  // `raw: true` and no note. A rewritten path is refused, not repaired.
  for (const rewritten of [
    '/api/../api/health',
    '/api/%2e%2e/api/health',
    '/api/./health',
    '/api/tenants/../tenants',
    '/api/digest/A/../health',
    '/api/digest/sprint/1/../overview',
    '/api/events/../health',
  ]) {
    assert.equal(rawPath(rewritten), null,
      `${JSON.stringify(rewritten)} is refused, not answered as another route`);
  }
  // the shape a caller actually meant still passes, with and without the slash
  assert.equal(rawPath('/api/health'), '/api/health');
  assert.equal(rawPath('api/health'), '/api/health');
  assert.equal(rawPath('  /api/health  '), '/api/health');
  // a trailing slash is a different pathname, and it is not silently removed
  assert.equal(rawPath('/api/health/'), null);
  assert.equal(rawPath('/api/sprint/18568/'), null);
});

/* -------------------------------------------------------------- validateBase */

test('validateBase refuses credentials in the base URL', () => {
  for (const refused of [
    'https://user:pw@127.0.0.1:8766',
    'http://user@127.0.0.1:8766',
    'http://:pw@127.0.0.1:8766',
  ]) {
    assert.throws(() => validateBase(refused), /must not carry credentials/, refused);
  }
  for (const refused of ['ftp://127.0.0.1', 'file:///tmp/store', 'not a url at all']) {
    assert.throws(() => validateBase(refused), /is not a URL|must be http\(s\)/, refused);
  }
  // the ordinary forms keep their path prefix and drop a trailing slash
  assert.equal(validateBase('http://127.0.0.1:8766'), 'http://127.0.0.1:8766');
  assert.equal(validateBase('http://127.0.0.1:8766/'), 'http://127.0.0.1:8766');
  assert.equal(validateBase('https://ms.example/api/'), 'https://ms.example/api');
});

/* ------------------------------------------------------------------ titles */

test('a titles CSV without a summary column is an error, never a title', () => {
  // `header.indexOf('summary')` is -1 here; `record[-1]` is the *last*
  // column, so a permissive parser attaches `story` as the title.
  const noSummary = parseTitlesCsv('key,issuetype\nDEMO-1,story\nDEMO-2,subtask\n');
  assert.deepEqual(
    { rows: noSummary.rows, map: noSummary.map.size, error: noSummary.error },
    { rows: 0, map: 0, error: 'header must be key,summary,issuetype' },
  );

  const noKey = parseTitlesCsv('issuetype,summary\nstory,One\n');
  assert.equal(noKey.error, 'header must be key,summary,issuetype');
  assert.equal(noKey.map.size, 0);

  const nothing = parseTitlesCsv('issuetype\nstory\n');
  assert.equal(nothing.error, 'header must be key,summary,issuetype');
  assert.equal(nothing.map.size, 0);
});

test('a titles CSV with both columns in either order is parsed', () => {
  const reordered = parseTitlesCsv('summary,key,issuetype\nOne,DEMO-1,story\n');
  assert.equal(reordered.error, null);
  assert.deepEqual(reordered.map.get('DEMO-1'), { summary: 'One', issuetype: 'story' });

  // and a row whose last column is a blank issuetype never becomes a title
  const blank = parseTitlesCsv('key,summary\nDEMO-1,\n');
  assert.equal(blank.rows, 0);
  assert.equal(blank.skipped, 1);
});

test('the titles block reports the file size and the placed count separately', () => {
  // `attached` is how many *placements* the payload got; `rows` is the file's
  // own row count. Reporting one as the other turns "3 titles offered, 2
  // placed" into "2 offered, 2 placed" — the reader cannot tell that a row
  // lost its title.
  const source = {
    configured: true,
    get: () => ({ summary: 'A title', issuetype: 'story' }),
    stats: () => ({
      configured: true, rows: 3, skipped: 0, duplicates: 0, error: null,
      mtime: null, ageMs: 0,
    }),
  };
  const payload = { ok: true, rows: [{ key: 'DEMO-1' }], rows_total: 1 };
  const out = attachTitles(payload, source, null);
  assert.equal(out.titles.attached, 1, 'one row carries a title');
  assert.equal(out.titles.rows, 3, 'the file holds three titles');
  assert.equal(out.titles.source, 'user-file');
});

/* --------------------------------------------------------- the wire trim */

test('trimServerPayload leaves a payload exactly at the cap alone', () => {
  // The server is supposed to hold itself to 3,584 B; when it does not, the
  // plugin trims. Exactly at the cap is *at* the cap, not over it.
  const payload = { ok: true, blocks: [{ rows: [{ key: 'DEMO-1', pad: '' }] }] };
  const size = Buffer.byteLength(JSON.stringify(payload), 'utf8');
  payload.blocks[0].rows[0].pad = 'x'.repeat(QUERY_WIRE_CAP - size);
  const exact = Buffer.byteLength(JSON.stringify(payload), 'utf8');
  assert.equal(exact, QUERY_WIRE_CAP, 'the fixture sits exactly on the cap');

  const dropped = trimServerPayload({ ...payload, blocks: [{ rows: [...payload.blocks[0].rows] }] });
  assert.equal(dropped, 0, 'nothing is dropped at exactly the cap');
});

test('trimServerPayload keeps trimming until the payload fits', () => {
  const rows = [0, 1, 2, 3, 4, 5].map((index) => ({
    key: `DEMO-${index}`, pad: 'x'.repeat(2000),
  }));
  const payload = { ok: true, blocks: [{ rows, rows_total: 6, rows_returned: 6 }] };
  assert.ok(Buffer.byteLength(JSON.stringify(payload), 'utf8') > QUERY_WIRE_CAP);

  const dropped = trimServerPayload(payload);
  assert.ok(dropped >= 1, 'it trimmed');
  assert.ok(Buffer.byteLength(JSON.stringify(payload), 'utf8') <= QUERY_WIRE_CAP,
    'the payload left the trim inside the cap');
  assert.equal(payload.blocks[0].rows_returned, payload.blocks[0].rows.length);
  assert.equal(payload.blocks[0].rows_dropped, dropped);
});
