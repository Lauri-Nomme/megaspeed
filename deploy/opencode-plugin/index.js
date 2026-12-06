/* The OpenCode V2 plugin part (prd/95, prd/96).
 *
 * `plugins: ["/absolute/path/to/deploy/opencode-plugin"]` in opencode.json loads
 * this. The server part registers one namespace — `tools.megaspeed.*` — with
 * twelve read-only digest tools (including prd/98's `what_next`) and the two
 * closed query-protocol tools (`describe`, `query`).
 *
 * Options (the config entry's `options` object):
 *
 *   url               base URL, default http://127.0.0.1:8766
 *   tenant            dataset name; omit to use the server's default tenant
 *   timeout_ms        per-request budget, default 15000
 *   titles_csv        path to the operator's exported titles file (prd/95)
 *   document_version  `v` for a query before any catalog response; default 1
 */

import { Plugin } from '@opencode/plugin';

import { register } from './lib/register.js';

export default Plugin.define({
  id: 'megaspeed',
  async setup(ctx) {
    await ctx.tool.transform((editor) => register(editor, ctx.options || {}));
  },
});
