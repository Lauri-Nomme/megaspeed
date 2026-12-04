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
 * Nothing here writes, and nothing reads the store: GET only, loopback by
 * default, same-origin paths only.
 */

export const DEFAULT_BASE = 'http://127.0.0.1:8766';
export const DIGEST_CAP = 4096;
export const RAW_CAP = 64 * 1024;
export const DEFAULT_TIMEOUT_MS = 5000;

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
    : name === 'epic' || name === 'ticket'
      ? `/api/digest/${name}/${encodeURIComponent(String(key || '').toUpperCase())}`
      : `/api/digest/${name}`;
  if (days === undefined || days === null) return path;
  return `${path}?days=${encodeURIComponent(String(days))}`;
}

/**
 * One GET, bounded by `timeoutMs` and by the caller's abort signal.
 *
 * `redirect: 'error'` matters: a same-origin path that answers 30x must not
 * become a request somewhere else. The response is read as text first so a
 * non-JSON body (an HTML error page from a proxy) is reported as such instead
 * of throwing inside `JSON.parse`.
 */
export async function getJson({
  base, path, tenant, timeoutMs = DEFAULT_TIMEOUT_MS, signal, fetchImpl = fetch,
} = {}) {
  let url;
  try {
    url = new URL(path, base.endsWith('/') ? base : `${base}/`);
  } catch {
    return { ok: false, status: 0, bytes: 0, error: `invalid path ${JSON.stringify(path)}` };
  }
  if (url.origin !== new URL(base).origin) {
    return { ok: false, status: 0, bytes: 0, error: 'path must stay on the megaspeed origin' };
  }
  if (tenant && !url.searchParams.has('tenant')) url.searchParams.set('tenant', tenant);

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
    const response = await fetchImpl(url, {
      method: 'GET',
      headers: { accept: 'application/json' },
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
      error: parseError || (response.ok ? null : `HTTP ${response.status}`),
    };
  } catch (error) {
    const message = timedOut
      ? `timed out after ${Number(timeoutMs) || DEFAULT_TIMEOUT_MS} ms`
      : String(error && error.message ? error.message : error);
    return { ok: false, status: 0, bytes: 0, error: message };
  } finally {
    clearTimeout(timer);
    if (signal) signal.removeEventListener('abort', relayAbort);
  }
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
