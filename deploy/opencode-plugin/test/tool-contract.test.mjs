/* prd/99 — the tool contract: strict inputs, sprint addresses, aliases.
 *
 * The stub server records every request and answers the documented shapes. The
 * point of these tests is the **handshake**, not an answer: an unknown key never
 * reaches the network, an address is forwarded unchanged, and the server's own
 * failure (404 `unaddressable`, 409 `ambiguous`) survives to the model.
 */

import assert from 'node:assert/strict';
import http from 'node:http';
import { test } from 'node:test';

import { catalog } from '../lib/tools.js';

function envelope(extra = {}) {
  return {
    ok: true,
    as_of: '2026-12-05T05:00:44Z',
    tenant: 'demo',
    window: { days: 28, label: '28 days' },
    hours_mode: 'business',
    answer: 'the sprint the clock is in',
    kpis: [{ label: 'in sprint', value: 4, unit: 'stories', n: 4 }],
    rows: [],
    rows_total: 0,
    caveats: [],
    gaps: [],
    ...extra,
  };
}

async function stub(handler) {
  const requests = [];
  const server = http.createServer((req, res) => {
    const chunks = [];
    req.on('data', (chunk) => chunks.push(chunk));
    req.on('end', () => {
      const text = Buffer.concat(chunks).toString('utf8');
      let body = null;
      try {
        body = text ? JSON.parse(text) : null;
      } catch {
        body = text;
      }
      const url = new URL(req.url, 'http://stub');
      const request = {
        method: req.method, url: req.url, pathname: url.pathname,
        query: Object.fromEntries(url.searchParams), body,
      };
      requests.push(request);
      const reply = handler(request) || { status: 404, body: { error: 'not found' } };
      res.writeHead(reply.status || 200, { 'content-type': 'application/json' });
      res.end(typeof reply.body === 'string' ? reply.body : JSON.stringify(reply.body));
    });
  });
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const { port } = server.address();
  return {
    url: `http://127.0.0.1:${port}`,
    requests,
    get calls() { return requests.length; },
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

const AGGREGATE = {
  ok: true,
  shape: 'aggregate',
  catalog_version: '2026-12-06.1',
  document_version: 2,
  as_of: '2026-12-05T05:00:44Z',
  tenant: 'demo',
  tenant_source: 'configured',
  window: { days: 28, label: '28 days' },
  blocks: [{
    metric: 'review_wait', shape: 'aggregate', unit: 'h',
    rows_returned: 1, rows_total: 1,
    rows: [{ repo: 'DEMO/widget', n: 10, mean: 4.1, p50: 1.2 }],
  }],
  caveats: [], gaps: [], truncated: false,
};

/* --------------------------------------------------------------- strict args */

test('an unknown key is unknown_field on every digest tool, before the network', async (t) => {
  const served = await stub(() => ({ body: envelope() }));
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, tenant: 'demo', titles: null });

  const digestNames = tools
    .map((tool) => tool.name)
    .filter((name) => !['query', 'describe', 'what_next'].includes(name));
  for (const name of digestNames) {
    const tool = tools.find((entry) => entry.name === name);
    const declared = Object.keys(tool.input.properties);
    const body = parse(await call(tools, name, { not_a_key: 1 }));
    assert.equal(body.ok, false, name);
    assert.equal(body.tool, name);
    assert.equal(body.code, 'unknown_field', name);
    assert.equal(body.path, 'not_a_key', name);
    assert.deepEqual(body.valid, declared, `${name} names its declared keys`);
    assert.match(body.hint, /rejected, not ignored/i, name);
    assert.match(body.hint, /silently use the default/, name);
  }
  assert.equal(served.calls, 0, 'no unknown-key call reaches the network');
});

test('sprint({sprint: 17988}) is the reported default-swallowing bug, now rejected', async (t) => {
  const served = await stub(() => ({ body: envelope() }));
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, tenant: 'demo', titles: null });

  const body = parse(await call(tools, 'sprint', { sprint: 17988 }));
  assert.equal(body.ok, false);
  assert.equal(body.code, 'unknown_field');
  assert.equal(body.path, 'sprint');
  assert.deepEqual(body.valid, ['id'], 'the declared key is `id`');
  assert.match(body.hint, /Sprint addresses: id \(18568\), label \(S352\), number \(352\)/);
  assert.equal(served.calls, 0, 'it never returns the active sprint by accident');
});

test('a wrong type or pattern is invalid_value with the declared keys', async (t) => {
  const served = await stub(() => ({ body: envelope() }));
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, tenant: 'demo', titles: null });

  const number = parse(await call(tools, 'sprint', { id: 17988 }));
  assert.equal(number.code, 'invalid_value');
  assert.equal(number.path, 'id');
  assert.deepEqual(number.valid, ['id']);

  const malformed = parse(await call(tools, 'sprint', { id: 'last-ish' }));
  assert.equal(malformed.code, 'invalid_value');
  assert.equal(malformed.path, 'id');
  assert.match(malformed.hint, /Sprint addresses/);

  const days = parse(await call(tools, 'flow', { days: '28' }));
  assert.equal(days.code, 'invalid_value');
  assert.equal(days.path, 'days');

  assert.equal(served.calls, 0);
});

/* ------------------------------------------------------------------ addresses */

test('sprint label, number and id pass through and resolved is echoed', async (t) => {
  const served = await stub(() => ({
    body: envelope({ resolved: { id: 18568, label: 'S352', form: 'label' } }),
  }));
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, tenant: 'demo', titles: null });

  const first = parse(await call(tools, 'sprint', { id: 'S352' }));
  assert.equal(first.ok, true);
  assert.deepEqual(first.resolved, { id: 18568, label: 'S352', form: 'label' });
  assert.equal(served.requests[0].pathname, '/api/digest/sprint/S352',
    'the address reaches the server unchanged');

  await call(tools, 'sprint', { id: '352' });
  assert.equal(served.requests[1].pathname, '/api/digest/sprint/352');

  await call(tools, 'sprint', { id: '18568' });
  assert.equal(served.requests[2].pathname, '/api/digest/sprint/18568');

  await call(tools, 'sprint', {});
  assert.equal(served.requests[3].pathname, '/api/digest/sprint/active',
    'omitted is the documented default, and the server names it');
});

test('an unaddressable sprint keeps the server error, code, path, valid and hint', async (t) => {
  const served = await stub(() => ({
    status: 404,
    body: {
      ok: false,
      code: 'unaddressable',
      error: 'unknown sprint S999',
      path: 'address',
      valid: ['id', 'label', 'number', 'state'],
      hint: 'A sprint is addressable by id (e.g. 18568), label (e.g. S353), number (e.g. 353), or state.',
    },
  }));
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, tenant: 'demo', titles: null });

  const body = parse(await call(tools, 'sprint', { id: 'S999' }));
  assert.equal(body.ok, false);
  assert.equal(body.tool, 'sprint');
  assert.equal(body.code, 'unaddressable');
  assert.match(body.error, /unknown sprint S999/, 'the server sentence is not replaced');
  assert.equal(body.path, 'address');
  assert.deepEqual(body.valid, ['id', 'label', 'number', 'state']);
  assert.match(body.hint, /label \(e\.g\. S353\)/);
});

test('an ambiguous sprint keeps the 409 candidates instead of choosing one', async (t) => {
  const served = await stub(() => ({
    status: 409,
    body: {
      ok: false,
      code: 'ambiguous',
      error: 'sprint S400 matches 2 sprints: S400, S400',
      path: 'address',
      valid: ['id', 'label', 'number', 'state'],
      hint: 'Use the numeric id (or an unambiguous label) to choose one of the candidates.',
      candidates: [
        { id: 10, label: 'S400', state: 'closed', start: '2026-01-05T09:00:00' },
        { id: 11, label: 'S400', state: 'closed', start: '2026-02-02T09:00:00' },
      ],
    },
  }));
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, tenant: 'demo', titles: null });

  const body = parse(await call(tools, 'sprint', { id: 'S400' }));
  assert.equal(body.ok, false);
  assert.equal(body.code, 'ambiguous');
  assert.equal(body.candidates.length, 2);
  assert.deepEqual(body.candidates.map((row) => row.id), [10, 11]);
});

/* -------------------------------------------------------------------- aliases */

test('median and avg execute as p50 and mean, and the canonical form is echoed', async (t) => {
  const served = await stub((request) => (
    request.pathname === '/api/query' ? { body: AGGREGATE } : { body: { ok: true } }
  ));
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, tenant: 'demo', titles: null });

  const body = parse(await call(tools, 'query', {
    shape: 'aggregate',
    metrics: [{ name: 'review_wait', aggs: ['median', 'avg'] }],
    window: { days: 28 },
  }));
  assert.equal(body.ok, true);
  assert.deepEqual(served.requests[0].body.metrics[0].aggs, ['p50', 'mean']);
  assert.deepEqual(body.accepted_aliases, {
    'metrics[0].aggs[0]': { from: 'median', to: 'p50' },
    'metrics[0].aggs[1]': { from: 'avg', to: 'mean' },
  });
});

test('a canonical aggregate is forwarded untouched and echoes no alias', async (t) => {
  const served = await stub(() => ({ body: AGGREGATE }));
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, tenant: 'demo', titles: null });

  const body = parse(await call(tools, 'query', {
    shape: 'aggregate',
    metrics: [{ name: 'review_wait', aggs: ['mean', 'p50'] }],
    window: { days: 28 },
  }));
  assert.deepEqual(served.requests[0].body.metrics[0].aggs, ['mean', 'p50'],
    'mean is not rewritten to p50: they are different answers');
  assert.equal(body.accepted_aliases, undefined);
});

/* ------------------------------------------------------------------- describe */

test('describe what=addresses returns one entry per family, without the network', async (t) => {
  const served = await stub(() => ({ body: { ok: true } }));
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, tenant: 'demo', titles: null });

  const body = parse(await call(tools, 'describe', { what: 'addresses' }));
  assert.equal(body.ok, true);
  assert.equal(body.what, 'addresses');
  assert.deepEqual(body.families.map((family) => family.family), ['sprint', 'epic', 'ticket', 'pr', 'person']);
  const sprint = body.families[0];
  assert.deepEqual(sprint.forms.map((form) => form.form), ['id', 'label', 'number', 'state']);
  assert.equal(sprint.forms[0].example, '18568');
  assert.equal(sprint.forms[1].example, 'S353');
  assert.equal(sprint.forms[2].example, '353');
  assert.deepEqual(sprint.forms[3].values, ['active', 'next', 'previous', 'latest']);
  assert.match(sprint.forms[3].note, /snapshot/);
  for (const family of body.families) {
    assert.ok(family.forms.length > 0, `${family.family} has forms`);
    assert.ok(family.forms.every((form) => form.pattern || form.values), `${family.family} has patterns`);
    assert.ok(family.forms.some((form) => form.example), `${family.family} has an example`);
  }
  assert.equal(served.calls, 0);
});

test('describe what=addresses accepts one family and rejects an unknown one', async (t) => {
  const served = await stub(() => ({ body: { ok: true } }));
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, tenant: 'demo', titles: null });

  const one = parse(await call(tools, 'describe', { what: 'addresses', name: 'sprint' }));
  assert.equal(one.ok, true);
  assert.deepEqual(one.families.map((family) => family.family), ['sprint']);

  const missing = parse(await call(tools, 'describe', { what: 'addresses', name: 'widget' }));
  assert.equal(missing.ok, false);
  assert.equal(missing.code, 'invalid_describe');
  assert.equal(missing.path, 'name');
  assert.deepEqual(missing.valid, ['sprint', 'epic', 'ticket', 'pr', 'person']);
  assert.equal(served.calls, 0);
});

test('describe index names the address families', async (t) => {
  const served = await stub(() => ({ body: { ok: true, what: 'index' } }));
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, tenant: 'demo', titles: null });

  const body = parse(await call(tools, 'describe', {}));
  assert.deepEqual(body.address_families, ['sprint', 'epic', 'ticket', 'pr', 'person']);
});

/* ------------------------------------------------------------------ copy */

test('no catalogue copy claims a human label is rejected', () => {
  const { tools } = catalog({ url: 'http://127.0.0.1:9', titles: null });
  const sprint = tools.find((tool) => tool.name === 'sprint');
  assert.doesNotMatch(sprint.description, /rejected by the server|is rejected/i);
  assert.doesNotMatch(sprint.input.properties.id.description, /rejected/i);
  assert.match(sprint.description, /S-number label|label/);
  assert.match(sprint.description, /resolved/);
});
