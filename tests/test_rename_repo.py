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

    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import contextlib
import io
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ingest.__main__ import main as ingest_main
from ingest.rename_repo import COLLISION_SHOWN, RenameError, rename_repo
from ingest.store import HEAD_COMMIT_RE, connect
from tests.ops_support import (
    NEW,
    OLD,
    OTHER,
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

    def test_force_keeps_the_colliding_rows_under_the_old_label(self):
        before = snapshot(self.cfg.db_path)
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
