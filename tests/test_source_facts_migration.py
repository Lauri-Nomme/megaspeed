"""An older store must still be able to say which forges built it.

The phase-2 counters (`pushes_without_dismissal`, `dismissal_setting_unknown`)
are additive, so a store built by an earlier release has no such columns. The
first version of this query selected them unconditionally; the failure was
silent and total — the exception path emptied `sources` as well, so every
cross-forge caveat disappeared on exactly the mixed store they exist for.

This test builds a store, drops the two columns, and asserts that `sources`
survives while the counters simply read as unknown.

The mirror case — the columns exist but a row did not fill them — is just as
important: `NULL` means "this run did not say", which reads differently from a
measured zero, and the digest's approval-loss caveat turns on that difference.
"""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from analysis import ballcourt
from server import digest as digest_view
from ingest import fixtures
from ingest.config import Config
from ingest.importer import import_bundle
from ingest.scrape import scrape
from ingest.store import connect
from ingest.transport import FixtureTransport
from tests.support import court_fixture


def _store(root: Path) -> Path:
    """A one-run fixture store: enough schema to answer every source question."""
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
    scrape(cfg, FixtureTransport(fixtures.generate(n=10, seed=3)), "fixture",
           out=bundle, state_dir=root / "state")
    import_bundle(cfg, bundle)
    return cfg.db_path


def _court(db: Path):
    con = connect(db, read_only=True)
    try:
        return court_fixture.load(con)
    finally:
        con.close()


def _add_run(con, run_id: str, source: str, as_of: datetime,
             pushes_without_dismissal: int | None,
             dismissal_setting_unknown: bool | None) -> None:
    """One ``ingest_runs`` row, as a GitHub run of a given build would write it."""
    con.execute(
        "INSERT INTO ingest_runs (run_id, source, as_of, classifier_version,"
        " pushes_without_dismissal, dismissal_setting_unknown)"
        " VALUES (?, ?, ?, 'prd104-test', ?, ?)",
        [run_id, source, as_of, pushes_without_dismissal, dismissal_setting_unknown],
    )


class OldStoreSourceTests(unittest.TestCase):
    def test_a_store_without_the_counters_still_reports_its_sources(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = _store(Path(tmp))
            con = connect(db)
            try:
                # an older build: the columns do not exist
                con.execute("ALTER TABLE ingest_runs DROP COLUMN pushes_without_dismissal")
                con.execute("ALTER TABLE ingest_runs DROP COLUMN dismissal_setting_unknown")
            finally:
                con.close()
            court = _court(db)
        self.assertEqual(set(court.sources), {"fixture"})
        facts = court.source_facts["fixture"]
        self.assertIsNone(facts["pushes_without_dismissal"])
        self.assertFalse(facts["dismissal_setting_unknown"])
        self.assertEqual(facts["runs"], 1)
        # and the digest still has something to say: no caveat for one forge,
        # but nothing raised either
        self.assertEqual(digest_view.source_gaps(court), [])


class HalfMigratedSourceTests(unittest.TestCase):
    """The columns exist, but only some runs filled them in."""

    def _ground(self, tmp: str) -> Path:
        db = _store(Path(tmp))
        con = connect(db)
        try:
            # Three GitHub runs: two measured the setting, one predates it.
            _add_run(con, "gh-1", "github", datetime(2026, 12, 1), 3, True)
            _add_run(con, "gh-2", "github", datetime(2026, 12, 20), 0, False)
            _add_run(con, "gh-3", "github", datetime(2026, 12, 10), None, None)
        finally:
            con.close()
        return db

    def test_every_counter_field_is_read_from_the_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            court = _court(self._ground(tmp))
        self.assertIn("github", court.sources)
        facts = court.source_facts["github"]
        # ``runs`` is every run of the source, ``measured_runs`` only those that
        # recorded the counters: two numbers, not one read twice.
        self.assertEqual(facts["runs"], 3)
        self.assertEqual(facts["measured_runs"], 2)
        # The pushes are summed over the runs that measured them.
        self.assertEqual(facts["pushes_without_dismissal"], 3)
        # One run saw a dismissal setting it could not determine: the store's
        # answer is "at least one run did not know", never "known".
        self.assertTrue(facts["dismissal_setting_unknown"])
        # The provenance date is the newest run, not the oldest.
        self.assertEqual(facts["last_as_of"], "2026-12-20T00:00:00Z")

    def test_a_null_push_count_is_unmeasured_not_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = _store(Path(tmp))
            con = connect(db)
            try:
                # A GitHub run from before the counters were recorded, imported
                # into a build that has the columns: the row exists, the answer
                # does not.
                _add_run(con, "gh-old", "github", datetime(2026, 12, 1), None, None)
            finally:
                con.close()
            court = _court(db)
        facts = court.source_facts["github"]
        self.assertEqual(facts["runs"], 1)
        self.assertEqual(facts["measured_runs"], 0)
        # ``0`` would read as "we looked and saw no such push"; ``None`` is the
        # honest "this run did not say".
        self.assertIsNone(facts["pushes_without_dismissal"])
        self.assertFalse(facts["dismissal_setting_unknown"])

    def test_a_row_without_a_source_is_not_a_forge(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = _store(Path(tmp))
            con = connect(db)
            try:
                # The schema forbids this; a store written outside this build
                # may still hold it, and a ``NULL`` must not become a source.
                con.execute("ALTER TABLE ingest_runs ALTER COLUMN source DROP NOT NULL")
                _add_run(con, "orphan", None, datetime(2026, 12, 22), 1, False)
            finally:
                con.close()
            court = _court(db)
        self.assertEqual(set(court.sources), {"fixture"})
        self.assertNotIn("None", court.source_facts)


if __name__ == "__main__":
    unittest.main()
