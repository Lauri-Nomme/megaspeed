"""prd/104 phase 0: the neutral activity contract and its DC adapter.

``tests/test_ingest_parity.py`` proves the *outcome* on two corpora (40
synthetic PRs and a DC 9.x capture) row for row. That is the acceptance test,
and it is the only thing that can prove history was not rewritten. It is not
enough on its own, because it proves nothing about the paths those two corpora
happen not to walk:

* DC actions the corpora never produce (an inline ``BUILD_STATUS``, ``DECLINED``
  on a PR that also comments, ``REVIEWED``, a deleted comment, an ``UPDATED``
  that is neither a roster change nor a rescope, an unknown action);
* the *shape* of the contract itself — that ``KINDS`` is closed, that an
  ``Activity`` refuses a label outside it, that natural ids keep the
  ``act:<id>`` shape the event keys embed, and that one roster change becomes
  one activity per person;
* the quirks as **decisions**, not as effects: a roster change outranks a
  rescope on the same ``UPDATED``, a target-only move is a push, and an
  ``UNAPPROVED``'s ``cause`` depends on what came before it in the stream;
* neutrality: the reducer consumes a hand-built ``Activity`` list (no DC dict
  anywhere) exactly as it consumes the adapter's output.

Each test below therefore pins one decision, and the parity goldens pin the
history those decisions produce.
"""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from ingest import forge
from ingest.bitbucket import PullRequest
from ingest.config import Config
from ingest.forge import Activity, dc_activities
from ingest.pipeline import KeyFilter, Reducer, Stats
from ingest.pseudonym import IdentityTable
from ingest.timeutil import to_naive_utc

AS_OF = datetime(2026, 11, 15, 12, 0, 0)
T0 = 1_790_000_000_000  # epoch ms
MINUTE = 60_000
HASH_A = "a" * 40
HASH_B = "b" * 40
HASH_C = "c" * 40

ADA = {"name": "ada", "displayName": "Ada Lovelace", "type": "NORMAL"}
GRACE = {"name": "grace", "displayName": "Grace Hopper", "type": "NORMAL"}
ALAN = {"name": "alan", "displayName": "Alan Turing", "type": "NORMAL"}


def _activity(activity_id: int, action: str, offset: int, user: dict | None = None,
              **extra) -> dict:
    payload = {"id": activity_id, "createdDate": T0 + offset * MINUTE, "action": action, **extra}
    if user is not None:
        payload["user"] = user
    return payload


def _pr(activities: list[dict], *, commits: list[dict] | None = None) -> PullRequest:
    pr = {
        "id": 1,
        "state": "OPEN",
        "createdDate": T0,
        "fromRef": {"latestCommit": HASH_A, "displayId": "feature/PROJ-1-thing"},
        "author": {"user": ADA},
    }
    pull = PullRequest("ENG", "platform", pr, commits or [])
    pull.activities = activities
    return pull


def _chat(comment_id: int = 101, *, text: str = "the cache key is stale",
          **extra) -> dict:
    comment = {
        "id": comment_id,
        "text": text,
        "author": GRACE,
        "severity": "NORMAL",
        "state": "OPEN",
        "threadResolved": False,
        "comments": [],
        **extra,
    }
    return comment


# --------------------------------------------------------------------------- #
# the contract itself
# --------------------------------------------------------------------------- #
class ActivityContractTests(unittest.TestCase):
    def test_kinds_is_the_closed_prd_vocabulary(self):
        self.assertEqual(
            forge.KINDS,
            {
                "opened", "pushed", "commented", "approved", "approval_lost",
                "changes_requested", "review_requested", "review_unrequested",
                "review_submitted", "merged", "declined", "reopened", "drafted",
                "ready", "build",
            },
        )

    def test_an_activity_refuses_a_label_outside_the_vocabulary(self):
        # An adapter that invents a label is the failure mode the closed set
        # exists to stop: it must be a crash here, never a free-text event.
        with self.assertRaises(ValueError):
            Activity("rescoped", AS_OF, ADA, "act:1", {}, {})

    def test_source_id_reads_the_raw_record_and_survives_its_absence(self):
        self.assertEqual(Activity("opened", AS_OF, ADA, "act:7", {}, {"id": 7}).source_id, 7)
        self.assertIsNone(Activity("opened", AS_OF, ADA, "act:7", {}, None).source_id)

    def test_an_activity_is_immutable(self):
        activity = Activity("approved", AS_OF, ADA, "act:1", {}, {"id": 1})
        with self.assertRaises(Exception):
            activity.kind = "declined"  # type: ignore[misc]


# --------------------------------------------------------------------------- #
# one DC action -> one kind (the dispatch table)
# --------------------------------------------------------------------------- #
class ActionMappingTests(unittest.TestCase):
    def kinds(self, *activities: dict) -> list[str]:
        return [a.kind for a in dc_activities(_pr(list(activities)))]

    def test_the_plain_actions_map_one_to_one(self):
        cases = {
            "OPENED": "opened",
            "RESCOPED": "pushed",
            "COMMENTED": "commented",
            "APPROVED": "approved",
            "UNAPPROVED": "approval_lost",
            "NEEDS_WORK": "changes_requested",
            "REVIEWED": "review_submitted",
            "MERGED": "merged",
            "DECLINED": "declined",
            "BUILD_STATUS": "build",
        }
        for offset, (action, kind) in enumerate(sorted(cases.items())):
            with self.subTest(action=action):
                extra = {}
                if action == "COMMENTED":
                    extra["comment"] = _chat()
                if action == "RESCOPED":
                    extra = {"fromHash": HASH_B, "previousFromHash": HASH_A}
                if action == "MERGED":
                    extra = {"commit": {"id": HASH_C}}
                if action == "BUILD_STATUS":
                    extra = {"buildStatus": {"state": "SUCCESSFUL"}}
                self.assertEqual(
                    self.kinds(_activity(offset + 1, action, offset, ADA, **extra)), [kind]
                )

    def test_an_unknown_action_is_dropped_not_guessed(self):
        self.assertEqual(
            self.kinds(
                _activity(1, "OPENED", 0, ADA),
                _activity(2, "REVIEWER_UPDATED", 1, ADA, addedReviewers=[GRACE]),
                _activity(3, "APPROVED", 2, GRACE),
            ),
            ["opened", "approved"],
        )

    def test_a_deleted_comment_is_not_dialogue(self):
        self.assertEqual(
            self.kinds(
                _activity(1, "COMMENTED", 0, GRACE, comment=_chat(), commentAction="DELETED"),
                _activity(2, "COMMENTED", 1, GRACE, comment=_chat(102), commentAction="ADDED"),
            ),
            ["commented"],
        )

    def test_an_edit_stays_in_the_list_and_is_marked_edited(self):
        # The edit must survive: it can resolve a thread, and suppressing it
        # would lose the resolution. It must be marked, or the reducer would
        # emit it as dialogue (which the old dispatch did not).
        (edit,) = dc_activities(_pr([
            _activity(1, "COMMENTED", 0, GRACE, comment=_chat(101, threadResolved=True),
                      commentAction="UPDATED"),
        ]))
        self.assertEqual(edit.kind, "commented")
        self.assertTrue(edit.payload["edited"])
        self.assertTrue(edit.payload["resolved"])

    def test_reviewed_says_reviewed_and_merged_carries_its_commit(self):
        reviewed, merged = dc_activities(_pr([
            _activity(1, "REVIEWED", 0, GRACE),
            _activity(2, "MERGED", 1, GRACE, commit={"id": HASH_C}),
        ]))
        self.assertEqual(reviewed.payload["state"], "reviewed")
        self.assertEqual(merged.payload["commit"]["id"], HASH_C)
        self.assertEqual(merged.payload["merger"], GRACE)


# --------------------------------------------------------------------------- #
# quirk: UPDATED is two things, and the roster wins
# --------------------------------------------------------------------------- #
class UpdatedQuirkTests(unittest.TestCase):
    def test_a_roster_change_is_one_activity_per_person_in_field_order(self):
        out = dc_activities(_pr([
            _activity(9, "UPDATED", 0, ADA,
                      addedReviewers=[GRACE, ALAN], removedReviewers=[ADA]),
        ]))
        self.assertEqual(
            [(a.kind, a.natural) for a in out],
            [
                ("review_requested", "act:9:added0"),
                ("review_requested", "act:9:added1"),
                ("review_unrequested", "act:9:removed0"),
            ],
        )
        self.assertEqual([a.payload["person"] for a in out], [GRACE, ALAN, ADA])
        # The mover is the activity's actor; the person is its payload. Both
        # end up as objects on the event, and they are different people.
        self.assertEqual({a.actor["name"] for a in out}, {"ada"})
        self.assertIsNone(out[0].payload["team"])

    def test_a_roster_change_outranks_a_rescope_on_the_same_activity(self):
        # Today's dispatch: `if not changed and self._has_rescope(...)`. An
        # UPDATED that both moves the head and edits the roster is a roster
        # change only -- no push, no review round.
        out = dc_activities(_pr([
            _activity(9, "UPDATED", 0, ADA, addedReviewers=[GRACE],
                      previousFromHash=HASH_A, fromHash=HASH_B),
        ]))
        self.assertEqual([a.kind for a in out], ["review_requested"])

    def test_an_empty_roster_is_not_a_change(self):
        out = dc_activities(_pr([
            _activity(9, "UPDATED", 0, ADA, addedReviewers=[], removedReviewers=[],
                      previousFromHash=HASH_A, fromHash=HASH_B),
        ]))
        self.assertEqual([a.kind for a in out], ["pushed"])

    def test_an_updated_with_neither_is_not_an_activity(self):
        self.assertEqual(
            dc_activities(_pr([_activity(9, "UPDATED", 0, ADA)])), []
        )

    def test_a_rescope_shaped_updated_is_a_push(self):
        (push,) = dc_activities(_pr([
            _activity(9, "UPDATED", 0, ADA, previousFromHash=HASH_A, fromHash=HASH_B,
                      megaspeedPatchId={"push_class": "pure_rebase"}),
        ]))
        self.assertEqual(push.kind, "pushed")
        self.assertEqual(push.natural, "act:9")
        self.assertEqual(push.payload["old"], HASH_A)
        self.assertEqual(push.payload["new"], HASH_B)
        self.assertEqual(push.payload["push_class"], "pure_rebase")
        self.assertEqual(push.payload["observed"], "timeline")

    def test_a_target_only_move_is_still_a_push(self):
        # DC moves the destination head on its own; `_has_rescope` says that is
        # a rescope, so it is a push even with no source hash at all.
        (push,) = dc_activities(_pr([
            _activity(9, "RESCOPED", 0, ADA, previousToHash=HASH_A, toHash=HASH_C),
        ]))
        self.assertEqual(push.kind, "pushed")
        self.assertIsNone(push.payload["new"])
        self.assertEqual(push.payload["target"], HASH_C)


# --------------------------------------------------------------------------- #
# quirk: an unapproval's cause is a property of the stream's order
# --------------------------------------------------------------------------- #
class UnapprovalCauseTests(unittest.TestCase):
    def cause(self, *activities: dict) -> str:
        out = [a for a in dc_activities(_pr(list(activities))) if a.kind == "approval_lost"]
        self.assertEqual(len(out), 1)
        return out[0].payload["cause"]

    def test_a_push_before_it_makes_it_the_pushs_fault(self):
        self.assertEqual(
            self.cause(
                _activity(1, "APPROVED", 0, GRACE),
                _activity(2, "RESCOPED", 1, ADA, previousFromHash=HASH_A, fromHash=HASH_B),
                _activity(3, "UNAPPROVED", 2, GRACE),
            ),
            "push",
        )

    def test_no_push_means_someone_removed_it(self):
        self.assertEqual(
            self.cause(
                _activity(1, "APPROVED", 0, GRACE),
                _activity(2, "UNAPPROVED", 1, GRACE),
            ),
            "manual",
        )

    def test_an_approval_after_the_push_clears_the_attribution(self):
        self.assertEqual(
            self.cause(
                _activity(1, "RESCOPED", 0, ADA, previousFromHash=HASH_A, fromHash=HASH_B),
                _activity(2, "APPROVED", 1, GRACE),
                _activity(3, "UNAPPROVED", 2, GRACE),
            ),
            "manual",
        )

    def test_the_first_unapproval_consumes_the_attribution(self):
        out = [
            a.payload["cause"]
            for a in dc_activities(_pr([
                _activity(1, "RESCOPED", 0, ADA, previousFromHash=HASH_A, fromHash=HASH_B),
                _activity(2, "UNAPPROVED", 1, GRACE),
                _activity(3, "UNAPPROVED", 2, ALAN),
            ]))
            if a.kind == "approval_lost"
        ]
        self.assertEqual(out, ["push", "manual"])

    def test_needs_work_does_not_clear_the_attribution(self):
        # Only an approval does today. A round of changes-requested between the
        # push and the unapproval still reads as the push's fault.
        self.assertEqual(
            self.cause(
                _activity(1, "RESCOPED", 0, ADA, previousFromHash=HASH_A, fromHash=HASH_B),
                _activity(2, "NEEDS_WORK", 1, ALAN),
                _activity(3, "UNAPPROVED", 2, GRACE),
            ),
            "push",
        )


# --------------------------------------------------------------------------- #
# the comment payload: everything the per-kind body reads, nothing raw
# --------------------------------------------------------------------------- #
class CommentPayloadTests(unittest.TestCase):
    def payload(self, **extra) -> dict:
        (activity,) = dc_activities(_pr([
            _activity(5, "COMMENTED", 0, GRACE, comment=_chat(**extra.pop("comment", {})),
                      **extra),
        ]))
        return activity.payload

    def test_the_anchor_can_live_on_the_activity_or_in_the_comment(self):
        self.assertEqual(
            self.payload(commentAnchor={"path": "a.py", "line": 2})["anchor_class"], "file"
        )
        self.assertEqual(
            self.payload(comment={"anchor": {"path": "a.py", "line": 2}})["anchor_class"],
            "file",
        )
        self.assertEqual(self.payload()["anchor_class"], "general")

    def test_severity_is_dcs_blocker_marker_and_nothing_else(self):
        self.assertEqual(self.payload()["severity"], "suggestion")
        self.assertEqual(
            self.payload(comment={"severity": "BLOCKER"})["severity"], "mandatory"
        )

    def test_resolution_comes_from_either_shape_and_dates_itself(self):
        resolved = self.payload(comment={"threadResolved": True})
        self.assertTrue(resolved["resolved"])
        # No resolvedDate: the activity's own instant is the resolution.
        self.assertEqual(resolved["resolved_at"].isoformat(), "2026-09-21T14:13:20")
        explicit = self.payload(comment={"state": "RESOLVED",
                                        "resolvedDate": T0 + 5 * MINUTE})
        self.assertTrue(explicit["resolved"])
        self.assertEqual(explicit["resolved_at"].isoformat(), "2026-09-21T14:18:20")
        self.assertIsNone(self.payload()["resolved_at"])

    def test_the_payload_carries_the_thread_id_the_reducer_keys_on(self):
        self.assertEqual(self.payload()["thread"], 101)
        self.assertEqual(self.payload()["body"], "the cache key is stale")

    def test_replies_and_resolver_stay_source_records(self):
        payload = self.payload(comment={
            "threadResolved": True,
            "resolver": ALAN,
            "comments": [{"id": 102, "text": "fixed", "author": ADA}],
        })
        # Backfill-replies re-reads a DC capture through the same helper, so
        # neutralising these two is phase 2 work, not a dispatch rename.
        self.assertEqual(payload["resolver"], ALAN)
        self.assertEqual(payload["replies"][0]["id"], 102)

    def test_the_git_classifiers_thread_diff_is_carried_as_a_tristate(self):
        self.assertIsNone(self.payload()["anchor_changed"])
        self.assertIs(
            self.payload(megaspeedThreadChange={"changed": False})["anchor_changed"], False
        )


# --------------------------------------------------------------------------- #
# naturals, ordering, timing, and the build record
# --------------------------------------------------------------------------- #
class NaturalIdTests(unittest.TestCase):
    def test_naturals_keep_the_pre_contract_shape(self):
        out = dc_activities(_pr([_activity(387, "OPENED", 0, ADA)]))
        self.assertEqual(out[0].natural, "act:387")

    def test_an_activity_without_an_id_falls_back_to_its_position(self):
        out = dc_activities(_pr([
            {"createdDate": T0, "action": "OPENED", "user": ADA},
            {"createdDate": T0 + MINUTE, "action": "APPROVED", "user": GRACE},
        ]))
        self.assertEqual([a.natural for a in out], ["act:0", "act:1"])

    def test_order_is_created_date_then_id_exactly_as_before(self):
        out = dc_activities(_pr([
            _activity(5, "APPROVED", 2, GRACE),
            _activity(3, "OPENED", 0, ADA),
            _activity(4, "COMMENTED", 2, GRACE, comment=_chat()),
        ]))
        self.assertEqual([a.natural for a in out], ["act:3", "act:4", "act:5"])

    def test_an_undated_activity_takes_the_pr_created_stamp(self):
        pr = _pr([{"id": 1, "action": "OPENED", "user": ADA}])
        (activity,) = dc_activities(pr)
        self.assertEqual(activity.at.isoformat(), "2026-09-21T14:13:20")

    def test_both_undated_and_undatable_is_an_error_not_a_guess(self):
        pr = _pr([])
        pr.pr.pop("createdDate")
        with self.assertRaises(ValueError):
            dc_activities(pr, [{"id": 1, "action": "OPENED", "user": ADA}])

    def test_a_build_activity_keeps_the_record_that_was_hashed(self):
        record = {"state": "SUCCESSFUL", "commitId": HASH_A}
        (build,) = dc_activities(_pr([
            _activity(4, "BUILD_STATUS", 0, ADA, commit={"id": HASH_A}, buildStatus=record),
        ]))
        self.assertEqual(build.payload["commit"], HASH_A)
        self.assertEqual(build.payload["result"], "SUCCESSFUL")
        self.assertEqual(build.payload["record"], record)


# --------------------------------------------------------------------------- #
# the reducer is genuinely neutral
# --------------------------------------------------------------------------- #
class ReducerNeutralityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        cfg = Config(
            db_path=root / "store.duckdb",
            identity_path=root / "identity.json",
            ticket_regex=r"\b[A-Z]+-\d+\b",
            key_shape=r"^[A-Z][A-Z0-9_]{0,9}-\d{1,6}$",
            repos=[("ENG", "platform")],
        )
        self.reducer = Reducer(
            cfg, IdentityTable(cfg.identity_path),
            KeyFilter.build(cfg.ticket_regex, cfg.key_shape, cfg.ticket_projects),
            AS_OF,
        )
        self.pr = _pr([])

    def tearDown(self):
        self.tmp.cleanup()

    def reduce(self, activities: list, stats: Stats | None = None) -> Stats:
        stats = stats or Stats()
        self.reducer.reduce(self.pr, ["PROJ-1"], activities, stats)
        return stats

    def test_a_hand_built_activity_list_needs_no_forge_record(self):
        # No DC dict anywhere, and no `raw`: the reducer must still produce the
        # event, because the payload is the contract and `raw` is only the
        # content hash.
        stats = self.reduce([
            Activity("opened", AS_OF, ADA, "gh:opened:1", {}, None),
            Activity("approved", AS_OF, GRACE, "gh:review:2", {}, None),
            Activity("declined", AS_OF, GRACE, "gh:closed:3", {}, None),
        ])
        # The entry point sorts by (at, natural), so the emission order is the
        # contract's, not the caller's (review F3).
        self.assertEqual(
            [(e["event_key"], e["activity"]) for e in stats.events],
            [
                ("ENG/platform#1:gh:closed:3", "pr_declined"),
                ("ENG/platform#1:gh:opened:1", "pr_opened"),
                ("ENG/platform#1:gh:review:2", "pr_approved"),
            ],
        )

    def test_a_reopen_and_a_draft_transition_reach_the_store(self):
        # The two vocabulary additions of prd/104: a reopen is its own event and
        # a draft transition carries the boolean instead of two activity names.
        stats = self.reduce([
            Activity("opened", AS_OF, ADA, "act:1", {}, {"id": 1}),
            Activity("reopened", AS_OF, ADA, "act:2", {}, {"id": 2}),
            Activity("ready", AS_OF + MINUTE_DELTA, ADA, "act:3", {}, {"id": 3}),
            Activity("drafted", AS_OF + 2 * MINUTE_DELTA, ADA, "act:4", {}, {"id": 4}),
        ])
        self.assertEqual(
            [(e["activity"], e["attributes"].get("draft")) for e in stats.events],
            [("pr_opened", None), ("pr_reopened", None),
             ("pr_draft_changed", False), ("pr_draft_changed", True)],
        )
        self.assertEqual(stats.activities_by_kind,
                         {"opened": 1, "reopened": 1, "ready": 1, "drafted": 1})

    def test_one_pr_with_every_action_maps_to_the_expected_event_stream(self):
        # The phase-0 acceptance row "a fixture covering every DC action ->
        # exactly today's events", as a single stream: the dispatch, the keys
        # (including the `:added0` suffix and the reply's `:reply1`), and the
        # two attributes the adapter (not the source) decides.
        comment = _chat(101, comments=[{"id": 102, "text": "fixed in the next push",
                                       "author": ADA, "createdDate": T0 + 9 * MINUTE}])
        pr = _pr([
            _activity(1, "OPENED", 0, ADA),
            _activity(2, "UPDATED", 1, ADA, addedReviewers=[GRACE, ALAN]),
            _activity(3, "COMMENTED", 2, GRACE, comment=comment,
                      commentAnchor={"path": "a.py", "line": 1}),
            _activity(4, "APPROVED", 3, GRACE),
            _activity(5, "RESCOPED", 4, ADA, previousFromHash=HASH_A, fromHash=HASH_B,
                      added={"commits": [{"id": HASH_B, "author": ADA,
                                          "authorTimestamp": T0 + 4 * MINUTE,
                                          "message": "fix the thing"}]}),
            _activity(6, "UNAPPROVED", 5, GRACE),
            _activity(7, "NEEDS_WORK", 6, ALAN),
            _activity(8, "REVIEWED", 7, ALAN),
            _activity(9, "COMMENTED", 8, ADA, comment=_chat(201)),
            _activity(10, "BUILD_STATUS", 9, ADA, buildStatus={"state": "FAILED"}),
            _activity(11, "MERGED", 10, ADA, commit={"id": HASH_C,
                                                     "message": "Merge pull request #1"}),
        ])
        self.pr = pr
        stats = self.reduce(dc_activities(pr))
        self.assertEqual(
            [(e["event_key"].split(":", 1)[1], e["activity"]) for e in stats.events],
            [
                ("act:1", "pr_opened"),
                ("act:2:added0", "reviewer_changed"),
                ("act:2:added1", "reviewer_changed"),
                ("act:3", "comment_added"),
                ("act:3:reply1", "comment_added"),
                ("act:4", "pr_approved"),
                ("act:5", "pr_pushed"),
                ("act:6", "pr_unapproved"),
                ("act:7", "pr_needs_work"),
                ("act:8", "reviewer_changed"),
                ("act:9", "comment_added"),
                ("act:10", "build_status"),
                ("act:11", "pr_merged"),
            ],
        )
        unapproved = next(e for e in stats.events if e["activity"] == "pr_unapproved")
        self.assertEqual(unapproved["attributes"]["cause"], "push")
        pushed = next(e for e in stats.events if e["activity"] == "pr_pushed")
        self.assertEqual(
            {k: pushed["attributes"][k]
             for k in ("push_class", "push_index", "commits_added", "commits_removed")},
            {"push_class": "other", "push_index": 1, "commits_added": 1, "commits_removed": 0},
        )
        self.assertEqual(stats.activities_by_kind["commented"], 2)

    def test_raw_dc_dicts_are_routed_through_the_adapter_once(self):
        # The probe's bypass path and the DC-shape tests pass raw dicts. That
        # must give the same events as handing over the adapter's output.
        raw = [_activity(1, "OPENED", 0, ADA), _activity(2, "APPROVED", 1, GRACE)]
        from_dicts = self.reduce(raw)
        self.pr = _pr(raw)
        from_activities = self.reduce(dc_activities(self.pr))
        self.assertEqual(
            [(e["event_key"], e["activity"], e["attributes"]) for e in from_dicts.events],
            [(e["event_key"], e["activity"], e["attributes"])
             for e in from_activities.events],
        )
        self.assertEqual(
            [e["content_hash"] for e in from_dicts.events],
            [e["content_hash"] for e in from_activities.events],
        )


# --------------------------------------------------------------------------- #
# prd/104 phase-0 review: the four contract holes that would have hidden a
# phase-1 mapping bug (F1, F3, F4, F5, F6)
# --------------------------------------------------------------------------- #
class ShimTests(unittest.TestCase):
    """F1: the shim must never turn "wrong dict" into "no history"."""

    def setUp(self):
        self.pr = _pr([_activity(1, "OPENED", 0, ADA)])

    def test_a_non_dc_dict_list_raises_instead_of_an_empty_history(self):
        # The measured failure: GitHub-shaped dicts used to come back as ``[]``,
        # so the PR was written with no events and its cursor advanced.
        with self.assertRaises(forge.ForgeError):
            forge.as_activities(self.pr, [{"id": "PR_kw1", "kind": "opened"}])

    def test_a_mixed_list_says_what_it_is(self):
        with self.assertRaises(forge.ForgeError):
            forge.as_activities(
                self.pr, [Activity("opened", AS_OF, ADA, "gh:x", {}, None), _activity(1, "OPENED", 0, ADA)]
            )

    def test_a_dc_dict_list_still_goes_through_the_adapter(self):
        out = forge.as_activities(self.pr, self.pr.activities)
        self.assertEqual([a.natural for a in out], ["act:1"])


class OrderingTests(unittest.TestCase):
    """F3: order is semantics, so the entry point enforces it."""

    def test_an_out_of_order_list_is_sorted_not_trusted(self):
        # ``as_activities`` sorts by (at, natural): a push at T+1 is the first
        # revision even when the list hands it over last.
        out = forge.as_activities(self.pr, [
            Activity("pushed", _at(5), ADA, "act:4",
                     {"old": "b", "new": "c", "push_class": "other",
                      "observed": "timeline", "revision": "hccccccc"}, {"id": 4}),
            Activity("pushed", _at(1), ADA, "act:2",
                     {"old": "a", "new": "b", "push_class": "other",
                      "observed": "timeline", "revision": "hbbbbbbb"}, {"id": 2}),
        ])
        self.assertEqual([a.natural for a in out], ["act:2", "act:4"])
        stats = Stats()
        reducer = self.reducer()
        reducer.reduce(self.pr, ["PROJ-1"], out, stats)
        # The first revision the store sees is the *earliest* push, whatever
        # order the caller used.
        self.assertEqual(
            [o["object_id"] for o in stats.objects if o["object_type"] == "PRREV"],
            ["PRREV:ENG/platform#1:hbbbbbbb", "PRREV:ENG/platform#1:hccccccc"],
        )
        self.assertEqual(
            [e["event_key"] for e in stats.events if e["activity"] == "pr_pushed"],
            ["ENG/platform#1:act:2", "ENG/platform#1:act:4"],
        )

    def setUp(self):
        self.pr = _pr([_activity(1, "OPENED", 0, ADA)])

    def reducer(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = Config(
                db_path=root / "s.duckdb", identity_path=root / "i.json",
                ticket_regex=r"\b[A-Z]+-\d+\b",
                key_shape=r"^[A-Z][A-Z0-9_]{0,9}-\d{1,6}$",
                repos=[("ENG", "platform")],
            )
        return Reducer(
            cfg, IdentityTable(cfg.identity_path),
            KeyFilter.build(cfg.ticket_regex, cfg.key_shape, cfg.ticket_projects),
            AS_OF,
        )


class PayloadValidationTests(unittest.TestCase):
    """F4: a payload that misses a key the reducer would default is refused."""

    def test_a_commented_activity_without_a_thread_is_refused(self):
        with self.assertRaises(forge.ForgeError):
            Activity("commented", AS_OF, ADA, "gh:commented:r:1",
                     {"body": "hi", "resolved": False, "anchor_class": "file"}, {})

    def test_an_approval_lost_without_a_cause_is_refused(self):
        with self.assertRaises(forge.ForgeError):
            Activity("approval_lost", AS_OF, ADA, "gh:dismissed:1", {}, {})

    def test_a_review_request_without_a_subject_is_refused(self):
        with self.assertRaises(forge.ForgeError):
            Activity("review_requested", AS_OF, ADA, "gh:req:1", {}, {})

    def test_a_push_payload_must_say_how_it_was_learned(self):
        with self.assertRaises(forge.ForgeError):
            Activity("pushed", AS_OF, ADA, "gh:pushed:x",
                     {"old": "a", "new": "b", "push_class": "other"}, {})

    def test_a_merged_activity_without_a_commit_is_refused(self):
        # ``merged`` is the one kind whose payload the reducer *dereferences*
        # (the merge commit it classifies); a missing key would be a
        # ``None``-valued COMMIT, not a defaulted field.
        with self.assertRaises(forge.ForgeError):
            Activity("merged", AS_OF, ADA, "gh:merged:1", {}, {})


class PushProvenanceTests(unittest.TestCase):
    """F5: ``observed`` has a producer and reaches the event attributes."""

    def test_the_dc_adapter_labels_every_push_as_a_timeline_fact(self):
        (push,) = dc_activities(_pr([
            _activity(9, "RESCOPED", 0, ADA, previousFromHash=HASH_A, fromHash=HASH_B),
        ]))
        self.assertEqual(push.payload["observed"], "timeline")

    def test_the_event_carries_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = Config(
                db_path=root / "s.duckdb", identity_path=root / "i.json",
                ticket_regex=r"\b[A-Z]+-\d+\b",
                key_shape=r"^[A-Z][A-Z0-9_]{0,9}-\d{1,6}$",
                repos=[("ENG", "platform")],
            )
            reducer = Reducer(
                cfg, IdentityTable(cfg.identity_path),
                KeyFilter.build(cfg.ticket_regex, cfg.key_shape, cfg.ticket_projects),
                AS_OF,
            )
            stats = Stats()
            pr = _pr([
                _activity(1, "OPENED", 0, ADA),
                _activity(2, "RESCOPED", 1, ADA, previousFromHash=HASH_A, fromHash=HASH_B),
            ])
            reducer.reduce(pr, ["PROJ-1"], dc_activities(pr), stats)
        pushed = next(e for e in stats.events if e["activity"] == "pr_pushed")
        self.assertEqual(pushed["attributes"]["observed"], "timeline")


class AdapterReportTests(unittest.TestCase):
    """F6: the source's own vocabulary, including what it dropped."""

    def test_the_dc_adapter_counts_the_actions_it_mapped_and_dropped(self):
        report: dict[str, int] = {}
        dc_activities(
            _pr([
                _activity(1, "OPENED", 0, ADA),
                _activity(2, "SOMETHING_NEW", 1, ADA),
                _activity(3, "UPDATED", 2, ADA),
                _activity(4, "APPROVED", 3, GRACE),
            ]),
            report=report,
        )
        self.assertEqual(
            report,
            {"OPENED": 1, "SOMETHING_NEW": 1, "UPDATED": 1, "APPROVED": 1},
        )


MINUTE_DELTA = timedelta(minutes=1)


def _at(minutes: int) -> datetime:
    return to_naive_utc(T0 + minutes * 60_000)


if __name__ == "__main__":
    unittest.main()
