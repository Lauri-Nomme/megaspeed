"""Optional Rust compute for ``/api/insights`` (prd/73).

The PyO3 extension (``rust/msp-insights-py``) owns one loaded court and builds
the same body the Python path builds. It is **optional and off by default**:
``MEGASPEED_RUST_INSIGHTS=1`` makes ``/api/insights`` try it first, and every
request it cannot answer -- an unknown repo scope, non-default PR-size caps, a
missing policy-lab artefact, a stale import -- falls back to
``server.app._insights_payload`` with a warning naming the reason.

The extension is not a dependency of the service: if ``msp_insights`` cannot
be imported, :func:`available` is false and the Python path is the whole
service. ``rust/msp-insights-py/build.sh`` builds and installs the module.

The court handle is cached per (store, tenant, calendar, tenants dir, service
root, file stamps), the same identity the Python analysis bundle uses, so an
ingest or a calendar edit loads a fresh court and nothing else changes.
"""

from __future__ import annotations

import logging
import os
import threading
from pathlib import Path

from analysis import rules

try:  # the extension is optional; a missing .so must not break the service
    import msp_insights as _extension
except Exception as _exc:  # noqa: BLE001 - report, never raise
    _extension = None
    _IMPORT_ERROR = f"{type(_exc).__name__}: {_exc}"
else:
    _IMPORT_ERROR = None

LOG = logging.getLogger("megaspeed.rust_compute")

FLAG = "MEGASPEED_RUST_INSIGHTS"
MAX_HANDLES = 4

_lock = threading.Lock()
_handles: dict[tuple, object] = {}


def available() -> bool:
    """Whether the extension is importable in this interpreter."""
    return _extension is not None


def import_error() -> str | None:
    """Why the extension is unavailable, when it is."""
    return _IMPORT_ERROR


def enabled() -> bool:
    """The opt-in flag; unset, empty, 0/false/off/no keep the Python path."""
    return os.environ.get(FLAG, "").strip().lower() not in {
        "", "0", "false", "off", "no",
    }


def _stamp(path) -> tuple[int, int] | None:
    """Cheap identity for a file: any rewrite (or touch) changes it."""
    try:
        st = Path(path).stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _fallback(reason: str) -> None:
    LOG.warning("rust insights: falling back to Python: %s", reason)


def _handle(store: str, tenant: str, calendar, data_dir, service_root):
    tenant_calendar = Path(data_dir) / tenant / "calendar.yaml"
    key = (
        store,
        tenant,
        str(calendar),
        str(data_dir),
        str(service_root),
        _stamp(store),
        _stamp(calendar),
        _stamp(tenant_calendar),
    )
    with _lock:
        hit = _handles.get(key)
    if hit is not None:
        return hit
    # Opening loads the court (~0.35 s) with the GIL released; a concurrent
    # miss may open twice and the loser is dropped. The handle itself is
    # Sync, so queries can run in parallel once it exists.
    handle = _extension.open(
        store,
        tenant,
        calendar=str(calendar),
        data_dir=str(data_dir),
        service_root=str(service_root),
    )
    with _lock:
        if len(_handles) >= MAX_HANDLES:
            _handles.clear()
        _handles[key] = handle
    return handle


def insights(*, days, level: str, tenant: str, path: Path, repo: str | None,
             caps: dict, calendar: Path, data_dir: Path,
             service_root: Path) -> dict | None:
    """The Rust body, or ``None`` when the caller must use the Python path.

    Every ``None`` is logged: a fallback is never silent. The body is returned
    as built by the port (tenant, repo, calendar_id, legend included).
    """
    if _extension is None:
        _fallback(f"the extension is not installed ({_IMPORT_ERROR})")
        return None
    if repo:
        _fallback(f"repo scope {repo!r} is not ported")
        return None
    defaults = rules.default_size_caps()
    if caps != defaults:
        _fallback(f"PR-size caps {caps!r} are not the v1 defaults {defaults!r}")
        return None
    try:
        handle = _handle(
            str(path), tenant, calendar, data_dir, service_root,
        )
        return handle.insights(days, level)
    except Exception as exc:  # noqa: BLE001 - any refusal is a fallback
        _fallback(f"the extension refused: {exc}")
        return None
