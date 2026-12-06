# 98 — `what_next`, and the query enrichments it needs

Status: **implemented and QA-verified: Part A v0.48.0, Part B v0.49.0, v0.49.1 — ship with two edge caveats (string `blockers` coercion, fixture-only double count).**

Two deliverables, one PRD because the second depends on the first:

- **Part A — query-layer enrichments.** The ad-hoc layer can answer today's
  questions, but it makes the model join three entities by hand and guess at
  facts the pages already hold (ticket state, stale reason, who approved, whether
  anyone is even asked to review).
- **Part B — `what_next` digest.** A deterministic morning brief: team blockers
  (count parameterised, default 3) and a next action per person. This is the
  automation primitive; the query layer stays the escape hatch.

## Why both

The morning question was answered correctly, but at the cost of ~16 tool calls,
three errors and one unused historical graph. The useful data were eight open
PRs, eight review slots and seven ticket states. Most of the waste came from
facts that exist on the page payloads but not in the query entities, and from
recomposing the same narrative every morning.

The split follows prd/96's rule:

- **`what_next` is a digest** — ranking "what matters next" is analysis; it must
  be deterministic, small and cacheable.
- **The enrichments are query fields** — ticket state, approvals, stale reasons
  and duplicate-PR counts are slices, and should be available to *any* query, not
  just this digest.

Doing only the digest would hard-code today's question and leave the next
question just as expensive. Doing only the enrichments would leave the morning
post model-composed and non-deterministic. Both.

# Part A — query enrichments

## A1. PR rows and the holder point carry ticket context

Today:

- `rows entity:pr` has `author`, `tickets`, `waiting_on`, `stale` — but not
  **which ticket is Done**, not `stale_reasons`, not `approved`.
- `point entity:holder` has `pending`/`approved` names and phase — but not author,
  ticket state or stale reason.

The single best stale signal is *a Done ticket with an open PR*; finding it
required a second entity query per ticket.

**Design:** add to both the `pr` row and the `holder` point:

| field | type | meaning |
|---|---|---|
| `author` | string | PR author (already on rows; add to point) |
| `ticket_states` | `{key: state}` | state per ticket named by the PR, joined from STORY/TICKET objects |
| `primary_ticket_state` | string? | the page's primary ticket state, so a reader does not need the map |
| `stale_reasons` | string[] | the page's reasons, bounded (the query layer currently only has `stale`) |
| `has_reviewer` | boolean | at least one pending reviewer (`waiting_on`/`pending` non-empty) |
| `reviewers_pending` | integer | count, not just the array |
| `reviewers_approved` | integer | count |
| `approved` | string[] | approver pseudonyms (rows; point already has it) |

**Pros:** one PR row becomes self-sufficient for "is this stale, who owns it, is
anyone reviewing, is it approved"; the model stops joining by hand.

**Cons:** a wider row and a join per ticket; `ticket_states` is a map that can grow
with stacked PRs. Bounded: the PR's ticket list is already in the payload, and the
join is a dictionary lookup on the loaded Jira layer. Size checked under the
4 KB cap; if a PR has many tickets, the map lists the first N with a count.

**Rejected alternative:** a single `ticket_state` string (the primary ticket).
Cheaper, but silently hides the second ticket that is Done — precisely the case
that made `DEMO/widget#30` stale. The map is the honest form; the primary field is a
convenience.

## A2. A `ticket` entity row (duplicate detection)

`DEMO-1` had **two open PRs** (`DEMO/widget#21` approved five times, `DEMO/widget#91` with
three pending reviewers). That was the top team unblock and was only discoverable
by querying the story. `rows entity:story` has `prs`, but the word "ticket" is
what the question uses, and the story entity is a heavy projection.

**Design:** add `entity: ticket` (alias of the STORY/TICKET object, not a new
store concept) with:

`key, state, issue_type, points, epic, epic_state, sprint, created, age_hours,
prs[], open_prs, merged_open, has_pr, has_target, has_links`.

`open_prs` is the count of the PRs still open; `prs` is the full list. Then
`where: {open_prs: {range: {gte: 2}}}` finds duplicate-PR tickets in one query.

**Pros:** duplicate/stacked work becomes a first-class filter; no join in the
model; reuses the existing Jira projection.

**Cons:** another entity to document (and a near-alias of `story`). The alias is
deliberate: the morning language and the Jira object are "ticket", while "story"
is the page's planning vocabulary. Document both, same source, different default
fields.

**Rejected alternative:** an aggregate `open_prs` grouped by `ticket`. It can
count but cannot return the PR list/state in the same row, so the follow-up is
always another query. The row entity is the smaller total.

## A3. `has_reviewer` and zero-reviewer detection

`DEMO/widget#88`, `DEMO/widget#93`, `DEMO/widget#95` had **no reviewer**; the only signal was an empty
`holders`/`waiting_on` array. Empty arrays are easy to misread as "no data".

**Design:** `has_reviewer` boolean on `pr` rows and `holder` point, derived from
the pending set (not from `holders`, which can be empty for other reasons). A
filter `has_reviewer: {eq: false}` on open PRs finds invisible work.

**Pros:** one boolean, no ambiguity; composable with age (`age_hours >= 4`).
**Cons:** duplicates `reviewers_pending == 0`; accepted for legibility. The count
is still there for sorting.

## A4. `offset` for rows and point

Point WIP returns ≤ 25 people; a team of 30 cannot get the rest. `describe.values`
already has `offset`; rows/point do not.

**Design:** add `offset` (integer ≥ 0) to `rows` and `point`, echoed in the block
with `rows_total`/`next_offset`. Budget still trims after the page is chosen.

**Pros:** complete lists without raising `limit`; one convention with values.
**Cons:** a second paging concept for a page that is usually small. It only
matters on large teams; harmless otherwise.

## A5. Story row gains the current segment and waiting time

Rows `story` cannot say where a story is waiting; `segment_hours` is a metric, not
a row field. For "what should this person do next" on a story, that is the key
fact.

**Design:** add `segment` (current segment id), `segment_label`, `waiting_hours`
and `waiting_since` to `story` rows where the cycle can measure them; `null` with
a note when no boundary pair exists. Do **not** invent an owner: `assignee` is
null until the ingest split lands (data gap, not surface).

**Pros:** story-level next actions become possible without a metric call.
**Cons:** per-row cycle computation on a large list; cache per story (the story
object already memoises its cycle), and expose it only on `story` rows, not on
every aggregate.

## A6. Catalog completeness

- `describe.index.entities` must list `holder`, `wip`, and `ticket` (the first two
  are missing today).
- `describe entity ticket` returns the field list and notes the alias.
- `describe` limits state `limit` 25 and `offset`.

**Pros:** removes the known nit and prevents "unknown entity" guesses.
**Cons:** index grows; keep it ≤ 4 KB by listing names only.

## A7. Pros/cons: enrich fields vs a generic join

| option | pro | con |
|---|---|---|
| **flat enrichment (chosen)** | one row answers the question; predictable size; no model join | more fields; each must be maintained |
| generic `join` in the query document | arbitrary future joins | fan-out, double counting, a new language; exactly what prd/96 rejects |
| raw page payloads | no new fields | 17–190 KB, model post-processing, hidden semantics |

# Part B — `what_next`

## B1. What it answers

> "What should each person look at next to unblock the team?"

Not "what is old" and not "what is assigned". The ranking is **team unblock
value**: how many people are waiting, whether the item is stale or duplicated,
and how long it has waited.

## B2. Parameters

```
GET /api/digest/what-next?days=28&blockers=3&include_idle=false&tenant=…
```

| param | default | range | meaning |
|---|---|---|---|
| `days` | 28 | 1–3650 | window for historical weights and ages; current state is always the snapshot |
| `blockers` | **3** | 1–10 | how many team blockers to return; **not hard-coded** |
| `include_idle` | false | bool | list people with no current debt (otherwise a count + a shared suggestion) |
| `tenant` | server default | — | dataset |

The tool surface is the same: `what_next({days?, blockers?, include_idle?})`.
`blockers` is a normal argument, defaulted, validated and echoed in the response;
there is no code path that assumes three.

## B3. Response

```json
{
  "ok": true,
  "as_of": "2026-11-22T05:00:44Z",
  "snapshot_age_h": 336,
  "fresh": false,
  "window": {"days": 28, "label": "28 days"},
  "blockers": [
    {"rank": 1, "kind": "duplicate_ticket", "tickets": ["DEMO-1"],
     "prs": ["DEMO/widget#21", "DEMO/widget#91"], "people": ["AbCd", "EfGh"],
     "score": 128, "why": "two open PRs for one ticket; one is fully approved",
     "actions": [{"person": "AbCd", "action": "decide the canonical PR"}]}
  ],
  "people": [
    {"person": "AbCd", "person_kind": "human", "wip": 2,
     "next": {"kind": "review", "pr": "DEMO/widget#91", "tickets": ["DEMO-1"],
              "age_h": 0, "ticket_state": "open", "why": "one approval from landing"},
     "alternates": [{"kind": "merge", "pr": "DEMO/widget#21"}],
     "authored": [{"pr": "DEMO/widget#88", "age_h": 5.05, "has_reviewer": false}]}
  ],
  "idle": {"count": 9, "suggestion": "take a zero-reviewer PR or pair on the oldest one"},
  "blocker_total": 5,
  "caveats": ["store snapshot is 336 h old"],
  "gaps": [{"field": "assignee", "why": "not split from reporter yet"}]
}
```

Rules:

- every number has its population; `why` never quotes a number absent from the
  item;
- `blockers` returns exactly `min(blockers, blocker_total)` items, sorted by a
  documented score with a deterministic tie-break;
- `people` lists humans with current debt (pending review, authored open PR, or
  WIP); idle people are a count unless `include_idle`;
- no titles; the plugin may attach them like every other tool;
- **≤ 8 KB** for `what_next` (an explicit exception to the 4 KB digest budget):
  every **active** person is mandatory, so the brief may not be shortened by
  dropping one. Trim order: idle list → alternates → authored details → `why`
  prose; never trim a requested blocker, an active person, their `next`, the
  `blocker_total`, or `as_of`/`fresh`. If it still cannot fit, return a readable
  `budget` failure rather than lose a person.

## B4. Blocker kinds and score

The score is a product decision, documented and tested, not a model judgement:

| kind | condition | base | additions |
|---|---|---:|---|
| `duplicate_ticket` | one ticket, ≥2 open PRs | 100 | +10 per extra PR, +5 per person waiting |
| `stale_done_pr` | open PR whose ticket is Done | 90 | +age_h/8, +5 per pending reviewer |
| `blocked_review` | pending ≥2, no approval | 80 | +10 per pending reviewer, +age_h/24 |
| `no_reviewer` | open, no reviewer, age ≥4 h | 60 | +age_h/8 |
| `oldest_open` | the oldest open PR not already covered | 50 | +age_h/24 |
| `stacked_ticket` | ≥3 open PRs on one ticket | 40 | +5 per extra PR |

Tie-break: score desc, then oldest `age_h` desc, then key asc. `blocker_total`
reports how many kinds fired, so `blockers=1` is a valid brief and `blockers=10`
is the full list.

**Pros of a fixed score:** reproducible, testable, explainable in Slack, no LLM.
**Cons:** opinionated; a team may weight differently. The parameters only control
count, not weights in v1 — weights live in the registry so they can be tuned
without changing the contract. A future `weights` parameter would be a new
version.

## B5. Per-person next action

Priority inside one person:

1. a pending review on a non-stale PR (closest to landing first: approvals desc,
   then age);
2. a stale/Done review — but the action is **"check with the author"**, not
   "review": spending a review on a Done ticket is waste;
3. authored PR with no reviewer — "assign a reviewer";
4. authored stale PR — "resolve the Done ticket / rebase";
5. authored approved PR — "merge if green";
6. otherwise `none` + the idle suggestion.

`alternates` carries up to two more, so a person is never told only "no".

## B6. Freshness and Slack

`snapshot_age_h` and `fresh` (≤48 h) are mandatory. The automation should:

- post weekdays at 09:00;
- include "data as of …" and suppress or prepend a warning when `fresh` is false;
- never claim "today" for a snapshot;
- link keys, not titles, unless the post goes through the plugin with
  `titles_csv` (the server has no titles).

A `format=text` rendering is **not** in v1. Pros: one endpoint ready for Slack;
cons: presentation logic on the server and a second tested format. The automation
can render the JSON deterministically; if it proves tedious, add `text` later
behind the same digest.

## B7. Why a digest rather than a named query

| option | pro | con |
|---|---|---|
| **`what_next` digest (chosen)** | deterministic, cacheable, one call, Slack-ready, no model tokens | one more endpoint; ranking is opinionated |
| composed by the model from `query` | flexible, no new endpoint | 10+ calls, model judgement, non-reproducible, token cost |
| a named query returning rows | flexible-ish | still no ranking/narrative; the model still composes |
| extend `people` digest | small | wrong unit: people digest is queue/WIP, not "what next" |

The digest deliberately does not replace the query layer: any blocker it finds can
be interrogated with `query` (ticket rows, PR rows, joins), and the new fields are
there for questions the digest has not imagined.

## B8. Edge cases

- no open PRs → `blockers: []`, `blocker_total: 0`, people with `next: none`, a
  single caveat "no open PRs at the snapshot";
- store with no Jira → ticket joins absent, `gaps` says so, ranking falls back to
  review/author age (never fabricates a ticket state);
- duplicate ticket but only one open PR → not a blocker;
- Done ticket, PR open, no reviewer → `stale_done_pr` ranks above `no_reviewer`;
- pending reviewer also the author (bad data) → exclude self-review, caveat;
- >25 people → pagination is not needed in the digest; trim idle first, then
  alternates, and report `truncated`;
- multiple repos → all included; `repo` is not a v1 parameter (a filter would be
  a future addition, not a hidden default).

## Post-QA amendments (v0.49.1)

`docs/qa-what-next.md` found a blocker and eight majors; these are the design
decisions taken in response. They override the earlier text where they differ.

1. **Budget.** `what_next` is allowed **8 KB**. The 4 KB rule stays for
   `query`/the digests; a brief whose contract is "every team member" cannot drop
   active people to fit a byte budget. Trim order is fixed in §B3; active people
   and their `next` are never trimmed. `include_idle:true` must actually list the
   idle people (or a bounded page with a count), not just change a caveat.
2. **One diagnosis per item.** A PR (and a ticket) appears in at most one blocker
   kind. `stacked_ticket` is suppressed when `duplicate_ticket` already covers
   the same PRs; `oldest_open`, `no_reviewer` and `blocked_review` exclude items
   already covered by a higher kind. No double counting.
3. **Duplicate-ticket people are the authors**, not the pending reviewers: they
   are the ones who can decide the canonical PR. Reviewers are reported in
   `waiting`, with the action "hold until the duplicate is resolved".
4. **Stale per-person action names the stale ticket.** For a Done-ticket PR, the
   person's `next.tickets` is the Done ticket (not the primary open one),
   `ticket_state:"done"`, and the why says "check with the author". Never a
   Done ticket in `why` with an open ticket in `tickets`.
5. **`no_reviewer` and `oldest_open` carry an owner and an action.** If a PR has
   no pending reviewer but the author is known, the action is "assign a reviewer"
   for the author; `oldest_open` is an author action, not an ownerless entry.
6. **`blocker_total` is the number of kinds that fired**; add
   `blocker_instances_total` for the number of blocker instances. `blockers`
   still returns `min(parameter, blocker_total)`.
7. **Unknown keys.** `what_next` uses the same loader-open/validator-closed
   pattern as `query`: unknown keys reach the plugin and are rejected with a
   `path` before the network, including a string `blockers` where an integer is
   required.
8. **`offset` is a tool field too.** The plugin schema exposes `offset` for
   `rows`/`point` and forwards it; it remains invalid on aggregate/series/
   compare. The server already supports it.
9. **Titles.** The 8 KB brief annotates when it fits; `titles.attached` counts
   **unique titles actually rendered**, not placements, so the number is
   comparable to the file's row count. Omitted titles are counted once.
10. **`days` is a stated window, not a ranking weight in v1.** The parameter
    labels the brief and is the frame for future historical weights; the ranks
    are the snapshot. Say so in the description rather than implying history.

# Implementation plan

| unit | scope | depends |
|---|---|---|
| **A. query enrich** | A1–A6 in `analysis/query_*`, `server/query_layer.py`, tests; catalog version bump | — |
| **B. what_next server** | digest builder, ranking, parameters, tests, live measurement | A (uses fields/joins) |
| **C. what_next tool** | plugin tool + schema + title annotation + tests against stub | B contract |
| **D. QA** | questions + edge cases + page agreement; fix pass | A–C |

Tags: `v0.48.0` after A (query enrichments), `v0.49.0` after B+C (`what_next` tool).
`STATE.md`/`prd/96` record the measured calls/latency, not claims.

# Acceptance

- A: the morning question is answerable in **3 query calls** (holder point, open
  PR rows, one `ticket` query with `key in`), all fields above present, ≤ 4 KB
  each; duplicate/zero-reviewer/stale-Done cases are filterable in one query.
- B: `what_next` with `blockers=1` returns exactly one, `blockers=3` exactly
  three (or `blocker_total` if fewer), `blockers=10` the full list; deterministic
  across calls; `snapshot_age_h` honest; ≤ 4 KB; no titles.
- C: one tool call returns the brief, titles attached from the user file when
  configured, errors readable.
- D: the edition before implementation (the 8-PR snapshot) reproduces today's
  answer: duplicate `DEMO-1` first, Done-ticket `DEMO/widget#96` second, `DEMO/widget#69`
  third; per-person next actions are the ones in the hand-written answer.
