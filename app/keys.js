/* Typed ticket-key comparison (prd/89 §D6–D7, ui-rules UI-4).
 *
 * A ticket key is not text. `DEMO-1010` sorts *after* `DEMO-999` under
 * `localeCompare`, so a table "sorted by key" listed the wrong epic first: the
 * number in a key is an integer, and the project is a separate field. This
 * module is the one comparator every key sort uses (the Epics index, the
 * at-risk tables, the Gantt's tie-break), so a new surface cannot re-derive it
 * with a string compare.
 *
 * Order: project prefix (case-insensitive), then the integer id, then the raw
 * string — the last step only keeps the sort total and stable for two spellings
 * of the same key (`demo-9` vs `DEMO-9`).
 *
 * Pure: no DOM, no locale tables, `node --test`-able.
 */

/** The same grammar tickets.js and titles.js accept: a project and a number. */
const KEY_RE = /^([A-Za-z][A-Za-z0-9_]{0,9})-(\d{1,9})$/;

/**
 * `DEMO-9` → `{ project: 'DEMO', id: 9, valid: true }`.
 * Anything else → `{ project: <upper-cased text>, id: null, valid: false }`,
 * so a malformed value still compares deterministically instead of throwing.
 */
export function keyParts(value) {
  const raw = String(value == null ? '' : value).trim();
  const match = KEY_RE.exec(raw);
  if (!match) {
    return { project: raw.toUpperCase(), id: null, valid: false, raw };
  }
  return {
    project: match[1].toUpperCase(),
    id: Number(match[2]),
    valid: true,
    raw,
  };
}

/**
 * The one ticket-key comparator: project, then **integer** id, then raw text.
 * `compareTicketKeys('DEMO-9', 'DEMO-10') < 0`.
 */
export function compareTicketKeys(a, b) {
  const left = keyParts(a);
  const right = keyParts(b);
  if (left.project !== right.project) {
    return left.project < right.project ? -1 : 1;
  }
  // A key with no number sorts before a numbered one in the same project: it is
  // not a ticket, and putting it at a fixed end keeps the order total.
  if (left.id == null && right.id != null) return -1;
  if (left.id != null && right.id == null) return 1;
  if (left.id != null && right.id != null && left.id !== right.id) {
    return left.id - right.id;
  }
  return left.raw < right.raw ? -1 : (left.raw > right.raw ? 1 : 0);
}

/** The reverse comparator, for a descending key column. */
export function compareTicketKeysDesc(a, b) {
  return compareTicketKeys(b, a);
}

/** `rows` sorted by `row.key` without mutating the input. `desc` flips it. */
export function sortByKey(rows, { desc = false } = {}) {
  const compare = desc ? compareTicketKeysDesc : compareTicketKeys;
  return [...(rows || [])].sort((a, b) => compare(a && a.key, b && b.key));
}
