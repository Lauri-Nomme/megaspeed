"""prd/104 §8.8: a metric that changes meaning with the forge says so.

`review_rounds` and `approval loss` are measured differently on a forge that
resets an approval on every push than on one that only does so when branch
protection is configured to dismiss stale approvals. The store must therefore
declare the mixture rather than report a confident number across it.

The plumbing under test is one cheap fact: `BallCourt.sources`, the distinct
`ingest_runs.source` values.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from analysis import ballcourt
from ingest import fixtures
from ingest.bundle import read_bundle
from ingest.config import Config
from ingest.importer import import_bundle
from ingest.scrape import scrape
from ingest.store import connect, write_run
from ingest.transport import FixtureTransport
from server import digest as digest_view
from server import query_layer  # noqa: F401  (ensures the import graph loads)


def _store(root: Path, *, github_run: bool) -> Path:
    cfg = Config(
        db_path=root / "store.duckdb",
        identity_path=root / "identity.json",
        ticket_regex=r"\b[A-Z]+-\d+\b",
        key_shape=r"^[A-Z][A-Z0-9_]{0,9}-\d{1,6}$",
        repos=[("ENG", "platform"), ("ENG", "mobile")],
        ticket_projects=("PROJ", "OPS", "ARCH"),
        text_backend="mock",
    )
    bundle = root / "fixture.tgz"
    scrape(cfg, FixtureTransport(fixtures.generate(n=12, seed=7)), "fixture",
           out=bundle, state_dir=root / "state")
    import_bundle(cfg, bundle)
    if github_run:
        con = connect(cfg.db_path)
        try:
            write_run(con, {
                "run_id": "github-test-1",
                "source": "github",
                "as_of": "2026-12-20T00:00:00Z",
                "source_watermark": None,
                "classifier_version": "deterministic-v2",
                "prs_seen": 0, "prs_kept": 0, "prs_dropped": 0,
                "events_written": 0, "events_skipped": 0,
            })
        finally:
            con.close()
    return cfg.db_path


class SourceCaveatTests(unittest.TestCase):
    def test_the_court_reports_the_sources_it_was_built_from(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = _store(Path(tmp), github_run=True)
            con = connect(db, read_only=True)
            try:
                court = ballcourt.load(con)
            finally:
                con.close()
        self.assertEqual(set(court.sources), {"fixture", "github"})

    def test_a_single_forge_store_carries_no_source_gap(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = _store(Path(tmp), github_run=False)
            con = connect(db, read_only=True)
            try:
                court = ballcourt.load(con)
            finally:
                con.close()
        self.assertEqual(set(court.sources), {"fixture"})
        self.assertEqual(digest_view.source_gaps(court), [])

    def test_a_mixed_store_declares_every_metric_that_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = _store(Path(tmp), github_run=True)
            con = connect(db, read_only=True)
            try:
                court = ballcourt.load(con)
            finally:
                con.close()
        fields = {gap["field"] for gap in digest_view.source_gaps(court)}
        # prd/104 phase 2 §8.8: the round definition and the first-review cohort
        # join the push history and approval loss. ``pr_size``/``cycle`` are
        # deliberately absent -- their definitions did not move.
        self.assertEqual(
            fields, {"push history", "review rounds", "first review", "approval loss"}
        )
        for gap in digest_view.source_gaps(court):
            self.assertTrue(gap["why"])
            # the caveat must describe the behaviour, not just name a product
            self.assertRegex(
                gap["why"],
                r"force push|dismiss|approval|round|draft|review",
            )


if __name__ == "__main__":
    unittest.main()
