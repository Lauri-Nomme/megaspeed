/* The `what_next` morning brief against a stub HTTP server (prd/98 Part B).
 *
 * Every assertion is about what a model would receive: the forwarded parameter
 * set, the key-shaped brief with titles where they fit, the 4 KB behaviour
 * (omit titles, never a blocker), and readable failures. No store, no network.
 */

import assert from 'node:assert/strict';
import fs from 'node:fs';
import http from 'node:http';
import os from 'node:os';
import path from 'node:path';
import { test } from 'node:test';

import { DIGEST_CAP, byteLength } from '../lib/client.js';
import { catalog } from '../lib/tools.js';

const DIGEST = {
  ok: true,
  as_of: '2026-12-06T05:00:00Z',
  tenant: 'demo',
  snapshot_age_h: 336,
  fresh: false,
  window: { days: 28, label: '28 days' },
  blockers_requested: 3,
  blockers: [{
    rank: 1,
    kind: 'duplicate_ticket',
    tickets: ['DEMO-1'],
    prs: ['DEMO/widget#21', 'DEMO/widget#91'],
    people: ['AbCd', 'EfGh'],
    score: 128,
    age_h: 40,
    pending: 2,
    why: 'two open PRs for one ticket; one is fully approved',
    actions: [{ person: 'AbCd', action: 'decide the canonical PR' }],
  }],
  people: [{
    person: 'AbCd',
    person_kind: 'human',
    wip: 2,
    next: {
      kind: 'review',
      pr: 'DEMO/widget#91',
      tickets: ['DEMO-2'],
      age_h: 0,
      ticket_state: 'open',
      why: 'one approval from landing',
    },
    alternates: [{ kind: 'merge', pr: 'DEMO/widget#21', tickets: ['DEMO-3'] }],
    authored: [{ pr: 'DEMO/widget#88', age_h: 5.05, has_reviewer: false, tickets: ['DEMO-4'] }],
  }],
  idle: { count: 9, suggestion: 'take a zero-reviewer PR or pair on the oldest one' },
  blocker_total: 5,
  caveats: ['store snapshot is 336 h old'],
  gaps: [{ field: 'assignee', why: 'not split from reporter yet' }],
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

/** A titles file in a temp dir; returns its path. */
function titlesFile(t, name, rows) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'megaspeed-titles-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const file = path.join(dir, name);
  fs.writeFileSync(file, ['key,summary,issuetype', ...rows].join('\n') + '\n');
  return file;
}

function padDigest(bytes) {
  const digest = JSON.parse(JSON.stringify(DIGEST));
  const current = byteLength(JSON.stringify(digest));
  const old = byteLength(JSON.stringify(digest.caveats[0]));
  digest.caveats = ['x'.repeat(Math.max(0, bytes - current + old))];
  return digest;
}

test('what_next is the fourteenth tool, with a closed bounded schema', () => {
  const { tools } = catalog({ url: 'http://127.0.0.1:9', titles: null });
  assert.equal(tools.length, 14);
  const tool = tools.find((entry) => entry.name === 'what_next');
  assert.ok(tool);
  assert.match(tool.description, /deterministic morning brief/);
  assert.match(tool.description, /team blockers/);
  assert.match(tool.description, /1–10/);
  assert.match(tool.description, /key-shaped/);
  assert.match(tool.description, /never shortened/);
  assert.equal(tool.input.type, 'object');
  assert.equal(tool.input.additionalProperties, false);
  assert.equal(tool.input.required, undefined, 'every argument is optional');
  assert.deepEqual(Object.keys(tool.input.properties).sort(), ['blockers', 'days', 'include_idle']);
  assert.equal(tool.input.properties.days.minimum, 1);
  assert.equal(tool.input.properties.days.maximum, 3650);
  assert.equal(tool.input.properties.blockers.minimum, 1);
  assert.equal(tool.input.properties.blockers.maximum, 10);
  assert.equal(tool.input.properties.include_idle.type, 'boolean');
  assert.equal(tool.options.namespace, 'megaspeed');
  assert.equal(tool.options.codemode, true);
});

test('what_next forwards days, blockers, include_idle and the tenant', async (t) => {
  const served = await stub({ '*': { body: DIGEST } });
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, tenant: 'demo', titles: null });

  const defaults = parse(await call(tools, 'what_next', {}));
  assert.equal(defaults.ok, true);
  assert.equal(served.requests[0],
    '/api/digest/what-next?days=28&blockers=3&include_idle=false&tenant=demo');
  assert.equal(defaults.snapshot_age_h, 336);
  assert.equal(defaults.titles.attached, 0, 'titles are reported even when unconfigured');
  assert.equal(defaults.titles.available, false);
  assert.match(defaults.titles.reason, /not configured/);

  await call(tools, 'what_next', { days: 90, blockers: 7, include_idle: true });
  assert.equal(served.requests[1],
    '/api/digest/what-next?days=90&blockers=7&include_idle=true&tenant=demo');

  // The documented default is 3 only when omitted; an explicit count is never
  // replaced by it.
  await call(tools, 'what_next', { blockers: 1 });
  const one = new URL(`http://stub${served.requests[2]}`).searchParams;
  assert.equal(one.get('blockers'), '1');
  assert.equal(one.get('days'), '28');
  assert.equal(one.get('include_idle'), 'false');
  assert.equal(one.get('tenant'), 'demo');
});

test('titles attach to every blocker and people placement, labelled user-file', async (t) => {
  const file = titlesFile(t, 'megaspeed-titles-demo-20261206.csv', [
    'DEMO-1,"One, the duplicate",story',
    'DEMO-2,Second ticket,task',
    'DEMO-3,Third ticket,story',
    'DEMO-4,Fourth ticket,bug',
    'DEMO-5,Ticket field,story',
    'DEMO-6,Epic field,epic',
    'DEMO-7,Key field,task',
  ]);
  const digest = JSON.parse(JSON.stringify(DIGEST));
  digest.blockers[0].ticket = 'DEMO-5';
  digest.blockers[0].epic = 'DEMO-6';
  digest.blockers[0].key = 'DEMO-7';
  const served = await stub({ '*': { body: digest } });
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, tenant: 'demo', titles_csv: file });

  const body = parse(await call(tools, 'what_next', { blockers: 3 }));
  const blocker = body.blockers[0];
  assert.deepEqual(blocker.tickets_titles, { 'DEMO-1': 'One, the duplicate' });
  assert.equal(blocker.title_source, 'user-file');
  assert.equal(blocker.title, 'Key field');
  assert.equal(blocker.issuetype, 'task');
  assert.equal(blocker.ticket_title, 'Ticket field');
  assert.equal(blocker.epic_title, 'Epic field');

  const next = body.people[0].next;
  assert.deepEqual(next.tickets_titles, { 'DEMO-2': 'Second ticket' });
  assert.equal(next.title_source, 'user-file');
  assert.deepEqual(body.people[0].alternates[0].tickets_titles, { 'DEMO-3': 'Third ticket' });
  assert.deepEqual(body.people[0].authored[0].tickets_titles, { 'DEMO-4': 'Fourth ticket' });

  assert.equal(body.titles.source, 'user-file');
  assert.equal(body.titles.attached, 7, 'four maps, three single fields');
  assert.equal(body.titles.omitted, 0);
  assert.equal(body.titles.rows, 7);
  assert.ok(byteLength(JSON.stringify(body)) <= DIGEST_CAP);
});

test('a title is capped at 120 characters and flagged', async (t) => {
  const long = 'L'.repeat(140);
  const file = titlesFile(t, 'megaspeed-titles-demo-20261206.csv', [`DEMO-1,${long},story`]);
  const served = await stub({ '*': { body: DIGEST } });
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, tenant: 'demo', titles_csv: file });
  const body = parse(await call(tools, 'what_next', {}));
  const title = body.blockers[0].tickets_titles['DEMO-1'];
  assert.equal(title.length, 120);
  assert.equal(body.blockers[0].title_truncated, true);
  assert.equal(body.titles.attached, 1);
});

test('a file naming another tenant attaches nothing and says so', async (t) => {
  const file = titlesFile(t, 'megaspeed-titles-other-20261206.csv', ['DEMO-1,One,story']);
  const served = await stub({ '*': { body: DIGEST } });
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, tenant: 'demo', titles_csv: file });
  const body = parse(await call(tools, 'what_next', {}));
  assert.equal(body.ok, true);
  assert.equal(body.blockers[0].tickets_titles, undefined);
  assert.equal(body.titles.attached, 0);
  assert.match(body.titles.warning, /file tenant other/);
  assert.match(body.titles.warning, /configured demo/);
});

test('a missing titles file is metadata only; the brief still answers', async (t) => {
  const served = await stub({ '*': { body: DIGEST } });
  t.after(() => served.close());
  const { tools } = catalog({
    url: served.url,
    tenant: 'demo',
    titles_csv: '/nonexistent/megaspeed-titles-demo-20261206.csv',
  });
  const body = parse(await call(tools, 'what_next', {}));
  assert.equal(body.ok, true);
  assert.equal(body.blockers[0].tickets_titles, undefined);
  assert.equal(body.titles.available, false);
  assert.match(body.titles.reason, /not found/);
  assert.equal(body.titles.attached, 0);
  assert.equal(body.titles.omitted, 0);
});

test('a near-4 KB brief omits titles, never a blocker or a number', async (t) => {
  const long = 'T'.repeat(120);
  const file = titlesFile(t, 'megaspeed-titles-demo-20261206.csv', [
    `DEMO-1,${long},story`,
    `DEMO-2,${long},story`,
    `DEMO-3,${long},story`,
    `DEMO-4,${long},story`,
  ]);
  const digest = padDigest(3900);
  assert.ok(byteLength(JSON.stringify(digest)) >= 3880);
  assert.ok(byteLength(JSON.stringify(digest)) <= DIGEST_CAP);
  const served = await stub({ '*': { body: digest } });
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, tenant: 'demo', titles_csv: file });

  const body = parse(await call(tools, 'what_next', { blockers: 3 }));
  const bytes = byteLength(JSON.stringify(body));
  assert.ok(bytes <= DIGEST_CAP, `${bytes} bytes`);
  assert.equal(body.ok, true);
  assert.equal(body.blockers.length, 1, 'the blocker survives');
  assert.equal(body.blockers[0].tickets.length, 1);
  assert.equal(body.blockers[0].tickets[0], 'DEMO-1');
  assert.equal(body.blockers[0].score, 128);
  assert.equal(body.people.length, 1, 'the person survives');
  assert.equal(body.blocker_total, 5);
  assert.equal(body.snapshot_age_h, 336);
  assert.equal(body.titles.attached, 0, 'no title fits beside the brief');
  assert.equal(body.titles.omitted, 4, 'every offered title is counted as omitted');
});

test('failed calls are readable: 400, 429, 503 and a timeout', async (t) => {
  const bad = await stub({
    '*': {
      status: 400,
      body: {
        ok: false,
        code: 'invalid_days',
        error: 'days must be <= 3650',
        path: 'days',
        valid: ['days', 'blockers', 'include_idle'],
      },
    },
  });
  t.after(() => bad.close());
  const { tools: badTools } = catalog({ url: bad.url, tenant: 'demo', titles: null });
  const badBody = parse(await call(badTools, 'what_next', {}));
  assert.equal(badBody.ok, false);
  assert.equal(badBody.code, 'invalid_days');
  assert.equal(badBody.tool, 'what_next');
  assert.match(badBody.error, /days must be <= 3650/);
  assert.equal(badBody.path, 'days');
  assert.deepEqual(badBody.valid, ['days', 'blockers', 'include_idle']);
  assert.match(badBody.hint, /days is 1–3650/);

  for (const status of [429, 503]) {
    const served = await stub({ '*': { status, body: { error: `server said ${status}` } } });
    t.after(() => served.close());
    const { tools } = catalog({ url: served.url, tenant: 'demo', titles: null });
    const body = parse(await call(tools, 'what_next', {}));
    assert.equal(body.ok, false);
    assert.equal(body.code, `http_${status}`);
    assert.match(body.error, new RegExp(`server said ${status}`));
    assert.ok(body.hint);
  }

  const slow = await stub({ '*': { body: DIGEST, delay: 250 } });
  t.after(() => slow.close());
  const { tools: slowTools } = catalog({ url: slow.url, tenant: 'demo', timeoutMs: 30, titles: null });
  const timedOut = parse(await call(slowTools, 'what_next', {}));
  assert.equal(timedOut.ok, false);
  assert.equal(timedOut.code, 'timeout');
  assert.match(timedOut.error, /timed out after 30 ms/);
  assert.match(timedOut.hint, /retry/);
});

test('the closed schema rejects bad bounds and unknown keys before the network', async (t) => {
  const served = await stub({ '*': { body: DIGEST } });
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, tenant: 'demo', titles: null });

  for (const [input, field] of [
    [{ blockers: 0 }, 'blockers'],
    [{ blockers: 11 }, 'blockers'],
    [{ blockers: 2.5 }, 'blockers'],
    [{ days: 0 }, 'days'],
    [{ days: 3651 }, 'days'],
    [{ include_idle: 'yes' }, 'include_idle'],
    [{ tenant: 'other' }, 'tenant'],
    [{ free_text: 'who is blocking whom' }, 'free_text'],
  ]) {
    const body = parse(await call(tools, 'what_next', input));
    assert.equal(body.ok, false, `${JSON.stringify(input)} is refused`);
    assert.equal(body.code, 'invalid_arguments');
    assert.equal(body.path, field);
    assert.ok(Array.isArray(body.valid));
  }
  assert.equal(served.requests.length, 0, 'nothing reached the network');
});

test('an unreachable server is a readable failure, never a throw', async () => {
  const { tools } = catalog({ url: 'http://127.0.0.1:9', timeoutMs: 200, titles: null });
  const result = await call(tools, 'what_next', {});
  const body = parse(result);
  assert.equal(body.ok, false);
  assert.equal(body.code, 'unreachable');
  assert.ok(body.hint);
  assert.equal(result.metadata.ok, false);
});
