# Architecture review: the Rust analysis engine

A fresh-eyes review of `rust/msp-insights` (+ `rust/msp-insights-py`) at
`v0.64.0` (`9d5dd61`), done in a private worktree on 2026-12-26/27. The engine
was built release-mode (`MSP_DUCKDB_DIR=…`, `build.sh` into `/tmp` so the shared
venv was not touched), `cargo test --release` was run (52 passed), clippy was
run, and timings were taken on the reference store that lives on this box
(2,758 PRs / 34,721 intervals / 85,895 events) through the CLI, the extension
directly, and a temporary local server. Identifiers from that store are not
repeated here.

## 1. Verdict

The architecture is **sound in its main choices and unsound in one duplicated
seam**: Rust owns one loaded court, a shared substrate, typed folds and a
pushing row cap; Python owns the views, the query DSL and the policy lab; the
PyO3 boundary is coarse and real work runs with the GIL released. The 33.5k
lines are **not** the price of the ~3k Python lines that were deleted: the Rust
engine re-implements roughly **11–12k lines of Python analysis logic** (31
blocks, the 22-key insights body, the rule layer, delivery/aging/sprints/
stability/query samples), while the Python implementations were kept as the
oracle in `tests/support/` and in the reference paths of `analysis/` (4,126
lines in three moved reference files alone, plus the surviving blocks in
`analysis/rules.py`). Measured against the logic it replaces, Rust is **~2.2x
the reference's total lines and ~2.6x its code lines**, which is a normal tax
for explicit types, hand-built JSON and its own ORM-free DuckDB FFI. Of the 33,343 lines: 28,792 are non-test code, 1,521
are test bodies, 1,778 comments/doc and 1,252 blank; 25,804 code lines are the
engine itself, 2,073 the PyO3 seam, 915 the CLI/guard. Some **2–3k lines
(6–9%) are genuine duplication or slop** that can go without losing a feature,
and another 1–2k are possible with a derive-based row schema. The two real
design debts are (a) **every metric row is encoded twice** — a value path still
used by the batched `metrics()` endpoints and a streamed/emit path used only by
`/api/insights` — and (b) **the ticket layer is loaded and modelled twice**
(`jira::load` in Rust and `jira_adapter::load` → Python `rust_jira.build`),
which also costs a duplicate cold scan/parse on routes that touch both. This is
a defensible 28–30k-line design, not a design that should have been 12k; the
"30k for 3k" framing is a scope illusion, but the port was finished before the
row pipeline replaced the old row builders, and that is where the avoidable
weight is.

## 2. Size accounting

All numbers are `wc -l`-equivalent on `rust/msp-insights/src/*.rs` (31,706) +
`rust/msp-insights-py/src/lib.rs` (1,637) = **33,343 lines in 42 files** (41
files in the engine crate, including `main.rs` and `lib.rs`). "Code" is
non-blank, non-comment, non-test lines; "test" is every line from the top-level
`#[cfg(test)]` module to end of file (test comments/blanks included).

| module group | files | total | code | comments | blank | test | role | replaced Python (reference lines) |
|---|---|---:|---:|---:|---:|---:|---|---|
| Court load, calendar, store read | `duck` `load` `model` `calendar` `sources` `threads` | 3,489 | 2,927 | 223 | 181 | 158 | DuckDB C API, timeline state machine, interval model, business-hours day table, interning | ~1,275 (`court_fixture.load/_timeline/_state_after/...` 662, `analysis.calendar.Calendar` 548, threads 35) → **2.3x code** |
| Shared substrate + per-PR pass | `substrate` `facts` `prpass` `cycle` | 1,268 | 982 | 120 | 65 | 101 | one walk over intervals/stories, once-per-request memos, fused PR event scan, story cycle | ~738 (`_PrFacts`/`_CourtPass`/`_build_episodes`/`_cycle`/gaps) → **1.3x code** |
| PR metric folds + row pipeline + JSON | `blocks` `rules` `survival` `rowpipe` `metrics` `json` | 6,081 | 4,537 | 325 | 291 | 928 | the PR-family blocks, selection keys, bounded sinks, streaming encoder, Python rounding | ~1,311 (`rules.py` blocks + three `insights_reference` blocks) → **3.5x code** |
| Jira/ticket layer + story folds | `jira` `wtd` `worklog` `sprint` `sprint_lens` `sprint_portfolio` `stability` `yield_block` | 7,135 | 6,575 | 275 | 237 | 48 | ticket load/scope, 12 story/ticket blocks, sprint lens + portfolio | ~2,400 (`analysis.jira` metrics + `sprints`) → **2.7x code** |
| Delivery, queues, blocking, sentinels, aging, stack, samples | `delivery` `queues` `blocking` `sentinels` `aging` `stack` `legend` `query_samples` | 7,965 | 7,296 | 340 | 244 | 85 | 7 payloads + query-sample emitters + aging thresholds | ~4,300 (`ballcourt` views, aging, stack, query emitters, reference sentinels) → **1.7x code** |
| Rules layer + body assembly + batch | `insights` `suggestions` `payload` `batch` | 3,973 | 3,487 | 195 | 117 | 174 | metrics ordering, 35 suggestion rules, body writer, batched dispatch | ~1,752 (`insights_reference.templates/insights/rank/at_stake/cap_drill_down/...`) → **2.0x code** |
| **Engine subtotal** | 36 | **29,911** | **25,804** | 1,478 | 1,135 | 1,462 | | **~11.8k reference lines → 2.2x lines / ~2.6x code** |
| PyO3 seam | `pyapi.rs` + `msp-insights-py/src/lib.rs` + `jira_adapter.rs` | 2,388 | 2,073 | 230 | 85 | 0 | 39 methods on one handle, 7 column-query structs, ticket adapter columns | new code (Python side adds ~1.9k adapter lines in `server/rust_*.py`) |
| CLI + guard | `main` `guard` `lib` | 1,044 | 915 | 70 | 32 | 27 | debug CLI, `--block`/`--blocks`, panic boundary | new code |
| **Total** | **42** | **33,343** | **28,792** | **1,778** | **1,252** | **1,521** | | |

Largest single modules: `suggestions.rs` 2,000 (35 rules, Python `templates`
is 1,196 = 1.7x), `delivery.rs` 1,978, `rowpipe.rs` 1,796 (471 test),
`sprint.rs` 1,777, `rules.rs` 1,719, `aging.rs` 1,665, seam `lib.rs` 1,637
(39 `#[pymethods]`), `blocks.rs` 1,454, `jira.rs` 1,449, `sprint_lens.rs` 1,332.

What inflates Rust relative to the Python, in order of contribution:

1. **The duplicated row encoders.** ~1,486 lines of value-path row builders +
   wrappers and ~1,379 lines of `*_streamed`/`*_emit` builders coexist across
   12 block modules (see §3.1). The folds and block numbers are shared; the
   row field lists are written twice.
2. **Hand-built JSON.** `jobject()` 210, `jstr(` 401, `jopt_*` 258,
   `Json::from` 1,177, `.set(` 2,199 in production code, and **zero**
   `#[derive(Serialize)]` in the whole crate. Python builds a dict with one
   literal; Rust spells the same field three to six lines at a time. The 27
   row schemas and ~10 payload schemas are the bulk of the 28.8k code lines.
3. **Explicit typed folds.** `sprint_lens` 1,332 vs `jira.sprints` 526;
   `blocks/rules/survival` folds + `rowpipe` vs `rules.py` blocks. Typed structs,
   `Option` handling and `pyr` calls cost lines; that is the expected tax.
4. **Seam + CLI + tests.** 2,073 seam code + 915 CLI/guard + 1,521 test lines
   = 4,509 lines (13.5% of the tree) that have no Python-engine counterpart.
5. **One-off helpers that were re-invented per module**: a hand-rolled YAML
   subset parser (~190 lines), a hand-rolled canonical JSON/SHA-256 encoder for
   `calendar_id` (~100), a hand-formatted Python key for the policy-lab path
   (~60), and five copies of median/percentile/share helpers (see §3.4).

The deletion ledger is the other half of the size story: the shipped Python
went from ~28k analysis lines to 25,010 (`analysis/`) + 15,186 (`server/`) by
deleting ~3k lines (loaders, the state machine, vocabulary) and **moving** 4,126
lines into `tests/support/` (`insights_reference.py` 2,710, `court_fixture.py`
1,106, `aging_reference.py` 310), while reference blocks remain in
`analysis/rules.py` etc. for reference-mode callers. So the honest denominator
for "what did Rust replace in production" is ~12k lines of analysis logic, not
the 3k deletion line.

## 3. Duplication & missing abstraction

Ranked by lines saved × safety; each has a concrete shared component to build.

### 3.1 Two live encodings of every metric row (largest)

* **Where:** `blocks.rs:270/312` (`tfr_rows` / `time_to_first_review_emit`),
  `blocks.rs:583/619` (`review_rows` / `reviewer_responsiveness_streamed`),
  `blocks.rs:1050/1157` (`flow_rows` / `flow_efficiency_emit`);
  `rules.rs:232/261`, `413/437`, `589/615`, `912/935`, `1250/1283`,
  `1597/1651` (six metrics); `sprint.rs:719/775`, `1145/1211`, `1516/1614`;
  `jira.rs:541/573`; `delivery.rs:1478/1524`; `survival.rs:427/440`;
  `sentinels.rs:474/523`; `wtd.rs:526/564`; `worklog.rs:430/468`;
  `stack.rs:720/760`. Also `blocks.rs:34` `pr_row` / `rowpipe.rs:930`
  `pr_label` / `KeptBody::Pr` restate the same common row prefix three times,
  and `KeptRow::write` (rowpipe.rs:738) and `KeptRow::to_json`
  (rowpipe.rs:825) encode the same body twice; `RowSet::write`
  (rowpipe.rs:1252) and `RowSet::to_json` (rowpipe.rs:1291) do it again.
* **What repeats:** each block builds a full list of
  `Vec<(String, Json)>`/`Json` rows on the value path (used by `batch::metrics`
  and therefore the digest routes, plus `--block`/`--blocks`) and separately
  builds `rowpipe::Item`/`fields` + a `RowSet` on the streamed path (used by
  `insights::metrics` → `/api/insights`). Both are live production paths, not
  one oracle plus one live path. The drift risk is already visible: the
  streamed `flow_efficiency_emit` removes `rows`, so `insights::metrics` had to
  add `blocks::flow_excess` (blocks.rs:1114–1140) to recompute what the rule
  used to sum from the value rows.
* **Proposal:** one row definition per metric. Keep the fold + aggregate block
  numbers and the push/sink shape (it buys 205 MB vs 300 MB peak; see §5), but
  define the row once as a typed row (per-metric struct or one `Row` enum with
  `Pr`/`Story`/`Thread` variants) with a single encoder to `Json` and a single
  streaming encoder to `Out<W>`. Producers emit that row into either:
  (a) `RowSet::feed` for capped streaming in `/api/insights`, or (b) a
  `Collect` sink with no cap for `batch::metrics`/`--block` (batch views really
  do use all rows — e.g. `digest.flow` filters `cycle["rows"]` on `merged`,
  `digest.reviews` filters `pr_size["rows"]` on `large`, so do **not** cap the
  batch path without auditing those consumers). Delete the `*_rows` builders
  and the value wrappers (`time_to_first_review`, `cycle_time`, etc.) once the
  collect sink gives the same `Json`.
* **Saved:** ~850–1,000 lines of duplicated row builders/wrappers plus
  ~150 lines of `write`/`to_json` duplication. **Risk:** medium — row bytes are
  pinned by the large fixture, the 31 block diffs and the parity baseline; the
  order/tiebreak rules already have 10 unit tests in `rowpipe.rs`.
* **Bonus over-abstraction:** `rowpipe.rs` (1,125 prod code lines) also carries
  a `Sink` trait and `Flow`/`wants_all` that are never used polymorphically
  (`wants_all` is `#[allow(dead_code)]` at rowpipe.rs:53; `RowSet::feed` just
  calls its three concrete sinks; the count sink always returns `Continue`,
  so the scan can never stop early), an `Item`/`KeptRow` pair of parallel body
  enums (`ItemBody`/`KeptBody`, `Scalar`/`OwnedScalar`) and an 80-variant
  `FieldId` enum plus hand-written `key()` table (rowpipe.rs:224–390). Merge
  `Item` into the owned row type and delete the unused trait layer (~250–400
  lines, medium risk, same gates).

### 3.2 The ticket layer is loaded and modelled twice

* **Where:** `jira.rs:197–410` (`jira::load`: 3 SQL reads, parses attributes
  into `StoryEvent`/`Story`/`SprintRow`, builds `prs_by_key`), vs
  `jira_adapter.rs:89–237` (`jira_adapter::load`: the same 3 reads with raw
  attribute JSON, own `AdapterStory`/`AdapterEvent` types), serialized by
  `jira_adapter.rs:244–360` (`to_json` builds 30+ parallel column arrays by
  hand), then rebuilt in Python by `server/rust_jira.py:65+`
  (`json.loads` per story and per event). The extension's `Handle::inputs`
  (py `lib.rs:188`) calls `self.jira()` → `jira::load`, while
  `server/rust_tickets.py:191-193` calls `handle.jira_adapter()`; both open
  their own DuckDB connection (py `lib.rs:220`, `671`) and both scan the same
  `objects`/`events`/`event_objects` rows. `jira_adapter(False)` (used for
  `store_gaps`) scans the objects again.
* **What repeats:** STORY/EPIC/SPRINT projection, sprint-link ordering, event
  join/reply filtering, attribute parsing, story↔PR key join, and the column
  schema (Rust struct fields → `to_json` keys → Python dict keys → rebuilt
  Python objects). `rust_court.py`/`rust_jira.py` are a second full object
  model mirroring `model.rs`/`jira.rs` across the seam.
* **Proposal:** one loader (`ticket::load(db, court, want_raw_attributes)` or
  build `JiraData` from the adapter's rows) so there is one SQL scan and one
  attribute parse per store version. Let the adapter be a projection of the
  loaded model (or cache the adapter `Json` in `Handle`), not a second loader.
  Longer term, views that only need a few fields should ask the extension for
  those fields instead of rebuilding 37k Python story-event dicts.
* **Saved:** ~200–300 Rust lines now, ~250–350 more if `to_json` is generated
  from the same schema; **and ~130–190 ms of cold request time** on any route
  that reads both the extension's Jira and the adapter (`jira_adapter(True)`
  cold measured 139 ms; first `metrics` cold 194 ms on a fresh handle).
  **Risk:** medium — the Python adapters and `tests/test_rust_tickets.py`,
  `tests/test_rust_large_fixture.py` pin the exact shapes.

### 3.3 The PyO3 handle repeats its validation and context resolution

* **Where:** `msp-insights-py/src/lib.rs` is a 1,637-line god module with 39
  `#[pymethods]`. The same "unknown repo" check block appears **11 times**
  (lines 585, 891, 940, 1010, 1079, 1164, 1252, 1310, 1391, 1470; the message
  must byte-match Python's 400 text), the same scoped-court/scoped-jira
  resolution appears **7 times** (`let scoped = repo.as_deref().map(...)`),
  and the window resolution (`window.or_else(first story → window_for)`) is
  copied in `sprints`, `sprint_portfolio`, `aging`, `stability`, `metrics`,
  `query_samples` and `insights` with two variants (first interval vs first
  story). Each is ~10–20 lines; ~250–300 lines of pure preamble.
* **Proposal:** a private `Context { court: Arc<Court>, data: Arc<JiraData>,
  window: (i64,i64) }` and `Handle::context(&self, window, days, repo,
  need_jira, need_inputs) -> Result<Context>` plus `Handle::check_repo(repo)`.
  One place builds the error text; one place resolves the window; one place
  locks/borrows the Arc caches.
* **Saved:** ~220–280 lines, plus one fewer place to let the 400 text drift.
  **Risk:** low–medium — error precedence (`ValueError` vs `RuntimeError`,
  validation before opening the store) is tested by `test_rust_routes.py`,
  `test_rust_failure_modes.py` and the delivery/aging error tests.

### 3.4 Repeated small layers: stats, JSON accessors, constants

* **Stats:** `metrics.rs:103–152` has `median`, `median_digits`,
  `percentile_digits` (nearest-rank `ceil(q n)-1`), `percentile`, `p90`;
  `aging.rs:65` has its own `percentile` (round-index `round(q(n-1))`);
  `queues.rs:49–90` re-implements `court_median` (identical to
  `metrics::median`), `court_p90` (identical to `sentinels::court_p90`),
  `plain_mean` (uncompensated `iter().sum()`, unlike `sentinels::mean`'s
  compensated `py_sum`); `sentinels.rs:36–60` re-implements `court_p90`,
  `mean`, `max_rounded`; `stability.rs:188` has a third unrounded `median`;
  `jira.rs:423` and `sprint_lens.rs:48` both define the identical `share`;
  `queues.rs:92` and `metrics.rs:160` both define `iso_opt` (different return
  types). ~150 lines of duplicated rank-committed arithmetic with **different
  rounding variants that are easy to mix up**.
* **JSON access:** `aging.rs:662–677` (`read_f64`/`read_bool`/`read_str`),
  `delivery.rs:164–175` (`read_f64`/`read_bool`), `sprint_lens.rs:1330`
  (`read_bool`), `jira.rs:1124–1135` (`field_f64`/`field_str`/`field_i64`),
  `insights.rs:38–72` (`at`/`num`/`int`/`text`/`flag`/`list`/`num_or`), and
  `row_get`/`row_float`/`row_str` in `blocks.rs:57–75`. `insights`' versions
  are the ones other modules should use; today only 4 modules do.
* **Constants:** 26 constant names are defined in 2–4 modules with the same
  literal: `BUSINESS_HOURS_PER_DAY` ×4, `TARGET_CYCLE_HOURS` ×4,
  `TARGET_FIRST_REVIEW_HOURS` ×3, `TOUCH_HOURS`/`ACTIVE_PHASES` ×3,
  `PARENT_KEY_SHARE`/`PARENT_KEY_MIN_PRS` ×2, `CARRY_OVER_SHARE_TARGET` ×3,
  `SENTINEL_TAIL_HOURS`/`SENTINEL_WAIT_DEFINITION` ×2, `WORKLOG_*` ×2,
  `POINT_CHURN_SHARE_TARGET` ×2, `REVIEW_ROUND_CAP_TARGET` ×2,
  `WAITING_WEEK_HOURS` ×2, `MAX_STACK_DEPTH` ×2, `SYNTHETIC` ×2, etc.
  `payload.rs:276–291` additionally hard-codes the same target numbers as
  literals in the `targets` block. A drift in one copy silently makes two
  surfaces disagree about the same user-visible threshold.
* **Proposal:** `stats.rs` exporting named variants (`nearest_rank_ceil`,
  `nearest_rank_round`, `median_rounded2`, `median_raw`, `mean_compensated`,
  `mean_plain`, `max_rounded`, `share`) — names that force the caller to pick
  the Python semantics; put accessors in `json.rs` and constants in `model.rs`
  (or a `thresholds` module), and replace `payload.rs`'s literals with the
  constants.
* **Saved:** ~150–200 lines and a real class of drift. **Risk:** low — keep
  each distinct rounding/compensation variant, prove with the existing parity
  fixtures plus table tests.

### 3.5 Hand-rolled YAML and CPython canonical encoders

* **Where:** `calendar.rs:188–456` (flow mappings, list splitting, Easter
  date, window parsing, a 183-line line-oriented YAML subset parser) and
  `calendar.rs:121–156` + `521–610` (`json_string` hand-written CPython
  `json.dumps` escaping + `calendar_id` string-concatenated sorted-key JSON +
  SHA-256); `payload.rs:65–119` (a second CPython repr encoder for the
  policy-lab path: `py_datetime`, `[mtime,size]` string formatting, SHA-256
  truncation).
* **Why it's a risk:** valid YAML outside the committed subset (block-style
  vacation lists, quoted values containing `#` or `,`, nested flow maps) is
  either silently ignored or mis-parsed — the parser ignores unknown indented
  keys inside a section, and `parse_list`/`flow_fields` split on commas without
  a quote-aware scanner. The two "Python string format" encoders (calendar
  fingerprint, advice path) are cross-language contracts with zero Rust-side
  tests; a change to Python's `repr`/`json.dumps` whitespace silently breaks
  the artefact key and every `/api/insights` request 503s.
* **Proposal:** replace the YAML subset with a small well-tested YAML parser
  (or at least add Rust unit tests for every supported form and every refusal);
  keep the canonical encoders but put them behind table-driven tests with
  golden hashes and share the CPython-escaped-string helper.
* **Saved:** not a savings item (unless replacing ~190 lines with a crate);
  this is a **risk** item. **Risk of touching:** medium; do it with golden
  fixtures. Add `--check-calendar` (already a CLI mode) to CI as a Rust test.

### 3.6 Column schema is written four times

* **Where:** Rust struct declarations `pyapi.rs:16–46, 151–178, 241–263,
  327–335`; row filling in `pyapi.rs:66–149, 192–239, 268–325, 337–377`;
  dict wiring in `msp-insights-py/src/lib.rs:351–482` (pr/interval/event/
  holder rows) and `jira_adapter.rs:244–360`; Python readers in
  `server/rust_court.py:100+`, `server/rust_tickets.py`, `server/rust_jira.py`.
  ~100 columns total. All names are bare string literals on both sides of the
  FFI; a rename is a runtime `KeyError` on first read (the previous review hit
  this with `story_row`/`jira_adapter` shape drift).
* **Proposal:** define the columns once in Rust (one `ColumnSpec` table or a
  `columns!` macro that derives the struct, the `PyDict` insertion and a Rust
  test that dumps the names), and have the Python adapters read through one
  schema module/namedtuple. A macro emitting `dict.set_item` for each field
  removes ~150 lines of wiring and the copy-paste error class. If willing to
  accept object-per-row crossing for the small adapter (not the 45k events),
  serde + `pythonize` on the structs removes the parallel-array code entirely.
* **Saved:** ~200–300 lines Rust (+ ~200 Python), **risk** medium (wire contract
  is pinned by `tests/test_rust_data.py`, `test_rust_tickets.py`, the large
  fixture).

### 3.7 Dead / vestigial code

* `payload.rs:122–158` `load_ordered` parses `Value` then `convert()` deep-clones
  it into the same type (`Value` with `preserve_order` already keeps order);
  remove `convert` and parse `Json` directly (**~20 lines + one clone of the
  ~3 KB artefact**).
* `blocks.rs:384` `pub fn _unused` ("suppress unused warnings") — delete.
* `json.rs:68` `to_bytes` is only used by tests/main; `rowpipe::RowSet::to_json`
  exists mostly for tests and `--block insights`; if 3.1 lands, keep one.
* `insights.rs:122–156`: `MSP_BUILD_TIMING` env lookup is repeated in a macro
  for all ~30 metrics and opens/eprintlns inside the production path; one
  `fn timed`/`bool` captured once removes ~40 lines and repeated syscalls.
* `main.rs:299–520` re-implements the dispatch table of `batch::NAMES`/
  `insights::metrics` in a ~220-line match; several blocks are called with
  slightly different ad-hoc setup than the batch path. Factor a single
  `dispatch_block(name, ...)` or at least share the match via a helper:
  **~80–120 lines**, risk low.
* `#[allow(clippy::too_many_arguments)]` ×10 hides functions with 8–11
  arguments (`rowpipe::feed_pr_ordered`, `payload::write_body`, etc.);
  grouping a `RowSpec`/`BodyCtx` would help both clippy and call sites.
* `#[allow(dead_code)]` ×5, including `wants_all`; clippy reports **97 warnings
  in the lib** (102 lines across lib+test): `explicit_into_iter_loop` 16,
  `needless_borrow` 15, unused imports/variables, `match_like_matches_macro`,
  etc. Cheap cleanup, and making `cargo clippy -D warnings` a CI gate stops
  the next round. (Not all are mechanical: the 3 `partial_cmp(...).unwrap()`
  sorts in `delivery.rs:77`, `sprint.rs:327`, `main.rs:521` are real NaN-panic
  sites.)

### 3.8 What is *over*-abstracted

`rowpipe.rs` is the one place where the machinery is heavier than the problem
until you look at the memory numbers: 1,125 prod lines of generic `Sink`/
`Scope`/`Order`/`SortTerm`/`FieldId`/`Item`/`KeptRow`/`OwnedScalar` types to
serve 27 known metrics, where each metric still hand-populates a 60-variant
`FieldId` list. The `Sink` trait has one implementation per concrete field in
`RowSet` and is never used as a trait object; `Order::Ranked` vs `Tuple` vs
`Drill` covers three sort shapes. If keeping the push pipeline (recommended:
it saves ~95 MB peak on a full body), collapse `Item`/`KeptRow` into one owned
row built directly by the producer (the producer already owns or borrows the
PR/thread) and replace `FieldId`+`Scalar` lists with a small per-row struct or
a `Row` enum; the `feed`/`TopK`/`RowSet` selection logic (~250 lines) is the
part worth keeping. No other module is over-abstracted: `json.rs`'s builders
are thin, `Substrate` is a plain struct of shared refs/memos, and the
`DeliveryConsumer` trait in `delivery.rs:480` has exactly two implementors and
is a clean way to share the walk between the page, `delivery_list` and
`stale_prs`.

## 4. Rust patterns

Counts are over `msp-insights/src` + `msp-insights-py/src` (production = before
the top-level `#[cfg(test)]` module; test counts in parentheses):

| pattern | prod | test | note |
|---|---:|---:|---|
| `.clone()` | 621 | 7 | high; mostly owned `String` row fields and `&'static str`→`String` |
| `.to_string()` / `format!` | 263 / 286 | 4 / 17 | a lot of `format!` in row id/labels, Python rounding, errors |
| `.unwrap()` / `.expect(` | 39 / 3 | 68 / 3 | see below |
| `unsafe` | 9 | 0 | all in `duck.rs` |
| `Result<` | 111 | 0 | all `Result<T, String>` plus two small refusal structs |
| `serde_json::Value` (prod) | 83 | — | `Json` alias used pervasively |
| `#[derive(Serialize/Deserialize)]` | **0** | 0 | `serde` derive feature is enabled in Cargo.toml but unused |
| `jobject()` / `jstr(` / `jopt_*` / `Json::from` / `.set(` | 210 / 401 / 258 / 1,177 / 2,199 | — | hand-built JSON |
| `#[allow(dead_code)]` / `#[allow(clippy::too_many_arguments)]` | 5 / 10 | — | |
| `fn` / `pub fn` (prod) | 788 / 207 | | 143 structs, 15 enums |
| clippy warnings (lib) | **97** | | 102 warning lines incl. test build |

**Idiomatic and good.**

* Ownership is mostly deliberate: one owner for the flat interval vector with
  PRs holding `(start, len)` ranges and a sorted `order: Vec<u32>`; interned
  `&'static str` for closed-set interval fields; `Attributes` as a closed
  struct rather than a `Value` per event; borrow-first row items that only
  clone when retained.
* The GIL boundary is right: `Handle` is a plain `#[pyclass]` with interior
  `Mutex` caches, every query body is inside `py.detach(|| ...)`, and the
  `catch_unwind` guard (`guard.rs`, py `lib.rs:29–39`) turns a panic into a
  `RuntimeError` instead of a `PanicException` that `except Exception` would
  miss. Unit tests pin the guard. `panic = "abort"` is deliberately off.
* `duck.rs` is the right call: the crate ecosystem has no reader for storage
  version 999, so a 450-line transcribe of the DuckDB 2.0 C API with
  version-line check at `open()`/import, `Drop` for result/chunk/db, and a
  column-count check is proportionate. Unsafe is confined to 9 functions,
  `Val`/`Query` are safe wrappers, and `check_library_version` is tested.
* `Result<T,String>` at this scale is pragmatic for a port where every failure
  is a refusal message rendered to a 503; there is no error taxonomy to
  preserve and the Python seam maps `ValueError` vs `RuntimeError` at the
  boundary. It is not reusable-library idiom, but it is honest application
  code. Two structured exceptions (`aging::Refused`, `delivery::PageRefused`)
  show where structure is actually needed.
* `serde_json::Value` with `preserve_order` and `Out<W>` streaming is a good
  incremental step (writer measured faster than a bespoke encoder, no whole
  body tree in the CLI path).

**Risky / unidiomatic, in order.**

1. **No serde derives, everywhere.** `serde`'s derive feature is on, yet the
   crate hand-builds every row and payload with `jobject()`/`.set(...)`. That is
   both where LOC comes from and where field-name typos are only caught by
   parity tests. Start with the row structs (where the schema is fixed by the
   wire format and equality is by parsed value) and keep the hand builder for
   nested dynamic structures and the streaming `Out` writer.
2. **Panics in sort comparators and timestamps.** `delivery.rs:77`
   (`sort_by(|l, r| l.partial_cmp(r).unwrap())`), `sprint.rs:327`,
   `main.rs:521` will panic on a NaN hour (e.g. a corrupt timestamp/NaN
   pricing path) instead of ordering consistently; `metrics.rs:156/196`
   `Utc.timestamp_micros(...).single().unwrap()` panics on out-of-range
   timestamps from a malformed store; `duck.rs:323` panics inside the iterator
   on a column-count mismatch (caught at the boundary, but turns a corrupt
   store into a generic 503). The boundary guard means they don't crash the
   process, but they are avoidable.
3. **`Mutex::lock().unwrap()` ×11 in `Handle`.** A panic while a lock is held
   poisons it, and every later call panics again forever (503 until restart).
   Use `unwrap_or_else(|e| e.into_inner())` since the cached values are
   `Arc`/immutable after build.
4. **Closed attribute set, still string-keyed access.** `model.rs:135–165`
   provides `attr_str("to_status")`/`attr_i64`/`attr_bool` over a closed struct;
   there are 72 `attr_*` call sites with string literals and an
   `attribute_reads_are_a_closed_set` test to compensate for the compiler not
   checking them. Direct field access (or a typed enum key) would be shorter
   and faster; this is half-migrated typing.
5. **Timestamps/ids/hours are bare aliases.** `i64` microseconds (naive UTC
   convention packed through every layer), `String` object ids, `f64` hours,
   no newtypes. The naming convention (`_ts`, `_hours`, `_us`) is consistent,
   but unit mistakes are a runtime parity diff; a couple of newtypes
   (`Micros`, `PrObjectId`) would document the contract without a big rewrite.
   The JSON/ISO boundary (`metrics::iso` allocating a `String` per emitted
   timestamp, called from row builders and payloads) is the visible cost.
6. **`pyr` is format-and-parse by design.** `metrics.rs:16–25` calls
   `format!` + `parse` to reproduce Python's `round`; it is invoked per
   rounded float in folds and rows (and `hours_of` per interval is cached in
   `Interval::hours` to avoid its 100k calls). This is correct for parity and
   intentional, but it is a hidden constant-factor cost in every block.
7. **`main.rs` and `batch.rs` duplicate the metric dispatch**, and
   `insights::metrics` duplicates the body's ordering in a long sequence of
   `timed!` + `row_sets.insert` calls. Adding a metric means touching a fold,
   the value row builder, the emit builder, `batch::NAMES`, `main.rs`, and
   `insights::metrics` — 6 files for one metric. The row unification (§3.1)
   removes two of those; a small `MetricSpec` registry (name, batch fn, emit fn)
   would document the remaining 4, but the body order is the reference's order,
   so do not replace it with a map iteration.
8. **Module layering is acyclic and sensible**, `lib.rs` only declares modules
   (all `pub`, 39 of them; a few `pub(crate)` would be tidier, not important),
   `substrate` depends on `model`/`facts`/`cycle`, blocks depend on `substrate`,
   `insights` depends on blocks/rules, the seam depends on the lib. No cycles.
   `pyapi.rs` is not a god module; the Python `lib.rs` is (1,637 lines, 39
   methods, 10 repeated repo preambles — §3.3).
9. **Error text is part of the contract and lives in the seam.** The ten copies
   of the unknown-repo 400 message, the `MEGASPEED_*` env reads scattered in
   `insights::metrics`/`aging::thresholds_mode`/`main`/`py lib`, and the
   advice-key/calendar-id encoders mean changing one surface needs a sweep.
   Centralise the messages and env reads where the seam change is cheap.

## 5. Performance

Method: release build of the worktree (`cargo build --release` with fat LTO),
reference store, one quiet box (not CPU-pinned; ±5–10% run-to-run), CLI with
`--json --repeat 5 --timing` and `MSP_BUILD_TIMING=1`, `--blocks`/`--load`,
`resource.getrusage(RUSAGE_CHILDREN).ru_maxrss` for peak RSS; the PyO3
extension loaded via `PYTHONPATH` at `/tmp` (not the shared venv), timings from
`time.perf_counter` medians over 5 calls; a temporary `uvicorn` on localhost
for route timings. The Python baseline in `docs/port-status.md` was not
re-run; all comparisons below are Rust-only or rust-vs-rust unless noted.

### Where the time goes now

Court load (`--load`): **0.329–0.352 s**, peak **155 MB**.

| phase | s |
|---|---:|
| snapshot | 0.003 |
| people (`event_objects`) | 0.023 |
| threads (parse + links) | 0.034 |
| objects (PRs + commits) | 0.024 |
| bots | 0.001 |
| events (stream + parse + group) | 0.142 |
| timeline + business hours | 0.090 |
| interval order | 0.001 |
| open | 0.024 |
| **load** | **0.328** |

Warm `/api/insights` body (`--json --repeat 5`, days=1882, team):
**0.132–0.138 s** (min 132 ms). Cold process `--json`: **0.61 s** compute
(0.66 s process wall); `store inputs` (Jira + threads + sizes) **0.111–0.115 s**;
body `stream + emit` **0.134–0.144 s**. Peak RSS: `--json` **205 MB**;
`--load` **155 MB**.

Inside the body (`MSP_BUILD_TIMING=1`, ms at days=1882): reviewer_responsiveness
15.5, waiting_time_decomposition 14.1, aging thresholds 13.2, sentinel_queue
11.7, **fused PR pass (8 metrics) 11.5**, worklog 4.7, sprint_delivery 4.7,
comment_tax 4.0, stale_prs 3.9, stacked_cascade 3.3, yield 2.7, the eight
`*_emit` finishes 0.2–2.5 each, stability 1.2, everything else <1.2; templates
+ rank/at_stake/cap <0.2. The body's remaining time is JSON streaming and the
`Out` writer.

The value path (`--blocks`, which also builds shared substrate) is slower and
heavier per block because it builds full row lists: **194.6 ms** for 29 blocks
vs a 144 ms full body, and peak RSS **300 MB** vs **205 MB** for the whole
body. The streamed path is the difference: reviewer_responsiveness 28.9 ms
(value) → 15.5 ms (streamed); flow_efficiency 20.3 ms → ~2.5 ms finish (plus
its share of the 11.5 ms fused pass); comment_tax 19.0 → 4.0 ms; wtd 17.2 →
14.1; sentinel_queue 12.8 → 11.7. So **the push/cap pipeline is a real
optimisation (≈1.2–2x per block and ≈95 MB)** and should be kept; its cost is
that the value path remains for the digest batch.

### The PyO3 seam and the HTTP route

* `handle.insights(days=1882, level="team")` warm: **152–163 ms** through
  Python vs **132–138 ms** in the CLI: the boundary adds **~15–25 ms** (10–15%
  of a warm request). `json.loads` of the same 1.18 MB body is **7.2 ms** (C),
  and it has 68,852 JSON nodes. The path is Rust bytes → `serde_json::Value`
  → `pythonize` → Python dict; the two full traversals (bytes→Value, Value→
  dict) cost the remainder. `handle.metrics([...4 blocks...])` warm is
  **65.8–70.8 ms** (after inputs are warm), first `metrics` cold **193.7 ms**
  (Jira 3 queries + threads + sizes); `jira_adapter(True)` cold **138.7 ms**,
  `jira_adapter(False)` warm **24.0 ms** (it rescans); `pr_rows` warm 7–8 ms,
  `interval_rows` 16–19 ms, `event_rows` 20–21 ms, `delivery page` 29 ms warm.
* Local server, warm `/api/insights?days=1882&level=team`: **240 ms** wall over
  5 curl runs (first request **792 ms** cold). Component breakdown on the same
  handle: `handle.insights` ~163 ms + `store_conn` **14.5 ms** (the route opens
  a Python DuckDB connection every request even though only the missing-lab
  path uses it) + `JSONResponse` render **9.0 ms** + FastAPI/uvicorn/socket
  ~50 ms. Other routes on a fresh server (first call, includes lazy warm-up):
  delivery 51 ms, aging 68 ms, digest/flow 135 ms, digest/overview 602 ms,
  queues 937 ms, query catalog 21 ms (only insights was warmed before
  measurement, so the last three include their first build).
* The server-side seam code (`server/rust_compute.py` 972, `rust_court.py` 423,
  `rust_tickets.py` 311, `rust_jira.py` 182 = **1,888 Python lines**, not in
  the 33.5k count) is a second object model over the same data; that is the
  biggest *architectural* cost of the seam, not the 20 ms marshal.

### Query shape, scans, allocations

* Cold `/api/insights` runs ~14 SQL queries: court `load.rs` 8, `sources` 2,
  Jira 3, threads 1, sizes 1. A route that also materialises the Python
  adapters runs `jira_adapter`'s 3 queries and `threads`/`sizes` again in
  separate connections; each cache miss calls `Duckdb::open_read_only` (new
  connection). The DuckDB read itself was already a wash vs the Python client
  in the port's own README; the remaining duplicate is the second **event**
  scan/attribute parse in `jira::load` vs `jira_adapter::load` (§3.2).
* No O(n²) hotspot found in the hot path: 58 `sort_by` calls, all on cohorts
  of a few thousand at most; `rowpipe` row keeping is a bounded heap per
  scope; `drill`/wire keys are precomputed once per row; `Substrate` groups
  intervals once; `prpass` scans events once for eight PR metrics
  (11.5 ms vs ~55 ms sum of the standalone value folds). The `prpass` fused
  pass and `Court.order` are the two genuine algorithmic wins in the codebase.
* Unevenly optimised spots worth fixing:
  * **Quantile sorts repeat.** `aging::percentile` (aging.rs:65) copies and
    sorts the whole cohort on each of `p50`/`p85`/`p95`/`p75` calls from
    `entry` (aging.rs:77–108) — 3–4 full sorts of the same 2.3k values per
    entry. `metrics::median`/`percentile_digits` do the same per call. Sort
    once per cohort and index the quantiles: likely 2–5 ms of the 13 ms aging
    block, plus a few ms elsewhere.
  * **`Val::text()` clones every cell.** `duck.rs:107` returns `String` by
    cloning `Val::Text` (which `text_cell` already allocated via
    `from_utf8_lossy().into_owned()`), and `Query::Item` is a fresh `Vec<Val>`
    per row; every text column pays two allocations. Make `Val` borrow or
    expose `as_str()` and add a `query_into(vec)`/reused row buffer; the event
    and event_objects scans are the bulk of the 0.16 s read.
  * **Attribute JSON is parsed to `Value` then projected.**
    `load.rs:39–48` and `jira.rs:329` do `serde_json::from_str::<Value>` →
    `Attributes::from_value`; a direct `#[derive(Deserialize)]` (with the few
    coercions as custom deserializers) avoids the intermediate 235 B/node tree
    for 96k+ blobs. Modest CPU win and removes `from_value`/`bool_like` code.
  * **`handle.insights` bytes→Value→pythonize** (§5 above): for the HTTP route
    returning the Rust bytes as the response body (or letting Python
    `json.loads` once) avoids 20–30 ms per warm request; for routes that need
    a dict, have Rust return `bytes` and parse in C rather than pythonize node
    by node. `store_conn` should be opened lazily only when the artefact is
    missing (14.5 ms/request saved on every warm `/api/insights`).
  * `payload::load_ordered` has a redundant `convert` deep copy (§3.7).

**What to keep:** the substrate, the fused PR pass, the calendar day table
(8.9x in the port's own measurement), interval interning/one-owner order, the
drill-key decoration, and the push/cap row pipeline. **What to change:** the
seam return path, lazy `store_conn`, single ticket load, single-sort
percentiles, `Val` allocation, and the dual row path above.

### Not measured / limits

* Python-vs-Rust ratios were not re-measured here (the store and build are
  available, but the port's README numbers were not re-derived); all numbers
  above are Rust measurements.
* No isolated CPU pinning or cache-warmed first-request series for routes other
  than `/api/insights`.
* The 720-PR fixture is much smaller than the reference store; its runtime and
  memory are not representative.
* Policy-lab simulation, query API emitters, trend/forecast, ticket/epic views
  and the Python-side adapters were not benchmarked individually; they remain
  Python and outside this engine.

## 6. Test architecture

**Current shape:** 52 Rust `#[test]`s in 16 of 41 engine files (blocks 5, cycle
5, metrics 5, json 4, rowpipe 10, insights 3, survival 3, duck 3, guard 3,
facts 2, model 2, threads 2, worklog 2, delivery 1, rules 1, yield 1; the rest
0), ~2,000 test lines. The real correctness gate is Python: `tests/test_rust_*`
(13 files, 70 tests, 2,966 lines) driving the extension against the moved
Python reference, plus `tests/support/large_store_fixture.py` (404 lines wiring
a deterministic 720-PR / 400-story / ~9.4k-event store) comparing the court
dump field by field, all 17 batched blocks, the 22-key insights body, a repo
scope and a ticket page; plus `tools/parity_gate.sh` and its checked-in
baseline of canonical hashes for the whole HTTP surface (~122 read cases).

**Verdict:** the cross-engine parity harness is the right *correctness* tool
for a port and is unusually good (it found real divergences; the body oracle is
now genuinely independent of the engine — `test_the_python_body_is_not_a_delegate_to_the_engine`
pins it). But as a **Rust engine's test pyramid** it is upside down: `cargo
test` is green with zero coverage of the 25 modules that contain the complex
logic (`load`, `calendar`, `jira`, `sprint`, `sprint_lens`, `aging`,
`suggestions`, `queues`, `sentinels`, `stack`, `blocking`, `query_samples`),
and every failure requires building the `.so`, running pytest and diffing a
large JSON dict. The large-fixture body test is a single `assertEqual` on a
22-key, 27-metric dict, so a one-field regression prints a megabyte diff instead
of a path; the blocks test uses `subTest` and is better. The oracle files
(`insights_reference.py`, `court_fixture.py`, `aging_reference.py`, and the
reference blocks still in `analysis/rules.py`) are mutable test support with no
provenance marker: editing the reference and the Rust together turns the gate
green, which is the one failure mode a parity suite cannot detect.

**Concrete proposal (in order, all cheap):**

1. **Localise parity failures:** in `test_rust_large_fixture.py`, compare the
   body per top-level key and per metric with `subTest` (and point at the
   first differing row path using `semantic_diff`); a 30-line helper. Same for
   a small "per-block subtest + first differing row" in the dispatch tests.
2. **Add pure-Rust table tests for the 25 untested modules**, no DuckDB
   required. Highest value: `calendar.rs` (every supported YAML form, every
   refusal, Easter dates, holiday/vacation/override pricing, fast day-table vs
   the slow walk — turn `--check-calendar` into a `#[test]` over fixed spans),
   `load.rs` state machine (`_derive`/`_state_after`/`_phase_for`/`_facts` from
   in-memory `Event`/`Pr` inputs — a dozen hand-built cases mirroring the
   Python `court_fixture` cases), `metrics::pyr`/`py_sum`/`hours_of` golden
   vectors, `jira::normalize_stage`/`done_at`/`stability_counts`,
   `suggestions::templates` on 3–4 small metrics documents (the template layer
   is 1,820 lines and has zero Rust tests), `sprint::membership`/`done_at`/
   `carry`/`conformance` on literal stories, `sentinels`/`aging` bands. Even
   30–50 tests would catch most regressions in `cargo test` before the Python
   suite.
3. **Pin the oracle:** record a manifest of the reference files' blob hashes
   (or a `# generated from <sha>` header checked by a test) so an oracle edit
   is a visible deliberate act; keep the checked-in parity baseline as the
   second, independent pin.
4. **Cover the edge paths that are only on the real store:** a no-Jira store
   body, a malformed tenant calendar (both engines must agree on
   `calendar_error`/wall-clock vs refusal), a store with no threads, a
   repo-scoped `delivery`/`aging`/`queues` on the large fixture, and a
   populated sentinel path (the fixture already has sentinel verifications; a
   small explicit assertion that the sentinel rows are non-empty protects it).
5. Keep `cargo clippy` in CI (fix the 97 warnings or allow-list the deliberate
   ones) so the 10 `too_many_arguments` and vestigial `dead_code` don't grow.

## 7. LOC reduction roadmap

Ordered by (lines saved × safety) / effort. All estimates are net Rust LOC
including deleting dead helpers and their comments; none includes Python-side
changes except where noted.

| # | item | est. saved | effort | risk | gates |
|---|---|---:|---|---|---|
| 1 | **Row single-definition** (§3.1): delete value row builders/wrappers + dedupe `KeptRow`/`RowSet` write vs to_json; one collected sink serves `batch::metrics`/`--block` | 1,000–1,400 | M (2–3 d) | M | large fixture blocks + body, real-store block diffs, parity baseline (no output change) |
| 2 | **Rowpipe collapse** (§3.8): merge `Item`/`KeptRow` into one owned row, drop unused `Sink`/`Flow`/`wants_all`, simplify `FieldId`/`Scalar` where a typed row replaces it | 250–450 | M | M–H | rowpipe's 10 unit tests + gates in #1 |
| 3 | **PyO3 preamble helper** (§3.3): `check_repo` + `Context` resolver; dedupe 11 repo messages, 7 scope resolutions, 6 window resolutions | 220–280 | S–M (1 d) | L–M | route error-path tests, one-engine tests |
| 4 | **Single ticket loader / adapter** (§3.2): one scan/parse for `JiraData` and adapter columns; cache adapter columns in `Handle` | 200–300 Rust | M–H | M | tickets/large fixture column tests; also removes duplicate cold scan (~130–190 ms) |
| 5 | **Column schema macro/table** (§3.6): generate struct ↔ `PyDict` mapping from one declaration; one Rust test dumps keys | 200–300 Rust (+ ~200 Python) | M | M | `test_rust_data`, `test_rust_tickets`, large fixture |
| 6 | **Shared stats/json-access/consts** (§3.4): `stats.rs`, `json` accessors, move 26 constants + payload target literals | 150–200 | S (0.5–1 d) | L | table tests for each rounding variant; existing parity |
| 7 | **Dead/vestigial cleanup** (§3.7): `convert`, `_unused`, `MSP_BUILD_TIMING` macro, shared `main`/`batch` dispatch, clippy 97 | 120–200 | S | L | `cargo test`, clippy, CLI block diffs |
| 8 | **Optional: serde-typed row structs** | 500–1,000 additional | L (1–2 w) | M–H | full parity + golden hashes; only after #1 |
| | **Realistic total** | **~2,000–3,200 (6–10%)** | | | |

What **not** to touch: the interval/court representation (`model.rs` interning,
one flat interval vector + PR ranges + `Court.order`), `Substrate` and its
`OnceCell` memos, `prpass` fused event scan, the calendar day-index (`DayIndex`
+ `business_hours_walk` as its oracle), `duck.rs` (keep the version-line check
and `Drop`s; only borrow `Val` text if profiling justifies), `pyr`/`py_sum`/
`py_g`/`hours_of` even though they format/parse floats, the total-order drill
key (`_drill_order`), the panic guard and `py.detach` boundary, the streaming
`Out` writer, the large-store fixture and the checked-in parity baseline, and
the lazy `rust_compute`/`rust_court`/`rust_jira` adapters. Removing the Python
oracle to "clean up" would remove the only independent correctness check; it
should leave production mode only after the Rust unit-test layer is thick
enough to replace it, not before.

Getting under ~27k would mean adopting the derive-based row/payload schema
across the 31 blocks (the optional #8 and a payload pass), not a small
refactor; getting under 25k is not realistic without dropping ported surfaces
or moving the Python-kept views too. That is the honest answer to the LOC
question: **33.5k is ~2.2x the reference's total lines (~2.6x its code) and
~10% above a carefully deduplicated version; it is not a 10x blow-up, but it is
also not minimal.**

## 8. The single most important thing

**Fix the dual row encoding (§3.1).** It is simultaneously the largest block of
duplicated logic (~1,000 lines), the one place where two live production paths
compute the same user-visible rows, and a known drift source (the
`flow_efficiency_emit`/`flow_excess` workaround is the canary). Keep the push
row pipeline's memory win and its bounded sinks; make each metric define its
row once and serve `/api/insights` (capped stream) and `batch::metrics`/
`--block` (collected) from that single definition. If you change nothing else,
keep the shared substrate, the parity fixture and the parity baseline exactly
as they are — they are what makes this port trustworthy at all.

## 9. Follow-up: the LOC-reduction roadmap landed

Implemented privately on branch `arch-loc` from `v0.65.0` (`6e51828`), one
commit per roadmap improvement in the order requested (with `stats` before the
row work), each commit built and gated before the next: `cargo test --release`,
`cargo clippy --release --all-targets` (zero warnings after commit 1), the
large fixture (9/17), the parity gate (122 matched twice, baseline
byte-identical), the reference-store court dump, and the Python suite
(2,910 passed / 49 skipped / 922 subtests, the 49th skip being the dirty-tree
engine-identity test in the worktree).

| # | commit | subject | Rust files/lines |
|---|---|---|---:|
| 1 | `c4158c2` | cleanup: dead helpers, clippy to zero, shared `batch::Dispatch` | 31 files, +451/-439 |
| 2 | `a598796` | stats: shared median/percentile/share, JSON accessors, thresholds | 31 files, +529/-551 |
| 3 | `98fcfff` | rows: one row definition per metric for both paths | 11 files, +613/-1275 |
| 4 | `fbe8144` | rows: derive the row schemas with serde | 14 files, +1045/-1245 |
| 5 | `2dc4b6d` | rowpipe: collapse Item/KeptRow into one owned row | 12 files, +229/-331 |
| 6 | `ceeb0ce` | tickets: one loader, adapter columns are a projection | 3 files, +258/-408 |
| 7 | `fbd5be3` | seam: one check_repo and context resolver | 1 file, +241/-382 |
| 8 | `ac9eb83` | seam: one column schema declaration for the PyO3 dicts | 4 files, +414/-309 |

### Size accounting at the end (same method as §2)

| | files | total | code | comments | blank | test |
|---|---:|---:|---:|---:|---:|---:|
| before (`6e51828`, actual v0.65.0 tree) | 42 | 33,370 | 28,813 | 1,784 | 1,252 | 1,521 |
| after | 45 | 32,167 | 27,308 | 1,791 | 1,258 | 1,810 |
| change | +3 | **-1,203 (-3.6%)** | **-1,505 (-5.2%)** | +7 | +6 | +289 |

Three files were added (`stats.rs`, `thresholds.rs`, `rows.rs`); the test-column
growth includes the new schema/order/row tests and the moved row helper
coverage, not deleted tests (Rust `cargo test` is 58 vs 52). The reference
baseline in §2 was 33,343 at v0.64.0; the 27-line difference to the v0.65.0
starting tree is the release's own edits.

### What changed, and where the estimates moved

- **Rows (§3.1, §8).** Every metric builds one typed row in `*_items`; the
  value path feeds `RowSet::collect` (all rows, sorted by the same wire order,
  uncapped) and `/api/insights` feeds a capped `RowSet`. `KeptRow`/`RowSet`
  have one encoder, `RowSet::to_json` delegates to `write`, and `rows.rs`
  declares each row schema once with `#[derive(Serialize)]` in wire field
  order (`skip_serializing_if` for the conditional fields). The hand builders
  remain only for dynamic payloads and the streaming `Out` writer. The CLI
  `--blocks` output on the reference store is semantically unchanged (0 diffs)
  and byte-identical from commit 4 on.
- **Rowpipe (§3.8).** `Item`/`KeptRow` are one owned `Row`; the unused
  `Sink` trait, `Flow` enum and `wants_all` are gone; `FieldId`, `Scalar`,
  `OwnedScalar` were replaced by the typed rows in commit 4 (earlier than the
  roadmap's commit 5, because the serde schema replaces the field lists
  directly). The bounded sinks and their memory win are unchanged.
- **Stats/JSON/constants (§3.4).** `stats.rs` pins each rounding/compensation
  variant with table tests (including the nearest-rank ceil vs round-index
  disagreement at six items); `json.rs` owns the accessors and `thresholds.rs`
  the shared targets/strings, with `payload::targets` reading them. Commit 2
  is net -22 lines but removes the silent-drift copies; the constants and
  helpers were partly already concise.
- **Ticket loader (§3.2).** `jira::load` is the single objects/events/links
  scan and keeps raw attributes + epic rows/events so the adapter is a pure
  projection; `Handle::jira_adapter` projects the cached `JiraData`. Rust lines
  saved: **150** (258 added / 408 removed), not 200-300: keeping the raw
  strings and epic model on `JiraData` absorbed part of the deletion.
  Measured on the reference store, five fresh-process runs each: adapter-only
  ~134 → ~150 ms and four-metric batch-only ~228 → ~242 ms (the single model
  carries the raw/epic half for both); mixed adapter-then-batch ~362 →
  ~270 ms and batch-then-adapter ~362 → ~266 ms, i.e. **~90–96 ms saved** on
  mixed routes, less than the review's 130-190 ms estimate because the shared
  load costs ~16 ms more than the old Rust-only load. The `adapter(false)`
  gaps path still projects the loaded model.
- **PyO3 preamble (§3.3).** `Handle::check_repo` and `Handle::context` replace
  the ten repo preambles, the scoped-court/jira blocks and the window
  resolutions; validation order and all messages are byte-identical. **141
  lines saved** (241 added / 382 removed): the estimate of 220-280 was high
  because several routes share one `context` call and the helper itself is
  ~110 lines.
- **Column schema (§3.6).** The `columns!` declaration in `pyapi.rs` generates
  the struct, capacity constructor, ordered keys and a type-erased column walk
  for pr/interval/event/holder/thread/open-thread; `columns_to_dict` in the
  PyO3 crate is the one PyDict mapping; `jira_adapter::COLUMN_KEYS` declares the
  adapter columns. `column_schema()` is exported to Python, a Rust test pins
  every key, and a Python test checks the returned dicts and every column the
  Python readers name against that table. Net Rust **+62 lines** (the macro,
  `Column` and schema test cost more than the ~200 lines of dict wiring they
  replace); the structural goal is met, but the review's 200-300-line saving
  was optimistic for a seam this small. The Python schema stayed (readers are
  unchanged) and is now checked instead of generated.
- **Cleanup/clippy (§3.7).** Clippy went from 97 warnings + one error (an idle
  loop in `duck.rs`) to zero across all targets; dead helpers (`convert`,
  `_unused`, `reviewers_of`, `iso_opt`, `planned_end`) and duplicate dispatch
  in `main.rs`/`batch.rs` are gone. Commit 1 is net +12 lines because the
  shared `Dispatch`/`Context` setup is slightly longer than the deleted copies;
  the second clippy gate (`-D warnings`) is the durable win.

### Measured gains and remaining items

- Ticket loader: ~90-96 ms saved on a mixed route (measured above); pure
  single-consumer cold loads are ~16 ms slower from the combined model.
- No output changed: parity 122/122 twice; reference `--court-dump` byte
  identical; `--blocks` 0 semantic diffs; (the `/tmp/opencode/verify/cmp.py`
  reference-body harness could not run because the reference store's current
  stamp has no policy-lab artefact for the advice key — the body oracle is
  covered by `tests/test_rust_compute.py` and the large-fixture body test,
  both 0).
- Nothing in §7 remains unlanded. The only deliberate deviation from the
  review's ordering is that typed rows replaced `FieldId`/`Scalar` in commit
  4 rather than commit 5; the review's LOC estimates for commits 6-8 were
  optimistic by ~50-140 lines each, as detailed above.

## 10. Follow-up: Rust-side cleanup and panic hardening

Done privately on branch `arch-cleanup` from `v0.66.0` (`96fcad4`), one commit
per improvement, each built and gated before the next (`cargo test --release`,
`cargo clippy --release --all-targets` in the engine crate, the large fixture,
the full Python suite in the worktree, `scrape/tests`, the identifier guard, the
reference-store `--court-dump` and the body oracle). The worktree had no
`data/`, so the bare-worktree suite count is reported: **2,910 passed / 49
skipped / 922 subtests** at every commit (the 49th skip is the clean-repo
engine-identity check while the worktree is dirty); Rust tests went **58 → 68**
(no test removed); `scrape/tests` **126** and the identifier guard **2**; the
reference-store `--court-dump` (34,723 lines) was byte-identical to the
recorded dump at every commit and the body oracle tests passed 0 diffs.

| # | commit | subject | files / lines |
|---|---|---|---:|
| 1 | `0409383` | cleanup: delete nine dead pub helpers and unneeded allow/dependency | 9 files, +5/-82 |
| 2 | `5aae77b` | harden: recover poisoned caches and remove panics on malformed data | 8 files, +167/-48 |
| 3 | `f676c1f` | cleanup: bundle long argument lists into small context structs | 9 files, +291/-230 |
| 4 | `a5d6d1a` | tests: pin the calendar YAML subset and CPython encoders | 2 files, +111/-0 |
| 5 | `c51bcb4` | review: fix doc comment placement and the brittle calendar test path | 4 files, +21/-19 |

### Deletions and dead scan

Deleted the nine single-occurrence `pub` items the scan confirmed dead: in
`model.rs` `attr_of`, `json_bool`, `Dataset` (unused struct) and `map_get`; in
`calendar.rs` `weekday_name` and `hour_of`; in `metrics.rs` `from_hundredths`,
`days_rounded` and `after_days`. Also deleted `Handle::tenant` (no Rust or
Python caller), the direct `ryu` dependency (zero references; Cargo.lock drops
the package in both crates), and the stale `#[allow(dead_code)]` on `Thread`
(all fields are read by the PyO3 thread columns). `Out::int` was **not** dead:
the review note said only its test called it, but `rowpipe::Counts::write`
calls it in production, so the method and its test stayed and only the dead
`#[allow(dead_code)]` was removed. Re-running the same scan over every
`pub fn/const/static/type/struct/enum/trait` after the work reports **0**
single-occurrence items (excluding `target/`).

Size accounting, same method as §2 (45 files, engine `src/*.rs` + py lib):

| | files | total | code | comments | blank | test |
|---|---:|---:|---:|---:|---:|---:|
| before (`96fcad4`) | 45 | 32,167 | 27,308 | 1,791 | 1,258 | 1,810 |
| after | 45 | 32,398 | 27,317 | 1,821 | 1,256 | 2,004 |
| change | 0 | **+231** | +9 | +30 | -2 | +194 |

The growth is tests (+10 Rust tests, 194 lines) and the new context structs;
the code content is net +9 lines with 82 dead-helper lines removed and the
`RunInput`/`Query`/`DeliveryQuery`/`BodyInputs`/`IntervalCtx` bundles adding
the balance. No output changed: the parity baseline was not re-recorded and
stays byte-identical.

### Panic hardening

- **Poisoned mutexes.** All 14 `Mutex::lock().unwrap()` calls in the PyO3
  `Handle` now go through `guard::lock` (`unwrap_or_else(|e| e.into_inner())`).
  The caches hold only `Arc`s of immutable values built before the lock is
  taken, or insert-only maps of them, so a panic while one is held cannot leave
  a half-written entry; one failed request no longer turns every later call
  into a 503. A Rust unit test poisons a lock and proves recovery.
- **NaN sorts.** `delivery::Cohort::of`, `sprint::flag_sprint_lengths` and the
  CLI timing median use `total_cmp` instead of `partial_cmp(...).unwrap()`.
  Finite inputs order identically; NaN orders deterministically (unit test in
  `delivery.rs`). The remaining `partial_cmp` calls use `unwrap_or(Equal)` and
  were already non-panicking.
- **Out-of-range timestamps.** `metrics::iso` and `metrics::naive` keep valid
  values byte-identical and fall back to the Unix epoch when micros lie outside
  chrono's representable range instead of unwrapping `None` (unit test with
  `i64::MIN`/`i64::MAX`). `calendar::local` uses the same epoch fallback. Note
  the deliberate divergence for malformed data: CPython's `datetime` raises
  `ValueError` outside year 1..9999, while these infallible row builders map
  an out-of-chrono value to `1970-01-01T00:00:00Z`; valid stores are identical,
  and a corrupt store no longer becomes a generic 503 panic.
- **DuckDB column mismatch.** The result's column count is now checked once in
  `Duckdb::query` (using `duckdb_result.column_count`), returning a normal
  `Err` refinement instead of panicking inside `Query::next` on the first
  chunk; the unused chunk-count FFI declaration was removed. The helper is
  unit-tested and every query path is exercised by the Python suite.
- **Malformed calendar config.** A weekday outside 1..7 (or an empty list) and
  an unrepresentable `easter` year now return `Calendar::load` errors (the
  engine's wall-clock `calendar_error` path, like Python's `CalendarError`)
  instead of panicking on `flags[day]` or `from_ymd_opt(...).unwrap()`.

Remaining production `.unwrap()`/`.expect()` triage (18 unwrap, 8 expect; the
19th unwrap match is a doc comment): left with reasons — `blocking.rs:147`
(edge just inserted), `calendar.rs:755/816/913/915` (arithmetic-range loop or
constant dates), `duck.rs:174/175` (static `CString`), `insights.rs:477`
(key just set), `sprint.rs:499/500/514/515` (keys checked/populated in the
same function), `sprint_lens.rs:338/347` (`contains_key`/`insert` immediately
before), `sprint_lens.rs:775` (`max_by` on a non-empty slice),
`stability.rs:160` (short-circuited `is_none()` guard), `stack.rs:196/357`
(ids indexed from the same graph), `rows.rs:51`/`json.rs:138` (derived serde
row/`Value` serialisation is infallible), `query_samples.rs:325` (closure only
called by arms that build the substrate), `rowpipe.rs:413/622/624` (full heap
`peek`, in-memory writer round-trip), and the two `Context::data`/`inputs`
expects in the PyO3 crate (private constructors always set them for the
requested `Load`). They are invariants of the surrounding function, not
store-data panics.

### `too_many_arguments`

Count before **18**, after **8**. Removed 10: two were stale (the functions
were already below the threshold after earlier refactors: `blocks::flow_efficiency`
and `rowpipe::Row::new`) and eight were replaced by small named structs where
the parameter list was a bundle: `load::{IntervalCtx, TimelineScene}` (three
private functions with one caller), `insights::RunInput` (reusing the existing
internal `MetricsInput` bundle), `aging::Query`, `delivery::DeliveryQuery`
(shared by `delivery_list` and `page`) and `payload::BodyInputs` for the private
`write_body`. Kept 8 with the attribute: `batch::Dispatch::new` and
`batch::metrics` (8-parameter batch surface mirroring `Dispatch` fields),
`insights::suggestion` (9-arg builder called from ~26 rule sites),
`payload::build_parts` (8-arg public seam entry), `query_samples::row` (8-arg
constructor called 14 times in one file) and `rowpipe::feed_pr`,
`feed_pr_ordered`, `feed_fields` (8–10-arg row feed API whose fields are the row
semantics; a struct would churn every block's call site for little gain).

### Remaining risky items (§3.5/§4): recommendations

- **Hand-rolled YAML subset parser (`calendar.rs`).** Leave the parser in place;
  replacing it with a crate would add a dependency and change the build for a
  config file whose supported subset is already pinned by the committed default
  and the new table tests (supported flow/list forms, unsupported key refusal,
  malformed weekday/easter refusals). The remaining risk is valid YAML outside
  that subset being silently ignored; if tenant calendars ever grow
  block-style lists or quoted `#`/commas, either add those forms with tests or
  take a small YAML dependency deliberately and re-run the failure-parity
  tests before removing the subset.
- **Canonical `calendar_id` / CPython JSON encoder (`calendar.rs`) and advice
  key encoder (`payload.rs`).** Keep the hand-written encoders (no dependency
  justified for one string format), but pin them: this branch added golden
  CPython `json.dumps` escaping cases for `json_string`, Python-matching
  `calendar_id` hashes for the committed default and a custom calendar, and a
  `py_datetime` golden test. The advice path still lacks a golden file-stamp
  test because mtimes are environment-specific; if that risk matters, add a
  fixture with fixed mtimes in a future change rather than a full-file test.
- **72 string-keyed `attr_*` reads over closed `Attributes`.** Leave for now; the
  closed-set test already catches an unknown key and the typed projection is
  real. Migrating all 74 call sites to direct field access is mechanical but
  touches 13 modules and the closed-set test, so it is a follow-up worth doing
  as its own reviewable commit (start with the two `attr_bool`/`attr_i64`
  coercions, then make `attr_str` private/remove it once no literals remain).
- **Bare `i64` micros / `String` ids / `f64` hours (no newtypes).** Recommend
  leaving as a later refactor: the naming convention is already consistent and
  the boundary cost is in JSON/ISO strings, not the aliases; introducing
  `Micros`/`PrObjectId` would touch every row and fold signature for type
  documentation only. If done, start at the store/load boundary and conversions
  in `model.rs`, not the row encoders.
- **`pyr`'s `format!`+`parse`.** Do not touch: it is the parity-critical
  reproduction of CPython's half-even decimal rounding and the review's own
  "what not to touch" list. The per-call cost is already mitigated by caching
  interval hours; any faster implementation would have to reproduce decimal
  rounding exactly and be pinned against the existing golden vectors.

### Self-review

The branch diff was re-read adversarially after the code commits. Found and
fixed in `c51bcb4`: the new `BodyInputs` struct had split `write_body` from its
doc comment (moving the struct above the comment restored it); the `total_cmp`
comment overstated NaN ordering for negative NaNs; the calendar golden test
read the default config relative to the process cwd (now uses
`CARGO_MANIFEST_DIR`); and the `IntervalCtx` local shadowed its own result
(renamed). Disclosures left unfixed or external: the parity gate's two
`/api/digest/hygiene` cases fail on this branch exactly as on pristine `main`
today because the checked-in baseline was recorded one day earlier and the
route's `snapshot age` KPI uses the wall clock — replacing the KPI's `354`
with `353` reproduces the baseline's `ff6088…` digest byte-for-byte, and the
baseline was deliberately not re-recorded; `test_engine_identity`'s clean-repo
test skips while a worktree is dirty; the PyO3 crate, when clippy is run there
separately from the engine gate, still reports 6 pre-existing warnings (type
complexity, `contains`, needless `Ok(...?)` and two PyO3 method arities) not
introduced by this branch; `/tmp/opencode/verify/body_diff.py` predates the
current `_insights_payload` signature so the reference-store body diff could
not be re-run with that harness, and the body oracle tests (large fixture and
the `test_rust_compute` body cases) passed with 0 differences.

## 11. Follow-up: Python→Rust rewiring sweep 2 (branch `py-rewire2`)

Seven code/doc commits on `py-rewire2` from `v0.67.0` (`c1654c9`). Each Rust
change was built privately (`MSP_INSIGHTS_INSTALL=/tmp/opencode/py-rewire2/msp_insights.so`),
and every commit passed the worktree suite, the 122-answer parity gate twice
across a restart with the baseline byte-identical, the large fixture (9 tests /
40 subtests, goldens unchanged), `cargo test --release`, clippy 0, scrape 126,
the identifier guard 2, the reference/large court dumps byte-identical and the
body oracle tests (0 diffs).

| # | commit | subject | files / lines |
|---|---|---|---:|
| 1 | `55f48e6` | queues: fold the person legend into the extension payload | 6 files, +204/-28 |
| 2 | `a17cb4e` | aging: compute the rule thresholds from the extension for every mode and scope | 15 files, +173/-155 |
| 3 | `1bd82da` | sprints: compute the sprint facts in the extension and reuse the lens | 23 files, +547/-1016 |
| 4 | `5ccc9eb` | lab: take PR sizes and bots from the adapter instead of DuckDB | 17 files, +99/-132 |
| 5 | `ce3dc6f` | pr-size: port the size distribution to the extension | 10 files, +655/-180 |
| 6 | `310a4b9` | cleanup: drop the unused queue_series package re-export | 1 file, +0/-2 |
| 7 | `266ff21` | docs: correct the policy-lab calibrate docstring after the adapter move | 3 files, +8/-7 |

### New extensions and what they reuse

- **`queues(..., legend=true)`** (`rust/msp-insights-py/src/lib.rs`,
  `rust/msp-insights/src/legend.rs`): folds `person_legend` into the existing
  queues payload from the handle's cached ticket layer (`Handle::jira()`), and
  computes the rules-window collapse for a Jira-only store inside the same
  call. The route drops the Python `inputs.jira` adapter build for its legend.
  Rust unit tests pin the window/role/hidden rules; a Python parity test in
  `tests/test_rust_queues.py` compares the folded legend with
  `ballcourt.person_legend`. Timings on the 720-PR generated store
  (cold median of 5 fresh processes / warm median of 9, `time.perf_counter`):
  `/api/queues?days=28` **422.0→368.8 ms** cold, 13.66→13.80 ms warm;
  `days=1882` **483.0→425.6** / 65.98→62.62; `days=28&repo=DEL/infra`
  **420.6→412.4** / 10.36→8.62; `days=1882&level=queue` **436.0→380.2** /
  23.77→27.48. Reference store `del.duckdb`: days=28 **340.7→326.8** /
  7.68→2.54; days=1882 349.7→346.8 / 18.15→21.85 (small-store warm noise).
- **`metrics(..., mode=...)`** and `aging::rule_thresholds(..., mode)`:
  the `?thresholds=` mode (`self`/`fixed`) now reaches the batched `aging`
  block, so repo scopes and fixed mode no longer need the Python ticket layer;
  `aging_view.rule_thresholds` and the route's threshold cache are deleted. The
  batched call also loads only the stores its requested names read
  (`comment_tax` → threads, `pr_size` → sizes; everything else gets the cached
  Jira layer alone), so an aging-only batch no longer scans unrelated tables.
  Rust unit tests cover mode selection and env fallback; the existing aging
  tests now compare the Rust block against the hand-computed values. Timings
  on the 720-PR store: `/api/aging?days=28&thresholds=fixed`
  **441.9→366.2 ms** cold, 1.28→2.78 ms warm (route cache);
  `days=28&repo=DEL/infra` **424.6→406.3** / 4.16→1.30;
  `days=1882&repo=DEL/infra&thresholds=fixed` **424.9→407.4** / 6.05→1.68;
  default `days=28` 410.7→401.8 / 2.39→2.62.
- **`sprint_outcomes(repo=None)`** (`sprint::outcomes_json`): a compact
  `SprintFacts` map (memberships, per-sprint outcomes, boundaries,
  `first_delivery`, times as ISO strings) from the handle's cached/scoped
  ticket model. `_sprint_payload` passes the lens it already fetched plus these
  facts into `tickets.sprint_detail` (no second Python lens/outcome
  derivation); `forecast.sprint_scope`, `digest._carry_out`, the digest/query
  hooks, and the ticket views read the extension facts or the small story
  helpers; `analysis.jira.sprints`/`sprint_delivery`/`sprint_outcomes` and
  their exclusive helpers are deleted (**−944 lines in `analysis/jira.py`**),
  and the Python view tests compare the extension lens/facts against their
  hand-computed expectations (a recorded `small_parity.json` golden pins the
  outcomes map). Timings on the 720-PR store: `/api/sprint/26`
  **515.7→522.0 ms** cold (within the ±8 ms run spread), 1.80→3.24 ms warm
  (route cache; payload serialisation unchanged); `/api/digest/sprint/26`
  519.3→524.7 / **4.94→2.16**; `/api/digest/sprints?days=1882`
  422.7→429.5 / 13.55→14.05; `days=28` 419.9→430.0 / 4.97→6.46. The new
  method opens no DuckDB scan (the handle's Jira/scoped courts are cached);
  it does rebuild the in-memory `SprintFacts` once alongside the lens's own
  build in a sprint page (a few ms, disclosed in the self-review).
- **`pr_size_distribution(window=None, days=None, repo=None, caps=None)`**:
  ports `analysis.rules.pr_size_distribution` (edges, histogram counts, sorted
  values, caps/defaults, large counts, merged-PR size/cycle correlations and
  rows) to `rules.rs`, reusing the handle's cached court/Jira/calendar and its
  once-loaded `size_map()`. `/api/pr-size` and the query-layer histogram read
  it; the Python function and its histogram helpers are deleted (a recorded
  golden + Rust tests pin it). Timings on the 720-PR store: `/api/pr-size`
  449.5→448.9 ms cold, 2.45→5.24 ms warm (cache-hit spread);
  `?size_commits=1&size_lines=20` **583.7→446.1** cold, 2.26→4.68 ms warm.
- **Lab**: `simulation.calibrate` takes `sizes`/`store_bots` from the adapter
  (`/api/simulate`, `/api/insights`, `/api/verdict`), no longer reading DuckDB
  for them. `rules.load_pr_sizes`/`rules.load_bots` are deleted; the size
  loader moved to the `tests/support/court_fixture.py` reference and
  `/api/health` calls `ballcourt.load_bots`. `_stack_depth` stays on
  `analysis.stack.build(court)` (the Python court adapter is already in memory
  and the stack DAG is a cheap ref walk; no small Rust handle exists without
  moving the whole lab fact into the extension).

### Kept, with reasons

- **Calendar metadata** (`_calendar_for`/`_calendar_brief`): tried against the
  handle's `calendar_info()`/`calendar_summary()` — the answers matched
  (`sources` is the only field the extension does not retain, restored from the
  configured paths) and `/api/calendar` + `/api/health` passed, but opening a
  handle just for metadata loads the whole court: cold `/api/calendar`
  **248.2→319.7 ms** and `/api/health` **287.1→350.9 ms** (warm 1.12→1.05 and
  33.09→43.13). Per the optimization rule the trial was reverted; the Python
  loader stays (it is also the court shim/tests' reference for calendar YAML).
- **View helpers** (`ballcourt.ticket_maps`/`primary_ticket`/
  `review_round_events`/`holder_attribution`/`phase_of`/`phase_cohort`/
  `pr_cycle_cohort`, `jira.story_yield`): these are small pure projections over
  the already-loaded Python adapter objects (no DuckDB scan; called several
  times per request inside views). Exposing each through the seam would
  pythonize maps/event lists or force new per-request signatures for a
  microsecond helper; the Rust equivalents already drive the engine's own
  calculations. `yield_block.rs` has the per-story clean logic private inside
  the court-level block and no per-story handle method; kept.
- **`ballcourt.queue_series`**: contrary to the sweep's "no caller" note, it is
  still called by 11 tests across six files (and bench utilities); the
  function was kept and only the unused `analysis/__init__.py` re-export was
  removed. The fresh single-occurrence scan finds **0** `pub` items with a
  single occurrence (the remaining minimal-reference names are used once
  elsewhere).

### Self-review and end state

- The batched-metrics optimization (load only threads/sizes a name reads)
  changed the warm-hygiene lock test: after a warm `/api/delivery` the hygiene
  digest no longer opens the store at all and answers 200 under a writer lock
  (previously it tripped on an unused PR-size scan). The lock test was updated
  to assert that positive result and keeps the 503 cases for the routes that
  still read lazily.
- Shipped Python: `analysis/` **22,137 → 20,895** and `server/` **15,162 →
  15,250**, total **37,299 → 36,145 (−1,154 lines)**; net shipped diff
  +267/−1,421. The largest deletions are `analysis/jira.py` −944,
  `analysis/aging.py` −70 (rewired tests), and `analysis/rules.py` −237
  (pr_size distribution + lab loaders).
- Rust: **32,167 → 33,358 lines** (+1,191), `cargo test --release` **70 → 77**
  (2 legend, 2 aging mode, 1 sprint facts, 2 pr-size histogram/distribution
  tests), clippy 0.
- Worktree suite: **2,613 passed / 36 skipped / 858 subtests** (baseline bare
  main 2,610 / 36 / 840; the 36 skips are the missing Jira lab evidence store
  and dirty-tree identity check); parity gate **122 matched twice**, baseline
  byte-identical; large fixture 9 tests / 40 subtests; scrape 126; identifier
  guard 2; court dumps byte-identical (`del.duckdb` 887 lines, large store
  5,538 lines); body oracle 0 diffs.
