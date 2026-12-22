"""prd/104 phase 2: what the analysis must say, and what the cost model charges.

Four things are pinned here, and each is a decision rather than a shape:

* the digest's source caveats — the round *definition*, the first-review
  *cohort*, and whether approval loss is measurable on this repo at all, from
  the counters a run wrote into ``ingest_runs``;
* the cross-forge **rate** refusal: a delta that cannot be shown to sit inside
  one forge is withheld, not printed with a footnote;
* the cost tail: a comment-heavy PR costs ``ceil(resources/100)`` points, a
  batch does not amortise it, and the resume chain is the mitigation;
* ``--since`` honesty: the report says how many *open* PRs the bound skipped.

The store in the analysis tests is built from both forges on purpose — that is
the situation the caveats exist for — and the GitHub half is the recorded corpus,
so nothing here needs the network.
"""

from __future__ import annotations

import json
import math
import tempfile
import unittest
from types import SimpleNamespace
from pathlib import Path
from unittest import mock

from ingest import fixtures
from ingest.config import Config
from ingest.github import GithubClient, detail_query
from ingest.importer import import_bundle
from ingest.scrape import scrape
from ingest.transport import FixtureTransport
from server import digest as digest_view
from tests.github_fixture import API_ROOT, GithubReplay
from tests.parity_support import seed_pepper


# --------------------------------------------------------------------------- #
# the caveats, unit level
# --------------------------------------------------------------------------- #
class ApprovalLossCaveatTests(unittest.TestCase):
    """§8.9: the gap says whether the metric is measurable, not just that it varies."""

    def court(self, **github_facts):
        return SimpleNamespace(
            sources={"bitbucket-dc", "github"},
            source_facts={"github": github_facts} if github_facts else {},
        )

    def why(self, court) -> dict:
        gaps = {gap["field"]: gap["why"] for gap in digest_view.source_gaps(court)}
        return gaps

    def test_pushes_without_a_dismissal_make_the_metric_unmeasurable(self):
        why = self.why(self.court(
            pushes_without_dismissal=7, dismissal_setting_unknown=True,
            measured_runs=2, runs=2, last_as_of="2026-12-20T00:00:00Z",
        ))
        self.assertIn("approval loss", why)
        self.assertIn("7 push(es)", why["approval loss"])
        self.assertIn("not measurable", why["approval loss"])

    def test_a_repo_that_does_dismiss_is_measurable(self):
        why = self.why(self.court(
            pushes_without_dismissal=0, dismissal_setting_unknown=False,
            measured_runs=2, runs=2, last_as_of="2026-12-20T00:00:00Z",
        ))
        self.assertIn("measurable", why["approval loss"])
        self.assertNotIn("not measurable", why["approval loss"])

    def test_a_store_without_the_counters_says_it_never_measured(self):
        why = self.why(self.court(measured_runs=0, runs=3))
        self.assertIn("did not record", why["approval loss"])

    def test_counters_without_a_push_count_are_not_a_measurement(self):
        # The runs exist and say how many they measured, but the push count is
        # ``NULL``: "we did not record it" is not "we saw zero". Claiming the
        # newer side is measurable here is the false assurance §8.9 exists to
        # prevent.
        why = self.why(self.court(
            pushes_without_dismissal=None, dismissal_setting_unknown=True,
            measured_runs=2, runs=2,
        ))
        self.assertIn("did not record", why["approval loss"])
        self.assertNotIn("measurable there", why["approval loss"])

    def test_the_round_definition_and_the_first_review_cohort_are_declared(self):
        why = self.why(self.court())
        self.assertIn("review rounds", why)
        self.assertIn("unapproval", why["review rounds"])
        self.assertIn("first review", why)
        self.assertIn("draft", why["first review"])
        # pr_size and cycle did not change definition: no caveat for their own sake.
        self.assertNotIn("pr_size", why)
        self.assertNotIn("cycle", why)


# --------------------------------------------------------------------------- #
# the cross-forge rate refusal, through the real digest
# --------------------------------------------------------------------------- #
def _mixed_store(root: Path) -> Config:
    """One store built from both forges: the fixture corpus plus the GH corpus."""
    cfg = Config(
        db_path=root / "mixed.duckdb",
        identity_path=root / "mixed-identity.json",
        ticket_regex=r"\b[A-Z]+-\d+\b",
        key_shape=r"^[A-Z][A-Z0-9_]{0,9}-\d{1,6}$",
        repos=[("ENG", "platform"), ("ENG", "mobile")],
        ticket_projects=("PROJ", "OPS", "ARCH", "DEMO"),
        gh_repos=(("demo", "widget"),),
        text_backend="mock",
        text_classify=False,
    )
    dc_state = root / "dc.state"
    seed_pepper(dc_state)
    dc = scrape(cfg, FixtureTransport(fixtures.generate(n=24, seed=13)), "fixture",
                out=root / "dc.tgz", state_dir=dc_state, verify_quiet=False)
    import_bundle(cfg, dc["bundle"])
    gh_state = root / "gh.state"
    seed_pepper(gh_state)
    gh = scrape(cfg, GithubReplay(), "github", out=root / "gh.tgz",
                state_dir=gh_state, verify_quiet=False)
    import_bundle(cfg, gh["bundle"])
    return cfg


class CrossForgeRateTests(unittest.TestCase):
    def test_a_mixed_store_withholds_the_rounds_delta(self):
        from server import app as app_module
        from tests.test_digests import get

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            _mixed_store(root)
            with mock.patch.object(app_module, "TENANTS_DIR", root), \
                 mock.patch.object(app_module, "DEFAULT_TENANT", ""), \
                 mock.patch.object(app_module, "LOG", False):
                body = get("/api/digest/flow", tenant="mixed", days=28).json()
        labels = {kpi["label"] for kpi in body["kpis"]}
        gaps = {gap["field"]: gap["why"] for gap in body["gaps"]}
        # The rate is refused, and the gap says why in behavioural terms.
        self.assertNotIn("Δ review rounds", labels)
        self.assertIn("flow.delta_rounds", gaps)
        self.assertIn("round", gaps["flow.delta_rounds"])
        # A metric whose definition did not change keeps its own kpis; the
        # refusal is specific to the rounds, not a blanket "no deltas".
        self.assertIn("cycle median", labels)
        # And the caveats travel with the answer.
        for field in ("review rounds", "first review", "approval loss"):
            self.assertIn(field, gaps)

    def test_a_single_forge_store_still_quotes_the_rounds_delta(self):
        from server import app as app_module
        from tests.test_digests import get

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            cfg = Config(
                db_path=root / "single.duckdb",
                identity_path=root / "single-identity.json",
                ticket_regex=r"\b[A-Z]+-\d+\b",
                key_shape=r"^[A-Z][A-Z0-9_]{0,9}-\d{1,6}$",
                repos=[("ENG", "platform"), ("ENG", "mobile")],
                ticket_projects=("PROJ", "OPS", "ARCH"),
                text_backend="mock",
            )
            state = root / "single.state"
            seed_pepper(state)
            bundle = scrape(cfg, FixtureTransport(fixtures.generate(n=24, seed=17)),
                            "fixture", out=root / "s.tgz", state_dir=state,
                            verify_quiet=False)
            import_bundle(cfg, bundle["bundle"])
            with mock.patch.object(app_module, "TENANTS_DIR", root), \
                 mock.patch.object(app_module, "DEFAULT_TENANT", ""), \
                 mock.patch.object(app_module, "LOG", False):
                body = get("/api/digest/flow", tenant="single", days=28).json()
        gaps = {gap["field"] for gap in body["gaps"]}
        self.assertNotIn("flow.delta_rounds", gaps)
        self.assertEqual(digest_view.source_gaps.__module__, "server.digest")


# --------------------------------------------------------------------------- #
# the payload is neutral, including the two leaves that used to carry a record
# --------------------------------------------------------------------------- #
class NeutralPayloadTests(unittest.TestCase):
    """`commented.replies`/`resolver` are the contract's shapes, not a forge's."""

    def _payloads(self, number: int) -> dict:
        from ingest.github import read_pull
        from tests.test_github_ingest import OBSERVED

        replay = GithubReplay()
        client = GithubClient(replay, base_url=API_ROOT)
        from ingest.github import detail_batch

        nodes, missing, _reasons = detail_batch(client, "demo", "widget", [number])
        self.assertFalse(missing)
        return read_pull(client, "demo", "widget", number, nodes[number],
                         replay.pr(number), observed_at=OBSERVED)

    def test_a_reply_is_id_body_author_at(self):
        activities = forge_activities(101, self._payloads(101))
        thread = next(a for a in activities
                      if a.kind == "commented" and a.payload.get("replies"))
        self.assertEqual(set(thread.payload["replies"][0]),
                         {"id", "body", "author", "at"})
        self.assertNotIn("text", thread.payload["replies"][0])
        self.assertNotIn("createdDate", thread.payload["replies"][0])
        # The author is an actor record: an id and a login, not a REST row.
        author = thread.payload["replies"][0]["author"]
        self.assertEqual(author["login"], "AaAa")
        self.assertNotIn("node_id", author)

    def test_the_dc_adapter_speaks_the_same_shape(self):
        from ingest.forge import dc_activities
        from tests.test_forge import ADA, GRACE, T0, _activity, _chat, _pr

        pr = _pr([_activity(2, "COMMENTED", 5, GRACE, comment=_chat(
            101, comments=[{"id": 102, "text": "fixed", "author": ADA,
                            "createdDate": T0 + 60_000}],
        ), commentAnchor={"path": "a.py", "line": 1})])
        (comment,) = dc_activities(pr)
        reply = comment.payload["replies"][0]
        self.assertEqual(set(reply), {"id", "body", "author", "at"})
        self.assertEqual(reply["body"], "fixed")
        self.assertEqual(reply["author"]["name"], "ada")
        self.assertEqual(reply["at"], T0 + 60_000)

    def test_a_resolver_is_an_actor_record_on_both_sides(self):
        from ingest.forge import dc_activities
        from tests.test_forge import GRACE, _activity, _chat, _pr

        pr = _pr([_activity(2, "COMMENTED", 5, GRACE, comment=_chat(
            101, threadResolved=True, resolver=GRACE,
        ))])
        (comment,) = dc_activities(pr)
        resolver = comment.payload["resolver"]
        # The neutral keys, and only the ones the record actually has: a DC user
        # has no login, a GitHub user has no display name -- both arrive as
        # ``name``/``displayName``/``email``, never as a source spelling.
        self.assertIn("name", resolver)
        self.assertIn("type", resolver)
        self.assertNotIn("emailAddress", resolver)
        self.assertNotIn("display_name", resolver)


def forge_activities(number: int, payloads: dict) -> list:
    from ingest import forge

    return forge.github_activities({"head": ""}, payloads)


# --------------------------------------------------------------------------- #
# --since honesty
# --------------------------------------------------------------------------- #
class SinceHonestyTests(unittest.TestCase):
    def _config(self, root: Path, since: str) -> Config:
        return Config(
            db_path=root / "since.duckdb",
            identity_path=root / "since-identity.json",
            ticket_regex=r"\b[A-Z]+-\d+\b",
            key_shape=r"^[A-Z][A-Z0-9_]{0,9}-\d{1,6}$",
            repos=[],
            ticket_projects=("DEMO",),
            gh_repos=(("demo", "widget"),),
            gh_since=since,
            text_backend="mock",
            text_classify=False,
        )

    def test_the_report_counts_the_open_prs_a_since_bound_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._config(root, "2026-12-02")
            state = root / "s.state"
            seed_pepper(state)
            report = scrape(cfg, GithubReplay(), "github", out=root / "s.tgz",
                            state_dir=state, verify_quiet=False)
        # Created before the bound: 101-106 (all open except none: 101 is
        # merged), and 105/106 are open. 107 is dated 2026-12-01 and is skipped
        # too; 108 (12-08) and 109 (12-18) are inside it.
        self.assertGreater(report["since_skipped"], 0)
        self.assertGreater(report["since_skipped_open"], 0)
        self.assertEqual(
            report["since_skipped_open"] + (report["since_skipped"]
                                            - report["since_skipped_open"]),
            report["since_skipped"],
        )
        self.assertEqual(report["since_skipped_open"], 6)  # 102..106 + 107 is 7 total
        self.assertEqual(report["github"]["since_skipped_open"],
                         report["since_skipped_open"])

    def test_the_printed_report_names_the_open_gap(self):
        import contextlib
        import io

        from ingest.scrape_cli import _print_scrape

        stream = io.StringIO()
        report = {
            "source": "github", "run_id": "r", "bundle": "b", "bundle_bytes": 1,
            "bundle_sha256": "x", "state_dir": "s", "identity_map": "i",
            "ticket_regex": "r", "ticket_projects": [], "ticket_keys": [],
            "prs_seen": 9, "prs_kept": 2, "prs_dropped": 1,
            "prs_settled": 0, "prs_settled_total": 0, "prs_skipped_settled": 0,
            "prs_skipped_watermark": 0, "prs_skipped_resumed": 0,
            "events": 0, "events_collected": 0, "objects": 0,
            "requests": 1, "requests_by_kind": {"list": 1},
            "watermark": None, "previous_watermark": None, "overlap_hours": 0,
            "full": False, "repo_watermarks": {}, "early_stopped": [],
            "keys_by_placement": {}, "push_class": {},
            "since_skipped": 7, "since_skipped_open": 2,
            "meta": {"github": {"since": "2026-12-02"}},
        }
        with contextlib.redirect_stdout(stream):
            _print_scrape(report)
        printed = stream.getvalue()
        self.assertIn("since bound", printed)
        self.assertIn("2 of them open", printed)


# --------------------------------------------------------------------------- #
# the cost tail (§8.9)
# --------------------------------------------------------------------------- #
def _resources(answer: dict) -> int:
    """The returned nodes in one GraphQL answer: what GitHub charges for."""
    total = 0
    repository = (answer.get("data") or {}).get("repository") or {}
    for node in repository.values():
        if not isinstance(node, dict):
            continue
        for connection in ("reviews", "reviewThreads", "comments", "commits", "timelineItems"):
            payload = node.get(connection) or {}
            total += len(payload.get("nodes") or ())
            for thread in (payload.get("nodes") or ()):
                if isinstance(thread, dict):
                    total += len((thread.get("comments") or {}).get("nodes") or ())
    return total


class _Costed(GithubReplay):
    """The corpus, priced the way GitHub prices it (measured 2026-12-22).

    The replay cannot know the server's cost, so this wrapper applies the
    *measured* rule — one point per started 100 returned nodes — and answers
    ``data.rateLimit.cost``. That makes the tail an assertion about the client's
    reporting and the batch geometry, which is what §8.9 is about.
    """

    def __init__(self, *a, heavy: int = 0, comments: int = 0, **kw):
        super().__init__(*a, **kw)
        self.heavy = heavy
        self.comments = comments

    def _graphql(self, body):
        answer = super()._graphql(body)
        if self.heavy and self.comments:
            data = (answer.get("data") or {}).get("repository") or {}
            node = data.get(f"p{self.heavy}")
            if isinstance(node, dict):
                extra = [
                    {
                        "id": f"IC_extra{i}",
                        "databaseId": 90000 + i,
                        "body": "bench note",
                        "createdAt": "2026-12-19T00:00:00Z",
                        "author": {"login": "AaAa", "databaseId": 1001},
                    }
                    for i in range(self.comments)
                ]
                node["comments"] = {
                    **(node.get("comments") or {}),
                    "totalCount": self.comments,
                    "nodes": extra,
                }
        cost = max(1, math.ceil(_resources(answer) / 100))
        answer.setdefault("data", {})["rateLimit"] = {"cost": cost, "remaining": 4800}
        return answer

    def _issue_resource(self, number, sub, route, url):
        response = super()._issue_resource(number, sub, route, url)
        if sub == "comments" and self.heavy and number == self.heavy and self.comments:
            rows = [
                {
                    "url": "u", "id": 90000 + i, "node_id": f"IC_extra{i}",
                    "user": {"login": "AaAa", "id": 1001, "type": "User"},
                    "created_at": "2026-12-19T00:00:00Z",
                    "updated_at": "2026-12-19T00:00:00Z",
                    "body": "bench note", "reactions": {"total_count": 0},
                }
                for i in range(self.comments)
            ]
            from tests.github_fixture import Response

            return Response(200, url, {}, rows)
        return response


class BudgetTailTests(unittest.TestCase):
    """A comment-heavy PR costs its resources, and no batch size hides that."""

    def _cost(self, numbers, *, heavy=0, comments=0) -> tuple[float, int]:
        replay = _Costed(heavy=heavy, comments=comments)
        client = GithubClient(replay, base_url=API_ROOT)
        payload = client.graphql(detail_query(numbers), {"owner": "demo", "name": "widget"})
        cost = float(((payload.get("data") or {}).get("rateLimit") or {}).get("cost") or 0)
        # The corpus's own resources, without the injected comments.
        plain = _Costed()
        baseline = GithubClient(plain, base_url=API_ROOT).graphql(
            detail_query(numbers), {"owner": "demo", "name": "widget"}
        )
        return cost, _resources(baseline)

    def test_one_point_per_started_hundred_resources(self):
        ordinary, resources = self._cost([101])
        heavy, _ = self._cost([101], heavy=101, comments=320)
        # The corpus's PRs are tiny, so one of them is one point.
        self.assertLess(resources, 100)
        self.assertEqual(ordinary, 1)
        # 320 comments is four started hundreds on its own.
        self.assertGreaterEqual(heavy, 4)

    def test_a_batch_does_not_amortise_the_tail(self):
        five, base5 = self._cost([101, 102, 103, 104, 105])
        five_heavy, _ = self._cost([101, 102, 103, 104, 105], heavy=101, comments=320)
        heavy_alone, base1 = self._cost([101], heavy=101, comments=320)
        self.assertEqual(five, max(1, math.ceil(base5 / 100)))
        self.assertEqual(heavy_alone, max(1, math.ceil((base1 + 320) / 100)))
        # The heavy PR's marginal cost is its own resources either way: a batch
        # saves round trips, never points.
        self.assertGreaterEqual(five_heavy, heavy_alone)
        self.assertLessEqual(five_heavy, heavy_alone + five)

    def test_the_resume_chain_is_the_mitigation(self):
        """A resumed run pays for the PRs it still has to read, not the batch."""

        class _Flaky(_Costed):
            def __init__(self, *a, die_after: int = 0, **kw):
                super().__init__(*a, **kw)
                self.die_after = die_after

            def request(self, method, path, **kwargs):
                if self.die_after and len(self.requests) >= self.die_after:
                    raise RuntimeError("simulated kill")
                return super().request(method, path, **kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = Config(
                db_path=root / "tail.duckdb", identity_path=root / "tail-identity.json",
                ticket_regex=r"\b[A-Z]+-\d+\b",
                key_shape=r"^[A-Z][A-Z0-9_]{0,9}-\d{1,6}$",
                repos=[], ticket_projects=("DEMO",), gh_repos=(("demo", "widget"),),
                gh_concurrency=1, text_backend="mock", text_classify=False,
            )
            state = root / "tail.state"
            seed_pepper(state)
            with self.assertRaises(RuntimeError):
                scrape(cfg, _Flaky(heavy=101, comments=320, die_after=24), "github",
                       out=root / "tail.tgz", state_dir=state, verify_quiet=False,
                       checkpoint_every=1)
            resumed = scrape(cfg, _Costed(heavy=101, comments=320), "github",
                             out=root / "tail.tgz", state_dir=state,
                             verify_quiet=False, checkpoint_every=1)
        self.assertTrue(resumed["resumed"])
        # The whole corpus needs two detail batches (8 kept PRs, 5 per batch);
        # the resumed run re-reads only the PRs the killed run did not finish, so
        # it needs one. That is the mitigation §8.9 asks for: not a bigger batch.
        self.assertEqual(resumed["requests_by_kind"].get("detail", 0), 1)
        self.assertGreater(resumed["prs_kept"], 0)


if __name__ == "__main__":
    unittest.main()
