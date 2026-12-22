"""GitHub as an ingest source: the read path (prd/104 §2, §6, §8).

The reduction is forge-neutral (``ingest.forge``); this module is the *read*:
what to ask GitHub for, in what order, and how to turn the answer into the
``payloads`` mapping :func:`ingest.forge.github_activities` consumes. Nothing
here parses the store's events, and nothing here invents a fact the forge does
not report.

The shape of the read is the cost model (prd/104 §6):

* **walk** — one REST list per page of 100, ``Link: rel=next``, an early stop on
  a page entirely at/below the per-repo watermark, and a conditional request per
  page against a per-URL ETag cache in the state dir. A ``304`` means the page is
  exactly what we read last time: every row on it is unchanged, so the page is
  skipped without a detail call. (The ETag cache stores the page's row count and
  its ``next`` link with the tag — a ``304`` carries no body, and the walk still
  has to know whether there is another page.)
* **detail** — one batched GraphQL query per five PRs through
  ``repository(owner:, name:) { p<n>: pullRequest(number: <n>) { … } }``.
  ``Query.pullRequest`` does not exist (measured, review F14). A ``null`` alias
  or an ``errors[].path`` is retried alone, and a PR that still fails is skipped
  and *not* cursored, so the next run re-reads it.
* **append-only resources** — review comments `/pulls/{n}/comments` and
  conversation comments `/issues/{n}/comments` (the PR's history is filed under
  ``/issues/``: the forge's conflation, prd/104 P5), both REST because only REST
  hands out the **numeric** ids the THREAD object id is built from. Each is
  skipped outright when the list row says there are none — a request that cannot
  change an answer is a defect (§P2).
* **CI** — check runs and legacy statuses on the head sha, two requests, one
  ``build`` activity per report.

Rate limits are waited through, never failed: ``x-ratelimit-remaining: 0`` sleeps
to the reset, ``403``/``429`` with ``retry-after`` honours it. The sleep is
injected, so a test can run the path without sleeping.
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence
from urllib.parse import parse_qsl, urlencode, urlsplit

from . import forge
from .bitbucket import PullRequest
from .config import Config
from .pipeline import KeyFilter, Reducer, Stats
from .pseudonym import GITHUB, IdentityTable
from .scrape import (
    Collected,
    PullRequestState,
    ScrapeState,
    _list_keys,
    _merge_objects,
    _note_placements,
    _people_objects,
    _unchanged,
)
from .timeutil import iso, to_naive_utc, utcnow

SOURCE = "github"
#: ``<state-dir>/github-etags.json``: URL -> {etag, count, next, at}.
ETAG_FILE = "github-etags.json"

#: Five PRs per batched query. Points are charged by returned *resources*, so a
#: bigger batch buys nothing on a comment-heavy PR and costs more when one alias
#: fails (prd/104 §6, open question 4).
BATCH_SIZE = 5

#: Secondary-limit sleeps are capped: a nightly run that waits hours inside one
#: request cannot checkpoint, and the chain already makes a shorter wait safe.
MAX_WAIT_SECONDS = 3_600.0


class GithubError(RuntimeError):
    """A GitHub request that the client will not retry into a success."""


class RepoUnavailable(GithubError):
    """The repo itself cannot be read: 404 (renamed/private/typo), 403, 5xx.

    Distinguished from :class:`GithubError` on purpose. A rejected *query* (the
    schema does not have the field we ask for) or a malformed GraphQL answer is
    a bug in this client and must abort the run; a repo the token cannot read is
    that repo's problem, and the other repos in the scope keep their rows. The
    collector catches this one, records the failure and continues.
    """


# --------------------------------------------------------------------------- #
# conditional requests
# --------------------------------------------------------------------------- #
@dataclass
class ETagCache:
    """``<state-dir>/github-etags.json``: a URL's tag, row count and next link.

    The *tag* is all a conditional request needs; the count and the next link
    are here because a ``304`` has no body and the walk still has to know how
    many rows it skipped and whether a further page exists. No row content is
    cached -- a title or a body would be prose in the raw zone's state file.
    """

    path: Path
    entries: dict[str, dict] = field(default_factory=dict)
    dirty: bool = False

    def __post_init__(self) -> None:
        self.path = Path(self.path)
        if not self.path.exists():
            return
        try:
            payload = json.loads(self.path.read_text())
        except (OSError, json.JSONDecodeError):
            # A corrupt cache is not data loss: the worst it can do is make the
            # next page unconditional, which costs one request.
            return
        entries = payload.get("urls") if isinstance(payload, dict) else None
        if isinstance(entries, dict):
            self.entries = {
                str(url): dict(entry)
                for url, entry in entries.items()
                if isinstance(entry, dict)
            }

    def get(self, url: str) -> dict:
        return dict(self.entries.get(url) or {})

    def record(self, url: str, *, etag: str | None, count: int, next_url: str | None,
               numbers: Sequence[int] = ()) -> None:
        entry = {
            "etag": etag or "",
            "count": int(count),
            "next": next_url or "",
            # Which PRs the page held. A ``304`` carries no body, so the only
            # way to tell "this page needs nothing" from "this page was never
            # read" is to remember the numbers and check them against the
            # per-PR state (prd/104 phase-1 review F2). A number is not prose.
            "numbers": sorted(int(number) for number in numbers),
        }
        if self.entries.get(url) != entry:
            self.entries[url] = entry
            self.dirty = True

    def save(self) -> None:
        if not self.dirty:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(
            json.dumps(
                {"_comment": "Conditional-request cache. Local state, never transferred.",
                 "urls": self.entries},
                indent=2,
                sort_keys=True,
            )
            + "\n"
        )
        os.replace(tmp, self.path)
        self.dirty = False


# --------------------------------------------------------------------------- #
# the client
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Page:
    """One list page: its rows, or ``None`` when it answered ``304``."""

    url: str
    rows: list[dict] | None
    next_url: str | None
    unchanged: bool = False
    count: int = 0
    numbers: tuple[int, ...] = ()


class GithubClient:
    """REST + GraphQL, with the rate-limit and conditional-request rules.

    ``transport`` is anything with ``get(path, params=, headers=)`` and
    ``post(path, body, headers=)`` returning a response object with ``status``,
    ``body`` and ``headers`` — the recorded corpus's replay, or
    :class:`HttpGithubTransport`.
    """

    def __init__(
        self,
        transport,
        *,
        base_url: str = "https://api.github.com",
        token: str = "",
        api_version: str = "2022-11-28",
        per_page: int = 100,
        etags: ETagCache | None = None,
        sleep=time.sleep,
        max_retries: int = 3,
        min_interval: float = 0.0,
    ) -> None:
        self.transport = transport
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.api_version = api_version
        self.per_page = per_page
        self.etags = etags
        self.sleep = sleep
        self.max_retries = max_retries
        self.min_interval = min_interval
        self.requests = 0
        self.requests_by_kind: Counter[str] = Counter()
        self.waits: list[float] = []
        self.graphql_batches = 0
        self.graphql_points: float = 0.0
        #: The server's answer to "how much of the hourly budget is left".
        self.rate_remaining: float | None = None
        self._last = 0.0
        self._lock = threading.Lock()

    # -- plumbing -------------------------------------------------------- #
    def _headers(self, extra: Mapping[str, str] | None = None) -> dict[str, str]:
        headers = {
            "accept": "application/vnd.github+json",
            "x-github-api-version": self.api_version,
            "user-agent": "megaspeed-ingest",
        }
        if self.token:
            headers["authorization"] = f"Bearer {self.token}"
        headers.update({str(k).lower(): str(v) for k, v in (extra or {}).items()})
        return headers

    def _url(self, path: str, params: Mapping[str, Any] | None) -> str:
        """The absolute URL, canonicalised so the ETag key is stable."""
        parts = urlsplit(path)
        if parts.scheme:
            url = path
        else:
            query = dict(parse_qsl(parts.query, keep_blank_values=True))
            for key, value in (params or {}).items():
                if value is not None:
                    query[str(key)] = str(value)
            suffix = ("?" + urlencode(sorted(query.items()))) if query else ""
            url = self.base_url + parts.path + suffix
        if not parts.scheme and params is None:
            url = self.base_url + parts.path
        return url

    def _pace(self) -> None:
        if not self.min_interval:
            return
        wait = self.min_interval - (time.monotonic() - self._last)
        if wait > 0:
            self.sleep(wait)
        self._last = time.monotonic()

    def _wait_for(self, response) -> float | None:
        """Seconds to sleep before retrying, or ``None`` when it is not a limit."""
        retry_after = response.header("retry-after")
        if retry_after and str(retry_after).strip().isdigit():
            return float(str(retry_after).strip())
        remaining = response.header("x-ratelimit-remaining")
        if remaining is not None and str(remaining).strip() == "0":
            reset = response.header("x-ratelimit-reset")
            if reset and str(reset).strip().isdigit():
                delay = float(reset) - datetime.now().timestamp()
                return max(0.0, min(delay, MAX_WAIT_SECONDS))
            return 0.0
        return None

    def _send(self, method: str, path: str, *, params=None, body=None, headers=None,
              kind: str = "other"):
        attempt = 0
        while True:
            # Counted per *request*, not per call: a retry after a limit is a
            # request the budget paid for, and hiding it would make the run
            # report lie about its own cost.
            with self._lock:
                self.requests += 1
                self.requests_by_kind[kind] += 1
            self._pace()
            if method == "GET":
                response = self.transport.get(path, params=params, headers=headers)
            else:
                response = self.transport.post(path, body=body, headers=headers)
            if response.status in (403, 429) and attempt < self.max_retries:
                delay = self._wait_for(response)
                if delay is not None:
                    self.waits.append(delay)
                    self.sleep(delay)
                    attempt += 1
                    continue
            return response

    # -- REST ------------------------------------------------------------ #
    def get(self, path: str, params: Mapping[str, Any] | None = None, *,
            kind: str = "other", conditional: bool = False):
        url = self._url(path, params)
        headers = self._headers()
        if conditional and self.etags is not None:
            etag = self.etags.get(url).get("etag")
            if etag:
                headers["if-none-match"] = str(etag)
        # ``_url`` has already merged ``params`` into the canonical URL (that
        # merged form is the ETag / If-None-Match key). Handing the same params
        # to the transport as well appended them a second time, so every
        # request carried ``?state=all&...&state=all&...`` and every 404 message
        # repeated the query string.
        return self._send("GET", url, params=None, headers=headers, kind=kind)

    def iter_pages(self, path: str, params: Mapping[str, Any] | None = None, *,
                   kind: str = "other") -> Iterator[dict]:
        """Follow ``Link: rel=next``; yield rows (the corpus has one page each)."""
        response = self.get(path, params, kind=kind)
        while True:
            if response.status == 404:
                return
            if not response.ok:
                raise GithubError(f"HTTP {response.status} for {response.url}")
            rows = response.json() or []
            if isinstance(rows, Mapping):
                rows = rows.get("check_runs") or rows.get("statuses") or []
            yield from rows
            target = response.next_url
            if not target:
                return
            response = self.get(target, kind=kind)

    def iter_pulls(self, owner: str, repo: str, *, conditional: bool = True,
                   known: Any = None) -> Iterator[Page]:
        """The repo's PR list, newest-updated first, with the conditional rules.

        ``conditional=False`` is what ``--full`` means: no ``If-None-Match`` is
        sent, so a run that is documented as re-reading everything cannot be
        answered from a cached tag (review F3).

        A ``304`` says "this page is exactly what you read last time", and that
        is only true if every PR on it was actually *kept* — a page cached by a
        run that read nothing would otherwise be skipped forever. ``known`` is
        the predicate that answers "does this PR have state?"; when any number
        on the page has none, the page is re-requested without the conditional
        header and read for real (review F2).
        """
        path = f"/repos/{owner}/{repo}/pulls"
        params: dict[str, Any] | None = {
            "state": "all",
            "sort": "updated",
            "direction": "desc",
            "per_page": self.per_page,
        }
        target: str | None = None
        while True:
            response = self.get(target or path, None if target else params,
                                kind="list", conditional=conditional)
            url = self._url(target or path, None if target else params)
            if response.status == 304:
                cached = self.etags.get(url) if self.etags is not None else {}
                numbers = tuple(int(number) for number in cached.get("numbers") or ())
                if known is not None and not all(known(number) for number in numbers):
                    # The tag is from a run whose rows this store does not have:
                    # read the page instead of trusting it.
                    response = self.get(target or path, None if target else params,
                                        kind="list", conditional=False)
                else:
                    yield Page(url, None, cached.get("next") or None, unchanged=True,
                               count=int(cached.get("count") or 0), numbers=numbers)
                    target = cached.get("next") or None
                    if not target:
                        return
                    continue
            if not response.ok:
                raise RepoUnavailable(f"HTTP {response.status} for {response.url}")
            rows = response.json() or []
            next_url = response.next_url
            numbers = tuple(
                int(row["number"]) for row in rows if isinstance(row.get("number"), int)
            )
            if self.etags is not None:
                self.etags.record(url, etag=response.header("etag"),
                                  count=len(rows), next_url=next_url, numbers=numbers)
            yield Page(url, list(rows), next_url, count=len(rows), numbers=numbers)
            if not next_url:
                return
            target = next_url

    # -- GraphQL --------------------------------------------------------- #
    def graphql(self, query: str, variables: Mapping[str, Any] | None = None) -> dict:
        response = self._send(
            "POST", f"{self.base_url}/graphql",
            body={"query": query, "variables": dict(variables or {})},
            headers=self._headers({"content-type": "application/json"}),
            kind="detail",
        )
        if not response.ok:
            raise GithubError(f"HTTP {response.status} from /graphql")
        payload = response.json() or {}
        with self._lock:
            self.graphql_batches += 1
            # ``data.rateLimit.cost`` is the measured price of *this* query; the
            # extension carries the same number when the server sends it. Either
            # way the report says what was paid, never what was expected.
            cost = ((payload.get("data") or {}).get("rateLimit") or {}).get("cost")
            if not isinstance(cost, (int, float)):
                cost = ((payload.get("extensions") or {}).get("rateLimit") or {}).get("cost")
            if isinstance(cost, (int, float)):
                self.graphql_points += float(cost)
            remaining = ((payload.get("data") or {}).get("rateLimit") or {}).get("remaining")
            if isinstance(remaining, (int, float)):
                self.rate_remaining = float(remaining)
        return payload


# --------------------------------------------------------------------------- #
# the detail query
# --------------------------------------------------------------------------- #
#: The PR node's fields. ``headRefOid`` is the head (§8.5: never ``commits[-1]``,
#: which is wrong the moment the commit list is truncated).
#: One page of every connection: GitHub caps ``first:`` at 100.
PAGE_SIZE = 100
#: The hard cap per connection. A connection past it is reported as truncated
#: rather than fetched without bound: a PR with 10k comments is not a read, it
#: is a different cost model (prd/104 §8.9).
MAX_CONNECTION = 1_000

# ``Actor`` is an interface with a ``login`` and **no** ``databaseId`` (live
# introspection); the numeric id is on ``User``, so it is selected inside a type
# condition. Selecting it on the interface is a schema error, and a schema error
# returns no nodes at all for the whole batch.
_ACTOR = "login ... on User { databaseId }"

_REVIEW_NODE = (
    "databaseId state submittedAt body author { " + _ACTOR + " } commit { oid }"
)
_THREAD_COMMENT_NODE = (
    "id body path createdAt author { " + _ACTOR + " } replyTo { id }"
)
_THREAD_NODE = (
    "id isResolved isOutdated path line comments(first: 100) {"
    " totalCount pageInfo { hasNextPage endCursor }"
    " nodes { " + _THREAD_COMMENT_NODE + " } }"
)
_COMMENT_NODE = "id databaseId body createdAt author { " + _ACTOR + " }"
_TIMELINE_NODE = """
      __typename
      ... on ReviewRequestedEvent {
        id
        createdAt
        actor { @ACTOR@ }
        requestedReviewer {
          __typename
          ... on User { login databaseId }
          ... on Team { slug name }
        }
      }
      ... on ReviewRequestRemovedEvent {
        id
        createdAt
        actor { @ACTOR@ }
        requestedReviewer {
          __typename
          ... on User { login databaseId }
          ... on Team { slug name }
        }
      }
      ... on ReviewDismissedEvent {
        id
        createdAt
        actor { @ACTOR@ }
        databaseId
        previousReviewState
        dismissalMessage
        review { databaseId }
        # The commit that caused the dismissal: equal to the head means a push
        # dismissed it, different means it was dismissed by hand (prd/104 §8.7).
        pullRequestCommit { commit { oid } }
      }
      ... on MergedEvent {
        id
        createdAt
        actor { @ACTOR@ }
        commit { oid }
        mergeRefName
      }
      ... on ClosedEvent {
        id
        createdAt
        actor { @ACTOR@ }
        stateReason
      }
      ... on ReopenedEvent {
        id
        createdAt
        actor { @ACTOR@ }
      }
      ... on ReadyForReviewEvent {
        id
        createdAt
        actor { @ACTOR@ }
      }
      ... on ConvertToDraftEvent {
        id
        createdAt
        actor { @ACTOR@ }
      }
      ... on HeadRefForcePushedEvent {
        id
        createdAt
        actor { @ACTOR@ }
        # Both heads: ``beforeCommit`` is the old head the REST event omits, so
        # a force push is exact in *both* directions (phase-2 introspection).
        beforeCommit { oid }
        afterCommit { oid }
        ref { name }
      }
      ... on HeadRefDeletedEvent {
        id
        createdAt
        actor { @ACTOR@ }
      }
      ... on HeadRefRestoredEvent {
        id
        createdAt
        actor { @ACTOR@ }
      }
"""

_PR_FIELDS = """
  number
  title
  body
  state
  isDraft
  createdAt
  updatedAt
  closedAt
  mergedAt
  merged
  mergedBy { @ACTOR@ }
  mergeCommit { oid }
  additions
  deletions
  changedFiles
  baseRefName
  headRefName
  headRefOid
  author { @ACTOR@ }
  reviewDecision
  reviews(first: 100) {
    totalCount
    pageInfo { hasNextPage endCursor }
    nodes { @REVIEW@ }
  }
  reviewThreads(first: 100) {
    totalCount
    pageInfo { hasNextPage endCursor }
    nodes { @THREAD@ }
  }
  comments(first: 100) {
    totalCount
    pageInfo { hasNextPage endCursor }
    nodes { @COMMENT@ }
  }
  commits(first: 100) {
    totalCount
    pageInfo { hasNextPage endCursor }
    nodes {
      commit {
        oid
        messageHeadline
        message
        authoredDate
        committedDate
        author { name email user { login databaseId } }
      }
    }
  }
  # ``nodes`` is a union (``PullRequestTimelineItems``), so nothing may be
  # selected on it but ``__typename``: every field, including the ``id`` and the
  # ``createdAt``/``actor`` pair, is selected inside a concrete event fragment.
  timelineItems(first: 100, itemTypes: [@TYPES@]) {
    totalCount
    pageInfo { hasNextPage endCursor }
    nodes { @TIMELINE@ }
  }
"""


def _expand(template: str) -> str:
    """Fill the composition placeholders until none is left.

    Two passes at most: the timeline selection is inserted by one token and
    carries the actor token itself, so a single pass would leave it unexpanded.
    """
    out = template
    for _ in range(3):
        before = out
        for token, value in (
            ("@ACTOR@", _ACTOR),
            ("@REVIEW@", _REVIEW_NODE),
            ("@THREAD@", _THREAD_NODE),
            ("@COMMENT@", _COMMENT_NODE),
            ("@TIMELINE@", _TIMELINE_NODE),
            ("@TYPES@", ", ".join(forge.GITHUB_TIMELINE_TYPES)),
        ):
            out = out.replace(token, value)
        if out == before:
            break
    return out


PR_FIELDS = _expand(_PR_FIELDS)

#: The node selection of each paginatable connection, for a follow-up page.
_CONNECTION_SELECTIONS = {
    "reviews": _REVIEW_NODE,
    "comments": _COMMENT_NODE,
    "reviewThreads": _THREAD_NODE,
    "timelineItems": _expand(_TIMELINE_NODE),
}


def _followup_query(field: str) -> str:
    """One more page of one connection of one PR (``after: $after``)."""
    arguments = f"first: {PAGE_SIZE}, after: $after"
    if field == "timelineItems":
        arguments += ", itemTypes: [" + ", ".join(forge.GITHUB_TIMELINE_TYPES) + "]"
    return (
        "query($owner: String!, $name: String!, $number: Int!, $after: String) {\n"
        "  rateLimit { cost }\n"
        "  repository(owner: $owner, name: $name) {\n"
        "    pullRequest(number: $number) {\n"
        "      " + field + "(" + arguments + ") {\n"
        "        totalCount\n"
        "        pageInfo { hasNextPage endCursor }\n"
        "        nodes { " + _CONNECTION_SELECTIONS[field] + " }\n"
        "      }\n"
        "    }\n"
        "  }\n"
        "}"
    )


def _thread_comments_query() -> str:
    """One more page of one review thread's comments."""
    return (
        "query($id: ID!, $after: String) {\n"
        "  rateLimit { cost }\n"
        "  node(id: $id) {\n"
        "    ... on PullRequestReviewThread {\n"
        f"      comments(first: {PAGE_SIZE}, after: $after) {{\n"
        "        totalCount\n"
        "        pageInfo { hasNextPage endCursor }\n"
        "        nodes { " + _THREAD_COMMENT_NODE + " }\n"
        "      }\n"
        "    }\n"
        "  }\n"
        "}"
    )


def detail_query(numbers: Sequence[int]) -> str:
    """One batched query: five PRs per request, one alias each, per repo.

    The per-PR selection is a named fragment on purpose: the query is sent once
    per five PRs, and repeating the whole selection per alias would make the
    request body and the server's parse the dominant cost for a small batch.
    """
    aliases = "\n  ".join(
        f"p{int(number)}: pullRequest(number: {int(number)}) {{ ...PullRequestDetail }}"
        for number in numbers
    )
    return (
        "query($owner: String!, $name: String!) {\n"
        # ``rateLimit.cost`` is the *measured* price of this call (one point per
        # started 100 resources for GraphQL), so the run report can say what a
        # batch cost instead of predicting it (prd/104 §6, §8.9).
        "  rateLimit { cost remaining resetAt }\n"
        f"  repository(owner: $owner, name: $name) {{\n  {aliases}\n  }}\n}}\n"
        f"fragment PullRequestDetail on PullRequest {{{PR_FIELDS}}}"
    )


def _followup_query(field: str) -> str:
    """One more page of one connection of one PR (``after: $after``)."""
    arguments = f"first: {PAGE_SIZE}, after: $after"
    if field == "timelineItems":
        arguments += ", itemTypes: [" + ", ".join(forge.GITHUB_TIMELINE_TYPES) + "]"
    return (
        "query($owner: String!, $name: String!, $number: Int!, $after: String) {\n"
        "  rateLimit { cost }\n"
        "  repository(owner: $owner, name: $name) {\n"
        "    pullRequest(number: $number) {\n"
        "      " + field + "(" + arguments + ") {\n"
        "        totalCount\n"
        "        pageInfo { hasNextPage endCursor }\n"
        "        nodes { " + _CONNECTION_SELECTIONS[field] + " }\n"
        "      }\n"
        "    }\n"
        "  }\n"
        "}"
    )


def _thread_comments_query() -> str:
    """One more page of one review thread's comments."""
    return (
        "query($id: ID!, $after: String) {\n"
        "  rateLimit { cost }\n"
        "  node(id: $id) {\n"
        "    ... on PullRequestReviewThread {\n"
        f"      comments(first: {PAGE_SIZE}, after: $after) {{\n"
        "        totalCount\n"
        "        pageInfo { hasNextPage endCursor }\n"
        "        nodes { " + _THREAD_COMMENT_NODE + " }\n"
        "      }\n"
        "    }\n"
        "  }\n"
        "}"
    )


def detail_batch(
    client: GithubClient, owner: str, repo: str, numbers: Sequence[int]
) -> tuple[dict[int, dict], list[int], dict[int, str]]:
    """Fetch a batch; return ``(nodes by number, numbers that stayed missing)``.

    Three failure modes, three answers — the difference matters because a wrong
    answer here is silent and permanent (the per-PR cursor moves on):

    * a **query/schema/authorization error** raises :class:`GithubError`. A
      rejected query returns no nodes for *any* PR, and returning ``{}`` would
      look exactly like "the PR does not exist" (the live phase-1 P0: a schema
      error would have stored an event-less PR per row).
    * a ``null`` alias or an ``errors[]`` entry that names one alias (a deleted
      or transferred PR) is retried alone, and whatever still fails is returned
      as missing — the caller skips that PR and does *not* advance its cursor.
    * a batch that comes back whole is returned as it is.
    """
    numbers = [int(number) for number in numbers]
    if not numbers:
        return {}, [], {}
    payload = client.graphql(detail_query(numbers), {"owner": owner, "name": repo})
    nodes, failed, broken_fields, messages, fatal = _detail_outcome(payload, numbers)
    if fatal is not None:
        raise GithubError(f"graphql detail query rejected: {fatal}")
    for number in sorted(failed):
        alone = client.graphql(detail_query([number]), {"owner": owner, "name": repo})
        retried, _still, retry_broken, retry_messages, retry_fatal = _detail_outcome(
            alone, [number]
        )
        if retry_fatal is not None:
            raise GithubError(f"graphql detail query rejected: {retry_fatal}")
        # A retry only counts when the *errored field* came back: an alias that
        # resolves with the field still null is a half-read PR, and reducing it
        # would freeze that half into the store (review F6). The first pass's
        # errored fields are checked too -- the retry may simply answer without
        # an error and with the field still null.
        wanted = list(broken_fields.get(number) or ()) + list(
            retry_broken.get(number) or ()
        )
        broken = [field for field in wanted if not _has_field(retried.get(number), field)]
        if number in retried and not broken:
            nodes[number] = retried[number]
            failed.discard(number)
            broken_fields.pop(number, None)
            messages.pop(number, None)
        elif number in retried:
            broken_fields[number] = broken
            messages[number] = retry_messages.get(number) or messages.get(number, "")
    reasons = {
        int(number): (
            "graphql: field(s) "
            + ", ".join(broken_fields.get(number) or ())
            + " returned null"
            if broken_fields.get(number)
            else (
                "graphql: " + messages[number]
                if messages.get(number)
                else "graphql: no node returned for this PR"
            )
        )
        for number in failed
    }
    # A failed PR's node is not returned: half a PR is not a read, and a caller
    # that takes "node present" as "read" would freeze the half into the store.
    for number in failed:
        nodes.pop(number, None)
    return nodes, sorted(failed), reasons


def _has_field(node: Mapping[str, Any] | None, field: str) -> bool:
    """Is ``field`` present and non-null on a returned node?"""
    if not isinstance(node, Mapping):
        return False
    value = node.get(field)
    if value is None:
        return False
    # A connection whose nodes are all null is not an answer either.
    if isinstance(value, Mapping) and "nodes" in value:
        return value.get("nodes") is not None
    return True


def _detail_outcome(
    payload: dict, numbers: Sequence[int]
) -> tuple[dict[int, dict], set[int], dict[int, list[str]], dict[int, str], str | None]:
    """Parse a response: ``(nodes, failed aliases, broken fields, messages, fatal)``."""
    errors = payload.get("errors") or []
    repository = (payload.get("data") or {}).get("repository")
    nodes: dict[int, dict] = {}
    for number in numbers:
        node = (repository or {}).get(f"p{number}") if isinstance(repository, Mapping) else None
        if isinstance(node, Mapping):
            nodes[number] = dict(node)
    named: set[int] = set()
    broken: dict[int, list[str]] = {}
    messages_by_number: dict[int, str] = {}
    pathless = False
    messages: list[str] = []
    for error in errors:
        message = str(error.get("message") or "").splitlines()[0][:200]
        messages.append(message)
        steps = [str(step) for step in error.get("path") or []]
        aliases = [
            step for step in steps if step.startswith("p") and step[1:].isdigit()
        ]
        if not aliases:
            pathless = True
            continue
        number = int(aliases[0][1:])
        named.add(number)
        messages_by_number.setdefault(number, message)
        # Everything after the alias in the path is the *field* that failed; a
        # path that stops at the alias is the PR itself (deleted, transferred).
        index = steps.index(aliases[0])
        for field_name in steps[index + 1:]:
            broken.setdefault(number, []).append(field_name)
    if errors and not nodes and pathless:
        # No data and an error that blames no alias: the query itself was
        # refused. Never "these PRs do not exist".
        return {}, set(), {}, {}, "; ".join(messages[:3]) or "unknown graphql error"
    if repository is None and errors:
        return {}, set(), {}, {}, "; ".join(messages[:3]) or "no repository in the response"
    failed = {int(number) for number in numbers if int(number) not in nodes}
    return nodes, failed | named, broken, messages_by_number, None


# --------------------------------------------------------------------------- #
# one PR: the rest of its read
# --------------------------------------------------------------------------- #
def read_pull(
    client: GithubClient,
    owner: str,
    repo: str,
    number: int,
    node: dict,
    row: Mapping[str, Any],
    *,
    observed_at: datetime,
) -> dict:
    """Everything describing one PR, as the adapter wants it.

    What the list row already says (how many comments of each kind) decides
    whether the append-only resources are asked for at all: a PR with no review
    comments and no conversation comments costs one GraphQL alias and two CI
    requests, nothing more.
    """
    head = str(node.get("headRefOid") or ((row.get("head") or {}).get("sha") or ""))
    # The *detail* node's counts, not the list row's: the measured list row has
    # no comment counts at all, and the detail query already returned them for
    # free. Zero of either means the resource has nothing to say for this PR.
    threads_total = _total(node.get("reviewThreads"))
    comments_total = _total(node.get("comments"))
    review_comments: list[dict] = []
    issue_comments: list[dict] = []
    if threads_total is None or threads_total > 0:
        review_comments = list(
            client.iter_pages(
                f"/repos/{owner}/{repo}/pulls/{number}/comments", kind="review_comments"
            )
        )
    if comments_total is None or comments_total > 0:
        issue_comments = list(
            client.iter_pages(
                f"/repos/{owner}/{repo}/issues/{number}/comments", kind="issue_comments"
            )
        )
    checks: list[dict] = []
    statuses: list[dict] = []
    if head:
        checks = list(
            client.iter_pages(
                f"/repos/{owner}/{repo}/commits/{head}/check-runs", kind="checks"
            )
        )
        status_payload = client.get(
            f"/repos/{owner}/{repo}/commits/{head}/status", kind="statuses"
        )
        if status_payload.ok:
            statuses = list((status_payload.json() or {}).get("statuses") or [])
    commits = _node_commits(node)
    truncated = int((node.get("commits") or {}).get("totalCount") or 0) > len(commits)
    if truncated:
        # The forged window is capped at ``first: 100``; the REST list is the
        # fallback (its own cap is 250, documented). Either way the *head* comes
        # from ``headRefOid``, never from this list (§8.5).
        commits = _rest_commits(client, owner, repo, number)
    cut_connections: list[str] = []
    for field in ("reviews", "comments", "reviewThreads", "timelineItems"):
        nodes, cut = _paginate(client, owner, repo, number, node, field)
        node[field] = {**(node.get(field) or {}), "nodes": nodes}
        if cut:
            cut_connections.append(field)
    if _paginate_thread_comments(client, node.get("reviewThreads") or {}):
        cut_connections.append("reviewThreads.comments")
    return {
        "node": node,
        "number": number,
        "row": dict(row),
        "truncated": sorted(set(cut_connections)),
        "commits": commits,
        "commits_total": int((node.get("commits") or {}).get("totalCount") or len(commits)),
        "commits_truncated": truncated,
        "reviews": list((node.get("reviews") or {}).get("nodes") or []),
        "review_threads": list((node.get("reviewThreads") or {}).get("nodes") or []),
        "review_comments": review_comments,
        "issue_comments": issue_comments,
        "timeline": list((node.get("timelineItems") or {}).get("nodes") or []),
        "checks": checks,
        "statuses": statuses,
        "observed_at": observed_at,
    }


def _paginate(
    client: GithubClient, owner: str, repo: str, number: int, node: Mapping[str, Any],
    field: str,
) -> tuple[list[dict], bool]:
    """Every node of one connection, page by page. ``(nodes, truncated)``.

    ``first: 100`` is a page, not a limit: a long-lived PR's merge event, a
    dismissed approval or a resolved thread past the first page would otherwise
    be silently missing — and a thread beyond the window would be re-emitted as
    its own *unresolved* thread, which is worse than missing (prd/104 phase-1
    review F4). ``MAX_CONNECTION`` bounds the walk; past it the connection is
    reported truncated instead of fetched without bound.
    """
    connection = node.get(field) or {}
    nodes = list(connection.get("nodes") or [])
    page = connection.get("pageInfo") or {}
    while page.get("hasNextPage"):
        if len(nodes) >= MAX_CONNECTION:
            return nodes, True
        cursor = page.get("endCursor")
        if not cursor:
            return nodes, True
        body = client.graphql(
            _followup_query(field),
            {"owner": owner, "name": repo, "number": int(number), "after": cursor},
        )
        errors = body.get("errors") or []
        if errors:
            raise GithubError(
                f"graphql {field} page rejected: "
                + str(errors[0].get("message") or "")[:200]
            )
        more = (((body.get("data") or {}).get("repository") or {}).get("pullRequest") or {})
        connection = more.get(field) or {}
        nodes.extend(connection.get("nodes") or [])
        page = connection.get("pageInfo") or {}
    return nodes, False


def _paginate_thread_comments(client: GithubClient, threads: Mapping[str, Any]) -> bool:
    """Follow each thread's comment pages; ``True`` when one was cut short."""
    truncated = False
    for thread in threads.get("nodes") or []:
        comments = thread.get("comments") or {}
        page = comments.get("pageInfo") or {}
        while page.get("hasNextPage"):
            if len(comments.get("nodes") or []) >= MAX_CONNECTION:
                truncated = True
                break
            cursor = page.get("endCursor")
            thread_id = thread.get("id")
            if not cursor or not thread_id:
                truncated = True
                break
            body = client.graphql(
                _thread_comments_query(), {"id": thread_id, "after": cursor}
            )
            errors = body.get("errors") or []
            if errors:
                raise GithubError(
                    "graphql review-thread comments page rejected: "
                    + str(errors[0].get("message") or "")[:200]
                )
            more = (((body.get("data") or {}).get("node") or {}).get("comments") or {})
            comments["nodes"] = list(comments.get("nodes") or []) + list(
                more.get("nodes") or []
            )
            thread["comments"] = comments
            page = more.get("pageInfo") or {}
            comments["pageInfo"] = page
    return truncated


def _total(connection: Any) -> int | None:
    """A GraphQL connection's ``totalCount``, or ``None`` when it was not asked."""
    if not isinstance(connection, Mapping):
        return None
    value = connection.get("totalCount")
    return int(value) if isinstance(value, int) else None


def _node_commits(node: Mapping[str, Any]) -> list[dict]:
    rows: list[dict] = []
    for item in (node.get("commits") or {}).get("nodes") or []:
        commit = (item or {}).get("commit") or {}
        oid = commit.get("oid")
        if not oid:
            continue
        author = commit.get("author") or {}
        login = (author.get("user") or {}).get("login")
        rows.append(
            {
                "id": oid,
                "message": commit.get("messageHeadline") or commit.get("message") or "",
                "author": {
                    "id": (author.get("user") or {}).get("databaseId"),
                    "login": login,
                    "name": login or author.get("name"),
                    "email": author.get("email"),
                },
                "authorTimestamp": _ms(commit.get("authoredDate")),
                "committerTimestamp": _ms(commit.get("committedDate")),
            }
        )
    return rows


def _rest_commits(
    client: GithubClient, owner: str, repo: str, number: int
) -> list[dict]:
    rows: list[dict] = []
    for row in client.iter_pages(
        f"/repos/{owner}/{repo}/pulls/{number}/commits", kind="commits"
    ):
        commit = row.get("commit") or {}
        # The row's own ``author`` is the *GitHub account* (id + login); the git
        # author inside ``commit`` is a name and an address. Both are worth
        # keeping: the account is the identity key, the address is the linking
        # signal (prd/104 §8.1), and using only one of them splits one human in
        # two.
        account = row.get("author") or {}
        author = commit.get("author") or {}
        rows.append(
            {
                "id": row.get("sha"),
                "message": (commit.get("message") or "").splitlines()[0] if commit.get("message") else "",
                "author": {
                    "id": account.get("id"),
                    "login": account.get("login"),
                    "name": account.get("login") or author.get("name"),
                    "email": author.get("email"),
                    "type": account.get("type") or "User",
                },
                "authorTimestamp": _ms(author.get("date")),
                "committerTimestamp": _ms((commit.get("committer") or {}).get("date")),
            }
        )
    return rows


# --------------------------------------------------------------------------- #
# the DC-shaped PR record the reducer reads
# --------------------------------------------------------------------------- #
def pull_record(
    row: Mapping[str, Any], node: Mapping[str, Any] | None = None
) -> dict:
    """A GitHub PR -> the PR record ``Reducer.reduce`` reads (``pr.pr``).

    The reducer still consumes a *PR record* (id, state, dates, refs, author,
    merge commit, diff size); phase 0 neutralised its *activities*, not this.
    The mapping is deliberately thin and total: every key here is one the
    reducer or the article filter reads, and nothing is invented — a missing
    GitHub value stays missing rather than becoming a plausible default.
    """
    node = node or {}
    head = row.get("head") or {}
    base = row.get("base") or {}
    merged_at = row.get("merged_at") or node.get("mergedAt")
    merge_sha = row.get("merge_commit_sha") or ((node.get("mergeCommit") or {}).get("oid"))
    if merged_at:
        state = "MERGED"
    elif str(row.get("state") or "").lower() == "closed":
        state = "DECLINED"
    else:
        state = "OPEN"
    additions = node.get("additions", row.get("additions"))
    deletions = node.get("deletions", row.get("deletions"))
    record = {
        "id": int(row.get("number") or node.get("number")),
        "state": state,
        "title": row.get("title"),
        "description": row.get("body"),
        "createdDate": row.get("created_at"),
        "updatedDate": row.get("updated_at"),
        "closedDate": row.get("closed_at") or node.get("closedAt"),
        "fromRef": {
            "displayId": head.get("ref") or node.get("headRefName"),
            "latestCommit": node.get("headRefOid") or head.get("sha"),
        },
        "toRef": {
            "displayId": base.get("ref") or node.get("baseRefName"),
            "latestCommit": base.get("sha"),
        },
        "author": {"user": row.get("user") or {}},
        "properties": {},
    }
    if merge_sha:
        record["properties"] = {"mergeCommit": {"id": merge_sha}}
    if isinstance(additions, int) and isinstance(deletions, int):
        record["megaspeedDiffSize"] = {
            "lines_added": additions,
            "lines_removed": deletions,
        }
    return record


def pull_request(owner: str, repo: str, row: Mapping[str, Any],
                 node: Mapping[str, Any] | None = None) -> PullRequest:
    """The ``PullRequest`` the reducer and the shared walk helpers take."""
    return PullRequest(owner, repo, pull_record(row, node))


# --------------------------------------------------------------------------- #
# the walk
# --------------------------------------------------------------------------- #
def collect_github(
    cfg: Config,
    transport,
    source: str = SOURCE,
    limit: int | None = None,
    *,
    identity: IdentityTable | None = None,
    state: ScrapeState | None = None,
    pr_state: PullRequestState | None = None,
    full: bool = False,
    progress=None,
    push_classifier=None,
    text_classifier=None,
    resume_run_id: str | None = None,
    carry_events: list[dict] | None = None,
    carry_objects: list[dict] | None = None,
    checkpoint=None,
    checkpoint_every: int = 0,
    verify_quiet: bool = False,
    pepper: bytes | None = None,
    sleep=time.sleep,
) -> Collected:
    """Read every configured GitHub repo and reduce it in memory.

    The contract is :func:`ingest.scrape.collect`'s, one-for-one: the same
    cursors, the same checkpoint callback, the same ``Collected``. What differs
    is only the read path (a batched GraphQL detail instead of per-PR REST) and
    the two facts only GitHub has (the recorded head and the per-PR cutoff that
    §8.2/§8.3 are about).
    """
    as_of = utcnow()
    run_id = f"{source}-{as_of.strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:6]}"
    key_filter = KeyFilter.build(
        cfg.ticket_regex, cfg.key_shape, cfg.ticket_projects, cfg.ticket_keys
    )
    ident = identity or IdentityTable(cfg.identity_path)
    # prd/104 §8.1: a GitHub actor is keyed ``gh:<id>``. The source decides,
    # once, and every actor in this run resolves through it.
    reducer = Reducer(
        cfg, ident, key_filter, as_of,
        classifier=text_classifier, pepper=pepper, actor_source=GITHUB,
    )
    stats = Stats()
    out = Collected(
        source=source,
        as_of=as_of,
        run_id=run_id,
        stats=stats,
        ticket_regex=cfg.ticket_regex,
        ticket_projects=cfg.ticket_projects,
        ticket_keys=cfg.ticket_keys,
        push_classifier=push_classifier,
        text_classifier=text_classifier,
        resumed=bool(carry_events or carry_objects),
    )
    # The conditional-request cache lives with the rest of the raw-zone state.
    # Without a state dir (a probe, a test) there is nowhere to put it and
    # nothing to share with a next run, so the walk stays unconditional -- the
    # cache must never be written into the working directory.
    state_dir = Path(state.path).parent if state is not None else None
    etags = ETagCache(state_dir / ETAG_FILE) if state_dir is not None else None
    if full and etags is not None:
        # ``--full`` is the documented escape from a bad watermark or a lost
        # ``prs.json``; a cached tag must not be able to answer it (review F3).
        etags.entries.clear()
        etags.dirty = True
    client = GithubClient(
        transport,
        base_url=cfg.gh_base_url,
        token=cfg.gh_token,
        api_version=cfg.gh_api_version,
        per_page=100,
        etags=etags,
        sleep=sleep,
        # Politeness is for a real API; a replay is in-process and a delay
        # there is pure test latency.
        min_interval=0.1 if getattr(transport, "live", False) else 0.0,
    )
    since = _parse_since(cfg.gh_since)
    fidelity = {
        "pushes_force": 0,
        "pushes_inferred": 0,
        "pushes_old_inferred": 0,
        "pushes_unobserved_h": 0,
        "pushes_without_dismissal": 0,
        "dismissal_setting_unknown": False,
        "not_read": {},
        "not_mapped": {},
        "requested_not_mapped": [],
        "truncated_connections": {},
        "dismissals_out_of_window": 0,
        "team_requests": 0,
        "push_reasons": {},
        "commits_truncated": 0,
        "graphql_batches": 0,
        "graphql_points": 0.0,
        "waits": 0,
        "waited_seconds": 0.0,
        "since_skipped": 0,
        "since_skipped_open": 0,
        "repos": {},
    }

    def bump(bucket: dict, key: str, by: int = 1) -> None:
        bucket[key] = bucket.get(key, 0) + by

    def note_not_read(payloads: Mapping[str, Any], row: Mapping[str, Any]) -> None:
        # What the design reads and deliberately does not store (§2 "not read on
        # purpose"): counted so a reviewer can see the choice, never silently.
        node = payloads.get("node") or {}
        for name, present in (
            ("files", int(node.get("changedFiles") or 0) > 0),
            ("labels", bool(row.get("labels"))),
            ("milestones", bool(row.get("milestone"))),
            ("assignees", bool(row.get("assignees") or row.get("assignee"))),
            ("team_rosters", bool(row.get("requested_teams"))),
        ):
            if present:
                bump(fidelity["not_read"], name)

    completed: list[str] = []
    pending = 0
    stop = False
    #: Every push natural id this run counted, so a PR re-read (a cursor miss, a
    #: checkpoint replay) cannot inflate the fidelity split (review F11).
    counted_pushes: set[str] = set()
    for owner, repo in cfg.gh_repos:
        label = f"{owner}/{repo}"
        previous = None if full else (state.repo_watermark(source, label) if state else None)
        cursor = previous
        newest: datetime | None = None
        truncated = False
        early_stopped = False
        kept_before = stats.prs_kept
        repo_seen = repo_dropped = repo_settled = repo_skipped = repo_failed = 0
        repo_since = repo_since_open = 0
        # What a full page means on *this* server: the first page's length. A
        # short page is the last page, and a full page entirely below the
        # watermark means every later page is too (the list is updated-desc).
        page_size = 0
        planned: list[tuple[PullRequest, list[str], dict]] = []

        def known(number: int, label: str = label) -> bool:
            """Does this PR have a per-PR entry (i.e. was it ever read)?"""
            return pr_state is not None and pr_state.get(source, f"{label}#{int(number)}") is not None

        repo_error: str | None = None
        try:
            for page in client.iter_pulls(owner, repo, conditional=not full, known=known):
                if page.unchanged:
                    # Every row on it is exactly what the last run *kept*: no detail
                    # call can change an answer (and a 304 costs no budget).
                    stats.prs_seen += page.count
                    repo_seen += page.count
                    repo_skipped += page.count
                    stats.prs_skipped_watermark += page.count
                    continue
                rows = page.rows or []
                page_size = max(page_size, page.count)
                all_below = (
                    previous is not None
                    and bool(rows)
                    and page.count >= page_size
                    and all((_row_stamp(r) or datetime.min) < previous for r in rows)
                )
                if progress is not None:
                    # A `--limit` is the only denominator a walk has: without one the
                    # line reports the rate and the totals, never a made-up ETA.
                    progress.tick(
                        prs_seen=repo_seen,
                        prs_kept=stats.prs_kept - kept_before,
                        prs_skipped=repo_skipped + repo_dropped,
                        requests=client.requests,
                        events=len(stats.events),
                        # `--limit` is global, so the denominator is the global
                        # count; on a single-repo run the two are the same number.
                        done=stats.prs_seen,
                        total=limit,
                    )
                for row in rows:
                    if limit is not None and stats.prs_seen >= limit:
                        truncated = True
                        stop = True
                        # The run did not see the repo, so it must not move the
                        # source watermark (see ``Collected.truncated``): the PRs it
                        # read carry older events than the newest one, and the next
                        # run's overlap window would drop them.
                        out.truncated = True
                        break
                    stats.prs_seen += 1
                    repo_seen += 1
                    stamp = _row_stamp(row)
                    if stamp is not None:
                        newest = stamp if newest is None else max(newest, stamp)
                        stats.watermark = (
                            stamp if stats.watermark is None else max(stats.watermark, stamp)
                        )
                    if since is not None:
                        created = _row_stamp({"updatedDate": row.get("created_at")})
                        if created is not None and created < since:
                            repo_since += 1
                            if str(row.get("state") or "").lower() != "closed":
                                # The PRD promises the report says how many *open*
                                # PRs a `--since` bound skipped: an open PR skipped
                                # on age is a gap a reader must know about, a closed
                                # one is history.
                                repo_since_open += 1
                            stats.prs_skipped_watermark += 1
                            repo_skipped += 1
                            continue
                    pr = pull_request(owner, repo, row)
                    reason = _unchanged(pr, stamp, pr_state, source, previous, full, resume_run_id)
                    if reason is not None:
                        repo_skipped += 1
                        if reason == "settled":
                            stats.prs_skipped_settled += 1
                            repo_settled += 1
                        elif reason == "resumed":
                            stats.prs_skipped_resumed += 1
                        else:
                            stats.prs_skipped_watermark += 1
                        continue
                    keys = _list_keys(key_filter, pr.pr) if cfg.prefilter else []
                    if cfg.prefilter and not keys:
                        # One list row, zero detail calls: the pre-filter's whole
                        # point (prd/104 §6 lever 5).
                        stats.prs_dropped += 1
                        repo_dropped += 1
                        if pr_state is not None:
                            pr_state.record(
                                source, pr.label, state=pr.state, updated=stamp,
                                done=pr.closed, ticket_keys=[], run_id=run_id,
                            )
                        continue
                    planned.append((pr, keys, row))
                if stop:
                    break
                if all_below:
                    early_stopped = True
                    break

            # -- detail + reduction: bounded look-ahead, ordered, checkpointed --- #
            # The fetch runs ahead of the reduction by at most ``concurrency``
            # batches, and the batches are *reduced* in submission order, so the
            # output is deterministic regardless of which request finished first.
            # The reason for the bounded window (rather than "fetch the repo, then
            # reduce it") is crash safety: a kill must cost one batch and leave a
            # checkpoint, exactly as the per-PR walk does for DC.
            batches = [
                planned[start : start + BATCH_SIZE]
                for start in range(0, len(planned), BATCH_SIZE)
            ]

            def fetch(batch):
                """One batched query + the per-PR reads for up to five PRs."""
                numbers = [pr.id for pr, _keys, _row in batch]
                nodes, missing, reasons = detail_batch(client, owner, repo, numbers)
                fetched = []
                for pr, keys, row in batch:
                    node = None if pr.id in missing else nodes.get(pr.id)
                    if node is None:
                        fetched.append(
                            (pr, keys, row, None, None,
                             reasons.get(pr.id) or "no node returned for this PR")
                        )
                        continue
                    try:
                        payloads = read_pull(
                            client, owner, repo, pr.id, node, row, observed_at=as_of
                        )
                    except GithubError as exc:
                        fetched.append((pr, keys, row, None, None, str(exc)))
                        continue
                    fetched.append((pr, keys, row, payloads, node, None))
                return fetched

            def reduce_one(pr, keys, row, payloads, node, error) -> None:
                nonlocal pending, repo_settled, repo_failed
                if payloads is None:
                    # The PR was not read: nothing is written about it, its per-PR
                    # cursor is *not* created, and the repo cursor will not move.
                    # The message is the one GitHub sent, so the failure names itself
                    # (prd/104 phase-1 review F1/F2).
                    repo_failed += 1
                    out.failures.append(
                        {"repo": label, "pr_id": pr.id, "error": str(error or "unread")}
                    )
                    return
                # ``--full`` re-reads every PR from scratch, so the per-PR cursor must
                # not feed the push rules either: its recorded head would make the
                # snapshot push of a moved head vanish (a copy, not a rebuild) and
                # its cutoff would suppress the older timeline force pushes. Both are
                # cursor state, and ``--full`` is the documented escape from it.
                entry = (
                    {} if full
                    else ((pr_state.get(source, pr.label) if pr_state else None) or {})
                )
                cutoff = _cutoff(entry)
                pr_state_ctx = {"head": entry.get("head") or "", "cutoff": cutoff}
                activities = forge.github_activities(pr_state_ctx, payloads)
                head = str(node.get("headRefOid") or "")
                pr.pr = pull_record(row, node)
                pr.commits = list(payloads.get("commits") or [])
                _ensure_head_commit(pr, head)
                pr.build_statuses = []
                for activity in activities:
                    if activity.kind != "pushed":
                        continue
                    if activity.natural in counted_pushes:
                        continue
                    counted_pushes.add(activity.natural)
                    if activity.payload.get("observed") == "timeline":
                        # Both heads known (the event's ``beforeCommit`` or the
                        # previous event's head): an exact force push.
                        fidelity["pushes_force"] += 1
                        if activity.payload.get("old_source") == "recorded":
                            # The event is exact in time and destination, but the
                            # old head is our own record, not the forge's.
                            fidelity["pushes_old_inferred"] += 1
                    else:
                        fidelity["pushes_inferred"] += 1
                        # ``pushes_unobserved_h`` is Σ, over this run's snapshot
                        # pushes, of "how long before this observation the PR was
                        # last read". Two PRs' windows are two different windows, so
                        # they add; two *reads* of one PR do not, because the push is
                        # counted once by natural id.
                        if cutoff is not None:
                            fidelity["pushes_unobserved_h"] += max(
                                0.0, (as_of - cutoff).total_seconds() / 3600.0
                            )
                    reason = activity.payload.get("push_class_reason")
                    if not cfg.push_class:
                        # The classifier is off for this run, so "unreachable" is not
                        # the reason a push has no class: nothing tried.
                        reason = "push_class_off"
                    if reason:
                        bump(fidelity["push_reasons"], str(reason))
                pushes = sum(1 for activity in activities if activity.kind == "pushed")
                dismissals = sum(
                    1 for activity in activities if activity.kind == "approval_lost"
                )
                if pushes and not dismissals:
                    # A repo that dismisses stale approvals would have emitted a
                    # dismissal for at least one of these (§8.9): the report says the
                    # setting is unknowable rather than showing a cross-boundary rate.
                    fidelity["pushes_without_dismissal"] += pushes
                if payloads.get("commits_truncated"):
                    fidelity["commits_truncated"] += 1
                excursion = forge.github_report(payloads)
                for name, count in excursion["not_mapped"].items():
                    bump(fidelity["not_mapped"], name, count)
                fidelity["dismissals_out_of_window"] += excursion["dismissals_out_of_window"]
                fidelity["team_requests"] += excursion["team_requests"]
                for field in payloads.get("truncated") or ():
                    bump(fidelity["truncated_connections"], str(field))
                fidelity["requested_not_mapped"] = list(excursion["requested_not_mapped"])
                note_not_read(payloads, row)
                _note_placements(key_filter, pr, stats)
                reducer.reduce(pr, keys, activities, stats)
                stats.prs_kept += 1
                if pr_state is not None:
                    pr_state.record(
                        source, pr.label, state=pr.state, updated=_row_stamp(row),
                        done=pr.closed and not _head_moved(entry, head),
                        ticket_keys=keys, run_id=run_id, head=head,
                    )
                if pr.closed:
                    stats.prs_settled += 1
                    repo_settled += 1
                pending += 1
                if progress is not None:
                    # The walk has enumerated the plan, so this phase *does* have a
                    # denominator: PRs read out of the PRs planned for this repo.
                    progress.tick(
                        prs_seen=repo_seen,
                        prs_kept=stats.prs_kept - kept_before,
                        prs_skipped=repo_skipped + repo_dropped,
                        requests=client.requests,
                        events=len(stats.events),
                        done=stats.prs_kept - kept_before + repo_failed,
                        total=len(planned),
                    )
                if checkpoint is not None and checkpoint_every > 0 and pending >= checkpoint_every:
                    pending = 0
                    _reflect(out, stats, reducer, carry_events, carry_objects)
                    checkpoint(out, completed, label)

            pool = (
                ThreadPoolExecutor(max_workers=cfg.gh_concurrency)
                if cfg.gh_concurrency > 1 and len(batches) > 1
                else None
            )
            try:
                look_ahead = cfg.gh_concurrency if pool is not None else 1
                queue = deque(batches[:look_ahead])
                rest = deque(batches[look_ahead:])
                while queue:
                    batch = queue.popleft()
                    fetched = (pool.submit(fetch, batch).result()
                               if pool is not None else fetch(batch))
                    for pr, keys, row, payloads, node, error in fetched:
                        reduce_one(pr, keys, row, payloads, node, error)
                    if rest:
                        queue.append(rest.popleft())
            finally:
                if pool is not None:
                    pool.shutdown()
        except RepoUnavailable as exc:
            # One repo the token cannot read (a 404 for a renamed or private
            # repo, a 5xx) is that repo's failure, not the run's: the repos
            # already walked keep their rows, and ``partial`` names this one.
            # A rejected *query* stays a GithubError and aborts (a client bug
            # must never be recorded as a per-repo accident).
            repo_error = str(exc)

        if repo_error is not None:
            # The repo's cursor does not move (nothing was promised for it), the
            # run continues with the next repo, and the CLI exits non-zero
            # through ``partial`` unless the operator passes --allow-partial.
            out.failures.append({"repo": label, "pr_id": None, "error": repo_error})
            out.repo_watermarks[label] = cursor
            out.repos[label] = {
                "prs_seen": repo_seen,
                "prs_kept": stats.prs_kept - kept_before,
                "prs_dropped": repo_dropped,
                "prs_settled": repo_settled,
                "prs_skipped": repo_skipped,
                "prs_failed": 1,
                "since_skipped": repo_since,
                "since_skipped_open": repo_since_open,
                "truncated": False,
                "watermark_advanced": False,
                "early_stopped": False,
                "failed": True,
            }
            if progress is not None:
                progress.emit(f"[scrape] warning: {label}: {repo_error}")
            # Not in ``completed``: a resume must re-walk it, and its counters
            # are not reconciled because the walk stopped mid-repo.
            if stop:
                break
            continue

        # -- the quiescence guard (one conditional request) ----------------- #
        if verify_quiet:
            before = newest
            after = _quiet_stamp(client, owner, repo)
            if before is not None and after is not None and after > before:
                out.source_moved.append(label)
                if progress is not None:
                    progress.emit(
                        f"[scrape] warning: {label} changed during the walk"
                        f" ({iso(before)} -> {iso(after)}); the source was not quiescent"
                    )

        # The counter identity a reviewer can check by arithmetic:
        # seen == kept + dropped + skipped + failed, where ``skipped`` already
        # counts settled, resumed, at-the-watermark, `--since` and 304 rows.
        _reconciled(
            label=label, seen=repo_seen, kept=stats.prs_kept - kept_before,
            dropped=repo_dropped, skipped=repo_skipped, failed=repo_failed,
        )

        # A repo water mark is a promise that every PR at/below it was read. A
        # failed PR breaks that promise, so the cursor stays where it was and the
        # next run re-walks (`--full` is then unnecessary, which is the point:
        # phase-1 review F2).
        advanced = not truncated and repo_failed == 0
        if advanced and newest is not None:
            cursor = newest if cursor is None else max(cursor, newest)
        out.repo_watermarks[label] = cursor
        out.repos[label] = {
            "prs_seen": repo_seen,
            # From the statistics, not from the plan: a batch that failed after
            # being planned is not "kept" (review F11).
            "prs_kept": stats.prs_kept - kept_before,
            "prs_dropped": repo_dropped,
            "prs_settled": repo_settled,
            "prs_skipped": repo_skipped,
            "prs_failed": repo_failed,
            "since_skipped": repo_since,
            "since_skipped_open": repo_since_open,
            "truncated": truncated,
            "watermark_advanced": advanced,
            "early_stopped": early_stopped,
        }
        fidelity["since_skipped"] += repo_since
        fidelity["since_skipped_open"] += repo_since_open
        if stop:
            break
        completed.append(label)
        if checkpoint is not None and checkpoint_every > 0:
            pending = 0
            _reflect(out, stats, reducer, carry_events, carry_objects)
            checkpoint(out, completed, None)

    if etags is not None:
        etags.save()
    _reflect(out, stats, reducer, carry_events, carry_objects)
    out.requests = client.requests
    out.requests_by_kind = dict(sorted(client.requests_by_kind.items()))
    out.keys_by_placement = dict(sorted(stats.keys_by_placement.items()))
    out.identity = ident
    fidelity.update(
        {
            "requests": client.requests,
            "requests_by_kind": dict(sorted(client.requests_by_kind.items())),
            "graphql_batches": client.graphql_batches,
            "graphql_points": round(client.graphql_points, 3) or None,
            "waits": len(client.waits),
            "waited_seconds": round(sum(client.waits), 3),
            "dismissal_setting_unknown": bool(fidelity["pushes_without_dismissal"]),
            "not_read": dict(sorted(fidelity["not_read"].items())),
            "not_mapped": dict(sorted(fidelity["not_mapped"].items())),
            "push_reasons": dict(sorted(fidelity["push_reasons"].items())),
            # Σ over this run's snapshot pushes of "time since this PR was last
            # read": two PRs' windows add, two reads of one push do not.
            "pushes_unobserved_h": round(fidelity["pushes_unobserved_h"], 2),
            "pushes_unobserved_h_basis": (
                "sum over this run's snapshot pushes of hours between the per-PR "
                "cursor and the observation"
            ),
            "pushes_old_inferred": int(fidelity["pushes_old_inferred"]),
            "requested_not_mapped": list(fidelity["requested_not_mapped"]),
            "truncated_connections": dict(sorted(fidelity["truncated_connections"].items())),
            "dismissals_out_of_window": int(fidelity["dismissals_out_of_window"]),
            "team_requests": int(fidelity["team_requests"]),
            "since_skipped_open": int(fidelity["since_skipped_open"]),
            "prs_failed": len(out.failures),
            "partial": bool(out.failures),
            "budget": {
                # The plan the read implies: one list page per 100 rows read,
                # one batched detail query per five kept PRs. ``measured`` is
                # what the client actually asked for, so a regression in either
                # direction is visible in the run report.
                "batch_size": BATCH_SIZE,
                "predicted_detail_queries": (stats.prs_kept + BATCH_SIZE - 1) // BATCH_SIZE,
                "measured": client.requests,
            },
        }
    )
    out.github = fidelity
    return out


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _reflect(out: Collected, stats: Stats, reducer, carry_events, carry_objects) -> None:
    """Point ``out`` at the in-flight accumulator (a checkpoint reads it)."""
    out.events = list(stats.events)
    out.relations = list(stats.relations)
    out.objects = _merge_objects(
        carry_objects or [], [*stats.objects, *_people_objects(stats, reducer)]
    )
    out.carried_events = list(carry_events or [])


def _reconciled(*, label: str, seen: int, kept: int, dropped: int, skipped: int,
                failed: int) -> None:
    """The counter identity every repo's report must satisfy.

    ``seen == kept + dropped + skipped + failed``, where ``skipped`` already
    counts settled, resumed, at-the-watermark, `--since` and 304 rows. Both
    directions are an error: over-counting invents work, and under-counting has
    *lost* a row -- the PR was listed and then neither read nor accounted for,
    which is the silent gap this guard exists for (phase-1 review F11).
    """
    accounted = kept + dropped + skipped + failed
    if accounted != seen:
        raise GithubError(
            f"{label}: counters do not reconcile: seen {seen} !="
            f" kept {kept} + dropped {dropped} +"
            f" skipped {skipped} + failed {failed} = {accounted}"
        )


def _row_stamp(row: Mapping[str, Any]) -> datetime | None:
    value = row.get("updatedDate") or row.get("updated_at") or 0
    return to_naive_utc(value) if value else None


def _cutoff(entry: Mapping[str, Any]) -> datetime | None:
    """The accepted cursor for one PR: the only thing §8.2 lets pushes read."""
    recorded = entry.get("updated_date") if entry else None
    return to_naive_utc(recorded) if recorded else None


def _head_moved(entry: Mapping[str, Any], head: str) -> bool:
    recorded = str((entry or {}).get("head") or "")
    return bool(recorded and head and recorded != head)


def _ensure_head_commit(pr: PullRequest, head: str) -> None:
    """A build must always link to ``COMMIT:{head}`` (§8.5).

    The commit list is capped (100 here, 250 on REST) and the head is not
    guaranteed to be inside the window, so a build on the head would otherwise
    have nothing to point at. A synthesized record carries no message and no
    date -- the honest shape of "we know this commit exists, not what it says".
    """
    if not head:
        return
    if any(str(commit.get("id")) == head for commit in pr.commits):
        return
    pr.commits.append(
        {
            "id": head,
            "message": "",
            "author": {},
            "authorTimestamp": None,
            "committerTimestamp": None,
        }
    )


def _quiet_stamp(client: GithubClient, owner: str, repo: str) -> datetime | None:
    """The newest ``updated_at`` after the walk (one conditional request)."""
    try:
        response = client.get(
            f"/repos/{owner}/{repo}/pulls",
            {"state": "all", "sort": "updated", "direction": "desc", "per_page": 1},
            kind="list",
            conditional=True,
        )
    except Exception:  # noqa: BLE001 - a guard must never kill a scrape
        return None
    if response.status == 304 or not response.ok:
        return None
    rows = response.json() or []
    return _row_stamp(rows[0]) if rows else None


def _parse_since(value: str) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return to_naive_utc(text if "T" in text else f"{text}T00:00:00Z")
    except ValueError as exc:
        raise GithubError(f"bad --since/MEGASPEED_GH_SINCE {text!r}: expected YYYY-MM-DD") from exc


def _ms(value: Any) -> int | None:
    """ISO-8601 -> epoch milliseconds (the store's DC-shaped commit clock)."""
    if value in (None, ""):
        return None
    try:
        return int(to_naive_utc(value).timestamp() * 1000)
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------- #
# live transport
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class HttpGithubResponse:
    status: int
    url: str
    headers: Mapping[str, str] = field(default_factory=dict)
    body: Any = None

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300

    def header(self, name: str, default: str | None = None) -> str | None:
        return self.headers.get(name.lower(), default)

    def json(self) -> Any:
        return self.body

    @property
    def next_url(self) -> str | None:
        header = self.header("link") or ""
        for part in header.split(","):
            if 'rel="next"' in part:
                start = part.find("<")
                end = part.find(">")
                if 0 <= start < end:
                    return part[start + 1 : end]
        return None


class HttpGithubTransport:
    """The live transport: two HTTP verbs, stdlib only (prd/104 §2).

    Kept here rather than in :mod:`ingest.transport` because that module's
    transport is Bitbucket-shaped (its auth is Basic/token on a DC base URL and
    it has no request headers).
    """

    #: A real network transport: the only one that needs pacing.
    live = True

    def __init__(self, base_url: str, *, token: str = "", timeout: float = 30.0):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout

    def _request(self, method: str, url: str, *, params=None, headers=None, body=None):
        import urllib.error
        import urllib.parse
        import urllib.request

        if params:
            query = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
            url = f"{url}{'&' if '?' in url else '?'}{query}"
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(url, data=data, method=method)
        for key, value in (headers or {}).items():
            request.add_header(key, value)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                payload = response.read()
                return HttpGithubResponse(
                    response.status,
                    response.geturl(),
                    {k.lower(): v for k, v in response.headers.items()},
                    json.loads(payload) if payload else None,
                )
        except urllib.error.HTTPError as exc:
            payload = exc.read()
            return HttpGithubResponse(
                exc.code,
                exc.geturl(),
                {k.lower(): v for k, v in (exc.headers or {}).items()},
                json.loads(payload) if payload else None,
            )

    def get(self, path: str, params: Mapping[str, Any] | None = None,
            headers: Mapping[str, str] | None = None) -> HttpGithubResponse:
        url = path if path.startswith("http") else self.base_url + path
        return self._request("GET", url, params=params, headers=headers)

    def post(self, path: str, body: Any = None,
             headers: Mapping[str, str] | None = None) -> HttpGithubResponse:
        url = path if path.startswith("http") else self.base_url + path
        return self._request("POST", url, headers=headers, body=body)
