"""The read surface's inputs from the extension: a column-built court, the
Jira layer, the threads, the PR sizes and the epic owners.

`analysis` is unchanged: it receives the same `BallCourt`/`JiraData`/thread
dicts `_analysis_bundle` builds, only from columns instead of the DuckDB
loader. The inputs are cached per store version by the wrapper, like the
bundle they replace.

Every part after the court is lazy, because the routes ask for different
halves and the loader's slots are lazy too: `/api/blocking` reads only the
court, `/api/delivery` only the court until its fallback needs the ticket
layer, and the digests that name a story pay the Jira layer once.

Honest cost, reference store (2,758 PRs / 34.7k intervals / 37.5k story
events / 2,363 stories), first request in a fresh process:

* the extension's court load (the handle): ~345 ms — the same scan the loader
  does, priced by the same calendar;
* the Python side of `rust_court.build`: ~330 ms (the columns cross as lists;
  the object graph is what the loader builds too), against the loader's court
  ~695 ms all in;
* the Jira layer: ~285 ms (the extension's scan ~135, the attribute JSON parse
  ~150) against `load_jira`'s ~257;
* the open threads, on first use: ~35 ms against `load_threads`' ~48; the
  whole thread list (what the hygiene digest reads) ~60 ms against 48;
* the PR sizes (the reviews digest): one read of the PR objects, ~15 ms;
* benchmarks: the same cohort walk `_analysis_bundle` caches.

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


def _dt(micros):
    return None if micros is None else _EPOCH + timedelta(microseconds=int(micros))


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

    __slots__ = ("court", "_handle", "_lock", "_columns", "_jira", "_gaps",
                 "_threads", "_open_threads", "_sizes", "_bots", "_benchmarks",
                 "_epic_actors")

    def __init__(self, court, handle) -> None:
        self.court = court
        self._handle = handle
        # reentrant: `benchmarks()` holds it while reading the lazy `jira`
        self._lock = threading.RLock()
        self._columns = None
        self._jira = None
        self._gaps = None
        self._threads = None
        self._open_threads = None
        self._sizes = None
        self._bots = None
        self._benchmarks = None
        self._epic_actors = None

    def _jira_columns(self) -> dict:
        if self._columns is None:
            self._columns = self._handle.jira_adapter()
        return self._columns

    @property
    def jira(self):
        """The loader's `JiraData`, built on the first read.

        A proxy, because some views take the layer and never touch it (the
        worklog digest passes it only to its Python fallback, which the Rust
        block makes unreachable), and building 37k event dicts for that would
        be the duplicate this unit removes.
        """
        return _LazyJira(self)

    def _full_jira(self):
        with self._lock:
            if self._jira is None:
                try:
                    self._jira = rust_jira.build(self._jira_columns(), self.court)
                except Exception as exc:  # noqa: BLE001 - classified below
                    # The lazy build can hit the ingest lock *inside a route
                    # body*, after the wrapper's classifier has returned: the
                    # extension opens the store the first time a column is
                    # read. Without this, a lock here surfaces as a generic
                    # "store read failed" 503 instead of the retryable one.
                    from server import rust_compute

                    if rust_compute._is_locked(exc):
                        raise rust_compute.StoreLocked(str(exc)) from exc
                    raise
            return self._jira

    @property
    def gaps(self):
        """The stories the reviews digest's data gaps read, without events."""
        with self._lock:
            if self._gaps is None:
                columns = self._handle.jira_adapter(False)
                self._gaps = rust_jira.build(
                    columns, self.court, with_events=False)
            return self._gaps

    @property
    def epic_actors(self) -> dict[str, str]:
        """`EPIC:<object_id>` -> the epic object's `actor`, from the columns."""
        with self._lock:
            if self._epic_actors is None:
                columns = self._jira_columns()
                self._epic_actors = {
                    columns["epic_object_id"][index]: actor
                    for index, actor in enumerate(columns["epic_actor"])
                    if actor is not None
                }
            return self._epic_actors

    @property
    def threads(self) -> list[dict]:
        """`rules.load_threads`' dicts, for the hygiene digest's outcomes."""
        with self._lock:
            if self._threads is None:
                self._threads = rust_jira.threads(self._handle.thread_rows())
            return self._threads

    @property
    def open_threads(self) -> list[dict]:
        """The open threads, in the three keys `ticket_view.ticket` reads.

        `ticket` counts them per PR and reads nothing else, so closed threads
        and their other ten columns never leave the extension.
        """
        with self._lock:
            if self._open_threads is None:
                self._open_threads = rust_jira.open_threads(
                    self._handle.open_thread_rows())
            return self._open_threads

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
        """`rules.load_pr_sizes`: `object_id -> {diff_size, lines_added, …}`."""
        with self._lock:
            if self._sizes is None:
                self._sizes = self._handle.pr_sizes()
            return self._sizes

    def benchmarks(self):
        with self._lock:
            if self._benchmarks is None:
                self._benchmarks = ticket_view.benchmark_cohorts(
                    self.court, self._full_jira())
            return self._benchmarks


def build(handle) -> StoreInputs:
    """The court now; the Jira layer, threads, sizes and benchmarks on demand."""
    floor = min(
        (stamp for stamp in (handle.first_pr, handle.first_interval)
         if stamp is not None),
        default=handle.snapshot,
    )
    snapshot = _dt(handle.snapshot)
    court = rust_court.build(handle, (_dt(floor), snapshot))
    return StoreInputs(court, handle)
