"""Business-hours calendar (prd/19): working hours, holidays, vacations.

Wall-clock waits overstate latency — nights and weekends dominate a review
queue — so every "hours waited" number is converted to **business hours** with
a per-person calendar:

    config/calendar.default.yaml      committed: one timezone, the default
                                      working window, Estonian public holidays
                                      (24 Dec and 31 Dec are half-days)
    data/<tenant>/calendar.yaml       user-editable: per-person `overrides`,
                                      extra `holidays`, per-person `vacations`

The tenant file *extends* the default (same key wins, vacations accumulate), so
a tenant never has to restate the national holidays.

The computation is one function:

    business_hours(person, t1, t2)
        = sum over local days in [t1, t2) of the person's working window,
          minus their vacations, minus holidays (a half-day keeps the first
          half of the window)

`person` is a pseudonym (or ``None`` for an unattributed/queue wait, which uses
the default window). No calendar configured at all means the caller falls back
to wall-clock hours — the old behaviour, labelled as such.

Out of scope (prd/19): per-person timezones (one ``timezone`` for now) and
non-Estonian holidays (add them in the tenant file).

Read-only, like the rest of ``analysis/``: it reads YAML config files, never the
store, and never a raw name — a person is a pseudonym in both places.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

try:  # PyYAML is the only dependency; a missing one is a clear error, not a crash
    import yaml
except ImportError:  # pragma: no cover - the venv installs it (requirements.txt)
    yaml = None

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = REPO_ROOT / "config" / "calendar.default.yaml"
TENANT_FILE = "calendar.yaml"

FULL = "full"
HALF = "half"
HOLIDAY_KINDS = (FULL, HALF)

#: Upper bound on one day table's running totals, memoised per instant. The real
#: payloads ask about tens of thousands of instants; the cap only exists so a
#: client that sweeps arbitrary windows cannot grow one dict without limit.
HOURS_CACHE_SIZE = 200_000

# "09:00–17:00", "09:00-17:00", "9-17", "12:00 — 20:00" (the PRD writes an en dash)
_WINDOW_RE = re.compile(
    r"^\s*(\d{1,2})(?::(\d{2}))?\s*[-–—]\s*(\d{1,2})(?::(\d{2}))?\s*$"
)
_OFF = {"off", "none", "closed", "false", "no"}


class CalendarError(ValueError):
    """A calendar config file is malformed; the message names the file and key."""


# --------------------------------------------------------------------------- #
# parsing primitives
# --------------------------------------------------------------------------- #
def _minutes(hour: int, minute: int, where: str) -> int:
    if not (0 <= hour <= 24) or not (0 <= minute <= 59):
        raise CalendarError(f"{where}: {hour:02d}:{minute:02d} is not a time of day")
    value = hour * 60 + minute
    if value > 24 * 60:
        raise CalendarError(f"{where}: the time is past midnight")
    return value


def parse_window(value, where: str = "working_hours") -> tuple[int, int] | None:
    """``"09:00–17:00"`` -> ``(540, 1020)`` minutes; ``"off"`` -> ``None``."""
    if value is None:
        return None
    if isinstance(value, (list, tuple)) and len(value) == 2:
        start = _minutes(int(value[0]), 0, where)
        end = _minutes(int(value[1]), 0, where)
    elif isinstance(value, str):
        text = value.strip()
        if text.lower() in _OFF:
            return None
        match = _WINDOW_RE.match(text)
        if not match:
            raise CalendarError(
                f"{where}: {value!r} is not a working window like '09:00–17:00'"
            )
        start = _minutes(int(match.group(1)), int(match.group(2) or 0), where)
        end = _minutes(int(match.group(3)), int(match.group(4) or 0), where)
    else:
        raise CalendarError(f"{where}: {value!r} is not a working window")
    if end <= start:
        raise CalendarError(
            f"{where}: {value!r} ends before it starts (cross-midnight shifts are out of scope)"
        )
    return start, end


def _parse_date(value, where: str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value.strip())
        except ValueError:
            raise CalendarError(f"{where}: {value!r} is not an ISO date (YYYY-MM-DD)") from None
    raise CalendarError(f"{where}: {value!r} is not a date")


def _parse_month_day(value, where: str) -> tuple[int, int]:
    text = str(value).strip()
    match = re.match(r"^(\d{1,2})-(\d{1,2})$", text)
    if not match:
        raise CalendarError(f"{where}: {value!r} is not a month-day like '12-24'")
    month, day = int(match.group(1)), int(match.group(2))
    try:
        date(2000, month, day)  # leap year: 02-29 is legal
    except ValueError:
        raise CalendarError(f"{where}: {value!r} is not a calendar day") from None
    return month, day


def easter_sunday(year: int) -> date:
    """Anonymous Gregorian algorithm — Easter is the one moving holiday we need."""
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    ell = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * ell) // 451
    month, day = divmod(h + ell - 7 * m + 114, 31)
    return date(year, month, day + 1)


def _fmt_window(window: tuple[int, int] | None) -> str:
    if window is None:
        return "off"
    return f"{window[0] // 60:02d}:{window[0] % 60:02d}-{window[1] // 60:02d}:{window[1] % 60:02d}"


# --------------------------------------------------------------------------- #
# integer day arithmetic
# --------------------------------------------------------------------------- #
#: Microseconds in a second: the day tables count every instant in whole µs.
_MICRO = 1_000_000
#: Microseconds in an hour: a running total is in µs and a call divides once.
_HOUR_US = 3_600_000_000
#: Microseconds in a day: the unit a local reading is cut into days with.
_DAY_US = 86_400_000_000
#: ``date(1970, 1, 1).toordinal()`` — the epoch the day tables count from.
_EPOCH_ORDINAL = 719_163
#: How many days one table's running total may span. The real payloads cover a
#: few years; the cap only stops a client that sweeps arbitrary centuries from
#: growing a table without limit (such a call walks its days instead).
PREFIX_MAX_DAYS = 4_000
#: ``dict.get`` cannot tell an offset that does not move from a day that has not
#: been looked at yet — ``None`` is an answer here.
_NO_DAY = object()


class _TooWide(Exception):
    """The running total would outgrow :data:`PREFIX_MAX_DAYS`; walk instead."""


def _wall_us(stamp: datetime) -> int:
    """``stamp``'s wall-clock reading, in integer microseconds since the epoch.

    Wall clock, not elapsed time: two aware datetimes in one zone subtract to
    their *wall-clock* difference, and a wall reading is the number that
    reproduces it. Naive on purpose — ``1 Jan 1970 00:00`` is zero in every zone.
    """
    return (
        (stamp.toordinal() - _EPOCH_ORDINAL) * 86_400
        + stamp.hour * 3_600 + stamp.minute * 60 + stamp.second
    ) * _MICRO + stamp.microsecond


def _offset_us(stamp: datetime) -> int:
    """``stamp``'s UTC offset in integer microseconds (0 when it carries none).

    Absolute µs = wall µs − offset µs, which is how an aware datetime becomes
    the instant a ``max``/``min`` between two of them compares.
    """
    offset = stamp.utcoffset()
    if offset is None:
        return 0
    return _delta_us(offset)


def _delta_us(offset: timedelta) -> int:
    """A UTC offset as integer microseconds."""
    return (offset.days * 86_400 + offset.seconds) * _MICRO + offset.microseconds


def _clipped_end(slot, end_abs: int, end_wall: int) -> int:
    """Microseconds of one day's window up to ``end``: a running total's last share.

    That is ``min(window_end, end) - window_start``, or nothing when ``end`` does
    not reach the window. The comparison is between instants, the length between
    wall clocks, and on a tie the window's own end wins — which is what ``min``
    does with the aware datetimes this used to be given.
    """
    window_abs0, window_abs1, window_wall0, window_wall1 = slot[0], slot[1], slot[2], slot[3]
    if window_abs1 <= end_abs:
        high_abs, high_wall = window_abs1, window_wall1
    else:
        high_abs, high_wall = end_abs, end_wall
    if high_abs <= window_abs0:
        return 0
    return high_wall - window_wall0


@dataclass
class _DayTable:
    """One (window, vacations) pair's days, as integers.

    ``rows[i]`` is the working window of day ``base + i`` as
    ``(abs0, abs1, wall0, wall1)`` — its ends as *absolute* and *wall-clock*
    microseconds since the epoch — or ``None`` when nobody works that day.
    Aware datetimes compare as instants and subtract as wall clocks, so those
    four integers answer the same questions without building a datetime per day
    — the day walk was 1.2 s of an /api/insights payload.

    ``cum[i]`` is the microseconds worked on the days *before* ``base + i``, so
    the days before a timestamp cost one subtraction instead of a walk. Both
    lists are indexed by the day's distance from ``base``: a stamp's day is two
    list reads, with no dict and no per-day arithmetic in between. Every entry
    is a whole number of microseconds, which keeps a difference of two exact;
    the seconds are the caller's one division at the end.

    ``total`` memoises that running total per timestamp (see ``_seconds_before``);
    it is dropped whenever ``base`` moves, since its entries are relative to it.

    A table belongs to one ``(window, days_off)`` pair, so it carries the pair it
    was built for and a caller needs nothing else to price a day.
    """

    rows: list = field(default_factory=list)
    cum: list = field(default_factory=list)
    total: dict = field(default_factory=dict)
    base: int = 0
    window: tuple[int, int] | None = None
    days_off: tuple = ()


@dataclass(frozen=True)
class _Holiday:
    kind: str
    name: str | None = None


# --------------------------------------------------------------------------- #
# the calendar
# --------------------------------------------------------------------------- #
@dataclass
class Calendar:
    """One timezone, a default window, per-person overrides, holidays, vacations."""

    timezone: str
    default_window: tuple[int, int] | None
    weekdays: frozenset[int]
    overrides: dict[str, tuple[int, int] | None] = field(default_factory=dict)
    dated_holidays: dict[date, _Holiday] = field(default_factory=dict)
    recurring_holidays: dict[tuple[int, int], _Holiday] = field(default_factory=dict)
    vacations: dict[str, list[tuple[date, date]]] = field(default_factory=dict)
    sources: tuple[str, ...] = ()
    _tz: ZoneInfo = field(default=None, repr=False, compare=False)  # type: ignore[assignment]
    _cache: dict = field(default_factory=dict, repr=False, compare=False)
    # A day's window is a pure function of (window, vacations, day) — see
    # ``_window_on`` — and the day walk rebuilt it 576k times per payload. One
    # ``_DayTable`` per (window, vacations) pair holds those days as integers, so
    # every person on the default window shares one table. The calendar itself is
    # cached per calendar file version by the server (``_calendar_for``), so an
    # edit to a calendar config drops every table with it — a store reload does
    # not, and need not: the answer depends on the config, never on the store.
    _day_tables: dict = field(default_factory=dict, repr=False, compare=False)
    # One probe per UTC day: the offset in force through it, or ``None`` when it
    # moves (two days a year). A local reading is an instant plus that offset, so a
    # day that agrees at its start, middle and end prices a stamp without touching
    # ZoneInfo at all — see ``_probe_day``.
    _day_offsets: dict = field(default_factory=dict, repr=False, compare=False)
    # ...and the table a person resolves to, so a call does not have to look their
    # window and vacations up again (they cannot change while this calendar lives).
    # Two maps, because ``ignore_vacations`` prices a person who has a vacation as
    # if they never booked it: a different (window, vacations) pair, a different
    # table, and a call that should not have to branch twice to find the one it
    # wants.
    _person_tables: dict = field(default_factory=dict, repr=False, compare=False)
    _person_tables_ignoring_vacations: dict = field(
        default_factory=dict, repr=False, compare=False
    )
    # One payload can be answered by several request threads at once (the route's
    # sync handlers run in a thread pool), and a day table is built lazily: a
    # half-built running total, or a base moved under another thread's feet, would
    # change a number. So one computation holds this lock from the memo miss on.
    _lock: threading.Lock = field(
        default_factory=threading.Lock, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        if self._tz is None:
            try:
                self._tz = ZoneInfo(self.timezone)
            except Exception:  # noqa: BLE001 - unknown tz is a config error
                raise CalendarError(
                    f"timezone {self.timezone!r} is not a known IANA timezone"
                ) from None

    # -- identity ----------------------------------------------------------- #
    def calendar_id(self) -> str:
        """A short fingerprint of the *merged* calendar (prd/44 DES-5).

        The calendar is a third input to every business-hours number, next to
        the store and the classifier. A saved report, a "Copy as Markdown" or an
        exported chart names this id, so the figure can be re-derived after a
        vacation/holiday edit — and a changed id is the proof that the edit was
        material. It hashes the semantic config only (never file paths), so a
        move/rename of the same calendar does not move a number's identity.
        """
        payload = {
            "timezone": self.timezone,
            "default_window": list(self.default_window) if self.default_window else None,
            "weekdays": sorted(self.weekdays),
            "overrides": {
                person: list(window) if window else None
                for person, window in sorted(self.overrides.items())
            },
            "dated_holidays": [
                [day.isoformat(), entry.kind, entry.name]
                for day, entry in sorted(self.dated_holidays.items())
            ],
            "recurring_holidays": [
                [f"{month:02d}-{day:02d}", entry.kind, entry.name]
                for (month, day), entry in sorted(self.recurring_holidays.items())
            ],
            "vacations": {
                person: [[start.isoformat(), end.isoformat()] for start, end in ranges]
                for person, ranges in sorted(self.vacations.items())
            },
        }
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        return hashlib.sha256(encoded).hexdigest()[:12]

    # -- queries ------------------------------------------------------------ #
    @property
    def hours_mode(self) -> str:
        return "business"

    def window_for(self, person: str | None) -> tuple[int, int] | None:
        """The person's working window: their override, else the default."""
        if person is not None and person in self.overrides:
            return self.overrides[person]
        return self.default_window

    def holiday_for(self, day: date) -> _Holiday | None:
        hit = self.dated_holidays.get(day)
        if hit is not None:
            return hit
        return self.recurring_holidays.get((day.month, day.day))

    def on_vacation(self, person: str | None, day: date) -> bool:
        if person is None:
            return False
        return any(start <= day <= end for start, end in self.vacations.get(person, ()))

    def working_days(self, person: str | None, start: date, end: date,
                     ignore_vacations: bool = False) -> int:
        """Working days in the inclusive date range (for the vacation signal)."""
        total = 0
        day = start
        while day <= end:
            if self._window_for_day(person, day, ignore_vacations) is not None:
                total += 1
            day += timedelta(days=1)
        return total

    def day_bounds(self, start: date, end: date) -> tuple[datetime, datetime]:
        """``[start 00:00, end+1 00:00)`` local time, as naive UTC (store convention)."""
        begin = self._at(start, 0)
        finish = self._at(end + timedelta(days=1), 0)
        return (
            begin.astimezone(timezone.utc).replace(tzinfo=None),
            finish.astimezone(timezone.utc).replace(tzinfo=None),
        )

    def business_hours(self, person: str | None, t1: datetime, t2: datetime,
                       ignore_vacations: bool = False) -> float:
        """The person's working hours inside ``[t1, t2)``, in hours.

        ``t1``/``t2`` are the naive-UTC timestamps the store holds; they are
        converted to the calendar's timezone before the day walk. Vacations and
        full holidays contribute nothing, a half-day keeps the first half of the
        window, weekends are excluded by ``weekdays``.

        ``ignore_vacations`` prices the time the person *would* have worked had
        they not been away — what the vacation-blocking signal needs, since a
        vacation's own business hours are zero by definition.

        A call is two lookups in the person's running totals (see
        ``_seconds_before``), and ``_price`` computes whatever is missing from
        them: the day walk that used to run here was 576,741 iterations per
        payload. There is no memo of the *pair* on top: what repeats inside a
        payload is the instant, not the pair — the /api/insights load asks 91,778
        spans about 37,430 instants and only three of its pairs are asked twice —
        so a per-pair dict would add a key of two datetimes and its hash to every
        call and answer almost none of them. Memoising the instants is what makes
        a repeated call two dictionary reads.
        """
        if t1 is None or t2 is None or t2 <= t1:
            return 0.0
        table = (self._person_tables_ignoring_vacations if ignore_vacations
                 else self._person_tables).get(person)
        if table is None:
            table = self._table_for(person, ignore_vacations)
        total = table.total         # cleared in place, never replaced
        before = total.get(t1)
        if before is None:
            return self._price(table, t1, t2)
        after = total.get(t2)
        if after is None:
            return self._price(table, t1, t2)
        return (after - before) / _HOUR_US

    def _price(self, table: _DayTable, t1: datetime, t2: datetime) -> float:
        """``(F(t2) - F(t1))`` in hours, computing and memoising what is missing.

        This is the 38 % of the /api/insights spans whose two instants are not both
        known yet, and it keeps the whole of their arithmetic: the day table is
        built lazily beneath it, so one computation holds the lock from here on.

        A bound with a fraction of a second needs no special case. The running
        totals are integer microseconds (``_seconds_before`` folds the stamp's
        own microseconds in), and every day's window is a whole number of
        minutes, so ``F(t2) - F(t1)`` is exact for a fractional bound too. The
        day walk that used to price these was a leftover from the seconds era,
        and it is uncached: on the real store its 245 fractional spans per
        request (every story priced against the snapshot's microseconds) cost
        0.107 s of ``waiting_time_decomposition`` on every call.
        """
        total = table.total         # cleared in place, never replaced
        try:
            # One computation at a time: the running totals are built lazily
            # beneath this, and a half-built one read by another thread would
            # change a number.
            with self._lock:
                # Earlier bound first — it can move the table's base, and both
                # totals must be relative to one.
                before = total.get(t1)
                if before is None:
                    before = self._seconds_before(table, t1)
                after = total.get(t2)
                if after is None:
                    after = self._seconds_before(table, t2)
        except _TooWide:
            return self._walk(table, self._local(t1), self._local(t2)) / 3600.0
        return (after - before) / _HOUR_US

    def _seconds_before(self, table: _DayTable, stamp: datetime) -> int:
        """Microseconds worked before ``stamp``, from the table's base.

        The running total a query needs, memoised per timestamp: a payload asks
        about a given instant (a PR's creation, a story's transition) far more
        often than about a given pair, so this is the cache that pays. Its
        difference is the answer — ``F(t2) - F(t1)`` — because

            working[t1, t2) = (whole days before t2 + t2's day up to t2)
                            - (whole days before t1 + t1's day up to t1)

        and every term is a whole number of microseconds — a fractional second in
        a bound is just more microseconds — so no rounding depends on the order
        the days were added in.

        The conversion is integer arithmetic on the stamp's own fields: a naive
        bound *is* an instant here, so its UTC day and its time of day are four
        field reads, and the local reading is those plus the offset
        ``_probe_day`` holds for the day — no datetime built, and ``_local``
        only runs on a day whose offset moves.
        """
        if stamp.tzinfo is None:
            utc_day = stamp.toordinal() - _EPOCH_ORDINAL
            time_of_day = (((stamp.hour * 60 + stamp.minute) * 60 + stamp.second)
                           * _MICRO + stamp.microsecond)
            absolute = utc_day * _DAY_US + time_of_day
        else:
            absolute = _wall_us(stamp) - _offset_us(stamp)
            utc_day = absolute // _DAY_US
            time_of_day = absolute - utc_day * _DAY_US
        offset = self._day_offsets.get(utc_day, _NO_DAY)
        if offset is _NO_DAY:
            offset = self._probe_day(utc_day)
        if offset is None:
            # A day whose offset moves: its local reading is not one addition.
            local = self._local(stamp)
            wall = _wall_us(local)
            ordinal = local.toordinal()
        else:
            time_of_day += offset
            if time_of_day < 0:
                local_day = utc_day - 1
                time_of_day += _DAY_US
            elif time_of_day >= _DAY_US:
                local_day = utc_day + 1
                time_of_day -= _DAY_US
            else:
                local_day = utc_day
            wall = local_day * _DAY_US + time_of_day
            ordinal = local_day + _EPOCH_ORDINAL
        index = ordinal - table.base
        rows = table.rows
        if index < 0 or index >= len(rows):
            self._grow(table, ordinal)
            index = ordinal - table.base
            rows = table.rows
        value = table.cum[index]
        row = rows[index]
        if row is not None:
            window0 = row[2]
            if row[4] is not None and row[4] == offset:
                # The bound and the window are read in one offset, so the wall
                # clocks subtract directly and a tie goes to the window's own end,
                # which is what ``_clipped_end`` decides with four integers.
                if wall > window0:
                    value += (row[3] if row[3] < wall else wall) - window0
            else:
                value += _clipped_end(row, absolute, wall)
        if len(table.total) >= HOURS_CACHE_SIZE:
            table.total.clear()
        table.total[stamp] = value
        return value

    def _probe_day(self, day: int) -> int | None:
        """The UTC offset in force through UTC day ``day``, or ``None`` if it moves.

        A local wall reading is an instant plus the offset in force at that
        instant, so a day whose offset never moves turns a bound into two integer
        additions — no ZoneInfo lookup, no datetime, and the ``_wall_us`` of the
        local reading comes for free. "Never moves" is measured, not assumed: the
        day must agree with itself at its first microsecond, its middle and its
        last. A zone that changed offset twice inside one UTC day and returned to
        the first value would slip through, which nothing in the tz database does;
        a day that disagrees is stored as ``None`` and priced exactly as before.
        """
        start = day * _DAY_US
        first = self._offset_at(start)
        if (self._offset_at(start + _DAY_US // 2) == first
                and self._offset_at(start + _DAY_US - 1) == first):
            offset: int | None = first
        else:
            offset = None
        if len(self._day_offsets) >= HOURS_CACHE_SIZE:
            self._day_offsets.clear()
        self._day_offsets[day] = offset
        return offset

    def _offset_at(self, micros: int) -> int:
        """The offset in force at an instant (µs since the epoch), in µs."""
        # Whole seconds are enough to place a probe, and ``fromtimestamp`` gives
        # the local reading of one instant in a single call.
        return _offset_us(datetime.fromtimestamp(micros // _MICRO, self._tz))

    def _walk(self, table: _DayTable, start: datetime, end: datetime) -> float:
        """The day-by-day sum, the fallback when a running total would outgrow it.

        Reached only through ``_TooWide``: a span so wide that the day table
        would pass ``PREFIX_MAX_DAYS``. Reads the days directly rather than
        through the running total: a walk is the reference the tables are checked
        against, so it must not depend on a base, a limit, or a memo it would have
        to invalidate — it touches nothing.
        """
        start_wall = _wall_us(start)
        end_wall = _wall_us(end)
        start_abs = start_wall - _offset_us(start)
        end_abs = end_wall - _offset_us(end)
        seconds = 0.0
        ordinal = start.toordinal()
        last = end.toordinal()
        while ordinal <= last:
            row = self._day_row(table, ordinal)
            if row is not None:
                window_abs0, window_abs1, window_wall0, window_wall1 = row[:4]
                if window_abs0 >= start_abs:
                    low_abs, low_wall = window_abs0, window_wall0
                else:
                    low_abs, low_wall = start_abs, start_wall
                if window_abs1 <= end_abs:
                    high_abs, high_wall = window_abs1, window_wall1
                else:
                    high_abs, high_wall = end_abs, end_wall
                if high_abs > low_abs:
                    seconds += (high_wall - low_wall) / _MICRO
            ordinal += 1
        return seconds

    def _table_for(self, person: str | None, ignore_vacations: bool) -> _DayTable:
        """The day table of this person's (window, vacations) pair, on first use.

        Deliberately not under the lock: two threads that resolve one person at
        the same moment can each build a table, and the loser's is dropped. Both
        answer the same numbers — a day's window is a pure function of (window,
        vacations, day) — so the race costs a rebuild, never a wrong answer. What
        must not interleave is the *inside* of a table, which ``_price`` holds the
        lock for.
        """
        window = self.window_for(person)
        days_off = () if ignore_vacations else tuple(self.vacations.get(person) or ())
        pair = (window, days_off)
        table = self._day_tables.get(pair)
        if table is None:
            table = self._day_tables[pair] = _DayTable(window=window, days_off=days_off)
        if ignore_vacations:
            self._person_tables_ignoring_vacations[person] = table
        else:
            self._person_tables[person] = table
        return table


    def _grow(self, table: _DayTable, ordinal: int) -> None:
        """Build ``table`` up to ``ordinal``.

        The days are built from the first call's year outward, one row and one
        running total per day, so a table only ever holds days somebody asked
        about. A query that precedes the base rebases it (the totals memoised
        against the old base go with it).
        """
        index = ordinal - table.base
        if index < 0 or not table.cum:
            # Start at a year boundary: a client walking backwards a day at a
            # time then does not shift the base — and rebuild — on every call.
            # A moved base invalidates the totals memoised against the old one.
            table.base = date(date.fromordinal(ordinal).year, 1, 1).toordinal()
            table.rows = []
            table.cum = [0]
            table.total.clear()
            index = ordinal - table.base
        if index > PREFIX_MAX_DAYS:
            raise _TooWide
        rows = table.rows
        cum = table.cum
        while len(rows) <= index:
            row = self._day_row(table, table.base + len(rows))
            rows.append(row)
            cum.append(cum[-1] + (0 if row is None else row[3] - row[2]))

    def _day_row(self, table: _DayTable,
                 ordinal: int) -> tuple[int, int, int, int, int | None] | None:
        """One day's window as ``(abs0, abs1, wall0, wall1, offset)``, or ``None``.

        Built from integers: the window's wall readings are the day's first
        microsecond plus its minutes, so only the two offsets need the timezone.
        """
        day = date.fromordinal(ordinal)
        span = self._window_of(table.window, day, table.days_off)
        if span is None:
            return None
        day_us = (ordinal - _EPOCH_ORDINAL) * _DAY_US
        begin_wall = day_us + span[0] * 60 * _MICRO
        finish_wall = day_us + span[1] * 60 * _MICRO
        begin_offset = self._wall_offset(day, span[0])
        finish_offset = self._wall_offset(day, span[1])
        # The offset the window was built in, when both ends share one: a bound
        # priced in that same offset compares wall clocks directly (see
        # ``_seconds_before``). A window that straddles a transition has no such
        # reading and says so.
        offset = begin_offset if begin_offset == finish_offset else None
        return (begin_wall - begin_offset, finish_wall - finish_offset,
                begin_wall, finish_wall, offset)


    def describe(self) -> str:
        """One sentence for the API ``assumption`` field."""
        if self.default_window is None:
            hours = "no working window (24/7)"
        else:
            hours = f"Mon–Fri {_fmt_window(self.default_window)}" if self.weekdays == frozenset(
                range(1, 6)
            ) else f"{_fmt_window(self.default_window)}"
        return (
            f"business hours ({hours} {self.timezone}; holidays and vacations excluded)"
        )

    def summary(self) -> dict:
        """The effective calendar, for ``GET /api/calendar``."""
        return {
            "hours_mode": self.hours_mode,
            "calendar_id": self.calendar_id(),
            "timezone": self.timezone,
            "weekdays": sorted(self.weekdays),
            "working_hours": {"default": _fmt_window(self.default_window)},
            "overrides": {person: _fmt_window(window) for person, window in sorted(self.overrides.items())},
            "holidays": {
                "dated": [
                    {"date": day.isoformat(), "type": entry.kind, "name": entry.name}
                    for day, entry in sorted(self.dated_holidays.items())
                ],
                "recurring": [
                    {
                        "month_day": f"{month:02d}-{day:02d}",
                        "type": entry.kind,
                        "name": entry.name,
                    }
                    for (month, day), entry in sorted(self.recurring_holidays.items())
                ],
                "count": len(self.dated_holidays) + len(self.recurring_holidays),
            },
            "vacations": self.vacation_list(),
            "sources": list(self.sources),
            "assumption": self.describe(),
        }

    def vacation_list(self) -> list[dict]:
        """Every vacation period, sorted, with its working days."""
        rows = []
        for person, ranges in self.vacations.items():
            for start, end in ranges:
                rows.append({
                    "person": person,
                    "start": start.isoformat(),
                    "end": end.isoformat(),
                    "days": (end - start).days + 1,
                    # working days the vacation covers: the time it costs
                    "business_days": self.working_days(
                        person, start, end, ignore_vacations=True
                    ),
                })
        rows.sort(key=lambda row: (row["start"], row["person"]))
        return rows

    # -- internals ---------------------------------------------------------- #
    def _local(self, stamp: datetime) -> datetime:
        tz = self._tz
        if stamp.tzinfo is None:
            # ``fromutc`` is what ``astimezone`` does with the bound attached to UTC,
            # without reading an offset back off the stamp first: a naive bound is
            # UTC here, so its wall reading is already the instant.
            return tz.fromutc(stamp.replace(tzinfo=tz))
        return stamp.astimezone(tz)

    def _window_for_day(
        self, person: str | None, day: date, ignore_vacations: bool = False
    ) -> tuple[datetime, datetime] | None:
        """The person's working window on ``day`` as aware local datetimes."""
        key = (person, day, ignore_vacations)
        if key in self._cache:
            return self._cache[key]
        result = self._window_on(
            self.window_for(person), day,
            () if ignore_vacations else self.vacations.get(person, ()),
        )
        self._cache[key] = result
        return result

    def _window_on(
        self, window: tuple[int, int] | None, day: date, days_off
    ) -> tuple[datetime, datetime] | None:
        """``window`` on ``day`` as aware local datetimes, holidays and days off applied."""
        span = self._window_of(window, day, days_off)
        if span is None:
            return None
        return (self._at(day, span[0]), self._at(day, span[1]))

    def _window_of(
        self, window: tuple[int, int] | None, day: date, days_off
    ) -> tuple[int, int] | None:
        """``window`` on ``day`` as minutes of the day, or ``None`` off work.

        The one place the weekday, holiday and vacation rules live: a person's
        window is ``window_for(person)`` and their time off is
        ``vacations[person]``, which is all ``_window_for_day`` adds. Minutes
        rather than datetimes, so the day table can build its integers without
        constructing two aware datetimes per day.
        """
        if window is None or day.isoweekday() not in self.weekdays:
            return None
        holiday = self.holiday_for(day)
        if holiday is not None and holiday.kind == FULL:
            return None
        if days_off and any(start <= day <= end for start, end in days_off):
            return None
        start, end = window
        if holiday is not None and holiday.kind == HALF:
            end = start + (end - start) // 2  # a half-day is the morning
        return start, end

    def _at(self, day: date, minutes: int) -> datetime:
        extra, remainder = divmod(minutes, 24 * 60)
        return datetime.combine(
            day + timedelta(days=extra), time(remainder // 60, remainder % 60), tzinfo=self._tz
        )

    def _wall_offset(self, day: date, minutes: int) -> int:
        """The offset ``_at(day, minutes)`` carries, in microseconds.

        ``minutes`` may run past midnight (a window that ends at 24:00), so the
        date moves with it. The fields are read as local time with ``fold`` 0,
        which is the reading ``_at`` builds and the one the day table has
        always used.
        """
        extra, remainder = divmod(minutes, 24 * 60)
        if extra:
            day += timedelta(days=extra)
        return _delta_us(self._tz.utcoffset(
            datetime(day.year, day.month, day.day, remainder // 60, remainder % 60)
        ))


def business_hours(
    calendar: Calendar | None, person: str | None, t1: datetime, t2: datetime
) -> float:
    """Business hours in ``[t1, t2)``, falling back to wall-clock without a calendar.

    This is the single entry point the analysis uses; ``Calendar.business_hours``
    is the same function once a calendar exists.
    """
    if calendar is None:
        if t1 is None or t2 is None or t2 <= t1:
            return 0.0
        return (t2 - t1).total_seconds() / 3600.0
    return calendar.business_hours(person, t1, t2)


# --------------------------------------------------------------------------- #
# loading
# --------------------------------------------------------------------------- #
def _read(path: Path) -> dict:
    if yaml is None:  # pragma: no cover - requirements.txt installs PyYAML
        raise CalendarError("PyYAML is not installed, so calendar YAML cannot be read")
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise CalendarError(f"{path.name}: {exc.strerror}") from None
    try:
        data = yaml.safe_load(raw) or {}
    except yaml.YAMLError as exc:
        raise CalendarError(f"{path.name}: not valid YAML ({exc})") from None
    if not isinstance(data, dict):
        raise CalendarError(f"{path.name}: the top level must be a mapping")
    return data


def _holidays(raw, where: str) -> tuple[dict[date, _Holiday], dict[tuple[int, int], _Holiday]]:
    dated: dict[date, _Holiday] = {}
    recurring: dict[tuple[int, int], _Holiday] = {}
    if raw is None:
        return dated, recurring
    if not isinstance(raw, list):
        raise CalendarError(f"{where}: holidays must be a list of {{date|month_day, type}}")
    for entry in raw:
        if isinstance(entry, (date, datetime, str)):
            entry = {"date": entry}
        if not isinstance(entry, dict):
            raise CalendarError(f"{where}: {entry!r} is not a holiday entry")
        kind = str(entry.get("type") or FULL).strip().lower()
        if kind not in HOLIDAY_KINDS:
            raise CalendarError(f"{where}: type {kind!r} must be one of {list(HOLIDAY_KINDS)}")
        name = entry.get("name")
        holiday = _Holiday(kind, str(name) if name else None)
        if entry.get("date") is not None:
            dated[_parse_date(entry["date"], where)] = holiday
        elif entry.get("month_day") is not None:
            recurring[_parse_month_day(entry["month_day"], where)] = holiday
        else:
            raise CalendarError(f"{where}: a holiday needs 'date' or 'month_day'")
    return dated, recurring


def _easter_holidays(years, where: str) -> dict[date, _Holiday]:
    """Easter Sunday plus Good Friday (offset −2) for each configured year."""
    out: dict[date, _Holiday] = {}
    if years is None:
        return out
    if not isinstance(years, list):
        raise CalendarError(f"{where}: easter must be a list of years")
    for value in years:
        try:
            year = int(value)
        except (TypeError, ValueError):
            raise CalendarError(f"{where}: {value!r} is not a year") from None
        sunday = easter_sunday(year)
        out[sunday] = _Holiday(FULL, f"ülestõusmispühad {year}")
        out[sunday - timedelta(days=2)] = _Holiday(FULL, f"suur reede {year}")
    return out


def _ranges(raw, where: str) -> list[tuple[date, date]]:
    if raw is None:
        return []
    entries = raw if isinstance(raw, list) else [raw]
    out: list[tuple[date, date]] = []
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("start") is None or entry.get("end") is None:
            raise CalendarError(f"{where}: a vacation needs 'start' and 'end' dates")
        start = _parse_date(entry["start"], where)
        end = _parse_date(entry["end"], where)
        if end < start:
            raise CalendarError(f"{where}: {start} → {end} ends before it starts")
        out.append((start, end))
    return out


def _vacations(raw, where: str) -> dict[str, list[tuple[date, date]]]:
    out: dict[str, list[tuple[date, date]]] = {}
    if raw is None:
        return out
    if isinstance(raw, dict):
        for person, ranges in raw.items():
            out.setdefault(str(person), []).extend(_ranges(ranges, f"{where}.{person}"))
        return out
    if isinstance(raw, list):
        for entry in raw:
            if not isinstance(entry, dict) or not entry.get("person"):
                raise CalendarError(f"{where}: a vacation entry needs a 'person'")
            person = str(entry["person"])
            out.setdefault(person, []).extend(_ranges(entry, f"{where}.{person}"))
        return out
    raise CalendarError(f"{where}: vacations must be a mapping person → ranges")


def _weekdays(raw, where: str) -> frozenset[int]:
    if raw is None:
        return frozenset(range(1, 6))
    if not isinstance(raw, list) or not raw:
        raise CalendarError(f"{where}: weekdays must be a non-empty list (1 = Monday)")
    days = set()
    for value in raw:
        try:
            day = int(value)
        except (TypeError, ValueError):
            raise CalendarError(f"{where}: {value!r} is not a weekday number") from None
        if not 1 <= day <= 7:
            raise CalendarError(f"{where}: weekday {day} is outside 1–7 (ISO, 1 = Monday)")
        days.add(day)
    return frozenset(days)


def _build(base: dict, tenant: dict, sources: list[str]) -> Calendar:
    def pick(key, default=None):
        if key in tenant:
            return tenant[key]
        return base.get(key, default)

    timezone_name = str(pick("timezone") or "UTC")
    weekdays = _weekdays(pick("weekdays"), "weekdays")

    working = dict(base.get("working_hours") or {})
    working.update(tenant.get("working_hours") or {})
    if "default" in working:
        default_window = parse_window(working["default"], "working_hours.default")
    else:
        default_window = (0, 24 * 60)  # no window configured: every day counts

    overrides_raw = {}
    overrides_raw.update(base.get("overrides") or {})
    overrides_raw.update(tenant.get("overrides") or {})
    overrides = {
        str(person): parse_window(value, f"overrides.{person}")
        for person, value in overrides_raw.items()
    }

    dated, recurring = _holidays(base.get("holidays"), "holidays")
    more_dated, more_recurring = _holidays(tenant.get("holidays"), "holidays")
    dated.update(more_dated)
    recurring.update(more_recurring)
    years = list(base.get("easter") or []) + list(tenant.get("easter") or [])
    dated.update(_easter_holidays(years, "easter"))

    vacations = _vacations(base.get("vacations"), "vacations")
    for person, ranges in _vacations(tenant.get("vacations"), "vacations").items():
        vacations.setdefault(person, []).extend(ranges)

    return Calendar(
        timezone=timezone_name,
        default_window=default_window,
        weekdays=weekdays,
        overrides=overrides,
        dated_holidays=dated,
        recurring_holidays=recurring,
        vacations=vacations,
        sources=tuple(sources),
    )


def load(
    tenant: str | None = None,
    tenants_dir: str | Path | None = None,
    config_path: str | Path | None = None,
) -> Calendar | None:
    """Load the default calendar plus the tenant's ``calendar.yaml``.

    Returns ``None`` when no default config exists: the analysis then reports
    wall-clock hours, exactly as before this feature. A malformed file raises
    :class:`CalendarError` (the caller decides whether to surface it), because a
    silently ignored calendar would make every number quietly wrong.
    """
    default_path = Path(config_path) if config_path is not None else DEFAULT_CONFIG
    if not default_path.exists():
        return None
    base = _read(default_path)
    sources = [str(default_path)]
    layer: dict = {}
    if tenant and tenants_dir is not None:
        tenant_path = Path(tenants_dir) / tenant / TENANT_FILE
        if tenant_path.exists():
            layer = _read(tenant_path)
            sources.append(str(tenant_path))
    return _build(base, layer, sources)
