"""The cost of business hours and of ``iso``, pinned by structure (prd/73).

``business_hours`` was 1.26 s of an /api/insights payload: a calendar's day
window was rebuilt per day per call, and 162,756 calls asked 576,741 day
questions. It now keeps one table of days per (window, vacations) pair, in
integer microseconds, and one running total per timestamp, so a pair costs two
lookups and no day at all when its bounds carry whole seconds.

Every test here counts something (a conversion, a day-table build, a walk), never
a duration: a faster machine must not change the answer. The oracle is
:func:`day_walk`, the shipped day-by-day implementation kept verbatim below, so
the integer arithmetic is checked against the datetimes it replaced.

    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import random
import threading
import unittest
from datetime import date, datetime, timedelta, timezone
from unittest import mock

from analysis import calendar as workcal
from ingest import timeutil

FULL = workcal._Holiday("full", "pyha")
HALF = workcal._Holiday("half", "poolik")


def day_walk(calendar: workcal.Calendar, person, t1, t2, ignore_vacations=False) -> float:
    """The day-by-day implementation ``business_hours`` used to run, as the oracle.

    Aware datetimes compare as instants and subtract as wall clocks, so this is
    the statement of the semantics the integer day tables have to reproduce.
    """
    if t1 is None or t2 is None or t2 <= t1:
        return 0.0
    start = calendar._local(t1)
    end = calendar._local(t2)
    seconds = 0.0
    day = start.date()
    last = end.date()
    while day <= last:
        window = calendar._window_for_day(person, day, ignore_vacations)
        if window is not None:
            low = max(window[0], start)
            high = min(window[1], end)
            if high > low:
                seconds += (high - low).total_seconds()
        day += timedelta(days=1)
    return seconds / 3600.0


class CountingLock:
    """Stands in for ``Calendar._lock`` so a test can see it is taken."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.entries = 0

    def __enter__(self) -> None:
        self.entries += 1
        self.lock.acquire()

    def __exit__(self, *exc) -> bool:
        self.lock.release()
        return False


def calendar_of(tz: str = "UTC", window=(9 * 60, 17 * 60), weekdays=range(1, 6),
                **extra) -> workcal.Calendar:
    return workcal.Calendar(
        timezone=tz, default_window=window, weekdays=frozenset(weekdays), **extra
    )


# --------------------------------------------------------------------------- #
# 1. one table, one conversion: the shape the cost fix depends on
# --------------------------------------------------------------------------- #
class DayTableTests(unittest.TestCase):
    def test_a_shared_instant_is_converted_once(self):
        """A payload asks about one instant in many pairs; it is localised once."""
        cal = calendar_of()
        t0 = datetime(2026, 3, 2, 8, 0)             # Monday, before the window
        ends = [datetime(2026, 3, 3 + offset, 17, 0) for offset in range(3)]
        with mock.patch.object(cal, "_local", side_effect=cal._local) as spy:
            values = [cal.business_hours(None, t0, t2) for t2 in ends]
        # t0 once, then each end once: three pairs, four conversions — not six.
        self.assertEqual(spy.call_count, 4)
        self.assertEqual(values, [16.0, 24.0, 32.0])

    def test_one_window_is_built_once_for_every_person(self):
        """Two people on the default window share one table, so it is built once."""
        cal = calendar_of()
        t1 = datetime(2026, 3, 2, 9, 0)             # Monday
        t2 = datetime(2026, 3, 6, 17, 0)            # Friday
        with mock.patch.object(cal, "_window_on", side_effect=cal._window_on) as spy:
            first = cal.business_hours("AaAa", t1, t2)
            built = spy.call_count
            second = cal.business_hours("BbBb", t1, t2)
        self.assertEqual(first, second)
        self.assertEqual(first, 40.0)
        self.assertTrue(built)
        # The second person adds no day: the table is keyed by window, not person.
        self.assertEqual(spy.call_count, built)
        self.assertEqual(len(cal._day_tables), 1)

    def test_whole_second_bounds_never_walk_the_days(self):
        cal = calendar_of()
        t1 = datetime(2026, 3, 2, 9, 0)
        t2 = datetime(2026, 3, 30, 17, 0)
        with mock.patch.object(cal, "_walk", side_effect=cal._walk) as spy:
            whole = cal.business_hours(None, t1, t2)
        self.assertEqual(spy.call_count, 0)
        self.assertEqual(whole, day_walk(cal, None, t1, t2))
        # A fraction of a second is the one case only the walk can price.
        fractional = t1.replace(microsecond=500000)
        with mock.patch.object(cal, "_walk", side_effect=cal._walk) as spy:
            walked = cal.business_hours(None, fractional, t2)
        self.assertEqual(spy.call_count, 1)
        self.assertEqual(walked, day_walk(cal, None, fractional, t2))
        self.assertNotEqual(walked, whole)

    def test_a_span_wider_than_the_table_falls_back_to_the_walk(self):
        cal = calendar_of()
        t1 = datetime(2001, 1, 8, 9, 0)
        t2 = datetime(2021, 1, 8, 17, 0)
        with mock.patch.object(cal, "_walk", side_effect=cal._walk) as spy:
            got = cal.business_hours(None, t1, t2)
        self.assertEqual(spy.call_count, 1)
        self.assertEqual(got, day_walk(cal, None, t1, t2))

    def test_a_computation_holds_the_lock(self):
        """The route answers from a thread pool; a lazy table must not interleave."""
        cal = calendar_of()
        cal._lock = CountingLock()
        t1 = datetime(2026, 3, 2, 9, 0)             # Monday
        t2 = datetime(2026, 3, 4, 17, 0)            # Wednesday
        self.assertEqual(cal.business_hours(None, t1, t2), 24.0)
        self.assertEqual(cal._lock.entries, 1)
        self.assertEqual(cal.business_hours(None, t1, t2), 24.0)   # memo hit: no lock
        self.assertEqual(cal._lock.entries, 1)

    def test_a_query_older_than_the_table_rebases_it(self):
        """A bound from a year before the table's base restarts its running total."""
        cal = calendar_of()
        later = cal.business_hours(None, datetime(2026, 6, 1, 9, 0),
                                   datetime(2026, 6, 5, 17, 0))
        earlier = cal.business_hours(None, datetime(2025, 6, 2, 9, 0),
                                     datetime(2025, 6, 4, 17, 0))
        self.assertEqual(later, 40.0)
        self.assertEqual(earlier, 24.0)
        table = cal._day_tables[(cal.window_for(None), ())]
        self.assertEqual(table.base, date(2025, 1, 1).toordinal())
        self.assertEqual(cal.business_hours(None, datetime(2026, 6, 1, 9, 0),
                                            datetime(2026, 6, 5, 17, 0)), 40.0)
        self.assertEqual(cal.business_hours(None, datetime(2025, 6, 2, 9, 0),
                                            datetime(2025, 6, 4, 17, 0)), 24.0)


# --------------------------------------------------------------------------- #
# 2. the integer tables answer exactly what the day walk answered
# --------------------------------------------------------------------------- #
class DayTableEquivalenceTests(unittest.TestCase):
    """Seeded, so the sample is fixed: the same pairs, the same answers, forever."""

    CONFIGS = (
        ("Europe/Tallinn", (540, 1020)),
        ("Europe/Tallinn", (0, 24 * 60)),          # a window ending at midnight
        ("Europe/Tallinn", (1320, 1439)),
        ("America/Santiago", (540, 1020)),         # DST at midnight
        ("Australia/Lord_Howe", (540, 1020)),      # a 30-minute DST shift
        ("Asia/Kolkata", (600, 700)),              # a half-hour offset
        ("UTC", (0, 60)),
    )

    def calendars(self) -> list[workcal.Calendar]:
        dated = {
            date(2026, 3, 29): FULL, date(2026, 10, 25): HALF,
            date(2026, 4, 5): FULL, date(2026, 9, 6): HALF,
        }
        recurring = {(1, 1): FULL, (12, 24): HALF, (12, 31): HALF, (2, 24): FULL}
        vacations = {"AaAa": [(date(2026, 3, 23), date(2026, 4, 3))],
                     "BbBb": [(date(2026, 7, 6), date(2026, 7, 17))]}
        overrides = {"AaAa": (720, 1200), "BbBb": None}
        return [
            calendar_of(
                tz=tz, window=window, overrides=dict(overrides),
                dated_holidays=dict(dated), recurring_holidays=dict(recurring),
                vacations={person: list(ranges) for person, ranges in vacations.items()},
            )
            for tz, window in self.CONFIGS
        ]

    def test_every_sampled_pair_matches_the_day_walk(self):
        rng = random.Random(20261223)
        starts = [datetime(year, month, day, hour)
                  for year in (2025, 2026, 2027)
                  for month in (1, 3, 4, 10, 12)
                  for day in (1, 15, 28)
                  for hour in (0, 9)]
        offsets = [0, 1, 59, 60, 480, 540, 719, 1020, 1439, 1440, 2880]
        spans = [0, 1, 30, 60, 600, 1440, 2000, 2880, 4320, 14400]
        checked = 0
        for calendar in self.calendars():
            for _ in range(40):
                base = rng.choice(starts) + timedelta(minutes=rng.choice(offsets))
                span = timedelta(minutes=rng.choice(spans))
                t1 = base.replace(microsecond=rng.choice([0, 0, 0, 0, 1, 999999, 500000]))
                t2 = (base + span).replace(microsecond=rng.choice([0, 0, 0, 7, 999999]))
                for person in (None, "AaAa", "BbBb", "CcCc"):
                    for ignore in (False, True):
                        with self.subTest(tz=calendar.timezone,
                                          window=calendar.default_window,
                                          person=person, t1=t1, t2=t2, ignore=ignore):
                            self.assertEqual(
                                calendar.business_hours(person, t1, t2, ignore),
                                day_walk(calendar, person, t1, t2, ignore),
                            )
                            checked += 1
        self.assertGreater(checked, 2000)

    def test_an_aware_bound_is_the_instant_it_names(self):
        cal = calendar_of(tz="Europe/Tallinn")
        naive = (datetime(2026, 3, 2, 7, 0), datetime(2026, 3, 2, 15, 0))
        aware = tuple(stamp.replace(tzinfo=timezone.utc) for stamp in naive)
        self.assertEqual(cal.business_hours(None, *aware), cal.business_hours(None, *naive))
        self.assertEqual(cal.business_hours(None, *aware), 8.0)
        # A bound written in another zone is the same instant, so it is the same
        # question: it must answer from the running total the naive form filled.
        again = cal.business_hours(None, aware[0], aware[1].replace(tzinfo=timezone.utc))
        self.assertEqual(again, 8.0)

    def test_a_dst_night_is_priced_by_the_wall_clock(self):
        """A 24-hour window keeps 24 wall-clock hours across a spring-forward."""
        cal = calendar_of(tz="Europe/Tallinn", window=(0, 24 * 60), weekdays=range(1, 8))
        t1 = datetime(2026, 3, 28, 22, 0)          # local 00:00, the night the clocks move
        t2 = datetime(2026, 3, 29, 22, 0)          # local 01:00 the next morning
        # 25 wall-clock hours across the 23-hour day: hours here are what the wall
        # says, which is the convention every other number in the payload uses.
        self.assertEqual(cal.business_hours(None, t1, t2), 25.0)
        self.assertEqual(cal.business_hours(None, t1, t2), day_walk(cal, None, t1, t2))

    def test_a_skipped_day_is_priced_by_the_wall_clock(self):
        """Pacific/Apia had no 30 Dec 2011: the wall clock jumps the date line."""
        cal = calendar_of(tz="Pacific/Apia")
        t1 = datetime(2011, 12, 28, 9, 0)
        t2 = datetime(2012, 1, 2, 17, 0)
        self.assertEqual(cal.business_hours(None, t1, t2), day_walk(cal, None, t1, t2))


# --------------------------------------------------------------------------- #
# 3. iso: one date part per day, and the same string as before
# --------------------------------------------------------------------------- #
def shipped_iso(ts):
    """What ``iso`` emitted before prd/73, as the oracle (None in, None out)."""
    if ts is None:
        return None
    return ts.replace(tzinfo=timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


class IsoTests(unittest.TestCase):
    def test_the_string_is_unchanged(self):
        cases = [
            datetime(2026, 11, 15, 17, 46, 40),
            datetime(2026, 11, 15, 17, 46, 40, 123456),      # microseconds dropped
            datetime(2026, 11, 15, 17, 46, 40, 999999),
            datetime(1, 1, 1, 0, 0, 0),                      # four-digit padding
            datetime(999, 12, 31, 23, 59, 59),
            datetime(9999, 12, 31, 23, 59, 59),
            datetime(2024, 2, 29, 12, 0, 0),                 # a leap day
            datetime(2026, 11, 15, 17, 46, 40, tzinfo=timezone.utc),
            datetime(2026, 11, 15, 17, 46, 40).replace(fold=1),
        ]
        for stamp in cases:
            with self.subTest(stamp=stamp):
                self.assertEqual(timeutil.iso(stamp), shipped_iso(stamp))
        self.assertIsNone(timeutil.iso(None))

    def test_the_date_part_is_formatted_once_per_day(self):
        timeutil._DATE_PARTS.clear()
        day = datetime(2026, 3, 2)
        for hour in range(24):
            timeutil.iso(day + timedelta(hours=hour))
        self.assertEqual(len(timeutil._DATE_PARTS), 1)
        timeutil.iso(day + timedelta(days=1))
        self.assertEqual(len(timeutil._DATE_PARTS), 2)

    def test_the_cache_is_bounded(self):
        timeutil._DATE_PARTS.clear()
        for offset in range(timeutil.DATE_PARTS_MAX + 8):
            timeutil.iso(datetime(2020, 1, 1) + timedelta(days=offset))
        self.assertLessEqual(len(timeutil._DATE_PARTS), timeutil.DATE_PARTS_MAX)
        self.assertEqual(timeutil.iso(datetime(2026, 11, 15, 17, 46, 40)),
                         shipped_iso(datetime(2026, 11, 15, 17, 46, 40)))


if __name__ == "__main__":
    unittest.main()
