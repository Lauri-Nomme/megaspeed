#!/usr/bin/env python3
"""Prove the extension's data surface against Python's own objects.

Run from a service checkout with the extension installed and the live store in
the environment (no store or tenant name is written here):

    MEGASPEED_DB=/path/store.duckdb MEGASPEED_TENANT=<tenant> \
      .venv/bin/python rust/msp-insights-py/prove_data.py [days]

It compares event_rows, holder_rows, story_rows/sprint_rows and
business_hours with `analysis.ballcourt`, `analysis.jira` and
`analysis.calendar` on the same store, then computes `rework_loops` from the
queries alone and prints its numbers next to Python's metric.
"""

from __future__ import annotations

import math
import os
import random
import sys
import time
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

import duckdb

import msp_insights

DAYS = float(sys.argv[1]) if len(sys.argv) > 1 else None
REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))
from analysis import ballcourt, calendar as workcal, jira as jira_analysis, rules  # noqa: E402
STORE = os.environ.get("MEGASPEED_DB")
if not STORE:
    raise SystemExit("set MEGASPEED_DB to the store to prove")
STORE_PATH = Path(STORE)
TENANT = os.environ.get("MEGASPEED_TENANT") or STORE_PATH.stem
DATA_DIR = Path(os.environ.get("MEGASPEED_TENANTS_DIR") or STORE_PATH.parent)
CALENDAR_CONFIG = Path(
    os.environ.get("MEGASPEED_CALENDAR_CONFIG")
    or REPO_ROOT / "config" / "calendar.default.yaml"
)


def micros(value):
    """A naive-UTC datetime (the store's convention) as epoch microseconds."""
    if value is None:
        return None
    return int(
        (value - datetime(1970, 1, 1)).total_seconds() * 1_000_000
        + value.microsecond
    )


def median(values, digits=2):
    ordered = sorted(values)
    if not ordered:
        return None
    middle = len(ordered) // 2
    value = (
        ordered[middle]
        if len(ordered) % 2
        else (ordered[middle - 1] + ordered[middle]) / 2.0
    )
    return round(value, digits)


def p90(values, digits=2):
    ordered = sorted(values)
    if not ordered:
        return None
    index = max(0, min(len(ordered) - 1, math.ceil(0.9 * len(ordered)) - 1))
    return round(ordered[index], digits)


def pearson(xs, ys):
    n = min(len(xs), len(ys))
    if n < 3:
        return None
    xs, ys = xs[:n], ys[:n]
    mean_x = sum(xs) / n
    mean_y = sum(ys) / n
    cov = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys))
    var_x = sum((x - mean_x) ** 2 for x in xs)
    var_y = sum((y - mean_y) ** 2 for y in ys)
    if var_x <= 0 or var_y <= 0:
        return None
    return round(cov / (var_x * var_y) ** 0.5, 3)


def slope(pairs):
    if len(pairs) < 3:
        return None
    count = float(len(pairs))
    mean_x = sum(x for x, _y in pairs) / count
    mean_y = sum(y for _x, y in pairs) / count
    variance = sum((x - mean_x) ** 2 for x, _y in pairs)
    if variance <= 0:
        return None
    cov = sum((x - mean_x) * (y - mean_y) for x, y in pairs)
    return round(cov / variance, 2)


def check(name, got, want, problems):
    if got != want:
        problems.append(f"{name}: {got!r} != {want!r}")
        print(f"FAIL {name}: {got!r} != {want!r}")
    else:
        print(f"ok   {name}")


def main():
    problems: list[str] = []
    con = duckdb.connect(str(STORE_PATH), read_only=True)
    calendar = workcal.load(
        tenant=TENANT, tenants_dir=DATA_DIR, config_path=CALENDAR_CONFIG
    )
    try:
        court = ballcourt.load(con, calendar=calendar)
        data = jira_analysis.load(con, court)
    finally:
        con.close()

    handle = msp_insights.open(
        str(STORE_PATH),
        TENANT,
        calendar=str(CALENDAR_CONFIG),
        data_dir=str(DATA_DIR),
        service_root=str(REPO_ROOT),
    )
    window = rules.window_for(court, DAYS, data)

    timings = {}

    def timed(name, fn):
        best = None
        value = None
        for _ in range(3):
            started = time.perf_counter()
            value = fn()
            elapsed = time.perf_counter() - started
            best = elapsed if best is None else min(best, elapsed)
        timings[name] = (best, value)
        return value

    events = timed("event_rows", lambda: handle.event_rows(DAYS))
    holders = timed("holder_rows", lambda: handle.holder_rows(DAYS))
    # the story proof is against the full `jira.load`; the windowed form is
    # exercised by the retained tests, and its fields are the same rows.
    stories = timed("story_rows", lambda: handle.story_rows(None))
    sprints = timed("sprint_rows", lambda: handle.sprint_rows(DAYS))
    prs = timed("pr_rows", lambda: handle.pr_rows(DAYS))

    # -- events: count per activity, then every row against the court -------- #
    cohort = rules.cohort(court, window)
    activity_counts = defaultdict(int)
    for state in cohort:
        for event in state.events:
            activity_counts[event["activity"]] += 1
    got_counts = defaultdict(int)
    for activity in events["activity"]:
        got_counts[activity] += 1
    print(f"\nevents: {len(events['ts'])} rows, {len(events)} columns")
    check("event count", len(events["ts"]), sum(activity_counts.values()), problems)
    check("event activity counts", dict(got_counts), dict(activity_counts), problems)

    event_columns = (
        "pr", "ts", "activity", "actor", "push_class", "cause", "to_status",
        "from_status", "change", "severity", "result", "state", "points",
        "sentinel", "approvals_lost", "thread_outcome", "comment_kind",
    )
    rust_events = list(zip(*(events[name] for name in event_columns)))
    python_events = []
    for index, state in enumerate(cohort):
        for event in state.events:
            attrs = event.get("attributes") or {}
            python_events.append((
                index, micros(event["_ts"]), event["activity"], event["actor"],
                attrs.get("push_class"), attrs.get("cause"),
                attrs.get("to_status"), attrs.get("from_status"),
                attrs.get("change"), attrs.get("severity"),
                attrs.get("result"), attrs.get("state"), attrs.get("points"),
                attrs.get("sentinel"), bool(attrs.get("approvals_lost")),
                event.get("thread_outcome"), event.get("comment_kind"),
            ))
    check("event rows (full)", rust_events, python_events, problems)

    # -- holders: hours as a mapping, the three sets in list order ----------- #
    by_interval = defaultdict(dict)
    for interval, person, hours in zip(
        holders["interval"], holders["person"], holders["hours"]
    ):
        by_interval[interval][person] = hours
    sets = defaultdict(lambda: {"roster": [], "pending_all": [], "approved": []})
    for interval, kind, position, person in zip(
        holders["set_interval"], holders["set_kind"], holders["position"],
        holders["set_person"],
    ):
        sets[interval][kind].append((position, person))
    interval_count = 0
    holder_problems = []
    for state in cohort:
        for interval in state.intervals:
            want = dict(interval.holder_hours)
            got = by_interval.get(interval_count, {})
            if got != want:
                holder_problems.append(("hours", interval_count, got, want))
            for kind in ("roster", "pending_all", "approved"):
                wanted = list(getattr(interval, kind))
                got_people = [person for _pos, person in sorted(sets[interval_count][kind])]
                if got_people != wanted:
                    holder_problems.append((kind, interval_count, got_people, wanted))
            interval_count += 1
    print(f"\nholders: {len(holders['interval'])} rows, "
          f"{len(holders['set_interval'])} set rows, {interval_count} intervals")
    check("holder hours and sets (full)", holder_problems, [], problems)

    # -- stories: fields, events and sprint links ---------------------------- #
    # Column order: object_id, key, actor, assignee, reporter, state, points,
    # summary_class, issue_type, epic (Python's epic_key), owner_kind, targets.
    story_fields = (
        "object_id", "key", "actor", "assignee", "reporter", "state", "points",
        "summary_class", "issue_type", "owner_kind", "target_start", "target_end",
        "target_start_field", "target_end_field",
    )
    got_stories = [
        tuple(stories[name][i] for name in story_fields[:9])
        + (stories["epic"][i],)
        + tuple(stories[name][i] for name in story_fields[9:])
        for i in range(len(stories["object_id"]))
    ]
    python_stories = [
        (story.object_id, story.key, story.actor, story.assignee, story.reporter,
         story.state, story.points, story.summary_class, story.issue_type,
         story.epic_key, story.owner_kind, story.target_start, story.target_end,
         story.target_start_field, story.target_end_field)
        for story in data.stories
    ]
    print(f"\nstories: {len(stories['object_id'])} rows, "
          f"{len(stories['event_ts'])} events, {len(sprints['object_id'])} sprints")
    check("stories (full)", got_stories, python_stories, problems)
    check("story count", len(got_stories), len(python_stories), problems)

    # events of one story, full equality
    sample = 0
    rust_by_story = defaultdict(list)
    for event_id, (story, ts, activity, actor, to_status, from_status, points,
                  change, sprint_id, at_start, spent, delay, bucket) in enumerate(zip(
        stories["event_story"], stories["event_ts"], stories["event_activity"],
        stories["event_actor"], stories["event_to_status"],
        stories["event_from_status"], stories["event_points"],
        stories["event_change"], stories["event_sprint_id"],
        stories["event_at_start"], stories["event_time_spent_seconds"],
        stories["event_log_delay_seconds"], stories["event_log_delay_bucket"],
    )):
        rust_by_story[story].append((
            ts, activity, actor, to_status, from_status, points, change,
            sprint_id, at_start, spent, delay, bucket,
        ))
    want_story = data.stories[sample]
    want_events = [
        (micros(event["_ts"]), event["activity"], event["actor"],
         (event.get("attributes") or {}).get("to_status"),
         (event.get("attributes") or {}).get("from_status"),
         (event.get("attributes") or {}).get("points"),
         (event.get("attributes") or {}).get("change"),
         jira_analysis.event_sprint_id(event),
         (event.get("attributes") or {}).get("at_start"),
         (event.get("attributes") or {}).get("time_spent_seconds"),
         (event.get("attributes") or {}).get("log_delay_seconds"),
         (event.get("attributes") or {}).get("log_delay_bucket"))
        for event in want_story.events
    ]
    check(f"story events (full, {want_story.key})", rust_by_story[sample], want_events, problems)

    # sprint links and the reduced membership
    got_links = defaultdict(list)
    for event_id, position, sprint in zip(
        stories["link_event"], stories["link_position"], stories["link_sprint"]
    ):
        got_links[event_id].append((position, sprint))
    link_problems = []
    seen = defaultdict(int)
    for event_id, story in enumerate(stories["event_story"]):
        position = seen[story]
        seen[story] += 1
        wanted = list(data.stories[story].events[position].get("sprints") or ())
        got = [sprint for _pos, sprint in sorted(got_links[event_id])]
        if got != wanted:
            link_problems.append((event_id, got, wanted))
    check("event->sprint links (full)", link_problems, [], problems)

    # the story -> PR join (analysis.jira.load's prs_by_key)
    got_story_prs = defaultdict(list)
    for story, pr_index, pr_object, repo in zip(
        stories["story_pr"], stories["story_pr_index"],
        stories["story_pr_object"], stories["story_pr_repo"],
    ):
        got_story_prs[story].append((pr_index, pr_object, repo))
    index_of = {id(state): index for index, state in enumerate(court.prs)}
    python_story_prs = [
        [(index_of[id(state)], state.pr["object_id"], state.pr["repo"])
         for state in story.prs]
        for story in data.stories
    ]
    got_story_prs = [got_story_prs[index] for index in range(len(data.stories))]
    check("story->PR join (full)", got_story_prs, python_story_prs, problems)

    # -- sprints: full equality ---------------------------------------------- #
    got_sprints = sorted(zip(
        sprints["object_id"], sprints["id"], sprints["sprint_no"],
        sprints["state"], sprints["start"], sprints["end"],
        sprints["planned_end"], sprints["goal_class"],
    ))
    python_sprints = sorted(
        (item["object_id"], item["id"], item["sprint_no"], item["state"],
         micros(item["start"]), micros(item["end"]), item["planned_end"],
         item["goal_class"])
        for item in data.sprints.values()
    )
    check("sprints (full)", got_sprints, python_sprints, problems)

    # -- business hours: 20,000 random spans --------------------------------- #
    rng = random.Random(20261225)
    starts = [micros(interval.start) for interval in court.intervals if interval.start]
    low = min(starts) - 365 * 86400 * 1_000_000
    high = micros(court.snapshot)
    person_choices = [
        None,
        *calendar.vacations.keys(),
        *sorted(set(holders["person"]))[:3],
    ]
    worst = 0.0
    exact = 0
    for _ in range(20_000):
        t1 = rng.randint(low, high)
        t2 = t1 + int(rng.random() * 90 * 86400 * 1_000_000)
        person = rng.choice(person_choices)
        dt1 = datetime(1970, 1, 1) + timedelta(microseconds=t1)
        dt2 = datetime(1970, 1, 1) + timedelta(microseconds=t2)
        want = calendar.business_hours(person, dt1, dt2)
        got = handle.business_hours(t1, t2, person)
        delta = abs(got - want)
        worst = max(worst, delta)
        exact += 1 if delta == 0 else 0
    print(f"\nbusiness_hours: 20000 spans, exact {exact}, worst |diff| {worst:.3e}")
    check("business_hours within 1e-9", worst <= 1e-9, True, problems)

    # -- a real view from the queries: rework_loops -------------------------- #
    bots = set(handle.bots)
    authors = prs["author"]
    created = prs["created"]
    rounds_per_pr = []
    pushes_by_pr = []
    excluded = {"pre_first_review": 0, "pure_rebase": 0, "push_unapprovals": 0}
    events_by_pr = defaultdict(list)
    for row in rust_events:
        events_by_pr[row[0]].append(row)
    for index in range(len(authors)):
        pr_events = events_by_pr.get(index, [])
        author = authors[index]
        opened = created[index]

        def is_review(event):
            return (
                event[1] >= opened
                and event[3] != author
                and event[3] not in bots
                and (
                    event[2] == "pr_approved"
                    or (event[2] == "comment_added" and event[16] == "review")
                )
            )

        first = next((event for event in pr_events if is_review(event)), None)
        cutoff = first[1] if first else None
        pushes = []
        unapprovals = 0
        for event in pr_events:
            if event[2] not in ("pr_pushed", "pr_unapproved"):
                continue
            if cutoff is None or event[1] < cutoff:
                excluded["pre_first_review"] += 1
                continue
            if event[2] == "pr_pushed":
                if event[4] == "pure_rebase" and not event[14]:
                    excluded["pure_rebase"] += 1
                else:
                    pushes.append(event)
            elif event[5] != "push":
                unapprovals += 1
            else:
                excluded["push_unapprovals"] += 1
        rounds_per_pr.append(len(pushes) + unapprovals)
        pushes_by_pr.append(pushes)

    check("rounds per PR (full)", rounds_per_pr, list(prs["rounds"]), problems)

    by_class = defaultdict(lambda: {"pushes": 0, "prs": set()})
    merged_rounds = []
    pairs = []
    cycle_by_rounds = defaultdict(list)
    for index, (count, pushes) in enumerate(zip(rounds_per_pr, pushes_by_pr)):
        classes = set()
        for event in pushes:
            push_class = event[4] or "other"
            by_class[push_class]["pushes"] += 1
            classes.add(push_class)
        for push_class in classes:
            by_class[push_class]["prs"].add(prs["object_id"][index])
        if prs["state"][index] == "merged" and prs["closed"][index] is not None:
            merged_rounds.append(count)
            cycle = prs["closed_hours"][index]
            if cycle is not None:
                pairs.append((float(count), cycle))
                cycle_by_rounds[count].append(cycle)
    floats = [float(value) for value in rounds_per_pr]
    view = {
        "n": len(rounds_per_pr),
        "total_rounds": sum(rounds_per_pr),
        "mean_rounds": round(sum(rounds_per_pr) / len(rounds_per_pr), 2),
        "median_rounds": median(floats),
        "median_rounds_merged": median([float(value) for value in merged_rounds]),
        "median_rounds_all": median(floats),
        "p90_rounds": p90(floats),
        "prs_over_target": sum(1 for value in rounds_per_pr if value > rules.REVIEW_ROUND_CAP_TARGET),
        "prs_over_max": sum(1 for value in rounds_per_pr if value > rules.MAX_REVIEW_ROUNDS),
        "excess_rounds": sum(max(0, value - rules.REVIEW_ROUND_CAP_TARGET) for value in rounds_per_pr),
        "rounds_cycle_n": len(pairs),
        "rounds_cycle_correlation": pearson([x for x, _ in pairs], [y for _, y in pairs]),
        "rounds_cycle_slope_hours": slope(pairs),
        "median_cycle_by_rounds": {
            str(count): median(values) for count, values in sorted(cycle_by_rounds.items())
        },
        "excluded_pre_first_review": excluded["pre_first_review"],
        "excluded_pure_rebase": excluded["pure_rebase"],
        "excluded_push_unapprovals": excluded["push_unapprovals"],
        "by_push_class": {
            name: {"pushes": entry["pushes"], "prs": len(entry["prs"])}
            for name, entry in sorted(by_class.items())
        },
    }
    python_view = rules.rework_loops(court, window)
    print("\nrework_loops from the queries:")
    for key, value in view.items():
        check(f"view {key}", value, python_view.get(key), problems)

    # -- sizes and latency --------------------------------------------------- #
    print("\nquery sizes and warm latency:")
    sizes = {
        "event_rows": (len(events["ts"]), len(events)),
        "holder_rows": (len(holders["interval"]), len(holders)),
        "story_rows": (len(stories["object_id"]), len(stories)),
        "sprint_rows": (len(sprints["object_id"]), len(sprints)),
        "pr_rows": (len(prs["object_id"]), len(prs)),
    }
    for name, (rows, columns) in sizes.items():
        seconds = timings[name][0]
        print(f"  {name:14} {rows:8} rows x {columns:2} cols   {seconds*1e3:7.1f} ms")

    print("\nvalues: " + ("EQUAL" if not problems else f"{len(problems)} DIFFERENCES"))
    return 0 if not problems else 1


if __name__ == "__main__":
    raise SystemExit(main())
