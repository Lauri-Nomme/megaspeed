"""``ingest cursor-adopt``: the per-PR cursor crosses the forge change (prd/104 §4.2).

The cursor is pure JSON, so these tests are too -- no store, no scrape module:
an ``prs.json`` is written by hand (the shape the scrape side produces) and the
command is judged on the file it leaves behind.

What it must do: copy the old source's per-PR entries into the new namespace
with ``state``/``updated_date``/``done``/``run_id`` intact, leave the old
source's entries alone, never copy the watermark, refuse a non-empty target
without ``--force``, and write atomically -- a failing write leaves the previous
cursor exactly as it was.

    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ingest.__main__ import main as ingest_main
from ingest.cursor import CursorError, adopt_cursor, load_prs, resolve_prs_path


def _entries() -> dict:
    """The shape the scrape side writes: one entry per PR, settled or not."""
    return {
        "ENG/platform#100": {
            "state": "MERGED", "updated_date": "2026-01-05T09:00:00.000",
            "done": True, "ticket_keys": ["PROJ-201"], "run_id": "fixture-1",
            "scraped_at": "2026-01-06T00:00:00",
        },
        "ENG/platform#101": {
            "state": "OPEN", "updated_date": "2026-02-01T10:30:00.000",
            "done": False, "ticket_keys": ["OPS-7"], "run_id": "fixture-2",
            "scraped_at": "2026-02-02T00:00:00",
        },
        "ENG/mobile#102": {
            "state": "DECLINED", "updated_date": "2026-03-09T17:45:00.000",
            "done": True, "ticket_keys": [], "run_id": "fixture-3",
            "scraped_at": "2026-03-10T00:00:00",
        },
    }


class CursorCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.state = self.root / "export" / "demo.state"
        self.state.mkdir(parents=True)
        self.prs = self.state / "prs.json"
        self.watermark = self.state / "watermark.json"
        self.payload = {
            "_comment": "Scraper-side per-PR cursor.",
            "schema_version": 2,
            "sources": {"bitbucket-dc": _entries()},
        }
        self.prs.write_text(json.dumps(self.payload, indent=2, sort_keys=True) + "\n")
        self.watermark.write_text(json.dumps({
            "sources": {"bitbucket-dc": {"watermark_ts": "2026-01-06T00:00:00"}},
        }, indent=2) + "\n")

    def tearDown(self):
        self.tmp.cleanup()

    def read(self) -> dict:
        return json.loads(self.prs.read_text())

    def adopt(self, **kwargs) -> dict:
        return adopt_cursor(
            source=kwargs.pop("source", "bitbucket-dc"),
            target=kwargs.pop("target", "github"),
            prs_path=kwargs.pop("prs_path", self.prs),
            **kwargs,
        )


class AdoptTests(CursorCase):
    def test_the_entries_are_copied_with_their_fields(self):
        report = self.adopt()
        self.assertTrue(report["written"])
        self.assertEqual(report["entries"], 3)

        after = self.read()
        self.assertEqual(after["sources"]["github"], _entries())
        for key, entry in after["sources"]["github"].items():
            self.assertEqual(set(entry), {
                "state", "updated_date", "done", "ticket_keys", "run_id", "scraped_at",
            })
            self.assertEqual(entry, _entries()[key])

    def test_the_source_is_not_touched(self):
        before = dict(self.read()["sources"]["bitbucket-dc"])
        self.adopt()
        self.assertEqual(self.read()["sources"]["bitbucket-dc"], before)

    def test_the_top_level_shape_is_preserved(self):
        self.adopt()
        after = self.read()
        self.assertEqual(after["schema_version"], 2)
        self.assertEqual(after["_comment"], "Scraper-side per-PR cursor.")

    def test_the_timestamp_range_is_reported(self):
        report = self.adopt()
        self.assertEqual(report["range"]["min"], "2026-01-05T09:00:00.000")
        self.assertEqual(report["range"]["max"], "2026-03-09T17:45:00.000")
        self.assertEqual(report["range"]["without_timestamp"], 0)

    def test_the_watermark_is_not_copied_and_the_report_says_so(self):
        watermark_before = self.watermark.read_bytes()
        report = self.adopt()
        self.assertIn("watermark not copied", report["watermark"])
        self.assertIn("not comparable", report["watermark"])
        self.assertIn("watermark.json", report["watermark"])
        self.assertEqual(self.watermark.read_bytes(), watermark_before)
        # and nothing watermark-shaped appeared in prs.json
        self.assertNotIn("watermark_ts", self.prs.read_text())

    def test_a_dry_run_writes_nothing(self):
        before = self.prs.read_bytes()
        report = self.adopt(dry_run=True)
        self.assertTrue(report["dry_run"])
        self.assertFalse(report["written"])
        self.assertEqual(report["entries"], 3)
        self.assertEqual(self.prs.read_bytes(), before)


class RefusalTests(CursorCase):
    def setUp(self):
        super().setUp()
        payload = self.read()
        payload["sources"]["github"] = {
            "ENG/platform#100": {
                "state": "OPEN", "updated_date": "2026-04-01T00:00:00.000",
                "done": False, "ticket_keys": [], "run_id": "gh-run",
            },
        }
        self.prs.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")

    def test_a_non_empty_target_is_refused_without_force(self):
        before = self.prs.read_bytes()
        with self.assertRaises(CursorError) as caught:
            self.adopt()
        self.assertIn("--force", str(caught.exception))
        self.assertIn("ENG/platform#100", str(caught.exception))
        self.assertEqual(self.prs.read_bytes(), before)

    def test_force_replaces_only_the_entries_it_brings(self):
        report = self.adopt(force=True)
        self.assertEqual(report["entries"], 3)
        self.assertEqual(report["replaced"], 1)
        after = self.read()["sources"]["github"]
        self.assertEqual(set(after), set(_entries()))
        self.assertEqual(after["ENG/platform#100"], _entries()["ENG/platform#100"])

    def test_force_keeps_a_target_only_entry(self):
        payload = self.read()
        payload["sources"]["github"]["ENG/mobile#999"] = {
            "state": "OPEN", "updated_date": "2026-05-01T00:00:00.000",
            "done": False, "ticket_keys": [], "run_id": "gh-run",
        }
        self.prs.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
        report = self.adopt(force=True)
        self.assertEqual(report["kept_target_only"], 1)
        self.assertIn("ENG/mobile#999", self.read()["sources"]["github"])

    def test_force_counts_the_kept_entries_separately_from_the_replaced(self):
        # Two counts, two different questions: what arrived in the target and
        # stayed, and what the adoption overwrote. Reading one as the other
        # makes a merge look like a takeover.
        payload = self.read()
        for key in ("ENG/mobile#999", "ENG/mobile#998"):
            payload["sources"]["github"][key] = {
                "state": "OPEN", "updated_date": "2026-05-01T00:00:00.000",
                "done": False, "ticket_keys": [], "run_id": "gh-run",
            }
        self.prs.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
        report = self.adopt(force=True)
        self.assertEqual(report["replaced"], 1)          # #100 was adopted over
        self.assertEqual(report["kept_target_only"], 2)  # #998, #999 stayed


class AtomicityTests(CursorCase):
    def test_a_failing_write_leaves_the_previous_file_and_no_temp(self):
        before = self.prs.read_bytes()
        with mock.patch("ingest.cursor.os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.adopt()
        self.assertEqual(self.prs.read_bytes(), before)
        self.assertEqual(list(self.prs.parent.glob("prs.json.tmp-*")), [])

    def test_a_failing_json_write_leaves_the_previous_file(self):
        before = self.prs.read_bytes()
        with mock.patch("ingest.cursor.json.dumps", side_effect=TypeError("boom")):
            with self.assertRaises(TypeError):
                self.adopt()
        self.assertEqual(self.prs.read_bytes(), before)
        self.assertEqual(list(self.prs.parent.glob("prs.json.tmp-*")), [])

    def test_the_write_goes_through_a_temp_file_next_to_the_target(self):
        seen: list[tuple[Path, Path]] = []
        real_replace = __import__("os").replace

        def spy(source, target):
            seen.append((Path(source), Path(target)))
            self.assertTrue(Path(source).name.startswith("prs.json.tmp-"))
            self.assertEqual(Path(source).parent, Path(target).parent)
            return real_replace(source, target)

        with mock.patch("ingest.cursor.os.replace", side_effect=spy):
            self.adopt()
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][1], self.prs)


class InputTests(CursorCase):
    def test_a_missing_cursor_is_refused(self):
        with self.assertRaises(CursorError):
            self.adopt(prs_path=self.state / "nope.json")

    def test_the_same_source_twice_is_refused(self):
        with self.assertRaises(CursorError):
            self.adopt(target="bitbucket-dc")

    def test_an_empty_source_namespace_is_refused(self):
        with self.assertRaises(CursorError) as caught:
            self.adopt(source="jira-dc")
        self.assertIn("nothing to adopt", str(caught.exception))

    def test_a_malformed_sources_block_is_refused(self):
        self.prs.write_text(json.dumps({"sources": {"bitbucket-dc": []}}))
        with self.assertRaises(CursorError):
            load_prs(self.prs)

    def test_a_cursor_without_a_sources_block_is_empty_not_broken(self):
        # ``sources`` is the one optional key: a fresh file, or one written by a
        # tool that only knows the top-level shape, must read as "no entries"
        # and be refused for *that* reason -- not as a malformed object.
        self.prs.write_text(json.dumps({"schema_version": 2}))
        self.assertEqual(load_prs(self.prs)["sources"], {})
        with self.assertRaises(CursorError) as caught:
            self.adopt()
        self.assertIn("nothing to adopt", str(caught.exception))

    def test_a_non_object_entry_is_refused_by_name(self):
        """A string where the scrape writes an object used to raise a bare
        ValueError out of dict() -- a traceback that named no key, instead of a
        refusal. The downstream readers assume this shape on every PR."""
        broken = _entries()
        broken["ENG/platform#101"] = "done"
        self.prs.write_text(json.dumps({"sources": {"bitbucket-dc": broken}}))
        with self.assertRaises(CursorError) as caught:
            self.adopt()
        message = str(caught.exception)
        self.assertIn("ENG/platform#101", message)
        self.assertIn("not an object", message)
        self.assertIn("nothing was written", message)
        # And nothing was: the target namespace is still empty.
        self.assertNotIn("github", self.read()["sources"])

    def test_a_non_object_entry_is_refused_before_a_dry_run_prints_a_plan(self):
        broken = _entries()
        broken["ENG/platform#100"] = ["not", "a", "cursor"]
        self.prs.write_text(json.dumps({"sources": {"bitbucket-dc": broken}}))
        with self.assertRaises(CursorError):
            self.adopt(dry_run=True)

    def test_the_cli_exits_2_on_a_non_object_entry(self):
        broken = _entries()
        broken["ENG/platform#100"] = 7
        self.prs.write_text(json.dumps({"sources": {"bitbucket-dc": broken}}))
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = ingest_main([
                "cursor-adopt", "--from", "bitbucket-dc", "--to", "github",
                "--prs", str(self.prs),
            ])
        self.assertEqual(code, 2)
        self.assertIn("cursor-adopt refused", err.getvalue())
        self.assertIn("ENG/platform#100", err.getvalue())

    def test_state_dir_resolution(self):
        self.assertEqual(resolve_prs_path(state_dir=self.state, prs=None), self.prs)
        explicit = self.root / "elsewhere.json"
        self.assertEqual(resolve_prs_path(state_dir=self.state, prs=explicit), explicit)
        with self.assertRaises(CursorError):
            resolve_prs_path(state_dir=None, prs=None)


class CliTests(CursorCase):
    def test_cli_routes_cursor_adopt(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = ingest_main([
                "cursor-adopt", "--from", "bitbucket-dc", "--to", "github",
                "--state-dir", str(self.state),
            ])
        self.assertEqual(code, 0)
        text = out.getvalue()
        self.assertIn("3 copied", text)
        self.assertIn("watermark not copied", text)
        self.assertIn("2026-01-05T09:00:00.000", text)
        self.assertIn("github", self.read()["sources"])

    def test_cli_dry_run_prints_and_does_not_write(self):
        before = self.prs.read_bytes()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = ingest_main([
                "cursor-adopt", "--from", "bitbucket-dc", "--to", "github",
                "--prs", str(self.prs), "--dry-run",
            ])
        self.assertEqual(code, 0)
        self.assertIn("nothing written", out.getvalue())
        self.assertEqual(self.prs.read_bytes(), before)

    def test_cli_exits_2_on_a_refusal(self):
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = ingest_main([
                "cursor-adopt", "--from", "bitbucket-dc", "--to", "github",
                "--state-dir", str(self.root / "missing-state"),
            ])
        self.assertEqual(code, 2)
        self.assertIn("cursor-adopt refused", err.getvalue())


if __name__ == "__main__":
    unittest.main()
