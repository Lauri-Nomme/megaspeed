/* Ticket titles, resolved in the browser (prd/80). **Pure: no DOM, no network.**
 *
 * A title is ticket *content*, so it never comes from megaspeed. It travels
 * Jira → the operator's browser → the screen. This module is the vocabulary
 * every transport shares:
 *
 *   - the two fields that may be requested at all (`TITLE_FIELDS`),
 *   - the three shapes Jira actually emits (CSV export, REST JSON, the
 *     bookmarklet payload) reduced to one import row `{key, summary, type}`,
 *   - the closed `type` vocabulary and its 14 px Jira glyph,
 *   - the cache's age/coverage arithmetic,
 *   - the `postMessage` shape check.
 *
 * >>> No user field is ever requested or stored. <<<
 * `assignee`, `reporter`, `creator` and every other user-valued field are
 * forbidden: a real name printed beside a store pseudonym is exactly the
 * `LaNo → person` map the pseudonymisation exists to prevent (prd/02). The
 * allowlist below is not a default; it is the whole list.
 *
 * `app/test/prd80-titles.test.mjs` asserts the allowlist, the parsers and the
 * "only summary/issuetype" rule.
 */

/** The literal allowlist. Nothing else is requested, parsed into the cache or shown. */
export const TITLE_FIELDS = ['summary', 'issuetype'];

/** A title older than this is rendered, but its age is stated (prd/80 §Cache). */
export const TITLE_TTL_DAYS = 30;

/** The same ticket-key grammar tickets.js uses; a title for anything else is dropped. */
export const TICKET_KEY_RE = /^[A-Z][A-Z0-9_]{0,9}-\d{1,6}$/;

/** Own localStorage key, like `megaspeed.theme` — a preference, never a secret. */
export const TITLES_KEY = 'megaspeed.titles';
/** The non-secret transport configuration (site + cloud id). The token is never here. */
export const TITLES_CONFIG_KEY = 'megaspeed.titles.config';

export const TITLE_TYPES = ['epic', 'story', 'task', 'bug', 'subtask', 'other'];

/** The closed vocabulary, tolerant of Jira's spelling of Sub-task. */
const TYPE_ALIASES = {
  epic: 'epic',
  story: 'story',
  task: 'task',
  bug: 'bug',
  defect: 'bug',
  subtask: 'subtask',
  'sub task': 'subtask',
};

function text(value) {
  return String(value == null ? '' : value).trim();
}

/** A ticket key, upper-cased and validated, or `''`. */
export function normalizeKey(value) {
  const key = text(value).toUpperCase();
  return TICKET_KEY_RE.test(key) ? key : '';
}

/** `'Sub-task'` / `'SUBTASK'` / `'Sub task'` → the closed type id. */
export function normalizeType(name) {
  const raw = text(name).toLowerCase().replace(/[_-]+/g, ' ').replace(/\s+/g, ' ');
  return TYPE_ALIASES[raw] || 'other';
}

/** The human name for a type id (the caller supplies it as the icon's a11y name). */
export function typeLabel(type) {
  switch (normalizeType(type)) {
    case 'epic': return 'Epic';
    case 'story': return 'Story';
    case 'task': return 'Task';
    case 'bug': return 'Bug';
    case 'subtask': return 'Sub-task';
    default: return 'Other';
  }
}

/* Jira's own glyph + palette at 14 px. Emoji (🟣/🟢/🔵) are indistinguishable at
 * that size and do not read as Jira, so the glyph is inline SVG. It is our own
 * constant string — no ticket text ever passes through it — and the caller
 * supplies the accessible name (`aria-label`), because the SVG is decorative. */
const GLYPHS = {
  epic: '<path d="M9.6 1 2.8 9h3.9l-1 6 7.5-8.2H9.2l1.6-5.8Z" fill="#6554C0"/>',
  story: '<path d="M4 1.8h8a1 1 0 0 1 1 1v11.4l-5-3-5 3V2.8a1 1 0 0 1 1-1Z" fill="#36B37E"/>',
  task: '<rect x="2" y="2" width="12" height="12" rx="2.4" fill="#4BADE8"/>'
    + '<path d="m4.9 8.1 2 2 4.2-4.4" fill="none" stroke="#fff" stroke-width="1.6"'
    + ' stroke-linecap="round" stroke-linejoin="round"/>',
  bug: '<path d="M5.2 3.1 3.2 1.2M10.8 3.1l2-1.9" stroke="#E5493A" stroke-width="1.3"'
    + ' stroke-linecap="round"/><circle cx="8" cy="8.6" r="4.4" fill="#E5493A"/>'
    + '<path d="M8 4.4v8.4" stroke="#fff" stroke-width="1.1" stroke-linecap="round"/>',
  subtask: '<path d="M3 13V7.2A3.2 3.2 0 0 1 6.2 4h6.2" fill="none" stroke="#4BADE8"'
    + ' stroke-width="1.7" stroke-linecap="round"/><path d="m10.2 1.6 3 2.4-3 2.4"'
    + ' fill="none" stroke="#4BADE8" stroke-width="1.6" stroke-linecap="round"'
    + ' stroke-linejoin="round"/>',
  other: '<rect x="3" y="3" width="10" height="10" rx="2.2" fill="#6B778C"/>',
};

/** A 14 px inline SVG for the type; `aria-hidden` — the caller names it. */
export function typeGlyph(type) {
  const id = TITLE_TYPES.includes(type) ? type : normalizeType(type);
  return `<svg class="type-glyph" data-type="${esc(id)}" width="14" height="14"`
    + ' viewBox="0 0 16 16" aria-hidden="true" focusable="false"'
    + `>${GLYPHS[id] || GLYPHS.other}</svg>`;
}

/* ---------------------------------------------------------------- parsing */

/* Column names as Jira's own export writes them. `Issue key` and `Issue Key`
 * are both seen; the type column is `Issue type` in the CSV export and
 * `Issue Type` in some locales/exports. */
const COLUMN_ALIASES = {
  key: ['issue key', 'issuekey', 'key', 'ticket', 'ticket key'],
  summary: ['summary', 'title'],
  type: ['issue type', 'issuetype', 'type'],
};

function columnName(value) {
  return text(value).toLowerCase().replace(/[\s_]+/g, ' ').trim();
}

function columnIndex(header, names) {
  for (let i = 0; i < header.length; i += 1) {
    if (names.includes(columnName(header[i]))) return i;
  }
  return -1;
}

/** RFC-4180-ish CSV → records of fields (quoted commas, newlines, `""`). */
export function csvRecords(source) {
  const src = String(source == null ? '' : source).replace(/^\uFEFF/, '');
  const records = [];
  let record = [];
  let field = '';
  let quoted = false;
  let i = 0;
  while (i < src.length) {
    const ch = src[i];
    if (quoted) {
      if (ch === '"') {
        if (src[i + 1] === '"') { field += '"'; i += 2; continue; }
        quoted = false;
        i += 1;
        continue;
      }
      field += ch;
      i += 1;
      continue;
    }
    if (ch === '"') { quoted = true; i += 1; continue; }
    if (ch === ',') { record.push(field); field = ''; i += 1; continue; }
    if (ch === '\r') { i += 1; continue; }
    if (ch === '\n') {
      record.push(field);
      records.push(record);
      record = [];
      field = '';
      i += 1;
      continue;
    }
    field += ch;
    i += 1;
  }
  if (field !== '' || record.length) {
    record.push(field);
    records.push(record);
  }
  return records;
}

/**
 * Jira *Export → CSV (all fields)* (transport A).
 *
 * Returns `{rows:[{key, summary, type}], skipped, error?}`. `type` is the
 * closed vocabulary, not Jira's free-text name. A row that is not a ticket key,
 * or that has no summary, is counted and skipped — never half-written.
 */
export function parseCsv(source) {
  const records = csvRecords(source);
  if (!records.length) return { rows: [], skipped: 0 };
  const header = records[0];
  const keyAt = columnIndex(header, COLUMN_ALIASES.key);
  const summaryAt = columnIndex(header, COLUMN_ALIASES.summary);
  const typeAt = columnIndex(header, COLUMN_ALIASES.type);
  const body = records.slice(1).filter((row) => row.some((cell) => text(cell) !== ''));
  if (keyAt < 0 || summaryAt < 0) {
    return { rows: [], skipped: body.length, error: 'no key/summary column' };
  }
  const rows = [];
  let skipped = 0;
  for (const record of body) {
    const key = normalizeKey(record[keyAt]);
    const summary = text(record[summaryAt]);
    if (!key || !summary) { skipped += 1; continue; }
    rows.push({ key, summary, type: typeAt < 0 ? 'other' : normalizeType(record[typeAt]) });
  }
  return { rows, skipped };
}

/** One REST issue / flat row / bookmarklet row → `{key, summary, type}`, or null. */
export function titleRow(item) {
  if (!item || typeof item !== 'object') return null;
  const fields = item.fields && typeof item.fields === 'object' ? item.fields : null;
  const key = normalizeKey(item.key || item.issue_key || item.issueKey);
  const summary = text(item.summary != null
    ? item.summary
    : (fields ? fields.summary : ''));
  if (!key || !summary) return null;
  const rawType = item.type != null
    ? item.type
    : (fields
      ? (fields.issuetype && (fields.issuetype.name || fields.issuetype))
      : '');
  return { key, summary, type: normalizeType(rawType) };
}

function rowsFromList(list) {
  const rows = [];
  let skipped = 0;
  for (const item of list) {
    const row = titleRow(item);
    if (row) rows.push(row);
    else skipped += 1;
  }
  return { rows, skipped };
}

/**
 * The other two shapes (transport A/B):
 *
 *   - the Jira REST shape: `{issues:[{key, fields:{summary, issuetype:{name}}}]}`
 *   - the flat / bookmarklet shape: `[{key, summary, type}]`
 *   - the bookmarklet envelope: `{type:'megaspeed.titles', v:1, rows:[…]}`
 *
 * Malformed JSON is an empty import, never a throw: the panel reports nothing
 * imported rather than a stack.
 */
export function parseJson(source) {
  let data;
  try {
    data = JSON.parse(String(source == null ? '' : source));
  } catch {
    return { rows: [], skipped: 0, error: 'not JSON' };
  }
  if (Array.isArray(data)) return rowsFromList(data);
  if (data && typeof data === 'object') {
    if (Array.isArray(data.issues)) return rowsFromList(data.issues);
    if (Array.isArray(data.rows)) return rowsFromList(data.rows);
    if (data.payload && Array.isArray(data.payload.rows)) return rowsFromList(data.payload.rows);
  }
  return { rows: [], skipped: 0, error: 'unknown shape' };
}

/** Pick the parser that fits the text: JSON if it parses, CSV otherwise. */
export function parseTitles(source) {
  const raw = text(source);
  if (!raw) return { rows: [], skipped: 0 };
  if (raw.startsWith('{') || raw.startsWith('[')) {
    const parsed = parseJson(raw);
    if (!parsed.error) return parsed;
  }
  return parseCsv(raw);
}

/**
 * The origin/scheme check for the bookmarklet handshake (transport B).
 *
 * The payload is accepted only when it came from the configured Jira origin and
 * has exactly the agreed shape: `{type:'megaspeed.titles', v:1, rows:[…]}`
 * with every row a `{key, summary, type}` whose key is a real ticket key. A
 * message from any other origin is ignored, not logged (a screen-shared tab
 * must not fill the console).
 */
export function readTitlesMessage(event, expectedOrigin) {
  if (!event || !expectedOrigin) return null;
  if (text(event.origin) !== text(expectedOrigin)) return null;
  const data = event.data;
  if (!data || typeof data !== 'object') return null;
  if (data.type !== 'megaspeed.titles' || data.v !== 1) return null;
  if (!Array.isArray(data.rows)) return null;
  const parsed = rowsFromList(data.rows);
  return parsed.rows.length ? parsed : null;
}

/**
 * The receiver's window name (prd/80). The panel claims it while the Titles
 * view is open, and the bookmarklet reuses the window of that name instead of
 * opening a duplicate — and, crucially, instead of depending on a popup the
 * browser may block.
 */
export const TITLES_WINDOW_NAME = 'megaspeed-titles';

/**
 * Why a `message` did or did not become rows.
 *
 * The receiver used to be silent on rejection, which made the three common
 * failures indistinguishable from "the operator never clicked": a bookmarklet
 * window the browser blocked, a site field naming the wrong Jira, and an empty
 * payload. The panel prints this explanation (prd/80 §The Titles panel).
 */
export function describeMessage(event, expectedOrigin) {
  const origin = text(event && event.origin) || '';
  const expected = text(expectedOrigin) || '';
  const base = { origin, expected, rows: [], skipped: 0 };
  if (!expected) return { ...base, accepted: false, reason: 'no-site' };
  if (origin !== expected) return { ...base, accepted: false, reason: 'origin' };
  const data = event ? event.data : null;
  if (!data || typeof data !== 'object' || data.type !== 'megaspeed.titles' || data.v !== 1) {
    return { ...base, accepted: false, reason: 'shape' };
  }
  const parsed = readTitlesMessage(event, expected);
  if (!parsed) return { ...base, accepted: false, reason: 'empty' };
  return { ...base, accepted: true, reason: 'ok', rows: parsed.rows, skipped: parsed.skipped };
}

/** One line for the panel: what the last message was, and why it was dropped. */
export function messageLine(described) {
  if (!described || typeof described !== 'object') return '';
  if (described.accepted) {
    const n = described.rows.length;
    return `bookmarklet: ${n} row${n === 1 ? '' : 's'} from ${described.origin}`;
  }
  const from = described.origin || 'an unknown origin';
  if (described.reason === 'no-site') {
    return `a message arrived from ${from} — set the Jira site above so it can be accepted`;
  }
  if (described.reason === 'origin') {
    return `message from ${from} rejected — the site field says ${described.expected}`;
  }
  if (described.reason === 'empty') return `message from ${from} carried no usable rows`;
  return `message from ${from} was not a titles payload`;
}


/* ------------------------------------------------------- inline annotations */

/* prd/89 §D1–D3 (ui-rules UI-1): a key never appears without its title.
 *
 * Three rules, one implementation, used by every renderer that prints a key:
 *
 *   - the title follows the key inline (`DEMO-56715 · Extend the loader`), so
 *     a row is still one line and a column never grows;
 *   - the label is **clipped** to the width the column already had, so turning
 *     titles on cannot resize a Gantt or a table;
 *   - a prefix shared by most of the visible titles is stripped, auto-detected
 *     (the live tenant's titles all began `extLoad:`), never a hand-kept list.
 *
 * Titles off must stay byte-identical to the pre-89 markup, so every helper
 * returns `''`/the key unchanged when there is no title — nothing here invents
 * a placeholder.
 */

/** The prefixes that end a "project-ish" prefix, as the rule spells them. */
export const TITLE_PREFIX_DELIMITERS = [':', '-', '|', '—'];
/** A prefix shorter than this is noise ("A: "), not a shared prefix. */
export const TITLE_PREFIX_MIN_CHARS = 3;
/** ... and it must be shared by at least this share of the visible titles. */
export const TITLE_PREFIX_SHARE = 0.6;
/** The clipping glyph (one character, so a budget is a real character count). */
export const LABEL_ELLIPSIS = '…';

function safeText(value) {
  return String(value == null ? '' : value).trim();
}

/** A `Map<KEY, {summary}>` / array of rows / array of strings → summaries. */
function summariesOf(titles) {
  if (!titles) return [];
  const list = [];
  const push = (value) => {
    if (typeof value === 'string') {
      const text = safeText(value);
      if (text) list.push(text);
      return;
    }
    if (!value || typeof value !== 'object') return;
    const text = safeText(value.summary != null ? value.summary : value.title);
    if (text) list.push(text);
  };
  if (Array.isArray(titles)) {
    for (const value of titles) {
      // `[KEY, {summary}]` entries are what `[...map]` yields.
      if (Array.isArray(value)) push(value[1]);
      else push(value);
    }
  } else if (typeof titles.values === 'function') {
    for (const value of titles.values()) push(value);
  } else if (typeof titles === 'object') {
    for (const value of Object.values(titles)) push(value);
  }
  return list;
}

/** Every prefix of `summary` that ends at a delimiter, longest last. */
function prefixCandidates(summary) {
  const out = [];
  for (let index = 0; index < summary.length; index += 1) {
    if (TITLE_PREFIX_DELIMITERS.includes(summary[index])
      && summary.slice(0, index + 1).trim().length >= TITLE_PREFIX_MIN_CHARS) {
      out.push(summary.slice(0, index + 1));
    }
  }
  return out;
}

/**
 * The longest shared prefix the visible titles agree on, or `''`.
 *
 * "Longest common prefix" is counted over the titles that *carry* it, not over
 * all of them: the rule allows 40 % of titles to differ. A candidate counts only
 * when it leaves a non-empty remainder (a prefix that is the whole title says
 * nothing to strip) and at least `TITLE_PREFIX_SHARE` of the visible titles
 * carry it.
 *
 * `titlePrefix(['extLoad: fix the retry', 'extLoad: drop the cache'])`
 * → `'extLoad:'`.
 */
export function titlePrefix(titles) {
  const summaries = summariesOf(titles);
  const total = summaries.length;
  if (!total) return '';
  const counts = new Map();
  for (const summary of summaries) {
    const seen = new Set();
    for (const candidate of prefixCandidates(summary)) {
      if (seen.has(candidate)) continue;
      seen.add(candidate);
      // Only a candidate that leaves a remainder is a prefix worth stripping.
      if (!summary.slice(candidate.length).trim()) continue;
      counts.set(candidate, (counts.get(candidate) || 0) + 1);
    }
  }
  let best = '';
  for (const [candidate, count] of counts) {
    if (count / total < TITLE_PREFIX_SHARE) continue;
    if (candidate.length <= best.length) continue;
    // Prefer the longest; on equal length keep the first seen (stable).
    best = candidate;
  }
  return best;
}

/** `'extLoad: Fix the retry'`, `'extLoad:'` → `'Fix the retry'`. */
export function stripTitlePrefix(summary, prefix) {
  const text = safeText(summary);
  const head = safeText(prefix);
  if (!head || !text.startsWith(head)) return text;
  return text.slice(head.length).trim();
}

/* ------------------------------------------------------ session prefix memory */

/**
 * The prefix the last *multi-title* view detected, for the session (UI-1).
 *
 * A prefix is a property of a page's visible set: the Gantt, the portfolio and
 * the epic head each compute it over the rows they draw. A one-title surface —
 * the ticket page's subtitle — has no set to measure, and a single title cannot
 * evidence a team convention even though it is trivially 100 % of itself. So
 * the detector's verdict is remembered here: the first view with at least
 * `TITLE_PREFIX_MIN_TITLES` titled rows decides, and a single-title surface
 * reuses that decision (only when the title actually starts with it).
 *
 * A detection is also **persisted per tenant** (`TITLE_PREFIX_KEY`), because a
 * `#ticket/KEY` deep link is a cold start: the session memory is empty, the
 * subtitle is the only title on screen, and without the stored hint it prints
 * the raw `extLoad:` prefix (2026-11-29 QA §3.3). The store is a display hint —
 * a prefix, never a title — so it is a browser preference like the theme, and
 * it is keyed by tenant: one dataset's convention means nothing in the next.
 *
 * `forgetTitlePrefix()` clears the session copy (a tenant switch, a test); the
 * stored hint for a tenant survives and is restored on the way back in.
 */
let sessionPrefix = '';
/** Fewer than three titles is not a set, so no prefix is inferred from it. */
export const TITLE_PREFIX_MIN_TITLES = 3;
/** Its own localStorage key, like `megaspeed.theme`: a preference, not content. */
export const TITLE_PREFIX_KEY = 'megaspeed.titlePrefix';
/** Keep the map small: a prefix is short, but a browser keeps one per dataset. */
export const TITLE_PREFIX_MAX_TENANTS = 12;

/**
 * Detect a shared prefix over one visible set and remember it — and, when the
 * caller names the tenant it belongs to, persist it for that tenant.
 *
 * `rememberTitlePrefix(['extLoad: a', 'extLoad: b', 'extLoad: c'],
 *                      {tenant: 'demo'})` → `'extLoad:'`, stored under `demo`.
 */
export function rememberTitlePrefix(titles, { tenant = '', storage = null } = {}) {
  if (summariesOf(titles).length < TITLE_PREFIX_MIN_TITLES) return sessionPrefix;
  const found = titlePrefix(titles);
  if (found) {
    sessionPrefix = found;
    if (tenant) storeTitlePrefix(tenant, found, storage == null ? safeStorage() : storage);
  }
  return sessionPrefix;
}

/** The remembered prefix, or `''` when no multi-title view has run yet. */
export function rememberedTitlePrefix() {
  return sessionPrefix;
}

/** Forget the session copy (a tenant switch, a test). */
export function forgetTitlePrefix() {
  sessionPrefix = '';
}

/* A prefix is a few characters, but it is still data from a page: keep the
 * reader defensive and the map bounded. */
function titlePrefixStore(storage) {
  try {
    const raw = storage && storage.getItem(TITLE_PREFIX_KEY);
    const parsed = raw ? JSON.parse(raw) : null;
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return {};
    const out = {};
    for (const [tenant, prefix] of Object.entries(parsed)) {
      const name = safeText(tenant);
      const value = typeof prefix === 'string' ? safeText(prefix) : '';
      if (name && value && value.length <= 40) out[name] = value;
    }
    return out;
  } catch {
    return {};
  }
}

/** The persisted prefix for one tenant, or `''`. */
export function readTitlePrefix(tenant, storage = safeStorage()) {
  const name = safeText(tenant);
  if (!name) return '';
  return titlePrefixStore(storage)[name] || '';
}

/** Persist one tenant's prefix; an empty prefix forgets it. */
export function storeTitlePrefix(tenant, prefix, storage = safeStorage()) {
  const name = safeText(tenant);
  if (!name) return '';
  const value = safeText(prefix);
  const map = titlePrefixStore(storage);
  if (value && value.length <= 40) map[name] = value;
  else delete map[name];
  const names = Object.keys(map);
  for (const stale of names.slice(0, Math.max(0, names.length - TITLE_PREFIX_MAX_TENANTS))) {
    delete map[stale];
  }
  try {
    if (storage) storage.setItem(TITLE_PREFIX_KEY, JSON.stringify(map));
  } catch { /* private mode: the session memory still works */ }
  return value;
}

/**
 * Load a tenant's persisted prefix into the session — **before the first
 * render**, so a deep link strips it. A detection made this session wins: this
 * only fills an empty memory, never overwrites fresher evidence.
 */
export function restoreTitlePrefix(tenant, storage = safeStorage()) {
  if (!sessionPrefix) {
    const stored = readTitlePrefix(tenant, storage);
    if (stored) sessionPrefix = stored;
  }
  return sessionPrefix;
}

/** Clip to `budget` characters, ending in an ellipsis (never mid-glyph). */
export function clipLabel(value, budget = null) {
  const text = String(value == null ? '' : value);
  if (budget == null || !Number.isFinite(Number(budget))) return text;
  const limit = Math.max(1, Math.floor(Number(budget)));
  if (text.length <= limit) return text;
  // A cut that lands on a space would print "word …": trim it, so the ellipsis
  // hugs the last word and the label never looks like it swallowed a gap.
  const head = text.slice(0, Math.max(0, limit - 1)).replace(/\s+$/, '');
  return `${head}${LABEL_ELLIPSIS}`;
}

/**
 * The title alone: the same shared-prefix strip and the same cache lookup as
 * `rowLabel`, without the key in front.
 *
 * The Epics index already prints the key in the row's first cell, so its title
 * cell must not repeat it (2026-11-29 QA §3.2: `DEMO-12350 · loader 1 rebuild`
 * beside `DEMO-12350`). The full `KEY · title` still travels in `full`, which is
 * what the native tooltip and the popover show.
 */
export function titleLabel(key, titles, { prefix = null } = {}) {
  const clean = normalizeKey(key) || String(key == null ? '' : key).trim();
  const entry = titleEntry(titles, clean);
  if (!entry) return { key: clean, hasTitle: false, text: '', full: clean, summary: '' };
  const summary = safeText(entry.summary);
  const shared = prefix == null ? rememberedTitlePrefix() : prefix;
  const short = stripTitlePrefix(summary, shared) || summary;
  return { key: clean, hasTitle: true, text: short, full: `${clean} · ${short}`, summary };
}

/**
 * The shared title prefix over one *visible* set of keys (UI-1).
 *
 * The prefix is a property of the set a page shows, not of one row: a
 * single-title map strips nothing. Every builder that bakes a label computes
 * it once here, over the keys its markup will label, and passes it down — the
 * Gantt, the epic head, the portfolio and the list cells cannot disagree.
 */
export function visibleTitlePrefix(keys, titles) {
  return titlePrefix((keys || []).map((key) => titleEntry(titles, key)).filter(Boolean));
}

/**
 * The titled label as **markup**, baked by the builder that emits the anchor.
 *
 * UI-1's regression after an in-page control was that the inline label lived
 * only in the DOM, put there by `renderTitles()`; a repaint replaced the anchor
 * and the label vanished. A builder that holds the cache can therefore emit the
 * finished label, and no re-render can lose it. Same string as
 * `annotateLabel()` paints (the key, then `· title` in its own span), from the
 * one `rowLabel`.
 *
 * Returns `''` when the key has no cached title, so the caller keeps the bare
 * key and the markup is byte-identical with titles off.
 */
export function titledLabelMarkup(key, titles, { budget = null, prefix = null } = {}) {
  const label = rowLabel(key, titles, { budget, prefix });
  if (!label.hasTitle) return '';
  const at = label.text.indexOf(' · ');
  if (at <= 0) return esc(label.text);
  return `${esc(label.text.slice(0, at))}`
    + `<span class="key-title">${esc(label.text.slice(at))}</span>`;
}

/** The cached row for one key, or null (the Map, a plain object, or nothing). */
export function titleEntry(titles, key) {
  const wanted = normalizeKey(key);
  if (!wanted || !titles) return null;
  const entry = typeof titles.get === 'function'
    ? titles.get(wanted)
    : (titles[wanted] || null);
  if (!entry || !safeText(entry.summary)) return null;
  return entry;
}

/**
 * The one row label: `KEY · <title without the shared prefix>`, clipped.
 *
 * Used by the epic Gantt rows, the sprint Gantt rows, the epic head and every
 * Epics-index row — so the four surfaces cannot drift. `prefix` is computed
 * once over the *visible* titles by the caller (`titlePrefix`), because a
 * per-row prefix over a one-title map would strip nothing. When the caller has
 * no visible set (the ticket head path), the session's remembered prefix is
 * used instead (`rememberTitlePrefix`, UI-1).
 *
 * Returns `{key, hasTitle, text, full, summary, clipped}`; with no title,
 * `text === key` and `full === key` (the byte-identical case).
 */
export function rowLabel(key, titles, { budget = null, prefix = null } = {}) {
  const clean = normalizeKey(key) || String(key == null ? '' : key).trim();
  const entry = titleEntry(titles, clean);
  if (!entry) {
    return { key: clean, hasTitle: false, text: clean, full: clean, summary: '', clipped: false };
  }
  const summary = safeText(entry.summary);
  const shared = prefix == null ? rememberedTitlePrefix() : prefix;
  const short = stripTitlePrefix(summary, shared) || summary;
  const text = clipLabel(`${clean} · ${short}`, budget);
  return {
    key: clean,
    hasTitle: true,
    text,
    full: `${clean} · ${short}`,
    summary,
    clipped: text !== `${clean} · ${short}`,
  };
}

/* -------------------------------------------------------------- arithmetic */

/** Days since `fetchedAt`, floored, or null. */
export function ageDays(fetchedAt, now = Date.now()) {
  const stamp = Number(fetchedAt);
  if (!Number.isFinite(stamp) || stamp <= 0) return null;
  const delta = Number(now) - stamp;
  if (!Number.isFinite(delta)) return null;
  return Math.floor(delta / 86_400_000);
}

/** Is this cached title older than the TTL? Unknown ages count as fresh. */
export function isStale(fetchedAt, { now = Date.now(), ttlDays = TITLE_TTL_DAYS } = {}) {
  const days = ageDays(fetchedAt, now);
  return days != null && days > ttlDays;
}

/** "today" / "1 day old" / "41 days old" — the popover footer's age phrase. */
export function formatAge(days) {
  if (days == null || days === '') return '';
  const value = Number(days);
  if (!Number.isFinite(value) || value < 0) return '';
  const whole = Math.floor(value);
  if (whole <= 0) return 'today';
  return whole === 1 ? '1 day old' : `${whole} days old`;
}

/** "412 of 600 keys have a title" — the panel's coverage line. */
export function coverage(rows, keys) {
  const have = new Set();
  for (const row of rows || []) {
    const key = normalizeKey(row && row.key);
    if (key) have.add(key);
  }
  const wanted = new Set();
  for (const raw of keys || []) {
    const key = normalizeKey(raw);
    if (key) wanted.add(key);
  }
  const total = wanted.size;
  let covered = 0;
  for (const key of wanted) if (have.has(key)) covered += 1;
  return {
    covered,
    total,
    percent: total ? Math.round((covered / total) * 100) : 0,
    text: `${covered} of ${total} keys have a title`,
  };
}

/** "imported 412 · skipped 3 · 1886 unchanged" — one honest import line. */
export function importLine({ imported = 0, skipped = 0, unchanged = 0 } = {}) {
  const n = (value) => Number(value) || 0;
  return `imported ${n(imported)} · skipped ${n(skipped)} · ${n(unchanged)} unchanged`;
}

/* ---------------------------------------------------- the titles file (prd/95) */

/* The browser cache exported as the file the megaspeed plugin reads for its
 * `titles_csv` option (prd/95 § The titles file). This is a **contract**, not a
 * display format: the header, the RFC 4180 quoting and the UTF-8/no-BOM bytes
 * are what the plugin's parser is written against, so they are pinned by
 * `app/test/titles-csv.test.mjs`.
 *
 * The file is still the operator's: this function only formats rows the browser
 * already holds. It is pure — no DOM, no network — so the panel owns the Blob.
 */

/** The three columns, in order. The plugin parses this exact header. */
export const TITLES_CSV_COLUMNS = ['key', 'summary', 'issuetype'];

/** `key,summary,issuetype` — the first line of every export. */
export const TITLES_CSV_HEADER = TITLES_CSV_COLUMNS.join(',');

/**
 * One RFC 4180 field: quoted when it carries a comma, a double quote, CR or LF,
 * with every inner `"` doubled. A newline inside a summary therefore stays
 * inside the quoted field instead of breaking the record.
 */
export function csvField(value) {
  const raw = String(value == null ? '' : value);
  return /[",\r\n]/.test(raw) ? `"${raw.replace(/"/g, '""')}"` : raw;
}

/**
 * The export's key reading: `ticketKey`'s object-id prefix is dropped
 * (`STORY:DEMO-1` → `DEMO-1`), the result is upper-cased and validated.
 * Anything else is `''` — the caller counts it as skipped, never writes a
 * half-key the plugin cannot resolve.
 */
export function csvTicketKey(value) {
  const key = text(value).toUpperCase().replace(/^(STORY|TICKET):/, '');
  return TICKET_KEY_RE.test(key) ? key : '';
}

/**
 * The `issuetype` column: the closed vocabulary's lowercase id where the name
 * is known (`Story` → `story`, `Sub-task` → `subtask`), otherwise Jira's own
 * name unchanged (`Spike` stays `Spike`). An unknown type must not be flattened
 * to `other`: the plugin shows what the operator saw.
 */
function csvType(value) {
  const raw = text(value);
  const id = normalizeType(raw);
  if (id !== 'other') return id;
  // `normalizeType` folds both a real "Other" and an unknown name to `other`.
  // The export keeps the distinction: a known Other is lower-case, an unknown
  // name is the operator's own (`Spike` stays `Spike`).
  return raw.toLowerCase() === 'other' ? 'other' : raw;
}

function two(value) {
  return String(value).padStart(2, '0');
}

/**
 * `megaspeed-titles-<tenant>-<YYYYMMDD>.csv` (prd/95 § The titles file).
 *
 * The tenant is a dataset name, not a path: anything outside `[A-Za-z0-9._-]`
 * becomes `-`, so a slash or a space can never make a directory traversal or a
 * filename the browser refuses. The date is UTC, like every other date in the
 * app, so the same instant names the same file on every machine.
 */
export function titlesCsvFilename(tenant, now = Date.now()) {
  const safe = text(tenant)
    .replace(/[^A-Za-z0-9._-]+/g, '-')
    .replace(/-{2,}/g, '-')
    .replace(/^[-.]+|[-.]+$/g, '') || 'dataset';
  const raw = now instanceof Date ? now : new Date(now == null ? Date.now() : Number(now));
  const at = Number.isFinite(raw.getTime()) ? raw : new Date();
  return `megaspeed-titles-${safe}-${at.getUTCFullYear()}${two(at.getUTCMonth() + 1)}${two(at.getUTCDate())}.csv`;
}

/**
 * The title cache as the `titles_csv` file (prd/95 § The export).
 *
 * `rows` are the cache's `{key, summary, type}` values (anything else with the
 * same field names works too). The result is `{csv, rows, skipped, filename}`:
 *
 *   - `csv` starts with `key,summary,issuetype` and has one row per title,
 *     sorted by key, `\n` line endings, UTF-8, no BOM;
 *   - every field is RFC 4180 quoted when it needs to be;
 *   - a row whose key is malformed is skipped and counted, never written;
 *   - empty input is the header alone — a valid file (the panel disables the
 *     button in that case, but the function does not invent a row).
 */
export function exportTitlesCsv(rows, { tenant = '', now = Date.now() } = {}) {
  const out = [];
  let skipped = 0;
  for (const row of rows || []) {
    const key = csvTicketKey(row && row.key);
    if (!key) { skipped += 1; continue; }
    const summary = String((row && row.summary) == null ? '' : row.summary);
    const rawType = row && (row.type != null ? row.type : row.issuetype);
    out.push({ key, summary, issuetype: csvType(rawType) });
  }
  out.sort((a, b) => (a.key < b.key ? -1 : (a.key > b.key ? 1 : 0)));
  const lines = out.map((row) => [row.key, row.summary, row.issuetype]
    .map((value) => csvField(value)).join(','));
  const csv = `${[TITLES_CSV_HEADER, ...lines].join('\n')}\n`;
  return { csv, rows: out.length, skipped, filename: titlesCsvFilename(tenant, now) };
}

/* ------------------------------------------------------------------- toggle */

/** `'on' | 'off' | null` — anything else is not a preference. */
export function normalizeTitlesPref(value) {
  const raw = text(value).toLowerCase();
  return raw === 'on' || raw === 'off' ? raw : null;
}

/** The toggle's boolean reading; an absent/unknown preference means on. */
export function titlesEnabled(pref) {
  return normalizeTitlesPref(pref) !== 'off';
}

function safeStorage() {
  try {
    return typeof localStorage === 'undefined' ? null : localStorage;
  } catch {
    return null;
  }
}

export function readTitlesPref(storage = safeStorage()) {
  try {
    return normalizeTitlesPref(storage && storage.getItem(TITLES_KEY));
  } catch {
    return null;
  }
}

export function storeTitlesPref(enabled, storage = safeStorage()) {
  const value = enabled ? 'on' : 'off';
  try {
    if (storage) storage.setItem(TITLES_KEY, value);
  } catch { /* private mode: the toggle still works for this session */ }
  return value;
}

/** The non-secret transport configuration; the token never appears here. */
export function readTitlesConfig(storage = safeStorage()) {
  try {
    const raw = storage && storage.getItem(TITLES_CONFIG_KEY);
    const parsed = raw ? JSON.parse(raw) : null;
    if (!parsed || typeof parsed !== 'object') return { site: '', cloudId: '' };
    return { site: text(parsed.site), cloudId: text(parsed.cloudId) };
  } catch {
    return { site: '', cloudId: '' };
  }
}

export function storeTitlesConfig({ site = '', cloudId = '' } = {}, storage = safeStorage()) {
  const value = { site: text(site), cloudId: text(cloudId) };
  try {
    if (storage) storage.setItem(TITLES_CONFIG_KEY, JSON.stringify(value));
  } catch { /* private mode */ }
  return value;
}

function esc(value) {
  return String(value == null ? '' : value).replace(/[&<>"']/g, (ch) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[ch]));
}
