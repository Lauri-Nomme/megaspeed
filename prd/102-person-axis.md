# 102 — The person axis: one primitive, one brief view

Status: **design, not implemented.** Answers the question "what is blocked on
X?" — which today costs four calls, one of them `raw`, and still cannot be
trusted when the answer is "nothing".

## The question that broke the tools

A lead asked for two names: *"what's blocked on LaNo atm? what about MaRa?"*

The surface needed:

1. `people` — per-person review debt. **MaRa was not in it at all.** Absence in a
   debt list is not the same as "no debt", and there is no row saying so.
2. `what_next` — the team's ranked blockers. LaNo appeared (twice), MaRa did not.
   But the brief is the **top N by score**, so a person's absence there means
   "not urgent", not "not blocked".
3. `raw /api/delivery` — the only rows that say who currently holds a PR.
   Twenty rows, no person filter, and the payload's own `scope_note` explained
   the semantics — invisible to anyone not reading the raw body.
4. `raw /api/blocking?level=person` — 28-day aggregate hours, no direction on
   the edges, and not about "now" at all.

The answer was assembled by hand from four surfaces with three different clocks.
Worse: `people` showed `oldest_h: 0` for a person whose most important PR had
been open 40 hours, because the wait was counted from the last handover, not
from when the item got stuck.

## Would a person filter on `what_next` solve it?

Partly, and it is the right **front door** — but it cannot be the primitive, for
three reasons:

| attempt | what happens |
|---|---|
| filter the brief's rows after it picks the top N | a person outside the top N answers "nothing", which is false. The cut must happen **after** the filter, and the payload must say how many matched |
| use the brief's taxonomy as the population | the brief scores *causes worth unblocking* (`blocked_review`, `no_reviewer`, …). "Waiting on X" also includes states the brief does not rank: a rebase conflict held by the author, a ready-to-merge PR whose reviewer never clicked approve, a CI red only the author can fix |
| use it for both directions | the brief answers "who must act for the team to move", i.e. **what X owes others**. It does not answer "what is X waiting for", which is the other half of the same question and the one that explains a person's own stalled work |

So: **one primitive that enumerates the person's work in both directions, and
the brief as a ranked view over it** — not two definitions that drift.

## Principles

- **P1 — Two directions, always.** "Blocked on X" is `owes`; "X is blocked" is
  `waits`. Every person answer carries both, even when one side is empty.
- **P2 — Absence must be stated, not inferred.** A list that omits zeros cannot
  answer a negative. Every person answer reports `n` and the population it came
  from, and an unknown person is an error, never an empty list.
- **P3 — Two clocks, two names.** `turn_h` is how long the current holder has had
  the ball; `stuck_h` is how long the item has been in its current segment. A
  bare "wait" is banned.
- **P4 — Filter before rank.** A ranked, truncated list with a post-filter lies.
  Filter first, then cut, then report `matched` and `of`.
- **P5 — Direction is data.** An edge or row says which way it points in the
  payload, not in a docstring; an aggregate says its window and that it is not
  current.
- **P6 — A flag must discriminate.** A boolean true for every row is decoration.

## Decisions

### 1. The primitive: `GET /api/person/{pseudonym}` (digest `person`)

One call, both directions, current state plus the person's own clock:

```json
{"ok": true, "as_of": "...", "person": "LaNo", "scope": {"population": "open PRs", "of": 20},
 "owes":  {"n": 2, "rows": [
    {"pr": "demo/widget#11167", "tickets": ["DEMO-1"], "role": "reviewer",
     "turn_h": 0.0, "stuck_h": 40.0, "state": "review", "cause": "reviewer_set_unfocused",
     "reviewers_pending": 5, "reviewers_total": 5, "last_event": "..."}]},
 "waits": {"n": 5, "rows": [
    {"pr": "demo/widget#11030", "role": "author", "turn_h": 0.0, "stuck_h": 128.0,
     "state": "rebasing", "cause": "rebase_conflict", "blocked_on": []}]},
 "totals": {"turn_h": 0.0, "stuck_h": 128.0, "oldest_item_h": 136.0},
 "caveats": [...], "gaps": [...]}
```

Rules:

- `owes` = the person is a current holder: a pending reviewer, the author whose
  debt stands, an assignee of a task the team is waiting on.
- `waits` = the person is not the holder: their item is in someone else's court
  (named in `blocked_on`) or in a service court (CI, merge, verification).
- Every row carries **both** clocks (P3) and a `cause` from a closed vocabulary
  (`reviewer_set_unfocused`, `no_reviewer`, `rebase_conflict`, `ci_red`,
  `approved_unmerged`, `done_ticket_pr_open`, `unassigned`, `review_rounds`, …).
- `totals` are the maxima and the sums a lead acts on: the oldest item, the
  longest turn, the total turn hours owed.
- The same payload is what `people` should project (one row per person), so the
  two views cannot disagree.

### 2. The brief view: `what_next(people: [...])`

- The filter is applied **server-side, before the top-N cut**, and the payload
  gains `scope: {people: [...], matched: 2, of: 11}` and `per_person: {LaNo: 2,
  MaRa: 0}`.
- The leading sentence names the scope: *"For LaNo: 2 of the team's 11 blockers;
  MaRa: none."* Never "no blockers" for a person whose status is unknown.
- An unknown pseudonym is `404 unaddressable` with the valid person values
  (prd/99's address contract), not an empty array.
- `people` as a plural filter is legal (a lead's two reports); the answer keeps
  per-person counts so a sum is never mistaken for a person's.
- Ranking is unchanged: the brief still orders by its own score. The filter only
  changes which rows enter the cut.

### 3. The two clocks

| name | meaning | source |
|---|---|---|
| `turn_h` | business hours since the current holder got the ball | the ball-court interval |
| `stuck_h` | business hours since the item entered its current segment | the segment's left boundary |
| `age_h` | business hours since the item was created/opened | the object's created time |

- A digest row shows `turn_h` **and** `stuck_h` whenever they differ by more than
  a working day; a row that only has `turn_h` says so.
- `people`'s `oldest_h`/`median_h` are renamed `turn_*` or redefined to
  `stuck_*` — one name, one clock. Recommend: `oldest_stuck_h` for the alarm,
  `median_turn_h` for the queue's own service level.
- The `as_of` instant is stated in the answer's prose, not only the envelope.

### 4. Zeros and populations

- Every person-level count carries `n` **and** its population: `owes` over open
  PRs, `waits` over the person's own open items, and the store-wide `of`.
- An empty side is `{"n": 0, "rows": []}` plus a sentence, never an omitted key.
- The list caps and pages like every other digest, but the **counts are
  computed before the cap** and the payload says `rows_total`.

### 5. Direction and observability

- Edges in `/api/blocking` carry `direction` (`waits_on`) and `current: false`
  for the aggregate; a `current` variant is a separate, explicitly-windowed
  projection, or the graph says "28-day totals, not now".
- `unobserved: bool` (true for **every** open PR, because every open PR has a
  tail) is replaced by `unobserved_since` plus a thresholded `stalled: bool`
  (> 1 business day without an event), so the flag discriminates.

### 6. Causes, then actions

- A cause names the structure, not a person: five pending reviewers with zero
  approvals is `reviewer_set_unfocused`, and its action is "narrow the reviewer
  set", not five "review this PR" pings.
- `actions` are generated from the cause, so a structural cause cannot produce a
  personal to-do list.

## Not in scope

- No change to the ball-court state machine or the scoring function; this PRD is
  a projection over what they already produce.
- No UI work; the person page, if any, is a later PRD.
- No new pseudonym resolution: the person value set is the existing one.

## Acceptance

| test | expectation |
|---|---|
| `person("LaNo")` | `owes` and `waits` both present; a 40 h-old review shows `turn_h ≈ 0`, `stuck_h ≈ 40` |
| `person("MaRa")` with no debt | `owes.n == 0` **and** the population sentence, not an omitted key |
| `person("Nobody")` | `404 unaddressable` with the valid values |
| `what_next(people: ["LaNo"])` | filter applied before the cut; `scope.matched`/`of`; per-person counts |
| `what_next(people: ["MaRa"])` | "none" with the population named, and `matched: 0` |
| a PR assigned to 5 reviewers, 0 approvals | `cause: reviewer_set_unfocused`; the action is the reviewer set, not 5 pings |
| every open PR | `stalled` is false for most; `unobserved_since` present |
| regression | `what_next()` without a filter is byte-identical in meaning to today |

## Open questions

- Should `waits` include items in a *service* court (CI, merge queue) or only
  person courts? Recommend both, with `blocked_on: []` for a service court and
  `cause` naming it.
- Is `stalled` a fixed threshold or a per-segment multiple of the segment's own
  median (like `phase_benchmarks` already does)? Recommend the median multiple,
  with an absolute floor.
- Do leads want a *pair* view ("what is blocked between LaNo and MaRa")? That is
  the edge list filtered by both endpoints — a later, cheap follow-up once the
  primitive exists.
