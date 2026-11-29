/* The story Gantt (prd/84 §4.2): one component, three surfaces.
 *
 * The epic page draws one row per child story against calendar time: the eight
 * story segments in the ticket page's own colours, the censored tail hatched,
 * an absent boundary as a 1 px dotted line, the sprint bands behind it, the
 * plan band when the store has a target window, and a **now** line at the
 * snapshot. prd/85 reuses it with a sprint-day axis and the ticket page in
 * single-row form, so the API below is stable and documented:
 *
 *   GANTT_SPANS / GANTT_BOUNDARIES
 *       The one contract between the payload and the drawing: the nine
 *       boundary stamps of prd/84 and the eight spans between them, each with
 *       the SEGMENT_PHASE key that colours it (app/ticket.js).
 *
 *   orderRows(rows, mode = 'now')
 *       A new array, never a mutation. 'now' = open stories first by age in
 *       their current segment (oldest at the top), then done stories by close
 *       date; 'created', 'points' and 'state' are the other toggles.
 *
 *   ganttGeometry({rows, window, bands, now, plan, medians, axis, ...})
 *       Pure numbers: per-row y, the x/width of every span, the dotted
 *       boundary markers, the hatched tail, the plan band, the PR ticks, the
 *       axis ticks and the sprint bands. No DOM, no clock of its own: `now`
 *       is passed in (the store's snapshot), so the same inputs give the same
 *       geometry in a test and in the browser. `axis: {step, label}` overrides
 *       the tick step ('day' | 'week' | 'month', auto by span) and the label
 *       — prd/85's sprint-day axis is that option, not a fork.
 *
 *       Four **row options** are the sprint surface's, and are read only when
 *       the caller sets them (so the epic page's geometry does not change):
 *       `lead_in` (a stamp before the window → a grey lead-in at the left
 *       edge), `adopted_at` (the day the row joined the window → an adoption
 *       tick), `future` (hatch from `now` to the window's end) and `collapsed`
 *       (a finished row is one tick at its done day, not its whole history).
 *
 *   ganttMarkup(geometry, {from, to, title})
 *       One SVG (viewBox + role="img" + aria-label) with the row grid, the
 *       sprint bands, the now line and the plan bands. Below GANTT_SVG_ROWS
 *       (80) rows it draws them all; above it the caller passes the visible
 *       slice and the SVG states which slice it is (`data-window`,
 *       `data-total`) — rows are never silently dropped.
 *
 *   ganttText(geometry)
 *       The plain-text alternative: one sentence per row (key, state, current
 *       segment and age, assignee). The page puts it in a <details> list and in
 *       "Copy as Markdown"; a canvas or an SVG has no text for a screen reader.
 *
 *   scaleX(geometry, ms) / riskFor(row, medians)
 *       The two lookups the page needs outside the SVG (a hover crosshair, the
 *       now column's risk dot).
 *
 * Rules the PRD makes non-negotiable, enforced here rather than per view:
 *   - a missing boundary is a 1 px dotted line, never a zero-width bar and
 *     never an invented phase (the ticket page's old 74 px block, prd/83);
 *   - a censored tail is hatched and its tooltip says "no measured boundary
 *     after X";
 *   - a target window with only one end is a single edge marker, never a band
 *     from an invented bound;
 *   - colours come from SEGMENT_PHASE (app/ticket.js) — no second palette.
 *
 * Pure: no fetch, no DOM, no Date.now(). Everything is `node --test`-able.
 */

import { fmtCalendarDuration, fmtDay, fmtDayYear, fmtHours, esc } from './format.js';
import { SEGMENT_PHASE } from './ticket.js';
import { compareTicketKeys } from './keys.js';
import { rowLabel, titleEntry, titlePrefix } from './titles.js';

/** Below this many rows the SVG draws every row; above it, a virtual window. */
export const GANTT_SVG_ROWS = 80;
/** Row pitch in px, and the bar inside it. The now column uses the same pitch. */
export const GANTT_ROW_HEIGHT = 22;
export const GANTT_BAR_HEIGHT = 10;
/* prd/89 §D1 (ui-rules UI-1): the row label carries `KEY · title`, clipped.
 *
 * The **SVG width is fixed** — the card must not grow and the page must not
 * scroll — so the width the title needs comes out of the *plot*, not out of the
 * page. With titles off the gutter is the 112 px it always was (byte-identical
 * output); with titles on it grows to fit an 11-character key, the separator
 * and a readable fragment of the title.
 *
 * `.gantt-key` is 10.5 px monospace (~6.5 px per character) and starts at x=6:
 *   112 px → 16 characters   (the key alone)
 *   248 px → 37 characters   (`DEMO-567015 · 23 title characters…`)
 * The plot keeps ≥ 60 % of the SVG width: 1120 − 248 − 8 = 864 px = 77 %.
 * The SVG clips each label to the gutter as well, so a wider font cannot
 * overrun the plot. Every number is asserted in app/test/prd89-ui.test.mjs. */
export const GANTT_LABEL_WIDTH = 112;
/** ... and the gutter when a title is drawn beside the key (prd/89 follow-up). */
export const GANTT_LABEL_WIDTH_TITLED = 248;
export const GANTT_LABEL_CHARS = 16;
export const GANTT_LABEL_CHARS_TITLED = 37;
/** ~px per 10.5 px monospace character, used to prove the budget fits. */
export const GANTT_LABEL_CHAR_PX = 6.5;
/** The plot never shrinks below this share of the SVG width (prd/89). */
export const GANTT_PLOT_MIN_SHARE = 0.6;
/** The fewest title characters a titled label must show (prd/89 follow-up). */
export const GANTT_TITLE_MIN_CHARS = 14;
/** The band/tick strip above the first row, and the SVG's own width. */
export const GANTT_TOP = 30;
export const GANTT_WIDTH = 1120;

/** The nine boundary stamps, in lifecycle order (mirrors analysis/tickets.py). */
export const GANTT_BOUNDARIES = [
  'created', 'ready', 'sprint', 'started', 'pr_open', 'first_review',
  'approval', 'merged', 'done',
];

/**
 * The eight spans the payload can express, each with its SEGMENT_PHASE key.
 *
 * `pr_open` -> `first_review` is one span here: the epic payload keeps no
 * `reviewer_added` stamp, so the two review waits the ticket page separates
 * ("waiting for a reviewer" and "reviewer added → first review") are one
 * interval on this page. The label says so.
 */
export const GANTT_SPANS = [
  { key: 'created_ready', from: 'created', to: 'ready', label: 'created → ready' },
  { key: 'ready_sprint', from: 'ready', to: 'sprint', label: 'ready → sprint' },
  { key: 'sprint_in_progress', from: 'sprint', to: 'started', label: 'sprint → in progress' },
  { key: 'in_progress_pr_open', from: 'started', to: 'pr_open', label: 'in progress → PR open' },
  { key: 'pr_open_first_review', from: 'pr_open', to: 'first_review', label: 'PR open → first review' },
  { key: 'review_rounds', from: 'first_review', to: 'approval', label: 'first review → approval' },
  { key: 'final_approval_merge', from: 'approval', to: 'merged', label: 'approval → merged' },
  { key: 'merge_done', from: 'merged', to: 'done', label: 'merged → done' },
];

const MINUTE = 60 * 1000;
const HOUR = 60 * MINUTE;
const DAY = 24 * HOUR;
/** prd/57 §3: a cohort below this many items is not a benchmark. */
export const GANTT_MIN_RISK_N = 10;
/** A span narrower than this is a tick, not a phase. */
const MIN_BAR = 1;

/** Epoch ms from an ISO string / Date / number; null when there is no answer. */
export function ganttTs(value) {
  if (value == null || value === '') return null;
  if (typeof value === 'number') return Number.isFinite(value) ? value : null;
  const parsed = Date.parse(value);
  return Number.isFinite(parsed) ? parsed : null;
}

function num(value, fallback = 0) {
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : fallback;
}

function round1(value) {
  return Math.round(num(value) * 10) / 10;
}

/**
 * The `now` label's x, pulled inside the frame (UI-10).
 *
 * The label is `text-anchor="middle"` on the snapshot line. The line itself is
 * clamped to the frame, so a window that *ends* at the snapshot (the epic's
 * `quarter` zoom) puts the line at the right edge and the label hangs half its
 * width past it — measured at 1280: the label's right edge 1050 against a frame
 * that ends at 1048. Half the label's width plus the frame's own padding keeps
 * it inside without moving the line.
 */
export const GANTT_NOW_LABEL_PAD = 12;

export function nowLabelX(x, width) {
  const frame = num(width, 0);
  const at = num(x, 0);
  return round1(Math.max(0, Math.min(at, frame - GANTT_NOW_LABEL_PAD)));
}

function phaseOf(key) {
  return SEGMENT_PHASE[key] || { color: '', phase: 'waiting', label: key };
}

/** The label of a span: the Gantt's own (coarser) name, then the ticket's. */
export function spanLabel(key) {
  const span = GANTT_SPANS.find((item) => item.key === key);
  if (span) return span.label;
  return phaseOf(key).label;
}

/** The now-column phrase for one row: segment + age, or cycle + multiple. */
export function nowPhrase(row, { long = false } = {}) {
  const current = row.current || {};
  if (!row.censored) {
    const cycle = row.cycle_hours;
    const multiple = row.cycle_benchmark && row.cycle_benchmark.available
      ? row.cycle_benchmark.multiple : null;
    const base = cycle == null ? 'cycle not measured' : `cycle ${fmtHours(cycle)}`;
    if (multiple == null) return base;
    // The column is ~220 px: the short form fits every row; the long form is
    // the aria sentence, where the multiple must say what it is a multiple of.
    return long ? `${base} · ×${multiple} the cohort median` : `${base} · ×${multiple}`;
  }
  const age = current.hours == null ? '' : ` ${fmtHours(current.hours)}`;
  if (!current.segment) {
    return current.since ? `unmeasured for${age}` : 'unmeasured';
  }
  return `${spanLabel(current.segment)} for${age}`;
}

/**
 * Who owns a row, and which field said so (prd/84 §7b).
 *
 * `assignee` is the real one (prd/86). A pre-86 store has only `actor`, which is
 * "assignee or reporter", so it is named as that and never printed as an
 * assignee. `null` when the store cannot say.
 */
export function rowOwner(row) {
  if (!row) return null;
  // prd/86: with the split in the store, no assignee means unassigned -- the
  // actor is not promoted back into an owner.
  if (row.owner_kind) {
    return row.assignee ? { value: row.assignee, field: 'assignee' } : null;
  }
  if (row.assignee) return { value: row.assignee, field: 'assignee' };
  if (row.actor) return { value: row.actor, field: 'actor' };
  return null;
}

/**
 * The aria sentence for one row: a canvas/SVG has no text for a screen reader.
 * Shape: "DEMO-58511, open, in review for 3 d 0 h, assignee FuSu".
 */
export function rowSentence(row) {
  const owner = rowOwner(row);
  const who = owner
    ? `, ${owner.field === 'assignee' ? 'assignee' : 'actor (assignee or reporter)'} ${owner.value}`
    : '';
  const extra = row.censored ? ', no measured done boundary' : '';
  return `${row.key}, ${row.state || 'unknown state'}, ${nowPhrase(row, { long: true })}${who}${extra}`;
}

/**
 * The risk dot (prd/84 §4.2): in the active sprint **and** older in its current
 * segment than the cohort median for that segment. A median over fewer than
 * GANTT_MIN_RISK_N stories is not a benchmark, so it cannot raise a dot.
 */
export function riskFor(row, medians = {}) {
  if (!row || !row.active_sprint) return false;
  const segment = row.current && row.current.segment;
  if (!segment) return false;
  const entry = medians[segment];
  if (!entry || entry.median == null) return false;
  if (num(entry.n) < GANTT_MIN_RISK_N) return false;
  const hours = row.current.hours;
  return hours != null && num(hours) > num(entry.median);
}

/** The risk dot's tooltip, or '' when there is no dot. */
export function riskTitle(row, medians = {}) {
  if (!riskFor(row, medians)) return '';
  const entry = medians[row.current.segment];
  return `older in ${spanLabel(row.current.segment)} than the cohort median ` +
    `${fmtHours(entry.median)} over ${entry.n} completed stories`;
}

/** The tie-break every order uses: the key, so a sort is stable and explicit. */
function byKey(a, b) {
  return compareTicketKeys(a.key, b.key);
}

function nullLast(value) {
  return value == null ? Number.POSITIVE_INFINITY : value;
}

/**
 * The default order (prd/84 §4.2) and its three toggles.
 *
 * 'now' — open stories first, oldest current segment at the top (the chase
 * list), then done stories by close date (chronological: the left-to-right
 * order of the chart). A story with no measured age sorts below the measured
 * open ones, still above the done ones.
 */
export function orderRows(rows, mode = 'now') {
  const list = [...(rows || [])];
  const created = (row) => nullLast(ganttTs(row.created));
  const age = (row) => {
    const hours = row.current && row.current.hours;
    return hours == null ? null : num(hours);
  };
  if (mode === 'created') {
    return list.sort((a, b) => (created(a) - created(b)) || byKey(a, b));
  }
  if (mode === 'points') {
    return list.sort((a, b) => (num(b.points, -1) - num(a.points, -1))
      || (created(a) - created(b)) || byKey(a, b));
  }
  if (mode === 'state') {
    const rank = (row) => (row.censored || row.state === 'open' ? 0 : 1);
    return list.sort((a, b) => (rank(a) - rank(b))
      || (String(a.state || '').localeCompare(String(b.state || '')))
      || (created(a) - created(b)) || byKey(a, b));
  }
  const open = list.filter((row) => row.censored || row.state === 'open');
  const rest = list.filter((row) => !(row.censored || row.state === 'open'));
  open.sort((a, b) => {
    const ah = age(a);
    const bh = age(b);
    if (ah != null && bh == null) return -1;
    if (ah == null && bh != null) return 1;
    if (ah != null && bh != null && ah !== bh) return bh - ah;
    return created(a) - created(b) || byKey(a, b);
  });
  rest.sort((a, b) => (nullLast(ganttTs(a.closed)) - nullLast(ganttTs(b.closed)))
    || byKey(a, b));
  return [...open, ...rest];
}

/* The ticks: weekly for a window up to half a year, monthly beyond it. Both are
 * stated by the label, so no view has to guess which step it is looking at. */
const WEEKLY_TICKS_MAX = 190 * DAY;

function startOfWeek(ms) {
  const date = new Date(ms);
  const day = (date.getUTCDay() + 6) % 7;   // Monday = 0
  return Date.UTC(date.getUTCFullYear(), date.getUTCMonth(),
    date.getUTCDate() - day);
}

function startOfMonth(ms) {
  const date = new Date(ms);
  return Date.UTC(date.getUTCFullYear(), date.getUTCMonth(), 1);
}

function nextMonth(ms) {
  const date = new Date(ms);
  return Date.UTC(date.getUTCFullYear(), date.getUTCMonth() + 1, 1);
}

function axisTicks(from, to, step = null) {
  const ticks = [];
  if (step === 'day') {
    const start = Date.UTC(new Date(from).getUTCFullYear(),
      new Date(from).getUTCMonth(), new Date(from).getUTCDate());
    for (let at = start; at <= to; at += DAY) {
      if (at >= from) ticks.push(at);
    }
    return ticks;
  }
  const weekly = step ? step === 'week' : to - from <= WEEKLY_TICKS_MAX;
  if (weekly) {
    let at = startOfWeek(from);
    if (at < from) at += 7 * DAY;
    for (; at <= to; at += 7 * DAY) ticks.push(at);
  } else {
    let at = startOfMonth(from);
    if (at < from) at = nextMonth(at);
    while (at <= to) {
      ticks.push(at);
      at = nextMonth(at);
    }
  }
  return ticks;
}

/**
 * A geometry-safe window: the caller's, clamped to something drawable.
 *
 * A window whose ends are equal or inverted is not a chart, so the extent of
 * the rows (plus the snapshot) is used instead. The page owns the default
 * ("epic created → now + 2 weeks"); this only refuses to divide by zero.
 */
function safeWindow(window, rows, nowMs) {
  let from = ganttTs(window && window.from);
  let to = ganttTs(window && window.to);
  if (from != null && to != null && to > from) return { from, to };
  const stamps = [];
  for (const row of rows) {
    for (const name of GANTT_BOUNDARIES) {
      const value = ganttTs((row.boundaries || {})[name]);
      if (value != null) stamps.push(value);
    }
    const created = ganttTs(row.created);
    if (created != null) stamps.push(created);
  }
  if (nowMs != null) stamps.push(nowMs);
  const low = stamps.length ? Math.min(...stamps) : (nowMs || 0) - 30 * DAY;
  const high = stamps.length ? Math.max(...stamps) : (nowMs || 0) + DAY;
  from = low;
  to = high > low ? high : low + DAY;
  return { from, to };
}

/** The x of one timestamp (null when it is outside the plot or not a time). */
export function scaleX(geometry, ms) {
  if (!geometry || !geometry.scale) return null;
  const value = ganttTs(ms);
  if (value == null) return null;
  const { from, to, x0, x1 } = geometry.scale;
  if (!(to > from)) return x0;
  return x0 + ((value - from) / (to - from)) * (x1 - x0);
}

/** The segment hours the payload measured for a span, or null. */
function measuredHours(row, key) {
  const rows = (row.segments || []);
  const found = rows.find((segment) => segment && segment.key === key);
  return found && found.hours != null ? num(found.hours) : null;
}

/**
 * The numbers behind the drawing (no DOM).
 *
 * Options (all optional except `rows`):
 *   window   {from, to} — epoch ms or ISO; default = the rows' own extent
 *   bands    [{id, label, start, end, open}] — the sprint bands (page payload)
 *   now      epoch ms / ISO — the snapshot; the now line and every censored tail
 *   plan     {start, end} — the epic's own target window (a band, not a line)
 *   medians  {segment: {median, n}} — the cohort block the risk dot reads
 *   activeSprints  [ids] — unused by the drawing; kept for callers that filter
 *
 * Returns per row: y, the bar box, `segments` [{key, label, phase, color, x,
 * width, hours, title}], `missing` [{key, x, title}] (1 px dotted), `tail`
 * {x, width, title} | null (hatched), `plan` {x, width, single} | null,
 * `prs` [{x, width, kind, title}], `risk`, `aria`.
 */
export function ganttGeometry({
  rows = [], window = null, bands = [], now = null, plan = null,
  medians = {}, axis = {}, rowHeight = GANTT_ROW_HEIGHT,
  barHeight = GANTT_BAR_HEIGHT, labelWidth = null,
  width = GANTT_WIDTH, top = GANTT_TOP,
  titles = null, labelChars = null,
} = {}) {
  const list = rows || [];
  // prd/89 §D1: the shared title prefix is computed once over the *visible*
  // titles (a per-row prefix over one title strips nothing), then every row
  // label reads the same decision.
  const prefix = titlePrefix(list
    .map((row) => titleEntry(titles, row && row.key))
    .filter(Boolean));
  // The gutter spends *plot* width on the title, never page width: the SVG is
  // the same size with titles on and off, and the plot keeps ≥ 60 % of it.
  // A caller may pin `labelWidth` (a test, a future surface); otherwise the
  // gutter follows whether this chart has a title to draw at all.
  const titled = list.some((row) => Boolean(titleEntry(titles, row && row.key)));
  const wanted = labelWidth != null
    ? labelWidth
    : (titled ? GANTT_LABEL_WIDTH_TITLED : GANTT_LABEL_WIDTH);
  const gutter = Math.max(0, Math.min(wanted, Math.round(width * (1 - GANTT_PLOT_MIN_SHARE))));
  const budget = labelChars != null
    ? labelChars
    : (titled ? GANTT_LABEL_CHARS_TITLED : GANTT_LABEL_CHARS);
  const nowMs = ganttTs(now);
  const win = safeWindow(window, list, nowMs);
  const x0 = gutter;
  const x1 = Math.max(x0 + 40, width - 8);
  const scale = { from: win.from, to: win.to, x0, x1 };
  const at = (ms) => {
    const value = ganttTs(ms);
    if (value == null) return null;
    return x0 + ((value - win.from) / (win.to - win.from)) * (x1 - x0);
  };
  const clampX = (x) => Math.max(x0, Math.min(x1, x));
  const geometry = {
    width, top, rowHeight, barHeight, labelWidth: gutter, labelChars: budget,
    window: win, scale, now: null,
    rows: [], bands: [], axis: { ticks: [] },
  };

  if (nowMs != null) geometry.now = { ms: nowMs, x: clampX(at(nowMs)) };

  /* the axis: a tick is drawn only when it lands inside the plot. `axis.step`
   * is how prd/85 asks for a sprint-day axis; `axis.ticks` is how a caller
   * names the ticks itself (the sprint's day 1 is its start, not a midnight,
   * so an auto tick grid would begin at day 2); `axis.label` names one. */
  const explicit = Array.isArray(axis.ticks) && axis.ticks.length
    ? axis.ticks.map((ms) => ganttTs(ms)).filter((ms) => ms != null)
      .filter((ms) => ms >= win.from && ms <= win.to)
    : null;
  const ticks = explicit != null ? explicit : axisTicks(win.from, win.to, axis.step || null);
  geometry.axis = {
    step: axis.step || (win.to - win.from <= WEEKLY_TICKS_MAX ? 'week' : 'month'),
    ticks: ticks.map((ms, index) => ({
      ms,
      x: round1(at(ms)),
      label: typeof axis.label === 'function'
        ? String(axis.label(ms, index))
        : (index === 0 ? fmtDayYear(ms) : fmtDay(ms)),
    })),
  };

  /* the sprint bands, clipped to the window */
  geometry.bands = (bands || []).map((band) => {
    const start = ganttTs(band.start);
    const end = ganttTs(band.end);
    if (start == null || end == null || end <= start) return null;
    const left = clampX(at(start));
    const right = clampX(at(end));
    if (right - left < 0.5) return null;
    return {
      id: band.id, label: band.label, state: band.state, open: Boolean(band.open),
      x: round1(left), width: round1(right - left),
      labelVisible: Boolean(band.label) && right - left >= 44,
    };
  }).filter(Boolean);

  /* the epic's plan band: two ends are a band, one end is an edge marker */
  const planStart = ganttTs(plan && plan.start);
  const planEnd = ganttTs(plan && plan.end);
  if (planStart != null && planEnd != null && planEnd >= planStart) {
    const left = clampX(at(planStart));
    const right = clampX(at(planEnd));
    geometry.plan = {
      x: round1(left), width: round1(Math.max(MIN_BAR, right - left)), single: false,
    };
  } else if (planStart != null || planEnd != null) {
    geometry.plan = {
      x: round1(clampX(at(planStart != null ? planStart : planEnd))),
      width: MIN_BAR, single: true,
    };
  }

  geometry.rows = list.map((row, index) => {
    const y = top + index * rowHeight;
    const barY = y + (rowHeight - barHeight) / 2;
    const bounds = row.boundaries || {};
    const done = ganttTs(bounds.done);
    const censored = row.censored != null ? Boolean(row.censored) : done == null;
    // prd/89 §D1: `KEY · title`, clipped to the gutter the key always had.
    const label = rowLabel(row.key, titles, { budget, prefix });
    const out = {
      index, key: row.key, state: row.state || null,
      assignee: row.assignee || null,
      y, barY, barHeight,
      points: row.points == null ? null : num(row.points),
      done: !censored, censored,
      current: row.current || null,
      label: label.text,
      labelFull: label.full,
      hasTitle: label.hasTitle,
      risk: riskFor(row, medians),
      riskTitle: riskTitle(row, medians),
      segments: [], missing: [], tail: null, plan: null, prs: [],
    };

    /* prd/85 §7: three row markings the sprint-day axis needs and the calendar
     * axis does not. They are read only when the caller sets the field, so the
     * epic page's geometry is byte-identical:
     *   lead_in    — work that predates the window: a grey lead-in at the left
     *                edge (a marker, not a duration the axis cannot show);
     *   adopted_at — the day the row joined the window (the adoption tick);
     *   future     — the part after `now` is hatched, not a measured phase;
     *   collapsed  — a finished row is one tick, not its whole history. */
    const lead = ganttTs(row.lead_in);
    if (lead != null && lead < win.from) {
      out.leadIn = {
        x: round1(x0), width: 5,
        title: `work in this row predates the window — measured from ${fmtDayYear(lead)}`,
      };
    }
    const adopted = ganttTs(row.adopted_at);
    if (adopted != null) {
      out.adopted = {
        x: round1(clampX(at(adopted))),
        title: `joined this window at ${fmtDayYear(adopted)}`,
      };
    }
    if (row.future && nowMs != null && win.to > nowMs) {
      out.future = {
        x: round1(clampX(at(nowMs))),
        width: round1(Math.max(MIN_BAR, clampX(at(win.to)) - clampX(at(nowMs)))),
        title: 'after the snapshot — hatched, not a measured phase',
      };
    }
    if (row.collapsed && done != null) {
      out.doneTick = {
        x: round1(clampX(at(done))),
        title: `done ${fmtDayYear(done)}`,
      };
      out.aria = rowSentence({ ...row, censored: false });
      return out;
    }

    /* the spans: two measured boundaries make a bar; a zero span is a tick */
    let lastKnown = null;
    let lastName = null;
    for (const span of GANTT_SPANS) {
      const from = ganttTs(bounds[span.from]);
      const to = ganttTs(bounds[span.to]);
      if (from == null || to == null) continue;
      const left = clampX(at(from));
      const right = clampX(at(to));
      const phase = phaseOf(span.key);
      const widthPx = Math.max(MIN_BAR, right - left);
      out.segments.push({
        key: span.key,
        label: span.label,
        phase: phase.phase,
        color: phase.color,
        x: round1(left),
        width: round1(widthPx),
        zero: right <= left,
        hours: measuredHours(row, span.key),
        title: `${span.label} — ${fmtCalendarDuration(Math.max(0, to - from))} (calendar)`,
      });
    }

    /* absent boundaries: a 1 px dotted line where the row stops being measured */
    for (const name of GANTT_BOUNDARIES) {
      const value = ganttTs(bounds[name]);
      if (value != null) {
        if (lastKnown == null || value >= lastKnown) {
          lastKnown = value;
          lastName = name;
        }
        continue;
      }
      if (name === 'done') continue;      // the censored tail owns this answer
      const anchor = lastKnown != null ? lastKnown : ganttTs(row.created);
      out.missing.push({
        key: name,
        x: round1(clampX(anchor != null ? at(anchor) : x0)),
        title: `no ${name.replace(/_/g, ' ')} boundary in the store`,
      });
    }

    /* the censored tail: hatched from the last measured boundary to now */
    if (censored) {
      const anchor = lastKnown != null ? lastKnown : ganttTs(row.created);
      const end = nowMs != null ? nowMs : null;
      if (anchor != null && end != null && end > anchor) {
        const left = clampX(at(anchor));
        const right = clampX(at(end));
        if (right - left >= MIN_BAR) {
          out.tail = {
            x: round1(left),
            width: round1(right - left),
            title: `no measured boundary after `
              + `${String(lastName || 'created').replace(/_/g, ' ')} — hatched, not a phase`,
          };
        }
      }
    }

    /* the story's own target window (a thin band inside its row) */
    const rowStart = ganttTs(row.target_start);
    const rowEnd = ganttTs(row.target_end);
    if (rowStart != null && rowEnd != null && rowEnd > rowStart) {
      out.plan = { x: round1(clampX(at(rowStart))), width: round1(
        Math.max(MIN_BAR, clampX(at(rowEnd)) - clampX(at(rowStart)))), single: false };
    } else if (rowStart != null || rowEnd != null) {
      out.plan = { x: round1(clampX(at(rowStart != null ? rowStart : rowEnd))),
        width: MIN_BAR, single: true };
    }

    /* the PR ticks under the baseline: open hollow, merged filled, declined × */
    const prRows = ((row.prs && row.prs.rows) || []);
    for (const pr of prRows) {
      const opened = ganttTs(pr.opened);
      if (opened == null) continue;
      const closed = ganttTs(pr.merged) != null ? ganttTs(pr.merged) : ganttTs(pr.closed);
      const state = String(pr.state || '').toLowerCase();
      const kind = pr.censored ? 'open' : (state === 'merged' ? 'merged'
        : (state === 'declined' ? 'declined' : 'closed'));
      const end = closed != null ? closed : (nowMs != null ? nowMs : opened);
      const left = clampX(at(opened));
      const right = clampX(at(end));
      out.prs.push({
        number: pr.number,
        kind,
        x: round1(left),
        width: round1(Math.max(MIN_BAR, right - left)),
        title: `${pr.repo || 'PR'}#${pr.number} · ${num(pr.lines)} lines · ${kind}`,
      });
    }

    out.aria = rowSentence({ ...row, censored });
    return out;
  });

  geometry.height = top + list.length * rowHeight + 8;
  return geometry;
}

/** The hatch pattern id: one defs block per SVG, referenced by every tail. */
const HATCH_ID = 'gantt-hatch';
/** prd/89 §D1: the label gutter's clip, so an appended title cannot overrun it. */
const LABEL_CLIP_ID = 'gantt-label-clip';

function styleOf(color) {
  return color ? ` style="fill:${esc(color)}"` : '';
}

/**
 * The row window one SVG draws (prd/84: 80 rows), so a sibling column can
 * slice identically. `virtual` says the slice is smaller than the row list —
 * the caller must state it, never drop rows silently.
 */
export function ganttWindow(geometry, { from = 0, to = null } = {}) {
  const total = ((geometry && geometry.rows) || []).length;
  const start = Math.max(0, Math.min(total, Math.floor(num(from))));
  const end = to == null
    ? Math.min(total, start + GANTT_SVG_ROWS)
    : Math.max(start, Math.min(total, Math.floor(num(to))));
  return { from: start, to: end, total, virtual: total > (end - start) };
}

/**
 * One SVG for the geometry (prd/84 §4.2's "Rendering").
 *
 * `from`/`to` slice the rows for the virtualised case (> GANTT_SVG_ROWS). The
 * slice is not silent: `data-window`/`data-total` and the aria-label say which
 * rows are drawn, and the caller's spacer keeps the scroll height honest.
 *
 * Every interpolated value goes through `esc` — an SVG attribute is markup.
 */
export function ganttMarkup(geometry, {
  from = 0, to = null, title = 'story Gantt',
} = {}) {
  const all = (geometry && geometry.rows) || [];
  const win = ganttWindow(geometry, { from, to });
  const total = win.total;
  const rows = all.slice(win.from, win.to);
  /* The rows keep their absolute y (the caller's spacer uses the same pitch);
   * a virtual window starts the viewBox at the slice's top instead of moving
   * the rows, so a scroll never renumbers a row. */
  // The first window keeps the band/tick strip; a later one starts at its own
  // first row (the strip belongs to the top of the chart, not to every slice).
  const boxTop = win.from === 0 ? 0 : geometry.top + win.from * geometry.rowHeight;
  const boxHeight = win.from === 0
    ? geometry.top + rows.length * geometry.rowHeight + 8
    : Math.max(8, rows.length * geometry.rowHeight + 8);
  const sliced = win.virtual;
  const label = `${title} · ${total} row${total === 1 ? '' : 's'}`
    + (sliced ? `, showing ${win.from + 1}–${win.to}` : '')
    + ` · segments: ${GANTT_SPANS.map((span) => span.label).join(', ')}`;
  const parts = [];
  const y0 = geometry.top;
  const bottom = geometry.top + total * geometry.rowHeight;

  parts.push(`<svg class="gantt" viewBox="0 ${round1(boxTop)} ${round1(geometry.width)} ${round1(boxHeight)}"`
    + ` width="${round1(geometry.width)}" height="${round1(boxHeight)}"`
    + ` role="img" aria-label="${esc(label)}"`
    + ` data-window="${win.from}:${win.to}" data-total="${total}"`
    + ` data-offset="${round1(boxTop)}">`);
  parts.push(`<defs><pattern id="${HATCH_ID}" width="6" height="6" patternUnits="userSpaceOnUse"`
    + ` patternTransform="rotate(45)"><line class="gantt-hatch-line" x1="0" y1="0" x2="0" y2="6"/></pattern></defs>`);
  /* prd/89 §D1: with titles on, the row label is clipped to the gutter. The
   * clip is only emitted when a title is drawn, so titles-off markup is the
   * pre-89 string byte for byte. */
  const titled = rows.some((row) => row.hasTitle);
  if (titled) {
    parts.push(`<defs><clipPath id="${LABEL_CLIP_ID}" clipPathUnits="userSpaceOnUse">`
      + `<rect x="0" y="0" width="${round1(geometry.labelWidth)}" height="${round1(geometry.height)}"></rect>`
      + '</clipPath></defs>');
  }

  /* the sprint bands, behind everything */
  for (const band of geometry.bands || []) {
    parts.push(`<rect class="gantt-band${band.open ? ' open' : ''}" x="${band.x}" y="${y0 - 12}"`
      + ` width="${band.width}" height="${bottom - y0 + 12}"`
      + ` aria-hidden="true"></rect>`);
    if (band.labelVisible) {
      parts.push(`<text class="gantt-band-label" x="${round1(band.x + 4)}" y="${y0 - 16}">`
        + `${esc(band.label)}</text>`);
    }
  }

  /* the plan band: the epic's own target window (never a single invented line) */
  if (geometry.plan) {
    parts.push(`<rect class="gantt-plan${geometry.plan.single ? ' single' : ''}"`
      + ` x="${geometry.plan.x}" y="${y0 - 12}" width="${geometry.plan.width}"`
      + ` height="${bottom - y0 + 12}" aria-hidden="true"></rect>`);
  }

  /* the axis: ticks and labels above the first row */
  for (const tick of geometry.axis.ticks) {
    parts.push(`<line class="gantt-tick" x1="${tick.x}" y1="${y0 - 4}" x2="${tick.x}" y2="${bottom}"></line>`);
    parts.push(`<text class="gantt-tick-label" x="${round1(tick.x + 3)}" y="${y0 - 8}">${esc(tick.label)}</text>`);
  }

  /* the now line: the snapshot, stated once */
  if (geometry.now) {
    parts.push(`<line class="gantt-now" x1="${geometry.now.x}" y1="${y0 - 14}"`
      + ` x2="${geometry.now.x}" y2="${bottom}"></line>`);
    parts.push(`<text class="gantt-now-label" x="${nowLabelX(geometry.now.x, geometry.width)}"`
      + ` y="${y0 - 17}" text-anchor="middle">now</text>`);
  }

  for (const row of rows) {
    parts.push(`<g class="gantt-row" data-key="${esc(row.key)}" tabindex="0"`
      + ` aria-label="${esc(row.aria)}">`);
    parts.push(`<rect class="gantt-row-bg" x="0" y="${round1(row.y)}"`
      + ` width="${round1(geometry.width)}" height="${geometry.rowHeight}"></rect>`);
    // prd/89 §D1: the row label carries the title beside the key. `data-ticket`
    // is the key the one delegated popover is keyed by (prd/80), the `<title>`
    // child is the native tooltip, and the clip keeps the text inside the
    // gutter the key always had.
    const labelAttrs = row.hasTitle
      ? ` data-ticket="${esc(row.key)}" aria-label="${esc(row.labelFull)}"`
        + ` clip-path="url(#${LABEL_CLIP_ID})"`
      : '';
    parts.push(`<text class="gantt-key${row.hasTitle ? ' titled' : ''}" x="6"`
      + ` y="${round1(row.barY + row.barHeight - 2)}"${labelAttrs}>`
      + `${row.hasTitle ? `<title>${esc(row.labelFull)}</title>` : ''}`
      + `${esc(row.label)}</text>`);
    if (row.plan) {
      parts.push(`<rect class="gantt-row-plan${row.plan.single ? ' single' : ''}"`
        + ` x="${row.plan.x}" y="${round1(row.y + 2)}" width="${row.plan.width}"`
        + ` height="${round1(geometry.rowHeight - 4)}"></rect>`);
    }
    if (row.leadIn) {
      parts.push(`<rect class="gantt-lead-in" x="${row.leadIn.x}" y="${round1(row.barY)}"`
        + ` width="${row.leadIn.width}" height="${row.barHeight}">`
        + `<title>${esc(row.leadIn.title)}</title></rect>`);
    }
    if (row.future) {
      parts.push(`<rect class="gantt-future" x="${row.future.x}" y="${round1(row.barY)}"`
        + ` width="${row.future.width}" height="${row.barHeight}"`
        + ` fill="url(#${HATCH_ID})"><title>${esc(row.future.title)}</title></rect>`);
    }
    if (row.doneTick) {
      // a finished row is one green tick at its own close (prd/85 §7)
      parts.push(`<rect class="gantt-done-tick" x="${round1(row.doneTick.x - 2)}"`
        + ` y="${round1(row.y + 4)}" width="4" height="${round1(row.barHeight + 4)}">`
        + `<title>${esc(row.doneTick.title)}</title></rect>`);
    }
    if (row.adopted) {
      // the adoption tick: the day the row joined the sprint, above the bar
      parts.push(`<path class="gantt-adopted" d="M${round1(row.adopted.x - 3)} ${round1(row.y + 2)}`
        + ` L${round1(row.adopted.x + 3)} ${round1(row.y + 2)}`
        + ` L${round1(row.adopted.x)} ${round1(row.y + 7)} Z">`
        + `<title>${esc(row.adopted.title)}</title></path>`);
    }
    for (const segment of row.segments) {
      parts.push(`<rect class="gantt-seg phase-${esc(segment.phase)}${segment.zero ? ' zero' : ''}"`
        + ` data-segment="${esc(segment.key)}" data-key="${esc(row.key)}"`
        + ` x="${segment.x}" y="${round1(row.barY)}" width="${segment.width}"`
        + ` height="${row.barHeight}"${styleOf(segment.color)}>`
        + `<title>${esc(segment.title)}</title></rect>`);
    }
    for (const gap of row.missing) {
      parts.push(`<line class="gantt-missing" x1="${gap.x}" y1="${round1(row.barY - 2)}"`
        + ` x2="${gap.x}" y2="${round1(row.barY + row.barHeight + 2)}">`
        + `<title>${esc(gap.title)}</title></line>`);
    }
    if (row.tail) {
      parts.push(`<rect class="gantt-tail" x="${row.tail.x}" y="${round1(row.barY)}"`
        + ` width="${row.tail.width}" height="${row.barHeight}"`
        + ` fill="url(#${HATCH_ID})"><title>${esc(row.tail.title)}</title></rect>`);
    }
    for (const pr of row.prs) {
      parts.push(`<rect class="gantt-pr ${esc(pr.kind)}" data-pr="${esc(pr.number)}"`
        + ` data-key="${esc(row.key)}" x="${pr.x}" y="${round1(row.y + row.barHeight + 2)}"`
        + ` width="${pr.width}" height="2"><title>${esc(pr.title)}</title></rect>`);
    }
    parts.push('</g>');
  }

  parts.push('</svg>');
  return parts.join('');
}

/**
 * The text alternative (prd/84 §4.2's `<details>` list and "copy as Markdown").
 * One sentence per row, in the order the geometry holds them.
 */
export function ganttText(geometry) {
  const rows = (geometry && geometry.rows) || [];
  if (!rows.length) return 'no story rows';
  return rows.map((row) => row.aria).join('\n');
}

/** Sprint bands from the epic payload, in the shape ganttGeometry takes. */
export function sprintBandsFrom(payload) {
  return ((payload && payload.sprints) || []).map((band) => ({
    id: band.id,
    label: band.label,
    state: band.state,
    open: Boolean(band.open),
    start: band.start,
    end: band.end,
  }));
}

/** The zoom presets the epic page offers (prd/84 §4.2): epic / quarter / 30 d. */
export const GANTT_ZOOMS = ['epic', 'quarter', 'month'];

/**
 * The window a zoom preset asks for, from the epic's own dates and the
 * snapshot. `epic` is created → now + 2 weeks of slack; `quarter` is the last
 * 90 days; `month` the last 30. Pure numbers, ms.
 */
export function zoomWindow(zoom, { created = null, now = null } = {}) {
  const nowMs = ganttTs(now);
  const createdMs = ganttTs(created);
  if (nowMs == null) return null;
  if (zoom === 'quarter') return { from: nowMs - 90 * DAY, to: nowMs };
  if (zoom === 'month') return { from: nowMs - 30 * DAY, to: nowMs };
  const from = createdMs != null && createdMs < nowMs ? createdMs : nowMs - 90 * DAY;
  return { from, to: nowMs + 14 * DAY };
}
