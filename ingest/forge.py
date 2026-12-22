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
    """
    source = pr.activities if activities is None else activities
    ordered = sorted(source, key=lambda a: (a.get("createdDate") or 0, a.get("id") or 0))
    fallback = _instant(pr.pr.get("createdDate"), fallback)
    out: list[Activity] = []
    pushed_since = False
    for index, raw in enumerate(ordered):
        raw = raw or {}
        action = str(raw.get("action") or "")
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
    mean two adapters in one PR's history.
    """
    items = list(activities or ())
    if all(isinstance(item, Activity) for item in items):
        return items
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
