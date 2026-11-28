/* Shareable view state: the tab title (P-1) and the deep-link URL (P-2).
 *
 * The scheme is pure data, so the whole round trip is asserted without a
 * browser: serialise a view state, parse it back, and the same tenant + view +
 * ticket (plus timeframe and scope) come out. The last test guards the wiring
 * in main.js — the page must actually call these helpers, replace the URL on
 * navigation, and still honour a bare `#ticket/KEY`.
 *
 * Run: node --test app/test/
 */
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

import {
  FALLBACK_TITLE, ROUTE_VIEWS, pageTitle, parseRoute, parseScope,
  serializeRoute, ticketFromHash,
} from '../route.js';

const read = (path) => readFileSync(new URL(`../${path}`, import.meta.url), 'utf8');

/** `?query#hash` → the two arguments `location` would give the parser. */
function split(href) {
  const at = href.indexOf('#');
  return at < 0
    ? { search: href, hash: '' }
    : { search: href.slice(0, at), hash: href.slice(at) };
}

test('P-1: the tab title names the tenant and the view', () => {
  assert.equal(
    pageTitle({ tenant: 'del-combined', view: 'timeline', title: 'Timeline' }),
    'del-combined · Timeline — megaspeed',
  );
  // every view uses its own title from PAGES
  assert.equal(
    pageTitle({ tenant: 'del-combined', view: 'delivery', title: 'Delivery list' }),
    'del-combined · Delivery list — megaspeed',
  );
  // a ticket names the key, not the word "Ticket"
  assert.equal(
    pageTitle({ tenant: 'del-combined', view: 'ticket', ticket: 'DEL-167', title: 'Ticket' }),
    'del-combined · DEL-167 — megaspeed',
  );
});

test('P-1: no tenant yet is still a correct title', () => {
  assert.equal(pageTitle({ view: 'timeline', title: 'Timeline' }), 'Timeline — megaspeed');
  assert.equal(pageTitle({ view: 'ticket', ticket: 'DEL-167', title: 'Ticket' }), 'DEL-167 — megaspeed');
  assert.equal(pageTitle({}), FALLBACK_TITLE);
});

test('P-2: the URL round-trips tenant + view + ticket', () => {
  const view = {
    tenant: 'del-combined',
    view: 'timeline',
    ticket: null,
    timeframe: '4w',
    scope: { kind: 'person', value: 'AbCd', label: 'AbCd' },
  };
  const href = serializeRoute(view);
  assert.equal(href, '?tenant=del-combined&view=timeline&tf=4w&scope=person%3AAbCd');
  const { search, hash } = split(href);
  const parsed = parseRoute(search, hash);
  assert.equal(parsed.tenant, view.tenant);
  assert.equal(parsed.view, view.view);
  assert.equal(parsed.ticket, view.ticket);
  assert.equal(parsed.timeframe, view.timeframe);
  assert.deepEqual(parsed.scope, view.scope);

  // ... and with a ticket the hash carries the key, the query the rest
  const ticketHref = serializeRoute({ ...view, view: 'ticket', ticket: 'DEL-167' });
  assert.equal(
    ticketHref,
    '?tenant=del-combined&view=ticket&tf=4w&scope=person%3AAbCd#ticket/DEL-167',
  );
  const ticketParts = split(ticketHref);
  const ticketRoute = parseRoute(ticketParts.search, ticketParts.hash);
  assert.equal(ticketRoute.tenant, 'del-combined');
  assert.equal(ticketRoute.view, 'ticket');
  assert.equal(ticketRoute.ticket, 'DEL-167');
});

test('prd/37 §4: the sprint lens round-trips id + range', () => {
  const from = Date.parse('2026-09-11T09:00:00Z');
  const to = Date.parse('2026-10-07T16:00:00Z');
  const href = serializeRoute({
    tenant: 'del-combined', view: 'timeline', sprint: 2, from, to,
  });
  assert.equal(
    href,
    `?tenant=del-combined&view=timeline&sprint=2&from=${from}&to=${to}`,
  );
  const { search, hash } = split(href);
  const parsed = parseRoute(search, hash);
  assert.equal(parsed.sprint, 2);
  assert.equal(parsed.from, from);
  assert.equal(parsed.to, to);
  // no sprint means no range parameters, so old links stay byte-identical
  assert.equal(serializeRoute({ view: 'timeline' }), '?view=timeline');
  // an id that is not a number is ignored, never trusted as free text
  assert.equal(parseRoute('?sprint=two', '').sprint, null);
  assert.equal(parseRoute('?sprint=2&from=abc&to=def', '').from, null);
});

test('prd/84: the epic route round-trips as ?view=epic&epic=KEY', () => {
  const href = serializeRoute({ tenant: 'del', view: 'epic', epic: 'DEMO-100' });
  assert.equal(href, '?tenant=del&view=epic&epic=DEMO-100');
  const { search } = split(href);
  const parsed = parseRoute(search, '');
  assert.equal(parsed.view, 'epic');
  assert.equal(parsed.epic, 'DEMO-100');
  // the portfolio is a plain view with no key
  assert.equal(serializeRoute({ view: 'epics' }), '?view=epics');
  assert.equal(parseRoute('?view=epics', '').epic, null);
  // the key is normalised like every other key in the app
  assert.equal(parseRoute('?view=epic&epic=demo-100', '').epic, 'DEMO-100');
  assert.equal(serializeRoute({ view: 'epic', epic: 'demo-100' }), '?view=epic&epic=DEMO-100');
  // a malformed key is no opinion, never a request for an impossible key
  assert.equal(parseRoute('?view=epic&epic=nope', '').epic, null);
  assert.equal(parseRoute('?view=epic&epic=', '').epic, null);
  assert.equal(serializeRoute({ view: 'epic', epic: 'a b' }), '?view=epic');
  // every known view has a title to print
  assert.ok(ROUTE_VIEWS.includes('epics'));
  assert.ok(ROUTE_VIEWS.includes('epic'));
});

test('prd/88 §3: the sprint strip fold round-trips as ?strip=open|closed', () => {
  assert.equal(serializeRoute({ view: 'timeline', strip: 'closed' }), '?view=timeline&strip=closed');
  assert.equal(serializeRoute({ view: 'timeline', strip: 'open' }), '?view=timeline&strip=open');
  const { search } = split(serializeRoute({ tenant: 'del-combined', view: 'timeline', strip: 'closed' }));
  assert.equal(parseRoute(search, '').strip, 'closed');
  // no explicit choice costs no characters, so old links stay byte-identical
  assert.equal(serializeRoute({ view: 'timeline', strip: null }), '?view=timeline');
  // an unknown value is not trusted
  assert.equal(parseRoute('?strip=sideways', '').strip, null);
  assert.equal(serializeRoute({ view: 'timeline', strip: 'sideways' }), '?view=timeline');
});

test('prd/37 §4: the sprint lens filters the story lanes and marks its band', () => {
  const timeline = read('timeline.js');
  assert.match(timeline, /setSprintFocus/);
  assert.match(timeline, /sprintFocusKeys/);
  // the story lane list is filtered by the selected sprint's keys
  assert.match(timeline, /\.filter\(\(group\) => !focus \|\| focus\.has\(group\.story\)\)/);
  // the band is marked (and the others recede)
  assert.match(timeline, /canvas-band-focus/);
  const main = read('main.js');
  assert.match(main, /function focusSprint/);
  assert.match(main, /function clearSprintFocus/);
  assert.match(main, /data-sprint-clear/);
  // prd/85: the sprint surface shares the parameter, so the lens branch is a
  // three-way (the sprint page owns `sprint`, the lens keeps it on the timeline
  // and the Delivery list).
  assert.match(main, /sprint: onSprintPage[\s\S]{0,80}usesSprint \? state\.sprint : null/);
});

test('prd/42 P10: a view that ignores the sprint lens does not keep it in the URL', () => {
  const main = read('main.js');
  assert.match(main, /const usesSprint = state\.page === 'timeline'/);
  assert.match(main, /sprint: onSprintPage[\s\S]{0,80}usesSprint \? state\.sprint : null/);
  assert.match(main, /usesSprint \? sprintRange\(\) : \{ start: null, end: null \}/);
});

test('P-2: #ticket/KEY still resolves, alone and inside the new scheme', () => {
  assert.equal(ticketFromHash('#ticket/DEL-167'), 'DEL-167');
  assert.equal(ticketFromHash('#ticket/'), null);
  assert.equal(ticketFromHash(''), null);
  assert.equal(ticketFromHash('#ticket/%E0%A4%A'), null); // malformed escape

  const legacy = parseRoute('', '#ticket/DEL-167');
  assert.equal(legacy.tenant, null);
  assert.equal(legacy.view, 'ticket');
  assert.equal(legacy.ticket, 'DEL-167');
  // the hash wins over a stale `view`, so an old link cannot land on a list
  const both = parseRoute('?tenant=del&view=timeline', '#ticket/ENG-9');
  assert.equal(both.view, 'ticket');
  assert.equal(both.ticket, 'ENG-9');
  assert.equal(both.tenant, 'del');
});

test('P-2: unknown or absent parameters are ignored, not trusted', () => {
  assert.deepEqual(parseRoute('', ''), {
    tenant: null, view: null, ticket: null, timeframe: null, scope: null,
    sprint: null, from: null, to: null, theme: null,
    metric: null, bucket: null, policy: null,
    // prd/59: the Delivery subset is route state (`?tab=aging`).
    tab: null,
    // prd/88 §3: the Timeline strip's fold (`?strip=open|closed`).
    strip: null,
    // prd/80: titles are on unless the link says `?titles=off`.
    titles: null,
    // prd/84: the epic page is a keyed view (`?view=epic&epic=KEY`).
    epic: null,
  });
  assert.equal(parseRoute('?view=bogus', '').view, null);
  assert.equal(parseRoute('?tenant=del', '').view, null);
  // the tenant is decoded like any query value (and re-encoded on the way out)
  assert.equal(parseRoute('?tenant=my+data+%26+co', '').tenant, 'my data & co');
  assert.equal(parseRoute(serializeRoute({ tenant: 'my data & co' }), '').tenant, 'my data & co');
  // scope: explicit "all" reproduces "everything"; absent means "keep mine"
  assert.deepEqual(parseScope('all'), { kind: 'all', value: null, label: 'everything' });
  assert.equal(parseScope(''), null);
  assert.equal(parseScope('person:'), null);
  assert.equal(parseScope('bogus:value'), null);
  assert.equal(serializeRoute({ scope: { kind: 'all' } }), '?scope=all');
});

test('P-2: the page wires the title, the URL and the ticket route', () => {
  const main = read('main.js');
  // P-1: the title is derived from state, not set once
  assert.match(main, /document\.title = pageTitle\(/);
  assert.match(main, /function syncTitle\(\)/);
  assert.match(main, /syncTitle\(\);\n  syncUrl\(\);/); // both follow renderPage
  // P-2 + prd/48: serialise on every render; a new view state pushes an entry
  // (so Back walks the app), a refinement replaces, and a restore never pushes.
  assert.match(main, /function syncUrl\(\)/);
  assert.match(main, /planSync\(nav, \{/);
  assert.match(main, /history\.replaceState\(\{ ms: plan\.index \}, '', plan\.href\)/);
  assert.match(main, /history\.pushState\(\{ ms: plan\.index \}, '', plan\.href\)/);
  assert.match(main, /function routeHref\(\)/);
  assert.match(main, /serializeRoute\(\{/);
  assert.match(main, /parseRoute\(location\.search, location\.hash\)/);
  // the ticket route is part of the same scheme, not a special case
  assert.match(main, /#ticket\//);
  assert.match(main, /ticketFromHash/);
  assert.match(main, /addEventListener\('hashchange'/);
  assert.match(main, /addEventListener\('popstate'/);
  // the phone drawer still navigates through showPage, which syncs the URL
  assert.match(main, /await showPage\(nav\.dataset\.page\)/);
  assert.match(main, /phoneEntryPage\(null\)/);
  // every known view has a title to print
  assert.ok(ROUTE_VIEWS.includes('ticket'));
  assert.ok(ROUTE_VIEWS.includes('sources'));
});
