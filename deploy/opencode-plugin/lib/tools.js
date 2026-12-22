/* The megaspeed tool catalogue (prd/95, prd/96).
 *
 * Fifteen tools, one envelope: thirteen digests (prd/95, prd/98's `what_next`
 * and prd/102's `person`) and the two closed query-protocol tools (`describe`,
 * `query`, prd/96). The names and arguments
 * were chosen from the 24-question benchmark in the PRD, not from the endpoint
 * list: a model should ask "what's the constraint", not "which of thirty
 * routes holds cycle time".
 *
 * `catalog()` is pure apart from the title source it closes over, so the tests
 * exercise the real definitions against a stub HTTP server.
 */

import fs from 'node:fs';

import {
  DEFAULT_TIMEOUT_MS, DIGEST_CAP, RAW_CAP, READ_SLACK, byteLength, digestPath, failure, fitRows,
  getJson, serverFailure, validateBase,
} from './client.js';
import { createProtocolTools, failurePayload, openForLoader, validateArgs } from './query.js';
import { createTitleSource } from './titles.js';
import { whatNextTool } from './what_next.js';

export const NAMESPACE = {
  name: 'megaspeed',
  description:
    'Read-only project flow and delivery digests from the local megaspeed server: constraint, '
    + 'cycle time, epics, sprints, tickets, review queues, worklog and data hygiene, plus a closed '
    + 'ad-hoc query layer (`describe`, `query`). Every answer carries as_of, window and n; `gaps` '
    + 'names what the store cannot answer. Never write.',
};

/** A digest row key can look like a ticket; ticket-digest rows carry segment ids. */
const TICKET_KEY = /^[A-Z][A-Z0-9]*-\d+$/;

/**
 * The GET paths `/raw` may reach: the read-only dashboard surface, minus the
 * expensive or unsafe ones (`/api/simulate` runs a simulation, `/api/eval` and
 * `/api/screenshot` drive a browser, annotations write on POST/DELETE). The
 * allowlist is the safety boundary — never a proxy.
 */
const RAW_PATHS = [
  /^\/api\/(health|meta|tenants|calendar)$/,
  /^\/api\/events(\/counts)?$/,
  /^\/api\/objects$/,
  /^\/api\/ticket\/[A-Za-z][A-Za-z0-9_]*-[0-9]+$/,
  /^\/api\/epic\/[A-Za-z][A-Za-z0-9_]*-[0-9]+$/,
  /^\/api\/(epics|sprints)$/,
  /^\/api\/sprint\/[A-Za-z0-9_-]+$/,
  /^\/api\/(blocking|queues|delivery|aging|insights|verdict|pr-size|forecast|trend|trend\/compare|annotations)$/,
  /^\/api\/digest\/[a-z]+(\/[A-Za-z0-9_-]+)?$/,
];

const envelopeHint =
  'Envelope: answer, kpis[{label,value,unit,n}], rows, rows_total, caveats, gaps. '
  + 'A `gaps` entry means the store cannot answer that field yet — say so, never fill it in.';

/**
 * A non-200 digest failure: the server's own sentence and hint, plus the
 * structured `code`/`path`/`valid`/`candidates` prd/99 §1 asks for.
 *
 * The sentence is never replaced by "HTTP 404": a label the store does not hold
 * (`unknown sprint S999`) and an ambiguous one (409 with candidates) must stay
 * distinguishable to a model that only sees this answer.
 */
function digestFailure(tool, result) {
  const structured = failurePayload(tool, result);
  const explained = serverFailure(result);
  return { ...structured, error: explained.error, hint: explained.hint };
}

/** The note that a configured tenant replaced an explicit `?tenant=` query. */
function tenantMeta(result) {
  return result && result.tenantOverride !== null && result.tenantOverride !== undefined
    ? { tenant_override: result.tenantOverride }
    : {};
}

const daysSchema = {
  type: 'integer',
  minimum: 1,
  maximum: 3650,
  description: 'Window in days. Omit for this tool’s default (flow defaults to the last 28 days so '
    + 'a previous window exists for its delta; the other day tools default to all time). A bigger '
    + 'window includes older items.',
};

/**
 * The two entity tools take the same key shape but not the same kind of object.
 * The server rejects a cross-kind key, so the description has to carry the
 * distinction: a model cannot discover it from the schema alone (QA round 2, M-2).
 */
const KEY_PATTERN = '^[A-Za-z][A-Za-z0-9_]*-[0-9]+$';
function keySchema(description) {
  return { type: 'string', pattern: KEY_PATTERN, description };
}

const epicKeySchema = keySchema(
  'An **epic** key (e.g. DEMO-12345). A story key is rejected — use `ticket`.',
);
const ticketKeySchema = keySchema(
  'A **story/ticket** key (e.g. DEMO-12345). An epic key is rejected — use `epic`.',
);

function objectSchema(properties, required = []) {
  const schema = { type: 'object', properties, additionalProperties: false };
  if (required.length) schema.required = required;
  return schema;
}

/** The ticket for one row's key, if the row has a ticket-shaped key and a title. */
function titleFor(source, key) {
  if (!source || typeof key !== 'string' || !TICKET_KEY.test(key)) return null;
  const found = source.get(key);
  return found && found.summary ? found : null;
}

/**
 * Attach titles where the file has them, and report the file's own state.
 *
 * Titles are labelled `title_source: "user-file"` so a reader can never mistake
 * them for store data — the store has none, by design (prd/02).
 */
export function attachTitles(payload, source, extraKey) {
  const out = { ...payload };
  // clone the row objects: attaching a title must not edit the caller's payload
  const rows = Array.isArray(out.rows) ? out.rows.map((row) => ({ ...row })) : [];
  if (Array.isArray(out.rows)) out.rows = rows;
  let attached = 0;
  for (const row of rows) {
    const found = titleFor(source, row && row.key);
    if (!found) continue;
    row.title = found.summary;
    if (found.issuetype) row.issuetype = found.issuetype;
    row.title_source = 'user-file';
    attached += 1;
  }
  const top = titleFor(source, extraKey);
  if (top) {
    out.title = top.summary;
    if (top.issuetype) out.issuetype = top.issuetype;
    out.title_source = 'user-file';
    attached += 1;
  }
  const stats = source && typeof source.stats === 'function' ? source.stats() : { configured: false };
  if (attached) {
    out.titles = {
      source: 'user-file',
      attached,
      rows: stats.rows,
      skipped: stats.skipped,
      duplicates: stats.duplicates,
      age_h: stats.ageMs === null || stats.ageMs === undefined ? null : Math.round(stats.ageMs / 36e5),
    };
  } else if (stats.configured && stats.error) {
    // configured but unusable: say why, do not silently drop the feature
    out.gaps = Array.isArray(out.gaps) ? out.gaps.slice() : [];
    if (!out.gaps.some((gap) => gap && gap.field === 'titles_csv')) {
      out.gaps.push({ field: 'titles_csv', why: stats.error });
    }
  }
  return out;
}

/** `/api/…` GET path → normalized pathname, or `null` when it is not allowed. */
export function rawPath(value) {
  const raw = String(value === undefined || value === null ? '' : value).trim();
  if (!raw || raw.length > 512) return null;
  if (/[\u0000-\u001f\\]/.test(raw)) return null;
  let url;
  try {
    url = new URL(raw, 'http://megaspeed.local');
  } catch {
    return null;
  }
  if (url.origin !== 'http://megaspeed.local') return null;
  if (!RAW_PATHS.some((pattern) => pattern.test(url.pathname))) return null;
  // **No rewriting.** `new URL` resolves `.`, `..` and `%2e%2e` before the
  // allowlist sees the path, so a request whose normalised pathname is not the
  // path the caller wrote is a request for a path the caller never named:
  // `/api/digest/A/../health` used to be answered as `/api/digest/health`. The
  // allowlist is a boundary, not a rewriter — anything that does not already
  // look exactly like an allowlisted GET is refused, not repaired.
  const sent = raw.split(/[?#]/, 1)[0];
  if ((sent.startsWith('/') ? sent : `/${sent}`) !== url.pathname) return null;
  // The query is the caller's own and reaches the server verbatim; a fragment
  // is never sent, so it cannot change which route answers.
  return `${url.pathname}${url.search}`;
}

const DIGESTS = [
  {
    name: 'overview',
    args: { days: daysSchema },
    description:
      'The project constraint and the lever to pull: removable hours (live + tail), the top levers '
      + 'each with the hours at stake and the population they cover, cycle time and rolled yield. '
      + 'The window is the requested one — pass days for a recent window; omitted, it is all time, '
      + 'and the answer says which. Start here for "how is the project doing" or "what should we fix first".',
    days: true,
    path: (input) => digestPath('overview', input),
  },
  {
    name: 'flow',
    args: { days: daysSchema },
    description:
      'Flow health: cycle median and p85 with the tail, flow efficiency, where the waiting happens, '
      + 'and the change against the previous window when both windows have enough merged PRs. '
      + 'Defaults to the last 28 days so a previous window exists for the delta; pass days for '
      + 'another window. Use for "are we getting faster", not for one ticket.',
    days: true,
    path: (input) => digestPath('flow', input),
  },
  {
    name: 'epics',
    args: { days: daysSchema },
    description:
      'The epic portfolio ranked by open points × oldest wait, with whether each epic has a target '
      + 'window. Use to decide which epic to open first.',
    days: true,
    path: (input) => digestPath('epics', input),
  },
  {
    name: 'epic',
    args: { key: epicKeySchema },
    description:
      'One epic: stories/points done, the stuck children past their segment median ranked with owner '
      + 'and wait, the top segment totals, and which fields (targets, dependencies) the store cannot answer.',
    required: ['key'],
    path: (input) => digestPath('epic', input),
  },
  {
    name: 'sprint',
    args: {
      id: {
        type: 'string',
        minLength: 1,
        maxLength: 32,
        pattern: '^(?:[Ss]?[0-9]+|[Aa]ctive|[Nn]ext|[Pp]revious|[Ll]atest)$',
        description: 'Any sprint address: the store id (18568), a label (S352), a number (352), '
          + 'or a state word (active, next, previous, latest). Omit for the sprint in flight. '
          + 'The payload echoes resolved {id, label, form}.',
      },
    },
    family: 'sprint',
    description:
      'One sprint (default: active): the clock, committed vs adopted, done, the at-risk list, the '
      + 'refusal when the store will not forecast, and carry-in/carry-out counts. Address it by id, '
      + 'S-number label, number, or active/next/previous/latest; the response echoes `resolved`.',
    path: (input) => digestPath('sprint', input),
  },
  {
    name: 'sprints',
    args: { days: daysSchema },
    description:
      'The sprint portfolio: one row per sprint in the window — state, length, committed vs '
      + 'adopted, done, carry-out, delivered items, cycle p50/p85 — with the sprint in flight '
      + 'marked. A closed row is measured as of its close. Use for "how did the last N sprints go"; '
      + 'ask `sprint` for one sprint\'s forecast and at-risk list.',
    days: true,
    path: (input) => digestPath('sprints', input),
  },
  {
    name: 'ticket',
    args: { key: ticketKeySchema },
    description:
      'One ticket: the one-sentence answer, measured segments in hours, its PRs and open PRs, '
      + 'efficiency, and whether the history is censored.',
    required: ['key'],
    path: (input) => digestPath('ticket', input),
  },
  {
    name: 'people',
    args: { days: daysSchema },
    description:
      'Per person (pseudonyms only, bots excluded): PRs owed, oldest and median wait, stories in '
      + 'flight and the mean concurrent WIP each carries — a mean, not a live open-PR count. Use for '
      + '"who owes reviews" and "who is carrying the most WIP". For one named person, use `person`.',
    days: true,
    path: (input) => digestPath('people', input),
  },
  {
    name: 'person',
    args: {
      pseudonym: {
        type: 'string',
        minLength: 1,
        maxLength: 64,
        description: 'A person pseudonym exactly as the store writes it — mixed case is data '
          + '(AaAa). It is never upper-cased: an upper-cased copy names nobody. List the valid '
          + 'ones with describe {what:"values", name:"person"}.',
      },
      days: daysSchema,
    },
    required: ['pseudonym'],
    family: 'person',
    description:
      'One person, both directions: what they **owe** (items where they hold the ball, with their '
      + 'own turn_h and asked_since since the current charge opened) and what they **wait** on '
      + '(blocked_by_h, blocked_on, or a service court ready|ci). One flat rows list with row_type, '
      + 'per-direction kpis carrying their population, person_kind, caveats and gaps. A person with '
      + 'no debt is a stated zero; an unknown pseudonym is a 404 naming the address forms. Use for '
      + '"what is blocked on X".',
    path: (input) => digestPath('person', { key: input.pseudonym, days: input.days }),
  },
  {
    name: 'reviews',
    args: { days: daysSchema },
    description:
      'Review process health: first-human-review median and p90 (the payload’s tail quantile), review '
      + 'rounds (the median over merged PRs, plus the p90 and over-target counts), PR size against the '
      + 'cap, and what an extra round costs.',
    days: true,
    path: (input) => digestPath('reviews', input),
  },
  {
    name: 'worklog',
    args: { days: daysSchema },
    description:
      'Logged hours versus visible PR work, plus late worklogs: the per-story outliers with their logged '
      + 'hours and late count, and the aggregate. The digest does not break logging down by individual; '
      + 'use it as the trust check on time reporting.',
    days: true,
    path: (input) => digestPath('worklog', input),
  },
  {
    name: 'hygiene',
    args: { days: daysSchema },
    description:
      'Data consistency: Done tickets with an open PR, closed-without-merge, stories with no PR, '
      + 'missing segment boundaries, and the label/snapshot counts. Use before trusting a number.',
    days: true,
    path: (input) => digestPath('hygiene', input),
  },
];

/**
 * Build the tool definitions. `options`: `url`, `tenant`, `timeoutMs`,
 * `titles_csv` (a path), `fetch` (tests). Each definition is exactly what
 * `editor.add` takes, minus the namespace, which `index.js` sets once.
 */
export function catalog(options = {}) {
  const base = validateBase(options.url);
  const tenant = options.tenant === undefined || options.tenant === null || options.tenant === ''
    ? undefined
    : String(options.tenant);
  const timeoutMs = Number(options.timeoutMs) || DEFAULT_TIMEOUT_MS;
  const fetchImpl = options.fetch || fetch;
  const titles = options.titles !== undefined
    ? options.titles
    : (options.titles_csv ? createTitleSource({ path: options.titles_csv, fs: options.fs || fs }) : null);

  function digestTool(def) {
    const closed = objectSchema(def.args, def.required || []);
    return {
      name: def.name,
      description: `${def.description} ${envelopeHint}`,
      input: openForLoader(closed),
      options: { namespace: NAMESPACE.name, codemode: true },
      async execute(input, context) {
        try {
          const checked = validateArgs(input, closed, { tool: def.name, family: def.family });
          if (!checked.ok) {
            return { content: JSON.stringify(checked), metadata: { tool: def.name, ok: false } };
          }
          const args = checked.args;
          const path = def.path(args);
          const result = await getJson({
            base, path, tenant, timeoutMs, signal: context && context.signal, fetchImpl,
            // stop reading at the socket, not after `response.text()` has held
            // a megabyte; the display cap is still DIGEST_CAP below
            maxBytes: DIGEST_CAP * READ_SLACK,
          });
          if (!result.ok) {
            return {
              content: JSON.stringify(digestFailure(def.name, result)),
              metadata: {
                tool: def.name, ok: false, status: result.status,
                ...tenantMeta(result),
              },
            };
          }
          const key = def.name === 'ticket' || def.name === 'epic' ? args.key : undefined;
          const withTitles = attachTitles(result.json, titles, key);
          const fitted = fitRows(withTitles, DIGEST_CAP);
          if (fitted.over) {
            return {
              content: failure(def.name, `digest is ${fitted.bytes} bytes after trimming rows`, 'Ask for a narrower window or use /raw for this route.'),
              metadata: { tool: def.name, ok: false, bytes: fitted.bytes },
            };
          }
          return {
            content: JSON.stringify(fitted.payload),
            metadata: {
              tool: def.name, ok: true, status: result.status, bytes: fitted.bytes,
              ...tenantMeta(result),
            },
          };
        } catch (error) {
          return {
            content: failure(def.name, error && error.message ? error.message : error),
            metadata: { tool: def.name, ok: false },
          };
        }
      },
    };
  }

  const tools = DIGESTS.map(digestTool);

  const rawInput = objectSchema({
    path: {
      type: 'string',
      minLength: 1,
      maxLength: 512,
      description: 'An /api/… GET path, e.g. /api/epics?days=28. Query strings are kept.',
    },
  }, ['path']);

  tools.push({
    name: 'raw',
    description:
      'Escape hatch when no digest covers a question: GET one allowlisted read-only /api/… path '
      + `(max ${Math.round(RAW_CAP / 1024)} KB). The result is labelled raw: true and is not a digest: `
      + 'no answer, no caveats, possibly large. Prefer a digest.',
    input: openForLoader(rawInput),
    options: { namespace: NAMESPACE.name, codemode: true },
    async execute(input, context) {
      try {
        const checked = validateArgs(input, rawInput, { tool: 'raw' });
        if (!checked.ok) {
          return { content: JSON.stringify(checked), metadata: { tool: 'raw', ok: false } };
        }
        const wanted = rawPath(checked.args.path);
        if (!wanted) {
          return {
            content: failure('raw', `path ${JSON.stringify(checked.args.path)} is not an allowlisted GET /api/… path`,
              'Allowed: health, meta, events, objects, ticket, epic, epics, sprint, sprints, blocking, queues, '
              + 'delivery, aging, insights, verdict, pr-size, forecast, trend, annotations (GET), digest. '
              + 'Writes, eval, screenshot and simulate are never reachable.'),
            metadata: { tool: 'raw', ok: false },
          };
        }
        const result = await getJson({
          base, path: wanted, tenant, timeoutMs, signal: context && context.signal, fetchImpl,
          maxBytes: RAW_CAP * READ_SLACK,
        });
        if (!result.ok) {
          return {
            content: JSON.stringify(digestFailure('raw', result)),
            metadata: {
              tool: 'raw', ok: false, status: result.status,
              ...tenantMeta(result),
            },
          };
        }
        if (result.bytes > RAW_CAP) {
          return {
            content: failure('raw', `${result.bytes} bytes exceeds the ${RAW_CAP}-byte raw cap`,
              'Use a digest for this route, or add a window/repo filter to the path.'),
            metadata: { tool: 'raw', ok: false, bytes: result.bytes },
          };
        }
        return {
          content: JSON.stringify({
            ok: true, raw: true, path: wanted, ...(result.url ? { url: result.url } : {}),
            ...(tenant ? { tenant } : {}),
            ...tenantMeta(result),
            status: result.status, bytes: result.bytes,
            body: result.json === null ? result.text : result.json,
          }),
          metadata: {
            tool: 'raw', ok: true, status: result.status, bytes: result.bytes,
            ...tenantMeta(result),
          },
        };
      } catch (error) {
        return {
          content: failure('raw', error && error.message ? error.message : error),
          metadata: { tool: 'raw', ok: false },
        };
      }
    },
  });

  const protocol = createProtocolTools({
    base,
    tenant,
    timeoutMs,
    fetchImpl,
    titles,
    documentVersion: options.document_version,
  });
  tools.push(...protocol.tools);

  // The fourteenth tool (prd/98 Part B): its own argument validation, path and
  // budget-aware title pass, since it is a digest of blockers and people rather
  // than of `rows`.
  tools.push(whatNextTool({ base, tenant, timeoutMs, fetchImpl, titles }));

  return { namespace: NAMESPACE, tools };
}

export { byteLength, digestPath, rawPath as normalizeRawPath };
