"""A richer DC capture for prd/104 parity: the paths the default corpus misses.

`tests/test_hans_import.build_scrape` gives two PRs and a handful of actions. The
adversarial review (`docs/review-104.md` F10) showed what that leaves untested:
no `BUILD_STATUS`, no manual unapproval, no resolved thread whose anchor moved, no
rescape-shaped `UPDATED`, no deleted comment. Every one of those is a branch the
GitHub adapter has to reproduce, so the golden must contain them.

This module builds on the existing capture and rewrites PR 1's activity stream.
It is used twice: once by `tools/_make_parity_goldens.py` (on the pre-refactor
code, to freeze the oracle) and once by `tests/test_ingest_parity.py` (to demand
that the refactor still matches it).
"""

from __future__ import annotations

import json
from pathlib import Path

from tests.test_hans_import import _commit, _commit_row, _git, build_scrape

#: A second PR is not needed: one stream with every quirk is easier to read in a
#: diff when parity breaks.
RICH_PR = 1


def _activity(identifier: int, action: str, minutes: int, user: dict,
              *, base: int, **extra) -> dict:
    """One DC activity, timed relative to the PR's own creation instant.

    Timestamps must follow the capture's clock: the reducer sorts by
    ``createdDate``, so an absolute base would place these activities *before*
    the opener they resolve.
    """
    payload = {
        "id": identifier,
        "action": action,
        "createdDate": base + minutes * 60_000,
        "user": user,
    }
    payload.update(extra)
    return payload


def build_rich_capture(root: Path) -> Path:
    """`build_scrape(root)` plus PR 1's missing branches, in order."""
    capture = build_scrape(root)
    rest = capture / "rest"
    pr_one = json.loads((rest / f"pr_{RICH_PR}.json").read_text())
    activities = json.loads((rest / f"pr_{RICH_PR}_activities.json").read_text())
    if isinstance(activities, dict):  # a paged dump
        activities = activities["values"]
    # A third commit on the PR branch, so the UPDATED-with-a-moved-head case is a
    # real rescope (the commit graph must be able to answer the push class).
    work = capture / "work"
    mirror = capture / "git"
    _git(work, "checkout", "-q", "feature/one")
    third = _commit(work, "feat: widget list again", {"widget.py": "one\ntwo\nthree\n"})
    _git(work, "push", "-q", str(mirror), "refs/heads/feature/one:refs/heads/feature/one")
    _git(work, "push", "-q", str(mirror), f"{third}:refs/pull-requests/1/from")
    _git(work, "push", "-q", str(mirror), f"{third}:refs/keep/{third}")

    ada = pr_one["author"]["user"]
    reviewer = (pr_one.get("reviewers") or [{}])[0].get("user") or ada
    head = (pr_one.get("fromRef") or {}).get("latestCommit")
    target = (pr_one.get("toRef") or {}).get("latestCommit")
    clock = int(pr_one.get("createdDate") or 0)

    # The existing stream ends with a RESCOPED (approval lost by push). Add, in
    # order: a manual unapproval of the re-approval, a rescope-shaped UPDATED,
    # a thread whose opener precedes the push and whose resolution follows it,
    # a deleted comment, and an inline BUILD_STATUS activity.
    extra = [
        # re-approve, then lose it manually: the only path that sets cause=manual
        _activity(90, "APPROVED", 20, reviewer, base=clock),
        _activity(91, "UNAPPROVED", 21, reviewer, base=clock),
        # a forge that reports a rescope through UPDATED instead of RESCOPED
        _activity(
            92, "UPDATED", 22, ada, base=clock,
            previousFromHash=head, fromHash=third, toHash=target, previousToHash=target,
            added={"commits": [_commit_row(third, "feat: widget list again",
                                           clock + 22 * 60_000)]},
            removed={"commits": []},
        ),
        # the opener is comment 100 (already in the stream, on the old head);
        # this is the same comment, resolved after the push, with the anchor moved
        _activity(
            93, "COMMENTED", 23, reviewer, base=clock,
            commentAction="UPDATED",
            comment={
                "id": 100, "text": "the note", "severity": "NORMAL",
                "state": "RESOLVED", "threadResolved": True,
                "resolvedDate": clock + 23 * 60_000,
                "resolver": reviewer,
            },
            commentAnchor={"path": "widget.py", "line": 2},
        ),
        # a deleted comment is not dialogue
        _activity(
            94, "COMMENTED", 24, reviewer, base=clock,
            commentAction="DELETED",
            comment={"id": 400, "text": "gone", "severity": "NORMAL", "state": "OPEN"},
        ),
        # an inline build status (the PR-level resource is covered separately)
        _activity(
            95, "BUILD_STATUS", 25, reviewer, base=clock,
            commit={"id": head},
            buildStatus={"key": "ci", "state": "FAILED", "name": "CI", "url": "https://ci.invalid/1"},
        ),
    ]
    activities = activities + extra
    (rest / f"pr_{RICH_PR}_activities.json").write_text(json.dumps(activities))
    pr_one["updatedDate"] = clock + 25 * 60_000
    pr_one["fromRef"]["latestCommit"] = third
    (rest / f"pr_{RICH_PR}.json").write_text(json.dumps(pr_one))

    # the PR-level build status resource for the head commit
    status_path = rest / f"build-status_{head}.json"
    status_path.write_text(json.dumps({
        "values": [{
            "key": "build",
            "state": "SUCCESSFUL",
            "name": "Build",
            "url": "https://ci.invalid/2",
            "dateAdded": clock + 26 * 60_000,
        }],
        "isLastPage": True,
    }))
    index_path = capture / "index.json"
    index = json.loads(index_path.read_text())
    index.setdefault("entities", []).append({
        "file": f"rest/build-status_{head}.json",
        "endpoint": f"/rest/build-status/1.0/commits/{head}",
    })
    index_path.write_text(json.dumps(index))
    return capture
