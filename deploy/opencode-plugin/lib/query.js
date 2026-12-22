/* Protocol 1 of prd/96: the `describe` and `query` tools.
 *
 * The plugin is a **projection**, not an analyst. It forwards the closed query
 * document to `POST /api/query` (adding only the wire version `v` and the
 * configured tenant), forwards the catalog to `describe`, and adds exactly the
 * things only the plugin can know:
 *
 *   - a one-sentence summary of a **single-block** response (numbers quoted
 *     only when the block carries them; never for compare or multi-block);
 *   - the operator's titles, from the same `titles_csv` the digest tools use;
 *   - the byte budgets (3,584 B wire + 512 B titles, 4 KB tool response);
 *   - a catalog cache keyed by `catalog_version`.
 *
 * The server applies and echoes every default. This module never computes one,
 * never interprets a metric, and never throws: a bad document, a stopped
 * server, a 429 or a 503 is a JSON answer the model can read.
 */

import {
  DEFAULT_TIMEOUT_MS, READ_SLACK, byteLength, getJson, postJson,
} from './client.js';
import { TITLE_CAP, normalizeTitleKey, parseTitlesFilename } from './titles.js';

/** prd/96 §6.5/§8.3: the wire cap, the title allowance and the tool cap. */
export const QUERY_WIRE_CAP = 8 * 1024;
export const TITLE_ALLOWANCE = 512;
export const QUERY_CAP = QUERY_WIRE_CAP + TITLE_ALLOWANCE;
export const DESCRIBE_CAP = 16 * 1024;

/** `describe`'s pagination: one projection per `what`. */
export const DESCRIBE_WHATS = [
  'index', 'metric', 'dimensions', 'shapes', 'entity', 'values', 'annotations', 'addresses',
  'cohorts',
];

const NAME_REQUIRED = new Set(['metric', 'entity', 'values']);
const NAME_FORBIDDEN = new Set(['index', 'dimensions', 'shapes', 'annotations', 'cohorts']);

/**
 * The address contract per object family (prd/99 §2).
 *
 * This is documentation, not a resolver: resolution is server-side (prd/99 P3),
 * and the plugin forwards the address string unchanged. The block exists so one
 * `describe what=addresses` call teaches the whole vocabulary — patterns and
 * examples, not prose.
 */
export const ADDRESS_FAMILIES = Object.freeze({
  sprint: {
    family: 'sprint',
    forms: [
      { form: 'id', pattern: '^[0-9]+$', example: '18568' },
      { form: 'label', pattern: '^[Ss][0-9]+$', example: 'S353' },
      { form: 'number', pattern: '^[0-9]{1,4}$', example: '353' },
      {
        form: 'state',
        values: ['active', 'next', 'previous', 'latest'],
        example: 'active',
        note: 'Relative to the sprint clock at the snapshot (start date), never the newest row.',
      },
    ],
    routes: ['/api/sprint/{address}', '/api/digest/sprint/{address}'],
    resolved: '{id, label, form}',
  },
  epic: {
    family: 'epic',
    forms: [
      { form: 'key', pattern: '^[A-Za-z][A-Za-z0-9_]*-[0-9]+$', example: 'DEMO-12345' },
    ],
    routes: ['/api/epic/{key}', '/api/digest/epic/{key}'],
  },
  ticket: {
    family: 'ticket',
    forms: [
      { form: 'key', pattern: '^[A-Za-z][A-Za-z0-9_]*-[0-9]+$', example: 'DEMO-12345' },
    ],
    routes: ['/api/ticket/{key}', '/api/digest/ticket/{key}'],
  },
  pr: {
    family: 'pr',
    forms: [
      {
        form: 'pr',
        pattern: '^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#[0-9]+$',
        example: 'DEMO/widget#123',
      },
    ],
    routes: ['query shape=rows/point with entity=pr'],
  },
  person: {
    family: 'person',
    forms: [
      {
        form: 'pseudonym',
        pattern: '^[A-Za-z0-9_.-]+$',
        example: 'AaAa',
        note: 'Case is data: a pseudonym is never upper-cased. PR authors, review holders, story '
          + 'actors, declared bots and derived sentinels are all addressable.',
      },
    ],
    routes: [
      '/api/digest/person/{pseudonym}',
      '/api/delivery?person={pseudonym}&direction=owes|waits',
      'POST /api/query {"shape":"point","entity":"holder"} with filters.person',
    ],
  },
});

/** `describe what=addresses`: every family, or one named family. */
export function addressesProjection(name) {
  if (name === undefined || name === null || name === '') {
    return { ok: true, families: Object.values(ADDRESS_FAMILIES) };
  }
  const family = ADDRESS_FAMILIES[String(name).toLowerCase()];
  if (!family) {
    return {
      ok: false,
      code: 'invalid_describe',
      error: `unknown address family ${JSON.stringify(name)}`,
      path: 'name',
      valid: Object.keys(ADDRESS_FAMILIES),
      hint: 'Call describe {what:"addresses"} for every family, or name one of the families above.',
    };
  }
  return { ok: true, families: [family] };
}

/* ------------------------------------------------------------------ schema */

const ANY = {};

/*
 * Two views of the same document:
 *
 *   - `querySchema` (below) is the **validator's** view: every fixed-shape
 *     object is closed, so a typo is an `invalid_document` with a path.
 *   - `QUERY_SCHEMA` is the **loader's** view: the OpenCode tool surface strips
 *     properties that are not declared, so every object is opened
 *     (`additionalProperties: true`). That lets an unknown key survive to
 *     `validateDocument`, which rejects it before any request (QA M11).
 *
 * Never validate against the loader view — opening it is only about surviving
 * the loader, not about accepting unknown keys.
 */
const querySchema = {
  type: 'object',
  required: ['shape'],
  additionalProperties: false,
  properties: {
    shape: {
      enum: ['aggregate', 'series', 'rows', 'point', 'compare'],
      description: 'aggregate = aggregate by dimension (S1/S2); series = bucketed (S3); '
        + 'rows = entity rows (S5); point = point-in-time (S4); compare = same-cohort (S6).',
    },
    metrics: {
      type: 'array',
      minItems: 1,
      maxItems: 3,
      description: 'One to three metrics. `describe.what=index` lists the metric names.',
      items: {
        type: 'object',
        required: ['name'],
        additionalProperties: false,
        properties: {
          name: { type: 'string', description: 'A registry metric, e.g. review_wait.' },
          aggs: { type: 'array', items: { type: 'string' }, description: 'Aggregates; the metric default applies when omitted.' },
          cohort: { type: 'string', description: 'A cohort the metric declares; see `describe.what=metric`.' },
          window_kind: { enum: ['created', 'overlapped', 'closed_in', 'sampled'] },
        },
      },
    },
    entity: {
      enum: ['pr', 'story', 'ticket', 'thread', 'worklog', 'sprint', 'epic', 'handover', 'holder', 'wip'],
      description: 'Rows/point entity; `describe.what=entity` lists the fields.',
    },
    window: {
      oneOf: [
        {
          type: 'object',
          required: ['days'],
          additionalProperties: false,
          properties: { days: { type: 'integer', minimum: 1, maximum: 3650 } },
        },
        {
          type: 'object',
          required: ['start', 'end'],
          additionalProperties: false,
          properties: { start: { type: 'string' }, end: { type: 'string' } },
        },
      ],
      description: 'Either {"days": N} (1..3650, anchored at the snapshot) or {"start","end"}.',
    },
    at: { type: 'string', description: 'ISO instant or "snapshot" (point shape).' },
    bucket: {
      enum: ['day', 'week', 'sprint', 'month', 'monthday', 'monthweek'],
      description: 'Series only. day/week/sprint/month are contiguous intervals; '
        + 'monthday (1..31) and monthweek (1..6) are **folded** positions — one point '
        + 'per day of month / week of month, carrying days/business_days/months instead '
        + 'of start/end.',
    },
    group_by: {
      type: 'array',
      maxItems: 2,
      items: {
        type: 'object',
        required: ['dim'],
        additionalProperties: false,
        properties: {
          dim: { type: 'string' },
          fanout: { enum: ['primary', 'explode'], description: 'explode is legal only with count_distinct.' },
        },
      },
    },
    clip: { type: 'boolean', description: 'Overlapped metrics only; default comes from the metric.' },
    filters: {
      type: 'object',
      description: 'Dimension filters (aggregate/series/point): keys are dimension names, e.g. '
        + '{"repo":{"in":["DEMO/widget"]}}. Not for entity rows — use `where` there for row fields '
        + 'such as `state` or `waiting_hours`. Unknown dimensions are rejected by the server.',
      additionalProperties: {
        type: 'object',
        additionalProperties: false,
        properties: {
          eq: ANY,
          in: { type: 'array', items: ANY },
          range: {
            type: 'object',
            additionalProperties: false,
            properties: { gte: ANY, gt: ANY, lte: ANY, lt: ANY },
          },
          exists: { type: 'boolean' },
        },
      },
    },
    where: {
      type: 'object',
      description: 'Rows shape only: filters on allowlisted row fields from `describe.what=entity` '
        + '(e.g. `state`, `waiting_hours`), not dimensions. Use `filters` for dimensions.',
      additionalProperties: {
        type: 'object',
        additionalProperties: false,
        properties: {
          eq: ANY,
          in: { type: 'array', items: ANY },
          range: {
            type: 'object',
            additionalProperties: false,
            properties: { gte: ANY, gt: ANY, lte: ANY, lt: ANY },
          },
        },
      },
    },
    compare: {
      type: 'object',
      required: ['mode'],
      additionalProperties: false,
      properties: {
        mode: { enum: ['previous', 'window', 'annotation'] },
        window: {
          type: 'object',
          required: ['start', 'end'],
          additionalProperties: false,
          properties: { start: { type: 'string' }, end: { type: 'string' } },
        },
        id: { type: 'integer' },
      },
    },
    reference: {
      type: 'object',
      required: ['metric', 'quantile'],
      additionalProperties: false,
      properties: {
        metric: { type: 'string' },
        quantile: { type: 'number' },
        population: { type: 'string' },
      },
    },
    order_by: { type: 'array', items: { type: 'string' } },
    limit: {
      type: 'integer',
      minimum: 1,
      maximum: 25,
      description: 'Groups (aggregate) or rows (rows shape); at most 25.',
    },
    offset: {
      type: 'integer',
      minimum: 0,
      description: 'Rows and point only: skip this many rows/people before the page, so a long list '
        + 'pages with `limit` + `offset`. The block echoes `offset` and `next_offset`. Rejected on '
        + 'aggregate, series and compare, which are single blocks.',
    },
    fields: { type: 'array', items: { type: 'string' }, description: 'Row fields from `describe.what=entity`.' },
    min_n: { type: 'integer', minimum: 1 },
    gap: {
      enum: ['null', 'zero', 'drop'],
      description: 'Series only: how an empty bucket is written — "null" (the default), "zero", '
        + 'or "drop" (the bucket is omitted).',
    },
    row_limit: {
      // Kept in the declared schema so the model sees the removal note even
      // though unknown top-level keys now also reach `validateDocument` (QA M11).
      description: 'Removed in protocol 1 (prd/96 §6.2): use `limit` for both groups and rows. '
        + 'A document carrying it is rejected, never silently repaired.',
    },
  },
};

const describeSchema = {
  type: 'object',
  additionalProperties: false,
  properties: {
    what: {
      enum: DESCRIBE_WHATS,
      description: 'index (default): families, dimensions, shapes, limits, versions and the titles state. '
        + 'metric/entity/values need a name; dimensions, shapes and annotations take none; addresses '
        + 'lists the address forms per family and accepts an optional family name.',
    },
    name: {
      type: 'string',
      minLength: 1,
      maxLength: 128,
      description: 'The metric, entity, dimension or address family named by `what`.',
    },
    offset: {
      type: 'integer',
      minimum: 0,
      description: 'values only: skip this many entries. The payload echoes offset and has_more, so '
        + 'page a long list (e.g. sprints) with offset: 40.',
    },
  },
};

/**
 * Deep-copy a schema with every closed object opened, so the tool loader keeps
 * unknown keys and passes them to the plugin's validator. `filters`/`where` are
 * already open maps; their value/operator schemas are opened here too.
 */
export function openForLoader(value) {
  if (Array.isArray(value)) return value.map((item) => openForLoader(item));
  if (!value || typeof value !== 'object') return value;
  const out = {};
  for (const [key, nested] of Object.entries(value)) {
    out[key] = key === 'additionalProperties' && nested === false ? true : openForLoader(nested);
  }
  return out;
}

export const QUERY_SCHEMA = openForLoader(querySchema);
export const DESCRIBE_SCHEMA = openForLoader(describeSchema);

/* --------------------------------------------------------------- validation */

class SchemaError extends Error {
  constructor(message, path, valid, hint) {
    super(message);
    this.name = 'SchemaError';
    this.path = path;
    this.valid = valid;
    this.hint = hint;
  }
}

const ARTICLE = {
  object: 'an object', array: 'an array', string: 'a string', number: 'a number',
  integer: 'an integer', boolean: 'a boolean', null: 'null',
};

function label(path) {
  return path || 'document';
}

function typeMatches(value, type) {
  switch (type) {
    case 'object': return value !== null && typeof value === 'object' && !Array.isArray(value);
    case 'array': return Array.isArray(value);
    case 'integer': return typeof value === 'number' && Number.isInteger(value);
    case 'number': return typeof value === 'number' && Number.isFinite(value);
    case 'string': return typeof value === 'string';
    case 'boolean': return typeof value === 'boolean';
    case 'null': return value === null;
    default: return true;
  }
}

function branchLabel(branch) {
  const fields = branch && branch.properties ? Object.keys(branch.properties) : [];
  return `{${fields.join(', ')}}`;
}

function validateValue(value, schema, path) {
  if (!schema || typeof schema !== 'object') return;

  if (Array.isArray(schema.oneOf)) {
    let matches = 0;
    for (const branch of schema.oneOf) {
      try {
        validateValue(value, branch, path);
        matches += 1;
      } catch (error) {
        if (!(error instanceof SchemaError)) throw error;
      }
    }
    if (matches !== 1) {
      // If exactly one branch is shaped like the value (all its required keys
      // are present), its nested error is the useful one — e.g. `window.extra`
      // rather than just `window`.
      const shaped = schema.oneOf.filter((branch) => {
        const required = (branch && branch.required) || [];
        return typeMatches(value, 'object')
          && required.every((key) => Object.prototype.hasOwnProperty.call(value, key));
      });
      if (shaped.length === 1) {
        validateValue(value, shaped[0], path);
      }
      const alternatives = schema.oneOf.map(branchLabel).join(' or ');
      throw new SchemaError(`${label(path)} must be ${alternatives}`, path);
    }
    return;
  }

  if (schema.type && !typeMatches(value, schema.type)) {
    throw new SchemaError(
      `${label(path)} must be ${ARTICLE[schema.type] || schema.type}, got ${value === null ? 'null' : Array.isArray(value) ? 'array' : typeof value}`,
      path,
    );
  }

  if (Array.isArray(schema.enum) && !schema.enum.includes(value)) {
    const valid = schema.enum.slice(0, 20);
    throw new SchemaError(
      `${label(path)} must be one of: ${valid.join(', ')}`,
      path,
      valid,
    );
  }

  if (typeof value === 'number') {
    if (schema.minimum !== undefined && value < schema.minimum) {
      throw new SchemaError(`${label(path)} must be >= ${schema.minimum}`, path);
    }
    if (schema.maximum !== undefined && value > schema.maximum) {
      throw new SchemaError(`${label(path)} must be <= ${schema.maximum}`, path);
    }
  }

  if (typeof value === 'string') {
    if (schema.minLength !== undefined && value.length < schema.minLength) {
      throw new SchemaError(`${label(path)} must not be empty`, path);
    }
    if (schema.maxLength !== undefined && value.length > schema.maxLength) {
      throw new SchemaError(`${label(path)} must be at most ${schema.maxLength} characters`, path);
    }
    if (typeof schema.pattern === 'string' && !new RegExp(schema.pattern).test(value)) {
      throw new SchemaError(
        `${label(path)} must match ${schema.pattern}, got ${JSON.stringify(value)}`,
        path,
      );
    }
  }

  if (Array.isArray(value)) {
    if (schema.minItems !== undefined && value.length < schema.minItems) {
      throw new SchemaError(`${label(path)} needs at least ${schema.minItems} item(s)`, path);
    }
    if (schema.maxItems !== undefined && value.length > schema.maxItems) {
      throw new SchemaError(`${label(path)} allows at most ${schema.maxItems} item(s)`, path);
    }
    if (schema.items) {
      for (let index = 0; index < value.length; index += 1) {
        validateValue(value[index], schema.items, `${path}[${index}]`);
      }
    }
  }

  if (typeMatches(value, 'object')) {
    const properties = schema.properties || {};
    for (const required of schema.required || []) {
      if (!(required in value)) {
        throw new SchemaError(`${label(path)} requires ${JSON.stringify(required)}`, path ? `${path}.${required}` : required);
      }
    }
    for (const [key, nested] of Object.entries(value)) {
      if (Object.prototype.hasOwnProperty.call(properties, key)) {
        validateValue(nested, properties[key], path ? `${path}.${key}` : key);
      } else if (schema.additionalProperties === false) {
        const allowed = Object.keys(properties);
        const owner = label(path);
        throw new SchemaError(
          `${owner} has unknown key ${JSON.stringify(key)}`,
          path ? `${path}.${key}` : key,
          undefined,
          `Unknown keys are rejected, not ignored: a misspelled filter could otherwise turn a `
            + `filtered query into an unfiltered one. Allowed in ${owner}: `
            + `${allowed.length ? allowed.join(', ') : '(none)'}. Call \`describe\` for valid names.`,
        );
      } else if (schema.additionalProperties && typeof schema.additionalProperties === 'object') {
        validateValue(nested, schema.additionalProperties, path ? `${path}.${key}` : key);
      }
    }
  }
}

/**
 * Top-level keys protocol 1 removed. `validateDocument` must see them to reject
 * them, so they are declared in the schema — otherwise the tool loader drops an
 * unknown key before the plugin runs and a removed key answers 200 (QA M11).
 */
const REMOVED_KEYS = {
  row_limit: {
    error: 'row_limit was removed in protocol 1; one `limit` covers groups and rows',
    hint: 'Replace `row_limit` with `limit` (1..25). `row_limit` is not accepted as an alias.',
  },
};

/**
 * Validate a document against the closed schema. Returns `{ok:true}` or
 * `{ok:false, code, error, path, valid?}` — never throws.
 *
 * This runs in plugin code, not only at the tool surface: QA m-10 showed the
 * loader does not enforce nested `additionalProperties`, so a typo inside
 * `filters`/`compare` must be caught here, before a request.
 */
export function validateDocument(input, schema = querySchema) {
  try {
    validateValue(input, schema, '');
  } catch (error) {
    if (!(error instanceof SchemaError)) throw error;
    return {
      ok: false,
      code: 'invalid_document',
      error: error.message,
      path: error.path || '',
      ...(error.valid ? { valid: error.valid } : {}),
      ...(error.hint ? { hint: error.hint } : {}),
    };
  }
  if (schema === querySchema && input && typeof input === 'object' && !Array.isArray(input)) {
    // prd/98 §A4: the pager is a rows/point field. The schema cannot express a
    // shape-conditional key, so the validator owns the rule — the same pattern
    // as `describe`'s values-only `offset`.
    if (input.offset !== undefined && input.shape !== 'rows' && input.shape !== 'point') {
      return {
        ok: false,
        code: 'invalid_document',
        error: `offset is not valid for shape ${JSON.stringify(input.shape)}`,
        path: 'offset',
        hint: '`offset` pages `rows` and `point`; aggregate, series and compare are single blocks. '
          + 'Use `limit` for their size, or `limit` + `offset` to page rows/people.',
      };
    }
    for (const [key, note] of Object.entries(REMOVED_KEYS)) {
      if (!Object.prototype.hasOwnProperty.call(input, key)) continue;
      return {
        ok: false,
        code: 'invalid_document',
        error: note.error,
        path: key,
        hint: note.hint,
      };
    }
  }
  return { ok: true };
}

/**
 * The one strict-argument helper for the digest tools (prd/99 §1).
 *
 * It is derived from the tool's **declared** schema, so there is one source of
 * truth: an unknown key is `unknown_field` with the declared keys, a wrong
 * type/pattern is `invalid_value`, and an omitted argument is left to the tool's
 * documented default. `schema` must be the closed view; the loader gets the
 * opened copy (`openForLoader`) so it cannot strip the key this helper rejects.
 */
export function validateArgs(input, schema, { tool, family } = {}) {
  const properties = schema && schema.properties ? schema.properties : {};
  const declared = Object.keys(properties);
  const familyHint = family === 'sprint'
    ? ' Sprint addresses: id (18568), label (S352), number (352), or state '
      + '(active, next, previous, latest).'
    : family === 'person'
      ? ' Address a person by their pseudonym exactly as the store writes it '
        + '(mixed case, e.g. AaAa) — it is never upper-cased. describe '
        + '{what:"values", name:"person"} lists the valid ones.'
      : '';
  const base = { ok: false, ...(tool ? { tool } : {}) };

  if (input === undefined || input === null) return { ok: true, args: {} };
  if (typeof input !== 'object' || Array.isArray(input)) {
    return {
      ...base,
      code: 'invalid_value',
      error: `arguments must be an object with ${declared.join(', ') || '(no keys)'}`,
      path: '',
      valid: declared,
      hint: 'The argument schema is closed: only the declared keys are accepted.'
        + familyHint,
    };
  }
  for (const key of Object.keys(input)) {
    if (Object.prototype.hasOwnProperty.call(properties, key)) continue;
    return {
      ...base,
      code: 'unknown_field',
      error: `unknown argument ${JSON.stringify(key)}`,
      path: key,
      valid: declared,
      hint: `Unknown keys are rejected, not ignored: a misspelled argument would `
        + `otherwise silently use the default. Accepted here: ${declared.join(', ')}.`
        + familyHint,
    };
  }
  try {
    validateValue(input, schema, '');
  } catch (error) {
    if (!(error instanceof SchemaError)) throw error;
    return {
      ...base,
      code: 'invalid_value',
      error: error.message,
      path: error.path || '',
      valid: error.valid || declared,
      hint: error.hint
        || `The value does not match the declared schema. Accepted keys: ${declared.join(', ')}.`
          + familyHint,
    };
  }
  return { ok: true, args: input };
}

/** `describe` has two conditional rules the schema cannot express. */
export function validateDescribe(input) {
  const checked = validateDocument(input, describeSchema);
  if (!checked.ok) return { ...checked, code: 'invalid_describe' };
  const what = input && input.what ? input.what : 'index';
  const name = input && input.name;
  if (NAME_REQUIRED.has(what) && !name) {
    return {
      ok: false,
      code: 'invalid_describe',
      error: `describe ${what} needs a name`,
      path: 'name',
      hint: 'Examples: {"what":"metric","name":"review_wait"}, {"what":"entity","name":"pr"}, '
        + '{"what":"values","name":"person"}.',
    };
  }
  if (NAME_FORBIDDEN.has(what) && name) {
    return {
      ok: false,
      code: 'invalid_describe',
      error: `describe ${what} takes no name (got ${JSON.stringify(name)})`,
      path: 'name',
      hint: `Use {"what":${JSON.stringify(what)}} alone; names belong to metric, entity and values.`,
    };
  }
  const offset = input && input.offset;
  if (offset !== undefined && what !== 'values') {
    return {
      ok: false,
      code: 'invalid_describe',
      error: `describe ${what} takes no offset (got ${JSON.stringify(offset)})`,
      path: 'offset',
      hint: '`offset` pages `describe.values` only; other `what` projections are not paginated.',
    };
  }
  return { ok: true, what, name, offset };
}

/* ----------------------------------------------------------------- aliases */

/**
 * Documented aggregate aliases (prd/99 §3). Only a name that means exactly the
 * same aggregate is an alias: `median` → `p50`, `avg` → `mean`. `mean` is not
 * accepted for `p50` (they are different answers), so it is never rewritten.
 */
export const AGG_ALIASES = Object.freeze({ median: 'p50', avg: 'mean' });

/**
 * Replace aliases with their canonical aggregate and report each substitution
 * as `accepted_aliases[path] = {from, to}`. The caller's document is not
 * mutated. Canonical duplicates collapse, because they are the same answer.
 */
export function canonicalizeAggregates(input) {
  const document = clone(input && typeof input === 'object' && !Array.isArray(input) ? input : {});
  const accepted = {};
  for (let metricIndex = 0; metricIndex < (document.metrics || []).length; metricIndex += 1) {
    const metric = document.metrics[metricIndex];
    if (!metric || !Array.isArray(metric.aggs)) continue;
    const mapped = [];
    const seen = new Set();
    for (let aggIndex = 0; aggIndex < metric.aggs.length; aggIndex += 1) {
      const value = metric.aggs[aggIndex];
      const canonical = AGG_ALIASES[value] || value;
      if (canonical !== value) {
        accepted[`metrics[${metricIndex}].aggs[${aggIndex}]`] = { from: value, to: canonical };
      }
      if (!seen.has(canonical)) {
        seen.add(canonical);
        mapped.push(canonical);
      }
    }
    metric.aggs = mapped;
  }
  return { document, accepted_aliases: accepted };
}

/* ------------------------------------------------------------------ summary */

/** Numbers a summary quotes, ignoring digits inside identifiers such as `p85`. */
export function summaryNumbers(text) {
  return String(text).match(/(?<![A-Za-z0-9_])-?\d+(?:\.\d+)?/g) || [];
}

const SUMMARY_KEY_ORDER = [
  'n', 'count', 'count_distinct', 'mean', 'p50', 'p75', 'p85', 'p90', 'p95',
  'last', 'sum', 'min', 'max', 'over', 'share', 'r', 'coverage',
];

/* Each aggregate has its own unit, not the metric's (QA B5). `n`/`count` are
 * bare counts; `count_distinct`/`over` count items; `share` is a proportion of
 * the counted cohort; `coverage` is a 0..1 ratio; `r` is unitless. Only the
 * value aggregates (mean, quantiles, sum, min, max, last) carry the metric's
 * unit, and a correlation slope carries the pair's slope unit. */
const COUNT_KEYS = new Set(['n', 'count']);
const ITEM_KEYS = new Set(['count_distinct', 'over']);
const SHARE_KEYS = new Set(['share']);
const RATIO_KEYS = new Set(['coverage']);
const UNITLESS_KEYS = new Set(['r']);
const VALUE_KEYS = new Set([
  'mean', 'p50', 'p75', 'p85', 'p90', 'p95', 'min', 'max', 'sum', 'last',
]);

function isTitleKey(key) {
  return key === 'title' || key === 'ticket_title' || key === 'epic_title'
    || key === 'issuetype' || key === 'title_source' || key === 'title_truncated'
    || key.endsWith('_titles');
}

function collectNumbers(value, out = new Set()) {
  if (typeof value === 'number' && Number.isFinite(value)) out.add(value);
  else if (Array.isArray(value)) for (const item of value) collectNumbers(item, out);
  else if (value && typeof value === 'object') for (const item of Object.values(value)) collectNumbers(item, out);
  return out;
}

function num(value) {
  return String(value);
}

function unitSuffix(unit) {
  return typeof unit === 'string' && unit ? ` ${unit}` : '';
}

/**
 * One aggregate as `{text, sources}`: the sentence fragment and the block
 * numbers it is allowed to quote. A formatting step (a percentage, a 2-dp
 * ratio) may change the digits, so the check is on the source value, not on the
 * rendered text. An aggregate whose unit this builder cannot know returns
 * `null` — the summary omits it rather than attaching the wrong unit.
 */
function aggregateClaim(key, row, block) {
  const value = row[key];
  if (typeof value !== 'number' || !Number.isFinite(value)) return null;
  if (COUNT_KEYS.has(key)) {
    return { text: key === 'n' ? `n=${value}` : `${key}=${value}`, sources: [value] };
  }
  if (ITEM_KEYS.has(key)) return { text: `${key} ${value} items`, sources: [value] };
  if (SHARE_KEYS.has(key)) {
    return { text: `share ${Math.round(value * 1000) / 10}%`, sources: [value] };
  }
  if (RATIO_KEYS.has(key)) return { text: `${key} ${value.toFixed(2)}`, sources: [value] };
  if (UNITLESS_KEYS.has(key)) return { text: `${key}=${value}`, sources: [value] };
  if (block.slope_key === key) {
    return { text: `slope ${value}${unitSuffix(block.slope_unit)}`, sources: [value] };
  }
  if (VALUE_KEYS.has(key)) {
    return { text: `${key} ${value}${unitSuffix(block.unit)}`, sources: [value] };
  }
  return null;
}

/** `74 of 286 over 6.09 h (p85)`: the exact counts `share_over` is made of. */
function shareClaim(row, block) {
  const { over, n } = row;
  const threshold = block.reference_value;
  if (typeof over !== 'number' || typeof n !== 'number') return null;
  if (typeof threshold !== 'number' || !Number.isFinite(threshold)) return null;
  const quantile = typeof block.reference_quantile === 'string'
    ? ` (${block.reference_quantile})` : '';
  return {
    text: `${over} of ${n} over ${threshold}${unitSuffix(block.unit)}${quantile}`,
    sources: [over, n, threshold],
  };
}

/** The dimensions the envelope grouped by (strings or `{dim}` objects). */
function groupDims(envelope, block) {
  const raw = Array.isArray(block.group_by) ? block.group_by
    : (Array.isArray(envelope.group_by) ? envelope.group_by : []);
  return raw
    .map((entry) => (typeof entry === 'string' ? entry : entry && entry.dim))
    .filter((entry) => typeof entry === 'string' && entry);
}

/**
 * The subject of an aggregate row: the group key the envelope grouped by, and
 * only then a slice label carried on the row. A state field (`epic_state`) is
 * never the subject; a null key is named as missing, not invented.
 */
function rowLabel(envelope, block, row) {
  for (const dim of groupDims(envelope, block)) {
    if (!(dim in row)) continue;
    const value = row[dim];
    if (value === null || value === undefined) return `${dim} (missing)`;
    if (typeof value === 'number' && Number.isFinite(value)) return `${dim} ${value}`;
    if (typeof value === 'string' && value && value.length <= 60 && !/\s/.test(value)) {
      return `${dim} ${value}`;
    }
  }
  for (const [key, value] of Object.entries(row)) {
    if (isTitleKey(key) || key === 'unit' || key === 'basis') continue;
    if (typeof value === 'string' && value && value.length <= 48
      && !/\s/.test(value) && !/\d/.test(value)) {
      return value;
    }
  }
  return null;
}

/** The aggregates an aggregate row quotes, in reading order. */
function aggregateKeys(row, block) {
  if (block.pair) {
    return ['r', 'n', block.slope_key, 'coverage']
      .filter((key) => key && typeof row[key] === 'number');
  }
  const keys = [];
  for (const key of SUMMARY_KEY_ORDER) {
    if (typeof row[key] === 'number' && !keys.includes(key)) keys.push(key);
  }
  for (const [key, value] of Object.entries(row)) {
    if (typeof value === 'number' && !keys.includes(key) && !isTitleKey(key)) keys.push(key);
  }
  return keys;
}

/**
 * One sentence for a single-block response, or `null`.
 *
 * The rule is mechanical: every aggregate keeps its **own** unit (`n=92`,
 * `count_distinct 95 items`, `mean 1.24 h`, `r=0.119`, `coverage 1.00`,
 * `74 of 286 over 6.09 h`), a grouped row is labelled by its group key, and a
 * rows/point answer counts its entity (`pr rows: 1 of 1`) instead of quoting a
 * column value. Every quoted number is verified against the block's own value;
 * a censored, pending, suppressed or compare block gets no sentence, because
 * the summariser cannot describe it without misstating the population. The
 * summary is also omitted for more than one block: an S9 answer (corr +
 * histogram + share) is composite and is not summarised.
 */
export function buildSummary(envelope) {
  if (!envelope || typeof envelope !== 'object') return null;
  if (envelope.shape === 'compare') return null;
  const blocks = Array.isArray(envelope.blocks) ? envelope.blocks : [];
  if (blocks.length !== 1) return null;
  const block = blocks[0];
  if (!block || typeof block !== 'object') return null;
  if (block.shape === 'compare' || block.left || block.right) return null;
  // A censored cohort is an unfinished measurement and a pending fact is not a
  // measurement; a sentence over either would overstate the block.
  if (block.censored === true || block.pending === true) return null;

  const numbers = collectNumbers(block);
  let name = String(block.metric || block.entity || block.shape || envelope.shape || 'query');
  if (block.shape === 'aggregate' && typeof block.pair === 'string' && block.pair) {
    name = `${name} (${block.pair})`;
  }
  if (block.histogram) name = `${name} histogram`;
  const rows = Array.isArray(block.rows) ? block.rows : null;

  // Rows and points state their entity and population, never a column value as
  // the subject of the sentence (QA B5: `pr rows: 1 of 1`).
  if (block.entity && (block.shape === 'rows' || block.shape === 'point')) {
    const shown = typeof block.rows_returned === 'number' ? block.rows_returned
      : (rows ? rows.length : 0);
    const total = typeof block.rows_total === 'number' ? block.rows_total : shown;
    const word = block.shape === 'point' ? 'point' : 'rows';
    return `${block.entity} ${word}: ${num(shown)} of ${num(total)}.`;
  }

  if (rows && rows.length) {
    const row = rows[0] && typeof rows[0] === 'object' ? rows[0] : {};
    if (row.suppressed === true) return null;
    const label = rowLabel(envelope, block, row);
    const of = label ? ` for ${label}` : '';

    const claims = [];
    if (typeof row.over === 'number' && typeof row.n === 'number'
      && typeof block.reference_value === 'number') {
      const share = shareClaim(row, block);
      if (share) claims.push(share);
    } else {
      for (const key of aggregateKeys(row, block)) {
        const claim = aggregateClaim(key, row, block);
        if (claim) claims.push(claim);
        if (claims.length >= 4) break;
      }
    }
    if (!claims.length) return null;
    if (!claims.every((claim) => claim.sources.every((value) => numbers.has(value)))) {
      return null;
    }

    let counts = '';
    if (groupDims(envelope, block).length) {
      const shown = typeof block.rows_returned === 'number' ? block.rows_returned : 1;
      const total = typeof block.rows_total === 'number' ? block.rows_total : shown;
      if (total > 1) counts = ` (${num(shown)} of ${num(total)} groups)`;
    }
    return `${name}${of}: ${claims.map((claim) => claim.text).join(', ')}${counts}.`;
  }

  // A histogram has no rows: its coverage is a ratio and its n is a count.
  if (block.histogram && typeof block.n === 'number') {
    const claims = [`n=${num(block.n)}`];
    if (typeof block.coverage === 'number') {
      claims.push(`coverage ${block.coverage.toFixed(2)}`);
    }
    return `${name}: ${claims.join(', ')}.`;
  }

  if (Array.isArray(block.series) && block.series.length) {
    const first = block.series[0] && typeof block.series[0] === 'object' ? block.series[0] : {};
    const shown = typeof block.points_returned === 'number' ? block.points_returned
      : (typeof first.points_returned === 'number' ? first.points_returned : null);
    const total = typeof block.points_total === 'number' ? block.points_total
      : (typeof first.points_total === 'number' ? first.points_total : null);
    // A folded axis is not time (prd/103): one point per position, so the
    // sentence says how many positions the fold returned, never "x of y points".
    const axis = block.bucket_axis;
    if (shown !== null && axis && axis.kind === 'folded') {
      const unit = typeof axis.unit === 'string' ? axis.unit : block.bucket;
      return `${name} series: ${num(shown)} folded points (${unit}).`;
    }
    if (shown !== null && total !== null) {
      const bucket = typeof block.bucket === 'string' ? ` ${block.bucket}` : '';
      return `${name}${bucket} series: ${num(shown)} of ${num(total)} points.`;
    }
    return null;
  }

  if (typeof block.rows_total === 'number') {
    return `${name}: ${num(block.rows_total)} rows.`;
  }
  return null;
}

/* ------------------------------------------------------------------- titles */

const TITLE_KEY_FIELDS = [
  ['key', 'title'],
  ['ticket', 'ticket_title'],
  ['epic', 'epic_title'],
  ['epic_key', 'epic_title'],
];
const TITLE_ARRAY_FIELDS = ['tickets', 'ticket_keys'];
const TITLE_MAP_CAP = 5;
const TITLE_SOURCE = 'user-file';

function lookupTitle(source, value) {
  if (!source || typeof source.get !== 'function') return null;
  const key = normalizeTitleKey(value);
  if (!key) return null;
  const found = source.get(key);
  if (!found || typeof found.summary !== 'string' || !found.summary.trim()) return null;
  return found;
}

function capTitle(summary, cap = TITLE_CAP) {
  const value = String(summary);
  return value.length > cap
    ? { value: value.slice(0, cap), truncated: true }
    : { value, truncated: false };
}

/**
 * The titles state, with the filename's tenant checked (prd/96 §8.4).
 *
 * Exported for the `what_next` digest, which needs the same tenant boundary
 * and the same per-object annotation rules without re-deriving them.
 */
export function titleState(source, tenant) {
  if (!source || typeof source.stats !== 'function') {
    return { available: false, reason: 'titles_csv not configured' };
  }
  const stats = source.stats();
  if (!stats.configured) return { available: false, reason: stats.error || 'titles_csv not configured' };
  if (stats.error) return { available: false, reason: stats.error };
  const state = {
    available: true,
    rows: stats.rows,
    skipped: stats.skipped,
    duplicates: stats.duplicates,
    file_age_h: typeof stats.ageMs === 'number' ? Math.round(stats.ageMs / 36e5) : null,
    mtime: stats.mtime || null,
  };
  if (typeof stats.path === 'string' && stats.path) {
    const filename = stats.path.split(/[\\/]/).pop();
    const parsed = parseTitlesFilename(stats.path);
    if (!parsed) {
      state.warning = `titles filename ${JSON.stringify(filename)} is not `
        + 'megaspeed-titles-<tenant>-<YYYYMMDD>.csv; tenant not checked';
    } else if (tenant && String(parsed.tenant) !== String(tenant)) {
      state.warning = `file tenant ${parsed.tenant} ≠ configured ${tenant}`;
      state.blocked = true;
    }
  }
  return state;
}

/**
 * Attach titles to one row/group object. Returns the bookkeeping the trim
 * needs — which fields were added, how many titles survive, how many keys were
 * dropped by the five-key cap — or `null` when the object carries no title.
 */
export function annotateObject(object, source) {
  const added = [];
  const keys = [];
  const omittedKeys = [];
  let count = 0;
  let omitted = 0;
  let truncated = false;
  const put = (field, value) => {
    if (object[field] === undefined) added.push(field);
    object[field] = value;
  };

  for (const [field, out] of TITLE_KEY_FIELDS) {
    const key = normalizeTitleKey(object[field]);
    const found = key ? lookupTitle(source, key) : null;
    if (!found) continue;
    const capped = capTitle(found.summary);
    truncated = truncated || capped.truncated;
    put(out, capped.value);
    count += 1;
    keys.push(key);
    if (found.issuetype && !object.issuetype) put('issuetype', String(found.issuetype));
  }

  for (const field of TITLE_ARRAY_FIELDS) {
    const list = object[field];
    if (!Array.isArray(list)) continue;
    const map = {};
    let taken = 0;
    for (const item of list) {
      const key = normalizeTitleKey(item);
      if (!key) continue;
      const found = lookupTitle(source, key);
      if (!found) continue;
      if (taken >= TITLE_MAP_CAP) {
        omitted += 1;
        omittedKeys.push(key);
        continue;
      }
      const capped = capTitle(found.summary);
      truncated = truncated || capped.truncated;
      map[key] = capped.value;
      taken += 1;
      count += 1;
      keys.push(key);
    }
    if (taken) put(`${field}_titles`, map);
  }

  if (!count && !omitted) return null;
  if (count) put('title_source', TITLE_SOURCE);
  if (truncated) put('title_truncated', true);
  // `keys`/`omitted_keys` let a caller count **unique** titles rather than
  // placements (the what_next brief does; QA m4).
  return {
    holder: object, fields: added, count, omitted, keys, omitted_keys: omittedKeys,
  };
}

/** Every row (or series group object) the plugin may annotate. */
function* queryObjects(payload) {
  const seen = new Set();
  function* fromBlock(block, depth = 0) {
    if (!block || typeof block !== 'object' || depth > 4) return;
    for (const row of Array.isArray(block.rows) ? block.rows : []) {
      if (row && typeof row === 'object' && !Array.isArray(row) && !seen.has(row)) {
        seen.add(row);
        yield row;
      }
    }
    for (const series of Array.isArray(block.series) ? block.series : []) {
      const group = series && series.group;
      if (group && typeof group === 'object' && !Array.isArray(group) && !seen.has(group)) {
        seen.add(group);
        yield group;
      }
    }
    if (block.left) yield* fromBlock(block.left, depth + 1);
    if (block.right) yield* fromBlock(block.right, depth + 1);
  }
  for (const block of Array.isArray(payload.blocks) ? payload.blocks : []) yield* fromBlock(block);
  if (payload.left) yield* fromBlock(payload.left);
  if (payload.right) yield* fromBlock(payload.right);
}

function titlesBlock(state, entries, omitted) {
  const out = state.available
    ? {
      available: true,
      rows: state.rows,
      skipped: state.skipped,
      duplicates: state.duplicates,
      file_age_h: state.file_age_h,
      mtime: state.mtime,
    }
    : { available: false, reason: state.reason };
  out.attached = entries.reduce((sum, entry) => sum + entry.count, 0);
  if (omitted) out.titles_omitted = omitted;
  if (state.warning) out.warning = state.warning;
  return out;
}

/**
 * Attach titles to a query response without touching the caller's object.
 * Public for the tests; the tool uses the same walk inside the budget loop.
 */
export function attachQueryTitles(envelope, source, { tenant } = {}) {
  const payload = JSON.parse(JSON.stringify(envelope));
  const state = titleState(source, tenant);
  const entries = [];
  if (state.available && !state.blocked) {
    for (const object of queryObjects(payload)) {
      const entry = annotateObject(object, source);
      if (entry) entries.push(entry);
    }
  }
  const omitted = entries.reduce((sum, entry) => sum + entry.omitted, 0);
  payload.titles = titlesBlock(state, entries, omitted);
  return { payload, entries, titles: payload.titles };
}

/* ------------------------------------------------------------------ budgets */

function clone(value) {
  return value === undefined ? undefined : JSON.parse(JSON.stringify(value));
}

/** Every block in a response, including a compare block's two sides. */
function allBlocks(payload) {
  const out = [];
  const add = (block, depth) => {
    if (!block || typeof block !== 'object' || depth > 4) return;
    out.push(block);
    if (block.left) add(block.left, depth + 1);
    if (block.right) add(block.right, depth + 1);
  };
  for (const block of Array.isArray(payload.blocks) ? payload.blocks : []) add(block, 0);
  if (payload.left) add(payload.left, 0);
  if (payload.right) add(payload.right, 0);
  return out;
}

function dropTailRow(payload) {
  const withRows = allBlocks(payload).filter((block) => Array.isArray(block.rows) && block.rows.length);
  if (!withRows.length) return false;
  const block = withRows[withRows.length - 1];
  block.rows.pop();
  block.rows_returned = block.rows.length;
  block.rows_dropped = (block.rows_dropped || 0) + 1;
  block.truncated = true;
  payload.truncated = true;
  return true;
}

/**
 * The server is supposed to hold the wire payload to 3,584 B. If it does not,
 * drop **tail rows only** here (never a number, never a series) and say so.
 */
export function trimServerPayload(payload, cap = QUERY_WIRE_CAP) {
  let dropped = 0;
  while (byteLength(JSON.stringify(payload)) > cap) {
    if (!dropTailRow(payload)) break;
    dropped += 1;
  }
  return dropped;
}

/**
 * Assemble the model-facing response: server fields verbatim, then the summary,
 * then titles, then the 4,096 B budget. Titles go before rows (largest rows
 * first); a row is dropped only when the payload alone is still over.
 *
 * Returns `{payload, bytes, over}`; `over` means even an empty annotation set
 * and no tail rows could fit, which the caller reports as a `budget` failure.
 */
export function assembleQueryResponse(serverPayload, {
  source, tenant, documentVersion, acceptedAliases,
} = {}) {
  const payload = clone(serverPayload && typeof serverPayload === 'object' ? serverPayload : {});
  trimServerPayload(payload, QUERY_WIRE_CAP);
  if (acceptedAliases && Object.keys(acceptedAliases).length) {
    payload.accepted_aliases = acceptedAliases;
  }

  const state = titleState(source, tenant);
  const entries = [];
  if (state.available && !state.blocked) {
    for (const object of queryObjects(payload)) {
      const entry = annotateObject(object, source);
      if (entry) entries.push(entry);
    }
  }
  // Largest rows first: the trim gives up the most bytes for the least value.
  entries.sort((left, right) => (
    byteLength(JSON.stringify(right.holder)) - byteLength(JSON.stringify(left.holder))
  ));

  let omitted = entries.reduce((sum, entry) => sum + entry.omitted, 0);
  if (payload.ok === undefined) payload.ok = true;
  if (documentVersion !== undefined && payload.document_version === undefined) {
    payload.document_version = documentVersion;
  }
  payload.titles = titlesBlock(state, entries, omitted);
  payload.bytes = 0;

  const refreshSummary = () => {
    const summary = buildSummary(payload);
    if (summary) payload.summary = summary;
    else delete payload.summary;
  };
  refreshSummary();

  const dropOneTitle = () => {
    if (!entries.length) return false;
    const entry = entries.shift();
    for (const field of entry.fields) delete entry.holder[field];
    omitted += entry.count;
    payload.titles = titlesBlock(state, entries, omitted);
    return true;
  };

  let guard = 0;
  while (guard < 512) {
    guard += 1;
    const size = byteLength(JSON.stringify(payload));
    if (size <= QUERY_CAP) {
      if (payload.bytes === size) break;
      payload.bytes = size;
      continue;
    }
    if (dropOneTitle()) continue;
    if (!dropTailRow(payload)) break;
    refreshSummary();
  }

  const bytes = byteLength(JSON.stringify(payload));
  return { payload, bytes, over: bytes > QUERY_CAP };
}

/* ------------------------------------------------------------------ catalog */

function catalogPath(what, name, offset) {
  const params = new URLSearchParams({ section: what });
  if (name) params.set('name', name);
  if (offset !== undefined && offset !== null) params.set('offset', String(offset));
  return `/api/query/catalog?${params.toString()}`;
}

/** Every array in a response, with the key that holds it (titles excluded). */
function responseArrays(value, key = '', out = []) {
  if (Array.isArray(value)) {
    if (key !== 'titles') out.push(value);
    for (const item of value) responseArrays(item, key, out);
  } else if (value && typeof value === 'object') {
    for (const [nestedKey, nested] of Object.entries(value)) responseArrays(nested, nestedKey, out);
  }
  return out;
}

/** Drop tail entries from the largest array until `describe` fits (4 KB). */
function fitDescribe(payload, cap = DESCRIBE_CAP) {
  let omitted = 0;
  let guard = 0;
  while (guard < 4096 && byteLength(JSON.stringify(payload)) > cap) {
    guard += 1;
    const arrays = responseArrays(payload).filter((array) => array.length);
    if (!arrays.length) break;
    const largest = arrays.reduce((left, right) => (
      byteLength(JSON.stringify(left)) >= byteLength(JSON.stringify(right)) ? left : right
    ));
    largest.pop();
    omitted += 1;
  }
  if (omitted) {
    payload.truncated = true;
    payload.omitted = omitted;
  }
  const bytes = byteLength(JSON.stringify(payload));
  return { payload, bytes, over: bytes > cap };
}

/** The titles state `describe.index` reports (prd/96 §8.5). */
function describeTitles(source, tenant) {
  const state = titleState(source, tenant);
  if (!state.available) return { available: false, reason: state.reason };
  return {
    available: true,
    rows: state.rows,
    skipped: state.skipped,
    duplicates: state.duplicates,
    file_age_h: state.file_age_h,
    ...(state.warning ? { warning: state.warning } : {}),
  };
}

/* ------------------------------------------------------------------- errors */

function defaultHint(code, status) {
  if (code === 'timeout') return 'The transport budget expired; retry the same call, or ask for a narrower window.';
  if (code === 'unreachable') return 'Is the megaspeed server running on the configured url?';
  if (code === 'budget') return 'Ask for fewer groups, a coarser bucket, fewer fields or a smaller limit.';
  if (code === 'busy') return 'The server allows two concurrent queries; retry shortly.';
  switch (status) {
    case 400: return 'The server rejected the document at `path`; call `describe` for the valid names, fields or values.';
    case 403: return 'The request failed the server’s same-origin check; call through this plugin, not by hand.';
    case 404: return 'The configured tenant is not a store the server holds.';
    case 429: return 'The server is busy; retry shortly.';
    case 503: return 'The store is unreadable or the query hit the server deadline; retry, or ask the operator.';
    case 0: return 'Is the megaspeed server running on the configured url?';
    default: return 'The fields above are the server’s own reason.';
  }
}

/**
 * The server's `{code,error,path,valid}` surfaced verbatim when it sent one;
 * a transport failure becomes `timeout`/`unreachable` instead of a throw.
 */
export function failurePayload(tool, result) {
  const body = result && result.json && typeof result.json === 'object' ? result.json : {};
  const status = result && typeof result.status === 'number' ? result.status : 0;
  const code = typeof body.code === 'string' && body.code
    ? body.code
    : result && result.timedOut
      ? 'timeout'
      : status === 0
        ? 'unreachable'
        : status
          ? `http_${status}`
          : 'error';
  const out = { ok: false, tool, code };
  const message = [body.error, body.detail].find((value) => typeof value === 'string' && value.trim());
  out.error = message ? message.trim() : String(
    (result && result.error) || 'the server did not explain the failure',
  );
  if (body.path !== undefined) out.path = body.path;
  if (Array.isArray(body.valid)) out.valid = body.valid.slice(0, 20);
  if (Array.isArray(body.candidates)) out.candidates = body.candidates.slice(0, 20);
  out.hint = typeof body.hint === 'string' && body.hint.trim()
    ? body.hint.trim()
    : defaultHint(code, status);
  if (status) out.status = status;
  // the wait the server asked for (a 429 busy), so the model can honour it
  const wait = Number(result && result.retryAfterMs);
  if (Number.isFinite(wait) && wait >= 0) out.retry_after_ms = Math.round(wait);
  return out;
}

/* -------------------------------------------------------------------- tools */

function localFailure(tool, checked) {
  const out = {
    ok: false,
    tool,
    code: checked.code || 'invalid_document',
    error: checked.error,
    path: checked.path || '',
  };
  if (checked.valid) out.valid = checked.valid;
  out.hint = checked.hint
    || 'The document is closed: only the fields in this tool’s schema are accepted. '
    + 'Call `describe` for metric names, row fields and dimension values.';
  return { content: JSON.stringify(out), metadata: { tool, ok: false } };
}

/**
 * Build the two prd/96 tools around one connection and one catalog cache.
 *
 * `options`: `base`, `tenant`, `timeoutMs`, `fetchImpl`, `titles` (a title
 * source), `documentVersion`. The cache is keyed by `(what, name)` and cleared
 * whenever an observed `catalog_version` changes; query results are never
 * cached, so a title file edit or a definition change shows immediately.
 */
export function createProtocolTools({
  base, tenant, timeoutMs = DEFAULT_TIMEOUT_MS, fetchImpl = fetch, titles = null, documentVersion,
} = {}) {
  const version = {
    // prd/102 §1: the wire document version moved to 2 (the holder point's
    // `direction` default). A plugin with no catalog yet must still send it, or
    // its first query is an `unknown_version`; a response/catalog overrides it.
    document: Number.isFinite(Number(documentVersion)) && Number(documentVersion) >= 1
      ? Number(documentVersion)
      : 2,
    catalog: null,
  };
  const catalogCache = new Map();

  /** Record a response's versions; an observed catalog bump invalidates the cache. */
  function observe(body) {
    if (!body || typeof body !== 'object') return;
    const seen = Number(body.document_version);
    if (Number.isFinite(seen) && seen >= 1) version.document = seen;
    if (body.catalog_version !== undefined && body.catalog_version !== null) {
      const catalog = String(body.catalog_version);
      if (version.catalog !== null && version.catalog !== catalog) catalogCache.clear();
      version.catalog = catalog;
    }
  }

  const describeTool = {
    name: 'describe',
    description:
      'Look up the query registry before asking `query`. `what` is one of index (default: metric '
      + 'families, dimension names, shapes, limits, document/catalog versions and the operator’s '
      + 'titles state), metric (with name: one record with its dimensions, aggs, cohorts, window '
      + 'kinds, defaults and examples), dimensions, shapes (the five shapes and four capabilities), '
      + 'entity (with name: the allowlisted row fields), values (with name: person/sprint/annotation '
      + 'ids, paginated with offset), annotations, or addresses (the id/label/number/state forms per '
      + 'object family; optional name picks one family). Every answer is ≤ 4 KB. Call this when `query` rejects a '
      + 'name, field or value; two calls answer the whole corpus.',
    input: DESCRIBE_SCHEMA,
    options: { namespace: 'megaspeed', codemode: true },
    async execute(input, context) {
      try {
        const args = input && typeof input === 'object' ? input : {};
        const checked = validateDescribe(args);
        if (!checked.ok) return localFailure('describe', checked);
        const { what, name, offset } = checked;
        if (what === 'addresses') {
          // prd/99 §4: the address vocabulary is catalogue, not prose. It is
          // generated here because this plugin owns the projection and the
          // server's registry is closed to a new section in this unit.
          const projection = addressesProjection(name);
          if (!projection.ok) return localFailure('describe', projection);
          const payload = { ok: true, what: 'addresses', families: projection.families };
          const fitted = fitDescribe(payload);
          if (fitted.over) {
            const out = {
              ok: false,
              tool: 'describe',
              code: 'budget',
              error: `describe addresses is ${fitted.bytes} bytes, over the ${DESCRIBE_CAP}-byte cap`,
              hint: 'Ask for one family: {"what":"addresses","name":"sprint"}.',
            };
            return { content: JSON.stringify(out), metadata: { tool: 'describe', ok: false, bytes: fitted.bytes } };
          }
          return {
            content: JSON.stringify(fitted.payload),
            metadata: { tool: 'describe', ok: true, status: 200, bytes: fitted.bytes, cached: true },
          };
        }
        const cacheKey = `${what}\u0000${name || ''}\u0000${offset ?? ''}`;
        let body = catalogCache.get(cacheKey);
        let status = 200;
        let cached = true;
        if (!body) {
          cached = false;
          const result = await getJson({
            base,
            path: catalogPath(what, name, offset),
            tenant,
            timeoutMs,
            signal: context && context.signal,
            fetchImpl,
            maxBytes: DESCRIBE_CAP * READ_SLACK,
          });
          if (!result.ok) {
            const out = failurePayload('describe', result);
            return {
              content: JSON.stringify(out),
              metadata: { tool: 'describe', ok: false, status: result.status },
            };
          }
          if (!result.json || typeof result.json !== 'object' || Array.isArray(result.json)) {
            const out = {
              ok: false,
              tool: 'describe',
              code: 'bad_catalog',
              error: 'the catalog response is not a JSON object',
              hint: 'The server may be an older build without /api/query/catalog; check its version.',
            };
            return { content: JSON.stringify(out), metadata: { tool: 'describe', ok: false } };
          }
          observe(result.json);
          body = result.json;
          catalogCache.set(cacheKey, body);
          status = result.status;
        }

        const payload = clone(body);
        if (payload.ok === undefined) payload.ok = true;
        if (payload.what === undefined) payload.what = what;
        if (what === 'index') {
          payload.titles = describeTitles(titles, tenant);
          payload.address_families = Object.keys(ADDRESS_FAMILIES);
        }
        const fitted = fitDescribe(payload);
        if (fitted.over) {
          const out = {
            ok: false,
            tool: 'describe',
            code: 'budget',
            error: `describe ${what} is ${fitted.bytes} bytes after trimming, over the ${DESCRIBE_CAP}-byte cap`,
            hint: 'Ask for one `what` at a time, or a narrower `name`.',
          };
          return { content: JSON.stringify(out), metadata: { tool: 'describe', ok: false, bytes: fitted.bytes } };
        }
        return {
          content: JSON.stringify(fitted.payload),
          metadata: {
            tool: 'describe',
            ok: true,
            status,
            bytes: fitted.bytes,
            cached,
            ...(fitted.payload.catalog_version !== undefined
              ? { catalog_version: fitted.payload.catalog_version } : {}),
          },
        };
      } catch (error) {
        const out = {
          ok: false,
          tool: 'describe',
          code: 'internal',
          error: String(error && error.message ? error.message : error),
          hint: 'The plugin failed before the server answered; check the plugin’s `url` option.',
        };
        return { content: JSON.stringify(out), metadata: { tool: 'describe', ok: false } };
      }
    },
  };

  const queryTool = {
    name: 'query',
    description:
      'Run one read-only project-flow query over the megaspeed bundle. Shapes: aggregate (grouped '
      + 'aggregate/quantiles), series (bucketed), rows (entity rows), point (point-in-time) and '
      + 'compare (same cohort, two windows). Metrics and fields are registry names; at most three '
      + 'metrics, two group dimensions and 25 groups/rows; rows and point page with `limit` + '
      + '`offset` and the block echoes `offset`/`next_offset`. The server applies and echoes every '
      + 'default; this tool adds only the configured tenant and the document version. '
      + 'Examples: {"shape":"aggregate","metrics":[{"name":"review_wait","aggs":["count","mean","p50","p85"]}],'
      + '"window":{"days":28},"group_by":[{"dim":"repo"}]} answers "median wait by repo, 28 d"; '
      + '`median` and `avg` are documented aliases for `p50` and `mean`; the response echoes them '
      + 'in `accepted_aliases`. '
      + '{"shape":"rows","entity":"pr","window":{"days":28},"where":{"waiting_hours":{"range":{"gte":40}}},'
      + '"fields":["pr","tickets","state","waiting_hours"],"order_by":["waiting_hours"],"limit":20} '
      + 'answers "PRs waiting > 40 h". Call `describe` when a name, field or value is rejected; never '
      + 'fetch a page payload to post-process it. Titles are optional and come from the operator’s file.',
    input: QUERY_SCHEMA,
    options: { namespace: 'megaspeed', codemode: true },
    async execute(input, context) {
      try {
        const args = input && typeof input === 'object' ? input : {};
        const checked = validateDocument(args);
        if (!checked.ok) return localFailure('query', checked);
        const canonical = canonicalizeAggregates(args);
        const document = { ...canonical.document, v: version.document };
        const result = await postJson({
          base,
          path: '/api/query',
          tenant,
          body: document,
          timeoutMs,
          signal: context && context.signal,
          fetchImpl,
          maxBytes: QUERY_CAP * READ_SLACK,
        });
        if (!result.ok) {
          const out = failurePayload('query', result);
          return {
            content: JSON.stringify(out),
            metadata: { tool: 'query', ok: false, status: result.status },
          };
        }
        if (!result.json || typeof result.json !== 'object' || Array.isArray(result.json)) {
          const out = {
            ok: false,
            tool: 'query',
            code: 'bad_response',
            error: 'the query response is not a JSON object',
            hint: 'The server may be an older build; check its version.',
          };
          return { content: JSON.stringify(out), metadata: { tool: 'query', ok: false } };
        }
        observe(result.json);
        if (result.json.ok === false) {
          return {
            content: JSON.stringify(failurePayload('query', result)),
            metadata: { tool: 'query', ok: false, status: result.status },
          };
        }
        const assembled = assembleQueryResponse(result.json, {
          source: titles,
          tenant,
          documentVersion: version.document,
          acceptedAliases: canonical.accepted_aliases,
        });
        if (assembled.over) {
          const out = {
            ok: false,
            tool: 'query',
            code: 'budget',
            error: `the response is ${assembled.bytes} bytes after trimming, over the ${QUERY_CAP}-byte tool budget`,
            hint: 'Ask for fewer groups, a coarser bucket, fewer fields or a smaller limit.',
          };
          return {
            content: JSON.stringify(out),
            metadata: { tool: 'query', ok: false, bytes: assembled.bytes },
          };
        }
        return {
          content: JSON.stringify(assembled.payload),
          metadata: {
            tool: 'query',
            ok: true,
            status: result.status,
            bytes: assembled.bytes,
            ...(assembled.payload.catalog_version !== undefined
              ? { catalog_version: assembled.payload.catalog_version } : {}),
          },
        };
      } catch (error) {
        const out = {
          ok: false,
          tool: 'query',
          code: 'internal',
          error: String(error && error.message ? error.message : error),
          hint: 'The plugin failed before the server answered; check the plugin’s `url` option.',
        };
        return { content: JSON.stringify(out), metadata: { tool: 'query', ok: false } };
      }
    },
  };

  return {
    tools: [describeTool, queryTool],
    /** For tests and diagnostics. */
    state: version,
  };
}
