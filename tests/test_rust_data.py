"""The extension's data surface (event/holder rows, business hours).

These pin the queries the Python views read instead of walking the court and
calendar objects. The story/sprint column queries were deleted with their dead
surface (docs/port-review.md §6.7); the ticket layer's live shape is
`jira_adapter`, covered by `tests/test_rust_tickets.py`. They skip when the
extension is not installed, and take the tenant from the store file name so no
slug is written here.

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
from analysis import rules
from server import app as app_module
from server import rust_compute
from tests.support import reference

EXTENSION = rust_compute.available()


def _build_store():
    from tests.support.store_fixture import build_store
    return build_store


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
        with app_module.store_conn(cls.store) as con:
            inputs = reference.build(con, paths=cls.paths)
            cls.court = inputs.court
            cls.data = inputs.jira
        cls.calendar = workcal.load(
            tenant=cls.tenant,
            tenants_dir=cls.paths.data_dir,
            config_path=cls.paths.calendar,
        )
        cls.handle = rust_compute._handle(str(cls.store), cls.tenant, cls.paths)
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

    def test_the_one_column_schema_matches_the_dicts_and_python_readers(self):
        import msp_insights
        import re

        schema = msp_insights.column_schema()
        self.assertEqual(
            list(schema),
            ["pr", "interval", "event", "holder", "thread", "open_thread", "jira"],
        )
        self.assertEqual(list(self.handle.pr_rows(None, True).keys()), schema["pr"])
        self.assertEqual(list(self.handle.interval_rows(None).keys()), schema["interval"])
        self.assertEqual(list(self.handle.event_rows(None).keys()), schema["event"])
        self.assertEqual(list(self.handle.holder_rows(None).keys()), schema["holder"])
        self.assertEqual(list(self.handle.thread_rows().keys()), schema["thread"])
        self.assertEqual(
            list(self.handle.open_thread_rows().keys()), schema["open_thread"]
        )
        self.assertEqual(list(self.handle.jira_adapter().keys()), schema["jira"])
        self.assertEqual(list(self.handle.jira_adapter(False).keys()), schema["jira"])
        # Every column the Python readers name is declared in the one table.
        known = {key for keys in schema.values() for key in keys}
        for source in (
            "server/rust_court.py",
            "server/rust_jira.py",
            "server/rust_tickets.py",
        ):
            text = (app_module.REPO_ROOT / source).read_text()
            for name in re.findall(r'columns\[["\']([a-z0-9_]+)["\']\]', text):
                self.assertIn(name, known, f"{source}: {name}")
            for suffix in re.findall(
                r'columns\[f"\{prefix\}_event_([a-z]+)"\]', text
            ):
                self.assertIn(f"story_event_{suffix}", schema["jira"])
                self.assertIn(f"epic_event_{suffix}", schema["jira"])
            self.assertIn("story_object_id", schema["jira"])
            self.assertIn("epic_object_id", schema["jira"])
        for name in (
            "push_class", "cause", "to_status", "from_status", "change",
            "severity", "result", "state", "points", "sentinel",
            "thread_outcome", "comment_kind", "approvals_lost",
        ):
            self.assertIn(name, schema["event"])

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
