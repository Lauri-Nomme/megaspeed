# Review 104 — GitHub as an ingest source

Reviewed against PRD **HEAD `f73338d`**, code at `31a4a20` (only the PRD and `tools/gh_probe.py` differ between them). Probe results of 2026-12-22 are used as evidence; everything else cites `file:line` in this repo.

**Verdict:** the store *is* forge-neutral and the phase-0 idea is right, but the PRD sells three "renames" that are not renames, its central assumption (§4: same number = same PR) is an unchecked premise that fails *silently*, and two reported metrics (approval loss, review rounds) change meaning at the handover with no gap marker. Parity "row for row" cannot be demonstrated with the committed goldens: they exercise none of the paths the GitHub adapter will use.

**Changes since the previous draft.** Withdrawn: "no API exposes force pushes" — §3 no longer claims it, `head_ref_force_pushed` is real and measured. Narrowed: the budget finding (5 points per 5 PRs at `first: 100` is measured and honest for those PRs; the tail never was). Added: the head baseline the new timeline/snapshot split depends on has nowhere to live (F7), and the timeline duplicates the reviews/comments/commits connections (F11).

---

## S1

### F1. §4 "same number = same PR" is assumed, never verified — and a miss merges two PRs (Q4)
`objects` is keyed `(object_type, object_id)` and written `INSERT OR REPLACE` (`store.py:203-212`); the PR id embeds the number (`pipeline.py:426`). If GitHub's `#1042` is a different PR (one unmigrated PR renumbers everything above it; GitHub numbers issues and PRs from **one** sequence), `rename-repo` does not make a second row — it replaces the old one, so one PR object carries the new PR's `created_at`/`actor`/`ticket_keys`/`head_commit` with the old PR's events. `cycle_time` = `pr_merged − pr_opened` then pairs two PRs (`analysis/rules.py:903`, `analysis/tickets.py:282-286`), the PR→ticket join silently changes (`tickets.py:284-290`), `review_rounds` is re-derived across both histories (`pipeline.py:1569-1606`), and `verify` passes (`store.py:1029-1036`).
**Fix:** rename from the migration tool's `{dc→github number}` map and refuse unmapped numbers; check collisions per parsed `#<n>`; Phase 3 asserts PR *count* and per-PR `(created_at, closed_at, ticket_keys)` equality, not "metrics equal", which cannot see a swap.

### F2. `approval_lost` becomes unmeasurable across the boundary, and the drop reads as improvement (Q1, Q8)
The probe saw **no** `review_dismissed` in 18 PRs; the event exists only when branch protection dismisses stale approvals. DC emits `pr_unapproved` for every push-reset approval, so approval-loss rate is live today and goes to ~0 after the handover for a repo without that setting — reported as "pushes stopped costing approvals", a forge-configuration artefact. §3's "a repo that keeps approvals emits none — the truth about that repo" is true of the repo and false of the metric.
**Fix:** carry `pushes_without_dismissal` / `dismissal_setting_unknown` in the run report and in `gaps`, keyed to source and handover date, so a cross-boundary rate is refused rather than shown; name the setting, and say Phase 2's dismissal fixture needs a lab repo with it enabled.

### F3. §4.3's per-PR cutoff deletes *observations*, so thread state is lost permanently (Q2)
The `threads` dict is filled only in the `COMMENTED` branch (`pipeline.py:543-560`) and THREAD rows are emitted only from it (`787-864`); DC expresses a resolution as a `COMMENTED`/`UPDATED` activity that emits no event but rewrites the object (`632-635`, `549-560`). Cut before the opener and: opener before cursor + resolution after → **no THREAD row**, so the store keeps `state=open`, `closed_at` NULL, `thread_outcome=unresolved` forever (`818-839`) and `question_answered` never fires (`1308-1310`). A dismissal after the cursor is fine (fresh timestamp survives); an **edited** comment is never re-labelled (GitHub has no edit activity), so `comment_type` freezes at first read; head moved before the cursor and merged after → merge emitted, push not → `review_rounds` is a floor.
**Fix:** cut only what has no immutable id, i.e. `pushed` snapshots — everything else already upserts by natural key (`store.py:238-333`); always observe, so objects and thread state are emitted, and state the "labels are as-of-first-read after the handover" caveat.

### F4. `gh:{id}` is unreachable through `pseudonym.py`; the natural adapter shape collapses every GitHub user into one person (Q7)
`pseudonym()` has one source branch (`source == JIRA`) and otherwise calls `actor_key()` (`pseudonym.py:190`), keyed `name` → `emailAddress` → `displayName` → **`bb:unknown`** (`73-86`). A GitHub user dict (`login`, `id`, `type`) has none of those, so: raw dict → every GitHub user gets key `bb:unknown` and the first allocation is returned for all the rest (`190-193`) — **one pseudonym for every GitHub human**, which `verify` cannot see (`store.py:771` accepts the shape). Set `name=login` (which `classify_actor` needs anyway, `pipeline.py:91-100`) → key `bb:login` → `_link` sees `source == "bb"`, skips every existing `bb:` entry (`207-213`) and links nothing: everyone the DC store knows gets a **second** pseudonym, the opposite of the Phase-3 test. `_user_tokens({login,id})` is the empty set (`143-159`), so `_link` returns `None` at `205-206` and §5's commit-email match can never fire for a review author (the PR APIs return no email). And `gh:1042`'s key token is a bare number (`116`), so any legacy numeric token intersects to exactly one candidate (`212-217`) — a silent cross-forge merge.
**Fix:** `GH = "gh"` + `github_actor_key()` (`gh:<id>`) + `pseudonym_github()`; read `login` and an explicit `email` in `_user_tokens`; reject numeric tokens in `_identity_tokens`; three unit tests before Phase 3.

---

## S2

### F5. Object-id grammar: `PRREV` is positional and `THREAD` is unbuildable from GraphQL (Q3)
`PRREV:{repo}#{pr}:{push_index}` with `push_index = rounds + 1` (`pipeline.py:1353`, `524`, `713`) plus `INSERT OR REPLACE` (`store.py:203-212`) means that after the cutoff `rounds` restarts at 0 and `…#42:1` **replaces the 2024 revision** (head_commit, created_at, actor, push_class); the object count stays right so no metric notices, and `verify` accepts it. `THREAD:<repo>#<pr>:<int>` is pinned by `store.py:773-776` (enforced at `importer.py:224`), but GraphQL threads have only an opaque node id (`PRRT_…`) — the numeric `databaseId` is on the comments — and issue-comment vs review-comment ids come from different tables and can collide, merging two threads into one object.
**Fix:** `push_index` from `max(existing)+1` or a content-addressed id, and widen the shape to `#\d+:(?:r|c)?\d+`; both are store changes the PRD does not budget.

### F6. `rename-repo` misses the one thing a rename cannot fix: the ref digests (Q3)
`ref_digest` is `HMAC(pepper, "repo|branch")` (`pipeline.py:111-141`), stored as `source_ref`/`target_ref` (`456-461`) and deliberately unkeyed-free. After the rename every new digest uses the new label, so the same branch gets two digests across the handover and the stack edge (`analysis/stack.py:16`) breaks exactly there — unfixable in SQL, since the import side must not hold the pepper. Full inventory (the PRD lists six): `events.repo`, `events.event_key` (PK), `objects.repo`, `objects.object_id` (PK part), `event_objects.object_id`, `annotations.scope`, **`objects.attributes.source_ref|target_ref`**. `ingest_runs` holds no label and `schema.sql` has no secondary indexes, but PK updates are delete+insert into the ART index, so the collision assertion must run **inside** the transaction (no lock exists).
**Fix:** caveat the digests in §4.1 or key `ref_digest` on the tenant before the rename; record the rename so a re-run is distinguishable from a no-op; parse `#<n>` — never `LIKE 'DEMO/w%'`, or `--to DEMO/widget-core` rewrites the wrong repo and a retry rewrites twice.

### F7. The head baseline the timeline/snapshot split needs has nowhere to live
§1/§2 now lift a force push out of the snapshot into an exact `pushed` (`observed: "timeline"`) with `old` = "the last head we saw". Nothing stores that head: `prs.json` entries are `{state, updated_date, done, ticket_keys, run_id, scraped_at}` (`scrape.py:400-414`) and `PRREV.head_commit` is the *old* head (`pipeline.py:1363` reads `fromHash`). So on the first GitHub run either every PR reports a false push, or one force push is emitted twice — as `gh:pushed:<timeline-id>` and as a snapshot delta with an observation-instant id, which upsert cannot dedupe.
**Fix:** store the baseline (`prs.json`, or the PR object's `head_commit` at handover) and specify that the snapshot delta is suppressed for any head change a timeline event in the same read accounts for.

### F8. Commit truncation corrupts `head_commit` and severs build→COMMIT (Q8)
§2 asks `commits(first: 100)`; `head = commits[-1]["id"]` after sorting by *author* timestamp (`pipeline.py:431`, `1408-1420`); `_build_status` links `COMMIT:{sha}` only if the sha is in `commit_ids` (`1333-1334`). On a 250-commit PR `head_commit` becomes the 100th commit by date (wrong, shape-valid, `verify` silent) and every check on the real head attaches to the PR but no COMMIT.
**Fix:** take `head_commit` from the PR node (`headRefOid`) and link builds to it unconditionally; state the caps (GraphQL: our own `first:`, paginated; REST: 250, documented but unmeasured — F15).

### F9. `review_rounds` changes definition, not just population (Q1)
§1 maps dismissal to `approval_lost(cause="manual")`; `pr_unapproved` with `cause != "push"` counts as a round (`pipeline.py:1503`), while DC's push-dismissal is `cause="push"` (`686`) and is not counted (`1500-1504`) — one extra round per dismissal, permanently. `pr_unapproved.actor` means "the approver who lost it" in DC (`688`) but "the maintainer who dismissed" in §3: one column, two meanings. And `approvals`/`pushed_since` (`506-509`) is reducer state that *decides* `cause`, so a payload-borne `cause` makes `685-690` a behaviour change, not a rename.
**Fix:** derive `cause` from the dismissed review's commit vs the current head; keep the dismisser in a `dismissed_by` attribute (needs `ATTRIBUTE_SPEC` + `ACTOR_TOKEN` — another taxonomy touch).

---

## S3

### F10. The goldens cannot prove P3 "row for row" (Q1)
Counted from `tests/fixtures/parity/fixture-40.json` (351 events / 34 PRs, one run, no cursors): `build_status` **0** (`fixtures.py:207-392` never emits `BUILD_STATUS`); `question_raised`/`question_answered` **0**; `pr_unapproved cause="manual"` **0** (only `cause=push`, 24); `approvals_lost` **0 rows**, so `derive_approvals_lost` never fires; `thread_outcome` other than `unresolved` **0** (`anchor_changed` never set, so `acted_on`/`rejected`/`walked_back` have no golden at all); rescope-shaped `UPDATED` (`pipeline.py:711`) **0**; `commentAction=DELETED` **0**; and `content_hash` is **excluded** (`tests/parity_support.py:19-22`), so an adapter hashing a different record still passes. `hans-capture.json` is 7 events / 2 PRs, and nothing runs the scraper twice, so the checkpoint chain is untouched by parity.
**Fix:** add a `BUILD_STATUS` capture, a manual unapproval, one resolved+diff-moved thread, a rescope-shaped `UPDATED`, and `content_hash`; if it stays out, drop "row for row" from P3 and define "identical".

### F11. Where "only the dispatch names change" is false (Q1)
`reduce()` is typed on `bitbucket.PullRequest` and reads DC fields (`pr.pr["fromRef"]`, `properties.mergeCommit`, `megaspeedDiffSize`, `closedDate`: `pipeline.py:431-470`), so the input object changes too. The activity is read **as a dict** at ~30 sites (`"comment"`, `"user"`, `"commentAnchor"`, `"addedReviewers"`, `"previousFromHash"`, `"megaspeedPatchId"`: `510-763`, again in `_classify_batch` `945-996`); `sorted(activities, key=…createdDate…)` (`479`) and `natural = f"act:{id or index}"` (`516`) go away with the dataclass. `_event_order`'s `:act:(\d+)` (`1441-1453`) is dead for `gh:` keys, so same-instant ordering degenerates to lexicographic over `gh:approved` < `gh:commented` < `gh:merged` < `gh:pushed` — arbitrary, not causal — and both derived passes sort by it (`1479-1505`, `1520-1535`). Four of sixteen kinds have no store activity: `reopened`, `drafted`, `ready` (`taxonomy.py:28-60`), which `--verify` and the import gate reject (`store.py:845-847`). And the **timeline duplicates other connections**: the measured types include `commented`, `committed` and `reviewed` alongside the reviews/comments/commits connections, so pick one source per kind or every event is doubled under two legitimate ids.
**Fix:** add a monotonic `seq` to `Activity`, name the `ACTIVITIES` additions (taxonomy bump), and say which source wins per kind.

### F12. Budget: the measurement is honest for those PRs; the tail was never measured (Q5)
540 queries and 27 list pages are correct. The probe's query is the real shape — four `first: 100` connections plus nested thread comments (`tools/gh_probe.py:270-273`) — and cost **5 points for 5 PRs, 1.0 s**, which implies GitHub charges by *returned* nodes: those PRs returned <100 nodes each. The tail: a 300-comment PR returns ≥300 nodes → **≥4 points** and needs **3 query rounds** (connections cap at `first: 100`), so "≤1 query per changed PR" (§6) is false there. At a 10% heavy tail, `0.9×1 + 0.1×6 ≈ 1.5 points/PR` → ≈**4,050 points**, ~80% of the hourly budget: it fits with ~20% headroom; at 20% heavy it is ≈5,400 and does not. Wall clock: 540 × 1.0 s ≈ 9 min serial holds for small batches only — five 300-comment PRs move ~7,500 nodes and approach the 10 s timeout, so a timeout-and-split path is required and unspecified. "~900 points/min" is the REST secondary limit; GraphQL's is 2,000.
**Fix:** state points per PR as a distribution (median 1, p90 ~6), and assert `extensions.rateLimit.cost` plus pagination rounds on a fixture with one 300-comment PR.

### F13. Sleeps vs the checkpoint chain: the chain is safe, its inputs are not (Q6)
`checkpoint()`'s commit-marker order is genuinely crash-safe (`scrape.py:1618-1675`) and `_unchanged`'s strict `>=` plus the per-PR cursor is right (`903-947`). But there is **no lock** (`scrape.py:84-87`), so a run sleeping to `x-ratelimit-reset` holds `complete:false` for hours and a second run reads that as a *crashed* run, resumes it, appends to the same spool, and can commit `complete:true` from a half-walk. `prs.json` **fails open**: `save()` is a plain `write_text` (`415`) and a truncated file loads as `{}` (`349-352`) — the cursor the cutoff depends on, lost with no recovery (the chain covers only the spool), after which the whole history is re-emitted under `gh:` ids. The ETag cache (measured real, 304 free) lets run B skip a page it never read from run A's entry. And `cursor-adopt` will not save the backfill: a migrated repo sets `updated_at` to the import instant, so every PR reads as moved.
**Fix:** take the state-dir lock (or a pid+heartbeat so a live run is never resumed), write `prs.json` atomically, abort on a corrupt one, and say the first GitHub run is a full backfill by construction.

### F14. `repository(pullRequest:)` aliases fail independently, and Copilot needs an actor
`Query.pullRequest` does not exist (measured), so five PRs are five aliases under one `repository(owner:, name:)`: a `null` alias (deleted/transferred PR) or an `errors[]` entry must not lose the other four, a `repository`-level failure loses all five, and a partial response must **never** advance the per-PR cursor — F1's failure mode with a network cause. Separately, `is_copilot_code_review` is a *review*-level flag and `classify_actor` (`pipeline.py:79-101`) reads only the user dict, so a Copilot review attributed to a user account is human; worse, `pr_needs_work` has **no bot guard** (`692-695`), so a Copilot `CHANGES_REQUESTED` puts a bot in the ball court as the holder.
**Fix:** batch per repo, check `errors[].path`, retry failed aliases, make "batch complete" a precondition for the cursor write; `ACTOR_KIND` needs no new member — synthesize `bot:copilot` (`ACTOR_TOKEN` already allows it, `taxonomy.py:214-216`).

---

## S4

### F15. §3's remaining claims, after the measurement (Q8)
- **list row has no diff size** — measured true (36 fields), so the pre-filter is right *and* `lines_added/removed` (`pipeline.py:465-469`) is detail-only: an unchanged PR keeps a stale diff size. Document it as "as of the last detail read".
- **conditional list request is free** — measured true (`ETag` → 304). Keep the lever.
- **`head_ref_force_pushed`** — measured true: `created_at`, `actor`, **new** `commit_id`, no old sha. So `observed: "timeline"` is exact for *when/who/where-to*, never *from*; say exactly that in §1's payload docs and keep `old_head_unreachable`.
- **`review_dismissed`** — not observed; the documented type exists, but "skip cleanly" is not enough (F2): the metric needs a gap marker.
- **`merged_by`** — measured present on the detail, nullable (deleted user, merge queue); `merged` still comes from the timeline. ✔
- **`mergeable_state` from GraphQL** — wrong name. REST has it (measured, `tools/gh_probe.py:191`); GraphQL has `mergeable: MergeableState` and `mergeStateStatus: MergeStateStatus`.
- **`/pulls/{n}/commits` capped at 250** — documented, unmeasured (9 of 9 in the sample). Verify by comparing the response length with `PullRequest.commits.totalCount`, which the probe's batch already requests (`tools/gh_probe.py:270`), on the PR with the largest `totalCount` until `totalCount > 250` is in hand; assume the cap meanwhile.
- **`head_ref_deleted` / `head_ref_restored`** — read but no `kind` in §1 → silently dropped, contradicting P4. Map or remove.
- **`severity`** — GitHub has no `BLOCKER`, so the deterministic override at `pipeline.py:1207-1211` is unreachable: `comment_type=blocker` is classifier-only and blocker rates are not comparable across the handover. Add the row.

---

## Answers to the eight questions, one line each

1. **Parity** — not demonstrable from these goldens; "dispatch rename" is a rewrite of the input object, the activity reads, the ordering, and the `cause`/`push_index` state (F3, F5, F9, F10, F11).
2. **Cutoff** — sound only for `pushed`; as written it drops THREAD openers, so resolutions and thread outcomes are lost forever (F3).
3. **rename-repo** — misses the ref digests (unfixable in SQL), needs the assertion inside the transaction, is not idempotent, and needs a wider id grammar (F5, F6).
4. **Numbering** — the store cannot detect a wrong number and replaces rather than duplicates; unverified risk, not a premise (F1).
5. **Budget** — 540 requests honest, 1 point/PR measured on ordinary PRs, tail unbounded, multi-page PRs break "≤1 query"; 10% heavy fits with ~20% headroom (F12).
6. **Sleeps** — the chain is safe, but no lock, `prs.json` fails open, ETag sharing, and `cursor-adopt`'s premise is wrong (F13).
7. **Identity** — worse than a missed link: either one pseudonym for all GitHub users or none of them linking to the existing store (F4).
8. **Fidelity** — force pushes are now correctly claimed; `mergeable_state` and the 250 cap are wrong/unverified; dismissal needs a gap marker, not a skip (F2, F15).

---

## Does not need changing

- The activities already being forge-neutral: `pr_opened/pushed/approved/…` needs no schema change.
- `Activity(kind, at, actor, natural, payload)` and the per-forge `natural` namespace (`EVENT_KEY_RE`'s natural part already admits `gh:a:b:c`, `taxonomy.py:239-242`).
- The checkpoint commit-marker order and the chain/lost-spool recovery (`scrape.py:1618-1675`) — the best part of the design; it survives a sleep as long as nothing else writes the state dir.
- `_unchanged`'s strict comparison plus the per-PR cursor as the second half of the ambiguity (`scrape.py:903-947`).
- The measured levers: no diff size on the list row, `per_page=100` + `Link`, conditional requests.
- `SOURCES` + provenance: adding `github` is one edit (`importer.py:57` re-exports `store.SOURCES`); `token_env`/`base_url`/`api_version` is the right config shape.
- `tools/gh_probe.py` itself, and the decision to put measurements next to the claims.
- Including `annotations.scope` in the rename list — a rename truly must touch it.
