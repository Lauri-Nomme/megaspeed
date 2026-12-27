"""Block providers for tests that exercise the Python views directly.

Production routes pass `server.rust_compute.metrics` as the block provider.
Tests that call `analysis.trend.trend` or `analysis.simulation.calibrate`
directly use this helper: one extension call per window, on the test's own
store. A missing calendar path gives the same wall-clock court the old
`court_fixture.load(con)` tests used.
"""
from __future__ import annotations

from pathlib import Path

from server import rust_compute

REPO_ROOT = Path(__file__).resolve().parents[2]


def blocks_for(path, tenant: str | None = None, *, paths=None, repo: str | None = None):
    path = Path(path)
    tenant = tenant or path.stem
    paths = paths or rust_compute.Paths(
        calendar=path.parent / "no-calendar.yaml",
        data_dir=path.parent,
        service_root=REPO_ROOT,
    )

    def blocks(names, window):
        return rust_compute.metrics(
            names=names, tenant=tenant, path=path, window=window,
            repo=repo, paths=paths,
        )

    return blocks
