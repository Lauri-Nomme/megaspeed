# 102 — The person axis: two directions, two clocks, one population

Status: **implemented (v0.51.0), post-review and re-review.** `docs/review-102.md` (`07a1ebe`,
`011ab32`) killed revision 1's `turn_h` (it was the bug renamed) and revision 2's
two new blockers: `turn_h` has no source on a `waits` row, and a person brief that
re-derives the team's candidates can tell the same PR two opposite things. Both
are fixed below. Read-only review; nothing implemented.

## The question that broke the tools

A lead asked for two names: *"what's blocked on LaNo atm? what about MaRa?"*

Four calls, one of them `raw`, and the negative was not trustworthy:

1. `people` — review debt per person. **MaRa was not in it at all.** Absence in a
   debt list is not "no debt", and there is no row saying so.
2. `what_next` — the team's ranked blockers. The brief emits one candidate per
   kind, so a person's absence means "not the best instance", not "not blocked".
3. `raw /api/delivery` — the only rows that say who holds a PR now. No person
   filter; its `scope_note` (holder, not author) is invisible in the raw body.
4. `raw /api/blocking?level=person` — 28-day aggregate hours, no direction in the
   payload, not about "now".

And the number that misled: `people` reported `oldest_h: 0` for a person whose
most important PR had been open 40 hours. That is `waiting_hours`: hours since
the **last handover**, not since the reviewer was asked. Adding a reviewer resets
it for everyone.

## Principles

- **P1 — Two directions, both always present.** `owes` (the person holds the
  ball) and `waits` (someone else does). One side may be empty; it is never
  omitted.
- **P2 — Absence is stated, not inferred.** Every count carries `n` and the
  population; a capped list says `rows_total`; an unknown person is an error, an
  idle person is a zero.
- **P3 — One clock per name, and the clock must be the person's.**
  - `turn_h` — the person's **open charge**: business hours since *the current
    charge opened* — enlistment as a reviewer, or the gate opening for a sentinel
    (prd/40). Continuous across handovers; stops on removal and restarts on
    re-add. `asked_since` is that instant. **`owes` rows only.**
  - `blocked_by_h` — on a `waits` row, the longest pending reviewer's `turn_h`.
    Named differently because it is somebody else's clock.
  - `phase_h` — business hours in the item's **current phase**, walked through
    the *derived* phase (one `phase_of(interval, last_measured)` shared by
    `phase_now`, the point row and the walk — raw intervals end in `unobserved`,
    so a raw comparison would stop at the first step).
  - `open_h` — since the item was created. Not `age_hours`: that name already
    means "since open" on `/api/delivery` and "cumulative review-ball hours" on
    `/api/aging`, and this PRD will not add a third meaning.
- **P4 — Filter before rank, and say what was filtered.**
- **P5 — Direction is data; aggregates say their window and are not current.**
- **P6 — A flag must discriminate; a taxonomy must not be duplicated.**

## Decisions

### 1. The primitive is a direction on the holder point, plus a person digest

`query` point `holder` already returns one row per PR with `holders`, `pending`,
`approved`, `phase`, `waiting_since`, `has_reviewer` — that is `owes`, minus a
direction. Add:

- `direction: owes|waits`, **defaulting to `owes`** so today's rows are unchanged,
  with a `document_version` bump (this is the catalog change the PRD names — not
  a digest rename; digests carry no version).
  - `owes`: the person ∈ `holders`.
  - `waits`: the person is the author/assignee and not in `holders`, or the item
    is in a service court.
- The open-charge join (`turn_h`, `asked_since`, `charged`), and the phase run.
- `person` + `direction` as **filters** on `delivery`; `people` unchanged.

The one-call answer is a **digest**: `GET /api/digest/person/{pseudonym}`, tool
`person`, matching `/api/digest/ticket/{key}` and `/api/digest/sprint/{id}` —
4 KB, prose answer, `caveats`/`gaps`, families listed at **`/api/digest/people`**
unchanged. Not a page-style `/api/person/{pseudonym}`.

**One flat `rows` list**, `direction` on every row, and a `row_type` with a typed
field allowlist (the `POINT_FIELDS` pattern), because the families do not share a
shape:

| `row_type` | direction | fields that may appear |
|---|---|---|
| `review_owed` | owes | `turn_h`, `asked_since`, `charged`, `reviewers_pending/total`, `author_owed`, `kind`, `action` |
| `author_waiting` | waits | `blocked_by_h`, `blocked_on[]`, `phase_h`, `kind`, `action` |
| `service_wait` | waits | `phase_h`, `court: ready\|ci`, `kind: null`, `action: null` |

Every row carries `open_h` and `phase_h`; `turn_h` is `owes` only and a `waits`
row that shows it is a bug. `kind` and `action` are the **team brief's own
diagnosis** for that PR (`what_next(people)` in §2), never re-derived here:
a duplicate stays `duplicate_ticket` and an un-reviewed PR stays `no_reviewer`.
`author_owed` marks the author's own debt (the only case it can be true: a
pending reviewer cannot be the author, so "self-review" is not a family). `phase` names the phase (`state` is the PR's
lifecycle state and stays that); per-direction counts are `kpis`.

```json
{"ok": true, "as_of": "...", "person": "AaAa", "person_kind": "human",
 "scope": {"kind": "person", "population": "open PRs", "of": 20},
 "kpis": [{"label": "owes","value": 2,"unit":"PRs","n": 2,"of": 20},
          {"label": "waits","value": 5,"unit":"PRs","n": 5,"of": 6},
          {"label": "oldest item","value": 136,"unit":"h","n": 7}],
 "rows": [{"row_type": "review_owed", "direction": "owes",
           "pr": "demo/widget#11167", "role": "reviewer", "phase": "review",
           "turn_h": 40.0, "asked_since": "...", "charged": true,
           "phase_h": 20.0, "open_h": 40.0, "kind": "blocked_review",
           "reviewers_pending": 5, "reviewers_total": 5}]}
```

The example's clocks differ on purpose (asked at hour 20 of a 40 h PR). `of`
denominates **one** population per direction: 20 open PRs for `owes`, the person's
own open items for `waits`.

### 2. `what_next(people: [...])` **selects**, it does not re-derive

- `_blockers` keeps building the team's candidates from the **unfiltered** facts,
  with every instance per kind (it already counts them), and the duplicate/stacked
  groups intact.
- The person brief **selects** the instances whose `people`/`waiting` name the
  person, preserving the team's `kind`, role and action. A duplicate group below
  two members after selection must not silently become `blocked_review` — that
  was the contradiction: same PR, team says "hold until the duplicate is
  resolved", person says "review this PR".
- `instances_matched` is exactly the number of rows returned; `kinds_matched` the
  distinct kinds among them. The sentence is *"For AaAa: 2 blockers across 2
  kinds; also waiting on 5 PRs — see `person`."* Never "2 of the team's N".
- `scope: {kind: "person"|"team", people: [...], population: "open PRs", of}` —
  the same field names in both payloads, so a team payload is `kind: "team"` with
  the same population, not a different noun.
- One fact list, read once: `_blockers` gets it unfiltered, `_people`/`idle`
  unfiltered, the person brief selects from the candidates. The roster guarantee
  for every active person is untouched.

### 3. Zeros, caps, and the person value set

- `people` drops a person for two reasons — zero debt and the top-10 cap. Both
  become explicit: `rows_total`, `capped: true`.
- The **zero row lives on the `person` digest**, where a person is named by
  construction; `people` gains no `person` parameter in this PRD (if it ever
  does, the plugin schema and `digestPath` change with it).
- Person validation uses the existing value set plus `court.bots` and derived
  sentinels (`person_kind` needs no new state), returns `person_kind`, and
  reserves `404` for "not an actor in this store". The error reuses prd/99's
  address hint — the *forms*, not a pasted set.
- A gated sentinel that the delivery row names as pending has `charged: false`
  and a null `asked_since` until the gate opens (prd/40); an `owes` row is never
  emitted with a zero clock and no explanation.
- Mixed-case pseudonyms are data: nothing uppercases them.

### 4. The row families, and the gaps that are named

| family | answered by | if absent |
|---|---|---|
| review owed (pending reviewer) | `review_owed` | — |
| author waiting on review | `author_waiting`, `blocked_by_h`, `blocked_on[]` | — |
| service court (`ready`, `ci`) | `service_wait`, `court` | — |
| assignee-owned task with no PR | **only a count today** | ships as a named `gap` |
| the author's own debt | `review_owed` with `author_owed: true` | never silently dropped |
| bot / sentinel holders | `person_kind`, `charged` | counted, excluded from human debt |
| sprint scope | not a dimension | a named gap (prd/85 owns it) |

### 5. Flags and vocabulary

- `unobserved` stays; `unobserved_since` already ships and the renderer already
  discriminates. `stalled` is **new** (no movement), from `unobserved_since` over
  the segment's own median multiple with an absolute floor.
- `cause` refines `kind`, never a fourth label. A blocker carries
  `action_kind: structural|personal` so "5 assigned, 0 approved" can say "narrow
  the reviewer set" while the personal `next` the brief guarantees survives.
- `/api/blocking`: one payload sentence (`direction: waits_on`, `window`,
  `current: false`). The fields exist; this is documentation in data, not a schema
  change.

### 6. The plugin is part of the contract

- `person` needs its **own branch** in `digestPath` (there is no generic
  key-addressed branch) and must not be uppercased — pseudonyms are mixed case.
- If `people` ever gains a person filter, `lib/tools.js` and `lib/what_next.js`
  schemas change with it; `what_next`'s closed schema must accept `people` now.
- `describe what=addresses` gains the `person` family (prd/99 §2).

## Not in scope

- No change to the ball-court state machine, the episode definitions or the
  scoring function. Every number is a projection.
- No UI work.
- No sprint dimension for blockers.

## Acceptance

| test | expectation |
|---|---|
| reviewer asked 40 h ago, two handovers since | `turn_h ≈ 40` (episode), `phase_h`/`open_h` may differ |
| author waiting on reviewers | `author_waiting` row, `blocked_by_h` set, **no `turn_h` field** |
| five pending reviewers | `owes` on each with its own episode; the PR's clock is not copied |
| gated sentinel named pending | `owes`, `charged: false`, `asked_since: null` — and the row says why |
| `person("AaAa")` with no debt | `owes: 0` over a stated population |
| `person("Nobody")` | `404` with prd/99's address forms in the hint |
| `what_next(people: ["AaAa"])` on a duplicated PR | same `kind` as the team brief, never a contradicting action |
| `what_next(people: ["AaAa"])` | `instances_matched == len(rows)`, `kinds_matched` ≤ that |
| team `what_next()` | unchanged rows and meaning; roster untouched |
| holder point without `direction` | identical rows to today; `document_version` bumped |
| digest envelope | one `rows` list, `row_type` allowlist, route in `test_digests.ROUTES`, ≤ 4 KB |
| `unobserved` consumers | unchanged; `stalled` beside `stale` |
| blocking edges | `direction` + `window` + `current: false` in the payload |

## Order of work (narrowed by the re-review)

1. **The clock, and only it** — episode `turn_h`/`asked_since`/`charged`, the
   shared `phase_of`, `phase_h`, `open_h`; `people`'s aggregate now consumes the
   episode (`oldest_h` keeps its name, its values change) and its caveat
   "concurrent holders share the same wait" becomes false and must go. No new
   endpoint, no rename, no zero row. Fixes the reported bug on its own.
2. **Direction and scope** — `direction` on the holder point with the
   `document_version` bump, `person`/`direction` filters on `delivery`, the
   `person` digest + tool (own `digestPath` branch, mixed-case safe), and
   `what_next(people)` as **selection** over the team's candidates (N2).
3. **Vocabulary** — `stalled`, `action_kind`, `court`, the blocking-edge
   sentence, the assignee gap. Deferrable; it is the product decision, not the
   answer.

## Open questions

- Should `service_wait` rows carry a synthetic `blocked_on` (the queue) or only
  `court`? Recommend only `court`; one word for "nobody personally owes this".
- `stalled` threshold: segment median multiple with a floor (recommended), or a
  flat business-day number?
- A pair view ("what is blocked between AaAa and BbBb") is the edge list filtered
  by both endpoints — deferred until the primitive exists.
