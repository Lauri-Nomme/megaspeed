/* The sprint surface (prd/85): a commitment instrument, not a zoomed timeline.
 *
 * A sprint is the unit a team commits to, and it had no surface of its own:
 * status lived as 134 cards inside Timeline, the active sprint at card 103, and
 * the one table that names who owes what 5,417 px down that page. This module
 * turns the one `/api/sprint/{id}` payload into the page the PRD asks for, in
 * the PRD's own order:
 *
 *   sprintHead        what it is, how long it runs, the facts a DM says out loud
 *   sprintBurnup      scope (a step per adoption) · done · ideal, or the cone
 *   sprintScopeStrip  one tick per adopted story at its adoption time
 *   sprintGantt       the shared story Gantt on a sprint-day axis (prd/84 §4.2)
 *   sprintRisk        ranked, grouped by current segment (or by owner)
 *   sprintCarry       carried in / will carry out, counted and named
 *   sprintHistory     the last 12 sprints as bars, every sprint on a rail
 *   sprintMarkup      the page, pure string building
 *   sprintText        the Markdown/text export (the same rows as sentences)
 *
 * Rules this module owns, because the PRD makes them non-negotiable:
 *   - **stories are the headline**, points secondary: points do not track time
 *     in this store (r ≈ −0.05), and a headline that moves with points would be
 *     a lie. The points toggle is available and says why it is not the default.
 *   - **adopted ≠ committed**: the committed count and the adopted count are two
 *     facts, and the scope strip dates every adoption.
 *   - **the forecast refusal is printed verbatim** — no percentage fallback, no
 *     point estimate, no target line.
 *   - **a pre-86 store** (no `assignee`/`owner_kind`) renders `rowOwner`'s
 *     honest label ("actor (assignee or reporter)"), never the actor printed as
 *     an assignee and never a dash.
 *   - every number carries its n; no `innerHTML` with data; no ad-hoc `N d`.
 *
 * Pure: no fetch, no DOM, no Date.now(). `node --test` runs every branch.
 */

import {
  esc, fmtDay, fmtDaySpan, fmtHours, sprintLabel,
} from './format.js';
import { ticketLink } from './tickets.js';
import { compareTicketKeys } from './keys.js';
import { visibleTitlePrefix } from './titles.js';
import { firstClause } from './epic.js';
import { forecastTargetView } from './forecast.js';
import {
  crosshairReadoutMarkup, crosshairSentence, crosshairSvgMarkup,
} from './crosshair.js';
import {
  ganttGeometry, ganttMarkup, ganttText, ganttTs, ganttWindow, nowLabelX, orderRows,
  rowOwner, spanLabel,
} from './gantt.js';

const HOUR = 60 * 60 * 1000;
const DAY = 24 * HOUR;

/** The burn-up's two units; stories is the default (points do not track time). */
export const SPRINT_UNITS = ['stories', 'points'];
/** The toggle values of the risk table's grouping. */
export const SPRINT_GROUPS = ['segment', 'owner'];
/** UI-1: a carry-list row's label budget (685 px column, one line + suffix). */
export const SPRINT_CARRY_CHARS = 40;
/** The reason the headline counts stories, printed next to the toggle. */
export const SPRINT_POINTS_NOTE = 'points do not track time in this store '
  + '(r ≈ −0.05), so the headline counts stories';

function num(value, fallback = 0) {
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : fallback;
}

function ts(value) {
  return ganttTs(value);
}

function share(part, whole) {
  if (!whole) return null;
  return Math.max(0, Math.min(1, num(part) / num(whole)));
}

function pct(part, whole) {
  const value = share(part, whole);
  return value == null ? '—' : `${Math.round(value * 100)}%`;
}

/** The one sprint row of the payload. */
function band(payload) {
  return (payload && payload.sprint) || {};
}

function rowsOf(payload) {
  return (payload && payload.stories) || [];
}

/** A sprint key + label from a row the history/first-sprint lists carry. */
function labelOf(id, no = null) {
  return sprintLabel(id == null ? null : { sprint_id: id, sprint_no: no });
}

/** The payload's forecast view, when it has an interval (never a fallback). */
function forecastView(forecast) {
  if (!forecast || !forecast.forecast) return null;
  const request = forecast.request || {};
  const n = request.n == null
    ? (forecast.forecast.capped_at == null ? 0 : forecast.forecast.capped_at)
    : request.n;
  const view = forecastTargetView(forecast.forecast, n);
  if (!view) return null;
  const by = request.by ? ts(`${String(request.by).slice(0, 10)}T12:00:00Z`) : null;
  return { request, view, by };
}

/* ------------------------------------------------------------------ head -- */

/**
 * The forecast tile (prd/85 §5): the interval, or the endpoint's own sentence.
 *
 * The refusal is **verbatim** — it is the same sentence `/api/forecast` returns,
 * carried in the payload — and no number is printed beside it. A delegated
 * target ("a 3-item set is a risk question") is the endpoint's own note, not a
 * second guess here.
 */
export function sprintForecastTile(payload) {
  const forecast = payload && payload.forecast;
  if (!forecast) {
    return '<span class="kpi sprint-forecast" data-forecast="none">'
      + 'forecast: not fetched for this sprint</span>';
  }
  const reasons = (forecast.assess && forecast.assess.reasons) || [];
  const refused = forecast.available === false
    || (forecast.delegate && !forecast.forecast);
  if (refused) {
    // The endpoint's own branch decides which sentence is *the* answer: a
    // refusal prints `assess.reasons[0]`, a delegated target prints its
    // reason (prd/60's "a small set is a risk question"). Never a rephrase.
    const sentence = forecast.available === false
      ? ((reasons[0] && reasons[0].sentence) || forecast.note)
      : ((forecast.delegate && forecast.delegate.reason) || forecast.note);
    const kind = forecast.available === false ? 'refused' : 'delegated';
    const backtest = forecast.backtest
      ? ' · backtest: the sample stops at the sprint\'s start' : '';
    const full = forecast.note && forecast.note !== sentence
      ? `${sentence} — ${forecast.note}` : sentence;
    return `<span class="kpi sprint-forecast ${kind}" data-forecast="${kind}"`
      + ` data-forecast-copy="${esc(sentence)}"`
      + ` title="${esc(`${full}${backtest}`)}">`
      + `<b>forecast</b> ${esc(sentence)}${esc(backtest)}</span>`;
  }
  const request = forecast.request || {};
  const n = request.n == null
    ? (forecast.forecast && forecast.forecast.capped_at) : request.n;
  const view = forecastTargetView(forecast.forecast, n);
  if (!view) {
    return '<span class="kpi sprint-forecast" data-forecast="none">'
      + 'forecast: the payload carries no interval</span>';
  }
  const by = request.by ? ts(`${String(request.by).slice(0, 10)}T12:00:00Z`) : null;
  const trials = num(forecast.forecast && forecast.forecast.trials);
  const weeks = num(forecast.throughput && forecast.throughput.n);
  return `<span class="kpi sprint-forecast" data-forecast="available"`
    + ` data-forecast-p50="${esc(view.p50)}" data-forecast-p85="${esc(view.p85)}"`
    + ` title="${esc(`P15–P85 ${view.p15}–${view.p85} of ${view.n} stories`
      + `${by != null ? ` by ${fmtDay(by)}` : ''} · ${trials} resamples · `
      + `${weeks} weeks of history${forecast.backtest ? ' · backtest' : ''}`)}">`
    + `<b>forecast</b> P50 ${esc(view.p50)} · P85 ${esc(view.p85)} of ${esc(view.n)}`
    + `${by != null ? ` by ${esc(fmtDay(by))}` : ''}</span>`;
}

/**
 * The head (prd/85 §3): the facts a delivery manager says out loud.
 *
 * `day 9 of 15` is the sprint's own calendar day count; the business days left
 * are the team calendar's (the payload computes them — the client cannot price
 * a business day). A sprint that ran longer than planned says so here, beside
 * `planned end`, rather than being normalised away.
 */
export function sprintHead(payload) {
  if (!payload) return '<p class="empty-row">Loading the sprint…</p>';
  const sprint = band(payload);
  const clock = payload.clock || {};
  const start = ts(sprint.start);
  const bandEnd = ts(sprint.band_end) || ts(sprint.end);
  const planEnd = ts(clock.plan_end) || ts(sprint.planned_end);
  // prd/85 §3: the sprint's **plan** is the window a reader expects ("13 Nov –
  // 27 Nov"); an active sprint's measured band stops at the snapshot, which is
  // a fact about the data, not about the sprint. A closed sprint shows where it
  // actually ended, and names the plan beside it when the two differ.
  const rangeEnd = sprint.open
    ? (planEnd || bandEnd)
    : (bandEnd || sprint.end ? ts(sprint.end) || bandEnd : planEnd);
  // QA 2026-12-22: a payload with no `state` used to render as **closed** — the
  // header's one claim about whether the work is over, invented from an absent
  // field. `open` is the store's own boolean, so it still decides; nothing else
  // is allowed to guess.
  const state = sprint.state || (sprint.open ? 'active' : 'unknown');
  const windowText = start != null && rangeEnd != null
    ? fmtDaySpan(start, rangeEnd)
    : 'dates unknown';
  const planText = planEnd != null && rangeEnd != null
    && Math.abs(planEnd - rangeEnd) > 12 * HOUR
    ? ` (planned end ${fmtDay(planEnd)})` : '';
  const bits = [`${esc(state)}`.trim()];
  if (clock.day != null && clock.days != null) {
    bits.push(`day ${esc(clock.day)} of ${esc(clock.days)}`);
  } else if (windowText !== 'dates unknown') {
    // prd/85 §10b: a sprint whose dates are unknown says so once, and the
    // sections that need an axis state the gap rather than drawing one.
    bits.push('day count unknown');
  }
  if (clock.business_days_left != null && sprint.open) {
    const left = num(clock.business_days_left);
    bits.push(left === 1 ? '1 business day left' : `${left} business days left`);
  }
  if (clock.running_long) {
    const measured = clock.measured_days;
    const planned = clock.planned_days;
    bits.push(measured != null && planned != null
      ? `ran ${esc(measured)} calendar days vs ${esc(planned)} planned`
      : 'ran longer than planned');
  }
  // UI-20/§6.11 (2026-12-01 QA): the burn-up is the page's answer, so the head
  // above it is the sprint's identity only — which sprint, which dates, which
  // day. The counts, the forecast and every prose note moved below the chart
  // (`sprintCommitment`); the burn-up now starts inside the first screen.
  return `<div class="sprint-head" data-sprint-id="${esc(sprint.sprint_id)}"`
    + ` data-sprint-no="${esc(sprint.sprint_no == null ? '' : sprint.sprint_no)}">`
    + `<span class="overline">SPRINT</span>`
    + `<h2 class="mono">${esc(sprintLabel(sprint))}</h2>`
    + `<p class="context sprint-when">${esc(windowText)}${esc(planText)}`
    + `${bits.length ? ` · ${bits.join(' · ')}` : ''}</p>`
    + `</div>`;
}

/**
 * The commitment panel (prd/85 §3, §5): what the sprint promised, in numbers.
 *
 * UI-20/§6.11 (2026-12-01 QA): this card sat above the burn-up and pushed the
 * chart 422 px down — 229 px of counts, actions and three prose notes. The
 * counts still print once, under the chart that draws them; the prose notes
 * (the points rule, the owner gap, the timeline hand-off) are below the visual
 * they qualify, not above it.
 */
export function sprintCommitment(payload) {
  if (!payload) return '';
  const sprint = band(payload);
  const clock = payload.clock || {};
  const stories = rowsOf(payload);
  const total = num(sprint.story_count, stories.length);
  const points = num(sprint.points);
  const done = num(sprint.done_by_end ?? sprint.done);
  const donePoints = num(sprint.done_points);
  const openPoints = Math.max(0, points - donePoints);
  const committed = sprint.committed == null ? null : num(sprint.committed);
  const adopted = sprint.adopted == null
    ? num(sprint.added_after_start) : num(sprint.adopted);
  const risk = payload.at_risk || {};
  const riskCount = num(risk.count);
  const riskPoints = num(risk.points_at_risk);
  const start = ts(sprint.start);
  const bandEnd = ts(sprint.band_end) || ts(sprint.end);
  const pointsToggleNote = SPRINT_POINTS_NOTE;
  return `<section class="sprint-panel sprint-commitment" data-sprint-commitment>`
    + `<div class="sprint-panel-head"><h2 class="policy-h">the commitment</h2>`
    + `<span class="muted">what the sprint promised, and what the store forecasts</span></div>`
    + `<p class="sprint-counts">`
    + `<span class="kpi" data-kpi="stories"><b>${total}</b> stor${total === 1 ? 'y' : 'ies'}`
    + ` · ${points} pts</span>`
    + (committed == null ? ''
      : `<span class="kpi" data-kpi="committed"><b>${committed}</b> committed`
        + ` · <b>${adopted}</b> adopted (${pct(adopted, total)})</span>`)
    + `<span class="kpi" data-kpi="done"><b>${done}</b> done (${pct(done, total)})`
    + ` · ${openPoints} pts open</span>`
    // UI-13: the card owns this number once — `41 stories` in the row above is
    // the total, so the at-risk tile says `of 41` and not `of 41 stories` a
    // second time. The percentage still carries its n (UI-7).
    + `<span class="kpi ${riskCount ? 'warn' : ''}" data-kpi="at-risk">`
    + `at risk <b>${riskCount}</b> of ${total} (${pct(riskCount, total)})`
    + ` · ${riskPoints} pts</span>`
    + sprintForecastTile(payload)
    + `</p>`
    // UI-13: the export sits with the card that it exports, not alone in a
    // page toolbar that only existed to repeat the counts above.
    + `<p class="sprint-head-actions"><button type="button" class="chip" id="sprint-copy"`
    + ` title="the head, every story as a sentence and the carry-over, as Markdown"`
    + `>Copy as Markdown</button></p>`
    + `<p class="clock-note sprint-honesty" data-sprint-points-note="1">`
    + `${esc(pointsToggleNote)}. &ldquo;Done&rdquo; is done at the snapshot while the `
    + `sprint is in flight, and done by its close once it has ended.</p>`
    + (payload.notes && payload.notes.owner
      ? `<p class="clock-note sprint-gap" data-sprint-missing="owner">`
        + `${esc(payload.notes.owner)}</p>` : '')
    // prd/85 §3: the event-level question still belongs to the Timeline. This
    // link sets the sprint lens and the window the way a sprint-row click does
    // (`data-sprint-start`/`-end`), so there is one scoping mechanism.
    + (start != null && bandEnd != null
      ? `<p class="sprint-handoff"><button type="button" class="chip" data-sprint-timeline`
        + ` data-sprint-id="${esc(sprint.sprint_id)}"`
        + ` data-sprint-start="${esc(start)}" data-sprint-end="${esc(bandEnd)}"`
        + ` title="the timeline's own sprint lens, scoped to ${esc(sprintLabel(sprint))}">`
        + `open the timeline scoped to this sprint</button>`
        + `<span class="muted">the sprint lens every sprint row sets — the timeline `
        + `keeps the event-level reading</span></p>`
      : '')
    + `</section>`;
}

/* --------------------------------------------------------------- burn-up -- */

/** The cumulative steps behind the burn-up, in the payload's own units. */
export function burnupSeries(payload, { unit = 'stories' } = {}) {
  const sprint = band(payload);
  const clock = (payload && payload.clock) || {};
  const rows = rowsOf(payload);
  const start = ts(sprint.start);
  let end = ts(clock.plan_end) || ts(sprint.planned_end) || ts(sprint.band_end)
    || ts(sprint.end);
  const now = ts(payload && payload.snapshot);
  if (start == null) {
    return {
      start: null, end: null, now, scope: [], done: [], ideal: [],
      total: 0, committedTotal: 0, doneTotal: 0, unit, points: false,
    };
  }
  if (end == null || end <= start) end = now != null && now > start ? now : start + DAY;
  const clamp = (at) => Math.max(start, Math.min(end, at));
  const weigh = (row) => (unit === 'points' ? num(row.points) : 1);
  const committedSet = new Set(sprint.committed_stories || []);
  // the scope: the plan at the start, then one step per adoption
  const adopted = rows
    .filter((row) => row.at_start === false)
    .map((row) => ({
      key: row.key,
      at: ts(row.added),
      value: weigh(row),
      points: num(row.points),
    }))
    .sort((a, b) => ((a.at == null ? start : a.at) - (b.at == null ? start : b.at))
      || compareTicketKeys(a.key, b.key));
  const committedValue = rows
    .filter((row) => row.at_start !== false && (committedSet.size === 0 || committedSet.has(row.key)))
    .reduce((sum, row) => sum + weigh(row), 0);
  const scope = [{ at: start, value: committedValue, key: null, step: 'committed' }];
  let running = committedValue;
  for (const item of adopted) {
    running += item.value;
    scope.push({
      at: clamp(item.at == null ? start : item.at), value: running,
      key: item.key, points: item.points, step: 'adopted',
    });
  }
  const total = rows.reduce((sum, row) => sum + weigh(row), 0);
  // done: cumulative at each story's own done boundary
  const doneSteps = rows
    .map((row) => ({ key: row.key, at: ts((row.boundaries || {}).done), value: weigh(row) }))
    .filter((item) => item.at != null)
    .sort((a, b) => (a.at - b.at) || compareTicketKeys(a.key, b.key));
  const done = [{ at: start, value: 0, key: null }];
  let delivered = 0;
  for (const item of doneSteps) {
    delivered += item.value;
    done.push({ at: clamp(item.at), value: delivered, key: item.key });
  }
  const ideal = [
    { at: start, value: 0 },
    { at: end, value: committedValue },
  ];
  return {
    start, end, now, scope, done, ideal,
    total, committedTotal: committedValue, doneTotal: delivered, unit,
    points: unit === 'points',
  };
}

/** The cone's two ends, from the payload's forecast (available only). */
export function burnupCone(payload, series) {
  const forecast = payload && payload.forecast;
  if (!forecast || forecast.available === false || forecast.delegate
    || !forecast.forecast || !series || series.now == null) return null;
  const block = forecastView(forecast);
  if (!block) return null;
  const { view, by } = block;
  const at = by != null && by > series.now ? by : series.end;
  return {
    at,
    from: { at: series.now, value: series.doneTotal },
    p15: num(view.p15), p50: num(view.p50), p85: num(view.p85),
    n: view.n,
    trials: num(forecast.forecast.trials),
    weeks: num(forecast.throughput && forecast.throughput.n),
  };
}

/**
 * The burn-up's frame, in viewBox units (prd/90): the plot rect the crosshair
 * overlay covers. One constant, so the picture and the hit area cannot drift.
 */
export const SPRINT_BURNUP_FRAME = Object.freeze({
  width: 640, height: 168, left: 42, right: 628, top: 10, bottom: 142,
});

/** The chart's x/y mapping — the same one the crosshair snaps in. */
export function burnupFrame(series, cone = null) {
  const frame = SPRINT_BURNUP_FRAME;
  const start = series.start;
  const end = series.end;
  const span = Math.max(1, end - start);
  const max = Math.max(1, num(series.total), cone ? num(cone.p85) : 0);
  const x = (at) => frame.left
    + ((Math.max(start, Math.min(end, at)) - start) / span) * (frame.right - frame.left);
  const y = (value) => frame.bottom
    - (Math.max(0, num(value)) / max) * (frame.bottom - frame.top);
  return { frame, x, y, max };
}

/** The committed scope the ideal line has reached by `at` (whole stories). */
export function burnupIdealAt(series, at) {
  if (!series || series.start == null || series.end == null) return null;
  const span = Math.max(1, series.end - series.start);
  const share = (Math.max(series.start, Math.min(series.end, at)) - series.start) / span;
  return Math.round(num(series.committedTotal) * share);
}

/**
 * The series at one plotted point, in the readout's own shape (prd/90 §3):
 * `scope`, `done of total`, and `ideal` unless the cone has replaced it. The
 * labels and units live here, once; the sentence builder below and the
 * per-point `<title>` both read this list.
 */
export function burnupPointValues(point, { unit = 'stories', ideal = null } = {}) {
  const values = [
    { id: 'scope', label: 'scope', value: point.scope, unit, color: 'var(--link)' },
    {
      id: 'done', label: 'done', value: point.done, of: point.total, unit,
      color: 'var(--healthy)',
    },
  ];
  if (ideal != null) {
    values.push({
      id: 'ideal', label: 'ideal', value: ideal, unit, color: 'var(--text-tertiary)',
    });
  }
  return values;
}

/**
 * The points the burn-up plots, in one list (prd/89 §D5, ui-rules UI-3/UI-14).
 *
 * One record per plotted step: the committed scope at day 1, then one per
 * adoption (scope moved) and one per story done (done moved). Each record knows
 * **both** series at that instant, which is what makes the readout honest:
 * `27 Nov · scope 61 stories · done 38 of 61 stories · ideal 52 stories` — the
 * date, what was committed by then, how much of it had landed, and the plan's
 * own position. The hit targets, the `<title>`s, the crosshair readout and the
 * text table all read `point.text`, so their counts cannot drift.
 */
export function burnupPoints(series, { cone = null } = {}) {
  if (!series || !series.scope || !series.done) return [];
  const steps = [];
  for (const step of series.scope) {
    steps.push({
      at: step.at, key: step.key, kind: step.key ? 'scope' : 'start', value: step.value,
    });
  }
  // The done series starts at zero on day 1; that instant is already the scope's
  // start point, so it is not a second point on the same day.
  for (const step of series.done) {
    if (step.key == null) continue;
    steps.push({ at: step.at, key: step.key, kind: 'done', value: step.value });
  }
  steps.sort((a, b) => (a.at - b.at)
    || ((a.kind === 'done' ? 1 : 0) - (b.kind === 'done' ? 1 : 0))
    || compareTicketKeys(a.key, b.key));
  let scope = 0;
  let done = 0;
  const total = num(series.total);
  const unit = series.unit || 'stories';
  return steps.map((step) => {
    if (step.kind === 'done') done = Math.max(done, num(step.value));
    else scope = Math.max(scope, num(step.value));
    const point = {
      at: step.at,
      key: step.key,
      kind: step.kind,
      scope,
      done,
      total,
      unit,
    };
    point.values = burnupPointValues(point, {
      unit,
      // prd/85 §4: the cone replaces the ideal line, so it is not a series here
      ideal: cone ? null : burnupIdealAt(series, step.at),
    });
    // The one sentence a tooltip, an aria-label, a text line and the crosshair
    // readout share (prd/90: one formatter, so they cannot disagree).
    point.text = crosshairSentence(point.at, point.values);
    return point;
  });
}

/**
 * The burn-up (prd/85 §4): scope, done, ideal — or a cone when the forecast
 * exists. No target line is drawn when it does not: a sprint's *plan* is the
 * ideal line, and an invented "will land" line is what the refusal forbids.
 */
export function sprintBurnup(payload, { unit = 'stories' } = {}) {
  const series = burnupSeries(payload, { unit });
  const mode = unit === 'points' ? 'points' : 'stories';
  const toggle = SPRINT_UNITS.map((id) => `<button type="button" class="chip${id === mode ? ' on' : ''}"`
    + ` data-sprint-unit="${esc(id)}" aria-pressed="${id === mode ? 'true' : 'false'}">`
    + `${esc(id)}</button>`).join('');
  const head = `<div class="sprint-panel-head"><h2 class="policy-h">burn-up</h2>`
    + `<span class="seg sprint-unit" role="group" aria-label="burn-up unit">${toggle}</span>`
    + `<span class="muted sprint-unit-note">${esc(mode === 'points'
      ? 'points, as asked — they do not track time here (r ≈ −0.05)'
      : 'stories (points do not track time in this store: r ≈ −0.05)')}</span></div>`;
  if (series.start == null) {
    return `<section class="sprint-panel sprint-burnup" data-sprint-burnup="${esc(mode)}">`
      + `${head}<p class="empty-row">this sprint has no dates in the store, so there `
      + `is no axis to burn up against</p></section>`;
  }
  const cone = burnupCone(payload, series);
  const points = burnupPoints(series, { cone });
  return `<section class="sprint-panel sprint-burnup" data-sprint-burnup="${esc(mode)}"`
    + ` data-cone="${cone ? 'true' : 'false'}" data-burnup-points="${points.length}">${head}`
    + `${burnupMarkup(series, cone, points)}`
    + burnupTextTable(points)
    + `<p class="panel-note">the scope line is a step per adoption at its adoption `
    + `time (${series.scope.length - 1} adopted); done is cumulative; `
    + `${cone ? 'the cone replaces the ideal line' : 'the ideal is the committed scope '
      + 'by the planned end'}.`
    + `${cone ? ` the cone is prd/60's P15–P85 for ${cone.n} stories, ${cone.trials} `
      + `resamples over ${cone.weeks} weeks.` : ' no cone: the forecast refuses this '
      + 'sprint, so no line is invented.'}</p></section>`;
}

/** The burn-up as one inline SVG; steps are real steps, the crosshair reads it. */
function burnupMarkup(series, cone, pointList = null) {
  const points = pointList || burnupPoints(series, { cone });
  const { frame, x, y, max } = burnupFrame(series, cone);
  const { width, height, left, right, top, bottom } = frame;
  const stepPath = (points) => points.map((point, index) => {
    const px = x(point.at).toFixed(1);
    const py = y(point.value).toFixed(1);
    if (index === 0) return `M${px} ${py}`;
    const prev = points[index - 1];
    return `L${px} ${y(prev.value).toFixed(1)} L${px} ${py}`;
  }).join(' ');

  const parts = [`<svg class="sprint-burnup-svg" data-crosshair-svg="sprint"`
    + ` viewBox="0 0 ${width} ${height}" width="100%" height="${height}" role="img"`
    + ` aria-label="${esc(`burn-up: scope ${series.total} ${series.unit}, `
      + `done ${series.doneTotal} ${series.unit}`)}">`];
  // grid: the total and the committed plan
  parts.push(`<line class="burnup-axis" x1="${left}" y1="${bottom}" x2="${right}" y2="${bottom}"></line>`);
  parts.push(`<line class="burnup-axis" x1="${left}" y1="${top}" x2="${left}" y2="${bottom}"></line>`);
  parts.push(`<text class="burnup-label" x="2" y="${top + 8}">${esc(String(max))}</text>`);
  parts.push(`<text class="burnup-label" x="2" y="${bottom}">0</text>`);
  parts.push(`<text class="burnup-label" x="${left}" y="${height - 8}">${esc(fmtDay(series.start))}</text>`);
  parts.push(`<text class="burnup-label" x="${right}" y="${height - 8}" text-anchor="end">`
    + `${esc(fmtDay(series.end))}</text>`);
  // the plan line: the committed scope by the planned end. prd/85 §4: when the
  // forecast exists its cone **replaces** it — two futures on one chart would
  // read as two claims.
  if (!cone) {
    const idealPoints = series.ideal
      .map((point) => `${x(point.at).toFixed(1)},${y(point.value).toFixed(1)}`)
      .join(' ');
    parts.push(`<polyline class="burnup-ideal" points="${idealPoints}"></polyline>`);
  }
  if (cone) {
    const base = `${x(cone.from.at).toFixed(1)},${y(cone.from.value).toFixed(1)}`;
    const end = x(cone.at).toFixed(1);
    parts.push(`<polygon class="burnup-cone" points="${base} ${end},${y(cone.p85).toFixed(1)}`
      + ` ${end},${y(cone.p15).toFixed(1)}"><title>${esc(`P15–P85 ${cone.p15}–${cone.p85} of `
      + `${cone.n} by ${fmtDay(cone.at)} · ${cone.trials} resamples, ${cone.weeks} weeks`)}</title></polygon>`);
    parts.push(`<line class="burnup-cone-line" x1="${x(cone.from.at).toFixed(1)}"`
      + ` y1="${y(cone.from.value).toFixed(1)}" x2="${end}" y2="${y(cone.p50).toFixed(1)}">`
      + `<title>${esc(`P50 ${cone.p50} of ${cone.n} by ${fmtDay(cone.at)}`)}</title></line>`);
  }
  // scope: a step per adoption, each with the story and the adoption time
  parts.push(`<path class="burnup-scope" d="${stepPath(series.scope)}"></path>`);
  for (const step of series.scope) {
    if (!step.key) continue;
    parts.push(`<circle class="burnup-step" data-step="${esc(step.key)}"`
      + ` cx="${x(step.at).toFixed(1)}" cy="${y(step.value).toFixed(1)}" r="3">`
      + `<title>${esc(`${step.key} adopted ${fmtDay(step.at)} · scope now ${step.value} `
        + `${series.unit}`)}</title></circle>`);
  }
  // done: cumulative
  parts.push(`<path class="burnup-done" d="${stepPath(series.done)}"></path>`);
  for (const step of series.done) {
    if (!step.key) continue;
    parts.push(`<circle class="burnup-done-tick" data-done="${esc(step.key)}"`
      + ` cx="${x(step.at).toFixed(1)}" cy="${y(step.value).toFixed(1)}" r="2.5">`
      + `<title>${esc(`${step.key} done ${fmtDay(step.at)} · ${step.value} ${series.unit}`)}</title>`
      + `</circle>`);
  }
  // the now line. UI-10 (2026-11-29 QA): the label is centred on the snapshot,
  // so a snapshot at the plot's right edge hangs half its width outside — the
  // same clamp the Gantt uses.
  if (series.now != null && series.now > series.start && series.now < series.end) {
    parts.push(`<line class="burnup-now" x1="${x(series.now).toFixed(1)}" y1="${top}"`
      + ` x2="${x(series.now).toFixed(1)}" y2="${bottom}"></line>`);
    parts.push(`<text class="burnup-label burnup-now-label" x="${nowLabelX(x(series.now), width)}"`
      + ` y="${top + 8}" text-anchor="middle">now</text>`);
  }
  // prd/89 §D5 (ui-rules UI-3): ONE hit target per plotted point, drawn last so
  // it sits above the marks. It is invisible (transparent fill, pointer-events
  // all) but focusable, so hover *and* keyboard focus both read the value.
  for (const [index, point] of points.entries()) {
    const value = point.kind === 'done' ? point.done : point.scope;
    parts.push(`<circle class="burnup-hit" data-burnup-point="${index}"`
      + ` cx="${x(point.at).toFixed(1)}" cy="${y(value).toFixed(1)}" r="9"`
      + ` fill="transparent" pointer-events="all" tabindex="0" role="img"`
      + ` aria-label="${esc(point.text)}"><title>${esc(point.text)}</title></circle>`);
  }
  // prd/90 (UI-14): the crosshair layer and the one overlay that owns the plot
  // rect. The resting marker is the last sample's done value, so leaving the
  // chart still reads as a chart.
  parts.push(`<text class="burnup-axis-title" x="${left + 4}" y="${top + 8}">${esc(series.unit)}</text>`);
  const seriesList = [
    { id: 'scope', color: 'var(--link)' },
    { id: 'done', color: 'var(--healthy)' },
    ...(cone ? [] : [{ id: 'ideal', color: 'var(--text-tertiary)' }]),
  ];
  const lastPoint = points.length ? points[points.length - 1] : null;
  const lastValue = lastPoint
    ? (lastPoint.values.find((value) => value.id === 'done') || lastPoint.values[0])
    : null;
  parts.push(crosshairSvgMarkup({
    plot: frame,
    series: seriesList,
    last: lastValue
      ? { x: x(lastPoint.at), y: y(lastValue.value), color: lastValue.color }
      : null,
    label: `burn-up: ${points.length} points. Move the pointer over the plot, or focus `
      + 'it and use the arrow keys, to read every series at a day.',
    describedBy: 'sprint-burnup-readout',
  }));
  parts.push('</svg>');
  return `<div class="crosshair-chart" data-crosshair-chart="sprint">${parts.join('')}`
    + `${crosshairReadoutMarkup('sprint-burnup-readout')}</div>`
    + `<p class="sprint-legend"><span class="legend-key scope">scope</span>`
    + `<span class="legend-key done">done</span>`
    + `<span class="legend-key ideal">${cone ? 'cone (P15–P85)' : 'ideal'}</span></p>`;
}

/**
 * The crosshair's samples for the sprint burn-up (prd/90): one per plotted
 * point, with the same x/y mapping the SVG used and the values `burnupPoints`
 * already shaped. main.js wires it after the HTML is in the document, so
 * scrubbing never re-renders the chart.
 */
export function sprintBurnupCrosshair(series, cone = null) {
  const { frame, x, y } = burnupFrame(series, cone);
  const points = burnupPoints(series, { cone });
  const samples = points.map((point, index) => ({
    index,
    at: point.at,
    x: x(point.at),
    values: point.values.map((value) => ({ ...value, y: y(value.value) })),
  }));
  return { plot: frame, samples };
}

/** The same geometry from the page payload — what main.js wires after a paint. */
export function sprintCrosshair(payload, { unit = 'stories' } = {}) {
  const series = burnupSeries(payload, { unit });
  if (series.start == null) return { plot: SPRINT_BURNUP_FRAME, samples: [] };
  return sprintBurnupCrosshair(series, burnupCone(payload, series));
}


/**
 * The burn-up as text: one line per plotted point, the same sentence the hit
 * target carries (prd/89 §D5: `<title>` alone is not enough — the values are
 * also selectable text, and a screen reader reaches them without hovering).
 */
export function burnupTextTable(points) {
  const list = points || [];
  const body = list.length
    ? list.map((point) => esc(point.text)).join('\n')
    : 'no plotted point: the sprint has no adoption and no close date';
  return `<details class="sprint-burnup-text" data-burnup-lines="${list.length}">
    <summary>the burn-up as text · ${list.length} point${list.length === 1 ? '' : 's'}</summary>
    <pre class="mono">${body}</pre></details>`;
}

/* ---------------------------------------------------------- scope strip -- */

/**
 * The scope strip (prd/85 §3/§4): one tick per adopted story at its adoption
 * time, labelled on hover. This is how "was it planned?" is answered with a
 * date instead of an adjective.
 */
export function sprintScopeStrip(payload) {
  const sprint = band(payload);
  const rows = rowsOf(payload);
  const start = ts(sprint.start);
  const clock = (payload && payload.clock) || {};
  const end = ts(clock.plan_end) || ts(sprint.planned_end) || ts(sprint.band_end);
  const adopted = rows.filter((row) => row.at_start === false);
  const committed = rows.filter((row) => row.at_start !== false);
  if (start == null || end == null) {
    return `<section class="sprint-panel sprint-scope" data-sprint-scope="0">`
      + `<h2 class="policy-h">was it planned?</h2>`
      + `<p class="empty-row">this sprint has no dates, so an adoption cannot be `
      + `placed on an axis; ${esc(committed.length)} stories carry the at-start `
      + `marker and ${esc(adopted.length)} do not</p></section>`;
  }
  if (!adopted.length) {
    return `<section class="sprint-panel sprint-scope" data-sprint-scope="0" data-adopted="0">`
      + `<h2 class="policy-h">was it planned?</h2>`
      + `<p class="sprint-flat">every one of the ${esc(rows.length)} member stories was `
      + `committed at the sprint's start — the scope never moved, so there is one `
      + `flat line and no adoption tick</p></section>`;
  }
  const width = 640;
  const height = 56;
  const left = 42;
  const right = width - 12;
  const span = Math.max(1, end - start);
  const x = (at) => left + ((Math.max(start, Math.min(end, at)) - start) / span) * (right - left);
  const sorted = [...adopted].sort((a, b) => {
    const at = ts(a.added);
    const bt = ts(b.added);
    return ((at == null ? start : at) - (bt == null ? start : bt))
      || compareTicketKeys(a.key, b.key);
  });
  // prd/89 §D5: a tick is a value too — a `<title>`, an aria-label and a focus
  // stop, reading `19 Oct · DEMO-56577 adopted · scope 27` where 27 is how many
  // stories the sprint held once this one joined.
  const ticks = sorted.map((row, index) => {
    const at = ts(row.added);
    const when = at == null ? start : at;
    const height2 = 8 + Math.min(18, num(row.points) * 3);
    const scope = committed.length + index + 1;
    const text = `${fmtDay(when)} · ${row.key} adopted · scope ${scope}`;
    return `<g class="scope-tick" data-scope-key="${esc(row.key)}" tabindex="0"`
      + ` role="img" aria-label="${esc(text)}">`
      + `<rect x="${(x(when) - 1.5).toFixed(1)}" y="${(height - 18 - height2).toFixed(1)}"`
      + ` width="3" height="${height2.toFixed(1)}" pointer-events="all"></rect>`
      + `<title>${esc(text)}</title></g>`;
  }).join('');
  const count = adopted.length;
  return `<section class="sprint-panel sprint-scope" data-sprint-scope="${count}"`
    + ` data-adopted="${count}">`
    + `<h2 class="policy-h">was it planned? · ${count} adopted of ${rows.length}</h2>`
    + `<svg class="sprint-scope-svg" viewBox="0 0 ${width} ${height}" width="100%"`
    + ` height="${height}" role="img" aria-label="${esc(`${count} stories adopted into `
      + `this sprint after it started`)}">`
    + `<line class="scope-axis" x1="${left}" y1="${height - 18}" x2="${right}"`
    + ` y2="${height - 18}"></line>`
    + `<text class="burnup-label" x="${left}" y="${height - 4}">${esc(fmtDay(start))}</text>`
    + `<text class="burnup-label" x="${right}" y="${height - 4}" text-anchor="end">`
    + `${esc(fmtDay(end))}</text>${ticks}</svg>`
    + `<p class="panel-note">${count} stories were added after the sprint started, `
    + `of ${rows.length} in it (the tick's height is its points); `
    + `${committed.length} were committed at the start. Adopted is a fact with a `
    + `date, never folded into the committed number.</p></section>`;
}

/* ----------------------------------------------------------------- gantt -- */

/** The x window of the sprint: its start to its planned end (or its close).
 *
 * An active sprint's `band_end` is the snapshot; the chart's question is the
 * sprint, so the axis runs to the **plan's** end and the part after `now` is
 * hatched (prd/85 §7). A closed sprint ran to its measured end.
 */
export function sprintWindow(payload) {
  const sprint = band(payload);
  const clock = (payload && payload.clock) || {};
  const start = ts(sprint.start);
  const planEnd = ts(clock.plan_end) || ts(sprint.planned_end);
  const measured = ts(sprint.band_end) || ts(sprint.end);
  const end = sprint.open ? (planEnd || measured) : (measured || planEnd);
  if (start != null && end != null && end > start) return { from: start, to: end };
  return null;
}

/**
 * The rows the sprint Gantt draws: the member stories in the payload's own
 * shape, with the four options the shared component reads (prd/85 §7).
 *
 *  - `lead_in` — created before the sprint started: the grey lead-in says the
 *    story arrived late, it did not begin here;
 *  - `adopted_at` — `at_start: false` rows carry their membership timestamp;
 *  - `future` — an open row is hatched from `now` to the sprint's end;
 *  - `collapsed` — a finished row is one tick unless "show done" is on.
 */
export function sprintGanttRows(payload, { showDone = false } = {}) {
  const win = sprintWindow(payload);
  const rows = rowsOf(payload).map((row) => {
    const created = ts(row.created);
    const added = ts(row.added);
    const done = ts((row.boundaries || {}).done);
    return {
      ...row,
      lead_in: win && created != null && created < win.from ? row.created : null,
      adopted_at: row.at_start === false && added != null
        ? Math.max(win ? win.from : added, added) : null,
      future: Boolean(row.censored),
      collapsed: Boolean(!showDone && done != null),
    };
  });
  return orderRows(rows, 'now');
}

/** The geometry: `ganttGeometry` with the sprint-day axis (prd/84's option). */
export function sprintGanttGeometry(payload, {
  showDone = false, titles = null, width = null,
} = {}) {
  const win = sprintWindow(payload);
  const rows = sprintGanttRows(payload, { showDone });
  const start = win ? win.from : null;
  // prd/85 §7: `x = sprint day 1…N`. Day 1 is the sprint's **start**, not a
  // midnight, so the ticks are named here (`axis.ticks`) rather than derived
  // by the calendar grid — the option the shared component accepts.
  let ticks = [];
  if (start != null) {
    const days = Math.max(1, Math.round((win.to - start) / DAY));
    const every = days <= 20 ? 1 : (days <= 45 ? 2 : 7);
    for (let day = 1; day <= days; day += every) ticks.push(start + (day - 1) * DAY);
  }
  return ganttGeometry({
    rows,
    window: win,
    now: payload && payload.snapshot,
    medians: (payload && payload.segment_medians) || {},
    titles,
    // UI-10: the frame follows the pane main.js measured; 1120 otherwise.
    ...(width ? { width } : {}),
    axis: {
      step: 'day',
      ticks,
      label: (ms) => {
        if (start == null) return fmtDay(ms);
        const day = Math.round((ms - start) / DAY) + 1;
        return day >= 1 && day <= 400 ? `day ${day}` : fmtDay(ms);
      },
    },
  });
}

/** The Gantt block: the SVG, the "show done" toggle and the row count. */
export function sprintGantt(payload, {
  showDone = false, from = 0, to = null, titles = null, width = null,
} = {}) {
  const win = sprintWindow(payload);
  if (!win) {
    return `<section class="sprint-panel sprint-gantt-block" data-sprint-gantt="0">`
      + `<h2 class="policy-h">where each story is</h2>`
      + `<p class="empty-row">this sprint has no window in the store, so there is no `
      + `axis to clip the rows to</p></section>`;
  }
  const geometry = sprintGanttGeometry(payload, { showDone, titles, width });
  const slice = ganttWindow(geometry, { from, to });
  const svg = ganttMarkup(geometry, {
    from: slice.from, to: slice.to,
    title: `stories of ${sprintLabel(band(payload))}`,
  });
  const doneCount = rowsOf(payload)
    .filter((row) => ts((row.boundaries || {}).done) != null).length;
  const dayCount = Math.max(1, Math.round((win.to - win.from) / DAY));
  const toggle = doneCount
    ? `<button type="button" class="chip${showDone ? ' on' : ''}"`
      + ` data-sprint-showdone="1" aria-pressed="${showDone ? 'true' : 'false'}"`
      + ` title="done rows collapse to one tick at their close; show them for their `
      + `whole history">show done (${doneCount})</button>`
    : '';
  return `<section class="sprint-panel sprint-gantt-block" data-sprint-gantt="${geometry.rows.length}">`
    + `<div class="sprint-panel-head"><h2 class="policy-h">where each story is</h2>`
    + `<span class="muted">sprint day 1–${esc(dayCount)}`
    + ` · one row per member story, clipped to the sprint</span>${toggle}</div>`
    + `<div class="sprint-gantt">${svg}</div>`
    + (slice.virtual
      ? `<p class="panel-note">showing rows ${slice.from + 1}–${slice.to} of `
        + `${slice.total} (80-row budget); the text list below has every row</p>`
      : '')
    + `<p class="panel-note">a grey lead-in marks work that predates the sprint; the `
    + `hatched tail is after the snapshot, not a phase; a triangle is an adoption `
    + `tick; a dotted line is a boundary the store never measured.</p></section>`;
}

/* ------------------------------------------------------------------ risk -- */

/**
 * The ranking formula (prd/85 §6): `points × age in the current segment ×
 * (in the sprint ? 1 : 0)`. A row with no measured age scores 0 and floats to
 * the end of its group — it is unmeasured, not safe.
 */
export function riskScore(row, inSprint = true) {
  const points = num(row && row.points);
  const hours = row && row.current ? Number(row.current.hours) : NaN;
  const age = Number.isFinite(hours) && hours > 0 ? hours : 0;
  return (inSprint === false ? 0 : 1) * points * age;
}

/**
 * The risk rows, ranked and grouped (prd/85 §6).
 *
 * The set is the sprint's **at-risk** rows — the ones it did not deliver by its
 * own close (or has not delivered at the snapshot, while it runs), which is the
 * same set the head counts. A delivered row is not a chase.
 *
 * Rows with **no assignee** sort first inside their group: there is nobody to
 * chase, which is a different action from chasing. `rowOwner()` decides the
 * owner, so a pre-86 store shows the actor with its honest label rather than a
 * dash (the prd/84 fix; not reintroduced here).
 */
/**
 * Which stories came into this sprint from an earlier one, and from where.
 *
 * UI-8 (2026-11-29 QA §3.5): the risk table's `carried in?` cell was `—` on
 * every row, because it read `row.carried_in` — a field the sprint payload
 * never puts on a member row. The payload *does* carry the fact twice: the
 * band's `carried_in` key list and `carry_over.in[]` with the first sprint the
 * story was committed to. The honest cell is therefore `no` (not carried in)
 * or `yes · S352` (carried in, and from where) — never a dash.
 */
export function carryInIndex(payload) {
  const index = new Map();
  const carry = (payload && payload.carry_over) || {};
  for (const item of carry.in || []) {
    if (!item || !item.key) continue;
    index.set(String(item.key).toUpperCase(), {
      sprintNo: item.first_sprint_no == null ? null : item.first_sprint_no,
    });
  }
  const band = (payload && payload.sprint) || {};
  for (const key of band.carried_in || []) {
    const norm = String(key).toUpperCase();
    if (!index.has(norm)) index.set(norm, { sprintNo: null });
  }
  return index;
}

export function carryInCell(item) {
  if (!item || !item.carriedIn) return 'no';
  const no = item.carriedFrom;
  return no == null ? 'yes' : `yes · S${no}`;
}

export function riskRows(payload) {
  const carry = carryInIndex(payload);
  return rowsOf(payload)
    .filter((row) => {
      // `outcome` is the band's own verdict for this membership; an older
      // payload without it falls back to "still open".
      if (row.outcome) return row.outcome !== 'by_end';
      return row.censored !== false;
    })
    .map((row) => {
    const owner = rowOwner(row);
    const current = row.current || {};
    const hours = current.hours == null ? null : num(current.hours);
    const carried = carry.get(String(row.key || '').toUpperCase()) || null;
    return {
      row,
      key: row.key,
      owner,
      ownerId: owner ? owner.value : 'unassigned',
      hours,
      score: riskScore(row),
      segment: current.segment || null,
      segmentLabel: current.segment ? spanLabel(current.segment) : 'unmeasured',
      why: firstClause(row.answer),
      carriedIn: Boolean(carried) || Boolean(row.carried_in),
      carriedFrom: carried ? carried.sprintNo : null,
      done: ts((row.boundaries || {}).done) != null,
    };
  });
}

function byChase(a, b) {
  // unassigned first, then the formula, then the age, then the key
  if (!a.owner && b.owner) return -1;
  if (a.owner && !b.owner) return 1;
  if (b.score !== a.score) return b.score - a.score;
  const ah = a.hours == null ? -1 : a.hours;
  const bh = b.hours == null ? -1 : b.hours;
  if (bh !== ah) return bh - ah;
  return compareTicketKeys(a.key, b.key);
}

/** The groups the table draws: by now-segment (default) or by owner. */
export function riskGroups(payload, { groupBy = 'segment' } = {}) {
  const rows = riskRows(payload);
  const groups = new Map();
  for (const item of rows) {
    const id = groupBy === 'owner' ? item.ownerId : (item.segment || 'unmeasured');
    const label = groupBy === 'owner'
      ? (item.owner ? item.ownerId : 'unassigned')
      : (item.segment ? spanLabel(item.segment) : 'unmeasured');
    if (!groups.has(id)) groups.set(id, { id, label, rows: [], score: 0 });
    const group = groups.get(id);
    group.rows.push(item);
    group.score = Math.max(group.score, item.score);
  }
  const list = [...groups.values()];
  for (const group of list) group.rows.sort(byChase);
  if (groupBy === 'owner') {
    // "who is overloaded": unassigned first, then the biggest list
    list.sort((a, b) => {
      if (a.id === 'unassigned') return -1;
      if (b.id === 'unassigned') return 1;
      return (b.rows.length - a.rows.length) || a.label.localeCompare(b.label);
    });
  } else {
    // the segment that holds the worst row first
    list.sort((a, b) => (b.score - a.score) || a.label.localeCompare(b.label));
  }
  for (const group of list) group.count = group.rows.length;
  return list;
}

/**
 * The risk table (prd/85 §6).
 *
 * `why` is the first clause of the ticket's own answer, never a sentence this
 * page invents. The owner column is labelled `assignee` only when the store can
 * actually split the two owners; a pre-86 store says `assigned?` and prints the
 * actor with its honest label.
 */
export function sprintRisk(payload, {
  base = '', groupBy = 'segment', titles = null, prefix = null,
} = {}) {
  const groups = riskGroups(payload, { groupBy });
  const total = rowsOf(payload).length;
  const risks = groups.reduce((sum, group) => sum + group.count, 0);
  const ownerKnown = Boolean(payload && payload.owner_kind_known);
  const toggle = SPRINT_GROUPS.map((id) => `<button type="button" class="chip${id === groupBy ? ' on' : ''}"`
    + ` data-sprint-group="${esc(id)}" aria-pressed="${id === groupBy ? 'true' : 'false'}">`
    + `${esc(id === 'owner' ? 'group by owner' : 'group by segment')}</button>`).join('');
  if (!groups.length) {
    return `<section class="sprint-panel sprint-risk" data-sprint-risk="0">`
      + `<div class="sprint-panel-head"><h2 class="policy-h">what to chase</h2>`
      + `<span class="seg" role="group" aria-label="risk grouping">${toggle}</span></div>`
      + `<p class="empty-row">this sprint delivered every member story by its own `
      + `close, so there is nothing to chase</p></section>`;
  }
  const ownerHead = ownerKnown ? 'assignee' : 'assigned?';
  const body = groups.map((group) => {
    const head = `<tr class="sprint-risk-group"><th colspan="6" scope="colgroup">`
      + `${esc(group.label)} · ${group.count}</th></tr>`;
    const rows = group.rows.map((item) => {
      const row = item.row;
      const who = item.owner
        ? `<span class="${item.owner.field === 'assignee' ? '' : 'sprint-actor'}"`
          + ` title="${esc(item.owner.field === 'assignee' ? 'assignee' : 'actor (assignee or reporter) — this store does not split them')}">`
          + `${esc(item.owner.value)}</span>`
        : `<span class="muted"${row.owner_kind ? ' title="unassigned — the store splits the two owners and this story has none"' : ''}>unassigned</span>`;
      const label = `${row.key}, ${row.state || 'unknown state'}, `
        + `${item.segmentLabel} for ${item.hours == null ? 'an unmeasured time' : fmtHours(item.hours)}`
        + `, ${item.owner ? `${item.owner.field === 'assignee' ? 'assignee' : 'actor (assignee or reporter)'} ${item.owner.value}` : 'unassigned'}`
        + `${item.carriedIn ? `, carried in from ${item.carriedFrom == null ? 'an earlier sprint' : `S${item.carriedFrom}`}` : ''}`
        + `${item.why ? `, why: ${item.why}` : ''}`;
      return `<tr class="row" data-risk-key="${esc(row.key)}" tabindex="0"`
        + ` aria-label="${esc(label)}">`
        // UI-1: title-mode `hover` — the cell is 190 px and already carries the
        // points badge beside the key (a measured 6 characters of room), so an
        // inline title would both clip the badge and show a four-letter stub.
        + `<td class="c-id">${ticketLink(row.key, { base, titleMap: titles, prefix })}`
        + `${num(row.points) ? `<span class="muted"> ${num(row.points)} pts</span>` : ''}</td>`
        + `<td class="c-phase">${esc(item.segmentLabel)}</td>`
        + `<td class="c-dur num">${item.hours == null ? '—' : esc(fmtHours(item.hours))}</td>`
        + `<td class="c-who">${who}</td>`
        + `<td class="c-why">${esc(item.why || '—')}</td>`
        + `<td class="c-carry" title="${esc(item.carriedIn
          ? (item.carriedFrom == null
            ? 'committed to an earlier sprint and carried into this one'
            : `committed to S${item.carriedFrom} and carried into this one`)
          : 'committed in this sprint: not carried in from an earlier one')}">${esc(carryInCell(item))}</td></tr>`;
    }).join('');
    return `${head}${rows}`;
  }).join('');
  return `<section class="sprint-panel sprint-risk" data-sprint-risk="${risks}"`
    + ` data-sprint-grouped="${esc(groupBy)}">`
    + `<div class="sprint-panel-head"><h2 class="policy-h">what to chase · ${risks} of `
    + `${total} member stor${total === 1 ? 'y' : 'ies'}</h2>`
    + `<span class="seg" role="group" aria-label="risk grouping">${toggle}</span></div>`
    + `<table class="table compact sprint-risk-table"><thead><tr>`
    + `<th class="c-id">story</th><th class="c-phase">now segment</th>`
    + `<th class="c-dur num">age</th><th class="c-who">${ownerHead}</th>`
    + `<th class="c-why">why</th><th class="c-carry">carried in?</th>`
    + `</tr></thead><tbody>${body}</tbody></table>`
    + `<p class="panel-note">${risks} of ${total} member stories were not delivered by `
    + `this sprint's own close (or are not delivered yet, while it runs). Ranked by `
    + `points × age in the current segment; rows with no assignee come first, because `
    + `there is nobody to chase. &ldquo;Why&rdquo; is the first clause of the ticket's `
    + `own answer, never a new finding.`
    + `${ownerKnown ? '' : ' This store does not split assignee from reporter, so the '
      + 'column is the store\'s actor (assignee or reporter).'}</p></section>`;
}

/* ------------------------------------------------------------ carry-over -- */

/** Carry-over (prd/85 §8): counted and named, in and out, never inferred. */
export function sprintCarry(payload, { base = '', titles = null, prefix = null } = {}) {
  if (!payload) return '';
  const carry = payload.carry_over || {};
  const into = carry.in || [];
  const out = carry.out || [];
  // UI-1: a carry list item is a key on its own list row (685 px per column),
  // so the title goes inline, capped so the suffix ("from S352") stays on the
  // same line.
  const keys = (list, withOwner) => (list.length
    ? `<ul class="sprint-carry-list">${list.slice(0, 60).map((item) => {
      const from = item.first_sprint != null
        ? ` <span class="muted">from ${esc(labelOf(item.first_sprint, item.first_sprint_no))}</span>`
        : '';
      const stuck = item.segment
        ? ` <span class="muted">· ${esc(spanLabel(item.segment))}`
          + `${item.hours == null ? '' : ` for ${esc(fmtHours(item.hours))}`}</span>`
        : '';
      return `<li>${ticketLink(item.key, {
        base, titles: 'inline', budget: SPRINT_CARRY_CHARS, titleMap: titles, prefix,
      })}${withOwner ? from : stuck}</li>`;
    }).join('')}${list.length > 60
      ? `<li class="muted">+${list.length - 60} more</li>` : ''}</ul>`
    : '<p class="muted">none</p>');
  return `<section class="sprint-panel sprint-carry-block" data-sprint-carry="${into.length}:${out.length}">`
    + `<h2 class="policy-h">carried in · will carry out</h2>`
    + `<div class="sprint-carry-cols">`
    + `<div class="sprint-carry-col" data-carry="in">`
    + `<h3>carried in · ${into.length}</h3>`
    + `<p class="panel-note">${esc(carry.in_basis || 'from an earlier sprint')}</p>`
    + `${keys(into, true)}</div>`
    + `<div class="sprint-carry-col" data-carry="out">`
    + `<h3>will carry out · ${out.length}</h3>`
    + `<p class="panel-note">${esc(carry.out_basis || 'open now')}</p>`
    + `${keys(out, false)}</div></div></section>`;
}

/* --------------------------------------------------------------- history -- */

/** One history bar: delivery share, committed vs adopted, a refusal mark. */
function historyBar(row, { selected = false, maxStories = 1 } = {}) {
  const stories = Math.max(1, num(row.stories));
  const done = num(row.done_by_end);
  const committed = row.committed == null ? stories : num(row.committed);
  const adopted = row.adopted == null ? 0 : num(row.adopted);
  const height = 12 + Math.round(32 * (stories / Math.max(1, maxStories)));
  const doneShare = Math.min(100, Math.round((done / stories) * 100));
  const committedShare = Math.min(100, Math.round((committed / stories) * 100));
  const adoptedShare = Math.min(100, Math.round((adopted / stories) * 100));
  const refused = Boolean(row.forecast_refusal);
  const checked = Boolean(row.forecast_checked);
  const label = `${labelOf(row.sprint_id, row.sprint_no)} · ${done}/${stories} done`
    + ` · ${committed} committed · ${adopted} adopted`
    + `${checked ? (row.forecast_available ? ' · forecast available' : ' · forecast refused')
      : (refused ? ' · forecast cannot run (too little history at its start)' : '')}`;
  const title = refused
    ? `${label} — ${row.forecast_refusal}`
    : `${label}${row.start ? ` · ${fmtDaySpan(ts(row.start), ts(row.band_end) || ts(row.planned_end) || ts(row.start))}` : ' · dates unknown'}`;
  return `<button type="button" class="sprint-hist-bar${row.open ? ' open' : ''}${selected ? ' selected' : ''}${refused ? ' refused' : ''}"`
    + ` data-sprint-open="${esc(row.sprint_id)}" style="height:${height}px;--done:${doneShare}%"`
    + ` aria-pressed="${selected ? 'true' : 'false'}" aria-label="${esc(label)}"`
    + ` title="${esc(title)}">`
    + `<span class="sprint-hist-stack">`
    + `<span class="sprint-hist-committed" style="height:${committedShare}%"></span>`
    + `<span class="sprint-hist-adopted" style="height:${adoptedShare}%"></span>`
    + `</span>`
    + `<span class="sprint-hist-fill" style="height:${doneShare}%"></span>`
    + `<span class="sprint-hist-name mono">${esc(labelOf(row.sprint_id, row.sprint_no))}</span>`
    + `${refused ? '<span class="sprint-hist-mark" aria-hidden="true">▲</span>' : ''}`
    + `</button>`;
}

/** The rail's chips for one search (prd/85 §9) — the input re-renders only these. */
export function sprintRailChips(payload, { query = '' } = {}) {
  const history = (payload && payload.history) || {};
  const all = history.all || [];
  const selected = payload && payload.sprint ? payload.sprint.sprint_id : null;
  const needle = String(query || '').trim().toLowerCase();
  const matches = (row) => {
    if (!needle) return true;
    const id = `s${row.sprint_id}`;
    const no = row.sprint_no == null ? '' : `s${row.sprint_no}`;
    return id.includes(needle) || no.includes(needle)
      || String(row.sprint_id) === needle || String(row.sprint_no) === needle;
  };
  const rail = all.slice()
    .sort((a, b) => String(b.start || '').localeCompare(String(a.start || ''))
      || b.sprint_id - a.sprint_id)
    .filter(matches);
  const chips = rail.map((row) => {
    const isSelected = String(row.sprint_id) === String(selected);
    const label = `${labelOf(row.sprint_id, row.sprint_no)} · ${num(row.done_by_end)}/`
      + `${num(row.stories)} done`;
    return `<button type="button" class="sprint-rail-chip${isSelected ? ' selected' : ''}"`
      + ` data-sprint-open="${esc(row.sprint_id)}" aria-pressed="${isSelected ? 'true' : 'false'}"`
      + ` title="${esc(label)}${row.start ? ` · ${esc(fmtDaySpan(ts(row.start), ts(row.band_end) || ts(row.planned_end) || ts(row.start)))}` : ' · dates unknown'}">`
      + `<span class="mono">${esc(labelOf(row.sprint_id, row.sprint_no))}</span>`
      + `<span class="muted num">${num(row.done_by_end)}/${num(row.stories)}</span></button>`;
  }).join('');
  return chips || '<p class="muted">no sprint matches that number</p>';
}

/**
 * The history strip (prd/85 §9): the last 12 sprints as bars, every sprint on a
 * searchable rail. No card wall.
 */
export function sprintHistory(payload, { query = '' } = {}) {
  const history = (payload && payload.history) || {};
  const recent = history.recent || [];
  const all = history.all || [];
  if (!all.length) {
    return `<section class="sprint-panel sprint-history" data-sprint-history="0">`
      + `<h2 class="policy-h">the last sprints</h2>`
      + `<p class="empty-row">this store holds no sprint object, so there is no history `
      + `to compare against</p></section>`;
  }
  const selected = payload && payload.sprint ? payload.sprint.sprint_id : null;
  const maxStories = Math.max(1, ...recent.map((row) => num(row.stories)));
  const bars = recent.map((row) => historyBar(row, {
    selected: String(row.sprint_id) === String(selected), maxStories,
  })).join('');
  return `<section class="sprint-panel sprint-history" data-sprint-history="${all.length}">`
    + `<div class="sprint-panel-head"><h2 class="policy-h">the last `
    + `${recent.length} sprints</h2>`
    + `<span class="muted">bar height = stories · fill = done by end · `
    + `${esc(history.mark_basis || 'a mark is a forecast that cannot run')}</span></div>`
    + `<div class="sprint-hist-bars" role="group" aria-label="the last sprints">${bars}</div>`
    + `<p class="sprint-legend sprint-hist-legend">`
    + `<span class="legend-key committed">committed</span>`
    + `<span class="legend-key adopted">adopted</span>`
    + `<span class="legend-key delivered">delivered by end</span>`
    + `<span class="legend-key refused">▲ forecast cannot run</span></p>`
    + `<details class="sprint-rail" data-sprint-rail="${all.length}">`
    + `<summary>every sprint (${all.length}) — search by number</summary>`
    + `<label class="sprint-rail-search">number or id`
    + `<input type="search" data-sprint-search="1" value="${esc(query)}"`
    + ` placeholder="353" aria-label="filter the sprint rail by number or id"></label>`
    + `<div class="sprint-rail-chips" data-sprint-rail-chips="1">`
    + `${sprintRailChips(payload, { query })}</div>`
    + `</details></section>`;
}

/* ------------------------------------------------------------- text list -- */

/** The page as Markdown: the head, every row as a sentence, the carry-over. */
export function sprintText(payload, { unit = 'stories', showDone = false } = {}) {
  if (!payload) return '';
  const sprint = band(payload);
  const clock = payload.clock || {};
  const rows = rowsOf(payload);
  const done = num(sprint.done_by_end ?? sprint.done);
  const win = sprintWindow(payload);
  const head = [
    `${sprintLabel(sprint)} · ${sprint.state || (sprint.open ? 'active' : 'unknown')}`,
    win ? fmtDaySpan(win.from, win.to) : 'dates unknown',
    clock.day != null ? `day ${clock.day} of ${clock.days}` : '',
    `${rows.length} stories · ${num(sprint.points)} pts`,
    sprint.committed == null ? ''
      : `${num(sprint.committed)} committed · ${num(sprint.adopted)} adopted`,
    `${done} done`,
    `at risk ${num((payload.at_risk || {}).count)}`,
  ].filter(Boolean).join(' · ');
  const forecast = payload.forecast;
  let forecastLine = 'forecast: not fetched';
  if (forecast) {
    const reasons = (forecast.assess && forecast.assess.reasons) || [];
    if (forecast.available === false || (forecast.delegate && !forecast.forecast)) {
      forecastLine = `forecast: ${(reasons[0] && reasons[0].sentence)
        || forecast.note || 'refused'}`;
    } else {
      const block = forecastView(forecast);
      forecastLine = block
        ? `forecast: P50 ${block.view.p50} · P85 ${block.view.p85} of ${block.view.n}`
        : 'forecast: no interval';
    }
  }
  const geometry = sprintGanttGeometry(payload, { showDone });
  const carry = payload.carry_over || {};
  const lines = [
    head,
    forecastLine,
    `${unit === 'points' ? 'unit: points (they do not track time here)'
      : 'unit: stories (points do not track time here)'}`,
    '',
    ganttText(geometry),
    '',
    `carried in: ${num(carry.count_in)} · will carry out: ${num(carry.count_out)}`,
  ];
  return lines.join('\n');
}

/** The `<details>` text alternative: the same sentences as the copy button. */
export function sprintDetails(payload, { unit = 'stories', showDone = false } = {}) {
  const rows = rowsOf(payload);
  return `<details class="sprint-text" data-sprint-text="${rows.length}">`
    + `<summary>the sprint as text · ${rows.length} row${rows.length === 1 ? '' : 's'}</summary>`
    + `<pre class="mono">${esc(sprintText(payload, { unit, showDone }))}</pre></details>`;
}

/* ------------------------------------------------------------------ page -- */

/**
 * The whole page body, in the PRD's order (prd/85 §1–§9). `unit`, `groupBy`,
 * `showDone`, `query` and `from`/`to` are the view state main.js owns.
 */
export function sprintMarkup(payload, {
  base = '', unit = 'stories', groupBy = 'segment', showDone = false,
  query = '', from = 0, to = null, titles = null, width = null,
} = {}) {
  if (!payload) return '<p class="empty-row">Loading the sprint…</p>';
  // UI-1: the one shared prefix over every key this page labels, so the baked
  // labels (risk cell, carry list) strip the same words the Gantt's rows do.
  const prefix = visibleTitlePrefix(
    [
      ...rowsOf(payload).map((row) => row.key),
      ...(((payload.carry_over || {}).in) || []).map((item) => item.key),
      ...(((payload.carry_over || {}).out) || []).map((item) => item.key),
    ],
    titles,
  );
  // UI-20/§6.11: the chart comes second, immediately after the identity line;
  // the commitment card (counts + prose) follows the picture it explains.
  return `${sprintHead(payload)}
    ${sprintBurnup(payload, { unit })}
    ${sprintCommitment(payload)}
    ${sprintScopeStrip(payload)}
    ${sprintGantt(payload, { showDone, from, to, titles, width })}
    ${sprintRisk(payload, { base, groupBy, titles, prefix })}
    ${sprintCarry(payload, { base, titles, prefix })}
    ${sprintHistory(payload, { query })}
    ${sprintDetails(payload, { unit, showDone })}`;
}

