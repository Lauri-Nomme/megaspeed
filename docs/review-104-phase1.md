# Review 104 phase 1 — the GitHub read path

Read at the phase-1 merge (`4769356`, code from `dce01f9`). Scope: `ingest/github.py`,
`forge.py::github_activities`, the `pipeline.py`/`scrape.py`/`scrape_cli.py`/`config.py`/`store.py`
additions, `tests/test_github_ingest.py`. Everything below was run, not only read: the corpus
replay, a replay answering `/graphql` with the schema rejection a live run produced, a replay with
a per-alias null and a per-alias *field-level* error, and before/after `scrape()` runs over one
state dir. Of the 36 tests, **21 pass here; the 15 that open a store could not run** (no `duckdb`
in this sandbox), so the store-integration half is judged by reading only.

## Verdict: **reject as a release** (P0 in flight, and not a revert)

The design holds and most of the hard parts are right. But the detail query is rejected by the
real schema, so **no PR is ever read**, and no normal later run recovers the history. A first live
run exits 0, writes a valid bundle with zero events, imports cleanly, and advances the repo
watermark. The tests cannot see any of it: the fixture replay never looks at the query.

## Findings

### F1 (S1). The detail query does not validate; a live run stores nothing and does not recover
`PR_FIELDS`/`detail_query` (`github.py:366-493`) use seven constructs the real schema rejects:
`Actor.databaseId` on `mergedBy`/`author`/review and comment authors (`377, 385, 394, 414, 427`),
`timelineItems.itemTypes` and `timelineItems.nodes.{createdAt,actor}` (`444-450`),
`ReviewDismissedEvent.pullRequestReview` (`468`), `HeadRefForcePushedEvent.commit` (`472`).
A validation error returns `data: null` + `errors[]`, so `detail_batch` yields `{}` and
`missing = every number` (`github.py:515-535`) — a broken query and a deleted PR are the same
result. Measured against the corpus with that rejection:

| what | value |
|---|---|
| requests | **12** (`list` 2, `detail` 10: 2 batches + 8 single retries) |
| `prs_seen` / `prs_kept` / `prs_failed` | 9 / **0** / 8 |
| `events` / `objects` | **0 / 0** |
| failure record | `{'pr_id': 107, 'error': 'pull request not returned'}` |
| `watermark.json` | repo `updated_ts` **advanced**, `complete: true`, and the per-repo block says `prs_kept: 8` |
| exit code | **0** — `_partial_exit`'s "no PR kept" heuristic needs a prior baseline of ≥20 (`scrape.py:1122-1131`, `scrape_cli.py:1171-1213`) |

The GraphQL `errors[].message` (the one string that names the bad field) is discarded;
`github.py:974-976` records a fixed sentence instead. **Fix:** carry `errors[].message`/`path` into
`out.failures` and the run report, and make "all planned PRs failed" exit non-zero.

### F2 (S1). The failure is unrecoverable by the next run, and `--full` is a no-op
After the rejected run I re-ran the same state dir with the query **fixed**:

```
run 1 (broken)  events 0   kept 0  failed 8  requests 12
run 2 (fixed)   events 0   kept 0  seen 0  skipped 9  requests {'list': 2}
```

Two causes, both verified. (1) `iter_pulls` asks conditionally on every page and treats `304` as
"this page needs nothing" (`github.py:319-328`, `875-881`): the page is unchanged, so no row is
even considered, and the per-PR state that would say "unread" is never consulted. (2) The broken
run advanced the repo watermark to the newest `updated_at` while writing a per-PR entry only for
the one pre-filter drop, so on a page-aligned repo the early stop would hide the older pages too
(the corpus's short last page is why it does not show here). Deleting `github-etags.json` and
re-running does recover everything (9 seen, 8 kept, 77 events) — the proof of cause (1). **Fix:** a
`304` may only skip a page when every PR on it still has a `prs.json` entry — store the row numbers
with the tag (numbers are not prose) and check them; and never advance the repo watermark past a
PR the run failed to read.

### F3 (S1). `--full` does not rebuild: the ETag cache wins
`iter_pulls` passes `conditional=True` unconditionally (`github.py:319-320`); there is no `full`
in it at all. Measured on a warm state dir: `run 3 (--full) → 3 requests, 0 events, prs_kept 0`.
The one documented escape from a bad watermark or a lost `prs.json` reads nothing and reports
success. The same run with `prs.json` emptied but the cache intact is also 0 events.
**Fix:** bypass the cache when `full` is set (and when the repo has no cursored rows at all).

### F4 (S2). `first: 100` on the timeline and the threads is not paginated, and not counted
`pageInfo { hasNextPage endCursor }` is requested for `reviewThreads` (`github.py:400`),
`commits` (`432`) and `timelineItems` (`446`) and **read nowhere** (only `commits` is handled, via
`totalCount`, `592-597`). A PR with more than 100 timeline items loses everything after item 100 —
`merged`, `review_dismissed`, `reopened`, force pushes — with no counter; and a thread beyond the
window is emitted as its *own*, **unresolved** thread (`forge.py:887-891`), so `THREAD.state`,
`resolved_at` and `thread_outcome` are wrong rather than missing. 100 items is an ordinary
long-lived PR. **Fix:** paginate all three on `endCursor`; add `timeline_truncated` /
`threads_truncated` to the fidelity report, and never let a resolved thread take that path.

### F5 (S2). After any force push, later fast-forward pushes are never emitted
The between-runs delta is gated on `if not out` (`forge.py:989`) — only when the timeline produced
*no* force-push event. Measured (recorded head `H1`, a timeline force push to `H2`, head `H3`):
only `('timeline', H1→H2)` is emitted; `H2→H3` is lost, and the caller records `H3`, so it is lost
permanently. The same gate re-emits the historical force push on every read, which is why
`pushes_force` counts pushes *present in the read*, not observed ones.
**Fix:** gate on the last head the loop reached (`previous != head`), not on emptiness.

### F6 (S2). A field-level error on a *present* alias is silently accepted, and cursored
`detail_batch` retries any number in `failed`, then does `failed.discard(number)` whenever the
retry returns a node (`github.py:528-534`) — even if the errored *field* is still null. Measured
with `errors[].path = ["repository","p103","timelineItems"]`: `nodes = all five, missing = []` and
`p103.timelineItems` stays `None`. `read_pull` then reads `timeline = []` (`609`), the PR is
reduced with no merge/dismissal/push, and `pr_state.record` advances its cursor
(`github.py:1023-1028`) — so it never heals. **Fix:** after the retry, require the errored field to
be non-null; treat a still-broken PR as failed, not as read.

### F7 (S2). A withdrawn approval is stored as a live one, and every dismissal is push-caused
Two defects in the dismissal path. (a) A review with `state: DISMISSED` whose
`ReviewDismissedEvent` is outside the window (F4) defaults `previousReviewState` to `APPROVED`
(`forge.py:785-791`): measured, it emits `pr_approved` and **no** `pr_unapproved` — the PR looks
currently approved to the ball court, the merge gate and `final_approval_merge`. (b)
`_github_dismissals` hardcodes `"cause": "push"` and never uses its `head` argument
(`forge.py:819-850`), so a maintainer's manual dismissal is attributed to a push and, because
`derive_review_rounds` counts only `cause != push`, never counts as a review round — the exact
defect phase-0 review F9 asked to fix, with the docstring claiming the opposite.
**Fix:** skip a `DISMISSED` review with no dismissal event (or carry its last observed state);
derive `cause` from `review.commit.oid != head` — the field is already selected (`github.py:395`).

### F8 (S2). `prs.json` is still written non-atomically, and now carries the head baseline
`PullRequestState.save()` is a plain `write_text` (`scrape.py:422-424`) while the new ETag cache
does `tmp` + `os.replace` (`github.py:131-146`) — phase-0 review F13, applied to one file only. A
truncated `prs.json` loads as `{}`, and the lost entry now includes `head` (`scrape.py:401-418`),
so the next run treats every PR as first sight (no pushes) *and* hits F2's 304 path.
**Fix:** the three lines from `ETagCache.save`.

### F9 (S3). `not_mapped` can never fire, so a new forge type is invisible after all
`GITHUB_NOT_MAPPED` holds *typenames* (`"PullRequestReview"`, `"Commented"`, `"Committed"`,
`forge.py:486-492`) while `GITHUB_TIMELINE_TYPES` holds *enum* names, and `github_not_mapped`
iterates the *fetched* nodes (`forge.py:753-765`). Since `itemTypes` is a server-side filter, none
of those nodes is ever returned — and neither is a type the code does not know. The closed enum is
right for cost; "say which it skipped" is unimplemented. **Fix:** report the requested-but-unmapped
set statically, and let the F2 schema test prove each requested enum member exists.

### F10 (S3). A team review request becomes `PERSON:system`
`_requested` returns `(None, team)` (`forge.py:1072-1081`); the reducer does
`person = payload.get("person") or {}` → `self._actor({}, stats)` → `SYSTEM_ACTOR`. So a team
request is stored as `reviewer_changed` against `PERSON:system`, indistinguishable from a system
event, while `not_read.team_rosters` says the team was skipped. **Fix:** emit no
`reviewer_changed` for a team request (count it in `not_mapped`), or a non-person marker.

### F11 (S3). The counters do not reconcile with the events
`pushes_force`/`pushes_inferred` count activities per read (F5), so a re-read inflates them;
`pushes_unobserved_h` sums `(as_of − cutoff)` per inferred push (`github.py:994-1000`), so two PRs
or two reads add overlapping windows and the total can exceed the repo's lifetime; and
`repo_kept = len(planned)` (`github.py:947`) makes the per-repo block report `prs_kept: 8` while
the store got 0 events (measured), where the top level says 0. **Fix:** say "Σ per-PR windows" (or
emit max/median), count pushes by new natural id, and take `repo_kept` from `stats.prs_kept`.

### F12 (S3). Tests: four of the claims have no test, and one assertion is a tautology
`report["requests"] == (second.page_size and 2)` (`test_github_ingest.py:613`) is `== 2` whenever
`page_size` is truthy — true by construction — and the line above copies the replay's ETag dict
(`610`), masking whether the *file* round-trip works (it does: my run without the copy still
answered 304). `FULL_RUN` (`582-590`) is an exact per-kind request dict tied to the corpus's
contents, so any fixture edit breaks it with no behaviour change. Untested: the schema/query text
(F2), a partial batch failure (F6), truncation at 101 (F4), `--full` (F3), team requests (F10),
`github_not_mapped` (F9). The behavioural tests that exist are good — first sight, the force push
once, the snapshot push, thread-after-cursor, resume-equivalence, the cost kinds.

## What let the schema error through, and the guard to require

Nothing in the offline suite can see the query. `GithubReplay._graphql` extracts only the aliases
and numbers from the query text and returns `graphql/pr-{n}.json` **verbatim**
(`tests/github_fixture.py:464-474`, `476-492`); the fixtures were hand-authored from the same
belief as the query, so they agree with it; no test mentions `detail_query` or `PR_FIELDS`
(`grep` → zero hits). `tools/gh_probe.py` did run live — but it asked a *different* query
(`mergedBy { login }`, `author { login }`, `comments { id body path }`), which is why it passed
while this query cannot. Require two guards:

1. **An offline schema check in CI.** Commit the introspection result for the types the query
   touches (PullRequest, Actor/User, PullRequestReview(-Thread), the `PullRequestTimelineItems`
   union and its `itemTypes` enum, `HeadRefForcePushedEvent`, `ReviewDismissedEvent`), produced by
   a `--schema` mode on `tools/gh_probe.py`. One test then parses `PR_FIELDS` and asserts every
   selected field exists on its parent type and every `itemTypes` value is an enum member: all
   seven errors caught in milliseconds, and it also fails when a field is removed.
2. **A live smoke gate in the release checklist** — one repo, `--github --limit 1`, asserting
   `prs_kept == 1 and events > 0` with the run report attached, and the fixture's provenance
   (query + commit + date) recorded in `tests/fixtures/github/README.md`. The schema is the only
   oracle; make it a gate, not a habit.

---

## Does not need changing

- The cutoff: reviews, comments and threads are always emitted and only pushes are cut
  (`forge.py:550-553`, `969`, `990`) — the phase-0 F3 fix done right, verified by the
  resolved-thread test and by reading. First sight emits nothing and records the head (`957-960`).
- Identifiers: `gh:<kind>:…` naturals are stable; `_event_key`'s 48-bit digest suits the items it
  covers; `PRREV:…:h<sha7>` is content-addressed and the store accepts both shapes;
  `THREAD:…:r<c>` separates the two id tables and still accepts the legacy shape.
- Identity: `gh:<id>` via `github_actor_key`, `actor_source` on the reducer including the
  classifier-batch path, `_actor_record` normalising `databaseId` vs `id`, `bot:copilot` via a
  stable `gh:copilot` key.
- `ref_digest_repo` (stack edges survive the rename), atomic ETag persistence, the injected sleep,
  `retry-after` from the header only (so a non-JSON `403` is fine), bounded look-ahead with
  reduction in submission order.
- `_ensure_head_commit`, `observed` on `PRREV`, `resolved_observed` → `observed: snapshot` on
  THREAD, `dismissed_by`/`dismissed_review`, `reopened`/`draft`, `SOURCES` + the widened shapes,
  `--github`/`--since`/`--repo` scoping, `_partial_exit` (it just cannot see F1's shape).

## Release risk

The store cannot be corrupted by this phase — the per-PR cursor is not written for a PR that was
not read — but the hole is **invisible and self-perpetuating**: a run that reads nothing still
advances the repo watermark and caches the pages, so the next run reads nothing either, and
`--full` (the obvious remedy) is defeated by the same cache. If a live run already touched a real
store, the fix must be followed by deleting `github-etags.json` (or fixing F3 first) and
confirming `prs_kept == prs_seen`; otherwise the history stays absent until each PR's `updated_at`
moves. After the first good run watch four numbers: `prs_failed` (must be 0 before any watermark
advance), `prs_kept` vs `prs_seen`, the fidelity split (`pushes_force` / `pushes_inferred` /
`dismissal_setting_unknown`), and `graphql_points` against the 5,000/hour budget. Then re-read one
long-lived PR by hand: if its timeline exceeds 100 items (F4), its merge event is simply missing
and nothing reports it.
