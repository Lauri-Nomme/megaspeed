"""The Python aging payload (test support only).

`aging.payload` lost its production caller when the aging page became Rust;
the cross-engine test still compares against it, so it lives with the harness.
The stage vocabulary and the thresholds helpers stay in `analysis.aging`."""

from __future__ import annotations

from __future__ import annotations
import os
from collections import defaultdict
from datetime import datetime, timedelta
from ingest.store import iso
from analysis import ballcourt, jira
from analysis.vocabulary import BUSINESS_HOURS_PER_DAY

from analysis.aging import (
    CYCLE,
    KINDS,
    MIN_N,
    PR_CYCLE,
    REVIEW,
    REVIEW_TIME,
    STORY_CYCLE,
    apply_mode,
    in_flight,
    pr_cycle_thresholds,
    replan,
    review_thresholds,
    stage_cohort,
    story_thresholds,
    thresholds_mode,
    window_for,
)

#: The one band vocabulary (prd/59 §Band vocabulary) — "stale" is the prd/34
#: rule with its own threshold and is deliberately not one of these.
BANDS = ("normal", "watch", "aging", "very_old", "insufficient")
BAND_LABEL = {
    "normal": "normal",
    "watch": "watch",
    "aging": "aging",
    "very_old": "very old",
    "insufficient": "insufficient history",
}
#: The workflow stages the stage selector can offer (``docs/concepts.md`` §4).
#: ``done`` is not an in-flight stage; ``backlog``/``ready`` are included when
#: the store measured them, and a stage the store never completed is absent.
STAGE_VIEWS = ("backlog", "ready", "in_progress", "in_review", "in_verification")
LIVE_STATES = ("live", "unmerged")
NOTE = (
    "An age is a censored duration — the item has not finished yet; compare it "
    "with finished work, never add it to a cycle-time median. Ages are business "
    "hours on the holder's calendar; a person on vacation accrues none. "
    "Calendar days in brackets."
)


def threshold_for(kind: str, stage: str | None, blocks: dict[str, dict]) -> dict | None:
    """The threshold block a row of ``kind``/``stage`` is read against."""
    if kind == "pr":
        return blocks.get(REVIEW_TIME if stage in (None, REVIEW) else PR_CYCLE)
    if stage in (None, CYCLE, STORY_CYCLE):
        return blocks.get(STORY_CYCLE)
    return blocks.get(f"stage:{stage}")


def chase_order(rows: list[dict]) -> list[dict]:
    """The ranked chase list: live rows in the aging/very-old bands.

    Sorted by ``hours_at_risk = age − p85`` descending (the removable wait),
    tie-broken by downstream dependents and then age. ``dead`` rows are
    excluded: no nudge can unblock abandoned work, it must be closed or
    re-planned (prd/59 §Algorithm 6).
    """
    ranked = [
        row for row in rows
        if row.get("live") in LIVE_STATES
        and row.get("band") in ("aging", "very_old")
    ]
    ranked.sort(key=lambda row: (
        -float(row.get("hours_at_risk") or 0.0),
        -int(row.get("dependents") or 0),
        -float(row.get("age_hours") or 0.0),
        str(row.get("object_id") or ""),
    ))
    return ranked


def hidden_note(outside_window: int, no_live_pr: int) -> str | None:
    """prd/67 W-03: how many in-flight rows the window / ``only`` filter hid.

    The Aging tab states this rather than leaving the reader to wonder why a
    90-day view is short: the rows still exist, they are old or they have no
    live PR, and the re-plan feed (also window-scoped) is where they are named.
    """
    total = int(outside_window) + int(no_live_pr)
    if total <= 0:
        return None
    if total == 1:
        reason = "is outside this window" if outside_window else "has no live PR"
        return f"1 open item {reason} — see re-plan"
    if outside_window and no_live_pr:
        reason = "are outside this window or have no live PR"
    elif outside_window:
        reason = "are outside this window"
    else:
        reason = "have no live PR"
    return f"{total} open items {reason} — see re-plan"


def stages_for(kind: str, court: ballcourt.BallCourt,
               data: jira.JiraData | None,
               window: tuple[datetime, datetime] | None = None) -> list[str]:
    """The stage options this store can actually answer (never an empty 0)."""
    if kind == "pr":
        return [REVIEW, CYCLE]
    measured = stage_cohort(court, data, window)
    return [CYCLE] + [stage for stage in STAGE_VIEWS if measured.get(stage)]


def payload(court: ballcourt.BallCourt, data: jira.JiraData | None, *,
            kind: str = "story", stage: str | None = None,
            only: str = "all", limit: int | None = None,
            window: tuple[datetime, datetime] | None = None,
            min_n: int = MIN_N, mode: str | None = None) -> dict:
    """``GET /api/aging``: thresholds, the in-flight rows, the chase feed.

    The story rows are scoped to the window (prd/67 W-03): a row is listed only
    when it moved in it (``created``, its stage entry or its last human event is
    ``>= window.start``). ``counts`` describe the rows that survived the window
    and ``only``; ``hidden`` says how many each filter left out and carries the
    sentence the tab shows, so an empty list is explained rather than silent.
    The re-plan feed is window-scoped but **not** ``only``-scoped (prd/68 F-06):
    the note says "— see re-plan", so the feed stays there when the live table is
    empty, and ``counts.no_live_pr`` (prd/68 F-08) is its length.
    """
    mode = mode or thresholds_mode()
    if kind not in KINDS:
        raise ValueError(f"unknown kind {kind!r}: kind must be one of {', '.join(KINDS)}")
    stages = stages_for(kind, court, data, window)
    if stage is not None and stage not in stages:
        raise ValueError(
            f"unknown stage {stage!r}: stage must be one of {', '.join(stages)}"
        )
    stats: dict = {}
    rows = in_flight(court, data, kind, stage, window, mode=mode, stats=stats)
    in_window = len(rows)
    # prd/68 F-06: keep the window-scoped rows *before* `only` filters them. The
    # re-plan feed is derived from these, so the hidden note's "— see re-plan"
    # always names a section that renders: `only=live` (the default) used to
    # compute it from the already-empty live list and hide the very rows the
    # note just pointed at.
    window_rows = list(rows)
    if only == "live":
        rows = [row for row in rows if row["live"] in LIVE_STATES]
    all_rows = list(rows)
    # prd/67 W-03: the window hid these (they are not gone, they are old), and
    # `only=live` hid the rest; the tab states both rather than looking empty.
    outside_window = int(stats.get("outside_window") or 0)
    no_live_pr = max(0, in_window - len(all_rows))
    if limit:
        rows = rows[: int(limit)]
    chase = chase_order(all_rows)
    abandoned = replan(window_rows)
    if kind == "story":
        blocks = story_thresholds(court, data, window)
        block_key = STORY_CYCLE if stage in (None, CYCLE, STORY_CYCLE) else f"stage:{stage}"
    else:
        blocks = {
            REVIEW_TIME: review_thresholds(court, window),
            PR_CYCLE: pr_cycle_thresholds(court, window),
        }
        block_key = REVIEW_TIME if stage in (None, REVIEW) else PR_CYCLE
    block = apply_mode(blocks.get(block_key), block_key, mode)
    review = blocks.get(REVIEW_TIME) or review_thresholds(court, window)
    hours_at_risk = round(
        sum(float(row.get("hours_at_risk") or 0.0) for row in chase), 2,
    )
    p50 = (block or {}).get("p50")
    counts = {
        "open": len(all_rows),
        "live": len([row for row in all_rows if row["live"] in LIVE_STATES]),
        "dead": len([row for row in all_rows if row["live"] == "dead"]),
        # prd/68 F-08: "no live PR" is *both* states of the re-plan feed — a
        # `dead` story (abandoned) and an `unobserved` one (no PR, a human acted
        # recently) wait on nothing a nudge can move. `dead` keeps its narrower
        # meaning for readers that want "abandoned"; the chip/honesty/tab say
        # `no_live_pr`, which is the re-plan list's own length.
        "no_live_pr": len(abandoned),
        "over_p50": len([
            row for row in all_rows
            if p50 is not None and row.get("age_hours") is not None
            and row["age_hours"] >= p50
        ]),
        "over_p85": len([row for row in all_rows if row.get("band") in ("aging", "very_old")]),
        "over_p95": len([row for row in all_rows if row.get("band") == "very_old"]),
        "insufficient": len([row for row in all_rows if row.get("band") == "insufficient"]),
        "chase": len(chase),
        "min_n": min_n,
    }
    if data is not None and jira.done_keys(data):
        done = jira.done_keys(data)
        counts["unmerged"] = len([
            row for row in all_rows
            if row.get("kind") == "pr" and row.get("ticket") in done
        ])
    else:
        counts["unmerged"] = 0
    start, end = window or window_for(court, data)
    if kind == "story":
        order = [STORY_CYCLE] + [
            f"stage:{name}" for name in stages if name != CYCLE
        ]
    else:
        order = [REVIEW_TIME, PR_CYCLE]
    return {
        "ok": True,
        "as_of": iso(court.snapshot),
        "hours_mode": court.hours_mode,
        "calendar_id": court.calendar_id,
        "kind": kind,
        "stage": stage or (REVIEW if kind == "pr" else STORY_CYCLE),
        "only": only,
        "window": {"start": iso(start), "end": iso(end)},
        "thresholds": [
            apply_mode(blocks[key], key, mode) for key in order if key in blocks
        ],
        "active_threshold": block_key,
        "rows": rows,
        "counts": counts,
        # prd/67 W-03: what the window and `only` hid, with the sentence the tab
        # shows — the counts above describe the rows on screen, this names the rest
        "hidden": {
            "outside_window": outside_window,
            "no_live_pr": no_live_pr,
            "total": outside_window + no_live_pr,
            "note": hidden_note(outside_window, no_live_pr),
        },
        "review_p75": {
            "value": review.get("p75"),
            "p50": review.get("p50"),
            "p85": review.get("p85"),
            "p95": review.get("p95"),
            "n": review.get("n"),
            "min_n": review.get("min_n"),
            "available": review.get("available"),
            "basis": "holder-priced time in review (the ball clock, role-level once)",
            "note": review.get("note"),
        },
        "feed": {
            "chase": [row["object_id"] for row in chase],
            "items": [
                {
                    "object_id": row["object_id"],
                    "kind": row["kind"],
                    "ticket": row.get("ticket"),
                    "pr": row.get("pr"),
                    "age_hours": row.get("age_hours"),
                    "band": row.get("band"),
                    "holder": row.get("holder"),
                    "hours_at_risk": row.get("hours_at_risk"),
                    "href": row.get("href"),
                    "dependents": row.get("dependents"),
                }
                for row in chase
            ],
            "hours_at_risk": hours_at_risk,
            "threshold_source": (
                f"{block['source_label']}" if block and block.get("source_label")
                else (block.get("note") if block else None)
            ),
            "threshold_hours": block.get("p85") if block else None,
            "replan": [
                {
                    "object_id": row["object_id"],
                    "kind": row["kind"],
                    "ticket": row.get("ticket"),
                    "pr": row.get("pr"),
                    "age_hours": row.get("age_hours"),
                    "reason": row.get("reason"),
                    # prd/68 F-06/F-08: the item carries the same holder the row
                    # does, so a client scope (person/role/ticket) filters the
                    # re-plan list with the one predicate — even under
                    # `only=live`, where no row of that list is on screen.
                    "holder": row.get("holder"),
                    "live": row.get("live"),
                    "href": row.get("href"),
                }
                for row in abandoned
            ],
            "basis": (
                "chase = live items older than the p85 of finished work; "
                "hours at risk = age − p85; dead rows are listed under replan"
            ),
        },
        "stages": stages,
        # the full selector is offered whatever cohort is on screen: a reader
        # can move from a PR clock to a story stage in one control
        "story_stages": stages_for("story", court, data, window),
        "min_n": min_n,
        "bands": list(BANDS),
        "band_labels": dict(BAND_LABEL),
        "note": NOTE,
        "basis": (
            "percentiles are nearest-rank on the sorted cohort "
            "(index = round(q × (n − 1))); ages are business hours on the "
            "holder's calendar; one clock per row"
        ),
    }
