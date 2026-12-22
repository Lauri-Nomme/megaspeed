"""The identity map is the one piece of scrape state that cannot be rebuilt.

A person's pseudonym is stable only because `identity.json` remembers it, and
allocation is first-seen order: two people with the same name get `AdLo` and
`AdLo2` in the order they were first seen. So a map that loads as *empty*
does not merely forget a name -- the next run re-allocates everyone, the same
human appears under a second pseudonym forever, and a same-named pair can swap.

Two halves, both needed:

* **the write must not tear.** The map is rewritten at every checkpoint, so a
  kill lands inside that write eventually. It is written through a temp file and
  `os.replace`, like `prs.json` and `rebind`'s own rewrite of the same file.
* **the read must not reset.** A torn, unreadable or wrong-shaped map is refused
  with a message naming the file and the ways forward, exactly as
  :class:`ingest.scrape.PullRequestState` refuses a torn `prs.json`. Before
  this, the scrape swallowed the error, started from an empty table and wrote a
  bundle in which every actor had a new pseudonym -- exit 0, no warning.

    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ingest import pseudonym
from ingest.config import Config
from ingest.progress import ProgressReporter
from ingest.pseudonym import IdentityError, IdentityTable
from ingest.scrape import scrape
from ingest.transport import FixtureTransport

T0 = 1_790_000_000_000
ADA = {"name": "ada", "displayName": "Ada Lovelace", "type": "NORMAL"}


def _map(entries: dict | None = None) -> dict:
    if entries is not None:
        return {"actors": entries}
    return {
        "actors": {
            "bb:ada": {"pseudonym": "AdLo", "given": "Ada", "surname": "Lovelace"},
            "bb:grace": {"pseudonym": "GrHo", "given": "Grace", "surname": "Hopper"},
        }
    }


def _record(pr_id: int, author: dict = ADA) -> dict:
    stamp = T0 + pr_id * 60_000
    return {
        "pull_request": {
            "id": pr_id, "title": f"DEL-{pr_id}: thing", "description": "zzcanary",
            "state": "MERGED", "open": False, "closed": True, "draft": False,
            "createdDate": stamp, "updatedDate": stamp, "closedDate": stamp,
            "fromRef": {"id": "refs/heads/f", "displayId": "f", "type": "BRANCH",
                        "latestCommit": "a" * 40},
            "toRef": {"id": "refs/heads/main", "displayId": "main", "type": "BRANCH",
                      "latestCommit": "a" * 40},
            "author": {"user": author, "role": "AUTHOR", "approved": False},
            "reviewers": [], "participants": [], "properties": {},
        },
        "activities": [{"id": pr_id, "createdDate": stamp, "action": "OPENED",
                        "user": author}],
        "commits": [],
    }


def _bundle(count: int = 2) -> dict:
    return {
        "schema": "megaspeed.fixture/1",
        "projects": [{"key": "DEL", "repos": [{"slug": "huge", "pull_requests":
                      [_record(n) for n in range(1, count + 1)]}]}],
    }


class ReadingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "identity.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_missing_map_starts_empty(self):
        self.assertEqual(IdentityTable(self.path).entries, {})

    def test_a_valid_map_is_read(self):
        self.path.write_text(json.dumps(_map()))
        self.assertEqual(IdentityTable(self.path).entries, _map()["actors"])

    def test_a_torn_map_is_refused_rather_than_read_as_empty(self):
        """The P0: a half-written map used to load as {} and re-name everyone."""
        self.path.write_text(json.dumps(_map(), indent=2)[: 40])
        with self.assertRaises(IdentityError) as caught:
            IdentityTable(self.path)
        message = str(caught.exception)
        self.assertIn(str(self.path), message)
        self.assertIn("not readable JSON", message)
        # Both ways forward are named: restore, or knowingly re-scrape.
        self.assertIn("backup", message)
        self.assertIn("--full", message)
        self.assertIn("re-allocates every pseudonym", message)

    def test_a_non_object_map_is_refused(self):
        self.path.write_text(json.dumps(["ada", "grace"]))
        with self.assertRaises(IdentityError):
            IdentityTable(self.path)

    def test_actors_must_be_an_object(self):
        self.path.write_text(json.dumps({"actors": ["ada"]}))
        with self.assertRaises(IdentityError) as caught:
            IdentityTable(self.path)
        self.assertIn("'actors' is not an object", str(caught.exception))

    def test_an_entry_without_a_pseudonym_is_refused(self):
        self.path.write_text(json.dumps({"actors": {"bb:ada": {"given": "Ada"}}}))
        with self.assertRaises(IdentityError) as caught:
            IdentityTable(self.path)
        self.assertIn("bb:ada", str(caught.exception))


class WritingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "identity.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_save_is_atomic(self):
        self.path.write_text(json.dumps(_map()))
        before = self.path.read_text()
        table = IdentityTable(self.path)
        table.pseudonym({"name": "zed", "displayName": "Zed Zulu"}, "bb")
        self.assertTrue(table.dirty)
        with mock.patch.object(pseudonym.os, "replace", side_effect=OSError("boom")):
            with self.assertRaises(OSError):
                table.save()
        # The previous map is intact, byte for byte, and no temp is left behind.
        self.assertEqual(self.path.read_text(), before)
        self.assertEqual(sorted(p.name for p in self.path.parent.iterdir()),
                         ["identity.json"])

    def test_save_writes_through_a_temp_next_to_the_target(self):
        table = IdentityTable(self.path)
        table.pseudonym({"name": "ada", "displayName": "Ada Lovelace"}, "bb")
        seen: list[str] = []
        real_replace = pseudonym.os.replace

        def spy(src, dst):
            seen.append(Path(src).name)
            return real_replace(src, dst)

        with mock.patch.object(pseudonym.os, "replace", spy):
            table.save()
        self.assertEqual(len(seen), 1)
        self.assertTrue(seen[0].startswith("identity.json.tmp-"), seen)
        actors = json.loads(self.path.read_text())["actors"]
        self.assertEqual(actors["bb:ada"]["pseudonym"], "AdLo")

    def test_save_is_a_no_op_when_nothing_changed(self):
        table = IdentityTable(self.path)
        table.pseudonym({"name": "ada", "displayName": "Ada Lovelace"}, "bb")
        table.save()
        stamp = self.path.stat().st_mtime_ns
        table.save()
        self.assertEqual(self.path.stat().st_mtime_ns, stamp)


class ScrapeTests(unittest.TestCase):
    """The scrape is the writer: a torn map must stop it, not re-name everyone."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cfg = Config(
            db_path=self.root / "unused.duckdb",
            identity_path=self.root / "identity.json",
            ticket_regex=r"\b[A-Z]+-\d+\b",
            key_shape=r"^[A-Z][A-Z0-9_]{0,9}-\d{1,6}$",
            repos=[("DEL", "huge")],
            ticket_projects=("DEL",),
        )
        self.out = self.root / "export" / "huge.tgz"
        self.state = self.root / "export" / "huge.state"

    def tearDown(self):
        self.tmp.cleanup()

    def run_scrape(self, **kwargs) -> dict:
        return scrape(
            self.cfg, FixtureTransport(_bundle()), "fixture",
            out=self.out, state_dir=self.state, overlap_hours=24 * 365,
            progress=ProgressReporter(stream=io.StringIO(), interval=0), **kwargs,
        )

    def test_the_first_run_writes_the_map_with_the_actors_pseudonym(self):
        self.run_scrape()
        actors = json.loads((self.state / "identity.json").read_text())["actors"]
        self.assertEqual(actors["bb:ada"]["pseudonym"], "AdLo")

    def test_a_torn_map_stops_the_run_instead_of_renaming_everyone(self):
        self.run_scrape()
        written = self.out.stat().st_mtime_ns
        identity = self.state / "identity.json"
        size = identity.stat().st_size
        identity.write_bytes(identity.read_bytes()[: size // 2])
        with self.assertRaises(IdentityError) as caught:
            self.run_scrape(full=True)
        self.assertIn(str(identity), str(caught.exception))
        # The run refused before the bundle could be rebuilt: no half-bundle with
        # a fresh set of pseudonyms replaced the good one.
        self.assertEqual(self.out.stat().st_mtime_ns, written)

    def test_a_torn_map_is_not_silently_rebuilt_from_the_fixture(self):
        """Pre-fix this returned a report in which Ada was a different person."""
        self.run_scrape()
        identity = self.state / "identity.json"
        size = identity.stat().st_size
        identity.write_bytes(identity.read_bytes()[: size // 2])
        with self.assertRaises(IdentityError):
            self.run_scrape()

    def test_the_next_run_still_sees_the_recorded_map(self):
        self.run_scrape()
        report = self.run_scrape(full=True)
        self.assertEqual(report["events"], 2)
        actors = json.loads((self.state / "identity.json").read_text())["actors"]
        self.assertEqual(actors["bb:ada"]["pseudonym"], "AdLo")


if __name__ == "__main__":
    unittest.main()
