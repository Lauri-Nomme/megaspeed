/* A symbol that is called but never imported is a ReferenceError at runtime, and
 * no test in this repo loaded the browser path that would hit it. That is how
 * `streamIsQueue` (app/scope.js) reached production: called in app/main.js,
 * imported from `/scope.js` by app/tables.js, and simply missing from main.js's
 * import list — so changing the scope on the Queue page threw, and the control
 * looked dead.
 *
 * The guard is static and cheap: for every module under app/, collect its
 * exported names; then in every other module, a call `name(` that is not
 * imported, not defined locally and not a property access is a violation.
 * It cannot prove correctness, but it catches this exact class before a browser
 * does.
 */
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, readdirSync } from 'node:fs';
import { join } from 'node:path';

const APP = new URL('../', import.meta.url).pathname;   // app/
const files = readdirSync(APP).filter((name) => name.endsWith('.js'));

/** `export function x` / `export const x` / `export { a, b as c }` / `export class X`. */
function exportsOf(source) {
  const names = new Set();
  for (const match of source.matchAll(/export\s+(?:async\s+)?function\s+([A-Za-z_$][\w$]*)/g)) {
    names.add(match[1]);
  }
  for (const match of source.matchAll(/export\s+(?:const|let|class)\s+([A-Za-z_$][\w$]*)/g)) {
    names.add(match[1]);
  }
  for (const match of source.matchAll(/export\s*\{([^}]*)\}/g)) {
    for (const part of match[1].split(',')) {
      const piece = part.trim().split(/\s+as\s+/);
      const exported = (piece[1] || piece[0] || '').trim();
      if (exported) names.add(exported);
    }
  }
  return names;
}

/** Everything a module brings into scope: named imports and local declarations. */
function localNames(source) {
  const names = new Set();
  for (const match of source.matchAll(/import\s*\{([^}]*)\}\s*from/g)) {
    for (const part of match[1].split(',')) {
      const piece = part.trim().split(/\s+as\s+/);
      const local = (piece[1] || piece[0] || '').trim();
      if (local) names.add(local);
    }
  }
  for (const match of source.matchAll(/import\s+([A-Za-z_$][\w$]*)\s+from/g)) {
    names.add(match[1]);
  }
  for (const match of source.matchAll(/(?:function|const|let|var|class)\s+([A-Za-z_$][\w$]*)/g)) {
    names.add(match[1]);
  }
  return names;
}

/** Comments and strings are not calls: strip them before scanning. */
function codeOnly(source) {
  return source
    .replace(/\/\*[\s\S]*?\*\//g, ' ')
    .replace(/(^|[^:])\/\/[^\n]*/g, '$1')
    .replace(/`(?:\\[\s\S]|[^`\\])*`/g, '``')
    .replace(/'(?:\\.|[^'\\])*'/g, "''")
    .replace(/"(?:\\.|[^"\\])*"/g, '""');
}

const sources = new Map(files.map((name) => [
  name, readFileSync(join(APP, name), 'utf8'),
]));
const code = new Map([...sources].map(([name, source]) => [name, codeOnly(source)]));
const exportedBy = new Map();
for (const [name, source] of sources) {
  for (const symbol of exportsOf(source)) {
    if (!exportedBy.has(symbol)) exportedBy.set(symbol, []);
    exportedBy.get(symbol).push(name);
  }
}

test('every call to another module’s export is imported (or defined) locally', () => {
  const violations = [];
  for (const [name, source] of sources) {
    const local = localNames(source);
    const body = code.get(name);
    for (const symbol of exportedBy.keys()) {
      if (local.has(symbol)) continue;
      // a call, not a property access, a string, or a method definition
      const call = new RegExp(`(^|[^.\\w$])${symbol}\\s*\\(`);
      if (!call.test(body)) continue;
      const definition = new RegExp(`^\\s*(?:async\\s+)?${symbol}\\s*\\(`, 'm');
      if (definition.test(body)) continue;
      const declared = new RegExp(`(?:function|const|let|var|class)\\s+${symbol}\\b`);
      if (declared.test(body)) continue;
      violations.push(`${name}: calls ${symbol}() — exported by ${exportedBy.get(symbol).join(', ')} — without importing it`);
    }
  }
  assert.deepEqual(violations, [], `unimported cross-module calls:\n${violations.join('\n')}`);
});

test('the scope module’s streamIsQueue is imported wherever it is called', () => {
  // The regression this guard was written for, pinned by name.
  const main = sources.get('main.js');
  assert.match(main, /import\s*\{[^}]*\bstreamIsQueue\b[^}]*\}\s*from\s*'\/scope\.js'/);
  assert.match(main, /\bstreamIsQueue\s*\(/);
});
