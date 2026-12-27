"""The Python insights reference (test support only).

Moved out of analysis/rules.py when v0.60.0 made the extension the only
engine: `insights`, `templates`, `rank`, `cap_drill_down`, `attribute_at_stake`
and the metric functions with no production caller are the independent Python
side of the cross-engine tests, so they live here and not in the package.
The lab and the serving path never import this module."""

from __future__ import annotations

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
from tests.support import jira_reference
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

from analysis.rules import (
    CRITICAL_FLOW_EFFICIENCY,
    DEFAULT_ROUND_HOURS,
    MAX_REVIEW_ROUNDS,
    REVIEW_ROUND_CAP_TARGET,
    ROUND_COST_BASIS,
    SIZE_COMMIT_CAP,
    SIZE_LINE_CAP,
    TARGET_CYCLE_HOURS,
    TARGET_FIRST_REVIEW_HOURS,
    TARGET_FLOW_EFFICIENCY,
    _CourtPass,
    _PASS_COUNTERS,
    _Series,
    _drill_order,
    _has_attributes,
    _median,
    _overlap,
    _p90,
    _pr_row,
    _push_class,
    cohort,
    comment_tax,
    cycle_time,
    flow_efficiency,
    pr_size,
    review_cost,
    rework_loops,
    size_caps,
    thread_label_disclosure,
    time_to_first_review,
    window_for,
)

# An activity touch (a review comment, an approval, a push) is point-in-time:
# it ends a wait, it does not fill it. Crediting the whole wait it ended would
# make every reviewed PR 100% active, so a touch is worth this fixed attention
# cost instead — stated, reported, and recomputable from the payload.
# ``TOUCH_HOURS`` and the phase/touch vocabularies are shared with the
# ticket-layer segments (prd/21) so the two efficiencies cannot drift; they live
# in ``analysis.effort``.


def _count(n: int, noun: str) -> str:
    """`1 PR` / `2 PRs` — titles are read as sentences, so they agree."""
    return f"{n} {noun}" + ("" if n == 1 else "s")
# Confidence ramps from 0 to 1 over this many observations (prd/17 ranking).
CONFIDENCE_SAMPLE = 20
# prd/70 F-11: the Rules page renders at most this many drill-down rows per rule
# (``app/rules.js`` DRILL_LIMIT). The API used to ship every item — 11,885
# threads and thousands of PR/story rows at ``days=1882``, a 12.2 MB response —
# so the payload now carries the first `DRILL_CAP` rows in the *rendered* order
# plus the honest ``rows_total`` / ``rows_affected`` / ``rows_scopes`` counts.
# The two constants must agree; a larger render limit would need a larger cap,
# never a silent truncation.
DRILL_CAP = 200

SEVERITY_RANK = {"critical": 0, "warning": 1, "info": 2}

# prd/21: what to change when one segment of the ticket cycle dominates. The
# advice is per segment, because "wait less" is not a rule.
SEGMENT_ADVICE = {
    "created_ready": (
        "Refine before the sprint, not during it: a story that waits for a "
        "refinement slot is not ready to be committed, so the wait turns into "
        "a carry-over. Refine a story only when the team is ready to size it "
        "and write its acceptance criteria in one sitting."
    ),
    "ready_sprint": (
        "Plan the sprint from the refined backlog: a pointed story that waits "
        "weeks for a sprint is a scheduling problem, not a work problem. Keep "
        "the refined queue short enough that a story enters the next sprint "
        "after it is refined."
    ),
    "sprint_in_progress": (
        "Start committed work on day one. A story that enters a sprint and "
        "then waits is queue, not progress: cap the sprint's work in progress "
        "and pull the next story only when one finishes."
    ),
    "in_progress_pr_open": (
        "Open the PR early (as a draft) as soon as the approach is settled, so "
        "review and CI can start while the work continues. A story in progress "
        "with no PR is invisible to the reviewers who could unblock it."
    ),
    # prd/63 V-C6: the wait before anyone was asked is its own lever — it is
    # process, not a person being slow, and it is cheapest to remove.
    "pr_open_reviewer_added": (
        "Name the reviewers when the PR opens: a PR with an empty roster waits "
        "for someone to notice it, and that wait is invisible in a first-review "
        "median. Make 'reviewers requested' part of the open checklist (or the "
        "PR template), and triage the unassigned PRs each morning."
    ),
    "pr_open_first_review": (
        "Adopt a first-review target: every PR gets a human review remark inside "
        "a day, and the review queue is triaged each morning. The wait for the "
        "first look, not the review itself, is what this segment measures."
    ),
    "review_rounds": (
        "Cap review rounds: if a PR needs a fourth pass, the author and reviewer "
        "agree the remaining blockers in one conversation instead of another "
        "comment round. Nits and out-of-scope notes belong on the ticket."
    ),
    "final_approval_merge": (
        "Merge on approval: enable auto-merge, or make merging part of the "
        "reviewer's action. An approved PR that waits is finished work the "
        "team cannot deliver or count."
    ),
    "merge_done": (
        "Close the ticket when the PR merges: the story is done at the merge, "
        "and a stale open ticket distorts every cycle-time number after it."
    ),
    # prd/29: the verification split. "merge → verification" is the wait for QA
    # to pick the ticket up; "verification → done" is the QA time itself.
    "merge_verification": (
        "Hand the merge straight to verification: a merged PR with no QA owner "
        "waits for someone to notice it. Put the QA item in the verifier's "
        "queue at merge time, with the build to check and what 'verified' means."
    ),
    "verification_done": (
        "Give verification a service level: a ticket in QA for longer than the "
        "change takes to test means the QA queue, not the test, is the "
        "bottleneck. Cap the queue in verification and test against the "
        "acceptance criteria the refinement already wrote."
    ),
}


def reset_pass_counters() -> dict[str, int]:
    """Zero the shared-pass counters, so a test can count one request's work."""
    for name in _PASS_COUNTERS:
        _PASS_COUNTERS[name] = 0
    return _PASS_COUNTERS


def pass_counters() -> dict[str, int]:
    """The shared work done since ``reset_pass_counters``."""
    return dict(_PASS_COUNTERS)


def _percentile(values: list[float], q: float, digits: int = 2) -> float | None:
    """Nearest-rank percentile: the value at or above ``q`` of the sample."""
    return _Series(values).percentile(q, digits)


def _confidence(n: int) -> float:
    """Sample-size confidence in [0.05, 1]: a 20-observation metric is trusted."""
    return round(max(0.05, min(1.0, max(0, n) / CONFIDENCE_SAMPLE)), 2)


#: concepts.md §1 (prd/35): one `d` is 8 business hours — one working day,
#: never 24 h and never a calendar day. One definition (`ballcourt`), re-exported
#: here for the rule formatter; never a second literal.
BUSINESS_HOURS_PER_DAY = BUSINESS_HOURS_PER_DAY
#: concepts.md §1: a working week is 5 d = 40 business hours. The one threshold
#: behind every "waiting over a week" label and the critical-severity gate.
WAITING_WEEK_HOURS = ballcourt.WAITING_WEEK_HOURS


def _human_hours(hours: float | None) -> str:
    """Plain-language duration for titles: "41 h", "3 d 2 h" (d = 8 business hours).

    prd/55 §3: one rendering for one number — this delegates to the shared
    ``jira.human_hours`` (the Python twin of ``fmtHours``), so a rule title can
    never say "3.4 d" where the metric block says "3 d 2 h".
    """
    return jira_analysis.human_hours(hours)


#: prd/70 F-11: the number a drill-down row carries, per metric, in the order
#: ``app/rules.js`` reads it (``impactOf``). The cap must keep the rows the page
#: renders, so it sorts with the page's own key, not the API's default order.
_DRILL_IMPACT_KEYS = {
    "time_to_first_review": ("first_review_hours",),
    "cycle_time": ("hours",),
    "survival": ("hours",),
    "flow_efficiency": ("waiting_hours", "elapsed_hours"),
    "reviewer_responsiveness": ("hours",),
    "sentinel_queue": ("hours",),
    "sentinel_tail": ("hours",),
    "vacation_blocking": ("hours",),
    "stale_prs": ("hours", "age_hours"),
    "rework_loops": ("rounds",),
    "rebase_waste": ("unapprovals",),
    "conformance": ("rounds",),
    "comment_tax": ("wasted", "rounds"),
    "pr_size": ("commits",),
    "stacked_cascade": ("re_review_hours",),
    "waiting_time_decomposition": ("largest_hours",),
    "carry_over": ("wait_hours", "slip_hours"),
    "sprint_delivery": ("slip_hours",),
    "point_churn": ("events",),
    "worklog_cross_check": ("logged_hours",),
}
_GENERIC_IMPACT_KEYS = (
    "hours", "wait_hours", "slip_hours", "age_hours", "first_review_hours",
)


def _drill_impact(row: dict, metric: str) -> float:
    """The impact number the page sorts a drill-down row by (``impactOf``)."""
    keys = _DRILL_IMPACT_KEYS.get(metric, _GENERIC_IMPACT_KEYS)
    for key in keys:
        if key not in row:
            continue
        value = row[key]
        if isinstance(value, bool) or isinstance(value, (int, float)):
            return float(value)
        if value is None:
            # the page's ``Number(null)`` is 0: an explicit null measures
            # nothing and sorts with the zeros
            return 0.0
        try:
            return float(value)
        except (TypeError, ValueError):
            continue
    return 0.0


def _render_order(rows: list[dict], metric: str) -> list[dict]:
    """The page's drill order: affected first, then the impact it carries.

    ``app/rules.js`` (prd/64 F-06a) sorts by ``affected`` first and the metric's
    own impact second, stable within ties. The cap uses the same key so the rows
    that survive the cap are exactly the rows the page would have shown.
    """
    return sorted(rows, key=lambda row: _render_key(row, metric))


def _render_key(row: dict, metric: str):
    """One drill-down row under the page's own order (see :func:`_render_order`)."""
    return (not row.get("affected", False), -_drill_impact(row, metric))


def _render_prefix(rows: list[dict], metric: str, cap: int) -> list[dict]:
    """The first ``cap`` rows in the page's order, without sorting the rest.

    ``heapq.nsmallest` is ``sorted(rows, key=...)[:cap]`` by contract, so the
    survivors are the rows the page would have drawn; a drill-down with 13,575
    rows pays one key per row instead of a full sort per metric.
    """
    return heapq.nsmallest(cap, rows, key=lambda row: _render_key(row, metric))


def cap_drill_down(computed: dict, suggestions: list[dict],
                   cap: int = DRILL_CAP) -> dict:
    """prd/70 F-11: ship the rows the Rules page renders, and count the rest.

    At ``days=1882`` the payload embedded all 11,885 threads, 2,574 PRs per
    metric block and thousands of story rows — 12.2 MB the page could never
    render, because ``app/rules.js`` draws at most ``DRILL_LIMIT`` rows per
    rule. Each ``rows``/``prs`` drill array is now the top ``cap`` rows in the
    page's own order (affected first, then impact), plus honest counts:

    * ``rows_total`` — every row the metric measured (the number the drill-down
      states, and the denominator of "showing the first N of M");
    * ``rows_affected`` — how many of those the rule flags, so the drill-down's
      "N affected" is the metric's count too, not the shipped page's;
    * ``rows_scopes`` — both counts per person/sprint scope a rule drills into,
      so a `person:X` rule's count is that person's, not the team's.

    The array keeps the metric's own order (``_drill_order``), so the wire
    contract does not change: only the unrenderable tail is dropped. The page's
    own sort of the surviving rows yields the same first ``cap`` rows it would
    have drawn from the full list, because the survivor set *is* that prefix in
    the page's order. The metric's numbers (medians, shares, evidence counts)
    are computed before this runs, so nothing visible changes.
    """
    scopes: dict[str, set[tuple[str, str]]] = defaultdict(set)
    for suggestion in suggestions or ():
        scope = suggestion.get("scope") or {}
        kind = scope.get("kind")
        if kind == "person" and scope.get("person"):
            scopes[suggestion["metric"]].add(("person", str(scope["person"])))
        elif kind == "sprint" and scope.get("sprint") is not None:
            scopes[suggestion["metric"]].add(("sprint", str(scope["sprint"])))
    for metric, block in computed.items():
        if not isinstance(block, dict):
            continue
        for key in ("rows", "prs"):
            rows = block.get(key)
            if not isinstance(rows, list) or not rows:
                continue
            if not isinstance(rows[0], dict):
                continue
            block[f"{key}_total"] = len(rows)
            block[f"{key}_affected"] = sum(
                1 for row in rows if row.get("affected")
            )
            kept: list[dict] = []
            seen: set[int] = set()
            position = {id(row): index for index, row in enumerate(rows)}

            def keep(row: dict) -> None:
                if id(row) not in seen:
                    seen.add(id(row))
                    kept.append(row)

            for row in _render_prefix(rows, metric, cap):
                keep(row)
            scope_totals: dict[str, dict] = {}
            for kind, value in sorted(scopes.get(metric) or ()):
                if kind == "person":
                    matches = [row for row in rows if row.get("person") == value]
                else:
                    matches = [
                        row for row in rows if str(row.get("sprint_id")) == value
                    ]
                if not matches:
                    continue
                scope_totals[f"{kind}:{value}"] = {
                    "total": len(matches),
                    "affected": sum(1 for row in matches if row.get("affected")),
                }
                for row in _render_prefix(matches, metric, cap):
                    keep(row)
            # keep the metric's own wire order (tests and clients pin it); the
            # page re-sorts with the same key, so the visible prefix is identical
            kept.sort(key=lambda row: position[id(row)])
            block[key] = kept
            if scope_totals:
                block[f"{key}_scopes"] = scope_totals
    return computed


def _first_review(state) -> dict | None:
    """The earliest **human review remark** on a PR (prd/81).

    One definition for the whole product: ``ballcourt.first_review`` — a human
    approval, or a human comment whose THREAD is labelled ``review``. Bots,
    admin/bot-request/CI thread kinds and unlabelled comments are not reviews.
    """
    return ballcourt.first_review(state)


def round_cost_hours(court: ballcourt.BallCourt, window: tuple[datetime, datetime]) -> float:
    """What one review round costs, in elapsed hours (one basis, see above)."""
    return review_cost(court, window)["hours_per_round"]


# --------------------------------------------------------------------------- #
# store readers
# --------------------------------------------------------------------------- #
THREAD_SQL = (
    "SELECT object_id, repo, pr_id, state, created_at, closed_at,"
    " CAST(attributes AS VARCHAR) AS attrs FROM objects WHERE object_type = 'THREAD'"
    " ORDER BY object_id"
)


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


def _empty_wait() -> dict:
    return {"hours": 0.0, "required_hours": 0.0, "unrequired_hours": 0.0,
            "waits": 0, "required_waits": 0, "longest_hours": 0.0}


def reviewer_responsiveness(court: ballcourt.BallCourt, window,
                            shared: "_CourtPass | None" = None) -> dict:
    """Per person: hours the ball sat in *their* review queue vs on their PRs.

    Review-ball hours are attributed to **every reviewer the ball was
    concurrently with** — the pending roster from ``ballcourt`` (prd/40) — not
    only to whoever happened to answer first, and priced on that reviewer's own
    calendar. Samples are **episodes**, not intervals (S12), so one long wait is
    one sample however many events split it.

    A reviewer still pending when the PR merged was, ex post, not required
    (S7): their episodes are tagged ``unrequired`` and left out of the median
    and the flag, but still listed.
    """
    pass_ = shared or _CourtPass(court, window)
    unrequired = pass_.pending_at_close()
    review: dict[str, list[float]] = defaultdict(list)
    author: dict[str, list[float]] = defaultdict(list)
    unrequired_by_person: dict[str, dict] = defaultdict(_empty_wait)
    pr_meta = pass_.pr_meta()
    # prd/26 P5: the waits behind a reviewer rule, aggregated per (person, PR)
    # — the PR is the item an investigator opens, not each interval.
    waits: dict[tuple[str, str], dict] = {}
    review_episodes, author_episodes = pass_.episodes()
    for episode in review_episodes:
        person = episode["person"]
        object_id = episode["object_id"]
        key = (person, object_id)
        entry = waits.get(key)
        if entry is None:
            entry = waits[key] = {
                "person": person,
                "object_id": object_id,
                "hours": 0.0,
                "required_hours": 0.0,
                "unrequired_hours": 0.0,
                "waits": 0,
                "required_waits": 0,
                "longest_hours": 0.0,
                "first_ts": episode["first_ts"],
                "last_ts": episode["last_ts"],
            }
        hours = episode["hours"]
        entry["hours"] += hours
        entry["waits"] += 1
        if episode["first_ts"] < entry["first_ts"]:
            entry["first_ts"] = episode["first_ts"]
        if episode["last_ts"] > entry["last_ts"]:
            entry["last_ts"] = episode["last_ts"]
        if person in unrequired.get(object_id, ()):
            entry["unrequired_hours"] += hours
            unrequired_by_person[person]["hours"] += hours
            unrequired_by_person[person]["waits"] += 1
        else:
            entry["required_hours"] += hours
            entry["required_waits"] += 1
            if hours > entry["longest_hours"]:
                entry["longest_hours"] = hours
            review[person].append(hours)
    for episode in author_episodes:
        author[episode["person"]].append(episode["hours"])

    rows: list[dict] = []
    for entry in waits.values():
        pr = pr_meta.get(entry["object_id"])
        if pr is None:
            continue
        rows.append(_pr_row(
            pr, person=entry["person"], ball=REVIEW,
            hours=round(entry["hours"], 2), waits=entry["waits"],
            required_hours=round(entry["required_hours"], 2),
            unrequired_hours=round(entry["unrequired_hours"], 2),
            unrequired=entry["required_waits"] == 0,
            longest_hours=round(entry["longest_hours"], 2),
            from_ts=iso(entry["first_ts"]), to_ts=iso(entry["last_ts"]),
            affected=entry["longest_hours"] >= TARGET_FIRST_REVIEW_HOURS,
        ))

    people = []
    for person in sorted(set(review) | set(author) | set(unrequired_by_person)):
        if person in court.bots:
            continue
        review_hours = review.get(person, [])
        author_hours = author.get(person, [])
        review_median = _median(review_hours)
        author_median = _median(author_hours)
        flagged = bool(
            review_median is not None
            and review_median >= TARGET_FIRST_REVIEW_HOURS
            # a contrast needs both sides; without author-ball data this is a
            # pure reviewer, and blaming them would be an artefact of the data
            and author_median is not None
            and author_median * 2 <= review_median
        )
        people.append({
            "person": person,
            "review_n": len(review_hours),
            "review_median_hours": review_median,
            "author_n": len(author_hours),
            "author_median_hours": author_median,
            "unrequired_n": unrequired_by_person[person]["waits"],
            "unrequired_hours": round(unrequired_by_person[person]["hours"], 2),
            "flagged": flagged,
        })

    review_medians = [p["review_median_hours"] for p in people if p["review_median_hours"] is not None]
    all_review = [h for values in review.values() for h in values]
    all_author = [h for values in author.values() for h in values]
    unrequired_episodes = sum(v["waits"] for v in unrequired_by_person.values())
    unrequired_hours = sum(v["hours"] for v in unrequired_by_person.values())
    return {
        "people": people,
        "flagged": [p["person"] for p in people if p["flagged"]],
        "reviewers": len(review),
        "bots_excluded": sorted(court.bots),
        "review_n": len(all_review),
        "review_median_hours": _median(all_review),
        "author_n": len(all_author),
        "author_median_hours": _median(all_author),
        "unrequired_n": unrequired_episodes,
        "unrequired_hours": round(unrequired_hours, 2),
        "unrequired_note": (
            "reviewers still pending when the PR merged were not required "
            "(listed, not blamed); their episodes are excluded from the median"
        ),
        "spread_hours": (
            round(max(review_medians) - min(review_medians), 2)
            if len(review_medians) >= 2 else None
        ),
        "rows": _drill_order(rows),
    }


def rebase_waste(court: ballcourt.BallCourt, window,
                 shared: "_CourtPass | None" = None) -> dict:
    """Approvals lost (``pr_unapproved``) attributed to the causing push class."""
    pass_ = shared or _CourtPass(court, window)
    lost: dict[str, int] = defaultdict(int)
    prs: set[str] = set()
    unapprovals = 0
    rows: list[dict] = []
    for state in pass_.cohort():
        last_push_class: str | None = None
        lost_here: dict[str, int] = defaultdict(int)
        for event in state.events:
            activity = event["activity"]
            if activity == "pr_pushed":
                last_push_class = _push_class(event)
            elif activity == "pr_unapproved":
                unapprovals += 1
                prs.add(state.pr["object_id"])
                attributes = event.get("attributes") or {}
                cause = "manual" if attributes.get("cause") == "manual" else (last_push_class or "other")
                lost[cause] += 1
                lost_here[cause] += 1
        if lost_here:
            # prd/26 P5: only the PRs that actually lost an approval — the
            # items the "don't rebase approved PRs" rule is about.
            rows.append(_pr_row(
                state.pr, unapprovals=sum(lost_here.values()),
                lost=dict(sorted(lost_here.items())),
                lost_on_pure_rebase=lost_here.get("pure_rebase", 0),
                affected=True,
            ))
    return {
        "n": unapprovals,
        "prs": len(pass_.cohort()),
        "prs_affected": len(prs),
        "lost_on_pure_rebase": lost.get("pure_rebase", 0),
        "lost_on_rebase_conflict": lost.get("rebase_conflict", 0),
        "lost_on_content": lost.get("content", 0),
        "lost_on_other": lost.get("other", 0),
        "lost_manual": lost.get("manual", 0),
        "share_pure_rebase": round(lost.get("pure_rebase", 0) / unapprovals, 2) if unapprovals else 0.0,
        "rows": _drill_order(rows),
    }


def conformance(court: ballcourt.BallCourt, window,
                shared: "_CourtPass | None" = None) -> dict:
    """Merged with no approval; PRs over N review rounds."""
    pass_ = shared or _CourtPass(court, window)
    merged = 0
    without_approval: list[str] = []
    over_rounds: list[tuple[str, int]] = []
    rows: list[dict] = []
    for state in pass_.cohort():
        facts = pass_.facts(state)
        approvals = facts.approvals
        rounds = facts.rounds
        unapproved = state.pr["state"] == "merged" and not approvals
        if state.pr["state"] == "merged":
            merged += 1
            if unapproved:
                without_approval.append(state.pr["object_id"])
        if rounds > MAX_REVIEW_ROUNDS:
            over_rounds.append((state.pr["object_id"], rounds))
        if unapproved or rounds > MAX_REVIEW_ROUNDS:
            rows.append(_pr_row(
                state.pr, merged=state.pr["state"] == "merged",
                approvals=len(approvals), rounds=rounds,
                merged_without_approval=unapproved,
                over_max_rounds=rounds > MAX_REVIEW_ROUNDS,
                affected=True,
            ))
    return {
        "n": len(pass_.cohort()),
        "merged": merged,
        "merged_without_approval": len(without_approval),
        "prs_over_max_rounds": len(over_rounds),
        "excess_rounds": sum(rounds - MAX_REVIEW_ROUNDS for _, rounds in over_rounds),
        "max_rounds": MAX_REVIEW_ROUNDS,
        "examples": sorted(without_approval)[:5],
        "rows": _drill_order(rows),
    }


def sentinel_queue(court: ballcourt.BallCourt, window) -> dict:
    """The sentinel wait, one number from one clock (prd/46 §2).

    This metric used to average *review-ball episodes* while the Queue's
    response table timed "last peer answer → first response". A lead saw 5.7 h,
    6.0 h and 11.1 h for the same person and could not tell they were three
    metrics. It now quotes ``ballcourt.response_times``'s canonical
    ``sentinel_wait`` block verbatim — the gate-aware first-response clock — and
    carries its definition in the payload.
    """
    sentinels = set(court.sentinels)
    definition = SENTINEL_WAIT_DEFINITION
    if not sentinels:
        return {
            "available": False,
            "sentinels": [],
            "n": 0,
            "median_hours": None,
            "p90_hours": None,
            "target_hours": TARGET_FIRST_REVIEW_HOURS,
            "by_person": {},
            "rows": [],
            "definition": definition,
        }
    response = ballcourt.response_times(court, window)
    canonical = response["sentinel_wait"]
    pr_meta = {state.pr["object_id"]: state.pr for state in court.prs}
    rows: list[dict] = []
    for request in canonical.get("requests", ()):
        pr = pr_meta.get(request["object_id"])
        if pr is None:
            continue
        rows.append(_pr_row(
            pr, person=request["person"], hours=request["hours"], waits=1,
            longest_hours=request["hours"],
            from_ts=request["start"], to_ts=request["end"],
            affected=request["hours"] > TARGET_FIRST_REVIEW_HOURS,
        ))
    by_person: dict[str, dict] = {}
    for request in canonical.get("requests", ()):
        entry = by_person.setdefault(
            request["person"], {"hours": [], "n": 0}
        )
        entry["hours"].append(request["hours"])
        entry["n"] += 1
    return {
        "available": bool(canonical["n"]),
        "sentinels": sorted(sentinels),
        "n": canonical["n"],
        "median_hours": canonical["median_hours"],
        "p90_hours": canonical["p90_hours"],
        "target_hours": TARGET_FIRST_REVIEW_HOURS,
        "sentinel_after_peers": court.sentinel_after_peers,
        # prd/46 §2: requests closed by a merge/decline before the sentinel's
        # turn are counted, not charged (they were never owed).
        "unrequired_n": response.get("never_excluded", {}).get("closed_prs", 0),
        "by_person": {
            person: {
                "n": entry["n"],
                "median_hours": _median(entry["hours"]),
            }
            for person, entry in sorted(by_person.items())
        },
        "rows": _drill_order(rows),
        # prd/46 §2: the definition travels with the number, so the Rules card
        # and the Queue table cannot be read as two clocks.
        "definition": definition,
        "never": canonical.get("never", 0),
        "never_oldest_hours": canonical.get("never_oldest_hours"),
        "never_excluded": response.get("never_excluded", {}),
    }



def vacation_blocking(court: ballcourt.BallCourt, window) -> dict:
    """Vacation-blocking signal (prd/19): what waited on a person while away.

    For each configured vacation, the items whose ball sat with that person
    during the vacation are the ones the absence blocked. ``hours`` is the
    working time those items lost — business hours with the vacation ignored,
    because a vacation's own business hours are zero by definition — and an item
    counts as *delegated* when someone else held its ball during the same
    period. ``blocked_*`` is what nobody picked up: the pattern the PRD wants
    surfaced ("someone goes on vacation and things block").
    """
    start, end = window
    calendar = court.calendar
    if calendar is None:
        return {
            "available": False,
            "vacations": [],
            "n": 0,
            "items": 0,
            "hours": 0.0,
            "blocked_items": 0,
            "blocked_hours": 0.0,
            "delegated_items": 0,
            "rows": [],
            "note": "no calendar configured, so no vacations are known",
        }

    pseudo = {REVIEW, CI, CALENDAR}
    pr_meta = {state.pr["object_id"]: state.pr for state in court.prs}
    rows: list[dict] = []
    drill: list[dict] = []
    for vacation in calendar.vacation_list():
        person = vacation["person"]
        v_start, v_end = calendar.day_bounds(
            date.fromisoformat(vacation["start"]), date.fromisoformat(vacation["end"])
        )
        if v_end <= start or v_start >= end:
            continue  # outside the window
        blocked = [
            interval for interval in court.intervals
            if interval.measured
            and person in interval.holders
            and interval.start < v_end and interval.end > v_start
            and _overlap(interval, start, end)
        ]
        per_item: dict[str, float] = defaultdict(float)
        for interval in blocked:
            low = max(interval.start, v_start)
            high = min(interval.end, v_end)
            per_item[interval.object_id] += calendar.business_hours(
                person, low, high, ignore_vacations=True
            )
        delegated = {
            interval.object_id for interval in court.intervals
            if interval.measured
            and any(
                holder not in pseudo and holder != person
                for holder in interval.holders
            )
            and interval.object_id in per_item
            and interval.start < v_end and interval.end > v_start
        }
        blocked_items = [oid for oid in per_item if oid not in delegated]
        rows.append({
            **vacation,
            "items": len(per_item),
            "hours": round(sum(per_item.values()), 1),
            "delegated_items": len(set(per_item) & delegated),
            "blocked_items": len(blocked_items),
            "blocked_hours": round(sum(per_item[oid] for oid in blocked_items), 1),
            "prs": sorted(per_item)[:10],
        })
        for object_id, hours in per_item.items():
            pr = pr_meta.get(object_id)
            if pr is None:
                continue
            delegated_here = object_id in delegated
            drill.append(_pr_row(
                pr, person=person, hours=round(hours, 2),
                delegated=delegated_here, affected=not delegated_here,
                vacation_start=vacation["start"], vacation_end=vacation["end"],
            ))

    rows.sort(key=lambda row: (-row["blocked_hours"], row["person"], row["start"]))
    return {
        "available": True,
        "vacations": rows,
        "n": len(rows),
        "items": sum(row["items"] for row in rows),
        "hours": round(sum(row["hours"] for row in rows), 1),
        "blocked_items": sum(row["blocked_items"] for row in rows),
        "blocked_hours": round(sum(row["blocked_hours"] for row in rows), 1),
        "delegated_items": sum(row["delegated_items"] for row in rows),
        # prd/26 P5: every item that waited, not the ten the vacation row lists
        "rows": _drill_order(drill),
        "note": (
            "hours are the working time an item lost while it waited on the "
            "person, priced with that person's vacation ignored"
        ),
    }


def stale_prs(court: ballcourt.BallCourt, window,
              done_tickets: set[str] | None = None,
              threshold: dict | None = None,
              shared: "_CourtPass | None" = None) -> dict:
    """The stale/zombie-PR signal, priced (prd/34 §5, prd/37 §6).

    Reuses ``ballcourt.delivery_list`` so the rule and the delivery list quote
    the *same* fact: a PR is stale when it has been open longer than the
    threshold — the p85 of merged PRs' review time (prd/59's self-calibrated
    threshold) when the cohort has enough history, the old 5 business days
    otherwise — or when its ticket is already Done in Jira while the PR is open.
    The threshold's ``source`` travels with the number, so a reader can see
    whether it is calibrated or fixed. The second reason is finished work that
    was never delivered, so its whole current wait is recoverable; the first
    prices only the age past the limit.
    """
    pass_ = shared or _CourtPass(court, window)
    threshold = threshold or {}
    limit_hours = float(
        threshold.get("threshold_hours")
        or ballcourt.STALE_BUSINESS_DAYS * BUSINESS_HOURS_PER_DAY
    )
    limit_days = round(limit_hours / BUSINESS_HOURS_PER_DAY, 2)
    threshold_source = threshold.get("source") or (
        f"fixed ({ballcourt.STALE_BUSINESS_DAYS:g} business days)"
    )
    delivery = ballcourt.delivery_list(
        court, window, stale_business_days=limit_days, done_tickets=done_tickets,
    )
    rows: list[dict] = []
    for row in delivery["rows"]:
        reasons = list(row.get("stale_reasons") or ())
        ticket_done = any("Done in Jira" in reason for reason in reasons)
        age_hours = float(row.get("age_hours") or 0.0)
        waiting_hours = float(row.get("waiting_hours") or 0.0)
        age_excess = max(0.0, age_hours - limit_hours)
        impact = max(age_excess, waiting_hours) if ticket_done else age_excess
        rows.append({
            "kind": "pr",
            "object_id": row["object_id"],
            "repo": row["repo"],
            "number": row["number"],
            "id": row["id"],
            "tickets": list(row.get("tickets") or ()),
            "state": row["state"],
            "hours": round(impact, 2),
            "age_hours": round(age_hours, 2),
            "age_business_days": row.get("age_business_days"),
            "waiting_hours": round(waiting_hours, 2),
            "limit_days": limit_days,
            "ticket_done": ticket_done,
            "reasons": reasons,
            "affected": bool(row.get("stale")),
        })
    stale = [row for row in rows if row["affected"]]
    over_age = sum(1 for row in stale if row["age_business_days"] > limit_days)
    ticket_done_open = sum(1 for row in stale if row["ticket_done"])
    oldest = max((row["age_hours"] for row in stale), default=None)
    created = {
        object_id: pr["created_ts"] for object_id, pr in pass_.pr_meta().items()
    }
    stale_created = [
        created[row["object_id"]] for row in stale
        if created.get(row["object_id"]) is not None
    ]
    return {
        "available": True,
        "open_prs": len(rows),
        "stale_prs": len(stale),
        "over_age": over_age,
        "ticket_done_open": ticket_done_open,
        "limit_days": limit_days,
        "limit_hours": limit_hours,
        # prd/59: the number is not a constant any more — say where it came from.
        "threshold_source": threshold_source,
        "min_n": threshold.get("min_n"),
        "oldest_age_hours": oldest,
        # prd/55 §6: when every stale item was opened before the window, the
        # rule's cohort is outside it and a 1-week view must not present it.
        "cohort_end": iso(max(stale_created)) if stale_created else None,
        "hours": round(sum(row["hours"] for row in stale), 2),
        "rows": _drill_order(rows),
        "note": (
            f"stale = open longer than {_human_hours(limit_days * 8)} "
            "or the ticket is Done in Jira while the PR is open; hours = the "
            "age past the limit, or the current wait when the ticket is Done"
        ),
    }


#: prd/37 §6: an item waiting *only* on the sentinel past this many business
#: hours is the sentinel-tail the rule names (24 h = 3 working days).
SENTINEL_TAIL_HOURS = 24.0


def sentinel_tail(court: ballcourt.BallCourt, window,
                  threshold: dict | None = None,
                  shared: "_CourtPass | None" = None) -> dict:
    """Open items waiting **only** on the sentinel, past a stated threshold.

    ``sentinel_queue`` prices every wait the mandatory approver caused;
    this metric isolates the tail where the sentinel is the *sole* holder —
    no peer reviewer pending, no author debt — so the fix is unambiguous
    (another sentinel, or a rotation) and no reviewer is charged for it.

    prd/59: the threshold is the p85 of completed stories' review segment (the
    story-side review wait) when that cohort has enough history, the old 24 h
    otherwise; ``threshold_source`` says which.
    """
    threshold = threshold or {}
    limit = float(threshold.get("threshold_hours") or SENTINEL_TAIL_HOURS)
    threshold_source = threshold.get("source") or f"fixed ({SENTINEL_TAIL_HOURS:g} h)"
    sentinels = set(court.sentinels)
    if not sentinels:
        return {
            "available": False,
            "sentinels": [],
            "threshold_hours": limit,
            "threshold_source": threshold_source,
            "n": 0,
            "tail_items": 0,
            "hours": 0.0,
            "excess_hours": 0.0,
            "median_hours": None,
            "p90_hours": None,
            "longest_hours": None,
            "rows": [],
        }
    pass_ = shared or _CourtPass(court, window)
    pr_meta = pass_.pr_meta()
    by_pr = pass_.by_pr()
    rows: list[dict] = []
    since_values: list[datetime] = []
    for object_id, intervals in by_pr.items():
        pr = pr_meta.get(object_id)
        if pr is None or pr["closed_ts"] is not None:
            continue
        # the shared lists are the court's own order; a sort would mutate them
        intervals = sorted(intervals, key=lambda interval: interval.start)
        tail: list = []
        for interval in reversed(intervals):
            holders = [person for person in interval.person_holders]
            if (
                len(holders) == 1
                and holders[0] in sentinels
                and not interval.author_open
            ):
                tail.append(interval)
            else:
                break
        if not tail:
            continue
        person = tail[0].person_holders[0]
        hours = sum(interval.hours_for(person) for interval in tail)
        since = tail[-1].start
        since_values.append(since)
        rows.append(_pr_row(
            pr,
            person=person,
            hours=round(hours, 2),
            waiting_since=iso(since),
            threshold_hours=limit,
            affected=hours > limit,
        ))
    rows = _drill_order(rows)
    tail_rows = [row for row in rows if row["affected"]]
    waits = [row["hours"] for row in rows]
    return {
        "available": True,
        "sentinels": sorted(sentinels),
        "threshold_hours": limit,
        "threshold_source": threshold_source,
        "min_n": threshold.get("min_n"),
        "n": len(rows),
        "tail_items": len(tail_rows),
        "hours": round(sum(row["hours"] for row in tail_rows), 2),
        "excess_hours": round(
            sum(row["hours"] - limit for row in tail_rows), 2
        ),
        "median_hours": _median(waits),
        "p90_hours": _p90(waits),
        "longest_hours": round(max(waits), 2) if waits else None,
        # prd/55 §6: the tail's cohort is when the wait started; if every tail
        # item began waiting before the window, a 1-week view omits the rule.
        "cohort_end": iso(max(since_values)) if since_values else None,
        "rows": rows,
        "note": (
            "an item is in the sentinel tail when the sentinel is its only "
            "human holder (no peer reviewer pending, no author debt) and that "
            f"wait exceeds {limit:g} business hours; threshold source: "
            f"{threshold_source}"
        ),
    }


def metrics(court: ballcourt.BallCourt, threads: list[dict], window,
            sizes: dict[str, dict] | None = None,
            jira: jira_analysis.JiraData | None = None,
            caps: dict | None = None,
            implied: dict | None = None,
            aging: dict | None = None,
            shared: "_CourtPass | None" = None) -> dict:
    """Every prd/17 metric, in one deterministic pass.

    The Jira half (prd/21) is merged in under its own keys; with no Jira data in
    the store every one of those metrics is ``available: false`` with the same
    note, so "the ticket layer is missing" is a stated result rather than a
    silent zero. ``caps`` is the tenant's PR-size calibration (prd/39).

    ``implied`` is prd/62's per-step yield the policy lab's fitted model implies
    (supplied by the server); it only marks a step for a warning dot, never
    replaces a measured rate.

    One :class:`_CourtPass` is built for the window and handed to every block,
    so the interval walk, the episode runs and the per-PR facts are computed
    once per request instead of once per block (prd/73).
    """
    pass_ = shared or _CourtPass(court, window)
    done_tickets = jira_analysis.done_keys(jira) if jira is not None else set()
    # prd/59: the two stale constants are now supplied by the aging helper, so
    # the rule, the delivery list and the aging tab quote one threshold.
    aging_thresholds = aging or aging_analysis.rule_thresholds(court, jira, window)
    return {
        "time_to_first_review": time_to_first_review(court, window, shared=pass_),
        "cycle_time": cycle_time(court, window, shared=pass_),
        "flow_efficiency": flow_efficiency(court, window, shared=pass_),
        # ``cycle_time`` quotes this fit's median, so it is built once here and
        # read by that metric rather than refitted for its survival line.
        "survival": pass_.survival(),
        "reviewer_responsiveness": reviewer_responsiveness(
            court, window, shared=pass_,
        ),
        "rework_loops": rework_loops(court, window, shared=pass_),
        "rebase_waste": rebase_waste(court, window, shared=pass_),
        "comment_tax": comment_tax(court, threads, window, shared=pass_),
        "conformance": conformance(court, window, shared=pass_),
        "sentinel_queue": sentinel_queue(court, window),
        # prd/37 §6: the two rules the data wanted on top of the signals
        "sentinel_tail": sentinel_tail(
            court, window, threshold=aging_thresholds.get("sentinel_tail"),
            shared=pass_,
        ),
        "stale_prs": stale_prs(
            court, window, done_tickets,
            threshold=aging_thresholds.get("stale_prs"), shared=pass_,
        ),
        # prd/59: the threshold block itself (source strings, n, mode), so the
        # page can print where every calibrated number came from.
        "aging": aging_thresholds,
        "pr_size": pr_size(court, window, sizes, caps=caps, shared=pass_),
        "vacation_blocking": vacation_blocking(court, window),
        "stacked_cascade": stack_analysis.metrics(court, window),
        "review_cost": review_cost(court, window, shared=pass_),
        # prd/62: the cost side of every lever — per-step %C&A and its product
        # (the delivered cohort) plus the labelled stability rates next to it.
        "yield": jira_reference.first_pass_yield(
            court, jira, window, implied=implied
        ),
        "stability": jira_analysis.stability(court, jira, window),
        # prd/21: the ticket layer. Keys are distinct from the PR-level ones so
        # a reader can never confuse "merged with no approval" (conformance)
        # with "started before refinement" (jira_conformance).
        **jira_reference.metrics(court, jira, window),
    }


# --------------------------------------------------------------------------- #
# suggestion engine: one metric -> one or more rule templates
# --------------------------------------------------------------------------- #
def _suggestion(
    sid: str,
    metric: str,
    title: str,
    evidence: dict,
    suggestion: str,
    severity: str,
    impact_hours: float,
    sample: int,
    scope: dict | None = None,
) -> dict:
    impact = round(max(0.0, float(impact_hours)), 1)
    confidence = _confidence(sample)
    return {
        "id": sid,
        "metric": metric,
        "title": title,
        "evidence": evidence,
        "suggestion": suggestion,
        "severity": severity,
        "impact_hours": impact,
        "confidence": confidence,
        "impact_score": round(impact * confidence, 1),
        "sample": sample,
        "scope": scope or {"kind": "team"},
    }


def _iso_dt(value) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).replace(
            tzinfo=None
        )
    except ValueError:
        return None


def _cohort_in_window(cohort_end, window) -> bool:
    """Does a rule's cohort reach into the analysis window? (prd/55 §6)

    A sprint card describes the stories a *closed* sprint committed. At a 1-week
    timeframe, S2 closed six weeks before the window: listing "S2 delivered
    50 %" answers a question the window does not ask. A cohort that ended
    before the window starts is therefore not listed.
    """
    if window is None:
        return True
    end = _iso_dt(cohort_end)
    return end is None or end >= window[0]


def templates(
    m: dict,
    level: str = "team",
    round_hours: float = DEFAULT_ROUND_HOURS,
    bots: set[str] | None = None,
    window: tuple[datetime, datetime] | None = None,
) -> list[dict]:
    """Metric values -> concrete rules (threshold + severity + impact)."""
    bots = bots or set()
    out: list[dict] = []

    # 1. time_to_first_review — the strongest single predictor of velocity.
    tfr = m["time_to_first_review"]
    median = tfr["median_hours"]
    p90 = tfr["p90_hours"]
    if median is not None and median > TARGET_FIRST_REVIEW_HOURS:
        severity = "critical" if median >= 3 * TARGET_FIRST_REVIEW_HOURS else "warning"
        out.append(_suggestion(
            "review-sla", "time_to_first_review",
            f"Time to first review is {_human_hours(median)} (target < 24 h)",
            {
                "median_hours": median,
                "p90_hours": p90,
                "target_hours": TARGET_FIRST_REVIEW_HOURS,
                "prs": tfr["n"],
                "over_target": tfr["over_target"],
                "no_review_yet": tfr["missing"],
            },
            "Adopt a review SLA: every PR gets a first human review remark within 24 h. Triage the "
            "review queue each morning so nothing waits a full day for a first look.",
            severity, (median - TARGET_FIRST_REVIEW_HOURS) * tfr["n"], tfr["n"],
        ))
    elif p90 is not None and p90 > 2 * TARGET_FIRST_REVIEW_HOURS:
        # the median is fine but the tail is not: a cheaper, more targeted rule
        out.append(_suggestion(
            "review-tail", "time_to_first_review",
            f"The median first review meets 24 h, but the slowest 10% wait {_human_hours(p90)}",
            {
                "median_hours": median,
                "p90_hours": p90,
                "target_hours": TARGET_FIRST_REVIEW_HOURS,
                "prs": tfr["n"],
                "over_target": tfr["over_target"],
            },
            "Triage the stragglers: the median is healthy, so a daily pass over PRs older "
            "than a day removes the long tail without changing the process.",
            "info", (p90 - TARGET_FIRST_REVIEW_HOURS) * tfr["over_target"] * 0.5,
            tfr["n"],
        ))

    # 2. cycle_time / time_to_merge.
    cyc = m["cycle_time"]
    if cyc["median_hours"] is not None and cyc["median_hours"] > TARGET_CYCLE_HOURS:
        severity = "critical" if cyc["median_hours"] >= WAITING_WEEK_HOURS else "warning"
        out.append(_suggestion(
            "cycle-time", "cycle_time",
            f"Cycle time is {_human_hours(cyc['median_hours'])} median "
            f"(target < {_human_hours(TARGET_CYCLE_HOURS)})",
            {
                "median_hours": cyc["median_hours"],
                "p90_hours": cyc["p90_hours"],
                "target_hours": TARGET_CYCLE_HOURS,
                "merged_prs": cyc["n"],
                "over_target": cyc["over_target"],
                # product review #5: the median is over merged PRs only
                "cohort_prs": cyc["cohort"],
                "open_censored_prs": cyc["censored"]["open"],
                "open_censored_over_target": cyc["censored"]["open_over_target"],
                "censoring": (
                    "merged-only; open PRs are right-censored — metrics.survival "
                    "is the Kaplan–Meier estimate over the full cohort"
                ),
                "survival_median_hours": cyc["survival_median_hours"],
            },
            "Cap work in progress and split large PRs: a PR that opens and merges inside "
            "72 h stops review and rebase waits from compounding.",
            severity, (cyc["median_hours"] - TARGET_CYCLE_HOURS) * cyc["n"], cyc["n"],
        ))

    # 2b. flow_efficiency — the waiting-time decomposition's headline (prd/05).
    fe = m["flow_efficiency"]
    process_efficiency = fe["aggregate_efficiency"]
    if (
        fe["available"]
        and process_efficiency is not None
        and process_efficiency < TARGET_FLOW_EFFICIENCY
    ):
        percent = round(process_efficiency * 100)
        waiting_percent = 100 - percent
        severity = (
            "critical" if process_efficiency < CRITICAL_FLOW_EFFICIENCY else "warning"
        )
        bucket, entry = max(
            fe["waiting_breakdown"].items(), key=lambda item: (item[1]["hours"], item[0])
        )
        bucket_label = {
            "review": "the review queue",
            "ci": "CI",
            "waiting": "an idle author",
            "unobserved": "the unobserved tail",
            "closed": "the close tail",
        }.get(bucket, bucket)
        excess = sum(
            max(
                0.0,
                row["waiting_hours"]
                - row["elapsed_hours"] * (1 - TARGET_FLOW_EFFICIENCY),
            )
            for row in fe["prs"]
            if row["elapsed_hours"] > 0
        )
        median_percent = round((fe["median_efficiency"] or 0.0) * 100)
        # When the median PR is efficient but the process is not, the gap is the
        # long PRs — worth saying, because it changes which fix to pick.
        gap = (
            f" The median PR is at {median_percent}%, so the gap to the process "
            "number is the long PRs: split or close those first."
            if fe["median_efficiency"] is not None
            and fe["median_efficiency"] >= TARGET_FLOW_EFFICIENCY
            else ""
        )
        out.append(_suggestion(
            "flow-efficiency", "flow_efficiency",
            f"Flow efficiency is {percent}% — the process spends {waiting_percent}% "
            "of cycle time waiting",
            {
                "aggregate_efficiency": process_efficiency,
                "median_efficiency": fe["median_efficiency"],
                "waiting_share": round(1 - process_efficiency, 2),
                "median_elapsed_hours": fe["median_elapsed_hours"],
                "median_waiting_hours": fe["median_waiting_hours"],
                "largest_waiting_bucket": bucket_label,
                "largest_waiting_share": entry["share"],
                "prs": fe["n"],
                "target_efficiency": TARGET_FLOW_EFFICIENCY,
                "touch_hours_per_touch": TOUCH_HOURS,
            },
            f"Only {percent}% of a PR's life is hands-on time and {waiting_percent}% "
            f"is queue, mostly {bucket_label}. Shrink the queue rather than speeding "
            "up the work: a first-response SLA, smaller PRs, and a daily review block "
            f"move flow efficiency more than asking people to type faster.{gap}",
            severity, excess, fe["n"],
        ))

    # 2c. survival / time-to-merge — the censoring-aware estimate (prd/05, goal 7).
    sv = m["survival"]
    if sv["median_hours"] is not None and sv["median_hours"] > TARGET_CYCLE_HOURS:
        severity = "critical" if sv["median_hours"] >= WAITING_WEEK_HOURS else "warning"
        out.append(_suggestion(
            "time-to-merge", "survival",
            f"Time to merge is {_human_hours(sv['median_hours'])} median with open "
            f"and declined PRs censored in (target < {_human_hours(TARGET_CYCLE_HOURS)})",
            {
                "survival_median_hours": sv["median_hours"],
                "merged_only_median_hours": sv["merged_only_median_hours"],
                "open_censored_prs": sv["censored"]["open"],
                "declined_censored_prs": sv["censored"]["declined"],
                "cohort_prs": sv["cohort"],
                "merged_prs": sv["events"],
                "p25_hours": sv["quantiles"]["p25"],
                "p75_hours": sv["quantiles"]["p75"],
                "target_hours": TARGET_CYCLE_HOURS,
                "estimator": sv["estimator"],
            },
            "Plan against the survival estimate, not the merged-only median: the PRs "
            "that linger are exactly the ones a merged-only number cannot see. Close, "
            "split, or decline the ones that sit open, and treat 'still open after "
            "3 days' as a queue rather than as work in progress.",
            severity, (sv["median_hours"] - TARGET_CYCLE_HOURS) * sv["n"], sv["n"],
        ))

    # 2d. cycle-time-censoring — a merged-only median that hides the open tail
    # (product review #5). Fires only when the headline number *looks* healthy
    # while the censored population is already past the target.
    if (
        sv["censored"]["open_over_target"] > 0
        and sv["merged_only_median_hours"] is not None
        and sv["merged_only_median_hours"] <= TARGET_CYCLE_HOURS
    ):
        over = sv["censored"]["open_over_target"]
        oldest = sv["censored"]["oldest_open_age_hours"]
        severity = (
            "critical"
            if oldest is not None and oldest >= 3 * TARGET_CYCLE_HOURS
            else "warning"
        )
        out.append(_suggestion(
            "cycle-time-censoring", "survival",
            f"The merged-only median "
            f"({_human_hours(sv['merged_only_median_hours'])}) meets "
            f"{_human_hours(TARGET_CYCLE_HOURS)}, but "
            f"{_count(over, 'open PR')} already waited past it",
            {
                "merged_only_median_hours": sv["merged_only_median_hours"],
                "survival_median_hours": sv["median_hours"],
                "open_censored_prs": sv["censored"]["open"],
                "open_over_target": over,
                "oldest_open_age_hours": oldest,
                "cohort_prs": sv["cohort"],
                "target_hours": TARGET_CYCLE_HOURS,
                "estimator": sv["estimator"],
            },
            "Do not read the merged-only median as the team's cycle time: a PR that "
            "has not merged cannot enter it, so the items that linger are invisible. "
            "Close, split, or decline the open PRs past the target — an open PR is a "
            "wait with no end yet — and track time-to-merge with the survival estimate.",
            severity, sv["censored"]["open_excess_hours"], max(1, sv["censored"]["open"]),
        ))

    # 3. reviewer_responsiveness — pseudonyms only, team or person granularity.
    resp = m["reviewer_responsiveness"]
    if level == "person":
        for person in resp["people"]:
            if not person["flagged"] or person["person"] in bots:
                continue
            review_median = person["review_median_hours"]
            author_median = person["author_median_hours"]
            severity = "critical" if review_median >= 3 * TARGET_FIRST_REVIEW_HOURS else "warning"
            out.append(_suggestion(
                f"reviewer-{person['person']}", "reviewer_responsiveness",
                f"Review waits on {person['person']} run {_human_hours(review_median)} "
                f"vs {_human_hours(author_median)} on their own PRs",
                {
                    "person": person["person"],
                    "review_median_hours": review_median,
                    "review_intervals": person["review_n"],
                    "author_median_hours": author_median,
                    "author_intervals": person["author_n"],
                    "target_hours": TARGET_FIRST_REVIEW_HOURS,
                },
                f"Give {person['person']} a review block before new work: their own PRs "
                f"cycle in {_human_hours(author_median)}, while items wait "
                f"{_human_hours(review_median)} for their first look. Review before "
                "starting, not after finishing.",
                severity, (review_median - TARGET_FIRST_REVIEW_HOURS) * person["review_n"],
                person["review_n"],
                scope={"kind": "person", "person": person["person"]},
            ))
    else:
        flagged = [
            p for p in resp["people"] if p["flagged"] and p["person"] not in bots
        ]
        if len(flagged) >= 2 and resp["review_n"]:
            worst = max(flagged, key=lambda p: (p["review_median_hours"], p["person"]))
            fastest = min(
                (
                    p for p in resp["people"]
                    if p["review_median_hours"] is not None and p["person"] not in bots
                ),
                key=lambda p: (p["review_median_hours"], p["person"]),
            )
            excess = sum(
                (p["review_median_hours"] - TARGET_FIRST_REVIEW_HOURS) * p["review_n"]
                for p in flagged
            )
            out.append(_suggestion(
                "reviewer-spread", "reviewer_responsiveness",
                f"{len(flagged)} reviewers hold review waits above 24 h "
                f"(worst {_human_hours(worst['review_median_hours'])})",
                {
                    "flagged_reviewers": len(flagged),
                    "reviewers": resp["reviewers"],
                    "worst_median_hours": worst["review_median_hours"],
                    "fastest_median_hours": fastest["review_median_hours"],
                    "spread_hours": resp["spread_hours"],
                    "review_intervals": resp["review_n"],
                    "target_hours": TARGET_FIRST_REVIEW_HOURS,
                },
                "Balance the reviewer roster and give the slowest queues a daily review "
                "block: review latency is concentrated in a few people, so rotating the "
                "roster moves it more than asking everyone to review faster.",
                "warning", excess, resp["review_n"],
            ))

    # 4. rework_loops — the review-round cap (prd/43 §1).
    # This is the lever the data supports most strongly: the QA measured
    # r ≈ 0.6 between rounds and cycle, and the lab's 2-round preset is its
    # best result. It fires on excess rounds (the measured saving) or on a
    # strong correlation (the lever is real even when no PR breached 3 yet).
    rw = m["rework_loops"]
    correlation = rw.get("rounds_cycle_correlation")
    correlation_n = rw.get("rounds_cycle_n") or 0
    lever = (
        correlation is not None and correlation >= 0.4 and correlation_n >= 5
    )
    if rw["excess_rounds"] > 0 or lever:
        slope = rw.get("rounds_cycle_slope_hours")
        # the marginal slope is a better price than cycle ÷ rounds only when the
        # correlation says the slope is real; otherwise use the stated cost.
        measured_slope = (
            slope if slope is not None and slope > 0
            and correlation is not None and correlation >= 0.3 else None
        )
        hours_per_round = measured_slope if measured_slope is not None else round_hours
        if correlation is not None and correlation_n >= 5:
            title = (
                f"Review rounds track cycle time (r = {correlation:.2f}) — "
                f"cap them at {REVIEW_ROUND_CAP_TARGET}"
            )
        else:
            title = (
                f"Review loops run to {round(rw['p90_rounds'] or 0)} rounds at p90 "
                f"(target {REVIEW_ROUND_CAP_TARGET} max)"
            )
        evidence = (
            f" Each extra round adds ≈{_human_hours(hours_per_round)} of cycle "
            f"in this store (r = {correlation:.2f} over {correlation_n} merged "
            "PRs). That is a correlation, not a proven cause — rounds and cycle "
            "co-vary by construction, so treat the cap as the lever the data "
            "supports rather than a measured one."
            if correlation is not None and correlation_n >= 3 else ""
        )
        out.append(_suggestion(
            "round-cap", "rework_loops",
            title,
            {
                "prs": rw["n"],
                # prd/55 §3: the card states the basis of the median. The
                # merged median is the cohort r/slope use; the all-PR median is
                # shown beside it rather than silently replacing it.
                "median_rounds_merged": rw.get("median_rounds_merged"),
                "median_rounds_all": rw.get("median_rounds_all"),
                "p90_rounds": rw["p90_rounds"],
                "prs_over_target": rw["prs_over_target"],
                "excess_rounds": rw["excess_rounds"],
                # prd/46 §3: the cap the rule recommends is the lab's best
                # scenario (2), not the conformance threshold (3).
                "round_cap": REVIEW_ROUND_CAP_TARGET,
                "hours_per_extra_round": (
                    hours_per_round if correlation is not None else None
                ),
                # prd/43 §1: the correlation the cap is ranked on
                "rounds_cycle_correlation": correlation,
                "rounds_cycle_n": correlation_n,
                # prd/63 V-A10: "measured lever" claimed a cause. The rounds ↔
                # cycle relationship is a correlation (co-varying by
                # construction); the card says so in words and in a chip.
                "relationship": "correlation",
            },
            f"Cap review rounds at {REVIEW_ROUND_CAP_TARGET}: if a PR needs one more "
            "round, the owner and reviewer agree the remaining blockers in one "
            f"pass instead of another comment round.{evidence}",
            "warning", rw["excess_rounds"] * hours_per_round, rw["n"],
        ))

    # 5. rebase_waste.
    rb = m["rebase_waste"]
    if rb["lost_on_pure_rebase"] > 0:
        lost = rb["lost_on_pure_rebase"]
        share = rb["share_pure_rebase"]
        severity = "critical" if lost >= 5 or share >= 0.5 else "warning"
        out.append(_suggestion(
            "rebase-waste", "rebase_waste",
            f"{lost} approval{'s' if lost != 1 else ''} lost on pure rebases",
            {
                "approvals_lost": lost,
                "unapprovals": rb["n"],
                "share_of_unapprovals": share,
                "rebase_conflict_lost": rb["lost_on_rebase_conflict"],
                "prs_affected": rb["prs_affected"],
                "hours_per_round": round_hours,
            },
            "Don't rebase approved PRs unless the target moved in a conflicting file; tie "
            "auto-unapprove to a content change (patch-id), not to any push.",
            severity, lost * round_hours, rb["prs"],
        ))

    # 5b. stacked_cascade (prd/22) — the rebase cost a stack walks up. A rule
    # needs priced hours: rebases whose review round never finished are reported
    # by the metric (unfinished_rounds) but cannot carry an impact estimate.
    sc = m["stacked_cascade"]
    if sc["available"] and sc["re_review_hours"] > 0:
        rebases = sc["cascaded_rebases"]
        hours = sc["re_review_hours"]
        severity = (
            "critical" if hours >= 3 * round_hours
            else ("warning" if hours >= round_hours else "info")
        )
        critical = sc["critical_path"]
        deepest = sc["depth"]["max"]
        out.append(_suggestion(
            "stacked-cascade", "stacked_cascade",
            f"{_count(sc['stacked_prs'], 'stacked PR')}; a lower-PR update triggered "
            f"{_count(rebases, 'rebase')} and {_human_hours(hours)} of re-review up-stack",
            {
                "stacked_prs": sc["stacked_prs"],
                "stacks": sc["stacks"],
                "triggers": sc["triggers"],
                "rebases": rebases,
                "re_review_hours": hours,
                "depth_median": sc["depth"]["median"],
                "depth_max": deepest,
                "critical_path_hours": critical["hours"],
                "unfinished_rounds": sc["unfinished_rounds"],
                "hours_per_round": round_hours,
            },
            "Merge stacks bottom-up: land the bottom PR first and retarget or rebase the "
            "ones above it in the same pass, and cap stack depth at "
            f"{stack_analysis.MAX_STACK_DEPTH}. Every update to a "
            "lower PR reopens review on everything above it, so a tall stack turns one "
            "merge into a chain of rebases and re-reviews.",
            severity, hours, sc["stacked_prs"] or sc["triggers"],
        ))

    # 6. comment_tax.
    ct = m["comment_tax"]
    if ct["available"] and ct["wasted"] >= 3 and ct["wasted_share"] >= 0.1:
        share = ct["wasted_share"]
        severity = "critical" if ct["wasted"] >= 5 and share >= 0.3 else "warning"
        top_type = max(ct["by_type"].items(), key=lambda item: (item[1]["wasted"], item[0]))[0]
        out.append(_suggestion(
            "comment-tax", "comment_tax",
            f"{round(share * 100)}% of review threads were rejected or walked back",
            {
                "threads": ct["classified"],
                "wasted": ct["wasted"],
                "share": share,
                "rejected": ct["rejected"],
                "walked_back": ct["walked_back"],
                "top_type": top_type,
                "hours_per_round": round_hours,
            },
            "Move nits and out-of-scope comments to the ticket and settle questions in "
            "refinement: a rejected or walked-back thread costs a full review round for "
            "no change.",
            severity, ct["wasted"] * round_hours, ct["classified"],
        ))

    # 7. conformance.
    cf = m["conformance"]
    if cf["merged_without_approval"] > 0:
        out.append(_suggestion(
            "conformance-unapproved", "conformance",
            f"{_count(cf['merged_without_approval'], 'PR')} merged with no approval",
            {
                "merged": cf["merged"],
                "merged_without_approval": cf["merged_without_approval"],
                "prs": cf["n"],
                "hours_per_round": round_hours,
            },
            "Enforce the +1 rule in branch permissions: no merge without an approving "
            "review, hotfixes included. A follow-up review is fine; a missing one is not.",
            "critical", cf["merged_without_approval"] * round_hours,
            max(cf["merged"], 1),
        ))
    if cf["prs_over_max_rounds"] > 0:
        out.append(_suggestion(
            "conformance-rounds", "conformance",
            f"{_count(cf['prs_over_max_rounds'], 'PR')} ran past {cf['max_rounds']} review rounds",
            {
                "prs": cf["n"],
                "prs_over_max_rounds": cf["prs_over_max_rounds"],
                "max_rounds": cf["max_rounds"],
                "excess_rounds": cf["excess_rounds"],
                "hours_per_round": round_hours,
            },
            f"Escalate after {cf['max_rounds']} rounds: the owner and reviewer agree the "
            "remaining blockers in one pass instead of another comment round.",
            "warning", cf["excess_rounds"] * round_hours, cf["n"],
        ))

    # 7b. stale_prs (prd/34 §5 signal, prd/37 §6 rule) — zombie PRs.
    # The delivery list already flags them; this is the ranked "what to change"
    # version, priced by the age past the limit (or the whole wait when the
    # ticket is already Done and only the merge is missing).
    sp = m["stale_prs"]
    if sp["stale_prs"] > 0 and _cohort_in_window(sp.get("cohort_end"), window):
        oldest = sp["oldest_age_hours"] or 0.0
        severity = (
            "critical"
            if sp["ticket_done_open"] > 0 or oldest >= 2 * sp["limit_hours"]
            else "warning"
        )
        reasons = []
        if sp["over_age"]:
            reasons.append(
                f"{sp['over_age']} open past "
                f"{_human_hours(sp['limit_days'] * BUSINESS_HOURS_PER_DAY)}"
            )
        if sp["ticket_done_open"]:
            reasons.append(f"{sp['ticket_done_open']} with the ticket already Done")
        examples = ", ".join(
            # prd/42 P8: every example is ticket-first, so the evidence can
            # link to #ticket/KEY like every other view.
            (
                f"{row['tickets'][-1]} {row['id']}"
                if row.get("tickets") else row["id"]
            )
            for row in sp["rows"] if row["affected"]
        )
        out.append(_suggestion(
            "stale-prs", "stale_prs",
            f"{_count(sp['stale_prs'], 'stale PR')} — " + " and ".join(reasons),
            {
                "stale_prs": sp["stale_prs"],
                "open_prs": sp["open_prs"],
                "over_age": sp["over_age"],
                "ticket_done_open": sp["ticket_done_open"],
                "limit_days": sp["limit_days"],
                "limit_hours": sp["limit_hours"],
                # prd/59: the threshold's provenance is part of the evidence —
                # "a stale PR" means nothing without the value and its cohort.
                "threshold_source": sp.get("threshold_source"),
                "oldest_age_hours": oldest,
                "recoverable_hours": sp["hours"],
                # prd/63 V-B: stale PRs are a live state; `1w` does not window
                # them, and the card says so rather than looking inconsistent.
                "live_state": True,
                "examples": examples,
            },
            "Close, land, or decline stale PRs in the weekly review: a PR open "
            "longer than a working week is a wait with no end, and one whose "
            "ticket is already Done is finished work the team cannot deliver or "
            "count. Both cost cycle time every day they stay open.",
            severity, sp["hours"], max(sp["stale_prs"], 1),
        ))

    # 8. sentinel_queue — only when role data exists.
    sq = m["sentinel_queue"]
    if sq["available"] and sq["median_hours"] is not None and sq["median_hours"] > TARGET_FIRST_REVIEW_HOURS:
        severity = "critical" if sq["median_hours"] >= 3 * TARGET_FIRST_REVIEW_HOURS else "warning"
        out.append(_suggestion(
            "sentinel-queue", "sentinel_queue",
            f"The mandatory-approval queue waits {_human_hours(sq['median_hours'])} median",
            {
                "sentinels": len(sq["sentinels"]),
                "waits": sq["n"],
                "median_hours": sq["median_hours"],
                "p90_hours": sq["p90_hours"],
                "target_hours": TARGET_FIRST_REVIEW_HOURS,
                # prd/46 §2: the canonical clock, named on the card, and the
                # current wait it does NOT measure.
                "clock": "last peer answer → first response",
                "never_open": sq.get("never"),
            },
            "Rotate or add sentinels: the mandatory approval is the longest single wait, "
            "so one more sentinel shortens the tail of every PR that needs one.",
            severity, (sq["median_hours"] - TARGET_FIRST_REVIEW_HOURS) * sq["n"], sq["n"],
        ))

    # 8b. sentinel_tail (prd/37 §6) — the items waiting *only* on the sentinel.
    # The queue rule prices the median; this one names the stuck tail where the
    # sentinel is the sole holder, so the fix (another sentinel / a rotation)
    # cannot be confused with "review is slow".
    st = m["sentinel_tail"]
    if st["available"] and st["tail_items"] > 0 and _cohort_in_window(
        st.get("cohort_end"), window
    ):
        longest = st["longest_hours"] or 0.0
        severity = (
            "critical" if longest >= 3 * st["threshold_hours"] else "warning"
        )
        names = ", ".join(st["sentinels"])
        out.append(_suggestion(
            "sentinel-tail", "sentinel_tail",
            f"{_count(st['tail_items'], 'item')} waiting only on "
            f"{names} for up to {_human_hours(longest)} (threshold "
            f"{_human_hours(st['threshold_hours'])})",
            {
                "sentinels": len(st["sentinels"]),
                "tail_items": st["tail_items"],
                "open_items_waiting_on_a_sentinel": st["n"],
                "hours": st["hours"],
                "excess_hours": st["excess_hours"],
                "median_hours": st["median_hours"],
                "longest_hours": longest,
                "threshold_hours": st["threshold_hours"],
                "threshold_source": st.get("threshold_source"),
                "person": names,
                # prd/46 §2: this is a *current* wait, not the response clock.
                "clock": "current wait on the sentinel, not their response time",
                # prd/63 V-B: a live-state card describes the snapshot, not
                # the chosen timeframe; the badge says so.
                "live_state": True,
                # prd/42 P8: ticket keys, not bare PR ids, so the rule's
                # examples are links like every other view's.
                "examples": ", ".join(
                    (
                        f"{row['tickets'][-1]} {row['id']}"
                        if row.get("tickets") else row["id"]
                    )
                    for row in st["rows"] if row["affected"]
                ),
            },
            "Add a second sentinel or a rotation: these items have no other "
            "holder, so nobody else can move them. A mandatory approval that "
            "sits on one person past a day of work is capacity, not latency — "
            "another approver shortens every one of them at once.",
            severity, st["excess_hours"], st["tail_items"],
            scope={"kind": "role", "role": "sentinel"},
        ))

    # 9. pr_size — commits (+ diff size when captured) vs review latency.
    # The effect is measured on *first-review latency*, not review rounds: rounds
    # count pushes, and pushes add commits, so "large PRs bounce more" would be
    # partly circular. Rounds stay in the metric as context, never as the rule.
    ps = m["pr_size"]
    if ps["large_prs"] >= 2 and ps["small_prs"] >= 2:
        large_latency = ps["large_median_first_review_hours"]
        small_latency = ps["small_median_first_review_hours"]
        if (
            large_latency is not None and small_latency is not None
            and large_latency > small_latency
        ):
            impact = (large_latency - small_latency) * ps["large_prs"]
            if impact > 0:
                pending = ps["diff_size"]["pending"]
                # prd/63 regression: "PRs over 1 commits" at cap 1.
                cap = (
                    f"{ps['commits_cap']} commit{'s' if ps['commits_cap'] != 1 else ''}"
                    if pending
                    else f"{ps['lines_cap']} changed lines or "
                    f"{ps['commits_cap']} commit{'s' if ps['commits_cap'] != 1 else ''}"
                )
                title = (
                    f"PRs over {cap} get first reviews in "
                    f"{_human_hours(large_latency)} vs {_human_hours(small_latency)} "
                    "for smaller ones"
                )
                severity = (
                    "critical"
                    if small_latency > 0 and large_latency >= 3 * small_latency
                    and ps["large_prs"] >= 3
                    else "warning"
                )
                suggestion = (
                    f"Adopt a PR size cap: split work so a PR stays under "
                    f"{ps['commits_cap']} commit{'s' if ps['commits_cap'] != 1 else ''}"
                    + ("" if pending else f" and {ps['lines_cap']} changed lines")
                    + ". Large PRs wait longer for a first review; a smaller diff is "
                    "easier to pick up and finish."
                    + (
                        " Diff size is not captured yet, so the cap is on commits for now."
                        if pending else ""
                    )
                )
                out.append(_suggestion(
                    "pr-size", "pr_size", title,
                    {
                        "commits_cap": ps["commits_cap"],
                        "lines_cap": ps["lines_cap"],
                        "large_prs": ps["large_prs"],
                        "small_prs": ps["small_prs"],
                        "large_median_first_review_hours": large_latency,
                        "small_median_first_review_hours": small_latency,
                        "large_median_rounds": ps["large_median_rounds"],
                        "small_median_rounds": ps["small_median_rounds"],
                        "median_commits": ps["commits"]["median"],
                        "p90_commits": ps["commits"]["p90"],
                        "diff_size_pending": pending,
                        "hours_per_round": round_hours,
                    },
                    suggestion, severity, impact, ps["large_prs"],
                ))

    # 10. vacation_blocking — the "someone goes on vacation and things block"
    # pattern (prd/19). A vacation is a person fact, so the team-level rule
    # aggregates periods without naming anyone; the person level names the
    # pseudonym it already has in scope.
    vb = m["vacation_blocking"]
    if vb["available"] and vb["blocked_items"] > 0:
        if level == "person":
            for vacation in vb["vacations"]:
                if vacation["blocked_items"] <= 0 or vacation["person"] in bots:
                    continue
                severity = (
                    "critical"
                    if vacation["blocked_hours"] >= 40 or vacation["blocked_items"] >= 5
                    else "warning"
                )
                out.append(_suggestion(
                    f"vacation-{vacation['person']}-{vacation['start']}",
                    "vacation_blocking",
                    f"{vacation['person']} on vacation {vacation['start']} → "
                    f"{vacation['end']}: {vacation['blocked_items']} "
                    f"item{'s' if vacation['blocked_items'] != 1 else ''} waited "
                    f"{_human_hours(vacation['blocked_hours'])} with no delegation",
                    {
                        "person": vacation["person"],
                        "start": vacation["start"],
                        "end": vacation["end"],
                        "business_days": vacation["business_days"],
                        "items": vacation["items"],
                        "blocked_items": vacation["blocked_items"],
                        "blocked_hours": vacation["blocked_hours"],
                        "delegated_items": vacation["delegated_items"],
                    },
                    f"Name a delegate before {vacation['person']} goes away: hand open "
                    "review requests to a backup reviewer on the last working day, and "
                    "add the backup to the PR's reviewers so the ball moves while they "
                    "are on vacation.",
                    severity, vacation["blocked_hours"], vacation["items"],
                    scope={"kind": "person", "person": vacation["person"]},
                ))
        else:
            worst = max(
                (v for v in vb["vacations"] if v["blocked_items"] > 0),
                key=lambda v: (v["blocked_hours"], v["person"]),
            )
            severity = (
                "critical"
                if vb["blocked_hours"] >= 40 or vb["blocked_items"] >= 5
                else "warning"
            )
            out.append(_suggestion(
                "vacation-blocking", "vacation_blocking",
                f"{vb['blocked_items']} items waited "
                f"{_human_hours(vb['blocked_hours'])} on someone on vacation "
                "with no delegation",
                {
                    "vacations": vb["n"],
                    "blocked_items": vb["blocked_items"],
                    "blocked_hours": vb["blocked_hours"],
                    "delegated_items": vb["delegated_items"],
                    "worst_business_days": worst["business_days"],
                    "worst_blocked_hours": worst["blocked_hours"],
                    "worst_blocked_items": worst["blocked_items"],
                },
                "Make delegation part of taking leave: before a vacation, hand open "
                "review requests to a named backup and add them to the PR's reviewers. "
                "An item whose ball sits with someone who is away waits for their "
                "return, not for a decision.",
                severity, vb["blocked_hours"], vb["blocked_items"],
            ))

    # ----------------------------------------------------------------------- #
    # 11-15. the Jira layer (prd/21) — the ticket half of the flow
    # ----------------------------------------------------------------------- #
    # 11. waiting_time_decomposition — where the ticket's time goes.
    wtd = m["waiting_time_decomposition"]
    if wtd["available"] and wtd["largest_share"] >= SEGMENT_SHARE_TARGET:
        segment = wtd["largest"]
        hours = wtd["largest_hours"]
        share = wtd["largest_share"]
        percent = round(share * 100)
        severity = "critical" if share >= SEGMENT_SHARE_CRITICAL else "warning"
        advice = SEGMENT_ADVICE.get(segment, "Shrink the biggest queue.")
        per_story = wtd.get("largest_per_story_hours")
        per_story_text = (
            f"The median story waits {_human_hours(per_story)} in the "
            f"{wtd['largest_label']} segment"
            if per_story is not None
            else f"The largest wait is {_human_hours(hours)} in the "
                 f"{wtd['largest_label']} segment"
        )
        # prd/41 B4(a): the top two segments are often within a point. Say it,
        # so "fix that phase first" is not a ranking the data cannot support.
        tie_note = ""
        if wtd.get("tied") and wtd.get("runner_up_label"):
            tie_note = (
                f" {wtd['largest_label']} and {wtd['runner_up_label']} are "
                f"statistically tied ({share * 100:.1f}% vs "
                f"{(wtd.get('runner_up_share') or 0.0) * 100:.1f}%, within "
                f"{wtd.get('tie_threshold_points', 1):g} point): treat them as "
                "one problem, not as a first and a second."
            )
        # prd/41 B4(c): the segment is not all review — the part with no PR open
        # is a missing PR, and the rule must not fold it into "review rounds".
        segment_entry = wtd["segments"][segment]
        no_pr_hours = segment_entry.get("no_pr_open_hours") or 0.0
        no_pr_share = segment_entry.get("no_pr_open_share") or 0.0
        gap_note = ""
        if no_pr_hours > 0:
            gap_note = (
                f" {_human_hours(no_pr_hours)} of it ({round(no_pr_share * 100)}%) "
                "had no PR open at all — that is a missing PR, not a review round."
            )
        closing = (
            "Fix both together — the ranking between them is inside the noise."
            if tie_note else
            "Fix that phase first: it is the cheapest hour to remove, because "
            "nothing is being worked on during it."
        )
        out.append(_suggestion(
            "jira-waiting-time", "waiting_time_decomposition",
            f"The team spends {percent}% of ticket cycle time in the "
            f"{wtd['largest_label']} segment"
            + (f" (tied with {wtd['runner_up_label']})" if tie_note else ""),
            {
                "segment": wtd["largest_label"],
                # prd/26 P5: the drill-down needs the segment key, not just the
                # label, to pick the column out of metrics…rows[].segments
                "segment_key": wtd["largest"],
                # the cohort total is an aggregate; the per-story figure is a
                # statistic over stories (concepts.md §6). Both are labelled.
                "segment_hours": hours,
                "per_story_hours": per_story,
                "per_story_basis": wtd.get("largest_per_story_basis"),
                "share": share,
                "cycle_hours": wtd["total_hours"],
                "stories": wtd["stories_decomposed"],
                "flow_efficiency": wtd["largest_efficiency"],
                "no_pr_open_hours": no_pr_hours,
                "no_pr_open_share": no_pr_share,
                "runner_up": wtd.get("runner_up_label"),
                "runner_up_share": wtd.get("runner_up_share"),
                "tied": bool(wtd.get("tied")),
                "tie_points": wtd.get("tie_points"),
                # prd/41 B4(b): the at-stake figure is half the segment, an
                # assumption — never a measured saving.
                "impact_basis": (
                    "assumption: half the largest segment's hours — not a "
                    "measured saving"
                ),
                "impact_assumed": True,
                "examples": ", ".join(wtd.get("largest_examples") or []),
            },
            f"{advice} {per_story_text}, {percent}% of the measured ticket "
            f"cycle.{gap_note}{tie_note} {closing}",
            severity, hours / 2.0, wtd["stories_decomposed"],
        ))

    # 12. carry_over — "the sprint plan isn't honest".
    co = m["carry_over"]
    if (
        co["available"]
        and co["carried_over"] > 0
        and (co["share"] >= CARRY_OVER_SHARE_TARGET or co["carried_over"] >= 3)
    ):
        carried = co["carried_over"]
        severity = (
            "critical" if co["share"] >= 0.25 or carried >= 5 else "warning"
        )
        # prd/41 B8 + prd/67 W-05: this rule counts the stories created in the
        # chosen timeframe; the sprint lens counts every story in the store. The
        # old title ("7 stories committed but not done by their sprint's close")
        # was correct for the window and read as a store total, so the title now
        # names the window's sprint count and the evidence states the store's
        # scope beside it. Neither the count nor the threshold changes.
        cohort_window = co.get("window") or {}
        days = cohort_window.get("days")
        window_sprints = co.get("window_sprints") or 0
        store_carried = co.get("store_carried_over")
        store_sprints = co.get("store_sprints")
        if days is not None and window_sprints:
            scope_subject = (
                f"the {window_sprints} sprint"
                f"{'s' if window_sprints != 1 else ''} closed in this "
                f"{days}-day window"
            )
        elif days is not None:
            scope_subject = f"this {days}-day window"
        else:
            scope_subject = "the sprints"
        store_fact = (
            f" The whole store carries {store_carried} across {store_sprints} "
            f"closed sprint{'s' if store_sprints != 1 else ''}; this count is "
            "only the window's cohort."
            if store_carried is not None and store_sprints is not None else ""
        )
        out.append(_suggestion(
            "jira-carry-over", "carry_over",
            f"{carried} of {co['stories_in_a_sprint']} stor"
            f"{'y' if co['stories_in_a_sprint'] == 1 else 'ies'} committed in "
            f"{scope_subject} {'was' if carried == 1 else 'were'} not done by "
            f"{'its' if window_sprints == 1 else 'their'} close",
            {
                "carried_over": carried,
                # prd/67 W-05: the window's story and sprint counts, then the
                # store's, side by side so one cannot stand for the other.
                "stories_in_a_sprint": co["stories_in_a_sprint"],
                "window_sprints": window_sprints,
                "store_carried_over": store_carried,
                "store_sprints": store_sprints,
                "late": co["late"],
                "never": co["never"],
                "share": co["share"],
                "sprints": co["sprints_involved"],
                "late_hours": co["late_hours"],
                "wait_hours": co["wait_hours"],
                "median_wait_hours": co["median_wait_hours"],
                "target_share": co["target_share"],
                # prd/41 B8: the window this count is filtered to
                "window_days": days,
                "window_start": cohort_window.get("start"),
                "window_end": cohort_window.get("end"),
                # prd/25: ticket keys in evidence are doorways to the detail page
                "examples": ", ".join(row["key"] for row in co["rows"][:5]),
            },
            "Plan from a refined backlog and finish what you commit: a story "
            "that misses its sprint's close is late (it still cost the slip) "
            "or still open (it takes capacity from the next plan). Split the "
            "story until it fits one sprint, and leave it in the backlog until "
            "it does — a carry-over is a commitment the team already knew it "
            "would break."
            + (f" This count is the stories created in the {days}-day window; "
               "the sprint lens counts every story in the store, so it can be "
               "larger." if days is not None else "")
            + store_fact,
            severity, co["late_hours"], co["stories_in_a_sprint"] or carried,
        ))

    # 13. point_churn — the estimate moved after the work started.
    pc = m["point_churn"]
    rc = m["refinement_cost"]
    # prd/64 F-03: a store with no measured `created → ready` span now reports
    # ``hours: None`` instead of a fabricated 1 h. A rule may still fire (the
    # churn/conformance facts are independent), but it cannot price its cost on
    # a missing number — 0 h is the honest weight for "the refinement cost is
    # not measurable", and the evidence chip stays ``—``.
    ref_hours = rc["hours"] or 0.0
    if (
        pc["churned"] > 0
        and (pc["share"] >= POINT_CHURN_SHARE_TARGET or pc["churned"] >= 3)
    ):
        churned = pc["churned"]
        severity = "critical" if pc["share"] >= 0.25 else "warning"
        out.append(_suggestion(
            "jira-point-churn", "point_churn",
            f"{churned} stor{'y' if churned == 1 else 'ies'} re-pointed after "
            "work started",
            {
                "churned": churned,
                "stories_pointed": pc["stories_pointed"],
                "share": pc["share"],
                "repoint_events": pc["churned_events"],
                "hours_per_refinement": rc["hours"],
                "refinement_basis": rc["basis"],
                "examples": ", ".join(row["key"] for row in pc["rows"][:5]),
            },
            "Settle the estimate in refinement: a re-point after work starts "
            "means the sprint was planned on a number that was not final, so "
            "the burn-down and the capacity both lie. If the story is bigger "
            "than the estimate, split it rather than re-pointing it mid-flight.",
            severity, churned * ref_hours, pc["stories_pointed"] or churned,
        ))

    # 14. worklog_cross_check — how much to trust the logged hours.
    # prd/46 §5: the headline is the honesty defect the QA measured — logged
    # hours do not track story points (r ≈ −0.05) and total a fraction of the
    # active PR time. Lateness is a secondary line on the same card, not the
    # reason to distrust the number.
    wc = m["worklog_cross_check"]
    if wc["available"]:
        delay = wc["mean_delay_days"]
        ratio = wc["logged_to_active_ratio"]
        correlation = wc.get("points_logged_correlation")
        weak = correlation is not None and abs(correlation) < 0.3
        out_of_band = ratio is not None and (
            ratio >= WORKLOG_RATIO_HIGH or ratio <= WORKLOG_RATIO_LOW
        )
        lateness = None
        if delay is not None:
            late_percent = round(wc["late_share"] * 100)
            lateness = (
                f"{round(delay, 1)} d mean delay · {late_percent}% more than a "
                "week late (secondary)"
            )
        if weak or out_of_band:
            severity = (
                "critical"
                if (ratio is not None and (ratio >= 5 or ratio <= 0.2))
                else "warning"
            )
            if weak:
                title = (
                    "Logged hours don't track story points "
                    f"(r = {correlation:g})"
                )
                # prd/53 §1: the same card states the second half of the gap —
                # the logged-vs-active ratio — when it is also out of band.
                if out_of_band and ratio is not None and 0 < ratio < 1:
                    title += (
                        f" and are {round(ratio * 100)} % of active PR time"
                    )
            elif ratio is not None and ratio < 1:
                # prd/56 §6: "0.49× less" is ambiguous (49 % as much? 51 %
                # less?). State the share directly.
                title = (
                    f"Logged hours are {round(ratio * 100)} % of active PR time "
                    f"({ratio:g}×) — the team logs about "
                    f"{round((1 - ratio) * 100)} % less than the PRs show"
                )
            else:
                title = f"Logged hours are {ratio:g}× the active PR time"
            evidence = {
                "worklogs": wc["worklogs"],
                "stories_with_worklogs": wc["stories_with_worklogs"],
                "logged_hours": wc["logged_hours"],
                "active_hours": wc["active_hours"],
                "ratio": ratio,
                "points_logged_correlation": correlation,
                "points_logged_n": wc.get("points_logged_n"),
                "points_active_correlation": wc.get("points_active_correlation"),
                # prd/53 §1: the gap in plain numbers next to the correlation.
                "median_logged_hours": wc.get("median_logged_hours"),
                "median_hours_per_point": wc.get("median_hours_per_point"),
            }
            if lateness:
                evidence["lateness"] = lateness
            out.append(_suggestion(
                "jira-worklog-mismatch", "worklog_cross_check",
                title,
                evidence,
                "Treat logged hours as a note, not a measure of effort: a "
                "worklog that is flat across 1–13 point stories cannot size, "
                "forecast or compare work, and the active PR time is a different "
                "clock. Agree what a worklog means (time spent? effort? "
                "attendance?) before either is used for planning. Logging is "
                "mostly timely, which is why lateness is the minor problem.",
                severity, 0.0, wc["worklogs"],
            ))
        elif delay is not None and (
            delay >= 7 or wc["late_share"] >= WORKLOG_LATE_SHARE_TARGET
        ):
            # Only when lateness is genuinely extreme and nothing above fired.
            severity = "critical" if delay >= 7 else "warning"
            out.append(_suggestion(
                "jira-worklog-noise", "worklog_cross_check",
                f"Logging is {round(delay, 1)} days late on average",
                {
                    "mean_delay_days": delay,
                    "median_delay_days": wc["median_delay_days"],
                    "p90_delay_days": wc["p90_delay_days"],
                    "late_share": wc["late_share"],
                    "untrusted_hours": wc["untrusted_hours"],
                    "worklogs": wc["worklogs"],
                    "logged_hours": wc["logged_hours"],
                    "target_days": wc["delay_target_days"],
                },
                "Log the hours on the day they are worked: a worklog written a "
                "week later is reconstructed from memory, so it can support a "
                "total but never a timeline.",
                severity, 0.0, wc["worklogs"],
            ))

    # 15. jira_conformance — did the process happen in the order it claims?
    jc = m["jira_conformance"]
    if jc["available"] and (
        jc["started_before_refined"] > 0 or jc["points_changed_after_start"] > 0
    ):
        parts = []
        if jc["started_before_refined"]:
            parts.append(
                f"{jc['started_before_refined']} stor"
                f"{'y' if jc['started_before_refined'] == 1 else 'ies'} started "
                "before refinement"
            )
        if jc["points_changed_after_start"]:
            parts.append(
                f"{jc['points_changed_after_start']} re-pointed after start"
            )
        violations = (
            jc["started_before_refined"] + jc["points_changed_after_start"]
        )
        severity = (
            "critical"
            if jc["started_before_refined_share"] >= 0.25 or violations >= 5
            else ("warning" if violations >= 2 else "info")
        )
        out.append(_suggestion(
            "jira-conformance", "jira_conformance",
            "; ".join(parts),
            {
                "stories": jc["stories"],
                "stories_started": jc["stories_started"],
                "started_before_refined": jc["started_before_refined"],
                "started_unrefined": jc["started_unrefined"],
                "points_changed_after_start": jc["points_changed_after_start"],
                "carried_over": jc["carried_over"],
                "pr_opened_before_start": jc["pr_opened_before_start"],
                # prd/29: a ticket in review that no PR names (Jira-level
                # cross-check of the PR review; reported, not ranked)
                "in_review_without_pr": jc["in_review_without_pr"],
                "hours_per_refinement": rc["hours"],
                "examples": ", ".join(
                    sorted(set(jc["examples"]) | set(jc["unrefined_examples"]))
                ),
            },
            "Run the ticket in the order the process describes: refine and "
            "estimate, then start. Work that begins on an unestimated story "
            "cannot be forecast, and a re-point after the start invalidates "
            "the sprint plan it was built on. If the story is not ready, leave "
            "it in the backlog — starting it is what makes the plan wrong.",
            severity, violations * ref_hours, jc["stories_started"] or 1,
        ))

    # 16. sprint on-time delivery (prd/37 §1) — did the sprint deliver what it
    # committed, measured at its close (concepts.md §6)? This is the rule the
    # sprint chip quotes: done-by-end, not done-by-now.
    sd = m["sprint_delivery"]
    worst = sd.get("worst") if sd.get("available") else None
    if worst is not None and not _cohort_in_window(worst.get("end"), window):
        # prd/55 §6: the sprint closed before the chosen window. Its cards are
        # not this window's evidence, so they are not listed.
        worst = None
    if worst is not None and worst["done_share"] < sd["target_share"]:
        committed = worst["stories"]
        delivered = worst["done_by_end"]
        late = worst["done_late"]
        share = worst["done_share"]
        severity = (
            "critical"
            if share < 0.6 or late >= 5
            else "warning"
        )
        never = worst["never_done"]
        unmerged = worst.get("unmerged", 0)
        committed_at_start = worst.get("committed", 0)
        adopted = worst.get("adopted", 0)
        points_share = worst.get("points_share")
        title = (
            f"S{worst['sprint_id']} delivered {delivered} of {committed} "
            f"{'committed ' if not adopted else ''}stories "
            f"({round(share * 100)}%) by its close"
        )
        # prd/46 §4: the denominator is the scope the sprint ended with; name
        # how much of it was ever a commitment, so "50 %" cannot read as
        # "half the plan shipped".
        if adopted:
            title += (
                f" — only {committed_at_start} were committed at the start, "
                f"{adopted} adopted mid-sprint"
            )
        if points_share is not None and abs(points_share - share) >= 0.02:
            # prd/63 C13: this is the *delivered* share by points, not the
            # adopted share; "44 % by points" next to "28 adopted" read as if
            # the adopted work were 44 % of the points.
            title += f" ({round(points_share * 100)}% of points delivered)"
        if late:
            title += f" — {late} finished late"
        if unmerged:
            title += f", {unmerged} Done in Jira with an unmerged PR"
        if never:
            title += f", {never} still open"
        # prd/63 V-A9/V-C3: the membership verdict is not the team's output.
        # State the work that finished inside the sprint's dates, and credit
        # the carry-overs nobody re-committed.
        window_done = worst.get("window_done") or 0
        if window_done > delivered:
            carried_in = worst.get("window_carry_in") or 0
            title += (
                f"; the team finished {window_done} stories "
                f"({worst.get('window_points') or 0} pts) in its dates"
                + (f", {carried_in} carried in from an earlier sprint" if carried_in else "")
            )
        if worst.get("length_outlier"):
            # prd/55 §5: S3's 50-day plan is not S1/S2's 24–26, so its share is
            # not a like-for-like delivery number.
            title += (
                f" — a {worst.get('planned_days'):g}-day sprint, not comparable "
                "with its 24–26-day neighbours"
            )
        out.append(_suggestion(
            "sprint-on-time", "sprint_delivery",
            title,
            {
                "sprint": f"S{worst['sprint_id']}",
                "stories": committed,
                "points": worst["points"],
                "committed": committed_at_start,
                "adopted": adopted,
                "committed_points": worst.get("committed_points", 0),
                "adopted_points": worst.get("adopted_points", 0),
                "points_share": points_share,
                "done_by_end": delivered,
                # prd/63 V-A9/V-C3: the window velocity beside the membership
                # verdict, so "15 of 30" cannot be read as "15 shipped".
                "window_done": worst.get("window_done"),
                "window_points": worst.get("window_points"),
                "window_carry_in": worst.get("window_carry_in"),
                "window_own": worst.get("window_own"),
                # prd/43 §5: the Jira-done count and the "code never merged"
                # count that was excluded from delivery
                "done_by_end_jira": worst.get("done_by_end_jira", delivered),
                "unmerged": unmerged,
                "done_late": late,
                "never_done": never,
                "done_share": share,
                "target_share": sd["target_share"],
                "late_hours": worst["late_hours"],
                "closed_sprints": sd["closed_sprints"],
                "measured_sprints": sd["measured_sprints"],
                "on_time_sprints": sd["on_time_sprints"],
                # prd/55 §5: the length flag is evidence only when it is one.
                "sprint_length_days": (
                    worst.get("planned_days") if worst.get("length_outlier") else None
                ),
                "sprint_length_outlier": True if worst.get("length_outlier") else None,
                "sprint_length_note": (
                    worst.get("length_note") if worst.get("length_outlier") else None
                ),
            },
            "Size the sprint to what the team finishes, not what it starts: "
            "measure scope at the close (done by end, not done by now) and "
            "carry the unfinished stories back to the backlog instead of "
            "silently re-committing them. A sprint that closes at "
            f"{round(share * 100)}% teaches the team to distrust every plan it "
            "makes.",
            severity, sd["late_hours"], committed,
            # prd/41 B8: the headline is about S{n}, so the drill-down must be
            # that sprint's items — not every closed sprint's.
            scope={"kind": "sprint", "sprint": worst["sprint_id"]},
        ))

    return out


# --------------------------------------------------------------------------- #
# the ranked list
# --------------------------------------------------------------------------- #
#: prd/37 §2 (concepts.md §6 "At stake"): rules in one **cost pool** price the
#: same hours. A pool's total is the broadest estimate in it, allocated from the
#: most specific rule outwards, so a subset rule (rebase-waste ⊂ rework-loops)
#: owns its hours and the broader rule only the remainder. The headline sums the
#: pools — each hour lands on exactly one rule.
#:
#: ``(pool, specificity)``; lower specificity is the narrower rule.
STAKE_RULES = {
    # PR-level waiting: every one of these prices the same PR hours
    "rebase-waste": ("pr_wait", 1),
    "conformance-unapproved": ("pr_wait", 2),
    "sentinel-tail": ("pr_wait", 3),
    "pr-size": ("pr_wait", 4),
    "review-tail": ("pr_wait", 5),
    "conformance-rounds": ("pr_wait", 6),
    "round-cap": ("pr_wait", 7),
    # the old id, kept so a cached/older payload still attributes once
    "rework-loops": ("pr_wait", 7),
    "comment-tax": ("pr_wait", 8),
    "stale-prs": ("pr_wait", 9),
    "cycle-time-censoring": ("pr_wait", 10),
    "vacation-blocking": ("pr_wait", 11),
    "stacked-cascade": ("pr_wait", 12),
    "sentinel-queue": ("pr_wait", 13),
    "review-sla": ("pr_wait", 14),
    "reviewer-spread": ("pr_wait", 15),
    "cycle-time": ("pr_wait", 16),
    "time-to-merge": ("pr_wait", 17),
    "flow-efficiency": ("pr_wait", 18),
    # the ticket layer's own cycle (a different unit of account: story segments)
    "jira-waiting-time": ("ticket_wait", 20),
    # the sprint plan's slip
    "jira-carry-over": ("sprint_late", 1),
    "sprint-on-time": ("sprint_late", 2),
    # refinement effort
    "jira-point-churn": ("refinement", 1),
    "jira-conformance": ("refinement", 2),
    # the log is not evidence of when work happened (zero impact, kept separate)
    "jira-worklog-noise": ("worklog", 1),
    "jira-worklog-mismatch": ("worklog", 2),
}


def _stake_rule(sid: str) -> tuple[str, int]:
    """``(pool, specificity)`` for a rule id; unknown rules are their own pool."""
    if sid.startswith("reviewer-"):
        return "pr_wait", 3
    if sid.startswith("vacation-"):
        return "pr_wait", 11
    return STAKE_RULES.get(sid, (f"rule:{sid}", 1))


def attribute_at_stake(suggestions: list[dict]) -> dict:
    """Attribute every at-stake hour to exactly one rule (prd/37 §2).

    A cost pool is a set of rules that price the same hours. Its total is the
    **broadest** estimate in the pool (never the sum), allocated from the most
    specific rule outwards: a subset rule keeps its own hours, and the broader
    rule is credited only with the remainder. So ``rebase-waste`` is not added
    on top of ``rework-loops``, and the headline is the sum of the pools — not
    of the rule estimates.

    Each suggestion keeps its measured ``hours`` and gets an ``at_stake`` block:
    ``attributed_hours`` (what the headline counts for it) and ``attributed_to``
    (the broader rule that owns the remainder, or ``None``).
    """
    for suggestion in suggestions:
        pool, specificity = _stake_rule(suggestion["id"])
        scope = suggestion.get("scope") or {}
        # a person-scoped rule is narrower than the team rule in the same pool
        if scope.get("kind") == "person":
            specificity = max(1, specificity - 2)
        suggestion["at_stake"] = {
            "pool": pool,
            "specificity": specificity,
            "hours": suggestion["impact_hours"],
            "attributed_hours": 0.0,
            "attributed_to": None,
        }
    pools: dict[str, list[dict]] = defaultdict(list)
    for suggestion in suggestions:
        pools[suggestion["at_stake"]["pool"]].append(suggestion)

    summary: list[dict] = []
    for pool, group in sorted(pools.items()):
        ceiling = round(max(s["impact_hours"] for s in group), 1)
        ordered = sorted(
            group,
            key=lambda s: (
                s["at_stake"]["specificity"], s["sample"], -s["impact_hours"], s["id"]
            ),
        )
        remaining = ceiling
        for suggestion in ordered:
            if remaining <= 0:
                break
            attributed = round(min(suggestion["impact_hours"], remaining), 1)
            suggestion["at_stake"]["attributed_hours"] = attributed
            remaining = round(remaining - attributed, 1)
        # the rule that owns the pool is the one the headline counts most of
        # (ties go to the broadest estimate); every fully-absorbed rule points
        # there, so "counted in #N" is never a dead end.
        owner = max(
            ordered,
            key=lambda s: (
                s["at_stake"]["attributed_hours"],
                s["impact_hours"],
                -s["at_stake"]["specificity"],
            ),
        )
        for suggestion in ordered:
            # prd/64 F-19: a rule with no priced hours (a correlation rule such
            # as `jira-worklog-mismatch`, impact 0) must not be told its own
            # score is "counted in #7" — that is a self-reference, and the rule
            # has nothing to redirect. Only a rule with hours, absorbed by a
            # *different* rule, points at the owner.
            if (
                suggestion["at_stake"]["attributed_hours"] <= 0
                and suggestion["impact_hours"] > 0
                and owner["id"] != suggestion["id"]
            ):
                suggestion["at_stake"]["attributed_to"] = owner["id"]
        pool_total = round(sum(s["at_stake"]["attributed_hours"] for s in ordered), 1)
        for suggestion in ordered:
            suggestion["at_stake"]["pool_hours"] = pool_total
            suggestion["at_stake"]["pool_rules"] = len(ordered)
            if suggestion["at_stake"]["attributed_to"]:
                suggestion["at_stake"]["attributed_to_rank"] = owner.get("rank")
        total = pool_total
        summary.append({
            "pool": pool,
            "hours": total,
            "ceiling_hours": ceiling,
            "owner": owner["id"],
            "owner_rank": owner.get("rank"),
            "rules": [
                {
                    "id": suggestion["id"],
                    "rank": suggestion.get("rank"),
                    "hours": suggestion["impact_hours"],
                    "attributed_hours": suggestion["at_stake"]["attributed_hours"],
                }
                for suggestion in sorted(
                    ordered,
                    key=lambda s: (-s["at_stake"]["attributed_hours"],
                                   s.get("rank") or 999),
                )
            ],
        })

    own_total = round(sum(s["impact_hours"] for s in suggestions), 1)
    total = round(sum(row["hours"] for row in summary), 1)
    return {
        "hours": total,
        "rules": len(suggestions),
        "attributed_rules": sum(
            1 for s in suggestions if s["at_stake"]["attributed_hours"] > 0
        ),
        "overlap_hours": round(max(0.0, own_total - total), 1),
        "pools": summary,
        "note": (
            "each at-stake hour is attributed once: a pool of rules that price "
            "the same hours is counted at its broadest estimate, allocated from "
            "the most specific rule outwards (a subset rule such as "
            "rebase-waste is not added to rework-loops). Per-rule estimates "
            "still show the hours that rule measured; the headline does not "
            "add them twice"
        ),
    }


def rank(suggestions: list[dict], *, lab_aware: bool = False) -> list[dict]:
    """Order by impact × confidence, then severity, then a stable id.

    ``lab_aware`` (prd/46 §3) demotes a rule whose own policy-lab note
    contradicts its advice (the lab models it slower, or sees no clear effect)
    below every rule the lab does not contradict. The measured ``impact_score``
    is unchanged — only the presented order changes, so the page cannot rank
    "refine first" above its own banner's lever.
    """
    def contradicted(suggestion: dict) -> int:
        if not lab_aware:
            return 0
        lab = suggestion.get("policy_lab") or {}
        return 1 if lab.get("contradiction") else 0

    ordered = sorted(
        suggestions,
        key=lambda s: (
            contradicted(s),
            -s["impact_score"],
            SEVERITY_RANK.get(s["severity"], 9),
            s["id"],
        ),
    )
    for index, suggestion in enumerate(ordered, 1):
        suggestion["rank"] = index
    return ordered


def insights(
    court: ballcourt.BallCourt,
    threads: list[dict],
    window: tuple[datetime, datetime],
    level: str = "team",
    generated_at: datetime | None = None,
    bots: set[str] | None = None,
    sizes: dict[str, dict] | None = None,
    jira: jira_analysis.JiraData | None = None,
    caps: dict | None = None,
    policy_lab: dict | None = None,
    implied: dict | None = None,
    aging: dict | None = None,
) -> dict:
    """The API payload: metrics + ranked, evidence-backed suggestions.

    ``caps`` is the tenant's PR-size calibration (prd/39): the ``pr_size`` metric,
    its rule and the drill-down all evaluate against it, and ``targets`` reports
    the chosen caps so the page cannot quote a threshold the rule did not use.

    ``policy_lab`` is the Rules ↔ Policy-lab cross-check (prd/43 §1): the lab's
    own preset results, which :func:`analysis.advice.attach` stamps onto the
    matching rules. The server computes it (and caches it); a caller that does
    not pass it gets a stated no-result block, never an invented note.

    ``implied`` is prd/62's lab-implied per-step yield (the model's own fitted
    rework), used only to place a warning dot on a step below it.
    """
    start, end = window
    chosen_caps = size_caps(caps)
    computed = metrics(
        court, threads, window, sizes, jira, caps=chosen_caps,
        implied=implied, aging=aging,
    )
    round_hours = computed["review_cost"]["hours_per_round"]
    suggestions = rank(templates(computed, level, round_hours, bots, window=window))
    # prd/43 §1: the lab's verdict travels with the rule it bears on.
    cross_check = policy_lab if policy_lab is not None else advice.unavailable(
        "the policy lab was not run for this request"
    )
    advice.attach(suggestions, cross_check)
    # prd/46 §3: a contradicted rule is demoted below the rules the lab does not
    # contradict, so the #1 the page presents agrees with its own banner. The
    # impact scores stay the measured ones; only the position changes.
    suggestions = rank(suggestions, lab_aware=True)
    # prd/37 §2: the headline total counts each cost pool once (most specific).
    at_stake = attribute_at_stake(suggestions)
    # prd/70 F-11: the page renders at most DRILL_CAP rows per rule, so the
    # payload carries those rows and the honest totals instead of every item.
    computed = cap_drill_down(computed, suggestions)
    days = round(max(0.0, (end - start).total_seconds()) / 86400.0, 1)
    # prd/55 §6: the window is not the dataset. The default 1q window is 90
    # days on a 103.6-day store, so 7 PRs are outside it; the header must say
    # "124 of 131", never let the dataset census (131) stand for the cohort.
    dataset_start = window_for(court, None, jira)[0]
    dataset_prs = len(court.prs)
    in_window = len(cohort(court, window))
    dataset_days = (
        round(max(0.0, (court.snapshot - dataset_start).total_seconds()) / 86400.0, 1)
        if dataset_start is not None else days
    )
    return {
        "ok": True,
        "generated_at": iso(generated_at or utcnow()),
        "as_of": iso(court.snapshot),
        "hours_mode": court.hours_mode,
        "assumption": court.assumption,
        **court.calendar_warning(),
        "level": level,
        # prd/43 §1: the one-line "the lab's best scenario is X" cross-reference
        "policy_lab": cross_check,
        # prd/21: the ticket layer's availability travels next to the numbers, so
        # a store without the Jira ingest says so instead of reporting zeroes.
        "jira": computed["jira"],
        "window": {"start": iso(start), "end": iso(end), "days": days},
        # prd/70 F-10: every thread-derived metric on this page (comment tax,
        # questions, story rework) is only as good as its labels. This says
        # which classifier produced them and how much of the cohort it covers,
        # so the page can disclose the deterministic mock instead of printing
        # "1837 classified threads" as if a model had read them.
        "thread_labels": (computed.get("comment_tax") or {}).get("classifier")
        or thread_label_disclosure({}),
        # prd/55 §6: the window-vs-dataset fact, so no view claims the dataset's
        # PR count as the cohort's (or silently drops the difference).
        "dataset": {
            "prs": dataset_prs,
            "prs_in_window": in_window,
            "prs_outside_window": max(0, dataset_prs - in_window),
            "days": dataset_days,
            "window_days": days,
            "start": iso(dataset_start) if dataset_start is not None else None,
            "end": iso(court.snapshot),
        },
        "sample": {
            "prs": in_window,
            "days": days,
            "merged": computed["cycle_time"]["n"],
            # product review #5: open PRs cannot contribute a cycle time; the
            # count travels with every cycle-time number so it is never read as
            # a full-population median.
            "open_censored": computed["cycle_time"]["censored"]["open"],
            "declined_censored": computed["cycle_time"]["censored"]["declined"],
            "reviewed": computed["time_to_first_review"]["n"],
            "threads": computed["comment_tax"]["classified"],
            "flow_efficiency": computed["flow_efficiency"]["n"],
            "survival": computed["survival"]["n"],
            # prd/22: how many PRs sit on another PR's branch (0 is a result, not
            # a missing measurement -- see metrics.stacked_cascade.available)
            "stacked_prs": computed["stacked_cascade"]["stacked_prs"],
            # the Jira cohort (stories created in the window) and the population
            # the decomposition could actually measure
            "stories": computed["waiting_time_decomposition"]["stories"],
            "stories_decomposed": computed["waiting_time_decomposition"]["stories_decomposed"],
            "jira_available": computed["jira"]["available"],
        },
        "targets": {
            "first_review_hours": TARGET_FIRST_REVIEW_HOURS,
            "cycle_hours": TARGET_CYCLE_HOURS,
            "max_review_rounds": MAX_REVIEW_ROUNDS,
            "size_commit_cap": chosen_caps["commits"],
            "size_line_cap": chosen_caps["lines"],
            "size_default_commit_cap": SIZE_COMMIT_CAP,
            "size_default_line_cap": SIZE_LINE_CAP,
            "flow_efficiency": TARGET_FLOW_EFFICIENCY,
            "flow_efficiency_touch_hours": TOUCH_HOURS,
            "hours_per_round": round_hours,
            "hours_per_round_basis": computed["review_cost"].get(
                "basis", ROUND_COST_BASIS
            ),
            # prd/22: the stack-depth cap the advice names
            "max_stack_depth": stack_analysis.MAX_STACK_DEPTH,
            # prd/21 targets, stated rather than hidden
            "jira_carry_over_share": CARRY_OVER_SHARE_TARGET,
            "jira_point_churn_share": POINT_CHURN_SHARE_TARGET,
            "jira_segment_share": SEGMENT_SHARE_TARGET,
            "jira_segment_share_critical": SEGMENT_SHARE_CRITICAL,
            "jira_worklog_delay_days": WORKLOG_DELAY_TARGET_DAYS,
            "jira_worklog_late_share": WORKLOG_LATE_SHARE_TARGET,
            "jira_worklog_ratio": [WORKLOG_RATIO_LOW, WORKLOG_RATIO_HIGH],
        },
        "metrics": computed,
        # prd/51: the story-level rework aggregate (reopened / failed
        # verification / review bounces / approved-but-never-merged) rides the
        # Rules payload; it is derived from the same status history and PR
        # vectors the metrics read, over every story in the store.
        "rework": jira_analysis.rework(court, jira),
        "suggestions": suggestions,
        # prd/37 §2: the additive headline (sums each cost pool once) next to
        # the per-rule estimates, so the total is auditable.
        "at_stake": at_stake,
        "note": (
            "impact_hours estimates the wait the rule would remove, in "
            f"{court.hours_mode} hours, using the measured review-round cost in "
            "this window; ranking is impact × confidence (sample size). Person "
            "rules carry pseudonyms only. The ticket rules price ticket waits "
            "with the same calendar and report available: false when the store "
            "has no ticket layer. The stacked-PR rule derives the stack from ref "
            "digests -- never branch names -- and reports available: false when "
            "the store predates them. At-stake hours are additive: each cost pool "
            "is counted once, allocated from its most specific rule, so the "
            "per-rule estimates are not meant to be summed; the pool list shows "
            "the allocation."
        ),
    }
