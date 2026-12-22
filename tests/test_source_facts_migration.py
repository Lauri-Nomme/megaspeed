"""An older store must still be able to say which forges built it.

The phase-2 counters (`pushes_without_dismissal`, `dismissal_setting_unknown`)
are additive, so a store built by an earlier release has no such columns. The
first version of this query selected them unconditionally; the failure was
silent and total — the exception path emptied `sources` as well, so every
cross-forge caveat disappeared on exactly the mixed store they exist for.

This test builds a store, drops the two columns, and asserts that `sources`
survives while the counters simply read as unknown.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from analysis import ballcourt
from server import digest as digest_view
from ingest import fixtures
from ingest.config import Config
from ingest.importer import import_bundle
from ingest.scrape import scrape
from ingest.store import connect
from ingest.transport import FixtureTransport


class OldStoreSourceTests(unittest.TestCase):
    def _store(self, root: Path) -> Path:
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

    def test_a_store_without_the_counters_still_reports_its_sources(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = self._store(Path(tmp))
            con = connect(db)
            try:
                # an older build: the columns do not exist
                con.execute("ALTER TABLE ingest_runs DROP COLUMN pushes_without_dismissal")
                con.execute("ALTER TABLE ingest_runs DROP COLUMN dismissal_setting_unknown")
            finally:
                con.close()
            con = connect(db, read_only=True)
            try:
                court = ballcourt.load(con)
            finally:
                con.close()
        self.assertEqual(set(court.sources), {"fixture"})
        facts = court.source_facts["fixture"]
        self.assertIsNone(facts["pushes_without_dismissal"])
        self.assertFalse(facts["dismissal_setting_unknown"])
        self.assertEqual(facts["runs"], 1)
        # and the digest still has something to say: no caveat for one forge,
        # but nothing raised either
        self.assertEqual(digest_view.source_gaps(court), [])


if __name__ == "__main__":
    unittest.main()
