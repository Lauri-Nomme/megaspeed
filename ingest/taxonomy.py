"""Closed vocabularies — the only values that may cross into the pseudonymised zone.

Everything here is a *finite* set. The ingest pipeline validates every event
through :func:`check_attributes` before it reaches the store, so a classifier
bug can only ever produce a rejected row, never a free-text column.

The vocabulary is copied from ``prd/02-pseudonymization.md``; ``other`` is the
explicit escape hatch for "the deterministic classifier could not decide"
(which is also how the PRD tells us to extend the taxonomy — never by falling
back to raw text).
"""

from __future__ import annotations

import re
from typing import Any

# Version of the raw -> label projection. Bumped when a mapping changes; stored
# next to every event so a re-classification is reproducible.
CLASSIFIER_VERSION = "deterministic-v2"
# Every version this codebase has ever emitted. Add a member when bumping: a
# store may legitimately still hold rows from an older version until the next
# re-ingest replays them (BUG-02), and --verify must accept those.
CLASSIFIER_VERSIONS = frozenset({"deterministic-v1", "deterministic-v2"})

# --- closed sets ---------------------------------------------------------------

ACTIVITIES = frozenset(
    {
        # jira-side (used from the next slice on)
        "created",
        "status_changed",
        "assigned",
        "pointed",
        "sprint_added",
        "sprint_removed",
        "comment_added",
        "worklogged",
        # prd/86: a ticket's target window moved (start or end set, changed or
        # cleared; the ``field`` attribute says which). prd/87: an issue link
        # appeared or disappeared. Both are facts about the work item, not about
        # a person's text.
        "target_changed",
        "link_added",
        "link_removed",
        # bitbucket-side
        "pr_opened",
        "pr_pushed",
        "pr_approved",
        "pr_unapproved",
        "pr_needs_work",
        "pr_merged",
        "pr_declined",
        "reviewer_changed",
        "build_status",
        # prd/104: facts a forge can report that the DC vocabulary had no name
        # for. ``pr_reopened`` is a real transition (a PR that was closed without
        # merging and came back); ``pr_draft_changed`` carries ``draft`` rather
        # than minting two names for one state.
        "pr_reopened",
        "pr_draft_changed",
        # cross-source
        "question_raised",
        "question_answered",
        "rebased",
    }
)

QUESTION_PHASE = frozenset({"breakdown", "refinement", "sprint", "implementation", "review"})
SEVERITY = frozenset({"mandatory", "suggestion"})
# Jira status *category* (``new`` / ``indeterminate`` / ``done``) projected onto
# a closed stage label. The raw status name is workflow-specific ("In Review",
# "QA Failed", ...) and is never stored; Jira's own category is the deterministic
# projection (prd/02: "Status / assignee / sprint / points -- deterministic:
# Jira changelog schema").
#
# prd/29 widens that 3-bucket projection to the workflow *stages* a real install
# runs: the coarse categories collapse review and QA into "in progress", so the
# time a ticket spends waiting for review and for verification was never
# measurable. The set is closed and fixed: a configured workflow status maps
# onto one of these (``ingest.config.parse_status_map``), and ``other`` is the
# explicit "the classifier could not decide" escape hatch.
STATUS_STAGE = frozenset(
    {"backlog", "ready", "in_progress", "in_review", "in_verification", "done", "other"}
)
# The pre-prd/29 name for the same closed set. Kept as an alias so a caller (or a
# test) written against the 3-bucket vocabulary keeps reading, but the *values*
# are stages now: ``todo`` is legacy and normalises to ``backlog`` on read.
STATUS_CLASS = STATUS_STAGE
#: Legacy label -> stage (prd/29). A store written before the bump carries
#: ``todo`` in ``from_status`` / ``to_status``; analysis normalises on read, so an
#: old store reads without a re-scrape.
LEGACY_STATUS_STAGE = {"todo": "backlog"}

# A story's resolution, projected onto a finite set. ``None`` (unresolved) is
# carried as the object state ``open``, never as a label.
RESOLUTION_CLASS = frozenset({"done", "wont_do", "duplicate", "other"})
# prd/04 "worklog noise": the ``created - started`` gap, bucketed. The raw gap
# in seconds travels too (``log_delay_seconds``); the bucket is the closed
# dimension an analysis can group on without arithmetic.
LOG_DELAY_BUCKET = frozenset({"same_day", "next_day", "within_week", "late"})
# What an epic/story summary or a sprint goal is *about*, projected onto a
# finite set. A summary is never stored and never paraphrased -- only this label
# (prd/02: "a summary is NOT a classification ... classification is a
# projection onto a pre-agreed closed vocabulary").
SUMMARY_CLASS = frozenset(
    {"feature", "fix", "refactor", "test", "docs", "chore", "spike", "other"}
)
# Jira Agile sprint states (future / active / closed), lower-cased.
SPRINT_STATE = frozenset({"future", "active", "closed"})
# Epic / Story object state: ``open`` until resolved, then the resolution class.
ISSUE_STATE = frozenset({"open"}) | RESOLUTION_CLASS
# prd/16 "Local LLM classification": what a comment *is*, projected onto a
# closed set (never a summary, never a paraphrase -- prd/02).
COMMENT_TYPE = frozenset(
    {"blocker", "suggestion", "question", "nit", "out_of_scope", "optimization"}
)
# What became of a review thread: resolution state + whether the diff moved at
# the anchor + the classifier's read of a "won't fix" (prd/15 Q4).
THREAD_OUTCOME = frozenset({"acted_on", "rejected", "walked_back", "unresolved"})
# The classifier's internal read of a thread's *intent*. It never crosses into
# the store; it is one of the inputs to :func:`ingest.classify.thread_outcome`.
THREAD_INTENT = frozenset({"acted", "rejected", "withdrawn", "unclear"})
# How a question got answered: a reply comment, or the thread being resolved.
ANSWER_SOURCE = frozenset({"reply", "resolution"})
PUSH_CLASS = frozenset({"content", "pure_rebase", "rebase_conflict", "other"})
# What a commit's CI build reported, projected onto a closed set. DC's
# build-status API says SUCCESSFUL/FAILED/INPROGRESS; the ingest normalises it,
# and ``ballcourt`` reads ``success``/``failed`` as "the build finished" (the
# ``ci`` flag clears) and ``in_progress``/``other`` as "still running". A build
# is never exclusive with a review (concepts.md §2), so this is a flag, not a
# ball.
BUILD_RESULT = frozenset({"success", "failed", "in_progress", "other"})
#: prd/104: how a push was learned. ``timeline`` = the source emitted an event
#: for it; ``snapshot`` = the head moved between two runs, so N pushes in that
#: window collapse into one observation.
OBSERVED = frozenset({"timeline", "snapshot"})

#: prd/75: what a comment *is*, orthogonal to ``comment_type`` (what a human
#: reviewer wants). CI output and administrative notes have no review want, a
#: bot-directed command is addressed to a tool, and a bot's own comment is not
#: human review. Only ``review`` may carry a ``comment_type``.
COMMENT_KIND = frozenset(
    {"review", "ci_notice", "ci_finding", "bot", "bot_request", "admin"}
)
#: Which comment in the thread produced its ``comment_type``: the opener (the
#: normal case) or the first human reply (a bot/CI thread whose only review
#: substance is the human answer).
LABEL_SOURCE = frozenset({"opener", "reply"})
#: The bot comment templates the corpus actually contains (prd/75).
CI_TEMPLATE = frozenset({"coverage", "qodana_clean", "qodana_issues", "unknown"})
ANCHOR_CLASS = frozenset({"file", "general"})
THREAD_STATE = frozenset({"open", "resolved"})
CHANGE = frozenset({"added", "removed", "reviewed"})
UN_APPROVE_CAUSE = frozenset({"push", "manual"})
MESSAGE_CLASS = frozenset({"feature", "fix", "refactor", "test", "docs", "chore", "merge", "revert", "wip", "other"})
OBJECT_STATE = frozenset({"open", "merged", "declined"})
# prd/02 "Bot vs human": deterministic, from a known account set (DC user type
# SERVICE plus configured CI/build slugs).
ACTOR_KIND = frozenset({"bot", "human"})
# prd/61: the *type* of a dated team annotation (a policy/process change). The
# kind is enumerated so the chart marker and its label stay renderable and
# testable; the optional ``note`` (first-party metadata, never scraped) is where
# the nuance lives. Not an event: annotations live in their own store table and
# never reach the classifier or the event log.
ANNOTATION_KINDS = frozenset({
    "review_sla",
    "wip_limit",
    "size_cap",
    "sentinel_added",
    "sentinel_rotation",
    "refinement_change",
    "other",
})
OBJECT_TYPES = frozenset(
    {"PR", "COMMIT", "TICKET", "PERSON", "PRREV", "THREAD", "EPIC", "STORY", "SPRINT"}
)
#: prd/86: where a ticket's ``actor`` came from. ``assignee`` when the ticket is
#: assigned, otherwise ``reporter`` -- so a view can render "owner" vs "reported
#: by" and can say *unassigned* instead of printing the reporter as the owner.
OWNER_KIND = frozenset({"assignee", "reporter"})
#: The class of a link, per **type and direction** (prd/87). A site orients a
#: type either way: Jira's ``Blocks`` outward is ``blocks``, but the probed
#: site's ``Depend`` outward is ``depends on`` -- i.e. ``blocked_by``. Mapping
#: per type alone would point the graph the wrong way, so the config carries an
#: ``outward/inward`` pair per type name and an unmapped type is ``other`` on
#: both sides (never a guessed dependency).
LINK_CLASS = frozenset({"blocks", "blocked_by", "relates", "duplicates", "clones", "other"})
#: Which side of the pair a link was reported from.
LINK_DIRECTION = frozenset({"out", "in"})
#: prd/86: which end of a ticket's target window a ``target_changed`` event is
#: about. One activity, not two: the closed vocabulary stays small and the
#: attribute says which end moved. The same two values key the natural key
#: (``changelog:<id>:start:<i>`` / ``:end:<i>``).
TARGET_FIELD = frozenset({"start", "end"})

# A commit hash: DC uses full 40-hex, abbreviated forms are still hashes.
HASH = re.compile(r"^[0-9a-f]{7,40}$")
# A keyed one-way digest of a branch ref (prd/22). The branch *name* never
# crosses the boundary -- a DC branch is ``DEL-101-add-login-form-validation``,
# i.e. the ticket summary in slug form, which prd/02 forbids (schema.sql has no
# branch column, and a summary is not a classification). What the stack DAG needs
# is only equality (``A.toRef == B.fromRef``), and a digest gives that without
# the name.
#
# 32 hex chars = 128 bits, and it is an HMAC over a per-tenant pepper held in the
# raw zone (``ingest.pepper``): a plain 64-bit hash of ``repo|branch`` is
# dictionary-recoverable from the store alone, because both inputs are in the
# clear there and a branch name is a slug of the ticket summary. The width alone
# is not the protection -- the key is.
REF_DIGEST = re.compile(r"^[0-9a-f]{32}$")
# A ticket key used as an *attribute* value (the epic link on a Story object).
# Ticket keys are explicitly allowed to cross (prd/02); this shape is the same
# default ``key_shape`` the store validates, and it can never hold prose.
KEY_TOKEN = re.compile(r"^[A-Z][A-Z0-9_]{0,9}-\d{1,6}$")
# A calendar date (``2026-09-11``), used for a Sprint's planned end. A date is a
# timestamp, not text: it is shape-validated like a hash, so it can never carry
# a summary or a comment.
DATE_TOKEN = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# A pseudonym (prd/02): two initials plus an optional collision suffix, or a
# synthetic actor. The *object* attributes ``assignee`` / ``reporter`` carry one,
# so the object bag needs the same shape the store's ``ACTOR_RE`` enforces.
# ``ingest.store`` re-exports this pattern as ``ACTOR_RE`` -- one source, so a
# stored pseudonym can never be shaped differently from an event's actor.
ACTOR_TOKEN = re.compile(
    r"^(?:[A-Z][a-z]?[A-Z][a-z]?\d*|system|CI|calendar|bot:[A-Za-z0-9_.-]+)$"
)
# A Jira issue-link *type* name (``Blocks``, ``Cloners``, a site's ``Depends on``).
# A link type is configuration, not scraped content, so it is kept verbatim --
# but it is still bounded (short, no newline, no leading/trailing space) and each
# character is a label character, never prose punctuation. Whitespace *inside* a
# name is allowed for this one value (see ``store.verify``'s attribute check).
LINK_TYPE_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._/&()+,'-]{0,63}$")
# A Jira field id (``duedate``, ``customfield_17803``): which field supplied a
# value. The scrape resolves a configured *name* to the site's id, so no name
# with a space reaches the store; this shape keeps that true.
FIELD_ID_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")
# A classifier version / model tag: one token, no whitespace (``mock-v1``,
# ``ollama-v1``, ``qwen3-30b-a3b:2507``). Shape-validated like a hash, so a
# well-meaning "notes" field can never be smuggled in next to a label.
CLASSIFIER_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:+-]{0,63}$")
# An event's natural key. Two sources, one shape: Bitbucket's
# ``project/repo#pr_id:natural`` (the natural part may contain colons:
# ``act:12:q``) and Jira's ``KEY:natural`` (``DEL-100:changelog:10190:status:0``).
# An identifier, never prose -- and never whitespace.
#
# It lives here, next to the other shapes, because both sides of the airgap need
# it: the scrape-side tests must be able to check it without importing the store
# (which would pull in DuckDB). ``ingest.store`` re-exports it.
EVENT_KEY_RE = (
    r"^(?:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#\d+:[A-Za-z0-9_.:+-]+"
    r"|[A-Z][A-Z0-9_]{0,9}-\d{1,6}:[A-Za-z0-9_.:+-]+)$"
)


class _NonNegativeInt:
    """Spec marker: an integer that cannot be negative (a line count, an index).

    ``bool`` is an ``int`` in python and a negative line count is nonsense, so
    both are rejected -- otherwise ``--verify`` would happily accept a store
    whose ``lines_added`` is ``True``.
    """

    __name__ = "non-negative int"

    def __repr__(self) -> str:  # pragma: no cover - diagnostics only
        return "<non-negative int>"


COUNT = _NonNegativeInt()


class _Links:
    """Spec marker: a list of link entries (``links_out`` / ``links_in``).

    ``prd/87`` stores the current dependency set on the ticket, so the object bag
    holds a *list of dicts* rather than a scalar. It is still a closed shape:
    every entry has exactly ``class`` (``LINK_CLASS``), ``type`` (the verbatim Jira
    type name), ``type_id`` (Jira's numeric id) and ``other`` (the other ticket's
    key). Anything else is a reducer bug, and ``--verify`` must reject it rather
    than serve it.
    """

    __name__ = "link list"

    def __repr__(self) -> str:  # pragma: no cover - diagnostics only
        return "<link list>"


LINKS = _Links()


class _DateOrNull:
    """Spec marker: an ISO date string or ``None`` (a cleared target date).

    ``target_changed`` carries ``field`` (``start`` | ``end``) and ``from`` /
    ``to``; ``to: null`` is the fact that the target was *cleared*, which is
    different from "no event" (prd/86).
    """

    __name__ = "date or null"

    def __repr__(self) -> str:  # pragma: no cover - diagnostics only
        return "<date or null>"


DATE_OR_NULL = _DateOrNull()

# attribute name -> allowed string values, or a python type for scalars.
ATTRIBUTE_SPEC: dict[str, Any] = {
    "phase": QUESTION_PHASE,
    "severity": SEVERITY,
    "push_class": PUSH_CLASS,
    "result": BUILD_RESULT,
    "anchor_class": ANCHOR_CLASS,
    "thread_state": THREAD_STATE,
    "answer_source": ANSWER_SOURCE,
    "change": CHANGE,
    "cause": UN_APPROVE_CAUSE,
    # prd/104 §8.7: who dismissed the review and which review it was. A
    # dismissal's ``actor`` is the dismisser on both forges, but naming it keeps
    # "the approver who lost it" and "the maintainer who removed it" from
    # sharing one column by implication (review F9).
    "dismissed_by": ACTOR_TOKEN,
    "dismissed_review": COUNT,
    "message_class": MESSAGE_CLASS,
    "state": OBJECT_STATE,
    "actor_kind": ACTOR_KIND,
    "sentinel": bool,
    "stacked": bool,
    # prd/76: a ``comment_added`` event for a nested reply, not the thread's
    # opener. ``reply_index`` is its 1-based position in the thread and
    # ``parent_comment_id`` is the comment it hangs under. The opener carries
    # no ``reply`` attribute (absent reads as false), so every pre-prd/76 store
    # keeps its exact meaning.
    "reply": bool,
    "reply_index": COUNT,
    "parent_comment_id": COUNT,
    "approvals_lost": bool,
    "commits_added": int,
    "commits_removed": int,
    "review_rounds": int,
    "replies": int,
    "push_index": int,
    # prd/104: a PR left or entered draft. ``draft: false`` is what makes a PR
    # reviewable, which is the ``reviewable_since`` half of "time to first
    # review" that the DC vocabulary could not express.
    "draft": bool,
    # prd/104: a push that the source reported as an event (a force push) rather
    # than one inferred by diffing heads between runs. The distinction is the
    # fidelity label: ``timeline`` is exact, ``snapshot`` is as good as the
    # scrape cadence.
    "observed": OBSERVED,
    # -- jira-side (Story/Epic/Sprint, prd/03/04) ------------------------------
    # A status transition, both ends projected onto STATUS_STAGE (prd/29).
    "from_status": STATUS_STAGE,
    "to_status": STATUS_STAGE,
    # Which sprint a ``sprint_added`` / ``sprint_removed`` event is about. The
    # SPRINT object id is on the event's object set; the id here saves a join.
    "sprint_id": COUNT,
    # ``sprint_added`` that Jira never recorded as a change: the issue was in
    # the sprint from its start (membership-at-start vs added-later, prd/04).
    "at_start": bool,
    # ``pointed``: the new estimate, in whole points.
    "points": COUNT,
    # ``worklogged``: the logged amount, and the ``created - started`` gap that
    # is the worklog-noise signal (prd/04).
    "time_spent_seconds": COUNT,
    "log_delay_seconds": COUNT,
    "log_delay_bucket": LOG_DELAY_BUCKET,
    # -- prd/86: the target window moved ---------------------------------------
    # Which end moved ("start" | "end"), and both dates: an ISO date or null (a
    # cleared target is a fact, and different from "no event").
    "field": TARGET_FIELD,
    "from": DATE_OR_NULL,
    "to": DATE_OR_NULL,
    # -- prd/87: an issue link appeared or disappeared -------------------------
    # ``link_class`` is the closed class, ``link_type`` the verbatim Jira type
    # name (configuration, not content), ``link_type_id`` Jira's numeric id (it
    # survives a rename), ``direction`` which side of the pair reported the link
    # and ``other_key`` the other ticket. A link event is one *canonical pair*,
    # so the same dependency is never counted twice.
    "link_class": LINK_CLASS,
    "link_type": LINK_TYPE_TOKEN,
    "link_type_id": COUNT,
    "direction": LINK_DIRECTION,
    "other_key": KEY_TOKEN,
}

# Object attributes live in ``objects.attributes`` (JSON). Same rule: closed
# values only, no free text.
OBJECT_ATTRIBUTE_SPEC: dict[str, Any] = {
    "actor_kind": ACTOR_KIND,
    "push_index": int,
    "push_class": PUSH_CLASS,
    "commits_added": int,
    "commits_removed": int,
    "severity": SEVERITY,
    "anchor_class": ANCHOR_CLASS,
    # prd/75: what the thread is (review / CI / bot / admin), who produced its
    # review label, and the deterministic CI facts a notice or finding carries.
    "comment_kind": COMMENT_KIND,
    "label_source": LABEL_SOURCE,
    "ci_template": CI_TEMPLATE,
    "ci_issues": COUNT,
    "coverage_min": COUNT,
    "coverage_zero": bool,
    # prd/16: the text classifier's projection of a review thread. Both are
    # closed labels; ``classifier_version`` records *which* classifier produced
    # them so a re-classification is replayable (prd/02, data lifecycle).
    "comment_type": COMMENT_TYPE,
    "thread_outcome": THREAD_OUTCOME,
    "classifier_version": CLASSIFIER_TOKEN,
    # prd/16 "replayable labels": the deterministic half of ``thread_outcome``
    # (resolved + did the diff move at the anchor + did the commenter resolve
    # it). With these on the THREAD, a label patch can re-derive the outcome
    # from a re-classified intent without the source. ``anchor_changed`` is
    # absent when the diff was unknown (REST-only scrape).
    "anchor_changed": bool,
    "resolver_is_commenter": bool,
    "merge_commit": HASH,
    # prd/22 "stacked-PR cascade": the PR's source and target refs as keyed
    # one-way digests. Equal digests mean "same branch", so ``A.target_ref ==
    # B.source_ref`` is the stack edge -- the branch name itself is never stored
    # (prd/02; it is the ticket summary in slug form). Absent when the source
    # payload carried no ``fromRef``/``toRef`` display id, which the analysis
    # reads as "stack depth unknown", never as depth 0.
    "source_ref": REF_DIGEST,
    "target_ref": REF_DIGEST,
    # prd/104 §8.6: an object fact observed between two reads rather than dated
    # by the forge. A thread resolution has no timestamp in the API, so its
    # ``closed_at`` is the observation instant and this says so -- the same
    # label a ``pr_pushed`` carries when the head moved between runs.
    "observed": OBSERVED,
    # prd/104 §8.7: who dismissed the review, and which review it was. The
    # event's ``actor`` is the dismisser too, but on a forge where that is an
    # administrator action the approver who lost it is a different person, so
    # the column is named rather than inferred (review F9).
    "dismissed_by": ACTOR_TOKEN,
    "dismissed_review": COUNT,
    # prd/16 "PR diff size": ``git diff --numstat <target>...<head>`` totals on
    # the PR's final head. Integers only; both absent when the diff could not be
    # computed (the analysis layer reads that as "pending", never as zero).
    "lines_added": COUNT,
    "lines_removed": COUNT,
    # -- jira-side object attributes -------------------------------------------
    # The deterministic projection of an epic/story summary (never the summary).
    "summary_class": SUMMARY_CLASS,
    # The same projection of a sprint goal (prd/03: Sprint.goal-class).
    "goal_class": SUMMARY_CLASS,
    # A Story's epic link, as the epic's ticket key (keys may cross, prd/02).
    "epic_key": KEY_TOKEN,
    # A Story's current estimate, in whole points (absent = unestimated).
    "points": COUNT,
    # A Sprint's planned end; ``closed_at`` carries the actual completion.
    "end_date": DATE_TOKEN,
    # prd/70 F-16: the sprint's own number, parsed from its Jira name at scrape
    # time because the name text is never kept (prd/02). ``SPRINT:DEMO#4392``
    # may carry ``sprint_no: 352``, so every surface can say `S352`; a store
    # scraped before this attribute existed simply has no number.
    "sprint_no": COUNT,
    # -- prd/86: the target window and who owns the ticket ---------------------
    # ``target_start`` / ``target_end`` are ISO dates (``YYYY-MM-DD``), each
    # absent when Jira has none -- never ``null``, never an invented end-of-day
    # time, and independent of each other (a start with no end is a valid plan).
    # ``target_*_field`` says which field supplied that date. ``assignee`` /
    # ``reporter`` are separate pseudonyms (each absent when the ticket has none)
    # and ``owner_kind`` says which one the object's ``actor`` came from.
    "target_start": DATE_TOKEN,
    "target_end": DATE_TOKEN,
    "target_start_field": FIELD_ID_TOKEN,
    "target_end_field": FIELD_ID_TOKEN,
    "assignee": ACTOR_TOKEN,
    "reporter": ACTOR_TOKEN,
    "owner_kind": OWNER_KIND,
    # -- prd/87: the current dependency set ------------------------------------
    # Both directions are materialised at write time so a page reads one object:
    # ``links_out`` on A, ``links_in`` on B. The history lives in
    # ``link_added`` / ``link_removed`` events, one canonical pair per link.
    "links_out": LINKS,
    "links_in": LINKS,
}

# Bitbucket DC activity action -> activity vocabulary (PRD 02).
#
# The keys are the *real* DC 9.x action names, verified against a DC 9.4.18
# instance (``/rest/api/1.0/.../pull-requests/{id}/activities``): there is no
# ``REVIEWER_UPDATED`` action -- DC emits ``UPDATED`` with ``addedReviewers`` /
# ``removedReviewers``. ``REVIEWED`` is a reviewer completing their review.
PR_ACTIVITY_MAP = {
    "OPENED": "pr_opened",
    "RESCOPED": "pr_pushed",
    "COMMENTED": "comment_added",
    "APPROVED": "pr_approved",
    "UNAPPROVED": "pr_unapproved",
    "NEEDS_WORK": "pr_needs_work",
    "MERGED": "pr_merged",
    "DECLINED": "pr_declined",
    "UPDATED": "reviewer_changed",
    "REVIEWED": "reviewer_changed",
    # A commit's CI build (the DC build-status resource, normalised by the
    # scrape): sets/clears the prd/40 ``ci`` flag. Kept in the map so a forge
    # that reports it inline is mapped, never ignored as an unknown action.
    "BUILD_STATUS": "build_status",
}


class TaxonomyError(ValueError):
    """Raised when a classifier tries to emit a value outside the closed sets."""


def check_activity(activity: str) -> str:
    if activity not in ACTIVITIES:
        raise TaxonomyError(f"activity outside closed vocabulary: {activity!r}")
    return activity


def check_attributes(attrs: dict[str, Any]) -> dict[str, Any]:
    """Validate an event's attribute bag; raises :class:`TaxonomyError` on any
    unknown key or non-enumerated value. Never widens, never stringifies."""
    return _check_spec(attrs, ATTRIBUTE_SPEC, "attribute")


def check_object_attributes(attrs: dict[str, Any]) -> dict[str, Any]:
    """Validate an object's attribute bag (``objects.attributes``)."""
    return _check_spec(attrs, OBJECT_ATTRIBUTE_SPEC, "object attribute")


def _check_spec(attrs: dict[str, Any], spec_map: dict[str, Any], label: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in attrs.items():
        spec = spec_map.get(key)
        if spec is None:
            raise TaxonomyError(f"{label} outside closed vocabulary: {key!r}")
        if isinstance(spec, frozenset):
            if value not in spec:
                raise TaxonomyError(f"{label} {key!r} value outside closed vocabulary: {value!r}")
        elif isinstance(spec, re.Pattern):
            if not isinstance(value, str) or not spec.fullmatch(value):
                raise TaxonomyError(f"{label} {key!r} must match {spec.pattern!r}, got {value!r}")
        elif spec is COUNT:
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise TaxonomyError(
                    f"{label} {key!r} must be a non-negative int, got {value!r}"
                )
        elif spec is DATE_OR_NULL:
            if value is None:
                pass
            elif not isinstance(value, str) or not DATE_TOKEN.fullmatch(value):
                raise TaxonomyError(
                    f"{label} {key!r} must be a YYYY-MM-DD date or null, got {value!r}"
                )
        elif spec is LINKS:
            value = check_links(value, label, key)
        elif isinstance(spec, type):
            # bool is a subclass of int in python; keep them strictly apart.
            if spec is int and isinstance(value, bool):
                raise TaxonomyError(f"{label} {key!r} must be int, not bool")
            if not isinstance(value, spec):
                raise TaxonomyError(f"{label} {key!r} must be {spec.__name__}, got {type(value).__name__}")
        out[key] = value
    return out


def check_links(value: Any, label: str = "object attribute", key: str = "links") -> list[dict]:
    """Validate one ``links_out`` / ``links_in`` list (prd/87).

    Every entry must be exactly ``{class, type, type_id, other}`` with a closed
    class, a verbatim-but-bounded type name, Jira's numeric type id and a
    key-shaped other ticket. A list is normalised to plain dicts (a tuple or a
    JSON round-trip reads the same), so the store and the API see one shape.
    """
    if not isinstance(value, (list, tuple)):
        raise TaxonomyError(f"{label} {key!r} must be a list, got {type(value).__name__}")
    out: list[dict] = []
    for entry in value:
        if not isinstance(entry, dict):
            raise TaxonomyError(f"{label} {key!r} entry must be a dict, got {type(entry).__name__}")
        extra = set(entry) - {"class", "type", "type_id", "other"}
        if extra:
            raise TaxonomyError(f"{label} {key!r} entry has unknown keys: {sorted(extra)}")
        link_class = entry.get("class")
        if link_class not in LINK_CLASS:
            raise TaxonomyError(
                f"{label} {key!r} entry class outside {sorted(LINK_CLASS)}: {link_class!r}"
            )
        link_type = entry.get("type")
        if not isinstance(link_type, str) or not LINK_TYPE_TOKEN.fullmatch(link_type):
            raise TaxonomyError(
                f"{label} {key!r} entry type must match {LINK_TYPE_TOKEN.pattern!r},"
                f" got {link_type!r}"
            )
        type_id = entry.get("type_id")
        if isinstance(type_id, bool) or not isinstance(type_id, int) or type_id < 0:
            raise TaxonomyError(
                f"{label} {key!r} entry type_id must be a non-negative int, got {type_id!r}"
            )
        other = entry.get("other")
        if not isinstance(other, str) or not KEY_TOKEN.fullmatch(other):
            raise TaxonomyError(
                f"{label} {key!r} entry other must be a ticket key, got {other!r}"
            )
        out.append(
            {"class": link_class, "type": link_type, "type_id": type_id, "other": other}
        )
    return out


def check_message_class(value: str) -> str:
    if value not in MESSAGE_CLASS:
        return "other"
    return value


def normalize_stage(value: Any) -> str:
    """A status label from any store generation -> a stage (prd/29).

    A stage passes through unchanged, legacy ``todo`` becomes ``backlog``, and
    anything unrecognised is ``other`` -- never the value itself, so a stray
    free-text label can never become a dimension an analysis groups on. Old
    stores are read through this, which is why a pre-prd/29 ``todo`` row still
    decomposes (as ``backlog``) without a re-scrape.
    """
    text = str(value or "").strip()
    if text in STATUS_STAGE:
        return text
    return LEGACY_STATUS_STAGE.get(text, "other")
