# 99 — The tool contract: addressable objects, strict inputs

Status: **design, not implemented.** Follows prd/95 (the tool catalogue) and
prd/96 (the query layer). This PRD is about the *handshake*, not about adding
more answers.

## Problem

The catalogue answers well but cannot be *driven* reliably by a model that has
only the question, not the schema.

Observed on a real question — "how did sprints 352 and 353 go?":

1. `sprint` takes a Jira sprint **id** (`18568`). Nobody has that number. The
   tool's own description says an `S353` label **is rejected by the server**, so
   the only way in is a prior `describe what=values name=sprint` and a scan of a
   paged list.
2. The call `sprint({sprint: 17988})` — a plausible field name — was accepted
   and returned the **active** sprint, `ok: true`, twice. The parameter does not
   exist; the tool silently ignored it and took its default. A model reads that
   as an answer.
3. The same class of error exists on the query side but is caught there:
   `aggs: ["median"]` returned `ok:false`, `code:"unknown_aggregate"`,
   `path:"metrics[0].aggs[0]"`, `valid:[...]`. Two tools, two standards for the
   same failure mode.

The generalisation: **an argument that is not understood must never be
discarded, and an object must be reachable by the name a human uses.** Both are
contract properties, not per-tool patches.

## Principles

- **P1 — The default is not a fallback for an error.** Omitted input may take a
  documented default. Unrecognised input is an error, always, with the valid
  keys.
- **P2 — Every object publishes its addresses.** The catalogue, not the prompt,
  is where "what can I call this thing" lives: `id`, `label`, `number`, and an
  optional alias set per family.
- **P3 — Resolution is server-side.** The plugin projects; it does not
  re-implement identity (prd/96 §"P1 is a projection of P2"). A label→id map in
  the plugin would drift from the store.
- **P4 — Corrections are visible.** When input is accepted under another form
  (an alias, a label), the response echoes the canonical value so the caller
  learns the vocabulary from success instead of from failure.
- **P5 — Errors are actionable.** `{ok:false, code, path, valid, hint}`; the
  same envelope on every tool, digest or query.

## Decisions

### 1. Strict argument validation at the tool boundary

Every tool validates `input` against its declared schema *before* building a
request:

| condition | result |
|---|---|
| unknown key | `400 unknown_field`, `path: "<key>"`, `valid: [<declared keys>]` |
| wrong type / pattern | `400 invalid_value`, `path`, `valid` |
| value that names nothing | `404 unaddressable`, `path`, `hint` with the family's address forms |
| omitted | the documented default, and the payload names it (already true: `answer` says which sprint) |

The implementation may reuse prd/96's validator rather than invent a second
one; what matters is that the *catalogue definitions* carry the schema the
validator enforces, so there is one source of truth.

### 2. An address contract per object family

The catalogue gains an `addresses` block per family, and every tool that takes
one object of that family accepts all of its forms.

```json
{"family": "sprint",
 "forms": [
   {"form": "id",     "pattern": "^[0-9]+$",           "example": "18568"},
   {"form": "label",  "pattern": "^[Ss][0-9]+$",       "example": "S353"},
   {"form": "number", "pattern": "^[0-9]{1,4}$",       "example": "353"},
   {"form": "state",  "values": ["active", "next", "previous"]}
 ]}
```

Rules:

- **label** and **number** resolve against the store's sprint table (the label
  is the display name the team uses; the number is its parsed sprint number).
- **state words** are relative addresses (`active`, `next`, `previous`,
  `latest`), resolved against the sprint clock at `as_of`, never against "the
  newest row".
- An ambiguous address (two sprints with the same number on different boards)
  fails with `409 ambiguous` and the candidate list — never picks one.
- The response echoes `resolved: {"id": …, "label": …, "form": "<what was used>"}`.

The same contract applies to `epic`/`ticket` (key is already human), `pr`
(repo + number), and any future family; the pattern is the point, not sprint.

### 3. Aliases with a canonical echo

Small vocabularies are traps: `median` is not `p50`, `avg` is not `mean`.
Accept documented aliases, execute, and echo the canonical form:

```json
{"ok": true, "accepted_aliases": {"metrics[0].aggs[0]": {"from": "median", "to": "p50"}}}
```

An alias that would change the answer (e.g. `mean` → `p50`) is **not** an alias
and must fail.

### 4. The catalogue is the documentation

- Every tool response to a bad call names the family's valid forms, so a single
  failure teaches the whole vocabulary.
- `describe` gains `what=addresses` (all families) and accepts a family name.
- The tool descriptions in the plugin must stay short: the *schema* carries the
  detail, because the model sees the signature, not the prose.

## Not in scope

- No fuzzy or natural-language matching ("last sprint-ish").
- No cross-family search ("find the thing about retries").
- No renaming of existing tools.
- No change to what any answer *means*; this PRD only governs how a caller
  reaches it and how a bad call behaves.

## Acceptance

| test | expectation |
|---|---|
| `sprint("S352")`, `sprint("352")`, `sprint({id:"17988"})` | same object, same `resolved.label` |
| `sprint({sprint: "17988"})` | `ok:false`, `code:"unknown_field"`, `path:"sprint"`, `valid:["id"]` |
| `sprint({id:"S999"})` | `404 unaddressable`, hint lists the forms |
| `describe what=addresses` | one entry per family, patterns and examples |
| `query` with `median` | succeeds, `accepted_aliases` names `p50` |
| every tool, bad key | the same error envelope; no tool silently defaults |
| regression | the 24-question benchmark (prd/95) still passes unchanged |

## Open questions

- Should `state:"next"` mean "the next sprint by start date" or "the sprint the
  board has not started"? Recommend start date, and say so in the catalog.
- Do we deprecate raw ids in the tool descriptions once labels work? Yes, but
  keep accepting them; ids are what scripts use.
