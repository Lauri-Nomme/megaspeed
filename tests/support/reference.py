"""The Python loader objects shaped like the extension's `StoreInputs`.

`server.app`'s views take one object exposing `court`, `jira`, `threads`,
`open_threads`, `sizes`, `bots`, `gaps`, `benchmarks()` and `epic_actors`.
Production always passes the extension's `StoreInputs`; tests pass this one to
get the independent Python reference (built by `tests/support/court_fixture`).

Nothing in `analysis/` or `server/` imports this module.
"""

from __future__ import annotations

from tests.support import insights_reference

from analysis import calendar as workcal
from analysis import rules as insights_rules
from analysis import tickets as ticket_view
from tests.support import court_fixture


class ReferenceInputs:
    """The Python loader's court/Jira layer, shaped like `StoreInputs`."""

    adapted = False

    def __init__(self, court, jira, threads=None, sizes=None, epic_actors=None):
        self.court = court
        self.jira = jira
        self._threads = threads
        self._sizes = sizes
        self._epic_actors = epic_actors
        self._benchmarks = None

    @property
    def threads(self):
        return self._threads

    @property
    def open_threads(self):
        return self._threads

    @property
    def sizes(self):
        return self._sizes

    @property
    def bots(self):
        return self.court.bots

    @property
    def gaps(self):
        return self.jira

    @property
    def epic_actors(self):
        return self._epic_actors

    def benchmarks(self):
        if self._benchmarks is None:
            self._benchmarks = ticket_view.benchmark_cohorts(
                self.court, self.jira)
        return self._benchmarks


def calendar(tenant: str = "", paths=None):
    """The calendar the bundle used: the app's config + the tenant override.

    ``paths`` is the caller's ``rust_compute.Paths`` (a temp tenants directory
    in the tests); the default is the service's own layout, so a caller that
    does not care about the calendar gets the committed one.
    """
    from server import rust_compute

    paths = paths or rust_compute.DEFAULT_PATHS
    return workcal.load(
        tenant=tenant,
        tenants_dir=paths.data_dir,
        config_path=paths.calendar,
    )


def build(con, *, with_threads: bool = True, with_sizes: bool = True,
          with_calendar: bool = True, tenant: str = "", paths=None):
    """The loader objects for one open connection.

    ``with_calendar`` matches what the old bundle did: the app's calendar
    config (so business-hour numbers line up with the extension's).
    """
    court = court_fixture.load(
        con, calendar=calendar(tenant, paths) if with_calendar else None)
    jira = court_fixture.load_jira(con, court)
    threads = insights_reference.load_threads(con) if with_threads else None
    sizes = insights_rules.load_pr_sizes(con) if with_sizes else None
    return ReferenceInputs(court, jira, threads, sizes)
