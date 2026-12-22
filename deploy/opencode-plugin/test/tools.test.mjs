/* The catalogue against a stub HTTP server: the contract a tool must keep.
 *
 * No store, no network, no opencode package — the stub answers the bytes the
 * real digest routes answer, and every assertion is about what the model would
 * receive: the envelope, the byte budget, the gap honesty and never throwing.
 */

import assert from 'node:assert/strict';
import http from 'node:http';
import { test } from 'node:test';

import { DEFAULT_TIMEOUT_MS, DIGEST_CAP, RAW_CAP, byteLength, fitRows } from '../lib/client.js';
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
      res.writeHead(reply.status || 200, {
        'content-type': 'application/json', ...(reply.headers || {}),
      });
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

test('registration puts one namespace and sixteen tools on the editor', () => {
  const editor = {
    namespaceValue: null,
    tools: [],
    namespace(value) { this.namespaceValue = value; },
    add(tool) { this.tools.push(tool); },
  };
  const built = register(editor, { url: 'http://127.0.0.1:9', fetch: async () => { throw new Error('not called'); } });
  assert.equal(editor.namespaceValue.name, 'megaspeed');
  assert.equal(editor.tools.length, 16);
  assert.deepEqual(
    editor.tools.map((tool) => tool.name).sort(),
    [
      'describe', 'epic', 'epics', 'flow', 'hygiene', 'overview', 'people', 'person', 'query', 'raw',
      'reviews', 'sprint', 'sprints', 'ticket', 'what_next', 'worklog',
    ],
  );
  // Every tool has a closed validator in the plugin, so every loader surface is
  // open: otherwise the loader strips an unknown key before that validator can
  // reject it (QA M11, QA M1, prd/99 §1).
  for (const tool of editor.tools) {
    assert.equal(tool.options.namespace, 'megaspeed');
    assert.equal(tool.options.codemode, true);
    assert.equal(tool.input.type, 'object');
    assert.equal(tool.input.additionalProperties, true,
      `${tool.name} keeps an unknown arg so the plugin can reject it`);
    assert.equal(typeof tool.execute, 'function');
  }
  const ticket = editor.tools.find((tool) => tool.name === 'ticket');
  assert.deepEqual(ticket.input.required, ['key']);
  assert.equal(built.namespace.name, 'megaspeed');
});

test('the catalogue copy matches the payload the server actually returns', () => {
  const { tools } = catalog({ url: 'http://127.0.0.1:9', titles: null });
  const byName = new Map(tools.map((tool) => [tool.name, tool]));

  const overview = byName.get('overview');
  assert.match(overview.description, /all time/);
  assert.match(overview.description, /hours at stake/);
  assert.doesNotMatch(overview.description, /this week/);

  // M-2: the key arguments must say which entity each tool takes.
  const epicKey = byName.get('epic').input.properties.key;
  const ticketKey = byName.get('ticket').input.properties.key;
  assert.equal(epicKey.pattern, ticketKey.pattern, 'the key shape is shared');
  assert.match(epicKey.description, /\*\*epic\*\* key/);
  assert.match(epicKey.description, /story key is rejected/);
  assert.match(epicKey.description, /use `ticket`/);
  assert.match(ticketKey.description, /\*\*story\/ticket\*\* key/);
  assert.match(ticketKey.description, /epic key is rejected/);
  assert.match(ticketKey.description, /use `epic`/);
  assert.notEqual(epicKey.description, ticketKey.description);

  // M-4: people's rows carry a mean WIP, not an open-PR count.
  const people = byName.get('people');
  assert.match(people.description, /mean concurrent WIP/);
  assert.match(people.description, /bots excluded/);
  assert.match(people.description, /pseudonyms/);
  assert.doesNotMatch(people.description, /open PRs?/);

  // M-3: flow's default is a window with a previous window, not all time.
  const flow = byName.get('flow');
  assert.match(flow.description, /last 28 days/);
  assert.match(flow.description, /pass days/);
  assert.match(flow.input.properties.days.description, /flow defaults to the last 28 days/);

  // m-5 (round 2): no description may promise a field the payload omits.
  const ticket = byName.get('ticket');
  assert.doesNotMatch(ticket.description, /first human review|first-human-review/);
  assert.doesNotMatch(ticket.description, /review rounds/);
  assert.match(byName.get('sprint').description, /refusal/);
  assert.doesNotMatch(byName.get('sprint').description, /forecast or its refusal/);

  const reviews = byName.get('reviews');
  assert.match(reviews.description, /p90/);
  assert.match(reviews.description, /median over merged PRs/);
  assert.doesNotMatch(reviews.description, /p85/);

  const worklog = byName.get('worklog');
  assert.match(worklog.description, /per-story/);
  assert.doesNotMatch(worklog.description, /per person|per-person/);

  const sprint = byName.get('sprint');
  // prd/99 §2/§6: a human label is an address, not a rejection. The schema
  // carries the forms; the copy must not claim the server refuses one.
  assert.match(sprint.input.properties.id.pattern, /\[Ss\]\?\[0-9\]\+/);
  assert.match(sprint.input.properties.id.pattern, /\[Aa\]ctive/);
  assert.match(sprint.input.properties.id.description, /label \(S352\)/);
  assert.match(sprint.input.properties.id.description, /resolved/);
  assert.match(sprint.description, /label/);
  assert.match(sprint.description, /resolved/);
  assert.doesNotMatch(sprint.description, /rejected/);
  assert.doesNotMatch(sprint.input.properties.id.description, /rejected/);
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
  assert.match(body.error, /store locked/);
  // a 500 is the server failing, not a missing store: say so and say retry
  assert.match(body.hint, /\(500\)/);
  assert.match(body.hint, /Retry once/);
  assert.doesNotMatch(body.hint, /tenant/);
  assert.equal(result.metadata.ok, false);
});

test('a 400 error body is surfaced, not replaced by "HTTP 400"', async (t) => {
  const served = await stub({
    '*': {
      status: 400,
      body: {
        ok: false,
        error: 'unknown sprint 99999999',
        valid: ['a sprint id such as 1', 'or active'],
      },
    },
  });
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, titles: null });
  const body = parse(await call(tools, 'sprint', { id: '99999999' }));
  assert.equal(body.ok, false);
  assert.equal(body.tool, 'sprint');
  assert.match(body.error, /unknown sprint 99999999/);
  assert.match(body.hint, /a sprint id such as 1/);
  assert.match(body.hint, /or active/);
});

test('a 404 story passed to epic keeps the server’s "use ticket" sentence', async (t) => {
  const served = await stub({
    '*': { status: 404, body: { ok: false, error: 'DEMO-55844 is a story; use ticket' } },
  });
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, titles: null });
  const body = parse(await call(tools, 'epic', { key: 'DEMO-55844' }));
  assert.equal(body.ok, false);
  assert.match(body.error, /DEMO-55844 is a story; use ticket/);
  assert.match(body.hint, /does not hold that object/);
  assert.doesNotMatch(body.hint, /unavailable for this tenant/);
});

test('a 400 detail body is not discarded either', async (t) => {
  const served = await stub({ '*': { status: 400, body: { detail: 'days must be an integer' } } });
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, titles: null });
  const body = parse(await call(tools, 'flow', { days: 7 }));
  assert.equal(body.ok, false);
  assert.match(body.error, /days must be an integer/);
});

test('the default timeout is 15 s and the README says so', async () => {
  // M-1: a cold wide overview runs the analysis layer for 4.8–7.0 s; 5 s cut
  // off a call that was about to answer. Pin the constant, never sleep it.
  assert.equal(DEFAULT_TIMEOUT_MS, 15000);
  const fs = await import('node:fs');
  const readme = fs.readFileSync(new URL('../README.md', import.meta.url), 'utf8');
  assert.match(readme, /\|\s*`timeout_ms`\s*\|\s*`15000`\s*\|/);
});

test('a timeout is reported, not thrown', async (t) => {
  const served = await stub({ '*': { body: ENVELOPE, delay: 250 } });
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, timeoutMs: 30, titles: null });
  const result = await call(tools, 'overview', {});
  const body = parse(result);
  assert.equal(body.ok, false);
  assert.match(body.error, /timed out after 30 ms/);
  assert.match(body.hint, /retry/);
  assert.doesNotMatch(body.hint, /running/);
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
  fs.writeFileSync(file, 'key,summary,issuetype\nDEMO-100,"Epic, the whole thing",epic\nDEMO-1,"Fix, the parser",story\nDEMO-200,First,story\nDEMO-200,Second,story\nnot-a-key,Nope,story\n');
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
  assert.equal(body.titles.skipped, 1, 'a malformed row is visible in the metadata');
  assert.equal(body.titles.duplicates, 1, 'a duplicate key is visible in the metadata');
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
    stats: () => ({
      configured: true, rows: 1, skipped: 4, duplicates: 2, error: null, mtime: null, ageMs: 36e5,
    }),
  };
  const payload = { ...ENVELOPE, rows: [{ key: 'DEMO-1' }] };
  const out = attachTitles(payload, source, 'DEMO-2');
  assert.equal(out.rows[0].title, 'A title');
  assert.equal(out.title, 'A title');
  assert.equal(out.titles.age_h, 1);
  assert.equal(out.titles.skipped, 4);
  assert.equal(out.titles.duplicates, 2);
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

test('a configured tenant overrides an explicit tenant on a raw path', async (t) => {
  const served = await stub({ '*': { body: { ok: true, tenant: 'demo' } } });
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, tenant: 'demo', titles: null });
  const result = await call(tools, 'raw', { path: '/api/digest/overview?tenant=other' });
  const body = parse(result);
  assert.equal(body.ok, true);
  assert.equal(served.requests.length, 1);
  assert.match(served.requests[0], /tenant=demo/);
  assert.doesNotMatch(served.requests[0], /tenant=other/);
  assert.equal(body.tenant, 'demo');
  assert.equal(body.tenant_override, 'other');
  assert.match(body.url, /tenant=demo/);
  assert.equal(result.metadata.tenant_override, 'other');
});

test('without a configured tenant, raw refuses an explicit tenant before the network', async (t) => {
  const served = await stub({ '*': { body: { ok: true } } });
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, titles: null });
  const body = parse(await call(tools, 'raw', { path: '/api/digest/overview?tenant=other' }));
  assert.equal(body.ok, false);
  assert.match(body.error, /refusing tenant="other"/);
  assert.match(body.error, /no tenant is configured/);
  assert.match(body.hint, /configured tenant is the boundary/);
  assert.equal(served.requests.length, 0, 'a cross-tenant raw path never reaches the network');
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

/* ------------------------------------------------------- person (prd/102) */

test('the person tool has its own path and never upper-cases a pseudonym', async (t) => {
  const served = await stub({ '*': { body: { ...ENVELOPE, person: 'AaAa', person_kind: 'human' } } });
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, tenant: 'demo', titles: null });
  const tool = tools.find((entry) => entry.name === 'person');
  assert.ok(tool);
  assert.deepEqual(tool.input.required, ['pseudonym']);
  assert.equal(tool.input.additionalProperties, true, 'the loader schema stays open (prd/99)');

  const body = parse(await call(tools, 'person', { pseudonym: 'AaAa' }));
  assert.equal(body.ok, true);
  assert.equal(body.person_kind, 'human');
  // prd/102 §6: the key-addressed digests are upper-cased; a person is not.
  assert.equal(served.requests[0], '/api/digest/person/AaAa?tenant=demo');
  assert.doesNotMatch(served.requests[0], /AAAA/);

  // the day window forwards like every digest's
  await call(tools, 'person', { pseudonym: 'BbBb', days: 28 });
  assert.equal(served.requests[1], '/api/digest/person/BbBb?days=28&tenant=demo');
});

test('the person tool rejects an unknown argument with the person family hint', async (t) => {
  const served = await stub({ '*': { body: ENVELOPE } });
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, tenant: 'demo', titles: null });
  const body = parse(await call(tools, 'person', { person: 'AaAa' }));
  assert.equal(body.ok, false);
  assert.equal(body.code, 'unknown_field');
  assert.equal(body.path, 'person');
  assert.deepEqual(body.valid, ['pseudonym', 'days']);
  assert.match(body.hint, /mixed case/);
  assert.match(body.hint, /never upper-cased/);
  assert.equal(served.requests.length, 0, 'nothing reached the network');
});

test('an unknown person is the server sentence plus the address-hint, never HTTP 404', async (t) => {
  const served = await stub({
    '*': {
      status: 404,
      body: {
        ok: false,
        code: 'unaddressable',
        error: "unknown person 'Nobody': not an actor in this store",
        path: 'person',
        valid: ['pseudonym'],
        hint: 'A person is addressed by their pseudonym exactly as the store writes it.',
      },
    },
  });
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, tenant: 'demo', titles: null });
  const body = parse(await call(tools, 'person', { pseudonym: 'Nobody' }));
  assert.equal(body.ok, false);
  assert.equal(body.code, 'unaddressable');
  assert.match(body.error, /not an actor in this store/);
  assert.match(body.hint, /pseudonym/);
});

/* QA 2026-12-22: a transport failure names its cause, not the same sentence. */

test('a redirect is refused and named, never reported as a dead server', async (t) => {
  const served = await stub({
    '*': { status: 302, headers: { location: 'http://evil.example/api/health' } },
  });
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, titles: null });

  const body = parse(await call(tools, 'overview', {}));
  assert.equal(body.ok, false, 'a redirect is a failure, not an answer');
  assert.match(body.error, /redirected to http:\/\/evil\.example/);
  assert.match(body.hint, /never followed/);
  assert.doesNotMatch(body.hint, /is the megaspeed server running/,
    'a 302 is not a dead server');
  assert.deepEqual(served.requests, ['/api/digest/overview'],
    'the redirect target is never requested');
});

test('a 429 names the wait the server asked for and says it is transient', async (t) => {
  const served = await stub({
    '*': {
      status: 429,
      headers: { 'retry-after': '1' },
      body: { ok: false, code: 'busy', error: 'two queries are already running', retry_after_ms: 250 },
    },
  });
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, titles: null });

  const body = parse(await call(tools, 'overview', {}));
  assert.equal(body.ok, false);
  assert.match(body.error, /two queries are already running/);
  assert.match(body.hint, /Retry the same call in about 250 ms/);
  assert.match(body.hint, /not a tenant or store problem/);
  assert.doesNotMatch(body.hint, /may be unavailable for this tenant/);
  assert.equal(body.retry_after_ms, 250, 'the wait reaches the model');
});

test('a Retry-After header alone carries the wait through', async (t) => {
  // the server may answer a bare 503 with only the header, no body fields
  const served = await stub({
    '*': { status: 503, headers: { 'retry-after': '2' }, body: 'busy' },
  });
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, titles: null });
  const body = parse(await call(tools, 'overview', {}));
  assert.equal(body.ok, false);
  assert.equal(body.retry_after_ms, 2000);
  assert.match(body.hint, /Retry once/);
});

test('an oversized body is stopped at the socket, not buffered then refused', async (t) => {
  // The display cap (16 KB) is applied after the read; the *read* cap is what
  // bounds memory. Before, `await response.text()` buffered the whole body and
  // only then measured it, so a broken or hostile server could make the plugin
  // allocate without bound.
  const total = 4 * 1024 * 1024;
  const chunk = 'x'.repeat(64 * 1024);
  let written = 0;
  let aborted = false;
  const server = http.createServer((req, res) => {
    req.on('aborted', () => { aborted = true; });
    res.on('close', () => { if (!res.writableEnded) aborted = true; });
    res.writeHead(200, { 'content-type': 'application/json' });
    const push = () => {
      if (res.writableEnded || aborted) return;
      while (written < total) {
        written += chunk.length;
        if (!res.write(chunk)) { setTimeout(push, 1); return; }
      }
      res.end();
    };
    push();
  });
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const url = `http://127.0.0.1:${server.address().port}`;
  t.after(() => new Promise((resolve) => server.close(resolve)));

  const { tools } = catalog({ url, titles: null });
  const started = Date.now();
  const result = await call(tools, 'overview', {});
  const body = parse(result);
  assert.equal(body.ok, false);
  assert.match(body.error, /exceeded the 64 KB the plugin reads/);
  assert.ok(Date.now() - started < 5000, 'it did not wait for 4 MB to arrive');
  // the old `await response.text()` drained all 4 MB before measuring it, so
  // "far less than everything was written" is exactly what the fix buys
  assert.ok(written < total / 4,
    `the server was cut off (${written} of ${total} bytes)`);
  void aborted;
});

test('a body under the read cap is still trimmed to the display cap', async (t) => {
  // the guard must not turn a trimmable payload into an error
  const rows = Array.from({ length: 400 }, (_, index) => ({
    key: `DEMO-${index + 1}`, segment: 'review', note: 'x'.repeat(100),
  }));
  const served = await stub({ '*': { body: { ...ENVELOPE, rows, rows_total: rows.length } } });
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, titles: null });
  const body = parse(await call(tools, 'epics', {}));
  assert.equal(body.ok, true);
  assert.equal(body.truncated, true);
  assert.ok(body.rows_dropped > 0);
  assert.ok(byteLength(JSON.stringify(body)) <= DIGEST_CAP);
});
