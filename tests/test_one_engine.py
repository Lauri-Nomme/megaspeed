"""One engine: an extension refusal is a 503, never a Python analysis body.

The service used to run the Python implementation of a ported block when the
extension returned ``None`` — a silent second engine. Now the wrapper raises
:class:`server.rust_compute.EngineUnavailable`, the route maps it to a stated
503, and the only refusal a request can repair is the missing policy-lab
artefact (a calibrated simulation persisted under ``.cache/advice``), which the
route builds once and then re-asks the extension.

Three things are pinned here:

* every affected route answers 503 with the engine's reason and no analysis
  body when its block refuses, and `retryable` is set only for the artefact;
* the artefact flow: an empty cache builds on the first request and the second
  request is served by the extension without rebuilding;
* a failed lab build is a retryable 503, not a Python insights body.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import time
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

from analysis import jira as jira_analysis
from analysis import query_facts
from analysis import rules
from server import app as app_module
from server import digest as digest_module
from server import rust_compute
from tests.query_support import Fixture, T0
from tests.test_rust_routes import Reply, get

EXTENSION = rust_compute.available()

#: Loopback, because ``/api/query`` refuses a cross-origin request (SEC-2).
QUERY_HOST = b"127.0.0.1:8766"


async def _post_document(path: str, document: dict, *, tenant: str = "del",
                         query: str = ""):
    body = json.dumps(document).encode()
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "method": "POST", "scheme": "http", "path": path,
        "raw_path": path.encode(), "query_string": query.encode(),
        "root_path": "",
        "headers": [(b"host", QUERY_HOST),
                    (b"content-type", b"application/json")],
        "client": ("127.0.0.1", 4321), "server": ("127.0.0.1", 8766),
    }
    sent: list[dict] = []

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message):
        sent.append(message)

    await app_module.app(scope, receive, send)
    start = next(m for m in sent if m["type"] == "http.response.start")
    payload = b"".join(m.get("body", b"") for m in sent
                       if m["type"] == "http.response.body")
    return Reply(
        start["status"],
        {k.decode().lower(): v.decode() for k, v in start["headers"]},
        payload,
    )


def post(document: dict, **kwargs) -> Reply:
    return asyncio.run(_post_document("/api/query", document, **kwargs))


def _fixture() -> Fixture:
    """A small store the rules and the lab both answer on."""
    fx = Fixture()
    fx.pr(1, "AaAa", state="merged", closed=T0 + timedelta(hours=300),
          attributes={"lines_added": 10, "lines_removed": 5})
    fx.event(1, "pr_needs_work", "XxXx", 10)
    fx.event(1, "pr_pushed", "AaAa", 20, push_class="content")
    fx.event(1, "pr_approved", "XxXx", 280)
    fx.event(1, "pr_merged", "XxXx", 300)
    fx.pr(2, "AaAa")
    fx.event(2, "pr_pushed", "AaAa", 10, push_class="pure_rebase")
    fx.event(2, "pr_unapproved", "RrRr", 20, cause="push")
    fx.person("XxXx")
    fx.story("DEMO-1", T0)
    return fx


@unittest.skipUnless(EXTENSION, "the msp_insights extension is not installed")
class RefusalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name).resolve()
        cls.store = _fixture().write(cls.dir / "del.duckdb")
        cls.patches = [
            mock.patch.object(app_module, "TENANTS_DIR", cls.dir),
            mock.patch.object(app_module, "DEFAULT_TENANT", ""),
            mock.patch.object(app_module, "LOG", False),
        ]
        for patch in cls.patches:
            patch.start()

    @classmethod
    def tearDownClass(cls):
        for patch in reversed(cls.patches):
            patch.stop()
        cls.tmp.cleanup()

    def setUp(self):
        app_module._aging_cache.clear()
        app_module._aging_threshold_cache.clear()
        app_module._verdict_cache.clear()
        app_module._advice_cache.clear()
        with rust_compute._lock:
            rust_compute._handles.clear()
        with rust_compute._inputs_lock:
            rust_compute._store_inputs.clear()
        for path in (self.dir / ".cache" / "advice").glob("*.json"):
            path.unlink()

    #: wrapper -> a route that reaches it
    CASES = (
        ("insights", "/api/insights", {}),
        ("insights", "/api/verdict", {}),
        ("insights", "/api/digest/overview", {}),
        ("metrics", "/api/digest/flow", {}),
        ("metrics", "/api/digest/reviews", {}),
        ("metrics", "/api/digest/worklog", {}),
        ("metrics", "/api/digest/hygiene", {}),
        ("metrics", "/api/aging", {}),
        ("queues", "/api/queues", {}),
        ("queues", "/api/digest/people", {}),
        ("blocking_graph", "/api/blocking", {}),
        ("aging", "/api/aging", {}),
        ("delivery", "/api/delivery", {}),
        ("delivery", "/api/digest/person/AaAa", {}),
        ("sprints", "/api/sprints", {}),
        ("sprint_portfolio", "/api/sprints", {}),
        ("sprint_portfolio", "/api/digest/sprints", {}),
        ("stability", "/api/trend", {"metric": "cycle_p85"}),
        ("stability", "/api/forecast", {}),
    )

    def test_a_refusal_is_a_503_and_never_a_python_body(self):
        for wrapper, route, query in self.CASES:
            with self.subTest(wrapper=wrapper, route=route):
                self.setUp()
                refusal = rust_compute.EngineUnavailable(
                    "simulated refusal from the extension")
                with mock.patch.object(rust_compute, wrapper, side_effect=refusal):
                    reply = get(route, days=28, tenant="del", **query)
                self.assertEqual(reply.status, 503, reply.body)
                body = reply.json()
                self.assertFalse(body["ok"])
                self.assertEqual(body["reason"], "EngineUnavailable")
                self.assertIn("simulated refusal", body["detail"])
                self.assertFalse(body.get("retryable"), body)
                # no Python payload slipped through
                for key in ("metrics", "suggestions", "rows", "kpis"):
                    self.assertNotIn(key, body)

    def test_the_artefact_refusal_is_retryable(self):
        refusal = rust_compute.EngineUnavailable(
            "no policy-lab artefact at /tmp/x.json; ...",
            retryable=True, artifact=True,
        )
        with mock.patch.object(rust_compute, "insights", side_effect=refusal), \
                mock.patch.object(app_module, "_ensure_policy_lab") as ensure:
            reply = get("/api/insights", days=28, tenant="del")
        self.assertEqual(reply.status, 503, reply.body)
        body = reply.json()
        self.assertEqual(body["reason"], "EngineUnavailable")
        self.assertIs(body["retryable"], True)
        self.assertIn("policy-lab", body["detail"])
        # the route tried the one repair a request can make, then refused
        ensure.assert_called_once()

    def test_a_failed_lab_build_is_a_retryable_503(self):
        with mock.patch.object(
            app_module, "_advice_report",
            return_value=(
                {"available": False, "note": "the model could not calibrate"},
                False,
            ),
        ):
            reply = get("/api/insights", days=28, tenant="del")
        self.assertEqual(reply.status, 503, reply.body)
        body = reply.json()
        self.assertIs(body["retryable"], True)
        self.assertIn("policy lab could not build", body["detail"])
        self.assertIn("could not calibrate", body["detail"])

    def test_a_failed_build_is_not_memoised_forever(self):
        """One exception used to answer every later request forever."""
        with mock.patch.object(
            app_module, "_compute_advice",
            return_value=({"available": False, "note": "transient"}, False),
        ):
            first = get("/api/insights", days=28, tenant="del")
        self.assertEqual(first.status, 503, first.body)
        self.assertIs(first.json()["retryable"], True)
        # The cooldown expires: the next attempt runs the lab again and the
        # route answers the Rust body, not a permanent 503.
        app_module._advice_failures.clear()
        second = get("/api/insights", days=28, tenant="del")
        self.assertEqual(second.status, 200, second.body)
        self.assertIn("suggestions", second.json())

    def test_the_refusal_detail_names_no_store_path(self):
        """`EngineUnavailable.detail` is rendered; the driver message is not."""
        exc = RuntimeError(
            "Cannot open file '/vokk/home/someone/tenant.duckdb': pid 4242 "
            "user someone")
        refusal = rust_compute._refusal("the aging payload", exc)
        self.assertEqual(refusal.reason, "the aging payload refused in the analysis engine")
        for leak in ("/vokk", "tenant.duckdb", "4242", "someone"):
            self.assertNotIn(leak, refusal.reason)

    def test_a_lock_shaped_refusal_is_the_retryable_store_lock(self):
        exc = RuntimeError(
            "Could not set lock on file: Conflicting lock is held")
        with self.assertRaises(rust_compute.StoreLocked):
            rust_compute._refusal("the aging payload", exc)

    def test_a_store_lock_is_a_retryable_503(self):
        with mock.patch.object(
            rust_compute, "aging",
            side_effect=rust_compute.StoreLocked("lock during ingest"),
        ):
            reply = get("/api/aging", days=28, tenant="del")
        self.assertEqual(reply.status, 503, reply.body)
        self.assertIs(reply.json()["retryable"], True)


@unittest.skipUnless(EXTENSION, "the msp_insights extension is not installed")
class ArtefactFlowTests(unittest.TestCase):
    """The lab is built once, then the insights route is all Rust."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name).resolve()
        cls.store = _fixture().write(cls.dir / "del.duckdb")
        cls.patches = [
            mock.patch.object(app_module, "TENANTS_DIR", cls.dir),
            mock.patch.object(app_module, "DEFAULT_TENANT", ""),
            mock.patch.object(app_module, "LOG", False),
        ]
        for patch in cls.patches:
            patch.start()

    @classmethod
    def tearDownClass(cls):
        for patch in reversed(cls.patches):
            patch.stop()
        cls.tmp.cleanup()

    def setUp(self):
        app_module._advice_cache.clear()
        app_module._verdict_cache.clear()
        with rust_compute._lock:
            rust_compute._handles.clear()
        for path in (self.dir / ".cache" / "advice").glob("*.json"):
            path.unlink()

    def test_the_first_request_builds_it_and_the_second_does_not(self):
        started = time.monotonic()
        first = get("/api/insights", days=28, tenant="del")
        built = time.monotonic() - started
        self.assertEqual(first.status, 200, first.body)
        # the body is the extension's, carrying the lab's cross-check
        body = first.json()
        self.assertIn("suggestions", body)
        self.assertIn("policy_lab", body)
        files = list((self.dir / ".cache" / "advice").glob("*.json"))
        self.assertEqual(len(files), 1, files)
        # the second request never rebuilds: the extension reads the artefact
        with mock.patch.object(
            app_module, "_advice_payload",
            side_effect=AssertionError("the artefact was rebuilt"),
        ):
            second = get("/api/insights", days=28, tenant="del")
        self.assertEqual(second.status, 200, second.body)
        self.assertEqual(second.json()["suggestions"], body["suggestions"])
        # the build is the one deliberate cold cost; the second request is not
        started = time.monotonic()
        get("/api/insights", days=28, tenant="del")
        warm = time.monotonic() - started
        self.assertLess(warm, max(built, 0.001), (warm, built))

    def test_a_removed_artefact_is_rebuilt_not_bricked(self):
        """A warm cache with the file deleted used to answer 503 forever."""
        self.assertEqual(get("/api/insights", days=28, tenant="del").status, 200)
        files = list((self.dir / ".cache" / "advice").glob("*.json"))
        self.assertEqual(len(files), 1, files)
        files[0].unlink()
        again = get("/api/insights", days=28, tenant="del")
        self.assertEqual(again.status, 200, again.body)
        self.assertEqual(
            len(list((self.dir / ".cache" / "advice").glob("*.json"))), 1)

    def test_the_verdict_and_the_overview_reuse_the_same_artefact(self):
        self.assertEqual(get("/api/insights", days=28, tenant="del").status, 200)
        files = list((self.dir / ".cache" / "advice").glob("*.json"))
        # the verdict and the overview read the same file; neither runs the
        # simulation again
        with mock.patch.object(
            app_module, "_compute_advice",
            side_effect=AssertionError("the policy lab ran again"),
        ):
            verdict = get("/api/verdict", days=28, tenant="del")
            overview = get("/api/digest/overview", days=28, tenant="del")
        self.assertEqual(verdict.status, 200, verdict.body)
        self.assertEqual(overview.status, 200, overview.body)
        self.assertEqual(
            len(list((self.dir / ".cache" / "advice").glob("*.json"))),
            len(files),
        )


class EngineSourceDeclarationTests(unittest.TestCase):
    """Every query metric is the extension's; no Python-only declaration left.

    The last three (the review-round and story-sample surfaces) moved to
    `query_samples` with the `pyo3-querytwin` port. There is no
    `PYTHON_ONLY` tuple and no `EMITTERS` entry for them: a refusal is a 503
    for every metric with no exception.
    """

    def test_the_engine_owns_every_registry_metric(self):
        from analysis import query_registry as registry

        self.assertEqual(set(query_facts.RUST_SAMPLES), set(registry.METRICS))
        self.assertFalse(hasattr(query_facts, "PYTHON_ONLY"))
        self.assertEqual(set(query_facts.EMITTERS),
                         set(registry.METRICS)
                         - {"first_review", "rounds", "story_count"})


@unittest.skipUnless(EXTENSION, "the msp_insights extension is not installed")
class QueryRefusalTests(unittest.TestCase):
    """`/api/query`: a sample refusal is a 503, never a Python emitter.

    The route used to answer **200** from `analysis/query_facts.EMITTERS` when
    the extension's sample hook refused (port review 2, §1 row 4(a)). One
    engine means the document's samples come from the extension or the request
    fails.
    """

    DOCUMENT = {
        "shape": "aggregate",
        "metrics": [{"name": "cycle", "aggs": ["count", "p50"]}],
        "window": {"days": 28},
    }

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name).resolve()
        cls.store = _fixture().write(cls.dir / "del.duckdb")
        cls.patches = [
            mock.patch.object(app_module, "TENANTS_DIR", cls.dir),
            mock.patch.object(app_module, "DEFAULT_TENANT", ""),
            mock.patch.object(app_module, "LOG", False),
        ]
        for patch in cls.patches:
            patch.start()

    @classmethod
    def tearDownClass(cls):
        for patch in reversed(cls.patches):
            patch.stop()
        cls.tmp.cleanup()

    def setUp(self):
        app_module._query_result_cache.clear()
        app_module._query_bundle_cache.clear()
        with rust_compute._lock:
            rust_compute._handles.clear()
        with rust_compute._inputs_lock:
            rust_compute._store_inputs.clear()

    def refuse(self, reply: Reply):
        self.assertEqual(reply.status, 503, reply.body)
        body = reply.json()
        self.assertFalse(body["ok"])
        self.assertEqual(body["reason"], "EngineUnavailable")
        self.assertFalse(body.get("retryable"), body)
        # no Python-computed answer slipped through
        for key in ("blocks", "metrics", "rows", "kpis", "caveats"):
            self.assertNotIn(key, body)
        return body

    def python_emitter(self, *args, **kwargs):
        raise AssertionError("a Python emitter answered a refused query")

    def test_the_sample_source_refusing_is_a_503(self):
        """The review's probe: patch `SAMPLE_SOURCE` itself."""
        refusal = rust_compute.EngineUnavailable(
            "simulated refusal from the extension")
        with mock.patch.object(
                query_facts, "SAMPLE_SOURCE", side_effect=refusal), \
                mock.patch.dict(
                    query_facts.EMITTERS,
                    {"cycle": self.python_emitter}):
            reply = post(self.DOCUMENT)
        body = self.refuse(reply)
        self.assertIn("simulated refusal", body["detail"])

    def test_the_engine_sample_hook_refuses_inside_a_session(self):
        """The installed hook raises; it never answers `None` inside a session.

        `None` from the hook means "not a request the engine owns" (no
        session), so a refusal *must* be an exception or the emitter below runs.
        """
        class RefusingHandle:
            def query_samples(self, wanted, key, left, right):
                raise RuntimeError("simulated refusal from the extension")

        with mock.patch.object(
                rust_compute, "_handle", return_value=RefusingHandle()), \
                rust_compute.query_session(
                    "del", self.store, ("cycle",),
                    paths=app_module.engine_paths()):
            with self.assertRaises(rust_compute.EngineUnavailable) as caught:
                rust_compute.query_samples(("cycle",), (T0, T0 + timedelta(days=28)))
        self.assertIn("query sample batch", caught.exception.reason)

    def test_a_none_batch_inside_a_session_is_a_503(self):
        """A hook that answers `None` inside a session is a refusal.

        This is the shape the review measured: the source supplied no samples
        and the route computed them in Python. `None` is only a fallback
        *outside* a session.
        """
        with mock.patch.object(
                query_facts, "SAMPLE_SOURCE", return_value=None), \
                mock.patch.dict(
                    query_facts.EMITTERS,
                    {"cycle": self.python_emitter}):
            reply = post(self.DOCUMENT)
        body = self.refuse(reply)
        self.assertIn("no sample batch", body["detail"])

    def test_a_batch_without_the_metric_is_a_503_naming_it(self):
        """The engine answered, but not this metric: no emitter, and say which."""
        with mock.patch.object(
                query_facts, "SAMPLE_SOURCE", return_value={}), \
                mock.patch.dict(
                    query_facts.EMITTERS,
                    {"cycle": self.python_emitter}):
            reply = post(self.DOCUMENT)
        body = self.refuse(reply)
        self.assertIn("cycle", body["detail"])

    def test_the_three_ported_metrics_refuse_like_every_other_metric(self):
        """`rounds`, `first_review` and `story_count` used to answer 200 from Python.

        The engine is their only source now, so a refusal is the same 503 the
        other seven send — there is no exception and no Python emitter to run.
        """
        refusal = rust_compute.EngineUnavailable(
            "simulated refusal from the extension")
        for metric in ("rounds", "first_review", "story_count"):
            document = {
                "shape": "aggregate",
                "metrics": [{"name": metric, "aggs": ["count"]}],
                "window": {"days": 28},
            }
            with self.subTest(metric=metric), \
                    mock.patch.object(query_facts, "SAMPLE_SOURCE",
                                      side_effect=refusal):
                body = self.refuse(post(document))
            self.assertIn("simulated refusal", body["detail"])


@unittest.skipUnless(EXTENSION, "the msp_insights extension is not installed")
class HygieneDoneKeysTests(unittest.TestCase):
    """`/api/digest/hygiene`: the done keys are the extension's, or a 503.

    A refused `done_keys` used to be recomputed by `analysis.jira.done_keys`
    and answered 200 with an identical body (port review 2, §1 row 4(b)).
    """

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name).resolve()
        cls.store = _fixture().write(cls.dir / "del.duckdb")
        cls.patches = [
            mock.patch.object(app_module, "TENANTS_DIR", cls.dir),
            mock.patch.object(app_module, "DEFAULT_TENANT", ""),
            mock.patch.object(app_module, "LOG", False),
        ]
        for patch in cls.patches:
            patch.start()

    @classmethod
    def tearDownClass(cls):
        for patch in reversed(cls.patches):
            patch.stop()
        cls.tmp.cleanup()

    def setUp(self):
        app_module._aging_cache.clear()
        with rust_compute._lock:
            rust_compute._handles.clear()

    def refuse(self, reply: Reply) -> dict:
        self.assertEqual(reply.status, 503, reply.body)
        body = reply.json()
        self.assertFalse(body["ok"])
        self.assertEqual(body["reason"], "EngineUnavailable")
        for key in ("kpis", "rows", "metrics", "answer"):
            self.assertNotIn(key, body)
        return body

    def test_a_done_keys_refusal_is_a_503(self):
        refusal = rust_compute.EngineUnavailable(
            "simulated refusal from the extension")
        with mock.patch.object(rust_compute, "done_keys", side_effect=refusal):
            reply = get("/api/digest/hygiene", days=28, tenant="del")
        body = self.refuse(reply)
        self.assertIn("simulated refusal", body["detail"])

    def test_a_none_from_the_wrapper_is_still_a_503(self):
        """Belt and braces: no digest if the keys are missing for any reason."""
        with mock.patch.object(rust_compute, "done_keys", return_value=None):
            reply = get("/api/digest/hygiene", days=28, tenant="del")
        self.refuse(reply)

    def test_the_digest_never_computes_the_done_keys_in_python(self):
        with mock.patch.object(
            digest_module.jira_analysis, "done_keys",
            side_effect=AssertionError("the Python done_keys ran"),
        ):
            reply = get("/api/digest/hygiene", days=28, tenant="del")
        self.assertEqual(reply.status, 200, reply.body)
        self.assertIn("kpis", reply.json())


if __name__ == "__main__":  # pragma: no cover - manual run
    unittest.main()
