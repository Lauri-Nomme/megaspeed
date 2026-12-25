#!/usr/bin/env node
/* The 24-question benchmark from prd/95, plus the `raw` escape hatch, run
 * against a live megaspeed server: 25 calls (24 PRD questions + raw).
 *
 *   node bench.mjs                    # http://127.0.0.1:8766, server default tenant
 *   MEGASPEED_URL=… MEGASPEED_TENANT=… MEGASPEED_EPIC=… node bench.mjs
 *
 * Every question is the phrasing a lead would use, not an endpoint. A pass is
 * **semantic**, not only `ok: true`:
 *
 *   - every digest answer is non-empty and cites at least one `kpis`/`rows`
 *     value (a number the payload can back);
 *   - `raw` is labelled `raw: true`;
 *   - the whole payload fits its budget (4 KB digest, 64 KB raw);
 *   - `ticket` is always called: its key is resolved at run time from the
 *     portfolio (`epics` → first epic → its first measurable ticket-shaped
 *     child row), which is the question the old suite never asked (QA M14/B2).
 *
 * Data gaps are allowed only when the envelope names them in `gaps` — a missing
 * field must never become a number. Epic questions are visibly skipped when
 * `MEGASPEED_EPIC` is unset; per-tool call counts make a missing tool obvious.
 */

import { writeFileSync } from 'node:fs';

import { catalog } from './lib/tools.js';
import { DIGEST_CAP, RAW_CAP, byteLength } from './lib/client.js';
import { WHAT_NEXT_CAP } from './lib/what_next.js';

const TICKET_KEY = /^[A-Z][A-Z0-9]*-\d+$/;

/* Filled in at run time: the ticket changes with the store. */
const ticketQuestion = ['Why is this ticket late?', 'ticket', {}];

const QUESTIONS = [
  // Project health (Q1–Q6)
  ['How is the project doing — what is the constraint?', 'overview', {}],
  ['If I do one thing this week, what?', 'overview', {}],
  ['What is our cycle time, and where is the tail?', 'flow', {}],
  ['Is flow efficiency improving?', 'flow', {}],
  ['How much time is lost to review versus work?', 'flow', {}],
  ['What changed this week?', 'flow', {}],
  // Epics (Q7–Q12)
  ['How is that epic doing?', 'epic', { key: process.env.MEGASPEED_EPIC || '' }],
  ['What is stuck in it right now, and who owns it?', 'epic', { key: process.env.MEGASPEED_EPIC || '' }],
  ['Where did its time go?', 'epic', { key: process.env.MEGASPEED_EPIC || '' }],
  ['Which epic should I look at first?', 'epics', {}],
  ['Which epics have no target window?', 'epics', {}],
  ['What does this epic depend on?', 'epic', { key: process.env.MEGASPEED_EPIC || '' }],
  // Sprint (Q13–Q16)
  ['How is the sprint going — will it land?', 'sprint', {}],
  ['Was it planned, or did scope creep?', 'sprint', {}],
  ['Who is overloaded in this sprint?', 'sprint', {}],
  ['What carried in, and what will carry out?', 'sprint', {}],
  // People and reviews (Q17–Q22)
  ['Who owes reviews now, and how old are they?', 'people', {}],
  ['Who is carrying the most WIP?', 'people', {}],
  ['Is our review process healthy?', 'reviews', {}],
  ['How fast is the first human review?', 'reviews', {}],
  ['Which PRs are too big, and what do they cost?', 'reviews', {}],
  ['Is anyone’s logging trustworthy?', 'worklog', {}],
  // Tickets and hygiene (Q23–Q24)
  ticketQuestion,
  ['What is inconsistent in the data?', 'hygiene', {}],
];

const RAW_QUESTION = ['Can I see the raw health payload?', 'raw', { path: '/api/health' }];

const TOOL_ORDER = [
  'overview', 'flow', 'epic', 'epics', 'sprint', 'ticket',
  'people', 'reviews', 'worklog', 'hygiene', 'raw',
];

const url = process.env.MEGASPEED_URL || 'http://127.0.0.1:8766';
const tenant = process.env.MEGASPEED_TENANT || undefined;

/** Numbers a sentence cites, with thousands separators removed. */
function numbersIn(text) {
  return [...String(text || '').matchAll(/-?\d[\d,]*(?:\.\d+)?/g)]
    .map((match) => Number(match[0].replace(/,/g, '')))
    .filter((value) => Number.isFinite(value));
}

/** Numeric kpi values and row values — the payload's own backing numbers. */
function payloadNumbers(body) {
  const values = [];
  for (const kpi of (body && Array.isArray(body.kpis) ? body.kpis : [])) {
    if (typeof kpi.value === 'number' && Number.isFinite(kpi.value)) values.push(kpi.value);
  }
  for (const row of (body && Array.isArray(body.rows) ? body.rows : [])) {
    if (!row || typeof row !== 'object') continue;
    for (const value of Object.values(row)) {
      if (typeof value === 'number' && Number.isFinite(value)) values.push(value);
    }
  }
  return values;
}

/** True when the answer cites at least one kpi/row value (display rounding ok). */
function citesValue(body) {
  const cited = numbersIn(body && body.answer);
  if (!cited.length) return false;
  return payloadNumbers(body).some((value) => cited.some((number) => {
    if (number === value) return true;
    const tolerance = Math.max(0.051, Math.abs(value) * 1e-9);
    return Math.abs(number - value) <= tolerance;
  }));
}

/** The semantic pass rule; `raw` is judged by its label, not by an answer. */
function evaluate(name, body) {
  if (name === 'raw') {
    if (!body || body.raw !== true) return { semantic: false, why: 'not labelled raw: true' };
    return { semantic: true };
  }
  if (!body || typeof body.answer !== 'string' || !body.answer.trim()) {
    return { semantic: false, why: 'empty answer' };
  }
  if (!citesValue(body)) return { semantic: false, why: 'answer cites no kpi/row value' };
  return { semantic: true };
}

function context() {
  return { signal: new AbortController().signal };
}

/** One tool call, parsed, with the bytes the model would receive. */
async function execute(byName, name, args) {
  const tool = byName.get(name);
  if (!tool) return { name, args, ok: false, bytes: 0, body: null, error: `unknown tool ${name}` };
  const started = Date.now();
  const result = await tool.execute(args, context());
  const bytes = byteLength(result.content);
  let body = null;
  try {
    body = JSON.parse(result.content);
  } catch {
    body = null;
  }
  return {
    name,
    args,
    ms: Date.now() - started,
    bytes,
    body,
    ok: Boolean(body && body.ok),
    error: body && typeof body.error === 'string' ? body.error : 'no JSON body',
  };
}

/**
 * Resolve the ticket question from the store, preferring a **closed** ticket so
 * the completed-cycle sentence is exercised (an open one can only say "open for
 * N h so far").
 *
 * Two sources, cheapest first: `hygiene` names Done tickets with a PR problem
 * (merged-but-open, closed-unmerged) — those have a completed cycle; then the
 * portfolio's children, where the first citable answer is used. A store with no
 * citable ticket is a visible resolution failure, never an omitted call.
 */
async function resolveTicket(byName) {
  let calls = 0;
  let skippedChildren = 0;

  const hygiene = await execute(byName, 'hygiene', {});
  calls += 1;
  if (hygiene.ok) {
    const doneKeys = (hygiene.body.rows || [])
      .filter((row) => row && (row.kind === 'merged_open' || row.kind === 'closed_unmerged'))
      .map((row) => row.key)
      .filter((key) => typeof key === 'string' && TICKET_KEY.test(key));
    for (const key of doneKeys.slice(0, 4)) {
      const trial = await execute(byName, 'ticket', { key });
      calls += 1;
      if (trial.ok && evaluate('ticket', trial.body).semantic
          && /from created to done/i.test(trial.body.answer || '')) {
        return { key, calls, skippedChildren, source: 'hygiene' };
      }
      skippedChildren += 1;
    }
  }

  const portfolio = await execute(byName, 'epics', {});
  calls += 1;
  if (!portfolio.ok) {
    return { error: `epics failed: ${portfolio.error}`, calls, skippedChildren };
  }
  const epicKeys = (portfolio.body.rows || [])
    .map((row) => row && row.key)
    .filter((key) => typeof key === 'string' && TICKET_KEY.test(key));
  for (const epicKey of epicKeys) {
    const epic = await execute(byName, 'epic', { key: epicKey });
    calls += 1;
    if (!epic.ok) continue;
    const children = (epic.body.rows || [])
      .filter((row) => row && typeof row.key === 'string' && TICKET_KEY.test(row.key));
    for (const child of children) {
      const trial = await execute(byName, 'ticket', { key: child.key });
      calls += 1;
      if (trial.ok && evaluate('ticket', trial.body).semantic) {
        return { key: child.key, epic: epicKey, calls, skippedChildren, source: 'epic' };
      }
      skippedChildren += 1;
    }
  }
  return { error: 'no ticket-shaped child row with a citable answer', calls, skippedChildren };
}

async function main() {
  const { tools } = catalog({ url, tenant, titles_csv: process.env.MEGASPEED_TITLES_CSV });
  const byName = new Map(tools.map((tool) => [tool.name, tool]));
  const missingEpic = !process.env.MEGASPEED_EPIC;

  const resolution = await resolveTicket(byName);
  if (resolution.key) {
    ticketQuestion[0] = `Why is ${resolution.key} late?`;
    ticketQuestion[2].key = resolution.key;
  }

  const rows = [];
  for (const [index, [question, name, args]] of QUESTIONS.entries()) {
    const n = index + 1;
    const base = { n, question, tool: name, bytes: 0, ms: 0, answer: '', gaps: [], path: '' };
    if (name === 'epic' && missingEpic) {
      rows.push({ ...base, skipped: true, ok: false, semantic: false, reason: 'set MEGASPEED_EPIC' });
      continue;
    }
    if (name === 'ticket' && !resolution.key) {
      rows.push({
        ...base,
        ok: false,
        semantic: false,
        error: `ticket key not resolved (${resolution.error})`,
      });
      continue;
    }
    const result = await execute(byName, name, args);
    const verdict = evaluate(name, result.body);
    const cap = name === 'raw' ? RAW_CAP : name === 'what_next' ? WHAT_NEXT_CAP : DIGEST_CAP;
    rows.push({
      ...base,
      ms: result.ms,
      bytes: result.bytes,
      body: result.body,
      ok: result.ok,
      error: result.error,
      semantic: verdict.semantic,
      why: verdict.why,
      over: result.bytes > cap,
      cap,
      answer: result.body && typeof result.body.answer === 'string' ? result.body.answer : '',
      gaps: (result.body && Array.isArray(result.body.gaps) ? result.body.gaps : [])
        .map((gap) => gap && gap.field),
      path: name === 'raw' ? (result.body && result.body.url) || args.path : '',
    });
  }

  const raw = await execute(byName, RAW_QUESTION[1], RAW_QUESTION[2]);
  const rawVerdict = evaluate('raw', raw.body);
  rows.push({
    n: QUESTIONS.length + 1,
    question: RAW_QUESTION[0],
    tool: 'raw',
    ms: raw.ms,
    bytes: raw.bytes,
    body: raw.body,
    ok: raw.ok,
    error: raw.error,
    semantic: rawVerdict.semantic,
    why: rawVerdict.why,
    over: raw.bytes > RAW_CAP,
    cap: RAW_CAP,
    answer: '',
    gaps: [],
    path: (raw.body && raw.body.url) || RAW_QUESTION[2].path,
  });

  for (const row of rows) {
    const passed = row.ok && row.semantic && !row.over;
    const status = row.skipped ? 'skip' : passed ? 'ok' : 'FAIL';
    const answer = row.answer.length > 58 ? `${row.answer.slice(0, 58)}…` : row.answer;
    console.log(
      `${String(row.n).padStart(2)}  ${status.padEnd(4)}  ${row.tool.padEnd(8)}  `
      + `${String(row.bytes).padStart(4)} B  ${String(row.ms).padStart(4)} ms  `
      + `${answer || row.path}`,
    );
    if (row.skipped) console.log(`    skipped: ${row.reason}`);
    else if (!row.ok) console.log(`    error: ${row.error}`);
    else if (!row.semantic) console.log(`    semantic: ${row.why}`);
    else if (row.over) console.log(`    over budget: ${row.bytes} > ${row.cap} B`);
    if (row.gaps.length) console.log(`    gaps: ${row.gaps.join(', ')}`);
  }

  const executed = rows.filter((row) => !row.skipped);
  const prd = executed.filter((row) => row.tool !== 'raw');
  const skipped = rows.filter((row) => row.skipped);
  const answered = prd.filter((row) => row.ok && row.semantic && !row.over);
  const failed = executed.filter((row) => !(row.ok && row.semantic && !row.over));
  const overBudget = executed.filter((row) => row.over);
  const largest = Math.max(0, ...executed.map((row) => row.bytes));
  const counts = {};
  for (const row of executed) counts[row.tool] = (counts[row.tool] || 0) + 1;

  console.log('');
  console.log(
    `answered ${answered.length}/${prd.length} PRD questions`
    + ` · raw ${raw.ok && rawVerdict.semantic && !(raw.bytes > RAW_CAP) ? 'ok' : 'FAIL'}`
    + ` · failed ${failed.length} · over budget ${overBudget.length} · largest ${largest} B`,
  );
  if (skipped.length) {
    console.log(
      `skipped ${skipped.length} PRD question(s) — set MEGASPEED_EPIC to a real epic key`
      + ` to execute them`,
    );
  }
  console.log(
    `calls ${executed.length} (${prd.length} PRD + 1 raw) · `
    + `tools: ${TOOL_ORDER.map((name) => `${name} ${counts[name] || 0}`).join(', ')}`,
  );
  if (resolution.key) {
    const why = resolution.source === 'hygiene'
      ? 'a Done ticket named by hygiene'
      : `first measurable child of epic ${resolution.epic}`;
    console.log(
      `ticket resolved at run time: ${resolution.key} (${why}; ${resolution.calls} preflight call(s)`
      + `${resolution.skippedChildren ? `, ${resolution.skippedChildren} skipped candidate(s)` : ''})`,
    );
  } else {
    console.log(`ticket resolution FAILED: ${resolution.error}`);
  }
  // The parity sweep runs this bench against the flag-off and flag-on servers
  // and diffs the tool answers; timings are excluded (they are the point of
  // the sweep's own cold mode, not of an answer comparison).
  const dumpPath = process.env.MEGASPEED_BENCH_JSON;
  if (dumpPath) {
    writeFileSync(dumpPath, JSON.stringify({
      url,
      tenant: tenant || null,
      ticket: resolution.key || null,
      rows: rows.map((row) => ({
        n: row.n,
        question: row.question,
        tool: row.tool,
        args: row.args,
        skipped: Boolean(row.skipped),
        ok: Boolean(row.ok),
        semantic: Boolean(row.semantic),
        over: Boolean(row.over),
        gaps: row.gaps,
        path: row.path,
        answer: row.answer,
        body: row.body === undefined ? null : row.body,
      })),
    }));
  }

  const ticketCalled = (counts.ticket || 0) >= 1;
  if (!ticketCalled) console.log('FAIL: ticket was never called');
  process.exitCode = failed.length || overBudget.length || !ticketCalled ? 1 : 0;
}

main().catch((error) => {
  console.error(`bench failed: ${error && error.stack ? error.stack : error}`);
  process.exitCode = 1;
});
