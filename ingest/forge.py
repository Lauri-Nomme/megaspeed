"""The forge-neutral activity contract, and the Data Center adapter (prd/104 §1).

The reducer used to dispatch on Bitbucket Data Center's ``activity.action``
vocabulary. That made the last layer before the store forge-shaped: the store
itself is already neutral (``pr_opened``, ``pr_pushed``, ``reviewer_changed``,
…), and so are the questions the analysis asks. This module moves the boundary
one step out:

* :class:`Activity` is *what happened*, in a closed vocabulary (:data:`KINDS`) —
  ``kind``, ``at``, ``actor``, ``natural``, ``payload`` — plus the source record
  it came from (``raw``), because the reducer hashes that record as the event's
  ``content_hash`` and a couple of raw-zone consumers need the source's own id.
* :func:`dc_activities` is the Data Center adapter: it turns one PR's ordered
  activity stream into ``list[Activity]``, reproducing the pre-contract
  dispatch decisions exactly, including DC's quirks (a reviewer-roster change
  and a rescope can arrive as the same ``UPDATED`` action; an ``UNAPPROVED``
  is attributed to a push only if one preceded it since the last approval).

Phase 0 (prd/104) is this module plus the reducer's re-dispatch. Parity is
*proved* by ``tests/test_ingest_parity.py`` against bundles frozen from the
pre-refactor code — not asserted here. A GitHub adapter (phase 1) writes the
same records; nothing in it may need a new ``kind``.

``natural`` is the event-key fragment the reducer appends to
``<repo>#<id>:``. It keeps the pre-contract shape inside a source
(``act:<activity id>``) so stored keys stay continuous, and it is namespaced
per forge (``gh:…`` for GitHub, §4) so two forges can never mint the same key.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Iterable, Mapping

from .timeutil import to_naive_utc

#: The closed activity vocabulary (prd/104 §1). A label that is not here is a
#: taxonomy task, never a free-text fallback: adapters map, they do not invent.
KINDS: frozenset[str] = frozenset(
    {
        "opened",
        "pushed",
        "commented",
        "approved",
        "approval_lost",
        "changes_requested",
        "review_requested",
        "review_unrequested",
        "review_submitted",
        "merged",
        "declined",
        "reopened",
        "drafted",
        "ready",
        "build",
    }
)


class ForgeError(RuntimeError):
    """A contract violation an adapter (or a caller) must not be able to hide.

    The reducer's input is the one place a mistake is cheap to make and
    expensive to notice: an empty activity list still writes a PR object, still
    passes ``--verify``, and still advances the per-PR cursor over a PR with no
    history (review F1). So the two things that used to fail quietly -- a
    non-DC dict list and a payload missing a key the reducer would default --
    raise this instead.
    """


#: What each kind's payload must carry, at minimum. "Present" is the
#: requirement, not "non-empty": a target-only push has no new source head
#: (``new: None``) and a comment with no id is still a comment (``thread:
#: None``) -- but a *missing* key means the adapter and the reducer disagree
#: about what the activity is, and every default the reducer applies is a
#: silent change of meaning (review F4).
REQUIRED_KEYS: dict[str, tuple[str, ...]] = {
    "pushed": ("old", "new", "push_class", "observed"),
    "commented": ("thread", "anchor_class", "body", "resolved"),
    "approval_lost": ("cause",),
    "merged": ("commit",),
    "build": ("commit", "result"),
    "review_submitted": ("state",),
}


@dataclass(frozen=True)
class Activity:
    """One thing that happened on a PR, in a forge-neutral vocabulary.

    ``payload`` carries what the reducer (and, later, the analysis) needs about
    *this* activity; its keys are documented per ``kind`` in the adapter that
    produced it. It is a plain mapping on purpose: the vocabulary is closed,
    the payload is a description, and a schema object here would buy ceremony
    without catching a mis-mapping the parity goldens do not already catch.

    ``raw`` is the source record. Two consumers keep it: ``content_hash`` (the
    event row's digest, so an unchanged PR is not rewritten) and
    :attr:`source_id` (the classifier trace, which ``ingest.relabel`` joins
    back to ``…:act:<id>:q``).
    """

    kind: str
    at: datetime
    actor: Mapping[str, Any] | None = None
    natural: str = ""
    payload: Mapping[str, Any] = field(default_factory=dict)
    raw: Any = None

    def __post_init__(self) -> None:
        if self.kind not in KINDS:
            raise ValueError(f"unknown activity kind {self.kind!r} (closed vocabulary)")
        if not isinstance(self.payload, Mapping):
            raise ForgeError(
                f"{self.kind} activity payload must be a mapping, got"
                f" {type(self.payload).__name__}"
            )
        missing = [key for key in REQUIRED_KEYS.get(self.kind, ()) if key not in self.payload]
        if missing:
            raise ForgeError(
                f"{self.kind} activity is missing payload key(s) {missing}:"
                f" got {sorted(self.payload)}"
            )
        if self.kind in ("review_requested", "review_unrequested") and not (
            "person" in self.payload or "team" in self.payload
        ):
            raise ForgeError(
                f"{self.kind} activity names neither a person nor a team"
            )

    @property
    def source_id(self) -> Any:
        """The source's own record id, when the source has one.

        Bitbucket DC activity ids are integers; a GitHub adapter puts the
        immutable id it synthesized the natural key from. ``None`` when the
        source record carries no id (the raw zone's trace then has none).
        """
        return self.raw.get("id") if isinstance(self.raw, Mapping) else None


# --------------------------------------------------------------------------- #
# the Data Center adapter
# --------------------------------------------------------------------------- #
def dc_activities(
    pr,
    activities: Iterable[dict] | None = None,
    *,
    fallback: datetime | None = None,
    report: dict[str, int] | None = None,
) -> list[Activity]:
    """One DC PR's activity stream -> the neutral list, in DC's order.

    ``activities`` defaults to ``pr.activities``. The list is ordered exactly as
    the pre-contract reducer ordered it — ``(createdDate, id)`` — because that
    order *is* semantics here: the approval bookkeeping below and the
    ``push_index`` the reducer counts both read it.

    ``fallback`` dates an activity the source did not date; the PR's own
    ``createdDate`` wins over it, mirroring the reducer's old
    ``_ts(activity.createdDate, pr.createdDate or as_of)``.

    Quirks reproduced on purpose (each is a decision the old reducer made, and
    the parity goldens pin it):

    * ``UPDATED`` is two different things. With ``addedReviewers`` /
      ``removedReviewers`` it is a roster change and emits **one activity per
      person**, in field order, each with its own natural id (``…:added0``) —
      a real forge reports those per person anyway. With no roster change but a
      moved head (``previousFromHash -> fromHash``, ``previousToHash ->
      toHash``) it is a push. With neither, it is not an activity at all.
    * ``UNAPPROVED`` carries ``cause``: ``push`` when a push was seen since the
      last approval, else ``manual``. That is the old ``pushed_since`` flag,
      and it lives *here* now — it is a property of the source's stream, not of
      the event log.
    * ``pushed`` carries ``observed``: ``timeline`` when the forge's own stream
      reported the push (every DC push is), ``snapshot`` when it is a head move
      seen between runs and only the new sha is known.
    * ``COMMENTED`` with an ``UPDATED`` ``commentAction`` is an edit or a
      thread-state update: it stays in the list (it resolves threads) but the
      reducer emits no dialogue for it. A deleted comment is dropped entirely.

    ``report``, when given, is filled with the DC **action** counts this call
    saw, including the ones it dropped. The reducer's own counter is keyed by
    neutral kind, so an unknown action used to disappear from the run report
    entirely (review F6); this is the raw view beside it.

    A **partial stream** (a slice of a PR's activities) restarts the ``cause``
    bookkeeping below, so a caller that emits a slice must compute an
    unapproval's ``cause`` itself -- the reducer prefers the payload's value.
    """
    source = pr.activities if activities is None else activities
    ordered = sorted(source, key=lambda a: (a.get("createdDate") or 0, a.get("id") or 0))
    fallback = _instant(pr.pr.get("createdDate"), fallback)
    out: list[Activity] = []
    pushed_since = False
    for index, raw in enumerate(ordered):
        raw = raw or {}
        action = str(raw.get("action") or "")
        if report is not None:
            report[action] = report.get(action, 0) + 1
        at = _instant(raw.get("createdDate"), fallback)
        if at is None:
            raise ValueError(
                f"DC activity {raw.get('id')!r} has no createdDate and the PR has none"
            )
        natural = f"act:{raw.get('id') or index}"
        user = raw.get("user") or None

        if action == "OPENED":
            out.append(Activity("opened", at, user, natural, {}, raw))
        elif action == "RESCOPED":
            out.append(Activity("pushed", at, user, natural, _push_payload(raw), raw))
            pushed_since = True
        elif action == "COMMENTED":
            if raw.get("commentAction") not in (None, "ADDED", "UPDATED"):
                continue  # a deleted comment is neither dialogue nor history
            out.append(
                Activity("commented", at, user, natural, _comment_payload(raw, at), raw)
            )
        elif action == "APPROVED":
            out.append(Activity("approved", at, user, natural, {}, raw))
            pushed_since = False
        elif action == "UNAPPROVED":
            out.append(
                Activity(
                    "approval_lost",
                    at,
                    user,
                    natural,
                    {
                        "cause": "push" if pushed_since else "manual",
                        "review": raw.get("comment") or {},
                    },
                    raw,
                )
            )
            pushed_since = False
        elif action == "NEEDS_WORK":
            out.append(Activity("changes_requested", at, user, natural, {}, raw))
        elif action == "UPDATED":
            roster = _roster_activities(raw, at, user, natural)
            if roster:
                out.extend(roster)
            elif _has_rescope(raw):
                out.append(Activity("pushed", at, user, natural, _push_payload(raw), raw))
                pushed_since = True
        elif action == "REVIEWED":
            # DC has no approve/request-change state on REVIEWED: those are
            # their own activities (APPROVED / NEEDS_WORK). "reviewed" is the
            # honest label for "a reviewer finished", and the reducer's body
            # does not read it today.
            out.append(
                Activity("review_submitted", at, user, natural, {"state": "reviewed"}, raw)
            )
        elif action == "MERGED":
            out.append(
                Activity(
                    "merged",
                    at,
                    user,
                    natural,
                    {"commit": raw.get("commit") or {}, "merger": user},
                    raw,
                )
            )
        elif action == "DECLINED":
            out.append(Activity("declined", at, user, natural, {}, raw))
        elif action == "BUILD_STATUS":
            out.append(Activity("build", at, user, natural, _build_payload(raw), raw))
        # Every other action is ignored: the vocabulary is closed, so an unknown
        # label is a taxonomy task, never a free-text fallback. This includes
        # DC's non-PR activities, which the scrape never fetches anyway.
    return out


def as_activities(
    pr,
    activities: Iterable[Activity | dict],
    *,
    fallback: datetime | None = None,
) -> list[Activity]:
    """Coerce a reducer input to ``list[Activity]``.

    The scrape and the probe hand the reducer activities. Two kinds of caller
    still hand it a PR's raw DC dicts: the read-only probe's bypass path and
    the reducer's own shape tests, which are the corpus that pins DC 9.x
    payload shapes. Routing those through the DC adapter — once, here — is what
    keeps that corpus usable without teaching the reducer to parse DC again.

    A list is treated as one source or the other, never mixed: mixing would
    mean two adapters in one PR's history. Neither case is guessed at (review
    F1) — a GitHub-shaped dict is **not** a DC activity, and passing one used to
    yield an empty history rather than an error:

    * anything that is not an ``Activity`` must be a mapping with an ``action``
      key (a DC activity), or :class:`ForgeError` says what arrived;
    * a mixed list raises the same error instead of an ``AttributeError`` out of
      a sort key.

    **Order is enforced, not trusted** (review F3). The reducer used to sort
    every call; it no longer does, and order is semantics (``push_index`` and
    therefore the ``PRREV`` id, ``rounds``, a thread's first-created /
    last-resolved). An activity list is sorted by ``(at, natural)`` here, which
    is deterministic and idempotent, so a producer may not rely on insertion
    order.
    """
    items = list(activities or ())
    if all(isinstance(item, Activity) for item in items):
        return sorted(items, key=lambda activity: (activity.at, activity.natural))
    if any(isinstance(item, Activity) for item in items):
        raise ForgeError(
            "mixed activity list: an Activity and a raw record in one PR's history"
            f" ({[type(item).__name__ for item in items]})"
        )
    for item in items:
        if not isinstance(item, Mapping) or "action" not in item:
            raise ForgeError(
                "not a DC activity: the reducer takes Activity objects, or raw"
                " Bitbucket DC dicts (a mapping with an 'action' key); got"
                f" {type(item).__name__} {item!r}"[:300]
            )
    return dc_activities(pr, items, fallback=fallback)


# -- payload shapes, per DC action ----------------------------------------- #
def _push_payload(raw: dict) -> dict:
    """``pushed``: the moved heads, the classifier's label, the commits.

    ``old``/``new`` are the *source* branch's heads before and after (DC's
    ``previousFromHash -> fromHash``); ``target`` is the destination head, which
    can move on its own and is still a push (the fixture models that). One DC
    activity can therefore be a target-only move.
    """
    added = (raw.get("added") or {}).get("commits") or []
    removed = (raw.get("removed") or {}).get("commits") or []
    patch = raw.get("megaspeedPatchId") or {}
    return {
        "old": raw.get("previousFromHash"),
        "new": raw.get("fromHash"),
        "target": raw.get("toHash"),
        # How the push is known: ``timeline`` = the forge's own event stream
        # reported it (DC ``RESCOPED``, GitHub ``head_ref_force_pushed``);
        # ``snapshot`` = a head change observed between runs, which cannot say
        # how many pushes it hides (prd/104 §3).
        "observed": "timeline",
        # prd/104 §3: how the push is known. DC reports each push itself, so
        # every DC push is ``timeline``; a head move observed between two runs
        # (a forge with no push stream) is ``snapshot``.
        "observed": "timeline",
        "push_class": patch.get("push_class") or "other",
        "commits_added": list(added),
        "commits_removed": list(removed),
    }


def _comment_payload(raw: dict, at: datetime) -> dict:
    """``commented``: the thread, its anchor, its state, and its replies.

    ``replies`` and ``resolver`` stay source records: the reply helpers are
    shared with ``ingest.backfill`` (``backfill-replies`` re-reads a DC capture
    directly), and neutralising them is phase 2 work, not a dispatch rename.
    ``edited`` is DC's ``commentAction == "UPDATED"``: an edit or a
    thread-state update, which may resolve a thread but is not new dialogue.
    """
    comment = raw.get("comment") or {}
    # Real DC 9.x puts the anchor on the *activity* (``commentAnchor``), not
    # inside the comment; both shapes are accepted.
    anchor = raw.get("commentAnchor") or comment.get("anchor")
    resolved = bool(comment.get("threadResolved")) or str(
        comment.get("state") or "OPEN"
    ).upper() != "OPEN"
    change = raw.get("megaspeedThreadChange") or {}
    return {
        "thread": comment.get("id"),
        "anchor": anchor or None,
        "anchor_class": "file" if anchor else "general",
        "body": comment.get("text"),
        "reply_to": None,
        "severity": (
            "mandatory"
            if str(comment.get("severity") or "").upper() == "BLOCKER"
            else "suggestion"
        ),
        "resolved": resolved,
        "resolved_at": (_instant(comment.get("resolvedDate")) or at) if resolved else None,
        "resolver": comment.get("resolver") if resolved else None,
        "replies": list(comment.get("comments") or []),
        "edited": raw.get("commentAction") == "UPDATED",
        # The scrape's git cache diffed the anchor path between this comment and
        # the next push (prd/16). ``None`` = the diff was unknown.
        "anchor_changed": change.get("changed") if change else None,
    }


def _build_payload(raw: dict) -> dict:
    """``build``: the commit, the raw result, and the record that was hashed."""
    commit = raw.get("commit") or {}
    # DC reports CI on its own resource; the scrape turns those records into
    # ``pr.build_statuses``. An inline BUILD_STATUS activity is the other shape,
    # and it nests the record under ``buildStatus`` (or ``build``).
    record = raw.get("buildStatus") or raw.get("build")
    record = record if isinstance(record, dict) else raw
    return {
        "commit": str(commit.get("id") or record.get("commitId") or ""),
        # The raw forge state: the reducer owns the closed-result mapping
        # (``build_result``) so every adapter's vocabulary lands in one place.
        "result": record.get("state") or record.get("result") or record.get("status"),
        "record": record,
    }


def _roster_activities(
    raw: dict, at: datetime, user: Mapping[str, Any] | None, natural: str
) -> list[Activity]:
    """One activity per person a roster change added or removed."""
    out: list[Activity] = []
    for change, field_name in (("added", "addedReviewers"), ("removed", "removedReviewers")):
        kind = "review_requested" if change == "added" else "review_unrequested"
        for offset, person in enumerate(raw.get(field_name) or []):
            out.append(
                Activity(
                    kind,
                    at,
                    user,
                    f"{natural}:{change}{offset}",
                    {"person": person, "team": None},
                    raw,
                )
            )
    return out


def _has_rescope(activity: dict) -> bool:
    """True when the activity reports a moved source/target head.

    DC's RESCOPED shape is ``previousFromHash -> fromHash`` (source) and
    ``previousToHash -> toHash`` (target). A reviewer-only UPDATED carries
    none of these.
    """
    previous_from = activity.get("previousFromHash")
    new_from = activity.get("fromHash")
    if previous_from and new_from:
        return previous_from != new_from
    previous_to = activity.get("previousToHash")
    new_to = activity.get("toHash")
    if previous_to and new_to:
        return previous_to != new_to
    return bool(new_from and new_to)


def _instant(value: Any, default: datetime | None = None) -> datetime | None:
    """``epoch-ms | ISO-8601 | datetime | None`` -> naive UTC, or ``default``."""
    if value in (None, "", 0):
        return default
    return to_naive_utc(value)


# --------------------------------------------------------------------------- #
# the GitHub adapter
# --------------------------------------------------------------------------- #
#: Timeline item types the adapter turns into activities. Requested explicitly
#: (prd/104 open question 5) so a new forge event type cannot silently change
#: what a run costs or what it emits.
GITHUB_TIMELINE_TYPES: tuple[str, ...] = (
    "REVIEW_REQUESTED_EVENT",
    "REVIEW_REQUEST_REMOVED_EVENT",
    "REVIEW_DISMISSED_EVENT",
    "MERGED_EVENT",
    "CLOSED_EVENT",
    "REOPENED_EVENT",
    "READY_FOR_REVIEW_EVENT",
    "CONVERTED_TO_DRAFT_EVENT",
    "HEAD_REF_FORCE_PUSHED_EVENT",
    # Read for the run report (the branch is gone / back), never emitted: the
    # closed vocabulary has no home for it and the PR's state already says so.
    "HEAD_REF_DELETED_EVENT",
    "HEAD_REF_RESTORED_EVENT",
)

#: Timeline types the adapter reads but deliberately does not map. A count per
#: type lands in the run report's ``not_mapped`` so a forge addition is visible
#: instead of silent.
GITHUB_NOT_MAPPED: tuple[str, ...] = (
    "HeadRefDeletedEvent",
    "HeadRefRestoredEvent",
    "PullRequestReview",  # the reviews connection is the one source per kind
    "Commented",
    "Committed",
)

#: The GraphQL ``__typename`` a ``timelineItems`` selection returns for each
#: requested item type (the enum name and the node type differ).
_TIMELINE_TYPENAMES = {
    "REVIEW_REQUESTED_EVENT": "ReviewRequestedEvent",
    "REVIEW_REQUEST_REMOVED_EVENT": "ReviewRequestRemovedEvent",
    "REVIEW_DISMISSED_EVENT": "ReviewDismissedEvent",
    "MERGED_EVENT": "MergedEvent",
    "CLOSED_EVENT": "ClosedEvent",
    "REOPENED_EVENT": "ReopenedEvent",
    "READY_FOR_REVIEW_EVENT": "ReadyForReviewEvent",
    "CONVERTED_TO_DRAFT_EVENT": "ConvertedToDraftEvent",
    "HEAD_REF_FORCE_PUSHED_EVENT": "HeadRefForcePushedEvent",
    "HEAD_REF_DELETED_EVENT": "HeadRefDeletedEvent",
    "HEAD_REF_RESTORED_EVENT": "HeadRefRestoredEvent",
}

#: A check run / commit status conclusion -> the closed ``BUILD_RESULT`` set.
#: GitHub has conclusion names the reducer's generic normaliser does not know
#: (``timed_out``, ``action_required``, ``neutral``), so the projection is made
#: here, once, and the reducer keeps owning the closed set.
_GITHUB_BUILD_RESULT = {
    "success": "success",
    "failure": "failed",
    "timed_out": "failed",
    "action_required": "failed",
    "error": "failed",
    "cancelled": "other",
    "neutral": "other",
    "skipped": "other",
    "stale": "other",
    "pending": "in_progress",
    "queued": "in_progress",
    "in_progress": "in_progress",
    "waiting": "in_progress",
    "requested": "in_progress",
}


def github_activities(
    pr_state: Mapping[str, Any] | None,
    payloads: Mapping[str, Any],
) -> list[Activity]:
    """One PR's GitHub read -> the neutral activity list, in time order.

    Mirrors :func:`dc_activities`: the reducer never sees a ``__typename``, a
    ``databaseId`` or a check-run conclusion. ``pr_state`` is the per-PR state
    this PR is read against (``head`` = the head we last saw, ``cutoff`` = the
    accepted cursor), and it is what makes the push rules of prd/104 §8.3
    expressible at all:

    * a ``head_ref_force_pushed`` timeline event is emitted once, with the
      recorded head as ``old`` — the event names only the new sha (§3);
    * a head that moved with no event is emitted once as an ``observed:
      "snapshot"`` push;
    * **first sight** (no recorded head) emits no push at all: on the handover a
      PR's whole push history would otherwise be re-emitted under new ids;
    * the cutoff suppresses **pushes only** (§8.2). Reviews, comments, threads
      and timeline facts are always emitted: they upsert by natural key, and an
      object's state (a thread resolved after the cursor) is only ever current
      because it was read.

    ``payloads`` carries what the reader fetched for this PR: ``node`` (the
    GraphQL PR), ``commits``, ``reviews``, ``review_threads``,
    ``review_comments`` (REST), ``issue_comments`` (REST), ``timeline``,
    ``checks``, ``statuses`` and ``observed_at`` (the run's instant, which is
    the only timestamp a *resolution* can honestly have — §8.6).
    """
    node = dict(payloads.get("node") or {})
    state = dict(pr_state or {})
    observed_at = _instant(payloads.get("observed_at")) or to_naive_utc(0)
    cutoff = _instant(state.get("cutoff"))
    recorded_head = str(state.get("head") or "") or None
    head = str(node.get("headRefOid") or "")
    number = node.get("number") or payloads.get("number") or 0
    out: list[Activity] = []

    def natural(*parts: Any) -> str:
        return "gh:" + ":".join(str(part) for part in parts)

    def user(*candidates: Any) -> dict | None:
        for candidate in candidates:
            record = _actor_record(candidate)
            if record is not None:
                return record
        return None

    def when(value: Any, fallback: datetime | None = None) -> datetime | None:
        return _instant(value, fallback)

    # -- opened ---------------------------------------------------------- #
    opened_at = when(node.get("createdAt"))
    if opened_at is not None:
        out.append(
            Activity("opened", opened_at, user(node.get("author")), natural("opened", number), {}, node)
        )

    # -- reviews: one source per kind (the connection, never the timeline) -- #
    dismissed = {
        (event.get("pullRequestReview") or {}).get("databaseId"): event
        for event in payloads.get("timeline") or []
        if event.get("__typename") == "ReviewDismissedEvent"
    }
    for review in payloads.get("reviews") or []:
        out.extend(_github_review(review, number, head, natural, user, when, dismissed))
    out.extend(_github_dismissals(dismissed, number, head, natural, user, when))

    # -- comments: review threads (file) and conversation comments (general) - #
    out.extend(
        _github_threads(
            payloads.get("review_threads") or [],
            payloads.get("review_comments") or [],
            node,
            number,
            observed_at,
            natural,
            user,
            when,
        )
    )
    for comment in payloads.get("issue_comments") or []:
        at = when(comment.get("created_at"), observed_at)
        out.append(
            Activity(
                "commented",
                at,
                user(comment.get("user")),
                natural("commented", "c", comment.get("id")),
                {
                    "thread": comment.get("id"),
                    "thread_kind": "c",
                    "anchor": None,
                    "anchor_class": "general",
                    "body": comment.get("body"),
                    "reply_to": None,
                    "severity": "suggestion",
                    "resolved": False,
                    "resolved_at": None,
                    "resolver": None,
                    "replies": [],
                    "edited": False,
                    "anchor_changed": None,
                },
                comment,
            )
        )

    # -- pushes (§8.3): exact once, snapshot once, never on first sight --- #
    out.extend(
        _github_pushes(
            payloads.get("timeline") or [],
            recorded_head,
            head,
            cutoff,
            observed_at,
            number,
            natural,
            user,
            when,
        )
    )

    # -- the rest of the timeline ---------------------------------------- #
    merged_seen = False
    for event in payloads.get("timeline") or []:
        typename = str(event.get("__typename") or "")
        at = when(event.get("createdAt"))
        actor = user(event.get("actor"))
        if at is None:
            continue
        if typename == "ReviewRequestedEvent":
            person, team = _requested(event)
            out.append(
                Activity(
                    "review_requested",
                    at,
                    actor,
                    natural("review_requested", _event_key(event, typename)),
                    {"person": person, "team": team},
                    event,
                )
            )
        elif typename == "ReviewRequestRemovedEvent":
            person, team = _requested(event)
            out.append(
                Activity(
                    "review_unrequested",
                    at,
                    actor,
                    natural("review_unrequested", _event_key(event, typename)),
                    {"person": person, "team": team},
                    event,
                )
            )
        elif typename == "MergedEvent":
            merged_seen = True
            commit = (event.get("commit") or {}).get("oid") or (
                node.get("mergeCommit") or {}
            ).get("oid")
            out.append(
                Activity(
                    "merged",
                    at,
                    actor,
                    natural("merged", number),
                    {
                        "commit": {"id": commit, "message": "", "committerTimestamp": at},
                        "merger": user(node.get("mergedBy")) or actor,
                    },
                    event,
                )
            )
        elif typename == "ClosedEvent":
            if str(event.get("stateReason") or "").upper() == "COMPLETED" or merged_seen:
                continue  # the merge is the event; a close after it is not a decline
            out.append(
                Activity("declined", at, actor, natural("declined", number), {}, event)
            )
        elif typename == "ReopenedEvent":
            out.append(
                Activity(
                    "reopened",
                    at,
                    actor,
                    natural("reopened", _event_key(event, typename)),
                    {},
                    event,
                )
            )
        elif typename == "ReadyForReviewEvent":
            out.append(
                Activity(
                    "ready",
                    at,
                    actor,
                    natural("ready", _event_key(event, typename)),
                    {},
                    event,
                )
            )
        elif typename == "ConvertedToDraftEvent":
            out.append(
                Activity(
                    "drafted",
                    at,
                    actor,
                    natural("drafted", _event_key(event, typename)),
                    {},
                    event,
                )
            )

    # -- CI: check runs and legacy statuses on the head (§8.5) ----------- #
    out.extend(_github_builds(payloads.get("checks") or [], payloads.get("statuses") or [],
                              head, number, observed_at, natural, when))

    out.sort(key=lambda activity: (activity.at, activity.natural))
    return out


def github_not_mapped(payloads: Mapping[str, Any]) -> dict[str, int]:
    """Timeline types this adapter read and deliberately did not map.

    Counted per ``__typename`` for the run report. A type the adapter does not
    know at all is *also* counted (never silently dropped): the report is where
    a forge addition becomes visible.
    """
    counts: dict[str, int] = {}
    for event in payloads.get("timeline") or []:
        typename = str(event.get("__typename") or "")
        if typename in GITHUB_NOT_MAPPED:
            counts[typename] = counts.get(typename, 0) + 1
    return counts


def _github_review(
    review: Mapping[str, Any],
    number: Any,
    head: str,
    natural,
    user,
    when,
    dismissed: Mapping[Any, Mapping[str, Any]],
) -> list[Activity]:
    """One review -> the kind its *state* means, at its own ``submittedAt``."""
    review_id = review.get("id") or review.get("databaseId")
    state = str(review.get("state") or "").upper()
    at = when(review.get("submitted_at") or review.get("submittedAt"))
    if review_id is None or at is None or state == "PENDING":
        return []
    author = user(review.get("user"), review.get("author"))
    actor = _copilot_actor(author) if review.get("is_copilot_code_review") else author
    if state == "DISMISSED":
        # The review's own history: it said something at ``submittedAt`` and a
        # dismissal removed it later (emitted from the timeline below).
        previous = str(
            (dismissed.get(review_id) or {}).get("previousReviewState") or "APPROVED"
        ).upper()
        state = "CHANGES_REQUESTED" if previous == "CHANGES_REQUESTED" else "APPROVED"
    if state == "APPROVED":
        return [Activity("approved", at, actor, natural("approved", review_id), {}, review)]
    if state == "CHANGES_REQUESTED":
        return [
            Activity(
                "changes_requested",
                at,
                actor,
                natural("changes_requested", review_id),
                {},
                review,
            )
        ]
    if state == "COMMENTED":
        return [
            Activity(
                "review_submitted",
                at,
                actor,
                natural("review_submitted", review_id),
                {"state": "commented"},
                review,
            )
        ]
    return []


def _github_dismissals(
    dismissed: Mapping[Any, Mapping[str, Any]], number: Any, head: str, natural, user, when
) -> list[Activity]:
    """Every ``review_dismissed`` -> ``approval_lost``, cause from the head (§8.7).

    ``cause`` is ``push`` when the dismissed review was made against a commit
    that is not the current head: the review is stale, so a head move is what
    made it dismissible. ``manual`` otherwise. The dismisser is carried
    separately (``dismissed_by``) so the event's actor is never asked to mean
    two things (prd/104 review F9).
    """
    out: list[Activity] = []
    for review_id, event in dismissed.items():
        at = when(event.get("createdAt"))
        if at is None or review_id is None:
            continue
        out.append(
            Activity(
                "approval_lost",
                at,
                user(event.get("actor")),
                natural("dismissed", review_id),
                {
                    "cause": "push",
                    "review": {"id": review_id},
                    "dismissed_by": user(event.get("actor")),
                    "dismissed_review": int(review_id),
                },
                event,
            )
        )
    return out


def _github_threads(
    threads: Sequence[Mapping[str, Any]],
    comments: Sequence[Mapping[str, Any]],
    node: Mapping[str, Any],
    number: Any,
    observed_at: datetime,
    natural,
    user,
    when,
) -> list[Activity]:
    """Review comments -> one ``commented`` activity per thread root.

    Threads are keyed by the **numeric REST comment id** (a GraphQL node id is
    opaque and an issue-comment id can collide with a review-comment id, §8.4):
    ``THREAD:{repo}#{n}:r<int>``. The thread's later comments ride along as
    ``replies``, which is how the reducer emits prd/76 reply events.

    A resolution carries **no timestamp in the API** (§8.6): ``resolved_at`` is
    the observation instant and the THREAD object says ``observed: snapshot``.
    """
    by_node = {str(row.get("node_id")): row for row in comments if row.get("node_id")}
    by_id = {row.get("id"): row for row in comments}
    grouped: dict[Any, dict[str, Any]] = {}
    for thread in threads:
        nodes = list((thread.get("comments") or {}).get("nodes") or [])
        if not nodes:
            continue
        root_node = nodes[0]
        root = by_node.get(str(root_node.get("id"))) or by_id.get(
            (root_node.get("databaseId"))
        )
        if root is None:
            continue
        grouped[root.get("id")] = {"thread": thread, "root": root, "replies": nodes[1:]}
    # A review comment the thread list did not mention is its own thread: it is
    # still dialogue, and dropping it would lose a remark a human wrote.
    for row in comments:
        if row.get("id") not in grouped and row.get("in_reply_to_id") is None:
            grouped[row["id"]] = {"thread": None, "root": row, "replies": []}

    out: list[Activity] = []
    for root_id, info in grouped.items():
        root = info["root"]
        thread = info["thread"] or {}
        resolved = bool(thread.get("isResolved"))
        anchor = {"path": root.get("path"), "line": root.get("line")}
        replies = []
        for reply_node in info["replies"]:
            row = by_node.get(str(reply_node.get("id")))
            if row is None:
                continue
            replies.append(
                {
                    "id": row.get("id"),
                    "text": row.get("body"),
                    "author": row.get("user"),
                    "createdDate": row.get("created_at"),
                }
            )
        at = when(root.get("created_at"), observed_at)
        out.append(
            Activity(
                "commented",
                at,
                user(root.get("user")),
                natural("commented", "r", root_id),
                {
                    "thread": root_id,
                    "thread_kind": "r",
                    "anchor": anchor if anchor.get("path") else None,
                    "anchor_class": "file" if anchor.get("path") else "general",
                    "body": root.get("body"),
                    "reply_to": None,
                    "severity": "suggestion",
                    "resolved": resolved,
                    "resolved_at": observed_at if resolved else None,
                    "resolved_observed": resolved,
                    "resolver": None,
                    "replies": replies,
                    "edited": False,
                    "anchor_changed": None,
                },
                root,
            )
        )
    return out


def _github_pushes(
    timeline: Sequence[Mapping[str, Any]],
    recorded_head: str | None,
    head: str,
    cutoff: datetime | None,
    observed_at: datetime,
    number: Any,
    natural,
    user,
    when,
) -> list[Activity]:
    """Force pushes from the timeline, and the between-runs head delta (§8.3)."""
    force = [
        event for event in timeline if event.get("__typename") == "HeadRefForcePushedEvent"
    ]
    force.sort(key=lambda event: str(event.get("createdAt") or ""))
    if recorded_head is None:
        # First sight: the historical pushes are already in the store under the
        # old forge's ids. Record the head (the caller does) and emit nothing.
        return []
    out: list[Activity] = []
    previous = recorded_head
    for event in force:
        new = str(((event.get("commit") or {}).get("oid")) or "")
        at = when(event.get("createdAt"))
        if not new or new == previous or at is None:
            previous = new or previous
            continue
        if cutoff is not None and at < cutoff:
            previous = new
            continue
        payload = {
            "old": previous,
            "new": new,
            "target": (event.get("baseRef") or {}).get("name") if isinstance(event.get("baseRef"), Mapping) else None,
            "observed": "timeline",
            "push_class": "other",
            "push_class_reason": "old_head_unreachable",
            "commits_added": [],
            "commits_removed": [],
            # Content-addressed on the new head: the same revision re-imported
            # overwrites itself, never a different one (§8.4).
            "revision": f"h{new[:7]}",
        }
        out.append(
            Activity("pushed", at, user(event.get("actor")), natural("pushed", new), payload, event)
        )
        previous = new
    if not out and head and head != recorded_head:
        if cutoff is None or observed_at >= cutoff:
            payload = {
                "old": recorded_head,
                "new": head,
                "target": None,
                "observed": "snapshot",
                "push_class": "other",
                "push_class_reason": "old_head_unreachable",
                "commits_added": [],
                "commits_removed": [],
                "revision": f"h{head[:7]}",
            }
            out.append(
                Activity("pushed", observed_at, None, natural("pushed", head), payload, None)
            )
    return out


def _github_builds(
    checks: Sequence[Mapping[str, Any]],
    statuses: Sequence[Mapping[str, Any]],
    head: str,
    number: Any,
    observed_at: datetime,
    natural,
    when,
) -> list[Activity]:
    """Check runs and legacy statuses on the head -> ``build`` activities.

    One activity per report, keyed by its own id, so a re-read upserts and a
    flapping run keeps both answers (the store's build interval reads them in
    time order). The result is projected onto the closed set here.
    """
    out: list[Activity] = []
    for run in checks:
        at = when(run.get("completed_at") or run.get("started_at"), observed_at)
        result = _github_result(run.get("conclusion") or run.get("status"))
        out.append(
            Activity(
                "build",
                at,
                None,
                natural("build", "check", run.get("id")),
                {"commit": head, "result": result, "record": run},
                run,
            )
        )
    for status in statuses:
        at = when(status.get("updated_at") or status.get("created_at"), observed_at)
        out.append(
            Activity(
                "build",
                at,
                None,
                natural("build", "status", status.get("id")),
                {"commit": head, "result": _github_result(status.get("state")), "record": status},
                status,
            )
        )
    return out


def _github_result(value: Any) -> str:
    return _GITHUB_BUILD_RESULT.get(str(value or "").strip().lower(), "other")


def _copilot_actor(author: Mapping[str, Any] | None) -> dict | None:
    """A Copilot review is a bot even when the API attributes it to a person.

    ``is_copilot_code_review`` is a review-level flag; the author may be an
    ordinary user account. A synthesized ``copilot[bot]`` actor keeps a bot out
    of the ball court (prd/104 review F14); a review already attributed to a
    bot is left alone, so the corpus's own bot stays the one we store.
    """
    if author and (
        str(author.get("type") or "").lower() == "bot"
        or str(author.get("login") or "").endswith("[bot]")
    ):
        return author
    return {"login": "copilot[bot]", "id": "copilot", "type": "Bot"}


def _requested(event: Mapping[str, Any]) -> tuple[dict | None, dict | None]:
    """``(person, team)`` for a review-request event (one of them is set)."""
    reviewer = event.get("requestedReviewer")
    if isinstance(reviewer, Mapping):
        person = _actor_record(reviewer)
        if person is not None:
            return person, None
        return None, dict(reviewer)
    team = event.get("requestedTeam")
    return None, dict(team) if isinstance(team, Mapping) else None


def _actor_record(candidate: Any) -> dict | None:
    """One GitHub actor record, normalised to ``{id, login, name, type}``.

    GraphQL spells the immutable id ``databaseId`` and REST spells it ``id``;
    the identity key is ``gh:<id>`` (prd/104 §8.1), so reading the wrong spelling
    would key the timeline's actors by *login* while the PR's author is keyed by
    id -- one human, two pseudonyms, which is exactly the failure the review's
    F4 warned about. A team has neither, and is never a person.
    """
    if not isinstance(candidate, Mapping):
        return None
    login = candidate.get("login")
    if not login and not candidate.get("id") and not candidate.get("databaseId"):
        return None  # a team (or an empty record): not a person
    ident = candidate.get("id")
    if ident in (None, ""):
        ident = candidate.get("databaseId")
    return {
        "id": ident,
        "login": login,
        "name": candidate.get("name") or login,
        "type": candidate.get("type") or "User",
    }


def _event_key(event: Mapping[str, Any], typename: str) -> str:
    """A stable fragment for a timeline item that carries no id.

    Timeline nodes have no id in the read API, and their position is only stable
    while the stream is append-only. A digest of the facts that identify the
    item (type, instant, actor, subject) is stable under re-reads and under
    pagination, which is what an idempotent ``event_key`` needs.
    """
    import hashlib
    import json

    subject = event.get("requestedReviewer") or event.get("requestedTeam") or {}
    facts = {
        "type": typename,
        "at": str(event.get("createdAt") or ""),
        "actor": (event.get("actor") or {}).get("login"),
        "subject": subject.get("login") or subject.get("slug") or "",
    }
    digest = hashlib.blake2b(
        json.dumps(facts, sort_keys=True, default=str).encode(), digest_size=6
    ).hexdigest()
    return digest
