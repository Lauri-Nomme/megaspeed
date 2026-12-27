"""The Python reconstruction, kept as the tests' reference (not shipped).

`analysis.ballcourt.load` and `analysis.jira.load` were the DuckDB loaders the
extension's column adapters replaced. The service no longer has them: every
route reads the extension's court/Jira layer, and `server.app` refuses to import
without it. The loaders survive here as the **independent Python reference**:
fixtures build a court with `load(...)` and the parity tests compare the
extension against `load_jira(...)`.

Nothing in `analysis/` imports this module; it is test support only.
"""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime, timedelta

from ingest.store import iso, to_naive_utc

from analysis import ballcourt
from analysis.ballcourt import BallCourt, Interval, PRState, _has_column, load_bots
from analysis.calendar import Calendar
from analysis.jira import JiraData, Story, _sprint_id
from analysis.vocabulary import (
    CI,
    NO_JIRA_NOTE,
    READY,
    REVIEW,
    SNAPSHOT_PHASE,
)
from tests.support.vocabulary import (
    AUTHOR_ACTIONS,
    BUILD_RESULTS,
    REVIEWER_ACTIONS,
    REVIEW_EVIDENCE,
    STALE_ON_PUSH,
    STATUS_APPROVED,
    STATUS_NEEDS_WORK,
    STATUS_NONE,
    STATUS_REVIEWED,
    TERMINAL,
)




# --------------------------------------------------------------------------- #
# reconstruction
# --------------------------------------------------------------------------- #
def _derive(
    reviewers: set[str],
    status: dict[str, str],
    debt: set[str],
    sentinels: frozenset[str] | set[str] = frozenset(),
    sentinel_after_peers: bool = True,
    answered: frozenset[str] | set[str] = frozenset(),
) -> dict:
    """The derived state (prd/40): pending set, debt flag, ready, ball label.

    ``P = {r : status[r] = none}``. With ``sentinel_after_peers`` a sentinel is
    removed from ``P`` while a *peer* is still pending: the sentinel is a
    precedence constraint, so their clock opens only when the peers answered.
    ``ball`` is a priority-ordered *label*; ``holders`` (the author while their
    debt stands, plus ``P``) is the truth.

    ``answered`` (prd/41 B6) is the set of reviewers who have acted at least
    once. The gate defers the sentinel only while a peer has *never responded*:
    a peer whose verdict was withdrawn (a ``walked_back`` blocker) or staled by
    a push has answered, so the sentinel's turn has come and both owe a verdict.
    ``pending_all`` is that ungated set — who owes, as opposed to who is charged.
    """
    pending_all = frozenset(
        person for person in reviewers
        if status.get(person, STATUS_NONE) == STATUS_NONE
    )
    # The gated set is the ungated one, or the peers of a sentinel: both are
    # already fresh instances, so neither needs a copy to be a snapshot.
    pending = pending_all
    if sentinel_after_peers and sentinels:
        peers = pending_all - sentinels
        if peers - answered:
            pending = peers
    author_open = bool(debt)
    ready = (not author_open) and not pending and bool(reviewers)
    if author_open:
        ball = "author"
    elif pending or not reviewers:
        ball = REVIEW
    else:
        ball = READY
    return {
        "pending": pending,
        "pending_all": pending_all,
        "author_open": author_open,
        "ready": ready,
        "ball": ball,
    }




def _state_after(
    pr: dict,
    state: dict,
    event: dict,
    sentinels: frozenset[str] | set[str] = frozenset(),
    sentinel_after_peers: bool = True,
) -> dict | None:
    """Advance the participant-status state machine by one event (prd/40).

    State: ``reviewers`` (the roster), ``status[r]`` (Bitbucket's participant
    status), ``debt`` (whose objection still stands), ``answered`` (who has
    responded at least once, for the sentinel gate) and the ``ci`` flag.
    Everything else — pending, author_open, ready, ball — is derived by
    :func:`_derive`; no transition flips a ball, it only changes a status.

    The state is advanced **in place**: :func:`_timeline` keeps one live state
    per PR and snapshots only what an interval carries (tuples and booleans), so
    copying the roster, the status vector, the debt and the answered set on
    every event bought nothing — 45k events on the live store, four fresh
    collections each (prd/73). The caller starts from ``{}`` and drops the dict
    at the next terminal event, exactly as it did with the copies.
    """
    activity = event["activity"]
    actor = event["actor"]
    attrs = event.get("attributes") or {}
    author = pr["actor"]
    since = event["_ts"]

    reviewers = state.get("reviewers")
    if reviewers is None:
        reviewers = state["reviewers"] = set()
    status = state.get("status")
    if status is None:
        status = state["status"] = {}
    debt = state.get("debt")
    if debt is None:
        debt = state["debt"] = set()
    answered = state.get("answered")
    if answered is None:
        answered = state["answered"] = set()
    ci = bool(state.get("ci"))

    def enlist(person: str) -> None:
        if person and person != author:
            reviewers.add(person)
            status.setdefault(person, STATUS_NONE)

    # -- roster / verdict bookkeeping (a status change, never a ball flip) ----
    if activity == "reviewer_changed":
        people = {p for p in (event.get("people") or ()) if p and p != author}
        change = attrs.get("change")
        if change == "added":
            # an added reviewer is pending; it moves nothing else (S5)
            for person in people:
                enlist(person)
        elif change == "removed":
            for person in people:
                reviewers.discard(person)
                status.pop(person, None)
                debt.discard(person)
                answered.discard(person)
        elif change == "reviewed" and actor != author:
            # a completed review proves the person was asked; it is an answer
            enlist(actor)
            status[actor] = STATUS_REVIEWED
            answered.add(actor)
    elif activity == "pr_approved" and actor != author:
        enlist(actor)
        status[actor] = STATUS_APPROVED
        answered.add(actor)
        # an approval clears *this* reviewer's objection, not the author's debt
        # from someone else (S1b)
        debt.discard(actor)
    elif activity == "pr_needs_work" and actor != author:
        enlist(actor)
        status[actor] = STATUS_NEEDS_WORK
        answered.add(actor)
        debt.add(actor)
    elif activity == "pr_unapproved" and actor != author:
        enlist(actor)
        answered.add(actor)
        if attrs.get("cause") == "push":
            # the push withdrew the approval: the reviewer owes a new verdict,
            # and the author owes nothing for it (S2a)
            status[actor] = STATUS_NONE
        else:
            # a manual unapproval is an objection, like needs-work: the author
            # owes a fix, the reviewer does not owe a fresh look yet
            status[actor] = STATUS_NEEDS_WORK
            debt.add(actor)

    if activity in TERMINAL:
        return None

    # -- event-specific state changes -----------------------------------------
    if activity == "pr_opened":
        for person in reviewers:
            status[person] = STATUS_NONE
        debt.clear()
        ci = False
        kind = activity
    elif activity in ("pr_pushed", "rebased"):
        push_class = attrs.get("push_class") or ("pure_rebase" if activity == "rebased" else "other")
        approvals_lost = bool(attrs.get("approvals_lost"))
        # a pure rebase that kept every approval is a head move: no change (S2b)
        if not (push_class == "pure_rebase" and not approvals_lost):
            debt.clear()
            for person in reviewers:
                if approvals_lost or status.get(person) in STALE_ON_PUSH:
                    status[person] = STATUS_NONE
        kind = (f"push:{attrs.get('push_class') or 'other'}"
                if activity == "pr_pushed" else "rebase")
    elif activity == "comment_added":
        if actor == author:
            # an author reply answers the objections: debt cleared, staled
            # verdicts become pending again
            debt.clear()
            for person in reviewers:
                if status.get(person) in STALE_ON_PUSH:
                    status[person] = STATUS_NONE
            kind = "author_reply"
        elif attrs.get("severity") == "mandatory":
            # a blocker comment is an objection, not a fresh obligation: the
            # author owes the fix, the reviewer is not also "pending"
            enlist(actor)
            answered.add(actor)
            if (event.get("thread_outcome") or "") == "walked_back":
                # prd/41 B6: the reviewer withdrew the blocker themselves, so
                # nothing is owed to them and they gave no verdict — they are
                # pending (status none), never an answered "needs work"
                status[actor] = STATUS_NONE
                debt.discard(actor)
                kind = "blocker_comment_withdrawn"
            else:
                status[actor] = STATUS_NEEDS_WORK
                debt.add(actor)
                kind = "blocker_comment"
        else:
            # a suggestion does not move the ball: keep whoever has it
            kind = "comment"
    elif activity == "build_status":
        result = str(attrs.get("result") or attrs.get("state") or "").strip().lower()
        # the build result clears the flag; CI is never exclusive (S4)
        ci = result not in BUILD_RESULTS
        kind = "ci"
    elif activity in ("pr_approved", "pr_needs_work", "pr_unapproved", "reviewer_changed"):
        kind = activity
    elif activity in ("question_raised", "question_answered"):
        kind = activity
    else:
        # outside this slice's vocabulary but must not crash: keep the label
        derived = _derive(
            reviewers, status, debt, sentinels, sentinel_after_peers, answered
        )
        state["pending"] = derived["pending"]
        state["pending_all"] = derived["pending_all"]
        state["author_open"] = derived["author_open"]
        state["ready"] = derived["ready"]
        state["ball"] = derived["ball"]
        state["ci"] = ci
        state.setdefault("by", actor)
        state.setdefault("kind", activity)
        state.setdefault("since", since)
        state["activity"] = activity
        return state

    # One store per field, not a dict.update with six keywords: this runs once
    # per event over the whole log (prd/73).
    derived = _derive(
        reviewers, status, debt, sentinels, sentinel_after_peers, answered
    )
    state["pending"] = derived["pending"]
    state["pending_all"] = derived["pending_all"]
    state["author_open"] = derived["author_open"]
    state["ready"] = derived["ready"]
    state["ball"] = derived["ball"]
    state["ci"] = ci
    state["by"] = actor
    state["kind"] = kind
    state["since"] = since
    # prd/43 §5: the raw activity, so every surface names the last event the
    # same way (``kind`` is the derived label the phase logic reads).
    state["activity"] = activity
    return state




def _phase_for(state: dict, pr_author: str, next_event: dict, commits_in: int) -> tuple[str, str]:
    """The phase of the interval *before* ``next_event``, and its evidence.

    ``phase`` stays the derived priority label (prd/40 leaves it unchanged): it
    is ``ci`` only when a build is running and *nobody* holds the ball, so a
    reviewer pending during a build keeps their ``review`` phase (S4). A
    ``ready`` interval stays ``review`` here; consumers read ``Interval.ready``.
    """
    if state.get("ci") and not state.get("author_open") and not state.get("pending"):
        return "ci", "build status"
    activity = next_event["activity"]
    actor = next_event["actor"]
    if activity == "pr_pushed":
        push_class = (next_event.get("attributes") or {}).get("push_class") or "other"
        phase = "rebasing" if push_class in ("pure_rebase", "rebase_conflict") else "active"
        return phase, f"{push_class.replace('_', ' ')} push"
    if activity == "rebased":
        return "rebasing", "rebase"
    if activity == "pr_merged" or activity == "pr_declined":
        return "review", "final approval → close"
    if state.get("author_open"):
        if activity in AUTHOR_ACTIONS or actor == pr_author:
            return "active", "author responded"
        if commits_in:
            return "active", f"{commits_in} commit{'s' if commits_in != 1 else ''}"
        return "waiting", "no commits"
    if activity in REVIEWER_ACTIONS or activity == "comment_added":
        return "review", REVIEW_EVIDENCE[activity]
    if commits_in:
        return "active", f"{commits_in} commit{'s' if commits_in != 1 else ''}"
    return "review", "no reviewer action"




def _person_for(pr: dict, state: dict, next_event: dict,
                bots: frozenset[str] | set[str] = frozenset()) -> str | None:
    """Best available person for the waiting side of an interval.

    ``review`` is a queue, so the responder is only known ex post: it is the
    reviewer who eventually acted. That is a measured fact (this wait ended with
    that person's action), not an assignment of blame — and it is *not* the only
    party the item waited on: :func:`_holders` carries the concurrent holders.
    A bot responder is never a person to name (concepts.md §2).
    """
    ball = state.get("ball")
    if ball == "author":
        return None if pr["actor"] in bots else pr["actor"]
    if ball == CI:
        return None
    if ball in (REVIEW, "calendar"):
        actor = next_event["actor"]
        if actor in bots:
            return None
        if actor != pr["actor"] and next_event["activity"] in REVIEWER_ACTIONS:
            return actor
        if next_event["activity"] == "comment_added" and actor != pr["actor"]:
            return actor
        return None
    return ball




def _holders(pr: dict, state: dict, next_event: dict | None,
             bots: frozenset[str] | set[str] = frozenset()) -> tuple[str, ...]:
    """Every party the ball was concurrently with (prd/40).

    That is ``{author if author_open} ∪ P`` — both dimensions, always. With no
    roster in the store (an old scrape) the interval falls back to the responder
    who ends it, which is the only evidence of who was asked; with a roster the
    status vector is the truth, so a reviewer who acts without having been asked
    is not retro-charged for the wait someone else held.

    Bots are dropped here, once: every person-level projection reads
    ``holders``, so an automation account can never be charged a wait
    (concepts.md §2). Its activity stays on the interval's ``by``/``kind``.
    An item a bot *declined* is abandoned, not owed by anyone.
    """
    if (
        next_event is not None
        and next_event["activity"] == "pr_declined"
        and next_event["actor"] in bots
    ):
        return ()
    author = pr["actor"]
    # A list and one sort, not a set and a sort: the pending set holds no
    # duplicates and the author is filtered out, so the two agree (prd/73).
    people = [
        person for person in (state.get("pending") or ())
        if person and person != author and person not in bots
    ]
    if state.get("author_open") and author not in bots:
        people.append(author)
    if not state.get("reviewers") and next_event is not None:
        actor = next_event["actor"]
        activity = next_event["activity"]
        if actor != author and actor not in bots and (
            activity in REVIEWER_ACTIONS or activity == "comment_added"
        ):
            people.append(actor)
    people.sort()
    return tuple(people)




def _timeline(
    state: PRState,
    snapshot: datetime,
    open_pr: bool,
    sentinels: frozenset[str] | set[str] = frozenset(),
    sentinel_after_peers: bool = True,
    bots: frozenset[str] | set[str] = frozenset(),
) -> None:
    pr = state.pr
    commits = state.commits
    author = pr["actor"]
    object_id = pr["object_id"]
    repo = pr["repo"]
    number = pr["pr_id"]
    tickets = tuple(pr.get("ticket_keys") or [])
    person_events = [e for e in state.events if e["_ts"] >= pr["created_ts"]]
    if not person_events:
        return
    intervals = state.intervals
    emit = intervals.append
    # prd/41 B1: a PR the automation closed is abandoned, not a human wait. The
    # close often arrives as a bot comment plus the decline at the same instant,
    # so the stretch that *ends* at that close is the tail — and it must carry
    # the flag, not only the interval an explicit pr_declined ended.
    declined_ts = None
    for event in person_events:
        if event["activity"] == "pr_declined" and event["actor"] in bots:
            stamp = event["_ts"]
            if declined_ts is None or stamp < declined_ts:
                declined_ts = stamp

    def facts(state_dict: dict) -> tuple:
        """The participant fields every interval carries, in field order.

        ``(roster, pending_all, approved, author_open, ready, ci)``. A tuple
        rather than a dict: the call site unpacks it into positional slots, so
        neither end builds one (prd/73).
        """
        return (
            tuple(sorted(state_dict["reviewers"])),
            tuple(sorted(
                person for person in state_dict["pending_all"]
                if person not in bots
            )),
            tuple(sorted(
                person for person, value in state_dict["status"].items()
                if value == STATUS_APPROVED and person not in bots
            )),
            state_dict["author_open"],
            state_dict["ready"],
            state_dict["ci"],
        )

    def bound(start, end, phase, evidence, commits_in, ball_person, holders,
              participants, ball, by, kind, activity, abandoned) -> Interval:
        """One interval, written in ``Interval``'s own field order.

        The dataclass takes 26 fields; naming them per interval cost a keyword
        dict 34,721 times, a sixth of the walk (prd/73). The six participant
        fields stay in the order ``facts`` returns them.
        """
        roster, pending_all, approved, author_open, ready, ci = participants
        return Interval(
            object_id, repo, number, tickets, author,
            start, end, phase,
            ball, ball_person, by, kind, evidence,
            commits_in, open_pr, holders,
            roster, pending_all, approved, author_open, ready, ci,
            None, {}, abandoned, activity,
        )

    current: dict | None = None
    #: A PR's intervals are contiguous and ordered, so one cursor over the
    #: sorted commit list counts every interval's commits once -- the old
    #: sum(1 for c in commits ...) re-scanned the whole list per interval.
    commit_count = len(commits)
    commit_at = 0
    for event in person_events:
        if current is not None and event["_ts"] > current["since"]:
            start = current["since"]
            end = event["_ts"]
            while commit_at < commit_count and commits[commit_at] <= start:
                commit_at += 1
            scan = commit_at
            while scan < commit_count and commits[scan] <= end:
                scan += 1
            commits_in = scan - commit_at
            commit_at = scan
            phase, evidence = _phase_for(current, author, event, commits_in)
            emit(bound(
                start, end, phase, evidence, commits_in,
                _person_for(pr, current, event, bots),
                _holders(pr, current, event, bots),
                facts(current),
                current["ball"], current["by"], current["kind"],
                current.get("activity", ""),
                declined_ts is not None and end >= declined_ts,
            ))
        current = _state_after(pr, current or {}, event, sentinels, sentinel_after_peers)

    # the tail: observational censoring, never a measured phase
    if current is None:
        return
    tail_start = current["since"]
    end = pr["closed_ts"] or snapshot
    if end > tail_start:
        if not open_pr:
            phase, evidence = "closed", "closed after the last event"
        else:
            phase, evidence = SNAPSHOT_PHASE, "no events since"
        emit(bound(
            tail_start, end, phase, evidence, 0, None,
            _holders(pr, current, None, bots),
            facts(current),
            current["ball"], current["by"], current["kind"],
            current.get("activity", ""),
            # prd/41 B1: the tail to closed_ts of a bot-declined PR is the
            # abandoned stretch too, so its hours never reach a person.
            declined_ts is not None,
        ))





def _event_ts(ts: datetime) -> str:
    """The API timestamp string for one event, without the offset round-trip.

    An event ``ts`` is a naive UTC timestamp read straight from the store, so
    ``isoformat`` already emits the payload string and the tzinfo dance that
    :func:`ingest.timeutil.iso` needs for an arbitrary datetime is skipped --
    once per row, 79,626 rows on the live store (prd/73). An aware timestamp
    (a store written by something other than the ingest) takes the general
    path, so the two cannot disagree; the test file pins the equivalence.
    """
    if ts.tzinfo is not None:
        return iso(ts)
    return ts.isoformat(timespec="seconds") + "Z"




def is_reply(event: dict) -> bool:
    """True for a nested-reply ``comment_added`` event (prd/76).

    A reply is stored (the event log is complete) but is *not* review dialogue:
    it shares its opener's PR/THREAD objects, so every metric that meant
    "a review comment" must exclude it or re-count every thread.
    """
    return bool((event.get("attributes") or {}).get("reply"))




#: The one SQL predicate for "this event is not a reply". ``coalesce`` matters:
#: ``json_extract_string`` is NULL when the key is absent, and ``NULL <> 'true'``
#: is NULL (i.e. not true), which would drop every pre-prd/76 row.
NOT_REPLY_SQL = "coalesce(json_extract_string(attributes, '$.reply'), 'false') <> 'true'"



#: A backslash in a raw attributes string means an escape, and an escaped key
#: (``"repl\u0079"``) parses to a name a substring test cannot see. Such a row
#: takes the parse path, so the substring shortcut in ``load`` stays exact.
_ESCAPE = chr(92)



EVENT_SQL = (
    "SELECT event_key, ts, activity, actor, repo, pr_id, CAST(attributes AS VARCHAR) AS attrs"
    " FROM events"
    f" WHERE {NOT_REPLY_SQL}"
    " ORDER BY ts ASC, event_key ASC"
)


# Who an event is *about* (product review #7): ``reviewer_changed`` carries the
# added/removed/reviewed person as a PERSON object link, not as the actor.
LINK_SQL = (
    "SELECT event_key, object_id FROM event_objects"
    " WHERE object_type = 'PERSON' ORDER BY event_key, object_id"
)


# prd/41 B6: the review-thread outcome is what says a mandatory blocker was
# withdrawn (``walked_back``) instead of standing. A comment event links to its
# THREAD object, and the THREAD carries the closed-vocabulary outcome.
THREAD_LINK_SQL = (
    "SELECT event_key, object_id FROM event_objects"
    " WHERE object_type = 'THREAD' ORDER BY event_key, object_id"
)


THREAD_OUTCOME_SQL = (
    "SELECT object_id, CAST(attributes AS VARCHAR) FROM objects"
    " WHERE object_type = 'THREAD' ORDER BY object_id"
)


# The loader reads two of the nine object types. Reading them apart matters:
# ticket_keys is a list column, and converting it for every COMMIT/THREAD/STORY
# row costs more than the whole PR read (prd/73). Only a PR carries the list;
# a commit needs three scalars.
PR_OBJECT_SQL = (
    "SELECT object_id, repo, pr_id, ticket_keys, actor, state, created_at, closed_at"
    " FROM objects WHERE object_type = 'PR' ORDER BY object_id"
)


COMMIT_OBJECT_SQL = (
    "SELECT repo, pr_id, created_at FROM objects"
    " WHERE object_type = 'COMMIT' AND coalesce(repo, '') <> ''"
    "   AND pr_id IS NOT NULL AND created_at IS NOT NULL"
    " ORDER BY object_id"
)


# prd/22: the PR's source/target refs as one-way digests (never branch names).
# prd/63 V-A6 rides the same row: a Done-with-open-PR story must be able to name
# the share of its *change* that is unmerged, so the PR's own line counts (the
# only size fact in the store, never the diff itself) are read from the same
# attributes in the same pass.
REF_SQL = (
    "SELECT object_id, CAST(attributes AS VARCHAR) FROM objects WHERE object_type = 'PR'"
)




def _pr_attributes(con) -> dict[str, dict]:
    """``object_id -> {source_ref, target_ref, lines_added, lines_removed}``.

    prd/22 (the stack edges are ref-digest equality) and prd/63 V-A6 (the
    unmerged share of a story's change) read the same VARCHAR column of the same
    2,758 rows. One query and one parse serves both: reading them apart ran the
    scan twice and parsed every PR's JSON twice (prd/73).

    Absent on a store ingested before the columns were persisted; the stack
    analysis reads that as "stack depth unknown" (``available: false``), never as
    "no stacks", and the unmerged share is ``None``, never a guess. The refs are
    digests: comparable, never displayed.
    """
    columns = {
        row[0]
        for row in con.execute(
            "SELECT column_name FROM information_schema.columns"
            " WHERE table_schema = 'main' AND table_name = 'objects'"
        ).fetchall()
    }
    if "attributes" not in columns:
        return {}
    out: dict[str, dict] = {}
    for object_id, attrs in con.execute(REF_SQL).fetchall():
        payload = json.loads(attrs) if attrs else {}
        entry = {
            key: payload[key]
            for key in ("source_ref", "target_ref")
            if payload.get(key)
        }
        added = payload.get("lines_added")
        removed = payload.get("lines_removed")
        if added is not None or removed is not None:
            entry["lines_added"] = int(added or 0)
            entry["lines_removed"] = int(removed or 0)
        if entry:
            out[object_id] = entry
    return out




def _snapshot(conn) -> datetime:
    """The ingest watermark: what the store knew, and when."""
    row = conn.execute("SELECT max(as_of) FROM ingest_runs").fetchone()
    if row and row[0]:
        return to_naive_utc(row[0])
    row = conn.execute("SELECT max(ts) FROM events").fetchone()
    return to_naive_utc(row[0]) if row and row[0] else datetime.utcnow()




def load(
    conn,
    calendar: Calendar | None = None,
    calendar_error: str | None = None,
    sentinel_after_peers: bool = True,
) -> BallCourt:
    """Read the store and reconstruct every PR's participant-status timeline.

    Reads the tables directly (rather than through ``ingest.store``'s read
    helpers) so the analysis views depend only on the schema — the
    pseudonymisation contract — and not on ingest refactors.

    ``calendar`` (prd/19) converts each interval to business hours. The
    interval-level ``hours`` is priced on the **default window** (the role/queue
    figure); ``holder_hours`` prices each holder on *their own* calendar, so a
    reviewer on vacation is not charged the hours someone else worked (S8).
    Without a calendar every duration stays wall-clock and ``hours_mode`` says
    so.

    ``sentinel_after_peers`` (prd/40) is the precedence policy: when true (the
    default) the sentinel's pending clock opens only after every peer answered.
    """
    snapshot = _snapshot(conn)
    people_by_event: dict[str, list[str]] = defaultdict(list)
    for event_key, object_id in conn.execute(LINK_SQL).fetchall():
        person = object_id.partition(":")[2]
        if person:
            people_by_event[event_key].append(person)
    # prd/41 B6: a comment event's THREAD outcome (walked_back / rejected / …).
    # prd/81: the same THREAD rows carry ``comment_kind``, which is what says a
    # comment is a review remark rather than a CI notice or an admin note. Both
    # ride one read of the THREAD objects and one read of their event links.
    # Absent on a store ingested before the thread classifier: then nothing is
    # treated as withdrawn, and a comment has no label (so it is not a review).
    thread_outcome: dict[str, str] = {}
    thread_kind: dict[str, str] = {}
    if _has_column(conn, "objects", "attributes"):
        for object_id, attrs in conn.execute(THREAD_OUTCOME_SQL).fetchall():
            payload = json.loads(attrs) if attrs else {}
            outcome = payload.get("thread_outcome")
            if outcome:
                thread_outcome[object_id] = outcome
            kind = payload.get("comment_kind")
            if kind:
                thread_kind[object_id] = kind
    outcome_by_event: dict[str, str] = {}
    kind_by_event: dict[str, str] = {}
    if thread_outcome or thread_kind:
        for event_key, object_id in conn.execute(THREAD_LINK_SQL).fetchall():
            outcome = thread_outcome.get(object_id)
            if outcome:
                outcome_by_event[event_key] = outcome
            kind = thread_kind.get(object_id)
            if kind:
                kind_by_event[event_key] = kind
    # prd/104: which forges built this store, and what each run measured. One
    # cheap GROUP BY; an old store without the table (or without the phase-2
    # counters) simply reports fewer facts, so nothing else changes.
    sources: frozenset[str] = frozenset()
    source_facts: dict[str, dict] = {}
    # The phase-2 counters are *additive*, so a store built by an older build
    # does not have them. Selecting them unconditionally made the whole query
    # fail on such a store, which silently emptied `sources` too -- and the
    # caveats this exists for vanished exactly where they matter. Ask the schema
    # what it has, then select only that.
    counters = _has_column(conn, "ingest_runs", "pushes_without_dismissal")
    if counters:
        sql = (
            "SELECT source, max(as_of) AS last_as_of,"
            " sum(pushes_without_dismissal) AS pushes_without_dismissal,"
            " max(CASE WHEN dismissal_setting_unknown THEN 1 ELSE 0 END) AS unknown,"
            " sum(CASE WHEN pushes_without_dismissal IS NOT NULL THEN 1 ELSE 0 END)"
            "   AS measured_runs,"
            " count(*) AS runs"
            " FROM ingest_runs GROUP BY source"
        )
    else:
        sql = ("SELECT source, max(as_of) AS last_as_of,"
               " count(*) AS runs FROM ingest_runs GROUP BY source")
    try:
        rows = conn.execute(sql).fetchall()
        sources = frozenset(str(row[0]) for row in rows if row and row[0])
        for row in rows:
            if not row or not row[0]:
                continue
            if counters:
                source_facts[str(row[0])] = {
                    "last_as_of": iso(row[1]) if row[1] is not None else None,
                    "pushes_without_dismissal": (
                        int(row[2]) if row[2] is not None else None
                    ),
                    "dismissal_setting_unknown": bool(row[3]),
                    "measured_runs": int(row[4] or 0),
                    "runs": int(row[5] or 0),
                }
            else:
                source_facts[str(row[0])] = {
                    "last_as_of": iso(row[1]) if row[1] is not None else None,
                    "pushes_without_dismissal": None,
                    "dismissal_setting_unknown": False,
                    "measured_runs": 0,
                    "runs": int(row[2] or 0),
                }
    except Exception:  # noqa: BLE001 - a store predating ingest_runs
        sources = frozenset()
        source_facts = {}

    pr_objects: dict[str, dict] = {}
    #: ``(repo, pr_id) -> PR object_id``: the pair an event already carries, so
    #: joining a row to its PR is one dict lookup instead of the 79,626
    #: ``"PR:<repo>#<id>"`` strings the old pass built and hashed (prd/73).
    by_ref: dict[tuple, str] = {}
    commits_by_pr: dict[tuple[str, int], list[datetime]] = defaultdict(list)
    for oid, repo, pr_id, keys, actor, state, created, closed in conn.execute(PR_OBJECT_SQL).fetchall():
        pr_objects[oid] = {
            "object_id": oid,
            "repo": repo or "",
            "pr_id": pr_id,
            "ticket_keys": list(keys or []),
            "actor": actor or "system",
            "state": state or "open",
            "created_ts": to_naive_utc(created) if created else snapshot,
            "closed_ts": to_naive_utc(closed) if closed else None,
        }
        # Only an id that *is* the ref qualifies: a store whose PR ids were
        # hand-made attaches no event to them, exactly as the string join did.
        if "PR:%s#%s" % (repo, pr_id) == oid:
            by_ref[(repo, pr_id)] = oid
    for repo, pr_id, created in conn.execute(COMMIT_OBJECT_SQL).fetchall():
        commits_by_pr[(repo, int(pr_id))].append(to_naive_utc(created))
    # prd/22 (stack edges are ref-digest equality) and prd/63 V-A6 (the
    # unmerged share of a story's change) both ride on the PR, parsed once.
    for object_id, extra in _pr_attributes(conn).items():
        if object_id in pr_objects:
            pr_objects[object_id].update(extra)

    # One pass over the log: a row is materialised only when a projection reads
    # it, and is filed under its PR as it is built. 34,522 of the live store's
    # 79,626 rows are a story's own log; the only log-wide facts they still owe
    # are the reply exclusion (prd/76) and a ``sentinel`` declaration (prd/40),
    # and both name their key in the raw text.
    by_pr: dict[str, list[dict]] = {}
    sentinels: set[str] = set()
    #: ``BallCourt.events`` is the whole live log's size, so a row no PR claims
    #: still counts even though it is never materialised.
    total_events = 0
    for key, ts, activity, actor, repo, pr_id, attrs in conn.execute(EVENT_SQL).fetchall():
        oid = by_ref.get((repo, pr_id))
        if oid is None:
            if attrs and (
                '"reply"' in attrs or '"sentinel"' in attrs or _ESCAPE in attrs
            ):
                attributes = json.loads(attrs)
                if attributes.get("reply"):
                    continue
                if attributes.get("sentinel") is True:
                    sentinels.add(actor)
                    sentinels.update(people_by_event.get(key, ()))
            total_events += 1
            continue
        attributes = json.loads(attrs) if attrs else {}
        if attributes.get("reply"):
            # Belt and braces (prd/76): the SQL predicate already dropped it.
            continue
        people = tuple(people_by_event.get(key, ()))
        event = {
            "key": key,
            "ts": _event_ts(ts),
            "_ts": ts,
            "activity": activity,
            "actor": actor,
            "repo": repo,
            "pr_id": pr_id,
            "attributes": attributes,
            "people": people,
            "thread_outcome": outcome_by_event.get(key),
            # prd/81: review / ci_notice / admin / bot / bot_request / … from the
            # event's THREAD; `None` when the store has no label for it.
            "comment_kind": kind_by_event.get(key),
        }
        if attributes.get("sentinel") is True:
            # the role is declared on the sentinel's own action; on a roster
            # event it is the person the event is about, not the author who
            # asked them
            sentinels.add(actor)
            sentinels.update(people)
        group = by_pr.get(oid)
        if group is None:
            by_pr[oid] = [event]
        else:
            group.append(event)
        total_events += 1

    states: list[PRState] = []
    bots = load_bots(conn)
    #: One frozen set for every state: a fresh ``frozenset(bots)`` per PR copied
    #: 217 hashes 2,758 times for one unchanged value (prd/73).
    bot_set = frozenset(bots)
    for object_id, pr in pr_objects.items():
        # ``EVENT_SQL`` already orders by ``(ts, event_key)``, so a PR's
        # subsequence arrives in timeline order: the per-PR sort that used to run
        # here rebuilt 79,626 two-tuples to confirm it.
        state = PRState(
            pr=pr,
            events=by_pr.get(object_id) or [],
            commits=sorted(commits_by_pr.get((pr["repo"], pr["pr_id"]), [])),
            intervals=[],
            bots=bot_set,
        )
        _timeline(
            state, snapshot, open_pr=pr["closed_ts"] is None,
            sentinels=sentinels, sentinel_after_peers=sentinel_after_peers,
            bots=bots,
        )
        states.append(state)

    intervals = [i for s in states for i in s.intervals]
    intervals.sort(key=lambda i: (i.start, i.object_id))
    if calendar is None:
        for interval in intervals:
            interval.holder_hours = {p: interval.hours for p in interval.holders}
    else:
        # the role/queue figure stays the default-window duration (prd/40): a
        # queue has no single calendar, and a person-level sum must use the
        # holder's own. One lookup and one holder tuple per interval serve both
        # figures.
        business_hours = calendar.business_hours
        for interval in intervals:
            start, end = interval.start, interval.end
            interval.business_seconds = business_hours(None, start, end) * 3600.0
            interval.holder_hours = {
                person: business_hours(person, start, end)
                for person in interval.holders
            }
    return BallCourt(
        intervals=intervals, prs=states, snapshot=snapshot, sentinels=sentinels,
        events=total_events, calendar=calendar, calendar_error=calendar_error,
        sentinel_after_peers=sentinel_after_peers, bots=bots, sources=sources,
        source_facts=source_facts,
    )



OBJECT_SQL = (
    "SELECT object_type, object_id, ticket_keys, actor, state, created_at, closed_at"
    " FROM objects WHERE object_type IN ('STORY','EPIC','SPRINT')"
    " ORDER BY object_type, object_id"
)


OBJECT_SQL_ATTRS = (
    "SELECT object_type, object_id, ticket_keys, actor, state, created_at, closed_at,"
    " CAST(attributes AS VARCHAR) AS attrs FROM objects"
    " WHERE object_type IN ('STORY','EPIC','SPRINT') ORDER BY object_type, object_id"
)


STORY_EVENT_SQL = (
    "SELECT e.event_key, e.ts, e.activity, e.actor, CAST(e.attributes AS VARCHAR) AS attrs,"
    " eo.object_id, eo.object_type FROM events e"
    " JOIN event_objects eo ON eo.event_key = e.event_key"
    # prd/87: the epic's own link events ride here too -- the epic page shows its
    # dependencies, and ``since`` comes from the event, not from the attribute.
    " WHERE eo.object_type IN ('STORY','EPIC')"
    # prd/76: a nested reply is PR/THREAD dialogue, never a story event; the
    # predicate is here so a future reply that links a STORY cannot change a
    # ticket metric either (the analysis choke point is ballcourt.EVENT_SQL).
    " AND coalesce(json_extract_string(e.attributes, '$.reply'), 'false') <> 'true'"
    " ORDER BY e.ts ASC, e.event_key ASC"
)


SPRINT_LINK_SQL = (
    "SELECT event_key, object_id FROM event_objects"
    " WHERE object_type = 'SPRINT' ORDER BY event_key, object_id"
)




def _has_column(con, table: str, column: str) -> bool:
    """Older stores predate a column; reads must degrade, not 503."""
    rows = con.execute(
        "SELECT column_name FROM information_schema.columns"
        " WHERE table_schema = 'main' AND table_name = ?",
        [table],
    ).fetchall()
    return any(row[0] == column for row in rows)




def load_jira(con, court: ballcourt.BallCourt | None = None) -> JiraData:
    """Read the Jira half of the store and join it to the PR half on the key.

    ``court`` supplies the PR timelines; without it the PR-derived segments are
    simply unavailable (a ticket-only store still reports the ticket segments).
    """
    has_attrs = _has_column(con, "objects", "attributes")
    rows = con.execute(OBJECT_SQL_ATTRS if has_attrs else OBJECT_SQL).fetchall()
    sprints: dict[str, dict] = {}
    stories: list[Story] = []
    epic_objects: dict[str, dict] = {}
    epics = 0
    for row in rows:
        otype, oid, keys, actor, state, created, closed = row[:7]
        attributes = json.loads(row[7]) if has_attrs and len(row) > 7 and row[7] else {}
        if otype == "SPRINT":
            sprints[oid] = {
                "object_id": oid,
                "id": _sprint_id(oid),
                # prd/70 F-16: the number parsed at scrape time (`Sprint 352` ->
                # 352), absent for a store scraped before the attribute existed.
                "sprint_no": attributes.get("sprint_no"),
                "state": state,
                "start": to_naive_utc(created) if created else None,
                "end": to_naive_utc(closed) if closed else None,
                "planned_end": attributes.get("end_date"),
                "goal_class": attributes.get("goal_class"),
            }
        elif otype == "EPIC":
            epics += 1
            key = str((list(keys or [None]))[0] or str(oid).partition(":")[2])
            epic_objects[key] = {
                "key": key,
                "object_id": oid,
                "state": state,
                "created": to_naive_utc(created) if created else None,
                "closed": to_naive_utc(closed) if closed else None,
                "summary_class": attributes.get("summary_class"),
                # prd/86/87: the same identity/target attributes a story
                # carries, and its own links (empty when the store predates them).
                "target_start": attributes.get("target_start") or None,
                "target_end": attributes.get("target_end") or None,
                "target_start_field": attributes.get("target_start_field") or None,
                "target_end_field": attributes.get("target_end_field") or None,
                "assignee": attributes.get("assignee") or None,
                "reporter": attributes.get("reporter") or None,
                "owner_kind": attributes.get("owner_kind") or None,
                "links_out": list(attributes.get("links_out") or ()),
                "links_in": list(attributes.get("links_in") or ()),
                "events": [],
            }
        elif otype == "STORY":
            key = (list(keys or [None]))[0] or str(oid).partition(":")[2]
            stories.append(Story(
                object_id=oid,
                key=str(key),
                actor=actor,
                state=state,
                created=to_naive_utc(created) if created else None,
                closed=to_naive_utc(closed) if closed else None,
                points=attributes.get("points"),
                epic_key=attributes.get("epic_key"),
                summary_class=attributes.get("summary_class"),
                issue_type=(
                    attributes.get("issue_type") or attributes.get("issuetype")
                ),
                target_start=attributes.get("target_start") or None,
                target_end=attributes.get("target_end") or None,
                target_start_field=attributes.get("target_start_field") or None,
                target_end_field=attributes.get("target_end_field") or None,
                assignee=attributes.get("assignee") or None,
                reporter=attributes.get("reporter") or None,
                owner_kind=attributes.get("owner_kind") or None,
                links_out=list(attributes.get("links_out") or ()),
                links_in=list(attributes.get("links_in") or ()),
            ))
    if not stories:
        return JiraData(
            sprints=sprints, epics=epics, epic_objects=epic_objects,
            note=NO_JIRA_NOTE,
        )

    by_id = {story.object_id: story for story in stories}
    epic_by_id = {
        epic["object_id"]: epic for epic in epic_objects.values()
    }
    sprint_links: dict[str, list[str]] = defaultdict(list)
    for event_key, object_id in con.execute(SPRINT_LINK_SQL).fetchall():
        sprint_links[event_key].append(object_id)
    for key, ts, activity, actor, attrs, object_id, object_type in con.execute(
        STORY_EVENT_SQL
    ).fetchall():
        event = {
            "key": key,
            "ts": iso(ts),
            "_ts": ts,
            "activity": activity,
            "actor": actor,
            "attributes": json.loads(attrs) if attrs else {},
            # The sprint a membership event is about, as the object link: the
            # attribute carries the id too, but the link is the store's own
            # answer when a row was written by an older reducer.
            "sprints": tuple(sprint_links.get(key, ())),
        }
        if object_type == "EPIC":
            epic = epic_by_id.get(object_id)
            if epic is not None:
                epic["events"].append(event)
            continue
        story = by_id.get(object_id)
        if story is None:
            continue
        story.events.append(event)
    for story in stories:
        story.events.sort(key=lambda event: (event["_ts"], event["key"]))
    for epic in epic_by_id.values():
        epic["events"].sort(key=lambda event: (event["_ts"], event["key"]))

    prs_by_key: dict[str, list] = defaultdict(list)
    if court is not None:
        for state in court.prs:
            for key in state.pr.get("ticket_keys") or ():
                prs_by_key[str(key)].append(state)
    for story in stories:
        story.prs = prs_by_key.get(story.key, [])
        if court is not None:
            story.snapshot = court.snapshot

    return JiraData(
        stories=stories,
        sprints=sprints,
        epics=epics,
        epic_objects=epic_objects,
        events=sum(len(story.events) for story in stories),
    )


# --------------------------------------------------------------------------- #
# the review-thread reader (the hygiene/comment-tax postings)
# --------------------------------------------------------------------------- #
THREAD_SQL = (
    "SELECT object_id, repo, pr_id, state, created_at, closed_at,"
    " CAST(attributes AS VARCHAR) AS attrs FROM objects WHERE object_type = 'THREAD'"
    " ORDER BY object_id"
)


def _has_attributes(con) -> bool:
    """Older stores predate ``objects.attributes``; reads must degrade, not 503."""
    rows = con.execute(
        "SELECT column_name FROM information_schema.columns"
        " WHERE table_schema = 'main' AND table_name = 'objects'"
    ).fetchall()
    return any(row[0] == "attributes" for row in rows)


def load_threads(con) -> list[dict]:
    """Review threads with their closed labels (prd/16): type + outcome.

    Only ``comment_type`` / ``thread_outcome`` make the "comment tax" metric
    possible; a store ingested before the text classifier has neither, and the
    metric reports ``available: false`` rather than inventing a label.
    """
    if not _has_attributes(con):
        return []
    out: list[dict] = []
    for object_id, repo, pr_id, state, created, closed, attrs in con.execute(THREAD_SQL).fetchall():
        attributes = json.loads(attrs) if attrs else {}
        out.append({
            "object_id": object_id,
            "repo": repo,
            "pr_id": pr_id,
            "state": state,
            "created_at": to_naive_utc(created) if created else None,
            "closed_at": to_naive_utc(closed) if closed else None,
            "comment_type": attributes.get("comment_type"),
            "thread_outcome": attributes.get("thread_outcome"),
            # prd/70 F-10: *which* classifier produced those labels. The store
            # can carry ``mock-v1`` placeholder labels (deterministic hashes)
            # and later an imported model relabel (``ollama-v1``); the metric
            # must be able to disclose the difference instead of calling both
            # "a definite classifier read" (prd/16, data lifecycle).
            "classifier_version": attributes.get("classifier_version"),
            # prd/75: review / ci_notice / ci_finding / bot / bot_request /
            # admin. A store from before the taxonomy has no attribute, and the
            # safe reading is "review" (what every thread was assumed to be).
            "comment_kind": attributes.get("comment_kind") or "review",
            "severity": attributes.get("severity"),
            "anchor_class": attributes.get("anchor_class"),
        })
    return out


PR_SIZE_SQL = (
    "SELECT object_id, CAST(attributes AS VARCHAR) AS attrs"
    " FROM objects WHERE object_type = 'PR' ORDER BY object_id"
)


def _diff_size(attributes: dict) -> int | None:
    added = attributes.get("lines_added")
    removed = attributes.get("lines_removed")
    if (
        isinstance(added, int) and not isinstance(added, bool)
        and isinstance(removed, int) and not isinstance(removed, bool)
    ):
        return max(0, added) + max(0, removed)
    size = attributes.get("diff_size")
    if isinstance(size, int) and not isinstance(size, bool):
        return max(0, size)
    return None


def load_pr_sizes(con) -> dict[str, dict]:
    """The reference loader for ``PR object_id -> diff/lines size`` (moved
    here from analysis.rules so the shipped module no longer reads DuckDB for
    the policy lab)."""
    if not _has_column(con, "objects", "attributes"):
        return {}
    out: dict[str, dict] = {}
    for object_id, attrs in con.execute(PR_SIZE_SQL).fetchall():
        attributes = json.loads(attrs) if attrs else {}
        diff_size = _diff_size(attributes)
        if diff_size is None and attributes.get("lines_added") is None:
            continue
        out[object_id] = {
            "diff_size": diff_size,
            "lines_added": attributes.get("lines_added"),
            "lines_removed": attributes.get("lines_removed"),
        }
    return out
