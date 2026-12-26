"""A `jira.JiraData` rebuilt from the extension's columns.

The ticket pages read the Jira layer through `analysis.jira`'s own objects
(`Story` with its events, `JiraData` with sprints and the epic objects), so the
adapter rebuilds exactly what `jira.load` builds — from `story_rows`-style
columns instead of the DuckDB loader. The raw `attributes` JSON travels with
each object and event, so the loader's parsing is reproduced byte for byte.

Honest cost: the same Python objects `jira.load` builds (2,758 stories, 45k
story events, 136 sprints, 72 epics on the reference store); the DB scan and
the joins happen in Rust, the parsing stays here.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta

from analysis import jira
from analysis.vocabulary import NO_JIRA_NOTE

_EPOCH = datetime(1970, 1, 1)
_MICRO = timedelta(microseconds=1)


def _dt(micros):
    if micros is None:
        return None
    return _EPOCH + timedelta(microseconds=int(micros))


def _events(columns, prefix: str, owner: str) -> list[list[dict]]:
    """The events per owner, as the loader's dicts (in store order)."""
    # The column names are resolved once: the f-string form was built again for
    # every one of the 45k events.
    owners = columns[f"{prefix}_event_owner"]
    keys = columns[f"{prefix}_event_key"]
    stamps = columns[f"{prefix}_event_ts"]
    activities = columns[f"{prefix}_event_activity"]
    actors = columns[f"{prefix}_event_actor"]
    attributes = columns[f"{prefix}_event_attributes"]
    sprints = columns[f"{prefix}_event_sprints"]
    out: dict[int, list[dict]] = {}
    for index, owner_index in enumerate(owners):
        stamp = _dt(stamps[index])
        out.setdefault(int(owner_index), []).append({
            "key": keys[index],
            "ts": jira.iso(stamp),
            "_ts": stamp,
            "activity": activities[index],
            "actor": actors[index],
            "attributes": json.loads(attributes[index] or "{}"),
            "sprints": (
                tuple(sprints[index].split("\x1f")) if sprints[index] else ()
            ),
        })
    return [out.get(index, []) for index in range(len(columns[owner]))]


def build(columns: dict, court, with_events: bool = True) -> jira.JiraData:
    """The Jira layer for ``court`` (whose PRs the stories join to).

    ``with_events`` = false is the stories-only layer (`StoreInputs.gaps`): the
    reviews digest reads the target window, the links and the owner split, none
    of which is an event, so it must not pay for 37k event dicts.
    """
    if with_events:
        story_events = _events(columns, "story", "story_object_id")
        epic_events = _events(columns, "epic", "epic_object_id")
    else:
        story_events = [[] for _ in columns["story_object_id"]]
        epic_events = [[] for _ in columns["epic_object_id"]]
    # The story-key join the loader builds: a PR belongs to every key it names.
    prs_by_key: dict[str, list] = {}
    for state in court.prs:
        for key in state.pr.get("ticket_keys") or ():
            prs_by_key.setdefault(str(key), []).append(state)

    stories: list[jira.Story] = []
    for index, object_id in enumerate(columns["story_object_id"]):
        attributes = json.loads(columns["story_attributes"][index] or "{}")
        key = columns["story_key"][index]
        stories.append(jira.Story(
            object_id=object_id,
            key=key,
            actor=columns["story_actor"][index],
            state=columns["story_state"][index],
            created=_dt(columns["story_created"][index]),
            closed=_dt(columns["story_closed"][index]),
            points=attributes.get("points"),
            epic_key=attributes.get("epic_key"),
            summary_class=attributes.get("summary_class"),
            issue_type=(
                attributes.get("issue_type") or attributes.get("issuetype")
            ),
            target_start=attributes.get("target_start") or None,
            target_end=attributes.get("target_end") or None,
            target_start_field=attributes.get("target_start_field") or None,
            target_end_field=attributes.get("target_end_field") or None,
            assignee=attributes.get("assignee") or None,
            reporter=attributes.get("reporter") or None,
            owner_kind=attributes.get("owner_kind") or None,
            links_out=list(attributes.get("links_out") or ()),
            links_in=list(attributes.get("links_in") or ()),
            events=story_events[index],
            prs=prs_by_key.get(key, []),
            snapshot=court.snapshot,
        ))

    epic_objects: dict[str, dict] = {}
    for index, key in enumerate(columns["epic_key"]):
        attributes = json.loads(columns["epic_attributes"][index] or "{}")
        epic_objects[key] = {
            "key": key,
            "object_id": columns["epic_object_id"][index],
            "state": columns["epic_state"][index],
            "created": _dt(columns["epic_created"][index]),
            "closed": _dt(columns["epic_closed"][index]),
            "summary_class": attributes.get("summary_class"),
            "target_start": attributes.get("target_start") or None,
            "target_end": attributes.get("target_end") or None,
            "target_start_field": attributes.get("target_start_field") or None,
            "target_end_field": attributes.get("target_end_field") or None,
            "assignee": attributes.get("assignee") or None,
            "reporter": attributes.get("reporter") or None,
            "owner_kind": attributes.get("owner_kind") or None,
            "links_out": list(attributes.get("links_out") or ()),
            "links_in": list(attributes.get("links_in") or ()),
            "events": epic_events[index],
        }

    sprints: dict[str, dict] = {}
    for index, object_id in enumerate(columns["sprint_object_id"]):
        sprints[object_id] = {
            "object_id": object_id,
            "id": columns["sprint_id"][index],
            "sprint_no": columns["sprint_no"][index],
            "state": columns["sprint_state"][index],
            "start": _dt(columns["sprint_start"][index]),
            "end": _dt(columns["sprint_end"][index]),
            "planned_end": columns["sprint_planned_end"][index],
            "goal_class": columns["sprint_goal_class"][index],
        }

    note = None if stories else NO_JIRA_NOTE
    return jira.JiraData(
        stories=stories,
        sprints=sprints,
        epics=len(epic_objects),
        epic_objects=epic_objects,
        events=sum(len(story.events) for story in stories),
        note=note,
    )


def open_threads(columns: dict) -> list[dict]:
    """The open review threads as the three keys `tickets.ticket` reads."""
    return [
        {"repo": repo, "pr_id": pr_id, "closed_at": None}
        for repo, pr_id in zip(columns["repo"], columns["pr_id"])
    ]


def threads(columns: dict) -> list[dict]:
    """`rules.load_threads`' dicts, from the handle's thread rows."""
    out: list[dict] = []
    for index, object_id in enumerate(columns["object_id"]):
        out.append({
            "object_id": object_id,
            "repo": columns["repo"][index],
            "pr_id": columns["pr_id"][index],
            "state": columns["state"][index],
            "created_at": _dt(columns["created_at"][index]),
            "closed_at": _dt(columns["closed_at"][index]),
            "comment_type": columns["comment_type"][index],
            "thread_outcome": columns["thread_outcome"][index],
            "classifier_version": columns["classifier_version"][index],
            "comment_kind": columns["comment_kind"][index] or "review",
            "severity": columns["severity"][index],
            "anchor_class": columns["anchor_class"][index],
        })
    return out
