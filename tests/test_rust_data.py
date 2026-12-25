"""The extension's data surface (event/holder/story/sprint/business hours).

These pin the queries the Python loaders would read instead of walking the
court/jira/calendar objects. They skip when the extension is not installed, and
take the tenant from the store file name so no slug is written here.

    python -m pytest tests/test_rust_data.py
"""

from __future__ import annotations

import importlib.util
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from analysis import calendar as workcal
from analysis import jira as jira_analysis
from analysis import rules
from server import app as app_module
from server import rust_compute

EXTENSION = rust_compute.available()


def _build_store():
    """The synthetic analysis fixture, without duplicating it here."""
    path = Path(__file__).with_name("test_analysis_cache.py")
    spec = importlib.util.spec_from_file_location("_analysis_cache_fixture", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.build_store


def micros(value):
    if value is None:
        return None
    return int(
        (value - datetime(1970, 1, 1)).total_seconds() * 1_000_000
        + value.microsecond
    )


@unittest.skipUnless(EXTENSION, "the msp_insights extension is not installed")
class RustDataSurfaceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name).resolve()
        cls.store = _build_store()(cls.dir / "fixture.duckdb")
        cls.tenant = cls.store.stem
        cls.patches = [
            mock.patch.object(app_module, "TENANTS_DIR", cls.dir),
            mock.patch.object(app_module, "DEFAULT_TENANT", ""),
            mock.patch.object(app_module, "LOG", False),
        ]
        for patch in cls.patches:
            patch.start()
        with app_module.store_conn(cls.store) as con:
            bundle = app_module._analysis_bundle(con, cls.tenant, cls.store)
            cls.court = bundle.court
            cls.data = bundle.jira(con)
        cls.calendar = workcal.load(
            tenant=cls.tenant,
            tenants_dir=cls.dir,
            config_path=app_module.CALENDAR_CONFIG,
        )
        cls.handle = rust_compute._handle(
            str(cls.store),
            cls.tenant,
            app_module.CALENDAR_CONFIG,
            cls.dir,
            app_module.REPO_ROOT,
        )
        cls.window = rules.window_for(cls.court, None, cls.data)
        cls.cohort = rules.cohort(cls.court, cls.window)

    @classmethod
    def tearDownClass(cls):
        for patch in reversed(cls.patches):
            patch.stop()
        cls.tmp.cleanup()

    def test_event_rows_match_the_court_events(self):
        columns = self.handle.event_rows(None)
        expected = []
        for index, state in enumerate(self.cohort):
            for event in state.events:
                attrs = event.get("attributes") or {}
                expected.append((
                    index, micros(event["_ts"]), event["activity"], event["actor"],
                    attrs.get("push_class"), attrs.get("cause"),
                    attrs.get("to_status"), attrs.get("from_status"),
                    attrs.get("change"), attrs.get("severity"),
                    attrs.get("result"), attrs.get("state"), attrs.get("points"),
                    attrs.get("sentinel"), bool(attrs.get("approvals_lost")),
                    event.get("thread_outcome"), event.get("comment_kind"),
                ))
        got = list(zip(*(
            columns[name] for name in (
                "pr", "ts", "activity", "actor", "push_class", "cause",
                "to_status", "from_status", "change", "severity", "result",
                "state", "points", "sentinel", "approvals_lost",
                "thread_outcome", "comment_kind",
            )
        )))
        self.assertEqual(len(got), sum(len(state.events) for state in self.cohort))
        self.assertEqual(got, expected)

    def test_holder_rows_match_holder_hours_and_the_person_sets(self):
        columns = self.handle.holder_rows(None)
        held = {}
        sets = {}
        for interval, person, hours in zip(
            columns["interval"], columns["person"], columns["hours"]
        ):
            held.setdefault(interval, {})[person] = hours
        for interval, kind, position, person in zip(
            columns["set_interval"], columns["set_kind"],
            columns["position"], columns["set_person"],
        ):
            sets.setdefault(interval, {}).setdefault(kind, []).append((position, person))
        index = 0
        for state in self.cohort:
            for interval in state.intervals:
                self.assertEqual(held.get(index, {}), dict(interval.holder_hours))
                for kind in ("roster", "pending_all", "approved"):
                    got = [person for _pos, person in sorted(
                        sets.get(index, {}).get(kind, [])
                    )]
                    self.assertEqual(got, list(getattr(interval, kind)))
                index += 1

    def test_story_and_sprint_rows_match_the_ticket_layer(self):
        stories = self.handle.story_rows(None)
        self.assertEqual(
            stories["object_id"], [story.object_id for story in self.data.stories]
        )
        self.assertEqual(
            stories["key"], [story.key for story in self.data.stories]
        )
        self.assertEqual(
            stories["points"], [story.points for story in self.data.stories]
        )
        self.assertEqual(
            stories["epic"], [story.epic_key for story in self.data.stories]
        )
        self.assertEqual(
            stories["assignee"], [story.assignee for story in self.data.stories]
        )
        # one story's events, in the story's order
        story = self.data.stories[0]
        want = [
            (micros(event["_ts"]), event["activity"], event["actor"],
             (event.get("attributes") or {}).get("to_status"),
             (event.get("attributes") or {}).get("from_status"),
             (event.get("attributes") or {}).get("points"),
             (event.get("attributes") or {}).get("change"),
             jira_analysis.event_sprint_id(event))
            for event in story.events
        ]
        got = [
            (ts, activity, actor, to_status, from_status, points, change,
             sprint_id)
            for story_index, ts, activity, actor, to_status, from_status, points,
                change, sprint_id in zip(
                stories["event_story"], stories["event_ts"],
                stories["event_activity"], stories["event_actor"],
                stories["event_to_status"], stories["event_from_status"],
                stories["event_points"], stories["event_change"],
                stories["event_sprint_id"],
            )
            if story_index == 0
        ]
        self.assertEqual(got, want)
        # the story -> PR join, in the story's PR order
        joined = {}
        for story_index, pr_object in zip(
            stories["story_pr"], stories["story_pr_object"]
        ):
            joined.setdefault(story_index, []).append(pr_object)
        for index, story in enumerate(self.data.stories):
            self.assertEqual(
                joined.get(index, []),
                [state.pr["object_id"] for state in story.prs],
            )
        # sprints, by object id
        sprints = self.handle.sprint_rows()
        got_sprints = dict(zip(sprints["object_id"], sprints["state"]))
        self.assertEqual(
            got_sprints,
            {item["object_id"]: item["state"] for item in self.data.sprints.values()},
        )

    def test_business_hours_match_the_calendar(self):
        base = self.calendar.business_hours
        spans = [
            (datetime(2026, 1, 5, 9, 0), datetime(2026, 1, 5, 17, 0)),
            (datetime(2026, 3, 27, 12, 0), datetime(2026, 3, 31, 12, 0)),
            (datetime(2026, 10, 23, 12, 0), datetime(2026, 10, 27, 12, 0)),
            (datetime(2026, 1, 5, 9, 0), datetime(2026, 1, 5, 9, 0)),
        ]
        for start, end in spans:
            want = base(None, start, end)
            got = self.handle.business_hours(micros(start), micros(end))
            self.assertAlmostEqual(got, want, places=9)
            for person in self.calendar.vacations:
                self.assertAlmostEqual(
                    self.handle.business_hours(micros(start), micros(end), person),
                    base(person, start, end),
                    places=9,
                )
