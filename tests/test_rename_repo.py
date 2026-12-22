"""``ingest rename-repo``: one repo label, everywhere (prd/104 §4).

The forge change keeps every PR's number, so a PR keeps its identity -- but only
if the store stops calling one repo two names. These tests build a real store
from the fixture bundle (``import_bundle``, never a hand-made DuckDB file) and
assert the three things the command promises:

* every column that carries a repo label moves, and nothing else does (a
  ``COMMIT:`` id is a hash and must survive byte for byte);
* the continuous-numbering guarantee is **verified**: a store where the target
  numbers already exist is refused, with the ids named;
* a dry run and a second run write nothing at all, and the contract verify is
  green after the transaction.

§8.7 adds the two checks that make "same number" a fact instead of a premise:
``--map`` (a ``dc_number gh_number`` file, refusing an unmapped number) and
``--verify-content`` (per-PR ``created_at`` and ``ticket_keys``). The tests for
those live in :class:`NumberingTests` and :class:`ContentTests`.

    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import contextlib
import io
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ingest import fixtures
from ingest.__main__ import main as ingest_main
from ingest.importer import import_bundle
from ingest.rename_repo import (
    COLLISION_SHOWN,
    RenameError,
    read_content,
    read_map,
    rename_repo,
)
from ingest.scrape import scrape
from ingest.store import HEAD_COMMIT_RE, connect
from ingest.transport import FixtureTransport
from tests.ops_support import (
    NEW,
    OLD,
    OTHER,
    build_config,
    build_store,
    fork,
    rows,
    sha256,
    snapshot,
)


class RenameRepoCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        cls.base = build_store(cls.root)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def setUp(self):
        self.cfg = fork(self.base, self.root, self.id().rsplit(".", 1)[-1])


class HappyPathTests(RenameRepoCase):
    def test_every_table_moves_and_the_contract_stays_green(self):
        before = snapshot(self.cfg.db_path)
        report = rename_repo(self.cfg, db_path=self.cfg.db_path, old=OLD, new=NEW)

        self.assertTrue(report["verified"], report["problems"])
        self.assertFalse(report["refused"])
        self.assertEqual(report["prs_old"], before["prs"] - rows(
            self.cfg.db_path,
            "SELECT count(*) FROM objects WHERE object_type = 'PR' AND repo = ?", [OTHER],
        )[0][0])
        self.assertEqual(report["prs_new"], report["prs_old"])
        self.assertEqual(report["prs_old_after"], 0)

        after = snapshot(self.cfg.db_path)
        self.assertEqual(after["events"], before["events"])
        self.assertEqual(after["objects"], before["objects"])
        self.assertEqual(after["links"], before["links"])
        self.assertEqual(after["prs"], before["prs"])
        self.assertEqual(after["orphan_links"], 0)
        self.assertEqual(after["dangling_links"], 0)
        self.assertEqual(after["repos"], sorted([NEW, OTHER]))

        # events: the label and the key prefix, nothing else in the key
        self.assertEqual(
            rows(self.cfg.db_path, "SELECT count(*) FROM events WHERE repo = ?", [OLD])[0][0], 0
        )
        self.assertEqual(
            rows(self.cfg.db_path,
                 "SELECT count(*) FROM events WHERE substr(event_key, 1, ?) = ?",
                 [len(OLD) + 1, OLD + "#"])[0][0],
            0,
        )
        suffix = rows(self.cfg.db_path,
                      "SELECT event_key FROM events WHERE repo = ? ORDER BY 1 LIMIT 1", [NEW])[0][0]
        self.assertTrue(suffix.startswith(NEW + "#"), suffix)
        self.assertIn(":act:", suffix)

        # objects: the three repo-bearing prefixes, and the repo column
        for prefix in ("PR:", "THREAD:", "PRREV:"):
            self.assertEqual(
                rows(self.cfg.db_path,
                     "SELECT count(*) FROM objects WHERE substr(object_id, 1, ?) = ?",
                     [len(prefix) + len(OLD) + 1, prefix + OLD + "#"])[0][0],
                0,
                prefix,
            )
            self.assertGreater(
                rows(self.cfg.db_path,
                     "SELECT count(*) FROM objects WHERE object_type = ?"
                     " AND substr(object_id, 1, ?) = ?",
                     [prefix.rstrip(":"), len(prefix) + len(NEW) + 1,
                      prefix + NEW + "#"])[0][0],
                0,
                prefix,
            )
        self.assertEqual(
            rows(self.cfg.db_path, "SELECT count(*) FROM objects WHERE repo = ?", [OLD])[0][0], 0
        )

        # event_objects: both halves follow (the PRD names only object_id; a
        # link keyed by the old event_key would dangle otherwise)
        self.assertEqual(
            rows(self.cfg.db_path,
                 "SELECT count(*) FROM event_objects"
                 " WHERE substr(event_key, 1, ?) = ?",
                 [len(OLD) + 1, OLD + "#"])[0][0],
            0,
        )
        self.assertEqual(
            rows(self.cfg.db_path,
                 "SELECT count(*) FROM event_objects WHERE substr(object_id, 1, ?) = ?",
                 [len("PR:") + len(OLD) + 1, "PR:" + OLD + "#"])[0][0],
            0,
        )

        # annotations: only the one scoped to the old label moves
        self.assertEqual(
            rows(self.cfg.db_path, "SELECT scope FROM annotations ORDER BY date"),
            [(NEW,), (OTHER,)],
        )

    def test_the_counts_name_every_table_that_changed(self):
        report = rename_repo(self.cfg, db_path=self.cfg.db_path, old=OLD, new=NEW)
        self.assertEqual(
            set(report["counts"]),
            {
                "events.event_key", "events.repo",
                "objects.object_id (PR)", "objects.object_id (THREAD)",
                "objects.object_id (PRREV)", "objects.repo",
                "event_objects.event_key+object_id", "annotations.scope",
            },
        )
        self.assertGreater(report["total"], 0)

    def test_the_repo_count_is_every_object_row_at_the_old_label(self):
        # ``objects.repo`` moves on every row at the label, including the ones
        # whose id carries no repo (a ``COMMIT`` is a hash): the mapped types
        # alone are not the answer, and the plan must not under-count by exactly
        # those rows (the dry run is what an operator reads before applying).
        expected = rows(self.cfg.db_path,
                        "SELECT count(*) FROM objects WHERE repo = ?", [OLD])[0][0]
        commits = rows(
            self.cfg.db_path,
            "SELECT count(*) FROM objects WHERE object_type = 'COMMIT' AND repo = ?",
            [OLD],
        )[0][0]
        self.assertGreater(commits, 0, "the fixture has commit objects to count")
        report = rename_repo(self.cfg, db_path=self.cfg.db_path, old=OLD, new=NEW,
                             dry_run=True)
        self.assertEqual(report["counts"]["objects.repo"], expected)

    def test_a_commit_object_id_is_a_hash_and_is_never_rewritten(self):
        before = snapshot(self.cfg.db_path)
        commits_at_old = rows(
            self.cfg.db_path,
            "SELECT count(*) FROM objects WHERE object_type = 'COMMIT' AND repo = ?", [OLD],
        )[0][0]
        self.assertGreater(commits_at_old, 0)

        rename_repo(self.cfg, db_path=self.cfg.db_path, old=OLD, new=NEW)

        after = snapshot(self.cfg.db_path)
        self.assertEqual(after["commit_ids"], before["commit_ids"])
        for object_id in after["commit_ids"]:
            self.assertTrue(object_id.startswith("COMMIT:"), object_id)
            self.assertTrue(
                re.fullmatch(HEAD_COMMIT_RE, object_id[len("COMMIT:"):]), object_id
            )
            self.assertNotIn(OLD, object_id)
            self.assertNotIn(NEW, object_id)
        # ... while the commit rows' repo column did move with their repo
        self.assertEqual(
            rows(self.cfg.db_path,
                 "SELECT count(*) FROM objects WHERE object_type = 'COMMIT' AND repo = ?",
                 [OLD])[0][0],
            0,
        )
        self.assertEqual(
            rows(self.cfg.db_path,
                 "SELECT count(*) FROM objects WHERE object_type = 'COMMIT' AND repo = ?",
                 [NEW])[0][0],
            commits_at_old,
        )

    def test_a_backup_is_taken_before_the_transaction(self):
        report = rename_repo(self.cfg, db_path=self.cfg.db_path, old=OLD, new=NEW)
        self.assertIsNotNone(report["backup"])
        backup = Path(report["backup"])
        self.assertTrue(backup.is_file())
        self.assertIn(".bak-rename-", backup.name)
        self.assertNotEqual(sha256(backup), sha256(self.cfg.db_path))

    def test_no_backup_flag_writes_none(self):
        report = rename_repo(
            self.cfg, db_path=self.cfg.db_path, old=OLD, new=NEW, backup=False
        )
        self.assertIsNone(report["backup"])
        self.assertEqual(
            list(self.root.glob(f"{self.cfg.db_path.name}.bak-rename-*")), []
        )


class SafetyTests(RenameRepoCase):
    def test_a_dry_run_writes_nothing(self):
        before_hash = sha256(self.cfg.db_path)
        before = snapshot(self.cfg.db_path)
        report = rename_repo(
            self.cfg, db_path=self.cfg.db_path, old=OLD, new=NEW, dry_run=True
        )
        self.assertTrue(report["dry_run"])
        self.assertGreater(report["total"], 0, "the plan must show what would move")
        self.assertTrue(report["verified"], report["problems"])
        self.assertIsNone(report["backup"])
        self.assertEqual(sha256(self.cfg.db_path), before_hash)
        self.assertEqual(snapshot(self.cfg.db_path), before)
        self.assertEqual(
            list(self.root.glob(f"{self.cfg.db_path.name}.bak-rename-*")), [])

    def test_a_colliding_target_is_refused_with_the_ids(self):
        # Both labels hold PR 100/101/102/103, so this pair cannot be one repo.
        before_hash = sha256(self.cfg.db_path)
        report = rename_repo(
            self.cfg, db_path=self.cfg.db_path, old=OTHER, new=OLD, dry_run=True
        )
        self.assertTrue(report["refused"])
        collisions = report["collisions"]
        self.assertGreater(collisions["count"], 0)
        self.assertGreater(len(collisions["events"]), 0)
        self.assertGreater(len(collisions["objects"]), 0)
        self.assertIn("events:", " ".join(report["collision_lines"]))
        self.assertIn("continuous-numbering", " ".join(report["collision_lines"]))
        self.assertEqual(sha256(self.cfg.db_path), before_hash)

        # ... and the apply refuses too, which is the point: no backup, no write.
        refused = rename_repo(self.cfg, db_path=self.cfg.db_path, old=OTHER, new=OLD)
        self.assertTrue(refused["refused"])
        self.assertGreater(refused["total"], 0, "the plan still shows the rows it refuses")
        self.assertIsNone(refused["backup"])
        self.assertEqual(sha256(self.cfg.db_path), before_hash)
        self.assertEqual(list(self.root.glob(f"{self.cfg.db_path.name}.bak-rename-*")), [])

    def test_the_collision_list_is_capped_and_counted(self):
        report = rename_repo(
            self.cfg, db_path=self.cfg.db_path, old=OTHER, new=OLD, dry_run=True
        )
        lines = report["collision_lines"]
        detail = [line for line in lines if line.startswith("  ")]
        self.assertLessEqual(
            len(detail), COLLISION_SHOWN * 3 + 3, "the printed ids must stay bounded"
        )
        total = f"{report['collisions']['count']} target id(s) in total"
        self.assertTrue(any(total in line for line in lines), lines)

    def test_force_merges_and_never_overwrites(self):
        """The force policy, as documented: colliding rows stay, the rest move.

        Nothing at the target is overwritten and nothing is deleted, so the
        rows that cannot move are still there, byte for byte, under the old
        label -- and the links that did move are whole.
        """
        before = snapshot(self.cfg.db_path)
        # every row of the target label, so "nothing was overwritten" is exact
        target_before = rows(
            self.cfg.db_path,
            "SELECT event_key, ts, activity, actor, repo, pr_id FROM events"
            " WHERE repo = ? ORDER BY 1", [OLD],
        )
        old_before = rows(
            self.cfg.db_path,
            "SELECT event_key, repo, pr_id FROM events WHERE repo = ? ORDER BY 1", [OTHER],
        )

        report = rename_repo(
            self.cfg, db_path=self.cfg.db_path, old=OTHER, new=OLD, force=True
        )
        self.assertTrue(report["verified"], report["problems"])
        self.assertGreater(report["total"], 0, "the non-colliding rows must still move")
        self.assertEqual(report["prs_new"], before["prs"] - report["prs_old_after"])
        self.assertGreater(report["prs_old_after"], 0)
        self.assertTrue(any("--force kept" in note for note in report["notes"]))

        after = snapshot(self.cfg.db_path)
        self.assertEqual(sorted(after["repos"]), sorted([OLD, OTHER]))
        self.assertEqual(after["orphan_links"], 0)
        self.assertEqual(after["dangling_links"], 0)
        self.assertEqual(after["events"], before["events"])
        self.assertEqual(after["links"], before["links"])

        # the target label holds exactly what it held, plus the rows that moved
        target_after = rows(
            self.cfg.db_path,
            "SELECT event_key, ts, activity, actor, repo, pr_id FROM events"
            " WHERE repo = ? ORDER BY 1", [OLD],
        )
        for row in target_before:
            self.assertIn(row, target_after)
        moved = [row for row in target_after if row not in target_before]
        self.assertGreater(len(moved), 0)

        # every colliding row is still under the old label, unchanged
        collided = {
            line.split("  (target")[0].strip()
            for line in report["collision_lines"] if line.startswith("  ")
        }
        old_after = rows(
            self.cfg.db_path,
            "SELECT event_key, repo, pr_id FROM events WHERE repo = ? ORDER BY 1", [OTHER],
        )
        still = {row[0] for row in old_after}
        for row in old_before:
            if row[0] in collided:
                self.assertIn(row, old_after, f"{row[0]} must stay under the old label")
        self.assertTrue(still, "a forced run must leave the colliding rows behind")
        self.assertLess(len(old_after), len(old_before), "some rows must have moved")

    def test_a_store_that_already_fails_the_contract_is_not_written(self):
        bad = fork(self.base, self.root, "off-contract")
        con = connect(bad.db_path)
        try:
            # prose in an identifier column: the contract's own failure mode
            con.execute(
                "UPDATE events SET actor = 'bad actor'"
                " WHERE event_key = (SELECT min(event_key) FROM events)"
            )
        finally:
            con.close()
        before_hash = sha256(bad.db_path)
        with self.assertRaises(RenameError) as caught:
            rename_repo(bad, db_path=bad.db_path, old=OLD, new=NEW)
        self.assertIn("contract", str(caught.exception))
        self.assertEqual(sha256(bad.db_path), before_hash)


class LegacyStoreTests(RenameRepoCase):
    def test_a_store_without_an_annotations_table_still_renames(self):
        # A store built before prd/61 has no annotations table at all.
        legacy = fork(self.base, self.root, "pre-annotations")
        con = connect(legacy.db_path)
        try:
            con.execute("DROP TABLE annotations")
        finally:
            con.close()
        before = rows(
            legacy.db_path, "SELECT count(*) FROM events WHERE repo = ?", [OLD]
        )[0][0]
        report = rename_repo(legacy, db_path=legacy.db_path, old=OLD, new=NEW)
        self.assertTrue(report["verified"], report["problems"])
        self.assertNotIn("annotations.scope", report["counts"])
        self.assertEqual(
            rows(legacy.db_path, "SELECT count(*) FROM events WHERE repo = ?", [NEW])[0][0],
            before,
        )
        self.assertEqual(
            rows(legacy.db_path, "SELECT count(*) FROM events WHERE repo = ?", [OLD])[0][0], 0
        )


class ReRunTests(RenameRepoCase):
    def test_a_second_run_is_a_no_op_with_zero_counts(self):
        first = rename_repo(self.cfg, db_path=self.cfg.db_path, old=OLD, new=NEW)
        self.assertGreater(first["total"], 0)
        after_first = sha256(self.cfg.db_path)

        second = rename_repo(self.cfg, db_path=self.cfg.db_path, old=OLD, new=NEW)
        self.assertTrue(second["unchanged"])
        self.assertEqual(second["counts"], {})
        self.assertEqual(second["total"], 0)
        self.assertTrue(second["verified"], second["problems"])
        self.assertIsNone(second["backup"])
        self.assertEqual(sha256(self.cfg.db_path), after_first)
        self.assertEqual(
            len(list(self.root.glob(f"{self.cfg.db_path.name}.bak-rename-*"))), 1)

    def test_reversing_the_rename_restores_the_label(self):
        rename_repo(self.cfg, db_path=self.cfg.db_path, old=OLD, new=NEW)
        back = rename_repo(self.cfg, db_path=self.cfg.db_path, old=NEW, new=OLD)
        self.assertTrue(back["verified"], back["problems"])
        self.assertEqual(back["prs_old_after"], 0)
        self.assertEqual(snapshot(self.cfg.db_path)["repos"], sorted([OLD, OTHER]))


class NumberingTests(RenameRepoCase):
    """§8.7: the number is verified, not assumed."""

    def platform_prs(self) -> list[int]:
        return [
            int(row[0]) for row in rows(
                self.cfg.db_path,
                "SELECT pr_id FROM objects WHERE object_type = 'PR' AND repo = ?"
                " ORDER BY pr_id", [OLD],
            )
        ]

    def identity_map(self) -> dict[int, int]:
        return {number: number for number in self.platform_prs()}

    def retyped_map(self) -> dict[int, int]:
        return {number: number + 1000 for number in self.platform_prs()}

    def test_a_map_retypes_every_number_and_keeps_the_links_whole(self):
        before = snapshot(self.cfg.db_path)
        old_numbers = self.platform_prs()
        numbers = self.retyped_map()
        report = rename_repo(
            self.cfg, db_path=self.cfg.db_path, old=OLD, new=NEW, numbers=numbers
        )
        self.assertEqual(report["refusals"], [])
        self.assertTrue(report["verified"], report["problems"])
        self.assertFalse(report["assumed"])
        self.assertEqual(report["mapped"], len(numbers))
        self.assertEqual(report["unmapped"], [])
        self.assertEqual(report["map"]["retyped"], len(numbers))
        self.assertGreater(report["counts"]["events.pr_id"], 0)
        self.assertGreater(report["counts"]["objects.pr_id"], 0)

        after = snapshot(self.cfg.db_path)
        self.assertEqual(after["events"], before["events"])
        self.assertEqual(after["objects"], before["objects"])
        self.assertEqual(after["links"], before["links"])
        self.assertEqual(after["orphan_links"], 0)
        self.assertEqual(after["dangling_links"], 0)

        # every event carries its new number in both the column and the key
        for event_key, pr_id, repo in rows(
            self.cfg.db_path,
            "SELECT event_key, pr_id, repo FROM events WHERE repo = ?", [NEW],
        ):
            self.assertIn(int(pr_id), numbers.values())
            self.assertTrue(event_key.startswith(f"{NEW}#{int(pr_id)}:"), event_key)
        self.assertEqual(
            rows(self.cfg.db_path,
                 "SELECT count(*) FROM events WHERE repo = ? AND pr_id IN"
                 " (SELECT unnest(CAST(? AS BIGINT[])))", [NEW, sorted(numbers)]),
            [(0,)],
        )

        # ... and so does every object id that embeds a number
        for object_type, object_id, pr_id in rows(
            self.cfg.db_path,
            "SELECT object_type, object_id, pr_id FROM objects"
            " WHERE object_type IN ('PR', 'THREAD', 'PRREV') AND repo = ?", [NEW],
        ):
            prefix = f"{object_type}:"
            self.assertTrue(
                object_id.startswith(f"{prefix}{NEW}#{int(pr_id)}"), object_id
            )
        for old_number in old_numbers:
            self.assertEqual(
                rows(self.cfg.db_path,
                     "SELECT object_id FROM objects WHERE object_id = ?",
                     [f"PR:{NEW}#{old_number}"]),
                [],
                "an old number must not survive at the new label",
            )
        # the retyped PR is addressable under its new name
        for target in numbers.values():
            self.assertTrue(rows(self.cfg.db_path,
                                 "SELECT 1 FROM objects WHERE object_type = 'PR'"
                                 " AND object_id = ?", [f"PR:{NEW}#{target}"]))

    def test_an_unmapped_number_is_refused_without_writing(self):
        numbers = self.identity_map()
        dropped = sorted(numbers)[-1]
        del numbers[dropped]
        before_hash = sha256(self.cfg.db_path)

        report = rename_repo(
            self.cfg, db_path=self.cfg.db_path, old=OLD, new=NEW, numbers=numbers
        )
        self.assertEqual(report["unmapped"], [dropped])
        self.assertTrue(report["refused"])
        self.assertIn("not in the number map", report["refusals"][0])
        self.assertIn(f"#{dropped}", report["refusals"][0])
        self.assertIsNone(report["backup"])
        self.assertEqual(sha256(self.cfg.db_path), before_hash)

        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = ingest_main([
                "rename-repo", "--from", OLD, "--to", NEW,
                "--db", str(self.cfg.db_path),
                "--map", self.write_map(numbers),
            ])
        self.assertEqual(code, 1)
        self.assertIn("not in the number map", err.getvalue())
        self.assertEqual(sha256(self.cfg.db_path), before_hash)

    def test_a_mapped_number_that_collides_is_refused(self):
        # Move the other repo in first, so the target label has PRs 100/102/103.
        rename_repo(self.cfg, db_path=self.cfg.db_path, old=OTHER, new=NEW,
                    numbers={number: number for number in [100, 102, 103]})
        before_hash = sha256(self.cfg.db_path)
        report = rename_repo(
            self.cfg, db_path=self.cfg.db_path, old=OLD, new=NEW,
            numbers=self.identity_map(),
        )
        self.assertTrue(report["refused"])
        self.assertGreater(report["collisions"]["count"], 0)
        self.assertIn("already exist", report["refusals"][0])
        self.assertEqual(sha256(self.cfg.db_path), before_hash)

    def test_a_map_that_retypes_away_from_a_collision_is_accepted(self):
        rename_repo(self.cfg, db_path=self.cfg.db_path, old=OTHER, new=NEW,
                    numbers={number: number for number in [100, 102, 103]})
        report = rename_repo(
            self.cfg, db_path=self.cfg.db_path, old=OLD, new=NEW,
            numbers=self.retyped_map(),
        )
        self.assertEqual(report["refusals"], [])
        self.assertTrue(report["verified"], report["problems"])
        self.assertEqual(report["prs_old_after"], 0)
        self.assertEqual(report["prs_new"], 7)

    def test_force_with_a_map_moves_the_free_numbers_only(self):
        # The other repo takes the new label first, so #100 and #102 are taken.
        rename_repo(self.cfg, db_path=self.cfg.db_path, old=OTHER, new=NEW,
                    numbers={number: number for number in [100, 102, 103]})
        before = snapshot(self.cfg.db_path)
        numbers = {100: 100, 101: 501, 102: 102, 103: 503}
        report = rename_repo(
            self.cfg, db_path=self.cfg.db_path, old=OLD, new=NEW,
            numbers=numbers, force=True,
        )
        self.assertTrue(report["verified"], report["problems"])
        self.assertGreater(report["collisions"]["count"], 0)
        after = snapshot(self.cfg.db_path)
        self.assertEqual(after["orphan_links"], 0)
        self.assertEqual(after["dangling_links"], 0)
        self.assertEqual(after["events"], before["events"])
        self.assertEqual(after["links"], before["links"])
        # the free numbers moved, the taken ones stayed under the old label
        for target in (501, 503):
            self.assertTrue(rows(self.cfg.db_path,
                                 "SELECT 1 FROM objects WHERE object_type = 'PR'"
                                 " AND object_id = ?", [f"PR:{NEW}#{target}"]), target)
        for stuck in (100, 102):
            self.assertTrue(rows(self.cfg.db_path,
                                 "SELECT 1 FROM objects WHERE object_type = 'PR'"
                                 " AND object_id = ?", [f"PR:{OLD}#{stuck}"]), stuck)
        self.assertEqual(report["prs_old_after"], 2)

    def test_the_map_asserts_identity_and_the_report_says_so(self):
        report = rename_repo(
            self.cfg, db_path=self.cfg.db_path, old=OLD, new=NEW,
            numbers=self.retyped_map(), dry_run=True,
        )
        text = " ".join(report["notes"])
        self.assertIn("asserts the identity", text)
        self.assertIn("collisions and unmapped numbers are still refused", text)

    def test_the_mapping_lists_the_retyped_pairs_first(self):
        # An operator reads the report to see what *moved*: the pairs that keep
        # their number are the boring half and belong below them.
        numbers = self.identity_map()
        lowest = sorted(numbers)[:2]
        for number in lowest:
            numbers[number] = number + 1000
        report = rename_repo(
            self.cfg, db_path=self.cfg.db_path, old=OLD, new=NEW,
            numbers=numbers, dry_run=True,
        )
        listed = [row["number"] for row in report["map"]["rows"]]
        self.assertEqual(listed[:2], lowest)
        self.assertEqual(report["map"]["retyped"], 2)
        self.assertEqual(len(listed), len(numbers))

    def test_without_a_map_the_assumption_is_stated(self):
        report = rename_repo(
            self.cfg, db_path=self.cfg.db_path, old=OLD, new=NEW, dry_run=True
        )
        self.assertTrue(report["assumed"])
        self.assertEqual(report["mapped"], 0)
        self.assertEqual(report["unmapped"], [])
        self.assertIsNone(report["map"])

        out = io.StringIO()
        before_hash = sha256(self.cfg.db_path)
        with contextlib.redirect_stdout(out):
            code = ingest_main([
                "rename-repo", "--from", OLD, "--to", NEW,
                "--db", str(self.cfg.db_path), "--dry-run",
            ])
        self.assertEqual(code, 0)
        self.assertIn("numbering assumed continuous; pass --map to verify", out.getvalue())
        self.assertEqual(sha256(self.cfg.db_path), before_hash)

        machine = io.StringIO()
        with contextlib.redirect_stdout(machine):
            code = ingest_main([
                "rename-repo", "--from", OLD, "--to", NEW,
                "--db", str(self.cfg.db_path), "--dry-run", "--json",
            ])
        self.assertEqual(code, 0)
        payload = json.loads(machine.getvalue())
        self.assertTrue(payload["assumed"])
        self.assertEqual(payload["unmapped"], [])
        self.assertEqual(payload["mapped"], 0)

    def test_json_carries_the_numbering_fields(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = ingest_main([
                "rename-repo", "--from", OLD, "--to", NEW,
                "--db", str(self.cfg.db_path), "--dry-run", "--json",
                "--map", self.write_map(self.retyped_map(), "retyped.map"),
            ])
        self.assertEqual(code, 0)
        report = json.loads(out.getvalue())
        self.assertFalse(report["assumed"])
        self.assertEqual(report["mapped"], 4)
        self.assertEqual(report["unmapped"], [])
        self.assertEqual(report["map"]["retyped"], 4)
        self.assertEqual(len(report["map"]["rows"]), 4)
        self.assertEqual(report["map"]["path"], str(self.root / "retyped.map"))

    def test_json_carries_the_unmapped_numbers(self):
        numbers = self.identity_map()
        dropped = sorted(numbers)[0]
        del numbers[dropped]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = ingest_main([
                "rename-repo", "--from", OLD, "--to", NEW,
                "--db", str(self.cfg.db_path), "--dry-run", "--json",
                "--map", self.write_map(numbers),
            ])
        self.assertEqual(code, 1)
        report = json.loads(out.getvalue())
        self.assertEqual(report["unmapped"], [dropped])
        self.assertEqual(report["mapped"], 3)

    def test_a_dry_run_prints_the_mapping(self):
        numbers = self.retyped_map()
        out = io.StringIO()
        before_hash = sha256(self.cfg.db_path)
        with contextlib.redirect_stdout(out):
            code = ingest_main([
                "rename-repo", "--from", OLD, "--to", NEW,
                "--db", str(self.cfg.db_path), "--dry-run",
                "--map", self.write_map(numbers),
            ])
        self.assertEqual(code, 0)
        text = out.getvalue()
        self.assertIn("numbering", text)
        self.assertIn("4 pair(s)", text)
        for number, target in sorted(numbers.items()):
            self.assertIn(f"#{number} → #{target}", text)
        self.assertIn("nothing written", text)
        self.assertEqual(sha256(self.cfg.db_path), before_hash)

    def test_two_numbers_onto_one_target_are_refused(self):
        # read_map refuses the file, but the API must refuse the dict too: the
        # collision check cannot see a target that does not exist yet.
        numbers = {100: 500, 101: 500, 102: 502, 103: 503}
        before_hash = sha256(self.cfg.db_path)
        report = rename_repo(
            self.cfg, db_path=self.cfg.db_path, old=OLD, new=NEW, numbers=numbers
        )
        self.assertTrue(report["refused"])
        self.assertIn("two PRs to one target", report["refusals"][0])
        self.assertEqual(sha256(self.cfg.db_path), before_hash)

    def test_unused_map_entries_are_reported(self):
        numbers = self.retyped_map()
        numbers[9999] = 8888
        report = rename_repo(
            self.cfg, db_path=self.cfg.db_path, old=OLD, new=NEW,
            numbers=numbers, dry_run=True,
        )
        self.assertEqual(report["map"]["unused"], [9999])
        self.assertTrue(any("#9999" in note for note in report["notes"]))

    def test_map_numbers_that_are_identity_still_move_the_label_only(self):
        report = rename_repo(
            self.cfg, db_path=self.cfg.db_path, old=OLD, new=NEW,
            numbers=self.identity_map(),
        )
        self.assertTrue(report["verified"], report["problems"])
        self.assertNotIn("events.pr_id", report["counts"])
        self.assertNotIn("objects.pr_id", report["counts"])
        self.assertEqual(report["map"]["retyped"], 0)

    def test_a_swap_map_applies_and_the_content_follows_its_number(self):
        """The review's F1: two PRs trading numbers. A swap is not a collision.

        Both target ids are free (the label is new), so the collision check
        cannot see it -- the per-PR content check is the only defence. What the
        rename must get right is that a PR's *history* moves with its number.
        """
        created = {
            int(pr_id): created_at for pr_id, created_at in rows(
                self.cfg.db_path,
                "SELECT pr_id, created_at FROM objects"
                " WHERE object_type = 'PR' AND repo = ?", [OLD],
            )
        }
        numbers = {100: 101, 101: 100, 102: 103, 103: 102}
        report = rename_repo(
            self.cfg, db_path=self.cfg.db_path, old=OLD, new=NEW, numbers=numbers
        )
        self.assertEqual(report["refusals"], [])
        self.assertTrue(report["verified"], report["problems"])
        self.assertEqual(report["collisions"]["count"], 0)

        after = {
            int(pr_id): created_at for pr_id, created_at in rows(
                self.cfg.db_path,
                "SELECT pr_id, created_at FROM objects"
                " WHERE object_type = 'PR' AND repo = ?", [NEW],
            )
        }
        self.assertEqual(sorted(after), sorted(numbers.values()))
        for source, target in numbers.items():
            self.assertEqual(after[target], created[source], f"#{source} → #{target}")

        # and the events followed: no key disagrees with its own pr_id
        self.assertEqual(
            rows(self.cfg.db_path,
                 "SELECT count(*) FROM events WHERE repo = ?"
                 " AND regexp_extract(event_key, '#(\\d+):', 1) <> CAST(pr_id AS VARCHAR)",
                 [NEW]),
            [(0,)],
        )
        self.assertEqual(snapshot(self.cfg.db_path)["orphan_links"], 0)
        self.assertEqual(snapshot(self.cfg.db_path)["dangling_links"], 0)

    def test_the_shape_gate_refuses_a_key_that_does_not_embed_its_number(self):
        con = connect(self.cfg.db_path)
        try:
            con.execute(
                "UPDATE events SET pr_id = 999"
                " WHERE event_key = (SELECT min(event_key) FROM events WHERE repo = ?)",
                [OLD],
            )
        finally:
            con.close()
        before_hash = sha256(self.cfg.db_path)
        report = rename_repo(
            self.cfg, db_path=self.cfg.db_path, old=OLD, new=NEW, dry_run=True
        )
        self.assertTrue(report["refused"])
        self.assertIn("does not embed its own label#number", report["refusals"][0])
        self.assertEqual(sha256(self.cfg.db_path), before_hash)

    def write_map(self, numbers: dict[int, int], name: str = "numbers.map") -> str:
        path = self.root / name
        path.write_text(
            "# dc number, gh number\n"
            + "".join(f"{number} {target}\n" for number, target in sorted(numbers.items()))
        )
        return str(path)


class ContentTests(RenameRepoCase):
    """§8.7: the per-PR check an aggregate metric cannot make."""

    def content_from_store(self, repo: str = OLD) -> dict:
        return {
            int(pr_id): {
                "created_at": created_at.isoformat() if created_at else None,
                "ticket_keys": list(ticket_keys or []),
            }
            for pr_id, created_at, ticket_keys in rows(
                self.cfg.db_path,
                "SELECT pr_id, created_at, ticket_keys FROM objects"
                " WHERE object_type = 'PR' AND repo = ? ORDER BY pr_id", [repo],
            )
        }

    def write_content(self, payload: dict, name: str = "content.json") -> str:
        path = self.root / name
        path.write_text(json.dumps(payload, indent=2, sort_keys=True))
        return str(path)

    def test_a_matching_content_file_passes(self):
        report = rename_repo(
            self.cfg, db_path=self.cfg.db_path, old=OLD, new=NEW,
            content=self.content_from_store(), content_path="content.json",
        )
        self.assertEqual(report["refusals"], [])
        self.assertEqual(report["content"]["problems"], [])
        self.assertEqual(report["content"]["checked"], 4)
        self.assertTrue(report["verified"], report["problems"])

    def test_a_wrong_created_at_is_refused(self):
        # A swap: both PRs exist, both have history -- only the dates disagree.
        numbers = sorted(self.content_from_store())
        payload = self.content_from_store()
        first, second = numbers[0], numbers[1]
        payload[first]["created_at"], payload[second]["created_at"] = (
            payload[second]["created_at"], payload[first]["created_at"],
        )
        before_hash = sha256(self.cfg.db_path)
        report = rename_repo(
            self.cfg, db_path=self.cfg.db_path, old=OLD, new=NEW,
            content=payload, content_path="content.json",
        )
        self.assertTrue(report["refused"])
        kinds = {problem["kind"] for problem in report["content"]["problems"]}
        self.assertEqual(kinds, {"created_at"})
        self.assertIn("content check(s) disagree", report["refusals"][0])
        self.assertEqual(sha256(self.cfg.db_path), before_hash)

        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = ingest_main([
                "rename-repo", "--from", OLD, "--to", NEW,
                "--db", str(self.cfg.db_path), "--dry-run",
                "--verify-content", self.write_content(payload),
            ])
        self.assertEqual(code, 1)
        self.assertIn("RENAME REFUSED", err.getvalue())
        self.assertIn("created_at", err.getvalue())

    def test_swapped_ticket_keys_are_refused(self):
        payload = self.content_from_store()
        with_keys = [number for number, entry in payload.items() if entry["ticket_keys"]]
        self.assertGreaterEqual(len(with_keys), 2)
        first, second = sorted(with_keys)[:2]
        payload[first]["ticket_keys"], payload[second]["ticket_keys"] = (
            payload[second]["ticket_keys"], payload[first]["ticket_keys"],
        )
        report = rename_repo(
            self.cfg, db_path=self.cfg.db_path, old=OLD, new=NEW,
            content=payload, content_path="content.json",
        )
        self.assertTrue(report["refused"])
        self.assertEqual(
            {problem["kind"] for problem in report["content"]["problems"]},
            {"ticket_keys"},
        )

    def test_a_pr_missing_from_the_file_is_refused(self):
        payload = self.content_from_store()
        dropped = sorted(payload)[0]
        del payload[dropped]
        report = rename_repo(
            self.cfg, db_path=self.cfg.db_path, old=OLD, new=NEW,
            content=payload, content_path="content.json",
        )
        self.assertTrue(report["refused"])
        missing = [
            problem for problem in report["content"]["problems"]
            if problem["kind"] == "missing"
        ]
        self.assertEqual([problem["number"] for problem in missing], [dropped])

    def test_the_report_lists_at_most_twenty_problems(self):
        payload = self.content_from_store()
        for entry in payload.values():
            entry["ticket_keys"] = ["ZZZ-1"]
        report = rename_repo(
            self.cfg, db_path=self.cfg.db_path, old=OLD, new=NEW,
            content=payload, content_path="content.json",
        )
        self.assertGreaterEqual(len(report["content"]["problems"]), 2)
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = ingest_main([
                "rename-repo", "--from", OLD, "--to", NEW,
                "--db", str(self.cfg.db_path), "--dry-run",
                "--verify-content", self.write_content(payload),
            ])
        self.assertEqual(code, 1)
        printed = [line for line in err.getvalue().splitlines()
                   if line.strip().startswith("content #")]
        self.assertLessEqual(len(printed), COLLISION_SHOWN)


class MapFileTests(unittest.TestCase):
    """The ``--map`` file format, parsed before the store is opened."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, text: str) -> Path:
        path = self.root / "map.txt"
        path.write_text(text)
        return path

    def test_comments_blank_lines_and_inline_comments_are_allowed(self):
        path = self.write(
            "# old new\n"
            "\n"
            "100 205   # retyped by the handover\n"
            "101 101\n"
            " 102   302\n"
        )
        self.assertEqual(read_map(path), {100: 205, 101: 101, 102: 302})

    def test_a_bad_line_names_its_line_number(self):
        with self.assertRaises(RenameError) as caught:
            read_map(self.write("100 205\n100\n"))
        self.assertIn(":2:", str(caught.exception))

    def test_non_numeric_numbers_are_refused(self):
        with self.assertRaises(RenameError):
            read_map(self.write("100 five\n"))

    def test_a_number_mapped_twice_is_refused(self):
        with self.assertRaises(RenameError) as caught:
            read_map(self.write("100 205\n100 206\n"))
        self.assertIn("mapped twice", str(caught.exception))

    def test_two_numbers_mapped_to_one_target_are_refused(self):
        # The collision check cannot see this: the target does not exist yet.
        with self.assertRaises(RenameError) as caught:
            read_map(self.write("100 205\n101 205\n"))
        self.assertIn("target of both", str(caught.exception))

    def test_an_empty_or_missing_map_is_refused(self):
        with self.assertRaises(RenameError):
            read_map(self.write("# nothing here\n"))
        with self.assertRaises(RenameError):
            read_map(self.root / "nope.txt")

    def test_a_zero_number_is_refused(self):
        # PR numbers start at one. A ``0`` is an operator slip, and accepting it
        # would later surface as "an entry that names no PR" instead of a
        # refusal at the point of the mistake.
        with self.assertRaises(RenameError) as caught:
            read_map(self.write("0 205\n"))
        self.assertIn(":1:", str(caught.exception))
        with self.assertRaises(RenameError):
            read_map(self.write("100 0\n"))

    def test_the_content_file_is_parsed_and_validated(self):
        path = self.root / "content.json"
        path.write_text(json.dumps({
            "100": {"created_at": "2026-01-05T09:00:00Z", "ticket_keys": ["PROJ-1"]},
            "#101": {"created_at": "2026-01-06"},
        }))
        parsed = read_content(path)
        self.assertEqual(parsed[101], {"created_at": "2026-01-06", "ticket_keys": None})
        path.write_text(json.dumps({"not a number": {}}))
        with self.assertRaises(RenameError):
            read_content(path)
        path.write_text(json.dumps([1, 2]))
        with self.assertRaises(RenameError):
            read_content(path)


class CliTests(RenameRepoCase):
    def test_cli_dry_run_routes_and_writes_nothing(self):
        before_hash = sha256(self.cfg.db_path)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = ingest_main([
                "rename-repo", "--from", OLD, "--to", NEW,
                "--db", str(self.cfg.db_path), "--dry-run",
            ])
        self.assertEqual(code, 0)
        text = out.getvalue()
        self.assertIn(f"{OLD} → {NEW}", text)
        self.assertIn("nothing written", text)
        self.assertEqual(sha256(self.cfg.db_path), before_hash)

    def test_cli_refuses_a_collision_with_exit_1(self):
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = ingest_main([
                "rename-repo", "--from", OTHER, "--to", OLD,
                "--db", str(self.cfg.db_path), "--dry-run",
            ])
        self.assertEqual(code, 1)
        self.assertIn("RENAME REFUSED", err.getvalue())

    def test_cli_rejects_a_bad_label_before_touching_the_store(self):
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = ingest_main([
                "rename-repo", "--from", "platform", "--to", NEW,
                "--db", str(self.cfg.db_path),
            ])
        self.assertEqual(code, 2)
        self.assertIn("not a repo label", err.getvalue())

    def test_cli_apply_is_green(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = ingest_main([
                "rename-repo", "--from", OLD, "--to", NEW, "--db", str(self.cfg.db_path),
            ])
        self.assertEqual(code, 0)
        self.assertIn("contract       OK", out.getvalue())

    def test_a_missing_store_is_refused(self):
        with self.assertRaises(RenameError):
            rename_repo(
                self.cfg, db_path=self.root / "nope.duckdb", old=OLD, new=NEW
            )


if __name__ == "__main__":
    unittest.main()


class PreRenameBundleTests(unittest.TestCase):
    """A bundle scraped *before* a rename lands on the label the store uses now.

    The fault: ``rename-repo`` moved every stored row, then importing the
    pre-rename bundle added a second copy of the same repo under the old label
    (445 -> 661 events, 43 -> 65 PRs, exit 0, contract OK). The mapping is
    recorded in ``repo_renames`` and the import rewrites the incoming rows
    before writing, so the merge dedupes them.
    """

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        cls.base = build_store(cls.root)
        # The "older bundle": the same fixture, scraped under the old labels.
        cls.pre = cls.root / "pre.tgz"
        scrape(
            build_config(cls.root, "pre"),
            FixtureTransport(fixtures.generate(n=8, seed=41)),
            "fixture",
            out=cls.pre,
            state_dir=cls.root / "pre.state",
        )

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def setUp(self):
        self.cfg = fork(self.base, self.root, f"pre-{self._testMethodName}")

    def test_the_pre_rename_bundle_is_mapped_onto_one_label(self):
        rename_repo(self.cfg, db_path=self.cfg.db_path, old=OLD, new=NEW, backup=False)
        renamed = snapshot(self.cfg.db_path)
        self.assertEqual(renamed["repos"], [OTHER, NEW])

        result = import_bundle(self.cfg, self.pre)
        final = snapshot(self.cfg.db_path)

        # One label, the same rows: nothing was resurrected or double counted.
        self.assertEqual(final["repos"], [OTHER, NEW])
        self.assertEqual(final["events"], renamed["events"])
        self.assertEqual(final["objects"], renamed["objects"])
        self.assertEqual(final["prs"], renamed["prs"])
        self.assertEqual(final["links"], renamed["links"])
        self.assertEqual(final["dangling_links"], 0)
        self.assertEqual(final["orphan_links"], 0)
        # The merge was a dedupe, and the report says what it remapped.
        self.assertEqual(result["events_new"], 0)
        self.assertGreater(result["remapped_rows"], 0)
        self.assertEqual(result["remapped"][OLD]["to"], NEW)
        self.assertEqual(
            result["remapped"][OLD]["events"]
            + result["remapped"][OLD]["objects"]
            + result["remapped"][OLD]["links"],
            result["remapped_rows"],
        )
        self.assertTrue(result["verified"])

    def test_importing_it_twice_is_idempotent(self):
        rename_repo(self.cfg, db_path=self.cfg.db_path, old=OLD, new=NEW, backup=False)
        once = import_bundle(self.cfg, self.pre)
        after_once = snapshot(self.cfg.db_path)
        twice = import_bundle(self.cfg, self.pre)
        after_twice = snapshot(self.cfg.db_path)
        self.assertEqual(after_twice, after_once)
        self.assertEqual(twice["events_new"], 0)
        self.assertEqual(twice["remapped_rows"], once["remapped_rows"])

    def test_a_chain_of_renames_is_followed(self):
        rename_repo(self.cfg, db_path=self.cfg.db_path, old=OLD, new=NEW, backup=False)
        rename_repo(self.cfg, db_path=self.cfg.db_path, old=NEW, new="ENG/gadget", backup=False)
        result = import_bundle(self.cfg, self.pre)
        final = snapshot(self.cfg.db_path)
        self.assertEqual(result["remapped"][OLD]["to"], "ENG/gadget")
        self.assertIn("ENG/gadget", final["repos"])
        self.assertNotIn(OLD, final["repos"])
        self.assertNotIn(NEW, final["repos"])

    def test_a_dry_run_records_no_mapping(self):
        # Only a committed rename teaches the import to map; a dry run must not
        # change what a later import does.
        rename_repo(
            self.cfg, db_path=self.cfg.db_path, old=OLD, new=NEW,
            backup=False, dry_run=True,
        )
        self.assertEqual(rows(self.cfg.db_path, "SELECT * FROM repo_renames"), [])
        result = import_bundle(self.cfg, self.pre)
        self.assertEqual(result["remapped_rows"], 0)
