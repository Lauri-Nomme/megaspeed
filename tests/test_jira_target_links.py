"""prd/86 (target window + owner split) and prd/87 (issue links): ingest and exposure.

Two layers, both fixture-only (there is no live Jira in this unit; the first real
scrape is Monday, so every rule here has to be provable without a network):

* the **reducer** -- a Jira payload -> ``target_start`` / ``target_end`` (each with
  the field that supplied it), ``assignee`` / ``reporter`` / ``owner_kind`` and
  ``links_out`` / ``links_in``, with ``target_changed`` and one canonical
  ``link_added`` / ``link_removed`` pair per dependency;
* the **store and API** -- ``--verify`` accepts the new attributes (rejects a
  tampered one, and reports a target start after its end), the attributes agree
  with the events, and ``/api/ticket`` exposes the fields -- while a store
  written before this change still verifies and still returns today's payload,
  because the fields are *optional*.

The probed live shapes are exercised too (prd/86 §8c, prd/87 §Probed): the target
window lives in ``customfield_17803`` / ``customfield_17802`` on stories **and**
epics, and the site's ``Depend`` link type is oriented **opposite** to ``Blocks``.

    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import copy
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from analysis import ballcourt, jira, tickets
from ingest import jira_fixtures, taxonomy
from ingest.config import (
    Config,
    parse_field_list,
    parse_link_classes,
)
from ingest.importer import import_bundle
from ingest.jira_pipeline import (
    MAX_LINKS,
    JiraReducer,
    JiraStats,
    link_class,
    target_value,
)
from ingest.pseudonym import IdentityTable
from ingest.scrape_jira import field_ids, scrape
from ingest.store import (
    connect,
    ensure_schema,
    link_agreement_problems,
    verify,
    write_events,
    write_objects,
    write_run,
)
from ingest.transport import FixtureJiraTransport
from tests.support import court_fixture

UTC = timezone.utc
T0 = datetime(2026, 8, 17, 9, 0, tzinfo=UTC)
AS_OF = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)

REPORTER = {"name": "lauri.nomme", "displayName": "Lauri Nomme"}
DEV = {"name": "mari.tamm", "displayName": "Mari Tamm"}
LIISA = {"name": "liisa.rand", "displayName": "Liisa Rand"}

#: The probed site's target-window fields (prd/86 §8c).
END_FIELD = "customfield_17803"
START_FIELD = "customfield_17802"


# --------------------------------------------------------------------------- #
# payload helpers (the shapes the real REST API returns)
# --------------------------------------------------------------------------- #
def _ts(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%S.000+0000")


def _item(field, from_string=None, to_string=None, from_id=None, to_id=None,
          field_id=None) -> dict:
    item = {
        "field": field,
        "from": from_id,
        "fromString": from_string,
        "to": to_id,
        "toString": to_string,
    }
    if field_id is not None:
        item["fieldId"] = field_id
    return item


def _history(hid, when, items, author=REPORTER) -> dict:
    return {"id": str(hid), "created": _ts(when), "author": author, "items": items}


def _link(type_name, type_id, other, *, outward=True, inward_text="is blocked by",
          outward_text="blocks") -> dict:
    return {
        "type": {
            "id": str(type_id),
            "name": type_name,
            "inward": inward_text,
            "outward": outward_text,
        },
        "outwardIssue" if outward else "inwardIssue": {"key": other},
    }


def _issue(key="DEL-100", *, itype="Story", due=None, extra=None, links=None,
           histories=None, assignee=DEV, updated=T0, epic="DEL-1",
           created=T0) -> dict:
    fields = {
        "summary": "Add login form validation",
        "description": "zzcanary description",
        "issuetype": {"name": itype},
        "status": {"id": "10000", "name": "To Do"},
        "resolution": None,
        "resolutiondate": None,
        "assignee": assignee,
        "reporter": REPORTER,
        "creator": REPORTER,
        "created": _ts(created),
        "updated": _ts(updated),
        "duedate": due,
        "issuelinks": list(links or []),
        "customfield_10100": epic,
        "customfield_10106": None,
        "worklog": {"total": 0, "worklogs": []},
    }
    fields.update(extra or {})
    return {
        "key": key,
        "fields": fields,
        "changelog": {"histories": list(histories or [])},
    }


def _config(root: Path, **overrides) -> Config:
    base = dict(
        db_path=root / "store.duckdb",
        identity_path=root / "identity.json",
        ticket_regex=r"\b[A-Z]+-\d+\b",
        key_shape=r"^[A-Z][A-Z0-9_]{0,9}-\d{1,6}$",
        repos=[],
        ticket_projects=("DEL",),
    )
    base.update(overrides)
    return Config(**base)


def _attributes(stats, object_id) -> dict:
    return next(o for o in stats.objects if o["object_id"] == object_id)["attributes"]


def _activities(stats, activity) -> list[dict]:
    return [e for e in stats.events if e["activity"] == activity]


class ReducerCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cfg = _config(self.root)
        self.ident = IdentityTable(self.root / "identity.json")
        self.reducer = self.reducer_for()
        self.stats = JiraStats()

    def tearDown(self):
        self.tmp.cleanup()

    def reducer_for(self, **kwargs) -> JiraReducer:
        return JiraReducer(
            self.cfg,
            self.ident,
            AS_OF,
            epic_link_field="customfield_10100",
            story_points_field="customfield_10106",
            **kwargs,
        )

    def reduce(self, *issues, reducer=None, stats=None):
        reducer = reducer or self.reducer
        stats = stats if stats is not None else self.stats
        reducer.prime(list(issues), [])
        for issue in issues:
            reducer.reduce_issue(issue, project="DEL", memberships={}, stats=stats)
        return stats


# --------------------------------------------------------------------------- #
# prd/86: the target window (start and end are independent)
# --------------------------------------------------------------------------- #
class TargetWindowTests(ReducerCase):
    def probe_reducer(self, **kwargs) -> JiraReducer:
        """The probed site's config: a custom start and a custom-then-portable end."""
        return self.reducer_for(
            target_end_fields=(END_FIELD, "duedate"),
            target_start_fields=(START_FIELD,),
            **kwargs,
        )

    def test_a_story_and_an_epic_carry_the_same_target_window(self):
        extra = {END_FIELD: "2026-12-14", START_FIELD: "2026-09-18"}
        stats = self.reduce(
            _issue("DEL-100", extra=extra),
            _issue("DEL-1", itype="Epic", epic=None, extra=extra),
            reducer=self.probe_reducer(), stats=JiraStats(),
        )
        story = _attributes(stats, "STORY:DEL-100")
        epic = _attributes(stats, "EPIC:DEL-1")
        for attributes in (story, epic):
            self.assertEqual(attributes["target_start"], "2026-09-18")
            self.assertEqual(attributes["target_end"], "2026-12-14")
            self.assertEqual(attributes["target_start_field"], START_FIELD)
            self.assertEqual(attributes["target_end_field"], END_FIELD)
            self.assertRegex(attributes["target_end"], taxonomy.DATE_TOKEN)
            taxonomy.check_object_attributes(attributes)
        self.assertEqual(
            {k: v for k, v in story.items() if k.startswith("target")},
            {k: v for k, v in epic.items() if k.startswith("target")},
        )

    def test_each_end_is_independent(self):
        reducer = self.probe_reducer()
        # start only: a plan that has a start and no end yet
        stats = JiraStats()
        self.reduce(_issue("DEL-100", extra={START_FIELD: "2026-09-18"}),
                    reducer=reducer, stats=stats)
        attributes = _attributes(stats, "STORY:DEL-100")
        self.assertEqual(attributes["target_start"], "2026-09-18")
        self.assertNotIn("target_end", attributes)
        self.assertNotIn("target_end_field", attributes)
        # end only
        stats = JiraStats()
        self.reduce(_issue("DEL-101", extra={END_FIELD: "2026-12-14"}),
                    reducer=reducer, stats=stats)
        attributes = _attributes(stats, "STORY:DEL-101")
        self.assertEqual(attributes["target_end"], "2026-12-14")
        self.assertNotIn("target_start", attributes)
        self.assertNotIn("target_start_field", attributes)
        # neither: the attributes are absent, never null or ""
        stats = JiraStats()
        self.reduce(_issue("DEL-102"), reducer=reducer, stats=stats)
        attributes = _attributes(stats, "STORY:DEL-102")
        for absent in ("target_start", "target_end",
                       "target_start_field", "target_end_field"):
            self.assertNotIn(absent, attributes)
        taxonomy.check_object_attributes(attributes)

    def test_a_malformed_target_is_dropped_and_counted(self):
        stats = self.reduce(
            _issue("DEL-100", extra={END_FIELD: "end of next sprint",
                                     START_FIELD: "2026-09-18"}),
            _issue("DEL-1", itype="Epic", epic=None,
                   extra={END_FIELD: "2026-12-14", START_FIELD: "soon"}),
            reducer=self.probe_reducer(), stats=JiraStats(),
        )
        story = _attributes(stats, "STORY:DEL-100")
        self.assertNotIn("target_end", story)
        self.assertEqual(story["target_start"], "2026-09-18")
        epic = _attributes(stats, "EPIC:DEL-1")
        self.assertEqual(epic["target_end"], "2026-12-14")
        self.assertNotIn("target_start", epic)
        self.assertEqual(stats.target_dropped, 2)

    def test_the_field_list_takes_the_first_non_empty_value(self):
        reducer = self.probe_reducer()
        # both present: the first entry wins and names itself
        stats = JiraStats()
        self.reduce(
            _issue("DEL-100", due="2026-12-01", extra={END_FIELD: "2026-12-14"}),
            reducer=reducer, stats=stats,
        )
        attributes = _attributes(stats, "STORY:DEL-100")
        self.assertEqual(attributes["target_end"], "2026-12-14")
        self.assertEqual(attributes["target_end_field"], END_FIELD)
        # a null first entry falls through to the portable `duedate`
        stats = JiraStats()
        self.reduce(_issue("DEL-101", due="2026-12-01", extra={END_FIELD: None}),
                    reducer=reducer, stats=stats)
        attributes = _attributes(stats, "STORY:DEL-101")
        self.assertEqual(attributes["target_end"], "2026-12-01")
        self.assertEqual(attributes["target_end_field"], "duedate")
        # both null: neither attribute exists
        stats = JiraStats()
        self.reduce(_issue("DEL-102", extra={END_FIELD: None}),
                    reducer=reducer, stats=stats)
        attributes = _attributes(stats, "STORY:DEL-102")
        self.assertNotIn("target_end", attributes)
        self.assertNotIn("target_end_field", attributes)
        self.assertEqual(stats.target_dropped, 0)

    def test_a_malformed_first_field_does_not_hide_the_portable_fallback(self):
        stats = self.reduce(
            _issue("DEL-100", due="2026-12-01", extra={END_FIELD: "as agreed in the meeting"}),
            reducer=self.probe_reducer(), stats=JiraStats(),
        )
        attributes = _attributes(stats, "STORY:DEL-100")
        self.assertEqual(attributes["target_end"], "2026-12-01")
        self.assertEqual(attributes["target_end_field"], "duedate")
        self.assertEqual(stats.target_dropped, 1)
        self.assertNotIn("as agreed in the meeting", repr(stats.events))

    def test_a_target_without_a_configured_start_field_reads_nothing(self):
        # the portable default has no standard start field: duedate is the end,
        # and nothing else is invented
        stats = self.reduce(_issue("DEL-100", due="2026-12-01"))
        attributes = _attributes(stats, "STORY:DEL-100")
        self.assertEqual(attributes["target_end"], "2026-12-01")
        self.assertEqual(attributes["target_end_field"], "duedate")
        self.assertNotIn("target_start", attributes)

    def test_target_value_is_iso_only(self):
        self.assertEqual(target_value("2026-12-01"), ("2026-12-01", False))
        self.assertEqual(target_value("2026-12-01T10:00:00"), (None, True))
        self.assertEqual(target_value("2026-9-1"), (None, True))
        self.assertEqual(target_value("tomorrow"), (None, True))
        self.assertEqual(target_value(None), (None, False))
        self.assertEqual(target_value(""), (None, False))


class TargetChangeTests(ReducerCase):
    def test_a_target_change_for_each_end_is_one_target_changed(self):
        histories = [
            _history(1, T0 + timedelta(days=2), [
                _item("duedate", None, "2026-12-01"),
            ]),
            _history(2, T0 + timedelta(days=3), [
                _item("Target start", None, "2026-11-01", field_id=START_FIELD),
            ]),
            _history(3, T0 + timedelta(days=5), [
                _item("Target end", "2026-12-01", "2026-12-08", field_id=END_FIELD),
            ]),
            _history(4, T0 + timedelta(days=9), [
                _item("Target end", "2026-12-08", None, field_id=END_FIELD),
            ]),
        ]
        stats = self.reduce(
            _issue("DEL-100", due="2026-12-08", histories=histories),
            reducer=self.reducer_for(
                target_end_fields=(END_FIELD, "duedate"),
                target_start_fields=(START_FIELD,),
            ),
            stats=JiraStats(),
        )
        changes = _activities(stats, "target_changed")
        self.assertEqual(
            [e["event_key"] for e in changes],
            [
                "DEL-100:changelog:1:end:0",
                "DEL-100:changelog:2:start:0",
                "DEL-100:changelog:3:end:0",
                "DEL-100:changelog:4:end:0",
            ],
        )
        self.assertEqual(
            [(e["attributes"]["field"], e["attributes"]["from"], e["attributes"]["to"])
             for e in changes],
            [
                ("end", None, "2026-12-01"),
                ("start", None, "2026-11-01"),
                ("end", "2026-12-01", "2026-12-08"),
                ("end", "2026-12-08", None),      # a cleared target is a fact
            ],
        )
        for event in changes:
            taxonomy.check_attributes(event["attributes"])

    def test_a_non_iso_target_change_is_dropped_and_counted(self):
        histories = [
            _history(1, T0 + timedelta(days=2), [
                _item("Target end", None, "when it is ready", field_id=END_FIELD),
            ]),
        ]
        stats = self.reduce(
            _issue(histories=histories),
            reducer=self.reducer_for(target_end_fields=(END_FIELD, "duedate")),
            stats=JiraStats(),
        )
        self.assertEqual(_activities(stats, "target_changed"), [])
        self.assertEqual(stats.target_dropped, 1)
        self.assertNotIn("when it is ready", repr(stats.events))

    def test_the_epic_walks_the_same_target_change(self):
        histories = [
            _history(7, T0 + timedelta(days=2), [
                _item("Target end", None, "2026-12-14", field_id=END_FIELD),
            ]),
        ]
        stats = self.reduce(
            _issue("DEL-1", itype="Epic", epic=None, histories=histories),
            reducer=self.reducer_for(target_end_fields=(END_FIELD,)),
            stats=JiraStats(),
        )
        self.assertEqual(
            [e["event_key"] for e in _activities(stats, "target_changed")],
            ["DEL-1:changelog:7:end:0"],
        )


# --------------------------------------------------------------------------- #
# prd/86: assignee vs reporter
# --------------------------------------------------------------------------- #
class OwnerTests(ReducerCase):
    def test_an_assigned_ticket_keeps_both_pseudonyms(self):
        self.reduce(_issue("DEL-100"))
        attributes = _attributes(self.stats, "STORY:DEL-100")
        self.assertEqual(attributes["assignee"], "MaTa")
        self.assertEqual(attributes["reporter"], "LaNo")
        self.assertEqual(attributes["owner_kind"], "assignee")
        story = next(o for o in self.stats.objects if o["object_type"] == "STORY")
        self.assertEqual(story["actor"], "MaTa")
        taxonomy.check_object_attributes(attributes)

    def test_an_unassigned_ticket_says_reporter_and_keeps_todays_actor(self):
        self.reduce(_issue("DEL-100", assignee=None))
        attributes = _attributes(self.stats, "STORY:DEL-100")
        self.assertNotIn("assignee", attributes)
        self.assertEqual(attributes["reporter"], "LaNo")
        self.assertEqual(attributes["owner_kind"], "reporter")
        story = next(o for o in self.stats.objects if o["object_type"] == "STORY")
        # ``actor`` is unchanged: assignee or reporter, so every metric still
        # keys on the same person. ``owner_kind`` is what makes it honest.
        self.assertEqual(story["actor"], "LaNo")

    def test_the_epic_and_the_story_have_the_same_identity_shape(self):
        self.reduce(
            _issue("DEL-100", assignee=LIISA),
            _issue("DEL-1", itype="Epic", assignee=None, epic=None),
        )
        story = _attributes(self.stats, "STORY:DEL-100")
        epic = _attributes(self.stats, "EPIC:DEL-1")
        self.assertEqual(
            {k: story[k] for k in ("assignee", "reporter", "owner_kind")},
            {"assignee": "LiRa", "reporter": "LaNo", "owner_kind": "assignee"},
        )
        self.assertEqual(
            {k: epic[k] for k in ("reporter", "owner_kind")},
            {"reporter": "LaNo", "owner_kind": "reporter"},
        )
        self.assertNotIn("assignee", epic)


# --------------------------------------------------------------------------- #
# prd/87: issue links
# --------------------------------------------------------------------------- #
class InferredLinkStampTests(ReducerCase):
    """A link exists only once *both* tickets exist.

    The inferred ``link_added`` (a link present in the current state with no
    changelog item) used to be stamped at the earlier of the two creation
    instants, so it could precede the creation of the ticket it hangs on. The
    analysis then had to clamp a boundary that never should have been inverted.
    """

    def test_an_inferred_link_is_stamped_when_both_ends_exist(self):
        early = _issue("DEL-800", created=T0)
        late = _issue(
            "DEL-900", created=T0 + timedelta(days=30),
            links=[_link("Blocks", 10400, "DEL-800")],
        )
        stats = self.reduce(early, late)
        added = _activities(stats, "link_added")
        self.assertEqual(len(added), 1)
        self.assertEqual(added[0]["ts"], (T0 + timedelta(days=30)).replace(tzinfo=None))
        # the invariant, stated directly: no event precedes its object
        self.assertGreaterEqual(added[0]["ts"], (T0 + timedelta(days=30)).replace(tzinfo=None))

    def test_a_link_between_two_old_tickets_keeps_the_earliest_possible(self):
        # both ends already exist at T0: the link can be at T0 (and no earlier)
        a = _issue("DEL-800", created=T0)
        b = _issue("DEL-900", created=T0, links=[_link("Blocks", 10400, "DEL-800")])
        stats = self.reduce(a, b)
        self.assertEqual(_activities(stats, "link_added")[0]["ts"], T0.replace(tzinfo=None))


class LinkTests(ReducerCase):
    def test_an_outward_blocks_link_is_stored_and_has_one_event(self):
        stats = self.reduce(
            _issue("DEL-100", links=[_link("Blocks", 10000, "DEL-101")])
        )
        attributes = _attributes(stats, "STORY:DEL-100")
        self.assertEqual(
            attributes["links_out"],
            [{"class": "blocks", "type": "Blocks", "type_id": 10000, "other": "DEL-101"}],
        )
        self.assertNotIn("links_in", attributes)
        taxonomy.check_object_attributes(attributes)
        added = _activities(stats, "link_added")
        self.assertEqual(len(added), 1)
        self.assertEqual(added[0]["event_key"], "DEL-100:DEL-100:DEL-101:link:10000")
        self.assertEqual(
            added[0]["attributes"],
            {
                "actor_kind": "bot",
                "link_class": "blocks",
                "link_type": "Blocks",
                "link_type_id": 10000,
                "direction": "out",
                "other_key": "DEL-101",
            },
        )

    def test_the_inverse_link_dedupes_and_materialises_both_sides(self):
        stats = self.reduce(
            _issue("DEL-100", links=[_link("Blocks", 10000, "DEL-101")]),
            _issue("DEL-101", links=[_link("Blocks", 10000, "DEL-100", outward=False)]),
        )
        self.assertEqual(
            _attributes(stats, "STORY:DEL-100")["links_out"],
            [{"class": "blocks", "type": "Blocks", "type_id": 10000, "other": "DEL-101"}],
        )
        self.assertEqual(
            _attributes(stats, "STORY:DEL-101")["links_in"],
            [{"class": "blocked_by", "type": "Blocks", "type_id": 10000, "other": "DEL-100"}],
        )
        # one canonical pair, not one per issue
        added = _activities(stats, "link_added")
        self.assertEqual([e["event_key"] for e in added], ["DEL-100:DEL-100:DEL-101:link:10000"])
        event_objects = {oid for key, _t, oid in stats.relations if key == added[0]["event_key"]}
        self.assertEqual(event_objects, {"STORY:DEL-100", "STORY:DEL-101"})

    def test_both_sides_materialise_even_when_only_one_reports_the_link(self):
        # Jira normally reports both ends, but the attributes must not depend on
        # that: the reducer writes the inverse at write time (prd/87 performance).
        stats = self.reduce(
            _issue("DEL-100", links=[_link("Blocks", 10000, "DEL-101")]),
            _issue("DEL-101"),
        )
        self.assertEqual(
            _attributes(stats, "STORY:DEL-101")["links_in"],
            [{"class": "blocked_by", "type": "Blocks", "type_id": 10000, "other": "DEL-100"}],
        )
        self.assertEqual(len(_activities(stats, "link_added")), 1)

    def test_a_custom_unmapped_type_stays_other_with_its_exact_name(self):
        stats = self.reduce(
            _issue("DEL-100", links=[_link("Depends on", 10099, "DEL-101",
                                           outward_text="depends on",
                                           inward_text="is depended on by")])
        )
        self.assertEqual(
            _attributes(stats, "STORY:DEL-100")["links_out"],
            [{"class": "other", "type": "Depends on", "type_id": 10099, "other": "DEL-101"}],
        )
        # configuration can map it; the exact name and id still travel
        reducer = self.reducer_for(link_classes={"depends on": ("blocks", "blocked_by")})
        stats = self.reduce(
            _issue("DEL-100", links=[_link("Depends on", 10099, "DEL-101",
                                           outward_text="depends on",
                                           inward_text="is depended on by")]),
            reducer=reducer, stats=JiraStats(),
        )
        self.assertEqual(
            _attributes(stats, "STORY:DEL-100")["links_out"][0]["class"], "blocks"
        )
        self.assertEqual(
            _activities(stats, "link_added")[0]["attributes"]["link_class"], "blocks"
        )

    def test_link_class_is_per_type_and_per_direction(self):
        self.assertEqual(link_class("Blocks", None, "out"), "blocks")
        self.assertEqual(link_class("Blocks", None, "in"), "blocked_by")
        self.assertEqual(link_class("Relations", None, "out"), "relates")
        self.assertEqual(link_class("Relations", None, "in"), "relates")
        self.assertEqual(link_class("Duplicates", None, "out"), "duplicates")
        self.assertEqual(link_class("Cloners", None, "in"), "clones")
        # an unmapped type is `other` on both sides -- never a guessed dependency
        self.assertEqual(link_class("Depend", None, "out"), "other")
        self.assertEqual(link_class("Something", None, "in"), "other")

    def test_a_depend_outward_link_means_the_other_ticket_blocks_the_subject(self):
        """The site's `Depend` is oriented *opposite* to `Blocks` (prd/87 §Probed).

        ``DEMO-54265 --Depend outward--> DEMO-53025`` reads "54265 depends on
        53025", so **DEMO-53025 blocks DEMO-54265**: the subject's ``links_out``
        entry is ``blocked_by`` and the other end's ``links_in`` entry is the
        inverse, ``blocks``. Mapping ``Depend`` like ``Blocks`` (outward =
        ``blocks``) would make the dependent ticket look like the blocker -- a
        dependency graph pointing the wrong way.
        """
        reducer = self.reducer_for(
            link_classes={"depend": ("blocked_by", "blocks"),
                          "relations": ("relates", "relates")}
        )
        stats = self.reduce(
            _issue("DEMO-54265", links=[_link("Depend", 10040, "DEMO-53025",
                                              outward_text="depends on",
                                              inward_text="is prerequisite for")]),
            _issue("DEMO-53025", links=[_link("Depend", 10040, "DEMO-54265",
                                              outward=False,
                                              outward_text="depends on",
                                              inward_text="is prerequisite for")]),
            reducer=reducer, stats=JiraStats(),
        )
        self.assertEqual(
            _attributes(stats, "STORY:DEMO-54265")["links_out"],
            [{"class": "blocked_by", "type": "Depend", "type_id": 10040,
              "other": "DEMO-53025"}],
        )
        self.assertEqual(
            _attributes(stats, "STORY:DEMO-53025")["links_in"],
            [{"class": "blocks", "type": "Depend", "type_id": 10040,
              "other": "DEMO-54265"}],
        )
        # the derived edge is "DEMO-53025 blocks DEMO-54265"
        self.assertEqual(len(_activities(stats, "link_added")), 1)

    def test_the_site_relations_link_is_relates_in_both_directions(self):
        reducer = self.reducer_for(link_classes={"relations": ("relates", "relates")})
        stats = self.reduce(
            _issue("DEMO-54265", links=[_link("Relations", 10021, "DEMO-53025",
                                              outward_text="relates to",
                                              inward_text="relates to")]),
            reducer=reducer, stats=JiraStats(),
        )
        self.assertEqual(
            _attributes(stats, "STORY:DEMO-54265")["links_out"],
            [{"class": "relates", "type": "Relations", "type_id": 10021,
              "other": "DEMO-53025"}],
        )

    def test_a_ticket_caps_at_two_hundred_links_and_counts_the_rest(self):
        links = [_link("Relates", 10001, f"DEL-{900 + i}") for i in range(MAX_LINKS + 1)]
        stats = self.reduce(_issue("DEL-100", links=links))
        attributes = _attributes(stats, "STORY:DEL-100")
        self.assertEqual(len(attributes["links_out"]), MAX_LINKS)
        self.assertEqual(stats.links_dropped, 1)
        self.assertEqual(len(_activities(stats, "link_added")), MAX_LINKS)

    def test_a_link_outside_the_scope_is_stored_but_creates_no_object(self):
        stats = self.reduce(
            _issue("DEL-100", links=[_link("Blocks", 10000, "DEL-999")])
        )
        self.assertEqual(
            _attributes(stats, "STORY:DEL-100")["links_out"],
            [{"class": "blocks", "type": "Blocks", "type_id": 10000, "other": "DEL-999"}],
        )
        self.assertEqual([o["object_id"] for o in stats.objects], ["STORY:DEL-100"])
        self.assertNotIn("STORY:DEL-999", {oid for _k, _t, oid in stats.relations})

    def test_a_link_changelog_item_is_added_then_removed(self):
        histories = [
            _history(1, T0 + timedelta(days=1), [
                _item("Link", None, "This issue blocks DEL-103", None, "10001"),
            ]),
            _history(2, T0 + timedelta(days=3), [
                _item("Link", "This issue blocks DEL-103", None, "10001", None),
            ]),
        ]
        stats = self.reduce(
            _issue(
                "DEL-100",
                links=[_link("Blocks", 10000, "DEL-101")],  # the site's link type
                histories=histories,
            )
        )
        added = [e for e in _activities(stats, "link_added")
                 if ":changelog:" in e["event_key"]]
        removed = _activities(stats, "link_removed")
        self.assertEqual([e["event_key"] for e in added], ["DEL-100:changelog:1:link:0"])
        self.assertEqual([e["event_key"] for e in removed], ["DEL-100:changelog:2:link:0"])
        self.assertEqual(added[0]["attributes"]["other_key"], "DEL-103")
        self.assertEqual(added[0]["attributes"]["link_type"], "Blocks")
        self.assertEqual(added[0]["attributes"]["link_class"], "blocks")
        for event in added + removed:
            taxonomy.check_attributes(event["attributes"])

    def test_an_unresolvable_link_item_is_counted_not_stored(self):
        histories = [
            _history(1, T0 + timedelta(days=1), [
                _item("Link", None, "This issue relates to the vendor ticket"),
            ]),
        ]
        stats = self.reduce(_issue(histories=histories))
        self.assertEqual(_activities(stats, "link_added"), [])
        self.assertEqual(stats.links_unresolved, 1)

    def test_the_epic_carries_links_too(self):
        stats = self.reduce(
            _issue("DEL-1", itype="Epic", epic=None,
                   links=[_link("Blocks", 10000, "DEL-100", outward=False)])
        )
        self.assertEqual(
            _attributes(stats, "EPIC:DEL-1")["links_in"],
            [{"class": "blocked_by", "type": "Blocks", "type_id": 10000, "other": "DEL-100"}],
        )
        self.assertEqual(len(_activities(stats, "link_added")), 1)


# --------------------------------------------------------------------------- #
# store: idempotency and the verify gate
# --------------------------------------------------------------------------- #
def _write_reduced(con, stats: JiraStats, *, run_id: str, source="jira-fixture"):
    """Write a reducer's rows, dropping relations to objects it did not emit."""
    emitted = {o["object_id"] for o in stats.objects}
    relations = [row for row in stats.relations if row[2] in emitted]
    inserted, updated = write_events(con, stats.events, relations)
    write_objects(con, stats.objects)
    write_run(con, {
        "run_id": run_id,
        "source": source,
        "as_of": AS_OF,
        "source_watermark": AS_OF,
        "classifier_version": taxonomy.CLASSIFIER_VERSION,
        "prs_seen": 0,
        "prs_kept": 0,
        "prs_dropped": 0,
        "events_written": len(stats.events),
        "events_skipped": 0,
        "issues_seen": stats.issues_seen,
        "issues_kept": stats.issues_kept,
        "issues_skipped": stats.issues_skipped,
    })
    return inserted, updated


class StoreCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cfg = _config(self.root)
        self.ident = IdentityTable(self.root / "identity.json")
        self.con = connect(self.root / "store.duckdb")
        ensure_schema(self.con)

    def tearDown(self):
        self.con.close()
        self.tmp.cleanup()

    def reducer(self, **kwargs) -> JiraReducer:
        return JiraReducer(self.cfg, self.ident, AS_OF, **kwargs)

    def reduce(self, stats, *issues, reducer=None):
        reducer = reducer or self.reducer()
        reducer.prime(list(issues), [])
        for issue in issues:
            reducer.reduce_issue(issue, project="DEL", memberships={}, stats=stats)
        return stats


class IdempotencyTests(StoreCase):
    def test_a_re_run_writes_no_target_or_link_event(self):
        histories = [
            _history(1, T0 + timedelta(days=2), [
                _item("duedate", None, "2026-12-01"),
            ]),
            _history(2, T0 + timedelta(days=3), [
                _item("Target start", None, "2026-11-01", field_id=START_FIELD),
            ]),
        ]
        issues = [
            _issue("DEL-100", due="2026-12-01", histories=histories,
                   extra={START_FIELD: "2026-11-01"},
                   links=[_link("Blocks", 10000, "DEL-101")]),
            _issue("DEL-101", links=[_link("Blocks", 10000, "DEL-100", outward=False)]),
        ]
        kwargs = dict(target_start_fields=(START_FIELD,))
        first = self.reduce(JiraStats(), *issues, reducer=self.reducer(**kwargs))
        second = self.reduce(JiraStats(), *issues, reducer=self.reducer(**kwargs))
        self.assertEqual(len(_activities(first, "target_changed")), 2)
        self.assertTrue(_activities(first, "link_added"))
        # identical natural keys and identical payloads on the second run
        self.assertEqual(first.events, second.events)
        _write_reduced(self.con, first, run_id="first")
        inserted, updated = _write_reduced(self.con, second, run_id="second")
        self.assertEqual((inserted, updated), (0, 0))
        report = verify(self.con, self.cfg.key_shape, self.cfg.ticket_projects)
        self.assertTrue(report["ok"], report["problems"])


class VerifyTests(StoreCase):
    def store_with_links(self, *, start=None, end=None):
        stats = JiraStats()
        reducer = self.reducer(target_start_fields=(START_FIELD,))
        issues = [
            _issue("DEL-1", itype="Epic", epic=None),
            _issue("DEL-100", due=end, extra={START_FIELD: start} if start else None,
                   links=[_link("Blocks", 10000, "DEL-101")]),
            _issue("DEL-101", links=[_link("Blocks", 10000, "DEL-100", outward=False)]),
        ]
        self.reduce(stats, *issues, reducer=reducer)
        _write_reduced(self.con, stats, run_id="verify")
        return stats

    def test_a_store_with_the_new_fields_verifies(self):
        self.store_with_links(start="2026-11-01", end="2026-12-01")
        report = verify(self.con, self.cfg.key_shape, self.cfg.ticket_projects)
        self.assertTrue(report["ok"], report["problems"])
        self.assertEqual(link_agreement_problems(self.con), [])

    def test_a_target_date_that_is_not_iso_fails_verify(self):
        self.store_with_links(end="2026-12-01")
        self.con.execute(
            "UPDATE objects SET attributes = json_merge_patch(attributes,"
            " '{\"target_end\":\"end of next sprint\"}') WHERE object_id = 'STORY:DEL-100'"
        )
        report = verify(self.con, self.cfg.key_shape, self.cfg.ticket_projects)
        self.assertFalse(report["ok"])
        self.assertTrue(
            any("target_end" in p for p in report["problems"]), report["problems"]
        )

    def test_a_start_after_the_end_is_stored_and_reported(self):
        # a planner error is data, not something to fix: the attributes keep what
        # was entered and --verify names it.
        self.store_with_links(start="2026-12-20", end="2026-12-01")
        stored = self.con.execute(
            "SELECT json_extract_string(attributes, '$.target_start'),"
            " json_extract_string(attributes, '$.target_end') FROM objects"
            " WHERE object_id = 'STORY:DEL-100'"
        ).fetchone()
        self.assertEqual(stored, ("2026-12-20", "2026-12-01"))
        report = verify(self.con, self.cfg.key_shape, self.cfg.ticket_projects)
        self.assertFalse(report["ok"])
        self.assertTrue(
            any("target_start" in p and "after target_end" in p
                for p in report["problems"]),
            report["problems"],
        )

    def test_an_owner_kind_outside_the_closed_set_fails_verify(self):
        self.store_with_links()
        self.con.execute(
            "UPDATE objects SET attributes = json_merge_patch(attributes,"
            " '{\"owner_kind\":\"creator\"}') WHERE object_id = 'STORY:DEL-100'"
        )
        report = verify(self.con, self.cfg.key_shape, self.cfg.ticket_projects)
        self.assertFalse(report["ok"])
        self.assertTrue(
            any("owner_kind" in p for p in report["problems"]), report["problems"]
        )

    def test_a_broken_link_entry_fails_verify(self):
        self.store_with_links()
        self.con.execute(
            "UPDATE objects SET attributes = json_merge_patch(attributes,"
            " '{\"links_out\":[{\"class\":\"blocks\",\"type\":\"Blocks\","
            "\"type_id\":\"10000\",\"other\":\"DEL-101\"}]}')"
            " WHERE object_id = 'STORY:DEL-100'"
        )
        report = verify(self.con, self.cfg.key_shape, self.cfg.ticket_projects)
        self.assertFalse(report["ok"])
        self.assertTrue(any("type_id" in p for p in report["problems"]), report["problems"])

    def test_attributes_without_a_link_event_fail_verify(self):
        """Break the fixture on purpose: the two representations must agree."""
        self.store_with_links()
        self.con.execute("DELETE FROM events WHERE activity = 'link_added'")
        self.con.execute(
            "DELETE FROM event_objects WHERE event_key NOT IN (SELECT event_key FROM events)"
        )
        problems = link_agreement_problems(self.con)
        self.assertTrue(
            any("has no link_added event" in p for p in problems), problems
        )

    def test_a_link_removed_after_the_add_fails_verify(self):
        self.store_with_links()
        self.con.execute(
            "UPDATE events SET activity = 'link_removed' WHERE activity = 'link_added'"
        )
        problems = link_agreement_problems(self.con)
        self.assertTrue(any("last event is link_removed" in p for p in problems), problems)


# --------------------------------------------------------------------------- #
# the probed live shapes: a custom target window and an inverted `Depend`
# --------------------------------------------------------------------------- #
class LiveShapeConfigTests(unittest.TestCase):
    """The deployment knobs the 2026-11-29 probe produced (prd/86 §8c, prd/87)."""

    def test_the_end_field_list_keeps_the_operators_precedence(self):
        self.assertEqual(
            parse_field_list("customfield_17803,duedate", default=("duedate",)),
            ("customfield_17803", "duedate"),
        )
        # empty means the portable default (end) / nothing (start)
        self.assertEqual(parse_field_list("", default=("duedate",)), ("duedate",))
        self.assertEqual(parse_field_list(None, default=("duedate",)), ("duedate",))
        self.assertEqual(parse_field_list(None, default=()), ())
        self.assertEqual(
            parse_field_list(["customfield_17803", "duedate"], default=()),
            ("customfield_17803", "duedate"),
        )

    def test_a_field_name_resolves_to_the_site_id(self):
        site = {"Target end": "customfield_17803", "Target start": "customfield_17802",
                "Due date": "duedate"}
        self.assertEqual(
            field_ids(("Target end", "duedate"), site, default=("duedate",)),
            ("customfield_17803", "duedate"),
        )
        self.assertEqual(
            field_ids(("Target start",), site), ("customfield_17802",)
        )
        # an entry discovery does not report is kept verbatim
        self.assertEqual(field_ids(("customfield_99999",), site),
                         ("customfield_99999",))
        self.assertEqual(field_ids((), site, default=()), ())

    def test_the_link_class_map_is_per_type_and_direction(self):
        classes = parse_link_classes("Depend=blocked_by/blocks,Relations=relates/relates")
        self.assertEqual(classes["depend"], ("blocked_by", "blocks"))
        self.assertEqual(classes["relations"], ("relates", "relates"))
        self.assertEqual(
            parse_link_classes({"Depend": "blocked_by/blocks"})["depend"],
            ("blocked_by", "blocks"),
        )

    def test_a_link_class_without_both_directions_is_an_operator_error(self):
        for bad in ("Depend=blocks", "Depend=blocks/", "Depend=blocks/nowhere"):
            with self.assertRaises(SystemExit, msg=bad):
                parse_link_classes(bad)


class LiveShapeFixtureTests(unittest.TestCase):
    """The probed site's own field/link shapes through scrape -> store -> API."""

    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.base = Path(cls.tmpdir.name)
        cls.cfg = _config(
            cls.base,
            jira_projects=("PROJ",),
            ticket_projects=("PROJ", "OPS", "ARCH"),
            jira_target_end_fields=parse_field_list(
                "customfield_17803,duedate", default=("duedate",)
            ),
            jira_target_start_fields=parse_field_list("customfield_17802"),
            jira_link_classes=parse_link_classes(
                "Depend=blocked_by/blocks,Relations=relates/relates"
            ),
        )
        cls.bundle_path = cls.base / "export" / "jira.tgz"
        cls.report = scrape(
            cls.cfg, FixtureJiraTransport(cls._fixture()), "jira-fixture",
            out=cls.bundle_path, state_dir=cls.base / "export" / "state",
        )
        cls.imported = import_bundle(cls.cfg, cls.bundle_path)
        cls.con = connect(cls.cfg.db_path)

    @classmethod
    def tearDownClass(cls):
        cls.con.close()
        cls.tmpdir.cleanup()

    @classmethod
    def _fixture(cls) -> dict:
        bundle = copy.deepcopy(jira_fixtures.generate(n=4))
        issues = {issue["key"]: issue for issue in bundle["issues"]}
        # The probe: both fields on a story *and* an epic; `duedate` is null.
        issues["PROJ-101"]["fields"]["duedate"] = None
        issues["PROJ-101"]["fields"][END_FIELD] = "2026-08-07"
        issues["PROJ-101"]["fields"][START_FIELD] = "2026-07-01"
        issues["PROJ-1"]["fields"]["duedate"] = None
        issues["PROJ-1"]["fields"][END_FIELD] = "2026-12-14"
        issues["PROJ-1"]["fields"][START_FIELD] = "2026-09-18"
        # `10040 Depend` outward means "depends on": PROJ-101 waits on PROJ-103.
        issues["PROJ-101"]["fields"]["issuelinks"] = [
            _link("Depend", 10040, "PROJ-103", outward_text="depends on",
                  inward_text="is prerequisite for"),
            _link("Relations", 10021, "PROJ-104", outward_text="relates to",
                  inward_text="relates to"),
        ]
        issues["PROJ-103"]["fields"]["issuelinks"] = [
            _link("Depend", 10040, "PROJ-101", outward=False,
                  outward_text="depends on", inward_text="is prerequisite for"),
        ]
        return bundle

    def test_the_store_verifies_and_the_target_fields_are_recorded(self):
        self.assertTrue(self.imported["verified"], self.imported)
        report = verify(self.con, self.cfg.key_shape, self.cfg.ticket_projects)
        self.assertTrue(report["ok"], report["problems"])
        self.assertEqual(self.report["counts"]["target_dropped"], 0)
        court = court_fixture.load(self.con)
        data = court_fixture.load_jira(self.con, court)
        story = tickets.ticket(court, data, "PROJ-101")["story"]
        self.assertEqual(story["target_start"], "2026-07-01")
        self.assertEqual(story["target_end"], "2026-08-07")
        self.assertEqual(story["target_start_field"], START_FIELD)
        self.assertEqual(story["target_end_field"], END_FIELD)

    def test_the_epic_carries_its_own_target_window(self):
        court = court_fixture.load(self.con)
        data = court_fixture.load_jira(self.con, court)
        epic = tickets.ticket(court, data, "PROJ-1")["epic"]
        self.assertEqual(
            (epic["target_start"], epic["target_end"]),
            ("2026-09-18", "2026-12-14"),
        )
        self.assertEqual(epic["target_end_field"], END_FIELD)

    def test_the_depend_outward_link_makes_the_other_ticket_the_blocker(self):
        court = court_fixture.load(self.con)
        data = court_fixture.load_jira(self.con, court)
        subject = tickets.ticket(court, data, "PROJ-101")
        other = tickets.ticket(court, data, "PROJ-103")
        self.assertEqual(
            [(row["class"], row["other"], row["type"]) for row in subject["links"]["out"]],
            [("blocked_by", "PROJ-103", "Depend"), ("relates", "PROJ-104", "Relations")],
        )
        # A depends on B ⇒ B blocks A: the inverse entry is the *inward* class.
        self.assertEqual(
            [(row["class"], row["other"]) for row in other["links"]["in"]],
            [("blocks", "PROJ-101")],
        )
        classes = {
            row[0]: row[1] for row in self.con.execute(
                "SELECT json_extract_string(attributes, '$.other_key'),"
                " json_extract_string(attributes, '$.link_class')"
                " FROM events WHERE activity = 'link_added'"
            ).fetchall()
        }
        self.assertEqual(classes["PROJ-103"], "blocked_by")
        self.assertEqual(classes["PROJ-104"], "relates")


# --------------------------------------------------------------------------- #
# /api/ticket: the fields, and a store written before them
# --------------------------------------------------------------------------- #
def build_pre_change(path: Path) -> None:
    """A hand-built store in the *pre-prd/86* shape (no new attributes/events)."""
    con = connect(path)
    ensure_schema(con)
    story = {
        "object_type": "STORY", "object_id": "STORY:DEL-167", "repo": None,
        "pr_id": None, "ticket_keys": ["DEL-167"], "actor": "AaAa",
        "state": "open", "created_at": T0, "closed_at": None,
        "head_commit": None, "message_class": None,
        "attributes": {"summary_class": "feature", "epic_key": "DEL-1", "points": 3},
    }
    epic = {
        "object_type": "EPIC", "object_id": "EPIC:DEL-1", "repo": None,
        "pr_id": None, "ticket_keys": ["DEL-1"], "actor": "AaAa",
        "state": "open", "created_at": T0, "closed_at": None,
        "head_commit": None, "message_class": None,
        "attributes": {"summary_class": "feature"},
    }
    event_key = "DEL-167:created"
    events = [{
        "event_key": event_key, "ts": T0, "activity": "created", "actor": "AaAa",
        "repo": None, "pr_id": None, "attributes": {},
        "classifier_version": "deterministic-v1",
        "content_hash": "0123456789abcdef", "as_of": AS_OF,
    }]
    write_events(con, events, [
        (event_key, "STORY", "STORY:DEL-167"),
        (event_key, "EPIC", "EPIC:DEL-1"),
    ])
    write_objects(con, [story, epic])
    write_run(con, {
        "run_id": "pre-change", "source": "jira-fixture", "as_of": AS_OF,
        "source_watermark": AS_OF, "classifier_version": "deterministic-v1",
        "prs_seen": 0, "prs_kept": 0, "prs_dropped": 0,
        "events_written": 1, "events_skipped": 0,
        "issues_seen": 2, "issues_kept": 2, "issues_skipped": 0,
    })
    con.close()


class PreChangeStoreTests(StoreCase):
    NEW_KEYS = (
        "target_start", "target_end", "target_start_field", "target_end_field",
        "reporter", "owner_kind",
    )

    def test_a_store_written_before_prd_86_still_verifies(self):
        build_pre_change(self.cfg.db_path)
        report = verify(self.con, self.cfg.key_shape, self.cfg.ticket_projects)
        self.assertTrue(report["ok"], report["problems"])
        self.assertEqual(link_agreement_problems(self.con), [])

    def test_the_ticket_payload_is_unchanged(self):
        build_pre_change(self.cfg.db_path)
        court = court_fixture.load(self.con)
        data = court_fixture.load_jira(self.con, court)
        payload = tickets.ticket(court, data, "DEL-167")
        self.assertIsNotNone(payload)
        story = payload["story"]
        self.assertEqual(story["assignee"], "AaAa")  # still actor, as before
        for absent in self.NEW_KEYS:
            self.assertNotIn(absent, story)
        self.assertEqual(payload["links"], {"out": [], "in": []})

    def test_the_epic_payload_is_unchanged(self):
        build_pre_change(self.cfg.db_path)
        court = court_fixture.load(self.con)
        data = court_fixture.load_jira(self.con, court)
        payload = tickets.ticket(court, data, "DEL-1")
        self.assertEqual(payload["kind"], "epic")
        epic = payload["epic"]
        # the epic payload never carried an owner, and a pre-86 store adds none
        for absent in ("assignee",) + self.NEW_KEYS:
            self.assertNotIn(absent, epic)
        self.assertEqual(payload["links"], {"out": [], "in": []})


class FixtureStoreTests(unittest.TestCase):
    """The full path: Jira fixture -> scrape -> tgz -> import -> verify -> API."""

    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.base = Path(cls.tmpdir.name)
        cls.cfg = _config(cls.base, jira_projects=("PROJ",),
                          ticket_projects=("PROJ", "OPS", "ARCH"))
        cls.bundle_path = cls.base / "export" / "jira.tgz"
        scrape(
            cls.cfg, FixtureJiraTransport(cls._fixture()), "jira-fixture",
            out=cls.bundle_path, state_dir=cls.base / "export" / "state",
        )
        cls.imported = import_bundle(cls.cfg, cls.bundle_path)
        cls.con = connect(cls.cfg.db_path)

    @classmethod
    def tearDownClass(cls):
        cls.con.close()
        cls.tmpdir.cleanup()

    @classmethod
    def _fixture(cls) -> dict:
        bundle = copy.deepcopy(jira_fixtures.generate(n=4))
        issues = {issue["key"]: issue for issue in bundle["issues"]}
        # a target end on one story, a malformed end on another
        issues["PROJ-101"]["fields"]["duedate"] = "2026-12-01"
        issues["PROJ-102"]["fields"]["duedate"] = "some time next week"
        issues["PROJ-101"]["fields"]["issuelinks"] = [
            _link("Blocks", 10000, "PROJ-103"),
            _link("Depends on", 10099, "PROJ-999",
                  outward_text="depends on", inward_text="is depended on by"),
        ]
        issues["PROJ-103"]["fields"]["issuelinks"] = [
            _link("Blocks", 10000, "PROJ-101", outward=False),
        ]
        return bundle

    def test_the_run_verifies_and_counts_the_drops(self):
        self.assertTrue(self.imported["verified"], self.imported)
        report = verify(self.con, self.cfg.key_shape, self.cfg.ticket_projects)
        self.assertTrue(report["ok"], report["problems"])

    def test_the_story_carries_the_target_and_both_link_directions(self):
        court = court_fixture.load(self.con)
        data = court_fixture.load_jira(self.con, court)
        payload = tickets.ticket(court, data, "PROJ-101")
        story = payload["story"]
        self.assertEqual(story["target_end"], "2026-12-01")
        self.assertEqual(story["target_end_field"], "duedate")
        self.assertNotIn("target_start", story)
        self.assertEqual(story["owner_kind"], "assignee")
        self.assertEqual(
            [(row["class"], row["other"], row["type"], row["type_id"], row["known"])
             for row in payload["links"]["out"]],
            [
                ("blocks", "PROJ-103", "Blocks", 10000, True),
                ("other", "PROJ-999", "Depends on", 10099, False),
            ],
        )
        self.assertIsNotNone(payload["links"]["out"][0]["since"])

    def test_a_malformed_target_is_dropped_and_counted(self):
        court = court_fixture.load(self.con)
        data = court_fixture.load_jira(self.con, court)
        story = tickets.ticket(court, data, "PROJ-102")["story"]
        self.assertNotIn("target_end", story)
        self.assertNotIn("target_end_field", story)

    def test_the_inverse_side_shows_the_same_pair_once(self):
        court = court_fixture.load(self.con)
        data = court_fixture.load_jira(self.con, court)
        payload = tickets.ticket(court, data, "PROJ-103")
        self.assertEqual(
            [(row["class"], row["other"], row["since"] is not None)
             for row in payload["links"]["in"]],
            [("blocked_by", "PROJ-101", True)],
        )
        count = self.con.execute(
            "SELECT count(*) FROM events WHERE activity = 'link_added'"
        ).fetchone()[0]
        self.assertEqual(count, 2)  # Blocks(PROJ-101<->103) and Depends on(PROJ-999)

    def test_re_importing_the_bundle_writes_nothing(self):
        again = import_bundle(self.cfg, self.bundle_path)
        self.assertEqual(again["events_new"], 0)
        self.assertEqual(again["events_rewritten"], 0)


if __name__ == "__main__":
    unittest.main()
