# 104 — GitHub as an ingest source

Status: **implemented (v0.54.0)** after three adversarial review rounds
(`docs/review-104.md`, `-phase0`, `-phase1`, `-phase1-fixes`). GitHub support for
the PR side of the ingest; the Jira side is unchanged.

## Problem

The scrape side is Bitbucket Data Center's shape end to end. `ingest/pipeline.py`
dispatches on DC's `activity.action` vocabulary (`OPENED`, `RESCOPED`,
`COMMENTED`, `APPROVED`, `UNAPPROVED`, `NEEDS_WORK`, `UPDATED`, `REVIEWED`,
`MERGED`, `DECLINED`, `BUILD_STATUS`); the reducer turns those into the store's
events. GitHub has none of those: there is no `RESCOPED`, no `UNAPPROVED`, no
activity id, no `commentAnchor`, no `severity`.

The store itself is already forge-neutral — `pr_opened`, `pr_pushed`,
`pr_approved`, `pr_unapproved`, `pr_needs_work`, `pr_merged`, `pr_declined`,
`reviewer_changed`, `build_status`. The neutrality stops exactly one layer too
late: at the reducer's input.

So the work is two things, in this order: make the reducer's input a contract,
then write a GitHub adapter that produces it.

## Principles

- **P1 — The reducer's input is a contract, not a forge.** One semantic activity
  list; the reducer never learns the words `RESCOPED` or `synchronize`.
- **P2 — Performance is a requirement, not a cleanup.** Minimise requests,
  latency and total run time, without dropping fidelity that the store can
  represent and the analysis uses (§6). A request that cannot change an answer
  is a defect.
- **P3 — Parity is proved, not asserted.** The DC adapter reproduces today's
  bundles row for row before any GitHub code lands (phase 0).
- **P4 — The PR's own history is exact; only the head is observed.** Every fact
  a PR carries as an event — reviews, both comment kinds, reviewer add/remove,
  draft/ready, reopen, dismissal, merge, close — is read with its own timestamp
  and actor. A force push is the one thing no read API exposes, so it is
  **observed** between runs and labelled as such.
- **P5 — The forge's data model is not the domain's.** A PR is not an issue
  here, whatever the URL path says: any resource that describes a PR is read,
  including the ones filed under `/issues/`.
- **P6 — One repo, one person, across the forge change.** PR numbers are
  continuous, so a PR keeps its identity; a human keeps their pseudonym.
- **P7 — Airgap and crash safety are inherited.** Same state files, same
  checkpoint chain, same import gate and contract verify.

## Decisions

### 1. The neutral activity contract (`ingest/forge.py`)

The reducer consumes `list[Activity]`:

```python
Activity(kind, at, actor, natural, payload)
```

| `kind` | payload | DC source | GitHub source |
|---|---|---|---|
| `opened` | — | `OPENED` | PR `created_at` |
| `pushed` | `old`, `new`, `target`, `observed` (`timeline`\|`snapshot`) | `RESCOPED` (`previousFromHash→fromHash`) | timeline `head_ref_force_pushed` (exact, new sha only) or head change (`snapshot`) |
| `commented` | `thread`, `anchor` (`file`\|`general`), `body`, `reply_to`, `resolved`, `resolved_at` | `COMMENTED` | review comments + conversation comments |
| `approved` | — | `APPROVED` | review `APPROVED` |
| `approval_lost` | `cause` (`push`\|`manual`), `review` | `UNAPPROVED` | timeline `review_dismissed`, or head moved with stale-approval dismissal |
| `changes_requested` | — | `NEEDS_WORK` | review `CHANGES_REQUESTED` |
| `review_requested` / `review_unrequested` | `person`, `team` | `UPDATED` roster diff | timeline `review_requested` / `review_request_removed` |
| `review_submitted` | `state` | `REVIEWED` | review `COMMENTED` |
| `merged` | `commit`, `merger` | `MERGED` | timeline `merged` + `merge_commit_sha`, `merged_by` |
| `declined` | — | `DECLINED` | timeline `closed` without merge |
| `reopened` | — | — | timeline `reopened` |
| `drafted` / `ready` | — | — | timeline `converted_to_draft` / `ready_for_review` |
| `build` | `commit`, `result` | `BUILD_STATUS` | check suites/runs + commit statuses |

The reducer's per-kind bodies stay as they are; only the dispatch names change.
`natural` keeps the same shape so `event_key` continuity holds inside a source,
and is **namespaced per forge** (§4) so the two forges can never mint the same
key.

### 2. The GitHub read path

Everything that describes a PR is read. Nothing else on the forge is.

| class | resource | endpoint | what it gives |
|---|---|---|---|
| walk | PR list | `GET /repos/{o}/{r}/pulls?state=all&sort=updated&direction=desc&per_page=100` | cheap rows (`title`, `body`, `head.ref`, `draft`, `state`, `updated_at`, `requested_reviewers`); early stop below the watermark |
| detail | one PR | GraphQL `pullRequest` node (or `GET /pulls/{n}`) | `additions`/`deletions`/`changed_files`, `draft`, `merged`, `merged_by`, `merge_commit_sha`, `mergeable_state` |
| history | **PR event stream** | GraphQL `timelineItems` (REST `GET /issues/{n}/timeline` — the path is the forge's conflation, the content is the PR's) | `review_requested`, `review_request_removed`, `ready_for_review`, `converted_to_draft`, `review_dismissed`, `reopened`, `closed`, `merged`, `head_ref_deleted`, `head_ref_restored` |
| append-only | reviews | PR `reviews` | `state`, `submitted_at`, author, review id |
| append-only | review comments | PR `reviewThreads { comments }` | thread, anchor, `in_reply_to`, **`isResolved`/`isOutdated`** |
| append-only | conversation comments | PR `comments` (REST `/issues/{n}/comments`) | general comments: author, body, timestamp; no anchor, no resolution |
| append-only | commits | PR `commits` (GraphQL, first: 100) | messages, authors, dates |
| append-only | CI | check suites/runs + commit statuses on the head sha | `build` events |
| snapshot | head sha (defensively: `state`, `draft`, roster) | the PR node | diffed between runs → `observed: "snapshot"`; a force push is lifted out of the snapshot into an exact `pushed` event |

Both comment kinds are read, and the reducer treats them as it already treats
DC's: a review comment is a `THREAD` with `anchor_class=file` (resolvable,
outcome measurable from diff movement), a conversation comment is a `THREAD` with
`anchor_class=general` (never resolvable, so its outcome is the classifier's or
`unresolved`). Dropping the general kind would lose the largest share of a PR's
dialogue.

**Not read on purpose**, and counted in the run report as `not_read`: PR files
(3000-file cap, and the PR object already carries additions/deletions), labels,
milestones, assignees, team rosters, and the issue tracker. These are the PR's
metadata, not its history; nothing in the analysis reads them, and the closed
vocabulary has no place to put free-text label names.

The **walk** stays REST because it paginates cheaply and supports the early
stop; the **per-PR detail** is GraphQL because one query returns the timeline,
reviews, threads, comments and commits together instead of ~6 REST calls (§6).

Measured against a live repository on 2026-12-22 (`tools/gh_probe.py`, which
prints field names and counts only):

| claim | measurement |
|---|---|
| the list row carries diff size | **false** — 36 fields, no `additions`/`deletions`; the detail has both |
| a conditional list request is free | **true** — `ETag` present, `If-None-Match` answered `304` |
| the event stream carries reviewer changes | **true** — `review_requested`, `review_request_removed`, `reviewed`, `merged`, `closed`, `committed`, `commented` observed |
| a force push is exposed | **true, both heads** — the REST timeline event carries only the new sha, but the GraphQL `HeadRefForcePushedEvent` carries `beforeCommit` **and** `afterCommit`, plus `id`, `actor` and `createdAt` |
| the batched detail entry point | `Query.pullRequest` **does not exist**; the query must go through `repository(owner:, name:) { pullRequest(number:) }` |
| the batch cost | **5 points for 5 PRs** (1/PR) in **1.0 s** — see §6 |
| bot detection | `user.type == "Bot"` plus a review-level `is_copilot_code_review` flag |

A sweep of every PR in five repositories (18 PRs) saw these timeline event
types: `opened`-era `committed`, `commented`, `review_requested`,
`review_request_removed`, `reviewed`, `merged`, `closed`, `assigned`,
`cross-referenced`, `head_ref_deleted`, `head_ref_restored`,
`head_ref_force_pushed`. No `review_dismissed` occurred in that sample, so the
dismissal path rests on the documented type — the adapters must emit
`approval_lost` from it and skip cleanly when it is absent.

The probe stays in `tools/` so the same facts can be re-checked on any
repository before an implementation decision depends on them.

Synthetic activity ids: `gh:<kind>:<immutable-id>` — a review id, a comment id,
a timeline event id, a sha, or the observation instant for a snapshot change.
Immutable inputs make a re-run idempotent; the `gh:` prefix makes a cross-forge
collision impossible.

### 3. What GitHub cannot tell us

| DC fact | GitHub | decision |
|---|---|---|
| every push, with the old head | a **force** push is an exact event with **both** heads (`beforeCommit`/`afterCommit`); a fast-forward push is not an event at all | `pushed` carries `observed: "timeline"` with `old = beforeCommit` and `new = afterCommit` for a force push; a head move with no event is `"snapshot"` with `old` = the head we recorded. The report exposes `pushes_force` (both heads known) beside `pushes_inferred` (snapshot deltas) and `pushes_unobserved_h` |
| push classification (`pure_rebase`/`content`/`conflict`) | needs the old sha, often unreachable after a force push | classify when the old sha is fetchable from the mirror, else `other` with `reason: "old_head_unreachable"` |
| approvals cleared on push | only if the repo dismisses stale approvals; the event then carries the dismissed `review` and the `pullRequestCommit` | `approval_lost` with `cause` derived from `pullRequestCommit.oid` vs the current head (equal → push, different → manual), the review id, the timestamp and the actor; a repo that keeps approvals emits none — the truth about that repo |
| `NEEDS_WORK` severity | none | `changes_requested` is `mandatory` by definition |
| comment `severity: BLOCKER` | absent | `comment_type` from the text classifier is the only severity-like label |
| conversation comments resolvable | not resolvable, no anchor | `anchor_class=general`; outcome from the classifier or `unresolved` |
| bot detection by configured slugs | `user.type == "Bot"` / `*[bot]` | deterministic, no config |
| merged-by a queue | `merged_by` may be null | merger omitted, `merged` still emitted from the timeline |

`review_rounds` and `first_review` keep their definitions; their population shifts
from "every push" to "every observed push plus every review". The one digest that
reads them gains a source caveat in `gaps`, once.

### 4. The same repo, continuous numbering

Every PR exists on GitHub with **the same number** it had on the old forge, so a
PR keeps its identity and the repo stays one repo. Three mechanisms:

1. **A one-time repo rename in the store** (`ingest rename-repo --from A --to B`):
   updates `events.repo`, `events.event_key`, `objects.object_id`, `objects.repo`,
   `event_objects.object_id` and `annotations.scope` in one transaction, after
   asserting that no target id exists. Continuous numbering makes collisions
   impossible; the command verifies it rather than assuming it. The result is one
   repo label everywhere, so every query stays simple and no metric splits in two.
   A read-time `repo_aliases` fallback exists for a store that is not renamed, but
   it is the inferior path: two labels for one repo means two PR objects per
   number, which double-counts anything that aggregates PRs.
2. **Cursor handover** (`ingest cursor-adopt --from bitbucket-dc --to github`):
   copies the per-PR cursor (`{state, updated_date, done}`) into the GitHub
   source's namespace, so the first GitHub run fetches only PRs that moved since
   the last old-forge run instead of re-fetching a repo-sized history.
3. **A per-PR activity cutoff**: for a PR with a cursor, the adapter emits only
   activities at or after it. Without this, a PR that moved once would re-emit
   its whole earlier history under new natural ids — duplication no later query
   could undo. The cutoff is per PR, not per run.

`natural` ids are forge-namespaced (`gh:`), so a renamed PR object can hold old
and new natural ids side by side without a key collision.

### 5. Identity

- **Key:** `gh:{user.id}` — numeric, immutable. `login` is display only: it is
  renameable, and an enterprise may prefix it.
- **Linking:** `ingest pseudonym-rebind --identity <map> --report <out>` runs
  before the first GitHub import, matching by, in order: (a) **commit author
  email**, the strongest signal and the address the Jira entries already carry;
  (b) a `users.noreply.github.com` address decoded to `{id}+{login}` (display
  only, never a link); (c) a normalised display name, only when exactly one
  existing entry matches. Ambiguous matches are **reported, never guessed** —
  the existing allocate-on-ambiguity rule stands.
- The API does **not** guarantee a readable user email, and organisation/user
  enumeration may be restricted. The design therefore never depends on either:
  commit emails and the identity map are the only linking inputs.
- **Bots:** `type == "Bot"` or a `[bot]` login → `ACTOR_KIND=bot` before any
  text classification.
- Acceptance: a person who reviewed on both forges resolves to **one**
  pseudonym end to end (ticket → PR → review → person digest).

### 6. Performance budget

The cost model is the design constraint, so it is stated as one.

Per PR, steady state:

| case | requests | notes |
|---|---|---|
| unchanged | **0** | the cursor says so; no detail call |
| changed | ≤ 1 batched GraphQL | five PRs per query; timeline, reviews, both comment kinds, commits and check suites in one round trip |
| first sight (backfill) | ≤ 1 batched GraphQL | same shape; the per-run budget is what changes |

Per run:

| case | requests |
|---|---|
| idle repo (nothing new) | **1 list page per repo**, plus nothing |
| small delta (20 PRs) | ~4 list pages + ~4 batched queries |
| full backfill (2.7k PRs) | ~27 list pages + ~540 batched queries ≈ **2.7k points, ~10 min** wall (measured: 5 PRs cost 5 points and 1.0 s) |

Levers, in order of effect:

1. **Skip unchanged PRs entirely** — the cursor is the biggest lever; a run over
   a quiet repo is one request per repo.
2. **Batch per-PR detail** — GraphQL aliases return five PRs per request. The
   measured cost is **1 point per PR** (5 points for 5 PRs) on ordinary PRs,
   rising with `ceil(resources/100)` on comment-heavy ones; a 2.7k-PR backfill
   is ~540 requests instead of ~16,000, and fits inside one hour's 5,000-point
   budget at the measured rate.
3. **Conditional requests on the list walk** (`If-None-Match` + a per-URL ETag
   cache): a `304` costs no rate-limit budget.
4. **`per_page=100` + `Link: rel=next`** and no double pagination.
5. **Fetch nothing that cannot change an answer**: no PR files, no per-commit
   endpoints, diff size from the PR object instead of a git `numstat`.
6. **Bounded concurrency** (default 4, max 8) inside the secondary limits (≤100
   concurrent, ~900 points/min), order preserved so a resumed run is
   deterministic.
7. **Wait, do not fail**: `x-ratelimit-remaining: 0` → sleep to
   `x-ratelimit-reset`; `403` + `retry-after` → honour it; the checkpoint chain
   makes an overnight wait resumable.

Explicit non-goal: push classification still needs a git fetch, but only for
PRs with an observed push, and only for the shas involved (never the whole
branch) — so it inherits the existing cache and costs nothing on a quiet run.

### 7. Configuration and provenance

```toml
[github]
base_url = "https://api.github.com"     # Enterprise Server would differ
token_env = "GH_TOKEN"
repos = ["owner/repo"]
api_version = "2022-11-28"
since = ""                              # optional lower bound on created_at
concurrency = 4
```

- CLI: `ingest scrape --github` (mirrors `--jira-cloud`), `--repo owner/repo`
  repeatable, `--since`, `--no-push-class`.
- `--since` filters on **creation** and is the blunt instrument: a PR opened
  before the bound and updated or merged after it would be skipped entirely. It
  exists for a repository whose history was imported wholesale; the normal path
  is the **per-PR cursor handover** (§4), which cuts by observation and therefore
  keeps a PR that crosses the boundary. Say so in the output: a run with
  `--since` prints how many open PRs it skipped for being older than the bound.
- Source label `github`; `SOURCES` gains it; **not** repo-scoped, so the ticket
  key pre-filter applies exactly as it does for a live DC scrape.
- Provenance (prd/101 §4) prints base URL, repos, since, concurrency, token
  presence, and the request budget for the planned run.
- Auth: a PAT is phase 1 (one header). An app installation is the phase-2 option
  if the hourly ceiling binds; it also survives the person who minted the token.

## Not in scope

- **The issue tracker.** No issue list, no issue bodies, no issue metadata. A PR
  is read in full — fields, event stream, reviews, both comment kinds, commits,
  CI — regardless of which URL path the forge files a resource under.
- **Writing to the forge** (no comments, labels or merges).
- **Exact push history** from a webhook or an Actions feed. It is the only way to
  recover pushes the poll misses; the seam is reserved (`pushed.observed`), and
  it is a phase-4 decision, not part of this one.
- **GraphQL for the list walk** (only for per-PR detail).
- **Rewriting historical object ids** beyond the one-time repo rename in §4.
- **Storing PR labels, milestones and assignees.** They are read from the PR
  object but have no closed-vocabulary home and no analysis consumer; adding
  them is a taxonomy decision, not an ingest one.
- **UI work.** Pages read the store; nothing on screen is forge-shaped.

## Phases and acceptance

### Phase 0 — the neutral contract, DC parity

`Activity` + a DC adapter; the reducer's dispatch is ported. Accept when:

| test | expectation |
|---|---|
| replay every capture in the corpus | events and objects rows byte-identical to today's bundle (same sha once run id/as_of are excluded) |
| the DC scrape suite | green with no assertion edited |
| a fixture covering every DC action | exactly today's events |

If parity cannot be shown, the contract is wrong: stop and fix it, never
special-case the adapter.

### Phase 1 — the read path

| test | expectation |
|---|---|
| a recorded PR fixture | the same event kinds a DC capture of the same story produces |
| key pre-filter | a PR with no ticket key costs one list row, zero detail calls |
| early stop | a page entirely below the watermark costs no further pages |
| incremental | second run over an unchanged repo: 0 new events, **1 request per repo** |
| request budget | a 20-PR delta stays inside the §6 table (asserted, not eyeballed) |
| 250-commit PR | the fallback walk is used and counted |
| rate limit | exhaustion and `retry-after` are slept through, then resumed |
| resume | kill mid-run, rerun: the same bundle as one clean run |
| import | `--verify` unchanged; every row carries the new repo label |
| **query legality** | `tools/gh_probe.py --schema` is green — a fixture answers what the query asks, only the schema says whether it may. A schema error, or a per-alias error, is a **failure** for that PR (never "the PR does not exist"), and a run with any failure does not advance the watermark |
| **counters** | `prs_seen == kept + dropped + skipped_settled + skipped_watermark + skipped_resumed + failed`, and `prs_kept > 0 ⇒ events > 0` |
| **pagination** | a PR with more than 100 events, reviews or thread comments is paginated to the end (counted beyond the cap), so a merge, a dismissal or a thread's resolution is never in a page we did not read |
| **`--full`** | re-reads against a warm conditional cache (no `If-None-Match`, cache cleared), so the documented escape hatch is not the third way to read nothing |

### Phase 2 — the PR event stream, threads and CI

- Timeline → `reviewer_changed` add/remove with the event's own timestamp and
  actor; `drafted`/`ready`; `reopened`; `approval_lost` with the dismissal's
  review id, timestamp and actor. Fixture: a PR whose roster gained one reviewer
  and lost another, then had an approval dismissed on push — four exact events,
  in order, with no snapshot fallback used.
- GraphQL `reviewThreads` → `THREAD.state` / `resolved_at`; `thread_outcome`
  parity on a fixture with one resolved and one outdated thread.
- Check suites + statuses → `build` with the closed result mapping, one test per
  conclusion.
- `pushes_observed` / `pushes_unobserved_h` / `not_read` in the run report; the
  review-metric digest gains one source caveat.

### Phase 3 — continuity and identity

- `rename-repo` on a copy of the real store: a transaction, no collisions, a
  backup, `--verify` green; PR-level metrics before/after are equal (same
  population, one label).
- `cursor-adopt` then a GitHub run: only post-cursor PRs cost anything, and a
  PR that moved once emits exactly its post-cursor events (no re-emission of its
  earlier history).
- `pseudonym-rebind` dry-run report on the real identity map: matched /
  ambiguous / new, with the ambiguous list; no ambiguous auto-merge.
- A human who used both forges appears once in the person digest.

Testing notes: fixtures are recorded JSON committed to the repo, synthetic names
throughout. The live probe is opt-in — a real repository named in a local,
uncommitted config — and asserts only shapes and request counts, never repository
or user names.

## Cost

| unit | surface | size |
|---|---|---|
| neutral contract + DC adapter | `ingest/forge.py`, reducer dispatch | ~350 lines + parity harness |
| GitHub client (REST walk + GraphQL detail) | `ingest/github.py`, `ingest/scrape.py` hooks | ~750 lines |
| state, cursors, ETag cache, budget report | `ingest/scrape.py`, `ingest/config.py` | ~250 lines |
| timeline, threads, CI | client + reducer | ~300 lines |
| `rename-repo`, `cursor-adopt`, `pseudonym-rebind` | new CLI verbs + tests | ~400 lines |
| fixtures and tests | recorded corpus, parity and budget tests | ~750 lines |

## Open questions

1. **App vs PAT.** A PAT is one header and a person; an app installation has a
   higher ceiling and no person dependency, but needs an org owner and a key in
   the airgap. Recommend PAT first, measure the backfill, decide after.
2. **`pr_reopened` as an event or an attribute.** Reopens are rare; if the first
   month shows <1%, a `reopened_count` attribute is cheaper than a taxonomy bump.
3. **Rename timing.** `rename-repo` before or after the first GitHub import?
   Before — the first GitHub run then writes the canonical label from the start,
   and only historical rows are touched once.
4. **GraphQL batch size.** Five is a safe default; measure points per query on a
   comment-heavy PR before tuning, since the cost is dominated by resources, not
   by PR count.
5. **Timeline item types.** `timelineItems` needs an explicit `itemTypes` list;
   the adapter should request only the types it maps (and say which it skipped),
   rather than `*`, so a new forge event type cannot silently change the cost.

## 8. Corrections accepted from `docs/review-104.md`

Each finding is either a change to this design or an explicit decision to accept
the loss. The findings themselves carry the `file:line` evidence.

### 8.1 Identity is impossible without a forge-specific key (F4)

`ingest/pseudonym.py::actor_key` is DC-shaped (`name` → `emailAddress` →
`displayName`), so a GitHub user record (`login`, `id`, `type`) collapses to
`bb:unknown` — **one pseudonym for every GitHub human** — or, with `name=login`,
to `bb:<login>`, which the cross-source linker then skips because it only links
across sources. The fix is part of the design, not a detail:

- `github_actor_key(user)` → `gh:{id}` (the numeric id; never the login);
- `Identity.pseudonym(user, source="gh")` routes to it;
- `_user_tokens` reads `login` and an explicit `email` for a GitHub record;
- `_identity_tokens` **rejects numeric-only tokens**, otherwise `gh:1042`'s token
  intersects any legacy numeric token and two humans merge silently;
- linking is by commit-author email (the only address a PR API will ever give
  us), plus a unique normalised display name; ambiguity still allocates a new
  person.

### 8.2 The per-PR cutoff applies to pushes only (F3)

"Emit nothing before the cursor" deletes *observations*, not just events: a
thread whose opener predates the cursor and whose resolution follows it never
produces a THREAD row, so its resolution, `question_answered` and
`thread_outcome` are lost permanently. Corrected rule:

- the cutoff filters **`pushed` snapshot deltas** (they are the only activity
  whose meaning depends on what we saw last);
- reviews, comments, timelines and threads are **always observed in full** and
  upsert by natural key, so an object's state is always current;
- labels are as-of-first-read after the handover, and the run report says so.

### 8.3 A snapshot delta is suppressed when a timeline event explains it (F7)

A force push arrives twice unless suppressed: as the exact event
(`observed: "timeline"`) and as a head change between runs
(`observed: "snapshot"`). The adapter records the **last head it saw** in the
per-PR state (new additive field in `prs.json`) and:

- timeline event present → emit once, `observed: "timeline"`, and because the
  GraphQL event carries **both** heads it uses `beforeCommit`/`afterCommit`
  rather than the recorded head (the recorded head is only a fallback);
- head moved with no event → emit once, `observed: "snapshot"`, `old` = recorded head;
- first sight of a PR (no recorded head) → **no push event at all**, just record
  the head.

The same event node's `id` is the natural id (`gh:<type>:<id>`), so a re-run is
idempotent without hashing a tuple of fields.

### 8.4 Object-id grammar needs two widenings (F5)

- `PRREV:{repo}#{pr}:{index}` uses `rounds + 1`, which restarts at 1 after the
  handover and *replaces* the earlier revision (`INSERT OR REPLACE`). The index
  must continue from the stored maximum (or be content-addressed on the head sha).
- `THREAD:{repo}#{pr}:{int}` cannot be built from a GraphQL node id
  (`PRRT_…`), and an issue-comment id can equal a review-comment id. Threads are
  therefore keyed by the **numeric REST comment id** with a kind marker
  (`:r<int>` for a review comment, `:c<int>` for a conversation comment), and the
  store's id shape widens to `#\d+:[rc]?\d+`.

### 8.5 `head_commit` comes from the PR, not from the commit list (F8)

`commits[-1]` on a truncated list is the wrong head (shape-valid, verify-silent).
`head_commit` is `headRefOid` from the PR node; a build links to `COMMIT:{sha}`
unconditionally, not only when the sha happens to be in the fetched window.

### 8.6 Ref digests must survive the label change (F6)

`ref_digest` is `HMAC(pepper, "repo|branch")`, and the branch name is not stored,
so a rename cannot recompute it. The digest is therefore keyed on a **stable
digest label** that does not follow the forge (`MEGASPEED_REF_DIGEST_REPO`,
defaulting to the PR's own repo): the new source is configured with the old
label for the HMAC message, and stack edges keep working across the handover.

### 8.7 `rename-repo` verifies content, not counts (F1)

GitHub numbers issues and PRs from one sequence, so "same number" is a premise,
not a fact. The verb accepts `--map numbers.txt` (`dc_number gh_number`), refuses
an unmapped number, and phase 3's acceptance compares **per PR** —
`created_at`, `closed_at`, `ticket_keys` — not aggregate metrics, which cannot
see a swap.

**The rename is recorded, and the import follows it.** `rename-repo` writes the
pair to a small `repo_renames` table in the same transaction as the rewrite. A
bundle scraped *before* the rename still calls the repo by its old label, and
importing it verbatim adds a second copy of the same repo — measured on the
fixture store: 445 → 661 events, 43 → 65 PRs, exit 0, contract OK. So the import
maps an incoming row whose label has been renamed (`repo`, the `<label>#` prefix
of `event_key`, the label inside a `PR:`/`THREAD:`/`PRREV:` id, and both ends of
an `event_objects` link) onto the current label before writing; the number is
never retyped, so the merge dedupes against the rows the rename already moved
and the report carries `remapped_rows`. Chains are followed (A→B then B→C),
and a dry run records nothing.

Refusing the bundle instead was rejected: the artifact is valid and the store
already knows the mapping, so a refusal would throw away a good bundle and force
a re-scrape of a source that may no longer exist (the reason the rename is done
at all). The gate is unchanged — the incoming rows are still validated before
the store is opened, and the rewrite touches identifiers only, never content.

### 8.8 Two metrics change meaning at the handover, and say so (F2, F9)

- `approval_lost`: DC resets an approval on every push; GitHub does so only when
  branch protection dismisses stale approvals, and the probe saw no
  `review_dismissed` at all. The run report carries
  `dismissal_setting_unknown` / `pushes_without_dismissal`, the digest that reads
  approval loss refuses a rate that spans the handover, and `cause` is derived
  from **the dismissed review's commit vs the current head**, not from reducer
  state; the dismisser is recorded as `dismissed_by`.
- `review_rounds`: a manual dismissal is a round in one source and not the other
  unless the cause is derived correctly (above). The definition is restated in
  the digest caveat rather than silently changing.

### 8.9 The budget has a tail (F12)

1 point/PR is measured for ordinary PRs; a comment-heavy PR costs
`ceil(resources/100)` **per pagination round**, so 10% of 2.7k PRs at 300
comments is ≈4,000 points — 80% of an hour's budget. The run report prints the
measured points per batch, the budget test asserts the tail explicitly, and the
resume chain (not a bigger batch) is the answer.

### 8.10 State safety (F13)

`prs.json` is written atomically (temp + `os.replace`) and a truncated file is a
**hard error**, not an empty state; the scrape refuses to run when another
process holds the state dir (a lock file), because the cursor chain assumes one
writer.

### 8.11 Parity covers what the adapter will actually use (F10)

The goldens gain a second capture exercising `BUILD_STATUS`, a manual
unapproval, a resolved thread whose anchor moved, a rescope-shaped `UPDATED`, and
`content_hash`; without those, "row for row" is a claim the fixtures cannot
support.

### 8.12 What the kill points proved (and what the fixtures cannot)

Seven kill points now die inside the write rather than around it (`os._exit`
in a subprocess: a torn spool part, the events part without its objects part,
the spool without `prs.json`, `prs.json` without the cursor, the cursor
without the run, half a tgz, and mid-page/mid-PR), and every one of them
resumes to the same rows as an uninterrupted run -- same keys, timestamps,
activities and objects, one row per key. Three things that were *not* written
down and are now pinned by `scrape/tests/test_interruption_exactly_once.py`:

1. **A tear that lands on a line boundary is a readable spool with fewer
   rows.** `_reconcile_counts` cannot see it (the manifest is one checkpoint
   behind, and "more than one checkpoint of rows, fewer than the next" is the
   normal shape). What makes it safe is the write order alone: `prs.json` is
   written *after* the part, so the PRs whose rows were lost are not claimed
   by any cursor and are re-read. The write order is the guard here; the
   manifest is a second net, not the first.
2. **A part written without its objects half still reads**, and its events
   then name object ids the spool does not hold (`read_spool` derives
   relations from the event rows and never verifies them). That is harmless
   for the same reason and must stay so: the missing objects come back from
   the re-read, which is why `prs.json` may never be written between the two
   parts.
3. **The identity map is a boundary, not a side file.** The checkpoint stages
   it before the rows because the rows name its pseudonyms, so its own write
   has to be atomic too -- and a torn map is now a hard error rather than an
   empty one. Loading it as empty re-allocates every pseudonym (first-seen
   order, so the same human can move and two same-named people can swap) with
   no warning anywhere downstream, which is the one failure the raw zone
   cannot absorb. A finished tgz write can only leave a stray temp beside the
   target (it is temp + rename); the next write sweeps it.

On the parity side, the DC fixture cannot express three things the GitHub
adapter emits, so **no golden can regress them**: `dismissed_by`/
`dismissed_review` on `pr_unapproved` (a DC unapproval names no review),
`old_source`/`revision`/`push_class_reason` on `pushed` (DC always reports
the push itself), and a thread resolution dated by the *observation* instant
(DC dates the update activity instead). Those paths rest on the corpus tests
in `tests/test_github_ingest.py` alone; the goldens are the DC oracle and
stay that way.
