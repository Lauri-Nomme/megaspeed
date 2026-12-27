"""The Rust compute engine (prd/73): the service's only analysis source.

The PyO3 extension (``rust/msp-insights-py``) owns one loaded court per store
version and answers every analysis route. It is a **hard dependency**: if
``msp_insights`` cannot be imported, :func:`available` is false and
``server.app`` refuses to import (so the process does not start).
``rust/msp-insights-py/build.sh`` builds and installs the module.

The court handle is cached per (store, tenant, calendar, tenants dir, service
root, file stamps), so an ingest or a calendar edit loads a fresh court and
nothing else changes. A request the extension cannot answer is a logged
refusal, not a Python fallback.
"""

from __future__ import annotations

import contextlib
import contextvars
import datetime
import hashlib
import logging
import os
import threading
from dataclasses import dataclass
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

MAX_HANDLES = 4

_lock = threading.Lock()
_handles: dict[tuple, object] = {}

REPO_ROOT = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class Paths:
    """The three filesystem locations the engine needs, passed and not guessed.

    The calendar config, the tenants directory and the service root used to be
    one process-global dict (`_CONFIG`) that only `server.app` could fill, so a
    caller that imported this module without the app got a silent refusal, and
    every test that wanted another tenant directory had to patch private state
    (docs/port-review.md §6.8). They are one argument now: pass a `Paths`, or
    take `DEFAULT_PATHS`, which is the repository's own layout.
    """

    calendar: Path
    data_dir: Path
    service_root: Path


#: The single default: the committed calendar, the repository's `data/` and its
#: root. `server.app` passes its own effective `Paths` at every call site, so an
#: environment override reaches the engine without any module state.
DEFAULT_PATHS = Paths(
    calendar=REPO_ROOT / "config" / "calendar.default.yaml",
    data_dir=REPO_ROOT / "data",
    service_root=REPO_ROOT,
)


def available() -> bool:
    """Whether the extension is importable in this interpreter."""
    return _extension is not None


# --------------------------------------------------------------------------- #
# the engine's build identity (docs/port-review.md §6.1)
# --------------------------------------------------------------------------- #
# The module bakes its version, git SHA, dirty flag and build time at build
# time (`rust/msp-insights-py/build.rs`); this side compares that SHA with the
# repository's HEAD, and the newest mtime under `rust/` with the baked build
# time (docs/port-review-2.md §1: an uncommitted edit with no rebuild leaves
# HEAD and `dirty` unchanged, so only the mtimes catch it). The comparison reads
# `.git/HEAD` and the ref file directly and walks the sources with
# `os.scandir` — no `git`, no subprocess at import — and skips when there is no
# `.git` or no `rust/` (an airgapped deployment, a tarball), because a build
# identity that cannot be placed is not a reason to refuse to run.

STRICT_ENV = "MEGASPEED_STRICT_ENGINE"
_TRUTHY = {"1", "true", "yes", "on"}
_HEX = frozenset("0123456789abcdef")


def strict_requested(value: str | None = None) -> bool:
    """Whether ``MEGASPEED_STRICT_ENGINE`` makes an identity mismatch fatal."""
    if value is None:
        value = os.environ.get(STRICT_ENV, "")
    return value.strip().lower() in _TRUTHY


def engine_build_info() -> dict | None:
    """What the installed module says about itself (``None`` when unavailable).

    A module built before this identity existed has no ``build_info``; that is
    itself a stale build, and the caller reports it rather than guessing.
    """
    if _extension is None:
        return None
    reader = getattr(_extension, "build_info", None)
    if reader is None:
        return None
    try:
        info = reader()
    except Exception as exc:  # noqa: BLE001 - an old build must not break startup
        LOG.warning("engine identity: build_info() failed: %s", exc)
        return None
    return dict(info) if info else None


def _git_dir(root: Path) -> Path | None:
    """The repository's git directory: ``.git`` is a dir in a clone and a
    ``gitdir:`` pointer file in a linked worktree."""
    dot = root / ".git"
    try:
        if dot.is_dir():
            return dot
        if dot.is_file():
            text = dot.read_text(encoding="utf-8", errors="replace").strip()
            if text.startswith("gitdir:"):
                target = Path(text[len("gitdir:"):].strip())
                return target if target.is_absolute() else (root / target).resolve()
    except OSError:
        return None
    return None


def _read_ref(gitdir: Path, reference: str) -> str | None:
    """A ref's SHA: the worktree's own file, the shared ref, or ``packed-refs``."""
    common = gitdir
    try:
        pointer = (gitdir / "commondir").read_text(encoding="utf-8").strip()
    except OSError:
        pointer = ""
    if pointer:
        common = (gitdir / pointer).resolve()
    for base in (gitdir, common):
        try:
            text = (base / reference).read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if text:
            return text
    try:
        lines = (common / "packed-refs").read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for line in lines:
        if not line or line.startswith(("#", "^")):
            continue
        parts = line.split()
        if len(parts) == 2 and parts[1] == reference:
            return parts[0]
    return None


def repo_head(root: Path | str | None = None) -> str | None:
    """The repository's current short HEAD SHA, read from ``.git``.

    ``None`` when there is no repository (or its HEAD cannot be resolved), which
    the check treats as "nothing to compare against", not as a mismatch.
    """
    base = Path(root) if root is not None else REPO_ROOT
    gitdir = _git_dir(base)
    if gitdir is None:
        return None
    try:
        head = (gitdir / "HEAD").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if head.startswith("ref:"):
        sha = _read_ref(gitdir, head[len("ref:"):].strip())
    else:  # a detached HEAD holds the object id itself
        sha = head
    if not sha:
        return None
    sha = sha.strip().lower()
    if len(sha) < 7 or any(char not in _HEX for char in sha):
        return None
    return sha[:8]


#: The source files the build reads. `build.rs` matches the suffix; `Cargo.toml`
#: carries the version the identity bakes and `Cargo.lock` pins the crates.
#: Anything else (docs, fixtures, the `target/` tree) cannot change what was
#: compiled.
SOURCE_SUFFIXES = (".rs",)
SOURCE_NAMES = frozenset({"Cargo.toml", "Cargo.lock"})

#: Filesystem mtimes are coarse and the build's clock can be a second behind
#: the source checkout's, so a source this close to `built_at` is not "newer".
SOURCE_TOLERANCE_S = 2.0

#: One walk per repository root per process: the check is a startup fact, not a
#: per-request one (a Rust edit cannot reach the running module anyway).
_SOURCE_NEWEST: dict[str, dict | None] = {}
_SOURCE_DIGEST: dict[str, dict | None] = {}


def _is_source(name: str) -> bool:
    return name in SOURCE_NAMES or name.endswith(SOURCE_SUFFIXES)


def _walk_newest(start: Path) -> dict | None:
    """The newest mtime under ``start``, ``target/`` skipped, or ``None``.

    ``os.scandir`` + ``stat`` only: the identity check must not spawn a process
    or read file contents, and it must stay bounded on a checkout with a large
    build tree.
    """
    newest: tuple[float, str] | None = None
    count = 0
    stack = [start]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                batch = list(entries)
        except OSError:
            continue
        for entry in batch:
            try:
                if entry.is_dir(follow_symlinks=False):
                    if entry.name != "target":
                        stack.append(Path(entry.path))
                    continue
                if not entry.is_file(follow_symlinks=False):
                    continue
                if not _is_source(entry.name):
                    continue
                mtime = entry.stat(follow_symlinks=False).st_mtime
            except OSError:
                continue
            count += 1
            if newest is None or mtime > newest[0]:
                newest = (mtime, entry.path)
    if newest is None:
        return None
    return {"mtime": newest[0], "path": newest[1], "count": count}


def newest_rust_source(root: Path | str | None = None) -> dict | None:
    """The newest Rust source under ``root/rust`` (``None`` when there is none).

    This is what the build identity should have been comparing all along: a
    module built at time T serves code compiled from the sources as they were at
    T, so a `.rs`/`Cargo.toml`/`build.rs` touched after T means the running
    module is older than the tree — the case `.git/HEAD` alone cannot see.
    Without a ``rust/`` directory (an installed package, a tarball) there is
    nothing to compare and the check stays silent.
    """
    base = Path(root) if root is not None else REPO_ROOT
    key = str(base)
    if key in _SOURCE_NEWEST:
        return _SOURCE_NEWEST[key]
    found = _walk_newest(base / "rust")
    _SOURCE_NEWEST[key] = found
    return found


def _walk_digest(root: Path) -> dict | None:
    """SHA-256 over every source file's relative path and bytes.

    The build script (`rust/msp-insights-py/build.rs`) bakes the same digest;
    comparing it catches a deleted source, a Cargo.lock edit and a content edit
    that kept the old mtime, none of which an mtime comparison can see.
    """
    start = root / "rust"
    if not start.is_dir():
        return None
    files: list[tuple[str, Path]] = []
    stack = [start]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                batch = list(entries)
        except OSError:
            continue
        for entry in batch:
            try:
                if entry.is_dir(follow_symlinks=False):
                    if entry.name != "target":
                        stack.append(Path(entry.path))
                    continue
                if not entry.is_file(follow_symlinks=False):
                    continue
                if not _is_source(entry.name):
                    continue
                files.append((entry.path, Path(entry.path)))
            except OSError:
                continue
    return _finish_digest(root, files)


def _finish_digest(start: Path, files: list[tuple[str, Path]]) -> dict:
    # Match build.rs: relative path with `/`, sorted by relative path, then
    # path NUL bytes NUL for each file (an unreadable file contributes no bytes).
    relative = [
        (os.path.relpath(absolute, start).replace(os.sep, "/"), path)
        for absolute, path in files
    ]
    relative.sort(key=lambda item: item[0])
    hasher = hashlib.sha256()
    for rel, path in relative:
        hasher.update(rel.encode("utf-8"))
        hasher.update(b"\0")
        try:
            hasher.update(path.read_bytes())
        except OSError:
            pass
        hasher.update(b"\0")
    return {"hash": hasher.hexdigest(), "count": len(relative)}


def source_digest(root: Path | str | None = None) -> dict | None:
    """The source-content digest under ``root/rust`` (``None`` when absent).

    Cached once per root like :func:`newest_rust_source`; the build's
    ``source_hash`` is compared with this in :func:`engine_status`.
    """
    base = Path(root) if root is not None else REPO_ROOT
    key = str(base)
    if key in _SOURCE_DIGEST:
        return _SOURCE_DIGEST[key]
    found = _walk_digest(base)
    _SOURCE_DIGEST[key] = found
    return found


def _epoch(value: object) -> float | None:
    """An ISO-8601 timestamp as epoch seconds (``None`` when unparseable)."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    return parsed.timestamp()


def _iso(value: float) -> str:
    return datetime.datetime.fromtimestamp(
        value, tz=datetime.timezone.utc
    ).isoformat(timespec="seconds").replace("+00:00", "Z")


def engine_status(root: Path | str | None = None) -> dict:
    """The module's identity beside the repository's HEAD and the sources.

    ``problems`` is empty when everything agrees (or there is nothing to
    compare) and names each disagreement otherwise: the SHA, a build from a
    dirty tree, or a Rust source newer than the module's ``built_at`` (the
    uncommitted-edit case HEAD cannot see). ``match`` is ``None`` when no HEAD
    comparison was possible.
    """
    info = engine_build_info()
    sha = str((info or {}).get("sha") or "unknown")
    head = repo_head(root)
    dirty = bool((info or {}).get("dirty"))
    problems: list[str] = []
    match: bool | None = None
    if info is None:
        problems.append(
            "the installed engine reports no build identity (it predates "
            "`build_info`, or was built without git): rebuild and reinstall it "
            "with `cd rust/msp-insights-py && ./build.sh`"
        )
    elif head is None:
        pass  # no repository to compare against: a tarball deployment
    elif sha in ("", "unknown"):
        problems.append(
            f"the installed engine has no git identity (built without git or "
            f"from a source copy); the repository is at {head}"
        )
    else:
        match = head.startswith(sha) or sha.startswith(head)
        if not match:
            problems.append(
                f"the installed engine was built from {sha}, the repository is "
                f"at {head}: the module is stale, rebuild it with "
                f"`cd rust/msp-insights-py && ./build.sh`"
            )
    if dirty:
        problems.append(
            f"the installed engine was built from a dirty tree ({sha}): the "
            f"running code is not the committed source"
        )
    baked_hash = (info or {}).get("source_hash")
    if isinstance(baked_hash, str) and baked_hash:
        digest = source_digest(root)
        if digest is not None and digest["hash"] != baked_hash:
            problems.append(
                f"the Rust sources differ from the ones the engine was built "
                f"from (source hash {digest['hash'][:12]} != "
                f"{baked_hash[:12]}): a source was edited, added or deleted "
                f"or a manifest/lockfile changed; rebuild it with "
                f"`cd rust/msp-insights-py && ./build.sh`"
            )
    newest = newest_rust_source(root)
    built_epoch = _epoch((info or {}).get("built_at")) if info else None
    source_newest = None
    if newest is not None:
        try:
            source_newest = os.path.relpath(newest["path"], Path(root) if root is not None else REPO_ROOT)
        except (OSError, ValueError):  # pragma: no cover - relpath is total here
            source_newest = newest["path"]
        if built_epoch is not None and newest["mtime"] > built_epoch + SOURCE_TOLERANCE_S:
            problems.append(
                f"the Rust source changed after the engine was built "
                f"({source_newest} newer than built_at {info.get('built_at')}): "
                f"rebuild it with `cd rust/msp-insights-py && ./build.sh`"
            )
    current_digest = source_digest(root)
    return {
        "installed": info is not None,
        "version": (info or {}).get("version"),
        "engine_version": (info or {}).get("engine_version"),
        "sha": sha,
        "dirty": dirty,
        "built_at": (info or {}).get("built_at"),
        "source_hash": (info or {}).get("source_hash"),
        "source_hash_current": (
            current_digest["hash"] if current_digest is not None else None
        ),
        "duckdb": (info or {}).get("duckdb"),
        "head": head,
        "match": match,
        "source_newest": source_newest,
        "source_newest_at": _iso(newest["mtime"]) if newest is not None else None,
        "problems": problems,
    }


def check_engine(
    root: Path | str | None = None, *, strict: bool | None = None,
) -> dict:
    """Warn about a stale engine, or refuse under the strict flag.

    A problem is any disagreement the identity can see: a SHA that is not HEAD,
    a build from a dirty tree, or a Rust source newer than the build (the
    uncommitted-edit case). ``MEGASPEED_STRICT_ENGINE=1`` turns every problem
    into a ``RuntimeError`` (so the service does not start); otherwise each one
    is logged and the process runs, because a deliberate hotfix build must be
    possible — it just must never be silent.
    """
    status = engine_status(root)
    if strict is None:
        strict = strict_requested()
    for problem in status["problems"]:
        if strict:
            raise RuntimeError(
                f"{STRICT_ENV}=1: {problem}"
            )
        LOG.warning("engine identity: %s", problem)
    return status


# The identity this process started with. `/api/meta` answers with it, so a
# screenshot or a health check says which engine was live without `strings`.
ENGINE = check_engine()



def _stamp(path) -> tuple[int, int] | None:
    """Cheap identity for a file: any rewrite (or touch) changes it."""
    try:
        st = Path(path).stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


class EngineUnavailable(RuntimeError):
    """The extension refused an analysis request.

    The extension is the only analysis engine, so a refusal is not a reason to
    run Python: the route answers 503 with this reason. ``retryable`` marks the
    one condition a retry can fix — a missing policy-lab artefact, which the
    caller builds and then asks again; ``artifact`` says the refusal *was* that
    case, so the insights caller knows to build before retrying.
    """

    def __init__(self, reason: str, *, retryable: bool = False,
                 artifact: bool = False,
                 retry_after_ms: int | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.retryable = retryable
        self.artifact = artifact
        self.retry_after_ms = retry_after_ms


#: The extension's message when it needs the policy-lab artefact. The file is
#: the one input a request cannot produce itself (a calibrated simulation).
ARTIFACT_MARKER = "no policy-lab artefact"


def _engine_refusal_text(text: str) -> str | None:
    """The engine's own refusal text when it has one of the safe categories.

    This is a class-level classification, not a list of driver words: the Rust
    crate publishes two shapes of its own — an unported metric/argument
    refusal and the panic boundary's ``<what> panicked: ...`` message. A
    DuckDB driver error (which can name the store path, PID and OS user)
    matches neither, so only its category sentence is published.
    """
    stripped = text.strip()
    if not stripped or "\n" in stripped:
        return None
    if "not ported" in stripped:
        return stripped
    head, separator, _message = stripped.partition(" panicked: ")
    if separator and head and all(
        char.isalnum() or char in " _" for char in head
    ):
        return stripped
    return None


def _refusal(what: str, exc: BaseException) -> EngineUnavailable:
    """One analysis refusal, classified: only the artefact is worth a retry.

    The driver's own message is not part of the answer. It carries the store
    path, the PID and sometimes the writing user, and `EngineUnavailable.detail`
    is rendered into the 503 body — so the body says which *category* refused,
    and the text stays on stderr (and only with MEGASPEED_DEBUG, because even
    stderr is a journal, prd/02).
    """
    if _is_locked(exc):
        raise StoreLocked(str(exc))
    text = str(exc)
    artifact = ARTIFACT_MARKER in text
    if os.environ.get("MEGASPEED_DEBUG"):
        LOG.debug("rust insights: %s refused: %s", what, text)
    safe = _engine_refusal_text(text)
    detail = (
        f"{what} needs its policy-lab artefact, which is missing"
        if artifact else
        f"{what} refused: {safe}"
        if safe is not None else
        f"{what} refused in the analysis engine"
    )
    return EngineUnavailable(detail, retryable=artifact, artifact=artifact)


def _unavailable(what: str) -> EngineUnavailable:
    return EngineUnavailable(
        f"{what} is unavailable: the msp_insights extension is not installed "
        f"({_IMPORT_ERROR})"
    )


def _fallback(reason: str) -> None:
    """A data adapter refused; the caller maps it to a 503 (adapters only)."""
    LOG.warning("rust insights: adapter refused: %s", reason)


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


def _identity(store: str, tenant: str, paths: Paths) -> tuple:
    """The (store, calendar) version a cached handle or adapter belongs to."""
    tenant_calendar = Path(paths.data_dir) / tenant / "calendar.yaml"
    return (
        store,
        tenant,
        str(paths.calendar),
        str(paths.data_dir),
        str(paths.service_root),
        _stamp(store),
        _stamp(paths.calendar),
        _stamp(tenant_calendar),
    )


def _handle(store: str, tenant: str, paths: Paths = DEFAULT_PATHS):
    key = _identity(store, tenant, paths)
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
        calendar=str(paths.calendar),
        data_dir=str(paths.data_dir),
        service_root=str(paths.service_root),
    )
    with _lock:
        if len(_handles) >= MAX_HANDLES:
            _handles.clear()
        _handles[key] = handle
    return handle


def blocking_graph(*, tenant: str, path: Path, window=None, days=None,
                   level: str = "queue", repo: str | None = None,
                   paths: Paths | None = None) -> dict:
    """analysis.ballcourt.blocking_graph; a refusal raises."""
    if _extension is None:
        raise _unavailable("the blocking graph")
    paths = paths or DEFAULT_PATHS
    try:
        handle = _handle(
            str(path), tenant, paths,
        )
        window_us = None if window is None else (_micros(window[0]), _micros(window[1]))
        return handle.blocking_graph(window_us, days, level, repo)
    except ValueError:
        raise
    except Exception as exc:  # noqa: BLE001 - a refusal is a 503
        raise _refusal("the blocking graph", exc) from None


def court_adapter(*, tenant: str, path: Path, window, repo: str | None = None,
                  paths: Paths | None = None):
    """A `ballcourt.BallCourt` built from the extension's columns, or ``None``.

    The policy lab reads a court object; this adapter presents the same one
    from the extension's columns (see :mod:`server.rust_court`), so the lab
    stops reading the DuckDB-backed court. Any refusal returns ``None`` and the
    caller keeps the Python court.
    """
    if _extension is None:
        _fallback(f"the extension is not installed ({_IMPORT_ERROR})")
        return None
    paths = paths or DEFAULT_PATHS
    try:
        from server import rust_court

        handle = _handle(
            str(path), tenant, paths,
        )
        return rust_court.build(handle, window, repo)
    except Exception as exc:  # noqa: BLE001 - any refusal is a fallback
        _fallback(f"the court adapter refused: {exc}")
        return None


def sprints(*, tenant: str, path: Path, window=None, days=None,
            repo: str | None = None, paths: Paths | None = None) -> dict:
    """analysis.jira.sprints: the sprint lens (bands, scope, carry-over,
    at-risk).

    One call builds the membership/outcome facts and the bands the portfolio
    reads too, so `/api/sprints` and the sprint detail pages do not run the lens
    in Python. A refusal raises :class:`EngineUnavailable`.
    """
    if _extension is None:
        raise _unavailable("the sprint lens")
    paths = paths or DEFAULT_PATHS
    try:
        handle = _handle(
            str(path), tenant, paths,
        )
        window_us = None if window is None else (_micros(window[0]), _micros(window[1]))
        return handle.sprints(window_us, days, repo)
    except ValueError:
        # An unknown repo is the argument the Python also refuses.
        raise
    except Exception as exc:  # noqa: BLE001 - a refusal is a 503
        raise _refusal("the sprint lens", exc) from None


def pr_size_distribution(*, tenant: str, path: Path, window=None, days=None,
                         repo: str | None = None, caps: dict | None = None,
                         paths: Paths | None = None) -> dict:
    """analysis.rules.pr_size_distribution, from the extension's cached court
    and PR sizes (no Python court/PR-size read)."""
    if _extension is None:
        raise _unavailable("the PR-size distribution")
    paths = paths or DEFAULT_PATHS
    caps = caps or {}
    commits = caps.get("commits")
    lines = caps.get("lines")
    caps_arg = None if commits is None and lines is None else (
        rules.SIZE_COMMIT_CAP if commits is None else int(commits),
        rules.SIZE_LINE_CAP if lines is None else int(lines),
    )
    try:
        handle = _handle(str(path), tenant, paths)
        window_us = None if window is None else (_micros(window[0]), _micros(window[1]))
        return handle.pr_size_distribution(window_us, days, repo, caps_arg)
    except ValueError:
        raise
    except Exception as exc:  # noqa: BLE001 - a refusal is a 503
        raise _refusal("the PR-size distribution", exc) from None


def query_pr_size_distribution(window):
    """The query histogram's page distribution for this window, from the
    current query session (cached per window); outside a session returns None."""
    session = _QUERY_SESSION.get()
    if session is None:
        return None
    key = (_micros(window[0]), _micros(window[1]))
    hit = session["pr_size"].get(key)
    if hit is not None:
        return hit
    if _extension is None:
        raise _unavailable("the PR-size distribution")
    try:
        handle = _handle(session["path"], session["tenant"], session["paths"])
        dist = handle.pr_size_distribution(key, None, None, None)
    except Exception as exc:  # noqa: BLE001 - a refusal is a 503
        raise _refusal("the PR-size distribution", exc) from None
    session["pr_size"][key] = dist
    return dist


def sprint_outcomes(*, tenant: str, path: Path, repo: str | None = None,
                    paths: Paths | None = None) -> dict:
    """The minimal sprint facts from `SprintFacts`: memberships, outcomes,
    boundaries and the earliest delivery (the sprint views' shared input).

    One extension call over the cached ticket layer; `repo` scopes it like
    `sprints()`. A refusal raises :class:`EngineUnavailable`.
    """
    if _extension is None:
        raise _unavailable("the sprint outcomes")
    paths = paths or DEFAULT_PATHS
    try:
        handle = _handle(str(path), tenant, paths)
        return handle.sprint_outcomes(repo)
    except ValueError:
        raise
    except Exception as exc:  # noqa: BLE001 - a refusal is a 503
        raise _refusal("the sprint outcomes", exc) from None


_QUERY_SESSION: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "megaspeed_query_session", default=None,
)


@contextlib.contextmanager
def query_session(tenant: str, path, metrics=(), paths: Paths | None = None):
    """One query document's session: its batches, keyed by window.

    A document's metrics share one substrate and one sample build, so the
    session holds the batch the first metric asked for and the rest reuse it.
    ``metrics`` is the document's own list, so a single-metric document does not
    pay for the others. Inside the session the extension is the only sample
    source (`analysis.query_facts.IN_SESSION`): a refusal raises
    :class:`EngineUnavailable` and the request answers 503 rather than computing
    the metric in Python. Outside one (a unit caller) the hook answers ``None``
    and the emitters run. ``paths`` is the session's own copy of the service
    paths: the sample hook takes no arguments
    (`analysis.query_facts.SAMPLE_SOURCE`), so the session is where they travel.
    """
    from analysis import query_facts

    token = _QUERY_SESSION.set({
        "tenant": str(tenant),
        "path": str(path),
        "metrics": tuple(metrics),
        "paths": paths or DEFAULT_PATHS,
        "batches": {},
        "lenses": {},
        "pr_size": {},
    })
    engine = query_facts.IN_SESSION.set(True)
    try:
        yield
    finally:
        query_facts.IN_SESSION.reset(engine)
        _QUERY_SESSION.reset(token)


_inputs_lock = threading.Lock()
_store_inputs: dict[tuple, object] = {}


class StoreLocked(RuntimeError):
    """The store is being written (an ingest run holds the DuckDB lock).

    A lock is a *retryable* condition, not a refusal: the Python service used to
    tell them apart (`StoreBusy`), and collapsing both into "the engine refused"
    made every analysis route answer a hard 503 for the length of an ingest.
    """


#: DuckDB says the lock is held; match its wording, not a store path.
_LOCK_MARKERS = (
    "conflicting lock",
    "could not set lock",
    "lock on file",
    "being written",
)


def _is_locked(exc: BaseException) -> bool:
    text = str(exc).lower()
    return any(marker in text for marker in _LOCK_MARKERS)


def store_inputs(*, tenant: str, path: Path, paths: Paths | None = None):
    """The read surface's court/Jira adapters, or ``None`` when unavailable.

    Cached per store version exactly like the handle, so a new key reuses the
    same adapter object graph.
    """
    if _extension is None:
        _fallback(f"the extension is not installed ({_IMPORT_ERROR})")
        return None
    paths = paths or DEFAULT_PATHS
    key = _identity(str(path), tenant, paths)
    with _inputs_lock:
        hit = _store_inputs.get(key)
    if hit is not None:
        return hit
    try:
        from server import rust_tickets

        handle = _handle(str(path), tenant, paths)
        adapted = rust_tickets.build(handle)
    except Exception as exc:  # noqa: BLE001 - any refusal is a fallback
        if _is_locked(exc):
            raise StoreLocked(str(exc)) from exc
        _fallback(f"the store adapters refused: {exc}")
        return None
    with _inputs_lock:
        if len(_store_inputs) >= MAX_HANDLES:
            _store_inputs.clear()
        _store_inputs[key] = adapted
    return adapted


def done_keys(*, tenant: str, path: Path, paths: Paths | None = None) -> list[str]:
    """`analysis.jira.done_keys` from the extension.

    The story keys that reached their done boundary: the hygiene digest needs
    them from the ticket layer, and the extension already has it for the
    batched blocks — so the route does not build the Python layer to ask. A
    refusal raises :class:`EngineUnavailable`: the digest used to recompute the
    keys through ``analysis.jira.done_keys`` and answer 200 from Python.
    """
    if _extension is None:
        raise _unavailable("the done keys")
    paths = paths or DEFAULT_PATHS
    try:
        handle = _handle(str(path), tenant, paths)
        return handle.done_keys()
    except Exception as exc:  # noqa: BLE001 - a refusal is a 503
        raise _refusal("the done keys", exc) from None


def query_context(*, tenant: str, path: Path, paths: Paths | None = None) -> dict | None:
    """The snapshot and the store floor from the handle, or ``None``.

    A sample-only query needs no DuckDB bundle: validation wants the snapshot
    and an all-time label wants the earliest instant. Both come from the
    extension's own court, so the cold request pays one court, not two.
    """
    if _extension is None:
        _fallback(f"the extension is not installed ({_IMPORT_ERROR})")
        return None
    paths = paths or DEFAULT_PATHS
    try:
        handle = _handle(str(path), tenant, paths)
        info = handle.calendar_info()
        return {
            "snapshot": int(handle.snapshot),
            "floor": handle.store_floor(),
            "calendar": bool(info.get("available")),
        }
    except Exception as exc:  # noqa: BLE001 - any refusal is a fallback
        _fallback(f"the query context refused: {exc}")
        return None


def query_samples(metrics, window, paths: Paths | None = None) -> dict | None:
    """analysis.query_facts' sample batch from the extension.

    ``(metrics, window) -> {metric: {samples, available, reason}}``; the batch
    is fetched once per window in the current :func:`query_session`, so a
    multi-metric document uses one substrate (analysis.query_facts installs
    this as its ``SAMPLE_SOURCE``).

    ``None`` only outside a session: that caller is not a request the engine
    owns, and the Python emitters are its answer. Inside a session the engine is
    the only source — a refusal raises :class:`EngineUnavailable` (or
    :class:`StoreLocked` for an ingest lock), so the request answers 503 and no
    Python emitter runs. A session whose metrics the engine has no source for
    gets the empty batch, which ``query_facts`` reads as a refusal naming the
    metric.
    """
    session = _QUERY_SESSION.get()
    if session is None:
        return None
    key = (_micros(window[0]), _micros(window[1]))
    hit = session["batches"].get(key)
    if hit is not None:
        return hit
    if _extension is None:
        raise _unavailable("the query sample batch")
    paths = paths or session["paths"]
    try:
        handle = _handle(
            session["path"], session["tenant"], paths,
        )
        wanted = [metric for metric in metrics if not session["metrics"]
                  or metric in session["metrics"]]
        batch = {} if not wanted else handle.query_samples(
            wanted, key, None, None,
        )
    except Exception as exc:  # noqa: BLE001 - a refusal is a 503
        raise _refusal("the query sample batch", exc) from None
    session["batches"][key] = batch
    return batch


def query_sprint_lens(window):
    """The query row layer's sprint lens, from the current query session.

    ``window`` is the document's window (the old ``jira.sprints`` argument).
    Cached per window in the session; outside a session returns ``None``.
    """
    session = _QUERY_SESSION.get()
    if session is None:
        return None
    key = (_micros(window[0]), _micros(window[1]))
    hit = session["lenses"].get(key)
    if hit is not None:
        return hit
    if _extension is None:
        raise _unavailable("the sprint lens")
    try:
        handle = _handle(session["path"], session["tenant"], session["paths"])
        lens = handle.sprints(key, None, None)
    except Exception as exc:  # noqa: BLE001 - a refusal is a 503
        raise _refusal("the sprint lens", exc) from None
    session["lenses"][key] = lens
    return lens


def sprint_portfolio(*, tenant: str, path: Path, window=None, days=None,
                     repo: str | None = None, bands_in_window: bool = False,
                     paths: Paths | None = None) -> dict:
    """analysis.jira.sprints' per-sprint facts + the sprint portfolio.

    One call builds the sprint membership/outcome over every story and the
    cycle median/p85 of the PRs opened in each sprint's own band, so
    `/api/digest/sprints` does not run the lens and two trends in Python. A
    refusal raises :class:`EngineUnavailable`.
    """
    if _extension is None:
        raise _unavailable("the sprint portfolio")
    paths = paths or DEFAULT_PATHS
    try:
        handle = _handle(
            str(path), tenant, paths,
        )
        window_us = None if window is None else (_micros(window[0]), _micros(window[1]))
        return handle.sprint_portfolio(
            window_us, days, repo, bands_in_window,
        )
    except ValueError:
        # An unknown repo is the argument the Python also refuses.
        raise
    except Exception as exc:  # noqa: BLE001 - a refusal is a 503
        raise _refusal("the sprint portfolio", exc) from None


def delivery(*, tenant: str, path: Path, window=None, days=None,
             repo: str | None = None, person: str | None = None,
             direction: str = "owes", page: bool = False,
             paths: Paths | None = None) -> dict:
    """analysis.ballcourt.delivery_list; a refusal raises.

    ``page=True`` returns `/api/delivery`'s whole body: the list plus the
    ticket layer's ``done_open``, the per-row open-thread counts and the
    calendar/repo identity. ``page=False`` stays the bare list (the semantic
    comparison with `delivery_list`).

    An unaddressable person is a ``LookupError`` (the route's 404); any other
    refusal is :class:`EngineUnavailable`.
    """
    if _extension is None:
        raise _unavailable("the delivery list")
    paths = paths or DEFAULT_PATHS
    try:
        handle = _handle(
            str(path), tenant, paths,
        )
        window_us = None if window is None else (_micros(window[0]), _micros(window[1]))
        return handle.delivery(
            window_us, days, repo, person, direction, page,
        )
    except LookupError:
        raise  # the route answers the 404 with its own body
    except ValueError:
        # The arguments the Python also refuses (an unknown repo): the route
        # owns the 400/404, so this is not a silent fallback.
        raise
    except Exception as exc:  # noqa: BLE001 - a refusal is a 503
        raise _refusal("the delivery list", exc) from None


def aging(*, tenant: str, path: Path, window=None, days=None,
          kind: str = "story", stage: str | None = None, only: str = "all",
          limit: int | None = None, mode: str | None = None,
          repo: str | None = None, paths: Paths | None = None) -> dict:
    """analysis.aging.payload; a refusal raises :class:`EngineUnavailable`.

    The handle keeps every story's cycle, so a Jira-only request does not
    rebuild the derivation the Python memoises on the story.
    """
    if _extension is None:
        raise _unavailable("the aging payload")
    paths = paths or DEFAULT_PATHS
    try:
        handle = _handle(
            str(path), tenant, paths,
        )
        window_us = None if window is None else (_micros(window[0]), _micros(window[1]))
        return handle.aging(
            window_us, days, kind, stage, only, limit, mode, repo,
        )
    except ValueError:
        # An unknown kind/stage/repo: the Python raises the same ValueError and
        # the route maps it to a 400, so re-raise instead of falling back.
        raise
    except Exception as exc:  # noqa: BLE001 - a refusal is a 503
        raise _refusal("the aging payload", exc) from None


def queues(*, tenant: str, path: Path, window=None, days=None,
           level: str = "person", bucket_hours=None, repo: str | None = None,
           legend: bool = False, paths: Paths | None = None) -> dict:
    """analysis.ballcourt.queue_series; a refusal raises.

    One substrate for the response-time table's pending-at-close set; the
    scoped court is reused for `repo`. ``legend=True`` folds the pseudonym
    legend (`ballcourt.person_legend`) into the same payload, from the same
    ticket layer the extension already caches.
    """
    if _extension is None:
        raise _unavailable("the queues")
    paths = paths or DEFAULT_PATHS
    try:
        handle = _handle(
            str(path), tenant, paths,
        )
        window_us = None if window is None else (_micros(window[0]), _micros(window[1]))
        return handle.queues(window_us, days, level, bucket_hours, repo, legend)
    except Exception as exc:  # noqa: BLE001 - a refusal is a 503
        raise _refusal("the queues", exc) from None


def stability(*, tenant: str, path: Path, window=None, days=None,
              bucket: str = "week", repo: str | None = None,
              paths: Paths | None = None) -> dict:
    """The stability strip; a refusal raises :class:`EngineUnavailable`.

    One call, one substrate: the weekly (or sprint) series, the Theil–Sen
    slopes, Little's Law against the Kaplan–Meier median, and the in-flight
    dead count when Little's Law reports dead WIP.
    """
    if _extension is None:
        raise _unavailable("the stability strip")
    paths = paths or DEFAULT_PATHS
    try:
        handle = _handle(
            str(path), tenant, paths,
        )
        window_us = None if window is None else (_micros(window[0]), _micros(window[1]))
        return handle.stability(window_us, days, bucket, repo)
    except Exception as exc:  # noqa: BLE001 - a refusal is a 503
        raise _refusal("the stability strip", exc) from None


def metrics(*, names, tenant: str, path: Path, window=None, days=None,
            repo: str | None = None, caps: dict | None = None,
            mode: str | None = None, paths: Paths | None = None) -> dict:
    """A batched set of ported metric blocks over one window; a refusal raises.

    One extension call builds one substrate for every requested metric (the
    digests' current/previous windows each get one call). An unported name is a
    refusal like any other: there is no Python metric path to fall back to.
    """
    if _extension is None:
        raise _unavailable("the batched metrics")
    paths = paths or DEFAULT_PATHS
    caps = caps or {}
    commits = caps.get("commits", rules.SIZE_COMMIT_CAP)
    lines = caps.get("lines", rules.SIZE_LINE_CAP)
    try:
        handle = _handle(
            str(path), tenant, paths,
        )
        window_us = None if window is None else (_micros(window[0]), _micros(window[1]))
        return handle.metrics(
            list(names), window_us, days, repo, (commits, lines), mode,
        )
    except Exception as exc:  # noqa: BLE001 - a refusal is a 503
        raise _refusal("the batched metrics", exc) from None


def insights(*, days, level: str, tenant: str, path: Path, repo: str | None,
             caps: dict, paths: Paths = DEFAULT_PATHS) -> dict:
    """The Rust body; a refusal raises :class:`EngineUnavailable`.

    Repo scope and PR-size caps are ported. A missing policy-lab artefact is the
    one refusal a caller can fix: it arrives with ``artifact=True`` and
    ``retryable=True``, so the insights caller builds the artefact and asks
    again. An unknown repo is a ``ValueError`` (the route's 400).
    """
    if _extension is None:
        raise _unavailable("the insights body")
    caps = caps or {}
    commits = caps.get("commits", rules.SIZE_COMMIT_CAP)
    lines = caps.get("lines", rules.SIZE_LINE_CAP)
    try:
        handle = _handle(
            str(path), tenant, paths,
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
    except Exception as exc:  # noqa: BLE001 - a refusal is a 503
        raise _refusal("the insights body", exc) from None
