"""The retired query emitters, kept as the Python side of the parity test.

All ten metric emitters live here now. Seven moved out of
``analysis/query_facts.py`` with the ``pyo3-residuals`` closure; three
(``first_review``, ``rounds``, ``story_count``) moved earlier with the
``pyo3-querytwin`` port. They are the independent Python side of
``tests/test_rust_query_samples.py`` and the hand-recompute oracle of
``tests/test_query_facts.py``; the serving path never imports this module, and
no route can answer from it. ``analysis.query_facts.emit`` raises outside an
engine session for every metric, so there is no shipped second implementation.

The bodies are the pre-port emitters unchanged: same sample ids, window stamps,
cohorts, dims, values and rounding (``round(..., 2)``), so a divergence between
the extension and this file is a real one, not a reformulation.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from ingest.timeutil import iso
from analysis import aging as aging_view
from analysis import ballcourt
from analysis import jira as jira_analysis
from analysis import query_facts as facts
from analysis import query_registry as registry
from analysis import rules
from analysis.vocabulary import LIVE_TICKET_STATE, SYNTHETIC

__all__ = ["EMITTERS", "batch", "column_block", "emit", "source"]


# --------------------------------------------------------------------------- #
# review_wait / author_wait — episodes from rules._episodes
# --------------------------------------------------------------------------- #
def _episode_result(court, data, window, window_kind, *, kind: str) -> facts.EmitResult:
    metric = "review_wait" if kind == "review" else "author_wait"
    if not court.prs:
        return facts.EmitResult(metric, "episode", available=False,
                          reason="no PR objects in this store")
    if not court.intervals:
        return facts.EmitResult(metric, "episode", available=False,
                          reason="no interval timeline in this store")
    maps = facts._ticket_maps(court, data)
    by_id = {state.pr["object_id"]: state.pr for state in court.prs}
    unrequired = ballcourt.pending_at_close(court) if kind == "review" else {}
    samples: list[facts.Sample] = []
    for episode in rules._episodes(court, window, kind):
        pr = by_id.get(episode["object_id"])
        if pr is None:
            continue
        required = (
            True if kind != "review"
            else episode["person"] not in unrequired.get(episode["object_id"], ())
        )
        dims = facts._pr_dims(
            court, pr, maps, person=episode["person"],
            role="reviewer" if kind == "review" else "author",
        )
        dims["required"] = bool(required)
        samples.append(facts.Sample(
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
            dims = facts._pr_dims(
                court, pr, maps, person=person,
                role="reviewer" if kind == "review" else "author",
            )
            dims["required"] = True
            samples.append(facts.Sample(
                sample_id=f"{person}|{pr['object_id']}|open",
                value=float(charge.hours),
                start=charge.asked_since,
                end=court.snapshot,
                sample_time=court.snapshot,
                cohort="open",
                dims=dims,
            ))
    return facts.EmitResult(metric, "episode", facts._select(samples, window, window_kind))


def emit_review_wait(court, data, window, window_kind="overlapped") -> facts.EmitResult:
    return _episode_result(court, data, window, window_kind, kind="review")


def emit_author_wait(court, data, window, window_kind="overlapped") -> facts.EmitResult:
    return _episode_result(court, data, window, window_kind, kind="author")


# --------------------------------------------------------------------------- #
# wip — the daily gauge
# --------------------------------------------------------------------------- #
def emit_wip(court, data, window, window_kind="sampled") -> facts.EmitResult:
    """One sample per person per day (the queue series' own buckets).

    ``ballcourt.queue_series`` samples WIP at bucket midpoints. We call it with
    a 24-hour bucket so its per-person ``wip`` array *is* the daily gauge, and
    its mean equals this metric's mean by construction. The extra bucket the
    queue series appends after the window end is retained: with no interval
    covering it, it is a real zero, not an invented sample.
    """
    if not court.prs or not court.intervals:
        return facts.EmitResult("wip", "gauge_day", available=False,
                          reason="no PR interval timeline in this store")
    series = ballcourt.queue_series(court, level="person", window=window,
                                    bucket_hours=24.0)
    start = window[0]
    samples: list[facts.Sample] = []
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
            samples.append(facts.Sample(
                sample_id=f"{person}|{iso(moment)}",
                value=float(value),
                start=moment,
                end=moment,
                sample_time=moment,
                cohort="gauge_day",
                dims={"person": person, "person_kind": facts._person_kind(court, person)},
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
        samples.append(facts.Sample(
            sample_id=f"{person}|snapshot",
            value=float(value),
            start=court.snapshot,
            end=court.snapshot,
            sample_time=court.snapshot,
            cohort="snapshot",
            dims={"person": person, "person_kind": facts._person_kind(court, person)},
        ))
    return facts.EmitResult("wip", "gauge_day", facts._select(samples, window, window_kind))


# --------------------------------------------------------------------------- #
# in_flight_age — aging.in_flight, one row per open PR
# --------------------------------------------------------------------------- #
def emit_in_flight_age(court, data, window, window_kind="sampled") -> facts.EmitResult:
    if not court.prs:
        return facts.EmitResult("in_flight_age", "snapshot", available=False,
                          reason="no PR objects in this store")
    rows = aging_view.in_flight(court, data, kind="pr", stage="review")
    samples: list[facts.Sample] = []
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
            "person_kind": facts._person_kind(court, person),
            "role": role,
            "repo": row.get("repo"),
            "pr": f"{row.get('repo')}#{pr['pr_id']}" if row.get("repo") else None,
            "ticket": row.get("ticket"),
            "tickets": [row["ticket"]] if row.get("ticket") else [],
            "object_id": row.get("object_id"),
        }
        samples.append(facts.Sample(
            sample_id=str(row.get("object_id")),
            value=float(row["age_hours"]),
            start=facts._parse(row.get("entered")),
            end=court.snapshot,
            sample_time=court.snapshot,
            cohort="all",
            dims=dims,
        ))
    return facts.EmitResult("in_flight_age", "snapshot",
                      facts._select(samples, window, window_kind))


# --------------------------------------------------------------------------- #
# cycle — rules.cycle_time's PR cohort
# --------------------------------------------------------------------------- #
def emit_cycle(court, data, window, window_kind="created") -> facts.EmitResult:
    if not court.prs:
        return facts.EmitResult("cycle", "pr", available=False,
                          reason="no PR objects in this store")
    maps = facts._ticket_maps(court, data)
    samples: list[facts.Sample] = []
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
        samples.append(facts.Sample(
            sample_id=pr["object_id"],
            value=hours,
            start=created,
            end=end,
            sample_time=end,
            cohort="completed" if merged else "open",
            dims=facts._pr_dims(court, pr, maps, person=pr.get("actor")),
        ))
    return facts.EmitResult("cycle", "pr", facts._select(samples, window, window_kind))


# --------------------------------------------------------------------------- #
# segment_hours — jira.segment_hours, one sample per story segment
# --------------------------------------------------------------------------- #
def emit_segment_hours(court, data, window, window_kind="created") -> facts.EmitResult:
    if data is None or not data.stories:
        return facts.EmitResult("segment_hours", "story_segment", available=False,
                          reason="no STORY objects in this store (Jira layer absent)")
    verification = jira_analysis.uses_verification(data)
    samples: list[facts.Sample] = []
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
            person = facts._person_or_none(court, story.actor)
            samples.append(facts.Sample(
                sample_id=f"{story.key}|{key}",
                value=float(hours),
                start=t1,
                end=t2,
                sample_time=t2,
                cohort="completed" if done is not None else "open",
                dims={
                    "person": person,
                    "person_kind": facts._person_kind(court, story.actor),
                    "ticket": story.key,
                    "segment": key,
                    "state": story.state or ("completed" if done else "open"),
                    "epic": story.epic_key,
                },
            ))
    return facts.EmitResult("segment_hours", "story_segment",
                      facts._select(samples, window, window_kind))


# --------------------------------------------------------------------------- #
# throughput — merged PRs and done stories closed_in the window
# --------------------------------------------------------------------------- #
def emit_throughput(court, data, window, window_kind="closed_in") -> facts.EmitResult:
    maps = facts._ticket_maps(court, data)
    samples: list[facts.Sample] = []
    for state in court.prs:
        pr = state.pr
        closed = pr.get("closed_ts")
        if pr.get("state") != "merged" or closed is None:
            continue
        dims = facts._pr_dims(court, pr, maps, person=pr.get("actor"), kind="pr")
        samples.append(facts.Sample(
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
            person = facts._person_or_none(court, story.actor)
            samples.append(facts.Sample(
                sample_id=f"story:{story.key}",
                value=1.0,
                start=story.start,
                end=done,
                sample_time=done,
                cohort="completed",
                dims={
                    "person": person,
                    "person_kind": facts._person_kind(court, story.actor),
                    "repo": None,
                    "pr": None,
                    "ticket": story.key,
                    "state": "done",
                    "kind": "story",
                    "epic": story.epic_key,
                },
            ))
    if not court.prs and not (data and data.stories):
        return facts.EmitResult("throughput", "pr/story", available=False,
                          reason="no PR or STORY objects in this store")
    return facts.EmitResult("throughput", "pr/story",
                      facts._select(samples, window, window_kind))




def emit_first_review(court, data, window, window_kind="created") -> facts.EmitResult:
    if not court.prs:
        return facts.EmitResult("first_review", "pr", available=False,
                                reason="no PR objects in this store")
    maps = facts._ticket_maps(court, data)
    samples: list[facts.Sample] = []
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
            dims = facts._pr_dims(court, pr, maps, person=first["actor"],
                                  role="reviewer")
        else:
            # no human review yet: right-censored at close (or the snapshot)
            end = pr.get("closed_ts") or court.snapshot
            hours = round(court.business_hours(None, created, end), 2)
            cohort = "open"
            dims = facts._pr_dims(court, pr, maps, person=pr.get("actor"))
        samples.append(facts.Sample(
            sample_id=pr["object_id"],
            value=hours,
            start=created,
            end=end,
            sample_time=end,
            cohort=cohort,
            dims=dims,
        ))
    return facts.EmitResult(
        "first_review", "pr", facts._select(samples, window, window_kind))


def emit_rounds(court, data, window, window_kind="created") -> facts.EmitResult:
    if not court.prs:
        return facts.EmitResult("rounds", "pr", available=False,
                                reason="no PR objects in this store")
    maps = facts._ticket_maps(court, data)
    samples: list[facts.Sample] = []
    for state in court.prs:
        pr = state.pr
        if pr.get("closed_ts") is None:
            # the metric declares only a completed cohort; an open PR has no
            # completed round count to report
            continue
        pushes, unapprovals = ballcourt.review_round_events(state)
        samples.append(facts.Sample(
            sample_id=pr["object_id"],
            value=float(len(pushes) + len(unapprovals)),
            start=pr.get("created_ts"),
            end=pr.get("closed_ts"),
            sample_time=pr.get("closed_ts"),
            cohort="completed",
            dims=facts._pr_dims(court, pr, maps, person=pr.get("actor")),
        ))
    return facts.EmitResult(
        "rounds", "pr", facts._select(samples, window, window_kind))


def emit_story_count(court, data, window, window_kind="created") -> facts.EmitResult:
    if data is None or not data.stories:
        return facts.EmitResult(
            "story_count", "story", available=False,
            reason="no STORY objects in this store (Jira layer absent)")
    samples: list[facts.Sample] = []
    for story in jira_analysis.cohort(data, window):
        done = jira_analysis.story_done_at(story)
        open_story = story.state == LIVE_TICKET_STATE and done is None
        person = facts._person_or_none(court, story.actor)
        samples.append(facts.Sample(
            sample_id=story.key,
            value=1.0,
            start=story.start,
            end=done,
            sample_time=story.start,
            cohort="open" if open_story else "completed",
            dims={
                "person": person,
                "person_kind": facts._person_kind(court, story.actor),
                "ticket": story.key,
                "state": story.state or ("open" if open_story else "completed"),
                "epic": story.epic_key,
            },
        ))
    return facts.EmitResult(
        "story_count", "story", facts._select(samples, window, window_kind))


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


def emit(metric: str, court, data, window, window_kind: str | None = None):
    """One retired metric's samples, the pre-port Python implementation."""
    record = registry.METRICS[metric]
    kind = window_kind or record["default_window_kind"]
    if kind not in record["window_kinds"]:
        raise ValueError(f"{metric} does not declare window kind {kind!r}")
    return EMITTERS[metric](court, data, window, kind)


_EPOCH = datetime(1970, 1, 1)
_MICRO = timedelta(microseconds=1)


def _micros(value: datetime | None) -> int | None:
    return None if value is None else (value - _EPOCH) // _MICRO


def column_block(result) -> dict:
    """One ``EmitResult`` as the extension's parallel-column block.

    The same shape ``server.rust_compute.query_samples`` travels in, so a
    document can be executed against this reference's samples by installing
    :func:`source` as ``analysis.query_facts.SAMPLE_SOURCE``: one document
    layer, two independent sample engines.
    """
    shapes: list[list[str]] = []
    shape_of: list[int] = []
    for sample in result.samples:
        keys = list(sample.dims)
        if keys not in shapes:
            shapes.append(keys)
        shape_of.append(shapes.index(keys))
    union: list[str] = []
    for keys in shapes:
        for key in keys:
            if key not in union:
                union.append(key)
    block = {
        "available": result.available,
        "reason": result.reason,
        "dim_shapes": shapes,
        "dim_shape": shape_of,
        "sample_id": [sample.sample_id for sample in result.samples],
        "value": [sample.value for sample in result.samples],
        "start": [_micros(sample.start) for sample in result.samples],
        "end": [_micros(sample.end) for sample in result.samples],
        "sample_time": [_micros(sample.sample_time) for sample in result.samples],
        "cohort": [sample.cohort for sample in result.samples],
    }
    for key in union:
        block[key] = [
            sample.dims.get(key) if key in sample.dims else None
            for sample in result.samples
        ]
    return block


def batch(court, data, metrics, window) -> dict:
    """``{metric: column block}`` for the retired metrics, on ``window``."""
    return {
        metric: column_block(emit(metric, court, data, window))
        for metric in metrics if metric in EMITTERS
    }


def source(court, data):
    """A ``query_facts.SAMPLE_SOURCE`` that answers from this reference."""
    def call(metrics, window):
        return batch(court, data, metrics, window)
    return call
