/* Shared formatting for every megaspeed view.
 *
 * Units are spaced with a slash ("246 /h") and numbers are tabular everywhere
 * (prd/10 §3.4). Durations are business hours when the tenant has a calendar
 * (prd/19) and wall-clock otherwise; every view labels which mode answered.
 *
 * concepts.md §1 (prd/35): **one unit, one clock**. A `d` is 8 *business*
 * hours — one working day — never 24 h and never a calendar day. An elapsed
 * wall-clock span is a different quantity and is rendered by
 * `fmtCalendarDuration` with the word "calendar", so the two can never share
 * the letter `d`.
 */

export const MINUTE = 60_000;
export const HOUR = 60 * MINUTE;
/** Wall-clock day: date math only (`fmtDay`, windows), never a duration unit. */
export const DAY = 24 * HOUR;
/** concepts.md §1: one working day = 8 business hours. */
export const BUSINESS_HOURS_PER_DAY = 8;
export const BUSINESS_DAY = BUSINESS_HOURS_PER_DAY * HOUR;

/**
 * The mark for a value the store does not have — the same one the server's
 * ``human_hours`` uses (prd/95 "a percentage/duration KPI without a value is
 * not a measurement").
 *
 * A missing duration must never render as `0 min`: a zero is a measurement (the
 * thing arrived instantly) and an absent one is the opposite claim. Before this
 * existed, `null`, `NaN` and `-1` all came out as `0 min`, so `impactCell` could
 * print "≈0 min = 3 other open PRs × 0 min current wait" from two nulls.
 */
export const UNKNOWN = '—';

/** True when the number a formatter was handed is absent rather than zero. */
function missing(value) {
  if (value === null || value === undefined || value === '') return true;
  return !Number.isFinite(Number(value));
}

const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];

export const pad = (n) => String(n).padStart(2, '0');

export function fmtDay(ms) {
  const d = new Date(ms);
  return `${d.getUTCDate()} ${MONTHS[d.getUTCMonth()]}`;
}

export function fmtDayYear(ms) {
  const d = new Date(ms);
  return `${d.getUTCDate()} ${MONTHS[d.getUTCMonth()]} ${d.getUTCFullYear()}`;
}

/** Roughly eleven months: past this a "28 Sep → 21 Nov" range can repeat a
 * month label and needs the year on both ends (prd/70 F-12). */
const MULTI_YEAR_SPAN = 335 * DAY;

/**
 * A day-granular span: "28 Sep → 21 Nov" inside one year, `"28 Sep 2021 →
 * 21 Nov 2026"` when the ends are in different years or the span is longer than
 * ~11 months (prd/70 F-12). A five-year store span printed without years read
 * like a 54-day autumn window.
 */
export function fmtDaySpan(start, end) {
  const a = new Date(start);
  const b = new Date(end);
  const multi = a.getUTCFullYear() !== b.getUTCFullYear()
    || Math.abs(end - start) > MULTI_YEAR_SPAN;
  return multi
    ? `${fmtDayYear(start)} → ${fmtDayYear(end)}`
    : `${fmtDay(start)} → ${fmtDay(end)}`;
}

export function fmtClock(ms) {
  const d = new Date(ms);
  return `${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}`;
}

/** ISO-ish stamp: "2026-11-15 16:05 UTC" (mono, comparable). */
export function fmtStamp(ms) {
  const d = new Date(ms);
  return `${d.getUTCFullYear()}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())} ` +
    `${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())} UTC`;
}

/** Compact absolute date for tables: "2026-09-15 09:34". */
export function fmtAbsolute(ms) {
  const d = new Date(ms);
  return `${d.getUTCFullYear()}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())} ` +
    `${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}`;
}

/** A timeframe in the top bar: day-granular only when the window is wide.
 *
 * prd/70 F-12: a range that crosses a year boundary (or spans more than ~11
 * months) carries the year on both ends, so `28 Sep → 21 Nov` can never mean
 * five years.
 */
export function fmtRange(start, end) {
  const span = end - start;
  const a = new Date(start);
  const b = new Date(end);
  const multi = a.getUTCFullYear() !== b.getUTCFullYear() || span > MULTI_YEAR_SPAN;
  if (span <= 45 * DAY) {
    const day = multi ? fmtDayYear : fmtDay;
    return `${day(start)} ${fmtClock(start)} → ${day(end)} ${fmtClock(end)}`;
  }
  return fmtDaySpan(start, end);
}

export function fmtTick(ms, step) {
  const d = new Date(ms);
  if (step >= DAY) return `${d.getUTCDate()} ${MONTHS[d.getUTCMonth()]}`;
  return `${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}`;
}

/** Duration from milliseconds of *business* time: "18 min", "4 h 20 min", "21 d 0 h".
 *
 * concepts.md §1: `d = h / 8`, so 168 business hours render as `21 d 0 h`
 * (four working weeks), not `7 d`. Never pass a wall-clock span here — use
 * `fmtCalendarDuration` so the label says "calendar".
 */
export function fmtDuration(ms) {
  const value = Number(ms);
  // an absent or negative span is not a fast one
  if (missing(ms) || value < 0) return UNKNOWN;
  if (value < MINUTE) return '0 min';
  const mins = Math.round(value / MINUTE);
  if (mins < 60) return `${mins} min`;
  const hours = Math.floor(mins / 60);
  if (hours < BUSINESS_HOURS_PER_DAY) {
    return `${hours} h${mins % 60 ? ` ${mins % 60} min` : ''}`;
  }
  const days = Math.floor(hours / BUSINESS_HOURS_PER_DAY);
  const rest = hours % BUSINESS_HOURS_PER_DAY;
  return `${days} d ${rest} h`;
}

/** Duration from hours (the analysis API's unit, already business hours). */
export function fmtHours(hours) {
  if (missing(hours)) return UNKNOWN;
  return fmtDuration(Number(hours) * HOUR);
}

/**
 * An elapsed **wall-clock** span: "3 h", "5 calendar days 4 h".
 *
 * concepts.md §1 / prd/35: a calendar day is not a `d`, so this formatter
 * spells the word out. The PR drawer and the timeline tooltips use it for the
 * time between two timestamps; business-hour durations use `fmtDuration`.
 */
export function fmtCalendarDuration(ms) {
  const value = Number(ms);
  if (missing(ms) || value < 0) return UNKNOWN;
  if (value < MINUTE) return '0 min';
  const mins = Math.round(value / MINUTE);
  if (mins < 60) return `${mins} min`;
  const hours = Math.floor(mins / 60);
  if (hours < 24) return `${hours} h${mins % 60 ? ` ${mins % 60} min` : ''}`;
  const days = Math.floor(hours / 24);
  const rest = hours % 24;
  // prd/63 V-B: a long wall-clock span is stated in whole calendar days. The
  // hour remainder on a 802-day lifecycle ("802 calendar days 1 h") mixed two
  // units in one sentence and added nothing; under a week the remainder stays.
  if (days >= 7) return `${days} calendar day${days === 1 ? '' : 's'}`;
  return `${days} calendar day${days === 1 ? '' : 's'}${rest ? ` ${rest} h` : ''}`;
}

/**
 * A whole number of elapsed **calendar** days ("92 calendar days").
 *
 * The one way a view renders a day count it holds in days (the aging row's
 * `calendar_days`): the letter `d` is a business day (concepts.md §1), and a
 * duration is never divided by 24 outside this file (prd/45 conformance).
 */
export function fmtCalendarDays(days) {
  if (missing(days)) return UNKNOWN;
  const value = Math.max(0, Math.round(Number(days)));
  return `${value} calendar day${value === 1 ? '' : 's'}`;
}

/** Elapsed wall-clock hours (the timeline's unit) as a calendar duration. */
export function fmtCalendarHours(hours) {
  if (missing(hours)) return UNKNOWN;
  return fmtCalendarDuration(Number(hours) * HOUR);
}

export function fmtAge(ms, now = Date.now()) {
  if (missing(ms) || missing(now)) return UNKNOWN;
  const delta = Math.max(0, Number(now) - Number(ms));
  if (delta < MINUTE) return 'just now';
  if (delta < HOUR) return `${Math.round(delta / MINUTE)} min ago`;
  if (delta < DAY) return `${Math.round(delta / HOUR)} h ago`;
  // wall clock: say "calendar", never the business-hour `d` (prd/35).
  // prd/63 F22: "3 calendar days ago" counts whole calendar dates, so 3 d 15 h
  // must not round up to 4. Under a week the remainder is stated too; past
  // that, whole calendar days are the readable fact.
  const days = Math.floor(delta / DAY);
  const rest = Math.round((delta - days * DAY) / HOUR);
  if (days < 7) {
    return `${days} calendar day${days === 1 ? '' : 's'}${rest ? ` ${rest} h` : ''} ago`;
  }
  return `${days} calendar days ago`;
}

export function fmtBucket(ms) {
  if (ms < HOUR) return `${Math.max(1, Math.round(ms / MINUTE))} min`;
  if (ms < DAY) return `${Math.round(ms / HOUR)} h`;
  const days = Math.round(ms / DAY);
  return `${days} calendar day${days === 1 ? '' : 's'}`;
}

/**
 * `1e21` reads back as "1e+21": `String` switches to exponent form at 10^21, and
 * a population is never written as a power. Expand it to digits.
 */
function expandExponent(value) {
  const text = String(value);
  const match = /^(-?)(\d)(?:\.(\d+))?e([+-]\d+)$/.exec(text);
  if (!match) return text;
  const [, sign, lead, fraction = '', exponent] = match;
  const digits = lead + fraction;
  const point = 1 + Number(exponent);
  if (point <= 0) return `${sign}0.${'0'.repeat(-point)}${digits}`;
  if (point >= digits.length) return `${sign}${digits}${'0'.repeat(point - digits.length)}`;
  return `${sign}${digits.slice(0, point)}.${digits.slice(point)}`;
}

/** Whole count with thousands separators: 76213 → "76,213" (prd/70 F-08/F-15). */
export function fmtCount(n) {
  if (missing(n)) return UNKNOWN;
  const value = Math.round(Number(n));
  const plain = Math.abs(value) >= 1e21 ? expandExponent(value) : String(value);
  return plain.replace(/\B(?=(\d{3})+(?!\d))/g, ',');
}

/** Honest compact notation: 20.4k, ≈5.9M, 3.1B, 1.4T. */
export function fmtCompact(n) {
  if (missing(n)) return UNKNOWN;
  const value = Number(n);
  const unit = (size, suffix) => `${(value / size).toFixed(1).replace(/\.0$/, '')}${suffix}`;
  if (Math.abs(value) >= 1e12) return unit(1e12, 'T');
  if (Math.abs(value) >= 1e9) return unit(1e9, 'B');
  if (Math.abs(value) >= 1e6) return unit(1e6, 'M');
  if (Math.abs(value) >= 1e4) return unit(1e3, 'k');
  return String(Math.round(value));
}

export const esc = (s) => String(s ?? '').replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));

/**
 * One Markdown table cell, in the dialect a pipe table actually has.
 *
 * A `|` ends a cell and a line break ends a row, so a value carrying either
 * used to reshape the copy: `a|b` in a repository name turned a 6-column row
 * into 7 cells, and a two-line name turned one row into two, dropping the rest
 * of the fields. GFM defines `\|` for a literal pipe and `<br>` for a line
 * break inside a cell, so a value with a newline stays one cell and parses back
 * to the same string.
 *
 * A leading `=`, `+`, `-` or `@` is left alone. GFM has no cell quoting to
 * neutralise it with, and the spreadsheet habit of prefixing an apostrophe would
 * corrupt a value a reader meant literally — the pipe is the dialect's problem,
 * the formula is the paste target's.
 *
 * A literal `<br>` in a value is the one string this cannot round-trip: GFM
 * has no escape for it, and rewriting it to an entity would print `&lt;br&gt;`
 * in every plain-text paste.
 */
export function mdCell(value) {
  return String(value ?? '')
    .replace(/\\/g, '\\\\')
    .replace(/\|/g, '\\|')
    .replace(/\r\n|\r|\n/g, '<br>');
}

/**
 * One Markdown table cell that is a link: `[DEMO-197](#ticket/DEMO-197)`.
 *
 * The label is data — a ticket key, a story title — so it takes `mdCell`'s
 * escapes. The destination takes them too, and not for symmetry: a GFM table
 * splits the row on an unescaped `|` before it parses the link, so a pipe in a
 * href ends the cell exactly as one in the label does. A plain key and a plain
 * path come back unchanged, so an export that printed the template verbatim
 * still prints it verbatim.
 */
export function mdLink(label, href) {
  return `[${mdCell(label)}](${mdCell(href)})`;
}

export function rgba(hex, alpha) {
  const n = parseInt(hex.slice(1), 16);
  return `rgba(${(n >> 16) & 255},${(n >> 8) & 255},${n & 255},${alpha})`;
}

/** The one sprint label every surface uses (prd/70 F-16).
 *
 * The store deliberately keeps no sprint **name** text (prd/02); the reducer
 * parses the team's `Sprint 352` / `S352` name into the closed integer
 * `sprint_no` at scrape time. So `S352` is the team's own number and
 * `S<sprint_id>` (e.g. `S4392`) is the honest fallback for a store scraped
 * before that attribute existed — the id is never dressed up as a number.
 *
 * Accepts a sprint row (`{sprint_no, sprint_id}`) or a bare id, so the strip,
 * the canvas bands, the carry-over rows and the lens line cannot disagree.
 */
export function sprintLabel(sprint) {
  const row = sprint != null && typeof sprint === 'object' ? sprint : null;
  const no = row ? row.sprint_no : null;
  const id = row ? row.sprint_id : sprint;
  if (typeof no === 'number' && Number.isFinite(no) && no >= 0) {
    return `S${Math.trunc(no)}`;
  }
  if (id == null || id === '') return '';
  const text = String(id);
  // An id that already carries the team's `S` prefix is printed as it is.
  // `S${'S1'}` used to answer "SS1": a label for a sprint no store holds, on the
  // strip, the canvas band and the ticket's membership list at once.
  return /^S\d+$/i.test(text) ? text : `S${text}`;
}

/** Human label for a handover endpoint id. */
export function whoLabel(id) {
  if (id === 'review') return 'review queue';
  if (id === 'author') return 'author';
  if (id === 'CI') return 'CI';
  if (id === 'ready') return 'ready to merge';
  if (id === 'calendar') return 'calendar';
  return id;
}
