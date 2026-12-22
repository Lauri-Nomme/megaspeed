"""prd/104 phase 0: the pipeline's decisions, frozen.

These goldens were produced by the pre-refactor pipeline and are the oracle the
neutral-activity contract must reproduce **exactly**. The test is deliberately
brittle: any change to an event key, an attribute, a state or a classifier label
is a behaviour change and must be a deliberate one.

Regenerate only with a conscious decision:

    .venv/bin/python tools/_make_parity_goldens.py
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from ingest import fixtures, gitclass
from ingest.config import Config
from ingest.hans import HansTransport
from ingest.scrape import scrape
from ingest.transport import FixtureTransport
from tests.parity_capture import build_rich_capture
from tests.parity_support import rows_from, seed_pepper
from tests.test_hans_import import build_scrape

GOLDENS = Path(__file__).resolve().parent / "fixtures" / "parity"


def _golden(name: str) -> dict:
    return json.loads((GOLDENS / name).read_text())


def _config(root: Path, *, repos, projects, name: str) -> Config:
    return Config(
        db_path=root / f"{name}.duckdb",
        identity_path=root / f"{name}-identity.json",
        ticket_regex=r"\b[A-Z]+-\d+\b",
        key_shape=r"^[A-Z][A-Z0-9_]{0,9}-\d{1,6}$",
        repos=repos,
        ticket_projects=projects,
        text_backend="mock",
    )


class ParityGoldenTests(unittest.TestCase):
    def test_the_synthetic_pipeline_matches_the_golden(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _config(root, repos=[("ENG", "platform"), ("ENG", "mobile")],
                          projects=("PROJ", "OPS", "ARCH"), name="fixture")
            out = root / "fixture.tgz"
            seed_pepper(root / "fixture.state")
            scrape(cfg, FixtureTransport(fixtures.generate(n=40, seed=41)), "fixture",
                   out=out, state_dir=root / "fixture.state")
            got = rows_from(out)
        want = _golden("fixture-40.json")
        self.assertEqual(got["source"], want["source"])
        self.assertEqual(got["events"], want["events"])
        self.assertEqual(got["objects"], want["objects"])

    def test_a_dc_capture_matches_the_golden(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            capture = build_scrape(root / "capture")
            cfg = _config(root, repos=[("DEMO", "widget")],
                          projects=("DEMO",), name="hans")
            out = root / "hans.tgz"
            seed_pepper(root / "hans.state")
            scrape(cfg, HansTransport(capture), "hans", out=out,
                   state_dir=root / "hans.state",
                   push_classifier=gitclass.PushClassifier.for_mirror(capture / "git"))
            got = rows_from(out)
        want = _golden("hans-capture.json")
        self.assertEqual(got["source"], want["source"])
        self.assertEqual(got["events"], want["events"])
        self.assertEqual(got["objects"], want["objects"])

    def test_the_rich_capture_matches_the_golden(self):
        """The branches the default corpus misses (review F10).

        A manual unapproval, an inline and a PR-level build status, a
        rescope-shaped `UPDATED`, a thread resolved after a push whose anchor
        moved, and a deleted comment.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            capture = build_rich_capture(root / "capture")
            cfg = _config(root, repos=[("DEMO", "widget")],
                          projects=("DEMO",), name="rich")
            out = root / "rich.tgz"
            seed_pepper(root / "rich.state")
            scrape(cfg, HansTransport(capture), "hans", out=out,
                   state_dir=root / "rich.state",
                   push_classifier=gitclass.PushClassifier.for_mirror(capture / "git"))
            got = rows_from(out)
        want = _golden("hans-rich.json")
        self.assertEqual(got["source"], want["source"])
        self.assertEqual(got["events"], want["events"])
        self.assertEqual(got["objects"], want["objects"])


if __name__ == "__main__":
    unittest.main()
