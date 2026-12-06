# opencode-megaspeed

The OpenCode V2 plugin part of prd/95 and prd/96: one tool namespace
(`tools.megaspeed.*`) over the local megaspeed server's `/api/digest/*` family
and the closed query protocol (`describe` / `query`).

Read-only. GET and one idempotent POST. Loopback by default. No store access, no
SQL, no model calls: every number comes from the same cached bundle the
dashboard renders, so a tool answer and a screen cannot disagree.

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
| `what_next` | `days?`, `blockers?`, `include_idle?` | deterministic morning brief: team blockers ranked by a fixed score (`blockers` 1–10, default 3) and each person's next action; key-shaped, ≤ 8 KB, titles when they fit; unknown arguments rejected before the network |
| `reviews` | `days?` | first-human-review median/p90 (the payload’s tail quantile), rounds median over merged PRs + p90, size vs cap, oversize cost |
| `worklog` | `days?` | logged vs visible PR hours: per-story outliers plus the aggregate, late worklogs |
| `hygiene` | `days?` | Done-with-open-PR, closed-unmerged, no-PR, missing boundaries, labels |
| `raw` | `path` | GET one allowlisted `/api/…` read path, max 64 KB, labelled `raw: true` |
| `describe` | `what?`, `name?` | the query registry: index (default), metric, dimensions, shapes, entity, values, annotations; ≤ 4 KB |
| `query` | the closed query document | aggregate / series / rows / point / compare, metrics ≤ 3, limit ≤ 25, `offset` pages rows/point |

The `days` digests return the same envelope:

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

## The query layer (prd/96)

`describe` and `query` are a second, small protocol: a closed JSON document in,
a block envelope out. The plugin adds **no metric semantics, arithmetic or
defaults** — the server applies and echoes them — and only:

- adds `v` (the document version) and the configured `?tenant=`;
- caches the catalog by `catalog_version` (queries are never cached, so a title
  edit or a definition change shows immediately);
- summarises a **single-block** response in one sentence, quoting only numbers
  that block carries, never for `compare`/multi-block, never a title;
- applies the operator's titles (§ Titles) after the server's 3,584 B cap;
- keeps the whole tool response at or under 4,096 B.

Shapes: `aggregate`, `series`, `rows`, `point`, `compare`. Filters are
dimensions (`filters`); entity rows use `where`; `window` is `{days}` or
`{start,end}`; `at` defaults to the snapshot on `point`. The plugin rejects
unknown top-level **and nested** keys before the network. The tool schema is
deliberately open at the loader (`additionalProperties: true`) because the
loader strips properties it does not know; that lets a typo reach the plugin's
**own closed validator** instead of silently answering an unfiltered query
(QA M11). The validator opens only the two maps whose keys are data
(`filters`, `where`), not their operators. `describe.values` pages with
`offset`, `rows`/`point` page with `limit` + `offset` (the block echoes
`offset`/`next_offset`; aggregate, series and compare reject it), and every
`describe` answer is served from a
`(what, name, offset)` cache. The plugin surfaces the server's
`{code, error, path, valid, hint}` verbatim. Call `describe` when a name, field
or value is rejected; two calls answer the corpus.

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
| `document_version` | `1` / last seen | the `v` sent with a query before any catalog response has been read; updated from every response |

## Titles

The store has no titles by design. In the web UI's Titles panel, **Download
titles CSV** writes `megaspeed-titles-<tenant>-<YYYYMMDD>.csv`
(`key,summary,issuetype`, RFC 4180). Point `titles_csv` at that file; the plugin
reads it from disk, labels every attached title `title_source: "user-file"`,
re-reads on mtime change, and never writes, fetches or forwards it.

Digest rows get `title`/`issuetype`. Query responses follow prd/96 §8:

- a group/row `ticket` → `ticket_title`, `epic`/`epic_key` → `epic_title`,
  `key` → `title`; `tickets`/`ticket_keys` arrays → `<field>_titles` maps
  (first five keys); `issuetype` rides on the object;
- each title is capped at 120 characters (`title_truncated: true` when cut);
- the top-level `titles` block carries counts and the file's mtime age only
  (`available`, `attached`, `rows`, `skipped`, `duplicates`, `file_age_h`,
  `mtime`, `warning?`, `titles_omitted?`) — never a second source label;
- if the filename names another tenant, **nothing is attached** and `warning`
  says so; an unparseable filename attaches with the same kind of warning;
- a missing or malformed file is `{available: false, reason}` — the query still
  answers.

The `what_next` brief annotates the same key placements (`tickets` arrays on
blockers and a person’s `next`/`alternates`/`authored`, plus any `key`/`ticket`/
`epic` field) and reports `titles.attached` and `titles.omitted`. The brief has
its own **8 KB** budget (prd/98 §B3: every active person is mandatory), so
titles are attached greedily only while the whole response fits; the rest are
omitted. `attached` counts the unique titles rendered and `omitted` counts each
omitted title once, so both are comparable to the file's row count rather than
to placements. A blocker, a person or a number is never dropped to make room for
a title.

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
- `query` posts one idempotent JSON document to `/api/query`; it sends no
  cookies, follows no redirects, and never puts a title, tenant or free text in
  a filter or metric.
- The configured tenant is the boundary: it replaces any `tenant` query in a raw
  path or on a query, and with no tenant configured an explicit `tenant` is
  refused before the network — a raw path cannot choose another store.
- Digests are trimmed by dropping **tail rows only**; `rows_total`,
  `rows_dropped` and `truncated` keep the reader honest, and a number is never
  trimmed. Query responses drop titles from the largest rows first (a title
  allowance of 512 B), and drop tail rows only when the server payload alone is
  over its 3,584 B wire cap.
- Nothing here authenticates: the server is expected to be the operator's own
  loopback instance (bind `127.0.0.1`).
