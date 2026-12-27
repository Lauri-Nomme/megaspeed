"""Test-only reference for the Jira first-pass yield payload (prd/62, prd/68).

Moved out of the shipped `analysis/jira.py` as the extension owns the yield
block; tests that pin the historical definition import it here.
"""

from __future__ import annotations

from datetime import datetime

from analysis import ballcourt
from analysis.jira import (
    EMPTY,
    JiraData,
    MIN_DELIVERIES,
    YIELD_SIGNALS,
    YIELD_STEPS,
    _is_completed,
    _merged_prs,
    _note,
    Story,
    _status_pairs,
    _story_step_clean,
)
from analysis.vocabulary import ZERO_LOOPBACK_NOTE
from analysis import jira as _jira

def _step_available(step: str, cohort: list[Story]) -> bool:
    """Does the store carry the transitions that could falsify this step?

    A step whose falsifying transitions do not exist in the store reports
    ``unfalsifiable`` and ``rate: null`` rather than a perfect score (prd/62).
    """
    if not cohort:
        return False
    if step == "refine":
        # a refinement is observable when the store emits a ready stage or a
        # point-change event: without either, neither signal can be falsified
        return any(
            any(to == "ready" for _, to in _status_pairs(story))
            or bool(story.of("pointed"))
            for story in cohort
        )
    if step == "develop":
        # no story ever reached in_review: the workflow has no review stage in
        # the store, so "review → in progress" cannot be observed
        return any(
            ("in_review", "in_progress") in _status_pairs(story)
            or any(to == "in_review" for _, to in _status_pairs(story))
            for story in cohort
        )
    if step == "review":
        return any(_merged_prs(story) for story in cohort)
    if step == "verify":
        # a done transition is always observable on a completed cohort; the QA
        # half is only falsifiable when the workflow has the stage
        return any(
            ("done", "ready") in _status_pairs(story)
            or any(to == "done" for _, to in _status_pairs(story))
            for story in cohort
        )
    return False


def first_pass_yield(
    court: ballcourt.BallCourt,
    data: JiraData | None,
    window: tuple[datetime, datetime] | None = None,
    implied: dict | None = None,
) -> dict:
    """%C&A per step and VSM's **rolled %C&A** over completed stories (prd/62).

    The cohort is the deliveries created inside the window (a completed story,
    ``created → done``). Each step's %C&A is the share of that cohort which left
    the step without a loop-back *into* it — the transitions in
    :data:`YIELD_SIGNALS`. The rolled figure is the product of the four step
    rates, and the **joint clean count** (stories clean at every step) is
    reported next to it because a story can loop at more than one step, so the
    product and the joint count can differ slightly.

    ``review`` has its own denominator: only stories with a merged PR can pass
    review; a Jira-only story is excluded and the payload says how many. Below
    :data:`MIN_DELIVERIES` the counts are reported without a percentage, and a
    step whose falsifying transitions are not in the store is ``unfalsifiable``
    (``rate: null``) rather than a perfect score.

    ``implied`` is the per-step yield the policy lab's fitted model implies (the
    server supplies it). It is a *threshold for a warning dot*, never a
    measurement: a step below it is marked, never recoloured.
    """
    data = data or EMPTY
    start, end = window or (None, None)
    cohort = [
        story for story in data.stories
        if _is_completed(story)
        and (start is None or (story.start is not None and start <= story.start <= end))
    ]
    n = len(cohort)
    no_pr = sum(1 for story in cohort if not _merged_prs(story))
    clean = {story.key: _story_step_clean(story) for story in cohort}
    steps: list[dict] = []
    rates: dict[str, float | None] = {}
    for step, label, step_window in YIELD_STEPS:
        available = _step_available(step, cohort)
        if step == "review":
            members = [story for story in cohort if _merged_prs(story)]
            step_n = len(members)
        else:
            members = cohort
            step_n = n
        bounced = [
            story.key for story in members if not clean[story.key][step]
        ]
        clean_n = step_n - len(bounced)
        hidden = step_n < MIN_DELIVERIES
        rate = (
            round(clean_n / step_n, 3)
            if available and not hidden and step_n
            else None
        )
        rates[step] = rate
        entry = {
            "id": step,
            "label": label,
            "window": step_window,
            "clean_n": clean_n if available else None,
            "n": step_n,
            "rate": rate,
            "available": available,
            "unfalsifiable": not available,
            "rate_hidden": hidden and available,
            "signals": list(YIELD_SIGNALS[step]),
            "items": bounced,
        }
        if not available:
            entry["note"] = (
                f"no {step} signal in this store: the transitions that would "
                f"make it unclean ({', '.join(YIELD_SIGNALS[step])}) do not occur"
            )
        elif hidden:
            entry["note"] = (
                f"{step_n} deliveries — too few for a rate "
                f"(minimum {MIN_DELIVERIES})"
            )
        elif available and not bounced and step_n:
            entry["note"] = ZERO_LOOPBACK_NOTE
        steps.append(entry)
    rolled = (
        round(_product(rates[step] for step, _, _ in YIELD_STEPS), 3)
        if n >= MIN_DELIVERIES and all(rates[step] is not None for step, _, _ in YIELD_STEPS)
        else None
    )
    # prd/68 F-07: a step that is not measured (no merged PR → review
    # unfalsifiable) cannot be part of a joint clean count. The old code summed
    # `all(clean.values())`, so every story read as unclean at review and the
    # panel printed "0 / 84" for a cohort that simply has no PR layer.
    unavailable = [
        (entry["id"], entry["label"]) for entry in steps if not entry["available"]
    ]
    clean_joint = (
        None if unavailable
        else sum(1 for story in cohort if all(clean[story.key].values()))
    )
    rolled_reason = None
    if rolled is None:
        if any(step_id == "review" for step_id, _ in unavailable):
            rolled_reason = (
                "Rolled %C&A is unavailable because Reviewed is not measured "
                "in this store (no merged PRs)"
            )
        elif unavailable:
            labels = ", ".join(label for _, label in unavailable)
            rolled_reason = (
                f"Rolled %C&A is unavailable because {labels} "
                f"{'is' if len(unavailable) == 1 else 'are'} not measured in "
                "this store"
            )
        elif n < MIN_DELIVERIES:
            rolled_reason = (
                f"{n} deliveries — too few for a rate "
                f"(minimum {MIN_DELIVERIES})"
            )
    payload = {
        "available": bool(cohort),
        "cohort": "completed stories",
        "n": n,
        "min_deliveries": MIN_DELIVERIES,
        "steps": steps,
        "rolled": rolled,
        "rolled_reason": rolled_reason,
        "clean_joint": clean_joint,
        "joint_rate": (
            round(clean_joint / n, 3)
            if clean_joint is not None and n else None
        ),
        "no_pr": no_pr,
        "basis": (
            "%C&A = the share of items that left this step complete and "
            "accurate — no loop-back into it. Rolled %C&A is the product of the "
            "four steps; the joint count is the measured clean first pass and "
            "can differ slightly because a story can loop at more than one step."
        ),
        "note": _note(
            data,
            "no STORY objects in this store: there is no pipeline to measure "
            "first-pass yield over",
            bool(cohort),
        ),
    }
    if rolled is not None:
        payload["note"] = (
            f"only {clean_joint} of {n} stories went through without a loop-back"
        )
    payload["implied"] = implied or {
        "steps": {},
        "basis": (
            "the policy lab did not run for this request, so no step is marked "
            "below an implied yield"
        ),
    }
    return payload


def _product(values) -> float:
    """The product of the available rates (an empty product is 1)."""
    out = 1.0
    for value in values:
        if value is None:
            return 0.0
        out *= value
    return out


def metrics(
    court: ballcourt.BallCourt,
    data: JiraData | None,
    window: tuple[datetime, datetime],
) -> dict:
    """Test-only reference: every prd/21 metric, in one deterministic pass."""
    data = data or EMPTY
    facts = _jira.sprint_outcomes(court, data)
    delivery = _jira.sprint_delivery(court, data, window, sprint_facts=facts)
    carry = _jira.carry_over(
        court, data, window, delivery=delivery, sprint_facts=facts
    )
    churn = _jira.point_churn(court, data, window)
    return {
        "jira": data.summary(),
        "waiting_time_decomposition": _jira.waiting_time_decomposition(court, data, window),
        "carry_over": carry,
        "sprint_delivery": delivery,
        "point_churn": churn,
        "worklog_cross_check": _jira.worklog_cross_check(court, data, window),
        "jira_conformance": _jira.conformance(
            court, data, window, carry_metric=carry, churn_metric=churn
        ),
        "refinement_cost": _jira.refinement_cost(court, data, window),
    }
