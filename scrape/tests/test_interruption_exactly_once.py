"""Exactly-once across a kill: every PR and every event, once (§8.10, prd/33).

The interruption model has three layers, and the claim is the conjunction:

* the checkpoint order (marker -> identity -> rows -> prs.json -> cursor) means a
  kill can leave *less* than a checkpoint but never an advanced cursor without
  its rows;
* the resume carries the staged rows forward, and the merge is by key, so a PR
  the interrupted run already claimed is not emitted twice;
* a checkpoint whose rows cannot be read at all is quarantined and the span is
  walked again from the chain's start -- slower, never lossy.

Round 2 tested this with an exception from the transport, which is a *clean*
stop: every finally runs and the state is one the process chose to leave. These
tests kill the process with os._exit (kill_runner.py), so the stop lands inside
a write: half a spool part, the events part without its objects part, the tgz
half-written. Each scenario is then resumed and compared **row for row** with an
uninterrupted run of the same fixture -- same event keys, same timestamps, same
activities, same objects -- and with no duplicate key.

    python3 -m unittest discover -s scrape/tests -v
"""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from ingest import bundle as bundle_mod
from ingest.bundle import read_bundle
from ingest.progress import ProgressReporter
from ingest.scrape import scrape

import kill_runner as K

COUNT = 8
PAGE = 4
CHECKPOINT = 2
PRS = COUNT  # every PR this fixture carries


def _rows(bundle) -> dict:
    """The rows as identity, not as counts: a swap cannot hide here."""
    return {event["event_key"]: (event["ts"], event["activity"], event["pr_id"],
                                 tuple(event.get("objects") or ()))
            for event in bundle.events}


def _objects(bundle) -> set:
    return {obj["object_id"] for obj in bundle.objects}


class KillCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def reference(self):
        """One uninterrupted run of the fixture, at the same checkpoint rate."""
        home = self.root / "reference"
        home.mkdir()
        scrape(
            K.make_config(home, page_limit=PAGE), K.Counting(K.build_bundle(COUNT)),
            "fixture", out=home / "out.tgz", state_dir=home / "state",
            overlap_hours=K.NO_CUTOFF, checkpoint_every=CHECKPOINT,
            progress=ProgressReporter(stream=io.StringIO(), interval=0),
        )
        return read_bundle(home / "out.tgz")

    def kill(self, step: str, nth: int) -> Path:
        home = self.root / step
        home.mkdir()
        result = subprocess.run(
            [sys.executable, str(Path(K.__file__)), step, str(nth),
             str(home / "out.tgz"), str(home / "state"), str(COUNT), str(PAGE),
             str(CHECKPOINT)],
            capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(result.returncode, 137,
                         f"{step} did not die at its boundary: {result.stderr}")
        return home

    def resume(self, home: Path) -> dict:
        return scrape(
            K.make_config(home, page_limit=PAGE), K.Counting(K.build_bundle(COUNT)),
            "fixture", out=home / "out.tgz", state_dir=home / "state",
            overlap_hours=K.NO_CUTOFF, checkpoint_every=CHECKPOINT,
            progress=ProgressReporter(stream=io.StringIO(), interval=0),
        )

    def assert_exactly_once(self, home: Path, reference) -> dict:
        report = self.resume(home)
        final = read_bundle(home / "out.tgz")
        rows = _rows(final)
        self.assertEqual(len(final.events), len(rows), "a row was staged twice")
        self.assertEqual(rows, _rows(reference), f"{rows.keys() ^ _rows(reference).keys()}")
        self.assertEqual(_objects(final), _objects(reference))
        return report


class KillPointTests(KillCase):
    """One test per write boundary a kill can land in."""

    def test_a_kill_between_the_spool_and_the_cursor(self):
        """Rows staged, prs.json not yet: the PRs are read again and merged by key."""
        home = self.kill("after-spool", 1)
        self.assertFalse((home / "state" / "prs.json").exists())
        report = self.assert_exactly_once(home, self.reference())
        self.assertTrue(report["resumed"])
        self.assertFalse(report["recovered_from_lost_spool"])

    def test_a_kill_between_prs_json_and_the_advanced_cursor(self):
        home = self.kill("after-prs", 1)
        cursor = json.loads((home / "state" / "prs.json").read_text())
        self.assertEqual(len(cursor["sources"]["fixture"]), 2)
        report = self.assert_exactly_once(home, self.reference())
        self.assertTrue(report["resumed"])
        self.assertEqual(report["prs_skipped_resumed"], 2)

    def test_a_kill_after_both_state_files_advanced(self):
        """complete: false with an advanced cursor -- the state the resume exists for."""
        home = self.kill("after-cursor", 2)
        state = json.loads((home / "state" / "watermark.json").read_text())
        self.assertIs(state["sources"]["fixture"]["complete"], False)
        self.assertIsNotNone(state["sources"]["fixture"]["watermark_ts"])
        report = self.assert_exactly_once(home, self.reference())
        self.assertTrue(report["resumed"])

    def test_a_kill_between_the_events_part_and_the_objects_part(self):
        """A readable spool whose last checkpoint has no objects file.

        The rows still parse and the manifest is one checkpoint behind, so the
        spool is *adopted* -- the missing objects come back from the re-read,
        because prs.json was never written for those PRs.
        """
        home = self.kill("between-parts", 2)
        spool = bundle_mod.spool_dir(home / "out.tgz")
        self.assertTrue((spool / "part-00002.events.jsonl").exists())
        self.assertFalse((spool / "part-00002.objects.jsonl").exists())
        report = self.assert_exactly_once(home, self.reference())
        self.assertTrue(report["resumed"])
        self.assertFalse(report["recovered_from_lost_spool"])

    def test_a_kill_inside_a_spool_part(self):
        """A torn part cannot be read: quarantine it, rewind, walk the span again.

        The third part write is checkpoint 2's events file (checkpoint 1 wrote
        events and objects), so the tear lands *after* one good checkpoint: the
        rows of part 1 are real and the cursor already claims them.
        """
        home = self.kill("torn-part", 3)
        spool = bundle_mod.spool_dir(home / "out.tgz")
        torn = spool / "part-00002.events.jsonl"
        whole = spool / "part-00001.events.jsonl"
        self.assertTrue(torn.exists())
        self.assertTrue(whole.exists())
        self.assertLess(torn.stat().st_size, whole.stat().st_size * 2)
        self.assertFalse(torn.read_bytes().endswith(b"\n"), "the part is torn, not whole")
        with self.assertRaises(bundle_mod.BundleError):
            bundle_mod.read_spool(spool)
        report = self.assert_exactly_once(home, self.reference())
        self.assertTrue(report["recovered_from_lost_spool"])
        # The evidence is kept, never deleted; nothing of it is imported.
        kept = sorted(p.name for p in spool.parent.iterdir() if ".parts.lost-" in p.name)
        self.assertEqual(len(kept), 1, kept)
        self.assertFalse(spool.exists())

    def test_a_kill_inside_the_final_tgz(self):
        """The tgz goes through a temp: a kill leaves a stray, never a torn one.

        _write_bundle_atomic builds the file beside the target and renames it, so
        the crash window cannot produce a truncated out.tgz; what it does leave is
        the temp file, and the spool is still the readable checkpoint.
        """
        home = self.kill("torn-tgz", 1)
        self.assertFalse((home / "out.tgz").exists())
        stray = sorted(p.name for p in home.iterdir() if p.name.endswith(".part"))
        self.assertEqual(len(stray), 1, stray)
        self.assertTrue(bundle_mod.inflight_path(home / "out.tgz").is_dir())
        report = self.assert_exactly_once(home, self.reference())
        self.assertTrue(report["resumed"])
        # ... and the finished run leaves the export directory clean: the stray
        # was swept, so what an operator ships is the tgz and nothing else.
        self.assertEqual([p.name for p in home.iterdir() if p.name.endswith(".part")], [])

    def test_a_kill_inside_the_identity_write_never_leaves_a_torn_map(self):
        """The map is either the previous one or absent -- never a prefix.

        That is what makes refusing a torn map safe to do at all: a kill from
        *this* build cannot produce one, so the refusal only ever fires on real
        corruption (a full disk, a hand edit, another tool), and it fires before
        a bundle can be written with a re-allocated set of pseudonyms.
        """
        from ingest.pseudonym import IdentityTable

        home = self.kill("mid-identity", 1)
        identity = home / "state" / "identity.json"
        if identity.exists():
            # Parses, and is the shape the runner's half-write could not produce.
            self.assertTrue(IdentityTable(identity).entries)
            self.assertTrue(identity.read_text().rstrip().endswith("}"))
        report = self.assert_exactly_once(home, self.reference())
        self.assertEqual(report["events"], 4 * COUNT)

    def test_a_kill_between_two_prs_of_the_walk(self):
        home = self.kill("mid-pr", 3)
        report = self.assert_exactly_once(home, self.reference())
        self.assertTrue(report["resumed"])

    def test_a_kill_between_two_pages_of_a_repo(self):
        """The page walk is not a boundary: only the checkpoint is."""
        home = self.root / "mid-page"
        home.mkdir()
        result = subprocess.run(
            [sys.executable, str(Path(K.__file__)), "mid-page", "2",
             str(home / "out.tgz"), str(home / "state"), str(COUNT), str(2),
             str(CHECKPOINT)],
            capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(result.returncode, 137, result.stderr)
        report = self.assert_exactly_once(home, self.reference())
        self.assertTrue(report["resumed"])


class ExactlyOnceThroughTheStoreTests(KillCase):
    """The artifact is not the claim; the imported store is."""

    def test_the_store_holds_each_pr_event_once_after_a_torn_part_resume(self):
        from ingest.config import Config
        from ingest.importer import import_bundle
        from ingest.store import connect

        home = self.kill("torn-part", 2)
        self.assert_exactly_once(home, self.reference())
        cfg = Config(
            db_path=home / "store.duckdb", identity_path=home / "ident.json",
            ticket_regex=r"\b[A-Z]+-\d+\b", key_shape=r"^[A-Z][A-Z0-9_]{0,9}-\d{1,6}$",
            repos=[], ticket_projects=("DEL",),
        )
        report = import_bundle(cfg, home / "out.tgz")
        self.assertTrue(report["verified"])
        con = connect(cfg.db_path)
        try:
            per_pr = con.execute(
                "SELECT pr_id, count(*) FROM events GROUP BY 1 ORDER BY 1"
            ).fetchall()
            keys = con.execute(
                "SELECT event_key, count(*) FROM events GROUP BY 1 HAVING count(*) > 1"
            ).fetchall()
        finally:
            con.close()
        self.assertEqual([int(row[0]) for row in per_pr], list(range(1, COUNT + 1)))
        self.assertEqual([int(row[1]) for row in per_pr], [4] * COUNT)
        self.assertEqual(keys, [])


if __name__ == "__main__":
    unittest.main()
