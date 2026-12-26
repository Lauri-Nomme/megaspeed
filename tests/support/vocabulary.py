"""The participant vocabulary the Python loader needs (test support only).

`STATUS_*`, `STALE_ON_PUSH`, `BUILD_RESULTS`, the reviewer/author activity sets,
their evidence labels and `TERMINAL` classify the events a PR's participant
status is derived from. Only the Python reference in `court_fixture.py` reads
them now — the extension carries the same classification in Rust — so they live
with the test harness, not in the shipped package.
"""

from __future__ import annotations

# Participant status (prd/40): Bitbucket's per-reviewer status, which is what
# the closed-vocabulary events actually record.
STATUS_NONE = "none"
STATUS_APPROVED = "approved"
STATUS_NEEDS_WORK = "needs_work"
STATUS_REVIEWED = "reviewed"
#: A push stales these verdicts; an approval is only staled by ``approvals_lost``.
STALE_ON_PUSH = (STATUS_NEEDS_WORK, STATUS_REVIEWED)

#: A ``build_status`` event whose ``result``/``state`` is one of these *clears*
#: the CI flag; any other build event (or none) sets it. CI is a flag, never a
#: ball, so a reviewer stays pending while the build runs (prd/40, S4).
BUILD_RESULTS = frozenset({"success", "failed", "passed", "green", "red"})

#: activities that mean "a reviewer did something", i.e. the interval *before*
#: them was review time
REVIEWER_ACTIONS = {"pr_approved", "pr_unapproved", "pr_needs_work", "reviewer_changed"}
#: activities that mean "the author did something"
AUTHOR_ACTIONS = {"pr_pushed", "rebased"}
#: The evidence label of a review-side interval is its activity with the
#: underscores opened up: a fixed string per member, built once instead of
#: formatted once per interval (prd/73).
REVIEW_EVIDENCE = {
    activity: activity.replace("_", " ")
    for activity in REVIEWER_ACTIONS | {"comment_added"}
}
TERMINAL = {"pr_merged", "pr_declined"}
