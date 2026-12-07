"""Crash-resume must never lose the rows a checkpoint already claimed.

The live failure this module pins: a long run checkpointed 144 kept PRs, was
killed, and the resumed run produced a bundle with **11** PRs -- ``resumed:
false``, ``events_carried: 0``, the 144 in ``prs.json`` (so skipped as seen) and
their events only in ``<out>.parts/``. The checkpoint had committed ``prs.json``
and an advanced watermark while the spool was the only copy of the rows; the
resume path only carried the spool when it happened to be readable, and
otherwise silently reset it and continued from the advanced cursor.

The contract these tests hold:

1. an **incomplete** run is never resumed from its advanced cursor when its spool
   is unreadable: the run's ``prs.json`` entries are dropped, both cursors are
   rewound to the ``started_watermark`` the state recorded, and the span is
   walked again;
2. without that recorded start (a state file from an older build) the run
   **aborts** with a precise message and touches nothing, instead of skipping
   the rows forever;
3. the crash window is closed on the other side too: the run is marked in flight
   *before* a row is staged, so ``complete: true`` can never sit next to orphaned
   parts;
4. the normal resume is unchanged: a readable spool is carried, ``events_carried``
   stays > 0 and the final bundle is the union.

No network: every case runs on :class:`ingest.transport.FixtureTransport`.
"""

from __future__ import annotations

import io
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ingest import bundle as bundle_mod
from ingest.bundle import read_bundle, read_inflight
from ingest.config import Config
from ingest.progress import ProgressReporter
from ingest.scrape import scrape
from ingest.transport import FixtureTransport

T0 = 1_790_000_000_000  # epoch ms
MINUTE = 60_000
HASH = "a" * 40
ADA = {"name": "ada", "displayName": "Ada Lovelace", "type": "NORMAL"}
#: Wide enough that the overlap window never drops an event: these tests are
#: about the spool, not about prd/11's re-emit margin.
NO_CUTOFF = 24 * 365


def _record(pr_id: int) -> dict:
    """One MERGED fixture PR (``updatedDate`` grows with the id)."""
    stamp = T0 + pr_id * MINUTE
    key = f"DEMO-{pr_id}"
    activities = [
        {"id": pr_id * 100 + 1, "createdDate": stamp, "action": "OPENED", "user": ADA},
        {"id": pr_id * 100 + 2, "createdDate": stamp + MINUTE, "action": "MERGED",
         "user": ADA,
         "commit": {"id": f"{pr_id:040d}", "author": ADA, "committer": ADA,
                    "authorTimestamp": stamp, "committerTimestamp": stamp,
                    "message": f"{key} merge the thing"}},
    ]
    return {
        "pull_request": {
            "id": pr_id,
            "version": 1,
            "title": f"{key}: thing {pr_id}",
            "description": "zzcanary description",
            "state": "MERGED",
            "open": False,
            "closed": True,
            "draft": False,
            "createdDate": stamp,
            "updatedDate": stamp + MINUTE,
            "closedDate": stamp + MINUTE,
            "fromRef": {"id": f"refs/heads/feature/{key}", "displayId": f"feature/{key}",
                        "type": "BRANCH", "latestCommit": HASH},
            "toRef": {"id": "refs/heads/main", "displayId": "main", "type": "BRANCH",
                      "latestCommit": HASH},
            "author": {"user": ADA, "role": "AUTHOR", "approved": False},
            "reviewers": [],
            "participants": [],
            "properties": {},
        },
        "activities": activities,
        "commits": [{
            "id": f"{pr_id:040d}", "displayId": f"{pr_id:040d}"[:7], "author": ADA,
            "authorTimestamp": stamp, "committer": ADA, "committerTimestamp": stamp,
            "message": f"{key} add the thing",
        }],
    }


def _bundle(ids: list[int]) -> dict:
    """A repo whose PRs come back ``updatedDate`` descending (``order=NEWEST``)."""
    records = sorted(
        (_record(pr_id) for pr_id in ids),
        key=lambda record: record["pull_request"]["updatedDate"],
        reverse=True,
    )
    return {
        "schema": "megaspeed.fixture/1",
        "projects": [{"key": "DEMO", "repos": [{"slug": "huge", "pull_requests": records}]}],
    }


def checkpoint_ids(out: Path) -> set[int]:
    """PR ids a readable in-flight checkpoint holds (read before resuming)."""
    return {event["pr_id"] for event in read_inflight(out).events}


class Harness:
    """Fixture transport that can die on one PR's commits (``kill -9``)."""

    def __init__(self, bundle: dict, *, crash_on_commits: int | None = None):
        self.inner = FixtureTransport(bundle)
        self.crash_on_commits = crash_on_commits
        self.paths: list[str] = []

    def get(self, path: str, params: dict | None = None) -> dict:
        self.paths.append(path)
        if self.crash_on_commits is not None and path.endswith(
            f"/pull-requests/{self.crash_on_commits}/commits"
        ):
            raise RuntimeError("simulated crash (kill -9) mid-scrape")
        return self.inner.get(path, params)


class _ResumeBase(unittest.TestCase):
    """One source (``fixture``), one repo, one state dir per test."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cfg = Config(
            db_path=self.root / "unused.duckdb",
            identity_path=self.root / "identity.json",
            ticket_regex=r"\b[A-Z]+-\d+\b",
            key_shape=r"^[A-Z][A-Z0-9_]{0,9}-\d{1,6}$",
            repos=[("DEMO", "huge")],
            ticket_projects=("DEMO",),
        )
        self.out = self.root / "export" / "huge.tgz"
        self.state_dir = self.root / "export" / "huge.state"
        self.spool = bundle_mod.spool_dir(self.out)
        self.log = io.StringIO()

    def tearDown(self):
        self.tmp.cleanup()

    # -- running -----------------------------------------------------------
    def run_scrape(self, transport, **kwargs) -> dict:
        self.log = io.StringIO()
        return scrape(
            self.cfg, transport, "fixture",
            out=self.out, state_dir=self.state_dir,
            overlap_hours=NO_CUTOFF,
            progress=ProgressReporter(stream=self.log, interval=0),
            **kwargs,
        )

    def output(self) -> str:
        return self.log.getvalue()

    # -- state inspection --------------------------------------------------
    def state(self) -> dict:
        return json.loads((self.state_dir / "watermark.json").read_text())["sources"]["fixture"]

    def prs(self) -> dict:
        return json.loads((self.state_dir / "prs.json").read_text())["sources"]["fixture"]

    def prs_or_empty(self) -> dict:
        path = self.state_dir / "prs.json"
        return json.loads(path.read_text())["sources"]["fixture"] if path.exists() else {}

    def pr_ids(self) -> set[int]:
        return {event["pr_id"] for event in read_bundle(self.out).events}

    def interrupted(self, *, crash_on: int, ids: list[int], checkpoint_every: int = 2) -> dict:
        """Run until the crash; return the state entry it left behind."""
        with self.assertRaises(RuntimeError):
            self.run_scrape(
                Harness(_bundle(ids), crash_on_commits=crash_on),
                checkpoint_every=checkpoint_every,
            )
        entry = self.state()
        self.assertIs(entry["complete"], False)
        return entry


# --------------------------------------------------------------------------- #
# 1-2. the readable spool: resume carries its rows, nothing is lost
# --------------------------------------------------------------------------- #
class ReadableSpoolResumeTests(_ResumeBase):
    def test_a_normal_resume_carries_checkpointed_events_into_the_final_bundle(self):
        ids = [1, 2, 3, 4, 5, 6]
        # NEWEST-first: 6 and 5 are read, checkpointed, then the crash lands on
        # PR 4's commits (checkpoint_every=2).
        entry = self.interrupted(crash_on=4, ids=ids)
        checkpoint = read_inflight(self.out)
        self.assertTrue({5, 6} <= {event["pr_id"] for event in checkpoint.events})
        self.assertEqual({e["run_id"] for e in self.prs().values()}, {entry["last_run_id"]})

        report = self.run_scrape(Harness(_bundle(ids)), checkpoint_every=2)

        self.assertTrue(report["resumed"])
        self.assertFalse(report["recovered_from_lost_spool"])
        self.assertGreater(report["events_carried"], 0)
        self.assertEqual(report["events_carried"], len(checkpoint.events))
        self.assertEqual(self.pr_ids(), set(ids))
        manifest = read_bundle(self.out).manifest
        self.assertFalse(manifest["run"]["checkpoint"])
        self.assertTrue(manifest["run"]["resumed"])

    def test_an_incomplete_state_with_a_readable_spool_resumes_instead_of_rewinding(self):
        ids = [1, 2, 3, 4, 5, 6]
        entry = self.interrupted(crash_on=4, ids=ids)
        # The readable spool is the *only* marker an ordinary resume needs.
        self.assertTrue((self.spool / "manifest.json").is_file())
        self.assertIn("started_watermark", entry)
        carried = checkpoint_ids(self.out)
        self.assertTrue(carried)

        report = self.run_scrape(Harness(_bundle(ids)), checkpoint_every=2)

        self.assertTrue(report["resumed"])
        self.assertEqual(report["resumed_from"], str(self.out))
        self.assertEqual(report["prs_skipped_resumed"], len(carried))
        self.assertFalse(list(self.out.parent.glob(f"{self.spool.name}.lost-*")))
        self.assertNotIn("recovering from lost spool", self.output())
        state = self.state()
        self.assertIs(state["complete"], True)
        self.assertEqual(state["runs"], 1)  # a checkpoint is not a run


# --------------------------------------------------------------------------- #
# 3. the spool is gone: rewind and reprocess the interrupted span
# --------------------------------------------------------------------------- #
class LostSpoolRecoveryTests(_ResumeBase):
    def completed_base_run(self, ids: list[int]) -> dict:
        """A finished run, so the state has real history to preserve."""
        report = self.run_scrape(Harness(_bundle(ids)))
        self.assertTrue(self.out.is_file())
        self.assertEqual(report["prs_kept"], len(ids))
        return report

    def test_a_lost_spool_rewinds_and_reprocesses_only_the_interrupted_chain(self):
        """The 144-row scenario: the checkpointed rows must reach the bundle."""
        base = self.completed_base_run([1, 2, 3, 4, 5, 6])
        base_run_ids = {entry["run_id"] for entry in self.prs().values()}
        entry = self.interrupted(crash_on=7, ids=list(range(1, 11)))
        interrupted_run = entry["last_run_id"]
        self.assertEqual(base["watermark"], entry["started_watermark"])
        checkpointed = {
            key for key, value in self.prs().items() if value["run_id"] == interrupted_run
        }
        self.assertTrue(checkpointed, "the interrupted run must have checkpointed PRs")
        spool_events = {event["pr_id"] for event in read_inflight(self.out).events}
        self.assertTrue({9, 10} <= spool_events)

        # The machine lost the spool (hibernation, /tmp cleanup, ...).
        shutil.rmtree(self.spool)
        # This is the trap the live run fell into: the state has already been
        # advanced past the rows the spool held, and ``prs.json`` says those
        # PRs were seen. Resuming from there -- the old behaviour when the
        # spool was unreadable -- skips them forever.
        self.assertGreater(entry["watermark_ts"], entry["started_watermark"])
        self.assertTrue({"DEMO/huge#9", "DEMO/huge#10"} <= set(self.prs()))

        report = self.run_scrape(Harness(_bundle(list(range(1, 11)))), checkpoint_every=2)

        self.assertTrue(report["recovered_from_lost_spool"])
        self.assertFalse(report["resumed"])
        self.assertEqual(report["events_carried"], 0)
        self.assertEqual(report["previous_watermark"], base["watermark"])
        self.assertIn(
            f"recovering from lost spool; reprocessing from {base['watermark']}",
            self.output(),
        )
        self.assertIn(
            f"({len(checkpointed)} checkpointed PR entries dropped", self.output()
        )
        # The rows the crash checkpointed are in the final bundle -- the whole
        # point: `resumed:false` must not mean "their events are gone".
        self.assertTrue({8, 9, 10} <= self.pr_ids(), self.pr_ids())
        self.assertTrue(spool_events <= self.pr_ids())
        # Only that chain's coverage was forgotten: the completed run's PRs keep
        # their own run id (they were never in the lost spool).
        prs = self.prs()
        for key in ("DEMO/huge#1", "DEMO/huge#2", "DEMO/huge#5"):
            self.assertIn(prs[key]["run_id"], base_run_ids)
        # ... and every PR the recovery re-read is now recorded by *this* run.
        self.assertEqual(prs["DEMO/huge#10"]["run_id"], report["run_id"])
        state = self.state()
        self.assertIs(state["complete"], True)
        self.assertNotIn("started_watermark", state)

    def test_no_row_of_a_large_interrupted_run_disappears(self):
        """The shape of the live loss, at a size where "only 11 survived" shows.

        A long run checkpoints a large batch, dies, and the spool is gone. Every
        row that batch held has to reach the final bundle: the count is the
        certificate that the 144-PR run cannot come back as 11 PRs.
        """
        ids = list(range(1, 25))
        self.completed_base_run([1, 2, 3, 4, 5, 6, 7, 8])
        self.interrupted(crash_on=11, ids=ids, checkpoint_every=2)
        staged = {event["pr_id"] for event in read_inflight(self.out).events}
        self.assertGreater(len(staged), 10, staged)
        shutil.rmtree(self.spool)

        report = self.run_scrape(Harness(_bundle(ids)), checkpoint_every=2)

        self.assertTrue(report["recovered_from_lost_spool"])
        missing = staged - self.pr_ids()
        self.assertFalse(missing, f"{sorted(missing)} checkpointed but absent")

    def test_an_unreadable_spool_is_kept_aside_not_deleted(self):
        ids = list(range(1, 11))
        self.completed_base_run([1, 2, 3, 4, 5, 6])
        self.interrupted(crash_on=7, ids=ids)
        # Torn in the crash window: the parts are there, the manifest is not.
        (self.spool / "manifest.json").unlink()
        parts = {part.name: part.read_bytes() for part in self.spool.glob("part-*.jsonl")}
        self.assertTrue(parts)

        report = self.run_scrape(Harness(_bundle(ids)), checkpoint_every=2)

        self.assertTrue(report["recovered_from_lost_spool"])
        kept = list(self.out.parent.glob(f"{self.spool.name}.lost-*"))
        self.assertEqual(len(kept), 1, "the unreadable spool must be kept, not deleted")
        restored = {part.name: part.read_bytes() for part in kept[0].glob("part-*.jsonl")}
        self.assertEqual(restored, parts, "no row of the lost spool may be discarded")
        self.assertIn("was kept, not deleted", self.output())
        self.assertTrue({8, 9, 10} <= self.pr_ids())


# --------------------------------------------------------------------------- #
# 4. no recorded start: abort, touch nothing
# --------------------------------------------------------------------------- #
class UnknownChainAbortTests(_ResumeBase):
    def test_a_lost_spool_without_a_started_watermark_aborts_and_changes_nothing(self):
        ids = list(range(1, 11))
        self.run_scrape(Harness(_bundle([1, 2, 3, 4, 5, 6])))
        self.interrupted(crash_on=7, ids=ids)
        # A state file written by an older build: no chain recorded.
        path = self.state_dir / "watermark.json"
        payload = json.loads(path.read_text())
        for key in ("started_watermark", "started_repos", "started_run_ids"):
            payload["sources"]["fixture"].pop(key, None)
        path.write_text(json.dumps(payload))
        (self.spool / "manifest.json").unlink()  # unreadable, but present
        before_state = path.read_bytes()
        before_prs = (self.state_dir / "prs.json").read_bytes()
        before_parts = sorted(part.name for part in self.spool.glob("part-*.jsonl"))

        with self.assertRaises(SystemExit) as ctx:
            self.run_scrape(Harness(_bundle(ids)), checkpoint_every=2)

        message = str(ctx.exception)
        self.assertIn("cannot resume", message)
        self.assertIn("no readable checkpoint", message)
        self.assertIn("started_watermark", message)
        self.assertIn("--full", message)
        self.assertIn(str(self.state_dir), message)
        # Nothing was decided for the operator: no rewind, no dropped coverage,
        # no bundle, and the unreadable spool is still exactly where it was.
        self.assertEqual(path.read_bytes(), before_state)
        self.assertEqual((self.state_dir / "prs.json").read_bytes(), before_prs)
        self.assertEqual(sorted(part.name for part in self.spool.glob("part-*.jsonl")),
                         before_parts)
        self.assertFalse(list(self.out.parent.glob(f"{self.spool.name}.lost-*")))


# --------------------------------------------------------------------------- #
# 5. the other crash window: marked in flight, no row staged yet
# --------------------------------------------------------------------------- #
class InFlightMarkerTests(_ResumeBase):
    def test_a_crash_before_the_first_staged_row_never_skips_a_pr(self):
        ids = [1, 2, 3, 4, 5, 6]
        with mock.patch.object(
            bundle_mod.BundleSpool, "append",
            side_effect=RuntimeError("simulated crash between marker and spool"),
        ):
            with self.assertRaises(RuntimeError):
                self.run_scrape(Harness(_bundle(ids)), checkpoint_every=2)

        entry = self.state()
        # The run is on disk as in flight *before* a row was staged, and no
        # cursor moved: a resume cannot skip work whose rows never landed.
        self.assertIs(entry["complete"], False)
        self.assertIn("started_watermark", entry)
        self.assertIsNone(entry["watermark_ts"])
        self.assertEqual(self.prs_or_empty(), {},
                         "no coverage may be claimed for unstaged rows")
        self.assertFalse(self.spool.exists())

        report = self.run_scrape(Harness(_bundle(ids)), checkpoint_every=2)

        # Nothing was in the spool, so this is a recovery (rewind to the start),
        # never a "resumed" run that skips the PRs it thinks it already has.
        self.assertTrue(report["recovered_from_lost_spool"])
        self.assertFalse(report["resumed"])
        self.assertEqual(report["prs_skipped_resumed"], 0)
        self.assertEqual(report["prs_kept"], len(ids))
        self.assertEqual(self.pr_ids(), set(ids))
        self.assertEqual(len(read_bundle(self.out).events), report["events"])


# --------------------------------------------------------------------------- #
# 6. started_watermark: written at a checkpoint, cleared by a completed run
# --------------------------------------------------------------------------- #
class ChainMarkerTests(_ResumeBase):
    def test_the_chain_start_is_written_on_a_checkpoint_and_cleared_on_completion(self):
        base = self.run_scrape(Harness(_bundle([1, 2, 3, 4, 5, 6])))
        self.assertNotIn("started_watermark", self.state())

        entry = self.interrupted(crash_on=7, ids=list(range(1, 11)))
        self.assertEqual(entry["started_watermark"], base["watermark"])
        self.assertEqual(entry["started_run_ids"], [entry["last_run_id"]])
        # The per-repo cursor at the chain's start is what a rewind restores.
        self.assertIn("DEMO/huge", entry["started_repos"])

        # A resume joins the chain instead of starting a new one: interrupt it
        # again, one checkpoint further on, and the original start survives.
        with self.assertRaises(RuntimeError):
            self.run_scrape(
                Harness(_bundle(list(range(1, 11))), crash_on_commits=7),
                checkpoint_every=1,
            )
        state = self.state()
        self.assertEqual(state["started_watermark"], base["watermark"])
        self.assertEqual(state["started_run_ids"][0], entry["last_run_id"])
        self.assertEqual(len(state["started_run_ids"]), 2)
        self.assertNotEqual(state["last_run_id"], entry["last_run_id"])

        # ... and the run that finally completes drops it: a finished bundle
        # has no in-flight rows left to find or rewind to.
        done = self.run_scrape(Harness(_bundle(list(range(1, 11)))), checkpoint_every=2)
        self.assertTrue(done["resumed"])
        # A bundle is a delta: the rows of the chain this run finished are in it
        # (PRs 1-5 were settled by the completed run before the chain started).
        self.assertTrue({6, 7, 8, 9, 10} <= self.pr_ids(), self.pr_ids())
        self.assertEqual(len(self.prs()), 10)
        state = self.state()
        for key in ("started_watermark", "started_repos", "started_run_ids"):
            self.assertNotIn(key, state)


if __name__ == "__main__":
    unittest.main()
