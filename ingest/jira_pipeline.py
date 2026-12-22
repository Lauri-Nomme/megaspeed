"""Jira DC payloads -> pseudonymised OCEL-ish event log.

The Jira half of :mod:`ingest.pipeline`. Raw fields are read for exactly three
purposes and then dropped:

1. **the ticket-key filter** (summary, description, labels) -- only the matched
   *keys* survive, and they are already the object ids;
2. **deterministic classification** of a summary / sprint goal into one label
   from ``taxonomy.SUMMARY_CLASS`` (keyword rules, no model, no paraphrase);
3. **deterministic projection** of the Jira schema: a status *stage* (the
   operator's workflow map, else Jira's status category), a resolution class, a
   sprint id, a point value, a worklog gap.

Everything else that leaves this module is a key, a pseudonym, a timestamp or an
enum label. There is no path that copies a summary, a description, a comment, a
status name or a sprint goal into an event or an object.

Objects (prd/03):

* ``EPIC:PROJ-1``  -- summary-class, state, ticket key
* ``STORY:PROJ-101`` -- epic link, points, summary-class, resolution state
* ``SPRINT:PROJ#3`` -- start / planned end / completion, goal-class, state

prd/86 adds the target window (``target_start`` / ``target_end``, each with the
field that supplied it) and splits the owner: ``assignee`` and
``reporter`` are separate pseudonyms and ``owner_kind`` says which one ``actor``
came from. prd/87 adds the ticket's issue links as ``links_out`` / ``links_in``
(exact type name plus a closed class), with one canonical ``link_added`` /
``link_removed`` pair per link.

Events (prd/02 closed vocabulary): ``created``, ``status_changed``,
``assigned``, ``pointed``, ``target_changed``, ``sprint_added``, ``sprint_removed``,
``worklogged``, ``link_added``, ``link_removed``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from . import taxonomy
from .config import DEFAULT_JIRA_LINK_CLASSES, Config
from .jira import sprint_id, user_of
from .pseudonym import jira_actor_key
from .pipeline import SYSTEM_ACTOR, _digest, classify_actor
from .pseudonym import IdentityTable
from .timeutil import to_naive_utc

#: Changelog field (lower-cased) -> the token that may appear in an event's
#: natural key. Only these fields become events; every other field ("summary",
#: "description", "labels", "Epic Child", worklog bookkeeping, "Rank", ...) is
#: read and dropped. The token set is closed, so no raw field name can leak into
#: a key (and a key may never contain whitespace).
FIELD_TOKENS = {
    "status": "status",
    "assignee": "assignee",
    "sprint": "sprint",
    "story points": "points",
    # prd/86: the target window moved. The end field is Jira's ``duedate`` by
    # default (``customfield_17803`` on the probed site); its changelog entry
    # maps to the same stable token whatever field supplied it, and the event's
    # natural-key token is ``end``/``start``. prd/87: an issue link appeared or
    # was removed -- the item's text is only read for the other key and the type,
    # never stored (the type name itself is configuration).
    "duedate": "target_end",
    "target end": "target_end",
    "target start": "target_start",
    "link": "link",
}

#: prd/86: Jira's own date-only "Due date", the portable default for the target
#: **end**. A site whose target end is a custom field pins a list
#: (``MEGASPEED_JIRA_TARGET_END_FIELD``); the *start* has no standard Jira field,
#: so it stays empty unless configured (``MEGASPEED_JIRA_TARGET_START_FIELD``).
DEFAULT_TARGET_END_FIELD = "duedate"

#: prd/87: a ticket may carry at most this many links (both directions). The
#: extras are dropped **and counted**: a silent truncation would make a
#: dependency graph look complete when it is not.
MAX_LINKS = 200

_SUMMARY_RULES = [
    (re.compile(r"\b(fix|bug|broken|race|crash|regress|fail|reject|prevent|guard)\b", re.I), "fix"),
    (re.compile(r"\b(spike|investigate|research|explore|prototype)\b", re.I), "spike"),
    (re.compile(r"\b(refactor|cleanup|clean up|rename|extract|simplify)\b", re.I), "refactor"),
    (re.compile(r"\b(tests?|cover|coverage)\b", re.I), "test"),
    (re.compile(r"\b(docs?|document|readme|runbook)\b", re.I), "docs"),
    (re.compile(r"\b(chore|bump|upgrade|rotate|tidy|pin)\b", re.I), "chore"),
    (re.compile(r"\b(add|implement|support|introduce|render|show|expose|paginate)\b", re.I), "feature"),
]

_RESOLUTION_RULES = [
    (re.compile(r"\b(duplicate|dup)\b", re.I), "duplicate"),
    (re.compile(r"\b(won'?t|will not|declined|rejected|cannot reproduce|incomplete)\b", re.I), "wont_do"),
    (re.compile(r"\b(done|fixed|complete|completed|resolved|delivered)\b", re.I), "done"),
]

_STATUS_BY_NAME = [
    # prd/29: the install's real workflow names. Longest/most specific first, so
    # "ready for refinement" is backlog while "refined" is ready, and
    # "in verification" is not read as "in review" by a prefix rule.
    (
        re.compile(
            r"^(ready for refinement|refinement|refining|backlog|to do|todo|open|new"
            r"|reopened)\b",
            re.I,
        ),
        "backlog",
    ),
    (
        re.compile(r"^(refined|ready|triaged|groomed|sized|estimated|selected)\b", re.I),
        "ready",
    ),
    (
        re.compile(
            r"^(in verification|in qa|qa|verifying|verification|testing|in test)\b",
            re.I,
        ),
        "in_verification",
    ),
    (
        re.compile(r"^(in review|in code review|code review|review|under review|pr review)\b", re.I),
        "in_review",
    ),
    (
        re.compile(r"^(in progress|in development|in dev|development|doing|implementing)\b", re.I),
        "in_progress",
    ),
    (re.compile(r"^(done|closed|resolved|released|verified|completed)\b", re.I), "done"),
]

#: Jira's own status *category* -> stage. This is the deterministic projection
#: (prd/02) and the reason an unconfigured store keeps today's numbers: review
#: and verification statuses are category ``indeterminate``, so without a config
#: map they stay ``in_progress`` (prd/29 §3).
_STAGE_BY_CATEGORY = {"new": "backlog", "indeterminate": "in_progress", "done": "done"}

#: Story/bug/task issue types become a STORY object; an epic becomes an EPIC.
STORY_TYPES = frozenset({"story", "bug", "task", "improvement", "new feature", "technical task"})


def classify_summary(text: Any) -> str:
    """Raw summary (or sprint goal) -> one label. The text itself is never kept."""
    value = str(text or "")
    for pattern, label in _SUMMARY_RULES:
        if pattern.search(value):
            return label
    return "other"


#: prd/70 F-16: the team's sprints are named `Sprint 352` / `S352` (sometimes
#: with a board prefix, `DEMO Sprint 352`). The name itself is never stored
#: (prd/02), so the *number* is parsed here and kept as the closed integer
#: ``sprint_no``; a name that does not match is simply not interpreted.
_SPRINT_NAME = re.compile(
    r"^\s*(?:[A-Za-z0-9 _.-]*?\s*)?(?:sprint|s)\s*#?(\d+)\s*$", re.I
)


def sprint_number(name: Any) -> int | None:
    """`Sprint 352` / `S352` / `DEMO Sprint 352` -> ``352``; else ``None``.

    The whole name must match, so ``Sprint 352 - hardening`` is not a number
    and is stored as nothing rather than guessed at.
    """
    match = _SPRINT_NAME.match(str(name or ""))
    if match is None:
        return None
    return int(match.group(1))


def resolution_class(name: Any) -> str | None:
    """Resolution name -> closed label, or ``None`` for "unresolved"."""
    value = str(name or "").strip()
    if not value:
        return None
    for pattern, label in _RESOLUTION_RULES:
        if pattern.search(value):
            return label
    return "other"


def status_stage(
    status_id: Any,
    name: Any,
    categories: dict[str, str],
    stage_map: dict[str, str] | None = None,
) -> str:
    """Status id (or name) -> one stage from ``taxonomy.STATUS_STAGE`` (prd/29).

    Precedence, most specific first:

    1. ``stage_map`` -- the operator's ``[jira.stages]`` / ``MEGASPEED_JIRA_STAGES``
       mapping, keyed by the normalised status *name*. This is what lets a real
       install distinguish review and QA;
    2. Jira's own status *category* (``new`` / ``indeterminate`` / ``done``),
       the deterministic projection prd/02 asks for -- and the reason an
       unconfigured store is unchanged: review/QA statuses are category
       ``indeterminate`` and stay ``in_progress``;
    3. name keyword rules, for a status id the categories map does not know.

    An unknown name is ``other`` -- never the name itself.
    """
    value = str(name or "").strip()
    if stage_map and value:
        mapped = stage_map.get(value.lower())
        if mapped is not None:
            return taxonomy.normalize_stage(mapped)
    key = str(status_id or "").strip()
    category = categories.get(key)
    if category:
        return _STAGE_BY_CATEGORY.get(category, "other")
    for pattern, stage in _STATUS_BY_NAME:
        if pattern.match(value):
            return stage
    return "other"


def points_value(raw: Any) -> tuple[int | None, bool]:
    """Story points -> ``(whole points, rounded?)``.

    Jira's Story Points field is a float. The store carries whole points (a
    COUNT), so a fractional estimate is rounded half-up and the scrape report
    counts it -- the value is never silently truncated to zero.
    """
    if raw in (None, "", []):
        return None, False
    try:
        value = Decimal(str(raw).strip())
    except (InvalidOperation, ValueError):
        return None, False
    if not value.is_finite():
        return None, False
    rounded = value.quantize(Decimal(1), rounding=ROUND_HALF_UP)
    return int(rounded), rounded != value


def target_value(raw: Any) -> tuple[str | None, bool]:
    """A Jira target-window date field -> ``(ISO date, dropped?)`` (prd/86).

    The stored form is ``YYYY-MM-DD`` -- no time, no timezone: inventing an
    end-of-day would make a target a timestamp and invite a false "hours late".
    A value of any other shape (a custom field returning a sentence, a malformed
    date) is dropped and counted, never stored.
    """
    if raw in (None, "", [], {}):
        return None, False
    text = str(raw).strip()
    if taxonomy.DATE_TOKEN.fullmatch(text):
        return text, False
    return None, True


def link_class(
    type_name: Any, classes: dict[str, tuple[str, str]] | None, direction: str
) -> str:
    """A link type name + direction -> one value of ``taxonomy.LINK_CLASS``.

    The pair is **per type and direction** because sites orient a type either
    way: Jira's ``Blocks`` outward is ``blocks`` (this ticket blocks the other),
    but the probed site's ``Depend`` outward is "depends on" -- i.e.
    ``blocked_by``, the subject waits on the other. Mapping per type alone would
    point the dependency graph the wrong way. An unmapped type is ``other`` on
    both sides -- never a guessed dependency -- while its exact name still
    travels as ``link_type``.
    """
    name = str(type_name or "").strip().lower()
    outward, inward = (classes or {}).get(name) or DEFAULT_JIRA_LINK_CLASSES.get(
        name, ("other", "other")
    )
    value = outward if direction == "out" else inward
    return value if value in taxonomy.LINK_CLASS else "other"


def log_delay_bucket(delay_seconds: int, started: datetime, created: datetime) -> str:
    """The worklog-noise bucket for a ``created - started`` gap (prd/04)."""
    if created.date() == started.date():
        return "same_day"
    if delay_seconds < 2 * 86_400:
        return "next_day"
    if delay_seconds <= 7 * 86_400:
        return "within_week"
    return "late"


def _ts(value: Any, default: datetime | None = None) -> datetime:
    if value in (None, "", 0):
        if default is None:
            raise ValueError("timestamp required")
        return default
    return to_naive_utc(value)


def _object(object_type: str, object_id: str, **kwargs) -> dict:
    record = {
        "object_type": object_type,
        "object_id": object_id,
        "repo": None,
        "pr_id": None,
        "ticket_keys": [],
        "actor": None,
        "state": None,
        "created_at": None,
        "closed_at": None,
        "head_commit": None,
        "message_class": None,
        "attributes": {},
    }
    record.update(kwargs)
    return record


@dataclass
class JiraStats:
    issues_seen: int = 0
    issues_kept: int = 0
    issues_skipped: int = 0
    #: Issues whose fetch failed (404 / moved / permission / 5xx past the
    #: transport retries). Skipped and counted, never fatal; not recorded in the
    #: per-issue cursor, so the next run retries them (FR-2).
    issues_failed: int = 0
    #: Issues skipped because an interrupted run already checkpointed them.
    issues_skipped_resumed: int = 0
    #: Worklogs the reducer refused, and why. A negative ``timeSpentSeconds``
    #: (or a worklog that cannot be dated) used to vanish with no trace, so
    #: logged hours could shrink while the run still reported success.
    worklogs_dropped: dict[str, int] = field(default_factory=dict)
    #: Worklogs written BEFORE the work they record (a clock/timezone artefact).
    #: Kept as events -- the hours are real -- but reported with a zero gap and
    #: the ``same_day`` bucket so the number and its label cannot disagree, and
    #: counted here so the artefact is visible instead of silently "late".
    worklogs_backdated: int = 0
    #: Distinct actor records that carried no name, no e-mail, no display name
    #: and no internal key: nothing distinguishes them, so they share the single
    #: ``jira:unknown`` identity. Counted once per distinct record signature,
    #: because a merge of humans is not something to find later in a chart.
    unidentified_actors: int = 0
    #: A paged collection that ended before the server's own ``total`` (an empty
    #: page where rows were promised). The run is marked truncated: the rows read
    #: are kept, the cursor does not move, and a bundle can never claim a scope it
    #: only read a prefix of.
    pages_failed: int = 0
    #: prd/04: issues whose ``expand=changelog`` page was truncated and whose
    #: remaining history was paged from ``/issue/{key}/changelog``. Counted so a
    #: payload that needed the second read is visible, not silent.
    changelogs_completed: int = 0
    #: Issues whose history could NOT be completed (the endpoint failed). The
    #: issue keeps the changes the first page carried, is counted here, and is
    #: deliberately left unsettled in the per-issue cursor so the next run asks
    #: for it again -- a truncated history must never look complete.
    changelogs_truncated: int = 0
    #: Issue types outside the closed set (sub-tasks, custom types): dropped.
    issues_skipped_type: int = 0
    epics: int = 0
    stories: int = 0
    sprints: int = 0
    worklogs: int = 0
    transitions: int = 0
    assigned_changes: int = 0
    points_changes: int = 0
    sprint_changes: int = 0
    sprint_at_start: int = 0
    #: prd/04: an "at start" membership inferred from the Sprint field, whose
    #: sprint began before the ticket existed. Restamped at the ticket's
    #: creation and counted as adopted, not committed.
    sprint_at_start_clamped: int = 0
    #: Sprint references (history item or Sprint field) that no SPRINT object
    #: in this bundle resolves. The membership event still names the raw id,
    #: but nothing can place it -- the ingest says so instead of leaving the
    #: server to discover a dateless band later.
    sprint_refs_unresolved: int = 0
    #: Changelog histories with no readable timestamp. Every item in one is
    #: dropped, so a transition can vanish; counted rather than silent.
    changelog_unstamped: int = 0
    #: Events a bundle would carry twice under one natural key (the same
    #: changelog id read on two overlapping pages, a repeated history, two
    #: identical worklogs). The store keys on the natural key, so the second
    #: copy was a primary-key violation that failed the whole import.
    duplicate_events: int = 0
    #: A changelog ``Key`` item: the issue moved between projects and Jira
    #: renumbered it. Nothing in the store records the old key, so a store that
    #: already held it now counts one ticket twice (counted, not silent).
    issues_moved: int = 0
    changelog_items: int = 0
    changelog_ignored: int = 0
    #: Fractional story points that were rounded to whole points.
    points_rounded: int = 0
    #: prd/86: target-window values that were not ``YYYY-MM-DD`` (dropped, not
    #: stored) -- a custom date field returning a sentence never becomes a date.
    target_dropped: int = 0
    #: prd/87: links beyond ``MAX_LINKS`` on one ticket (dropped, not silently).
    links_dropped: int = 0
    #: prd/87: changelog ``Link`` items whose type could not be resolved from the
    #: site's link types (no event is invented for them).
    links_unresolved: int = 0
    #: Worklog gaps bucketed in this run (the worklog-noise signal).
    log_delays: dict[str, int] = field(default_factory=dict)
    events: list[dict] = field(default_factory=list)
    relations: list[tuple[str, str, str]] = field(default_factory=list)
    objects: list[dict] = field(default_factory=list)
    people: set[str] = field(default_factory=set)
    activities: dict[str, int] = field(default_factory=dict)
    watermark: datetime | None = None

    def counts(self) -> dict:
        return {
            "events": len(self.events),
            "objects": len(self.objects),
            "epics": self.epics,
            "stories": self.stories,
            "sprints": self.sprints,
            "worklogs": self.worklogs,
            "transitions": self.transitions,
            "people": len(self.people),
            "issues_seen": self.issues_seen,
            "issues_kept": self.issues_kept,
            "issues_skipped": self.issues_skipped,
            "issues_failed": self.issues_failed,
            "pages_failed": self.pages_failed,
            "worklogs_dropped": dict(sorted(self.worklogs_dropped.items())),
            "worklogs_backdated": self.worklogs_backdated,
            "unidentified_actors": self.unidentified_actors,
            "sprint_at_start_clamped": self.sprint_at_start_clamped,
            "sprint_refs_unresolved": self.sprint_refs_unresolved,
            "changelog_unstamped": self.changelog_unstamped,
            "issues_moved": self.issues_moved,
            "duplicate_events": self.duplicate_events,
            "changelogs_completed": self.changelogs_completed,
            "changelogs_truncated": self.changelogs_truncated,
            # prd/86/87: what was dropped instead of stored (never silent).
            "target_dropped": self.target_dropped,
            "links_dropped": self.links_dropped,
            "links_unresolved": self.links_unresolved,
        }


class JiraReducer:
    """One issue in, pseudonymised events out."""

    def __init__(
        self,
        cfg: Config,
        ident: IdentityTable,
        as_of: datetime,
        *,
        epic_link_field: str = "",
        sprint_field: str = "",
        story_points_field: str = "",
        target_end_fields: tuple[str, ...] | list[str] | None = None,
        target_start_fields: tuple[str, ...] | list[str] | None = None,
        link_classes: dict[str, tuple[str, str]] | None = None,
        status_categories: dict[str, str] | None = None,
        stage_map: dict[str, str] | None = None,
    ):
        self.cfg = cfg
        self.ident = ident
        self.as_of = as_of
        self.epic_link_field = epic_link_field
        self.sprint_field = sprint_field
        self.story_points_field = story_points_field
        #: prd/86: the fields that may hold each end of the target window, in
        #: precedence order (first non-empty wins). The end defaults to Jira's
        #: ``duedate``; the start has no standard field, so it is empty unless
        #: configured. The scrape resolves a configured *name* to the site's id.
        self.target_end_fields = tuple(
            field for field in (target_end_fields or (DEFAULT_TARGET_END_FIELD,)) if field
        ) or (DEFAULT_TARGET_END_FIELD,)
        self.target_start_fields = tuple(
            field for field in (target_start_fields or ()) if field
        )
        self.status_categories = dict(status_categories or {})
        #: prd/29: normalised workflow status name -> stage, from
        #: ``[jira.stages]`` / ``MEGASPEED_JIRA_STAGES``. Empty = the coarse
        #: category projection (today's numbers).
        self.stage_map = {
            str(name).strip().lower(): taxonomy.normalize_stage(stage)
            for name, stage in (stage_map or {}).items()
            if str(name).strip()
        }
        self.actor_kinds: dict[str, str] = {SYSTEM_ACTOR: "bot"}
        #: Object ids that exist in this bundle, so an event never references a
        #: dangling object (an epic outside the scrape scope, an unknown sprint).
        self.known: set[str] = set()
        #: (issue key, sprint id) pairs the changelog already reported, so the
        #: membership fallback only fills the gaps.
        self._sprint_events: set[tuple[str, int]] = set()
        #: sprint id -> start date, for the at-start membership fallback.
        self.sprint_starts: dict[int, datetime] = {}
        #: sprint name -> id, so a changelog item that only names the sprint can
        #: still be resolved to a Sprint object.
        self.sprint_ids_by_name: dict[str, int] = {}
        #: prd/87: link type name (lower-cased) -> (outward class, inward class).
        #: The built-in Jira names are the default; config adds a site's custom
        #: names (``Depend=blocked_by/blocks`` on the probed site).
        self.link_classes = dict(DEFAULT_JIRA_LINK_CLASSES)
        self.link_classes.update(
            {
                str(name).strip().lower(): tuple(value)
                for name, value in (link_classes or {}).items()
                if str(name).strip()
            }
        )
        #: prd/87: the current link set per object id (``out`` / ``in``), written
        #: into the object's attributes once it exists and kept current when the
        #: other end is reduced later in the same run.
        self._links: dict[str, dict[str, list[dict]]] = {}
        #: object id -> the object record already appended to ``stats.objects``.
        self._object_by_id: dict[str, dict] = {}
        #: object id -> creation timestamp, so a link's inferred ``link_added``
        #: is stamped at the earliest moment either end is known to exist.
        self._created: dict[str, datetime] = {}
        #: canonical natural key -> emitted, so a link both issues report produces
        #: one event pair, not two.
        self._link_event_keys: set[str] = set()
        #: natural keys already emitted in this bundle, so one key never
        #: carries two rows (the store's primary key is the natural key).
        self._event_keys: set[str] = set()
        #: issue key -> its current links, for resolving a changelog ``Link``
        #: item's type from the payload (Jira's history carries no type id).
        self._issue_links: dict[str, list[dict]] = {}
        #: issue key -> (other key, type id) -> last changelog action, so the
        #: current-state fallback does not duplicate a reported add/remove.
        self._issue_link_history: dict[str, dict[tuple[str, int], tuple[str, datetime]]] = {}
        #: link type *description* ("blocks", "is blocked by") -> type info, used
        #: to resolve a changelog item whose link no longer exists. Description
        #: text is compared in memory and never stored.
        self._link_types_by_text: dict[str, dict] = {}
        #: signatures of unrecognisable actor records already counted, so the
        #: counter measures records and not the number of times one is read.
        self._unidentified_seen: set[tuple[str, ...]] = set()

    # -- helpers ---------------------------------------------------------
    def _actor_kind(self, user: dict | None) -> str:
        """Deterministic ``bot`` | ``human`` (prd/02: known account set)."""
        if not user:
            return "bot"
        record = {
            "name": user.get("name") or "",
            "type": "SERVICE" if str(user.get("accountType") or "").lower() == "service" else "NORMAL",
        }
        return classify_actor(record, self.cfg.bot_slugs)

    def _actor(self, user: dict | None, stats: JiraStats) -> str:
        if not user:
            pseudonym = SYSTEM_ACTOR
        else:
            if jira_actor_key(user).endswith(":unknown"):
                # Nothing identifies this record: every such actor is one person
                # as far as the store can tell. Count it once per distinct
                # record -- identical nameless records are indistinguishable, so
                # they are one entry, not a number that grows with the reads.
                signature = (str(user.get("name") or ""), str(user.get("displayName") or ""),
                             str(user.get("emailAddress") or ""), str(user.get("key") or ""))
                if signature not in self._unidentified_seen:
                    self._unidentified_seen.add(signature)
                    stats.unidentified_actors += 1
            pseudonym = self.ident.pseudonym_jira(user)
        self.actor_kinds.setdefault(pseudonym, self._actor_kind(user))
        stats.people.add(pseudonym)
        # The collector emits one PERSON object per actor seen in this run.
        self.known.add(f"PERSON:{pseudonym}")
        return pseudonym

    def actor_kind(self, pseudonym: str) -> str:
        return self.actor_kinds.get(pseudonym, "human")

    def _event(
        self,
        stats: JiraStats,
        issue_key: str,
        natural: str,
        ts: datetime,
        activity: str,
        actor: str,
        objects: list[str],
        attributes: dict[str, Any],
        raw: Any,
    ) -> None:
        attributes = dict(attributes)
        attributes.setdefault("actor_kind", self.actor_kind(actor))
        attributes = taxonomy.check_attributes(attributes)
        key = f"{issue_key}:{natural}"
        if key in self._event_keys:
            # The same natural key twice in one bundle -- a changelog id read
            # on two overlapping pages, a repeated history, two identical
            # worklogs. Writing both violates the store's primary key and fails
            # the import, so the second copy is dropped and counted.
            stats.duplicate_events += 1
            return
        self._event_keys.add(key)
        event = {
            "event_key": key,
            "ts": ts,
            "activity": taxonomy.check_activity(activity),
            "actor": actor,
            "repo": None,
            "pr_id": None,
            "attributes": attributes,
            "classifier_version": taxonomy.CLASSIFIER_VERSION,
            "content_hash": _digest(raw),
            "as_of": self.as_of,
        }
        stats.events.append(event)
        stats.activities[activity] = stats.activities.get(activity, 0) + 1
        for object_id in objects:
            # Only objects this bundle actually emits: a dangling reference is a
            # contract violation (store.verify), not a tolerable dangling edge.
            if object_id in self.known:
                stats.relations.append((key, object_id.split(":", 1)[0], object_id))

    # -- registration (pass 1) -------------------------------------------
    def prime(self, issues: list[dict], sprints: list[tuple[str, dict]]) -> None:
        """Register every object id this bundle will emit, before reducing."""
        for project, sprint in sprints:
            self.known.add(f"SPRINT:{project}#{int(sprint['id'])}")
            start = sprint.get("startDate")
            if start:
                self.sprint_starts[int(sprint["id"])] = _ts(start)
            name = str(sprint.get("name") or "").strip()
            if name:
                self.sprint_ids_by_name[name] = int(sprint["id"])
        for issue in issues:
            itype = _issue_type(issue)
            key = str(issue.get("key") or "")
            if not key:
                continue
            if itype == "epic":
                self.known.add(f"EPIC:{key}")
            elif itype in STORY_TYPES:
                self.known.add(f"STORY:{key}")

    # -- sprints (objects only) ------------------------------------------
    def reduce_sprint(self, sprint: dict, project: str, stats: JiraStats) -> None:
        """A Sprint is an object, not an event: its lifecycle is in its fields.

        start -> ``created_at``, planned end -> ``end_date``, actual completion
        -> ``closed_at`` (prd/03: "id, start, end, complete, goal-class").
        """
        sid = int(sprint["id"])
        start = _ts(sprint.get("startDate")) if sprint.get("startDate") else None
        end = _ts(sprint.get("endDate")) if sprint.get("endDate") else None
        complete = _ts(sprint.get("completeDate")) if sprint.get("completeDate") else None
        state = str(sprint.get("state") or "").strip().lower()
        attributes: dict[str, Any] = {"goal_class": classify_summary(sprint.get("goal"))}
        if end is not None:
            attributes["end_date"] = end.strftime("%Y-%m-%d")
        # prd/70 F-16: the team's `Sprint 352` number, never the name text.
        number = sprint_number(sprint.get("name"))
        if number is not None:
            attributes["sprint_no"] = number
        stats.objects.append(
            _object(
                "SPRINT",
                f"SPRINT:{project}#{sid}",
                state=state if state in taxonomy.SPRINT_STATE else "future",
                created_at=start,
                closed_at=complete,
                attributes=attributes,
            )
        )
        stats.sprints += 1

    # -- issues (pass 2) -------------------------------------------------
    def reduce_issue(
        self,
        issue: dict,
        *,
        project: str,
        memberships: dict[str, set[int]] | None = None,
        stats: JiraStats,
    ) -> None:
        itype = _issue_type(issue)
        if itype == "epic":
            self._reduce_epic(issue, stats)
        elif itype in STORY_TYPES:
            self._reduce_story(
                issue, project=project, memberships=memberships, stats=stats
            )
        else:
            stats.issues_skipped_type += 1

    def _reduce_epic(self, issue: dict, stats: JiraStats) -> None:
        """An Epic becomes an EPIC object and its history, nothing more.

        Decision, pinned by a test: an epic's **worklogs are not reduced** and its
        **sprint changes are dropped** (``allow_sprint=False``). An epic is a
        container whose estimates and status live on its children (prd/03), and
        counting an epic's own worklogs twice -- once there and once through the
        stories that carry the same effort -- would inflate logged hours. Its
        status / assignee / target / link history is kept, because those are
        properties of the epic itself.
        """
        key = str(issue["key"])
        fields = issue.get("fields") or {}
        epic_id = f"EPIC:{key}"
        reporter = _user(fields, "reporter", "creator", "assignee")
        created = _ts(fields.get("created"), self.as_of)
        resolution = (fields.get("resolution") or {}).get("name")
        state = resolution_class(resolution) or "open"
        owner, attributes, links = self._ticket_fields(key, fields, stats)
        attributes["summary_class"] = classify_summary(fields.get("summary"))
        record = _object(
            "EPIC",
            epic_id,
            ticket_keys=[key],
            actor=owner,
            state=state,
            created_at=created,
            closed_at=_ts(fields["resolutiondate"]) if fields.get("resolutiondate") else None,
            attributes=attributes,
        )
        stats.objects.append(record)
        self._register(epic_id, record, created)
        self._materialise_links(epic_id, key, links, stats)
        stats.epics += 1
        self._event(
            stats, key, "created", created, "created", self._actor(reporter, stats),
            [epic_id], {}, {"kind": "epic"},
        )
        self._walk_changelog(issue, epic_id, stats, allow_sprint=False)
        self._finish_links(key, epic_id, fields, created, stats)

    def _reduce_story(
        self,
        issue: dict,
        *,
        project: str,
        memberships: dict[str, set[int]] | None,
        stats: JiraStats,
    ) -> None:
        key = str(issue["key"])
        fields = issue.get("fields") or {}
        story_id = f"STORY:{key}"
        reporter = _user(fields, "reporter", "creator", "assignee")
        created = _ts(fields.get("created"), self.as_of)
        resolution = (fields.get("resolution") or {}).get("name")
        state = resolution_class(resolution) or "open"
        epic_key = _epic_link(fields.get(self.epic_link_field)) if self.epic_link_field else None
        points, rounded = points_value(fields.get(self.story_points_field)) if self.story_points_field else (None, False)
        if rounded:
            stats.points_rounded += 1

        owner, attributes, links = self._ticket_fields(key, fields, stats)
        attributes["summary_class"] = classify_summary(fields.get("summary"))
        if epic_key:
            attributes["epic_key"] = epic_key
        if points is not None:
            attributes["points"] = points
        record = _object(
            "STORY",
            story_id,
            ticket_keys=[key],
            actor=owner,
            state=state,
            created_at=created,
            closed_at=_ts(fields["resolutiondate"]) if fields.get("resolutiondate") else None,
            attributes=attributes,
        )
        stats.objects.append(record)
        self._register(story_id, record, created)
        self._materialise_links(story_id, key, links, stats)
        stats.stories += 1

        objects = [story_id]
        if epic_key and f"EPIC:{epic_key}" in self.known:
            objects.append(f"EPIC:{epic_key}")
        self._event(
            stats, key, "created", created, "created", self._actor(reporter, stats),
            objects, {}, {"kind": "story"},
        )

        self._walk_changelog(issue, story_id, stats, allow_sprint=True, project=project)
        self._finish_links(key, story_id, fields, created, stats)
        # prd/04/66: the ticket's own Sprint field is the membership Jira already
        # returned; the per-sprint board walk is only a fallback (``api`` mode).
        current_sprints = (
            memberships.get(key) if memberships is not None
            else _current_sprints(fields, self.sprint_field)
        )
        self._at_start_membership(
            key, story_id, sprints=current_sprints, project=project, stats=stats,
            created=created,
        )
        self._worklogs(issue, story_id, stats)

    # -- prd/86/87: owner, target end and issue links ---------------------
    def _identities(self, fields: dict, stats: JiraStats) -> tuple[str, dict[str, Any]]:
        """``(owner, {assignee?, reporter?, owner_kind})`` -- prd/86.

        ``actor`` stays ``assignee or reporter`` (every metric keys on it), but
        the two are now stored separately so a view can say *unassigned* instead
        of printing the reporter as the owner. An absent one is omitted, never
        ``null`` or ``""`` (the store's convention).
        """
        assignee_user = _user(fields, "assignee")
        reporter_user = _user(fields, "reporter", "creator")
        assignee = self._actor(assignee_user, stats) if assignee_user else None
        reporter = self._actor(reporter_user, stats) if reporter_user else None
        owner = assignee or reporter or self._actor(None, stats)
        attributes: dict[str, Any] = {}
        if assignee:
            attributes["assignee"] = assignee
        if reporter:
            attributes["reporter"] = reporter
        # Which one ``actor`` came from -- so "unassigned" is expressible.
        attributes["owner_kind"] = "assignee" if assignee else "reporter"
        return owner, attributes

    def _ticket_fields(
        self, key: str, fields: dict, stats: JiraStats
    ) -> tuple[str, dict[str, Any], list[dict]]:
        """The prd/86/87 half of a ticket object: owner, attributes and links.

        Both branches call this, so an epic and a story carry the same identity
        and date attributes and the same link shape by construction.
        """
        owner, identity = self._identities(fields, stats)
        attributes: dict[str, Any] = {"actor_kind": self.actor_kind(owner), **identity}
        attributes.update(self._target_attributes(fields, stats))
        return owner, attributes, self._read_links(key, fields, stats)

    def _target_attributes(self, fields: dict, stats: JiraStats) -> dict[str, Any]:
        """The ticket's target window, or ``{}`` when no field has a value.

        ``target_end_fields`` / ``target_start_fields`` are the operator's
        precedence lists (``customfield_17803`` then ``duedate`` for the end on
        the probed site; ``customfield_17802`` for the start). For each end the
        **first field with a valid value wins** and ``target_*_field`` records
        which one supplied it, so a view can say where the date came from and a
        mixed dataset is visible instead of silently merged.

        Start and end are **independent**: a start with no end (or the reverse)
        is a valid plan, so each is read on its own. A value that is not
        ``YYYY-MM-DD`` is dropped and counted and the scan continues -- a
        sentence in a custom date field must never become a date, nor hide the
        portable fallback.
        """
        attributes: dict[str, Any] = {}
        for name, fields_to_read in (
            ("start", self.target_start_fields),
            ("end", self.target_end_fields),
        ):
            value, field_id = self._target_value(fields, fields_to_read, stats)
            if value:
                attributes[f"target_{name}"] = value
                attributes[f"target_{name}_field"] = field_id
        return attributes

    def _target_value(
        self, fields: dict, candidates: tuple[str, ...], stats: JiraStats
    ) -> tuple[str | None, str | None]:
        """``(ISO date, field id)`` from the first candidate with a valid value."""
        for field_id in candidates:
            raw = fields.get(field_id)
            if raw in (None, "", [], {}):
                continue
            value, dropped = target_value(raw)
            if dropped:
                stats.target_dropped += 1
                continue
            if value:
                return value, field_id
        return None, None

    def _read_links(self, key: str, fields: dict, stats: JiraStats) -> list[dict]:
        """The issue's own ``issuelinks`` -> entry dicts, capped and closed."""
        raw = fields.get("issuelinks")
        entries: list[dict] = []
        for item in raw if isinstance(raw, list) else ():
            entry = self._link_entry(item, key, stats)
            if entry is None:
                continue
            if len(entries) >= MAX_LINKS:
                stats.links_dropped += 1
                continue
            entries.append(entry)
        self._issue_links[key] = entries
        return entries

    def _link_entry(self, item: Any, key: str, stats: JiraStats) -> dict | None:
        """One Jira ``issuelinks`` item -> ``{side, class, type, type_id, other}``.

        ``direction`` is which side *this* ticket is: an ``outwardIssue`` means
        this ticket is the outward end. A link with neither end, an unshaped
        type name or a malformed other key is dropped **and counted** -- a
        dependency graph must not silently lose an edge, and it must not invent
        a false one either.
        """
        if not isinstance(item, dict):
            stats.links_dropped += 1
            return None
        type_info = item.get("type") or {}
        type_name = str(type_info.get("name") or "").strip()
        type_id_raw = str(type_info.get("id") or "").strip()
        if (
            not type_name
            or not taxonomy.LINK_TYPE_TOKEN.fullmatch(type_name)
            or not type_id_raw.isdigit()
        ):
            stats.links_dropped += 1
            return None
        type_id = int(type_id_raw)
        outward = (item.get("outwardIssue") or {}).get("key")
        inward = (item.get("inwardIssue") or {}).get("key")
        if outward:
            side, other = "out", str(outward).strip()
        elif inward:
            side, other = "in", str(inward).strip()
        else:
            stats.links_dropped += 1
            return None
        if other == key or not taxonomy.KEY_TOKEN.fullmatch(other):
            stats.links_dropped += 1
            return None
        # Remember the site's link types (name, id and the two descriptions) so a
        # changelog item -- which carries only a description and a key -- can be
        # resolved. The description is compared in memory and never stored.
        for description, description_side in (
            (type_info.get("outward"), "out"),
            (type_info.get("inward"), "in"),
        ):
            text = str(description or "").strip().casefold()
            if text:
                self._link_types_by_text.setdefault(
                    text,
                    {"name": type_name, "id": type_id, "side": description_side},
                )
        return {
            "side": side,
            "class": link_class(type_name, self.link_classes, side),
            "type": type_name,
            "type_id": type_id,
            "other": other,
        }

    def _register(self, object_id: str, record: dict, created: datetime) -> None:
        """Track an emitted object so later links can find and patch it."""
        self._object_by_id[object_id] = record
        self._created[object_id] = created
        self._write_links(record, object_id)

    def _materialise_links(
        self, object_id: str, key: str, entries: list[dict], stats: JiraStats
    ) -> None:
        """Write both directions of every link (prd/87 performance rule).

        Reading the inverse at page time would mean scanning every other
        ticket's links for one ticket (an O(n) scan and a second implementation
        of the graph). Materialising it here costs two small attribute entries:
        ``links_out`` on A, ``links_in`` on B. The *event* stays one canonical
        pair, so the audit path does not grow.
        """
        for entry in entries:
            self._add_link(object_id, entry["side"], entry, stats)
            other_object = self._object_id_for(entry["other"])
            if not other_object:
                continue  # a dependency on a ticket outside the scope: still real
            # The inverse is the *same* type seen from the other end, so it takes
            # the configured class for the opposite direction -- not a blind flip.
            # For a symmetric class both directions are the same; for ``blocks`` /
            # ``blocked_by`` this is what inverts the edge, and for a site's
            # ``Depend`` (outward = blocked_by) it is what makes "A depends on B"
            # read as "B blocks A".
            inverse_side = "in" if entry["side"] == "out" else "out"
            self._add_link(
                other_object,
                inverse_side,
                {
                    "class": link_class(entry["type"], self.link_classes, inverse_side),
                    "type": entry["type"],
                    "type_id": entry["type_id"],
                    "other": key,
                },
                stats,
            )

    def _add_link(
        self, object_id: str, side: str, entry: dict, stats: JiraStats
    ) -> None:
        """Add one entry to an object's link set (deduped, capped, patched)."""
        bucket = self._links.setdefault(object_id, {"out": [], "in": []})
        side = "out" if side == "out" else "in"
        # The stored shape is exactly {class, type, type_id, other}: the reducer's
        # ``side`` is bookkeeping, and an entry arriving from the payload and one
        # materialised from the other end must compare equal.
        entry = {
            "class": entry["class"],
            "type": entry["type"],
            "type_id": entry["type_id"],
            "other": entry["other"],
        }
        if entry in bucket[side]:
            return  # the payload and the materialised inverse name one pair once
        if len(bucket["out"]) + len(bucket["in"]) >= MAX_LINKS:
            stats.links_dropped += 1
            return
        bucket[side].append(entry)
        record = self._object_by_id.get(object_id)
        if record is not None:
            self._write_links(record, object_id)

    def _write_links(self, record: dict, object_id: str) -> None:
        """Flush an object's link buckets into its attributes (empty = absent)."""
        bucket = self._links.get(object_id) or {"out": [], "in": []}
        attributes = record.setdefault("attributes", {})
        for side, name in (("out", "links_out"), ("in", "links_in")):
            if bucket[side]:
                attributes[name] = list(bucket[side])
            else:
                attributes.pop(name, None)

    def _object_id_for(self, key: str) -> str:
        """The object id for a ticket key inside this bundle, or ``""``."""
        for prefix in ("STORY:", "EPIC:"):
            if f"{prefix}{key}" in self.known:
                return f"{prefix}{key}"
        return ""

    def _finish_links(
        self, key: str, object_id: str, fields: dict, created: datetime,
        stats: JiraStats,
    ) -> None:
        """Emit the current-state ``link_added`` for links Jira never recorded.

        A link present at creation has no changelog item, so without this the
        ticket would carry ``links_out`` with no history. The event is one
        canonical pair (``<sorted pair>:link:<type_id>``, prefixed with the
        sorted-first key) so the same link reported by both issues is emitted
        once. ``direction`` / ``other_key`` are stated relative to that canonical
        key, which is what makes the row order-independent.
        """
        history = self._issue_link_history.get(key) or {}
        updated = _ts(fields.get("updated"), created) if fields.get("updated") else created
        for entry in self._issue_links.get(key) or ():
            other, type_id = entry["other"], entry["type_id"]
            recorded = history.get((other, type_id))
            if recorded is not None:
                action, when = recorded
                if action == "added":
                    continue  # the changelog already recorded this add
                # The link was removed and is present again: stamp the re-add at
                # the latest change we know of, so the attributes agree with the
                # events (an add at or after the removal).
                stamp = max(when, updated)
            else:
                stamp = self._link_added_stamp(object_id, other, created)
            subject, counterpart = sorted((key, other))
            natural = f"{subject}:{counterpart}:link:{type_id}"
            if natural in self._link_event_keys:
                # The other end already emitted the canonical pair (Jira reports
                # a link on both issues, and the reducer may have seen that end
                # first). This ticket is still part of the pair, so bind its
                # object to the same row instead of writing a second event.
                self._relate(f"{subject}:{natural}", object_id, stats)
                continue
            self._link_event_keys.add(natural)
            outward = key if entry["side"] == "out" else other
            direction = "out" if outward == subject else "in"
            link_class_value = link_class(entry["type"], self.link_classes, direction)
            objects = [
                oid for oid in (self._object_id_for(subject), self._object_id_for(counterpart)) if oid
            ]
            self._event(
                stats,
                subject,
                natural,
                stamp,
                "link_added",
                SYSTEM_ACTOR,
                objects or [object_id],
                {
                    "link_class": link_class_value,
                    "link_type": entry["type"],
                    "link_type_id": type_id,
                    "direction": direction,
                    "other_key": counterpart,
                },
                {"kind": "link", "other": counterpart, "type_id": type_id},
            )

    def _link_added_stamp(self, object_id: str, other: str, created: datetime) -> datetime:
        """The earliest moment the link can exist: when the later end was created."""
        stamps = [created]
        other_object = self._object_id_for(other)
        if other_object and other_object in self._created:
            stamps.append(self._created[other_object])
        return max(stamps)

    def _relate(self, event_key: str, object_id: str, stats: JiraStats) -> None:
        """Bind an already-emitted event to another object (one row, both ends)."""
        if object_id not in self.known:
            return
        if any(row[0] == event_key and row[2] == object_id for row in stats.relations):
            return
        stats.relations.append((event_key, object_id.split(":", 1)[0], object_id))

    # -- changelog -------------------------------------------------------
    def _walk_changelog(
        self,
        issue: dict,
        object_id: str,
        stats: JiraStats,
        *,
        allow_sprint: bool,
        project: str = "",
    ) -> None:
        key = str(issue["key"])
        histories = (issue.get("changelog") or {}).get("histories") or []
        counter = 0
        for history in sorted(
            histories,
            key=lambda h: (str(h.get("created") or ""), str(h.get("id") or "")),
        ):
            counter += 1
            try:
                ts = _ts(history.get("created"))
            except ValueError:
                # A history nobody can date drops all of its items: a status
                # transition that never reaches the store. Count it -- the same
                # way an undatable worklog is counted -- instead of vanishing.
                stats.changelog_unstamped += 1
                continue
            author = self._actor(user_of(history.get("author")), stats)
            hid = str(history.get("id") or "").strip()
            if not hid.isdigit():
                hid = f"h{counter}"
            for index, item in enumerate(history.get("items") or []):
                stats.changelog_items += 1
                if str(item.get("field") or "").strip().lower() == "key":
                    # An issue moved between projects: Jira renumbers the key
                    # and the whole history is re-read under the new one. The
                    # old key is never deleted, so a store that already held it
                    # ends up with two tickets and a doubled history. Counted.
                    stats.issues_moved += 1
                    stats.changelog_ignored += 1
                    continue
                token = self._field_token(item)
                if token is None or (token == "sprint" and not allow_sprint):
                    stats.changelog_ignored += 1
                    continue
                if token in ("target_start", "target_end"):
                    # One activity, two ends: the natural key carries which end
                    # moved (``changelog:<id>:start:<i>`` / ``:end:<i>``).
                    name = "end" if token == "target_end" else "start"
                    self._target_change(
                        stats, key, object_id, f"changelog:{hid}:{name}:{index}",
                        ts, author, item, name,
                    )
                    continue
                natural = f"changelog:{hid}:{token}:{index}"
                if token == "status":
                    self._status_change(stats, key, object_id, natural, ts, author, item)
                elif token == "assignee":
                    self._assignee_change(stats, key, object_id, natural, ts, author, item)
                elif token == "points":
                    self._points_change(stats, key, object_id, natural, ts, author, item)
                elif token == "sprint":
                    self._sprint_change(stats, key, object_id, natural, ts, author, item, project)
                elif token == "link":
                    self._link_change(stats, key, object_id, natural, ts, author, item)

    def _field_token(self, item: dict) -> str | None:
        """Which closed token this changelog item is about (``None`` = dropped)."""
        field = str(item.get("field") or "").strip().lower()
        if field in FIELD_TOKENS:
            return FIELD_TOKENS[field]
        field_id = str(item.get("fieldId") or "").strip()
        if self.story_points_field and field_id == self.story_points_field:
            return "points"
        # prd/86: a custom target field reports its id, and its display name is
        # not "duedate"; every configured field maps to the same stable token, so
        # the natural key does not change when the field does.
        if field_id:
            if field_id in self.target_end_fields:
                return "target_end"
            if field_id in self.target_start_fields:
                return "target_start"
        # prd/87: Jira DC files links under "Link", Cloud under the link field.
        if field_id in ("issuelinks", "link"):
            return "link"
        return None

    def _status_change(self, stats, key, object_id, natural, ts, actor, item) -> None:
        before = status_stage(
            item.get("from"), item.get("fromString"), self.status_categories, self.stage_map
        )
        after = status_stage(
            item.get("to"), item.get("toString"), self.status_categories, self.stage_map
        )
        if before == after:
            # A no-op status write (Jira emits these on bulk edits), or a move
            # between two statuses of the same stage ("OPEN" -> "READY FOR
            # REFINEMENT" are both backlog): not a stage transition, and
            # definitely not an event.
            stats.changelog_ignored += 1
            return
        stats.transitions += 1
        self._event(
            stats, key, natural, ts, "status_changed", actor, [object_id],
            {"from_status": before, "to_status": after}, item,
        )

    def _assignee_change(self, stats, key, object_id, natural, ts, actor, item) -> None:
        new_user = user_of({"name": item.get("to"), "displayName": item.get("toString")})
        old_user = user_of({"name": item.get("from"), "displayName": item.get("fromString")})
        stats.assigned_changes += 1
        if new_user.get("name") or new_user.get("displayName"):
            person = self._actor(new_user, stats)
            self._event(
                stats, key, natural, ts, "assigned", actor,
                [object_id, f"PERSON:{person}"], {"change": "added"}, item,
            )
            return
        person = self._actor(old_user, stats) if (old_user.get("name") or old_user.get("displayName")) else None
        objects = [object_id] + ([f"PERSON:{person}"] if person else [])
        self._event(stats, key, natural, ts, "assigned", actor, objects, {"change": "removed"}, item)

    def _points_change(self, stats, key, object_id, natural, ts, actor, item) -> None:
        value, rounded = points_value(item.get("toString"))
        if rounded:
            stats.points_rounded += 1
        stats.points_changes += 1
        # A cleared estimate is 0 points, not "unknown": the event says the
        # ticket was re-pointed, and 0 is a legitimate value.
        self._event(
            stats, key, natural, ts, "pointed", actor, [object_id],
            {"points": value if value is not None else 0}, item,
        )

    def _target_change(self, stats, key, object_id, natural, ts, actor, item,
                       field_name: str) -> None:
        """A target-window changelog item -> one ``target_changed`` (prd/86).

        ``field`` says which end moved; ``to: null`` is a *cleared* target -- a
        fact, and different from "no event". A date that is not ``YYYY-MM-DD`` is
        dropped and counted, exactly like the attribute (a sentence in a custom
        date field never reaches the store).
        """
        before, before_bad = target_value(item.get("fromString"))
        after, after_bad = target_value(item.get("toString"))
        if before_bad:
            stats.target_dropped += 1
        if after_bad:
            stats.target_dropped += 1
        if before is None and after is None:
            stats.changelog_ignored += 1
            return
        self._event(
            stats, key, natural, ts, "target_changed", actor, [object_id],
            {"field": field_name, "from": before, "to": after}, item,
        )

    def _link_change(self, stats, key, object_id, natural, ts, actor, item) -> None:
        """An issue-link changelog item -> ``link_added`` / ``link_removed``.

        The history item carries only the other key and the type's *description*
        ("This issue blocks DEL-123"), not the type id. The type is resolved from
        the ticket's current links, else from the link types seen in this run;
        an item that cannot be resolved is counted and no event is invented (its
        text is never stored).
        """
        before = str(item.get("fromString") or "").strip()
        after = str(item.get("toString") or "").strip()
        removed = bool(before) and not after
        added = bool(after) and not before
        if not (added or removed):
            stats.changelog_ignored += 1
            return
        text = before if removed else after
        other = _key_in_text(text, key)
        resolved = self._resolve_link_type(key, other, text)
        if other is None or resolved is None:
            stats.links_unresolved += 1
            return
        type_name, type_id, direction = resolved
        self._issue_link_history.setdefault(key, {})[(other, type_id)] = (
            "removed" if removed else "added",
            ts,
        )
        objects = [object_id]
        other_object = self._object_id_for(other)
        if other_object:
            objects.append(other_object)
        self._event(
            stats, key, natural, ts, "link_removed" if removed else "link_added",
            actor, objects,
            {
                "link_class": link_class(type_name, self.link_classes, direction),
                "link_type": type_name,
                "link_type_id": type_id,
                "direction": direction,
                "other_key": other,
            },
            item,
        )

    def _resolve_link_type(
        self, key: str, other: str | None, text: str
    ) -> tuple[str, int, str] | None:
        """A changelog link item -> ``(type name, type id, direction)``."""
        if other is None:
            return None
        for entry in self._issue_links.get(key) or ():
            if entry["other"] == other:
                return entry["type"], entry["type_id"], entry["side"]
        # The link is gone (a removal) or was never in the payload: match the
        # item's description against the site's link types. Jira formats it as
        # "This issue blocks DEL-123"; only the description is compared.
        lowered = text.strip().casefold()
        for prefix in ("this issue ", "this ticket "):
            if lowered.startswith(prefix):
                lowered = lowered[len(prefix):]
                break
        if lowered.endswith(other.casefold()):
            lowered = lowered[: -len(other)].strip()
        found = self._link_types_by_text.get(lowered)
        if found is None:
            return None
        return found["name"], found["id"], found["side"]

    def _sprint_change(self, stats, key, object_id, natural, ts, actor, item, project) -> None:
        before = self._sprint_ref(item.get("from"), item.get("fromString"))
        after = self._sprint_ref(item.get("to"), item.get("toString"))
        stats.sprint_changes += 1
        if before is None and after is None:
            # The item names a sprint that this bundle has no metadata for (a
            # deleted sprint, or one from a board the walk did not read). No
            # event is invented, but the reference is counted. An item that
            # names nothing at all is empty, not unresolved.
            named = " ".join(
                str(item.get(name) or "")
                for name in ("from", "fromString", "to", "toString")
            ).strip()
            if named:
                stats.sprint_refs_unresolved += 1
            return
        if before is not None and before != after:
            self._sprint_event(stats, key, object_id, f"{natural}:removed", ts, actor,
                               "sprint_removed", before, item, project, at_start=False)
        if after is not None:
            self._sprint_event(stats, key, object_id, f"{natural}:added", ts, actor,
                               "sprint_added", after, item, project, at_start=False)

    def _sprint_ref(self, raw: Any, name: Any) -> int | None:
        """A sprint reference in a changelog item: id first, then the name."""
        found = sprint_id(raw)
        if found is not None:
            return found
        text = str(name or "").strip()
        return self.sprint_ids_by_name.get(text)

    def _sprint_event(self, stats, key, object_id, natural, ts, actor, activity,
                      sid, raw, project, *, at_start: bool) -> None:
        self._sprint_events.add((key, sid))
        attributes: dict[str, Any] = {"sprint_id": sid}
        if at_start:
            attributes["at_start"] = True
        objects = [object_id]
        sprint_object = f"SPRINT:{project}#{sid}"
        if sprint_object in self.known:
            objects.append(sprint_object)
        else:
            stats.sprint_refs_unresolved += 1
        self._event(stats, key, natural, ts, activity, actor, objects, attributes, raw)
        if at_start:
            stats.sprint_at_start += 1

    def _at_start_membership(
        self, key, object_id, *, sprints, project, stats, created: datetime | None = None
    ) -> None:
        """Membership Jira never recorded as a change = in the sprint from its start.

        prd/04 asks for "membership-at-start vs added-later": an issue that is in
        a sprint and has no ``Sprint`` changelog item was in it when the sprint
        started, which is exactly the carry-over signal. It is emitted with the
        synthetic ``system`` actor at the sprint's start date. ``sprints`` is the
        ticket's own Sprint field in the default mode (no board walk).
        ``created`` is the ticket's own creation instant: a membership cannot
        begin before the ticket exists.
        """
        for sid in sorted(sprints or ()):
            if (key, sid) in self._sprint_events:
                continue
            start = self.sprint_starts.get(sid)
            if start is None:
                continue
            # A ticket cannot have been in a sprint before it existed. When the
            # sprint started first, the earliest instant the membership can
            # begin is the ticket's creation -- and "at start" is then false,
            # so the story counts as adopted, not committed (the number and the
            # label must not disagree). Clamped events are counted.
            at_start = created is None or created <= start
            stamp = start if at_start else created
            if not at_start:
                stats.sprint_at_start_clamped += 1
            self._sprint_event(
                stats, key, object_id, f"sprint:{sid}:start", stamp, SYSTEM_ACTOR,
                "sprint_added", sid, {"kind": "membership-at-start"}, project, at_start=at_start,
            )

    # -- worklogs --------------------------------------------------------
    def _worklogs(self, issue: dict, object_id: str, stats: JiraStats) -> None:
        key = str(issue["key"])
        block = (issue.get("fields") or {}).get("worklog") or {}
        for index, worklog in enumerate(block.get("worklogs") or [], start=1):
            author = user_of(worklog.get("author") or worklog.get("updateAuthor"))
            try:
                started = _ts(worklog.get("started"))
                created = _ts(worklog.get("created"), started)
            except ValueError:
                stats.worklogs_dropped["bad_timestamp"] = (
                    stats.worklogs_dropped.get("bad_timestamp", 0) + 1)
                continue
            seconds = worklog.get("timeSpentSeconds")
            if not isinstance(seconds, int) or isinstance(seconds, bool) or seconds < 0:
                # Counted, not silently skipped: logged hours must not shrink
                # while the run reports success.
                stats.worklogs_dropped["bad_duration"] = (
                    stats.worklogs_dropped.get("bad_duration", 0) + 1)
                continue
            raw = int((created - started).total_seconds())
            delay = max(0, raw)
            bucket = log_delay_bucket(delay, started, created)
            if raw < 0:
                # Written before the work it records: not a logging delay at all.
                # Report the zero gap the attribute carries, bucket it as such,
                # and count the artefact instead of emitting "0 seconds, next_day".
                stats.worklogs_backdated += 1
                bucket = "same_day"
            stats.worklogs += 1
            stats.log_delays[bucket] = stats.log_delays.get(bucket, 0) + 1
            actor = self._actor(author, stats)
            wid = str(worklog.get("id") or "").strip() or f"n{index}"
            self._event(
                stats, key, f"worklog:{wid}", created, "worklogged", actor,
                [object_id, f"PERSON:{actor}"],
                {
                    "time_spent_seconds": seconds,
                    "log_delay_seconds": delay,
                    "log_delay_bucket": bucket,
                },
                {"id": wid, "started": started, "created": created},
            )


def _issue_type(issue: dict) -> str:
    return str(((issue.get("fields") or {}).get("issuetype") or {}).get("name") or "").strip().lower()


#: A ticket key inside a Jira-generated description (``This issue blocks
#: DEL-123``). Only the *key* is read; the sentence is never stored.
_KEY_IN_TEXT = re.compile(r"(?<![A-Za-z0-9_])[A-Z][A-Z0-9_]{0,9}-\d{1,6}(?![A-Za-z0-9_])")


def _key_in_text(text: Any, own_key: str = "") -> str | None:
    """The first ticket key in a link description that is not ``own_key``."""
    for match in _KEY_IN_TEXT.finditer(str(text or "")):
        candidate = match.group(0)
        if candidate != own_key:
            return candidate
    return None


def _current_sprints(fields: dict, sprint_field: str) -> set[int]:
    """The sprint ids in a ticket's own Sprint field (all shapes Jira returns).

    This is the membership the ticket already carries; the per-sprint
    ``/sprint/{id}/issue`` walk is not needed to know it (prd/04/66).
    """
    raw = (fields or {}).get(sprint_field) if sprint_field else None
    items = raw if isinstance(raw, (list, tuple)) else [raw]
    out: set[int] = set()
    for item in items:
        sid = sprint_id(item)
        if sid is not None:
            out.add(int(sid))
    return out


def _user(fields: dict, *names: str) -> dict:
    """The first present user record among ``names`` (normalised for identity)."""
    for name in names:
        record = fields.get(name)
        if record:
            return user_of(record)
    return {}


def _epic_link(value: Any) -> str | None:
    """The epic key out of the Epic Link field (a key string, or a linked issue)."""
    if value in (None, "", [], {}):
        return None
    if isinstance(value, dict):
        candidate = value.get("key") or (value.get("fields") or {}).get("summary")
        return str(candidate) if candidate and taxonomy.KEY_TOKEN.fullmatch(str(candidate)) else None
    text = str(value).strip()
    return text if taxonomy.KEY_TOKEN.fullmatch(text) else None


__all__ = [
    "DEFAULT_TARGET_END_FIELD",
    "FIELD_TOKENS",
    "JiraReducer",
    "JiraStats",
    "MAX_LINKS",
    "STORY_TYPES",
    "classify_summary",
    "link_class",
    "log_delay_bucket",
    "points_value",
    "resolution_class",
    "status_stage",
    "target_value",
]
