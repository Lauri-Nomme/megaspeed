"""The ticket pages' inputs from the extension: a column-built court and Jira
layer, the open threads and the epic owners.

`analysis.tickets` is unchanged: it receives the same `BallCourt`/`JiraData`
objects `_analysis_bundle` builds, only from columns instead of the DuckDB
loader. The adapters are cached per store version by the wrapper, like the
bundle they replace, and the ticket payloads are cached by `server.app`.

Honest cost, reference store (2,758 PRs / 34.7k intervals / 37.5k story
events / 2,363 stories), first request in a fresh process:

* the extension's court load (the handle): ~345 ms — the same scan the loader
  does, priced by the same calendar;
* the Python side of `rust_court.build`: ~330 ms (the columns cross as lists;
  the object graph is what the loader builds too);
* the Jira layer: ~285 ms (the extension's scan ~135, the attribute JSON parse
  ~150) against `load_jira`'s ~257;
* the open threads, on first use: ~35 ms against `load_threads`' ~48.

So the first ticket request is the loader's own work split across the same
objects — measured equal within the run-to-run spread (see docs/port-status.md)
— and a warm one is ~14x faster because no DuckDB connection is opened at all.
"""

from __future__ import annotations

import threading
from datetime import datetime, timedelta

from analysis import tickets as ticket_view
from server import rust_court, rust_jira

_EPOCH = datetime(1970, 1, 1)


def _dt(micros):
    return None if micros is None else _EPOCH + timedelta(microseconds=int(micros))


class TicketInputs:
    """What the ticket/epic pages read, from the adapters."""

    __slots__ = ("court", "jira", "epic_actors", "_threads", "_benchmarks",
                 "_handle", "_lock")

    def __init__(self, court, jira, epic_actors, handle) -> None:
        self.court = court
        self.jira = jira
        self.epic_actors = epic_actors
        # The epic pages never read the review threads, and the ticket page
        # reads them once: building them at the adapter's own build time made
        # every epic request pay ~70 ms it never used.
        self._handle = handle
        self._threads = None
        self._benchmarks = None
        self._lock = threading.Lock()

    @property
    def open_threads(self) -> list[dict]:
        """The open review threads, in the three keys `ticket_view.ticket` reads.

        `ticket` counts them per PR and reads nothing else, so closed threads
        and their other ten columns never leave the extension.
        """
        with self._lock:
            if self._threads is None:
                self._threads = rust_jira.open_threads(
                    self._handle.open_thread_rows())
            return self._threads

    def benchmarks(self):
        with self._lock:
            if self._benchmarks is None:
                self._benchmarks = ticket_view.benchmark_cohorts(
                    self.court, self.jira)
            return self._benchmarks


def build(handle) -> TicketInputs:
    """The court, the Jira layer and the epic owners (threads come on demand)."""
    floor = min(
        (stamp for stamp in (handle.first_pr, handle.first_interval)
         if stamp is not None),
        default=handle.snapshot,
    )
    snapshot = _dt(handle.snapshot)
    court = rust_court.build(handle, (_dt(floor), snapshot))
    columns = handle.jira_adapter()
    data = rust_jira.build(columns, court)
    # `ticket_view.epic`/`epics_index` key the actor map by the EPIC's own
    # object_id, and the payload carries that same id.
    epic_actors = {
        columns["epic_object_id"][index]: actor
        for index, actor in enumerate(columns["epic_actor"])
        if actor is not None
    }
    return TicketInputs(court, data, epic_actors, handle)
