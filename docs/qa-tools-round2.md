# QA round 2 — megaspeed tools, v0.43.0

Commit measured: `193bb61` (worktree `qa-tools-2`, branch `qa-tools-2`). Live
server `http://127.0.0.1:8766`, app `v0.43.0`, tenant `demo-tlla`, store snapshot
`2026-11-22T05:00:44Z` (12 days old on the run date). Keys below are scrubbed to
`DEMO-…`, the repo to `DEMO/widget`.

## Verdict

**Ship with caveats.** The three round-1 blockers are live-fixed, and so is every
major in the Resolution table except three partials noted below: `flow?days=2` has
no Δ, an open ticket says "open for N h so far", `epics` is 22 open / 40 done,
`epic`'s rows are the 8 stuck children, `hygiene` is byte-identical at every
window, `people` separates 6 debtors from 32 active, and `reviews` carries rounds
p90 / target / over-target. The fixed numbers agree with the pages
field-for-field. But the layer is not yet trustworthy
for every legal call: a **cold wide `overview` times out at the 5 s plugin cap**,
both entity tools advertise the **same "ticket or epic key" argument** and then
mislead on the entity the model actually passed, `flow` **at its default still
cannot answer Q4/Q6**, the all-time **top lever pairs 504,082.9 h with a 15-story
cohort**, and `reviews`' **merged-only median rounds carries the all-PR n**. Those
are majors, not blockers; the core numbers are right, so a lead can use the tools
with the caveats below.

## What changed since round 1

| round-1 item | status | live evidence |
|---|---|---|
| B1 `flow` Δ from a null current window | **still fixed** | `flow?days=2`: no Δ kpis; gap `current window has 0 merged PRs; previous window has 5; minimum 5` |
| B2 open ticket "took N h to done" | **still fixed** | open ticket: "The ticket is open for 24 h so far … No completed cycle yet."; Done ticket: "took 275.09 h from created to done" |
| B3 71 "open" epics | **still fixed** | 22 open / 40 done / 6 won't-do / 3 duplicate; open-only rows, `rows_total 22` |
| M1 constraint without a verdict | **still fixed** | `overview?days=2`: "No verdict is available … only 2 completed stories … so no constraint is named." |
| M2 window stated | **fixed; two edges** | every answer ends `Window: …`; but `sprint`/`ticket`/`epic` say "Window: all time" for non-windowed entities (sprint contradicts "day 10 of 15"), and `days=3650` labels `all` while the answer says "the last 3650 days" |
| M3 `epic` rows = stuck population | **still fixed** | `rows_total 8`; recomputed stuck set = 8; top 6 rows are the 6 oldest, exactly the recomputed set |
| M4 people debtors vs active, mean WIP | **answer fixed; description not** | "6 people owing … 32 active … mean concurrent WIP"; the live `people` description still ends "open PRs" while rows carry `wip` (mean), not an open count |
| M5 unassigned 40 h wait | **still fixed** | kpi `unassigned wait 40 h n=5`; sentence names it as longer than any assigned wait |
| M6 hygiene ignored days | **still fixed** | 2,820 B byte-identical at `days=1,2,7,14,28,90,365,3650,omitted`; window `{days:null,label:"store"}` and "Window: store-wide." |
| M7 label partition | **still fixed** | review 6740 + admin 2100 + bot 1821 + ci 2277 = 12,938 considered; `unclassified 6199` separate; matches `/api/insights.comment_tax` |
| M8 hygiene `rows_total` mixed | **still fixed** | 21 rows shown, `rows_total 21`, per-kind totals in kpis |
| M9 p85 promised | **fixed in docs** | description says p90; payload has `first review p90 4.03`, no p85 |
| M10 worklog per person | **fixed in docs** | description says "per-story outliers … does not break logging down by individual" |
| M11 rounds distribution | **fixed; new n bug** | p90 6, target 2, 682 over target; but `median rounds` is merged-only and carries the all-PR n (finding below) |
| M12 sprint identity | **still fixed** | `sprint no 353`, `sprint id 18568`, answer "Sprint S353"; closed sprint 15123 answers "Sprint S346" |
| M13 API error body | **plugin fixed; entity hint still absent** | `unknown sprint 18000 (HTTP 404)`, `sprint id 'S353' is not a number (HTTP 400)` + `valid:`; a **story key to `epic`** still returns "unknown epic" (the store holds it as a story) |
| M14 bench omitted ticket | **still fixed** | with `MEGASPEED_EPIC=DEMO-52121`: 24/24, ticket resolves to DEMO-57507 (Done ticket named by hygiene), largest 2,820 B |
| M15 no Δ efficiency / answer | **partial** | `flow?days=28`: Δ efficiency +1.3 % n=80 present, answer names cycle Δ but not efficiency; `flow({})` (the bench's Q4/Q6 call) still has **no Δ at all** |
| M16 raw crossed tenants | **still fixed** | configured tenant overrides; with none configured a `tenant` query is refused **before the network** (stub fetch count 0) |
| m1 `epics?days=1` empty-store wording | **still fixed** | "No epic changed in this window; 71 exist in the store." |
| n1 `days=0` label | **fixed** | direct API: `{days:0.0,label:"0 days"}`; the plugin schema blocks 0 |
| n2 "storiey" | **fixed** | digest normalises it; not seen in any answer |
| m4 repo slug in `reviews` rows | **open** | rows still carry `DEMO/widget#11091`-style ids |
| n4 titles skipped/duplicates | **fixed** | `titles {rows:111, skipped:2, duplicates:1, age_h:0}` when titles attach |
| n5 byte re-serialisation | **accepted** | JSON normalisation only; determinism check: 6/6 identical |

Known and still open, deliberately: `reviews({days:1})` → HTTP 503 `store read
failed` inside the analysis layer (the schema's minimum is 1, so this is a legal
call); `raw` fetches an over-cap body before refusing it; `days=0` is "0 days".

## Method

- Read `prd/95-megaspeed-agent-tool.md`, `docs/qa-tools.md` (including the
  Resolution table), `server/digest.py`, `server/app.py` digest routes, the plugin
  `lib/{client,tools,titles,register}.js`, `bench.mjs`, and `STATE.md` v0.43.0.
- Called the **real subject** two ways: the session's `tools.megaspeed.*` through
  Code Mode (for schema/edge behaviour) and the plugin's own exported `catalog()`
  (for the matrix and byte counts), both against the live server.
- Wrote five throwaway programs under `/tmp/opencode/qa2/`:
  - `collect.mjs` — 9 windows (`1,2,7,14,28,90,365,3650,omitted`) × 7 day tools =
    63 calls, plus 9 entity calls (3 tickets × ticket/epic, 3 sprints) = **72
    calls**; snapshots in `matrix.json` / `extra.json`.
  - `invariants.py` — the envelope checker over all 72 payloads.
  - `titles-test.mjs` — a temp catalogue with 111 long titles (190 chars), a
    5,000-char title, a malformed header, and a missing file.
  - `raw-test.mjs` — live over-cap paths plus a stub `fetch` counter for
    pre-network refusals.
  - `cost.mjs` — a 6-tool "state of the project" read, 10 concurrent calls,
    determinism, and warm wide windows.
- Cross-checked 10 numbers against `/api/epics`, `/api/epic/{key}`,
  `/api/delivery`, `/api/queues`, `/api/insights`, `/api/sprint/{id}`,
  `/api/verdict`, and `/api/trend`.
- Read-only: no code change in the main checkout, no service restart/stop, no
  store write, no global config edit. Only `/tmp` and this report file.
- Node 24.22.2. Plugin tests **31/31 pass** (`node --test test/*.test.mjs`).

## Invariant results

**Matrix: 72 calls (63 day-tool + 9 entity). Parsed OK: 68. Failed calls: 4**
(`reviews days=1` 503; three intentional invalid-entity probes:
`epic(DEMO-347)`, `epic(DEMO-59919)` — a story — and `sprint(18000)`). Checker:
`/tmp/opencode/qa2/invariants.py`, output `/tmp/opencode/qa2/invariants.json`.

**150 raw flags.** After grouping, **12 hard** and **138 one semantic pattern**:

| invariant | flags | windows / kpis | verdict |
|---|---|---|---|
| envelope keys exact and typed | **0** | all | pass |
| `as_of` ISO, tenant, hours_mode, window shape | **0** | all | pass |
| `rows_total ≥ len(rows)`, top-N respected | **0** | all | pass (overview ≤3, flow/epics/people ≤10, reviews/worklog/epic/sprint ≤6, hygiene ≤24) |
| every answer number backed by kpis/rows/window | **0** | all 68 parsed payloads | pass (keys and `p85`/`p90`/`S353` excluded from token parsing) |
| every answer % backed by a `%` kpi | **0** | all | pass |
| `window.label` matches `window.days` | **0** | all | pass (hygiene's `store` handled) |
| **`label:"all"` while `days:3650`; answer says "last 3650 days"** | **6** | overview, flow, epics, people, reviews, worklog @3650 | minor: two different statements of the same window |
| **`kpi.n` is the parent population** | **138** | 23 labels; e.g. `open epics 22 n=71`, `merged but open 1 n=2320`, `label review 6740 n=12938`, `PRs over target 682 n=2574`, `stuck stories 8 n=15` | semantic: all are honest denominators except the `median rounds` case below; the envelope doc says `n` is "the population it was measured over" but a model can read `open epics (n=71)` as "22 of 71 open epics" |
| **kpi null with `n>0`, no gap/caveat reason** | **3** | overview @7 and @14 `rolled yield null n=2 / n=9`; reviews @2 `median rounds null n=4` | minor for the yield; **major** for median rounds (population mismatch, finding M-5) |
| **kpi value 0 with `n=0`** | **3** | flow @1/@2 `largest wait share 0 % n=0`; worklog @1 `logged late 0 % n=0` | minor: a percentage with no population; flow's own rows still show n=1–2 |

The 138 denominator flags are one pattern, not 138 bugs. The two worth acting on
are the brief's own example (`open epics` n is the total) and the true mismatch:
`reviews.median rounds` at `days=2/7` uses `median_rounds_merged` but `n =
rounds.n` — 0 merged PRs yet n=4, 9 merged yet n=16. That is a misread population
and is filed as a major.

Answer/window integrity is otherwise clean: no answer quoted a number absent from
kpis/rows/window, no `%` was unbacked, no `rows_total < len(rows)`, no tool exceeded
its top-N, and no envelope key was missing or untyped.

### Selected hard-violation evidence

```json
// overview?days=7  (page: yield.n 2, rolled null, rolled_reason "2 deliveries — too few for a rate (minimum 10)")
{"label":"rolled yield","value":null,"unit":"%","n":2}
// gaps: constraint, target_end, links, assignee, titles   <-- no yield reason

// reviews?days=2  (page: median_rounds_merged null, rounds.n 4, cycle.n 0)
{"label":"median rounds","value":null,"unit":"rounds","n":4}

// flow?days=2  (rows: created_ready n=2, ready_sprint n=2; all hours 0)
{"label":"largest wait share","value":0,"unit":"%","n":0}

// worklog?days=1  (answer: "The window has no worklog events")
{"label":"logged late","value":0,"unit":"%","n":0}
```

## Answer verdicts

Judged as a model consuming the JSON, all-time unless stated. Quotes are exact
(after key scrubbing).

### Q1 — "How is the project doing — what's the constraint?" (`overview`)

> "The constraint is Approval gate: 62.07 h owed now across 5 open stories, plus a
> 13244.75 h historical tail across 1143 completed stories; the top lever is
> sprint-on-time at 504082.9 h. Window: all time."

**Partial.** The constraint and the live/tail split are correct and the window is
stated. The appended lever is not: 504,082.9 h is
`/api/insights.metrics.sprint_delivery.late_hours` over **3,562 stories / 99
sprints**, while the row's cohort is the worst sprint S4958 with `n:15`. The
sentence drops the cohort and the n, so it reads as a 15-story opportunity worth
57.5 years. This was noted in round 1's Q1 prose but never entered the Resolution
table; it is still live (finding M-4).

### Q3 — "What's our cycle time, and where's the tail?" (`flow`)

> "Cycle is 2.95 h median and 16 h p85 over 2393 merged PRs; 328 sit past p85 and
> their queue is mostly review (95.3% of their waiting); the largest story segment
> is created → ready at 39% of measured story time. Window: all time."

**Answerable.** Median, p85, n, tail count, tail share and the largest segment all
appear in kpis/rows; the caveat names the merged-PR-only population and censoring.
The tail is not listable, but the question asks "where", and review is named.

### Q7 — "How is that epic doing?" (`epic DEMO-52121`)

> "16 of 31 stories and 34 of 61 points are done; 8 open stories are past their
> segment median, the oldest stuck 539.26 h in created_ready. Window: all time."

**Answerable.** Stories/points match `/api/epic`; recomputed stuck set = 8 and the
6 rows are its 6 oldest children; `rows_total 8`; target is named as a gap. The
`why` column is `answer_kind` ("unmeasurable"/"partial"), not a reason, but the
segment/age/owner are there.

### Q10 — "Which epic should I look at first?" (`epics`)

> "71 epics in this window: 22 open, 40 done, 6 won't-do and 3 duplicate; 22 open
> epics have no target window; DEMO-52121 carries the most open points (27) with
> its oldest wait at 539.26 h. Window: all time."

**Answerable.** State split, open-only ranking and top row match `/api/epics`; the
caveat's claim that this is "the portfolio table's own order" is false — the page
is alphabetical (`DEMO-1010, DEMO-11308, DEMO-12350, …`) and the digest re-ranks
by open points × oldest wait. The re-rank is sensible; the caveat is copy.

### Q13 — "How is the sprint going — will it land?" (`sprint`)

> "Sprint S353 is day 10 of 15: 2 of 33 committed stories are done and 39 of 41
> in-sprint stories are at risk (56 points, from 33 committed + 8 adopted).
> Window: all time."

**Answerable, one bad clause.** Identity, clock, committed/adopted/done/at-risk
and points all match `/api/sprint/18568`. But "Window: all time" is wrong for a
sprint that is day 10 of 15; and the forecast refusal is in `caveats`/`gaps`, not
in the sentence, so a model reading only the answer does not see "will it land"
was refused.

### Q17 — "Who owes reviews now, and how old are they?" (`people`)

> "3 PRs are owed across 8 review slots by 6 people; 32 people are active in the
> window and the oldest assigned review wait is 0 h. The longest open-PR wait with
> no pending reviewer is 40 h, longer than any assigned wait. MaRa carries the
> highest mean concurrent WIP (0.75 on average). Window: all time."

**Answerable.** 3 PRs / 8 slots / 6 debtors match `/api/delivery`; the 40 h
unassigned wait is now visible; 0.75 is `/api/queues.mean_wip` for MaRa. The queue
counts are current ("now"), not windowed, so "Window: all time" applies only to the
WIP series; a careful reader sees that from the answer.

### Q19 — "Is our review process healthy?" (`reviews`)

> "First human review waits 0.15 h median over 2496 PRs; 748 PRs are over the size
> cap and an extra round costs about 3.1 h. The p90 PR has 6 review rounds against
> a target of 2; 682 PRs exceed the target. Window: all time."

**Answerable.** First-review median, large-PR count, marginal cost, rounds p90,
target and over-target count are all present and match `/api/insights`. The answer
gives a lead enough to judge (p90 6 vs target 2) without inventing a verdict.

### Q20 — "How fast is the first human review, honestly?" (`reviews`)

> Same payload: "First human review waits 0.15 h median over 2496 PRs …"

**Partial.** The honest tail is `first review p90 4.03 h` in kpis, but the sentence
states only the 0.15 h median. A model reading only `answer` will say "9 minutes"
and hide the 27× tail; it has to read kpis to answer the question as asked. The
prd/95 correction (p90, not p85) is documented; the sentence was not updated.

### Q22 — "Is anyone's logging trustworthy?" (`worklog`)

> "21299.58 h were logged against 11406.44 h of visible PR work, and 6.2% of 14368
> worklogs were a week late. Window: all time."

**Partial.** The aggregate is correct and the window is stated, but the question is
per person and the payload is per story: rows are `{key, logged_h, logs, late,
delay_d}` and the description now says so. A model cannot name a person from this
tool; the only way is raw events.

### Q23 — "Why is DEMO-347 late?" (`ticket`)

Done ticket (`DEMO-57507`, Done with one open PR):

> "The ticket took 275.09 h from created to done; most went to ready → sprint
> (110.77 h, 40.3% of measured). Window: all time."

Open ticket (`DEMO-59919`):

> "The ticket is open for 24 h so far; most measured time has gone to created →
> ready (22.01 h, 91.7% of measured). No completed cycle yet. Window: all time."

**Answerable for stories; not for an epic key.** Both sentences now match the
censoring truth; the Done ticket's caveat adds "PR still open … not a shipped
change". Passing an epic key returns "The store cannot decompose this ticket" while
the caveat says it is an epic — see M-2. There is no target (`target_end` gap), so
"late" itself is not knowable; the payload says so.

### Q24 — "What's inconsistent in the data?" (`hygiene`)

> "Store-wide, 1 Done ticket has an open PR, 12 are Done with only unmerged PRs and
> 1139 stories have no PR at all; 10977 boundaries are missing across 12 kinds. The
> rows list the first few of each story list plus every boundary kind. Window:
> store-wide."

**Answerable.** The four counts, the store-wide window and the per-kind boundary
rows are honest; `missing_boundaries` sums to 10,977 and the label kpis partition
12,938. The label partition is not in the sentence (only kpis), and `label review
6740` exceeds `classified threads 6739` — two axes, but the payload never explains
that one line. The rows sentence is true at default, false under long titles (M-7).

## Findings

New defects, plus the three round-1 Resolution claims that do not survive a live
re-run (marked *residual*); no finding that is actually fixed is re-reported.
Round-1 residuals are proven live, not inferred.

### MAJOR — M-1: a cold wide `overview` times out at the plugin's 5 s cap

- **Repro**: `tools.megaspeed.overview({days:555})` on a window the server has not
  cached yet (the live plugin has no `timeoutMs` option, so the default 5,000 ms
  applies).
- **Expected**: the digest answers, or the tool says it is slow and to retry.
- **Actual**: first call `{"ok":false,"error":"timed out after 5000 ms","hint":"Is
  the megaspeed server running on the configured url?"}` after **5,002 ms**; the
  immediate retry succeeds in **2,477 ms** with the real answer. The hint blames a
  stopped server.
- **Evidence**:
  ```
  555  5002 ms  {"ok":false,"error":"timed out after 5000 ms"}
  555  2477 ms  {"ok":true,"answer":"The constraint is Approval gate …"}
  ```
  Cold server timings with a 12 s client: `days=400` 4,799 ms, `days=500` 5,584 ms,
  `days=700` 7,048 ms; warm 700: 731/593 ms. The matrix's first `overview?days=365`
  was 4,676 ms; warm repeats 452–579 ms. The cost is the first `/api/insights` per
  window (the policy lab), and the plugin's timeout is below it.
- **Component**: plugin `DEFAULT_TIMEOUT_MS` / `failure()` hint (and the digest's
  cold analysis).

### MAJOR — M-2: both entity tools advertise the same "ticket or epic key" argument

- **Repro**: `tools.megaspeed.epic({key:"DEMO-59919"})` (a story) and
  `tools.megaspeed.ticket({key:"DEMO-52121"})` (an epic).
- **Expected**: the argument description distinguishes a story from an epic, and
  a wrong entity gets "… is a story; use ticket" / "… is an epic; use epic".
- **Actual**: both `key` schemas say *"A ticket or epic key, e.g. DEMO-12345."*
  (the same `keySchema` object). `epic` on a live story returns
  `{"ok":false,"error":"unknown epic DEMO-59919 (HTTP 404)","hint":"The store does
  not hold that object; check the key or window."}` — the store does hold it, as a
  story. `ticket` on a live epic returns an `ok:true` payload whose answer is
  "The store cannot decompose this ticket: no segment has both boundaries." and
  whose first caveat says it is an epic. A model following the argument description
  is led into both wrong calls.
- **Evidence**:
  ```
  epic:   key schema description: "A ticket or epic key, e.g. DEMO-12345."
  ticket: key schema description: "A ticket or epic key, e.g. DEMO-12345."
  epic(DEMO-59919)  -> unknown epic DEMO-59919 (HTTP 404)
  ticket(DEMO-52121)-> ok:true, "The store cannot decompose this ticket …"
  ```
  The page endpoint's own hint ("an epic is an EPIC object, or a key that child
  stories name as their epic; this key is neither in this dataset") is dropped by
  the digest 404 body; the plugin's fallback hint is then generic.
- **Component**: plugin (`keySchema` shared by `epic`/`ticket`) + digest 404 body.

### MAJOR — M-3: `flow` at its default still cannot answer Q4/Q6 (M15 residual)

- **Repro**: `tools.megaspeed.flow({})` — the call the bench makes for Q4 "Is flow
  efficiency improving?" and Q6 "What changed this week?".
- **Expected**: a delta against a previous period, or a sentence saying "pass
  `days` for a delta" (round 1's M15 asked for either).
- **Actual**: all-time payload with no Δ kpis at all; `gaps[0] =
  {"field":"flow.delta","why":"current window has 2393 merged PRs; previous window
  has 0; minimum 5"}`; the answer is the point estimate only. At `days=28` the Δ
  kpis exist (`Δ flow efficiency +1.3 % n=80`, `Δ cycle median -1.48 h`), but the
  answer names only the cycle movement, not the efficiency movement Q4 asks about.
  The bench still counts both default calls as passed because the answer cites a
  number.
- **Evidence**:
  ```
  flow {}          kpis: no "Δ" labels; gap flow.delta (previous 0)
  flow {days:28}   kpis: Δ cycle median -1.48, Δ p85 -11.16, Δ efficiency +1.3 n=80,
                          Δ review rounds +0.28, Δ WIP -18
                   answer: "… the cycle median moved -1.48 h and p85 moved -11.16 h."
  ```
- **Component**: digest `flow` (default/answer) + tool descriptions; bench
  semantic rule (see m-8).

### MAJOR — M-4: `overview`'s top lever pairs a 3,562-story total with a 15-story cohort

- **Repro**: `tools.megaspeed.overview({})` (all time).
- **Expected**: the lever's hours and its population are the same cohort, or the
  sentence says which cohort the hours cover.
- **Actual**: answer "the top lever is sprint-on-time at 504082.9 h"; row
  `{"id":"sprint-on-time","label":"S4958 delivered 0 of 15 stories (0%) …",
  "hours":504082.9,"n":15}`. The page's `sprint_delivery` says `late_hours
  504082.94` over `stories 3562` / `closed_sprints 99`; `worst` is S4958 with
  `stories 15`. The hours are the whole sprint layer; `n` is one sprint. 504,082.9 h
  is 57.5 years.
- **Evidence**:
  ```
  /api/insights.metrics.sprint_delivery:
    late_hours 504082.94, stories 3562, closed_sprints 99
    worst.stories 15, worst.sprint_no 276
  digest row: hours 504082.9, n 15
  digest answer: "… the top lever is sprint-on-time at 504082.9 h."
  ```
  This is the round-1 Q1 prose observation, never in the Resolution table; it is
  now measured against the page's own population fields.
- **Component**: digest `overview` (rows from `suggestions[].impact_hours/sample`)
  + `analysis/rules.py` (`sprint-on-time` impact = `sd["late_hours"]`, sample =
  `committed`).

### MAJOR — M-5: `reviews`' `median rounds` is merged-only but carries the all-PR n

- **Repro**: `tools.megaspeed.reviews({days:7})` and `{days:2}`.
- **Expected**: `n` is the population of the median (merged PRs), or the label says
  it mixes populations.
- **Actual**: `median rounds = 2` at `days=7` where `/api/insights` has
  `median_rounds_merged 2.0`, `rounds.n 16`, `cycle_time.n 9`; so the median is over
  9 merged PRs but `n=16` (all PRs with review activity). At `days=2`:
  `median rounds = null` with `n=4`, while there are **0** merged PRs (`cycle_time.n
  0`); the page's `median_rounds_merged` is null for the same reason. A model reads
  "null over 4 PRs", which is not the population of the metric.
- **Evidence**:
  ```
  reviews?days=7  kpi {"label":"median rounds","value":2,"n":16}
  /api/insights?days=7  median_rounds_merged 2.0, rework_loops.n 16, cycle_time.n 9
  reviews?days=2  kpi {"label":"median rounds","value":null,"n":4}
  /api/insights?days=2  median_rounds_merged null, rework_loops.n 4, cycle_time.n 0
  ```
- **Component**: digest `reviews` (`_k("median rounds", …, rounds.get("n"))`
  should use the merged population; the p90/over-target rows legitimately use
  `rounds.n`).

### MINOR — m-1: the `epics` rank caveat names the wrong order

- **Repro**: `epics({})`; compare `/api/epics` row order.
- **Expected**: "rank = open points × oldest wait" (the digest re-ranks).
- **Actual**: caveat says "… the portfolio table's own order"; the page is
  alphabetical (`DEMO-1010, DEMO-11308, DEMO-12350, …`), and the digest's first row
  (`DEMO-52121`) is not the page's first row. The ranking itself is correct.
- **Component**: digest `epics` caveat copy.

### MINOR — m-2: `flow`/`worklog` report 0 % where there is no population

- **Repro**: `flow({days:1})`, `flow({days:2})`, `worklog({days:1})`.
- **Expected**: `null`/omitted with the empty population, or n>0.
- **Actual**: flow `largest wait share 0 % n=0` at days 1 and 2 (its own rows show
  n=2); worklog `logged late 0 % n=0` at days=1. The answers say there are no
  events, so the sentence is honest; the kpi is not.
- **Component**: digest `flow` (`largest_entry` is empty when all shares are 0)
  and `worklog`.

### MINOR — m-3: `overview`'s rolled-yield null has no reason at days=7/14

- **Repro**: `overview({days:7})`, `overview({days:14})`.
- **Expected**: the page's `rolled_reason` ("2 deliveries — too few for a rate
  (minimum 10)") in a gap or caveat.
- **Actual**: `rolled yield null n=2` / `n=9`; gaps are constraint/target/links/
  assignee/titles; no yield reason. A model can see the null but not why.
- **Component**: digest `overview` (`yield_block.rolled_reason` not carried).

### MINOR — m-4: `sprint` says "Window: all time" for a sprint

- **Repro**: `sprint({})` / `sprint({id:"18568"})`.
- **Expected**: a sprint scope word ("this sprint") or no window clause.
- **Actual**: answer ends "Window: all time." while it is "day 10 of 15"; envelope
  `window:{days:null,label:"all"}`. `ticket`/`epic` also say "all time", which is
  defensible for a lifetime entity; the sprint one contradicts the sentence.
- **Component**: digest `sprint` `_scope_phrase(days=None)`.

### MINOR — m-5: `ticket`'s description promises fields the payload does not return

- **Repro**: `ticket({key:DEMO-57507})`; compare the description.
- **Expected**: "its PRs and review rounds, first human review" → at least a
  first-review kpi/row.
- **Actual**: kpis are cycle/open-for, segments measured, PRs, open PRs,
  efficiency, largest segment/share; rows are segments. No first-human-review
  field and no review-rounds count (only a `review_rounds` segment if measured).
- **Component**: plugin `ticket` description / digest `ticket`.

### MINOR — m-6: `people`'s description still says "open PRs" (M4 residual)

- **Repro**: read the live `people` description; `people({})` rows.
- **Expected**: "mean concurrent WIP" (the answer already says it).
- **Actual**: description ends "… review load, open PRs"; rows expose `wip`
  (mean) and `stories`, no open-PR count. A model asking for a count gets a mean.
- **Component**: plugin `people` description.

### MINOR — m-7: the titles 4 KB edge drops rows without a caveat and overcounts titles

- **Repro**: temp catalogue with `titles_csv`; 190-char titles for 111 keys.
- **Expected**: titles attach, the row budget is respected, and the metadata
  matches what is visible; the answer remains true.
- **Actual**:
  - `epics`: **4,064 B**, rows **8 of 22**, `rows_dropped:2`, `truncated:true`,
    `titles.attached:10`, **8** visible titled rows. The metadata counts the two
    dropped titles.
  - `hygiene`: **3,951 B**, rows **7 of 21**, `rows_dropped:14`, attached 9,
    visible 7. The 7 rows are 1 merged_open + 4 closed_unmerged + 2 no_pr; **zero
    boundary rows**, yet the answer still says "The rows list the first few of each
    story list plus every boundary kind."
  - One 5,000-char title makes `epic` fail outright: `{"ok":false,"error":"digest
    is 6471 bytes after trimming rows","hint":"Ask for a narrower window or use
    /raw for this route."}` — no answer/kpis at all. `epics` returns 0 rows,
    `rows_dropped:10`, `titles.attached:1`, no visible title.
  - Malformed header → gap `titles_csv: "header must be key,summary,issuetype"`;
    missing file → gap `titles_csv: "titles_csv not found (…)";` pass.
  - `skipped:2`, `duplicates:1`, `age_h:0`, `rows:111` are reported when titles
    attach; pass.
- **Component**: plugin `fitRows`/`attachTitles` (no caveat, attached counted
  before trimming) and digest `hygiene`'s rows sentence.

### MINOR — m-8: the bench still has coverage and semantics blind spots

- **Repro**: `node bench.mjs` without `MEGASPEED_EPIC`, then with it.
- **Expected**: the 24-question suite either executes all 24 or fails the missing
  four.
- **Actual**: default run prints "answered 20/20 PRD questions · raw ok · failed 0"
  and exits 0 with 4 `epic` questions skipped; only `MEGASPEED_EPIC=DEMO-52121`
  gives 24/24. The semantic rule is `citesValue`: any number in the answer that
  equals any kpi/row value passes. A synthetic
  `{"answer":"Bananas are 71 metres long and the constraint is a fruit.",
  "kpis":[{"label":"epics","value":71,…}]}` passes (replicated from `bench.mjs`).
  It does not check that the sentence names the asked concept.
- **Component**: `bench.mjs` (epic skip, `citesValue`).

### MINOR — m-9: `as_of` freshness never reaches the answer

- **Repro**: any payload; `as_of` 2026-11-22, run date 2026-12-04.
- **Expected**: "the last 28 days" says "as of 22 Nov" (or a caveat), since the
  data is 12 days old.
- **Actual**: only `hygiene` carries `snapshot age 12 d`; every other answer says
  "the last N days" / "all time" with no age. `as_of` is in the envelope, so it is
  discoverable, but a model reading only the sentence will date the window to
  today.
- **Component**: digest answer copy (and the snapshot age is a page-level fact).

### MINOR — m-10: the entry schema is not closed at the real tool surface

- **Repro**: the real `tools.megaspeed.*`.
- **Expected**: `additionalProperties:false`, `type:string`, `pattern` enforced as
  the PRD says.
- **Actual**: `flow({days:"7"})` is coerced and succeeds; `flow({days:null})`
  succeeds as all-time; `flow({days:7, foo:1})` succeeds (extra ignored);
  `sprint({id:"S353"})` passes the pattern and reaches the server (which returns a
  good 400); `epic({key:123})` is coerced to "123"; `ticket({key:null})` becomes
  `/api/digest/ticket/` → `{"error":"Not Found (HTTP 404)","hint":"The store does
  not hold that object…"}`, which is opaque. Range/type errors for
  `days:0/-1/1e9/1.5` are caught with a helpful message.
- **Component**: OpenCode argument validation / the plugin's schema assumptions.

### NIT — n-1: singular/plural grammar in three answers

- `overview({days:1})`: "only **1 completed stories**, below the minimum…"
- `flow({days:7})`: "**1 sit** past p85 and their queue…"
- `worklog({days:2})`: "**1 h were** logged against 0 h … 0 % of **1 worklogs**
  were a week late."
- **Component**: digest `overview`/`flow`/`worklog` answer builders (`_things`
  exists but is not used here).

### NIT — n-2: `serverFailure` joins `valid` and the server hint without a break

- `raw({path:"/api/health?x=1"})` → hint
  `"valid: tenant every parameter is either honoured or rejected; nothing is
  silently ignored"`. The server sends `valid:["tenant"]` and a separate `hint`;
  the plugin prints them with one space.
- **Component**: plugin `serverFailure`.

### NIT — n-3: `raw` refuses a trailing slash that a model may naturally add

- `raw({path:"/api/health/"})` → "path \"/api/health/\" is not an allowlisted GET
  /api/… path". `/api/health#` (hash stripped) and `/api/health?x=1` (server 400)
  behave correctly; `//api/health` is refused. The error is clear, but the
  allowlist is stricter than the "GET one /api/… path" description.
- **Component**: plugin `rawPath` regex.

### NIT — n-4: `Δ flow efficiency` is percentage points but labelled `%`

- `flow?days=28`: `Δ flow efficiency +1.3 % n=80` is 1.3 **points**
  (68.95 % − 67.68 %); a reader can take it as +1.3 % relative. The recomputation
  confirms points.
- **Component**: digest `flow` kpi unit / answer copy.

## Cost and concurrency

Six-tool "state of the project" read (`overview+flow(28)+epics+sprint+people+hygiene`):

| | bytes | ms |
|---|---|---|
| sequential | **13,572** | **2,009** |
| same six, concurrent | 13,572 | 1,842 (wall) |
| ten concurrent (flow/epics/sprint/people/reviews ×2) | — | 10/10 ok, 402–1,787 ms, wall 1,787 ms |

Largest single payload 2,820 B (hygiene, every window); flow 28 d 2,665 B; sprint
2,248 B; epics 2,157 B; people 2,046 B; reviews 1,729 B; overview all-time 1,636 B.
All inside the 4,096 B digest cap; the raw cap is 64 KB.

Determinism (same call twice, byte SHA-1): overview 28 d, flow 28 d, hygiene,
people 7 d, sprint, epic DEMO-52121 — **6/6 identical**, same byte counts.

Warm wide-window latency (3 repeats): overview 28/90/365/3650 =
280–422 / 324–336 / 452–579 / 893–1,056 ms; flow 182–209 / 204–229 / 318–325 /
745–873 ms; people 121–151 / 141–151 / 219–227 / 521–544 ms; reviews 21–33 / 34–40 /
55–56 / 109–121 ms. The cliff is **cold** `overview`, not the window size per se:
a fresh window costs 2.8–7.0 s on the server (M-1), and the plugin's 5 s cap cuts
the tail.

`raw` context is protected but the server still does the work: `/api/insights`
1,118,313 B in 1,151 ms, `/api/sprints` 2,214,956 B in 255 ms, `/api/queues`
691,206 B in 476 ms, `/api/epic/DEMO-52121` 87,637 B in 20 ms — each fetched, then
refused with a 159 B error. Under-cap: `/api/epics?days=28` 2,514 B, `/api/delivery`
17,389 B, `/api/blocking` 2,360 B.

## Cross-surface agreement

Independently recomputed from the page endpoints (not from the digest code path):

| number | digest | page | result |
|---|---|---|---|
| epic states | 22 open / 40 done / 6 won't-do / 3 duplicate | `/api/epics` same | agree |
| epic stuck list | 8, top 6 (539.26, 288, 256.37, 51.27, 16, 8) | recomputed 8 censored children ≥ segment median, same 6 | agree |
| people debtors / slots / unassigned | 6 / 8 / 40 h | `/api/delivery` 6 people, 8 slots, max unassigned 40.0 | agree |
| hygiene label partition | 6740+2100+1821+2277 = 12,938 | `/api/insights.comment_tax` same; `unclassified` 6199 | agree |
| sprint at risk | 39 of 41, 56 pts | `/api/sprint/18568` 39 / 41 / 56 | agree |
| flow Δ efficiency | +1.3 %, n=80 | `/api/trend` weekly working/elapsed: 68.95 % (n=86) vs 67.68 % (n=80) → +1.28 pp | agree |
| flow 28 d cycle/efficiency | 6.18 / 20.84 h n=77; 69 % n=86 | `/api/insights?days=28` 6.18 / 20.84 / 77; 0.6896 / 86 | agree |
| epics 28 d state split | 11 (10 open/1 done) | `/api/epics?days=28` 11 (10/1) | agree |
| missing boundaries | 10,977 / 12 kinds | `/api/insights.waiting_time_decomposition` sum 10,977 | agree |
| MaRa's mean WIP | 0.75 | `/api/queues.mean_wip` 0.75 (485 items) | agree |

The flow Δ cycle median/p85 (−1.48 / −11.16 h) is **not** independently recomputable
from a page: `/api/insights` has no previous-window endpoint, and
`/api/trend/compare` compares items created before/after a split (a different
population; it gave p50 7.63 → 5.77, diff −1.86, with n 70/68). Only the current
6.18/20.84 pair is page-confirmed.

## Catalogue fit

From the live descriptions alone, would a model pick the right tool for the 24 PRD
questions?

| Q | tool a model would pick | verdict |
|---|---|---|
| Q1 constraint | `overview` | yes (constraint); appended lever misleading (M-4) |
| Q2 one thing | `overview` | yes in shape; same lever population problem |
| Q3 cycle + tail | `flow` | yes |
| Q4 efficiency improving | `flow` | **no at default**; yes with `days=28` (M-3) |
| Q5 review vs work | `flow` | yes ("where the waiting happens", rows) |
| Q6 what changed | `flow` | **no at default**; yes with `days=28` (M-3) |
| Q7 epic doing | `epic` | yes |
| Q8 stuck + owner | `epic` | yes (rows, `rows_total 8`) |
| Q9 where time went | `epic` | yes (segment totals) |
| Q10 epic first | `epics` | yes (open-only rank) |
| Q11 unplannable | `epics` | yes (target boolean, 22 unplannable) |
| Q12 dependencies | `epic` | yes as a refusal (`links` gap) |
| Q13 sprint landing | `sprint` | yes (forecast refusal in caveats) |
| Q14 planned vs creep | `sprint` | **partial**: committed/adopted counts, no adoption dates |
| Q15 who overloaded | `sprint`/`people` | **no tool**: per-owner sprint load is not aggregated; sprint rows are 6 of 39 at-risk items |
| Q16 carry in/out | `sprint` | **partial**: 18/39 counts; no first sprint per carry-in, no full carry-out segment list (the 6 rows are at-risk, not carry-out) |
| Q17 who owes reviews | `people` | yes (6 debtors, waits, unassigned 40 h) |
| Q18 most WIP | `people` | yes (mean WIP); description still says "open PRs" (m-6) |
| Q19 review health | `reviews` | yes (p90/target/over-target) |
| Q20 first review honestly | `reviews` | yes data (p90); answer sentence omits the tail |
| Q21 big PRs | `reviews` | yes (large rows, per-round cost) |
| Q22 logging trustworthy | `worklog` | **partial**: per-story, not per person; description says so |
| Q23 why late | `ticket` | yes for a story; epic key misleads (M-2); target is a data gap |
| Q24 inconsistent data | `hygiene` | yes (four counts + labels in kpis) |

Remaining **no-tool** vs **data-gap**:

- **No tool**: Q15 per-owner sprint load (the data is in `/api/sprint/{id}.stories`,
  not in the 4 KB digest); Q16's carry-in first sprint and full carry-out segments
  (`/api/sprint/{id}.carry_over` is 195 KB, over the raw cap); "Who reviewed
  DEMO-51788?" (ticket has PRs, not reviewers); "What did we ship last week?" (flow
  gives a count, not the list); "Who has been slow over time?" (per-reviewer
  medians live in the 1.1 MB insights, over the raw cap); "Which epic owns this
  story?" (digest ticket omits `epic_key`).
- **Data gap**: Q11/Q12 targets and links (named in every `gaps`); Q23 target_end;
  Q14 adoption dates (not in the digest); Q22 per-person logging (no aggregate in
  the payload).

`raw` is still a real answer for `/api/blocking` (2.4 KB) and `/api/delivery`
(17.4 KB), and a trap for `/api/insights` (1.1 MB), `/api/sprints` (2.2 MB),
`/api/queues` (691 KB), `/api/epic/{key}` (87 KB), `/api/objects`: each is fetched
before the 64 KB cap refuses it. The hint ("add a window/repo filter") does not help
`/api/epic/{key}`.

## Not tested

- No store write, no restart, no cache invalidation; all cold numbers are the first
  call for a new window, not a controlled cold/warm A/B.
- No pytest run (read-only QA); the plugin's 31 node tests pass.
- One tenant only; no alternate-store read.
- Titles: no BOM+CRLF, non-UTF-8, stale-mtime re-read, or export-UI exercise; no
  synthetic digest whose answer+kpis alone exceed 4 KB (the server protects them;
  the plugin fails the call rather than truncating, as the 5,000-char title shows).
- No remote base URL, credentials, or redirect (behaviour read from the source
  only).
- Sampled epics/sprints/tickets: DEMO-52121, DEMO-57507, DEMO-59919, sprint
  18568/15123/4958; not all 71 epics / 134 sprints.
- Did not recompute `closed_unmerged` / `no_pr` from a page (no page surface exposes
  them); did recompute merged-open, labels, boundaries, state counts, stuck list,
  debtors, at-risk and Δ efficiency.
- Concurrency tested at 10, not higher; wide windows only on `overview`/`flow`/
  `people`/`reviews`.

## Recommendation

Before a lead quotes a number:

1. **M-1**: raise the plugin timeout for `overview` (or make the cold analysis
   asynchronous/streamed), and change the timeout hint from "is the server running"
   to "this window is cold; retry". 5 s is below the server's own cold 5.6–7.0 s.
2. **M-2**: split the `key` schemas — `ticket` takes a story, `epic` takes an epic —
   and redirect with the page's own sentence ("… is a story; use ticket").
3. **M-3**: default `flow` to a window with a previous period (or say "pass `days`"),
   and put the Δ efficiency in the sentence.
4. **M-4**: pair the sprint-on-time hours with their own population (the layer's
   3,562 stories at 504,082.9 h, or the worst sprint's own hours at n=15); never
   print 504,082.9 h beside a 15-story row without the cohort.
5. **M-5**: use the merged population for `median rounds`' n (and consider whether
   p90 should be merged-only too).

Then the minors: rolled-yield reason, `largest wait share` n, `sprint` window,
grammar, titles truncation metadata/caveat, bench semantic rule and the 4 skipped
epic questions.

The scaffold — one namespace, one envelope, `gaps`, read-only GET, 4 KB cap, titles
from a user file — is still the right shape. The failures are cold-path latency,
argument copy and a handful of population/answer edges, not architecture.

## Resolution (v0.43.1)

| finding | status | evidence |
|---|---|---|
| M-1 cold wide `overview` hits the 5 s cap | **fixed** | default timeout 15 s; cold 8.8 s ok, warm 0.9 s |
| M-2 both tools advertise "ticket or epic key"; wrong kind is opaque | **fixed** | distinct key descriptions; 400 "… is a story; use /api/digest/ticket/…" and the reverse |
| M-3 `flow` default cannot answer Q4/Q6; sentence omits Δ efficiency | **fixed** | default 28 days; "Flow efficiency moved 1.3 pp" |
| M-4 lever hours/cohort mis-paired | **fixed** | row: hours 9,697.8 (n=15, evidence sprint), `at_stake_hours` 504,082.9; answer says "at stake across the pool" |
| M-5 `median rounds` merged-only with all-PR n | **fixed** | days=7: 2 / n=9; no merged → null n=0 + gap |
| m-2 0 % over no population | **fixed** | kpi omitted when n=0 |
| m-3 yield null without reason | **fixed** | gap carries the page's `rolled_reason` |
| m-5 ticket description promised absent fields | **fixed** | copy audit; descriptions match the payload |
| m-6 people description said "open PRs" | **fixed** | "mean concurrent WIP — a mean, not a live open-PR count" |
| n-4 Δ efficiency labelled % | **fixed** | unit now `pp` |
| `reviews` empty window 503 (round-1 known) | **fixed** | days=1 → 200, sentence + null kpis + reason |
| m-1 epics rank caveat copy | open | wording only |
| m-4 sprint says "Window: all time" | open | sprint is a fixed band, not a window; wording |
| m-7 titles 4 KB edge / title count | open | titles not configured; needs a size test with 200 titles |
| m-8 bench blind spots | partly | semantic pass exists; no Δ/answer-shape assertions |
| m-9 `as_of` freshness | open | not in answers |
| m-10 schema coercion at the real surface | open | enforced by the OpenCode loader, not plugin code |
| n-1 grammar in three answers | open | wording |
| n-2 `valid`/hint spacing | open | cosmetic |
| n-3 raw rejects a trailing slash | open | strictness; a model may add one |
| 138 `kpi.n` = parent population | accepted | one convention; only the median-rounds case was wrong |
| round-1 m4 repo slug in `reviews` rows | open | scrub before quoting |
