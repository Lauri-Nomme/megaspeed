# Port review 2: what actually changed

A second pass over the seam, by the same reviewer, against `main` at `cce7eb7`
(`v0.61.0`), range `8e2b582..cce7eb7`. Every claim below was checked against the
code and by running something; none of it is taken from `docs/port-status.md`,
`STATE.md`, or the `**Done**` annotations that were appended to
`docs/port-review.md` after I wrote it. (That file is now part review, part
changelog — its "Done" notes are the authors' verdicts, not evidence, and two of
them are false as written; see §1.)

**What I ran** (this box, 2026-12-26):

```
pytest tests -o addopts= -q -n 8 --dist loadfile     -> 2869 passed, 26 skipped, 756 subtests, 47.0 s
cargo test --release                                 -> 51 passed
pytest tests/test_rust_large_fixture.py              -> 7 passed, 17 subtests, 1.27 s
pytest tests/test_version.py test_query_stats.py ... -> 68 passed
tools/parity_sweep.py --record / --baseline          -> 122 answers recorded, 122 matched after a restart
tools/parity_sweep.py --baseline (a different tenant calendar) -> 48 of 84 read cases differ
```

plus targeted probes for the identity check, the artefact lifecycle, the lock
paths and the query fallback (§1–§3 name the file and the probe for each).

---

## 1. Verdict table

### The nine recommendations of §6

| # | recommendation | verdict | evidence |
|---|---|---|---|
| 1 | build identity | **partial** | `build.rs` bakes SHA/dirty/time/DuckDB; `rust_compute.engine_status` (`server/rust_compute.py:195-244`) compares it with `.git/HEAD`; `ENGINE = check_engine()` at `:271`; `/api/meta.engine` (`server/app.py:691-720`); CI asserts the installed SHA (`.github/workflows/server.yml:107-123`). The live server reports `match: true`, `problems: []`. **But:** (a) an uncommitted `.rs` edit with no rebuild is invisible — I appended a line to `rust/msp-insights/src/delivery.rs` in a worktree and `engine_status()` still returned `problems: []`, `match: true`, because the check compares git HEAD, not the sources; (b) with no `.git` (a tarball, the airgapped layout) `repo_head` is `None` and the check reports nothing — measured: `engine_status('/tmp/opencode')` → `match: None, problems: []`; (c) the default is warn-only and `MEGASPEED_STRICT_ENGINE` appears nowhere in `deploy/` or `config/`, so production never fails closed. |
| 2 | ingest-lock surface | **partial** | The cold case is fixed: `StoreLocked` (`rust_compute.py:483-535`) → `_store_error` (`app.py:316-327`) → the retryable 503 with `retry_after_ms`. Measured: caches cleared, a writer holding the lock, `/api/blocking` → 503 with the right body in 7 ms. **But** the warm lazy-adapter path still returns the old generic shape: with a warm handle and a writer, `/api/digest/flow` and `/api/queues` answered `{"ok":false,"error":"store read failed","reason":"RuntimeError"}` in 6-16 ms, because `server/rust_tickets.py:58` (`__getattr__` → `_full_jira` → `_jira_columns`) calls `handle.jira_adapter()` directly, outside every `_refusal` wrapper. And `EngineUnavailable.detail` echoes the extension's text verbatim (`app.py:337-341`) while its comment claims the reason "names no store path or process"; I raised a lock-shaped `EngineUnavailable` and the body carried the store path, the PID and the user. |
| 3 | query determinism + CI version | **met** | `finalize` now measures the answer before the volatile fields (`server/query_layer.py:3902-3916`); the determinism test passed 3/3 with six busy loops running; the workflow has `fetch-depth: 0` and `fetch-tags: true`, and `test_version.py` passes. |
| 4 | the fallback decision | **partial** | The ten `if … is None:` block branches are gone and `tests/test_one_engine.py` pins 19 route/wrapper pairs to a 503. **But** three Python paths are still live: (a) `/api/query`'s sample emitters — patching `SAMPLE_SOURCE` to raise produced **200** with the Python emitter's answer (`analysis/query_facts.py:2301-2303`); (b) `done_keys` — patching `rust_compute.done_keys` to return `None` produced **200** with an identical hygiene body from `jira_analysis.done_keys` (`server/digest.py:2665`); (c) three of the query API's ten metrics (`rounds`, `first_review`, `story_count`) have no Rust implementation at all — the sweep labels the two it exercises `(fallback)` (`tools/parity_sweep.py:360,369`), and `story_count` is not in the sweep at all. |
| 5 | port or relocate the lab artefact | **not met** | It was relocated into the request, not ported. `_ensure_policy_lab` (`app.py:2467-2510`) still runs `analysis/simulation.py` through `_advice_payload` → `policy_lab.calibrate`, under one global lock. Measured cold `/api/insights` on a 3,000-PR store: **4,748 ms**, warm 115 ms; on the 720-PR fixture, 425 ms. The authors' own note says 10,591 → 9,911 ms on their store, i.e. the cold cost is still ~10 s. What changed is *where* the 10 s is paid, and that change introduced new failure modes (§3.1). |
| 6 | large-store parity fixture | **met** | `tests/support/large_store_fixture.py`: 720 PRs, four repos, 26 sprints, ~9.4k events, vacations/override/holiday, one seed. `test_rust_large_fixture.py` compares the court dump field by field and all **17/17** batched names (`BLOCKS` == `batch.rs::NAMES`, checked by set comparison), plus a repo scope and population counts; **1.27 s**; in CI as its own step. The oracle is the moved loader plus the shipped Python metric functions (`analysis.rules`, `analysis.jira`), which are independent of the Rust. This is a real gate. It stops at the blocks, though: the insights body is not part of it (§2). |
| 7 | dead surface | **met** | `story_rows`, `sprint_rows`, `metric` are gone from `msp_insights.Court`; `pyapi.rs` is 616 → 378 lines; the sweep is one server with `--record`/`--baseline`. |
| 8 | `_CONFIG` → argument | **met** | `Paths`/`DEFAULT_PATHS` (`rust_compute.py:45-69`); zero `_CONFIG` references outside `CALENDAR_CONFIG`/`MEGASPEED_CONFIG` false hits; the 15 `mock.patch.dict` sites are gone. Verified importable outside the app: a bare interpreter called `rust_compute.blocking_graph(...)` with an explicit `Paths` and no `server.app` import, and got a payload. |
| 9 | stop building the Python court for routes that don't walk it | **not met** | `store_inputs` still calls `rust_tickets.build` → `rust_court.build` for every analysis route. Measured on the 3,000-PR store: `open` 80.6 ms + `store_inputs` 72.2 ms to answer `blocking_graph` in 3.6 ms and `queues` in 4.9 ms. It was in "can wait", and it is untouched. |

### The `§5` risk rows that were annotated "Mitigated"

| row | verdict | evidence |
|---|---|---|
| stale `.so` | **partial** | Same as #1: correct in a git checkout, blind to uncommitted sources, inert without `.git`, warn-only in production. |
| Rust/Python divergence | **partial** | True for the block dispatch; false for the insights body (its parity test compares the engine with itself — §2), the query emitters and `done_keys` (#4). |
| ingest lock | **partial** | Same as #2. The journal *is* scrubbed now (only the exception type is printed; the text needs `MEGASPEED_DEBUG`), but the body is not, and the lazy-adapter path is unclassified. |
| `libduckdb` from another line | **met** | `duck::check_library_version` (`rust/msp-insights/src/duck.rs:414`) runs at every `open_read_only` (`:168`) and in `#[pymodule]` (`lib.rs:1629`), so a wrong library fails at import. Predicate + message unit-tested; the linked library asserted in `test_rust_failure_modes.py`. |
| Rust panic | **met** | `guard::catch` (`rust/msp-insights/src/guard.rs`) plus the PyO3 `guard` applied to **26 methods and `open`** (`lib.rs:357-1540`); the twelve remaining pymethods are getters that do no query work. `panic = "abort"` is gone from the library profile (`Cargo.toml:21-25`). Verified: `msp_insights._panic_guard('panic')` raises `RuntimeError`, an `Exception`, not `PanicException`. |

### Items from `§3` that were not on the recommendation list

* **Build portability — still broken.** `cargo test` without `MSP_DUCKDB_DIR`
  still panics with "no duckdb.h at …/msp-insights/target/release/build/…/duckdb"
  (`rust/msp-insights-py/build.rs:17-30`, unchanged default); `build.sh` still
  defaults `MSP_SERVICE_ROOT` to `/vokk/home/lauri/dev/megaspeed` (`:14`) and
  still probes `/tmp/opencode/perf73-rust/duckdb2` (`:18`).
* **`deploy/README.md` — still no build step.** It never mentions DuckDB 2.0 or
  `build.sh`, which are both hard prerequisites now (`grep -n build.sh
  deploy/README.md` → nothing).
* **Oracle independence — improved.** The large fixture's Python side is the
  shipped metric functions and the moved loader, not the test subject. It still
  shares `BallCourt`/`Interval` *representations* (`tests/support/court_fixture.py`),
  which is acceptable: the Rust computes its own numbers from the columns.

---

## 2. The strongest criticism, re-assessed

**What I wrote:** the correctness claim rested on a manual, unversioned sweep
while two live implementations could disagree.

**What is now true:** one live implementation for the block dispatch, and an
in-repo oracle for the court and the seventeen batched blocks that runs in CI in
1.3 s. That is a real, large improvement: the fixture found two genuine
divergences on its first run, which is the best evidence that it works.

**What is still false: the insights body has no cross-engine oracle left.**
`tests/test_rust_compute.py:277-283` defines `python_body()` as

```python
return app_module._insights_payload(inputs, con, "del", self.store, ...)
```

and since `bdddaca` `_insights_payload` is a one-line delegate to the engine
(`server/app.py:2611-2616` → `_rust_insights_ready` → `rust_compute.insights`).
So `test_extension_body_equals_the_python_body` compares the engine with itself.
I proved it rather than inferring it: with `rust_compute.insights` stubbed to
return `{"engine_was_here": True}`, `python_body()` returned
`{'engine_was_here': True}`. The test is named, documented and counted as the
body parity gate, and it is a tautology.

This is not a small omission. The body is 22 top-level keys, the ranked
suggestions, the at-stake attribution, the legend and 14 blocks that are *only*
reachable through it (the batch exposes 17 of 31). `tests/support/insights_reference.py`
(2,710 lines, the moved Python body) is exercised by twenty Python-side test
modules — so the reference is alive and usable; the parity test simply was not
rewired when the body became Rust-only. One line points `python_body` at
`insights_reference.insights(...)`, and it may well fail, which is the point.

**Is the claim now enforced?** Partly:

* enforced automatically: court reconstruction, 17 of 31 blocks, all four column
  queries (via the court dump), the route refusal shape for 19 pairs, the
  DuckDB line, the panic boundary, the build identity in CI;
* enforced manually: the whole surface, via `tools/parity_sweep.py
  --record/--baseline` (122 answers). I verified it is *sharp* — changing the
  tenant calendar flipped 48 of 84 read cases — and *restart-stable* — 122/122
  matched after a restart. But no baseline is checked in and CI does not run it,
  so it is a tool a person must remember;
* **not enforced at all:** the insights body (per above), the query API's two
  implementations, `done_keys`, and the payloads of the ticket/epic/delivery/
  queues/aging/sprints routes (still compared only on the 2-PR fixture).

**Residual paths for a silent divergence, ranked by how likely they are to be
taken:**

1. **A change to the Rust insights body** (`suggestions.rs`, `insights.rs`,
   `payload.rs`, the ordering of the keys). The suite goes green because its
   "Python body" is the engine; the only counter is the manual sweep.
2. **A change to the Python query emitters** (`analysis/query_facts.py`). They
   still answer `/api/query` when the extension refuses, and they answer three
   metrics always. The large fixture does not cover them; the sweep does, if
   someone runs it.
3. **An edit to the reference to make a test pass.** `insights_reference.py` and
   `court_fixture.py` are ordinary test-support modules with no provenance
   marker (no "generated from commit X", no separate keeper), so "the Rust is
   right, update the oracle" is a one-line edit that leaves a green suite.
4. **`done_keys`** — a refusal silently computes in Python.

The arrangement is better than "two live engines", but it is enforced unevenly,
and the single most important payload is on the wrong side of the line.

---

## 3. New risks, ranked

### 1. The policy-lab artefact can brick three routes, permanently (high)

The artefact now has two lives: the file on disk (what the engine reads) and the
in-process `_advice_cache` (what `_ensure_policy_lab` calls to build it). The
readiness check consults the file; the cache path never touches it. Two
reproductions, both on `cce7eb7`:

* **Delete the file while the process is warm.** `_advice_payload` returns the
  memoised report, `_ensure_policy_lab` then sees `artifact.exists() == False`
  and raises (`app.py:2499-2505`). Measured: first request 200 in 4,742 ms and
  one file written; `rm` the file; second request **503 in 16 ms**,
  `detail: "the policy lab could not build the artefact …"`, `retryable: true`.
  Every later request repeats that 503 because the cache is never invalidated.
  A `.cache` clean-up, a backup restore, or a failed write (`_write_advice_disk`
  swallows `OSError`) bricks `/api/insights`, `/api/digest/overview` and
  `/api/verdict` for that window until the process restarts.
* **One transient exception in the lab.** `_compute_advice` returns
  `(unavailable, cacheable=False)` and `_advice_payload` stores the report in
  `_advice_cache` *before* it looks at `cacheable` — so "uncacheable" means "not
  on disk", not "not in memory". Measured with `policy_lab.calibrate` raising:
  three requests, **one** calibrate call, three 503s; the failure is memoised
  for the process's lifetime and advertised as `retryable: true`.

The `retryable` flag is wrong in both cases: the client is told to retry, and
retrying can never help until a restart.

### 2. The cold cost is now serialised and recurring (medium-high)

`_advice_build_lock` is one process-wide `threading.Lock` with a 120 s wait.
Measured with four concurrent cold requests: one build, all four answered 200 in
5.46 s total — good, no thundering herd. But the lock is not keyed by tenant or
window, so one tenant's 5-10 s build stalls every other tenant's insights; and
the artefact key includes the store stamp, so **every ingest invalidates it**.
The first request after each ingest pays the full Python simulation, in-request,
inside a 120 s lock. On the reference store that is the ~10 s the authors
measured. Warm is 115 ms.

### 3. `EngineUnavailable.detail` publishes the driver's text (medium-high)

The journal is scrubbed; the response body is not. `_store_error` puts
`exc.reason` in `detail` (`app.py:337-341`) with the comment "it names no store
path or process". That is false whenever DuckDB authored the message. Measured:
an `EngineUnavailable` carrying a lock message produced

```
{"ok":false,"error":"the analysis engine refused this request",
 "reason":"EngineUnavailable",
 "detail":"… IO Error: Could not set lock on file \"/srv/…/tenant.duckdb\":
  Conflicting lock is held in /usr/bin/python3 (PID 4242) by user someone"}
```

so the path, the PID and the user reach any client that can read an error body
— the leak `app.py:300-302` explicitly documents as forbidden. Panic messages
now travel the same way.

### 4. A third refusal shape on the lazy adapter path (medium)

`server/rust_tickets.py` calls `handle.jira_adapter()`, `thread_rows()`,
`open_thread_rows()` and `pr_sizes()` directly. Nothing classifies those: a lock
or a panic there is a bare `RuntimeError` → `{"error":"store read failed",
"reason":"RuntimeError"}`, not the `StoreLocked` 503 and not `EngineUnavailable`.
Measured with a warm server and a writer (§1 row 2). So "a refusal is a stated
503" holds for the 19 mocked pairs in `test_one_engine.py`, not for the adapter.

### 5. `catch_unwind` turns a bug into a 503 (medium)

Intended, and better than a `PanicException` escaping. But: the panic text is
returned in `detail`; the status is the same 503 as a transient refusal; and a
*deterministic* panic on one store means that route answers 503 forever with no
distinct signal. Alerting on 5xx cannot tell "the store is being written" from
"the engine has a bug on this data" from "a stale artefact". The stderr line
(`thread '<unnamed>' panicked at …`) is the only way to tell, and it is not in
the payload or in `/api/meta`.

### 6. The artefact filename is still two encoders (medium)

Unchanged by these commits: `payload.rs:86-118` reproduces the SHA-256 of a
Python-formatted key (`py_datetime`, `[mtime, size]`) against
`app.py:2388-2397`. If it drifts, the engine sees "no artefact", the route
builds one at the Python path, the engine still cannot find it, and the request
503s — a loud failure now, at least, rather than the silent 40× regression my
first review predicted. But it is still two independent implementations of one
filename, with no shared schema and no version inside the file.

### 7. The identity check is inert exactly where it matters most (medium)

Measured blind spots in §1 row 1. In a checkout the live deployment is covered
(`/api/meta` → `match: true` on the real server). A tarball or an airgapped copy
has no `.git`, and the check reports nothing; `MEGASPEED_STRICT_ENGINE` is not in
`deploy/megaspeed.service` or the env template, so even a checkout only warns.

### 8. `tests/support` is importable by the service (low)

Nothing in `server/` or `analysis/` imports `tests.support` today, and nothing
would stop it: there is no guard test, no packaging boundary. If it happens, the
service would carry the 4,832-line oracle at run time and the "shipped package
does not contain the reference" claim — which is real today — would quietly stop
being true.

### 9. One 10 s request can be retried into a lock queue (low)

`ADVICE_BUILD_WAIT_S = 120` and the 429-style protections elsewhere do not apply
to `/api/insights`; a client that retries a timed-out cold request queues on the
same lock, and the 120 s wait means the queue is deep before anyone sees a 503.

---

## 4. What I would do next, by impact ÷ effort

**Before the next feature**

1. **Rewire `test_rust_compute.python_body` to `insights_reference.insights`.**
   One line. *Why:* it restores the only oracle for the payload that matters
   most; right now that test is green because it compares the engine with
   itself, and the "the oracle moved into the repository" claim is true for 17
   blocks and false for the body.
2. **Make the artefact's readiness and its cache agree.** Persist the memoised
   report when the file is missing; do not memoise the `cacheable=False` report;
   and stop advertising `retryable: true` for a build that cannot succeed.
   *Why:* it removes the two permanent-503 bricks, and both are ~10 lines.
3. **Scrub `EngineUnavailable.detail`.** Send a class-level sentence and keep the
   driver text in the log (behind `MEGASPEED_DEBUG`), exactly as the journal now
   does. *Why:* today an error body publishes the store path, PID and user, which
   the module's own docstring forbids.
4. **Route `rust_tickets`' four direct calls through the wrapper's classifier**,
   or give the lazy adapter its own `StoreLocked`/`EngineUnavailable` mapping.
   *Why:* it is the difference between "a refusal is always a stated 503" being
   true and being true for the routes someone remembered to test.

**Soon after**

5. **Make the identity check a source check.** Stamp a hash or the newest mtime
   of `rust/*/src` into the module and compare it, and turn on
   `MEGASPEED_STRICT_ENGINE=1` in the unit. *Why:* the current check catches
   "HEAD moved", not "someone edited Rust and did not rebuild", which is the
   mistake it exists to catch.
6. **Retire the query API's Python twin.** Port `rounds`/`first_review`/
   `story_count`, delete the `EMITTERS` fallback for the seven ported metrics,
   and let a refusal be a 503 like everywhere else. *Why:* it is now the largest
   remaining dual implementation, and it is silent.
7. **Delete the `done_keys` → Python fallback.** *Why:* one line, and it is the
   last silent block fallback.
8. **Extend the large fixture to the insights body and one page payload** (ticket
   or delivery) on the 720-PR store. *Why:* the fixture is fast enough (1.3 s) to
   carry the body; the 2-PR fixture cannot exercise percentiles or multi-repo
   effects.
9. **Check in a sweep baseline and run it in CI.** *Why:* the tool is sharp and
   restart-stable; it is wasted as a thing a person must remember.
10. **Fix the build story** (`build.rs` default path, `build.sh`'s `/tmp` probe
    and hardcoded root, the missing build step in `deploy/README.md`). *Why:* a
    second machine still cannot build this from the docs.

Rec 9 (stop building the Python court for routes that do not read it) is now a
pure performance item: 80.6 ms open + 72.2 ms court build to answer 3.6 ms.
Worth doing, nowhere near the top.

---

## 5. The single thing most likely to be regretted now

**That the repository's most important parity test passes by comparing the engine
with itself, and the green suite now hides it.**

The project's central achievement is that a 30k-line Rust rewrite was *proven*
equal to the Python it replaced. The move to one engine kept the proof for the
court and the batched blocks — genuinely, in CI, in 1.3 s — and lost it for the
insights body, by leaving one helper pointing at a function that stopped being
Python. Nothing about that failure is loud: the test has the right name, the
right docstring, the right place, and it is green. The in-repo oracle that would
catch it is 2,710 lines of code that nothing connects to the engine any more.

That is worse than a missing test, because a missing test invites a new one; a
test that looks like the gate and is not will be trusted for as long as the
suite is green — including through the next change to the suggestions, the
ranking or the payload order, which is exactly the part of the system a
reviewer cannot check by eye. The artefact's 10 s cold start and its two
permanent-503 paths will be found in a day. This one will be found by a user
noticing that a number changed.

---

## 6. Follow-up: the dev-case identity and the build story (`9c3b639`)

Added after the review above; the review text is unchanged. This section is the
authors' response, with the evidence, not an annotation on the claims.

| review item | what changed | how it was checked |
|---|---|---|
| §1 row 1(a), §4 item 5 — "an uncommitted `.rs` edit with no rebuild is invisible" | `rust_compute.engine_status` now also compares the newest mtime under `rust/` with the module's `built_at`. The walk is `*.rs` + `Cargo.toml` only, skips `target/`, uses `os.scandir`/`stat` (no subprocess), allows 2 s of clock/fs slack, and is cached for the process — one pass at import. `/api/meta.engine` gained `source_newest` and `source_newest_at`; a newer source is a `problems` entry exactly like a stale SHA, so `MEGASPEED_STRICT_ENGINE=1` refuses. With no `rust/` (installed package, tarball) the check is silent. | Touching `rust/msp-insights/src/delivery.rs` to a future mtime made `/api/meta` answer `match: true` with `problems: ["the Rust source changed after the engine was built (rust/msp-insights/src/delivery.rs newer than built_at …)"]`; a fresh `MEGASPEED_STRICT_ENGINE=1 python -c 'from server import app'` exited 1 with the same sentence. Restoring the mtime cleared it. `tests/test_engine_identity.py` pins the problem, the strict refusal, the 2 s tolerance, the clean case, the `target/` skip and the one-walk cache; a root without `rust/` yields `problems: []`. |
| §1 row 1(c), §7 — "the default is warn-only and `MEGASPEED_STRICT_ENGINE` appears nowhere in `deploy/`" | `deploy/megaspeed.service` sets `Environment=MEGASPEED_STRICT_ENGINE=1`, and the env template in `deploy/README.md` repeats it (so a manual run is closed too). The README now documents the `/api/meta` gate (`match` + `problems`) as the deployment check. | `grep -n MEGASPEED_STRICT_ENGINE deploy/*` shows the unit and the template; the "Build" and "Update" sections both end at the `curl`/`problems: []` gate. |
| §3 "Build portability — still broken" | The two `build.rs` files now `include!` one `rust/duckdb_dir.rs`, which resolves `MSP_DUCKDB_DIR` or `<repo>/duckdb` — one documented location, not two `OUT_DIR`-relative guesses. `rust/msp-insights/tools/fetch-duckdb.sh` defaults to `<repo>/duckdb` (gitignored), `build.sh` derives its repo root from its own path instead of the hardcoded checkout and drops the `/tmp` probe, and CI fetches to the default and runs `cargo test` with no `MSP_DUCKDB_DIR`. | From the checkout: `env -u MSP_DUCKDB_DIR cargo test --release --manifest-path rust/msp-insights/Cargo.toml` → 51 passed; `env -u MSP_DUCKDB_DIR ./rust/msp-insights-py/build.sh` → installed and `ldd` resolves `<repo>/duckdb/libduckdb.so`. |
| §3 "`deploy/README.md` — still no build step" | The README has a "Build the analysis engine (required)" section (the fetch script, `./build.sh`, the `/api/meta` gate) and the Update section rebuilds before restarting, because the unit runs the working tree. | The commands are the ones run for this review; `grep -n 'build.sh\|/api/meta' deploy/README.md` finds both. |

Suite note: this tree is **2,880 passed / 26 skipped / 756 subtests**; the one
failure (`test_verdict`'s exploit-rung lab note) reproduces on pristine `main`
at `9357589` (**2,873 / 26 / 756**, the same failure), so it predates this unit
and is not caused by the identity or build changes.

Not touched here: the airgapped no-`.git` blind spot (§1 row 1(b)) still reports
nothing when the module itself was built without git; the artefact's two
permanent-503 paths, the lazy-adapter refusal shape, `EngineUnavailable.detail`
and the query/`done_keys` dual paths are other units' items.

---

## 7. Follow-up: the body oracle and the two Python refusals (`3e1e068`)

Added after the review above; the review text is unchanged. (The first
follow-up, §6, is another unit; its last paragraph names the query/`done_keys`
dual paths as other units' items.)

| review item | what changed | how it was checked |
|---|---|---|
| §2, §5 — "the insights-body parity test compares the engine with itself" | `tests/test_rust_compute.py::python_body` no longer calls `app._insights_payload`. It builds the moved reference (`tests/support/insights_reference.insights`) from `tests/support/reference.build` — the Python loader's court, ticket layer, threads and PR sizes — plus the reference's own window (`_repo_scope` → `window_for` → `_days`), its own `analysis.aging.rule_thresholds`, and the four keys the route appends (`tenant`, `calendar_id`, `repo`, `legend`). The only inputs the Python side does not compute are the lab's: `policy_lab` is the **persisted artefact file** for that request key (literally the file the extension reads) and `implied` is that report's `implied_yield`. It is the lab's output, not the engine's body. | It fails on a deliberately wrong body: wrapping `rust_compute.insights` to add 1 h to `metrics.cycle_time.median_hours` fails all **4/4** configurations (`median_hours reference=16.0 engine=17.0`). A new test stubs the engine to `{"engine_was_here": True}` and asserts the Python body still carries its 22 keys and 27 metric blocks — the stub never appears, so the oracle cannot silently become a delegate again. Body diff **0** at four configs (28/1882 × team/person) and a repo scope, on the fixture and on both shipped stores (`del.duckdb`, `del-combined.duckdb`). |
| §1 row 4(a), §2 — "`/api/query` answers 200 from the Python emitters when the sample hook refuses" | The session is the authority now: `query_facts.IN_SESSION` is set by `rust_compute.query_session`, and inside it a refusal, a `None` batch, or a batch that does not carry the metric raises `SampleRefused`, which `_store_error` renders as the same 503 `EngineUnavailable` body (no `blocks`/`metrics`/`rows`/`kpis`). `query_samples` raises instead of returning `None` inside a session (it still answers `None` outside one, which is what keeps the emitters unit-testable). A reference document's own metric joins the session's batch, so the new refusal cannot fire on the route's own omission. | `tests/test_one_engine.py::QueryRefusalTests` (5 tests): the source patched to refuse, to answer `None`, and to answer a batch without the metric each give 503 with `reason: EngineUnavailable`, while a patched `EMITTERS` entry proves no emitter ran; a wrapper test drives a refusing handle through a real session. On the old code the same probes answered **200** (the hook's `None`) or 500 after entering the emitter (`reason: "AssertionError"`). |
| §1 row 4(c) — "three of ten metrics have no Rust implementation" | `rounds`, `first_review` and `story_count` are declared `query_facts.PYTHON_ONLY`, with the reason (the story-sample and review-round surfaces, whose pinned pairs, histograms, cohorts and absence dimensions the extension does not serve), and a test pins the tuple to the registry complement so a ported metric cannot stay listed. They are **not cross-engine** and the catalog's `computes` names the Python function that answers each. Porting them is still the reviewer's rec 6; this commit stops them being able to *masquerade* as engine answers. | `test_one_engine.EngineSourceDeclarationTests`; the sweep still exercises the two `(fallback)` documents and they still answer (113 recorded / 114 matched), so the API contract is unchanged for them. |
| §1 row 4(b) — "`done_keys` answers 200 from `jira_analysis.done_keys`" | `rust_compute.done_keys` raises `EngineUnavailable` instead of returning `None`, and `digest.hygiene` raises when it is given `None` instead of recomputing the keys in Python. | `HygieneDoneKeysTests` (3): a refusing wrapper is a 503, a `None` from the wrapper is a 503, and a request with `analysis.jira.done_keys` patched to raise still answers 200. On the old code the `None` probe answered **200** with the full digest (`kpis`, `rows`, `answer`). |
| Not on the list — found by the rewired oracle on the first run | Two engine divergences on the **shipped** stores, both fixed here. (1) At days=1882 the flow-efficiency rule priced **0 h** while the Python side priced 831.6 h: `flow_efficiency_emit` moves the per-PR rows into the push pipeline, so the block the suggestions read has no `prs` array and the rule summed an empty list. `blocks::flow_excess` now sums the fold in the block's own row order. (2) On a PR-only store `carry_over`/`jira_conformance` stated their local "no … event in this window" reason where the Python layer reports the store's own "no Jira data in this store" note; both now consult `data.note` like `analysis.jira._note`. | Body diff **0** on `del-combined.duckdb` and `del.duckdb`, four configs + a repo scope each (before the fix: 168 and 115 leaf differences at 1882). Two new tests in `test_rust_compute.py` (a PR-only store, and a wait-heavy store that fires the rule) fail without the Rust change — `impact_hours 12.0` vs `0.0` — and pass with it; one Rust unit test pins `flow_excess` to the block's rows. |

Suite note: this tree is **2,873 passed / 47 skipped / 764 subtests** with the
Jira lab down; pristine `main` (`39da9e1`) in the same environment is **2,860 /
47 / 756**. The 13 new tests and 8 new subtests are the ones above; the 21-skip
difference from the reviewer's own count is the lab. `cargo test --release` is
52 (+1), scrape 126, the sweep 113 recorded / 114 matched after a restart, and
`--court-dump` identical (955 intervals on `del-combined.duckdb`).

---

## 8. Follow-up: the fixture reaches the body, and the sweep has a baseline (`a59de9b`)

Added after the review above; the review text is unchanged. (The earlier
follow-ups are §6, the identity and build story, and §7, the body oracle and
the two Python refusals.)

| review item | what changed | how it was checked |
|---|---|---|
| §1 row 6 — "It stops at the blocks, though: the insights body is not part of it." | `tests/test_rust_large_fixture.py` compares the **22-key insights body** on the same 720-PR generated store, with the discipline of the rewired `test_rust_compute.python_body`: the moved reference (`tests/support/insights_reference.insights`) over the Python loaders (`reference.ReferenceInputs`), the reference's own window, default caps and self-calibrated aging thresholds. The one input the reference cannot compute is the lab's report; it is built **once** in `setUpClass` with `_ensure_policy_lab` and both engines read that same file. The same class now also compares **one ticket page**: `analysis/tickets.ticket` over the Python loaders versus the extension's `_store_inputs`, with the route's two added keys; the key is the first story by key that has a PR row. | The module is **9 tests / 17 subtests in 2.76 s** (was 7/17 in 1.47 s); the lab adds **1.28 s** once and writes a **3.1 kB** artefact, so it stays a build rather than a checked-in fixture. The body is 22 keys and 27 metric blocks on both sides; a stub of `rust_compute.insights` is not what the Python side reads, and the populated ticket page asserts its `prs` half. |
| §1 row 7 and §5b — the sweep is one server with `--record`/`--baseline`; without a baseline it was "a tool a person remembers" | `tools/parity_sweep.py` records each answer as its **canonical SHA-256** (parsed body, clock and a query answer's run fields removed, sorted-key JSON), so the checked-in `tools/baselines/large_store.json` is **20,042 B for 121 answers** instead of 12 MB of bodies and carries no timestamp, port or store path. `--record-bodies` still keeps the bodies for leaf-level diagnosis; `_compare` handles either entry. `tools/parity_gate.sh` builds the deterministic large store, starts the server on it and runs the baseline **twice across a restart**; `--record` records twice and refuses to write the file unless the two recordings are byte-identical. CI runs `bash tools/parity_gate.sh` after the large-fixture step. | The gate: **121 matched, 0 failed** (83 read cases + 24 catalog projections + 14 query documents) on both passes, ~9.7 s including two server starts; a single corrupted digest fails the run with `FAIL` and exit 1. Re-recording twice produced byte-identical files. One real instability was found and fixed in the sweep before check-in: `/api/digest/what-next` ages the store against `datetime.now()`, so `snapshot_age_h`, `fresh` and the "store snapshot is N h old" caveat move with the hour; they are dropped as clock (the brief's own ranking is snapshot-based and stays compared), pinned by a unit test. The matrix also had one duplicate label (`/api/delivery days=1882 direction=waits` was yielded twice), so its printed "84 cases" was 83 distinct answers; the duplicate is gone. |

Suite note: this tree is **2,880 passed / 47 skipped / 764 subtests** with the
Jira lab down (main at v0.62.0: 2,894 / 26 / 764); `cargo test --release` is 52,
scrape 126, and `--court-dump` is identical on the large store (5,538 lines) and
`del-combined.duckdb` (957 lines).

---

## 9. Follow-up: the last three query metrics (`d612bd2`)

Added after §8; the review text is unchanged. This closes rec 6 ("retire the
query API's Python twin") and §1 row 4(c): the three metrics with no extension
source are ported, and the `PYTHON_ONLY` declaration and the `EMITTERS`
fallback for them are gone.

| review item | what changed | how it was checked |
|---|---|---|
| Rec 6, §1 row 4(c) — "port `rounds`/`first_review`/`story_count`, delete the `EMITTERS` fallback" | `rust/msp-insights/src/query_samples.rs` gains `emit_first_review` (opened → first human review, priced on the reviewer's calendar, right-censored at close or the snapshot), `emit_rounds` (closed PRs only; `load::review_round_events`, the definition `rules.rework_loops` uses) and `emit_story_count` (`jira::cohort` + `sprint::done_at`). `analysis/query_facts.py` loses the three emitters, `PYTHON_ONLY` and their `EMITTERS` entries: inside a session `SampleRefused` is the only answer to a refusal, and outside one an `emit` of the three raises instead of computing a second answer. The retired emitters move to `tests/support/query_reference.py` — the moved-reference pattern of §7 — together with a block encoder, so a whole document can be executed on the reference's samples or the extension's. `query_registry.METRICS[...]["computes"]` names `msp_insights.query_samples.emit_*` for the three; `query_registry.PAGE_COMPUTES` keeps `rules.time_to_first_review`/`rules.rework_loops`/`jira.cohort` in the `page_equal` note, so the note still names the page. | Samples equal on the fixture and both `data/` stores at 28/1882 — `del.duckdb`: rounds 33/124, first_review 39/131, story_count unavailable (no Jira layer); `del-combined.duckdb`: 29/123, 35/131 and 16/100 — with an empty window and a no-Jira fixture too. The whole envelope is equal with the reference's samples vs the extension's at 28/1882, team and person (one document layer, two sample engines), and the sample-only fast path equals the bundle path for the three at both levels. `/api/query`: **24/24** bodies equal to the pre-change server (2 stores × 3 metrics × 2 windows × team/person) and a refusing source answers 503 `EngineUnavailable` for each of the three. The sweep's two `(fallback)` labels are gone (123 recorded / 123 matched after a restart, now including a `story_count` document); `--court-dump` identical (957 lines); body diff 0 at four configs. |
| The one surface that stays Python | The pinned pairs (`rounds_cycle`, `size_wait`) and the `pr_size_lines`/`pr_size_commits` histograms are not emitters: they read `rules.pr_size_distribution`'s own edges/counts and the PR-size capture (`load_pr_sizes`), which the sample batch does not carry, and that function is the equality source. They still run in `server/query_layer.py` over the same samples (`query_facts.emit_pair`, `query_facts.pr_size_histogram`), and their documented numbers are unchanged. | `test_query_stats` (r/slope/exclusions/coverage/histogram) passes unchanged; the sweep's `corr`/`histogram` documents are not in its matrix (they never were), and the three ported metric documents are. |

---

## 10. Follow-up: the Python court is lazy (`this unit`)

Added after §9; the review text is unchanged. This is rec 9 / §1 row 9 —
"stop building the Python court for routes that do not walk it" — done as the
laziness the unit's own measurement pointed to, not as an optional path.

**What the measurement found first.** The reviewer's headline example
(`/api/blocking`: 80.6 ms + 72.2 ms court for a 3.6 ms graph) was measured on
the 3,000-PR store; re-run on the reference store (2,758 PRs) the court is
376 ms of a 729 ms cold request. But the premise "these routes read only the
extension" holds for three of the 29 `_store_inputs` routes, not the five in
the recommendation: `/api/queues`, `/api/trend` and `/api/forecast` compute
their Python views from `court.prs`/`court.intervals` (and the ticket layer),
and the page routes (`/api/ticket`, `/api/epic`, `/api/sprints`, the sprint
page) walk the whole graph. Only `/api/delivery`, `/api/insights` and a
windowed `/api/blocking` read nothing from the graph — and `/api/insights`
reads the court only when it must build the policy-lab artefact, which is
persisted per store/window; `/api/aging` reads it only for `thresholds=fixed`
or a repo scope. The rest still build it, and the
report says which read forces it.

**What is lazy now.** `StoreInputs.court` is a build-on-first-read proxy like
`jira`:

* the cheap half — snapshot, calendar shim, sentinel and bot sets, forge
  facts, event count, and the members derived from those (`calendar_id`,
  `hours_mode`, `assumption`, `calendar_warning()`, `business_hours()`,
  `role_of()`) — is `rust_court.shell`, the in-memory handle getters;
* the first graph read (`prs`, `intervals`, `repos`, `open_prs`, …) builds the
  real `BallCourt` once under the inputs' lock, from that same shell, and every
  later read returns that cached object (`_LazyCourt.resolve()` is
  `_full_court()`);
* `build(handle)` in `store_inputs` now does no graph work: it records the
  window `(floor, snapshot)` and the handle. The per-store cache
  (`rust_compute._store_inputs`) still holds one `StoreInputs`, so the object a
  route reads is the object the previous request built.

`ballcourt.window_from_events`, `rules.window_for` and `aging.window_for` read
the first-observation floor only when the window is all-time: with an explicit
`days` the floor was already discarded (`window_bounds` returns
`snapshot - days`), so the reads and the Jira story scan behind them were work
with no reader. That is the change that lets `/api/blocking?days=…` and
`/api/aging?days=…` stay on the cheap half; no route body changed.

**The shell is one implementation.** `rust_court.build` starts from
`shell(handle)` and fills `prs`/`intervals`/`events` into it, so the cheap
values a lazy reader sees are the ones the built court carries — pinned field
by field in `tests/test_lazy_court.py`. The lock classification (`StoreLocked`
→ retryable 503) moved into both lazy builders, so a lazy `jira`/court/shell
build inside a route body still answers the retryable shape rather than the
generic "store read failed".

| review item | what changed | how it was checked |
|---|---|---|
| Rec 9, §1 row 9 — "routes that read only the extension still build the whole Python court first" | `server/rust_tickets.py`: `_LazyCourt`, `_full_court`, a cached shell, `_CHEAP_COURT`, and every internal court read (`_full_jira`, `gaps`, `benchmarks`) uses the graph; `server/rust_court.py`: `shell(handle)` + `build(..., base=shell)`; `server/app.py`: `_repo_scope` resolves a court proxy before `dataclasses.replace`; `analysis/ballcourt.py`, `analysis/rules.py`, `analysis/aging.py`: the floor read only for an all-time window | Cold (fresh process, median of 5), reference store 2,758 PRs / 34.7k intervals: `/api/blocking?days=28` **729.3 → 378.0 ms**, `/api/aging?days=28` **927.6 → 576.3**, `/api/delivery?days=28` **896.8 → 522.4**, `/api/insights?days=28` **1011.6 → 657.3**; the `_store_inputs` half 724 → 346 ms (the handle only) and the court build 376 → 0. On the 720-PR generated store: 143.6 → 90.9, 201.3 → 155.8, 199.3 → 128.6, 258.4 → 173.5. Warm totals unchanged (delivery 15.8 → 15.7 ms, insights 125.0 → 124.6). Still building, unchanged: all-time `/api/blocking` 740.2 → 745.9 (`court.intervals` for the floor), `/api/queues` 1042.1 → 1041.9 and `/api/trend` 1233.1 → 1232.7 and `/api/forecast` 1323.1 → 1317.5 (`court.prs`/`intervals` for their Python views); the graph build itself is ~28 ms cheaper because the shell is built once instead of twice |
| "prove the answers are identical" | no route body changed; the gate, the body oracle and the court dump are the proof | `bash tools/parity_gate.sh`: **122 matched, 0 failed**, twice across a restart; `tests/test_rust_compute.py` (four configurations + repo scope) and `tests/test_rust_large_fixture.py` (court dump, 17 blocks, 22-key body, ticket page) pass; `--court-dump` identical on the reference store (34,723 lines) and the large store (5,538); suite **2,894 passed / 48 skipped / 826 subtests** (main `a3318db` in the same environment: 2,908 / 26 / 821, the 22 extra skips the Jira lab); scrape 126; `cargo test --release` 52; 8 new tests (`tests/test_lazy_court.py`) |

Suite note: this tree is **2,894 / 48 / 826** with the Jira lab down. The new
tests are `tests/test_lazy_court.py` (8 tests, 19 subtests): a patched builder
proves `/api/delivery`, `/api/blocking?days=…` and `/api/aging?days=…` never
call it and answer byte-identically, an all-time `/api/blocking` does call it
once, two requests share one build and `inputs.court.resolve()` is that
`BallCourt` (and the per-store cache returns the same `StoreInputs`), the shell
equals the built court's cheap members field for field, the window helpers read
no floor at an explicit `days` and do at all-time, and both lazy paths classify
a lock as the retryable 503 with no driver text in the body.
