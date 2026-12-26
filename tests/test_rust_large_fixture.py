"""The large-store parity fixture: the court dump, every block, the body, a page.

docs/port-review.md §6.6/§7: every block-level assertion for 33k lines of Rust
was made on a two-PR fixture, and the numbers in `docs/port-status.md` came from
a store nobody can re-run. This module is the checked-in replacement:

* `tests/support/large_store_fixture.py` writes ~720 PRs across four
  repositories over a year, with sprints, vacations, sentinel verifications,
  review threads, CI builds, pushes that lose approvals and PR sizes — code, not
  a binary, one seed, no clock;
* the Python reference (`tests/support/court_fixture.py`) and the extension
  build the same court from it;
* the comparison is the **court dump** (`rust/msp-insights/court_dump.py`'s line
  format: every PR and every interval, field by field), **all seventeen batched
  blocks**, the **22-key insights body**, and **one ticket page** — the review
  found the fixture stopped at the blocks (`docs/port-review-2.md` §1 row 6).

The body and the page are compared with the same input discipline as
`tests/test_rust_compute.py::python_body`: the Python loaders
(`tests/support/reference.build`'s court, ticket layer, threads and sizes), the
reference's own window, caps and self-calibrated aging thresholds, and the
policy-lab artefact both engines read from the same file. That artefact is the
one input the reference cannot compute; it is built once here with the lab
(`cls.lab_seconds` records the cost: ~1.3 s on this store) and is ~3.1 kB, so
it stays a build, not a checked-in fixture.

Nothing here is skipped: `server.app` already refuses to import without the
extension, so this is a real gate on the build CI produces.

    python -m pytest tests/test_rust_large_fixture.py
"""

from __future__ import annotations

import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

import duckdb

from analysis import aging as aging_view
from analysis import ballcourt
from analysis import calendar as workcal
from analysis import jira as jira_analysis
from analysis import rules
from analysis import tickets as ticket_view
from ingest.store import iso
from server import app as app_module
from server import rust_compute
from server import rust_court
from tests.support import court_fixture, insights_reference, reference
from tests.support.large_store_fixture import (
    REPOS,
    build_large_store,
    tenant_calendar,
)

#: The blocks the batch exposes (`rust/msp-insights/src/batch.rs::NAMES`), each
#: paired with the Python function that still computes it.
BLOCKS = {
    "cycle_time": lambda c, j, w, s, t: rules.cycle_time(c, w),
    "flow_efficiency": lambda c, j, w, s, t: rules.flow_efficiency(c, w),
    "rework_loops": lambda c, j, w, s, t: rules.rework_loops(c, w),
    "time_to_first_review": lambda c, j, w, s, t: rules.time_to_first_review(c, w),
    "pr_size": lambda c, j, w, s, t: rules.pr_size(c, w, s),
    "review_cost": lambda c, j, w, s, t: rules.review_cost(c, w),
    "comment_tax": lambda c, j, w, s, t: rules.comment_tax(c, t, w),
    "waiting_time_decomposition":
        lambda c, j, w, s, t: jira_analysis.waiting_time_decomposition(c, j, w),
    "survival": lambda c, j, w, s, t: rules.time_to_merge(c, w),
    "stability": lambda c, j, w, s, t: jira_analysis.stability(c, j, w),
    "worklog_cross_check":
        lambda c, j, w, s, t: jira_analysis.worklog_cross_check(c, j, w),
    "conformance": lambda c, j, w, s, t: insights_reference.conformance(c, w),
    "rebase_waste": lambda c, j, w, s, t: insights_reference.rebase_waste(c, w),
    "refinement_cost": lambda c, j, w, s, t: jira_analysis.refinement_cost(c, j, w),
    "aging": lambda c, j, w, s, t: aging_view.rule_thresholds(c, j, w, None),
    "sprint_delivery": lambda c, j, w, s, t: jira_analysis.sprint_delivery(c, j, w),
    "point_churn": lambda c, j, w, s, t: jira_analysis.point_churn(c, j, w),
}


def micros(value: datetime) -> int:
    return int(
        (value - datetime(1970, 1, 1)).total_seconds() * 1_000_000
        + value.microsecond
    )


def without_clock(body: dict) -> dict:
    """Parsed values minus the request-clock reading (the route's one stamp)."""
    body = dict(body)
    body.pop("generated_at", None)
    return body


def _flag(value) -> str:
    return "true" if value else "false"


def court_dump(court) -> list[str]:
    """The `--court-dump` line format, as a list (one string per line).

    `rust/msp-insights/court_dump.py` prints exactly these interval lines; the
    PR lines are added here because the PR row (state, author, refs, links) is
    half of what the court is. Both arms of the comparison present the same
    `ballcourt.BallCourt` interface, so one function dumps both.
    """
    lines = [
        f"# snapshot {iso(court.snapshot)}",
        f"# prs {len(court.prs)} intervals {len(court.intervals)} events {court.events}",
    ]
    for state in sorted(court.prs, key=lambda state: state.pr["object_id"]):
        pr = state.pr
        lines.append("\t".join((
            "PR", pr["object_id"], pr["repo"], str(pr["pr_id"]), pr["state"],
            pr["actor"], iso(pr["created_ts"]),
            iso(pr["closed_ts"]) if pr["closed_ts"] else "",
            ",".join(pr["ticket_keys"]),
            str(len(state.commits)), str(len(state.events)),
            str(len(state.intervals)),
        )))
    for interval in court.intervals:
        holders = ",".join(
            f"{person}={hours:.6f}"
            for person, hours in interval.holder_hours.items()
        )
        lines.append("\t".join((
            "IV", interval.object_id, iso(interval.start), iso(interval.end),
            interval.phase, interval.ball, interval.ball_person or "",
            interval.by, interval.kind, interval.evidence or "",
            str(interval.commits), _flag(interval.open),
            ",".join(interval.ball_people), ",".join(interval.roster),
            ",".join(interval.pending_all), ",".join(interval.approved),
            _flag(interval.author_open), _flag(interval.ready), _flag(interval.ci),
            _flag(interval.abandoned), interval.activity,
            f"{interval.hours:.6f}", ",".join(interval.person_holders), holders,
        )))
    return lines


class LargeStoreParityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name).resolve()
        started = time.perf_counter()
        cls.store = build_large_store(cls.dir / "large.duckdb")
        cls.tenant = cls.store.stem
        tenant_calendar(cls.dir, cls.tenant)
        cls.build_seconds = time.perf_counter() - started
        cls.paths = rust_compute.Paths(
            calendar=app_module.CALENDAR_CONFIG, data_dir=cls.dir,
            service_root=app_module.REPO_ROOT,
        )
        cls.patches = [
            mock.patch.object(app_module, "TENANTS_DIR", cls.dir),
            mock.patch.object(app_module, "DEFAULT_TENANT", ""),
            mock.patch.object(app_module, "LOG", False),
        ]
        for patch in cls.patches:
            patch.start()
        started = time.perf_counter()
        cls.calendar = workcal.load(
            tenant=cls.tenant, tenants_dir=cls.dir,
            config_path=app_module.CALENDAR_CONFIG,
        )
        con = duckdb.connect(str(cls.store), read_only=True)
        try:
            cls.court = court_fixture.load(con, calendar=cls.calendar)
            cls.jira = court_fixture.load_jira(con, cls.court)
            # load_threads moved out of the shipped package with the insights
            # reference (v0.60.1); the fixture reads the harness copy.
            cls.threads = insights_reference.load_threads(con)
            cls.sizes = rules.load_pr_sizes(con)
            cls.reference_seconds = time.perf_counter() - started
            # the one input the reference cannot compute: the lab's report,
            # persisted where the extension reads it (prd/43 §1). Built once
            # here, then both sides read the same file.
            inputs = reference.ReferenceInputs(
                cls.court, cls.jira, cls.threads, cls.sizes)
            started = time.perf_counter()
            cls.lab = app_module._ensure_policy_lab(
                con, inputs, cls.tenant, cls.store, 1882, None)
            cls.lab_seconds = time.perf_counter() - started
        finally:
            con.close()
        # a ticket with a PR row on every panel: the page is only a page when
        # the story half and the PR half are both there (picked by key, never
        # by dict order)
        cls.ticket_key = next(
            story.key
            for story in sorted(cls.jira.stories, key=lambda story: story.key)
            if story.prs
        )
        started = time.perf_counter()
        cls.handle = rust_compute._handle(str(cls.store), cls.tenant, cls.paths)
        cls.window = rules.window_for(cls.court, None, cls.jira)
        cls.adapter = rust_court.build(cls.handle, cls.window)
        cls.adapter_seconds = time.perf_counter() - started

    @classmethod
    def tearDownClass(cls):
        for patch in reversed(cls.patches):
            patch.stop()
        cls.tmp.cleanup()

    def test_the_store_is_the_size_the_fixture_promises(self):
        # a silently shrunken generator would make every comparison below pass
        # over nothing; these numbers are the fixture's contract
        self.assertEqual(len(self.court.prs), 720)
        self.assertEqual(len({pr.pr["repo"] for pr in self.court.prs}), len(REPOS))
        self.assertGreater(len(self.court.intervals), 4000)
        self.assertGreater(self.court.events, 8000)
        self.assertGreater(len(self.jira.stories), 350)
        self.assertTrue(self.court.sentinels)
        self.assertEqual(sorted(self.court.bots), ["BbBb", "CcCc"])
        self.assertEqual(
            {person for person in self.calendar.vacations}, {"AaAa", "RrRr", "TtTt"},
        )

    def test_the_window_covers_every_pr(self):
        # the comparison is total, not a cohort: with days=None the window must
        # hold every PR the store has
        self.assertEqual(
            len(rules.cohort(self.court, self.window)), len(self.court.prs))

    def test_the_court_dump_is_identical(self):
        want = court_dump(self.court)
        got = court_dump(self.adapter)
        self.assertEqual(len(want), len(got), "the two dumps differ in length")
        for index, (left, right) in enumerate(zip(want, got)):
            if left != right:
                self.fail(f"court dump line {index} differs:\n  python: {left}\n"
                          f"  engine: {right}")

    def test_the_court_identities_agree(self):
        self.assertEqual(self.adapter.snapshot, self.court.snapshot)
        self.assertEqual(self.adapter.events, self.court.events)
        self.assertEqual(self.adapter.sentinels, self.court.sentinels)
        self.assertEqual(self.adapter.bots, self.court.bots)
        self.assertEqual(self.adapter.hours_mode, self.court.hours_mode)
        self.assertEqual(self.adapter.sources, self.court.sources)
        self.assertEqual(self.adapter.source_facts, self.court.source_facts)
        self.assertEqual(
            self.adapter.calendar.calendar_id(), self.court.calendar.calendar_id())

    def test_every_batched_block_is_identical(self):
        span = (micros(self.window[0]), micros(self.window[1]))
        blocks = self.handle.metrics(
            list(BLOCKS), span, None, None, None,
        )
        for name, block in BLOCKS.items():
            with self.subTest(block=name):
                want = block(
                    self.court, self.jira, self.window, self.sizes, self.threads)
                self.assertEqual(blocks[name], want, name)

    def python_body(self, days: int = 1882, level: str = "team") -> dict:
        """The 22-key payload from the moved reference and the Python loaders.

        The discipline of `tests/test_rust_compute.py::python_body`: court,
        ticket layer, threads, sizes, window and aging thresholds are the
        Python side's own; only the lab's report and the yield it implies come
        from the persisted artefact both engines read (`self.lab`).
        """
        window = rules.window_for(self.court, float(days), self.jira)
        body = insights_reference.insights(
            self.court, self.threads, window, level=level,
            bots=self.court.bots, sizes=self.sizes, jira=self.jira,
            caps=rules.default_size_caps(),
            policy_lab=self.lab,
            # prd/62: the lab-implied step yield (warning dot only)
            implied=(self.lab or {}).get("implied_yield"),
            # prd/59: the reference's own self-calibrated thresholds
            aging=aging_view.rule_thresholds(self.court, self.jira, window),
        )
        # the four keys the route adds to the body it returns
        body["tenant"] = self.tenant
        body["calendar_id"] = self.court.calendar_id
        body["repo"] = None
        body["legend"] = app_module.analyse.person_legend(
            self.court, self.jira.stories, window=window)
        return body

    def test_the_insights_body_is_identical(self):
        """The whole payload on the large store, not just its metric blocks."""
        body = self.python_body()
        # a shrunken body would make the comparison below vacuous
        self.assertEqual(len(body), 22, sorted(body))
        self.assertEqual(len(body["metrics"]), 27, sorted(body["metrics"]))
        rust = rust_compute.insights(
            days=1882, level="team", tenant=self.tenant, path=self.store,
            repo=None, caps=rules.default_size_caps(), paths=self.paths,
        )
        self.assertIsNotNone(rust, "the extension refused the large store")
        self.assertEqual(without_clock(body), without_clock(rust))

    def test_a_ticket_page_is_identical(self):
        """One page payload, assembled from the Python loaders and the adapters.

        `analysis/tickets.ticket` is the shipped view; the two sides differ only
        in the inputs it reads — `reference.ReferenceInputs` (the Python
        loaders) versus `app_module._store_inputs` (the extension's columns).
        The route's two added keys are added here so the payload is the page.
        """
        inputs = reference.ReferenceInputs(
            self.court, self.jira, self.threads, self.sizes)
        want = ticket_view.ticket(
            self.court, self.jira, self.ticket_key,
            threads=inputs.open_threads, benchmarks=inputs.benchmarks(),
        )
        self.assertIsNotNone(want, self.ticket_key)
        want["tenant"] = self.tenant
        want["calendar_id"] = self.court.calendar_id
        self.assertTrue(want["prs"], "the page does not carry the PR half")
        with app_module._store_inputs(self.tenant, self.store) as adapted:
            got = ticket_view.ticket(
                adapted.court, adapted.jira, self.ticket_key,
                threads=adapted.open_threads, benchmarks=adapted.benchmarks(),
            )
            got["tenant"] = self.tenant
            got["calendar_id"] = adapted.court.calendar_id
        self.assertEqual(want, got)

    def test_a_repo_scope_is_the_same_slice(self):
        # multi-repo is the fixture's reason to exist: the `?repo=` view must be
        # the Python `scope_to_repo` court, dump line for dump line
        repo = REPOS[2]
        scoped_python = ballcourt.scope_to_repo(self.court, repo)
        scoped_engine = rust_court.build(self.handle, self.window, repo)
        self.assertEqual(court_dump(scoped_python), court_dump(scoped_engine))

    def test_the_blocks_name_the_same_population(self):
        # the blocks above compare whole payloads; this pins the counts a
        # shrunken cohort would hide behind an equal-but-empty answer
        span = (micros(self.window[0]), micros(self.window[1]))
        blocks = self.handle.metrics(["cycle_time", "rework_loops"], span,
                                     None, None, None)
        merged = [pr for pr in self.court.prs if pr.pr["closed_ts"]
                  and pr.pr["state"] == "merged"]
        self.assertGreater(len(merged), 300)
        self.assertEqual(blocks["cycle_time"]["n"], len(merged))


if __name__ == "__main__":
    unittest.main()
