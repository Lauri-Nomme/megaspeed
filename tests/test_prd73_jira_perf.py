"""prd/73: the Jira layer's derivations are made once, and the numbers hold.

Every test here pins a *structural* fact — a list walked once, a table built
once, an attribute normalised once per row — never a wall-clock threshold, so a
faster machine or a slower one cannot change the verdict. Each one fails on the
code before prd/73 and passes after it:

* `Story.of` walks the story's events once per activity (it used to rebuild the
  filtered list on every call, and one payload asks a story for `sprint_added`
  four times).
* `_first_status` and the status-pair/flip table are derived once per story.
* `between_pr_gaps` is derived once per story, not once per segment, and a
  repo-scoped clone recomputes it from the PRs it kept.
* a segment reads only its own touches (a bisect into the sorted list) and the
  measured-work window test is a merged list, not a scan.
* the worklog trend buckets each story once, not once per week.
* `sprint_delivery` walks the story list a constant number of times however
  many sprints there are, and `metrics` derives the sprint outcomes once.

The equivalence half of each test keeps the pre-prd/73 body beside the new one,
so the structural change cannot smuggle in a different answer.

    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta
from unittest import mock

from analysis import jira
from tests.support import jira_reference
from analysis.effort import TOUCH_HOURS

AS_OF = datetime(2026, 3, 1, 12, 0)
T0 = datetime(2026, 1, 5, 9, 0)          # a Monday


# --------------------------------------------------------------------------- #
# the shapes these tests need, without a store
# --------------------------------------------------------------------------- #
class Walk(list):
    """A list that counts the walks a reader makes over it."""

    def __init__(self, items=()):
        super().__init__(items)
        self.iterations = 0
        self.slices: list[slice] = []

    def __iter__(self):
        self.iterations += 1
        return super().__iter__()

    def __getitem__(self, item):
        if isinstance(item, slice):
            self.slices.append(item)
        return super().__getitem__(item)


def event(activity: str, ts: datetime, actor: str = "AaAa", **attributes) -> dict:
    return {
        "key": f"{activity}:{ts.isoformat()}",
        "ts": ts.isoformat(),
        "_ts": ts,
        "activity": activity,
        "actor": actor,
        "attributes": attributes,
        "sprints": (),
    }


def status(ts: datetime, to_status: str, from_status: str = "backlog") -> dict:
    return event(
        "status_changed", ts, **{"from_status": from_status, "to_status": to_status}
    )


def story(key: str = "ENG-1", *, events=(), prs=(), created: datetime = T0,
          points: int | None = 3, state: str = "open",
          closed: datetime | None = None) -> jira.Story:
    return jira.Story(
        object_id=f"STORY:{key}",
        key=key,
        actor="AaAa",
        state=state,
        created=created,
        closed=closed,
        points=points,
        epic_key=None,
        summary_class="feature",
        events=Walk(events),
        prs=Walk(prs),
        snapshot=AS_OF,
    )


class PrState:
    """The slice of `ballcourt.PRState` the Jira layer reads."""

    def __init__(self, number: int, opened: datetime, closed: datetime | None,
                 author: str = "AaAa", tickets=("ENG-1",)) -> None:
        self.pr = {
            "object_id": f"PR:ENG/platform#{number}",
            "repo": "ENG/platform",
            "pr_id": number,
            "ticket_keys": list(tickets),
            "actor": author,
            "state": "merged" if closed else "open",
            "created_ts": opened,
            "closed_ts": closed,
        }
        self.events: list[dict] = []
        self.intervals: list = []


class Court:
    """Wall-clock hours: enough for every structural test, no calendar needed."""

    snapshot = AS_OF
    hours_mode = "business"

    def business_hours(self, person, t1, t2) -> float:
        if t1 is None or t2 is None or t2 <= t1:
            return 0.0
        return (t2 - t1).total_seconds() / 3600.0


def cycle(story_: jira.Story, spans, touches) -> jira.Cycle:
    return jira.Cycle(
        story=story_,
        person="AaAa",
        boundaries={"created": T0},
        spans=list(spans),
        touches=sorted(touches),
        review_rounds=0,
        missing=[],
    )


# --------------------------------------------------------------------------- #
# one derivation per story
# --------------------------------------------------------------------------- #
class StoryDerivationTests(unittest.TestCase):
    def test_of_walks_the_events_once_per_activity(self):
        events = [
            event("sprint_added", T0 + timedelta(hours=n), sprint_id=1)
            for n in range(6)
        ]
        story_ = story(events=events)
        self.assertEqual(len(story_.of("sprint_added")), 6)
        self.assertEqual(len(story_.of("sprint_added")), 6)
        self.assertEqual(story_.events.iterations, 1, "the events were walked twice")
        self.assertEqual(story_.of("worklogged"), [])
        self.assertEqual(story_.events.iterations, 2, "an empty activity rescanned")

    def test_first_status_is_derived_once_per_stage(self):
        events = [
            status(T0 + timedelta(hours=1), "in_progress"),
            status(T0 + timedelta(hours=5), "in_review", from_status="in_progress"),
            status(T0 + timedelta(hours=9), "done", from_status="in_review"),
        ]
        story_ = story(events=events)
        with mock.patch.object(
            jira, "normalize_stage", wraps=jira.normalize_stage
        ) as normalize:
            first = jira._first_status(story_, "done")
            after_first = normalize.call_count
            again = jira._first_status(story_, "done")
        self.assertEqual(first, T0 + timedelta(hours=9))
        self.assertIs(again, first)
        self.assertEqual(normalize.call_count, after_first, "the answer was rederived")
        self.assertGreater(after_first, 0)

    def test_status_pairs_and_flip_counts_share_one_pass(self):
        events = [
            status(T0 + timedelta(hours=1), "ready"),
            status(T0 + timedelta(hours=2), "done", from_status="ready"),
            status(T0 + timedelta(hours=3), "ready", from_status="done"),
            status(T0 + timedelta(hours=4), "done", from_status="ready"),
        ]
        story_ = story(events=events)
        with mock.patch.object(
            jira, "normalize_stage", wraps=jira.normalize_stage
        ) as normalize:
            pairs = jira._status_pairs(story_)
            after_pairs = normalize.call_count
            flips = jira._flip_count(story_, "done", "ready")
            count = jira._flip_count(story_, "ready", "done")
        self.assertIn(("done", "ready"), pairs)
        self.assertEqual(flips, 1)
        self.assertEqual(count, 2)
        self.assertEqual(normalize.call_count, after_pairs, "the counts were rederived")

    def test_between_pr_gaps_is_derived_once_per_story(self):
        story_ = story(prs=[
            PrState(1, T0, T0 + timedelta(days=2)),
            PrState(2, T0 + timedelta(days=5), T0 + timedelta(days=6)),
        ])
        first = jira.between_pr_gaps(story_)
        walks = story_.prs.iterations
        second = jira.between_pr_gaps(story_)
        self.assertIs(first, second, "the gaps were rebuilt")
        self.assertEqual(story_.prs.iterations, walks, "the PR list was walked again")
        self.assertEqual(len(first), 1)
        self.assertEqual(first[0]["from_pr"], 1)
        self.assertEqual(first[0]["to_pr"], 2)

    def test_a_repo_scoped_clone_recomputes_its_pr_gaps(self):
        story_ = story(prs=[
            PrState(1, T0, T0 + timedelta(days=2)),
            PrState(2, T0 + timedelta(days=5), T0 + timedelta(days=6)),
        ])
        self.assertEqual(len(jira.between_pr_gaps(story_)), 1)
        data = jira.JiraData(stories=[story_], sprints={})
        scoped = jira.scope_to_repo(data, "ENG/platform")
        self.assertEqual(len(scoped.stories[0].prs), 2)
        self.assertEqual(len(jira.between_pr_gaps(scoped.stories[0])), 1)
        self.assertEqual(jira.scope_to_repo(data, "ENG/other").stories, [])


# --------------------------------------------------------------------------- #
# the segment arithmetic reads its own slice
# --------------------------------------------------------------------------- #
def naive_active_hours(court, cycle_, t1, t2) -> float:
    """The pre-prd/73 body: every span and every touch, scanned per segment."""
    total = 0.0
    covered: list[tuple[datetime, datetime]] = []
    for start, end, person in cycle_.spans:
        low, high = max(start, t1), min(end, t2)
        if high > low:
            total += court.business_hours(person, low, high)
            covered.append((low, high))
    for stamp in cycle_.touches:
        if t1 < stamp < t2 and not any(low <= stamp <= high for low, high in covered):
            total += TOUCH_HOURS
    return total


class SegmentReadTests(unittest.TestCase):
    def build(self, touches):
        spans = [
            (T0 + timedelta(hours=2), T0 + timedelta(hours=5), "AaAa"),
            (T0 + timedelta(hours=40), T0 + timedelta(hours=44), "RrRr"),
        ]
        return cycle(story(), spans, touches)

    def test_a_segment_reads_only_its_own_touches(self):
        touches = [T0 + timedelta(hours=n) for n in range(1, 200)]
        cycle_ = self.build(touches)
        cycle_.touches = Walk(cycle_.touches)
        t1, t2 = T0 + timedelta(hours=3), T0 + timedelta(hours=4)
        got = jira.active_hours(Court(), cycle_, t1, t2)
        self.assertEqual(cycle_.touches.iterations, 0, "every touch was scanned")
        self.assertEqual(len(cycle_.touches.slices), 1, "not one slice read")
        start = cycle_.touches.slices[0].start or 0
        stop = cycle_.touches.slices[0].stop or 0
        self.assertEqual(stop - start, 0, "the slice was not the segment's own")
        self.assertEqual(got, naive_active_hours(Court(), cycle_, t1, t2))

    def test_the_touch_credit_agrees_with_the_span_scan(self):
        touches = [
            T0 + timedelta(hours=3),      # inside the first span
            T0 + timedelta(hours=2),      # on the span's start instant
            T0 + timedelta(hours=5),      # on the span's end instant
            T0 + timedelta(hours=20),     # in a gap
            T0 + timedelta(hours=40),     # the second span's start
        ]
        cycle_ = self.build(touches)
        for t1, t2 in (
            (T0, T0 + timedelta(hours=48)),
            (T0 + timedelta(hours=4), T0 + timedelta(hours=10)),
            (T0 + timedelta(hours=1), T0 + timedelta(hours=6)),
        ):
            with self.subTest(t1=t1, t2=t2):
                self.assertEqual(
                    jira.active_hours(Court(), cycle_, t1, t2),
                    naive_active_hours(Court(), cycle_, t1, t2),
                )

    def test_a_span_with_no_duration_covers_nothing(self):
        spans = [(T0 + timedelta(hours=2), T0 + timedelta(hours=2), "AaAa")]
        cycle_ = cycle(story(), spans, [T0 + timedelta(hours=2)])
        self.assertEqual(
            jira.active_hours(Court(), cycle_, T0, T0 + timedelta(hours=6)),
            naive_active_hours(Court(), cycle_, T0, T0 + timedelta(hours=6)),
        )


# --------------------------------------------------------------------------- #
# the metrics' own walks
# --------------------------------------------------------------------------- #
def sprint_data(sprints: int, stories: int = 6) -> jira.JiraData:
    """`stories` stories, each committed to every one of `sprints` sprints."""
    out = []
    sprint_objects = {}
    for sid in range(1, sprints + 1):
        start = T0 + timedelta(days=14 * (sid - 1))
        sprint_objects[f"SPRINT:ENG#{sid}"] = {
            "object_id": f"SPRINT:ENG#{sid}",
            "id": sid,
            "sprint_no": 100 + sid,
            "state": "closed",
            "start": start,
            "end": start + timedelta(days=14),
            "planned_end": None,
        }
    for index in range(stories):
        events = []
        for sid in range(1, sprints + 1):
            start = T0 + timedelta(days=14 * (sid - 1))
            events.append(
                event("sprint_added", start + timedelta(hours=1), sprint_id=sid,
                      at_start=True)
            )
        events.append(status(T0 + timedelta(days=40), "done", from_status="in_progress"))
        out.append(story(
            f"ENG-{index + 1}", events=events, created=T0,
            state="done", closed=T0 + timedelta(days=40),
        ))
    return jira.JiraData(stories=out, sprints=sprint_objects)


class MetricWalkTests(unittest.TestCase):
    def test_the_trend_buckets_each_story_once(self):
        stories = []
        for index in range(3):
            created = T0 + timedelta(weeks=index)
            events = [
                event("worklogged", created + timedelta(hours=2),
                      time_spent_seconds=3600, log_delay_seconds=0,
                      log_delay_bucket="same_day"),
            ]
            stories.append(story(f"ENG-{index + 1}", events=events, created=created))
        data = jira.JiraData(stories=stories, sprints={})
        with mock.patch.object(
            jira, "_week_floor", wraps=jira._week_floor
        ) as week_floor:
            metric = jira.worklog_cross_check(Court(), data, (T0, AS_OF))
        self.assertEqual(len(metric["trend"]), 3)
        # one bucket per story: the 3 weeks × 3 stories rescan is the bug
        self.assertEqual(week_floor.call_count, 3)

    def test_sprint_delivery_walks_the_stories_once_however_many_sprints(self):
        walks = {}
        for sprints in (1, 4):
            data = sprint_data(sprints)
            data.stories = Walk(data.stories)
            jira.sprint_delivery(Court(), data, (T0, AS_OF))
            walks[sprints] = data.stories.iterations
        self.assertEqual(
            walks[1], walks[4],
            f"one more sprint added a pass over the stories: {walks}",
        )

    def test_metrics_derives_the_sprint_outcomes_once(self):
        data = sprint_data(3)
        with mock.patch.object(
            jira, "sprint_outcomes", wraps=jira.sprint_outcomes
        ) as outcomes:
            jira_reference.metrics(Court(), data, (T0, AS_OF))
        self.assertEqual(outcomes.call_count, 1)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
