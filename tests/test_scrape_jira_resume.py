"""Jira crash-resume must never lose the rows a checkpoint already claimed.

The Bitbucket sibling (:mod:`tests.test_scrape_resume`) pins the shape of the
live 144-PR loss: a checkpoint recorded the coverage (``prs.json``), the rows
existed only in ``<out>.parts/``, and a resume that could not read the spool
carried on from the advanced cursor -- skipping them forever. The Jira walk has
the identical hazard with a different file: a checkpoint writes
``jira_issues.json`` (``run_id`` = the interrupted run) while the issues' events
live only in the spool, so a resume that cannot read the spool must **not**
treat those issues as already read.

The Jira twist, which these tests pin explicitly: the global cursor is *not*
advanced by a checkpoint, so the loss does not come from a moved watermark. It
comes from the per-issue claim. Once the spool is gone, an ``jira_issues.json``
entry is a permanent lie -- "this issue is covered" -- that suppresses the issue
in every later run whose JQL window reaches it (``_unchanged`` ->
``"resumed"``/``"watermark"``). So the recovery has to *remove the claim* for
exactly the interrupted chain, not merely re-read what it happens to ask for.

The contract these tests hold:

1. an **incomplete** run is never continued from "those issues were already
   read" when its spool is unreadable: the chain's ``jira_issues.json`` entries
   are dropped, the cursor is rewound to the recorded ``started_watermark``, the
   unreadable spool is quarantined (never deleted) and the span is walked again;
2. without a recorded chain (a state file from an older build) the run
   **aborts** with a precise message and touches nothing;
3. the crash window is closed on the other side too: the marker
   (``complete: false`` + the chain) is durable *before* a row is staged, so
   ``complete: true`` can never sit next to orphaned parts;
4. the normal resume is unchanged: a readable spool is carried,
   ``events_carried`` stays > 0 and the final bundle is the union.

No network: every case runs on :class:`ingest.transport.FixtureJiraTransport`.
"""

from __future__ import annotations

import io
import json
import re
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ingest import bundle as bundle_mod
from ingest import jira_fixtures
from ingest.bundle import read_bundle, read_inflight
from ingest.config import Config
from ingest.progress import ProgressReporter
from ingest.scrape_jira import scrape
from ingest.transport import FixtureJiraTransport

SOURCE = "jira-fixture"
#: Wide enough that the overlap window never excludes an issue: these tests are
#: about the spool, not about prd/11's re-emit margin.
NO_CUTOFF = 24 * 365
ISSUE_PATH = re.compile(r"^/rest/api/2/issue/([A-Z][A-Z0-9_]{0,9}-\d+)$")


def _ordered_keys(bundle: dict) -> list[str]:
    """The issue keys in the order the fixture search returns them (ASC)."""
    return [
        str(issue["key"])
        for issue in sorted(
            bundle.get("issues", []),
            key=lambda issue: (
                str((issue.get("fields") or {}).get("updated") or ""),
                str(issue["key"]),
            ),
        )
    ]


def _issue_keys(events: list[dict]) -> set[str]:
    """The ticket keys a bundle's events belong to (``PROJ-101:created`` -> key)."""
    return {str(event["event_key"]).split(":", 1)[0] for event in events}


class Harness:
    """Forwards to the fixture transport and can die on one issue fetch.

    The kill has to be process-level: :class:`ingest.jira.JiraClient` wraps a
    transport error into ``JiraError``, which the per-issue block *handles*
    (FR-2). ``KeyboardInterrupt`` is neither an ``Exception`` nor wrapped, so it
    lands exactly where ``kill -9`` / a hibernation would.
    """

    def __init__(self, bundle: dict, *, crash_issue: str | None = None):
        self.inner = FixtureJiraTransport(bundle)
        self.crash_issue = crash_issue
        self.paths: list[str] = []

    def get(self, path: str, params: dict | None = None) -> dict:
        self.paths.append(path)
        match = ISSUE_PATH.match(path)
        if match and self.crash_issue and match.group(1) == self.crash_issue:
            raise KeyboardInterrupt(f"simulated kill -9 while fetching {match.group(1)}")
        return self.inner.get(path, params)

    def fetched(self) -> set[str]:
        """The issue keys this run paid a per-issue request for."""
        return {
            match.group(1) for path in self.paths if (match := ISSUE_PATH.match(path))
        }


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.fixture = jira_fixtures.generate()
        self.cfg = self.config("PROJ")
        self.out = self.root / "export" / "jira.tgz"
        self.state_dir = self.root / "export" / "jira.state"
        self.spool = bundle_mod.spool_dir(self.out)
        self.log = io.StringIO()

    def config(self, project: str) -> Config:
        return Config(
            db_path=self.root / "unused.duckdb",
            identity_path=self.root / "identity.json",
            ticket_regex=r"\b[A-Z]+-\d+\b",
            key_shape=r"^[A-Z][A-Z0-9_]{0,9}-\d{1,6}$",
            repos=[],
            jira_projects=(project,),
            ticket_projects=(project,),
        )

    def tearDown(self):
        self.tmp.cleanup()

    # -- running -----------------------------------------------------------
    def run_scrape(self, transport=None, *, cfg: Config | None = None, **kwargs) -> dict:
        self.log = io.StringIO()
        return scrape(
            cfg or self.cfg,
            transport or FixtureJiraTransport(self.fixture),
            SOURCE,
            out=kwargs.pop("out", self.out),
            state_dir=kwargs.pop("state_dir", self.state_dir),
            progress=ProgressReporter(stream=self.log, interval=0),
            **kwargs,
        )

    def output(self) -> str:
        return self.log.getvalue()

    # -- state inspection --------------------------------------------------
    def state(self) -> dict:
        return json.loads(
            (self.state_dir / "watermark.json").read_text()
        )["sources"][SOURCE]

    def issue_entries(self) -> dict:
        path = self.state_dir / "jira_issues.json"
        if not path.exists():
            return {}
        return json.loads(path.read_text())["sources"][SOURCE]

    def bundle_issue_keys(self) -> set[str]:
        return _issue_keys(read_bundle(self.out).events)

    def interrupted(self, *, position: int, bundle: dict | None = None,
                    checkpoint_every: int = 2, **kwargs) -> dict:
        """Run until the kill on the ``position + 1``-th fetched issue."""
        bundle = bundle or self.fixture
        key = _ordered_keys(bundle)[position]
        with self.assertRaises(KeyboardInterrupt):
            self.run_scrape(
                Harness(bundle, crash_issue=key),
                checkpoint_every=checkpoint_every, **kwargs,
            )
        entry = self.state()
        self.assertIs(entry["complete"], False)
        return entry


# --------------------------------------------------------------------------- #
# 1-2. the readable spool: resume carries its rows, nothing is lost
# --------------------------------------------------------------------------- #
class ReadableSpoolResumeTests(_Base):
    def test_a_normal_resume_carries_checkpointed_events_into_the_final_bundle(self):
        # The fixture's 5th issue in ``updated ASC`` order: two checkpoints have
        # fired by then (checkpoint_every=2), so four issues are on disk.
        entry = self.interrupted(position=4)
        checkpoint = read_inflight(self.out)
        staged = _issue_keys(checkpoint.events)
        self.assertEqual(len(staged), 4)
        self.assertEqual({e["run_id"] for e in self.issue_entries().values()},
                         {entry["last_run_id"]})

        report = self.run_scrape(checkpoint_every=2)

        self.assertTrue(report["resumed"])
        self.assertFalse(report["recovered_from_lost_spool"])
        self.assertGreater(report["events_carried"], 0)
        self.assertEqual(report["events_carried"], len(checkpoint.events))
        self.assertEqual(self.bundle_issue_keys(),
                         {issue["key"] for issue in self.fixture["issues"]})
        manifest = read_bundle(self.out).manifest
        self.assertFalse(manifest["run"]["checkpoint"])
        self.assertTrue(manifest["run"]["resumed"])

    def test_a_chain_of_two_crashes_still_resumes_the_whole_span(self):
        """A -> B dies -> C: the chain, not just the last run, is the record.

        Every other resume test crashes once, so the state has a single run id
        and "the spool belongs to the interrupted run" is trivially true. Here
        the second run checkpoints its own rows and dies too, so the resume has
        to recognise a spool written by a run that is neither the last one it
        knows about nor the one that started the chain.
        """
        first = self.interrupted(position=4)
        started = first["last_run_id"]
        staged_first = _issue_keys(read_inflight(self.out).events)
        self.assertEqual(len(staged_first), 4)

        # B resumes A's work, checkpoints four more issues, then dies.
        second = self.interrupted(position=8)
        self.assertNotEqual(second["last_run_id"], started)
        self.assertEqual(second["started_run_ids"], [started, second["last_run_id"]])
        staged_second = _issue_keys(read_inflight(self.out).events)
        self.assertGreater(len(staged_second), len(staged_first))

        checkpoint = read_inflight(self.out)

        report = self.run_scrape(checkpoint_every=2)

        self.assertTrue(report["resumed"])
        self.assertFalse(report["recovered_from_lost_spool"])
        # both interrupted runs' rows ride along, not just the last one's
        self.assertEqual(report["events_carried"], len(checkpoint.events))
        self.assertGreater(len(_issue_keys(checkpoint.events)), len(staged_first))
        self.assertEqual(self.bundle_issue_keys(),
                         {issue["key"] for issue in self.fixture["issues"]})
        state = self.state()
        self.assertIs(state["complete"], True)

    def test_an_incomplete_state_with_a_readable_spool_resumes_instead_of_rewinding(self):
        entry = self.interrupted(position=4)
        # The readable spool is the *only* marker an ordinary resume needs.
        self.assertTrue((self.spool / "manifest.json").is_file())
        self.assertIn("started_watermark", entry)
        staged = _issue_keys(read_inflight(self.out).events)

        report = self.run_scrape(checkpoint_every=2)

        self.assertTrue(report["resumed"])
        self.assertEqual(report["resumed_from"], str(self.out))
        self.assertEqual(report["issues_skipped_resumed"], len(staged))
        self.assertFalse(list(self.out.parent.glob(f"{self.spool.name}.lost-*")))
        self.assertNotIn("recovering from lost spool", self.output())
        state = self.state()
        self.assertIs(state["complete"], True)
        self.assertEqual(state["runs"], 1)  # a checkpoint is not a run


# --------------------------------------------------------------------------- #
# 3. the spool is gone: rewind and reprocess the interrupted span
# --------------------------------------------------------------------------- #
class LostSpoolRecoveryTests(_Base):
    def completed_base_run(self, **kwargs) -> dict:
        """A finished run, so the state has real history to preserve."""
        report = self.run_scrape(**kwargs)
        self.assertTrue(self.out.is_file())
        self.assertEqual(report["issues_kept"], len(self.fixture["issues"]))
        return report

    def test_no_row_of_a_large_interrupted_run_disappears(self):
        """The shape of the live loss, on the 101-issue corpus.

        A long run checkpoints a large batch, dies, and the spool is gone. Every
        issue that batch staged has to reach the final bundle: the set is the
        certificate that the Jira equivalent of the 144-PR run cannot come back
        as a partial bundle.
        """
        bundle = jira_fixtures.generate_del()
        self.fixture = bundle
        cfg = self.config("DEL")
        self.interrupted(position=19, bundle=bundle, cfg=cfg, checkpoint_every=5)
        staged = _issue_keys(read_inflight(self.out).events)
        self.assertGreater(len(staged), 10, staged)
        shutil.rmtree(self.spool)

        report = self.run_scrape(cfg=cfg, checkpoint_every=5)

        self.assertTrue(report["recovered_from_lost_spool"])
        self.assertFalse(report["resumed"])
        self.assertEqual(report["events_carried"], 0)
        missing = staged - self.bundle_issue_keys()
        self.assertFalse(missing, f"{sorted(missing)} staged but absent")

    def test_the_recovery_drops_the_claim_so_a_later_run_re_emits_the_rows(self):
        """The deep Jira failure: a stale claim suppresses the issue forever.

        The interrupted run reads a wide window; the recovery run is asked for
        the *narrow* default window, so its own JQL never reaches those issues.
        Dropping the chain's entries is what stops ``jira_issues.json`` from
        claiming coverage of rows that no longer exist -- a later run whose
        window does reach them then emits them again. Without the drop the claim
        survives and those events are lost for good.
        """
        base = self.completed_base_run()
        entry = self.interrupted(position=4, overlap_hours=NO_CUTOFF)
        interrupted_run = entry["last_run_id"]
        # The interrupted run owns the four issues it checkpointed.
        claimed = {
            key for key, value in self.issue_entries().items()
            if value["run_id"] == interrupted_run
        }
        self.assertEqual(len(claimed), 4)
        staged = _issue_keys(read_inflight(self.out).events)
        self.assertEqual(staged, claimed)
        shutil.rmtree(self.spool)

        # The recovery run asks for the default 72 h window: a narrower JQL, so
        # it does not itself touch the four issues -- it only must not keep
        # their claim alive.
        recovery = self.run_scrape()

        self.assertTrue(recovery["recovered_from_lost_spool"])
        self.assertIn(
            f"recovering from lost spool; reprocessing from {base['watermark']}",
            self.output(),
        )
        self.assertIn(f"({len(claimed)} checkpointed issue entries dropped",
                      self.output())
        self.assertFalse(
            claimed & {key for key, value in self.issue_entries().items()
                       if value["run_id"] == interrupted_run},
            "the interrupted chain must keep no coverage claim",
        )
        # A later run whose window *does* reach them emits their rows. This is
        # the assertion that fails on the old code: the claim it leaves behind
        # suppresses every one of these events forever.
        later = self.run_scrape(overlap_hours=NO_CUTOFF)

        self.assertFalse(later["resumed"])
        re_emitted = _issue_keys(read_bundle(self.out).events) & staged
        self.assertEqual(re_emitted, staged,
                         f"never re-emitted: {sorted(staged - re_emitted)}")

    def test_a_spool_that_does_not_add_up_rewinds_and_reproduces_the_clean_bundle(self):
        """The P0: a truncated-but-parseable spool was trusted, and rows vanished.

        A checkpoint writes its rows before its manifest, so the spool may hold
        more than the manifest counted -- never fewer. Emptying one part file at
        a line boundary keeps every row JSON-valid while leaving the spool short
        of what its own manifest claims; the resume used to adopt it, skip the
        issues that checkpoint had already recorded in ``jira_issues.json`` and
        emit none of their events: exit 0, ``complete: true``, 135 events gone.
        """
        clean_out = self.root / "export" / "clean.tgz"
        clean_state = self.root / "export" / "clean.state"
        self.run_scrape(out=clean_out, state_dir=clean_state, overlap_hours=NO_CUTOFF)
        clean = {event["event_key"] for event in read_bundle(clean_out).events}
        self.assertGreater(len(clean), 40)

        entry = self.interrupted(position=4)
        staged = _issue_keys(read_inflight(self.out).events)
        self.assertEqual(len(staged), 4)

        part = next(self.spool.glob("part-*.events.jsonl"))
        rows = part.read_text().splitlines()
        self.assertGreater(len(rows), 4)
        part.write_text("\n".join(rows[: len(rows) // 2]) + "\n")   # valid, short

        report = self.run_scrape(checkpoint_every=2, overlap_hours=NO_CUTOFF)

        self.assertTrue(report["recovered_from_lost_spool"])
        self.assertFalse(report["resumed"])
        self.assertEqual(report["events_carried"], 0)
        self.assertEqual(report["issues_skipped_resumed"], 0)
        self.assertIn("the checkpoint lost rows", self.output())
        self.assertIn(f"({len(staged)} checkpointed issue entries dropped", self.output())
        # the point of the recovery: the bundle a crash produced is the bundle a
        # clean run produces, byte-for-byte in what it says happened.
        self.assertEqual({event["event_key"] for event in read_bundle(self.out).events},
                         clean)
        self.assertIs(self.state()["complete"], True)

    def test_an_unreadable_spool_is_kept_aside_not_deleted(self):
        self.interrupted(position=4)
        # Torn in the crash window: the parts are there, the manifest is not.
        (self.spool / "manifest.json").unlink()
        parts = {part.name: part.read_bytes() for part in self.spool.glob("part-*.jsonl")}
        self.assertTrue(parts)

        report = self.run_scrape(checkpoint_every=2)

        self.assertTrue(report["recovered_from_lost_spool"])
        kept = list(self.out.parent.glob(f"{self.spool.name}.lost-*"))
        self.assertEqual(len(kept), 1, "the unreadable spool must be kept, not deleted")
        restored = {part.name: part.read_bytes() for part in kept[0].glob("part-*.jsonl")}
        self.assertEqual(restored, parts, "no row of the lost spool may be discarded")
        self.assertIn("was kept, not deleted", self.output())
        self.assertEqual(self.bundle_issue_keys(),
                         {issue["key"] for issue in self.fixture["issues"]})


# --------------------------------------------------------------------------- #
# 4. no recorded start: abort, touch nothing
# --------------------------------------------------------------------------- #
class UnknownChainAbortTests(_Base):
    def test_a_lost_spool_without_a_started_watermark_aborts_and_changes_nothing(self):
        self.interrupted(position=4)
        # A state file written by an older build: no chain recorded.
        path = self.state_dir / "watermark.json"
        payload = json.loads(path.read_text())
        for key in ("started_watermark", "started_repos", "started_run_ids"):
            payload["sources"][SOURCE].pop(key, None)
        path.write_text(json.dumps(payload))
        (self.spool / "manifest.json").unlink()  # unreadable, but present
        before_state = path.read_bytes()
        before_issues = (self.state_dir / "jira_issues.json").read_bytes()
        before_parts = sorted(part.name for part in self.spool.glob("part-*.jsonl"))

        with self.assertRaises(SystemExit) as ctx:
            self.run_scrape(checkpoint_every=2)

        message = str(ctx.exception)
        self.assertIn("cannot resume", message)
        self.assertIn("no readable checkpoint", message)
        self.assertIn("started_watermark", message)
        self.assertIn("--full", message)
        self.assertIn(str(self.state_dir), message)
        self.assertIn("jira_issues.json", message)
        # Nothing was decided for the operator: no rewind, no dropped coverage,
        # no bundle, and the unreadable spool is still exactly where it was.
        self.assertEqual(path.read_bytes(), before_state)
        self.assertEqual((self.state_dir / "jira_issues.json").read_bytes(), before_issues)
        self.assertEqual(sorted(part.name for part in self.spool.glob("part-*.jsonl")),
                         before_parts)
        self.assertFalse(list(self.out.parent.glob(f"{self.spool.name}.lost-*")))


# --------------------------------------------------------------------------- #
# 5. the other crash window: marked in flight, no row staged yet
# --------------------------------------------------------------------------- #
class InFlightMarkerTests(_Base):
    def test_a_crash_before_the_first_staged_row_never_skips_an_issue(self):
        total = len(self.fixture["issues"])
        with mock.patch.object(
            bundle_mod.BundleSpool, "append",
            side_effect=KeyboardInterrupt("simulated crash between marker and spool"),
        ):
            with self.assertRaises(KeyboardInterrupt):
                self.run_scrape(checkpoint_every=2)

        entry = self.state()
        # The run is on disk as in flight *before* a row was staged, and no
        # cursor moved: a resume cannot skip work whose rows never landed.
        self.assertIs(entry["complete"], False)
        self.assertIn("started_watermark", entry)
        self.assertIsNone(entry["watermark_ts"])
        self.assertEqual(self.issue_entries(), {},
                         "no coverage may be claimed for unstaged rows")
        self.assertFalse(self.spool.exists())

        report = self.run_scrape(checkpoint_every=2)

        # Nothing was in the spool, so this is a recovery (rewind to the start),
        # never a "resumed" run that skips the issues it thinks it already has.
        self.assertTrue(report["recovered_from_lost_spool"])
        self.assertFalse(report["resumed"])
        self.assertEqual(report["issues_skipped_resumed"], 0)
        self.assertEqual(report["issues_kept"], total)
        self.assertEqual(self.bundle_issue_keys(),
                         {issue["key"] for issue in self.fixture["issues"]})


# --------------------------------------------------------------------------- #
# 6. started_watermark: written at a checkpoint, cleared by a completed run
# --------------------------------------------------------------------------- #
class ChainMarkerTests(_Base):
    def test_the_chain_start_is_written_on_a_checkpoint_and_cleared_on_completion(self):
        base = self.run_scrape()
        self.assertNotIn("started_watermark", self.state())

        entry = self.interrupted(position=4, overlap_hours=NO_CUTOFF)
        self.assertEqual(entry["started_watermark"], base["watermark"])
        self.assertEqual(entry["started_run_ids"], [entry["last_run_id"]])
        # The Jira cursor is global and a checkpoint never moves it: there is no
        # per-project cursor in the chain, and the start is the base watermark.
        self.assertEqual(entry["started_repos"], {})
        self.assertEqual(entry["watermark_ts"], base["watermark"])

        # A resume joins the chain instead of starting a new one: interrupt it
        # again one issue further on, and the original start survives.
        ordered = _ordered_keys(self.fixture)
        with self.assertRaises(KeyboardInterrupt):
            self.run_scrape(
                Harness(self.fixture, crash_issue=ordered[6]),
                checkpoint_every=1, overlap_hours=NO_CUTOFF,
            )
        state = self.state()
        self.assertEqual(state["started_watermark"], base["watermark"])
        self.assertEqual(state["started_run_ids"][0], entry["last_run_id"])
        self.assertEqual(len(state["started_run_ids"]), 2)
        self.assertNotEqual(state["last_run_id"], entry["last_run_id"])

        # ... and the run that finally completes drops it: a finished bundle has
        # no in-flight rows left to find or rewind to.
        done = self.run_scrape(overlap_hours=NO_CUTOFF)
        self.assertTrue(done["resumed"])
        self.assertEqual(len(self.issue_entries()), len(self.fixture["issues"]))
        state = self.state()
        for key in ("started_watermark", "started_repos", "started_run_ids"):
            self.assertNotIn(key, state)


if __name__ == "__main__":
    unittest.main()
