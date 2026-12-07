# 102 — The person axis: one direction, one clock, one population

Status: **design revision 2, post-review.** `docs/review-102.md` (commit
`07a1ebe`) found two blocking errors in revision 1 — the proposed `turn_h` was
the very clock it criticised, and a person brief is not a slice of the team's
brief. Both are corrected below. Read-only review; nothing implemented.

## The question that broke the tools

A lead asked for two names: *"what's blocked on LaNo atm? what about MaRa?"*

Four calls, one of them `raw`, and the negative was not trustworthy:

1. `people` — review debt per person. **MaRa was not in it at all.** Absence in a
   debt list is not "no debt", and there is no row saying so.
2. `what_next` — the team's ranked blockers. The brief emits **at most one
   instance per kind**, so a person's absence means "not the best instance", not
   "not blocked".
3. `raw /api/delivery` — the only rows that say who holds a PR now. No person
   filter; its `scope_note` (holder, not author) is invisible unless you read the
   raw body.
4. `raw /api/blocking?level=person` — 28-day aggregate hours, no direction in the
   payload, not about "now".

And the number that misled: `people` reported `oldest_h: 0` for a person whose
most important PR had been open 40 hours. That is `waiting_hours`: hours since
the **last handover**, not since the reviewer was asked. Adding a reviewer
resets it for everyone.

## Revision 1's two errors (what the review killed)

- **`turn_h` = time since the current holder got the ball** is
  `delivery.waiting_hours` (`analysis/ballcourt.py:2547,2613-2615`) — the bug,
  renamed. All pending reviewers share one `Interval.start`, so the number is
  the PR's clock copied N times and it resets on any roster change.
- **"2 of the team's 11 blockers"** cannot exist: the brief has at most six
  kinds (`server/what_next.py:846`), and filtering its facts changes each kind's
  *winner*. A filtered slice is a different brief, not a subset.

## Principles

- **P1 — Two directions, both always present.** `owes` (the person holds the
  ball) and `waits` (someone else does). One side may be empty; it is never
  omitted.
- **P2 — Absence is stated, not inferred.** Every count carries `n` and the
  population; a list that is capped says `rows_total`; an unknown person is an
  error, an idle person is a zero.
- **P3 — One clock per name, and the clock must be the person's.**
  - `turn_h` — the person's **open episode**: business hours since *they* were
    first asked, continuous across handovers (`rules.py:1286-1340`;
    `query_facts.py:229-273`). `asked_since` is the episode's `run_start`.
  - `phase_h` — business hours since the item entered its **current phase**
    (walk the intervals back while `phase == phase_now`).
  - `open_h` — since the item was created. Not `age_hours`: that name already
    means "since open" on `/api/delivery` and "cumulative review-ball hours" on
    `/api/aging` (`analysis/aging.py:614-629`), and this PRD will not add a third.
- **P4 — Filter before rank, and say what was filtered.** A ranked, truncated
  list with a post-filter answers "none" for real debt.
- **P5 — Direction is data; aggregates say their window and that they are not
  current.**
- **P6 — A flag must discriminate; a taxonomy must not be duplicated.**

## Decisions

### 1. The primitive is a direction on the holder point, not a new object

`query` point `holder` already returns one row per PR with `holders`, `pending`,
`approved`, `phase`, `waiting_since`, `has_reviewer`
(`analysis/query_facts.py:1734-1741,1905-1933`) — that is `owes`, minus a
direction. The missing rows are the *other* side.

- Add `direction: owes|waits` to the holder point: person ∈ `holders` ⇒ `owes`;
  person is the author/assignee and not in `holders` ⇒ `waits`.
- Add the episode join (`turn_h`, `asked_since`) to the same rows.
- Keep `delivery` as it is; add `person` + `direction` as **filters** there.
- Do **not** add `/api/person/{pseudonym}` as a page-style route. If the one-call
  answer is wanted, it is a **digest**: `/api/digest/person/{pseudonym}`, tool
  `person`, matching `/api/digest/ticket/{key}` (`server/app.py:1529`) and
  `/api/digest/sprint/{id}` (`:1463`) — 4 KB, prose answer, `caveats`/`gaps`.

The single envelope has one flat `rows` list with `direction` on each row
(`server/digest.py:210-243` has one `rows`, and `_fit` trims only that list).
Per-direction counts are `kpis`. Every digest row carries `turn_h` **and**
`phase_h`; a conditional second shape is not allowed.

```json
{"ok": true, "as_of": "...", "person": "AaAa", "person_kind": "human",
 "scope": {"population": "open PRs", "of": 20},
 "kpis": [{"label": "owes","value": 2,"unit":"PRs","n": 2},
          {"label": "waits","value": 5,"unit":"PRs","n": 5},
          {"label": "oldest item","value": 136,"unit":"h","n": 7}],
 "rows": [{"pr": "demo/widget#11167", "direction": "owes", "role": "reviewer",
           "turn_h": 40.0, "asked_since": "...", "phase_h": 40.0, "open_h": 40.0,
           "state": "review", "kind": "blocked_review",
           "reviewers_pending": 5, "reviewers_total": 5}]}
```

### 2. `what_next(people: [...])` is a **person brief**, not a team slice

Adopt option (1) from the review: run the brief's fact selection over that
person's facts and report what was matched for them.

- Payload gains `scope: {people: [...], population: "open PRs", of: 20}`,
  `kinds_matched`, `instances_matched`, and `per_person`.
- The sentence says *"For AaAa: 2 blockers (1 of the 6 kinds); AaAa is also
  waiting on 5 PRs — see `person`."* It never says "2 of the team's 11".
- The **team** brief is unchanged and named so in both payloads
  (`scope: {people: [], population: "team"}`): two briefs, one tool, an explicit
  scope field. A person with no instance is `matched: 0` over a stated
  population — honest, not silent.
- Filtering must not narrow the `people[]`/`idle` roster the brief already
  guarantees for every active person (`what_next.py:38-42,673-705`); the person
  scope is a *view*, the roster stays.

### 3. Zeros, caps and the person value set

- `people` drops a person for two different reasons — zero debt
  (`digest.py:1737-1738`) and the top-10 cap (`:1742`). Both become explicit:
  `rows_total`, `capped: true`, and a zero row (`n: 0`) for a requested person.
- The person value set is built from authors, interval holders/authors and
  `story.actor` (`query_facts.py:2077-2094`), so a **story assignee** can be
  missing. Validate against that set **plus** known sentinels and bots, return
  `person_kind`, and reserve `404` for "not an actor in this store". Reuse the
  shipped address error (`digest.py:851-881`).
- Mixed-case pseudonyms are data: nothing may uppercase them (see §6).

### 4. The row families, and the gaps that are named

| family | answered by | if absent |
|---|---|---|
| review owed (pending reviewer) | holder point, `direction: owes` | — |
| author waiting on review/service | holder point, `direction: waits` | — |
| assignee-owned task with no PR | **only a count today** (`digest.py:1716-1723`) | ships as a named `gap`, not silence |
| self-review | excluded from personal actions (`what_next.py:176-181`) | row carries `self_review: true`, not dropped |
| bot / sentinel holders | in `waiting_on` (`ballcourt.py:2558-2596`), not in the value set | `person_kind: bot|sentinel`, excluded from human debt, counted |
| service courts (`ready`, `ci`) | `waits` with `blocked_on: []` and the phase as the cause | — |
| sprint scope | not a dimension (`what_next.py:44-46` ranks all open PRs) | a named gap; sprint filtering is prd/85's page |

### 5. Flags and vocabulary

- `unobserved` stays. `unobserved_since` already ships
  (`ballcourt.py:2684`) and the renderer already made the pill discriminate
  (prd/63 F16, `app/tables.js:223-226`). Do not replace the boolean.
- `stalled` is **new** (no movement), beside `stale` (old): derived from
  `unobserved_since` over a threshold that is the segment's own median multiple
  with an absolute floor (the `phase_benchmarks` pattern,
  `ballcourt.py:2737-2741`).
- `cause` does not become a fourth label. It **refines** the existing `kind`
  (`what_next.py:378` already encodes "pending ≥ 2, no approval"), and a blocker
  carries `action_kind: structural|personal` so "assigned to 5, none approved"
  can say "narrow the reviewer set" while still giving the person their personal
  `next` (which the brief guarantees, `what_next.py:211-220,616-665`).
- `/api/blocking`: one sentence in the payload (`direction: waits_on`,
  `window`, `current: false`), not a schema change — the fields already exist
  (`ballcourt.py:1308,1435-1477`).

### 6. The plugin is part of the contract

- `person` is a digest tool with a **pseudonym address**: the plugin must not
  uppercase it (`deploy/opencode-plugin/lib/client.js:54-59` uppercases
  key-addressed digests and would corrupt mixed-case pseudonyms).
- `what_next`'s closed tool schema must accept `people` (it rejects unknown args
  before the network, prd/99 P1), or the server-side filter is unreachable from
  the only caller that matters.
- `describe what=addresses` gains the `person` family (prd/99 §2).

## Not in scope

- No change to the ball-court state machine, the episode definitions or the
  scoring function. Every number is a projection of what ships.
- No UI work; `people`'s `oldest_h` rename follows prd/100's alias rule and a
  catalog/document version bump, not a silent rename.
- No sprint dimension for blockers; that is a page question (prd/85).

## Acceptance

| test | expectation |
|---|---|
| person asked 40 h ago, two handovers since | `turn_h ≈ 40` (episode), not `≈ 0` |
| five pending reviewers | `owes` on each; `turn_h` is each reviewer's own episode, not the PR's clock copied |
| `person("AaAa")` with no debt | `kpis` carry `owes: 0` over a stated population |
| `person("Nobody")` | `404 unaddressable` with the valid person values |
| story assignee with no PR, known to the store | answers, `person_kind`, and a `gap` for the missing rows |
| `what_next(people: ["AaAa"])` | `kinds_matched`/`instances_matched`; the sentence never says "of the team's N" |
| `what_next(people: ["MaRa"])` no instances | "none" over a stated population, roster unchanged |
| digest envelope | one `rows` list, `direction` per row, route in `test_digests.ROUTES`, ≤ 4 KB |
| `unobserved` consumers | unchanged; `stalled` added beside `stale` |
| bot/sentinel holder | counted, `person_kind`, not human debt |
| blocking edges | `direction` and `window` in the payload, `current: false` |
| regression | team `what_next()` unchanged in meaning and rows |

## Order of work (post-review)

The review's cut, not revision 1's:

1. **Clocks and zeros** — episode `turn_h`, `asked_since`, `phase_h`, `open_h`;
   `people`'s zero rows and cap disclosure. `ballcourt.py`, `digest.py`,
   `query_facts.py`; no new surface. This alone fixes the reported bug.
2. **Direction and scope** — `direction` on the holder point, `person`/`direction`
   filters on `delivery`, the `person` digest + tool (mixed-case safe, plugin
   schema), `what_next(people)` as the person brief, catalog/document bump.
3. **Vocabulary** — `stalled`, `action_kind`, the edge sentence, the assignee
   gap. Deferrable; it is the product decision, not the answer.

## Open questions

- `waits` for a service court: `blocked_on: []` plus the phase as the cause, or
  a separate `court` field? Recommend the phase, and one word for "nobody
  personally owes this".
- `stalled` threshold: segment median multiple with a floor (recommended), or a
  flat number of business days?
- A pair view ("what is blocked between AaAa and BbBb") is the edge list filtered
  by both endpoints — deferred until the primitive exists.
