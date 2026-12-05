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
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from ingest.timeutil import iso
from analysis import aging as aging_view
from analysis import ballcourt
from analysis import jira as jira_analysis
from analysis import query_registry as registry
from analysis import rules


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
    seen_open: set[tuple[str, str]] = set()
    for state in court.prs:
        pr = state.pr
        if pr.get("closed_ts") is not None or not state.intervals:
            continue
        intervals = sorted(state.intervals, key=lambda i: i.start)
        tail = intervals[-1]
        if kind == "review":
            people = [p for p in tail.person_holders if p != state.pr["actor"]]
        else:
            people = [tail.author] if tail.author_open else []
            if tail.author in court.bots:
                people = []
        for person in people:
            if (person, pr["object_id"]) in seen_open:
                continue
            run = []
            for interval in reversed(intervals):
                if kind == "review":
                    holds = person in interval.person_holders and person != interval.author
                else:
                    holds = interval.author_open and interval.author == person
                if not holds:
                    break
                run.append(interval)
            if not run:
                continue
            run_start = min(interval.start for interval in run)
            hours = sum(interval.hours_for(person) for interval in run)
            dims = _pr_dims(
                court, pr, maps, person=person,
                role="reviewer" if kind == "review" else "author",
            )
            dims["required"] = True
            seen_open.add((person, pr["object_id"]))
            samples.append(Sample(
                sample_id=f"{person}|{pr['object_id']}|open",
                value=float(hours),
                start=run_start,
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
            if person in ballcourt.SYNTHETIC or person in court.bots:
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
        end = closed if closed is not None else court.snapshot
        hours = round(court.business_hours(None, created, end), 2)
        samples.append(Sample(
            sample_id=pr["object_id"],
            value=hours,
            start=created,
            end=end,
            sample_time=end,
            cohort="completed" if closed is not None else "open",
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
        if first is None:
            continue
        created = pr.get("created_ts")
        if created is None:
            continue
        hours = round(
            court.business_hours(first["actor"], created, first["_ts"]), 2,
        )
        samples.append(Sample(
            sample_id=pr["object_id"],
            value=hours,
            start=created,
            end=first["_ts"],
            sample_time=first["_ts"],
            cohort="completed" if pr.get("closed_ts") is not None else "open",
            dims=_pr_dims(court, pr, maps, person=first["actor"], role="reviewer"),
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
# story_count — jira.cohort
# --------------------------------------------------------------------------- #
def emit_story_count(court, data, window, window_kind="created") -> EmitResult:
    if data is None or not data.stories:
        return EmitResult("story_count", "story", available=False,
                          reason="no STORY objects in this store (Jira layer absent)")
    samples: list[Sample] = []
    for story in jira_analysis.cohort(data, window):
        done = jira_analysis.story_done_at(story)
        open_story = story.state == ballcourt.LIVE_TICKET_STATE and done is None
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
# dispatch
# --------------------------------------------------------------------------- #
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


def emit(metric: str, court, data, window, window_kind: str | None = None) -> EmitResult:
    """Emit one metric's samples for ``window`` and one declared window kind."""
    if metric not in EMITTERS:
        raise KeyError(metric)
    record = registry.METRICS[metric]
    kind = window_kind or record["default_window_kind"]
    if kind not in record["window_kinds"]:
        raise ValueError(f"{metric} does not declare window kind {kind!r}")
    return EMITTERS[metric](court, data, window, kind)


def _parse(value) -> datetime | None:
    if value is None or isinstance(value, datetime):
        return value
    from ingest.timeutil import to_naive_utc
    return to_naive_utc(value)
