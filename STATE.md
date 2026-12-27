# STATE — megaspeed · LIVE

Live behind nginx (→ `127.0.0.1:8766`), default tenant `del-combined` (Bitbucket + Jira, backdated).
GitHub: `Lauri-Nomme/megaspeed` (private, scrubbed).
Tests: **2793** (2,767 passed, 26 skipped, 615 subtests) + **126** (`scrape/tests`) + **995** (node `app/test`) + **134** (`deploy/opencode-plugin`) green.

## v0.12.0 — the decision layer (prd/58–64)

- **Constraint verdict (prd/58)** — an Overview-top card names ONE constraint by one canonical clock:
  *Approval gate*, removable **619 h** (live 237 h + tail 382 h), with the exploit→subordinate→elevate
  ladder. Exploit is open (chase #53/#55/#60), elevate stays **blocked** while items are owed; the
  sentinel lab says "no clear effect" rather than inventing a win. Rules keeps lower-ranked levers
  behind "Rules for the next constraint".
- **Aging WIP (prd/59)** — in-flight age against the team's own completed-work p50/p85/p95, the chase
  list (ranked by hours past p85), and the fixed stale/sentinel constants replaced by self-calibrated
  thresholds (`MEGASPEED_AGING_THRESHOLDS=fixed` restores the old ones).
- **Intervention-aware trend (prd/61)** — team annotations in one allowlisted store table (the sole
  first-party free-text carve-out; imported content is still rejected), before/after distributions with
  bootstrap CI + Mann-Whitney and the four honest outcomes ("can't tell at this n"), and Theil-Sen
  stability flags (`filling` today). prd/60's forecast will refuse on `overload`.
- **Rolled first-pass yield (prd/62)** — %C&A per step and rolled (7.6 % at 90 d, 8.6 % at 120 d),
  a DORA-style stability panel (reopen 5.5 %, failed verification 4.1 %, review bounce 23.3 %), and a
  measured guardrail beside every speed lever; "held constant" is printed with its baseline.
- **Throughput forecast (prd/60)** — a seeded 10,000-resample bootstrap over weekly **stories**
  delivered (never points), with the interval as the headline (`20–30 of 30 · by 15 Dec`, P50 26,
  24.5 % chance of all 30), the P85 date, the at-risk adjustment, and three honest refusals
  (sparse / erratic / WIP overload — reading prd/61's flag). del-combined is `filling`: it forecasts,
  but says the interval is optimistic and to plan at P85.
- **QA hardening (prd/64)** — all 22 findings of the v0.11.1 free-exploring pass: phone clipping/touch
  targets, the `person:CaOs` holder leak, no fabricated refinement cost on a Jira-less store, Overview
  no longer mutates with a Queue toggle, affected-first rule drills, ticket detail age-vs-measured and
  post-close PRs, sprint on-time floor by committed stories, and the baked version.
- **Release QA (prd/65)** — the 10 findings on the new surfaces: repo-scoped aging rows, one
  censoring sentence, the forecast's degenerate-label collision, the phone Trend bar, the annotation
  flash echo, scope-consistent aging counts/chart/re-plan, non-colliding percentile labels, the
  policy-lab guardrail parity, and the desktop column widths. `docs/QA-v012-final.md` records
  22/22 + 10/10 FIXED, 0 regressions, desktop and phone, both themes.

## QA v0.17.3 — combined corpus (`docs/QA-v017-combined.md`)

First free-exploration pass with the PR layer present: **15 findings (3 BUG, 8
PAPERCUT, 4 POLISH)**, 0 pseudonymisation leaks over 58 API payloads, 0
regressions across the 16 prd/68 fixes. F-01 (suffix-split identities) is fixed
in the live store: every numeric-suffix variant merged to its base pseudonym
(`MaPa2→MaPa`, `MaRa2→MaRa`, `JaKu4→JaKu`, `MaPo6→MaPo`, `AlKr2→AlKr`, the
`BeWo`/`DaHa`/`FoUs`/`CaGi` families, …), persons 329→**199**, no suffixed
pseudonyms left, 0 orphan links, contract OK. Backups:
`demo-tlla.pre-rekey.duckdb`, `…pre-full-suffix.duckdb`. Code fixes F-02…F-15
are dispatched as prd/70 in file-disjoint worktrees.

## Data repair — live store rekey (2026-11-23)

The Bitbucket half was imported with surname-first pseudonyms (`NoLa`) while Jira
had `LaNo`. Since BB events/objects are exactly the rows with `repo IS NOT NULL`,
the store itself gave the mapping: 57 BB actors had their initials swapped;
per-event PERSON links (actor, reviewer, assignee) were remapped with the same
table, so `NoLa`→`LaNo` merges with Jira (17,841 events), `MiMe` 5,470, `FuSu`
6,932, etc. `BuMa`/`MaBu` are two mirrored humans (both sides), handled as a
source-scoped swap rather than a merge; `ClLa` is a BB/Jira split (`LaCl`).
PERSON rows went 329→223 (merged plus pre-existing orphans), events unchanged at
76,213, `--verify` OK. Backup: `/data/personal/work/demo-tlla.pre-rekey.duckdb`.
The laptop's `identity.json` still holds the old pseudonyms: swap its `bb:`
entries before the next scrape, or the rekeyed actors come back.

## v0.21.1 — the policy lab survives a restart

The first `/api/insights` per window spent ~25 s (33 s profiled) in the policy-lab
SimPy simulation (`docs/perf-v020.md`). The result is now persisted under
`<tenants-dir>/.cache/advice/<key>.json`, keyed by tenant, store stamp, calendar
stamps, window, repo and `ADVICE_DISK_VERSION`; a restart reads it instead of
re-simulating. A stated no-result is not persisted (the next run retries), the
write is atomic and best-effort, and the memory cache still fronts it. Tests:
second process reads the disk, window/store changes are new keys, corrupt files
are ignored, an unavailable report is not written.

**Rust/Python split:** [`docs/port-status.md`](docs/port-status.md) — the 45 routes and where each gets its data, what the extension proves, what is still Python and why, and what can be deleted (nothing yet; the invariant is the fallback plus the 42 graph-reading routes).

## v0.68.1 — the dead con chain, cheap repo validation, and the data-flow map

- **The dead DuckDB connection chain is gone.** `con`/`conn` came out of
  `_compute_advice`, `_advice_payload`, `_advice_report`, `_ensure_policy_lab`,
  `_rust_insights_ready`, `_insights_payload`, `_verdict_payload`,
  `_query_inputs` and `simulation.calibrate`; `/api/insights`, `/api/verdict`,
  `/api/digest/overview` and `/api/simulate` no longer open a per-request
  read-only DuckDB connection. Warm: insights 46.5 → 30.9 ms, verdict
  16.8 → 1.3 ms, digest/overview 32.3 → 16.3 ms; cold simulate 229 → 206 ms.
- **`?repo=` validation is cheap.** `_repo_param` reads `StoreInputs.repos`
  (the handle's in-memory repos, in `_CHEAP_COURT`) instead of `court.repos`,
  which used to build the whole Python `BallCourt` graph just to validate the
  scope. Repo-scoped pure-Rust routes cold: queues 182 → 124 ms, blocking
  140 → 101, aging 170 → 121. Blocking/queues skip `_repo_scope` for explicit
  days; all-time still scopes for its floor.
- **Direct SQL that stays, with the reason:** `annotations` (Python-owned
  read/write), `/api/health` summary + `load_bots` (opening a handle loads the
  court), `/api/events`/`counts`/`objects` (raw browse API), catalog snapshot.
  `analysis/stability.py` payload + `rules.time_to_merge`/`kaplan_meier`
  remain only as the test reference (no production route reaches them).
- **`docs/data-flow.md`**: the navigable data-flow map — 11 Mermaid diagrams
  and tables covering components, the three lanes, DuckDB tables and what
  crosses into Python, the 39-method `Handle` surface, route→lane map, the
  policy-lab artefact, the query API, startup/identity, what remains Python,
  file index and invariants.
- Suite **2,629 / 862**, scrape 126, cargo 77, clippy 0, gate 122 twice,
  court dump identical, body 0.

## v0.68.0 — the remaining Python duplicates rewired to the extension

- **`/api/queues` legend** is computed in Rust inside the `queues()` payload
  (new `legend` flag); the route no longer builds the Python adapter Jira layer
  for it. Cold `/api/queues?days=28` 422 → 369 ms, days=1882 483 → 426 ms.
- **`/api/aging` thresholds** come from the `aging` block for every mode and
  scope: `metrics(..., mode=)` passes `?thresholds=fixed` to Rust; Python
  `_aging_thresholds`/`aging_view.rule_thresholds` deleted. The batched call
  now loads only the stores the requested names read (`comment_tax` → threads,
  `pr_size` → sizes). `/api/aging?thresholds=fixed` 442 → 366 ms cold.
- **The sprint lens and outcomes** are Rust: `sprint_outcomes(repo)` exposes
  the compact `SprintFacts` map; `/api/sprint/{id}` passes the already-fetched
  `sprints()` lens + facts into the view instead of recomputing the lens in
  Python; `digest`, `forecast`, `before_after`, `trend`, `query_facts` use the
  same facts. Deleted `analysis.jira.sprints`/`sprint_delivery`/
  `sprint_outcomes` and helpers (−944 lines in `jira.py`).
- **Lab**: `simulation.calibrate` takes PR sizes and bots from the adapter
  (`StoreInputs`) instead of re-reading DuckDB; `rules.load_pr_sizes`/
  `load_bots` deleted.
- **`pr_size_distribution` ported** to Rust (`Handle::pr_size_distribution`,
  rules.rs) for `/api/pr-size` and the query histogram.
- **The sweep's own corrections**: `ballcourt.queue_series` is **not** dead
  (33 refs in 12 tests/tools/bench files) — only its unused `__init__`
  re-export was removed. Calendar metadata rewired via `calendar_info` was
  trialled and **reverted** (opening a handle loads the court: `/api/calendar`
  248 → 320 ms, `/api/health` 287 → 351 ms); the Python calendar loader stays.
  The ticket/verdict/aging view helpers (`ticket_maps`, `primary_ticket`,
  `review_round_events`, `phase_of`, ...) stay Python: microsecond in-memory
  helpers where a PyO3 round-trip would cost more; `_stack_depth` stays on the
  adapter court.
- Shipped Python: `analysis/` 22,137 → **20,895**, `server/` 15,162 →
  **15,250** (total 37,299 → **36,145**, −1,154); Rust 32,167 → 33,358
  (+1,191, with tests). Suite **2,627 / 858**, cargo 77, clippy 0, gate 122
  twice, large fixture goldens unchanged, court dump identical, body 0.

## v0.67.0 — the Python engine-equivalence oracles retired, trend and lab on Rust blocks

- **The Python reference oracles are gone.** `insights_reference.py` (2,711),
  `aging_reference.py` (310), `query_reference.py` (556) — 3,577 lines — are
  deleted; the cross-engine comparisons now read recorded goldens under
  `tests/support/golden/` (3,172 lines: large-store court dump, 17 blocks,
  the 22-key body, ticket page, repo-scoped bodies, query samples, small-store
  parity) recorded from the Python references before deletion. 313 test
  methods retired (the tests that only exercised those reference copies);
  suite 2,624 / 856 subtests; the checked-in surface baseline is unchanged
  (122 answers twice).
- **The digest reference mode and the orphaned Python metric blocks are
  deleted**: `digest.py`'s `path=None` branches, `rules.review_cost`,
  `comment_tax`, `rework_loops`, `time_to_first_review`, `pr_size`,
  `jira.waiting_time_decomposition`, `worklog_cross_check`, `conformance`,
  `point_churn`, `carry_over`, `jira.metrics`, `first_pass_yield` and their
  helpers (~3,000 lines), after reachability; dead shipped helpers, unused
  imports and stale bundle/flag wording also removed.
- **Trend and the policy lab read the extension's blocks**: `trend.trend`
  takes a `blocks(names, window)` provider the route backs with
  `rust_compute.metrics` (repo-scoped); `simulation.calibrate` takes the same
  provider for its historical `cycle_time`/`flow_efficiency`; the lab's
  `refinement_cost`/`stability` calls become one `metrics([...])` call.
  `rules.cycle_time`, `flow_efficiency`, `jira.refinement_cost`, `stability`
  deleted. Cold `/api/trend` at 1882 weekly is 361 ms (flow_efficiency) /
  281 ms (cycle_median, 269 bucket provider calls) vs 353 / 40 before; warm
  unchanged.
- **Two engine bugs the repo-scoped large-store body exposed, fixed**: a 0.0
  `review_cost` median now falls back to `DEFAULT_ROUND_HOURS` (Python `or`
  semantics; was `max(1.0, 0.0)` = 1 h), and the worklog suggestion quotes
  `(0.2×)` with the multiplication sign. The engine now equals the old
  reference on all 4 repos × 28/1882 × team/person; those 16 bodies are
  pinned in the golden.
- `analysis/` 24,649 → 22,137 lines; `server/` 15,335 → 15,162; tests/support
  Python 5,388 → 2,037 (+ goldens); suite **2,624 / 856**, scrape 126,
  cargo 70, clippy 0, gate 122 twice, court dump identical, body diff 0.

## v0.66.1 — Rust cleanup, panic hardening, and the gate's midnight bug

- **The Rust cleanup (six commits, unmerged branch `arch-cleanup`):** nine dead
  `pub` items deleted plus `Handle::tenant` and the unused `ryu` dependency;
  14 `Mutex::lock().unwrap()` on the PyO3 handle replaced with a poison-
  recovering helper; NaN-safe sorts (`total_cmp`) and out-of-range
  `timestamp_micros` no longer panic; the DuckDB column-count panic is an
  `Err`; a malformed calendar config takes the wall-clock error path instead
  of panicking; 18 `#[allow(clippy::too_many_arguments)]` folded into context
  structs where worthwhile; calendar YAML subset and CPython encoders pinned
  by tests. Rust tests 58 → 68, clippy 0, code lines flat.
- **The gate's midnight bug**: `/api/digest/hygiene` reports a `snapshot age`
  KPI in days against `datetime.now()`; once the date rolled over, the parity
  gate was 120/2 on pristine `main`. `drop_clock` drops that KPI (like
  what-next's age caveat), with a test; the re-recorded baseline diff is only
  the two hygiene entries.
- Suite **2,934 / 964**, scrape 126, cargo 68, clippy 0, gate 122 twice, court
  dump identical.

## v0.66.0 — the architecture roadmap: one row definition, derive schemas, one ticket loader

- **One row definition per metric.** The value-path row builders/wrappers
  (`*_rows` and their wrappers in 12 modules) and the `*_streamed`/`*_emit`
  duplicates are gone; one row definition serves `/api/insights` (capped
  stream, kept) and `batch::metrics`/`--block`/digests (collected, uncapped).
- **Derive-based row schemas.** The row schemas are typed structs with
  `#[derive(Serialize)]` in `rows.rs` (wire order preserved); the hand builder
  stays for dynamic payloads and the streaming `Out` writer.
- **Rowpipe collapsed** (`Item`/`KeptRow` merged, the unused
  `Sink`/`Flow`/`wants_all` layer dropped); **one ticket loader**
  (`jira_adapter` is a projection of `jira::load`, ~90–96 ms saved on mixed
  routes); **one PyO3 preamble** (`check_repo` + context resolver, 11 copied
  messages/7 scopes/6 windows folded); **one column-schema declaration**
  (macro + schema test).
- **Dead helpers removed and clippy 97 warnings + 1 error → 0** (all targets);
  shared `stats.rs` (the five median/percentile/share helpers), `thresholds.rs`
  and JSON accessors.
- Net **−1,203 lines** (33,370 → 32,167), code **−1,505** (28,813 → 27,308,
  −5.2%), tests +289 (Rust tests 52 → 58). Nine commits, one per improvement.
- Suite **2,933 / 964**, scrape 126, cargo 58, gate 122 twice, court dump
  identical, body diff 0.

## v0.65.0 — the closure verification's residuals closed

- **The lab path no longer leaks driver text.** `_ensure_policy_lab` returns a
  class-level sentence for a failed build (raw exception only under
  `MEGASPEED_DEBUG`), `_store_error` logs the engine reason only in debug, and
  `_refusal` keeps the engine's own refusals (`not ported`, a panic message)
  while replacing anything else with the class sentence — a path, PID or user
  never reaches the body or the default journal.
- **The lazy-adapter locks are all classified.** `gaps`, `epic_actors`,
  `threads`, `open_threads`, `sizes` and `_jira_columns` answer the retryable
  `StoreLocked` 503 under a writer lock, proved by a second-process writer
  probe on `/api/ticket`, `/api/digest/reviews`, `/api/digest/worklog` and warm
  `/api/digest/hygiene`.
- **The artefact repair paths are complete.** A corrupt artefact file is
  rebuilt like a missing one (the engine raises the artefact marker for an
  unreadable file), an unwritable cache is reported distinctly and not silently
  swallowed, and `retryable`/`retry_after_ms` reflect the remaining cooldown.
- **The last shipped Python query emitters are gone.** The seven remaining
  `EMITTERS` left `analysis/query_facts.py`; `emit` raises `SampleRefused`
  outside a session for every metric, and all ten retired emitters live in
  `tests/support/query_reference.py` as the oracle. The catalog is unchanged
  (the checked-in baseline is byte-identical).
- **The identity check is content-based.** `build.rs` bakes a SHA-256 source
  hash and re-runs on source changes, so a source-only rebuild no longer trips
  the mtime check; `Cargo.lock` and deleted/old-mtime sources are covered, and
  the hardcoded checkout fallback is removed from `lib.rs`/`main.rs`.
- Suite **2,932 / 964**, scrape 126, cargo 52, gate 122 twice, court dump
  identical (34,723 lines), body diff 0.

## v0.64.0 — the Python court builds on first read

- **The court is lazy, like the Jira layer.** `StoreInputs.court` is a
  build-on-first-read proxy: the cheap half (snapshot, calendar shim, sentinel
  and bot sets, forge facts, event count) is `rust_court.shell` over the
  handle's in-memory getters; the first graph read (`prs`, `intervals`,
  `repos`) builds the real `BallCourt` once under the inputs' lock, from that
  same shell. `rust_court.build` fills the shell it was given, so a cheap
  reader and a graph reader see one object and one set of values.
- **The window helpers stop reading a floor they discard.** With an explicit
  `days`, `ballcourt.window_from_events`, `rules.window_for` and
  `aging.window_for` return `window_bounds(snapshot, days, None)` directly —
  the first-observation floor (and the Jira story scan behind it) was already
  ignored for a snapshot-anchored window.
- **What that buys**, cold on the 2,758-PR reference store: `/api/blocking?days=28`
  729 → 378 ms, `/api/aging?days=28` 928 → 576, `/api/delivery?days=28`
  897 → 522, `/api/insights?days=28` 1,012 → 657; the `_store_inputs` half
  724 → 346 ms (the handle only). Warm bodies unchanged. Routes whose Python
  view walks `court.prs`/`court.intervals` (`/api/queues`, `/api/trend`,
  `/api/forecast`, the all-time windows, the ticket/epic/sprint pages) still
  build it, and the review's rec 9 report says which read forces it.
- **No answer moved**: the route bodies are untouched, the surface gate
  matched **122 answers twice across a restart**, the four-config body diff is
  0, the court dump is identical, and 8 new tests (`tests/test_lazy_court.py`)
  pin: a route that reads only the extension never calls the builder, the
  graph is built once and shared (`resolve()` is `_full_court()`), the shell
  equals the built court's cheap members field by field, the window helpers
  skip the floor for `days` and read it for all-time, and a lock in either
  lazy builder is the retryable `StoreLocked` 503 with no driver text.
- Suite **2,916 / 840**, scrape 126, cargo 52, gate 122 twice.

## v0.63.0 — the last dual implementation, and a gate that runs in CI

- **The query API has one engine.** `rounds`, `first_review` and `story_count`
  are ported into `rust/msp-insights/src/query_samples.rs` (built on
  `load::first_review`, `review_round_events`, the holder calendar and
  `jira::cohort`/`sprint::done_at`), `query_facts.PYTHON_ONLY` and the three
  `EMITTERS` entries are deleted, and the catalog's `computes` names the
  extension. A refusal inside a session raises `SampleRefused` → the same
  retryable-free 503 for all ten metrics; outside a session the three raise
  instead of computing a second answer. The retired emitters moved to
  `tests/support/query_reference.py` as the parity oracle.
- **The sweep's own output proves it**: the two `(fallback)` labels are gone,
  and the checked-in baseline diff is only the change — two fallback documents
  replaced, one `story_count` document added, three `computes` strings moved,
  nothing else in 122 answers.
- **The large fixture reaches the body and a page**: the 720-PR generated store
  now compares the 22-key insights body (the moved reference over the Python
  loaders, the lab artefact both sides read) and a ticket page, in 2.76 s with
  the lab at 1.28 s once.
- **The surface gate runs in CI**: `tools/baselines/large_store.json` (20 kB,
  122 canonical digests — no clock, port or path) and
  `tools/parity_gate.sh`, which builds the deterministic store, starts the
  server and checks the baseline **twice across a restart**. `--record`
  records twice and refuses to write a baseline that does not reproduce.
- What stays Python on the query path is deliberate and named: the pinned
  pairs and PR-size histograms read `rules.pr_size_distribution`'s own
  edges/counts, and they are the equality source for the histogram documents.
- Suite **2,908 / 821**, scrape 126, cargo 52, gate 122 twice, court dump
  identical, body diff 0 at four configs.

## v0.62.0 — the gate tells the truth, and so do the 503s

- **The insights-body oracle is real again.** `python_body()` compared
  `_insights_payload`, which had become the Rust delegate: the flagship 22-key
  body was green because it compared the engine with itself. It now builds
  `tests/support/insights_reference.insights` over the Python loaders and
  compares parsed equality at four configs, a repo scope and three cap sets; a
  guard test stubs the engine and proves the oracle cannot silently delegate. A
  deliberately wrong body fails all four configs.
- **The rewired oracle found two real divergences on the shipped stores**, both
  fixed: flow-efficiency priced 0 h at days=1882 (the push pipeline had emptied
  its `prs`), and a PR-only store stated a local "no event in this window"
  reason where Python reports the store's "no Jira data" note.
- **The policy-lab artefact can no longer brick the insights routes.** A failed
  build was memoised in-process before `cacheable` was consulted and never
  written, so the file stayed missing and `/api/insights`, `/api/verdict` and
  `/api/digest/overview` answered a permanent 503 advertising `retryable`; a
  good report whose file was deleted was never re-written (16 ms, forever).
  Failures live for one 30 s cooldown, a good report is materialised when the
  file is missing, and `retryable` is true only when a retry can help.
- **A refusal is a 503 on every route, including the two silent ones.**
  `/api/query`'s sample hook and `/api/digest/hygiene`'s `done_keys` used to
  answer **200** from Python when the engine refused. Both raise now. Three
  query metrics (`rounds`, `first_review`, `story_count`) are declared
  `PYTHON_ONLY` in `analysis/query_facts.py` and named in the catalog — a
  documented exception, not a silent fallback; their port is the next unit.
- **The identity check covers the dev case**: the newest Rust source mtime is
  compared with the module's `built_at` (0.20 ms, one walk), a touched `.rs`
  is a problem, and `MEGASPEED_STRICT_ENGINE=1` (now in the unit and the env
  template) refuses to start.
- **The build story works from a fresh checkout**: one shared
  `rust/duckdb_dir.rs`, default `<repo>/duckdb/`, `cargo test` and `build.sh`
  with no environment; `deploy/README.md` has the build step and the
  `/api/meta` gate.
- **`EngineUnavailable.detail` no longer publishes the driver's text** (store
  path, PID, user): a driver-shaped message becomes a category sentence, while
  the engine's own refusals ("not ported: …", a panic) are kept. A lock inside
  the lazy ticket adapter is `StoreLocked` (the retryable shape).
- One pre-existing flake fixed at the cause: the verdict test pinned simulated
  percentages seeded by the store stamp; it now asserts the byte-for-byte
  identity with the cross-check that its own comment claimed.
- Suite **2,894 / 764**, scrape 126, cargo 52, court dump identical, body diff
  0 at 28 and 1882, sweep 114 matched with 0 failed.

## v0.61.0 — the dead analysis deleted, and the seam hardened

- **The Python insights reference left the shipped package.** `rules.insights`,
  `templates` (1,196 lines), `rank`, `cap_drill_down`, `attribute_at_stake` and the
  42 metric symbols with no production caller (2,639 lines) moved to
  `tests/support/insights_reference.py`; `aging.payload` and its 10 helpers (275
  lines) to `aging_reference.py`. `rules.py` 4,654 → **2,014**, `aging.py`
  1,132 → **857**, the package **27,930 → 25,015 (−2,915)**. No test removed.
- **What the payload builders kept**: `delivery_list` (aging thresholds, the query
  emitters), `queue_series`/`blocking_graph` (query), `person_legend` (the queues
  route), `response_times` (blocking), `jira.sprints` (the query lens) — all still
  have production callers, so they stay.
- **Hardening from the review**: a checked DuckDB line (refused at import and at
  open, because `duckdb_result` crosses the hand-transcribed ABI by value);
  `catch_unwind` at all 26 entry points (a panic is a `RuntimeError`, not a
  `PanicException`), `panic = "abort"` dropped; the dead `story_rows`/
  `sprint_rows`/`metric` deleted; `_CONFIG` replaced by a `Paths` argument (15
  test patch sites gone).
- **A checked-in large-store parity fixture in CI**: a deterministic 720-PR,
  4-repo, 400-story, 9.4k-event store; the court dump and 17 blocks compared
  between the Python reference and the engine in ~1.5 s, as its own CI step. It
  found two real bugs on the first run (an INTEGER read as i64 in `sources.rs`,
  and a repo-scoped adapter quoting the whole store's event count).
- Suite **2,869 / 756**, scrape 126, cargo 51, court dump identical, body diff 0.

## v0.60.0 — one engine: no per-call fallbacks

- **A refusal is a 503, not a Python answer.** The nine `rust_compute` wrappers
  raise `EngineUnavailable`; nineteen route/wrapper pairs are tested to answer
  503 with the extension's reason and no `metrics`/`suggestions`/`rows`/`kpis`.
  Gone: `rules.insights`/`jira.sprints`/`aging.payload`/`queue_series`/
  `blocking_graph`/`delivery_list`/`stability.payload` as production fallbacks.
- **The policy lab is an artefact builder, not a second engine.**
  `_ensure_policy_lab` builds a missing artefact once under one lock and the
  route re-asks the extension; a failed build is a retryable 503 naming the
  reason. Cold insights after an ingest: 10,591 → **9,911 ms**, warm 247 → 245
  (the remaining cost is the one-time calibrated simulation; every later request
  is the Rust body).
- **The extension has a build identity.** `build.rs` bakes version, git SHA,
  dirty flag, build time and DuckDB; `rust_compute` compares the SHA with
  `.git/HEAD` at import (file reads, no subprocess), `/api/meta` reports
  `engine`, a mismatch warns and `MEGASPEED_STRICT_ENGINE=1` refuses to start.
  Live: `engine 0.1.0 48e52826 match True problems []`.
- **The sweep is repurposed**: the second server and the dead flag are gone; it
  is a one-server surface sweep with `--record`/`--baseline` (cross-commit
  regression), `--cold`, `--invalidate`, `--query`, `--bench`. The cross-engine
  oracle is the tests' `court_fixture` reference.
- **What became dead, named for the next unit**: the `rules.insights` tree
  (`templates` alone 1,196 lines, plus `cap_drill_down`/`at_stake`/`rank` and the
  metric functions ≈700), and the Python delivery/queue/blocking/aging payloads
  once their `test_rust_*` oracles move to extension outputs.
- Suite **2,857 / 739**, scrape 126, cargo 45, court dump identical, body diff 0.

## v0.59.1 — the vocabulary out, and the seam fixes the review found

- **The product's words left the metric modules.** 29 constants moved to
  `analysis/vocabulary.py` (the phases/balls/roles, the segment vocabulary, the
  benchmark bases, the risk classes), 10 test-only ones to
  `tests/support/vocabulary.py`, and 4 genuinely dead symbols were deleted.
  `BUSINESS_HOURS_PER_DAY` had been defined in both `ballcourt.py` and `jira.py`;
  it is one definition now. The package is 42 lines larger — the win is
  ownership, not size.
- **The retire list did not retire.** A reachability graph (AST, aliases,
  `mock.patch` string forms, transitive) shows every shadowed helper still has a
  caller: `delivery_list` (aging/query/rules/verdict), `person_legend` and
  `scope_to_repo` (routes), `primary_ticket`/`ticket_maps`/`holder_attribution`/
  `phase_cohort`/`pr_cycle_cohort` (views), `window_*` (aging/rules), and the
  lab's `blocking_graph`/`window_from_events`. Deleting them means porting the
  view logic — the next tier, recorded in §5c with the evidence.
- **From the port review** (`docs/port-review.md`): `bytes` in `/api/query` no
  longer counts the per-request fields (identical requests were differing by a
  byte and failing CI under load); a store lock raises `StoreLocked` and answers
  the retryable 503 instead of a hard "engine refused"; the journal prints the
  exception type, not the driver's path/PID message; CI checks out tags for
  `git describe`.
- Suite **2,837 / 720**, scrape 126, sweep **128 matched**, court dump identical,
  four-config body 0.

## v0.59.0 — the extension is the analysis engine; the loader fallback is gone

- **`_analysis_bundle` is deleted, with the loaders only it used**: `ballcourt.load`
  and everything the reconstruction was alone in reading (`_timeline`, `_state_after`,
  `_derive`, the holder/phase/person helpers, the loader SQL), `jira.load`, and the
  `MEGASPEED_RUST_INSIGHTS` flag — it could only select the Python path, so it had
  nothing left to select. **≈1,240 shipped lines gone.**
- **The loaders survive as the tests' Python reference**, verbatim in
  `tests/support/court_fixture.py` (1,016 lines), so the cross-engine parity tests
  keep an independent oracle while the shipped package does not carry them.
- **The extension is now a hard dependency**: `server/app.py` refuses to start
  without it, with one named error instead of a silent second path
  (`tests/test_startup_requires_extension.py`).
- **Five real gaps the deletion exposed, all closed**: tenant calendar
  **overrides** were silently ignored; a flow-style `working_hours` map was not
  parsed; a **broken calendar** failed the open instead of degrading to
  wall-clock with `calendar_error`; `pr_rows` returned the window cohort where
  the loader exposed every PR object; `sources`/`source_facts` were never read
  (the flow digest's withheld-rounds delta vanished). And
  `MEGASPEED_SENTINEL_AFTER_PEERS` is now read by the extension at open (proved:
  the review intervals' signature differs, `70481a58…` vs `0be01641…`).
- Suite **2,837 / 720** (from 2,854 / 721; the 17 removed tests are named: 9
  bundle-cache tests, 6 flag-path tests, 3 ticket bundle tests, 1 route test, +2
  startup tests), scrape 126, sweep **128 matched**. Cold unchanged (ticket 1205,
  insights 1144, delivery 931, query 913 ms).


**Correction after the port review (`docs/port-review.md`).** The claim "the
Python fallback is gone" was too strong. What went is the *loader* and the
bundle; the Python **analysis** still runs per call when a Rust call refuses
(`rust_compute.<x>() is None`), notably `/api/insights` after an ingest while
the policy-lab artefact is rebuilt — about 5.5 s on a 3,000-PR store. Also fixed
from that review: `bytes` in `/api/query` was measured with the per-request
fields, so identical requests differed by a byte (the CI failure); the store
lock now raises `StoreLocked` (retryable 503) instead of a hard refusal, and the
journal no longer carries the driver's path/PID message; CI checks out the tags
`git describe` needs.
## v0.58.19 — every route off the bundle; it is fallback-only

- **The read surface no longer builds `_analysis_bundle`.** The last handlers
  moved: `sprints` and the sprint detail, `verdict`, `pr-size`, `forecast`,
  `trend`, `trend/compare`, `simulate`, and the query fallback. `_analysis_bundle`
  is reachable at exactly **two call sites**, both fallbacks (`_store_inputs`
  when the extension refuses, `_query_bundle` on the same condition).
- **Cold**: insights 2041 → **1248 ms**, verdict 2562 → **1612**,
  digest/overview 2688 → **1711**, simulate 3377 → **2934** (the lab reuses the
  adapter's court instead of building a second one), digest/sprints 1570 →
  **1126**. Two routes are named as not below flag-off: the sprint page
  (+64 ms, 4.8 % — it is the one route needing the full `JiraData`) and
  `pr-size` (+14 ms, 1.4 %).
- **Test honesty**: the heavy-routes test no longer includes `/api/insights` —
  its Rust path needs the persisted lab artefact, and on a fixture store the
  lab's report is not cacheable, so Python answering is correct. Reproduced by
  running `test_server.py` first in the same worker; the two cases are covered
  by `test_rust_compute` with the artefact present.
- Sweep **128 matched / 0 failed** (90 read + 24 catalog + 14 query). Suite
  **2,854 / 721**, scrape 126; port gates and court dump unchanged.

## v0.58.18 — one ticket layer, a stories-only adapter, no cold regression left

- **The double Jira build is gone.** The handle kept two Jira caches (`metrics()`
  built Jira+threads+sizes, `delivery()`/`aging()` built Jira again), so a route
  reading both paid twice: first `delivery()` 189 → **42 ms**, first `aging()`
  154 → **31 ms**. One `Arc<JiraData>` now serves both; the Jira build itself is
  189–228 ms first, 20–41 ms cached.
- **The four routes did not need the full Python `JiraData` at all** — they read
  only gaps/done-keys/story floor. A stories-only adapter (no 37k event dicts)
  costs **35 ms vs 302**, `done_keys` is ported (2,118 keys, equal), and aging
  takes `rule_thresholds` from the ported block. A test makes the full layer
  raise and the four still answer.
- **Cold, all four now below flag-off**: reviews 1085 → **975 ms**, hygiene
  1340 → **1112**, worklog 1101 → **947**, aging 1242 → **947**; the rest of the
  chest also below (delivery 1221 → 925, query 1801 → 884, insights 2093 → 1439).
  Warm: reviews 110 → **50**, hygiene 191 → **117**, aging 20 → **5**.
- Bodies identical at 1882/28 and all-time; sweep **124 matched / 0 failed**.
  Suite **2,853 / 702**, scrape 126; port gates unchanged.

## v0.58.17 — the digest and page routes off the bundle

- **Twelve more routes read the adapters**, not `_analysis_bundle`: the eight
  digests (flow, sprints, people, person, reviews, worklog, hygiene, what-next),
  plus blocking, queues, delivery and aging. `StoreInputs` serves the whole read
  surface lazily — court, JiraData, epic owners, threads, the new `pr_sizes()`,
  benchmarks — and the columns grew the two fields the views needed (the store
  event key, and `author_open`/`ready`/`ci`, which fixed 88 differing PR-entity
  rows).
- **Cold, where it matters**: flow 1645 → **1252 ms**, people 1683 → **1247**,
  queues 1556 → **1229**, blocking 747 → **714**, delivery 1206 → **889**,
  sprints 1536 → **1116**. Warm: flow 532 → **133**, people 568 → **107**,
  queues 581 → **230**, reviews 114 → **45**.
- **Honest caveat**: reviews (1053 → 1175), hygiene (1332 → 1534), aging
  (1235 → 1261) and worklog (1142 → 1141) are still above Python cold — each
  calls a Rust block whose first call builds **its own** Jira inputs on top of
  the adapter's. They are 300–550 ms faster than v0.58.16, but the double build
  is a named follow-up (cache the extension's Jira inputs per store).
- A test makes `_analysis_bundle` raise on the flag-on path and all twelve answer.
  Bodies identical at 1882/28; sweep **124 matched / 0 failed**.
- Suite **2,852 / 694**, scrape 126; port gates unchanged.

## v0.58.16 — the ticket and epic pages read column adapters

- **The last consumer group that needed `_analysis_bundle` is off it.** A
  column-built `JiraData` (`story_rows`/`sprint_rows` → the same `Story`/
  `JiraData` objects `jira.load` builds) joins the existing column-built
  `BallCourt`; `analysis/tickets.py` is untouched and cannot tell them apart.
  The five ticket/epic routes and the two epic digests never build the bundle —
  a test makes `_analysis_bundle` raise and `store_conn` refuse, and they still
  answer.
- **Warm is 13–15 ms → ~1 ms** (no connection is opened once the adapters are
  cached). Cold is a wash: the adapter materialises the same graph, split across
  the extension and the Python side (ticket 1165 → 1189 ms inside the ±30 spread,
  epic 1124 → 1106 ms).
- Sweep **120 matched / 0 failed** (82 read cases incl. the keyed ticket/epic
  cold routes, 24 catalog projections, 14 query documents).
- Suite **2,849 / 670**, scrape 126; port gates and court dump unchanged.

## v0.58.15 — the query fast path: no Python bundle when the samples serve

- **The cold regression is gone.** `/api/query` now recognises documents the Rust
  samples can answer (aggregate/series/compare, every metric in the sample set,
  no clip/reference/annotation/sprint bucket, no epic/sprint/absence/cohort
  dimension) and runs the unchanged document API on a **stub court** carrying
  only the snapshot and the store floor — no bundle, no jira. Everything else
  takes the bundle exactly as before.
- **Measured**: first `wip` after a restart 1790 → **911 ms** (it was 2050 ms,
  slower than Python's 1802); warm 14.9 → **1.1 ms**. Delivery 569, sprints
  1445, insights 1426 cold — unchanged. Bodies equal on every cold row.
- Parity: 14 query documents across all shapes (including the `rounds`/
  `first_review` ones that take the fallback), 24 catalog projections, read
  matrix **77/77**, no fallbacks.
- Suite **2,843 / 667**, scrape 126; port gates unchanged.

## v0.58.14 — the query samples from Rust (and a cold regression to fix)

- **The query API's sample building is Rust**: `wip` (daily gauge + instant
  snapshot), `in_flight_age`, `review_wait`/`author_wait` (episodes + open
  charges), `cycle`, `segment_hours`, `throughput`, with the dims reproduced
  exactly (person/kind/role/repo/pr/ticket/state/kind; mixed PR+story rows for
  throughput) and a columnar transport (141k dicts cost more than the emitter).
  One substrate per document; the document API, validation, filters, catalog and
  the four cheap emitters stay Python.
- **Emitter level**: wip 851 → 626 ms, in_flight 111 → 15, review_wait 107 → 71,
  author_wait 73 → 31, segment 154 → 46 at 1882 (slower at 28 for segment and
  small throughput; cycle pays a few ms of overhead).
- **Route level, honestly: cold is slower** — the first `wip` after a restart is
  1802 ms (Python) vs 2050 ms (Rust), because `/api/query` still builds the
  Python bundle *and* the handle. Warm is equal (~14 ms) on both, since the
  samples are cached. The fix is the delivery pattern: skip the bundle when the
  Rust session serves — the next unit.
- Parity: 12 query documents across all shapes equal, 24 catalog projections
  byte-identical, sweep 77 read + 24 catalog + 12 query, 0 failed.
- Suite **2,840 / 667**, scrape 126; port gates unchanged.

## v0.58.13 — the lab reads extension columns; the blocking graph is Rust

- **The last fallback's data source is closed.** `blocking_graph` is ported
  (measured/abandoned split, role labels, concurrent holders, CI wait, bot
  handover, per-day shares) and exposed with the sentinel set and calendar info;
  `server/rust_court.py` builds a real `BallCourt` from `pr_rows` /
  `interval_rows` / `event_rows` / `holder_rows` and hands it to the Monte Carlo,
  whose logic is untouched.
- **The advice artefact is byte-identical** (2,543 bytes, same sha) with the
  court or with the column-built court; `/api/simulate` and `/api/blocking` bodies
  equal at 1882/28 and both levels. `/api/blocking` 77 → **34 ms**.
- **Honest cost**: the adapter materialises the same objects `ballcourt.load`
  builds (2,758 PRs, 34,721 intervals, 45,104 events) in 453 ms — it buys the
  migration direction, not time. `/api/simulate`'s cold request is **slower**
  (2.9 → 3.9 s) because the route still builds the Python bundle for
  `refinement_cost`/`stability`, both already ported; warm is the cache.
- Suite **2,837 / 660**, scrape 126, sweep **77/77**; port gates unchanged.

## v0.58.12 — the sprint lens, from one shared derivation

- **The lens and the portfolio now read the same bands.** `sprint.rs` carries the
  full membership, `sprint_lens.rs` owns the bands (scope counters, done/late/
  never, points, committed/adopted, the one-day grace, carry-in/out, velocity,
  the future-placeholder clear, the dateless note, sprint-length outliers,
  at-risk, the delivery block), and the portfolio reads them instead of deriving
  its own. The route and the digest cannot disagree about a sprint's scope.
- **Measured**: the lens 80 → **52 ms**; `/api/sprints` **0.466 → 0.129 s**
  (1882), 28 and all-time similar; `/api/digest/sprints` unchanged at 55 ms.
- **Parity**: `/api/sprints` at three windows, `/api/sprint/{id}`,
  `/api/digest/sprint/{id}` and the digest all 0 differences; sweep **75/75**.
- Two exactness notes the gate found: bands must be filled in store order (the
  per-band float sum), and the carry row's `object_id` is the story's, not its key.
- Suite **2,831 / 656**, scrape 126; port gates and court dump unchanged.

## v0.58.11 — `/api/sprints` under the route's band filter

- **`/api/sprints` 0.479 → 0.156 s.** It was still building the portfolio in
  Python (352 ms) while the digest used the ported one; the only blocker was
  that the route filters bands to the window (`_sprint_bands_in_window`) and the
  port reproduced the digest's unfiltered shape — a one-row difference I refused
  to ship last round. The port now takes `bands_in_window`: the rule is applied
  after the membership counters and before anything derived from the band set,
  and the digest keeps the unfiltered default.
- **Parity at three windows**: 103/103 rows at 1882, 3/3 at 28, 104/104 all-time,
  bodies identical; `/api/digest/sprints` unchanged.
- Sweep **75/75** (the all-time sprints case is now in it). Suite
  **2,830 / 653**, scrape 126; port gates and court dump unchanged.
- What is left in the route is the Python sprint lens (~105 ms) and the
  envelope — the lens is its own port.

## v0.58.10 — the delivery page is Rust, cold path included

- **The one measured regression is gone.** `/api/delivery`'s first request after
  a restart was 1259 → 1626 ms because the route built the Python bundle for
  `done_open`/thread counts while the handle opened its own court. Both extras
  are now in the extension (`done_open` ported from `tickets.done_but_open`, the
  open-thread counts cached per store, the identity fields, and `store_actors`
  for the unknown-person 404), and `_delivery_payload` returns the Rust page
  before touching the bundle. Cold **1203 → 557 ms**, warm 106 → **48 ms**;
  the bundle is now fallback-only.
- **No route is slower than Python** now, cold or warm: insights 2098 → 1408 ms,
  sprints 1560 → 1436 ms first request; the rest were already faster.
- A real bug the gate caught: `PersonAddressError` subclasses `ValueError`, so
  an unknown person briefly became a 400 on the Rust path; the route now
  re-raises it as the 404 the Python path returns.
- Suite **2,829 / 650**, scrape 126; sweep read matrix 74/74.

## v0.58.9 — the deletion gate is complete and green

- **`tools/parity_sweep.py` now covers the whole surface**, and I ran it myself:
  **106 cases, 0 failed** — 74 read cases, 24 catalog projections, 6 query
  documents (all five shapes: aggregate with group_by and with filters, series,
  compare, rows, point), the cache-invalidation case, and the plugin bench
  (25 tool answers compared, 0 differences).
- **Cold starts are measured, and the one regression is named.** The first
  request after a restart: `/api/insights` 2090 → **1444 ms**,
  `/api/digest/sprints` 1586 → **1503 ms**, but `/api/delivery` 1259 →
  **1626 ms** — because the route still builds the Python bundle for
  `done_open`/thread counts while the handle opens its own court. Warm is
  106 → **51 ms**. Fixing the delivery cold build is the last place Rust is
  worse.
- **Invalidation proves no stale court**: touching the store and calendar mtimes
  makes both sides re-pay their load (first ≫ warm), both return the identical
  body, and the timestamps are restored exactly (verified by `stat`).
- Suite **2,826 / 648**, scrape 126. Deletion ledger still **0** — the gate is
  green, but the loaders' remaining consumers (ticket/epic pages, the query
  API, `simulation.py`, the sprint lens) still read the graph.

## v0.58.8 — the sprint portfolio from the port

- **`/api/digest/sprints` is 9× faster.** The profile said the cost was the
  analysis, not the view: `jira.sprints` 105 ms and the portfolio's two
  `trend` passes 287 + 166 ms (each recomputing `cycle_time` for 136 sprint
  buckets), against 0.4 ms for the digest envelope. Ported: the sprint lens'
  membership/outcome/scope facts and the portfolio rows with **one cycle fold per
  sprint** instead of two. Portfolio 433 → **27 ms**; the route 0.462 → **0.051 s**.
- **The parity sweep grew with it** and now discovers a real sprint id and epic
  key from the server, so the sprint/epic surface travels with the matrix:
  **74 cases, 74 matched, 0 failed** (was 63).
- Suite **2,817 / 648 subtests**, scrape 126; port gates and court dump unchanged.
- Still Python: the sprint lens for `/api/sprints` and the sprint detail page
  (105 ms there), the epics/ticket pages, the query API, and `simulation.py`.
- Deletion ledger still **0**; `docs/port-status.md` §5b lists what the sweep
  still needs (query API, cold process, cache invalidation, plugin bench).

## v0.58.7 — the delivery and aging payloads from the port

- **`delivery_list` with the prd/102 filter** (person/direction narrow the rows
  before ranking; cohorts, benchmarks and counts recomputed over survivors, with
  `person_filter`) and **`aging.payload`** (story and PR clocks, per-clock
  thresholds, bands/rank/at-risk, chase and re-plan feeds, never-answered split)
  are Rust. The handle keeps every story's cycle per scope, because without it a
  Jira-only request rebuilt 2,361 cycles per call and was slower than Python.
- **Measured**: delivery 108 → **55 ms**, people **583 → 138 ms**, hygiene
  234 → **142 ms**, aging payloads 99–130 → **28–34 ms**; `/api/aging`'s cold
  first call 156 → **110 ms**.
- **Parity**: 28 route/parameter combinations byte-identical flag-off vs
  flag-on (delivery default/owes/waits/repo, aging story/pr × stages × modes ×
  limit × repo, people/person/hygiene at 1882/28), including the 400/404 bodies.
- **Caveat, stated**: the *first* request after a restart is slower with the
  flag on (delivery 1.2 → 1.6 s) because the route still builds the Python
  bundle for `done_open`/thread counts while the handle opens its own court.
  Every later request is the warm numbers above; the cold aging call is faster.
- **Deletion gate recorded**: before any Python is removed, a full parity QA
  sweep runs both implementations in parallel across the API/parameter surface —
  see `docs/port-status.md` §5b.
- Suite **2,814 / 646 subtests**, scrape 126; port gates and court dump unchanged.

## v0.58.6 — the queue series from the port

- **`ballcourt.queue_series` (+ `response_times`) is Rust**: buckets, the
  time-ordered interval fold, abandoned hours, person/queue streams, arrivals
  and completions, the response table with the precedence-aware sentinel clock
  and the benchmark contrast. One substrate per call; scoped-court reuse.
- **Measured**: queue level 263.7 → **29.3 ms**, person level 375.1 →
  **43.3 ms**; `/api/queues?level=queue` 0.327 → **0.093 s**,
  `?level=person` 0.573 → **0.250 s**, `/api/digest/people` 0.584 → **0.248 s**.
  All page bodies byte-identical flag-off vs flag-on at 1882 and 28.
- Three exactness traps the first prototype hit, all caught by parity: the fold
  must use Python's time order (a one-decimal `solo_hours` shifted by 1e-14),
  `abandoned_hours` is an integer `0` when empty, `bots_excluded` is sorted.
- Suite **2,809 / 638 subtests**, scrape 126; port gates and court dump unchanged.
- What still runs Python in `people`: the delivery list, the aging payload and
  the view itself — the next unit.

## v0.58.5 — the stability strip from the port

- **`stability.payload` is Rust.** Direct port: weekly/sprint buckets, WIP,
  throughput, arrivals, Theil–Sen, Little's Law over the ported Kaplan–Meier,
  the settled/leading-empty rules and the `available:false` payload. The
  `aging.in_flight` story path it needs is reduced to what the payload quotes.
- **Measured**: current window 215.6 → **24.2 ms**, previous 134.4 → **2.3 ms**,
  sprint buckets 117.2 → 21.8 ms. `/api/digest/flow` **0.53 → 0.16 s** (3.3×);
  the four enclosing views (`flow`, `sprints`, `sprint`, `trend`, `forecast`)
  are byte-identical flag-off vs flag-on at 1882 and 28.
- **A wrapper bug found on the way**: the `datetime → micros` helper added the
  microseconds twice, moving snapshot-edged windows by up to a second.
- Suite **2,806 / 634 subtests**, scrape 126; port gates and court dump unchanged.
- `docs/port-status.md` updated: 13 extension queries, the strip proof, and the
  deletion ledger still at 0 — the fallback and the other routes need the loaders.

## v0.58.4 — one substrate for the digest metric reads

- **A batched `metrics(names, window, days, repo, caps)`** in the extension builds
  one substrate for every requested block (and the story cycles only when a
  requested name reads them). Measured: cycle+flow+wtd+rework **90 ms against
  151 ms** for the same four Python calls at 1882.
- **The digest reads are switched**: `flow` (four blocks, current and previous
  window), `reviews`, `worklog`, `hygiene`. The view logic stayed Python.
  Two real servers, flag off vs on: **14/14 digest bodies identical** (7 routes ×
  1882/28), no fallbacks. Live, warm: overview 0.61 → **0.18 s**, flow
  0.54 → **0.49 s**, reviews 0.11 → **0.07 s**, worklog 0.044 → 0.039 s.
- **What still dominates `flow`**: the full `stability.payload` view, 343 ms
  across the two windows, still Python — the next unit.
- **Deletion ledger unchanged**: nothing can go yet; the fallback and the other
  routes still need the loaders. `docs/port-status.md` carries the map.
- Suite **2,802 / 630 subtests**, scrape 126; port gates and the court dump
  unchanged.

## v0.58.3 — the data surface: events, holders, stories, sprints, hours

- **The extension can now feed the views, not just the body.** Five coarse
  queries, proven against Python's own data on the real store:
  `event_rows` (45,104 × 17 — every row equal field-for-field),
  `holder_rows` (53,506 holders + 140,280 ordered set rows — hours and the
  `roster`/`pending`/`approved` lists equal, order included),
  `story_rows` (2,363 stories, 34,251 events, links, membership, story→PR join —
  all equal), `sprint_rows` (107 — all equal), and
  `business_hours(t1, t2, person)` (20,000 random spans, DST crossings; worst
  difference 5.7e-14).
- **Proof that the surface is sufficient**: `rework_loops` computed in Python
  from `event_rows` + `pr_rows` + `bots` alone reproduces all 18 of its numbers
  and the per-PR rounds for 2,758 PRs.
- **The insights switch moved into `_insights_payload`**, so
  `/api/digest/overview` and `/api/verdict` use the Rust body too:
  `digest/overview` 0.62 → **0.18 s**, equal to the Python path on all five
  routes; no fallbacks logged.
- Sizes/latency: events 13 ms, holders 26 ms, stories 16 ms, sprints 0.03 ms.
- Still Python-only (named, not hidden): interval `by`/`kind`/`evidence`/
  `activity` flags, event `people` links, epic objects and story `links_*`,
  `ignore_vacations`, the sentinel set, threads/annotations, and the policy lab.

## v0.58.2 — no fallback left for a request the route accepts

- **Repo scopes and PR-size caps now come from the Rust path.** The extension
  takes `repo` and the requested caps; a scoped court and ticket layer are built
  once per repo (16.8 ms + 7.0 ms) and cached, and an unknown repo raises the
  same 400 message the Python does. Live parity: unscoped, repo-scoped
  (1882/28 × team/person), caps 5/200 and caps at the maximum — all bodies equal
  to the Python path, no fallback logged.
- **Measured live, warm:** unscoped 1882 ~0.20 s; repo-scoped 1882 **0.17 s**,
  28 **0.09 s**; caps 5/200 **0.20 s**; unknown repo 400 in 0.9 ms — against
  0.66–0.87 s for the Python path.
- **Still falls back, by design:** a missing extension, and a cold window whose
  policy-lab artefact Python has not computed yet (it computes and persists it,
  then the extension serves it).
- Tests 2,795 / 626 subtests, scrape 126; the seven scoped/capped parity cases
  are in `tests/test_rust_compute.py`.

## v0.58.1 — the port's source is in the repo

- **PR #1 is merged**; `rust/msp-insights` (the port) and `rust/msp-insights-py`
  (the PyO3 extension + `build.sh`) live in `main`, so the `.so` the service
  loads can be rebuilt from the shipped source rather than from a branch.
- **The first merge took the pre-amend branch head**, whose tree still carried
  the tenant name in `spike.py` and the seam doc. The repo's own guard
  (`tests/test_no_production_identifiers.py`) failed on it, the merge was reset,
  and the amended branch was merged instead (`e60346a`). The two historical
  commits the guard accepts (`805f923`, `9f111f7`) are untouched — purging them
  is the owner's call and was explicitly deferred.
- **Verified after the rewrite**: suite 2,793 / 615 subtests, scrape 126,
  extension rebuilt from `main`, live body 0 differences at four configurations,
  no fallbacks; `git log --all -S` shows only the two accepted SHAs.

## v0.58.0 — the insights compute can come from Rust

- **The route can be served by the port**, behind `MEGASPEED_RUST_INSIGHTS=1`
  (now set in `~/.config/megaspeed/env`): `server/rust_compute.py` loads the
  PyO3 extension, keeps one court per (store, tenant, calendar, stamps) and
  returns the body the route already returned. Measured on the live service,
  days=1882: **0.34–0.38 s warm against 0.66–0.82 s**, bodies identical at four
  configurations (28/1882 × team/person).
- **Python is the fallback, never silently.** `?repo=`, non-default
  `size_commits`/`size_lines`, a missing extension, and a missing policy-lab
  artefact all fall back to `_insights_payload` with a logged reason. The first
  cold window after a store change still computes the lab in Python.
- **One court, not two**: the extension owns the reconstructed court; the
  Python bundle is only built when a fallback runs. The extension reads the
  same advice artefact and calendar config (`MEGASPEED_TENANTS_DIR`,
  `MEGASPEED_CALENDAR_CONFIG`), so the key matches.
- **Build/install**: `rust/msp-insights-py/build.sh` (from the port branch)
  builds the cdylib and installs `msp_insights.so` into the venv's site-packages;
  `MSP_DUCKDB_DIR` must be a path the service can see — `PrivateTmp=yes` hides
  `/tmp`, so the library lives in `~/.local/lib/duckdb2/`.
- **Tests retained and extended**: `tests/test_rust_compute.py` asserts the
  extension body equals `_insights_payload` at four configurations and that the
  flag-on route matches the default path; it skips when the `.so` is absent so
  the suite stays green anywhere. Suite 2,793 / 615 subtests, scrape 126.

## v0.57.1 — a fractional second no longer walks the calendar

- **The day walk was still paying for every story.** v0.57.0's calendar rewrote
  business hours onto integer-microsecond running totals, but kept the old
  fractional-second escape hatch: a bound with microseconds went to the uncached
  day-by-day walk. The store's snapshot carries microseconds
  (`21:47:47.896222`) and every story is priced against it, so **245 spans per
  request** took that walk — 0.107 s of `waiting_time_decomposition` on *every*
  call, not just the first. Nine Jira blocks had tripled against `fce3a24`
  (`carry_over` 0.036 -> 0.065, `jira_conformance` 0.038 -> 0.068,
  `worklog_cross_check` 0.025 -> 0.133) while the rules blocks stayed flat.
- **The fix is one deletion.** The totals are integer microseconds, so a
  fraction is just more microseconds and `F(t2) - F(t1)` is exact. Measured
  paired, interleaved: `metrics_total` 0.84 -> 0.59 s, `jira_metrics_total`
  0.36 -> 0.12 s, cold **1.91 s** (was 2.13), warm **0.61 s** (was 0.85), HTTP
  cold **2.02 s** / warm **0.62 s**.
- **Payload unchanged.** Team and person digests identical on `days=28` and
  `days=1882` apart from `generated_at`; 65,257 priced spans audited against the
  walk, 269 of them fractional, max difference 0.
- The 126,000-case oracle compares within 1e-9 when a bound is fractional (the
  walk adds two rounded floats per fractional day; one ULP was observed) and
  exactly otherwise.

## v0.57.0 — prd/73, second pass: the load halved and the rules hoisted

Six units worked the same request from both directions: one Rust port to find out
what the language was worth, five Python units to take what it proved. The answer
to the first question is in PR #1 and in `docs/perf-db-engine.md`; the answer to
the second is here.

- **The database is not the problem.** Instrumented end to end: SQL is **5.7 %** of
  a cold payload (0.169 s of 2.977 s over 24 queries, slowest 34.6 ms), the native
  format already beats Parquet (60.1 vs 70.7 ms for a full 85,895-event scan), and a
  Rust read of the same tables is 0.159 s against Python's 0.169 — parity. An
  infinitely fast engine would save 0.169 s cold and nothing warm.
- **Loader — one pass over the log.** Attribute JSON parsed once, one walk per PR,
  one price per interval: the bundle 1.214 -> 0.887 s in a paired measurement, with
  the payload hash unmoved on both windows.
- **Calendar — a span is an instant's own fields.** Integer instants, the offset
  probed once per UTC day and remembered, positional prefix sums: `business_hours`
  0.098 -> 0.054 s over 91,778 spans, bundle 0.758 -> 0.658 s.
- **Rules — one court pass per request.** The ~20 blocks each walked the same 34,723
  intervals; they now fold over one window-scoped pass. Paired CPU 0.7452 -> 0.5797
  (-22 %), `time_to_merge` 0.023 -> 0.007, `review_cost` 0.016 -> 0.002.
- **A drill-down row order was hash-ordered**, found by comparing the service's body
  with a fresh process: `reviewer_responsiveness` rows are per (person, PR) and tied
  on every component of `_drill_order`'s key, so four PYTHONHASHSEED values gave four
  bodies. `person` is now the last resort; three seeds across four request shapes
  give identical digests, which is the precondition any byte-identical consumer needs.
- **The concurrency test measured the wrong end of the wire.** It asserted the stub
  server never saw four simultaneous handlers; the stub decrements only after
  `wfile.write`, so a handler can outlive the client's read. The count now wraps
  `_classify_one` — what a worker actually runs — and asserts exactly 3.
- **Measured, quiet box**, `/api/insights?days=1882`: cold **2.20 s** (was 3.37), warm
  **0.88 s** (was 1.09), HTTP cold **2.31 s** / warm **0.89 s**. Payload 1.22 MB,
  byte-identical to the service apart from `generated_at`.
- Tests: 2,787 pytest / 607 subtests, 126 scrape, 995 node, 134 plugin.

## v0.56.0 — prd/73 measured, then optimised

The PRD said 25 s cold and blamed a 33.5 s policy-lab simulation. Both were
obsolete: prd/77's cache answers the lab in 0.00 s, and the 13.56 s `first touch`
is the operating system reading 77 MB of DuckDB, not Python. Real compute was
**3.37 s cold / 1.09 s warm**, and `tools/bench_insights.py` now measures exactly
that, through the function the route calls, so compute is separated from HTTP,
JSON and gzip.

- **Loader — one read and one parse per row.** One cold bundle made 99,563
  `json.loads` calls and parsed the PR rows **twice**: prd/22's refs and prd/63's
  line counts each ran their own `object_type='PR'` scan over the same file. The
  whole `objects` table was read (44,964 rows) to keep 4,779 of them. Now the two
  entry points share one parse, objects are read by type, `_state_after` advances
  in place instead of copying four collections per event, and `_event_ts` skips a
  timezone round-trip for 79,626 naive timestamps. `_analysis_bundle`
  1.40 -> 1.12 s CPU.
- **Jira — each story fact derived once.** `metrics` 1.563 -> 0.556 s profiled;
  a segment reads its own slice instead of iterating every touch, `week_floor`
  is bucketed per week rather than called per sample, and status pairs come from
  one pass. `rules.insights` 1.47 -> 1.11 s.
- **Calendar — the day table is built once.** `_window_for_day` was called
  532,578 times per request and is now gone; `business_hours` replays
  1.678 -> 0.289 s (5.8x) over the same 162,756 calls, bit-identical. `iso` gained
  a cached date part: 0.275 -> 0.138 s profiled.
- **A drill-down now ends in a total order.** `reviewer_responsiveness` rows are
  per (person, PR); two reviewers of one PR with equal hours tied on hours, on
  `affected` and on `object_id`, so the order fell through to dict insertion —
  hash order. Four `PYTHONHASHSEED` values gave four different bodies for the
  same request. `person` is the last resort of the sort key; three seeds across
  four request shapes now give identical digests, which is also the precondition
  for any byte-identical consumer.
- **Measured result:** cold 3.37 -> **2.52 s**, warm 1.09 -> **0.73 s**, HTTP
  cold 2.56 / warm 0.72 s. The payload is unchanged: 1.22 MB, byte-identical to
  the service apart from `generated_at`, which is the request clock.
- Tests: 2,751 pytest / 2,832 subtests, 126 scrape, 995 node, 134 plugin.

## v0.55.0 — exploratory testing, round two: five charters, one data-integrity P0

Round two attacked the same surfaces from different angles: interruption and
idempotence, identity and time, agreement between routes, and the copy path as a
contract. Each finding was reproduced before it was fixed and carries a test that
fails on the pre-fix code.

- **GitHub ingest — P0: a torn identity map re-allocated every pseudonym.** A
  half-written `identity.json` was read as "no map yet", so the scrape invented a
  fresh pseudonym for every actor and exited 0 with a bundle that looked fine: one
  person became many, silently, for the whole run. Every other verb that reads the
  map already refused a bad file; the scrape, which is its writer, was the one that
  accepted it. It now refuses by name, and `save()` is tmp-file + `os.replace`, so
  this build cannot produce the torn file. `cursor-adopt` also refuses an entry
  that is not an object instead of dying inside `dict()`. Seven kill points (torn
  `.part`, events-without-objects, spool-without-cursor, mid-PR, mid-page, mid-tgz)
  each resumed exactly once; prd/104 §8.12 now records what lived only in the code.
- **Jira ingest — P1: an event could be stamped before the ticket it belongs to.**
  `link_added` took `min` of the two ends' creation where a link exists only once
  both exist (`max`). "Membership at start" was stamped at the sprint's start even
  when the ticket did not exist yet, labelled `at_start: true`: on the live store
  **170 `sprint_added` events sit up to 34.6 days before their own ticket's
  creation, all 170 claiming committed-at-start** — the number that separates
  committed from adopted work. Both are clamped now, and the clamp is counted.
  Identity drift is recorded rather than guessed: an email on two raw keys links
  neither (it used to merge a third account in), a renumbered account with a stable
  email records `alias_of`, and the report prints the `rekey --map` line. A
  repeated natural key in a bundle — two overlapping changelog pages — used to
  abort the whole import on a PRIMARY KEY conflict; it is dropped and counted.
  Unresolved sprint references are counted at write time: the 29 dateless bands
  the server round previously had to discover after the fact.
- **Server — P1: the `days` window collapsed to the first event, and inverted.**
  On a nine-day-old store `/api/insights?days=28` answered
  `window {start: as_of-5d, days: 5}` while `/api/query` answered `as_of-28d`; with
  an ingest watermark before the events it produced `start > end` and `days: 0`;
  a story-only store answered 0 epics for `days=3650` where 12 exist. One inclusive
  rule now, and the two callers that had come to depend on the clamp were fixed
  with it (simulation calibration would have moved arrivals from 4.0 to 0.022 per
  day). The catalogue no longer advertises `p95` beside an `aggs` list that refuses
  it, and a digest that caps rows says "rows are K of N, order first" (live:
  reviews 6 of 77, worklog 6 of 54).
- **UI and plugin — the copy path is a contract.** `impactCell` had been fixed to
  say `none` for zero dependents; the export still printed `—`, which reads as
  unknown, on 19 of 20 live rows. A pipe in a value added a column and a newline
  split a row in every Markdown export; `mdCell` now escapes each cell and
  `mdLink` escapes a link's label and destination (a GFM table splits the row
  before it parses the link), across the eight exporters that emit pipe rows. A 304
  was classified as a redirect with advice to fix a working proxy config; an absent
  `retry_after_ms` became "retry in 0 ms" and shadowed the server's own
  `Retry-After`; a 204 was "response is not JSON"; an id already starting with `S`
  got a second prefix (`S1` -> `SS1`). Each is now named for what happened.
- Tests: 2,739 pytest / 580 subtests, 126 scrape, 995 node, 134 plugin.

## v0.53.0 — the repeatable airgap loop (`tools/airgap.py`)

- **`check` / `run` (laptop) / `apply` (server)** replace the hand-typed
  PowerShell env ritual. One local `airgap.toml` (never committed; example in
  `tools/airgap.example.toml`) holds the Jira URL, credential, project, team id
  + field, target/link fields and paths. The child scrape gets a **clean
  environment** — every inherited `MEGASPEED_*` variable is stripped — so a
  stale value from an earlier attempt cannot change the scope.
- **`run`** executes the incremental Jira scrape, derives the `--keys-only` key
  file from the Jira bundle's declared ticket-key scope (so the hans capture
  keeps exactly the team's PRs), runs the offline hans scrape from the capture
  directory, then writes `manifest.json` + `SHA256SUMS` next to the bundles and
  prints the `scp` and `apply` lines. `--dry-run` prints redacted commands.
- **`apply`** verifies bundle sizes and sha256 before touching anything, stops
  the service (optional), backs up the store, imports in manifest order, runs
  `--verify` against the manifest's ticket projects, and restarts; on any
  failure it restores the backup (or removes a store it created) and restarts.
- Tests: `tests/test_airgap_tool.py` drives the real script against a synthetic
  hans capture: check, dry-run redaction, a real run → manifest, apply → store
  verified, tampered bundle refused before import. 2,208 pytest / 533 subtests.

## v0.54.2 — exploratory testing: three surfaces, three P0s

Three exploratory runs (a charter each, 75 minutes each) attacked the surfaces
the mutation round only measured. They found six shapes a green suite could not:
the store could keep a label twice, a resume could trust a spool that did not
add up, a computation could lose the sentence that says it lost rows, and three
answers were simply not answers.

- **GitHub ingest + operators — P0: import after `rename-repo` resurrected the
  old label.** Rename `A → B`, then import a bundle made before it: 445 → 661
  events, 43 → 65 PRs, contract OK, the same PRs alive under both labels. The
  rename now records the mapping (`repo_renames`) and `import` rewrites an
  incoming old label to the canonical one before writing (chains followed, dry
  run records nothing), so the second import reports `remapped_rows` and adds
  nothing. Also: `--limit` no longer moves the event watermark; `--full` is
  reproducible (the per-PR head is ignored on a rebuild); the progress banner
  names the GitHub scope; a `StateLock` refuses a second run on one state dir and
  takes over a stale one; a corrupt `prs.json`/`watermark.json` is a refusal
  instead of a silent full re-read; a 404 repo no longer costs the other repos
  their bundle; `pseudonym-rebind` reports shared-email/duplicate-id ambiguity;
  each request carries its query parameters once.
- **Jira ingest — P0: a spool that is valid JSON but short was trusted.** A torn
  write on a line boundary left 135 events on disk, 20 issues "checkpointed", and
  a resume that wrote 2,229 of 2,364 events while reporting `complete: true`.
  `bundle.read_spool` now reconciles the manifest's counts as a lower bound (more
  rows than counted is legitimate; fewer is a `BundleError`), so the shared
  Bitbucket resume path closes the same hole — verified: 2,364/2,364, recovered.
  Also: `expand=changelog` truncation is paged or counted and leaves the issue
  unsettled; an empty search page with rows promised is an error, not the end;
  requested-but-absent keys are reported (`keys_not_found`); one bad issue can no
  longer abort a walk; worklog edges are counted and nameless actors no longer
  collapse into one pseudonym.
- **Server, UI and plugin — the silent-loss fix first: `digest._fit` deleted the
  sentence that says rows were dropped.** The note's bytes are now reserved and it
  leads `caveats`, so prose trimming can never reach it first. `/api/sprints`
  ignored its `days` window (136 bands beside a digest's 14) and now filters it,
  labels every band `S<id>`, and lists the 29 **dateless** bands only when no
  window is asked — with a `sprint_dates` gap naming the count, because they are
  the only evidence of an ingest gap. `raw` never rewrites a path; an absent value
  renders `—`, not `0 min`; a 302 is a refused redirect rather than "the server is
  down" and a 429 carries its wait; caps are enforced while reading; `rowState`
  and its text twin share one classifier; `days=0`, `from > to`, and an oversized
  `/api/events` are 400s; a pre-history window says so. `p50` deliberately stays
  nearest-rank (changing it would rewrite every recorded `v:2` answer) and the
  estimator is now stated in `describe {what:"metric"}`.
- Tests: 2,668 pytest / 580 subtests, 116 scrape, 979 node, 124 plugin.

## v0.54.1 — progress with an ETA, and the mutation testing round

- **Progress a long run can be read from.** The scrape line gains
  `done/total (N%) · ETA ~mm:ss` when the caller has a denominator (a `--limit`,
  the GitHub reduce phase's planned PRs, a bounded fixture run) and prints
  neither when it does not — an unbounded early-stopping walk has no total and
  does not invent one. The GitHub collector ticks per list page and per reduced
  batch, so both phases report; before this it ticked never.
- **Three mutation-testing runs and their close-out**, each a measurement first:
  prd/104 **100 %** (130/130 re-run), Jira **63 %** (314/499), Python server
  **78 %**, UI+plugin **88 %**. Every survivor was classified *tests missing*,
  *real defect* or *equivalent* — the equivalents are named in the reports.
- **What the runs found, and the fixes:**
  - `prs.json`'s `done` flag: a closed PR that received a push after the last
    read could be marked settled and never fetched again (tests now pin both
    directions of `_head_moved`);
  - the approval-loss caveat read a `NULL` push count as "measurable" — now
    "did not record", with one direct test per `source_facts` field;
  - a close after a merge classified as a decline (`CloseEventTests`);
  - the Jira capped-run cursor, the walk's `ORDER BY updated ASC`, and the
    overlap **tie** (an issue moved exactly onto `watermark - 72h`);
  - 18 sprint-cursor mutants in one function, closed by reporting
    `walked_sprint_ids` and pinning three runs — plus a fixture that shared
    mutable constants between generations;
  - a **false cross-forge caveat on the live store**: `flow` counted sources
    rather than forge families, so `{bitbucket-dc, hans, jira-cloud}` withheld
    `Δ review rounds`; `PR_FORGE` now maps sources to families;
  - `/api/events`' default order and `(ts, event_key)` tie-break, `_fit` in both
    digests (which rows survive, the caveat, `over`), the 60-point cap,
    `WIRE_BYTES`, `rowState` (a blocked PR rendered the green "ready" pill);
  - the plugin's **redirect refusal, `/raw` allowlist anchor, backslash guard,
    credential rejection, `byteLength` (UTF-8 bytes, not UTF-16 units) and the
    titles header**.
- **`tools/memcap`** wraps any command in a memory scope; the host has no swap,
  so the DEV docs now state the sizing rule, that a cap covers a `-n 8` fan-out,
  and how to read a kill (exit 137 plus the journal). The dead
  `harness.CHUNK_THRESHOLD` is gone (the browser decides the frame size).
- Tests: 2,618 pytest / 572 subtests, 113 scrape, 973 node, 118 plugin.

## v0.54.0 — GitHub as an ingest source

- **A forge-neutral activity contract.** The reducer no longer reads a forge:
  `ingest/forge.py` defines `Activity` (kind, at, actor, natural, payload, raw)
  and a closed `KINDS` set, with an adapter per source. Parity is a test, not a
  claim: three goldens (a synthetic pipeline, a DC capture, and a *rich* capture
  with a manual unapproval, an inline and a PR-level build status, a
  rescope-shaped `UPDATED`, a resolved thread and a deleted comment) were frozen
  on the pre-refactor code and must reproduce row for row.
- **The GitHub read path** (`ingest/scrape --github`): a REST list walk with
  early stop and an ETag cache (304 costs nothing), a batched GraphQL detail read
  (five PRs per request, ~1 point/PR at 0.9 s), the PR's own event stream
  (reviewer add/remove, draft/ready, reopen, dismissal, merge), reviews, both
  comment kinds, commits, check runs and legacy statuses. Pagination follows
  every connection; a schema or per-alias error is a **failure**, never "the PR
  does not exist"; a failed PR writes no cursor and does not advance the
  watermark (the run exits non-zero), and `--full` really re-reads.
- **Fidelity is labelled, not guessed.** A force push is exact in both
  directions (`HeadRefForcePushedEvent` carries `beforeCommit`/`afterCommit`); a
  fast-forward push is a snapshot delta; approval loss is derived from the
  dismissed review's commit vs the head; thread resolution has no timestamp, so
  `closed_at` is the observation instant with `observed: "snapshot"`. The run
  report counts `pushes_force`/`pushes_inferred`/`pushes_unobserved_h`,
  `not_read`, `not_mapped`, `truncated_connections`, `team_requests`,
  `dismissals_out_of_window`, and checks the counter identity at run time.
- **Identity** is keyed `gh:<id>` (never the login), with commit-email linking
  and a ban on numeric tokens; `pseudonym-rebind` reports matched/ambiguous/new.
- **One repo, one person across the change of forge**: `rename-repo` (with
  `--map` for a renumbered PR and `--verify-content` for a per-PR check),
  `cursor-adopt` for the per-PR cursor, and ref digests keyed on a label that
  does not follow the forge.
- **The digests say what changed meaning.** A mixed-forge store declares the
  push-history and approval-loss caveats, withholds a cross-forge review-rounds
  delta, and carries the run's dismissal counters through `ingest_runs`.
- **Gates**: `tools/gh_probe.py --schema` (is the query legal today?) and
  `tools/gh_smoke.py` (real scrape → import → verify, asserting the counters
  reconcile). Measured on a public repository: `prs_kept=3`, `events=31`,
  14 requests, `contract OK`. `docs/GITHUB-SWITCH.md` is the operator runbook.
- Tests: 2,492 pytest / 572 subtests, 99 scrape, 957 node, 104 plugin.

## v0.52.0 — folded series buckets (`monthday`, `monthweek`)

- **A folded axis** joins the four contiguous ones: many disjoint intervals (one
  per month) collapse onto one recurring position, so "the 1st" or "week 2" is a
  point. `monthday` is 1..31, `monthweek` is `1 + (day-1)//7` (five positions —
  day 29 starts week 5). Every sample lands in exactly one position, so the
  points still sum to the window total.
- **The point says what the fold held**: `monthday`/`monthweek`, `label`, `days`
  (calendar days carrying the position), `business_days` (weekdays), `months`,
  `n` and the aggregates — and no `start`/`end`/`partial`, because a fold has no
  interval. The block carries `bucket_axis {kind:"folded", unit, positions,
  folded_over:"month", business_days:true, calendar:"weekdays"}`.
- `gap`, `group_by`, cohorts, `window_kind`, `min_n`, `explode` and `order_by`
  behave as on a contiguous axis; `order_by` may name the position key. The
  grammar is additive (`document_version` 2, `CATALOG_VERSION` bumped); an old
  `bucket:"month"` document answers byte-identically (golden test).
- Folded series are exempt from the 3,584 B wire guidance (a 31-position fold
  cannot be trimmed without dropping positions); the plugin's 8 KB wire cap and
  the 16 KB tool budget are the backstop. Contiguous series keep the refusal.
- 2,200 pytest / 533 subtests, 99 scrape, 957 node, 104 plugin.

## v0.51.1 — one 16 KB tool budget; person-scope counts

- **The cap no longer shapes the API.** One `TOOL_BUDGET = 16 KB` for digests,
  `describe` and `what_next` (which had grown to 6.6 KB under a documented 8 KB
  "exception" to a 4 KB rule); the query wire cap is 8 KB. Measured before the
  change: `describe index` 4,022 B of 4,096 and `dimensions` 3,950 B — the cohort
  block from prd/100 did not fit, which is why it needed its own section. The
  truncation caveat now derives its number from the budget, and the plugin's four
  cap constants are the same number instead of four answers. A soft test keeps
  any digest or brief that drifts past 8 KB a deliberate act.
- **The person digest keeps its shape.** With 16 KB the `person` route no longer
  truncates a 20-row answer (it kept 10 of 20 before): nothing was reshaped for
  the old cap, so the raise is the whole fix.
- **`what_next(people=[…])` counts only the named people** in `per_person`: a
  structural blocker names every pending reviewer, and listing the others
  contradicted `scope.people`. A person scope now also carries the caveat that
  it is the ranked candidate list — the `person` digest lists every owed and
  waiting item, so its counts can be larger.
- 2,181 pytest / 533 subtests, 99 scrape, 957 node, 103 plugin.

## v0.51.0 — the person axis

- **Direction on the holder point.** `direction: owes|waits`, defaulting to
  `owes` so an undirected document returns today's rows; `document_version` 2
  accepts 1 and echoes 2 (additive, the registry's promise holds);
  `CATALOG_VERSION` bumped. `person` + `direction` narrow `/api/delivery` before
  rank, with `of` carrying the unfiltered population.
- **The charge clock.** `turn_h` is the person's open episode — hours since
  *their* charge opened (enlistment, or a sentinel's gate), continuous across
  handovers, restarting on remove/re-add; `asked_since`, `charged: false` for a
  gated sentinel. `phase_h` walks the shared `phase_of` (now also the ticket
  page's `_ball_phase`, deleting the fourth derivation); `open_h` never reuses
  `age_hours`. `people`'s `oldest_h`/`median_h` consume the episode and the
  false "concurrent holders share the same wait" caveat is gone.
- **`GET /api/digest/person/{pseudonym}`** (tool `person`): one flat `rows` list
  with `row_type` (`review_owed`, `author_waiting`, `service_wait`) and an
  exported field allowlist, both directions in every answer, `person_kind`, a
  stated zero for no debt, and a 404 with prd/99's address forms for a non-actor.
  A PR the brief diagnoses (`no_reviewer`, `duplicate_ticket`, `stale_done_pr`)
  keeps the brief's kind and action here too (one `diagnose`).
- **`what_next(people=[…])`** *selects* the person's instances from the team's
  candidates built on unfiltered facts, so it cannot contradict the brief;
  `instances_matched`, `kinds_matched`, `per_person`, `scope {kind, people,
  population, of}`; the roster stays unfiltered. `people` reports `capped`.
- **Vocabulary.** `stalled` (no movement past 3× the phase median with a 40
  business-hour floor) beside `stale`; `cause` refines `kind`; `structural_action`
  sits beside the per-person `actions`; `court: ready|ci` for service waits;
  blocking edges name direction, window and tense; assignee work with no PR is a
  named gap.
- Reviewed twice (`docs/review-102.md`, `docs/review-102-impl.md`); the code
  review's P1–P10 are closed in `d1b2e91`. Tests: 2,180 pytest / 533 subtests,
  99 scrape, 957 node, 103 plugin.

## v0.50.1 — the portfolio names its cycle population

- `GET /api/digest/sprints` labels each row's `cycle_p50`/`cycle_p85` with
  `cycle_basis` ("PRs opened in the sprint, open→merged") and carries the
  portfolio's `definitions` block, because the single-sprint digest's p50 is the
  **closed-in** cohort — two legitimate populations that must not share a bare
  name.
- Placeholder future sprints (state `future`, nothing in sprint) are not rows;
  they are board artefacts with no history.
- 2,132 pytest / 533 subtests, 99 scrape, 97 plugin.

## v0.50.0 — the tool contract, cohorts and clocks, evidence

Three PRDs from one sprint analysis and one ingest weekend.

- **prd/99 — addressable objects, strict inputs.** `sprint` accepts `S352`, `352`,
  `18568` and `active|next|previous|latest`, resolved server-side against the
  sprint clock (never "newest row"), echoing `resolved {id,label,form}`; an
  ambiguous address is a 409 with candidates. Every digest tool now validates its
  arguments against the declared schema, so an unknown key is `unknown_field`
  with `valid` instead of a silent default (the bug: `sprint({sprint: 17988})`
  answered the *active* sprint). Aggregate aliases (`median`→`p50`, `avg`→`mean`)
  are accepted and echoed in `accepted_aliases`; `describe what=addresses`
  publishes the vocabulary per family.
- **prd/100 — one fact, one population, one clock.** Dimensions gain cohorts
  (`sprint_member` / `sprint_primary` / `sprint_current`, `epic_member` /
  `epic_primary`, `state_now`); the bare names stay as deprecated aliases that
  resolve to the primary cohort and are echoed in `dimension_cohorts`. The sprint
  digest gains `clock` (`basis: close|snapshot`, `closed_at`, labels), closed
  outcome KPIs measured at close with `at risk (as of now)` separate, `closed_on`
  and its length instead of "day N of M", and `carry_out` naming the destination
  sprint. A closed sprint page no longer emits day counters. New
  `GET /api/digest/sprints` is the portfolio ("how did the last N sprints go"),
  and `/api/query/catalog?section=cohorts` publishes the cohort table (the index
  carries the names only: the 4 KB describe budget).
- **prd/101 — operations that prove their effect.** The bundle corrector reports
  a delta and fails on zero (exit 3, artifact removed), refuses an existing
  output before any network, and re-reads what it wrote (exit 4 on a missing
  change). The import gate validates the artifact against its own scope, the
  store-wide audit uses the criterion the runs agree on and reports
  `scope {criterion,source,n}` (n = 0 is a failure), and every command prints
  config/db/tenant/identity/state with the same under `meta` in `--json`.
- Tests: 2,106 pytest / 533 subtests, 99 scrape, 957 node, 97 plugin.

## v0.49.6 — a scoped import no longer rejects a mixed store

- **Cause:** `import` verified the whole store against the *bundle's* explicit
  ticket-key set. A store that already held a prefix-scoped run (hans, or a live
  Bitbucket scrape) carries PR ticket keys the Jira team scope never asked for,
  so importing a Jira bundle afterwards failed with thousands of
  `objects.ticket_keys … outside the configured ticket keys` and rolled back --
  even though every rejected row was legitimate.
- **Fix:** the store-wide audit uses the bundle's explicit set only when every
  run already in the store agreed on one (`store.imported_scope`); otherwise it
  falls back to the configured project prefixes, which is what `--verify`
  already does. The bundle's own rows are still checked against its scope
  before the merge, so nothing outside it can be imported.
- Regression test: a prefix-scoped fixture import followed by a one-PR bundle
  declaring only that PR's keys (rejected before, imports now).
- 2,071 pytest / 533 subtests, 99 scrape.

## v0.49.5 — a relative state dir broke the whole git cache

- **Cause of `push_class`/`diff_size` = `repo_unavailable` on every PR:** the
  classifier ran `git -C <state>/git init --bare <state>/git/<REPO>.git`. With a
  **relative** `--state-dir` git resolved the second path inside the first, so
  the bare repo landed at `<state>/git/<state>/git/<REPO>.git` while every later
  `config`/`fetch` used `<state>/git/<REPO>.git` — a path that never existed. The
  classifier swallowed the `GitError` and labelled every push `other`.
- **Fix:** the cache root is resolved to an absolute path at construction, and
  `init --bare` now names the repo (`path.name`) instead of repeating the path
  git already changed into. Regression test builds a cache from a relative root
  and asserts the remote URL is set there, with no nested state dir.
- **`tools/fix_push_class.py`** now refuses to write a bundle that gained
  nothing: it counts applied `push_class` labels and measured sizes, and on zero
  exits 3, prints the classifier's reasons, and removes the output. A
  byte-identical bundle looked exactly like a successful correction.
- 2,070 pytest / 533 subtests, 99 scrape.

## v0.49.4 — the bundle corrector

- **`tools/fix_push_class.py`** reads a scrape bundle, re-fetches only its PRs,
  runs the normal `PushClassifier` against the git cache, and writes a corrected
  bundle: `pr_pushed`/`PRREV` `push_class` and the PR object's
  `lines_added`/`lines_removed`. It refuses to overwrite `--out` before any
  network work. Import the corrected bundle instead of the original; event rows
  already imported are `INSERT OR IGNORE`, so this is the pre-import path.
- Two tests pin the refusal (byte-identical existing `--out`) and the help
  contract. 2,068 pytest / 533 subtests.

## v0.49.3 — the same resume guarantee for Jira

- **Jira's version of the hazard was the per-issue claim**, not the watermark: a
  checkpoint wrote `jira_issues.json` entries with the run id while the rows lived
  only in the spool; a bad resume reset the spool and left those issues "seen"
  forever, even in later wide-window runs.
- **Ported chain + ordering:** in-flight marker (complete false, chain) → identity
  → spool → `jira_issues.json` → sprint cache → cursors. The chain records the
  start watermark and run ids; recovery drops only that chain's claims, rewinds,
  quarantines the spool as `.lost-<ts>`, and reprocesses. No chain → abort with a
  restore/reset/`--full` message. `--full` states that it drops staged rows.
- **Tests:** 8 cases, including a 101-issue corpus with 20 checkpointed issues and
  the deleted-spool shape (`staged − bundle = ∅`), the stale-claim case where a
  later narrow run must still re-emit them, torn spool kept aside, marker-only
  crash, and chain written/cleared. 2,066 pytest / 533 subtests, 99 scrape, 957
  node, 85 plugin.

## v0.49.2 — a bad resume can no longer lose checkpointed rows

- **The failure:** a 144-PR live run checkpointed, hibernated, and resumed into
  an 11-PR bundle. The checkpoint had advanced `watermark` + `prs.json`, but the
  rows lived only in `<out>.parts/`; when the spool was unreadable the code reset
  it and started from the advanced cursor. The PRs were "seen", their events were
  gone, and the final bundle could not contain them.
- **The fix:** checkpoint order is now marker (`complete:false` + chain) →
  identity → spool → `prs.json` → advanced cursors. A run records its
  `started_watermark`, per-repo start cursors and the run ids whose rows are only
  in the spool. On a missing/torn spool it **rewinds** that chain, drops only
  those `prs` entries, quarantines the spool as `.lost-<ts>` (never deletes it),
  and reprocesses; with no chain recorded it aborts loudly instead of skipping.
  `--full` says it is dropping staged rows.
- **Tests:** 8 new cases, including the exact shape (24-PR run, >10 checkpointed,
  spool deleted → staged − bundle = ∅) and a marker-only crash before the first
  row. 2,058 pytest / 533 subtests, 99 scrape, 957 node, 85 plugin.
- `ingest/scrape_jira.py` has the same shape; the port is the next unit.

## v0.49.1 — the what_next QA correctness pass

- **Every active person, always.** `what_next` has an explicit **8 KB** budget (the
  4 KB rule still applies to `query`/the digests) and a trim order that never
  drops a requested blocker, an active person, their `next`, or freshness. At
  `blockers=3` the live brief now has **8/8 active people**, including LaNo
  (resolve stale `#11030`) and MaRa (merge `#11091`); `blocks=10` likewise.
  `include_idle` actually lists the idle people.
- **One diagnosis per item.** A PR/ticket appears in at most one blocker kind;
  stacked is suppressed under duplicate, and no reviewer/oldest exclude covered
  PRs. `blocker_total` is kinds (5), `blocker_instances_total` is instances (6).
- **Duplicate tickets are the authors' decision.** `people` = the PR authors
  (FuSu/MaRa), reviewers are in `waiting` with "hold until the duplicate is
  resolved".
- **A stale action names the Done ticket.** `#11096` → `DEMO-9714`,
  `ticket_state:"done"`, "check with the author"; LaNo's `#11030` →
  `DEMO-57507`, done.
- **Ownerless kinds have owners.** `no_reviewer` → "assign a reviewer" for the
  author; `oldest_open` → "push or close" (MaPa/#11093 gets an action).
- **Tool edges.** Unknown keys and a string `blockers` are rejected before the
  network (loader-open/validator-closed, zero requests); the `what_next` cap is
  8 KB with unique title counts; `query` exposes `offset` on rows/point and
  rejects it elsewhere.
- **Ticket flags.** `merged_open` stays the hygiene case; new
  `done_with_open_pr` covers "Done with any open PR" and is true for both
  `DEMO-57507` and `DEMO-9714`.
- Measured: blockers=1/3/10 → 3,817/4,592/5,107 B (idle up to 5,622), all under
  8 KB; 2,050 pytest / 533 subtests, 957 node, 99 scrape, 85 plugin.
- **Delta verification: ship with caveats** (7 fixed, 2 partly, no new blockers).
  Remaining: the real harness coerces `blockers:"3"` to the integer 3 before the
  plugin can reject it (it cannot see the string); and the repo fixture can put
  one PR in two kinds (`covered` tracks only the best item), though the live
  blockers=10 list is disjoint. Both are edge/coercion caveats, not wrong
  answers; fix with the next change.

## v0.49.0 — `what_next`: the morning brief

- **One deterministic call answers "what should each person do next?"**
  `GET /api/digest/what-next` and `tools.megaspeed.what_next`. `blockers` is a
  parameter, default **3**, range 1–10, echoed as `blockers_requested`; nothing
  assumes three. `blocker_total` says how many kinds fired (5 on this snapshot).
- **Ranking is documented and testable:** duplicate ticket (two open PRs on one
  ticket) > stale Done-ticket PR > blocked review > no reviewer > oldest open >
  stacked ticket, with age/pending additions and a deterministic tie-break. On the
  8-PR snapshot: duplicate ticket, Done-ticket PR, blocked review — the same three
  a human picked.
- **Per person:** primary next action (review, check-with-author for a Done PR,
  assign a reviewer, resolve/rebase, merge, or none), up to two alternates, and
  authored PRs; idle people counted or listed with `include_idle`.
- **Honest freshness:** `as_of`, `snapshot_age_h`, `fresh` (≤48 h) and a caveat.
  Live: 332 h old, `fresh:false`; the Slack post must say so. No titles server-side;
  the plugin annotates only if it fits, never shortening the brief.
- **Cold start fixed:** the query deadline now starts after the bundle resolves;
  `what_next` returns 200 on a 2.7 s cold build instead of failing.
- Measured: blockers=1/3/10 → 3,727 / 3,693 / 3,838 B, warm 0.2–0.4 s. 2,041
  pytest / 528 subtests (20 what_next tests), 957 node, 99 scrape, 81 plugin.

## v0.48.0 — query enrichments for the morning question

- **PR rows and the holder point are self-sufficient.** `author`, `ticket_states`,
  `primary_ticket_state`, bounded `stale_reasons`, `has_reviewer`,
  `reviewers_pending/approved` and `approved` now travel with the row. A Done
  ticket with an open PR (`DEMO-57507` / `#11030`) says so without a second
  query; `has_reviewer:false` finds the invisible work.
- **`entity: ticket`** exposes `open_prs`, `prs`, state, epic and the pending
  flags, so duplicate-PR tickets are one filter: `open_prs >= 2` finds the two
  open PRs on one ticket. It is the story source under the ticket vocabulary,
  documented as such.
- **Paging and story context.** `offset` on rows/point (with `rows_total` and
  `next_offset`), current `segment`/`waiting_hours`/`waiting_since` on story rows
  when measurable, and a complete catalog (`holder`, `wip`, `ticket`). The plugin
  schema now accepts `entity: ticket`.
- **Three calls, measured:** holder point 3,296 B / 87 ms; open PR rows 3,053 B /
  18 ms; tickets-by-`in` 2,851 B / 18 ms — 9,200 B total, all under 4 KB. This is
  the acceptance from prd/98; the `what_next` digest can now be built without
  re-deriving any of it.
- 2,021 pytest / 511 subtests (new `test_query_enrich.py`), 957 node, 99 scrape,
  71 plugin. `what_next` is next.

## v0.47.2 — the query QA verification's residuals

- **Unknown keys can no longer become silent unfiltered queries.** The plugin's
  tool schema is deep-opened so the OpenCode loader passes unknown keys through,
  while the plugin's own validator stays closed and rejects them with a precise
  `path` before any request. Proven against the real 2.4.3 loader: `filterss`
  now returns `invalid_document, path "filterss"` and **zero POSTs**; the old
  closed schema reproduced the 200 / 2,574-row bug. `row_limit` is still
  declared (so it is not stripped) and rejected.
- **`page_equal` is aggregate-aware.** It is true only when every requested
  aggregate is in the metric's page set: `review_wait` count/p50/p90 (p85 false),
  `cycle` count/p50/p85/p90, `wip` mean only, `first_review` count/p50/p85/p90,
  etc. A mixed block is false and names the offending aggregate.
- **`describe.values` gains `offset`** (schema + wire + cache key); the active
  sprint's band end resolves to the snapshot (`S353` → 2026-11-22T05:00:44Z),
  not null, and remains first.
- 1,998 pytest / 478 subtests, 957 node, 99 scrape, 71 plugin. QA verification:
  17/18 findings fixed, 0 blockers; the residual major and both minors are now
  closed, and the final delta check is **confirmed with two label nits**:
  `first_review p85` still claims `page_equal:true` although the page exposes
  median/p90 (no p85), and `describe.index.entities` omits `holder`/`wip`. No
  wrong numbers; fix these in the next change.

## v0.47.1 — the query QA's correctness pass

- **Cohorts now mean what the page means.** `cycle` completed is merged-only
  (28 d: n=77, p50 6.18, p85 20.84 = `/api/insights`); declined PRs are not
  completed samples. `first_review` counts a review that happened even when the
  PR is still open (n=84); `open` is "no human review yet". `merged_open` uses
  the canonical hygiene definition (1, not 2).
- **Exact counts are exact.** `count`/`count_distinct`/`last` are never
  suppressed, including zero. `page_equal` has one definition: default cohort,
  window kind, filters, no grouping/explode, no clip, a page counterpart; WIP
  gauge quantiles and `size_wait` are always non-page-equal, and compare requires
  both sides to qualify.
- **Point is current, not archaeological.** At the snapshot the holder entity
  returns the **8 open PRs** (was 2,574 closed ones with `stale_interval`), phases
  map `review`/`rebasing` correctly, and gap fallback applies only while a PR is
  open. Past instants still answer across gaps.
- **Rows are the entity, not a page's queue.** `epic` rows are the 71 EPIC
  objects (no orphan `epic_key` values); `pr` rows cover open/merged/declined
  (77 merged in 28 d) and dimension filters are applied instead of ignored;
  `group_by`/`min_n` on rows and `group_by` on point are rejected, not silently
  dropped. `describe values` returns all 80 people and pages sprints newest-first
  with the active S353 first.
- **Edges.** `gap` reaches the wire (zero buckets are 0); `row_limit` is rejected
  with a path; timestamp ranges accept ISO only (numeric bounds are `bad_filter`);
  summaries use each aggregate's own unit and label and omit rather than guess.
  Three S9 statistics return an explicit "two fit" budget hint.
- 1,994 pytest / 478 subtests (205 query tests), 957 node, 99 scrape, 69 plugin.

## v0.47.0 — S9: correlation, histogram and reference thresholds

- **`corr`/`slope` for pinned pairs only.** `rounds_cycle` (review rounds → cycle
  hours) carries the page's exclusions (pre-first-review pushes, approval-losing
  pure rebases, push-induced unapprovals, open cycles, declined PRs) and reports
  the excluded counts; live r=0.532, 4.12 h/round, n=244, equal to
  `rules.rework_loops`. `size_wait` (changed lines → first human review) reports
  `coverage` for partial diff-size capture; live r=0.119, coverage 1.0, n=263.
- **`histogram` uses the page's bins only** — no model-provided edges, no filters,
  no grouping. The PR-size ladder returns the same 177/90/15/1/… counts as the
  page (n=286, 1,255 B); requesting it on a metric without bins is
  `unknown_aggregate` with a hint to use `first_review`.
- **`reference` + `share_over`.** `population: all|previous|window` (default
  previous); the server computes the threshold and its own `n`, then counts the
  filtered samples at or above it, naming **both** populations. Live: previous
  p85 6.09 h (n=185), 74 of 286 reviews over it (25.9%, 1,567 B). A same-window
  threshold is allowed but flagged `threshold_circular: true`.
- Statistics may not mix with ordinary aggregates or leave `shape: aggregate`;
  series comparison remains out of scope. `document_version` stays 1; catalog
  version `2026-12-05.5`.
- **The query layer is now complete against the design**: S1–S10, five shapes,
  ten metrics, joins, absence, clipping, point, compare and S9. 1,960 pytest /
  478 subtests (171 query tests), 957 node, 99 scrape, 63 plugin. A QA pass on the
  layer itself is the next step.

## v0.46.0 — the query layer: point-in-time and compare

- **S4 point.** `at` defaults to `"snapshot"`; a future instant is
  `point_after_snapshot` naming the snapshot. `entity: holder` returns the interval
  row containing `at` with holders, pending, approved, phase and ball; a point in
  an interval gap returns the **preceding** interval with `stale_interval: true`
  and `gap_since`. `entity: wip` counts exact interval overlap per person at the
  instant (not the daily gauge), bots excluded, `page_equal: false`.
  `describe.annotations` / `values annotation` now read the store (empty here,
  stated).
- **S6 compare.** `previous`, `window` and `annotation` modes; `left` older,
  `right` newer, `delta = right − left`; each side is a full block with its own
  window, `n`, `n_basis` and `page_equal_note`; groups align and are dropped
  together; both `n`s always present. Completion metrics default to `closed_in`
  and are labelled non-page-equal; `created` + completed is `immature_compare`
  unless mature; `wip`/`in_flight_age`/`story_count` compare on their own kind.
  Annotation mode forbids `window`, splits on the annotation date with symmetric
  sides and clips at the snapshot; the store has no annotations, so that path is
  fixture-tested only.
- Measured live: holder at snapshot 826 B / 20 ms; WIP at a past instant 1,078 B /
  15 ms; `review_wait` 28 d vs previous 2,341 B / 40 ms (left n=57, right n=71,
  Δp85 +2.59 h). Compare lives inside one composite block in `blocks` (the plugin
  handles that placement).
- Still `not_implemented`: S9 (`reference`, correlation, histogram, share_over).
- 1,935 pytest / 478 subtests (146 query tests), 957 node, 99 scrape, 63 plugin.

## v0.45.0 — the query layer's second half: rows, absence, joins, clipping

- **S5 rows** for `pr`, `story`, `thread`, `worklog`, `sprint`, `epic` and
  `handover` with typed allowlists, `where` (eq/in/range), ordering that actually
  ranks (a row-key tie-break bug had made the key the primary sort), `limit` ≤ 25,
  `rows_returned`/`rows_total`, and a story timeline (`ts/activity/actor/state`).
  The PRD's own example now runs verbatim: open PRs waiting ≥ 40 h with tickets
  and holders, **1,034 B** through the plugin.
- **S8 absence** as boolean dimensions computed by the page definitions
  (`has_pr`, `merged_open`, `boundary_missing`, `unobserved`, `abandoned`,
  `never_reviewed`, `required`, plus target/link facts). Target and link facts were
  never ingested on this store, so `has_target`/`has_links` return the count with
  `pending: true` and a `gaps` entry — never a bare negative.
- **S7 joins.** `epic` on PR samples (many via tickets, default `primary`,
  `explode` only with `count_distinct`) and on story samples (one); `sprint` on
  stories (many across carries). Unknown epic keys join as
  `epic_state: "missing"` (98 of the 151 keys on this store). Blocks echo the
  policy and `n_basis`; a fan-out on a single-valued dimension is
  `fanout_not_allowed`.
- **`clip: true`** for overlapped metrics prices only the hours inside the window
  (holder business hours), reports `straddling_n`, and labels the block
  `page_equal: false`; the default remains whole episodes and page-equal.
- **Catalog** gains `describe entity` (seven entities, field types/units) and
  `describe values person|sprint` (sprint bands, ≤ 4 KB). Point key `phase`/`ball`
  fields wait for the point shape; `thread` rows carry no ticket key, so titles do
  not apply there.
- Measured: joins by epic primary/explode 15–30 ms warm; absence 14.7 ms; clipped
  vs unclipped mean 4.50 vs 4.96 h. Still `not_implemented`: point, compare, S9.
- 1,907 pytest / 478 subtests (119 query tests), 957 node, 99 scrape, 63 plugin.

## v0.44.0 — the query layer, first half: registry, emitters, tools

- **The registry is real, not a claim.** Ten v1 metrics (`review_wait`,
  `author_wait`, `wip`, `in_flight_age`, `cycle`, `segment_hours`, `throughput`,
  `first_review`, `rounds`, `story_count`) each have a sample emitter with a
  stable `sample_id`, a cohort/window contract and an equality test against the
  page function that defines it. `wip` is daily gauges; counts and `last` are
  exact and exempt from `min_n`.
- **`/api/query` (aggregate + series) and `/api/query/catalog`.** Closed document,
  snapshot-anchored relative windows, cohorts (completed/open/all/gauge_day/
  snapshot), `window_kind`, typed filters, ≤2 direct dimensions, aggregates and
  nearest-rank quantiles, suppression, limit 25, bucketed series with gaps/
  partial flags and whole-or-refused budgets, 3,584 B wire trim, per-block
  counters, `server_ms`/`bytes`/`query_id`, same-origin POST, tenant boundary,
  semaphore 2, cooperative deadline, per-tenant single-flight bundle cache and a
  result cache keyed by `catalog_version`.
- **The motivating question is answered in one call.** `review_wait` + `wip` for
  one reviewer at p50/p75/p85 (28 d) returns **1,612 B** through the plugin
  (1,724 B on the wire), with `review_wait` n=71, p50 0.56, p75 3.28, p85 6.14 h
  and `wip` n=29, p50 0, p75/p85 2. Earlier this needed a throwaway Python script.
  Catalog index is 3,554 B; cold query 1.5 s, warm tens of ms.
- **Plugin.** `describe` and `query` register as the twelfth and thirteenth
  tools; closed nested schemas, server errors passed through with `code`/`path`/
  `valid`, a single-block mechanical summary, catalog cached by version, and the
  full title layer (per-object `title_source`, `issuetype`, 120-char cap,
  tenant filename check, `titles_omitted` before any row drop).
- **Deliberately not implemented:** `rows`/`point`/`compare`, joined `epic` on PR
  samples and `sprint`, absence predicates, `explode`, `clip: true`, S9. They
  return `not_implemented` with the phase that adds them; no silent substitute.
- 1,858 pytest / 478 subtests (68 query tests), 957 node, 99 scrape, 63 plugin.

## v0.43.1 — the round-2 QA: populations, defaults and edges

- **`flow` answers Q4/Q6 at its default.** The route now defaults to **28 days**
  (byte-identical to `days=28`), so a previous window exists; the sentence names
  efficiency movement: *"Flow efficiency moved 1.3 pp against the same previous
  window."* The B1 guard (both windows ≥ 5 merged, non-null medians) is intact.
- **The all-time top lever no longer mis-pairs hours and cohort.** Rows carry the
  evidence cohort's own `hours` (9,697.8 h), `n` (15), `n_basis`, `scope`, and
  `at_stake_hours` (504,082.9 h); the answer says the pool hours are *at stake*
  across the pool, with the evidence population named.
- **`reviews` rounds `n` follows its basis.** Merged-only median + `rounds_cycle_n`
  (days=7: 2 rounds / n=9, was /16); no merged PRs → `null, n=0` plus a named gap.
- **Wrong entity kind is a redirect, not a shrug.** `epic(<story>)` → 400
  *"… is a story; use /api/digest/ticket/…"*; `ticket(<epic>)` → the reverse.
  The story→epic sentence that round 1 claimed now exists: *"It belongs to epic
  DEMO-…"*.
- **Edges.** A window with no measured first review answers instead of **503**
  (`reviews?days=1` → 200, null kpis + reason). Rolled-yield null carries the
  page's reason; 0 %-over-zero kpis are omitted; `days=3650` labels itself
  "3650 days" instead of "all"; Δ efficiency is in **pp**, its real unit.
- **Plugin.** The default timeout is **15 s** (cold `overview(days=900)` = 8.8 s,
  warm 0.9 s; the old 5 s cap cut it off), `epic` and `ticket` have distinct key
  descriptions, `people` says *mean concurrent WIP* (not open PRs), `flow`
  documents its 28-day default, and five more descriptions lost promises the
  payload does not keep (ticket review rounds, sprint forecast value, …).
- 1,788 pytest / 478 subtests (40 digest tests, 9 new), 957 node, 99 scrape,
  32 plugin; bench **24/24 + raw, largest 2,820 B**. `docs/qa-tools-round2.md`
  carries the Resolution table.

## v0.43.0 — the tool QA's correctness pass

- **The QA found three blockers; all three are fixed and reproduced against the
  live store.** `/flow` no longer quotes a Δ when either window has fewer than
  `MIN_DELTA_N` merged PRs or a null median (`days=2` now: no Δ, gap "current
  window has 0 merged PRs; previous window has 5; minimum 5"). `ticket` says
  "open for N h so far … no completed cycle yet" for a right-censored story and
  keeps "took N h from created to done" only for a completed one. `epics` counts
  the page's real state vocabulary: **22 open, 40 done, 6 won't-do, 3 duplicate**
  (was "71 open"), ranks open epics only, and `rows_total` is the 22.
- **Populations and sentences, not just arithmetic.** `overview` refuses to name
  a constraint when `/api/verdict` is unavailable ("no verdict … below the
  minimum"), and every answer now states its window ("all time" / "the last N
  days" / "store-wide") so a five-year total cannot read as this week. `epic`'s
  rows are the stuck population it counts (`rows_total 8`, top 6 shown).
  `people` separates **6 people owing** from 32 active, labels 0.75 as *mean
  concurrent WIP*, and surfaces the **40 h** open-PR wait with no reviewer.
  `hygiene` is store-wide and byte-identical at `days=1` and `days=3650`, its
  label kinds partition the 12,938 considered threads (with `unclassified` as a
  separate count), and `rows_total` is the rows shown with per-kind totals beside
  it. `reviews` carries rounds p90 6 / target 2 / 682 over target; `flow?days=28`
  holds Δ cycle −1.48 h, Δ p85 −11.16 h, **Δ efficiency +1.3 %**, and names the
  movement in its answer; `sprint` says **S353**, `sprint no 353`, `sprint id
  18568`, and "39 of 41 in-sprint (33 committed + 8 adopted)".
- **Plugin edge.** A 400/404 body is no longer discarded: `unknown sprint
  99999999 (HTTP 404)`, `valid: a sprint id such as 18568 or active`, `… is a
  story; use ticket`. The configured tenant is a boundary: it overrides an
  explicit `?tenant=`, and with none configured a tenant query is **refused
  before the network**. `titles` metadata carries `skipped`/`duplicates`.
- **The bench can no longer lie about coverage.** 25 calls = 24 PRD questions +
  raw, `ticket` resolved at run time (a **Done** ticket named by hygiene, so the
  completed-cycle sentence is exercised), and the pass rule is semantic: an
  answer must cite a kpi/row value, raw must be labelled. Live: **24/24, 0
  failed, 0 over budget, largest 2,820 B**.
- **Known, deliberately not fixed here:** `reviews?days=1` 503s inside the
  analysis layer (pre-existing); `raw` still fetches an over-cap payload before
  refusing it; `reviews` rows carry a repo slug; the `storiey` typo remains on
  the page (`analysis/verdict.py`); the payload has no p85 (p90 is the honest
  tail); `days=0` is labelled "0 days". See `docs/qa-tools.md` § Resolution.
- 1,779 pytest / 476 subtests (31 digest tests, 15 new), 957 node, 99 scrape,
  31 plugin.

## v0.42.0 — `tools.megaspeed.*`: the tool namespace ships

- **An OpenCode V2 plugin** (`deploy/opencode-plugin`): `Plugin.define` → `ctx.tool.transform`,
  one namespace and eleven tools over `/api/digest/*` — overview, flow, epics, epic,
  sprint, ticket, people, reviews, worklog, hygiene, raw. Closed JSON-Schema inputs,
  `codemode: true`, no free text beyond a key/window/path. The promise API of
  `@opencode/plugin@2.4.4` is what the V2 docs describe; the repo's earlier plugin
  package (1.3.15) was the V1 shape, so this is a versioned dependency of the plugin
  directory, installed there (`bun install`), not of the app.
- **Verified against the real loader, not only the docs.** OpenCode 2.4.3 logs
  `loading plugin … megaspeed` with no error; the plugin is activated in
  `~/.config/opencode/opencode.json` (backup `…bak-plugins-20261204-035813`), and this
  session's own Code Mode now lists `tools.megaspeed.*` and calls them.
- **The 24-question benchmark passes:** 24/24 answered, 0 failures, 0 over budget,
  largest **2,421 B** of 4,096 (`hygiene`). `raw` refuses `/api/eval`, writes and
  foreign origins without a request, and a body over 64 KB is refused before it enters
  context; a non-200, a timeout and a stopped server are `{ok:false, error, hint}`,
  never a thrown turn.
- **Titles at the edge.** `titles_csv` is read from disk at setup and re-read on mtime,
  every attached title labelled `title_source: "user-file"`; the store still holds no
  title and the server never sees one. A missing file is a named `gaps` entry.
- **25 plugin node tests** against a stub HTTP server (envelope, tenant, budget,
  tail-row trimming, titles, raw allowlist and caps, failures) plus the live bench.
  The app suites are unchanged: 957 node, 1,764 pytest / 466 subtests, 99 scrape.

## v0.41.1 — the digest's count agrees with its noun

- `/api/digest/hygiene` said "1 Done tickets still have an open PR". A count is
  now formatted with its noun (`_things`: `1 Done ticket`, `2 Done tickets`) and
  the verb follows (`has`/`have`); `entry`/`entries` is expressible. Unit-tested.
- The hardcoded fallback version was still `0.40.0` after the v0.41.0 release;
  the version test caught it on the next run. Bumped to `0.41.1`, so a tree with
  neither git metadata nor `VERSION` no longer reports the previous release.

## v0.41.0 — the agent tool's two edges: the digests and the titles file

- **`/api/digest/*` (prd/95).** Ten read-only GET routes — overview, flow, epics,
  epic/{key}, sprint/{id} and /active, ticket/{key}, people, reviews, worklog,
  hygiene — each one ≤ 4 KB envelope (`answer`, `kpis` with `n`, ranked `rows` +
  `rows_total`, `caveats`, `gaps`). Measured on the live store: largest **2,456 B**
  (`/flow` at 28 d), overview 1,441 B (28 d) / 1,576 B (full range), sprint 2,014 B,
  hygiene 2,390 B. The family is **internal and unversioned**; the OpenCode plugin
  is its only consumer. `raw` is not here — the plugin owns the escape hatch.
- **They are composition, not a second metric.** The verdict, insights and
  delivery route bodies were extracted into cached `_verdict_payload`,
  `_insights_payload`, `_delivery_payload`, so each digest reads literally the
  object its page reads. Agreement is a test: overview, epic, sprint, ticket and
  people match the page payloads field by field on the live store.
- **Two genuinely new pieces.** `/flow` carries a **previous-window delta** (cycle
  median, p85, review rounds, WIP) and refuses below 5 merged PRs with an explicit
  gap instead of comparing noise; `/hygiene` composes merged-but-open,
  closed-without-merge, no-PR stories, missing boundaries by boundary, and the
  label counts with the snapshot age.
- **Titles file (prd/95 § Decisions).** The Titles panel gains **Download titles
  CSV**: pure `exportTitlesCsv` with RFC 4180 quoting pinned at the byte level
  (comma, quote, CR, LF, doubled quotes), `key,summary,issuetype`, sorted keys,
  `megaspeed-titles-<tenant>-<YYYYMMDD>.csv`, Blob + `<a download>` — no request,
  disabled on an empty cache. This is the plugin's `titles_csv` input; titles still
  never transit the server.
- **Honest absence.** Titles, target windows, dependencies, the assignee/reporter
  split, sprint goal and the team dimension are returned in `gaps`, never as null
  or invented values; oversize-PR diff size and the rolled %C&A rate state their
  own refusal.
- 957 node tests (12 new), 1,763 pytest / 466 subtests (15 new), 99 scrape.

## v0.40.0 — the Trend line reads with the crosshair

- **prd/90 is complete.** The trend chart had 3 px dots you had to hit and no
  keyboard path. It now shares the burn-ups' crosshair: one overlay over the plot
  rect, a vertical rule snapping to the nearest **bucket**, one marker on the
  series, and a readout in the metric's own unit — `14 Sep: 98.8%`,
  `5 Oct: 64.0%`, `2 Nov: 78.6%` (measured). Arrows step, Home/End jump, Esc
  clears, the last measured bucket keeps its resting marker, and scrubbing only
  moves nodes.
- **One formatter, two renderings.** `crosshairAt` now carries the sample's
  preformatted sentence, so a chart that formats its own string (the trend's
  percentage, a burn-up's "done 38 of 61 stories") prints it **verbatim** in the
  crosshair — the dot's `<title>` and the readout cannot disagree by construction.
- A gap bucket (no value) is not a crosshair sample, and the plot rect is the hit
  area, not the dots.
- 945 node tests (6 new), 1,748 pytest / 426 subtests, 99 scrape.

## v0.39.0 — the audit's last seven

- **The empty overlay told the wrong story.** At `tf=All`, zoomed into 2024, it said
  "Zoom out, press Home, or pick a wider timeframe" while the real fix was the
  visible **Load the full range** button (the store has events there; only the
  newest 40k are loaded). It now names the cap and the button; clicking it fills
  the window and hides the overlay.
- **The Aging badge counted something else.** `Aging 6` beside 30/105/239 rows and
  "6 open". Badge, chip and body now agree (`Aging 105`, `105 open · …`).
- **Arrow keys changed the app, not the chart.** Blocking `ArrowRight` navigated to
  Queue scoped to `role:review` and dropped focus; Queue's rescoped silently.
  Arrows now inspect the focused chart (the row readout announces), the page and
  scope stay put, and Enter still opens the text twin.
- **The picture comes before the prose.** The sprint burn-up started **422 px**
  down (47 % of 900) and the epic Gantt 346 px; now **287 px** and **286 px** —
  the head keeps identity and clock, the counts/forecast/notes sit below the
  chart. Trade-off, recorded: the counts need a scroll.
- **A scope a view ignores looked active.** Trend/Rules/Epics/Sources/Titles/Epic/
  Sprint/Ticket now render the select muted with `data-scope-applies="false"` and
  a visible "not applied here"; Delivery with the same scope stays active.
- **Epics `#meta` was byte-equal to `#honesty`.** Meta is the snapshot chip; the
  portfolio table owns its own sentence; honesty is empty (UI-13).
- **The worklog spark had no focusable datum or readout** (the finding's "no
  title" was stale — titles existed): 8 focusable weeks with `aria-label` and an
  `aria-live` readout that updates on focus.
- 939 node tests, 1,769 pytest / 426 subtests, 99 scrape.

## v0.38.0 — the invariant audit's findings

The view × control matrix (`docs/qa-invariants-2026-11-30.md`) found the
state-combination defects the feature tests could not: the same view under a
different scope, window or width.

- **A control that changed nothing.** The timeframe was accepted by Epics, Epic,
  Sprint and Ticket — URL and range chip moved, data stayed all-time. The
  portfolio now **applies** it (`tf=1w` **5** rows + 66 hidden, `4w` **11** + 60,
  `1q` **28** + 43, `All` **71**, window anchored at the snapshot), and the three
  whole-cycle pages **refuse** it: buttons `disabled`, title "this view shows the
  whole cycle; the timeframe does not apply", chip = the view's own span.
- **The Timeline `All` range chip disagreed with its axis by 22 days** (chip ended
  21 Nov, axis 14 Dec). Both now read the drawn domain (`28 Sep 2022 → 14 Dec
  2026`) and the 40k cap is stated once ("newest 40k of 75.3k events loaded").
- **The sprint strip's header contradicted its rows** ("2 in this window" beside
  32 chips). Every group is named: `2 · S352–S353 · 29 with dates unknown · 3
  future — not windowed`.
- **Chrome budget:** the Timeline control block was 145 px (**16.1 %**) at
  1024/1280 — the phase legend wrapped. It is one clipped line with its values in
  `title`; the block is **84.8 px (9.4 %)**. The activity legend's breakpoint was
  re-measured and set to **1500**, not 1960: inline at 1600 costs 113 px (12.6 %),
  at 1440 139 px (15.4 %) — so normal screens keep the chips and 1440 collapses.
- **Layout:** the Overview verdict's four pools collided at 1280 and overflowed at
  1024 (two columns below 1439, values wrap inside their cards, **0 collisions**);
  the top bar no longer overlaps at 1024 (it wraps below 1360, range 99 px, no
  element past the viewport); the story lane count states its split
  (`357 rows = 121 stories + 236 PR rows`) so it stops being non-monotone.
- **A rejected request is no longer silent.** With the server mid-deploy the
  portfolio rendered 0 rows and no message; the fetch now surfaces "the epics
  index could not be loaded: …" instead. (That is also the entry's process note:
  a merged server change needs a restart before the page is believed.)
- 928 node tests, 1,769 pytest / 426 subtests, 99 scrape.

## v0.37.1 — the histogram hover no longer throws

- `showHover` ended with an `else` that assumed a PR, so any hit without one — the
  histogram strip, a lane rule — called `phases(undefined)` and `lifecycle()` read
  `.id`: **16 TypeErrors in one sweep**, on every mouse move, with the previous
  card left on screen (UI-17's "handler throws" and UI-19's "wrong subject" at
  once). Now: the PR card is guarded by `hit.pr`, an unknown kind clears the card,
  and `lifecycle` tolerates a missing subject. Measured: 16 errors → **0**.
- A static guard enumerates every `kind:` the timeline builds against the branches
  `showHover` handles (and asserts the chain ends in a clearing fallback), so the
  next hit kind cannot be half-added.
- 918 node tests, 1,766 pytest / 426 subtests, 99 scrape.

## v0.37.0 — the timeline shows the window, and the invariants come from the history

- **A control that crashed looked dead.** `main.js` called `streamIsQueue()`
  without importing it, so changing the scope on the Queue page threw after the
  select changed and before the URL/state update: `?scope=all` never appeared and
  the banner still said "Scope person LaNo". Fixed and guarded by a new
  **import-guard test** that collects every module's exports and fails when one
  module calls another's without importing it.
- **prd/93 — the PR and story lanes were never windowed.** At `tf=4w` they drew
  **2,574** and **4,350** lanes — every object in the store — against 119 PRs
  overlapping the window, while actor lanes were already filtered. Now **120**
  and **357 rows**, with "2,454 PRs / 1,655 stories with no activity in this
  window hidden"; `tf=All` still shows everything. Verified live.
- **prd/93 — the sprint card followed the pointer.** The band hit-test covered
  the whole stripe, so `S352 sprint · closed …` appeared at 5 of 6 sweep
  positions. Marks win, the band is a target only in its **header strip**:
  **0 of 10** plot-body positions now (verified live).
- **prd/92 — the activity legend ate the screen.** 100 px at 1600, 126 at 1440,
  152 at 1280, **412 px at 1024** (toolbar 425). Inline ≥1440; below it one
  `Filters · 17 · …` control opens a two-column overlay: **37 px** at 1024/1280,
  overlay 240 px, canvas top identical open and closed.
- **The invariants, from the history.** 179 fix/QA commits group into twelve
  classes (`docs/retro-bug-classes.md`); the top four are exactly this week's
  bugs. Added **UI-17** (a control changes something), **UI-18** (the view is
  about the window), **UI-19** (a tooltip is only on its target), **UI-20**
  (chrome has a budget), **UI-21** (a filter applies where it derives), **UI-22**
  (one canonical identity), **UI-23** (one state, every representation), and
  **AGENTS 7–9** (cache identity; parse at ingest; boundary validation and batch
  size). Canonical identity now has 7 tests and a source guard against
  re-deriving the key from list position; the retro **corrects** its own first
  reading where a class was already implemented and tested (cache identity in two
  caches, sprint numbers at ingest).
- 915 node tests, 1,766 pytest / 426 subtests, 99 scrape.

## v0.36.0 — the final-pass findings, and one corrected claim

The final verification (`docs/qa-ui-2026-11-29-final.md`) held **9 of 15** rules
and found one real data-loss class plus five residues; all are fixed:

- **UI-1 (the worst): Delivery → Aging's "No live PR — close or re-plan" list**
  rendered 99 hand-built key anchors with **no `data-ticket`, no native title and
  no inline label** (33 of them cached). It now uses the shared `ticketLink` path:
  99/99 carry `data-ticket`, **33 titled + 33 inline** (`DEMO-… · title`, prefix
  stripped), and titles off rebuilds bare.
- **UI-10:** the Overview *People diagnosis* mean-wait cell clipped 5/8 cells at
  1600 (`scrollWidth 102` in `88`); the column is now 104 px and **0/8** clip.
- **UI-8:** two Timeline rows said `stuck on 0 people` beside a `—` holder; they
  now read **`unassigned` / `no reviewer named`**.
- **UI-13:** the Aging page stated its "no live PR" population **3×** (chip,
  honesty, panel head). One statement remains, in the panel that owns it.
- **UI-10/15 at a real 1280 viewport** (15 page states): 13 cells ellipsize —
  **0 untitled** — and 0 elements pass the 1280 box; the sprint Gantt's `now`
  label ended 2 px outside its frame and is clamped inside (`nowLabelX`).
- **A corrected release claim.** v0.34.0 said "at 1280 every table has zero
  clipped cells". Measured properly: no table leaves its pane, but **13 cells
  ellipsize** (each with its full value in `title`). The earlier statement is
  corrected here rather than left to flatter the release.
- Two rule amendments (`c2c6e99`) because the standard was wrong, not the code:
  canvases owe a **one-keystroke text twin** rather than per-datum focus, and an
  ellipsized cell at a narrow viewport is allowed **with** its `title`.
- 882 node tests, 1,766 pytest / 426 subtests, 99 scrape.

## v0.35.0 — the recorded UI leftovers

- **`#ticket/<EPIC>` no longer leaves the wrong URL.** The redirect runs through
  the route-SYNC replace branch (`history.replaceState`), so the bar reads
  `?view=epic&epic=…` from the first render, a **reload lands on the epic**, and
  **Back** returns to the view you came from in one step — measured, with a test
  that the second render does not bounce.
- **The Overview verdict prose carries the title.** `#11021 (DEMO-… · title)` with
  `data-ticket` and the full `KEY — title`; titles off is byte-identical. The
  on-screen variant lives in `app/verdict-title.js` so `verdict.js` keeps its
  prd/80 rule (no title access).
- **Queue and Blocking canvases get the Timeline's keyboard path.** Their labels
  name the drawn counts and say the values are in the text view; **Enter/Space
  opens the twin and focuses its summary**. Queue: 23 streams, first line = the
  first drawn stream; Blocking: 28 nodes / 192 edges (role level 3/4).
- **The Epics table with titles off shrink-wraps**: `120/95/95/120/90` = 520 px,
  left-aligned, 0 clipped cells — instead of spreading to 328/259/259/328/246.
  Titles on is unchanged (`120/900/95/95/120/90`, title 63 %).
- Pinned assertions updated for the rule: the Timeline opener's body moved into
  one shared `openCanvasText(hostId)` (Queue/Blocking reuse it), and the Overview
  render stub gained the title scope.
- 875 node tests, 1,766 pytest / 426 subtests, 99 scrape.

## v0.34.0 — column widths follow content (UI-15)

- **The Epics index was spending ~630 px of air on numbers** while the title — the
  only long content — was ellipsized at 250 px. Measured before:
  `250/250/250/250/250/168`; after: **`120/900/95/95/120/90`**, title **63.4 %**,
  table 1420, page overflow 0. `table-layout: fixed` with the budget in CSS and
  mirrored in `PORTFOLIO_WIDTHS`, with a test that the two cannot drift and that
  the title clears 40 % at 1420 **and** 1024 (49 %).
- Headers shorten to `done` / `pts` / `wait` with the full meaning in
  `title`/`aria-label`; every numeric cell carries `title="16 of 31 stories"`; the
  wait cell names its clock and words its empty states. Sorting is untouched:
  `done` cycles descending → ascending → the default *trouble* order, `aria-sort`
  flips, and `DEMO-990` sorts before `DEMO-1010`.
- **The audit extended to every table**: Delivery `WAITING SINCE` was clipping
  8/8 and gained 10 px; Queue's five 287 px columns became `200/310/130/130/240`
  and the table shrink-wraps to 1010; Aging's holder went 4 → 2 lines; the epic
  at-risk `ASSIGNEE` 170 → 90 and `WHY` 534 → 650; the sprint `CARRIED IN?` was
  clipping 17/44 and gained 18 px. At 1280 every table has zero clipped cells and
  every view reports `scrollWidth − innerWidth = 0`.
- The 60 px mini progress bar left the key column (it re-stated the `6/17` cell);
  no information lost.
- Left: with titles **off** the five columns spread evenly again (no flexible
  column) — nothing clips, and prd/91 records the follow-up.
- 868 node tests, 1,766 pytest / 426 subtests, 99 scrape.

## v0.33.0 — crosshair charts, and a YAH that actually navigates

- **prd/90 — the burn-up reads like a financial chart.** One transparent overlay
  covers the **plot rect**; the pointer (or ←/→, Home/End) selects an **x**, a
  vertical rule snaps to the nearest sample, every series marks its intersection
  with its own coloured circle, and one readout states the values with units.
  Measured on a closed sprint (85 points): `5 Dec · scope 31 stories · done 1 of
  55 stories · ideal 4 stories` at 15 %, `15 Dec · scope 40 …` at 50 %, `22 Dec ·
  scope 53 …` at 85 %, 3 markers each, `elementFromPoint` hitting the overlay at
  every position. Keyboard steps the sample, `aria-live` announces it, Esc
  clears, `pointerleave` leaves the last-sample marker. The overlay is 100 % of
  the plot rect (92 % of the SVG's width, 79 % of its height — the rest is axis
  margin, not a smaller target). Scrubbing moves nodes only; the SVG is not
  re-rendered. `app/crosshair.js` is shared by the sprint and epic burn-ups; Trend
  is ready for it.
- **UI-2 — every YAH crumb routes by its own `href`.** `yahJump` no longer
  branches on a level name or re-derives a target from `state`; the crumb's
  serialized route is pushed and replayed through `applyRoute`, so Back returns
  to where you were. `ENTITY_PARENT` makes the parent explicit: on an epic the
  view crumb is **Epics** → `?view=epics` (it was a dead button that re-opened
  the same epic), on a sprint it is **Timeline** → `?view=timeline&sprint=<id>`
  (it was `?view=sprint` without the id). Measured before/after on ticket, epic
  and sprint pages, plus a guard that no `data-yah` level can be handler-less.
- Left: `#ticket/<EPIC>` still leaves `?view=ticket#ticket/<EPIC>` in the address
  bar after the redirect (pre-existing, unchanged by this merge) — a papercut for
  the next round.
- 861 node tests, 1,766 pytest / 426 subtests, 99 scrape.

## v0.32.0 — one fact per screen, titles that survive a click, 1280

- **UI-13 (a fact once per screen).** Measured on the sprint page before: `41
  stories` **4×** (`#meta`, `#honesty` — byte-identical to meta — the head card,
  and a separate stats strip) and `S353` 4×. After: `41 stories` **1×**, `S353`
  3× (YAH, head, the history strip's own bar), `#meta` = the snapshot chip alone
  (**33 chars**), `#honesty` **empty** — a caveat only, never a copy of meta. The
  redundant `#sprint-stats` / `#epic-stats` strips are gone and `Copy as
  Markdown` moved into the head card.
- **Titles survive interaction.** They were re-applied only by `renderTitles()`,
  so a Sprint unit/group/show-done click dropped **96 of 137** labels to the bare
  key and lost every native title; an epic order/zoom click dropped 5 inline and
  all 12 native; the Delivery **Aging** tab lost all 5 to an early return. Fixed
  by construction (builders bake `KEY · title` through the one `rowLabel`, with
  the page's visible prefix) plus the title tail on every repaint: **0 bare /
  137 native** after each interaction; epic 12/12; Aging 5/5.
- **UI-10 at 1280.** The Overview *People diagnosis* table was **1343 px inside a
  367 px `overflow: hidden` panel** (last column gone, no scroller) → **367/367**
  with columns 72/207/88, and **281/281** at 1024 with the text column at 43 %
  (UI-15's 40 % floor). The epic/sprint Gantt now follows its pane: 1100 px at
  1280, 868 + the 232 px now column, 844 at 1024.
- **UI-3 keyboard path.** The Timeline canvas keeps its arrows, its label now ends
  "every value here is in the text view below; press Enter to open it", and
  Enter/Space opens the `<details>` twin and focuses its summary.
- Left: the Overview verdict prose still prints one cached key with no inline
  title; the Queue and Blocking canvases remain hover-only (their text twins are
  the keyboard path); at 1024 one verdict row ends 14 px past the cap.
- 840 node tests, 1,766 pytest / 426 subtests, 99 scrape.

## v0.31.0 — titles in every key cell (UI-1 complete)

- **20 `ticketLink()` cell sites audited.** 15 render `KEY · <title fragment>`
  inline through the one `rowLabel`, clipped by the cell's own ellipsis or a
  character budget; 5 stay **hover-only** where the column cannot hold a readable
  fragment (the Delivery id cell at 243 px with key + PR + repo, the sprint risk
  table at 190 px with the points badge, Rules' auto-layout drill cells) — there
  the full `KEY — title` is on the anchor, the cell `title` and the `data-ticket`
  popover, which is the reachable form UI-1 allows.
- **Widths measured on/off: identical** for Delivery, Queue, Trend, Aging,
  Blocking, Rules, the epic at-risk table, the sprint risk table and the ticket
  page; `outerHTML` with titles off is **byte-equal** to v0.30.0 for three tables.
- **The learned prefix persists per tenant** (`localStorage`, a tenant-keyed map,
  ≤ 40 chars, display hint only, never a title). A fresh tab opened straight at
  `#ticket/…` now shows `sprint story 33` — no `extLoad:`; a different tenant
  restores nothing; `setTenant` forgets it and the next render loads the new
  tenant's hint.
- **Epics title cell** no longer repeats the key; **Trend rows are 26 px** on
  every bucket (was 26/76.4/95.2) with the value column wide enough to keep
  `90.9 % in progress right-censored (6 open)` on one line.
- Known and left: **1280 px still overflows** on Overview/epic/sprint (a 1343 px
  table and the Gantt's fixed 1300 px) — pre-existing, verified identical with
  the change stashed; 1600 is the accepted width. Rules' drill and prose links
  stay hover because `.drill` is auto-layout.
- 824 node tests (23 new), 1,743 pytest / 21 skipped / 426 subtests, 99 scrape.

## v0.30.0 — the UI-rules QA pass, fixed

The QA pass against `docs/ui-rules.md` (`docs/qa-ui-2026-11-29.md`, 24 findings)
is fixed in two slices:

- **Wrong information (P0).** The **Epics portfolio header was one column left of
  its data** — POINTS showed stories-done, OLDEST WAIT showed points, TITLE
  showed the wait — because prd/89 added the title cell to the body and the
  `<th>` to the end. Header and body now share
  `epic · title · done · points · wait · state`, and a test asserts the two class
  sequences are identical (the check that would have caught it). The
  `← Delivery list` chip beside the YAH is gone; the shell's only `←` is the
  PRD-48 history control.
- **Your themes (P1).** The ticket head strips the learned `extLoad:` prefix
  (session memory; a direct deep link is still the gap — see v0.30.1); Queue's
  `PEER → SENTINEL` column is **removed** with one sentence saying the store does
  not record it (19/19 dashes); Sprint `carried in?` reads `no` / `yes · S351`
  (0 dashes, 39/39); Delivery `IMPACT` says `none` with the reason (no dependent
  PR) instead of `–`; **Queue and Timeline canvases now have a text twin**
  (`<details>` with one line per item, 23 WIP streams / 298 PR bars), Trend's 13
  dots are focusable with `aria-label`; Blocking's text rows drop **178 → 26 px**
  and the duplicated `WIP now` header is gone.
- **Long tail (P2).** Delivery's table fits its 1048 px pane (was 1120, `IMPACT`
  clipped at 1300); truncated cells carry their full value on hover; the
  Overview wait states business hours, window and `n=3469`; the 31 % rule carries
  `n=139`; `0/98 closed sprints on time` names its population (134 sprint ids,
  106 SPRINT objects); `0 blocked` is defined; the Policy lab's `Run scenario`
  is **disabled with the reason** instead of being inert.
- 1,764 tests / 426 subtests, 801 node, 99 scrape. Four items deliberately left:
  inline titles in list cells on 8 pages, the epic title cell repeating its key,
  Trend's row heights, and a real 1280 px measurement (the harness is fixed at
  1600).

## v0.29.0 — the chrome says it once, and the UI rules are a contract

- **prd/83 — declutter.** Every view's meta line drops the tenant, the dataset
  counts and the unit restatement into a **context panel** (ⓘ beside density),
  which is filled even while closed and `aria-describedby`-linked from the
  elements it qualifies. Measured per view: `#meta` **234–476 → 60–108 chars**,
  tenant **4 → 1**, `1 d = 8 h` **0** outside the panel, counts **4 → 1**. The
  snapshot is a chip with a warn state past 24 h, because staleness changes the
  reading; the Timeline keeps its one genuine clock-mismatch line. Sources keeps
  the long form and is the canonical target. Incidental: `WHO OWES —` now names
  the live queue or says `unassigned`; `1 stories` → `1 story`.
- **prd/89 — UI conformance**, driven by the new `docs/ui-rules.md` (12 rules,
  each with its test) and AGENTS #5: **titles beside every key** (Gantt rows,
  epic head, Epics index), clipped to a budget, common prefix auto-detected and
  stripped (`extLoad:` vanishes with no hard-coded string), hover/focus popover;
  **one location bar** with epic/sprint entity levels (`dataset · Epics · DEMO-…`)
  and the in-page backlinks removed; **values on every visual** (burn-up and scope
  ticks are focusable, each with its numbers and a text table); **typed sortable
  columns** (`aria-sort` asc ⇄ desc, `DEMO-9 < DEMO-10`); **`Tt` visibly on**
  (accent veil + border), theme and density pinned as already distinct.
- **The label budget, fixed after review:** the first cut fit only ~2 title chars
  in the 112 px gutter (`DEMO-30862 · l…`). The gutter now grows to 248 px **only
  when a title is drawn**, the SVG width and row height are unchanged, the plot
  keeps ≥ 60 % (77 % in practice), and titles off is byte-identical. Measured:
  `DEMO-30862 · Extend the loader for…` — 22 title characters, overflow 0 at
  1600 and 1280.
- `tests/test_app_ui.py` now also `node --check`s every `app/*.js`: main.js is
  read as text by most tests, so a stray brace used to pass the suite and break
  in the browser.
- 1,763 tests / 426 subtests, 781 node, 99 scrape.

## v0.28.0 — the sprint surface: a commitment instrument

- **`GET /api/sprint/{id}`** (and `…/active`) in one payload: the sprint, its 41
  member stories with boundaries/segments/PR summaries, the ranked at-risk rows,
  the forecast **or its refusal**, carry-over and the 12-sprint history.
  **18–27 ms warm**; cold once per store version (court 1.2 s + Jira 0.3 s +
  benchmarks 0.3 s + forecast series 0.9 s).
- **`?view=sprint`** (defaults to the active sprint, rewrites to its id):
  head with the clock (`day 10 of 15 · 5 business days left`, and "ran N days vs
  M planned" when it overruns), KPI in **stories** with points secondary (and
  the r ≈ −0.05 reason), the **burn-up** with the **adoption staircase**, the
  scope strip, the **sprint Gantt** on a day axis (grey lead-in before the
  sprint, hatched future, adopted ticks, done rows collapsed), the risk table
  grouped by segment with an optional owner grouping, carry-over in/out, and the
  history strip. Text alternative and `Copy as Markdown` included.
- **Honesty:** the forecast refusal is printed verbatim ("Throughput is erratic
  (CV 0.87)…"), never a percentage; `business_days_left` exists only when the
  tenant has a calendar; on a pre-86 store the owner column is headed
  **assigned?** and says it is the store's actor, not an assignee.
- `app/gantt.js` was **extended, not forked**: day-axis ticks (day 1 = the
  sprint start, not midnight) and four opt-in row markings (`lead_in`,
  `adopted_at`, `future`, `collapsed`); the epic page's geometry is unchanged.
- **Reviewed, no defect shipped:** the header briefly read `committed 30` against
  its own section's 33 — a **stale render** before the restart; a reload shows
  `33 committed · 8 adopted (20%) = 41`. The `/24`-shaped arithmetic the agent
  mentioned was checked: the only `86400` uses are week-count arithmetic and
  calendar-day spans, and business days go through `calendar.working_days` — no
  conformance rule dodged, no ad-hoc duration string in the UI.
- 1,756 tests / 426 subtests, 746 node, 99 scrape.

## v0.27.0 — the epic page: a story Gantt, a now column, and a portfolio

- **`GET /api/epic/{key}`** returns the epic and all of its children in one
  payload — boundaries, segments, cycle benchmark, PR summary, sprints, links —
  so the page needs **no per-child fan-out**. Warm: **18 ms** for the 17-child
  epic, **0.7 ms** for `/api/epics` (71 rows); cold: one shared bundle build
  (1.4 s) once per store version, the same one `/api/ticket` uses.
- **`app/gantt.js`** is the shared, pure Gantt: `ganttGeometry` /`ganttMarkup`/
  `ganttText`/`orderRows`/`ganttWindow`, an **axis option** (`day|week|month`,
  label function) so prd/85 can draw sprint days without a fork, SVG below 80
  rows and a stated virtual window above it. Colours are the `SEGMENT_PHASE`
  vocabulary; a missing boundary is a dotted line, never a bar.
- **The page**: head (state, created, owner, target window or "no target
  window"), KPI strip, the Gantt with a **pinned now column** (segment · age ·
  assignee · risk dot), the two-bar decomposition (sum of story-hours vs
  wall-clock span, with `n` and the overlap sentence), a burn-up that refuses
  below 8 stories / 28 days (it refused today: 6 stories), the ranked at-risk
  table, the two inverse gaps, and the review inset. Verified live at
  1600×1000: 17 SVG rows and 17 now-column rows at the same `y`, no horizontal
  scroll, `#ticket/<epic>` lands on the epic view.
- **`?view=epics`**: the 71-epic portfolio, default sort = open points × oldest
  wait, rows open the epic.
- Two defects found in my own review and fixed before release: the at-risk
  table read `row.assignee` and printed `—` on a pre-86 store while the now
  column beside it named the actor (both now use one `rowOwner` rule, and
  `unassigned` appears only when `owner_kind` says so); and my v0.26.0 outlier
  chip wrote an ad-hoc `N d` string that the conformance suite rejects — the
  release had skipped the full suite after that last edit, which is the actual
  bug. Full suite is now run **after** the final edit, not before it.
- 1,712 tests / 426 subtests, 723 node, 99 scrape.

## v0.26.0 — target window, dependencies, and a windowed sprint strip

- **prd/86 — target window.** `target_start` / `target_end` are ingested for
  **STORY and EPIC** from fallback lists (`customfield_17803,duedate`;
  `customfield_17802`), each recording the field that supplied it. One
  `target_changed` activity carries `field` (`start`/`end`) and `from`/`to`, so a
  moved or cleared deadline has a date. `assignee` and `reporter` are now stored
  separately with `owner_kind`, so **unassigned** is expressible instead of
  naming the reporter (the old `actor = assignee or reporter` stays for every
  metric that keys on it).
- **prd/87 — dependencies.** Issue links are stored as a closed `link_class`
  plus the exact `link_type` and `link_type_id`, both directions materialised in
  the ticket attributes (one object read per page) with a single canonical event
  pair. `Depend` is oriented **outward "depends on"**, so
  `A --Depend--> B` maps to `A blocked_by B` / `B blocks A`; mapping it like
  `Blocks` would have inverted the graph. `--verify` cross-checks the attributes
  against the events, including start-after-end as a reported planning error.
- **prd/88 — the sprint strip is windowed.** `1w` → 2 cards, `1q` → 7, `All` →
  a 101-bar density strip (collapsed, ≤ 220 px) instead of 136 rows and an active
  sprint at #103; collapsible above 8 rows with `?strip=`, dim-not-hide for
  out-of-scope sprints, dateless sprints as a chip group. Two bugs fell out: the
  strip rendered **one view behind** the timeframe (fixed), and `length_outlier`
  flags **11** sprints of which 10 are real — so only the defect shape (no
  number, no stories, > 120 days) becomes a chip; `S352` with 61 stories stays a
  card.
- **Pre-Monday guarantees** (the store only gains these fields on the next
  scrape): the new attributes are optional, a pre-v24 backup store passes
  `--verify` under the new code, and the live store serves `/api/ticket` with the
  target/owner keys absent and `links: {out: [], in: []}`, `/api/insights` 200.
- 1,686 tests / 426 subtests, 679 node, 99 scrape.

## v0.25.3 — segment labels state their boundaries (prd/82)

- `app/ticket.js` carried an unused `SEGMENT_PHASE[key].label` map with the old
  vocabulary (`created → ready` called "refinement", `ready → sprint`
  "unscheduled", `sprint → in progress` "committed"). Nothing rendered it — the
  legend uses the payload's `row.label` — but it is what a reader of the source
  reads first, and it produced a wrong conclusion: a two-to-three-week **wait
  for triage** was written up as work "sitting unrefined".
- The map now carries the same labels as `analysis/jira.py:SEGMENT_LABEL` (all
  eleven keys), and `tests/test_app_ui.py` asserts the two vocabularies are
  identical, so a new or re-worded segment fails the suite instead of drifting.
- No behaviour change: colours, phases and the rendered legend are untouched.

## v0.25.2 — a first review is a human review remark (prd/81)

- **The metric was pricing automation.** `_first_review` took the first
  non-author comment/approval without looking at `actor_kind` or the thread
  label, so **1,654 of 2,560 PRs** had a CI bot as their "first reviewer"
  (`CaGi41` 1,566, `AgJu` 88) and `time_to_first_review` reported a **1.8-minute
  median with 6 PRs over the 24 h target** while its own drill-down showed days.
- **The rule now:** a first review is the earliest event that is a human (not in
  `court.bots`, the store's own `actor_kind`), not the author, and either a
  human `pr_approved` or a `comment_added` whose THREAD is labelled
  `comment_kind=review`. An unlabeled comment is *first anything*, not a first
  review; it is counted instead of accepted. No "first feedback" metric — that
  would measure the CI bot.
- **Live after restart:** n 2,496 · missing 78 · **bots_skipped 1,654** ·
  unlabeled_skipped 0 · median **0.15 h (9 min)** · p90 **4.0 h** · over-target
  **6 → 40** · no bot in `by_reviewer` or the drill-down rows. `basis` says
  "first human review remark; bots, admin and CI comments excluded".
- **Re-anchored downstream:** the `first_review` boundary feeds
  `pr_open_first_review` and `review_rounds`, so the team mean rounds move
  **2.26 → 1.9** (target 2, 682 PRs over it, 2,795 excess rounds), review cost
  **2.93 → 3.1 h per extra round**, review-rounds share 9.9% → 9.5%.
- **Epic DEMO-56715 re-measured** (1,821 h): refinement 36%, unscheduled 31%,
  **review rounds 15% (267 h)**, committed 11%, work 6%; merged-PR mean rounds
  **3.9 vs the team's 1.9** and 2× the 2-round target. The earlier 5.4-vs-2.26
  comparison is retired.
- **Caveat (documented by the tests):** a store ingested before the label
  pipeline has no `comment_kind`, so there "review" collapses to approvals only
  and the `del-combined` yield pins move (review-clean 11 → 49). The fix is to
  re-ingest with labels, not to loosen the rule.
- 1,658 tests / 426 subtests, 667 node, 99 scrape. No store, ingest or
  comment_tax change; `--verify` and the canary untouched.

## v0.25.1 — the titles handshake is diagnosable, and needs no popup

- **The bookmarklet no longer depends on a popup.** It calls
  `window.open('', 'megaspeed-titles')` and reuses a megaspeed tab that has
  claimed that name (only the Titles view holds it), navigating a genuinely
  blank popup only. A blocked popup used to leave `w` null and the whole snippet
  silently did nothing — which is exactly what happened on the first live try:
  the Jira fetch succeeded (the POST carried all 2,391 keys) and nothing reached
  the panel.
- **A blocked window is not silence.** The rows go to the clipboard, then to a
  prompt, and the panel's note says to paste them into step 1.
- **A rejected message is reported, not dropped.** `describeMessage` names the
  reason — `no-site` ("set the Jira site above"), `origin` ("rejected — the site
  field says …"), `shape`, `empty` — and the Titles panel prints
  `messageLine(described)` plus whether this tab holds the receiver name. The
  three failure modes were previously indistinguishable from "never clicked".
- **Send only on change:** the 20-second pump re-posts only when the row count
  moved, so a growing batch is not merged 20 times.
- **Static assets now send `cache-control: no-cache`** (prd/80): Starlette sent
  `ETag`/`Last-Modified` but no `Cache-Control`, so a browser could reuse a
  module without asking and a release silently did not apply (a stale
  `route.js` did not know a new view and rewrote the deep link to the default
  view). Unchanged files still cost a 304.
- Verified end-to-end against a fake Jira origin in a headless browser: POST to
  `/rest/api/3/search/jql`, origin-checked `postMessage`, merge, coverage 0 →
  1,400/2,391 keys.
- 667 node tests (4 new), 1,647 pytest / 426 subtests, 99 scrape tests.

## v0.25.0 — browser-side Jira titles (prd/80)

- **The invariant:** a title is ticket content, so it travels Jira → the
  operator's browser → the screen and never transits the megaspeed server.
  There is no titles route, no proxy, and no same-origin request carrying a
  title; a recording-`fetch` test asserts the only reachable origins are the
  configured Jira site and `api.atlassian.com`.
- **Two fields only:** `['summary','issuetype']`, literal and tested. No
  `status` (the store already has real transitions), no `priority`, and **no
  user field ever** — importing an assignee would build the real-name ↔
  pseudonym map the pseudonymisation exists to prevent.
- **Three transports, one import shape** (`{key,summary,type}`): CSV/JSON import,
  the bookmarklet (runs on the Jira tab, same-origin, `postMessage`s into the
  panel), and a pasted 3LO access token against the CORS-enabled gateway
  (`api.atlassian.com/ex/jira/{cloudId}`, 3600 s, no in-browser refresh).
  Workers/service workers cannot help: CORS is per origin, and `no-cors` is
  opaque. An extension is out; a proxy is excluded by the invariant.
- **Render:** `hydrateTitles` at the end of each view render over the existing
  `[data-ticket]` anchors (no call-site change), one delegated popover, Jira-
  matched SVG type glyphs, the ticket-detail summary subtitle, and the epic
  child-list second line. Inline table cells get no icon or line, so the
  delivery table's 30 px row / 250 px key cell are unchanged (asserted).
- **Toggle:** a small topbar control plus `?titles=off`; off removes every
  title from the DOM and restores the anchors' own tooltips (asserted).
- **`?view=titles` panel:** import (file/paste), the draggable bookmarklet +
  copy-snippet, cloudId Discover, Test gateway / Test Basic, Fetch titles with
  an expiry countdown, Forget titles, and the mirrored toggle. The probes are
  buttons, not console snippets.
- **Unverified:** the three live probes (bookmarklet CSP, gateway CORS,
  Basic-on-gateway) were not run — they need the real tenant. Transports B/C are
  built and gated but unproven; transport A (CSV/JSON import) needs nothing.
- 663 node tests (37 new), 1,647 pytest / 426 subtests, 99 scrape tests. No
  server, ingest or store change; `--verify` and the canary untouched.

## v0.24.2 — the no-fit filter ships; close/status phrases go trailing-only

- The last latent false-positive path is gone: `_PROCESS` no longer accepts a
  standalone "should be merged/closed/approved", and `_STATUS` needs an object
  (`closing this`, `closed the PR`). A bare `closed`, `close it` or
  "this should be closed" is a review remark again — the 13 resource-close
  remarks (buffer/sink/stream/executor) are the reason.
- C widened with pinned shapes: `welcome comments later`, reviewer-added notes
  without a handle, `you should rebase` / `please rebase this`, a named group's
  review with or without the word "team", a merge-plan statement, a mention
  across a line break, and a 400-char body carrying a handle.
- B: a short branch note without a reference (`Rebased on main`,
  `Merged master`), reshuffle wording with words between verb and noun, and up
  to two short inline tokens (B/C only).
- G: `see attached`, `this is the report`, `the link is below`, a trailing
  "should" phrase after a link.
- **Shipped as good enough.** Final gold: 13/97 train, B/C/G 8/25,
  **0/156 false positives** (0/62 holdout). The ≥23 target is not met and will
  not be chased; missed notices stay `review`. prd/78 records the trade.
- 1,647 tests / 426 subtests, 99 scrape tests. Store unchanged: review 6,740 ·
  admin 2,100 · bot_request 112 (the ~39-thread quoted bot-request/C delta is
  deliberately not migrated).

## v0.24.1 — quoted handles and the guarded mention family

- `citext.mentions` reads the DC quoted form `@"name"`/`@'name'` (355 corpus
  openers; 79 bare), so `is_bot_request` finally sees the 29 quoted
  service-account commands and the C review requests.
- `_MENTION_REQUEST` left the general notice list; every mention goes through
  `_is_mention_request` and its real-remark guard. A quoted mention plus “check
  whether this copy is needed, and why” stays a review remark; a quoted service
  command is a bot request.
- B/C/G: one short inline token (B/C only), a 400-char bound with a reference,
  a trailing “should be merged/closed” process phrase, team/named-group review
  requests, commit-reshuffle wording, footnote pointers; every pinned false
  positive still passes (0 on the frozen gold at v0.24.0).
- 1,644 tests / 384 subtests; the v0.24.1 frozen-gold re-measurement is the
  gate before the store migration or a re-scrape. Do not apply the new B/C/G
  shapes to the live store until it passes.

## v0.24.0 — no-fit phase 2: wider notices, author notes

- `is_notice` widened to the B/C/G notice shapes (rebase/merge with a reason and
  a reference, team/mention review requests, pointers, five process notes);
  fixed-list misses are the target, not author prose.
- prd/79: a human **opener by the PR author** that is not a question is
  `comment_kind=admin` (no `comment_type`, no model call); author questions stay
  `review`; replies are untouched. The reducer and `recategorize` both apply it,
  and the store migration reports `author_notes` separately.
- The live store has 2,894 threads whose opener is the PR author; the migration
  is pending the trace. A recategorize dry run must run with
  `MEGASPEED_BOT_ALIASES=APE`, or the 112 bot-directed threads regress.
- 1,636 tests (357 subtests) and 99 scrape tests. The B/C/G gold re-measurement
  and the store migration remain the two checks.

## v0.23.0 — the reply decides the intent fallback

- prd/75 remaining: for a **resolved** thread whose diff is **unknown** and
  which has a review label, the **last human reply** is classified for
  `thread_intent` (one call, `role="reply"`). Status notes are exempt from the
  no-fit filter (prd/78); the diff and resolver still outrank it; the opener's
  intent is used only when there is no human reply. Open threads, bot replies
  and known diffs make no call.
- A PR description is a question only when it has a real `?` outside URLs,
  markdown link targets, fences and inline code; otherwise `question=false` and
  no event.
- 1,599 tests (pytest, 8 workers, 21.5 s; 301 subtests) and 99 scrape tests.
  The live store's stored outcomes are unchanged; the change applies to the
  next scrape.

## v0.22.0 — a no-fit opener is not a review remark

- `citext.is_notice`: whole-text, bounded, code/defect-guarded families for
  rebase/merge notes, review requests, author status notes, bare links and
  fyi/thanks. It is a superset of `is_admin`; a concrete defect phrase always
  wins.
- The reducer applies it to **openers only** (`_classify_batch`, `_comment_labels`,
  `_comment_kind`), so a notice costs no model call and gets
  `comment_kind=admin` with no `comment_type`. `recategorize` uses it on
  `role=opener` records.
- **Replies are exempt**: a status note in a reply (“fixed”, “won’t fix”, “nvm”)
  is intent/outcome evidence; the reply path keeps only the old `is_admin`
  review-label skip (prd/75/78). A human `@mention wdyt` is a question, not a
  notice.
- Tests: 1,585 passed, 21 skipped, 294 subtests (pytest, 8 workers). The gold-set
  measurement remains a laptop/auditor step.

## v0.21.2 — persist a deterministic lab no-result too

The v0.21.1 guard treated every `available: false` report as transient. On this
store the policy lab consistently returns "no validated result" **after**
running the 5-scenario simulation, so the 12 s cold cost came back on every
restart. `_compute_advice` now returns `(report, cacheable)`: a computed report
is persisted even when unavailable; only the exception path is retried.

## v0.21.0 — label prompt v3 (the audit's targeted fixes)

`ollama-v3` changes only the prompt, from the v2 audit:
- **question**: a request or proposal ("can we / should we / let's") is a
  `suggestion`, `question=false`; v2 had regressed v1's main win here.
- **blocker**: code behaviour only (bug, data loss, security, broken contract,
  race/deadlock, resource left open); a misleading comment, a name, missing docs
  or a missing test is not a blocker. Security/close examples added.
- **nit**: an explicit `nit:`/`ubernit` prefix stays `nit` unless it describes a
  defect.
- **optimization**: speed/memory/allocation/throughput when that is the point;
  benchmark results count.
- **withdrawn**: "nvm / never mind / ignore that"; **answered=false** for openers.
- `relabel` never caches a per-call fallback under the model identity (one v2
  timeout became a sticky mock label).
- `@svc-…`, `@ci-…`, `@…-bot` mentions are skipped without configuration (29
  commands escaped the v2 skip).

A v3 pass needs the v2 trace as its text source and a **new** cache; the v2
cache is keyed by version and cannot serve v3.

## 2026-11-24 — v2 audit → merged labels (data operation)

The v2 audit (`relabel-audit-v2-report.md`, local) found v2 **worse by volume**
on `comment_type` (v1 better 278 vs v2 183, weighted) and better on
`thread_intent` / `out_of_scope`. The imported v2 labels were corrected with a
**merge patch** (no model run):

- `comment_type`: v1, except v2's `out_of_scope` where v1 said
  `suggestion`/`question`; 980 threads changed, 0 label mismatches on 8,036;
- `question` / `answered` / `phase`: v1. The merge patch is bundle-relative, so
  a store-relative fix added 77 / removed 44 question events;
- `thread_intent`: v2, keeping v1's `withdrawn` (not stored; the outcome is
  diff-derived);
- all 8,036 merged threads are stamped `merge-v1v2`; the 687 no-text openers
  keep `ollama-v1`; outcomes unchanged.

Final: 81,370 events, 2,465 question events, kinds unchanged. The v3 prompt
targets the audit's losses: interrogative requests, code-only blockers,
`withdrawn`, `answered=false` on openers, explicit `nit:`, the leftover `@bot`
skips, and the one timeout fallback.

## v0.20.7 — the backup is taken before the store opens

- `recategorize --apply` and `backfill-replies --apply` copied the DuckDB file
  **after** opening it, which is fine on POSIX and a hard `WinError 32` on
  Windows. `store.backup_db()` now runs before `connect()`, and two ordering
  tests assert the copy exists at connect time.
- No behaviour change otherwise.

## v0.20.6 — replies are events

- prd/76: one `comment_added` per nested reply (`reply=true`, `reply_index`,
  `parent_comment_id`), same object set as the opener, **no labels**. The 5,832
  replies across 5,311 threads were invisible; the log is now complete.
- No metric moves: `ballcourt`/`analysis.jira`/`server.query` exclude replies
  (SQL `coalesce(...) <> 'true'` plus a Python guard), `derive_review_rounds`
  and `derive_approvals_lost` ignore them, and `recategorize` still reads the
  opener. Acceptance is a counterfactual store with the reply rows deleted:
  queues, delivery, comment tax, review rounds and `/api/events` are identical.
- `python -m ingest backfill-replies --hans-scrape DIR --identity PATH
  [--apply]`: re-reads the capture for stored PRs, idempotent by `event_key`,
  backup + contract verify, reports unknown authors.
- 1,588 tests (pytest, 8 workers) and 99 scrape tests green.

## v0.20.5 — the scrape reuses labels it already paid for

- `ingest/labelcache.py`: one digest-keyed, raw-text-free `LabelCache` (moved
  out of `relabel.py`) and a `CachedClassifier` that answers hits without a
  request, calls the inner batch only for misses, and traces every hit with
  `cached: true`.
- The scrape uses `<state-dir>/classify-cache.jsonl` by default for a real
  backend on a non-fixture source (`--classify-cache PATH`,
  `--no-classify-cache`). Mock/fixture runs create no state. A relabel cache can
  be shared by pointing `--classify-cache` at `<out>.labels.jsonl`.
- A per-call fallback (mock-v1) is never cached under the model identity.
- Acceptance: a second scrape of the same fixture makes **0** model calls and
  emits identical labels; 1,571 tests green (pytest, 8 workers, 22.7 s).

## v0.20.4 — pytest for the dev loop

- `requirements-dev.txt` (pytest, pytest-xdist), `pytest.ini`, `.pytest_cache/`
  ignored. Runtime and the scraper artifact are unchanged.
- `python -m pytest tests -q -n 8 --dist loadfile` → **1,543 passed, 21 skipped,
  225 subtests in 14.2 s** (16 workers; 18.7 s at 8). `--dist loadfile` keeps a
  module in one worker because `test_relabel` shares one scrape per process.
- `tests/run_parallel.py` stays as the stdlib fallback for a box without the
  dev deps; both report the same 3 Jira-lab class skips.

## v0.20.3 — the test suite runs in parallel

- `tests/run_parallel.py` (stdlib only) spreads the suite over worker processes
  and packs whole modules by default, because a module's fixtures are shared per
  process. `--times` takes a serial timing run and packs the slow tests first.
- `test_relabel` now shares one live-shaped scrape per process instead of one per
  test: that module fell from **76 s to 12 s**.
- Measured: 1,564 discovered; **196 s serial → ~130 s after the fixture fix →
  15 s at 16 workers** (this box). The 3 class-level skips (Jira lab not
  reachable) are reported by name; they are the 21 cases `testsRun` does not
  count.

## v0.20.2 — comment-kind mix in the metrics; the diff verdict

- `comment_tax` reports `kinds` (`review` / `ci_notice` / `ci_finding` / `bot` /
  `bot_request` / `admin`), so a store whose CI threads were re-categorised no
  longer looks like it lost labels: `threads` still counts every thread,
  `classified` counts the review ones.
- The anchor-diff A/B (21 openers with a hunk) changed 3 labels, two reciprocal
  (`nit`↔`out_of_scope`): **the diff is not an input in v2.** `prd/75` records
  the measurement.
- `prd/76` is the v0.21 design for replies as events (5,832 replies / 5,311
  threads are invisible today).

## v0.20.1 — comment_kind at ingest + recategorize

- The reducer sets ``comment_kind`` on every THREAD from the author kind and the
  ``ingest.citext`` templates, before the model; a bot/CI/admin/bot-request
  thread gets no ``comment_type``. A bot/CI thread whose first human reply is
  the only review substance is labelled from that reply
  (``label_source=reply``), one call per thread.
- ``python -m ingest recategorize --trace ... [--apply]`` re-derives
  ``comment_kind`` for an existing store, removes the model label from
  non-review threads, and repairs the stale ``actor_kind`` on a bot's events
  (the first scrape stamped the coverage bot ``human``). Dry-run by default,
  backup + contract verify on ``--apply``.

## v0.20.0 — label pass v2 and a deterministic non-review pre-filter

The 2026-11-23 measurements changed the second model pass:

- **Prompt v2** (`ollama-v2`, a new classifier version so the label cache cannot
  serve a v1 answer): a short statement that the code is wrong is a `blocker`
  ("this is always false now"), `optimization` is cost-only, the
  `out_of_scope` example no longer pairs `rejected`, and `thread_intent` is
  `unclear` unless the text itself states the outcome.
- **The anchor diff is not an input.** A/B on 21 openers with a hunk changed
  3 labels, two of them reciprocal (`nit`↔`out_of_scope`): instability, not
  signal. The cost (2x tokens, a context hash in the cache) is not justified.
- **`ingest.citext`**: the coverage/Qodana/admin templates the corpus actually
  contains, as closed-set rules with no model. `relabel` now skips those rows
  (2,247 coverage + 30 Qodana + admin notes + configured `@alias` commands), so
  a v2 pass spends its calls on human review text only.
- `comment_kind` / `label_source` / `ci_template` / `ci_issues` /
  `coverage_min` / `coverage_zero` are reserved in the taxonomy; the reducer
  wiring and the `recategorize` migration are the next unit.

## Label subset — audit-driven (2026-11-23)

The independent audit of the relabel patch (`relabel-audit-report.md`, local)
found the model **clearly better on comment_type** (83% of decisive human
samples), **mostly better on questions**, but a **regression on outcomes** and
heavy bot/no-fit noise. Actions taken:
- v0.19.2 keeps diff-derived outcomes when a bundle predates `anchor_changed`.
- The coverage bot `GiCa41` (2,933 events) had been merged with the human
  `GiCa14` by the suffix rekey; split into `CaGi41` (`actor_kind=bot`) and
  `CaGi` (human) — 200 people, contract OK.
- Imported a **subset patch**: 8,952 non-bot threads get `ollama-v1`
  comment_type, 449 DC-BLOCKER overrides, **no outcome changes** (distribution
  identical), thread question deletes + non-bot adds, PR deletes only; 2,933
  bot threads keep mock labels (25% placeholders). Question events 3,014→2,459;
  events 76,213→75,537; insights 1.12 MB. Live v0.19.2.
- Residuals: 88 AI-bot-command question adds, 1,343 untraced (cache) rows, and
  bot/no-fit labels still mock. `prd/75-label-prompt-v2.md` is the next pass.

## v0.19.2 — keep diff-derived outcomes in a relabel

The 2026-11-23 audit found 1,582 outcome changes were a **builder regression**:
a pre-v0.16 bundle has no persisted `anchor_changed`, so `_outcome` recomputed
with `None` and discarded the scrape-time diff result (`rejected`/`walked_back`
and part of `acted_on`). A bundle without the attribute now keeps its
`thread_outcome`; only a bundle that carries it is re-derived. Test included.

## v0.19.1 — a DC BLOCKER is not a model opinion

The relabel patch could downgrade a thread whose DC severity is `BLOCKER` to
whatever the model said (449 of 565 mandatory threads in the first patch). The
reducer's rule is "severity outranks the model" (prd/02); `relabel` now builds
those rows as `blocker` and `labelpatch.apply_patch` forces it again at import,
counting `blocker_overrides`. Tests cover both sides.

## v0.19.0 — rekey command + sprint metadata refresh

**prd/71**: `python -m ingest rekey` — dry-run/apply, suffix (`AABB2→AABB`) or
explicit `--map` merges, store + identity map + label-patch actors in one
transaction, timestamped backup, idempotent, cycles refused; dry-run prints
source split, PR/story counts and shared ticket keys. A live dry-run reports no
mappings (the hand repair is complete). **prd/72**: `--jira/--jira-cloud
--sprints-only` writes a 0-event SPRINT-only bundle; import upserts `sprint_no`
without a run row or watermark move, so the live `S352` labels cost two Jira
requests and no issue re-read (creds-backed run still pending).

## v0.18.1 — one version number, one PRD index

`ingest.__version__` read the stale hardcoded `0.2.0` (bundle generator and
`scrape --version`), while `VERSION`/server were `0.18.0`; it now derives from
`VERSION` (leading `v` stripped) and a test pins the two together. `prd/README`
now indexes 01–70 instead of stopping at 09.

## v0.18.0 — prd/70 combined-corpus QA fixes

Free exploration with the PR layer present produced 15 findings; F-01 was a data
repair (all suffix identities merged, 199 people) and F-02…F-15 are fixed in
file-disjoint units: person roster vs the 40k client cap, one canonical ticket
per multi-key PR (Aging/Delivery/Tickets/Timeline/Verdict, Epic pages list their
PRs), one holder story (`review queue` / `ready to merge`), timeframe-aware
forecast, honest top-bar counts, business-hours queue lanes, year-bearing date
ranges, mock-classifier disclosure, a 1.05 MB `/api/insights` (was 12.2 MB),
full aging PR ids, single epic state pills, per-source Sources columns, and
windowed verdict holder hours. F-16 adds a scrape-time numeric `sprint_no`
(`S352` labels, `S<id>` fallback; a Jira re-scrape with the original identity
map is needed to populate live). QA re-verify: 12 PASS, F-03 completed by the
EPIC/TICKET index fix, F-05/F-06 completed by U4; 0 regressions.

## v0.17.3 — name order, cross-source linking, concurrent relabel

**Actor bug:** Bitbucket's `users.json` renders `"Nomme, Lauri"` while Jira
renders `"Lauri Nomme"`. `split_name` split on spaces only, so the comma stuck
to the first token and the pseudonym came out reversed (`NoLa` vs `LaNo`), and
the linking token (`nommelauri` vs `laurinomme`) never matched. Commas are now
flipped, both orders produce `LaNo`, and the linking token is the sorted name
(`"lauri nomme"`). Existing identity-map entries keep their stored pseudonym
(stability by design) — see the repair note below.

**Concurrent relabel:** relabel's classification loop was serial even with
`--llm-workers 4`, so the container's `OLLAMA_NUM_PARALLEL=4` was unused. It now
runs up to `workers` groups in flight (cache writes stay on the main thread), and
the progress line reports the group count.

**Repair:** a store built from *separate* Jira and Bitbucket identity maps can
hold both `LaNo` and `NoLa`. Import does not reject either (both are valid
pseudonyms); the analysis counts them as two people. To repair, scrape both
sources with **one** identity map (copy the Jira map next to the Bitbucket
scrape and pass `--identity`), re-import (same event keys, actor rewritten), then
drop PERSON objects that no event references.

## v0.17.2 — a trace that cannot be written says so

v0.17.1 swallowed a trace write failure (the callback is guarded so tracing can
never abort a run), which left a 0-byte `.trace.jsonl` with no explanation. The
writer now reports the first failure once (through the timestamped reporter),
records `last_error`/`skipped` in its report, and both the scrape and relabel
print the exact trace path in the start line.

## v0.17.1 — relabel writes the model-call trace too

`relabel` now writes every model call (full request, full response incl.
thinking, timings, labels) to `<out>.trace.jsonl` (`--call-trace PATH`,
`--no-call-trace`). A batch is one record holding all N texts and their
contexts. Raw zone only: never in the patch, never imported. The label cache is
still prose-free.

## v0.17.0 — batched, resumable relabel

`--batch-size N` labels N same-kind texts per request (fixed-length array
schema; per-item validation; a bad batch is retried one by one). `--labels-cache`
(default `<out>.labels.jsonl`) appends each label, flushed per batch, keyed by
the text digest and stamped with model/think/version — no prose, so Ctrl-C, a
stop file (`<out>.stop`) or a reboot resumes with the same command. An empty
thinking answer (the ~20 % HTTP-200 / `content:""` failures) is retried once
with `think:false` instead of falling back to the mock. `--identity` supplies the
asker pseudonym for added question events.

## v0.16.5 — relabel says what it is doing

The relabel run now prints a start line (`N text(s) to classify · T thread(s) ·
P PR(s)`) and its 500-text progress line carries `text/s` and `eta`. The id
context is passed to the classifier so per-call lines name the PR/thread instead
of `?`. (Cosmetic: the patch already carried the ids.)

## v0.16.4 — one read per artifact

The relabel capture mode read the bundle twice (once to scope the replay, once
to patch) — now one parse serves both. `is_label_patch` used to call
`getmembers()`, decompressing the whole archive just to pick a reader; it now
stops at the first member (0.5 ms instead of 35 ms on the 2.9 MB hans bundle,
and no full scan on a 100 MB one). Bundle timestamps ending in `Z` parse without
a tz conversion (~7 % off the 81k-row parse). The gzip itself was never the
bottleneck: ~65 ms of the ~900 ms `read_bundle`; JSON + closed-vocabulary
validation is the rest. Tests pin one read per relabel and a sniff that never
scans the archive.

## v0.16.0 — raw-zone LLM trace + label-only relabel (prd/69)

The classifier now writes **every** call to `<state-dir>/classify-trace.jsonl`:
the exact text, the `/api/chat` body (thinking flag + JSON schema), the full
answer including `message.thinking`, Ollama timings, the parsed labels or the
full error, and the ids it came from (repo, PR, PR commits, ticket keys, thread,
comment, activity, role). It is raw-zone state: never in a bundle, never in the
store. Thinking is back on by default (diagnostic record) with `--no-llm-think`
for throughput. Every call also prints one timestamped progress line (label or
full error); all progress and hans git/merge lines now carry UTC stamps.

`python3 -m ingest relabel --trace … --bundle … --out labels.tgz` replays the
trace through a (different) model and writes a **label-patch** tgz: THREAD
comment_type / thread_outcome / classifier_version and question_raised `phase`,
keyed by object id. `ingest import` auto-detects and applies it as an UPDATE —
no global event re-emit, no new events, idempotent. Question flips (which would
add/remove an event) are counted, not applied. `--hans-scrape DIR` reads the
texts from the capture instead, so a bundle that predates the trace can be
re-labelled without re-walking git. THREAD objects now carry `anchor_changed`
and `resolver_is_commenter` so an outcome can be re-derived from a new intent
without the source.

## v0.15.2 — no thinking tokens in the text classifier

Qwen3 is a thinking model: a plain "hi" spent 190 thinking tokens / 18.7 s, and
the classifier only needs a 30-token JSON object. `/api/chat` now sends
`"think": false` (ignored by non-thinking models), so a 15,540-text run is not
multiplied by a page of deliberation.

## v0.15.1 — visible text-classifier endpoint and fallback reason

A run with a wrong `--llm-url` silently fell back to mock for all 15,540 texts
(the compiled default is the precision-network box). The start line now prints
`ollama:model@url`, the first fallback prints its reason once, and
`text_classifier.last_error`/`url` ride in the manifest, so a 100 %-fallback run
cannot look healthy at the end.

## v0.15.0 — key-scoped hans capture

A hans capture is its own scope (keyless PRs are kept), which made a 10,733-PR
repo capture classify every PR's comments. `--keys-only` restores the ordinary
ticket scope: a PR whose keys are not in `MEGASPEED_TICKET_KEYS` /
`MEGASPEED_TICKET_KEYS_FILE` is dropped **before** activities and text
classification (the cheap key prefilter runs first; the commit log is still read
when the list row has no key). The team's 2,391 resolved keys are in
`ollama-export/demo-team-keys.txt` (sha256 9f490819…).

## v0.14.5 — hans merge-base accelerator + cheap list/limit

Three fixes from the real-capture profile:
- `--limit` was ignored on the hans path (only `--n` capped it), so `--limit 1`
  walked the whole capture;
- `HansTransport._list_values()` computed `megaspeedDiffBase` for **every row in
  the list page** before the limit could stop (two git processes per row);
- per-PR `git merge-base` spawns are replaced by hans's libgit2 **batch**
  accelerator (`tools/bb-merge-base`, pre-built per platform): one process,
  all (target, head) pairs (`[hans-merge] 10 pair(s) in 0.00s` on golden10),
  with a git fallback. Merged-PR parents stay lazily resolved with one
  `rev-list --ancestry-path`. `MEGASPEED_GIT_TRACE=1` logs every remaining git
  call and the accelerator batch.

## v0.14.4 — hans --limit honoured + git tracing

`--limit` was ignored on the hans path (only the legacy `--n` capped it), so
`--limit 1` walked the whole capture. `--limit` now caps every source. With
`MEGASPEED_GIT_TRACE=1`, every mirror git command prints its duration and output
size, so a slow step in a large capture is visible instead of a blank console.

## v0.14.3 — hans merge-base in one query

`HansTransport._merge_parent()` walked the target's entire first-parent chain and
spawned `git merge-base --is-ancestor` **per commit** to find the merge; on a
multi-year mirror the first merged PR alone could take hours (python busy, git
idle between spawns). It now asks
`git rev-list --first-parent --ancestry-path <head>..<target>` once (plus
`rev-parse <merge>^1`) and caches the chain for the old-semantics fallback.

## v0.14.2 — scrape progress with a slow text classifier

The Bitbucket/hans scrape only ticked at PR boundaries, so a 30B Ollama batch on
the first PR (up to 180 s per text) looked like a hang. It now prints an immediate
start line (source · repos · output · classifier mode/model/workers), a
"classifying text" line for the first PRs, and a per-text heartbeat (first text,
then every 10), while fixture runs stay silent. No bundle change.

## v0.14.1 — v0.14.0 QA fixes (prd/68)

16 findings from the Jira-only QA: the Queue crash on an unscoped empty response, dateless/future
sprints (`dates unknown`, focus filters, no inverted bands), person scope on Aging (Jira assignee as
holder), the policy lab falsely disabling refine, day counts printed as hours, the re-plan section under
`only=live`, the no-live-PR count, the duplicate verdict disclaimer, the false “every ticket merged”,
PR-only trend tabs on a 0-PR store (now unavailable; cumulative flow plots story bands), the epic
Markdown export, Sources’ PR-only copy, aging-column clipping and timeline label/phone overflow.

## v0.14.0 — window scoping (prd/67)

The first Jira-only corpus (2,320 stories, 106 sprints, 252 people, no PRs) exposed four all-time views
in a windowed product: timeline actor lanes and the who-is-who legend listed every person ever seen
(now window-scoped, with a hidden count); the aging table returned every open story regardless of the
window (now active-in-window, live by default, dead rows in re-plan); and the constraint verdict named a
station with **0 h owed** as "the constraint" because it ranked the historical tail (now owed-now first;
when nothing is owed it says "no current queue" and lists the historical tails). The carry-over card now
states both scopes: "7 of 36 in the 1 sprint closed in this window" beside "1,607 across 99 sprints".

## Scrape (airgapped) — full value, reliable

- **Bitbucket**: ticket-set scoping · pre-filter + watermark + settled-PR finality · `push_class` (patch-id) ·
  diff size · LLM classification (`qwen3-30b-a3b` on precision). Reliability: reset retries, checkpoint/
  crash-resume, per-PR skip, partial-bundle guard, quiescence check. Import = pre-write gate, batched (~90×).
- **Jira**: Story/Epic/Sprint objects + status/sprint/assign/point/worklog events, cross-source identity
  (one pseudonym per human), worklog-noise (`log_delay_bucket`).
- **Workflow stages (prd/29)**: configurable status→stage projection — `backlog`/`ready`/`in_progress`/
  `in_review`/`in_verification`/`done`/`other` — via `[jira.stages]` (TOML) or `MEGASPEED_JIRA_STAGES`.
  Precedence: config name map → Jira category → name rules. The demo store (`del-combined`) is now
  generated through the install's real workflow (Story: OPEN→READY FOR REFINEMENT→REFINED→IN PROGRESS→
  IN REVIEW→IN VERIFICATION→CLOSED; Bug: NEW→TRIAGED→…→RESOLVED), so `in_review`/`in_verification`
  boundaries and the QA segment are measured on live data (e.g. DEL-167 `verification→done` = 8.0 h).
- **Scope**: `MEGASPEED_TICKET_KEYS` > `MEGASPEED_JIRA_EPICS` (resolves epics → children, one extra search)
  > `MEGASPEED_JIRA_PROJECTS`. Scope rides the manifest → `--verify` enforces it with only the epic env set.
- **Team scoping (prd/66)**: `MEGASPEED_JIRA_TEAMS` is an **AND** criterion alongside projects / epics /
  keys (teams *within* those), resolved once through the team field. "Team" is not a standard Jira field:
  it is the Atlassian Teams custom field (`com.atlassian.teams:rm-teams-custom-field-team`), discovered
  by name or pinned with `MEGASPEED_JIRA_TEAM_FIELD`. On Cloud the Teams field compares a team **id**
  (`"Team[Team]" in (<id>)`), so the inspector ranks the populated field first and prints the name, the
  id and the JQL; names are resolved through JQL autocomplete where supported. `python3 -m
  ingest.jira_fields --issue KEY` (or `--list`) prints the field id and the exact settings to use. Cloud auth
  accepts either an account e-mail + API token (Basic) or a Bearer PAT; a blocked `/serverInfo` falls
  back to `/myself`, and a total 401/403 prints the method sent and the env vars to fix.
- **Cloud Jira** (`--jira-cloud`): `proxy/cloud_jira_proxy.py` emulates Cloud v3 over the DC lab
  (Bearer PAT, cursor pagination, name-discovered custom fields, Tempo stub); verified byte-equivalent.
- **Tempo worklogs (prd/30)**: DC + Cloud read Tempo timesheets (`/rest/tempo-timesheets/4/worklogs/{key}`)
  via `--tempo` / `MEGASPEED_JIRA_TEMPO` / `[jira] tempo`; reduced `worklogged` events byte-identical to
  native; Tempo Cloud `createdAt`/`startDate` mapped to the native shape. (Real Tempo install = licence.)
- **Hans import (prd/31)**: `--hans-scrape <dir>` ingests Bitbucket from a hans scrape dir (REST dumps +
  git mirror), deriving commits/diff/push_class from the mirror and comments from activities; source
  label `hans` (the only source allowed to import a keyless PR).

## Analysis → suggested rules (answers prd/15 Q1–Q4)

- Ball-in-court → blocking/queue/delivery · **business-hours calendar** (overrides/vacations/EE holidays) ·
  vacation-blocking · **flow efficiency** · **Kaplan–Meier survival** · **Jira-layer** (waiting
  decomposition — 8 segments, or 9 with the QA split — carry-over, point churn, worklog cross-check) ·
  **stacked-PR cascade** · **simulation** (calibrated SimPy + validation gate).
- **Simulation** validates baseline within ±20% (median) on both `del3` and `del-combined`, all 8 seeds.
  `QUEUE_RECOVERY=0.6` (new, disclosed) fixes the median under-prediction — root cause was the Poisson
  P-K queue over-estimate, not `SERVICE_SHARE`.

## UI — desktop-first AND phone (prd/28)

- **Ticket-centric view** `#ticket/KEY` + `GET /api/ticket/{key}` — "why did DEL-167 take 3 weeks",
  8-segment decomposition, honesty-censored prose.
- **Rules drill-down** (every suggestion expands to its full item list, impact-sorted; the at-stake
  headline counts each cost pool once) · **sprint lens** (`/api/sprints`, bands + story filter + URL,
  done-by-end/late/never, carry-over at the close) · timeline/blocking/queue/delivery/overview/sources/
  policy-lab (work-unit throughput + a verdict per scenario row).
- **Rules ↔ policy-lab reconciliation (prd/43)**: each rule whose primary advice is a lab preset carries
  the lab's own verdict ("models this at +N % cycle — not a measured win", "no clear effect", or the
  supported %), a **review-round-cap** rule ranks on the measured rounds↔cycle correlation (r ≈ 0.6),
  and the page states the lab's best scenario. The sentinel's response clock is gate-aware (last peer
  approval → response, ~6 h), the ticket-page Timeline chip scopes to the ticket, the overview tile
  counts people only, and sprint "by end" excludes Jira-done stories whose PRs never merged.
- **Constraint verdict (prd/58)**: Overview opens with **one** claim — the station with the largest
  *removable* wait pool (live in-station age + the completed stories' hours above the station's own p85)
  on the story clock, with its PR-ball-clock holder split, its ties and its adjacent findings (no-live-PR
  stories, Done-in-Jira-but-unmerged PRs). The exploit → subordinate → elevate ladder carries the policy
  lab's own verdict per rung and **blocks** elevate while exploit items are owed; Rules shows the same
  verdict as a banner, keeps the current rung's levers and the `measured` diagnostics in place, and
  discloses every other lever behind "Rules for the next constraint" (a persisted Show-all toggle).
  On del-combined the verdict is review / approval gate: 619 h removable (238 live + 382 tail), not
  refinement's 2,420 h of history; exploit #53/#55/#60, round cap −13 %, SLA −9 %, sentinel "no clear
  effect".
- **Responsive** (≤640px): off-canvas drawer, two-row top bar, bottom-sheet detail, pinch/pan/tap touch,
  list-first entry + card-stacked tables. Desktop (1600px) and medium (900px) verified pixel-identical.
- **Phone UX (post-review)**: ticket keys visible on the timeline (epic→story→PR hierarchy at every zoom,
  `DEL-100 #1` PR rows), one-finger vertical scroll over charts with horizontal-pan + pinch preserved, no
  right-edge clipping or vertical word-wrap (`scrollWidth` 412 on every view; `docs/QA-ux-phone.md`).
- **Versioning (prd/32)**: `v0.9.0` tagged on main; `/api/meta` + the meta strip show `v0.9.0 · <sha>`
  (git describe → `VERSION` file → hardcoded fallback, `scraper-*` tags excluded).

## Review model (prd/40, the middle ground)

- **Participant-status vector + debt + ready** in `analysis/ballcourt.py`: `status[r]` per roster
  member, `debt` (whose objection stands), a `ci` flag; `pending`/`author_open`/`ready`/`ball` are
  derived. `holders` = author-while-in-debt ∪ pending is the truth; `ball` is a priority label.
- Measured on the corpora (merged PRs, wall-clock): standing-approval person-hours **1380 → 0**
  (del-combined) and **411 → 0** (megaspeed); push-unapproval author hours **48 → 0** / **146 → 0**;
  `ready` carved out of review wait **1340 h** / **1689 h**; sentinel pending hours **8620 → 4063** /
  **823 → 562** with `sentinel_after_peers` (default on, `MEGASPEED_SENTINEL_AFTER_PEERS=0` off).
- Per-holder calendar pricing (`holder_hours`), episode-level responsiveness/sentinel medians,
  `solo_hours`, pending-at-merge `unrequired`, `ready`/`doubly_blocked`/`ready_since` in the delivery
  rows, and the one-line PR drawer state. `_rounds` follows `concepts.md` §6 (del-combined 250 → 188,
  megaspeed 87 → 48) in both `rules` and `jira`.

## Performance (prd/33, from the adversarial review)

- **queue_series** difference-array (82.7 s → 419 ms @1 h buckets, byte-identical) · **business_hours/`_cycle`
  memoization** (1.94× on `/api/insights`) · **gzip middleware** (22.4 MB → 1.14 MB) · **`/api/ticket` cache**
  (warm 0.33 s → 15 ms) · **relations JOIN** (2.79 s → 1.34 s).
- **Scrape**: incremental checkpoints (4,000 PRs 44.6 s → 5.7 s) · git-cache memoization (26 → 11 git
  runs/PR, warm 0 fetches) · bounded LLM concurrency (`--llm-workers`, 3.5×).
- **Timeline canvas virtualisation**: canvas is a window on the lane list (bounded height, only visible
  rows drawn) — 5,240 PRs render in ~4 ms instead of blanking past the 65,535 px limit; desktop + phone.
- **`/api/ticket` cold-path**: a per-store analysis bundle (court + Jira layer) is built once and shared
  across `/api/ticket`/`/api/insights`/`/api/sprints` — new keys drop 41.7→15.5 ms (6× at 1k stories).
- **Light theme + toggle**: design tokens on `:root` (dark, unchanged) overridden by `[data-theme="light"]`;
  canvases recolour via tokens; toggle in the top bar (44px on phone); persisted + `?theme=` deep link.

## Deferred / not urgent

1. **Tempo install** in jira-lab (code path done; real install blocked on the org's Tempo licence —
   the Marketplace JAR download is empty without one).
2. **Production creds**: `MEGASPEED_BB_*` / `MEGASPEED_JIRA_*` / `MEGASPEED_JIRA_CLOUD_*` (DC labs only now).
3. **Perf long-tail** (deliberately deferred): classification content-hash run-level memo, per-list-page
   fetch batching, `/api/queues` bucket cap for huge windows — see `docs/review-performance.md`.

## Exploratory QA — findings fixed and re-verified

Terminology is pinned in **`docs/concepts.md`**. The exploratory test (`docs/QA-exploratory.md`, 25
findings) was classified into PRDs and implemented: prd/34 (bots/sentinel/scope), prd/35 (d=8 h),
prd/36 (lifecycle labels, reopens, 9/9, per-story), prd/37 (sprint done-by-end, additive at-stake,
impact-sorted drill-downs, stale-PR/sentinel-tail/sprint-on-time rules), prd/38 (clickable PR rows,
ticket search, landing, drawer, sources), prd/39 (PR-size histogram + sliders).

A **fresh adversarial QA** (`docs/QA-fresh.md`, same three questions, no prior findings) confirmed
~20 of 25 fixed, then a second-order pass landed: prd/41 (abandoned zombie PRs, threshold/footer
counts, tied-segment + "at stake (assumed)", #53 0/2 pending, policy verdict signs, sprint drill-down
scope, solo-hours) and prd/42 (response-time comparison, done-but-open list, ticket benchmark, PR-drawer
completeness, size-vs-cycle, policy knobs, sprint scope-creep). Comparison: `docs/QA-comparison.md`.

## Important

- `jira-lab` container's application data is bind-mounted from
  `~/dev/megaspeed-wt/jira-lab/jira-lab/home/jira-lab` (UID 2001). **Do not delete that directory** — it
  is the live DC lab's home, even though the worktree record is gone. All other worktrees pruned.
- Harness token: `MEGASPEED_HARNESS_TOKEN` / `MEGASPEED_HARNESS_TOKEN_FILE`; the default token file is
  created exclusively (first writer wins) so concurrent servers no longer clobber each other.
