"""prd/104 §8.8: a metric that changes meaning with the forge says so.

`review_rounds` and `approval loss` are measured differently on a forge that
resets an approval on every push than on one that only does so when branch
protection is configured to dismiss stale approvals. The store must therefore
declare the mixture rather than report a confident number across it.

The plumbing under test is one cheap fact: `BallCourt.sources`, the distinct
`ingest_runs.source` values.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from analysis import ballcourt
from ingest import fixtures
from ingest.bundle import read_bundle
from ingest.config import Config
from ingest.importer import import_bundle
from ingest.scrape import scrape
from ingest.store import connect, write_run
from ingest.transport import FixtureTransport
from server import digest as digest_view
from server import query_layer  # noqa: F401  (ensures the import graph loads)
from tests.support import court_fixture


def _store(root: Path, *, github_run: bool) -> Path:
    cfg = Config(
        db_path=root / "store.duckdb",
        identity_path=root / "identity.json",
        ticket_regex=r"\b[A-Z]+-\d+\b",
        key_shape=r"^[A-Z][A-Z0-9_]{0,9}-\d{1,6}$",
        repos=[("ENG", "platform"), ("ENG", "mobile")],
        ticket_projects=("PROJ", "OPS", "ARCH"),
        text_backend="mock",
    )
    bundle = root / "fixture.tgz"
    scrape(cfg, FixtureTransport(fixtures.generate(n=12, seed=7)), "fixture",
           out=bundle, state_dir=root / "state")
    import_bundle(cfg, bundle)
    if github_run:
        con = connect(cfg.db_path)
        try:
            write_run(con, {
                "run_id": "github-test-1",
                "source": "github",
                "as_of": "2026-12-20T00:00:00Z",
                "source_watermark": None,
                "classifier_version": "deterministic-v2",
                "prs_seen": 0, "prs_kept": 0, "prs_dropped": 0,
                "events_written": 0, "events_skipped": 0,
            })
        finally:
            con.close()
    return cfg.db_path


class SourceCaveatTests(unittest.TestCase):
    def test_the_court_reports_the_sources_it_was_built_from(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = _store(Path(tmp), github_run=True)
            con = connect(db, read_only=True)
            try:
                court = court_fixture.load(con)
            finally:
                con.close()
        self.assertEqual(set(court.sources), {"fixture", "github"})

    def test_a_single_forge_store_carries_no_source_gap(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = _store(Path(tmp), github_run=False)
            con = connect(db, read_only=True)
            try:
                court = court_fixture.load(con)
            finally:
                con.close()
        self.assertEqual(set(court.sources), {"fixture"})
        self.assertEqual(digest_view.source_gaps(court), [])

    def test_a_mixed_store_declares_every_metric_that_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = _store(Path(tmp), github_run=True)
            con = connect(db, read_only=True)
            try:
                court = court_fixture.load(con)
            finally:
                con.close()
        fields = {gap["field"] for gap in digest_view.source_gaps(court)}
        # prd/104 phase 2 §8.8: the round definition and the first-review cohort
        # join the push history and approval loss. ``pr_size``/``cycle`` are
        # deliberately absent -- their definitions did not move.
        self.assertEqual(
            fields, {"push history", "review rounds", "first review", "approval loss"}
        )
        for gap in digest_view.source_gaps(court):
            self.assertTrue(gap["why"])
            # the caveat must describe the behaviour, not just name a product
            self.assertRegex(
                gap["why"],
                r"force push|dismiss|approval|round|draft|review",
            )

    def test_a_github_run_that_recorded_no_counters_says_it_did_not_record(self):
        # The half-migrated case, through the real store: the run exists, the
        # counters are NULL. That is "we did not record it", never "measurable".
        with tempfile.TemporaryDirectory() as tmp:
            db = _store(Path(tmp), github_run=True)
            con = connect(db, read_only=True)
            try:
                court = court_fixture.load(con)
            finally:
                con.close()
        facts = court.source_facts["github"]
        self.assertEqual(facts["measured_runs"], 0)
        self.assertIsNone(facts["pushes_without_dismissal"])
        why = {gap["field"]: gap["why"] for gap in digest_view.source_gaps(court)}
        self.assertIn("did not record", why["approval loss"])
        self.assertNotIn("measurable there", why["approval loss"])

    def test_a_store_with_no_github_run_has_no_cross_forge_caveat(self):
        # Two Bitbucket source labels and a Jira source are not "the change":
        # a store that was never read from the newer forge has nothing to warn
        # about, and a caveat that cannot change a decision is noise.
        with tempfile.TemporaryDirectory() as tmp:
            db = _store(Path(tmp), github_run=False)
            con = connect(db)
            try:
                for source in ("hans", "jira-cloud"):
                    write_run(con, {
                        "run_id": f"{source}-1", "source": source,
                        "as_of": "2026-12-20T00:00:00Z",
                        "source_watermark": None,
                        "classifier_version": "deterministic-v2",
                        "prs_seen": 0, "prs_kept": 0, "prs_dropped": 0,
                        "events_written": 0, "events_skipped": 0,
                    })
            finally:
                con.close()
            con = connect(db, read_only=True)
            try:
                court = court_fixture.load(con)
            finally:
                con.close()
        self.assertEqual(set(court.sources), {"fixture", "hans", "jira-cloud"})
        self.assertEqual(digest_view.source_gaps(court), [])
        self.assertEqual(digest_view.pr_forges(court), frozenset({"bitbucket"}))


class RoundDeltaTests(unittest.TestCase):
    """§8.8: withhold the round delta for two *forges*, not for two labels.

    ``hans`` is an offline capture of the same forge as ``bitbucket-dc`` and the
    ``jira-*`` sources carry no PRs, so a store built from
    ``{bitbucket-dc, hans, jira-cloud}`` has one PR forge and a comparable round
    count. Counting sources instead withheld the delta for no reason.
    """

    def court(self, sources):
        return SimpleNamespace(sources=frozenset(sources), intervals=[],
                               snapshot=None, hours_mode="elapsed")

    def flow(self, sources):
        court = self.court(sources)
        cycle = {"median_hours": 10.0, "p85_hours": 20.0, "n": 8, "rows": []}
        rounds = {"mean_rounds": 1.0, "n": 8}
        previous_cycle = {"median_hours": 10.0, "p85_hours": 20.0, "n": 8,
                          "rows": []}
        blocks = {
            "cycle_time": cycle,
            "flow_efficiency": {"aggregate_efficiency": 0.5, "n": 8},
            "waiting_time_decomposition": {"segments": {}, "stories": 0,
                                           "order": []},
            "rework_loops": rounds,
        }
        with mock.patch.object(
                digest_view, "_batched",
                side_effect=[blocks, {
                    "cycle_time": previous_cycle,
                    "flow_efficiency": {"aggregate_efficiency": 0.5, "n": 8},
                    "rework_loops": rounds,
                }]), \
             mock.patch.object(digest_view, "_stability",
                               return_value={"available": False, "wip": {}}):
            return digest_view.flow(
                tenant="demo", court=court, jira=None, window=None,
                previous_window=None, days=7.0, path=Path("/nonexistent/store"),
            )

    def test_one_forge_behind_two_labels_keeps_the_round_delta(self):
        view = self.flow({"bitbucket-dc", "hans", "jira-cloud"})
        self.assertNotIn("flow.delta_rounds",
                         {gap["field"] for gap in view["gaps"]})
        self.assertIn("Δ review rounds",
                      [kpi["label"] for kpi in view["kpis"]])

    def test_two_forges_withhold_the_round_delta(self):
        view = self.flow({"bitbucket-dc", "github"})
        self.assertIn("flow.delta_rounds",
                      {gap["field"] for gap in view["gaps"]})
        self.assertNotIn("Δ review rounds",
                         [kpi["label"] for kpi in view["kpis"]])

    def test_the_mapping_names_a_family_for_every_pr_source(self):
        self.assertEqual(digest_view.pr_forges(self.court({"bitbucket-dc", "hans"})),
                         frozenset({"bitbucket"}))
        # the fixture corpus is the same DC shape, generated for tests
        self.assertEqual(digest_view.pr_forges(self.court({"fixture", "bitbucket-dc"})),
                         frozenset({"bitbucket"}))
        self.assertEqual(digest_view.pr_forges(self.court({"github"})),
                         frozenset({"github"}))
        # a Jira source is not a PR source at all
        self.assertEqual(digest_view.pr_forges(self.court({"jira-cloud"})),
                         frozenset())


class CaveatWordingTests(unittest.TestCase):
    """Every caveat must be true of *this* store, one forge or two."""

    def court(self, sources):
        return SimpleNamespace(sources=frozenset(sources), source_facts={
            "github": {"last_as_of": "2026-12-20T00:00:00Z",
                       "pushes_without_dismissal": 0,
                       "dismissal_setting_unknown": False,
                       "measured_runs": 2, "runs": 2},
        })

    def test_a_github_only_store_is_not_told_it_mixes_forges(self):
        gaps = {gap["field"]: gap["why"]
                for gap in digest_view.source_gaps(self.court({"github"}))}
        self.assertEqual(set(gaps), {"push history", "review rounds",
                                     "first review", "approval loss"})
        for why in gaps.values():
            self.assertNotIn("mixes forges", why)
        # ... while still saying what is true: the newer forge's push count is
        # a floor, because a fast-forward push is only a head delta there.
        self.assertIn("floor", gaps["push history"])
        self.assertIn("fast-forward", gaps["push history"])

    def test_a_mixed_store_is_told_the_same_thing(self):
        gaps = {gap["field"]: gap["why"]
                for gap in digest_view.source_gaps(
                    self.court({"bitbucket-dc", "github"}))}
        self.assertNotIn("mixes forges", gaps["push history"])
        self.assertIn("floor", gaps["review rounds"])


if __name__ == "__main__":
    unittest.main()
