/* Registration, separate from the plugin shim so it is testable without the
 * `@opencode/plugin` package installed (the repo's tests run with plain node).
 */

import fs from 'node:fs';

import { catalog } from './tools.js';
import { createTitleSource } from './titles.js';

/** A title source over the operator's exported CSV, or an unconfigured one. */
export function titleSourceFrom(options = {}) {
  if (options.titles) return options.titles;
  return createTitleSource({ path: options.titles_csv, fs: options.fs || fs });
}

/**
 * Put the catalogue on an editor: one namespace, fourteen tools. Returns the
 * built catalogue so a test (or an operator's diagnostic) can inspect it.
 */
export function register(editor, options = {}) {
  const built = catalog({ ...options, titles: titleSourceFrom(options) });
  editor.namespace(built.namespace);
  for (const tool of built.tools) editor.add(tool);
  return built;
}
