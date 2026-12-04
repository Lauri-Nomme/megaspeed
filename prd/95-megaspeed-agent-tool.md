# 95 — megaspeed as a tool namespace: the catalogue, benchmarked against questions

Status: **shipped 2026-12-04 (v0.41.0 API + titles export, v0.42.0 plugin,
v0.43.0 the QA correctness pass, v0.43.1 the round-2 QA).** Ten digest routes measured at 1.4–2.8 KB
against the 4 KB budget; the plugin namespace registers eleven tools verified
through the real OpenCode 2.4.3 loader and the 24-question bench (24/24 + raw,
largest 2,820 B). Decision: an
**OpenCode V2 plugin** namespace (`tools.megaspeed.*`), not an MCP server and not
a skill. `/api/digest/*` stays **internal**; `raw` is **kept** (64 KB, GET
allowlist); titles come from a **user-supplied `titles_csv`** that the web UI can
export (§ Decisions).

## Why the plugin

- Code mode **can** `fetch` loopback (verified: `/api/health` 200 from `execute`), so
  a plugin tool needs no new transport, no child process, and no MCP hop.
- A V2 plugin registers tools with `ctx.tool.transform(editor => …)`:
  `editor.namespace({name: 'megaspeed'})` plus `add({ name, description, input,
  options: { namespace: 'megaspeed', codemode: true }, execute })` — exactly the
  `tools.megaspeed.*` surface the model should see.
- It ships with the repo (`deploy/opencode-plugin/`), is testable in this repo
  (schemas + a live benchmark), and needs no protocol layer to maintain.

Requirement to verify first (**30-minute spike**): `@opencode/plugin@2.4.x` is not
installed here (`@opencode-ai/plugin@1.3.15` is, and it has the older
`tool({args, execute})` shape). The spike installs `@opencode/plugin`, registers a
`megaspeed_probe` tool, and confirms it appears in `search()`/`tools.megaspeed`.
If the V2 namespace API is unavailable in 2.4.3, the fallback is the V1-style
`tool({...})` export with `codemode: false` (direct-call only) — worse, but still
better than the status quo.

## The benchmark: 24 real questions

Written as the lead of a team would ask them, not as endpoints. Each row states
what a **good** answer contains, and what the current API can do today.

Legend — **Y** answerable now, **P** partial, **N** cannot (data or composition).

### Project health (the weekly loop)

| # | question | a good answer | tool | now |
|---|---|---|---|---|
| Q1 | "How is the project doing — what's the constraint?" | one named constraint, removable hours (live + tail), the population, the top 3 levers with `n` | `overview` | P — `/api/verdict` 33 KB + `/api/insights` 1.1 MB |
| Q2 | "If I do one thing this week, what?" | the top lever, its hours, its cohort, what it does **not** fix | `overview` | P |
| Q3 | "What's our cycle time, and where's the tail?" | median/p85, the tail count, the tail's segment | `flow` | P — `/api/insights` only |
| Q4 | "Is flow efficiency improving?" | the metric, the delta vs 4 weeks/quarter, n per bucket, the caveat | `flow` | P — `/api/trend` 13 KB, no delta |
| Q5 | "How much time is lost to review vs work?" | the waiting decomposition, shares, efficiency per segment | `flow` | N — composition only inside `/api/insights` |
| Q6 | "What changed this week?" | cycle, P85, review rounds, WIP, the biggest mover, and what is noise | `flow` | N — no delta endpoint |

### Epic (the unit a DM manages)

| # | question | a good answer | tool | now |
|---|---|---|---|---|
| Q7 | "How is epic DEMO-12345 doing?" | stories/points done vs total, elapsed, target window, the at-risk count | `epic` | Y — `/api/epic/{key}` ~11 KB |
| Q8 | "What's stuck in it right now, and who owns it?" | top 5 open stories: segment, age, owner, why | `epic` | P — payload has it, 11 KB, no ranking in the answer |
| Q9 | "Where did its time go?" | segment aggregate with `n`, the overlap caveat, the two-bar view | `epic` | P |
| Q10 | "Which epic should I look at first?" | the portfolio ranked by open points × oldest wait, with the trouble sentence | `epics` | Y — `/api/epics` 14 KB |
| Q11 | "Which epics are unplannable (no target)?" | the count and the list, and why the field is absent | `hygiene` | N — target ingest pending |
| Q12 | "What does this epic depend on, and what depends on it?" | blocks / blocked-by edges with the other key and state | `epic` | N — dependency ingest pending |

### Sprint (commitment)

| # | question | a good answer | tool | now |
|---|---|---|---|---|
| Q13 | "How is sprint S353 going — will it land?" | clock, committed/adopted, done, at-risk, forecast **or its refusal** | `sprint` | P — `/api/sprint` 191 KB |
| Q14 | "Was it planned, or did scope creep?" | adopted count + points, the adoption dates, the states | `sprint` | P |
| Q15 | "Who's overloaded in this sprint?" | per owner: open stories, points, the segments they wait in | `sprint` / `people` | P |
| Q16 | "What carried in, and what will carry out?" | counts, the first sprint for each carry-in, the stuck segment for each carry-out | `sprint` | P |

### People and reviews

| # | question | a good answer | tool | now |
|---|---|---|---|---|
| Q17 | "Who owes reviews now, and how old are they?" | per person: PRs, oldest wait, median wait — **bots excluded** | `people` | P — `/api/queues` 22 KB |
| Q18 | "Who is carrying the most WIP?" | per person: open PRs, stories in flight, the queue they sit in | `people` | P — `/api/aging` 66 KB |
| Q19 | "Is our review process healthy?" | rounds distribution, PR size vs the cap, first-review median/p85 | `reviews` | P — spread across `/api/insights` |
| Q20 | "How fast is the first human review, honestly?" | the median/p85 **by the prd/81 definition**, bots and admin notes excluded, `n` | `reviews` | P — metric exists, needs a digest |
| Q21 | "Which PRs are too big, and what do they cost?" | the oversize list, their rounds, the estimated hours | `reviews` | P |
| Q22 | "Is anyone's logging trustworthy?" | logged vs active per person, the gap, the population | `worklog` | P — `/api/insights` `worklog_cross_check` |

### Tickets and hygiene

| # | question | a good answer | tool | now |
|---|---|---|---|---|
| Q23 | "Why is DEMO-347 late?" | the one-sentence answer, the 8/10 segments, the PRs, censoring | `ticket` | Y — `/api/ticket/{key}` 11 KB, answer included |
| Q24 | "What's inconsistent in the data?" | merged-but-open stories, closed-without-merged, no-PR stories, missing boundaries, mislabelled admin/no-fit counts | `hygiene` | N — pieces exist, no composition |

**Scorecard:** 2 answered, 14 partial, 8 impossible today. The impossible ones are
three data gaps (titles, targets, dependencies) and five composition gaps (no
digest that puts existing numbers into one answer).

## The tool catalogue

Eleven tools, one shape, four-kilobyte budget each. Few and opinionated: a model
should not have to know which of 30 endpoints holds a number.

### The envelope (every tool returns this)

```json
{ "ok": true, "as_of": "2026-12-04T…Z", "tenant": "demo-tlla",
  "window": {"days": 28, "label": "4 weeks"}, "hours_mode": "business",
  "answer": "one sentence, the same one the dashboard would say",
  "kpis": [{"label": "cycle median", "value": 3.1, "unit": "d", "n": 2393}],
  "rows": [{"key": "DEMO-347", "segment": "review", "age_h": 112, "owner": "AbCd"}],
  "caveats": ["bots excluded", "story hours overlap"],
  "gaps": [{"field": "target_end", "why": "not ingested yet"}] }
```

Rules: `answer` never contains a number absent from `kpis`/`rows`; a percentage
carries `n`; a duration carries `hours_mode`; `gaps` is explicit, so the model
knows what it cannot know; rows are top-N with a `total` beside them.

### The tools

| tool | args | answers |
|---|---|---|
| `overview` | `days?` | Q1, Q2 |
| `flow` | `days?` | Q3, Q4, Q5, Q6 |
| `epic` | `key`, `top?` | Q7, Q8, Q9, Q12 |
| `epics` | `days?` | Q10, Q11 |
| `sprint` | `id?`, `top?` | Q13, Q14, Q16 |
| `ticket` | `key` | Q23 |
| `people` | `days?` | Q15, Q17, Q18 |
| `reviews` | `days?` | Q19, Q20, Q21 |
| `worklog` | `days?` | Q22 |
| `hygiene` | `days?` | Q11, Q24 |
| `raw` | `path` | escape hatch: GET, `/api/…` allowlist, 64 KB cap, labelled raw |

`ticket` is the only tool where the entity is required; the others default to
"everything in the window", because that is how the questions are asked.

### Deliberately absent

- **No `search`** until titles exist: without them a search can only match keys,
  and a key-shaped search is `ticket` by another name.
- **No `sql`/`query`**: the pseudonymisation contract and the UI's own metrics are
  the boundary; an open query tool would let an agent invent numbers.
- **No write tools.** The plugin is read-only over a read-only API.

## What follows for the API: `/api/digest/*`

The catalogue is the spec for the API layer. The plugin is a thin proxy; the
digests live in megaspeed, are composed from the bundle it already caches, and are
tested with pytest. Ten read-only routes (each ≤ 4 KB, `?days=` where a window
applies):

| route | composes | new work |
|---|---|---|
| `/api/digest/overview` | verdict + levers + cycle + yield | trim `/api/verdict`, drop the 1.1 MB bundle |
| `/api/digest/flow` | cycle, flow efficiency, waiting decomposition, trend delta | **new**: a delta vs the previous window |
| `/api/digest/epic/{key}` | epic payload, ranked at-risk, gaps | trim + rank + sum |
| `/api/digest/epics` | portfolio rows | trim |
| `/api/digest/sprint/{id}` | sprint head, at-risk top N, refusal, carry | trim (191 KB → 4 KB) |
| `/api/digest/ticket/{key}` | one answer + segments + PRs | trim |
| `/api/digest/people` | queues + aging | join, bots out |
| `/api/digest/reviews` | rounds, size, first review, labels | join from insights |
| `/api/digest/worklog` | cross-check | trim |
| `/api/digest/hygiene` | merged-open, closed-unmerged, no-PR, missing boundaries, label counts | **new composition** |

Two guards: a digest **must not** be a generic projection of a payload (that is
`raw`); and every digest's numbers must come from the same functions the
dashboard uses, so a tool answer and a screen cannot disagree — the failure mode
this repo spent a week fixing.

### The data gaps the benchmark names

| gap | blocks | fix |
|---|---|---|
| **titles** | "what is this about?", any name search | browser-only by design; the plugin may take `titles_csv` as a **user-supplied option**, never the API |
| **target window** | plan vs actual, "unplannable" epics | prd/86, pending the Jira re-scrape |
| **dependencies** | Q12, critical path | prd/87, pending the Jira re-scrape |
| **assignee/owner split** | "who owns it" when unassigned | prd/86, pending the Jira re-scrape |
| **sprint goal** | "was this sprint's goal met?" | closed vocabulary only; not planned |
| **team/squad dimension** | "how are the squads doing?" | the team scope exists for Jira import; not in the API yet |

Until the three ingest items land, every tool returns them in `gaps` rather than
inventing an owner, a target, or a dependency — the same rule the pages follow.

## The plugin, concretely

```
deploy/opencode-plugin/
  package.json            name opencode-megaspeed, deps @opencode/plugin ^2.4
  index.js                Plugin.define({ id: 'megaspeed', setup })
  tools.js                the 11 definitions (pure: name, description, schema, fn)
  tools.test.mjs          schema shape, budget, one fixture per tool
```

- `setup(ctx)` registers one namespace and eleven tools with
  `options: { namespace: 'megaspeed', codemode: true }`.
- Every tool calls `http://127.0.0.1:8766/api/digest/…` with a 5 s timeout, a
  **4 KB response cap** (truncate rows, never numbers), and `context.signal`.
- A tool **never throws**: a non-200 or a timeout returns `{ok: false, error,
  hint}` so the model can say "the store is unreachable" instead of failing the
  turn.
- No caching in the plugin: the API already caches per store version.
- Load with an absolute path in `~/.config/opencode/opencode.json` (`plugins`),
  `bun install` inside the plugin dir; the repo holds the source, the install is
  a deploy step (outside the repo, like the env file).

## Acceptance — the benchmark is the test

1. **Question suite**: a runner (`deploy/opencode-plugin/bench.mjs`) executes all
   24 questions against the live store, records each digest's bytes, and asserts
   the envelope fields. Pass: every question ≤ 4 KB and no `answer` without its
   numbers.
2. **Coverage**: ≥ 20 of 24 questions answered with a populated `answer` and at
   least one `kpi`; the rest may be answered with an explicit `gaps` entry (the
   three data gaps), never a fabricated value.
3. **Agreement**: for the five questions that also exist as screens (Q1, Q7, Q13,
   Q17, Q23), the digest's numbers equal the page's, field by field.
4. **Safety**: `raw` refuses anything outside the GET allowlist; no digest calls
   an LLM, reads DuckDB, or returns text (titles included).
5. **Schemas**: each tool's `input` is a closed JSON schema; the plugin test
   asserts no tool accepts free text beyond a key/window/path.

## Phases

| phase | what | effort |
|---|---|---|
| 0 | spike: `@opencode/plugin` install + a probe tool in `search()` | 30 min |
| 1 | `/api/digest/*` for the nine tools + 24-question pytest bench | ~2 days |
| 2 | plugin: 11 tools over the digests + schema tests | ~1 day |
| 3 | the question suite as a scored bench in CI (sizes + coverage + agreement) | ~½ day |
| 4 | optional: the data gaps after the Jira re-scrape (targets, deps, owner) promote three Ns to Y | with ingest |

## Decisions (2026-12-04)

1. **Titles: `titles_csv`.** The plugin takes a `titles_csv` **option** — a path to
   a file the operator produced, read from disk, never through the API. The web UI
   gains a **Download titles CSV** action in the Titles panel (§ The export), so
   producing it is one click. Tools attach `title` (and `issuetype`) to every row
   they already return, and label them `source: "user-file"` so nothing pretends
   the store holds them.
2. **`/api/digest/*` is internal.** Unversioned, may change, not advertised; the
   plugin is its only consumer for now.
3. **`raw` stays**, capped at 64 KB, GET-only, allowlisted, and the result is
   labelled `raw: true` so the model knows it is not a digest.
4. The plugin is repo-scoped by path, like every OpenCode plugin.

### The titles file

- **Columns** (the same allowlist the resolver fetches, prd/80):
  `key,summary,issuetype` — header row, RFC 4180 quoting, UTF-8, no BOM
  (Excel opens it regardless; the parser strips a BOM if present).
- **Filename**: `megaspeed-titles-<tenant>-<YYYYMMDD>.csv`.
- **Generated** from the browser's IndexedDB cache by the Titles panel; the
  button is disabled with a count when the cache is empty ("no titles to export").
- **Parsed** once at plugin setup and again when the file's mtime changes; a
  malformed line is skipped and counted, never a partial map. Keys are normalised
  (`ticketKey`), so `DEMO-1`, `STORY:DEMO-1` and lowercase all resolve.
- **Never written** by the plugin, never read from the network, never sent to the
  API; the file is the operator's, in the operator's directory.
- Missing file ⇒ tools simply omit titles and add a `gaps` entry
  (`titles_csv not configured`); a stale file is used as-is and its mtime is
  reported in `caveats` (`titles file 3 days old`).

### The export (web UI)

In the Titles panel, beside the coverage line: **Download titles CSV**.
`exportTitlesCsv(rows, {tenant, now})` is a pure function in `app/titles.js`
(RFC 4180 quoting, header, sort by key), the panel wires it to a `Blob` +
`<a download>`, and a node test pins the quoting (commas, quotes, newlines) and
the header. The harness verifies a real download event and that the file has one
row per cached title. No request, no server involvement.

### Shipped in v0.41.0

- `/api/digest/*`: all ten routes, live-measured 1,402–2,433 B (largest `/flow`,
  then `/hygiene` 2,386 B), agreement field-by-field with `/api/verdict`,
  `/api/insights`, `/api/epic`, `/api/sprint`, `/api/ticket`, `/api/delivery`,
  `/api/queues`, `/api/aging`. `MIN_DELTA_N = 5` merged PRs for `/flow`'s
  previous-window delta; `/sprint` reports the forecast's refusal in `gaps`.
- Titles panel: **Download titles CSV**, pure `exportTitlesCsv`, RFC 4180 quoting
  and the header pinned by node tests; no request on click (harness-verified).
- Every digest carries `gaps` for `titles`, `target_end`, `links`, `assignee`
  (and `forecast` where the model refuses) on the current store.

### Shipped in v0.42.0 — the plugin

- `deploy/opencode-plugin`: `@opencode/plugin@2.4.4` promise API, `Plugin.define`
  → `ctx.tool.transform`, `editor.namespace({name: 'megaspeed'})`, eleven tools,
  `codemode: true`, closed JSON-Schema inputs.
- Activation: one `plugins` entry in `~/.config/opencode/opencode.json`; the real
  loader logs `loading plugin … megaspeed` with no error and the tools appear in
  `search()` / `tools.megaspeed.*`.
- `bench.mjs` (the 24 questions): 24/24 answered, largest 2,421 B, 0 over budget;
  `raw` refuses writes/eval/screenshot/simulate and caps at 64 KB; failures are
  `{ok:false, error, hint}` rather than exceptions.
- Titles: `titles_csv` read from disk, mtime re-read, `title_source: "user-file"`,
  missing file reported in `gaps`; the store stays title-free.
- **v0.43.0 — the QA pass (`docs/qa-tools.md`).** Three blockers (flow delta from
  a null window, open ticket "took N h to done", 71 "open" epics) and every major
  are fixed: verdict availability, window wording, stuck-row populations, people
  debtors vs active and the unassigned wait, store-wide hygiene with a real label
  partition, rounds p90, sprint identity, Δ efficiency, API error bodies, the
  tenant boundary, and a bench that calls `ticket` with a Done ticket and a
  semantic pass rule. Correction to the benchmark: **Q20's tail is p90, not p85**
  (the payload has no p85) and **Q22's worklog rows are per story, not per
  person**; both are stated as such in the tool descriptions.
- **v0.43.1 — round 2 (`docs/qa-tools-round2.md`).** `flow` defaults to 28 days
  so Q4/Q6 have a previous window and the answer names efficiency movement; the
  all-time lever sentence separates evidence-cohort hours from at-stake pool
  hours; `reviews` rounds `n` follows its merged basis; wrong entity kinds get a
  400 redirect and the story→epic sentence exists; a window with no first review
  answers instead of 503; the plugin timeout is 15 s (cold wide windows) and the
  entity key arguments are distinct.

### Open

- **One shared plugin for all projects?** Repo-scoped by path; a multi-repo user
  loads it per project, which is how OpenCode already works.
- **Digest stability**: since the family is internal, changing it is allowed; the
  bench (24 questions) is the regression test that keeps the plugin honest.
