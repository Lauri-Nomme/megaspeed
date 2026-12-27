"""The extension's sprint lens and outcome facts for the Python view tests.

The view tests build a synthetic store and load the Python court/Jira through
``court_fixture`` (wall-clock, no calendar); the lens and the membership facts
come from the same store through the extension, with no calendar configured,
so the two sides price the same wall-clock hours.
"""

from __future__ import annotations

from pathlib import Path

from server import app as app_module, rust_compute


def paths_for(store: str | Path) -> rust_compute.Paths:
    store = Path(store)
    return rust_compute.Paths(
        calendar=store.parent / "no-calendar-for-sprint-tests.yaml",
        data_dir=store.parent,
        service_root=app_module.REPO_ROOT,
    )


def lens(store: str | Path, window, repo: str | None = None) -> dict:
    store = Path(store)
    return rust_compute.sprints(
        window=window, tenant=store.stem, path=store, repo=repo,
        paths=paths_for(store),
    )


def facts(store: str | Path, repo: str | None = None) -> dict:
    store = Path(store)
    return rust_compute.sprint_outcomes(
        tenant=store.stem, path=store, repo=repo, paths=paths_for(store),
    )
