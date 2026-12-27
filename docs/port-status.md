# Port status: Rust, Python, and who consumes what

The living map of the Python → Rust migration. Every unit that changes what is
ported or who consumes it updates this file, so `git log docs/port-status.md`
is the progress record.

State: **v0.59.1 + one engine**. The extension is the only analysis engine:
the reconstruction is gone from the package (the loaders live in
`tests/support/court_fixture.py`), the vocabulary is out, and there is no
per-call Python fallback — a refusal is a 503, and the one input the extension
cannot compute (the policy-lab artefact) is built by the route and then read
back. The sweep is a one-server baseline gate (`--record`/`--baseline`). The extension is the only analysis engine (a hard
dependency: the service refuses to import without it); `ballcourt.load` and
`jira.load` live in `tests/support/court_fixture.py` as the Python reference.
The closed vocabularies now live in `analysis/vocabulary.py` (the product's
words) and `tests/support/vocabulary.py` (the participant statuses only the
reference reads), so `ballcourt.py`/`jira.py` hold their classes and their
metric helpers. The court and Jira layer `StoreInputs` hands a route are
**lazy**: the cheap half of the court (snapshot, calendar, sentinel/bot sets,
forge facts, event count) comes from `rust_court.shell`, the object graph is
built on the first `prs`/`intervals`/… read, and the Jira layer on the first
field read — so `/api/delivery` and a windowed `/api/blocking`/`/api/aging`
never build the court at all, and `/api/insights` does not while the policy-lab
artefact for its window exists (it reads the court only to build a missing
one). The Rust engine + PyO3 seam is **32,167 lines in 45 files** (27,308 code;
was 33,370 in 42 at v0.65.0) after the arch-review LOC roadmap (§6, `arch-loc`).
Python suite
**2,910 passed / 49 skipped / 922 subtests** in this bare worktree (49 skips:
the Jira lab's evidence store is absent here plus the dirty-tree engine
identity test), scrape **126**,
`cargo test --release` **58**, parity
sweep **83 read cases + 24 catalog projections + 15 query documents (122
answers), matched twice across a restart against the checked-in
`tools/baselines/large_store.json`** (the cross-engine parity is the
`test_rust_*` tests against the fixture reference). The large fixture now
compares the court dump, the 17 batched blocks, the 22-key insights body and a
ticket page on the same generated store.

## 1. At a glance

| | |
|---|---:|
| routes in `server/app.py` | **45** |
| routes served by Rust | **3** (`/api/insights`, `/api/digest/overview`, `/api/verdict`) |
| routes with Rust analysis reads | **30** — every analysis route takes its court/Jira/threads/sizes from the extension's columns, and the analysis itself too: there is no Python block path. The inputs are **lazy per part**: `court` builds its object graph on the first `prs`/`intervals`/… read and answers the cheap fields from `rust_court.shell`, `jira` builds on its first field read, so in the gate's matrix `/api/delivery` and `/api/blocking` never build the court, `/api/insights` does not while its lab artefact exists (it reads the court only to build a missing one), and `/api/aging` takes its thresholds from the extension for every mode/repo scope, and `/api/queues` no longer builds the Jira adapter for its legend. A refusal raises `EngineUnavailable` and the route answers 503 with the extension's reason (`retryable` only when a retry can help); a lock raises `StoreLocked` (retryable 503), including from the lazy builds |
| ported metric blocks + top-level keys | **31** |
| extension queries | **25** (adds the batched `metrics` with `mode`, `stability`, `queues` with the folded `legend`, `delivery`, `aging`, `sprint_portfolio`, `sprints`, `sprint_outcomes`, `pr_size_distribution`, `blocking_graph`, `query_samples`, `jira_adapter`/`thread_rows`/`open_thread_rows` and `pr_sizes`) |
| Python deleted | **1,259 lines**: `ballcourt.load`/`_timeline`/state machine (836), `jira.load` (175), `rules.load_jira` (5), the bundle and its fallbacks (233), the flag (38). The loaders live in `tests/support/court_fixture.py` (1,016 lines) as the reference. The 29 constants the two modules owned (124 lines) moved out to `analysis/vocabulary.py` (144 lines, comments included), and 4 symbols nothing referenced were deleted (`PHASE_ORDER`, `STALLED_BASIS`, `REVIEW_ACTIONS`, `sprint_id`) |
| engine build identity | **baked and checked, sources included**: crate version + git SHA (+`dirty`) + build time + DuckDB, compared with `.git/HEAD` **and with the newest mtime under `rust/`** at import (`.git` file reads and an `os.scandir`/`stat` walk of `*.rs`/`Cargo.toml`, `target/` skipped, cached once per process, 2 s tolerance — no subprocess), reported as `/api/meta.engine` (`source_newest`, `source_newest_at`), warning by default and a refusal under `MEGASPEED_STRICT_ENGINE=1` (port-review §6.1, port-review-2 §1); the unit sets the strict flag |
| per-call Python fallbacks | **0** — the nine `rust_compute` analysis wrappers raise instead of returning `None`, `done_keys` raises instead of returning `None` (the hygiene digest refuses rather than recomputing it), and inside a query session the sample hook raises instead of answering `None` (the route answers 503, never a Python emitter). `rules.insights`/`jira.sprints`/`aging.payload`/`queue_series`/`blocking_graph`/`delivery_list`/`stability.payload` have no production caller left (`_sprint_portfolio` and the digest reference mode stay for the tests' oracle) |
| Python deletable today | **0** (the vocabulary is out; the classes and the helpers the views call remain, §5c) |

## 2. Consumers — route → Python code → where its data comes from

"Court object" means the in-memory graph (`ballcourt`/`jira`/`calendar`); "Rust"
means the PyO3 extension. A route is *served by Rust* only if its data comes
from the extension for the whole request.

| route(s) | Python code | data today | served by Rust? |
|---|---|---|---|
| `/api/insights` | `_insights_payload` | Rust `insights()`; the handle already holds the court, so the route opens no per-request DuckDB connection | **yes** |
| `/api/digest/overview` | `server/digest.py` (`overview`) | Rust `insights()` + views; the verdict and the rules read the **adapter** court/`JiraData` (the advice cross-check hands the lab that court, not a second build) | partial |
| `/api/verdict` | `analysis/verdict.py` | Rust `insights()` + Python view | **yes** |
| `/api/digest/{flow,reviews,worklog,hygiene}` | `server/digest.py` | Rust `metrics()` for the metric blocks, Rust `stability()` for flow's strip, Rust `delivery()` for hygiene's lists and `done_keys()` for its done keys; the court, threads and sizes come from the **adapters**, and the Jira layer is the **light** one (stories + their fields, no events) for reviews/worklog/hygiene — full only for flow (and the all-time window); the bundle is only the flag-off/refusal fallback | partial |
| `/api/digest/people` | `server/digest.py` | Rust `queues()`, `delivery()` and `aging()`; adapter court/`JiraData`; Python view | partial |
| `/api/digest/person/{pseudonym}` | `server/digest.py` | Rust `delivery()` for the rows/charges; adapter court/`JiraData`; Python view | partial |
| `/api/digest/what-next` | `server/what_next.py` | adapter court/`JiraData`; the brief's own ranking in Python | partial |
| `/api/digest/sprints` | `server/digest.py` (`sprints`) | Rust `sprint_portfolio()` for the bands, scope, cycle columns and delivered split; adapter court/`JiraData`; Python view | partial |
| `/api/digest/sprint/{id}` | `server/digest.py` (`sprint`) | `_sprint_payload` on the **adapter** court/`JiraData`/benchmarks + Rust `sprints()` for the lens; the detail view stays Python | partial |
| `/api/digest/{ticket,epic}` | `server/digest.py` | the ticket/epic payloads (adapters, see the row below) + Python view | partial |
| `/api/digest/epics` | `server/digest.py` | the adapter court, its window and its `JiraData`; the payloads stay Python | partial |
| `/api/sprints` | `server/digest.py` (view) | Rust `sprints()` for the lens (bands, scope, carry-over, at-risk) and `sprint_portfolio(bands_in_window=True)` for the comparison rows under the route's own band filter; the forecast URLs and the route's envelope stay Python; the adapter court/`JiraData` feed both | partial |
| `/api/trend`, `/api/forecast` | `analysis/trend.py`, `analysis/forecast.py` | Rust `stability()` for the strip in trend; the adapter court/`JiraData` + Python views (trend series with the calendar's holiday/vacation spans, forecast bootstrap); annotations are still a store read | partial |
| `/api/sprint/{id}` | `analysis/tickets.py` (detail) | `_sprint_payload` passes the Rust `sprints()` lens it already fetched plus the extension `sprint_outcomes()` facts (memberships/outcomes/boundaries) into the Python detail view; benchmarks still from the adapter | partial |
| `/api/ticket/{key}`, `/api/epic/{key}`, `/api/epics` | `analysis/tickets.py` | the court and the `JiraData` are rebuilt from the extension's columns (`rust_court.build` + `server/rust_jira.py`, wrapped by `rust_compute.store_inputs`) when `MEGASPEED_RUST_INSIGHTS` is on; `analysis.tickets` runs unchanged on those objects. The **bundle is not built** and, once the adapters are cached, the route opens no DuckDB connection at all; the fallback is the whole bundle, taken on flag-off or on any adapter refusal | partial |
| `/api/query` | `server/query_layer.py` (documents, dims, filters, aggregations) | Rust `query_samples()` for **every** registry metric, one substrate per document; when no dimension needs the court, the route runs on a stub court (`rust_court.sample_court`) and **never builds the DuckDB bundle**. The remaining dimensions take the adapter court/`JiraData` too (`_query_inputs`). **The extension is the only sample source**: inside a query session a refusal, a `None` batch or a batch missing the metric raises `query_facts.SampleRefused` → the route's 503 `EngineUnavailable`, never a Python emitter; `query_facts.EMITTERS` and all ten shipped Python emitters are deleted, so an outside-session `emit` raises `SampleRefused` for every metric too (the retired reference is `tests/support/query_reference.py`). `rounds`/`first_review`/`story_count` keep the Rust builder name in the catalog's `computes`; the other seven keep their page function name, and `query_registry.PAGE_COMPUTES` keeps each page name for the `page_equal` note. The pinned pairs (`rounds_cycle`, `size_wait`) and the PR-size histogram stay a Python query-layer surface over the same samples, with the histogram's distribution from the extension (`query_pr_size_distribution`); the sprint entity rows take the extension's lens (`query_sprint_lens`). The session also carries a reference document's own metric | **yes** |
| `/api/query/catalog` | `analysis/query_registry.py` | the registry projection (no court read) | n/a |
| `/api/aging` | `analysis/aging.py` (view) | Rust `aging()` for the rows/feed and `metrics(['aging'], mode=...)` for the `rule_thresholds` block at every mode and repo scope; the repo is validated from the handle's in-memory `repos`; the adapter court/Jira layer only supplies the window floor (all-time) and calendar identity | partial |
| `/api/delivery` | `ballcourt.delivery_list` (view) | Rust `delivery(..., page=True)` for the whole body — the list, `done_open`, the open-thread counts and the calendar/repo identity; the adapter inputs are only for the fallback, the bundle is the flag-off one | partial |
| `/api/queues` | `analysis/ballcourt.py` (`queue_series`) | Rust `queues(legend=True)` for the series, response table and the person legend (from its cached ticket layer); the repo is validated from the handle's in-memory `repos`, and the adapter court's cheap shell supplies only the window/calendar fields (an explicit `days` needs no scoped court graph; all-time scopes for the floor) | partial |
| `/api/blocking` | `analysis/ballcourt.py` (`blocking_graph`) | Rust `blocking_graph()` for the whole graph; the repo is validated from the handle's in-memory `repos`, and the adapter court's cheap shell supplies the calendar identity (an explicit `days` needs no scoped court graph; all-time scopes for the floor) | partial |
| `/api/pr-size` | `analysis/stack.py` + `rules` | Rust `pr_size_distribution()` from the handle's cached court/Jira/calendar and `pr_sizes` (the window's story floor included); the Python distribution is deleted | **yes** |
| `/api/trend/compare` | `analysis/trend.py` | the adapter court/`JiraData` + `rules` metrics; annotations are still a store read | partial |
| `/api/simulate` | `analysis/simulation.py` (Monte Carlo) | the lab calibrates on the **adapter court** (`StoreInputs.court`, the columns behind `server/rust_court.py`), with `sizes`/`bots` from the adapter and blocks from the extension; the route opens no DuckDB connection and the Monte Carlo stays Python | partial |
| `/api/calendar`, `/api/meta`, `/api/health`, `/api/tenants`, `/api/annotations`, `/api/events`, `/api/events/counts`, `/api/objects`, `/api/screenshot`, `/api/eval` | `server/app.py` + `analysis/annotations.py` | store or config (the eval/screenshot bridge is a harness, not an analysis) | n/a |

The OpenCode plugin (`deploy/opencode-plugin`) calls **only** the digest, entity,
query, delivery and health routes — never `/api/insights`. Its tools are
`overview, flow, epics, epic, sprint, sprints, ticket, people, person, reviews,
worklog, hygiene, raw, what_next, describe, query`.

## 3. What the report has (ported, with proof)

| piece | proof |
|---|---|
| court reconstruction | `--court-dump` byte-identical (34,721 intervals) |
| a re-runnable large store (`pyo3-harden`) | `tests/support/large_store_fixture.py` writes 720 PRs / 4 repos / 400 stories / 9.4k events / 26 sprints / vacations as code; `tests/test_rust_large_fixture.py` compares the **court dump** (every PR + every interval, 5.5k intervals, field by field) and **all 17 batched blocks** between `court_fixture` and the extension, plus a repo-scoped slice; ~1.5 s, in CI as its own step and inside the suite |
| 31 blocks + the whole insights body | 31 × 28/1882 block diffs 0; body diff **0** at four configs (28/1882 × team/person) and a repo scope, compared with the **moved reference** (`tests/support/insights_reference.insights` over `tests/support/reference.build`), not with the engine; also 0 on both shipped stores (`del.duckdb`, `del-combined.duckdb`). The rewired oracle found two engine divergences on those stores, both fixed (`3e1e068`) |
| repo scopes, PR-size caps | bodies equal; unknown repo 400 identical |
| sentinel path | populated on the store (2,787 approvals), body 0 |
| `delivery_list` → `stale_prs` | one producer, two consumers, both 0 |
| `pr_rows`, `interval_rows` | columns equal to the court; view values equal |
| `event_rows` | 45,104 × 17, every row equal to `court.prs[i].events` |
| `holder_rows` | 53,506 holders + 140,280 ordered set rows equal, order included |
| `business_hours` | 20,000 random spans, worst 5.7e-14 |
| the deleted column surface | `story_rows`, `sprint_rows` and the single-block `metric` had no production caller (the review's §6.7); they are gone with their test, and the ticket layer's live shape (`jira_adapter`) is pinned by `tests/test_rust_tickets.py` |
| batched `metrics()` | 4 blocks equal; 90 ms vs 151 ms for the four Python calls at 1882; 9 digest bodies equal at 1882/28 |
| stability strip + in-flight dead count | payload equal at 1882/previous/28 and sprint; 343 ms Python → 26 ms Rust; `/api/digest/flow` 569 → 160 ms; four consumer bodies equal |
| queue series + response table | payload equal at 1882/28, person/queue, explicit bucket; 263.7 → 29.3 ms (queue) and 375.1 → 43.3 ms (person); `/api/queues` 566 → 248 ms; people 569 → 249 ms |
| delivery list + person filter | payload equal at 1882/28: default, both `owes`/`waits` directions and a repo scope; 80.6 → 27.2 ms (1882), 82.7 → 10.9 ms (28); `/api/delivery` 108 → 55 ms; people 583 → 138 ms; hygiene 235 → 142 ms |
| delivery page (`done_open` + open-thread counts) | body equal at 1882/28, default/person/repo and the 400/404 paths; warm `/api/delivery` 108 → 47 ms; the route no longer loads the Python bundle, so the cold first request is 1251 → 562 ms (was 1629) |
| aging payload | equal at 1882/28: story (all/live/a stage), PR (review/cycle), `fixed`, a limit, a repo; 99.1 → 27.7 ms (story) and 130.1 → 34.3 ms (pr) at 1882; 10.6 → 8.5 ms (story) and 90.9 → 14.9 ms (pr) at 28 |
| sprint portfolio (lens scope + sprint cycle buckets) | payload equal at 1882/28/all-time and under a repo scope; 433 → 27 ms (1882), 107 → 14 ms (28); `/api/digest/sprints` 462 → 50 ms (1882), 138 → 30 ms (28) |
| sprint portfolio under the route's band filter | equal at 1882/28/all-time in `/api/sprints` (103/3/104 rows, `rows_total` included); `/api/sprints` 473 → 152 ms (1882), 471 → 153 ms (all-time); `/api/digest/sprints` unchanged |
| the sprint lens | payload equal at 1882/28/all-time (136 bands, scope, carry-over rows, at-risk); lens 80.2 → 52.5 ms (1882), 65.9 → 22.9 ms (28), 80.9 → 50.0 ms (all-time); `/api/sprints` 587 → 133 ms (1882), 474 → 136 ms (all-time), 122 → 71 ms (28); `/api/sprint/{id}` and `/api/digest/sprint/{id}` identical |
| ticket/epic pages on the adapters | `/api/ticket/{key}`, `/api/epic/{key}`, `/api/epics`, `/api/digest/{ticket,epic}` bodies identical flag-off vs flag-on (a real story key and a real epic key, days 1882 and 28); the payloads are byte-identical with the bundle **not built** (pinned by `tests/test_rust_tickets.py`, which makes `_analysis_bundle` raise) and with `store_conn` refusing once the adapters are cached. Cold first request (fresh pair, medians of three runs): ticket 1172 → 1185 ms, epic 1133 → 1133, epics 1156 → 1144, digest/ticket 1185 → 1170, digest/epic 1132 → 1126 (run-to-run spread ±30); warm 13.2–16.2 → 0.9–2.2 ms |
| digest/page routes on the adapters | `/api/digest/{flow,sprints,people,person,reviews,worklog,hygiene,what-next}`, `/api/blocking`, `/api/queues`, `/api/delivery`, `/api/aging` answered with `_analysis_bundle` **raising** (the test never lets the bundle be built) and byte-identical to flag-off at days 1882 and 28 — except `/api/delivery`'s `phase_benchmarks` key order, which comes from its own page builder (the Rust page vs the Python fallback, a difference the delivery port has always had; the dicts are equal). The 400 path (`/api/aging?kind=bogus`) is unchanged and also bundle-free |
| digest/page cold (reference store) | fresh pair per route, first request, flag-off → flag-on: delivery 1250 → **913 ms**, query 1841 → **961**, digest/sprints 1575 → **1233**, insights 2075 → **1505**, ticket 1211 → **1218**, epic 1194 → **1187**, flow 1793 → **1379**, reviews 1127 → **999**, people 1780 → **1357**, hygiene 1420 → **1184**, worklog 1212 → **961**, what-next 1339 → **1294**, blocking 786 → **745**, queues 1612 → **1309**, aging 1223 → **981**. Warm, e.g. delivery 106 → 35, queues 590 → 235, flow 562 → 140, hygiene 192 → 115 |
| the single Jira build (v0.58.17) | the extension's `inputs()` (Jira + threads + sizes) now composes the ticket layer's cached `JiraData` instead of loading its own: after `metrics()` the first `delivery()`/`aging()` costs **42/31 ms**, not **189/154** — a route that reads both no longer builds Jira twice. The extension Jira build itself: **189–228 ms** first (scan + parse + threads + sizes), **20–41 ms** cached. And the four routes that only need story fields now read them from the light adapter layer (`jira_adapter(with_events=false)` + `rust_jira.build(..., with_events=false)`): **35 ms vs 302** for the full layer; `reviews` and `worklog` read it only through `store_gaps`, `hygiene` through `store_gaps` + the ported `done_keys()` (2,118 keys, equal), `aging` through the ported `rule_thresholds` (`batch::metrics(["aging"])`, equal) — the full layer is never built on the default path, pinned by a test that makes `StoreInputs._full_jira` raise |
| the last handlers off the bundle | every analysis route answered with `_analysis_bundle` **raising** (the test makes it refuse) and byte-identical to flag-off at 1882/28 and all-time: insights (team/person), verdict, digest/overview, pr-size, sprints (days and all-time), sprint/active, digest/sprint/active, forecast, trend, trend/compare (two metrics), simulate. Bodies equal; the 400/404 paths unchanged. The adapter's court needed two calendar methods the lab/trend read (`working_days`, `day_bounds`) and `summary()` (holiday/vacation spans), now exposed from the extension |
| cold, the last routes (fresh pair per route) | flag-off → flag-on: insights 2041 → **1248 ms**, verdict 2562 → **1612**, digest/overview 2688 → **1711**, forecast 1574 → **1575**, trend 2036 → **1920**, simulate 3377 → **2934** (the lab now takes the adapter court instead of rebuilding it), pr-size 1021 → **1035**, sprint/22099 1341 → **1405**. The sprint page is the one route above flag-off (+64, 4.8%): it needs the full `JiraData` (the scope and membership read story events) and has nothing else to amortise the adapter's ~30 ms dearer layer; pr-size is +14 (1.4%, the all-time story floor reads `created` from the Jira layer) |
| the cold caveat this unit removes | v0.58.16's four rows were above flag-off (reviews 1070 → 1189, hygiene 1342 → 1528, aging 1215 → 1269, worklog 1100 → 1129) because each paid the adapter's `JiraData` **and** the extension's copy. Now: reviews 1127 → **999**, hygiene 1420 → **1184**, aging 1223 → **981**, worklog 1212 → **961** — all below flag-off, and the whole chest is 130–440 ms below v0.58.16's flag-on |
| the adapters' cost (reference store) | first ticket request in a fresh process: extension court load ~345 ms, Python side of `rust_court.build` ~330 ms (columns ~85, objects ~245) against the loader's court ~695; Jira ~285 vs `load_jira` 257; open threads ~35 vs 48; benchmarks are shared. The same object graph, split across the same two halves: equal cold within the spread, and a warm request opens no DuckDB connection at all |
| the deletion shipped (v0.58.19) | the reconstruction is out of the package: `ballcourt.load`/`_timeline`/state machine and `jira.load` moved to `tests/support/court_fixture.py` (1,016 lines), the bundle/fallbacks/flag deleted. Suite **2,837/26/720** with the tree in place (2,816/47/720 bare), scrape 126, cargo 45, sweep **128 matched**. Every parity test now compares the extension against the fixture reference (no flag toggling); the service refuses to import without the extension (two subprocess tests); `MEGASPEED_SENTINEL_AFTER_PEERS` is read by the extension at open (the review intervals' ball/pending sets differ with it, hash 70481a... vs 0be016...) |

Extension API: `open(store, tenant, calendar=None, data_dir=None,
service_root=None)` → `prs`, `intervals`, `repos`, `snapshot`, `bots`,
`pr_rows`, `interval_rows`, `event_rows`, `holder_rows`, `business_hours`,
`metrics` (batched, one substrate),
`stability(window=None, days=None, bucket="week", repo=None)`,
`queues(window=None, days=None, level="person", bucket_hours=None, repo=None)`,
`delivery(window=None, days=None, repo=None, person=None, direction="owes",
page=False)`,
`aging(window=None, days=None, kind="story", stage=None, only="all",
limit=None, mode=None, repo=None)`,
`sprint_portfolio(window=None, days=None, repo=None)`,
`blocking_graph(window=None, days=None, level="queue", repo=None)`,
`jira_adapter()` (stories/epics/sprints and their events, with raw
`attributes`), `thread_rows()`, `open_thread_rows()`, `pr_sizes()`, `first_pr`,
`first_interval`, `done_keys()`, `sentinels`, `calendar_info`, `events`,
`insights`. `jira_adapter(with_events=true)` skips the event reads for the
stories-only layer the gap views use.

## 4. Python-only, named

| module | lines | why it is still Python |
|---|---:|---|
| `analysis/ballcourt.py` | 2,338 | the classes (`BallCourt`/`Interval`/`PRState`/`Charge`) and the view helpers the Python views still call; the vocabulary is `analysis/vocabulary.py`, the **loader** (`load`, `_timeline`, the state machine, pricing, the SQL) lives in `tests/support/court_fixture.py` as the reference |
| `analysis/jira.py` | 1,585 | `Story`/`JiraData`/`Cycle` and the remaining Jira metric/segment helpers (the sprint lens/outcomes/delivery moved to Rust); the vocabulary is `analysis/vocabulary.py`, the loader (`load` + its SQL) lives in `tests/support/court_fixture.py` |
| `analysis/vocabulary.py` | 144 | values only, no logic: the phases/balls/roles (`SYNTHETIC`, `REVIEW_QUEUE`, `READY_TO_MERGE`), the ticket kinds, `BUSINESS_HOURS_PER_DAY` (one definition, both layers), the segment vocabulary, the risk classes and the basis strings every payload quotes. `tests/support/vocabulary.py` (38 lines) holds the participant statuses/activity sets only the Python reference reads |
| `analysis/rules.py` | 878 | `window_for`, `size_caps`, the remaining metric helpers the trend page/digest read; the lab's DuckDB loaders are deleted (the PR-size loader is the tests' `court_fixture` reference), and the PR-size distribution is Rust. The insights payload and suggestion tree are in `tests/support/insights_reference.py` |
| `analysis/calendar.py` | 1,024 | arbitrary spans; only `business_hours` is exposed |
| `analysis/tickets.py` | 2,721 | the ticket/sprint/epic pages' own logic; its inputs now come from the adapters (court, `JiraData`, threads, benchmarks), but the segments/PR rows/worklogs/answers are computed here |
| `analysis/simulation.py` | 2,383 | the policy lab (a side effect the Rust reads) |
| `analysis/query_facts.py` + `server/query_layer.py` | 1,931 + 3,913 | the generic query API, its facts/rows and its registry; no sample emitter is shipped (all ten are the extension's, with the retired reference in `tests/support/query_reference.py`) |
| `analysis/trend.py` | 828 | trend statistics over the whole history |
| `analysis/stability.py` | 367 | the strip is ported and served by Rust; the module remains the Python reference the views and tests read |
| `analysis/aging.py` | 791 | the page payload is Rust and the rule thresholds are Rust (`metrics(['aging'], mode=...)`); the stage vocabulary, in-flight/row helpers and threshold chip builders the remaining views/tests read stay; the Python payload itself is in `tests/support/aging_reference.py` |
| `analysis/verdict.py`, `forecast.py`, `before_after.py`, `advice.py`, `annotations.py` | 1,028 + 892 + 612 + 427 + 333 | their own views/statistics |
| `server/digest.py`, `server/what_next.py` | 2,732 + 1,043 | the page views over all of the above |

Data still only in the object graph: interval `by`/`kind`/`evidence`/
`activity`/`author_open`/`ready`/`ci`/`abandoned`; event `people` links; epic
objects and story `links_*`; `ignore_vacations`; the sentinel set; thread rows
and classifier versions; annotations.

## 5. Deletion ledger

**The reconstruction is deleted.** `_analysis_bundle`, `_AnalysisBundle`,
`_BundleInputs`, `_query_bundle` and both fallback branches are gone from
`server/app.py`; so are `ballcourt.load`/`_timeline`/`_state_after`/pricing/
snapshot and `jira.load`, and `MEGASPEED_RUST_INSIGHTS` (it could only select
the deleted path). 1,251 shipped lines went; the loaders (1,016 lines) moved to
`tests/support/court_fixture.py` as the independent Python reference every
parity test now compares against.

- `ballcourt.py` / `jira.py` / `calendar.py` as *modules* still hold the
  classes and the helpers the views call (§5c); the loaders inside them are
  gone, and the vocabulary is `analysis/vocabulary.py`.
- The extension is a **hard dependency**: `server/app.py` raises at import when
  `msp_insights` is unavailable, so the process refuses to start instead of
  answering 503s.
- The Python rules helpers that used to answer `/api/insights` when the
  extension refused (`insights()`, `templates()`, `rank()`, `cap_drill_down()`)
  are gone; `/api/insights`, `/api/verdict` and `/api/digest/overview` are the
  extension's body, and a refusal is a stated 503 `EngineUnavailable` — never a
  Python insights body. A missing or corrupt policy-lab artefact is the one
  refusal a request repairs by building the file; an unwritable cache is a
  distinct non-retryable 503.

## 5a. The three remaining blockers, measured

Deleting `ballcourt.py` / `jira.py` / `calendar.py` needs their last consumers
gone. Three remain, and they are not alike:

| blocker | cost | size | port it? |
|---|---:|---:|---|
| **query API** (`server/query_layer.py` + `analysis/query_facts.py`) | **27 ms** for `cycle`, but **824 ms for `wip`**, ~125 ms for `in_flight_age`/`review_wait`, 69 `throughput`, 46 `segment_hours` (per metric at 1882; catalog 4.6 KB) | ~5,800 lines, a generic document API with its own shapes (aggregate/series/rows/point/compare), facts/rows and registry; the ten sample emitters are ported to Rust and the Python reference moved to `tests/support/query_reference.py` | **yes, and it is worth it**: the heavy emitters cost hundreds of ms and each rebuilds the court walk. Rewire `query_facts` over the extension's columns, keep the document API in Python |
| **policy lab** (`analysis/simulation.py`) | **8.4 s** per window, then persisted as the advice artefact | 2,398 lines, seeded Monte Carlo (stdlib only) | **not ported**, but its *data source* is: the lab calibrates on the adapter court the routes already hold (`StoreInputs.court`), not a second build, so it no longer blocks the loaders' removal. Porting the Monte Carlo itself stays out of scope: CPython's `random` draws would have to be reproduced exactly, or the artefact differs |
| **ticket/epic pages and the sprint page** (`analysis/tickets.py`) | 29 ms (`/api/ticket`), 15 ms (`/api/epics`), the sprint payload's 700 ms *once the inputs exist*; the inputs were the ~1.1 s a cold request paid | 2,724 lines, ~30 functions (segments, PR rows, sprints, worklogs, benchmarks, change) | **the data access is done** (court, `JiraData`, benchmarks, threads from the columns); porting the page logic itself is not worth its few ms |

So the deletion is done: **no route needs the reconstruction, and no code path
builds it** — `_analysis_bundle` has no callers left. What remains for the
*modules* is the helpers/classes split (§5c; the vocabulary is already out),
and the lab is the one hard dependency for the Python rules path (it needs
`simulation.py`, not the loaders).

## 5c. What deleting `ballcourt.py` actually requires

The role split is now done for the first role. A call/reference graph over
`analysis/`, `server/`, `tools/`, `tests/`, `ingest/` and `bench/` (name loads,
attribute loads resolved through each file's aliases, and the
`mock.patch.object(mod, "name")` string form) says:

| role | state | now |
|---|---|---|
| **vocabulary** | **done** | 29 constants moved to `analysis/vocabulary.py` (144 lines): `SNAPSHOT_PHASE`, `REVIEW`, `CI`, `CALENDAR`, `READY`, `SYNTHETIC`, `REVIEW_QUEUE`, `READY_TO_MERGE`, `STORY_KINDS`, `EPIC_KIND`, `LIVE_TICKET_STATE`, `BUSINESS_HOURS_PER_DAY` (one definition, both layers), `ASSUMPTION`, `SENTINEL_WAIT_DEFINITION`, `LEGEND_BASIS`, the four benchmark bases, the segment vocabulary (`SEGMENTS`, `VERIFICATION_SEGMENTS`, `SEGMENT_KEYS`, `SEGMENT_LABEL`), `LOG_DELAY_BUCKETS`, the two stated notes and the risk classes (`RISK_REASONS`/`RISK_ORDER`/`RISK_LABEL`). The 10 participant statuses/activity sets only the Python reference reads (`STATUS_*`, `STALE_ON_PUSH`, `BUILD_RESULTS`, `REVIEWER_ACTIONS`, `AUTHOR_ACTIONS`, `REVIEW_EVIDENCE`, `TERMINAL`) moved to `tests/support/vocabulary.py` (38 lines) instead of the shipped package |
| **helpers** | **kept — all of them have a caller** | ballcourt 34 functions (22 called from outside the module, 12 only from within: `charge_for` and `phase_benchmarks` under `delivery_list`, `derived_phases` under `phase_run`, the rest private); jira 85 (51 from outside). Every name on the retire list is still referenced: `delivery_list` (aging/query_facts/rules/verdict), `queue_series` (query_facts, `server/app.py`), `blocking_graph` (query_facts, `server/app.py`), `person_legend` (`server/app.py`), `response_times` (rules), `first_review`/`review_round_events`/`pending_at_close` (rules + query_facts), `primary_ticket`/`ticket_maps` (aging, tickets, verdict, query_facts), `holder_attribution` (aging, tickets), `phase_of`/`open_charges`/`phase_cohort`/`pr_cycle_cohort` (tickets, query_facts), `window_bounds`/`window_from_events` (simulation, `server/app.py`), `scope_to_repo` (`server/app.py`), `load_bots` (rules). The 4 symbols nothing referenced went: `PHASE_ORDER`, `STALLED_BASIS`, `REVIEW_ACTIONS` (rules/simulation keep their own sets) and `jira.sprint_id` (a public alias; the reference imports `_sprint_id`) |
| **classes** | **kept** | `BallCourt`, `Interval`, `PRState`, `Charge` and `Story`, `JiraData`, `Cycle` — all four + three are referenced outside their module: the adapters type on them, the fixture builds them. Replacing them is the adapter's own light structs, proven by the 2,758-row PR entity surface and the route bodies, not this unit |

So the honest statement is: **the reconstruction is gone from the shipped
package**, the vocabulary is out of the metric modules, and what keeps
`ballcourt.py`/`jira.py` is the helpers the Python views, the query layer and
the lab still call plus the classes the adapters type on. `ballcourt.py` is
2,331 lines (was 2,409), `jira.py` 4,091 (was 4,143), the package 27,930 (was
27,888: +144 vocabulary, −124 constants, −8 dead, plus comments and spacing).
`calendar.py` remains for `/api/calendar` and the week/day helpers.

## 5c-bis. What Python remains, and why

After `f46cc54` the package holds no analysis path that a route does not use:

- **the lab** — `analysis/simulation.py` + `analysis/advice.py` build the
  policy-lab artefact the extension reads; they are an artefact builder, not a
  second engine.
- **the vocabulary** — `analysis/vocabulary.py`, values only.
- **the classes** — `BallCourt`/`Interval`/`PRState`/`Charge` and
  `Story`/`JiraData`/`Cycle`: the adapters type on them, the reference builds
  them.
- **the query API** — `analysis/query_facts.py` + `server/query_layer.py`: its
  emitters call `delivery_list`, `queue_series`, `blocking_graph` and
  `jira.sprints`, which is why those builders stay.
- **the pages that still compute their own view** — `analysis/tickets.py`,
  `trend.py`, `forecast.py`, `verdict.py`, `stability.py`, `aging.py`,
  `server/digest.py` over the adapter objects (the earlier units' §5c list).
- **the test reference** — `tests/support/court_fixture.py` (the loaders),
  `insights_reference.py` (the insights tree), `aging_reference.py` (the aging
  payload), `reference.py`, `store_fixture.py`. These are the Python side of
  the cross-engine comparisons, not imports of the service.

## 5b. The surface sweep

Deleting Python was gated on a **full parity QA session**, not on the per-unit
diffs. The per-unit gates prove the pieces that changed; they do not prove the
surface. While two engines existed the sweep ran both in parallel:

- **both implementations in parallel** — the flag-off (Python) and flag-on
  (Rust) servers on two ports, same store, same env, cold and warm;

That comparison is gone (`bdddaca`): with one engine it would be a tautology.
The sweep records a baseline and checks a tree against it (`--record` /
`--baseline`); the checked-in baseline is `tools/baselines/large_store.json`
(83 read cases + 24 catalog projections + 14 query documents = 121 answers,
~20 kB), recorded on the generated large store, and `tools/parity_gate.sh`
builds that store, starts the server on it and runs the baseline **twice across
a restart** (CI runs the same script). A recording is the canonical SHA-256 of
each parsed answer with the clock and a query answer's run fields dropped, so
the file carries no timestamp, no port and no store path, and any changed leaf
changes the digest. Re-record only for a deliberate surface change, in the same
commit: `bash tools/parity_gate.sh --record` (it records twice and refuses to
write a baseline that does not reproduce itself). `--record-bodies` keeps the
bodies for leaf-level diagnosis. `--cold` still measures each route's first
request after a restart. Everything below about `--invalidate`, the plugin
bench and the matrix still applies.
- **the whole API surface, parameterised**: every route × `days`
  (28/1882/all), `level`, `repo` (valid and unknown), `person`/`direction`,
  `kind`/`stage`/`only`/`mode`/`limit` for aging, `bucket_hours`, size caps,
  `tenant`, and the 400/404 paths — compared on parsed bodies and canonical
  text, with counts;
- **the query API** (`/api/query`, `/api/query/catalog`) with a set of real
  queries, since it has its own registry;
- **cold process behaviour**: first request after a restart on both sides (the
  handle's court/ticket load vs the Python bundle), and the cache-invalidation
  case (touch the store or the calendar, both must rebuild);
- **the plugin's surface** exercised through `deploy/opencode-plugin`'s bench,
  which covers the tools end to end.

Only after that matrix is green does a module get deleted, and each deletion
gets its own smaller re-run. The ledger below stays at 0 until then.

**The harness exists**: `tools/parity_sweep.py` takes one base URL (or
`--cold` starts a server itself) so it never depends on a server someone else
left running. It compares status, parsed bodies (`generated_at` dropped; a
query answer's `query_id`/`server_ms`/`bytes` too; the morning brief's
wall-clock store age, `snapshot_age_h`/`fresh` and the caveat that repeats it,
are clock and are dropped the same way) and error bodies,
and reads a real sprint id and epic key off the server under test so the sprint
and epic surfaces travel with the matrix instead of carrying one store's ids.
Run at v0.58.8, self-owned servers, with `--repo`/`--person`:
**106 matched, 0 failed** — 74 read cases + 24 catalog projections + 6 query
documents + cache invalidation + the plugin bench.

- **the read matrix, 74 cases**: insights (levels, caps, repo, unknown repo,
  bad level), the eight digests, `/api/sprints`, `/api/epics`,
  `/api/sprint/{id|active|latest}`, `/api/digest/sprint/{id|active|latest}`,
  `/api/epic/{key}`, verdict, trend, forecast, blocking, pr-size, delivery
  (default, `waits`, a person), aging (story/pr × stage × only × mode × bad
  kind), queues (levels, `bucket_hours`), and the 400/404 paths.
- **the query API, 24 catalog projections + 6 documents**: the catalog is read
  from the server and every projection it offers is compared (index, each
  metric, each entity, each value set); then six documents built from that
  catalog cover all five shapes — aggregate with `group_by: repo`, aggregate
  with `filters: {state: merged}`, series (week, 90 days), compare
  (`mode: previous`), rows (`entity: pr`), point (`entity: holder`) — POSTed to
  both and compared.
- **cold process**: `--cold` starts a fresh pair per measured route and records
  the first request after health against the warm time. v0.58.9:
  `/api/delivery` first **1251 → 562 ms** and warm 112 → 50 ms — the one case
  where the Rust path was slower cold (the route built the Python bundle for
  `done_open`/threads on top of the handle's own court) is fixed, because the
  page now carries both extras; `/api/digest/sprints` first 1569 → 1520 ms,
  warm 473 → 46 ms; `/api/insights` first 2146 → 1447 ms, warm 689 → 255 ms
  (unchanged, as those routes still build the bundle for their own inputs).
- **cache invalidation**: `--invalidate` moves the store's and the calendar's
  mtime (content never written; `touched()` restores the exact atime/mtime and
  re-checks the size on exit) and asserts both sides paid a rebuild (first
  request > 2× warm) and answered the byte-identical body before and after:
  `/api/delivery` 1489/1820 ms first vs 111/56 ms warm, bodies unchanged, sides
  equal, warm stable. The store and calendar mtimes were verified back to
  `1798117813` / `1794784882` and the sizes to 77,344,768 / 2,130 bytes.
- **the plugin bench**: `--bench` runs `deploy/opencode-plugin/bench.mjs` with
  `MEGASPEED_BENCH_JSON` against both servers (24 PRD questions + `raw`, with
  `MEGASPEED_EPIC` discovered from the store) and diffs every tool answer:
  **25 answers, 0 differences** (ok/semantic/gaps/path/answer and the payload;
  timings excluded), 24/24 PRD questions answered on both.

Still outside the matrix, and deliberately so: the query API's `403 bad_origin`
and `429 busy` (a foreign Host and concurrent load; the sweep is loopback-only
and serial), non-default tenants (the run uses the environment's), and the
annotations write path (the product is read-only here, not a port target). Every
porting unit adds its new parameters to the matrix.

## 6. Unit log

| unit | commit | what changed | measured |
|---|---|---|---|
| row pipeline (5 steps) | `fe65c57` … `98d3ae3` | typed items, sinks, cap at emit | peak 444 → 349 MB, body 0.330 → 0.207 s |
| court (5 steps) | `7851893` … `35cfcb0` | one owner, attributes, interning, streams | peak 349 → 220 MB, load 0.419 → 0.326 s |
| final levers | `ed0797f`, `32390d8` | compact events, open-PR delivery | peak 220 → 207 MB, body → 0.139 s |
| fusion + hours | `8ac9cfa`, `8348089` | one cohort pass; hours cached | pass 16.2 → 11.0 ms, body → 0.127 s |
| PyO3 spike | `92704b6` | one court, columns | open 0.36 s, columns 6–7 ms, call 28 ns |
| integration | `5220f5e`, `e60346a` | wrapper, flag, tests | live 0.35 s warm, 0 fallbacks |
| repo scopes + caps | `ff6c072`, `451ce1d` | no fallback left | scoped 0.17 s, caps 0.21 s |
| switch in `_insights_payload` | `824fd3a` | digests/verdict take the body | overview 0.62 → 0.18 s |
| data surface | `9b928d2` … `f0a4ec4` | events, holders, stories, sprints, hours | all proven equal |
| batched metrics | `905e5ab` | one substrate; digest metric reads | 4 blocks 90 vs 151 ms; flow 532→492, reviews 106→60, worklog 44→33 ms; 9 bodies equal |
| stability strip | `b106e1e` | first analysis (not a view) to move | strip 343 → 26 ms; `/api/digest/flow` 569 → 160 ms; 4 consumer bodies equal |
| queue series | `1b55c9b` | `queue_series` + response_times | 263.7 → 29.3 ms (queue) / 375.1 → 43.3 ms (person); `/api/queues` 566 → 248 ms; people 569 → 249 ms |
| delivery list + aging page | `34aad4c` | `delivery_list` (with the person filter) + `aging.payload` | list 80.6 → 27.2 ms (1882) / 82.7 → 10.9 ms (28); aging 99.1 → 27.7 ms (story) and 130.1 → 34.3 ms (pr); `/api/delivery` 108 → 55 ms; people 583 → 138 ms; hygiene 235 → 142 ms |
| sprint portfolio | `6c4cd19` | sprint lens scope/outcome + sprint cycle buckets + portfolio rows | portfolio 433 → 27 ms (1882), 107 → 14 ms (28); `/api/digest/sprints` 462 → 50 ms (1882), 138 → 30 ms (28); sweep 74/74 |
| sprint page portfolio | `64bcbf7` | `sprint_portfolio(bands_in_window=true)`: the route's band filter inside the port | `/api/sprints` 473 → 152 ms (1882), 122 → 114 ms (28), 471 → 153 ms (all-time), 103/3/104 rows; `/api/digest/sprints` unchanged; sweep 75/75 |
| sprint lens | `d5f56e7` | `sprints()`: bands (one derivation with the portfolio), scope, carry-over, at-risk | lens 80.2 → 52.5 ms (1882), 65.9 → 22.9 ms (28); `/api/sprints` 587 → 133 ms (1882), 474 → 136 ms (all-time); detail pages identical; sweep 75/75 |
| lab on extension columns | `d649996` | `blocking_graph()` + sentinels + `server/rust_court.py`; `/api/blocking` and the lab switched | adapter 453 ms; `calibrate`/`simulate`/advice artefact identical; `/api/blocking` 77 → 34 ms; sweep 77/77 |
| query samples | `e4158a7` | `query_samples()`: wip, in_flight_age, review/author wait, cycle, segment_hours, throughput | wip 851 → 626 ms (1882), 38 → 16 (28); in_flight 111 → 15; review 107 → 71; author 73 → 31; throughput 57 → 34; segment 154 → 46 (1882) / 29 → 45 (28); 12 documents equal |
| the reconstruction deleted | `70b635d` | the spike applied: no bundle/flag/fallbacks; `ballcourt.load` + `jira.load` -> `tests/support/court_fixture.py`; the calendar overrides, the inline-map parse, the calendar-error degrade, `pr_rows(all_prs)` and the `sources`/`source_facts` read ported to the extension; the sentinel env exposed | 1,251 shipped lines gone; suite 2,837/26/720 (2,816/47/720 bare); every route answers without the loaders; sweep 128; cold unchanged (ticket 1205, insights 1144, delivery 931, query 913, overview 1788); startup import 325 ms (main 329) |
| sample-only query path | `dac52c9` | stub court + `query_context`; the bundle is not built for sample-served documents | cold `/api/query` 1820.8 → 897.8 ms (was 2050); warm 13.3 → 1.1 ms; 14 documents equal incl. the fallback pair; sweep 77 + 24 + 14 |
| parity sweep gate | `d273527` | query API, cold process, invalidation, plugin bench | 106 matched / 0 failed (74 read + 24 catalog + 6 query documents + invalidation + bench); cold `/api/delivery` 1233 → 1629 ms (rust) vs warm 108 → 53 ms; invalidation 1489/1820 ms first, bodies identical, timestamps restored; bench 25/25 answers equal |
| delivery page cold fix | `4d157ed` | `done_open` + open-thread counts into the extension; the route skips the bundle | cold `/api/delivery` 1251 → 562 ms (was 1629), warm 112 → 50 ms; bodies equal at 1882/28 + person/repo, 400/404 unchanged; sweep 74/74 |
| digest/page routes on the adapters | `b2ce8c6` | `StoreInputs` (lazy Jira/threads/sizes, `pr_sizes`), event keys + interval dimensions in the columns; the twelve routes take `_store_inputs` | bodies equal at 1882/28 (bundle never built); flow 1675 → 1251, people 1685 → 1242, blocking 760 → 711, queues 1549 → 1242, delivery 1227 → 894; reviews/hygiene/worklog/aging still above flag-off by the Rust block's own Jira inputs; 3 new tests; sweep 86 + 24 + 14 |
| ticket/epic pages on the adapters | `f6bce8f` | `jira_adapter` columns + `rust_jira` (`JiraData`, open threads), `TicketInputs`; the five routes take the adapters and skip the bundle | bodies equal for ticket/epic/epics/digests at 1882/28; cold ticket 1172 → 1185, epic 1133 → 1133, epics 1156 → 1144, digest/ticket 1185 → 1170, digest/epic 1132 → 1126 (spread ±30); warm 13.2–16.2 → 0.9–2.2 ms; 6 new tests; sweep 82 + 24 + 14 |
| the vocabulary out of the metric modules | `af9e165` | the 29 closed-vocabulary constants move to `analysis/vocabulary.py` (values only: phases/balls/roles, ticket kinds, one `BUSINESS_HOURS_PER_DAY`, segments, risk classes, the basis strings); the 10 participant statuses/activity sets only the reference derives with move to `tests/support/vocabulary.py`; 4 unreferenced symbols deleted (`PHASE_ORDER`, `STALLED_BASIS`, `REVIEW_ACTIONS`, `sprint_id`); every helper on the retire list keeps a caller and the 7 classes stay; the query determinism test stopped comparing `bytes`, which counts the `server_ms` digits (`248edcc`: it failed about 1 run in 25 on main too) | `ballcourt.py` 2,409 → 2,331, `jira.py` 4,143 → 4,091, vocabulary 144 (+38 test); package 27,888 → 27,930; suite unchanged 2,816/47/720 (2,837/26/720 with the store); sweep 128; `--court-dump` identical; body diff 0 at four configs; cargo 45 |
| engine build identity | `b590ff0` | `build.rs` bakes version/SHA/dirty/time/DuckDB into the module (`__version__`, `build_info()`); `rust_compute` compares the SHA with `.git/HEAD` as file reads, warns on a mismatch/dirty/no-identity module, refuses under `MEGASPEED_STRICT_ENGINE=1`; `/api/meta.engine`; CI asserts the installed module's SHA is the checkout's | no git at import (one HEAD read); `unknown` when built without `.git` (verified by building a copy outside the repo); suite 2,830/47 (2,852/26 with the store); sweep 128; dump identical; body diff 0; cargo 45 |
| one engine: no per-call fallbacks | `bdddaca` | the nine `rust_compute` analysis wrappers raise `EngineUnavailable`; `_store_error` maps it to a 503 with the extension's reason and `retryable` only for the artefact; `_ensure_policy_lab` builds a missing policy-lab artefact once under one lock and re-asks; `_forecast_answer` reads the sprint lens from the extension; `_delivery_payload` is the extension page; `parity_sweep` drops the second server and its dead flag for `--record`/`--baseline` | pre-change baseline 128 answers, this tree **128 matched**; cold insights after an ingest 10,591 → 9,911 ms (warm 247/245); suite 2,821/47/739 (baseline 2,816/47/720); scrape 126; dump identical; body diff 0; cargo 45 |
| the insights reference leaves the package | `f46cc54` | `rules.insights`/`templates`/`rank`/`cap_drill_down`/`attribute_at_stake` and the metric functions with no production caller (42 symbols, 2,639 lines) move to `tests/support/insights_reference.py`; `aging.payload` + helpers (10 symbols, 275) move to `tests/support/aging_reference.py`; the conformance source guards read the moved file; the catalog `computes` strings are unchanged | package 27,930 → 25,015; `rules.py` 4,654 → 2,014, `aging.py` 1,132 → 857; suite 2,835/48/739; sweep 128 matched the v0.60.0 baseline; scrape 126; dump identical; body diff 0; cargo 45 |
| the seam hardened | `6811973` | a checked DuckDB library (refused at import and at open when it is not the 2.0 line), a `catch_unwind` boundary at all 26 entry points (a panic is a `RuntimeError`, not a `PanicException`), `panic = "abort"` dropped, the dead `story_rows`/`sprint_rows`/`metric` deleted, and `_CONFIG` replaced by a `Paths` argument (15 test patch sites gone) | `cargo test` 51 (+6: the version predicate, the refusal message, the guard); a 720-PR / 4-repo / 400-story / 9.4k-event generated store compared as a court dump (2,758-PR reference store also dump-identical) and all 17 batched blocks in ~1.5 s, in CI as its own step; the fixture found an INTEGER-read-as-i64 bug (`sources.rs`) and a repo-scoped adapter event-count bug; suite 2,847/48/756 (base 2,856/27/739, the 21 extra skips the Jira lab being down; +12 net tests); scrape 126; sweep 122 matched; `--court-dump` identical; body diff 0 at four configs; cargo 51 |
| source-freshness identity + one build default | `9c3b639` | `rust_compute.engine_status` walks `rust/` (`*.rs`, `Cargo.toml`; `target/` skipped; `os.scandir`/`stat`, one cached pass at import) and adds a problem when the newest source mtime is more than 2 s newer than the module's `built_at` — the dev case HEAD and `dirty` cannot see — which `MEGASPEED_STRICT_ENGINE=1` refuses; both `build.rs` files `include!` one `rust/duckdb_dir.rs` whose default is `<repo>/duckdb`, `fetch-duckdb.sh` writes there, and `build.sh` derives the repo root (no hardcoded path, no `/tmp` probe); `deploy/` gains the extension build step, the `/api/meta.engine` gate and `MEGASPEED_STRICT_ENGINE=1` in the unit and the env template | a future-mtime `.rs` edit names the file and strict exits 1 (default warns, `/api/meta` carries the problem); no `rust/` → `problems: []`; `cargo test --release` 51 with `MSP_DUCKDB_DIR` unset after `rust/msp-insights/tools/fetch-duckdb.sh`; `build.sh` with no `MSP_DUCKDB_DIR` links `<repo>/duckdb`; suite 2,880/26/756 with **one pre-existing failure on pristine main** (`test_verdict`'s lab note; base 2,873/26/756, the same failure), +7 identity tests; scrape 126; large-fixture court dump + 17 blocks equal; reference store `--court-dump` identical (34,723 lines) |
| the body oracle, and two Python refusals | `3e1e068` | `tests/test_rust_compute.python_body` builds the **moved reference** (`tests/support/insights_reference.insights` over `tests/support/reference.build`) instead of calling `app._insights_payload`, which had been a delegate to the extension since `bdddaca` — the "Python side" of the 22-key comparison was the engine. Only the lab's own outputs come from outside the reference: `policy_lab` is the persisted artefact file for the request key (the same file the extension reads) and `implied` is that report's `implied_yield`; the window, repo scope, aging thresholds, court, threads, sizes and ticket layer are the Python side's own. `/api/query`: inside a query session a refusal, a `None` batch or a batch missing the metric raises `query_facts.SampleRefused` → 503 `EngineUnavailable` (the route used to answer 200 from `EMITTERS`); `rounds`/`first_review`/`story_count` are declared `PYTHON_ONLY`, pinned to the registry complement; a reference's own metric joins the session. `done_keys` raises instead of returning `None`, and the hygiene digest refuses instead of recomputing the keys in Python. The rewired oracle then found two engine divergences on the shipped stores, fixed in the same commit: `flow_excess` sums the fold (the push pipeline had emptied the block's `prs`, so the rule priced 0 h at 1882) and `carry_over`/`jira_conformance` quote the store's own "no Jira data" note on a PR-only store | body diff **0** at four configs + a repo scope on the fixture, `del.duckdb` and `del-combined.duckdb`; the parity test fails on a wrong body (+1 h on `cycle_time.median_hours` → 4/4 configs) and a stub of `rust_compute.insights` leaves the Python body intact (22 keys, 27 metric blocks); refusal tests: `test_one_engine.QueryRefusalTests` (5), `HygieneDoneKeysTests` (3) — on the old code the same probes answered **200** (hygiene body with `kpis`/`rows`) or 500 after entering the Python emitter; suite **2,873/47/764** (main `39da9e1` in the same env: 2,860/47/756; the 21 extra skips are the Jira lab being down); scrape 126; `cargo test --release` 52 (+1); sweep **113 recorded / 114 matched** after a restart; `--court-dump` identical (955 intervals, `del-combined`) |
| the body and the page on the large fixture, and a checked-in sweep baseline | `a59de9b` | `tests/test_rust_large_fixture.py` adds the **22-key insights body** (the moved reference over the Python loaders, the lab artefact both sides read from the same file) and **one ticket page** (`analysis.tickets.ticket` over `reference.ReferenceInputs` vs `_store_inputs`) to the same 720-PR generated store; `tools/parity_sweep.py` records the canonical SHA-256 of each answer (clock, query run-fields and the morning brief's wall-clock store age dropped) with `--record-bodies` for leaf-level diagnosis; `tools/baselines/large_store.json` is the checked-in baseline and `tools/parity_gate.sh` builds the store, starts the server on it and checks the baseline **twice across a restart**, as a CI step | fixture **2.76 s** (lab built once: **1.28 s**, 3.1 kB; body 22 keys / 27 blocks equal; ticket page equal); baseline **121 answers, 20,042 B**; gate **121 matched twice**, ~9.7 s; suite **2,880/47/764** (main 2,894/26/764; the 21 extra skips are the Jira lab); scrape 126; `cargo test --release` 52; `--court-dump` identical (5,538 lines on the large store, 957 on `del-combined`) |
| the last three query metrics move to the engine | `d612bd2` | `query_samples()` gains `emit_rounds`, `emit_first_review` and `emit_story_count`, built on `load::first_review`/`review_round_events`, the holder calendar and `jira::cohort`/`sprint::done_at`; `query_facts.PYTHON_ONLY` and the three `EMITTERS` entries are deleted, so inside a query session every metric is refused as the same 503 and an outside-session call of the three raises `SampleRefused`; the retired emitters move to `tests/support/query_reference.py` (the Python side of the parity test, with a column-block encoder so a document can run on either sample source); the catalog's `computes` names `msp_insights.query_samples.emit_*` for the three and `query_registry.PAGE_COMPUTES` keeps the page function in the `page_equal` note; the sweep drops the two `(fallback)` labels and adds a `story_count` document | reference vs extension equal on the fixture and on `del.duckdb`/`del-combined.duckdb` at 28 and 1882 (rounds 33/124, first_review 39/131, story_count unavailable on the no-Jira store; 29/123, 35/131, 16/100 on the combined one), documents equal at team and person, in an empty window and on the no-Jira store; `/api/query` 24/24 bodies equal to the pre-change server (2 stores × 3 metrics × 2 windows × 2 levels) and a refusing source is a 503 for each; sweep **123 recorded / 123 matched** after a restart (84 read + 24 catalog + 15 documents, no `(fallback)`); `--court-dump` identical (957 lines, `del-combined`); body diff 0 at four configs; suite ****2,901/26/821** (main `1a27850b` in the same env: 2,894/26/764)**; scrape 126; `cargo test --release` 52 |
| the lazy court: a route pays only for the half it reads | this unit | port-review-2 rec 9. `StoreInputs.court` is a build-on-first-read proxy like `jira`; the cheap half (snapshot, calendar shim, sentinel/bot sets, forge facts, event count) comes from the new `rust_court.shell`, which `build` also starts from and fills, so the cheap values have one implementation; the first graph read (`prs`/`intervals`/`repos`/…) builds the real `BallCourt` once under the inputs' lock and every later read gets that same cached object; `scope_to_repo` resolves the proxy like it already did the Jira one; `ballcourt.window_from_events`, `rules.window_for` and `aging.window_for` read the first-observation floor only for an all-time window (an explicit `days` anchors at the snapshot and discards it, so the answer is unchanged); `build(handle)` now only records the window and the handle in `store_inputs`; the lazy court/shell/Jira builds keep the `StoreLocked` classification. Re-measured rec 9's example: the premise was stale for most routes — only `delivery`, `insights` and a windowed `blocking`/`aging` read no graph field; `queues`/`trend`/`forecast`/`epics`/the page routes read `prs`/`intervals` for their Python views and still build (now ~28 ms cheaper on the reference store because the shell is reused instead of built twice) | cold (fresh process, median of 5), reference store 2,758 PRs: `/api/blocking?days=28` 729.3 → **378.0 ms**, `/api/aging?days=28` 927.6 → **576.3**, `/api/delivery?days=28` 896.8 → **522.4**, `/api/insights?days=28` 1011.6 → **657.3** — the adapter half 724 → 346 ms (handle only) and the court build 376 → **0**; unchanged: all-time `/api/blocking` 740.2 → 745.9, `/api/queues` 1042.1 → 1041.9, `/api/trend` 1233.1 → 1232.7, `/api/forecast` 1323.1 → 1317.5; the 720-PR store: blocking 143.6 → 90.9, aging 201.3 → 155.8, delivery 199.3 → 128.6, insights 258.4 → 173.5, the building routes ±6%; warm totals unchanged (e.g. delivery 15.8 → 15.7, insights 125.0 → 124.6). 8 new tests (`tests/test_lazy_court.py`): a patched builder proves delivery/blocking/aging never build, an all-time blocking does, one build serves two requests and `inputs.court.resolve()` is the cached `BallCourt` for both, the shell equals the built court's cheap half field for field, the window helpers' floor branch, and the lock classification through both lazy paths; suite **2,894/48/826** (main `a3318db` in the same env: 2,908/26/821; the 22 extra skips are the Jira lab); sweep **122 matched twice**; `--court-dump` identical (34,723 lines reference, 5,538 large); body diff 0 at four configs; scrape 126; `cargo test --release` 52 |
| dead con chain + cheap ?repo= validation | `2537894`, `db72522` | `_advice_payload`/`_advice_report`/`_ensure_policy_lab`/`_rust_insights_ready`/`_insights_payload`/`_verdict_payload` no longer thread a DuckDB connection; `/api/insights`, `/api/verdict`, `/api/digest/overview` and `/api/simulate` open none (kept where used: trend/compare, annotations, query/catalog, query, health, events/counts, objects). Unused `con` removed from `_compute_advice`, `_query_inputs` and `simulation.calibrate`, with tests and bench scripts updated. `StoreInputs.repos` (and `_LazyCourt.repos`) answers from the handle's in-memory court, so `_repo_param` validates `?repo=` without building the Python court graph; explicit-day `blocking`/`queues` skip `_repo_scope`, which remains for views that need scoped adapter objects. `_repo_scope` error text unchanged; 2 new tests (`test_one_engine` no `store_conn` on the four routes, `test_lazy_court` repo validation/repo-scoped pure-Rust routes never build the graph) | 720-PR large fixture, fresh server process per route, cold first request / warm median of 9: `/api/insights?days=28` cold 171.6 → 164.6 ms, warm 46.5 → 32.9 ms; `/api/verdict?days=28` 272.9 → 266.7 cold, 16.8 → 1.3 warm; `/api/digest/overview?days=28` 300.1 → 292.8 cold, 32.3 → 16.3 warm; `/api/simulate?days=28` 229.3 → 206.3 cold, 1.06 → 1.26 warm (route cache hit, unchanged). Repo-scoped pure-Rust routes: `/api/queues?days=28&repo=DEL/infra` cold 170.6 → 123.5 ms, warm 4.17 → 3.37; `/api/blocking?days=28&repo=DEL/infra` cold 139.9 → 100.7, warm 1.40 → 0.97; `/api/aging?days=28&repo=DEL/infra` cold 165.5 → 120.8, warm 0.84 → 0.81. Smoke bodies identical on 11 routes (insights/verdict/overview/simulate/trend/queues?repo/blocking?repo/aging?repo/annotations/catalog/query); suite **2,615/36/862** (bare baseline 2,613/36/858, +2 tests/+4 subtests), parity **122 matched twice**, large fixture 9/40, `test_rust_compute`/`test_one_engine`/`test_engine_identity` green, `cargo test --release` 77, clippy 0, scrape 126, identifier guard 2, court dump identical, body 0 |

| the closure residuals: no lab leak, lazy-adapter locks, artefact repair, query twin gone, source identity | this unit | docs/port-review-2-verify.md §6 items 1–5. (1) Lab failures return a class-level sentence (raw exception debug-only behind `MEGASPEED_DEBUG`); `_store_error` logs the engine reason only in debug; `_refusal` classifies engine-generated categories (`not ported`, panic) instead of a driver-marker denylist. (2) `gaps`/`threads`/`open_threads`/`sizes`/`epic_actors` wrap lazy opens with the same `_is_locked` → `StoreLocked` classification as court/Jira. (3) Corrupt artefacts are repaired like missing ones (Rust payload returns the same refusal marker), an unwritable `.cache/advice` is a distinct non-retryable 503, and a transient failure advertises the remaining cooldown in `retry_after_ms`/`Retry-After`. (4) The seven remaining Python emitters move to `tests/support/query_reference.py`; `query_facts.EMITTERS` is gone and outside-session `emit` raises `SampleRefused` for all ten; the catalog body and sweep baseline are unchanged. (5) `rust/msp-insights-py/build.rs` reruns on both source roots and both lockfiles and bakes a SHA-256 `source_hash` into `build_info()`; `engine_status` compares it (catching deleted sources, Cargo.lock and old-mtime edits) and still checks mtimes; the hardcoded checkout `service_root` fallback is removed from `lib.rs` and `main.rs`; the stale `port-status.md` rules-fallback paragraph is corrected | suite **2,909/49/922** bare worktree (main baseline with data **2,916/26/840**; bare **2,894/48/826**); scrape 126; identifier guard 2; `cargo test --release` 52; large fixture 9/17 (2.72 s); parity gate **122 matched twice**, baseline byte-identical; probe tests (writer lock, corrupt/unwritable artefact, cooldown, lab leak, lazy-adapter locks, source hash) all fail on the pre-change tree and pass here; source-only rebuild probe updates `built_at` and leaves the source hash/freshness clean |

| LOC-reduction roadmap (8 commits, `arch-loc`) | `c4158c2` … `ac9eb83` | dead helpers + clippy zero + shared dispatch; `stats.rs`/JSON accessors/thresholds; one typed row per metric (`*_items`, `RowSet::collect`, one encoder); serde-derived row structs (`rows.rs`, wire field order); rowpipe collapsed to one owned row (no `Sink`/`Flow`/`wants_all`); one Jira loader (raw attrs + epic rows on `JiraData`, adapter projection and cached `Handle::jira`); `Handle::check_repo` + `Context` preamble; `columns!` schema + `columns_to_dict` + `column_schema()` and Python reader check | Rust **33,370 → 32,167** lines in 42 → 45 files (code 28,813 → 27,308; -1,203 total, -5.2% code). Per commit: +12, -22, -662, -200, -102, -150, -141, +62. `cargo test --release` 52 → 58; clippy 97+warnings+1 error → 0 across all targets; large fixture 9/17; parity gate **122 matched twice**, baseline byte-identical; reference `--court-dump` identical; `--blocks` semantic diffs 0; scrape 126; identifier guard 2; suite 2,910/49/922 bare worktree (one new Python schema test; 49th skip is the dirty-tree identity check). Ticket loader: mixed route ~362 → ~270 ms (5 fresh-process runs; ~90-96 ms saved), single-consumer adapter ~134 → ~150 ms / batch ~228 → ~242 ms; `jira_adapter` 373 → 143 lines and `jira.rs` 1,409 → 1,465 (net -150). |

## 7. Keeping this current

Any unit that changes what is ported, what a route consumes, or what can be
deleted updates: the counts in §1, the consumer row in §2, the proof row in §3,
the blocker in §4/§5, and adds a row to §6 with its commit and its measured
effect. Numbers come from a command run against the store; identifiers are
never written (the suite's guard enforces it).

## 8. Follow-up: Python cleanup, golden oracles, trend/lab rewiring (branch `python-cleanup`)

Ten commits on `python-cleanup` from `96fcad4` (v0.66.0); Rust sources were
not touched (branch head `62cffbf` plus this docs commit). Each commit was
built privately and passed the worktree suite and the 122-answer parity gate
(twice across a restart, baseline byte-identical), except where noted.

### What left the shipped Python

| unit | commits | effect |
|---|---|---|
| dead helpers and unused imports | `9e00bb1`, `6194316` | deleted 15 confirmed dead names (`entity_meta`, `pairs_for`, `histograms_for`, `dimensions_for`, `enrich_joins`, `_settled`, `OUTCOMES`, `Calendar.on_vacation`, `REFUSAL_CODES`, `WEEK`, `BOUNDARY_CLOCK_ORDER`, `import_error`, `ACTION_KINDS`, `QUERY_BUNDLE_LRU`, `_query_bundle_lock`) and 20 unused imports in `rules.py` / `app.py`; stale bundle/fallback wording corrected |
| test-only references moved out | `6be8122`, `d81e116` | `first_pass_yield`, `_sprint_portfolio`, `jira.metrics()`, and `query_registry.EMITTERS` left shipped Python; the first three moved to test support, `EMITTERS` was derived in the test. `between_pr_gaps`, `default_size_caps`, `thread_label_disclosure` stayed (their production callers still existed then) |
| oracle tests retired | `8974c09` | deleted `tests/support/insights_reference.py` (2,711 lines), `aging_reference.py` (310), `query_reference.py` (556) — 3,577 oracle lines; pruned 313 test methods across 24 files (2956 → 2643); deleted `test_prd64g5.py`, `test_query_facts.py`, `test_story_rework.py`, `test_worklog_trend.py`; kept the shipped-view, calendar, query-layer, lab and rules/jira tests |
| digest reference mode and orphaned blocks | `e6d589a` | removed the `path=None` reference branches from `digest._stability`/`_batched` and the Python fallbacks in `flow`/`reviews`/`worklog`/`hygiene`; deleted `rules.review_cost`, `comment_tax`, `rework_loops`, `time_to_first_review`, `pr_size`, `thread_label_disclosure`, `jira.waiting_time_decomposition`, `worklog_cross_check`, `conformance`, `point_churn`, `carry_over`, `rework`, plus exclusive helpers (1,727 lines net) |
| trend and lab read engine blocks | `71fe297`, `62cffbf` | `trend.trend` takes a `blocks(names, window)` provider (route backs it with `rust_compute.metrics`, repo-scoped); `simulation.calibrate` takes the same provider for its historical `cycle_time`/`flow_efficiency`; `/api/insights` + `/api/simulate` replace the Python `refinement_cost`/`stability` calls with one `rust_compute.metrics(["refinement_cost","stability"])`; deleted `rules.cycle_time`, `flow_efficiency`, `_within`, `jira.refinement_cost`, `stability`, `_note`, `_is_completed`, `_median` |

`jira.sprint_delivery` stayed: `jira.sprints` (used by tickets and query facts)
still calls it; `jira.sprint_outcomes` stayed (used by tickets, trend,
forecast, before_after, digest); `analysis.stability.payload` stayed as the
kept view; `rules._CourtPass`/`_episodes`/time_to_merge stayed (kept tests and
the stability view call them). `tests/test_no_python_blocks.py` pins the deleted
block names; `tests/test_rust_stability.py` now checks `trend()` against
recorded goldens and the engine-backed provider.

### Goldens (recorded from the Python oracles before deletion)

`tests/support/golden/` (3,172 lines): `README.md` documents provenance,
normalisation (interning int/float equality, clock fields, snapshot-age KPI)
and the digest format; `large_store.json` (court dump, identities, 17 blocks,
insights bodies for 28/1882 × team/person and caps, ticket page, repo scope);
`small_store.json` (insights bodies, repo scope, caps, PR-only and slow
stores); `query_samples.json` (all ten sample blocks at 28/1882 and the three
ported document envelopes); `small_parity.json` (queues, delivery, aging,
stability, portfolio, batch/digest bodies, tickets, trend series). Every parity
test compares the extension against these; no golden was recorded from the
engine.

### End state

* `analysis/` 24,649 → 22,137 lines; `server/` 15,335 → 15,162; total
  **39,984 → 37,299 (−2,685)**. `tests/support/` Python 5,388 → 2,037 lines
  (+3,172 golden lines, net −179 lines).
* Worktree suite (bare, no `data/`): **2,610 passed / 36 skipped / 840
  subtests** (entry baseline 2,911 / 48 / 922; main-with-data reference
  2,933 / 26 / 964). `cargo test --release` 58 unchanged (Rust untouched),
  scrape 126, identifier guard 2, parity gate **122 matched twice**, baseline
  byte-identical.
* Trend/lab timings on the 720-PR generated store, cold/warm:
  `/api/trend?days=1882&bucket=week` 353→361 / 15.4→15.1 ms; days=28 21→22 /
  14.8→14.2 ms; days=1882 cycle_median 40→281 / 16.8→15.5 ms (269 bucket
  provider calls on cold); `/api/simulate?days=1882` 306→276 / 1.7→1.8 ms.
  The route's existing warm cache is unchanged; no new Rust API was added.
* Self-review exposed a pre-existing divergence outside the old parity
  surface: on the 720-PR store a repo-scoped insights **body** at days=28
  differed from the retired reference. Re-checked against the pre-deletion
  oracle it was two engine bugs, both fixed: `review_cost`'s terminal fallback
  treated a 0.0 median as measured (`max(1.0, 0.0)` → 1 h) where Python's
  `or DEFAULT_ROUND_HOURS` falls back to 24 h, cascading through the
  suggestions; and the worklog suggestion title omitted the `×` in
  `(0.2×)`. With both fixed the body equals the old reference on all 4 repos
  × 28/1882 × team/person, and those 16 repo-scoped bodies are pinned in
  `tests/support/golden/large_store.json`. The parity clock fix (`8583c00`)
  drops the hygiene snapshot-age KPI from the baseline (same fix as main's
  `cd0829b`).

## 9. Follow-up: Python→Rust rewiring sweep 2 (branch `py-rewire2`)

Seven commits from `v0.67.0` (`c1654c9`), gates on every commit: worktree
suite, parity gate **122 matched twice** (baseline byte-identical), large
fixture (9/40, goldens unchanged), `cargo test --release`, clippy 0, scrape
126, identifier guard 2, reference/large court dumps byte-identical, body
oracle 0 diffs.

| commit | change | measured |
|---|---|---|
| `55f48e6` | `/api/queues` legend folded into `queues(legend=True)` from the cached ticket layer; route drops the Python Jira adapter | 720-PR store cold/warm: queues days=28 **422.0→368.8** / 13.66→13.80 ms; days=1882 **483.0→425.6** / 65.98→62.62; repo **420.6→412.4** / 10.36→8.62; level=queue **436.0→380.2** / 23.77→27.48; ref store 340.7→326.8 / 7.68→2.54 (days=1882 349.7→346.8 / 18.15→21.85) |
| `a17cb4e` | aging thresholds from the batched `aging` block with `mode` passed through; Python `rule_thresholds`/route cache deleted; metrics loads only the stores its names read | `/api/aging` fixed days=28 **441.9→366.2** / 1.28→2.78 ms; repo days=28 **424.6→406.3** / 4.16→1.30; repo+fixed 1882 **424.9→407.4** / 6.05→1.68; default days=28 410.7→401.8 / 2.39→2.62 |
| `1bd82da` | `Handle::sprint_outcomes` (memberships/outcomes/boundaries/first delivery, compact); sprint detail reuses the fetched lens and facts; forecast/digest/query/trend/before_after rewired; Python `jira.sprints`/`sprint_delivery`/`sprint_outcomes` deleted (`jira.py` −944 lines) | `/api/sprint/26` cold 515.7→522.0, warm 1.80→3.24 ms (route cache; within spread); `/api/digest/sprint/26` 519.3→524.7 / 4.94→2.16; `/api/digest/sprints` 1882 422.7→429.5 / 13.55→14.05, 28 419.9→430.0 / 4.97→6.46 |
| `5ccc9eb` | `simulation.calibrate` takes the adapter's sizes/bots (routes pass them); `rules.load_pr_sizes`/`load_bots` deleted, size loader moved to `tests/support/court_fixture.py`, health reads `ballcourt.load_bots`; `_stack_depth` kept on the in-memory stack DAG | no DuckDB reads for sizes/bots in the lab |
| `ce3dc6f` | `Handle::pr_size_distribution` ported (`rules.rs`) for `/api/pr-size` and the query histogram; Python function/helpers deleted; recorded golden + Rust tests | `/api/pr-size` 449.5→448.9 cold, 2.45→5.24 ms warm (cache-hit spread); tighter caps **583.7→446.1** cold, 2.26→4.68 warm |
| `310a4b9` | removed unused `analysis.__init__` `queue_series` re-export; `ballcourt.queue_series` kept (11 test + bench callers; the sweep's "no caller" was wrong); fresh single-occurrence `pub` scan 0 | — |
| `266ff21` | corrected `simulation.calibrate` and query-histogram docstrings after the move | — |

**Kept**: calendar metadata stays on `analysis.calendar` — a trial through the
extension's `calendar_info()`/`calendar_summary()` matched the answers but the
handle open made cold `/api/calendar` 248.2→319.7 ms and `/api/health`
287.1→350.9 ms (warm 1.12→1.05 / 33.09→43.13), so the Python loader remains
(it is also the calendar reference the shim/tests use). The view helpers
(`ballcourt.ticket_maps`/`primary_ticket`/`review_round_events`/
`holder_attribution`/`phase_of`/`phase_cohort`/`pr_cycle_cohort`,
`jira.story_yield`) are pure in-memory helpers over the Python adapters; kept
rather than adding per-request PyO3 round-trips for microsecond work.

**New handle interfaces**: `queues(..., legend=false)`;
`metrics(..., mode=null)`; `sprint_outcomes(repo=null)`;
`pr_size_distribution(window=null, days=null, repo=null, caps=null)` — all
reuse the handle's cached court/Jira/calendar and the once-loaded PR-size map,
and the query session caches the sprint lens and size distribution per window.
`analysis/` **22,137 → 20,895** and `server/` **15,162 → 15,250** (total
**37,299 → 36,145**, −1,154); Rust **32,167 → 33,358** (+1,191), tests
70 → 77; worktree suite **2,613 passed / 36 skipped / 858 subtests**.
