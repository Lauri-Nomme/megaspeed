# opencode-megaspeed

The OpenCode V2 plugin part of prd/95: one tool namespace (`tools.megaspeed.*`)
over the local megaspeed server's `/api/digest/*` family.

Read-only. GET only. Loopback by default. No store access, no SQL, no model
calls: every number comes from the same cached bundle the dashboard renders, so
a tool answer and a screen cannot disagree.

## Tools

| tool | args | answers |
|---|---|---|
| `overview` | `days?` | the constraint, removable hours, the top levers with hours at stake and scope, cycle, yield |
| `flow` | `days?` | cycle median/p85 + tail, efficiency, waiting split, change vs previous window (default 28 d) |
| `epics` | `days?` | portfolio ranked by open points × oldest wait, target availability |
| `epic` | `key` | one epic: done/total, stuck children with owner, top segments, gaps |
| `sprint` | `id?` | numeric sprint id or omit for active; payload names the sprint number; clock, committed vs adopted, at-risk, forecast refusal, carry |
| `ticket` | `key` | the one-sentence answer, segments, PRs, efficiency, censoring |
| `people` | `days?` | per person (pseudonyms, bots out): PRs owed, oldest/median wait, mean concurrent WIP |
| `reviews` | `days?` | first-human-review median/p90 (the payload’s tail quantile), rounds median over merged PRs + p90, size vs cap, oversize cost |
| `worklog` | `days?` | logged vs visible PR hours: per-story outliers plus the aggregate, late worklogs |
| `hygiene` | `days?` | Done-with-open-PR, closed-unmerged, no-PR, missing boundaries, labels |
| `raw` | `path` | GET one allowlisted `/api/…` read path, max 64 KB, labelled `raw: true` |

Every digest returns the same envelope:

```json
{"ok": true, "as_of": "…", "tenant": "demo", "window": {"days": 28, "label": "4 weeks"},
 "hours_mode": "business", "answer": "one sentence",
 "kpis": [{"label": "…", "value": 1, "unit": "d", "n": 10}],
 "rows": [], "rows_total": 10, "caveats": [], "gaps": [{"field": "target_end", "why": "…"}]}
```

`gaps` is the honesty mechanism: when the store cannot answer a field (titles,
target windows, dependencies, the assignee split), it is named there — never
null, never guessed. A tool never throws: an unreachable server is
`{"ok": false, "error": "…", "hint": "…"}`.

## Install (deploy step, outside the repo's tests)

```bash
cd deploy/opencode-plugin
bun install            # or: npm install
```

Then add the directory to `~/.config/opencode/opencode.json`:

```jsonc
{
  "plugins": [
    {
      "package": "/absolute/path/to/deploy/opencode-plugin",
      "options": {
        "url": "http://127.0.0.1:8766",
        // "tenant": "demo-tlla",
        "titles_csv": "/home/you/megaspeed-titles-demo-tlla-20261204.csv"
      }
    }
  ]
}
```

Restart OpenCode; the tools appear as `tools.megaspeed.*` (and through
`search()`). A project-local `.opencode/plugins/` directory also loads
automatically, if you would rather scope it to one repo.

Options:

| option | default | meaning |
|---|---|---|
| `url` | `http://127.0.0.1:8766` | megaspeed base URL; must be http(s), no credentials |
| `tenant` | server default | dataset name; the configured tenant overrides any `?tenant=` on a path |
| `timeout_ms` | `15000` | per-request budget; 15 s covers the first (cold) call for a wide window |
| `titles_csv` | none | the operator's exported titles file (see below) |

## Titles

The store has no titles by design. In the web UI's Titles panel, **Download
titles CSV** writes `megaspeed-titles-<tenant>-<YYYYMMDD>.csv`
(`key,summary,issuetype`, RFC 4180). Point `titles_csv` at that file; the plugin
reads it from disk, labels every attached title `title_source: "user-file"`,
re-reads on mtime change, and never writes, fetches or forwards it.

## Test and benchmark

```bash
node --disable-warning=MODULE_TYPELESS_PACKAGE_JSON --test test/*.test.mjs   # stub server, no deps
MEGASPEED_EPIC=DEMO-123 node bench.mjs                                     # 24 PRD questions + raw, live
```

The benchmark is the acceptance test from the PRD: 24 PRD questions plus the
`raw` escape hatch (25 calls). It resolves a real ticket at run time
(`epics` → first epic → its first measurable ticket-shaped child → `ticket`), so
the ticket question is always executed. A pass is semantic, not only `ok: true`: every
digest answer must be non-empty and cite at least one `kpis`/`rows` value, and
`raw` must be labelled `raw: true`. Epic questions are visibly skipped when
`MEGASPEED_EPIC` is unset; per-tool call counts are printed so a missing tool is
obvious. Failures exit non-zero.

## Safety boundary

- `/raw` is an explicit allowlist of read-only paths. Writes (`POST`/`DELETE`),
  `/api/eval`, `/api/screenshot` and `/api/simulate` are unreachable, foreign
  origins are refused, and a response over 64 KB is refused before it enters
  context.
- The configured tenant is the boundary: it replaces any `tenant` query in a raw
  path, and with no tenant configured an explicit `tenant` is refused before the
  network — a raw path cannot choose another store.
- Digests are trimmed by dropping **tail rows only**; `rows_total`,
  `rows_dropped` and `truncated` keep the reader honest, and a number is never
  trimmed.
- Nothing here authenticates: the server is expected to be the operator's own
  loopback instance (bind `127.0.0.1`).
