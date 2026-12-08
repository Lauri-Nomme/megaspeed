/* The megaspeed HTTP edge for the agent tool (prd/95).
 *
 * Two rules shape this module:
 *
 *   - **the plugin is a proxy, not an analyst.** It reads a `/api/digest/…`
 *     envelope and hands it on; every number was computed by the server from the
 *     same bundle the dashboard reads, so a tool answer and a screen cannot
 *     disagree.
 *   - **a tool never throws.** A stopped server, a slow store or a non-200 is a
 *     result the model can read (`{ok:false, error, hint}`), not a failed turn.
 *
 * Nothing here writes, and nothing reads the store: GET for digests and the
 * catalog, POST only as the idempotent query transport, loopback by default,
 * same-origin paths only.
 */

export const DEFAULT_BASE = 'http://127.0.0.1:8766';
export const DIGEST_CAP = 16 * 1024;
export const RAW_CAP = 64 * 1024;
/* 15 s, not 5: the first call for a new window runs the analysis layer, and
 * the server's own cold timings are 4.8 s at days=400, 5.6 s at 500 and 7.0 s
 * at 700 (QA round 2, M-1). A 5 s budget cut off a call that was about to
 * answer. Warm calls are sub-second, so this costs nothing in the common case. */
export const DEFAULT_TIMEOUT_MS = 15000;

/** Bytes, not UTF-16 units: the budget in prd/95 is a byte budget. */
export function byteLength(text) {
  return new TextEncoder().encode(String(text === undefined || text === null ? '' : text)).length;
}

/**
 * The base URL this plugin may call. It must be http(s), must not carry
 * credentials, and keeps its path prefix (a reverse proxy may mount the API
 * below `/`). A bad value is the operator's configuration error, so it throws
 * once at setup — a tool call never sees it.
 */
export function validateBase(value) {
  let url;
  try {
    url = new URL(String(value || DEFAULT_BASE));
  } catch {
    throw new Error(`megaspeed url ${JSON.stringify(value)} is not a URL`);
  }
  if (url.protocol !== 'http:' && url.protocol !== 'https:') {
    throw new Error(`megaspeed url must be http(s), got ${url.protocol}`);
  }
  if (url.username || url.password) {
    throw new Error('megaspeed url must not carry credentials');
  }
  return `${url.origin}${url.pathname.replace(/\/+$/, '')}`;
}

/** `days` is the only query knob a digest takes besides `tenant`. */
export function digestPath(name, { days, id, key } = {}) {
  const path = name === 'sprint'
    ? `/api/digest/sprint/${encodeURIComponent(id || 'active')}`
    // prd/102 §6: a pseudonym is mixed-case data — its own branch, never
    // upper-cased like the key-addressed digests below.
    : name === 'person'
      ? `/api/digest/person/${encodeURIComponent(String(key || ''))}`
      : name === 'epic' || name === 'ticket'
        ? `/api/digest/${name}/${encodeURIComponent(String(key || '').toUpperCase())}`
        : `/api/digest/${name}`;
  if (days === undefined || days === null) return path;
  return `${path}?days=${encodeURIComponent(String(days))}`;
}

/**
 * Resolve a same-origin URL and enforce the tenant boundary shared by GET and
 * POST. The configured tenant replaces any `tenant` on the URL (the
 * replacement is reported as `tenantOverride`); with no tenant configured an
 * explicit `tenant` is refused before the network, so a path cannot choose
 * another store.
 */
function resolveUrl(base, path, tenant) {
  let url;
  try {
    url = new URL(path, base.endsWith('/') ? base : `${base}/`);
  } catch {
    return { error: `invalid path ${JSON.stringify(path)}` };
  }
  if (url.origin !== new URL(base).origin) {
    return { error: 'path must stay on the megaspeed origin' };
  }
  const askedTenant = url.searchParams.get('tenant');
  let tenantOverride = null;
  if (tenant) {
    if (askedTenant !== null && askedTenant !== tenant) tenantOverride = askedTenant;
    url.searchParams.set('tenant', tenant);
  } else if (askedTenant !== null) {
    return {
      error: `refusing tenant=${JSON.stringify(askedTenant)}: no tenant is configured for this plugin`,
      hint: 'The configured tenant is the boundary. Remove the tenant query, or set the `tenant` '
        + 'plugin option if that store is the one you mean.',
      refused: 'tenant',
    };
  }
  return { url, tenantOverride };
}

/**
 * One request, bounded by `timeoutMs` and by the caller's abort signal, shared
 * by the digest GETs and the query protocol.
 *
 * `redirect: 'error'` matters: a same-origin path that answers 30x must not
 * become a request somewhere else. The response is read as text first so a
 * non-JSON body (an HTML error page from a proxy) is reported as such instead
 * of throwing inside `JSON.parse`. Post bodies are JSON by contract; the
 * content-type is what the server's same-origin check reads.
 */
async function requestJson({
  base, path, tenant, method = 'GET', body, timeoutMs = DEFAULT_TIMEOUT_MS, signal, fetchImpl = fetch,
} = {}) {
  const resolved = resolveUrl(base, path, tenant);
  if (!resolved.url) {
    return { ok: false, status: 0, bytes: 0, error: resolved.error, hint: resolved.hint, refused: resolved.refused };
  }
  const { url, tenantOverride } = resolved;

  const controller = new AbortController();
  let timedOut = false;
  const timer = setTimeout(() => {
    timedOut = true;
    controller.abort(new Error('timeout'));
  }, Math.max(1, Number(timeoutMs) || DEFAULT_TIMEOUT_MS));
  const relayAbort = () => controller.abort(signal.reason);
  if (signal) {
    if (signal.aborted) relayAbort();
    else signal.addEventListener('abort', relayAbort, { once: true });
  }

  try {
    const headers = { accept: 'application/json' };
    if (method === 'POST') headers['content-type'] = 'application/json';
    const response = await fetchImpl(url, {
      method,
      headers,
      body: method === 'POST' ? JSON.stringify(body === undefined ? {} : body) : undefined,
      redirect: 'error',
      signal: controller.signal,
    });
    const text = await response.text();
    let json = null;
    let parseError = null;
    try {
      json = JSON.parse(text);
    } catch {
      parseError = 'response is not JSON';
    }
    return {
      ok: response.ok && !parseError,
      status: response.status,
      bytes: byteLength(text),
      text,
      json,
      timedOut,
      tenantOverride,
      url: `${url.pathname}${url.search}`,
      error: parseError || (response.ok ? null : `HTTP ${response.status}`),
    };
  } catch (error) {
    const message = timedOut
      ? `timed out after ${Number(timeoutMs) || DEFAULT_TIMEOUT_MS} ms`
      : String(error && error.message ? error.message : error);
    return {
      ok: false,
      status: 0,
      bytes: 0,
      error: message,
      timedOut,
      // A timeout is not a dead server: the wide/cold window is the cost.
      hint: timedOut
        ? 'The server is still working on this window (the first call runs the analysis); retry the same call.'
        : undefined,
      tenantOverride,
    };
  } finally {
    clearTimeout(timer);
    if (signal) signal.removeEventListener('abort', relayAbort);
  }
}

/** One GET (digests, raw, the query catalog). */
export async function getJson(options = {}) {
  return requestJson({ ...options, method: 'GET' });
}

/** One POST of a JSON document (`POST /api/query`). */
export async function postJson(options = {}) {
  return requestJson({ ...options, method: 'POST' });
}

/**
 * Trim a digest to its byte budget by dropping **tail rows only**.
 *
 * The answer, the kpis and the label counts are never trimmed — a digest that
 * silently loses its number is worse than one that says how many rows it left
 * out (`rows_dropped`, `truncated`). `rows_total` stays the honest total.
 */
export function fitRows(payload, cap = DIGEST_CAP) {
  const out = { ...payload };
  if (Array.isArray(payload && payload.rows)) out.rows = payload.rows.slice();
  let dropped = 0;
  if (Array.isArray(out.rows)) {
    while (byteLength(JSON.stringify(out)) > cap && out.rows.length) {
      out.rows.pop();
      dropped += 1;
    }
    if (dropped) {
      out.rows_dropped = dropped;
      out.truncated = true;
      while (byteLength(JSON.stringify(out)) > cap && out.rows.length) {
        out.rows.pop();
        out.rows_dropped += 1;
      }
    }
  }
  return { payload: out, bytes: byteLength(JSON.stringify(out)), dropped, over: byteLength(JSON.stringify(out)) > cap };
}

/** The answer a model reads when the call could not be made. */
export function failure(tool, error, hint) {
  return JSON.stringify({
    ok: false,
    tool,
    error: String(error || 'unknown error'),
    hint: hint || 'The megaspeed server may be down or the store locked; ask the operator to start it.',
  });
}

/**
 * The server's own explanation of a non-200, if it sent one.
 *
 * megaspeed answers failures with `{ok:false, error, valid?, hint?, detail?}`
 * (`unknown sprint S999`, `sprint S400 matches 2 sprints`). Replacing that with
 * "HTTP 404" throws away the only sentence that can tell a model what to do
 * next, so it is kept and paired with `valid`/`hint`.
 */
export function serverFailure(result) {
  const body = result && result.json && typeof result.json === 'object' ? result.json : null;
  const messages = body ? [body.error, body.detail, body.reason] : [];
  const message = messages.find((value) => typeof value === 'string' && value.trim());
  const status = result && result.status ? `HTTP ${result.status}` : '';
  const fallback = result && result.error ? String(result.error) : (status || 'unknown error');
  const error = message ? `${message.trim()}${status ? ` (${status})` : ''}` : fallback;

  const parts = [];
  if (body && Array.isArray(body.valid) && body.valid.length) {
    parts.push(`valid: ${body.valid.map((value) => String(value)).join(' ')}`);
  }
  if (body && typeof body.hint === 'string' && body.hint.trim()) parts.push(body.hint.trim());
  if (!parts.length) {
    const status = result && result.status;
    parts.push(result && result.hint ? String(result.hint) : (
      status === 0
        ? 'Is the megaspeed server running on the configured url?'
        : status === 400
          ? 'The server rejected the arguments; the error above is its reason.'
          : status === 404
            ? 'The store does not hold that object; check the key or window.'
            : `The server answered ${status}; the digest may be unavailable for this tenant.`
    ));
  }
  return { error, hint: parts.join(' ') };
}
