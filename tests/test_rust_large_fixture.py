"""The large-store golden gate: court dump, blocks, body, page and identities.

docs/port-review.md §6.6/§7 and port-review-2 §4.8: the checked-in replacement
for a hand-run store.  `tests/support/large_store_fixture.py` writes 720 PRs
across four repositories over a year (fixed seed, no clock); the golden values
in `tests/support/golden/large_store.json` were recorded from the Python
reference (`insights_reference.py` + `court_fixture.py`, since deleted) before
the reference was retired.

What is compared:

* the **court dump** (`rust/msp-insights/court_dump.py`'s line format plus the
  PR lines), field by field and by canonical digest;
* the **court identities** (snapshot, events, sentinels, bots, hours mode,
  sources, source facts, calendar id);
* **all seventeen batched blocks** by canonical digest and byte size;
* the **22-key insights body** (28/1882 days × team/person, a repo scope and
  size caps) — same lab artefact on both sides when it was recorded;
* **one ticket page** and a **repo-scoped court dump**.

The fixture store is generated in a temp dir; the policy-lab artefact is built
once here by the lab (the one input both engines read from the same file).
Nothing here is skipped: `server.app` refuses to import without the extension.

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

from analysis import ballcourt
from analysis import calendar as workcal
from analysis import rules
from ingest.store import iso
from server import app as app_module
from server import rust_compute
from server import rust_court
from tests.support import court_fixture, golden, reference
from tests.support.large_store_fixture import (
    REPOS,
    build_large_store,
    tenant_calendar,
)

GOLD = golden.load("large_store.json")


def micros(value: datetime) -> int:
    return int(
        (value - datetime(1970, 1, 1)).total_seconds() * 1_000_000
        + value.microsecond
    )


def _flag(value) -> str:
    return "true" if value else "false"


def court_dump(court) -> list[str]:
    """The `--court-dump` line format, as a list (one string per line)."""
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
            cls.threads = court_fixture.load_threads(con)
            cls.sizes = court_fixture.load_pr_sizes(con)
            cls.reference_seconds = time.perf_counter() - started
            # the one input the oracle could not compute: the lab's report,
            # persisted where the extension reads it (prd/43 §1)
            inputs = reference.ReferenceInputs(
                cls.court, cls.jira, cls.threads, cls.sizes)
            started = time.perf_counter()
            cls.lab = app_module._ensure_policy_lab(
                con, inputs, cls.tenant, cls.store, 1882, None)
            cls.lab_seconds = time.perf_counter() - started
        finally:
            con.close()
        cls.ticket_key = GOLD["fixture"]["ticket_key"]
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
        fixture = GOLD["fixture"]
        self.assertEqual(len(self.court.prs), fixture["prs"])
        self.assertEqual(len({pr.pr["repo"] for pr in self.court.prs}),
                         len(REPOS))
        self.assertEqual(len(self.court.intervals), fixture["intervals"])
        self.assertEqual(self.court.events, fixture["events"])
        self.assertEqual(len(self.jira.stories), fixture["stories"])
        self.assertTrue(self.court.sentinels)
        self.assertEqual(sorted(self.court.bots), fixture["bots"])
        self.assertEqual(sorted(self.calendar.vacations), fixture["vacations"])

    def test_the_window_covers_every_pr(self):
        self.assertEqual(
            len(rules.cohort(self.court, self.window)), len(self.court.prs))

    def test_the_court_dump_matches_the_golden(self):
        got = court_dump(self.adapter)
        self.assertEqual(len(got), GOLD["court_dump"]["lines"])
        entry = golden.entry("\n".join(got))
        self.assertEqual(entry["sha256"], GOLD["court_dump"]["sha256"])
        self.assertEqual(entry["bytes"], GOLD["court_dump"]["bytes"])

    def test_the_court_identities_agree(self):
        got = golden.normalise({
            "snapshot": self.adapter.snapshot,
            "events": self.adapter.events,
            "sentinels": self.adapter.sentinels,
            "bots": self.adapter.bots,
            "hours_mode": self.adapter.hours_mode,
            "sources": self.adapter.sources,
            "source_facts": self.adapter.source_facts,
            "calendar_id": self.adapter.calendar.calendar_id(),
        })
        self.assertEqual(got, GOLD["identities"])

    def test_every_batched_block_matches_the_golden(self):
        span = (micros(self.window[0]), micros(self.window[1]))
        names = list(GOLD["blocks"])
        blocks = self.handle.metrics(names, span, None, None, None)
        for name in names:
            with self.subTest(block=name):
                self.assertEqual(
                    golden.entry(blocks[name]), GOLD["blocks"][name], name)

    def rust_body(self, days, level, *, repo=None, caps=None):
        with app_module.store_conn(self.store) as con:
            with app_module._store_inputs(self.tenant, self.store) as inputs:
                app_module._ensure_policy_lab(
                    con, inputs, self.tenant, self.store, days, repo)
        return rust_compute.insights(
            days=days, level=level, tenant=self.tenant, path=self.store,
            repo=repo, caps=caps or rules.default_size_caps(),
            paths=self.paths,
        )

    def test_the_insights_bodies_match_the_goldens(self):
        cases = []
        for days in (28, 1882):
            for level in ("team", "person"):
                cases.append((f"{days}:{level}", days, level, None, None))
        for repo in REPOS:
            for days in (28, 1882):
                for level in ("team", "person"):
                    cases.append((
                        f"repo:{repo}:{days}:{level}", days, level, repo, None,
                    ))
        for caps in (
            {"commits": 5, "lines": 200},
            {"commits": rules.SIZE_CAP_MIN, "lines": rules.SIZE_CAP_MIN},
            {"commits": rules.SIZE_CAP_MAX, "lines": rules.SIZE_CAP_MAX},
        ):
            cases.append((
                f"caps:{caps['commits']}:{caps['lines']}", 1882, "team",
                None, caps,
            ))
        for key, days, level, repo, caps in cases:
            with self.subTest(case=key):
                body = self.rust_body(
                    days, level, repo=repo, caps=caps)
                self.assertIsNotNone(body, "the extension refused the large store")
                want = GOLD["bodies"][key]
                self.assertEqual(len(body), want["keys"], sorted(body))
                self.assertEqual(len(body["metrics"]), want["metrics"],
                                 sorted(body["metrics"]))
                self.assertEqual(
                    golden.entry(body, drop_clock=True)["sha256"],
                    want["sha256"], key)

    def test_a_ticket_page_matches_the_golden(self):
        with app_module._store_inputs(self.tenant, self.store) as adapted:
            got = app_module.ticket_view.ticket(
                adapted.court, adapted.jira, self.ticket_key,
                threads=adapted.open_threads, benchmarks=adapted.benchmarks(),
            )
            got["tenant"] = self.tenant
            got["calendar_id"] = adapted.court.calendar_id
        self.assertTrue(got["prs"], "the page does not carry the PR half")
        self.assertEqual(len(got["prs"]), GOLD["ticket_page"]["prs"])
        self.assertEqual(
            golden.entry(got, drop_clock=True), {
                "sha256": GOLD["ticket_page"]["sha256"],
                "bytes": GOLD["ticket_page"]["bytes"],
            })

    def test_a_repo_scope_matches_the_golden(self):
        repo = REPOS[2]
        scoped = rust_court.build(self.handle, self.window, repo)
        lines = court_dump(scoped)
        want = GOLD["repo_scope"][repo]
        self.assertEqual(len(lines), want["lines"])
        self.assertEqual(len(scoped.prs), want["prs"])
        entry = golden.entry("\n".join(lines))
        self.assertEqual(entry["sha256"], want["sha256"])
        self.assertEqual(entry["bytes"], want["bytes"])

    def test_the_blocks_name_the_same_population(self):
        span = (micros(self.window[0]), micros(self.window[1]))
        blocks = self.handle.metrics(["cycle_time", "rework_loops"], span,
                                     None, None, None)
        merged = [pr for pr in self.court.prs if pr.pr["closed_ts"]
                  and pr.pr["state"] == "merged"]
        self.assertGreater(len(merged), 300)
        self.assertEqual(blocks["cycle_time"]["n"], len(merged))
        self.assertEqual(len(merged), GOLD["counts"]["merged_prs"])
        self.assertEqual(len(rules.cohort(self.court, self.window)),
                         GOLD["counts"]["window_prs"])


if __name__ == "__main__":
    unittest.main()
