"""DuckDB store: schema, guarded writes, and the only read path the API uses.

Three defences, in order of strength:

1. **Allowlist** — every table and column must be declared in ``ALLOWED`` below.
   Adding a free-text column fails :func:`verify` (and ingest calls it).
2. **Shape** — no stored string value may contain whitespace. Keys, pseudonyms,
   hashes, repo slugs and enum labels do not; prose does.
3. **Canary** — the fixtures plant unique ``zzcanary…`` tokens in every
   human-authored field. If one appears in the store, ingest fails loudly.
"""

from __future__ import annotations

import json
import re
import shutil
from datetime import datetime
from pathlib import Path

import duckdb

from . import taxonomy
from .config import DEFAULT_KEY_SHAPE, DEFAULT_TICKET_PROJECTS
from .timeutil import iso, to_naive_utc, utcnow  # re-exported for existing importers

__all__ = [
    "ACTOR_ROLE_BY_TYPE", "ALLOWED", "CANARY", "connect", "ensure_schema", "iso",
    "link_agreement_problems", "link_event_pair", "list_events", "list_objects",
    "object_shape_problems", "summary",
    "to_naive_utc", "utcnow", "verify", "write_events", "write_objects", "write_run",
]

SCHEMA_SQL = Path(__file__).with_name("schema.sql")

# Pseudonym shape: two initials (prd/02) plus an optional numeric collision
# suffix, or a synthetic actor (prd/03: CI, calendar, bot:<name>). One source --
# ``taxonomy.ACTOR_TOKEN`` -- because the same shape now also validates the
# ``assignee`` / ``reporter`` object attributes (prd/86).
ACTOR_RE = taxonomy.ACTOR_TOKEN.pattern
#: What ``objects.actor`` *means* per object type (prd/44 DES-6). One column,
#: several roles: a generic ``/api/objects?actor=LaNo`` therefore returns
#: "PRs they authored, commits they authored, threads they resolved, their own
#: PERSON row and revisions they pushed" — not one relation. Read this map
#: before treating the filter as a single "by/for" predicate; a view that wants
#: one relation must also filter ``object_type``. ``None`` = the type carries
#: no actor (a TICKET is a dimension; a SPRINT is a planning window).
ACTOR_ROLE_BY_TYPE = {
    "PR": "author",        # the PR's owner (holds the ball while working)
    "COMMIT": "author",    # the commit's git author
    "THREAD": "resolver",  # who resolved the thread (not who opened it)
    "PERSON": "self",      # the row *is* the pseudonym
    "PRREV": "pusher",     # the actor who pushed this revision
    "STORY": "owner",      # assignee, falling back to reporter
    "EPIC": "owner",       # assignee, falling back to reporter
    "TICKET": None,        # a key dimension, never an actor
    "SPRINT": None,        # a planning window, never an actor
}
# content_hash is a blake2b digest (digest_size=8) in hex, nothing else.
CONTENT_HASH_RE = r"^[0-9a-f]{16}$"
REPO_RE = r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$"
# A commit hash (full or abbreviated) -- ``objects.head_commit``.
HEAD_COMMIT_RE = r"^[0-9a-f]{7,40}$"
# ``event_key`` is ``project/repo#pr_id:natural`` for Bitbucket and
# ``KEY:natural`` for Jira (``DEL-100:changelog:10190:status:0``). The shape is
# owned by :mod:`ingest.taxonomy` (both sides of the airgap need it, and the
# scrape side may not import this module); re-exported here so the import gate
# and the verifier share one definition.
EVENT_KEY_RE = taxonomy.EVENT_KEY_RE
# ``ingest_runs.run_id``: one token, no whitespace (``fixture-2026...-abcdef``).
RUN_ID_RE = r"^[A-Za-z0-9][A-Za-z0-9._:+-]{0,127}$"
# ``annotations.annotation_id``: a uuid4 hex string (prd/61).
ANNOTATION_ID_RE = r"^[0-9a-f]{32}$"
# The sources this store may hold. A source name is a closed label, not free
# text: it is the provenance column of ``ingest_runs``. ``jira-cloud`` is the
# Cloud shape of the same Jira source (prd/24): a different API surface, the
# same objects and events. ``hans`` is a Bitbucket DC **capture** imported
# offline (prd/31): the same REST payloads, read from a scrape directory.
SOURCES = (
    "fixture",
    "bitbucket-dc",
    "hans",
    "jira-fixture",
    "jira-dc",
    "jira-cloud",
    # prd/104: the same PR side, read from GitHub. Not repo-scoped: a PR needs
    # a ticket key here exactly as it does for a live DC scrape.
    "github",
)
#: Sources whose capture *is* the scope (prd/31). A hans scrape holds exactly the
#: PRs that were captured, so a PR that references no ticket key is real data,
#: not a filter bug -- a store built only from these may hold keyless PR objects.
REPO_SCOPED_SOURCES = frozenset({"hans"})
OBJECT_ID_PREFIX = {
    "PR": "PR:",
    "COMMIT": "COMMIT:",
    "TICKET": "TICKET:",
    "PERSON": "PERSON:",
    "PRREV": "PRREV:",
    "THREAD": "THREAD:",
    "EPIC": "EPIC:",
    "STORY": "STORY:",
    "SPRINT": "SPRINT:",
}
# Per-object-type state vocabulary (prd/03).
OBJECT_STATE_BY_TYPE = {
    "PR": taxonomy.OBJECT_STATE,
    "THREAD": taxonomy.THREAD_STATE,
    "EPIC": taxonomy.ISSUE_STATE,
    "STORY": taxonomy.ISSUE_STATE,
    "SPRINT": taxonomy.SPRINT_STATE,
}
# Object types whose id is a ticket key (the PRD allows keys to cross, prd/02).
KEYED_OBJECT_TYPES = ("TICKET", "EPIC", "STORY")

#: Object types whose id embeds the repo label, with the prefix it starts with.
#: ``COMMIT`` is deliberately absent: its id is a hash and the PRD says so, and
#: TICKET/EPIC/STORY/SPRINT/PERSON carry no repo either. One definition, used by
#: the rename (which rewrites them) and by the import (which maps a bundle from
#: before that rename onto the current label).
REPO_IN_ID = (("PR", "PR:"), ("THREAD", "THREAD:"), ("PRREV", "PRREV:"))

ALLOWED: dict[str, set[str]] = {
    "events": {
        "event_key", "ts", "activity", "actor", "repo", "pr_id",
        "attributes", "classifier_version", "content_hash", "as_of",
    },
    "event_objects": {"event_key", "object_type", "object_id"},
    "objects": {
        "object_type", "object_id", "repo", "pr_id", "ticket_keys", "actor",
        "state", "created_at", "closed_at", "head_commit", "message_class",
        "attributes",
    },
    "ingest_runs": {
        "run_id", "source", "as_of", "source_watermark", "classifier_version",
        "ticket_keys",
        "prs_seen", "prs_kept", "prs_dropped", "events_written", "events_skipped",
        "issues_seen", "issues_kept", "issues_skipped",
        # prd/104 §8.9: counters, not prose -- the approval-loss fidelity split a
        # GitHub run measured.
        "pushes_without_dismissal", "dismissal_setting_unknown",
    },
    # prd/61: dated team annotations (policy changes). First-party metadata, not
    # imported content: the team types it into megaspeed and it never reaches
    # the event log or the classifier. ``note`` is the one documented first-party
    # free-text column — see the carve-out in :func:`verify`.
    "annotations": {
        "annotation_id", "created_at", "date", "kind", "value", "note", "scope",
    },
    # prd/104 §8.7: the labels this store no longer uses. Two identifiers and a
    # timestamp; nothing here is prose, so the contract scan applies unchanged.
    "repo_renames": {"from_label", "to_label", "renamed_at"},
}

#: Columns :func:`ensure_schema` adds additively to a store written by an earlier
#: build. A store missing **only** these is stale, not damaged: the next write
#: creates them, and nothing in them can leak because they hold no rows yet.
#: Kept beside the ALTER statements so the two lists move together.
ADDITIVE_COLUMNS = frozenset({
    ("objects", "attributes"),
    ("ingest_runs", "issues_seen"),
    ("ingest_runs", "issues_kept"),
    ("ingest_runs", "issues_skipped"),
    ("ingest_runs", "pushes_without_dismissal"),
    ("ingest_runs", "dismissal_setting_unknown"),
    ("ingest_runs", "ticket_keys"),
    ("annotations", "note"),
})

#: The ONE first-party free-text column the store may hold (prd/02 "Scope",
#: prd/61). It is not scraped Bitbucket/Jira content: the team typed it. Every
#: other rule (the canary, the column allowlist, the closed ``kind``) still
#: applies to the table.
FIRST_PARTY_FREE_TEXT = frozenset({("annotations", "note")})

#: JSON attribute columns, checked value by value instead of as one string.
#: ``link_type`` (prd/87) is a Jira *configuration* label -- a site may name its
#: link type ``Depends on`` -- so whitespace is allowed **inside that one value**
#: and nowhere else. Every other attribute value still may not contain
#: whitespace, which is what keeps prose out of the bag; the canary scan still
#: covers the whole column, so a leaked summary is caught either way.
ATTRIBUTE_COLUMNS = frozenset({("events", "attributes"), ("objects", "attributes")})

CANARY = "zzcanary"


def connect(path: str | Path, read_only: bool = False):
    return duckdb.connect(str(path), read_only=read_only)


def ensure_schema(con) -> None:
    con.execute(SCHEMA_SQL.read_text())
    # Additive migrations for stores created by earlier builds: the schema file
    # is the contract, so a new allowlisted column must exist everywhere.
    con.execute("ALTER TABLE objects ADD COLUMN IF NOT EXISTS attributes JSON")
    for column in ("issues_seen", "issues_kept", "issues_skipped"):
        con.execute(f"ALTER TABLE ingest_runs ADD COLUMN IF NOT EXISTS {column} INTEGER")
    # prd/104 §8.9: the approval-loss fidelity counters a GitHub run carries.
    con.execute(
        "ALTER TABLE ingest_runs ADD COLUMN IF NOT EXISTS"
        " pushes_without_dismissal INTEGER"
    )
    con.execute(
        "ALTER TABLE ingest_runs ADD COLUMN IF NOT EXISTS"
        " dismissal_setting_unknown BOOLEAN"
    )
    # prd/27: the explicit key set an import enforced, so ``--verify`` can scope
    # the store the same way the bundle did (a store built from epics has no
    # MEGASPEED_TICKET_KEYS to read).
    con.execute("ALTER TABLE ingest_runs ADD COLUMN IF NOT EXISTS ticket_keys VARCHAR[]")
    # prd/61: annotations are a table, not a file. ``CREATE TABLE IF NOT EXISTS``
    # in the schema above is the migration for an existing store (the new table
    # starts empty); a store written by an earlier prd/61 build still gets the
    # ``note`` column additively.
    con.execute("ALTER TABLE annotations ADD COLUMN IF NOT EXISTS note VARCHAR")


# --------------------------------------------------------------------------- #
# writes (used by ingest only)
# --------------------------------------------------------------------------- #
# Rows are staged as a DuckDB relation (``con.values(*rows)``) and merged with
# one ``INSERT ... SELECT`` / ``UPDATE ... FROM`` per batch. The Python client's
# ``executemany`` runs one statement per row (and ``INSERT OR IGNORE`` against a
# primary key scans for every row), which made import ~9 ms/event (NFR-1).
# ``colN`` is the relation's positional column name; the explicit casts keep the
# inferred type stable when the first row of a batch has a NULL optional field.
INSERT_EVENT = """
INSERT INTO events
    (event_key, ts, activity, actor, repo, pr_id, attributes, classifier_version, content_hash, as_of)
SELECT col0, col1, col2, col3, CAST(col4 AS VARCHAR), CAST(col5 AS BIGINT),
       CAST(col6 AS JSON), col7, CAST(col8 AS VARCHAR), col9
FROM incoming
"""

UPDATE_EVENT = """
UPDATE events SET
    ts = s.col1, activity = s.col2, actor = s.col3,
    repo = CAST(s.col4 AS VARCHAR), pr_id = CAST(s.col5 AS BIGINT),
    attributes = CAST(s.col6 AS JSON), classifier_version = s.col7,
    content_hash = CAST(s.col8 AS VARCHAR), as_of = s.col9
FROM incoming s
WHERE events.event_key = s.col0
"""

INSERT_REL = """
INSERT OR IGNORE INTO event_objects (event_key, object_type, object_id)
SELECT col0, col1, col2 FROM relations_rel
"""

INSERT_OBJECT = """
INSERT OR REPLACE INTO objects
    (object_type, object_id, repo, pr_id, ticket_keys, actor, state, created_at, closed_at, head_commit,
     message_class, attributes)
SELECT col0, col1, CAST(col2 AS VARCHAR), CAST(col3 AS BIGINT), CAST(col4 AS VARCHAR[]),
       CAST(col5 AS VARCHAR), CAST(col6 AS VARCHAR), CAST(col7 AS TIMESTAMP),
       CAST(col8 AS TIMESTAMP), CAST(col9 AS VARCHAR), CAST(col10 AS VARCHAR),
       CAST(col11 AS JSON)
FROM objects_in
"""

#: Rows per staged relation. Big enough that the per-statement cost disappears,
#: small enough that a 1M-event bundle does not build one enormous VALUES list.
BATCH_ROWS = 5_000


def _batches(rows: list, size: int = BATCH_ROWS):
    for start in range(0, len(rows), size):
        yield rows[start : start + size]

INSERT_RUN = """
INSERT OR REPLACE INTO ingest_runs
    (run_id, source, as_of, source_watermark, classifier_version, ticket_keys,
     prs_seen, prs_kept, prs_dropped, events_written, events_skipped,
     issues_seen, issues_kept, issues_skipped,
     pushes_without_dismissal, dismissal_setting_unknown)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


def _json_attr(value) -> dict:
    if isinstance(value, str):
        return json.loads(value or "{}")
    return dict(value or {})


def write_events(con, events: list[dict], relations: list[tuple[str, str, str]]) -> tuple[int, int]:
    """Upsert events by natural key; return ``(inserted, updated)``.

    A row is only rewritten when its content actually changed. That gives two
    things the old ``INSERT OR IGNORE`` could not:

    * derived attributes computed after the fact (``approvals_lost``) converge
      on re-ingest instead of being frozen at whatever run saw the row first;
    * bumping ``classifier_version`` and replaying the same raw source
      re-derives every existing row (`prd/02`: reproducible/tunable).
    """
    if not events:
        for batch in _batches(relations):
            relations_rel = con.values(*batch)
            con.execute(INSERT_REL)
        return 0, 0

    existing: dict[str, tuple] = {}
    keys = [e["event_key"] for e in events]
    for start in range(0, len(keys), BATCH_ROWS):
        chunk = keys[start : start + BATCH_ROWS]
        placeholders = ",".join("?" * len(chunk))
        for row in con.execute(
            "SELECT event_key, ts, activity, actor, repo, pr_id, CAST(attributes AS VARCHAR),"
            f" classifier_version, content_hash FROM events WHERE event_key IN ({placeholders})",
            chunk,
        ).fetchall():
            existing[row[0]] = row

    inserts: list[dict] = []
    updates: list[dict] = []
    for event in events:
        row = existing.get(event["event_key"])
        if row is None:
            inserts.append(event)
            continue
        changed = (
            row[1] != event["ts"]
            or row[2] != event["activity"]
            or row[3] != event["actor"]
            or row[4] != event["repo"]
            or row[5] != event["pr_id"]
            or _json_attr(row[6]) != event["attributes"]
            or row[7] != event["classifier_version"]
            or row[8] != event["content_hash"]
        )
        if changed:
            updates.append(event)

    if inserts:
        for batch in _batches(inserts):
            incoming = con.values(
                *[
                    (
                        e["event_key"], e["ts"], e["activity"], e["actor"], e["repo"], e["pr_id"],
                        json.dumps(e["attributes"], separators=(",", ":"), sort_keys=True),
                        e["classifier_version"], e["content_hash"], e["as_of"],
                    )
                    for e in batch
                ]
            )
            con.execute(INSERT_EVENT)
    if updates:
        for batch in _batches(updates):
            incoming = con.values(
                *[
                    (
                        e["event_key"], e["ts"], e["activity"], e["actor"], e["repo"], e["pr_id"],
                        json.dumps(e["attributes"], separators=(",", ":"), sort_keys=True),
                        e["classifier_version"], e["content_hash"], e["as_of"],
                    )
                    for e in batch
                ]
            )
            con.execute(UPDATE_EVENT)
        # Objects attached to a rewritten event may have changed too (e.g. a
        # merge commit that only a later ingest knows about).
        stale = [e["event_key"] for e in updates]
        for start in range(0, len(stale), BATCH_ROWS):
            chunk = stale[start : start + BATCH_ROWS]
            placeholders = ",".join("?" * len(chunk))
            chunk_set = set(chunk)
            con.execute(
                f"DELETE FROM event_objects WHERE event_key IN ({placeholders})", chunk
            )
            for batch in _batches([rel for rel in relations if rel[0] in chunk_set]):
                relations_rel = con.values(*batch)
                con.execute(INSERT_REL)

    rewritten = {e["event_key"] for e in updates}
    fresh_relations = [rel for rel in relations if rel[0] not in rewritten]
    if fresh_relations:
        for batch in _batches(fresh_relations):
            relations_rel = con.values(*batch)
            con.execute(INSERT_REL)
    return len(inserts), len(updates)


def write_objects(con, objects: list[dict]) -> None:
    if not objects:
        return
    for batch in _batches(objects):
        objects_in = con.values(
            *[
                (
                    o["object_type"], o["object_id"], o.get("repo"), o.get("pr_id"),
                    o.get("ticket_keys") or [], o.get("actor"), o.get("state"),
                    o.get("created_at"), o.get("closed_at"), o.get("head_commit"),
                    o.get("message_class"),
                    json.dumps(o.get("attributes") or {}, separators=(",", ":"), sort_keys=True),
                )
                for o in batch
            ]
        )
        con.execute(INSERT_OBJECT)


def write_run(con, run: dict) -> None:
    con.execute(
        INSERT_RUN,
        (
            run["run_id"], run["source"], run["as_of"], run["source_watermark"],
            run["classifier_version"],
            # prd/18/prd/27: the explicit key set this import enforced. NULL (not
            # an empty list) means "prefix-scoped", which is what --verify reads
            # to decide whether a set can be enforced store-wide at all.
            sorted(str(k).strip().upper() for k in run.get("ticket_keys") or () if str(k).strip())
            or None,
            run["prs_seen"], run["prs_kept"],
            run["prs_dropped"], run["events_written"], run["events_skipped"],
            # Jira sources count issues where Bitbucket counts PRs; a run only
            # fills the half that belongs to its source (prd/11 §8: per-source
            # cursors and per-source counters).
            int(run.get("issues_seen") or 0),
            int(run.get("issues_kept") or 0),
            int(run.get("issues_skipped") or 0),
            # ``None`` when the bundle did not carry the counters: a run that
            # never measured the dismissal setting is not a run that measured
            # zero (§8.9).
            None if run.get("pushes_without_dismissal") is None
            else int(run["pushes_without_dismissal"]),
            None if run.get("dismissal_setting_unknown") is None
            else bool(run["dismissal_setting_unknown"]),
        ),
    )


def backup_db(path: str | Path, tag: str) -> Path:
    """Copy the store next to itself, **before** any connection opens it.

    On Windows a DuckDB file held open by this process cannot be copied
    (WinError 32: sharing violation). The caller must take the backup first and
    only then connect; this helper exists so the ordering cannot drift again.
    """
    source = Path(path)
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    target = Path(str(source) + f".pre-{tag}-{stamp}.duckdb")
    shutil.copy2(source, target)
    return target


#: ``repo_renames``: how a renamed label is followed to the one the store uses
#: now. A chain (A->B, B->C) is followed, so a bundle from two renames ago still
#: lands on C; the depth bound makes a hand-edited cycle terminate.
RENAME_DEPTH = 8


def record_rename(con, old: str, new: str, at) -> None:
    """Record that ``old`` is now ``new`` (inside the rename's transaction)."""
    con.execute(
        "INSERT OR REPLACE INTO repo_renames"
        " (from_label, to_label, renamed_at) VALUES (?, ?, ?)",
        [str(old), str(new), at],
    )


def rename_map(con) -> dict[str, str]:
    """``{old_label: new_label}`` as recorded by ``rename-repo``."""
    return {
        str(old): str(new)
        for old, new in con.execute(
            "SELECT from_label, to_label FROM repo_renames"
            " ORDER BY renamed_at, from_label"
        ).fetchall()
    }


def resolve_label(mapping: dict[str, str], label: str) -> str:
    """Follow ``label`` through the recorded renames; unchanged when unknown."""
    seen = {label}
    current = label
    for _ in range(RENAME_DEPTH):
        following = mapping.get(current)
        if not following or following in seen:
            return current
        seen.add(following)
        current = following
    return current


def imported_scope(con) -> tuple[str, ...]:
    """The explicit key set this store's imports agreed on; ``()`` = prefixes.

    ``--verify`` has no bundle to read, so it takes the scope from the runs that
    built the store: a store imported only by key-scoped runs -- an explicit set
    (prd/18) or an epic set resolved to epics + children (prd/27) -- must be
    verified against that same set, because its keys need not share the
    configured project prefixes. A store that also holds a prefix-scoped run, or
    has no runs at all, reports no set: the two scopes cannot both be enforced.
    """
    try:
        rows = con.execute("SELECT ticket_keys FROM ingest_runs").fetchall()
    except Exception:  # a store from a build without the column
        return ()
    sets = [tuple(sorted(str(k) for k in (row[0] or ()))) for row in rows]
    if not sets or any(not keys for keys in sets):
        return ()
    return tuple(dict.fromkeys(key for keys in sets for key in keys))


def repo_scoped_store(con) -> bool:
    """Does this store hold a **repo-scoped capture** (prd/31)?

    A hans scrape holds exactly the PRs that were captured, so it imports PRs
    that reference no ticket key. Once such a capture is in the store, "every PR
    has a ticket key" is no longer a property the audit can require -- and it
    does not need to: the import gate (``importer.validate_bundle``) still
    rejects a keyless PR from *every other* source, so the only way one can be
    written is through a repo-scoped bundle.
    """
    try:
        rows = {str(row[0]) for row in con.execute(
            "SELECT DISTINCT source FROM ingest_runs"
        ).fetchall()}
    except Exception:  # a store from a build without the table/column
        return False
    return bool(rows & REPO_SCOPED_SOURCES)


# --------------------------------------------------------------------------- #
# reads (shared by the API and the verifier)
# --------------------------------------------------------------------------- #
def list_events(con, start: datetime | None = None, end: datetime | None = None, limit: int | None = None) -> list[dict]:
    where, params = [], []
    if start is not None:
        where.append("ts >= ?")
        params.append(start)
    if end is not None:
        where.append("ts <= ?")
        params.append(end)
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    rows = con.execute(
        "SELECT event_key, ts, activity, actor, repo, pr_id, attributes, as_of FROM events"
        + clause
        + " ORDER BY ts ASC, event_key ASC"
        + (f" LIMIT {int(limit)}" if limit else ""),
        params,
    ).fetchall()
    if not rows:
        return []
    keys = [r[0] for r in rows]
    rel: dict[str, list[str]] = {k: [] for k in keys}
    placeholders = ",".join("?" * len(keys))
    for key, _otype, oid in con.execute(
        f"SELECT event_key, object_type, object_id FROM event_objects WHERE event_key IN ({placeholders})"
        " ORDER BY object_type, object_id",
        keys,
    ).fetchall():
        rel[key].append(oid)
    out = []
    for key, ts, activity, actor, repo, pr_id, attributes, as_of in rows:
        out.append(
            {
                "key": key,
                "ts": iso(ts),
                "activity": activity,
                "actor": actor,
                "objects": rel.get(key, []),
                "attributes": json.loads(attributes) if isinstance(attributes, str) else (attributes or {}),
                "repo": repo,
                "pr_id": pr_id,
                "as_of": iso(as_of) if as_of else None,
            }
        )
    return out


def list_objects(con, object_type: str | None = None) -> list[dict]:
    sql = (
        "SELECT object_type, object_id, repo, pr_id, ticket_keys, actor, state,"
        " created_at, closed_at, head_commit, message_class, CAST(attributes AS VARCHAR) FROM objects"
    )
    params: list = []
    if object_type:
        sql += " WHERE object_type = ?"
        params.append(object_type)
    sql += " ORDER BY object_type, object_id"
    out = []
    for row in con.execute(sql, params).fetchall():
        (otype, oid, repo, pr_id, keys, actor, state, created, closed, head, mclass, attrs) = row
        out.append(
            {
                "object_type": otype,
                "object_id": oid,
                "repo": repo,
                "pr_id": pr_id,
                "ticket_keys": list(keys or []),
                "actor": actor,
                "state": state,
                "created_at": iso(created) if created else None,
                "closed_at": iso(closed) if closed else None,
                "head_commit": head,
                "message_class": mclass,
                "attributes": _json_attr(attrs),
            }
        )
    return out


def summary(con) -> dict:
    events, first, last = con.execute("SELECT count(*), min(ts), max(ts) FROM events").fetchone()
    counts = {
        row[0]: int(row[1])
        for row in con.execute(
            "SELECT object_type, count(*) FROM objects GROUP BY object_type"
        ).fetchall()
    }
    run = con.execute(
        "SELECT as_of, source, prs_seen, prs_kept, prs_dropped FROM ingest_runs ORDER BY as_of DESC LIMIT 1"
    ).fetchone()
    # prd/38 #18: a combined tenant has more than one ingest run (Bitbucket PRs,
    # then Jira issues). The latest run is the Jira one and its PR counters are
    # legitimately 0, which made Sources read "131 kept of 0 seen". The PR
    # counters are a fact of the last run that actually saw PRs; the snapshot
    # (as_of) stays the latest run, because that is when the store was captured.
    pr_run = con.execute(
        "SELECT prs_seen, prs_kept, prs_dropped FROM ingest_runs"
        " WHERE prs_seen > 0 ORDER BY as_of DESC LIMIT 1"
    ).fetchone()
    # prd/63 F27/V-B: a combined tenant has more than one source; the Sources
    # page must show each run, not only the latest one's name.
    runs = [
        {
            "source": row[0],
            "as_of": iso(row[1]) if row[1] else None,
            "prs_seen": int(row[2] or 0),
            "prs_kept": int(row[3] or 0),
            "prs_dropped": int(row[4] or 0),
        }
        for row in con.execute(
            "SELECT source, as_of, prs_seen, prs_kept, prs_dropped"
            " FROM ingest_runs ORDER BY as_of"
        ).fetchall()
    ]
    return {
        "events": int(events or 0),
        "prs": counts.get("PR", 0),
        "commits": counts.get("COMMIT", 0),
        # Jira side (prd/03): the ticket layer the PRs join to.
        "epics": counts.get("EPIC", 0),
        "stories": counts.get("STORY", 0),
        "sprints": counts.get("SPRINT", 0),
        "first_ts": iso(first) if first else None,
        "last_ts": iso(last) if last else None,
        "as_of": iso(run[0]) if run else None,
        "source": run[1] if run else None,
        "prs_seen": int(pr_run[0]) if pr_run else 0,
        "prs_kept": int(pr_run[1]) if pr_run else 0,
        "prs_dropped": int(pr_run[2]) if pr_run else 0,
        "runs": runs,
    }


# --------------------------------------------------------------------------- #
# verification — the pseudonymisation gate
# --------------------------------------------------------------------------- #
def _string_columns(con) -> list[tuple[str, str, str]]:
    """All string-ish columns, including array element columns."""
    tables = [r[0] for r in con.execute(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = 'main'"
    ).fetchall()]
    cols = []
    for table in tables:
        for name, dtype in con.execute(
            "SELECT column_name, data_type FROM information_schema.columns"
            " WHERE table_schema = 'main' AND table_name = ?",
            [table],
        ).fetchall():
            if dtype in ("VARCHAR", "JSON", "VARCHAR[]"):
                cols.append((table, name, dtype))
    return cols


def _scan(con, table: str, column: str, dtype: str, predicate: str, params: list) -> int:
    """Count values in a (possibly array) string column matching a SQL predicate
    over the alias ``v``.

    A column the store does not have holds no bad values: the missing column is
    already reported by the allowlist check, and raising a BinderException here
    would turn a schema-drift report into a crash.
    """
    present = {
        row[0]
        for row in con.execute(
            "SELECT column_name FROM information_schema.columns"
            " WHERE table_schema = 'main' AND table_name = ?",
            [table],
        ).fetchall()
    }
    if column not in present:
        return 0
    if dtype == "VARCHAR[]":
        source = f'SELECT unnest("{column}") AS v FROM "{table}"'
    else:
        source = f'SELECT CAST("{column}" AS VARCHAR) AS v FROM "{table}"'
    sql = f"SELECT count(*) FROM ({source}) WHERE v IS NOT NULL AND {predicate}"
    return int(con.execute(sql, params).fetchone()[0])


def _attribute_text_problems(con, table: str, column: str) -> list[str]:
    """Whitespace in an attribute bag, value by value (prd/86/87).

    The blanket rule is "no stored string contains whitespace". The one
    exception is ``link_type``: a Jira link type is *configuration* (a site may
    call it ``Depends on``), so it is kept verbatim -- but only that value is
    exempt. Every other string in the bag is still scanned, and the canary scan
    still covers the serialised column, so scraped prose is caught either way.
    """
    bad = 0
    for (raw,) in con.execute(
        f'SELECT DISTINCT CAST("{column}" AS VARCHAR) FROM "{table}"'
    ).fetchall():
        try:
            payload = json.loads(raw) if isinstance(raw, str) else (raw or {})
        except json.JSONDecodeError:
            continue  # the vocabulary check reports the malformed row
        bad += sum(1 for value in _attribute_strings(payload) if any(c.isspace() for c in value))
    if bad:
        return [f"{table}.{column}: {bad} attribute value(s) contain whitespace"]
    return []


def _attribute_strings(node, *, in_links: bool = False):
    """Every string value in an attribute bag except a link entry's ``type``."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key in ("links_out", "links_in") and isinstance(value, (list, tuple)):
                yield from _attribute_strings(value, in_links=True)
            elif key == "link_type" or (in_links and key == "type"):
                continue  # a link type name is configuration; see above
            else:
                yield from _attribute_strings(value, in_links=False)
    elif isinstance(node, (list, tuple)):
        for item in node:
            yield from _attribute_strings(item, in_links=in_links)
    elif isinstance(node, str):
        yield node


def link_event_pair(event_key: str) -> tuple[str, str] | None:
    """``(canonical key, other key)`` of a current-state link event, else ``None``.

    The reducer keys a current dependency by the *sorted* pair plus the link
    type (``DEL-10:DEL-11:link:10000``) and prefixes it with the canonical
    (sorted-first) key, so the event key names both ends. A changelog-derived
    link event (``DEL-10:changelog:77:link:0``) is per issue and carries its
    counterpart in ``other_key`` instead.
    """
    parts = str(event_key).split(":")
    if len(parts) != 5 or parts[3] != "link" or parts[1] != parts[0]:
        return None
    return parts[0], parts[2]


def link_agreement_problems(con) -> list[str]:
    """Attributes and events must agree about the current dependency set (prd/87).

    Both representations are written by the same reducer, so a disagreement is a
    reducer bug: every ``links_out`` / ``links_in`` entry must have a
    ``link_added`` for its ``(other, link_type_id)`` pair with no later
    ``link_removed``. Checking it here means the next reader finds the bug
    instead of a delivery manager finding a missing edge.

    The reverse direction (every surviving event pair present on both tickets)
    is deliberately not asserted: an incremental scrape may rewrite one end and
    not the other, which is not a defect.
    """
    problems: list[str] = []
    keys: dict[str, str] = {}
    attributes: dict[str, set[tuple[str, int]]] = {}
    # An older store predates the attribute column entirely; the missing-column
    # report above is the finding, and there is nothing to cross-check here.
    columns = {
        row[0]
        for row in con.execute(
            "SELECT column_name FROM information_schema.columns"
            " WHERE table_schema = 'main' AND table_name = 'objects'"
        ).fetchall()
    }
    if "attributes" not in columns:
        return problems
    for oid, ticket_keys, raw in con.execute(
        "SELECT object_id, ticket_keys, CAST(attributes AS VARCHAR) FROM objects"
        " WHERE object_type IN ('STORY','EPIC')"
    ).fetchall():
        oid = str(oid)
        keys[oid] = str((list(ticket_keys or [None]))[0] or oid.partition(":")[2])
        try:
            payload = json.loads(raw) if isinstance(raw, str) else (raw or {})
        except json.JSONDecodeError:
            continue
        pairs: set[tuple[str, int]] = set()
        for side in ("links_out", "links_in"):
            for entry in payload.get(side) or ():
                if not isinstance(entry, dict):
                    continue
                other, type_id = entry.get("other"), entry.get("type_id")
                if isinstance(other, str) and isinstance(type_id, int) and not isinstance(type_id, bool):
                    pairs.add((other, type_id))
        if pairs:
            attributes[oid] = pairs

    history: dict[tuple[str, str, int], list[tuple]] = {}
    for oid, event_key, ts, activity, raw in con.execute(
        "SELECT eo.object_id, e.event_key, e.ts, e.activity,"
        " CAST(e.attributes AS VARCHAR)"
        " FROM events e JOIN event_objects eo ON eo.event_key = e.event_key"
        " WHERE e.activity IN ('link_added','link_removed')"
    ).fetchall():
        oid = str(oid)
        try:
            attrs = json.loads(raw) if isinstance(raw, str) else (raw or {})
        except json.JSONDecodeError:
            continue
        type_id = attrs.get("link_type_id")
        if isinstance(type_id, bool) or not isinstance(type_id, int):
            continue  # the closed-vocabulary check reports it
        counterpart = ""
        pair = link_event_pair(str(event_key))
        if pair is not None:
            canonical, noncanonical = pair
            counterpart = noncanonical if keys.get(oid) == canonical else canonical
        else:
            other = str(attrs.get("other_key") or "")
            if other and other != keys.get(oid):
                counterpart = other
        if not counterpart:
            continue
        history.setdefault((oid, counterpart, type_id), []).append((ts, str(activity)))

    for oid, pairs in sorted(attributes.items()):
        label = f"STORY/EPIC {keys.get(oid) or oid}"
        for other, type_id in sorted(pairs):
            events = history.get((oid, other, type_id))
            if not events:
                problems.append(
                    f"{label}: attribute link {other} (type {type_id}) has no link_added event"
                )
                continue
            # A same-instant add wins: a re-add at the removal's timestamp is
            # still a live link.
            last_ts, last_activity = max(events, key=lambda row: (row[0], row[1] == "link_added"))
            if last_activity != "link_added":
                problems.append(
                    f"{label}: attribute link {other} (type {type_id}) is current but the"
                    f" last event is {last_activity} at {iso(last_ts)}"
                )
    return problems


def object_shape_problems(
    otype: str,
    oid: str,
    state: str | None,
    key_shape: str = DEFAULT_KEY_SHAPE,
    key_set: tuple[str, ...] = (),
) -> list[str]:
    """Shape problems for one ``objects`` row (shared by verify and the gate)."""
    problems: list[str] = []
    prefix = OBJECT_ID_PREFIX.get(otype)
    if prefix and not str(oid).startswith(prefix):
        problems.append(f"object {oid!r} does not match its type {otype!r}")
    elif otype == "PR" and not re.search(r"#\d+$", str(oid)):
        problems.append(f"PR object id without a numeric id: {oid!r}")
    elif otype == "COMMIT" and not re.fullmatch(r"COMMIT:[0-9a-f]{7,40}", str(oid)):
        problems.append(f"COMMIT object id is not a hash: {oid!r}")
    elif otype in KEYED_OBJECT_TYPES:
        key = str(oid).partition(":")[2]
        if not re.fullmatch(key_shape, key):
            problems.append(f"{otype} object id is not a key: {oid!r}")
        elif key_set and key.upper() not in key_set:
            problems.append(
                f"{otype} object id is outside the configured ticket keys: {oid!r}"
            )
    elif otype == "PERSON" and not re.fullmatch(ACTOR_RE, str(oid).partition(":")[2]):
        problems.append(f"PERSON object id is not a pseudonym: {oid!r}")
    elif otype == "PRREV" and not re.fullmatch(
        # prd/104 §8.4: a revision is either positional (DC: ``:1``) or
        # content-addressed on the head sha (GitHub: ``:h1a2b3c4``), so a push
        # id cannot restart at 1 after a cursor cutoff and replace an older one.
        r"PRREV:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#\d+:(?:\d+|h[0-9a-f]{7,40})",
        str(oid),
    ):
        problems.append(f"{otype} object id has an unexpected shape: {oid!r}")
    elif otype == "THREAD" and not re.fullmatch(
        # prd/104 §8.4: a review comment and a conversation comment come from
        # two tables whose numeric ids can collide, so the suffix carries a
        # kind marker. The legacy ``:<int>`` stays accepted.
        r"THREAD:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#\d+:[rc]?\d+", str(oid)
    ):
        problems.append(f"{otype} object id has an unexpected shape: {oid!r}")
    elif otype == "SPRINT" and not re.fullmatch(
        r"SPRINT:[A-Z][A-Z0-9_]{0,9}#\d+", str(oid)
    ):
        problems.append(f"SPRINT object id has an unexpected shape: {oid!r}")
    allowed_states = OBJECT_STATE_BY_TYPE.get(otype)
    if allowed_states is not None and state is not None and state not in allowed_states:
        problems.append(
            f"{otype} {oid!r}: state {state!r} outside {sorted(allowed_states)}"
        )
    return problems


def verify(con, key_shape: str = DEFAULT_KEY_SHAPE,
           ticket_projects: tuple[str, ...] = DEFAULT_TICKET_PROJECTS,
           ticket_keys: tuple[str, ...] = ()) -> dict:
    """Return a report; ``ok`` is False if any part of the contract is broken.

    The guard is deliberately about *content class*, not only container shape:
    every string column must hold something of a known shape (a pseudonym, a
    hex hash, a repo slug, a key allowed by the configured scope, a closed
    label). The old whitespace check alone blessed camelCase names, prose-like
    hashes and garbage enum values.

    ``ticket_keys`` is the explicit key set (prd/18): when non-empty it replaces
    the prefix check, so a store built with ``MEGASPEED_TICKET_KEYS=DEL-100`` is
    rejected if it holds ``DEL-101`` (and vice versa).
    """
    problems: list[str] = []
    key_set = sorted({str(k).strip().upper() for k in ticket_keys or () if str(k).strip()})

    tables = {r[0] for r in con.execute(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = 'main'"
    ).fetchall()}
    for table in sorted(tables):
        if table not in ALLOWED:
            problems.append(f"undeclared table: {table}")
            continue
        columns = {r[0] for r in con.execute(
            "SELECT column_name FROM information_schema.columns"
            " WHERE table_schema = 'main' AND table_name = ?",
            [table],
        ).fetchall()}
        extra = columns - ALLOWED[table]
        missing = ALLOWED[table] - columns
        if extra:
            problems.append(f"{table}: columns outside the allowlist: {sorted(extra)}")
        if missing:
            # A store built by an earlier build is not a content violation, and
            # saying only "missing expected columns" beside VIOLATED sends the
            # operator looking for a leak. Name the fix when the drift is
            # exactly the additive kind a write repairs by itself.
            stale = all((table, column) in ADDITIVE_COLUMNS for column in missing)
            hint = " (the store predates them; the next import adds them)" if stale else ""
            problems.append(
                f"{table}: missing expected columns: {sorted(missing)}{hint}"
            )

    # No whitespace anywhere in a stored string: prose has spaces, identifiers
    # (keys, pseudonyms, hashes, repo slugs, enum labels) do not. The ONE
    # exception is ``annotations.note``: first-party team metadata, never
    # scraped content (prd/02 "Scope", prd/61), so prose is the point. The
    # canary scan below still covers it — if scraped text ever reached the note
    # column through a leaked bundle, the canary still fails.
    for table, column, dtype in _string_columns(con):
        if (table, column) not in FIRST_PARTY_FREE_TEXT:
            if (table, column) in ATTRIBUTE_COLUMNS:
                problems.extend(_attribute_text_problems(con, table, column))
            else:
                bad = _scan(con, table, column, dtype, r"regexp_matches(v, '\s')", [])
                if bad:
                    problems.append(f"{table}.{column}: {bad} value(s) contain whitespace")
        leaked = _scan(con, table, column, dtype, "lower(v) LIKE ?", [f"%{CANARY}%"])
        if leaked:
            problems.append(f"{table}.{column}: {leaked} canary value(s) leaked")

    # Closed vocabularies actually hold.
    for (activity,) in con.execute("SELECT DISTINCT activity FROM events").fetchall():
        if activity not in taxonomy.ACTIVITIES:
            problems.append(f"activity outside vocabulary: {activity!r}")
    for (attrs,) in con.execute("SELECT DISTINCT attributes FROM events").fetchall():
        try:
            payload = json.loads(attrs) if isinstance(attrs, str) else (attrs or {})
            taxonomy.check_attributes(payload)
        except (taxonomy.TaxonomyError, json.JSONDecodeError) as exc:
            problems.append(f"invalid attributes: {exc}")
    for (otype,) in con.execute("SELECT DISTINCT object_type FROM objects").fetchall():
        if otype not in taxonomy.OBJECT_TYPES:
            problems.append(f"object type outside vocabulary: {otype!r}")
    # prd/61: an annotation's ``kind`` is enumerated like every other label; the
    # ``note`` is deliberately NOT inspected for content class (first-party).
    if "annotations" in tables:
        bad = _scan(
            con, "annotations", "kind", "VARCHAR",
            f"v NOT IN ({','.join('?' * len(taxonomy.ANNOTATION_KINDS))})",
            sorted(taxonomy.ANNOTATION_KINDS),
        )
        if bad:
            problems.append(f"annotations.kind: {bad} value(s) outside the closed vocabulary")
        bad = _scan(
            con, "annotations", "annotation_id", "VARCHAR",
            "NOT regexp_matches(v, ?)", [ANNOTATION_ID_RE],
        )
        if bad:
            problems.append(f"annotations.annotation_id: {bad} value(s) outside the expected shape")
        bad = _scan(
            con, "annotations", "scope", "VARCHAR",
            "v <> '' AND NOT regexp_matches(v, ?)", [REPO_RE],
        )
        if bad:
            problems.append(f"annotations.scope: {bad} value(s) outside the expected shape")
    object_columns = {
        row[0]
        for row in con.execute(
            "SELECT column_name FROM information_schema.columns"
            " WHERE table_schema = 'main' AND table_name = 'objects'"
        ).fetchall()
    }
    if "attributes" in object_columns:
        for (attrs,) in con.execute(
            "SELECT DISTINCT CAST(attributes AS VARCHAR) FROM objects"
        ).fetchall():
            try:
                payload = json.loads(attrs) if isinstance(attrs, str) else (attrs or {})
                taxonomy.check_object_attributes(payload)
            except (taxonomy.TaxonomyError, json.JSONDecodeError) as exc:
                problems.append(f"invalid object attributes: {exc}")
        # prd/86: a target start after its end is a planning error in the data.
        # Report it; never silently fix, swap or drop it -- the store must show
        # the plan someone actually entered.
        for oid, start, end in con.execute(
            "SELECT object_id,"
            " CAST(json_extract_string(attributes, '$.target_start') AS VARCHAR),"
            " CAST(json_extract_string(attributes, '$.target_end') AS VARCHAR)"
            " FROM objects WHERE object_type IN ('STORY','EPIC')"
            " AND attributes IS NOT NULL"
        ).fetchall():
            if start and end and str(start) > str(end):
                problems.append(f"{oid}: target_start {start} is after target_end {end}")

    # prd/87: the ticket's current links (attributes) and its link history
    # (events) are two representations of one fact; they must agree.
    problems.extend(link_agreement_problems(con))

    # A pseudonym must not be a bot in one event and a human in another: the
    # actor dimension is a property of the account, not of the activity.
    kinds: dict[str, set[str]] = {}
    for actor, kind in con.execute(
        "SELECT actor, CAST(attributes->>'actor_kind' AS VARCHAR) FROM events"
        " WHERE attributes->>'actor_kind' IS NOT NULL"
    ).fetchall():
        kinds.setdefault(actor, set()).add(kind)
    for actor, seen in sorted(kinds.items()):
        if len(seen) > 1:
            problems.append(f"actor {actor!r} classified as both {sorted(seen)}")

    # ---- content class of every identifier-ish column --------------------
    shape_checks = [
        ("events", "event_key", "VARCHAR", "NOT regexp_matches(v, ?)", [EVENT_KEY_RE]),
        ("events", "actor", "VARCHAR", "NOT regexp_matches(v, ?)", [ACTOR_RE]),
        ("events", "content_hash", "VARCHAR", "NOT regexp_matches(v, ?)", [CONTENT_HASH_RE]),
        ("events", "repo", "VARCHAR", "NOT regexp_matches(v, ?)", [REPO_RE]),
        ("objects", "repo", "VARCHAR", "NOT regexp_matches(v, ?)", [REPO_RE]),
        ("objects", "actor", "VARCHAR", "v <> '' AND NOT regexp_matches(v, ?)", [ACTOR_RE]),
        ("objects", "head_commit", "VARCHAR", "v <> '' AND NOT regexp_matches(v, ?)", [HEAD_COMMIT_RE]),
        ("ingest_runs", "run_id", "VARCHAR", "NOT regexp_matches(v, ?)", [RUN_ID_RE]),
        (
            "ingest_runs", "source", "VARCHAR",
            f"v NOT IN ({','.join('?' * len(SOURCES))})", list(SOURCES),
        ),
    ]
    for table, column, dtype, predicate, params in shape_checks:
        bad = _scan(con, table, column, dtype, predicate, params)
        if bad:
            problems.append(f"{table}.{column}: {bad} value(s) outside the expected shape")

    versions = sorted(taxonomy.CLASSIFIER_VERSIONS)
    bad = _scan(
        con, "events", "classifier_version", "VARCHAR",
        f"v NOT IN ({','.join('?' * len(versions))})", versions,
    )
    if bad:
        problems.append(f"events.classifier_version: {bad} value(s) outside {versions}")

    message_classes = sorted(taxonomy.MESSAGE_CLASS)
    bad = _scan(
        con, "objects", "message_class", "VARCHAR",
        f"v NOT IN ({','.join('?' * len(message_classes))})", message_classes,
    )
    if bad:
        problems.append(f"objects.message_class: {bad} value(s) outside the closed set")

    # Ticket keys: shape **and** the configured scope (BUG-04's gate is
    # re-asserted here, so a loosened config cannot be blessed by --verify).
    # prd/18: an explicit key set replaces the prefix check.
    bad = _scan(con, "objects", "ticket_keys", "VARCHAR[]", "NOT regexp_matches(v, ?)", [key_shape])
    if bad:
        problems.append(f"objects.ticket_keys: {bad} value(s) do not match key_shape")
    if key_set:
        bad = _scan(
            con, "objects", "ticket_keys", "VARCHAR[]",
            f"upper(v) NOT IN ({','.join('?' * len(key_set))})", key_set,
        )
        if bad:
            problems.append(
                f"objects.ticket_keys: {bad} value(s) outside the configured"
                f" ticket keys {key_set}"
            )
    else:
        projects = sorted(str(p).upper() for p in ticket_projects)
        prefix_predicate = (
            f"split_part(v, '-', 1) NOT IN ({','.join('?' * len(projects))})" if projects else "TRUE"
        )
        bad = _scan(con, "objects", "ticket_keys", "VARCHAR[]", prefix_predicate, projects)
        if bad:
            problems.append(
                f"objects.ticket_keys: {bad} value(s) outside the configured projects {projects}"
            )
    bad = con.execute(
        "SELECT count(*) FROM objects WHERE object_type = 'PR'"
        " AND (ticket_keys IS NULL OR len(ticket_keys) = 0)"
    ).fetchone()[0]
    if bad and not repo_scoped_store(con):
        problems.append(f"objects: {bad} PR(s) without a matched ticket key")
    # A Jira Story/Epic *is* a ticket: its key must travel on the object, which
    # is what joins the ticket layer to the PR layer (prd/03, prd/04 dev-status).
    for otype in ("STORY", "EPIC"):
        bad = con.execute(
            "SELECT count(*) FROM objects WHERE object_type = ?"
            " AND (ticket_keys IS NULL OR len(ticket_keys) = 0)",
            [otype],
        ).fetchone()[0]
        if bad:
            problems.append(f"objects: {bad} {otype}(s) without their ticket key")

    # Object ids must carry their type and a well-formed suffix.
    for otype, oid, state in con.execute(
        "SELECT object_type, object_id, state FROM objects"
    ).fetchall():
        problems.extend(object_shape_problems(otype, oid, state, key_shape, key_set))

    # ---- referential integrity ------------------------------------------
    orphans = con.execute(
        "SELECT count(*) FROM event_objects eo"
        " LEFT JOIN events e ON eo.event_key = e.event_key WHERE e.event_key IS NULL"
    ).fetchone()[0]
    if orphans:
        problems.append(f"event_objects: {orphans} row(s) reference a missing event")
    dangling = con.execute(
        "SELECT count(*) FROM event_objects eo"
        " LEFT JOIN objects o ON eo.object_id = o.object_id AND eo.object_type = o.object_type"
        " WHERE o.object_id IS NULL"
    ).fetchone()[0]
    if dangling:
        problems.append(f"event_objects: {dangling} row(s) reference a missing object")
    lonely = con.execute(
        "SELECT count(*) FROM events e"
        " WHERE NOT EXISTS (SELECT 1 FROM event_objects eo WHERE eo.event_key = e.event_key)"
    ).fetchone()[0]
    if lonely:
        problems.append(f"events: {lonely} event(s) reference no object")
    unpaired = con.execute(
        "SELECT count(*) FROM events e WHERE e.repo IS NOT NULL AND e.pr_id IS NOT NULL"
        " AND NOT EXISTS ("
        " SELECT 1 FROM objects o WHERE o.object_type = 'PR'"
        " AND o.repo = e.repo AND o.pr_id = e.pr_id)"
    ).fetchone()[0]
    if unpaired:
        problems.append(f"events: {unpaired} event(s) have no matching PR object (repo/pr_id)")

    return {
        "ok": not problems,
        "problems": problems,
        "tables": {t: sorted(ALLOWED.get(t, set())) for t in sorted(tables)},
        # prd/18/prd/27: the explicit key set the check enforced (empty = the
        # project-prefix check), so a caller can report the scope it verified.
        "ticket_keys": key_set,
        "summary": summary(con),
    }
