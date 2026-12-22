"""Replay transport for the recorded GitHub corpus (prd/104 §2).

The corpus under ``tests/fixtures/github`` is hand-authored synthetic JSON that
mirrors the shapes the real API returns. This module serves it over the
interface the GitHub client is expected to use — ``get``/``post`` returning a
:class:`Response` with ``status``, ``body`` and ``headers`` — so the client's
paging, conditional-request, rate-limit and GraphQL paths are exercised without
a network, a clock or a dependency.

Three deliberate behavours, each with a test:

* **An unknown route raises** (:class:`GithubFixtureError`). A silent empty body
  would let a client read the wrong resource and still look green.
* **A known route with an unknown commit sha answers ``404``.** That is what the
  real API does, and it is the *only* way the corpus can express "the old head
  is no longer reachable" (prd/104 §3): the reviews of PR 103 point at shas the
  repository no longer has.
* **The rate-limit hook is off unless asked for** (:paramref:`rate_limit_after`),
  and it fires on the Nth request, not after it, so a client that retries gets
  its answer on the next call.

Minimal on purpose: the ingest side is stdlib only, so this is too.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence
from urllib.parse import parse_qsl, urlencode, urlsplit

#: The corpus's repository, and GitHub's public API root. Both are synthetic.
API_ROOT = "https://api.github.com"
DEFAULT_REPO = "demo/widget"

#: ``tests/fixtures/github``, resolved from this file.
FIXTURE_ROOT = Path(__file__).resolve().parent / "fixtures" / "github"


class GithubFixtureError(RuntimeError):
    """The corpus has no answer for the request (never a silent empty body)."""


# --------------------------------------------------------------------------- #
# The response object
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Response:
    """One replay answer: status, parsed body and lower-cased headers."""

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
        if self.body is None:
            raise GithubFixtureError(
                f"HTTP {self.status} from {self.url} carries no body; "
                "callers must honour the status before parsing"
            )
        return self.body

    @property
    def text(self) -> str:
        return "" if self.body is None else json.dumps(self.body)

    @property
    def etag(self) -> str | None:
        return self.header("etag")

    @property
    def retry_after(self) -> int | None:
        raw = self.header("retry-after")
        return int(raw) if raw and raw.isdigit() else None

    @property
    def next_url(self) -> str | None:
        """The ``Link: rel="next"`` target, or ``None`` on the last page."""
        return _link_rel(self.header("link"), "next")

    @property
    def links(self) -> dict[str, str]:
        return _links(self.header("link") or "")

    def raise_for_status(self) -> "Response":
        if not self.ok:
            raise GithubFixtureError(f"HTTP {self.status} for {self.url}")
        return self


def _links(header: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in header.split(","):
        match = re.search(r"<(?P<url>[^>]+)>\s*;\s*rel=\"?(?P<rel>[^\";]+)\"?", part.strip())
        if match:
            out[match["rel"]] = match["url"]
    return out


def _link_rel(header: str | None, rel: str) -> str | None:
    return _links(header or "").get(rel)


# --------------------------------------------------------------------------- #
# Routing
# --------------------------------------------------------------------------- #
_PULLS = re.compile(r"^/repos/(?P<owner>[^/]+)/(?P<repo>[^/]+)/pulls$")
_PULL = re.compile(
    r"^/repos/(?P<owner>[^/]+)/(?P<repo>[^/]+)/pulls/(?P<number>\d+)"
    r"(?:/(?P<sub>[a-z-]+))?$"
)
_ISSUE = re.compile(
    r"^/repos/(?P<owner>[^/]+)/(?P<repo>[^/]+)/issues/(?P<number>\d+)"
    r"(?:/(?P<sub>[a-z-]+))?$"
)
_COMMIT = re.compile(
    r"^/repos/(?P<owner>[^/]+)/(?P<repo>[^/]+)/commits/(?P<sha>[0-9a-fA-F]{7,40})"
    r"(?:/(?P<sub>[a-z-]+))?$"
)
_GRAPHQL = re.compile(r"^/graphql$")

#: ``alias: pullRequest(number: 101)`` and ``pullRequest(number: 101)``.
_PULL_REQUEST_REF = re.compile(
    r"(?:(?P<alias>[A-Za-z_]\w*)\s*:\s*)?pullRequest\s*\(\s*"
    r"(?:number\s*:\s*)?(?P<number>\d+)\s*[,)]",
    re.IGNORECASE,
)
#: ``alias: repository(owner: "demo", name: "widget")``.
_REPOSITORY_REF = re.compile(
    r"(?:(?P<alias>[A-Za-z_]\w*)\s*:\s*)?repository\s*\(", re.IGNORECASE
)

#: What each PR-scoped subresource is served from.
_PULL_SUBS = {
    "commits": "pr-{n}-commits.json",
    "reviews": "pr-{n}-reviews.json",
    "comments": "pr-{n}-review-comments.json",
}
#: The PR's history is filed under ``/issues/`` — the forge's conflation.
_ISSUE_SUBS = {
    "comments": "pr-{n}-comments.json",
    "timeline": "pr-{n}-timeline.json",
    "events": "pr-{n}-timeline.json",
}


class GithubReplay:
    """Serves :data:`FIXTURE_ROOT` over a request/response transport.

    Only the interface the client is expected to use is implemented: a method,
    a path (absolute URL or ``/repos/...``), query parameters, request headers
    and — for ``POST /graphql`` — a JSON body.
    """

    def __init__(
        self,
        root: Path | str | None = None,
        *,
        repo: str = DEFAULT_REPO,
        base_url: str = API_ROOT,
        rate_limit_after: int | Sequence[int] | None = None,
    ) -> None:
        self.root = Path(root) if root is not None else FIXTURE_ROOT
        self.repo = repo
        self.base_url = base_url.rstrip("/")
        if isinstance(rate_limit_after, int):
            self._throttle_at: set[int] = {rate_limit_after}
        else:
            self._throttle_at = {int(n) for n in (rate_limit_after or ())}
        #: Every URL asked, in order — the request budget the PRD asserts on.
        self.requests: list[str] = []
        #: ``(method, url)`` pairs, for a budget that distinguishes GET/POST.
        self.calls: list[tuple[str, str]] = []
        #: URLs that were refused with ``403`` + ``retry-after``.
        self.throttled: list[str] = []
        #: URL → the ETag served for it (the client's conditional-request key).
        self.etags: dict[str, str] = {}
        #: URLs answered ``304`` because the caller sent a matching ``If-None-Match``.
        self.not_modified: list[str] = []
        self._fired: set[int] = set()
        self._cache: dict[Path, Any] = {}
        self._sha_index: dict[str, int] | None = None

    # -- corpus metadata ---------------------------------------------------- #
    @property
    def manifest(self) -> dict:
        return self._json("list.json")

    @property
    def pr_numbers(self) -> list[int]:
        return [int(number) for number in self.manifest["pulls"]]

    @property
    def declared_total(self) -> int:
        return int(self.manifest["declared_total"])

    @property
    def page_size(self) -> int:
        return int(self.manifest["per_page"])

    @property
    def request_count(self) -> int:
        return len(self.requests)

    def pr(self, number: int) -> dict:
        """The single-PR object, for tests that need a fact without a request."""
        return self._json(f"pr-{int(number)}.json")

    def timeline(self, number: int) -> list[dict]:
        return self._collection(f"pr-{int(number)}-timeline.json")

    def force_pushes(self, number: int) -> list[dict]:
        """``head_ref_force_pushed`` events: the new head and nothing else.

        ``commit_id`` is the *new* head. There is no field naming the sha it
        replaced — that absence is the whole reason the reducer observes pushes
        between runs instead of reading them (prd/104 §3).
        """
        return [event for event in self.timeline(number)
                if event["event"] == "head_ref_force_pushed"]

    def commits_total(self, number: int) -> int:
        """Declared commits on a PR — 260 for the truncated one, not the served rows."""
        payload = self._json(f"pr-{int(number)}-commits.json")
        if isinstance(payload, dict):
            return int(payload["commits_total"])
        return len(payload)

    def truncated(self, number: int) -> bool:
        payload = self._json(f"pr-{int(number)}-commits.json")
        return bool(payload.get("truncated")) if isinstance(payload, dict) else False

    def unreachable_shas(self, number: int) -> list[str]:
        """Shas a PR's own files reference but the commits list no longer serves."""
        served = {row["sha"] for row in self._collection(f"pr-{int(number)}-commits.json")}
        referenced = {
            review.get("commit_id")
            for review in self._json(f"pr-{int(number)}-reviews.json")
            if review.get("commit_id")
        }
        referenced |= {
            comment.get("commit_id")
            for comment in self._json(f"pr-{int(number)}-review-comments.json")
            if comment.get("commit_id")
        }
        return sorted(referenced - served)

    def reset(self, *, keep_etags: bool = True) -> None:
        """Forget the request log (and, optionally, the ETag cache)."""
        self.requests.clear()
        self.calls.clear()
        self.throttled.clear()
        self.not_modified.clear()
        self._fired.clear()
        if not keep_etags:
            self.etags.clear()

    # -- transport ---------------------------------------------------------- #
    def get(self, path: str, params: Mapping[str, Any] | None = None,
            headers: Mapping[str, str] | None = None) -> Response:
        return self.request("GET", path, params=params, headers=headers)

    def post(self, path: str, body: Any = None,
             headers: Mapping[str, str] | None = None) -> Response:
        return self.request("POST", path, body=body, headers=headers)

    def graphql(self, query: str, variables: Mapping[str, Any] | None = None) -> Response:
        """``POST /graphql`` with the body the client sends."""
        return self.post("/graphql", {"query": query, "variables": dict(variables or {})})

    def request(self, method: str, path: str, *,
                params: Mapping[str, Any] | None = None,
                headers: Mapping[str, str] | None = None,
                body: Any = None) -> Response:
        method = method.upper()
        url, route = self._resolve(path, params)
        self.calls.append((method, url))
        self.requests.append(url)

        refused = self._throttle(len(self.requests), url)
        if refused is not None:
            return refused

        response = self._dispatch(method, route, path, url, headers, body)

        if method == "GET" and response.ok:
            etag = _etag(response.body)
            self.etags[url] = etag
            if _if_none_match(headers) == etag:
                self.not_modified.append(url)
                return Response(304, url, {"etag": etag}, None)
            response = replace(response, headers={**response.headers, "etag": etag})
        return response

    def _resolve(self, path: str, params: Mapping[str, Any] | None) -> tuple[str, str]:
        """A requested path → (absolute URL, path relative to the API root)."""
        parts = urlsplit(path)
        if parts.scheme:
            origin = f"{parts.scheme}://{parts.netloc}"
            if origin != self.base_url:
                raise GithubFixtureError(
                    f"{origin} is not the configured API root ({self.base_url}); "
                    "the corpus has no answer for it"
                )
        query = dict(parse_qsl(parts.query, keep_blank_values=True))
        for key, value in (params or {}).items():
            if value is not None:
                query[str(key)] = str(value)
        url = self.base_url + parts.path + (("?" + urlencode(query)) if query else "")
        return url, parts.path

    def _throttle(self, number: int, url: str) -> Response | None:
        """Refuse the Nth request once, with ``403`` + ``retry-after: 1``."""
        if number not in self._throttle_at or number in self._fired:
            return None
        self._fired.add(number)
        self.throttled.append(url)
        return Response(
            403,
            url,
            {
                "retry-after": "1",
                "x-ratelimit-remaining": "0",
                "x-ratelimit-reset": "1798761600",
                "content-type": "application/json; charset=utf-8",
            },
            {
                "message": "You have exceeded a secondary rate limit. "
                           "Please wait a few minutes before you try again.",
                "documentation_url": "https://docs.github.com/rest/overview/"
                                     "resources-in-the-rest-api#secondary-rate-limits",
            },
        )

    def _dispatch(self, method: str, route: str, path: str, url: str,
                  headers: Mapping[str, str] | None, body: Any) -> Response:
        if _GRAPHQL.match(route):
            if method != "POST":
                raise GithubFixtureError(f"GraphQL is POST only, got {method} {route}")
            return Response(200, url, {"content-type": "application/json"}, self._graphql(body))

        if method != "GET":
            raise GithubFixtureError(f"the corpus records no {method} {route}")

        query = dict(parse_qsl(urlsplit(url).query, keep_blank_values=True))

        match = _PULLS.match(route)
        if match:
            self._check_repo(match, route)
            return self._pull_page(query, url)

        match = _PULL.match(route)
        if match:
            self._check_repo(match, route)
            return self._pull_resource(int(match["number"]), match["sub"], route, url)

        match = _ISSUE.match(route)
        if match:
            self._check_repo(match, route)
            return self._issue_resource(int(match["number"]), match["sub"], route, url)

        match = _COMMIT.match(route)
        if match:
            self._check_repo(match, route)
            return self._commit_resource(match["sha"], match["sub"], route, url)

        raise GithubFixtureError(
            f"the corpus has no route for {route}; recorded routes are "
            "/repos/{o}/{r}/pulls, /pulls/{n}[/commits|/reviews|/comments], "
            "/issues/{n}[/comments|/timeline], /commits/{sha}/[check-runs|status|statuses] "
            "and POST /graphql"
        )

    def _check_repo(self, match: re.Match[str], route: str) -> None:
        found = f"{match['owner']}/{match['repo']}"
        if found != self.repo:
            raise GithubFixtureError(
                f"{route} names {found}; the corpus records {self.repo} only"
            )

    # -- resource handlers -------------------------------------------------- #
    def _pull_page(self, query: dict[str, str], url: str) -> Response:
        manifest = self.manifest
        pages = manifest["pages"]
        last = max(int(page["page"]) for page in pages)
        page = int(query.get("page", 1))
        if page < 1 or page > last:
            # A real last-plus-one page is an empty array with no Link, not an
            # error: the walk must be able to finish.
            return Response(200, url, {}, [])

        entry = next(item for item in pages if int(item["page"]) == page)
        links: list[tuple[str, str]] = []
        if page < last:
            links.append((self._page_url(query, page + 1), "next"))
            links.append((self._page_url(query, last), "last"))
        if page > 1:
            links.append((self._page_url(query, page - 1), "prev"))
            links.append((self._page_url(query, 1), "first"))
        headers = {"content-type": "application/json"}
        if links:
            headers["link"] = ", ".join(f'<{target}>; rel="{rel}"' for target, rel in links)
        return Response(200, url, headers, self._json(entry["file"]))

    def _page_url(self, query: Mapping[str, str], page: int) -> str:
        params = {k: v for k, v in query.items() if k != "page"}
        params["page"] = str(page)
        return f"{self.base_url}/repos/{self.repo}/pulls?{urlencode(params)}"

    def _pull_resource(self, number: int, sub: str | None, route: str, url: str) -> Response:
        if sub is None:
            return Response(200, url, {}, self._pr(number, route))
        template = _PULL_SUBS.get(sub)
        if template is None:
            raise GithubFixtureError(
                f"the corpus does not record {route}; PR files, merges and requested "
                "reviewers are not read on purpose (prd/104 §2)"
            )
        return Response(200, url, {}, self._collection(template.format(n=number)))

    def _issue_resource(self, number: int, sub: str | None, route: str, url: str) -> Response:
        template = _ISSUE_SUBS.get(sub or "")
        if template is None:
            raise GithubFixtureError(
                f"the corpus does not record {route}; only the PR's comments and "
                "timeline are filed under /issues/ (prd/104 P5)"
            )
        return Response(200, url, {}, self._collection(template.format(n=number)))

    def _commit_resource(self, sha: str, sub: str | None, route: str, url: str) -> Response:
        if sub not in ("check-runs", "status", "statuses"):
            raise GithubFixtureError(
                f"the corpus does not record {route}; commits are read from the PR's "
                "own commits list, never one commit at a time (prd/104 §6)"
            )
        number = self._number_for_sha(sha)
        if number is None:
            # The real answer, and the one the snapshot rule depends on: an old
            # head is simply gone (prd/104 §3, reason: old_head_unreachable).
            return Response(
                404,
                url,
                {"content-type": "application/json"},
                {"message": "Not Found", "status": "404",
                 "documentation_url": "https://docs.github.com/rest/commits/statuses"},
            )
        if sub == "check-runs":
            return Response(200, url, {}, self._json(f"pr-{number}-checks.json"))
        payload = self._json(f"pr-{number}-status.json")
        return Response(200, url, {}, payload["statuses"] if sub == "statuses" else payload)

    # -- GraphQL ------------------------------------------------------------ #
    def _graphql(self, body: Any) -> dict:
        if not isinstance(body, Mapping):
            raise GithubFixtureError("POST /graphql needs an object body")
        query = str(body.get("query") or "")
        variables = body.get("variables") or {}
        targets = self._graphql_targets(query, variables)
        repository = self._repository_alias(query)
        data: dict[str, Any] = {}
        for alias, number in targets.items():
            data[alias] = self._json(f"graphql/pr-{number}.json")
        return {"data": {repository: data}}

    def _graphql_targets(self, query: str, variables: Mapping[str, Any]) -> dict[str, int]:
        targets: dict[str, int] = {}
        for match in _PULL_REQUEST_REF.finditer(query):
            targets[match["alias"] or "pullRequest"] = int(match["number"])
        if targets:
            return targets
        numbers = variables.get("numbers")
        if isinstance(numbers, (list, tuple)):
            return {f"pr{int(number)}": int(number) for number in numbers}
        for key in ("number", "pr"):
            value = variables.get(key)
            if isinstance(value, int):
                return {"pullRequest": value}
        raise GithubFixtureError(
            "the GraphQL query names no pullRequest(number: N) and no variables "
            "carry one; the corpus cannot invent an answer"
        )

    def _repository_alias(self, query: str) -> str:
        match = _REPOSITORY_REF.search(query)
        return (match["alias"] if match and match["alias"] else "repository")

    # -- files -------------------------------------------------------------- #
    def _json(self, name: str) -> Any:
        path = self.root / name
        if path not in self._cache:
            if not path.is_file():
                raise GithubFixtureError(f"missing corpus file {path}")
            self._cache[path] = json.loads(path.read_text(encoding="utf-8"))
        return self._cache[path]

    def _collection(self, name: str) -> list[dict]:
        """A collection file, unwrapping the truncated-commits envelope."""
        payload = self._json(name)
        if isinstance(payload, dict):
            payload = payload["commits"]
        return list(payload)

    def _pr(self, number: int, route: str) -> dict:
        if number not in self._numbers():
            raise GithubFixtureError(
                f"{route} asks for PR #{number}; the corpus records "
                f"{', '.join(str(n) for n in self._numbers())}"
            )
        return self._json(f"pr-{number}.json")

    def _numbers(self) -> list[int]:
        return [int(number) for number in self.manifest["pulls"]]

    def _number_for_sha(self, sha: str) -> int | None:
        if self._sha_index is None:
            index: dict[str, int] = {}
            for number in self._numbers():
                for row in self._collection(f"pr-{number}-commits.json"):
                    index[row["sha"]] = number
            self._sha_index = index
        return self._sha_index.get(sha)


def _etag(body: Any) -> str:
    digest = hashlib.sha1(
        json.dumps(body, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    return f'W/"{digest}"'


def _if_none_match(headers: Mapping[str, str] | None) -> str | None:
    for key, value in (headers or {}).items():
        if key.lower() == "if-none-match":
            return value.strip()
    return None


def iter_pages(replay: GithubReplay, path: str,
               params: Mapping[str, Any] | None = None) -> Iterable[dict]:
    """Follow ``Link: rel="next"`` like a client, without the client."""
    response = replay.get(path, params)
    while True:
        yield from response.json()
        target = response.next_url
        if not target:
            return
        response = replay.get(target)
