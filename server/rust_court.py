"""A court object rebuilt from the extension's columns.

The policy lab (`analysis.simulation`) is stdlib-only Monte Carlo over a small
court surface: per-PR `pr` rows and events, the interval hours, the sentinel
set, `business_hours`, the window, and the calendar's day table. This module
fetches those columns from the extension once and presents a real
`ballcourt.BallCourt`, so every helper the lab calls (`rules.cycle_time`,
`rules.flow_efficiency`, `stack.build`, `ballcourt.first_review`) works
unchanged — the point is the *source*, not a re-implementation.

What it materialises, honestly:

* every PR row (1,315 in the reference store) — the stack-depth census reads
  the whole store, not the window's cohort;
* the window cohort's intervals, events and holder hours — the lab only reads
  the cohort's own timelines, so non-cohort PRs carry none.

At the reference store's 1882-day window that is the same objects
`ballcourt.load` builds (~35k intervals, ~45k events), so the adapter costs
about what the Python court costs; it buys the migration direction, not time.

The court's cheap half (`shell`) is separate: the snapshot, the calendar, the
sentinel/bot sets, the forge facts and the event count are in-memory handle
getters, so `StoreInputs.court` answers those without materialising a row.
`build` starts from the same shell and fills the graph into it, so a reader
that saw the cheap values and a reader that built the court get one answer.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from analysis import ballcourt

_EPOCH = datetime(1970, 1, 1)
_MICRO = timedelta(microseconds=1)


def _micros(value: datetime) -> int:
    return (value - _EPOCH) // _MICRO


def _dt(micros: int) -> datetime:
    return _EPOCH + timedelta(microseconds=micros)


class _CalendarShim:
    """The day table the lab reads, priced by the extension's own calendar."""

    __slots__ = ("_handle", "default_window", "_id", "_description")

    def __init__(self, handle, info: dict) -> None:
        self._handle = handle
        window = info.get("default_window")
        self.default_window = (
            (int(window[0]), int(window[1])) if window else None
        )
        self._id = info.get("id") or "none"
        self._description = info.get("description") or ""

    def calendar_id(self) -> str:
        return self._id

    def describe(self) -> str:
        return self._description

    def business_hours(self, person, t1, t2) -> float:
        if t1 is None or t2 is None or t2 <= t1:
            return 0.0
        return self._handle.business_hours(_micros(t1), _micros(t2), person)

    def summary(self) -> dict:
        """`Calendar.summary` over the extension's day table.

        `annotation_view.calendar_spans` reads the holiday table and the
        vacations; `overrides`/`sources` are not retained by the extension's
        loader and come back empty (no reader on this path asks for them).
        """
        return self._handle.calendar_summary()

    def vacation_list(self) -> list[dict]:
        return self.summary().get("vacations") or []

    def day_bounds(self, start, end):
        """`Calendar.day_bounds` over the extension's day table."""
        begin, finish = self._handle.day_bounds(
            start.isoformat(), end.isoformat())
        return _dt(begin), _dt(finish)

    def working_days(self, person, start, end, ignore_vacations=False) -> int:
        """`Calendar.working_days` over the shim's day table.

        The sprint page's business-days-left and the digest's calendar math
        both pass ``person=None``, which is the default window; the extension
        prices that walk. A per-person day table (vacations) is not exposed
        here — no caller on this path asks for one.
        """
        return self._handle.working_days(start.isoformat(), end.isoformat())


def _events(columns) -> dict[str, list]:
    """The window cohort's events as the loader's dicts, per PR object id."""
    out: dict[str, list] = {}
    count = len(columns["ts"])
    stamps = columns["ts"]
    object_ids = columns["object_id"]
    keys = columns["key"]
    activities = columns["activity"]
    actors = columns["actor"]
    kinds = columns["comment_kind"]
    approvals_lost = columns["approvals_lost"]
    # the attribute keys the court's projections read; a value is present only
    # when the column carries one
    attribute_columns = [
        (key, columns[key])
        for key in ("push_class", "cause", "to_status", "from_status", "change",
                    "severity", "result", "state", "points", "sentinel",
                    "thread_outcome", "comment_kind")
    ]
    for index in range(count):
        attributes: dict = {}
        for key, column in attribute_columns:
            value = column[index]
            if value is not None:
                attributes[key] = value
        if approvals_lost[index]:
            attributes["approvals_lost"] = True
        out.setdefault(object_ids[index], []).append(
            {
                "key": keys[index],
                "_ts": _dt(stamps[index]),
                "activity": activities[index],
                "actor": actors[index],
                "comment_kind": kinds[index],
                "attributes": attributes,
            }
        )
    return out


def _holders(columns) -> tuple[dict[int, dict], dict[str, dict[int, list]]]:
    """Per-interval holder hours, and the roster/pending/approved sets.

    Both columns arrive interval-major (the extension emits them in the court's
    order), so the grouping walks each row once without hashing every index;
    that is the difference between ~110 ms and ~45 ms over 35k intervals.
    """
    hours: dict[int, dict] = {}
    last = -1
    bucket: dict = {}
    for index, person, value in zip(
        columns["interval"], columns["person"], columns["hours"]
    ):
        if index != last:
            last = index
            bucket = hours[index] = {}
        bucket[person] = value
    sets: dict[str, dict[int, list]] = {
        "ball_people": {}, "roster": {}, "pending_all": {}, "approved": {},
    }
    last = dict.fromkeys(sets, -1)
    current: dict[str, list | None] = dict.fromkeys(sets)
    for index, kind, person in zip(
        columns["set_interval"], columns["set_kind"], columns["set_person"]
    ):
        if kind not in sets:
            continue
        if index != last[kind]:
            last[kind] = index
            current[kind] = sets[kind].setdefault(index, [])
        current[kind].append(person)
    return hours, sets


def _intervals(columns, holder_rows, pr_by_id) -> list:
    hours, sets = _holders(holder_rows)
    # 35k intervals on the reference store: hoisting the column lists out of
    # the loop is the difference between a per-row dict lookup and a list
    # index, and the positional constructor skips the keyword dict.
    object_ids = columns["object_id"]
    starts = columns["start"]
    ends = columns["end"]
    authors = columns["author"]
    phases = columns["phase"]
    balls = columns["ball"]
    holders = columns["holder"]
    bys = columns["by"]
    kinds = columns["kind"]
    evidence = columns["evidence"]
    commits = columns["commits"]
    opened = columns["open"]
    values = columns["hours"]
    abandoned = columns["abandoned"]
    activities = columns["activity"]
    author_open = columns["author_open"]
    ready = columns["ready"]
    ci = columns["ci"]
    ball_people = sets["ball_people"]
    roster = sets["roster"]
    pending_all = sets["pending_all"]
    approved = sets["approved"]
    meta: dict[str, tuple] = {}
    out = []
    for index, object_id in enumerate(object_ids):
        pr_meta = meta.get(object_id)
        if pr_meta is None:
            pr = pr_by_id.get(object_id) or {}
            pr_meta = (
                pr.get("repo", ""),
                pr.get("pr_id", 0),
                tuple(pr.get("ticket_keys") or ()),
            )
            meta[object_id] = pr_meta
        out.append(
            ballcourt.Interval(
                object_id,
                pr_meta[0],
                pr_meta[1],
                pr_meta[2],
                authors[index],
                _dt(starts[index]),
                _dt(ends[index]),
                phases[index],
                balls[index],
                holders[index],
                bys[index],
                kinds[index],
                evidence[index],
                commits[index],
                opened[index],
                ball_people=tuple(ball_people.get(index, ())),
                roster=tuple(roster.get(index, ())),
                pending_all=tuple(pending_all.get(index, ())),
                approved=tuple(approved.get(index, ())),
                author_open=author_open[index],
                ready=ready[index],
                ci=ci[index],
                # the column is the rounded business hours; the property
                # rounds again, so the two agree exactly
                business_seconds=values[index] * 3600.0,
                holder_hours=hours.get(index, {}),
                abandoned=abandoned[index],
                activity=activities[index],
            )
        )
    return out


def shell(handle) -> ballcourt.BallCourt:
    """A `BallCourt` with everything but the object graph.

    The cheap half of `build`: the snapshot, the calendar shim, the sentinel and
    bot sets, the forge facts, the event count and the sentinel setting all come
    from in-memory handle getters, so this costs no row materialisation. `prs`
    and `intervals` are empty; every reader of those goes through
    `build` instead. `StoreInputs.court` answers the cheap fields from this
    object and only builds the graph on the first field it cannot.
    """
    source_facts = handle.source_facts()
    info = handle.calendar_info()
    calendar = _CalendarShim(handle, info) if info.get("available") else None
    return ballcourt.BallCourt(
        intervals=[],
        prs=[],
        snapshot=_dt(handle.snapshot),
        sentinels=set(handle.sentinels()),
        # prd/104: which forges built the store (the mixed-forge caveats)
        sources=frozenset(source_facts.get("sources") or ()),
        source_facts=dict(source_facts.get("facts") or {}),
        events=handle.events,
        calendar=calendar,
        # a broken calendar config: the payloads carry the reason (the shim has
        # no error field of its own, the court does)
        calendar_error=None if calendar is not None else info.get("error"),
        # the intervals' hours were priced by the handle with the process's own
        # sentinel-after-peers setting, read once at open
        sentinel_after_peers=handle.sentinel_after_peers,
        bots=set(handle.bots),
    )


def build(handle, window, repo: str | None = None,
          base: ballcourt.BallCourt | None = None) -> ballcourt.BallCourt:
    """A `BallCourt` for ``window=(start, end)`` from the extension's columns.

    All PR rows are fetched (the stack census is store-wide); the events, the
    intervals and the holder hours only for the window's cohort. ``repo``
    narrows the court the way `ballcourt.scope_to_repo` does — its PRs, their
    intervals and events; roles do not narrow.

    The cheap half comes from :func:`shell` (or ``base``, a shell the caller
    already built), so the values here are the ones a cheap-only reader already
    saw and a lazy reader pays the handle's getters once.
    """
    court = shell(handle) if base is None else base
    span = (_micros(window[0]), _micros(window[1]))

    prs = handle.pr_rows(None, True)
    keep = [
        index for index, row_repo in enumerate(prs["repo"])
        if repo is None or row_repo == repo
    ]
    kept_ids = {prs["object_id"][index] for index in keep}
    pr_by_id = {}
    for index in keep:
        object_id = prs["object_id"][index]
        pr_by_id[object_id] = {
            "repo": prs["repo"][index],
            "pr_id": prs["number"][index],
            "ticket_keys": list(prs["ticket_keys"][index]),
        }
    intervals = [
        interval for interval in _intervals(
            handle.interval_rows(None, span), handle.holder_rows(None, span),
            pr_by_id,
        )
        if interval.object_id in kept_ids
    ]
    events = {
        object_id: rows
        for object_id, rows in _events(handle.event_rows(None, span)).items()
        if object_id in kept_ids
    }

    bots = frozenset(court.bots)
    own: dict[str, list] = {}
    for interval in intervals:
        own.setdefault(interval.object_id, []).append(interval)
    states = []
    for index in keep:
        object_id = prs["object_id"][index]
        closed = prs["closed"][index]
        pr = {
            "object_id": object_id,
            "repo": prs["repo"][index],
            "pr_id": prs["number"][index],
            "ticket_keys": list(prs["ticket_keys"][index]),
            "actor": prs["author"][index],
            "state": prs["state"][index],
            "created_ts": _dt(prs["created"][index]),
            "closed_ts": _dt(closed) if closed is not None else None,
            "source_ref": prs["source_ref"][index],
            "target_ref": prs["target_ref"][index],
            "lines_added": prs["lines_added"][index],
            "lines_removed": prs["lines_removed"][index],
        }
        states.append(
            ballcourt.PRState(
                pr=pr,
                events=events.get(object_id, []),
                # only the length is read (one canonical commit count)
                commits=[0] * prs["commits"][index],
                # the columns arrive in the court's start order, so each PR's
                # list is already the order `load` sorts into
                intervals=own.get(object_id, []),
                bots=bots,
            )
        )

    court.intervals = sorted(
        intervals, key=lambda interval: (interval.start, interval.object_id)
    )
    court.prs = states
    # `ballcourt.scope_to_repo` re-counts the scoped log as the sum of its PRs'
    # events, so a repo-scoped adapter must not quote the whole store's size
    # (found by tests/test_rust_large_fixture.py).
    court.events = (
        handle.events if repo is None
        else sum(len(rows) for rows in events.values())
    )
    return court


class _MiniPr:
    """The one thing `query_layer._store_floor` reads off a court's PRs."""

    __slots__ = ("pr",)

    def __init__(self, created) -> None:
        # `query_facts.context` files each PR's tickets; one synthetic row with
        # the store's floor keeps the floor and adds no facts.
        self.pr = {
            "object_id": "PR:store-floor",
            "created_ts": created,
            "ticket_keys": [],
        }


class SampleCourt:
    """A court stub for a sample-only query: the snapshot and the floor.

    Every metric in such a document is answered by the extension's samples, so
    no court walk is read beyond `snapshot` (validation, buckets) and the
    earliest instant (the all-time label). The PR list is one synthetic row so
    `_store_floor` reports the store's own floor, not a fabricated one.
    """

    __slots__ = (
        "snapshot", "prs", "intervals", "bots", "sentinels", "calendar",
    )

    def __init__(self, snapshot, floor=None, calendar: bool = True) -> None:
        self.snapshot = snapshot
        self.prs = [_MiniPr(floor)] if floor is not None else []
        self.intervals = []
        self.bots = frozenset()
        self.sentinels = frozenset()
        # `query_layer._basis` asks only whether a calendar exists; a
        # sample-only document never prices a span itself.
        self.calendar = _CALENDAR_MARK if calendar else None


class _CalendarMark:
    """A calendar's presence, for the 'business hours' basis label."""

    __slots__ = ()


_CALENDAR_MARK = _CalendarMark()


def sample_court(snapshot, floor=None, calendar: bool = True) -> SampleCourt:
    return SampleCourt(snapshot, floor, calendar)
