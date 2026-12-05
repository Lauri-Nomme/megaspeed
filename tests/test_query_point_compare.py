"""prd/96 phase 3/4 — S4 point and S6 compare.

Point (S4):

* ``at`` defaults to the **snapshot** and is echoed as ``at`` + ``requested_at``;
* only PRs in flight at ``at`` are in scope: a closed PR has no holder, and a
  past instant uses the PR's lifespan;
* a past instant reads the interval row that held the PR then;
* a gap **while the PR is open** returns the preceding interval with
  ``stale_interval`` and ``gap_since``; before the PR existed it is empty with
  a reason;
* a future instant is ``400 point_after_snapshot`` naming the snapshot;
* ``entity: wip`` counts holders by exact interval overlap at two instants (not
  the page's daily gauge) and never counts a bot.

Compare (S6):

* ``previous`` / ``window`` / ``annotation``; ``left`` is always older, ``right``
  newer, ``delta = right − left``;
* groups align by key with a missing side null (never zero), both ``n``s always
  present, ``min_n`` nulls the delta;
* a completion metric defaults to ``closed_in`` and is labelled
  ``page_equal: false``; ``created`` + completed is ``immature_compare`` unless
  mature; ``wip``/``story_count`` compare on their own kind;
* annotation mode forbids a window, splits on the annotation date and clips
  both sides symmetrically at the snapshot with a caveat;
* the annotation catalog (``describe.annotations`` / ``values annotation``)
  lists ids, kinds and windows — empty on the live store, seeded here;
* the wire cap and determinism hold for a compare.
"""

from __future__ import annotations

import json
import unittest

from server import app as app_module
from tests.query_support import (
    AS_OF,
    REPO,
    compare_fixture,
    point_fixture,
    point_scope_fixture,
)
from tests.test_query_api import ApiCase


class PointCompareCase(ApiCase):
    def build(self):
        stores = super().build()
        stores["point"] = point_fixture()
        stores["compare"] = compare_fixture()
        stores["scope"] = point_scope_fixture()
        return stores

    def point(self, *, tenant="point", **document):
        document.setdefault("shape", "point")
        return self.post(document, tenant=tenant)

    def compare(self, metrics, *, tenant="compare", **document):
        document.setdefault("shape", "compare")
        document["metrics"] = metrics
        return self.post(document, tenant=tenant)


# --------------------------------------------------------------------------- #
# S4 point
# --------------------------------------------------------------------------- #
class PointHolderTests(PointCompareCase):
    def test_defaults_to_the_snapshot_and_states_both_instants(self):
        reply = self.point(
            entity="holder", filters={"pr": {"eq": f"{REPO}#1"}},
        )
        self.assertEqual(reply.status, 200)
        body = reply.json()
        self.assertEqual(body["shape"], "point")
        self.assertEqual(body["requested_at"], "snapshot")
        self.assertEqual(body["at"], body["as_of"])
        row = body["blocks"][0]["rows"][0]
        self.assertEqual(row["holders"], ["RrRr"])
        self.assertEqual(row["pending"], ["RrRr"])
        self.assertEqual(row["phase"], "review")  # not the tail's "unobserved"
        self.assertFalse(row["stale_interval"])

    def test_a_past_instant_reads_the_interval_of_that_moment(self):
        early = self.point(
            entity="holder", at="2026-01-05T12:00:00Z",
            filters={"pr": {"eq": f"{REPO}#1"}},
        ).json()
        row = early["blocks"][0]["rows"][0]
        self.assertEqual(row["holders"], ["RrRr"])
        self.assertEqual(row["phase"], "review")
        self.assertEqual(row["waiting_since"], "2026-01-05T11:00:00Z")
        # +8 h: the reviewer's needs-work put the author's debt on AaAa
        later = self.point(
            entity="holder", at="2026-01-05T17:00:00Z",
            filters={"pr": {"eq": f"{REPO}#1"}},
        ).json()["blocks"][0]["rows"][0]
        self.assertEqual(later["holders"], ["AaAa"])
        self.assertEqual(later["ball"], "author")

    def test_a_closed_pr_has_no_holder_after_its_close(self):
        """A merged PR is finished: its last interval is not a gap (B3)."""
        body = self.point(
            entity="holder", at="2026-01-05T15:00:00Z",
            filters={"pr": {"eq": f"{REPO}#4"}},
        ).json()["blocks"][0]
        self.assertEqual(body["rows"], [])
        self.assertEqual(body["rows_total"], 0)
        self.assertIn("in flight", body["reason"])

    def test_before_the_first_event_is_empty_with_a_reason(self):
        body = self.point(
            entity="holder", at="2026-01-05T10:00:00Z",
            filters={"pr": {"eq": f"{REPO}#5"}},
        ).json()["blocks"][0]
        self.assertEqual(body["rows"], [])
        self.assertEqual(body["rows_total"], 0)
        self.assertIn("in flight", body["reason"])

    def test_a_future_instant_is_point_after_snapshot(self):
        reply = self.point(entity="holder", at="2026-04-01T00:00:00Z")
        self.assertEqual(reply.status, 400)
        body = reply.json()
        self.assertEqual(body["code"], "point_after_snapshot")
        self.assertEqual(body["path"], "at")
        self.assertEqual(body["snapshot"], AS_OF.strftime("%Y-%m-%dT%H:%M:%SZ"))
        self.assertIn(body["snapshot"], body["error"])

    def test_fields_are_an_allowlist(self):
        reply = self.point(
            entity="holder", filters={"pr": {"eq": f"{REPO}#1"}},
            fields=["pr", "holders", "no_such_field"],
        )
        self.assertEqual(reply.status, 400)
        body = reply.json()
        self.assertEqual(body["code"], "unknown_field")
        self.assertEqual(body["path"], "fields[2]")
        self.assertIn("holders", body["valid"])
        kept = self.point(
            entity="holder", filters={"pr": {"eq": f"{REPO}#1"}},
            fields=["pr", "holders"],
        ).json()["blocks"][0]
        self.assertEqual(set(kept["rows"][0]), {"pr", "holders"})
        self.assertEqual(kept["columns"], ["pr", "holders"])

    def test_a_bot_is_never_a_holder(self):
        row = self.point(
            entity="holder", at="2026-01-05T12:00:00Z",
            filters={"pr": {"eq": f"{REPO}#3"}},
        ).json()["blocks"][0]["rows"][0]
        self.assertEqual(row["holders"], [])


class PointScopeTests(PointCompareCase):
    """B3/M5 — a point covers PRs in flight at the instant, not every PR."""

    def scope(self, **document):
        return self.point(tenant="scope", **document)

    def test_the_snapshot_lists_only_prs_open_right_now(self):
        block = self.scope(
            entity="holder",
            fields=["pr", "holders", "phase", "stale_interval"],
        ).json()["blocks"][0]
        self.assertEqual(block["rows_total"], 4)
        self.assertEqual(
            {row["pr"] for row in block["rows"]},
            {f"{REPO}#10", f"{REPO}#11", f"{REPO}#20", f"{REPO}#22"},
        )
        self.assertNotIn(f"{REPO}#21", {row["pr"] for row in block["rows"]})
        self.assertNotIn(f"{REPO}#23", {row["pr"] for row in block["rows"]})

    def test_a_past_instant_uses_the_lifespan_of_that_moment(self):
        row = self.scope(
            entity="holder", at="2026-01-05T11:00:00Z",
            filters={"pr": {"eq": f"{REPO}#21"}},
        ).json()["blocks"][0]["rows"][0]
        self.assertEqual(row["holders"], ["RrRr"])
        self.assertFalse(row["stale_interval"])

    def test_a_closed_pr_has_no_holder_at_or_after_its_close(self):
        for at in ("2026-01-05T15:00:00Z", None):
            document = {"entity": "holder",
                        "filters": {"pr": {"eq": f"{REPO}#21"}}}
            if at is not None:
                document["at"] = at
            block = self.scope(**document).json()["blocks"][0]
            self.assertEqual(block["rows"], [], at)
            self.assertEqual(block["rows_total"], 0, at)
            self.assertIn("in flight", block["reason"])

    def test_a_gap_while_still_open_falls_back_to_the_preceding_interval(self):
        row = self.scope(
            entity="holder", at="2026-01-05T12:00:00Z",  # +3 h, after the merge
            filters={"pr": {"eq": f"{REPO}#22"}},
        ).json()["blocks"][0]["rows"][0]
        self.assertTrue(row["stale_interval"])
        self.assertEqual(row["gap_since"], "2026-01-05T11:00:00Z")  # +2 h
        self.assertEqual(row["holders"], ["RrRr"])

    def test_the_phase_matches_the_delivery_page(self):
        review = self.scope(
            entity="holder", filters={"pr": {"eq": f"{REPO}#10"}},
        ).json()["blocks"][0]["rows"][0]
        self.assertEqual(review["ball"], "review")
        self.assertEqual(review["phase"], "review")  # not "unobserved"
        rebasing = self.scope(
            entity="holder", filters={"pr": {"eq": f"{REPO}#11"}},
        ).json()["blocks"][0]["rows"][0]
        self.assertEqual(rebasing["ball"], "review")
        self.assertEqual(rebasing["phase"], "rebasing")  # last measured phase
        live = self.scope(
            entity="holder", filters={"pr": {"eq": f"{REPO}#20"}},
        ).json()["blocks"][0]["rows"][0]
        self.assertEqual(live["holders"], ["RrRr"])
        self.assertEqual(live["phase"], "review")

    def test_group_by_on_a_point_is_rejected_by_name(self):
        reply = self.point(entity="holder", group_by=["person"])
        self.assertEqual(reply.status, 400)
        body = reply.json()
        self.assertEqual(body["code"], "invalid_document")
        self.assertEqual(body["path"], "group_by")
        self.assertIn("shape point", body["error"])


class PointWipTests(PointCompareCase):
    def test_wip_at_two_instants_is_exact_interval_overlap(self):
        early = self.point(
            entity="wip", at="2026-01-05T12:00:00Z",
        ).json()["blocks"][0]
        self.assertEqual(early["basis"], "interval_overlap")
        self.assertFalse(early["page_equal"])
        self.assertEqual(
            {(row["person"], row["wip"]) for row in early["rows"]},
            {("RrRr", 3)},
        )
        later = self.point(
            entity="wip", at="2026-01-05T17:00:00Z",
        ).json()["blocks"][0]
        self.assertEqual(
            {(row["person"], row["wip"]) for row in later["rows"]},
            {("AaAa", 1), ("RrRr", 1)},
        )

    def test_wip_excludes_bots_and_carries_person_kind(self):
        body = self.point(entity="wip", at="2026-01-05T12:00:00Z").json()
        people = {row["person"] for row in body["blocks"][0]["rows"]}
        self.assertNotIn("ZzBot", people)
        kinds = {row["person_kind"] for row in body["blocks"][0]["rows"]}
        self.assertEqual(kinds, {"human"})

    def test_wip_accepts_a_person_filter(self):
        body = self.point(
            entity="wip", at="2026-01-05T12:00:00Z",
            filters={"person": {"eq": "AaAa"}},
        ).json()["blocks"][0]
        self.assertEqual(body["rows"], [])

    def test_unknown_point_entity_and_forbidden_fields(self):
        bad = self.point(entity="epic").json()
        self.assertEqual(bad["code"], "invalid_document")
        self.assertEqual(bad["valid"], ["holder", "wip"])
        window = self.point(entity="holder", window={"days": 28}).json()
        self.assertEqual(window["code"], "invalid_document")
        self.assertEqual(window["path"], "window")


# --------------------------------------------------------------------------- #
# S6 compare — previous / window
# --------------------------------------------------------------------------- #
class ComparePreviousTests(PointCompareCase):
    def test_previous_left_is_older_right_newer_and_delta_signs(self):
        body = self.compare(
            [{"name": "cycle", "aggs": ["count", "mean", "p50", "p85"]}],
            window={"start": "2026-01-25T00:00:00Z",
                    "end": "2026-02-05T00:00:00Z"},
            compare={"mode": "previous"}, min_n=1,
        ).json()
        block = body["blocks"][0]
        self.assertEqual(block["window_kind"], "closed_in")
        self.assertFalse(block["page_equal"])
        self.assertLess(block["left"]["window"]["start"],
                        block["right"]["window"]["start"])
        self.assertEqual(body["compare"]["mode"], "previous")
        self.assertEqual(body["compare"]["left"]["end"],
                         body["compare"]["right"]["start"])
        # same cohort on both sides by construction (§7.6)
        self.assertEqual(block["cohort"], block["left"]["cohort"])
        self.assertEqual(block["cohort"], block["right"]["cohort"])
        for side in ("left", "right"):
            self.assertIn("straddling_n", block[side])
            self.assertIn("n", block[side])
            self.assertIn("n_basis", block[side])
            self.assertTrue(block[side]["clip"] is False)
        delta = block["delta"]
        self.assertEqual(delta["n_left"], 2)
        self.assertEqual(delta["n_right"], 3)
        row = delta["rows"][0]
        self.assertEqual(row["left_mean"], 60.0)
        self.assertEqual(row["right_mean"], 24.0)
        self.assertEqual(row["delta_mean"], -36.0)  # right - left
        self.assertEqual(row["delta_p85"], -48.0)

    def test_min_n_suppresses_the_delta_but_keeps_both_ns(self):
        body = self.compare(
            [{"name": "cycle", "aggs": ["count", "mean"]}],
            window={"start": "2026-01-25T00:00:00Z",
                    "end": "2026-02-05T00:00:00Z"},
            compare={"mode": "previous"},
        ).json()
        block = body["blocks"][0]
        delta = block["delta"]
        self.assertEqual((delta["n_left"], delta["n_right"]), (2, 3))
        self.assertIsNone(delta["rows"][0]["delta_mean"])
        self.assertIsNone(block["left"]["rows"][0]["mean"])
        self.assertEqual(block["left"]["rows"][0]["n"], 2)

    def test_groups_align_and_a_missing_side_is_null(self):
        body = self.compare(
            [{"name": "cycle", "aggs": ["count", "mean"]}],
            window={"start": "2026-01-25T00:00:00Z",
                    "end": "2026-02-05T00:00:00Z"},
            compare={"mode": "previous"}, group_by=[{"dim": "repo"}], min_n=1,
        ).json()["blocks"][0]
        rows = {row["repo"]: row for row in body["delta"]["rows"]}
        self.assertEqual(set(rows), {"DEMO/old", "DEMO/widget"})
        old = rows["DEMO/old"]
        self.assertEqual(old["n_left"], 2)
        self.assertIsNone(old["n_right"])
        self.assertIsNone(old["right_mean"])
        self.assertIsNone(old["delta_mean"])
        widget = rows["DEMO/widget"]
        self.assertIsNone(widget["n_left"])
        self.assertEqual(widget["n_right"], 3)

    def test_explicit_window_mode_orients_by_time(self):
        # the top-level window is the *older* one here; left must still be old
        body = self.compare(
            [{"name": "cycle", "aggs": ["count"]}],
            window={"start": "2026-01-14T00:00:00Z",
                    "end": "2026-01-25T00:00:00Z"},
            compare={"mode": "window",
                     "window": {"start": "2026-01-25T00:00:00Z",
                                "end": "2026-02-05T00:00:00Z"}},
            min_n=1,
        ).json()["blocks"][0]
        self.assertEqual(body["left"]["window"]["start"],
                         "2026-01-14T00:00:00Z")
        self.assertEqual(body["right"]["window"]["start"],
                         "2026-01-25T00:00:00Z")
        self.assertEqual(body["delta"]["n_left"], 2)
        self.assertEqual(body["delta"]["n_right"], 3)

    def test_compare_window_requires_and_rejects_its_pair(self):
        missing = self.compare(
            [{"name": "cycle"}],
            window={"days": 28}, compare={"mode": "window"},
        ).json()
        self.assertEqual(missing["code"], "invalid_document")
        self.assertEqual(missing["path"], "compare.window")
        with_pair = self.compare(
            [{"name": "cycle"}], window={"days": 28},
            compare={"mode": "previous",
                     "window": {"start": "2026-01-01T00:00:00Z",
                                "end": "2026-01-02T00:00:00Z"}},
        ).json()
        self.assertEqual(with_pair["code"], "invalid_document")
        self.assertEqual(with_pair["path"], "compare.window")


class CompareMaturityTests(PointCompareCase):
    def test_created_with_completed_is_immature_at_the_snapshot(self):
        reply = self.compare(
            [{"name": "cycle", "window_kind": "created",
              "aggs": ["count"]}],
            window={"days": 28}, compare={"mode": "previous"},
        )
        self.assertEqual(reply.status, 400)
        body = reply.json()
        self.assertEqual(body["code"], "immature_compare")
        self.assertEqual(body["path"], "metrics[0].window_kind")
        self.assertEqual(body["window_end"], AS_OF.strftime("%Y-%m-%dT%H:%M:%SZ"))
        self.assertIsNotNone(body.get("p85_hours"))

    def test_created_with_completed_is_allowed_when_mature(self):
        body = self.compare(
            [{"name": "cycle", "window_kind": "created", "aggs": ["count"]}],
            window={"start": "2025-11-01T00:00:00Z",
                    "end": "2025-11-15T00:00:00Z"},
            compare={"mode": "previous"}, min_n=1,
        ).json()["blocks"][0]
        self.assertEqual(body["window_kind"], "created")
        self.assertEqual(body["delta"]["n_left"], 0)
        self.assertEqual(body["delta"]["n_right"], 2)

    def test_wip_and_story_count_compare_on_their_own_kind(self):
        wip = self.compare(
            [{"name": "wip", "aggs": ["count"]}],
            window={"days": 28}, compare={"mode": "previous"},
        )
        self.assertEqual(wip.status, 200)
        wip_block = wip.json()["blocks"][0]
        self.assertEqual(wip_block["window_kind"], "sampled")
        self.assertEqual(wip_block["cohort"], "gauge_day")
        self.assertIn("n_left", wip_block["delta"])
        self.assertIn("n_right", wip_block["delta"])
        story = self.compare(
            [{"name": "story_count", "aggs": ["count"]}],
            window={"days": 3650}, compare={"mode": "previous"},
            tenant="demo",
        )
        self.assertEqual(story.status, 200)
        self.assertEqual(story.json()["blocks"][0]["window_kind"], "created")

    def test_closed_in_compare_is_labelled_non_page_equal(self):
        block = self.compare(
            [{"name": "cycle", "aggs": ["count"]}],
            window={"days": 28}, compare={"mode": "previous"},
        ).json()["blocks"][0]
        self.assertEqual(block["window_kind"], "closed_in")
        self.assertFalse(block["page_equal"])
        self.assertFalse(block["left"]["page_equal"])
        self.assertIn("created cohort", block["left"]["page_equal_note"])


# --------------------------------------------------------------------------- #
# S6 compare — annotation
# --------------------------------------------------------------------------- #
class CompareAnnotationTests(PointCompareCase):
    def annotation_id(self) -> str:
        body = self.get("annotations", tenant="compare").json()
        self.assertEqual(body["total"], 1)
        return body["annotations"][0]["id"]

    def test_catalog_lists_ids_kinds_and_windows(self):
        body = self.get("annotations", tenant="compare").json()
        self.assertTrue(body["ok"])
        row = body["annotations"][0]
        self.assertEqual(row["kind"], "review_sla")
        self.assertEqual(row["label"], "review SLA 4 h")
        self.assertEqual(row["window"], {"start": "2026-02-20",
                                         "end": "2026-02-20"})
        self.assertNotIn("note", row)  # the free text never travels
        values = self.get("values", "annotation", tenant="compare").json()
        self.assertEqual(values["section"], "values")
        self.assertEqual(values["values"], body["annotations"])
        # the live-shaped store has none and says so
        empty = self.get("annotations", tenant="demo").json()
        self.assertEqual(empty["annotations"], [])
        self.assertIn("no annotations", empty["reason"])

    def test_annotation_splits_before_after_and_clips_at_the_snapshot(self):
        annotation_id = self.annotation_id()
        body = self.compare(
            [{"name": "cycle", "aggs": ["count", "mean"]}],
            compare={"mode": "annotation", "id": annotation_id}, min_n=1,
        ).json()
        block = body["blocks"][0]
        self.assertEqual(body["compare"]["mode"], "annotation")
        self.assertLess(block["left"]["window"]["start"],
                        block["right"]["window"]["start"])
        self.assertEqual(block["left"]["window"]["end"],
                         "2026-02-20T00:00:00Z")
        self.assertEqual(block["right"]["window"]["start"],
                         "2026-02-20T00:00:00Z")
        self.assertEqual(block["right"]["window"]["end"],
                         body["as_of"])
        # symmetric sides, so the delta compares equal lengths
        self.assertEqual(
            _span(block["left"]["window"]), _span(block["right"]["window"]),
        )
        self.assertTrue(any("clipped at the snapshot" in caveat
                            for caveat in body["caveats"]))
        self.assertEqual(block["delta"]["n_left"], 1)
        self.assertEqual(block["delta"]["n_right"], 1)

    def test_annotation_forbids_a_window_and_requires_a_known_id(self):
        annotation_id = self.annotation_id()
        forbidden = self.compare(
            [{"name": "cycle"}], window={"days": 28},
            compare={"mode": "annotation", "id": annotation_id},
        ).json()
        self.assertEqual(forbidden["code"], "invalid_document")
        self.assertEqual(forbidden["path"], "window")
        unknown = self.compare(
            [{"name": "cycle"}],
            compare={"mode": "annotation", "id": "not-an-annotation"},
        ).json()
        self.assertEqual(unknown["code"], "invalid_document")
        self.assertEqual(unknown["path"], "compare.id")

    def test_the_live_store_has_no_annotations_so_this_mode_is_untestable(self):
        # this is the honest live-store case, pinned in a test: an empty
        # catalogue and a refusal rather than an invented before/after
        body = self.get("annotations", tenant="demo").json()
        self.assertEqual(body["total"], 0)
        reply = self.compare(
            [{"name": "review_wait"}],
            compare={"mode": "annotation", "id": "0"}, tenant="demo",
        )
        self.assertEqual(reply.status, 400)
        self.assertEqual(reply.json()["code"], "invalid_document")


def _span(window: dict) -> float:
    from datetime import datetime

    start = datetime.fromisoformat(window["start"].replace("Z", "+00:00"))
    end = datetime.fromisoformat(window["end"].replace("Z", "+00:00"))
    return (end - start).total_seconds()


# --------------------------------------------------------------------------- #
# budget and determinism
# --------------------------------------------------------------------------- #
class CompareBudgetTests(PointCompareCase):
    def test_endpoint_keeps_the_wire_cap(self):
        reply = self.compare(
            [{"name": "cycle", "aggs": ["count", "mean", "p50", "p85"]}],
            window={"days": 3650}, compare={"mode": "previous"},
            group_by=[{"dim": "person"}, {"dim": "state"}],
        )
        self.assertEqual(reply.status, 200)
        self.assertLessEqual(reply.json()["bytes"], 3584)
        self.assertLessEqual(len(reply.body), 3584)

    def test_trim_drops_a_group_from_both_sides_and_the_delta(self):
        envelope = {
            "ok": True, "shape": "compare", "group_by": ["person"],
            "truncated": False,
            "blocks": [{
                "metric": "review_wait", "shape": "compare",
                "left": {"rows_total": 40, "rows_returned": 40, "truncated": False,
                         "rows": [{"person": f"P-{i:02d}", "n": 5,
                                   "mean": 1.0} for i in range(40)]},
                "right": {"rows_total": 40, "rows_returned": 40, "truncated": False,
                          "rows": [{"person": f"P-{i:02d}", "n": 5,
                                    "mean": 2.0} for i in range(40)]},
                "delta": {"n_left": 1, "n_right": 1, "columns": [],
                          "rows": [{"person": f"P-{i:02d}", "n_left": 5,
                                    "n_right": 5, "delta_mean": 1.0}
                                   for i in range(40)]},
            }],
        }
        from server import query_layer

        query_layer.trim_to_budget(envelope, 600)
        block = envelope["blocks"][0]
        self.assertTrue(block["left"]["truncated"])
        self.assertTrue(block["right"]["truncated"])
        self.assertTrue(envelope["truncated"])
        self.assertEqual(len(block["left"]["rows"]), len(block["right"]["rows"]))
        self.assertEqual(len(block["left"]["rows"]),
                         len(block["delta"]["rows"]))
        self.assertLessEqual(query_layer.json_bytes(envelope), 600)

    def test_determinism_across_cache_and_cold_runs(self):
        document = {
            "shape": "compare",
            "metrics": [{"name": "cycle", "aggs": ["count", "mean"]}],
            "window": {"days": 3650},
            "compare": {"mode": "previous"},
            "group_by": [{"dim": "repo"}],
        }
        first = self.post(document, tenant="compare").json()
        app_module._query_result_cache.clear()
        second = self.post(document, tenant="compare").json()
        for payload in (first, second):
            for key in ("query_id", "server_ms", "bytes"):
                payload.pop(key, None)
        self.assertEqual(json.dumps(first, sort_keys=True),
                         json.dumps(second, sort_keys=True))


if __name__ == "__main__":
    unittest.main()
