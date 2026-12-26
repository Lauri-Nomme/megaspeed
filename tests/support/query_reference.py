"""The retired query emitters, kept as the Python side of the parity test.

Moved out of ``analysis/query_facts.py`` at v0.62.0 (``1a27850b``, the
``pyo3-querytwin`` port) when the extension took over the last three query
metrics — ``first_review``, ``rounds`` and ``story_count``. They are the
independent Python side of ``tests/test_rust_query_samples.py`` and the
hand-recompute oracle of ``tests/test_query_facts.py``; the serving path never
imports this module, and no route can answer from it.

The bodies are the pre-port emitters unchanged: same sample ids, window stamps,
cohorts, dims, values and rounding (``round(..., 2)``), so a divergence between
the extension and this file is a real one, not a reformulation.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from analysis import ballcourt
from analysis import jira as jira_analysis
from analysis import query_facts as facts
from analysis import query_registry as registry
from analysis.vocabulary import LIVE_TICKET_STATE

__all__ = ["EMITTERS", "batch", "column_block", "emit", "source"]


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
    "first_review": emit_first_review,
    "rounds": emit_rounds,
    "story_count": emit_story_count,
}


def emit(metric: str, court, data, window, window_kind: str | None = None):
    """One retired metric's samples, exactly as ``query_facts.emit`` built them."""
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
