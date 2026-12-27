"""Test-only reference for the sprint portfolio payload (prd/100 §4).

Moved out of `server/app.py`: the extension answers `sprint_portfolio`, and
only the parity tests read the historical Python definition.
"""

from __future__ import annotations

import collections

from analysis import jira as jira_analysis
from analysis import trend as trend_view
from ingest import store as pstore
from server import digest as digest_view


def sprint_portfolio(court, jira, window, bands: list[dict]) -> dict:
    """The comparison rows: how did the last N sprints go, in one payload.

    prd/100 §4 — one row per sprint in the window, sorted by start, the sprint
    in flight marked; each row carries the same cohort and clock labels the
    single-sprint digest uses, at row granularity. The cycle columns are
    ``analysis.trend``'s own ``cycle_median``/``cycle_p85`` sprint buckets (the
    PR created → merged cohort), and the throughput is the sprints lens' own
    delivered population, split by issue type. No new definition is introduced:
    this is the sprint analogue of ``epics``.
    """
    start, end = window
    active = next(
        (band["sprint_id"] for band in bands if band.get("state") == "active"),
        None,
    )
    if active is None:
        active = next(
            (
                band["sprint_id"] for band in bands
                if band.get("open") and not band.get("state")
                and (digest_view.sprint_stamp(band.get("start")) or end) <= end
            ),
            None,
        )
    cycle_p50: dict = {}
    cycle_p85: dict = {}
    for metric, target in (("cycle_median", cycle_p50), ("cycle_p85", cycle_p85)):
        try:
            series = trend_view.trend(court, jira, window, metric=metric,
                                      bucket="sprint")
        except ValueError:  # no bucket catalogue on this store: say so, not zero
            continue
        for point in series.get("points") or ():
            if point.get("sprint_id") is not None:
                target[point["sprint_id"]] = point
    # prd/60's delivered population, split by the store's own issue type.
    _memberships, outcomes, _boundaries = jira_analysis.sprint_outcomes(court, jira)
    spans = [
        band["sprint_id"] for band in bands
        if band.get("sprint_id") is not None
    ]
    windows = {
        band["sprint_id"]: (
            digest_view.sprint_stamp(band.get("band_start")),
            digest_view.sprint_stamp(band.get("band_end")),
        )
        for band in bands if band.get("sprint_id") is not None
    }
    delivered: dict[int, collections.Counter] = {}
    for story in getattr(jira, "stories", ()) or ():
        done_at = (outcomes.get(story.key) or {}).get("done_at")
        if done_at is None or not (outcomes.get(story.key) or {}).get("delivered"):
            continue
        kind = (getattr(story, "issue_type", None) or "unknown").lower()
        for sid in spans:
            low, high = windows[sid]
            if low is None or high is None or not (low < done_at <= high):
                continue
            delivered.setdefault(sid, collections.Counter())[kind] += 1
    rows: list[dict] = []
    for band in bands:
        if band.get("sprint_id") is None:
            continue
        score = digest_view.sprint_stamp(band.get("start"))
        band_end = digest_view.sprint_stamp(band.get("band_end"))
        if score is None:
            continue
        if score > end or (band_end is not None and band_end < start):
            continue  # outside the requested window
        state = digest_view.sprint_state(band, court)
        length = digest_view.sprint_window(court, band, state)
        closed = state == "closed"
        sprint_object = (getattr(jira, "sprints", {}) or {}).get(
            band.get("object_id") or ""
        ) or {}
        cycle = cycle_p50.get(band["sprint_id"]) or {}
        tail = cycle_p85.get(band["sprint_id"]) or {}
        throughput = dict(sorted((delivered.get(band["sprint_id"]) or {}).items()))
        rows.append({
            "sprint_id": band["sprint_id"],
            "label": jira_analysis.sprint_label(
                sprint_object or {"id": band["sprint_id"],
                                  "sprint_no": band.get("sprint_no")}
            ),
            "sprint_no": band.get("sprint_no"),
            "state": state,
            "current": band["sprint_id"] == active,
            "start": length.get("start"),
            "end": length.get("end"),
            "closed_on": length.get("closed_on"),
            "calendar_days": length.get("calendar_days"),
            "business_days": length.get("business_days"),
            # prd/100 §1: the two sprint populations, both named.
            "in_sprint": band.get("story_count") or 0,
            "in_sprint_now": band.get("current_count") or 0,
            "committed": band.get("committed") or 0,
            "adopted": band.get("adopted") or 0,
            "done": band.get("done_by_end") or 0,
            "done_points": band.get("done_points") or 0,
            "carry_in": len(band.get("carried_in") or ()),
            "carry_out": len(band.get("carried_out") or ()) if closed else None,
            "cycle_p50": cycle.get("value"),
            "cycle_p50_n": cycle.get("n"),
            "cycle_p85": tail.get("value"),
            "cycle_p85_n": tail.get("n"),
            "throughput": throughput,
            "throughput_total": sum(throughput.values()),
            "clock": digest_view.sprint_clock_block(court, state, length),
            "cohorts": digest_view.sprint_cohorts(state),
        })
    rows.sort(key=lambda row: (row["start"] or "", row["sprint_id"]))
    return {
        "basis": "as of snapshot",
        "sorted": "start",
        "current": active,
        "window": {
            "start": pstore.iso(start),
            "end": pstore.iso(end),
            "days": round(max(0.0, (end - start).total_seconds()) / 86400.0, 1),
        },
        "cohorts": {
            "in_sprint": "sprint_member (any story attached during the sprint)",
            "in_sprint_now": "sprint_current (the sprint the story is in today)",
            "done": "sprint_member, state at close (closed) / at snapshot (active)",
            "at_risk_now": "state_now, as of now",
        },
        "cycle_definition": trend_view.METRICS["cycle_median"]["definition"],
        "throughput_definition": (
            "stories delivered inside the sprint's own band (Jira done with no "
            "open PR), split by the store's issue type"
        ),
        "kinds": sorted({kind for row in rows for kind in row["throughput"]}),
        "rows": rows,
        "rows_total": len(rows),
    }
