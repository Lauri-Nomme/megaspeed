# Retro — the bug classes in this repo's history

Corpus: 521 commits, of which **179** are fixes or QA reconciliation (subjects
matching `fix:`, `F-nn`, `N-nn`, `papercut`, `QA`). Grouped by subject and diff,
they fall into twelve classes. The point of grouping them is not bookkeeping: a
class that recurs is a missing invariant, and the classes below are ordered by
how often they came back.

| # | class | ≈ commits | recent example | the invariant it implies | enforced today |
|---|---|---:|---|---|---|
| 1 | **Filter applied at one layer only** — scope, window, timeframe, level | 8 | 2,574 PR lanes at `tf=4w`; aging list not window-scoped; forecast not timeframe-aware; scope ignored on the overview | a filter applies to **every** derived list/chart, or the view says it ignores it | **partial** — UI-18 (window); scope/level not covered |
| 2 | **Canonical identity chosen by accident** | 6 | multi-key PR labelled by its first ticket; a TICKET row downgrading an EPIC; a comma-form name reversing a pseudonym; Cloud teams compared by name | when a thing has several identifiers, define **one** canonical rule and use it everywhere; never "the first" | **closed** — UI-22 + `app/test/canonical-identity.test.mjs` (7 tests, incl. a source guard against re-deriving from list position) |
| 3 | **A number without its unit / clock / denominator** | 6 | queue lanes priced on the wrong clock; "issues" printed as "PRs"; a sub-population's oldest age shown as the whole; first review counted from a bot | the unit and the denominator travel **with the number**, from one formatter | **yes** — UI-7 + prd/10 §3.4 + conformance tests |
| 4 | **A stale representation of the state** | 6 | the URL after the epic redirect; the YAH crumb that went nowhere; a level select not following the route; a banner describing the previous scope | one source of state; URL, controls, banner and dependent views are **derived**, never separately written | **partial** — UI-17 (a control changes something) |
| 5 | **Silent failure / silent fallback** | 6 | an unimported symbol throwing inside a handler; a 0-byte trace; a classifier falling back with no reason shown; a queue view dying on zero responses | every failure and every fallback has a **visible path** | **partial** — UI-17, prd/78 |
| 6 | **Cache with the wrong identity** | 5 | a fallback label cached under the model's identity; a deterministic "no result" not cached; stale assets after a release | the key includes **everything that changes the value**; a fallback never shares a success's identity | **implemented and tested** in two caches — `LabelCache` (model/think/version in the key, fallback never stored: `FallbackNotCachedTests`) and the advice cache (store/window keys, deterministic no-result persisted, exception not: `test_advice_cache`); the missing piece was a stated rule, now AGENTS 7 |
| 7 | **Parsed at ingest, re-derived in the UI** | 5 | sprint numbers labelled differently on three surfaces; bot vs human derived twice; DC review shapes mapped in two places | **parse once**, label from the parsed value everywhere | **partial** — ingest pinned (`test_jira_sprint_no.py`) and surfaces spot-checked (`test_sprint_surface.py`); the rule is now AGENTS 8 |
| 8 | **Layout at one width** | 4 | phone list width; 1280 overflow; the Epics header off by one; the 412 px legend at 1024 | measure at 1024 / 1280 / 1600, and test the header against the body | **yes** — UI-10, UI-15, UI-20 |
| 9 | **A duplicate statement of one fact** | 4 | `41 stories` four times on the sprint page; the censoring note twice | one owner per fact | **yes** — UI-13 |
| 10 | **Ranking without its key or tie-break** | 4 | "elevate" naming a rule with zero items owed; a bucket floor computed from subsets; affected-first order | a ranking states its **key** and its **denominator** | **partial** — UI-4 (sortable columns) |
| 11 | **CLI / config footgun** | 4 | `--limit` vs `--n`; a trailing newline in a tenant name; one JQL with 2,391 keys (414) | one name per concept; validate at the boundary; respect the API's batch size | **instance-tested** (`test_limit_caps_a_hans_scrape`, the tenant-name validation); rule now AGENTS 9 |
| 12 | **Order of destructive / stateful steps** | 3 | a backup taken *after* opening the DB; an import that wrote before gating | the safety copy precedes the destructive step; a write is gated | **instance-tested** (`test_the_backup_is_taken_before_the_store_opens` in rekey and recategorize; the import gate); rule now AGENTS 10 |

## A correction to the first read of this table

The first pass marked classes 2, 6, 7, 11 and 12 as "no rule", by which it meant
"no *cross-cutting* rule". That was half the truth: class 6's invariant was already
implemented **and tested** in two caches (a fallback never stored under the
model's identity, a deterministic no-result persisted, a changed store or window
a new key) — what was missing was a statement of the rule, which is why the same
class recurred in code written later. Class 2 had the helper and no test of the
ranking; that test now exists. The remaining honest gap is not a missing test — it is that none of these tests
*generalises*: the next cache, the next CLI flag and the next backup are on their
own, which is why the rules were worth writing down. Eleven of the twelve classes
now have at least an instance test; the cross-cutting ones are 1, 4, 5 and 10,
and the browser matrix is what closes those.

## What the order tells you

Classes **1, 2, 4, 5** are the top four, and they are exactly the shape of this
week's four "crazy" bugs (scope crash, unwindowed lanes, follower tooltip,
half-screen legend). They are not exotic: each is *one fact applied in one place
and expected to hold in another*. The reason they survived a 1,766-test suite is
that the suite tests **builders**, not **combinations**: a function given the
right input is correct; a view under `scope × window × level` was never asked.

Classes 3, 8, 9 are now genuinely closed, because they were turned into
cross-cutting rules with tests (a formatter, three widths, one owner).

## The three rules this retro adds

- **UI-21 — a filter applies where it derives.** Every list/chart either applies
  the active scope/window/level or states that it ignores it; no surface derives
  from a different population than the one the control names.
- **UI-22 — one canonical identity.** The rule that picks *the* ticket for a PR,
  *the* row for a key, *the* id for a name is defined once and imported
  everywhere; a "first key" is never the rule.
- **UI-23 — one state, every representation.** Acting on the state updates the
  URL, the controls, the banner and the dependent views atomically; no
  representation may describe the old state.

And three engineering rules for `AGENTS.md`, because they are not UI:

- a cache key includes everything that changes the value, and a fallback is never
  stored under a success's identity;
- parse at ingest, label from the parsed value — the UI does not re-derive;
- validate at the boundary, and respect the API's batch size.

## What would have caught them, concretely

| class | the test that catches it |
|---|---|
| 1 | per-view `*Window(...)` pure functions + a browser count check (drawn ≤ windowed) |
| 2 | one `canonicalTicket()` with fixtures for multi-key, TICKET-vs-EPIC, name-vs-id |
| 3 | the metric payload carries `n`/`basis`; the formatter is the only place that divides |
| 4 | operate every control in a browser: URL + content hash + banner change together |
| 5 | no `pageerror` in that same matrix; every catch sets a visible state |
| 6 | a cache test that writes a fallback and asserts the key differs from a success |
| 7 | fixtures asserting the same value on every surface from one parsed field |
| 8 | 1024 / 1280 / 1600 measurements; header↔body class sequence |
| 9 | count a fact in `body.innerText`; one is the target |
| 10 | the ranking's key and denominator in the payload, asserted |
| 11 | CLI tests for flag aliases and boundary validation |
| 12 | a test that the backup exists before the write is attempted |

The first six rows are the work: four of them need the browser matrix the
invariant audit is running now, and two are pure-function tests that can live in
`node --test` beside the builders they already cover.
