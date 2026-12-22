"""prd/104 phase 1: the GitHub read path, against the recorded corpus.

The corpus (``tests/fixtures/github``, served by :class:`tests.github_fixture.
GithubReplay`) is the whole fixture: nine PRs that between them carry every
shape the adapter maps, every shape it refuses to map, the pre-filter case and
the truncated commit list. Nothing here is recorded from a real repository —
names, tickets and shas are synthetic.

Four kinds of test, and they answer different questions:

* **the adapter, PR by PR** — ``github_activities`` against one PR's real read
  (101–109). This is the mapping table in executable form: which kind, which
  natural id, which actor. The parity goldens cannot answer it for GitHub; they
  are the DC oracle.
* **the store** — a full ``scrape`` → ``import_bundle`` → ``verify``, so the
  object-id widenings (§8.4), the new vocabulary (``pr_reopened``,
  ``pr_draft_changed``) and the identity keying (§8.1) are exercised end to end.
* **the fidelity rules** (§8.2, §8.3, §8.6) — first sight emits no push, a force
  push appears exactly once, a head move appears once as a snapshot, and a thread
  resolved *after* the accepted cursor still produces its state.
* **the cost** — the request count is a number in the test, not an eyeball, and
  the second run over an unchanged repo is asserted to be list pages only.
"""

from __future__ import annotations

import json
import re
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from ingest import forge
from ingest.bundle import read_bundle
from ingest.config import Config
from ingest.github import (
    BATCH_SIZE,
    GithubClient,
    collect_github,
    detail_batch,
    read_pull,
)
from ingest.importer import import_bundle
from ingest.scrape import scrape
from ingest.store import connect, verify
from tests.github_fixture import API_ROOT, GithubReplay, Response
from tests.parity_support import seed_pepper

OBSERVED = datetime(2026, 12, 22, 4, 0, 0)
#: PR 101's head and the commit its review was made against: the head moved with
#: no ``head_ref_force_pushed`` event, which is the *snapshot* case (§8.3).
HEAD_101 = "026a25a65d5d33ef1e3b9a7b977699039115f967"
REVIEWED_101 = "c30fb40c1a2e84a8692f4dc42b12ddfc0ae375de"
#: PR 103's two force-push heads, in event order (the corpus's served commits).
HEADS_103 = [
    "c64c02d4f196d4c7a8e6ef7cf9d7fd9db7c55bfb",
    "9ba3b858826640b24438720652f7e806b0fe5b0a",
]


def _config(root: Path, *, name: str = "gh", text: bool = False) -> Config:
    return Config(
        db_path=root / f"{name}.duckdb",
        identity_path=root / f"{name}-identity.json",
        ticket_regex=r"\b[A-Z]+-\d+\b",
        key_shape=r"^[A-Z][A-Z0-9_]{0,9}-\d{1,6}$",
        repos=[],
        ticket_projects=("DEMO",),
        gh_repos=(("demo", "widget"),),
        text_backend="mock",
        text_classify=text,
    )


def _scrape(root: Path, replay=None, *, cfg: Config | None = None, out: str = "gh.tgz",
            state: str = "gh.state", **kwargs) -> dict:
    cfg = cfg or _config(root)
    state_dir = root / state
    seed_pepper(state_dir)
    return scrape(
        cfg, replay or GithubReplay(), "github",
        out=root / out, state_dir=state_dir, verify_quiet=False, **kwargs,
    )


def _activities(number: int, pr_state: dict | None = None) -> list:
    """One PR's activities, read exactly as the collector reads it."""
    replay = GithubReplay()
    client = GithubClient(replay, base_url=API_ROOT)
    row = replay.pr(number)
    nodes, missing, reasons = detail_batch(client, "demo", "widget", [number])
    assert not missing, (missing, reasons)
    payloads = read_pull(client, "demo", "widget", number, nodes[number], row,
                         observed_at=OBSERVED)
    return forge.github_activities(pr_state or {"head": ""}, payloads), payloads


def _kinds(number: int, pr_state: dict | None = None) -> list[str]:
    return [activity.kind for activity in _activities(number, pr_state)[0]]


def _by_kind(activities: list, kind: str) -> list:
    return [activity for activity in activities if activity.kind == kind]


# --------------------------------------------------------------------------- #
# the adapter, PR by PR
# --------------------------------------------------------------------------- #
class AdapterMappingTests(unittest.TestCase):
    """Every PR's mapping, as the corpus's story says it should be."""

    def test_101_opened_reviewed_and_merged_with_a_resolved_thread(self):
        activities, payloads = _activities(101)
        self.assertEqual(
            [a.kind for a in activities],
            [
                "opened",
                "review_requested",            # BbBb
                "review_requested",            # CcCc
                "commented",                   # the inline thread's root
                "approved",                    # review 7001
                "review_submitted",            # review 7002 (COMMENTED)
                "commented",                   # the conversation comment
                "build",                       # check run: lint
                "build",                       # check run: unit
                "merged",
            ],
        )
        # The close after the merge is the merge, not a decline.
        self.assertNotIn("declined", [a.kind for a in activities])
        # The thread carries its reply as a reply (prd/76), not as a second
        # opener: one `commented` for the thread, one for the conversation.
        thread = _by_kind(activities, "commented")[0]
        self.assertEqual(thread.natural, "gh:commented:r:501")
        self.assertEqual(thread.payload["thread_kind"], "r")
        self.assertEqual(thread.payload["anchor_class"], "file")
        self.assertTrue(thread.payload["resolved"])
        self.assertEqual(thread.payload["resolved_at"], OBSERVED)  # §8.6: observed
        self.assertTrue(thread.payload["resolved_observed"])
        self.assertEqual([reply["id"] for reply in thread.payload["replies"]], [502])
        general = _by_kind(activities, "commented")[1]
        self.assertEqual(general.payload["thread_kind"], "c")
        self.assertEqual(general.payload["anchor_class"], "general")
        self.assertFalse(general.payload["resolved"])
        merged = _by_kind(activities, "merged")[0]
        self.assertEqual(merged.payload["commit"]["id"],
                         "2a1d579f9604d15d947050619a10bcdea7e40ace")
        # Check runs only on this PR (no legacy statuses), and the results are
        # the closed set.
        self.assertEqual({a.payload["result"] for a in _by_kind(activities, "build")},
                         {"success"})
        self.assertEqual({a.payload["commit"] for a in _by_kind(activities, "build")},
                         {HEAD_101})
        self.assertTrue(payloads["node"]["merged"])

    def test_102_roster_moved_then_an_approval_was_dismissed(self):
        activities, _ = _activities(102)
        self.assertEqual(
            [a.kind for a in activities][:5],
            ["opened", "review_requested", "review_requested",
             "review_unrequested", "review_submitted"],
        )
        requested = _by_kind(activities, "review_requested")
        self.assertEqual([a.payload["person"]["login"] for a in requested],
                         ["BbBb", "CcCc"])
        self.assertEqual(_by_kind(activities, "review_unrequested")[0]
                         .payload["person"]["login"], "CcCc")
        # A DISMISSED review is a *withdrawn* approval: it emits no `pr_approved`
        # (that would leave the PR looking approved), and its loss carries the
        # dismissal's own instant and actor (§8.7, review F7).
        self.assertEqual([a.kind for a in activities].count("approved"), 0)
        lost = _by_kind(activities, "approval_lost")[0]
        self.assertEqual(lost.payload["cause"], "push")
        self.assertEqual(lost.payload["dismissed_review"], 7004)
        self.assertEqual(lost.payload["dismissed_by"]["login"], "AaAa")
        self.assertEqual(lost.natural, "gh:dismissed:7004")

    def test_103_two_force_pushes_chain_and_the_first_one_has_no_old_head(self):
        # On first sight the corpus's two events chain: the *second* push knows
        # its old head (the first event's new head), so it is exact; the first
        # one names no old head and is not invented (§8.3).
        activities, _ = _activities(103)
        pushes = _by_kind(activities, "pushed")
        self.assertEqual(len(pushes), 1)
        self.assertEqual(pushes[0].payload["old"], HEADS_103[0])
        self.assertEqual(pushes[0].payload["new"], HEADS_103[1])
        self.assertEqual(pushes[0].payload["old_source"], "chain")
        self.assertEqual(pushes[0].payload["observed"], "timeline")
        self.assertEqual(pushes[0].payload["revision"], f"h{HEADS_103[1][:7]}")
        # With the head we saw last time, the same event keeps that head as its
        # old head instead of the chain's, and no second push appears.
        recorded, _ = _activities(103, {"head": HEADS_103[0]})
        again = _by_kind(recorded, "pushed")
        self.assertEqual(len(again), 1)
        self.assertEqual(again[0].payload["old"], HEADS_103[0])
        # The review comments of this PR are on commits the repository no longer
        # serves, which is the corpus's way of saying "the old head is gone".
        replay = GithubReplay()
        self.assertTrue(replay.unreachable_shas(103))

    def test_104_changes_requested_then_approved_with_two_threads(self):
        activities, _ = _activities(104)
        self.assertIn("changes_requested", [a.kind for a in activities])
        self.assertIn("approved", [a.kind for a in activities])
        threads = _by_kind(activities, "commented")
        review_threads = [a for a in threads if a.payload["thread_kind"] == "r"]
        self.assertEqual(len(review_threads), 2)
        resolved = [a for a in review_threads if a.payload["resolved"]]
        self.assertEqual(len(resolved), 1)
        # 506 is a reply to 505, so it is not its own thread.
        self.assertEqual(sorted(a.payload["thread"] for a in review_threads), [504, 505])
        reply_owner = next(a for a in review_threads if a.payload["thread"] == 505)
        self.assertEqual([reply["id"] for reply in reply_owner.payload["replies"]], [506])
        # The legacy status is the only CI on this PR.
        builds = _by_kind(activities, "build")
        self.assertEqual([a.payload["result"] for a in builds], ["success"])
        self.assertTrue(builds[0].natural.startswith("gh:build:status:"))

    def test_105_draft_ready_draft_ready_and_a_copilot_review(self):
        activities, _ = _activities(105)
        draft_states = [(a.kind, a.at) for a in activities if a.kind in ("drafted", "ready")]
        self.assertEqual([kind for kind, _at in draft_states],
                         ["ready", "drafted", "ready"])
        self.assertEqual([at for _kind, at in draft_states],
                         sorted(at for _kind, at in draft_states))
        copilot = next(a for a in _by_kind(activities, "review_submitted")
                       if a.payload["state"] == "commented"
                       and a.natural.endswith(":7013"))
        # ``is_copilot_code_review`` on a review attributed to a person would
        # otherwise be stored as one (review F14); here the corpus already
        # attributes it to a bot, and it stays that bot.
        self.assertEqual(copilot.actor["login"], "demo-copilot[bot]")

    def test_106_closed_not_planned_then_reopened(self):
        activities, _ = _activities(106)
        self.assertEqual(
            [a.kind for a in activities],
            ["opened", "declined", "reopened", "review_requested", "build", "commented"],
        )
        # The branch was deleted and restored: read, never emitted (§2), and
        # counted for the report.
        report = forge.github_report(_activities(106)[1])
        # The report speaks the enum's vocabulary, not the GraphQL type name.
        self.assertEqual(report["not_mapped"].get("HEAD_REF_DELETED_EVENT"), 1)
        self.assertEqual(report["not_mapped"].get("HEAD_REF_RESTORED_EVENT"), 1)
        self.assertEqual(_by_kind(activities, "build")[0].payload["result"],
                         "in_progress")  # a pending legacy status

    def test_107_a_260_commit_pr_keeps_the_head_from_the_pull_request(self):
        replay = GithubReplay()
        client = GithubClient(replay, base_url=API_ROOT)
        node, _missing, _reasons = detail_batch(client, "demo", "widget", [107])
        payloads = read_pull(client, "demo", "widget", 107, node[107], replay.pr(107),
                             observed_at=OBSERVED)
        self.assertTrue(payloads["commits_truncated"])
        self.assertGreater(payloads["commits_total"], 100)
        self.assertLess(len(payloads["commits"]), payloads["commits_total"])
        self.assertEqual(node[107]["headRefOid"], "60ac1fdc2da60af930409ba8fd1904a28dbc1cce")
        # The fallback walk was used (the REST list), and the adapter still
        # reports the PR's own head.
        self.assertEqual({row["id"] for row in payloads["commits"]},
                         {row["sha"] for row in replay._collection("pr-107-commits.json")})

    def test_108_a_bot_comment_and_a_bot_dismissal(self):
        activities, _ = _activities(108)
        bot_comments = [a for a in _by_kind(activities, "commented")
                        if a.payload["thread_kind"] == "c"]
        self.assertTrue(bot_comments)
        self.assertEqual(bot_comments[0].actor["login"], "demo-bot[bot]")
        self.assertEqual(
            forge.github_activities({"head": ""},
                                    _activities(108)[1])[0].kind, "opened"
        )
        lost = _by_kind(activities, "approval_lost")[0]
        self.assertEqual(lost.actor["login"], "stale-bot[bot]")
        self.assertEqual(lost.payload["cause"], "push")
        # 7011 is the only review on this PR and it is DISMISSED: no phantom
        # approval, and the dismissal event is in the window.
        self.assertNotIn(
            "approved", [a.kind for a in activities if a.payload.get("id") is None][:0]
        )
        self.assertEqual([a.kind for a in activities].count("approved"), 0)

    def test_109_has_no_ticket_key_so_nothing_is_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = _scrape(Path(tmp))
        self.assertEqual(report["prs_seen"], 9)
        self.assertEqual(report["prs_kept"], 8)
        self.assertEqual(report["prs_dropped"], 1)
        # One list row for #109 and no detail call: the pre-filter's whole point.
        self.assertEqual(report["requests_by_kind"]["detail"], 2)  # 8 PRs / 5


# --------------------------------------------------------------------------- #
# the store, end to end
# --------------------------------------------------------------------------- #
class StoreIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        cls.cfg = _config(cls.root, text=True)
        cls.report = _scrape(cls.root, cfg=cls.cfg)
        cls.imported = import_bundle(cls.cfg, cls.report["bundle"])
        cls.con = connect(cls.cfg.db_path)

    @classmethod
    def tearDownClass(cls):
        cls.con.close()
        cls.tmp.cleanup()

    def rows(self, sql: str, *params):
        return self.con.execute(sql, list(params)).fetchall()

    def test_the_import_passes_verify(self):
        self.assertTrue(self.imported["verified"], self.imported["problems"])
        result = verify(self.con, self.cfg.key_shape, self.cfg.ticket_projects)
        self.assertTrue(result["ok"], result["problems"])

    def test_every_row_carries_the_github_repo_label(self):
        self.assertEqual(self.rows("SELECT DISTINCT repo FROM events"), [("demo/widget",)])
        # A TICKET object is repo-less by design (it may be referenced by two
        # repos); every PR-side row carries the label.
        self.assertEqual(
            self.rows("SELECT DISTINCT repo FROM objects WHERE repo IS NOT NULL"),
            [("demo/widget",)],
        )
        self.assertEqual(self.report["source"], "github")

    def test_the_new_vocabulary_reaches_the_store(self):
        activities = {row[0] for row in self.rows("SELECT DISTINCT activity FROM events")}
        self.assertLessEqual(
            {"pr_opened", "pr_approved", "pr_unapproved", "pr_needs_work",
             "pr_merged", "pr_declined", "reviewer_changed", "build_status",
             "comment_added", "pr_reopened", "pr_draft_changed"},
            activities,
        )
        # One push row, from the chained force-push pair on #103: a push the
        # timeline can describe on both ends needs no recorded head.
        self.assertIn("pr_pushed", activities)
        drafts = dict(self.rows(
            "SELECT event_key, CAST(attributes AS VARCHAR) FROM events"
            " WHERE activity = 'pr_draft_changed'"
        ))
        self.assertEqual(len(drafts), 3)
        by_key = {key.rsplit(":", 1)[-1]: json.loads(attrs) for key, attrs in drafts.items()}
        self.assertTrue(any(attrs["draft"] is True for attrs in by_key.values()))
        self.assertTrue(any(attrs["draft"] is False for attrs in by_key.values()))

    def test_threads_are_keyed_by_numeric_id_with_a_kind_marker(self):
        ids = [row[0] for row in self.rows(
            "SELECT object_id FROM objects WHERE object_type = 'THREAD' ORDER BY 1"
        )]
        self.assertTrue(ids)
        self.assertTrue(all(":r" in oid or ":c" in oid for oid in ids), ids)
        self.assertIn("THREAD:demo/widget#101:r501", ids)
        self.assertIn("THREAD:demo/widget#101:c900", ids)

    def test_a_resolved_thread_says_it_was_observed_not_dated(self):
        rows = self.rows(
            "SELECT object_id, state, closed_at, CAST(attributes AS VARCHAR)"
            " FROM objects WHERE object_type = 'THREAD' AND state = 'resolved'"
        )
        self.assertTrue(rows)
        for oid, state, closed_at, attrs in rows:
            attributes = json.loads(attrs)
            self.assertEqual(attributes["observed"], "snapshot", oid)
            self.assertIsNotNone(closed_at, oid)
            # Never a precise forge timestamp: the instant is this run's (the
            # bundle's stamps are second-precision).
            self.assertEqual(closed_at, self.report["as_of"].replace(microsecond=0), oid)

    def test_a_dismissal_carries_its_cause_and_its_dismisser(self):
        rows = self.rows(
            "SELECT event_key, CAST(attributes AS VARCHAR) FROM events"
            " WHERE activity = 'pr_unapproved' ORDER BY 1"
        )
        self.assertEqual(len(rows), 2)
        for key, attrs in rows:
            attributes = json.loads(attrs)
            self.assertEqual(attributes["cause"], "push", key)
            self.assertIn("dismissed_by", attributes, key)
            self.assertIn("dismissed_review", attributes, key)

    def test_prrevisions_are_content_addressed_and_do_not_collide(self):
        # A first-sight run emits no push, so this run has no PRREV. A run with
        # a recorded head does, and its id is the head's, not an index.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _config(root, name="revs")
            state_dir = root / "revs.state"
            seed_pepper(state_dir)
            pr_state = _seed_state(state_dir, {"demo/widget#103": HEADS_103[0]})
            report = scrape(cfg, GithubReplay(), "github", out=root / "r.tgz",
                            state_dir=state_dir, verify_quiet=False)
            import_bundle(cfg, report["bundle"], verify_contract=False)
            con = connect(cfg.db_path)
        try:
            ids = [row[0] for row in con.execute(
                "SELECT object_id FROM objects WHERE object_type = 'PRREV'"
            ).fetchall()]
        finally:
            con.close()
        self.assertEqual(ids, [f"PRREV:demo/widget#103:h{HEADS_103[1][:7]}"])

    def test_the_pr_head_is_headrefoid(self):
        heads = dict(self.rows(
            "SELECT object_id, head_commit FROM objects WHERE object_type = 'PR'"
        ))
        self.assertEqual(heads["PR:demo/widget#101"], HEAD_101)
        self.assertEqual(heads["PR:demo/widget#107"],
                         "60ac1fdc2da60af930409ba8fd1904a28dbc1cce")

    def test_a_build_links_to_a_commit_that_exists(self):
        rows = self.rows(
            "SELECT e.event_key, o.object_id FROM events e"
            " JOIN event_objects o ON o.event_key = e.event_key"
            " WHERE e.activity = 'build_status' AND o.object_type = 'COMMIT'"
        )
        self.assertTrue(rows)
        missing = [
            oid for _key, oid in rows
            if not self.rows("SELECT 1 FROM objects WHERE object_id = ?", oid)
        ]
        self.assertEqual(missing, [])

    def test_one_pseudonym_per_github_human(self):
        actors = [row[0] for row in self.rows(
            "SELECT object_id FROM objects WHERE object_type = 'PERSON' ORDER BY 1"
        )]
        # Five humans and four bots -- not one per login spelling (which is what
        # keying by login would have produced) and no ``system`` actor from the
        # CI rows (a build's actor is the synthetic ``CI``).
        self.assertEqual(
            actors,
            ["PERSON:AaAa", "PERSON:BbBb", "PERSON:CcCc", "PERSON:DdDd", "PERSON:DeBo",
             "PERSON:DeCo", "PERSON:EeEe", "PERSON:ReBo", "PERSON:StBo"],
        )
        identity = json.loads(
            (self.root / "gh.state" / "identity.json").read_text()
        )
        self.assertTrue(any(key.startswith("gh:1001") for key in identity["actors"]))


# --------------------------------------------------------------------------- #
# fidelity: §8.2, §8.3, §8.6
# --------------------------------------------------------------------------- #
def _seed_state(state_dir: Path, entries: dict[str, str | tuple[str, str]]) -> Path:
    """Write a ``prs.json`` with a recorded head (and optionally a cursor).

    ``entries`` maps ``repo#n`` -> head sha, or -> ``(head, updated_date)`` when
    the test also wants a per-PR cutoff.
    """
    state_dir.mkdir(parents=True, exist_ok=True)
    payload = {"schema_version": 1, "sources": {"github": {}}}
    for label, value in entries.items():
        head, updated = (value if isinstance(value, tuple) else (value, None))
        payload["sources"]["github"][label] = {
            "state": "OPEN",
            "updated_date": updated,
            "done": False,
            "ticket_keys": ["DEMO-1"],
            "run_id": "",
            "head": head,
        }
    path = state_dir / "prs.json"
    path.write_text(json.dumps(payload))
    return path


class FidelityTests(unittest.TestCase):
    def test_first_sight_emits_no_push_and_records_the_head(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = _scrape(root)
            entries = json.loads((root / "gh.state" / "prs.json").read_text())["sources"]["github"]
        # The corpus's 103 chains two force-push events, so exactly one push is
        # exact even on first sight (its old head is the first event's new one);
        # nothing is inferred from a head move.
        self.assertEqual(report["pushes_force"], 1)
        self.assertEqual(report["pushes_inferred"], 0)
        self.assertEqual(report["activities_by_kind"].get("pushed"), 1)
        self.assertEqual(entries["demo/widget#101"]["head"], HEAD_101)
        self.assertEqual(entries["demo/widget#103"]["head"], HEADS_103[1])

    def test_a_settled_pr_is_done_when_its_head_did_not_move(self):
        # ``done`` is the per-PR cursor's "history is final" flag: a settled PR
        # that was *pushed after the last read* must not carry it, or the run
        # that would have read that push skips the PR forever (§4.2).
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "done.state"
            seed_pepper(state_dir)
            _seed_state(state_dir, {"demo/widget#101": HEAD_101})
            _scrape(root, state=state_dir.name, out="done.tgz")
            entry = json.loads((state_dir / "prs.json").read_text())["sources"]["github"]["demo/widget#101"]
        self.assertEqual(entry["head"], HEAD_101)
        self.assertTrue(entry["done"], "the head is the one we recorded: nothing is pending")

    def test_a_settled_pr_whose_head_moved_is_not_done(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "moved.state"
            seed_pepper(state_dir)
            # A recorded head that is not the corpus's: a push arrived between
            # the two runs, so #101's history is *not* final.
            _seed_state(state_dir, {"demo/widget#101": "0" * 40})
            _scrape(root, state=state_dir.name, out="moved.tgz")
            entry = json.loads((state_dir / "prs.json").read_text())["sources"]["github"]["demo/widget#101"]
        self.assertEqual(entry["head"], HEAD_101)
        self.assertFalse(entry["done"], "a push arrived after the last read")

    def test_a_force_push_appears_exactly_once_with_observed_timeline(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _config(root, name="fp")
            state_dir = root / "fp.state"
            seed_pepper(state_dir)
            _seed_state(state_dir, {"demo/widget#103": HEADS_103[0]})
            report = scrape(cfg, GithubReplay(), "github", out=root / "fp.tgz",
                            state_dir=state_dir, verify_quiet=False)
            import_bundle(cfg, report["bundle"], verify_contract=False)
            con = connect(cfg.db_path)
            try:
                pushes = con.execute(
                    "SELECT event_key, CAST(attributes AS VARCHAR) FROM events"
                    " WHERE activity = 'pr_pushed' AND event_key LIKE '%#103:%'"
                ).fetchall()
                revs = con.execute(
                    "SELECT object_id, head_commit FROM objects"
                    " WHERE object_type = 'PRREV' AND object_id LIKE '%#103:%'"
                ).fetchall()
            finally:
                con.close()
        self.assertEqual(len(pushes), 1, pushes)
        attributes = json.loads(pushes[0][1])
        self.assertEqual(attributes["observed"], "timeline")
        self.assertEqual(attributes["push_class"], "other")
        self.assertEqual(revs, [(f"PRREV:demo/widget#103:h{HEADS_103[1][:7]}", HEADS_103[1])])
        self.assertEqual(report["pushes_force"], 1)
        self.assertEqual(report["pushes_inferred"], 0)
        # The attribution is honest about *why* it is ``other``: the old head is
        # not fetchable, so no patch-id comparison is possible (§3).
        self.assertEqual(report["github"]["push_reasons"],
                         {"old_head_unreachable": 1})

    def test_a_head_move_with_no_event_is_one_snapshot_push(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _config(root, name="snap")
            state_dir = root / "snap.state"
            seed_pepper(state_dir)
            # A cursor 21 days before the observation: the snapshot push hides
            # that whole window, and the report says so in hours.
            _seed_state(state_dir, {"demo/widget#101": (REVIEWED_101, "2026-12-01T00:00:00Z")})
            report = scrape(cfg, GithubReplay(), "github", out=root / "snap.tgz",
                            state_dir=state_dir, verify_quiet=False)
            import_bundle(cfg, report["bundle"], verify_contract=False)
            con = connect(cfg.db_path)
            try:
                rows = con.execute(
                    "SELECT event_key, CAST(attributes AS VARCHAR) FROM events"
                    " WHERE activity = 'pr_pushed' AND event_key LIKE '%#101:%'"
                ).fetchall()
                rev = con.execute(
                    "SELECT object_id FROM objects WHERE object_type='PRREV'"
                    "  AND object_id LIKE '%#101:%'"
                ).fetchall()
            finally:
                con.close()
        self.assertEqual(len(rows), 1, rows)
        attributes = json.loads(rows[0][1])
        self.assertEqual(attributes["observed"], "snapshot")
        self.assertEqual(rev, [(f"PRREV:demo/widget#101:h{HEAD_101[:7]}",)])
        self.assertEqual(report["pushes_inferred"], 1)
        # The corpus's chained #103 force push is the only exact one in this run.
        self.assertEqual(report["pushes_force"], 1)
        self.assertGreater(report["pushes_unobserved_h"], 400)  # ~21 days

    def test_a_thread_resolved_after_the_cursor_still_produces_its_state(self):
        # The cursor is 2026-10-22: the thread opened on the 21st (before it)
        # and was resolved on the 24th (after it). A cutoff that dropped the
        # opener would lose the THREAD row and its resolution forever (§8.2).
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _config(root, name="cut")
            state_dir = root / "cut.state"
            seed_pepper(state_dir)
            # The head is unchanged, so there is no snapshot push to confuse
            # the assertion: this test is about the *thread*, not the head.
            _seed_state(
                state_dir,
                {"demo/widget#101": (HEAD_101, "2026-10-22T00:00:00Z")},
            )
            report = scrape(cfg, GithubReplay(), "github", out=root / "cut.tgz",
                            state_dir=state_dir, verify_quiet=False)
            import_bundle(cfg, report["bundle"], verify_contract=False)
            con = connect(cfg.db_path)
            try:
                row = con.execute(
                    "SELECT state, closed_at, CAST(attributes AS VARCHAR) FROM objects"
                    " WHERE object_id = 'THREAD:demo/widget#101:r501'"
                ).fetchone()
                pushes = con.execute(
                    "SELECT count(*) FROM events WHERE activity='pr_pushed'"
                    "   AND event_key LIKE '%#101:%'"
                ).fetchone()[0]
            finally:
                con.close()
        self.assertIsNotNone(row, "the thread object was lost with the cutoff")
        self.assertEqual(row[0], "resolved")
        self.assertIsNotNone(row[1])
        self.assertEqual(json.loads(row[2])["observed"], "snapshot")
        # A push the cursor already accounted for is not re-emitted.
        self.assertEqual(pushes, 0)


# --------------------------------------------------------------------------- #
# the cost
# --------------------------------------------------------------------------- #
class CostTests(unittest.TestCase):
    def expected_requests(self, kept_numbers) -> dict[str, int]:
        """The budget, derived from the corpus instead of frozen beside it.

        A hard-coded dict breaks on any fixture edit with no behaviour change;
        this says *why* each number is what it is, so a corpus change updates the
        expectation with it.
        """
        replay = GithubReplay()
        manifest = replay.manifest
        pages = len(manifest["pages"])
        with_review_comments = sum(
            1 for number in kept_numbers if replay.pr(number).get("review_comments")
        )
        with_comments = sum(
            1 for number in kept_numbers if replay.pr(number).get("comments")
        )
        truncated = sum(1 for number in kept_numbers if replay.truncated(number))
        return {
            "list": pages,
            "detail": -(-len(kept_numbers) // BATCH_SIZE),
            # two CI resources per changed head
            "checks": len(kept_numbers),
            "statuses": len(kept_numbers),
            "review_comments": with_review_comments,
            "issue_comments": with_comments,
            "commits": truncated,
        }

    def test_the_corpus_costs_what_the_budget_says(self):
        replay = GithubReplay()
        # Exactly the walk's pre-filter: the key must appear in the branch, the
        # title or the body of the list row.
        from ingest.pipeline import KeyFilter

        key_filter = KeyFilter.build(
            r"\b[A-Z]+-\d+\b", r"^[A-Z][A-Z0-9_]{0,9}-\d{1,6}$", ("DEMO",)
        )
        kept = [
            number for number in replay.pr_numbers
            if key_filter.keys(
                ((replay.pr(number).get("head") or {}).get("ref")),
                replay.pr(number).get("title"),
                replay.pr(number).get("body"),
            )
        ]
        with tempfile.TemporaryDirectory() as tmp:
            report = _scrape(Path(tmp))
        expected = self.expected_requests(kept)
        counted = {kind: count for kind, count in report["requests_by_kind"].items() if count}
        self.assertEqual(counted, expected)
        self.assertEqual(report["requests"], sum(expected.values()))
        self.assertEqual(report["github"]["budget"]["batch_size"], BATCH_SIZE)
        self.assertEqual(
            report["github"]["budget"]["predicted_detail_queries"],
            -(-report["prs_kept"] // BATCH_SIZE),
        )

    def test_an_unchanged_repo_costs_one_list_page_per_page_and_nothing_else(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _scrape(root, GithubReplay())
            # A *fresh* replay: the ETag that answers the second run must come
            # from the state dir's cache, not from the transport's memory.
            second = GithubReplay()
            pages = len(second.manifest["pages"])
            report = _scrape(root, second)
            not_modified = len(second.not_modified)
        self.assertEqual(report["requests"], pages)
        self.assertEqual(report["requests_by_kind"], {"list": pages})
        self.assertEqual(not_modified, pages, "every list page answered 304")
        self.assertEqual(report["events"], 0)
        self.assertEqual(report["prs_kept"], 0)

    def test_a_full_page_below_the_watermark_stops_the_walk(self):
        # The early stop is the second-biggest lever after the per-PR cursor: a
        # page entirely below the watermark costs no further pages, no detail
        # call, and no per-row request.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "late.state"
            seed_pepper(state_dir)
            (state_dir / "watermark.json").write_text(json.dumps({
                "schema_version": 1,
                "sources": {"github": {
                    "watermark": "2030-01-01T00:00:00Z",
                    "repos": {"demo/widget": {
                        "updated_ts": "2030-01-01T00:00:00Z", "complete": True,
                    }},
                    "run_id": "", "bundle": None, "complete": True,
                }},
            }))
            # Every row on page 1 has been seen and is unchanged: the per-PR
            # cursor skips it, and the page being wholly below the watermark
            # ends the walk before page 2 is even asked for.
            _seed_state(state_dir, {
                f"demo/widget#{number}": ("", "2030-01-01T00:00:00Z")
                for number in (109, 107, 108, 106, 105)
            })
            cfg = _config(root, name="late")
            report = scrape(cfg, GithubReplay(), "github", out=root / "late.tgz",
                            state_dir=state_dir, verify_quiet=False)
        self.assertEqual(report["early_stopped"], ["demo/widget"])
        self.assertEqual(report["requests"], 1)
        self.assertEqual(report["requests_by_kind"], {"list": 1})
        self.assertEqual(report["prs_skipped_watermark"], 5)

    def test_since_skips_old_prs_without_a_detail_call(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _config(root, name="since")
            cfg.gh_since = "2026-12-01"
            report = _scrape(root, cfg=cfg)
        # Created before 2026-12-01: PRs 101-106. They cost the list row and
        # nothing more.
        self.assertEqual(report["prs_seen"], 9)
        self.assertEqual(report["prs_kept"], 2)  # 107, 108; 109 has no key
        self.assertEqual(report["github"]["since_skipped"], 6)
        self.assertEqual(report["requests_by_kind"]["detail"], 1)

    def test_a_limit_reads_exactly_that_many_prs(self):
        # ``--limit`` is a bound, not a hint: one row past it is a PR the
        # operator did not ask for (and a detail call they did not pay for).
        with tempfile.TemporaryDirectory() as tmp:
            report = _scrape(Path(tmp), limit=3)
        self.assertEqual(report["prs_seen"], 3)
        self.assertLessEqual(report["prs_kept"], 3)

    def test_the_cursor_identity_is_checked_in_both_directions(self):
        # seen == kept + dropped + skipped + failed. Over-counting invents
        # work; under-counting has *lost* a listed PR -- which is the silent
        # gap this guard exists for, so both are errors.
        from ingest.github import GithubError, _reconciled

        _reconciled(label="demo/widget", seen=4, kept=2, dropped=1, skipped=1, failed=0)
        with self.assertRaises(GithubError) as caught:
            _reconciled(label="demo/widget", seen=5, kept=2, dropped=1, skipped=1, failed=0)
        self.assertIn("counters do not reconcile", str(caught.exception))
        with self.assertRaises(GithubError):
            _reconciled(label="demo/widget", seen=1, kept=2, dropped=0, skipped=0, failed=0)


# --------------------------------------------------------------------------- #
# rate limits, resume, and the client
# --------------------------------------------------------------------------- #
class _StubResponse:
    def __init__(self, status, headers=None, body=None):
        self.status = status
        self.url = "https://api.github.com/x"
        self.headers = {k.lower(): v for k, v in (headers or {}).items()}
        self.body = body

    @property
    def ok(self):
        return 200 <= self.status < 300

    def header(self, name, default=None):
        return self.headers.get(name.lower(), default)

    def json(self):
        return self.body

    @property
    def next_url(self):
        header = self.header("link") or ""
        for part in header.split(","):
            if 'rel="next"' in part:
                return part[part.find("<") + 1 : part.find(">")]
        return None


class _StubTransport:
    """A transport that answers from a list, then repeats ``default``.

    The default keeps a test independent of *how many* incidental requests a
    read makes (the CI pair, a pagination follow-up), which is not what it is
    asserting.
    """

    def __init__(self, responses, default=None, router=None):
        self.responses = list(responses)
        self.calls = []
        self.bodies = []
        self._default = default
        #: ``router(method, path, body) -> Response | None``: answer a request by
        #: its content instead of by order, so a test does not depend on how many
        #: incidental requests a read makes before the one it cares about.
        self._router = router

    def _next(self, method: str, path: str, body):
        if self._router is not None:
            routed = self._router(method, path, body)
            if routed is not None:
                return routed
        if self.responses:
            return self.responses.pop(0)
        if self._default is not None:
            return self._default
        raise IndexError("the stub transport ran out of answers")

    def get(self, path, params=None, headers=None):
        self.calls.append((path, dict(headers or {})))
        return self._next("GET", path, None)

    def post(self, path, body=None, headers=None):
        self.calls.append((path, dict(headers or {})))
        self.bodies.append(body)
        return self._next("POST", path, body)


class FailureTests(unittest.TestCase):
    """A run that read nothing must not advance anything (review F2)."""

    class _Rejecting(GithubReplay):
        """The corpus, answering /graphql with the live schema's rejection."""

        def _graphql(self, body):  # noqa: D401 - a replay override
            return {
                "data": None,
                "errors": [{"message": "Field 'databaseId' doesn't exist on type 'Actor'"}],
            }

    def test_a_rejected_query_aborts_without_advancing_state(self):
        from ingest.github import GithubError

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _config(root, name="rejected")
            state_dir = root / "rejected.state"
            seed_pepper(state_dir)
            with self.assertRaises(GithubError):
                scrape(cfg, self._Rejecting(), "github", out=root / "r.tgz",
                       state_dir=state_dir, verify_quiet=False)
            prs_path = state_dir / "prs.json"
            prs = (
                json.loads(prs_path.read_text())["sources"].get("github", {})
                if prs_path.exists() else {}
            )
            watermark_path = state_dir / "watermark.json"
            watermark = (
                json.loads(watermark_path.read_text())["sources"].get("github", {})
                if watermark_path.exists() else {}
            )
        self.assertEqual(prs, {}, "a PR was cursored by a run that read nothing")
        self.assertNotIn("repos", watermark)

    def test_a_null_alias_is_counted_and_not_cursored(self):
        class _OneMissing(GithubReplay):
            """The corpus, with one PR's alias answered null."""

            def __init__(self, number: int, *a, **kw):
                super().__init__(*a, **kw)
                self.missing = number

            def _graphql(self, body):
                answer = super()._graphql(body)
                data = (answer.get("data") or {}).get("repository") or {}
                if f"p{self.missing}" in data:
                    data[f"p{self.missing}"] = None
                    answer["errors"] = [{
                        "message": "Could not resolve to a PullRequest",
                        "path": ["repository", f"p{self.missing}"],
                    }]
                return answer

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _config(root, name="missing")
            state_dir = root / "missing.state"
            seed_pepper(state_dir)
            report = scrape(cfg, _OneMissing(101), "github", out=root / "m.tgz",
                            state_dir=state_dir, verify_quiet=False)
            prs = json.loads((state_dir / "prs.json").read_text())["sources"]["github"]
            watermark = json.loads((state_dir / "watermark.json").read_text())["sources"]["github"]
        self.assertEqual(report["prs_failed"], 1)
        self.assertTrue(report["partial"]["prs_failed"])
        self.assertTrue(report["partial"]["suspicious"])
        self.assertIn("Could not resolve", report["failures"][0]["error"])
        self.assertNotIn("demo/widget#101", prs, "an unread PR must not be cursored")
        self.assertIn("demo/widget#107", prs)
        # The repo cursor did not advance: the failed PR is at the top of the walk.
        self.assertFalse(watermark["repos"]["demo/widget"]["watermark_advanced"])

    def test_full_ignores_the_conditional_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = GithubReplay()
            _scrape(root, first, out="one.tgz", state="one.state")
            second = GithubReplay()
            second.etags = dict(first.etags)
            report = _scrape(root, second, out="two.tgz", state="one.state", full=True)
            not_modified = len(second.not_modified)
        self.assertEqual(not_modified, 0, "--full answered from a 304")
        self.assertEqual(report["prs_kept"], 8)
        self.assertGreater(report["events"], 60)


class SnapshotRuleTests(unittest.TestCase):
    """A head move is emitted once per observation, not "if no push at all" (F5)."""

    def test_a_fast_forward_after_a_force_push_is_still_emitted(self):
        H1, H2, H3 = "1" * 40, "2" * 40, "3" * 40
        payloads = {
            "node": {"number": 7, "createdAt": "2026-10-01T00:00:00Z",
                     "author": {"login": "AaAa", "databaseId": 1001}, "headRefOid": H3},
            "timeline": [{
                "__typename": "HeadRefForcePushedEvent", "id": "fp1",
                "createdAt": "2026-10-02T00:00:00Z",
                "actor": {"login": "AaAa", "databaseId": 1001},
                "beforeCommit": {"oid": H1},
                "afterCommit": {"oid": H2},
            }],
            "reviews": [], "review_threads": [], "review_comments": [],
            "issue_comments": [], "checks": [], "statuses": [],
            "observed_at": OBSERVED,
        }
        pushes = [a for a in forge.github_activities({"head": H1}, payloads)
                  if a.kind == "pushed"]
        self.assertEqual(
            [(p.payload["observed"], p.payload["old"][:1], p.payload["new"][:1])
             for p in pushes],
            [("timeline", "1", "2"), ("snapshot", "2", "3")],
        )
        # The force push used the event's own old head, not our record.
        self.assertEqual(pushes[0].payload["old_source"], "event")

    def test_a_head_the_timeline_fully_explains_emits_no_snapshot(self):
        H1, H2 = "1" * 40, "2" * 40
        payloads = {
            "node": {"number": 7, "createdAt": "2026-10-01T00:00:00Z",
                     "author": {"login": "AaAa", "databaseId": 1001}, "headRefOid": H2},
            "timeline": [{
                "__typename": "HeadRefForcePushedEvent", "id": "fp1",
                "createdAt": "2026-10-02T00:00:00Z",
                "beforeCommit": {"oid": H1}, "afterCommit": {"oid": H2},
            }],
            "reviews": [], "review_threads": [], "review_comments": [],
            "issue_comments": [], "checks": [], "statuses": [],
            "observed_at": OBSERVED,
        }
        pushes = [a for a in forge.github_activities({"head": H1}, payloads)
                  if a.kind == "pushed"]
        self.assertEqual(len(pushes), 1)
        self.assertEqual(pushes[0].payload["observed"], "timeline")

    def test_a_push_exactly_at_the_cursor_is_still_emitted(self):
        # The cutoff suppresses what the cursor already accounted for. A push
        # *at* the cursor instant is ambiguous (ties are common), and the
        # natural id is content-addressed, so emitting it upserts harmlessly
        # while dropping it could lose the event (§8.2).
        H1, H2 = "1" * 40, "2" * 40
        payloads = {
            "node": {"number": 7, "createdAt": "2026-10-01T00:00:00Z",
                     "headRefOid": H2},
            "timeline": [{
                "__typename": "HeadRefForcePushedEvent", "id": "fp1",
                "createdAt": "2026-10-02T00:00:00Z",
                "beforeCommit": {"oid": H1}, "afterCommit": {"oid": H2},
            }],
            "reviews": [], "review_threads": [], "review_comments": [],
            "issue_comments": [], "checks": [], "statuses": [],
            "observed_at": OBSERVED,
        }
        at_cursor = forge.github_activities(
            {"head": H1, "cutoff": "2026-10-02T00:00:00Z"}, payloads
        )
        after = forge.github_activities(
            {"head": H1, "cutoff": "2026-10-02T00:00:01Z"}, payloads
        )
        self.assertEqual([a.kind for a in at_cursor], ["opened", "pushed"])
        self.assertEqual([a.kind for a in after], ["opened"])


class CacheRecoveryTests(unittest.TestCase):
    """A cached page may only be skipped for PRs this store actually read (F2)."""

    def test_a_page_cached_by_a_run_that_read_nothing_is_re_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "rec.state"
            first = GithubReplay()
            _scrape(root, first, out="one.tgz", state=state_dir.name)
            # Simulate the phase-1 failure: the pages are cached, but the per-PR
            # state the cache claims does not exist.
            prs_path = state_dir / "prs.json"
            payload = json.loads(prs_path.read_text())
            payload["sources"]["github"] = {}
            prs_path.write_text(json.dumps(payload))
            second = GithubReplay()
            second.etags = dict(first.etags)
            report = _scrape(root, second, out="two.tgz", state=state_dir.name)
            not_modified = len(second.not_modified)
        self.assertEqual(report["prs_kept"], 8, "the cached page was skipped, not re-read")
        # Each page answered 304 once, was distrusted, and was then asked for
        # unconditionally: two pages, four list requests.
        self.assertEqual(not_modified, 2)
        self.assertEqual(report["requests_by_kind"]["list"], 4)


class PaginationTests(unittest.TestCase):
    """A page is not a limit (review F4)."""

    def test_a_timeline_past_the_first_page_is_followed(self):
        from ingest.github import MAX_CONNECTION, read_pull

        first = {
            "number": 101, "headRefOid": HEAD_101, "createdAt": "2026-10-01T00:00:00Z",
            "reviews": {"nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}},
            "comments": {"nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}},
            "reviewThreads": {"nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}},
            "commits": {"totalCount": 0, "nodes": []},
            "timelineItems": {
                "nodes": [{"__typename": "ReviewRequestedEvent", "id": "1",
                           "createdAt": "2026-10-01T00:00:00Z", "actor": {"login": "AaAa"}}],
                "pageInfo": {"hasNextPage": True, "endCursor": "c1"},
                "totalCount": 2,
            },
        }
        second = {
            "repository": {"pullRequest": {
                "timelineItems": {
                    "nodes": [{"__typename": "MergedEvent", "id": "2",
                               "createdAt": "2026-10-02T00:00:00Z", "actor": {"login": "AaAa"},
                               "commit": {"oid": "f" * 40}}],
                    "pageInfo": {"hasNextPage": False, "endCursor": "c2"},
                    "totalCount": 2,
                }
            }}
        }
        def route(method, path, body):
            # The follow-up page is recognised by its ``after`` cursor: the read
            # also asks for CI, and the order of those requests is not the point.
            if method == "POST" and body and (body.get("variables") or {}).get("after"):
                return _StubResponse(200, {}, {"data": second})
            if method == "POST":
                return _StubResponse(200, {}, {"data": {"repository": {"p101": first}}})
            if path.endswith("/check-runs"):
                return _StubResponse(200, {}, [])
            return _StubResponse(200, {}, {"statuses": []})

        transport = _StubTransport([], router=route)
        client = GithubClient(transport, base_url=API_ROOT)
        nodes, missing, reasons = detail_batch(client, "demo", "widget", [101])
        payloads = read_pull(client, "demo", "widget", 101, nodes[101],
                             {"number": 101, "head": {"sha": HEAD_101}}, observed_at=OBSERVED)
        kinds = [a.kind for a in forge.github_activities({"head": ""}, payloads)]
        # The merge is on page two and must still be there.
        self.assertIn("merged", kinds)
        self.assertEqual(payloads["truncated"], [])
        self.assertEqual(MAX_CONNECTION, 1000)
        # The second query asked for the next page of *that* connection.
        followups = [b for b in transport.bodies if b and "after" in str(b.get("variables"))]
        self.assertTrue(followups, "no follow-up page was requested")
        self.assertEqual(followups[0]["variables"]["after"], "c1")

    def test_a_connection_cut_at_the_cap_is_reported(self):
        from ingest.github import MAX_CONNECTION, _paginate

        class _Endless:
            def __init__(self):
                self.calls = 0

            def graphql(self, query, variables=None):
                self.calls += 1
                return {"data": {"repository": {"pullRequest": {"timelineItems": {
                    "nodes": [{"__typename": "ClosedEvent", "id": f"n{self.calls}"}] * 100,
                    "pageInfo": {"hasNextPage": True, "endCursor": "x"},
                }}}}}

        node = {"timelineItems": {"nodes": [{"__typename": "ClosedEvent", "id": "0"}] * 100,
                                  "pageInfo": {"hasNextPage": True, "endCursor": "x"}}}
        client = _Endless()
        nodes, truncated = _paginate(client, "demo", "widget", 1, node, "timelineItems")
        self.assertTrue(truncated)
        self.assertGreaterEqual(len(nodes), MAX_CONNECTION)

    def test_a_connection_at_exactly_the_cap_is_cut_without_asking_again(self):
        from ingest.github import MAX_CONNECTION, _paginate

        class _Never:
            """Asking for another page here would exceed the cap: it must not."""

            def __init__(self):
                self.calls = 0

            def graphql(self, query, variables=None):
                self.calls += 1
                raise AssertionError("asked for a page past MAX_CONNECTION")

        node = {"timelineItems": {
            "nodes": [{"__typename": "ClosedEvent", "id": f"n{i}"}
                      for i in range(MAX_CONNECTION)],
            "pageInfo": {"hasNextPage": True, "endCursor": "x"},
        }}
        client = _Never()
        nodes, truncated = _paginate(client, "demo", "widget", 1, node, "timelineItems")
        self.assertEqual(len(nodes), MAX_CONNECTION)
        self.assertTrue(truncated)
        self.assertEqual(client.calls, 0)

    def test_a_rejected_follow_up_page_is_an_error_not_an_empty_page(self):
        # A refused second page looks exactly like "the connection ended" if it
        # is read as no nodes -- and the missing half is then stored as final.
        from ingest.github import GithubError, _paginate

        class _Rejecting:
            def graphql(self, query, variables=None):
                return {"errors": [{"message": "Field 'timelineItems' is expensive"}]}

        node = {"timelineItems": {"nodes": [], "pageInfo": {"hasNextPage": True,
                                                            "endCursor": "c1"}}}
        client = _Rejecting()
        with self.assertRaises(GithubError) as caught:
            _paginate(client, "demo", "widget", 1, node, "timelineItems")
        self.assertIn("expensive", str(caught.exception))


class BuildResultTests(unittest.TestCase):
    """A check run's conclusion lands in the reducer's closed set (§8.5)."""

    def _results(self, **ci):
        payloads = {
            "node": {"number": 7, "createdAt": "2026-10-01T00:00:00Z",
                     "headRefOid": "b" * 40},
            "timeline": [], "reviews": [], "review_threads": [], "review_comments": [],
            "issue_comments": [], "checks": [], "statuses": [],
            "observed_at": OBSERVED,
        }
        payloads.update(ci)
        return [a.payload["result"]
                for a in forge.github_activities({"head": "b" * 40}, payloads)
                if a.kind == "build"]

    def test_a_failing_check_run_is_failed_not_other(self):
        # The corpus carries SUCCESS/CANCELLED/pending only; a red build is the
        # case every CI metric is about, so it is pinned here rather than left
        # to a conclusion the fixtures never spell.
        self.assertEqual(
            self._results(checks=[
                {"id": 1, "conclusion": "FAILURE", "completed_at": "2026-10-02T00:00:00Z"},
                {"id": 2, "conclusion": "TIMED_OUT", "completed_at": "2026-10-02T00:00:00Z"},
                {"id": 3, "conclusion": "ACTION_REQUIRED",
                 "completed_at": "2026-10-02T00:00:00Z"},
                {"id": 4, "conclusion": "CANCELLED", "completed_at": "2026-10-02T00:00:00Z"},
            ]),
            ["failed", "failed", "failed", "other"],
        )

    def test_a_failing_legacy_status_is_failed(self):
        self.assertEqual(
            self._results(statuses=[
                {"id": 1, "state": "failure", "updated_at": "2026-10-02T00:00:00Z"},
                {"id": 2, "state": "error", "updated_at": "2026-10-02T00:00:00Z"},
            ]),
            ["failed", "failed"],
        )


class CloseEventTests(unittest.TestCase):
    """A close is only a decline when it is not a merge (§2, §8.3)."""

    def test_a_close_for_a_merge_outside_the_read_is_still_not_a_decline(self):
        # ``stateReason: COMPLETED`` says the close happened because the PR was
        # merged -- the merge event itself can be past the cursor or past the
        # timeline window, and a close without one is not a decline.
        payloads = {
            "node": {"number": 7, "createdAt": "2026-10-01T00:00:00Z",
                     "headRefOid": "b" * 40},
            "timeline": [{"__typename": "ClosedEvent", "id": "c1",
                          "createdAt": "2026-10-02T00:00:00Z",
                          "stateReason": "COMPLETED"}],
            "reviews": [], "review_threads": [], "review_comments": [],
            "issue_comments": [], "checks": [], "statuses": [],
            "observed_at": OBSERVED,
        }
        kinds = [a.kind for a in forge.github_activities({"head": "b" * 40}, payloads)]
        self.assertNotIn("declined", kinds)

    def test_a_close_after_a_merge_event_is_not_a_decline(self):
        payloads = {
            "node": {"number": 7, "createdAt": "2026-10-01T00:00:00Z",
                     "headRefOid": "b" * 40},
            "timeline": [
                {"__typename": "MergedEvent", "id": "m1",
                 "createdAt": "2026-10-02T00:00:00Z",
                 "commit": {"oid": "c" * 40}},
                {"__typename": "ClosedEvent", "id": "c1",
                 "createdAt": "2026-10-02T00:00:00Z"},
            ],
            "reviews": [], "review_threads": [], "review_comments": [],
            "issue_comments": [], "checks": [], "statuses": [],
            "observed_at": OBSERVED,
        }
        kinds = [a.kind for a in forge.github_activities({"head": "b" * 40}, payloads)]
        self.assertIn("merged", kinds)
        self.assertNotIn("declined", kinds)


class FieldErrorTests(unittest.TestCase):
    """A half-read PR is a failure, not a read (review F6)."""

    def test_a_pathless_error_does_not_discard_the_aliases_that_came_back(self):
        # ``errors[]`` without a ``path`` blames the *query*, but a batch that
        # also returned its aliases has data worth keeping: only a response
        # with no nodes at all is a refused query.
        from ingest.github import detail_batch

        transport = _StubTransport([
            _StubResponse(200, {}, {
                "data": {"repository": {"p101": {"number": 101}}},
                "errors": [{"message": "partial data: one field was throttled"}],
            }),
        ])
        client = GithubClient(transport, base_url=API_ROOT)
        nodes, missing, _reasons = detail_batch(client, "demo", "widget", [101])
        self.assertEqual(sorted(nodes), [101])
        self.assertEqual(missing, [])


    def test_a_null_connection_on_a_present_alias_fails_the_pr(self):
        from ingest.github import GithubError, detail_batch

        node = {"number": 103, "timelineItems": None}
        transport = _StubTransport([
            _StubResponse(200, {}, {
                "data": {"repository": {"p103": node}},
                "errors": [{"message": "timeout", "path": ["repository", "p103", "timelineItems"]}],
            }),
            # the retry resolves the alias but the field is still null
            _StubResponse(200, {}, {"data": {"repository": {"p103": node}}, "errors": []}),
        ])
        client = GithubClient(transport, base_url=API_ROOT)
        nodes, missing, reasons = detail_batch(client, "demo", "widget", [103])
        self.assertEqual(missing, [103])
        self.assertIn("timelineItems", reasons[103])
        self.assertNotIn(103, nodes)


class TeamRequestTests(unittest.TestCase):
    """A team is not a person (review F10)."""

    def test_a_team_request_emits_no_person_object(self):
        from ingest.github import pull_request
        from ingest.pipeline import KeyFilter, Reducer, Stats
        from ingest.pseudonym import IdentityTable

        payloads = {
            "node": {"number": 7, "createdAt": "2026-10-01T00:00:00Z",
                     "author": {"login": "AaAa", "databaseId": 1001},
                     "headRefOid": HEAD_101},
            "timeline": [{
                "__typename": "ReviewRequestedEvent", "id": "t1",
                "createdAt": "2026-10-02T00:00:00Z",
                "actor": {"login": "AaAa", "databaseId": 1001},
                "requestedReviewer": {"__typename": "Team", "slug": "core", "name": "Core"},
            }],
            "reviews": [], "review_threads": [], "review_comments": [],
            "issue_comments": [], "checks": [], "statuses": [],
            "observed_at": OBSERVED,
        }
        activities = forge.github_activities({"head": ""}, payloads)
        request = next(a for a in activities if a.kind == "review_requested")
        self.assertIsNone(request.payload["person"])
        self.assertEqual(request.payload["team"]["slug"], "core")
        self.assertEqual(forge.github_report(payloads)["team_requests"], 1)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = Config(
                db_path=root / "t.duckdb", identity_path=root / "i.json",
                ticket_regex=r"\b[A-Z]+-\d+\b",
                key_shape=r"^[A-Z][A-Z0-9_]{0,9}-\d{1,6}$", repos=[("demo", "widget")],
                ticket_projects=("DEMO",),
            )
            reducer = Reducer(
                cfg, IdentityTable(cfg.identity_path),
                KeyFilter.build(cfg.ticket_regex, cfg.key_shape, cfg.ticket_projects),
                OBSERVED, actor_source="gh",
            )
            stats = Stats()
            pr = pull_request("demo", "widget", {"number": 7, "head": {"ref": "b", "sha": HEAD_101},
                                                 "title": "t", "created_at": "2026-10-01T00:00:00Z"})
            pr.pr["fromRef"]["latestCommit"] = HEAD_101
            reducer.reduce(pr, ["DEMO-7"], activities, stats)
        roster = [e for e in stats.events if e["activity"] == "reviewer_changed"]
        self.assertEqual(len(roster), 1)
        objects = [oid for key, _kind, oid in stats.relations if key == roster[0]["event_key"]]
        self.assertFalse([oid for oid in objects if oid.startswith("PERSON:")], objects)
        self.assertIn("PR:demo/widget#7", objects)
        self.assertIn("TICKET:DEMO-7", objects)


class NotMappedVocabularyTests(unittest.TestCase):
    """The report speaks the query's vocabulary (review F9)."""

    def test_an_unhandled_timeline_type_is_counted_by_its_enum_name(self):
        payloads = {"timeline": [
            {"__typename": "HeadRefDeletedEvent", "id": "e1"},
            {"__typename": "HeadRefRestoredEvent", "id": "e2"},
            {"__typename": "MergedEvent", "id": "e3"},
        ]}
        report = forge.github_report(payloads)
        self.assertEqual(report["not_mapped"],
                         {"HEAD_REF_DELETED_EVENT": 1, "HEAD_REF_RESTORED_EVENT": 1})
        self.assertEqual(
            report["requested_not_mapped"],
            ["HEAD_REF_DELETED_EVENT", "HEAD_REF_RESTORED_EVENT"],
        )


class DetailQueryGuardTests(unittest.TestCase):
    """The live schema rejected the phase-1 query; these keep that from recurring.

    ``--schema`` (``tools/gh_probe.py``) is the real check and is run by hand
    before a release; these are the cheap invariants it proved, so a refactor
    that reintroduces the mistake fails here first.
    """

    def test_database_id_is_only_selected_where_the_type_has_it(self):
        from ingest.github import detail_query

        raw = detail_query([1, 2, 3, 4, 5])
        query = " ".join(
            line for line in raw.splitlines() if not line.strip().startswith("#")
        )
        query = re.sub(r"\s+", " ", query)
        # ``Actor`` is an interface with no ``databaseId``: selecting it there is
        # a schema error that returns no nodes at all. These are the positions
        # the live probe rejected, one per interface-typed field.
        for field in ("author", "mergedBy", "actor", "requestedReviewer"):
            with self.subTest(field=field):
                self.assertNotIn(f"{field} {{ databaseId", query)
        # The id is selected where the type has one: a ``User`` type condition
        # (interface positions) and the object connections.
        self.assertIn("author { login ... on User { databaseId } }", query)
        self.assertIn("mergedBy { login ... on User { databaseId } }", query)
        self.assertIn("... on User { login databaseId }", query)
        # A union node may only be selected through a type condition.
        self.assertIn("nodes { __typename ... on ReviewRequestedEvent {", query)

    def test_a_dismissal_is_read_from_the_field_the_schema_has(self):
        from ingest.github import detail_query

        query = detail_query([1])
        self.assertIn("review { databaseId }", query)
        self.assertIn("beforeCommit { oid }", query)
        self.assertIn("afterCommit { oid }", query)
        # The common fields of a union node are never selected on the node.
        self.assertNotRegex(query, r"nodes \{\s*__typename\s+id")
        self.assertIn("itemTypes: [", query)

    def test_a_schema_error_is_raised_not_returned_as_no_prs(self):
        from ingest.github import GithubError, detail_batch

        transport = _StubTransport([
            _StubResponse(200, {}, {
                "data": {"repository": None},
                "errors": [{"message": "Field 'databaseId' doesn't exist on type 'Actor'"}],
            }),
        ])
        client = GithubClient(transport, base_url=API_ROOT)
        with self.assertRaises(GithubError):
            detail_batch(client, "demo", "widget", [101, 102])

    def test_one_null_alias_does_not_lose_the_others(self):
        from ingest.github import detail_batch

        node = {"number": 101}
        transport = _StubTransport([
            _StubResponse(200, {}, {
                "data": {"repository": {"p101": node, "p102": None}},
                "errors": [{"message": "Could not resolve to a node", "path": ["repository", "p102"]}],
            }),
            # the retry, alone, still finds nothing: the PR is skipped, counted
            _StubResponse(200, {}, {"data": {"repository": {"p102": None}}, "errors": []}),
        ])
        client = GithubClient(transport, base_url=API_ROOT)
        nodes, missing, reasons = detail_batch(client, "demo", "widget", [101, 102])
        self.assertEqual(sorted(nodes), [101])
        self.assertEqual(missing, [102])
        # The message GitHub sent is carried, not replaced by a generic sentence.
        self.assertIn("Could not resolve", reasons[102])


class ClientTests(unittest.TestCase):
    def test_a_secondary_limit_is_slept_through_once_then_retried(self):
        slept: list[float] = []
        transport = _StubTransport([
            _StubResponse(403, {"retry-after": "7", "x-ratelimit-remaining": "0"}),
            _StubResponse(200, {}, {"ok": True}),
        ])
        client = GithubClient(transport, base_url=API_ROOT, sleep=slept.append)
        response = client.get("/repos/demo/widget/pulls", kind="list")
        self.assertTrue(response.ok)
        self.assertEqual(slept, [7.0])
        self.assertEqual(len(transport.calls), 2)
        self.assertEqual(client.requests, 2)

    def test_an_exhausted_primary_limit_waits_for_the_reset(self):
        slept: list[float] = []
        reset = str(int(datetime(2030, 1, 1).timestamp()))
        transport = _StubTransport([
            _StubResponse(403, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": reset}),
            _StubResponse(200, {}, {"ok": True}),
        ])
        client = GithubClient(transport, base_url=API_ROOT, sleep=slept.append)
        self.assertTrue(client.get("/repos/demo/widget/pulls").ok)
        self.assertEqual(len(slept), 1)
        self.assertGreater(slept[0], 0)

    def test_a_conditional_request_sends_the_cached_etag(self):
        next_url = f"{API_ROOT}/repos/demo/widget/pulls?page=2"
        transport = _StubTransport([
            _StubResponse(200, {"etag": 'W/"one"', "link": f'<{next_url}>; rel="next"'},
                          [{"number": 1}]),
            _StubResponse(200, {"etag": 'W/"two"'}, [{"number": 2}]),
            # The second walk: both pages answer 304, and no body is needed.
            _StubResponse(304, {"etag": 'W/"one"'}),
            _StubResponse(304, {"etag": 'W/"two"'}),
        ])
        from ingest.github import ETagCache

        with tempfile.TemporaryDirectory() as tmp:
            cache = ETagCache(Path(tmp) / "etags.json")
            client = GithubClient(transport, base_url=API_ROOT, etags=cache)
            first = list(client.iter_pulls("demo", "widget"))
            second = list(client.iter_pulls("demo", "widget"))
            sent = [headers.get("if-none-match") for _path, headers in transport.calls[2:]]
            cache.save()
            saved = json.loads(cache.path.read_text())["urls"]
        self.assertEqual([page.count for page in first], [1, 1])
        self.assertEqual([page.unchanged for page in second], [True, True])
        self.assertEqual(sent, ['W/"one"', 'W/"two"'])
        self.assertEqual(len(saved), 2)

    def test_a_429_is_a_secondary_limit_too(self):
        # GitHub answers a secondary limit with 429 as well as 403; both carry
        # ``retry-after`` and both mean "wait, do not fail".
        slept: list[float] = []
        transport = _StubTransport([
            _StubResponse(429, {"retry-after": "3"}),
            _StubResponse(200, {}, {"ok": True}),
        ])
        client = GithubClient(transport, base_url=API_ROOT, sleep=slept.append)
        self.assertTrue(client.get("/repos/demo/widget/pulls").ok)
        self.assertEqual(slept, [3.0])
        self.assertEqual(client.requests, 2)

    def test_a_limit_that_repeats_is_waited_through_every_retry(self):
        # One wait is not the policy: a burst of limits is retried up to
        # ``max_retries``, and every wait is reported.
        slept: list[float] = []
        transport = _StubTransport([
            _StubResponse(429, {"retry-after": "1"}),
            _StubResponse(429, {"retry-after": "2"}),
            _StubResponse(429, {"retry-after": "3"}),
            _StubResponse(200, {}, {"ok": True}),
        ])
        client = GithubClient(transport, base_url=API_ROOT, sleep=slept.append,
                              max_retries=3)
        self.assertTrue(client.get("/repos/demo/widget/pulls").ok)
        self.assertEqual(slept, [1.0, 2.0, 3.0])
        self.assertEqual(client.requests, 4)

    def test_a_reset_far_in_the_future_is_capped(self):
        # A nightly run must not sleep for the whole reset window: the wait is
        # bounded, and the bound is the polite answer (a later retry, not a
        # process that looks hung).
        from ingest.github import MAX_WAIT_SECONDS

        slept: list[float] = []
        reset = str(int(datetime(2099, 1, 1).timestamp()))
        transport = _StubTransport([
            _StubResponse(403, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": reset}),
            _StubResponse(200, {}, {"ok": True}),
        ])
        client = GithubClient(transport, base_url=API_ROOT, sleep=slept.append)
        self.assertTrue(client.get("/repos/demo/widget/pulls").ok)
        self.assertEqual(slept, [MAX_WAIT_SECONDS])

    def test_the_list_request_asks_for_a_hundred_rows_a_page(self):
        # ``per_page`` is the walk's whole budget: one page per 100 PRs, not one
        # per row. The query lives in the canonical URL (the ETag key), so the
        # transport must not be handed the same params a second time -- that
        # doubled every query string on the wire.
        seen: list[tuple[str, dict]] = []

        class _Recording:
            def get(self, path, params=None, headers=None):
                seen.append((path, dict(params or {})))
                return _StubResponse(200, {}, [])

            def post(self, path, body=None, headers=None):
                raise AssertionError("no POST in a list walk")

        client = GithubClient(_Recording(), base_url=API_ROOT)
        list(client.iter_pulls("demo", "widget"))
        url, params = seen[0]
        query = dict(parse_qsl(urlsplit(url).query))
        self.assertEqual(query["per_page"], "100")
        self.assertEqual(
            (query["state"], query["sort"], query["direction"]),
            ("all", "updated", "desc"),
        )
        self.assertEqual(params, {}, "the query must not be sent twice")

    def test_a_missing_list_page_ends_the_walk_instead_of_failing_it(self):
        # A repo with one 404 page (a PR deleted between pages) is not an
        # error: the walk stops and the rows it already has stand.
        transport = _StubTransport([_StubResponse(404, {}, {"message": "Not Found"})])
        client = GithubClient(transport, base_url=API_ROOT)
        self.assertEqual(list(client.iter_pages("/repos/demo/widget/pulls")), [])
        # A 403 is still an error: refusing to read is not "nothing to read".
        from ingest.github import GithubError

        transport = _StubTransport([_StubResponse(403, {}, {"message": "Forbidden"})])
        client = GithubClient(transport, base_url=API_ROOT, max_retries=0)
        with self.assertRaises(GithubError):
            list(client.iter_pages("/repos/demo/widget/pulls"))


class _FlakyReplay(GithubReplay):
    """The corpus, refusing after ``die_after`` requests (a killed run)."""

    def __init__(self, *args, die_after: int = 0, **kwargs):
        super().__init__(*args, **kwargs)
        self.die_after = die_after

    def request(self, method, path, **kwargs):
        if self.die_after and len(self.requests) >= self.die_after:
            raise RuntimeError("simulated kill")
        return super().request(method, path, **kwargs)


class ResumeTests(unittest.TestCase):
    def test_a_resumed_run_equals_a_clean_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # A clean run, for the expected rows.
            clean_cfg = _config(root, name="clean")
            clean = _scrape(root, cfg=clean_cfg, out="clean.tgz", state="clean.state")
            import_bundle(clean_cfg, clean["bundle"], verify_contract=False)
            expected = _rows(clean_cfg)

            # The same run, killed mid-walk, then resumed in the same state dir.
            cfg = _config(root, name="killed")
            # Concurrency 1: the field is *bounded look-ahead*, so with four
            # batches in flight the kill lands before the first reduction and
            # there is nothing to resume (which is also worth knowing).
            cfg.gh_concurrency = 1
            state_dir = root / "killed.state"
            seed_pepper(state_dir)
            with self.assertRaises(RuntimeError):
                scrape(cfg, _FlakyReplay(die_after=24), "github",
                       out=root / "killed.tgz", state_dir=state_dir,
                       verify_quiet=False, checkpoint_every=1)
            state = json.loads((state_dir / "watermark.json").read_text())
            self.assertFalse(state["sources"]["github"]["complete"])
            resumed = scrape(cfg, GithubReplay(), "github", out=root / "killed.tgz",
                             state_dir=state_dir, verify_quiet=False, checkpoint_every=1)
            import_bundle(cfg, resumed["bundle"], verify_contract=False)
            got = _rows(cfg)
        self.assertTrue(resumed["resumed"], "the second run must resume, not restart")
        self.assertEqual(got, expected)


class RateLimitRunTests(unittest.TestCase):
    def test_a_throttled_run_completes_without_a_real_sleep(self):
        slept: list[float] = []
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _config(root, name="throttled")
            seed_pepper(root / "t.state")
            collected = collect_github(
                cfg, GithubReplay(rate_limit_after=5), "github",
                state=None, pr_state=None, sleep=slept.append,
            )
        self.assertEqual(slept, [1.0])
        self.assertEqual(collected.github["waits"], 1)
        self.assertEqual(collected.github["waited_seconds"], 1.0)
        self.assertTrue(collected.events, "the run must finish, not fail")


class CliTests(unittest.TestCase):
    """``ingest scrape --github``: the flags, the provenance, the report."""

    def test_no_prefilter_is_refused_for_github(self):
        from ingest.scrape_cli import main as scrape_main

        with tempfile.TemporaryDirectory() as tmp:
            code = scrape_main([
                "--github", "--repo", "demo/widget", "--no-prefilter",
                "--out", str(Path(tmp) / "x.tgz"), "--quiet",
            ])
        self.assertEqual(code, 2)

    def test_the_report_says_the_walk_was_capped(self):
        # ``--limit 3`` used to read like "this repo has 3 PRs": no line, exit 0.
        # The Jira report has always said it; the GitHub one must too.
        import contextlib
        import io
        import os
        from unittest import mock

        from ingest import github as github_mod
        from ingest.scrape_cli import main as scrape_main

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out, err = io.StringIO(), io.StringIO()
            env = {
                "MEGASPEED_DB": str(root / "cli.duckdb"),
                "MEGASPEED_IDENTITY": str(root / "cli-identity.json"),
                "MEGASPEED_TICKET_PROJECTS": "DEMO",
                "MEGASPEED_GH_TOKEN": "test-token-not-a-secret",
                "MEGASPEED_TEXT_CLASSIFY": "0",
            }
            with mock.patch.dict(os.environ, env, clear=False), \
                 mock.patch.object(
                     github_mod, "HttpGithubTransport",
                     lambda base, token="", **kw: GithubReplay(),
                 ):
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    code = scrape_main([
                        "--github", "--repo", "demo/widget", "--limit", "3",
                        "--no-push-class", "--no-source-check", "--quiet",
                        "--out", str(root / "cli.tgz"),
                        "--state-dir", str(root / "cli.state"),
                    ])
        self.assertEqual(code, 0)
        self.assertIn("truncated", out.getvalue())
        self.assertIn("--limit reached on demo/widget", out.getvalue())
        self.assertIn("watermark was NOT advanced", out.getvalue())

    def test_the_cli_names_the_forge_and_reports_the_fidelity_split(self):
        import contextlib
        import io
        import os
        from unittest import mock

        from ingest import github as github_mod
        from ingest.scrape_cli import main as scrape_main

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out, err = io.StringIO(), io.StringIO()
            env = {
                "MEGASPEED_DB": str(root / "cli.duckdb"),
                "MEGASPEED_IDENTITY": str(root / "cli-identity.json"),
                "MEGASPEED_TICKET_PROJECTS": "DEMO",
                "MEGASPEED_GH_TOKEN": "test-token-not-a-secret",
                "MEGASPEED_TEXT_CLASSIFY": "0",
            }
            with mock.patch.dict(os.environ, env, clear=False), \
                 mock.patch.object(
                     github_mod, "HttpGithubTransport",
                     lambda base, token="", **kw: GithubReplay(),
                 ):
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    code = scrape_main([
                        "--github", "--repo", "demo/widget",
                        "--since", "2026-01-01", "--no-push-class",
                        "--no-source-check", "--quiet",
                        "--out", str(root / "cli.tgz"),
                        "--state-dir", str(root / "cli.state"),
                        "--json",
                    ])
        self.assertEqual(code, 0, err.getvalue())
        report = json.loads(out.getvalue())
        self.assertEqual(report["source"], "github")
        self.assertEqual(report["prs_kept"], 8)
        # The fidelity split is in the JSON, with a producer for each side.
        for key in ("pushes_force", "pushes_inferred", "pushes_unobserved_h",
                    "not_read", "not_mapped", "dismissal_setting_unknown",
                    "requests_by_kind", "github"):
            self.assertIn(key, report)
        self.assertNotIn("test-token-not-a-secret", json.dumps(report))
        meta = report["meta"]["github"]
        self.assertEqual(meta["base_url"], "https://api.github.com")
        self.assertEqual(meta["repos"], ["demo/widget"])
        self.assertEqual(meta["since"], "2026-01-01")
        self.assertEqual(meta["concurrency"], 4)
        self.assertEqual(meta["token"], "present")  # presence, never the value
        self.assertNotIn("test-token-not-a-secret", json.dumps(report))


class ConfigTests(unittest.TestCase):
    """The env names the airgap tool is written against (prd/104 §7)."""

    def test_the_github_environment_names_are_the_documented_ones(self):
        import os
        from unittest import mock

        from ingest.config import load_config

        with mock.patch.dict(os.environ, {
            "MEGASPEED_GH_BASE_URL": "https://ghe.invalid/api/v3/",
            "MEGASPEED_GH_TOKEN": "t",
            "MEGASPEED_GH_REPOS": "demo/widget,demo/other",
            "MEGASPEED_GH_SINCE": "2026-01-01",
            "MEGASPEED_GH_CONCURRENCY": "6",
            "MEGASPEED_REF_DIGEST_REPO": "DEMO/widget",
            "MEGASPEED_TICKET_PROJECTS": "DEMO",
        }, clear=False):
            cfg = load_config()
        self.assertEqual(cfg.gh_base_url, "https://ghe.invalid/api/v3")
        self.assertEqual(cfg.gh_token, "t")
        self.assertEqual(cfg.gh_repos, (("demo", "widget"), ("demo", "other")))
        self.assertEqual(cfg.gh_since, "2026-01-01")
        self.assertEqual(cfg.gh_concurrency, 6)
        self.assertEqual(cfg.ref_digest_repo, "DEMO/widget")
        self.assertTrue(cfg.github_live)
        self.assertTrue(cfg.has_github_credentials)

    def test_a_bad_concurrency_or_repo_is_an_operator_error(self):
        import os
        from unittest import mock

        from ingest.config import load_config

        for env, value in (("MEGASPEED_GH_CONCURRENCY", "99"),
                           ("MEGASPEED_GH_REPOS", "not-a-repo")):
            with self.subTest(env=env):
                with mock.patch.dict(os.environ, {env: value}, clear=False):
                    with self.assertRaises(SystemExit):
                        load_config()


class RefDigestLabelTests(unittest.TestCase):
    """§8.8: the digest is keyed on a label that does not follow the rename."""

    def test_the_configured_label_keys_the_digest(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _config(root, name="digest")
            cfg.ref_digest_repo = "DEMO/legacy"
            seed_pepper(root / "digest.state")
            report = scrape(cfg, GithubReplay(), "github", out=root / "d.tgz",
                            state_dir=root / "digest.state", verify_quiet=False)
            import_bundle(cfg, report["bundle"], verify_contract=False)
            con = connect(cfg.db_path)
            try:
                attributes = json.loads(con.execute(
                    "SELECT CAST(attributes AS VARCHAR) FROM objects"
                    " WHERE object_id = 'PR:demo/widget#101'"
                ).fetchone()[0])
            finally:
                con.close()
        from ingest.pipeline import ref_digest
        from tests.parity_support import PARITY_PEPPER_HEX

        pepper = bytes.fromhex(PARITY_PEPPER_HEX)
        head_ref = {"displayId": "feature/DEMO-101-cache"}
        self.assertEqual(attributes["source_ref"], ref_digest("DEMO/legacy", head_ref, pepper))
        self.assertNotEqual(attributes["source_ref"], ref_digest("demo/widget", head_ref, pepper))


def _rows(cfg: Config) -> list[tuple]:
    """The store's rows a resume must reproduce exactly (no as_of)."""
    con = connect(cfg.db_path)
    try:
        events = con.execute(
            "SELECT event_key, ts, activity, actor, CAST(attributes AS VARCHAR)"
            " FROM events ORDER BY event_key"
        ).fetchall()
        objects = con.execute(
            # ``closed_at`` on an observed-resolved THREAD is *that run's*
            # observation instant (§8.6), so two runs cannot agree on it and the
            # column is compared by presence only.
            "SELECT object_id, object_type, state, created_at,"
            " COALESCE(CAST(closed_at AS VARCHAR), ''), head_commit"
            " FROM objects ORDER BY object_id"
        ).fetchall()
    finally:
        con.close()
    # A THREAD's ``closed_at`` is the observation instant of the run that saw the
    # resolution (§8.6), so two runs legitimately disagree on the value; only its
    # presence is comparable.
    objects = [
        (oid, kind, state, created, "set" if closed else "", head)
        for oid, kind, state, created, closed, head in objects
    ]
    return [("events", row) for row in events] + [("objects", row) for row in objects]


if __name__ == "__main__":
    unittest.main()


class RunStateTests(unittest.TestCase):
    """The rules a run must keep about its own state (prd/72, prd/104 §8.3).

    Each of these was a live defect found by exploration: a ``--limit`` run that
    advanced the watermark and silently shrank the next bundle, a ``--full``
    that was not reproducible because the per-PR head still fed the push rules,
    two runs that shared a ``prs.json.tmp``, and a corrupt cursor that was
    discarded as if it had never existed.
    """

    def test_a_limited_run_does_not_move_the_watermark(self):
        # prd/72's rule: a capped walk has not seen the source, so the watermark
        # ("everything before this instant is known") must stay where it was.
        # Moving it made the next run's overlap window drop the events of the
        # PRs the limited run *did* read (19 + 64 != 76).
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            limited = _scrape(root, limit=3, out="limited.tgz", state="limited.state")
            state = json.loads((root / "limited.state" / "watermark.json").read_text())
            self.assertIsNone(state["sources"]["github"]["watermark_ts"])
            self.assertIsNone(limited["watermark"])
            self.assertTrue(limited["truncated"])
            self.assertEqual(limited["truncated_repos"], ["demo/widget"])
            after = _scrape(root, out="after.tgz", state="limited.state")
            clean = _scrape(root, out="clean.tgz", state="clean.state")
            after_keys, clean_keys = _event_keys(root / "after.tgz"), _event_keys(
                root / "clean.tgz"
            )
        self.assertEqual(after_keys, clean_keys)
        self.assertFalse(after["truncated"])

    def test_two_full_runs_emit_the_same_rows(self):
        # ``--full`` is the documented rebuild ("a rebuild of the main side's
        # store needs that"). It consulted the recorded head, so the second
        # full run lost the snapshot push of a moved head.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _scrape(root, full=True, out="one.tgz")
            _scrape(root, full=True, out="two.tgz")
            one = read_bundle(root / "one.tgz")
            two = read_bundle(root / "two.tgz")
            one_keys = {event["event_key"] for event in one.events}
            two_keys = {event["event_key"] for event in two.events}
            one_objects = {obj["object_id"] for obj in one.objects}
            two_objects = {obj["object_id"] for obj in two.objects}
        self.assertEqual(one_keys, two_keys)
        self.assertEqual(one_objects, two_objects)
        self.assertIn(
            "demo/widget#103:gh:pushed:6d0d2973ff2b",
            two_keys,
            "the snapshot push of the moved head must survive a rebuild",
        )

    def test_the_progress_banner_names_the_github_scope_not_the_dc_one(self):
        # The first line of a run used ``cfg.repos`` (the Bitbucket list) even
        # for a GitHub scrape: it named repos the run never touched.
        import io

        from ingest.progress import ProgressReporter

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _config(root)
            cfg.repos = [("ENG", "platform")]
            cfg.gh_since = "2026-01-01"
            banner = io.StringIO()
            scrape(
                cfg, GithubReplay(), "github", out=root / "b.tgz",
                state_dir=root / "b.state", verify_quiet=False, limit=5,
                progress=ProgressReporter(stream=banner),
            )
        line = banner.getvalue()
        self.assertIn("demo/widget", line)
        self.assertNotIn("ENG/platform", line)
        self.assertIn("since 2026-01-01", line)
        self.assertIn("limit 5", line)

    def test_a_repo_that_cannot_be_read_does_not_cost_the_others_their_bundle(self):
        # A 404 on repo B used to abort the whole run *after* repo A's cursor was
        # committed: no bundle, and a state dir that claimed a walk had happened.
        class _HalfDead(GithubReplay):
            def request(self, method, path, **kw):
                if "/repos/demo/missing/" in str(path):
                    return Response(404, str(path), {}, {"message": "Not Found"})
                return super().request(method, path, **kw)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _config(root)
            cfg.gh_repos = (("demo", "widget"), ("demo", "missing"))
            report = scrape(
                cfg, _HalfDead(), "github", out=root / "x.tgz",
                state_dir=root / "x.state", verify_quiet=False,
            )
            bundle = read_bundle(root / "x.tgz")
        self.assertTrue(bundle.events, "the readable repo's rows must still land")
        self.assertEqual(report["prs_failed"], 1)
        self.assertTrue(report["partial"]["suspicious"])
        self.assertEqual([row["repo"] for row in report["failures"]], ["demo/missing"])
        self.assertIsNone(report["failures"][0]["pr_id"])
        self.assertIsNone(report["repo_watermarks"]["demo/missing"])
        self.assertIsNotNone(report["repo_watermarks"]["demo/widget"])

    def test_a_second_run_on_one_state_dir_is_refused_and_a_stale_lock_is_taken(self):
        from ingest.scrape import StateLock

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "held.state"
            lock = StateLock(state).acquire()
            try:
                with self.assertRaises(SystemExit) as caught:
                    _scrape(root, out="refused.tgz", state="held.state")
            finally:
                lock.release()
            self.assertIn("another scrape is running", str(caught.exception))
            self.assertFalse((root / "refused.tgz").exists())

            # A lock left by a killed run (a dead pid) is taken over, so
            # crash-resume still works.
            (state / "scrape.lock").write_text("999999999\n")
            report = _scrape(root, out="resumed.tgz", state="held.state")
            self.assertTrue(report["events"])
            self.assertFalse((state / "scrape.lock").exists())
            self.assertEqual(list(state.glob("*.tmp-*")), [])
            self.assertTrue((root / "resumed.tgz").is_file())

    def test_a_corrupt_prs_json_is_a_refusal_not_a_silent_full_re_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _scrape(root, out="one.tgz", state="s")
            cursor = root / "s" / "prs.json"
            text = cursor.read_text()
            cursor.write_text(text[: len(text) // 2])
            with self.assertRaises(SystemExit) as caught:
                _scrape(root, out="two.tgz", state="s")
            self.assertFalse((root / "two.tgz").exists())
        self.assertIn("prs.json", str(caught.exception))
        self.assertIn("not readable JSON", str(caught.exception))

    def test_a_request_carries_its_query_once(self):
        # ``_url`` already merges the params into the canonical URL (the ETag
        # key); handing them to the transport as well sent every request with
        # ``state=all&...&state=all&...`` and doubled every 404 message.
        class _Recording(GithubReplay):
            def __init__(self):
                super().__init__()
                self.params_seen = []

            def get(self, path, params=None, headers=None):
                self.params_seen.append(params)
                return super().get(path, params=params, headers=headers)

        replay = _Recording()
        client = GithubClient(replay, base_url=API_ROOT)
        list(client.iter_pulls("demo", "widget"))
        self.assertTrue(replay.params_seen)
        self.assertTrue(all(params is None for params in replay.params_seen))
        for url in replay.requests:
            keys = [key for key, _ in parse_qsl(urlsplit(url).query)]
            self.assertEqual(len(keys), len(set(keys)), url)


def _event_keys(path: Path) -> set[str]:
    return {event["event_key"] for event in read_bundle(path).events}
