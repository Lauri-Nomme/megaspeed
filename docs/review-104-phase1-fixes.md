# Review 104 — phase-1 fixes re-review

Read at `main` after `67b86bb` (fixes merged in `e64f15b`, smoke gate `f69cf57`). Judged by
re-running my own phase-1 reproductions against the fixed tree, not by reading the commit
message. `duckdb` is absent here, so store-opening tests were judged by reading; everything else
was executed.

**Verdict: release after fixes.** F1, F2 and F3 — the release blockers — are genuinely closed and
I reproduced the closures. One new regression (N1) makes every cross-forge caveat disappear on a
store built by the previous build, and one gate is documented with the wrong semantics (N2).
Neither corrupts data.

## F1–F12, one line each

| # | state | evidence |
|---|---|---|
| F1 | **closed** | pathless error and per-alias schema error both `raise GithubError("graphql detail query rejected: Field 'databaseId'…")` (`github.py:735-744`, `_detail_outcome` `823-838`); no etag written, so no poisoned 304 |
| F2 | **closed** | broken→fixed on one state dir now reads `seen 9 kept 8 events 76`; watermark only advances when `repo_failed == 0` (`github.py:1530`); a 304 re-fetches when any cached number lacks per-PR state (`iter_pulls` `known`, `312-353`; measured 4 list requests, full re-read) |
| F3 | **closed** | `--full` → `conditional=False` (`iter_pulls:311`); measured 33 requests, `not_modified 0`, 75 events |
| F4 | **closed** | all four connections + thread comments paginate on `endCursor` behind `MAX_CONNECTION = 1_000` (`github.py:415`, `895-1000`); cut connections land in `truncated_connections` (`1457`) |
| F5 | **closed** | measured: timeline H1→H2 **and** snapshot H2→H3 (`forge.py:1193-1232`); old head also `exact_old`/`chain`/`recorded` |
| F6 | **closed** | a retry counts only when the errored field is non-null (`_has_field`, `github.py:750-770`); the failed node is popped so "node present" can't mean "read" (`772-774`) |
| F7 | **closed** | measured: dismissed review emits `approval_lost` only (no `pr_approved`); `cause` = `push` when the review's commit ≠ head, `manual` when equal (`forge.py` dismissal path); out-of-window counted as `dismissals_out_of_window` |
| F8 | **closed** | `ScrapeState.save` and `PullRequestState.save` both go through `_write_state_atomic` (tmp + `os.replace`, `scrape.py:320-330`, `417-427`, `1014-1024`) |
| F9 | **closed** | `not_mapped` counts **enum names** + `requested_not_mapped` reported (`forge.py:903-940`); matches the live `HEAD_REF_DELETED_EVENT` |
| F10 | **closed** | `PERSON:` object only when `payload["person"]` is truthy (`pipeline.py:754-757`); `team_requests` counted |
| F11 | **closed** | runtime identity `seen == kept+dropped+skipped+failed` raises on mismatch (`github.py:1510-1522`); `prs_kept` from stats (`1552`); `pushes_unobserved_h_basis` states the Σ definition (`1579-1582`) |
| F12 | **closed** | `page_size and 2` and `FULL_RUN` are gone; two `second.etags = dict(first.etags)` copies remain (`test_github_ingest.py:862,935`) and are unnecessary — my run without them still 304s |

## New findings

### N1 (S2). A pre-phase-2 store loses **every** cross-forge caveat, not just the new one
`BallCourt.load` replaced the plain `SELECT DISTINCT source` with a `GROUP BY` that names
`pushes_without_dismissal` / `dismissal_setting_unknown` (`analysis/ballcourt.py:1173-1200`). On a
store built before those columns exist the query raises, the `except Exception` sets
`sources = frozenset()`, and `source_gaps` returns `[]` at its first line (`server/digest.py:186-188`)
— so *push history*, *review rounds*, *first review* and *approval loss* all vanish for exactly the
mixed store the feature exists to annotate. Writable opens migrate (`server/app.py:539`), but the
read-only open (`app.py:255`) does not, so a read-only digest of a phase-1-built store quotes
cross-forge metrics with no caveat at all. `test_a_store_without_the_counters_says_it_never_measured`
(`test_prd104_phase2.py:73`) injects `source_facts={}` and so cannot see this path.
**Fix:** catch, then retry the simple `SELECT DISTINCT source, max(as_of), count(*)` so `sources`
survives and `measured_runs = 0` produces the "never measured" caveat.

### N2 (S2). `--limit` means "rows examined", and the gate that uses it documents "kept"
Measured on the corpus: `--limit 2/5/9` → `seen 2/5/9`, `kept 1/4/8` (one keyless row is dropped by
the pre-filter). The implementation caps `stats.prs_seen` (`github.py:1296`), while
`tools/gh_smoke.py:84-87` says "stop after this many **kept** PRs (default 3)", `scrape_cli.py:714`
documents `--limit` only for `--jira`, and `docs/GITHUB-SWITCH.md:36` tells the operator
`--limit 130`. That is three meanings in three places, and the smoke gate's default of 3 rows
fails `kept > 0` on any repo whose first rows are keyless — which is what the 130 was for.
**Fix:** make the keepless case impossible for the gate (loop until `kept ≥ 1`, bounded by a page
budget) and say "rows examined (may keep fewer)" wherever the cap is documented.

### N3 (S3). Two natural ids changed shape, so a re-read duplicates them in an old store
`gh:merged:<number>` → `gh:merged:<digest>` (`forge.py:827`) and `gh:pushed:<sha>` →
`gh:pushed:<digest>` (`1201`) — both are improvements (a PR can merge twice; two force pushes can
land on one head), but a store that already holds the phase-1 ids gains a second merge/push row
per PR on the next read. No production store has them (the P0 run stored nothing), so this is a
note, not a blocker; the PRD's id-continuity rule wants one sentence and a `--full` remark.

### N4 (S3). A dismissal outside the window is now silent, not wrong
A `DISMISSED` review whose `ReviewDismissedEvent` fell past the paged window emits nothing (no
`pr_approved`, no `approval_lost`) — the right call versus fabricating an approval, and it is
counted, but the reviewer's original submission is lost too. Acceptable; worth one line in §3.

## Phase-2 surface

- **Parity: 3/3 goldens pass, and they were regenerated.** `4769356..main` changes them by exactly
  `observed: "timeline"` on pushes (+38 lines: 35 fixture-40, 1 hans-capture, 2 hans-rich) — the
  documented phase-0 F5 attribute, no behaviour change. `hans-rich` is what pins phase 2's CI
  unification: it holds the only `build_status` events, and they are unchanged.
- **The reply `content_hash` change is invisible to the goldens** (`content_hash` is still outside
  `tests/parity_support.py`'s projection), so I diffed both trees directly on the DC capture: event
  keys identical, **only the two reply hashes changed**, no hash change on `build_status` or
  anywhere else. A re-scrape of an existing store therefore rewrites each reply row once
  (same values), and edit detection survives because `reply_record` still carries `body`
  (`forge.py:490-506`). Nothing to fix; the projection should still gain `content_hash` (F7 of the
  phase-1 review, still open).
- **`source_gaps` / migration**: additive and safe on the write path — `ensure_schema` adds both
  columns `IF NOT EXISTS`, `ALLOWED`, `INSERT_RUN` (16 params), and an old bundle's `None` stays
  `NULL` ("did not say") rather than 0 (`store.py:170-186`, `394-407`; `importer.py:443-452`). The
  read path is N1. With the columns present the digest answers correctly: `SUM` over measured runs,
  `measured_runs` counts non-NULL, and no-measurement yields the "re-scrape to measure it" caveat
  (`digest.py:225-248`).
- **`--since` is honest**: measured `seen 9, kept 2, since_skipped 6, since_skipped_open 5` and the
  counter identity held (the `--since` branch now also bumps `repo_skipped`, `github.py:1308-1320`).
  Distinguishing open from closed skips is the right call. `--limit` is N2.

## Does not need changing

- The two-tier failure model in `detail_batch` (fatal vs per-PR), and `reasons` carrying the GraphQL
  message into the report.
- The `known`-predicate 304 check: it fixes F2 at the root and costs one extra page fetch only when
  the cache is stale.
- `repo_failed == 0` gating the watermark; `_write_state_atomic`; the counter identity assert.
- `MAX_CONNECTION` + `truncated_connections` as the honest bound on pagination.
- The refusal to fabricate an approval for a dismissed review (F7), and `team_requests` instead of
  a `PERSON:system`.
- Regenerating the goldens for a deliberate attribute, with the delta being only that attribute.

## Risk

Nothing here can corrupt a store: the fixes removed the two paths that could (a silently empty run
that then poisons its own cache, and a watermark advanced over unread PRs). The residual risk is
**presentation**: on a pre-phase-2 store read through a read-only connection, the digest will state
cross-forge numbers with all caveats missing (N1) — check `gaps` is non-empty on the first run
after deploying, and prefer opening the store writable once so `ensure_schema` migrates it. After
that, watch the identity line in the run report (it now raises rather than lies), and keep an eye on
`truncated_connections`, `dismissals_out_of_window` and `pushes_old_inferred` — the three counters
that say how much of a long-lived repo the read is honestly missing.
