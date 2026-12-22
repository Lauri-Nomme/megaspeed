"""Freeze the pre-refactor bundles as parity goldens (prd/104 phase 0).

Run once on the unmodified pipeline; the committed rows become the oracle the
neutral-activity refactor must reproduce byte for byte.
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ingest import fixtures                      # noqa: E402
from ingest.bundle import read_bundle            # noqa: E402
from ingest.config import Config                 # noqa: E402
from ingest.hans import HansTransport            # noqa: E402
from ingest.scrape import scrape                 # noqa: E402
from tests.parity_support import rows_from, seed_pepper  # noqa: E402
from ingest.transport import FixtureTransport    # noqa: E402
from tests.test_hans_import import build_scrape  # noqa: E402

OUT = Path("tests/fixtures/parity")


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        # 1. synthetic fixture pipeline (deterministic mock classifier)
        cfg = Config(
            db_path=root / "store.duckdb",
            identity_path=root / "identity.json",
            ticket_regex=r"\b[A-Z]+-\d+\b",
            key_shape=r"^[A-Z][A-Z0-9_]{0,9}-\d{1,6}$",
            repos=[("ENG", "platform"), ("ENG", "mobile")],
            ticket_projects=("PROJ", "OPS", "ARCH"),
            text_backend="mock",
        )
        out = root / "fixture.tgz"
        seed_pepper(root / "fixture.state")
        scrape(cfg, FixtureTransport(fixtures.generate(n=40, seed=41)), "fixture",
               out=out, state_dir=root / "fixture.state")
        data = rows_from(out)
        (OUT / "fixture-40.json").write_text(json.dumps(data, indent=1, sort_keys=True) + "\n")
        print("fixture-40", len(data["events"]), "events", len(data["objects"]), "objects")

        # 2. synthetic DC capture through the hans transport
        capture = build_scrape(root / "capture")
        cfg2 = Config(
            db_path=root / "store2.duckdb",
            identity_path=root / "identity2.json",
            ticket_regex=r"\b[A-Z]+-\d+\b",
            key_shape=r"^[A-Z][A-Z0-9_]{0,9}-\d{1,6}$",
            repos=[("DEMO", "widget")],
            ticket_projects=("DEMO",),
            text_backend="mock",
        )
        out2 = root / "hans.tgz"
        seed_pepper(root / "hans.state")
        scrape(cfg2, HansTransport(capture), "hans", out=out2,
               state_dir=root / "hans.state")
        data2 = rows_from(out2)
        (OUT / "hans-capture.json").write_text(json.dumps(data2, indent=1, sort_keys=True) + "\n")
        print("hans-capture", len(data2["events"]), "events", len(data2["objects"]), "objects")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
