# Port review: the Rust/Python seam

A fresh-eyes review of the analysis-engine port as it stands, written by someone
who did not build it.

**Reviewed:** `main` at `2a5a13d` (`v0.59.0-1-g2a5a13d`), the range
`v0.57.1..2a5a13d` (152 commits). The in-flight branch `pyo3-vocab` has **no
commits of its own**: its `HEAD` is `2a5a13d` and all of its work is an
uncommitted working tree (22 modified files plus the new `analysis/vocabulary.py`
and `tests/support/vocabulary.py`). Everything below cites the committed tree
unless it says otherwise.

Numbers in §4 are mine, measured on this box on 2026-12-26, against a synthetic
store of 3,000 PRs / 2,400 stories / 27k events (the fixture generator in
`tests/support/store_fixture.py`), and against the repo's tiny 2-PR fixture where
noted. They are **not** the reference store used in `docs/port-status.md`; that
store is not in the repo, and §5 argues that this is itself a defect.

---

## 1. What was actually built

Three things, in this order.

**The engine** — `rust/msp-insights`, 33.1k lines of Rust (30.6k library, 1.6k
PyO3 crate, 0.9k CLI binary; 45 unit tests). It re-implements court
reconstruction (`load.rs`, 1,093 lines: the interval state machine, phase/ball
assignment, holder pricing, calendars), 31 metric blocks, the whole
`/api/insights` body with its 22 top-level keys and ranked suggestions, the
query sample emitters, stability, queues, delivery, aging, the sprint
lens/portfolio, blocking, and seven column queries over the court
(`pyapi.rs`). It links DuckDB 2.0 through a **hand-transcribed C API**
(`duck.rs`, 364 lines) rather than a crate, because the crate bundles a DuckDB
that refuses this store's storage version.

**The extension** — `rust/msp-insights-py`, a `cdylib` exposing `open(store,
tenant, calendar, data_dir, service_root) -> Court` and 41 attributes/methods on
that handle. Opening loads one court; queries compute from it under
`py.detach` (GIL released) and return either Python dicts of parallel column
lists (`pr_rows`, `interval_rows`, `event_rows`, `holder_rows`, `story_rows`,
`sprint_rows`, `jira_adapter`, `thread_rows`, `open_thread_rows`, `pr_sizes`) or
whole JSON payloads (`insights`, `metrics`, `stability`, `queues`, `delivery`,
`aging`, `sprints`, `sprint_portfolio`, `blocking_graph`, `query_samples`).

**The seam** — `server/rust_compute.py` (a handle cache keyed on
`(store, tenant, calendar, data dir, service root, three file stamps)` plus one
warm-up `StoreInputs` per store version), `server/rust_court.py` (re-materialises
a real `ballcourt.BallCourt` from the columns), `server/rust_tickets.py`
(`StoreInputs`, a lazy `JiraData` proxy over `jira_adapter`, threads, sizes,
benchmarks), `server/rust_jira.py` (re-materialises `jira.JiraData` and its
`Story` objects). `server/app.py` raises at import if `msp_insights` is missing
(`app.py:208-213`).

**The deletion** — `e2cfc0d`/`70b635d` removed the DuckDB loaders
(`ballcourt.load`, `_timeline`, `_derive`, `_state_after`, `jira.load`), the
`_analysis_bundle` cache and the `MEGASPEED_RUST_INSIGHTS` flag: 1,305 deleted
lines across six files. The loaders now live in `tests/support/court_fixture.py`
(1,107 lines incl. docs) as the Python reference.

**CI** — `.github/workflows/server.yml`, added by the final commit, builds
DuckDB 2.0 from a release tarball, builds the extension with `build.sh`, runs
`cargo test`, then the Python suite.

### What the documents claim, and what the code does

| claim | source | verdict |
|---|---|---|
| "There is no Python path and no `MEGASPEED_RUST_INSIGHTS` flag" | `docs/port-status.md:24` | **False.** Ten `if … is None:` dispatch sites in `server/app.py` run the Python implementation of a ported block, plus `_insights_payload`'s whole compute body and `digest.py`'s `_batched`/`_stability`. The flag is gone from `app.py` but `tools/parity_sweep.py:471` still sets it on both servers. |
| "the Python fallback is gone" | `STATE.md:76`, task brief | **False at block level.** True only for the *loader*: a ported block that refuses silently runs its Python twin on the adapter-built court. |
| "a refusal is a 503" | `docs/port-status.md:24`, `test_rust_routes.py:228` | **Half true.** A refusal inside `store_inputs` is a 503. A refusal inside `blocking_graph`/`queues`/`delivery`/`aging`/`sprints`/`stability`/`metrics`/`insights` is a **silent** switch to Python. |
| "the parity sweep [is] the surface gate" | `docs/port-status.md:15` | **No longer meaningful.** Both sweep servers run the same engine; the flag it passes is ignored. The doc admits this in a parenthetical ("now a determinism gate") while still counting the sweep's 128 cases as parity evidence. |
| suite "2,837 passed / 26 skipped" | `docs/port-status.md:11` | **Exact count reproduced, but the suite is load-flaky.** I measured `2,837 passed, 26 skipped, 720 subtests passed in 46.9s`. Under CPU load it fails `test_query_stats.py::…deterministic` (2 of 3 runs); the new CI job on `main` (`run 51915160311`) failed with that test **and** `test_version.py`. See §5. |
| "90 routes/read cases matched", "31 × 28/1882 block diffs 0" | `docs/port-status.md:§3` | Not verifiable from the repo: the store those numbers came from is untracked, and the tests that ship run on a 2-PR fixture. |

The `pyo3-vocab` branch is a Python-internal tidy: it moves closed-vocabulary
constants into `analysis/vocabulary.py`, and moves loader-only status constants
into `tests/support/vocabulary.py` so the shipped package no longer owns them.
Both are good. Neither touches Rust, so the cross-language copies of the same
words (§2) are untouched.

---

## 2. Design assessment

**The boundary is in the right place.** A loaded court plus derived blocks in
Rust; routing, view prose, paging and the query DSL in Python; coarse whole-payload
calls for hot routes and column queries for views that genuinely need the object
graph. That split is coherent, and the "one call, one substrate" discipline
(`metrics()` sharing one build across 17 blocks) is real engineering, not
transliteration.

**The implementation keeps a second engine alive, and that is the design
failure.** Ten route handlers are written as `payload = rust_compute.X(...)` /
`if payload is None: payload = analysis.Y(...)` (`app.py:1236, 1561, 1636, 1643,
2057, 2097, 2347, 3063, 3093, 3196`), `_insights_payload` keeps the whole Python
body as one more (`app.py:2540-2585`), and `digest.py` has two more
(`_batched`, `_stability`). So the repo ships every ported block **twice**, both
copies live, both reachable in production, selected by whether an exception was
raised. That is not "two half-architectures" — one side is complete — it is one
architecture with an unowned shadow copy, and the shadow copy is where behaviour
will drift first, because no test compares them any more (§5).

The *reason* the shadow copy survives is visible in the adapter's own docstring:

> "At the reference store's 1882-day window that is the same objects
> `ballcourt.load` builds (~35k intervals, ~45k events), so the adapter costs
> about what the Python court costs; it buys the migration direction, not time."
> — `server/rust_court.py:19-21`

The seam transports the **old object model**: Python still builds `BallCourt`,
`Interval`, `PRState`, `JiraData` and 45k event dicts, one Python object per row.
That keeps `analysis/` unmodified — a genuine virtue for the migration — but it
also means the court never stops being a Python thing, so any view that needs it
is still a Python view, and the block fallbacks still have something to run on.
The port moved the computation and kept the data model; the data model is what
decides whether the second engine can die.

**Duplicated truth is pervasive, and the duplication is cross-language, so no
compiler or type checker sees it.** A representative inventory:

* *Product strings and definitions.* `SENTINEL_WAIT_DEFINITION` in
  `analysis/` and in both `rust/msp-insights/src/sentinels.rs:26` and
  `queues.rs:30`; `LEGEND_BASIS` in `legend.rs:10` and `ballcourt.LEGEND_BASIS`;
  `REVIEW_QUEUE`/`READY_TO_MERGE` in `delivery.rs:31-32` and `ballcourt.py`;
  the benchmark basis sentences in `delivery.rs:28-29`, `queues.rs:27` and
  `ballcourt.py`. These are user-visible payload text: a copy edit in one place
  makes two routes disagree about the same number.
* *400-message text.* `blocking.rs:56`/`queues.rs:589`
  `"level must be 'queue' or 'person'"` vs `app.py:1957`; `stability.rs:359` vs
  `app.py:3371`. Today they match, because they were copied. Nothing enforces it,
  and the 400 body is part of the documented contract.
* *The advice cache key.* `payload.rs:86-118` re-derives, in Rust, the SHA-256 of
  a **hand-formatted Python repr**: `["v1", tenant, store, [mtime, size],
  ["cal", [mtime,size], "tenant_cal", [mtime,size]], "2022-01-01 00:00:00",
  "…", repo]`, including a `py_datetime` helper that emulates `str(datetime)`.
  The writer is `app.py:2388-2397` (`json.dumps([ADVICE_DISK_VERSION, *key])`).
  Two encoders, one filename, no shared schema, no version inside the file.
* *The query sample list.* `analysis/query_facts.py:2192` `RUST_SAMPLES` must
  match the metrics `query_samples.rs` can build; nothing checks the sets.
* *Column schemas.* There are three columnar shapes for stories in one extension:
  `story_rows` (`lib.rs:472-522`), `jira_adapter` (`lib.rs:723`), and
  `rust_jira.build` consumes only the second. Their column names are string keys
  in Python (`columns["story_event_owner"]`) and string literals in Rust
  (`dict.set_item("story_event_owner", …)`). A rename is a runtime `KeyError`
  that `rust_compute` turns into a fallback or a 503, and only at the moment the
  field is read — and only on a code path some test happens to reach. (I hit
  exactly this by feeding `story_rows()` to `rust_jira.build`: `KeyError:
  'story_event_owner'`. Nothing in the suite notices because nothing mixes them.)

**Dead surface kept alive by tests.** `story_rows()` and `sprint_rows()` have no
production caller — `grep` over `server/` and `analysis/` finds none, and
`test_rust_data.py` is their only consumer — and the single-block `metric(name)`
has **no caller at all**, not even a test. Together that is ~156 lines of
`pyapi.rs` plus their bindings, advertised in `docs/port-status.md`'s API list as
the seam, and maintained against the fixture forever. That is a compatibility
shim with no compatibility target.

**Leaky abstraction, confirmed.** `rust_compute._CONFIG` is process-global
mutable state read by `store_inputs` and `query_samples`, set once by
`app.configure(...)` at import, and mutated by **15 `mock.patch.dict` sites
across 13 test files** (25 references to the wrapper's private state). Every other wrapper takes `calendar`/`data_dir`/
`service_root` as arguments with `or _CONFIG[...]` fallbacks, so the same value
arrives two ways depending on the call. The extension additionally reads the
process environment (`MSP_CALENDAR`, `MSP_SERVICE_ROOT`,
`MEGASPEED_SENTINEL_AFTER_PEERS`) and — worse — falls back to
`env!("CARGO_MANIFEST_DIR")` for the calendar path (`lib.rs:66-70`) and a
hard-coded `/vokk/home/lauri/dev/megaspeed` for the service root
(`lib.rs:114-117`). Both are compiled into the `.so`; `strings` on the installed
artifact shows them. So a build made in CI resolves the default calendar to the
CI workspace path, silently, at run time.

**Position.** The split is worth keeping and is better than the alternative
(everything in Python, or everything behind an HTTP service). But the current
shape is not "Rust owns analysis, Python owns views": it is "Rust owns analysis
*when it succeeds*". The claim of a single engine is not yet true, and the
mechanism that could make it true — a parity gate that never runs — is not in the
repo.

---

## 3. Maintainability, ranked by when it bites

| # | item | trigger | severity |
|---|---|---|---|
| 1 | **A stale `.so` is undetectable.** The module exposes `open` and `Court` and a `__doc__` string — no `__version__`, no build stamp, no source hash (`lib.rs:1597-1602`). `build.sh` installs into `platlib` with no marker file and no comparison against the tree. `/api/meta` reports git identity only. | Edit any `.rs`, forget `build.sh`, restart. The service runs yesterday's engine, answers 200, and no surface says so. | **High.** The most likely silent-wrong-answer failure in the whole system, and the cheapest to prevent. |
| 2 | **Two implementations, no gate.** Ten route-level fallback branches, the Python `insights` body, two in `digest.py`. The only cross-engine checks are the `test_rust_*` modules, all of which run on one 2-PR/5-story fixture. | The next feature or bug fix touches one engine. The other keeps the old behaviour and is selected by any refusal. | **High.** Divergence is certain, and it appears as "the same route answers differently on a bad day". |
| 3 | **The parity oracle is not independent.** `tests/support/court_fixture.py` imports `BallCourt`, `Interval`, `PRState`, `Calendar`, `JiraData`, `Story`, `_sprint_id`, `load_bots` and `_has_column` from the shipped modules (`court_fixture.py:22-44`), and re-defines `_has_column` locally at `:961` while also importing it — a dead duplicate import. A bug in a shared helper (bots, interval hours, story windows) is invisible to every parity assertion. | Someone "fixes" `Interval.hours` or `load_bots` in `analysis/`. Both sides agree, both are wrong. | **High** for the properties the oracle is used to prove. |
| 4 | **The surface sweep is a tautology.** `tools/parity_sweep.py` starts two servers differing only in `MEGASPEED_RUST_INSIGHTS` (`:471`), a variable `server/app.py` never reads. It cannot see a Python/Rust difference and never could now. | Someone cites "sweep: all matched" as evidence for a port change. | **Medium-High.** Wasted CI time is minor; treating the output as parity evidence is not. |
| 5 | **Build portability is a recipe, not a build.** `build.sh` defaults `MSP_SERVICE_ROOT=/vokk/home/lauri/dev/megaspeed` (`:14`) and probes `/tmp/opencode/perf73-rust/duckdb2` (`:18`) as a DuckDB location; `build.rs` defaults to `rust/msp-insights/duckdb` while `build.sh` probes `rust/duckdb`, so plain `cargo test` fails out of the box (verified) with a panic naming a path that does not exist. The installed `.so` carries `RUNPATH=/vokk/home/lauri/.local/lib/duckdb2` and the build machine's source paths. `fetch-duckdb.sh` downloads a tarball and extracts it with **no checksum**. | A second machine, a fresh clone, or a deploy where `/tmp` is cleaned (the unit sets `PrivateTmp=yes`). | **Medium.** Loud when it fails, which is the good kind — except the rpath, which fails only if the user directory moves. |
| 6 | **`deploy/README.md` still describes the old install.** It says venv + unit + env file. It never mentions fetching DuckDB 2.0 or building the extension, both of which are now hard prerequisites, and the unit ships no `LD_LIBRARY_PATH` (the rpath is the only reason it works). | Anyone rebuilding the service from the docs. | **Medium**, and it is a one-paragraph fix. |
| 7 | **`_CONFIG` module state.** 15 test sites patch it; `query_samples` reads it instead of taking arguments; importing `rust_compute` outside `server.app` leaves it `None` and every call silently refuses. | Any new call site, any test that imports the wrapper first. | **Fixed** (`pyo3-harden`, `6811973`): the dict is a frozen `rust_compute.Paths` argument with one `DEFAULT_PATHS`; `server.app.engine_paths()` reads its globals at call time, so the 15 `mock.patch.dict` sites are gone, `DEFAULT_PATHS` makes an import outside the app work, and `query_session` carries the paths for the sample hook. |
| 8 | **The advice artefact coupling may break silently in the good direction.** If the two encoders of the filename drift, Rust simply finds no file and refuses — which looks exactly like "no artefact yet" and degrades to Python forever, at 40× the cost, with only a log line. | A key tuple gains an element, or `py_datetime` formatting changes for a leap second / negative timestamp. | **Medium.** No data corruption, but an invisible permanent 40× regression on the flagship route. |
| 9 | **Dead column API** (`story_rows`, `sprint_rows`, `metric`). | They rot against the fixture, or someone wires one and finds its schema differs from `jira_adapter`. | **Fixed** (`pyo3-harden`, `6811973`): deleted with their column builders (`pyapi.rs`, ~170 lines) and their one test; `prove_data.py`/`spike.py` were trimmed onto the live surface. `jira_adapter` remains the only story shape. |
| 10 | **The 1,107-line fixture is the only detailed model of the loader.** It is now the definitive Python semantics, and it is test-support code that nothing type-checks against the Rust. | New behaviour must be implemented in Rust *and* added to the fixture to be testable. | **Low** (inherent), but it is why #2 will be expensive to undo. |

One maintainability point deserves its own sentence: `rust_court.py:310` builds
`commits=[0] * prs["commits"][index]` because "only the length is read". That is
a lie told in a comment, encoded in a data structure, and it will be believed by
the next reader who needs a commit count *and* a commit hash.

---

## 4. Performance

Measured, 3,000 PRs / 2,400 stories / 27k events, one process, medians of 2-3:

| operation | time |
|---|---:|
| `msp_insights.open` (court load, Rust, GIL released) | 42-53 ms |
| `rust_court.build` (Python object graph from columns) | 44-50 ms |
| `jira_adapter(with_events=True)` | 51 ms |
| `rust_jira.build` (Python `JiraData`) | 31 ms |
| `delivery(page=False)` | 4.9 ms |
| `blocking_graph` | 0.6 ms |
| `queues` | 1.4 ms |
| `pr_rows` / `interval_rows` / `event_rows` / `holder_rows` | 0.3-1.5 ms |

Route level, through the ASGI app, cold (caches and handles dropped) then warm:

| route | cold | warm |
|---|---:|---:|
| `/api/blocking` | 203 ms | **5 ms** |
| `/api/queues` | 318 ms | 12 ms |
| `/api/delivery` | 256 ms | 15 ms |
| `/api/digest/flow` | 431 ms | 67 ms |
| `/api/insights` | **5,554 ms** | **132 ms** |

**Where the time goes, honestly.** Warm analysis routes are fast for the right
reasons: one court in memory, GIL released, one coarse call. `/api/blocking` at
5 ms warm is 0.6 ms of graph and ~4 ms of Python view and payload assembly. But
the *adapter* is 90-99% of that route's cold cost: 50 ms of `rust_court.build`
plus 50 ms of open, to hand the route a `calendar_id` and a repo list. On the
reference store the equivalent is ~675 ms of ~745 ms (their numbers: open 345 +
build 330, `docs/port-status.md`). That is the shape the port left behind: every
route pays for a full court, because the seam's currency is the object graph.

**The seam does add copies.** Each column query materialises a Python list per
column, then the adapter builds one object per row from them; on the reference
store that is 19 columns × 34.7k intervals ≈ 660k boxed Python values crossing
as lists, then ~35k `Interval` objects and ~45k event dicts, with both
representations live during the build. Peak RSS on my store: 62 MB baseline →
115 MB after `open` → 152 MB after the Python `JiraData`. The Rust side also
keeps its own `payload::Inputs` (jira, threads, sizes) for the same store version,
so the Jira layer exists twice per live store.

**Concurrency is fine.** 8 threads × 7 `blocking_graph` calls took the same wall
time as 60 serial calls (17 ms for both), i.e. real parallelism, not a GIL-bound
queue. Handles use per-field `Mutex`es and `py.detach`, and the duplicate-open on
a cold miss is documented and benign.

**The next real bottleneck is not the warm path; it is the cold path and its
invalidation.** Two distinct problems:

1. **Cold start is no better than the loader it replaced, by construction.**
   `open` (Rust load) plus `rust_court.build` (Python rebuild) recomputes the
   same graph twice, in two languages: ~675 ms against the old loader's ~695 ms
   on the reference store, i.e. parity, not a win. The adapter is not a cache of
   the Rust court — it is a *translation* of it into Python objects, paid per
   process, per store version, per tenant.
   At `MAX_HANDLES = 4` with a wholesale `clear()` on overflow
   (`rust_compute.py:125-127, 285-287`), a box serving five tenants thrashes:
   every switch costs a full reload. Worth fixing, but the honest fix is the one
   the port avoided — make the routes read payloads and stop building the court
   for routes that only need it as a prop.
2. **`/api/insights` is Rust only after Python has computed it.** The extension
   refuses when the policy-lab artefact is missing (`payload.rs:352-363`), and
   the artefact key includes the **store mtime** (`payload.rs:105`). So after
   every ingest, the first `/api/insights` (and `digest/overview`, `verdict`)
   runs the full Python body *and* a Monte Carlo simulation — 5.5 s measured —
   then writes the artefact that lets Rust answer in 132 ms. The "4.5× faster Rust
   body" applies between the first request after an ingest and the next ingest.
   That is a real win for a UI that polls, and a poor one for a service whose
   data arrives by ingest.

Both are worth fixing eventually; neither is worth fixing before §3 #1 and #2,
because both are made much harder by having two engines.

---

## 5. Risk register

| risk | likelihood | blast radius | mitigation |
|---|---|---|---|
| Stale `.so` served (edit without rebuild) | **High** over months | Wrong numbers on every analysis route; no signal | **Mitigated** (`pyo3-identity`, `b590ff0`): the build stamps SHA + dirty + time into the module, import compares it with `.git/HEAD`, `/api/meta` reports it, and `MEGASPEED_STRICT_ENGINE=1` fails closed. Default warns loudly so a hotfix build still runs. |
| Rust/Python divergence after a change to one engine | **High** | One route silently answers the old way | **Mitigated** (`pyo3-one-engine`, `bdddaca`): the block fallbacks are deleted, a refusal is a 503, and the one cross-engine oracle left is the tests' `court_fixture` reference plus the one-server baseline sweep. |
| Ingest writes the store while the server runs | **Certain**, every ingest | **All analysis routes 503 with a non-retryable-looking body.** Verified: the read-only open fails (`Could not set lock on file …`) and every route answers `{"ok":false,"error":"store read failed","reason":"StoreUnavailable"}` with no `retryable`/`retry_after_ms`, unlike the old `StoreBusy` 503. The DuckDB message is logged in full, **including the store path, PID and username** — the exact leak `app.py`'s own docstring forbids. | Classify lock errors in `rust_compute` into a retryable 503 with the `StoreBusy` body, and scrub the DuckDB text before logging. Half a day. |
| Missing/corrupt `.so`, or `libduckdb.so` moved | Medium | Service refuses to import: loud, correct | Already correct; the message names the build command. Add the DuckDB path to it. |
| `libduckdb.so` present but a *different* version | Low-Medium | **Silent memory corruption**, not an error: `duck.rs` passes a hand-transcribed `duckdb_result` **by value** to `duckdb_fetch_chunk` and trusts every struct layout. `duckdb_library_version()` exists but is only called by the CLI (`main.rs:182`); `open` never checks it. | **Mitigated** (`pyo3-harden`, `6811973`): `duck::check_library_version()` refuses any library outside the `2.0` line at module import and at every `Duckdb::open_read_only`, with the corruption stated in the message. The predicate and the refusal message are unit-tested (`duck.rs`) without a second library; the linked one is asserted in `tests/test_rust_failure_modes.py`. |
| Rust panic in a query | Low | `PanicException` is a `BaseException`, so `except Exception` in every wrapper does **not** catch it: no fallback, no 503 body, an unhandled ASGI error. No `catch_unwind` exists in the crate, and the library crate's `Cargo.toml` sets `panic = "abort"` — inert while the PyO3 crate is the build root, but a process-killing trap the day anyone builds the library as the root (or a workspace member with that profile). | **Mitigated** (`pyo3-harden`, `6811973`): every entry point (26 methods, `open`) runs its body through `guard`, which turns a panic into the `PyRuntimeError` a refusal uses; `panic = "abort"` is gone from the library profile. `guard::catch` is unit-tested (`cargo test`), the PyO3 shape is proved end to end by `msp_insights._panic_guard` and by the wrapper's `EngineUnavailable` (`tests/test_rust_failure_modes.py`). |
| Store written by a newer DuckDB | Low | Open fails; the error text is DuckDB's, including the path | Same scrub as the lock case. |
| Memory: court + Python graph, × tenants, × processes | Medium | 62→152 MB per store version at 3k PRs; ~2× that at the reference store's interval density; single uvicorn worker means one process, but `MAX_HANDLES=4` multiplies it | Add the tenant count to the cache key budget, or evict LRU instead of `clear()`. |
| Deployment drift (a machine that cannot rebuild) | Medium | Cannot ship a fix | Check in a reproducible build (checksum the DuckDB tarball, pin the toolchain, install via a `pip install .`-style path) and put the build in `deploy/README.md`. |

Two notes on the "clear error" question the brief asks:

* An extension **refusal during a block call** becomes a *silent engine swap*,
  not an error. Only `store_inputs` refusals reach the client.
* An extension **failure to open** becomes a 503 whose `reason` is the Python
  class name `StoreUnavailable` — useless to a client and unrelated to the actual
  cause (a lock, a missing file, or a bad DuckDB version all look identical).

### The tests: what they prove, and what they do not

* **The skip guards are unreachable.** All 11 `test_rust_*.py` modules carry
  `@unittest.skipUnless(EXTENSION, …)` *and* `from server import app`, and
  `app` raises at import without the extension. On a machine without the `.so`
  the modules fail at collection, never skip. The guard is a leftover from the
  flag era and only disguises the fact that the suite's precondition is now a
  build artefact.
* **Parity runs on 2 PRs and 5 stories.** `tests/support/store_fixture.py` builds
  two merged PRs, one sprint, one story per key. Every block-level assertion for
  33k lines of engine — percentiles, sprint boundaries, carry-over, multi-repo
  scoping, window edges — is made on that. The numbers in `docs/port-status.md`
  come from a larger store that is not in the repo, so they are not a regression
  test and nobody can re-run them. **Fixed** (`pyo3-harden`, `6811973`): the 720-PR
  generated store is in the repo as code and compared in CI (§6.6).
* **The oracle shares the code under test** (`court_fixture.py:22-44`, §3 #3),
  and re-defines `_has_column` locally while importing it.
* **The headline test asserts a call, not an answer.**
  `test_rust_compute.py:…test_the_route_always_takes_the_extension` counts
  invocations of `rust_compute.insights` — but the first request per window
  *refuses* (no artefact) and the comment above it says so: "the first request
  computes and persists the policy-lab artefact the extension reads; the second
  reuses it". The test passes while the extension answered half the requests with
  `None`. Its sibling compares bodies only in the order Python-then-Rust, so it
  is order-dependent by construction.
* **There is no contract test for the column names.** The Python side indexes
  `columns["…"]` with string literals; the Rust side writes `dict.set_item("…")`.
  Renaming a column is caught only if a test happens to read that field on that
  path. A single test that asserts each query's column-name set would close it in
  an afternoon.
* **Nothing tests the failure modes that matter.** No test for a locked store
  (the 503 shape, the log text), none for a mismatched `libduckdb`, none for a
  panic, none for a stale `.so`, and the only "refusal" test patches
  `store_inputs` to return `None` (`test_rust_routes.py:228`) rather than making
  the extension fail. **Partly fixed** (`pyo3-harden`, `6811973`): a panic and the DuckDB
  library line have tests now (`tests/test_rust_failure_modes.py`), the stale
  `.so` has the identity check (`b590ff0`); the locked store and a real
  extension refusal still do not.
* **The suite is load-flaky, and CI is red.** I reproduced the documented
  `2,837 passed, 26 skipped, 720 subtests passed` exactly — in 46.9 s on an idle
  box. But the `bytes` field counts itself and `server_ms`
  (`query_layer.py:3902-3913`), so two identical POSTs differ by one byte
  whenever the elapsed time crosses a digit boundary. Running the same suite
  while the box was busy failed
  `test_query_stats.py::test_corr_and_reference_are_deterministic` in 2 of 3
  runs. The new CI job on `main` (`run 51915160311`) failed with exactly that,
  plus `test_version.py` (a shallow checkout has no tag for `git describe`). A
  release commit whose only automated gate is red on arrival is the worst state
  for a system whose correctness argument rests on that gate.

---

## 6. Recommendations, by impact ÷ effort

**Before the next feature**

1. **Give the extension a build identity and check it at import.** One `__version__`
   (git SHA + `-dirty`) baked by `build.rs`, one assertion in `server/app.py`
   ordering it against `server/version.py`, one field in `/api/meta`. *Why:* it
   converts the highest-likelihood silent failure into a startup error, and makes
   "which engine is live" answerable without `strings`.

   **Done** — `pyo3-identity`, commit `b590ff0`. `build.rs` bakes the crate
   version, the engine crate's version, `git rev-parse --short=8 HEAD` with a
   `-dirty` suffix, the build timestamp and the linked DuckDB; the module
   exposes `__version__` (`0.1.0+<sha>[.dirty]`) and `build_info()`, and `git`
   runs only at build time (`unknown` when there is no `.git`; verified by
   building a copy outside the repository). `server/rust_compute.py` compares
   the SHA with `.git/HEAD` — file reads, no subprocess, no comparison without
   a repository — at import; a mismatch, a dirty build or a module without an
   identity logs one warning, `MEGASPEED_STRICT_ENGINE=1` refuses to start, and
   `/api/meta` carries `engine: {...}` beside the app's own identity. CI asserts
   the installed module reports the checkout's SHA (`.github/workflows/server.yml`).
2. **Fix the ingest-lock surface.** Map the DuckDB lock error to the existing
   retryable `StoreBusy` 503 and scrub path/PID/user from the logged text.
   *Why:* it is a certain, daily failure that currently looks like a broken store
   and leaks identifiers into logs.
3. **Stop the query determinism bug and make CI's version step work.** Fix or
   drop the `bytes` self-count (`query_layer.py:3902-3913` counts the body
   including `server_ms` and itself, so two identical requests differ by a byte
   as soon as the clock crosses a digit — a query-API bug that makes the suite
   fail under load); add `fetch-depth: 0` (or `--tags`) so `test_version.py` can
   see a tag. *Why:* the two failures that make the only automated gate red are
   both one-line fixes, and a gate that goes red for noise teaches everyone to
   ignore it.
4. **Decide the fallback question in the repo, not in the docs.** Either delete
   the ten Python block fallbacks and let a refusal be a loud 503, or keep them
   and add a real cross-engine test. *Why:* today the documentation, the code and
   the test suite each describe a different system, and the next person will
   believe the documentation.

   **Done** — `pyo3-one-engine`, commit `bdddaca`. The fallbacks are deleted:
   every analysis wrapper raises `EngineUnavailable`, `_store_error` maps it to
   a 503 with the extension's reason (retryable only for the artefact), and the
   policy-lab artefact is built by `_ensure_policy_lab` (once, under one lock,
   bounded) and then read back — the extension stays the only body. The digest
   keeps `path=None` as the documented reference mode the cross-engine tests
   use; routes always pass a store. The sweep lost its second server and the
   dead flag: it is a one-server `--record`/`--baseline` gate now. Measured:
   the pre-change server's 128 recorded answers all matched; cold insights
   after an ingest 10,591 → 9,911 ms (warm 247/245).

**Can wait (but do them)**

5. **Port or relocate the policy-lab artefact.** Have the extension (or the
   ingest run) produce it, so `/api/insights` is Rust on a cold store rather than
   Python-then-Rust. *Why:* removes the 5.5 s cold request and the two-encoder
   cache key in one move; it is also the prerequisite for #4 on the headline route.
6. **Add one large-store parity fixture to CI.** A deterministic generator
   (500-1,000 PRs, multi-repo, sprints, vacations, verifications) checked in as
   code, with `court_fixture` on one side and the extension on the other. *Why:*
   today 33k lines of Rust are validated on 2 PRs; the numbers everyone quotes
   come from a store nobody can re-run.

   **Done** — `pyo3-harden`, commit `6811973`. `tests/support/large_store_fixture.py` (code, one
   seed, no clock) writes **720 PRs** across four repositories over a year, with
   400 stories, 26 sprints (carry-over included), 9.4k events, review threads
   with closed labels, CI builds, pushes that lose approvals, pure rebases,
   sentinel verifications, declined and still-open PRs, PR sizes and a tenant
   calendar with vacations, an override and a one-off holiday.
   `tests/test_rust_large_fixture.py` compares the **court dump** (every PR and
   all 5.5k intervals, field by field) and **all 17 batched blocks** between
   `court_fixture` and the extension, plus one repo-scoped slice; ~1.5 s,
   in CI as its own step (and inside the suite). It found two real divergences
   on its first run: a `case when … then 1 else 0 end` (INTEGER) result read as
   an i64 in `sources.rs` (a garbage `dismissal_setting_unknown`), and a
   repo-scoped `rust_court.build` quoting the whole store's event count where
   `scope_to_repo` reports the slice's.
7. **Delete `story_rows`, `sprint_rows`, `metric`, and the sweep's second
   server.** *Why:* dead surface plus a misleading tool; the sweep is worth
   keeping only as a determinism check against one server.

   **Done** — the sweep's second server went in `pyo3-one-engine` (`bdddaca`);
   the three column queries went in `pyo3-harden` (`6811973`, ~170 lines of `pyapi.rs` and
   their bindings, plus the one test that read them). `pr_rows(all_prs)`,
   `metrics()`, `jira_adapter` and the rest of the surface are unchanged, and
   `prove_data.py`/`spike.py` now prove the live surface instead.
8. **Replace `_CONFIG` with an argument.** *Why:* it is the only reason tests
   reach into the wrapper's internals 25 times, and it makes importing the wrapper
   outside `server.app` silently refuse.

   **Done** — `pyo3-harden`, commit `6811973`. `rust_compute.Paths(calendar, data_dir,
   service_root)` is a frozen dataclass with one `DEFAULT_PATHS` (the repo's own
   layout), every wrapper takes `paths=None`, `server.app.engine_paths()` builds
   the service's `Paths` from its globals at call time (so an env override and a
   patched `CALENDAR_CONFIG`/`TENANTS_DIR` both reach the engine), and
   `server/digest.py` threads the same argument through its four batched
   readers. `configure()` and the mutable dict are gone, the 15
   `mock.patch.dict(_CONFIG, …)` sites are deleted rather than rewritten, and
   `query_session` carries the paths for the argument-less sample hook.
9. **Stop building the Python court for routes that do not walk it** (blocking,
   queues, delivery, aging, metrics). Read `calendar_info()`/`repos` from the
   handle instead. *Why:* it is 90% of those routes' cold cost; it is also the
   first step of the only change that could eventually retire the object model.

---

## 7. The strongest single criticism

**The architecture's correctness claim rests on a manual, unversioned sweep and
is not enforced by anything in the repository — while the code keeps two live
implementations that can disagree.**

The port's real achievement is semantic duplication that has been *proven* equal,
block by block, on a real store. But the proof lives in a document
(`docs/port-status.md` §3), the store it was measured on is not in the repo, the
tool that compared two engines now compares one engine with itself, the tests that
remain compare against a 2-PR fixture whose oracle imports the code under test,
and the production code is still written as "Rust, or else Python". So the state
of the world is: two engines, no comparator, and a runtime switch that is
invisible to every client and every metric. The moment someone touches one side,
the repository has no way to tell whether the two answers still agree — and the
route that quietly returns the Python answer will look exactly like the route that
returns the Rust one.

That is the thing to regret: not PyO3, not the columnar seam, not even the
`5,554 ms` cold insights. It is that all of the verification effort was spent
*proving* parity and none was spent *keeping* it, while the design made keeping it
unnecessary only in a world where the second implementation was deleted. The repo
deleted the loader and kept the engine, and then described the result as one
engine.
