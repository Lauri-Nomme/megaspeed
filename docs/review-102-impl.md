# Code review — prd/102 implementation

Branch `prd102-person-axis`, reviewed at `9b19558` against `0a37504` (the PRD).
Read-only. Method: the branch's test file on `0a37504` (44 failed, 1 passed) and
on the branch (41 passed), the full Python suite (green), the plugin suite
(102/102), and a real-payload diff of the point and delivery payloads at both
commits.

## Verdict

**Merge after fixes.** Two findings decide it:

1. **The `person` digest re-derives the diagnosis and contradicts the brief.**
   `_owed_kind` (`server/digest.py:1896-1905`) reads only the delivery row, and
   `_wait_row`'s fallthrough (`:1971-1978`) files an un-reviewed PR under
   `waits`. Reproduced on the fixture: the brief says `duplicate_ticket` /
   "hold until the duplicate is resolved" for `#300` while the digest says
   `kind: "review"`; the brief says `no_reviewer` (ReVw's own action) for `#304`
   while the digest says `author_waiting` with `blocked_on: []`. The PRD's
   central rev.2 fix (N2) was applied to `what_next(people)` but not to the tool
   the PRD tells a model to use for "what is blocked on X".
2. **`WHAT_NEXT_DESCRIPTION` is silently truncated.** A missing `+` at
   `deploy/opencode-plugin/lib/what_next.js:96-97` lets ASI split the expression,
   so the exported string stops at "`days` defaults to 28 (1–3650)": no
   `include_idle`, no `people`, and no plugin test asserts it. The model cannot
   discover the new argument from the tool it belongs to.

Neither is architectural; both are small diffs.

## Acceptance table

| acceptance (prd/102:185-199) | test | fails on base | verdict |
|---|---|---|---|
| reviewer asked 40 h, two handovers | `ClockTests::test_a_reviewer_asked_forty_hours_ago_keeps_the_episode` | yes (`KeyError` charges) | pass — 40 vs `waiting_hours` 20, `phase_h` 20, `open_h` 60 |
| author waiting: `blocked_by_h`, no `turn_h` | `PersonDigestTests::test_an_author_waiting_carries_blocked_by_h_and_never_turn_h` | yes (route 404) | pass |
| five pending, own episodes | `ClockTests::test_five_pending_reviewers_each_carry_their_own_episode` | yes | pass — 45/40/30/20/10 |
| gated sentinel `charged:false` | `ClockTests::test_a_gated_sentinel_is_named_pending_but_uncharged` | yes | pass |
| person with no debt is a zero | `PersonDigestTests::test_a_person_with_no_debt_is_a_zero_over_a_stated_population` | yes | pass |
| `Nobody` 404 with the forms | `PersonDigestTests::test_an_unknown_person_is_a_404_with_the_address_forms` | yes (router 404 body) | pass |
| duplicate PR keeps the team kind | `WhatNextSelectionTests::test_a_person_brief_keeps_the_team_kind_on_a_duplicated_pr` | yes | pass for the brief — **fails for the digest** (P1) |
| `instances_matched == len(rows)` | `WhatNextSelectionTests::test_instances_matched_is_exactly_the_rows_and_kinds_is_their_span` | yes | pass (person scope; team scope means "returned") |
| team brief unchanged; roster untouched | `...::test_the_team_brief_names_its_scope_and_reconciles_its_counts`, `...::test_the_roster_and_the_roster_counts_are_not_filtered` | yes | **partial** — person-vs-team, never base-equivalence; `tests/test_what_next.py` is the real guard |
| holder point identical; version bumped | `HolderDirectionTests::test_no_direction_is_owes_and_returns_todays_rows`; `test_query_api.py:228,841` | yes | **partial** — default-vs-explicit on head; I diffed base vs head myself: all 7 rows carry identical pre-existing fields (page size drops 4→3 because rows are fatter) |
| envelope, `row_type`, ROUTES, ≤ 4 KB | `PersonDigestTests::test_the_digest_is_one_flat_rows_list_with_typed_rows`, `..._fits_the_digest_envelope_and_the_4_kb_line`; `test_digests.py:393` | yes | pass; allowlist is test-side (P9), 4 KB test does not exercise truncation (accepted carve-out) |
| `unobserved` unchanged; `stalled` beside `stale` | `VocabularyTests::test_stalled_is_no_movement_past_the_phases_own_median`, `..._never_equals_stale` | yes | pass |
| blocking edges: direction, window, tense | `VocabularyTests::test_blocking_states_its_direction_window_and_tense` | yes | pass |

No acceptance row is untested; one new test **passes on the base commit** and
pins nothing (P9), and rows 9-10 are proxies rather than base comparisons
(I verified row 10 by hand).

## Findings

### P1 — high — the person digest contradicts the brief about the same PR

`_owed_kind` (`server/digest.py:1896-1905`) knows only `author`, `reviewers_pending`
and `reviewers_approved`; its docstring says "the brief's own person vocabulary",
but it never consults the brief. `_wait_row`'s last branch (`:1971-1978`) turns
an item nobody holds into `author_waiting` with `blocked_on: []`.

Verified on `brief_fixture` (`tests/test_person_axis.py:390-427`): for `#301`
the digest says `review_owed / kind "review"` while the brief says
`duplicate_ticket` with "hold until the duplicate is resolved"; for `#304` the
digest says `author_waiting / blocked_on []` while the brief says `no_reviewer`,
ReVw's own action. "What is blocked on ReVw" therefore omits the one thing ReVw
must do.

**Fix:** give `person()` the same candidate list `what_next` builds (or a shared
`diagnose(pr, facts)`) and take `kind`/`action` from it, so a PR the brief calls
`no_reviewer`, `duplicate_ticket` or `stale_done_pr` is not re-labelled `review`.
Add the cross-surface test: every `person(X)` row's kind equals the brief's kind
for that PR.

### P2 — high — the `what_next` description loses `people` (and `include_idle`)

`deploy/opencode-plugin/lib/what_next.js:96-97`: the continuation line is
`'and sets the stated window…'` with no leading `+`, so the concatenation ends
at `:96` and the rest becomes dead expression statements. The exported string is
543 chars and stops at "`days` defaults to 28 (1–3650)"; `/people|include_idle/`
both miss. `node --test` still passes — no test asserts the description.
**Fix:** restore the `+`, and assert every `ARG_NAMES` entry appears in
`WHAT_NEXT_DESCRIPTION` (the catalogue is the documentation, prd/99 §4).

### P3 — medium — `document_version: 2` rejects `v: 1` for an additive change

`server/query_layer.py:405-413` accepts exactly `DOCUMENT_VERSION`. The registry's
own comment (`analysis/query_registry.py:44-51`) promises "a v1 document never
becomes invalid and no plugin upgrade is forced. A new shape or a changed key
would bump this" — neither happened: `direction` defaults to `owes` and the new
point fields are additive. A v1 document is now a 400. The bundled plugin sends
2 (`lib/query.js`), so the blast radius is saved documents and older clients.
**Fix:** accept `version in (1, 2)` and echo 2, or record in the PRD why v1 must
break. `CATALOG_VERSION` is bumped correctly (`query_registry.py:41`), which is
what invalidates the result cache.

### P4 — medium — `self_review` is true for every author-fix row

`server/digest.py:1926`: `self_review = row["author"] == person`. A pending
reviewer can never be the author — `enlist()` skips the author
(`analysis/ballcourt.py:604-607`) — so the PRD's self-review family
(prd/102:152) cannot occur, and the field instead marks ordinary author debt.
Verified: `person("EeEe")` on `#104` returns `self_review: true`,
`kind: "author_action"`. **Fix:** name it `author_owed` (and say so in §4), or
drop it.

### P5 — medium — the shared phase moves more than one value, and misses a fourth derivation

`phase_of`'s author branch (`analysis/ballcourt.py:2494-2522`) returns `active`
whenever the last measured phase is not `active`/`rebasing`, so the delivery
`phase` moves for three last phases, not one:

- `review → active`: proven on the fixture (`#104`; base `review`, head `active`);
- `waiting → active`: reachable when the last measured interval was author-ball
  with no commits (`_phase_for`, `:783-787`) and an event keeps the debt;
- `ci → active`: the CI-phase interval followed by a needs-work (`_phase_for`
  returns `ci` only while nobody holds the ball, `:770-771`).

The direction is right (the ball is with the author; prd/55 §4 holds), but
`active` is an evidence claim on an unobserved tail — prd/40's own line is "no
commits is `waiting`, absence of evidence" (`ballcourt.py:25-30`). And the
unification is incomplete: `tickets.py:124-143` (`_ball_phase`) derives again,
with `ci` before `pending_all` and no `last_measured` fallback, so the ticket page
and the delivery page can still disagree about one PR.
**Fix:** decide `waiting` vs `active` in the PRD and test both; delegate
`_ball_phase` to `phase_of` so the ticket page is the fourth consumer the PRD
names. Consumers today are display-only (`app/tables.js:178-189,266`,
`app/main.js:2231,4236`, the new digest); no server metric buckets on it.

### P6 — medium — two phase walkers and two episode walkers

`ballcourt.phase_run` (`:2529-2553`) and `query_facts._derived_phases` +
`_phase_hours_upto` (`:1838-1858`) implement the same walk twice. So do
`rules._episodes`' open cohort (`analysis/rules.py:1286-1340`) and
`ballcourt.open_charges` (`:2585-2625`) for the reviewer's open charge. They
agree on every fixture, but nothing pins that. **Fix:** one walker with an
`upto` argument, and one test asserting `open_charges[(obj, person)].hours`
equals the open-cohort `review_wait` sample for the same person and PR.

### P7 — medium-low — a point query builds the charges twice

At the snapshot `point_holder` calls `ballcourt.open_charges(court)`
(`analysis/query_facts.py:1889`) while `_delivery_rows` has already run
`delivery_list`, which builds the same map (`ballcourt.py:2713`). Two passes over
every interval per point request on the live store. **Fix:** read the charge from
the page row the function already holds (`page["charges"]`), as the person
digest does.

### P8 — low — the structural action changes a shipped shape

`server/what_next.py:426-433` replaces a blocker's per-person `actions` with
`[{"person": null, "action": "narrow the reviewer set"}]`. prd/98's
`actions` entries are per-person; a consumer iterating `actions[].person` now
meets `null`. The personal `next` does survive in `people[]` (tested), and the
PRD's acceptance row "team brief unchanged" no longer holds for a ≥3-reviewer
blocker. **Fix:** keep `actions` as it was and add `structural_action` beside it;
then "unchanged" is true again.

### P9 — low — tests that pin the implementation or pin nothing

- `PersonDigestTests::test_owes_never_carries_a_zero_clock_without_an_explanation`
  **passes on `0a37504`**: every assertion sits inside `self.subTest`, so the
  digest's 404 becomes a subtest failure while the test reports PASSED — assert
  the status outside it. Rows 9 and 10 compare person-vs-team and
  default-vs-explicit on head; neither pins base equivalence.
- No test covers the author's own `turn_h` (the `author_open` run), though
  `person("EeEe")` depends on it; the stalled fixture's docstring says 21 h while
  the median (and the assertion) is 22 h.
- The `row_type` allowlist lives only in the test (`ROW_FIELDS`, `:190-197`);
  export it from `server/digest.py` and assert in `person()` so the contract sits
  next to the builder. The 4 KB test measures a 7-row payload and never exercises
  `_fit` truncation — acceptable under the carve-out.

### P10 — low — hygiene nits

`phase_run` returns `phase`/`phase_since` that no caller reads
(`ballcourt.py:2553`), and `_phase_hours_upto`'s first return value is unused;
`ballcourt.py:2932` jams the prd/57 comment onto the `rows.sort(...)` line;
`digest.py:941-950`'s `resolve_person` docstring promises a pseudonym it does not
return, and `:955-958` reaches into `query_facts._person_kind` via a local
import. The `stalled_note` says "40 h or 3× the median" where the code takes the
**greater** (`:2953`, `:3014-3019`). Commits say `feat(query)` for changes that
add a digest route, a tool and a plugin schema.

## Does not need changing

- The clock itself: `Charge`/`open_charges` (`ballcourt.py:2560-2625`),
  `asked_since` = the run's first start, per-person `hours_for`, restart on
  remove/re-add, the author's debt run. Verified: 40/45/40/30/20/10 h, restart at
  20 h, gated sentinel `charged:false` with a null clock and a caveat.
- `people`'s aggregation switch, its new caveat, and the **changed** (not
  deleted) `oldest_h` test (`tests/test_digests.py:662-690`).
- `what_next`'s selection: unfiltered facts, all instances kept, dedupe by PR,
  re-rank within the person, `instances_matched == len(rows)`, roster and `idle`
  untouched, no `blockers` cap. This fixes N2 where it was raised.
- The `direction` contract on the holder point: default `owes`, unchanged row
  selection, new fields additive (verified base-vs-head on a real document).
- `stalled`: 3× the phase median with a 40 h floor, `stalled_h/threshold` on the
  row, the entity field, `counts.stalled`; `unobserved` untouched.
- The plugin's `person` branch (`lib/client.js:54-61`), case preservation, the
  address hint and `describe what=addresses`; 404 semantics and the actor set
  (`digest.py:884-960`): bots from store state, sentinels derived, no new state.
- No `app/` changes, no production identifiers in the diff (the leak scan is
  clean), no debug output, no committed `node_modules`; full Python and JS
  suites green.

## Release risk

- **`v: 1` documents now 400** (`unknown_version`): the bundled plugin sends 2
  and model-authored documents omit `v`, so the victims are saved/shared
  documents and clients pinned to 1. Accepting `{1,2}` removes the risk.
- **`/api/delivery`'s `phase`** moves `review`/`waiting`/`ci` → `active` for
  author-held tails; the page and its CSV will read "in progress" where they read
  "in review"/"waiting". No server metric depends on it — a wording change for QA.
- **Fatter point rows**: the holder point pages fewer rows (4→3 in the fixture);
  follow `has_more`/`next_offset` or you will see fewer rows, never wrong ones.
- **Cache**: the `CATALOG_VERSION` bump recomputes the first query after deploy —
  a slower cold response, not a different number.
- **P1 is user-visible**: fix it before the tool reaches a lead, or "what is
  blocked on X" misses a `no_reviewer` PR and mislabels a duplicate. Nothing here
  writes, migrates or re-tags the store; watch point latency until P7 lands.
