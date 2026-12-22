"""A fixture store for the prd/104 operator-verb tests.

Built the way every other store test builds one: a fixture scrape into a tgz,
then ``import_bundle`` -- never a DuckDB file made by hand. The store carries
two repos (``ENG/platform`` and ``ENG/mobile``) plus two annotations, so a
rename has something to move in every table it touches.
"""

from __future__ import annotations

import hashlib
import shutil
from pathlib import Path

from analysis import annotations as annotations_module
from ingest import fixtures
from ingest.config import Config
from ingest.importer import import_bundle
from ingest.scrape import scrape
from ingest.store import connect
from ingest.transport import FixtureTransport

#: The two labels the fixture bundle holds.
REPOS = (("ENG", "platform"), ("ENG", "mobile"))
#: What the rename tests move, and to where.
OLD = "ENG/platform"
NEW = "ENG/widget"
OTHER = "ENG/mobile"


def build_config(root: Path, name: str = "base") -> Config:
    return Config(
        db_path=root / f"{name}.duckdb",
        identity_path=root / f"{name}.identity.json",
        ticket_regex=r"\b[A-Z]+-\d+\b",
        key_shape=r"^[A-Z][A-Z0-9_]{0,9}-\d{1,6}$",
        repos=list(REPOS),
        ticket_projects=("PROJ", "OPS", "ARCH"),
    )


def build_store(root: Path, *, name: str = "base", n: int = 8, seed: int = 41) -> Config:
    """Scrape the fixture bundle and import it; add the two annotations."""
    cfg = build_config(root, name)
    tgz = root / f"{name}.tgz"
    scrape(
        cfg,
        FixtureTransport(fixtures.generate(n=n, seed=seed)),
        "fixture",
        out=tgz,
        state_dir=root / f"{name}.state",
    )
    import_bundle(cfg, tgz)
    con = connect(cfg.db_path)
    try:
        annotations_module.save(con, {
            "date": "2026-12-01", "kind": "review_sla", "value": 4,
            "note": "four-hour review SLA", "scope": OLD,
        })
        annotations_module.save(con, {
            "date": "2026-12-02", "kind": "wip_limit", "value": 3, "scope": OTHER,
        })
    finally:
        con.close()
    return cfg


def fork(base: Config, root: Path, name: str) -> Config:
    """A private copy of a built store, so each test starts from the same rows."""
    cfg = build_config(root, name)
    cfg.db_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(base.db_path, cfg.db_path)
    return cfg


def sha256(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def snapshot(db: Path) -> dict:
    """The rows a rename must not lose: counts, ids and link integrity."""
    con = connect(db, read_only=True)
    try:
        return {
            "events": con.execute("SELECT count(*) FROM events").fetchone()[0],
            "objects": con.execute("SELECT count(*) FROM objects").fetchone()[0],
            "links": con.execute("SELECT count(*) FROM event_objects").fetchone()[0],
            "prs": con.execute(
                "SELECT count(*) FROM objects WHERE object_type = 'PR'"
            ).fetchone()[0],
            "repos": sorted(
                row[0] for row in con.execute(
                    "SELECT DISTINCT repo FROM events WHERE repo IS NOT NULL"
                ).fetchall()
            ),
            "commit_ids": sorted(
                row[0] for row in con.execute(
                    "SELECT object_id FROM objects WHERE object_type = 'COMMIT'"
                ).fetchall()
            ),
            "orphan_links": con.execute(
                "SELECT count(*) FROM event_objects"
                " WHERE event_key NOT IN (SELECT event_key FROM events)"
            ).fetchone()[0],
            "dangling_links": con.execute(
                "SELECT count(*) FROM event_objects eo WHERE NOT EXISTS ("
                " SELECT 1 FROM objects o WHERE o.object_type = eo.object_type"
                " AND o.object_id = eo.object_id)"
            ).fetchone()[0],
        }
    finally:
        con.close()


def rows(db: Path, sql: str, params: list | None = None) -> list:
    con = connect(db, read_only=True)
    try:
        return con.execute(sql, params or []).fetchall()
    finally:
        con.close()
