"""Timestamp helpers shared by both sides of the airgap.

Kept in a module that imports nothing but the standard library: the scrape side
(``ingest.scrape``) must be importable without DuckDB, so it cannot borrow these
from :mod:`ingest.store` -- :mod:`ingest.store` re-exports them for callers that
still import them from there.
"""

from __future__ import annotations

from datetime import datetime, timezone


def utcnow() -> datetime:
    """Now, as a naive UTC datetime (the store's timestamp convention)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def to_naive_utc(value: datetime | int | float | str) -> datetime:
    """Accept epoch-ms, epoch-s, ISO-8601 or datetime; return naive UTC."""
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, (int, float)):
        # Bitbucket DC uses epoch milliseconds.
        seconds = value / 1000.0 if value > 1e11 else float(value)
        dt = datetime.fromtimestamp(seconds, tz=timezone.utc)
    else:
        text = str(value).strip()
        if not text:
            raise ValueError("empty timestamp")
        if text.endswith("Z"):
            # The bundle's own encoding (``…T19:02:14Z``): already UTC, so the
            # parse skips the astimezone conversion. 128k of these per read is
            # a measurable share of a big bundle's load time.
            try:
                return datetime.fromisoformat(text[:-1])
            except ValueError:
                pass
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


#: The formatted date part of each calendar day. A payload emits one timestamp
#: per event and nearly all of them land on a day already formatted, so the
#: expensive half of the string is built once per day rather than once per call
#: (replace + isoformat + a string replace cost 1.4 us, 0.26 s of one payload).
#: Bounded: a sweep over arbitrary days clears it rather than growing it.
_DATE_PARTS: dict[int, str] = {}
DATE_PARTS_MAX = 8_192


def iso(ts: datetime | None) -> str | None:
    """Naive UTC datetime -> ``2026-11-15T17:46:40Z`` (what the API emits).

    The fields are read as they stand, which is what ``replace(tzinfo=utc)``
    used to do: a naive-UTC timestamp and an aware one both print their own
    wall clock, so one path serves both. Seconds only — the microseconds are
    dropped, exactly as ``timespec="seconds"`` dropped them.
    """
    if ts is None:
        return None
    ordinal = ts.toordinal()
    head = _DATE_PARTS.get(ordinal)
    if head is None:
        head = "%04d-%02d-%02d" % (ts.year, ts.month, ts.day)
        if len(_DATE_PARTS) >= DATE_PARTS_MAX:
            _DATE_PARTS.clear()
        _DATE_PARTS[ordinal] = head
    return "%sT%02d:%02d:%02dZ" % (head, ts.hour, ts.minute, ts.second)


def iso_precise(ts: datetime | None) -> str | None:
    """Like :func:`iso` but keeps microseconds.

    Used for a run's ``as_of`` so two runs in the same second still order
    correctly in ``ingest_runs`` (provenance is queried by ``as_of DESC``).
    """
    if ts is None:
        return None
    return ts.replace(tzinfo=timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
