"""prd/96 S9 — pinned correlation pairs, page histograms and reference shares.

Pinned here:

* ``corr``/``slope`` run only for the registry-pinned pairs (``rounds_cycle``
  on ``rounds``, ``size_wait`` on ``first_review``), the page's exclusions are
  counted and applied, and the size pair reports its partial-capture coverage;
* ``histogram`` returns ``rules.pr_size_distribution``'s own edges and counts —
  never a model-provided edge;
* ``reference`` draws a threshold from ``all``/``previous``/``window`` with its
  own ``n``, names both populations, and ``share_over`` counts the **filtered**
  samples at or above it; ``window`` is caveated as circular;
* unknown pairs/aggregates/percentiles are refused with the valid set;
* determinism and the 3,584 B wire cap.
"""

from __future__ import annotations


import json
import unittest
from datetime import datetime, timedelta

from analysis import ballcourt, rules
from server import query_layer
from ingest.store import connect
from tests.query_support import AS_OF, REPO, T0, Fixture
from tests.test_query_api import ApiCase
from tests.support import court_fixture

#: The reference window (previous 28 days) ends here; the current window starts
#: here, so the hand-computed p85 thresholds have an exact boundary.
BOUNDARY = AS_OF - timedelta(days=28)


def stats_fixture() -> Fixture:
    """Old + recent merged PRs with rounds, waits and partial diff sizes.

    * PRs 1–8 open 2026-01-05 … and merge 48 h later (the **previous** 28-day
      window); their first-review waits are ``3·i`` h and their diff sizes
      ``50·i`` lines (PRs 7 and 8 never captured a size);
    * PR 1 carries a pure rebase and a push-induced unapproval (both excluded);
      PR 2 a pre-first-review push (excluded); PR 3 a manual unapproval (a real
      round, not excluded);
    * PRs 11–18 open in February (the query window), waits
      ``[4, 9, 14, 22, 35, 8, 16, 27]`` h, and 14–18 live in ``DEMO/other``;
      PRs 17 and 18 never captured a size;
    * PR 9 is declined but reviewed: its wait is observed, so the size pair
      keeps it while the rounds pair excludes it;
    * PR 30 is open and reviewed — outside the completed cohort.
    """
    fx = Fixture()
    for i in range(1, 9):
        opened = T0 + timedelta(days=i)
        fx.pr(
            i, "AaAa", opened, state="merged",
            closed=opened + timedelta(hours=48 + 6 * i),
            tickets=(f"DEMO-{i}",),
            **({} if i > 6 else {"diff_size": 50 * i}),
        )
        fx.review_comment(i, "RrRr", 3 * i)
        for _ in range(i % 3):
            fx.event(i, "pr_pushed", "AaAa", 3 * i + 2, push_class="content")
    # the three exclusions the page names (and the one real extra round)
    fx.event(1, "pr_pushed", "AaAa", 30, push_class="pure_rebase")
    fx.event(1, "pr_unapproved", "RrRr", 31, cause="push")
    fx.event(2, "pr_pushed", "AaAa", 1, push_class="content")
    fx.event(3, "pr_unapproved", "RrRr", 20, cause="manual")

    # a declined PR is closed but not delivered work: the page's pair excludes
    # it, so the correlation must too (the rounds metric still reports it)
    declined = T0 + timedelta(days=10)
    fx.pr(9, "DdDd", declined, state="declined",
          closed=declined + timedelta(hours=72), tickets=("DEMO-9",),
          diff_size=99)
    fx.review_comment(9, "RrRr", 12)
    fx.event(9, "pr_pushed", "AaAa", 20, push_class="content")

    waits = [4, 9, 14, 22, 35, 8, 16, 27]
    for offset, wait in enumerate(waits):
        number = 11 + offset
        opened = datetime(2026, 2, 5, 9, 0) + timedelta(days=offset)
        repo = "DEMO/other" if number >= 14 else REPO
        extra = {} if number >= 17 else {"diff_size": 40 + 10 * offset}
        fx.pr(number, "BbBb", opened, state="merged",
              closed=opened + timedelta(hours=48 + 5 * offset),
              tickets=(f"DEMO-{number}",), repo=repo, **extra)
        fx.review_comment(number, "RrRr", wait)
        fx.event(number, "pr_pushed", "AaAa", wait + 2, push_class="content")

    fx.pr(30, "CcCc", datetime(2026, 2, 20, 9, 0), tickets=("DEMO-30",),
          diff_size=30)
    fx.review_comment(30, "RrRr", 4)
    return fx


def _nearest_rank(values, q: float, digits: int = 2):
    ordered = sorted(float(value) for value in values if value is not None)
    if not ordered:
        return None
    index = max(0, min(len(ordered) - 1, __import__("math").ceil(q * len(ordered)) - 1))
    return round(ordered[index], digits)


class StatsCase(ApiCase):
    def build(self) -> dict[str, Fixture]:
        fixtures = {"demo": stats_fixture()}
        return fixtures

    def load(self):
        path = self.root / "demo.duckdb"
        con = connect(path, read_only=True)
        try:
            court = court_fixture.load(con)
            sizes = rules.load_pr_sizes(con)
        finally:
            con.close()
        return court, sizes

    def corr(self, name, pair=None, **extra):
        agg = "corr" if pair is None else f"corr:{pair}"
        document = {"shape": "aggregate",
                    "metrics": [{"name": name, "aggs": [agg]}],
                    "window": {"days": 3650}}
        document.update(extra)
        return self.post(document)


class CorrelationTests(StatsCase):
    def test_rounds_cycle_equals_the_page_and_applies_its_exclusions(self):
        court, _sizes = self.load()
        page = rules.rework_loops(court, (AS_OF - timedelta(days=3650), AS_OF))
        reply = self.corr("rounds")
        self.assertEqual(reply.status, 200, reply.text)
        block = reply.json()["blocks"][0]
        row = block["rows"][0]
        self.assertEqual(block["pair"], "rounds_cycle")
        self.assertEqual(block["units"], {"x": "rounds", "y": "h"})
        self.assertEqual(block["slope_key"], "slope_h_per_round")
        self.assertIn("Pearson r", block["definition"])
        self.assertEqual(row["n"], page["rounds_cycle_n"])
        self.assertEqual(row["r"], page["rounds_cycle_correlation"])
        self.assertEqual(
            row["slope_h_per_round"], page["rounds_cycle_slope_hours"],
        )
        # the page's three excluded-event counts ride with the pair
        self.assertEqual(
            block["excluded"],
            {
                "pre_first_review": page["excluded_pre_first_review"],
                "pure_rebase": page["excluded_pure_rebase"],
                "push_unapproval": page["excluded_push_unapprovals"],
            },
        )
        # all three exclusions really happened, and the pure rebase is not a
        # round: PR 1 has 0 body rounds, PR 2 has 1, PR 3 has 2 (1 push + 1
        # manual unapproval)
        self.assertEqual(block["excluded"]["pure_rebase"], 1)
        self.assertEqual(block["excluded"]["push_unapproval"], 1)
        self.assertEqual(block["excluded"]["pre_first_review"], 1)
        self.assertEqual(row["r"], page["rounds_cycle_correlation"])
        self.assertIsNotNone(row["r"])

    def test_slope_is_the_named_variant_of_the_same_pair(self):
        correlation = self.corr("rounds").json()["blocks"][0]
        slope = self.post({
            "shape": "aggregate",
            "metrics": [{"name": "rounds", "aggs": ["slope:rounds_cycle"]}],
            "window": {"days": 3650},
        }).json()["blocks"][0]
        self.assertEqual(slope["rows"][0], correlation["rows"][0])

    def test_size_wait_equals_the_page_and_reports_coverage(self):
        court, sizes = self.load()
        reply = self.corr("first_review")
        self.assertEqual(reply.status, 200, reply.text)
        block = reply.json()["blocks"][0]
        row = block["rows"][0]
        self.assertEqual(block["pair"], "size_wait")
        self.assertTrue(block["coverage_reported"])
        window = (AS_OF - timedelta(days=3650), AS_OF)
        xs: list[float] = []
        ys: list[float] = []
        eligible = 0
        for state in court.prs:
            pr = state.pr
            if pr.get("closed_ts") is None:
                continue
            if not (window[0] <= pr["created_ts"] <= window[1]):
                continue
            first = ballcourt.first_review(state)
            if first is None:
                continue
            eligible += 1
            wait = round(court.business_hours(
                first["actor"], pr["created_ts"], first["_ts"],
            ), 2)
            lines = (sizes.get(pr["object_id"]) or {}).get("diff_size")
            if lines is None:
                continue
            xs.append(float(lines))
            ys.append(wait)
        self.assertEqual(row["n"], len(xs))
        self.assertEqual(row["r"], rules._pearson(xs, ys))
        self.assertAlmostEqual(row["coverage"], round(len(xs) / eligible, 3))
        self.assertLess(row["coverage"], 1.0)
        self.assertTrue(any("coverage" in caveat
                            for caveat in reply.json()["caveats"]))
        # the block names the partial capture in its definition
        self.assertTrue(any("diff size" in item for item in block["exclusions"]))

    def test_correlation_groups_and_filters_are_slices_of_the_pair(self):
        grouped = self.corr("first_review", group_by=[{"dim": "repo"}])
        self.assertEqual(grouped.status, 200, grouped.text)
        block = grouped.json()["blocks"][0]
        self.assertFalse(block["page_equal"])
        repos = {row["repo"]: row for row in block["rows"]}
        self.assertEqual(set(repos), {"DEMO/widget", "DEMO/other"})
        self.assertEqual(
            sum(row["n"] for row in repos.values()),
            self.corr("first_review").json()["blocks"][0]["rows"][0]["n"],
        )
        filtered = self.corr(
            "first_review", filters={"repo": {"eq": "DEMO/other"}},
        ).json()["blocks"][0]
        self.assertEqual(filtered["rows"][0]["n"], repos["DEMO/other"]["n"])

    def test_an_open_pr_has_no_cycle_to_correlate(self):
        court, _sizes = self.load()
        block = self.corr("rounds").json()["blocks"][0]
        open_ids = {
            state.pr["object_id"] for state in court.prs
            if state.pr.get("closed_ts") is None
        }
        self.assertTrue(open_ids)  # PR 30 exists
        page = rules.rework_loops(court, (AS_OF - timedelta(days=3650), AS_OF))
        self.assertEqual(block["rows"][0]["n"], page["rounds_cycle_n"])


class HistogramTests(StatsCase):
    def test_pr_size_histogram_is_the_page_distribution(self):
        court, sizes = self.load()
        window = (AS_OF - timedelta(days=3650), AS_OF)
        distribution = rules.pr_size_distribution(court, window, sizes)
        page = distribution["lines"]
        reply = self.post({
            "shape": "aggregate",
            "metrics": [{"name": "first_review", "aggs": ["histogram"]}],
            "window": {"days": 3650},
        })
        self.assertEqual(reply.status, 200, reply.text)
        block = reply.json()["blocks"][0]
        self.assertEqual(block["histogram"], "pr_size_lines")
        self.assertEqual(block["edges"], page["edges"])
        self.assertEqual(block["counts"], page["counts"])
        self.assertEqual(block["n"], page["n"])
        self.assertEqual(block["max"], page["max"])
        self.assertEqual(block["cohort"], "all")
        self.assertEqual(block["under"], 0)
        self.assertEqual(block["over"], 0)
        self.assertEqual(sum(block["counts"]), block["n"])
        # the sized subset is named against the page's whole PR cohort
        self.assertEqual(block["eligible"], distribution["n"])
        self.assertEqual(
            block["coverage"], round(block["n"] / distribution["n"], 3),
        )

    def test_commits_histogram_and_the_named_bin_set(self):
        court, sizes = self.load()
        window = (AS_OF - timedelta(days=3650), AS_OF)
        page = rules.pr_size_distribution(court, window, sizes)["commits"]
        reply = self.post({
            "shape": "aggregate",
            "metrics": [{"name": "first_review",
                         "aggs": ["histogram:pr_size_commits"]}],
            "window": {"days": 3650},
        })
        block = reply.json()["blocks"][0]
        self.assertEqual(block["edges"], page["edges"])
        self.assertEqual(block["counts"], page["counts"])
        self.assertEqual(block["unit"], "commits")

    def test_histogram_takes_no_model_edges_or_selections(self):
        unknown = self.post({
            "shape": "aggregate",
            "metrics": [{"name": "first_review",
                         "aggs": ["histogram:custom"]}],
            "window": {"days": 28},
        })
        self.assertEqual(unknown.status, 400)
        self.assertEqual(unknown.json()["code"], "unknown_aggregate")
        self.assertEqual(
            unknown.json()["valid"],
            ["histogram:pr_size_lines", "histogram:pr_size_commits"],
        )
        for extra in (
            {"group_by": [{"dim": "repo"}]},
            {"filters": {"repo": {"eq": REPO}}},
            {"order_by": ["n"]},
        ):
            reply = self.post({
                "shape": "aggregate",
                "metrics": [{"name": "first_review", "aggs": ["histogram"]}],
                "window": {"days": 28},
                **extra,
            })
            self.assertEqual(reply.status, 400, extra)
            self.assertEqual(reply.json()["code"], "invalid_document")
        cohort = self.post({
            "shape": "aggregate",
            "metrics": [{"name": "first_review", "aggs": ["histogram"],
                         "cohort": "completed"}],
            "window": {"days": 28},
        })
        self.assertEqual(cohort.status, 400)
        self.assertEqual(cohort.json()["path"], "metrics[0].cohort")


class ReferenceTests(StatsCase):
    def document(self, population="previous", **extra):
        document = {
            "shape": "aggregate",
            "metrics": [{"name": "first_review",
                         "aggs": ["count", "p85", "share_over"]}],
            "window": {"days": 28},
            "reference": {"metric": "first_review", "quantile": 0.85,
                          "population": population},
        }
        document.update(extra)
        return document

    def expected_threshold(self, start, end, cohort="completed"):
        court, _sizes = self.load()
        values = []
        for state in court.prs:
            pr = state.pr
            if not (start <= pr["created_ts"] <= end):
                continue
            first = ballcourt.first_review(state)
            if first is None:
                continue
            values.append(court.business_hours(
                first["actor"], pr["created_ts"], first["_ts"],
            ))
        return _nearest_rank(values, 0.85), len(values)

    def test_previous_is_the_default_and_names_both_populations(self):
        reply = self.post(self.document())
        self.assertEqual(reply.status, 200, reply.text)
        body = reply.json()
        reference = body["reference"]
        self.assertEqual(reference["population"], "previous")
        value, n = self.expected_threshold(
            BOUNDARY - timedelta(days=28), BOUNDARY,
        )
        self.assertEqual(reference["value"], value)
        self.assertEqual(reference["n"], n)
        block = body["blocks"][0]
        self.assertEqual(block["reference_value"], value)
        self.assertEqual(block["reference_n"], n)
        self.assertTrue(
            block["threshold_population"].startswith(
                "first_review completed previous"
            )
        )
        self.assertIn("filtered", body["reference"]["counted_population"])
        self.assertEqual(block["counted_population"],
                         "first_review completed in 28 days")
        row = block["rows"][0]
        # the current window's completed PRs: the eight merged ones plus the
        # open PR 30 whose first review is already a completed sample (B2)
        self.assertEqual(row["n"], 9)
        values = [4, 9, 14, 22, 35, 8, 16, 27, 4]
        self.assertEqual(row["over"], sum(1 for wait in values if wait >= value))
        self.assertAlmostEqual(row["share"], round(row["over"] / 9, 3))

    def test_a_reference_metric_outside_the_documents_metric_list(self):
        """The threshold's own metric travels to the sample session too.

        A reference draws its threshold from a metric the document need not
        list (here a ported one, `review_wait`, beside `cycle`). The session
        carries both, so the engine is never asked for a metric it was not
        given — which would refuse the whole document.
        """
        document = {
            "shape": "aggregate",
            "metrics": [{"name": "cycle", "aggs": ["count", "p50"]}],
            "window": {"days": 28},
            "reference": {"metric": "review_wait", "quantile": 0.85,
                          "population": "previous"},
        }
        reply = self.post(document)
        self.assertEqual(reply.status, 200, reply.text)
        body = reply.json()
        self.assertEqual(body["reference"]["metric"], "review_wait")
        self.assertIsNotNone(body["reference"]["value"])
        self.assertGreater(body["reference"]["n"], 0)

    def test_all_uses_the_whole_store_history(self):
        reply = self.post(self.document("all"))
        body = reply.json()
        court, _sizes = self.load()
        first = min(state.pr["created_ts"] for state in court.prs)
        value, n = self.expected_threshold(first, AS_OF)
        self.assertEqual(body["reference"]["value"], value)
        self.assertEqual(body["reference"]["n"], n)
        self.assertEqual(body["reference"]["population"], "all")

    def test_window_is_allowed_but_circular(self):
        reply = self.post(self.document("window"))
        self.assertEqual(reply.status, 200, reply.text)
        body = reply.json()
        self.assertTrue(body["reference"]["circular"])
        self.assertTrue(body["blocks"][0]["threshold_circular"])
        self.assertTrue(any("circular" in caveat
                            for caveat in body["caveats"]))
        # with no filter the threshold cohort and counted cohort are the same,
        # so the share is the arithmetic tail of p85 (2 of 9), not a finding
        self.assertEqual(body["blocks"][0]["rows"][0]["over"], 2)

    def test_share_counts_the_filtered_cohort_against_the_named_population(self):
        reply = self.post(self.document(
            filters={"repo": {"eq": "DEMO/other"}},
        ))
        self.assertEqual(reply.status, 200, reply.text)
        body = reply.json()
        block = body["blocks"][0]
        self.assertEqual(body["reference"]["population"], "previous")
        # the threshold population is not filtered (old DEMO/widget PRs), the
        # counted cohort is the DEMO/other slice of the current window
        self.assertEqual(body["reference"]["n"], 9)
        row = block["rows"][0]
        self.assertEqual(row["n"], 5)
        threshold = body["reference"]["value"]
        over = sum(1 for wait in [22, 35, 8, 16, 27] if wait >= threshold)
        self.assertEqual(row["over"], over)
        self.assertAlmostEqual(row["share"], round(over / 5, 3))
        self.assertTrue(block["counted_population"].endswith(", filtered"))

    def test_reference_alone_returns_the_threshold(self):
        reply = self.post({
            "shape": "aggregate",
            "metrics": [{"name": "first_review", "aggs": ["p85"]}],
            "window": {"days": 28},
            "reference": {"metric": "first_review", "quantile": 0.85},
        })
        self.assertEqual(reply.status, 200, reply.text)
        self.assertIsNotNone(reply.json()["reference"]["value"])
        self.assertNotIn("share_over", reply.json()["blocks"][0].get("columns", []))


class RefusalTests(StatsCase):
    def test_corr_only_on_a_metric_that_declares_the_pair(self):
        reply = self.corr("cycle")
        self.assertEqual(reply.status, 400)
        body = reply.json()
        self.assertEqual(body["code"], "unknown_aggregate")
        self.assertEqual(body["path"], "metrics[0].aggs[0]")
        self.assertNotIn("corr", body["valid"])
        self.assertIn("rounds_cycle", body["pairs"])
        self.assertIn("size_wait", body["pairs"])

    def test_a_pair_requested_on_the_wrong_metric_names_the_valid_pairs(self):
        reply = self.corr("rounds", pair="size_wait")
        self.assertEqual(reply.status, 400)
        body = reply.json()
        self.assertEqual(body["code"], "unknown_aggregate")
        self.assertEqual(body["valid"], ["corr:rounds_cycle"])
        self.assertEqual(body["pairs"], ["rounds_cycle"])

    def test_histogram_needs_a_metric_with_page_bins(self):
        reply = self.post({
            "shape": "aggregate",
            "metrics": [{"name": "rounds", "aggs": ["histogram"]}],
            "window": {"days": 28},
        })
        self.assertEqual(reply.status, 400)
        body = reply.json()
        self.assertEqual(body["code"], "unknown_aggregate")
        self.assertEqual(body["bins"], ["pr_size_commits", "pr_size_lines"])

    def test_an_order_by_must_name_a_returned_corr_column(self):
        reply = self.corr("rounds", order_by=["mean"])
        self.assertEqual(reply.status, 400)
        self.assertEqual(reply.json()["code"], "invalid_document")
        self.assertIn("n", reply.json()["valid"])

    def test_a_statistic_cannot_mix_with_other_aggregates(self):
        reply = self.post({
            "shape": "aggregate",
            "metrics": [{"name": "rounds", "aggs": ["corr", "count"]}],
            "window": {"days": 28},
        })
        self.assertEqual(reply.status, 400)
        self.assertEqual(reply.json()["code"], "invalid_document")

    def test_statistics_are_aggregate_only(self):
        reply = self.post({
            "shape": "series",
            "metrics": [{"name": "rounds", "aggs": ["corr"]}],
            "window": {"days": 90}, "bucket": "week",
        })
        self.assertEqual(reply.status, 400)
        self.assertEqual(reply.json()["code"], "invalid_document")
        share = self.post({
            "shape": "series",
            "metrics": [{"name": "first_review",
                         "aggs": ["count", "share_over"]}],
            "window": {"days": 90}, "bucket": "week",
            "reference": {"metric": "first_review", "quantile": 0.85},
        })
        self.assertEqual(share.status, 400)
        self.assertEqual(share.json()["code"], "invalid_document")
        self.assertEqual(share.json()["path"], "reference")

    def test_a_metric_without_a_percentile_cannot_be_a_reference(self):
        reply = self.post({
            "shape": "aggregate",
            "metrics": [{"name": "throughput", "aggs": ["count"]}],
            "window": {"days": 28},
            "reference": {"metric": "throughput", "quantile": 0.85},
        })
        self.assertEqual(reply.status, 400)
        body = reply.json()
        self.assertEqual(body["code"], "unknown_aggregate")
        self.assertEqual(body["path"], "reference.quantile")
        self.assertNotIn("valid", body)  # throughput declares no percentile

    def test_an_undeclared_quantile_is_refused(self):
        reply = self.post({
            "shape": "aggregate",
            "metrics": [{"name": "first_review", "aggs": ["p85"]}],
            "window": {"days": 28},
            "reference": {"metric": "first_review", "quantile": 0.8},
        })
        self.assertEqual(reply.status, 400)
        self.assertEqual(reply.json()["code"], "unknown_aggregate")
        self.assertEqual(
            reply.json()["valid"], ["p50", "p75", "p85", "p90"],
        )

    def test_an_unknown_population_and_a_unit_mismatch_are_refused(self):
        population = self.post(self.document_reference(population="forever"))
        self.assertEqual(population.status, 400)
        self.assertEqual(population.json()["path"], "reference.population")
        mismatch = self.post(self.document_reference(
            metric="rounds", quantile=0.5,
            share_metric="first_review",
        ))
        self.assertEqual(mismatch.status, 400)
        self.assertEqual(mismatch.json()["code"], "invalid_document")
        self.assertEqual(mismatch.json()["path"], "reference.metric")

    def document_reference(self, *, population="previous", metric="first_review",
                           quantile=0.85, share_metric="first_review"):
        return {
            "shape": "aggregate",
            "metrics": [{"name": share_metric,
                         "aggs": ["count", "share_over"]}],
            "window": {"days": 28},
            "reference": {"metric": metric, "quantile": quantile,
                          "population": population},
        }


class BudgetAndDeterminismTests(StatsCase):
    def test_the_shapes_describe_fits_the_catalog_budget(self):
        reply = self.get("shapes")
        self.assertEqual(reply.status, 200)
        self.assertLessEqual(len(reply.body), 4096)
        s9 = next(
            cap for cap in reply.json()["capabilities"] if cap["name"] == "S9"
        )
        self.assertEqual(s9["status"], "available")
        self.assertIn("out of scope", s9["note"])

    def test_statistic_blocks_fit_the_wire_cap(self):
        reply = self.post({
            "shape": "aggregate",
            "metrics": [
                {"name": "first_review", "aggs": ["corr"]},
                {"name": "first_review", "aggs": ["count", "p85", "share_over"]},
            ],
            "window": {"days": 3650},
            "group_by": [{"dim": "repo"}],
            "reference": {"metric": "first_review", "quantile": 0.85},
        })
        self.assertEqual(reply.status, 200, reply.text)
        body = reply.json()
        self.assertLessEqual(body["bytes"], 3584)
        self.assertEqual(len(body["blocks"]), 2)
        self.assertTrue(all(block["rows"] for block in body["blocks"]))
        # a single corr/histogram/reference block is far inside the cap too
        single = self.post({
            "shape": "aggregate",
            "metrics": [{"name": "first_review", "aggs": ["histogram"]}],
            "window": {"days": 3650},
        }).json()
        self.assertLessEqual(single["bytes"], 3584)

    def test_corr_and_reference_are_deterministic(self):
        document = {
            "shape": "aggregate",
            "metrics": [{"name": "first_review",
                         "aggs": ["count", "p85", "share_over"]}],
            "window": {"days": 28},
            "reference": {"metric": "first_review", "quantile": 0.85},
        }
        first = self.post(document).json()
        second = self.post(document).json()
        for payload in (first, second):
            # query_id and server_ms are per-request observability; `bytes` is
            # the envelope's size *including* server_ms, so it moves with the
            # clock's digit count and is not part of the answer's determinism.
            payload.pop("query_id")
            payload.pop("server_ms")
            payload.pop("bytes")
        self.assertEqual(first, second)
        corr = {
            "shape": "aggregate",
            "metrics": [{"name": "rounds", "aggs": ["corr"]}],
            "window": {"days": 3650},
        }
        self.assertEqual(self.post(corr).json()["blocks"],
                         self.post(corr).json()["blocks"])


# --------------------------------------------------------------------------- #
# the pieces the budget and the folded axis are built from
# --------------------------------------------------------------------------- #
class _Sample:
    """The minimum a MetricRequest sample needs: a value, an id, a stamp."""

    def __init__(self, value, sample_id: str, stamp):
        self.value = value
        self.sample_id = sample_id
        self.cohort = "all"
        self.stamp = stamp

    def timestamp_for(self, _window_kind: str):
        return self.stamp


class AggregationHelperTests(unittest.TestCase):
    def test_count_distinct_counts_ids_not_rows(self):
        stamp = datetime(2026, 1, 5, 9, 0)
        samples = [
            _Sample(1.0, "PR:demo/widget#1", stamp),
            _Sample(2.0, "PR:demo/widget#1", stamp),
            _Sample(3.0, "PR:demo/widget#2", stamp),
        ]
        out, suppressed, has_numbers = query_layer._aggregate(
            samples, ["count", "count_distinct"], None, "calendar")
        self.assertEqual(out["count_distinct"], 2)
        self.assertEqual(out["n"], 3)
        self.assertFalse(suppressed)
        self.assertTrue(has_numbers)

    def test_an_exact_aggregate_is_never_suppressed(self):
        # `min_n` protects an *estimate*. A count over three rows is the count;
        # hiding it would make "who did 0 reviews" unanswerable (prd/99).
        stamp = datetime(2026, 1, 5, 9, 0)
        samples = [_Sample(float(index), f"PR:demo/widget#{index}", stamp)
                   for index in range(3)]
        out, suppressed, _ = query_layer._aggregate(
            samples, ["count", "count_distinct", "share_over"], 10, "calendar",
            reference_value=1.5,
        )
        self.assertEqual(out["n"], 3)
        self.assertEqual(out["count_distinct"], 3)
        self.assertEqual(out["over"], 1, "0.0 and 1.0 are below 1.5, 2.0 is not")
        self.assertFalse(suppressed)

        # ... while an estimate over the same three rows is suppressed
        _out, estimated_suppressed, _ = query_layer._aggregate(
            samples, ["mean", "p50"], 10, "calendar")
        self.assertTrue(estimated_suppressed)

    def test_p50_is_the_lower_middle_sample_and_says_so_in_the_catalogue(self):
        """QA 2026-12-22: `p50` and the pages' "median" are two estimators.

        `_quantile` is nearest-rank, so for an even n it returns the *lower* of
        the two middle samples while `rules._median` averages them. The numbers
        therefore differ by up to one sample (4.07 h against 4.09 h for the same
        172 PRs on the live store). It is stated in the metric catalogue rather
        than changed, because a `v: 2` document is promised to answer
        byte-identically to the build that first answered it.
        """
        self.assertEqual(query_layer._quantile([1.0, 2.0, 3.0, 4.0], 0.50), 2.0)
        self.assertEqual(rules._median([1.0, 2.0, 3.0, 4.0]), 2.5)
        self.assertEqual(query_layer._quantile([1.0, 2.0, 3.0, 4.0], 0.85), 4.0)

        from analysis import query_registry as registry
        note = registry.catalog("metric", "cycle")["metric"]["quantiles"]
        self.assertIn("nearest-rank", note["estimator"])
        self.assertIn("lower middle", note["p50_note"])
        self.assertIn("median", note["p50_note"])

    def test_last_is_the_latest_sample_not_the_earliest(self):
        early = _Sample(1.0, "PR:demo/widget#1", datetime(2026, 1, 1, 9, 0))
        late = _Sample(9.0, "PR:demo/widget#2", datetime(2026, 2, 1, 9, 0))
        middle = _Sample(5.0, "PR:demo/widget#3", datetime(2026, 1, 15, 9, 0))
        self.assertEqual(
            query_layer._aggregate([late, early, middle], ["last"], None, "calendar")[0]["last"],
            9.0,
        )
        # and the order in the list is not the order in time
        self.assertEqual(
            query_layer._aggregate([middle, late, early], ["last"], None, "calendar")[0]["last"],
            9.0,
        )

    def test_the_coarser_bucket_hint_follows_the_bucket(self):
        self.assertEqual(query_layer._coarser("day"), "week")
        self.assertEqual(query_layer._coarser("week"), "month")
        self.assertEqual(query_layer._coarser("sprint"), "month",
                         "a sprint series answers months, not single days")
        self.assertIsNone(query_layer._coarser("month"))

    def test_the_cohort_dimensions_are_names_a_document_may_use(self):
        valid = query_layer.dimension_valid()
        for name in ("sprint_primary", "epic_primary", "state_now"):
            self.assertIn(name, valid)
        # and the deprecated aliases resolve to them
        self.assertEqual(query_layer.resolve_dimension("state")[0], "state_now")
        self.assertEqual(query_layer.resolve_dimension("sprint")[0], "sprint_primary")
        self.assertEqual(query_layer.COHORT_VERSION, 1,
                         "a cohort rename is a versioned move (prd/96 P4)")
        self.assertEqual(
            query_layer.catalog_cohort_dimensions()["cohort_version"], 1,
        )

    def test_a_folded_month_counts_distinct_months_not_positions(self):
        window = query_layer.Window(
            start=datetime(2025, 1, 1), end=datetime(2026, 1, 31),
            days=None, label="all",
        )
        rows = query_layer._folded_buckets(window, "monthday")
        position = {row["position"]: row for row in rows}
        # thirteen 1sts (Jan 2025 .. Jan 2026) are thirteen observations; a
        # counter keyed on the month number alone would say twelve.
        self.assertEqual(position[1]["days"], 13)
        self.assertEqual(position[1]["months"], 13)

    def test_a_pair_block_with_one_row_is_never_trimmed(self):
        envelope = {
            "ok": True, "shape": "aggregate", "tenant": "demo",
            "blocks": [{
                "metric": "size_wait", "shape": "aggregate", "pair": True,
                "rows": [{"size": "S", "wait": 3.0, "n": 4}],
                "rows_total": 1, "rows_returned": 1,
            }],
        }
        envelope["blocks"][0]["rows"][0]["pad"] = "x" * 4000
        with self.assertRaises(query_layer.QueryError) as caught:
            query_layer.trim_to_budget(envelope, 400)
        self.assertEqual(caught.exception.code, "budget")
        self.assertEqual(len(envelope["blocks"][0]["rows"]), 1,
                         "the answer's other half is not trimmed away")


if __name__ == "__main__":
    unittest.main()
