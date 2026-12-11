/* The prd/96 query-protocol tools against a stub HTTP server.
 *
 * The server implementation is being written in parallel, so these tests pin
 * the **documented wire contract**: the GET catalog shape and the POST query
 * envelope. No store, no network, no opencode package.
 */

import assert from 'node:assert/strict';
import fs from 'node:fs';
import http from 'node:http';
import os from 'node:os';
import path from 'node:path';
import { test } from 'node:test';

import { byteLength, DEFAULT_TIMEOUT_MS } from '../lib/client.js';
import {
  attachQueryTitles, buildSummary, summaryNumbers, DESCRIBE_SCHEMA, QUERY_SCHEMA,
  DESCRIBE_CAP, QUERY_WIRE_CAP,
} from '../lib/query.js';
import { catalog } from '../lib/tools.js';

const CATALOG = {
  ok: true,
  catalog_version: '2026-12-05.1',
  document_version: 2,
  as_of: '2026-12-05T05:00:44Z',
  limits: { metrics: 3, group_by: 2, limit: 25, points_per_series: 60, window_days: 3650 },
  snapshots: { as_of: '2026-12-05T05:00:44Z' },
  metrics: [
    {
      name: 'review_wait',
      label: 'Review wait (a reviewer\'s ball)',
      unit: 'h',
      sample: 'episode',
      min_n: 5,
      dims: ['person', 'repo', 'ticket', 'epic'],
      aggs: ['count', 'count_distinct', 'mean', 'p50', 'p75', 'p85', 'p90', 'max'],
    },
  ],
  dimensions: [
    { name: 'repo', type: 'string', cardinality: 'low', title_bearing: false },
    { name: 'ticket', type: 'string', cardinality: 'high', title_bearing: true },
  ],
  shapes: ['aggregate', 'series', 'rows', 'point', 'compare'],
  capabilities: ['join', 'absence', 'correlation', 'cohort'],
  entity_fields: [{ name: 'pr', fields: ['pr', 'tickets', 'state'] }],
  values: [{ id: 'DEMO/widget' }, { id: 'DEMO/api' }],
  annotations: [],
};

/** A stub that records method/url/body and answers `{status, body, delay}`. */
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
        method: req.method,
        url: req.url,
        pathname: url.pathname,
        query: Object.fromEntries(url.searchParams),
        body,
        headers: req.headers,
      };
      requests.push(request);
      const reply = handler(request) || { status: 404, body: { detail: 'not found' } };
      const send = () => {
        res.writeHead(reply.status || 200, { 'content-type': 'application/json' });
        res.end(typeof reply.body === 'string' ? reply.body : JSON.stringify(reply.body));
      };
      if (reply.delay) setTimeout(send, reply.delay);
      else send();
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

/** A catalog stub: answers the section asked for, plus the shared catalog facts. */
function catalogReply(request) {
  const section = request.query.section || 'index';
  return {
    body: {
      ...CATALOG,
      what: section,
      ...(request.query.name ? { name: request.query.name } : {}),
    },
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

function queryResponse(overrides = {}) {
  return {
    ok: true,
    shape: 'aggregate',
    catalog_version: '2026-12-05.1',
    document_version: 2,
    as_of: '2026-12-05T05:00:44Z',
    tenant: 'demo',
    tenant_source: 'configured',
    window: { days: 28, label: '28 days', start: '2026-11-07', end: '2026-12-05' },
    group_by: ['repo'],
    fanout: [],
    blocks: [
      {
        metric: 'review_wait',
        shape: 'aggregate',
        unit: 'h',
        basis: 'business',
        sample: 'episode',
        cohort: 'completed',
        window_kind: 'overlapped',
        window: { start: '2026-11-07', end: '2026-12-05' },
        clip: false,
        straddling_n: 13,
        fanout: [],
        min_n: 5,
        n_basis: 'samples',
        rows_returned: 2,
        rows_total: 2,
        columns: ['repo', 'n', 'mean', 'p50', 'p85'],
        rows: [
          { repo: 'DEMO/widget', n: 241, mean: 4.1, p50: 1.2, p85: 8.0 },
          { repo: 'DEMO/api', n: 88, mean: 6.4, p50: 2.5, p85: 11.0 },
        ],
      },
    ],
    caveats: [],
    gaps: [],
    truncated: false,
    server_ms: 12,
    bytes: 640,
    query_id: 'q1',
    ...overrides,
  };
}

/** A titles file with the exporter's filename for `tenant`. */
function titlesFile(t, {
  tenant = 'demo', mtimeMs = null, rows = null,
} = {}) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'megaspeed-query-titles-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const file = path.join(dir, `megaspeed-titles-${tenant}-20261205.csv`);
  const body = rows || [
    'key,summary,issuetype',
    'DEMO-1,First ticket,story',
    'DEMO-2,Second ticket,bug',
    'DEMO-3,Third ticket,task',
    'DEMO-4,Fourth ticket,task',
    'DEMO-5,Fifth ticket,task',
    'DEMO-6,Sixth ticket,task',
    'DEMO-7,Seventh ticket,task',
    `DEMO-9,${'x'.repeat(140)},task`,
  ].join('\n') + '\n';
  fs.writeFileSync(file, body);
  if (mtimeMs !== null) {
    const stamp = new Date(mtimeMs);
    fs.utimesSync(file, stamp, stamp);
  }
  return file;
}

function collectNumbers(value, out = new Set()) {
  if (typeof value === 'number' && Number.isFinite(value)) out.add(value);
  else if (Array.isArray(value)) for (const item of value) collectNumbers(item, out);
  else if (value && typeof value === 'object') for (const item of Object.values(value)) collectNumbers(item, out);
  return out;
}

/* ------------------------------------------------------------------ schema */

test('every object in the loader schema declares additionalProperties (open surface, closed validator)', () => {
  const visited = new Set();
  function walk(schema, path) {
    if (!schema || typeof schema !== 'object' || visited.has(schema)) return;
    visited.add(schema);
    if (Array.isArray(schema.oneOf)) for (const branch of schema.oneOf) walk(branch, `${path}|oneOf`);
    const isObject = schema.type === 'object'
      || (schema.type === undefined && (schema.properties || schema.additionalProperties));
    if (isObject && schema.additionalProperties === undefined) {
      assert.fail(`${path} is an object without additionalProperties`);
    }
    for (const [key, nested] of Object.entries(schema.properties || {})) walk(nested, `${path}.${key}`);
    if (schema.items) walk(schema.items, `${path}[]`);
    if (schema.additionalProperties && typeof schema.additionalProperties === 'object') {
      walk(schema.additionalProperties, `${path}{}`);
    }
  }
  walk(QUERY_SCHEMA, 'query');
  walk(DESCRIBE_SCHEMA, 'describe');

  // The surface must be open so the OpenCode loader does not strip a key before
  // the plugin can reject it (QA M11); the validator remains closed below.
  assert.equal(QUERY_SCHEMA.additionalProperties, true);
  assert.equal(QUERY_SCHEMA.properties.metrics.items.additionalProperties, true);
  assert.equal(QUERY_SCHEMA.properties.compare.additionalProperties, true);
  assert.equal(QUERY_SCHEMA.properties.filters.additionalProperties.additionalProperties, true,
    'dimension filter bodies stay open so unknown operators reach the validator');
  assert.equal(QUERY_SCHEMA.properties.filters.additionalProperties.properties.range.additionalProperties,
    true);
  assert.equal(DESCRIBE_SCHEMA.additionalProperties, true);
});

test('the query schema is closed at every level and rejects before any request', async (t) => {
  const served = await stub(catalogReply);
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, tenant: 'demo', titles: null });

  const cases = [
    [{ shape: 'aggregate', bogus: 1 }, 'bogus'],
    [{ shape: 'aggregate', metrics: [{ name: 'review_wait', bogus: true }] }, 'metrics[0].bogus'],
    [{ shape: 'aggregate', metrics: [{ name: 'review_wait', aggs: ['count', 3] }] }, 'metrics[0].aggs[1]'],
    [{ shape: 'aggregate', window: { days: 28, extra: 1 } }, 'window.extra'],
    [{ shape: 'aggregate', window: {} }, 'window'],
    [{ shape: 'aggregate', group_by: [{ dim: 'repo', oops: 1 }] }, 'group_by[0].oops'],
    [{ shape: 'aggregate', filters: { repo: { range: { nope: 1 } } } }, 'filters.repo.range.nope'],
    [{ shape: 'aggregate', filters: { repo: { exists: 'yes' } } }, 'filters.repo.exists'],
    [{ shape: 'rows', entity: 'pr', where: { waiting_hours: { exists: true } } }, 'where.waiting_hours.exists'],
    [{ shape: 'aggregate', compare: { mode: 'previous', bogus: 1 } }, 'compare.bogus'],
    [{ shape: 'aggregate', reference: { metric: 'x', quantile: 0.5, extra: 1 } }, 'reference.extra'],
    [{ shape: 'distribution' }, 'shape'],
    [{ shape: 'aggregate', limit: 26 }, 'limit'],
    [{ shape: 'aggregate', limit: 0 }, 'limit'],
    [{ shape: 'aggregate', metrics: [] }, 'metrics'],
    [{ shape: 'aggregate', metrics: Array.from({ length: 4 }, () => ({ name: 'wip' })) }, 'metrics'],
    [{ shape: 'aggregate', group_by: [{ dim: 'a' }, { dim: 'b' }, { dim: 'c' }] }, 'group_by'],
    [{ shape: 'aggregate', bucket: 'fortnight' }, 'bucket'],
    [{ shape: 'aggregate', at: 5 }, 'at'],
    [{ shape: 'aggregate', tenant: 'other' }, 'tenant'],
    [{ metrics: [{ name: 'review_wait' }] }, 'shape'],
    [['not', 'a', 'document'], ''],
  ];
  for (const [input, expectedPath] of cases) {
    const body = parse(await call(tools, 'query', input));
    assert.equal(body.ok, false, `${JSON.stringify(input)} is rejected`);
    assert.equal(body.code, 'invalid_document');
    assert.match(body.path, new RegExp(`^${expectedPath.replace(/[[\]]/g, '\\$&')}`), `${JSON.stringify(input)} → ${body.path}`);
    assert.equal(body.tool, 'query');
    assert.equal(typeof body.error, 'string');
    assert.ok(body.error.length > 0);
  }
  // a valid enum failure carries the bounded valid list
  const shape = parse(await call(tools, 'query', { shape: 'distribution' }));
  assert.deepEqual(shape.valid, ['aggregate', 'series', 'rows', 'point', 'compare']);
  assert.equal(served.calls, 0, 'no invalid document reaches the network');
});

/* -------------------------------------------------------------- forwarding */

test('every shape forwards exactly the documented fields, adds v, and sends the tenant', async (t) => {
  const served = await stub((request) => (
    request.pathname === '/api/query' ? { body: queryResponse() } : catalogReply(request)
  ));
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, tenant: 'demo', titles: null });

  const cases = [
    {
      input: {
        shape: 'aggregate',
        metrics: [{ name: 'review_wait', aggs: ['count', 'mean', 'p50', 'p85'], cohort: 'completed', window_kind: 'overlapped' }],
        window: { days: 28 },
        group_by: [{ dim: 'repo', fanout: 'primary' }],
        clip: false,
        filters: { repo: { in: ['DEMO/widget'] }, ticket: { exists: true } },
        order_by: ['p85'],
        limit: 10,
        min_n: 5,
        fields: ['repo', 'n', 'mean', 'p50', 'p85'],
      },
    },
    {
      input: {
        shape: 'series',
        metrics: [{ name: 'review_wait', aggs: ['p50', 'p85'] }],
        window: { days: 90 },
        bucket: 'week',
        group_by: [{ dim: 'repo' }],
      },
    },
    {
      input: {
        shape: 'series',
        metrics: [{ name: 'review_wait', aggs: ['count'] }],
        window: { days: 90 },
        bucket: 'monthday',
        gap: 'drop',
      },
    },
    {
      input: {
        shape: 'rows',
        entity: 'pr',
        window: { days: 28 },
        where: { waiting_hours: { range: { gte: 40 } } },
        fields: ['pr', 'tickets', 'state', 'waiting_hours'],
        order_by: ['waiting_hours'],
        limit: 20,
      },
    },
    {
      input: {
        shape: 'rows',
        entity: 'ticket',
        where: { open_prs: { range: { gte: 2 } } },
        fields: ['key', 'state', 'open_prs', 'prs'],
        limit: 10,
      },
    },
    {
      input: {
        shape: 'point',
        entity: 'holder',
        at: 'snapshot',
        filters: { pr: { in: ['DEMO/widget#123'] } },
        fields: ['pr', 'tickets', 'holders', 'pending', 'approved', 'phase'],
      },
    },
    {
      input: {
        shape: 'compare',
        metrics: [{ name: 'review_wait', aggs: ['p50', 'p85'] }],
        window: { days: 28 },
        compare: { mode: 'previous' },
        group_by: [{ dim: 'repo' }],
      },
    },
  ];

  for (const { input } of cases) {
    const result = await call(tools, 'query', input);
    assert.equal(parse(result).ok, true, `${input.shape} answers`);
    const sent = served.requests[served.requests.length - 1];
    assert.equal(sent.method, 'POST');
    assert.equal(sent.pathname, '/api/query');
    assert.equal(sent.query.tenant, 'demo', 'the configured tenant is the boundary');
    assert.equal(sent.headers['content-type'], 'application/json');
    assert.deepEqual(sent.body, { ...input, v: 2 }, `${input.shape} adds only v`);
  }
});

test('a relative window forwards start and end, and no tenant sends none', async (t) => {
  const served = await stub(() => ({ body: queryResponse() }));
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, titles: null });
  const input = {
    shape: 'aggregate',
    metrics: [{ name: 'review_wait' }],
    window: { start: '2026-11-01', end: '2026-11-08' },
  };
  await call(tools, 'query', input);
  const sent = served.requests[0];
  assert.equal(sent.query.tenant, undefined, 'no configured tenant is not invented');
  assert.deepEqual(sent.body.window, { start: '2026-11-01', end: '2026-11-08' });
});

test('the plugin adds document_version as v from the catalog it has seen', async (t) => {
  const served = await stub((request) => (
    request.pathname === '/api/query'
      ? { body: queryResponse({ document_version: 3 }) }
      : { body: { ...CATALOG, document_version: 3 } }
  ));
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, tenant: 'demo', titles: null });

  const described = parse(await call(tools, 'describe', { what: 'index' }));
  assert.equal(described.document_version, 3);
  await call(tools, 'query', { shape: 'aggregate', metrics: [{ name: 'review_wait' }], window: { days: 28 } });
  assert.equal(served.requests[1].body.v, 3);
});

test('document_version can be configured before the first catalog call', async (t) => {
  const served = await stub(() => ({ body: queryResponse() }));
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, tenant: 'demo', titles: null, document_version: 2 });
  await call(tools, 'query', { shape: 'aggregate', metrics: [{ name: 'review_wait' }] });
  assert.equal(served.requests[0].body.v, 2);
});

/* ------------------------------------------------------------------ errors */

test('a 400 body is surfaced verbatim with code, path and bounded valid', async (t) => {
  const served = await stub(() => ({
    status: 400,
    body: {
      ok: false,
      code: 'unknown_aggregate',
      error: 'unknown aggregate "p99" for review_wait',
      path: 'metrics[0].aggs[2]',
      hint: 'valid: count, count_distinct, mean, p50, p75, p85, p90, max',
      valid: ['count', 'count_distinct', 'mean', 'p50', 'p75', 'p85', 'p90', 'max'],
    },
  }));
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, tenant: 'demo', titles: null });
  const body = parse(await call(tools, 'query', {
    shape: 'aggregate',
    metrics: [{ name: 'review_wait', aggs: ['p99'] }],
    window: { days: 28 },
  }));
  assert.equal(body.ok, false);
  assert.equal(body.code, 'unknown_aggregate');
  assert.equal(body.error, 'unknown aggregate "p99" for review_wait');
  assert.equal(body.path, 'metrics[0].aggs[2]');
  assert.deepEqual(body.valid, ['count', 'count_distinct', 'mean', 'p50', 'p75', 'p85', 'p90', 'max']);
  assert.equal(body.hint, 'valid: count, count_distinct, mean, p50, p75, p85, p90, max');
  assert.equal(body.status, 400);
});

test('404, 429 and 503 are readable failures with their server codes', async (t) => {
  const replies = {
    404: { ok: false, code: 'unknown_tenant', error: 'unknown tenant demo-x' },
    429: { ok: false, code: 'busy', error: 'two queries are already running' },
    503: { ok: false, code: 'store_unreadable', error: 'the bundle could not be built' },
  };
  for (const [status, body] of Object.entries(replies)) {
    const served = await stub(() => ({ status: Number(status), body }));
    t.after(() => served.close());
    const { tools } = catalog({ url: served.url, tenant: 'demo', titles: null });
    const result = parse(await call(tools, 'query', { shape: 'aggregate', metrics: [{ name: 'wip' }] }));
    assert.equal(result.ok, false);
    assert.equal(result.code, body.code, `${status} keeps the code`);
    assert.equal(result.error, body.error);
    assert.equal(result.status, Number(status));
    assert.equal(typeof result.hint, 'string');
    assert.ok(result.hint.length > 0);
  }
});

test('a timeout and an unreachable server are failures, never throws', async (t) => {
  const slow = await stub(() => ({ body: queryResponse(), delay: 250 }));
  t.after(() => slow.close());
  const timed = catalog({ url: slow.url, tenant: 'demo', titles: null, timeoutMs: 30 });
  const timeout = parse(await call(timed.tools, 'query', { shape: 'aggregate', metrics: [{ name: 'wip' }] }));
  assert.equal(timeout.ok, false);
  assert.equal(timeout.code, 'timeout');
  assert.match(timeout.error, /timed out after 30 ms/);
  assert.match(timeout.hint, /retry/i);

  const down = catalog({ url: 'http://127.0.0.1:9', tenant: 'demo', titles: null, timeoutMs: 200 });
  const unreachable = parse(await call(down.tools, 'query', { shape: 'aggregate', metrics: [{ name: 'wip' }] }));
  assert.equal(unreachable.ok, false);
  assert.equal(unreachable.code, 'unreachable');
  assert.match(unreachable.hint, /server running/i);
});

test('the default transport budget is still 15 s', () => {
  assert.equal(DEFAULT_TIMEOUT_MS, 15000);
});

/* ----------------------------------------------------------------- summary */

test('a single-block response gets one sentence whose numbers the block backs', async (t) => {
  const served = await stub(() => ({ body: queryResponse() }));
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, tenant: 'demo', titles: null });
  const body = parse(await call(tools, 'query', {
    shape: 'aggregate', metrics: [{ name: 'review_wait' }], window: { days: 28 },
  }));
  assert.equal(typeof body.summary, 'string');
  assert.match(body.summary, /^review_wait/);
  assert.match(body.summary, /n=241/);
  assert.match(body.summary, /p85 8 h/);
  const backed = collectNumbers(body.blocks[0]);
  for (const token of summaryNumbers(body.summary)) {
    assert.ok(backed.has(Number(token)), `${token} is a number in the block`);
  }
});

test('the summary is omitted for compare and for more than one block', async (t) => {
  const compare = {
    ...queryResponse({ shape: 'compare' }),
    blocks: [{
      shape: 'compare',
      left: { metric: 'review_wait', shape: 'aggregate', rows: [{ n: 10, p50: 2 }], rows_returned: 1, rows_total: 1 },
      right: { metric: 'review_wait', shape: 'aggregate', rows: [{ n: 12, p50: 3 }], rows_returned: 1, rows_total: 1 },
      delta: { n_left: 10, n_right: 12 },
    }],
  };
  const served = await stub((request) => (
    request.pathname === '/api/query'
      ? { body: JSON.parse(JSON.stringify(compare)) }
      : catalogReply(request)
  ));
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, tenant: 'demo', titles: null });
  const body = parse(await call(tools, 'query', {
    shape: 'compare', metrics: [{ name: 'review_wait' }], window: { days: 28 }, compare: { mode: 'previous' },
  }));
  assert.equal(body.summary, undefined, 'never for compare');

  const two = { ...queryResponse(), blocks: [queryResponse().blocks[0], { ...queryResponse().blocks[0], metric: 'wip' }] };
  const served2 = await stub(() => ({ body: two }));
  t.after(() => served2.close());
  const second = catalog({ url: served2.url, tenant: 'demo', titles: null });
  const multi = parse(await call(second.tools, 'query', {
    shape: 'aggregate', metrics: [{ name: 'review_wait' }, { name: 'wip' }], window: { days: 28 },
  }));
  assert.equal(multi.summary, undefined, 'never for multiple blocks');
});

test('the summary never quotes a title', async (t) => {
  const file = titlesFile(t);
  const served = await stub(() => ({
    body: queryResponse({
      blocks: [{
        ...queryResponse().blocks[0],
        rows: [{ ticket: 'DEMO-1', n: 3, mean: 2.5 }],
        rows_returned: 1,
        rows_total: 1,
      }],
    }),
  }));
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, tenant: 'demo', titles_csv: file });
  const body = parse(await call(tools, 'query', {
    shape: 'aggregate', metrics: [{ name: 'review_wait' }], window: { days: 28 },
  }));
  assert.equal(body.blocks[0].rows[0].ticket_title, 'First ticket');
  assert.equal(typeof body.summary, 'string');
  assert.doesNotMatch(body.summary, /First ticket/);
});

test('buildSummary refuses a sentence whose number is not in the block', () => {
  const block = {
    metric: 'review_wait', shape: 'aggregate', unit: 'h', rows_total: 1, rows_returned: 1,
    rows: [{ repo: 'DEMO/widget', n: 2, mean: 1.5 }],
  };
  const sentence = buildSummary({ shape: 'aggregate', blocks: [block] });
  assert.equal(sentence, 'review_wait for DEMO/widget: n=2, mean 1.5 h.');
});

test('an aggregate whose unit the summariser cannot know is omitted, not guessed', () => {
  const sentence = buildSummary({
    shape: 'aggregate',
    blocks: [{
      metric: 'review_wait', shape: 'aggregate', unit: 'h', rows_total: 1, rows_returned: 1,
      rows: [{ repo: 'DEMO/widget', n: 2, median_wait: 1.5 }],
    }],
  });
  assert.equal(sentence, 'review_wait for DEMO/widget: n=2.');
  assert.doesNotMatch(sentence, /median_wait|1\.5/);
});

test('an empty single block still summarises its zero rows', () => {
  const sentence = buildSummary({
    shape: 'aggregate',
    blocks: [{ metric: 'review_wait', shape: 'aggregate', rows: [], rows_total: 0, rows_returned: 0 }],
  });
  assert.equal(sentence, 'review_wait: 0 rows.');
});

test('each aggregate is quoted with its own unit and label (QA B5)', () => {
  const cases = [
    [{
      shape: 'aggregate',
      group_by: ['epic'],
      blocks: [{
        metric: 'review_wait', shape: 'aggregate', unit: 'h', rows_total: 1, rows_returned: 1,
        rows: [{ epic: 'DEMO-52121', epic_state: 'open', n: 95, count_distinct: 95 }],
      }],
    }, 'review_wait for epic DEMO-52121: n=95, count_distinct 95 items.'],
    [{
      shape: 'aggregate',
      blocks: [{
        metric: 'first_review', shape: 'aggregate', unit: 'h', pair: 'size_wait',
        slope_key: 'slope_h_per_100_lines', slope_unit: 'h/100 lines',
        rows_total: 1, rows_returned: 1,
        rows: [{ n: 263, r: 0.119, slope_h_per_100_lines: 0.09, coverage: 1 }],
      }],
    }, 'first_review (size_wait): r=0.119, n=263, slope 0.09 h/100 lines, coverage 1.00.'],
    [{
      shape: 'aggregate',
      blocks: [{
        metric: 'first_review', shape: 'aggregate', histogram: 'pr_size_lines', unit: 'lines',
        n: 286, eligible: 286, coverage: 1, counts: [1904, 543, 93],
      }],
    }, 'first_review histogram: n=286, coverage 1.00.'],
    [{
      shape: 'aggregate',
      blocks: [{
        metric: 'review_wait', shape: 'aggregate', unit: 'h', rows_total: 1, rows_returned: 1,
        reference_value: 6.09, reference_n: 185, reference_quantile: 'p85',
        rows: [{ n: 286, p85: 8, over: 74, share: 0.259 }],
      }],
    }, 'review_wait: 74 of 286 over 6.09 h (p85).'],
    [{
      shape: 'aggregate',
      blocks: [{
        metric: 'throughput', shape: 'aggregate', unit: 'items', sample: 'pr/story',
        rows_total: 1, rows_returned: 1, rows: [{ n: 101, sum: 101 }],
      }],
    }, 'throughput: n=101, sum 101 items.'],
    [{
      shape: 'aggregate',
      group_by: ['epic'],
      blocks: [{
        metric: 'story_count', shape: 'aggregate', unit: 'stories',
        rows_total: 1, rows_returned: 1,
        rows: [{ epic: null, epic_state: 'missing', n: 86 }],
      }],
    }, 'story_count for epic (missing): n=86.'],
    [{
      shape: 'aggregate',
      group_by: ['epic'],
      blocks: [{
        metric: 'review_wait', shape: 'aggregate', unit: 'h',
        rows_total: 25, rows_returned: 1,
        rows: [{ epic: 'DEMO-52121', epic_state: 'open', n: 92, mean: 4.1, p50: 1.2, p85: 8 }],
      }],
    }, 'review_wait for epic DEMO-52121: n=92, mean 4.1 h, p50 1.2 h, p85 8 h (1 of 25 groups).'],
  ];
  for (const [envelope, expected] of cases) {
    assert.equal(buildSummary(envelope), expected);
  }
});

test('a censored, pending, suppressed or composite block gets no sentence', () => {
  assert.equal(buildSummary({
    blocks: [{ metric: 'cycle', shape: 'aggregate', unit: 'h', censored: true, rows: [{ n: 8, mean: 3 }] }],
  }), null, 'a censored cohort is not a finished measurement');
  assert.equal(buildSummary({
    blocks: [{ entity: 'epic', shape: 'rows', pending: true, rows_total: 169, rows_returned: 1, rows: [{ epic: 'DEMO-1' }] }],
  }), null, 'a pending fact is not a measurement');
  assert.equal(buildSummary({
    blocks: [{
      metric: 'review_wait', shape: 'aggregate', unit: 'h',
      rows: [{ person: 'AbCd', n: 2, mean: 1, suppressed: true }],
    }],
  }), null, 'a suppressed row is not a number to quote');
});

test('rows and point summaries state the entity and its population, never a column value', () => {
  const rows = {
    entity: 'pr',
    shape: 'rows',
    fields: ['pr', 'tickets', 'state', 'waiting_hours'],
    rows_total: 1,
    rows_returned: 1,
    rows: [{
      pr: 'DEMO/widget#11030', tickets: ['DEMO-56715'], state: 'open', waiting_hours: 40,
    }],
  };
  assert.equal(buildSummary({ shape: 'rows', blocks: [rows] }), 'pr rows: 1 of 1.');
  assert.doesNotMatch(buildSummary({ shape: 'rows', blocks: [rows] }), /40|open/);

  assert.equal(buildSummary({
    shape: 'rows',
    blocks: [{ ...rows, rows_total: 8, rows_returned: 1 }],
  }), 'pr rows: 1 of 8.');

  assert.equal(buildSummary({
    shape: 'point',
    blocks: [{
      entity: 'holder', shape: 'point', at: '2026-11-22T05:00:44Z',
      rows_total: 8, rows_returned: 8,
      rows: [{ pr: 'DEMO/widget#11030', phase: 'review' }],
    }],
  }), 'holder point: 8 of 8.');
});

test('gap is in the query schema and a zero series answers with zero points', async (t) => {
  assert.deepEqual(QUERY_SCHEMA.properties.gap.enum, ['null', 'zero', 'drop']);

  const series = {
    ok: true,
    shape: 'series',
    catalog_version: '2026-12-05.1',
    document_version: 2,
    blocks: [{
      metric: 'review_wait', shape: 'series', unit: 'h', bucket: 'week', gap: 'zero',
      series: [{
        points_total: 2,
        points_returned: 2,
        points: [
          { bucket: '2026-11-01', n: 6, p85: 0 },
          { bucket: '2026-11-08', n: 52, p85: 7.36 },
        ],
      }],
    }],
    caveats: [], gaps: [], truncated: false,
  };
  const served = await stub((request) => (
    request.pathname === '/api/query' ? { body: series } : catalogReply(request)
  ));
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, tenant: 'demo', titles: null });
  const body = parse(await call(tools, 'query', {
    shape: 'series', metrics: [{ name: 'review_wait' }], window: { days: 14 }, bucket: 'week', gap: 'zero',
  }));
  assert.equal(body.ok, true);
  assert.equal(served.requests[0].body.gap, 'zero', 'the loader now forwards gap');
  assert.equal(body.blocks[0].gap, 'zero');
  assert.equal(body.blocks[0].series[0].points[0].p85, 0, 'an empty bucket is zero, not null');

  const rejected = parse(await call(tools, 'query', {
    shape: 'series', metrics: [{ name: 'review_wait' }], window: { days: 14 }, bucket: 'week', gap: 'forward',
  }));
  assert.equal(rejected.ok, false);
  assert.equal(rejected.code, 'invalid_document');
  assert.equal(rejected.path, 'gap');
  assert.deepEqual(rejected.valid, ['null', 'zero', 'drop']);
  assert.equal(served.calls, 1, 'an unknown gap policy never reaches the network');
});

test('prd/103: the folded buckets are accepted, a misspelling lists them, and bucket_axis passes through', async (t) => {
  const folded = {
    ok: true,
    shape: 'series',
    catalog_version: '2026-12-11.1',
    document_version: 2,
    blocks: [{
      metric: 'review_wait', shape: 'series', unit: 'h', bucket: 'monthday',
      gap: 'drop', page_equal: false, min_n: 5,
      bucket_axis: {
        kind: 'folded', unit: 'monthday', positions: 31, folded_over: 'month',
        business_days: true, calendar: 'weekdays',
      },
      points_total: 31,
      points_returned: 31,
      series: [{
        group: {},
        points_total: 31,
        points_returned: 31,
        points: [
          { monthday: 1, label: 'day 1', days: 3, business_days: 1, months: 3, n: 27 },
          { monthday: 2, label: 'day 2', days: 3, business_days: 3, months: 3, n: 21 },
        ],
      }],
    }],
    caveats: [], gaps: [], truncated: false,
  };
  const served = await stub((request) => (
    request.pathname === '/api/query' ? { body: folded } : catalogReply(request)
  ));
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, tenant: 'demo', titles: null });

  const body = parse(await call(tools, 'query', {
    shape: 'series', metrics: [{ name: 'review_wait' }], window: { days: 90 }, bucket: 'monthday', gap: 'drop',
  }));
  assert.equal(body.ok, true);
  assert.equal(served.requests[0].body.bucket, 'monthday', 'the folded bucket forwards');
  assert.deepEqual(body.blocks[0].bucket_axis, folded.blocks[0].bucket_axis);
  assert.equal(body.blocks[0].series[0].points[0].monthday, 1, 'the position key survives');
  assert.match(body.summary, /31 folded points \(monthday\)/);
  assert.doesNotMatch(body.summary, /of 31 points/, 'a fold is not a time series');

  for (const bucket of ['monthweek', 'day', 'week', 'sprint', 'month']) {
    const accepted = parse(await call(tools, 'query', {
      shape: 'series', metrics: [{ name: 'review_wait' }], window: { days: 90 }, bucket,
    }));
    assert.equal(accepted.ok, true, `${bucket} is accepted`);
  }
  const before = served.calls;
  const rejected = parse(await call(tools, 'query', {
    shape: 'series', metrics: [{ name: 'review_wait' }], window: { days: 90 }, bucket: 'monthDay',
  }));
  assert.equal(rejected.ok, false);
  assert.equal(rejected.code, 'invalid_document');
  assert.equal(rejected.path, 'bucket');
  assert.ok(rejected.valid.includes('monthday'), 'the valid list names the folded axis');
  assert.ok(rejected.valid.includes('monthweek'));
  assert.equal(served.calls, before, 'a misspelling never reaches the network');
});

test('row_limit is declared so it reaches the plugin, then rejected with a hint to limit', async (t) => {
  assert.ok(Object.prototype.hasOwnProperty.call(QUERY_SCHEMA.properties, 'row_limit'),
    'the loader must not strip the removed key before validateDocument sees it');

  const served = await stub(() => ({ body: queryResponse() }));
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, tenant: 'demo', titles: null });

  for (const input of [
    { shape: 'rows', entity: 'pr', fields: ['pr'], row_limit: 5 },
    { shape: 'rows', entity: 'pr', fields: ['pr'], limit: 5, row_limit: 5 },
    { shape: 'rows', entity: 'pr', fields: ['pr'], row_limit: '5' },
  ]) {
    const body = parse(await call(tools, 'query', input));
    assert.equal(body.ok, false);
    assert.equal(body.code, 'invalid_document');
    assert.equal(body.path, 'row_limit');
    assert.match(body.error, /row_limit/);
    assert.match(body.hint, /limit/, 'the hint names the replacement, not a silent alias');
  }
  assert.equal(served.calls, 0, 'a removed key never reaches the network');

  const valid = parse(await call(tools, 'query', { shape: 'rows', entity: 'pr', fields: ['pr'], limit: 5 }));
  assert.equal(valid.ok, true);
  assert.equal(served.requests[0].body.limit, 5);
  assert.equal(served.requests[0].body.row_limit, undefined);
});

test('unknown top-level and nested keys reach the validator and reject before the network (M11)', async (t) => {
  // The loader-facing schema must be open; otherwise the loader strips the key
  // and a misspelled filter becomes an unfiltered 200.
  assert.equal(QUERY_SCHEMA.additionalProperties, true);
  assert.equal(QUERY_SCHEMA.properties.metrics.items.additionalProperties, true);
  assert.equal(QUERY_SCHEMA.properties.filters.additionalProperties.additionalProperties, true);

  const served = await stub(() => ({ body: queryResponse() }));
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, tenant: 'demo', titles: null });

  const cases = [
    [{ shape: 'rows', entity: 'pr', fields: ['pr'], filterss: { state: { eq: 'merged' } } }, 'filterss'],
    [{ shape: 'rows', entity: 'pr', fields: ['pr'], wheree: { state: { eq: 'merged' } } }, 'wheree'],
    [{ shape: 'aggregate', metrics: [{ name: 'review_wait', bogus: true }] }, 'metrics[0].bogus'],
    [{ shape: 'aggregate', filters: { repo: { exist: true } } }, 'filters.repo.exist'],
    [{ shape: 'aggregate', compare: { mode: 'previous', bogus: 1 } }, 'compare.bogus'],
    [{ shape: 'rows', entity: 'pr', where: { waiting_hours: { exists: true } } }, 'where.waiting_hours.exists'],
  ];
  for (const [input, expectedPath] of cases) {
    const body = parse(await call(tools, 'query', input));
    assert.equal(body.ok, false, `${JSON.stringify(input)} is rejected`);
    assert.equal(body.code, 'invalid_document');
    assert.equal(body.path, expectedPath);
    assert.match(body.error, /unknown key/);
    assert.match(body.hint, /rejected, not ignored/i, 'the hint says an unknown key is never ignored');
    assert.match(body.hint, /misspelled filter/i, 'the hint names the silent-unfiltered risk');
    assert.ok(body.hint.includes('Allowed in'), 'the hint names the allowed keys');
  }
  assert.equal(served.calls, 0, 'no unknown-key document reaches the network');
});



test('the whole query response, titles included, stays under 4,096 bytes', async (t) => {
  const rows = Array.from({ length: 60 }, (_, index) => ({
    repo: 'DEMO/widget',
    note: 'n'.repeat(140),
    n: index + 1,
  }));
  const served = await stub(() => ({
    body: queryResponse({
      blocks: [{ ...queryResponse().blocks[0], rows, rows_returned: rows.length, rows_total: rows.length }],
    }),
  }));
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, tenant: 'demo', titles: null });
  const result = await call(tools, 'query', {
    shape: 'aggregate', metrics: [{ name: 'review_wait' }], window: { days: 28 },
  });
  assert.ok(byteLength(result.content) <= DESCRIBE_CAP, `${byteLength(result.content)} bytes`);
  const body = parse(result);
  assert.equal(body.ok, true);
  assert.equal(body.block ? undefined : body.blocks[0].rows_total, 60, 'the honest total survives');
  assert.ok(body.blocks[0].rows.length < 60, 'tail rows were dropped to the wire cap');
  assert.equal(body.truncated, true);
  assert.equal(typeof body.summary, 'string', 'a trimmed block still gets a single-block sentence');
  const backed = collectNumbers(body.blocks[0]);
  for (const token of summaryNumbers(body.summary)) {
    assert.ok(backed.has(Number(token)), `${token} is in the trimmed block`);
  }
  assert.match(body.summary, /60/, 'the honest total is the quoted population');
});

test('titles are dropped largest-row-first, and rows stay', async (t) => {
  const file = titlesFile(t);
  const rows = Array.from({ length: 24 }, (_, index) => ({
    ticket: `DEMO-${(index % 7) + 1}`,
    n: index + 1,
    note: 'n'.repeat(240),
  }));
  const response = queryResponse({
    blocks: [{ ...queryResponse().blocks[0], rows, rows_returned: rows.length, rows_total: rows.length }],
  });
  assert.ok(byteLength(JSON.stringify(response)) <= QUERY_WIRE_CAP, 'the server payload alone is inside its wire cap');
  const served = await stub(() => ({ body: response }));
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, tenant: 'demo', titles_csv: file });
  const result = await call(tools, 'query', {
    shape: 'aggregate', metrics: [{ name: 'review_wait' }], window: { days: 28 },
  });
  assert.ok(byteLength(result.content) <= DESCRIBE_CAP, `${byteLength(result.content)} bytes`);
  const body = parse(result);
  assert.equal(body.blocks[0].rows.length, 24, 'titles are shed before any row');
  assert.ok(body.titles.titles_omitted > 0, 'the shed titles are counted');
  assert.ok(body.titles.attached < 24, 'attached counts only titles that survive');
  const withTitles = body.blocks[0].rows.filter((row) => typeof row.ticket_title === 'string').length;
  assert.equal(body.titles.attached, withTitles, 'attached is recomputed after the trim');
  assert.equal(body.blocks[0].rows[0].ticket_title, undefined, 'the largest row gives its title up first');
  assert.equal(typeof body.blocks[0].rows[body.blocks[0].rows.length - 1].ticket_title, 'string',
    'the smallest row keeps its title');
});

/* ------------------------------------------------------------------ titles */

test('titles attach to key, ticket, epic, epic_key and ticket arrays, labelled user-file', async (t) => {
  const file = titlesFile(t);
  const rows = [
    { key: 'DEMO-1', n: 1 },
    { ticket: 'DEMO-2', n: 2 },
    { epic: 'DEMO-3', n: 3 },
    { epic_key: 'DEMO-4', n: 4 },
    { tickets: ['DEMO-1', 'DEMO-2', 'DEMO-3', 'DEMO-4', 'DEMO-5', 'DEMO-6', 'DEMO-7'], n: 5 },
    { ticket_keys: ['DEMO-1', 'DEMO-2'], n: 6 },
    { repo: 'DEMO/widget', n: 7 },
  ];
  const served = await stub(() => ({
    body: queryResponse({
      blocks: [{ ...queryResponse().blocks[0], rows, rows_returned: rows.length, rows_total: rows.length }],
    }),
  }));
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, tenant: 'demo', titles_csv: file });
  const body = parse(await call(tools, 'query', {
    shape: 'aggregate', metrics: [{ name: 'review_wait' }], window: { days: 28 },
  }));
  const [keyed, ticketed, epic, epicKey, array, keyArray, plain] = body.blocks[0].rows;

  assert.equal(keyed.title, 'First ticket');
  assert.equal(keyed.issuetype, 'story');
  assert.equal(keyed.title_source, 'user-file');
  assert.equal(ticketed.ticket_title, 'Second ticket');
  assert.equal(ticketed.issuetype, 'bug');
  assert.equal(ticketed.title_source, 'user-file');
  assert.equal(epic.epic_title, 'Third ticket');
  assert.equal(epicKey.epic_title, 'Fourth ticket');

  assert.deepEqual(Object.keys(array.tickets_titles), ['DEMO-1', 'DEMO-2', 'DEMO-3', 'DEMO-4', 'DEMO-5']);
  assert.equal(array.tickets_titles['DEMO-1'], 'First ticket');
  assert.equal(array.title_source, 'user-file');
  assert.deepEqual(keyArray.ticket_keys_titles, { 'DEMO-1': 'First ticket', 'DEMO-2': 'Second ticket' });
  assert.equal(body.titles.titles_omitted, 2, 'the six/seven keys past the five-key cap are counted');

  assert.equal(plain.title, undefined, 'a repo slug is not a ticket key');
  assert.equal(plain.title_source, undefined);
  assert.equal(body.titles.available, true);
  assert.ok(body.titles.attached >= 5);
});

test('a title over 120 characters is cut and marked title_truncated', async (t) => {
  const file = titlesFile(t);
  const served = await stub(() => ({
    body: queryResponse({
      blocks: [{
        ...queryResponse().blocks[0],
        rows: [{ key: 'DEMO-9', n: 1 }],
        rows_returned: 1,
        rows_total: 1,
      }],
    }),
  }));
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, tenant: 'demo', titles_csv: file });
  const body = parse(await call(tools, 'query', {
    shape: 'aggregate', metrics: [{ name: 'review_wait' }], window: { days: 28 },
  }));
  const row = body.blocks[0].rows[0];
  assert.equal(row.title.length, 120);
  assert.equal(row.title_truncated, true);
  assert.equal(typeof body.summary, 'string');
  assert.doesNotMatch(body.summary, /xxxx/, 'a summary never quotes a title');
});

test('an unparseable titles filename still attaches, with a warning', async (t) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'megaspeed-query-titles-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const file = path.join(dir, 'titles.csv');
  fs.writeFileSync(file, 'key,summary,issuetype\nDEMO-1,First ticket,story\n');
  const served = await stub(() => ({
    body: queryResponse({
      blocks: [{
        ...queryResponse().blocks[0], rows: [{ ticket: 'DEMO-1', n: 1 }], rows_returned: 1, rows_total: 1,
      }],
    }),
  }));
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, tenant: 'demo', titles_csv: file });
  const body = parse(await call(tools, 'query', {
    shape: 'aggregate', metrics: [{ name: 'review_wait' }], window: { days: 28 },
  }));
  assert.equal(body.blocks[0].rows[0].ticket_title, 'First ticket');
  assert.match(body.titles.warning, /tenant not checked/);
});

test('a titles file for another tenant attaches nothing and warns', async (t) => {
  const file = titlesFile(t, { tenant: 'other' });
  const served = await stub(() => ({
    body: queryResponse({
      blocks: [{
        ...queryResponse().blocks[0], rows: [{ ticket: 'DEMO-1', n: 1 }], rows_returned: 1, rows_total: 1,
      }],
    }),
  }));
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, tenant: 'demo', titles_csv: file });
  const body = parse(await call(tools, 'query', {
    shape: 'aggregate', metrics: [{ name: 'review_wait' }], window: { days: 28 },
  }));
  assert.equal(body.blocks[0].rows[0].ticket_title, undefined);
  assert.equal(body.titles.attached, 0);
  assert.match(body.titles.warning, /file tenant other ≠ configured demo/);
});

test('a missing titles file leaves the query answer with available:false', async (t) => {
  const served = await stub(() => ({ body: queryResponse() }));
  t.after(() => served.close());
  const { tools } = catalog({
    url: served.url, tenant: 'demo', titles_csv: '/nonexistent/megaspeed-titles-demo-20261205.csv',
  });
  const body = parse(await call(tools, 'query', {
    shape: 'aggregate', metrics: [{ name: 'review_wait' }], window: { days: 28 },
  }));
  assert.equal(body.ok, true, 'the query still answers');
  assert.equal(body.titles.available, false);
  assert.match(body.titles.reason, /not found/);
});

test('a malformed titles file says why and attaches nothing', async (t) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'megaspeed-query-titles-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const file = path.join(dir, 'megaspeed-titles-demo-20261205.csv');
  fs.writeFileSync(file, 'id,title\n1,One\n');
  const served = await stub(() => ({ body: queryResponse() }));
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, tenant: 'demo', titles_csv: file });
  const body = parse(await call(tools, 'query', {
    shape: 'aggregate', metrics: [{ name: 'review_wait' }], window: { days: 28 },
  }));
  assert.equal(body.ok, true);
  assert.equal(body.titles.available, false);
  assert.match(body.titles.reason, /header must be key,summary,issuetype/);
  assert.equal(body.titles.attached, 0);
});

test('file_age_h is the titles file mtime age, not the data age', async (t) => {
  const threeHoursAgo = Date.now() - 3 * 36e5;
  const file = titlesFile(t, { mtimeMs: threeHoursAgo });
  const served = await stub(() => ({ body: queryResponse() }));
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, tenant: 'demo', titles_csv: file });
  const body = parse(await call(tools, 'query', {
    shape: 'aggregate', metrics: [{ name: 'review_wait' }], window: { days: 28 },
  }));
  assert.equal(body.titles.file_age_h, 3);
  assert.ok(body.titles.mtime);
});

test('attachQueryTitles is pure and annotates series group objects too', () => {
  const source = {
    configured: true,
    get: (key) => (key === 'DEMO-1' ? { summary: 'A title', issuetype: 'story' } : undefined),
    stats: () => ({
      configured: true,
      available: true,
      path: '/tmp/megaspeed-titles-demo-20261205.csv',
      rows: 1,
      skipped: 0,
      duplicates: 0,
      error: null,
      mtime: null,
      ageMs: null,
    }),
  };
  const envelope = {
    shape: 'series',
    blocks: [{
      metric: 'review_wait',
      shape: 'series',
      series: [{ group: { ticket: 'DEMO-1' }, points_total: 1, points_returned: 1, points: [] }],
    }],
  };
  const out = attachQueryTitles(envelope, source, { tenant: 'demo' });
  assert.equal(out.payload.blocks[0].series[0].group.ticket_title, 'A title');
  assert.equal(envelope.blocks[0].series[0].group.ticket_title, undefined, 'the caller is not mutated');
  assert.equal(out.titles.attached, 1);
  assert.equal(out.titles.file_age_h, null);
});

/* ---------------------------------------------------------------- describe */

test('describe forwards the section and name, and defaults to index', async (t) => {
  const served = await stub(catalogReply);
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, tenant: 'demo', titles: null });

  const index = parse(await call(tools, 'describe', {}));
  assert.equal(index.ok, true);
  assert.equal(index.what, 'index');
  assert.equal(index.catalog_version, '2026-12-05.1');
  assert.equal(index.document_version, 2);
  assert.equal(served.requests[0].pathname, '/api/query/catalog');
  assert.equal(served.requests[0].query.section, 'index');
  assert.equal(served.requests[0].query.tenant, 'demo');

  for (const [what, name] of [
    ['metric', 'review_wait'],
    ['entity', 'pr'],
    ['values', 'person'],
    ['annotations', null],
    ['dimensions', null],
    ['shapes', null],
  ]) {
    const body = parse(await call(tools, 'describe', name ? { what, name } : { what }));
    assert.equal(body.ok, true, `describe ${what}`);
    const sent = served.requests[served.requests.length - 1];
    assert.equal(sent.query.section, what);
    assert.equal(sent.query.name, name || undefined);
  }
});

test('describe rejects a missing or forbidden name before the network', async (t) => {
  const served = await stub(catalogReply);
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, tenant: 'demo', titles: null });
  for (const input of [{ what: 'metric' }, { what: 'entity' }, { what: 'values' }]) {
    const body = parse(await call(tools, 'describe', input));
    assert.equal(body.ok, false);
    assert.equal(body.code, 'invalid_describe');
    assert.equal(body.path, 'name');
  }
  for (const input of [{ what: 'index', name: 'x' }, { what: 'dimensions', name: 'x' }]) {
    const body = parse(await call(tools, 'describe', input));
    assert.equal(body.ok, false);
    assert.equal(body.code, 'invalid_describe');
  }
  const unknown = parse(await call(tools, 'describe', { what: 'nope' }));
  assert.equal(unknown.ok, false);
  assert.deepEqual(unknown.valid, ['index', 'metric', 'dimensions', 'shapes', 'entity', 'values', 'annotations', 'addresses', 'cohorts']);
  assert.equal(served.calls, 0, 'nothing invalid reaches the network');
});

test('describe.values forwards offset and caches each page separately (M11 offset)', async (t) => {
  const page = (offset) => ({
    ...CATALOG,
    what: 'values',
    name: 'sprint',
    offset,
    has_more: offset === 0,
    values: offset === 40 ? [{ id: 'S318' }, { id: 'S317' }] : [{ id: 'S353' }, { id: 'S352' }],
  });
  const served = await stub((request) => (
    request.pathname === '/api/query/catalog'
      ? { body: page(Number(request.query.offset || 0)) }
      : { body: queryResponse() }
  ));
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, tenant: 'demo', titles: null });

  const first = parse(await call(tools, 'describe', { what: 'values', name: 'sprint' }));
  assert.equal(first.ok, true);
  assert.equal(first.offset, 0);
  assert.equal(first.values[0].id, 'S353');
  assert.equal(served.requests[0].query.offset, undefined, 'the first page sends no offset');

  const second = parse(await call(tools, 'describe', { what: 'values', name: 'sprint', offset: 40 }));
  assert.equal(second.ok, true);
  assert.equal(served.requests[1].query.offset, '40', 'offset reaches the catalog');
  assert.equal(second.offset, 40);
  assert.equal(second.values[0].id, 'S318');

  await call(tools, 'describe', { what: 'values', name: 'sprint', offset: 40 });
  assert.equal(served.calls, 2, 'a page is cached by (what, name, offset)');

  const rejected = parse(await call(tools, 'describe', { what: 'index', offset: 40 }));
  assert.equal(rejected.ok, false);
  assert.equal(rejected.code, 'invalid_describe');
  assert.equal(rejected.path, 'offset');
  assert.equal(served.calls, 2, 'an offset outside values never reaches the network');
});

test('rows and point forward offset; aggregate/series/compare reject it (M2)', async (t) => {
  const page = (offset) => queryResponse({
    shape: 'rows',
    blocks: [{
      metric: null,
      shape: 'rows',
      entity: 'ticket',
      offset,
      limit: 2,
      rows_returned: 2,
      rows_total: 6,
      next_offset: offset + 2,
      truncated: true,
      columns: ['key', 'state', 'open_prs'],
      rows: [
        { key: `DEMO-${100 + offset}`, state: 'open', open_prs: 2 },
        { key: `DEMO-${101 + offset}`, state: 'done', open_prs: 1 },
      ],
    }],
  });
  const served = await stub((request) => (
    request.pathname === '/api/query'
      ? { body: page(Number(request.body.offset || 0)) }
      : catalogReply(request)
  ));
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, tenant: 'demo', titles: null });

  const first = parse(await call(tools, 'query', {
    shape: 'rows', entity: 'ticket', window: { days: 28 }, limit: 2,
  }));
  assert.equal(first.ok, true);
  assert.equal(served.requests[0].body.offset, undefined, 'the first page sends no offset');
  assert.equal(first.blocks[0].offset, 0);

  const second = parse(await call(tools, 'query', {
    shape: 'rows', entity: 'ticket', window: { days: 28 }, limit: 2, offset: 2,
  }));
  assert.equal(served.requests[1].body.offset, 2, 'rows offset reaches the wire');
  assert.equal(second.blocks[0].offset, 2);
  assert.equal(second.blocks[0].next_offset, 4);
  assert.equal(second.blocks[0].rows[0].key, 'DEMO-102');

  const point = parse(await call(tools, 'query', {
    shape: 'point', entity: 'wip', at: 'snapshot', limit: 2, offset: 2,
  }));
  assert.equal(point.ok, true);
  assert.equal(served.requests[2].body.offset, 2, 'point offset reaches the wire');
  assert.equal(point.blocks[0].offset, 2);

  for (const input of [
    { shape: 'aggregate', metrics: [{ name: 'review_wait' }], window: { days: 28 }, offset: 2 },
    { shape: 'series', metrics: [{ name: 'review_wait' }], window: { days: 28 }, bucket: 'week', offset: 2 },
    { shape: 'compare', metrics: [{ name: 'review_wait' }], compare: { mode: 'previous' }, offset: 2 },
  ]) {
    const body = parse(await call(tools, 'query', input));
    assert.equal(body.ok, false, `${input.shape} refuses offset`);
    assert.equal(body.code, 'invalid_document');
    assert.equal(body.path, 'offset');
    assert.match(body.error, new RegExp(`offset is not valid for shape "${input.shape}"`));
    assert.match(body.hint, /rows.*point/);
  }

  for (const offset of [-1, '2', 1.5]) {
    const body = parse(await call(tools, 'query', {
      shape: 'rows', entity: 'ticket', offset,
    }));
    assert.equal(body.code, 'invalid_document', `offset ${JSON.stringify(offset)} is refused`);
    assert.equal(body.path, 'offset');
  }

  assert.equal(served.calls, 3, 'no invalid offset reaches the network');
});

test('describe index reports the plugin titles state', async (t) => {
  const file = titlesFile(t, { mtimeMs: Date.now() - 2 * 36e5 });
  const served = await stub(catalogReply);
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, tenant: 'demo', titles_csv: file });
  const body = parse(await call(tools, 'describe', { what: 'index' }));
  assert.equal(body.titles.available, true);
  assert.equal(body.titles.rows, 8);
  assert.equal(body.titles.file_age_h, 2);
  assert.equal(body.titles.attached, undefined, 'index reports state, not counts of nothing');
});

test('describe keeps a large values projection under 4 KB and says what it left out', async (t) => {
  const values = Array.from({ length: 300 }, (_, index) => ({
    id: `DEMO/widget-${index}`, label: 'x'.repeat(40),
  }));
  const served = await stub(() => ({ body: { ...CATALOG, values } }));
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, tenant: 'demo', titles: null });
  const result = await call(tools, 'describe', { what: 'values', name: 'person' });
  assert.ok(byteLength(result.content) <= DESCRIBE_CAP, `${byteLength(result.content)} bytes`);
  const body = parse(result);
  assert.equal(body.ok, true);
  assert.equal(body.truncated, true);
  assert.ok(body.omitted > 0);
});

test('the catalog is cached by catalog_version; a query bump invalidates it', async (t) => {
  let version = 'v1';
  const served = await stub((request) => {
    if (request.pathname === '/api/query') {
      version = 'v2';
      return { body: queryResponse({ catalog_version: 'v2' }) };
    }
    return { body: { ...CATALOG, catalog_version: version } };
  });
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, tenant: 'demo', titles: null });
  const catalogCalls = () => served.requests.filter((request) => request.pathname === '/api/query/catalog').length;

  const first = parse(await call(tools, 'describe', { what: 'index' }));
  assert.equal(first.catalog_version, 'v1');
  assert.equal(catalogCalls(), 1);

  const cached = parse(await call(tools, 'describe', { what: 'index' }));
  assert.equal(cached.catalog_version, 'v1');
  assert.equal(catalogCalls(), 1, 'a second describe is served from the version cache');

  await call(tools, 'query', { shape: 'aggregate', metrics: [{ name: 'review_wait' }], window: { days: 28 } });
  const after = parse(await call(tools, 'describe', { what: 'index' }));
  assert.equal(catalogCalls(), 2, 'a new catalog_version clears the cache');
  assert.equal(after.catalog_version, 'v2');
});

test('describe failures are readable and never throw', async (t) => {
  const served = await stub(() => ({
    status: 400,
    body: { ok: false, code: 'unknown_metric', error: 'unknown metric "nope"', path: 'name', valid: ['review_wait', 'wip'] },
  }));
  t.after(() => served.close());
  const { tools } = catalog({ url: served.url, tenant: 'demo', titles: null });
  const body = parse(await call(tools, 'describe', { what: 'metric', name: 'nope' }));
  assert.equal(body.ok, false);
  assert.equal(body.code, 'unknown_metric');
  assert.equal(body.path, 'name');
  assert.deepEqual(body.valid, ['review_wait', 'wip']);
});
