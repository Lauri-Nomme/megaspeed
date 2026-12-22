"""Operator verb: hand the per-PR cursor to the new forge (prd/104 §4.2).

A GitHub run that starts from an empty cursor re-fetches a repo-sized history.
The per-PR cursor in ``prs.json`` already records, for every PR the old forge
was read to, whether it was settled (``done``) and the ``updated_date`` it was
last seen at -- exactly what the GitHub source needs to fetch only the PRs that
have moved since:

    python3 -m ingest cursor-adopt --from bitbucket-dc --to github \\
        --state-dir export/demo.state [--prs PATH] [--force]

The command copies the per-PR entries of ``sources[from]`` into ``sources[to]``
verbatim -- ``state``, ``updated_date``, ``done``, ``run_id``, ``ticket_keys``
and ``scraped_at`` all survive, because they are the cursor -- and leaves
``sources[from]`` untouched. A GitHub cursor that still says "done" for a merged
PR is worth a request budget; a rewritten source cursor is not.

The **watermark is not copied**, and the output says so: ``watermark.json``'s
per-source event cursor is a high-water mark over the *old* forge's activity
timestamps, and the GitHub source's cursor is not comparable to it. Copying it
would tell the reader "nothing before this instant exists" about a forge it has
never seen. The old entry is left in place for the old source (which is what a
re-run of it still needs).

The target namespace must be empty, otherwise the cursor it already holds (a
real GitHub run, say) is not this command's to overwrite: it refuses and names
the entries. ``--force`` merges instead -- an entry that arrives from the old
forge replaces the target's entry for the same PR (the adoption is the point),
target-only entries stay, and both counts are reported.

Pure JSON: read, modify, write through a temp file plus ``os.replace`` in the
same directory, so an interrupted or failing write leaves the previous
``prs.json`` exactly as it was -- the file is the state, and a half-written
cursor is worse than no cursor.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

#: The default filename the scrape side writes next to its watermark.
PR_STATE_FILE = "prs.json"
WATERMARK_FILE = "watermark.json"

_SOURCE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


class CursorError(RuntimeError):
    """The cursor cannot be adopted; ``prs.json`` was not written."""


def validate_source(value: str, what: str) -> str:
    text = str(value or "").strip()
    if not _SOURCE_RE.match(text):
        raise CursorError(f"{what} {value!r} is not a source name ([A-Za-z0-9_.-])")
    return text


def resolve_prs_path(*, state_dir: str | Path | None, prs: str | Path | None) -> Path:
    """``--prs`` wins; otherwise ``--state-dir/prs.json``."""
    if prs:
        return Path(prs).expanduser()
    if not state_dir:
        raise CursorError("give --state-dir DIR (or --prs PATH) so the cursor can be found")
    return Path(state_dir).expanduser() / PR_STATE_FILE


def load_prs(path: Path) -> dict:
    if not path.is_file():
        raise CursorError(f"no per-PR cursor at {path}")
    try:
        payload = json.loads(path.read_text())
    except (json.JSONDecodeError, OSError) as exc:
        raise CursorError(f"{path} is not readable JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise CursorError(f"{path} is not a JSON object")
    sources = payload.get("sources")
    if sources is None:
        sources = {}
    if not isinstance(sources, dict):
        raise CursorError(f"{path}: 'sources' is not an object")
    for name, entries in sources.items():
        if not isinstance(entries, dict):
            raise CursorError(f"{path}: sources[{name!r}] is not an object")
    payload["sources"] = {str(name): dict(entries) for name, entries in sources.items()}
    return payload


def _atomic_write(path: Path, payload: dict) -> None:
    """Temp file in the same directory, then ``os.replace``.

    The temp file is removed on any failure, so a crashed adopt leaves neither a
    half `prs.json` nor a stray sibling to confuse the next run.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}")
    try:
        tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _stamp_range(entries: dict) -> dict:
    """The ``updated_date`` range the adopted entries cover."""
    values = sorted(
        str(entry.get("updated_date") or entry.get("scraped_at") or "")
        for entry in entries.values()
    )
    values = [value for value in values if value]
    return {
        "min": values[0] if values else None,
        "max": values[-1] if values else None,
        "without_timestamp": sum(
            1 for entry in entries.values()
            if not (entry.get("updated_date") or entry.get("scraped_at"))
        ),
    }


def _watermark_note(prs_path: Path, source: str) -> str:
    """What was *not* adopted, and why (printed by every report)."""
    sibling = prs_path.with_name(WATERMARK_FILE)
    where = f" ({sibling} is left untouched)" if sibling.exists() else ""
    return (
        f"watermark not copied: {source}'s event watermark is a high-water mark"
        f" over the old forge's timestamps and is not comparable to the target's"
        f" cursor{where}"
    )


def adopt_cursor(
    *,
    source: str,
    target: str,
    prs_path: str | Path,
    force: bool = False,
    dry_run: bool = False,
) -> dict:
    """Copy the old forge's per-PR entries into the new source; return a report."""
    source = validate_source(source, "--from")
    target = validate_source(target, "--to")
    if source == target:
        raise CursorError(f"--from and --to are both {source!r}: nothing to adopt")
    path = Path(prs_path).expanduser()
    payload = load_prs(path)
    sources = payload["sources"]
    from_entries = sources.get(source) or {}
    to_entries = sources.get(target) or {}

    if not from_entries:
        raise CursorError(
            f"{path} holds no per-PR entries for {source!r}"
            " (nothing to adopt; check --from and the state dir)"
        )
    if to_entries and not force:
        shown = ", ".join(sorted(to_entries)[:5])
        more = f" … ({len(to_entries)} entries)" if len(to_entries) > 5 else ""
        raise CursorError(
            f"{path} already holds {len(to_entries)} per-PR entr(ies) for {target!r}"
            f" ({shown}{more}); pass --force to merge the old forge's entries over them"
        )

    # The entries are copied verbatim, but "verbatim" is not "unchecked": a
    # hand-edited file (or another tool's) can carry a string where the scrape
    # writes an object, and dict() then raises a bare ValueError from inside the
    # copy -- a traceback, not a refusal, and one that names no key. The readers
    # downstream assume the shape the scrape writes (the per-PR cursor is read
    # with .get() on every PR of every run), so refuse here, by name.
    moved: dict[str, dict] = {}
    for key, entry in from_entries.items():
        if not isinstance(entry, dict):
            raise CursorError(
                f"{path}: sources[{source!r}][{key!r}] is a {type(entry).__name__},"
                " not an object -- the per-PR cursor is {state, updated_date, done,"
                " ...}. Fix or drop that entry; nothing was written."
            )
        moved[key] = dict(entry)
    replaced = sorted(key for key in moved if key in to_entries)
    kept = len([key for key in to_entries if key not in moved])
    merged = dict(to_entries)
    merged.update(moved)

    report = {
        "mode": "cursor-adopt",
        "dry_run": bool(dry_run),
        "from": source,
        "to": target,
        "prs": str(path),
        "entries": len(moved),
        "replaced": len(replaced),
        "replaced_sample": replaced[:20],
        "kept_target_only": kept,
        "before": {name: len(entries) for name, entries in sorted(sources.items())},
        "range": _stamp_range(moved),
        "watermark": _watermark_note(path, source),
        "written": False,
        "refused": None,
    }
    if dry_run:
        return report

    payload["sources"] = dict(sources)
    payload["sources"][target] = merged
    _atomic_write(path, payload)
    report["written"] = True
    report["after"] = {name: len(entries) for name, entries in sorted(payload["sources"].items())}
    return report


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def build_parser(prog: str = "python3 -m ingest cursor-adopt") -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog=prog,
        description="Copy the per-PR cursor from one source into another so the first"
                    " run of the new forge only reads the PRs that moved.",
    )
    ap.add_argument("--from", dest="source", required=True, metavar="SOURCE",
                    help="the source the entries come from (e.g. bitbucket-dc)")
    ap.add_argument("--to", dest="target", required=True, metavar="SOURCE",
                    help="the source the entries are adopted by (e.g. github)")
    ap.add_argument("--state-dir", default=None, metavar="DIR",
                    help="scrape state directory; prs.json is read from here")
    ap.add_argument("--prs", default=None, metavar="PATH",
                    help="explicit prs.json (default: STATE_DIR/prs.json)")
    ap.add_argument("--force", action="store_true",
                    help="merge over a non-empty target namespace instead of refusing")
    ap.add_argument("--dry-run", action="store_true",
                    help="print the plan, write nothing")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    return ap


def _print_report(report: dict) -> None:
    head = "dry run" if report["dry_run"] else "adopted"
    print(f"cursor         {report['prs']}   ({head})")
    print(f"sources        {report['from']} → {report['to']}")
    print(
        f"entries        {report['entries']} copied"
        + (f", {report['replaced']} replaced" if report["replaced"] else "")
        + (f", {report['kept_target_only']} target-only kept"
           if report["kept_target_only"] else "")
    )
    ranges = report["range"]
    if ranges["min"]:
        print(f"updated        {ranges['min']} … {ranges['max']}")
    if ranges["without_timestamp"]:
        print(f"warning        {ranges['without_timestamp']} entry(ies) carry no timestamp")
    before = ", ".join(f"{name}={count}" for name, count in report["before"].items())
    print(f"before         {before}")
    if report.get("after"):
        after = ", ".join(f"{name}={count}" for name, count in report["after"].items())
        print(f"after          {after}")
    print(f"note           {report['watermark']}")
    if report["dry_run"]:
        print("plan           nothing written (dry run)")


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    args = build_parser().parse_args(argv)
    try:
        path = resolve_prs_path(state_dir=args.state_dir, prs=args.prs)
        report = adopt_cursor(
            source=args.source,
            target=args.target,
            prs_path=path,
            force=bool(args.force),
            dry_run=bool(args.dry_run),
        )
    except (CursorError, OSError) as exc:
        print(f"cursor-adopt refused: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, indent=2, default=str))
    else:
        _print_report(report)
    return 0


__all__ = [
    "PR_STATE_FILE",
    "CursorError",
    "WATERMARK_FILE",
    "adopt_cursor",
    "build_parser",
    "load_prs",
    "main",
    "resolve_prs_path",
    "validate_source",
]
