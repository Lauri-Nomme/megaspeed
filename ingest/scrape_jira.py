"""Scrape side of the airgap, Jira half: source -> classify -> pseudonymise -> tgz.

The Jira sibling of :mod:`ingest.scrape`. It runs **next to the source**
(prd/11 §1), reads the Jira DC REST API, reduces it to keys / pseudonyms /
closed labels with :mod:`ingest.jira_pipeline`, and writes the same transfer
bundle (:mod:`ingest.bundle`) the Bitbucket scrape writes. It never opens the
DuckDB store.

```
python3 -m ingest scrape --jira --live --project DEL --out export/del-jira.tgz
python3 -m ingest scrape --jira-cloud --live --project DEL --out export/del-jira-cloud.tgz
python3 -m ingest scrape --jira --fixture --out /tmp/jira-fixture.tgz
```

The scope is built from three criteria (prd/18, prd/27, prd/66), in an AND
relationship where they are independent dimensions:

* an explicit ticket set (``MEGASPEED_TICKET_KEYS``) beats an epic set
  (``MEGASPEED_JIRA_EPICS``), which picks the *key* criterion when both are set;
* the project list (``MEGASPEED_JIRA_PROJECTS``) is the criterion when no key or
  epic set is selected;
* a **team set** (``MEGASPEED_JIRA_TEAMS``) is a separate criterion and is
  AND-ed with whichever of the above is active: teams within these epics, teams
  within these projects, teams within these keys.

An epic or team set is resolved once, at the start of the run, with one extra
search (``"Epic Link" in (DEL-1, DEL-2)`` / ``cf[10111] in ("Platform")``); from
then on the walk is an ordinary explicit-key-set walk, and the resolved keys
ride in the bundle manifest so import and ``--verify`` scope the store the same
way.

The Cloud variant (prd/24) is the *same* walk and the same reducer with a
different client (:class:`ingest.jira_cloud.CloudJiraClient`): v3 paths, Bearer
PAT, cursor pagination and Cloud's field ids, so both sources emit the same
objects and events from the same data. Development points it at the local
emulation proxy (``proxy/cloud_jira_proxy.py``); production at a real Cloud URL.

What is read, and why (prd/04):

| Endpoint | Becomes |
| --- | --- |
| ``/rest/api/2/search`` | the issue list: keys + ``updated`` (the watermark) |
| ``/rest/api/2/issue/{key}?expand=changelog`` | the issue snapshot + every status / assignee / due / link / sprint / points change (fields: ``ingest.jira.ISSUE_FIELDS`` + the resolved custom ids) |
| ``/rest/api/2/issue/{key}/worklog`` | native worklogs (only when the inline page is truncated) |
| ``/rest/agile/1.0/board/{id}/sprint`` | Sprint objects (start / end / complete / state) |
| ``/rest/agile/1.0/sprint/{id}/issue`` | membership-at-start vs added-later (only with ``sprint_membership=api``; the default reads the ticket's own Sprint field) |
| ``/rest/api/2/field`` + ``/status`` | custom-field discovery, status -> category |

Local state, kept next to the output and never inside the tgz (prd/11 §3,§5):

```
<state-dir>/
  watermark.json    # per-source event cursor (shared with the Bitbucket scrape)
  jira_issues.json  # per-issue cursor: {updated, done, run_id} (settled = resolved)
  identity.json     # RAW ZONE: Jira + Bitbucket identities -> pseudonym
```

Incremental semantics are the same shape as the Bitbucket side: the watermark
is the max issue ``updated`` seen, the JQL asks for ``updated >= watermark -
overlap``, and an issue that is already recorded and sits below that cutoff is
not fetched again. An issue this scraper has *never* seen is always read in full,
no matter how old it is (the FR-1 rule) -- its history is what we are missing.

Two rules the Jira side needs because its walk is *not* the Bitbucket walk:

* **A capped run does not consume the cursor.** The search is ordered by
  ``updated ASC``, so ``--limit`` reads the *oldest* issues first; a watermark
  taken from every row the page returned would put the unread ones below the
  next run's cutoff and delete them silently. The cap therefore stops the walk
  (no row past it is even read) and the cursor is left where it was, with
  ``truncated: true`` in the manifest.
* **One bad issue is skipped, not fatal.** A 404 on a moved/deleted issue, a
  permission error or a 5xx that outlived the transport retries is counted in
  ``failures`` and skipped; it is not recorded in the per-issue cursor, so a
  later run inside the overlap window retries it.

Crash safety is the Bitbucket contract, adapted to a walk that reduces as it
goes: the in-flight marker (``complete: false`` + the chain), the identity map,
the staged rows, ``jira_issues.json`` and only then the cursor are checkpointed
every ``--checkpoint-every`` issues and at every project boundary, the next run
resumes from that checkpoint, and the issues the interrupted run already
checkpointed are skipped by their ``run_id`` (their events ride in the carried
rows). A checkpoint is incremental -- it stages only the rows added since the
last one in ``<out>.parts/`` (:class:`ingest.bundle.BundleSpool`) and the tgz is
written once at the end, so it costs O(new issues) rather than O(bundle so far).
A checkpoint never advances the global cursor -- the walk is per project, so a
mid-run cursor would strand a later project's older issues.

A corrupt checkpoint must not cost the run either (mirrors :mod:`ingest.scrape`).
While a run is in flight the state records the **chain** it belongs to (the
watermark it started from and the run ids whose ``jira_issues.json`` entries are
covered only by the spool). If the spool of an incomplete run cannot be read, the
resume does **not** fall back to "those issues were already read": it forgets
exactly that chain's issue entries, rewinds the cursor to the chain's start,
quarantines the spool and walks the span again
(``recovering from lost spool; reprocessing from <ts>``). A state file from a
build that recorded no chain cannot be recovered safely, so the run **aborts**
with a precise message instead of silently skipping the issues.
"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from . import bundle as bundle_mod
from . import taxonomy
from .config import Config
from .jira import (
    FIELD_EPIC_LINK,
    FIELD_SPRINT,
    FIELD_STORY_POINTS,
    ISSUE_FIELDS,
    JiraClient,
    JiraError,
    JiraPageError,
)
from .jira_pipeline import DEFAULT_TARGET_END_FIELD, JiraReducer, JiraStats
from .pipeline import KeyFilter, _object
from .progress import DEFAULT_INTERVAL as DEFAULT_PROGRESS_INTERVAL
from .progress import ProgressReporter
from .pseudonym import IdentityTable
from .scrape import (
    DEFAULT_CHECKPOINT_EVERY,
    IDENTITY_FILE,
    STATE_FILE,
    ScrapeState,
    _merge_events,
    _merge_objects,
    _quarantine_spool,
    _read_checkpoint,
    _write_bundle_atomic,
    default_state_dir,
)
from .timeutil import iso, iso_precise, to_naive_utc, utcnow

ISSUE_STATE_FILE = "jira_issues.json"
ISSUE_STATE_SCHEMA_VERSION = 1
SPRINT_STATE_FILE = "jira_sprints.json"
SPRINT_STATE_SCHEMA_VERSION = 1
#: How far back from the issue watermark a closed sprint is still re-checked,
#: and how many recent closed sprints are always kept in the walk (prd/44
#: NFR-2). Membership of an older, closed sprint cannot change once its
#: ``completeDate`` stops moving.
SPRINT_WATERMARK_DAYS = 30
SPRINT_CLOSED_KEEP = 6
#: The Jira issue types that become objects. Sub-tasks are dropped: their parent
#: carries the estimate and the status that matter.
ISSUE_TYPES = ("Epic", "Story", "Bug", "Task")


# --------------------------------------------------------------------------- #
# local state
# --------------------------------------------------------------------------- #
class JiraIssueState:
    """Per-issue scrape cursor (``jira_issues.json``), the Jira analogue of ``prs.json``.

    ``done`` means "this issue is resolved and we have everything it will ever
    emit": it is skipped with **zero** issue requests while it sits strictly
    below the watermark, and comes back as soon as its ``updated`` moves.
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.sources: dict[str, dict[str, dict]] = {}
        if self.path.exists():
            try:
                payload = json.loads(self.path.read_text())
            except (json.JSONDecodeError, OSError):
                payload = {}
            if payload.get("schema_version") in (None, ISSUE_STATE_SCHEMA_VERSION):
                self.sources = {
                    str(source): dict(entries or {})
                    for source, entries in (payload.get("sources") or {}).items()
                }

    def get(self, source: str, key: str) -> dict | None:
        return (self.sources.get(source) or {}).get(key)

    def entries(self, source: str) -> dict[str, dict]:
        return dict(self.sources.get(source) or {})

    def forget_runs(self, source: str, run_ids: set[str]) -> int:
        """Drop the entries written by ``run_ids``; return how many were dropped.

        Used by the lost-spool recovery (:func:`scrape`): an entry says "this
        issue was read", but the only copy of the rows it produced is the spool
        that turned out to be unreadable, so the issue must be read again.
        Entries from other runs -- a completed run's history -- are left
        untouched, which is what keeps the recovery proportional to the
        interrupted run (mirrors ``PullRequestState.forget_runs``).
        """
        doomed = set(run_ids) - {""}
        if not doomed:
            return 0
        entries = self.sources.get(source) or {}
        keys = [
            key for key, entry in entries.items()
            if str(entry.get("run_id") or "") in doomed
        ]
        for key in keys:
            del entries[key]
        return len(keys)

    def done_count(self, source: str) -> int:
        return sum(1 for entry in self.entries(source).values() if entry.get("done"))

    def record(self, source: str, key: str, *, updated: datetime | None, done: bool,
               run_id: str = "") -> None:
        self.sources.setdefault(source, {})[key] = {
            "updated": iso_precise(updated),
            "done": bool(done),
            "scraped_at": iso(utcnow()),
            # The run that wrote this entry: a resume skips the issues its own
            # interrupted run checkpointed (their events are in the partial
            # bundle), instead of re-fetching them (mirrors ``prs.json``).
            "run_id": str(run_id or ""),
        }

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(
            json.dumps(
                {
                    "_comment": (
                        "Scraper-side per-issue cursor: resolved issues are never"
                        " re-fetched unless their 'updated' moves. Local state,"
                        " never transferred."
                    ),
                    "schema_version": ISSUE_STATE_SCHEMA_VERSION,
                    "sources": self.sources,
                },
                indent=2,
                sort_keys=True,
            )
            + "\n"
        )


# --------------------------------------------------------------------------- #
# reduction
# --------------------------------------------------------------------------- #
class JiraSprintState:
    """Per-sprint membership cursor for the ``sprint_membership=api`` fallback.

    The **default** mode reads membership from each ticket's own Sprint field and
    never calls ``/sprint/{id}/issue`` (prd/04/66). This cache belongs to the
    opt-in board walk: it used to walk every sprint on every run, one request
    per sprint, even though a closed sprint's membership cannot change once its
    ``completeDate`` is final. The cache stores, per sprint id, the metadata
    that decides freshness (``state`` / ``start_date`` / ``complete_date``) and
    the issue keys the walk read. A later run re-reads membership only for an
    open sprint or one whose ``completeDate`` moved; everything else replays.
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.sources: dict[str, dict[str, dict]] = {}
        if self.path.exists():
            try:
                payload = json.loads(self.path.read_text())
            except (json.JSONDecodeError, OSError):
                payload = {}
            if payload.get("schema_version") in (None, SPRINT_STATE_SCHEMA_VERSION):
                self.sources = {
                    str(source): dict(entries or {})
                    for source, entries in (payload.get("sources") or {}).items()
                }

    def get(self, source: str, sprint_id: int) -> dict | None:
        return (self.sources.get(source) or {}).get(str(int(sprint_id)))

    def entries(self, source: str) -> dict[str, dict]:
        return dict(self.sources.get(source) or {})

    def record(self, source: str, sprint: dict, keys: list[str]) -> None:
        self.sources.setdefault(source, {})[str(int(sprint["id"]))] = {
            "state": str(sprint.get("state") or "").strip().lower(),
            "start_date": sprint.get("startDate"),
            "complete_date": sprint.get("completeDate"),
            "membership": sorted({str(key) for key in keys if key}),
            "scraped_at": iso(utcnow()),
        }

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(
            json.dumps(
                {
                    "_comment": (
                        "Scraper-side per-sprint membership cursor: a closed"
                        " sprint is re-read only when its completeDate moves."
                        " Local state, never transferred."
                    ),
                    "schema_version": SPRINT_STATE_SCHEMA_VERSION,
                    "sources": self.sources,
                },
                indent=2,
                sort_keys=True,
            )
            + "\n"
        )


def _sprint_membership_candidates(
    sprints: list[dict], cached: dict[str, dict], *,
    watermark: datetime | None, bootstrap: bool,
) -> list[dict]:
    """The sprints whose membership this run must actually read (prd/44 NFR-2).

    Rules, in order:
    * a sprint never seen before is read on the **bootstrap** run (the first
      run has nothing to replay); on a later run an old closed sprint outside
      the watermark window and the last K is not walked;
    * an active/future sprint is read (its membership is still moving);
    * a closed sprint is read when its ``completeDate`` moved;
    * otherwise it is replayed from the cache — the fix for the O(all sprints)
      walk that even an incremental run paid before this cursor.

    ``watermark`` is the issue cursor; ``watermark - SPRINT_WATERMARK_DAYS`` and
    the last ``SPRINT_CLOSED_KEEP`` closed sprints bound the walk from the
    sprint side too.
    """
    closed = sorted(
        (sprint for sprint in sprints
         if str(sprint.get("state") or "").lower() == "closed"),
        key=lambda sprint: str(sprint.get("startDate") or ""),
    )
    recent_closed = {str(int(sprint["id"])) for sprint in closed[-SPRINT_CLOSED_KEEP:]}
    cutoff = (
        (watermark - timedelta(days=SPRINT_WATERMARK_DAYS)).isoformat()
        if watermark is not None else None
    )
    out: list[dict] = []
    for sprint in sprints:
        sid = str(int(sprint["id"]))
        entry = cached.get(sid)
        state = str(sprint.get("state") or "").strip().lower()
        if bootstrap:
            out.append(sprint)
            continue
        if entry is None:
            if (state in ("active", "future") or sid in recent_closed
                    or cutoff is None
                    or str(sprint.get("startDate") or "") >= cutoff):
                out.append(sprint)
            continue
        if state in ("active", "future"):
            out.append(sprint)
            continue
        if sprint.get("completeDate") != entry.get("complete_date"):
            out.append(sprint)
    return out


# --------------------------------------------------------------------------- #
@dataclass
class JiraCollected:
    source: str
    as_of: datetime
    run_id: str
    projects: tuple[str, ...] = ()
    events: list[dict] = field(default_factory=list)
    relations: list[tuple[str, str, str]] = field(default_factory=list)
    objects: list[dict] = field(default_factory=list)
    stats: JiraStats = field(default_factory=JiraStats)
    requests: int = 0
    requests_by_kind: dict[str, int] = field(default_factory=dict)
    ticket_regex: str = ""
    ticket_projects: tuple[str, ...] = ()
    #: The explicit key set the walk was scoped to: ``MEGASPEED_TICKET_KEYS``
    #: verbatim (prd/18), or the epic set *resolved* to epics + children
    #: (prd/27). It rides in the manifest, so import and ``--verify`` scope the
    #: store exactly the way the scrape did.
    ticket_keys: tuple[str, ...] = ()
    #: The epic keys the operator asked for (prd/27); empty unless epic-scoped.
    epic_keys: tuple[str, ...] = ()
    #: prd/18: keys that were *requested* (``MEGASPEED_TICKET_KEYS``) and that the
    #: search never returned -- a typo, a deleted ticket, or a key the account
    #: cannot see. A bundle must not claim a scope it does not cover, so these ride
    #: in the report and in the manifest; ``ticket_keys`` deliberately keeps them,
    #: because they are what was asked for.
    keys_not_found: tuple[str, ...] = ()
    #: prd/66: keys the team AND removed from an explicit key/epic set before
    #: the walk. They were never requested, so they are not "not found" (a key
    #: typo inside a team-scoped set lands here too: without a request, nothing
    #: can tell it from an issue outside the team). Naming them separately is
    #: what says *why* the run is narrower than the file.
    keys_out_of_team: tuple[str, ...] = ()
    #: The team values the operator asked for (prd/66); empty unless team-scoped.
    #: ``ticket_keys`` above is the resolved set; this is request provenance.
    team_keys: tuple[str, ...] = ()
    #: The team ids the Cloud Teams field actually compared (resolved from names
    #: where needed); empty on DC, where the field compares names.
    team_ids: tuple[str, ...] = ()
    #: The team field the set was resolved through (id or name), for provenance.
    team_field: str = ""
    #: prd/04/66: ``ticket`` (membership from each ticket's Sprint field) or
    #: ``api`` (the per-sprint board walk). Recorded so a store's sprint
    #: membership is reproducible.
    sprint_membership: str = "ticket"
    #: prd/44 NFR-2: the sprint ids whose ``/sprint/{id}/issue`` membership this
    #: run actually read (``api`` mode only). The freshness decision is otherwise
    #: invisible -- a replayed sprint makes no request, so a wrong decision looks
    #: exactly like a cheap, clean run. Echoed in the run report so the choice can
    #: be asserted (and an operator can tell a replay from a walk).
    walked_sprint_ids: list[int] = field(default_factory=list)
    identity: IdentityTable | None = None
    watermark: datetime | None = None
    boards: dict[str, int] = field(default_factory=dict)
    sprint_count: int = 0
    fields: dict[str, str] = field(default_factory=dict)
    statuses: int = 0
    #: prd/29: the workflow status -> stage map this run projected with. Echoed
    #: in the manifest so a store's stage labels are reproducible.
    status_map: dict[str, str] = field(default_factory=dict)
    #: Issues that failed to fetch: ``[{key, error}]``. Counted, not fatal, and
    #: not recorded in the per-issue cursor, so a later run retries them (FR-2)
    #: -- within the watermark overlap window, exactly like the Bitbucket side.
    failures: list[dict] = field(default_factory=list)
    #: The run hit ``--limit``: issues it never read must not advance the cursor
    #: (FR-1). Mirrors the Bitbucket ``truncated`` per-repo flag.
    truncated: bool = False
    #: Crash-safety provenance (mirrors the Bitbucket scrape).
    resumed: bool = False
    carried_events: list[dict] = field(default_factory=list)
    carried_objects: list[dict] = field(default_factory=list)
    carried_relations: list[tuple[str, str, str]] = field(default_factory=list)

    def counts(self) -> dict:
        return self.stats.counts()


def jql_for(project: str, *, since: datetime | None = None, keys: tuple[str, ...] = ()) -> str:
    """The issue query: one project (or an explicit key set), Epics + Stories.

    ``since`` is the watermark overlap cursor; Jira's own ``yyyy/MM/dd HH:mm``
    form is used so the query is portable across DC versions. An explicit key
    set (prd/18) replaces the project clause entirely: on a shared project a
    prefix would match everyone's tickets. The key set an epic scope resolves to
    (prd/27) rides through here too, so the walk is the same either way.
    """
    if keys:
        scope = "key in (" + ",".join(keys) + ")"
    else:
        scope = f'project = "{project}"'
    types = "issuetype in (" + ", ".join(ISSUE_TYPES) + ")"
    clauses = [scope, types]
    if since is not None:
        clauses.append(f'updated >= "{since.strftime("%Y/%m/%d %H:%M")}"')
    return " AND ".join(clauses) + " ORDER BY updated ASC"


def jql_for_epics(epics: tuple[str, ...]) -> str:
    """The one extra search that resolves an epic set to its children (prd/27)."""
    return '"Epic Link" in (' + ",".join(epics) + ")"


#: A key-scoped JQL is a URL query string: 2,391 keys is ~30 KB and Cloud answers
#: ``414 Request-URI Too Large``. Walk it in batches; each is an ordinary
#: ``key in (...)`` query, and the scope itself remains one key set.
KEY_BATCH_SIZE = 100


def key_batches(keys: tuple[str, ...], size: int = KEY_BATCH_SIZE) -> list[tuple[str, ...]]:
    """Split a key set into walk-sized batches (never empty)."""
    keys = tuple(keys)
    if not keys:
        return []
    return [keys[index:index + size] for index in range(0, len(keys), size)]


def resolve_epic_keys(
    client: JiraClient,
    epics: tuple[str, ...],
    *,
    progress: ProgressReporter | None = None,
) -> tuple[str, ...]:
    """An epic set -> the epics themselves **plus** their child issues (prd/27).

    One search over the *keys* the scope is made of, so an epic-scoped run costs
    exactly one request more than an explicit key set -- the walk, the manifest
    and import then cannot tell the two apart. The epic keys come first (they
    are what the operator asked for) and a child is de-duplicated, so the result
    is a stable order regardless of the search's own ordering.
    """
    keys: list[str] = [str(key) for key in epics if str(key)]
    for row in client.search(jql_for_epics(tuple(keys)), fields="key"):
        key = str(row.get("key") or "")
        if key and key not in keys:
            keys.append(key)
    if progress is not None:
        progress.emit(f"[scrape] epics {', '.join(epics)} -> {len(keys)} key(s)")
    return tuple(keys)


def _projects_of(keys: tuple[str, ...]) -> tuple[str, ...]:
    """The project prefixes of a key set, in first-seen order (``DEL-1`` -> DEL)."""
    return tuple(dict.fromkeys(key.partition("-")[0] for key in keys if "-" in key))


#: The Atlassian Teams custom field. "Team" is **not** a standard Jira field: it
#: is installed by Atlassian Teams / Advanced Roadmaps (schema
#: ``com.atlassian.teams:rm-teams-custom-field-team``) and its id differs per
#: site, so the name is only the default lookup key.
TEAM_FIELD_NAME = "Team"


def base_scope(cfg) -> tuple[str, tuple[str, ...]]:
    """The non-team scope criteria: explicit keys, epics, or the project walk.

    Teams are **not** a tier in this precedence: they are an independent
    criterion and are AND-ed with whatever this returns (prd/66). So
    ``MEGASPEED_JIRA_TEAMS`` with ``MEGASPEED_JIRA_EPICS`` means "these epics,
    within these teams", and with ``MEGASPEED_JIRA_PROJECTS`` it means "these
    projects, within these teams" -- never "teams instead of".
    """
    if cfg.ticket_keys:
        return "keys", tuple(cfg.ticket_keys)
    if cfg.jira_epics:
        return "epics", tuple(cfg.jira_epics)
    return "projects", ()


def _jql_string(value: str) -> str:
    """A JQL string literal (Jira escapes ``"`` and ``\\`` with a backslash)."""
    return '"' + str(value).replace("\\", "\\\\").replace('"', '\\"') + '"'


def team_field_ref(field: str, fields: dict[str, str]) -> tuple[str, str]:
    """The team field's (id, JQL reference), discovered or pinned (prd/66).

    ``field`` may be a name (``Team``), an id (``customfield_10111``) or a JQL
    reference (``cf[10111]``). Empty means discover the field named "Team". A
    field that cannot be found is an operator error, not a silent fallback to
    "the whole project": the message names the inspector that prints the site's
    fields and one ticket's values.

    The id is preferred in JQL (``cf[10111]``) because a site may carry two
    fields with the same display name; a pinned *name* keeps the name form so it
    still works when the id is unknown.
    """
    pinned = (field or "").strip()
    if not pinned:
        pinned = TEAM_FIELD_NAME
    lowered = {str(name).strip().lower(): str(value) for name, value in fields.items()}
    if pinned.lower() in lowered:
        field_id = lowered[pinned.lower()]
        return field_id, _field_ref(field_id)
    if pinned.lower().startswith("cf["):
        inner = pinned[3:-1].strip()
        return f"customfield_{inner}", pinned
    if pinned.lower().startswith("customfield_"):
        return pinned, _field_ref(pinned)
    if pinned.isdigit():
        return f"customfield_{pinned}", f"cf[{pinned}]"
    # A pinned *name* that discovery did not report: keep the name form, so a
    # site whose /field endpoint hides the field can still be queried.
    return pinned, _jql_string(pinned)


def _field_ref(field_id: str) -> str:
    """``customfield_10111`` -> ``cf[10111]``; anything else keeps its form."""
    prefix = "customfield_"
    if field_id.startswith(prefix) and field_id[len(prefix):].isdigit():
        return f"cf[{field_id[len(prefix):]}]"
    return _jql_string(field_id)


def field_ids(
    entries: tuple[str, ...] | list[str],
    site_fields: dict[str, str],
    *,
    default: tuple[str, ...] = (),
) -> tuple[str, ...]:
    """A configured field list, resolved to this site's ids (prd/86).

    Each entry may be an id (``customfield_17803``, ``duedate``) or a display
    name (``Target end``), resolved through the site's field list -- the same way
    "Epic Link" and "Story Points" are found. Order is the operator's precedence
    and is preserved: the reducer takes the first field that has a valid value.
    An entry discovery does not report is kept verbatim (a site may hide the
    field from ``/field``).
    """
    lowered = {str(name).strip().lower(): str(value) for name, value in site_fields.items()}
    resolved: list[str] = []
    for entry in entries:
        pinned = str(entry or "").strip()
        if not pinned:
            continue
        field_id = lowered.get(pinned.lower(), pinned)
        if field_id not in resolved:
            resolved.append(field_id)
    return tuple(resolved) or tuple(default)


def issue_field_projection(*custom_fields: str) -> str:
    """The ``fields=`` list for one issue: the reducer's needs + custom ids.

    prd/86/87: ``duedate`` and ``issuelinks`` ride in ``ISSUE_FIELDS`` by name;
    the installation-specific field ids (Epic Link, Sprint, Story Points and a
    custom target end) are appended once resolved. Asking for a named projection
    instead of every navigable field keeps the contract visible -- and a field
    the reducer reads can never be missing on one site and present on another.
    """
    return ",".join(dict.fromkeys(f for f in (*ISSUE_FIELDS, *custom_fields) if f))


#: The two spellings of the Atlassian Teams custom field. On Cloud, JQL compares
#: the field by **team id**, and the field reference is ``"<name>[Team]"`` (not
#: ``cf[...]``); a select field called "Team" is an ordinary custom field.
CLOUD_TEAM_SCHEMAS = frozenset({
    "com.atlassian.teams:rm-teams-custom-field-team",
    "com.atlassian.jira.plugin.system.customfieldtypes:atlassian-team",
})
#: A Team id: a UUID, sometimes with a shared-team suffix (``...-1259``).
_TEAM_ID = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}(?:-\d+)?$"
)


def team_field_info(field: str, fields: dict[str, str],
                    entries: list[dict] | tuple[dict, ...] = (), *,
                    cloud: bool = False) -> dict:
    """Everything needed to query the team field: id, name, schema, JQL ref.

    The *Cloud* Teams field is not queried as ``cf[17800]``: Jira's documented
    form is ``"Team[Team]"`` and it compares **team ids**. The schema decides,
    so a plain select field that happens to be called "Team" keeps the ordinary
    ``cf[...]`` path.
    """
    field_id, dc_ref = team_field_ref(field, fields)
    name = next((str(n) for n, i in fields.items() if i == field_id), "")
    name = name or (field or "").strip() or TEAM_FIELD_NAME
    schema = ""
    for entry in entries:
        if str(entry.get("id") or "") == field_id:
            schema = str((entry.get("schema") or {}).get("custom") or "")
            break
    cloud_team = bool(cloud and schema in CLOUD_TEAM_SCHEMAS)
    ref = _jql_string(f"{name}[Team]") if cloud_team else dc_ref
    return {
        "id": field_id,
        "name": name,
        "schema": schema,
        "cloud_team": cloud_team,
        "ref": ref,
    }


def _team_literal(value: str) -> str:
    """A JQL team value: an id is bare (as Jira writes it), a name is quoted."""
    text = str(value).strip()
    return text if re.fullmatch(r"[A-Za-z0-9_-]+", text) else _jql_string(text)


def jql_for_teams(ref: str, teams: tuple[str, ...],
                  *, projects: tuple[str, ...] = (),
                  cloud_team: bool = False) -> str:
    """The one extra search that resolves a team set to its issues (prd/66).

    Restricted to the issue types this pipeline imports, so a Bug that carries
    the team does not widen the key set with a key the walk will skip. When an
    explicit project list is also configured, it is AND-ed here (one request),
    which is the same criterion the project walk would apply -- teams are a
    filter, not a replacement. ``cloud_team`` writes the documented
    ``"Team[Team]" IN (<ids>)`` form instead of ``cf[...]``.
    """
    clauses = ["issuetype in (" + ", ".join(ISSUE_TYPES) + ")"]
    if projects:
        clauses.append("project in (" + ",".join(_jql_string(p) for p in projects) + ")")
    values = ",".join(
        _team_literal(team) if cloud_team else _jql_string(team)
        for team in teams
    )
    clauses.append(f"{ref} in ({values})")
    return " AND ".join(clauses)


def _looks_like_team_id(value: str) -> bool:
    return bool(_TEAM_ID.fullmatch(str(value).strip()))


def _team_id_from_suggestions(client: JiraClient, field_name: str, name: str) -> str:
    """Resolve a team display name to its id through JQL autocomplete (Cloud).

    Jira's own JQL editor does exactly this: a typed team name is replaced by
    the team id. The endpoint returns ``{value, displayName}`` rows; ``value``
    is the id (sometimes quoted).
    """
    try:
        results = client.field_suggestions(field_name, name)
    except Exception:  # a site without the endpoint: let JQL try the name
        return ""
    exact = [
        row for row in results
        if str(row.get("displayName") or "").strip().casefold()
        == str(name).strip().casefold()
    ]
    pick = exact or (results if len(results) == 1 else [])
    if not pick:
        return ""
    return str(pick[0].get("value") or "").strip().strip('"')


def resolve_team_ids(client: JiraClient, field_name: str,
                     teams: tuple[str, ...], *,
                     progress: ProgressReporter | None = None) -> tuple[str, ...]:
    """Team names/ids -> the team ids the Cloud Teams field compares (prd/66).

    A value that already looks like a team id is kept; a display name goes
    through JQL autocomplete. Unresolved names are passed through once, so a
    site that does accept names still works; the search error names the
    inspector when it does not.
    """
    ids: list[str] = []
    for team in teams:
        value = team if _looks_like_team_id(team) else (
            _team_id_from_suggestions(client, field_name, team) or team
        )
        if value not in ids:
            ids.append(value)
    if progress is not None and ids != list(teams):
        progress.emit(f"[scrape] teams {', '.join(teams)} -> ids {', '.join(ids)}")
    return tuple(ids)


def resolve_team_keys(
    client: JiraClient,
    teams: tuple[str, ...],
    ref: str,
    *,
    projects: tuple[str, ...] = (),
    cloud_team: bool = False,
    progress: ProgressReporter | None = None,
) -> tuple[str, ...]:
    """A team set -> the exact issue keys that carry one of those values.

    One search, like the epic resolver; the result is de-duplicated and kept in
    the search's own order. ``projects`` (when configured) is AND-ed in the JQL,
    so a team that spans projects only reads the configured ones. An empty
    result is an operator error: a typo in the field name, a renamed team, or a
    team with no work in those projects must not become a green, empty scrape.
    """
    jql = jql_for_teams(ref, teams, projects=projects, cloud_team=cloud_team)
    where = f" in {', '.join(projects)}" if projects else ""
    if progress is not None:
        progress.emit(
            f"[scrape] resolving team keys: {ref} in ({len(teams)} value(s)){where}…"
        )
    keys: list[str] = []
    try:
        rows = client.search(jql, fields="key")
        for row in rows:
            key = str(row.get("key") or "")
            if key and key not in keys:
                keys.append(key)
                if progress is not None and len(keys) % 500 == 0:
                    progress.emit(f"[scrape] team keys: {len(keys):,} so far…")
    except Exception as exc:
        raise SystemExit(
            f"team query failed: {jql}\n  {exc}\n"
            "The Cloud Teams field compares a team **id**, not a name;"
            " `python3 -m ingest.jira_fields --issue KEY` prints the id."
        ) from exc
    if not keys:
        raise SystemExit(
            f"no issue matches team(s) {', '.join(teams)} via {ref}{where}: check the"
            " field name and the exact values with `python3 -m ingest.jira_fields --list`"
            " (fields) and `--issue KEY` (one ticket's values), then set"
            " MEGASPEED_JIRA_TEAM_FIELD / MEGASPEED_JIRA_TEAMS"
        )
    if progress is not None:
        progress.emit(f"[scrape] teams {', '.join(teams)}{where} -> {len(keys)} key(s)")
    return tuple(keys)


def intersect_team_keys(
    base: tuple[str, ...],
    team_keys: tuple[str, ...],
    *,
    teams: tuple[str, ...],
    criterion: str,
) -> tuple[str, ...]:
    """The AND of a base key set and the team set, in the base's order (prd/66).

    An empty intersection is an operator error: none of the selected keys
    carries the selected team(s), which is a scope mistake, not a legitimate
    empty result (an empty ingest is not a green run).
    """
    allowed = set(team_keys)
    keys = tuple(key for key in base if key in allowed)
    if not keys:
        raise SystemExit(
            f"no issue carries team(s) {', '.join(teams)} in the selected"
            f" {criterion} set: {len(base)} key(s) were considered and none"
            " matched. Teams are an AND filter, so check both criteria"
            " (`python3 -m ingest.jira_fields --issue KEY` shows a ticket's team)."
        )
    return keys


def _client_for(
    cfg: Config, transport, source: str, client: JiraClient | None = None
) -> JiraClient:
    """The Jira client for this source, shared by the full walk and the sprint read.

    ``client`` is the shape adapter the caller already built (the Cloud one under
    ``--jira-cloud``); otherwise a DC client is built over ``transport``. A
    fixture source never sleeps between requests and Tempo follows the config
    (prd/30), so ``--jira --sprints-only`` talks to the surface exactly like a
    full scrape would (prd/24, prd/72).
    """
    if client is not None:
        return client
    return JiraClient(
        transport,
        page_limit=cfg.jira_page_limit,
        min_interval=(
            0.0 if source.startswith(("fixture", "jira-fixture")) else cfg.jira_min_interval
        ),
        # prd/30: a caller that builds the client from config (the dev shortcut
        # in ``ingest.live``) still reads Tempo when it is configured.
        tempo=cfg.jira_tempo,
    )


def collect(
    cfg: Config,
    transport,
    source: str,
    limit: int | None = None,
    *,
    client: JiraClient | None = None,
    identity: IdentityTable | None = None,
    state: ScrapeState | None = None,
    issue_state: JiraIssueState | None = None,
    sprint_state: JiraSprintState | None = None,
    full: bool = False,
    progress: ProgressReporter | None = None,
    projects: tuple[str, ...] | None = None,
    overlap_hours: int = 72,
    resume_run_id: str | None = None,
    carry_events: list[dict] | None = None,
    carry_objects: list[dict] | None = None,
    carry_relations: list[tuple[str, str, str]] | None = None,
    checkpoint=None,
    checkpoint_every: int = 0,
) -> JiraCollected:
    """Read the source and reduce it in memory. Nothing is written here.

    ``client`` lets the caller supply a differently-shaped client -- the Cloud
    one (:class:`ingest.jira_cloud.CloudJiraClient`) -- so this walk, the
    reduction and the object/event model are shared verbatim between DC and
    Cloud (prd/24). Without it a DC client is built over ``transport``.

    Crash safety mirrors :func:`ingest.scrape.collect`:

    * ``checkpoint(collected, project)`` is called every ``checkpoint_every``
      kept issues and at every project boundary, so the caller can persist a
      partial bundle + both cursors without waiting for the end of the run. The
      reduction therefore happens **as each issue arrives**, not in a final pass
      -- a cursor without the events it covers would skip those issues forever.
    * ``resume_run_id`` / ``carry_events`` / ``carry_objects`` resume an
      interrupted run: issues its own run already checkpointed are skipped (the
      carried bundle holds their events), and the rows are carried into this
      run's bundle.

    A per-issue fetch failure (a 404 on a moved/deleted issue, a permission
    error, a 5xx that outlived the transport retries) is **skipped and
    counted** in ``failures`` -- one bad issue never aborts the run, and it is
    not recorded in the per-issue cursor, so a later run retries it (within the
    watermark overlap window, the same bound the Bitbucket walk has).
    """
    as_of = utcnow()
    run_id = f"{source}-{as_of.strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:6]}"
    ident = identity or IdentityTable(cfg.identity_path)
    client = _client_for(cfg, transport, source, client)
    # -- scope: keys/epics/projects, then teams AND-ed in (prd/18, 27, 66) --
    # A key or epic set is resolved here, once, to an explicit key set. Teams
    # are an independent criterion: when configured they are AND-ed with that
    # set (or with the project criterion), never used instead of it.
    kind, selected = base_scope(cfg)
    epic_keys = selected if kind == "epics" else ()
    team_values = tuple(cfg.jira_teams)
    team_field = ""
    team_ids: tuple[str, ...] = ()
    scope_keys = selected if kind == "keys" else ()
    #: Keys the team AND removed before the walk; never requested, so never
    #: "not found" (see the tail of this function).
    out_of_team: tuple[str, ...] = ()
    entries = list(client.fields() or [])
    fields = {
        str(entry.get("name") or ""): str(entry.get("id") or "")
        for entry in entries
        if entry.get("name") and entry.get("id")
    }
    if epic_keys:
        scope_keys = resolve_epic_keys(client, epic_keys, progress=progress)
    if team_values:
        info = team_field_info(
            cfg.jira_team_field, fields, entries,
            cloud=str(getattr(client, "api", "")).startswith("/rest/api/3"),
        )
        team_field = info["id"]
        # Project is the criterion only when no key/epic set is selected; a CLI
        # --project override is the project criterion too.
        project_criterion = (
            tuple(projects or cfg.jira_projects) if kind == "projects" else ()
        )
        # The Cloud Teams field compares team ids; names go through JQL
        # autocomplete exactly as the JQL editor does. DC fields keep names.
        query_values = (
            resolve_team_ids(client, info["name"], team_values, progress=progress)
            if info["cloud_team"] else team_values
        )
        if info["cloud_team"]:
            team_ids = query_values
        team_keys = resolve_team_keys(
            client, query_values, info["ref"],
            projects=project_criterion, cloud_team=info["cloud_team"],
            progress=progress,
        )
        if scope_keys:
            before = len(scope_keys)
            base_keys = scope_keys
            scope_keys = intersect_team_keys(
                scope_keys, team_keys, teams=team_values,
                criterion="ticket-key" if kind == "keys" else "epic",
            )
            # The keys the AND removed were never requested from the source, so
            # they are not "not found": they are out of the team. Reported
            # separately instead of as a missing ticket.
            kept = set(scope_keys)
            out_of_team = tuple(key for key in base_keys if key not in kept)
            if progress is not None:
                progress.emit(
                    f"[scrape] teams AND {kind}: {before} -> {len(scope_keys)} key(s)"
                )
        else:
            scope_keys = team_keys
    key_filter = KeyFilter.build(
        cfg.ticket_regex, cfg.key_shape, cfg.ticket_projects, scope_keys
    )
    # The epics/teams name the projects to read sprints from, so a scoped run
    # does not need (or inherit) an unrelated project list.
    project_list = tuple(
        projects
        or (_projects_of(epic_keys) if epic_keys else ())
        or (_projects_of(scope_keys) if team_values else ())
        or cfg.jira_projects
        or cfg.ticket_projects
    )
    out = JiraCollected(
        source=source,
        as_of=as_of,
        run_id=run_id,
        projects=project_list,
        ticket_regex=cfg.ticket_regex,
        ticket_projects=cfg.ticket_projects,
        ticket_keys=scope_keys,
        epic_keys=epic_keys,
        team_keys=team_values,
        team_ids=team_ids,
        team_field=team_field,
        sprint_membership=cfg.jira_sprint_membership,
        identity=ident,
        resumed=bool(carry_events or carry_objects),
        carried_events=list(carry_events or []),
        carried_objects=list(carry_objects or []),
        carried_relations=list(carry_relations or []),
    )
    stats = out.stats

    # -- metadata: field ids + status categories (2 requests) -------------
    epic_link = cfg.jira_epic_link_field or fields.get(FIELD_EPIC_LINK, "")
    sprint_field = cfg.jira_sprint_field or fields.get(FIELD_SPRINT, "")
    points_field = cfg.jira_story_points_field or fields.get(FIELD_STORY_POINTS, "")
    # prd/86: the target window's field lists -- ``customfield_17803,duedate``
    # for the end and ``customfield_17802`` for the start on the probed site,
    # first non-empty wins each. The projection requests *every* candidate.
    target_end_fields = field_ids(
        cfg.jira_target_end_fields, fields, default=(DEFAULT_TARGET_END_FIELD,)
    )
    target_start_fields = field_ids(cfg.jira_target_start_fields, fields)
    issue_fields = issue_field_projection(
        epic_link, sprint_field, points_field, *target_end_fields, *target_start_fields
    )
    categories = client.status_categories()
    out.fields = {
        name: field_id
        for name, field_id in (
            ("epic_link", epic_link),
            ("sprint", sprint_field),
            ("story_points", points_field),
            ("team", team_field),
            # Only fields the operator configured are echoed: the default
            # ``duedate`` is a Jira system field, and the manifest lists the
            # custom ids the run actually read.
            ("target_end", ",".join(target_end_fields)
             if cfg.jira_target_end_fields != (DEFAULT_TARGET_END_FIELD,) else ""),
            ("target_start", ",".join(target_start_fields)),
        )
        if field_id
    }
    out.statuses = len(categories)
    out.status_map = dict(sorted(cfg.jira_status_map.items()))

    # -- sprints + membership (agile API) --------------------------------
    # prd/44 NFR-2: a closed sprint's membership cannot change once its
    # completeDate is final, so this cursor is what keeps an incremental run
    # from paying one membership request per sprint, forever.
    sprints: list[tuple[str, dict]] = []
    membership_api = cfg.jira_sprint_membership == "api"
    memberships: dict[str, set[int]] | None = {} if membership_api else None
    sprints_previous = None if full else (state.watermark(source) if state else None)
    sprints_cached = {} if sprint_state is None else sprint_state.entries(source)
    sprints_bootstrap = bool(full or not sprints_cached)
    for project in project_list:
        board = cfg.jira_board or client.scrum_board(project)
        if board is None:
            continue
        out.boards[project] = board
        board_sprints = list(client.sprints(board))
        for sprint in board_sprints:
            sprints.append((project, sprint))
        if not membership_api:
            continue
        walk = {
            int(sprint["id"]) for sprint in _sprint_membership_candidates(
                board_sprints, sprints_cached,
                watermark=sprints_previous, bootstrap=sprints_bootstrap,
            )
        }
        if progress is not None:
            progress.emit(
                f"[scrape] {project}: board {board} · {len(board_sprints)} sprint(s)"
                f" · walking {len(walk)} membership list(s)…"
            )
        for index, sprint in enumerate(board_sprints, 1):
            sid = int(sprint["id"])
            cached_entry = sprints_cached.get(str(sid)) or {}
            if sprint_state is not None and sid not in walk:
                keys = list(cached_entry.get("membership") or [])
            else:
                keys = list(client.sprint_issue_keys(sid))
                out.walked_sprint_ids.append(sid)
                if sprint_state is not None:
                    sprint_state.record(source, sprint, keys)
            for key in keys:
                memberships.setdefault(key, set()).add(sid)
            if progress is not None and (
                index % 25 == 0 or index == len(board_sprints)
            ):
                progress.emit(
                    f"[scrape] sprint membership {index}/{len(board_sprints)}"
                    f" · {len(memberships)} issue(s)"
                )
    out.sprint_count = len(sprints)
    if progress is not None:
        if membership_api:
            progress.emit(
                f"[scrape] sprint membership done: {len(sprints)} sprint(s)"
                f" · {len(memberships)} issue(s)"
            )
        else:
            progress.emit(
                "[scrape] sprint membership: derived from each ticket's Sprint"
                " field (no per-sprint walk)"
            )

    reducer = JiraReducer(
        cfg,
        ident,
        as_of,
        epic_link_field=epic_link,
        sprint_field=sprint_field,
        story_points_field=points_field,
        # prd/86: the target-window field lists (first non-empty wins, each end
        # independent). prd/87: the per-type, per-direction link class map.
        target_end_fields=target_end_fields,
        target_start_fields=target_start_fields,
        link_classes=cfg.jira_link_classes,
        status_categories=categories,
        # prd/29: the operator's workflow map, echoed in the manifest so the
        # store's projection is reproducible.
        stage_map=cfg.jira_status_map,
    )
    for project, sprint in sprints:
        reducer.reduce_sprint(sprint, project, stats)
    # Register the sprint ids/starts before the walk; each issue registers
    # itself as it is fetched (the reduction is incremental, see below).
    reducer.prime([], sprints)

    # -- issues ----------------------------------------------------------
    previous = sprints_previous
    cutoff = previous - timedelta(hours=overlap_hours) if previous else None
    prior = {} if full else (issue_state.entries(source) if issue_state else {})
    # An explicit key set -- from MEGASPEED_TICKET_KEYS (prd/18) or resolved from
    # an epic set (prd/27) -- is one query across projects: `key in (...)` replaces
    # the project clause, so only the first project is walked.
    key_scoped = bool(scope_keys)
    seen: set[str] = set()
    stop = False
    truncated = False
    pending = 0  # kept issues since the last checkpoint

    def _refresh() -> None:
        """Fill the row views from the in-flight accumulator.

        ``stats`` is the accumulator during the walk (``out.events`` is only
        filled by a refresh), so a mid-run checkpoint must ask for one first --
        otherwise it would write an empty (or stale) bundle.
        """
        fresh_events = list(stats.events)
        out.events = _merge_events(out.carried_events, fresh_events)
        out.objects = _merge_objects(
            out.carried_objects, [*stats.objects, *_people_objects(stats, reducer)]
        )
        out.relations = _finalize_relations(
            out.events,
            out.objects,
            _merge_relations(out.carried_relations, fresh_events, list(stats.relations)),
        )
        out.watermark = stats.watermark

    def _checkpoint(project: str | None) -> None:
        _refresh()
        checkpoint(out, project)

    if progress is not None:
        scope_label = (
            f"{len(scope_keys):,} key(s)" if key_scoped
            else f"project(s) {', '.join(project_list)}"
        )
        member_label = (
            f"{len(memberships):,} sprint member(s)"
            if memberships is not None
            else "membership from each ticket's Sprint field"
        )
        progress.emit(
            f"[scrape] issues: walking {scope_label} · {member_label}…"
        )

    for index, project in enumerate(project_list):
        if stop or (key_scoped and index > 0):
            break
        batches = key_batches(scope_keys) if key_scoped else ((),)
        for batch_no, batch in enumerate(batches, 1):
            if stop:
                break
            jql = jql_for(
                project,
                since=cutoff,
                keys=batch if key_scoped else (),
            )
            rows = client.search(jql)
            while True:
                try:
                    row = next(rows)
                except StopIteration:
                    break
                except JiraPageError as exc:
                    # The page walk stopped before the server's own total (an
                    # empty page it said would have rows). That is an
                    # interruption, not an end: treat it exactly like --limit --
                    # keep the rows read, mark the run truncated so the cursor
                    # does NOT advance past the unread tail, and say so -- rather
                    # than signing off a bundle that holds a prefix of the scope.
                    truncated = True
                    out.truncated = True
                    stats.pages_failed += 1
                    out.failures.append({"key": "", "error": str(exc)})
                    if progress is not None:
                        progress.emit(f"[scrape] truncated read: {exc}")
                    stop = True
                    break
                key = str(row.get("key") or "")
                if not key or key in seen:
                    continue
                # FR-1: the cap is a *stop*, not a skip. A row beyond the limit was
                # never read, so it must not advance the cursor (mirrors the
                # Bitbucket walk, scrape.py ``if limit ... truncated = True``): the
                # search is ordered by ``updated ASC``, so everything unread is at
                # or after the last read row and the next run asks for it again.
                if limit is not None and stats.issues_kept >= limit:
                    truncated = True
                    out.truncated = True
                    stop = True
                    break
                seen.add(key)
                stats.issues_seen += 1
                updated = _updated(row)
                if updated is not None:
                    stats.watermark = (
                        updated if stats.watermark is None else max(stats.watermark, updated)
                    )
                if not key_filter.accepts(key):
                    stats.issues_skipped += 1
                    continue
                reason = _unchanged(key, updated, prior, cutoff, resume_run_id)
                if reason is not None:
                    stats.issues_skipped += 1
                    if reason == "resumed":
                        stats.issues_skipped_resumed += 1
                    continue
                # FR-2: a per-issue fetch failure (a 404 on a moved/deleted issue, a
                # permission error, a 5xx that outlived the transport retries) skips
                # *this* issue: one bad issue must never abort a two-hour walk.
                # Nothing is recorded for it, so the next run retries it (within the
                # watermark overlap, like a failed PR on the Bitbucket side).
                try:
                    issue = client.issue(key, fields=issue_fields)
                    history_complete = _complete_changelog(client, issue, stats)
                    _complete_worklogs(client, issue)
                except JiraError as exc:
                    stats.issues_failed += 1
                    out.failures.append({"key": key, "error": str(exc)})
                    if progress is not None:
                        progress.emit(f"[scrape] skipped {key}: {exc}")
                    continue
                # Reduce now, not in a final pass: a checkpoint has to carry this
                # issue's events with its cursor (see the docstring).
                #
                # FR-2 applies to the *reduction* too, not only to the fetch. One
                # value the closed taxonomy refuses (a negative Story Points edit,
                # a malformed link) used to raise straight out of the walk and
                # abort a two-hour run with nothing written -- and because the
                # issue was never recorded, every retry died on the same issue.
                # The issue is rolled back and counted like a failed fetch: it
                # keeps no events and no cursor entry, so the next run retries it.
                snapshot = _reduction_snapshot(stats)
                try:
                    reducer.prime([issue], [])
                    reducer.reduce_issue(
                        issue,
                        project=_project_of(issue, project_list),
                        memberships=memberships,
                        stats=stats,
                    )
                except Exception as exc:  # noqa: BLE001 - never abort the walk
                    _reduction_restore(stats, snapshot)
                    stats.issues_failed += 1
                    out.failures.append({"key": key, "error": f"reduction: {exc}"})
                    if progress is not None:
                        progress.emit(f"[scrape] skipped {key}: reduction failed: {exc}")
                    continue
                # Only now is the issue *kept*: a failed reduction rolled back
                # above, and an issue counts once -- either kept or failed.
                stats.issues_kept += 1
                if issue_state is not None:
                    resolved = bool((issue.get("fields") or {}).get("resolution"))
                    issue_state.record(
                        source,
                        key,
                        updated=_updated({"fields": issue.get("fields")}) or updated,
                        # A truncated history is not settled: the issue is
                        # re-read next run instead of being skipped forever with
                        # changes this run never saw.
                        done=resolved and history_complete,
                        run_id=run_id,
                    )
                if progress is not None:
                    progress.tick(
                        unit="issue",
                        prs_seen=stats.issues_seen,
                        prs_kept=stats.issues_kept,
                        prs_skipped=stats.issues_skipped,
                        requests=client.requests,
                        events=len(stats.events),
                    )
                    # The interval tick may be silent on a slow request; a count every
                    # 200 kept issues is the heartbeat a two-hour walk needs.
                    if stats.issues_kept % 200 == 0:
                        progress.emit(
                            f"[scrape] {stats.issues_kept:,} issue(s) kept"
                            f" · {client.requests:,} req"
                            f" · {len(stats.events):,} events"
                        )
                if checkpoint is not None and checkpoint_every > 0:
                    pending += 1
                    if pending >= checkpoint_every:
                        pending = 0
                        _checkpoint(project)
            if progress is not None and key_scoped and len(batches) > 1:
                progress.emit(
                    f"[scrape] key batch {batch_no}/{len(batches)}"
                    f" · {stats.issues_seen:,} seen · {stats.issues_kept:,} kept"
                )
        if stop:
            break
        # A project boundary is a free checkpoint: nothing is half-read.
        if checkpoint is not None and checkpoint_every > 0:
            pending = 0
            _checkpoint(None)

    out.keys_out_of_team = out_of_team
    if kind == "keys":
        # Only an explicit key set is a *request* per key. An epic or team scope
        # resolves to a set the source itself named, so a key the walk did not see
        # there is not a missing request. A key the team AND removed was never
        # requested at all: it exists (the operator named it), it is just out of
        # the selected teams, and saying "not found" would name the wrong cause.
        requested = tuple(key for key in cfg.ticket_keys if key not in set(out_of_team))
        out.keys_not_found = tuple(key for key in requested if key not in seen)
    _refresh()
    out.truncated = truncated or out.truncated
    out.requests = client.requests
    out.requests_by_kind = dict(sorted(client.requests_by_kind.items()))
    return out


def _reduction_snapshot(stats: JiraStats) -> dict:
    """What one issue's reduction can change, so a failure can be undone.

    The reducer appends rows and bumps counters as it goes; a value the taxonomy
    refuses halfway through would otherwise leave half an issue in the bundle
    *and* in the manifest's counts. Rolling back is what makes "skip this issue,
    keep the walk" honest: the issue is then exactly as unread as one whose fetch
    failed, and the next run re-reads it whole.
    """
    return {
        "events": len(stats.events),
        "objects": len(stats.objects),
        "relations": len(stats.relations),
        "activities": dict(stats.activities),
        "people": set(stats.people),
        "log_delays": dict(stats.log_delays),
        "worklogs_dropped": dict(stats.worklogs_dropped),
        "counters": {
            name: value
            for name, value in vars(stats).items()
            if isinstance(value, int) and not isinstance(value, bool)
        },
    }


def _reduction_restore(stats: JiraStats, snapshot: dict) -> None:
    del stats.events[snapshot["events"]:]
    del stats.objects[snapshot["objects"]:]
    del stats.relations[snapshot["relations"]:]
    stats.activities = snapshot["activities"]
    stats.people = snapshot["people"]
    stats.log_delays = snapshot["log_delays"]
    stats.worklogs_dropped = snapshot["worklogs_dropped"]
    for name, value in snapshot["counters"].items():
        setattr(stats, name, value)


def _people_objects(stats: JiraStats, reducer: JiraReducer) -> list[dict]:
    """PERSON rows for every actor seen so far (idempotent; derived, not stored)."""
    return [
        _object(
            "PERSON",
            f"PERSON:{pseudonym}",
            actor=pseudonym,
            attributes={"actor_kind": reducer.actor_kind(pseudonym)},
        )
        for pseudonym in sorted(stats.people)
    ]


def _merge_relations(
    carried: list[tuple[str, str, str]],
    fresh_events: list[dict],
    fresh: list[tuple[str, str, str]],
) -> list[tuple[str, str, str]]:
    """Carried relations minus the events this run re-reduced, then this run's."""
    replaced = {str(event["event_key"]) for event in fresh_events}
    return [row for row in carried if row[0] not in replaced] + list(fresh)


def _finalize_relations(
    events: list[dict],
    objects: list[dict],
    relations: list[tuple[str, str, str]],
) -> list[tuple[str, str, str]]:
    """Drop relations to objects this bundle does not emit; (re)add epic links.

    A dangling relation is a contract violation (``store.verify``), not a
    tolerable edge, so the filter is the last word. The epic link is derived from
    the STORY object's ``epic_key`` instead of the reducer's ``known`` set: that
    makes it independent of fetch order and idempotent across a checkpoint/
    resume, where the carried STORY object is the only record left.
    """
    emitted = {str(obj.get("object_id")) for obj in objects}
    present = {str(event.get("event_key")) for event in events}
    kept = [row for row in relations if row[2] in emitted and row[0] in present]
    have = {(row[0], row[2]) for row in kept}
    for obj in objects:
        if obj.get("object_type") != "STORY":
            continue
        epic_key = (obj.get("attributes") or {}).get("epic_key")
        if not epic_key:
            continue
        epic_id = f"EPIC:{epic_key}"
        if epic_id not in emitted:
            continue
        story_key = str(obj.get("object_id") or "").partition(":")[2]
        if not story_key:
            continue
        event_key = f"{story_key}:created"
        if event_key not in present or (event_key, epic_id) in have:
            continue
        kept.append((event_key, "EPIC", epic_id))
        have.add((event_key, epic_id))
    return kept


def _cursor(a: datetime | None, b: datetime | None) -> datetime | None:
    """The *earlier* of two optional cursors (``None`` is "no constraint")."""
    if a is None:
        return b
    if b is None:
        return a
    return min(a, b)


def _updated(row: dict) -> datetime | None:
    value = (row.get("fields") or {}).get("updated") or row.get("updated")
    return to_naive_utc(value) if value else None


def _project_of(issue: dict, projects: tuple[str, ...]) -> str:
    """The issue's project key, from its key (``DEL-100`` -> ``DEL``)."""
    prefix = str(issue.get("key") or "").partition("-")[0]
    return prefix if prefix else (projects[0] if projects else "")


def _unchanged(
    key: str,
    updated: datetime | None,
    prior: dict[str, dict],
    cutoff: datetime | None,
    resume_run_id: str | None = None,
) -> str | None:
    """Why this issue needs no fetch (``"resumed"`` / ``"watermark"``), or ``None``.

    Strictly-below-the-cutoff only: an issue *at* the cursor is ambiguous (ties
    are common) and is re-read, which is harmless because import is idempotent
    while dropping it could lose an event. An unrecorded issue is never skipped
    (FR-1: its whole history is missing).

    ``"resumed"`` -- this issue was already read and checkpointed by the run we
    are resuming (its entry carries that run's ``run_id`` and the same
    ``updated``). Its events are in the carried bundle, so paying for it again
    would only re-do work the crash already paid for. This check comes *before*
    the cutoff, because a checkpointed issue can sit at or above it.

    ``"watermark"`` -- recorded and below the cutoff: nothing new in it.
    """
    entry = prior.get(key)
    if not entry:
        return None
    if resume_run_id and entry.get("run_id") == resume_run_id:
        if updated is not None and entry.get("updated") == iso_precise(updated):
            return "resumed"
    if cutoff is None or updated is None:
        return None
    if updated >= cutoff:
        return None
    recorded = entry.get("updated")
    return "watermark" if recorded and updated <= to_naive_utc(recorded) else None


def _complete_changelog(client: JiraClient, issue: dict, stats: JiraStats) -> bool:
    """Page the rest of an issue's history when ``expand=changelog`` capped it.

    ``expand=changelog`` returns one page and says how many entries exist in
    ``changelog.total`` (DC's cap is 100). Reading only the page and recording the
    issue as settled loses every later change for good: the issue is below the
    cursor, so no later run asks for it. Worklogs already get this treatment
    (:func:`_complete_worklogs`); the history matters more, because it *is* the
    event stream.

    Returns whether the history is now complete. A failure is counted and leaves
    the issue unsettled (the caller records ``done=resolved and complete``), so a
    half-read history can never look finished.
    """
    block = issue.get("changelog") or {}
    histories = list(block.get("histories") or [])
    total = block.get("total")
    if total is None or len(histories) >= int(total):
        return True
    try:
        complete = client.changelog(str(issue.get("key")))
    except Exception as exc:  # noqa: BLE001 - one bad issue never aborts the walk
        stats.changelogs_truncated += 1
        issue.setdefault("changelog", {})["truncated"] = {
            "total": int(total), "read": len(histories), "error": str(exc),
        }
        return False
    if len(complete) < int(total):
        stats.changelogs_truncated += 1
        issue.setdefault("changelog", {})["truncated"] = {
            "total": int(total), "read": len(complete), "error": "endpoint returned fewer",
        }
        return False
    stats.changelogs_completed += 1
    issue["changelog"] = {**block, "startAt": 0, "maxResults": len(complete),
                          "total": len(complete), "histories": complete}
    issue["changelog"].pop("truncated", None)
    return True


def _complete_worklogs(client: JiraClient, issue: dict) -> None:
    """Replace the inline (capped) worklog page with the complete list if needed.

    With ``tempo`` the add-on is the source of truth, so its worklog endpoint is
    read for every issue -- not only when Jira's inline page happens to be
    truncated (prd/30).
    """
    block = (issue.get("fields") or {}).get("worklog") or {}
    inline = list(block.get("worklogs") or [])
    total = block.get("total")
    if not getattr(client, "tempo", False) and (
        total is None or len(inline) >= int(total)
    ):
        return
    complete = client.worklogs(str(issue.get("key")))
    issue["fields"]["worklog"] = {
        **block,
        "startAt": 0,
        "maxResults": len(complete),
        "total": len(complete),
        "worklogs": complete,
    }


# --------------------------------------------------------------------------- #
# scrape (reduction -> tgz)
# --------------------------------------------------------------------------- #
def build_manifest(collected: JiraCollected, *, previous: datetime | None,
                   watermark: datetime | None, overlap_hours: int, full: bool,
                   checkpoint: bool = False, truncated: bool = False,
                   sprint_refresh: bool = False) -> dict:
    """The bundle's manifest: provenance + counts, and nothing raw (prd/11 §2).

    ``sprint_refresh`` marks a metadata-only bundle (prd/72): it carries SPRINT
    objects, no events and **no cursor**, so import must not treat it as an
    ingest. The flag is absent on a normal bundle, so its manifest is unchanged.
    """
    counts = _bundle_counts(collected)
    manifest = {
        "schema_version": bundle_mod.SCHEMA_VERSION,
        "generator": {"name": "megaspeed-scrape", "version": _version()},
        "created_at": iso(collected.as_of),
        "source": collected.source,
        "sources": [collected.source],
        "classifier_version": taxonomy.CLASSIFIER_VERSION,
        "ticket_projects": list(collected.ticket_projects),
        "ticket_keys": list(collected.ticket_keys),
        # prd/18: requested keys that do not exist. ``ticket_keys`` above keeps
        # them (they are the scope the operator asked for, and import/--verify
        # must scope the store the same way), so this is the qualifier that stops
        # a bundle from *claiming* coverage it does not have.
        "ticket_keys_not_found": list(collected.keys_not_found),
        "ticket_keys_out_of_team": list(collected.keys_out_of_team),
        # prd/27: the epic keys the operator asked for. ``ticket_keys`` above is
        # the *resolved* set (epics + children), which is what import and
        # ``--verify`` enforce; this is provenance for the request.
        "jira_epics": list(collected.epic_keys),
        # prd/66: the team values and the field they were resolved through. The
        # resolved issues ride in ``ticket_keys``, like an epic set's children.
        "jira_teams": list(collected.team_keys),
        "jira_team_ids": list(collected.team_ids),
        "jira_team_field": collected.team_field,
        "ticket_regex": collected.ticket_regex,
        "projects": list(collected.projects),
        "repos": [],
        "watermark_ts": iso(watermark),
        "watermarks": {collected.source: iso(watermark)},
        "previous_watermark_ts": iso(previous),
        "overlap_hours": overlap_hours,
        "full": bool(full),
        # FR-1: this run hit --limit, so the cursor was deliberately not
        # advanced past the issues it never read. Recorded so an operator (or a
        # resume) can tell a capped run from a complete one.
        "truncated": bool(truncated),
        "counts": counts,
        "jira": {
            "boards": dict(sorted(collected.boards.items())),
            "sprints": collected.sprint_count,
            "fields": dict(sorted(collected.fields.items())),
            "statuses": collected.statuses,
            # prd/29: status name -> stage. Empty means the Jira category
            # projection was used (3 coarse stages).
            "status_map": dict(sorted(collected.status_map.items())),
            "sprint_membership": collected.sprint_membership,
            "worklogs": collected.stats.worklogs,
            "log_delays": dict(sorted(collected.stats.log_delays.items())),
        },
        "run": {
            "run_id": collected.run_id,
            "as_of": iso_precise(collected.as_of),
            "source": collected.source,
            "classifier_version": taxonomy.CLASSIFIER_VERSION,
            "issues_seen": collected.stats.issues_seen,
            "issues_kept": collected.stats.issues_kept,
            "issues_skipped": collected.stats.issues_skipped,
            "issues_skipped_type": collected.stats.issues_skipped_type,
            "issues_failed": collected.stats.issues_failed,
            "issues_skipped_resumed": collected.stats.issues_skipped_resumed,
            "truncated": bool(truncated),
            # Provenance for the crash-safety machinery (mirrors scrape.py).
            "checkpoint": bool(checkpoint),
            "resumed": bool(collected.resumed),
            "transitions": collected.stats.transitions,
            "sprint_changes": collected.stats.sprint_changes,
            "sprint_at_start": collected.stats.sprint_at_start,
            "points_changes": collected.stats.points_changes,
            "points_rounded": collected.stats.points_rounded,
            "assigned_changes": collected.stats.assigned_changes,
            "changelog_items": collected.stats.changelog_items,
            "changelog_ignored": collected.stats.changelog_ignored,
            "pages_failed": collected.stats.pages_failed,
            "pages_failed": collected.stats.pages_failed,
        "changelogs_completed": collected.stats.changelogs_completed,
            "changelogs_truncated": collected.stats.changelogs_truncated,
        },
        "requests": collected.requests,
        "requests_by_kind": dict(collected.requests_by_kind),
        "activities_by_activity": dict(sorted(collected.stats.activities.items())),
    }
    if sprint_refresh:
        # prd/72: a metadata-only bundle. Explicit and additive: a full bundle's
        # manifest keeps exactly the keys it had before this feature.
        manifest["sprint_refresh"] = True
    return manifest


def _version() -> str:
    from . import __version__

    return __version__


def _bundle_counts(collected: JiraCollected) -> dict:
    """Counts of what the *bundle* holds, not just what this run read.

    A resumed run carries the interrupted run's events and objects, so the
    reducer's own tallies (this run only) would undercount the tgz. The run
    tallies stay in ``manifest["run"]``; these describe the file.
    """
    counts = collected.counts()
    counts["events"] = len(collected.events)
    counts["objects"] = len(collected.objects)
    for label, object_type in (("epics", "EPIC"), ("stories", "STORY"),
                               ("sprints", "SPRINT"), ("people", "PERSON")):
        counts[label] = sum(
            1 for obj in collected.objects if obj.get("object_type") == object_type
        )
    counts["worklogs"] = sum(
        1 for event in collected.events if event.get("activity") == "worklogged"
    )
    return counts


def scrape_sprints(
    cfg: Config,
    transport,
    source: str,
    *,
    out: str | Path,
    projects: tuple[str, ...] | None = None,
    progress: ProgressReporter | None = None,
    client: JiraClient | None = None,
) -> dict:
    """Refresh **sprint metadata only** and write a tiny tgz (prd/72).

    This is the cheap path to the team's ``S352`` labels: the board's sprint list
    is two requests per project on top of the surface a full scrape already
    reads, while a full re-scrape would re-read every issue, worklog and
    changelog just to recompute the same SPRINT rows.

    The sprints are reduced through the *same* :meth:`JiraReducer.reduce_sprint`
    as a full scrape, so the SPRINT objects (and the ``sprint_no`` parsed from a
    name like ``Sprint 352``) are byte-for-byte the rows a full scrape emits.
    Nothing else is read and nothing is created:

    * no issues, worklogs, changelogs or events;
    * no identity map or pepper -- a SPRINT object carries no actor, so the
      person identity state is neither read for allocation nor saved;
    * no cursor: the bundle's ``watermark_ts`` is ``null`` and no
      ``watermark.json`` / ``jira_issues.json`` is written, because a metadata
      refresh is not an ingest run.

    The caller imports the tgz with the ordinary ``ingest import``; the manifest
    flag ``sprint_refresh`` tells the importer to upsert the objects without
    writing a run row or moving the source watermark.
    """
    out = Path(out).expanduser()
    as_of = utcnow()
    run_id = f"{source}-{as_of.strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:6]}"
    reporter = progress if progress is not None else ProgressReporter(
        interval=DEFAULT_PROGRESS_INTERVAL
    )
    client = _client_for(cfg, transport, source, client)
    project_list = tuple(projects or cfg.jira_projects or cfg.ticket_projects)
    if not project_list:
        raise SystemExit(
            "a sprint refresh needs a project: set MEGASPEED_JIRA_PROJECTS or"
            " MEGASPEED_TICKET_PROJECTS, or pass --project"
        )
    if reporter.enabled:
        reporter.emit(
            f"[scrape] {source} · sprint metadata only · projects"
            f" {','.join(project_list)} · writing {out}"
        )

    collected = JiraCollected(
        source=source,
        as_of=as_of,
        run_id=run_id,
        projects=project_list,
        ticket_regex=cfg.ticket_regex,
        ticket_projects=cfg.ticket_projects,
        sprint_membership=cfg.jira_sprint_membership,
    )
    # The reducer is the shared path: same object shape, same closed attributes
    # and the same `sprint_no` parser as a full scrape (prd/70 F-16). Its identity
    # table is read-only here (no actor is ever resolved) and is never saved.
    reducer = JiraReducer(
        cfg,
        IdentityTable(cfg.identity_path),
        as_of,
        stage_map=cfg.jira_status_map,
    )
    sprints: list[tuple[str, dict]] = []
    for project in project_list:
        board = cfg.jira_board or client.scrum_board(project)
        if board is None:
            if reporter.enabled:
                reporter.emit(f"[scrape] {project}: no scrum board · no sprint(s)")
            continue
        collected.boards[project] = board
        board_sprints = list(client.sprints(board))
        sprints.extend((project, sprint) for sprint in board_sprints)
        if reporter.enabled:
            reporter.emit(
                f"[scrape] {project}: board {board} · {len(board_sprints)} sprint(s)"
            )
    reducer.prime([], sprints)
    for project, sprint in sprints:
        reducer.reduce_sprint(sprint, project, collected.stats)
    collected.sprint_count = len(sprints)
    # No events by construction: the objects are the whole bundle.
    collected.events = []
    collected.objects = list(collected.stats.objects)
    collected.relations = []
    collected.requests = client.requests
    collected.requests_by_kind = dict(sorted(client.requests_by_kind.items()))

    manifest = build_manifest(
        collected,
        # A metadata refresh has no cursor on either side: it must not move the
        # store's watermark (prd/72).
        previous=None,
        watermark=None,
        overlap_hours=0,
        full=False,
        sprint_refresh=True,
    )
    written = _write_bundle_atomic(
        out, manifest=manifest, events=[], objects=collected.objects, relations=[]
    )

    numbered = sum(
        1
        for obj in collected.objects
        if (obj.get("attributes") or {}).get("sprint_no") is not None
    )
    if reporter.enabled:
        reporter.emit(
            f"[scrape] sprint refresh: {len(collected.objects)} SPRINT object(s)"
            f" · {numbered} numbered · 0 event(s)"
        )
    return {
        "mode": "sprint-refresh",
        "source": source,
        "run_id": run_id,
        "as_of": as_of,
        "bundle": str(out),
        "bundle_bytes": written["bytes"],
        "bundle_sha256": written["sha256"],
        "projects": list(project_list),
        "boards": dict(sorted(collected.boards.items())),
        "sprints": collected.sprint_count,
        "sprints_numbered": numbered,
        "sprints_unnumbered": len(collected.objects) - numbered,
        "watermark": None,
        "previous_watermark": None,
        "events": 0,
        "objects": len(collected.objects),
        "counts": manifest["counts"],
        "requests": collected.requests,
        "requests_by_kind": dict(collected.requests_by_kind),
        "failures": list(collected.failures),
    }


def scrape(
    cfg: Config,
    transport,
    source: str,
    *,
    out: str | Path,
    state_dir: str | Path | None = None,
    limit: int | None = None,
    overlap_hours: int = 72,
    full: bool = False,
    identity_path: str | Path | None = None,
    progress: ProgressReporter | None = None,
    projects: tuple[str, ...] | None = None,
    checkpoint_every: int = DEFAULT_CHECKPOINT_EVERY,
    client: JiraClient | None = None,
) -> dict:
    """Scrape Jira into ``out`` (a tgz) and update local state.

    ``client`` is the shape adapter (DC by default, Cloud via
    :class:`ingest.jira_cloud.CloudJiraClient`): everything below -- the walk,
    the reduction, the bundle -- is shared, so ``--jira`` and ``--jira-cloud``
    produce the same objects and events from the same data (prd/24).

    ``full`` ignores the watermark and the per-issue cursor and re-emits every
    issue; otherwise only issues whose ``updated`` is at/after
    ``watermark - overlap_hours`` are fetched (the overlap keeps a backdated
    edit from being lost). The new watermark never moves backwards, and a
    **capped** run (``limit``) does not move it at all: the issues it never read
    are not consumed (FR-1).

    Crash safety mirrors :func:`ingest.scrape.scrape`: the in-flight marker, the
    identity map, the rows added since the last checkpoint,
    ``jira_issues.json``, the sprint cache and the state entry are checkpointed
    every ``checkpoint_every`` issues and at every project boundary, and the next
    run resumes from that checkpoint instead of starting over (FR-2). A
    checkpoint is incremental (``<out>.parts/``, the tgz is written once at the
    end), so its cost does not grow with the bundle. The marker
    (``complete: false`` + the chain) is written *before* the first row is
    staged, so a kill can never leave ``complete: true`` beside orphaned parts.

    An interrupted run whose spool is missing or unreadable is never treated as
    "those issues were already read" (that would skip every row it
    checkpointed): the run forgets that chain's ``jira_issues.json`` entries,
    rewinds the cursor to the ``started_watermark`` the chain recorded, reports
    ``recovering from lost spool; reprocessing from <ts>``, and walks the span
    again. When the state cannot say where the chain started (a file written by
    an older build), the run aborts with a message naming the spool and the state
    dir rather than guessing. The unreadable spool is moved aside, never deleted.
    ``--full`` ignores the cursor entirely, so it re-reads every issue; it says
    so instead of silently dropping the spool.
    """
    out = Path(out).expanduser()
    state_dir = Path(state_dir).expanduser() if state_dir else default_state_dir(out)
    state = ScrapeState(state_dir / STATE_FILE)
    issue_state = JiraIssueState(state_dir / ISSUE_STATE_FILE)
    sprint_state = JiraSprintState(state_dir / SPRINT_STATE_FILE)
    ident_path = Path(identity_path).expanduser() if identity_path else state_dir / IDENTITY_FILE
    reporter = progress if progress is not None else ProgressReporter(
        interval=DEFAULT_PROGRESS_INTERVAL
    )
    # Say what is about to happen *before* the first request: on a large project
    # the initial team/epic resolution and field discovery can take minutes, and
    # an operator staring at a blank console cannot tell that from a hang.
    _scope_bits = []
    if cfg.ticket_keys:
        _scope_bits.append(f"{len(cfg.ticket_keys)} key(s)")
    if cfg.jira_epics:
        _scope_bits.append(f"epics {','.join(cfg.jira_epics)}")
    if cfg.jira_teams:
        _scope_bits.append(f"teams {', '.join(cfg.jira_teams)}")
    if not _scope_bits:
        _scope_bits.append(
            "projects " + ",".join(projects or cfg.jira_projects or cfg.ticket_projects)
        )
    if reporter.enabled:
        reporter.emit(f"[scrape] {source} · {' · '.join(_scope_bits)} · writing {out}")

    # Crash safety is incremental (see ``checkpoint``): the in-flight rows are
    # staged in ``<out>.parts/`` and the tgz is written once, at the end.
    spool_path = bundle_mod.spool_dir(out)

    # -- resume, or recover from, an interrupted run ------------------------
    # Module docstring "crash safety", and the Bitbucket sibling's contract in
    # :mod:`ingest.scrape`. A checkpoint writes ``complete: false`` and records
    # issues in ``jira_issues.json`` while their rows live *only* in the spool,
    # so the resume has to find those rows. "The spool cannot be read" is never a
    # reason to treat those issues as already read: they would be skipped as
    # ``resumed`` and their events would never be emitted again.
    resume_run_id: str | None = None
    resume_bundle: Path | None = None
    carried_bundle: bundle_mod.Bundle | None = None
    carry_events: list[dict] = []
    carry_objects: list[dict] = []
    carry_relations: list[tuple[str, str, str]] = []
    lost_spool_recovery = False
    if full and state.incomplete(source):
        # --full re-reads every issue and ignores the cursor, so the interrupted
        # run's rows are redundant -- but dropping a spool is never silent.
        reporter.emit(
            f"[scrape] --full: ignoring interrupted run {state.last_run_id(source)}"
            " and its staged rows at"
            f" {bundle_mod.spool_dir(state.last_bundle_path(source) or out)}"
            " (--full re-reads every issue, so no row is skipped)"
        )
    elif state.incomplete(source):
        resume_run_id = state.last_run_id(source)
        resume_bundle = state.last_bundle_path(source) or out
        lost = state.chain(source)
        known = {resume_run_id} if resume_run_id else set()
        if lost is not None:
            known.update(lost["run_ids"])
        carried_bundle, reason = _read_checkpoint(resume_bundle, source, known)
        if carried_bundle is not None:
            carry_objects, carry_relations = carried_bundle.objects, carried_bundle.relations
            carry_events = carried_bundle.events
            reporter.emit(
                f"[scrape] resuming interrupted run {resume_run_id}"
                f" from {resume_bundle}: carrying {len(carry_events)} event(s),"
                f" {len(carry_objects)} object(s)"
            )
        else:
            reporter.emit(
                f"[scrape] warning: cannot resume interrupted run {resume_run_id}"
                f" from {resume_bundle}: {reason}"
            )
            if lost is None:
                raise SystemExit(
                    f"[scrape] cannot resume {source}: the interrupted run"
                    f" {resume_run_id} recorded issues in"
                    f" {state_dir / ISSUE_STATE_FILE} but left no readable"
                    f" checkpoint ({reason}), and {state.path} records neither a"
                    " started_watermark nor the run ids it checkpointed -- so the"
                    " rows those issues produced can be neither found nor safely"
                    " re-read (they would be skipped as already seen). Restore the"
                    f" checkpoint spool {bundle_mod.spool_dir(resume_bundle)}, or"
                    f" reset the state dir {state_dir} (or re-scrape with --full)"
                    " to start over."
                )
            # Close the window the safe way: forget the coverage those runs
            # claimed, rewind the cursor to where the chain started, and let the
            # walk re-read and re-emit the whole span. Only this chain's issues
            # are forgotten; a completed run's history is left alone.
            #
            # The Jira cursor is one global ``updated`` value and a checkpoint
            # never advances it, so the rewind changes nothing today; it is kept
            # because it is what makes the recovery correct if a checkpoint ever
            # does commit a cursor (and it is what the chain records). There is
            # no per-project cursor to restore: the project list is re-derived
            # from the config on every run.
            dropped = issue_state.forget_runs(source, set(lost["run_ids"]))
            if dropped:
                issue_state.save()
            state.record(
                source, lost["watermark"], resume_run_id or "", out,
                repos={}, complete=True, count_run=False, chain=None,
            )
            state.save()
            aside = _quarantine_spool(bundle_mod.spool_dir(resume_bundle))
            if aside is None and bundle_mod.spool_dir(resume_bundle) != spool_path:
                aside = _quarantine_spool(spool_path)
            started = iso(lost["watermark"]) or "the beginning"
            reporter.emit(
                f"[scrape] recovering from lost spool; reprocessing from {started}"
                f" ({dropped} checkpointed issue entr{'y' if dropped == 1 else 'ies'}"
                f" dropped, {len(lost['run_ids'])} interrupted run(s) rewound)"
            )
            if aside is not None:
                reporter.emit(
                    f"[scrape] the unreadable checkpoint spool was kept, not"
                    f" deleted: {aside} (no row of it is imported; reuse only to"
                    " inspect why the resume could not read it)"
                )
            lost_spool_recovery = True
            resume_run_id, resume_bundle = None, None

    spool = bundle_mod.BundleSpool(spool_path)
    if carried_bundle is None:
        # A fresh run (or a recovered one): never let a dead run's staged rows
        # leak into this bundle.
        spool.reset()
    elif bundle_mod.inflight_path(resume_bundle) == spool_path:
        # Adopt the carried rows; the spool already holds them.
        spool.resume(carried_bundle)
    else:
        # The checkpoint is at another ``--out``: its rows are not in this
        # spool, so stage them once (and drop anything this spool held).
        spool.reset()
        spool.resume(carried_bundle)
    if carried_bundle is not None:
        # Drop the per-event object lists: the merged relations are the
        # authority, so a dangling edge from a partial bundle cannot survive the
        # resume. In place, so the spool still recognises these rows.
        for event in carry_events:
            event["objects"] = []

    previous = None if full else state.watermark(source)
    # -- the in-flight chain (crash-resume bookkeeping) ---------------------
    # What this uninterrupted sequence of runs -- the original run plus every
    # resume of it -- started from, and which runs wrote the ``jira_issues.json``
    # entries whose rows only live in the spool. ``repos`` is always empty here:
    # the Jira cursor is global (a checkpoint never advances it), so the chain
    # carries no per-project cursor. The first checkpoint records the block; the
    # recovery above rewinds to it. ``None`` means "unknown" (a state file from a
    # build that did not record it, or a ``--full`` run): a later lost spool must
    # then abort rather than guess.
    chain: dict | None = None
    if not full:
        chain = state.chain(source)
        if chain is None and resume_run_id is None:
            chain = {"watermark": previous, "repos": {}, "run_ids": []}
    # A resuming run joins the marker its predecessor already wrote; a fresh or
    # recovered run has to write it at its first checkpoint (see ``checkpoint``).
    marked_in_flight = bool(state.incomplete(source)) and not full

    def _chain_payload(run_id: str) -> dict | None:
        """The chain block to persist, with this run's id added on first use."""
        if chain is None:
            return None
        if run_id and run_id not in chain["run_ids"]:
            chain["run_ids"].append(run_id)
        return chain

    def checkpoint(collected_now: JiraCollected, project: str | None) -> None:
        """Persist identity + the new rows + the cursors, mid-run.

        Incremental on purpose: only the rows added since the last checkpoint are
        staged (``<out>.parts/``) and the tgz is written once at the end, so the
        cost is O(new issues) instead of a full re-serialisation of the bundle so
        far (:class:`ingest.bundle.BundleSpool`). The crash-resume contract is
        unchanged.

        The write order closes the crash window rather than just narrowing it
        (mirrors :func:`ingest.scrape.scrape`):

        1. the **in-flight marker** (``complete: false`` + the chain block),
           written *before* a single row is staged and without moving the cursor,
           so a kill cannot leave ``complete: true`` next to orphaned parts (the
           next run would reset the spool and skip the issues) nor a cursor whose
           rows never landed;
        2. the identity map -- the rows name its pseudonyms;
        3. the staged rows (the spool);
        4. ``jira_issues.json`` -- last possible moment: an entry always claims
           coverage of a row that is *already* on disk;
        5. the state entry with the cursor, the commit marker.
        """
        nonlocal marked_in_flight
        # The cursor is **not** advanced here. The Jira watermark is one global
        # value but the walk is per project: after project A, a cursor at A's
        # newest ``updated`` would put project B's older issues outside the next
        # run's JQL window -- and those were never read. So a checkpoint keeps
        # the previous cursor (a resume re-walks it and skips the issues this run
        # already recorded by ``run_id``); only a completed run advances it.
        # FR-1: likewise, a capped run never advances it (mirrors scrape.py's
        # ``if not truncated``).
        watermark_now = previous
        manifest = build_manifest(
            collected_now,
            previous=previous,
            watermark=watermark_now,
            overlap_hours=overlap_hours,
            full=full,
            checkpoint=True,
            truncated=collected_now.truncated,
        )
        chain_now = _chain_payload(collected_now.run_id)
        if not marked_in_flight:
            marked_in_flight = True
            state.record(
                source, state.watermark(source), collected_now.run_id, out,
                repos={}, complete=False, resumed=collected_now.resumed,
                count_run=False, chain=chain_now,
            )
            state.save()
        if collected_now.identity is not None:
            collected_now.identity.save()
        spool.append(
            manifest=manifest,
            events=collected_now.events,
            objects=collected_now.objects,
            relations=collected_now.relations,
        )
        issue_state.save()
        sprint_state.save()
        state.record(
            source, watermark_now, collected_now.run_id, out, repos={},
            complete=False, resumed=collected_now.resumed, count_run=False,
            chain=chain_now,
        )
        state.save()

    collected = collect(
        cfg,
        transport,
        source,
        limit,
        client=client,
        identity=IdentityTable(ident_path),
        state=state,
        issue_state=issue_state,
        sprint_state=sprint_state,
        full=full,
        progress=reporter,
        projects=projects,
        overlap_hours=overlap_hours,
        resume_run_id=resume_run_id,
        carry_events=carry_events,
        carry_objects=carry_objects,
        carry_relations=carry_relations,
        checkpoint=checkpoint,
        checkpoint_every=max(0, int(checkpoint_every)),
    )

    # The Jira cursor is the max issue ``updated`` (the column the JQL filters
    # on), not the newest event timestamp: a worklog's ``created`` can be older
    # than the issue's ``updated`` and the two must not drift apart.
    # FR-1: a capped run keeps the old cursor -- the issues it never read are
    # below the watermark it would otherwise write, and would never be asked for
    # again.
    watermark = previous if collected.truncated else _cursor(previous, collected.watermark)

    manifest = build_manifest(
        collected,
        previous=previous,
        watermark=watermark,
        overlap_hours=overlap_hours,
        full=full,
        truncated=collected.truncated,
    )
    if collected.identity is not None:
        collected.identity.save()
    written = _write_bundle_atomic(
        out, manifest=manifest, events=collected.events, objects=collected.objects,
        relations=collected.relations,
    )

    issue_state.save()
    sprint_state.save()
    state.record(source, watermark, collected.run_id, out, repos={},
                 complete=True, resumed=collected.resumed)
    state.save()
    # The tgz is durable and the state file says the run is complete: the
    # in-flight rows have done their job.
    spool.finish()

    return {
        "mode": "scrape",
        "source": source,
        "run_id": collected.run_id,
        "as_of": collected.as_of,
        "bundle": str(out),
        "bundle_bytes": written["bytes"],
        "bundle_sha256": written["sha256"],
        "state_dir": str(state_dir),
        "issue_state": str(state_dir / ISSUE_STATE_FILE),
        "sprint_state": str(state_dir / SPRINT_STATE_FILE),
        "identity_map": str(ident_path),
        "checkpoint_spool": str(spool.directory),
        "watermark": iso(watermark),
        "previous_watermark": iso(previous),
        "overlap_hours": overlap_hours,
        "full": bool(full),
        "truncated": bool(collected.truncated),
        "resumed": bool(collected.resumed),
        "resumed_from": str(resume_bundle) if resume_bundle else None,
        # The interrupted run's spool could not be read: its span was
        # reprocessed from the chain's start instead of skipped (see scrape()).
        "recovered_from_lost_spool": lost_spool_recovery,
        "events_carried": len(carry_events),
        "checkpoint_every": max(0, int(checkpoint_every)),
        "failures": list(collected.failures),
        "projects": list(collected.projects),
        "boards": dict(sorted(collected.boards.items())),
        "fields": dict(sorted(collected.fields.items())),
        "issues_seen": collected.stats.issues_seen,
        "issues_kept": collected.stats.issues_kept,
        "issues_skipped": collected.stats.issues_skipped,
        "issues_skipped_type": collected.stats.issues_skipped_type,
        "issues_failed": collected.stats.issues_failed,
        "issues_skipped_resumed": collected.stats.issues_skipped_resumed,
        "issues_resolved_total": issue_state.done_count(source),
        "events": len(collected.events),
        "objects": len(collected.objects),
        "counts": manifest["counts"],
        "requests": collected.requests,
        "requests_by_kind": dict(collected.requests_by_kind),
        "activities_by_activity": dict(sorted(collected.stats.activities.items())),
        "worklogs": collected.stats.worklogs,
        "worklogs_dropped": dict(sorted(collected.stats.worklogs_dropped.items())),
        "worklogs_backdated": collected.stats.worklogs_backdated,
        "unidentified_actors": collected.stats.unidentified_actors,
        # prd/03: a new account whose e-mail already belongs to exactly one
        # identity of the same source. The split is deliberate (a same-source
        # link would merge two accounts) but it must not be silent: a DC ->
        # Cloud migration renumbers every account and doubles every person.
        "identity_aliases": [
            {"alias": alias, "of": of}
            for alias, of in (
                collected.identity.aliases() if collected.identity is not None else []
            )
        ],
        "log_delays": dict(sorted(collected.stats.log_delays.items())),
        "transitions": collected.stats.transitions,
        "points_changes": collected.stats.points_changes,
        "points_rounded": collected.stats.points_rounded,
        "sprint_changes": collected.stats.sprint_changes,
        "sprint_at_start": collected.stats.sprint_at_start,
        "sprint_at_start_clamped": collected.stats.sprint_at_start_clamped,
        "sprint_refs_unresolved": collected.stats.sprint_refs_unresolved,
        "changelog_unstamped": collected.stats.changelog_unstamped,
        "issues_moved": collected.stats.issues_moved,
        "duplicate_events": collected.stats.duplicate_events,
        "assigned_changes": collected.stats.assigned_changes,
        "changelog_items": collected.stats.changelog_items,
        "changelog_ignored": collected.stats.changelog_ignored,
        "pages_failed": collected.stats.pages_failed,
        "changelogs_completed": collected.stats.changelogs_completed,
        "changelogs_truncated": collected.stats.changelogs_truncated,
        "classifier_version": taxonomy.CLASSIFIER_VERSION,
        "ticket_regex": cfg.ticket_regex,
        "ticket_projects": list(cfg.ticket_projects),
        # The scope the run actually used: the explicit set, or the epic set
        # resolved to epics + children (prd/27). Import/--verify use this.
        "ticket_keys": list(collected.ticket_keys),
        # prd/18: requested keys that do not exist (also in the manifest, where
        # it qualifies the ``ticket_keys`` scope; see build_manifest).
        "keys_not_found": list(collected.keys_not_found),
        "keys_out_of_team": list(collected.keys_out_of_team),
        "jira_epics": list(collected.epic_keys),
        "jira_teams": list(collected.team_keys),
        "jira_team_ids": list(collected.team_ids),
        "jira_team_field": collected.team_field,
        "jira_sprint_membership": collected.sprint_membership,
        # prd/44 NFR-2: which sprints' membership this run read (api mode). A
        # replayed sprint makes no request, so this is the only place the
        # freshness decision is visible; provenance, not a bundle field.
        "walked_sprint_ids": sorted(collected.walked_sprint_ids),
        "jira_status_map": dict(sorted(collected.status_map.items())),
    }


__all__ = [
    "ISSUE_STATE_FILE",
    "JiraCollected",
    "JiraIssueState",
    "TEAM_FIELD_NAME",
    "base_scope",
    "collect",
    "intersect_team_keys",
    "jql_for",
    "jql_for_epics",
    "jql_for_teams",
    "resolve_epic_keys",
    "resolve_team_keys",
    "scrape",
    "scrape_sprints",
    "team_field_ref",
]
