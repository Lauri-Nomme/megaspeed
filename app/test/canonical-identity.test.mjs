/* The one canonical ticket per PR (prd/70 F-03, UI-22).
 *
 * The class this pins is the second most common in the repo's history: a thing
 * with several identifiers was labelled by whichever came first — a multi-key PR
 * took `keys[0]`, a TICKET row downgraded an EPIC, a comma-form name reversed a
 * pseudonym, Cloud teams were compared by name. The fix was a ranking; the risk
 * is a second implementation appearing beside it. These tests pin the ranking
 * and guard the surfaces against re-deriving it.
 */
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, readdirSync } from 'node:fs';
import { join } from 'node:path';

import {
  EPIC_KIND, LIVE_TICKET_STATE, STORY_KINDS, canonicalTicket, epicTicket,
  indexTickets, ownTicket, primaryTicket, ticketFields, ticketNumber,
} from '../tickets.js';

const APP = new URL('../', import.meta.url).pathname;

/** A store census: kinds and states, as `indexTickets` reads them. */
function census(rows) {
  return rows.map(([key, type, state]) => ({
    object_type: type, ticket_keys: [key], state,
  }));
}

test('a STORY beats an EPIC, a live story beats a done one, then the newest', () => {
  const kindByKey = new Map([['DEMO-10', 'STORY'], ['DEMO-20', 'EPIC'], ['DEMO-30', 'STORY']]);
  const stateByKey = new Map([['DEMO-10', 'done'], ['DEMO-20', 'open'], ['DEMO-30', 'open']]);
  // three candidates: an epic (open), a done story, an open story
  assert.equal(primaryTicket(['DEMO-20', 'DEMO-10', 'DEMO-30'], { kindByKey, stateByKey }), 'DEMO-30');
  // order in the input must not matter
  assert.equal(primaryTicket(['DEMO-30', 'DEMO-20', 'DEMO-10'], { kindByKey, stateByKey }), 'DEMO-30');
  // a live epic vs a done story: the work item still wins over the tracking key
  assert.equal(primaryTicket(['DEMO-20', 'DEMO-10'], { kindByKey, stateByKey }), 'DEMO-10');
  // two live stories: the higher number is the newer story
  const live = new Map([['DEMO-30', 'open'], ['DEMO-40', 'open']]);
  assert.equal(primaryTicket(['DEMO-30', 'DEMO-40'], {
    kindByKey: new Map([['DEMO-30', 'STORY'], ['DEMO-40', 'STORY']]), stateByKey: live,
  }), 'DEMO-40');
});

test('the ranking is the documented preference order, not list position', () => {
  // The bug shape: an old closed story next to the open one, under a PR.
  const objects = census([
    ['DEMO-9714', 'STORY', 'done'],     // 2023
    ['DEMO-60130', 'STORY', 'open'],    // current
  ]);
  indexTickets(objects);
  assert.equal(canonicalTicket(['DEMO-9714', 'DEMO-60130']), 'DEMO-60130');
  // A shared EPIC key never becomes the label when a story is present.
  indexTickets(census([['DEMO-56715', 'EPIC', 'open'], ['DEMO-57507', 'STORY', 'done']]));
  assert.equal(canonicalTicket(['DEMO-56715', 'DEMO-57507']), 'DEMO-57507');
  // A TICKET row for the same key must not downgrade an EPIC (the #11030 shape).
  indexTickets(census([['DEMO-56715', 'TICKET', 'open'], ['DEMO-56715', 'EPIC', 'open'],
    ['DEMO-57507', 'STORY', 'done']]));
  assert.equal(canonicalTicket(['DEMO-56715', 'DEMO-57507']), 'DEMO-57507');
});

test('no census: a non-epic, most-specific key wins, deterministically', () => {
  // The census is what `indexTickets` writes; a page without `/api/objects`
  // still labels a PR, and the fallback must not take the first key.
  indexTickets([]);
  // prefix case: DEMO-167 is more specific than DEMO-1
  assert.equal(ownTicket(['DEMO-1', 'DEMO-167']), 'DEMO-167');
  // all keys are epics: still a deterministic pick, the last
  assert.equal(ownTicket(['DEMO-2', 'DEMO-3'], new Set(['DEMO-2', 'DEMO-3'])), 'DEMO-3');
  assert.equal(ownTicket([]), '');
  assert.equal(primaryTicket([]), '');
});

test('the epic key is the store’s EPIC object, else the census', () => {
  indexTickets(census([['DEMO-56715', 'EPIC', 'open'], ['DEMO-57507', 'STORY', 'open']]));
  assert.equal(epicTicket(['DEMO-57507', 'DEMO-56715']), 'DEMO-56715');
  assert.equal(epicTicket(['DEMO-57507']), '');
  // a census set (no index) still finds a shared key
  indexTickets([]);
  assert.equal(epicTicket(['DEMO-57507', 'DEMO-56715'], new Set(['DEMO-56715'])), 'DEMO-56715');
});

test('ticketFields returns both, from one call', () => {
  indexTickets(census([['DEMO-56715', 'EPIC', 'open'], ['DEMO-57507', 'STORY', 'open']]));
  assert.deepEqual(ticketFields(['DEMO-56715', 'DEMO-57507']), {
    ticket: 'DEMO-57507', epic: 'DEMO-56715',
  });
});

test('the number is the last dash segment, and a key without one is -1', () => {
  assert.equal(ticketNumber('DEMO-60130'), 60130);
  assert.equal(ticketNumber('DEMO-WIDGET-12'), 12);
  assert.equal(ticketNumber('DEMO'), -1);
  assert.equal(ticketNumber(''), -1);
  assert.ok(STORY_KINDS.has('TICKET') && STORY_KINDS.has('STORY'));
  assert.equal(EPIC_KIND, 'EPIC');
  assert.equal(LIVE_TICKET_STATE, 'open');
});

test('no other module re-derives the canonical key from list position', () => {
  // The guard: `tickets.js` owns the rule; a label anywhere else must call it.
  const offenders = [];
  for (const name of readdirSync(APP).filter((file) => file.endsWith('.js'))) {
    if (name === 'tickets.js') continue;
    const source = readFileSync(join(APP, name), 'utf8')
      .replace(/\/\*[\s\S]*?\*\//g, ' ')
      .replace(/(^|[^:])\/\/[^\n]*/g, '$1');
    for (const match of source.matchAll(/(?:ticket_keys|keys)\s*\[\s*0\s*\]/g)) {
      offenders.push(`${name}: ${match[0]}`);
    }
    for (const match of source.matchAll(/ticket_keys\s*\[\s*[A-Za-z_$][\w$]*\.length\s*-\s*1\s*\]/g)) {
      offenders.push(`${name}: ${match[0]}`);
    }
  }
  assert.deepEqual(offenders, [], `canonical key re-derived outside tickets.js:\n${offenders.join('\n')}`);
});
