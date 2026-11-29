/* Ticket keys: one meaningful story key per PR.
 *
 * The store can carry more than one ticket key per PR. When a team links every
 * PR to the same epic (on `del`: `DEL-1` on all 131 PRs), that key is a
 * tracking link, not a story ticket. Taking `keys[0]` therefore labels every
 * PR with the epic and hides the real ticket (QA round 2, B2), and the same
 * key then pollutes grouping, export and impact.
 *
 * The census below is data-driven rather than a hardcoded key list, and it
 * mirrors the server's parent-key heuristic (analysis/ballcourt.py): a key on
 * at least a quarter of the PRs (and on at least three of them, in a corpus
 * larger than that) is an epic/tracking link and is demoted out of the label.
 * A PR is never left without a key — if every key looks shared, the most
 * specific one wins, and a single-key PR always keeps its key.
 *
 * These functions are pure so they can be unit-tested without a browser.
 */

import { titleEntry, titledLabelMarkup } from './titles.js';

export const EPIC_SHARE = 0.25;
export const EPIC_MIN_PRS = 3;

/* prd/70 F-03: one canonical primary ticket per PR.
 *
 * The census below only demotes a key shared by a quarter of the PRs; a real
 * EPIC object named by three PRs (`DEMO-56715`) stays at index 0, and a PR can
 * name an old closed story next to the open one (`#11096` = open `DEMO-60130`
 * + 2023-done `DEMO-9714`). The store's own object rows say which key is a
 * story, which is an epic and which stories are still open, so the pick is
 * data-driven exactly like the server's `analysis.ballcourt.primary_ticket` —
 * one rule, so the label and the ticket page it opens cannot disagree.
 */

/** Ticket kinds that are work items (`TICKET` is the key dimension). */
export const STORY_KINDS = new Set(['STORY', 'TICKET']);
export const EPIC_KIND = 'EPIC';
/** The one live story state the store writes (a resolution makes it closed). */
export const LIVE_TICKET_STATE = 'open';

/** key → kind / key → state, refreshed from the store's object rows. */
let KIND_BY_KEY = null;
let STATE_BY_KEY = null;

function lookup(table, key) {
  if (!table) return undefined;
  if (table instanceof Map) return table.get(key);
  return table[key];
}

/** `DEMO-60130` → `60130`; `-1` when the key carries no number. */
export function ticketNumber(key) {
  const text = String(key == null ? '' : key);
  const suffix = text.slice(text.lastIndexOf('-') + 1);
  return /^\d+$/.test(suffix) ? Number(suffix) : -1;
}

/**
 * The one canonical ticket key for a PR (mirrors `primary_ticket`).
 *
 * Preference order: a `STORY`/`TICKET` key over an `EPIC`; a live (`open`)
 * story over a closed one; the most recent story (higher ticket number) on a
 * tie. `''` when the PR names no key — a key the index does not know is still
 * the PR's best evidence, so it is never dropped.
 */
export function primaryTicket(keys, { kindByKey = null, stateByKey = null } = {}) {
  const usable = (keys || [])
    .map((key) => String(key == null ? '' : key).trim())
    .filter(Boolean);
  if (!usable.length) return '';
  const rank = (key) => {
    const kind = String(lookup(kindByKey, key) || '').toUpperCase();
    const state = String(lookup(stateByKey, key) || '').trim().toLowerCase();
    return [
      STORY_KINDS.has(kind) ? 0 : (kind === EPIC_KIND ? 2 : 1),
      state === LIVE_TICKET_STATE ? 0 : (state ? 2 : 1),
      -ticketNumber(key),
    ];
  };
  return usable.reduce((best, key) => {
    const a = rank(key);
    const b = rank(best);
    return (a[0] - b[0] || a[1] - b[1] || a[2] - b[2]) < 0 ? key : best;
  });
}

/**
 * Refresh the kind/state index from an `/api/objects` page.
 *
 * `keyListsOf` (the client's one store census call) feeds this, so the ticket
 * helpers below read the same object rows the server does. A page with no
 * STORY/EPIC/TICKET rows clears the index and the helpers fall back to the
 * census rule, never to a guess.
 */
export function indexTickets(objects) {
  const kinds = new Map();
  const states = new Map();
  for (const obj of objects || []) {
    if (!obj) continue;
    const type = String(obj.object_type || '').toUpperCase();
    if (!STORY_KINDS.has(type) && type !== EPIC_KIND) continue;
    let keys = (obj.ticket_keys || []).filter(Boolean);
    if (!keys.length) {
      const id = String(obj.object_id || '');
      if (id.includes(':')) keys = [id.slice(id.indexOf(':') + 1)];
    }
    for (const raw of keys) {
      const key = String(raw || '').trim();
      if (!key) continue;
      const known = kinds.get(key);
      // A STORY/EPIC row outranks the bare TICKET key dimension for the same
      // key. The API orders objects by type, and `EPIC` sorts before `TICKET`,
      // so without this a TICKET row downgraded an EPIC to the story tier and
      // an open epic then beat its own *done* story on state
      // (#11030 -> DEMO-56715 instead of DEMO-57507).
      if ((known === 'STORY' || known === EPIC_KIND) && type === 'TICKET') continue;
      kinds.set(key, type);
      if (obj.state) states.set(key, String(obj.state));
    }
  }
  KIND_BY_KEY = kinds.size ? kinds : null;
  STATE_BY_KEY = states.size ? states : null;
  return { kinds, states };
}

/** The set of keys that look like epic/tracking links across `keyLists`. */
export function epicKeySet(keyLists, { share = EPIC_SHARE, minPrs = EPIC_MIN_PRS } = {}) {
  const counts = new Map();
  let prs = 0;
  for (const keys of keyLists || []) {
    const unique = new Set((keys || []).filter(Boolean));
    if (!unique.size) continue;
    prs += 1;
    for (const key of unique) counts.set(key, (counts.get(key) || 0) + 1);
  }
  const epics = new Set();
  // Too small a corpus to tell a shared epic from a real shared ticket: report
  // the dependency rather than guess it away.
  if (prs <= minPrs) return epics;
  const threshold = Math.max(minPrs, Math.ceil(share * prs));
  for (const [key, count] of counts) if (count >= threshold) epics.add(key);
  return epics;
}

/** The PR's own (story) ticket key — never the shared epic link when there is one. */
export function ownTicket(keys, epics = null) {
  const list = (keys || []).filter(Boolean);
  if (!list.length) return '';
  const candidates = list.filter((key) => !(epics && epics.has(key)));
  if (candidates.length) return candidates[candidates.length - 1];
  // No census (or every key is shared): prefer the most specific key, i.e. one
  // that is not a prefix of another key on the same PR (`DEL-167` over `DEL-1`).
  const specific = list.filter((key) => !list.some((other) => other !== key && other.startsWith(key)));
  if (specific.length) return specific[specific.length - 1];
  return list[list.length - 1];
}

/** The epic/tracking key on this PR: the store's EPIC object, else the census. */
export function epicTicket(keys, epics = null) {
  const list = (keys || []).filter(Boolean);
  if (KIND_BY_KEY) {
    const known = list.find((key) => lookup(KIND_BY_KEY, key) === EPIC_KIND);
    if (known) return known;
  }
  if (!epics || !epics.size) return '';
  const found = list.find((key) => epics.has(key));
  return found || '';
}

/**
 * The canonical ticket key: the store index when it is loaded, else the census.
 *
 * Kept apart from `ownTicket` (which stays a pure census rule for the callers
 * that pass their own epic set), so the row labels and the ticket page links
 * use one data-driven answer (prd/70 F-03).
 */
export function canonicalTicket(keys, epics = null) {
  const primary = primaryTicket(keys, {
    kindByKey: KIND_BY_KEY,
    stateByKey: STATE_BY_KEY,
  });
  return primary || ownTicket(keys, epics);
}

/** `{ ticket, epic }` for one PR's key list. */
export function ticketFields(keys, epics = null) {
  return { ticket: canonicalTicket(keys, epics), epic: epicTicket(keys, epics) };
}

/** Annotate an API row in place (delivery rows carry `tickets`). */
export function annotateRow(row, epics = null) {
  if (!row) return row;
  const fields = ticketFields(row.tickets, epics);
  row.ticket = fields.ticket;
  row.epic = fields.epic;
  return row;
}

/** Read a row's own ticket key, tolerating a row that was never annotated. */
export function rowTicket(row) {
  if (!row) return '';
  if (row.ticket) return row.ticket;
  return canonicalTicket(row.tickets, null);
}

/**
 * Key lists of every PR object in an `/api/objects` page.
 *
 * Also refreshes the ticket index from the STORY/EPIC/TICKET rows on the same
 * page (prd/70 F-03): this is the one call that sees the store's whole object
 * census, and the canonical pick below needs it to know a story from an epic.
 */
export function keyListsOf(objects) {
  indexTickets(objects);
  return (objects || [])
    .filter((obj) => obj && obj.object_type === 'PR')
    .map((obj) => obj.ticket_keys || []);
}

/* ------------------------------------------------------------------ links
 *
 * prd/25: a ticket key is a doorway, not a label. Every surface that prints
 * one renders an anchor to the ticket detail page, so "why did DEL-167 take
 * three weeks" is one click from wherever the key appears. The hash route
 * (`#ticket/DEL-167`) needs no server route and survives a reload; a Markdown
 * export passes a base so the pasted link opens the same page.
 */

/** The store's key shape (mirrors the server's TICKET_KEY_RE). */
export const TICKET_KEY_RE = /^[A-Z][A-Z0-9_]{0,9}-\d{1,6}$/;

/** Strip a `STORY:` / `TICKET:` object-id prefix. */
export function ticketKey(value) {
  const text = String(value == null ? '' : value).trim();
  return text.replace(/^(STORY|TICKET):/, '');
}

/** Is this whole string a ticket key (and not a sentence containing one)? */
export function isTicketKey(value) {
  return TICKET_KEY_RE.test(ticketKey(value));
}

/**
 * Resolve a "go to ticket" box / pasted link to a key, or `''`.
 *
 * Accepts the forms people actually paste: `DEL-155`, `del-155`,
 * `STORY:DEL-155`, `TICKET:DEL-155`, `#ticket/DEL-155` and a full
 * `…/#ticket/DEL-155` URL. Anything else is not a key (the caller says so
 * instead of navigating to a 404).
 */
export function ticketFromQuery(raw) {
  let text = String(raw == null ? '' : raw).trim();
  const hash = text.indexOf('#ticket/');
  if (hash >= 0) text = text.slice(hash + '#ticket/'.length);
  try {
    text = decodeURIComponent(text);
  } catch { /* a malformed escape is simply not a key */ }
  const key = ticketKey(text.toUpperCase());
  return TICKET_KEY_RE.test(key) ? key : '';
}

/** The in-app route for a ticket. `base` is the page URL for copied Markdown. */
export function ticketHref(key, base = '') {
  return `${base}#ticket/${encodeURIComponent(ticketKey(key))}`;
}

/**
 * How tightly a cell can spend its width on a title (UI-1, 2026-11-29 QA §3.2).
 *
 * `'hover'` (the default) is the key alone, with the full `KEY — title` in the
 * native tooltip on the anchor *and* the cell, plus the `data-ticket` popover.
 * It is the right mode where the cell already spends its width on something
 * else — the measured id cells carry the key, the PR number and the repository
 * (Delivery 243 px, the Overview's attention rows 212 px, Aging 200 px), or the
 * key and a points badge (the sprint risk table 190 px). Appending there would
 * push that fact out of view, and UI-1's rule is that the title is *reachable*,
 * not that every cell must grow a sentence.
 *
 * `'inline'` is `KEY · title`, clipped by the cell's own ellipsis, on a surface
 * whose width is independent of its content (`table-layout: fixed`, a list row,
 * a fact column). `budget` caps the label's characters where one line has to
 * stay one line (a chip, a list beside a suffix).
 */
export const TITLE_MODES = ['hover', 'inline'];

/**
 * An anchor for a ticket key; `cls` lets the caller match its surface.
 *
 * `titles` marks what hydration may do with the label (see `TITLE_MODES`);
 * `budget` is the row label's character cap on an inline surface, chosen by the
 * caller from the column it sits in. Neither changes the markup with titles
 * off: `hover` is the default, so every existing call site is untouched.
 *
 * `titleMap` is the browser-local cache (prd/80). A builder that holds it bakes
 * the title into the anchor, so a re-render cannot lose it (UI-1, 2026-11-29 QA
 * F3): inline surfaces get `KEY · title` from the one `rowLabel`, every mode
 * gets the native `KEY — title`. With no entry — or with titles off, when the
 * caller passes `null` — the markup is the pre-title string byte for byte.
 */
export function ticketLink(key, {
  base = '', cls = 'ticket-link', label = null, titles = 'hover', budget = null,
  titleMap = null, prefix = null,
} = {}) {
  const clean = ticketKey(key);
  if (!clean) return '';
  const mode = TITLE_MODES.includes(titles) ? titles : 'hover';
  const entry = titleMap ? titleEntry(titleMap, clean) : null;
  const baked = mode === 'inline' && entry
    ? titledLabelMarkup(clean, titleMap, { budget, prefix })
    : '';
  const inline = mode !== 'inline' || baked
    ? ''
    : ` data-title-inline="1"${Number.isFinite(Number(budget)) && budget != null
      ? ` data-title-budget="${Math.max(1, Math.floor(Number(budget)))}"` : ''}`;
  const native = entry
    ? ` title="${esc(`${clean} — ${String(entry.summary || '').trim()}`)}"`
    : ` title="open the ticket detail page for ${esc(clean)}"`;
  const body = baked || esc(label || clean);
  const classes = `${cls}${baked ? ' key-titled' : ''}`;
  // UI-1: a baked label must still *unbake*. `clearAnnotations()` restores the
  // text it saved as `data-title-key`; without this attribute it would save the
  // finished `KEY · title` as the "native" text, so a Tt-off toggle on a view
  // that does not rebuild (the Overview verdict sentence) would keep the title.
  const saved = baked ? ` data-title-key="${esc(clean)}"` : '';
  return `<a class="${classes}" href="${esc(ticketHref(clean, base))}" data-ticket="${esc(clean)}"` +
    `${native}${inline}${saved}>${body}</a>`;
}

/** Escape plain text and turn any whole ticket-key token into a link. */
export function linkifyTickets(text, base = '') {
  const source = String(text == null ? '' : text);
  return source.split(/(\b[A-Z][A-Z0-9_]{0,9}-\d{1,6}\b)/).map((part) =>
    TICKET_KEY_RE.test(part) ? ticketLink(part, { base }) : esc(part)).join('');
}

/** Markdown links for whole ticket-key tokens (for "Copy as Markdown"). */
export function markdownLinkTickets(text, base = '') {
  return String(text == null ? '' : text)
    .replace(/\b[A-Z][A-Z0-9_]{0,9}-\d{1,6}\b/g, (key) =>
      isTicketKey(key) ? `[${key}](${ticketHref(key, base)})` : key);
}

/** Minimal HTML escape (tickets.js is imported by tests without format.js). */
function esc(value) {
  return String(value == null ? '' : value).replace(/[&<>"']/g, (ch) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[ch]));
}

