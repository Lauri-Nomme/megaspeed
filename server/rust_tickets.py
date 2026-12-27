"""The read surface's inputs from the extension: a column-built court, the
Jira layer, the threads, the PR sizes and the epic owners.

`analysis` is unchanged: it receives the same `BallCourt`/`JiraData`/thread
dicts the extension's adapters build from columns. The inputs are cached per
store version by the wrapper.

Every part is lazy, because the routes ask for different halves and the
loader's slots are lazy too: `/api/delivery` reads no field of the court at
all, and neither does `/api/insights` while the policy-lab artefact exists (it
reads the court only to build a missing one); `/api/blocking` and `/api/aging`
read only the court's cheap half (the snapshot and the calendar), which
`rust_court.shell` answers without the object graph; and the digests that name
a story pay the Jira layer once.

Honest cost, reference store (2,758 PRs / 34.7k intervals / 37.5k story
events / 2,363 stories), first request in a fresh process:

* the extension's court load (the handle): ~345 ms — the same scan the loader
  does, priced by the same calendar; every route pays it;
* the Python side of `rust_court.build`: ~348 ms (the columns cross as lists;
  the object graph is what the loader builds too), against the loader's court
  ~695 ms all in — paid by the first *graph* field read of `inputs.court`
  (`prs`, `intervals`, …), not by `store_inputs`;
* the cheap half (`rust_court.shell`): the handle's in-memory getters plus one
  `source_facts` read, well under a millisecond;
* the Jira layer: ~285 ms (the extension's scan ~135, the attribute JSON parse
  ~150) against `load_jira`'s ~257;
* the open threads, on first use: ~35 ms against `load_threads`' ~48; the
  whole thread list (what the hygiene digest reads) ~60 ms against 48;
* the PR sizes (the reviews digest): one read of the PR objects, ~15 ms;
* benchmarks: the same cohort walk the Python views use.

So the first request is the loader's own work split across the same objects —
measured at parity within the run-to-run spread (see docs/port-status.md) — and
a warm one is much faster because no DuckDB connection is opened at all.
"""

from __future__ import annotations

import threading
from datetime import datetime, timedelta

from analysis import tickets as ticket_view
from server import rust_court, rust_jira

_EPOCH = datetime(1970, 1, 1)


def _rethrow_locked(exc: Exception) -> None:
    """Classify a lazy build/open lock as the retryable `StoreLocked`."""
    from server import rust_compute

    if isinstance(exc, rust_compute.StoreLocked) or rust_compute._is_locked(exc):
        raise rust_compute.StoreLocked(str(exc)) from exc
    raise exc


def _dt(micros):
    return None if micros is None else _EPOCH + timedelta(microseconds=int(micros))


#: The court members a route can read without the object graph: the shell's
#: own fields plus what `BallCourt` derives from them. Reading one of these
#: costs the handle's in-memory getters, never the row materialisation.
_CHEAP_COURT = frozenset({
    # fields `rust_court.shell` fills
    "snapshot", "sentinels", "bots", "sources", "source_facts", "events",
    "calendar", "calendar_error", "sentinel_after_peers",
    # members derived from those fields alone
    "calendar_id", "hours_mode", "assumption", "calendar_warning",
    "business_hours", "role_of",
    # the handle's in-memory court, not the Python object graph (see `repos`)
    "repos",
})


class _LazyCourt:
    """The `BallCourt`, built when a view first reads a field the shell lacks.

    A route that only hands the court to a call it never makes (`_repo_scope`
    with no repo, a Rust call that scopes itself) pays nothing: passing the
    proxy reads no field. The cheap members above come from `rust_court.shell`
    — the snapshot, the calendar, the sentinel set, the forge facts, the event
    count — so a route that reads only those (the window's snapshot, the
    payload's `calendar_id`) never builds the graph. The first graph read
    builds the real court once, under `StoreInputs._lock`, and every later read
    gets that same object.
    """

    __slots__ = ("_inputs",)

    def __init__(self, inputs) -> None:
        self._inputs = inputs

    def __getattr__(self, name):
        if name == "repos":
            return self._inputs.repos
        if name in _CHEAP_COURT:
            return getattr(self._inputs._cheap_court(), name)
        return getattr(self._inputs._full_court(), name)

    def resolve(self):
        """The real `BallCourt` (a proxy cannot be `dataclasses.replace`d)."""
        return self._inputs._full_court()


class _LazyJira:
    """The `JiraData`, built when a view first reads a field off it."""

    __slots__ = ("_inputs",)

    def __init__(self, inputs) -> None:
        self._inputs = inputs

    def __getattr__(self, name):
        return getattr(self._inputs._full_jira(), name)

    def resolve(self):
        """The real `JiraData` (a proxy cannot be `dataclasses.replace`d)."""
        return self._inputs._full_jira()


class StoreInputs:
    """What the read surface reads, from the adapters.

    The names match `_AnalysisBundle`'s slots and `_BundleInputs`' attributes,
    so a route cannot tell the two apart: `court`, `jira`, `threads`,
    `open_threads`, `sizes`, `benchmarks()`, `epic_actors`.
    """

    __slots__ = ("_handle", "_window", "_lock", "_shell", "_court", "_columns",
                 "_jira", "_gaps", "_threads", "_open_threads", "_sizes",
                 "_bots", "_benchmarks", "_epic_actors", "_repos")

    def __init__(self, handle, window) -> None:
        self._handle = handle
        self._window = window
        # reentrant: `benchmarks()` holds it while reading the lazy `jira`,
        # and `_full_jira` holds it while reading the lazy court
        self._lock = threading.RLock()
        self._shell = None
        self._court = None
        self._columns = None
        self._jira = None
        self._gaps = None
        self._threads = None
        self._open_threads = None
        self._sizes = None
        self._bots = None
        self._benchmarks = None
        self._epic_actors = None
        self._repos = None

    @property
    def court(self):
        """The loader's `BallCourt`, built on the first graph field read.

        A proxy for the same reason `jira` is: routes read different parts of
        the court and several hand it to a Rust call that scopes itself, so
        building the 2,758-PR object graph before the route has read anything
        would be the duplicate this unit removes.
        """
        return _LazyCourt(self)

    def _cheap_court(self):
        """The court's cheap half (`rust_court.shell`), built once.

        Once the graph exists the shell *is* the court (the build fills the same
        object), so a cheap read after a graph read reads the built court.
        """
        with self._lock:
            if self._court is not None:
                return self._court
            if self._shell is None:
                try:
                    self._shell = rust_court.shell(self._handle)
                except Exception as exc:  # noqa: BLE001 - classified below
                    _rethrow_locked(exc)
            return self._shell

    def _full_court(self):
        with self._lock:
            if self._court is None:
                try:
                    self._court = rust_court.build(
                        self._handle, self._window, base=self._shell)
                    self._shell = self._court
                except Exception as exc:  # noqa: BLE001 - classified below
                    # The court's own column reads open the store, so a lazy
                    # build can hit the ingest lock *inside a route body*; the
                    # wrapper's classifier has already returned by then.
                    _rethrow_locked(exc)
            return self._court

    def _jira_columns(self) -> dict:
        with self._lock:
            if self._columns is None:
                try:
                    self._columns = self._handle.jira_adapter()
                except Exception as exc:  # noqa: BLE001 - classified below
                    _rethrow_locked(exc)
            return self._columns

    @property
    def jira(self):
        """The loader's `JiraData`, built on the first read.

        A proxy, because some views take the layer and never touch it (the
        worklog digest passes it only to the Rust block), and building 37k
        event dicts for that would be the duplicate this unit removes.
        """
        return _LazyJira(self)

    def _full_jira(self):
        with self._lock:
            if self._jira is None:
                try:
                    self._jira = rust_jira.build(
                        self._jira_columns(), self._full_court())
                except Exception as exc:  # noqa: BLE001 - classified below
                    # The lazy build can hit the ingest lock *inside a route
                    # body*, after the wrapper's classifier has returned: the
                    # extension opens the store the first time a column is
                    # read. Without this, a lock here surfaces as a generic
                    # "store read failed" 503 instead of the retryable one.
                    _rethrow_locked(exc)
            return self._jira

    @property
    def gaps(self):
        """The stories the reviews digest's data gaps read, without events."""
        with self._lock:
            if self._gaps is None:
                try:
                    columns = self._handle.jira_adapter(False)
                    self._gaps = rust_jira.build(
                        columns, self._full_court(), with_events=False)
                except Exception as exc:  # noqa: BLE001 - classified below
                    _rethrow_locked(exc)
            return self._gaps

    @property
    def epic_actors(self) -> dict[str, str]:
        """`EPIC:<object_id>` -> the epic object's `actor`, from the columns."""
        with self._lock:
            if self._epic_actors is None:
                try:
                    columns = self._jira_columns()
                    self._epic_actors = {
                        columns["epic_object_id"][index]: actor
                        for index, actor in enumerate(columns["epic_actor"])
                        if actor is not None
                    }
                except Exception as exc:  # noqa: BLE001 - classified below
                    _rethrow_locked(exc)
            return self._epic_actors

    @property
    def threads(self) -> list[dict]:
        """`rules.load_threads`' dicts, for the hygiene digest's outcomes."""
        with self._lock:
            if self._threads is None:
                try:
                    self._threads = rust_jira.threads(
                        self._handle.thread_rows())
                except Exception as exc:  # noqa: BLE001 - classified below
                    _rethrow_locked(exc)
            return self._threads

    @property
    def open_threads(self) -> list[dict]:
        """The open threads, in the three keys `ticket_view.ticket` reads.

        `ticket` counts them per PR and reads nothing else, so closed threads
        and their other ten columns never leave the extension.
        """
        with self._lock:
            if self._open_threads is None:
                try:
                    self._open_threads = rust_jira.open_threads(
                        self._handle.open_thread_rows())
                except Exception as exc:  # noqa: BLE001 - classified below
                    _rethrow_locked(exc)
            return self._open_threads

    @property
    def repos(self) -> list[str]:
        """The store's PR repositories, from the handle's in-memory court.

        `_repo_param` validates `?repo=` against this without building the
        Python court object graph; the handle's court is loaded at open, and
        its `repos` getter answers from that in-memory court.
        """
        with self._lock:
            if self._repos is None:
                try:
                    self._repos = list(self._handle.repos)
                except Exception as exc:  # noqa: BLE001 - classified below
                    _rethrow_locked(exc)
            return self._repos

    #: The court/Jira layer came from the extension's columns (not the bundle):
    #: the policy lab's own court build is redundant, and the routes hand it
    #: this one instead of rebuilding it.
    adapted = True

    @property
    def bots(self) -> set[str]:
        """The store's bot pseudonyms (`ballcourt.load_bots`), from the court."""
        with self._lock:
            if self._bots is None:
                self._bots = set(self._handle.bots)
            return self._bots

    @property
    def sizes(self) -> dict[str, dict]:
        """`pr_sizes()`: `object_id -> {diff_size, lines_added, …}`."""
        with self._lock:
            if self._sizes is None:
                try:
                    self._sizes = self._handle.pr_sizes()
                except Exception as exc:  # noqa: BLE001 - classified below
                    _rethrow_locked(exc)
            return self._sizes

    def benchmarks(self):
        with self._lock:
            if self._benchmarks is None:
                self._benchmarks = ticket_view.benchmark_cohorts(
                    self._full_court(), self._full_jira())
            return self._benchmarks


def build(handle) -> StoreInputs:
    """The handle and its window now; court, Jira, threads, sizes on demand.

    The window is the floor/snapshot pair the court is built over, and reading
    the handle's two boundary stamps costs nothing next to the object graph.
    """
    floor = min(
        (stamp for stamp in (handle.first_pr, handle.first_interval)
         if stamp is not None),
        default=handle.snapshot,
    )
    snapshot = _dt(handle.snapshot)
    return StoreInputs(handle, (_dt(floor), snapshot))
