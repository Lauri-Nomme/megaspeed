# Review — prd/102, the person axis

Reviewed at commit `a06c6ab` on `main` (clean tree). Read-only: no store or live
API queried, no tests run; claims are code read at that commit.

## Verdict

**Accept with revisions.** The problem statement and the thesis — both
directions, zeros stated, one clock per name, filter before cut — are right. Two
findings decide that it cannot ship as written:

1. **`turn_h` is the bug renamed.** "Since the current holder got the ball" is
   `delivery.waiting_hours` (`ballcourt.py:2547`, `2613-2615`), the number behind
   the `oldest_h: 0` the PRD opens with; §3 re-commits it.
2. **A person brief is not a slice of the team's brief.** Each kind yields one
   best instance (`what_next.py:274-497`), so filtering changes the winner; and
   `of: 11` cannot occur — at most six kinds exist (`:846`).

## The factoring (question A)

Right shape, wrong location: the primitive already exists in two pieces.

- **who holds what now** — `query` point `holder` filtered by `person`
  (`query_facts.py:1734-1741`, `1905-1933`) already returns one row per PR with
  `holders`, `pending`, `approved`, `phase`, `waiting_since`, `has_reviewer`:
  that is `owes`, in one call.
- **how long this person has held it** — the open episode of `review_wait` /
  `author_wait` (`rules.py:1286-1340`; censored form `query_facts.py:229-273`).

So the missing primitive is a **direction**, not an object: add
`direction: owes|waits` to the holder point (person in `holders` ⇒ owes; person
is author/assignee and not in `holders` ⇒ waits). That makes "one primitive"
true instead of a third copy.

**Do not add `/api/person/{pseudonym}`.** Either (a) extend `delivery` with
`person`+`direction`, `people` with `person`, `what_next` with `people` — three
small extensions of existing surfaces, and a lead's two names are one call; or
(b) if the deliverable is the one-call prose answer with `caveats`/`gaps`, name
it `/api/digest/person/{pseudonym}` with tool `person`, matching
`/api/digest/ticket/{key}` (`server/app.py:1529`) and `/api/digest/sprint/{id}`
(`:1463`) — the proposed route asserts a page payload while describing a 4 KB
digest. Note `prd/98:294` already weighed extending `people` and rejected it as
"wrong unit"; prd/102 reverses that silently.

Drift that survives any factoring: `owes` has three shipped definitions
(`ballcourt.py:310-325`, `2558-2565`; `app/tables.js:309-316`;
`what_next.py:172-181`, which also drops bots and self-review); `waits` has three
(`author_open`; `authored_by`, `what_next.py:595-600`; assignee stories,
`analysis/aging.py:555-585`); the clock has two (interval vs episode); and
`cause` would be a fourth label beside `phase`, `kind`, `blocked`.

## Findings

### F1 — blocking — `turn_h` is `waiting_hours` redefined

`waiting_since` is the start of the last interval, i.e. the last handover
(`ballcourt.py:2544-2547`), and `waiting_hours` is priced from it (`:2613-2615`);
`people` copies that one row value onto every holder (`server/digest.py:1699-1706`).
That is exactly how `oldest_h` became ≈ 0 for a 40 h-old PR whose last event was
minutes ago. prd/102:111 names the same clock, and prd/102:158 enshrines it.

Well-defined for five pending reviewers? Yes, uselessly: all five share
`Interval.start` (`ballcourt.py:204`), so it is the PR's clock copied five times,
and adding one reviewer resets all five. The store holds no per-reviewer
"asked at" — `roster`/`pending_all`/`approved` are name tuples and `enlist()`
takes no timestamp (`:195-246`, `:604-607`). prd/40:73 already named that clock
(`reviewable_since`) and deferred it. It is computable and implemented as the
**episode**: consecutive intervals where the person is a holder, starting when
they were first asked, priced on their own calendar (`rules.py:1286-1340`; open
form `query_facts.py:229-273`) — a reviewer asked 5 days ago keeps a 5-day run
despite handovers around them.

**Fix:** define `turn_h` as the person's open episode (`run_start` as
`query_facts.py:256`, hours as `:257`), add `asked_since`, state the sentinel
gate (`ballcourt.py:556-559`), and replace the acceptance row with "asked 40 h
ago, two handovers since ⇒ `turn_h ≈ 40`".

### F2 — blocking — the person brief is not a subset, and `of: 11` is impossible

`_blockers` emits at most one candidate per kind and ranks them
(`what_next.py:274-497`); `blocker_total` counts **kinds** (`:33-36`, `:846`).

- `of: 11` (prd/102:96, 98) cannot occur; the ceiling is 6.
- Filtering `facts` is the only way to give AaAa their own best instance, but
  then each kind re-picks among their PRs: the result is *AaAa's brief*, not
  "2 of the team's 11".
- Filtering after `_blockers` makes their non-best debt invisible — the false
  "none" the PRD exists to prevent.

Pick one: **(1) person brief** — run `_blockers` over the person's facts, report
`kinds_matched`/`instances_matched`, never "of the team's N"; or **(2) team brief
with a lens** — keep the cut, add `acting`/`waiting` per row and `acting_on`, so
"none in the top N" is honest. State too that filtering narrows `people[]` and
`idle` (`what_next.py:822`, `:673-681`), against "every active person is
mandatory" (`:38-42`, `:700-705`).

### F3 — major — the digest envelope cannot carry two row lists

`_envelope` has one flat `rows`/`rows_total` (`server/digest.py:210-243`), and
`_fit` trims only `payload["rows"]` then pops caveats/gaps with **no size
assertion at exit** (`:259-275`) — unlike `what_next._fit`, which raises
(`what_next.py:770-784`). A nested `owes`/`waits` payload therefore passes the
4 KB contract (`:49`, budgeted in `tests/test_digests.py:380-393`) while
exceeding it. **Fix:** one `rows` list with `direction`, per-direction counts as
`kpis`, and add the route to `test_digests.ROUTES`; one row shape also removes
the two-definitions risk.

### F4 — major — `stuck_h` has no source; `age_h` silently redefines a shipped key

prd/102:112 sources `stuck_h` from "the segment's left boundary". For a PR that
does not exist: `tickets._segment_rows` prices the *ticket lifecycle* between
Jira boundaries (`tickets.py:376-460`), another object on another clock. The only
stored left boundary is the last event (`ballcourt.py:918-926`) — the turn clock
again. Derivable, yes: "since the current phase began" by walking intervals back
while `phase == phase_now` (`:2646-2658`), but that is new code and not the named
source. Worse, prd/102:113's `age_h` collides with shipping `age_hours`, which
means since-open on `/api/delivery` (`:2616-2618`) and cumulative review-ball
hours on `/api/aging` `stage=review` rows (`aging.py:614-629`, `166-192`).
**Fix:** define `stuck_h` as the current phase run; do not reuse `age_hours`.

### F5 — major — the real question needs rows the PRD omits

- **Assignee-owned work with no PR** is only a count (`people.stories`,
  `digest.py:1716-1723`) — no key, hours or cause, although `owes` claims it
  (prd/102:81-82).
- **Self-review** is excluded from personal actions with a caveat
  (`what_next.py:176-181`, `:829-833`); the person row would list them.
- **Bots and sentinels** hold balls and appear in `waiting_on`
  (`ballcourt.py:2558-2565`, `2591-2596`) but not in the person value set
  (`query_facts.py:2089-2094`).
- **Service courts** (`ready`, `ci`) need an author match the holder point cannot
  express (`query_facts.py:1734-1741`), and **sprints** have no dimension at all:
  the lens is client-side (`app/tables.js:217-219`) while `what_next` ranks every
  open PR regardless (`what_next.py:44-46`). Name both mechanisms.

**Fix:** one table — row family → what the person answer says → population —
and any family with no row ships as a named gap, not silence.

### F6 — major — "unknown" ≠ "idle", and the value set is not the roster

Absence has three causes, only one named: zero work drops the row
(`digest.py:1737-1738`); the **top-10 cap** drops debtors (`:1742`); and never
having acted keeps a human out of `describe_values("person")`, built from PR
authors, interval holders/authors and `story.actor` only
(`query_facts.py:2077-2094`) — a story *assignee* (prd/86, `jira.py:327-330`)
would 404 as a non-person. **Fix:** validate against that set plus known
sentinels and bots, return `person_kind`, reserve 404 for "not an actor in this
store", and reuse the shipped address error (`digest.py:851-881`).

### F7 — major — `unobserved` needs no replacement; `stalled` is new

`unobserved_since` **already ships** (`ballcourt.py:2684`), and the decoration
complaint was already fixed in the renderer by prd/63 F16
(`app/tables.js:223-226`, `261`; `app/test/prd42.test.mjs:220`). Replacing the
boolean buys nothing and breaks `app/tables.js:261,273,633` and seven spots in
`app/timeline.js`. `stalled` (no movement) is genuinely new beside `stale` (old,
`:2679-2681`). **Fix:** keep `unobserved`, add `stalled` from `unobserved_since`
over a stated threshold, and reuse the `stale_*` machinery.

### F8 — minor — `cause` is a fourth name; cause-driven actions break a contract

`reviewer_set_unfocused` is `blocked_review` renamed — pending ≥ 2, no approval
(`what_next.py:378`), already weighted by pending count (`:384`) — and the row
already carries `phase` (`ballcourt.py:2696`), event `kind` (`:2624`) and
`blocked` (`:2712`). Meanwhile "every active person has a personal `next`" is
mandatory (`what_next.py:616-665`, `:38-42`), so dropping the per-person actions
(`:211-220`) removes the action the brief promises for the only actors.
**Fix:** map `cause → kind` (or make `cause` refine `kind`) and add
`action_kind: structural|personal` so a blocker carries both.

### F9 — minor — plumbing and §5 details that conflict with what ships

The plugin **uppercases** key-addressed digests
(`deploy/opencode-plugin/lib/client.js:54-59`), corrupting mixed-case
pseudonyms; and its tool schemas reject unknown args before the network (prd/99
P1; `lib/what_next.js:37-40`), so a server-side `people` filter is unreachable
until `ARG_NAMES`/`VALID_ARGS` change — the PRD never mentions the plugin,
although the premise is a model calling these tools. On §5: `/api/blocking`
already states `window` with days, `hours_kind`, `attribution` and `hours_note`,
and edges are `from`/`to` with the meaning in the docstring
(`ballcourt.py:1308`, `1435-1477`), so the gap is one sentence, not a schema
change. And `totals: {turn_h, stuck_h, oldest_item_h}` (prd/102:75) reuses one
name for a max and a sum and adds an undefined third clock (136) matching
neither — P3 violated in the PRD's own example.

## Does not need changing

- **P1, two directions** — genuinely missing: the holder point matches holders
  only (`query_facts.py:1734-1741`), so the author's own wait has no row.
- **P2, zeros stated** — right diagnosis (`digest.py:1737-1738`, `1742`); the
  `has_reviewer` precedent (prd/98 A3) is the model.
- **P4/P6** — filter before cut, and a flag must discriminate: both right, and P6
  was already accepted once (prd/63 F16).
- **The 404 and "`what_next` as the front door"** — both precedented
  (`digest.py:851-881`, prd/99 §1); only F2's scoping and F6's population need
  fixing.
- **"No change to the state machine or the scoring function"** — right, and
  achievable: every number needed is a projection.
- **Open questions 2 and 3** — the self-calibrated threshold has a precedent
  (`ballcourt.py:2737-2741`); the pair view is correctly deferred.

## Wrong as written

1. "`turn_h` | business hours since the current holder got the ball | the
   ball-court interval" (111) — the clock behind the bug at 25-27.
2. "a 40 h-old review shows `turn_h ≈ 0`, `stuck_h ≈ 40`" (158).
3. "`matched: 2, of: 11`" (96) and "2 of the team's 11 blockers" (98) — at most
   six kinds exist (`what_next.py:846`).
4. "the filter only changes which rows enter the cut" (104-105) — it changes each
   kind's best instance.
5. "`stuck_h` | … | the segment's left boundary" (112) and "`age_h` | … since
   the item was created/opened" (113) — no such PR boundary exists, and
   `age_hours` already means two things (`ballcourt.py:2616-2618` vs
   `aging.py:614-629`).
6. "`owes` over open PRs" (124-125) — contradicts "an assignee of a task" (81-82).
7. "`totals` are the maxima and the sums" (88-89) — one name, two aggregates.
8. "`unobserved: bool` … is replaced by `unobserved_since`" (135-137) — already
   shipped (`ballcourt.py:2684`).
9. "the same payload is what `people` should project" (90-91) — `people` is a
   capped aggregate row; which maxima it keeps is undefined.
10. "`oldest_h`/`median_h` are renamed" (117-119) — prd/100 P4 requires an alias
    and a version; `tests/test_digests.py:681` asserts the current name.
11. "a row that only has `turn_h` says so" (115-116) — a conditional field is a
    second shape; the row already has `waiting_since` and `phase_hours`
    (`ballcourt.py:2722`), so carry both always.
12. "every open PR has a tail" (136) — true because the snapshot is the ingest
    watermark.

## Cost, and the split (question H)

| unit | files | size |
|---|---|---|
| 1. clocks + zeros | `ballcourt.py`, `digest.py` (`people` rows, alias), `query_facts.py` | ~150 lines, 2 test files, no consumer break |
| 2. direction + person scope | `query_facts.py` + `query_registry.py` (prd/96 catalog bump), `app.py`, `digest.py`, `what_next.py`, plugin `tools.js`/`what_next.js`/`client.js` | ~400 lines, 4 test files, one catalog version, one plugin release |
| 3. causes/actions/flags | `what_next.py`, `app/tables.js`, `app/timeline.js`, tests | ~200 lines + UI churn; deferrable |

The proposed cut bundles the riskiest work (new route, payload renames) with what
makes the answer *correct* (the clock), and files the app-touching vocabulary
change under "cleanup". Order 1 → 2 → 3: unit 1 fixes the reported bug with no new
surface, unit 2 is additive, unit 3 is the product decision that should not gate
the question.

## Not verified

- No live store/API call: I cannot say whether the missing name was dropped for
  zero rows or for the top-10 cap, nor what `describe values person` holds; no
  test run, so test claims are from reading the files.
- `rules._episodes` excludes the unobserved tail via `_overlap`'s `measured`
  filter (`rules.py:343-344`); the open cohort (`query_facts.py:229-273`) is the form to reuse.
