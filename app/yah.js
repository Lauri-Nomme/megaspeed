/* prd/48 — the YAH ("You Are Here") bar.
 *
 * A breadcrumb strip under the top bar: `<tenant> · <view> · <ticket> · <PR>`.
 * It answers *where am I* (location), while the top bar's Back button answers
 * *where was I* (history); the two coexist. Every level but the current one is
 * a jump up the path — not just one step back — so the ticket's story and its
 * view are one click away from the deepest drawer.
 *
 * The path is pure data: `serializeRoute` writes the URL each level lands on,
 * so `node --test` can assert the segments without a browser. `collapseYah`
 * is the phone rule (tenant + view + current), applied by the renderer.
 */

import { serializeRoute } from './route.js';

/** The levels, shallowest first. `entity` is prd/89's epic/sprint level. */
export const YAH_LEVELS = ['tenant', 'view', 'ticket', 'entity', 'pr'];

/* The list an entity is a row of — the level *above* it. An entity page's view
 * level therefore points at the owning list, never at the entity's own view:
 * `epic → Epics`, `sprint → Timeline` (the timeline keeps the sprint as its
 * lens, prd/85). The label and the href come from this one table, so a crumb
 * cannot say "Epics" and land somewhere else. */
export const ENTITY_PARENT = {
  epic: { view: 'epics', label: 'Epics' },
  sprint: { view: 'timeline', label: 'Timeline' },
};

function step(level, label, title, href) {
  return { level, label, title, href };
}

function entityKind(entity) {
  return entity && typeof entity === 'object' ? entity.kind : null;
}

/** The sprint id an entity names — the timeline lens' own spelling (prd/85). */
function entitySprintId(entity) {
  if (entityKind(entity) !== 'sprint') return null;
  return entity.id == null || entity.id === '' ? null : entity.id;
}

/** The view level: the entity's owning list, otherwise what the caller named. */
function parentLevel(view, viewLabel, entity) {
  const owning = ENTITY_PARENT[entityKind(entity)];
  if (owning) return { view: owning.view, label: owning.label };
  if (!view) return null;
  return { view, label: viewLabel || view };
}

/** `{kind:'epic', key}` / `{kind:'sprint', no, id}` → the one entity level. */
function entityStep(entity, { tenant, timeframe, scope }) {
  if (!entity || typeof entity !== 'object') return null;
  if (entity.kind === 'epic') {
    const key = String(entity.key || '').toUpperCase();
    if (!key) return null;
    return step(
      'entity',
      key,
      `epic ${key}`,
      `/${serializeRoute({ tenant, view: 'epic', epic: key, timeframe })}`,
    );
  }
  if (entity.kind === 'sprint') {
    const no = entity.no == null ? '' : String(entity.no);
    const id = entity.id == null ? null : entity.id;
    const label = entity.label || (no ? `S${no}` : '');
    if (!label) return null;
    return step(
      'entity',
      label,
      `sprint ${label}`,
      `/${serializeRoute({ tenant, view: 'sprint', sprint: id, timeframe, scope })}`,
    );
  }
  return null;
}

/**
 * Build the location path.
 *
 * `view`/`viewLabel` are the level *above* the ticket: on a ticket page the
 * caller passes the view the ticket was opened from, so the path reads
 * `del-combined · Delivery list · DEL-167` and that segment is a real jump
 * back to the list. An entity page names its own view in `view` and gets the
 * owning list instead (`ENTITY_PARENT`), so the crumb's label and href agree.
 * `pr` is `{ number, repo }` while a PR drawer is open; the drawer is not in
 * the URL, so its segment lands on the page underneath — the ticket, else the
 * entity, else the view.
 */
export function yahPath({
  tenant = null, view = null, viewLabel = null,
  ticket = null, entity = null, pr = null,
  timeframe = null, scope = null, sprint = null,
} = {}) {
  const steps = [];
  const entityLevel = entityStep(entity, { tenant, timeframe, scope });
  const parent = parentLevel(view, viewLabel, entity);
  // The timeline's lens (prd/37 §4): the sprint the page is (prd/85), or the one
  // the caller named. Only the timeline carries it — the same rule the router
  // applies, so the crumb and the page it lands on agree.
  const named = sprint != null && sprint !== '' ? sprint : entitySprintId(entity);
  const sprintParam = parent && parent.view === 'timeline' ? named : null;

  // prd/83 rule 3: the tenant is shown once per screen — the picker. This
  // level is still the dataset's front page (a jump), but it names the level,
  // not the identity; the picker above says which dataset that is. The href is
  // the overview even with no dataset loaded: a crumb is always a destination.
  steps.push(step(
    'tenant',
    tenant ? 'dataset' : 'no dataset',
    tenant ? 'the dataset’s front page — the picker names it' : 'no dataset loaded',
    // A tenant level is the dataset's front page: a scope is per tenant
    // (prd/12), so it must not ride along into another identity space.
    `/${serializeRoute({ tenant, view: 'overview', timeframe })}`,
  ));

  let viewHref = null;
  if (parent) {
    viewHref = `/${serializeRoute({
      tenant, view: parent.view, timeframe, scope, sprint: sprintParam,
    })}`;
    steps.push(step('view', parent.label, `the ${parent.label} view`, viewHref));
  }

  let ticketHref = null;
  if (ticket) {
    ticketHref = `/${serializeRoute({ tenant, view: 'ticket', ticket, timeframe, scope })}`;
    steps.push(step('ticket', ticket, `ticket ${ticket}`, ticketHref));
  }

  // prd/89 §D4 (ui-rules UI-2): the epic and sprint pages are locations too, so
  // their entity is a level with its own href — `dataset · Epics · DEMO-56715`,
  // `dataset · Timeline · S353`. The level above stays the *view* (its href
  // unchanged), which is how a deep page is reached upward without a backlink.
  if (entityLevel) steps.push(entityLevel);

  if (pr && pr.number != null) {
    const repo = pr.repo || null;
    const below = ticketHref || (entityLevel ? entityLevel.href : viewHref);
    // The drawer has no route of its own: its level is the page underneath —
    // the ticket, else the entity page, else the view.
    steps.push(step(
      'pr',
      `#${pr.number}`,
      repo ? `PR #${pr.number} in ${repo}` : `PR #${pr.number}`,
      below || `/${serializeRoute({ tenant, view, timeframe, scope, sprint: sprintParam })}`,
    ));
  }

  return steps;
}

/**
 * The phone rule (prd/28 §1, prd/48): a 412px strip cannot hold four
 * segments, so keep the nearest ancestors — the dataset and the view — and
 * the current level. Three or fewer segments already fit.
 */
export function collapseYah(steps = []) {
  if (steps.length <= 3) return steps.slice();
  const kept = [steps[0], steps[1], steps[steps.length - 1]];
  return kept.filter((item, index) =>
    kept.findIndex((candidate) => candidate.level === item.level) === index);
}
