/* The epic page (prd/84): one working unit, read as a whole.
 *
 * An epic is what a delivery manager manages, and the page used to be a stub:
 * a child table whose CYCLE column printed the identical censored "23 d 2 h"
 * for every open story, with no owner, sprint, risk or visual. This module
 * turns the one `/api/epic/{key}` payload into the page the PRD asks for:
 *
 *   epicHead           what it is, how big, who owns it, the plan window
 *   epicKpis           stories / points done, open, the oldest current wait
 *   epicGantt          the story Gantt (app/gantt.js) + the pinned now column
 *   epicExpanded       one row's boundary chips, inline under the chart
 *   epicDecomposition  the two bars (sum of story-hours vs the wall-clock span)
 *   epicBurnup         cumulative delivery, with a projection only when honest
 *   epicAtRisk         ranked by (in the active sprint) × age in the now segment
 *   epicGaps           merged-but-open and closed-without-merged-code
 *   epicReview         the review inset (rounds, PR size, first review)
 *   epicMarkup         the page, pure string building
 *   epicText           the Markdown/text export (the Gantt as sentences)
 *   portfolioMarkup    the Epics index table (prd/84 §4.1)
 *   troubleScore       the default portfolio sort: open points × oldest wait
 *
 * Honesty rules this module owns (prd/84 §7/§7b):
 *   - a pre-86 store (no assignee/owner_kind/target_*) renders no owner claim
 *     and no target band; a pre-87 store renders no dependency column. The gap
 *     is stated once, in the head, never as a dash per row;
 *   - every number carries its n;
 *   - no target line is drawn on the burn-up: the plan band is the target;
 *   - `why` in the at-risk table is the first clause of the store's own answer.
 *
 * Pure: no fetch, no DOM. `node --test` runs every branch against a fixture.
 */

import {
  fmtCalendarDays, fmtCalendarDuration, fmtCount, fmtDay, fmtHours, esc,
} from './format.js';
import { ticketHref, ticketLink } from './tickets.js';
import { SEGMENT_PHASE } from './ticket.js';
import { compareTicketKeys } from './keys.js';
import {
  crosshairReadoutMarkup, crosshairSentence, crosshairSvgMarkup,
} from './crosshair.js';
import {
  rowLabel, titleEntry, titleLabel, visibleTitlePrefix,
} from './titles.js';
import {
  GANTT_ROW_HEIGHT, GANTT_TOP, GANTT_ZOOMS, ganttGeometry, ganttMarkup,
  ganttText, ganttWindow, nowPhrase, orderRows, rowOwner, sprintBandsFrom,
  zoomWindow,
} from './gantt.js';

/* One rule for the shared prefix, in titles.js: this module re-exports it so
 * the epic's own call sites and tests keep their name. */
export { visibleTitlePrefix };

const HOUR = 60 * 60 * 1000;
const DAY = 24 * HOUR;

/** A key shaped like `PROJ-123` (the server's own key shape, prd/84 §4). */
const EPIC_KEY_RE = /^[A-Z][A-Z0-9_]{0,9}-\d{1,6}$/;

/**
 * The in-app route for one epic: `?view=epic&epic=KEY`.
 *
 * The portfolio row is a real link so it can be opened in a new tab; `base` is
 * the page URL `appBase()` builds (with `?tenant=`), so the link names the
 * dataset it came from like every other generated link.
 */
export function epicHref(key, base = '') {
  const clean = String(key || '').toUpperCase();
  if (!EPIC_KEY_RE.test(clean)) return '';
  const query = `view=epic&epic=${encodeURIComponent(clean)}`;
  if (!base) return `?${query}`;
  return `${base}${base.includes('?') ? '&' : '?'}${query}`;
}

/** An anchor for one epic (the portfolio row and any future deep link). */
export function epicLink(key, { base = '', cls = 'ticket-link' } = {}) {
  const href = epicHref(key, base);
  const clean = String(key || '').toUpperCase();
  if (!href) return `<span class="mono">${esc(key)}</span>`;
  return `<a class="${esc(cls)}" href="${esc(href)}" data-epic-open="${esc(clean)}"`
    + ` title="open the epic page for ${esc(clean)}">${esc(clean)}</a>`;
}

/** The PR-size cap the review inset reads against (prd/39's default). */
export const EPIC_SIZE_CAP = 400;
/** prd/89 §D2: the head's label budget — the page head is wide, not infinite. */
export const EPIC_HEAD_CHARS = 88;
/** prd/84 §4.4: a projection needs this many completed stories ... */
export const BURNUP_MIN_STORIES = 8;
/** ... and this much history. */
export const BURNUP_MIN_MS = 28 * DAY;
/** The burn-up's toggle order; stories are the default (points do not track time). */
export const BURNUP_MODES = ['stories', 'points'];
/** The at-risk table's rows. */
export const AT_RISK_LIMIT = 12;
/** UI-1: the at-risk id cell's label budget — 190 px, key + a title fragment. */
export const EPIC_ATRISK_CHARS = 22;
/** UI-1: an inverse-gap list item's label budget — one line beside its suffix. */
export const EPIC_GAP_CHARS = 40;
/** The portfolio's sortable columns; the default is the trouble score. */
export const PORTFOLIO_SORTS = ['trouble', 'wait', 'points', 'done', 'key'];
/**
 * The default direction per column (prd/89 §D6): a score reads "worst first",
 * a key reads "smallest number first". A click flips it; a second flip returns
 * to the default order, which the header's `title` says out loud.
 */
export const PORTFOLIO_DIRS = {
  trouble: 'desc', wait: 'desc', points: 'desc', done: 'desc', key: 'asc',
};

/**
 * prd/91 (UI-15) rule 2: the header's **short label** and its **full meaning**.
 * `done` is what fits in a 95 px column; `stories done / total stories` is what
 * the sort button's `title` and the header's `aria-label` say. EPIC/TITLE/STATE
 * are unchanged — they already fit.
 */
export const PORTFOLIO_HEADS = {
  key: { label: 'epic', full: 'epic' },
  done: { label: 'done', full: 'stories done / total stories' },
  points: { label: 'pts', full: 'points done / total points' },
  wait: { label: 'wait', full: 'oldest current wait' },
};

function num(value, fallback = 0) {
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : fallback;
}

function ts(value) {
  if (value == null || value === '') return null;
  if (typeof value === 'number') return Number.isFinite(value) ? value : null;
  const parsed = Date.parse(value);
  return Number.isFinite(parsed) ? parsed : null;
}

function share(part, whole) {
  if (!whole) return 0;
  return Math.max(0, Math.min(1, num(part) / num(whole)));
}

function pct(part, whole) {
  return `${Math.round(share(part, whole) * 100)}%`;
}

/** The segment label, from the one vocabulary (never a second palette/label). */
function segmentLabel(key) {
  const phase = SEGMENT_PHASE[key];
  return phase ? phase.label : String(key || '');
}

function segmentColor(key) {
  const phase = SEGMENT_PHASE[key];
  return phase ? phase.color : '';
}

/**
 * "the first clause of the ticket's own answer" (prd/84 §4.5).
 *
 * `why` is never a new sentence invented by this page: it is the store's own
 * finding, cut at its first clause (a semicolon or a full stop) so a table cell
 * holds it without a rewrite. Longer than 140 characters is truncated at a word
 * boundary with an ellipsis, so the cell never lies about being complete.
 */
export function firstClause(answer, limit = 140) {
  const text = String(answer == null ? '' : answer).trim();
  if (!text) return '';
  const match = text.match(/^(.+?)(?:[;.]\s|\.$|$)/);
  const clause = (match ? match[1] : text).trim();
  if (clause.length <= limit) return clause;
  const cut = clause.slice(0, limit);
  const space = cut.lastIndexOf(' ');
  return `${(space > 40 ? cut.slice(0, space) : cut).trim()}…`;
}

/** The sprint labels of one row, from the payload's band list. */
function sprintLabels(payload, ids) {
  const byId = new Map(((payload && payload.sprints) || []).map((band) => [Number(band.id), band]));
  return (ids || []).map((id) => {
    const band = byId.get(Number(id));
    return band && band.label ? band.label : `S${id}`;
  });
}

function ownerCell(epic) {
  if (!epic) return '';
  if (epic.assignee) {
    return `<span class="pill healthy" data-epic-owner="assignee"`
      + ` title="the epic's assignee (prd/86 split the two owners)">owner ${esc(epic.assignee)}</span>`;
  }
  if (epic.owner_kind) {
    // prd/86: the store says which of the two owners exists, and it is not an
    // assignee — so the honest word is "unassigned", with the reporter as
    // context. Never the reporter printed as the owner.
    const who = epic.reporter ? ` <span class="muted">reporter ${esc(epic.reporter)}</span>` : '';
    return `<span class="pill waiting" data-epic-owner="unassigned"`
      + ` title="no assignee on this epic; the store reports the reporter separately">unassigned</span>${who}`;
  }
  if (epic.actor) {
    // Pre-86 store: one field means "assignee or reporter". Say which fact it is.
    return `<span class="pill" data-epic-owner="actor"`
      + ` title="this store does not split assignee from reporter">owner (assignee or reporter) ${esc(epic.actor)}</span>`;
  }
  return '';
}

function targetCell(epic) {
  if (!epic) return '';
  const start = ts(epic.target_start);
  const end = ts(epic.target_end);
  if (start != null && end != null) {
    return `<span class="chip epic-target" data-epic-target="band"`
      + ` title="the epic's own target window (prd/86) — a band, not a forecast">`
      + `target ${esc(fmtDay(start))} → ${esc(fmtDay(end))}</span>`;
  }
  if (start != null || end != null) {
    // One end is one edge marker, never a band from an invented bound.
    const text = start != null ? `target from ${fmtDay(start)}` : `target to ${fmtDay(end)}`;
    return `<span class="chip epic-target" data-epic-target="edge"`
      + ` title="only one end of the target window is in the store">${esc(text)}</span>`;
  }
  return '';
}

/* ------------------------------------------------------------------ head -- */
/**
 * The epic's masthead: overline, key (and title), and the state/date line.
 *
 * UI-20/§6.11 (2026-12-01 QA): the owner/target line and the store's own gap
 * note are not identity — they are record prose, and above the Gantt they put
 * the plot 346 px down. `epicRecord` states them below the picture; `prose`
 * defaults on, so a caller that renders `epicHead` alone still gets the record.
 */
export function epicHead(payload, { titles = null, prose = true } = {}) {
  const epic = (payload && payload.epic) || {};
  const key = (payload && payload.key) || epic.key || '';
  const bits = [];
  if (epic.state) bits.push(String(epic.state));
  const created = ts(epic.created);
  if (created != null) bits.push(`created ${fmtDay(created)}`);
  const closed = ts(epic.closed);
  if (closed != null) bits.push(`closed ${fmtDay(closed)}`);
  const record = prose ? epicRecord(payload) : '';
  // prd/89 §D2 (UI-1): the head carries the title too — `DEMO-56715 · Extend
  // the loader`, clipped like every other key/title label. With titles off the
  // `<h2>` is the key alone, exactly as before.
  const prefix = visibleTitlePrefix(
    [...((payload && payload.stories) || []).map((row) => row.key), key], titles,
  );
  const label = rowLabel(key, titles, { budget: EPIC_HEAD_CHARS, prefix });
  const heading = label.hasTitle
    ? `<span class="epic-head-title" data-ticket="${esc(label.key)}"`
      + ` title="${esc(`${label.key} — ${label.summary}`)}">${esc(label.text)}</span>`
    : esc(key);
  return `<div class="epic-head">
    <span class="overline">EPIC</span>
    <h2 class="mono">${heading}</h2>
    ${bits.length ? `<p class="context">${esc(bits.join(' · '))}</p>` : ''}
    ${record}
  </div>`;
}

/**
 * The epic's record prose: owner/target, and the fields this store cannot
 * answer. Stated once (prd/84 §7b), below the Gantt that draws the rows they
 * qualify.
 */
export function epicRecord(payload) {
  const epic = (payload && payload.epic) || {};
  const owner = ownerCell(epic);
  const target = targetCell(epic);
  const notes = (payload && payload.notes) || {};
  const gaps = [];
  if (notes.owner) gaps.push(notes.owner);
  if (notes.target) gaps.push(notes.target);
  if (!owner && !target && !gaps.length) return '';
  return `${(owner || target)
    ? `<p class="context epic-record">${owner}${owner && target ? ' ' : ''}${target}</p>` : ''}`
    + `${gaps.length
      ? `<p class="clock-note epic-gap" data-epic-missing="${esc(gaps.length)}">${esc(gaps.join(' · '))}</p>`
      : ''}`;
}

/* ------------------------------------------------------------------ kpis -- */
export function epicKpis(payload) {
  const epic = (payload && payload.epic) || {};
  const rows = (payload && payload.stories) || [];
  const done = rows.filter((row) => !row.censored);
  const open = rows.filter((row) => row.censored);
  const pointsTotal = num(epic.points, rows.reduce((sum, row) => sum + num(row.points), 0));
  const pointsDone = num(epic.points_done,
    done.reduce((sum, row) => sum + num(row.points), 0));
  const oldest = open.reduce((worst, row) => {
    const hours = row.current && row.current.hours;
    return hours == null ? worst : Math.max(worst, num(hours));
  }, 0);
  const prs = rows.reduce((sum, row) => sum + num(row.prs && row.prs.count), 0);
  const items = [
    `<span class="kpi" data-kpi="stories"><b>${done.length}</b> of ${rows.length} stories done</span>`,
    `<span class="kpi" data-kpi="points"><b>${pointsDone}</b> of ${pointsTotal} points</span>`,
    `<span class="kpi" data-kpi="open"><b>${open.length}</b> open</span>`,
    oldest > 0
      ? `<span class="kpi" data-kpi="wait">oldest wait <b>${esc(fmtHours(oldest))}</b></span>`
      : `<span class="kpi" data-kpi="wait">no open wait</span>`,
    `<span class="kpi" data-kpi="prs"><b>${prs}</b> pull request${prs === 1 ? '' : 's'}</span>`,
  ];
  return `<div class="epic-kpis">${items.join('')}</div>`;
}

/* ----------------------------------------------------------------- gantt -- */
/** The window a zoom preset asks for, from the epic's own dates. */
export function epicWindow(payload, zoom = 'epic') {
  const epic = (payload && payload.epic) || {};
  return zoomWindow(zoom, { created: epic.created, now: payload && payload.snapshot });
}

/**
 * The Gantt block: the SVG plot and an HTML **now** column pinned beside it.
 *
 * The now column is the page's answer to "what do I chase" (prd/84 §4.2):
 * segment · age for an open row, cycle · multiple for a done one, the assignee,
 * and a risk dot when the row is in the active sprint and older than its
 * segment's cohort median. It is HTML, not SVG, so the text is real text; it
 * sits outside the plot's horizontal scroller, so it never scrolls away.
 */
export function epicGantt(payload, {
  order = 'now', zoom = 'epic', window = null, from = 0, to = null, titles = null,
  width = null,
} = {}) {
  const rows = orderRows((payload && payload.stories) || [], order);
  const geometry = ganttGeometry({
    rows,
    window: window || epicWindow(payload, zoom),
    bands: sprintBandsFrom(payload),
    now: payload && payload.snapshot,
    titles,
    plan: {
      start: (payload && payload.epic && payload.epic.target_start) || null,
      end: (payload && payload.epic && payload.epic.target_end) || null,
    },
    medians: (payload && payload.segment_medians) || {},
    // UI-10: the frame follows the pane main.js measured; 1120 otherwise.
    ...(width ? { width } : {}),
  });
  const slice = ganttWindow(geometry, { from, to });
  const visible = geometry.rows.slice(slice.from, slice.to);
  const total = geometry.rows.length;
  const svg = ganttMarkup(geometry, {
    from: slice.from, to: slice.to,
    title: `stories of ${payload && payload.key ? payload.key : 'this epic'}`,
  });
  const nowRows = rows.slice(slice.from, slice.to).map((row, index) => {
    const geo = visible[index] || {};
    const owner = rowOwner(row);
    const unassigned = !owner && row.owner_kind
      ? ' title="unassigned — the store splits the two owners and this story has none"'
      : '';
    const who = owner
      ? `<span class="${owner.field === 'assignee' ? '' : 'epic-now-actor'}"`
        + ` title="${esc(owner.field === 'assignee' ? 'assignee' : 'actor (assignee or reporter) — this store does not split them')}">`
        + `${esc(owner.value)}</span>`
      : `<span class="muted"${unassigned}>—</span>`;
    const risk = geo.risk
      ? `<span class="epic-now-risk" title="${esc(geo.riskTitle || '')}" aria-label="at risk">●</span>`
      : '<span class="epic-now-dot" aria-hidden="true"></span>';
    const sprint = row.active_sprint
      ? '<span class="pill waiting" title="in an active sprint">sprint</span>' : '';
    const phrase = nowPhrase(row);
    return `<div class="epic-now-row${row.censored ? '' : ' done'}" data-key="${esc(row.key)}"`
      + ` title="${esc(geo.aria || '')}" style="height:${GANTT_ROW_HEIGHT}px">`
      // UI-10 (2026-11-29 QA §3.7): the now-cell clips its own sentence with
      // `overflow: hidden`; the full phrase travels as the cell's `title`.
      + `<span class="epic-now-seg" title="${esc(phrase)}">${esc(phrase)}</span>${sprint}`
      + `<span class="epic-now-who">${who}</span>${risk}</div>`;
  }).join('');
  const head = `<div class="epic-now-head" style="height:${GANTT_TOP}px">`
    + '<span>now</span><span class="muted">segment · age · assignee</span></div>';
  const gapNote = slice.virtual
    ? `<p class="panel-note">showing rows ${slice.from + 1}–${slice.to} of ${total} in the SVG `
      + '(80-row budget); scroll the strip for the rest — no row is dropped from the text list below</p>'
    : '';
  if (!slice.virtual) {
    return `<div class="epic-gantt" data-rows="${total}" data-window="${slice.from}:${slice.to}">`
      + '<div class="epic-gantt-body">'
      + `<div class="epic-plot">${svg}</div>`
      + `<div class="epic-now">${head}${nowRows}</div>`
      + '</div></div>';
  }
  // Above the 80-row budget: the plot and the now column scroll together
  // vertically; the spacer is the full height, so the scrollbar is honest.
  const sliceTop = GANTT_TOP + slice.from * GANTT_ROW_HEIGHT;
  const space = GANTT_TOP + total * GANTT_ROW_HEIGHT;
  return `<div class="epic-gantt" data-rows="${total}" data-window="${slice.from}:${slice.to}">`
    + head
    + `<div class="epic-gantt-scroll" id="epic-gantt-scroll" tabindex="0"`
    + ` aria-label="story Gantt, ${total} rows — scrollable">`
    + `<div class="epic-gantt-space" style="height:${space}px">`
    + `<div class="epic-gantt-slice" style="top:${sliceTop}px">`
    + `<div class="epic-plot">${svg}</div>`
    + `<div class="epic-now">${nowRows}</div>`
    + '</div></div></div>'
    + gapNote
    + '</div>';
}

/** The toolbar: zoom presets and the ordering toggle (route-free state). */
export function epicToolbar({ order = 'now', zoom = 'epic' } = {}) {
  const zooms = GANTT_ZOOMS.map((id) => `<button type="button"`
    + ` class="chip${id === zoom ? ' on' : ''}"`
    + ` data-epic-zoom="${esc(id)}" aria-pressed="${id === zoom ? 'true' : 'false'}">`
    + `${esc(id === 'epic' ? 'epic' : (id === 'quarter' ? 'quarter' : 'last 30 days'))}</button>`).join('');
  const orders = [
    ['now', 'oldest now first'],
    ['created', 'created'],
    ['points', 'points'],
    ['state', 'state'],
  ].map(([id, label]) => `<button type="button" class="chip"`
    + ` data-epic-order="${esc(id)}" aria-pressed="${id === order ? 'true' : 'false'}">${esc(label)}</button>`).join('');
  return `<div class="toolbar epic-toolbar">
    <span class="legend-label">zoom</span><span class="seg">${zooms}</span>
    <span class="legend-label">order</span><span class="seg">${orders}</span>
    <span class="grow"></span>
    <button type="button" class="chip" id="epic-copy">Copy as Markdown</button>
  </div>`;
}

/** One row's boundary chips, inline under the chart (prd/84 §4.2 "row click"). */
export function epicExpanded(payload, key, { base = '', titles = null, prefix = null } = {}) {
  const rows = (payload && payload.stories) || [];
  const row = rows.find((item) => item.key === key);
  if (!row) return '';
  const segments = row.segments || [];
  const boundaries = row.boundaries || {};
  const chips = Object.keys(boundaries).map((name) => {
    const at = ts(boundaries[name]);
    return at == null
      ? `<span class="ticket-boundary missing mono" data-boundary="${esc(name)}"`
        + ` title="no ${esc(name.replace(/_/g, ' '))} boundary in the store">`
        + `<span class="k">${esc(name.replace(/_/g, ' '))}</span>missing</span>`
      : `<span class="ticket-boundary mono" data-boundary="${esc(name)}">`
        + `<span class="k">${esc(name.replace(/_/g, ' '))}</span>${esc(fmtDay(at))}</span>`;
  }).join('');
  const measured = segments.filter((segment) => segment.hours != null);
  const bars = measured.map((segment) => `<span class="ticket-seg-key">`
    + `<i style="background:${esc(segmentColor(segment.key))}"></i>`
    + `<span>${esc(segmentLabel(segment.key))}</span>`
    + ` <b>${esc(fmtHours(segment.hours))}</b></span>`).join('');
  // UI-1: the link below is title-mode `hover` — the key is already printed by
  // the `<span class="mono">` beside it, so an inline label here would read
  // "KEY KEY · title"; its tooltip still carries the summary.
  return `<div class="epic-row-detail" data-epic-row="${esc(key)}">
    <div class="epic-row-head">
      <span class="mono">${esc(key)}</span>
      ${ticketLink(key, { base, titleMap: titles, prefix })}
      <span class="muted">${esc(row.state || 'unknown state')}${row.censored ? ' · still open' : ''}</span>
      <button type="button" class="chip" data-epic-close="1" aria-label="close the row detail">×</button>
    </div>
    <div class="ticket-boundaries">${chips}</div>
    <div class="ticket-seg-legend">${bars || '<span class="muted">no measured segment for this story</span>'}</div>
  </div>`;
}

/* -------------------------------------------------------- decomposition -- */
/**
 * The two bars (prd/84 §4.3), deliberately unequal.
 *
 * Story hours overlap — one PR can serve two stories — so their sum is not the
 * elapsed time; showing both, with the overlap sentence, makes the difference
 * legible instead of a footnote. Every segment carries its n (stories with both
 * boundaries), and the wall-clock bar carries the epic's own span.
 */
export function epicDecomposition(payload) {
  const rows = (payload && payload.stories) || [];
  const epic = (payload && payload.epic) || {};
  const order = Object.keys(SEGMENT_PHASE);
  const totals = order.map((key) => {
    const measured = rows
      .map((row) => (row.segments || []).find((segment) => segment.key === key))
      .filter((segment) => segment && segment.hours != null);
    return {
      key,
      hours: measured.reduce((sum, segment) => sum + num(segment.hours), 0),
      n: measured.length,
    };
  }).filter((segment) => segment.hours > 0);
  const sumHours = totals.reduce((sum, segment) => sum + segment.hours, 0);
  const from = ts(epic.created) != null
    ? ts(epic.created)
    : rows.reduce((low, row) => {
      const created = ts(row.created);
      return created == null ? low : (low == null ? created : Math.min(low, created));
    }, null);
  const to = ts(epic.closed) || ts(payload && payload.snapshot);
  const span = from != null && to != null && to > from ? to - from : 0;
  const measuredStories = rows.filter((row) => (row.segments || [])
    .some((segment) => segment.hours != null)).length;
  if (!totals.length) {
    return `<section class="epic-panel" data-epic-decomp="0">
      <h2 class="policy-h">where the time went</h2>
      <p class="empty-row">no child story has two measured boundaries yet, so there is
        no segment to sum and no elapsed story time to compare</p></section>`;
  }
  const bar = totals.map((segment) => `<span class="epic-decomp-seg"`
    + ` data-segment="${esc(segment.key)}"`
    + ` style="flex:${Math.max(segment.hours, 0.01)} 1 0;${segmentColor(segment.key) ? `background:${esc(segmentColor(segment.key))}` : ''}"`
    + ` title="${esc(`${segmentLabel(segment.key)} — ${fmtHours(segment.hours)} over ${segment.n} stories`)}"></span>`)
    .join('');
  const legend = totals.map((segment) => `<span class="ticket-seg-key">`
    + `<i style="background:${esc(segmentColor(segment.key))}"></i>`
    + `<span>${esc(segmentLabel(segment.key))}</span>`
    + ` <b>${esc(fmtHours(segment.hours))}</b>`
    + ` <span class="muted">n=${segment.n}</span></span>`).join('');
  return `<section class="epic-panel" data-epic-decomp="${totals.length}">
    <h2 class="policy-h">where the time went</h2>
    <div class="epic-decomp">
      <div class="epic-decomp-row">
        <span class="epic-decomp-label">sum of story-hours</span>
        <div class="epic-bar" role="img" aria-label="sum of story-hours by segment">${bar}</div>
        <span class="epic-decomp-total">${esc(fmtHours(sumHours))} measured`
    + ` over ${measuredStories} stor${measuredStories === 1 ? 'y' : 'ies'}</span>
      </div>
      <div class="epic-decomp-row">
        <span class="epic-decomp-label">wall-clock epic span</span>
        <div class="epic-bar single"><span class="epic-decomp-seg flat" style="flex:1 1 0"></span></div>
        <span class="epic-decomp-total">${span ? esc(fmtCalendarDuration(span)) : 'not measured'}`
    + `${span ? ` · ${esc(fmtCount(Math.round(span / HOUR)))} h` : ''}</span>
      </div>
    </div>
    <div class="ticket-seg-legend epic-decomp-legend">${legend}</div>
    <p class="panel-note">the two bars disagree on purpose: story hours <b>overlap</b>
      (one pull request can serve two or three stories), so their sum is work, not
      elapsed time, and it can exceed the wall-clock span. Each segment shows the
      stories that measured it (n); a story with a missing boundary contributes to
      neither its segment nor the sum.</p>
  </section>`;
}

/* ------------------------------------------------------------- burn-up -- */
/**
 * A projection is honest only with ≥ 8 completed stories **and** ≥ 4 weeks of
 * history — the same rule `/api/forecast` applies (prd/84 §4.4). Below it the
 * tile says what it is missing instead of drawing a line.
 */
export function canProject(doneCount, spanMs) {
  return num(doneCount) >= BURNUP_MIN_STORIES && num(spanMs) >= BURNUP_MIN_MS;
}

/** Cumulative completion points: [{ms, count, points}] in close order. */
function cumulative(rows, mode) {
  const done = rows
    .map((row) => ({ ms: ts(row.closed), points: num(row.points), key: row.key }))
    .filter((item) => item.ms != null)
    .sort((a, b) => (a.ms - b.ms) || compareTicketKeys(a.key, b.key));
  let count = 0;
  let points = 0;
  return done.map((item) => {
    count += 1;
    points += item.points;
    // both units travel; `mode` only picks which one the chart reads
    return { ms: item.ms, count, points, stories: count };
  });
}

/**
 * The burn-up (prd/84 §4.4): cumulative delivery against time.
 *
 * No target line is drawn — the store has no epic due date and a target would
 * be an invention. The plan band on the Gantt is the target; here a dashed
 * "at this rate, done by …" appears only when the rule allows it, with its n
 * and the range of the intervals it came from.
 */
export function epicBurnup(payload, { mode = 'stories' } = {}) {
  const geometry = epicBurnupSeries(payload, mode);
  const { rows, series, now, total, last, span } = geometry;
  const done = rows.filter((row) => ts(row.closed) != null);
  const intervals = [];
  for (let index = 1; index < series.length; index += 1) {
    intervals.push(series[index].ms - series[index - 1].ms);
  }
  const sorted = [...intervals].sort((a, b) => a - b);
  const median = sorted.length
    ? sorted[Math.floor(sorted.length / 2)] : null;
  const remaining = Math.max(0, total - last);
  const allowed = canProject(done.length, span);
  const head = `<section class="epic-panel epic-burnup" data-epic-burnup="${esc(mode)}"`
    + ` data-allowed="${allowed ? 'true' : 'false'}" data-n="${done.length}">`
    + `<h2 class="policy-h">burn-up · cumulative ${esc(mode)}</h2>`
    + `<div class="seg epic-burnup-toggle" role="group" aria-label="burn-up unit">`
    + BURNUP_MODES.map((id) => `<button type="button" class="chip"`
      + ` data-epic-burnup-mode="${esc(id)}" aria-pressed="${id === mode ? 'true' : 'false'}">`
      + `${esc(id)}</button>`).join('')
    + `</div>`;
  if (!series.length) {
    return `${head}<p class="empty-row">no child story has a close date yet, so there `
      + `is no delivery to accumulate</p>`
      + `<p class="panel-note">the default is <b>stories</b>: points do not track time `
      + `in this store, which is why the toggle says so rather than picking points.</p></section>`;
  }
  let projection = '';
  if (allowed && median != null && remaining > 0) {
    const eta = now + median * remaining;
    projection = `<p class="epic-projection" data-epic-projection="${esc(eta)}">`
      + `at this rate, done by <b>${esc(fmtDay(eta))}</b> — the median gap between `
      + `completions is ${esc(fmtCalendarDuration(median))}, from ${sorted.length} `
      + `interval${sorted.length === 1 ? '' : 's'} `
      + `(${esc(fmtCalendarDuration(sorted[0]))}–${esc(fmtCalendarDuration(sorted[sorted.length - 1]))}), `
      + `${remaining} ${esc(mode)} left.</p>`;
  } else if (remaining === 0) {
    projection = '<p class="epic-projection">complete — nothing left to project.</p>';
  } else {
    projection = '<p class="epic-projection" data-epic-projection="none">'
      + `not enough history to project: ${done.length} completed `
      + `stor${done.length === 1 ? 'y' : 'ies'} over ${esc(fmtCalendarDuration(span))}; `
      + `the rule needs ${BURNUP_MIN_STORIES} stories and `
      + `${esc(fmtCalendarDays(BURNUP_MIN_MS / DAY))}.</p>`;
  }
  const chartPoints = epicBurnupPoints(series, { mode, total });
  return `${head}${burnupChart(geometry, chartPoints)}${epicBurnupText(chartPoints)}${projection}
    <p class="panel-note">no target line is drawn: the store has no epic due date, and `
    + `the plan window on the Gantt is the target. The default is <b>stories</b> — points `
    + `do not track time in this store (r ≈ −0.05), so the toggle says why.</p></section>`;
}

/**
 * The epic's plotted series, its window and its total, in one place: the chart,
 * the hit targets and the crosshair all read it, so they cannot drift.
 */
export function epicBurnupSeries(payload, mode = 'stories') {
  const rows = (payload && payload.stories) || [];
  const epic = (payload && payload.epic) || {};
  const series = cumulative(rows, mode);
  const from = ts(epic.created) != null ? ts(epic.created)
    : series.length ? series[0].ms : null;
  const now = ts(payload && payload.snapshot);
  const start = from != null ? from : (series.length ? series[0].ms : null);
  const end = now != null && start != null && now > start ? now
    : (series.length ? series[series.length - 1].ms : start);
  const total = mode === 'points'
    ? num(epic.points, rows.reduce((sum, row) => sum + num(row.points), 0))
    : rows.length;
  const last = series.length ? series[series.length - 1][mode] : 0;
  const span = from != null && now != null && now > from ? now - from : 0;
  return { rows, epic, series, from, now, start, end, total, last, span, mode };
}

/** The epic chart's frame, in viewBox units (prd/90: the crosshair's plot rect). */
export const EPIC_BURNUP_FRAME = Object.freeze({
  width: 520, height: 120, left: 34, right: 510, top: 8, bottom: 102,
});

/** The epic chart's x/y mapping — the same one the crosshair snaps in. */
export function epicBurnupFrame(geometry) {
  const frame = EPIC_BURNUP_FRAME;
  const span = Math.max(1, geometry.end - geometry.start);
  const yMax = Math.max(1, num(geometry.total));
  const x = (ms) => frame.left
    + ((ms - geometry.start) / span) * (frame.right - frame.left);
  const y = (value) => frame.bottom - (num(value) / yMax) * (frame.bottom - frame.top);
  return { frame, x, y };
}

/**
 * The points the epic burn-up plots (prd/89 §D5, ui-rules UI-3/UI-14): one
 * record per cumulative completion, with the sentence its hit target, text line
 * and crosshair readout share.
 *
 * The epic has no scope line — its total is the story (or point) count — so the
 * readout is `27 Nov · 38 of 61 stories` rather than the sprint's scope sentence.
 */
export function epicBurnupPoints(series, { mode = 'stories', total = 0 } = {}) {
  const list = series || [];
  return list.map((item) => {
    const done = num(item[mode]);
    const values = [{ id: 'done', label: null, value: done, of: num(total), unit: mode }];
    return {
      ms: item.ms,
      done,
      total: num(total),
      mode,
      values,
      // prd/90: the one formatter, shared with `crosshairReadout`.
      text: crosshairSentence(item.ms, values),
    };
  });
}

/** A small inline SVG step chart; no axes library, no DOM. */
function burnupChart(geometry, points = []) {
  const { series, total, mode, last } = geometry;
  const { frame, x, y } = epicBurnupFrame(geometry);
  const { width, height, left, right, top, bottom } = frame;
  const poly = [`${left},${y(0)}`];
  for (const item of series) poly.push(`${x(item.ms)},${y(item[mode])}`);
  poly.push(`${x(geometry.end)},${y(last)}`);
  // prd/89 §D5: one invisible, focusable hit target per plotted point, so the
  // chart's values are reachable by hover *and* by keyboard.
  const hits = points.map((point, index) => `<circle class="epic-burnup-hit"`
    + ` data-burnup-point="${index}" cx="${x(point.ms).toFixed(1)}"`
    + ` cy="${y(point.done).toFixed(1)}" r="9" fill="transparent"`
    + ` pointer-events="all" tabindex="0" role="img"`
    + ` aria-label="${esc(point.text)}"><title>${esc(point.text)}</title></circle>`).join('');
  // prd/90 (UI-14): the crosshair layer and the one overlay over the plot rect.
  const lastPoint = points.length ? points[points.length - 1] : null;
  const crosshair = crosshairSvgMarkup({
    plot: frame,
    series: [{ id: 'done', color: 'var(--series-default)' }],
    last: lastPoint
      ? { x: x(lastPoint.ms), y: y(lastPoint.done), color: 'var(--series-default)' }
      : null,
    label: `cumulative ${mode}: ${points.length} points. Move the pointer over the `
      + 'plot, or focus it and use the arrow keys, to read a point.',
    describedBy: 'epic-burnup-readout',
  });
  const svg = `<svg class="epic-burnup-svg" data-crosshair-svg="epic"`
    + ` viewBox="0 0 ${width} ${height}" width="100%" height="${height}" role="img"`
    + ` aria-label="cumulative ${esc(mode)} delivered: ${num(last)} of ${total}">`
    + `<line class="burnup-axis" x1="${left}" y1="${bottom}" x2="${right}" y2="${bottom}"></line>`
    + `<line class="burnup-axis" x1="${left}" y1="${top}" x2="${left}" y2="${bottom}"></line>`
    + `<polyline class="burnup-line" points="${poly.join(' ')}"></polyline>`
    + `${hits}`
    + `<text class="burnup-label" x="${left}" y="${height - 4}">${esc(fmtDay(geometry.start))}</text>`
    + `<text class="burnup-label" x="${right}" y="${height - 4}" text-anchor="end">${esc(fmtDay(geometry.end))}</text>`
    + `<text class="burnup-label" x="2" y="${top + 8}">${esc(String(total))}</text>`
    + `${crosshair}`
    + '</svg>';
  return `<div class="crosshair-chart" data-crosshair-chart="epic">${svg}`
    + `${crosshairReadoutMarkup('epic-burnup-readout')}</div>`;
}

/**
 * The crosshair's samples for the epic burn-up (prd/90): one per plotted
 * completion, with the chart's own x/y mapping. main.js wires it after the HTML
 * is in the document, so scrubbing never re-renders the SVG.
 */
export function epicBurnupCrosshair(payload, { mode = 'stories' } = {}) {
  const geometry = epicBurnupSeries(payload, mode);
  const { frame, x, y } = epicBurnupFrame(geometry);
  const points = epicBurnupPoints(geometry.series, { mode, total: geometry.total });
  const samples = points.map((point, index) => ({
    index,
    at: point.ms,
    x: x(point.ms),
    values: point.values.map((value) => ({
      ...value, y: y(value.value), color: 'var(--series-default)',
    })),
  }));
  return { plot: frame, samples };
}

/** The epic burn-up as text: one line per plotted point (prd/89 §D5). */
export function epicBurnupText(points) {
  const list = points || [];
  return `<details class="epic-burnup-text" data-burnup-lines="${list.length}">
    <summary>the burn-up as text · ${list.length} point${list.length === 1 ? '' : 's'}</summary>
    <pre class="mono">${list.map((point) => esc(point.text)).join('\n')}</pre>
  </details>`;
}

/* --------------------------------------------------------------- at risk -- */
/**
 * The at-risk table (prd/84 §4.5): ranked by (in the active sprint) × age in
 * the current segment. `why` is the first clause of the store's own answer,
 * never a sentence invented here, and there is **no `blocks` column**: issue
 * links exist in the store but the customer for them is a later unit.
 */
export function epicAtRisk(payload, { base = '', titles = null, prefix = null } = {}) {
  const rows = (payload && payload.stories) || [];
  const open = rows
    .filter((row) => row.censored)
    .map((row) => {
      const current = row.current || {};
      const hours = current.segment ? num(current.hours) : 0;
      return { row, hours, score: (row.active_sprint ? 1 : 0) * hours };
    })
    .sort((a, b) => (b.score - a.score) || (b.hours - a.hours)
      || compareTicketKeys(a.row.key, b.row.key));
  if (!open.length) {
    return `<section class="epic-panel epic-atrisk" data-epic-atrisk="0">
      <h2 class="policy-h">what to chase</h2>
      <p class="empty-row">no open child story, so there is nothing to chase on this epic</p>
    </section>`;
  }
  const shown = open.slice(0, AT_RISK_LIMIT);
  const body = shown.map(({ row, hours }) => {
    const current = row.current || {};
    const owner = rowOwner(row);
    const label = current.segment ? segmentLabel(current.segment) : 'unmeasured';
    const why = firstClause(row.answer);
    const sprints = sprintLabels(payload, row.sprints);
    const last = ts(row.last_event);
    // UI-1: title-mode `inline` — this 190 px cell holds the key alone, so the
    // label is `KEY · title` and the cell's own ellipsis clips the tail.
    return `<tr data-key="${esc(row.key)}" class="row">`
      + `<td class="c-id">${ticketLink(row.key, {
        base, titles: 'inline', budget: EPIC_ATRISK_CHARS, titleMap: titles, prefix,
      })}</td>`
      + `<td class="c-phase">${esc(label)}</td>`
      + `<td class="c-dur num">${current.segment ? esc(fmtHours(hours)) : '—'}</td>`
      // prd/86: one owner rule for the whole page. Before the split reaches the
      // store there is only `actor` (assignee or reporter); after it, no
      // assignee means unassigned and the reporter is never promoted.
      + `<td class="c-who"${owner ? ` title="${esc(owner.field === 'assignee' ? 'assignee' : 'actor (assignee or reporter) — this store does not split them')}"` : ''}>${owner ? esc(owner.value) : (row.owner_kind ? 'unassigned' : '—')}</td>`
      + `<td class="c-sprint">${esc(sprints.join(', ') || '—')}</td>`
      + `<td class="c-why">${esc(why || '—')}</td>`
      + `<td class="c-since">${last == null ? '—' : esc(fmtDay(last))}</td></tr>`;
  }).join('');
  return `<section class="epic-panel epic-atrisk" data-epic-atrisk="${open.length}">
    <h2 class="policy-h">what to chase · ${open.length} open</h2>
    <table class="table compact epic-atrisk-table">
      <thead><tr><th class="c-id">story</th><th class="c-phase">now</th>
        <th class="c-dur num">age</th><th class="c-who">assignee</th>
        <th class="c-sprint">sprint</th><th class="c-why">why</th>
        <th class="c-since">last event</th></tr></thead>
      <tbody>${body}</tbody></table>
    ${open.length > shown.length
      ? `<p class="panel-note">the ${shown.length} oldest of ${open.length} — the Gantt lists every row</p>`
      : ''}
    <p class="panel-note">ranked by (in the active sprint) × age in the current segment;
      &ldquo;why&rdquo; is the first clause of the ticket's own answer, not a new finding.</p>
  </section>`;
}

/* ------------------------------------------------------------------ gaps -- */
/**
 * The two inverse gaps (prd/84 §4.6): progress reads worse than shipped code,
 * and code is not the only thing a Done story delivered — both, with their
 * lists, so the page never quietly rounds "done" to "delivered".
 */
export function epicGaps(payload, { base = '', titles = null, prefix = null } = {}) {
  const rows = (payload && payload.stories) || [];
  const mergedOpen = rows.filter((row) => row.censored && num(row.prs && row.prs.merged) > 0);
  // prd/84 §4.6: a done story with **no merged PR** — including one with no PR
  // at all, which is the strongest case of "done is not the whole delivery".
  const closedUnmerged = rows.filter((row) => !row.censored
    && num(row.prs && row.prs.merged) === 0);
  const list = (items) => (items.length
    ? items.map((row) => {
      const count = num(row.prs && row.prs.count);
      const merged = num(row.prs && row.prs.merged);
      // UI-1: title-mode `inline` — a gap list item is the key, a suffix and a
      // whole column of room, so the title goes in the label (one line, capped).
      return `<li>${ticketLink(row.key, {
        base, titles: 'inline', budget: EPIC_GAP_CHARS, titleMap: titles, prefix,
      })}`
        + `<span class="muted"> · ${esc(row.state || 'unknown')} · `
        + `${count === 0 ? 'no PR names it' : `${merged} merged of ${count} PRs`}</span></li>`;
    }).join('')
    : '<li class="muted">none</li>');
  return `<section class="epic-panel epic-gaps" data-epic-gaps="${mergedOpen.length + closedUnmerged.length}">
    <h2 class="policy-h">the two inverse gaps</h2>
    <div class="epic-gap-cols">
      <div class="epic-gap-col" data-epic-gap="merged-open">
        <h3>merged but not closed · ${mergedOpen.length}</h3>
        <p class="panel-note">the code shipped and the story is still open, so progress reads worse than it is</p>
        <ul>${list(mergedOpen)}</ul>
      </div>
      <div class="epic-gap-col" data-epic-gap="closed-unmerged">
        <h3>closed without merged code · ${closedUnmerged.length}</h3>
        <p class="panel-note">the story is done and no PR of it merged, so &ldquo;done&rdquo; is not the whole delivery</p>
        <ul>${list(closedUnmerged)}</ul>
      </div>
    </div>
  </section>`;
}

/* ---------------------------------------------------------------- review -- */
function median(values) {
  const sorted = values.map((value) => num(value)).filter((value) => Number.isFinite(value))
    .sort((a, b) => a - b);
  if (!sorted.length) return null;
  const middle = Math.floor(sorted.length / 2);
  return sorted.length % 2 ? sorted[middle] : (sorted[middle - 1] + sorted[middle]) / 2;
}

/**
 * The review inset (prd/84 §4.7): rounds per PR, PR size against the cap,
 * median first review, the epic's mean multiple of the cohort. Every number
 * carries its n — "twice the team's churn" is visible, not asserted.
 */
export function epicReview(payload, { sizeCap = EPIC_SIZE_CAP } = {}) {
  const rows = (payload && payload.stories) || [];
  const prs = rows.flatMap((row) => (row.prs && row.prs.rows) || []);
  if (!prs.length) {
    return `<section class="epic-panel epic-review" data-epic-review="0">
      <h2 class="policy-h">review</h2>
      <p class="empty-row">no pull request names a child story, so there is no review churn to read</p>
    </section>`;
  }
  const rounds = { 0: 0, 1: 0, 2: 0, 3: 0, '4+': 0 };
  for (const pr of prs) {
    const value = num(pr.rounds);
    if (value >= 4) rounds['4+'] += 1;
    else rounds[value] += 1;
  }
  const maxRounds = Math.max(1, ...Object.values(rounds));
  const histogram = Object.entries(rounds).map(([label, count]) => `<div class="epic-hist-row">`
    + `<span class="epic-hist-label">${esc(label)}</span>`
    + `<span class="epic-hist-bar" style="width:${Math.round((count / maxRounds) * 100)}%"></span>`
    + `<span class="epic-hist-n">${count}</span></div>`).join('');
  const sizes = prs.map((pr) => num(pr.lines)).filter((value) => value > 0);
  const sizeMedian = median(sizes);
  const overCap = sizes.filter((value) => value > sizeCap).length;
  const reviews = prs.map((pr) => pr.first_review_hours)
    .filter((value) => value != null);
  const reviewMedian = median(reviews);
  const multiples = rows
    .map((row) => (row.cycle_benchmark && row.cycle_benchmark.available
      ? num(row.cycle_benchmark.multiple) : null))
    .filter((value) => value != null && value > 0);
  const meanMultiple = multiples.length
    ? multiples.reduce((sum, value) => sum + value, 0) / multiples.length : null;
  return `<section class="epic-panel epic-review" data-epic-review="${prs.length}">
    <h2 class="policy-h">review · ${prs.length} pull request${prs.length === 1 ? '' : 's'}</h2>
    <div class="epic-review-grid">
      <div class="epic-review-cell" data-review="rounds">
        <span class="overline">rounds per PR</span>
        ${histogram}
      </div>
      <div class="epic-review-cell" data-review="size">
        <span class="overline">PR size vs the ${sizeCap}-line cap</span>
        <p class="epic-review-number">${sizeMedian == null ? '—' : esc(fmtCount(Math.round(sizeMedian)))}<span class="muted"> median lines · n=${sizes.length}</span></p>
        <p class="panel-note">${overCap} of ${sizes.length} over the cap</p>
      </div>
      <div class="epic-review-cell" data-review="first-review">
        <span class="overline">median first review</span>
        <p class="epic-review-number">${reviewMedian == null ? '—' : esc(fmtHours(reviewMedian))}<span class="muted"> · n=${reviews.length}</span></p>
      </div>
      <div class="epic-review-cell" data-review="cohort">
        <span class="overline">vs the cohort median</span>
        <p class="epic-review-number">${meanMultiple == null ? '—'
    : `×${esc(meanMultiple.toFixed(2))}`}<span class="muted"> mean cycle multiple · n=${multiples.length}</span></p>
      </div>
    </div>
  </section>`;
}

/* ------------------------------------------------------------ text export -- */
/** The Gantt as sentences, plus the one-line state of the epic. */
export function epicText(payload, { order = 'now', zoom = 'epic' } = {}) {
  const epic = (payload && payload.epic) || {};
  const rows = orderRows((payload && payload.stories) || [], order);
  const geometry = ganttGeometry({
    rows,
    window: epicWindow(payload, zoom),
    now: payload && payload.snapshot,
    medians: (payload && payload.segment_medians) || {},
  });
  const done = rows.filter((row) => !row.censored).length;
  const head = `${payload && payload.key ? payload.key : 'epic'} · ${epic.state || 'unknown state'}`
    + ` · ${done}/${rows.length} stories done`
    + ` · ${num(epic.points_done)}/${num(epic.points)} points`;
  return `${head}\n${ganttText(geometry)}`;
}

/* ------------------------------------------------------------------ page -- */
/**
 * The whole page body. `base` is the page URL for copied links; `order`,
 * `zoom`, `burnup`, `from`/`to` and `expanded` are the view state main.js owns.
 */
export function epicMarkup(payload, {
  base = '', order = 'now', zoom = 'epic', burnup = 'stories',
  from = 0, to = null, expanded = null, sizeCap = EPIC_SIZE_CAP, titles = null,
  width = null,
} = {}) {
  if (!payload) return '<p class="empty-row">Loading the epic…</p>';
  // UI-1: one shared prefix over every key this page labels, so the baked
  // labels below (at-risk cell, gap lists, the expanded row) agree with the
  // head and the Gantt about what to strip.
  const prefix = visibleTitlePrefix(
    [...((payload && payload.stories) || []).map((row) => row.key), (payload && payload.key) || ''],
    titles,
  );
  // UI-20/§6.11 (2026-12-01 QA): the masthead is identity only — key, state and
  // created; the Gantt (with its toolbar) comes next, and the KPI row and the
  // record prose (owner, gaps) follow the picture they explain. The two prose
  // lines and the KPI row used to push the plot 346 px down.
  return `${epicHead(payload, { titles, prose: false })}
    ${epicToolbar({ order, zoom })}
    ${epicGantt(payload, { order, zoom, from, to, titles, width })}
    ${epicKpis(payload)}
    ${epicRecord(payload)}
    ${expanded ? epicExpanded(payload, expanded, { base, titles, prefix }) : ''}
    ${epicDecomposition(payload)}
    ${epicBurnup(payload, { mode: burnup })}
    ${epicAtRisk(payload, { base, titles, prefix })}
    ${epicGaps(payload, { base, titles, prefix })}
    ${epicReview(payload, { sizeCap })}
    ${epicDetails(payload, { order, zoom })}`;
}

/** The `<details>` text list: the same sentences as the copy button. */
export function epicDetails(payload, { order = 'now', zoom = 'epic' } = {}) {
  const rows = (payload && payload.stories) || [];
  return `<details class="epic-text" data-epic-text="${rows.length}">
    <summary>the Gantt as text · ${rows.length} row${rows.length === 1 ? '' : 's'}</summary>
    <pre class="mono">${esc(epicText(payload, { order, zoom }))}</pre>
  </details>`;
}

/* ------------------------------------------------------------- portfolio -- */
/**
 * The trouble score: open points × oldest current wait (prd/84 §4.1's default).
 * A settled epic scores 0, so it sinks to the bottom without a second rule.
 */
export function troubleScore(row) {
  const open = Math.max(0, num(row && row.points_total) - num(row && row.points_done));
  return open * num(row && row.oldest_wait_hours);
}

/** Sort the portfolio rows without mutating the payload. */
/**
 * Sort the portfolio rows without mutating the payload (prd/84 §4.1, prd/89 §D6).
 *
 * `sort` names the column, `dir` the direction. The default direction is per
 * column: keys read ascending (smallest number first — the point of the typed
 * comparator), every score reads descending ("worst first"). Ties break on the
 * **typed** key, never `localeCompare` (`DEMO-9 < DEMO-10`).
 */
export function portfolioRows(payload, sort = 'trouble', { dir = null } = {}) {
  const rows = [...((payload && payload.rows) || [])];
  const key = (a, b) => compareTicketKeys(a.key, b.key);
  const wanted = sort || 'trouble';
  const descending = (dir || PORTFOLIO_DIRS[wanted] || 'desc') === 'desc';
  // The comparators below are written "b - a" (worst/largest first); ascending
  // is the negation of that, descending leaves it alone.
  const flip = (value) => (descending ? value : -value);
  const byNumeric = (field) => (a, b) => flip(
    num(b[field]) - num(a[field]),
  ) || key(a, b);
  if (wanted === 'key') {
    return rows.sort((a, b) => (descending ? key(b, a) : key(a, b)));
  }
  if (wanted === 'wait') {
    return rows.sort((a, b) => flip(num(b.oldest_wait_hours) - num(a.oldest_wait_hours))
      || key(a, b));
  }
  if (wanted === 'points') {
    return rows.sort((a, b) => flip(
      (num(b.points_total) - num(b.points_done)) - (num(a.points_total) - num(a.points_done)),
    ) || key(a, b));
  }
  if (wanted === 'done') {
    return rows.sort(byNumeric('stories_done'));
  }
  return rows.sort((a, b) => flip(troubleScore(b) - troubleScore(a)) || key(a, b));
}

/**
 * prd/89 §D6–D7: the sort state machine, in one place so the test and the click
 * handler agree.
 *
 *   - a new column sorts in its default direction;
 *   - a second click flips it;
 *   - a third click returns to the default order (`trouble`, descending).
 *
 * That third state is stated in every sortable header's `title`, so nobody has
 * to guess what one more click does.
 */
export function nextSortState({ sort = 'trouble', dir = null } = {}, clicked = 'key') {
  const column = PORTFOLIO_SORTS.includes(clicked) ? clicked : 'trouble';
  const current = sort || 'trouble';
  const currentDir = dir || PORTFOLIO_DIRS[current] || 'desc';
  if (column !== current) {
    return { sort: column, dir: PORTFOLIO_DIRS[column] || 'desc' };
  }
  const flipped = currentDir === 'asc' ? 'desc' : 'asc';
  // The click that would land back on this column's default direction is the
  // click that returns the table to its default order.
  if (flipped === (PORTFOLIO_DIRS[column] || 'desc')) {
    return { sort: 'trouble', dir: PORTFOLIO_DIRS.trouble };
  }
  return { sort: column, dir: flipped };
}

/**
 * prd/91 (UI-15): the wait cell's text and its full-meaning tooltip. A settled
 * epic says so in words; a measured wait names its clock (UI-7) in the tooltip
 * while the cell keeps the duration.
 */
export function waitText(wait, { total = 0, done = 0 } = {}) {
  if (wait != null) return fmtHours(wait);
  return total && done === total ? 'settled' : 'no open wait';
}

export function waitTitle(wait, { total = 0, done = 0, clock = 'business hours' } = {}) {
  if (wait != null) return `oldest current wait — ${fmtHours(wait)}, ${clock}`;
  return total && done === total
    ? `settled — all ${total} stories done, nothing is waiting`
    : 'no open story has a measured wait';
}

/** UI-18 (2026-11-30 QA §2): the portfolio's hidden sentence.
 *
 * The table is a *windowed* list, not the census: an epic whose own, its
 * children's or their PRs' events all fall outside the timeframe is not drawn.
 * The page says how many, in the same words the timeline lanes use, and says
 * nothing at zero (a clean window must not carry an "0 hidden" line).
 */
export function epicHiddenNote(hidden) {
  const n = Number(hidden) || 0;
  if (n <= 0) return '';
  return `${n} epic${n === 1 ? '' : 's'} with no activity in this window hidden`;
}

/**
 * prd/91 (UI-15): the portfolio's width budget, in px. The stylesheet holds the
 * same numbers (`.epic-table .c-*`); the node test asserts they agree.
 */
export const PORTFOLIO_WIDTHS = {
  key: 120, done: 95, points: 95, wait: 120, who: 86, state: 90,
};

/** UI-15's floor: the flexible text column is at least this share of the table. */
export const PORTFOLIO_TITLE_FLOOR = 0.4;

/**
 * The characters a title can hold at 1600 before CSS ellipsizes it: 900 px of
 * 11.5 px text at the measured ≈ 5.8 px/char, minus the cell's padding. The
 * node test uses it as the character budget; the harness measures the real
 * `scrollWidth ≤ clientWidth` boundary on three live titles.
 */
export const PORTFOLIO_TITLE_CHARS = 150;

/** The Epics index (prd/84 §4.1): a sortable portfolio table. */
export function portfolioMarkup(payload, {
  sort = 'trouble', dir = null, base = '', titles = null,
} = {}) {
  const direction = dir || PORTFOLIO_DIRS[sort] || 'desc';
  const rows = portfolioRows(payload, sort, { dir: direction });
  const ownerKnown = Boolean(payload && payload.owner_kind_known);
  if (!rows.length) {
    return `<p class="empty-row">this store holds no EPIC object, so there is no
      portfolio to list</p>`;
  }
  const prefix = visibleTitlePrefix(rows.map((row) => row.key), titles);
  const titleHead = Boolean(titles) && rows.some((row) => titleEntry(titles, row.key));
  const clock = (payload && payload.hours_mode) === 'business'
    ? 'business hours' : 'wall-clock hours';
  // prd/91 (UI-15) rule 2: a 95 px column cannot hold `STORIES DONE`, so the
  // header is the short label and the full meaning rides in the button's
  // `title` and the header's `aria-label`. The sort behaviour is unchanged
  // (UI-4): same button, same `data-epic-sort`, same aria-sort cycle.
  const sortHead = (id) => {
    const { label, full } = PORTFOLIO_HEADS[id];
    const active = sort === id;
    const state = active ? (direction === 'asc' ? 'ascending' : 'descending') : 'none';
    const next = active
      ? (direction === (PORTFOLIO_DIRS[id] || 'desc')
        ? `click again for ${direction === 'asc' ? 'descending' : 'ascending'}, `
          + 'a third click returns to the default order'
        : 'click to return to the default order')
      : 'click to sort ascending, then descending';
    // The EPIC header keeps its exact shape (prd/89 asserts it); the numeric
    // ones also carry `aria-label`, the full meaning for a screen reader, and
    // the `num` alignment so the label sits over the right-aligned value it
    // names (as the body cell does).
    const aria = id === 'key' ? '' : ` aria-label="${esc(full)}"`;
    const align = id === 'key' ? '' : ' num';
    return `<th class="c-${esc(id)}${align}${active ? ' on' : ''}"${aria} aria-sort="${state}">`
      + `<button type="button" class="sort-btn" data-epic-sort="${esc(id)}"`
      + ` data-epic-dir="${active ? direction : ''}"`
      + ` title="${esc(`sort by ${full} — ${next}`
        + ' (default: open points × oldest wait)')}">${esc(label)}`
      + `${active ? (direction === 'asc' ? ' ↑' : ' ↓') : ''}</button></th>`;
  };
  // The reading order is the body's: epic · title · done · points · wait ·
  // owner · state. The title header therefore sits at index 1, immediately
  // after the key — appended last it sat over the "stories done" cell, so
  // every number on the page was read under the wrong label (2026-11-29 QA).
  const head = sortHead('key')
    + (titleHead ? '<th class="c-title">title</th>' : '')
    + sortHead('done')
    + sortHead('points')
    + sortHead('wait')
    + (ownerKnown ? '<th class="c-who">owner</th>' : '')
    + '<th class="c-state">state</th>';
  const body = rows.map((row) => {
    const total = num(row.stories_total);
    const done = num(row.stories_done);
    const wait = row.oldest_wait_hours;
    const owner = ownerKnown
      ? (row.assignee ? esc(row.assignee) : '<span class="muted">unassigned</span>')
      : '';
    // prd/89 §D3 (UI-1): the title has its own cell after the key, ellipsized
    // by CSS, annotated by the same popover (`data-ticket`). With titles off
    // the cell is not emitted at all; with titles on it exists in *every* row
    // (empty when the key has no cached title), so the columns stay aligned.
    //
    // 2026-11-29 QA §3.2: the cell printed `KEY · title` while the row's first
    // cell already prints the key, so the row said it twice. It now prints the
    // title only (`titleLabel`, the same prefix strip); the full `KEY · title`
    // stays in the native tooltip and the popover.
    const label = titleLabel(row.key, titles, { prefix });
    const titleCell = titleHead
      ? '<td class="c-title">'
        + (label.hasTitle
          ? `<span class="epic-title-cell" data-ticket="${esc(label.key)}"`
            + ` title="${esc(`${label.full} — ${label.summary}`)}">${esc(label.text)}</span>`
          : '')
        + '</td>'
      : '';
    return `<tr class="row" data-epic="${esc(row.key)}" tabindex="0">`
      + `<td class="c-key">${epicLink(row.key, { base })}</td>`
      + titleCell
      // prd/91 (UI-15) rule 2: each numeric cell says what its two numbers are
      // ("6 of 17 stories"), so `6/17` never has to be decoded — and a cell that
      // ever does clip keeps its full value on hover (UI-10).
      + `<td class="c-done num" title="${esc(`${done} of ${total} stories`)}">`
      + `${done}/${total}</td>`
      + `<td class="c-points num" title="${esc(`${num(row.points_done)} of `
        + `${num(row.points_total)} points`)}">${num(row.points_done)}/${num(row.points_total)}</td>`
      + `<td class="c-wait num" title="${esc(waitTitle(wait, { total, done, clock }))}">`
      + `${esc(waitText(wait, { total, done }))}</td>`
      + (ownerKnown ? `<td class="c-who">${owner}</td>` : '')
      + `<td class="c-state">${esc(row.state || 'unknown')}</td></tr>`;
  }).join('');
  // UI-15 (the 2026-11-29 leftover): with no TITLE column there is no flexible
  // column left, so `width: 100%` handed the surplus back to the five content
  // columns (measured 328/259/259/328/246 in a 1420 px table). The budget-only
  // class shrink-wraps the table to its 520 px budget instead: each column keeps
  // the width its content asked for and the air stays outside the table.
  const shape = titleHead ? '' : ' epic-table-budget';
  // UI-13 (2026-12-01 QA §6.14): the table owns its own count. The page's
  // `#honesty` used to state this sentence, which made it a copy of `#meta`.
  const open = rows.filter((row) => !row.closed).length;
  const windowed = payload && payload.window ? ' with activity in this window' : '';
  return `<p class="portfolio-summary" data-portfolio-summary="${rows.length}">`
    + `${rows.length} epic${rows.length === 1 ? '' : 's'}${windowed} · ${open} still open</p>`
    + `<table class="table compact epic-table${shape}" data-epic-count="${rows.length}"
      data-epic-sorted="${esc(sort)}" data-epic-dir="${esc(direction)}">
    <thead><tr>${head}</tr></thead>
    <tbody>${body}</tbody></table>
    <p class="panel-note">default order: open points × oldest wait — the trouble score.
      ${titleHead ? 'The title cell repeats the label beside the key, clipped to its column. ' : ''}${ownerKnown ? '' : 'This store does not split assignee from reporter, so no owner column is shown. '}
      A row opens the epic.</p>`;
}
