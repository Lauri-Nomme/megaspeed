"""Analysis → suggested rules (prd/17): the "what should we change first" layer.

The event log already knows *what happened* (``ballcourt`` reconstructs who held
the ball). This module turns that into the product's headline output: a ranked
list of concrete, plain-language changes, each with its evidence and an
estimated cost in hours.

    events/objects ──► metrics ──► rule templates ──► ranked suggestions
                       (prd/17 §Metrics)  (threshold+severity)

Every metric prd/17 lists is computed from the store, in one pass:

======================  ==========================================================
``time_to_first_review`` first human review remark (approval/review note) − ``pr_opened``
``cycle_time``           ``pr_merged`` − ``pr_opened`` (median + p90)
``flow_efficiency``      active ÷ elapsed per PR, and the waiting-time split
``survival``             Kaplan–Meier time-to-merge with open/declined censored
``reviewer_responsiveness``  per person: review-ball vs author-ball hours
``rework_loops``         review rounds per PR, split by ``push_class``
``rebase_waste``         approvals lost where the causing push was ``pure_rebase``
``comment_tax``          threads by ``comment_type`` × ``thread_outcome``
``conformance``          merged with 0 approvals; PRs over N rounds
``sentinel_queue``       median wait on the mandatory approval (when roles exist)
``pr_size``              commits per PR (+ diff size when captured) vs review latency
``vacation_blocking``    per vacation: items that waited on the person, no delegation
``stacked_cascade``      prd/22: stack depth (median/max) + the rebases and re-review
                         hours a lower-PR update forced up every stack above it
``waiting_time_decomposition``  prd/21: the ticket segments, hours + efficiency each
                         (prd/29 splits merge→done around verification)
``carry_over``           prd/21: stories added to more than one sprint
``point_churn``          prd/21: ``pointed`` events after the story started
``worklog_cross_check``  prd/21: ``log_delay_bucket`` + logged vs active hours
``jira_conformance``     prd/21: started before refined, re-pointed after start
======================  ==========================================================

The blocks read **one shared window pass** (``_CourtPass``): the interval
grouping, the episode runs and the per-PR facts are built once per request and
every metric folds over them, so a new block costs a fold instead of a second
walk of the court (prd/73). A block called on its own builds its own pass, so
one metric still pays for one metric.

Every suggestion is ``{id, metric, title, evidence, suggestion, severity,
impact_hours}`` plus the ranking metadata (``rank``, ``confidence``,
``impact_score``, ``sample``, ``scope``). Each metric that measures items also
reports them: ``metrics.<name>.rows`` is the per-item list (a PR, a story or a
thread) with the numbers that metric used, its ``object_id`` and the ``tickets``
it names, so the Rules page can expand a suggestion into the items behind it
instead of stopping at a count (prd/26 P5). Ranking is **impact hours ×
confidence**, where confidence is a sample-size ramp (``n / 20``, capped at 1).
Person-level rules carry a pseudonym in ``scope`` and never a raw name — the
store cannot hold one.

Thresholds are v1 defaults, stated in the response and in the UI rather than
hidden: 24 h to first review, 72 h to merge, 3 review rounds, 10 commits or 400
changed lines for the size cap, 25% flow efficiency (below 10% is critical), and
one re-review round ≈ the median per-round share of a PR's cycle in the same
window. Flow efficiency credits each activity touch with 0.5 h of attention
rather than the whole wait it ended (see :func:`flow_efficiency`); the constant
is in the payload so the number can be recomputed. Diff size is optional: the
scrape-side capture (prd/16) is a separate task, so until ``PR.attributes``
carries ``lines_added``/``lines_removed`` (or ``diff_size``) the size metric uses
commit count alone and reports ``diff_size_pending: true``.

Censoring is treated properly, not noted away (product review #5): ``cycle_time``
keeps its merged-only median but carries the Kaplan–Meier estimate next to it,
and ``survival`` is the full-population metric (open PRs right-censored at the
snapshot, declined at their close).

Duration assumption: **business hours** when a calendar is attached (prd/19,
``analysis.calendar``), **wall-clock hours** otherwise. Every metric that turns
two timestamps into hours goes through ``court.business_hours(person, t1, t2)``,
so a wait over a weekend or a vacation no longer counts idle days; the response
says which mode answered (``hours_mode``). The calendar is attached by the
server per tenant (``data/<tenant>/calendar.yaml``), never by this module.

Read-only: this module reads the schema directly, like ``ballcourt``, so the
analysis views never depend on ingest refactors.
"""

from __future__ import annotations

import heapq
import json
import math
from collections import defaultdict
from datetime import date, datetime, timedelta

from analysis import advice
from analysis import aging as aging_analysis
from analysis import ballcourt
from analysis import jira as jira_analysis
from analysis import stack as stack_analysis
from analysis.effort import ACTIVE_PHASES, TOUCH_ACTIVITIES, TOUCH_HOURS
from analysis.jira import (
    CARRY_OVER_SHARE_TARGET, POINT_CHURN_SHARE_TARGET, SEGMENT_SHARE_CRITICAL,
    SEGMENT_SHARE_TARGET, WORKLOG_DELAY_TARGET_DAYS, WORKLOG_LATE_SHARE_TARGET,
    WORKLOG_RATIO_HIGH, WORKLOG_RATIO_LOW,
)
from analysis.survival import Observation, kaplan_meier
from analysis.vocabulary import (
    BUSINESS_HOURS_PER_DAY,
    CALENDAR,
    CI,
    REVIEW,
    SENTINEL_WAIT_DEFINITION,
)
from ingest.store import iso, to_naive_utc, utcnow

# v1 targets. Stated in every response that uses them (never a hidden constant).
TARGET_FIRST_REVIEW_HOURS = 24.0
#: prd/81: what the number measures, in the words the page prints. A first
#: review is a human review remark — a bot's CI comment is not one.
FIRST_REVIEW_BASIS = (
    "first human review remark; bots, admin and CI comments excluded"
)
TARGET_CYCLE_HOURS = 72.0
MAX_REVIEW_ROUNDS = 3
#: prd/46 §3: the *advice* target is the cap the policy lab's best scenario
#: uses (2 rounds) — a cap of 3 binds no PR in the 90-day cohort, so the rule
#: must not recommend it. The conformance metric keeps ``MAX_REVIEW_ROUNDS`` (3)
#: as its own, older threshold; the payload names both.
REVIEW_ROUND_CAP_TARGET = 2
# Flow efficiency (prd/05): the share of a PR's business-hour lifetime spent in
# active work. 25% is the common "good" threshold for software delivery; below
# 10% the process is almost all queue.
TARGET_FLOW_EFFICIENCY = 0.25
CRITICAL_FLOW_EFFICIENCY = 0.10
# A PR is "large" past either cap. 400 changed lines is the common review-size
# guideline; commits are the coarse proxy until diff size is captured. These are
# the *defaults*: prd/39 makes the caps a per-tenant setting, so every metric and
# rule takes a ``caps`` override and reports the caps it used.
SIZE_COMMIT_CAP = 10
SIZE_LINE_CAP = 400
# The API validates the same bounds; the analysis clamps defensively so a caller
# that bypasses the endpoint cannot turn a typo into "every PR is large".
SIZE_CAP_MIN = 1
SIZE_CAP_MAX = 10_000
# A histogram is for reading a knee, not for storing every value: ~18 buckets
# over [0, max] with the cap forced onto an edge, so the marker sits on a bar
# boundary. The raw sorted values still travel in the payload for exact re-bucketing.
SIZE_HISTOGRAM_BUCKETS = 18
DEFAULT_ROUND_HOURS = 24.0

REVIEW_ACTIONS = ("comment_added", "pr_approved")


# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #
def _hours(seconds: float) -> float:
    return round(max(0.0, seconds) / 3600.0, 2)


def _span_hours(court: ballcourt.BallCourt, person: str | None,
                t1: datetime, t2: datetime) -> float:
    """Business hours between two timestamps, for the person who held the ball.

    One helper for every metric that turns a duration into hours, so
    ``hours_mode`` cannot drift between metrics: the calendar is applied in
    exactly one place (``BallCourt.business_hours``) and falls back to elapsed
    time when the tenant has none.
    """
    return _hours(court.business_hours(person, t1, t2) * 3600.0)


#: What one request's shared work did, for the tests that pin the hoist
#: (prd/73): one walk of the court instead of one per block, one episode
#: run-walk for both ball kinds, and each cohort sorted once however many
#: statistics are read off it. ``reset_pass_counters`` zeroes them.
_PASS_COUNTERS = {"court_passes": 0, "episode_walks": 0, "cohort_sorts": 0}


class _Series:
    """A cohort's values, sorted once for every statistic read off it.

    ``_median``, ``_percentile`` and ``_p90`` used to sort their own copy, so a
    metric quoting a median, a p85 and a p90 sorted the same list three times
    (``cohort_sorts`` counts the sorts). One series answers all of them.
    """

    __slots__ = ("ordered",)

    def __init__(self, values=()):
        self.ordered = sorted(values)
        _PASS_COUNTERS["cohort_sorts"] += 1

    def __len__(self) -> int:
        return len(self.ordered)

    def median(self, digits: int = 2) -> float | None:
        ordered = self.ordered
        if not ordered:
            return None
        middle = len(ordered) // 2
        if len(ordered) % 2:
            return round(ordered[middle], digits)
        return round((ordered[middle - 1] + ordered[middle]) / 2.0, digits)

    def percentile(self, q: float, digits: int = 2) -> float | None:
        """Nearest-rank percentile: the value at or above ``q`` of the sample."""
        ordered = self.ordered
        if not ordered:
            return None
        index = max(0, min(len(ordered) - 1, math.ceil(q * len(ordered)) - 1))
        return round(ordered[index], digits)

    def p90(self, digits: int = 2) -> float | None:
        """Nearest-rank p90: the value at or above 90% of the sample."""
        return self.percentile(0.9, digits)


def _median(values: list[float], digits: int = 2) -> float | None:
    return _Series(values).median(digits)


def _p90(values: list[float]) -> float | None:
    """Nearest-rank p90: the value at or above 90% of the sample."""
    return _Series(values).p90()


def _pearson(xs: list[float], ys: list[float]) -> float | None:
    """Pearson correlation, or ``None`` when there is no variance to correlate."""
    n = min(len(xs), len(ys))
    if n < 3:
        return None
    x = [float(value) for value in xs[:n]]
    y = [float(value) for value in ys[:n]]
    mean_x = sum(x) / n
    mean_y = sum(y) / n
    cov = sum((a - mean_x) * (b - mean_y) for a, b in zip(x, y))
    var_x = sum((a - mean_x) ** 2 for a in x)
    var_y = sum((b - mean_y) ** 2 for b in y)
    if var_x <= 0 or var_y <= 0:
        return None
    return round(cov / math.sqrt(var_x * var_y), 3)


def _cap(value, default: int) -> int:
    """One validated size cap: an int in ``[SIZE_CAP_MIN, SIZE_CAP_MAX]``."""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    if isinstance(value, bool):            # True is not a cap
        return default
    return max(SIZE_CAP_MIN, min(SIZE_CAP_MAX, number))


def size_caps(caps: dict | None = None) -> dict:
    """The PR-size caps a metric/rule evaluates against (prd/39).

    ``None`` or a missing key means the v1 default, so every existing caller
    keeps the old 10 / 400 behaviour; the endpoint passes the tenant's chosen
    caps and the rule re-evaluates against them. The response always carries the
    caps it used, so a number can never be read against the wrong threshold.
    """
    caps = caps or {}
    return {
        "commits": _cap(caps.get("commits"), SIZE_COMMIT_CAP),
        "lines": _cap(caps.get("lines"), SIZE_LINE_CAP),
    }


def default_size_caps() -> dict:
    """The stated v1 defaults, for the UI's "reset" and the API payload."""
    return {"commits": SIZE_COMMIT_CAP, "lines": SIZE_LINE_CAP}


def _push_class(event: dict) -> str:
    return (event.get("attributes") or {}).get("push_class") or "other"


def _overlap(interval, start: datetime, end: datetime) -> bool:
    return interval.measured and interval.start < end and interval.end > start


def window_for(
    court: ballcourt.BallCourt,
    days: float | None = None,
    jira: jira_analysis.JiraData | None = None,
) -> tuple[datetime, datetime]:
    """The analysis window: items *created* inside it are the cohort.

    The rule lives in :func:`ballcourt.window_bounds` (prd/96 11.2): both ends
    are inclusive; an explicit ``days`` is the **requested** length anchored at
    the snapshot, so a young store still reports the window that was asked for;
    "all time" runs from the first observation to the snapshot.

    Unlike ``ballcourt.window_from_events`` the all-time floor also includes the
    earliest PR creation, so a PR with no events yet still belongs to an
    "all time" window. ``jira`` extends the earliest edge to the first story: a
    Jira-only store has no PRs and no intervals, so without it "all time" would
    collapse to the snapshot and the ticket metrics would report an empty window
    on a full store.

    The floor is only read for an all-time window (port-review-2 rec 9): an
    explicit ``days`` anchors at the snapshot and discards it, so the court's
    graph and the Jira layer stay unread for a window that does not need them.
    """
    if days:
        return ballcourt.window_bounds(court.snapshot, days, None)
    first_pr = min((s.pr["created_ts"] for s in court.prs), default=None)
    first_interval = min((i.start for i in court.intervals), default=None)
    first_story = min(
        (story.start for story in (jira.stories if jira else ()) if story.start),
        default=None,
    )
    first = min(
        (t for t in (first_pr, first_interval, first_story) if t is not None),
        default=court.snapshot,
    )
    return ballcourt.window_bounds(court.snapshot, days, first)


def cohort(court: ballcourt.BallCourt, window: tuple[datetime, datetime]) -> list:
    """PRs opened in the window — the denominator every metric reports."""
    start, end = window
    return [state for state in court.prs if start <= state.pr["created_ts"] <= end]


def _rounds(state) -> tuple[list[dict], list[dict]]:
    """The events that count as review rounds (``concepts.md`` §6, prd/40).

    One definition for the whole product: after the first review, excluding a
    ``pure_rebase`` that lost no approval and excluding a push-induced
    ``pr_unapproved`` (the same round as its push). ``ballcourt`` owns it so the
    ticket view (``analysis/jira``) cannot drift from the rules page.
    """
    return ballcourt.review_round_events(state)


def _pr_row(pr: dict, **extra) -> dict:
    """One PR as a drill-down item (prd/26 P5).

    Every metric that measures PRs reports its items in this one shape, so the
    Rules page can expand any suggestion into the *same* dense table and link
    each row: ``object_id`` is the store's identity, ``tickets`` are the keys
    the PR names (the UI links the PR's own story page), and
    ``repo``/``number``/``id`` are its label. A metric adds its own numbers on
    top (``hours``, ``rounds``, ``over_target``, …) and marks the rows the rule
    is about with ``affected``.
    """
    row = {
        "kind": "pr",
        "object_id": pr["object_id"],
        "repo": pr["repo"],
        "number": pr["pr_id"],
        "id": f"{pr['repo'].split('/')[-1]}#{pr['pr_id']}",
        "tickets": list(pr.get("ticket_keys") or ()),
        "state": pr["state"] if pr["closed_ts"] else "open",
    }
    row.update(extra)
    return row


def _drill_order(rows: list[dict]) -> list[dict]:
    """Impact first: wait-hours descending, then affected, then a stable identity.

    concepts.md §6 / prd/37 §3: a drill-down is "the items behind the number",
    and the worst item must be the first row — sorted by the wait it carries,
    never by key. ``affected`` breaks ties in favour of the items the rule is
    about, so a metric that mixes in unaffected context rows still leads with
    the evidence.
    """
    rows.sort(key=lambda row: (
        -float(row.get("hours") or row.get("wait_hours") or row.get("slip_hours") or 0.0),
        not row.get("affected", False),
        str(row.get("id") or row.get("key") or row.get("object_id") or ""),
        # The last resort must be total. A per-(person, PR) row ties on the
        # object id with another reviewer of the same PR and the same hours,
        # and without this the order fell through to the dict's insertion
        # order -- which is hash order, so the same request answered in a
        # different order under a different PYTHONHASHSEED.
        str(row.get("person") or ""),
    ))
    return rows


# --------------------------------------------------------------------------- #
# one pass per request: the window every block reads
# --------------------------------------------------------------------------- #
_UNSET = object()


class _PrFacts:
    """The per-PR facts several blocks read, each computed at most once.

    Five blocks used to scan the same PR's events for the same things: the
    first human review (``ballcourt.first_review``), the review rounds
    (``ballcourt.review_round_events``, which scans for the first review
    again), the approval list, and the two spans a PR's hours are priced on.
    One facts object per PR answers all of them for the request.

    Laziness is what keeps a single-metric caller paying for one metric: a
    block that reads only ``rounds`` never builds the approval list.
    """

    __slots__ = (
        "court", "state", "pr", "_first", "_round_events", "_approvals",
        "_excluded", "_closed_hours", "_age_hours", "_first_hours",
    )

    def __init__(self, court: ballcourt.BallCourt, state) -> None:
        self.court = court
        self.state = state
        self.pr = state.pr
        self._first = _UNSET
        self._round_events = None
        self._approvals = None
        self._excluded = None
        self._closed_hours = _UNSET
        self._age_hours = _UNSET
        self._first_hours = _UNSET

    @property
    def object_id(self) -> str:
        return self.pr["object_id"]

    @property
    def first(self) -> dict | None:
        """The earliest human review remark (prd/81), or ``None``."""
        if self._first is _UNSET:
            self._first = ballcourt.first_review(self.state)
        return self._first

    @property
    def first_review_hours(self) -> float | None:
        """Open → first review, on the reviewer's calendar."""
        if self._first_hours is _UNSET:
            first = self.first
            self._first_hours = (
                _span_hours(
                    self.court, first["actor"], self.pr["created_ts"], first["_ts"],
                )
                if first is not None else None
            )
        return self._first_hours

    @property
    def _rounds(self) -> tuple[list[dict], list[dict]]:
        if self._round_events is None:
            self._round_events = ballcourt.review_round_events(self.state)
        return self._round_events

    @property
    def pushes(self) -> list[dict]:
        return self._rounds[0]

    @property
    def unapprovals(self) -> list[dict]:
        return self._rounds[1]

    @property
    def rounds(self) -> int:
        pushes, unapprovals = self._rounds
        return len(pushes) + len(unapprovals)

    @property
    def approvals(self) -> list[dict]:
        """Every ``pr_approved`` event on the PR (conformance's whole sample)."""
        if self._approvals is None:
            self._approvals = [
                event for event in self.state.events
                if event["activity"] == "pr_approved"
            ]
        return self._approvals

    @property
    def excluded_rounds(self) -> dict[str, int]:
        """What ``#pr_pushed + #pr_unapproved`` would have over-counted."""
        if self._excluded is None:
            first = self.first
            cutoff = first["_ts"] if first is not None else None
            pre_first_review = 0
            pure_rebase = 0
            push_unapprovals = 0
            for event in self.state.events:
                activity = event["activity"]
                if activity not in ("pr_pushed", "pr_unapproved"):
                    continue
                if cutoff is None or event["_ts"] < cutoff:
                    pre_first_review += 1
                    continue
                attributes = event.get("attributes") or {}
                if activity == "pr_pushed":
                    if (
                        attributes.get("push_class") == "pure_rebase"
                        and not attributes.get("approvals_lost")
                    ):
                        pure_rebase += 1
                elif attributes.get("cause") == "push":
                    push_unapprovals += 1
            self._excluded = {
                "pre_first_review": pre_first_review,
                "pure_rebase": pure_rebase,
                "push_unapprovals": push_unapprovals,
            }
        return self._excluded

    @property
    def closed_hours(self) -> float | None:
        """Created → closed, when the PR is closed (cycle time, survival)."""
        if self._closed_hours is _UNSET:
            closed = self.pr["closed_ts"]
            self._closed_hours = (
                _span_hours(self.court, None, self.pr["created_ts"], closed)
                if closed is not None else None
            )
        return self._closed_hours

    @property
    def age_hours(self) -> float | None:
        """Created → the snapshot, when the PR is still open (its censored age)."""
        if self._age_hours is _UNSET:
            closed = self.pr["closed_ts"]
            self._age_hours = (
                None if closed is not None
                else _span_hours(
                    self.court, None, self.pr["created_ts"], self.court.snapshot,
                )
            )
        return self._age_hours


class _CourtPass:
    """One window of one court, walked once, read by every block.

    ``metrics`` builds one and hands it to each block. Every walk it caches —
    the intervals grouped per PR (all of them, and the window's in start order),
    the episode runs, and the per-PR facts five blocks used to rescan for — is a
    walk each block used to pay for on its own, over the same 34,721 intervals
    (prd/73). A block called on its own still builds its own pass, so no public
    signature changes and a single metric pays for itself alone.
    """

    __slots__ = (
        "court", "window", "start", "end", "_by_pr", "_by_pr_window",
        "_pr_meta", "_pr_by_label", "_cohort", "_cohort_ids", "_facts",
        "_episodes", "_pending", "_survival", "_merged_pairs",
    )

    def __init__(self, court: ballcourt.BallCourt, window) -> None:
        self.court = court
        self.window = window
        self.start, self.end = window
        self._by_pr = None
        self._by_pr_window = None
        self._pr_meta = None
        self._pr_by_label = None
        self._cohort = None
        self._cohort_ids = None
        self._facts: dict[int, _PrFacts] = {}
        self._episodes = None
        self._pending = None
        self._survival = None
        self._merged_pairs = None
        _PASS_COUNTERS["court_passes"] += 1

    # -- the cohort ------------------------------------------------------- #
    def cohort(self) -> list:
        """PRs opened in the window — the denominator every metric reports."""
        if self._cohort is None:
            self._cohort = cohort(self.court, self.window)
        return self._cohort

    def cohort_ids(self) -> set[str]:
        if self._cohort_ids is None:
            self._cohort_ids = {
                state.pr["object_id"] for state in self.cohort()
            }
        return self._cohort_ids

    # -- the PR index ------------------------------------------------------ #
    def pr_meta(self) -> dict[str, dict]:
        """``object_id -> the PR row``, for the row builders."""
        if self._pr_meta is None:
            self._pr_meta = {
                state.pr["object_id"]: state.pr for state in self.court.prs
            }
        return self._pr_meta

    def pr_by_label(self) -> dict[str, dict]:
        """``PR:repo#number -> the PR row``, the label a THREAD carries."""
        if self._pr_by_label is None:
            self._pr_by_label = {
                f"PR:{state.pr['repo']}#{state.pr['pr_id']}": state.pr
                for state in self.court.prs
            }
        return self._pr_by_label

    def facts(self, state) -> _PrFacts:
        """The PR's shared facts, built on first use."""
        key = id(state)
        entry = self._facts.get(key)
        if entry is None:
            entry = self._facts[key] = _PrFacts(self.court, state)
        return entry

    # -- the intervals ----------------------------------------------------- #
    def by_pr(self) -> dict[str, list]:
        """``object_id -> the PR's measured intervals``, in the court's order.

        Not window-scoped: a PR's elapsed hours are all of its intervals, so a
        reader that prices a cycle reads the whole timeline and the window only
        decides *which* PRs are in the cohort.
        """
        if self._by_pr is None:
            by_pr: dict[str, list] = {}
            for interval in self.court.intervals:
                entry = by_pr.get(interval.object_id)
                if entry is None:
                    by_pr[interval.object_id] = entry = []
                entry.append(interval)
            self._by_pr = by_pr
        return self._by_pr

    def by_pr_window(self) -> dict[str, list]:
        """``object_id -> the intervals that overlap the window``, in start order."""
        if self._by_pr_window is None:
            start, end = self.start, self.end
            by_pr: dict[str, list] = {}
            for interval in self.court.intervals:
                if interval.measured and interval.start < end and interval.end > start:
                    entry = by_pr.get(interval.object_id)
                    if entry is None:
                        by_pr[interval.object_id] = entry = []
                    entry.append(interval)
            for entry in by_pr.values():
                entry.sort(key=lambda interval: interval.start)
            self._by_pr_window = by_pr
        return self._by_pr_window

    # -- the episode runs -------------------------------------------------- #
    def episodes(self) -> tuple[list[dict], list[dict]]:
        """``(review, author)`` episode runs, both kinds in one interval walk.

        ``rules._episodes`` walked the window's intervals twice — once for the
        review ball and once for the author's — and ``reviewer_responsiveness`
        is its only caller that needs both, so the two kinds are built together
        (prd/40, S12): one sample per consecutive run of intervals in which the
        same person held the same ball on the same PR.
        """
        if self._episodes is None:
            self._episodes = self._build_episodes()
        return self._episodes

    def _build_episodes(self) -> tuple[list[dict], list[dict]]:
        _PASS_COUNTERS["episode_walks"] += 1
        bots = self.court.bots
        review_out: list[dict] = []
        author_out: list[dict] = []
        for object_id, intervals in self.by_pr_window().items():
            open_review: dict[str, dict] = {}
            open_author: dict[str, dict] = {}
            # The holders a run was opened with. An interval that holds the ball
            # for the same people only extends their runs, which is the common
            # case: a run changes holders when someone answers, not whenever an
            # event splits an interval (S12).
            review_key: tuple[str, ...] = ()
            for interval in intervals:
                author = interval.author
                hours = interval.hours
                holder_hours = interval.holder_hours
                current = tuple(
                    person for person in interval.person_holders
                    if person != author
                )
                if current:
                    if current == review_key:
                        for person in current:
                            entry = open_review[person]
                            wait = holder_hours[person] if person in holder_hours else hours
                            entry["hours"] += wait
                            entry["intervals"] += 1
                            if wait > entry["longest_hours"]:
                                entry["longest_hours"] = wait
                            entry["last_ts"] = interval.end
                    else:
                        for person in list(open_review):
                            if person not in current:
                                review_out.append(open_review.pop(person))
                        for person in current:
                            entry = open_review.get(person)
                            if entry is None:
                                entry = open_review[person] = {
                                    "person": person,
                                    "object_id": object_id,
                                    "hours": 0.0,
                                    "intervals": 0,
                                    "longest_hours": 0.0,
                                    "first_ts": interval.start,
                                    "last_ts": interval.end,
                                }
                            wait = holder_hours[person] if person in holder_hours else hours
                            entry["hours"] += wait
                            entry["intervals"] += 1
                            if wait > entry["longest_hours"]:
                                entry["longest_hours"] = wait
                            entry["last_ts"] = interval.end
                        review_key = current
                elif open_review:
                    review_out.extend(open_review.values())
                    open_review = {}
                    review_key = ()
                if interval.author_open and author not in bots:
                    entry = open_author.get(author)
                    if entry is None:
                        for person in list(open_author):
                            if person != author:
                                author_out.append(open_author.pop(person))
                        entry = open_author[author] = {
                            "person": author,
                            "object_id": object_id,
                            "hours": 0.0,
                            "intervals": 0,
                            "longest_hours": 0.0,
                            "first_ts": interval.start,
                            "last_ts": interval.end,
                        }
                    wait = holder_hours[author] if author in holder_hours else hours
                    entry["hours"] += wait
                    entry["intervals"] += 1
                    if wait > entry["longest_hours"]:
                        entry["longest_hours"] = wait
                    entry["last_ts"] = interval.end
                elif open_author:
                    author_out.extend(open_author.values())
                    open_author = {}
            review_out.extend(open_review.values())
            author_out.extend(open_author.values())
        return review_out, author_out

    # -- the store-scoped facts the blocks share --------------------------- #
    def pending_at_close(self) -> dict[str, frozenset[str]]:
        """Reviewers still pending at merge (S7); one walk of the court's tails."""
        if self._pending is None:
            self._pending = ballcourt.pending_at_close(self.court)
        return self._pending

    def survival(self) -> dict:
        """``time_to_merge``, built once: ``cycle_time`` quotes its median."""
        if self._survival is None:
            self._survival = time_to_merge(self.court, self.window, shared=self)
        return self._survival

    def merged_round_pairs(self) -> list[tuple[float, float]]:
        """``(rounds, cycle hours)`` for merged PRs with a measured cycle."""
        if self._merged_pairs is None:
            pairs: list[tuple[float, float]] = []
            for state in self.cohort():
                facts = self.facts(state)
                hours = facts.closed_hours
                if hours is None or facts.pr["state"] != "merged":
                    continue
                if facts.pr["closed_ts"] <= facts.pr["created_ts"]:
                    continue
                pairs.append((float(facts.rounds), hours))
            self._merged_pairs = pairs
        return self._merged_pairs


def _first_review_candidate(state) -> dict | None:
    """The earliest non-author review-*shaped* event, whatever its verdict.

    ``comment_added`` / ``pr_approved`` by anyone but the author, bots included.
    Used only to attribute an *excluded* candidate (a bot, an unlabelled
    comment), never as a metric sample (prd/81).
    """
    opened = state.pr["created_ts"]
    return next(
        (
            event for event in state.events
            if event["_ts"] >= opened
            and event["activity"] in REVIEW_ACTIONS
            and event["actor"] != state.pr["actor"]
        ),
        None,
    )


def _slope(pairs: list[tuple[float, float]]) -> float | None:
    if len(pairs) < 3:
        return None
    xs = [x for x, _ in pairs]
    ys = [y for _, y in pairs]
    mean_x = sum(xs) / len(xs)
    mean_y = sum(ys) / len(ys)
    variance = sum((value - mean_x) ** 2 for value in xs)
    if variance <= 0:
        return None
    return round(
        sum((x - mean_x) * (y - mean_y) for x, y in pairs) / variance, 2
    )


ROUND_COST_BASIS = "median PR cycle time ÷ its review rounds"
ROUND_SLOPE_BASIS = (
    "marginal hours per extra round (regression over merged PRs) — the same "
    "basis as 'each extra round adds' on the round-cap rule"
)


def review_cost(court: ballcourt.BallCourt, window,
                shared: "_CourtPass | None" = None) -> dict:
    """One price for a review round, on one basis (prd/55 §3).

    The Rules page used to quote two numbers for the same concept: the target
    line's "one review round ≈ 1 d 6 h" (median cycle ÷ its rounds) and the
    round-cap card's "each extra round adds ≈ 6 h" (the regression slope). The
    slope is the number the rule actually ranks on, so it is the number the
    target line quotes too; the median-per-round figure remains the fallback
    when there are too few merged PRs for a slope.
    """
    pass_ = shared or _CourtPass(court, window)
    pairs = pass_.merged_round_pairs()
    slope = _slope(pairs)
    if slope is not None and slope > 0:
        return {
            "hours_per_round": max(1.0, slope),
            "basis": ROUND_SLOPE_BASIS,
            "n": len(pairs),
        }
    per_round: list[float] = []
    for state in pass_.cohort():
        facts = pass_.facts(state)
        if facts.pr["closed_ts"] is None:
            continue
        rounds = facts.rounds
        if rounds <= 0:
            continue
        per_round.append(facts.closed_hours / rounds)
    if per_round:
        return {
            "hours_per_round": max(1.0, _median(per_round) or DEFAULT_ROUND_HOURS),
            "basis": ROUND_COST_BASIS,
            "n": len(per_round),
        }
    start, end = window
    waits = [
        i.hours for i in court.intervals
        if i.ball == REVIEW and _overlap(i, start, end)
    ]
    return {
        "hours_per_round": max(1.0, _median(waits) or DEFAULT_ROUND_HOURS),
        "basis": "median review-queue wait (no closed PR with rounds yet)",
        "n": len(waits),
    }
PR_SIZE_SQL = (
    "SELECT object_id, CAST(attributes AS VARCHAR) AS attrs"
    " FROM objects WHERE object_type = 'PR' ORDER BY object_id"
)


def _has_attributes(con) -> bool:
    """Older stores predate ``objects.attributes``; reads must degrade, not 503."""
    rows = con.execute(
        "SELECT column_name FROM information_schema.columns"
        " WHERE table_schema = 'main' AND table_name = 'objects'"
    ).fetchall()
    return any(row[0] == "attributes" for row in rows)


def load_bots(con) -> set[str]:
    """Pseudonyms that are bots (``actor_kind`` on the PERSON object).

    One implementation for the whole product (``ballcourt.load_bots``): the
    ball-court uses it to keep bots out of every holder set, and the rules use
    it to keep them out of the person-level aggregates. A bot's queue is not a
    person to coach, and its waits are not a human's.
    """
    return ballcourt.load_bots(con)


def _diff_size(attributes: dict) -> int | None:
    """Changed lines: ``lines_added + lines_removed`` or a combined ``diff_size``.

    Both are optional (the scrape-side capture is a separate task); a missing
    value is ``None``, never an invented zero.
    """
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
    """``PR object_id -> {diff_size, lines_added, lines_removed}`` when present.

    Commit counts come from the COMMIT objects (``ballcourt`` already groups
    them); this reader only supplies the optional diff size.
    """
    if not _has_attributes(con):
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


# --------------------------------------------------------------------------- #
# metrics (prd/17 §Metrics) — each one is independently testable
# --------------------------------------------------------------------------- #
def time_to_first_review(court: ballcourt.BallCourt, window,
                          shared: "_CourtPass | None" = None) -> dict:
    """``first human review remark − pr_opened`` per PR (prd/81).

    A **first review** is the earliest event that is all of: by a human (the
    actor is not in ``court.bots``), not the author, and either a
    ``pr_approved`` (an approval is a review) or a ``comment_added`` whose
    linked THREAD the store labelled ``review``.

    The metric used to take the first comment by any non-author, which made a
    CI bot the "first reviewer" on most PRs and priced the bot's speed
    (prd/81): the headline said minutes while the drill-down showed days.
    Bots, ``admin`` / ``bot_request`` / ``ci_notice`` / ``ci_finding`` threads
    and comments with no resolvable label are excluded — deliberately *not*
    replaced by a "first feedback" metric, which would measure the same CI bot.

    The exclusions are auditable rather than silent:

    * ``missing`` — PRs with no human review observed (larger and honest now);
    * ``bots_skipped`` — PRs whose first non-author review-shaped event was a
      bot's (whether a human reviewed later or never);
    * ``unlabeled_skipped`` — PRs whose first candidate was a comment with no
      thread label, which cannot be shown to be a review.

    ``by_reviewer`` is human-only by construction; ``rows`` stays the per-PR
    drill-down.
    """
    pass_ = shared or _CourtPass(court, window)
    samples: list[float] = []
    by_reviewer: dict[str, list[float]] = defaultdict(list)
    missing = 0
    bots_skipped = 0
    unlabeled_skipped = 0
    rows: list[dict] = []
    for state in pass_.cohort():
        pr = state.pr
        facts = pass_.facts(state)
        first = facts.first
        candidate = _first_review_candidate(state)
        # The candidate is the event the old metric would have taken. When it
        # is not the first review, say which exclusion removed it — a bot, or a
        # comment with no resolvable thread label. Labeled admin/CI kinds are
        # excluded by the rule itself and are not counted here.
        if candidate is not None and candidate is not first:
            if candidate["actor"] in court.bots:
                bots_skipped += 1
            elif (
                candidate["activity"] == "comment_added"
                and not candidate.get("comment_kind")
            ):
                unlabeled_skipped += 1
        if first is None:
            missing += 1
            rows.append(_pr_row(
                pr, reviewer=None, first_review_hours=None, over_target=False,
                missing_review=True, affected=False,
            ))
            continue
        hours = facts.first_review_hours
        samples.append(hours)
        if first["actor"] not in court.bots:
            by_reviewer[first["actor"]].append(hours)
        rows.append(_pr_row(
            pr, reviewer=first["actor"], first_review_hours=hours,
            over_target=hours > TARGET_FIRST_REVIEW_HOURS,
            missing_review=False, affected=hours > TARGET_FIRST_REVIEW_HOURS,
        ))
    series = _Series(samples)
    return {
        "n": len(samples),
        "missing": missing,
        "bots_skipped": bots_skipped,
        "unlabeled_skipped": unlabeled_skipped,
        "median_hours": series.median(),
        "p90_hours": series.p90(),
        "target_hours": TARGET_FIRST_REVIEW_HOURS,
        "over_target": sum(1 for h in samples if h > TARGET_FIRST_REVIEW_HOURS),
        # prd/81: the one-sentence definition the page can print, so the
        # exclusion is named where the number is read.
        "basis": FIRST_REVIEW_BASIS,
        "bots_excluded": sorted(court.bots),
        "by_reviewer": {
            person: {"n": len(values), "median_hours": _median(values)}
            for person, values in sorted(by_reviewer.items())
        },
        # prd/26 P5: the items behind the number, so "16 PRs past 3 rounds" can
        # be opened into the 16 PRs.
        "rows": _drill_order(rows),
    }


def cycle_time(court: ballcourt.BallCourt, window,
               shared: "_CourtPass | None" = None) -> dict:
    """``pr_merged.ts − pr_opened.ts`` for PRs merged in the cohort.

    The median/p90 are **conditional on merging**: an open PR has no end yet, so
    it cannot enter the sample, and a declined PR never will. Dropping them
    silently is exactly the censoring bias prd/05 warns about (product review
    #5), so the metric reports the excluded population next to the number:

    * ``censored.open`` — still running at the snapshot (right-censored): their
      current age is a lower bound on the cycle time they will have;
    * ``censored.declined`` — closed without merging: excluded by definition,
      not censored.

    ``n`` stays the merged sample the median is computed over; ``cohort`` is the
    denominator. Nothing here pretends the median is a full-population number.
    """
    pass_ = shared or _CourtPass(court, window)
    samples: list[float] = []
    open_ages: list[float] = []
    declined = 0
    rows: list[dict] = []
    states = pass_.cohort()
    for state in states:
        pr = state.pr
        facts = pass_.facts(state)
        if pr["closed_ts"] is None:
            hours = facts.age_hours
            open_ages.append(hours)
            rows.append(_pr_row(
                pr, hours=hours, censored=True, declined=False, merged=False,
                over_target=hours > TARGET_CYCLE_HOURS,
                affected=hours > TARGET_CYCLE_HOURS,
            ))
            continue
        hours = facts.closed_hours
        if pr["state"] != "merged":
            declined += 1
            rows.append(_pr_row(
                pr, hours=hours, censored=True, declined=True, merged=False,
                over_target=False, affected=False,
            ))
            continue
        samples.append(hours)
        rows.append(_pr_row(
            pr, hours=hours, censored=False, declined=False, merged=True,
            over_target=hours > TARGET_CYCLE_HOURS,
            affected=hours > TARGET_CYCLE_HOURS,
        ))
    series = _Series(samples)
    return {
        "n": len(samples),
        "median_hours": series.median(),
        "p85_hours": series.percentile(0.85),
        "p90_hours": series.p90(),
        "target_hours": TARGET_CYCLE_HOURS,
        "over_target": sum(1 for h in samples if h > TARGET_CYCLE_HOURS),
        "cohort": len(states),
        "rows": _drill_order(rows),
        "censored": {
            "open": len(open_ages),
            "declined": declined,
            "open_median_age_hours": _median(open_ages),
            "open_over_target": sum(1 for h in open_ages if h > TARGET_CYCLE_HOURS),
            "note": (
                "median/p90 are over merged PRs only; open PRs are right-censored "
                "(still running) and declined PRs never merge, so neither is in "
                "the sample — metrics.survival is the censoring-aware estimate"
            ),
        },
        # product review #5: the proper estimate travels next to the merged-only
        # one, so a reader cannot quote the flattering number alone. One
        # survival fit per request, read by this metric and by ``metrics``.
        "survival_median_hours": pass_.survival()["median_hours"],
        "survival_estimator": "Kaplan–Meier",
    }


def _within(stamp: datetime, spans: list[tuple[datetime, datetime]]) -> bool:
    """Is ``stamp`` inside one of ``spans`` (inclusive, so a boundary counts)?"""
    return any(start <= stamp <= end for start, end in spans)


def flow_efficiency(court: ballcourt.BallCourt, window,
                    shared: "_CourtPass | None" = None) -> dict:
    """Flow efficiency (prd/05): active ÷ elapsed, per PR and for the process.

    The waiting-time decomposition asks one blunt question — of a PR's lifetime,
    how much was *work* and how much was *queue*? The interval model already
    answers it per phase, so this metric only has to classify:

    * **active** — the author is demonstrably working: an ``active`` interval
      (commits inside it, a content push, an author reply) or a ``rebasing``
      one (a rebase is work, even when it is rework — reported separately as
      ``rework_hours``);
    * **waiting** — everything else: ``review``, ``ci``, an author holding the
      ball with no commits, and the unobserved tail of an open PR (no events
      since; the honest label for "nothing happened").

    Reviewer comments and approvals are **point-in-time touches**, not
    durations: they end a wait, they do not fill it. Crediting the wait a touch
    ended would make every reviewed PR ~100% active, so a touch that is not
    already inside measured work is credited with :data:`TOUCH_HOURS` of
    attention instead. Both numbers travel in the payload
    (``active_hours`` + ``touch_hours`` = ``working_hours``), so a reader who
    disagrees with the constant can recompute the headline from the same facts.

    ``efficiency`` is per PR; ``aggregate_efficiency`` is the process number
    (Σ working ÷ Σ elapsed) and is what a long PR pulls down. ``elapsed`` is the
    sum of the PR's measured intervals — business hours when a calendar is
    attached, so numerator and denominator share one clock and active can never
    exceed elapsed by construction.
    """
    pass_ = shared or _CourtPass(court, window)
    states = pass_.cohort()
    by_pr = pass_.by_pr()

    rows: list[dict] = []
    efficiencies: list[float] = []
    measured: list[float] = []
    elapsed_all: list[float] = []
    active_all: list[float] = []
    waiting_all: list[float] = []
    total = {"elapsed": 0.0, "active": 0.0, "touch": 0.0, "working": 0.0,
             "waiting": 0.0, "rework": 0.0}
    waiting_by_phase: dict[str, float] = defaultdict(float)
    touches_total = 0
    credited_total = 0
    clamped = 0
    active_intervals = 0

    for state in states:
        pr = state.pr
        intervals = by_pr.get(pr["object_id"], [])
        active = 0.0
        rework = 0.0
        # ``sum()`` is compensated for floats (CPython 3.12's Neumaier), so the
        # hours are summed as a list and the walk below reads the same values:
        # ``elapsed`` must stay byte-identical to the pre-hoist metric.
        hours_list = [interval.hours for interval in intervals]
        elapsed = sum(hours_list)
        spans: list[tuple[datetime, datetime]] = []
        for interval, hours in zip(intervals, hours_list):
            if interval.phase in ACTIVE_PHASES:
                active += hours
                active_intervals += 1
                spans.append((interval.start, interval.end))
                if interval.phase == "rebasing":
                    rework += hours
            else:
                waiting_by_phase[interval.phase] += hours
        if not intervals:                      # no events at all: the age is all we know
            elapsed = _span_hours(
                court, None, pr["created_ts"], pr["closed_ts"] or court.snapshot
            )
        touches = [
            event for event in state.events
            if event["activity"] in TOUCH_ACTIVITIES and event["_ts"] >= pr["created_ts"]
        ]
        credited = [event for event in touches if not _within(event["_ts"], spans)]
        touch_hours = len(credited) * TOUCH_HOURS
        working = active + touch_hours
        if working > elapsed:
            working = elapsed
            clamped += 1
        waiting = max(0.0, elapsed - active)
        efficiency = round(working / elapsed, 4) if elapsed > 0 else None

        total["elapsed"] += elapsed
        total["active"] += active
        total["touch"] += touch_hours
        total["working"] += working
        total["waiting"] += waiting
        total["rework"] += rework
        touches_total += len(touches)
        credited_total += len(credited)
        if elapsed > 0 and efficiency is not None:
            efficiencies.append(efficiency)
            measured.append(round(active / elapsed, 4))
            elapsed_all.append(elapsed)
            active_all.append(active)
            waiting_all.append(waiting)

        rows.append({
            "kind": "pr",
            "object_id": pr["object_id"],
            "id": f"{pr['repo'].split('/')[-1]}#{pr['pr_id']}",
            "repo": pr["repo"],
            "number": pr["pr_id"],
            # prd/26 P5: the drill-down links the PR's own story page
            "tickets": list(pr.get("ticket_keys") or ()),
            "author": pr["actor"],
            "state": pr["state"] if pr["closed_ts"] else "open",
            "elapsed_hours": round(elapsed, 2),
            "active_hours": round(active, 2),
            "rework_hours": round(rework, 2),
            "touch_hours": round(touch_hours, 2),
            "working_hours": round(working, 2),
            "waiting_hours": round(waiting, 2),
            "efficiency": efficiency,
            "measured_efficiency": (
                round(active / elapsed, 4) if elapsed > 0 else None
            ),
            "touches": len(touches),
            "credited_touches": len(credited),
            # one canonical count: the PR's COMMIT objects. Summing the
            # intervals' commits dropped a commit that landed at the open
            # instant (prd/43 §5: one PR, one set of numbers).
            "commits": len(state.commits),
            # the same "excess waiting" the flow-efficiency rule prices, per PR
            "affected": bool(
                elapsed > 0
                and waiting > elapsed * (1 - TARGET_FLOW_EFFICIENCY)
            ),
        })

    rows.sort(key=lambda row: (
        row["efficiency"] if row["efficiency"] is not None else 2.0, row["object_id"]
    ))
    elapsed_total = total["elapsed"]
    aggregate = round(total["working"] / elapsed_total, 4) if elapsed_total > 0 else None
    by_state: dict[str, list[float]] = defaultdict(list)
    for row in rows:
        if row["efficiency"] is not None:
            by_state[row["state"]].append(row["efficiency"])
    waiting_total = sum(waiting_by_phase.values())
    # one series per cohort, however many statistics the block quotes
    efficiencies_series = _Series(efficiencies)
    return {
        "available": active_intervals > 0,
        "n": len(efficiencies),
        "median_efficiency": efficiencies_series.median(4),
        "mean_efficiency": (
            round(sum(efficiencies) / len(efficiencies), 4) if efficiencies else None
        ),
        "p10_efficiency": efficiencies_series.percentile(0.1, 4),
        "p90_efficiency": efficiencies_series.percentile(0.9, 4),
        "aggregate_efficiency": aggregate,
        "measured_median_efficiency": _median(measured, 4),
        "elapsed_hours": round(elapsed_total, 1),
        "active_hours": round(total["active"], 1),
        "rework_hours": round(total["rework"], 1),
        "touch_hours": round(total["touch"], 1),
        "working_hours": round(total["working"], 1),
        "waiting_hours": round(total["waiting"], 1),
        "median_elapsed_hours": _median(elapsed_all),
        "median_active_hours": _median(active_all),
        "median_waiting_hours": _median(waiting_all),
        "touches": touches_total,
        "credited_touches": credited_total,
        "touch_hours_per_touch": TOUCH_HOURS,
        "waiting_breakdown": {
            phase: {
                "hours": round(waiting_by_phase.get(phase, 0.0), 1),
                "share": (
                    round(waiting_by_phase.get(phase, 0.0) / waiting_total, 2)
                    if waiting_total > 0 else 0.0
                ),
            }
            for phase in ("review", "ci", "waiting", "unobserved", "closed")
        },
        "by_state": {
            state_name: {
                "n": len(values),
                "median_efficiency": _median(values, 4),
            }
            for state_name, values in sorted(by_state.items())
        },
        "clamped": clamped,
        "target_efficiency": TARGET_FLOW_EFFICIENCY,
        "critical_efficiency": CRITICAL_FLOW_EFFICIENCY,
        "heuristic": (
            "active = intervals where the ball-holder left evidence of work "
            "(commits, a push, a rebase, an author reply) plus "
            f"{TOUCH_HOURS} h per activity touch (comment/approval/needs-work) "
            "that ends a queue wait; everything else — review, CI, an idle "
            "author, the unobserved tail — is waiting"
        ),
        "elapsed_basis": (
            "sum of the PR's measured intervals, in business hours when a "
            "calendar is attached"
        ),
        "accounting": (
            "working = active + touch; waiting is the measured queue time, so "
            "working + waiting = elapsed + touch_hours — a touch credit is "
            "attention spent inside time that is otherwise waiting, so it is "
            "added to active without being removed from the queue it interrupted"
        ),
        "prs": rows,
    }


def time_to_merge(court: ballcourt.BallCourt, window,
                   shared: "_CourtPass | None" = None) -> dict:
    """Kaplan–Meier time-to-merge (prd/05, goal 7) over the opened cohort.

    ``cycle_time`` can only average the PRs that merged; this metric keeps the
    ones that did not as **right-censored** observations (open PRs at the
    snapshot, declined PRs at their close time) and fits the survival curve, so
    the median is the full-population estimate instead of a merged-only one.

    Reported next to it, never instead of it:

    * ``merged_only_median_hours`` — the old number, for comparison;
    * ``understatement_hours`` — how much longer the survival median is;
    * ``censored`` — how many observations were censored, their ages, and the
      excess wait of the open PRs already past the cycle-time target (the
      population a merged-only median cannot see);
    * ``quantiles`` and a small ``curve`` — enough to draw the estimate.

    ``hours_mode`` is the court's: business hours with a calendar, wall-clock
    without one, and the same ``_span_hours`` helper every other metric uses.
    """
    pass_ = shared or _CourtPass(court, window)
    states = pass_.cohort()
    observations: list[Observation] = []
    merged: list[float] = []
    open_ages: list[float] = []
    open_excess = 0.0
    declined = 0
    rows: list[dict] = []
    for state in states:
        pr = state.pr
        facts = pass_.facts(state)
        if pr["closed_ts"] is None:
            hours = facts.age_hours
            open_ages.append(hours)
            open_excess += max(0.0, hours - TARGET_CYCLE_HOURS)
            observations.append(Observation(hours, False, pr["object_id"]))
            rows.append(_pr_row(
                pr, hours=hours, event=False, censored=True, declined=False,
                over_target=hours > TARGET_CYCLE_HOURS,
                affected=hours > TARGET_CYCLE_HOURS,
            ))
            continue
        hours = facts.closed_hours
        if pr["state"] == "merged":
            merged.append(hours)
            observations.append(Observation(hours, True, pr["object_id"]))
            rows.append(_pr_row(
                pr, hours=hours, event=True, censored=False, declined=False,
                over_target=hours > TARGET_CYCLE_HOURS,
                affected=hours > TARGET_CYCLE_HOURS,
            ))
        else:
            declined += 1
            observations.append(Observation(hours, False, pr["object_id"]))
            rows.append(_pr_row(
                pr, hours=hours, event=False, censored=True, declined=True,
                over_target=False, affected=False,
            ))

    fit = kaplan_meier(observations)
    merged_series = _Series(merged)
    merged_median = merged_series.median()
    understatement = (
        round(fit["median_hours"] - merged_median, 2)
        if fit["median_hours"] is not None and merged_median is not None
        else None
    )
    understatement_share = (
        round(fit["median_hours"] / merged_median - 1.0, 3)
        if fit["median_hours"] is not None and merged_median
        else None
    )
    return {
        "estimator": "Kaplan–Meier",
        "n": fit["n"],
        "events": fit["events"],
        "cohort": len(states),
        "median_hours": fit["median_hours"],
        "median_reached": fit["median_reached"],
        "quantiles": fit["quantiles"],
        "curve": fit["curve"],
        "merged_only_median_hours": merged_median,
        "merged_only_p90_hours": merged_series.p90(),
        "understatement_hours": understatement,
        "understatement_share": understatement_share,
        "target_hours": TARGET_CYCLE_HOURS,
        "events_over_target": sum(1 for h in merged if h > TARGET_CYCLE_HOURS),
        "rows": _drill_order(rows),
        "censored": {
            "open": len(open_ages),
            "declined": declined,
            "total": len(open_ages) + declined,
            "open_median_age_hours": _median(open_ages),
            "open_over_target": sum(1 for h in open_ages if h > TARGET_CYCLE_HOURS),
            "oldest_open_age_hours": round(max(open_ages), 2) if open_ages else None,
            "open_excess_hours": round(open_excess, 2),
            "note": (
                "open PRs are right-censored at the snapshot (their age is a "
                "lower bound on the merge time they will have); declined PRs "
                "are censored at their close time"
            ),
        },
        "note": fit["note"],
    }


def _episodes(court: ballcourt.BallCourt, window, kind: str = "review",
              shared: "_CourtPass | None" = None) -> list[dict]:
    """Per-``(person, PR)`` wait *episodes*, not per interval (prd/40, S12).

    One sample per consecutive run of intervals in which the person is a
    holder. Every event by anyone splits an interval, so a 30 h wait on one
    reviewer used to become six samples of 0–18 h (≈10× understated median);
    the drill-down in this module already aggregated per ``(person, PR)``, the
    headline median did not.

    ``kind="review"`` uses the pending set (every holder who is not the
    author); ``kind="author"`` uses the author's own open debt. The hours are
    priced on the holder's calendar. Bots are not people (concepts.md §2): the
    holder sets already exclude them, and a bot *author* is skipped here too.

    Both kinds come from one walk of the window's intervals
    (:meth:`_CourtPass.episodes`), so a request that needs the review ball and
    the author's debt pays for the grouping, the holder sets and the hours once.
    """
    pass_ = shared or _CourtPass(court, window)
    review, author = pass_.episodes()
    return author if kind == "author" else review


def rework_loops(court: ballcourt.BallCourt, window,
                 shared: "_CourtPass | None" = None) -> dict:
    """Review rounds per PR, by push class (``concepts.md`` §6, prd/40).

    prd/43 §1: the metric also measures whether rounds *explain* the cycle —
    Pearson ``r`` and the marginal hours per extra round over **merged** PRs
    with a measured cycle. That is the evidence the review-round-cap rule
    ranks on (the QA measured r ≈ 0.6, the strongest of the size levers).
    """
    pass_ = shared or _CourtPass(court, window)
    rounds: list[int] = []
    by_class: dict[str, dict] = defaultdict(lambda: {"pushes": 0, "prs": set()})
    rows: list[dict] = []
    excluded_pure_rebase = 0
    excluded_push_unapprovals = 0
    excluded_pre_first_review = 0
    # (rounds, cycle hours): merged PRs only — an open PR's cycle is censored,
    # and a declined one is not delivered work (same cohort as pr_size's r).
    pairs: list[tuple[int, float]] = []
    cycle_by_rounds: dict[int, list[float]] = defaultdict(list)
    merged_rounds: list[int] = []
    for state in pass_.cohort():
        facts = pass_.facts(state)
        pushes = facts.pushes
        count = facts.rounds
        rounds.append(count)
        pr = facts.pr
        if pr["state"] == "merged" and pr["closed_ts"] is not None:
            merged_rounds.append(count)
            cycle = facts.closed_hours
            pairs.append((count, cycle))
            cycle_by_rounds[count].append(cycle)
        # what the old #pr_pushed + #pr_unapproved would have counted, so the
        # correction is visible instead of looking like missing data
        excluded = facts.excluded_rounds
        excluded_pre_first_review += excluded["pre_first_review"]
        excluded_pure_rebase += excluded["pure_rebase"]
        excluded_push_unapprovals += excluded["push_unapprovals"]
        classes = set()
        for event in pushes:
            push_class = _push_class(event)
            by_class[push_class]["pushes"] += 1
            classes.add(push_class)
        for push_class in classes:
            by_class[push_class]["prs"].add(state.pr["object_id"])
        rows.append(_pr_row(
            state.pr, rounds=count, pushes=len(pushes),
            unapprovals=len(facts.unapprovals), push_classes=sorted(classes),
            over_max_rounds=count > MAX_REVIEW_ROUNDS,
            # prd/64 F-06a: the rule asks for a cap at
            # REVIEW_ROUND_CAP_TARGET (2), so "affected" is that same target —
            # the conformance threshold (3) is a different, stricter line and
            # must not decide which rows the rule highlights (`prs_over_target`
            # is the count the card prints; the rows must agree with it).
            affected=count > REVIEW_ROUND_CAP_TARGET,
        ))
    xs = [float(value) for value, _ in pairs]
    ys = [cycle for _, cycle in pairs]
    correlation = _pearson(xs, ys)
    slope: float | None = None
    if len(pairs) >= 3:
        mean_x = sum(xs) / len(xs)
        mean_y = sum(ys) / len(ys)
        variance = sum((value - mean_x) ** 2 for value in xs)
        if variance > 0:
            slope = round(
                sum((x - mean_x) * (y - mean_y) for x, y in pairs) / variance, 2
            )
    return {
        "n": len(rounds),
        "total_rounds": sum(rounds),
        "mean_rounds": round(sum(rounds) / len(rounds), 2) if rounds else None,
        "median_rounds": _median([float(r) for r in rounds]),
        # prd/55 §3: the headline "median rounds 1" counted open/declined PRs
        # while the r and the slope are merged-only; the merged median is 2.
        # Both travel with an explicit basis, and the rule quotes the merged one.
        "median_rounds_merged": _median([float(r) for r in merged_rounds]),
        "median_rounds_all": _median([float(r) for r in rounds]),
        "rounds_median_basis": (
            "median over merged PRs (the same cohort as r and the slope); "
            "median_rounds_all includes open and declined PRs"
        ),
        "p90_rounds": _p90([float(r) for r in rounds]),
        # prd/46 §3: the advice target is the lab's best-scenario cap (2); the
        # conformance threshold (3) is reported next to it, never instead of it.
        "prs_over_target": sum(1 for r in rounds if r > REVIEW_ROUND_CAP_TARGET),
        "prs_over_max": sum(1 for r in rounds if r > MAX_REVIEW_ROUNDS),
        "excess_rounds": sum(max(0, r - REVIEW_ROUND_CAP_TARGET) for r in rounds),
        "target_rounds": REVIEW_ROUND_CAP_TARGET,
        "max_rounds": MAX_REVIEW_ROUNDS,
        # prd/43 §1: is the round count the lever? Measured on merged PRs only.
        "rounds_cycle_n": len(pairs),
        "rounds_cycle_correlation": correlation,
        "rounds_cycle_slope_hours": slope,
        "median_cycle_by_rounds": {
            str(count): _median(values)
            for count, values in sorted(cycle_by_rounds.items())
        },
        "rounds_cycle_basis": (
            "Pearson r between a PR's review rounds and its created → merged "
            "cycle, over merged PRs with a measured cycle; "
            "the slope is the marginal hours per extra round"
        ),
        "excluded_pure_rebase": excluded_pure_rebase,
        "excluded_push_unapprovals": excluded_push_unapprovals,
        "excluded_pre_first_review": excluded_pre_first_review,
        "round_note": (
            "rounds = #pr_pushed (after first review, excluding a pure rebase "
            "that lost no approval) + #pr_unapproved with cause != push "
            "(after first review); the excluded events are counted above"
        ),
        "rows": _drill_order(rows),
        "by_push_class": {
            push_class: {"pushes": entry["pushes"], "prs": len(entry["prs"])}
            for push_class, entry in sorted(by_class.items())
        },
    }


def _classifier_kind(version: str) -> str:
    """``mock`` for a placeholder classifier, ``model`` for a real read.

    prd/16: ``classifier_version`` is a closed token on the THREAD; the store's
    deterministic stand-in is ``mock-v1`` (hash labels), and a relabel patch
    stamps the model tag it used (``ollama-v1``). Anything not recorded is
    ``unknown`` — never guessed as a model.
    """
    return "mock" if version.startswith("mock") else "model"


def thread_label_disclosure(versions: dict[str, int]) -> dict:
    """prd/70 F-10: who labelled the review threads, and how much of the store.

    ``versions`` is ``{classifier_version: classified_threads}`` for the threads
    the metric could classify; a thread without a label is not counted. The
    Rules page printed "1837 classified threads" as if a model had read them,
    while every label in the store came from the deterministic ``mock-v1``
    placeholder classifier. This block is the disclosure: the version, its
    share, and a sentence the page can render verbatim. A real model relabel
    (``ollama-v1``) changes the sentence; no version is ever invented.
    """
    counts = {
        (str(version) if version else "unknown"): int(count)
        for version, count in (versions or {}).items()
        if count
    }
    total = sum(counts.values())
    if not total:
        return {
            "available": False,
            "total": 0,
            "version": None,
            "share": 0.0,
            "kind": "none",
            "mock": False,
            "versions": {},
            "note": "no classified threads in this window",
        }
    ordered = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    mock = {v: n for v, n in counts.items() if v != "unknown" and _classifier_kind(v) == "mock"}
    model = {v: n for v, n in counts.items() if v != "unknown" and _classifier_kind(v) == "model"}
    unknown = sum(n for v, n in counts.items() if v == "unknown")
    mock_total = sum(mock.values())
    model_total = sum(model.values())
    version, dominant = ordered[0]
    single = version if len(counts) == 1 and version != "unknown" else None
    if not mock and not model:
        kind = "unknown"
        note = (
            "labels: classifier version not recorded — "
            f"{total:,} classified threads predate label versioning"
        )
    elif mock and not model and not unknown:
        kind = "mock"
        note = (
            f"labels: deterministic mock ({version}) — all {total:,} classified "
            "threads carry placeholder labels; a model relabel is pending"
        )
    elif model and not mock and not unknown:
        kind = "model"
        note = (
            f"labels: model ({version}) — {total:,} classified threads carry "
            "model labels"
        )
    else:
        kind = "mixed"
        parts = []
        if mock_total:
            parts.append(f"{round(100 * mock_total / total)}% are "
                         f"{'/'.join(sorted(mock))} placeholders")
        if model_total:
            parts.append(f"{round(100 * model_total / total)}% are "
                         f"{'/'.join(sorted(model))} model labels")
        if unknown:
            parts.append(f"{round(100 * unknown / total)}% record no version")
        note = f"labels: mixed — {total:,} classified threads: " + ", ".join(parts)
        if mock_total:
            note += "; a model relabel is pending for the placeholders"
    return {
        "available": True,
        "total": total,
        "version": single,
        "share": round(dominant / total, 2),
        "kind": kind,
        "mock": bool(mock_total),
        "versions": dict(ordered),
        "note": note,
    }


def comment_tax(court: ballcourt.BallCourt, threads: list[dict], window,
                shared: "_CourtPass | None" = None) -> dict:
    """Threads grouped by ``comment_type`` × ``thread_outcome``.

    A ``rejected`` or ``walked_back`` thread is a full review round spent for
    zero value — the "wasted rounds" of prd/17. Threads without a
    ``comment_type`` (stores ingested before the text classifier) are counted
    but not classified, so the metric can say "not available yet" honestly.

    ``acted_on`` is not a free pass (DES-3): the scrape only labels it when a
    deterministic signal (the diff moved at the anchor) or a definite classifier
    read says so. A thread whose outcome could not be determined is
    ``unresolved`` — the bucket that keeps the wasted-round count from being
    flattered — and the payload says what ``unresolved`` means so it is not read
    as "nobody looked at it".
    """
    pass_ = shared or _CourtPass(court, window)
    start, end = window
    cohort_ids = pass_.cohort_ids()
    pr_meta = pass_.pr_by_label()
    matrix: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    by_type: dict[str, dict] = defaultdict(lambda: {"threads": 0, "wasted": 0})
    outcomes: dict[str, int] = defaultdict(int)
    versions: dict[str, int] = defaultdict(int)
    kinds: dict[str, int] = defaultdict(int)
    considered = 0
    classified = 0
    wasted = 0
    rows: list[dict] = []
    for thread in threads:
        in_cohort = (
            thread.get("pr_id") is not None
            and f"PR:{thread.get('repo')}#{thread['pr_id']}" in cohort_ids
        )
        if not in_cohort:
            created = thread.get("created_at")
            if created is None or not (start <= created <= end):
                continue
        considered += 1
        kinds[thread.get("comment_kind") or "review"] += 1
        comment_type = thread.get("comment_type")
        outcome = thread.get("thread_outcome")
        if not comment_type:
            continue
        classified += 1
        versions[thread.get("classifier_version") or "unknown"] += 1
        outcome = outcome or "unresolved"
        matrix[comment_type][outcome] += 1
        outcomes[outcome] += 1
        by_type[comment_type]["threads"] += 1
        wasted_here = outcome in ("rejected", "walked_back")
        if wasted_here:
            wasted += 1
            by_type[comment_type]["wasted"] += 1
        pr = pr_meta.get(f"PR:{thread.get('repo')}#{thread['pr_id']}")
        rows.append({
            "kind": "thread",
            "object_id": thread["object_id"],
            "repo": thread.get("repo"),
            "number": thread.get("pr_id"),
            "id": f"{(thread.get('repo') or '').split('/')[-1]}#{thread.get('pr_id')}",
            # the PR's own keys, so the row links the ticket that owns the thread
            "tickets": list((pr or {}).get("ticket_keys") or ()),
            "comment_type": comment_type,
            "outcome": outcome,
            "wasted": wasted_here,
            "affected": wasted_here,
            "created_at": iso(thread["created_at"]) if thread.get("created_at") else None,
        })
    disclosure = thread_label_disclosure(versions)
    # prd/70 F-10: a placeholder label is not "a definite classifier read".
    # The API is read by more than the Rules page, so the note names the
    # classifier and never lets a mock read pass as a model's.
    if disclosure["kind"] == "mock":
        read_source = (
            "or a label from the deterministic mock classifier (a placeholder, "
            "not a model read)"
        )
    elif disclosure["kind"] in ("model", "mixed"):
        read_source = "or a classifier read"
    else:
        read_source = "or a definite classifier read"
    outcome_note = (
        "acted_on means a deterministic signal (the diff moved at the anchor) "
        f"{read_source}; unresolved includes threads whose outcome could not be "
        "determined, so wasted_share is a floor, not a flattering estimate"
    )
    if disclosure["available"]:
        outcome_note += ". " + disclosure["note"][0].upper() + disclosure["note"][1:]
    return {
        "available": classified > 0,
        "threads": considered,
        "classified": classified,
        "kinds": dict(sorted(kinds.items(), key=lambda item: (-item[1], item[0]))),
        "wasted": wasted,
        "wasted_share": round(wasted / classified, 2) if classified else 0.0,
        "rejected": outcomes.get("rejected", 0),
        "walked_back": outcomes.get("walked_back", 0),
        "unresolved": outcomes.get("unresolved", 0),
        "acted_on": outcomes.get("acted_on", 0),
        # prd/70 F-10: which classifier produced the labels, and how much of
        # the cohort it covers, so the page can disclose it next to the card.
        "classifier": disclosure,
        "rows": _drill_order(rows),
        "outcome_note": outcome_note,
        "by_type": {
            comment_type: {"threads": entry["threads"], "wasted": entry["wasted"]}
            for comment_type, entry in sorted(by_type.items())
        },
        "matrix": {
            comment_type: dict(sorted(by_outcome.items()))
            for comment_type, by_outcome in sorted(matrix.items())
        },
    }


def pr_size(court: ballcourt.BallCourt, window,
            sizes: dict[str, dict] | None = None,
            caps: dict | None = None,
            shared: "_CourtPass | None" = None) -> dict:
    """Commits per PR (COMMIT objects) and diff size when captured, vs latency.

    Diff size is optional: ``sizes`` comes from :func:`load_pr_sizes`, which
    returns an entry only when the PR object carries ``lines_added`` /
    ``lines_removed`` or ``diff_size``. Until the scrape-side capture lands the
    metric is honest about it (``diff_size.pending``) and the size cap is on
    commits alone.

    prd/39: ``caps`` is the tenant's calibration (``{"commits": n, "lines": n}``);
    the metric and the rule that reads it use exactly these caps, and the payload
    reports them next to the defaults. A PR is large iff ``commits > cap`` or
    ``changed_lines > line_cap`` — the same definition :func:`pr_size_distribution`
    draws.
    """
    sizes = sizes or {}
    chosen = size_caps(caps)
    commit_cap = chosen["commits"]
    line_cap = chosen["lines"]
    pass_ = shared or _CourtPass(court, window)
    rows: list[dict] = []
    for state in pass_.cohort():
        facts = pass_.facts(state)
        pr = facts.pr
        info = sizes.get(pr["object_id"]) or {}
        diff_size = info.get("diff_size")
        commits = len(state.commits)
        large = bool(
            commits > commit_cap
            or (diff_size is not None and diff_size > line_cap)
        )
        rows.append(_pr_row(
            pr,
            commits=commits,
            diff_size=diff_size,
            large=large,
            first_review_hours=facts.first_review_hours,
            rounds=facts.rounds,
            # the drill-down is about the over-cap PRs, but the whole list is
            # shown so the "large vs small" comparison can be checked
            affected=large,
        ))

    large = [row for row in rows if row["large"]]
    small = [row for row in rows if not row["large"]]
    diff_sizes = [row["diff_size"] for row in rows if row["diff_size"] is not None]
    commits = [float(row["commits"]) for row in rows]

    def latency(group: list[dict]) -> float | None:
        return _median([
            row["first_review_hours"] for row in group
            if row["first_review_hours"] is not None
        ])

    return {
        "n": len(rows),
        "commits": {
            "median": _median(commits),
            "p90": _p90(commits),
            "max": int(max(commits)) if commits else 0,
            "total": int(sum(commits)),
        },
        "diff_size": {
            "available": bool(diff_sizes),
            "pending": not diff_sizes,
            "n": len(diff_sizes),
            "median": _median([float(value) for value in diff_sizes]),
            "p90": _p90([float(value) for value in diff_sizes]),
            "max": int(max(diff_sizes)) if diff_sizes else 0,
        },
        "commits_cap": commit_cap,
        "lines_cap": line_cap,
        "caps": chosen,
        "default_caps": default_size_caps(),
        "over_commits_cap": sum(1 for row in rows if row["commits"] > commit_cap),
        "over_lines_cap": sum(
            1 for row in rows
            if row["diff_size"] is not None and row["diff_size"] > line_cap
        ),
        "large_prs": len(large),
        "small_prs": len(small),
        "large_share": round(len(large) / len(rows), 2) if rows else 0.0,
        "large_median_first_review_hours": latency(large),
        "small_median_first_review_hours": latency(small),
        "large_median_rounds": _median([float(row["rounds"]) for row in large]),
        "small_median_rounds": _median([float(row["rounds"]) for row in small]),
        "rows": _drill_order(rows),
    }


def _histogram_edges(values: list[int], cap: int,
                     buckets: int = SIZE_HISTOGRAM_BUCKETS) -> list[int]:
    """Nice histogram edges over ``[0, max(values, cap)]``, including the cap.

    Bucket widths are chosen from a small "nice" set so the axis is readable
    (1, 2, 5, 10, 25, 50, 100, …), and the cap is forced onto an edge so its
    marker sits on a bar boundary rather than inside a bar. The final edge is
    above the maximum, so the last bucket is closed at the top.
    """
    top = max([int(cap), *(int(v) for v in values if v is not None)] or [0])
    top = max(1, top)
    if top <= buckets:
        step = 1
    else:
        raw = top / buckets
        nice = (1, 2, 5, 10, 20, 25, 50, 100, 200, 250, 500,
                1_000, 2_000, 2_500, 5_000, 10_000)
        step = next((size for size in nice if size >= raw), nice[-1])
    edges = list(range(0, top + step + 1, step))
    if 0 <= cap <= edges[-1] and cap not in edges:
        edges = sorted({*edges, int(cap)})
    if len(edges) < 2:
        edges = [0, 1]
    return edges


def histogram(values: list[int], edges: list[int]) -> list[int]:
    """Count ``values`` into ``[edges[i], edges[i+1])``; the last bucket is closed."""
    counts = [0] * (len(edges) - 1)
    for value in values:
        number = int(value)
        for index in range(len(edges) - 1):
            if edges[index] <= number < edges[index + 1]:
                counts[index] += 1
                break
        else:
            if number >= edges[-1]:
                counts[-1] += 1
    return counts


def pr_size_distribution(court: ballcourt.BallCourt, window,
                         sizes: dict[str, dict] | None = None,
                         caps: dict | None = None) -> dict:
    """The two size distributions behind the caps (prd/39).

    A PR contributes its commit count (COMMIT objects, the same count
    :func:`pr_size` uses) and, when the store captured it, its changed lines
    (``lines_added + lines_removed``). The response carries:

    * ``commits`` / ``lines`` — bucket ``edges`` + ``counts`` for drawing, the
      sorted raw ``values`` for exact client-side re-bucketing at any cap, the
      ``max``, and (for lines) whether the store captured diff size at all;
    * the chosen ``caps`` and the stated ``defaults``;
    * ``large_prs`` at those caps, split into ``over_commits_cap`` /
      ``over_lines_cap`` (a PR over both is counted once in ``large_prs``);
    * ``rows`` — one item per PR, so the UI's drill-down and the live count use
      the same per-PR facts.

    Bucket edges include the cap, so the marker always lands on a boundary.
    """
    sizes = sizes or {}
    chosen = size_caps(caps)
    rows: list[dict] = []
    for state in cohort(court, window):
        pr = state.pr
        info = sizes.get(pr["object_id"]) or {}
        diff_size = info.get("diff_size")
        commits = len(state.commits)
        pushes, unapprovals = _rounds(state)
        closed = pr["closed_ts"] is not None
        end = pr["closed_ts"] or court.snapshot
        cycle = (
            round(court.business_hours(pr["actor"], pr["created_ts"], end), 2)
            if pr["created_ts"] is not None and end > pr["created_ts"] else None
        )
        rows.append({
            "kind": "pr",
            "object_id": pr["object_id"],
            "id": f"{pr['repo'].split('/')[-1]}#{pr['pr_id']}",
            "repo": pr["repo"],
            "number": pr["pr_id"],
            "tickets": list(pr.get("ticket_keys") or ()),
            "state": pr["state"] if pr["closed_ts"] else "open",
            "commits": commits,
            "diff_size": diff_size,
            "rounds": len(pushes) + len(unapprovals),
            "cycle_hours": cycle,
            "censored": not closed,
        })
    rows.sort(key=lambda row: row["object_id"])

    commit_values = [row["commits"] for row in rows]
    line_values = [row["diff_size"] for row in rows if row["diff_size"] is not None]
    commit_edges = _histogram_edges(commit_values, chosen["commits"])
    line_edges = _histogram_edges(line_values, chosen["lines"])
    # prd/42 M8: size vs cycle, so "cap PRs" is not mistaken for a proven lever.
    # Measured on *merged* PRs only: an open PR's cycle is censored at the
    # snapshot, and a declined PR (usually a bot-closed zombie) has a long idle
    # cycle with few review rounds — including either flips the correlation's
    # sign (measured: rounds +0.61 merged, −0.23 with declined included).
    closed_rows = [
        row for row in rows
        if row["state"] == "merged" and row["cycle_hours"] is not None
    ]
    def correlation(key: str) -> float | None:
        values = [
            (row[key], row["cycle_hours"]) for row in closed_rows
            if row.get(key) is not None
        ]
        return _pearson([value for value, _ in values], [cycle for _, cycle in values])
    correlations = {
        "n": len(closed_rows),
        "commits": correlation("commits"),
        "lines": correlation("diff_size"),
        "rounds": correlation("rounds"),
        "basis": (
            "Pearson r over MERGED PRs with a measured created → merged cycle "
            "(open PRs are censored and declined PRs are not delivered work); "
            "rounds = the review rounds a push or a withdrawn approval starts. "
            "A weak r means size is "
            "not the lever, even when the size rule fires."
        ),
    }
    large = [
        row for row in rows
        if row["commits"] > chosen["commits"]
        or (row["diff_size"] is not None and row["diff_size"] > chosen["lines"])
    ]
    large_ids = {row["object_id"] for row in large}
    for row in rows:
        row["large"] = row["object_id"] in large_ids
    over_commits = sum(1 for row in rows if row["commits"] > chosen["commits"])
    over_lines = sum(
        1 for row in rows
        if row["diff_size"] is not None and row["diff_size"] > chosen["lines"]
    )
    return {
        "n": len(rows),
        "caps": chosen,
        "defaults": default_size_caps(),
        "commits": {
            "edges": commit_edges,
            "counts": histogram(commit_values, commit_edges),
            "max": max(commit_values) if commit_values else 0,
            "values": sorted(commit_values),
        },
        "lines": {
            "edges": line_edges,
            "counts": histogram(line_values, line_edges),
            "max": max(line_values) if line_values else 0,
            "values": sorted(line_values),
            "available": bool(line_values),
            "n": len(line_values),
        },
        "large_prs": len(large),
        "small_prs": len(rows) - len(large),
        "large_share": round(len(large) / len(rows), 2) if rows else 0.0,
        "over_commits_cap": over_commits,
        "over_lines_cap": over_lines,
        # prd/42 M8: the evidence the sliders need next to them.
        "correlations": correlations,
        "rows": rows,
        "definition": "large = commits > commit cap OR changed lines > line cap",
        "note": (
            "changed lines come from the PR object's lines_added + lines_removed "
            "(or diff_size); a store ingested before the diff-size capture reports "
            "lines.available: false and calibrates on commits alone"
        ),
    }
