/* The OpenCode V2 plugin part (prd/95).
 *
 * `plugins: ["/absolute/path/to/deploy/opencode-plugin"]` in opencode.json loads
 * this. The server part registers one namespace — `tools.megaspeed.*` — and
 * eleven read-only tools over the local megaspeed digests.
 *
 * Options (the config entry's `options` object):
 *
 *   url         base URL, default http://127.0.0.1:8766
 *   tenant      dataset name; omit to use the server's default tenant
 *   timeout_ms  per-request budget, default 5000
 *   titles_csv  path to the operator's exported titles file (prd/95); optional
 */

import { Plugin } from '@opencode/plugin';

import { register } from './lib/register.js';

export default Plugin.define({
  id: 'megaspeed',
  async setup(ctx) {
    await ctx.tool.transform((editor) => register(editor, ctx.options || {}));
  },
});
