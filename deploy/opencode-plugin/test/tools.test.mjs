/* The catalogue against a stub HTTP server: the contract a tool must keep.
 *
 * No store, no network, no opencode package — the stub answers the bytes the
 * real digest routes answer, and every assertion is about what the model would
 * receive: the envelope, the byte budget, the gap honesty and never throwing.
 */

import assert from 'node:assert/strict';
import http from 'node:http';
import { test } from 'node:test';

import { DIGEST_CAP, RAW_CAP, byteLength, fitRows } from '../lib/client.js';
import { attachTitles, catalog, rawPath } from '../lib/tools.js';
import { register } from '../lib/register.js';

const ENVELOPE = {
  ok: true,
  as_of: '2026-12-04T00:00:00Z',
  tenant: 'demo',
  window: { days: 28, label: '4 weeks' },
  hours_mode: 'business',
  answer: 'The constraint is Approval gate with 12 h removable across 3 stories.',
  kpis: [{ label: 'removable', value: 12, unit: 'h', n: 3 }],
  rows: [{ key: 'DEMO-1', segment: 'review', age_h: 40 }],
  rows_total: 1,
  caveats: ['bots excluded'],
  gaps: [{ field: 'target_end', why: 'not ingested yet' }],
};

/** A server whose routes answer `{status, body, delay}`; records every URL. */
async function stub(routes) {
  const requests = [];
  const server = http.createServer((req, res) => {
    requests.push(req.url);
    const url = new URL(req.url, 'http://stub');
    const route = routes[url.pathname] || routes['*'];
    const reply = typeof route === 'function' ? route(url) : route;
    if (!reply) {
      res.writeHead(404, { 'content-type': 'application/json' });
      res.end('{"detail":"not found"}');
      return;
    }
    const send = () => {
      res.writeHead(reply.status || 200, { 'content-type': 'application/json' });
      res.end(typeof reply.body === 'string' ? reply.body : JSON.stringify(reply.body));
    };
    if (reply.delay) setTimeout(send, reply.delay);
    else send();
  });
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const { port } = server.address();
  return {
    url: `http://127.0.0.1:${port}`,
    requests,
    close: () => new Promise((resolve) => server.close(resolve)),
  };
}

function call(tools, name, input = {}, context = {}) {
  const tool = tools.find((entry) => entry.name === name);
  assert.ok(tool, `tool ${name} exists`);
  return tool.execute(input, { signal: new AbortController().signal, ...context });
}

function parse(result) {
  return JSON.parse(result.content);
}

test('registration puts one namespace and eleven tools on the editor', () => {
  const editor = {
    namespaceValue: null,
    tools: [],
    namespace(value) { this.namespaceValue = value; },
    add(tool) { this.tools.push(tool); },
  };
  const built = register(editor, { url: 'http://127.0.0.1:9', fetch: async () => { throw new Error('not called'); } });
  assert.equal(editor.namespaceValue.name, 'megaspeed');
  assert.equal(editor.tools.length, 11);
  assert.deepEqual(
    editor.tools.map((tool) => tool.name).sort(),
    ['epic', 'epics', 'flow', 'hygiene', 'overview', 'people', 'raw', 'reviews', 'sprint', 'ticket', 'worklog'],
  );
  for (const tool of editor.tools) {
    assert.equal(tool.options.namespace, 'megaspeed');
    assert.equal(tool.options.codemode, true);
    assert.equal(tool.input.type, 'object');
    assert.equal(tool.input.additionalProperties, false, `${tool.name} rejects unknown args`);
    assert.equal(typeof tool.execute, 'function');
  }
  const ticket = editor.tools.find((tool) => tool.name === 'ticket');
  assert.deepEqual(ticket.input.required, ['key']);
  assert.equal(built.namespace.name, 'megaspeed');
});

test('a digest call returns the envelope, adds the tenant, and stays in budget', async (t) => {
  const served = await stub({ '*': { body: ENVELOPE } });
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, tenant: 'demo', titles: null });

  const result = await call(tools, 'overview', { days: 28 });
  const body = parse(result);
  assert.equal(body.ok, true);
  assert.equal(body.answer, ENVELOPE.answer);
  assert.equal(body.tenant, 'demo');
  assert.equal(result.metadata.ok, true);
  assert.ok(byteLength(result.content) <= DIGEST_CAP);
  assert.match(served.requests[0], /^\/api\/digest\/overview\?days=28&tenant=demo$|^\/api\/digest\/overview\?tenant=demo&days=28$/);
});

test('omitting days omits the parameter', async (t) => {
  const served = await stub({ '*': { body: ENVELOPE } });
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, titles: null });
  await call(tools, 'flow', {});
  assert.equal(served.requests[0], '/api/digest/flow');
});

test('every digest tool reaches its route and returns a parsed envelope', async (t) => {
  const served = await stub({
    '*': (url) => ({
      body: {
        ...ENVELOPE,
        rows: url.pathname.includes('/epic/') || url.pathname.includes('/ticket/')
          ? [{ key: url.pathname.split('/').pop(), segment: 'review', age_h: 1 }]
          : ENVELOPE.rows,
      },
    }),
  });
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, titles: null });
  const args = { overview: {}, flow: {}, epics: {}, people: {}, reviews: {}, worklog: {}, hygiene: {} };
  for (const [name, input] of Object.entries(args)) {
    const result = await call(tools, name, input);
    assert.equal(parse(result).ok, true, `${name} answers`);
    assert.ok(byteLength(result.content) <= DIGEST_CAP, `${name} fits`);
  }
  const epic = await call(tools, 'epic', { key: 'demo-100' });
  assert.equal(parse(epic).ok, true);
  assert.ok(served.requests.some((url) => url.startsWith('/api/digest/epic/DEMO-100')), 'key is upper-cased');
  const ticket = await call(tools, 'ticket', { key: 'DEMO-795' });
  assert.equal(parse(ticket).ok, true);
  const sprint = await call(tools, 'sprint', {});
  assert.equal(parse(sprint).ok, true);
  assert.ok(served.requests.some((url) => url.startsWith('/api/digest/sprint/active')));
  const named = await call(tools, 'sprint', { id: 'S353' });
  assert.equal(parse(named).ok, true);
  assert.ok(served.requests.some((url) => url.startsWith('/api/digest/sprint/S353')));
});

test('a non-200 becomes a readable failure, never a throw', async (t) => {
  const served = await stub({ '*': { status: 500, body: { detail: 'store locked' } } });
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, titles: null });
  const result = await call(tools, 'overview', {});
  const body = parse(result);
  assert.equal(body.ok, false);
  assert.match(body.error, /HTTP 500/);
  assert.match(body.hint, /server answered 500/);
  assert.equal(result.metadata.ok, false);
});

test('a timeout is reported, not thrown', async (t) => {
  const served = await stub({ '*': { body: ENVELOPE, delay: 250 } });
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, timeoutMs: 30, titles: null });
  const result = await call(tools, 'overview', {});
  const body = parse(result);
  assert.equal(body.ok, false);
  assert.match(body.error, /timed out after 30 ms/);
});

test('an unreachable server is a failure the model can read', async () => {
  const { tools } = catalog({ url: 'http://127.0.0.1:9', timeoutMs: 200, titles: null });
  const result = await call(tools, 'people', {});
  assert.equal(parse(result).ok, false);
  assert.equal(result.metadata.ok, false);
});

test('a digest over budget drops tail rows and says how many', async (t) => {
  const rows = Array.from({ length: 200 }, (_, index) => ({
    key: `DEMO-${index + 1}`, segment: 'review', age_h: index, note: 'x'.repeat(120),
  }));
  const served = await stub({
    '*': { body: { ...ENVELOPE, rows, rows_total: rows.length } },
  });
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, titles: null });
  const result = await call(tools, 'epics', {});
  const body = parse(result);
  assert.equal(body.ok, true);
  assert.ok(byteLength(result.content) <= DIGEST_CAP, `${byteLength(result.content)} bytes`);
  assert.equal(body.truncated, true);
  assert.ok(body.rows_dropped > 0);
  assert.equal(body.rows_total, 200, 'the honest total survives');
  assert.equal(body.kpis[0].value, 12, 'a number is never trimmed');
  assert.equal(body.answer, ENVELOPE.answer);
});

test('fitRows keeps an envelope that needs no trimming byte-identical', () => {
  const before = JSON.stringify(ENVELOPE);
  const fitted = fitRows(ENVELOPE, DIGEST_CAP);
  assert.equal(JSON.stringify(fitted.payload), before);
  assert.equal(fitted.dropped, 0);
  assert.equal(fitted.over, false);
});

test('titles attach to ticket-shaped rows only, labelled user-file', async (t) => {
  const fs = await import('node:fs');
  const os = await import('node:os');
  const path = await import('node:path');
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'megaspeed-titles-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const file = path.join(dir, 'titles.csv');
  fs.writeFileSync(file, 'key,summary,issuetype\nDEMO-100,"Epic, the whole thing",epic\nDEMO-1,"Fix, the parser",story\n');
  const served = await stub({
    '*': {
      body: {
        ...ENVELOPE,
        rows: [
          { key: 'DEMO-1', segment: 'review', age_h: 40 },
          { key: 'created_ready', label: 'created → ready', hours: 3 },
        ],
      },
    },
  });
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, titles_csv: file });
  const result = await call(tools, 'epic', { key: 'DEMO-100' });
  const body = parse(result);
  assert.equal(body.title, 'Epic, the whole thing');
  assert.equal(body.title_source, 'user-file');
  assert.equal(body.rows[0].title, 'Fix, the parser');
  assert.equal(body.rows[0].title_source, 'user-file');
  assert.equal(body.rows[0].issuetype, 'story');
  assert.equal(body.rows[1].title, undefined, 'a segment id is not a ticket key');
  assert.equal(body.titles.attached, 2);
  assert.equal(body.titles.source, 'user-file');
});

test('a configured but missing titles file is a named gap, not silence', async (t) => {
  const served = await stub({ '*': { body: ENVELOPE } });
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, titles_csv: '/nonexistent/megaspeed-titles.csv' });
  const body = parse(await call(tools, 'overview', {}));
  assert.equal(body.title, undefined);
  assert.ok(body.gaps.some((gap) => gap.field === 'titles_csv' && /not found/.test(gap.why)));
});

test('titles without a ticket-shaped key never attach', async (t) => {
  const fs = await import('node:fs');
  const os = await import('node:os');
  const path = await import('node:path');
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'megaspeed-titles-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const file = path.join(dir, 'titles.csv');
  fs.writeFileSync(file, 'key,summary,issuetype\nDEMO-1,One,story\n');
  const served = await stub({ '*': { body: { ...ENVELOPE, rows: [{ key: 'created_ready', hours: 3 }] } } });
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, titles_csv: file });
  const body = parse(await call(tools, 'ticket', { key: 'DEMO-999' }));
  assert.equal(body.title, undefined);
  assert.equal(body.titles, undefined);
  assert.equal(body.rows[0].title, undefined);
});

test('attachTitles is pure about the rows it is given', () => {
  const source = {
    configured: true,
    get: () => ({ summary: 'A title', issuetype: 'story' }),
    stats: () => ({ configured: true, rows: 1, skipped: 0, duplicates: 0, error: null, mtime: null, ageMs: 36e5 }),
  };
  const payload = { ...ENVELOPE, rows: [{ key: 'DEMO-1' }] };
  const out = attachTitles(payload, source, 'DEMO-2');
  assert.equal(out.rows[0].title, 'A title');
  assert.equal(out.title, 'A title');
  assert.equal(out.titles.age_h, 1);
  assert.equal(payload.rows[0].title, undefined, 'the caller’s payload is not mutated');
});

test('raw reaches an allowlisted GET and is labelled raw', async (t) => {
  const served = await stub({ '*': { body: { ok: true, rows: [] } } });
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, tenant: 'demo', titles: null });
  const result = await call(tools, 'raw', { path: '/api/epics?days=28' });
  const body = parse(result);
  assert.equal(body.ok, true);
  assert.equal(body.raw, true);
  assert.equal(body.path, '/api/epics?days=28');
  assert.ok(served.requests[0].startsWith('/api/epics?days=28'));
  assert.match(served.requests[0], /tenant=demo/);
});

test('raw refuses writes, eval, screenshot, simulate and foreign origins', async (t) => {
  const served = await stub({ '*': { body: { ok: true } } });
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, titles: null });
  for (const refused of [
    '/api/eval', '/api/screenshot', '/api/simulate', '/api/annotations/1/delete',
    'http://evil.example/api/health', '/api/../eval', '//evil.example/api/health',
    '/api/health\\..\\eval', '', '/not-api', '/api/digest',
  ]) {
    const body = parse(await call(tools, 'raw', { path: refused }));
    assert.equal(body.ok, false, `${JSON.stringify(refused)} is refused`);
  }
  assert.equal(served.requests.length, 0, 'a refused path never reaches the network');
  assert.equal(rawPath('/api/annotations'), '/api/annotations');
});

test('raw refuses a body over 64 KB and names the cap', async (t) => {
  const huge = JSON.stringify({ ok: true, blob: 'x'.repeat(RAW_CAP + 100) });
  const served = await stub({ '*': { body: huge } });
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, titles: null });
  const body = parse(await call(tools, 'raw', { path: '/api/insights' }));
  assert.equal(body.ok, false);
  assert.match(body.error, /exceeds the 65536-byte raw cap/);
});

test('raw over the cap is refused before it enters context', async (t) => {
  const huge = JSON.stringify({ ok: true, blob: 'x'.repeat(RAW_CAP + 1) });
  const served = await stub({ '*': { body: huge } });
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, titles: null });
  const result = await call(tools, 'raw', { path: '/api/insights' });
  assert.ok(byteLength(result.content) < 1024, 'the refusal is small');
});
