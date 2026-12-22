/* Legal-but-odd HTTP answers (2026-12-22 exploration, round 3).
 *
 * Each of these is a response a proxy, a cache or a misbehaving server can
 * legitimately produce. The rule the client owes is: handle it correctly, or
 * refuse it with the reason it was refused — never parse it as something it
 * is not.
 *
 *   - a **304** is not a redirect. It carries no body and no target; it means
 *     something answered a conditional request. The client treated every 3xx
 *     as a redirect, so a 304 produced `redirected: true` and the advice
 *     "the url points at a proxy or the wrong scheme/port" — a confident
 *     diagnosis of a fault that did not happen;
 *   - a **204** has no body: `JSON.parse('')` must not become "the server
 *     sent a bad answer" without saying which answer;
 *   - **gzip** and **chunked** are ordinary transport, not a digest;
 *   - a **Content-Length longer than the body** stalls the read, so the
 *     timeout is the only honest thing to report — and it must not be parsed;
 *   - **Retry-After**: a body with `retry_after_ms: null` is *absent*, and
 *     `Number(null)` is 0, so the header's wait was silently replaced by
 *     "retry immediately";
 *   - a **429 is never retried**: the server allows two concurrent queries and
 *     the POST is the transport, so the client hands the wait to the caller
 *     once and stops.
 *
 * No network leaves the loop: every stub listens on 127.0.0.1.
 */
import assert from 'node:assert/strict';
import http from 'node:http';
import { gzipSync } from 'node:zlib';
import { test } from 'node:test';

import { fitRows, getJson, retryAfterMs } from '../lib/client.js';

/** A server that answers whatever `handler` decides and records every URL. */
async function stub(handler) {
  const requests = [];
  const server = http.createServer((req, res) => {
    requests.push(req.url);
    handler(req, res);
  });
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const { port } = server.address();
  return {
    url: `http://127.0.0.1:${port}`,
    requests,
    close: () => new Promise((resolve) => server.close(resolve)),
  };
}

const json = (body, status = 200, headers = {}) => (req, res) => {
  res.writeHead(status, { 'content-type': 'application/json', ...headers });
  res.end(JSON.stringify(body));
};

/* -------------------------------------------------------------------- 304 */

test('a 304 is refused as "not modified", never reported as a redirect', async (t) => {
  const served = await stub((req, res) => { res.writeHead(304, { etag: '"abc"' }); res.end(); });
  t.after(() => served.close());

  const result = await getJson({ base: served.url, path: '/api/digest/overview', timeoutMs: 4000 });
  assert.equal(result.ok, false, 'a bodyless 304 is not an answer');
  assert.equal(result.status, 304);
  assert.notEqual(result.redirected, true, '304 is not a redirect');
  assert.match(result.error, /304/);
  assert.match(result.error, /not modified/i);
  assert.doesNotMatch(result.error, /redirected/, 'nothing redirected');
  assert.equal(result.json, null, 'no body was parsed');
});

/* -------------------------------------------------------------------- 204 */

test('a 204 is refused for having no body, not as "not JSON"', async (t) => {
  const served = await stub((req, res) => { res.writeHead(204); res.end(); });
  t.after(() => served.close());

  const result = await getJson({ base: served.url, path: '/api/digest/overview', timeoutMs: 4000 });
  assert.equal(result.ok, false);
  assert.equal(result.status, 204);
  assert.equal(result.text, '');
  assert.match(result.error, /204|no body|empty/i, 'the status is what was odd');
});

/* -------------------------------------------------------- ordinary transport */

test('a gzip body is decoded, not refused', async (t) => {
  const body = JSON.stringify({ ok: true, answer: 'gzipped' });
  const served = await stub((req, res) => {
    res.writeHead(200, { 'content-type': 'application/json', 'content-encoding': 'gzip' });
    res.end(gzipSync(Buffer.from(body)));
  });
  t.after(() => served.close());

  const result = await getJson({ base: served.url, path: '/api/digest/overview', timeoutMs: 4000 });
  assert.equal(result.ok, true);
  assert.equal(result.json.answer, 'gzipped');
  assert.equal(result.bytes, body.length, 'the byte count is of the decoded body');
});

test('a chunked body is read to its end', async (t) => {
  const served = await stub((req, res) => {
    res.writeHead(200, { 'content-type': 'application/json' });
    res.write('{"ok":');
    setTimeout(() => { res.end('true}'); }, 20);
  });
  t.after(() => served.close());

  const result = await getJson({ base: served.url, path: '/api/digest/overview', timeoutMs: 4000 });
  assert.equal(result.ok, true, 'two chunks are one body');
  assert.deepEqual(result.json, { ok: true });
});

test('a body shorter than its Content-Length is never parsed as an answer', async (t) => {
  const served = await stub((req, res) => {
    res.writeHead(200, { 'content-type': 'application/json', 'content-length': '5' });
    res.end('{"ok":true}');
  });
  t.after(() => served.close());

  const result = await getJson({ base: served.url, path: '/api/digest/overview', timeoutMs: 2000 });
  assert.equal(result.ok, false, 'a truncated body is not a digest');
  assert.equal(result.json, null);
});

test('a body longer than its Content-Length stalls, and the timeout is reported', async (t) => {
  const served = await stub((req, res) => {
    res.writeHead(200, { 'content-type': 'application/json', 'content-length': '9999' });
    res.write('{"ok":true}');
  });
  t.after(() => served.close());

  const result = await getJson({ base: served.url, path: '/api/digest/overview', timeoutMs: 700 });
  assert.equal(result.ok, false);
  assert.equal(result.timedOut, true, 'the wait is the fact');
  assert.equal(result.json, null, 'and it is not parsed');
});

/* ------------------------------------------------------------- Retry-After */

test('an absent body wait does not shadow the header', () => {
  const headers = (value) => ({ get: (name) => (name.toLowerCase() === 'retry-after' ? value : null) });
  // Number(null) is 0, so the old read answered "retry immediately" for every
  // one of these and threw the server's own 1 s away.
  for (const absent of [null, undefined, '', false]) {
    assert.equal(retryAfterMs({ retry_after_ms: absent }, headers('1')), 1000,
      `retry_after_ms: ${JSON.stringify(absent)} is absent, so the header answers`);
  }
  assert.equal(retryAfterMs({ retry_after_ms: 0 }, headers('1')), 0,
    'a real zero in the body is a measurement, and wins');
  assert.equal(retryAfterMs({}, headers('2')), 2000);
  assert.equal(retryAfterMs({ retry_after_ms: 250 }, headers('1')), 250, 'the body wins when it speaks');
  assert.equal(retryAfterMs({}, headers('-5')), null, 'a negative wait is not a wait');
  assert.equal(retryAfterMs({}, headers('not-a-date')), null);
});

test('a Retry-After HTTP date is a wait, not a number of seconds', () => {
  const at = new Date(Date.now() + 5000).toUTCString();
  const headers = { get: () => at };
  const wait = retryAfterMs({}, headers);
  assert.ok(wait > 3000 && wait <= 5000, `about five seconds, got ${wait}`);
});

/* ------------------------------------------------------------------- retry */

test('a 429 is asked for once: the wait is reported, never retried behind the caller', async (t) => {
  const served = await stub(json({ ok: false, code: 'busy', retry_after_ms: 250 }, 429, { 'retry-after': '1' }));
  t.after(() => served.close());

  const result = await getJson({ base: served.url, path: '/api/digest/overview', timeoutMs: 4000 });
  assert.equal(result.ok, false);
  assert.equal(result.status, 429);
  assert.equal(result.retryAfterMs, 250, 'the server\'s own ms wins over its rounded header');
  assert.deepEqual(served.requests, ['/api/digest/overview'], 'one request, no retry loop');
});

/* ---------------------------------------------------------- byte-cap edges */

test('the digest cap is inclusive: at the cap fits, one byte over does not', () => {
  const rows = ['DEMO-1', 'DEMO-2', 'DEMO-3', 'DEMO-4'].map((key) => ({ key, pad: 'x'.repeat(60) }));
  const payload = { ok: true, answer: 'x'.repeat(200), rows, rows_total: rows.length };
  const size = JSON.stringify(payload).length;

  const at = fitRows(payload, size);
  assert.equal(at.over, false, 'exactly at the cap is at the cap, not over it');
  assert.equal(at.dropped, 0, 'and nothing is trimmed');
  assert.equal(at.bytes, size);

  const over = fitRows(payload, size - 1);
  assert.ok(over.dropped >= 1, 'one byte over drops the tail');
  assert.equal(over.over, false, 'and the trimmed payload fits');
  assert.deepEqual(over.payload.rows.map((row) => row.key), rows.slice(0, over.payload.rows.length).map((row) => row.key),
    'the surviving rows are the head, in order');

  // A payload whose rows are all gone still reports the cap it cannot meet: the
  // answer and the kpis are never trimmed, so an honest over is all that is left.
  const unsqueezable = fitRows({ ok: true, answer: rows.map((row) => row.pad).join('') }, 10);
  assert.equal(unsqueezable.dropped, 0);
  assert.equal(unsqueezable.over, true, 'a payload with no rows left still says it is over');
});
