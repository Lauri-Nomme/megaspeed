/* The `what_next` morning brief (prd/98 Part B, prd/95 tool surface).
 *
 * One call answers "what should each person look at next to unblock the team?"
 * The server builds the deterministic brief — blockers ranked by a fixed score,
 * one next action per human — and this module only:
 *
 *   - forwards `days`, `blockers` and `include_idle` verbatim, resolving each
 *     one to its documented default only when it is omitted (28 / 3 / false);
 *   - adds the configured tenant (the same boundary every tool uses);
 *   - attaches the operator's titles where keys appear, labelled `user-file`;
 *   - keeps the whole response at or under 4 KB by **omitting titles**, never
 *     by dropping a blocker, a person or a number.
 *
 * The brief is already close to the budget, so the title pass is greedy and
 * reversible: each object's titles are measured after they are attached and
 * rolled back (and counted in `titles.omitted`) when they do not fit. No
 * server-side trim is repeated here; if the payload alone is over 4 KB the tool
 * says so instead of trimming a blocker.
 */

import { DIGEST_CAP, byteLength, getJson } from './client.js';
import { annotateObject, failurePayload, titleState } from './query.js';

/** prd/98 §B2: the documented defaults and bounds. */
export const WHAT_NEXT_DEFAULTS = Object.freeze({ days: 28, blockers: 3, include_idle: false });
export const WHAT_NEXT_LIMITS = Object.freeze({
  daysMin: 1, daysMax: 3650, blockersMin: 1, blockersMax: 10,
});

const WHAT_NEXT_PATH = '/api/digest/what-next';
const ARG_NAMES = ['days', 'blockers', 'include_idle'];
const VALID_ARGS = ['days 1–3650', 'blockers 1–10', 'include_idle true|false'];

export const WHAT_NEXT_SCHEMA = {
  type: 'object',
  properties: {
    days: {
      type: 'integer',
      minimum: WHAT_NEXT_LIMITS.daysMin,
      maximum: WHAT_NEXT_LIMITS.daysMax,
      description: 'The brief’s stated window in days (1–3650); omitted, 28. Sets the window label '
        + 'and the historical age frame; the ranks themselves are the current snapshot.',
    },
    blockers: {
      type: 'integer',
      minimum: WHAT_NEXT_LIMITS.blockersMin,
      maximum: WHAT_NEXT_LIMITS.blockersMax,
      description: 'How many team blockers to return (1–10); omitted, 3. Nothing assumes three: '
        + '1 is a valid stand-up brief and 10 is the full list (`blocker_total` says how many fired).',
    },
    include_idle: {
      type: 'boolean',
      description: 'List people with no current debt instead of only counting them; omitted, false.',
    },
  },
  additionalProperties: false,
};

export const WHAT_NEXT_DESCRIPTION =
  'The deterministic morning brief: team blockers ranked by a fixed, documented score (parameterised '
  + '— `blockers` defaults to 3 and accepts 1–10) and each person’s next action. Call it for "what '
  + 'should we do next" or "who is blocking whom". Results are key-shaped: PRs, tickets and a `why` '
  + 'that quotes only the numbers the item carries; titles are attached from the operator’s file when '
  + 'configured, and the brief is never shortened to make room for one. `days` defaults to 28 (1–3650) '
  + 'and sets the stated window; `include_idle` lists people with no debt instead of only counting them.';

/**
 * The GET path, with every documented default resolved only when its argument
 * is omitted. `tenant` is appended by the shared client, so a configured tenant
 * replaces any other one.
 */
export function whatNextPath(args = {}) {
  const days = args.days === undefined ? WHAT_NEXT_DEFAULTS.days : args.days;
  const blockers = args.blockers === undefined ? WHAT_NEXT_DEFAULTS.blockers : args.blockers;
  const includeIdle = args.include_idle === undefined
    ? WHAT_NEXT_DEFAULTS.include_idle
    : args.include_idle;
  const query = new URLSearchParams({
    days: String(days),
    blockers: String(blockers),
    include_idle: includeIdle ? 'true' : 'false',
  });
  return `${WHAT_NEXT_PATH}?${query.toString()}`;
}

/**
 * The closed argument check. The loader schema already carries the bounds, but
 * a direct call (a test, or a loader that strips `minimum`/`maximum`) reaches
 * `execute`; this rejects the same values before the network, with a readable
 * reason and the valid ranges.
 */
export function validateWhatNextArgs(input) {
  const args = input === undefined || input === null ? {} : input;
  if (typeof args !== 'object' || Array.isArray(args)) {
    return {
      ok: false,
      code: 'invalid_arguments',
      error: 'arguments must be an object with days, blockers and/or include_idle',
      valid: VALID_ARGS,
    };
  }
  const unknown = Object.keys(args).filter((key) => !ARG_NAMES.includes(key));
  if (unknown.length) {
    return {
      ok: false,
      code: 'invalid_arguments',
      path: unknown[0],
      error: `unknown argument ${JSON.stringify(unknown[0])}`,
      valid: VALID_ARGS,
    };
  }
  const days = args.days === undefined ? WHAT_NEXT_DEFAULTS.days : args.days;
  if (!Number.isInteger(days)
    || days < WHAT_NEXT_LIMITS.daysMin || days > WHAT_NEXT_LIMITS.daysMax) {
    return {
      ok: false,
      code: 'invalid_arguments',
      path: 'days',
      error: `days must be an integer between ${WHAT_NEXT_LIMITS.daysMin} and ${WHAT_NEXT_LIMITS.daysMax}`,
      valid: VALID_ARGS,
    };
  }
  const blockers = args.blockers === undefined ? WHAT_NEXT_DEFAULTS.blockers : args.blockers;
  if (!Number.isInteger(blockers)
    || blockers < WHAT_NEXT_LIMITS.blockersMin || blockers > WHAT_NEXT_LIMITS.blockersMax) {
    return {
      ok: false,
      code: 'invalid_arguments',
      path: 'blockers',
      error: `blockers must be an integer between ${WHAT_NEXT_LIMITS.blockersMin} and ${WHAT_NEXT_LIMITS.blockersMax}`,
      valid: VALID_ARGS,
    };
  }
  const includeIdle = args.include_idle === undefined
    ? WHAT_NEXT_DEFAULTS.include_idle
    : args.include_idle;
  if (typeof includeIdle !== 'boolean') {
    return {
      ok: false,
      code: 'invalid_arguments',
      path: 'include_idle',
      error: 'include_idle must be true or false',
      valid: VALID_ARGS,
    };
  }
  return { ok: true, args: { days, blockers, include_idle: includeIdle } };
}

/* ------------------------------------------------------------------- titles */

/** Every object in the brief that may carry a key: any `key`/`ticket`/`epic`. */
function titleTargets(payload) {
  const targets = [];
  const seen = new Set();
  const add = (value) => {
    if (!value || typeof value !== 'object' || Array.isArray(value) || seen.has(value)) return;
    seen.add(value);
    targets.push(value);
  };
  add(payload);
  for (const blocker of Array.isArray(payload.blockers) ? payload.blockers : []) add(blocker);
  for (const person of Array.isArray(payload.people) ? payload.people : []) {
    add(person);
    if (person && typeof person === 'object') {
      add(person.next);
      for (const alternate of Array.isArray(person.alternates) ? person.alternates : []) {
        add(alternate);
      }
      for (const authored of Array.isArray(person.authored) ? person.authored : []) {
        add(authored);
      }
    }
  }
  return targets;
}

/** The `titles` block: status metadata only, never a second source label. */
function titlesBlock(state, attached, omitted, compact = false) {
  if (!state.available) {
    const out = { available: false, reason: state.reason, attached, omitted };
    return out;
  }
  const out = compact
    ? { source: 'user-file', available: true, attached, omitted }
    : {
      source: 'user-file',
      available: true,
      rows: state.rows,
      skipped: state.skipped,
      duplicates: state.duplicates,
      file_age_h: state.file_age_h,
      attached,
      omitted,
    };
  if (state.warning) out.warning = state.warning;
  return out;
}

function clone(value) {
  return value === undefined ? undefined : JSON.parse(JSON.stringify(value));
}

/**
 * Attach titles while the response fits, and report what fitted.
 *
 * The payload is never mutated by the server's trim rules: no blocker, person
 * or number is dropped here. A title bundle that does not fit is removed and
 * counted in `omitted`, so `attached + omitted` is exactly the number of titles
 * the file offered for this brief's keys.
 */
export function assembleWhatNext(payload, { source, tenant, cap = DIGEST_CAP } = {}) {
  const body = clone(payload && typeof payload === 'object' ? payload : {});
  const state = titleState(source, tenant);
  const canAttach = state.available && !state.blocked;
  let attached = 0;
  let omitted = 0;
  let compact = !state.available;
  let inContent = true;

  const refresh = () => {
    if (inContent) body.titles = titlesBlock(state, attached, omitted, compact);
    else delete body.titles;
  };
  const fits = () => {
    refresh();
    return byteLength(JSON.stringify(body)) <= cap;
  };

  refresh();
  if (!fits()) {
    compact = true;
    if (!fits()) {
      inContent = false;
      refresh();
    }
  }

  const applied = [];
  if (canAttach && inContent) {
    for (const target of titleTargets(body)) {
      if (!inContent) break;
      const beforeAttached = attached;
      const beforeOmitted = omitted;
      const entry = annotateObject(target, source);
      if (!entry) continue;
      attached += entry.count;
      omitted += entry.omitted;
      if (fits()) {
        applied.push(entry);
        continue;
      }
      // The titles do not fit: undo this object's fields and count them as
      // omitted. Blocker keys and numbers are untouched.
      for (const field of entry.fields) delete target[field];
      attached = beforeAttached;
      omitted = beforeOmitted + entry.count + entry.omitted;
      if (!fits() && !compact) {
        compact = true;
        if (fits()) continue;
      }
      if (!fits()) {
        // Even the status metadata no longer fits (only possible when a digit
        // grew): give up the titles block for the content, keep the counts in
        // metadata, and leave no unreported title on an object.
        for (const done of applied.reverse()) {
          for (const field of done.fields) delete done.holder[field];
        }
        applied.length = 0;
        omitted = beforeOmitted + entry.count + entry.omitted + attached;
        attached = 0;
        inContent = false;
        refresh();
      }
    }
  }

  refresh();
  const bytes = byteLength(JSON.stringify(body));
  return {
    payload: body,
    bytes,
    attached,
    omitted,
    in_content: inContent,
    titles: titlesBlock(state, attached, omitted, compact),
    over: bytes > cap,
  };
}

/** Server failures keep the server's own sentence; the hint is brief-specific. */
function readableFailure(result) {
  const out = failurePayload('what_next', result);
  const body = result && result.json && typeof result.json === 'object' ? result.json : {};
  const serverHint = typeof body.hint === 'string' && body.hint.trim();
  if (!serverHint && (result && (result.status === 400 || result.status === 422))) {
    out.hint = 'The server rejected the brief’s arguments: days is 1–3650, blockers 1–10, '
      + 'include_idle true or false.';
  }
  return out;
}

/**
 * The tool definition. `options`: `base`, `tenant`, `timeoutMs`, `fetchImpl`,
 * `titles` (a title source or `null`).
 */
export function whatNextTool({
  base, tenant, timeoutMs, fetchImpl, titles = null,
} = {}) {
  return {
    name: 'what_next',
    description: WHAT_NEXT_DESCRIPTION,
    input: WHAT_NEXT_SCHEMA,
    options: { namespace: 'megaspeed', codemode: true },
    async execute(input, context) {
      try {
        const checked = validateWhatNextArgs(input);
        if (!checked.ok) {
          return {
            content: JSON.stringify({
              ...checked,
              hint: 'The schema is closed: days 1–3650, blockers 1–10, include_idle true|false; '
                + 'no other keys are accepted.',
            }),
            metadata: { tool: 'what_next', ok: false },
          };
        }
        const result = await getJson({
          base,
          path: whatNextPath(checked.args),
          tenant,
          timeoutMs,
          signal: context && context.signal,
          fetchImpl,
        });
        if (!result.ok) {
          return {
            content: JSON.stringify(readableFailure(result)),
            metadata: {
              tool: 'what_next', ok: false, status: result.status,
              ...(result.tenantOverride === null || result.tenantOverride === undefined
                ? {} : { tenant_override: result.tenantOverride }),
            },
          };
        }
        if (!result.json || typeof result.json !== 'object' || Array.isArray(result.json)) {
          return {
            content: JSON.stringify({
              ok: false,
              tool: 'what_next',
              code: 'bad_response',
              error: 'the what_next response is not a JSON object',
              hint: 'The server may be an older build that has no /api/digest/what-next route.',
            }),
            metadata: { tool: 'what_next', ok: false, status: result.status },
          };
        }
        if (result.json.ok === false) {
          return {
            content: JSON.stringify(readableFailure(result)),
            metadata: { tool: 'what_next', ok: false, status: result.status },
          };
        }
        const assembled = assembleWhatNext(result.json, { source: titles, tenant });
        if (assembled.over) {
          return {
            content: JSON.stringify({
              ok: false,
              tool: 'what_next',
              code: 'budget',
              error: `the brief is ${assembled.bytes} bytes before any title, over the ${DIGEST_CAP}-byte budget`,
              hint: 'Ask for fewer blockers; the plugin never drops a blocker or a number to fit.',
            }),
            metadata: { tool: 'what_next', ok: false, bytes: assembled.bytes },
          };
        }
        return {
          content: JSON.stringify(assembled.payload),
          metadata: {
            tool: 'what_next',
            ok: true,
            status: result.status,
            bytes: assembled.bytes,
            titles_attached: assembled.attached,
            titles_omitted: assembled.omitted,
            ...(result.tenantOverride === null || result.tenantOverride === undefined
              ? {} : { tenant_override: result.tenantOverride }),
          },
        };
      } catch (error) {
        return {
          content: JSON.stringify({
            ok: false,
            tool: 'what_next',
            code: 'internal',
            error: String(error && error.message ? error.message : error),
            hint: 'The plugin failed before the server answered; check the plugin’s `url` option.',
          }),
          metadata: { tool: 'what_next', ok: false },
        };
      }
    },
  };
}
