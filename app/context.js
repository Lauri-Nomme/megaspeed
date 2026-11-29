/* prd/83 — the session context panel: say the environment once.
 *
 * Every view used to open with 300–400 characters of environment text (tenant,
 * snapshot age, dataset counts, dropped PRs, hours mode, `1 d = 8 h`), then
 * repeat a units line, then a footnote restating it. All of that is *session
 * context*: true on every page, learned once, and the one number that changes a
 * reading (the snapshot is six days old) was buried in the middle of it.
 *
 * This module owns the context's text, so the panel, the snapshot chip and the
 * per-view trims all read one vocabulary:
 *
 *   - `snapshotChip()` — the one line that stays in the chrome (`snapshot 6
 *     calendar days old`, warn past 24 h), because staleness changes the
 *     reading;
 *   - `contextValues()` — what the panel shows, from `/api/health`'s meta;
 *   - `CONTEXT_TEXT` / `impactParts()` — the long forms a view may shorten but
 *     never lose (rule 2: relocation, never deletion).
 *
 * The panel is not a preference: nothing here reads storage or the URL, and a
 * reload starts with it closed.
 *
 * No DOM and no fetch, so every string is testable under `node --test`.
 */

import { DAY, fmtAge, fmtCalendarDuration } from './format.js';

/** A snapshot older than a day is worth a warn tone: the numbers moved on. */
export const SNAPSHOT_WARN_MS = DAY;

/**
 * The one environment line the chrome keeps: the snapshot's age.
 *
 * `fmtCalendarDuration` is the wall-clock formatter (`6 calendar days 19 h`),
 * never the business-day `d` — a snapshot age is elapsed time, not a duration
 * priced on the team calendar (concepts.md §1). Past 24 h the chip is `stale`.
 */
export function snapshotChip(iso, now = Date.now()) {
  const ms = Date.parse(iso);
  if (!Number.isFinite(ms)) return { text: 'snapshot age unknown', stale: false };
  const age = Math.max(0, now - ms);
  return {
    text: `snapshot ${fmtCalendarDuration(age)} old`,
    stale: age > SNAPSHOT_WARN_MS,
  };
}

/**
 * The context panel's values, keyed by the panel element id.
 *
 * A `null` value means "this store has no such layer": the row is hidden rather
 * than rendered as a true-zero (prd/68 F-13). `ageText` is the one snapshot-age
 * string the view already computes (prd/38 #18), so the panel and the chip can
 * never disagree by a minute.
 */
export function contextValues(meta, { tenant = null, ageText = '' } = {}) {
  if (!meta) return {};
  const calendar = meta.calendar || {};
  const business = calendar.hours_mode === 'business';
  const age = ageText || (meta.as_of ? fmtAge(Date.parse(meta.as_of)) : 'unknown age');
  const values = {
    'ctx-tenant': tenant || meta.tenant || null,
    'ctx-snapshot': meta.as_of ? `Snapshot from ${age}` : 'snapshot time unknown',
    'ctx-hours': business ? 'business hours · 1 d = 8 h' : 'wall-clock hours',
    'ctx-calendar': business
      ? `${calendar.assumption || 'business hours'} ` +
        `(${calendar.overrides || 0} overrides, ${calendar.vacations || 0} vacations)`
      : (calendar.error || 'no working-hours calendar configured'),
    'ctx-counts': `${meta.events} events, ${meta.prs} PRs in the dataset, ${meta.commits} commits`,
    'ctx-dropped': `${meta.source || 'unknown source'}, ${meta.prs_dropped} PRs without a ticket key dropped`,
    'ctx-store': 'read-only, pseudonymised store — no title, description, comment, message or diff is stored',
  };
  // A store with no PR layer has nothing to drop: hide the row, never print a
  // true zero about a layer that does not exist.
  if (meta.prs == null) {
    values['ctx-dropped'] = null;
    values['ctx-counts'] = meta.commits == null
      ? `${meta.events} events`
      : `${meta.events} events, ${meta.commits} commits`;
  }
  return values;
}

/**
 * The long forms the chrome may shorten. Each is the same text the panel shows
 * and the element it qualifies is `aria-describedby`-linked to it, so a reader
 * who needs the definition can always reach it (prd/83 rule 7).
 */
export const CONTEXT_TEXT = {
  snapshotMeaning:
    'the store was built at this time; every age and wait on every view is priced to it',
  // `/api/delivery` `impact_note`, split at its semicolon: the formula is
  // context, the caveat is this view's (see `impactParts`).
  impact: 'impact = other OPEN PRs on the same story ticket × current wait (≈)',
  impactCaveat: 'shared parent/epic keys are excluded and a PR counts once',
  edges:
    'an edge means “the left side waited on the right side”, attributed to the party the ball was with',
  hoursDefinition:
    'duration prices are business hours on the team calendar (1 d = 8 h); timestamps are UTC',
  // prd/62: %C&A is VSM's first-pass yield, not DORA's change-failure rate.
  firstPass:
    '%C&A = the share of items that left this step complete and accurate — no loop-back into it. ' +
    'Rolled %C&A is the product of the four steps; the joint count is the measured clean first pass.',
};

/** `impact_note` → the formula (context) and the caveat (this view's line). */
export function impactParts(note) {
  const text = String(note || '').trim();
  const at = text.indexOf(';');
  if (at < 0) return { formula: text || CONTEXT_TEXT.impact, caveat: '' };
  return {
    formula: text.slice(0, at).trim() || CONTEXT_TEXT.impact,
    caveat: text.slice(at + 1).trim(),
  };
}

/** The panel's aggregation row, when the timeline had to bucket its events. */
export function aggregationLine(bucketLabel) {
  if (!bucketLabel) return '';
  return `aggregated into ${bucketLabel} buckets — zoom in for individual events`;
}
