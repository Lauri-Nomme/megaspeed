"""prd/104 §2/§3: the recorded GitHub corpus and the replay helper.

The corpus is the GitHub client's oracle: hand-authored synthetic JSON, one
coherent story per PR, REST and GraphQL telling the same story, in the shapes a
live probe measured on 2026-12-22. These tests hold it to that: file
completeness, the exact field sets, REST/GraphQL parity, paging order, and the
three levers §6 depends on (conditional requests, ``retry-after``, the request
budget).
"""

from __future__ import annotations

import ast
import json
import re
import sys
import unittest
from pathlib import Path

from tests.github_fixture import (
    FIXTURE_ROOT,
    GithubFixtureError,
    GithubReplay,
    iter_pages,
)

ROOT = Path(__file__).resolve().parent / "fixtures" / "github"
#: The ticket-key pre-filter's recipe, exactly (ingest.config.DEFAULT_TICKET_REGEX).
TICKET = re.compile(r"\b[A-Z]+-\d+\b")
SHA = re.compile(r"^[0-9a-f]{40}$")

#: The 36 fields a PR list row carries — no ``additions``/``deletions``/
#: ``changed_files``: the walk is cheap, the diff size needs the detail call.
LIST_ROW_FIELDS = {
    "url", "id", "node_id", "html_url", "diff_url", "patch_url", "issue_url",
    "commits_url", "review_comments_url", "review_comment_url", "comments_url",
    "statuses_url", "number", "state", "locked", "title", "user", "body", "labels",
    "milestone", "active_lock_reason", "created_at", "updated_at", "closed_at",
    "merged_at", "merge_commit_sha", "assignee", "assignees", "requested_reviewers",
    "requested_teams", "head", "base", "_links", "author_association", "draft",
    "auto_merge",
}
#: What the single-PR object adds to the walk row.
PR_DETAIL_FIELDS = {
    "commits", "additions", "deletions", "changed_files", "merged", "merged_by",
    "mergeable", "rebaseable", "mergeable_state", "comments", "review_comments",
    "maintainer_can_modify",
}
REVIEW_FIELDS = {
    "id", "node_id", "user", "body", "state", "html_url", "pull_request_url",
    "author_association", "submitted_at", "commit_id", "is_copilot_code_review",
    "copilot_code_review_effort", "_links",
}
REVIEW_COMMENT_FIELDS = {
    "url", "id", "node_id", "pull_request_review_id", "pull_request_url",
    "diff_hunk", "path", "position", "original_position", "line", "original_line",
    "side", "start_line", "start_side", "subject_type", "commit_id",
    "original_commit_id", "body", "user", "created_at", "updated_at", "html_url",
    "author_association", "reactions", "_links",
}
CONVERSATION_FIELDS = {
    "url", "html_url", "issue_url", "id", "node_id", "user", "created_at",
    "updated_at", "author_association", "body", "reactions",
    "performed_via_github_app", "minimized",
}
COMMIT_FIELDS = {"sha", "node_id", "commit", "url", "html_url", "comments_url",
                 "author", "committer", "parents"}
COMMIT_INNER_FIELDS = {"author", "committer", "message", "tree", "url",
                       "comment_count", "verification"}

#: Every REST timeline kind this corpus tells, its GraphQL node type, and the
#: kind-specific fields the probe reported.
TIMELINE_KINDS = {
    "review_requested": ("ReviewRequestedEvent", {"requested_reviewer"}),
    "review_request_removed": ("ReviewRequestRemovedEvent", {"requested_reviewer"}),
    "reviewed": ("PullRequestReview", {"review", "state"}),
    "review_dismissed": ("ReviewDismissedEvent", {"review", "dismissed_review"}),
    "ready_for_review": ("ReadyForReviewEvent", set()),
    "converted_to_draft": ("ConvertedToDraftEvent", set()),
    "reopened": ("ReopenedEvent", set()),
    "closed": ("ClosedEvent", {"state_reason"}),
    "merged": ("MergedEvent", set()),
    "head_ref_force_pushed": ("HeadRefForcePushedEvent", set()),
    "head_ref_deleted": ("HeadRefDeletedEvent", set()),
    "head_ref_restored": ("HeadRefRestoredEvent", set()),
}
#: Present on every timeline event, ``None`` where the kind does not use it.
TIMELINE_BASE = {"id", "node_id", "url", "event", "actor", "created_at",
                 "commit_id", "commit_url", "performed_via_github_app"}
#: REST ``mergeable_state`` → GraphQL ``mergeStateStatus``.
MERGE_STATE = {"unknown": "UNKNOWN", "unstable": "UNSTABLE", "clean": "CLEAN",
               "dirty": "DIRTY", "behind": "BEHIND"}

PER_PR = ("", "-commits", "-reviews", "-review-comments", "-comments",
          "-timeline", "-checks", "-status")


def load(name: str):
    return json.loads((ROOT / name).read_text(encoding="utf-8"))


def pr_numbers() -> list[int]:
    return [int(number) for number in load("list.json")["pulls"]]


def pr_file(number: int, suffix: str = "") -> Path:
    return ROOT / f"pr-{number}{suffix}.json"


def rest(number: int, suffix: str = ""):
    return load(f"pr-{number}{suffix}.json")


def node(number: int) -> dict:
    return load(f"graphql/pr-{number}.json")


def served_commits(number: int) -> list[dict]:
    payload = load(f"pr-{number}-commits.json")
    return payload["commits"] if isinstance(payload, dict) else payload


class CorpusShapeTests(unittest.TestCase):
    """Every file the client can ask for exists, and its field set is the measured one."""

    def test_the_manifest_declares_the_pages_it_has(self):
        manifest = load("list.json")
        self.assertEqual(manifest["repo"], "demo/widget")
        self.assertEqual(manifest["declared_total"], len(manifest["pulls"]))
        self.assertEqual(sum(page["count"] for page in manifest["pages"]),
                         manifest["declared_total"])
        self.assertEqual([page["file"] for page in manifest["pages"]],
                         ["list-page-1.json", "list-page-2.json"])

    def test_every_pull_has_every_file(self):
        missing = [
            str(pr_file(number, suffix).relative_to(ROOT))
            for number in pr_numbers()
            for suffix in PER_PR
            if not pr_file(number, suffix).is_file()
        ] + [
            f"graphql/pr-{number}.json"
            for number in pr_numbers()
            if not (ROOT / "graphql" / f"pr-{number}.json").is_file()
        ]
        self.assertEqual(missing, [])

    def test_no_orphan_files(self):
        numbers = pr_numbers()
        expected = {"list.json"} | {page["file"] for page in load("list.json")["pages"]}
        expected |= {f"pr-{number}{suffix}.json" for number in numbers for suffix in PER_PR}
        expected |= {f"graphql/pr-{number}.json" for number in numbers}
        found = {path.relative_to(ROOT).as_posix() for path in ROOT.rglob("*.json")}
        self.assertEqual(sorted(found - expected), [], "undocumented corpus file")
        self.assertEqual(sorted(expected - found), [], "referenced file missing")

    def test_the_list_row_is_exactly_the_measured_shape(self):
        rows = [row for page in load("list.json")["pages"] for row in load(page["file"])]
        self.assertEqual(len(rows), load("list.json")["declared_total"])
        for row in rows:
            self.assertEqual(set(row), LIST_ROW_FIELDS, f"#{row['number']}")
            self.assertEqual(len(row), 36, f"#{row['number']}")
            self.assertIsInstance(row["body"], str, f"#{row['number']}")
            self.assertIn("ref", row["head"])
            self.assertIn("sha", row["head"])
            self.assertIn("ref", row["base"])
        populated = [row["number"] for row in rows if row["requested_reviewers"]]
        self.assertTrue(populated, "one list row must populate requested_reviewers")
        self.assertEqual(
            [reviewer["login"] for row in rows if row["number"] == 109
             for reviewer in row["requested_reviewers"]], ["BbBb"])
        self.assertEqual([row["number"] for row in rows if row["body"] == ""], [106],
                         "one PR has an empty body")
        # The detail-only fields are what force the second call.
        for row in rows:
            for key in ("additions", "deletions", "changed_files", "merged",
                        "mergeable_state", "merged_by", "commits"):
                self.assertNotIn(key, row, f"#{row['number']} walk row carries {key}")

    def test_the_pull_object_adds_exactly_the_detail_fields(self):
        for number in pr_numbers():
            pr = rest(number)
            self.assertEqual(set(pr), LIST_ROW_FIELDS | PR_DETAIL_FIELDS, f"#{number}")
            self.assertEqual(pr["commits"], 260 if number == 107
                             else len(served_commits(number)), f"#{number}")

    def test_the_list_row_agrees_with_the_pull_object(self):
        for page in load("list.json")["pages"]:
            for row in load(page["file"]):
                full = rest(row["number"])
                for key in LIST_ROW_FIELDS:
                    self.assertEqual(row[key], full[key], f"#{row['number']} {key}")

    def test_the_review_shape_is_the_measured_one(self):
        copilot: list[tuple[int, int]] = []
        for number in pr_numbers():
            for review in rest(number, "-reviews"):
                self.assertEqual(set(review), REVIEW_FIELDS, f"#{number}/{review['id']}")
                self.assertIn(review["state"],
                              {"APPROVED", "CHANGES_REQUESTED", "COMMENTED", "DISMISSED"})
                self.assertIn(review["user"]["type"], {"User", "Bot"})
                if review["is_copilot_code_review"]:
                    copilot.append((number, review["id"]))
                    self.assertEqual(review["user"]["type"], "Bot")
                    self.assertIsNotNone(review["copilot_code_review_effort"])
                else:
                    self.assertIsNone(review["copilot_code_review_effort"])
        self.assertEqual(copilot, [(105, 7013)], "one copilot review, and it is testable")

    def test_the_review_comment_shape_is_the_measured_one(self):
        for number in pr_numbers():
            for comment in rest(number, "-review-comments"):
                expected = REVIEW_COMMENT_FIELDS
                if "in_reply_to_id" in comment:
                    expected = REVIEW_COMMENT_FIELDS | {"in_reply_to_id"}
                self.assertEqual(set(comment), expected, f"#{number}/{comment['id']}")
                self.assertEqual(comment["side"], "RIGHT")
                self.assertEqual(comment["subject_type"], "line")
                self.assertTrue(comment["diff_hunk"].startswith("@@"))
        roots = [c for c in rest(101, "-review-comments") if "in_reply_to_id" not in c]
        replies = [c for c in rest(101, "-review-comments") if "in_reply_to_id" in c]
        self.assertEqual([c["id"] for c in roots], [501],
                         "a root has no in_reply_to_id field at all")
        self.assertEqual([(c["id"], c["in_reply_to_id"]) for c in replies], [(502, 501)])

    def test_the_conversation_comment_shape_is_the_measured_one(self):
        for number in pr_numbers():
            for comment in rest(number, "-comments"):
                self.assertEqual(set(comment), CONVERSATION_FIELDS, f"#{number}/{comment['id']}")

    def test_thread_resolution_is_a_boolean_with_no_timestamp_or_resolver(self):
        """The API answers resolved/not-resolved; it never names a time or a person.

        A fixture that carried one would teach the client to read a field that
        does not exist. THREAD.closed_at therefore comes from the observation
        instant (prd/104 §8.6), not from the forge.
        """
        forbidden = {"resolvedAt", "resolved_at", "resolvedBy", "resolved_by"}
        resolved: set[bool] = set()
        outdated: set[bool] = set()
        for number in pr_numbers():
            for thread in node(number)["reviewThreads"]["nodes"]:
                self.assertFalse(set(thread) & forbidden,
                                 f"#{number} thread invents {sorted(set(thread) & forbidden)}")
                self.assertIn("isResolved", thread, f"#{number}")
                self.assertEqual({key for key in thread if key.startswith("resolv")},
                                 set(), f"#{number}")
                resolved.add(thread["isResolved"])
                outdated.add(thread["isOutdated"])
        self.assertEqual(resolved, {True, False}, "both thread outcomes must stay testable")
        self.assertEqual(outdated, {True, False}, "and outdating too")
        for path in sorted((ROOT / "graphql").glob("*.json")):
            text = path.read_text(encoding="utf-8")
            for name in forbidden:
                self.assertNotIn(name, text, f"{path.name} carries {name}")

    def test_the_timeline_event_shape_is_the_measured_one(self):
        for number in pr_numbers():
            for event in rest(number, "-timeline"):
                typename, extra = TIMELINE_KINDS[event["event"]]
                self.assertTrue(typename)
                self.assertEqual(set(event), TIMELINE_BASE | extra,
                                 f"#{number} {event['event']}")
                for key in event:
                    self.assertFalse(key.startswith("before"), f"#{number} {key}")
                    self.assertFalse(key.startswith("old_"), f"#{number} {key}")
                if event["event"] in ("merged", "head_ref_force_pushed"):
                    self.assertIsNotNone(event["commit_id"])
                    self.assertIsNotNone(event["commit_url"])
                    self.assertNotIn("before_sha", event)
                    self.assertNotIn("old_sha", event)
        dismissal = next(event for event in rest(102, "-timeline")
                         if event["event"] == "review_dismissed")
        self.assertEqual(dismissal["dismissed_review"]["review_id"], 7004)
        self.assertEqual(dismissal["dismissed_review"]["state"], "dismissed")
        self.assertEqual(dismissal["review"]["state"], "dismissed")
        self.assertTrue(dismissal["dismissed_review"]["dismissal_message"])
        self.assertIsNone(dismissal["commit_id"], "a dismissal names no commit")

    def test_the_commit_row_shape_is_the_measured_one(self):
        for number in pr_numbers():
            for row in served_commits(number):
                self.assertEqual(set(row), COMMIT_FIELDS, f"#{number}/{row['sha']}")
                self.assertEqual(set(row["commit"]), COMMIT_INNER_FIELDS,
                                 f"#{number}/{row['sha']}")
                self.assertIn("sha", row["commit"]["tree"])
                self.assertIn("verified", row["commit"]["verification"])

    def test_the_ci_shapes_are_the_measured_ones(self):
        for number in pr_numbers():
            checks = rest(number, "-checks")
            self.assertEqual(set(checks), {"total_count", "check_runs"})
            self.assertEqual(checks["total_count"], len(checks["check_runs"]))
            for run in checks["check_runs"]:
                self.assertIn(run["status"], {"queued", "in_progress", "completed"})
                self.assertIn(run["conclusion"], {"success", "failure", "neutral",
                                                  "cancelled", "timed_out",
                                                  "action_required", "stale",
                                                  "skipped", None})
                self.assertTrue({"id", "name", "head_sha", "app", "output"} <= set(run))
            statuses = rest(number, "-status")
            self.assertEqual(set(statuses),
                             {"state", "statuses", "sha", "total_count", "repository",
                              "commit_url", "url"})
            self.assertIn(statuses["state"],
                          {"pending", "success", "failure", "error"})
            self.assertEqual(statuses["total_count"], len(statuses["statuses"]))
            for row in statuses["statuses"]:
                self.assertTrue({"context", "state", "created_at", "updated_at",
                                 "description", "target_url"} <= set(row))

    def test_one_pr_is_check_runs_only_and_one_is_legacy_status_only(self):
        runs_only = [n for n in pr_numbers()
                     if rest(n, "-checks")["check_runs"]
                     and not rest(n, "-status")["statuses"]]
        legacy_only = [n for n in pr_numbers()
                       if not rest(n, "-checks")["check_runs"]
                       and rest(n, "-status")["statuses"]]
        self.assertIn(101, runs_only, "check runs map to build events on their own")
        self.assertEqual(sorted(legacy_only), [104, 106],
                         "the legacy status mapping needs its own PR")
        self.assertEqual(rest(104, "-status")["state"], "success")
        self.assertEqual(rest(106, "-status")["state"], "pending")
        self.assertEqual(rest(104, "-checks")["total_count"], 0)

    def test_every_commit_id_is_a_git_sha(self):
        shas: list[str] = []
        for number in pr_numbers():
            pr = rest(number)
            shas += [pr["head"]["sha"], pr["base"]["sha"]]
            shas += [row["sha"] for row in served_commits(number)]
            shas += [rev["commit_id"] for rev in rest(number, "-reviews")]
            for comment in rest(number, "-review-comments"):
                shas += [comment["commit_id"], comment["original_commit_id"]]
            if pr["merge_commit_sha"]:
                shas.append(pr["merge_commit_sha"])
            for run in rest(number, "-checks")["check_runs"]:
                shas.append(run["head_sha"])
            for event in rest(number, "-timeline"):
                if event["commit_id"]:
                    shas.append(event["commit_id"])
        offenders = sorted({value for value in shas if not SHA.match(value or "")})
        self.assertEqual(offenders, [])

    def test_the_head_sha_is_the_last_served_commit(self):
        for number in pr_numbers():
            head = rest(number)["head"]["sha"]
            served = [row["sha"] for row in served_commits(number)]
            self.assertEqual(head, served[-1], f"#{number}")
            self.assertEqual(node(number)["headRefOid"], head, f"#{number}")

    def test_paging_is_updated_at_descending_and_complete(self):
        rows = [row for page in load("list.json")["pages"] for row in load(page["file"])]
        self.assertEqual(len(rows), load("list.json")["declared_total"])
        self.assertEqual([row["number"] for row in rows], pr_numbers())
        stamps = [row["updated_at"] for row in rows]
        self.assertEqual(stamps, sorted(stamps, reverse=True))
        self.assertEqual(len({row["number"] for row in rows}), len(rows))


class RestGraphqlParityTests(unittest.TestCase):
    """One PR, two API shapes, the same facts. A drift in either file fails here."""

    def test_the_pr_object_agrees(self):
        for number in pr_numbers():
            pr, gql = rest(number), node(number)
            self.assertEqual(gql["title"], pr["title"], f"#{number}")
            self.assertEqual(gql["body"], pr["body"], f"#{number}")
            self.assertEqual(gql["url"], pr["html_url"], f"#{number}")
            self.assertEqual(gql["additions"], pr["additions"], f"#{number}")
            self.assertEqual(gql["deletions"], pr["deletions"], f"#{number}")
            self.assertEqual(gql["changedFiles"], pr["changed_files"], f"#{number}")
            self.assertEqual(gql["isDraft"], pr["draft"], f"#{number}")
            self.assertEqual(gql["merged"], pr["merged"], f"#{number}")
            self.assertEqual(gql["mergedAt"], pr["merged_at"], f"#{number}")
            self.assertEqual(gql["closedAt"], pr["closed_at"], f"#{number}")
            self.assertEqual(gql["createdAt"], pr["created_at"], f"#{number}")
            self.assertEqual(gql["updatedAt"], pr["updated_at"], f"#{number}")
            self.assertEqual(gql["headRefName"], pr["head"]["ref"], f"#{number}")
            self.assertEqual(gql["baseRefName"], pr["base"]["ref"], f"#{number}")
            self.assertEqual(gql["mergeStateStatus"], MERGE_STATE[pr["mergeable_state"]],
                             f"#{number}")
            self.assertEqual(gql["mergeable"], pr["mergeable"], f"#{number}")
            self.assertEqual(gql["author"]["login"], pr["user"]["login"], f"#{number}")
            merged_by = pr["merged_by"]["login"] if pr["merged_by"] else None
            gql_merged_by = gql["mergedBy"]["login"] if gql["mergedBy"] else None
            self.assertEqual(gql_merged_by, merged_by, f"#{number}")
            gql_commit = gql["mergeCommit"]["oid"] if gql["mergeCommit"] else None
            self.assertEqual(gql_commit, pr["merge_commit_sha"], f"#{number}")
            expected_state = ("MERGED" if pr["merged"]
                              else ("CLOSED" if pr["state"] == "closed" else "OPEN"))
            self.assertEqual(gql["state"], expected_state, f"#{number}")

    def test_reviews_agree(self):
        for number in pr_numbers():
            rows = rest(number, "-reviews")
            gql = node(number)["reviews"]
            self.assertEqual(gql["totalCount"], len(rows), f"#{number}")
            self.assertEqual([r["databaseId"] for r in gql["nodes"]],
                             [r["id"] for r in rows], f"#{number}")
            self.assertEqual([r["state"] for r in gql["nodes"]],
                             [r["state"] for r in rows], f"#{number}")
            self.assertEqual([r["submittedAt"] for r in gql["nodes"]],
                             [r["submitted_at"] for r in rows], f"#{number}")
            self.assertEqual([r["author"]["login"] for r in gql["nodes"]],
                             [r["user"]["login"] for r in rows], f"#{number}")
            self.assertEqual([r["commit"]["oid"] for r in gql["nodes"]],
                             [r["commit_id"] for r in rows], f"#{number}")
            self.assertEqual([r["body"] for r in gql["nodes"]],
                             [r["body"] for r in rows], f"#{number}")

    def test_review_threads_and_both_comment_kinds_agree(self):
        for number in pr_numbers():
            comments = rest(number, "-review-comments")
            threads = node(number)["reviewThreads"]
            flat = [comment for thread in threads["nodes"]
                    for comment in thread["comments"]["nodes"]]
            self.assertEqual(len(flat), len(comments), f"#{number}")
            self.assertEqual(sorted(c["id"] for c in flat),
                             sorted(c["node_id"] for c in comments), f"#{number}")
            by_node = {comment["id"]: comment for comment in flat}
            for row in comments:
                gql = by_node[row["node_id"]]
                self.assertEqual(gql["body"], row["body"], f"#{number}/{row['id']}")
                self.assertEqual(gql["path"], row["path"], f"#{number}/{row['id']}")
                self.assertEqual(gql["createdAt"], row["created_at"], f"#{number}/{row['id']}")
                self.assertEqual(gql["author"]["login"], row["user"]["login"],
                                 f"#{number}/{row['id']}")
                reply = gql["replyTo"]["id"] if gql["replyTo"] else None
                expected = next((c["node_id"] for c in comments
                                 if c["id"] == row.get("in_reply_to_id")), None)
                self.assertEqual(reply, expected, f"#{number}/{row['id']}")

            roots = [row for row in comments if "in_reply_to_id" not in row]
            self.assertEqual(threads["totalCount"], len(roots), f"#{number}")
            self.assertEqual(len(threads["nodes"]), len(roots), f"#{number}")
            for thread in threads["nodes"]:
                self.assertIsInstance(thread["isResolved"], bool, f"#{number}")
                self.assertIsInstance(thread["isOutdated"], bool, f"#{number}")
                self.assertEqual(set(thread), {"id", "isResolved", "isOutdated", "path",
                                               "line", "comments"}, f"#{number}")
                nodes = thread["comments"]["nodes"]
                self.assertIsNone(nodes[0]["replyTo"], f"#{number} thread root")
                for comment in nodes[1:]:
                    self.assertIsNotNone(comment["replyTo"], f"#{number} reply")

            conversation = rest(number, "-comments")
            gql_comments = node(number)["comments"]
            self.assertEqual(sorted(c["databaseId"] for c in gql_comments["nodes"]),
                             sorted(c["id"] for c in conversation), f"#{number}")
            self.assertEqual(sorted(c["id"] for c in gql_comments["nodes"]),
                             sorted(c["node_id"] for c in conversation), f"#{number}")
            self.assertEqual([c["body"] for c in gql_comments["nodes"]],
                             [c["body"] for c in conversation], f"#{number}")
            self.assertEqual([c["createdAt"] for c in gql_comments["nodes"]],
                             [c["created_at"] for c in conversation], f"#{number}")
            self.assertEqual(rest(number)["comments"], len(conversation), f"#{number}")
            self.assertEqual(rest(number)["review_comments"], len(comments), f"#{number}")

    def test_commits_agree_including_the_declared_total(self):
        for number in pr_numbers():
            rows = served_commits(number)
            gql = node(number)["commits"]
            self.assertEqual([c["sha"] for c in rows],
                             [c["commit"]["oid"] for c in gql["nodes"]], f"#{number}")
            self.assertEqual([c["commit"]["message"] for c in rows],
                             [c["commit"]["message"] for c in gql["nodes"]], f"#{number}")
            self.assertEqual([c["commit"]["author"]["date"] for c in rows],
                             [c["commit"]["authoredDate"] for c in gql["nodes"]],
                             f"#{number}")
            self.assertEqual(len(gql["nodes"]), len(rows), f"#{number}")
            self.assertEqual(gql["totalCount"], rest(number)["commits"], f"#{number}")
            if not isinstance(load(f"pr-{number}-commits.json"), dict):
                self.assertEqual(gql["totalCount"], len(rows), f"#{number}")

    def test_check_runs_and_statuses_agree(self):
        for number in pr_numbers():
            checks = rest(number, "-checks")
            statuses = rest(number, "-status")
            head = node(number)["headCommit"]
            self.assertEqual(head["oid"], rest(number)["head"]["sha"], f"#{number}")

            runs = [run for suite in head["checkSuites"]["nodes"]
                    for run in suite["checkRuns"]["nodes"]]
            self.assertEqual([run["databaseId"] for run in runs],
                             [run["id"] for run in checks["check_runs"]], f"#{number}")
            self.assertEqual([run["name"] for run in runs],
                             [run["name"] for run in checks["check_runs"]], f"#{number}")
            self.assertEqual([run["conclusion"] for run in runs],
                             [(run["conclusion"] or "").upper() or None
                              for run in checks["check_runs"]], f"#{number}")
            for suite in head["checkSuites"]["nodes"]:
                self.assertEqual(suite["checkRuns"]["totalCount"],
                                 len(suite["checkRuns"]["nodes"]), f"#{number}")

            contexts = head["statusCheckRollup"]["contexts"]
            legacy = [c for c in contexts["nodes"] if c["__typename"] == "StatusContext"]
            self.assertEqual([c["context"] for c in legacy],
                             [row["context"] for row in statuses["statuses"]], f"#{number}")
            self.assertEqual([c["state"] for c in legacy],
                             [row["state"].upper() for row in statuses["statuses"]],
                             f"#{number}")
            self.assertEqual(contexts["totalCount"],
                             len(checks["check_runs"]) + len(statuses["statuses"]),
                             f"#{number}")

    def test_the_timeline_agrees_event_for_event(self):
        for number in pr_numbers():
            rows = rest(number, "-timeline")
            gql = node(number)["timelineItems"]
            self.assertEqual(gql["totalCount"], len(rows), f"#{number}")
            self.assertEqual([TIMELINE_KINDS[row["event"]][0] for row in rows],
                             [event["__typename"] for event in gql["nodes"]], f"#{number}")
            self.assertEqual([row["created_at"] for row in rows],
                             [event["createdAt"] for event in gql["nodes"]], f"#{number}")
            self.assertEqual([row["actor"]["login"] for row in rows],
                             [event["actor"]["login"] for event in gql["nodes"]],
                             f"#{number}")

    def test_dismissals_carry_their_review_and_commit(self):
        for number in pr_numbers():
            dismissed = [event for event in rest(number, "-timeline")
                         if event["event"] == "review_dismissed"]
            gql = [event for event in node(number)["timelineItems"]["nodes"]
                   if event["__typename"] == "ReviewDismissedEvent"]
            self.assertEqual(len(dismissed), len(gql), f"#{number}")
            for row, event in zip(dismissed, gql):
                review_id = row["dismissed_review"]["review_id"]
                self.assertEqual(event["pullRequestReview"]["databaseId"], review_id,
                                 f"#{number}")
                self.assertEqual(event["previousReviewState"], "APPROVED", f"#{number}")
                review = next(r for r in rest(number, "-reviews") if r["id"] == review_id)
                self.assertEqual(review["state"], "DISMISSED", f"#{number}")

    def test_force_pushes_name_only_the_new_head(self):
        for number in pr_numbers():
            served = [row["sha"] for row in served_commits(number)]
            events = [event for event in rest(number, "-timeline")
                      if event["event"] == "head_ref_force_pushed"]
            gql = [event for event in node(number)["timelineItems"]["nodes"]
                   if event["__typename"] == "HeadRefForcePushedEvent"]
            self.assertEqual(len(events), len(gql), f"#{number}")
            for row, event in zip(events, gql):
                self.assertIn(row["commit_id"], served, f"#{number}: the new head")
                self.assertEqual(event["commit"]["oid"], row["commit_id"], f"#{number}")
                self.assertNotIn("beforeCommit", event, f"#{number}")
                self.assertNotIn("afterCommit", event, f"#{number}")


#: PR 103's two force-push heads, in event order (its served commits).
HEADS_103 = [row["sha"] for row in served_commits(103)]


class StoryTests(unittest.TestCase):
    """The corpus tells every story the PRD's phase tests need."""

    def test_101_opened_and_merged_with_a_resolved_thread(self):
        pr = rest(101)
        self.assertTrue(pr["merged"])
        self.assertEqual(pr["merged_by"]["login"], "AaAa")
        self.assertEqual(pr["state"], "closed")
        self.assertEqual(pr["mergeable_state"], "unknown")
        self.assertEqual([r["state"] for r in rest(101, "-reviews")], ["APPROVED", "COMMENTED"])
        threads = node(101)["reviewThreads"]["nodes"]
        self.assertEqual([(t["isResolved"], t["isOutdated"]) for t in threads], [(True, True)])
        self.assertIs(threads[0]["isResolved"], True, "resolution is a boolean, nothing more")
        self.assertEqual(len(threads[0]["comments"]["nodes"]), 2)

        kinds = [event["event"] for event in rest(101, "-timeline")]
        self.assertEqual(kinds, ["review_requested", "review_requested", "reviewed",
                                 "merged", "closed", "head_ref_deleted"])
        merged = rest(101, "-timeline")[3]
        self.assertEqual(merged["commit_id"], pr["merge_commit_sha"])
        self.assertEqual(rest(101, "-timeline")[2]["state"], "approved")
        self.assertEqual(len(rest(101, "-comments")), 1, "the general comment kind is read")
        self.assertEqual(rest(101, "-checks")["check_runs"][0]["head_sha"], pr["head"]["sha"])

    def test_102_reviewer_added_then_removed_and_an_approval_dismissed(self):
        events = rest(102, "-timeline")
        self.assertEqual([event["event"] for event in events],
                         ["review_requested", "review_requested",
                          "review_request_removed", "review_dismissed"])
        self.assertEqual(events[0]["requested_reviewer"]["login"], "BbBb")
        self.assertEqual(events[1]["requested_reviewer"]["login"], "CcCc")
        self.assertEqual(events[2]["requested_reviewer"]["login"], "CcCc")
        readers = [row["login"] for row in rest(102)["requested_reviewers"]]
        self.assertNotIn("CcCc", readers, "the removal is reflected in the roster")
        dismissal = events[3]
        self.assertEqual(dismissal["actor"]["login"], "AaAa")
        self.assertEqual(dismissal["dismissed_review"]["review_id"], 7004)
        self.assertEqual(dismissal["dismissed_review"]["dismissal_commit_id"],
                         rest(102)["head"]["sha"],
                         "the dismissal names the head that caused it")
        self.assertEqual(rest(102, "-reviews")[1]["state"], "DISMISSED")
        self.assertEqual(node(102)["reviewDecision"], None)

    def test_103_head_moved_twice_and_the_old_shas_are_unreachable(self):
        replay = GithubReplay()
        served = [row["sha"] for row in served_commits(103)]
        referenced = [row["commit_id"] for row in rest(103, "-reviews")]
        self.assertEqual(len(referenced), 2, "two heads, two reviews")
        unreachable = replay.unreachable_shas(103)
        self.assertEqual(sorted(unreachable), sorted(referenced))
        self.assertFalse(set(unreachable) & set(served))

        pushes = replay.force_pushes(103)
        self.assertEqual(len(pushes), 2, "the head moved twice")
        self.assertEqual([event["commit_id"] for event in pushes], HEADS_103)
        self.assertEqual(pushes[1]["commit_id"], rest(103)["head"]["sha"],
                         "the last event names the current head")
        for event in pushes:
            self.assertNotIn("before_sha", event)
            self.assertNotIn("old_sha", event)

        for sha in unreachable:
            answer = replay.get(f"/repos/demo/widget/commits/{sha}/check-runs")
            self.assertEqual(answer.status, 404, "an old head is simply gone")

    def test_104_changes_requested_then_approved(self):
        reviews = rest(104, "-reviews")
        self.assertEqual([r["state"] for r in reviews], ["CHANGES_REQUESTED", "APPROVED"])
        self.assertEqual({r["user"]["login"] for r in reviews}, {"BbBb"}, "a re-review")
        self.assertEqual([t["isResolved"] for t in node(104)["reviewThreads"]["nodes"]],
                         [False, True], "one open thread, one resolved")
        self.assertEqual([event["state"] for event in rest(104, "-timeline")
                          if event["event"] == "reviewed"],
                         ["changes_requested", "approved"])
        self.assertEqual(node(104)["reviewDecision"], "APPROVED")

    def test_105_draft_became_ready(self):
        self.assertFalse(rest(105)["draft"])
        kinds = [event["event"] for event in rest(105, "-timeline")]
        self.assertIn("ready_for_review", kinds)
        self.assertIn("converted_to_draft", kinds)
        self.assertEqual(kinds.count("ready_for_review"), 2, "drafted again, then ready again")
        self.assertFalse(node(105)["isDraft"])
        self.assertEqual(node(105)["reviewDecision"], "REVIEW_REQUIRED",
                         "a copilot comment is a review, not an approval")
        copilot = [r for r in rest(105, "-reviews") if r["is_copilot_code_review"]]
        self.assertEqual(len(copilot), 1, "a copilot review is just a bot review here")

    def test_106_was_reopened(self):
        kinds = [event["event"] for event in rest(106, "-timeline")]
        self.assertEqual(kinds[:4], ["closed", "head_ref_deleted", "reopened",
                                     "head_ref_restored"])
        self.assertEqual(rest(106)["state"], "open")
        self.assertFalse(rest(106)["merged"])
        self.assertEqual(rest(106, "-reviews"), [])
        self.assertEqual(rest(106, "-checks")["total_count"], 0)
        self.assertEqual(rest(106, "-status")["state"], "pending")

    def test_107_declares_the_commit_fallback(self):
        self.assertEqual(rest(107)["commits"], 260)
        self.assertGreater(rest(107)["commits"], 250)
        served = served_commits(107)
        self.assertLess(len(served), 260, "the file is small; the total is declared")
        envelope = load("pr-107-commits.json")
        self.assertTrue(envelope["truncated"])
        self.assertEqual(envelope["commits_total"], 260)
        gql = node(107)["commits"]
        self.assertEqual(gql["totalCount"], 260)
        self.assertEqual(len(gql["nodes"]), len(served))
        self.assertTrue(gql["pageInfo"]["hasNextPage"], "the client must walk further")
        for number in pr_numbers():
            if number == 107:
                continue
            self.assertIsInstance(load(f"pr-{number}-commits.json"), list,
                                  f"#{number} is not truncated")
            self.assertFalse(node(number)["commits"]["pageInfo"]["hasNextPage"])

    def test_108_has_a_bot_comment_and_a_bot_dismissal(self):
        bots = [comment for comment in rest(108, "-comments")
                if comment["user"]["type"] == "Bot"]
        self.assertEqual(len(bots), 1)
        self.assertEqual(bots[0]["user"]["login"], "demo-bot[bot]")
        self.assertTrue(bots[0]["user"]["login"].endswith("[bot]"))
        dismissal = next(event for event in rest(108, "-timeline")
                         if event["event"] == "review_dismissed")
        self.assertEqual(dismissal["actor"]["type"], "Bot")
        self.assertEqual(dismissal["actor"]["login"], "stale-bot[bot]")
        self.assertEqual(rest(108, "-reviews")[1]["user"]["type"], "Bot",
                         "a bot review is a review too")

    def test_109_has_no_ticket_key_for_the_pre_filter(self):
        pr = rest(109)
        for field, value in (("title", pr["title"]),
                             ("head.ref", pr["head"]["ref"]),
                             ("body", pr["body"])):
            self.assertIsNone(TICKET.search(value), f"#{109} {field} carries a key: {value}")
        # The control: every other PR is caught by the same recipe, and a PR with
        # no key is exactly what must cost one list row and zero detail calls.
        keyed = [number for number in pr_numbers()
                 if number != 109 and TICKET.search(rest(number)["title"]
                                                    + " " + rest(number)["head"]["ref"])]
        self.assertEqual(sorted(keyed), [101, 102, 103, 104, 105, 106, 107, 108])
        # And the pre-filter reads the walk row, so that row must carry it too.
        row = next(row for page in load("list.json")["pages"] for row in load(page["file"])
                   if row["number"] == 109)
        self.assertIsNone(TICKET.search(row["title"] + " " + row["head"]["ref"] + " "
                                        + row["body"]))
        self.assertEqual(node(109)["reviewDecision"], "REVIEW_REQUIRED")

    def test_the_corpus_covers_every_timeline_kind_it_maps(self):
        seen = {event["event"] for number in pr_numbers()
                for event in rest(number, "-timeline")}
        self.assertEqual(seen, set(TIMELINE_KINDS))


class ReplayTests(unittest.TestCase):
    """The transport: budget, paging, conditional requests, rate limiting."""

    def test_an_unknown_route_raises_a_clear_error(self):
        replay = GithubReplay()
        with self.assertRaises(GithubFixtureError) as caught:
            replay.get("/repos/demo/widget/pulls/101/files")
        self.assertIn("pulls/101/files", str(caught.exception))
        self.assertEqual(replay.request_count, 1, "the attempt is still a request")

    def test_an_unknown_pull_number_raises(self):
        replay = GithubReplay()
        with self.assertRaises(GithubFixtureError) as caught:
            replay.get("/repos/demo/widget/pulls/999")
        self.assertIn("999", str(caught.exception))
        self.assertIn("101", str(caught.exception))

    def test_a_foreign_repository_raises(self):
        replay = GithubReplay()
        with self.assertRaises(GithubFixtureError) as caught:
            replay.get("/repos/other/repo/pulls")
        self.assertIn("demo/widget", str(caught.exception))

    def test_an_unknown_commit_sha_is_a_404_not_an_error(self):
        replay = GithubReplay()
        answer = replay.get(f"/repos/demo/widget/commits/{'0' * 40}/status")
        self.assertEqual(answer.status, 404)
        self.assertFalse(answer.ok)
        self.assertEqual(answer.json()["message"], "Not Found")

    def test_every_request_is_logged(self):
        replay = GithubReplay()
        head = replay.pr(101)["head"]["sha"]
        replay.get("/repos/demo/widget/pulls", {"state": "all", "per_page": 100})
        replay.get("/repos/demo/widget/pulls/101")
        replay.get(f"/repos/demo/widget/commits/{head}/check-runs")
        self.assertEqual(replay.request_count, 3)
        self.assertEqual([method for method, _ in replay.calls], ["GET", "GET", "GET"])
        self.assertIn("state=all", replay.requests[0])

    def test_paging_follows_the_link_header(self):
        replay = GithubReplay()
        walked = list(iter_pages(replay, "/repos/demo/widget/pulls",
                                 {"state": "all", "sort": "updated", "direction": "desc",
                                  "per_page": 100}))
        self.assertEqual([row["number"] for row in walked], pr_numbers())
        self.assertEqual(len(walked), replay.declared_total)
        self.assertEqual(replay.request_count, 2, "one request per page, no more")
        first_params = dict(part.split("=", 1)
                            for part in replay.requests[0].split("?")[1].split("&"))
        self.assertNotIn("page", first_params, "the first page names no page number")
        second = replay.requests[1]
        self.assertIn("page=2", second)
        self.assertIn("sort=updated", second, "the walk's parameters survive paging")

    def test_the_last_page_has_no_next_link(self):
        replay = GithubReplay()
        last = replay.get("/repos/demo/widget/pulls", {"per_page": 5, "page": 2})
        self.assertIsNone(last.next_url)
        self.assertIn("prev", last.links)
        beyond = replay.get("/repos/demo/widget/pulls", {"per_page": 5, "page": 3})
        self.assertEqual(beyond.json(), [], "page past the end is empty, not an error")
        self.assertIsNone(beyond.next_url)

    def test_a_matching_etag_answers_304(self):
        replay = GithubReplay()
        first = replay.get("/repos/demo/widget/pulls/101")
        self.assertEqual(first.status, 200)
        self.assertTrue(first.etag)

        again = replay.get("/repos/demo/widget/pulls/101",
                           headers={"If-None-Match": first.etag})
        self.assertEqual(again.status, 304)
        self.assertIsNone(again.body)
        self.assertEqual(again.etag, first.etag)
        self.assertEqual(replay.not_modified, [replay.requests[-1]])

        stale = replay.get("/repos/demo/widget/pulls/101",
                           headers={"If-None-Match": 'W/"not-the-etag"'})
        self.assertEqual(stale.status, 200)
        self.assertIsNotNone(stale.json())

    def test_the_etag_cache_is_per_url_and_survives_a_reset(self):
        replay = GithubReplay()
        replay.get("/repos/demo/widget/pulls/101")
        replay.get("/repos/demo/widget/pulls/102")
        self.assertEqual(len(replay.etags), 2)
        etags = dict(replay.etags)
        replay.reset()
        self.assertEqual(replay.request_count, 0)
        self.assertEqual(replay.etags, etags, "a rerun revalidates instead of refetching")
        replay.reset(keep_etags=False)
        self.assertEqual(replay.etags, {})

    def test_the_rate_limit_hook_fires_on_the_nth_request_then_recovers(self):
        replay = GithubReplay(rate_limit_after=3)
        statuses = [replay.get("/repos/demo/widget/pulls/101").status for _ in range(4)]
        self.assertEqual(statuses, [200, 200, 403, 200])
        self.assertEqual(len(replay.throttled), 1)
        self.assertEqual(replay.throttled[0], replay.requests[2])
        self.assertEqual(replay.request_count, 4, "the refusal consumes a request")

    def test_the_refusal_carries_retry_after_and_a_message(self):
        replay = GithubReplay(rate_limit_after=1)
        answer = replay.get("/repos/demo/widget/pulls")
        self.assertEqual(answer.status, 403)
        self.assertEqual(answer.retry_after, 1)
        self.assertEqual(answer.header("x-ratelimit-remaining"), "0")
        self.assertIn("secondary rate limit", answer.json()["message"])
        recovered = replay.get("/repos/demo/widget/pulls")
        self.assertEqual(recovered.status, 200)
        self.assertIsNotNone(recovered.next_url)

    def test_the_hook_is_silent_by_default(self):
        replay = GithubReplay()
        self.assertEqual([replay.get("/repos/demo/widget/pulls").status for _ in range(5)],
                         [200] * 5)
        self.assertEqual(replay.throttled, [])

    def test_a_graphql_batch_answers_five_pulls_in_one_request(self):
        replay = GithubReplay()
        query = (
            "query($owner: String!, $repo: String!) {"
            " repository(owner: $owner, name: $repo) {"
            "   p101: pullRequest(number: 101) { number }"
            "   p102: pullRequest(number: 102) { number }"
            "   p103: pullRequest(number: 103) { number }"
            "   p104: pullRequest(number: 104) { number }"
            "   p105: pullRequest(number: 105) { number }"
            " } }"
        )
        answer = replay.graphql(query, {"owner": "demo", "repo": "widget"})
        self.assertEqual(answer.status, 200)
        data = answer.json()["data"]["repository"]
        self.assertEqual(sorted(data), ["p101", "p102", "p103", "p104", "p105"])
        self.assertEqual(data["p101"]["number"], 101)
        self.assertEqual(replay.request_count, 1, "five PRs, one round trip")

    def test_a_graphql_variables_list_is_served_too(self):
        replay = GithubReplay()
        answer = replay.graphql("query($numbers: [Int!]!) { repository { pullRequest } }",
                                {"numbers": [106, 107]})
        self.assertEqual(sorted(answer.json()["data"]["repository"]), ["pr106", "pr107"])

    def test_graphql_without_a_pull_request_raises(self):
        replay = GithubReplay()
        with self.assertRaises(GithubFixtureError):
            replay.graphql("query { viewer { login } }")

    def test_the_truncated_commits_envelope_is_unwrapped(self):
        replay = GithubReplay()
        rows = replay.get("/repos/demo/widget/pulls/107/commits").json()
        self.assertIsInstance(rows, list, "a collection is always a list to a caller")
        self.assertEqual(len(rows), 3)
        self.assertEqual(replay.commits_total(107), 260)
        self.assertTrue(replay.truncated(107))
        self.assertEqual(replay.commits_total(101), 2)
        self.assertFalse(replay.truncated(101))

    def test_legacy_statuses_can_be_read_as_a_list(self):
        replay = GithubReplay()
        head = replay.pr(104)["head"]["sha"]
        combined = replay.get(f"/repos/demo/widget/commits/{head}/status").json()
        listed = replay.get(f"/repos/demo/widget/commits/{head}/statuses").json()
        self.assertEqual(listed, combined["statuses"])
        self.assertEqual(combined["state"], "success")

    def test_the_force_push_events_are_servable_from_the_timeline(self):
        replay = GithubReplay()
        answer = replay.get("/repos/demo/widget/issues/103/timeline")
        pushes = [event for event in answer.json()
                  if event["event"] == "head_ref_force_pushed"]
        self.assertEqual(len(pushes), 2)
        self.assertEqual(pushes[-1]["commit_id"], replay.pr(103)["head"]["sha"])
        self.assertEqual(replay.force_pushes(103), pushes)

    def test_the_helper_is_stdlib_only(self):
        source = Path("tests/github_fixture.py").read_text(encoding="utf-8")
        modules = set()
        for tree in ast.walk(ast.parse(source)):
            if isinstance(tree, ast.Import):
                modules |= {alias.name.split(".")[0] for alias in tree.names}
            elif isinstance(tree, ast.ImportFrom) and tree.level == 0 and tree.module:
                modules.add(tree.module.split(".")[0])
        external = sorted(modules - set(sys.stdlib_module_names))
        self.assertEqual(external, [], "the ingest side is stdlib only (prd/104 §6)")

    def test_the_fixture_root_is_the_committed_corpus(self):
        self.assertEqual(FIXTURE_ROOT, ROOT)
        self.assertTrue((ROOT / "list.json").is_file())


if __name__ == "__main__":
    unittest.main()
