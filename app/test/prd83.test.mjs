/* prd/83 — declutter the chrome: say it once.
 *
 * The chrome used to open with 300–400 characters of environment text on every
 * view, then repeat the units line and a definitional footnote. The PRD moves
 * that text to a session context panel behind the topbar's ⓘ and keeps only
 * the one environment fact that changes a reading (the snapshot's age).
 *
 * The risk this file pins down is **honesty regression**: relocation, never
 * deletion. Every moved string must still be in the DOM, reachable by keyboard
 * (the ⓘ button, the panel, or a card's `<summary>`), and linked with
 * `aria-describedby` from the element it qualifies. This test enumerates them
 * and fails if one disappears or loses its link.
 *
 * Run with: node --test app/test/
 */
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

import {
  CONTEXT_TEXT, aggregationLine, contextValues, impactParts, snapshotChip,
} from '../context.js';
import { deliveryTable, doneOpenMarkup, holderWords, whoOwes } from '../tables.js';
import { yieldPanel } from '../yield.js';

const read = (path) => readFileSync(new URL(`../${path}`, import.meta.url), 'utf8');
const flat = (text) => String(text).replace(/\s+/g, ' ').trim();

/** `/api/health`, the shape main.js renders the panel from. */
const META = {
  tenant: 'demo-tlla',
  as_of: '2026-11-22T00:14:11Z',
  events: 81119,
  prs: 2574,
  commits: 16605,
  source: 'hans',
  prs_dropped: 8159,
  calendar: {
    hours_mode: 'business',
    assumption: 'business hours (Mon–Fri 09:00-17:00 Europe/Tallinn; holidays and vacations excluded)',
    overrides: 0,
    vacations: 0,
  },
};

/* ------------------------------------------------------- the one chrome line */

test('prd/83: the snapshot chip is the one environment line that stays', () => {
  const now = Date.parse('2026-11-29T00:00:00Z');
  const six = snapshotChip('2026-11-22T05:00:00Z', now);   // 6 d 19 h
  assert.equal(six.text, 'snapshot 6 calendar days 19 h old');
  assert.equal(six.stale, true, 'past 24 h takes the warn tone');
  const fresh = snapshotChip('2026-11-28T22:00:00Z', now); // 2 h
  assert.equal(fresh.text, 'snapshot 2 h old');
  assert.equal(fresh.stale, false);
  const unknown = snapshotChip(null, now);
  assert.equal(unknown.text, 'snapshot age unknown');
  assert.equal(unknown.stale, false);
  // a calendar age never borrows the business-day `d` (concepts.md §1)
  assert.doesNotMatch(six.text, /\b\d+ d\b/);
  assert.doesNotMatch(six.text, /calendar day \d+ h old ·/);
});

/* --------------------------------------------------- the moved environment */

test('prd/83: the panel values are the old provenance line, verbatim', () => {
  const values = contextValues(META, { ageText: '6 calendar days 19 h ago' });
  assert.equal(values['ctx-tenant'], 'demo-tlla');
  assert.equal(values['ctx-snapshot'], 'Snapshot from 6 calendar days 19 h ago');
  assert.equal(values['ctx-hours'], 'business hours · 1 d = 8 h');
  assert.match(values['ctx-calendar'], /holidays and vacations excluded/);
  // the exact counts the old #provenance printed
  assert.equal(
    values['ctx-counts'],
    '81119 events, 2574 PRs in the dataset, 16605 commits',
  );
  assert.equal(
    values['ctx-dropped'],
    'hans, 8159 PRs without a ticket key dropped',
  );
  assert.match(values['ctx-store'], /read-only, pseudonymised store/);
  // a store with no PR layer is not a true-zero (prd/68 F-13)
  const jiraOnly = contextValues({ ...META, prs: null, commits: null, events: 33425 });
  assert.equal(jiraOnly['ctx-dropped'], null);
  assert.equal(jiraOnly['ctx-counts'], '33425 events');
  // no dataset: every row reads as absent, never as the previous store's
  assert.deepEqual(contextValues(null), {});
});

test('prd/83: the impact note splits into the panel formula and the view caveat', () => {
  // the exact `/api/delivery` literal (analysis/ballcourt.py)
  const note = 'impact = other OPEN PRs on the same story ticket × current wait (≈); '
    + 'shared parent/epic keys are excluded and a PR counts once';
  const parts = impactParts(note);
  assert.equal(parts.formula, CONTEXT_TEXT.impact);
  assert.equal(parts.caveat, CONTEXT_TEXT.impactCaveat);
  // the panel is the formula; the delivery footnote is the caveat
  assert.match(CONTEXT_TEXT.impact, /^impact = other OPEN PRs/);
  assert.match(CONTEXT_TEXT.impactCaveat, /a PR counts once/);
  // a payload without the note still yields the canonical formula
  assert.equal(impactParts('').formula, CONTEXT_TEXT.impact);
});

test('prd/83: the aggregation sentence names the bucket it was given', () => {
  assert.equal(
    aggregationLine('2 h'),
    'aggregated into 2 h buckets — zoom in for individual events',
  );
  assert.equal(aggregationLine(''), '');
});

/* ------------------------------------------------------- relocation guard */

test('prd/83: an unassigned holder says "unassigned", never a dash', () => {
  // "WHO OWES —" reads as missing data; it means nobody holds the ball.
  assert.equal(whoOwes({ waiting_on: [], ball: '', holder_label: '' }), 'unassigned');
  assert.equal(holderWords({ ball: '', holder_label: '' }), 'unassigned');
  // a live queue is still named, not flattened to "unassigned"
  assert.equal(whoOwes({ waiting_on: [], holder_label: 'review queue' }), 'review queue');
  // the Delivery "Done in Jira, PR open" caption uses the same helper
  const html = doneOpenMarkup({
    rows: [{
      object_id: 'PR:DEMO/web#52', key: 'DEMO-1234', number: 52, repo_short: 'web',
      ticket_closed: '2026-11-16T08:14:26Z', waiting_on: [], holder_label: '',
      opened_after_close: false,
    }],
    done_open: {
      available: true, count: 1, opened_after_close: 0,
      rows: [{
        object_id: 'PR:DEMO/web#52', key: 'DEMO-1234', number: 52, repo_short: 'web',
        ticket_closed: '2026-11-16T08:14:26Z', waiting_on: [], holder_label: '',
        opened_after_close: false,
      }],
      note: 'a definition',
    },
  });
  assert.match(html, /<td class="c-who" data-label="owes">unassigned<\/td>/);
  assert.doesNotMatch(html, /data-label="owes">—</);
});

test('prd/83: the panel holds every moved string and the ⓘ describes it', () => {
  const html = read('index.html');
  const panel = html.slice(html.indexOf('id="context-panel"'), html.indexOf('id="status"'));
  // the moved environment, each with its own id in the DOM
  for (const id of ['ctx-tenant', 'ctx-snapshot', 'ctx-snapshot-meaning', 'ctx-hours',
    'ctx-calendar', 'ctx-counts', 'ctx-dropped', 'ctx-store', 'ctx-impact',
    'ctx-edges', 'ctx-done-open', 'ctx-clocks', 'ctx-capped', 'ctx-aggregation']) {
    assert.match(html, new RegExp(`id="${id}"`), `the panel has no #${id}`);
  }
  // the long forms are the module's own text, not a paraphrase
  assert.ok(flat(panel).includes(flat(CONTEXT_TEXT.snapshotMeaning)));
  assert.ok(flat(panel).includes(flat(CONTEXT_TEXT.impact)));
  assert.ok(flat(panel).includes(flat(CONTEXT_TEXT.edges)));
  // the control describes itself with the whole context — a screen reader
  // reaches every moved string without opening anything
  const described = /id="context-toggle"[\s\S]*?aria-describedby="([^"]+)"/.exec(html);
  assert.ok(described, 'the ⓘ has no aria-describedby');
  for (const id of ['ctx-tenant', 'ctx-snapshot', 'ctx-snapshot-meaning', 'ctx-hours',
    'ctx-calendar', 'ctx-counts', 'ctx-dropped', 'ctx-store']) {
    assert.ok(described[1].split(/\s+/).includes(id), `the ⓘ does not describe #${id}`);
  }
  // the snapshot chip is the same context, in the chrome
  const prov = /id="provenance"[^>]*aria-describedby="([^"]+)"/.exec(html);
  assert.ok(prov, 'the snapshot chip has no aria-describedby');
  assert.match(prov[1], /ctx-snapshot/);
  // and the button is a real button: Enter/Space work, Escape is wired
  assert.match(html, /<button type="button" class="context-toggle" id="context-toggle"/);
  assert.match(html, /id="context-toggle"[\s\S]{0,300}aria-expanded="false" aria-controls="context-panel"/);
  assert.match(html, /id="context-panel" role="dialog"[^>]*tabindex="-1" hidden/);
  const main = read('main.js');
  assert.match(main, /closeContextPanel\(\{ restoreFocus: true \}\)/);
  assert.match(main, /if \(!event\.target\.closest\('#context-panel'\)\) closeContextPanel\(\)/);
  // context, not a preference: nothing about the panel is stored
  assert.doesNotMatch(main, /saveUI[\s\S]{0,200}context/i);
  assert.doesNotMatch(read('route.js'), /context/);
});

test('prd/83: the views point at the strings that qualify them', () => {
  const html = read('index.html');
  assert.match(html, /id="timeline"[\s\S]*?aria-describedby="timebasis ctx-hours"/);
  assert.match(html, /id="blocking"[\s\S]*?aria-describedby="ctx-edges ctx-hours"/);
  assert.match(html, /id="queues"[\s\S]*?aria-describedby="ctx-hours"/);
  assert.match(html, /id="bucket-chip"[\s\S]*?aria-describedby="ctx-aggregation"/);
  // the delivery table and the "Done in Jira, PR open" caption
  const table = deliveryTable({
    rows: [{
      object_id: 'PR:DEMO/web#52', repo_short: 'web', number: 52,
      tickets: ['DEMO-1234'], ticket: 'DEMO-1234', author: 'AlNg', state: 'open',
      ball: 'review', ball_label: 'review', phase: 'review',
      waiting_since: '2026-11-13T12:07:00Z', waiting_hours: 168,
      age_hours: 400, blocked: false, dependents: 0, impact_hours: 0,
    }],
    counts: { waiting_week_hours: 40 },
  }, 'all');
  assert.match(table, /class="table delivery" aria-describedby="ctx-impact ctx-hours"/);
  assert.doesNotMatch(table, /1 d = 8 h/);
  // the aging note keeps the calendar sentence and points at the units
  const aging = read('aging.js');
  assert.match(aging, /Ages run on the holder’s calendar — a person on vacation accrues none/);
  assert.match(aging, /aria-describedby="ctx-hours"/);
  assert.doesNotMatch(aging, /Ages are business hours/);
  // the ticket page's one short clock line
  const ticket = read('ticket.js');
  assert.match(ticket, /id="ticket-clock" aria-describedby="ctx-hours"/);
});

test('prd/83: Data-set counts and the drop count left the chrome', () => {
  const main = read('main.js');
  // the old provenance sentence is gone; the panel builds it in context.js
  assert.doesNotMatch(main, /PRs in the dataset/);
  assert.doesNotMatch(main, /PRs without a ticket key dropped/);
  assert.doesNotMatch(main, /\$\{meta\.events\} events · \$\{meta\.prs\} PRs/);
  // the sidebar footer is the build identity only
  const html = read('index.html');
  assert.doesNotMatch(html, /id="nav-count"/);
  assert.match(html, /id="app-version"/);
  // the picker is the one tenant (its counts moved too)
  assert.doesNotMatch(main, /return `\$\{tenant\.prs\} PRs · \$\{tenant\.events\} events`/);
  assert.match(main, /function tenantSummary\(tenant\)/);
});

test('prd/83: the status keeps only a partial load, and never the tenant', () => {
  const main = read('main.js');
  const fn = main.slice(main.indexOf('function liveStatusText()'));
  const body = fn.slice(0, fn.indexOf('\n}\n'));
  assert.doesNotMatch(body, /state\.tenant/);
  assert.match(body, /loaded >= total\) return 'live'/);
  assert.match(body, /of \$\{fmtCount\(total\)\} events loaded/);
});

/* --------------------------------------------------- per-view dispositions */

test('prd/83: the %C&A definition moved to the card’s ⓘ, the proxy note stays', () => {
  const basis = '%C&A = the share of items that left this step complete and accurate — '
    + 'no loop-back into it. Rolled %C&A is the product of the four steps; the joint '
    + 'count is the measured clean first pass and can differ slightly because a story '
    + 'can loop at more than one step.';
  const html = yieldPanel({
    yield: {
      available: true, n: 84, rolled: 0.321, clean_joint: 27,
      basis, steps: [
        { id: 'refine', label: 'Refined', rate: 0.9, clean_n: 75, n: 84, available: true },
        { id: 'develop', label: 'Developed', rate: 0.8, clean_n: 67, n: 84, available: true },
        { id: 'review', label: 'Reviewed', rate: 0.7, clean_n: 59, n: 84, available: true },
        { id: 'verify', label: 'Verified', rate: 0.6, clean_n: 50, n: 84, available: true },
      ],
    },
  });
  assert.match(html, /<details class="card-info" id="first-pass-definition">/);
  assert.match(html, /<p class="panel-note" id="ctx-ca">/);
  // `esc` keeps the ampersand safe: the text is in the DOM, escaped
  const escaped = basis.replace(/&/g, '&amp;');
  assert.ok(flat(html).includes(flat(escaped)), 'the definition is still in the DOM');
  assert.match(html, /aria-describedby="ctx-ca"/);
  const stability = read('yield.js');
  assert.match(stability, /not DORA's rework rate: this store has no deploy or incident data/);
});

test('prd/83: Blocking keeps the person-hours caveat, the edge definition moved', () => {
  const main = read('main.js');
  assert.match(main, /person level charges every concurrent holder, so it exceeds the role total/);
  const graph = read('graph.js');
  assert.doesNotMatch(graph, /Edge means/);
  assert.match(graph, /person-hours charge every concurrent holder/);
  assert.ok(flat(read('index.html')).includes(flat(CONTEXT_TEXT.edges)));
});

test('prd/83: Timeline keeps censoring + the 40k cap in one short line', () => {
  const main = read('main.js');
  assert.match(main, /right-censored at the snapshot/);
  assert.match(main, /newest \$\{fmtCompact\(state\.events\.length\)\} of \$\{fmtCompact\(capTotal\)\} events loaded/);
  // the aggregation level is a chip (and a panel row), not a sentence
  assert.match(main, /bucketChip\.textContent = state\.timelineBucket \? `\$\{state\.timelineBucket\} buckets`/);
  assert.match(main, /renderContextAggregation\(\)/);
});

test('prd/83: the sources page stays the long form and the panel links to it', () => {
  const main = read('main.js');
  // the facts table still carries the tenant, the snapshot and the counts
  assert.match(main, /\['tenant', meta\.tenant \|\| state\.tenant \|\| '—'\]/);
  assert.match(main, /\['events', String\(meta\.events \?\? '—'\)\]/);
  assert.match(main, /\['duration basis'/);
  const html = read('index.html');
  assert.match(html, /<a id="ctx-sources-link" href="\?view=sources">Sources — the full provenance<\/a>/);
  assert.match(main, /view: 'sources'/);
});

test('prd/83: exports keep the long clock, the page keeps the short one', async () => {
  const { clockNote, clockNoteShort } = await import('../ticket.js');
  const payload = { hours_mode: 'business', assumption: 'business hours (Mon–Fri 09:00-17:00 Europe/Tallinn)' };
  assert.match(clockNote(payload), /durations are business hours on the team calendar/);
  assert.match(clockNote(payload), /a 0 h span can be an evening/);
  assert.match(clockNoteShort(payload), /timestamps are UTC · durations are business hours$/);
  assert.ok(clockNoteShort(payload).length <= 90, 'the page line stays short');
  // the Markdown export writes the long form
  assert.ok(read('ticket.js').includes("...(clockNote(payload) ? ['', `_${clockNote(payload)}_`] : []),"));
});
