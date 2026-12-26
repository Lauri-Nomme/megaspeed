"""The analysis's closed vocabularies: phases, balls, roles, statuses, the
ticket kinds, the story segments, the risk classes, the units and the basis
strings the payloads quote.

Values only — no logic and no tuning thresholds. `analysis.ballcourt` and
`analysis.jira` import what their functions read; the views, the query layer
and the server import what they print. Keeping them here means the two loaders
no longer own the product's words, and one unit (`business hours per day`) is
defined once instead of twice.

The participant-status and evidence constants that only the Python loader used
are in `tests/support/vocabulary.py`: they are the test reference's, not the
service's.
"""

from __future__ import annotations

# --------------------------------------------------------------------------- #
# phases and balls (who holds a PR)
# --------------------------------------------------------------------------- #
SNAPSHOT_PHASE = "unobserved"
REVIEW = "review"
CI = "CI"
CALENDAR = "calendar"
#: The named "all gates satisfied, not merged" state (prd/40): the author owns
#: the merge click, so it is a queue at role level and nobody's person-hours.
READY = "ready"

#: Labels that are not a person. Person-level projections skip them and the
#: queue-level ones keep them as their own node/stream.
SYNTHETIC = (REVIEW, CI, CALENDAR, READY)

#: The two words a live queue is called when no human holds the item (prd/70
#: F-09). They are the labels Delivery has always printed, so Aging and the
#: ticket page quote the same words instead of "nobody" or an em dash.
REVIEW_QUEUE = "review queue"
READY_TO_MERGE = "ready to merge"

# --------------------------------------------------------------------------- #
# the ticket kinds (prd/70 F-03)
# --------------------------------------------------------------------------- #
#: The ticket kinds that are work items. ``TICKET`` is the key dimension
#: (``ingest.pipeline``), ``STORY`` the Jira issue; both beat an ``EPIC``, which
#: is a parent grouping and lists no PR of its own.
STORY_KINDS = frozenset({"STORY", "TICKET"})
EPIC_KIND = "EPIC"
#: The one live story state the store writes (``ingest.jira_pipeline``:
#: ``resolution_class(resolution) or "open"``). Every other state is a closed
#: resolution, so a story still ``open`` is the one still being worked.
LIVE_TICKET_STATE = "open"

# --------------------------------------------------------------------------- #
# units and the basis strings every payload quotes
# --------------------------------------------------------------------------- #
#: concepts.md §1: a business day is 8 business hours. The stale-PR signal
#: (prd/34 §5) is "open longer than this many *business* days", never calendar
#: days.
BUSINESS_HOURS_PER_DAY = 8.0

#: The wall-clock assumption, stated when no working-hours calendar exists.
ASSUMPTION = "wall-clock hours (no working-hours calendar configured)"

#: prd/46 §2: the one canonical definition of the sentinel wait. Every surface
#: that shows a sentinel number either quotes this clock or names its own
#: (queue wait, person-hours, current wait).
SENTINEL_WAIT_DEFINITION = (
    "sentinel wait = last peer answer → the sentinel's first response "
    "(approval, needs-work or comment), priced on the sentinel's calendar; "
    "the gate is precedence-aware, so the peer phase is not charged to them"
)

LEGEND_BASIS = (
    "roles, not names: the store holds pseudonyms only. "
    "sentinel = mandatory approver on every PR; bot = automation, never "
    "a constraint; story owner = assigned Jira stories, not PRs"
)
PHASE_BENCHMARK_BASIS = "median hours in the same PR phase over merged PRs"
PR_CYCLE_BASIS = "median created → merged hours over merged PRs"
WAIT_BENCHMARK_BASIS = "median current wait over the window cohort (open PRs)"
RESPONSE_BENCHMARK_BASIS = (
    "median response over every reviewer answer in the window "
    "(the sentinel's clock opens at the last peer answer)"
)

# --------------------------------------------------------------------------- #
# the closed segment vocabulary (prd/21, prd/29)
# --------------------------------------------------------------------------- #
# prd/63 V-C6: "waiting for a reviewer to be added" is its own interval. A PR
# can sit for days before anyone is asked to review it — DEL-167 #53 waited
# three business days with no reviewer on the roster — and that wait used to be
# hidden inside "PR open → first review". The boundary is the first reviewer
# *add* event on any of the story's PRs; a store that asks reviewers at open
# supplies no add event, and the boundary falls back to `pr_open` (a measured
# zero, not a missing boundary).
SEGMENTS: tuple[tuple[str, str], ...] = (
    ("created_ready", "created → ready"),
    ("ready_sprint", "ready → sprint"),
    ("sprint_in_progress", "sprint → in progress"),
    ("in_progress_pr_open", "in progress → PR open"),
    ("pr_open_reviewer_added", "waiting for a reviewer"),
    ("pr_open_first_review", "reviewer added → first review"),
    ("review_rounds", "review rounds"),
    ("final_approval_merge", "final approval → merge"),
    ("merge_done", "merge → done"),
)
#: prd/29: when the store's workflow has an ``in_verification`` stage, the last
#: segment splits in two — the wait from the merge to QA picking the ticket up,
#: and the QA time itself. The other seven stay where they are.
VERIFICATION_SEGMENTS: tuple[tuple[str, str], ...] = (
    ("merge_verification", "merge → verification"),
    ("verification_done", "verification → done"),
)
SEGMENT_KEYS = tuple(key for key, _ in SEGMENTS)
SEGMENT_LABEL = dict(SEGMENTS) | dict(VERIFICATION_SEGMENTS)

#: prd/70 F-16: the worklog delay buckets, from earliest to latest.
LOG_DELAY_BUCKETS = ("same_day", "next_day", "within_week", "late")

# --------------------------------------------------------------------------- #
# the Jira layer's stated notes
# --------------------------------------------------------------------------- #
NO_JIRA_NOTE = (
    "no Jira data in this store (no STORY objects): the ticket layer needs the "
    "Jira ingest. The PR-side metrics are unaffected."
)
ZERO_LOOPBACK_NOTE = (
    "no loop-back event in this store — check the workflow emits ready, "
    "in_review and in_verification transitions"
)

# --------------------------------------------------------------------------- #
# sprint-at-risk (prd/52): the risk classes, in presentation order
# --------------------------------------------------------------------------- #
#: A Jira-done story with unmerged code is the strongest lie, a person-held PR
#: is next, an orphaned approval after that, and "no live PR at all" is the
#: remaining gap.
RISK_REASONS: tuple[tuple[str, str], ...] = (
    ("done-but-unmerged", "Done in Jira, PR unmerged"),
    ("stuck-on", "stuck on a person"),
    ("approved-unmerged", "approved but never merged"),
    ("no-live-pr", "no live PR"),
)
RISK_ORDER = {reason: index for index, (reason, _) in enumerate(RISK_REASONS)}
RISK_LABEL = dict(RISK_REASONS)
