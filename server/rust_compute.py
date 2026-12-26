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

import contextlib
import contextvars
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

#: The service's effective calendar/tenants paths, set once by the app so the
#: digests can call the batched metrics without importing the app.
_CONFIG: dict[str, object] = {
    "calendar": None,
    "data_dir": None,
    "service_root": None,
}


def configure(*, calendar, data_dir, service_root) -> None:
    """Point the wrapper at the service's calendar and tenants directories."""
    _CONFIG.update(
        calendar=calendar, data_dir=data_dir, service_root=service_root
    )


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


def _micros(value) -> int:
    """A naive-UTC datetime (the store's convention) or an integer as micros."""
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    from datetime import datetime, timedelta

    # total_seconds() already carries the microseconds; adding .microsecond
    # again would move a snapshot-edged window by up to a second.
    return (value - datetime(1970, 1, 1)) // timedelta(microseconds=1)


def _identity(store: str, tenant: str, calendar, data_dir, service_root) -> tuple:
    """The (store, calendar) version a cached handle or adapter belongs to."""
    tenant_calendar = Path(data_dir) / tenant / "calendar.yaml"
    return (
        store,
        tenant,
        str(calendar),
        str(data_dir),
        str(service_root),
        _stamp(store),
        _stamp(calendar),
        _stamp(tenant_calendar),
    )


def _handle(store: str, tenant: str, calendar, data_dir, service_root):
    key = _identity(store, tenant, calendar, data_dir, service_root)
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


def blocking_graph(*, tenant: str, path: Path, window=None, days=None,
                   level: str = "queue", repo: str | None = None,
                   calendar=None, data_dir=None,
                   service_root=None) -> dict | None:
    """analysis.ballcourt.blocking_graph, or ``None`` when Python must run it."""
    if not enabled():
        return None
    if _extension is None:
        _fallback(f"the extension is not installed ({_IMPORT_ERROR})")
        return None
    calendar = calendar or _CONFIG["calendar"]
    data_dir = data_dir or _CONFIG["data_dir"]
    service_root = service_root or _CONFIG["service_root"]
    if calendar is None or data_dir is None or service_root is None:
        _fallback("the service paths are not configured for the blocking graph")
        return None
    try:
        handle = _handle(
            str(path), tenant, calendar, data_dir, service_root,
        )
        window_us = None if window is None else (_micros(window[0]), _micros(window[1]))
        return handle.blocking_graph(window_us, days, level, repo)
    except ValueError:
        raise
    except Exception as exc:  # noqa: BLE001 - any other refusal is a fallback
        _fallback(f"the blocking graph call refused: {exc}")
        return None


def court_adapter(*, tenant: str, path: Path, window, repo: str | None = None,
                  calendar=None, data_dir=None,
                  service_root=None):
    """A `ballcourt.BallCourt` built from the extension's columns, or ``None``.

    The policy lab reads a court object; this adapter presents the same one
    from the extension's columns (see :mod:`server.rust_court`), so the lab
    stops reading the DuckDB-backed court. Any refusal returns ``None`` and the
    caller keeps the Python court.
    """
    if not enabled():
        return None
    if _extension is None:
        _fallback(f"the extension is not installed ({_IMPORT_ERROR})")
        return None
    calendar = calendar or _CONFIG["calendar"]
    data_dir = data_dir or _CONFIG["data_dir"]
    service_root = service_root or _CONFIG["service_root"]
    if calendar is None or data_dir is None or service_root is None:
        _fallback("the service paths are not configured for the court adapter")
        return None
    try:
        from server import rust_court

        handle = _handle(
            str(path), tenant, calendar, data_dir, service_root,
        )
        return rust_court.build(handle, window, repo)
    except Exception as exc:  # noqa: BLE001 - any refusal is a fallback
        _fallback(f"the court adapter refused: {exc}")
        return None


def sprints(*, tenant: str, path: Path, window=None, days=None,
            repo: str | None = None, calendar=None, data_dir=None,
            service_root=None) -> dict | None:
    """analysis.jira.sprints: the sprint lens (bands, scope, carry-over,
    at-risk).

    One call builds the membership/outcome facts and the bands the portfolio
    reads too, so `/api/sprints` and the sprint detail pages no longer run the
    lens in Python. A missing extension, the flag off, or any refusal returns
    ``None`` and logs.
    """
    if not enabled():
        return None
    if _extension is None:
        _fallback(f"the extension is not installed ({_IMPORT_ERROR})")
        return None
    calendar = calendar or _CONFIG["calendar"]
    data_dir = data_dir or _CONFIG["data_dir"]
    service_root = service_root or _CONFIG["service_root"]
    if calendar is None or data_dir is None or service_root is None:
        _fallback("the service paths are not configured for the sprint lens")
        return None
    try:
        handle = _handle(
            str(path), tenant, calendar, data_dir, service_root,
        )
        window_us = None if window is None else (_micros(window[0]), _micros(window[1]))
        return handle.sprints(window_us, days, repo)
    except ValueError:
        # An unknown repo is the argument the Python also refuses.
        raise
    except Exception as exc:  # noqa: BLE001 - any other refusal is a fallback
        _fallback(f"the sprint lens call refused: {exc}")
        return None


_QUERY_SESSION: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "megaspeed_query_session", default=None,
)


@contextlib.contextmanager
def query_session(tenant: str, path, metrics=()):
    """One query document's session: its batches, keyed by window.

    A document's metrics share one substrate and one sample build, so the
    session holds the batch the first metric asked for and the rest reuse it.
    ``metrics`` is the document's own list, so a single-metric document does not
    pay for the others. Outside a session (tests, the flag off, another caller)
    the hook answers ``None`` and the Python emitters run.
    """
    token = _QUERY_SESSION.set({
        "tenant": str(tenant),
        "path": str(path),
        "metrics": tuple(metrics),
        "batches": {},
        "failed": False,
    })
    try:
        yield
    finally:
        _QUERY_SESSION.reset(token)


_inputs_lock = threading.Lock()
_store_inputs: dict[tuple, object] = {}


def store_inputs(*, tenant: str, path: Path, calendar=None, data_dir=None,
                 service_root=None):
    """The read surface's court/Jira adapters, or ``None`` for the bundle path.

    Cached per store version exactly like the handle: the object graphs are
    the same ones ``_analysis_bundle`` keeps, so a new key reuses them.
    """
    if not enabled():
        return None
    if _extension is None:
        _fallback(f"the extension is not installed ({_IMPORT_ERROR})")
        return None
    calendar = calendar or _CONFIG["calendar"]
    data_dir = data_dir or _CONFIG["data_dir"]
    service_root = service_root or _CONFIG["service_root"]
    if calendar is None or data_dir is None or service_root is None:
        _fallback("the service paths are not configured for the store adapters")
        return None
    key = _identity(str(path), tenant, calendar, data_dir, service_root)
    with _inputs_lock:
        hit = _store_inputs.get(key)
    if hit is not None:
        return hit
    try:
        from server import rust_tickets

        handle = _handle(str(path), tenant, calendar, data_dir, service_root)
        adapted = rust_tickets.build(handle)
    except Exception as exc:  # noqa: BLE001 - any refusal is a fallback
        _fallback(f"the store adapters refused: {exc}")
        return None
    with _inputs_lock:
        if len(_store_inputs) >= MAX_HANDLES:
            _store_inputs.clear()
        _store_inputs[key] = adapted
    return adapted


def done_keys(*, tenant: str, path: Path, calendar=None, data_dir=None,
              service_root=None) -> list[str] | None:
    """`analysis.jira.done_keys` from the extension, or ``None``.

    The story keys that reached their done boundary: the hygiene digest needs
    them from the ticket layer, and the extension already has it for the
    batched blocks — so the route does not build the Python layer to ask.
    """
    if not enabled():
        return None
    if _extension is None:
        _fallback(f"the extension is not installed ({_IMPORT_ERROR})")
        return None
    calendar = calendar or _CONFIG["calendar"]
    data_dir = data_dir or _CONFIG["data_dir"]
    service_root = service_root or _CONFIG["service_root"]
    if calendar is None or data_dir is None or service_root is None:
        _fallback("the service paths are not configured for the done keys")
        return None
    try:
        handle = _handle(str(path), tenant, calendar, data_dir, service_root)
        return handle.done_keys()
    except Exception as exc:  # noqa: BLE001 - any refusal is a fallback
        _fallback(f"the done keys refused: {exc}")
        return None


def query_context(*, tenant: str, path: Path, calendar=None, data_dir=None,
                  service_root=None) -> dict | None:
    """The snapshot and the store floor from the handle, or ``None``.

    A sample-only query needs no DuckDB bundle: validation wants the snapshot
    and an all-time label wants the earliest instant. Both come from the
    extension's own court, so the cold request pays one court, not two.
    """
    if not enabled():
        return None
    if _extension is None:
        _fallback(f"the extension is not installed ({_IMPORT_ERROR})")
        return None
    calendar = calendar or _CONFIG["calendar"]
    data_dir = data_dir or _CONFIG["data_dir"]
    service_root = service_root or _CONFIG["service_root"]
    if calendar is None or data_dir is None or service_root is None:
        _fallback("the service paths are not configured for the query context")
        return None
    try:
        handle = _handle(str(path), tenant, calendar, data_dir, service_root)
        info = handle.calendar_info()
        return {
            "snapshot": int(handle.snapshot),
            "floor": handle.store_floor(),
            "calendar": bool(info.get("available")),
        }
    except Exception as exc:  # noqa: BLE001 - any refusal is a fallback
        _fallback(f"the query context refused: {exc}")
        return None


def query_samples(metrics, window) -> dict | None:
    """analysis.query_facts' sample batch from the extension, or ``None``.

    ``(metrics, window) -> {metric: {samples, available, reason}}``; the batch
    is fetched once per window in the current :func:`query_session`, so a
    multi-metric document uses one substrate (analysis.query_facts installs
    this as its ``SAMPLE_SOURCE``).
    """
    session = _QUERY_SESSION.get()
    if session is None or session["failed"]:
        return None
    key = (_micros(window[0]), _micros(window[1]))
    hit = session["batches"].get(key)
    if hit is not None:
        return hit
    if not enabled():
        return None
    if _extension is None:
        _fallback(f"the extension is not installed ({_IMPORT_ERROR})")
        session["failed"] = True
        return None
    calendar = _CONFIG["calendar"]
    data_dir = _CONFIG["data_dir"]
    service_root = _CONFIG["service_root"]
    if calendar is None or data_dir is None or service_root is None:
        _fallback("the service paths are not configured for the query samples")
        session["failed"] = True
        return None
    try:
        handle = _handle(
            session["path"], session["tenant"], calendar, data_dir, service_root,
        )
        wanted = [metric for metric in metrics if not session["metrics"]
                  or metric in session["metrics"]]
        if not wanted:
            return None
        batch = handle.query_samples(wanted, key, None, None)
    except Exception as exc:  # noqa: BLE001 - any refusal is a fallback
        _fallback(f"the query samples refused: {exc}")
        session["failed"] = True
        return None
    session["batches"][key] = batch
    return batch


def sprint_portfolio(*, tenant: str, path: Path, window=None, days=None,
                     repo: str | None = None, bands_in_window: bool = False,
                     calendar=None, data_dir=None,
                     service_root=None) -> dict | None:
    """analysis.jira.sprints' per-sprint facts + the sprint portfolio.

    One call builds the sprint membership/outcome over every story and the
    cycle median/p85 of the PRs opened in each sprint's own band, so
    `/api/digest/sprints` does not run the lens and two trends in Python. A
    missing extension, the flag off, or any refusal returns ``None`` and logs.
    """
    if not enabled():
        return None
    if _extension is None:
        _fallback(f"the extension is not installed ({_IMPORT_ERROR})")
        return None
    calendar = calendar or _CONFIG["calendar"]
    data_dir = data_dir or _CONFIG["data_dir"]
    service_root = service_root or _CONFIG["service_root"]
    if calendar is None or data_dir is None or service_root is None:
        _fallback("the service paths are not configured for the sprint portfolio")
        return None
    try:
        handle = _handle(
            str(path), tenant, calendar, data_dir, service_root,
        )
        window_us = None if window is None else (_micros(window[0]), _micros(window[1]))
        return handle.sprint_portfolio(
            window_us, days, repo, bands_in_window,
        )
    except ValueError:
        # An unknown repo is the argument the Python also refuses.
        raise
    except Exception as exc:  # noqa: BLE001 - any other refusal is a fallback
        _fallback(f"the sprint portfolio call refused: {exc}")
        return None


def delivery(*, tenant: str, path: Path, window=None, days=None,
             repo: str | None = None, person: str | None = None,
             direction: str = "owes", page: bool = False, calendar=None,
             data_dir=None, service_root=None) -> dict | None:
    """analysis.ballcourt.delivery_list, or ``None`` when Python must run it.

    ``page=True`` returns `/api/delivery`'s whole body: the list plus the
    ticket layer's ``done_open``, the per-row open-thread counts and the
    calendar/repo identity. The route reads that and never builds the Python
    bundle, which is what made a cold request load two courts. ``page=False``
    stays the bare list (the semantic comparison with `delivery_list`).

    An unaddressable person is a ``LookupError`` here: the wrapper falls back so
    the Python path raises the 404 with its own body. A missing extension, the
    flag off, or any other refusal returns ``None`` and logs.
    """
    if not enabled():
        return None
    if _extension is None:
        _fallback(f"the extension is not installed ({_IMPORT_ERROR})")
        return None
    calendar = calendar or _CONFIG["calendar"]
    data_dir = data_dir or _CONFIG["data_dir"]
    service_root = service_root or _CONFIG["service_root"]
    if calendar is None or data_dir is None or service_root is None:
        _fallback("the service paths are not configured for the delivery list")
        return None
    try:
        handle = _handle(
            str(path), tenant, calendar, data_dir, service_root,
        )
        window_us = None if window is None else (_micros(window[0]), _micros(window[1]))
        return handle.delivery(
            window_us, days, repo, person, direction, page,
        )
    except LookupError:
        _fallback("the delivery page does not know the person")
        return None
    except ValueError:
        # The arguments the Python also refuses (an unknown repo): the route
        # owns the 400/404, so this is not a silent fallback.
        raise
    except Exception as exc:  # noqa: BLE001 - any other refusal is a fallback
        _fallback(f"the delivery call refused: {exc}")
        return None


def aging(*, tenant: str, path: Path, window=None, days=None,
          kind: str = "story", stage: str | None = None, only: str = "all",
          limit: int | None = None, mode: str | None = None,
          repo: str | None = None, calendar=None, data_dir=None,
          service_root=None) -> dict | None:
    """analysis.aging.payload, or ``None`` when Python must run it.

    The handle keeps every story's cycle, so a Jira-only request does not
    rebuild the derivation the Python memoises on the story. A missing
    extension, the flag off, or any refusal returns ``None`` and logs.
    """
    if not enabled():
        return None
    if _extension is None:
        _fallback(f"the extension is not installed ({_IMPORT_ERROR})")
        return None
    calendar = calendar or _CONFIG["calendar"]
    data_dir = data_dir or _CONFIG["data_dir"]
    service_root = service_root or _CONFIG["service_root"]
    if calendar is None or data_dir is None or service_root is None:
        _fallback("the service paths are not configured for the aging payload")
        return None
    try:
        handle = _handle(
            str(path), tenant, calendar, data_dir, service_root,
        )
        window_us = None if window is None else (_micros(window[0]), _micros(window[1]))
        return handle.aging(
            window_us, days, kind, stage, only, limit, mode, repo,
        )
    except ValueError:
        # An unknown kind/stage/repo: the Python raises the same ValueError and
        # the route maps it to a 400, so re-raise instead of falling back.
        raise
    except Exception as exc:  # noqa: BLE001 - any other refusal is a fallback
        _fallback(f"the aging call refused: {exc}")
        return None


def queues(*, tenant: str, path: Path, window=None, days=None,
           level: str = "person", bucket_hours=None, repo: str | None = None,
           calendar=None, data_dir=None, service_root=None) -> dict | None:
    """analysis.ballcourt.queue_series, or ``None`` when Python must run it.

    One substrate for the response-time table's pending-at-close set; the
    scoped court is reused for `repo`. A missing extension, the flag off, or
    any refusal returns ``None`` and logs.
    """
    if not enabled():
        return None
    if _extension is None:
        _fallback(f"the extension is not installed ({_IMPORT_ERROR})")
        return None
    calendar = calendar or _CONFIG["calendar"]
    data_dir = data_dir or _CONFIG["data_dir"]
    service_root = service_root or _CONFIG["service_root"]
    if calendar is None or data_dir is None or service_root is None:
        _fallback("the service paths are not configured for the queues")
        return None
    try:
        handle = _handle(
            str(path), tenant, calendar, data_dir, service_root,
        )
        window_us = None if window is None else (_micros(window[0]), _micros(window[1]))
        return handle.queues(window_us, days, level, bucket_hours, repo)
    except Exception as exc:  # noqa: BLE001 - any refusal is a fallback
        _fallback(f"the queues call refused: {exc}")
        return None


def stability(*, tenant: str, path: Path, window=None, days=None,
              bucket: str = "week", repo: str | None = None,
              calendar=None, data_dir=None, service_root=None) -> dict | None:
    """The stability strip, or ``None`` when the Python path must run.

    One call, one substrate: the weekly (or sprint) series, the Theil–Sen
    slopes, Little's Law against the Kaplan–Meier median, and the in-flight
    dead count when Little's Law reports dead WIP. A missing extension, the
    flag off, or any refusal returns ``None`` and logs.
    """
    if not enabled():
        return None
    if _extension is None:
        _fallback(f"the extension is not installed ({_IMPORT_ERROR})")
        return None
    calendar = calendar or _CONFIG["calendar"]
    data_dir = data_dir or _CONFIG["data_dir"]
    service_root = service_root or _CONFIG["service_root"]
    if calendar is None or data_dir is None or service_root is None:
        _fallback("the service paths are not configured for stability")
        return None
    try:
        handle = _handle(
            str(path), tenant, calendar, data_dir, service_root,
        )
        window_us = None if window is None else (_micros(window[0]), _micros(window[1]))
        return handle.stability(window_us, days, bucket, repo)
    except Exception as exc:  # noqa: BLE001 - any refusal is a fallback
        _fallback(f"the stability call refused: {exc}")
        return None


def metrics(*, names, tenant: str, path: Path, window=None, days=None,
            repo: str | None = None, caps: dict | None = None,
            calendar=None, data_dir=None, service_root=None) -> dict | None:
    """A batched set of ported metric blocks over one window, or ``None``.

    One extension call builds one substrate for every requested metric (the
    digests' current/previous windows each get one call). A missing extension,
    an unported name or any refusal returns ``None`` and logs, so the caller
    runs the Python metrics exactly as before.
    """
    if not enabled():
        return None
    if _extension is None:
        _fallback(f"the extension is not installed ({_IMPORT_ERROR})")
        return None
    calendar = calendar or _CONFIG["calendar"]
    data_dir = data_dir or _CONFIG["data_dir"]
    service_root = service_root or _CONFIG["service_root"]
    if calendar is None or data_dir is None or service_root is None:
        _fallback("the service paths are not configured for the batched metrics")
        return None
    caps = caps or {}
    commits = caps.get("commits", rules.SIZE_COMMIT_CAP)
    lines = caps.get("lines", rules.SIZE_LINE_CAP)
    try:
        handle = _handle(
            str(path), tenant, calendar, data_dir, service_root,
        )
        window_us = None if window is None else (_micros(window[0]), _micros(window[1]))
        return handle.metrics(list(names), window_us, days, repo, (commits, lines))
    except Exception as exc:  # noqa: BLE001 - any refusal is a fallback
        _fallback(f"the batched metrics refused: {exc}")
        return None


def insights(*, days, level: str, tenant: str, path: Path, repo: str | None,
             caps: dict, calendar: Path, data_dir: Path,
             service_root: Path) -> dict | None:
    """The Rust body, or ``None`` when the caller must use the Python path.

    Repo scope and PR-size caps are ported, so the only fallbacks left are a
    missing extension and a refused request (a missing policy-lab artefact, a
    store the port cannot open). An unknown repo is a ``ValueError`` with the
    same message ``_repo_param`` raises, so the route still answers 400.

    Every ``None`` is logged: a fallback is never silent.
    """
    if _extension is None:
        _fallback(f"the extension is not installed ({_IMPORT_ERROR})")
        return None
    caps = caps or {}
    commits = caps.get("commits", rules.SIZE_COMMIT_CAP)
    lines = caps.get("lines", rules.SIZE_LINE_CAP)
    try:
        handle = _handle(
            str(path), tenant, calendar, data_dir, service_root,
        )
        if repo:
            known = list(handle.repos)
            if repo not in known:
                listing = ", ".join(known) or "(none in this store)"
                raise ValueError(
                    f"unknown repo {repo}: repo must be one of {listing}"
                )
        return handle.insights(days, level, repo, (commits, lines))
    except ValueError:
        raise
    except Exception as exc:  # noqa: BLE001 - any refusal is a fallback
        _fallback(f"the extension refused: {exc}")
        return None
