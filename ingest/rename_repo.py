"""Operator verb: one repo label, everywhere (prd/104 §4, §8.7).

The forge change keeps every PR's number, so a PR keeps its identity and the
repo stays one repo -- but only if the store stops calling it by two names:

    python3 -m ingest rename-repo --from ENG/platform --to ENG/widget \\
        --db data/demo.duckdb [--map numbers.txt] [--verify-content prs.json] \\
        [--dry-run] [--force] [--no-backup]

What carries a repo label, and is therefore rewritten:

* ``events.repo`` and the ``<repo>#<number>`` prefix of ``events.event_key``;
* ``events.pr_id`` and ``objects.pr_id`` when ``--map`` retypes a number;
* ``objects.repo``, and the ``<repo>#<number>`` inside a ``PR:``, ``THREAD:`` or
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

**Numbering is a premise, not a fact** (§8.7). GitHub numbers issues and PRs
from one sequence, so "same number" cannot be assumed. Without ``--map`` the
command keeps the old behaviour and says so, loudly: *"numbering assumed
continuous; pass --map to verify"* (``"assumed": true`` in ``--json``). With
``--map FILE`` -- one ``dc_number gh_number`` pair per line, ``#`` comments
allowed -- only the PRs in the file are renamed, each to its stated target
number, and a PR whose number is missing from the file is **refused** (exit 1,
first 20 plus the count): renaming it would hand some other PR's history its
name. ``--map`` is the operator asserting each PR's identity; the tool still
refuses collisions and still refuses an unmapped number, and the report says
so. Targets mapped twice and duplicate lines are refused before the store is
opened.

**Force policy: merge, never overwrite.** ``--force`` applies the rows that do
not collide and leaves every colliding row under the old label, counted per
table and listed in the report. Nothing is deleted, nothing is overwritten and
nothing is merged silently: no existing row at the target is touched, and no
old row is consumed by it. The decision is per **row**, not per PR -- an event
whose own ``event_key`` is taken stays behind while its siblings move -- so a
forced run can leave one PR's history split across the two labels. That is the
honest outcome of refusing to overwrite, and it is why the report ends with
"resolve them by hand before re-running" rather than claiming success. What a
forced run never does is attach one PR's event to another PR's object: a link
only moves to an id that exists, and the transaction refuses to commit if any
link would be left pointing at an event or object that is not there.

``--verify-content FILE`` is the per-PR content check of §8.7, offline: a JSON
object ``{"<number>": {"created_at": "...", "ticket_keys": [...]}, ...}``. Each
PR at the old label is compared by its stored ``created_at`` (date part) and
its ticket-key set, and the rename is refused when any of them differs or when
a PR is missing from the file. A swap between two PRs passes every aggregate
metric and fails this.

A dry run opens the store read-only, prints the plan, the mapping and the
collision check, and writes nothing. The apply takes one backup
(``<db>.bak-rename-<stamp>``, ``--no-backup`` skips it), runs every rewrite in
**one transaction**, and ends with the store contract verify before ``COMMIT``
-- a rename that would break the pseudonymisation contract is rolled back, not
repaired.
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
    REPO_IN_ID,
    REPO_RE,
    connect,
    ensure_schema,
    imported_scope,
    record_rename,
    rename_map,
    summary,
    verify,
)
from .timeutil import utcnow

_REPO_RE = re.compile(REPO_RE)

#: How many colliding ids / mapping lines / content problems the report shows.
COLLISION_SHOWN = 20
MAPPING_SHOWN = 40


class RenameError(RuntimeError):
    """The rename cannot be done safely; nothing was committed."""


# --------------------------------------------------------------------------- #
# operator inputs
# --------------------------------------------------------------------------- #
def validate_label(value: str, what: str) -> str:
    """A repo label is ``project/slug`` and nothing else."""
    text = str(value or "").strip()
    if not _REPO_RE.fullmatch(text):
        raise RenameError(f"{what} {value!r} is not a repo label (PROJECT/slug)")
    return text


def read_map(path: str | Path) -> dict[int, int]:
    """``dc_number gh_number`` per line; ``#`` starts a comment.

    A number mapped twice and two numbers mapped to one target are both refused
    here, before the store is opened: the first is an operator slip, the second
    would move two PRs onto one name (the collision check cannot see it, because
    the target does not exist yet).
    """
    file = Path(path).expanduser()
    if not file.is_file():
        raise RenameError(f"no number map at {file}")
    pairs: dict[int, int] = {}
    targets: dict[int, int] = {}
    for lineno, raw in enumerate(file.read_text().splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) != 2:
            raise RenameError(
                f"{file}:{lineno}: expected 'dc_number gh_number', got {raw.strip()!r}"
            )
        try:
            source, target = int(parts[0]), int(parts[1])
        except ValueError:
            raise RenameError(
                f"{file}:{lineno}: both numbers must be integers, got {raw.strip()!r}"
            ) from None
        if source < 1 or target < 1:
            raise RenameError(f"{file}:{lineno}: PR numbers are positive, got {raw.strip()!r}")
        if source in pairs and pairs[source] != target:
            raise RenameError(
                f"{file}:{lineno}: #{source} is mapped twice"
                f" ({pairs[source]} and {target})"
            )
        if target in targets and targets[target] != source:
            raise RenameError(
                f"{file}:{lineno}: #{target} is the target of both"
                f" #{targets[target]} and #{source}"
            )
        pairs[source] = target
        targets[target] = source
    if not pairs:
        raise RenameError(f"{file} holds no 'dc_number gh_number' pair")
    return pairs


def read_content(path: str | Path) -> dict[int, dict]:
    """``{"<number>": {"created_at": ..., "ticket_keys": [...]}}`` (§8.7)."""
    file = Path(path).expanduser()
    if not file.is_file():
        raise RenameError(f"no content file at {file}")
    try:
        payload = json.loads(file.read_text())
    except (json.JSONDecodeError, OSError) as exc:
        raise RenameError(f"{file} is not readable JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise RenameError(f"{file} must be a JSON object keyed by PR number")
    out: dict[int, dict] = {}
    for key, value in payload.items():
        try:
            number = int(str(key).strip().lstrip("#"))
        except ValueError:
            raise RenameError(f"{file}: {key!r} is not a PR number") from None
        if not isinstance(value, dict):
            raise RenameError(f"{file}: #{number} must map to an object")
        if number in out:
            raise RenameError(f"{file}: #{number} appears twice")
        out[number] = {
            "created_at": value.get("created_at"),
            "ticket_keys": value.get("ticket_keys"),
        }
    return out


# --------------------------------------------------------------------------- #
# SQL pieces (shared by the plan and the apply, so they cannot drift)
# --------------------------------------------------------------------------- #
def _not_in(column: str, values) -> tuple[str, list]:
    """``AND col NOT IN (<the list>)``, or nothing at all when it is empty.

    The list travels as one parameter (``unnest``), so a forced run over a
    store with thousands of collisions cannot outgrow the statement.
    """
    values = [str(value) for value in values]
    if not values:
        return "", []
    return f" AND {column} NOT IN (SELECT unnest(?))", [values]


def numbers_cte(numbers: dict[int, int]) -> tuple[str, list]:
    """``nums(old_num, new_num)`` -- empty when numbering is assumed."""
    keys = sorted(numbers)
    return (
        "SELECT unnest(CAST(? AS BIGINT[])) AS old_num,"
        " unnest(CAST(? AS BIGINT[])) AS new_num",
        [keys, [numbers[key] for key in keys]],
    )


def event_map_body(old: str, new: str, skip=()) -> tuple[str, list]:
    """Every ``events`` row at ``old``, with the key and number it should hold.

    The slice starts right after ``<label>#<number>`` (``+ 2``: the separator
    and the number), so ``:act:100094`` and friends survive a retyped number.
    The shape gate (see ``shape_problems``) guarantees that every row here
    really does embed its own ``pr_id``.
    """
    skip_sql, skip_params = _not_in("e.event_key", skip)
    body = (
        "SELECT e.event_key AS ok, e.pr_id AS old_pr,"
        " coalesce(m.new_num, e.pr_id) AS new_pr,"
        " ? || '#' || CAST(coalesce(m.new_num, e.pr_id) AS VARCHAR)"
        "   || substr(e.event_key, length(?) + length(CAST(e.pr_id AS VARCHAR)) + 2) AS nk"
        " FROM events e LEFT JOIN nums m ON m.old_num = e.pr_id"
        f" WHERE e.repo = ?{skip_sql}"
    )
    return body, [new, old, old] + skip_params


def object_map_body(old: str, new: str, skip=()) -> tuple[str, list]:
    """Every ``PR:``/``THREAD:``/``PRREV:`` object at ``old`` and its new id."""
    skip_sql, skip_params = _not_in("o.object_id", skip)
    body = (
        "SELECT o.object_type AS ot, o.object_id AS oid, o.pr_id AS old_pr,"
        " coalesce(m.new_num, o.pr_id) AS new_pr,"
        " p.pre || ? || '#' || CAST(coalesce(m.new_num, o.pr_id) AS VARCHAR)"
        "   || substr(o.object_id, length(p.pre || ?)"
        "             + length(CAST(o.pr_id AS VARCHAR)) + 2) AS nid"
        " FROM objects o"
        " JOIN (VALUES ('PR', 'PR:'), ('THREAD', 'THREAD:'), ('PRREV', 'PRREV:'))"
        "   p(ot, pre) ON p.ot = o.object_type"
        " LEFT JOIN nums m ON m.old_num = o.pr_id"
        f" WHERE o.repo = ?{skip_sql}"
    )
    return body, [new, old, old] + skip_params


def rel_map_sql(old: str, new: str, numbers: dict[int, int], key_skip=(), obj_skip=()):
    """The ``event_objects`` rows that move, as ``(ok, ot, oid, nk, nid)``.

    A row is included when its key or its object id is renamed. The two ends
    move independently (a link follows whichever end moved), which is what keeps
    a forced, partial rename free of dangling links. Rows whose *target* triple
    already exists are dropped here: they would violate the primary key and,
    more importantly, attach one PR's link to another PR's event.
    """
    ev_body, ev_params = event_map_body(old, new, key_skip)
    ob_body, ob_params = object_map_body(old, new, obj_skip)
    nums_sql, nums_params = numbers_cte(numbers)
    sql = (
        f"WITH nums AS ({nums_sql}), k AS ({ev_body}), m AS ({ob_body})"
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
    return sql, nums_params + ev_params + ob_params


def _has_table(con, table: str) -> bool:
    return bool(con.execute(
        "SELECT count(*) FROM information_schema.tables"
        " WHERE table_schema = 'main' AND table_name = ?",
        [table],
    ).fetchone()[0])


# --------------------------------------------------------------------------- #
# the checks
# --------------------------------------------------------------------------- #
def shape_problems(con, old: str) -> list[str]:
    """Rows at ``old`` whose id does not embed its own label and number.

    The rewrite slices the id right after ``<label>#<number>``. A row that does
    not follow that shape cannot be rewritten by arithmetic, and guessing where
    its number sits is how a rename corrupts a key. Refuse instead.
    """
    problems: list[str] = []
    bad = con.execute(
        "SELECT count(*) FROM events"
        " WHERE repo = ? AND (pr_id IS NULL"
        "   OR substr(event_key, 1, length(?) + 1) <> ? || '#'"
        "   OR regexp_extract(event_key, '#(\\d+):', 1) <> CAST(pr_id AS VARCHAR))",
        [old, old, old],
    ).fetchone()[0]
    if bad:
        problems.append(
            f"events: {bad} row(s) at {old} without a PR number, or whose key"
            " does not embed its own label#number"
        )
    for object_type, prefix in REPO_IN_ID:
        bad = con.execute(
            "SELECT count(*) FROM objects"
            " WHERE repo = ? AND object_type = ? AND (pr_id IS NULL"
            "   OR substr(object_id, 1, length(?) + 1) <> ? || '#'"
            "   OR regexp_extract(object_id, '#(\\d+)', 1) <> CAST(pr_id AS VARCHAR))",
            [old, object_type, prefix + old, prefix + old],
        ).fetchone()[0]
        if bad:
            problems.append(
                f"objects ({object_type}): {bad} row(s) at {old} without a PR"
                " number, or whose id does not embed its own label#number"
            )
    return problems


def pr_numbers(con, old: str) -> list[int]:
    return [
        int(row[0]) for row in con.execute(
            "SELECT pr_id FROM objects WHERE object_type = 'PR' AND repo = ?"
            " ORDER BY pr_id",
            [old],
        ).fetchall()
    ]


def content_problems(con, old: str, content: dict[int, dict]) -> list[dict]:
    """Per-PR ``created_at`` / ``ticket_keys`` mismatches against the file."""
    problems: list[dict] = []
    for pr_id, created_at, ticket_keys in con.execute(
        "SELECT pr_id, created_at, ticket_keys FROM objects"
        " WHERE object_type = 'PR' AND repo = ? ORDER BY pr_id",
        [old],
    ).fetchall():
        number = int(pr_id)
        entry = content.get(number)
        if entry is None:
            problems.append({
                "number": number, "kind": "missing",
                "detail": "not in the content file",
            })
            continue
        want_date = str(entry.get("created_at") or "").strip()[:10]
        have_date = created_at.strftime("%Y-%m-%d") if created_at else ""
        if want_date and want_date != have_date:
            problems.append({
                "number": number, "kind": "created_at",
                "expected": want_date, "stored": have_date,
            })
        want_keys = entry.get("ticket_keys")
        if want_keys is not None:
            expected = sorted({
                str(key).strip().upper() for key in want_keys if str(key).strip()
            })
            stored = sorted({
                str(key).strip().upper() for key in (ticket_keys or [])
            })
            if expected != stored:
                problems.append({
                    "number": number, "kind": "ticket_keys",
                    "expected": expected, "stored": stored,
                })
    return problems


def collisions(con, old: str, new: str, numbers: dict[int, int]) -> dict:
    """Target ids that already exist, keyed by the table they would land in."""
    nums_sql, nums_params = numbers_cte(numbers)
    ev_body, ev_params = event_map_body(old, new)
    ob_body, ob_params = object_map_body(old, new)
    keys = [
        {"event_key": row[0], "target": row[1]}
        for row in con.execute(
            f"WITH nums AS ({nums_sql}), k AS ({ev_body})"
            " SELECT k.ok, k.nk FROM k JOIN events e ON e.event_key = k.nk"
            " ORDER BY k.nk",
            nums_params + ev_params,
        ).fetchall()
    ]
    objects = [
        {"object_type": row[0], "object_id": row[1], "target": row[2]}
        for row in con.execute(
            f"WITH nums AS ({nums_sql}), m AS ({ob_body})"
            " SELECT m.ot, m.oid, m.nid FROM m"
            " JOIN objects o ON o.object_type = m.ot AND o.object_id = m.nid"
            " ORDER BY m.nid",
            nums_params + ob_params,
        ).fetchall()
    ]
    rels = [
        {"event_key": row[0], "object_type": row[1], "object_id": row[2],
         "target_event_key": row[3], "target_object_id": row[4]}
        for row in con.execute(
            f"WITH nums AS ({nums_sql}), k AS ({ev_body}), m AS ({ob_body})"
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
            nums_params + ev_params + ob_params,
        ).fetchall()
    ]
    return {
        "events": keys,
        "objects": objects,
        "event_objects": rels,
        "count": len(keys) + len(objects) + len(rels),
    }


def _event_counts(con, source: str, params=()) -> tuple[int, int, int]:
    """``(keys, rows, pr_ids)`` that move in a map relation."""
    return con.execute(
        f"SELECT count(*) FILTER (WHERE nk <> ok), count(*),"
        f" count(*) FILTER (WHERE new_pr <> old_pr) FROM {source}",
        list(params),
    ).fetchone()


def _repo_less_objects(con, old: str) -> int:
    """Objects at ``old`` whose id carries no repo: ``COMMIT`` and the rest.

    Their ``repo`` column moves even though their id cannot, which is why they
    are counted separately from the map (``PR:``/``THREAD:``/``PRREV:``).
    """
    marks = ", ".join("?" * len(REPO_IN_ID))
    return int(con.execute(
        f"SELECT count(*) FROM objects WHERE repo = ? AND object_type NOT IN ({marks})",
        [old] + [object_type for object_type, _prefix in REPO_IN_ID],
    ).fetchone()[0])


def _object_counts(con, source: str, params=()) -> tuple[dict[str, int], int, int]:
    """``({type: ids}, rows, pr_ids)`` that move in a map relation."""
    per_type: dict[str, int] = {}
    rows = pr_ids = 0
    for object_type, moved, total, retyped in con.execute(
        f"SELECT ot, count(*) FILTER (WHERE nid <> oid), count(*),"
        f" count(*) FILTER (WHERE new_pr <> old_pr) FROM {source} GROUP BY ot",
        list(params),
    ).fetchall():
        per_type[str(object_type)] = int(moved)
        rows += int(total)
        pr_ids += int(retyped)
    return per_type, rows, pr_ids


def plan(
    con,
    old: str,
    new: str,
    *,
    numbers: dict[int, int] | None,
    content: dict[int, dict] | None,
    force: bool,
) -> dict:
    """Everything the command needs to know, read without writing."""
    nums = numbers or {}
    if content is not None:
        content = {int(str(key).strip().lstrip("#")): value
                   for key, value in content.items()}
    present = pr_numbers(con, old)
    unmapped = sorted(number for number in present if numbers is not None and number not in nums)
    # ``read_map`` refuses this too; the check lives here as well so a caller
    # that builds the dict itself cannot move two PRs onto one name (the
    # collision check cannot see it: the target does not exist yet).
    claimed: dict[int, int] = {}
    conflicts: list[int] = []
    for number in sorted(nums):
        target = nums[number]
        if target in claimed:
            conflicts.append(target)
        claimed[target] = number
    unused = sorted(number for number in nums if number not in present)
    mapped = len([number for number in present if number in nums]) if numbers is not None else 0

    found = collisions(con, old, new, nums)
    key_skip = [row["event_key"] for row in found["events"]] if force else []
    obj_skip = [row["object_id"] for row in found["objects"]] if force else []

    nums_sql, nums_params = numbers_cte(nums)
    ev_body, ev_params = event_map_body(old, new, key_skip)
    ob_body, ob_params = object_map_body(old, new, obj_skip)
    keys, event_rows, event_prs = _event_counts(
        con, f"(WITH nums AS ({nums_sql}) {ev_body})", nums_params + ev_params
    )
    per_type, object_rows, object_prs = _object_counts(
        con, f"(WITH nums AS ({nums_sql}) {ob_body})", nums_params + ob_params
    )
    rel_sql, rel_params = rel_map_sql(old, new, nums, key_skip, obj_skip)
    rel_rows = int(con.execute(
        f"SELECT count(*) FROM ({rel_sql}) r", rel_params
    ).fetchone()[0])

    counts: dict[str, int] = {
        "events.event_key": int(keys),
        "events.repo": int(event_rows),
        "events.pr_id": int(event_prs),
    }
    for object_type, _prefix in REPO_IN_ID:
        counts[f"objects.object_id ({object_type})"] = per_type.get(object_type, 0)
    counts["objects.repo"] = int(object_rows) + _repo_less_objects(con, old)
    counts["objects.pr_id"] = int(object_prs)
    counts["event_objects.event_key+object_id"] = rel_rows
    if _has_table(con, "annotations"):
        counts["annotations.scope"] = int(con.execute(
            "SELECT count(*) FROM annotations WHERE scope = ?", [old]
        ).fetchone()[0])
    counts = {name: value for name, value in counts.items() if value}

    return {
        "counts": counts,
        "total": sum(counts.values()),
        "collisions": found,
        "key_skip": key_skip,
        "obj_skip": obj_skip,
        "numbers": nums,
        "present": present,
        "mapped": mapped,
        "unmapped": unmapped,
        "unused": unused,
        "conflicts": sorted(set(conflicts)),
        "shape": shape_problems(con, old),
        "content": content_problems(con, old, content) if content is not None else None,
        "prs_at_old_label": len(present),
        "prs_at_new_label": int(con.execute(
            "SELECT count(*) FROM objects WHERE object_type = 'PR' AND repo = ?", [new]
        ).fetchone()[0]),
    }


def collision_report(found: dict) -> list[str]:
    """The colliding ids, first 20 per table plus the total."""
    lines: list[str] = []
    for table in ("events", "objects", "event_objects"):
        rows = found[table]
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
    if found["count"]:
        lines.append(
            f"collision      {found['count']} target id(s) in total — the"
            " continuous-numbering guarantee is broken for this pair of labels"
        )
    return lines


def _mapping_pairs(numbers: dict[int, int], present: list[int]) -> list[dict]:
    """The pairs that name a PR at this label, retyped ones first."""
    known = set(present)
    rows = [
        {"number": number, "target": numbers[number],
         "retyped": numbers[number] != number}
        for number in sorted(numbers) if number in known
    ]
    return sorted(rows, key=lambda row: (not row["retyped"], row["number"]))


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
    numbers: dict[int, int] | None = None,
    content: dict[int, dict] | None = None,
    numbers_path: str | Path | None = None,
    content_path: str | Path | None = None,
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
        state = plan(con, old, new, numbers=numbers, content=content, force=force)
        before = summary(con)
        contract = _verify(con)
    finally:
        con.close()

    refusals: list[str] = []
    if state["shape"]:
        refusals.append(
            "the store holds rows this rename cannot rewrite safely:"
            " " + "; ".join(state["shape"])
        )
    if state["unmapped"]:
        shown = ", ".join(f"#{number}" for number in state["unmapped"][:COLLISION_SHOWN])
        more = len(state["unmapped"]) - COLLISION_SHOWN
        refusals.append(
            f"{len(state['unmapped'])} PR(s) at {old} are not in the number map"
            f" ({shown}{f' … +{more}' if more > 0 else ''}): renaming one would"
            " give it another PR's name, so nothing is renamed"
        )
    if state["conflicts"]:
        refusals.append(
            "the number map sends two PRs to one target ("
            + ", ".join(f"#{target}" for target in state["conflicts"][:COLLISION_SHOWN])
            + "): one number cannot hold two histories"
        )
    if state["content"]:
        refusals.append(
            f"{len(state['content'])} per-PR content check(s) disagree with the"
            " file: the store does not hold the PRs the file describes"
        )
    if state["collisions"]["count"] and not force:
        refusals.append(
            f"{state['collisions']['count']} target id(s) already exist: the rename"
            " would merge two histories into one number (--force keeps the"
            " colliding rows under the old label)"
        )

    pairs = _mapping_pairs(state["numbers"], state["present"]) if numbers is not None else []
    report = {
        "mode": "rename-repo",
        "dry_run": bool(dry_run),
        "db": str(db),
        "old": old,
        "new": new,
        "force": bool(force),
        "backup": None,
        "counts": state["counts"],
        "total": state["total"],
        "assumed": numbers is None,
        "mapped": state["mapped"],
        "unmapped": state["unmapped"],
        "map": {
            "path": str(numbers_path) if numbers_path else None,
            "pairs": len(state["numbers"]),
            "retyped": len([row for row in pairs if row["retyped"]]),
            "unused": state["unused"],
            "rows": pairs,
        } if numbers is not None else None,
        "content": {
            "path": str(content_path) if content_path else None,
            "checked": state["prs_at_old_label"],
            "problems": state["content"] or [],
        } if content is not None else None,
        "collisions": state["collisions"],
        "collision_lines": collision_report(state["collisions"]),
        "prs_old": state["prs_at_old_label"],
        "prs_new": state["prs_at_new_label"],
        "unchanged": state["total"] == 0 and state["collisions"]["count"] == 0,
        "refused": refusals[0] if refusals else None,
        "refusals": refusals,
        "verified": bool(contract["ok"]),
        "problems": list(contract["problems"]),
        "summary": before,
        "notes": [],
    }
    if numbers is not None:
        report["notes"].append(
            f"--map asserts the identity of the {state['mapped']} PR(s) it names;"
            " collisions and unmapped numbers are still refused"
        )
        if state["unused"]:
            shown = ", ".join(f"#{number}" for number in state["unused"][:COLLISION_SHOWN])
            report["notes"].append(
                f"{len(state['unused'])} map entr(ies) name no PR at {old}"
                f" ({shown}) — another repo's, or a typo"
            )
    if refusals:
        return report
    if dry_run or report["unchanged"]:
        return report
    if not contract["ok"]:
        # Refuse to build on a store that is already off-contract: the rename
        # would either hide the problem (the failing rows move) or be blamed
        # for it (the transaction rolls back). Name it before writing.
        raise RenameError(
            "the store already fails the pseudonymisation contract; nothing was"
            " written:\n  - " + "\n  - ".join(contract["problems"])
            + "\n  (the audit reads MEGASPEED_TICKET_PROJECTS; an unset variable "
            "falls back to the fixture prefixes and reports a healthy store as "
            "violated)"
        )

    # ---- apply ---------------------------------------------------------
    if backup:
        report["backup"] = str(_backup(db))

    nums = state["numbers"]
    con = connect(db)
    try:
        # A store written by an earlier build has no ``repo_renames`` table; the
        # mapping this run records is the import side's only way to map a
        # pre-rename bundle, so the table must exist before the transaction.
        ensure_schema(con)
        con.execute("BEGIN")
        try:
            # Recompute inside the transaction: the plan ran on a read-only
            # connection, and this is the authoritative answer.
            found = collisions(con, old, new, nums)
            if found["count"] and not force:
                raise RenameError(
                    f"{found['count']} target id(s) appeared between the plan and"
                    " the apply; rolled back"
                )
            key_skip = [row["event_key"] for row in found["events"]] if force else []
            obj_skip = [row["object_id"] for row in found["objects"]] if force else []

            nums_sql, nums_params = numbers_cte(nums)
            ev_body, ev_params = event_map_body(old, new, key_skip)
            ob_body, ob_params = object_map_body(old, new, obj_skip)
            # The maps are built from the pre-rename state and pruned of any
            # row whose target id is taken, so a forced run moves what it can
            # and leaves the rest exactly as it was.
            con.execute(
                f"CREATE TEMP TABLE _rename_ev AS WITH nums AS ({nums_sql}) {ev_body}",
                nums_params + ev_params,
            )
            con.execute(
                f"CREATE TEMP TABLE _rename_obj AS WITH nums AS ({nums_sql}) {ob_body}",
                nums_params + ob_params,
            )
            con.execute(
                "DELETE FROM _rename_ev e WHERE EXISTS"
                " (SELECT 1 FROM events x WHERE x.event_key = e.nk)"
            )
            con.execute(
                "DELETE FROM _rename_obj o WHERE EXISTS"
                " (SELECT 1 FROM objects x WHERE x.object_type = o.ot"
                "  AND x.object_id = o.nid)"
            )
            rel_sql, rel_params = rel_map_sql(old, new, nums, key_skip, obj_skip)
            con.execute(f"CREATE TEMP TABLE _rename_rel AS {rel_sql}", rel_params)

            con.execute(
                "UPDATE events SET event_key = e.nk, repo = ?, pr_id = e.new_pr"
                " FROM _rename_ev e WHERE events.event_key = e.ok",
                [new],
            )
            con.execute(
                "UPDATE objects SET object_id = o.nid, repo = ?, pr_id = o.new_pr"
                " FROM _rename_obj o WHERE objects.object_type = o.ot"
                "  AND objects.object_id = o.oid",
                [new],
            )
            # A COMMIT id is a hash, so only its repo column can move -- and it
            # must, or the store keeps two labels for one repo.
            repo_less = int(con.execute(
                "UPDATE objects SET repo = ? WHERE repo = ? AND object_type NOT IN ("
                + ", ".join("?" * len(REPO_IN_ID)) + ")",
                [new, old] + [object_type for object_type, _prefix in REPO_IN_ID],
            ).fetchone()[0])
            # Links move last, as one set: delete then insert is what makes a
            # triple that would collide with an existing link impossible to
            # write, not merely unlikely.
            con.execute(
                "DELETE FROM event_objects e USING _rename_rel r"
                " WHERE e.event_key = r.ok AND e.object_type = r.ot AND e.object_id = r.oid"
            )
            con.execute("INSERT INTO event_objects SELECT nk, ot, nid FROM _rename_rel")
            annotations_moved = 0
            if _has_table(con, "annotations"):
                annotations_moved = int(con.execute(
                    "SELECT count(*) FROM annotations WHERE scope = ?", [old]
                ).fetchone()[0])
                con.execute("UPDATE annotations SET scope = ? WHERE scope = ?", [new, old])

            counts: dict[str, int] = {}
            keys, event_rows, event_prs = _event_counts(con, "_rename_ev")
            per_type, object_rows, object_prs = _object_counts(con, "_rename_obj")
            rel_rows = int(con.execute(
                "SELECT count(*) FROM _rename_rel"
            ).fetchone()[0])
            for name, value in (
                ("events.event_key", keys),
                ("events.repo", event_rows),
                ("events.pr_id", event_prs),
                ("objects.repo", object_rows + repo_less),
                ("objects.pr_id", object_prs),
                ("event_objects.event_key+object_id", rel_rows),
            ):
                if value:
                    counts[name] = int(value)
            for object_type, _prefix in REPO_IN_ID:
                if per_type.get(object_type):
                    counts[f"objects.object_id ({object_type})"] = per_type[object_type]
            if annotations_moved:
                counts["annotations.scope"] = annotations_moved
            con.execute("DROP TABLE _rename_ev")
            con.execute("DROP TABLE _rename_obj")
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
            # prd/104 §8.7: record the mapping *in the same transaction*. A bundle
            # scraped before the rename still carries the old label, and importing
            # it would otherwise resurrect a second copy of this repo (the exact
            # fault a rename exists to prevent). Rolled back with the rows.
            record_rename(con, old, new, utcnow())
            con.execute("COMMIT")
            report["counts"] = counts
            report["total"] = sum(counts.values())
            report["prs_new"] = int(con.execute(
                "SELECT count(*) FROM objects WHERE object_type = 'PR' AND repo = ?", [new]
            ).fetchone()[0])
            report["prs_old_after"] = int(con.execute(
                "SELECT count(*) FROM objects WHERE object_type = 'PR' AND repo = ?", [old]
            ).fetchone()[0])
            report["renames"] = sorted(rename_map(con).items())
            report["summary"] = summary(con)
        except Exception:
            try:
                con.execute("ROLLBACK")
            except Exception:
                pass
            raise
    finally:
        con.close()

    if report.get("renames"):
        report["notes"].append(
            "rename recorded ("
            + ", ".join(f"{old} -> {new}" for old, new in report["renames"])
            + "): an import of a bundle scraped before it is mapped onto the"
            " current label instead of resurrecting the old one"
        )
    if found["count"]:
        report["notes"].append(
            f"--force kept {found['count']} colliding row(s) under {old};"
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
    ap.add_argument("--map", default=None, metavar="PATH",
                    help="one 'dc_number gh_number' pair per line (# comments"
                         " allowed); without it the numbering is assumed")
    ap.add_argument("--verify-content", default=None, metavar="PATH",
                    help='JSON {"<number>": {"created_at": ..., "ticket_keys": [...]}}'
                         " to compare each PR against (prd/104 §8.7)")
    ap.add_argument("--dry-run", action="store_true",
                    help="print the plan, the mapping and the collision check, write nothing")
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
    if report["assumed"]:
        print("warning        numbering assumed continuous; pass --map to verify")
    else:
        mapping = report["map"]
        print(
            f"numbering      {mapping['pairs']} pair(s) from {mapping['path']}"
            f" · {mapping['retyped']} retyped · {report['mapped']} PR(s) at this label"
        )
        rows = mapping["rows"]
        shown = [row for row in rows if row["retyped"]] or rows
        for row in shown[:MAPPING_SHOWN]:
            print(f"  #{row['number']} → #{row['target']}")
        if len(shown) > MAPPING_SHOWN:
            print(f"  … {len(shown) - MAPPING_SHOWN} more pair(s)")
    if report.get("content") is not None:
        content = report["content"]
        print(
            f"content        {content['checked']} PR(s) compared by created_at and"
            f" ticket_keys against {content['path']}"
        )
        for problem in content["problems"][:COLLISION_SHOWN]:
            if problem["kind"] == "missing":
                print(f"  #{problem['number']} not in the file")
            else:
                print(
                    f"  #{problem['number']} {problem['kind']}: file"
                    f" {problem['expected']!r} ≠ store {problem['stored']!r}"
                )
        if len(content["problems"]) > COLLISION_SHOWN:
            print(f"  … {len(content['problems']) - COLLISION_SHOWN} more")
    if report.get("backup"):
        print(f"backup         {report['backup']}")
    if report["unmapped"]:
        shown = ", ".join(f"#{number}" for number in report["unmapped"][:COLLISION_SHOWN])
        more = len(report["unmapped"]) - COLLISION_SHOWN
        print(f"unmapped       {len(report['unmapped'])} PR(s): {shown}"
              + (f" … +{more}" if more > 0 else ""))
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
        numbers = read_map(args.map) if args.map else None
        content = read_content(args.verify_content) if args.verify_content else None
        report = rename_repo(
            cfg,
            db_path=args.db,
            old=args.old,
            new=args.new,
            numbers=numbers,
            content=content,
            numbers_path=args.map,
            content_path=args.verify_content,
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
    if report["refusals"]:
        print("\nRENAME REFUSED:", file=sys.stderr)
        for reason in report["refusals"]:
            print(f"  - {reason}", file=sys.stderr)
        for line in report["collision_lines"]:
            print(f"  {line}", file=sys.stderr)
        for problem in (report.get("content") or {}).get("problems", [])[:COLLISION_SHOWN]:
            print(f"  content #{problem['number']}: {problem['kind']}", file=sys.stderr)
        return 1
    if report["verified"] is False:
        print("\nPSEUDONYMISATION CONTRACT VIOLATED:", file=sys.stderr)
        for problem in report["problems"]:
            print(f"  - {problem}", file=sys.stderr)
        return 1
    return 0


__all__ = [
    "COLLISION_SHOWN",
    "MAPPING_SHOWN",
    "REPO_IN_ID",
    "RenameError",
    "build_parser",
    "collision_report",
    "collisions",
    "content_problems",
    "event_map_body",
    "main",
    "object_map_body",
    "plan",
    "pr_numbers",
    "read_content",
    "read_map",
    "rename_repo",
    "shape_problems",
    "validate_label",
]
