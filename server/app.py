"""megaspeed local dev server.

Read-only over the pseudonymised store, with one deliberate exception: the
team's own **annotations** (prd/61) are first-party metadata the team types in,
so the server may write — and only write — an ``annotations`` row. There is no
write path into the event log, no credential, and no import of anything under
``ingest/`` except the schema guard's read helpers. If the UI cannot leak raw
text, it cannot leak raw text by accident.

**Tenants** (prd/12): one dataset per ``<tenants-dir>/<tenant>.duckdb``. The
list is the directory itself (no registry file to drift), and every read
endpoint takes an optional ``?tenant=<name>`` that selects the store; without
it the first tenant (or ``MEGASPEED_TENANT``/``MEGASPEED_DB``) is used. An
unknown name is a clean 404 that lists the real ones — never a fallback to
another dataset, because silently answering about the wrong environment is the
one failure this whole feature exists to prevent.

    GET  /api/meta                      build identity: version / tag / sha (prd/32)
    GET  /api/tenants                   datasets + per-tenant health
    GET  /api/health?tenant=            store status + provenance summary
    GET  /api/events?from=&to=&repo=&actor=&ticket=&activity=&pr_id=
                     &limit=&offset=&order=&tenant=   pseudonymised event log
    GET  /api/events/counts?granularity=&…&tenant=      histogram + window totals
    GET  /api/objects?type=&repo=&pr_id=&actor=&ticket=&limit=&offset=&tenant=
                                                        PR / COMMIT / TICKET / … objects
    GET  /api/ticket/{key}?tenant=            one ticket's full cycle (prd/25):
                                              story + segments + PRs + sprints
                                              + worklogs + events + prose answer
    GET  /api/epic/{key}?tenant=              one epic in one payload (prd/84):
                                              its children's boundaries, points,
                                              PR summaries, sprints and links
    GET  /api/epics?tenant=                   the epic portfolio (prd/84 §4.1):
                                              one row per EPIC, no per-row calls
    GET  /api/sprint/{id}?tenant=             one sprint as a commitment (prd/85):
                                              member rows, at-risk, carry-over,
                                              history bars and the forecast
                                              (or its refusal, verbatim)
    GET  /api/digest/{overview,flow,epics,epic/{key},sprint/{id},ticket/{key},
                     people,reviews,worklog,hygiene}?days&tenant=
                                              the tool-facing digests (prd/95):
                                              one ≤ 4 KB envelope per question
    GET  /api/query/catalog?section=&name=&tenant=
                                        the prd/96 registry projection (describe)
    POST /api/query?tenant=              one closed aggregate/series document
                                        over the cached bundle (prd/96 phase 1)
    GET  /api/blocking?level=&days=&repo=&tenant=   wait-hours handover graph (prd/05)
    GET  /api/queues?level=&days=&repo=&tenant=     per-person WIP / throughput series
    GET  /api/delivery?days=&repo=&tenant=          triage list: blocked / oldest waiting
    GET  /api/aging?tenant=&days=&repo=&kind=&stage=&only=&limit=
                                        in-flight age vs the team's own p50/p85/p95
                                        and the ranked chase list (prd/59)
    GET  /api/insights?level=&days=&repo=&tenant=   ranked "change this" rules (prd/17)
    GET  /api/verdict?tenant=&days=&repo=           the one constraint, its holders,
                                        and the exploit/elevate ladder (prd/58)
    GET  /api/pr-size?tenant=&size_commits=&size_lines=
                                        PR-size distributions + caps (prd/39)
    GET  /api/sprints?days=&tenant=     sprint lens (prd/26 P6): bands, scope
                                        (in/out of a sprint) and carry-over
    GET  /api/trend?tenant=&metric=…&bucket=&days=&repo=
                                        one headline metric as a time series,
                                        bucketed by week or sprint (prd/50),
                                        with annotations, spans and stability (prd/61)
    GET  /api/trend/compare?tenant=&metric=&split=&bucket=&days=&repo=
                                        item-level before/after around one date,
                                        with a bootstrap CI and an outcome (prd/61)
    GET  /api/annotations?tenant=&repo=  the team's dated policy changes (prd/61)
    POST /api/annotations                record one (kind is a closed vocabulary;
                                        the optional note is first-party metadata)
    DELETE /api/annotations/{id}         remove one
    GET  /api/simulate?days=&scenario=&repo=&tenant= policy lab: calibrated model,
                                              validation gate + one scenario (prd/23)
    GET  /api/calendar?tenant=          effective business-hours calendar (prd/19)
    GET  /ws                            harness websocket (hello/changed/eval)
    POST /api/eval        {code, timeout}          local-only + harness token
    POST /api/screenshot  {selector, out, timeout} local-only + harness token
    GET  /                              app/ (vanilla JS + canvas, no build)

Every query parameter is either honoured or rejected with a 400 that lists the
valid ones — a filter is never silently ignored (BUG-13). Malformed bodies are
400 JSON, never a traceback (BUG-08). A store that an ingest run is writing is
a retryable 503 with no path / PID / username in it (BUG-07).

The paged endpoints echo the dataset they answered from in ``X-Tenant`` (next to
``X-Total-Count``), so a client can prove which store a row came from.
"""

from __future__ import annotations

import asyncio
import base64
import collections
import contextlib
import hashlib
import json
import math
import os
import re
import secrets
import stat
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.gzip import GZipMiddleware

REPO_ROOT = Path(__file__).resolve().parent.parent
APP_DIR = Path(os.environ.get("MEGASPEED_APP_DIR", REPO_ROOT / "app")).resolve()

# The store MEGASPEED_DB names is the *default tenant*: its directory is the
# tenant directory and its stem is the preferred tenant name. With no env at
# all, the default is the first ``data/*.duckdb`` by name.
_ENV_DB = os.environ.get("MEGASPEED_DB")
DB_PATH = Path(_ENV_DB or (REPO_ROOT / "data" / "megaspeed.duckdb")).resolve()
TENANTS_DIR = Path(os.environ.get("MEGASPEED_TENANTS_DIR", DB_PATH.parent)).resolve()
DEFAULT_TENANT = (
    os.environ.get("MEGASPEED_TENANT") or (DB_PATH.stem if _ENV_DB else "")
).strip()

# The one extra query parameter every read endpoint accepts (prd/12).
TENANT_PARAM = "tenant"

# The committed default business-hours calendar (prd/19). A tenant extends it in
# ``<tenants-dir>/<tenant>/calendar.yaml``. No default file means wall-clock
# hours, which is what every endpoint used before the calendar existed.
CALENDAR_CONFIG = Path(
    os.environ.get("MEGASPEED_CALENDAR_CONFIG", REPO_ROOT / "config" / "calendar.default.yaml")
).expanduser()

# Screenshots may only ever be written *inside* this directory (BUG-08).
SHOT_DIR = Path(
    os.environ.get("MEGASPEED_SHOT_DIR", Path(tempfile.gettempdir()) / "megaspeed-shots")
).expanduser().resolve()

# --------------------------------------------------------------------------- #
# harness bridge security (SEC-2)
# --------------------------------------------------------------------------- #
# ``/api/eval`` runs arbitrary JS in whatever browser is attached and
# ``/api/screenshot`` writes a file, so the bridge is *not* part of the read-only
# product surface. Three independent gates:
#
#   1. transport: only a *direct loopback* request may drive it — loopback peer,
#      loopback ``Host``, no proxy/forwarding header. A request that arrived
#      through nginx is refused even when it carries a valid token.
#   2. a shared secret: ``MEGASPEED_HARNESS_TOKEN``, or a token published to
#      ``MEGASPEED_HARNESS_TOKEN_FILE`` (default ``<tenants-dir>/.harness-token``,
#      mode 0600) so a local ``curl`` can read it. Give each server its own
#      token file to run several at once; a file that already holds a token is
#      adopted, not overwritten, so a throwaway server cannot clobber the live
#      one's. Without the secret, a cross-site page in the operator's browser
#      could still POST to ``127.0.0.1`` (CORS blocks reading the answer, not
#      running the request).
#   3. the websocket only delivers eval frames to, and only accepts answers
#      from, *trusted* clients: the token, or the same-origin UI page on
#      loopback. Everyone else is a notification-only client (hello/changed),
#      so a cross-site or remote websocket can neither receive an eval nor spoof
#      its result.
#
# The UI keeps working unchanged: it opens ``/ws`` from the same origin, which
# is trusted when the page itself was served over loopback (the harness
# browser's case) and notification-only otherwise.
HARNESS_TOKEN_ENV = "MEGASPEED_HARNESS_TOKEN"
HARNESS_TOKEN_FILE_ENV = "MEGASPEED_HARNESS_TOKEN_FILE"
HARNESS_ORIGINS_ENV = "MEGASPEED_WS_ORIGINS"
TOKEN_HEADER = "x-megaspeed-token"
LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}
PROXY_HEADERS = ("x-forwarded-for", "x-real-ip", "forwarded", "x-forwarded-host")

_auto_token: str | None = None
_auto_token_lock = threading.Lock()

# How long a read waits for an ingest run to release the DuckDB write lock.
STORE_RETRY_ATTEMPTS = max(1, int(os.environ.get("MEGASPEED_STORE_RETRIES", "5")))
STORE_RETRY_DELAY = max(0.0, float(os.environ.get("MEGASPEED_STORE_RETRY_DELAY", "0.12")))

sys.path.insert(0, str(REPO_ROOT))
from analysis import ballcourt as analyse  # noqa: E402  (read-only projections)
from analysis import advice as advice_crosscheck  # noqa: E402  (prd/43 §1)
from analysis import aging as aging_view  # noqa: E402  (prd/59 aging WIP)
from analysis import annotations as annotation_view  # noqa: E402  (prd/61)
from analysis import before_after as before_after_view  # noqa: E402  (prd/61)
from analysis import calendar as workcal  # noqa: E402  (prd/19 business hours)
from analysis import forecast as forecast_view  # noqa: E402  (prd/60 forecast)
from analysis import jira as jira_analysis  # noqa: E402  (prd/21 sprints)
from analysis import query_facts as query_facts  # noqa: E402  (prd/96 entity rows/values)
from analysis import rules as insights_rules  # noqa: E402  (prd/17 suggestions)
from analysis import simulation as policy_lab  # noqa: E402  (prd/23 policy lab)
from analysis import stability as stability_view  # noqa: E402  (prd/61)
from analysis import tickets as ticket_view  # noqa: E402  (prd/25 ticket detail)
from analysis import trend as trend_view  # noqa: E402  (prd/50 time series)
from analysis import verdict as verdict_view  # noqa: E402  (prd/58 the verdict)
from ingest import store as pstore  # noqa: E402  (read helpers + schema guard only)
from ingest import taxonomy  # noqa: E402  (closed vocabularies, read-only)
from server import digest as digest_view  # noqa: E402  (prd/95 tool digests)
from server import query as query  # noqa: E402  (filters, paging, aggregation)
from server import query_layer as query_layer  # noqa: E402  (prd/96 query protocol)
from server import rust_compute  # noqa: E402  (prd/73: optional Rust insights)
from server import rust_court  # noqa: E402  (prd/96: the sample-only court stub)
rust_compute.configure(
    calendar=CALENDAR_CONFIG, data_dir=TENANTS_DIR, service_root=REPO_ROOT,
)
# prd/96: the query layer's sample emitters come from the extension when it is
# available; a document asks for its metrics and one substrate builds them.
query_facts.SAMPLE_SOURCE = rust_compute.query_samples
from server import tenants as tenantreg  # noqa: E402  (tenant = data/<name>.duckdb)
from server import version as build  # noqa: E402  (prd/32: tag + short SHA)
from server import what_next as what_next_view  # noqa: E402  (prd/98 the brief)
from server.harness import BrowserBridge  # noqa: E402

bridge = BrowserBridge()

LOG = os.environ.get("MEGASPEED_QUIET", "") not in ("1", "true")

# Reconstructing the interval timeline is cheap (one pass over the log) but the
# three analysis views ask for it on every page switch, so keep the last build
# for the current (tenant, store version). The same entry also carries the Jira
# layer, threads, bots and PR sizes (``_AnalysisBundle``) so a new ticket key or
# a second endpoint never rebuilds them. Read-only; a store change or a tenant
# switch invalidates it.
_analysis_lock = threading.Lock()
_analysis_cache: tuple[tuple, object] | None = None


class StoreBusy(RuntimeError):
    """The DuckDB file is locked by a writer (an ingest run). Retryable."""


LOCK_HINTS = (
    "could not set lock",
    "conflicting lock",
    "lock on file",
    "being used by another process",
)


def _is_lock_error(exc: Exception) -> bool:
    text = str(exc).lower()
    return any(hint in text for hint in LOCK_HINTS)


@contextlib.contextmanager
def store_conn(path: Path | None = None):
    """One short-lived read-only DuckDB connection per request.

    DuckDB allows many readers *or* one writer, so an ingest run makes every
    read fail with "Could not set lock". A run is seconds long for fixtures and
    minutes for a corpus, so the read path retries briefly and then hands the
    caller a :class:`StoreBusy` (a clean, retryable 503) instead of DuckDB's raw
    message — which names the store path, the PID and the OS user.
    """
    target = Path(path) if path is not None else DB_PATH
    if not target.exists():
        raise FileNotFoundError(target.name)
    con = None
    for attempt in range(STORE_RETRY_ATTEMPTS):
        try:
            con = pstore.connect(target, read_only=True)
            break
        except Exception as exc:  # noqa: BLE001
            if not _is_lock_error(exc):
                raise
            if attempt + 1 >= STORE_RETRY_ATTEMPTS:
                raise StoreBusy("store is locked by a writer") from None
            time.sleep(STORE_RETRY_DELAY * (attempt + 1))
    try:
        yield con
    finally:
        if con is not None:
            con.close()


def _missing_store() -> JSONResponse:
    # The directory name, not the absolute path: an error body is not the place
    # to publish the server's home directory (BUG-07 / BUG-08).
    return JSONResponse(
        status_code=503,
        content={
            "ok": False,
            "error": f"no tenant stores in {TENANTS_DIR.name}/",
            "hint": "run: python3 -m ingest --fixture --n 50 (writes data/megaspeed.duckdb), "
                    "or drop a store in as data/<tenant>.duckdb",
        },
    )


def _store_error(exc: Exception) -> JSONResponse:
    if isinstance(exc, FileNotFoundError):
        return _missing_store()
    if isinstance(exc, StoreBusy):
        return JSONResponse(
            status_code=503,
            content={
                "ok": False,
                "error": "the store is being written right now (ingest in progress)",
                "retryable": True,
                "retry_after_ms": 600,
                "hint": "retry in a moment; reads resume when the ingest run finishes",
            },
            headers={"Retry-After": "1"},
        )
    if LOG:
        print(f"megaspeed: store read failed: {type(exc).__name__}: {exc}", file=sys.stderr)
    return JSONResponse(
        status_code=503,
        content={"ok": False, "error": "store read failed", "reason": type(exc).__name__},
    )


def _bad_request(message: str, **extra) -> JSONResponse:
    return JSONResponse(status_code=400, content={"ok": False, "error": message, **extra})


def _unknown_params(request: Request, valid: tuple[str, ...]) -> JSONResponse | None:
    """Reject query parameters the endpoint does not implement (BUG-13)."""
    unknown = sorted(set(request.query_params) - set(valid))
    if not unknown:
        return None
    return _bad_request(
        f"unknown query parameter(s): {', '.join(unknown)}",
        valid=sorted(valid),
        hint="every parameter is either honoured or rejected; nothing is silently ignored",
    )


def _int_param(request: Request, name: str, default=None, minimum: int = 0,
               maximum: int | None = None) -> int | None:
    raw = request.query_params.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be an integer") from None
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    if maximum is not None and value > maximum:
        raise ValueError(f"{name} must be <= {maximum}")
    return value


def _days_param(request: Request, *, default=None):
    """The one ``days`` rule, for every route that takes a window.

    A window is a span, so ``days=0`` is a point in time rather than a cohort.
    It used to be three answers to one question: an empty window on
    ``/api/digest/overview`` ("only 0 completed stories"), the store's whole
    history on ``/api/sprints`` (136 bands back to 2022), and a 400 on
    ``/api/digest/what-next``. Zero is refused here, once, with the same rule
    and words every route uses; omit ``days`` for all time, or use
    ``/api/query``'s ``point`` shape for a snapshot.
    """
    return _num_param(request, "days", default=default, minimum=1, maximum=3650)


def _num_param(request: Request, name: str, default=None, minimum: float | None = None,
               maximum: float | None = None) -> float | None:
    raw = request.query_params.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be a number") from None
    if not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number")
    if minimum is not None and value < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    if maximum is not None and value > maximum:
        raise ValueError(f"{name} must be <= {maximum}")
    return value


def _bool_param(request: Request, name: str, default: bool = False) -> bool:
    """A boolean query parameter: true/false (1/0 accepted), never guessed."""
    raw = request.query_params.get(name)
    if raw is None or raw == "":
        return default
    value = raw.strip().lower()
    if value in ("true", "1"):
        return True
    if value in ("false", "0"):
        return False
    raise ValueError(f"{name} must be true or false")


@contextlib.asynccontextmanager
async def lifespan(_app: FastAPI):
    task = asyncio.create_task(_watch_store())
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


app = FastAPI(title="megaspeed", version=build.VERSION_INFO["version"], lifespan=lifespan)

# The UI is served by this same server, and the eval/screenshot bridge is driven
# with curl (no Origin header), so nothing legitimate needs a wildcard. Only a
# browser tab on localhost/loopback may make a cross-origin call (BUG-08).
app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r"^https?://(localhost|127\.0\.0\.1|\[::1\])(:\d+)?$",
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["content-type"],
    max_age=600,
)

# Responses are JSON (insights is 22.4 MB at 5,240 PRs, a full event page
# 35.2 MB), so gzip is the cheapest win in the product: 22.4 MB → 1.1 MB (5%)
# and 35.2 MB → 2.0 MB, with no API change. Level 6 is the measured setting
# (level 9 buys ~1% for several times the CPU on this payload). ``minimum_size``
# keeps the small replies (health, calendar, a 1 KB ticket row) uncompressed,
# and Starlette's middleware leaves non-HTTP scopes (``/ws``) untouched.
# Added after CORS so it wraps it and compresses the error/preflight bodies too.
app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=6)


@app.exception_handler(Exception)
async def _unhandled(request: Request, exc: Exception):
    """A bug is a JSON 500, never a bare 'Internal Server Error' (BUG-08)."""
    if LOG:
        print(f"megaspeed: unhandled {type(exc).__name__}: {exc}", file=sys.stderr)
    return JSONResponse(
        status_code=500, content={"ok": False, "error": "internal error", "reason": type(exc).__name__}
    )


# --------------------------------------------------------------------------- #
# tenants (prd/12): which store answers this request
# --------------------------------------------------------------------------- #
class UnknownTenant(LookupError):
    """The request named a tenant that is not a store in the tenant directory."""


def _tenant_paths() -> dict[str, Path]:
    """Every tenant, derived from the directory (no registry file to drift)."""
    return tenantreg.discover(TENANTS_DIR)


def _tenant_default(paths: dict[str, Path]) -> str | None:
    return tenantreg.default_name(paths, DEFAULT_TENANT)


def _tenant_of(request: Request) -> tuple[str, Path]:
    """The (name, store) this request reads.

    ``?tenant=`` names one explicitly; otherwise the default tenant answers. A
    name that is not a store in the directory raises :class:`UnknownTenant` —
    the caller turns that into a 404 rather than quietly reading another
    dataset, because answering about the wrong environment is exactly the
    mistake tenants exist to prevent.
    """
    paths = _tenant_paths()
    raw = request.query_params.get(TENANT_PARAM)
    if raw is None or raw == "":
        name = _tenant_default(paths)
        if name is None:
            raise UnknownTenant("")
        return name, paths[name]
    if raw not in paths:
        raise UnknownTenant(raw)
    return raw, paths[raw]


def _tenant_error(name: str) -> JSONResponse:
    """404 for an unknown tenant; 503 when there are no tenants at all."""
    if not name:
        return _missing_store()
    return JSONResponse(
        status_code=404,
        content={
            "ok": False,
            "error": f"unknown tenant {name!r}",
            "valid": sorted(_tenant_paths()),
            "hint": "a tenant is one store: data/<tenant>.duckdb",
        },
    )


def _params(*groups: tuple[str, ...]) -> tuple[str, ...]:
    """An endpoint's own parameters plus the tenant selector."""
    out: list[str] = []
    for group in groups:
        out.extend(group)
    return (*out, TENANT_PARAM)


def _file_stamp(path: Path):
    """Cheap identity for a store file: any rewrite (or touch) changes it."""
    try:
        st = Path(path).stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


# prd/61: the one write path is an annotation. DuckDB's file mtime can be coarse
# (a small row may land inside the same ns tick), so a successful write also
# bumps this in-process stamp. The rows live in the store, so there is no
# separate annotations cache or mtime key: every trend/compare cache key that
# includes the store stamp invalidates naturally, exactly like an ingest run.
_store_stamp_bump: dict[str, int] = {}
_store_stamp_lock = threading.Lock()
# DuckDB allows one writer; serialize the annotation writes so two clicks
# cannot race each other into a lock error.
_annotation_write_lock = threading.Lock()


def _store_stamp(path: Path):
    with _store_stamp_lock:
        bump = _store_stamp_bump.get(str(path), 0)
    return (_file_stamp(path), bump)


def _bump_store_stamp(path: Path) -> None:
    with _store_stamp_lock:
        key = str(path)
        _store_stamp_bump[key] = _store_stamp_bump.get(key, 0) + 1


class StoreReadOnly(RuntimeError):
    """The tenant store (or its directory) is not writable — a mirror install."""


@contextlib.contextmanager
def store_write_conn(path: Path):
    """One short-lived **read-write** connection for a first-party write.

    The only writer is the annotations endpoint (prd/61). A mirror install (a
    read-only file, or a read-only directory for DuckDB's WAL) gets a clean
    :class:`StoreReadOnly` — it still *reads* annotations. The caller owns the
    transaction, so a failure leaves no partial row.
    """
    target = Path(path)
    if not target.exists():
        raise FileNotFoundError(target.name)
    if not os.access(target, os.W_OK) or not os.access(target.parent, os.W_OK):
        raise StoreReadOnly("the store is not writable (mirror install)")
    con = None
    for attempt in range(STORE_RETRY_ATTEMPTS):
        try:
            con = pstore.connect(target)
            break
        except Exception as exc:  # noqa: BLE001
            if not _is_lock_error(exc):
                raise
            if attempt + 1 >= STORE_RETRY_ATTEMPTS:
                raise StoreBusy("store is locked by a writer") from None
            time.sleep(STORE_RETRY_DELAY * (attempt + 1))
    try:
        # A store created before prd/61 has no annotations table; the additive
        # migration is the schema file itself.
        pstore.ensure_schema(con)
        yield con
    finally:
        if con is not None:
            con.close()


# Per-tenant health is recomputed only when the file changes; a busy store is
# never cached, so its row recovers as soon as the ingest run finishes.
_health_lock = threading.Lock()
_health_cache: dict[str, tuple] = {}


def _tenant_health(path: Path) -> dict:
    stamp = _file_stamp(path)
    with _health_lock:
        hit = _health_cache.get(str(path))
    if hit is not None and hit[0] == stamp:
        return hit[1]
    try:
        with store_conn(path) as con:
            summary = pstore.summary(con)
        payload = {
            "ok": True,
            "events": summary["events"],
            "prs": summary["prs"],
            "commits": summary["commits"],
            "source": summary["source"],
            "as_of": summary["as_of"],
            "first_ts": summary["first_ts"],
            "last_ts": summary["last_ts"],
            # prd/63 F27: a combined tenant's per-source runs, so Sources can
            # break the dataset down instead of naming only the latest source.
            "runs": summary.get("runs") or [],
        }
    except StoreBusy:
        return {"ok": False, "error": "the store is being written right now", "retryable": True}
    except FileNotFoundError:
        return {"ok": False, "error": "the store file is gone"}
    except Exception as exc:  # noqa: BLE001 - one bad store must not hide the rest
        if LOG:
            print(f"megaspeed: tenant probe failed: {type(exc).__name__}", file=sys.stderr)
        return {"ok": False, "error": "store read failed", "reason": type(exc).__name__}
    with _health_lock:
        _health_cache[str(path)] = (stamp, payload)
    return payload


# --------------------------------------------------------------------------- #
# read API
# --------------------------------------------------------------------------- #
@app.get("/api/tenants")
def tenants(request: Request):
    """Every dataset this server can read, with its health (prd/12).

    ``default`` is the tenant that answers a request without ``?tenant=`` — the
    UI uses it when nothing is remembered. Each entry carries enough to label a
    switcher row honestly (PRs, events, source) without opening a second
    connection per page.
    """
    unknown = _unknown_params(request, ())
    if unknown is not None:
        return unknown
    paths = _tenant_paths()
    default = _tenant_default(paths)
    rows = []
    for name, path in paths.items():
        entry = {"name": name, "default": name == default, "store": str(path)}
        entry.update(_tenant_health(path))
        rows.append(entry)
    return {"ok": True, "default": default, "count": len(rows), "tenants": rows}


@app.get("/api/meta")
def meta(request: Request):
    """The build identity (prd/32): which tag + commit produced this server.

    ``version`` is the full ``git describe`` answer (``v0.9.0-3-g88f72bb``, or
    just the SHA before the first release tag), ``tag``/``sha`` are that string
    split for a UI that wants to render ``v0.9.0 · 88f72bb``, and
    ``build_time`` is when the build was made (HEAD commit / VERSION file),
    not when the process started. A store-less server still answers: the
    version is a code identity, not tenant data.
    """
    # prd/63 F14: every other endpoint takes `?tenant=`; refusing it here meant
    # the build identity could not be asked for beside a named dataset. The
    # answer is tenant-independent, but the named tenant is validated (a typo
    # is a 404, never a silent default) and echoed for the caller.
    unknown = _unknown_params(request, _params(()))
    if unknown is not None:
        return unknown
    name = None
    raw = request.query_params.get(TENANT_PARAM)
    if raw:
        try:
            name, _path = _tenant_of(request)
        except UnknownTenant as exc:
            return _tenant_error(exc.args[0])
    return {"ok": True, **build.VERSION_INFO, "tenant": name}


@app.get("/api/health")
def health(request: Request):
    unknown = _unknown_params(request, _params(()))
    if unknown is not None:
        return unknown
    try:
        tenant, path = _tenant_of(request)
    except UnknownTenant as exc:
        return _tenant_error(exc.args[0])
    try:
        with store_conn(path) as con:
            summary = pstore.summary(con)
            # concepts.md §2: the UI must not offer a bot as a person scope.
            # One small PERSON read, not a full analysis build.
            bots = insights_rules.load_bots(con)
    except Exception as exc:  # noqa: BLE001
        return _store_error(exc)
    return {
        "ok": True,
        "tenant": tenant,
        "store": str(path),
        "app": "megaspeed",
        "version": app.version,
        "browsers": bridge.clients,
        # of which this many may receive/answer eval frames (SEC-2)
        "harness_browsers": bridge.trusted,
        "calendar": _calendar_brief(tenant),
        "bots": sorted(bots),
        **summary,
    }


@app.get("/api/calendar")
def calendar(request: Request):
    """The effective business-hours calendar for a tenant (prd/19).

    Shows exactly what the analysis is using — timezone, working window,
    per-person overrides, resolved holidays, vacations — and where it came from,
    so a surprising number can be traced to a config line instead of guessed at.
    ``hours_mode`` is ``business`` when a calendar applies, ``wall-clock`` when
    the default file is missing or broken.
    """
    unknown = _unknown_params(request, _params(()))
    if unknown is not None:
        return unknown
    try:
        tenant, _path = _tenant_of(request)
    except UnknownTenant as exc:
        return _tenant_error(exc.args[0])
    calendar_obj, error = _calendar_for(tenant)
    if calendar_obj is None:
        return {
            "ok": False,
            "tenant": tenant,
            "hours_mode": "wall-clock",
            "error": error or f"no calendar config at {CALENDAR_CONFIG.name}",
            "sources": [str(CALENDAR_CONFIG)],
        }
    return {"ok": True, "tenant": tenant, **calendar_obj.summary()}


@app.get("/api/events")
def events(request: Request):
    """A page of the event log.

    ``limit``/``offset`` page it (GAP-04); ``X-Total-Count`` says how many rows
    match so a client never has to download them to count them. Filters are
    real: ``repo``, ``actor``, ``activity``, ``ticket`` and ``pr_id`` are
    applied in SQL, and anything not listed is a 400 (BUG-13).

    QA 2026-12-22: the page was unbounded by default and accepted
    ``limit=200000``, so a bare GET answered with the whole log (85 895 rows,
    ~26 MB on the live store) — a size no browser or model turn should carry.
    ``limit`` now defaults to one page and refuses more than ``EVENT_MAX_ROWS``;
    the true total is still in ``X-Total-Count``, so paging is the way to the
    whole log and counting never needs it.
    """
    unknown = _unknown_params(request, _params(query.EVENT_PARAMS))
    if unknown is not None:
        return unknown
    try:
        start, end = query.parse_range(
            request.query_params.get("from"), request.query_params.get("to")
        )
        limit = _int_param(
            request, "limit", default=query.EVENT_PAGE_ROWS,
            minimum=1, maximum=query.EVENT_MAX_ROWS,
        )
        offset = _int_param(request, "offset", default=0, minimum=0, maximum=1_000_000_000)
        pr_id = _int_param(request, "pr_id", default=None, minimum=0)
    except ValueError as exc:
        return _bad_request(str(exc), valid=sorted(_params(query.EVENT_PARAMS)))
    activity = request.query_params.get("activity") or None
    if activity is not None and activity not in taxonomy.ACTIVITIES:
        return _bad_request(
            f"activity {activity!r} is outside the closed vocabulary",
            valid=sorted(taxonomy.ACTIVITIES),
        )
    order = (request.query_params.get("order") or "asc").lower()
    if order not in ("asc", "desc"):
        return _bad_request("order must be 'asc' or 'desc'", valid=["asc", "desc"])
    try:
        tenant, path = _tenant_of(request)
    except UnknownTenant as exc:
        return _tenant_error(exc.args[0])
    try:
        with store_conn(path) as con:
            rows, total = query.list_events(
                con, start, end, limit, offset or 0, order,
                repo=request.query_params.get("repo") or None,
                actor=request.query_params.get("actor") or None,
                activity=activity,
                pr_id=pr_id,
                ticket=request.query_params.get("ticket") or None,
            )
    except Exception as exc:  # noqa: BLE001
        return _store_error(exc)
    return JSONResponse(
        rows,
        headers={
            "X-Total-Count": str(total),
            "X-Limit": str(limit or total),
            "X-Offset": str(offset or 0),
            "X-Tenant": tenant,
        },
    )


@app.get("/api/events/counts")
def event_counts(request: Request):
    """Per-bucket event counts plus window totals — no per-event rows (GAP-04)."""
    unknown = _unknown_params(request, _params(query.COUNT_PARAMS))
    if unknown is not None:
        return unknown
    try:
        start, end = query.parse_range(
            request.query_params.get("from"), request.query_params.get("to")
        )
        pr_id = _int_param(request, "pr_id", default=None, minimum=0)
    except ValueError as exc:
        return _bad_request(str(exc), valid=sorted(_params(query.COUNT_PARAMS)))
    activity = request.query_params.get("activity") or None
    if activity is not None and activity not in taxonomy.ACTIVITIES:
        return _bad_request(
            f"activity {activity!r} is outside the closed vocabulary",
            valid=sorted(taxonomy.ACTIVITIES),
        )
    try:
        tenant, path = _tenant_of(request)
    except UnknownTenant as exc:
        return _tenant_error(exc.args[0])
    try:
        with store_conn(path) as con:
            counts = query.event_counts(
                con, start, end,
                request.query_params.get("granularity") or "day",
                repo=request.query_params.get("repo") or None,
                actor=request.query_params.get("actor") or None,
                activity=activity,
                pr_id=pr_id,
                ticket=request.query_params.get("ticket") or None,
            )
    except ValueError as exc:
        return _bad_request(str(exc), valid=sorted(query.GRANULARITIES))
    except Exception as exc:  # noqa: BLE001
        return _store_error(exc)
    return {**counts, "tenant": tenant}


@app.get("/api/objects")
def objects(request: Request):
    """A page of the object table; filterable by type/repo/pr_id/actor/ticket."""
    unknown = _unknown_params(request, _params(query.OBJECT_PARAMS))
    if unknown is not None:
        return unknown
    object_type = request.query_params.get("type") or None
    if object_type is not None and object_type not in taxonomy.OBJECT_TYPES:
        return _bad_request(
            f"type {object_type!r} is outside the closed vocabulary",
            valid=sorted(taxonomy.OBJECT_TYPES),
        )
    try:
        pr_id = _int_param(request, "pr_id", default=None, minimum=0)
        limit = _int_param(request, "limit", default=None, minimum=1, maximum=200_000)
        offset = _int_param(request, "offset", default=0, minimum=0, maximum=1_000_000_000)
    except ValueError as exc:
        return _bad_request(str(exc), valid=sorted(_params(query.OBJECT_PARAMS)))
    try:
        tenant, path = _tenant_of(request)
    except UnknownTenant as exc:
        return _tenant_error(exc.args[0])
    try:
        with store_conn(path) as con:
            rows, total = query.list_objects(
                con,
                object_type=object_type,
                repo=request.query_params.get("repo") or None,
                pr_id=pr_id,
                actor=request.query_params.get("actor") or None,
                ticket=request.query_params.get("ticket") or None,
                limit=limit,
                offset=offset or 0,
            )
    except Exception as exc:  # noqa: BLE001
        return _store_error(exc)
    return JSONResponse(
        rows,
        headers={
            "X-Total-Count": str(total),
            "X-Limit": str(limit or total),
            "X-Offset": str(offset or 0),
            "X-Tenant": tenant,
        },
    )


# A ticket key as the store writes it (``DEL-167``). The endpoint accepts the
# object-id forms too, but a path segment is never a query, so validating the
# shape keeps a stray ``/api/ticket/../../x`` from reading as a lookup.
TICKET_KEY_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,9}-\d{1,6}$")


@app.get("/api/ticket/{key}")
def ticket_detail(key: str, request: Request):
    """One ticket's whole cycle (prd/25): the question a PR row cannot answer.

    The payload joins the STORY object, its segments (eight, or nine when the
    workflow has a prd/29 verification stage) with the boundary timestamps, its
    PRs (joined on ``PR.ticket_keys``) with review rounds / ``push_class`` /
    censoring, its sprint memberships, its worklogs and its events — plus a
    one-sentence ``answer`` that either says where the time went or names the
    boundary the store is missing. A key the store has never seen is a 404; a
    story without PRs (or a PR without a story) is a real, partially measured
    ticket and says which half is missing.

    The answer is cached per ``(tenant, store + calendar version, key)`` — the
    same invalidation as the ballcourt cache — and the Jira layer it is built
    from is cached once per store version (``_analysis_bundle``), not rebuilt
    per key: a new key used to cost 300–418 ms of ``load_jira`` at 4,000
    stories.
    """
    unknown = _unknown_params(request, _params(()))
    if unknown is not None:
        return unknown
    wanted = ticket_view.normalize_key(key)
    if not TICKET_KEY_RE.match(wanted):
        return _bad_request(
            f"ticket key {key!r} is not shaped like PROJ-123",
            valid=["a key such as DEL-167 (the STORY:/TICKET: prefixes are accepted too)"],
        )
    try:
        tenant, path = _tenant_of(request)
    except UnknownTenant as exc:
        return _tenant_error(exc.args[0])
    try:
        with _store_inputs(tenant, path) as inputs:
            payload = _ticket_payload(inputs, tenant, path, wanted)
    except Exception as exc:  # noqa: BLE001
        return _store_error(exc)
    if payload is None:
        return JSONResponse(
            status_code=404,
            content={
                "ok": False,
                "error": f"unknown ticket {wanted}",
                "tenant": tenant,
                "hint": "a ticket is a STORY object or a PR.ticket_keys entry; "
                        "this key appears in neither in this dataset",
            },
        )
    return JSONResponse(payload, headers={"X-Tenant": tenant})


# One ticket payload is a pure read of (store version, calendar version, key):
# ``tickets.ticket`` is 0.3–4.4 ms, but the Jira layer it needs was ~410 ms to
# rebuild at 4,000 stories — and that layer is per *store*, not per key. The
# payload cache is now a thin wrapper over the shared analysis bundle; the
# expensive part is built once per store version and every key reuses it.
# Bounded like the simulation cache; a store or calendar change makes the old
# entries unreachable, so they age out by size.
_ticket_lock = threading.Lock()
_ticket_cache: dict[tuple, dict | None] = {}
TICKET_CACHE_SIZE = 256


class _BundleInputs:
    """The bundle behind the read surface (the fallback, or the flag off)."""

    __slots__ = ("_bundle", "_con")

    #: this court is the DuckDB reconstruction, not the extension's columns
    adapted = False

    def __init__(self, bundle, con) -> None:
        self._bundle = bundle
        self._con = con

    @property
    def court(self):
        return self._bundle.court

    @property
    def jira(self):
        return self._bundle.jira(self._con)

    @property
    def threads(self):
        return self._bundle.threads(self._con)

    @property
    def open_threads(self):
        # `ticket_view.ticket` filters the closed ones itself; the bundle has
        # the whole list already built.
        return self.threads

    @property
    def sizes(self):
        return self._bundle.sizes(self._con)

    @property
    def bots(self):
        return self._bundle.bots(self._con)

    @property
    def gaps(self):
        # `store_gaps` reads the stories' targets, links and owner split; the
        # bundle has the whole layer already.
        return self.jira

    def benchmarks(self):
        return self._bundle.benchmarks(self._con)

    @property
    def epic_actors(self):
        return _epic_actors(self._con)


@contextlib.contextmanager
def _store_inputs(tenant: str, path: Path):
    """The read surface's court/Jira layer: the adapters, else the bundle.

    Both expose ``court``, ``jira``, ``threads``, ``open_threads``, ``sizes``,
    ``benchmarks()`` and ``epic_actors``; the analysis views cannot tell them
    apart. The adapter path opens no DuckDB connection at all once it is
    cached: that is the point — the bundle is what the cold request stops
    paying.
    """
    adapted = rust_compute.store_inputs(tenant=tenant, path=path)
    if adapted is not None:
        yield adapted
        return
    with store_conn(path) as con:
        yield _BundleInputs(_analysis_bundle(con, tenant, path), con)


def _ticket_payload(inputs, tenant: str, path: Path, key: str) -> dict | None:
    """One ticket's payload (``None`` when the key is unknown), cached by version."""
    cache_key = (tenant, _file_stamp(path), _calendar_key(tenant), key)
    with _ticket_lock:
        if cache_key in _ticket_cache:
            return _ticket_cache[cache_key]
    payload = ticket_view.ticket(
        inputs.court, inputs.jira, key, threads=inputs.open_threads,
        benchmarks=inputs.benchmarks(),
    )
    if payload is not None:
        payload["tenant"] = tenant
        # prd/44 DES-5: the ticket's business-hour segments name their calendar.
        payload["calendar_id"] = inputs.court.calendar_id
    with _ticket_lock:
        if len(_ticket_cache) >= TICKET_CACHE_SIZE:
            _ticket_cache.clear()
        _ticket_cache[cache_key] = payload
    return payload


# --------------------------------------------------------------------------- #
# the epic page (prd/84): one payload, no per-child fan-out
# --------------------------------------------------------------------------- #
# The ticket route answers an epic with a stub, and the page used to pay one
# ``/api/ticket`` per child for the child rows. One payload for the whole epic
# is cached per ``(tenant, store + calendar version, key)`` exactly like
# ``_ticket_payload`` — it is a pure read of the same shared analysis bundle, and
# a store or calendar change makes every entry unreachable. The index has the
# same shape of cache but one entry (it is the whole portfolio).
_epic_lock = threading.Lock()
_epic_cache: dict[tuple, dict | None] = {}
EPIC_CACHE_SIZE = 128
_epics_lock = threading.Lock()
_epics_cache: dict[str, dict] = {}
_epic_activity_lock = threading.Lock()
_epic_activity_cache: dict[str, dict] = {}


def _epic_actors(con) -> dict[str, str]:
    """``EPIC:<object_id>`` -> the object's ``actor`` (the epic's owner).

    The analysis layer's epic dict carries the target window and the prd/86
    split but not the object's ``actor`` — the owner chip needs it, and one
    census read is cheaper than threading it through ``jira.load`` (prd/84 §7b:
    the page labels the fact instead of calling the reporter an assignee).
    """
    return {
        str(object_id): actor
        for object_id, actor in con.execute(
            "SELECT object_id, actor FROM objects"
            " WHERE object_type = 'EPIC' AND actor IS NOT NULL"
        ).fetchall()
    }


def _epic_payload(inputs, tenant: str, path: Path, key: str) -> dict | None:
    """One epic's payload (``None`` when neither an EPIC nor a child names it)."""
    cache_key = (tenant, _file_stamp(path), _calendar_key(tenant), key)
    with _epic_lock:
        if cache_key in _epic_cache:
            return _epic_cache[cache_key]
    payload = ticket_view.epic(
        inputs.court, inputs.jira, key, benchmarks=inputs.benchmarks(),
        actors=inputs.epic_actors,
    )
    if payload is not None:
        payload["tenant"] = tenant
        # prd/44 DES-5: the epic's business-hour ages name their calendar.
        payload["calendar_id"] = inputs.court.calendar_id
    with _epic_lock:
        if len(_epic_cache) >= EPIC_CACHE_SIZE:
            _epic_cache.clear()
        _epic_cache[cache_key] = payload
    return payload


def _epics_payload(inputs, tenant: str, path: Path) -> dict:
    """The portfolio index, cached per store version (it is the whole census)."""
    cache_key = f"{tenant}|{_file_stamp(path)}|{_calendar_key(tenant)}"
    with _epics_lock:
        hit = _epics_cache.get(cache_key)
    if hit is not None:
        return hit
    payload = ticket_view.epics_index(
        inputs.court, inputs.jira, benchmarks=inputs.benchmarks(),
        actors=inputs.epic_actors,
    )
    payload["tenant"] = tenant
    payload["calendar_id"] = inputs.court.calendar_id
    with _epics_lock:
        _epics_cache.clear()
        _epics_cache[cache_key] = payload
    return payload


def _epic_activity(inputs, tenant: str, path: Path) -> dict:
    """Epic key -> its activity instants, cached per store version (UI-18).

    The portfolio's window is "activity inside it" — an epic, child-story or
    child-PR event — which is a property of the whole store, not of a
    timeframe. Compute it once per store version so switching 1w → 4w → 1q is
    one comparison per epic, not a fresh event walk. The population is the
    store's own ``ticket_keys`` join (``Story.prs``), the same one the ticket
    and timeline views read; nothing is inferred from a key's shape.
    """
    cache_key = f"{tenant}|{_file_stamp(path)}"
    with _epic_activity_lock:
        hit = _epic_activity_cache.get(cache_key)
    if hit is not None:
        return hit
    data = inputs.jira
    activity: dict[str, list] = {}

    def add(key: str, instants) -> None:
        bucket = activity.setdefault(key, [])
        bucket.extend(ts for ts in instants if ts is not None)

    for key, epic in (data.epic_objects or {}).items():
        add(key, (event.get("_ts") for event in epic.get("events") or []))
    for story in data.stories:
        epic_key = (story.epic_key or "").strip()
        if not epic_key:
            continue
        add(epic_key, (event.get("_ts") for event in story.events))
        for state in story.prs:
            add(epic_key, (event.get("_ts")
                           for event in (getattr(state, "events", ()) or ())))
    with _epic_activity_lock:
        _epic_activity_cache.clear()
        _epic_activity_cache[cache_key] = activity
    return activity


def epic_window(payload: dict, activity: dict, window) -> dict:
    """The portfolio restricted to epics with activity inside ``window``.

    UI-18/UI-21: the same rule the timeline lanes apply — an epic is *in* when
    at least one of its own, its children's or their PRs' events falls inside
    the window. ``count`` is what the table draws, ``hidden`` is the number of
    epics with no activity in the window, so the page can say "N epics with no
    activity in this window hidden" instead of showing an all-time list under a
    one-week range chip. ``tf=All`` never reaches this function.
    """
    start, end = window
    rows = [
        row for row in payload.get("rows") or []
        if any(start <= ts <= end for ts in activity.get(row.get("key"), ()))
    ]
    total = len(payload.get("rows") or [])
    return {
        **payload,
        "rows": rows,
        "count": len(rows),
        "total": total,
        "hidden": total - len(rows),
        "window": {"start": pstore.iso(start), "end": pstore.iso(end)},
    }


@app.get("/api/epic/{key}")
def epic_detail(key: str, request: Request):
    """One epic as a whole (prd/84): its children's boundaries, PRs and sprints.

    The answer to "why is this epic not finished" without the 17-call fan-out:
    one payload, one cached bundle, the same envelope as ``/api/ticket``. An
    epic key that is really a story has no epic payload and is a 404 that says
    so — an epic page is never rendered from a story.
    """
    unknown = _unknown_params(request, _params(()))
    if unknown is not None:
        return unknown
    wanted = ticket_view.normalize_key(key)
    if not TICKET_KEY_RE.match(wanted):
        return _bad_request(
            f"epic key {key!r} is not shaped like PROJ-123",
            valid=["a key such as DEL-167 (the STORY:/TICKET: prefixes are accepted too)"],
        )
    try:
        tenant, path = _tenant_of(request)
    except UnknownTenant as exc:
        return _tenant_error(exc.args[0])
    try:
        with _store_inputs(tenant, path) as inputs:
            payload = _epic_payload(inputs, tenant, path, wanted)
    except Exception as exc:  # noqa: BLE001
        return _store_error(exc)
    if payload is None:
        return JSONResponse(
            status_code=404,
            content={
                "ok": False,
                "error": f"unknown epic {wanted}",
                "tenant": tenant,
                "hint": "an epic is an EPIC object, or a key that child stories "
                        "name as their epic; this key is neither in this dataset",
            },
        )
    return JSONResponse(payload, headers={"X-Tenant": tenant})


@app.get("/api/epics")
def epics_index(request: Request):
    """The epic portfolio (prd/84 §4.1): one row per EPIC, no per-row fan-out.

    ``key · state · created · closed · owner · stories done/total · points
    done/total · oldest current wait``, sorted by the client (the default is
    open points × oldest wait). Built from the EPIC object census plus the story
    cycles the benchmark bundle has already computed, so a warm store costs one
    grouping over the in-memory layer. Every field is computed; nothing here is
    omitted for cost.

    UI-18 (2026-11-30 QA §2/§3): ``?days=N`` restricts the table to epics with
    activity (a story or PR event on the epic or one of its children) inside
    the last N days. The payload then carries ``count`` (rows drawn),
    ``total`` (the census) and ``hidden`` (epics with no activity in the
    window), so the page can state the hidden count. Without ``days`` the
    answer is the whole census — the ``All`` timeframe.
    """
    unknown = _unknown_params(request, _params(("days",)))
    if unknown is not None:
        return unknown
    try:
        days = _days_param(request)
    except ValueError as exc:
        return _bad_request(str(exc), valid=list(_params(("days",))))
    try:
        tenant, path = _tenant_of(request)
    except UnknownTenant as exc:
        return _tenant_error(exc.args[0])
    try:
        with _store_inputs(tenant, path) as inputs:
            payload = _epics_payload(inputs, tenant, path)
            if days:
                activity = _epic_activity(inputs, tenant, path)
                window = analyse.window_from_events(inputs.court, _days(days))
                payload = epic_window(payload, activity, window)
    except Exception as exc:  # noqa: BLE001
        return _store_error(exc)
    return JSONResponse(payload, headers={"X-Tenant": tenant})


# --------------------------------------------------------------------------- #
# the sprint surface (prd/85): one payload per sprint, forecast included
# --------------------------------------------------------------------------- #
# The sprint page asked ``/api/sprints`` for the band, one ``/api/ticket`` per
# member (41 today) for the rows and ``/api/forecast`` for the tile: 43 requests
# for one screen, and three chances for the numbers to disagree. This payload is
# the band, the rows, prd/52's at-risk list, the carry-over lists, the history
# bars and the forecast — assembled from the **same** analysis bundle and cached
# per ``(tenant, store + calendar version, sprint)`` exactly like the epic page.
_sprint_lock = threading.Lock()
# (tenant, store + calendar version, address) -> (payload, resolved)
_sprint_cache: dict[tuple, tuple[dict | None, dict]] = {}
SPRINT_CACHE_SIZE = 128


def _sprint_payload(inputs, tenant: str, path: Path,
                    wanted: str) -> tuple[dict | None, dict]:
    """One sprint's surface and the address it resolved to (prd/85, prd/99 §2).

    ``wanted`` is any sprint address: the store's id, an ``S352`` label, a
    ``352`` number, or ``active``/``next``/``previous``/``latest``. Resolution
    happens here, against the sprint lens' own bands, so the label and the id
    reach the same payload and the response can echo ``resolved``.
    """
    cache_key = (tenant, _file_stamp(path), _calendar_key(tenant), wanted)
    with _sprint_lock:
        if cache_key in _sprint_cache:
            return _sprint_cache[cache_key]
    court = inputs.court
    jira = inputs.jira
    window = insights_rules.window_for(court, None, jira)
    lens = rust_compute.sprints(window=window, tenant=tenant, path=path)
    if lens is None:
        lens = jira_analysis.sprints(court, jira, window)
    resolved = digest_view.resolve_sprint_address(
        wanted, lens.get("sprints") or [], court.snapshot,
    )
    payload = ticket_view.sprint_detail(
        court, jira, resolved["id"], benchmarks=inputs.benchmarks(),
        window=window,
    )
    if payload is not None:
        sid = payload["sprint"]["sprint_id"]
        payload["tenant"] = tenant
        payload["calendar_id"] = court.calendar_id
        # prd/85 §5: the tile is the forecast endpoint's own answer — fetched,
        # or its refusal sentence verbatim. Never a percentage, never a target.
        # A band can exist for a membership whose SPRINT object the store never
        # kept (prd/68 F-02); `resolve_request` then has no target to resolve,
        # and the honest answer is that sentence, not a 503.
        try:
            forecast = _forecast_answer(
                inputs, tenant, path, days=None, repo=None,
                target=f"sprint:{sid}", n=None, by=None,
                horizon_weeks=forecast_view.DEFAULT_HORIZON_WEEKS,
            )
        except ValueError as exc:
            forecast = {
                "available": False,
                "forecast": None,
                "delegate": None,
                "assess": {"available": False, "reasons": []},
                "note": (
                    "this store has no SPRINT object for this id, so the "
                    f"forecast has no scope to forecast ({exc})"
                ),
                "request": {"n": None, "target": f"sprint:{sid}"},
            }
        payload["forecast"] = forecast
        # the history strip's mark for the sprint on screen is this answer, not
        # the cheap at-start rule; the others keep the at-start rule (prd/85 §9).
        # Which sentence is *the* answer follows the endpoint's own branch order:
        # a refusal prints its first reason, a delegated target its reason.
        reasons = (forecast.get("assess") or {}).get("reasons") or []
        delegate = forecast.get("delegate") or {}
        if forecast.get("available") is False and not forecast.get("forecast"):
            first = reasons[0] if reasons else {}
            sentence = first.get("sentence") or forecast.get("note")
        elif delegate and not forecast.get("forecast"):
            sentence = delegate.get("reason") or forecast.get("note")
        else:
            sentence = None
        refused = sentence is not None
        for row in (payload.get("history") or {}).get("all") or []:
            if row.get("sprint_id") == sid:
                row["forecast_checked"] = True
                row["forecast_available"] = not refused
                row["forecast_refusal"] = sentence
    with _sprint_lock:
        if len(_sprint_cache) >= SPRINT_CACHE_SIZE:
            _sprint_cache.clear()
        _sprint_cache[cache_key] = (payload, resolved)
    return payload, resolved


@app.get("/api/sprint/{sprint_id}")
def sprint_surface(sprint_id: str, request: Request):
    """One sprint as a commitment (prd/85): scope, burn, risk, carry-over.

    ``sprint_id`` is any sprint address (prd/99 §2): the numeric id, an ``S352``
    label, a ``352`` number, or ``active``/``next``/``previous``/``latest``. The
    answer is the sprint lens' own band plus one row per member story, prd/52's
    at-risk rows, the carry-over lists, the history bars and the forecast
    endpoint's own answer. An address the store does not hold is a 404 that says
    so; an ambiguous one is a 409 with its candidates; a malformed one is a 400.
    """
    unknown = _unknown_params(request, _params(()))
    if unknown is not None:
        return unknown
    wanted = str(sprint_id or "").strip().lower()
    try:
        tenant, path = _tenant_of(request)
    except UnknownTenant as exc:
        return _tenant_error(exc.args[0])
    try:
        with _store_inputs(tenant, path) as inputs:
            payload, resolved = _sprint_payload(inputs, tenant, path, wanted)
    except digest_view.SprintAddressError as exc:
        return JSONResponse(status_code=exc.status, content=exc.payload(tenant))
    except Exception as exc:  # noqa: BLE001
        return _store_error(exc)
    if payload is None:
        return JSONResponse(
            status_code=404,
            content={
                "ok": False,
                "error": (
                    "no sprint in flight" if wanted == "active"
                    else f"unknown sprint {wanted}"
                ),
                "tenant": tenant,
                "hint": "a sprint id is the store's own SPRINT object id; "
                        "`active` resolves the sprint in flight",
            },
        )
    payload = {**payload, "resolved": resolved}
    return JSONResponse(payload, headers={"X-Tenant": tenant})


# --------------------------------------------------------------------------- #
# the tool-facing digests (prd/95): /api/digest/* — internal, ≤ 4 KB each
# --------------------------------------------------------------------------- #
# One route per question the plugin's tools ask. They are *composition*: every
# number is read from the same cached bundle / analysis function the page for
# that question uses, then trimmed and ranked here (``server.digest``). The
# plugin is the only consumer for now, so this family is unversioned and may
# change; ``/api/digest/raw`` is deliberately not part of this unit — the plugin
# owns the raw escape hatch.
DIGEST_DAYS = ("days",)


def _digest_tenant(request: Request):
    try:
        tenant, path = _tenant_of(request)
    except UnknownTenant as exc:
        return None, None, _tenant_error(exc.args[0])
    return tenant, path, None


@app.get("/api/digest/overview")
def digest_overview(request: Request):
    """Q1/Q2: the one constraint, and the one lever to pull this week."""
    unknown = _unknown_params(request, _params(DIGEST_DAYS))
    if unknown is not None:
        return unknown
    try:
        days = _days_param(request)
    except ValueError as exc:
        return _bad_request(str(exc), valid=list(_params(DIGEST_DAYS)))
    tenant, path, error = _digest_tenant(request)
    if error is not None:
        return error
    try:
        with _store_inputs(tenant, path) as inputs:
            with store_conn(path) as con:
                verdict_payload = _verdict_payload(
                    inputs, con, tenant, path, days, None)
                insights = _insights_payload(
                    inputs, con, tenant, path, days, "team", None,
                    insights_rules.size_caps(None),
                )
            payload = digest_view.overview(
                tenant=tenant, court=inputs.court, verdict=verdict_payload,
                insights=insights, jira=inputs.jira, days=days,
            )
    except Exception as exc:  # noqa: BLE001
        return _store_error(exc)
    return JSONResponse(payload, headers={"X-Tenant": tenant})


@app.get("/api/digest/flow")
def digest_flow(request: Request):
    """Q3–Q6: cycle and tail, efficiency, the waiting split, the window delta.

    M-3: the default window is **28 days**, not all time. Q4 ("is efficiency
    improving?") and Q6 ("what changed?") are delta questions, and an all-time
    window has no equally long period before it — ``flow({})``, the bench's own
    call, could not answer either. Other tools keep their all-time default.
    """
    unknown = _unknown_params(request, _params(DIGEST_DAYS))
    if unknown is not None:
        return unknown
    try:
        days = _days_param(request)
    except ValueError as exc:
        return _bad_request(str(exc), valid=list(_params(DIGEST_DAYS)))
    tenant, path, error = _digest_tenant(request)
    if error is not None:
        return error
    # the effective window the digest reports and measures over
    effective = 28 if days is None else days
    try:
        with _store_inputs(tenant, path) as inputs:
            court = inputs.court
            jira = inputs.jira
            window = insights_rules.window_for(court, _days(effective), jira)
            span = (
                window[1] - window[0] if not days
                else timedelta(days=float(days))
            )
            previous = (window[0] - span, window[0])
            payload = digest_view.flow(
                tenant=tenant, court=court, jira=jira, window=window,
                previous_window=previous, days=effective, path=path,
            )
    except Exception as exc:  # noqa: BLE001
        return _store_error(exc)
    return JSONResponse(payload, headers={"X-Tenant": tenant})


@app.get("/api/digest/epics")
def digest_epics(request: Request):
    """Q10/Q11: the portfolio ranked by open points × oldest wait."""
    unknown = _unknown_params(request, _params(DIGEST_DAYS))
    if unknown is not None:
        return unknown
    try:
        days = _days_param(request)
    except ValueError as exc:
        return _bad_request(str(exc), valid=list(_params(DIGEST_DAYS)))
    tenant, path, error = _digest_tenant(request)
    if error is not None:
        return error
    try:
        with _store_inputs(tenant, path) as inputs:
            payload = _epics_payload(inputs, tenant, path)
            if days:
                activity = _epic_activity(inputs, tenant, path)
                window = analyse.window_from_events(inputs.court, _days(days))
                payload = epic_window(payload, activity, window)
            digest = digest_view.epics(
                tenant=tenant, court=inputs.court, payload=payload,
                jira=inputs.jira, days=days,
            )
    except Exception as exc:  # noqa: BLE001
        return _store_error(exc)
    return JSONResponse(digest, headers={"X-Tenant": tenant})


@app.get("/api/digest/epic/{key}")
def digest_epic(key: str, request: Request):
    """Q7–Q9/Q12: one epic's head, its stuck children and its segments."""
    unknown = _unknown_params(request, _params())
    if unknown is not None:
        return unknown
    wanted = ticket_view.normalize_key(key)
    if not TICKET_KEY_RE.match(wanted):
        return _bad_request(
            f"epic key {key!r} is not shaped like PROJ-123",
            valid=["a key such as DEL-167 (the STORY:/TICKET: prefixes are accepted too)"],
        )
    tenant, path, error = _digest_tenant(request)
    if error is not None:
        return error
    try:
        with _store_inputs(tenant, path) as inputs:
            payload = _epic_payload(inputs, tenant, path, wanted)
            if payload is None:
                # M-2: the key may be a story the store *does* hold. Answer the
                # entity the caller passed, with the route that serves it.
                other = _ticket_payload(inputs, tenant, path, wanted)
                if other is not None and str(other.get("kind") or "") == "story":
                    return _bad_request(
                        f"{wanted} is a story; use /api/digest/ticket/{wanted}",
                        valid=[f"/api/digest/ticket/{wanted}"],
                    )
                return JSONResponse(
                    status_code=404,
                    content={"ok": False, "error": f"unknown epic {wanted}",
                             "tenant": tenant},
                )
            digest = digest_view.epic(
                tenant=tenant, court=inputs.court, payload=payload,
                jira=inputs.jira, key=wanted,
            )
    except Exception as exc:  # noqa: BLE001
        return _store_error(exc)
    return JSONResponse(digest, headers={"X-Tenant": tenant})


@app.get("/api/digest/sprint/{sprint_id}")
def digest_sprint(sprint_id: str, request: Request):
    """Q13/Q14/Q16: the sprint head, at-risk top N, carry counts and the forecast.

    Accepts the same sprint addresses as ``/api/sprint/{address}`` (prd/99 §2).
    """
    unknown = _unknown_params(request, _params())
    if unknown is not None:
        return unknown
    wanted = str(sprint_id or "").strip().lower()
    tenant, path, error = _digest_tenant(request)
    if error is not None:
        return error
    try:
        with _store_inputs(tenant, path) as inputs:
            payload, resolved = _sprint_payload(inputs, tenant, path, wanted)
            if payload is None:
                return JSONResponse(
                    status_code=404,
                    content={"ok": False, "tenant": tenant,
                             "error": ("no sprint in flight" if wanted == "active"
                                       else f"unknown sprint {wanted}")},
                )
            digest = digest_view.sprint(
                tenant=tenant, court=inputs.court, payload=payload,
                jira=inputs.jira,
            )
    except digest_view.SprintAddressError as exc:
        return JSONResponse(status_code=exc.status, content=exc.payload(tenant))
    except Exception as exc:  # noqa: BLE001
        return _store_error(exc)
    digest["resolved"] = resolved
    return JSONResponse(digest, headers={"X-Tenant": tenant})


@app.get("/api/digest/sprints")
def digest_sprints(request: Request):
    """prd/100 §4: the sprint portfolio — how the last N sprints went."""
    unknown = _unknown_params(request, _params(DIGEST_DAYS))
    if unknown is not None:
        return unknown
    try:
        days = _days_param(request)
    except ValueError as exc:
        return _bad_request(str(exc), valid=list(_params(DIGEST_DAYS)))
    tenant, path, error = _digest_tenant(request)
    if error is not None:
        return error
    try:
        with _store_inputs(tenant, path) as inputs:
            court = inputs.court
            jira = inputs.jira
            window = insights_rules.window_for(
                court, _days(days) if days else None, jira)
            portfolio = rust_compute.sprint_portfolio(
                window=window, tenant=tenant, path=path,
            )
            if portfolio is None:
                lens = jira_analysis.sprints(court, jira, window)
                portfolio = _sprint_portfolio(
                    court, jira, window, lens.get("sprints") or [])
            digest = digest_view.sprints(
                tenant=tenant, court=court, portfolio=portfolio, jira=jira,
                days=days,
            )
    except Exception as exc:  # noqa: BLE001
        return _store_error(exc)
    return JSONResponse(digest, headers={"X-Tenant": tenant})


@app.get("/api/digest/ticket/{key}")
def digest_ticket(key: str, request: Request):
    """Q23: one ticket's answer, segments and PRs in one ≤ 4 KB payload."""
    unknown = _unknown_params(request, _params())
    if unknown is not None:
        return unknown
    wanted = ticket_view.normalize_key(key)
    if not TICKET_KEY_RE.match(wanted):
        return _bad_request(
            f"ticket key {key!r} is not shaped like PROJ-123",
            valid=["a key such as DEL-167 (the STORY:/TICKET: prefixes are accepted too)"],
        )
    tenant, path, error = _digest_tenant(request)
    if error is not None:
        return error
    try:
        with _store_inputs(tenant, path) as inputs:
            payload = _ticket_payload(inputs, tenant, path, wanted)
            if payload is None:
                return JSONResponse(
                    status_code=404,
                    content={"ok": False, "tenant": tenant,
                             "error": f"unknown ticket {wanted}"},
                )
            # M-2: an epic key is answered as an epic by the page, so the
            # ticket tool must not emit the ticket template for it.
            if str(payload.get("kind") or "") == "epic":
                return _bad_request(
                    f"{wanted} is an epic; use /api/digest/epic/{wanted}",
                    valid=[f"/api/digest/epic/{wanted}"],
                )
            digest = digest_view.ticket(
                tenant=tenant, court=inputs.court, payload=payload,
                jira=inputs.jira, key=wanted,
            )
    except Exception as exc:  # noqa: BLE001
        return _store_error(exc)
    return JSONResponse(digest, headers={"X-Tenant": tenant})


@app.get("/api/digest/people")
def digest_people(request: Request):
    """Q15/Q17/Q18: reviews owed, oldest/median wait, WIP and stories in flight."""
    unknown = _unknown_params(request, _params(DIGEST_DAYS))
    if unknown is not None:
        return unknown
    try:
        days = _days_param(request)
    except ValueError as exc:
        return _bad_request(str(exc), valid=list(_params(DIGEST_DAYS)))
    tenant, path, error = _digest_tenant(request)
    if error is not None:
        return error
    try:
        with _store_inputs(tenant, path) as inputs:
            court = inputs.court
            jira = inputs.jira
            delivery = _delivery_payload(inputs, tenant, path, days, None)
            window = analyse.window_from_events(court, _days(days))
            queues = rust_compute.queues(
                window=window, level="person", tenant=tenant, path=path,
            )
            if queues is None:
                queues = analyse.queue_series(court, "person", window)
            aging_window = aging_view.window_for(court, jira, _days(days))
            aging = rust_compute.aging(
                window=aging_window, kind="story", only="live",
                tenant=tenant, path=path,
            )
            if aging is None:
                aging = aging_view.payload(
                    court, jira, kind="story", only="live", window=aging_window,
                )
            digest = digest_view.people(
                tenant=tenant, court=court, delivery=delivery, queues=queues,
                aging=aging, jira=jira, days=days,
            )
    except Exception as exc:  # noqa: BLE001
        return _store_error(exc)
    return JSONResponse(digest, headers={"X-Tenant": tenant})


@app.get("/api/digest/person/{pseudonym}")
def digest_person(pseudonym: str, request: Request):
    """prd/102: one person, both directions, in one ≤ 4 KB payload.

    ``owes`` rows carry the person's own charge (``turn_h``/``asked_since``/
    ``charged``); ``waits`` rows carry ``blocked_by_h`` and never a ``turn_h``.
    A pseudonym is addressed exactly as the store writes it — mixed case is
    data and nothing uppercases it. ``404`` is reserved for "not an actor in
    this store"; a person with no debt is a real zero with its population.
    """
    unknown = _unknown_params(request, _params(DIGEST_DAYS))
    if unknown is not None:
        return unknown
    try:
        days = _days_param(request)
    except ValueError as exc:
        return _bad_request(str(exc), valid=list(_params(DIGEST_DAYS)))
    tenant, path, error = _digest_tenant(request)
    if error is not None:
        return error
    try:
        with _store_inputs(tenant, path) as inputs:
            court = inputs.court
            jira = inputs.jira
            delivery = _delivery_payload(inputs, tenant, path, days, None)
            digest = digest_view.person(
                tenant=tenant, court=court, delivery=delivery, jira=jira,
                person=pseudonym, days=days,
            )
    except digest_view.PersonAddressError as exc:
        return JSONResponse(status_code=exc.status, content=exc.payload(tenant))
    except Exception as exc:  # noqa: BLE001
        return _store_error(exc)
    return JSONResponse(digest, headers={"X-Tenant": tenant})


@app.get("/api/digest/reviews")
def digest_reviews(request: Request):
    """Q19–Q21: first review, rounds, size caps and the oversize PRs' cost."""
    unknown = _unknown_params(request, _params(DIGEST_DAYS))
    if unknown is not None:
        return unknown
    try:
        days = _days_param(request)
    except ValueError as exc:
        return _bad_request(str(exc), valid=list(_params(DIGEST_DAYS)))
    tenant, path, error = _digest_tenant(request)
    if error is not None:
        return error
    try:
        with _store_inputs(tenant, path) as inputs:
            court = inputs.court
            # The view reads only the stories' targets/links/owner split
            # (`store_gaps`), so the events are not built. The all-time
            # window's floor is a story start (`created`, else its first
            # event), and only that case needs the full layer.
            jira = inputs.jira if days is None else inputs.gaps
            window = insights_rules.window_for(court, _days(days), jira)
            digest = digest_view.reviews(
                tenant=tenant, court=court, jira=jira,
                sizes=inputs.sizes, window=window, days=days, path=path,
            )
    except Exception as exc:  # noqa: BLE001
        return _store_error(exc)
    return JSONResponse(digest, headers={"X-Tenant": tenant})


@app.get("/api/digest/worklog")
def digest_worklog(request: Request):
    """Q22: logged vs active hours, the late share and the story rows."""
    unknown = _unknown_params(request, _params(DIGEST_DAYS))
    if unknown is not None:
        return unknown
    try:
        days = _days_param(request)
    except ValueError as exc:
        return _bad_request(str(exc), valid=list(_params(DIGEST_DAYS)))
    tenant, path, error = _digest_tenant(request)
    if error is not None:
        return error
    try:
        with _store_inputs(tenant, path) as inputs:
            court = inputs.court
            # `worklog` reads the layer only through `store_gaps` (targets,
            # links, owner split) — never its events — so the light layer is
            # enough. The all-time window's story floor is the one case that
            # needs the full layer.
            jira = inputs.jira if days is None else inputs.gaps
            window = insights_rules.window_for(court, _days(days), jira)
            digest = digest_view.worklog(
                tenant=tenant, court=court, jira=jira, window=window, days=days,
                path=path,
            )
    except Exception as exc:  # noqa: BLE001
        return _store_error(exc)
    return JSONResponse(digest, headers={"X-Tenant": tenant})


@app.get("/api/digest/hygiene")
def digest_hygiene(request: Request):
    """Q11/Q24: merged-but-open, closed-without-merge, no-PR, boundaries, labels."""
    unknown = _unknown_params(request, _params(DIGEST_DAYS))
    if unknown is not None:
        return unknown
    try:
        days = _days_param(request)
    except ValueError as exc:
        return _bad_request(str(exc), valid=list(_params(DIGEST_DAYS)))
    tenant, path, error = _digest_tenant(request)
    if error is not None:
        return error
    try:
        with _store_inputs(tenant, path) as inputs:
            court = inputs.court
            # the done keys are the only part of the story events the view
            # reads; the extension has them, so the light layer serves the
            # story loop and `store_gaps` and the 37k event dicts are skipped
            done = rust_compute.done_keys(tenant=tenant, path=path)
            jira = inputs.gaps if done is not None else inputs.jira
            delivery = _delivery_payload(inputs, tenant, path, days, None)
            window = insights_rules.window_for(court, _days(days), jira)
            digest = digest_view.hygiene(
                tenant=tenant, court=court, jira=jira, done=done,
                threads=inputs.threads, delivery=delivery, window=window,
                days=days, path=path,
            )
    except Exception as exc:  # noqa: BLE001
        return _store_error(exc)
    return JSONResponse(digest, headers={"X-Tenant": tenant})


#: prd/98 §B2: the brief's own parameters (the tenant selector is added).
#: prd/102 §2 adds ``people`` — a selection over the team's candidates.
DIGEST_WHAT_NEXT = ("days", "blockers", "include_idle", "people")


@app.get("/api/digest/what-next")
def digest_what_next(request: Request):
    """prd/98 §B: the morning brief — team blockers and one next per person.

    ``blockers`` is a normal argument (default 3, range 1–10) and is echoed as
    ``blockers_requested``; the builder never assumes a count. ``days`` sets the
    brief's stated window (currently the age weight's frame; the ranks
    themselves are the snapshot). The payload has the brief's own 8 KB budget
    (prd/98 §B3), and a brief that cannot fit raises ``budget_exceeded`` rather
    than dropping an active person. Read-only, same tenant/origin rules as every
    digest.

    ``people`` (repeatable or comma-separated, prd/102 §2) **selects** the
    team's candidates that name a person; it does not re-rank them, keeps the
    roster unfiltered, and returns every matched instance so
    ``instances_matched == len(blockers)``.
    """
    unknown = _unknown_params(request, _params(DIGEST_WHAT_NEXT))
    if unknown is not None:
        return unknown
    try:
        days = _num_param(
            request, "days", default=None,
            minimum=what_next_view.DAYS_MIN, maximum=what_next_view.DAYS_MAX,
        )
        blockers = _int_param(
            request, "blockers", default=None,
            minimum=what_next_view.BLOCKER_MIN,
            maximum=what_next_view.BLOCKER_MAX,
        )
        include_idle = _bool_param(request, "include_idle", default=False)
    except ValueError as exc:
        return _bad_request(str(exc), valid=list(_params(DIGEST_WHAT_NEXT)))
    people: list[str] = []
    for raw in request.query_params.getlist("people"):
        for piece in str(raw).split(","):
            name = piece.strip()
            if name and name not in people:
                people.append(name)
    tenant, path, error = _digest_tenant(request)
    if error is not None:
        return error
    try:
        with _store_inputs(tenant, path) as inputs:
            digest = what_next_view.build(
                tenant=tenant, court=inputs.court, jira=inputs.jira,
                days=(what_next_view.DAYS_DEFAULT if days is None else days),
                blockers=(
                    what_next_view.BLOCKER_DEFAULT
                    if blockers is None else blockers
                ),
                include_idle=include_idle,
                people=people or None,
            )
    except digest_view.PersonAddressError as exc:
        return JSONResponse(status_code=exc.status, content=exc.payload(tenant))
    except what_next_view.BudgetExceeded as exc:
        # prd/98 §B3: a readable budget failure beats dropping an active person.
        return JSONResponse(
            status_code=500,
            content={"ok": False, "code": "budget_exceeded", "error": str(exc)},
        )
    except ValueError as exc:
        return _bad_request(str(exc), valid=list(_params(DIGEST_WHAT_NEXT)))
    except Exception as exc:  # noqa: BLE001
        return _store_error(exc)
    return JSONResponse(digest, headers={"X-Tenant": tenant})


# --------------------------------------------------------------------------- #
# analysis views (prd/05): read-only projections of the same event log
# --------------------------------------------------------------------------- #
class _AnalysisBundle:
    """One store version's analysis inputs, built once and shared.

    The ballcourt, the Jira layer (``load_jira``), the review threads, the bot
    set and the PR sizes are all pure reads of *one store version* — none of
    them depends on the ticket key, the window or the endpoint. They used to be
    loaded per request (and ``load_jira`` per ticket *key*, so every new ticket
    paid ~0.3 s at 4,000 stories, and ``/api/insights`` paid it again on every
    call). Now the first analysis request for a store builds the court and each
    later request — any key, any endpoint — reuses it; the other slots are
    filled on first use so a page that never asks for the Jira layer never pays
    for it.

    The invalidation is the bundle's own key: ``(tenant, store stamp, calendar
    key)``, exactly the store-stamp + calendar identity the ballcourt cache has
    always used, so an ingest run or a calendar edit drops the whole bundle.

    Everything downstream treats the bundle as read-only — the one write is
    ``Story._cycle_cache``, an idempotent per-story memo of a pure function —
    so sharing it between requests and threads cannot change an answer.
    """

    __slots__ = ("court", "_lock", "_jira", "_threads", "_bots", "_sizes",
                 "_benchmarks")

    def __init__(self, court) -> None:
        self.court = court
        # One lock for every slot: a slot is filled at most once per store
        # version, and serialising the first build keeps a burst of concurrent
        # requests from all paying the same 0.3 s.
        self._lock = threading.Lock()
        self._jira = None
        self._threads = None
        self._bots = None
        self._sizes = None
        self._benchmarks = None

    def jira(self, con) -> jira_analysis.JiraData:
        """The Jira half of the store, joined to this bundle's court."""
        with self._lock:
            if self._jira is None:
                self._jira = insights_rules.load_jira(con, self.court)
            return self._jira

    def threads(self, con) -> list[dict]:
        with self._lock:
            if self._threads is None:
                self._threads = insights_rules.load_threads(con)
            return self._threads

    def bots(self, con) -> set[str]:
        with self._lock:
            if self._bots is None:
                self._bots = insights_rules.load_bots(con)
            return self._bots

    def sizes(self, con) -> dict[str, dict]:
        with self._lock:
            if self._sizes is None:
                self._sizes = insights_rules.load_pr_sizes(con)
            return self._sizes

    def benchmarks(self, con) -> dict:
        """prd/57: the per-duration cohorts, built once per store version.

        Segment medians need every completed story's segments, so this is the
        expensive slot — exactly the reason it lives on the bundle rather than
        being recomputed for a new ticket key.
        """
        jira = self.jira(con)
        with self._lock:
            if self._benchmarks is None:
                self._benchmarks = ticket_view.benchmark_cohorts(
                    self.court, jira,
                )
            return self._benchmarks


def _analysis_bundle(con, tenant: str, path: Path) -> _AnalysisBundle:
    """The analysis inputs of one (tenant, store + calendar version).

    One entry, not a dict: switching tenants rebuilds, but page switches within
    a tenant never do. The stamp is per file, so another tenant's ingest run
    cannot invalidate this one — and the calendar files are part of the key, so
    editing ``data/<tenant>/calendar.yaml`` takes effect without a restart.

    ``MEGASPEED_SENTINEL_AFTER_PEERS`` (prd/40) is process-level configuration,
    read once per build: ``0``/``false``/``off``/``no`` turns the sentinel gate
    off (the sentinel reviews in parallel with peers). It is deliberately not
    part of the cache key — it is not a per-request value, and a restart is the
    honest way to change it.
    """
    global _analysis_cache
    key = (tenant, _file_stamp(path), _calendar_key(tenant))
    with _analysis_lock:
        if _analysis_cache is not None and _analysis_cache[0] == key:
            return _analysis_cache[1]
    calendar, error = _calendar_for(tenant)
    sentinel_after_peers = os.environ.get(
        "MEGASPEED_SENTINEL_AFTER_PEERS", ""
    ).strip().lower() not in {"0", "false", "off", "no"}
    bundle = _AnalysisBundle(analyse.load(
        con, calendar=calendar, calendar_error=error,
        sentinel_after_peers=sentinel_after_peers,
    ))
    with _analysis_lock:
        _analysis_cache = (key, bundle)
    return bundle


# --------------------------------------------------------------------------- #
# business-hours calendar (prd/19): per tenant, cached by file version
# --------------------------------------------------------------------------- #
_calendar_lock = threading.Lock()
_calendar_cache: dict[str, tuple] = {}


def _tenant_calendar_path(tenant: str) -> Path:
    return TENANTS_DIR / tenant / workcal.TENANT_FILE


def _calendar_key(tenant: str) -> tuple:
    """Identity of the effective calendar: the committed file + the tenant file."""
    tenant_file = _tenant_calendar_path(tenant)
    return (
        str(CALENDAR_CONFIG), _file_stamp(CALENDAR_CONFIG),
        str(tenant_file), _file_stamp(tenant_file),
    )


def _calendar_for(tenant: str) -> tuple[object | None, str | None]:
    """The tenant's effective calendar and, if its config is broken, why.

    A malformed calendar is never silently ignored (every number would be
    quietly wrong) and never a 500 either: the analysis falls back to
    wall-clock, says so in ``hours_mode``, and ``/api/calendar`` reports the
    error next to the file it came from.
    """
    key = _calendar_key(tenant)
    with _calendar_lock:
        hit = _calendar_cache.get(tenant)
    if hit is not None and hit[0] == key:
        return hit[1], hit[2]
    try:
        calendar, error = workcal.load(
            tenant=tenant, tenants_dir=TENANTS_DIR, config_path=CALENDAR_CONFIG
        ), None
    except workcal.CalendarError as exc:
        calendar, error = None, str(exc)
        if LOG:
            print(f"megaspeed: calendar config ignored: {error}", file=sys.stderr)
    with _calendar_lock:
        _calendar_cache[tenant] = (key, calendar, error)
    return calendar, error


def _calendar_brief(tenant: str) -> dict:
    """Enough calendar for a label: id, mode, timezone, window, counts, sources."""
    calendar, error = _calendar_for(tenant)
    if calendar is None:
        return {
            "hours_mode": "wall-clock",
            "calendar_id": "none",
            "error": error,
            "sources": [str(CALENDAR_CONFIG)],
        }
    summary = calendar.summary()
    return {
        "hours_mode": summary["hours_mode"],
        "calendar_id": summary["calendar_id"],
        "timezone": summary["timezone"],
        "working_hours": summary["working_hours"],
        "weekdays": summary["weekdays"],
        "holidays": summary["holidays"]["count"],
        "overrides": len(summary["overrides"]),
        "vacations": len(summary["vacations"]),
        "sources": summary["sources"],
        "assumption": summary["assumption"],
    }


def _rust_insights(days, level, tenant, path, repo, caps):
    """The Rust body when the flag is on and the extension can answer.

    One switch for every caller of the analysis: ``/api/insights``,
    ``/api/digest/overview`` and ``/api/verdict`` all read the same object, so
    the choice is made here rather than in one route. ``None`` means the Python
    path (logged by ``rust_compute``); an unknown repo raises ``ValueError`` so
    the route still answers 400.
    """
    if not rust_compute.enabled():
        return None
    return rust_compute.insights(
        days=_days(days), level=level, tenant=tenant, path=path, repo=repo,
        caps=caps, calendar=CALENDAR_CONFIG, data_dir=TENANTS_DIR,
        service_root=REPO_ROOT,
    )


def _days(days: float | None) -> float | None:
    if days is None:
        return None
    return max(0.1, min(float(days), 3650.0))


def _level(level: str) -> str:
    if level not in ("queue", "person"):
        raise ValueError("level must be 'queue' or 'person'")
    return level


def _insight_level(level: str) -> str:
    if level not in ("team", "person"):
        raise ValueError("level must be 'team' or 'person'")
    return level


ANALYSIS_PARAMS = {
    "blocking": ("level", "days", "repo"),
    "queues": ("level", "days", "bucket_hours", "repo"),
    "delivery": ("days", "repo", "person", "direction"),
    "aging": ("kind", "stage", "only", "days", "repo", "limit", "thresholds"),
    "insights": ("level", "days", "size_commits", "size_lines", "repo"),
    "verdict": ("days", "repo"),
    "sprints": ("days",),
    "trend": ("metric", "bucket", "days", "repo"),
    "forecast": ("days", "repo", "n", "by", "horizon_weeks", "target", "sprint", "confidence"),
    "trend-compare": ("metric", "split", "bucket", "days", "repo"),
    "annotations": ("repo",),
    "simulate": ("days", "scenario", "seed", "tolerance", "replications", "repo"),
    "pr-size": ("size_commits", "size_lines"),
}


def _repo_param(request: Request, court) -> str | None:
    """The requested repo scope (prd/49), validated against the store's PRs.

    An unknown repo is a 400 listing the real ones, never an empty view: a typo
    that silently answers "0 open items" looks like a finding.
    """
    repo = (request.query_params.get("repo") or "").strip() or None
    if repo and repo not in court.repos:
        raise ValueError(
            f"unknown repo {repo}: repo must be one of "
            f"{', '.join(court.repos) or '(none in this store)'}"
        )
    return repo


def _repo_scope(court, jira, repo: str | None):
    """The court and ticket layer narrowed to one repo (prd/49)."""
    if not repo:
        return court, jira
    scoped_court = analyse.scope_to_repo(court, repo)
    scoped_jira = jira_analysis.scope_to_repo(jira, repo) if jira is not None else None
    return scoped_court, scoped_jira

# prd/39: the PR-size caps are a per-tenant calibration. They arrive as query
# parameters (the UI persists them per tenant, like the scope/timeframe), so the
# server stays a read-only projection: the rule re-evaluates at the requested
# caps without a settings write path.
SIZE_CAP_MIN = insights_rules.SIZE_CAP_MIN
SIZE_CAP_MAX = insights_rules.SIZE_CAP_MAX


def _size_caps(request: Request) -> dict:
    """The requested PR-size caps; ``None`` keys fall back to the defaults."""
    commits = _int_param(
        request, "size_commits", default=None,
        minimum=SIZE_CAP_MIN, maximum=SIZE_CAP_MAX,
    )
    lines = _int_param(
        request, "size_lines", default=None,
        minimum=SIZE_CAP_MIN, maximum=SIZE_CAP_MAX,
    )
    return insights_rules.size_caps({"commits": commits, "lines": lines})


@app.get("/api/blocking")
def blocking(request: Request):
    """Weighted directed handover graph: ``X -> Y`` = X waited on Y for N hours."""
    unknown = _unknown_params(request, _params(ANALYSIS_PARAMS["blocking"]))
    if unknown is not None:
        return unknown
    try:
        days = _days_param(request)
        level = _level(request.query_params.get("level") or "queue")
    except ValueError as exc:
        return _bad_request(str(exc), valid=list(_params(ANALYSIS_PARAMS["blocking"])))
    try:
        tenant, path = _tenant_of(request)
    except UnknownTenant as exc:
        return _tenant_error(exc.args[0])
    try:
        with _store_inputs(tenant, path) as inputs:
            try:
                repo = _repo_param(request, inputs.court)
            except ValueError as exc:
                return _bad_request(str(exc), valid=list(_params(ANALYSIS_PARAMS["blocking"])))
            court, _jira = _repo_scope(inputs.court, None, repo)
            window = analyse.window_from_events(court, _days(days))
            payload = rust_compute.blocking_graph(
                window=window, level=level, repo=repo, tenant=tenant, path=path,
            )
            if payload is None:
                payload = analyse.blocking_graph(court, level, window)
            # prd/44 DES-5: which calendar priced these hours (re-derivable).
            payload["calendar_id"] = court.calendar_id
            # prd/49: the slice this answer describes (absent = whole store).
            payload["repo"] = repo
            return payload
    except Exception as exc:  # noqa: BLE001
        return _store_error(exc)


@app.get("/api/queues")
def queues(request: Request):
    """Per-person / per-queue WIP over time, arrivals and completions."""
    unknown = _unknown_params(request, _params(ANALYSIS_PARAMS["queues"]))
    if unknown is not None:
        return unknown
    try:
        days = _days_param(request)
        bucket_hours = _num_param(request, "bucket_hours", minimum=1, maximum=720)
        level = _level(request.query_params.get("level") or "person")
    except ValueError as exc:
        return _bad_request(str(exc), valid=list(_params(ANALYSIS_PARAMS["queues"])))
    try:
        tenant, path = _tenant_of(request)
    except UnknownTenant as exc:
        return _tenant_error(exc.args[0])
    try:
        with _store_inputs(tenant, path) as inputs:
            try:
                repo = _repo_param(request, inputs.court)
            except ValueError as exc:
                return _bad_request(str(exc), valid=list(_params(ANALYSIS_PARAMS["queues"])))
            jira = inputs.jira
            court, jira = _repo_scope(inputs.court, jira, repo)
            window = analyse.window_from_events(court, _days(days))
            payload = rust_compute.queues(
                window=window, level=level, bucket_hours=bucket_hours,
                tenant=tenant, path=path, repo=repo,
            )
            if payload is None:
                payload = analyse.queue_series(court, level, window, bucket_hours)
            # prd/42 M7: a pseudonym legend by role (sentinel / bot / author /
            # reviewer / story owner) — never a real name (prd/02). A repo scope
            # lists only the people who act in that repo (prd/49), and prd/67
            # W-02 lists only the people who acted in *this window*.
            #
            # A Jira-only store has no PR intervals, so `window_from_events`
            # collapses to the snapshot (a point in time). The legend's own clock
            # is the story-extended one the Rules tab uses, so "no activity in
            # this window" stays a statement about the chosen timeframe.
            legend_window = window
            if window[1] <= window[0]:
                legend_window = insights_rules.window_for(court, _days(days), jira)
            payload["legend"] = analyse.person_legend(
                court, jira.stories, window=legend_window,
            )
            # prd/44 DES-5: the calendar identity travels with the hours.
            payload["calendar_id"] = court.calendar_id
            payload["repo"] = repo
            return payload
    except Exception as exc:  # noqa: BLE001
        return _store_error(exc)


def _delivery_payload(inputs, tenant: str, path: Path, days, repo: str | None,
                      person: str | None = None,
                      direction: str = "owes") -> dict:
    """The triage list for one (store, calendar, window, repo).

    Extracted from ``/api/delivery`` so ``/api/digest/people`` and
    ``/api/digest/hygiene`` read the page's own rows. Raises ``ValueError`` for
    an unknown repo (the route maps it to a 400). ``person``/``direction``
    (prd/102 §1) narrow the rows to one person's side of the ball; an unknown
    person raises :class:`server.digest.PersonAddressError` (a 404 there).
    """
    # The extension answers the whole page — the list, `done_open` and the
    # open-thread counts — so the inputs stay untouched. The fallback below
    # reads them (the bundle, or the adapters when the extension's page is
    # unavailable).
    page = rust_compute.delivery(
        days=_days(days), repo=repo, person=person, direction=direction,
        page=True, tenant=tenant, path=path,
    )
    if page is not None:
        return page
    # prd/34 §5: "ticket Done but PR open" needs the ticket layer's end
    # state; the inputs cache it, so this costs one load per version.
    jira = inputs.jira
    if repo and repo not in inputs.court.repos:
        # the route no longer validates the scope itself (that needed the
        # bundle); the fallback keeps the same 400 the extension gives.
        raise ValueError(
            f"unknown repo {repo}: repo must be one of "
            f"{', '.join(inputs.court.repos) or '(none in this store)'}"
        )
    court, jira = _repo_scope(inputs.court, jira, repo)
    if person:
        # prd/102 §3: validate against the store's actors, never a pasted set.
        digest_view.resolve_person_kind(court, jira, person)
    window = analyse.window_from_events(court, _days(days))
    done = jira_analysis.done_keys(jira)
    payload = analyse.delivery_list(
        court, window, done_tickets=done, person=person, direction=direction,
    )
    # prd/42 M4: a first-class list of Done-in-Jira tickets with an
    # open PR, with who owes each — the QA run had to reconstruct it.
    payload["done_open"] = ticket_view.done_but_open(court, jira, payload)
    # prd/42 M6: the PR drawer shows open threads instead of a dash.
    open_threads: dict[tuple, int] = {}
    for thread in inputs.threads:
        if thread.get("closed_at") is not None:
            continue
        pair = (thread.get("repo"), thread.get("pr_id"))
        open_threads[pair] = open_threads.get(pair, 0) + 1
    for row in payload.get("rows") or ():
        row["open_threads"] = open_threads.get((row["repo"], row["number"]), 0)
    # prd/44 DES-5: the calendar identity travels with the hours.
    payload["calendar_id"] = court.calendar_id
    payload["repo"] = repo
    return payload


@app.get("/api/delivery")
def delivery(request: Request):
    """Triage list: open PRs, what they wait on, and for how long.

    prd/40: a row's ``ball`` is the derived label (``author`` | ``review`` |
    ``ready``), ``waiting_on`` is the truth (the pending reviewers and, while a
    reviewer's objection stands, the author), ``doubly_blocked`` says both
    dimensions are open, and ``ready_since`` is set when every reviewer has
    answered and only the merge click remains.

    prd/102 §1: ``person`` narrows the list to one person's side of the ball
    (``direction=owes`` — the default — is "X is a holder"; ``direction=waits``
    is "X authored an item they are not holding"), and ``person_filter`` states
    the population that was filtered away.
    """
    unknown = _unknown_params(request, _params(ANALYSIS_PARAMS["delivery"]))
    if unknown is not None:
        return unknown
    try:
        days = _days_param(request)
        person = (request.query_params.get("person") or "").strip() or None
        direction = (request.query_params.get("direction") or "").strip().lower()
        if direction and direction not in ("owes", "waits"):
            raise ValueError("direction must be 'owes' or 'waits'")
        if direction and not person:
            raise ValueError("direction needs a person: it names one person's side")
    except ValueError as exc:
        return _bad_request(str(exc), valid=list(_params(ANALYSIS_PARAMS["delivery"])))
    try:
        tenant, path = _tenant_of(request)
    except UnknownTenant as exc:
        return _tenant_error(exc.args[0])
    repo = (request.query_params.get("repo") or "").strip() or None
    try:
        with _store_inputs(tenant, path) as inputs:
            try:
                payload = _delivery_payload(
                    inputs, tenant, path, days, repo, person=person,
                    direction=direction or "owes",
                )
            except digest_view.PersonAddressError:
                raise  # an unaddressable person is a 404, not a bad argument
            except ValueError as exc:
                return _bad_request(
                    str(exc), valid=list(_params(ANALYSIS_PARAMS["delivery"])))
            return payload
    except digest_view.PersonAddressError as exc:
        return JSONResponse(status_code=exc.status, content=exc.payload(tenant))
    except Exception as exc:  # noqa: BLE001
        return _store_error(exc)


# --------------------------------------------------------------------------- #
# aging WIP (prd/59): in-flight age vs the team's own percentiles + the chase
# --------------------------------------------------------------------------- #
_aging_lock = threading.Lock()
_aging_cache: dict[tuple, dict] = {}
_aging_threshold_cache: dict[tuple, dict] = {}
AGING_CACHE_SIZE = 32


def _aging_thresholds(tenant: str, path: Path, court, jira, window,
                      repo: str | None, mode: str) -> dict:
    """The two rule thresholds, cached per (store, calendar, window, repo).

    Thresholds depend only on the cohort and the window, so ``/api/aging``,
    ``/api/insights`` (the rule evidence) and prd/58's exploit pool share one
    computation instead of three.
    """
    key = (
        tenant, str(path), _file_stamp(path), _calendar_key(tenant),
        window[0], window[1], repo or "", mode,
    )
    with _aging_lock:
        hit = _aging_threshold_cache.get(key)
    if hit is not None:
        return hit
    payload = aging_view.rule_thresholds(court, jira, window, mode=mode)
    with _aging_lock:
        if len(_aging_threshold_cache) >= AGING_CACHE_SIZE:
            _aging_threshold_cache.clear()
        _aging_threshold_cache[key] = payload
    return payload


def _rule_thresholds(tenant: str, path: Path, court, jira, window,
                     repo: str | None, mode: str) -> dict:
    """The aging rules' thresholds: the ported block where it applies.

    ``aging_view.rule_thresholds(mode="self")`` is the batched ``aging`` block
    (`batch::metrics`), computed from the same substrate the page already
    builds — so the default mode does not need the Python ticket layer at all.
    ``mode="fixed"`` applies the setting's constants on top, and a repo scope
    reads the scoped objects, so both keep the Python computation (and with it
    the layer it reads).
    """
    if mode == "self" and repo is None:
        blocks = rust_compute.metrics(
            names=["aging"], tenant=tenant, path=path, window=window)
        if blocks is not None:
            return blocks["aging"]
    return _aging_thresholds(tenant, path, court, jira, window, repo, mode)


@app.get("/api/aging")
def aging(request: Request):
    """In-flight age against the cohort's own p50/p85/p95, and the chase list.

    Every row states which clock priced it (story cycle, story stage, PR review
    or PR cycle); the two clocks are never summed. ``kind=story|pr`` and
    ``stage`` pick the cohort, ``only=live|all`` hides abandoned work (the
    Overview tile arrives with ``all`` so the dead items are seen once), and
    ``thresholds=self|fixed`` restores the old 5 bd and 24 h constants. An
    unknown stage is a 400 listing the stages this store can answer.

    ``feed`` is the chase data source prd/54 and prd/58 read: ``chase`` is the
    ranked list of live items past the cohort's p85, ``hours_at_risk`` the
    removable wait it carries, and ``replan`` the abandoned items (no live PR —
    close or re-plan, never chase).
    """
    unknown = _unknown_params(request, _params(ANALYSIS_PARAMS["aging"]))
    if unknown is not None:
        return unknown
    try:
        days = _days_param(request)
        limit = _int_param(request, "limit", default=None, minimum=1, maximum=1000)
        kind = (request.query_params.get("kind") or "story").strip()
        if kind not in aging_view.KINDS:
            raise ValueError(
                f"kind must be one of {', '.join(aging_view.KINDS)}"
            )
        only = (request.query_params.get("only") or "all").strip()
        if only not in ("live", "all"):
            raise ValueError("only must be 'live' or 'all'")
        mode = aging_view.normalize_mode(request.query_params.get("thresholds"))
        stage = (request.query_params.get("stage") or "").strip() or None
    except ValueError as exc:
        return _bad_request(str(exc), valid=list(_params(ANALYSIS_PARAMS["aging"])))
    try:
        tenant, path = _tenant_of(request)
    except UnknownTenant as exc:
        return _tenant_error(exc.args[0])
    try:
        with _store_inputs(tenant, path) as inputs:
            try:
                repo = _repo_param(request, inputs.court)
            except ValueError as exc:
                return _bad_request(str(exc), valid=list(_params(ANALYSIS_PARAMS["aging"])))
            jira = inputs.jira
            court, jira = _repo_scope(inputs.court, jira, repo)
            # the story floor only matters for the all-time window; passing the
            # proxy otherwise would build the layer for a value it discards
            window = aging_view.window_for(
                court, jira if days is None else None, _days(days))
            key = (
                tenant, str(path), _file_stamp(path), _calendar_key(tenant),
                window[0], window[1], repo or "", kind, stage or "", only,
                limit or 0, mode,
            )
            with _aging_lock:
                hit = _aging_cache.get(key)
            if hit is not None:
                return JSONResponse(hit, headers={"X-Tenant": tenant})
            payload = rust_compute.aging(
                window=window, kind=kind, stage=stage, only=only, limit=limit,
                mode=mode, repo=repo, tenant=tenant, path=path,
            )
            if payload is None:
                payload = aging_view.payload(
                    court, jira, kind=kind, stage=stage, only=only, limit=limit,
                    window=window, mode=mode,
                )
    except ValueError as exc:
        return _bad_request(str(exc), valid=list(_params(ANALYSIS_PARAMS["aging"])))
    except Exception as exc:  # noqa: BLE001
        return _store_error(exc)
    payload.update({
        "tenant": tenant,
        "repo": repo,
        "calendar_id": court.calendar_id,
        "assumption": court.assumption,
        **court.calendar_warning(),
        "thresholds_mode": mode,
        "rule_thresholds": _rule_thresholds(
            tenant, path, court, jira, window, repo, mode),
    })
    with _aging_lock:
        if len(_aging_cache) >= AGING_CACHE_SIZE:
            _aging_cache.clear()
        _aging_cache[key] = payload
    return JSONResponse(payload, headers={"X-Tenant": tenant})


# prd/43 §1: the Rules ↔ Policy-lab cross-check. It runs the lab's *preset*
# scenarios (not one per rule — that is the larger follow-up the PRD defers), so
# five forecast runs per (store, calendar, window) are cached and every Rules
# request after the first reuses them. A store or calendar change makes the old
# entries unreachable.
_advice_lock = threading.Lock()
_advice_cache: dict[tuple, dict] = {}
ADVICE_CACHE_SIZE = 32


#: Bump when the policy lab's model or report shape changes. It is part of the
#: on-disk key, so a new build can never serve a previous build's simulation.
ADVICE_DISK_VERSION = "v1"


def _advice_disk_path(key: tuple) -> Path:
    """Where the lab result for ``key`` lives under the tenants dir.

    The key already carries the store stamp, the calendar stamps, the window and
    the repo; ``ADVICE_DISK_VERSION`` adds the code identity. The file is a
    plain JSON payload (no prose), so a restart is warm.
    """
    payload = json.dumps([ADVICE_DISK_VERSION, *key], sort_keys=True, default=str)
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]
    return TENANTS_DIR / ".cache" / "advice" / f"{digest}.json"


def _read_advice_disk(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write_advice_disk(path: Path, report: dict) -> None:
    """Best-effort atomic write: a read-only tenant dir must not break Rules."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(
            json.dumps(report, sort_keys=True, separators=(",", ":")),
            encoding="utf-8",
        )
        os.replace(tmp, path)
    except OSError:
        pass


def _advice_payload(con, tenant: str, path: Path, court, jira, window,
                    repo: str | None = None, adapted: bool = False) -> dict:
    key = (
        tenant, str(path), _file_stamp(path), _calendar_key(tenant),
        window[0], window[1], repo or "",
    )
    with _advice_lock:
        hit = _advice_cache.get(key)
    if hit is not None:
        return hit
    disk_path = _advice_disk_path(key)
    stored = _read_advice_disk(disk_path)
    if stored is not None:
        with _advice_lock:
            _advice_cache[key] = stored
        return stored
    report, cacheable = _compute_advice(
        con, tenant, path, court, jira, window, repo, adapted=adapted)
    with _advice_lock:
        if len(_advice_cache) >= ADVICE_CACHE_SIZE:
            _advice_cache.clear()
        _advice_cache[key] = report
    # A computed report is worth persisting even when it says "no validated
    # result": that verdict is deterministic for this store/window, and the
    # simulation behind it is the 12 s cold cost. Only an exception is
    # transient, so `_compute_advice` marks that case uncacheable.
    if cacheable:
        _write_advice_disk(disk_path, report)
    return report


def _compute_advice(con, tenant: str, path: Path, court, jira, window,
                    repo: str | None = None,
                    adapted: bool = False) -> tuple[dict, bool]:
    """The lab report and whether it may be persisted (exceptions are transient)."""
    try:
        refinement = jira_analysis.refinement_cost(court, jira, window)
        # the lab takes the adapter court already built for this store; only
        # the bundle path rebuilds it from the columns
        calibration_court = court if adapted else (
            rust_compute.court_adapter(
                window=window, repo=repo, tenant=tenant, path=path,
            ) or court
        )
        calibration = policy_lab.calibrate(
            calibration_court, window, conn=con, refinement=refinement,
        )
        # prd/62: the measured stability baselines the model does not simulate.
        # Passing them here means the Rules note and the Policy lab row quote one
        # source, and a guardrail cannot be held at a number the panel does not
        # show.
        stability = jira_analysis.stability(court, jira, window)
        comparisons: dict[str, dict | None] = {}
        if calibration.get("ok", True):
            for policy in advice_crosscheck.POLICIES:
                scenario = policy_lab.Scenario.from_dict(policy["scenario"])
                result = policy_lab.simulate(
                    calibration, scenario, held_constant=stability,
                )
                comparison = result.get("compare")
                if comparison is None and result.get("scenario_available") is False:
                    # prd/64 F-03: the scenario's own calibration input is
                    # missing (e.g. a PR-only store has no refinement segment).
                    # Carry the stated reason, not a fabricated comparison.
                    comparison = {
                        "available": False,
                        "reason": result.get("scenario_unavailable_reason"),
                    }
                comparisons[policy["id"]] = comparison
        report = (
            advice_crosscheck.report(comparisons)
            if comparisons else
            advice_crosscheck.unavailable(
                calibration.get("note")
                or "the policy lab could not calibrate a model from this store"
            )
        )
        # prd/64 F-03: the same calibration facts reach the Rules note and the
        # lab, so a "not measurable" scenario is visible on both surfaces.
        refinement_hours = (refinement or {}).get("hours")
        report["calibration_inputs"] = {
            "refinement": {
                "available": refinement_hours is not None,
                "hours": refinement_hours,
                "n": (refinement or {}).get("n", 0),
                "basis": (refinement or {}).get("basis"),
                "reason": (
                    None if refinement_hours is not None
                    else "no measured refinement segments"
                ),
            },
        }
        # prd/62: the lab-implied per-step yield, for the panel's warning dot.
        # The model fits a rework probability (share of PRs with more than one
        # push), so its implied clean-review share is its complement; it does
        # not model the other three steps and the payload says so.
        probability = ((calibration or {}).get("rework") or {}).get("probability")
        if report.get("available") and probability is not None:
            report["implied_yield"] = {
                "steps": {"review": round(1.0 - float(probability), 3)},
                "basis": (
                    "the lab's fitted rework probability (share of PRs with "
                    "more than one push); it does not model the other steps"
                ),
            }
    except Exception as exc:  # noqa: BLE001 - the cross-check must not break Rules
        # A store the model cannot calibrate (or a SimPy edge case) is a stated
        # no-result, not a 503: the measured rules still answer, and the page
        # says why the lab did not.
        return (
            advice_crosscheck.unavailable(
                f"the policy lab could not run on this store: {exc}"
            ),
            False,
        )
    return report, True


def _insights_payload(inputs, con, tenant: str, path: Path, days, level: str,
                      repo: str | None, caps: dict) -> dict:
    """The rules payload for one (store, calendar, window, level, repo, caps).

    Extracted from ``/api/insights`` so ``/api/digest/overview`` and
    ``/api/digest/reviews`` read the page's own ranked list. Raises
    ``ValueError`` for an unknown repo (the route maps it to a 400).
    """
    body = _rust_insights(days, level, tenant, path, repo, caps)
    if body is not None:
        return body
    # prd/21: the ticket layer is loaded before the window, because a
    # Jira-only store's earliest item is a story, not a PR.
    jira = inputs.jira
    # prd/49: a repo-scoped rule recomputes against that repo's cohort —
    # both the PR side and the stories joined to its PRs.
    court, jira = _repo_scope(inputs.court, jira, repo)
    window = insights_rules.window_for(court, _days(days), jira)
    threads = inputs.threads
    bots = inputs.bots
    sizes = inputs.sizes
    cross_check = _advice_payload(
        con, tenant, path, court, jira, window, repo, adapted=inputs.adapted)
    payload = insights_rules.insights(
        court, threads, window, level=level, bots=bots, sizes=sizes,
        jira=jira, caps=caps,
        policy_lab=cross_check,
        # prd/62: the lab-implied step yield (warning dot only); the
        # measured %C&A never comes from the model.
        implied=(cross_check or {}).get("implied_yield"),
        # prd/59: the rules quote the same self-calibrated thresholds
        # the Aging tab shows, from one cached computation.
        aging=_aging_thresholds(
            tenant, path, court, jira, window, repo,
            aging_view.thresholds_mode(),
        ),
    )
    payload["tenant"] = tenant
    payload["calendar_id"] = court.calendar_id
    payload["repo"] = repo
    # prd/53 §2: the pseudonym legend rides with the rules too, so "who is the
    # sentinel" is answerable next to the worklog card without visiting Queue.
    # prd/67 W-02: the same window as the rules, so the chips match the cards.
    payload["legend"] = analyse.person_legend(
        court, jira.stories if jira else None, window=window,
    )
    return payload


@app.get("/api/insights")
def insights(request: Request):
    """Ranked "change this" rules with evidence and severity (prd/17).

    ``level=team`` is the flow tax (no names); ``level=person`` adds per-person
    rules, which carry a pseudonym in ``scope`` and nothing else. Ranking is
    impact hours × confidence, and ``hours_mode`` is ``business`` when the
    tenant's calendar applies (prd/19), ``wall-clock`` otherwise.

    The ticket layer (prd/21) rides along: ``jira`` says whether the store has
    one, and the decomposition / carry-over / churn / worklog / conformance
    metrics and their rules are added when it does. A store without the Jira
    ingest reports ``available: false`` on each of them instead of zeroes.

    prd/37: ``at_stake`` is the additive headline — each cost pool is counted
    once, at its most specific rule — and every suggestion carries its
    ``at_stake`` attribution, so the list cannot be added up twice.

    prd/43: ``policy_lab`` is the Rules ↔ Policy-lab cross-check — the lab's own
    preset results (cached per store/calendar/window), the note each mapped rule
    carries, and the lab's best scenario. A store the model cannot validate
    reports ``available: false`` with the reason; the measured rules still show.

    prd/51: ``rework`` is the story-level rework aggregate — reopened, failed
    verification, review bounces and approved-but-never-merged PRs, each row a
    ticket key with its count and hours (derived from the status history and the
    PR status vectors, over the whole store).

    prd/70 F-10: ``thread_labels`` discloses which classifier produced the
    review-thread labels the comment-tax / questions metrics read — the version,
    its share of the classified threads, and a sentence the page renders. A
    ``mock-v1`` store says its labels are deterministic placeholders awaiting a
    model relabel; a real model tag is named, never guessed.

    prd/70 F-11: the payload ships only the drill-down rows the Rules page can
    render (the top ``DRILL_CAP`` in the page's own order) with the metric's
    honest ``rows_total`` / ``rows_affected`` / ``rows_scopes`` counts. At
    ``days=1882`` that is ~1 MB instead of the old 12.2 MB, and every visible
    row and count still reconciles.
    """
    unknown = _unknown_params(request, _params(ANALYSIS_PARAMS["insights"]))
    if unknown is not None:
        return unknown
    try:
        days = _days_param(request)
        level = _insight_level(request.query_params.get("level") or "team")
        caps = _size_caps(request)
    except ValueError as exc:
        return _bad_request(str(exc), valid=list(_params(ANALYSIS_PARAMS["insights"])))
    try:
        tenant, path = _tenant_of(request)
    except UnknownTenant as exc:
        return _tenant_error(exc.args[0])
    # prd/73: the Rust switch lives in _insights_payload, so every caller of
    # the analysis (this route, /api/digest/overview, /api/verdict) gets it.
    try:
        with _store_inputs(tenant, path) as inputs:
            # the advice cross-check calibrates against the store's own
            # connection; the analysis inputs never touch the bundle
            with store_conn(path) as con:
                try:
                    repo = _repo_param(request, inputs.court)
                except ValueError as exc:
                    return _bad_request(
                        str(exc),
                        valid=list(_params(ANALYSIS_PARAMS["insights"])))
                payload = _insights_payload(
                    inputs, con, tenant, path, days, level, repo, caps)
    except Exception as exc:  # noqa: BLE001
        return _store_error(exc)
    return payload


# prd/58: the constraint verdict. One entry per (tenant, store, calendar,
# window, repo, advice window). The heavy inputs — the ball court, the ticket
# layer and the prd/43 advice report — are already cached per (store, calendar,
# window), so this endpoint adds one cohort pass and one rules pass, not five
# simulations. A new ingest or a calendar edit makes the old key unreachable.
_verdict_lock = threading.Lock()
_verdict_cache: dict[tuple, dict] = {}
VERDICT_CACHE_SIZE = 32


def _attach_rule_samples(payload: dict, suggestions) -> dict:
    """Copy each rung rule's cohort size onto the ladder entry (UI-7).

    A rung rule's title is the Rules page's headline verbatim, and a headline
    like "The team spends 31% of ticket cycle time in the created → ready
    segment" carried no `n` anywhere on the Overview. The suggestions the ladder
    was built from already carry `sample` (139 stories there, 941 review threads
    for the comment tax), so one number travels instead of a second
    computation. The client prints it beside a percentage title.
    """
    samples = {
        suggestion.get("id"): suggestion.get("sample")
        for suggestion in suggestions or ()
        if isinstance(suggestion, dict) and suggestion.get("sample") is not None
    }
    if not samples:
        return payload
    for rung in payload.get("ladder") or ():
        for rule in rung.get("rules") or ():
            sample = samples.get(rule.get("id"))
            if sample is not None:
                rule["n"] = sample
    return payload


def _verdict_payload(inputs, con, tenant: str, path: Path, days,
                     repo: str | None) -> dict:
    """The verdict for one (store, calendar, window, repo), cached.

    Extracted from the route so ``/api/digest/overview`` reads **literally the
    same object** the page sends — the agreement prd/95 §"Acceptance" 3 asks
    for. Raises ``ValueError`` for an unknown repo; the route turns that into a
    400, the digest route does the same.
    """
    jira = inputs.jira
    court, jira = _repo_scope(inputs.court, jira, repo)
    # The same window /api/insights uses, so the advice cache entry (and the
    # lab note on each rung) is literally the same object.
    window = insights_rules.window_for(court, _days(days), jira)
    key = (
        tenant, str(path), _file_stamp(path), _calendar_key(tenant),
        days, repo or "", pstore.iso(window[1]),
    )
    with _verdict_lock:
        hit = _verdict_cache.get(key)
    if hit is not None:
        return hit
    cross_check = _advice_payload(
        con, tenant, path, court, jira, window, repo, adapted=inputs.adapted)
    # The ladder needs the *ranked* suggestions (titles, impact hours),
    # exactly the list Rules shows. No new metric is computed here.
    insights = _rust_insights(
        days, "team", tenant, path, repo, insights_rules.size_caps(None),
    )
    if insights is None:
        insights = insights_rules.insights(
            court, inputs.threads, window, level="team",
            bots=inputs.bots, sizes=inputs.sizes, jira=jira,
            policy_lab=cross_check,
            implied=(cross_check or {}).get("implied_yield"),
            aging=_aging_thresholds(
                tenant, path, court, jira, window, repo,
                aging_view.thresholds_mode(),
            ),
        )
    payload = verdict_view.verdict(
        court, jira, window, insights.get("suggestions") or (),
        cross_check,
    )
    # UI-7: every rung rule whose headline is a percentage carries the
    # cohort that produced it.
    _attach_rule_samples(payload, insights.get("suggestions") or ())
    payload.update({
        "tenant": tenant,
        "repo": repo,
        "assumption": court.assumption,
        **court.calendar_warning(),
    })
    with _verdict_lock:
        if len(_verdict_cache) >= VERDICT_CACHE_SIZE:
            _verdict_cache.clear()
        _verdict_cache[key] = payload
    return payload


@app.get("/api/verdict")
def verdict(request: Request):
    """The one current constraint, its holders, and the exploit → elevate ladder.

    prd/58: the station with the largest **removable** pool (live in-station wait
    + the completed stories' station hours above the station's own p85), on the
    story clock. The review detail's holders are the PR ball clock and are never
    summed with it. Every rung carries the policy lab's verdict from the *same*
    cached prd/43 advice payload ``/api/insights`` uses, and ``elevate`` is
    ``blocked`` while ``exploit`` items are still owed.

    ``available: false`` with a stated reason (never a zero-filled card) when the
    window has fewer than 20 completed stories or the largest pool is under one
    waiting week; the full ranking still travels in ``pools``. An unknown repo is
    a 400 listing the store's repos, never an empty verdict.
    """
    unknown = _unknown_params(request, _params(ANALYSIS_PARAMS["verdict"]))
    if unknown is not None:
        return unknown
    try:
        days = _days_param(request)
    except ValueError as exc:
        return _bad_request(str(exc), valid=list(_params(ANALYSIS_PARAMS["verdict"])))
    try:
        tenant, path = _tenant_of(request)
    except UnknownTenant as exc:
        return _tenant_error(exc.args[0])
    try:
        with _store_inputs(tenant, path) as inputs:
            with store_conn(path) as con:
                try:
                    repo = _repo_param(request, inputs.court)
                except ValueError as exc:
                    return _bad_request(
                        str(exc),
                        valid=list(_params(ANALYSIS_PARAMS["verdict"])),
                    )
                payload = _verdict_payload(
                    inputs, con, tenant, path, days, repo)
    except Exception as exc:  # noqa: BLE001
        return _store_error(exc)
    return JSONResponse(payload, headers={"X-Tenant": tenant})


@app.get("/api/pr-size")
def pr_size(request: Request):
    """The two PR-size distributions behind the size caps (prd/39).

    ``commits`` is a histogram of commits per PR (COMMIT objects, the same count
    the size rule uses); ``lines`` is the changed-lines histogram when the store
    captured ``lines_added``/``lines_removed`` (``available: false`` otherwise).
    Each carries bucket ``edges`` + ``counts``, the sorted raw ``values`` (so the
    UI can re-bucket exactly at any cap without a request), and the maximum.
    ``caps`` is the calibration this answer was computed at (``size_commits`` /
    ``size_lines`` override the 10 / 400 defaults), and ``large_prs`` is the
    count of PRs over either cap — the number the sliders move.

    Tenant-scoped and cached like the other analysis views: the cache key is
    ``(tenant, store version, calendar version, caps)``, so a slider move is one
    cheap re-read and an ingest run or calendar edit drops it.
    """
    unknown = _unknown_params(request, _params(ANALYSIS_PARAMS["pr-size"]))
    if unknown is not None:
        return unknown
    try:
        caps = _size_caps(request)
    except ValueError as exc:
        return _bad_request(str(exc), valid=list(_params(ANALYSIS_PARAMS["pr-size"])))
    try:
        tenant, path = _tenant_of(request)
    except UnknownTenant as exc:
        return _tenant_error(exc.args[0])
    try:
        with _store_inputs(tenant, path) as inputs:
            payload = _pr_size_payload(inputs, tenant, path, caps)
    except Exception as exc:  # noqa: BLE001
        return _store_error(exc)
    return JSONResponse(payload, headers={"X-Tenant": tenant})


# One payload per (tenant, store + calendar version, caps). The distributions
# themselves do not depend on the caps, but the "large" flag and count do; the
# entry is tiny (histograms + sorted values), so keying on the caps is simpler
# than maintaining two layers. A store/calendar change makes old entries
# unreachable, so they age out by size.
_pr_size_lock = threading.Lock()
_pr_size_cache: dict[tuple, dict] = {}
PR_SIZE_CACHE_SIZE = 64


def _pr_size_payload(inputs, tenant: str, path: Path, caps: dict) -> dict:
    cache_key = (
        tenant, _file_stamp(path), _calendar_key(tenant),
        caps["commits"], caps["lines"],
    )
    with _pr_size_lock:
        if cache_key in _pr_size_cache:
            return _pr_size_cache[cache_key]
    court = inputs.court
    jira = inputs.jira
    window = insights_rules.window_for(court, None, jira)
    payload = insights_rules.pr_size_distribution(
        court, window, inputs.sizes, caps=caps,
    )
    start, end = window
    payload.update({
        "ok": True,
        "tenant": tenant,
        "as_of": pstore.iso(court.snapshot),
        "hours_mode": court.hours_mode,
        "calendar_id": court.calendar_id,
        "assumption": court.assumption,
        "window": {
            "start": pstore.iso(start),
            "end": pstore.iso(end),
            "days": round(max(0.0, (end - start).total_seconds()) / 86400.0, 1),
        },
    })
    with _pr_size_lock:
        if len(_pr_size_cache) >= PR_SIZE_CACHE_SIZE:
            _pr_size_cache.clear()
        _pr_size_cache[cache_key] = payload
    return payload


# --------------------------------------------------------------------------- #
# the sprint portfolio (prd/100 §4): one row per sprint, one call
# --------------------------------------------------------------------------- #
def _sprint_portfolio(court, jira, window, bands: list[dict]) -> dict:
    """The comparison rows: how did the last N sprints go, in one payload.

    prd/100 §4 — one row per sprint in the window, sorted by start, the sprint
    in flight marked; each row carries the same cohort and clock labels the
    single-sprint digest uses, at row granularity. The cycle columns are
    ``analysis.trend``'s own ``cycle_median``/``cycle_p85`` sprint buckets (the
    PR created → merged cohort), and the throughput is the sprints lens' own
    delivered population, split by issue type. No new definition is introduced:
    this is the sprint analogue of ``epics``.
    """
    start, end = window
    active = next(
        (band["sprint_id"] for band in bands if band.get("state") == "active"),
        None,
    )
    if active is None:
        active = next(
            (
                band["sprint_id"] for band in bands
                if band.get("open") and not band.get("state")
                and (digest_view.sprint_stamp(band.get("start")) or end) <= end
            ),
            None,
        )
    cycle_p50: dict = {}
    cycle_p85: dict = {}
    for metric, target in (("cycle_median", cycle_p50), ("cycle_p85", cycle_p85)):
        try:
            series = trend_view.trend(court, jira, window, metric=metric,
                                      bucket="sprint")
        except ValueError:  # no bucket catalogue on this store: say so, not zero
            continue
        for point in series.get("points") or ():
            if point.get("sprint_id") is not None:
                target[point["sprint_id"]] = point
    # prd/60's delivered population, split by the store's own issue type.
    _memberships, outcomes, _boundaries = jira_analysis.sprint_outcomes(court, jira)
    spans = [
        band["sprint_id"] for band in bands
        if band.get("sprint_id") is not None
    ]
    windows = {
        band["sprint_id"]: (
            digest_view.sprint_stamp(band.get("band_start")),
            digest_view.sprint_stamp(band.get("band_end")),
        )
        for band in bands if band.get("sprint_id") is not None
    }
    delivered: dict[int, collections.Counter] = {}
    for story in getattr(jira, "stories", ()) or ():
        done_at = (outcomes.get(story.key) or {}).get("done_at")
        if done_at is None or not (outcomes.get(story.key) or {}).get("delivered"):
            continue
        kind = (getattr(story, "issue_type", None) or "unknown").lower()
        for sid in spans:
            low, high = windows[sid]
            if low is None or high is None or not (low < done_at <= high):
                continue
            delivered.setdefault(sid, collections.Counter())[kind] += 1
    rows: list[dict] = []
    for band in bands:
        if band.get("sprint_id") is None:
            continue
        score = digest_view.sprint_stamp(band.get("start"))
        band_end = digest_view.sprint_stamp(band.get("band_end"))
        if score is None:
            continue
        if score > end or (band_end is not None and band_end < start):
            continue  # outside the requested window
        state = digest_view.sprint_state(band, court)
        length = digest_view.sprint_window(court, band, state)
        closed = state == "closed"
        sprint_object = (getattr(jira, "sprints", {}) or {}).get(
            band.get("object_id") or ""
        ) or {}
        cycle = cycle_p50.get(band["sprint_id"]) or {}
        tail = cycle_p85.get(band["sprint_id"]) or {}
        throughput = dict(sorted((delivered.get(band["sprint_id"]) or {}).items()))
        rows.append({
            "sprint_id": band["sprint_id"],
            "label": jira_analysis.sprint_label(
                sprint_object or {"id": band["sprint_id"],
                                  "sprint_no": band.get("sprint_no")}
            ),
            "sprint_no": band.get("sprint_no"),
            "state": state,
            "current": band["sprint_id"] == active,
            "start": length.get("start"),
            "end": length.get("end"),
            "closed_on": length.get("closed_on"),
            "calendar_days": length.get("calendar_days"),
            "business_days": length.get("business_days"),
            # prd/100 §1: the two sprint populations, both named.
            "in_sprint": band.get("story_count") or 0,
            "in_sprint_now": band.get("current_count") or 0,
            "committed": band.get("committed") or 0,
            "adopted": band.get("adopted") or 0,
            "done": band.get("done_by_end") or 0,
            "done_points": band.get("done_points") or 0,
            "carry_in": len(band.get("carried_in") or ()),
            "carry_out": len(band.get("carried_out") or ()) if closed else None,
            "cycle_p50": cycle.get("value"),
            "cycle_p50_n": cycle.get("n"),
            "cycle_p85": tail.get("value"),
            "cycle_p85_n": tail.get("n"),
            "throughput": throughput,
            "throughput_total": sum(throughput.values()),
            "clock": digest_view.sprint_clock_block(court, state, length),
            "cohorts": digest_view.sprint_cohorts(state),
        })
    rows.sort(key=lambda row: (row["start"] or "", row["sprint_id"]))
    return {
        "basis": "as of snapshot",
        "sorted": "start",
        "current": active,
        "window": {
            "start": pstore.iso(start),
            "end": pstore.iso(end),
            "days": round(max(0.0, (end - start).total_seconds()) / 86400.0, 1),
        },
        "cohorts": {
            "in_sprint": "sprint_member (any story attached during the sprint)",
            "in_sprint_now": "sprint_current (the sprint the story is in today)",
            "done": "sprint_member, state at close (closed) / at snapshot (active)",
            "at_risk_now": "state_now, as of now",
        },
        "cycle_definition": trend_view.METRICS["cycle_median"]["definition"],
        "throughput_definition": (
            "stories delivered inside the sprint's own band (Jira done with no "
            "open PR), split by the store's issue type"
        ),
        "kinds": sorted({kind for row in rows for kind in row["throughput"]}),
        "rows": rows,
        "rows_total": len(rows),
    }


@app.get("/api/sprints")
def sprints(request: Request):
    """The sprint lens (prd/26 P6): bands, scope and carry-over.

    ``sprints`` is one band per SPRINT object over its measured window (start →
    completion, or start → snapshot while active; ``planned_end`` is the plan,
    never the band). ``scope`` counts the stories created in the window that
    were committed to a sprint against the ones that were not, and lists the
    unplanned keys. Each band carries the prd/37 ``done_by_end`` / ``done_late``
    / ``never_done`` breakdown measured at its close, and ``delivery`` is the
    per-sprint on-time verdict. ``carry_over`` is "committed to a closed sprint
    but not done by its close" (late or still open), not only an explicit
    re-add. A store with no Jira layer answers ``available: false`` with the
    reason, not zeroes.

    prd/52: ``at_risk`` is the **active** sprint's forecast — each story the
    sprint's own done-by-snapshot count does not deliver, classified as
    done-but-unmerged / stuck-on / approved-unmerged / no-live-pr, with who owes
    the wait and for how long. A store with no active sprint reports
    ``available: false`` with the reason.
    """
    unknown = _unknown_params(request, _params(ANALYSIS_PARAMS["sprints"]))
    if unknown is not None:
        return unknown
    try:
        days = _days_param(request)
    except ValueError as exc:
        return _bad_request(str(exc), valid=list(_params(ANALYSIS_PARAMS["sprints"])))
    try:
        tenant, path = _tenant_of(request)
    except UnknownTenant as exc:
        return _tenant_error(exc.args[0])
    try:
        with _store_inputs(tenant, path) as inputs:
            court = inputs.court
            jira = inputs.jira
            window = insights_rules.window_for(court, _days(days), jira)
            payload = rust_compute.sprints(
                window=window, tenant=tenant, path=path,
            )
            if payload is None:
                payload = jira_analysis.sprints(court, jira, window)
    except Exception as exc:  # noqa: BLE001
        return _store_error(exc)
    start, end = window
    bands = payload.get("sprints") or []
    # prd/26 P6 (QA 2026-12-22): a caller that names a window gets that window's
    # bands. `days` used to reach `scope` and `portfolio` only, so
    # ``?days=0`` answered with 136 bands from five years back under a
    # ``window: {days: 0}`` label, and `/api/digest/sprints` reported 14 for the
    # same 180 days. With no `days` the answer is still the store's whole list —
    # the timeline draws every band behind the lanes and asks for exactly that —
    # and `window.bands` says which of the two a caller received.
    if days is not None:
        bands = _sprint_bands_in_window(bands, window)
        payload["sprints"] = bands
        payload["count"] = len(bands)
    # prd/60: every sprint band links to the one forecast endpoint, scoped to
    # that sprint — the card never re-implements the model on the sprint payload.
    for band in bands:
        if band.get("sprint_id") is not None:
            band["forecast_url"] = (
                f"/api/forecast?target=sprint:{band['sprint_id']}"
            )
    # prd/100 §4: the comparison rows, additive to prd/26's payload so the
    # sprint page (prd/85) keeps rendering from the same response.
    portfolio = rust_compute.sprint_portfolio(
        window=window, bands_in_window=days is not None,
        tenant=tenant, path=path,
    )
    if portfolio is None:
        portfolio = _sprint_portfolio(court, jira, window, bands)
    payload["portfolio"] = portfolio
    payload.update({
        "ok": True,
        "tenant": tenant,
        "as_of": pstore.iso(court.snapshot),
        "hours_mode": court.hours_mode,
        "calendar_id": court.calendar_id,
        "assumption": court.assumption,
        **court.calendar_warning(),
        "jira": jira.summary(),
        "window": {
            "start": pstore.iso(start),
            "end": pstore.iso(end),
            "days": round(max(0.0, (end - start).total_seconds()) / 86400.0, 1),
            "bands": "window" if days is not None else "store",
        },
    })
    return JSONResponse(payload, headers={"X-Tenant": tenant})


def _sprint_bands_in_window(bands: list[dict], window) -> list[dict]:
    """The bands that belong to ``window``, with the portfolio's own rule.

    A band belongs when it overlaps the window: it had started by the window's
    end and had not ended before its start. A **dateless** band belongs to no
    window at all — it has no start, so it can neither overlap nor be placed —
    which is what `/api/digest/sprints` has always counted and why the two
    routes used to answer 3 and 32 for the same 28 days (29 of the 32 were
    unresolved references with no dates and no number). They are kept in the
    unbounded answer, marked ``dateless: true``, and counted in ``gaps``.
    A future sprint that carries no work has not run in any window either, and
    the digest never counted it.
    """
    start, end = window
    kept: list[dict] = []
    for band in bands:
        if band.get("dateless") or band.get("start") is None:
            continue
        if (band.get("state") or "") == "future" and not (
            band.get("story_count") or band.get("stories")
        ):
            continue
        began = digest_view.sprint_stamp(band.get("start"))
        if began is None:
            continue
        finished = digest_view.sprint_stamp(band.get("band_end"))
        if began > end or (finished is not None and finished < start):
            continue
        kept.append(band)
    return kept


# --------------------------------------------------------------------------- #
# forecast (prd/60): how many, by when — a seeded bootstrap over weekly counts
# --------------------------------------------------------------------------- #
# Two caches, keyed exactly like the trend's: the series once per
# (tenant, store+calendar stamp, window, repo), and the assembled forecast per
# (series key, n, periods, horizon, target). The cache exists for consistency
# (one interval per request), not speed: 10k trials × ≤26 periods is ~2 ms.
_forecast_lock = threading.Lock()
_forecast_series_cache: dict[tuple, dict] = {}
_forecast_cache: dict[tuple, dict] = {}
FORECAST_SERIES_CACHE_SIZE = 32
FORECAST_CACHE_SIZE = 128


def _forecast_answer(inputs, tenant: str, path: Path, *, days, repo,
                     target: str, n, by, horizon_weeks: int) -> dict:
    """One forecast answer for one target — the endpoint's own assembly.

    Extracted so the sprint page's payload can carry the **same** answer the
    forecast card would show, refusal sentence included (prd/85 §2: "fetched or
    its refusal verbatim"). The caches are keyed exactly as they were, so a
    sprint page and a forecast card on the same sprint cost one simulation
    between them. Raises ``ValueError`` for an unusable request.
    """
    stamp = _store_stamp(path)
    jira = inputs.jira
    court, jira = _repo_scope(inputs.court, jira, repo)
    window = insights_rules.window_for(court, _days(days), jira)
    resolved = forecast_view.resolve_request(
        court, jira, target=target, n=n, by=by, as_of=court.snapshot,
    )
    # a closed sprint is a backtest: the sample stops at its start, so the
    # model cannot see the outcome it is being asked to explain.
    cutoff = resolved.get("cutoff")
    series_window = window
    if cutoff:
        cut = forecast_view.parse_moment(cutoff)
        if cut is not None and cut > window[0]:
            series_window = (window[0], min(window[1], cut))
    series_key = (
        tenant, stamp, _calendar_key(tenant), days, repo or "", cutoff or "",
    )
    with _forecast_lock:
        cached = _forecast_series_cache.get(series_key)
    if cached is None:
        series = forecast_view.throughput(court, jira, series_window)
        wip = rust_compute.stability(
            window=series_window, tenant=tenant, path=path, repo=repo,
        )
        if wip is None:
            wip = stability_view.payload(court, jira, series_window)
        cached = (series, wip)
        with _forecast_lock:
            if len(_forecast_series_cache) >= FORECAST_SERIES_CACHE_SIZE:
                _forecast_series_cache.clear()
            _forecast_series_cache[series_key] = cached
    series, wip = cached
    forecast_key = (
        series_key, resolved["n"], resolved["periods"],
        horizon_weeks, resolved["target"], resolved["by"],
    )
    with _forecast_lock:
        hit = _forecast_cache.get(forecast_key)
    if hit is not None:
        return hit
    risk = None
    scope = resolved.get("sprint") or {}
    if scope.get("sprint_id") is not None:
        # prd/52's rows are an *adjustment*: the forecast names the items it
        # cannot see (the ceiling if they do not hold).
        lens = jira_analysis.sprints(court, jira, window)
        if lens.get("active") == scope["sprint_id"]:
            risk = lens.get("at_risk")
    payload = forecast_view.payload(
        court, jira, series_window,
        n=resolved["n"], periods=resolved["periods"],
        target=resolved["target"], by=resolved["by"],
        horizon_weeks=horizon_weeks,
        risk=risk, tenant=tenant,
        as_of=pstore.iso(court.snapshot),
        sprint=scope, delivered_now=resolved["delivered_now"],
        series=series, wip=wip,
        start=resolved["start"],
        backtest=resolved.get("backtest", False),
    )
    payload.update({
        "ok": True,
        "tenant": tenant,
        "repo": repo,
        "as_of": pstore.iso(court.snapshot),
        "hours_mode": court.hours_mode,
        "calendar_id": court.calendar_id,
        "assumption": court.assumption,
        **court.calendar_warning(),
        "jira": jira.summary() if jira is not None else None,
        "window": {
            "start": pstore.iso(window[0]),
            "end": pstore.iso(window[1]),
            "days": round(max(0.0, (window[1] - window[0]).total_seconds()) / 86400.0, 1),
        },
        "request": {
            **payload.get("request", {}),
            "confidence": "P15–P85",
            "horizon_weeks": horizon_weeks,
        },
    })
    with _forecast_lock:
        if len(_forecast_cache) >= FORECAST_CACHE_SIZE:
            _forecast_cache.clear()
        _forecast_cache[forecast_key] = payload
    return payload


@app.get("/api/forecast")
def forecast(request: Request):
    """How many of the target will land, by when — with the refusals stated.

    ``target`` is ``sprint:<id>``, ``epic:<key>`` or ``open``; ``n`` overrides
    the target's own size; ``by`` is ``sprint`` (the sprint's planned close) or
    an ISO date; ``days`` is the history window. The answer is an interval
    (P15/P50/P85), the p(reach) curve and the P85 date — or ``available:false``
    with the reason. A target (or a sprint's remaining scope) under five items
    ``delegate``s to prd/52's risk list: it is a risk question, not a throughput
    question.
    """
    unknown = _unknown_params(request, _params(ANALYSIS_PARAMS["forecast"]))
    if unknown is not None:
        return unknown
    try:
        days = _days_param(request)
        n = _int_param(request, "n", default=None, minimum=0, maximum=100_000)
        horizon_weeks = _int_param(
            request, "horizon_weeks", default=forecast_view.DEFAULT_HORIZON_WEEKS,
            minimum=1, maximum=forecast_view.MAX_HORIZON_WEEKS,
        )
        by = forecast_view.parse_by(request.query_params.get("by"))
        confidence = (
            request.query_params.get("confidence") or "p15-p85"
        ).strip().replace("–", "-").lower()
        if confidence not in ("p15-p85",):
            raise ValueError("confidence is fixed at P15–P85 for this forecast")
        target = (request.query_params.get("target") or "open").strip()
        # the sprint id is accepted as its own parameter too (a band link can be
        # `/api/forecast?sprint=3`); it maps to the one canonical target form.
        sprint_param = (request.query_params.get("sprint") or "").strip()
        if sprint_param:
            if target not in ("", "open"):
                raise ValueError("pass target=sprint:<id> or sprint=<id>, not both")
            if not sprint_param.isdigit():
                raise ValueError("sprint must be an integer sprint id")
            target = f"sprint:{sprint_param}"
    except ValueError as exc:
        return _bad_request(
            str(exc), valid=list(_params(ANALYSIS_PARAMS["forecast"]))
        )
    try:
        tenant, path = _tenant_of(request)
    except UnknownTenant as exc:
        return _tenant_error(exc.args[0])
    try:
        with _store_inputs(tenant, path) as inputs:
            try:
                repo = _repo_param(request, inputs.court)
            except ValueError as exc:
                return _bad_request(
                    str(exc), valid=list(_params(ANALYSIS_PARAMS["forecast"]))
                )
            try:
                payload = _forecast_answer(
                    inputs, tenant, path, days=days, repo=repo,
                    target=target, n=n, by=by, horizon_weeks=horizon_weeks,
                )
            except ValueError as exc:
                return _bad_request(
                    str(exc), valid=list(_params(ANALYSIS_PARAMS["forecast"]))
                )
    except Exception as exc:  # noqa: BLE001
        return _store_error(exc)
    return JSONResponse(payload, headers={"X-Tenant": tenant})


# --------------------------------------------------------------------------- #
# trend / time series (prd/50): the window metrics, one bucket at a time
# --------------------------------------------------------------------------- #
# One payload per (tenant, store + calendar version, window, bucket, metric).
# A trend is several evaluations of the same metric functions, so the answer is
# cached exactly like the other analysis views; a store or calendar change
# makes old entries unreachable.
_trend_lock = threading.Lock()
_trend_cache: dict[tuple, dict] = {}
TREND_CACHE_SIZE = 32


@app.get("/api/trend")
def trend(request: Request):
    """One headline metric as a time series, bucketed by week or sprint.

    ``metric`` is one of ``flow_efficiency`` (default), ``cycle_median``,
    ``on_time``, ``wait_hours``, ``merged``, ``open``; ``bucket`` is ``week``
    (default, Monday-aligned) or ``sprint``. Each point is **the same metric
    function the headline uses**, evaluated on the bucket's own window with the
    same cohort rule and calendar — no new definitions (prd/50). The bucket
    containing the snapshot is ``in_progress`` (its cohort is still
    accumulating), and the active sprint is named when the store has one. The
    payload carries the metric catalogue, its definition, and a summary
    (first → latest change), so the chart and the tab labels come from one
    answer. ``repo`` narrows the cohort exactly like the other analysis views
    (prd/49): the buckets are recomputed on that repo's PRs, never a silent
    whole-store series.
    """
    unknown = _unknown_params(request, _params(ANALYSIS_PARAMS["trend"]))
    if unknown is not None:
        return unknown
    try:
        days = _days_param(request)
        metric = (
            request.query_params.get("metric") or trend_view.DEFAULT_METRIC
        ).strip()
        bucket = (
            request.query_params.get("bucket") or trend_view.DEFAULT_BUCKET
        ).strip()
        if metric not in trend_view.METRICS:
            raise ValueError(f"metric must be one of {sorted(trend_view.METRICS)}")
        if bucket not in trend_view.BUCKETS:
            raise ValueError(f"bucket must be one of {sorted(trend_view.BUCKETS)}")
    except ValueError as exc:
        return _bad_request(str(exc), valid=list(_params(ANALYSIS_PARAMS["trend"])))
    try:
        tenant, path = _tenant_of(request)
    except UnknownTenant as exc:
        return _tenant_error(exc.args[0])
    try:
        with _store_inputs(tenant, path) as inputs, store_conn(path) as con:
            # prd/49 + prd/63 A1: the trend is a scope-aware view like every
            # other analysis endpoint. The repo is validated against the store
            # (an unknown one is a 400 listing the real ones) and the cohort is
            # narrowed before any bucket is evaluated, so `repo=` cannot 400 a
            # view that persists the scope.
            try:
                repo = _repo_param(request, inputs.court)
            except ValueError as exc:
                return _bad_request(str(exc), valid=list(_params(ANALYSIS_PARAMS["trend"])))
            key = (
                tenant, _store_stamp(path), _calendar_key(tenant),
                days, bucket, metric, repo or "",
            )
            with _trend_lock:
                hit = _trend_cache.get(key)
            if hit is not None:
                return JSONResponse(hit, headers={"X-Tenant": tenant})
            jira = inputs.jira
            court, jira = _repo_scope(inputs.court, jira, repo)
            window = insights_rules.window_for(court, _days(days), jira)
            wip = rust_compute.stability(
                window=window, bucket=bucket, tenant=tenant, path=path, repo=repo,
            )
            payload = trend_view.trend(
                court, jira, window, metric=metric, bucket=bucket,
                # prd/61: the team's dated changes and the calendar's own spans.
                # Annotations live in the store, so the store stamp above already
                # invalidates this cached answer after a write.
                annotations=annotation_view.load(con, repo),
                spans=annotation_view.calendar_spans(court, window),
                stability=wip,
            )
    except Exception as exc:  # noqa: BLE001
        return _store_error(exc)
    payload.update({
        "ok": True,
        "tenant": tenant,
        "repo": repo,
        "as_of": pstore.iso(court.snapshot),
        "hours_mode": court.hours_mode,
        "calendar_id": court.calendar_id,
        "assumption": court.assumption,
        **court.calendar_warning(),
        "jira": jira.summary(),
    })
    with _trend_lock:
        if len(_trend_cache) >= TREND_CACHE_SIZE:
            _trend_cache.clear()
        _trend_cache[key] = payload
    return JSONResponse(payload, headers={"X-Tenant": tenant})


# --------------------------------------------------------------------------- #
# before/after (prd/61): item-level distributions either side of a split
# --------------------------------------------------------------------------- #
# A compare is a bootstrap + rank test over item samples; it shares the trend's
# invalidation key (store stamp + calendar) and the same cache budget. The seed
# is derived from that key, so a cached and a cold call agree.
_compare_cache: dict[tuple, dict] = {}
COMPARE_CACHE_SIZE = 32


@app.get("/api/trend/compare")
def trend_compare(request: Request):
    """Did the change work? Item-level before/after around one dated split.

    ``metric`` is ``story_cycle`` or ``cycle_median``; ``split`` is the change
    date (ISO). Items created in the bucket containing the snapshot are excluded
    from both sides, open items are censored and counted, and the answer is one
    of ``better`` / ``worse`` / ``no clear change`` / ``can't tell at this n``.
    Never a bare p-value: both ``n``s and the CI travel with the verdict.
    """
    unknown = _unknown_params(request, _params(ANALYSIS_PARAMS["trend-compare"]))
    if unknown is not None:
        return unknown
    try:
        days = _days_param(request)
        metric = (
            request.query_params.get("metric") or "story_cycle"
        ).strip()
        bucket = (
            request.query_params.get("bucket") or trend_view.DEFAULT_BUCKET
        ).strip()
        if metric not in before_after_view.COMPARE_METRICS:
            raise ValueError(
                f"metric must be one of {sorted(before_after_view.COMPARE_METRICS)}"
            )
        if bucket not in trend_view.BUCKETS:
            raise ValueError(f"bucket must be one of {sorted(trend_view.BUCKETS)}")
        split = before_after_view.parse_split(request.query_params.get("split"))
    except ValueError as exc:
        return _bad_request(
            str(exc), valid=list(_params(ANALYSIS_PARAMS["trend-compare"]))
        )
    try:
        tenant, path = _tenant_of(request)
    except UnknownTenant as exc:
        return _tenant_error(exc.args[0])
    try:
        with _store_inputs(tenant, path) as inputs, store_conn(path) as con:
            try:
                repo = _repo_param(request, inputs.court)
            except ValueError as exc:
                return _bad_request(
                    str(exc),
                    valid=list(_params(ANALYSIS_PARAMS["trend-compare"])),
                )
            key = (
                tenant, _store_stamp(path), _calendar_key(tenant),
                days, bucket, metric, split.isoformat(), repo or "",
            )
            with _trend_lock:
                hit = _compare_cache.get(key)
            if hit is not None:
                return JSONResponse(hit, headers={"X-Tenant": tenant})
            jira = inputs.jira
            court, jira = _repo_scope(inputs.court, jira, repo)
            window = insights_rules.window_for(court, _days(days), jira)
            payload = before_after_view.compare_metric(
                court, jira, window,
                metric=metric, split=split, bucket=bucket,
                annotations=annotation_view.load(con, repo),
                tenant=tenant, stamp=_store_stamp(path),
                calendar_id=court.calendar_id,
            )
    except Exception as exc:  # noqa: BLE001
        return _store_error(exc)
    payload.update({
        "ok": True,
        "tenant": tenant,
        "repo": repo,
        "as_of": pstore.iso(court.snapshot),
        "hours_mode": court.hours_mode,
        "calendar_id": court.calendar_id,
        "assumption": court.assumption,
        "metrics": before_after_view.metric_ids(),
        **court.calendar_warning(),
    })
    with _trend_lock:
        if len(_compare_cache) >= COMPARE_CACHE_SIZE:
            _compare_cache.clear()
        _compare_cache[key] = payload
    return JSONResponse(payload, headers={"X-Tenant": tenant})


# --------------------------------------------------------------------------- #
# annotations (prd/61): the ONE first-party write path
# --------------------------------------------------------------------------- #
def _write_denied(request: Request) -> JSONResponse | None:
    """A browser write must be same-origin (prd/61's one write path).

    Reads are public on this local tool; a write is not. A cross-site page can
    make a browser POST/PUT/DELETE to ``127.0.0.1`` even though CORS stops it
    reading the answer, so the Origin is checked before anything is stored.
    ``curl`` (no Origin) keeps working, exactly like the rest of the suite.
    """
    if _origin_allowed(request.headers.get("origin"), request.headers.get("host")):
        return None
    return JSONResponse(
        status_code=403,
        content={"ok": False, "error": "cross-origin writes are not allowed"},
    )


def _annotation_write_error(exc: Exception) -> JSONResponse:
    if isinstance(exc, (StoreReadOnly, PermissionError)):
        return JSONResponse(
            status_code=409,
            content={
                "ok": False,
                "unavailable": True,
                "error": "this store is read-only (a mirror install still reads annotations)",
            },
        )
    if isinstance(exc, StoreBusy):
        return JSONResponse(
            status_code=503,
            content={"ok": False, "error": "the store is being written right now",
                     "retryable": True},
            headers={"Retry-After": "1"},
        )
    return _store_error(exc)


@app.get("/api/annotations")
def annotations_list(request: Request):
    """The team's dated changes and the closed vocabulary (prd/61)."""
    unknown = _unknown_params(request, _params(ANALYSIS_PARAMS["annotations"]))
    if unknown is not None:
        return unknown
    try:
        tenant, path = _tenant_of(request)
    except UnknownTenant as exc:
        return _tenant_error(exc.args[0])
    repo = (request.query_params.get("repo") or "").strip() or None
    try:
        with store_conn(path) as con:
            entries = annotation_view.load(con, repo)
    except Exception as exc:  # noqa: BLE001
        return _store_error(exc)
    return JSONResponse(
        {
            "ok": True,
            "tenant": tenant,
            "repo": repo,
            "annotations": entries,
            "kinds": annotation_view.catalogue(),
        },
        headers={"X-Tenant": tenant},
    )


@app.post("/api/annotations")
async def annotations_create(request: Request):
    """Record one annotation. 400 only for the closed-vocabulary ``kind``.

    The optional ``note`` is first-party free text (the team's own words), stored
    verbatim in the allowlisted ``annotations`` table — never the event log,
    never the classifier (prd/02 "Scope").
    """
    denied = _write_denied(request)
    if denied is not None:
        return denied
    unknown = _unknown_params(request, _params(()))
    if unknown is not None:
        return unknown
    try:
        tenant, path = _tenant_of(request)
    except UnknownTenant as exc:
        return _tenant_error(exc.args[0])
    body = await _json_body(request)
    if body is None:
        return _bad_request("invalid json")
    try:
        clean = annotation_view.validate(body)
    except annotation_view.AnnotationError as exc:
        return _bad_request(str(exc), valid=[kind["id"] for kind in annotation_view.catalogue()])
    try:
        with _annotation_write_lock:
            with store_write_conn(path) as con:
                con.execute("BEGIN")
                try:
                    entry = annotation_view.save(con, clean)
                    con.execute("COMMIT")
                except Exception:
                    con.execute("ROLLBACK")
                    raise
    except Exception as exc:  # noqa: BLE001
        return _annotation_write_error(exc)
    _bump_store_stamp(path)
    return JSONResponse(
        {"ok": True, "tenant": tenant, "annotation": entry},
        status_code=201,
        headers={"X-Tenant": tenant},
    )


@app.delete("/api/annotations/{annotation_id}")
def annotations_delete(annotation_id: str, request: Request):
    """Delete one annotation (a two-step inline confirm in the UI, prd/61)."""
    denied = _write_denied(request)
    if denied is not None:
        return denied
    unknown = _unknown_params(request, _params(()))
    if unknown is not None:
        return unknown
    try:
        tenant, path = _tenant_of(request)
    except UnknownTenant as exc:
        return _tenant_error(exc.args[0])
    try:
        with _annotation_write_lock:
            with store_write_conn(path) as con:
                con.execute("BEGIN")
                try:
                    deleted = annotation_view.delete(con, annotation_id.strip())
                    con.execute("COMMIT")
                except Exception:
                    con.execute("ROLLBACK")
                    raise
    except Exception as exc:  # noqa: BLE001
        return _annotation_write_error(exc)
    if not deleted:
        return JSONResponse(
            status_code=404,
            content={"ok": False, "error": f"no annotation {annotation_id!r} in this store"},
            headers={"X-Tenant": tenant},
        )
    _bump_store_stamp(path)
    return JSONResponse(
        {"ok": True, "tenant": tenant, "deleted": annotation_id},
        headers={"X-Tenant": tenant},
    )


# --------------------------------------------------------------------------- #
# policy lab (prd/23): calibrate the model from the store, run one scenario
# --------------------------------------------------------------------------- #
_sim_lock = threading.Lock()
_sim_cache: dict = {}
SIM_CACHE_SIZE = 64


@app.get("/api/simulate")
def simulate(request: Request):
    """Calibrated discrete-event model + validation gate + one scenario A/B.

    ``scenario`` is a JSON object of policy knobs (``wip_limit``, ``sentinels``,
    ``review_sla_hours``, ``size_cap_commits``, ``stack_depth_cap``,
    ``review_first``). Omitted means "baseline only". The response always
    carries ``validation``; when the baseline does not reproduce the historical
    cycle-time median within ``tolerance`` (±20 % by default) the scenario is
    **not run** and ``blocked`` says why — a confident-looking wrong number is
    worse than no number (prd/23 §"Validation gate").
    """
    unknown = _unknown_params(request, _params(ANALYSIS_PARAMS["simulate"]))
    if unknown is not None:
        return unknown
    try:
        days = _days_param(request)
        seed = _int_param(request, "seed", default=policy_lab.DEFAULT_SEED, minimum=0)
        replications = _int_param(
            request, "replications", default=policy_lab.DEFAULT_REPLICATIONS,
            minimum=1, maximum=policy_lab.MAX_REPLICATIONS,
        )
        tolerance = _num_param(
            request, "tolerance", default=policy_lab.DEFAULT_TOLERANCE,
            minimum=0.01, maximum=1.0,
        )
        raw = request.query_params.get("scenario")
        if raw:
            try:
                body = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise ValueError(f"scenario is not valid JSON ({exc.msg})") from None
            scenario = policy_lab.Scenario.from_dict(body)
        else:
            scenario = None
    except policy_lab.SimulationError as exc:
        return _bad_request(str(exc), valid=list(_params(ANALYSIS_PARAMS["simulate"])))
    except ValueError as exc:
        return _bad_request(str(exc), valid=list(_params(ANALYSIS_PARAMS["simulate"])))
    try:
        tenant, path = _tenant_of(request)
    except UnknownTenant as exc:
        return _tenant_error(exc.args[0])
    key = (
        tenant, _file_stamp(path), _calendar_key(tenant), days,
        (request.query_params.get("repo") or "").strip(),
        raw or "", seed, replications, tolerance,
    )
    with _sim_lock:
        hit = _sim_cache.get(key)
    if hit is not None:
        return JSONResponse(hit)
    try:
        with _store_inputs(tenant, path) as inputs, store_conn(path) as con:
            try:
                repo = _repo_param(request, inputs.court)
            except ValueError as exc:
                return _bad_request(str(exc), valid=list(_params(ANALYSIS_PARAMS["simulate"])))
            # the calibration excludes the store's bot actors from the reviewer
            # pool by default (FR-7): a service account is not capacity to staff
            jira = inputs.jira
            # prd/49: the lab calibrates on the repo's own cohort.
            court, jira = _repo_scope(inputs.court, jira, repo)
            window = analyse.window_from_events(court, _days(days))
            # prd/68 F-04: a Jira-only store has no PR intervals, so the court
            # window collapses to the snapshot — every Jira measurement (the
            # refinement segment included) then reads as empty and the lab
            # claims "no Jira layer". Calibrate on the story-extended window
            # the Rules page already uses when the court window is degenerate.
            if window[1] <= window[0]:
                window = insights_rules.window_for(court, _days(days), jira)
            refinement = jira_analysis.refinement_cost(court, jira, window)
            # the lab reads its court surface from the extension's columns when
            # the flag is on; the DuckDB-backed court remains the fallback
            calibration_court = court if inputs.adapted else (
                rust_compute.court_adapter(
                    window=window, repo=repo, tenant=tenant, path=path,
                ) or court
            )
            calibration = policy_lab.calibrate(
                calibration_court, window, conn=con, refinement=refinement,
            )
            # prd/62: the measured stability panel travels with the comparison so
            # the guardrail's held-constant baselines are the panel's numbers —
            # measured on the Rules page's own window, so the two surfaces agree.
            stability = jira_analysis.stability(
                court, jira, insights_rules.window_for(court, _days(days), jira)
            )
            payload = policy_lab.simulate(
                calibration, scenario, seed=seed, tolerance=tolerance,
                replications=replications, held_constant=stability,
            )
    except Exception as exc:  # noqa: BLE001
        return _store_error(exc)
    payload["tenant"] = tenant
    payload["calendar_id"] = court.calendar_id
    payload["repo"] = repo
    payload["params"] = {
        "days": days, "seed": seed, "replications": replications,
        "tolerance": tolerance,
        "repo": repo,
        "scenario": scenario.as_dict() if scenario else None,
    }
    with _sim_lock:
        if len(_sim_cache) >= SIM_CACHE_SIZE:
            _sim_cache.clear()
        _sim_cache[key] = payload
    return JSONResponse(payload)


# --------------------------------------------------------------------------- #
# harness: eval + screenshot (curl-drivable, local-only, token-gated — SEC-2)
# --------------------------------------------------------------------------- #
MAX_TIMEOUT = 300.0


def _hostname(value: str | None) -> str:
    """The bare host from a Host header or an Origin URL (no port, no scheme)."""
    text = (value or "").strip().lower()
    if "://" in text:
        text = text.split("://", 1)[1]
    text = text.split("/", 1)[0]
    if text.startswith("["):                      # [::1]:8766
        return text[1:].split("]", 1)[0]
    if text.count(":") == 1:                      # host:port
        return text.split(":", 1)[0]
    return text


def _is_loopback(host: str | None) -> bool:
    return _hostname(host) in LOOPBACK_HOSTS


def harness_token() -> str:
    """The shared secret for the eval/screenshot bridge.

    ``MEGASPEED_HARNESS_TOKEN`` wins and touches no file; otherwise the token
    lives in ``MEGASPEED_HARNESS_TOKEN_FILE`` (default
    ``<tenants-dir>/.harness-token``) so a local tool can read it without the
    server printing the secret into a log. The file is the source of truth when
    it already holds a token: a second server on the same directory (a
    throwaway one on another port, say) adopts that token instead of
    overwriting it, so it cannot invalidate the live server's token.
    """
    token = (os.environ.get(HARNESS_TOKEN_ENV) or "").strip()
    if token:
        return token
    global _auto_token
    with _auto_token_lock:
        if _auto_token is None:
            _auto_token = _token_for_process()
        return _auto_token


def harness_token_file() -> Path:
    override = (os.environ.get(HARNESS_TOKEN_FILE_ENV) or "").strip()
    if override:
        return Path(override).expanduser()
    return TENANTS_DIR / ".harness-token"


def _token_for_process() -> str:
    """This process's token: publish a fresh one, or share the file's.

    Create the file exclusively and the first writer wins; anyone who loses the
    race (or starts later against an existing file) uses the token already
    there. Never fail a request over the file: an unusable path just means the
    token stays in memory for this process.
    """
    path = harness_token_file()
    token = secrets.token_urlsafe(32)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return _read_token_file(path) or token
    except OSError:
        return token
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(token)
    os.chmod(path, 0o600)
    if LOG:
        print(f"megaspeed: harness token written to {path}", file=sys.stderr)
    return token


def _read_token_file(path: Path) -> str | None:
    """The token an existing file holds, if it is safe to adopt it."""
    try:
        # O_NOFOLLOW: never follow a symlink planted in the tenant directory.
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return None
    with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
            return None  # a device/foreign file: not our secret to adopt
        token = handle.read(512).strip()
    return token if token.isascii() and 16 <= len(token) <= 512 else None


def _presented_token(headers, query=None) -> str:
    """The token a client presented: header, bearer auth, or ``?token=``."""
    value = (headers.get(TOKEN_HEADER) or "").strip()
    if value:
        return value
    authorization = (headers.get("authorization") or "").strip()
    if authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    if query is not None:
        return str(query.get("token") or "").strip()
    return ""


def _token_ok(presented: str) -> bool:
    expected = harness_token()
    return bool(presented) and presented.isascii() and secrets.compare_digest(presented, expected)


def _direct_loopback(client_host: str | None, host_header: str | None, headers) -> bool:
    """A direct request to a loopback address, not one proxied in from outside."""
    if not _is_loopback(client_host) or not _is_loopback(host_header):
        return False
    return not any((headers.get(name) or "").strip() for name in PROXY_HEADERS)


def _harness_denied(request: Request) -> JSONResponse | None:
    """403 for a non-local caller, 401 for a local caller without the token."""
    client = request.client.host if request.client else ""
    if not _direct_loopback(client, request.headers.get("host"), request.headers):
        return JSONResponse(
            status_code=403,
            content={
                "ok": False,
                "error": "the eval/screenshot bridge is local-only "
                         "(loopback client and Host, no proxy in front)",
                "hint": "run the browser harness against 127.0.0.1, not the public name",
            },
        )
    if not _token_ok(_presented_token(request.headers, request.query_params)):
        return JSONResponse(
            status_code=401,
            content={
                "ok": False,
                "error": "harness token required",
                "hint": f"send {TOKEN_HEADER}: <token> — set {HARNESS_TOKEN_ENV} or read "
                        f"{harness_token_file()}",
            },
        )
    return None


def _origin_allowed(origin: str | None, host: str | None) -> bool:
    """Cross-site websocket protection.

    A browser always sends ``Origin`` on a websocket handshake and a page cannot
    forge it, so ``Origin`` must name the host the socket addressed (same
    origin) or be an explicitly allowed origin. ``MEGASPEED_WS_ORIGINS``
    overrides the default with a comma-separated allowlist (``*`` allows any).
    A non-browser client may omit ``Origin``; it is then a notification-only
    client, never a trusted one.
    """
    if not origin:
        return True
    allowed = [
        entry.strip().rstrip("/")
        for entry in (os.environ.get(HARNESS_ORIGINS_ENV) or "").split(",")
        if entry.strip()
    ]
    if allowed:
        return "*" in allowed or origin.strip().rstrip("/") in allowed
    origin_host = _hostname(origin)
    return bool(origin_host) and (
        origin_host == _hostname(host) or origin_host in LOOPBACK_HOSTS
    )


def _ws_trusted(ws: WebSocket) -> bool:
    """May this websocket receive and answer eval frames?"""
    if _token_ok(_presented_token(ws.headers, ws.query_params)):
        return True
    # The UI page cannot carry a token. A same-origin page served over loopback
    # *is* the browser the harness exists to drive; a page served from a public
    # name is not trusted, so a remote deployment has no bridge at all.
    origin = ws.headers.get("origin")
    client = ws.client.host if ws.client else ""
    host = ws.headers.get("host")
    return bool(origin) and _direct_loopback(client, host, ws.headers) and (
        _hostname(origin) == _hostname(host)
    )



def _body_timeout(body: dict, default: float) -> float:
    """``timeout`` as a positive, finite number of seconds (BUG-08).

    A numeric string ("10") is accepted because curl users type one; anything
    else is a 400, never a ``ValueError`` traceback.
    """
    raw = body.get("timeout")
    if raw is None or raw == "":
        return default
    if isinstance(raw, bool):
        raise ValueError("timeout must be a number of seconds")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise ValueError("timeout must be a number of seconds") from None
    if not math.isfinite(value):
        raise ValueError("timeout must be a finite number of seconds")
    if value <= 0:
        raise ValueError("timeout must be positive")
    return min(value, MAX_TIMEOUT)


def _body_text(body: dict, name: str, *, default: str | None = None,
               allow_number: bool = False) -> str:
    """A non-empty string field, or a clear 400 message."""
    raw = body.get(name)
    if raw is None or raw == "":
        if default is None:
            raise ValueError(f"{name} required")
        return default
    if isinstance(raw, str):
        text = raw.strip()
    elif allow_number and isinstance(raw, (int, float)) and not isinstance(raw, bool):
        text = str(raw)
    else:
        raise ValueError(f"{name} must be a string")
    if not text:
        raise ValueError(f"{name} must not be empty")
    return text


@app.post("/api/eval")
async def eval_js(request: Request):
    denied = _harness_denied(request)
    if denied is not None:
        return denied
    body = await _json_body(request)
    if body is None:
        return _bad_request("invalid json")
    if not isinstance(body, dict):
        return _bad_request("body must be a JSON object, e.g. {\"code\": \"1+1\"}")
    try:
        code = _body_text(body, "code", allow_number=True)
        timeout = _body_timeout(body, 10.0)
    except ValueError as exc:
        return _bad_request(str(exc), valid=["code", "timeout"])
    return await bridge.eval(code, timeout)


def _shot_path(raw: str) -> Path:
    """Resolve ``out`` inside :data:`SHOT_DIR` or refuse it (BUG-08).

    A bare file name is relative to the screenshot directory; an absolute path
    must land inside it. Symlinks are resolved first, so neither ``..`` nor a
    symlink can escape, and the directory is created lazily by the caller.
    """
    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        candidate = SHOT_DIR / candidate
    resolved = candidate.resolve()
    try:
        resolved.relative_to(SHOT_DIR)
    except ValueError:
        raise ValueError(
            f"out must stay inside the screenshot directory ({SHOT_DIR}); "
            "pass a file name only"
        ) from None
    if resolved == SHOT_DIR:
        raise ValueError("out must be a file inside the screenshot directory")
    if resolved.suffix.lower() != ".png":
        resolved = resolved.with_suffix(resolved.suffix + ".png" if resolved.suffix else ".png")
        try:
            resolved.relative_to(SHOT_DIR)
        except ValueError:  # pragma: no cover - only reachable via odd suffix tricks
            raise ValueError("out must stay inside the screenshot directory") from None
    return resolved


@app.post("/api/screenshot")
async def screenshot(request: Request):
    denied = _harness_denied(request)
    if denied is not None:
        return denied
    body = await _json_body(request)
    if body is None:
        return _bad_request("invalid json")
    if not isinstance(body, dict):
        return _bad_request("body must be a JSON object, e.g. {\"selector\": \".app\"}")
    try:
        selector = _body_text(body, "selector", default=".app")
        timeout = _body_timeout(body, 30.0)
        out = body.get("out")
        if out not in (None, ""):
            if not isinstance(out, str):
                raise ValueError("out must be a file name inside the screenshot directory")
            path = _shot_path(out)
        else:
            path = None
    except ValueError as exc:
        return _bad_request(str(exc), valid=["selector", "out", "timeout"])

    result = await bridge.screenshot(selector, timeout)
    if not result.get("ok"):
        return result
    data = result["data"]
    raw = base64.b64decode(data)
    response = {
        "ok": True,
        "selector": selector,
        "mime": "image/png",
        "bytes": len(raw),
        "data": data,
    }
    if path is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
        response["out"] = str(path)
    return response


async def _json_body(request: Request):
    try:
        raw = await request.body()
        return json.loads(raw or b"{}")
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None


# --------------------------------------------------------------------------- #
# the flexible query layer (prd/96, phase 0/1)
# --------------------------------------------------------------------------- #
QUERY_BUDGET_SECONDS = max(0.1, float(os.environ.get("MEGASPEED_QUERY_BUDGET", "2.0")))
QUERY_CACHE_SIZE = 64
QUERY_BUNDLE_LRU = 2

#: Two concurrent queries; excess is a retryable 429 (§9.6). A Python metric
#: function cannot be cancelled, so the deadline is cooperative between stages.
_query_semaphore = threading.BoundedSemaphore(2)
_query_result_lock = threading.Lock()
_query_result_cache: "OrderedDict[tuple, dict]" = collections.OrderedDict()
_query_bundle_lock = threading.Lock()
_query_bundle_cache: "OrderedDict[tuple, object]" = collections.OrderedDict()
_query_bundle_flight: dict[tuple, threading.Lock] = {}


def _host_name(value: str | None) -> str:
    text = str(value or "").strip().lower()
    if text.startswith("["):  # [::1]:8766
        return text[1:].split("]", 1)[0]
    return text.rsplit(":", 1)[0] if ":" in text else text


def _query_origin_ok(request: Request) -> bool:
    """Same-origin only: loopback Host and a matching Origin when present."""
    hostname = _host_name(request.headers.get("host"))
    if hostname not in LOOPBACK_HOSTS:
        return False
    origin = request.headers.get("origin")
    if origin:
        from urllib.parse import urlparse

        origin_host = (urlparse(origin).hostname or "").lower()
        if origin_host != hostname:
            return False
    return True


def _query_json_type(request: Request) -> bool:
    content_type = request.headers.get("content-type", "")
    return content_type.split(";", 1)[0].strip().lower() == "application/json"


def _query_tenant(request: Request):
    """(tenant, path, tenant_source) or an error response."""
    try:
        tenant, path = _tenant_of(request)
    except UnknownTenant as exc:
        return None, None, None, _tenant_error(exc.args[0])
    source = "request" if request.query_params.get(TENANT_PARAM) else "default"
    return tenant, path, source, None


def _catalog_snapshot(con):
    row = con.execute("SELECT max(as_of) FROM ingest_runs").fetchone()
    if row and row[0]:
        return pstore.to_naive_utc(row[0])
    row = con.execute("SELECT max(ts) FROM events").fetchone()
    return pstore.to_naive_utc(row[0]) if row and row[0] else None


def _query_bundle_key(tenant: str, path: Path) -> tuple:
    return (tenant, _file_stamp(path), _calendar_key(tenant))


def _query_bundle(con, tenant: str, path: Path):
    """Per-tenant LRU 2 with a per-key single-flight build (§9.6).

    The digest layer's ``_analysis_bundle`` keeps its own one-entry cache and
    its semantics are untouched; this wrapper adds the per-tenant retention and
    the single-flight guard the query protocol promises. A second cold query
    for the same key waits for the first build instead of paying it twice.
    """
    key = _query_bundle_key(tenant, path)
    with _query_bundle_lock:
        hit = _query_bundle_cache.get(key)
        if hit is not None:
            _query_bundle_cache.move_to_end(key)
            return hit
        flight = _query_bundle_flight.setdefault(key, threading.Lock())
    with flight:
        with _query_bundle_lock:
            hit = _query_bundle_cache.get(key)
            if hit is not None:
                _query_bundle_cache.move_to_end(key)
                return hit
        bundle = _analysis_bundle(con, tenant, path)
        with _query_bundle_lock:
            _query_bundle_cache[key] = bundle
            _query_bundle_cache.move_to_end(key)
            while len(_query_bundle_cache) > QUERY_BUNDLE_LRU:
                _query_bundle_cache.popitem(last=False)
            _query_bundle_flight.pop(key, None)
        return bundle


def _query_inputs(con, tenant: str, path: Path):
    """The query layer's court/Jira/threads/sizes: the adapters, else the bundle.

    ``_query_bundle`` stays the flag-off/refusal fallback, with its LRU and
    single-flight; the adapter path never builds it.
    """
    adapted = rust_compute.store_inputs(tenant=tenant, path=path)
    if adapted is not None:
        return adapted
    return _BundleInputs(_query_bundle(con, tenant, path), con)


def _query_cache_key(tenant: str, bundle_key: tuple, document: dict,
                     tenant_source: str = "request") -> tuple:
    return (
        tenant, bundle_key, tenant_source, query_layer.registry.CATALOG_VERSION,
        query_layer.canonical(document),
    )


def _query_result_get(key: tuple) -> dict | None:
    with _query_result_lock:
        hit = _query_result_cache.get(key)
        if hit is not None:
            _query_result_cache.move_to_end(key)
        return hit


def _query_result_put(key: tuple, envelope: dict) -> None:
    with _query_result_lock:
        _query_result_cache[key] = envelope
        _query_result_cache.move_to_end(key)
        while len(_query_result_cache) > QUERY_CACHE_SIZE:
            _query_result_cache.popitem(last=False)


def _query_log(*, shape, metrics, code, ms, size, tenant: str) -> None:
    """One structured line per query; never a filter value (§9.6)."""
    if not LOG:
        return
    print(
        "megaspeed: query "
        + json.dumps({
            "shape": shape,
            "metrics": list(metrics or ()),
            "code": code,
            "ms": int(ms),
            "bytes": int(size),
            "tenant": tenant,
        }, separators=(",", ":")),
        file=sys.stderr,
    )


def _with_cohort_names(projection: dict) -> dict:
    """Name the cohort dimensions in the index (prd/100 §1).

    The full block does not fit the 4 KB describe budget next to the registry's
    rows, so the index carries the **names** (enough to ask for one) and
    ``section=cohorts`` carries the detail. The dimension list stays unchanged
    for the same reason.
    """
    names = sorted(
        set(projection.get("dimensions") or ())
        | set(query_layer.catalog_cohort_dimensions()["dimensions"])
    )
    return {**projection, "dimensions": names}


@app.get("/api/query/catalog")
def query_catalog(request: Request):
    """The registry projection the plugin forwards as ``describe`` (§9.1)."""
    valid = ("section", "name", "offset", TENANT_PARAM)
    unknown = _unknown_params(request, valid)
    if unknown is not None:
        return unknown
    section = request.query_params.get("section", "index")
    name = request.query_params.get("name")
    tenant, path, source, error = _query_tenant(request)
    if error is not None:
        return error
    if section == "metric" and name and name not in query_layer.registry.METRICS:
        return JSONResponse(status_code=400, content={
            "ok": False, "code": "unknown_metric",
            "error": f"unknown metric {name!r}",
            "path": "name", "valid": list(query_layer.registry.METRICS),
        })
    if section == "values" and name not in query_layer.registry.VALUE_SETS:
        return JSONResponse(status_code=400, content={
            "ok": False, "code": "invalid_document",
            "error": f"unknown value set {name!r}",
            "path": "name", "valid": list(query_layer.registry.VALUE_SETS),
        })
    if section == "values" and name == "annotation":
        pass  # implemented in phase 4: read the store's own annotations below
    try:
        with store_conn(path) as con:
            offset = _int_param(request, "offset", 0, minimum=0) or 0
            if "offset" in request.query_params and (
                section != "values" or name == "annotation"
            ):
                return _bad_request(
                    "offset is only meaningful for a paged value set "
                    "(values person/sprint)",
                    code="invalid_document", path="offset",
                )
            snapshot = _catalog_snapshot(con)
            if section == "values" and name == "annotation":
                entries = annotation_view.load(con)
                projection = query_facts.describe_annotations(entries)
                projection.update({
                    "section": "values", "name": "annotation",
                    "values": projection.pop("annotations"),
                })
            elif section == "annotations":
                projection = query_facts.describe_annotations(
                    annotation_view.load(con),
                )
            elif section == "cohorts":
                # prd/100: the cohort vocabulary is the query path's, not the
                # registry's, so it is served from its single definition. It has
                # its own section because the full block does not fit the 4 KB
                # describe budget (prd/96 §9.1).
                projection = {
                    "section": "cohorts",
                    **query_layer.catalog_cohort_dimensions(),
                }
            elif section == "values":
                inputs = _query_inputs(con, tenant, path)
                projection = query_facts.describe_values(
                    name, inputs.court, inputs.jira, offset=offset,
                )
            else:
                projection = query_layer.registry.catalog(section, name)
                if section == "index":
                    projection = _with_cohort_names(projection)
    except KeyError:
        if section == "entity":
            return _bad_request(
                f"unknown entity {name!r}",
                code="invalid_document",
                valid=list(query_layer.registry.ENTITY_FIELDS)
                + [point for point in query_layer.registry.POINT_ENTITIES
                   if point not in query_layer.registry.ENTITY_FIELDS],
            )
        return _bad_request(
            f"unknown catalog section {section!r}",
            code="invalid_document",
            valid=["index", "metric", "dimensions", "shapes", "entity",
                   "values", "annotations", "cohorts"],
        )
    except ValueError as exc:
        return _bad_request(str(exc), code="invalid_document")
    except Exception as exc:  # noqa: BLE001
        return _store_error(exc)
    if projection.get("implemented") is False:
        return JSONResponse(status_code=400, content={
            "ok": False, "code": "not_implemented",
            "error": projection["reason"],
            "section": section, "phase": projection["phase"],
            "hint": "the catalog still lists the dimension names",
        })
    payload = {
        "ok": True,
        **projection,
        "catalog_version": query_layer.registry.CATALOG_VERSION,
        "document_version": query_layer.registry.DOCUMENT_VERSION,
        "limits": query_layer.registry.limits(),
        "as_of": pstore.iso(snapshot),
        "tenant": tenant,
        "tenant_source": source,
    }
    if source == "default":
        payload["caveats"] = [
            f"tenant defaulted to {tenant!r}; pass ?tenant= to be explicit"
        ]
    return JSONResponse(payload, headers={"X-Tenant": tenant})


#: Dimensions whose answer is built from the court/ticket layer rather than the
#: samples themselves (epics, sprints, the absence flags and the membership
#: cohorts). A document that names one keeps the bundle path.
_SAMPLE_FORBIDDEN_DIMS = frozenset({"epic", "sprint"}) | frozenset(
    query_layer.registry.ABSENCE_DIMENSIONS
) | frozenset(query_layer.COHORT_DIMENSIONS)


def _sample_document(document: dict) -> bool:
    """Can the extension's samples answer this document with no bundle?

    The document API (validation, filters, aggregations) runs unchanged on a
    stub court; only the metrics must all be sample-served, the shape must read
    samples, and no dimension may need the court/ticket layer.
    """
    if document.get("shape") not in ("aggregate", "series", "compare"):
        return False
    metrics = [
        entry.get("name") for entry in document.get("metrics") or ()
        if isinstance(entry, dict) and entry.get("name")
    ]
    if not metrics or any(
            name not in query_facts.RUST_SAMPLES for name in metrics):
        return False
    if document.get("clip") or document.get("reference"):
        return False
    if (document.get("compare") or {}).get("mode") == "annotation":
        return False
    if (document.get("bucket") or "") == "sprint":
        return False
    used: set[str] = set()
    for entry in document.get("group_by") or ():
        if isinstance(entry, dict) and entry.get("dim"):
            used.add(entry["dim"])
    used.update(key for key in (document.get("filters") or {}) if isinstance(key, str))
    used.update(name for name in document.get("order_by") or () if isinstance(name, str))
    return not (used & _SAMPLE_FORBIDDEN_DIMS)


def _query_sample_envelope(document: dict, tenant: str, path: Path,
                           source: str, metric_names: list[str]):
    """The sample-only fast path: no DuckDB bundle when the extension answers.

    Returns ``None`` when the flag is off, the document needs the bundle, or the
    extension refuses — the caller then runs the ordinary path unchanged.
    """
    if not (_sample_document(document) and rust_compute.enabled()):
        return None
    context = rust_compute.query_context(tenant=tenant, path=path)
    if context is None:
        return None
    snapshot = datetime(1970, 1, 1) + timedelta(microseconds=int(context["snapshot"]))
    bundle_key = _query_bundle_key(tenant, path)
    cache_key = _query_cache_key(tenant, bundle_key, document, tenant_source=source)
    cached = _query_result_get(cache_key)
    if cached is not None:
        return cached
    floor = context.get("floor")
    court = rust_court.sample_court(
        snapshot,
        None if floor is None
        else datetime(1970, 1, 1) + timedelta(microseconds=int(floor)),
        bool(context.get("calendar", True)),
    )
    deadline = time.monotonic() + QUERY_BUDGET_SECONDS
    with rust_compute.query_session(tenant, path, tuple(metric_names)):
        envelope = query_layer.execute(
            document, court=court, data=None, snapshot=snapshot, tenant=tenant,
            tenant_source=source, deadline=deadline,
        )
    query_layer.trim_to_budget(
        envelope, query_layer.WIRE_BYTES - query_layer.ENVELOPE_RESERVE,
    )
    _query_result_put(cache_key, envelope)
    return envelope


@app.post("/api/query")
async def query_run(request: Request):
    """Execute one aggregate/series document over the cached bundle (§9.2)."""
    started = time.monotonic()
    shape = None
    metric_names: list[str] = []
    tenant = ""
    if not _query_origin_ok(request):
        _query_log(shape=shape, metrics=metric_names, code="bad_origin",
                   ms=0, size=0, tenant=tenant)
        return JSONResponse(status_code=403, content={
            "ok": False, "code": "bad_origin",
            "error": "cross-origin query refused; Host must be loopback and "
                     "Origin must match",
        })
    if not _query_json_type(request):
        return JSONResponse(status_code=400, content={
            "ok": False, "code": "invalid_document",
            "error": "Content-Type must be application/json",
            "path": "document",
        })
    if not _query_semaphore.acquire(blocking=False):
        _query_log(shape=shape, metrics=metric_names, code="busy",
                   ms=0, size=0, tenant=tenant)
        return JSONResponse(
            status_code=429,
            content={"ok": False, "code": "busy",
                     "error": "two queries are already running",
                     "retry_after_ms": 250},
            headers={"Retry-After": "1"},
        )
    try:
        tenant, path, source, error = _query_tenant(request)
        if error is not None:
            return error
        try:
            document = await request.json()
        except Exception:  # noqa: BLE001 - malformed JSON is a 400, not a 500
            document = None
        if not isinstance(document, dict):
            return JSONResponse(status_code=400, content={
                "ok": False, "code": "invalid_document",
                "error": "the body must be a JSON object", "path": "document",
            })
        shape = document.get("shape")
        raw_metrics = document.get("metrics")
        if isinstance(raw_metrics, list):
            metric_names = [
                item.get("name") for item in raw_metrics
                if isinstance(item, dict) and item.get("name")
            ]
        # The samples-only fast path: when the extension can answer every
        # metric and no dimension needs the court, the query runs on a stub
        # court and the DuckDB bundle is never built (one court load cold, not
        # two). The guard keeps the ordinary path for everything else.
        envelope = None
        try:
            envelope = _query_sample_envelope(
                document, tenant, path, source, metric_names,
            )
        except query_layer.QueryError as exc:
            ms = int((time.monotonic() - started) * 1000)
            _query_log(shape=shape, metrics=metric_names, code=exc.code,
                       ms=ms, size=0, tenant=tenant)
            return JSONResponse(status_code=exc.status, content=exc.body())
        except Exception as exc:  # noqa: BLE001
            envelope = None
        # prd/98 Part B: the 2 s budget prices the query, not the one-time cold
        # build. A 72 MB store needs ~4 s to build the first bundle; charging
        # that to the deadline made the first morning call fail with
        # ``deadline_exceeded``. The deadline starts once the bundle is warm.
        try:
            if envelope is None:
                with store_conn(path) as con:
                    inputs = _query_inputs(con, tenant, path)
                    deadline = time.monotonic() + QUERY_BUDGET_SECONDS
                    bundle_key = _query_bundle_key(tenant, path)
                    cache_key = _query_cache_key(
                        tenant, bundle_key, document, tenant_source=source,
                    )
                    cached = _query_result_get(cache_key)
                    if cached is not None:
                        envelope = cached
                    else:
                        data = inputs.jira
                        threads = (
                            inputs.threads
                            if document.get("shape") == "rows"
                            and document.get("entity") == "thread" else None
                        )
                        annotations = (
                            annotation_view.load(con)
                            if document.get("shape") == "compare"
                            and (document.get("compare") or {}).get("mode") == "annotation"
                            else None
                        )
                        sizes = (
                            inputs.sizes
                            if query_layer.needs_pr_sizes(document) else None
                        )
                        # the document's own metrics: a one-metric document builds
                        # one metric's samples, a multi-metric one shares a batch
                        wanted = tuple(
                            entry.get("name") for entry in document.get("metrics") or ()
                            if isinstance(entry, dict) and entry.get("name")
                        )
                        with rust_compute.query_session(tenant, path, wanted):
                            envelope = query_layer.execute(
                                document, court=inputs.court, data=data,
                                snapshot=inputs.court.snapshot, tenant=tenant,
                                tenant_source=source, deadline=deadline,
                                threads=threads, annotations=annotations,
                                sizes=sizes,
                            )
                        query_layer.trim_to_budget(
                            envelope,
                            query_layer.WIRE_BYTES - query_layer.ENVELOPE_RESERVE,
                        )
                        _query_result_put(cache_key, envelope)
        except query_layer.QueryError as exc:
            ms = int((time.monotonic() - started) * 1000)
            _query_log(shape=shape, metrics=metric_names, code=exc.code,
                       ms=ms, size=0, tenant=tenant)
            return JSONResponse(status_code=exc.status, content=exc.body())
        except Exception as exc:  # noqa: BLE001
            ms = int((time.monotonic() - started) * 1000)
            _query_log(shape=shape, metrics=metric_names, code="store_error",
                       ms=ms, size=0, tenant=tenant)
            return _store_error(exc)
        ms = int((time.monotonic() - started) * 1000)
        payload = query_layer.finalize(
            envelope, query_id=secrets.token_hex(8), server_ms=ms,
        )
        _query_log(shape=shape, metrics=metric_names, code="ok", ms=ms,
                   size=payload.get("bytes") or 0, tenant=tenant)
        return JSONResponse(payload, headers={"X-Tenant": tenant})
    finally:
        _query_semaphore.release()


# --------------------------------------------------------------------------- #
# websocket
# --------------------------------------------------------------------------- #
@app.websocket("/ws")
async def websocket(ws: WebSocket):
    if not _origin_allowed(ws.headers.get("origin"), ws.headers.get("host")):
        # Cross-site websocket hijacking: refuse before accepting (SEC-2).
        await ws.close(code=1008)
        return
    await ws.accept()
    trusted = _ws_trusted(ws)
    await bridge.add(ws, authenticated=trusted)
    try:
        await ws.send_json({
            "event": "hello", "app": "megaspeed",
            "clients": bridge.clients, "harness": trusted,
        })
        while True:
            message = await ws.receive_text()
            await bridge.handle(ws, message)
    except WebSocketDisconnect:
        pass
    except Exception:  # noqa: BLE001 - a broken client is not a server error
        pass
    finally:
        await bridge.remove(ws)


async def _watch_store() -> None:
    """Poll every tenant's store; tell connected browsers which ones changed.

    Polling the directory rather than a fixed file is what makes a newly
    imported tenant appear (and a deleted one disappear) without a restart.
    """
    last = _all_stamps()
    while True:
        await asyncio.sleep(1.0)
        stamps = _all_stamps()
        if stamps != last:
            changed = sorted(name for name in stamps if stamps.get(name) != last.get(name))
            removed = sorted(name for name in last if name not in stamps)
            last = stamps
            await bridge.broadcast(
                {"event": "changed", "tenants": changed, "removed": removed}
            )


def _all_stamps() -> dict:
    return {name: _file_stamp(path) for name, path in _tenant_paths().items()}


class _NoCacheStaticFiles(StaticFiles):
    """Static assets that always revalidate (prd/80).

    Starlette sends ``ETag``/``Last-Modified`` but no ``Cache-Control``, so a
    browser is free to reuse a module from its heuristic cache without asking.
    A release then silently does not apply: a stale ``route.js`` does not know a
    view the new ``index.html`` advertises, so a deep link is treated as unknown
    and rewritten to the default view. ``no-cache`` means "store it, but ask me
    first" -- the unchanged file still costs a ``304``, and every deploy takes
    effect on an ordinary reload.
    """

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        response.headers["cache-control"] = "no-cache"
        return response


if APP_DIR.exists():
    app.mount("/", _NoCacheStaticFiles(directory=str(APP_DIR), html=True), name="app")
