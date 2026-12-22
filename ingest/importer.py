"""Import side of the airgap: tgz -> DuckDB, via the existing store writer.

This is the half that runs on the **main** side (prd/11 §1). It has no source
credentials and never sees raw content: it reads a bundle
(:mod:`ingest.bundle`), checks it, and loads the rows with
:func:`ingest.store.write_events` -- idempotent by natural key, so re-importing
a bundle (or an overlapping incremental one) is safe.

Order of operations is the contract (prd/11 §6): checksum + schema + classifier
+ watermark monotonicity are checked *before* the store is opened for writing,
and a bundle that fails is rejected, not merged.

One shape is deliberately **not** an ingest: a sprint-only bundle
(``manifest.sprint_refresh``, prd/72) refreshes SPRINT metadata. It carries no
events and no cursor, so it upserts objects, runs the same ``verify`` and
commits -- but never writes an ``ingest_runs`` row and never moves the watermark.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import re
import sys
from pathlib import Path

from . import taxonomy
from .bundle import Bundle, BundleError, read_bundle
from .config import Config, load_config
from .pipeline import fill_derived, recompute_derived
from .store import (
    ACTOR_RE,
    CONTENT_HASH_RE,
    EVENT_KEY_RE,
    HEAD_COMMIT_RE,
    KEYED_OBJECT_TYPES,
    REPO_IN_ID,
    REPO_RE,
    REPO_SCOPED_SOURCES,
    RUN_ID_RE,
    SOURCES,
    connect,
    ensure_schema,
    imported_scope,
    object_shape_problems,
    rename_map,
    repo_scoped_store,
    resolve_label,
    summary,
    utcnow,
    verify,
    write_events,
    write_objects,
    write_run,
)

#: Sources this build knows how to name in ``ingest_runs`` (store.verify enforces
#: the same set, but the gate must reject before a single row is written).
ALLOWED_SOURCES = SOURCES


class ImportRejected(RuntimeError):
    """The bundle is structurally fine but may not be merged into this store."""


@dataclasses.dataclass(frozen=True)
class Scope:
    """What a validator actually covered (prd/101 §2).

    ``criterion`` is the rule the rows were checked against (``ticket_keys``,
    ``projects``, ``repo`` or ``sprint_refresh``); ``source`` says where that
    rule came from (the incoming bundle, the config, or the store's runs); ``n``
    is the number of rows examined. A scope with ``n == 0`` is a failure, not a
    pass: a check that looked at nothing proves nothing.
    """

    criterion: str
    source: str
    values: tuple[str, ...] = ()
    n: int = 0

    def as_report(self) -> dict:
        return {"criterion": self.criterion, "source": self.source, "n": int(self.n)}


def _keyed_object_rows(objects) -> int:
    """Objects whose ticket key(s) a key/prefix criterion examines."""
    count = 0
    for obj in objects:
        keys = [str(k).strip() for k in (obj.get("ticket_keys") or ()) if str(k).strip()]
        if keys or obj.get("object_type") in KEYED_OBJECT_TYPES:
            count += 1
    return count


def artifact_scope(
    bundle: Bundle,
    *,
    keys: tuple[str, ...],
    projects: tuple[str, ...],
    key_shape: str,
    sprint_refresh: bool,
    repo_scoped: bool,
) -> Scope:
    """The scope **the incoming artifact** declares (prd/101 §2).

    The pre-merge gate may only use this: it must never read a row the artifact
    does not carry, so a store that already holds a differently-scoped run
    cannot make its own rows part of the check. ``source`` is ``bundle`` when
    the bundle names its scope, ``config`` when it inherits the operator's.
    """
    if sprint_refresh:
        # A sprint-only tgz carries no keys; its rows are the SPRINT objects it
        # exists to refresh, so that is the scope it is checked against.
        return Scope("sprint_refresh", "bundle", ("sprint_refresh",), len(bundle.objects))
    declared = tuple(str(k).strip().upper() for k in bundle.ticket_keys or () if str(k).strip())
    source = "bundle" if declared else "config"
    if repo_scoped and not declared:
        # prd/31: a capture is its own scope; the rows it covers are its PRs.
        rows = sum(1 for obj in bundle.objects if obj.get("object_type") == "PR")
        return Scope("repo", "bundle", (str(bundle.source),), rows)
    if keys:
        return Scope("ticket_keys", source, tuple(keys), _keyed_object_rows(bundle.objects))
    if projects:
        return Scope(
            "projects", source, tuple(str(p).upper() for p in projects),
            _keyed_object_rows(bundle.objects),
        )
    return Scope("key_shape", source, (key_shape,), _keyed_object_rows(bundle.objects))


def effective_store_scope(con, cfg: Config, *, sprint_refresh: bool = False) -> Scope:
    """The criterion the store's runs agree on (prd/101 §2).

    Multi-run stores are the normal case, so this is a documented function
    rather than an inline ``or``:

    * every run named the **same** explicit key set -> that set (the
      intersection; identical sets intersect to themselves);
    * any run is prefix-scoped, or two runs named *different* sets -> the broad
      criterion, the configured project prefixes. There is no single key set
      the store agreed to, and enforcing one run's set store-wide is what
      rejected a legitimate differently-scoped run (v0.49.6's failure).
    * a store with no runs at all is checked against the configured prefixes.

    ``n`` is the number of object rows carrying a ticket key. A store whose
    only rows are a repo-scoped capture (keyless PRs) is checked by its PRs
    instead, because that is the criterion that actually applies to it.
    """
    if sprint_refresh:
        rows = int(con.execute(
            "SELECT count(*) FROM objects WHERE object_type = 'SPRINT'"
        ).fetchone()[0])
        return Scope("sprint_refresh", "store", ("sprint_refresh",), rows)
    try:
        runs = con.execute("SELECT ticket_keys FROM ingest_runs").fetchall()
    except Exception:  # a store from a build without the table/column
        runs = []
    per_run = [
        tuple(sorted({str(k).strip().upper() for k in (row[0] or ()) if str(k).strip()}))
        for row in runs
    ]
    key_rows = int(con.execute(
        "SELECT count(*) FROM objects"
        " WHERE ticket_keys IS NOT NULL AND len(ticket_keys) > 0"
    ).fetchone()[0])
    explicit = [keys for keys in per_run if keys]
    agreed = bool(per_run) and len(explicit) == len(per_run) and len(set(per_run)) == 1
    if agreed and key_rows:
        return Scope("ticket_keys", "store-runs", tuple(per_run[0]), key_rows)
    if key_rows:
        return Scope(
            "projects",
            "store-runs" if per_run else "config",
            tuple(str(p).upper() for p in cfg.ticket_projects),
            key_rows,
        )
    if repo_scoped_store(con):
        rows = int(con.execute(
            "SELECT count(*) FROM objects WHERE object_type = 'PR'"
        ).fetchone()[0])
        if rows:
            sources = tuple(sorted({
                str(row[0]) for row in con.execute(
                    "SELECT DISTINCT source FROM ingest_runs"
                ).fetchall()
            }))
            return Scope("repo", "store-runs", sources, rows)
    return Scope(
        "projects",
        "store-runs" if per_run else "config",
        tuple(str(p).upper() for p in cfg.ticket_projects),
        0,
    )


def _matches(pattern: str, value) -> bool:
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def validate_bundle(
    bundle: Bundle,
    *,
    key_shape: str,
    ticket_projects: tuple[str, ...],
    ticket_keys: tuple[str, ...],
) -> Scope:
    """The pre-write half of the pseudonymisation gate (SEC-1).

    ``read_bundle`` checks the container (checksums, schema, closed
    vocabularies); this checks the **content class** of every row the scraper
    sent: actors must be pseudonyms, hashes must be hashes, event keys / run ids
    / object ids must be identifiers, ticket keys must match the configured
    scope, and attribute bags must be closed. A violation raises
    :class:`ImportRejected` *before* the store is opened for writing, so a
    tampered tgz cannot leave even one row behind.

    The check is scoped to the **artifact**: only the rows this bundle carries
    are validated, against the scope the bundle itself declares (falling back to
    the configured scope for a bundle that names none). The store's existing
    runs are deliberately not read here -- that is the post-merge audit's job
    (:func:`effective_store_scope`), and mixing the two is what rejected a
    legitimate differently-scoped run (prd/101 §2).

    It deliberately re-implements nothing from ``verify`` that can be shared:
    object-id/state shapes come from :func:`store.object_shape_problems`, so the
    gate and the audit agree by construction.
    """
    problems: list[str] = []
    key_set = tuple(sorted({str(k).strip().upper() for k in ticket_keys or () if str(k).strip()}))
    projects = tuple(str(p).upper() for p in ticket_projects or ())
    # prd/72: a sprint-only bundle is a metadata refresh, not an ingest. It may
    # carry nothing but SPRINT objects and no events at all -- assert that here,
    # so a bundle that claims the flag and then tries to smuggle rows through is
    # rejected before the store opens.
    sprint_refresh = bool(bundle.manifest.get("sprint_refresh"))
    # prd/31: a repo-scoped capture (a hans scrape) imports PRs that reference no
    # ticket key -- the capture is the scope. Every other source keeps the guard.
    repo_scoped = bundle.source in REPO_SCOPED_SOURCES
    scope = artifact_scope(
        bundle,
        keys=key_set,
        projects=projects,
        key_shape=key_shape,
        sprint_refresh=sprint_refresh,
        repo_scoped=repo_scoped,
    )

    def key_ok(value) -> bool:
        key = str(value)
        if not re.fullmatch(key_shape, key):
            return False
        if key_set:
            return key.upper() in key_set
        return key.partition("-")[0] in projects

    if bundle.source not in ALLOWED_SOURCES:
        problems.append(f"source {bundle.source!r} is not one of {ALLOWED_SOURCES}")
    if sprint_refresh:
        if bundle.events:
            problems.append(
                f"sprint_refresh bundle carries {len(bundle.events)} event(s);"
                " a metadata refresh must carry none"
            )
        for obj in bundle.objects:
            if obj["object_type"] != "SPRINT":
                problems.append(
                    f"sprint_refresh bundle carries a {obj['object_type']} object"
                    f" ({obj['object_id']}); only SPRINT objects belong in one"
                )
    run_info = bundle.manifest.get("run") or {}
    run_id = run_info.get("run_id")
    if run_id is not None and not _matches(RUN_ID_RE, str(run_id)):
        problems.append(f"run_id {run_id!r} is not an identifier")

    object_ids: set[tuple[str, str]] = set()
    for obj in bundle.objects:
        otype = obj["object_type"]
        oid = obj["object_id"]
        object_ids.add((otype, oid))
        problems.extend(object_shape_problems(otype, oid, obj.get("state"), key_shape, key_set))
        actor = obj.get("actor")
        if actor not in (None, "") and not _matches(ACTOR_RE, str(actor)):
            problems.append(f"objects.actor {actor!r} is not a pseudonym shape ({oid})")
        head = obj.get("head_commit")
        if head not in (None, "") and not _matches(HEAD_COMMIT_RE, str(head)):
            problems.append(f"objects.head_commit {head!r} is not a commit hash ({oid})")
        repo = obj.get("repo")
        if repo not in (None, "") and not _matches(REPO_RE, str(repo)):
            problems.append(f"objects.repo {repo!r} is not a repo slug ({oid})")
        message_class = obj.get("message_class")
        if message_class not in (None, "") and message_class not in taxonomy.MESSAGE_CLASS:
            problems.append(f"objects.message_class {message_class!r} is outside the vocabulary ({oid})")
        for key in obj.get("ticket_keys") or []:
            if not key_ok(key):
                problems.append(f"objects.ticket_keys {key!r} is outside the configured scope ({oid})")
        if otype == "PR" and not obj.get("ticket_keys") and not repo_scoped:
            problems.append(f"PR object {oid} carries no matched ticket key")
        if otype in ("STORY", "EPIC") and not obj.get("ticket_keys"):
            problems.append(f"{otype} object {oid} carries no ticket key")
        try:
            taxonomy.check_object_attributes(obj.get("attributes") or {})
        except taxonomy.TaxonomyError as exc:
            problems.append(f"objects.attributes for {oid}: {exc}")

    for event in bundle.events:
        key = event["event_key"]
        if not _matches(EVENT_KEY_RE, key):
            problems.append(f"events.event_key {key!r} is not an identifier")
        if not _matches(ACTOR_RE, str(event["actor"])):
            problems.append(f"events.actor {event['actor']!r} is not a pseudonym shape ({key})")
        content_hash = event.get("content_hash")
        if content_hash not in (None, "") and not _matches(CONTENT_HASH_RE, str(content_hash)):
            problems.append(f"events.content_hash {content_hash!r} is not a digest ({key})")
        repo = event.get("repo")
        if repo not in (None, "") and not _matches(REPO_RE, str(repo)):
            problems.append(f"events.repo {repo!r} is not a repo slug ({key})")
        if event.get("classifier_version") not in taxonomy.CLASSIFIER_VERSIONS:
            problems.append(
                f"events.classifier_version {event.get('classifier_version')!r}"
                f" is not known ({key})"
            )
        try:
            taxonomy.check_attributes(event.get("attributes") or {})
        except taxonomy.TaxonomyError as exc:
            problems.append(f"events.attributes for {key}: {exc}")
        for object_id in event.get("objects") or []:
            otype = str(object_id).partition(":")[0]
            if (otype, object_id) not in object_ids:
                problems.append(f"event {key} references an object not in the bundle: {object_id}")

    if scope.n == 0 and (bundle.events or bundle.objects):
        # prd/101 §2: a check that examined zero rows is a failure, not a pass.
        # An artifact that carries no rows at all is not a failed check -- there
        # is nothing to gate, and the post-merge audit is reported as skipped
        # below rather than blessed.
        problems.append(
            f"the incoming artifact's {scope.criterion} scope ({scope.source})"
            " covers 0 row(s); a gate that examined nothing is not a pass"
        )
    if problems:
        shown = "\n  - ".join(problems[:50])
        more = f"\n  … and {len(problems) - 50} more" if len(problems) > 50 else ""
        raise ImportRejected(
            f"bundle {bundle.path} violates the pseudonymisation contract;"
            f" nothing was written:\n  - {shown}{more}"
        )
    return scope


def _previous_watermark(con, source: str):
    row = con.execute(
        "SELECT max(source_watermark) FROM ingest_runs WHERE source = ?", [source]
    ).fetchone()
    return row[0] if row else None


def check_watermark(con, bundle: Bundle) -> None:
    """New watermark must not go backwards for a source (prd/11 §6)."""
    previous = _previous_watermark(con, bundle.source)
    incoming = bundle.watermark
    if previous is not None and incoming is not None and incoming < previous:
        raise ImportRejected(
            f"watermark goes backwards for {bundle.source}:"
            f" bundle {incoming} < store {previous}"
        )


def rewrite_renamed_labels(bundle: Bundle, mapping: dict[str, str]) -> dict:
    """Point a bundle's rows at the label the store uses *now* (prd/104 §8.7).

    A ``rename-repo`` rewrites every stored row, but a bundle scraped before the
    rename still carries the old label. Importing it verbatim would add a second
    copy of the same repo -- the one outcome the rename exists to prevent -- so
    the incoming rows are mapped through the recorded renames first:

    * ``events.repo`` and the ``<label>#`` prefix of ``events.event_key``;
    * ``objects.repo`` and the label inside a ``PR:``/``THREAD:``/``PRREV:`` id
      (a ``COMMIT:`` id is a hash and carries no label, exactly as the rename
      itself treats it);
    * the ``event_objects`` link's key and object id, so no link dangles.

    The PR number is never retyped: a rename keeps every number, so the mapped
    key is the key the store already holds and the merge dedupes it instead of
    writing a second history. Rows the mapping does not name -- and rows already
    under the target label -- are left byte for byte. Returns a per-label count
    for the run report, ``{}`` when nothing was remapped.
    """
    if not mapping:
        return {}
    prefix = {object_type: pre for object_type, pre in REPO_IN_ID}
    counts: dict[str, dict] = {}

    def note(label: str, rows: str) -> None:
        entry = counts.setdefault(
            label,
            {"to": resolve_label(mapping, label), "events": 0, "objects": 0, "links": 0},
        )
        entry[rows] += 1

    def label_of(event_key: str) -> str:
        return str(event_key).partition("#")[0]

    def mapped_object_id(object_type: str, object_id: str) -> tuple[str, str | None]:
        """``(id, old label inside it)`` when a repo-embedding id was mapped."""
        pre = prefix.get(str(object_type or ""))
        if not pre or not object_id.startswith(pre):
            return object_id, None
        inner, sep, tail = object_id[len(pre):].partition("#")
        if not sep or not inner:
            return object_id, None
        target = resolve_label(mapping, inner)
        if target == inner:
            return object_id, None
        return f"{pre}{target}#{tail}", inner

    events: dict[str, dict] = {}
    for event in bundle.events:
        label = str(event.get("repo") or label_of(event["event_key"]))
        target = resolve_label(mapping, label)
        if target != label:
            if not str(event["event_key"]).startswith(label + "#"):
                # The shape the rename promises is absent: refuse rather than
                # write a half-mapped row (the gate has already checked the
                # general shape).
                raise ImportRejected(
                    f"cannot map {event['event_key']!r}: it does not start with"
                    f" its own label {label!r}"
                )
            event = dict(event)
            event["event_key"] = target + str(event["event_key"])[len(label):]
            if event.get("repo") == label:
                event["repo"] = target
            note(label, "events")
        # A bundle that named the same row twice (an old and a new label) maps
        # onto one key; the second copy is the same row, not a second event.
        events.setdefault(str(event["event_key"]), event)
    bundle.events = list(events.values())

    objects: dict[tuple, dict] = {}
    for obj in bundle.objects:
        row = dict(obj)
        old = None
        label = str(row.get("repo") or "")
        target = resolve_label(mapping, label) if label else ""
        if target and target != label:
            row["repo"] = target
            old = label
        object_id, inner = mapped_object_id(
            row.get("object_type"), str(row.get("object_id") or "")
        )
        if inner is not None:
            row["object_id"] = object_id
            if not row.get("repo"):
                row["repo"] = resolve_label(mapping, inner)
            old = old or inner
        if old:
            note(old, "objects")
        objects.setdefault((str(row["object_type"]), str(row["object_id"])), row)
    bundle.objects = list(objects.values())

    links: dict[tuple, tuple] = {}
    for key, object_type, object_id in bundle.relations:
        label = label_of(key)
        target = resolve_label(mapping, label)
        new_key = key
        if target != label and key.startswith(label + "#"):
            new_key = target + key[len(label):]
        new_id, inner = mapped_object_id(object_type, object_id)
        changed = new_key != key or new_id != object_id
        if changed:
            note(label if target != label else (inner or label), "links")
        links.setdefault((new_key, object_type, new_id), (new_key, object_type, new_id))
    bundle.relations = list(links.values())
    return counts


def _scope_disagreement(bundle: Bundle, cfg) -> str:
    '''Say it when the artifact's declared scope and this import's config differ.

    The pre-write gate judges the bundle against **its own** declared scope
    (prd/101 §2), so a bundle that lists another project passes that gate. The
    post-merge audit judges the **store** against the configured scope, so the
    same bundle is then rejected -- correctly (its rows are outside this store
    project set), but the audit's own words are ``objects.ticket_keys: N value(s)
    outside the configured projects ['OTHER']``, which reads as if the rows were
    malformed. They are not: the two scopes name different projects, and that is
    what an operator needs to see.
    '''
    declared = tuple(sorted({str(p).upper() for p in bundle.ticket_projects or () if p}))
    configured = tuple(sorted({str(p).upper() for p in cfg.ticket_projects or () if p}))
    if not declared or not configured or set(declared) == set(configured):
        return ""
    return (
        f"\nthe bundle declares ticket_projects {list(declared)}; this import is"
        f" configured for {list(configured)}: the artifact's own rows passed the"
        " gate above, so the disagreement is in the configuration, not in the"
        " artifact. Import it into the store (and config) that owns"
        f" {list(declared)}, or re-scrape with --project."
    )


def import_bundle(cfg: Config, path: str | Path, *, verify_contract: bool = True) -> dict:
    """Validate ``path`` and load it into ``cfg.db_path``.

    The order is the gate (SEC-1, prd/11 §6): the full bundle is shape-checked
    **before** the store is opened, then the merge runs in one transaction and
    ``verify`` is the final check before ``COMMIT``. A bundle that fails either
    check leaves the store exactly as it was.
    """
    bundle = read_bundle(path)
    imported_at = utcnow()
    run_info = dict(bundle.manifest.get("run") or {})
    source = bundle.source
    # prd/72: a sprint-only tgz refreshes SPRINT metadata. It is not an ingest
    # run: no `write_run`, no watermark move, no events.
    sprint_refresh = bool(bundle.manifest.get("sprint_refresh"))
    run_id = str(run_info.get("run_id") or f"import-{imported_at.strftime('%Y%m%dT%H%M%S')}")
    as_of = run_info.get("as_of") or bundle.manifest.get("created_at") or imported_at
    projects = bundle.ticket_projects or cfg.ticket_projects
    keys = bundle.ticket_keys or cfg.ticket_keys

    # SEC-1: nothing below this line may write a row unless every actor, hash,
    # key and identifier in the bundle is of the expected shape. The gate reads
    # only the artifact's own rows, against the scope the artifact declares.
    gate_scope = validate_bundle(
        bundle, key_shape=cfg.key_shape, ticket_projects=projects, ticket_keys=keys
    )

    cfg.db_path.parent.mkdir(parents=True, exist_ok=True)
    con = connect(cfg.db_path)
    try:
        ensure_schema(con)
        # prd/104 §8.7: a bundle produced *before* a ``rename-repo`` still calls
        # the repo by its old label. Map those rows onto the canonical one here,
        # inside the transaction and before anything is derived or written, so
        # the merge dedupes them against the rows the rename already moved
        # instead of adding a second copy of the same repo.
        remapped = rewrite_renamed_labels(bundle, rename_map(con))
        if not sprint_refresh:
            check_watermark(con, bundle)
        # The **post-merge audit** checks the whole store against the criterion
        # its runs agreed on (prd/101 §2): an explicit key set only when every
        # run named the same one, the broad project prefixes otherwise. A store
        # that also holds a prefix-scoped run -- a hans capture, a live Bitbucket
        # scrape -- legitimately carries keys outside a Jira bundle's team scope;
        # one run's set must never be enforced store-wide. The bundle's own rows
        # were already checked above, so nothing narrower slips in.
        #
        # The pre-merge scope is kept because ``ingest_runs.run_id`` is the
        # primary key: a re-import of the same run overwrites its row, and the
        # post-merge store would then look as if the earlier, differently-scoped
        # run never existed. If what the store held before and after disagree,
        # there is no set the store agreed on and the broad criterion applies.
        runs_before = int(con.execute("SELECT count(*) FROM ingest_runs").fetchone()[0])
        pre_scope = effective_store_scope(con, cfg)
        before = con.execute("SELECT count(*) FROM events").fetchone()[0]
        objects_before = con.execute("SELECT count(*) FROM objects").fetchone()[0]
        report = None
        con.execute("BEGIN")
        try:
            # Derived attributes are a function of the *whole* stored log, so
            # union the bundle with what the store already knows before writing.
            fill_derived(con, bundle.events)
            written, rewritten = write_events(con, bundle.events, bundle.relations)
            write_objects(con, bundle.objects)
            derived = recompute_derived(
                con, {(e["repo"], e["pr_id"]) for e in bundle.events if e.get("repo")}
            )
            if not sprint_refresh:
                write_run(
                    con,
                    {
                        "run_id": run_id,
                        "source": source,
                        "as_of": as_of,
                        "source_watermark": bundle.watermark,
                        "classifier_version": bundle.classifier_version,
                        # prd/27: the resolved scope the bundle was scraped with, so
                        # ``--verify`` can enforce the same set on the store.
                        "ticket_keys": list(keys),
                        "prs_seen": int(run_info.get("prs_seen") or 0),
                        "prs_kept": int(run_info.get("prs_kept") or 0),
                        "prs_dropped": int(run_info.get("prs_dropped") or 0),
                        # prd/104 §8.9: absent in a pre-phase-2 bundle is
                        # ``None`` (not measured), never zero.
                        "pushes_without_dismissal": run_info.get(
                            "pushes_without_dismissal"
                        ),
                        "dismissal_setting_unknown": run_info.get(
                            "dismissal_setting_unknown"
                        ),
                        "issues_seen": int(run_info.get("issues_seen") or 0),
                        "issues_kept": int(run_info.get("issues_kept") or 0),
                        "issues_skipped": int(run_info.get("issues_skipped") or 0),
                        "events_written": written,
                        "events_skipped": len(bundle.events) - written,
                    },
                )
            # Scope resolution runs *after* the merge so the audit describes the
            # store this import produced, not the one it found.
            audit_scope = effective_store_scope(con, cfg, sprint_refresh=sprint_refresh)
            if sprint_refresh:
                ticket_scope = effective_store_scope(con, cfg)
            else:
                if runs_before and (
                    (pre_scope.criterion, pre_scope.values)
                    != (audit_scope.criterion, audit_scope.values)
                ):
                    audit_scope = Scope(
                        "projects", "store-runs",
                        tuple(str(p).upper() for p in cfg.ticket_projects),
                        audit_scope.n,
                    )
                ticket_scope = audit_scope
            verify_keys = (
                ticket_scope.values if ticket_scope.criterion == "ticket_keys" else ()
            )
            report = verify(con, cfg.key_shape, cfg.ticket_projects, verify_keys) \
                if verify_contract and (
                    bundle.events or bundle.objects or before or objects_before
                ) else None
            if report is not None:
                report["scope"] = audit_scope.as_report()
                if audit_scope.n == 0:
                    report["ok"] = False
                    report["problems"].append(
                        f"scope {audit_scope.criterion} ({audit_scope.source})"
                        " examined 0 row(s); a check that covers nothing is not a pass"
                    )
            if report is not None and not report["ok"]:
                raise ImportRejected(
                    "bundle merged but the store failed the pseudonymisation"
                    " contract; rolled back:\n  - "
                    + "\n  - ".join(report["problems"])
                    + _scope_disagreement(bundle, cfg)
                )
            con.execute("COMMIT")
        except Exception:
            try:
                con.execute("ROLLBACK")
            except Exception:
                pass
            raise
        after = con.execute("SELECT count(*) FROM events").fetchone()[0]
        totals = summary(con)
    finally:
        con.close()

    return {
        "mode": "sprint-refresh" if sprint_refresh else "import",
        "bundle": str(bundle.path),
        "bundle_sha256": bundle.sha256,
        "source": source,
        "run_id": None if sprint_refresh else run_id,
        "run_recorded": not sprint_refresh,
        "as_of": as_of,
        "db": str(cfg.db_path),
        "classifier_version": bundle.classifier_version,
        "schema_version": bundle.manifest.get("schema_version"),
        "ticket_projects": list(projects),
        "ticket_keys": list(keys),
        "watermark": bundle.manifest.get("watermark_ts"),
        "events_loaded": len(bundle.events),
        "events_new": int(after - before),
        "events_rewritten": rewritten,
        "events_derived": derived,
        # prd/104 §8.7: rows an incoming pre-rename bundle carried under a label
        # this store has since renamed. They were written under the current
        # label; a zero total means the bundle was already canonical.
        "remapped": remapped,
        "remapped_rows": sum(
            int(entry["events"]) + int(entry["objects"]) + int(entry["links"])
            for entry in remapped.values()
        ),
        "objects": len(bundle.objects),
        "verified": bool(report["ok"]) if report else None,
        "problems": list(report["problems"]) if report else [],
        # prd/101 §2: the gate's scope (incoming artifact only) and the audit's
        # (the whole store, against the criterion its runs agreed on).
        "artifact_scope": gate_scope.as_report(),
        "scope": (
            report["scope"] if report is not None else audit_scope.as_report()
        ),
        "summary": totals,
    }


def import_label_patch(cfg: Config, path: str | Path, *, verify_contract: bool = True) -> dict:
    """Apply a labels-only tgz (:mod:`ingest.labelpatch`) to ``cfg.db_path``.

    Label-only by construction: the patch is checked (checksums, closed
    vocabularies, identifier shapes) before the store opens, the updates run in
    one transaction, and ``verify`` is the final gate before ``COMMIT``. No
    event, object or relation is created or removed; a bundle built against a
    different store simply reports the rows it could not find.
    """
    from . import labelpatch

    patch = labelpatch.read_patch(path)
    cfg.db_path.parent.mkdir(parents=True, exist_ok=True)
    con = connect(cfg.db_path)
    try:
        ensure_schema(con)
        before = con.execute("SELECT count(*) FROM events").fetchone()[0]
        before_objects = con.execute("SELECT count(*) FROM objects").fetchone()[0]
        con.execute("BEGIN")
        try:
            applied = labelpatch.apply_patch(con, patch)
            report = verify(
                con, cfg.key_shape, cfg.ticket_projects,
                cfg.ticket_keys or imported_scope(con),
            ) if verify_contract else None
            if report is not None and not report["ok"]:
                raise ImportRejected(
                    "label patch applied but the store failed the pseudonymisation"
                    " contract; rolled back:\n  - " + "\n  - ".join(report["problems"])
                )
            con.execute("COMMIT")
        except Exception:
            try:
                con.execute("ROLLBACK")
            except Exception:
                pass
            raise
        after = con.execute("SELECT count(*) FROM events").fetchone()[0]
        after_objects = con.execute("SELECT count(*) FROM objects").fetchone()[0]
        totals = summary(con)
    finally:
        con.close()

    return {
        "mode": "label-patch",
        "bundle": str(patch.path),
        "bundle_sha256": patch.sha256,
        "source": patch.source,
        "as_of": patch.manifest.get("created_at"),
        "db": str(cfg.db_path),
        "classifier_version": taxonomy.CLASSIFIER_VERSION,
        "schema_version": patch.manifest.get("schema_version"),
        "applies_to": patch.manifest.get("applies_to") or {},
        "text_classifier": patch.manifest.get("text_classifier") or {},
        "rows": len(patch.rows),
        "applied": applied,
        "events_loaded": 0,
        "events_new": int(after - before),
        "events_rewritten": 0,
        "events_derived": 0,
        "objects": int(after_objects - before_objects),
        "verified": bool(report["ok"]) if report else None,
        "problems": list(report["problems"]) if report else [],
        "summary": totals,
    }


def import_path(cfg: Config, path: str | Path, *, verify_contract: bool = True) -> dict:
    """Import a bundle -- or apply a label patch when the tgz says it is one."""
    from . import labelpatch

    if labelpatch.is_label_patch(path):
        return import_label_patch(cfg, path, verify_contract=verify_contract)
    return import_bundle(cfg, path, verify_contract=verify_contract)


def _print_label_patch(r: dict) -> None:
    applied = r["applied"]
    print(f"label patch    {r['bundle']}  sha256 {r['bundle_sha256'][:16]}…")
    print(f"source         {r['source']} · applied to {r['db']}")
    applies = r.get("applies_to") or {}
    if applies.get("bundle"):
        print(
            f"applies to     {applies['bundle']}"
            f" ({str(applies.get('bundle_sha256') or '')[:16]}…)"
        )
    classifier = r.get("text_classifier") or {}
    print(
        f"classifier     {classifier.get('backend', '?')}:"
        f"{classifier.get('model') or classifier.get('version', '?')}"
        f" · {classifier.get('calls', 0)} call(s),"
        f" {classifier.get('fallbacks', 0)} fallback(s)"
    )
    print(
        f"labels         {r['rows']} row(s) · {applied['threads']} thread(s) updated,"
        f" {applied['threads_unchanged']} unchanged, {applied['threads_missing']} missing"
        f" · {applied['questions']} phase update(s)"
    )
    if applied.get("blocker_overrides"):
        print(
            f"blockers       {applied['blocker_overrides']} DC BLOCKER thread(s) kept"
            " blocker by severity (the model cannot downgrade them)"
        )
    if applied.get("questions_added") or applied.get("questions_removed"):
        print(
            f"question flips {applied['questions_added']} derived event(s) added,"
            f" {applied['questions_removed']} removed,"
            f" {applied['questions_unchanged']} already in place"
        )
    if applied["questions_missing"]:
        print(
            f"not found      {applied['questions_missing']} question row(s): no"
            " question_raised event is linked to that object (the patch cannot add one)"
        )
    print(
        "store now      "
        f"{r['summary']['events']} events, {r['summary']['prs']} PRs,"
        f" as_of {r['summary']['as_of']}"
    )
    print(f"contract       {'OK — no free text, no canaries' if r['verified'] else 'VIOLATED'}")


def _print_import(r: dict) -> None:
    if r.get("mode") == "sprint-refresh":
        # prd/72: the legacy ``python -m ingest --import`` shortcut prints through
        # this function too; a metadata refresh has no run/watermark to show.
        _print_sprint_refresh(r)
        return
    print(f"bundle         {r['bundle']}  sha256 {r['bundle_sha256'][:16]}…")
    print(f"source         {r['source']} (run {r['run_id']})")
    print(f"schema         v{r['schema_version']} · classifier {r['classifier_version']}"
          f" · watermark {r['watermark']}")
    print(f"store          {r['db']}")
    print(
        f"events         {r['events_loaded']} loaded, {r['events_new']} new, "
        f"{r['events_rewritten']} rewritten, {r['events_derived']} re-derived"
    )
    print(f"objects        {r['objects']}")
    if r.get("remapped_rows"):
        # prd/104 §8.7: the bundle predates a rename; say which label it used and
        # that the rows landed under the current one, so the operator is not
        # surprised that the bundle named a repo the store no longer has.
        for old, entry in sorted((r.get("remapped") or {}).items()):
            print(
                f"remapped       {old} → {entry['to']}"
                f" · {entry['events']} event(s), {entry['objects']} object(s),"
                f" {entry['links']} link(s) (the store renamed this repo)"
            )
    gate = r.get("artifact_scope") or {}
    if gate:
        print(
            f"gate scope     {gate['criterion']} ({gate['source']})"
            f" · {gate['n']} row(s) of the incoming artifact"
        )
    scope = r.get("scope") or {}
    if scope:
        print(
            f"scope          {scope['criterion']} ({scope['source']})"
            f" · {scope['n']} row(s) checked in the store"
        )
    if r.get("ticket_keys"):
        # prd/27: the scope the bundle was scraped with (an epic set resolved to
        # epics + children looks exactly like an explicit key set here).
        print(f"ticket keys    {len(r['ticket_keys'])} explicit ticket key(s)")
    s = r["summary"]
    print(f"store now      {s['events']} events, {s['prs']} PRs, {s['commits']} commits, as_of {s['as_of']}")
    if s.get("stories") or s.get("epics"):
        print(
            f"ticket layer   {s.get('epics', 0)} epics, {s.get('stories', 0)} stories,"
            f" {s.get('sprints', 0)} sprints"
        )
    if r["verified"] is None:
        if not r.get("events_loaded") and not r.get("objects"):
            print(
                "contract       skipped — the artifact carries no rows, so nothing"
                " was audited (this is not a pass)"
            )
        else:
            print("contract       skipped (--no-verify)")
    else:
        print(f"contract       {'OK — no free text, no canaries' if r['verified'] else 'VIOLATED'}")


def _print_sprint_refresh(r: dict) -> None:
    """Report for a sprint-only tgz (prd/72): objects updated, no ingest run."""
    print(f"sprint refresh {r['bundle']}  sha256 {r['bundle_sha256'][:16]}…")
    print(f"source         {r['source']} · {r['db']}")
    print(f"objects        {r['objects']} SPRINT row(s) upserted")
    print(
        "ingest run     none — a metadata refresh leaves ingest_runs and the"
        " source watermark untouched"
    )
    s = r["summary"]
    print(
        f"store now      {s['events']} events, {s['prs']} PRs,"
        f" {s.get('sprints', 0)} sprints, as_of {s['as_of']}"
    )
    if r["verified"] is None:
        if not r.get("events_loaded") and not r.get("objects"):
            print(
                "contract       skipped — the artifact carries no rows, so nothing"
                " was audited (this is not a pass)"
            )
        else:
            print("contract       skipped (--no-verify)")
    else:
        print(f"contract       {'OK — no free text, no canaries' if r['verified'] else 'VIOLATED'}")


def build_parser(prog: str = "python3 -m ingest import") -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog=prog,
        description="Import a scrape bundle (.tgz) into the pseudonymised DuckDB store.",
    )
    ap.add_argument("bundle", help="path to the .tgz written by the scrape side")
    ap.add_argument("--db", default=None, help="override store path (or MEGASPEED_DB)")
    ap.add_argument("--config", default=None)
    ap.add_argument("--no-verify", action="store_true",
                    help="skip the pseudonymisation contract check (debug only)")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    return ap


def cli_meta(cfg: Config, *, config_arg=None, configured_db=None, db_flag: bool = False) -> dict:
    """Provenance for the import side (prd/101 §4).

    Defined here so the main side can name the target without importing the
    scrape CLI's source machinery; the implementation is shared with
    ``megaspeed-scrape`` so both sides print the same shape.
    """
    from .scrape_cli import cli_provenance

    return cli_provenance(
        cfg, config_arg=config_arg, configured_db=configured_db, db_flag=db_flag
    )


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    cfg = load_config(args.config)
    configured_db = cfg.db_path
    if args.db:
        cfg.db_path = Path(args.db).expanduser().resolve()

    # prd/101 §4: print (or embed) the resolved target before the import, and
    # refuse a database that is not the tenant's.
    from .scrape_cli import print_provenance, provenance_problem

    prov = cli_meta(
        cfg, config_arg=args.config, configured_db=configured_db, db_flag=bool(args.db)
    )
    problem = provenance_problem(prov)
    if problem:
        print(problem, file=sys.stderr)
        return 2
    if not args.json:
        print_provenance(prov)
        print()

    try:
        report = import_path(cfg, args.bundle, verify_contract=not args.no_verify)
    except BundleError as exc:
        print(f"bundle rejected: {exc}", file=sys.stderr)
        return 2
    except ImportRejected as exc:
        print(f"import rejected: {exc}", file=sys.stderr)
        return 2

    report["meta"] = prov
    if args.json:
        print(json.dumps(report, indent=2, default=str))
    elif report.get("mode") == "label-patch":
        _print_label_patch(report)
    elif report.get("mode") == "sprint-refresh":
        _print_sprint_refresh(report)
    else:
        _print_import(report)
    if report["verified"] is False:
        print("\nPSEUDONYMISATION CONTRACT VIOLATED:", file=sys.stderr)
        for problem in report["problems"]:
            print(f"  - {problem}", file=sys.stderr)
        return 1
    return 0


__all__ = [
    "BundleError",
    "ImportRejected",
    "Scope",
    "artifact_scope",
    "bundles_supported",
    "cli_meta",
    "effective_store_scope",
    "import_bundle",
    "import_label_patch",
    "import_path",
    "main",
]


def bundles_supported() -> tuple[int, ...]:
    """Schema versions this build can import (for the CLI/README)."""
    from .bundle import SUPPORTED_SCHEMA_VERSIONS

    return tuple(sorted(SUPPORTED_SCHEMA_VERSIONS))
