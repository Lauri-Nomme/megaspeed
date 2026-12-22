"""Operator verb: one repo label, everywhere (prd/104 §4).

The forge change keeps every PR's number, so a PR keeps its identity and the
repo stays one repo -- but only if the store stops calling it by two names:

    python3 -m ingest rename-repo --from ENG/platform --to ENG/widget \\
        --db data/demo.duckdb [--dry-run] [--force] [--no-backup]

What carries a repo label, and is therefore rewritten:

* ``events.repo`` and the ``<repo>#`` prefix of ``events.event_key``;
* ``objects.repo``, and the ``<repo>#`` inside a ``PR:``, ``THREAD:`` or
  ``PRREV:`` object id. A ``COMMIT:`` id is a hash and has no repo in it: only
  its ``repo`` column moves, the id is never touched. ``TICKET:``, ``PERSON:``,
  ``EPIC:``, ``STORY:`` and ``SPRINT:`` ids carry no repo either;
* ``event_objects.event_key`` **and** ``event_objects.object_id``. The PRD lists
  the ``object_id`` half only, but the table is keyed by ``event_key``: rename
  the events and not their links and every link in the store dangles. Both
  halves are rewritten component-wise, so a link follows whichever end moved;
* ``annotations.scope`` when it equals the old label (the team's own policy
  markers are scoped to the repo they explain).

Continuous numbering means no target id can exist, so the command **verifies**
that rather than assuming it. Every colliding target id is printed (the first
20 plus the total) and the rename is refused: one number swallowing two
histories is the exact fault the rename exists to prevent.

``--force`` proceeds with the rows that do not collide and leaves the
colliding ones under the old label, counted per table and listed in the report.
Nothing is deleted and nothing is merged silently: the operator gets a store
with two labels (the situation they started from) and an exact list of the rows
that need a human decision.

A dry run opens the store read-only, prints the plan and the collision check,
and writes nothing. The apply takes one backup (``<db>.bak-rename-<stamp>``,
``--no-backup`` skips it), runs every rewrite in **one transaction**, and ends
with the store contract verify before ``COMMIT`` -- a rename that would break
the pseudonymisation contract is rolled back, not repaired.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
from pathlib import Path

from .config import Config, load_config
from .store import (
    REPO_RE,
    connect,
    imported_scope,
    summary,
    verify,
)
from .timeutil import utcnow

_REPO_RE = re.compile(REPO_RE)

#: Object types whose id embeds the repo label, with the prefix it starts with.
#: ``COMMIT`` is deliberately absent: its id is a hash, and the PRD says so.
REPO_IN_ID = (("PR", "PR:"), ("THREAD", "THREAD:"), ("PRREV", "PRREV:"))

#: How many colliding ids the report shows before it falls back to a count.
COLLISION_SHOWN = 20


class RenameError(RuntimeError):
    """The rename cannot be done safely; nothing was committed."""


# --------------------------------------------------------------------------- #
# SQL pieces (shared by the plan and the apply, so they cannot drift)
# --------------------------------------------------------------------------- #
def validate_label(value: str, what: str) -> str:
    """A repo label is ``project/slug`` and nothing else."""
    text = str(value or "").strip()
    if not _REPO_RE.fullmatch(text):
        raise RenameError(f"{what} {value!r} is not a repo label (PROJECT/slug)")
    return text


def _not_in(column: str, values) -> tuple[str, list]:
    """``AND col NOT IN (<the list>)``, or nothing at all when it is empty.

    The list travels as one parameter (``unnest``), so a forced run over a
    store with thousands of collisions cannot outgrow the statement.
    """
    values = [str(value) for value in values]
    if not values:
        return "", []
    return f" AND {column} NOT IN (SELECT unnest(?))", [values]


#: Old event key -> new event key. ``length(?) + 1`` keeps the ``#`` and the rest.
KEY_MAP_SQL = (
    "SELECT event_key AS ok, ? || substr(event_key, length(?) + 1) AS nk"
    " FROM events WHERE substr(event_key, 1, length(?) + 1) = ? || '#'"
)


def key_map_params(old: str, new: str) -> list:
    return [new, old, old, old]

#: Old object id -> new object id, for the three prefixes that embed a repo.
OBJECT_MAP_SQL = (
    "SELECT o.object_type AS ot, o.object_id AS oid,"
    " p.pre || ? || substr(o.object_id, length(p.pre) + length(?) + 1) AS nid"
    " FROM objects o"
    " JOIN (VALUES ('PR', 'PR:'), ('THREAD', 'THREAD:'), ('PRREV', 'PRREV:')) p(ot, pre)"
    " ON p.ot = o.object_type"
    " WHERE substr(o.object_id, 1, length(p.pre) + length(?) + 1) = p.pre || ? || '#'"
)


def object_map_params(old: str, new: str) -> list:
    return [new, old, old, old]


def _rel_map_sql(old: str, new: str, key_skip=(), obj_skip=()) -> tuple[str, list]:
    """The ``event_objects`` rows that move, as ``(ok, ot, oid, nk, nid)``.

    A row is included when its key or its object id is renamed. The two ends
    move independently (a link follows whichever end moved), which is what keeps
    a forced, partial rename free of dangling links. Rows whose *target* triple
    already exists are dropped here: they would violate the primary key and,
    more importantly, they would attach one PR's link to another PR's event.
    """
    key_filter, key_params = _not_in("event_key", key_skip)
    obj_filter, obj_params = _not_in("object_id", obj_skip)
    sql = (
        f"WITH k AS ({KEY_MAP_SQL}{key_filter}),"
        f" m AS ({OBJECT_MAP_SQL}{obj_filter})"
        " SELECT eo.event_key AS ok, eo.object_type AS ot, eo.object_id AS oid,"
        " coalesce(k.nk, eo.event_key) AS nk, coalesce(m.nid, eo.object_id) AS nid"
        " FROM event_objects eo"
        " LEFT JOIN k ON k.ok = eo.event_key"
        " LEFT JOIN m ON m.ot = eo.object_type AND m.oid = eo.object_id"
        " WHERE (k.ok IS NOT NULL OR m.oid IS NOT NULL)"
        " AND NOT EXISTS (SELECT 1 FROM event_objects x"
        "   WHERE x.event_key = coalesce(k.nk, eo.event_key)"
        "     AND x.object_type = eo.object_type"
        "     AND x.object_id = coalesce(m.nid, eo.object_id))"
        " AND NOT (coalesce(k.nk, eo.event_key) = eo.event_key"
        "      AND coalesce(m.nid, eo.object_id) = eo.object_id)"
    )
    params = key_map_params(old, new) + key_params + object_map_params(old, new) + obj_params
    return sql, params


def _has_table(con, table: str) -> bool:
    return bool(con.execute(
        "SELECT count(*) FROM information_schema.tables"
        " WHERE table_schema = 'main' AND table_name = ?",
        [table],
    ).fetchone()[0])


def _ops(old: str, new: str, key_skip=(), obj_skip=(), annotations: bool = True) -> list[dict]:
    """Every single-column rewrite: ``(table, column, SET …, WHERE …)``."""
    skip_key, skip_key_params = _not_in("event_key", key_skip)
    skip_obj, skip_obj_params = _not_in("object_id", obj_skip)
    ops = [
        {
            "table": "events",
            "column": "event_key",
            "set": "event_key = ? || substr(event_key, length(?) + 1)",
            "set_params": [new, old],
            "where": "substr(event_key, 1, length(?) + 1) = ? || '#'" + skip_key,
            "where_params": [old, old] + skip_key_params,
        },
        {
            # The event's own label follows its key: a row kept under the old
            # label (a forced collision) keeps its repo too, so key and repo
            # never disagree about which repo a row is about.
            "table": "events",
            "column": "repo",
            "set": "repo = ?",
            "set_params": [new],
            "where": "repo = ?" + skip_key,
            "where_params": [old] + skip_key_params,
        },
    ]
    for _type, prefix in REPO_IN_ID:
        ops.append({
            "table": "objects",
            "column": f"object_id ({prefix.rstrip(':')})",
            "set": "object_id = ? || substr(object_id, length(?) + 1)",
            "set_params": [prefix + new, prefix + old],
            "where": "substr(object_id, 1, length(?) + 1) = ? || '#'" + skip_obj,
            "where_params": [prefix + old, prefix + old] + skip_obj_params,
        })
    ops.append({
        "table": "objects",
        "column": "repo",
        "set": "repo = ?",
        "set_params": [new],
        "where": "repo = ?" + skip_obj,
        "where_params": [old] + skip_obj_params,
    })
    if annotations:
        # prd/61: a store built before annotations existed has no table to move.
        ops.append({
            "table": "annotations",
            "column": "scope",
            "set": "scope = ?",
            "set_params": [new],
            "where": "scope = ?",
            "where_params": [old],
        })
    return ops


# --------------------------------------------------------------------------- #
# the plan
# --------------------------------------------------------------------------- #
def _collisions(con, old: str, new: str) -> dict:
    """Target ids that already exist, keyed by the table they would land in."""
    keys = [
        {"event_key": row[0], "target": row[1]}
        for row in con.execute(
            f"WITH k AS ({KEY_MAP_SQL})"
            " SELECT k.ok, k.nk FROM k JOIN events e ON e.event_key = k.nk"
            " ORDER BY k.nk",
            key_map_params(old, new),
        ).fetchall()
    ]
    objects = [
        {"object_type": row[0], "object_id": row[1], "target": row[2]}
        for row in con.execute(
            f"WITH m AS ({OBJECT_MAP_SQL})"
            " SELECT m.ot, m.oid, m.nid FROM m"
            " JOIN objects o ON o.object_type = m.ot AND o.object_id = m.nid"
            " ORDER BY m.nid",
            object_map_params(old, new),
        ).fetchall()
    ]
    rels = [
        {"event_key": row[0], "object_type": row[1], "object_id": row[2],
         "target_event_key": row[3], "target_object_id": row[4]}
        for row in con.execute(
            f"WITH k AS ({KEY_MAP_SQL}), m AS ({OBJECT_MAP_SQL})"
            " SELECT eo.event_key, eo.object_type, eo.object_id,"
            " coalesce(k.nk, eo.event_key) AS nk, coalesce(m.nid, eo.object_id) AS nid"
            " FROM event_objects eo"
            " LEFT JOIN k ON k.ok = eo.event_key"
            " LEFT JOIN m ON m.ot = eo.object_type AND m.oid = eo.object_id"
            " WHERE (k.ok IS NOT NULL OR m.oid IS NOT NULL)"
            " AND EXISTS (SELECT 1 FROM event_objects x"
            "   WHERE x.event_key = coalesce(k.nk, eo.event_key)"
            "     AND x.object_type = eo.object_type"
            "     AND x.object_id = coalesce(m.nid, eo.object_id))"
            " AND NOT (coalesce(k.nk, eo.event_key) = eo.event_key"
            "      AND coalesce(m.nid, eo.object_id) = eo.object_id)"
            " ORDER BY eo.event_key",
            key_map_params(old, new) + object_map_params(old, new),
        ).fetchall()
    ]
    return {
        "events": keys,
        "objects": objects,
        "event_objects": rels,
        "count": len(keys) + len(objects) + len(rels),
    }


def _plan(con, old: str, new: str, *, force: bool) -> dict:
    collisions = _collisions(con, old, new)
    key_skip = [row["event_key"] for row in collisions["events"]] if force else []
    obj_skip = [row["object_id"] for row in collisions["objects"]] if force else []
    counts: dict[str, int] = {}
    has_annotations = _has_table(con, "annotations")
    for op in _ops(old, new, key_skip, obj_skip, annotations=has_annotations):
        counts[f"{op['table']}.{op['column']}"] = int(
            con.execute(
                f"SELECT count(*) FROM {op['table']} WHERE {op['where']}",
                op["where_params"],
            ).fetchone()[0]
        )
    sql, params = _rel_map_sql(old, new, key_skip, obj_skip)
    counts["event_objects.event_key+object_id"] = int(
        con.execute(f"SELECT count(*) FROM ({sql}) r", params).fetchone()[0]
    )
    counts = {name: value for name, value in counts.items() if value}
    return {
        "counts": counts,
        "total": sum(counts.values()),
        "collisions": collisions,
        "key_skip": key_skip,
        "obj_skip": obj_skip,
        "prs_at_old_label": int(con.execute(
            "SELECT count(*) FROM objects WHERE object_type = 'PR' AND repo = ?", [old]
        ).fetchone()[0]),
        "prs_at_new_label": int(con.execute(
            "SELECT count(*) FROM objects WHERE object_type = 'PR' AND repo = ?", [new]
        ).fetchone()[0]),
    }


def _collision_report(collisions: dict) -> list[str]:
    """The colliding ids, first 20 per table plus the total."""
    lines: list[str] = []
    for table in ("events", "objects", "event_objects"):
        rows = collisions[table]
        if not rows:
            continue
        lines.append(f"collision      {table}: {len(rows)} target id(s) already exist")
        for row in rows[:COLLISION_SHOWN]:
            if table == "events":
                lines.append(f"  {row['event_key']}  (target {row['target']})")
            elif table == "objects":
                lines.append(f"  {row['object_type']} {row['object_id']}  (target {row['target']})")
            else:
                lines.append(
                    f"  {row['event_key']} -> {row['object_type']} {row['object_id']}"
                    f"  (target {row['target_event_key']} -> {row['target_object_id']})"
                )
        if len(rows) > COLLISION_SHOWN:
            lines.append(f"  … {len(rows) - COLLISION_SHOWN} more {table} collision(s)")
    if collisions["count"]:
        lines.append(
            f"collision      {collisions['count']} target id(s) in total — the"
            " continuous-numbering guarantee is broken for this pair of labels"
        )
    return lines


# --------------------------------------------------------------------------- #
# the command
# --------------------------------------------------------------------------- #
def _backup(db: Path) -> Path:
    stamp = utcnow().strftime("%Y%m%dT%H%M%SZ")
    target = Path(f"{db}.bak-rename-{stamp}")
    n = 2
    while target.exists():
        target = Path(f"{db}.bak-rename-{stamp}-{n}")
        n += 1
    shutil.copy2(db, target)
    return target


def rename_repo(
    cfg: Config,
    *,
    db_path: str | Path,
    old: str,
    new: str,
    dry_run: bool = False,
    force: bool = False,
    backup: bool = True,
) -> dict:
    """Plan (``dry_run``) or apply the repo rename; return a report."""
    db = Path(db_path).expanduser()
    if not db.is_file():
        raise RenameError(f"no store at {db}")
    old = validate_label(old, "--from")
    new = validate_label(new, "--to")
    if old == new:
        raise RenameError(f"--from and --to are both {old!r}: nothing to rename")

    def _verify(con) -> dict:
        keys = cfg.ticket_keys or imported_scope(con)
        return verify(con, cfg.key_shape, cfg.ticket_projects, keys)

    con = connect(db, read_only=True)
    try:
        plan = _plan(con, old, new, force=force)
        before = summary(con)
        contract = _verify(con)
    finally:
        con.close()

    report = {
        "mode": "rename-repo",
        "dry_run": bool(dry_run),
        "db": str(db),
        "old": old,
        "new": new,
        "force": bool(force),
        "backup": None,
        "counts": plan["counts"],
        "total": plan["total"],
        "collisions": plan["collisions"],
        "collision_lines": _collision_report(plan["collisions"]),
        "prs_old": plan["prs_at_old_label"],
        "prs_new": plan["prs_at_new_label"],
        "unchanged": plan["total"] == 0 and plan["collisions"]["count"] == 0,
        "refused": None,
        "verified": bool(contract["ok"]),
        "problems": list(contract["problems"]),
        "summary": before,
        "notes": [],
    }
    if plan["collisions"]["count"] and not force:
        report["refused"] = (
            f"{plan['collisions']['count']} target id(s) already exist: the rename"
            " would merge two histories into one number (--force keeps the"
            " colliding rows under the old label)"
        )
        return report
    if dry_run or report["unchanged"]:
        # A dry run reports the contract it read; it never judges a store it
        # did not touch any other way.
        return report
    if not contract["ok"]:
        # Refuse to build on a store that is already off-contract: the rename
        # would either hide the problem (the failing rows move) or be blamed
        # for it (the transaction rolls back). Name it before writing.
        raise RenameError(
            "the store already fails the pseudonymisation contract; nothing was"
            " written:\n  - " + "\n  - ".join(contract["problems"])
        )

    # ---- apply ---------------------------------------------------------
    if backup:
        report["backup"] = str(_backup(db))

    con = connect(db)
    try:
        con.execute("BEGIN")
        try:
            # Recompute inside the transaction: the plan ran on a read-only
            # connection, and this is the authoritative answer.
            collisions = _collisions(con, old, new)
            if collisions["count"] and not force:
                raise RenameError(
                    f"{collisions['count']} target id(s) appeared between the plan"
                    " and the apply; rolled back"
                )
            key_skip = [row["event_key"] for row in collisions["events"]] if force else []
            obj_skip = [row["object_id"] for row in collisions["objects"]] if force else []

            # Links first, and from the *pre-rename* state: both maps are read
            # off the live tables, so once the rows above have moved the maps
            # would be empty and every link would be left behind.
            sql, params = _rel_map_sql(old, new, key_skip, obj_skip)
            con.execute(f"CREATE TEMP TABLE _rename_rel AS {sql}", params)

            applied: dict[str, int] = {}
            for op in _ops(
                old, new, key_skip, obj_skip,
                annotations=_has_table(con, "annotations"),
            ):
                changed = int(con.execute(
                    f"UPDATE {op['table']} SET {op['set']} WHERE {op['where']}",
                    op["set_params"] + op["where_params"],
                ).fetchone()[0])
                if changed:
                    applied[f"{op['table']}.{op['column']}"] = changed

            # The delete-then-insert is what makes a triple that would collide
            # with an existing link impossible to write, not merely unlikely.
            moved = int(con.execute("SELECT count(*) FROM _rename_rel").fetchone()[0])
            con.execute(
                "DELETE FROM event_objects e USING _rename_rel r"
                " WHERE e.event_key = r.ok AND e.object_type = r.ot AND e.object_id = r.oid"
            )
            con.execute(
                "INSERT INTO event_objects SELECT nk, ot, nid FROM _rename_rel"
            )
            if moved:
                applied["event_objects.event_key+object_id"] = moved
            con.execute("DROP TABLE _rename_rel")

            duplicates = int(con.execute(
                "SELECT count(*) FROM (SELECT event_key, object_type, object_id, count(*) c"
                " FROM event_objects GROUP BY 1, 2, 3 HAVING c > 1)"
            ).fetchone()[0])
            if duplicates:
                raise RenameError(
                    f"{duplicates} duplicate link triple(s) after the rename; rolled back"
                )

            check = _verify(con)
            report["verified"] = bool(check["ok"])
            report["problems"] = list(check["problems"])
            if not check["ok"]:
                raise RenameError(
                    "renamed store failed the pseudonymisation contract; rolled back"
                    " (no change kept):\n  - " + "\n  - ".join(check["problems"])
                )
            con.execute("COMMIT")
            report["counts"] = applied
            report["total"] = sum(applied.values())
            report["prs_new"] = int(con.execute(
                "SELECT count(*) FROM objects WHERE object_type = 'PR' AND repo = ?", [new]
            ).fetchone()[0])
            report["prs_old_after"] = int(con.execute(
                "SELECT count(*) FROM objects WHERE object_type = 'PR' AND repo = ?", [old]
            ).fetchone()[0])
            report["summary"] = summary(con)
        except Exception:
            try:
                con.execute("ROLLBACK")
            except Exception:
                pass
            raise
    finally:
        con.close()

    if collisions["count"]:
        report["notes"].append(
            f"--force kept {collisions['count']} colliding row(s) under {old};"
            " resolve them by hand before re-running"
        )
    if report.get("prs_old_after"):
        report["notes"].append(
            f"{report['prs_old_after']} PR object(s) still carry {old} (forced collisions)"
        )
    return report


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def build_parser(prog: str = "python3 -m ingest rename-repo") -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog=prog,
        description="Rewrite one repo label to another across the store, in one"
                    " transaction, after verifying that no target id exists.",
    )
    ap.add_argument("--from", dest="old", required=True, metavar="A/B",
                    help="the label the store holds today (project/slug)")
    ap.add_argument("--to", dest="new", required=True, metavar="C/D",
                    help="the label the store should hold afterwards")
    ap.add_argument("--db", required=True, metavar="DB",
                    help="store path (DuckDB file)")
    ap.add_argument("--config", default=None)
    ap.add_argument("--dry-run", action="store_true",
                    help="print the plan and the collision check, write nothing")
    ap.add_argument("--force", action="store_true",
                    help="apply the rows that do not collide; keep and report the"
                         " colliding ones instead of refusing")
    ap.add_argument("--no-backup", action="store_true",
                    help="do not copy the store before applying")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    return ap


def _print_report(report: dict) -> None:
    head = "dry run" if report["dry_run"] else "apply"
    print(f"store          {report['db']}   ({head})")
    print(f"rename         {report['old']} → {report['new']}")
    if report.get("backup"):
        print(f"backup         {report['backup']}")
    if report["unchanged"]:
        print("plan           nothing to rename — no row carries the old label")
    else:
        print("rows changed:")
        for name in sorted(report["counts"]):
            print(f"  {name:40} {report['counts'][name]}")
        print(f"  {'total':40} {report['total']}")
    print(
        f"PRs            {report['old']} {report['prs_old']} → {report['new']}"
        f" {report['prs_new']}"
        + (f"  ({report['prs_old_after']} still at {report['old']})"
           if report.get("prs_old_after") else "")
    )
    for line in report["collision_lines"]:
        print(line)
    if report["refused"]:
        print(f"refused        {report['refused']}")
    for note in report["notes"]:
        print(f"note           {note}")
    if report["dry_run"]:
        print("plan           nothing written (dry run)")
    elif report["unchanged"]:
        print("plan           unchanged — nothing written")
    else:
        s = report["summary"]
        print(f"store now      {s['events']} events, {s['prs']} PRs, as_of {s['as_of']}")
    print(
        "contract       "
        + ("OK — no free text, no canaries" if report["verified"] else "VIOLATED")
    )


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    args = build_parser().parse_args(argv)
    cfg = load_config(args.config)
    try:
        report = rename_repo(
            cfg,
            db_path=args.db,
            old=args.old,
            new=args.new,
            dry_run=bool(args.dry_run),
            force=bool(args.force),
            backup=not args.no_backup,
        )
    except (RenameError, OSError) as exc:
        print(f"rename-repo refused: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, indent=2, default=str))
    else:
        _print_report(report)
    if report["refused"]:
        print("\nRENAME REFUSED:", file=sys.stderr)
        for line in report["collision_lines"]:
            print(f"  {line}", file=sys.stderr)
        return 1
    if report["verified"] is False:
        print("\nPSEUDONYMISATION CONTRACT VIOLATED:", file=sys.stderr)
        for problem in report["problems"]:
            print(f"  - {problem}", file=sys.stderr)
        return 1
    return 0


__all__ = [
    "COLLISION_SHOWN",
    "REPO_IN_ID",
    "RenameError",
    "build_parser",
    "main",
    "rename_repo",
    "validate_label",
]
