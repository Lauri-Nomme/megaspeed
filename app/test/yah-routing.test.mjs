/* prd/48 + prd/89 UI-2 — every YAH crumb routes to its own href.
 *
 * The defect (measured on v0.32.0): on `?view=epic&epic=…` the bar read
 * `dataset · Epics · DEMO-…` and clicking `Epics` did nothing, and on
 * `?view=sprint` the `Sprint` crumb jumped to the sprint again. Two causes in
 * `yahJump`: it had no branch for the prd/89 `entity` level, and its `view`
 * branch re-derived the target from `state.page` (which is `epic`/`sprint` on
 * those pages) instead of using the href the crumb already carries.
 *
 * The rules pinned here:
 *
 *   - the path is the destination: every level carries an `href`, and the
 *     router lands on the page that href names;
 *   - an entity page's view level names its *owning list* — `epic → Epics`,
 *     `sprint → Timeline` (the timeline keeps the sprint as its lens), so the
 *     label and the href cannot disagree;
 *   - `yahJump` routes by href, so no level can be left without a handler.
 *
 * Run: node --disable-warning=MODULE_TYPELESS_PACKAGE_JSON --test app/test/
 */
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

import { collapseYah, ENTITY_PARENT, YAH_LEVELS, yahPath } from '../yah.js';
import { parseRoute, ROUTE_VIEWS } from '../route.js';

const read = (path) => readFileSync(new URL(`../${path}`, import.meta.url), 'utf8');

/** A crumb href is `/?query#hash`; the router takes the two halves separately. */
function routeOf(href) {
  const at = href.indexOf('#');
  const query = (at < 0 ? href : href.slice(0, at)).replace(/^[^?]*/, '');
  return parseRoute(query, at < 0 ? '' : href.slice(at));
}

const byLevel = (steps, level) => steps.find((step) => step.level === level);

/* ---- the parent of an entity is its owning list ------------------------- */

test('yahPath: the view level of an epic page is the portfolio, not the epic', () => {
  const steps = yahPath({
    tenant: 'demo-tlla',
    view: 'epic',
    viewLabel: 'Epic',
    entity: { kind: 'epic', key: 'DEMO-56715' },
  });
  const view = byLevel(steps, 'view');
  // the label and the href come from one table, so they agree
  assert.equal(view.label, 'Epics');
  assert.equal(view.title, 'the Epics view');
  const route = routeOf(view.href);
  assert.equal(route.view, 'epics');
  assert.equal(route.epic, null, 'the list is not the entity page');
  // ... and the level below it is the entity page itself
  const entity = byLevel(steps, 'entity');
  assert.equal(entity.label, 'DEMO-56715');
  assert.equal(routeOf(entity.href).view, 'epic');
  assert.equal(routeOf(entity.href).epic, 'DEMO-56715');
});

test('yahPath: the view level of a sprint page is the timeline, lens intact', () => {
  const steps = yahPath({
    tenant: 'demo-tlla',
    view: 'sprint',
    viewLabel: 'Sprint',
    entity: { kind: 'sprint', no: 353, id: 4201 },
  });
  const view = byLevel(steps, 'view');
  assert.equal(view.label, 'Timeline');
  assert.equal(view.title, 'the Timeline view');
  const route = routeOf(view.href);
  assert.equal(route.view, 'timeline');
  // prd/85: the same id names the sprint the page is and the timeline's lens
  assert.equal(route.sprint, 4201);
  // the entity level is the sprint page, and it keeps its own id
  const entity = byLevel(steps, 'entity');
  assert.equal(entity.label, 'S353');
  assert.equal(routeOf(entity.href).view, 'sprint');
  assert.equal(routeOf(entity.href).sprint, 4201);
});

test('yahPath: the entity level round-trips to the page it names', () => {
  const epic = yahPath({ tenant: 'demo-tlla', entity: { kind: 'epic', key: 'demo-9' } });
  const epicRoute = routeOf(byLevel(epic, 'entity').href);
  // the key is the one spelling the router accepts, upper-cased
  assert.equal(epicRoute.epic, 'DEMO-9');
  assert.equal(epicRoute.view, 'epic');
  assert.equal(epicRoute.tenant, 'demo-tlla');

  const sprint = yahPath({ tenant: 'demo-tlla', entity: { kind: 'sprint', no: 1, id: 4102 } });
  const sprintRoute = routeOf(byLevel(sprint, 'entity').href);
  assert.equal(sprintRoute.view, 'sprint');
  assert.equal(sprintRoute.sprint, 4102);
});

test('yahPath: a sprint page keeps the caller-named lens only on the timeline', () => {
  // the timeline level carries `sprint=`; the sprint page's own level does not
  // need it twice, and a non-timeline view never carries it
  const timeline = yahPath({ tenant: 'demo-tlla', view: 'timeline', sprint: 4102 });
  assert.equal(routeOf(byLevel(timeline, 'view').href).sprint, 4102);
  const delivery = yahPath({ tenant: 'demo-tlla', view: 'delivery', sprint: 4102 });
  assert.equal(routeOf(byLevel(delivery, 'view').href).sprint, null);
});

/* ---- the drawer lands on the page underneath --------------------------- */

test('yahPath: a PR drawer lands on the page under it', () => {
  // over a ticket: the ticket route
  const onTicket = yahPath({
    tenant: 'demo-tlla', view: 'delivery', ticket: 'DEMO-167', pr: { number: 53 },
  });
  assert.equal(byLevel(onTicket, 'pr').href, byLevel(onTicket, 'ticket').href);
  // over an entity page: the entity page, not the list above it
  const onEpic = yahPath({
    tenant: 'demo-tlla',
    view: 'epic',
    entity: { kind: 'epic', key: 'DEMO-56715' },
    pr: { number: 53 },
  });
  assert.equal(byLevel(onEpic, 'pr').href, byLevel(onEpic, 'entity').href);
  // over a plain view: the view
  const onDelivery = yahPath({ tenant: 'demo-tlla', view: 'delivery', pr: { number: 53 } });
  assert.equal(byLevel(onDelivery, 'pr').href, byLevel(onDelivery, 'view').href);
});

/* ---- every level has a destination ------------------------------------- */

test('every YAH level carries an href the router understands', () => {
  const pages = [
    { view: 'overview' },
    { view: 'delivery', sprint: 4102 },
    { view: 'timeline', sprint: 4102 },
    { view: 'delivery', ticket: 'DEMO-167' },
    { view: 'epic', entity: { kind: 'epic', key: 'DEMO-56715' } },
    { view: 'sprint', entity: { kind: 'sprint', no: 353, id: 4201 } },
    { view: 'epic', entity: { kind: 'epic', key: 'DEMO-56715' }, pr: { number: 53 } },
  ];
  for (const page of pages) {
    const steps = yahPath({ tenant: 'demo-tlla', ...page });
    assert.ok(steps.length >= 2, `${page.view}: the path has a view level`);
    for (const step of steps) {
      assert.ok(YAH_LEVELS.includes(step.level), `${step.level} is a known level`);
      assert.ok(step.label, `${step.level} is labelled`);
      assert.match(step.href, /^\/\?/, `${step.level} carries a href`);
      const route = routeOf(step.href);
      // the dataset level is the one level that is not a view of its own: it
      // is the front page (`view=overview`)
      const view = step.level === 'tenant' ? 'overview' : route.view;
      assert.ok(ROUTE_VIEWS.includes(view), `${step.level} → ${view} is a real view`);
    }
  }
  // the dataset level is a destination even before a dataset resolves
  assert.equal(yahPath({}).at(0).href, '/?view=overview');
  assert.equal(routeOf(yahPath({}).at(0).href).view, 'overview');
  // no level is emitted twice, so `aria-current` names one place
  const last = yahPath({
    tenant: 'demo-tlla', view: 'delivery', ticket: 'DEMO-167', pr: { number: 53 },
  });
  assert.equal(new Set(last.map((step) => step.level)).size, last.length);
  // the phone collapse never drops the current level
  assert.equal(collapseYah(last).at(-1).level, 'pr');
});

test('every entity kind names its owning list', () => {
  // the table `yahPath` routes the view level by — a new entity kind without an
  // entry would leave its parent crumb pointing at the entity again
  for (const entity of [{ kind: 'epic', key: 'DEMO-1' }, { kind: 'sprint', no: 1, id: 1 }]) {
    assert.ok(ENTITY_PARENT[entity.kind], `${entity.kind} has an owning list`);
    const steps = yahPath({ tenant: 'demo-tlla', view: entity.kind, entity });
    const route = routeOf(byLevel(steps, 'view').href);
    assert.notEqual(route.view, entity.kind, `${entity.kind}'s parent is not itself`);
    assert.equal(route.view, ENTITY_PARENT[entity.kind].view);
    assert.equal(byLevel(steps, 'view').label, ENTITY_PARENT[entity.kind].label);
  }
});

/* ---- the shell routes by href, so no level lacks a handler -------------- */

test('yahJump routes by the crumb href: no `data-yah` level is left out', () => {
  const main = read('main.js');
  const jump = /async function yahJump\(([^)]*)\) \{([\s\S]*?)\n\}/.exec(main);
  assert.ok(jump, 'yahJump exists');
  // one path for every level: the href is the destination
  assert.equal(jump[1], 'href');
  assert.match(jump[2], /navigateHref\(href\)/);
  assert.match(jump[2], /closeDrawer\(\)/);
  // no level is dispatched by name, so no level can be missing from a branch
  assert.doesNotMatch(jump[2], /level\s*===/);
  assert.doesNotMatch(jump[2], /state\.page/);
  // the click reads the crumb's own serialized href ...
  assert.match(main, /data-yah-href="\$\{esc\(step\.href\)\}"/);
  assert.match(main, /yahJump\(yahStep\.dataset\.yahHref\)/);
  // ... and the navigate helper records a step without a full reload
  const nav = /async function navigateHref\(href\) \{([\s\S]*?)\n\}/.exec(main);
  assert.ok(nav, 'navigateHref exists');
  assert.match(nav[1], /history\.pushState\(\{ ms: nav\.index \}, '', target\)/);
  assert.match(nav[1], /await applyRoute\(\)/);
  assert.doesNotMatch(nav[1], /location\.href\s*=/);
  // every level the renderer can draw is a button with its href, never a bare
  // span without a destination (only the current level is inert)
  assert.match(main, /if \(index === shown\.length - 1\) \{\n      return `\$\{sep\}<span class="yah-here"/);
});
