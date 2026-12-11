"""prd/103 — folded buckets: ``monthday`` and ``monthweek``.

A folded axis is **not** a coarser time bucket: a point is one position on a
recurring axis ("the 1st", "week 2") and many disjoint month-long intervals
collapse onto it. The invariant the tests pin is that every sample lands in
exactly one position, so the folded ``n`` still sums to the metric's window
total — and that the block says so in ``bucket_axis`` instead of pretending a
fold has a ``start``/``end``.

``tests/query_support.month_ramp_fixture`` repeats a known within-month ramp in
every month of Q1 2026 (days 1–5 high, 25–31 low, every week represented).
Snapshot 2026-04-01 12:00.
"""

from __future__ import annotations

import json
import unittest
from datetime import datetime, timedelta

from analysis import query_registry as registry
from server import query_layer
from tests.query_support import month_ramp_fixture
from tests.test_query_api import ApiCase

WIDGET = {"repo": {"eq": "DEMO/widget"}}
Q1 = {"start": "2026-01-01T00:00:00Z", "end": "2026-03-31T23:59:59Z"}
JAN_1_TO_10 = {"start": "2026-01-01T00:00:00Z", "end": "2026-01-10T23:59:59Z"}
FEB_1_TO_10 = {"start": "2026-02-01T00:00:00Z", "end": "2026-02-10T23:59:59Z"}
FEB = {"start": "2026-02-01T00:00:00Z", "end": "2026-02-28T23:59:59Z"}

#: The exact ``bucket: "month"`` block the pre-prd/103 server emitted for the
#: document in ``test_an_old_v2_month_document_answers_byte_identically``.
GOLDEN_MONTH_BLOCK = (
    "{\"basis\": \"wall\", \"bucket\": \"month\", \"censored\": false, \"clip\": false, \""
    "cohort\": \"completed\", \"fanout\": [], \"gap\": \"null\", \"metric\": \"review_wai"
    "t\", \"min_n\": 1, \"n_basis\": \"samples\", \"page_equal\": false, \"page_equal_n"
    "ote\": \"filtered slice: the page's number is the unfiltered cohort\", \"par"
    "tial_first\": false, \"partial_last\": true, \"points_returned\": 3, \"points_"
    "total\": 3, \"sample\": \"episode\", \"series\": [{\"group\": {}, \"points\": [{\"en"
    "d\": \"2026-02-01T00:00:00Z\", \"mean\": 52.29, \"n\": 21, \"p50\": 52.0, \"start\""
    ": \"2026-01-01T00:00:00Z\"}, {\"end\": \"2026-03-01T00:00:00Z\", \"mean\": 58.83"
    ", \"n\": 18, \"p50\": 55.0, \"start\": \"2026-02-01T00:00:00Z\"}, {\"end\": \"2026-"
    "04-01T00:00:00Z\", \"mean\": 52.29, \"n\": 21, \"p50\": 52.0, \"partial\": true, "
    "\"start\": \"2026-03-01T00:00:00Z\"}], \"points_returned\": 3, \"points_total\":"
    " 3}], \"series_returned\": 1, \"series_total\": 1, \"shape\": \"series\", \"strad"
    "dling_n\": 0, \"truncated\": false, \"unit\": \"h\", \"window\": {\"end\": \"2026-03"
    "-31T23:59:59Z\", \"start\": \"2026-01-01T00:00:00Z\"}, \"window_kind\": \"overla"
    "pped\"}"
)

AXIS_MONTHDAY = {
    "kind": "folded", "unit": "monthday", "positions": 31,
    "folded_over": "month", "business_days": True, "calendar": "weekdays",
}


def folded_points(reply) -> list[dict]:
    block = reply.json()["blocks"][0]
    return block["series"][0]["points"]


def by_position(reply, key="monthday") -> dict[int, dict]:
    return {point[key]: point for point in folded_points(reply)}


class FoldedCase(ApiCase):
    def build(self) -> dict:
        return {"demo": month_ramp_fixture()}

    def series(self, bucket, window, aggs=("count",), min_n=1, **extra):
        document = {
            "shape": "series",
            "metrics": [{"name": "review_wait", "aggs": list(aggs)}],
            "window": window,
            "bucket": bucket,
        }
        if min_n is not None:
            document["min_n"] = min_n
        document.update(extra)
        return self.post(document)

    def aggregate(self, window, aggs=("count",), **extra):
        document = {
            "shape": "aggregate",
            "metrics": [{"name": "review_wait", "aggs": list(aggs)}],
            "window": window,
            "min_n": 1,
        }
        document.update(extra)
        return self.post(document)


# --------------------------------------------------------------------------- #
# grammar and catalogue
# --------------------------------------------------------------------------- #
class GrammarTests(FoldedCase):
    def test_catalog_lists_the_folded_axes_with_their_positions(self):
        index = self.get("index")
        self.assertEqual(index.status, 200, index.body)
        self.assertLessEqual(len(index.body), 4096, "the index still fits 4 KB")
        body = index.json()
        self.assertEqual(body["document_version"], 2, "adding a bucket is additive")
        rows = body["buckets"]
        self.assertEqual(
            [row if isinstance(row, str) else row["name"] for row in rows],
            list(registry.BUCKETS),
        )
        folded = {row["name"]: row for row in rows if isinstance(row, dict)}
        self.assertEqual(folded["monthday"]["kind"], "folded")
        self.assertEqual(folded["monthday"]["positions"], 31)
        self.assertEqual(folded["monthweek"]["kind"], "folded")
        self.assertEqual(folded["monthweek"]["positions"], 6)

        shapes = self.get("shapes")
        self.assertLessEqual(len(shapes.body), 4096, "shapes still fits 4 KB")
        shaped = shapes.json()
        self.assertEqual(
            [row["name"] for row in shaped["buckets"] if isinstance(row, dict)],
            ["monthday", "monthweek"],
        )
        series = next(row for row in shaped["shapes"] if row["name"] == "series")
        self.assertIn("bucket_axis", series["note"])
        self.assertIn("folded", series["note"])

    def test_position_of_and_the_labels(self):
        self.assertEqual(
            query_layer.position_of("monthday", datetime(2026, 3, 1)), 1,
        )
        self.assertEqual(
            query_layer.position_of("monthday", datetime(2026, 3, 31)), 31,
        )
        # 1 + (day-1)//7: days 1-7 are week 1, 8-14 week 2, ... 29-31 week 5
        self.assertEqual(
            [query_layer.position_of("monthweek", datetime(2026, 1, day))
             for day in (1, 7, 8, 14, 15, 21, 22, 28, 29, 31)],
            [1, 1, 2, 2, 3, 3, 4, 4, 5, 5],
        )
        self.assertEqual(query_layer.folded_label("monthday", 1), "day 1")
        self.assertEqual(query_layer.folded_label("monthweek", 2), "week 2")
        with self.assertRaises(ValueError):
            query_layer.position_of("week", datetime(2026, 1, 1))

    def test_a_misspelled_bucket_is_rejected_with_the_valid_list(self):
        reply = self.series("monthDay", {"days": 28})
        self.assertEqual(reply.status, 400)
        body = reply.json()
        self.assertEqual(body["code"], "invalid_document")
        self.assertEqual(body["path"], "bucket")
        self.assertIn("monthday", body["valid"])
        self.assertIn("monthweek", body["valid"])

    def test_folded_buckets_stay_series_only(self):
        reply = self.post({
            "shape": "aggregate",
            "metrics": [{"name": "review_wait"}],
            "window": {"days": 28},
            "bucket": "monthday",
        })
        self.assertEqual(reply.status, 400)
        self.assertEqual(reply.json()["code"], "invalid_document")
        self.assertEqual(reply.json()["path"], "bucket")


# --------------------------------------------------------------------------- #
# the acceptance table: ramp, week, days/months, business days, sums
# --------------------------------------------------------------------------- #
class FoldedSeriesTests(FoldedCase):
    def test_monthday_shows_the_ramp_and_day_does_not(self):
        reply = self.series(
            "monthday", Q1, ("count", "mean"),
            filters=WIDGET, gap="drop",
        )
        self.assertEqual(reply.status, 200, reply.body)
        block = reply.json()["blocks"][0]
        points = block["series"][0]["points"]
        self.assertEqual(
            [point["monthday"] for point in points],
            [1, 2, 3, 4, 5, 8, 9, 10, 15, 16, 17, 22, 23, 24, 25, 26, 27, 28,
             29, 30, 31],
        )
        self.assertEqual(block["bucket_axis"], AXIS_MONTHDAY)
        position = {point["monthday"]: point for point in points}
        # one observation per month: the fold is what makes the ramp visible
        self.assertEqual(position[1]["n"], 3)
        self.assertEqual(position[1]["mean"], 100.0)
        self.assertEqual(position[31]["n"], 2)  # February 2026 has no 31st
        self.assertEqual(position[31]["mean"], 10.0)
        means = [position[day]["mean"] for day in position]
        self.assertEqual(means, sorted(means, reverse=True), "the ramp is monotone")
        self.assertGreater(position[1]["mean"], position[28]["mean"])

        # a `day` series cannot carry it: the whole window is over the 60-point
        # cap, and one month is one point per date with n=1 and start/end.
        too_many = self.series("day", Q1, ("count",))
        self.assertEqual(too_many.status, 400)
        self.assertEqual(too_many.json()["code"], "budget")
        self.assertIn("week", too_many.json()["valid"])
        february = self.series("day", FEB, ("count",), filters=WIDGET)
        self.assertEqual(february.status, 200, february.body)
        day_points = folded_points(february)
        self.assertEqual(len(day_points), 28)
        self.assertEqual(sum(point["n"] for point in day_points), 18)
        self.assertTrue(all(point["n"] == 1 for point in day_points if point["n"]))
        for point in day_points:
            self.assertIn("start", point)
            self.assertIn("end", point)
            self.assertNotIn("monthday", point)

    def test_monthweek_is_monotone_in_the_fixture(self):
        reply = self.series(
            "monthweek", Q1, ("count", "mean"), filters=WIDGET,
        )
        self.assertEqual(reply.status, 200, reply.body)
        block = reply.json()["blocks"][0]
        self.assertEqual(block["bucket_axis"], {
            "kind": "folded", "unit": "monthweek", "positions": 6,
            "folded_over": "month", "business_days": True,
            "calendar": "weekdays",
        })
        points = block["series"][0]["points"]
        self.assertEqual([point["monthweek"] for point in points], [1, 2, 3, 4, 5])
        means = [point["mean"] for point in points]
        self.assertEqual(means, sorted(means, reverse=True))
        self.assertEqual(means, [94.0, 76.0, 55.0, 28.0, 13.0])
        self.assertGreater(means[0], means[3], "week 1 is slower than week 4")
        self.assertEqual([point["label"] for point in points],
                         ["week 1", "week 2", "week 3", "week 4", "week 5"])
        # 21 days in weeks 1-4 of a 3-month window; week 5 is the short tail
        self.assertEqual([point["days"] for point in points], [21, 21, 21, 21, 6])
        self.assertEqual([point["months"] for point in points], [3, 3, 3, 3, 2])

    def test_three_month_window_counts_days_and_months(self):
        reply = self.series(
            "monthday", Q1, ("count",), filters=WIDGET, gap="drop",
        )
        self.assertEqual(reply.status, 200, reply.body)
        position = by_position(reply)
        # the 1st occurs three times in Q1, once in each month
        self.assertEqual(position[1]["days"], 3)
        self.assertEqual(position[1]["months"], 3)
        # the 29th/30th/31st exist in January and March only (February 2026
        # has 28 days), so the fold rests on two observations, not three
        for day in (29, 30, 31):
            self.assertEqual(position[day]["days"], 2, day)
            self.assertEqual(position[day]["months"], 2, day)
        self.assertEqual(position[5]["days"], 3)

    def test_business_days_is_the_weekday_count_of_that_position(self):
        reply = self.series(
            "monthday", Q1, ("count",), filters=WIDGET, gap="drop",
        )
        self.assertEqual(reply.status, 200, reply.body)
        block = reply.json()["blocks"][0]
        self.assertEqual(block["bucket_axis"]["calendar"], "weekdays")
        expected: dict[int, int] = {}
        cursor = datetime(2026, 1, 1)
        while cursor <= datetime(2026, 3, 31):
            expected[cursor.day] = expected.get(cursor.day, 0) + (
                1 if cursor.weekday() < 5 else 0
            )
            cursor += timedelta(days=1)
        for point in block["series"][0]["points"]:
            self.assertEqual(
                point["business_days"], expected[point["monthday"]],
                point["monthday"],
            )
        # 1 Jan 2026 is a Thursday; 1 Feb and 1 Mar are Sundays.
        position = by_position(reply)
        self.assertEqual(position[1]["days"], 3)
        self.assertEqual(position[1]["business_days"], 1)

    def test_folded_n_sums_to_the_window_total(self):
        folded = self.series("monthday", Q1, ("count",), gap="drop")
        self.assertEqual(folded.status, 200, folded.body)
        total = sum(point["n"] for point in folded_points(folded))
        aggregate = self.aggregate(Q1, ("count",))
        block = aggregate.json()["blocks"][0]
        self.assertEqual(total, block["rows"][0]["n"])
        self.assertEqual(total, 66, "60 ramp PRs + 6 aisle PRs in Q1")

        weekly = self.series("monthweek", Q1, ("count",), gap="drop")
        self.assertEqual(
            sum(point["n"] for point in folded_points(weekly)), total,
            "both folds sum to the same window total",
        )


# --------------------------------------------------------------------------- #
# preserved semantics: gap, group_by, order_by, min_n, window_kind
# --------------------------------------------------------------------------- #
class FoldedSemanticsTests(FoldedCase):
    def test_gap_null_zero_and_drop(self):
        nulled = self.series("monthday", JAN_1_TO_10, ("count", "mean"),
                             filters=WIDGET)
        self.assertEqual(nulled.status, 200, nulled.body)
        block = nulled.json()["blocks"][0]
        self.assertEqual(block["gap"], "null")
        points = block["series"][0]["points"]
        # 10 positions have days; only 1-5 have samples in the fixture
        self.assertEqual([point["monthday"] for point in points],
                         list(range(1, 11)))
        self.assertEqual(points[5]["n"], 0)
        self.assertIsNone(points[5]["mean"])

        zeroed = self.series("monthday", JAN_1_TO_10, ("count", "mean"),
                             filters=WIDGET, gap="zero")
        empty = by_position(zeroed)[6]
        self.assertEqual(empty["n"], 0)
        self.assertEqual(empty["mean"], 0.0)

        dropped = self.series("monthday", JAN_1_TO_10, ("count", "mean"),
                              filters=WIDGET, gap="drop")
        self.assertEqual([point["monthday"] for point in folded_points(dropped)],
                         [1, 2, 3, 4, 5, 8, 9, 10])
        self.assertEqual(dropped.json()["blocks"][0]["points_total"], 8)

    def test_group_by_keeps_every_position_and_reconciles_per_group(self):
        reply = self.series("monthday", FEB_1_TO_10, ("count",),
                            group_by=[{"dim": "repo"}], limit=5)
        self.assertEqual(reply.status, 200, reply.body)
        block = reply.json()["blocks"][0]
        self.assertEqual(
            [row["group"]["repo"] for row in block["series"]],
            ["DEMO/aisle", "DEMO/widget"],
        )
        # the position axis is shared: every group carries the same positions
        for row in block["series"]:
            self.assertEqual([point["monthday"] for point in row["points"]],
                             list(range(1, 11)))
        totals = {
            row["group"]["repo"]: sum(point["n"] for point in row["points"])
            for row in block["series"]
        }
        self.assertEqual(totals, {"DEMO/aisle": 2, "DEMO/widget": 8})
        per_group = self.aggregate(FEB_1_TO_10, ("count",),
                                   group_by=[{"dim": "repo"}])
        rows = per_group.json()["blocks"][0]["rows"]
        self.assertEqual(totals, {row["repo"]: row["n"] for row in rows})

    def test_order_by_names_the_position_key_and_start_never_appears(self):
        reply = self.series("monthday", JAN_1_TO_10, ("count",),
                            filters=WIDGET, order_by=["monthday"])
        self.assertEqual(reply.status, 200, reply.body)
        block = reply.json()["blocks"][0]
        self.assertEqual([point["monthday"] for point in block["series"][0]["points"]],
                         list(range(1, 11)))
        for point in block["series"][0]["points"]:
            self.assertNotIn("start", point)
            self.assertNotIn("end", point)
            self.assertNotIn("partial", point)
        # a fold has no interval, so it has nothing to flag as partial
        self.assertNotIn("partial_first", block)
        self.assertNotIn("partial_last", block)

        refused = self.series("monthday", JAN_1_TO_10, ("count",),
                              order_by=["start"])
        self.assertEqual(refused.status, 400)
        body = refused.json()
        self.assertEqual(body["code"], "invalid_document")
        self.assertEqual(body["path"], "order_by[0]")
        self.assertNotIn("start", body["valid"])

    def test_min_n_is_applied_per_position(self):
        floored = self.series("monthday", Q1, ("count", "mean"),
                              filters=WIDGET, gap="drop", min_n=None)
        position = by_position(floored)
        self.assertEqual(position[1]["n"], 3)
        self.assertIsNone(position[1]["mean"], "n=3 is below the metric's min_n=5")
        lowered = self.series("monthday", Q1, ("count", "mean"),
                              filters=WIDGET, gap="drop", min_n=1)
        self.assertEqual(by_position(lowered)[1]["mean"], 100.0)

    def test_explode_join_does_not_disturb_the_fold(self):
        reply = self.series(
            "monthday", FEB_1_TO_10, ("count_distinct",), filters=WIDGET,
            group_by=[{"dim": "epic", "fanout": "explode"}], gap="drop",
        )
        self.assertEqual(reply.status, 200, reply.body)
        block = reply.json()["blocks"][0]
        self.assertEqual(block["fanout"], [
            {"dim": "epic", "policy": "explode", "multiplicity": "many"},
        ])
        self.assertEqual(block["n_basis"], "joined_rows")
        for row in block["series"]:
            self.assertEqual(
                [point["monthday"] for point in row["points"]],
                [1, 2, 3, 4, 5, 8, 9, 10],
            )

    def test_an_open_cohort_fold_is_still_labelled_censored(self):
        reply = self.post({
            "shape": "series",
            "metrics": [{"name": "cycle", "cohort": "open",
                         "aggs": ["count"]}],
            "window": JAN_1_TO_10,
            "bucket": "monthday",
            "min_n": 1,
            "filters": WIDGET,
            "gap": "drop",
        })
        self.assertEqual(reply.status, 200, reply.body)
        block = reply.json()["blocks"][0]
        self.assertTrue(block["censored"])
        self.assertEqual(block["cohort"], "open")
        self.assertEqual(
            [point["monthday"] for point in block["series"][0]["points"]],
            [1, 2, 3, 4, 5, 8, 9, 10],
        )

    def test_window_kind_decides_which_instant_defines_the_position(self):
        reply = self.post({
            "shape": "series",
            "metrics": [{"name": "review_wait", "window_kind": "closed_in",
                         "aggs": ["count"]}],
            "window": Q1,
            "bucket": "monthday",
            "min_n": 1,
            "filters": WIDGET,
            "gap": "drop",
        })
        self.assertEqual(reply.status, 200, reply.body)
        block = reply.json()["blocks"][0]
        self.assertEqual(block["window_kind"], "closed_in")
        position = by_position(reply)
        # a 100 h wait that began on the 1st finished on the 5th, so the
        # position moves with the window kind (overlapped folds on the start)
        self.assertEqual(position[5]["n"], 3)
        self.assertEqual(position[1]["n"], 1)
        overlapped = self.series("monthday", Q1, ("count",),
                                 filters=WIDGET, gap="drop")
        self.assertEqual(by_position(overlapped)[1]["n"], 3)


# --------------------------------------------------------------------------- #
# caps, versions
# --------------------------------------------------------------------------- #
class FoldedCapTests(FoldedCase):
    def test_ten_year_window_returns_every_position_without_a_budget_error(self):
        reply = self.series("monthday", {"days": 3650}, ("count",))
        self.assertEqual(reply.status, 200, reply.body)
        block = reply.json()["blocks"][0]
        points = block["series"][0]["points"]
        # 31 positions, never the 60-point cap: the folded axis is bounded
        self.assertEqual(len(points), 31)
        self.assertEqual([point["monthday"] for point in points],
                         list(range(1, 32)))
        self.assertEqual(block["points_total"], 31)
        self.assertEqual(block["points_returned"], 31)
        self.assertFalse(block["truncated"])
        self.assertLessEqual(len(points), registry.FOLDED_BUCKETS["monthday"])
        self.assertEqual(block["bucket_axis"]["positions"], 31)
        self.assertTrue(all(point["days"] > 0 for point in points))

        # the contiguous cap is untouched: a month series over the same window
        # is still refused with the 60-point budget error
        contiguous = self.series("month", {"days": 3650}, ("count",))
        self.assertEqual(contiguous.status, 400)
        error = contiguous.json()
        self.assertEqual(error["code"], "budget")
        self.assertIn("60-point", error["error"])
        self.assertNotIn("monthday", error.get("valid", []),
                         "the coarser suggestion stays the contiguous path")

        # the coarser fold is bounded too
        weekly = self.series("monthweek", {"days": 3650}, ("count",))
        self.assertEqual(weekly.status, 200, weekly.body)
        weekly_points = folded_points(weekly)
        self.assertLessEqual(len(weekly_points), 6)
        self.assertLessEqual(
            len(weekly_points), registry.FOLDED_BUCKETS["monthweek"],
        )

    def test_an_old_v2_month_document_answers_byte_identically(self):
        reply = self.post({
            "shape": "series",
            "metrics": [{"name": "review_wait",
                         "aggs": ["count", "mean", "p50"]}],
            "window": Q1,
            "bucket": "month",
            "min_n": 1,
            "filters": WIDGET,
            "v": 2,
        })
        self.assertEqual(reply.status, 200, reply.body)
        body = reply.json()
        self.assertEqual(body["document_version"], 2)
        block = body["blocks"][0]
        self.assertEqual(json.dumps(block, sort_keys=True), GOLDEN_MONTH_BLOCK)
        self.assertNotIn("bucket_axis", block)
        self.assertIn("partial_first", block)
        self.assertEqual(block["bucket"], "month")

    def test_a_folded_block_is_a_block_axis_not_a_time_series(self):
        reply = self.series("monthday", JAN_1_TO_10, ("count",), filters=WIDGET)
        block = reply.json()["blocks"][0]
        self.assertEqual(block["bucket"], "monthday")
        self.assertEqual(block["bucket_axis"], AXIS_MONTHDAY)
        self.assertEqual(block["series_total"], 1)
        self.assertEqual(block["points_total"], 10)
        self.assertEqual(block["points_returned"], 10)
        # the page-equality note is the shared block's, not a folded invention
        self.assertFalse(block["page_equal"])
        self.assertIn("filtered slice", block["page_equal_note"])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
