"""Sample emitters for the ten v1 metrics (prd/96 §5.1).

Each emitter returns **samples**, not pre-aggregated numbers: a stable
``sample_id``, the timestamps the window kind needs, a value and the direct
dimensions it can support. The query server filters, groups and aggregates
them; the page functions are the equality source named in the registry.

Honesty rules:

* reuse the page's own functions — ``rules._episodes``, ``jira.segment_hours``,
  ``aging.in_flight``, ``ballcourt.queue_series`` — rather than re-deriving a
  duration;
* a metric that cannot be measured on this store returns ``available: False``
  with a reason, never a fabricated zero;
* an open sample is labelled ``cohort="open"``; the server reports
  ``censored: true`` for that cohort;
* ``count`` on a count metric is exact even when there are no samples.

Phases 2/3 add three families beside the samples, each read from the page
function that defines it:

* **absence** (:func:`attach_absence`) — ``has_pr``/``has_target``/... from
  ``aging.liveness``, ``ballcourt.first_review``, ``jira._cycle`` and the ticket
  attributes, so a predicate cannot drift from the hygiene digest;
* **joins** (:func:`enrich_epic`, :func:`enrich_sprint`) — ``epic`` through the
  PR's tickets and ``sprint`` through the story's own membership, with the
  multiplicity declared in the registry;
* **rows** (:func:`entity_rows`) — one page-equivalent row per entity, with the
  registry's typed allowlist and no free text.

Those facts are built lazily: a plain aggregate never pays for a story
liveness pass, and a PR row never pays for a sprint membership.
"""

from __future__ import annotations

import contextvars
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from ingest.timeutil import iso
from analysis import aging as aging_view
from analysis import ballcourt
from analysis import jira as jira_analysis
from analysis import query_registry as registry
from analysis import rules
from analysis.vocabulary import (
    BUSINESS_HOURS_PER_DAY,
    LIVE_TICKET_STATE,
    SEGMENT_LABEL,
    SNAPSHOT_PHASE,
    SYNTHETIC,
)


_EPOCH = datetime(1970, 1, 1)


@dataclass(slots=True)
class Sample:
    """One row of a metric's sample population."""

    sample_id: str
    value: float | None
    start: datetime | None
    end: datetime | None
    sample_time: datetime | None
    cohort: str
    dims: dict[str, Any] = field(default_factory=dict)

    def timestamp_for(self, window_kind: str) -> datetime | None:
        """The instant that decides the sample's bucket/window inclusion."""
        if window_kind == "created":
            return self.start
        if window_kind == "closed_in":
            return self.end if self.end is not None else self.sample_time
        if window_kind == "sampled":
            return self.sample_time
        # overlapped episodes are counted in the bucket where they began; the
        # whole span is measured and ``straddling_n`` makes the edge visible
        return self.start


@dataclass(slots=True)
class EmitResult:
    metric: str
    sample: str
    samples: list[Sample] = field(default_factory=list)
    available: bool = True
    reason: str | None = None

    @property
    def unit(self) -> str:
        return registry.METRICS[self.metric]["unit"]


# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #
def _in_window(stamp: datetime | None, window: tuple[datetime, datetime]) -> bool:
    return stamp is not None and window[0] <= stamp <= window[1]


def _overlaps(sample: Sample, window: tuple[datetime, datetime]) -> bool:
    if sample.start is None or sample.end is None:
        return False
    return sample.start <= window[1] and sample.end >= window[0]


def _person_kind(court: ballcourt.BallCourt, person: str | None) -> str | None:
    if person is None:
        return None
    if person in court.bots:
        return "bot"
    if person in court.sentinels:
        return "sentinel"
    return "human"


def _person_or_none(court: ballcourt.BallCourt, person: str | None) -> str | None:
    """``person`` never names a bot (§11.6); the kind dimension still can."""
    if person is None or person in court.bots:
        return None
    return person


def _ticket_maps(court: ballcourt.BallCourt, data) -> tuple[dict, dict]:
    return ballcourt.ticket_maps(data)


def _pr_ticket(court: ballcourt.BallCourt, pr: dict, maps) -> str | None:
    kind_by_key, state_by_key = maps
    return ballcourt.primary_ticket(
        pr.get("ticket_keys") or (), kind_by_key=kind_by_key,
        state_by_key=state_by_key,
    )


def _pr_state(pr: dict) -> str:
    return str(pr.get("state") or ("open" if pr.get("closed_ts") is None else "completed"))


def _pr_dims(court, pr: dict, maps, *, person=None, role=None, kind=None) -> dict:
    person = _person_or_none(court, person)
    dims = {
        "person": person,
        "person_kind": _person_kind(court, pr.get("actor") if person is None else person),
        "role": role,
        "repo": pr.get("repo"),
        "pr": f"{pr.get('repo')}#{pr.get('pr_id')}",
        "ticket": _pr_ticket(court, pr, maps),
        # internal: the join/all-ticket facts. Never an addressable dimension;
        # ``epic``/``sprint`` are derived from it at the join stage (§5.3).
        "tickets": [str(key) for key in (pr.get("ticket_keys") or ())],
        "object_id": pr.get("object_id"),
        "state": _pr_state(pr),
    }
    if kind is not None:
        dims["kind"] = kind
    return dims


def _select(samples: list[Sample], window: tuple[datetime, datetime],
            window_kind: str, *, allow_open: bool = True) -> list[Sample]:
    """Apply one window kind to already-built samples (§11.2)."""
    out: list[Sample] = []
    for sample in samples:
        if window_kind == "overlapped":
            if _overlaps(sample, window):
                out.append(sample)
        elif window_kind == "created":
            if _in_window(sample.start, window):
                out.append(sample)
        elif window_kind == "closed_in":
            if sample.cohort == "open":
                continue
            if _in_window(sample.end, window):
                out.append(sample)
        elif window_kind == "sampled":
            if _in_window(sample.sample_time or sample.start, window):
                out.append(sample)
        else:  # pragma: no cover - validation rejects unknown kinds first
            raise ValueError(f"unknown window kind {window_kind!r}")
    return out


# --------------------------------------------------------------------------- #
# review_wait / author_wait — episodes from rules._episodes
# --------------------------------------------------------------------------- #
def _episode_result(court, data, window, window_kind, *, kind: str) -> EmitResult:
    metric = "review_wait" if kind == "review" else "author_wait"
    if not court.prs:
        return EmitResult(metric, "episode", available=False,
                          reason="no PR objects in this store")
    if not court.intervals:
        return EmitResult(metric, "episode", available=False,
                          reason="no interval timeline in this store")
    maps = _ticket_maps(court, data)
    by_id = {state.pr["object_id"]: state.pr for state in court.prs}
    unrequired = ballcourt.pending_at_close(court) if kind == "review" else {}
    samples: list[Sample] = []
    for episode in rules._episodes(court, window, kind):
        pr = by_id.get(episode["object_id"])
        if pr is None:
            continue
        required = (
            True if kind != "review"
            else episode["person"] not in unrequired.get(episode["object_id"], ())
        )
        dims = _pr_dims(
            court, pr, maps, person=episode["person"],
            role="reviewer" if kind == "review" else "author",
        )
        dims["required"] = bool(required)
        samples.append(Sample(
            # an episode is identified by person, PR and its start: a PR can
            # hold the same reviewer in two separate runs, and count_distinct
            # must not collapse them
            sample_id=(
                f"{episode['person']}|{episode['object_id']}|"
                f"{iso(episode['first_ts'])}"
            ),
            value=float(episode["hours"]),
            start=episode["first_ts"],
            end=episode["last_ts"],
            sample_time=episode["last_ts"],
            # a measured episode is completed even when its PR is still open:
            # the reviewer answered. The censored in-flight view is added
            # below as the ``open`` cohort.
            cohort="completed",
            dims=dims,
        ))
    # ``rules._episodes`` only sees measured intervals: the open PR's
    # ``unobserved`` tail is excluded there. The ``open`` cohort must still be
    # answerable ("elapsed so far"), so add a censored sample from the run that
    # reaches the snapshot. It is a second *cohort view* of the same wait, not
    # a second sample in the completed cohort.
    #
    # prd/102 P6: the open charge is one walker, ``ballcourt.open_charges`` —
    # the same one the person digest and the delivery ``charges`` read. This
    # cohort is a projection of it, so the two can never price one run
    # differently.
    by_object: dict[str, dict[str, ballcourt.Charge]] = {}
    for (object_id, person), charge in ballcourt.open_charges(court).items():
        by_object.setdefault(object_id, {})[person] = charge
    for state in court.prs:
        pr = state.pr
        if pr.get("closed_ts") is not None or not state.intervals:
            continue
        for person, charge in sorted(by_object.get(pr["object_id"], {}).items()):
            if kind == "review" and charge.role == "author":
                continue
            if kind == "author" and charge.role != "author":
                continue
            dims = _pr_dims(
                court, pr, maps, person=person,
                role="reviewer" if kind == "review" else "author",
            )
            dims["required"] = True
            samples.append(Sample(
                sample_id=f"{person}|{pr['object_id']}|open",
                value=float(charge.hours),
                start=charge.asked_since,
                end=court.snapshot,
                sample_time=court.snapshot,
                cohort="open",
                dims=dims,
            ))
    return EmitResult(metric, "episode", _select(samples, window, window_kind))


def emit_review_wait(court, data, window, window_kind="overlapped") -> EmitResult:
    return _episode_result(court, data, window, window_kind, kind="review")


def emit_author_wait(court, data, window, window_kind="overlapped") -> EmitResult:
    return _episode_result(court, data, window, window_kind, kind="author")


# --------------------------------------------------------------------------- #
# wip — the daily gauge
# --------------------------------------------------------------------------- #
def emit_wip(court, data, window, window_kind="sampled") -> EmitResult:
    """One sample per person per day (the queue series' own buckets).

    ``ballcourt.queue_series`` samples WIP at bucket midpoints. We call it with
    a 24-hour bucket so its per-person ``wip`` array *is* the daily gauge, and
    its mean equals this metric's mean by construction. The extra bucket the
    queue series appends after the window end is retained: with no interval
    covering it, it is a real zero, not an invented sample.
    """
    if not court.prs or not court.intervals:
        return EmitResult("wip", "gauge_day", available=False,
                          reason="no PR interval timeline in this store")
    series = ballcourt.queue_series(court, level="person", window=window,
                                    bucket_hours=24.0)
    start = window[0]
    samples: list[Sample] = []
    for entry in series.get("streams") or ():
        if entry.get("role") not in {"person", "sentinel"}:
            continue  # bots/synthetic queues are not a person
        person = entry.get("id")
        if person is None or person in court.bots:
            continue
        wip = entry.get("wip") or []
        for index, value in enumerate(wip):
            # bucket starts, so the last sample is the snapshot (never a
            # future instant); the queue series' mean is unchanged
            moment = start + timedelta(days=index)
            if moment > court.snapshot:
                continue
            samples.append(Sample(
                sample_id=f"{person}|{iso(moment)}",
                value=float(value),
                start=moment,
                end=moment,
                sample_time=moment,
                cohort="gauge_day",
                dims={"person": person, "person_kind": _person_kind(court, person)},
            ))
    # ``snapshot``: the gauge at the instant, by exact interval overlap
    counts: dict[str, int] = {}
    for interval in court.intervals:
        # the snapshot gauge counts the open tail too: that is the current WIP,
        # and it is not a "measured" interval (phase unobserved)
        if interval.abandoned:
            continue
        if not (interval.start <= court.snapshot <= interval.end):
            continue
        for person in interval.holders:
            if person in SYNTHETIC or person in court.bots:
                continue
            counts[person] = counts.get(person, 0) + 1
    for person, value in counts.items():
        samples.append(Sample(
            sample_id=f"{person}|snapshot",
            value=float(value),
            start=court.snapshot,
            end=court.snapshot,
            sample_time=court.snapshot,
            cohort="snapshot",
            dims={"person": person, "person_kind": _person_kind(court, person)},
        ))
    return EmitResult("wip", "gauge_day", _select(samples, window, window_kind))


# --------------------------------------------------------------------------- #
# in_flight_age — aging.in_flight, one row per open PR
# --------------------------------------------------------------------------- #
def emit_in_flight_age(court, data, window, window_kind="sampled") -> EmitResult:
    if not court.prs:
        return EmitResult("in_flight_age", "snapshot", available=False,
                          reason="no PR objects in this store")
    rows = aging_view.in_flight(court, data, kind="pr", stage="review")
    samples: list[Sample] = []
    for row in rows:
        holders = [
            holder for holder in (row.get("holder") or [])
            if holder.get("role") and not holder.get("queue")
        ]
        person = holders[0]["person"] if len(holders) == 1 else None
        role = holders[0]["role"] if len(holders) == 1 else ("queue" if not holders else "multiple")
        pr = {
            "repo": row.get("repo"),
            "pr_id": str(row.get("pr") or "").lstrip("#"),
            "object_id": row.get("object_id"),
            "state": "open",
            "closed_ts": None,
            "ticket_keys": [row["ticket"]] if row.get("ticket") else [],
            "actor": None,
        }
        dims = {
            "person": person,
            "person_kind": _person_kind(court, person),
            "role": role,
            "repo": row.get("repo"),
            "pr": f"{row.get('repo')}#{pr['pr_id']}" if row.get("repo") else None,
            "ticket": row.get("ticket"),
            "tickets": [row["ticket"]] if row.get("ticket") else [],
            "object_id": row.get("object_id"),
        }
        samples.append(Sample(
            sample_id=str(row.get("object_id")),
            value=float(row["age_hours"]),
            start=_parse(row.get("entered")),
            end=court.snapshot,
            sample_time=court.snapshot,
            cohort="all",
            dims=dims,
        ))
    return EmitResult("in_flight_age", "snapshot",
                      _select(samples, window, window_kind))


# --------------------------------------------------------------------------- #
# cycle — rules.cycle_time's PR cohort
# --------------------------------------------------------------------------- #
def emit_cycle(court, data, window, window_kind="created") -> EmitResult:
    if not court.prs:
        return EmitResult("cycle", "pr", available=False,
                          reason="no PR objects in this store")
    maps = _ticket_maps(court, data)
    samples: list[Sample] = []
    for state in court.prs:
        pr = state.pr
        created = pr.get("created_ts")
        if created is None:
            continue
        closed = pr.get("closed_ts")
        # rules.cycle_time's completed sample is a **merged** PR: a declined PR
        # is closed but never delivered, so it is not a completed cycle and
        # must not enter the median (the page excludes it by definition).
        if closed is not None and pr.get("state") != "merged":
            continue
        merged = closed is not None
        end = closed if merged else court.snapshot
        hours = round(court.business_hours(None, created, end), 2)
        samples.append(Sample(
            sample_id=pr["object_id"],
            value=hours,
            start=created,
            end=end,
            sample_time=end,
            cohort="completed" if merged else "open",
            dims=_pr_dims(court, pr, maps, person=pr.get("actor")),
        ))
    return EmitResult("cycle", "pr", _select(samples, window, window_kind))


# --------------------------------------------------------------------------- #
# segment_hours — jira.segment_hours, one sample per story segment
# --------------------------------------------------------------------------- #
def emit_segment_hours(court, data, window, window_kind="created") -> EmitResult:
    if data is None or not data.stories:
        return EmitResult("segment_hours", "story_segment", available=False,
                          reason="no STORY objects in this store (Jira layer absent)")
    verification = jira_analysis.uses_verification(data)
    samples: list[Sample] = []
    for story in data.stories:
        cycle = jira_analysis.cycle_for(story)
        boundaries = cycle.boundaries
        created = boundaries.get("created") or story.start
        done = boundaries.get("done")
        for key in jira_analysis.segment_keys(boundaries, verification=verification):
            hours = jira_analysis.segment_hours(court, cycle, key)
            if hours is None:
                continue
            t1, t2, _raw1, _raw2 = jira_analysis.segment_bounds_for(cycle, key)
            if t1 is None or t2 is None:
                continue
            person = _person_or_none(court, story.actor)
            samples.append(Sample(
                sample_id=f"{story.key}|{key}",
                value=float(hours),
                start=t1,
                end=t2,
                sample_time=t2,
                cohort="completed" if done is not None else "open",
                dims={
                    "person": person,
                    "person_kind": _person_kind(court, story.actor),
                    "ticket": story.key,
                    "segment": key,
                    "state": story.state or ("completed" if done else "open"),
                    "epic": story.epic_key,
                },
            ))
    return EmitResult("segment_hours", "story_segment",
                      _select(samples, window, window_kind))


# --------------------------------------------------------------------------- #
# throughput — merged PRs and done stories closed_in the window
# --------------------------------------------------------------------------- #
def emit_throughput(court, data, window, window_kind="closed_in") -> EmitResult:
    maps = _ticket_maps(court, data)
    samples: list[Sample] = []
    for state in court.prs:
        pr = state.pr
        closed = pr.get("closed_ts")
        if pr.get("state") != "merged" or closed is None:
            continue
        dims = _pr_dims(court, pr, maps, person=pr.get("actor"), kind="pr")
        samples.append(Sample(
            sample_id=f"pr:{pr['object_id']}",
            value=1.0,
            start=pr.get("created_ts"),
            end=closed,
            sample_time=closed,
            cohort="completed",
            dims=dims,
        ))
    if data is not None and data.stories:
        # the same population aging.story_cycle_cohort reports (completed and
        # closed in this window), so throughput and the story cycle agree
        for row in aging_view.story_cycle_cohort(court, data, window):
            story = jira_analysis.story_for(data, row["key"])
            if story is None:
                continue
            done = jira_analysis.story_done_at(story)
            person = _person_or_none(court, story.actor)
            samples.append(Sample(
                sample_id=f"story:{story.key}",
                value=1.0,
                start=story.start,
                end=done,
                sample_time=done,
                cohort="completed",
                dims={
                    "person": person,
                    "person_kind": _person_kind(court, story.actor),
                    "repo": None,
                    "pr": None,
                    "ticket": story.key,
                    "state": "done",
                    "kind": "story",
                    "epic": story.epic_key,
                },
            ))
    if not court.prs and not (data and data.stories):
        return EmitResult("throughput", "pr/story", available=False,
                          reason="no PR or STORY objects in this store")
    return EmitResult("throughput", "pr/story",
                      _select(samples, window, window_kind))


# --------------------------------------------------------------------------- #
# first_review — rules.time_to_first_review's sample
# --------------------------------------------------------------------------- #
def emit_first_review(court, data, window, window_kind="created") -> EmitResult:
    if not court.prs:
        return EmitResult("first_review", "pr", available=False,
                          reason="no PR objects in this store")
    maps = _ticket_maps(court, data)
    samples: list[Sample] = []
    for state in court.prs:
        pr = state.pr
        first = ballcourt.first_review(state)
        created = pr.get("created_ts")
        if created is None:
            continue
        if first is not None:
            # the wait ends at the first human review: an open PR whose review
            # already happened is a **completed** measurement for this metric
            # (rules.time_to_first_review counts it too). Censoring only applies
            # to a PR with no review yet.
            hours = round(
                court.business_hours(first["actor"], created, first["_ts"]), 2,
            )
            end = first["_ts"]
            cohort = "completed"
            dims = _pr_dims(court, pr, maps, person=first["actor"],
                            role="reviewer")
        else:
            # no human review yet: right-censored at close (or the snapshot)
            end = pr.get("closed_ts") or court.snapshot
            hours = round(court.business_hours(None, created, end), 2)
            cohort = "open"
            dims = _pr_dims(court, pr, maps, person=pr.get("actor"))
        samples.append(Sample(
            sample_id=pr["object_id"],
            value=hours,
            start=created,
            end=end,
            sample_time=end,
            cohort=cohort,
            dims=dims,
        ))
    return EmitResult("first_review", "pr", _select(samples, window, window_kind))


# --------------------------------------------------------------------------- #
# rounds — ballcourt.review_round_events (the definition rules.rework_loops uses)
# --------------------------------------------------------------------------- #
def emit_rounds(court, data, window, window_kind="created") -> EmitResult:
    if not court.prs:
        return EmitResult("rounds", "pr", available=False,
                          reason="no PR objects in this store")
    maps = _ticket_maps(court, data)
    samples: list[Sample] = []
    for state in court.prs:
        pr = state.pr
        if pr.get("closed_ts") is None:
            # the metric declares only a completed cohort; an open PR has no
            # completed round count to report
            continue
        pushes, unapprovals = ballcourt.review_round_events(state)
        samples.append(Sample(
            sample_id=pr["object_id"],
            value=float(len(pushes) + len(unapprovals)),
            start=pr.get("created_ts"),
            end=pr.get("closed_ts"),
            sample_time=pr.get("closed_ts"),
            cohort="completed",
            dims=_pr_dims(court, pr, maps, person=pr.get("actor")),
        ))
    return EmitResult("rounds", "pr", _select(samples, window, window_kind))


# --------------------------------------------------------------------------- #
# S9 — the pinned pairs and the page's PR-size histogram (§7.9)
# --------------------------------------------------------------------------- #
#: The internal dimension key a pair sample carries its y value under. Never a
#: declared dimension, never returned: the corr block reads it and drops it.
PAIR_Y = "_pair_y"


@dataclass(slots=True)
class PairResult:
    """One pinned pair's samples (both variables) and its eligible set."""

    pair: str
    samples: list[Sample] = field(default_factory=list)
    #: the population the pair could be measured on, before the x variable had
    #: to be present — ``coverage`` is ``len(samples) / len(eligible)``
    eligible: list[Sample] = field(default_factory=list)
    available: bool = True
    reason: str | None = None
    #: the page's own exclusion counts, for the pairs that report them
    excluded: dict[str, int] = field(default_factory=dict)


def _rounds_exclusions(states) -> dict[str, int]:
    """The three exclusions ``rules.rework_loops`` counts, over a PR cohort."""
    pre_first_review = 0
    pure_rebase = 0
    push_unapprovals = 0
    for state in states:
        first = ballcourt.first_review(state)
        for event in state.events:
            activity = event["activity"]
            if activity not in ("pr_pushed", "pr_unapproved"):
                continue
            if first is None or event["_ts"] < first["_ts"]:
                pre_first_review += 1
                continue
            attrs = event.get("attributes") or {}
            if activity == "pr_pushed":
                if (
                    attrs.get("push_class") == "pure_rebase"
                    and not attrs.get("approvals_lost")
                ):
                    pure_rebase += 1
            elif attrs.get("cause") == "push":
                push_unapprovals += 1
    return {
        "pre_first_review": pre_first_review,
        "pure_rebase": pure_rebase,
        "push_unapproval": push_unapprovals,
    }


def _emit_rounds_cycle(court, data, window, window_kind, sizes) -> PairResult:
    if not court.prs:
        return PairResult("rounds_cycle", available=False,
                          reason="no PR objects in this store")
    maps = _ticket_maps(court, data)
    samples: list[Sample] = []
    selected_states = []
    for state in court.prs:
        pr = state.pr
        created = pr.get("created_ts")
        if created is None:
            continue
        if window_kind == "created" and _in_window(created, window):
            selected_states.append(state)
        closed = pr.get("closed_ts")
        # the page pairs only MERGED PRs: a declined PR is closed but was not
        # delivered work, and its long idle cycle flips the correlation's sign
        if closed is None or pr.get("state") != "merged":
            continue
        pushes, unapprovals = ballcourt.review_round_events(state)
        # the page's own span helper: created → merged business hours for the
        # PR (no person), the same value rules.rework_loops pairs with rounds
        hours = round(court.business_hours(None, created, closed), 2)
        sample = Sample(
            sample_id=pr["object_id"],
            value=float(len(pushes) + len(unapprovals)),
            start=created,
            end=closed,
            sample_time=closed,
            cohort="completed",
            dims=_pr_dims(court, pr, maps, person=pr.get("actor")),
        )
        sample.dims[PAIR_Y] = hours
        samples.append(sample)
    result = PairResult(
        "rounds_cycle",
        samples=_select(samples, window, window_kind),
        # every merged sample is measurable on both variables
        eligible=_select(samples, window, window_kind),
        # the page counts excluded events over its **created** cohort (all
        # states), not only the merged samples r is measured on
        excluded=(
            _rounds_exclusions(selected_states) if window_kind == "created" else {}
        ),
    )
    return result


def _emit_size_wait(court, data, window, window_kind, sizes) -> PairResult:
    if not court.prs:
        return PairResult("size_wait", available=False,
                          reason="no PR objects in this store")
    maps = _ticket_maps(court, data)
    samples: list[Sample] = []
    eligible: list[Sample] = []
    for state in court.prs:
        pr = state.pr
        created = pr.get("created_ts")
        if created is None:
            continue
        first = ballcourt.first_review(state)
        if first is None:
            continue
        hours = round(
            court.business_hours(first["actor"], created, first["_ts"]), 2,
        )
        cohort = "completed" if pr.get("closed_ts") is not None else "open"
        dims = _pr_dims(court, pr, maps, person=first["actor"], role="reviewer")
        eligible.append(Sample(
            sample_id=pr["object_id"],
            value=None,
            start=created,
            end=first["_ts"],
            sample_time=first["_ts"],
            cohort=cohort,
            dims=dict(dims),
        ))
        info = (sizes or {}).get(pr["object_id"]) or {}
        lines = info.get("diff_size")
        if lines is None:
            continue  # partial capture: the x variable is missing, not zero
        sample = Sample(
            sample_id=pr["object_id"],
            value=float(lines),
            start=created,
            end=first["_ts"],
            sample_time=first["_ts"],
            cohort=cohort,
            dims=dict(dims),
        )
        sample.dims[PAIR_Y] = hours
        samples.append(sample)
    selected = _select(samples, window, window_kind)
    selected_eligible = _select(eligible, window, window_kind)
    if selected:
        return PairResult("size_wait", samples=selected,
                          eligible=selected_eligible)
    reason = (
        "no PR in the window has a human first review"
        if not selected_eligible else
        "no PR in the window captured a diff size "
        "(load_pr_sizes found no lines_added/lines_removed or diff_size)"
    )
    return PairResult("size_wait", samples=[], eligible=selected_eligible,
                      available=False, reason=reason)


def emit_pair(pair_id: str, court, data, window, window_kind: str = "created",
              sizes: dict[str, dict] | None = None) -> PairResult:
    """Emit one registry-pinned pair: both variables, never an ad-hoc x/y."""
    if pair_id == "rounds_cycle":
        return _emit_rounds_cycle(court, data, window, window_kind, sizes)
    if pair_id == "size_wait":
        return _emit_size_wait(court, data, window, window_kind, sizes)
    raise KeyError(pair_id)


def pr_size_histogram(court, window, sizes: dict[str, dict] | None,
                      bins: str) -> dict:
    """The page's own PR-size histogram: same edges, same counts.

    ``rules.pr_size_distribution`` is the equality source, so the server never
    re-derives a bin edge and never accepts one from the model. ``eligible`` is
    the page's PR cohort (created in the window, all states); ``coverage`` is
    the sized subset over it.
    """
    if bins not in registry.HISTOGRAMS:
        raise KeyError(bins)
    if not court.prs:
        return {"available": False, "reason": "no PR objects in this store",
                "edges": [0, 1], "counts": [0], "n": 0, "eligible": 0,
                "coverage": 0.0, "max": 0}
    distribution = rules.pr_size_distribution(court, window, sizes or {})
    key = "lines" if bins == "pr_size_lines" else "commits"
    series = distribution[key]
    eligible = int(distribution["n"])
    available = True
    reason = None
    if key == "lines" and not series["available"]:
        available = False
        reason = (
            "no PR captured a diff size on this store; the page's lines "
            "histogram is unavailable (commits are still measured)"
        )
    values = list(series["values"])
    edges = list(series["edges"])
    n = len(values) if key == "commits" else int(series.get("n") or len(values))
    coverage = round(n / eligible, 3) if eligible else 0.0
    return {
        "available": available,
        "reason": reason,
        # the page's final bar is closed at the top; a value outside the edges
        # is impossible by construction and the counters stay 0 rather than
        # silently folding into a bar
        "under": sum(1 for value in values if value < edges[0]),
        "over": sum(1 for value in values if value >= edges[-1]),
        "edges": edges,
        "counts": list(series["counts"]),
        "n": n,
        "eligible": eligible,
        "coverage": coverage,
        "max": int(series.get("max") or 0),
    }


# --------------------------------------------------------------------------- #
# story_count — jira.cohort
# --------------------------------------------------------------------------- #
def emit_story_count(court, data, window, window_kind="created") -> EmitResult:
    if data is None or not data.stories:
        return EmitResult("story_count", "story", available=False,
                          reason="no STORY objects in this store (Jira layer absent)")
    samples: list[Sample] = []
    for story in jira_analysis.cohort(data, window):
        done = jira_analysis.story_done_at(story)
        open_story = story.state == LIVE_TICKET_STATE and done is None
        person = _person_or_none(court, story.actor)
        samples.append(Sample(
            sample_id=story.key,
            value=1.0,
            start=story.start,
            end=done,
            sample_time=story.start,
            cohort="open" if open_story else "completed",
            dims={
                "person": person,
                "person_kind": _person_kind(court, story.actor),
                "ticket": story.key,
                "state": story.state or ("open" if open_story else "completed"),
                "epic": story.epic_key,
            },
        ))
    return EmitResult("story_count", "story",
                      _select(samples, window, window_kind))


# --------------------------------------------------------------------------- #
# phase 2/3: absence facts, joined dimensions and clipping
# --------------------------------------------------------------------------- #
@dataclass(slots=True)
class FactContext:
    """Page-defined facts shared by every sample of one query (§5.5, §5.3).

    Built once per request from the same ``BallCourt``/``JiraData`` the pages
    read, so an absence predicate cannot drift from the hygiene/delivery/jira
    definition. The expensive halves (a liveness+cycle pass per story, a first
    review per PR, the sprint membership per story) are built **only when the
    query names the dimension that needs them** — a plain aggregate pays none
    of it.
    """

    court: Any
    data: Any
    stories_by_key: dict[str, Any] = field(default_factory=dict)
    epic_objects: dict[str, dict] = field(default_factory=dict)
    memberships: dict[str, dict] = field(default_factory=dict)
    story_flags: dict[str, dict] = field(default_factory=dict)
    pr_flags: dict[str, dict] = field(default_factory=dict)
    pr_tickets: dict[str, list[str]] = field(default_factory=dict)
    #: prd/98 A1: ``key -> state`` from the loaded STORY/EPIC layer, so a PR
    #: row's ticket map is a dictionary lookup and not a second query.
    ticket_states: dict[str, str] = field(default_factory=dict)
    #: the matching ``key -> STORY|EPIC`` map ``primary_ticket`` chooses with
    ticket_kinds: dict[str, str] = field(default_factory=dict)
    #: prd/98 A1: ``object_id -> delivery row`` for the current snapshot, built
    #: once and shared by the PR rows and the holder point.
    delivery_rows: dict[str, dict] = field(default_factory=dict)
    done_keys: frozenset = frozenset()
    store_has_target: bool = False
    store_has_links: bool = False
    ready: set = field(default_factory=set)


def context(court, data) -> FactContext:
    """The cheap half: the story/epic maps, done keys and each PR's tickets."""
    ctx = FactContext(court=court, data=data)
    done = jira_analysis.done_keys(data) if data is not None else set()
    ctx.done_keys = frozenset(done)
    if data is not None:
        ctx.epic_objects = dict(getattr(data, "epic_objects", {}) or {})
        # the page's own key→state map (stories and epic keys), so a ticket
        # state on a row is the same string the ticket page prints
        _kind_by_key, state_by_key = ballcourt.ticket_maps(data)
        ctx.ticket_kinds = dict(_kind_by_key)
        ctx.ticket_states = dict(state_by_key)
        for story in data.stories:
            ctx.stories_by_key[story.key] = story
            if story.target_start or story.target_end:
                ctx.store_has_target = True
            if story.links_out or story.links_in:
                ctx.store_has_links = True
    for state in court.prs:
        pr = state.pr
        tickets = [str(key) for key in (pr.get("ticket_keys") or ())]
        ctx.pr_tickets[pr["object_id"]] = tickets
    return ctx


def _ensure_memberships(ctx: FactContext) -> None:
    if "memberships" in ctx.ready:
        return
    ctx.ready.add("memberships")
    for story in (ctx.data.stories if ctx.data is not None else ()):
        ctx.memberships[story.key] = jira_analysis._membership(story)


def _ensure_story_flags(ctx: FactContext) -> None:
    if "story_flags" in ctx.ready:
        return
    ctx.ready.add("story_flags")
    # "Done in Jira, PR open" is the **canonical-ticket** fact hygiene prints
    # (tickets.done_but_open + ballcourt.primary_ticket): a PR that merely names
    # an old done story next to the story it is actually working is not that
    # story's open PR. Build the set once, then flag the owning story only.
    kind_by_key, state_by_key = _ticket_maps(ctx.court, ctx.data)
    open_done_tickets: set[str] = set()
    for state in ctx.court.prs:
        pr = state.pr
        if pr.get("closed_ts") is not None:
            continue
        canonical = ballcourt.primary_ticket(
            ctx.pr_tickets.get(pr["object_id"]) or [],
            kind_by_key=kind_by_key, state_by_key=state_by_key,
        )
        if canonical and canonical in ctx.done_keys:
            open_done_tickets.add(canonical)
    for story in (ctx.data.stories if ctx.data is not None else ()):
        done_at = jira_analysis.story_done_at(story)
        liveness = aging_view.liveness(
            ctx.court, story, done=done_at is not None,
        )
        cycle = jira_analysis._cycle(story)
        created = cycle.boundaries.get("created") or story.start
        # an age/abandonment fact is about **open** work: a done story is
        # neither unobserved nor abandoned (aging only lists open items)
        done_flag = done_at is not None
        ctx.story_flags[story.key] = {
            "has_pr": bool(story.prs),
            "has_target": bool(story.target_start or story.target_end),
            "has_links": bool(story.links_out or story.links_in),
            "merged_open": story.key in open_done_tickets,
            "boundary_missing": bool(cycle.missing),
            "unobserved": liveness["state"] == "unobserved" and not done_flag,
            "abandoned": liveness["state"] == "dead" and not done_flag,
            # internal
            "_done": done_flag,
            "_created": created,
            "_age_hours": (
                round(ctx.court.business_hours(
                    story.actor, created, done_at or ctx.court.snapshot,
                ), 2)
                if created is not None else None
            ),
        }


def _ensure_pr_flags(ctx: FactContext) -> None:
    if "pr_flags" in ctx.ready:
        return
    ctx.ready.add("pr_flags")
    kind_by_key, state_by_key = _ticket_maps(ctx.court, ctx.data)
    for state in ctx.court.prs:
        pr = state.pr
        tickets = ctx.pr_tickets.get(pr["object_id"]) or []
        # the same canonical ticket the PR samples carry (``_pr_dims``), so the
        # PR-side absence/join facts cannot disagree with the row's ticket
        canonical = (
            ballcourt.primary_ticket(
                tickets, kind_by_key=kind_by_key, state_by_key=state_by_key,
            )
            if tickets else None
        )
        story = ctx.stories_by_key.get(canonical) if canonical else None
        intervals = state.intervals
        tail = max(intervals, key=lambda i: i.end) if intervals else None
        ctx.pr_flags[pr["object_id"]] = {
            "never_reviewed": ballcourt.first_review(state) is None,
            "unobserved": bool(
                tail is not None and tail.phase == SNAPSHOT_PHASE
            ),
            "merged_open": bool(
                canonical in ctx.done_keys and pr.get("closed_ts") is None
            ) if canonical else False,
            "has_pr": True,
            "has_target": bool(
                story and (story.target_start or story.target_end)
            ),
            "has_links": bool(story and (story.links_out or story.links_in)),
            # internal: the PR row's canonical ticket (§8.2 title contract)
            "_ticket": canonical,
        }


def _canonical_epic(ctx: FactContext, ticket: str | None) -> str | None:
    story = ctx.stories_by_key.get(ticket) if ticket else None
    return story.epic_key if story is not None else None


def _ticket_epics(ctx: FactContext, tickets: list[str]) -> list[str]:
    out: list[str] = []
    for ticket in tickets:
        epic = _canonical_epic(ctx, ticket)
        if epic and epic not in out:
            out.append(epic)
    return out


def _story_sprints(ctx: FactContext, ticket: str | None) -> list[int]:
    _ensure_memberships(ctx)
    membership = ctx.memberships.get(ticket) if ticket else None
    if not membership:
        return []
    return list(membership.get("sprints") or ())


def _local_kind(sample: Sample, family: str) -> str:
    if family == "pr/story":
        return "story" if sample.dims.get("kind") == "story" else "pr"
    return family


def enrich_epic(samples: list[Sample], sample_kind: str,
                ctx: FactContext) -> None:
    """Resolve ``epic`` (and its object state) on every sample (§5.3).

    A PR-shaped sample reaches epics through its tickets (many); a story-shaped
    sample names one (``story.epic_key``). ``primary`` is the canonical ticket's
    epic, so a multi-ticket PR is counted once; ``explode`` repeats the sample
    later from ``epics`` — never here.
    """
    family = registry.sample_family(sample_kind)
    for sample in samples:
        dims = sample.dims
        local = _local_kind(sample, family)
        ticket = dims.get("ticket")
        if local == "story":
            epics = [dims["epic"]] if dims.get("epic") else []
            primary = dims.get("epic")
        else:
            tickets = [
                str(key) for key in (
                    ctx.pr_tickets.get(dims.get("object_id"))
                    or dims.get("tickets") or ()
                )
            ]
            epics = _ticket_epics(ctx, tickets)
            primary = _canonical_epic(ctx, ticket) or (epics[0] if epics else None)
        dims["epics"] = epics
        dims["epic"] = primary
        dims["epic_state"] = (
            (ctx.epic_objects.get(primary) or {}).get("state") or "missing"
            if primary else "missing"
        )


def enrich_sprint(samples: list[Sample], sample_kind: str,
                  ctx: FactContext) -> None:
    """Resolve ``sprint``: many across a story's carries, one for a PR."""
    for sample in samples:
        dims = sample.dims
        sprints = _story_sprints(ctx, dims.get("ticket"))
        dims["sprints"] = sprints
        dims["sprint"] = sprints[0] if sprints else None


def enrich_joins(samples: list[Sample], sample_kind: str,
                 ctx: FactContext) -> None:
    """Both joined dimensions (kept for callers that name no dimension set)."""
    enrich_epic(samples, sample_kind, ctx)
    enrich_sprint(samples, sample_kind, ctx)


def attach_absence(samples: list[Sample], sample_kind: str, ctx: FactContext) -> None:
    """Attach the boolean absence facts each sample kind can answer."""
    family = registry.sample_family(sample_kind)
    locals_ = {_local_kind(sample, family) for sample in samples}
    if "story" in locals_:
        _ensure_story_flags(ctx)
    if "pr" in locals_:
        _ensure_pr_flags(ctx)
    for sample in samples:
        dims = sample.dims
        local = _local_kind(sample, family)
        if local == "story":
            flags = ctx.story_flags.get(dims.get("ticket")) or {}
        elif local == "pr":
            flags = ctx.pr_flags.get(dims.get("object_id")) or {}
        else:
            flags = {}
        for name in registry.ABSENCE_DIMENSIONS:
            if name in flags:
                dims[name] = bool(flags[name])


def pending_dimensions(dimensions, ctx: FactContext) -> list[dict]:
    """The ``gaps`` a pending fact must add instead of a bare negative (§5.5)."""
    gaps: list[dict] = []
    for dim in dimensions:
        if dim == "has_target" and not ctx.store_has_target:
            gaps.append({
                "dimension": dim, "field": "target_end",
                "why": "not ingested yet on this store",
            })
        elif dim == "has_links" and not ctx.store_has_links:
            gaps.append({
                "dimension": dim, "field": "links",
                "why": "not ingested yet on this store",
            })
    return gaps


def clip_samples(samples: list[Sample], window: tuple[datetime, datetime],
                 court, *, person_key: str = "person") -> None:
    """Price only the hours inside the window (``clip: true``, §11.2).

    Overlapped episodes are whole-span by default (page-equal). Clipping counts
    the intersection on the holder's own business calendar, which is **not** the
    page's whole-episode number — the block is labelled non-page-equal.
    """
    for sample in samples:
        if sample.start is None or sample.end is None:
            continue
        start = max(sample.start, window[0])
        end = min(sample.end, window[1])
        if end < start:
            end = start
        person = sample.dims.get(person_key)
        sample.value = float(round(court.business_hours(person, start, end), 2))


# --------------------------------------------------------------------------- #
# S5 — row entities (§7.5). One entity per call; the allowlist lives in the
# registry, the values come from the page function that renders the same fact.
# --------------------------------------------------------------------------- #
def _iso(value) -> str | None:
    return iso(value) if value is not None else None


def _hours(court, person, start, end) -> float | None:
    if start is None or end is None or end < start:
        return None
    return round(court.business_hours(person, start, end), 2)


#: prd/98 A1: how many ticket keys the bounded ``ticket_states`` map prints.
#: A stacked PR can name several; the row lists the first N and says how many
#: it left out, so the map cannot grow the row past the wire budget.
TICKET_STATE_LIMIT = 8


def _human_pending(interval) -> list[str]:
    """The reviewers still owing a verdict, never a synthetic queue label."""
    return [
        person for person in (interval.pending_all if interval is not None else ())
        if person not in SYNTHETIC
    ]


def _ticket_state_fields(ctx: FactContext, tickets, canonical: str | None) -> dict:
    """``ticket_states``/``ticket_states_more``/``primary_ticket_state``.

    The states come from the loaded Jira layer (``ballcourt.ticket_maps``), the
    same map the ticket page and ``primary_ticket`` read; a key the store does
    not know maps to ``null`` — never a fabricated "open".
    """
    keys = [str(key) for key in (tickets or ())]
    shown = keys[:TICKET_STATE_LIMIT]
    return {
        "ticket_states": {key: ctx.ticket_states.get(key) for key in shown},
        "ticket_states_more": max(0, len(keys) - len(shown)),
        "primary_ticket_state": (
            ctx.ticket_states.get(canonical) if canonical else None
        ),
    }


def _delivery_rows(court, data, ctx: FactContext) -> dict[str, dict]:
    """The delivery page's rows for the current snapshot, built once per query.

    prd/98 A1: ``stale_reasons``, ``has_reviewer``, the approval names and the
    reviewer counts must be the page's own numbers. Reading them from
    :func:`ballcourt.delivery_list` (rather than re-deriving them) is what makes
    the query and the page unable to disagree.
    """
    if "delivery" in ctx.ready:
        return ctx.delivery_rows
    ctx.ready.add("delivery")
    delivery = ballcourt.delivery_list(
        court, window=(court.snapshot - timedelta(days=90), court.snapshot),
        done_tickets=set(ctx.done_keys),
    )
    ctx.delivery_rows = {
        row["object_id"]: row for row in delivery.get("rows") or ()
    }
    return ctx.delivery_rows


def _pr_row_base(pr: dict, state, ctx: FactContext) -> dict:
    """The fields every PR row carries, open or closed."""
    flags = ctx.pr_flags.get(pr["object_id"]) or {}
    row = {
        "pr": f"{pr['repo']}#{pr['pr_id']}",
        "repo": pr["repo"],
        "number": pr["pr_id"],
        "ticket": flags.get("_ticket"),
        "tickets": list(pr.get("ticket_keys") or ()),
        "author": pr.get("actor"),
        "state": pr.get("state"),
        "created": _iso(pr.get("created_ts")),
        "commits": len(state.commits),
        "never_reviewed": bool(flags.get("never_reviewed")),
        "has_pr": True,
    }
    row.update(
        _ticket_state_fields(ctx, row["tickets"], row["ticket"]),
    )
    return row


def _closed_pr_fields(court, state) -> dict:
    """A finished PR's row: no current holder, no current wait.

    A merged or declined PR is not a gap and nobody holds it. Its age is the
    whole lifespan (created → closed); the last event is the store's own last
    event, not a re-derived label.
    """
    pr = state.pr
    closed = pr.get("closed_ts")
    last = state.intervals[-1] if state.intervals else None
    latest = max(
        state.events or (),
        key=lambda event: (event["_ts"], event.get("key") or ""),
        default=None,
    )
    age = (
        round(court.business_hours(None, pr.get("created_ts"), closed), 2)
        if closed is not None and pr.get("created_ts") is not None else None
    )
    return {
        "waiting_since": None,
        "waiting_hours": None,
        "age_hours": age,
        "age_business_days": (
            round(age / BUSINESS_HOURS_PER_DAY, 2)
            if age is not None else None
        ),
        "phase": "closed",
        "ball": None,
        "waiting_for": None,
        "holders": [],
        "waiting_on": [],
        "holder_label": None,
        "holder_role": None,
        "stale": False,
        "stale_reasons": [],
        "has_reviewer": bool(_human_pending(last)),
        "approved": sorted(last.approved) if last is not None else [],
        "unobserved": False,
        "stalled": False,
        "blocked": False,
        "ci": False,
        "rebasing": False,
        "reviewers_total": len(last.roster) if last is not None else None,
        "reviewers_pending": (
            len(last.pending_all) if last is not None else None
        ),
        "reviewers_approved": (
            len(last.approved) if last is not None else None
        ),
        "dependents": 0,
        "impact_hours": None,
        "last_event": _iso(latest["_ts"]) if latest is not None else None,
        "last_event_activity": (
            latest.get("activity") if latest is not None else None
        ),
        "last_event_actor": (
            latest.get("actor") if latest is not None else None
        ),
    }


def _open_pr_fallback(court, state) -> dict:
    """An open PR the delivery page did not render (no event timeline yet)."""
    pr = state.pr
    last = state.intervals[-1] if state.intervals else None
    created = pr.get("created_ts")
    age = (
        round(court.business_hours(None, created, court.snapshot), 2)
        if created is not None else None
    )
    waiting_since = last.start if last is not None else created
    waiting = (
        round(court.business_hours(None, waiting_since, court.snapshot), 2)
        if waiting_since is not None else None
    )
    return {
        "waiting_since": _iso(waiting_since),
        "waiting_hours": waiting,
        "age_hours": age,
        "age_business_days": (
            round(age / BUSINESS_HOURS_PER_DAY, 2)
            if age is not None else None
        ),
        "phase": last.phase if last is not None else None,
        "ball": last.ball if last is not None else None,
        "waiting_for": None,
        "holders": [],
        "waiting_on": [],
        "holder_label": None,
        "holder_role": None,
        "stale": False,
        "stale_reasons": [],
        "has_reviewer": bool(_human_pending(last)),
        "approved": sorted(last.approved) if last is not None else [],
        "unobserved": bool(last is not None and last.phase == SNAPSHOT_PHASE),
        "stalled": False,
        "blocked": False,
        "ci": bool(last.ci) if last is not None else False,
        "rebasing": bool(last is not None and last.phase == "rebasing"),
        "reviewers_total": len(last.roster) if last is not None else None,
        "reviewers_pending": (
            len(last.pending_all) if last is not None else None
        ),
        "reviewers_approved": (
            len(last.approved) if last is not None else None
        ),
        "dependents": 0,
        "impact_hours": None,
        "last_event": _iso(last.start) if last is not None else None,
        "last_event_activity": None,
        "last_event_actor": None,
    }


def _rows_pr(court, data, ctx: FactContext) -> list[dict]:
    """Every PR in the store, not only the open delivery queue (§7.5).

    Rows are windowed on ``created`` by the caller, so a merged PR from last
    month is answerable with ``where state=merged``. The open rows keep the
    delivery page's own fields (waiting, holders, phase); a closed row says
    ``phase: closed`` and carries no holder — a merged PR is finished, not a
    gap.
    """
    _ensure_pr_flags(ctx)
    open_rows = _delivery_rows(court, data, ctx)
    rows: list[dict] = []
    for state in court.prs:
        pr = state.pr
        row = _pr_row_base(pr, state, ctx)
        live = open_rows.get(pr["object_id"])
        if live is not None:
            holders = list(live.get("waiting_on") or ())
            row.update({
                "waiting_since": live.get("waiting_since"),
                "waiting_hours": live.get("waiting_hours"),
                "age_hours": live.get("age_hours"),
                "age_business_days": live.get("age_business_days"),
                "phase": live.get("phase"),
                "ball": live.get("ball"),
                "waiting_for": live.get("waiting_for"),
                "holders": holders,
                "waiting_on": holders,
                "holder_label": live.get("holder_label"),
                "holder_role": live.get("holder_role"),
                "stale": bool(live.get("stale")),
                # prd/98 A1/A3: the page's own reasons and pending set
                "stale_reasons": list(live.get("stale_reasons") or ()),
                "has_reviewer": bool(live.get("reviewers_pending")),
                "approved": sorted(live.get("approved") or ()),
                "unobserved": bool(live.get("unobserved")),
                "stalled": bool(live.get("stalled")),
                "blocked": bool(live.get("blocked")),
                "ci": bool(live.get("ci")),
                "rebasing": bool(live.get("rebasing")),
                "reviewers_total": live.get("reviewers_total"),
                "reviewers_pending": live.get("reviewers_pending"),
                "reviewers_approved": live.get("reviewers_approved"),
                "dependents": live.get("dependents"),
                "impact_hours": live.get("impact_hours"),
                "last_event": live.get("last_event"),
                "last_event_activity": live.get("last_event_activity"),
                "last_event_actor": live.get("last_event_actor"),
                "commits": live.get("commits", row["commits"]),
            })
        elif pr.get("closed_ts") is not None:
            row.update(_closed_pr_fields(court, state))
        else:
            row.update(_open_pr_fallback(court, state))
        rows.append(row)
    return rows


def _story_segment(court, data, story) -> dict:
    """The workflow segment the story is in now, and how long it has been there.

    prd/98 A5: the current segment is the **last** segment with a measured left
    boundary (``jira._cycle``'s ordered bounds); its right boundary closes the
    span, or is still missing and the hours run to the snapshot. The cycle is
    memoised on the story (``Story._cycle_cache``), so asking a thousand rows
    derives a cycle once per story, never once per row.

    A story with no created boundary has no segment at all: the four values are
    ``null`` and ``segment_note`` says why. A censored segment still has a
    measured ``waiting_hours`` and carries a note saying the span is open.
    """
    cycle = jira_analysis._cycle(story)
    keys = jira_analysis.segment_keys(
        cycle.boundaries, verification=jira_analysis.uses_verification(data),
    )
    current: tuple[str, datetime, datetime | None] | None = None
    for key in keys:
        t1, t2, _raw1, _raw2 = jira_analysis.segment_bounds_for(cycle, key)
        if t1 is not None:
            current = (key, t1, t2)
    if current is None:
        return {
            "segment": None,
            "segment_label": None,
            "waiting_since": None,
            "waiting_hours": None,
            "segment_note": (
                "no cycle boundary: the story has no created event, so no "
                "segment can be measured"
            ),
        }
    key, start, end = current
    return {
        "segment": key,
        "segment_label": SEGMENT_LABEL.get(key),
        "waiting_since": _iso(start),
        "waiting_hours": _hours(
            court, story.actor, start, end if end is not None else court.snapshot,
        ),
        "segment_note": (
            None if end is not None else
            "censored: the segment has no right boundary yet; its hours run to "
            "the snapshot"
        ),
    }


def _story_rows(court, data, ctx: FactContext, *,
                segments: bool = True) -> list[dict]:
    """Every story row; ``segments`` is False for the ticket projection.

    prd/98 A5: the segment costs a cycle per story, so it is computed for
    ``entity: story`` only (the ticket projection never carries it) — and the
    cycle itself is memoised on the Story object.
    """
    _ensure_story_flags(ctx)
    _ensure_memberships(ctx)
    rows: list[dict] = []
    for story in (data.stories if data is not None else ()):
        flags = ctx.story_flags.get(story.key) or {}
        membership = ctx.memberships.get(story.key) or {}
        epic = story.epic_key
        prs = [
            f"{state.pr['repo']}#{state.pr['pr_id']}" for state in story.prs
        ]
        open_prs = sum(
            1 for state in story.prs if state.pr.get("closed_ts") is None
        )
        row = {
            "key": story.key,
            "state": story.state,
            "assignee": story.assignee,
            "reporter": story.reporter,
            "owner_kind": story.owner_kind,
            "issue_type": story.issue_type,
            "points": story.points,
            "epic": epic,
            "epic_state": (
                (ctx.epic_objects.get(epic) or {}).get("state") or "missing"
                if epic else "missing"
            ),
            "sprint": membership.get("first_sprint"),
            "sprints": list(membership.get("sprints") or ()),
            "created": _iso(story.start),
            "closed": _iso(story.closed),
            "done_at": _iso(jira_analysis.story_done_at(story)),
            "age_hours": flags.get("_age_hours"),
            "prs": prs,
            # internal: the ticket row's own count (never projected on story)
            "_open_prs": open_prs,
            "has_pr": bool(flags.get("has_pr")),
            "has_target": bool(flags.get("has_target")),
            "has_links": bool(flags.get("has_links")),
            "merged_open": bool(flags.get("merged_open")),
            "boundary_missing": bool(flags.get("boundary_missing")),
            "unobserved": bool(flags.get("unobserved")),
            "abandoned": bool(flags.get("abandoned")),
        }
        if segments:
            row.update(_story_segment(court, data, story))
        rows.append(row)
    return rows


def _rows_story(court, data, ctx: FactContext) -> list[dict]:
    return _story_rows(court, data, ctx)


def _rows_ticket(court, data, ctx: FactContext) -> list[dict]:
    """prd/98 A2: the same STORY object, through the ticket projection.

    A ``TICKET`` object in this store is a link placeholder (no state, no
    created instant), so it is not a row: the ticket is the STORY object, which
    is exactly the source ``entity: story`` reads.
    """
    fields = (
        "key", "state", "issue_type", "points", "epic", "epic_state", "sprint",
        "created", "age_hours", "prs", "merged_open", "has_pr", "has_target",
        "has_links",
    )
    rows: list[dict] = []
    for story_row in _story_rows(court, data, ctx, segments=False):
        row = {field: story_row.get(field) for field in fields}
        row["open_prs"] = story_row.get("_open_prs", 0)
        row["done_with_open_pr"] = (
            str(story_row.get("state") or "").lower() in {"done", "closed"}
            and row["open_prs"] > 0
        )
        rows.append(row)
    return rows


def _rows_thread(court, data, threads) -> list[dict]:
    rows: list[dict] = []
    for thread in threads or ():
        created = thread.get("created_at")
        closed = thread.get("closed_at")
        repo = thread.get("repo")
        number = thread.get("pr_id")
        rows.append({
            "id": thread.get("object_id"),
            "repo": repo,
            "number": number,
            "pr": f"{repo}#{number}" if repo and number is not None else None,
            "state": thread.get("state"),
            "created": _iso(created),
            "closed": _iso(closed),
            "age_hours": _hours(court, None, created, closed or court.snapshot),
            "comment_kind": thread.get("comment_kind"),
            "comment_type": thread.get("comment_type"),
            "thread_outcome": thread.get("thread_outcome"),
            "severity": thread.get("severity"),
            "anchor_class": thread.get("anchor_class"),
            "classifier_version": thread.get("classifier_version"),
        })
    return rows


def _rows_worklog(court, data) -> list[dict]:
    rows: list[dict] = []
    for story in (data.stories if data is not None else ()):
        for event in story.of("worklogged"):
            attributes = event.get("attributes") or {}
            seconds = int(attributes.get("time_spent_seconds") or 0)
            delay = int(attributes.get("log_delay_seconds") or 0)
            stamp = event["_ts"]
            rows.append({
                "ts": _iso(stamp),
                "actor": event.get("actor"),
                "key": story.key,
                "seconds": seconds,
                "hours": round(seconds / 3600.0, 2),
                "started": _iso(stamp - timedelta(seconds=delay)),
                "log_delay_hours": round(delay / 3600.0, 2) if delay else 0.0,
            })
    return rows


def _rows_sprint(court, data, window) -> list[dict]:
    if data is None or not data.sprints:
        return []
    payload = jira_analysis.sprints(court, data, window)
    rows: list[dict] = []
    for band in payload.get("sprints") or ():
        rows.append({
            "sprint_id": band.get("sprint_id"),
            "sprint_no": band.get("sprint_no"),
            "state": band.get("state"),
            "start": band.get("start"),
            "end": band.get("end"),
            "planned_end": band.get("planned_end"),
            "days": band.get("days"),
            "goal_class": band.get("goal_class"),
            "stories": len(band.get("stories") or ()),
            "committed": len(band.get("committed_stories") or ()),
            "adopted": len(band.get("adopted_stories") or ()),
            "points": band.get("points"),
            "committed_points": band.get("committed_points"),
            "adopted_points": band.get("adopted_points"),
            "done": band.get("done"),
            "done_points": band.get("done_points"),
            "done_by_end": band.get("done_by_end"),
            "done_late": band.get("done_late"),
            "never_done": band.get("never_done"),
            "unmerged": band.get("unmerged"),
            "open_stories": band.get("open_stories"),
            "carried_in": len(band.get("carried_in") or ()),
            "carried_out": len(band.get("carried_out") or ()),
            "late_hours": band.get("late_hours"),
        })
    return rows


def _rows_epic(court, data, ctx: FactContext) -> list[dict]:
    """One row per **EPIC object**, never a bare ``story.epic_key``.

    A story may name a key with no EPIC object (an orphan reference); that key
    is not an epic and must not appear as a 169th row beside the 71 the epic
    page counts. The orphan's stories are simply not grouped here.
    """
    _ensure_story_flags(ctx)
    keys = set(ctx.epic_objects)
    stories_by_key: dict[str, list] = {}
    for story in (data.stories if data is not None else ()):
        if story.epic_key:
            stories_by_key.setdefault(story.epic_key, []).append(story)
    rows: list[dict] = []
    for key in sorted(keys):
        obj = ctx.epic_objects.get(key) or {}
        stories = stories_by_key.get(key) or []
        rows.append({
            "epic": key,
            "state": obj.get("state") or "missing",
            "created": _iso(obj.get("created")),
            "closed": _iso(obj.get("closed")),
            "stories": len(stories),
            "open_stories": sum(1 for story in stories if not ctx.story_flags
                                .get(story.key, {}).get("_done")),
            "done_stories": sum(1 for story in stories if ctx.story_flags
                                .get(story.key, {}).get("_done")),
            "points": sum(int(story.points or 0) for story in stories),
            "has_target": bool(obj.get("target_start") or obj.get("target_end")),
            "has_links": bool(obj.get("links_out") or obj.get("links_in")),
        })
    return rows


def _rows_handover(court, window) -> list[dict]:
    payload = ballcourt.blocking_graph(court, level="person", window=window)
    return [
        {
            "from": edge.get("from"),
            "to": edge.get("to"),
            "hours": edge.get("hours"),
            "count": edge.get("count"),
            "mean_hours": edge.get("mean_hours"),
            "per_day": edge.get("per_day"),
            "prs": edge.get("prs"),
        }
        for edge in payload.get("edges") or ()
    ]


def entity_rows(entity: str, court, data, *, window, ctx: FactContext | None = None,
                threads: list[dict] | None = None) -> list[dict]:
    """Every row of one entity, before ``where``/order/limit (§7.5).

    ``window`` is the row window (``None`` means all time): an entity with a
    creation anchor is filtered on it later, the page-equivalent rows are built
    from the same window the page would use (90 days for handovers).
    """
    ctx = ctx or context(court, data)
    if entity == "pr":
        return _rows_pr(court, data, ctx)
    if entity == "story":
        return _rows_story(court, data, ctx)
    if entity == "ticket":
        return _rows_ticket(court, data, ctx)
    if entity == "thread":
        return _rows_thread(court, data, threads)
    if entity == "worklog":
        return _rows_worklog(court, data)
    if entity == "sprint":
        return _rows_sprint(court, data, window or (
            court.snapshot - timedelta(days=registry.limits()["window_days"]),
            court.snapshot,
        ))
    if entity == "epic":
        return _rows_epic(court, data, ctx)
    if entity == "handover":
        return _rows_handover(court, window or (
            court.snapshot - timedelta(days=90), court.snapshot,
        ))
    raise KeyError(entity)


# --------------------------------------------------------------------------- #
# S4 point (§7.4): the interval row at an instant, and the exact-overlap WIP
# --------------------------------------------------------------------------- #
def _point_value_matches(value, spec: dict) -> bool:
    """The subset of dimension filters a point accepts (eq/in/exists)."""
    if "exists" in spec:
        if isinstance(value, (list, tuple)):
            return bool(value) == bool(spec["exists"])
        return (value is not None) == bool(spec["exists"])
    if "eq" in spec:
        return value == spec["eq"]
    if "in" in spec:
        return value in spec["in"]
    return True


def _point_direction(filters: dict) -> str:
    """The requested direction — ``owes`` unless asked otherwise (prd/102 §1).

    ``owes`` is the shipped meaning of ``filters.person`` on the holder point
    ("X is a holder"), so the default leaves today's documents unchanged.
    """
    spec = filters.get("direction") or {}
    wanted = spec.get("eq") if isinstance(spec, dict) else None
    return wanted if wanted in registry.POINT_DIRECTIONS else "owes"


def _holder_filters_match(interval, row: dict, filters: dict) -> bool:
    direction = _point_direction(filters)
    if direction == "waits":
        # prd/102 §1: a waits row never has the author holding the ball; a
        # service court (ready/ci) has an empty holder set, so it stays.
        if row.get("author") in (row.get("holders") or ()):
            return False
    for dim, spec in filters.items():
        if dim in {"pr", "repo", "ticket"}:
            value = row.get(dim)
            if dim == "ticket":
                if "eq" in spec and spec["eq"] not in (row.get("tickets") or ()):
                    return False
                if "in" in spec and not set(spec["in"]) & set(row.get("tickets") or ()):
                    return False
                if "exists" in spec and bool(row.get("tickets")) != bool(spec["exists"]):
                    return False
                continue
            if not _point_value_matches(value, spec):
                return False
        elif dim == "person":
            if direction == "waits":
                # prd/102 §1: ``waits`` is the author/assignee of an item they
                # are not holding — awaiting reviewers or a service court.
                author = row.get("author")
                if "eq" in spec and spec["eq"] != author:
                    return False
                if "in" in spec and author not in spec["in"]:
                    return False
                if "exists" in spec and bool(author) != bool(spec["exists"]):
                    return False
                if author in (row.get("holders") or ()):
                    return False
                continue
            people = row.get("holders") or []
            if "eq" in spec and spec["eq"] not in people:
                return False
            if "in" in spec and not set(spec["in"]) & set(people):
                return False
            if "exists" in spec and bool(people) != bool(spec["exists"]):
                return False
    return True


def _point_contains(interval, at: datetime, snapshot: datetime) -> bool:
    """Half-open interval containment, so a handover instant counts once.

    Intervals meet end-to-start; at a boundary the *new* interval holds. The
    snapshot instant is inclusive on both ends (the observed tail ends there).
    """
    if at >= snapshot:
        return interval.start <= at <= interval.end
    return interval.start <= at < interval.end


def _holder_pr_matches(pr: dict, filters: dict) -> bool:
    """The PR-level filters, applied before the interval lookup."""
    for dim, spec in filters.items():
        if dim == "pr":
            value = f"{pr['repo']}#{pr['pr_id']}"
        elif dim == "repo":
            value = pr.get("repo")
        elif dim == "ticket":
            value = [str(key) for key in (pr.get("ticket_keys") or ())]
        else:
            continue
        if dim == "ticket":
            if "eq" in spec and spec["eq"] not in value:
                return False
            if "in" in spec and not set(spec["in"]) & set(value):
                return False
            if "exists" in spec and bool(value) != bool(spec["exists"]):
                return False
        elif not _point_value_matches(value, spec):
            return False
    return True


def _point_phase(interval, last_measured=None) -> str:
    """The row's phase at ``at`` — the one shared derivation (prd/102 P3).

    Deliberately a thin delegate: ``ballcourt.phase_of`` is the same function
    the delivery page's ``phase_now`` and the phase run use, so a point and the
    page cannot label the same PR differently.
    """
    return ballcourt.phase_of(interval, last_measured)


def _pr_live_at(pr: dict, at: datetime) -> bool:
    """True when ``at`` is inside the PR's lifespan (open at that instant).

    A merged or declined PR is finished: it has no holder at or after its close
    and must not fall back to its last interval. A PR created after ``at`` did
    not exist yet.
    """
    created = pr.get("created_ts")
    if created is not None and created > at:
        return False
    closed = pr.get("closed_ts")
    if closed is not None and closed <= at:
        return False
    return True


def point_holder(court, data, at: datetime, *, filters: dict,
                 ctx: FactContext | None = None,
                 ) -> tuple[list[dict], int, str | None]:
    """The interval row containing ``at`` for every filtered PR (§7.4).

    Only PRs **in flight at ``at``** are in scope: open at that instant (for
    the snapshot, the live queue). A closed PR has no current holder and its
    last interval is not a gap.

    Inside a gap, an in-flight PR returns the **preceding** interval with
    ``stale_interval: true`` and ``gap_since`` — "who had it last" stays
    answerable. A PR with no interval at or before ``at`` (a point before its
    first stored event) contributes no row; when nothing is left the block is
    empty with a reason, never a fabricated holder.

    Returns ``(rows, skipped, reason)``.
    """
    ctx = ctx or context(court, data)
    # prd/98 A1: the page's own reasons/reviewer counts for the same PRs. The
    # delivery page is the *current* queue, so a point before the snapshot has
    # no stale reasons to quote (``null``, never a fabricated []).
    current = at >= court.snapshot
    delivery = _delivery_rows(court, data, ctx) if current else {}
    direction = _point_direction(filters)
    person_spec = filters.get("person") or {}
    wanted_person = person_spec.get("eq") if isinstance(person_spec, dict) else None
    # prd/102 §1/P7: the person's own open charge is a *current* clock and the
    # delivery row already carries it (``charges``), so a point request does not
    # walk every interval a second time. A past point has no charge to join and
    # says so with nulls rather than reusing today's run for yesterday's
    # instant.
    by_pr: dict[str, list] = {}
    for interval in court.intervals:
        by_pr.setdefault(interval.object_id, []).append(interval)
    for intervals in by_pr.values():
        intervals.sort(key=lambda row: (row.start, row.end))

    rows: list[dict] = []
    skipped = 0
    for state in court.prs:
        pr = state.pr
        if not _pr_live_at(pr, at):
            continue
        if not _holder_pr_matches(pr, filters):
            continue
        intervals = by_pr.get(pr["object_id"]) or []
        if not intervals:
            skipped += 1
            continue
        last_measured = max(
            (interval for interval in intervals if interval.measured),
            key=lambda row: (row.end, row.start), default=None,
        )
        containing = [
            interval for interval in intervals
            if _point_contains(interval, at, court.snapshot)
        ]
        stale = False
        if containing:
            interval = max(containing, key=lambda row: row.start)
            gap_since = None
        else:
            preceding = [
                interval for interval in intervals if interval.end <= at
            ]
            if not preceding:
                skipped += 1
                continue
            interval = max(preceding, key=lambda row: (row.end, row.start))
            stale = True
            gap_since = interval.end
        tickets = [str(key) for key in (interval.tickets or ())]
        canonical = ballcourt.primary_ticket(
            tickets, kind_by_key=ctx.ticket_kinds,
            state_by_key=ctx.ticket_states,
        )
        page = delivery.get(pr["object_id"])
        if page is not None:
            pending = list(page.get("waiting_on") or ())
            approved = sorted(page.get("approved") or ())
            pending_count = int(page.get("reviewers_pending") or 0)
            approved_count = int(page.get("reviewers_approved") or 0)
            total = page.get("reviewers_total")
        else:
            pending = _human_pending(interval)
            approved = sorted(interval.approved)
            pending_count = len(pending)
            approved_count = len(approved)
            total = len(interval.roster)
        index = intervals.index(interval)
        phase_h = ballcourt.phase_run(intervals, index)
        charge = None
        if current and wanted_person:
            charge = next(
                (entry for entry in (page or {}).get("charges") or ()
                 if entry.get("person") == wanted_person),
                None,
            )
        charge_fields = {
            "turn_h": (charge or {}).get("turn_h"),
            "asked_since": (charge or {}).get("asked_since"),
            "charged": (charge or {}).get("charged"),
        }
        row = {
            "pr": f"{pr['repo']}#{pr['pr_id']}",
            "tickets": tickets,
            "author": pr.get("actor"),
            "holders": list(interval.person_holders),
            "pending": pending,
            "approved": approved,
            "phase": _point_phase(interval, last_measured),
            "ball": interval.ball,
            "waiting_since": _iso(interval.start),
            "age_hours": _hours(
                court, None, interval.start,
                at if at <= interval.end else interval.end,
            ),
            "stale_interval": stale,
            "has_reviewer": pending_count > 0,
            "reviewers_total": total,
            "reviewers_pending": pending_count,
            "reviewers_approved": approved_count,
            "stale_reasons": (
                list(page.get("stale_reasons") or ()) if page is not None
                else ([] if current else None)
            ),
            # prd/102 §1: the direction this row answers, and — when the caller
            # named the person — that person's own open charge. The fields are
            # null when no person is named (a row has several holders and no
            # one clock) and on a waits row (the author has no charge).
            "direction": direction,
            **charge_fields,
            "phase_h": phase_h,
            "open_h": _hours(court, None, pr.get("created_ts"), at),
        }
        row.update(_ticket_state_fields(ctx, tickets, canonical))
        if stale:
            row["gap_since"] = _iso(gap_since)
        if _holder_filters_match(interval, row, filters):
            rows.append(row)
    rows.sort(key=lambda item: item["pr"])
    reason = None
    if not rows:
        if skipped:
            reason = (
                f"no interval at or before {iso(at)} for the filtered PRs "
                "(the point is before their first stored event)"
            )
        else:
            reason = "no PR in flight at this instant matched the point filters"
    return rows, skipped, reason


def point_wip(court, data, at: datetime, *, filters: dict,
              ) -> tuple[list[dict], str | None]:
    """Per-person holder counts at ``at`` by **exact interval overlap** (§7.4).

    This is not the page's ``mean_wip`` (a bucketed daily average): a person's
    count is the number of intervals whose span contains the instant. Bots and
    the synthetic queue labels are never a person (§11.6); a sentinel keeps its
    ``person_kind``.
    """
    counts: dict[str, int] = {}
    for interval in court.intervals:
        if interval.abandoned:
            continue
        if not _point_contains(interval, at, court.snapshot):
            continue
        for person in interval.holders:
            if person in SYNTHETIC or person in court.bots:
                continue
            counts[person] = counts.get(person, 0) + 1
    rows = [
        {
            "person": person,
            "person_kind": _person_kind(court, person),
            "wip": count,
        }
        for person, count in counts.items()
    ]
    for dim, spec in filters.items():
        rows = [
            row for row in rows
            if _point_value_matches(row.get(dim), spec)
        ]
    rows.sort(key=lambda item: (-item["wip"], item["person"]))
    reason = None if rows or not counts else "no person held an item at this instant"
    if not rows and counts:
        reason = None  # a filter selected nobody; an empty slice is a real zero
    return rows, reason


# --------------------------------------------------------------------------- #
# describe.annotations — ids, kinds and windows (never the note text)
# --------------------------------------------------------------------------- #
def annotation_rows(entries: list[dict]) -> list[dict]:
    """One discoverable row per annotation; the free-text note never travels."""
    return [
        {
            "id": entry.get("id"),
            "kind": entry.get("kind"),
            "label": entry.get("label"),
            "window": {"start": entry.get("date"), "end": entry.get("date")},
            "policy": bool(entry.get("policy")),
        }
        for entry in entries
    ]


def describe_annotations(entries: list[dict]) -> dict:
    """``describe.annotations`` / ``describe.values annotation`` (§6.1).

    The store's annotations are dated policy changes; the window is the one
    dated instant the team recorded. A store with none says so explicitly —
    zero annotations is a fact, not an empty page pretending to be a list.
    """
    rows = annotation_rows(entries)
    kept: list = []
    payload = {"section": "annotations", "annotations": kept}
    for row in rows[:50]:
        kept.append(row)
        if _value_bytes(payload) > 3600:
            kept.pop()
            break
    out = {
        "section": "annotations",
        "annotations": kept,
        "total": len(rows),
        "truncated": len(kept) < len(rows),
    }
    if not rows:
        out["reason"] = "this store has no annotations"
    if len(kept) < len(rows):
        out["hint"] = "ask by id; the list names the total, never a silent short one"
    return out


# --------------------------------------------------------------------------- #
# describe.what=values — the high-value ids, capped at 4 KB (§6.1)
# --------------------------------------------------------------------------- #
def _value_bytes(payload: dict) -> int:
    return len(json.dumps(payload, separators=(",", ":"), default=str).encode())


def _sprint_band_end(sprint: dict, snapshot: datetime) -> datetime | None:
    """The page's band end for one sprint (prd/68 F-02).

    A sprint with a stored end keeps it. An **active** (or state-less open)
    sprint's band stops at the snapshot, exactly like ``trend.sprint_bounds``
    and ``/api/sprint``'s ``band_end`` — its stored end is null, not "no end".
    A future sprint's band is its plan (start → planned end), never start →
    snapshot; a dateless sprint has no band at all.
    """
    start = _parse(sprint.get("start"))
    end = _parse(sprint.get("end"))
    if end is not None:
        return end
    if start is None:
        return None
    state = sprint.get("state")
    if state == "future" or start > snapshot:
        planned = _parse(sprint.get("planned_end"))
        return planned if planned is not None and planned > start else None
    return snapshot


def describe_values(name: str, court, data, *, offset: int = 0) -> dict:
    """The ids a model may filter on: people and sprints (sprint with bands).

    A list that fits the 3.6 KB page is returned **whole** — capping a 1 KB
    list at 50 hid half the people a model could ask about. A larger list is
    paginated from ``offset`` with ``total``/``has_more``/``next_offset``; the
    sprints are ordered **active first, then newest start**, so "this sprint"
    is discoverable rather than being the 106th of the oldest-first 40. A
    sprint's ``end`` is its **band** end: the stored close, or the snapshot for
    an active/open sprint (the page's ``band_end``), never a null that makes
    "this sprint" look unbounded.
    """
    if name not in registry.VALUE_SETS:
        raise KeyError(name)
    if name == "annotation":
        raise KeyError(name)
    order = "name ascending"
    if name == "person":
        people: set[str] = set()
        for state in court.prs:
            if state.pr.get("actor"):
                people.add(state.pr["actor"])
        for interval in court.intervals:
            people.update(interval.holders)
            if interval.author:
                people.add(interval.author)
        for story in (data.stories if data is not None else ()):
            if story.actor:
                people.add(story.actor)
        values = sorted(
            person for person in people
            if person not in court.bots
            and person not in court.sentinels
            and person not in SYNTHETIC
        )
    else:
        order = "active first, then newest start"
        sprints = sorted(
            (data.sprints if data is not None else {}).items(),
            key=lambda item: (
                item[1].get("id") is None,
                item[1].get("id") or 0,
            ),
            reverse=True,
        )
        sprints.sort(
            key=lambda item: item[1].get("start") or datetime.min,
            reverse=True,
        )
        sprints.sort(key=lambda item: item[1].get("state") != "active")
        values = [
            {
                "id": sprint.get("id"),
                "label": jira_analysis.sprint_label(sprint),
                "state": sprint.get("state"),
                "start": _iso(sprint.get("start")),
                # the resolved band, not the stored column: an open sprint's
                # page number is snapshot-bounded (its stored end is null)
                "end": _iso(_sprint_band_end(sprint, court.snapshot)),
            }
            for _object_id, sprint in sprints
        ]
    total = len(values)
    start = min(max(offset, 0), total)
    kept: list = []
    payload = {"section": "values", "name": name, "values": kept}
    for value in values[start:]:
        kept.append(value)
        if _value_bytes(payload) > 3400:
            kept.pop()
            break
    if not kept and start < total:
        # an entry larger than the page still travels alone (never a silent
        # empty page with a total that says otherwise)
        kept.append(values[start])
    has_more = start + len(kept) < total
    out = {
        "section": "values",
        "name": name,
        "values": kept,
        "total": total,
        "offset": start,
        "has_more": has_more,
        "truncated": has_more,
        "order": order,
        "hint": (
            "pass the ids in filters; page the rest with offset (newest/active "
            "first for sprints), never a silently short list"
        ) if has_more else None,
    }
    if has_more:
        out["next_offset"] = start + len(kept)
    return out


# --------------------------------------------------------------------------- #
# dispatch
# --------------------------------------------------------------------------- #
#: The metrics whose samples the extension can build (`query_samples`). The
#: document layer asks for all of them in one batch, so a multi-metric document
#: pays one substrate; anything not here stays Python.
RUST_SAMPLES = (
    "wip", "in_flight_age", "review_wait", "author_wait", "cycle",
    "segment_hours", "throughput",
)

#: The metrics the extension has **no** sample source for: the story-sample
#: surface (`story_count`) and the review-round surface (`rounds`,
#: `first_review`) whose pinned pairs, histograms, cohorts and absence
#: dimensions the extension does not serve yet. They are Python-only by
#: design, and they are **not cross-engine**: nothing compares them with a
#: Rust twin, so they must not be presented as an engine answer. The catalog's
#: ``computes`` names the function that answers each one.
#:
#: They are not a silent fallback: when a request *does* have an engine source
#: (a live :func:`server.rust_compute.query_session`) and that source refuses,
#: :class:`SampleRefused` aborts the request instead of running an emitter
#: below. A test pins this tuple to the registry, so a ported metric cannot
#: stay listed here by accident.
PYTHON_ONLY = ("rounds", "first_review", "story_count")

#: The server installs a callable ``(metrics, window) -> {metric: block} | None``
#: when the extension is available; ``None`` keeps every emitter Python. Inside
#: an engine session (:data:`IN_SESSION`) a ``None`` return is a refusal, not a
#: reason to run an emitter: only a caller outside a session may fall back.
SAMPLE_SOURCE = None

#: Set by ``server.rust_compute.query_session``: inside it the extension is the
#: **only** sample source. A hook that answers ``None`` is a refusal there, not
#: a reason to run an emitter — otherwise a request could silently compute a
#: sample in Python, which is the second engine. (A metric in
#: :data:`PYTHON_ONLY` has no engine source at all and stays Python; it is
#: declared, not silently fallen back to.)
IN_SESSION: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "query_facts_engine_session", default=False,
)


class SampleRefused(RuntimeError):
    """A query request needs samples the analysis engine did not answer.

    The engine is the only source for the ported metrics, so a refusal is not
    a reason to run the Python emitter: ``server.app`` maps this to the same
    stated 503 ``EngineUnavailable`` body the analysis routes send, naming the
    metric. ``None`` from the source (no query session — a unit caller) is not
    this case: those callers are choosing the Python emitters.
    """

    def __init__(self, metric: str, detail: str) -> None:
        super().__init__(detail)
        self.metric = metric
        self.detail = detail


def _epoch(micros):
    """Epoch micros as a naive-UTC datetime (the store's convention)."""
    return _EPOCH + timedelta(microseconds=int(micros))


def _rust_result(metric: str, window, kind: str):
    """The metric's samples from the extension, or ``None`` for the Python path.

    ``None`` means this caller is not a request the engine owns (no engine
    session): a unit caller. A metric from :data:`PYTHON_ONLY` — one the
    extension has no source for — stays Python inside a session too, and is
    named as such rather than presented as an engine answer. Every other
    metric is the engine's inside a session: a refusal, a ``None`` batch, or a
    batch that does not carry the metric raises :class:`SampleRefused`, and the
    emitter below never runs.
    """
    if not IN_SESSION.get():
        return None
    if metric not in RUST_SAMPLES:
        return None
    source = SAMPLE_SOURCE
    if source is None:
        raise SampleRefused(
            metric,
            "the analysis engine is not installed, so its samples are the only "
            "source and there are none",
        )
    batch = source(RUST_SAMPLES, window)
    if batch is None:
        raise SampleRefused(
            metric,
            "the analysis engine answered no sample batch for this window",
        )
    block = batch.get(metric)
    if block is None:
        raise SampleRefused(
            metric,
            f"the analysis engine did not return {metric}'s samples for this "
            "window",
        )
    # The extension sends parallel columns: 141k sample dicts cost more to
    # cross the seam than the emitter they replace. A metric can mix shapes
    # (`throughput` has PR rows and story rows), so each row names one.
    shapes = block.get("dim_shapes") or ()
    shape_of = block.get("dim_shape") or ()
    fixed = {
        "available", "reason", "dim_shapes", "dim_shape", "sample_id", "value",
        "start", "end", "sample_time", "cohort",
    }
    columns = {key: value for key, value in block.items() if key not in fixed}
    ids = block.get("sample_id") or ()
    values = block.get("value") or ()
    starts = block.get("start") or ()
    ends = block.get("end") or ()
    times = block.get("sample_time") or ()
    cohorts = block.get("cohort") or ()
    samples: list[Sample] = []
    append = samples.append
    # The daily gauge repeats the same instants across people; a per-block memo
    # keeps the conversion to the distinct stamps (a few thousand, not 400k).
    stamps: dict[int, datetime] = {}

    def stamp(micros):
        if micros is None:
            return None
        cached = stamps.get(micros)
        if cached is None:
            cached = stamps[micros] = _epoch(micros)
        return cached

    for index, sample_id in enumerate(ids):
        keys = shapes[shape_of[index] if shape_of else 0]
        dims = {key: columns[key][index] for key in keys}
        append(Sample(
            sample_id, values[index], stamp(starts[index]), stamp(ends[index]),
            stamp(times[index]), cohorts[index], dims,
        ))
    return EmitResult(
        metric, registry.METRICS[metric]["sample"],
        _select(samples, window, kind),
        available=bool(block.get("available", True)),
        reason=block.get("reason"),
    )


EMITTERS = {
    "review_wait": emit_review_wait,
    "author_wait": emit_author_wait,
    "wip": emit_wip,
    "in_flight_age": emit_in_flight_age,
    "cycle": emit_cycle,
    "segment_hours": emit_segment_hours,
    "throughput": emit_throughput,
    "first_review": emit_first_review,
    "rounds": emit_rounds,
    "story_count": emit_story_count,
}


def emit(metric: str, court, data, window, window_kind: str | None = None,
         *, clip: bool = False) -> EmitResult:
    """Emit one metric's samples for ``window`` and one declared window kind.

    ``clip`` prices only the intersection with the window on an ``overlapped``
    metric (``clip: true`` is refused for every other kind by the validator);
    the default keeps whole episodes, page-equal.

    A live query session means the extension owns the samples: a refusal raises
    :class:`SampleRefused` and the emitter below never runs. A :data:`PYTHON_ONLY`
    metric has no engine source and is answered here — declared, not a silent
    fallback. Without a session — a unit caller — the emitter is the answer,
    which is what keeps the emitters themselves testable.
    """
    if metric not in EMITTERS:
        raise KeyError(metric)
    record = registry.METRICS[metric]
    kind = window_kind or record["default_window_kind"]
    if kind not in record["window_kinds"]:
        raise ValueError(f"{metric} does not declare window kind {kind!r}")
    result = _rust_result(metric, window, kind)
    if result is None:
        result = EMITTERS[metric](court, data, window, kind)
    if clip:
        if kind != "overlapped":  # pragma: no cover - validation rejects first
            raise ValueError(f"{metric} cannot be clipped on window kind {kind!r}")
        clip_samples(result.samples, window, court)
    return result


def _parse(value) -> datetime | None:
    if value is None or isinstance(value, datetime):
        return value
    from ingest.timeutil import to_naive_utc
    return to_naive_utc(value)
