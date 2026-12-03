# 95 — megaspeed as an agent tool

Status: **analysis / draft. No implementation.**

## The question

Can an LLM running inside this OpenCode build (V2, code mode) call megaspeed as a
tool — "how is the project doing?", "why is DEMO-347 late?", "who owes reviews?" —
instead of a human opening the dashboard?

## What this build actually supports (verified, not assumed)

| fact | evidence |
|---|---|
| Code mode can `fetch` loopback | `fetch('http://127.0.0.1:8766/api/health')` → 200 from `execute` |
| Tools come from **MCP servers** and **plugins** | `mcp.servers` + a `perplexity-computer` namespace already in `search()`; plugins doc: "adds tools" |
| Local MCP servers are a first-class CLI path | `opencode mcp add <name> -- <command…>` |
| V2 plugin tools exist (`ctx.tool.transform`, `options.codemode`, `namespace`) | V2 docs `/build/plugins/server` |
| The **installed** plugin package is older | `@opencode-ai/plugin@1.3.15` has the V1 `tool({args, execute})` shape; `@opencode/plugin@2.4.4` (the V2 API) is on npm but **not installed** |
| opencode version | `v2.4.3` |

So: three viable transports. The deciding constraint is not the transport but the
**payload size** and the **semantics** of what a question needs.

## Payload reality (tenant `demo-tlla`, v0.40.0)

| endpoint | size | usable raw? |
|---|---:|---|
| `/api/insights` | **1,119 KB** | no — it is the whole metrics bundle |
| `/api/sprint/active` | **191 KB** | no — 41 rows with events |
| `/api/aging` | 66 KB | borderline |
| `/api/verdict` | 33 KB | borderline |
| `/api/queues` | 22 KB | borderline |
| `/api/delivery` | 17 KB | borderline |
| `/api/epics` | 14 KB | yes |
| `/api/trend` | 13 KB | yes |
| `/api/ticket/{key}` | 11 KB | yes |
| `/api/epic/{key}` | ~11 KB | yes |
| `/api/blocking` | 1.8 KB | yes |
| `/api/health` | 1 KB | yes |

A naive `fetch + JSON` tool would put ~1.4 MB into context for one question. The
tool surface must return **digests** (≤ 2–4 KB each), not payloads.

## Three options

| | A. Skill + `fetch` | B. **MCP server** | C. V2 plugin namespace |
|---|---|---|---|
| works today | **yes** (proven) | yes (`mcp add`) | needs `bun add @opencode/plugin@2.4.x` |
| tools in code mode | no — the model hand-writes `fetch` | **yes**, as a namespace | **yes**, `tools.megaspeed.*` |
| digests | the model does them, badly | in the server | in the plugin |
| other clients (Claude, IDE) | no | **yes** | no (opencode only) |
| extra process | no | one (stdio, per session) | none |
| coupling | endpoint docs only | JSON-RPC + digest contract | the plugin API version |
| testable in this repo | n/a | **yes** (pytest over JSON-RPC) | node/ts only |
| context cost | high (raw payloads) | low | low |

**Recommendation: B (MCP server), with A as the same-day interim and C only if the
child process turns out to be annoying.**

Why not C first: the V2 plugin API is newer than the installed package, it only
serves OpenCode, and its tool code runs inside the opencode server, where a
megaspeed crash becomes an opencode bug. MCP is the documented, portable edge.

## The digest contract (the actual work)

Add a read-only route family to megaspeed — `/api/digest/…` — so the MCP server is
a **thin 1:1 proxy** and every digest is unit-tested in this repo. This also makes
the digests reusable by a future UI or a weekly automation.

| tool | input | returns (≤ 4 KB) |
|---|---|---|
| `megaspeed_health` | — | version, snapshot age, tenant, counts, hours mode |
| `megaspeed_overview` | `days?` | the constraint verdict (label, removable h, live vs tail), the top 3 levers with `n`, cycle median/p85, first-pass yield, comment tax |
| `megaspeed_epics` | `days?` | 71 → windowed rows: key, state, stories done/total, points, oldest wait, assignee |
| `megaspeed_epic` | `key` | head, segment aggregate, top 5 at-risk (story, segment, age, owner, why), the two inverse gaps, review summary (rounds, size, first review) |
| `megaspeed_sprint` | `id?` (default active) | clock (day N/M, business days left), committed/adopted, done, at-risk count+points, forecast **or its refusal**, top 5 at-risk, carry-over counts |
| `megaspeed_ticket` | `key` | the one-sentence answer, 8/10 segments with hours, PRs (merged/open, lines, rounds, first review), first-pass line, censoring |
| `megaspeed_people` | `days?` | per person: queue hours owed, open PRs, median first review — **bots filtered** |
| `megaspeed_reviews` | `days?` | review rounds distribution, PR size vs the cap, first-review median/p85, no-fit share |
| `megaspeed_worklog` | `days?` | logged vs active, the gap, per-person |
| `megaspeed_raw` | `path` | **GET only**, `/api/…` allowlist, 64 KB cap, labelled "raw, not a digest" |

Every digest carries `as_of`, `tenant`, `window`, `n` where a number needs it
(UI-7), and the hours mode. No titles (see the limitation below).

## Security and the invariants

- Bind to `127.0.0.1:8766` only; the MCP server never reads the DuckDB.
- **GET only**; no `/api/eval`, `/api/screenshot`, annotations, ingest,
  recategorize, or any write. `megaspeed_raw` is an explicit allowlist, not a proxy.
- No SQL, no LLM calls, no store access. The pseudonymisation contract is
  inherited from the API (keys, pseudonyms, closed labels only).
- A digest is a **projection**, so the MCP server cannot leak what the API would
  not: no comment text, no diffs, no titles.

## The honest limitation: no titles

The store has no titles by design (prd/02), and the browser's title cache belongs
to the operator's origin — a stdio MCP server cannot read it. So every tool answer
is **key-shaped**: an agent can say "DEMO-347 has waited 14 days for a review" but
not "…for the parser fix". Two ways out, both deliberate:

1. accept it — the agent reasons about health, queues and flow, and the human
   maps the key; or
2. a *manual* context file the agent may read (`--titles <csv>` produced by the
   Titles panel's export), outside the API and never uploaded. Still no transit
   through megaspeed.

## Phases

| phase | what | effort |
|---|---|---|
| 0 (today) | a `megaspeed` skill: the endpoint map, the digest recipe for the four questions, the "do not fetch `/api/insights` raw" rule | ~1 h, no code |
| 1 | `/api/digest/*` in megaspeed + pytest per digest (≤ 4 KB, `n`/window/as_of) | ~1 day |
| 2 | stdio MCP server (stdlib JSON-RPC, ~250 lines) proxying the digests; `opencode mcp add megaspeed --global -- python3 …`; a JSON-RPC fixture test | ~1 day |
| 3 (optional) | V2 plugin namespace `megaspeed` (`bun add @opencode/plugin@2.4.x`, `codemode: true`) — same digest client, no child process | ~half a day |
| 4 (optional) | an automation: `cron 0 9 * * 1` → `megaspeed_overview` → ntfy topic (the same `ntfy.locals.tf/megaspeed`) | ~1 h |

Verification gates: each digest ≤ its size budget on the live store; the MCP
server's `tools/list` matches the table; a raw call to a non-allowlisted path is
refused with a reason; the weekly automation posts a digest whose numbers match
the dashboard.

## Open questions

1. **Cross-client?** If yes, MCP is the only answer; if OpenCode-only, C is nicer.
2. **Digests as product API?** Adding `/api/digest/*` grows the public surface. It
   is read-only and testable, but it is a contract to keep.
3. **Titles**: accept key-shaped answers, or a manual context file?
4. **Who runs the MCP server?** stdio per session (simplest) or one shared HTTP
   MCP process on the box (reusable, but another listener).
