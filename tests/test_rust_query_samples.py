"""The query layer's ported sample emitters.

Compares the extension's ``query_samples`` with the Python side for every
ported metric (window, cohort, value and dims). Every metric's Python side is
the moved reference in ``tests/support/query_reference.py``; no shipped Python
emitter remains. The documents are then run
at team and person level, on the fixture and on the repo's ``data/`` stores
when present. Skips when the extension is absent.

    python -m pytest tests/test_rust_query_samples.py
"""

from __future__ import annotations

import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

from analysis import ballcourt
from analysis import query_facts as facts
from analysis import query_registry as registry
from server import app as app_module
from server import query_layer
from server import rust_compute
from tests.query_support import AS_OF, T0, Fixture
from tests.support import query_reference
from tests.support import reference

EXTENSION = rust_compute.available()

#: Every metric's Python side is the moved reference, so the parity test
#: compares two implementations — never the engine with itself.
REFERENCE_ONLY = frozenset(query_reference.EMITTERS)

#: The repo's own stores, when checked out: the 131-PR delivery store and the
#: PR + Jira one. A worktree without ``data/`` simply runs the fixture cases.
DATA = Path(__file__).resolve().parent.parent / "data"


def python_emit(metric, court, data, window, kind):
    """The Python side of one metric: always the moved reference."""
    return query_reference.emit(metric, court, data, window, kind)


def _build_store():
    from tests.support.store_fixture import build_store
    return build_store


def _rich_fixture() -> Fixture:
    """Reviews, post-review pushes, an unapproval and stories with an epic.

    Every row of the three ported metrics is exercised: a completed and an
    open first-review wait, a PR with two counted rounds and one whose push is
    excluded, and stories in both the completed and the open cohort.
    """
    fx = Fixture()
    fx.pr(1, "AaAa", T0, state="merged", closed=T0 + timedelta(days=4),
          tickets=("DEMO-1",))
    fx.review_comment(1, "RrRr", 10)
    fx.event(1, "pr_pushed", "AaAa", 30, push_class="content")
    fx.event(1, "pr_unapproved", "RrRr", 34, cause="comment")
    fx.pr(2, "BbBb", T0 + timedelta(days=1), state="merged",
          closed=T0 + timedelta(days=3), tickets=("DEMO-2",))
    fx.review_comment(2, "RrRr", 12)
    # a pure rebase that lost no approval is not a round
    fx.event(2, "pr_pushed", "BbBb", 20, push_class="pure_rebase")
    # a push-induced unapproval is the same round as its push
    fx.event(2, "pr_pushed", "BbBb", 24, push_class="content")
    fx.event(2, "pr_unapproved", "RrRr", 25, cause="push")
    # a pre-first-review push is setup, not rework
    fx.pr(3, "CcCc", T0 + timedelta(days=2), state="merged",
          closed=T0 + timedelta(days=5), tickets=("DEMO-3",))
    fx.event(3, "pr_pushed", "CcCc", 2, push_class="content")
    # open and never reviewed: the censored first-review sample
    fx.pr(4, "DdDd", AS_OF - timedelta(days=2), tickets=("DEMO-4",))
    for index in (1, 2, 3):
        created = T0 + timedelta(days=index)
        fx.story(f"DEMO-{index}", created, done=created + timedelta(days=3),
                 epic="DEMO-100")
    fx.story("DEMO-4", T0 + timedelta(days=4), epic="DEMO-100")
    fx.epic("DEMO-100")
    return fx


def _pr_only_fixture() -> Fixture:
    """PRs with reviews and rounds, and not one STORY: the no-Jira case."""
    fx = Fixture()
    fx.pr(1, "AaAa", T0, state="merged", closed=T0 + timedelta(days=4),
          tickets=("DEMO-1",))
    fx.review_comment(1, "RrRr", 10)
    fx.event(1, "pr_pushed", "AaAa", 30, push_class="content")
    fx.pr(2, "BbBb", AS_OF - timedelta(days=2), tickets=("DEMO-2",))
    return fx


class _StoreCase(unittest.TestCase):
    """One store's court/Jira pair and the extension session over it."""

    store: Path
    tenant: str

    @classmethod
    def inputs(cls):
        paths = rust_compute.Paths(
            calendar=app_module.CALENDAR_CONFIG,
            data_dir=cls.store.parent,
            service_root=app_module.REPO_ROOT,
        )
        with app_module.store_conn(cls.store) as con:
            built = reference.build(con, paths=paths)
        return built.court, built.jira, paths

    def windows(self, court):
        return {
            28: ballcourt.window_from_events(court, 28.0),
            1882: ballcourt.window_from_events(court, 1882.0),
        }


@unittest.skipUnless(EXTENSION, "the msp_insights extension is not installed")
class RustQuerySampleTests(_StoreCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name).resolve()
        cls.store = _build_store()(cls.dir / "fixture.duckdb")
        cls.tenant = cls.store.stem
        cls.court, cls.jira, cls.paths = cls.inputs()
        cls.patches = [
            mock.patch.object(app_module, "TENANTS_DIR", cls.dir),
            mock.patch.object(app_module, "DEFAULT_TENANT", ""),
            mock.patch.object(app_module, "LOG", False),
            mock.patch.object(facts, "SAMPLE_SOURCE", rust_compute.query_samples),
        ]
        for patch in cls.patches:
            patch.start()

    @classmethod
    def tearDownClass(cls):
        for patch in reversed(cls.patches):
            patch.stop()
        cls.tmp.cleanup()

    def test_every_portable_metric_matches_python(self):
        for days, window in self.windows(self.court).items():
            for metric in facts.RUST_SAMPLES:
                kind = registry.METRICS[metric]["default_window_kind"]
                with self.subTest(metric=metric, days=days):
                    want = python_emit(
                        metric, self.court, self.jira, window, kind)
                    with rust_compute.query_session(
                            self.tenant, self.store, (metric,),
                            paths=self.paths):
                        got = facts.emit(
                            metric, self.court, self.jira, window, kind)
                    self.assertEqual(got, want)
                    self.assertEqual(got.available, want.available)
                    self.assertEqual(got.reason, want.reason)

    def test_every_metric_has_no_shipped_python_implementation(self):
        """The engine is every metric's only source; outside a session too."""
        self.assertFalse(hasattr(facts, "EMITTERS"))
        window = self.windows(self.court)[1882]
        for metric in sorted(registry.METRICS):
            self.assertIn(metric, facts.RUST_SAMPLES)
            self.assertFalse(hasattr(facts, f"emit_{metric}"))
            kind = registry.METRICS[metric]["default_window_kind"]
            with self.assertRaises(facts.SampleRefused) as caught:
                facts.emit(metric, self.court, self.jira, window, kind)
            self.assertEqual(caught.exception.metric, metric)

    def test_a_multi_metric_batch_is_one_fetch(self):
        """Two metrics in one session share the handle's batch."""
        window = self.windows(self.court)[1882]
        with mock.patch.object(
                rust_compute, "_handle", wraps=rust_compute._handle) as spy:
            with rust_compute.query_session(
                    self.tenant, self.store, ("cycle", "throughput"),
                    paths=self.paths):
                facts.emit("cycle", self.court, self.jira, window, "created")
                facts.emit(
                    "throughput", self.court, self.jira, window, "closed_in")
            # one handle resolution for both metrics
            self.assertEqual(spy.call_count, 1)

    def test_the_source_answers_none_outside_a_session(self):
        window = self.windows(self.court)[1882]
        self.assertIsNone(rust_compute.query_samples(
            facts.RUST_SAMPLES, window))
        # and a plain emit without a session refuses for every metric
        for metric in sorted(registry.METRICS):
            with self.subTest(metric=metric):
                kind = registry.METRICS[metric]["default_window_kind"]
                with self.assertRaises(facts.SampleRefused):
                    facts.emit(metric, self.court, self.jira, window, kind)


@unittest.skipUnless(EXTENSION, "the msp_insights extension is not installed")
class PortedDocumentParityTests(_StoreCase):
    """One document, two sample engines: the moved reference and the extension.

    Runs each of the three ported metrics through the document layer at 28 and
    1882 days, team and person, plus an empty window and a no-Jira store: the
    samples come from ``query_reference`` in one run and from the extension in
    the other, and the whole envelope must be equal.
    """

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name).resolve()
        cls.store = _rich_fixture().write(cls.dir / "rich.duckdb")
        cls.tenant = cls.store.stem
        cls.court, cls.jira, cls.paths = cls.inputs()
        # a PR-only store: no Jira layer, so story_count has nothing to count
        cls.no_jira = _pr_only_fixture().write(cls.dir / "pronly.duckdb")
        cls.no_jira_court, cls.no_jira_data, cls.no_jira_paths = _inputs_for(
            cls.no_jira, cls.dir)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def execute(self, document, *, court=None, jira=None, store=None,
                reference_source: bool):
        court = court or self.court
        jira = jira or self.jira
        store = store or self.store
        paths = rust_compute.Paths(
            calendar=app_module.CALENDAR_CONFIG, data_dir=self.dir,
            service_root=app_module.REPO_ROOT,
        )
        source = query_reference.source(court, jira) if reference_source else None
        with mock.patch.object(facts, "SAMPLE_SOURCE",
                               source or rust_compute.query_samples):
            with rust_compute.query_session(
                    self.tenant, store, app_module._document_metrics(document),
                    paths=paths):
                return query_layer.execute(
                    document, court=court, data=jira,
                    snapshot=court.snapshot, tenant=self.tenant,
                )

    def document(self, metric: str, *, days, group=None):
        allowed = set(registry.METRICS[metric]["aggs"])
        aggs = [agg for agg in ("count", "mean", "p50") if agg in allowed]
        document = {
            "shape": "aggregate",
            "metrics": [{"name": metric, "aggs": aggs}],
            "window": {"days": days},
        }
        if group:
            document["group_by"] = [{"dim": group}]
        return document

    def test_team_and_person_agree_with_the_reference(self):
        for metric in sorted(REFERENCE_ONLY):
            for days in (28, 1882):
                for group in (None, "person"):
                    document = self.document(metric, days=days, group=group)
                    with self.subTest(metric=metric, days=days, group=group):
                        engine = self.execute(document, reference_source=False)
                        moved = self.execute(document, reference_source=True)
                        for key in ("query_id", "server_ms", "bytes"):
                            engine.pop(key, None)
                            moved.pop(key, None)
                        self.assertEqual(engine, moved)

    def test_an_empty_window_is_equal(self):
        for metric in sorted(REFERENCE_ONLY):
            document = self.document(metric, days=1)
            with self.subTest(metric=metric):
                engine = self.execute(document, reference_source=False)
                moved = self.execute(document, reference_source=True)
                for key in ("query_id", "server_ms", "bytes"):
                    engine.pop(key, None)
                    moved.pop(key, None)
                self.assertEqual(engine, moved)

    def test_a_no_jira_store_says_why_on_both_sides(self):
        document = self.document("story_count", days=1882)
        engine = self.execute(
            document, court=self.no_jira_court, jira=self.no_jira_data,
            store=self.no_jira, reference_source=False,
        )
        moved = self.execute(
            document, court=self.no_jira_court, jira=self.no_jira_data,
            store=self.no_jira, reference_source=True,
        )
        self.assertEqual(engine["blocks"], moved["blocks"])
        block = engine["blocks"][0]
        self.assertFalse(block["available"])
        self.assertIn("no STORY objects", block["reason"])


def _inputs_for(store: Path, data_dir: Path):
    paths = rust_compute.Paths(
        calendar=app_module.CALENDAR_CONFIG, data_dir=data_dir,
        service_root=app_module.REPO_ROOT,
    )
    with app_module.store_conn(store) as con:
        built = reference.build(con, paths=paths)
    return built.court, built.jira, paths


@unittest.skipUnless(EXTENSION, "the msp_insights extension is not installed")
class StoreParityTests(unittest.TestCase):
    """The moved reference vs the extension on the repo's own stores.

    Present only in a full checkout (``data/`` is not tracked): the 131-PR
    ``del.duckdb`` (no Jira layer — story_count must say why) and
    ``del-combined.duckdb`` (131 PRs, 100 stories).
    """

    CASES = tuple(
        name for name in ("del.duckdb", "del-combined.duckdb")
        if (DATA / name).exists()
    )

    @classmethod
    def setUpClass(cls):
        cls.paths = rust_compute.Paths(
            calendar=app_module.CALENDAR_CONFIG, data_dir=DATA,
            service_root=app_module.REPO_ROOT,
        )

    def test_the_three_ported_metrics_match_on_every_store(self):
        if not self.CASES:
            self.skipTest("no data/ stores in this checkout")
        for name in self.CASES:
            path = DATA / name
            tenant = path.stem
            with self.subTest(store=name):
                with app_module.store_conn(path) as con:
                    built = reference.build(con, paths=self.paths)
                court, jira = built.court, built.jira
                for days in (28.0, 1882.0):
                    window = ballcourt.window_from_events(court, days)
                    for metric in sorted(REFERENCE_ONLY):
                        kind = registry.METRICS[metric]["default_window_kind"]
                        with self.subTest(store=name, metric=metric, days=days):
                            want = query_reference.emit(
                                metric, court, jira, window, kind)
                            with rust_compute.query_session(
                                    tenant, path, (metric,),
                                    paths=self.paths):
                                got = facts.emit(
                                    metric, court, jira, window, kind)
                            self.assertEqual(got, want)
                            self.assertEqual(got.available, want.available)
                            self.assertEqual(got.reason, want.reason)
                if name == "del.duckdb":
                    # the no-Jira store: the story sample is unavailable, and
                    # the reason is the one the reference gives
                    window = ballcourt.window_from_events(court, 1882.0)
                    with rust_compute.query_session(
                            tenant, path, ("story_count",), paths=self.paths):
                        got = facts.emit(
                            "story_count", court, jira, window, "created")
                    self.assertFalse(got.available)
                    self.assertIn("no STORY objects", got.reason)


@unittest.skipUnless(EXTENSION, "the msp_insights extension is not installed")
class SampleOnlyQueryTests(_StoreCase):
    """The fast path: a sample-only document never builds the DuckDB bundle."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name).resolve()
        cls.store = _build_store()(cls.dir / "fixture.duckdb")
        cls.tenant = cls.store.stem
        cls.court, cls.jira, cls.paths = cls.inputs()
        cls.patches = [
            mock.patch.object(app_module, "TENANTS_DIR", cls.dir),
            mock.patch.object(app_module, "DEFAULT_TENANT", ""),
            mock.patch.object(app_module, "LOG", False),
            mock.patch.object(facts, "SAMPLE_SOURCE", rust_compute.query_samples),
        ]
        for patch in cls.patches:
            patch.start()

    @classmethod
    def tearDownClass(cls):
        for patch in reversed(cls.patches):
            patch.stop()
        cls.tmp.cleanup()

    def test_the_guard_takes_the_sampled_documents_only(self):
        sample = {
            "shape": "aggregate",
            "metrics": [{"name": "wip", "aggs": ["count"]}],
            "window": {"days": 1882},
        }
        self.assertTrue(app_module._sample_document(sample))
        self.assertTrue(app_module._sample_document({
            **sample, "group_by": [{"dim": "person"}]}))
        # every registry metric is sample-served now, the review-round and
        # story surfaces included
        for metric in ("rounds", "first_review", "story_count"):
            self.assertTrue(app_module._sample_document({
                **sample, "metrics": [{"name": metric, "aggs": ["count"]}]}),
                metric)
        # dimensions that need the court/ticket layer
        self.assertFalse(app_module._sample_document({
            **sample, "group_by": [{"dim": "epic"}]}))
        # clip, reference and the annotation compare read the court
        self.assertFalse(app_module._sample_document({**sample, "clip": True}))
        self.assertFalse(app_module._sample_document({
            **sample, "reference": {"metric": "cycle", "population": "all",
                                    "threshold": 1}}))
        # not a sample shape
        self.assertFalse(app_module._sample_document({
            "shape": "rows", "entity": "pr", "fields": ["pr"]}))

    def test_the_fast_path_matches_the_bundle(self):
        document = {
            "shape": "aggregate",
            "metrics": [{"name": "wip", "aggs": ["count", "mean"]}],
            "window": {"days": 1882},
            "group_by": [{"dim": "person"}],
        }
        app_module._query_result_cache.clear()
        fast = app_module._query_sample_envelope(
            document, self.tenant, self.store, "request")
        with rust_compute.query_session(
                self.tenant, self.store, ("wip",), paths=self.paths):
            full = query_layer.execute(
                document, court=self.court, data=self.jira,
                snapshot=self.court.snapshot, tenant=self.tenant,
            )
        for body in (fast, full):
            for key in ("query_id", "server_ms", "bytes"):
                body.pop(key, None)
        self.assertEqual(fast, full)

    def test_the_ported_metrics_take_the_fast_path_at_both_levels(self):
        for metric in sorted(REFERENCE_ONLY):
            for days in (28, 1882):
                for group in (None, "person"):
                    allowed = set(registry.METRICS[metric]["aggs"])
                    document = {
                        "shape": "aggregate",
                        "metrics": [{"name": metric,
                                     "aggs": [agg for agg in ("count", "p50")
                                              if agg in allowed]}],
                        "window": {"days": days},
                    }
                    if group:
                        document["group_by"] = [{"dim": group}]
                    with self.subTest(metric=metric, days=days, group=group):
                        app_module._query_result_cache.clear()
                        app_module._query_bundle_cache.clear()
                        fast = app_module._query_sample_envelope(
                            document, self.tenant, self.store, "request")
                        # the three have no Python emitter, so the bundle path
                        # is a session too
                        with rust_compute.query_session(
                                self.tenant, self.store, (metric,),
                                paths=self.paths):
                            full = query_layer.execute(
                                document, court=self.court, data=self.jira,
                                snapshot=self.court.snapshot, tenant=self.tenant,
                            )
                        for body in (fast, full):
                            for key in ("query_id", "server_ms", "bytes"):
                                body.pop(key, None)
                        self.assertEqual(fast, full)


if __name__ == "__main__":
    unittest.main()
