"""Jira Data Center REST client (issues, changelog, worklogs, sprints, fields).

Written against the real DC 9.17 paths listed in ``prd/04-exports.md``:

    /rest/api/2/field                                   # custom-field discovery
    /rest/api/2/status                                  # status -> category
    /rest/api/2/search?jql=...                          # issue list (paged)
    /rest/api/2/issue/{key}?expand=changelog            # fields + history
    /rest/api/2/issue/{key}/worklog                     # native worklogs
    /rest/tempo-timesheets/4/worklogs/{key}             # Tempo worklogs (add-on)
    /rest/agile/1.0/board?projectKeyOrId=PROJ           # scrum board
    /rest/agile/1.0/board/{id}/sprint                   # sprint list
    /rest/agile/1.0/sprint/{id}/issue                   # sprint membership

The client is transport-agnostic: fixture mode (:class:`FixtureJiraTransport`)
and live mode (:class:`ingest.transport.HttpTransport`) share it, so a fixture
run exercises the paging, URL building and parsing rather than bypassing them.

Two shape facts the rest of the ingest relies on:

* **Jira DC has no stable custom-field ids across installations.** "Epic Link",
  "Sprint" and "Story Points" are ``customfield_10100`` / ``_10104`` / ``_10106``
  on the lab and something else elsewhere, so they are *discovered* by name
  (:meth:`JiraClient.field_ids`) and can be pinned by config.
* **The Sprint field is a serialized Greenhopper blob**, not a plain id
  (``com.atlassian.greenhopper.service.sprint.Sprint@…[id=3,name=…]``). The id
  is parsed out of it; newer builds return a list of objects instead.

Nothing here writes anything: raw payloads stay in memory and are reduced to
keys / pseudonyms / closed labels by :mod:`ingest.jira_pipeline`.
"""

from __future__ import annotations

import re
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Iterator

API2 = "/rest/api/2"
AGILE = "/rest/agile/1.0"
#: Tempo Server/DC's worklog API (an add-on; the lab cannot install Tempo, so
#: fixture mode serves its shape instead -- prd/30).
TEMPO = "/rest/tempo-timesheets/4"
#: Issue list page size. The list is cheap per row (key + updated), so ask for
#: the largest page DC allows.
LIST_PAGE_LIMIT = 100
#: Custom fields the ingest needs, by their Jira *name*. Ids are discovered.
FIELD_EPIC_LINK = "Epic Link"
FIELD_SPRINT = "Sprint"
FIELD_STORY_POINTS = "Story Points"

#: The fields the reducer reads from one issue (the per-issue fetch). Listed
#: explicitly rather than asking Jira for every navigable field: a field the
#: reducer needs must be visible here, and the payload stays the size the walk
#: actually pays for. ``duedate`` (prd/86, the ticket's target end) and
#: ``issuelinks`` (prd/87, its dependencies) are the newest additions. Custom
#: fields -- Epic Link, Sprint, Story Points, a site's own due-date field --
#: are appended by the scrape once resolved, because their ids differ per
#: installation.
ISSUE_FIELDS = (
    "issuetype",
    "summary",
    "created",
    "updated",
    "resolution",
    "resolutiondate",
    "assignee",
    "reporter",
    "creator",
    "worklog",
    "duedate",
    "issuelinks",
)

_SPRINT_ID = re.compile(r"\bid=(\d+)\b")


class JiraError(RuntimeError):
    pass


class JiraPageError(JiraError):
    """A paged collection ended before the server said it would.

    ``/search`` (and the agile lists) declare ``total``; a page that comes back
    empty while ``startAt < total`` is a *truncated response*, not the end of the
    collection. Treating it as the end turns a partial read into a green run --
    the walk stops, the bundle is short, and the cursor moves past rows nobody
    read.
    """


def request_kind(path: str) -> str:
    """Classify a request path for the scrape cost report (prd/14)."""
    if path.endswith("/field"):
        return "fields"
    if path.endswith("/status"):
        return "statuses"
    if path.endswith("/serverInfo"):
        return "serverinfo"
    if "/worklog" in path:
        return "worklog"
    if path.endswith("/changelog"):
        return "changelog"
    if path.endswith(("/search", "/search/jql")):
        return "search"
    if re.search(r"/issue/[^/]+$", path):
        return "issue"
    if re.search(r"/sprint/\d+/issue$", path):
        return "sprint-issues"
    if path.endswith("/sprint"):
        return "sprints"
    if path.endswith("/board"):
        return "boards"
    return "other"


def sprint_id(value) -> int | None:
    """The numeric id out of a Jira Sprint field value, in any of its shapes."""
    if value in (None, "", [], {}):
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, dict):
        raw = value.get("id")
        return int(raw) if str(raw or "").isdigit() else None
    if isinstance(value, (list, tuple)):
        for item in value:
            found = sprint_id(item)
            if found is not None:
                return found
        return None
    text = str(value)
    if text.isdigit():
        return int(text)
    match = _SPRINT_ID.search(text)
    return int(match.group(1)) if match else None


def user_of(record: dict | None) -> dict:
    """Normalise a Jira user record to the shape the identity table expects."""
    if not record:
        return {}
    return {
        "name": record.get("name") or record.get("accountId") or "",
        # The installation-local user key (``JIRAUSER10102``): never a primary
        # identity, but the only thing left when a record has no name, no e-mail
        # and no display name (see pseudonym.jira_actor_key).
        "key": record.get("key") or "",
        "displayName": record.get("displayName") or "",
        "emailAddress": record.get("emailAddress") or "",
        "accountType": record.get("accountType") or "",
        "active": record.get("active", True),
    }


def tempo_worklog(row: dict) -> dict:
    """One Tempo Server/DC worklog row -> the native Jira worklog shape.

    Tempo keys the record ``worklogId`` (Jira's native shape keys it ``id``) and
    stamps it ``dateCreated``/``dateUpdated``; the reducer reads ``id`` and
    ``created``, so the two are reconciled here rather than in the pipeline.
    This mirrors the Cloud adapter's ``worklogId`` -> ``id`` rename, so a store
    built from either Tempo flavour has the same event shape as one built from
    native worklogs.

    ``comment`` is raw human text and the ingest never reads it (prd/02), so it
    is dropped instead of carried forward: a raw-text path that does not need to
    exist must not exist.
    """
    worklog = {key: value for key, value in row.items() if key != "comment"}
    if not worklog.get("id") and worklog.get("worklogId") is not None:
        worklog["id"] = str(worklog["worklogId"])
    if not worklog.get("created") and worklog.get("dateCreated"):
        worklog["created"] = worklog["dateCreated"]
    if not worklog.get("updated") and worklog.get("dateUpdated"):
        worklog["updated"] = worklog["dateUpdated"]
    return worklog


@dataclass
class JiraClient:
    transport: object
    page_limit: int = 50
    min_interval: float = 0.0  # politeness delay between requests
    list_page_limit: int = LIST_PAGE_LIMIT
    requests: int = 0
    requests_by_kind: Counter = field(default_factory=Counter)
    _last_request: float = 0.0
    #: The REST namespace this client speaks. Cloud overrides it with ``/rest/api/3``.
    api: str = API2
    #: Read worklogs through the Tempo Server/DC add-on instead of Jira's native
    #: ``/issue/{key}/worklog`` (prd/30). The reduced events are identical.
    tempo: bool = False

    # -- low level -------------------------------------------------------
    def _get(self, path: str, params: dict | None = None, kind: str | None = None) -> dict:
        self.requests_by_kind[kind or request_kind(path)] += 1
        if self.min_interval:
            wait = self.min_interval - (time.monotonic() - self._last_request)
            if wait > 0:
                time.sleep(wait)
        self._last_request = time.monotonic()
        self.requests += 1
        try:
            return self.transport.get(path, params)
        except JiraError:
            raise
        except Exception as exc:  # transport errors are all "the source said no"
            raise JiraError(f"GET {path} failed: {exc}") from exc

    def _pages(
        self,
        path: str,
        params: dict | None = None,
        *,
        kind: str | None = None,
        page_limit: int | None = None,
    ) -> Iterator[dict]:
        """Walk a Jira paged collection (``search``: ``issues``; agile: ``values``)."""
        limit = self.page_limit if page_limit is None else page_limit
        start = 0
        while True:
            page = self._get(path, {**(params or {}), "startAt": start, "maxResults": limit}, kind=kind)
            values = None
            for key in ("issues", "values", "worklogs", "histories"):
                if key in page:
                    values = page.get(key)
                    break
            values = list(values or [])
            yield from values
            start += len(values)
            if page.get("isLast") is True:
                return
            total = page.get("total")
            if total is not None and start >= int(total):
                return
            if not values:
                if total is not None and start < int(total):
                    # The server says there is more, and handed back nothing.
                    # That is an interruption (a shifting index, a proxy that
                    # swallowed the page, a JQL that timed out server-side),
                    # never a complete collection: say so instead of ending the
                    # walk as if it had finished.
                    raise JiraPageError(
                        f"{path}: empty page at startAt={start} but total={total};"
                        " the collection is truncated, not finished"
                    )
                return

    # -- metadata --------------------------------------------------------
    def check(self) -> dict:
        """Cheap connectivity probe; never called by fixture mode."""
        return self._get(f"{API2}/serverInfo", kind="serverinfo")

    def fields(self) -> list[dict]:
        return list(self._get(f"{API2}/field", kind="fields") or [])

    def field_ids(self) -> dict[str, str]:
        """Jira field *name* -> field id (``Story Points`` -> ``customfield_10106``)."""
        return {
            str(entry.get("name") or ""): str(entry.get("id") or "")
            for entry in self.fields()
            if entry.get("name") and entry.get("id")
        }

    def status_categories(self) -> dict[str, str]:
        """Status id -> status *category* key (``new``/``indeterminate``/``done``).

        The category is what crosses into the store; the workflow's own status
        names never do (prd/02 "Status / assignee / sprint / points").
        """
        out: dict[str, str] = {}
        for entry in self._get(f"{API2}/status", kind="statuses") or []:
            category = (entry.get("statusCategory") or {}).get("key")
            if entry.get("id") and category:
                out[str(entry["id"])] = str(category)
        return out

    # -- agile -----------------------------------------------------------
    def boards(self, project: str) -> list[dict]:
        path = f"{AGILE}/board"
        return list(self._pages(path, {"projectKeyOrId": project}, kind="boards"))

    def scrum_board(self, project: str) -> int | None:
        """The project's scrum board id (sprints only exist on scrum boards)."""
        boards = self.boards(project)
        for board in boards:
            if str(board.get("type") or "").lower() == "scrum":
                return int(board["id"])
        return int(boards[0]["id"]) if boards else None

    def sprints(self, board_id: int) -> list[dict]:
        path = f"{AGILE}/board/{board_id}/sprint"
        return list(
            self._pages(path, {"state": "future,active,closed"}, kind="sprints")
        )

    def sprint_issue_keys(self, sprint_id: int) -> list[str]:
        path = f"{AGILE}/sprint/{sprint_id}/issue"
        return [
            str(issue.get("key"))
            for issue in self._pages(path, {"fields": "key"}, kind="sprint-issues")
            if issue.get("key")
        ]

    # -- issues ----------------------------------------------------------
    def search(self, jql: str, fields: str = "key,updated") -> Iterator[dict]:
        """Issue rows matching ``jql`` (``key`` + ``updated`` by default)."""
        path = f"{API2}/search"
        yield from self._pages(
            path,
            {"jql": jql, "fields": fields, "validateQuery": "false"},
            kind="search",
            page_limit=self.list_page_limit,
        )

    def count(self, jql: str) -> int | None:
        """Exact number of issues a JQL matches, or ``None`` when unavailable.

        Used by the probe so a diagnostic does not page through a 100k-issue
        project just to print a number. DC reports ``total`` for
        ``maxResults=0``; Cloud's cursor search has no total, so its override
        asks the approximate-count endpoint first.
        """
        try:
            payload = self._get(
                f"{API2}/search",
                {"jql": jql, "maxResults": 0, "fields": "key"},
                kind="search-count",
            )
            total = (payload or {}).get("total")
            return int(total) if total is not None else None
        except Exception:
            return None

    def field_suggestions(self, field_name: str, value: str) -> list[dict]:
        """JQL autocomplete suggestions for one field value (prd/66).

        The Team field compares by **team id**, not by name; the JQL editor turns
        a typed name into that id through this endpoint, and so do we. Each
        result is ``{value, displayName, ...}`` (``value`` is the id).
        """
        payload = self._get(
            f"{self.api}/jql/autocompletedata/suggestions",
            {"fieldName": field_name, "fieldValue": value},
            kind="suggestions",
        )
        return list((payload or {}).get("results") or [])

    def issue(self, key: str, *, changelog: bool = True, fields: str | None = None) -> dict:
        """One issue with its full history (``expand=changelog``).

        ``fields`` is the projection this caller reads (``ISSUE_FIELDS`` plus the
        site's resolved custom fields); ``None`` keeps Jira's own default. The
        scrape always names the projection, so a field the reducer needs cannot
        be silently missing on one site and present on another.
        """
        path = f"{API2}/issue/{key}"
        params: dict[str, str] = {}
        if changelog:
            params["expand"] = "changelog"
        if fields:
            params["fields"] = fields
        return self._get(path, params or None, kind="issue")

    def changelog(self, key: str) -> list[dict]:
        """Every history of one issue, paged (prd/04).

        ``expand=changelog`` returns **one page** (DC caps it at 100 entries) and
        declares the real size in ``changelog.total``. Reading only that page and
        recording the issue as settled loses every later change forever -- the
        issue sits below the cursor, so nothing asks for it again. This is the
        rest of the history, from the endpoint DC and Cloud both page.
        """
        return list(self._pages(f"{self.api}/issue/{key}/changelog", kind="changelog"))

    def worklogs(self, key: str) -> list[dict]:
        if self.tempo:
            return self.tempo_worklogs(key)
        path = f"{API2}/issue/{key}/worklog"
        return list(self._pages(path, kind="worklog"))

    def tempo_worklogs(self, key: str) -> list[dict]:
        """Tempo Server/DC worklogs for one issue, in the native worklog shape.

        Tempo returns a bare JSON list (some builds wrap it in ``worklogs``);
        each row is normalised by :func:`tempo_worklog` so the reducer reads it
        exactly like a native worklog.
        """
        payload = self._get(f"{TEMPO}/worklogs/{key}", kind="worklog")
        rows = payload.get("worklogs") if isinstance(payload, dict) else payload
        return [tempo_worklog(row) for row in (rows or []) if isinstance(row, dict)]

    def inline_worklogs(self, issue: dict) -> list[dict]:
        """Worklogs already inside an issue's ``fields`` (search projection)."""
        block = (issue.get("fields") or {}).get("worklog") or {}
        return list(block.get("worklogs") or [])

    def complete_worklogs(self, issue: dict) -> list[dict]:
        """Every worklog of ``issue``: the inline page when it is complete.

        ``fields=worklog`` returns at most one page (20) of logs. Only when that
        page is truncated does the scrape pay for the worklog endpoint -- the
        common case is a single request per issue either way. With ``tempo`` the
        add-on is the source of truth, so its endpoint is always read.
        """
        if self.tempo:
            return self.worklogs(str(issue.get("key")))
        inline = self.inline_worklogs(issue)
        block = (issue.get("fields") or {}).get("worklog") or {}
        total = block.get("total")
        if total is None or len(inline) >= int(total):
            return inline
        return self.worklogs(str(issue.get("key")))


def sprint_state(value: str | None) -> str:
    """Jira Agile sprint state -> the closed ``SPRINT_STATE`` label."""
    state = str(value or "").strip().lower()
    return state if state in ("future", "active", "closed") else "future"


__all__ = [
    "AGILE",
    "API2",
    "FIELD_EPIC_LINK",
    "FIELD_SPRINT",
    "FIELD_STORY_POINTS",
    "ISSUE_FIELDS",
    "JiraClient",
    "JiraError",
    "LIST_PAGE_LIMIT",
    "TEMPO",
    "request_kind",
    "sprint_id",
    "sprint_state",
    "tempo_worklog",
    "user_of",
]
