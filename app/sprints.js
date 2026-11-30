/* Sprints (prd/26 P6, prd/37): the sprint lens as bands, scope and a strip.
 *
 * The timeline canvas draws the **bands** (one per SPRINT object over its
 * measured window); this module turns the same `/api/sprints` payload into
 *
 *   - `sprintBands` — the bands the canvas needs, in milliseconds, including
 *     the stories that belong to each (the lens filter);
 *   - `sprintScopeLine` — the one-line disclosure: how many stories the window
 *     committed to a sprint and how many it did not;
 *   - `sprintStrip` — a dense strip under the timeline, **windowed to the
 *     canvas view** (prd/88): one row per sprint inside the timeframe, a
 *     collapsed header with the window's count and range, and — above 20 rows —
 *     a density strip of one bar per sprint instead of a wall of cards. A row
 *     selects that sprint (`data-sprint-start`/`-end`, handled by main.js): the
 *     window, the story filter, the band highlight and the URL are one action.
 *
 * Everything here is pure so it can be unit-tested without a browser.
 */

import { fmtDay, fmtHours, esc, sprintLabel } from './format.js';
import { ticketLink } from './tickets.js';
import { forecastCard } from './forecast.js';

/**
 * UI-1 label budgets for this view: an out-of-scope footnote is a run-on
 * paragraph (short fragments read; full titles do not), and a carry-summary
 * table cell has one row per ticket and room for a longer fragment.
 */
export const SPRINT_SCOPE_CHARS = 26;
export const SPRINT_CARRY_TABLE_CHARS = 36;

/** `sprint_id -> row`, so a label that only carries an id (`S4392` on a
 * carry-over path) can still use the parsed number when the store has one. */
function sprintLookup(data) {
  const map = new Map();
  for (const row of (data && data.sprints) || []) map.set(String(row.sprint_id), row);
  return map;
}

/** The payload's bands as `{id, label, start, end, stories, ...}` in milliseconds. */
export function sprintBands(data) {
  if (!data || !data.available) return [];
  return (data.sprints || [])
    .map((sprint) => ({
      id: sprint.sprint_id,
      // prd/70 F-16: `S352` when the scrape parsed the name, else `S4392`.
      label: sprintLabel(sprint),
      state: sprint.state,
      open: Boolean(sprint.open),
      start: Date.parse(sprint.band_start),
      end: Date.parse(sprint.band_end),
      plannedEnd: sprint.planned_end
        ? Date.parse(`${sprint.planned_end}T23:59:59Z`) : null,
      stories: sprint.stories || [],
      storyCount: sprint.story_count || 0,
      points: sprint.points || 0,
      // prd/37: "done" is done by the sprint's close, never "done by now"
      done: sprint.done_by_end ?? sprint.done ?? 0,
      doneByEnd: sprint.done_by_end ?? sprint.done ?? 0,
      doneLate: sprint.done_late || 0,
      neverDone: sprint.never_done || 0,
      // prd/43 §5: Done in Jira, PR unmerged — not delivered work
      unmerged: sprint.unmerged || 0,
      doneShare: sprint.done_share ?? null,
      // prd/46 §4: the plan (at start) vs the scope adopted mid-sprint
      committed: sprint.committed ?? null,
      adopted: sprint.adopted ?? null,
      pointsShare: sprint.points_share ?? null,
      // prd/63 V-A9/V-C3: finished inside the sprint's dates, incl. carry-ins.
      windowDone: sprint.window_done ?? null,
      windowPoints: sprint.window_points ?? null,
      windowCarryIn: sprint.window_carry_in ?? 0,
      windowOwn: sprint.window_own ?? null,
      lateHours: sprint.late_hours || 0,
      // prd/55 §5: a long sprint's delivery share is not comparable
      days: sprint.days ?? null,
      plannedDays: sprint.planned_days ?? null,
      lengthOutlier: Boolean(sprint.length_outlier),
      lengthNote: sprint.length_note || null,
      carriedIn: sprint.carried_in || [],
      carriedOut: sprint.carried_out || [],
    }))
    .filter((band) => Number.isFinite(band.start) && Number.isFinite(band.end));
}

/** The sprint scope in words, or '' when the store has no sprint layer. */
export function sprintScopeLine(data) {
  if (!data || !data.available) return '';
  const scope = data.scope || {};
  const carry = data.carry_over || {};
  const stories = scope.stories || 0;
  const window = data.window || {};
  const days = Number(window.days);
  // prd/41 B8: the carry-over count is the window's cohort; the bands are the
  // store's sprints. Say which window the numbers are filtered to.
  // concepts.md §1: `d` is a business day, so a wall-clock window length must
  // say "calendar days" explicitly (this number is `(end - start) / 86400`).
  const windowNote = Number.isFinite(days) && days > 0
    ? ` · created in ${days} calendar days` : '';
  const bits = [
    `${data.count || 0} sprint${(data.count || 0) === 1 ? '' : 's'}`,
    `${scope.in_sprint || 0} of ${stories} stories in a sprint${windowNote}`,
    `${scope.out_of_sprint || 0} out of scope`,
    `${carry.count || 0} carried over`,
  ];
  if (carry.late) bits.push(`${carry.late} finished late`);
  if (data.active != null) {
    const active = sprintLookup(data).get(String(data.active));
    bits.push(`active ${sprintLabel(active || data.active)}`);
  }
  return bits.join(' · ');
}

function windowLabel(sprint) {
  const start = Date.parse(sprint.band_start);
  const end = Date.parse(sprint.band_end);
  // prd/68 F-02: 28 event-only sprints have no SPRINT object dates. Date.parse
  // (null) is NaN, and the old label printed "NaN undefined → NaN undefined".
  if (!Number.isFinite(start) || !Number.isFinite(end)) return 'dates unknown';
  return `${fmtDay(start)} → ${fmtDay(end)}`;
}

/** The sprint's state in words, from what the store actually knows.
 *
 * prd/68 F-02: `state: null, open: false, closed: false` is an event-only
 * sprint — its membership is real but its state is unknown, not "closed".
 */
export function sprintStateLabel(sprint) {
  if (!sprint) return 'unknown';
  if (sprint.state) return sprint.state;
  if (sprint.open) return 'active';
  if (sprint.closed === true) return 'closed';
  return 'unknown';
}

/** The done-by-end / late / never breakdown of one sprint, in words. */
export function sprintOutcomeLine(sprint) {
  const total = sprint.story_count || 0;
  const byEnd = sprint.done_by_end ?? sprint.done ?? 0;
  const late = sprint.done_late || 0;
  const never = sprint.never_done || 0;
  const unmerged = sprint.unmerged || 0;
  const parts = [`${byEnd} of ${total} done by end`];
  // prd/46 §4: "committed" is the scope at the start; the rest was adopted.
  if (sprint.committed != null) {
    parts.push(`${sprint.committed} committed at start`);
    if (sprint.adopted) parts.push(`${sprint.adopted} adopted mid-sprint`);
  }
  if (late) parts.push(`${late} late`);
  if (unmerged) parts.push(`${unmerged} Done in Jira · PR unmerged`);
  if (never) parts.push(`${never} still open`);
  // prd/55 §5: the length outlier is part of the verdict, not a footnote
  if (sprint.length_outlier && sprint.length_note) parts.push(sprint.length_note);
  return parts.join(' · ');
}

function carryCell(sprint) {
  const into = (sprint.carried_in || []).length;
  const out = (sprint.carried_out || []).length;
  if (!into && !out) return '';
  const parts = [];
  if (into) parts.push(`${into} in`);
  if (out) parts.push(`${out} out`);
  const keys = [...(sprint.carried_in || []), ...(sprint.carried_out || [])];
  return `<span class="sprint-carry" title="committed but not done by the close: ${esc(keys.join(', '))}">↻ ${esc(parts.join(' · '))}</span>`;
}

/* ------------------------------------------------------------------------- */
/* Sprint-at-risk (prd/52).                                                   */
/* ------------------------------------------------------------------------- */

const RISK_LABELS = {
  'done-but-unmerged': 'Done in Jira, PR unmerged',
  'stuck-on': 'stuck on a person',
  'approved-unmerged': 'approved, never merged',
  'no-live-pr': 'no live PR',
};

function riskWho(row) {
  return (row.who || []).filter(Boolean);
}

/** The risk reason in words; a single holder is named ("stuck on FrMo"). */
export function riskReasonText(row) {
  if (!row) return '';
  const who = riskWho(row);
  if (row.reason === 'stuck-on') {
    // UI-8 (2026-11-29 QA): the store has open PRs but names no holder on
    // them, so the short set was rendered as `stuck on 0 people` beside a `—`.
    // A count of zero people is a number that reads as "nobody is stuck" next
    // to a wait that is real; the state is `unassigned` and the who column says
    // what is missing in words (`no reviewer named`).
    if (!who.length) return 'unassigned';
    return who.length === 1
      ? `stuck on ${who[0]}`
      : `stuck on ${who.length} people`;
  }
  return RISK_LABELS[row.reason] || row.label || row.reason || 'at risk';
}

/** What the row's detail cell says, from the same PR facts the list uses. */
export function riskDetailText(row) {
  if (!row) return '';
  const detail = row.detail || {};
  if (row.reason === 'done-but-unmerged') {
    const prs = (detail.prs || []).map((number) => `#${number}`).join(', ');
    const after = detail.opened_after_close || [];
    const suffix = after.length ? ' (opened after the ticket closed)' : '';
    return prs ? `${prs} still open${suffix}` : `the PR is still open${suffix}`;
  }
  if (row.reason === 'stuck-on') {
    const prs = (detail.prs || []).map((number) => `#${number}`).join(', ');
    return prs ? `${prs} open` : 'a live PR is waiting';
  }
  if (row.reason === 'approved-unmerged') {
    const approved = (detail.approved_by || []).join(' + ') || 'nobody';
    if (detail.state === 'declined') {
      return `approved by ${approved} · ${detail.bot_closed
        ? `closed by the bot ${detail.closed_by || ''}`.trim()
        : `closed by ${detail.closed_by || 'someone'}`}`;
    }
    return `approved by ${approved} · not merged`;
  }
  if (row.reason === 'no-live-pr') {
    const prs = (detail.prs || []).map((number) => `#${number}`).join(', ');
    if (!prs) return 'no PR names this key';
    const merged = detail.merged_prs || [];
    if (merged.length && merged.length === (detail.prs || []).length) {
      return `${prs} merged · Jira still open`;
    }
    return `${prs} closed without merging`;
  }
  return '';
}

/**
 * The active sprint's forecast: each not-delivered story, why it is at risk and
 * who owes the next action. It reuses the sprint band's own counts (25 of 30
 * done by the snapshot) and the delivery list's holder facts, so the list can
 * never disagree with the strip above it.
 */
export function atRiskMarkup(data, { base = '' } = {}) {
  const risk = data && data.at_risk;
  if (!risk || !risk.available) return '';
  const rows = risk.rows || [];
  const count = risk.count ?? rows.length;
  const points = risk.points_at_risk ?? 0;
  const head = `<div class="panel-head"><h2>${esc(sprintLabel(risk))} at risk</h2>
      <button type="button" class="chip forecast-open" data-forecast-open="${esc(risk.sprint_id)}"
        title="the same forecast card, scoped to this sprint">Will it land?</button>
      <span class="pill ${count ? 'warning' : 'healthy'}" data-at-risk-count="${count}">${count} stor${count === 1 ? 'y' : 'ies'} · ${points} pts</span>
      <span class="muted">${risk.done_by_end ?? 0} of ${risk.stories ?? 0} delivered by the snapshot${
        risk.planned_end ? ` · plan ends ${esc(risk.planned_end)}` : ''}</span></div>`;
  if (!rows.length) {
    return `<section class="panel wide at-risk-panel" id="sprint-at-risk">
      ${head}<p class="panel-note">Every story in the active sprint is done and its code merged.</p>
    </section>`;
  }
  const body = rows.map((row) => {
    const who = riskWho(row);
    // UI-1: title-mode `hover` — 190 px already carries the key and the story's
    // points, so a title fragment would displace the points badge.
    return `<tr data-at-risk-key="${esc(row.key)}" data-risk="${esc(row.reason)}"
        data-risk-who="${esc(who.join(' + '))}">
      <td class="c-id" data-label="ticket">${ticketLink(row.key, { base })}
        <span class="muted">${row.points || 0} pts</span></td>
      <td class="c-state" data-label="reason"><span class="pill ${
        row.reason === 'done-but-unmerged' ? 'blocked' : 'warning'
      }" title="${esc(RISK_LABELS[row.reason] || '')}">${esc(riskReasonText(row))}</span></td>
      <td class="c-who" data-label="who owes">${esc(who.join(' + ')
        // UI-8: never a `—` for a field this row does state the absence of.
        || (row.reason === 'stuck-on' ? 'no reviewer named' : '—'))}</td>
      <td class="c-dur num" data-label="waiting">${esc(fmtHours(row.waiting_hours))}</td>
      <td class="c-note" data-label="note" title="${esc(riskDetailText(row))}">${esc(riskDetailText(row))}</td>
    </tr>`;
  }).join('');
  return `<section class="panel wide at-risk-panel" id="sprint-at-risk">
    ${head}
    <div class="table-wrap"><table class="table compact at-risk-table"><thead><tr>
      <th class="c-id">ticket</th><th class="c-state">reason</th>
      <th class="c-who">who owes</th><th class="c-dur num">waiting</th>
      <th class="c-note">note</th>
    </tr></thead><tbody>${body}</tbody></table></div>
    <p class="panel-note">${esc(risk.basis || '')} · a story is at risk when the
      sprint's own done-by-snapshot count does not deliver it</p>
  </section>`;
}

function outOfScope(data, base) {
  const scope = data.scope || {};
  const keys = scope.unplanned || [];
  if (!keys.length) return '';
  const shown = keys.slice(0, 50);
  const more = keys.length > shown.length
    ? ` <span class="muted">+${keys.length - shown.length} more</span>` : '';
  const reasons = `${scope.never_in_sprint || 0} never planned · ` +
    `${scope.removed_to_backlog || 0} removed to the backlog`;
  return `<details class="sprint-out">
    <summary>${keys.length} stor${keys.length === 1 ? 'y' : 'ies'} out of sprint scope
      <span class="muted">(${reasons})</span></summary>
    <p class="sprint-out-keys">${shown.map((key) => ticketLink(key, {
      // UI-1: a scope footnote is a paragraph, so each key carries a short
      // title fragment — enough to recognise the work, not a wall of prose.
      base, titles: 'inline', budget: SPRINT_SCOPE_CHARS,
    })).join(' · ')}${more}</p>
  </details>`;
}

function carriedOver(data, base) {
  const carry = data.carry_over || {};
  const rows = carry.rows || [];
  if (!rows.length) return '';
  // prd/63 V-B: 27 token-separated keys were an unreadable run-on. The summary
  // states the counts; the list is a table behind a disclosure.
  const total = carry.count ?? rows.length;
  const late = carry.late || 0;
  const never = carry.rows.filter((row) => row.status === 'never').length;
  const neverRe = carry.never_reappeared || 0;
  const byId = sprintLookup(data);
  const labelOf = (sid) => sprintLabel(byId.get(String(sid)) || sid);
  const body = rows.map((row) => {
    const path = (row.sprints || []).map(labelOf).join(' → ');
    const destination = row.reappears === true
      ? labelOf(row.destination_sprint)
      : row.reappears === false
        ? 'never re-committed'
        : '—';
    return `<tr><td data-label="ticket">${ticketLink(row.key, {
      // UI-1: a carry-summary row's ticket cell has no badge beside it, so the
      // title goes inline (capped to keep the row one line).
      base, titles: 'inline', budget: SPRINT_CARRY_TABLE_CHARS,
    })}</td>
      <td class="mono" data-label="sprint">${esc(path || '—')}</td>
      <td data-label="outcome">${esc(row.status || '—')}</td>
      <td data-label="next">${esc(destination)}</td></tr>`;
  }).join('');
  return `<details class="sprint-carry-summary" data-carry-count="${total}">
    <summary>committed but not done by the close: <b>${total}</b> stor${total === 1 ? 'y' : 'ies'}${
      late ? ` · ${late} finished late` : ''}${never ? ` · ${never} still open` : ''}${
      neverRe ? ` · ${neverRe} never re-committed` : ''}${
      carry.no_next_sprint ? ` (${carry.no_next_sprint} have no next sprint)` : ''}</summary>
    <div class="table-wrap"><table class="table compact sprint-carry-table"><thead><tr>
      <th>ticket</th><th>sprint</th><th>outcome</th><th>next sprint</th>
    </tr></thead><tbody>${body}</tbody></table></div>
  </details>`;
}

/** The sprint lens selection line: what is filtered and how to clear it. */
function focusLine(data, focus) {
  const sprint = (data.sprints || []).find((row) => row.sprint_id === focus);
  if (!sprint) return '';
  const late = sprint.done_late || 0;
  const never = sprint.never_done || 0;
  return `<span class="sprint-focus" data-sprint-focus="${esc(focus)}">
    <b>${esc(sprintLabel(sprint))} lens</b> — ${esc(sprintOutcomeLine(sprint))}${
      late ? ` · ${fmtHours(sprint.late_hours || 0)} of slip` : ''} ·
    the timeline shows this sprint's stories
    <button type="button" class="chip" data-sprint-clear>clear</button></span>`;
}

/* ------------------------------------------------------------------------- */
/* prd/88: the strip is a windowed view of the sprint lens.                   */
/* ------------------------------------------------------------------------- */

/** More than 8 rows and the block starts collapsed (prd/88 §3). */
export const SPRINT_STRIP_COLLAPSE_ROWS = 8;
/** More than 20 windowed sprints and one card per sprint is a wall (§4). */
export const SPRINT_STRIP_DENSITY_ROWS = 20;

/** The minimum and maximum bar height of the density strip, in pixels. */
const BAR_MIN = 6;
const BAR_MAX = 28;

/**
 * The visible window in milliseconds, from `{from, to}` or the canvas'
 * `{start, end}`. A missing bound is unbounded (prd/88 §2); a window with both
 * bounds absent means "no window" and the whole store is listed.
 */
export function sprintWindow(win) {
  if (!win) return { from: null, to: null };
  const from = Number.isFinite(win.from) ? win.from
    : Number.isFinite(win.start) ? win.start : null;
  const to = Number.isFinite(win.to) ? win.to
    : Number.isFinite(win.end) ? win.end : null;
  return { from, to };
}

/** A sprint's measured band in ms, and whether the store actually knows it. */
function sprintBand(sprint) {
  const start = Date.parse(sprint && sprint.band_start);
  const end = Date.parse(sprint && sprint.band_end);
  const known = Boolean(sprint) && sprint.dates_known !== false
    && Number.isFinite(start) && Number.isFinite(end);
  return {
    start: Number.isFinite(start) ? start : null,
    end: Number.isFinite(end) ? end : null,
    known,
  };
}

function inWindow(band, { from, to }) {
  if (!band.known) return true;          // unknown dates never hide a sprint
  if (from != null && band.end != null && band.end < from) return false;
  if (to != null && band.start != null && band.start > to) return false;
  return true;
}

/**
 * UI-18 (2026-11-30 QA §2/§3): a sprint the store cannot band is one of two
 * different things, and the strip may not call both "dates unknown".
 *
 * ``dated``   — a complete measured band; it is windowed like any row.
 * ``future``  — no complete band, but the store exposes a ``start`` after the
 *               window's end. S354 (27 Nov) and S355 (11 Dec) are inside a
 *               22 Nov snapshot's future; drawing them among "dates unknown"
 *               claimed the store had no date when it had one.
 * ``undated`` — anything else without a complete band: no start at all, or a
 *               start but no end, so it cannot be placed in a window.
 */
export function sprintWindowClass(sprint, { from = null, to = null } = {}) {
  if (!sprint) return 'undated';
  if (sprintBand(sprint).known) return 'dated';
  const start = Date.parse(sprint.start);
  if (Number.isFinite(start) && to != null && start > to) return 'future';
  return 'undated';
}

/** Is this sprint in the current scope? `scopeKeys` is the set of story keys
 * the scope's events touch; without it every sprint is in scope. A sprint with
 * no stories is never dismissed as "out of scope" — it is simply empty. */
export function sprintInScope(sprint, scopeKeys) {
  if (!scopeKeys) return true;
  const keys = (sprint && sprint.stories) || [];
  if (!keys.length) return true;
  return keys.some((key) => scopeKeys.has(String(key)));
}

/** The delivery-share colour class of a bar (the existing semantic palette). */
export function sprintShareClass(share, target = 0.8) {
  if (share == null || !Number.isFinite(Number(share))) return 'unmeasured';
  const value = Number(share);
  if (value >= target) return 'healthy';
  // a rounded floor, so a share exactly 20 points below target is not pushed
  // to "critical" by floating point (0.8 − 0.2 === 0.6000000000000001).
  const floor = Math.round((target - 0.2) * 100) / 100;
  if (value >= floor) return 'warning';
  return 'critical';
}

function shareOf(sprint) {
  if (sprint.done_share != null && Number.isFinite(Number(sprint.done_share))) {
    return Number(sprint.done_share);
  }
  const total = sprint.story_count || 0;
  const done = sprint.done_by_end ?? sprint.done;
  if (!total || done == null) return null;
  return done / total;
}

/** One sprint card, as the strip has always drawn it (prd/37, prd/55). */
function sprintCard(sprint, { focus = null, scopeKeys = null, outside = false } = {}) {
  const start = Date.parse(sprint.band_start);
  const end = Date.parse(sprint.band_end);
  // prd/63 F24: an active sprint's band ends at the snapshot, but the plan
  // ends later. Say both, so the strip's `8 Oct → 18 Nov` cannot be read as
  // contradicting the ticket page's "plan ends 27 Nov".
  const windowText = sprint.open && sprint.planned_end
    ? `${windowLabel(sprint)} · plan ${sprint.planned_end}`
    : windowLabel(sprint);
  const plan = sprint.open && sprint.planned_end
    ? `<span class="sprint-plan" title="the band ends at the snapshot; the plan ends on ${esc(sprint.planned_end)}">snapshot band · plan ${esc(sprint.planned_end)}</span>`
    : '';
  const state = sprintStateLabel(sprint);
  const planned = sprint.planned_days ?? sprint.plannedDays;
  const outlier = Boolean(sprint.length_outlier ?? sprint.lengthOutlier);
  const days = outlier && planned != null
    ? `${planned} calendar days planned · outlier`
    : (sprint.days == null ? '' : `${sprint.days} calendar days`);
  const selected = focus != null && String(focus) === String(sprint.sprint_id);
  const late = sprint.done_late || 0;
  const never = sprint.never_done || 0;
  const unmerged = sprint.unmerged || 0;
  const added = sprint.added_after_start || 0;
  const adopted = sprint.adopted == null ? added : sprint.adopted;
  const committed = sprint.committed == null ? null : sprint.committed;
  // prd/88 §2: the sprint exists in this timeframe; the scope excludes it. It
  // is dimmed and says why, never hidden.
  const inScope = sprintInScope(sprint, scopeKeys);
  return `<button type="button" class="sprint-row${sprint.open ? ' open' : ''}${selected ? ' selected' : ''}${inScope ? '' : ' out-of-scope'}${outside ? ' outside-window' : ''}"
      data-sprint-id="${esc(sprint.sprint_id)}"
      data-sprint-row="${esc(sprint.sprint_id)}"
      data-sprint-start="${Number.isFinite(start) ? start : ''}"
      data-sprint-end="${Number.isFinite(end) ? end : ''}"
      aria-pressed="${selected}"
      title="select sprint ${esc(sprintLabel(sprint))} (${esc(windowText)}): ${esc(sprintOutcomeLine(sprint))}">
    <span class="sprint-id mono">${esc(sprintLabel(sprint))}</span>
    <span class="sprint-state">${esc(state)}</span>
    <span class="sprint-window mono">${esc(windowText)}</span>
    <span class="sprint-days num muted">${esc(days)}</span>
    ${outlier ? `<span class="sprint-length-flag" title="${esc(sprint.length_note || 'a sprint whose planned length is an outlier')}">length outlier</span>` : ''}
    <span class="sprint-scope-count num">${sprint.story_count || 0} stor${(sprint.story_count || 0) === 1 ? 'y' : 'ies'} · ${sprint.points || 0} pts${
      committed != null ? ` · <span class="sprint-committed" title="stories in the sprint when it started — the commitment it was planned with">${committed} committed at start</span>` : ''}${
      adopted ? ` · <span class="sprint-added" title="stories added after the sprint's start — adopted scope, not the plan it was committed to">${adopted} adopted</span>` : ''}</span>
    <span class="sprint-done num" title="done by this sprint's close — not done by today; the points are its own delivered share">${
      sprint.done_by_end ?? sprint.done ?? 0} of ${sprint.story_count || 0} by end${
      sprint.done_points ? ` · ${sprint.done_points} pts` : ''}</span>
    ${sprint.window_done != null ? `<span class="sprint-velocity num"
      data-sprint-velocity="${esc(sprint.window_done)}"
      title="every story that reached done inside this sprint's dates — the team's velocity for the window, including carry-overs nobody re-committed">${sprint.window_done} finished in the window${
        sprint.window_points ? ` · ${sprint.window_points} pts` : ''}${
        sprint.window_carry_in ? ` (${sprint.window_carry_in} carried in)` : ''}</span>` : ''}
    ${late ? `<span class="sprint-late num" title="reached done after the sprint's close">${late} late</span>` : ''}
    ${unmerged ? `<span class="sprint-unmerged num" title="Done in Jira while a PR the story names never merged — the code is not delivered">${unmerged} unmerged</span>` : ''}
    ${never ? `<span class="sprint-never num muted" title="not done at the snapshot">${never} open</span>` : ''}
    ${carryCell(sprint)}
    ${inScope ? '' : '<span class="sprint-dim-reason" title="no story in this sprint is in the current scope">out of scope</span>'}
    ${outside ? '<span class="sprint-outside" title="the selected sprint is outside this timeframe; it stays visible so the lens on the canvas is explained">‹outside the window›</span>' : ''}
    ${plan}
  </button>`;
}

/** `‹ S343 earlier` / `later S354 ›`: the sprint just outside each edge, with
 * the existing lens click behaviour (select that sprint). */
function edgeAnchor(sprint, side) {
  const start = Date.parse(sprint.band_start);
  const end = Date.parse(sprint.band_end);
  const earlier = side === 'earlier';
  return `<button type="button" class="sprint-edge ${side}"
      data-sprint-edge="${side}"
      data-sprint-id="${esc(sprint.sprint_id)}"
      data-sprint-start="${Number.isFinite(start) ? start : ''}"
      data-sprint-end="${Number.isFinite(end) ? end : ''}"
      aria-pressed="false"
      title="select sprint ${esc(sprintLabel(sprint))} (${esc(windowLabel(sprint))}): ${esc(sprintOutcomeLine(sprint))}">
    ${earlier ? '<span aria-hidden="true">‹</span> ' : ''}<span class="sprint-id mono">${esc(sprintLabel(sprint))}</span> ${earlier ? 'earlier' : 'later'
    }${earlier ? '' : ' <span aria-hidden="true">›</span>'}
  </button>`;
}

/** The one-bar-per-sprint density strip (prd/88 §4). */
function densityStrip(rows, { focus = null, scopeKeys = null, delivery = {} } = {}) {
  const target = Number.isFinite(Number(delivery.target_share))
    ? Number(delivery.target_share) : 0.8;
  const maxCount = Math.max(1, ...rows.map((row) => row.sprint.story_count || 0));
  const bars = rows.map(({ sprint }) => {
    const count = sprint.story_count || 0;
    const adopted = sprint.adopted == null
      ? (sprint.added_after_start || 0) : sprint.adopted;
    const done = sprint.done_by_end ?? sprint.done ?? 0;
    const selected = focus != null && String(focus) === String(sprint.sprint_id);
    const inScope = sprintInScope(sprint, scopeKeys);
    const start = Date.parse(sprint.band_start);
    const end = Date.parse(sprint.band_end);
    const height = Math.round(BAR_MIN + (BAR_MAX - BAR_MIN) * (count / maxCount));
    const label = `${sprintLabel(sprint)} · ${done}/${count} done${adopted ? ` · ${adopted} adopted` : ''}`;
    return `<button type="button" class="sprint-bar ${sprintShareClass(shareOf(sprint), target)}${selected ? ' selected' : ''}${inScope ? '' : ' out-of-scope'}"
        data-sprint-bar="${esc(sprint.sprint_id)}"
        data-sprint-id="${esc(sprint.sprint_id)}"
        data-sprint-start="${Number.isFinite(start) ? start : ''}"
        data-sprint-end="${Number.isFinite(end) ? end : ''}"
        style="height:${height}px"
        aria-pressed="${selected}"
        aria-label="${esc(label)}"
        title="${esc(label)}"><span class="sprint-bar-label">${esc(label)}</span></button>`;
  }).join('');
  return `<div class="sprint-density" role="group" aria-label="sprints in this window">
    <span class="sprint-density-key muted">one bar per sprint · height = stories · colour = done share</span>
    <div class="sprint-density-bars">${bars}</div>
  </div>`;
}

/** The always-listed sprints whose band the store does not know (prd/88 §6):
 * one compact edge group, every sprint still a named, selectable row.
 *
 * UI-18: `future` splits the group the store *does* date — a start after the
 * window's end — out of the truly undated chips, so the header can say "2
 * future — not windowed" instead of counting them as "dates unknown".
 */
function unknownDates(sprints, { focus = null, scopeKeys = null, future = false } = {}) {
  if (!sprints.length) return '';
  const chips = sprints.map((sprint) => {
    const selected = focus != null && String(focus) === String(sprint.sprint_id);
    const inScope = sprintInScope(sprint, scopeKeys);
    const stories = sprint.story_count || 0;
    const state = sprintStateLabel(sprint);
    const what = future
      ? `future${state && state !== 'unknown' && state !== 'future' ? ` (${state})` : ''} · starts ${fmtDay(Date.parse(sprint.start))}`
      : 'dates unknown';
    const label = `${sprintLabel(sprint)} · ${what} · ${stories} stor${stories === 1 ? 'y' : 'ies'}`;
    return `<button type="button" class="sprint-unknown-chip${selected ? ' selected' : ''}${inScope ? '' : ' out-of-scope'}"
        data-sprint-id="${esc(sprint.sprint_id)}"
        data-sprint-start=""
        data-sprint-end=""
        aria-pressed="${selected}"
        aria-label="${esc(label)}"
        title="select sprint ${esc(label)}: ${esc(sprintOutcomeLine(sprint))}"><span class="mono">${esc(sprintLabel(sprint))}</span>${
        stories ? ` <span class="muted num">${stories}</span>` : ''}</button>`;
  }).join('');
  const title = future ? 'future — not windowed' : 'dates unknown';
  const aria = future
    ? `${sprints.length} future sprint${sprints.length === 1 ? '' : 's'} — not windowed`
    : `${sprints.length} sprint${sprints.length === 1 ? '' : 's'} with unknown dates`;
  return `<div class="sprint-unknown" role="group" aria-label="${aria}">
    <span class="sprint-unknown-title muted">${title}</span>
    ${chips}
  </div>`;
}

/** prd/88 §4b: is this a sprint object, or a data defect wearing one's name?
 *
 * `length_outlier` alone is **not** the test: 11 sprints carry that flag on the
 * live store and 10 are real (S352, 61 stories, 33 days vs 28.6 planned — long,
 * but a sprint that delivered). The defect shape is narrower: no sprint number,
 * no stories, and a window longer than a quarter. That is an object the import
 * could not date, not a long sprint, and a card for it would spend a slot on a
 * bug and stretch the header's date range a year into the past.
 */
function isOutlierObject(sprint) {
  if (!sprint || sprint.length_outlier !== true) return false;
  if (sprint.open === true) return false;                 // the sprint you are in
  if (sprint.sprint_no != null) return false;              // it has a number: real
  if ((sprint.story_count || 0) > 0) return false;         // it carried work: real
  return sprint.days != null && sprint.days > 120;
}

/** A sprint object whose window is not a sprint window (see `isOutlierObject`).
 *
 * One 458-day object with no sprint number and no stories is not a card: it
 * would spend a slot on a data defect and stretch the header's date range a year
 * into the past. It stays **named and selectable** (never hidden, the same rule
 * as an unknown date) as a compact chip, and it is kept out of the density
 * count so it cannot push a normal window into LOD.
 */
function outlierSprints(sprints, { focus = null, scopeKeys = null } = {}) {
  if (!sprints.length) return '';
  const chips = sprints.map((sprint) => {
    const selected = focus != null && String(focus) === String(sprint.sprint_id);
    const inScope = sprintInScope(sprint, scopeKeys);
    const stories = sprint.story_count || 0;
    // prd/10 §3.4 / conformance: no ad-hoc "N d" string — the same words the
    // card uses, so the two renderings of one object cannot disagree.
    const planned = sprint.planned_days ?? sprint.plannedDays;
    const length = planned != null
      ? `${planned} calendar days planned`
      : 'planned length unknown';
    const label = `${sprintLabel(sprint)} · ${length} · ${stories} stor${stories === 1 ? 'y' : 'ies'} · length outlier`;
    return `<button type="button" class="sprint-unknown-chip${selected ? ' selected' : ''}${inScope ? '' : ' out-of-scope'}"
        data-sprint-id="${esc(sprint.sprint_id)}"
        data-sprint-start="${esc(sprint.band_start || '')}"
        data-sprint-end="${esc(sprint.band_end || '')}"
        aria-pressed="${selected}"
        aria-label="${esc(label)}"
        title="select sprint ${esc(label)}: ${esc(sprintOutcomeLine(sprint))}"><span class="mono">${esc(sprintLabel(sprint))}</span>${
        planned != null ? ` <span class="muted num">${esc(planned)}</span>` : ''}</button>`;
  }).join('');
  return `<div class="sprint-unknown" role="group" aria-label="${sprints.length} outlier sprint object${sprints.length === 1 ? '' : 's'}">
    <span class="sprint-unknown-title muted">length outlier</span>
    ${chips}
  </div>`;
}

/** The strip: windowed rows (or the density strip), an edge anchor each side,
 * the unknown-date group, and a collapsible header (prd/88). */
export function sprintStrip(data, { base = '', focus = null, forecast = null,
  forecastTarget = null, window: win = null, strip = null,
  scopeKeys = null } = {}) {
  if (!data || !data.available) return '';
  // prd/60: the forecast card answers the page's question first ("Will we land
  // what we committed?"); the sprint strip below is the same lens, item by item.
  // A store with no sprint layer (or a failed forecast fetch) draws no card
  // rather than a permanent "reading…" panel.
  const card = forecast ? forecastCard(forecast, { target: forecastTarget, base }) : '';
  const sprints = (data.sprints || []).filter((sprint) => sprint && sprint.sprint_id != null);
  if (!sprints.length) return card;
  const span = sprintWindow(win);
  const hasWindow = span.from != null || span.to != null;
  const activeId = data.active == null ? null : String(data.active);
  const focusId = focus == null ? null : String(focus);

  const entries = sprints.map((sprint, order) => {
    const band = sprintBand(sprint);
    const isActive = activeId != null && String(sprint.sprint_id) === activeId;
    const isFocus = focusId != null && String(sprint.sprint_id) === focusId;
    return {
      sprint, band, order, isActive, isFocus,
      inWindow: !hasWindow || inWindow(band, span),
    };
  });

  const rows = hasWindow
    ? entries.filter((entry) => entry.band.known && entry.inWindow)
    : entries;                                             // no window: the full list
  // prd/88 §2: a lens that is on screen must be explained on screen.
  const outside = hasWindow
    ? entries.filter((entry) => !entry.inWindow && (entry.isActive || entry.isFocus))
    : [];
  const dropped = hasWindow
    ? entries.filter((entry) => !entry.inWindow && !entry.isActive && !entry.isFocus)
    : [];
  // prd/88 §6: an unknown date must never hide a sprint. With a window they
  // are a compact edge group (every id still named and selectable); without
  // one they are ordinary rows, exactly as before.
  // UI-18: split the group the store *does* date (a start after the window)
  // from the truly undated chips, so the header and the group titles agree.
  const unbanded = hasWindow
    ? entries.filter((entry) => !entry.band.known)
    : [];
  const future = unbanded.filter(
    (entry) => sprintWindowClass(entry.sprint, span) === 'future',
  );
  const unknown = unbanded.filter((entry) => !future.includes(entry));
  // prd/88 §4b: an outlier-length sprint is a chip, not a card — unless it is
  // the active sprint or the lens, which must stay visible as a full row.
  const outlierEntries = rows.filter((entry) => isOutlierObject(entry.sprint)
    && !entry.isActive && !entry.isFocus);
  const cardRows = rows.filter((entry) => !outlierEntries.includes(entry));
  const listed = [...cardRows, ...outside];

  // The edge anchors: the nearest sprint before / after the window.
  const earliest = dropped.filter((entry) => span.from != null
    && entry.band.end != null && entry.band.end < span.from)
    .sort((a, b) => b.band.end - a.band.end)[0];
  const latest = dropped.filter((entry) => span.to != null
    && entry.band.start != null && entry.band.start > span.to)
    .sort((a, b) => a.band.start - b.band.start)[0];

  // prd/88 §4: > 20 windowed sprints is a density strip, not a wall.
  const density = cardRows.length > SPRINT_STRIP_DENSITY_ROWS;
  const byId = new Map(sprints.map((sprint) => [String(sprint.sprint_id), sprint]));
  let body = '';
  if (density) {
    // at most three expanded cards: the active, the lens, and (never both) the
    // selected one — the wall cannot come back.
    const expanded = [];
    for (const id of [activeId, focusId]) {
      if (id != null && !expanded.includes(id) && byId.has(id)) expanded.push(id);
    }
    const cards = expanded.slice(0, 3).map((id) => {
      const entry = entries.find((row) => String(row.sprint.sprint_id) === id);
      return sprintCard(byId.get(id), {
        focus, scopeKeys, outside: Boolean(entry && hasWindow && !entry.inWindow),
      });
    }).join('');
    body = `${densityStrip(cardRows, { focus, scopeKeys, delivery: data.delivery })}
      <div class="sprint-rows sprint-rows-compact">${cards}</div>`;
  } else {
    body = `<div class="sprint-rows">${listed.map((entry) => sprintCard(entry.sprint, {
      focus, scopeKeys, outside: Boolean(hasWindow && !entry.inWindow),
    })).join('')}</div>`;
  }
  const unknownMarkup = unknownDates(unknown.map((entry) => entry.sprint), { focus, scopeKeys })
    + unknownDates(future.map((entry) => entry.sprint), {
      focus, scopeKeys, future: true,
    })
    + outlierSprints(outlierEntries.map((entry) => entry.sprint), { focus, scopeKeys });

  // prd/88 §3: the header states the window's count and range; the scope line
  // stays outside the collapse so a collapsed block never hides the disclosure.
  const dated = cardRows.map((entry) => entry.sprint);
  const range = dated.length
    ? (dated.length > 1
      ? `${sprintLabel(dated[0])}–${sprintLabel(dated[dated.length - 1])}`
      : sprintLabel(dated[0]))
    : '';
  const titleBits = [
    hasWindow ? 'Sprints in this window' : 'Sprints',
    String(cardRows.length),
    range,
    outlierEntries.length
      ? `${outlierEntries.length} length outlier${outlierEntries.length === 1 ? '' : 's'}`
      : '',
    unknown.length ? `${unknown.length} with dates unknown` : '',
    future.length ? `${future.length} future — not windowed` : '',
    outside.length ? `${outside.length} outside the window` : '',
  ].filter((bit) => bit !== '');
  const title = titleBits.join(' · ');

  // prd/88 §3: collapsed by default above 8 rendered rows; an explicit choice
  // (a preference, or `?strip=`) always wins.
  const explicit = strip === true || strip === 'open' ? true
    : strip === false || strip === 'closed' ? false : null;
  const open = explicit == null ? listed.length <= SPRINT_STRIP_COLLAPSE_ROWS : explicit;

  const delivery = data.delivery || {};
  // UI-7 (2026-11-29 QA §3.7): `0/98 sprints on time` travelled beside 134 (the
  // ids in the sprint lens) and 106 (the SPRINT objects the store holds) with
  // no reconciliation. One number, one population, and the tooltip says what
  // each count describes.
  const idCount = Array.isArray(data.sprints) ? data.sprints.length : 0;
  const objectCount = Array.isArray(data.sprints)
    ? data.sprints.filter((sprint) => sprint && sprint.object_id).length
    : 0;
  const floor = delivery.min_stories ?? 3;
  const onTimeTitle = [
    'done by end ÷ committed, per closed sprint',
    delivery.measured_sprints
      ? `${delivery.measured_sprints} of ${delivery.closed_sprints ?? delivery.measured_sprints} closed sprints clear the ${floor}-story floor`
      : '',
    idCount
      ? `${idCount} sprint ids in the sprint lens: ${objectCount} with a SPRINT object, ${idCount - objectCount} membership-only`
      : '',
    `target ${Math.round((delivery.target_share || 0) * 100)} %`,
  ].filter(Boolean).join(' · ');
  const onTime = delivery.measured_sprints
    ? `<span class="sprint-ontime" title="${esc(onTimeTitle)}">${
      delivery.on_time_sprints || 0}/${delivery.measured_sprints} closed sprints on time</span>`
    : '';
  return `${card}<div class="sprint-strip" role="group" aria-label="sprints"
      data-strip-from="${span.from == null ? '' : span.from}"
      data-strip-to="${span.to == null ? '' : span.to}">
    <div class="sprint-strip-head">
      <button type="button" class="sprint-strip-toggle" data-strip-toggle
        aria-expanded="${open}" aria-controls="sprint-strip-body">
        <span class="sprint-strip-chevron" aria-hidden="true">${open ? '▾' : '▸'}</span>
        <span class="sprint-strip-title">${esc(title)}</span>
      </button>
      <span class="sprint-scope-line">${esc(sprintScopeLine(data))}</span>
      ${onTime}
      ${(data.carry_over && data.carry_over.count)
        ? '<span class="sprint-legend"><span class="sprint-carry">↻</span> committed but not done by the close</span>'
        : ''}
      <span class="grow"></span>
      <span class="hint">click a sprint to filter the timeline to it</span>
    </div>
    ${focus != null ? focusLine(data, focus) : ''}
    <div class="sprint-strip-body" id="sprint-strip-body"${open ? '' : ' hidden'}>
      ${earliest ? edgeAnchor(earliest.sprint, 'earlier') : ''}
      ${body}
      ${latest ? edgeAnchor(latest.sprint, 'later') : ''}
      ${unknownMarkup}
    </div>
    ${atRiskMarkup(data, { base })}
    ${carriedOver(data, base)}
    ${outOfScope(data, base)}
  </div>`;
}
