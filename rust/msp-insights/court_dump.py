#!/usr/bin/env python3
"""Dump the Python court in the line format --court-dump emits, for diffing.

    .venv/bin/python rust/msp-insights/court_dump.py --store <path> > py-court.txt

The Python court is the tests' reference loader (`tests/support/court_fixture.py`)
— the shipped `ballcourt.load` the service used before the port is gone, and the
reference is the only Python reconstruction left (`docs/port-review.md` §4).
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))


def flag(value) -> str:
    return "true" if value else "false"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--store", required=True, type=Path)
    ap.add_argument("--tenant", default=None)
    args = ap.parse_args()
    tenant = args.tenant or args.store.stem

    import duckdb

    import server.app as srv
    from analysis import calendar as workcal
    from tests.support import court_fixture

    calendar = workcal.load(
        tenant=tenant, tenants_dir=args.store.parent,
        config_path=srv.CALENDAR_CONFIG,
    )
    con = duckdb.connect(str(args.store), read_only=True)
    try:
        court = court_fixture.load(con, calendar=calendar)
    finally:
        con.close()
    from ingest.store import iso

    print(f"# snapshot {iso(court.snapshot)}")
    print(f"# prs {len(court.prs)} intervals {len(court.intervals)}")
    for interval in court.intervals:
        holders = ",".join(
            f"{person}={hours:.6f}" for person, hours in interval.holder_hours.items()
        )
        fields = [
            interval.object_id,
            iso(interval.start),
            iso(interval.end),
            interval.phase,
            interval.ball,
            interval.ball_person or "",
            interval.by,
            interval.kind,
            interval.evidence or "",
            str(interval.commits),
            flag(interval.open),
            ",".join(interval.ball_people),
            ",".join(interval.roster),
            ",".join(interval.pending_all),
            ",".join(interval.approved),
            flag(interval.author_open),
            flag(interval.ready),
            flag(interval.ci),
            flag(interval.abandoned),
            interval.activity,
            f"{interval.hours:.6f}",
            ",".join(interval.person_holders),
            holders,
        ]
        print("\t".join(fields))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
