# GitHub fixture corpus (prd/104 §2/§3)

Hand-authored synthetic JSON, not a recording. Every name here is a placeholder —
`demo/widget`, `DEMO-…`, `AaAa`…`EeEe`, `…[bot]` — and every sha is
`sha1("demo/widget:<tag>")`, so the corpus is reproducible and contains nothing
from a real forge.

The shapes follow a live probe of the public API on 2026-12-22: the walk row is
36 fields and carries **no** diff size, timeline events are thin, and
`head_ref_force_pushed` names only the **new** head. One deliberate deviation is
the corpus's own page size (5 rows, so paging is exercised with nine PRs); the
`Link` header is the truth, and the helper ignores a caller's `per_page`.

The JSON is the source of truth. `tests/github_fixture.py` serves it, and
`tests/test_github_fixtures.py` holds it to the stories and to REST/GraphQL
parity.

## The cast

| login | id | kind | rôle |
|---|---|---|---|
| `AaAa` | 1001 | User | author of every PR |
| `BbBb` | 1002 | User | reviewer, the inline-comment voice |
| `CcCc` | 1003 | User | second reviewer, removed from one roster |
| `DdDd` | 1004 | User | the approval that gets dismissed |
| `EeEe` | 1005 | User | reviewer on the large PR |
| `demo-bot[bot]` | 2001 | Bot | posts a conversation comment |
| `release-bot[bot]` | 2002 | Bot | unused placeholder for app-authored comments |
| `stale-bot[bot]` | 2003 | Bot | dismisses a stale approval |
| `review-bot[bot]` | 2004 | Bot | submits a review |
| `demo-ci[bot]` | 2005 | Bot | the legacy commit-status creator |
| `demo-copilot[bot]` | 2006 | Bot | a review with `is_copilot_code_review: true` |

Repository `demo/widget` (id 1000); team `demo/widget-core` requested on 101 and
104.

## The story, PR by PR

| PR | state | what it is there to test |
|---|---|---|
| 101 | **merged** | a review (`APPROVED`), an inline thread that was **resolved after a push** (root comment and original commit on the old head, reply on the new), one conversation comment, `merged` + `closed` + `head_ref_deleted`; CI from **check runs only** |
| 102 | open | reviewer `BbBb` **added**, `CcCc` **added then removed**, `DdDd` approves, the approval is **dismissed** by `AaAa` on push — exactly four timeline events, in order, with the dismissal's own actor, review id and the head that caused it |
| 103 | open | head moved **twice**: two `head_ref_force_pushed` events name the new heads, and the two review `commit_id`s (the earlier heads) are **not fetchable** — the snapshot case |
| 104 | open | `CHANGES_REQUESTED` then a re-review `APPROVED`; one **open** thread and one **resolved** thread; CI from a **single legacy status only** |
| 105 | open | opened as a draft, `ready_for_review`, `converted_to_draft`, `ready_for_review` again; a **copilot** review (`is_copilot_code_review: true`, bot author) that is not an approval |
| 106 | open | **reopened**: closed (`not planned`), branch deleted, reopened, branch restored; no reviews; empty body; a **pending** legacy status |
| 107 | open | **260 commits** declared (`commits` on the PR, `totalCount` in GraphQL) while only 3 rows are served: the >250-commit fallback |
| 108 | open | a **bot-authored conversation comment** and a **bot actor on a review dismissal** (`stale-bot[bot]`) |
| 109 | open | **no ticket key** in branch, title or body — the pre-filter case (one list row, zero detail calls) |

Walk order is `updated_at` descending: `109, 107, 108, 106, 105 | 104, 103, 102, 101`.

## Files

```
list.json                 the pages' metadata: per_page, declared_total, order, pulls, pages
list-page-1.json          GET /repos/demo/widget/pulls?...&page=1   (5 rows)
list-page-2.json          ...&page=2                                (4 rows)
pr-<n>.json               the single PR (walk row + the detail-only fields)
pr-<n>-commits.json       GET /pulls/<n>/commits
pr-<n>-reviews.json       GET /pulls/<n>/reviews
pr-<n>-review-comments.json  GET /pulls/<n>/comments   (inline, both kinds of reply)
pr-<n>-comments.json      GET /issues/<n>/comments     (conversation comments)
pr-<n>-timeline.json      GET /issues/<n>/timeline     (the PR event stream)
pr-<n>-checks.json        GET /commits/<head>/check-runs
pr-<n>-status.json        GET /commits/<head>/status
graphql/pr-<n>.json       the PullRequest node for repository { pullRequest(number:) }
```

`pr-107-commits.json` is an **envelope** — `{commits_total, truncated, commits}` —
because 260 commits make a 2 MB fixture with no extra information. The helper
unwraps it, so a caller always receives a list.

## The replay helper

```python
from tests.github_fixture import GithubReplay

replay = GithubReplay()                    # or GithubReplay(rate_limit_after=5)
page = replay.get("/repos/demo/widget/pulls",
                  {"state": "all", "sort": "updated", "direction": "desc"})
page.status, page.json(), page.next_url, page.etag

replay.get(page.next_url)                  # follow Link like a client
replay.graphql(query, {"owner": "demo", "repo": "widget"})
```

* `requests` — every URL asked, in order; `calls` — `(method, url)` pairs;
  `not_modified` — the URLs answered `304`; `throttled` — the URLs refused `403`.
* `etags` — URL → ETag. Send it back as `If-None-Match` for a `304` with no body.
* Paging comes from `Link` headers (`next`/`last`/`prev`/`first`).
* `rate_limit_after=N` refuses the **Nth** request with `403` +
  `retry-after: 1` and then recovers, so the sleep path is testable without a
  clock. Off by default.
* Unknown **route** → `GithubFixtureError` (never a silent empty body). Unknown
  **PR number** or a foreign repository → the same.
* Unknown **commit sha** → `404`, which is what the API does and the only way the
  corpus can say "the old head is gone".
* Convenience: `pr(n)`, `timeline(n)`, `force_pushes(n)`, `commits_total(n)`,
  `truncated(n)`, `unreachable_shas(n)`, `manifest`, `pr_numbers`,
  `declared_total`, `page_size`, `request_count`, `reset()`.

## What the API does not give us

Thread resolution is a **boolean**. `isResolved` says whether a thread was
resolved; there is no resolution timestamp and no resolver, and the REST review
comments carry neither. So `THREAD.state=resolved` is the boolean, and
`THREAD.closed_at` is **the observation instant**, with
`attributes.observed = "snapshot"` — the same rule the reducer applies to a head
that moved between runs (prd/104 §8.6). The corpus therefore contains no
`resolvedAt`/`resolvedBy` anywhere, and a test fails if either appears: a fixture
must not teach the client to read a field that does not exist.

## Fields the corpus adds because nothing else names them

Flagged so the client author knows what is fixture truth and what is API truth:

| field | where | why |
|---|---|---|
| `commits_total`, `truncated` | `pr-107-commits.json` | the API has no "we stopped serving" marker; GraphQL's `totalCount` has no REST twin |
| `path`, `line` | GraphQL thread node | the thread's file anchor, which the reducer needs for `anchor_class=file`; the documented node otherwise exposes `isResolved`/`isOutdated` only |
| `commit { oid }` on `HeadRefForcePushedEvent` | GraphQL timeline | only the new head: `beforeCommit` is omitted on purpose (§3) |
| `PullRequestReview` node in `timelineItems` | GraphQL timeline | mirrors REST's `reviewed` event; the adapter requests an explicit `itemTypes` list and will not see it |
| `reviewDecision`, `mergeStateStatus`, `checkSuites` | GraphQL node | the fields the detail query needs; `mergeable_state` is REST-only, so the corpus maps the two |
| `per_page`, `declared_total`, `order`, `pages`, `pulls` | `list.json` | helper metadata; the API carries paging in `Link` |
| `_links`, `reactions`, `output`, `verification` | REST rows | present in the measured responses; kept verbatim, never read by the tests' assertions |
