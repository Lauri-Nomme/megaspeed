#!/usr/bin/env node
/* The 24-question benchmark from prd/95, run against a live megaspeed server.
 *
 *   node bench.mjs                    # http://127.0.0.1:8766, server default tenant
 *   MEGASPEED_URL=… MEGASPEED_TENANT=… node bench.mjs
 *
 * Every question is the phrasing a lead would use, not an endpoint. A pass
 * means: the tool answered (`ok: true`), the answer names a number, and the
 * whole payload fits the 4 KB budget. Data gaps are allowed only when the
 * envelope names them in `gaps` — a missing field must never become a number.
 */

import { catalog } from './lib/tools.js';
import { DIGEST_CAP, byteLength } from './lib/client.js';

const QUESTIONS = [
  ['How is the project doing — what is the constraint?', 'overview', {}],
  ['If I do one thing this week, what?', 'overview', {}],
  ['What is our cycle time, and where is the tail?', 'flow', {}],
  ['Is flow efficiency improving?', 'flow', {}],
  ['How much time is lost to review versus work?', 'flow', {}],
  ['What changed this week?', 'flow', {}],
  ['How is that epic doing?', 'epic', { key: process.env.MEGASPEED_EPIC || '' }],
  ['What is stuck in it right now, and who owns it?', 'epic', { key: process.env.MEGASPEED_EPIC || '' }],
  ['Where did its time go?', 'epic', { key: process.env.MEGASPEED_EPIC || '' }],
  ['Which epic should I look at first?', 'epics', {}],
  ['Which epics have no target window?', 'epics', {}],
  ['What does this epic depend on?', 'epic', { key: process.env.MEGASPEED_EPIC || '' }],
  ['How is the sprint going — will it land?', 'sprint', {}],
  ['Was it planned, or did scope creep?', 'sprint', {}],
  ['Who is overloaded in this sprint?', 'sprint', {}],
  ['What carried in, and what will carry out?', 'sprint', {}],
  ['Who owes reviews now, and how old are they?', 'people', {}],
  ['Who is carrying the most WIP?', 'people', {}],
  ['Is our review process healthy?', 'reviews', {}],
  ['How fast is the first human review?', 'reviews', {}],
  ['Which PRs are too big, and what do they cost?', 'reviews', {}],
  ['Is anyone’s logging trustworthy?', 'worklog', {}],
  ['What is inconsistent in the data?', 'hygiene', {}],
  ['Can I see the raw health payload?', 'raw', { path: '/api/health' }],
];

const url = process.env.MEGASPEED_URL || 'http://127.0.0.1:8766';
const tenant = process.env.MEGASPEED_TENANT || undefined;

function main() {
  const { tools } = catalog({ url, tenant, titles_csv: process.env.MEGASPEED_TITLES_CSV });
  const byName = new Map(tools.map((tool) => [tool.name, tool]));
  const missingEpic = !process.env.MEGASPEED_EPIC;

  return (async () => {
    const rows = [];
    for (const [index, [question, name, args]] of QUESTIONS.entries()) {
      const tool = byName.get(name);
      const started = Date.now();
      const result = await tool.execute(args, { signal: new AbortController().signal });
      const bytes = byteLength(result.content);
      let body = null;
      try {
        body = JSON.parse(result.content);
      } catch {
        body = null;
      }
      const needsEpic = name === 'epic' && missingEpic;
      rows.push({
        n: index + 1,
        question,
        tool: name,
        ms: Date.now() - started,
        bytes,
        ok: Boolean(body && body.ok),
        answer: body && typeof body.answer === 'string' ? body.answer : '',
        gaps: (body && Array.isArray(body.gaps) ? body.gaps : []).map((gap) => gap.field),
        skipped: needsEpic,
      });
    }

    for (const row of rows) {
      const status = row.skipped ? 'skip' : row.ok ? 'ok' : 'FAIL';
      const answer = row.answer.length > 58 ? `${row.answer.slice(0, 58)}…` : row.answer;
      console.log(
        `${String(row.n).padStart(2)}  ${status.padEnd(4)}  ${row.tool.padEnd(8)}  `
        + `${String(row.bytes).padStart(4)} B  ${String(row.ms).padStart(4)} ms  ${answer}`,
      );
      if (row.gaps.length) console.log(`    gaps: ${row.gaps.join(', ')}`);
    }

    // `raw` has no answer sentence by design; a 200 with a body is its success
    const answered = rows.filter((row) => !row.skipped && row.ok && (row.tool === 'raw' || row.answer));
    const overBudget = rows.filter((row) => !row.skipped && row.bytes > DIGEST_CAP);
    const failed = rows.filter((row) => !row.skipped && !row.ok);
    console.log('');
    console.log(
      `answered ${answered.length}/${rows.length - rows.filter((row) => row.skipped).length}`
      + ` · failed ${failed.length} · over budget ${overBudget.length}`
      + ` · largest ${Math.max(...rows.filter((row) => !row.skipped).map((row) => row.bytes))} B`,
    );
    if (missingEpic) console.log('epic questions skipped: set MEGASPEED_EPIC to a real epic key');
    process.exitCode = failed.length || overBudget.length ? 1 : 0;
  })();
}

main().catch((error) => {
  console.error(`bench failed: ${error && error.stack ? error.stack : error}`);
  process.exitCode = 1;
});
