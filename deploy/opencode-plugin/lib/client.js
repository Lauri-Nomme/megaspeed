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
/**
 * The most of one body the plugin will read off the wire before hanging up.
 *
 * The display caps above are what *enters context*; this is the hard ceiling on
 * what is allocated at all. It sits a few times above the display cap on purpose:
 * a payload that is over its cap but still trimmable (`fitRows`) must be read in
 * full and trimmed, while a server that answers with a megabyte is stopped at
 * the socket instead of after `await response.text()` has already buffered it.
 */
export const READ_SLACK = 4;
export const MAX_BODY_BYTES = 256 * 1024;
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
 * How long the server asked the caller to wait, in ms.
 *
 * `POST /api/query` answers a `429 busy` with `retry_after_ms` in the body and a
 * `Retry-After` header; both used to be dropped on the floor, so the one
 * transient status on the whole surface read like a missing store.
 */
export function retryAfterMs(json, headers) {
  const body = json && typeof json === 'object' ? json : null;
  // `Number(null)` and `Number('')` are 0, so an absent body hint read as
  // "retry immediately" and shadowed the header: a 429 whose body carried no
  // wait told the model to come back in 0 ms while `Retry-After: 1` sat in the
  // headers. Only a number, or a non-empty numeric string, is the server
  // speaking.
  const raw = body ? body.retry_after_ms : undefined;
  const fromBody = typeof raw === 'number' ? raw
    : typeof raw === 'string' && raw.trim() !== '' ? Number(raw) : NaN;
  if (Number.isFinite(fromBody) && fromBody >= 0) return Math.round(fromBody);
  const header = headers && typeof headers.get === 'function'
    ? headers.get('retry-after')
    : null;
  if (header === null || header === undefined || header === '') return null;
  const seconds = Number(header);
  if (Number.isFinite(seconds) && seconds >= 0) return Math.round(seconds * 1000);
  // Retry-After may be an HTTP date, and every RFC 7231 form carries a weekday
  // and a month name. A header `Number` refused is not thereby a date:
  // `Date.parse('-5')` is a date in 2001 and `Date.parse('12345')` a year, so a
  // malformed header came back as "the wait has already elapsed" — the same
  // plausible wrong value as "retry now".
  if (!/[A-Za-z]/.test(String(header))) return null;
  const at = Date.parse(String(header));
  if (Number.isFinite(at)) return Math.max(0, at - Date.now());
  return null;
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
 * Read a response body, stopping as soon as it passes ``maxBytes``.
 *
 * Returns ``{text, bytes}`` or ``{overflow: true, bytes}``. The overflow path
 * cancels the stream: the rest of the body is never buffered, and the server
 * sees the connection close. A `fetchImpl` without a stream (a test double)
 * falls back to `text()`; the bound is then checked after the read, which is the
 * only thing a body-less double allows.
 */
async function readBounded(response, maxBytes) {
  const cap = Number(maxBytes) > 0 ? Math.floor(Number(maxBytes)) : MAX_BODY_BYTES;
  const body = response.body;
  if (!body || typeof body.getReader !== 'function') {
    const text = await response.text();
    const bytes = byteLength(text);
    return bytes > cap ? { overflow: true, bytes, cap } : { text, bytes, cap };
  }
  const reader = body.getReader();
  const decoder = new TextDecoder();
  let text = '';
  let bytes = 0;
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      bytes += value ? value.byteLength : 0;
      if (bytes > cap) {
        try { await reader.cancel(); } catch { /* already closed */ }
        return { overflow: true, bytes, cap };
      }
      if (value) text += decoder.decode(value, { stream: true });
    }
  } finally {
    try { reader.releaseLock(); } catch { /* released by cancel */ }
  }
  text += decoder.decode();
  return { text, bytes, cap };
}

/**
 * One request, bounded by `timeoutMs` and by the caller's abort signal, shared
 * by the digest GETs and the query protocol.
 *
 * `redirect: 'manual'` matters: a same-origin path that answers 30x must not
 * become a request somewhere else, and the refusal must be able to say what the
 * redirect pointed at. The body is read through `readBounded`, so `maxBytes`
 * bounds what is allocated, not only what is shown. Post bodies are JSON by
 * contract; the content-type is what the server's same-origin check reads.
 */
async function requestJson({
  base, path, tenant, method = 'GET', body, timeoutMs = DEFAULT_TIMEOUT_MS, signal,
  fetchImpl = fetch, maxBytes = MAX_BODY_BYTES,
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
      // `manual`, not `error`: a refused redirect is a fact the model can act on
      // ("the url points at a proxy"), while `error` collapses it into the
      // anonymous "fetch failed" that reads as a dead server. Nothing is
      // followed either way.
      redirect: 'manual',
      signal: controller.signal,
    });
    // A browser hides a manual redirect behind an opaque response; Node hands
    // back the 3xx itself. Both are the same fact and the same refusal.
    const status = Number(response.status) || 0;
    // A 304 is not a redirect. It carries no body and no target; it says that a
    // cache answered a conditional request, and this client sends no validator.
    // Reading it as a 3xx made the tool answer "the url points at a proxy or the
    // wrong scheme/port" — a confident diagnosis of a fault that did not happen.
    if (status === 304) {
      return {
        ok: false,
        status,
        bytes: 0,
        redirected: false,
        notModified: true,
        text: '',
        json: null,
        timedOut: false,
        tenantOverride,
        url: `${url.pathname}${url.search}`,
        error: 'the server answered 304 Not Modified and sent no body',
        hint: 'Nothing was fetched: this client sends no cache validator, so a proxy or a cache '
          + 'answered instead of the server. Check the url and any cache in front of it rather '
          + 'than retrying the call.',
      };
    }
    const redirected = response.type === 'opaqueredirect'
      || (status >= 300 && status < 400);
    if (redirected) {
      const location = response.headers && response.headers.get
        ? response.headers.get('location')
        : null;
      return {
        ok: false,
        status,
        bytes: 0,
        redirected: true,
        location: location || null,
        text: '',
        json: null,
        timedOut: false,
        tenantOverride,
        url: `${url.pathname}${url.search}`,
        error: location
          ? `the server redirected to ${location}`
          : 'the server redirected and its target is not visible from here',
      };
    }
    const read = await readBounded(response, maxBytes);
    if (read.overflow) {
      return {
        ok: false,
        status,
        bytes: read.bytes,
        overCap: true,
        cap: read.cap,
        text: '',
        json: null,
        timedOut,
        tenantOverride,
        url: `${url.pathname}${url.search}`,
        error: `the response exceeded the ${Math.round(read.cap / 1024)} KB the plugin reads`,
        hint: 'The server sent far more than a digest holds; ask for a narrower window, or '
          + 'check that the configured url is the megaspeed API and not a proxy page.',
      };
    }
    const text = read.text;
    let json = null;
    let parseError = null;
    try {
      json = JSON.parse(text);
    } catch {
      // An empty body is its own fact: a 204 (or a 200 with nothing in it) did
      // not answer with malformed JSON, it answered with nothing, and the two
      // send an operator to different places.
      parseError = text.trim() === ''
        ? `the server answered HTTP ${status} with no body`
        : 'response is not JSON';
    }
    return {
      ok: response.ok && !parseError,
      status,
      bytes: byteLength(text),
      text,
      json,
      timedOut,
      tenantOverride,
      retryAfterMs: retryAfterMs(json, response.headers),
      url: `${url.pathname}${url.search}`,
      error: parseError || (response.ok ? null : `HTTP ${status}`),
    };
  } catch (error) {
    const message = timedOut
      ? `timed out after ${Number(timeoutMs) || DEFAULT_TIMEOUT_MS} ms`
      : String(error && error.message ? error.message : error);
    return {
      ok: false,
      status: 0,
      bytes: 0,
      text: '',
      json: null,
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
 *
 * A *transport* failure has no such sentence, and a generic one lies about the
 * cause: a refused redirect is not a dead server and a `429 busy` is not a
 * missing store. Each status gets its own advice, and `retry_after_ms` — the
 * wait the server asked for — travels with it when the server sent one.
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
  if (!parts.length) parts.push(failureHint(result, body));
  const out = { error, hint: parts.join(' ') };
  const wait = result ? Number(result.retryAfterMs) : NaN;
  if (Number.isFinite(wait) && wait >= 0) out.retry_after_ms = Math.round(wait);
  return out;
}

/** Advice for a failure the server did not explain, keyed on what actually happened. */
function failureHint(result, body) {
  const status = result && typeof result.status === 'number' ? result.status : 0;
  // the transport already knows why (timeout, refused tenant, bad origin): its
  // sentence is more specific than any status-based guess
  if (result && typeof result.hint === 'string' && result.hint.trim()) {
    return result.hint.trim();
  }
  if (result && result.redirected) {
    return 'megaspeed answers its own API directly, so a redirect means the configured url points '
      + 'at a proxy or the wrong scheme/port. The redirect is never followed, so nothing was '
      + 'fetched from its target — fix the url rather than retrying this call.';
  }
  // the server's own transient status: say it is transient, and for how long
  const code = body && typeof body.code === 'string' ? body.code : '';
  if (status === 429 || code === 'busy') {
    const wait = result ? Number(result.retryAfterMs) : NaN;
    const when = Number.isFinite(wait) && wait >= 0 ? ` in about ${Math.round(wait)} ms` : ' shortly';
    return `Another query is already running (the server runs two at a time). Retry the same call${when}; `
      + 'this is not a tenant or store problem.';
  }
  if (status === 401 || status === 403) {
    return 'The server refused the request before answering; call through this plugin, not by hand.';
  }
  if (status >= 500) {
    return `The server failed while building this answer (${status}). Retry once; if it repeats, the `
      + 'store or the window is the problem, and the operator should look at the server log.';
  }
  if (status === 400) {
    return 'The server rejected the arguments; the error above is its reason.';
  }
  if (status === 404) {
    return 'The store does not hold that object; check the key or window.';
  }
  if (status === 0) {
    return 'No response arrived: is the megaspeed server running on the configured url?';
  }
  return `The server answered ${status}; the digest may be unavailable for this tenant.`;
}
