"""Ingest configuration: file + environment, with environment winning.

Nothing secret is committed. Credentials come from the environment only
(``MEGASPEED_BB_TOKEN`` or ``MEGASPEED_BB_USER`` / ``MEGASPEED_BB_PASSWORD``)
because they live in the raw zone.
"""

from __future__ import annotations

import dataclasses
import os
import re
import tomllib
from pathlib import Path

from . import classify
from . import taxonomy
from .progress import DEFAULT_INTERVAL as DEFAULT_PROGRESS_INTERVAL

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = REPO_ROOT / "ingest" / "config.toml"

DEFAULT_TICKET_REGEX = r"\b[A-Z]+-\d+\b"
# A defensive second gate: whatever the configurable regex matches must still
# look like a ticket key before it may enter the store. This stops a sloppy
# regex from smuggling prose into the keys column.
DEFAULT_KEY_SHAPE = r"^[A-Z][A-Z0-9_]{0,9}-\d{1,6}$"

# The accepted *project prefixes*. A key only counts when its prefix is on this
# list, so technical tokens that happen to look like keys (``UTF-8``,
# ``SHA-256``, ``ISO-8601``) never become tickets. Configure the real projects:
#   MEGASPEED_TICKET_PROJECTS=DEL,FIX  (or [filter].ticket_projects)
# The default is the fixture/test project set; a live run should set it.
DEFAULT_TICKET_PROJECTS = ("PROJ", "OPS", "ARCH")
_PROJECT_PREFIX = re.compile(r"^[A-Z][A-Z0-9_]*$")

# An explicit *ticket-key set* (prd/18). When non-empty it replaces the prefix
# allowlist entirely: only these exact keys count, which is what a shared Jira
# project needs (a prefix matches everyone's tickets). Configure it as
#   MEGASPEED_TICKET_KEYS=DEL-1234,DEL-5678
#   MEGASPEED_TICKET_KEYS_FILE=var/del-tickets.txt   (one key per line)
# Both sources are unioned; a malformed entry is an error, never a silent skip.
DEFAULT_TICKET_KEYS: tuple[str, ...] = ()
_KEY_TOKEN = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,9}-\d{1,6}$")

# An explicit *epic set* (prd/27): the middle ground between "the whole project"
# and "these exact tickets". At scrape start each epic is resolved to its child
# issues (one extra JQL search, ``"Epic Link" in (...)``) and the run is scoped
# to the union, through the same ``key in (...)`` path an explicit key set uses.
#   MEGASPEED_JIRA_EPICS=DEL-1,DEL-2
# Precedence (most specific wins): MEGASPEED_TICKET_KEYS > MEGASPEED_JIRA_EPICS >
# MEGASPEED_JIRA_PROJECTS. Teams are a separate AND criterion (prd/66), not a
# tier in this precedence.
DEFAULT_JIRA_EPICS: tuple[str, ...] = ()

# An explicit *team set* (prd/66): the same shape as an epic set, but resolved
# through the team field instead of "Epic Link". "Team" is not a standard Jira
# field; it is the Atlassian Teams custom field (schema
# ``com.atlassian.teams:rm-teams-custom-field-team``), usually named "Team" and
# installed by Advanced Roadmaps / Teams. The field id is discovered by name or
# pinned with ``MEGASPEED_JIRA_TEAM_FIELD``.
#   MEGASPEED_JIRA_TEAMS="Platform,Payments"
#   MEGASPEED_JIRA_TEAM_FIELD=customfield_10111
# Teams are AND-ed with the key/epic/project criterion: ``TEAMS`` + ``EPICS``
# means "these epics, within these teams" (prd/66), never "teams instead of".
MAX_TEAM_LENGTH = 200

# prd/29: the workflow status map. A real install's statuses (OPEN, READY FOR
# REFINEMENT, REFINED, IN PROGRESS, IN REVIEW, IN VERIFICATION, CLOSED) project
# onto the closed stage set; without a map the 3 Jira categories are used and
# review/QA collapse into "in progress".
#   [jira.stages]
#   "in review" = "in_review"
#   MEGASPEED_JIRA_STAGES="in review=in_review,in verification=in_verification"
DEFAULT_JIRA_STATUS_MAP: dict[str, str] = {}

# prd/86: the target *window* -- two independent dates, each read from a
# comma-separated fallback list (**first non-empty wins**, ids or names resolved
# through the site's field list like Epic Link / Story Points).
#   end   -- default Jira's own ``duedate`` (portable). The probed site keeps the
#            real value in `customfield_17803` ("Target end") while `duedate` is
#            null: MEGASPEED_JIRA_TARGET_END_FIELD=customfield_17803,duedate
#   start -- no standard Jira field, so the default is empty; the probed site
#            sets MEGASPEED_JIRA_TARGET_START_FIELD=customfield_17802
# Start and end are independent: start present with end absent is a valid plan.
DEFAULT_JIRA_TARGET_END_FIELDS: tuple[str, ...] = ("duedate",)
DEFAULT_JIRA_TARGET_START_FIELDS: tuple[str, ...] = ()

# prd/87: a Jira link *type name* -> ``(outward class, inward class)``. The pair
# is per type **and direction** because a site orients a type either way: Jira's
# ``Blocks`` outward is ``blocks``, while the probed site's ``Depend`` outward is
# "depends on" -- i.e. ``blocked_by``. Mapping per type alone would point the
# dependency graph the wrong way. An unmapped type is ``other`` on both sides.
#   [jira.link_classes]
#   Depend = "blocked_by/blocks"
#   MEGASPEED_JIRA_LINK_CLASSES="Depend=blocked_by/blocks,Relations=relates/relates"
DEFAULT_JIRA_LINK_CLASSES: dict[str, tuple[str, str]] = {
    "blocks": ("blocks", "blocked_by"),
    "block": ("blocks", "blocked_by"),
    "relates": ("relates", "relates"),
    "relate": ("relates", "relates"),
    "relations": ("relates", "relates"),
    "duplicate": ("duplicates", "duplicates"),
    "duplicates": ("duplicates", "duplicates"),
    "cloners": ("clones", "clones"),
    "clones": ("clones", "clones"),
}

# prd/30: read worklogs through the Tempo add-on (the org's time tracker) rather
# than Jira's native worklog endpoint. Works for DC and Cloud; the reduced
# ``worklogged`` events are identical either way.
#   [jira]
#   tempo = true
#   MEGASPEED_JIRA_TEMPO=1

# Known non-human accounts (prd/02 "Bot vs human": deterministic, known account
# set). DC's user type SERVICE is always a bot; these slugs catch CI/build
# accounts that DC reports as NORMAL users.
# prd/104 §7: the GitHub read path. The API root is the public one; an
# Enterprise Server differs, and the token is an environment variable only.
DEFAULT_GH_BASE_URL = "https://api.github.com"
DEFAULT_GH_API_VERSION = "2022-11-28"
DEFAULT_GH_CONCURRENCY = 4
GH_MAX_CONCURRENCY = 8

#: Account names known to be non-human on the GitHub side (prd/104 §5). The
#: deterministic rule is ``type == "Bot"`` or a ``[bot]`` login; these catch a
#: build account an enterprise reports as a User.
GH_BOT_LOGINS = ("github-actions", "dependabot", "renovate")


def parse_github_repos(value: str | list | tuple) -> tuple[tuple[str, str], ...]:
    """``owner/repo,owner/repo`` -> pairs; anything else is an operator error."""
    items = value if isinstance(value, (list, tuple)) else str(value).split(",")
    repos: list[tuple[str, str]] = []
    for item in items:
        text = str(item).strip()
        if not text:
            continue
        owner, _, repo = text.partition("/")
        if not owner or not repo or "/" in repo:
            raise SystemExit(
                f"bad GitHub repo {text!r}: expected owner/repo"
                " (MEGASPEED_GH_REPOS=owner/repo,owner/repo)"
            )
        pair = (owner, repo)
        if pair not in repos:
            repos.append(pair)
    return tuple(repos)


DEFAULT_BOT_SLUGS = (
    "bitbucket.system-user",
    "stash.system-user",
    "jenkins",
    "bamboo",
    "github-actions",
    "gitlab-runner",
)


@dataclasses.dataclass
class Config:
    db_path: Path
    identity_path: Path
    ticket_regex: str
    key_shape: str
    repos: list[tuple[str, str]]
    ticket_projects: tuple[str, ...] = DEFAULT_TICKET_PROJECTS
    #: An explicit ticket-key set (prd/18). Non-empty => the prefix list above is
    #: ignored and only these exact keys match.
    ticket_keys: tuple[str, ...] = DEFAULT_TICKET_KEYS
    bot_slugs: tuple[str, ...] = DEFAULT_BOT_SLUGS
    #: Mention handles people type to address a bot (``@APE``). The alias is not
    #: necessarily the account name, so it is configured separately (prd/75).
    bot_aliases: tuple[str, ...] = ()
    base_url: str = ""
    page_limit: int = 25
    seed: int = 20261115
    fixture_path: Path | None = None
    sentinel_slugs: tuple[str, ...] = ()
    auth_user: str = ""
    auth_token: str = ""
    auth_password: str = ""
    #: Filter on the cheap PR-list fields (title + source branch + description)
    #: before paying for any per-PR request (prd/14 §1). Off = the old "fetch
    #: commits for every PR, then filter" path, kept as an escape hatch for a
    #: source whose conventions differ (``MEGASPEED_PREFILTER=0`` /
    #: ``--no-prefilter``).
    prefilter: bool = True
    #: Seconds between progress lines on stderr; 0 disables (prd/14).
    progress_interval: float = 30.0
    #: Deterministic ``push_class`` from a local shallow git cache (prd/16).
    #: Live runs default to on; fixture bundles already carry their labels.
    push_class: bool = True
    #: Commits per fetched head, and the deepening ceiling for the merge base.
    git_depth: int = 128
    git_max_depth: int = 1024
    #: Changed lines in ``git range-diff`` at or below which a changed patch is
    #: read as a resolved conflict rather than real rework (prd/16).
    push_conflict_lines: int = 20
    #: Scrape-side text classification (prd/16): comment_type / thread_outcome /
    #: question events from the raw comment + description text before it is
    #: discarded. On by default; the local LLM is a provisioned localhost
    #: service, so a run without one degrades to the deterministic mock.
    text_classify: bool = True
    #: ``ollama`` (default for live runs) or ``mock`` (deterministic, no model).
    text_backend: str = ""
    #: The local Ollama box on the precision network (prd/16). No key: it is a
    #: local service on the raw side, never reachable from the analysis zone.
    llm_url: str = classify.DEFAULT_URL
    llm_model: str = classify.DEFAULT_MODEL
    llm_timeout: float = classify.DEFAULT_TIMEOUT
    #: In-flight classification requests for one PR's batch (the local box's
    #: parallel capacity). 1 restores the old strictly-serial client.
    llm_workers: int = classify.DEFAULT_WORKERS
    #: Let the model think and keep the deliberation in the raw trace. On by
    #: default (the trace is a diagnostic record); ``--no-llm-think`` trades the
    #: reasoning for throughput on a big corpus.
    llm_think: bool = classify.DEFAULT_THINK
    #: Write every classifier call (full input, full output incl. thinking,
    #: timings, context ids) to ``<state-dir>/classify-trace.jsonl``. Raw zone:
    #: the trace never enters a bundle. Off only for a throwaway run.
    classify_trace: bool = True
    # -- Jira source (prd/04) ---------------------------------------------
    #: Jira DC base URL, e.g. http://127.0.0.1:8090. Credentials never live in
    #: the config file: MEGASPEED_JIRA_TOKEN or _USER/_PASSWORD.
    jira_base_url: str = ""
    #: Jira projects to read. Empty => the ticket projects (the ingest is
    #: ticket-scoped, so it reads exactly the projects it accepts keys from).
    jira_projects: tuple[str, ...] = ()
    #: An explicit epic set (prd/27). Resolved at scrape start to the epics plus
    #: their children (``"Epic Link" in (...)``) and scraped through the explicit
    #: key-set path. An **AND** criterion when teams are also configured (prd/66).
    jira_epics: tuple[str, ...] = DEFAULT_JIRA_EPICS
    #: prd/66 / prd/04: where sprint membership comes from. ``ticket`` (default)
    #: reads each ticket's own Sprint field -- the value Jira already returns --
    #: and needs no per-sprint ``/sprint/{id}/issue`` walk. ``api`` restores the
    #: old board walk, for a site whose Sprint field is incomplete.
    jira_sprint_membership: str = "ticket"
    #: prd/66: a **team** set, resolved to the issues that carry one of these
    #: values in the team field. Same shape as an epic set: one extra search at
    #: scrape start, then an ordinary explicit-key-set walk, so the manifest and
    #: ``--verify`` scope the store the same way. "Team" is *not* a standard Jira
    #: field (it is the Atlassian Teams custom field, normally "Team"); the id is
    #: discovered by name or pinned with ``team_field``.
    jira_teams: tuple[str, ...] = ()
    #: The team field: a name (``Team``), a field id (``customfield_10111``) or a
    #: JQL reference (``cf[10111]``). Empty => discover the field named "Team";
    #: a missing field is an operator error that names the inspector
    #: (``python3 -m ingest.jira_fields --list``).
    jira_team_field: str = ""
    #: prd/29: normalised workflow status name -> stage. Empty => the Jira
    #: category projection (new/indeterminate/done), i.e. the pre-prd/29
    #: numbers with ``backlog`` in place of ``todo``.
    jira_status_map: dict[str, str] = dataclasses.field(
        default_factory=dict
    )
    jira_auth_user: str = ""
    jira_auth_password: str = ""
    jira_auth_token: str = ""
    jira_page_limit: int = 50
    #: Politeness delay between Jira requests (seconds). 0 for a lab run.
    jira_min_interval: float = 0.2
    #: Scrum board to read sprints from; 0 = discover the project's scrum board.
    jira_board: int = 0
    #: Custom-field ids, pinned when the installation's discovery is ambiguous.
    #: Empty => discover by name ("Epic Link" / "Sprint" / "Story Points").
    jira_epic_link_field: str = ""
    jira_sprint_field: str = ""
    jira_story_points_field: str = ""
    #: prd/86: the fields that may hold a ticket's target window, in precedence
    #: order (first non-empty wins) -- start and end independently. The end
    #: defaults to Jira's own ``duedate``; the start has no standard field, so it
    #: is empty unless configured (``customfield_17802`` on the probed site).
    jira_target_end_fields: tuple[str, ...] = DEFAULT_JIRA_TARGET_END_FIELDS
    jira_target_start_fields: tuple[str, ...] = DEFAULT_JIRA_TARGET_START_FIELDS
    #: prd/87: link *type name* -> (outward class, inward class). The built-in
    #: Jira type names are the default; env/TOML add a site's custom names (the
    #: probed site needs ``Depend=blocked_by/blocks``), and an unmapped type
    #: stays ``other`` -- never a guessed dependency.
    jira_link_classes: dict[str, tuple[str, str]] = dataclasses.field(
        default_factory=dict
    )
    # -- Jira Cloud source (prd/24) ----------------------------------------
    #: Cloud base URL, e.g. https://acme.atlassian.net, or the local emulation
    #: proxy (proxy/cloud_jira_proxy.py) during development.
    jira_cloud_base_url: str = ""
    #: Cloud Personal Access Token -- Bearer auth, never Basic.
    jira_cloud_token: str = ""
    #: Cloud account e-mail + API token -- Basic auth, the standard Cloud
    #: method for a user API token. Used when ``jira_cloud_token`` is empty.
    jira_cloud_user: str = ""
    jira_cloud_api_token: str = ""
    #: Read worklogs through the Tempo add-on instead of Jira's native worklog
    #: endpoint (prd/30). Applies to both DC and Cloud; the reduced events are
    #: the same either way.
    jira_tempo: bool = False
    # -- GitHub source (prd/104 §7) ----------------------------------------
    #: API root: ``https://api.github.com``, or an Enterprise Server's
    #: ``https://host/api/v3``. The token never lives in the config file.
    gh_base_url: str = DEFAULT_GH_BASE_URL
    gh_token: str = ""
    #: ``owner/repo`` pairs, kept apart from ``repos`` on purpose: the two
    #: forges may be scraped in the same environment, and a run's scope must
    #: never be a merge of both.
    gh_repos: tuple[tuple[str, str], ...] = ()
    #: ISO date: PRs created before it are skipped (never read at all).
    gh_since: str = ""
    #: In-flight batched detail queries (each holds five PRs). Bounded: the
    #: secondary limit is per-connection, and the order of the reduction is
    #: fixed regardless.
    gh_concurrency: int = DEFAULT_GH_CONCURRENCY
    gh_api_version: str = DEFAULT_GH_API_VERSION
    #: prd/104 §8.8: the label the ref digests are keyed on. Empty = the PR's
    #: own repo. Set it to the pre-rename label so stack edges survive the
    #: handover -- the branch name is not stored, so a digest cannot be
    #: recomputed after a rename.
    ref_digest_repo: str = ""

    @property
    def live(self) -> bool:
        return bool(self.base_url)

    @property
    def has_credentials(self) -> bool:
        return bool(self.auth_token or (self.auth_user and self.auth_password))

    @property
    def jira_live(self) -> bool:
        return bool(self.jira_base_url)

    @property
    def jira_cloud_live(self) -> bool:
        return bool(self.jira_cloud_base_url)

    @property
    def has_jira_cloud_credentials(self) -> bool:
        return bool(
            self.jira_cloud_token
            or (self.jira_cloud_user and self.jira_cloud_api_token)
        )

    @property
    def github_live(self) -> bool:
        """Is the GitHub source configured with a scope to read?"""
        return bool(self.gh_repos)

    @property
    def has_github_credentials(self) -> bool:
        return bool(self.gh_token)

    @property
    def has_jira_credentials(self) -> bool:
        return bool(
            self.jira_auth_token or (self.jira_auth_user and self.jira_auth_password)
        )


def _resolve(value: str | os.PathLike[str], base: Path) -> Path:
    p = Path(value).expanduser()
    return p if p.is_absolute() else (base / p)


def parse_projects(value: str | list | tuple, *, required: bool = True) -> tuple[str, ...]:
    """Parse a project-prefix list (``DEL,FIX`` or ``["DEL", "FIX"]``).

    ``required=False`` allows an empty list: a run scoped to an explicit ticket
    set (prd/18) ignores the prefixes, so it does not need any.
    """
    items = value if isinstance(value, (list, tuple)) else str(value).split(",")
    projects: list[str] = []
    for item in items:
        prefix = str(item).strip().upper()
        if not prefix:
            continue
        if not _PROJECT_PREFIX.fullmatch(prefix):
            raise SystemExit(
                f"bad ticket project prefix {prefix!r}: expected [A-Z][A-Z0-9_]* "
                "(MEGASPEED_TICKET_PROJECTS=DEL,FIX)"
            )
        if prefix not in projects:
            projects.append(prefix)
    if not projects and required:
        raise SystemExit(
            "no ticket project prefixes configured: set MEGASPEED_TICKET_PROJECTS=DEL,FIX "
            "(a bare key-shaped token like UTF-8 must never count as a ticket)"
        )
    return tuple(projects)


def parse_ticket_keys(value: str | list | tuple) -> tuple[str, ...]:
    """Parse an explicit ticket-key set (``DEL-100,DEL-101`` or a list).

    Keys are matched as whole keys, so the list is normalised to upper case (the
    same convention as the prefix list) and de-duplicated. A malformed entry is
    an operator error: silently ignoring it would scope the run to a *smaller*
    set than intended, which is the one failure mode that must not be quiet.
    """
    return _parse_key_set(value, "MEGASPEED_TICKET_KEYS=DEL-100,DEL-101")


def parse_epic_keys(value: str | list | tuple) -> tuple[str, ...]:
    """Parse an explicit epic set (``DEL-1,DEL-2`` or a list; prd/27).

    An epic key has the same shape as a ticket key, so the same strictness
    applies: a typo is an operator error, never a silently smaller scope.
    """
    return _parse_key_set(value, "MEGASPEED_JIRA_EPICS=DEL-1,DEL-2")


def parse_teams(value: str | list | tuple) -> tuple[str, ...]:
    """Parse a team set (``Platform,Payments`` or a list; prd/66).

    Team *names* are display strings, not key-shaped tokens: case, spaces and
    punctuation are preserved (JQL matches the field value), so the only
    normalisation is trimming and de-duplication. An empty entry is skipped; a
    value longer than :data:`MAX_TEAM_LENGTH` is an operator error (a pasted
    description is not a team).
    """
    items = value if isinstance(value, (list, tuple)) else str(value).split(",")
    teams: list[str] = []
    for item in items:
        name = str(item).strip()
        if not name:
            continue
        if len(name) > MAX_TEAM_LENGTH:
            raise SystemExit(
                f"bad MEGASPEED_JIRA_TEAMS entry {name[:30]!r}…: a team name is at most "
                f"{MAX_TEAM_LENGTH} characters (comma-separated)"
            )
        if name not in teams:
            teams.append(name)
    return tuple(teams)


def parse_status_map(
    value: str | dict[str, str] | None,
    *,
    hint: str = 'MEGASPEED_JIRA_STAGES="in review=in_review,in verification=in_verification"',
) -> dict[str, str]:
    """Parse a workflow status -> stage map (prd/29).

    Two shapes, one normalisation:

    * a TOML table (``[jira.stages]``) -- ``{"in review": "in_review"}``;
    * an env string -- ``"in review=in_review,in verification=in_verification"``.

    Names are lower-cased and stripped (the projection looks up
    ``name.strip().lower()``). A stage outside ``taxonomy.STATUS_STAGE`` is an
    operator error -- never a silent ``other``: a typo would otherwise silently
    fold the QA wait back into "in progress", which is the exact measurement
    this config exists to make. A later source (env over TOML) wins per name.
    """
    if value is None:
        return {}
    if isinstance(value, dict):
        items = list(value.items())
    else:
        text = str(value)
        items = []
        for entry in text.split(","):
            if not entry.strip():
                continue
            name, sep, stage = entry.partition("=")
            if not sep:
                raise SystemExit(
                    f"bad workflow stage {entry.strip()!r}: expected NAME=STAGE ({hint})"
                )
            items.append((name, stage))
    out: dict[str, str] = {}
    for raw_name, raw_stage in items:
        name = str(raw_name).strip().lower()
        stage = str(raw_stage).strip()
        if not name:
            raise SystemExit(f"bad workflow stage map entry with an empty name ({hint})")
        if stage not in taxonomy.STATUS_STAGE:
            raise SystemExit(
                f"bad workflow stage {stage!r} for status {name!r}: expected one of "
                f"{', '.join(sorted(taxonomy.STATUS_STAGE))} ({hint})"
            )
        out[name] = stage
    return out


def parse_link_classes(
    value: str | dict[str, str] | None,
    *,
    hint: str = 'MEGASPEED_JIRA_LINK_CLASSES="Depend=blocked_by/blocks,Relations=relates/relates"',
) -> dict[str, tuple[str, str]]:
    """Parse a link *type name* -> ``(outward class, inward class)`` map (prd/87).

    Two shapes, like :func:`parse_status_map`: a TOML table
    (``[jira.link_classes]``, ``Depend = "blocked_by/blocks"``) or an env string
    (``"Depend=blocked_by/blocks,Relations=relates/relates"``). Names are
    lower-cased and stripped because the reducer looks a type up by
    ``name.strip().lower()``.

    The pair is per type **and direction** on purpose: sites orient a type either
    way (``Depend`` outward means "depends on", i.e. ``blocked_by``), so a
    per-type map would point the graph the wrong way. Both ends must be in
    ``taxonomy.LINK_CLASS``; a typo is an operator error, not a silent ``other``
    -- the knob exists so a real dependency is classified, not guessed at.
    """
    if value is None:
        return {}
    if isinstance(value, dict):
        items = list(value.items())
    else:
        items = []
        for entry in str(value).split(","):
            if not entry.strip():
                continue
            name, sep, classes = entry.partition("=")
            if not sep:
                raise SystemExit(
                    f"bad link class {entry.strip()!r}: expected TYPE=OUTWARD/INWARD"
                    f" ({hint})"
                )
            items.append((name, classes))
    out: dict[str, tuple[str, str]] = {}
    for raw_name, raw_classes in items:
        name = str(raw_name).strip().lower()
        if not name:
            raise SystemExit(f"bad link class map entry with an empty type name ({hint})")
        parts = [part.strip() for part in str(raw_classes).split("/")]
        if len(parts) != 2 or not all(parts):
            raise SystemExit(
                f"bad link class pair {str(raw_classes)!r} for type {name!r}: expected"
                f" OUTWARD/INWARD ({hint})"
            )
        for link_class in parts:
            if link_class not in taxonomy.LINK_CLASS:
                raise SystemExit(
                    f"bad link class {link_class!r} for type {name!r}: expected one of"
                    f" {', '.join(sorted(taxonomy.LINK_CLASS))} ({hint})"
                )
        out[name] = (parts[0], parts[1])
    return out


def parse_field_list(value: str | list | tuple | None, *,
                     default: tuple[str, ...] = ()) -> tuple[str, ...]:
    """Parse a fallback field list (prd/86): first non-empty wins.

    A comma-separated env string (or a TOML array) of field ids or names,
    resolved by the scrape through the site's field list. Empty => ``default``.
    Order is the operator's precedence and is preserved; duplicates collapse to
    their first occurrence.
    """
    if value is None:
        return tuple(default)
    items = value if isinstance(value, (list, tuple)) else str(value).split(",")
    fields = [str(item).strip() for item in items if str(item).strip()]
    return tuple(dict.fromkeys(fields)) or tuple(default)


def _parse_key_set(value: str | list | tuple, hint: str) -> tuple[str, ...]:
    """One strict ``PROJECT-123`` list -> a de-duplicated upper-case tuple."""
    items = value if isinstance(value, (list, tuple)) else str(value).split(",")
    keys: list[str] = []
    for item in items:
        key = str(item).strip().upper()
        if not key:
            continue
        if not _KEY_TOKEN.fullmatch(key):
            raise SystemExit(f"bad ticket key {key!r}: expected PROJECT-123 ({hint})")
        if key not in keys:
            keys.append(key)
    return tuple(keys)


def load_ticket_keys_file(path: str | os.PathLike[str]) -> tuple[str, ...]:
    """Read an explicit key set: one key per line, blank lines and ``#`` allowed."""
    source = Path(path).expanduser()
    try:
        text = source.read_text()
    except OSError as exc:
        raise SystemExit(f"cannot read ticket keys file {source}: {exc}") from exc
    keys: list[str] = []
    for number, line in enumerate(text.splitlines(), start=1):
        key = line.partition("#")[0].strip().upper()
        if not key:
            continue
        if not _KEY_TOKEN.fullmatch(key):
            raise SystemExit(
                f"bad ticket key {key!r} on line {number} of {source}: expected PROJECT-123"
            )
        if key not in keys:
            keys.append(key)
    return tuple(keys)


def merge_ticket_keys(*groups: tuple[str, ...]) -> tuple[str, ...]:
    """Union of key sets, first occurrence wins (env + file, prd/18)."""
    return tuple(dict.fromkeys(key for group in groups for key in group))


def filter_scope(ticket_projects: tuple[str, ...], ticket_keys: tuple[str, ...]) -> str:
    """One-line description of what the ticket filter accepts (prd/18)."""
    if ticket_keys:
        return f"keys {','.join(ticket_keys)}"
    return f"projects {','.join(ticket_projects)}"


def _parse_slugs(value: str | list | tuple) -> tuple[str, ...]:
    items = value if isinstance(value, (list, tuple)) else str(value).split(",")
    return tuple(dict.fromkeys(str(i).strip().lower() for i in items if str(i).strip()))


_FALSE = frozenset({"0", "false", "no", "off"})


def _env_flag(value, default: bool = True) -> bool:
    """TOML bool / env string -> bool (``MEGASPEED_PREFILTER=0`` turns it off).

    An unset *or empty* variable means "not overridden": a shell that exports
    ``MEGASPEED_JIRA_TEMPO=`` must not silently turn the flag on.
    """
    if value is None or (isinstance(value, str) and not value.strip()):
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() not in _FALSE


def load_config(path: str | os.PathLike[str] | None = None) -> Config:
    cfg_path = Path(path).expanduser() if path else Path(
        os.environ.get("MEGASPEED_CONFIG", DEFAULT_CONFIG_PATH)
    )
    raw: dict = {}
    if cfg_path.exists():
        raw = tomllib.loads(cfg_path.read_text())
    base = cfg_path.resolve().parent.parent if cfg_path.exists() else REPO_ROOT

    store = raw.get("store", {})
    filt = raw.get("filter", {})
    source = raw.get("source", {})
    bb = raw.get("bitbucket", {})
    jira = raw.get("jira", {})
    fixture = raw.get("fixture", {})
    github = raw.get("github", {})
    review = raw.get("review", {})
    actors = raw.get("actors", {})
    classify_cfg = raw.get("classify", {})

    repos = [(str(r["project"]), str(r["repo"])) for r in source.get("repos", [])]

    # The self-contained scraper artifact ships no config file: the repo list can
    # come from the environment too.
    #   MEGASPEED_REPOS=DEL/delivery-api,DEL/delivery-web
    repos_env = os.environ.get("MEGASPEED_REPOS", "").strip()
    if repos_env:
        repos = []
        for item in repos_env.split(","):
            project, _, repo = item.strip().partition("/")
            if not project or not repo:
                raise SystemExit(
                    f"bad MEGASPEED_REPOS entry {item!r}: expected PROJECT/REPO,"
                    " e.g. MEGASPEED_REPOS=DEL/delivery-api,DEL/delivery-web"
                )
            repos.append((project, repo))

    fixture_path = os.environ.get("MEGASPEED_FIXTURE_PATH", fixture.get("path") or "")
    # prd/18: an explicit ticket-key set replaces the prefix allowlist. Env wins
    # over the config file per source, and env + file are unioned.
    keys_file = os.environ.get(
        "MEGASPEED_TICKET_KEYS_FILE", filt.get("ticket_keys_file", "") or ""
    ).strip()
    ticket_keys = merge_ticket_keys(
        parse_ticket_keys(os.environ.get("MEGASPEED_TICKET_KEYS", filt.get("ticket_keys", []))),
        load_ticket_keys_file(_resolve(keys_file, base)) if keys_file else (),
    )
    # prd/27: the epic set is resolved to epics + children at scrape start, so a
    # run scoped by epics needs no project-prefix list either.
    jira_epics = parse_epic_keys(
        os.environ.get("MEGASPEED_JIRA_EPICS", jira.get("epics", []))
    )
    # prd/66: a team set is resolved at scrape start through the team field; the
    # field is a *name* by default because "Team" is a custom field and its id
    # differs per installation (the inspector prints the id).
    jira_teams = parse_teams(
        os.environ.get("MEGASPEED_JIRA_TEAMS", jira.get("teams", []))
    )
    # prd/04/66: sprint membership from the ticket's own Sprint field (default),
    # or the old per-sprint board walk for sites with an incomplete field.
    membership = str(
        os.environ.get(
            "MEGASPEED_JIRA_SPRINT_MEMBERSHIP",
            jira.get("sprint_membership", "ticket"),
        ) or "ticket"
    ).strip().lower()
    if membership not in ("ticket", "api"):
        raise SystemExit(
            f"bad MEGASPEED_JIRA_SPRINT_MEMBERSHIP {membership!r}: expected"
            " 'ticket' (read each ticket's Sprint field) or 'api' (walk each sprint)"
        )
    # prd/29: the workflow status -> stage map. The TOML table is the record;
    # the env var merges over it per status name, so a one-off run can widen the
    # mapping without editing the committed config.
    jira_status_map = parse_status_map(jira.get("stages", {}))
    jira_status_map.update(
        parse_status_map(os.environ.get("MEGASPEED_JIRA_STAGES", ""))
    )
    config = Config(
        db_path=_resolve(os.environ.get("MEGASPEED_DB", store.get("db", "data/megaspeed.duckdb")), base),
        identity_path=_resolve(
            os.environ.get("MEGASPEED_IDENTITY", store.get("identity", "var/identity_map.json")), base
        ),
        ticket_regex=os.environ.get("MEGASPEED_TICKET_REGEX", filt.get("ticket_regex", DEFAULT_TICKET_REGEX)),
        key_shape=os.environ.get("MEGASPEED_KEY_SHAPE", filt.get("key_shape", DEFAULT_KEY_SHAPE)),
        ticket_projects=parse_projects(
            os.environ.get("MEGASPEED_TICKET_PROJECTS", filt.get("ticket_projects", list(DEFAULT_TICKET_PROJECTS))),
            required=not (ticket_keys or jira_epics or jira_teams),
        ),
        ticket_keys=ticket_keys,
        bot_slugs=_parse_slugs(
            os.environ.get("MEGASPEED_BOT_SLUGS", actors.get("bot_slugs", list(DEFAULT_BOT_SLUGS)))
        ),
        bot_aliases=_parse_slugs(
            os.environ.get("MEGASPEED_BOT_ALIASES", actors.get("bot_aliases", []))
        ),
        repos=repos,
        base_url=os.environ.get("MEGASPEED_BB_BASE_URL", bb.get("base_url", "")).rstrip("/"),
        page_limit=int(os.environ.get("MEGASPEED_PAGE_LIMIT", bb.get("page_limit", 25))),
        seed=int(os.environ.get("MEGASPEED_SEED", fixture.get("seed", 20261115))),
        fixture_path=_resolve(fixture_path, base) if fixture_path else None,
        sentinel_slugs=tuple(
            os.environ.get("MEGASPEED_SENTINEL_SLUGS", ",".join(review.get("sentinel_slugs", [])))
            .replace(" ", "")
            .split(",")
        )
        if review.get("sentinel_slugs") or os.environ.get("MEGASPEED_SENTINEL_SLUGS")
        else (),
        auth_user=os.environ.get("MEGASPEED_BB_USER", ""),
        auth_token=os.environ.get("MEGASPEED_BB_TOKEN", ""),
        auth_password=os.environ.get("MEGASPEED_BB_PASSWORD", ""),
        prefilter=_env_flag(os.environ.get("MEGASPEED_PREFILTER"), filt.get("prefilter", True)),
        progress_interval=float(
            os.environ.get("MEGASPEED_PROGRESS_INTERVAL", DEFAULT_PROGRESS_INTERVAL)
        ),
        push_class=_env_flag(os.environ.get("MEGASPEED_PUSH_CLASS"), True),
        git_depth=int(os.environ.get("MEGASPEED_GIT_DEPTH", 128)),
        git_max_depth=int(os.environ.get("MEGASPEED_GIT_MAX_DEPTH", 1024)),
        push_conflict_lines=int(os.environ.get("MEGASPEED_PUSH_CONFLICT_LINES", 20)),
        text_classify=_env_flag(
            os.environ.get("MEGASPEED_TEXT_CLASSIFY"), classify_cfg.get("enabled", True)
        ),
        text_backend=str(os.environ.get("MEGASPEED_TEXT_BACKEND", classify_cfg.get("backend", "")) or ""),
        llm_url=str(os.environ.get("MEGASPEED_LLM_URL", classify_cfg.get("llm_url", classify.DEFAULT_URL))),
        llm_model=str(os.environ.get("MEGASPEED_LLM_MODEL", classify_cfg.get("llm_model", classify.DEFAULT_MODEL))),
        llm_timeout=float(os.environ.get("MEGASPEED_LLM_TIMEOUT", classify_cfg.get("llm_timeout", classify.DEFAULT_TIMEOUT))),
        llm_workers=int(os.environ.get("MEGASPEED_LLM_WORKERS", classify_cfg.get("workers", classify.DEFAULT_WORKERS))),
        llm_think=_env_flag(
            os.environ.get("MEGASPEED_LLM_THINK"),
            classify_cfg.get("think", classify.DEFAULT_THINK),
        ),
        classify_trace=_env_flag(
            os.environ.get("MEGASPEED_CLASSIFY_TRACE"), classify_cfg.get("trace", True)
        ),
        jira_base_url=os.environ.get("MEGASPEED_JIRA_BASE_URL", jira.get("base_url", "")).rstrip("/"),
        jira_projects=parse_projects(
            os.environ.get("MEGASPEED_JIRA_PROJECTS", jira.get("projects", [])),
            required=False,
        ),
        # prd/27: the epic set is resolved to epics + children at scrape start.
        jira_epics=jira_epics,
        # prd/66: the team set is resolved through the team field at scrape start.
        jira_teams=jira_teams,
        jira_sprint_membership=membership,
        jira_team_field=str(
            os.environ.get("MEGASPEED_JIRA_TEAM_FIELD", jira.get("team_field", "")) or ""
        ).strip(),
        jira_status_map=jira_status_map,
        jira_auth_user=os.environ.get("MEGASPEED_JIRA_USER", ""),
        jira_auth_password=os.environ.get("MEGASPEED_JIRA_PASSWORD", ""),
        jira_auth_token=os.environ.get("MEGASPEED_JIRA_TOKEN", ""),
        jira_page_limit=int(os.environ.get("MEGASPEED_JIRA_PAGE_LIMIT", jira.get("page_limit", 50))),
        jira_min_interval=float(
            os.environ.get("MEGASPEED_JIRA_MIN_INTERVAL", jira.get("min_interval", 0.2))
        ),
        jira_board=int(os.environ.get("MEGASPEED_JIRA_BOARD", jira.get("board", 0))),
        jira_epic_link_field=str(
            os.environ.get("MEGASPEED_JIRA_EPIC_LINK_FIELD", jira.get("epic_link_field", "")) or ""
        ),
        jira_sprint_field=str(
            os.environ.get("MEGASPEED_JIRA_SPRINT_FIELD", jira.get("sprint_field", "")) or ""
        ),
        jira_story_points_field=str(
            os.environ.get("MEGASPEED_JIRA_STORY_POINTS_FIELD", jira.get("story_points_field", "")) or ""
        ),
        # prd/86: the target-window field lists (first non-empty wins each).
        # Probed on the live site: ``duedate`` is null, ``customfield_17803``
        # ("Target end") and ``customfield_17802`` ("Target start") hold the
        # values on stories **and** epics, so this tenant sets
        # ``customfield_17803,duedate`` and ``customfield_17802``.
        jira_target_end_fields=parse_field_list(
            os.environ.get(
                "MEGASPEED_JIRA_TARGET_END_FIELD", jira.get("target_end_field", "")
            ),
            default=DEFAULT_JIRA_TARGET_END_FIELDS,
        ),
        jira_target_start_fields=parse_field_list(
            os.environ.get(
                "MEGASPEED_JIRA_TARGET_START_FIELD", jira.get("target_start_field", "")
            ),
            default=DEFAULT_JIRA_TARGET_START_FIELDS,
        ),
        # prd/87: link type name -> (outward class, inward class). TOML is the
        # record, env merges over it per type name (a one-off run can add a
        # site's custom type without editing the committed config).
        jira_link_classes={
            **parse_link_classes(jira.get("link_classes", {})),
            **parse_link_classes(os.environ.get("MEGASPEED_JIRA_LINK_CLASSES", "")),
        },
        jira_cloud_base_url=os.environ.get(
            "MEGASPEED_JIRA_CLOUD_BASE_URL", jira.get("cloud_base_url", "")
        ).rstrip("/"),
        jira_cloud_token=os.environ.get("MEGASPEED_JIRA_CLOUD_TOKEN", ""),
        # prd/24 + the inspector: Cloud's usual auth is the account e-mail plus
        # an API token (Basic). A PAT (Bearer) still wins when both are set.
        jira_cloud_user=os.environ.get(
            "MEGASPEED_JIRA_CLOUD_USER",
            os.environ.get("MEGASPEED_JIRA_CLOUD_EMAIL", ""),
        ).strip(),
        jira_cloud_api_token=os.environ.get("MEGASPEED_JIRA_CLOUD_API_TOKEN", ""),
        jira_tempo=_env_flag(
            os.environ.get("MEGASPEED_JIRA_TEMPO"), jira.get("tempo", False)
        ),
        # prd/104 §7: the GitHub source. The env names are the airgap tool's
        # interface, so they are fixed.
        gh_base_url=str(
            os.environ.get("MEGASPEED_GH_BASE_URL", github.get("base_url", DEFAULT_GH_BASE_URL))
        ).rstrip("/") or DEFAULT_GH_BASE_URL,
        gh_token=os.environ.get("MEGASPEED_GH_TOKEN", ""),
        gh_repos=parse_github_repos(os.environ.get("MEGASPEED_GH_REPOS", github.get("repos", []))),
        gh_since=str(os.environ.get("MEGASPEED_GH_SINCE", github.get("since", "")) or "").strip(),
        gh_concurrency=int(
            os.environ.get(
                "MEGASPEED_GH_CONCURRENCY", github.get("concurrency", DEFAULT_GH_CONCURRENCY)
            )
        ),
        gh_api_version=str(
            os.environ.get("MEGASPEED_GH_API_VERSION", github.get("api_version", DEFAULT_GH_API_VERSION))
        ),
        ref_digest_repo=str(
            os.environ.get("MEGASPEED_REF_DIGEST_REPO", source.get("ref_digest_repo", "")) or ""
        ).strip(),
    )
    if config.base_url and not config.has_credentials:
        raise SystemExit(
            "MEGASPEED_BB_BASE_URL is set but no credentials: set MEGASPEED_BB_TOKEN"
            " or MEGASPEED_BB_USER + MEGASPEED_BB_PASSWORD"
        )
    if config.jira_base_url and not config.has_jira_credentials:
        raise SystemExit(
            "MEGASPEED_JIRA_BASE_URL is set but no credentials: set MEGASPEED_JIRA_TOKEN"
            " or MEGASPEED_JIRA_USER + MEGASPEED_JIRA_PASSWORD"
        )
    if config.jira_cloud_base_url and not config.has_jira_cloud_credentials:
        raise SystemExit(
            "MEGASPEED_JIRA_CLOUD_BASE_URL is set but no credentials: set"
            " MEGASPEED_JIRA_CLOUD_TOKEN (a Cloud Personal Access Token, Bearer)"
            " or MEGASPEED_JIRA_CLOUD_USER=<account e-mail> +"
            " MEGASPEED_JIRA_CLOUD_API_TOKEN=<API token> (Basic)"
        )
    if config.gh_concurrency < 1 or config.gh_concurrency > GH_MAX_CONCURRENCY:
        raise SystemExit(
            f"MEGASPEED_GH_CONCURRENCY must be between 1 and {GH_MAX_CONCURRENCY}"
            f" (got {config.gh_concurrency})"
        )
    try:
        config.llm_url = classify.validate_llm_url(config.llm_url)
    except classify.ClassifyError as exc:
        raise SystemExit(f"bad MEGASPEED_LLM_URL: {exc}") from exc
    return config
