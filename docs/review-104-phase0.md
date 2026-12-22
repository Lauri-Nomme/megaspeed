# Review 104 phase 0 — the neutral activity contract

Read at `1604ee2` (phase 0 = `6b9a014` + `f466b0e`, merged as `22bb5e9`; `pipeline.py`, `forge.py`
and `scrape.py` are unchanged from that merge to `1604ee2`). Scope: `ingest/forge.py`, the
`pipeline.py` dispatch, `scrape.py`, `probe.py`, `live.py`, `tests/test_forge.py`; behavioural
baseline for every comparison: `31a4a20` (pre-refactor).

**Verdict: merge after fixes.** The refactor is real — the reducer no longer reads a DC dict,
the parity goldens are unchanged and still pass, and I could not break the two corpora. But it
is not only a *dispatch* rename: ordering, the commit-collection source and the payload's
meaning all moved without a test or a note, and the shim that keeps the old callers alive
cannot tell a DC dict from any other dict. Each is small to fix; each is a phase-1 landmine.

## What I ran (not read)

- `tests/test_ingest_parity.py` — **both goldens pass** on the merged tree, unmodified; the
  parity claim reproduces. (`duckdb` is absent in this sandbox, but the parity test never opens a
  store, so I ran it against the extracted tree with a stub module. Every other suite that failed
  for me failed on `connect()` — environment, not code.)
- `tests/test_forge.py` — **36/36 pass** (the report's count is right). `test_reducer.py`,
  `test_classify.py`, `test_reply_events.py`, `test_build_status.py`, `test_ref_digest.py` are
  untouched by the diff and still drive `reduce(pr, keys, pr.activities, …)` through the shim.
- A before/after harness on the same PR: identical **event keys, activities and `content_hash`
  for 14/14 events** across all kinds, including the inline `BUILD_STATUS` and a nested reply.
- Three probes of the shim: mixed list, GitHub-shaped dicts, out-of-order `Activity` list.

## Findings

### F1 (S1, Q2). The shim's trigger is not forge-aware: a non-DC dict list is silently an empty history
`as_activities` splits on `isinstance(item, Activity)` alone (`forge.py:239-242`); anything else
is handed to `dc_activities`, which reads `action` and drops what it does not know
(`forge.py:146`, `216-218`). Measured:

- GitHub-shaped dicts (`[{"id": "PR_kw1", "kind": "opened", …}]`) → **`[]`, no events, no
  error**. A phase-1 adapter that hands over dicts instead of `Activity` writes a PR with zero
  events, `verify` is happy, and the per-PR cursor advances over it (§4.3 makes it permanent).
- mixed `[Activity, dc_dict]` → `AttributeError: 'Activity' object has no attribute 'get'`,
  raised out of the `sorted(key=…)` at `forge.py:140` — loud, but with no word about the cause.

The one input the reducer must never accept is the one that fails most quietly.
**Fix:** make the dict path explicit and self-checking — `if not all(isinstance(i, Activity))`,
require every item to be a `Mapping` **with an `action` key**, else raise a named error
(`mixed activity list` / `not a DC activity`). Better still: `reduce()` takes `list[Activity]`
only, and the probe/tests call a named `reduce_dc(pr, keys, raw, stats)` wrapper. Either way,
add the two probes as tests.

### F2 (S1, Q1/Q3). `_collect_commits` changed two things, neither covered by a golden
It now reads the **adapted list** (`pipeline.py:1404-1419`) instead of `pr.activities`
(`31a4a20:1408-1420`), and accepts every `pushed` rather than only `RESCOPED`. Measured:

| case | before | after |
|---|---|---|
| head moved by a rescope-shaped `UPDATED` (uncovered by every corpus) | no COMMIT object | `COMMIT:c…` emitted |
| `reduce(pr, keys, [], stats)` with `pr.activities` non-empty | COMMIT kept | COMMIT dropped |

The first is a *store* difference on a path the PRD says DC uses ("some versions also report a
raw rescope through `UPDATED`"): extra COMMIT rows and a longer `commit_ids`, so a later
`build_status` gains a `COMMIT:` relation it never had. The second is a new coupling — the result
now depends on what the caller passed, not on the PR.
**Fix:** decide and write it down. I would keep the new semantics (a commit a push names *is* a
commit) and pin them with a rescope-shaped-`UPDATED` fixture plus a note; what must not happen is
the change staying invisible. If phase 2 emits slices (§4.3), also state that `pr.commits` — not
the slice — is the commit source.

### F3 (S2, Q1). The ordering guarantee is gone for `Activity` input
`dc_activities` sorts by `(createdDate, id)` (`forge.py:140`), but `as_activities` returns an
`Activity` list **verbatim** (`forge.py:241`) and `reduce()` no longer sorts at all
(`pipeline.py:448`; the old reducer sorted on every call, `31a4a20:479`). Order is semantics:
`push_index` → the `PRREV` id (`pipeline.py:1366`), `rounds` (`549`), and a thread's "earliest
created / latest resolution" via `setdefault` (`557-580`). Measured: a list with `merged` before
`opened` emits them merged-first and fabricates `push_index 1` for the wrong push. Parity is safe
only because the adapter is the one sorting.
**Fix:** sort in `as_activities` (`key=(at, natural)`) or assert monotonicity and raise; then say
in the `Activity` docstring that producers may not rely on insertion order.

### F4 (S2, Q1). The payload has no schema and every miss defaults instead of failing
`Activity.__post_init__` validates `kind` only (`forge.py:84-86`); the reducer then defaults each
missing key. Measured: `Activity("commented", …, payload={})` emits `comment_added` with **no
THREAD object and no thread relation** — a plausible event that the comment-tax and
`thread_outcome` reads silently miss. Worse: `payload.get("cause") or "manual"`
(`pipeline.py:701`) makes a GitHub dismissal without `cause` count as a review round
(`pipeline.py:1505`) — a metric moves because a dict key was spelled differently.
**Fix:** a 10-line `REQUIRED_KEYS` per kind in `__post_init__` (`commented: thread`;
`approval_lost: cause`; `pushed: old|new, push_class, observed`; `merged: commit`;
`build: result`). Closed vocabulary is already the house style; this extends it one level down
and turns phase 1's mapping bugs into a crash.

### F5 (S2, Q1/Q7). `observed` is carried, allowed by the taxonomy, and then dropped
`_push_payload` sets `"observed": "timeline"` (`forge.py:265`) and `taxonomy` now accepts
`observed ∈ {timeline, snapshot}`, but `_push` writes only `push_class`/`push_index`/`commits_*`
to the event and the PRREV (`pipeline.py:1367-1399`). So the store cannot tell a timeline push
from a snapshot and §3's `pushes_force` / `pushes_inferred` report has no producer. Adding the
attribute later changes an event's `attributes` — which the parity projection *does* compare — so
it re-freezes the goldens. **Fix:** choose now: emit it in phase 1 with a deliberate, documented
golden bump, or keep it payload-only and feed that report from the adapter's own counters.

### F6 (S2, Q6). The report key rename is complete but the counter's meaning changed
No reader was missed: `live.py:84`, `scrape.py:1062` (manifest) and `scrape.py:1819` (report) are
the only writers, nothing else reads it, and an old bundle still loads (the manifest is a
free-form dict; only `source`/`watermark_ts`/`classifier_version`/keys are read). But the numbers
are different: on one PR, `activities_by_action` was `{UPDATED:1, SOMETHING_NEW:1, APPROVED:1, …}`
and `activities_by_kind` is `{review_requested:2, approved:1, …}` — a roster change with two
people now counts twice, and an **unknown DC action disappears from the scrape manifest
entirely** (only `probe.py` still sees it, via its own `PR_ACTIVITY_MAP` counter — the cheapest
early warning that an install emits a new action).
**Fix:** have the adapter report what it mapped and dropped (`{"action": n}` beside `{"kind": n}`)
in the run report — three lines — or say in the docstring that the report is post-adaptation and
cross-reference `probe.py` for the raw view.

### F7 (S3, Q5). `content_hash` is bit-identical in practice, but nothing pins it
Verified, not assumed: 14/14 events across every kind keep the same hash, because `_event` hashes
`Activity.raw` and the build path rebuilds that exact object (`forge.py:317-324` →
`_build_status(raw=payload["record"])`, `pipeline.py:1345-1351`); reply rows still hash the reply
record (`pipeline.py:206`). One edge: a non-dict `buildStatus` changes the hash (old hashed the
value; `forge.py:318` substitutes the whole activity) — unreachable with a real payload. The gap
is that `tests/parity_support.py:19-22` still **excludes `content_hash`**, so the one field that
decides whether a re-scrape rewrites rows is the one the oracle does not check.
**Fix:** add `content_hash` to `EVENT_FIELDS` (the goldens already hold the right values) or pin
two literal hashes in a unit test.

### F8 (S3, Q4). `pushed_since` is per call, therefore per slice
It is a local in `dc_activities` (`forge.py:143`), so it is per-PR as long as the caller passes
the whole stream — which scrape (`scrape.py:756`) and probe (`probe.py:77`) do. The five cases
all reproduce (approve→push→unapprove = `push`; approve→unapprove = `manual`; needs-work between
= `push`; two pushes = still `push`; push with no approval = no event), and the five new tests pin
them. The edge is a caller that emits *a slice*: the flag restarts, so the first `approval_lost`
of the slice becomes `manual` and review rounds inflate.
**Fix:** one sentence in the `dc_activities` docstring and the phase-1 plan: a partial stream must
compute `cause` itself — the reducer already prefers the payload's value.

### F9 (S3, Q7). CI is half on the contract, and the half off it is invisible in the report
The PR-level stream still enters raw (`pipeline.py:779-788`) and `stats.build_statuses`
(`pipeline.py:1351`) is never serialised — not in the manifest, not in the scrape report. So a
run's CI volume is absent from every artifact and `activities_by_kind` shows only inline builds
(which DC never sends). Phase 2 can unify without touching the goldens **provided** the natural
stays `build:{index}` (the reducer mints it, so an adapter cannot) and the hashed record is the
same object; decide which side owns that index before phase 2 starts.

### F10 (S3, Q8). Test quality: the decision pins are strong, the pass-throughs are filler, and four gaps map onto F1–F4
Strong: `UnapprovalCauseTests` (all five `pushed_since` cases), `UpdatedQuirkTests`
(roster-outranks-rescope, empty roster, target-only move, neither → nothing),
`NaturalIdTests` (order, position fallback, undated, undatable → error), `ReducerNeutralityTests`
(a hand-built `Activity` list with no raw record, unmapped kinds inert, one PR with every action
→ the exact key/activity stream). Weak, asserting the adapter returns what it was handed:
`test_the_plain_actions_map_one_to_one`, `test_reviewed_says_reviewed_and_merged_carries_its_commit`,
`test_the_payload_carries_the_thread_id_the_reducer_keys_on`,
`test_replies_and_resolver_stay_source_records`,
`test_a_build_activity_keeps_the_record_that_was_hashed`. Nearly tautological:
`test_raw_dc_dicts_are_routed_through_the_adapter_once` — both sides *are* the adapter now, so
only its `content_hash` line has content, and it compares a path to itself. Missing: the shim's
failure modes (F1), ordering (F3), payload defaults (F4), the rescope-`UPDATED` commit path (F2),
any `content_hash` oracle (F7). **No existing assertion got weaker**; the parity test is still the
only oracle and still passes.

---

## The eight questions, one line each

1. **A dispatch rename?** No: ordering, the commit source and the payload's meaning moved too (F2, F3, F5); `pushed_since` and the roster/rescope quirk moved correctly (F8).
2. **The shim?** Unambiguous for `Activity` vs `dict`, meaningless for *which* dict: mixed raises a bare `AttributeError`, non-DC dicts are silently empty (F1).
3. **Push payload commits?** Same records, same `setdefault` dedupe — but the set of pushes that contributes changed, and the source is now the argument (F2).
4. **`pushed_since`?** All five cases reproduce, per PR and per call — a sliced stream loses it (F8).
5. **`content_hash`?** Byte-identical everywhere (verified); unpinned, because the parity projection excludes it (F7).
6. **`activities_by_kind`?** No in-tree reader missed; the numbers mean something new and an unknown source action is no longer visible (F6).
7. **CI half on the contract?** Invisible in every report; unifiable without a golden bump if `build:{index}` stays (F9).
8. **Test quality?** Six pass-through tests, one near-tautology, four gaps on F1–F4; nothing weakened (F10).

---

## Does not need changing

- The `act:<id>` natural and the sorted-position fallback (`forge.py:152`) — event keys are
  byte-identical, including `:added0` and `:reply1`; and sorting *inside* `dc_activities`.
- Moving `pushed_since` into the adapter: it is a property of the source stream, and the reducer
  now reads `cause` from the payload (`pipeline.py:698-701`) instead of re-deriving it.
- Keeping `replies`/`resolver` as source records — `backfill-replies` replays a DC capture
  through the same helpers; neutralising them is genuinely phase 2.
- Hashing `raw` rather than the payload, and hashing the *record* for a build (both verified).
- The fallback chain: PR `createdDate` wins over the reducer's `as_of`, and an undatable activity
  raises rather than guessing (`forge.py:141-151`).
- Accepting raw DC dicts at all: ~40 call sites in five untouched test suites keep pinning DC 9.x
  payload shapes, which the goldens cannot. Keep it; just make it explicit (F1).
- The name `activities_by_kind` and the absence of any other consumer.

---

## Risk for phase 1

The GitHub adapter will depend on five things this phase only *implies*: that the reducer trusts
whatever order it is handed (F3) — silently mis-numbering `PRREV` ids and freezing a thread's
`created` at the last-seen comment; that `pushed_since`/`cause` now belongs to the adapter (F8),
so a slicing adapter must compute attribution itself or inflate review rounds; that payload keys
are unchecked (F4), so a mis-keyed `commented` still yields an event and a mis-keyed
`approval_lost` still yields a cause; that `_collect_commits` reads the activity list rather than
`pr.commits` (F2), so a slicing adapter can drop COMMIT objects and the build relations hanging
off them; and that `observed` and the thread id have no test pinning them (F5, F7). The first two
are the dangerous ones: they produce well-formed, verify-clean rows with the wrong meaning, and
the goldens cannot catch either, because the DC adapter always happens to hand over a full,
pre-sorted stream.
