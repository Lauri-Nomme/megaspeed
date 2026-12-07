# 100 — One fact, one population, one clock

Status: **design, not implemented.** Builds on prd/85 (the sprint surface),
prd/96 (the query layer) and prd/26 (the sprint lens).

## Problem

The store answers the same question with different numbers depending on which
door you come in, and does not say so.

Second real question: "how did S352 and S353 go?"

- `sprint(id)` — sprint *membership*: in-sprint 61 stories, 37 done.
- `query story_count group_by sprint` — the story's *current* sprint: 29 done.
- Both are `as_of` the same snapshot, both are `ok: true`, both say "sprint".
  One of them is the right answer and the caller cannot tell which, or why they
  differ.

Two deeper cases of the same fault:

- **Closed objects render as live.** `sprint(17988)` reports "day 34 of 34" and
  "business days left 0" for a sprint that closed three weeks ago, and its
  "at risk" list is the *snapshot's* state of items that were carried out —
  not the state at close. The number is not wrong; the clock is unstated.
- **The same word covers two facts.** "In sprint" means "was ever attached
  during the sprint" in one place and "is attached now" in another. Those are
  different questions (commitment vs load) and both are legitimate.

The generalisation: **a value that describes a population must name the
population, and a value that describes an instant must name the instant.**

## Principles

- **P1 — Every number carries its population.** A count is meaningless without
  the cohort it counted. Cohorts are named in the dimension, not in a footnote.
- **P2 — Every object carries its clock.** Live objects are "as of snapshot";
  finished objects are "as of close". When both differ, the payload says both.
- **P3 — Never silently substitute one cohort for another.** If a request
  cannot be answered in the cohort asked for, fail (or refuse) with the reason.
- **P4 — Names are contracts.** A dimension rename is a versioned move with an
  alias, not a silent redefinition (prd/96 already versions the catalog).
- **P5 — The renderer does not invent semantics.** "Day 11 of 15" is only
  emitted for a sprint that is still open.

## Decisions

### 1. Cohort-qualified dimensions

Every dim whose value depends on *when* you ask gains an explicit cohort name.

| old | new | meaning |
|---|---|---|
| `sprint` | `sprint_member` | the sprint's story set (any story attached during the sprint window) |
| — | `sprint_primary` | the story's current sprint field (load *now*) |
| `epic` | `epic_member` | ever linked to the epic |
| — | `epic_primary` | the epic field today |
| `state` | `state_now` | the ticket's state at the snapshot |
| — | `state_at_close` | the state when it was closed / when the sprint closed |

Rules:

- The bare name (`sprint`, `epic`, `state`) becomes an **alias of the primary
  cohort** for one catalog version, marked `deprecated`, and every response
  that used it echoes which cohort it resolved to. Rationale: the primary
  cohort is what existing consumers mean, but they must be told.
- A metric that cannot express a cohort (a gauge has only `state_now`) rejects
  the other value with `unsupported_cohort`, not by silently ignoring it.

### 2. The as-of contract

Every digest payload gains a `clock` block:

```json
{"clock": {"as_of": "2026-12-07T19:47:47Z",
           "basis": "snapshot" | "close",
           "closed_at": "2026-12-02T02:10:45Z",     // only for basis=close
           "labels": {"rows": "as of snapshot", "kpis": "as of close"}}}
```

- A **closed** sprint/epic answers `basis: "close"` for its outcome KPIs
  (committed, adopted, done, carried out) and `basis: "snapshot"` for the
  "where is it now" rows. Both are present and labelled; neither pretends to
  be the other.
- An **open** object answers `basis: "snapshot"` everywhere.
- Day counters (`day`, `business_days_left`) are emitted only while open; a
  closed object gets `closed_on` and `business_days` (the length) instead.

### 3. The sprint object, stated plainly

`GET /api/sprint/{address}` (prd/99) gains, and orders its KPIs as:

| field | meaning |
|---|---|
| `state` | `future` / `active` / `closed` |
| `start`, `end` | planned window, as the board configured it |
| `business_days`, `calendar_days` | length; the confounder behind every "this sprint was worse" claim |
| `closed_on` | the actual close instant (may differ from `end`) |
| `committed`, `adopted`, `in_sprint` | cohort = membership, as of close |
| `done`, `done_points` | cohort = membership, state at close |
| `carry_in`, `carry_out` | membership cohort, with the target/next sprint named |
| `at_risk_now` | snapshot cohort, explicitly labelled "as of now" |

The distinction between `done` (at close) and "done now" is a KPI, not a
footnote: a story finished after the sprint closed did not help the sprint.

### 4. The portfolio of sprints

A `sprints` digest (the sprint analogue of `epics`, prd/96) so the comparison
is one call, not four queries:

- one row per sprint in the window: label, state, length, committed/adopted/
  done/carry, cycle p50/p85, throughput by kind;
- sorted by start date, the current sprint marked;
- each row carries the same cohort and clock blocks as the single-sprint page,
  at row granularity.

This is what "how did the last N sprints go" should cost.

## Not in scope

- No new throughput or cycle definition. This PRD renames and discloses; it does
  not move the numbers.
- No board-level multi-project sprint merge (a sprint belongs to one board).
- No UI work; prd/85 owns the sprint page. The page consumes these fields.

## Acceptance

| test | expectation |
|---|---|
| `sprint("S352")` vs `story_count{group_by: sprint_primary}` | different numbers, both labelled, the reason stated in the payload |
| closed sprint | `clock.basis`, `closed_on`, `business_days`, no "day N of M", no "business days left" |
| active sprint | `basis: snapshot`, day counters present, no `carry_out` |
| `carry_out` list | the *destination* sprint named for each carried item |
| `sprints(days=60)` | one row per sprint, current marked, cohorts named |
| alias path | `group_by: sprint` works, response says it resolved to `sprint_primary` |
| regression | prd/85's sprint page renders from the new payload unchanged in shape |

## Open questions

- Is `carry_in` defined by "was in the previous sprint and is now here" or by
  the ticket's sprint history? Recommend history, and expose both as
  `carry_in` / `moved_in` if they differ.
- Do we expose `state_at_close` for tickets in the first version, or only the
  sprint/outcome aggregates? Recommend sprint aggregates first; per-ticket
  history is a timeline feature (prd/93), and the store already has the events.
