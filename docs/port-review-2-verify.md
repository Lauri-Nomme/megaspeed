# Port review 2 verification: the closure, checked

Fresh-eyes verification of the closure of `docs/port-review-2.md` against
`main` @ `v0.64.0` (`9d5dd61`), on branch `port-review-2-verify`. Nothing below
is taken from the follow-up tables (`§6`–`§10`) or from `docs/port-status.md`;
every verdict was checked in the code and by running it.

## What I ran

In a worktree of `9d5dd61`, with the extension built privately from the
worktree sources (`rust/msp-insights-py/build.sh` to a private install path):

```
MEMCAP=8G tools/memcap .venv/bin/python -m pytest tests -n 6 --dist loadfile \
  -q -o addopts=''                     -> 2894 passed, 48 skipped, 826 subtests, 62.73 s
cargo test --release (no MSP_DUCKDB_DIR,
  after the default duckdb/ exists)    -> 52 passed
pytest tests/test_rust_large_fixture.py -> 9 passed, 17 subtests, 2.81 s
bash tools/parity_gate.sh              -> 122 matched, 0 failed, twice across a
                                          restart, 9.81 s
bash tools/parity_gate.sh --record
  (to a scratch baseline)              -> 122 recorded, byte-identical to the
                                          checked-in tools/baselines/large_store.json
targeted subset (body oracle, lazy
  court, identity, one-engine, query
  samples)                             -> 69 passed, 1 skipped, 115 subtests
pytest tests/test_lazy_court.py        -> 8 passed, 19 subtests
```

Targeted probes (scripts kept outside the tree) measured:

* **Gate teeth (real difference).** I added one field to `/api/verdict` in the
  worktree and ran `tools/parity_gate.sh`: exit **1**, `120 matched the
  baseline, 2 failed` (`/api/verdict {'days': 1882}` and `{'days': 28}`), then
  reverted the edit. A `--record` run is refused unless two recordings are
  byte-identical.
* **Artefact lifecycle** on a small store: first `/api/insights` 200 (168 ms, one
  457-byte file); delete the file -> 200 in 21 ms with the file rewritten;
  delete it again with the in-memory report evicted -> 200 in 36 ms;
  **corrupt the file** (`not json`) -> 503 forever (`the insights body refused:
  expected ident at line 1 column 2`), both requests; remove it -> 200.
  **Unwritable disk** (`_write_advice_disk` no-op) -> 503 on every request
  (`retryable` absent, i.e. false) even with a cached report.
* **Transient lab failure** (`policy_lab.calibrate` raising a lock-shaped
  message): one call across three immediate requests (cooldown works), 503
  body carries the full driver text including store path, PID and user; with the
  patch removed, still 503 inside the 30 s cooldown; after the cooldown it is
  200 in 36 ms. With `ADVICE_FAILURE_TTL_S = 0.5`, the third request after
  0.6 s ran the lab again and answered 200 (635 ms).
* **Writer lock** (a separate process holding a read-write DuckDB connection,
  warm caches): cold `/api/delivery`, `/api/blocking`, `/api/insights` all 503
  `StoreLocked`/retryable with no driver text; warm `/api/delivery`,
  `/api/blocking?days=28`, `/api/queues` retryable 503; **warm
  `/api/ticket/…`, `/api/digest/reviews?days=28`, `/api/digest/worklog?days=28`
  and (after a warm delivery) `/api/digest/hygiene?days=28` answer 503
  `{"error":"store read failed","reason":"RuntimeError"}`**, not the retryable
  lock shape.
* **Identity**: touching a Rust source to a future mtime makes `engine_status`
  report the file and `MEGASPEED_STRICT_ENGINE=1` `import server.app` exit 1;
  restoring clears it. Synthetic roots show deletion of a source, a content edit
  with an older mtime, a `Cargo.lock` edit, an edit 1 s after `built_at`, and a
  root with no `rust/` are all silent. A **source-only rebuild** (`touch` a
  `.rs`, then `build.sh` to a fresh path) produces a new binary that still
  reports the **old** `built_at`, so the check flags that freshly built binary
  as stale.
* **Query twin** on a generated 3,000-PR / 2,400-story store, both shipped
  stores, an empty window and a no-Jira fixture: `rounds`, `first_review`,
  `story_count` samples equal the moved reference in every case (e.g. 3,000
  PRs at 1882 days: 2,569 / 3,000 / 2,400 samples; 28 days: 197 / 230 / 174).
* **Route laziness** on a 200-PR/720-PR generated store (patch-a-build
  recorder + timings): `/api/insights` with a cached artefact, `/api/delivery`
  (including `repo=`), `/api/blocking?days=…`, `/api/aging?days=…` (default
  and `kind=pr`) call `rust_court.build` **0** times; `/api/queues`,
  `/api/trend`, `/api/forecast`, `/api/sprints`, all-time `/api/blocking`,
  `/api/aging?thresholds=fixed` and `/api/aging?repo=…` call it once. Cold
  medians on the 720-PR store: delivery 118 ms, windowed blocking 85 ms, aging
  151 ms, insights (cached artefact) 161 ms, queues 174 ms (45 ms in the
  build), all-time blocking 129 ms (66 ms in the build). Shell equals the built
  court on every cheap field; against the Python loader it also matches on
  snapshot, sentinels, bots, sources, source_facts, events, calendar id/mode/
  assumption/warning and `role_of` — except `calendar.summary()["sources"]`
  (the shim returns `[]`, the Python Calendar returns the config paths) and
  `CalendarShim.working_days(..., person)` ignoring that person's vacations.

## 1. Verdicts

### The review-2 §1 nine and §4 list

| # / item | verdict | evidence (file:line, command) |
|---|---|---|
| §1.1 / §4.5 build identity | **partial** | `rust_compute.engine_status` (`server/rust_compute.py:297-365`) now compares the newest `*.rs`/`Cargo.toml` mtime under `rust/` with `built_at`, cached once per process (`:202-272`, `:394`); `/api/meta` carries it; `deploy/megaspeed.service:17` and `deploy/README.md:62` set `MEGASPEED_STRICT_ENGINE=1`. Probe: future mtime -> named problem, strict import rc 1. **Still misses** deleted sources, content edits with an old/preserved mtime, a `Cargo.lock` change, an edit inside the 2 s tolerance, and `rust/` absent; with no `.git` and no `rust/` it is silent. **New false positive:** `rust/msp-insights-py/build.rs` does not list `msp-insights/src` in `rerun-if-changed`, so a source-only rebuild keeps the old `built_at` (measured: new `.so`, `built_at` still the previous build) and the strict unit then refuses a module that *was* rebuilt. |
| §1.2 / §4.4 ingest-lock surface | **partial** | Cold lock 503 retryable; `store_inputs` classifies the open (`rust_compute.py:683-692`); `_cheap_court`/`_full_court`/`_full_jira` classify (`server/rust_tickets.py:153-224`); `test_lazy_court` passes. **But** `gaps`, `threads`, `open_threads`, `sizes` and `epic_actors` call the handle directly with no classifier (`:191-194, 226-247, 249-268, 283-289`), and the writer probe shows the generic `RuntimeError` 503 on `/api/ticket`, `/api/digest/reviews`, `/api/digest/worklog` and warm-delivery `/api/digest/hygiene`. |
| §1.3 query determinism + CI version | **met** | Unchanged; `.github/workflows/server.yml` has `fetch-depth: 0` / `fetch-tags: true`; `test_version` is in the passing 2,894. |
| §1.4 fallback decision | **partial** | The two Python 200s are gone: a refusing `SAMPLE_SOURCE`/`None`/missing-metric is a 503 `EngineUnavailable` for `cycle` and `rounds` (`analysis/query_facts.py:2141-2215`, `server/app.py:316-320`), and a refusing/`None` `done_keys` is a 503 on `/api/digest/hygiene` (`server/app.py:1817-1834`, `server/digest.py:2660-2672`). `rounds`/`first_review`/`story_count` are ported. **But** `analysis/query_facts.py:2224-2232` still ships seven Python emitters in `EMITTERS` and `emit` still runs them outside a session (`:2235-2272`); `tests/test_one_engine.py:347-349` pins exactly that set. |
| §1.5 / §4.2 lab artefact | **not met** | Still `analysis/simulation.py` in-request under one global lock (`server/app.py:2498-2549`, `:2564-2649`); cold `/api/insights` is still the lab build. The two original bricks are improved (removed file is re-materialised; a failed build is in `_advice_failures` for 30 s, not forever, and recovers after TTL). **Still bricks:** a corrupt artefact (`_ensure_policy_lab` returns `_read_advice_disk(...) or {}` without rewriting, `:2526-2527`) and an unwritable `.cache` (`_write_advice_disk` swallows `OSError`, `:2429-2440`, then `:2540-2548` raises on every request). Cooldown advertises `retry_after_ms: 1000` (`:352`) for a 30 s TTL (`:2399`). |
| §1.6 / §4.8 large-store parity fixture | **met** | `tests/test_rust_large_fixture.py`: 720 PRs, four repos, court dump field by field, 17/17 blocks, 22-key/27-block body from the moved reference, one ticket page with its PR half; **9 passed / 17 subtests, 2.81 s**; CI step before the gate. |
| §1.7 dead surface | **met** | `story_rows`/`sprint_rows`/`metric` absent from the PyO3 surface; sweep is one server with `--record/--baseline` (`tools/parity_sweep.py`). |
| §1.8 `_CONFIG` -> `Paths` | **met** | `Paths`/`DEFAULT_PATHS` (`server/rust_compute.py:45-70`); no `_CONFIG` left (`grep _CONFIG server/rust_compute.py` only the docstring history). |
| §1.9 / §4 rec 9 lazy Python court | **met for the claimed routes; partial on locks** | `_LazyCourt`/`_full_court`/shell (`server/rust_tickets.py:68-189`, `server/rust_court.py:249-371`); route probe shows 0 builds for cached-artefact insights, delivery, windowed blocking/aging and 1 for the rest exactly as claimed. `test_lazy_court` 8/19 pass. Shell-field comparison caveats above (`summary.sources`, person `working_days`); lock classification is the §1.2 partial. |
| §4.1 body oracle | **met** | `tests/test_rust_compute.py:330-382` builds `reference.build` + `insights_reference.insights` + `aging.rule_thresholds`; only the persisted lab report/yield is shared. Re-probed stub of `rust_compute.insights` -> Python body still 22 keys, 27 metric blocks, no marker (the test suite's parity test also passes). |
| §4.3 scrub `EngineUnavailable.detail` | **not met as written** | `_refusal` keeps the engine text unless it matches the marker denylist (`server/rust_compute.py:430-456, 643-652`). The lab failure bypasses `_refusal`: `_compute_advice` puts `str(exc)` into `advice.unavailable(...)` (`server/app.py:2639-2648`) and `_ensure_policy_lab` puts that note into `EngineUnavailable.detail` (`:2541-2548`). Measured 503 body: `... could not run on this store: IO Error: Could not set lock on file "/srv/secret/tenant.duckdb": Conflicting lock is held in /usr/bin/python3 (PID 4242) by user someone`. `_store_error` also logs `exc.reason` to stderr unconditionally (`:338-342`), not behind `MEGASPEED_DEBUG`. A synthetic message without a denylisted substring (`driver failed reading /srv/secret/tenant for someone`) also reaches `detail` verbatim. |
| §4.6 retire query twin | **partial** | Three metrics ported and equal (independent 3,000-PR, empty-window and no-Jira runs), `PYTHON_ONLY` deleted, refusal 503 for all ten. **The seven-metric `EMITTERS` fallback was not deleted**; `analysis/query_facts.py` still contains the shipped Python implementations and they are the parity oracle for the seven Rust builders (`tests/test_rust_query_samples.py:44-49`). No route calls them outside a session today. |
| §4.7 `done_keys` fallback | **met** | `rust_compute.done_keys` raises (`rust_compute.py:700-716`); digest refuses on `None` (`server/digest.py:2660-2672`); probes: refusal 503 EngineUnavailable, `None` 503, no Python keys. |
| §4.9 check in sweep baseline + CI gate | **met** | `tools/baselines/large_store.json` (122 entries, 20,186 B, no `(fallback)`), `tools/parity_gate.sh`, CI step in `.github/workflows/server.yml`; gate matched twice, byte-identical to a fresh `--record`, and fails with exit 1 on an injected `/api/verdict` change. Limits: 83 read cases + 24 catalog + 15 query docs is *not* every route/query shape; the baseline stores digests, so a deliberate re-record diff is opaque to review. |
| §4.10 fix build story | **partial** | `rust/duckdb_dir.rs` inline default `<repo>/duckdb` in both `build.rs`; `fetch-duckdb.sh` defaults there; `build.sh` derives its root and drops the `/tmp` probe; `deploy/README.md:16-41` documents fetch/build/`/api/meta` gate; `cargo test --release` works with the default once `duckdb/` exists. **Still:** `rust/msp-insights-py/src/lib.rs:134` hardcodes the checkout path as the `service_root` fallback; `docs/port-status.md:181-183` still says the Python rules answer `/api/insights` when the extension refuses (false, and contradicts one engine); and the `built_at`/rebuild issue in §1.1. |

### The follow-up sections §6–§10

The artefact, leak and lazy-adapter fixes that precede `§6` (`cea7c66`,
`9357589`) have no follow-up section in the review doc; their status is the
`§1.2`, `§1.5` and `§4.3` rows above.

| section / row | verdict | evidence |
|---|---|---|
| §6 dev-case identity (mtime vs `built_at`, strict) | **partial** (see §1.1) | Touch/strict/restore reproduced; cache, target-skip and 2 s tolerance present; misses deletion/old mtime/`Cargo.lock`/no-`rust/`, and false-positives after a source-only rebuild. |
| §6 build default / deploy docs and strict unit | **partial** | `rust/duckdb_dir.rs`, `fetch-duckdb.sh`, `build.sh`, `deploy/megaspeed.service:17`, `deploy/README.md` present and the commands work; the hardcoded `service_root` fallback and the stale `port-status.md` claim remain. |
| §7 body oracle | **met** | Stub probe and code above. |
| §7 `/api/query` sample refusals | **met** | `QueryRefusalTests` in the 69-test run; probes show 503 for `cycle` and `rounds`, with no `blocks/metrics/rows/kpis`. |
| §7 three metrics `PYTHON_ONLY` | **met at that commit; superseded** | `PYTHON_ONLY` absent at HEAD; §9 ported them. |
| §7 `done_keys` refusal | **met** | As above. |
| §7 two divergences found by the oracle | **met** | `test_a_pr_only_store_states_the_same_notes` and `test_the_flow_efficiency_rule_prices_rows_past_the_pipeline` pass; Rust `flow_excess` change and note handling present. |
| §8 large fixture reaches body + ticket page | **met** | 9/17 in 2.81 s; body 22 keys/27 blocks; ticket page non-empty `prs`. |
| §8 sweep baseline and `parity_gate.sh` in CI | **met** | Gate, record, CI step, injected failure all verified. **Counts in the table are stale:** actual baseline is **122** entries / **20,186 B** (not 121 / 20,042); §10 has the correct 122. It is not the whole surface: calendar/events/objects/annotations/eval/screenshot routes and query corr/histogram documents are outside the matrix. |
| §9 three metrics ported, `PYTHON_ONLY` and `(fallback)` gone | **met, with one overclaim** | Samples equal on the generated 3,000-PR store (28/1882/empty), both shipped stores and no-Jira; no `PYTHON_ONLY`; baseline has no `(fallback)`. **"This closes rec 6" is false:** seven `EMITTERS` remain in shipped `analysis/query_facts.py`, as pinned by `test_the_engine_owns_every_registry_metric`. |
| §9 pinned pairs/histograms stay Python | **met as stated** | `query_facts.emit_pair` / `pr_size_histogram` drive `query_layer.py:2776,2836`; documented surface unchanged. |
| §10 lazy court for the claimed routes | **met** | Route build-recorder and timings above; 8/19 lazy tests; output equal to the gate baseline and body/block oracles. |
| §10 shell == build field by field | **mostly met, with caveats** | All current cheap fields equal on the large fixture; shell and build share the shim so `calendar.summary()["sources"]` differs from the Python Calendar (empty vs config paths) and `working_days(..., person)` ignores vacations. No current route reads either, but the claim "the cheap values a lazy reader sees are the ones the built court carries" is only about the shim, not the Python calendar it replaces. |
| §10 both lazy paths classify a lock | **partial** | `_cheap_court`/`_full_court`/`_full_jira` do; direct adapter getters do not (writer probe above). |
| §10 suite / gate / fixture numbers | **met** | Suite 2,894/48/826 matches; gate 122 matches; fixture 9/17 in 2.81 s; cargo 52. Cold route timings were not reproducible against the absent 2,758-PR store, but the 720-PR measurements show the same 0-vs-1 build split and magnitudes. |

## 2. The strongest criticism, re-assessed

**Review-2's strongest criticism** was that the insights-body test compared the
engine with itself, so the central parity claim was a tautology. **That is now
genuinely fixed:** `python_body` is the moved Python reference over the Python
loaders, a stub of the engine leaves it intact (22 keys, 27 blocks), the fixture
compares the whole body and a ticket page, and the oracle caught two real
divergences before this state. The gate is now a gate: the baseline is checked
in, CI runs it twice across a restart, a fresh record is byte-identical, and an
injected route change fails with exit 1.

**What still lets a divergence ship silently, ranked:**

1. **The oracle files are still ordinary editable test/shipped code.** Editing
   `tests/support/insights_reference.py`, `court_fixture.py`,
   `query_reference.py`, or the shipped Python metric functions that the large
   fixture uses as its Python side (`analysis.rules`, `analysis.jira`,
   `analysis.aging`) still turns a red test green with one edit and no
   provenance check.
2. **The seven remaining query emitters in `analysis/query_facts.py`** are both
   a shipped second implementation and the parity oracle for their Rust
   builders. Inside a session they are unreachable; a future route or caller
   that calls `query_facts.emit` without a session gets the Python answer for
   seven metrics (and a refusal only for the other three). The `corr`/histogram
   documents and pinned pairs are not in the sweep matrix.
3. **The surface baseline is a regression gate, not a cross-engine oracle.**
   Its 122 answers are hashes generated from the same engine; it catches
   *changes* on that one generated store, but not "this was never equal to
   Python", and it omits some routes and query shapes. A deliberate re-record
   with a bug in the same commit is an opaque 20 kB digest diff unless someone
   uses `--record-bodies`.
4. **A source-only rebuild can be refused as stale** and a source deletion or
   mtime-preserving edit is invisible; if someone works around that by turning
   off `MEGASPEED_STRICT_ENGINE`, the identity gate is gone entirely.
5. **The lab failure seam:** driver text still reaches a 503 body (and the
   journal, unconditionally) through `_ensure_policy_lab`, and a corrupt or
   unwritable artefact still permanently 503s three routes. The suite's
   leak test only exercises `_refusal`, so it stays green.

## 3. New risks introduced by the closure

* **Lazy court:** the proxy/shell split is correct for today's readers, but
  correctness now depends on knowing which fields are in `_CHEAP_COURT` and on
  the shim matching the Python Calendar. Two divergences already exist
  (`summary.sources`, person-specific `working_days`), unread today. A future
  cheap reader that mutates the shared `bots` set or expects the full calendar
  gets different behaviour depending on whether an earlier request warmed the
  graph. The direct-adapter lock holes above are also new visibility: the lazy
  paths moved DB opens inside route bodies, after the old wrapper classifier.
* **Artefact cooldown:** a failed build is now cached 30 s, but the 503 still
  advertises `retryable: true` with `retry_after_ms: 1000`; a client that obeys
  it retries into the same cached failure for the rest of the TTL. Failures are
  keyed by the store stamp, so a new ingest makes a fresh entry; there is no
  bound/expiry sweep beyond 32 entries.
* **Checked-in baseline:** maintenance is now a real chore with an opaque file;
  any deliberate surface change needs `--record` in the same commit, and a
  digest diff tells the reviewer nothing about *what* changed. It also pins one
  deterministic generated store; route or query changes that only affect other
  store shapes are invisible.
* **Query twin's reference:** three retired emitters live in
  `tests/support/query_reference.py`, but the other seven retain their
  implementations in `analysis/query_facts.py`; the "moved reference" pattern
  is only half applied and the shipped half is still importable by the service.
* **Source-mtime identity:** it makes `build.sh` after a source edit produce a
  binary that `MEGASPEED_STRICT_ENGINE=1` refuses to start (measured), and its
  accuracy depends on filesystem mtime preservation rather than source content.

## 4. What remains Python (end state from the code)

* **Policy lab:** `analysis/simulation.py` (2,398 lines) + `analysis/advice.py`
  (427), called in-request from `/api/insights` / `/api/verdict` /
  `/api/digest/overview` to build the artefact the extension reads. It is still
  the single cold cost and the only analysis input not computed in Rust.
* **Vocabulary:** `analysis/vocabulary.py` (144 lines, values only).
* **Classes:** `BallCourt`/`Interval`/`PRState`/`Charge` and
  `Story`/`JiraData`/`Cycle` in `analysis/ballcourt.py` and `analysis/jira.py`;
  adapters and Python views type on them.
* **Query layer:** `server/query_layer.py` (3,917 lines) compiles/validates/
  aggregates documents; `analysis/query_facts.py` (2,279) still holds the seven
  shipped emitters, the pinned-pair and histogram implementations, the absence/
  dimension helpers; `analysis/query_registry.py` (1,663) is the catalog.
* **Views/statistics:** `analysis/tickets.py` (2,731), `trend.py` (833),
  `forecast.py` (892), `verdict.py` (1,034), `stability.py` (367),
  `aging.py` (861), `before_after.py` (612), `calendar.py` (1,024),
  `annotations.py` (333), `rules.py` (2,020), `jira.py` (4,091) and
  `server/digest.py` (2,772) / `server/what_next.py` (1,047), all reading the
  extension's adapter objects and producing pages.
* **Test reference:** `tests/support/insights_reference.py` (2,710),
  `court_fixture.py` (1,106), `aging_reference.py` (310),
  `query_reference.py` (202, three metrics), `large_store_fixture.py` (404),
  `reference.py` (94), `store_fixture.py` (170), `vocabulary.py` (38).

**Is the story honest?** Mostly: the shipped service has one engine for the
numbers the routes compute (court, blocks, body, delivery/aging/queues/
sprints/etc., and query samples inside a session), and the moved references and
large fixture make the cross-engine claim real rather than a tautology. It is
not literally one engine: the lab simulation is Python, the query document
layer and page views are Python by design, and the seven query emitters are
still shipped Python duplicates rather than a moved reference — and rec 6's
"retired the query twin" is therefore overstated. The lingering
`docs/port-status.md:181-183` paragraph ("the Python rules are still what
`/api/insights` answers with when the extension refuses") is outright stale
and should be removed, even though the service code no longer does that.

## 5. Overall: one engine enforced, or two with a better story?

For the route surface, **one engine is enforced**: every `rust_compute` wrapper
raises instead of returning `None`, `/api/query` refuses inside a session, and
`done_keys` refuses instead of recomputing. The gate covers the whole generated
fixture surface and runs in CI. The architecture is not two live engines with a
better story; it is one analysis engine plus (a) a Python lab that produces a
persisted input, (b) Python view/query compilation over the adapter objects,
and (c) seven still-shipped Python query emitters that are route-unreachable
but remain a second implementation and the oracle for their Rust counterparts.
The seam's honesty now rests on the fixture/oracle discipline rather than on
the absence of Python.

## 6. What I would do next, before the next feature

**Before the next feature (small, high value):**

1. **Stop leaking driver text through the lab path.** Put a class-level sentence
   in `EngineUnavailable.detail` for lab failures (keep the raw exception only
   in the debug log), log `_store_error`'s engine reason only behind
   `MEGASPEED_DEBUG`, and replace the marker denylist in `_refusal` with a
   class-level category (or scrub paths/PIDs/users by structure, not known
   words). Add a regression test that raises a lock-shaped exception from
   `policy_lab.calibrate` and asserts the body contains no path/PID/user.
2. **Finish the lazy-adapter lock classification.** Wrap `gaps`, `threads`,
   `open_threads`, `sizes` and `epic_actors` with the same `_is_locked` ->
   `StoreLocked` classification as `_full_jira`/court, and add the warm-cache +
   writer probe for `/api/ticket`, `/api/digest/reviews`, `/api/digest/worklog`
   and `/api/digest/hygiene`.
3. **Finish the artefact repair paths.** Treat a corrupt file as missing
   (`_read_advice_disk` returning `None` must not be followed by an early
   `return {}`), surface an unwritable `.cache` distinctly instead of silently
   swallowing the write and then refusing with `retryable: false`, and make
   `retry_after_ms` reflect the remaining cooldown (or only advertise
   retryable once a retry can succeed).
4. **Delete the remaining seven `EMITTERS` entries from the shipped
   `analysis/query_facts.py`** and move them to `tests/support/query_reference.py`
   (or make `emit` raise outside a session for every metric); update the test
   that currently pins the seven. That makes rec 6 true and removes the last
   shipped duplicate.
5. **Fix the identity rebuild false positive** (make `build.rs` rerun on
   `msp-insights/src` changes, or hash source contents instead of mtime) and
   close the obvious misses (deleted source, `Cargo.lock`); remove the
   hardcoded `service_root` fallback in `rust/msp-insights-py/src/lib.rs:134`
   and the stale `port-status.md` paragraph.

**Later / optional:** provenance hash or keeper for the oracle files; add
`corr`/histogram query documents and the remaining routes to the sweep matrix;
align `_CalendarShim.summary()["sources"]` and person `working_days` or document
that they are intentionally unsupported; a real-store run of the gate on a
schedule.

## 7. The single thing most likely to be regretted now

**That rec 6 was declared closed while seven Python query sample emitters are
still shipped in `analysis/query_facts.py` and are the oracle for the seven
matching Rust builders.** It has the same shape as the previous regret: the
suite and the status doc say the query twin is gone, the tests pin the
remaining `EMITTERS` as expected, and any future caller that reaches
`query_facts.emit` outside a session gets a silent Python answer again for
seven of the ten metrics. The lab leak and the remaining artefact-brick paths
are more immediately harmful and should be fixed first; the unfinished query
retirement is the one that will be discovered late, by someone trusting the
architecture claim.

## Follow-up: the §6 residuals, closed

Closed on branch `pyo3-residuals` without altering the verification above.

1. **Lab leak.** `_compute_advice` returns a class-level sentence for a lab
   failure and logs the exception only with `MEGASPEED_DEBUG`;
   `_store_error` logs the engine reason only in debug; `_refusal` classifies
   the engine's own safe shapes (`not ported`, a panic message) instead of
   matching driver words. Probe: a lock-shaped `policy_lab.calibrate`
   exception answers 503 with no path/PID/user (failed before: the 503 carried
   the full driver text).
2. **Lazy-adapter locks.** `gaps`, `threads`, `open_threads`, `sizes` and
   `epic_actors` now classify `_is_locked` as `StoreLocked`. Probe: a separate
   process holds a read-write DuckDB lock after the handle is warm; `/api/ticket`,
   `/api/digest/reviews`, `/api/digest/worklog` and warm-delivery
   `/api/digest/hygiene` all answer the retryable lock 503 (failed before:
   generic `RuntimeError` 503).
3. **Artefact repair.** A corrupt file is repaired like a missing one (the
   extension's unreadable artefact refusal carries the artifact marker); an
   unwritable `.cache/advice` is a distinct non-retryable 503; a transient
   failure advertises the remaining cooldown in `retry_after_ms`/`Retry-After`
   and recovers after the TTL. Probe tests failed before (corrupt file 503
   forever, unwritable cache reported as a simulation failure, fixed 1000 ms
   wait for a 30 s cooldown) and pass after.
4. **Query twin retired.** The seven remaining emitters moved to
   `tests/support/query_reference.py`; `query_facts.EMITTERS` is deleted and
   outside-session `emit` raises `SampleRefused` for every registry metric.
   The catalog body is unchanged: the parity gate matches the checked-in
   baseline 122/122 twice across a restart.
5. **Identity + docs.** `build.rs` reruns on both source roots, manifests and
   lockfiles, and bakes `source_hash` (SHA-256 over the source paths/contents)
   into `build_info()`; `engine_status` compares it, catching deleted sources,
   `Cargo.lock` edits and old-mtime edits, while keeping the mtime check. A
   source-only rebuild now updates `built_at` (probe: touched `.rs`, rebuilt to
   a fresh path, `built_at` moved from `22:20:09Z` to `22:22:58Z`, hash
   matched, no stale-source problem). The hardcoded checkout `service_root`
   fallback is gone from `lib.rs` and `main.rs`, and the stale
   "Python rules answer `/api/insights`" paragraph in `docs/port-status.md`
   is replaced with the refusal contract.

Gates on this tree (bare worktree, no `data/`): suite **2,909 passed / 49
skipped / 922 subtests** (main baseline with data 2,916 / 26 / 840; bare
2,894 / 48 / 826), `scrape/tests` **126**, identifier guard **2**,
`cargo test --release` **52**, large fixture **9 passed / 17 subtests**,
parity gate **122 matched twice** and `tools/baselines/large_store.json`
byte-identical.
