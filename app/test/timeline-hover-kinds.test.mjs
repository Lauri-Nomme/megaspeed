/* Every hit kind the timeline can produce must be handled by the hover card.
 *
 * The bug this pins: `showHover` ended with an `else` that assumed a PR, so a
 * hit with no PR (`histogram`, a lane rule) called `phases(undefined)` →
 * `lifecycle()` → `pr.id` threw a TypeError on **every** mouse move across the
 * histogram strip, and the previous card stayed on screen. 16 errors in a sweep.
 *
 * A static check is the right shape here: the failure is a *missing branch*, and
 * a canvas hover cannot be exercised in `node --test`. Enumerating the kinds the
 * file builds against the branches it handles catches the next one when it is
 * added, not when a user finds it.
 */
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

const source = readFileSync(new URL('../timeline.js', import.meta.url), 'utf8');

/** The text of one method body, by name, up to the next `\n  name(` or `\n  }`. */
function methodBody(name) {
  const start = source.indexOf(`  ${name}(`);
  assert.ok(start >= 0, `${name}() not found`);
  const next = source.slice(start + 1).search(/\n  [A-Za-z_$][\w$]*\s*\(/);
  return source.slice(start, next > 0 ? start + 1 + next : source.length);
}

test('every hit kind the timeline builds is handled by showHover', () => {
  const built = new Set(
    [...source.matchAll(/kind:\s*'([a-z]+)'/g)].map((match) => match[1]),
  );
  assert.ok(built.size >= 8, `expected the hit kinds, found ${[...built].join(', ')}`);
  const hover = methodBody('showHover');
  const handled = new Set(
    [...hover.matchAll(/hit\.kind\s*===\s*'([a-z]+)'/g)].map((match) => match[1]),
  );
  // The PR card is the `hit.pr` fallback rather than a kind, by design.
  const covered = handled.has('pr') ? handled : new Set([...handled, 'pr']);
  const missing = [...built].filter((kind) => !covered.has(kind));
  assert.deepEqual(missing, [], `hit kinds with no hover branch: ${missing.join(', ')}`);
});

test('the hover chain ends in a clearing fallback, not an assume-a-PR else', () => {
  const hover = methodBody('showHover');
  assert.match(hover, /\}\s*else\s*if\s*\(hit\.pr\)\s*\{/,
    'the PR card must be guarded by hit.pr');
  assert.match(hover, /\}\s*else\s*\{[\s\S]{0,200}?this\.clearHover\(\);/,
    'an unknown hit kind must clear the card, not leave the previous one');
  assert.doesNotMatch(hover, /\}\s*else\s*\{\s*const pr = hit\.pr;/,
    'an unguarded else that assumes a PR is the bug');
});

test('lifecycle tolerates a missing subject', () => {
  const body = methodBody('lifecycle');
  assert.match(body, /if\s*\(!pr\s*\|\|\s*pr\.id\s*==\s*null\)\s*return\s*\[\]/,
    'a hover must never throw on an empty part of the chart');
});
