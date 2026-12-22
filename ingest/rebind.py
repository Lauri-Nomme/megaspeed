"""Operator verb: one human, one pseudonym, across the forge change (prd/104 §5).

A person who reviewed on both forges must resolve to **one** pseudonym end to
end: ticket -> PR -> review -> person digest. The GitHub side keys a human by
``gh:{user.id}`` (numeric, immutable), so before the first GitHub import the
identity map needs one entry per GitHub user, pointing at the pseudonym the map
already knows:

    python3 -m ingest pseudonym-rebind --identity export/demo.state/identity.json \\
        --users github-users.json [--apply] [--report rebind.md]

``--users`` is a JSON list gathered by the operator (no network here):

    [{"id": 4711, "login": "octocat", "name": "Octo Cat",
      "emails": ["octo.cat@corp.example"]}]

``emails`` may be absent, empty or a single string; a ``type`` of ``"Bot"`` and
a ``[bot]`` login are honoured (a bot is never bound to a human's pseudonym).

Matching runs the same three signals the scrape side links with, in order:

1. **exact e-mail** (case-insensitive) present in an entry -- ``entry.email``,
   ``entry.emails`` or ``entry.emailAddresses``;
2. **e-mail local part** equal to an existing key's token (``bb:octo.cat``);
3. **normalised display name**, order-independent (``"Nomme, Lauri"`` ==
   ``"Lauri Nomme"``), and only when exactly one identity carries it.

A ``users.noreply.github.com`` address is display only and never a link
(prd/104 §5b): it is ignored by every signal, so a user known only by a noreply
address is matched by name or reported as ``new``, never guessed from an
id+login pair. Two different pseudonyms as candidates is **ambiguous**: the
report lists them and nothing is matched -- the same allocate-on-ambiguity rule
the scrape side has. Several entries resolving to *one* pseudonym is not
ambiguous (there is nothing to choose), so the keys are listed and the
pseudonym is used.

``--apply`` adds ``gh:{id}`` entries that point at the found pseudonym
(``linked_to`` names the entry that carries it). It **never** rewrites an
existing mapping: an entry already keyed ``gh:{id}`` is reported as ``existing``
(and flagged when it disagrees with today's match) and left exactly as it is,
so running the command twice writes nothing the second time.

``--report PATH`` writes the same table as markdown; without it the table goes
to stdout only. The identity map is written through a temp file plus
``os.replace``, so a failing write leaves the previous map intact.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import Counter
from pathlib import Path

from .store import ACTOR_RE

_ACTOR_RE = re.compile(ACTOR_RE)

#: ``users.noreply.github.com`` addresses are display only (prd/104 §5b).
NOREPLY_RE = re.compile(r"@(?:users\.)?noreply\.github\.com$", re.IGNORECASE)
_SPLIT = re.compile(r"[\s._\-/@+,]+")


class RebindError(RuntimeError):
    """The rebind cannot be planned; the identity map was not written."""


# --------------------------------------------------------------------------- #
# normalisation (the identity map's own rules, reused so a name that linked at
# scrape time links at rebind time)
# --------------------------------------------------------------------------- #
def normalise(value: object) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").lower())


def name_token(value: object) -> str:
    """Order-independent name token: ``"Nomme, Lauri"`` == ``"Lauri Nomme"``."""
    tokens = sorted(
        token.lower() for token in _SPLIT.split(str(value or "")) if token.isalpha()
    )
    return " ".join(tokens)


def key_token(key: str) -> str:
    return str(key).partition(":")[2].strip().lower()


def entry_emails(entry: dict) -> set[str]:
    """Every address an identity entry carries, lower-cased."""
    found: set[str] = set()
    for name in ("email", "emailAddress", "emails", "emailAddresses"):
        value = entry.get(name)
        if isinstance(value, str):
            values = [value]
        elif isinstance(value, (list, tuple, set)):
            values = list(value)
        else:
            values = []
        for item in values:
            text = str(item or "").strip().lower()
            if text and "@" in text:
                found.add(text)
    return found


def user_emails(user: dict) -> list[str]:
    value = user.get("emails", user.get("email"))
    if isinstance(value, str):
        values = [value]
    elif isinstance(value, (list, tuple, set)):
        values = list(value)
    else:
        values = []
    return [str(item).strip().lower() for item in values if str(item or "").strip()]


def is_bot(user: dict) -> bool:
    login = str(user.get("login") or "")
    return (
        login.endswith("[bot]")
        or str(user.get("type") or "").strip().lower() == "bot"
    )


def canonical_key(entries: dict, key: str, *, depth: int = 4) -> str:
    """Follow ``linked_to`` to the entry that carries the pseudonym."""
    seen = {key}
    current = key
    for _ in range(depth):
        entry = entries.get(current) or {}
        following = str(entry.get("linked_to") or "").strip()
        if not following or following in seen or following not in entries:
            return current
        seen.add(following)
        current = following
    return current


# --------------------------------------------------------------------------- #
# matching
# --------------------------------------------------------------------------- #
def _resolve(groups: dict[str, list[str]], signal: str) -> dict:
    """One pseudonym from ``{pseudonym: [keys]}``, or an ambiguity to report."""
    if len(groups) == 1:
        pseudonym, keys = next(iter(groups.items()))
        return {"matched": True, "signal": signal, "pseudonym": pseudonym,
                "key": sorted(keys)[0], "keys": sorted(keys)}
    return {
        "matched": False,
        "signal": signal,
        "candidates": [
            f"{pseudonym} ({', '.join(sorted(keys))})"
            for pseudonym, keys in sorted(groups.items())
        ],
    }


def _group(entries: dict, predicate) -> dict[str, list[str]]:
    groups: dict[str, list[str]] = {}
    for key, entry in entries.items():
        if predicate(key, entry):
            pseudonym = str(entry.get("pseudonym") or "").strip()
            groups.setdefault(pseudonym, []).append(key)
    return groups


def match_user(entries: dict, user: dict) -> dict:
    """Match one GitHub user against the identity map (in the PRD's order)."""
    emails = [address for address in user_emails(user) if not NOREPLY_RE.search(address)]
    noreply_only = bool(user_emails(user)) and not emails

    groups = _group(entries, lambda _key, entry: bool(entry_emails(entry) & set(emails)))
    if groups:
        return _resolve(groups, "email")

    local_parts = {address.split("@", 1)[0] for address in emails if "@" in address}
    groups = _group(entries, lambda key, _entry: key_token(key) in local_parts)
    if groups:
        return _resolve(groups, "key-local-part")

    tokens = {
        token for token in (name_token(user.get("name")), normalise(user.get("name")))
        if token
    }
    if tokens:
        groups = _group(
            entries,
            lambda _key, entry: bool(
                {
                    token for token in (
                        name_token(entry.get("display")),
                        normalise(entry.get("display")),
                    ) if token
                } & tokens
            ),
        )
        if groups:
            return _resolve(groups, "display-name")

    if noreply_only:
        return {"matched": False, "signal": None,
                "reason": "only a users.noreply address, which is never a link"}
    if not emails and not tokens:
        return {"matched": False, "signal": None,
                "reason": "no e-mail and no display name to match on"}
    return {"matched": False, "signal": None, "reason": "no identity entry matches"}


def plan(identity: dict, users: list[dict]) -> dict:
    """Bucket every user: matched / ambiguous / new / existing / bots.

    Two shapes that look like a match are reported as an **ambiguity** instead,
    because neither the file nor the identity map can say which is right:

    * the same ``id`` twice in the users file (a hand-edited list, two exports
      concatenated). First-wins would silently drop the second user, and the
      ``gh:<id>`` entry would claim to be one of two people;
    * two *different* ids resolving to one pseudonym (a shared team address is
      the usual cause). Binding both makes one person's reviews look like two
      people's, or two people's look like one -- either way a number a reader
      would act on. The operator decides.
    """
    entries = identity.get("actors") or {}
    report = {"matched": [], "ambiguous": [], "new": [], "bots": [], "existing": []}
    ids = Counter(str(user.get("id") or "").strip() for user in users)
    for user in users:
        uid = str(user.get("id") or "").strip()
        login = str(user.get("login") or "").strip()
        if not uid:
            raise RebindError(f"a user has no id: {json.dumps(user, default=str)}")
        row = {"id": uid, "login": login}
        if is_bot(user):
            report["bots"].append(row)
            continue
        key = f"gh:{uid}"
        existing = entries.get(key)
        result = match_user(entries, user)
        if existing is not None:
            row.update({
                "pseudonym": str(existing.get("pseudonym") or ""),
                "linked_to": existing.get("linked_to"),
                "matched_pseudonym": result.get("pseudonym") if result["matched"] else None,
                "mismatch": bool(
                    result["matched"]
                    and str(existing.get("pseudonym") or "") != result["pseudonym"]
                ),
            })
            report["existing"].append(row)
            continue
        if ids[uid] > 1:
            row.update({
                "signal": None,
                "candidates": [f"id {uid} appears {ids[uid]} times in the users file"],
                "reason": f"duplicate id {uid} in the users file",
            })
            report["ambiguous"].append(row)
            continue
        if result["matched"]:
            row.update({
                "pseudonym": result["pseudonym"],
                "signal": result["signal"],
                "key": result["key"],
                "keys": result["keys"],
            })
            report["matched"].append(row)
        elif result.get("candidates"):
            row.update({"signal": result["signal"], "candidates": result["candidates"]})
            report["ambiguous"].append(row)
        else:
            row.update({"reason": result.get("reason") or "no match"})
            report["new"].append(row)
    _separate_shared_pseudonyms(report)
    return report


def _separate_shared_pseudonyms(report: dict) -> None:
    """Move a pseudonym claimed by several GitHub ids into ``ambiguous``.

    The matcher's job is one user -> one entry; this is the other direction, and
    it is the one that silently merges two people. Reported, never applied.
    """
    by_pseudonym: dict[str, list[dict]] = {}
    for row in report["matched"]:
        by_pseudonym.setdefault(str(row.get("pseudonym") or ""), []).append(row)
    for pseudonym, rows in sorted(by_pseudonym.items()):
        if len({row["id"] for row in rows}) < 2:
            continue
        names = [
            f"gh:{row['id']} {row.get('login') or '?'} -> {pseudonym}"
            f" (via {row.get('key')})"
            for row in rows
        ]
        ids = {row["id"] for row in rows}
        report["matched"] = [row for row in report["matched"] if row["id"] not in ids]
        for row in rows:
            moved = {
                "id": row["id"],
                "login": row.get("login", ""),
                "signal": row.get("signal"),
                "candidates": names,
                "reason": f"{len(rows)} GitHub ids resolve to one pseudonym",
            }
            report["ambiguous"].append(moved)


# --------------------------------------------------------------------------- #
# writing
# --------------------------------------------------------------------------- #
def _atomic_write(path: Path, payload: dict) -> None:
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


def _new_entry(entries: dict, user: dict, row: dict) -> dict:
    """The ``gh:{id}`` entry: the found pseudonym, pointing at its carrier."""
    source = entries[row["key"]]
    pseudonym = str(source.get("pseudonym") or "").strip()
    emails = [address for address in user_emails(user) if not NOREPLY_RE.search(address)]
    return {
        "pseudonym": pseudonym,
        "given": source.get("given", ""),
        "surname": source.get("surname", ""),
        "display": str(user.get("name") or user.get("login") or ""),
        "email": emails[0] if emails else "",
        "linked_to": canonical_key(entries, row["key"]),
    }


def rebind(
    *,
    identity_path: str | Path,
    users_path: str | Path,
    apply: bool = False,
    report_path: str | Path | None = None,
) -> dict:
    """Plan (default) or apply the GitHub -> pseudonym binding; return a report."""
    identity_file = Path(identity_path).expanduser()
    users_file = Path(users_path).expanduser()
    if not identity_file.is_file():
        raise RebindError(f"no identity map at {identity_file}")
    if not users_file.is_file():
        raise RebindError(f"no user list at {users_file}")
    try:
        identity = json.loads(identity_file.read_text())
    except (json.JSONDecodeError, OSError) as exc:
        raise RebindError(f"{identity_file} is not readable JSON: {exc}") from exc
    if not isinstance(identity, dict):
        raise RebindError(f"{identity_file} is not a JSON object")
    entries = identity.get("actors")
    if entries is None:
        entries = {}
        identity["actors"] = entries
    if not isinstance(entries, dict):
        raise RebindError(f"{identity_file}: 'actors' is not an object")
    try:
        users = json.loads(users_file.read_text())
    except (json.JSONDecodeError, OSError) as exc:
        raise RebindError(f"{users_file} is not readable JSON: {exc}") from exc
    if not isinstance(users, list):
        raise RebindError(
            f"{users_file} must be a JSON list of objects: id, login, name?, emails?"
        )

    buckets = plan(identity, users)
    report = {
        "mode": "pseudonym-rebind",
        "dry_run": not apply,
        "identity": str(identity_file),
        "users": str(users_file),
        "entries_before": len(entries),
        **buckets,
        "written": [],
        "report_path": str(report_path) if report_path else None,
        "notes": [],
    }
    report["counts"] = {
        "matched": len(buckets["matched"]),
        "ambiguous": len(buckets["ambiguous"]),
        "new": len(buckets["new"]),
        "bots": len(buckets["bots"]),
        "existing": len(buckets["existing"]),
        "written": 0,
    }

    usable = []
    for row in buckets["matched"]:
        if not _ACTOR_RE.fullmatch(row["pseudonym"]):
            report["notes"].append(
                f"gh:{row['id']} matched {row['key']} but its pseudonym"
                f" {row['pseudonym']!r} is not a pseudonym shape; not written"
            )
            continue
        usable.append(row)

    if apply and usable:
        by_id = {str(user.get("id")).strip(): user for user in users}
        for row in usable:
            entries[f"gh:{row['id']}"] = _new_entry(entries, by_id.get(row["id"], {}), row)
            report["written"].append(
                {"id": row["id"], "key": f"gh:{row['id']}", "pseudonym": row["pseudonym"]}
            )
        _atomic_write(identity_file, identity)
        report["counts"]["written"] = len(report["written"])
        report["entries_after"] = len(entries)

    if report_path:
        path = Path(report_path).expanduser()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(render_markdown(report))
        report["report_written"] = str(path)

    if buckets["ambiguous"]:
        report["notes"].append(
            f"{len(buckets['ambiguous'])} user(s) are ambiguous and were not matched;"
            " resolve them by hand (an ambiguous match is never guessed)"
        )
    mismatched = [row for row in buckets["existing"] if row.get("mismatch")]
    if mismatched:
        report["notes"].append(
            f"{len(mismatched)} existing gh entry(ies) disagree with today's match;"
            " they were left as they are (rebind never rewrites a mapping)"
        )
    return report


# --------------------------------------------------------------------------- #
# rendering
# --------------------------------------------------------------------------- #
def _table(header: list[str], rows: list[list[str]], *, markdown: bool) -> list[str]:
    if not rows:
        return ["_none_"] if markdown else ["  (none)"]
    widths = [len(cell) for cell in header]
    for row in rows:
        for index, cell in enumerate(row):
            widths[index] = max(widths[index], len(cell))
    if markdown:
        lines = [
            "| " + " | ".join(cell.ljust(widths[i]) for i, cell in enumerate(header)) + " |",
            "|" + "|".join("-" * (width + 2) for width in widths) + "|",
        ]
        for row in rows:
            lines.append(
                "| " + " | ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)) + " |"
            )
        return lines
    lines = ["  " + "  ".join(cell.ljust(widths[i]) for i, cell in enumerate(header))]
    lines.append("  " + "  ".join("-" * widths[i] for i in range(len(header))))
    for row in rows:
        lines.append("  " + "  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)))
    return lines


def render_markdown(report: dict) -> str:
    counts = report["counts"]
    lines = [
        f"# pseudonym-rebind — {report['identity']}",
        "",
        f"- users: `{report['users']}`",
        f"- mode: **{'dry run, nothing written' if report['dry_run'] else 'apply'}**"
        f" · {counts['written']} `gh:` entr(ies) written",
        f"- matched **{counts['matched']}** · ambiguous **{counts['ambiguous']}**"
        f" · new **{counts['new']}** · bots **{counts['bots']}**"
        f" · already bound **{counts['existing']}**",
        "",
        "## matched",
        "",
        *_table(
            ["gh id", "login", "pseudonym", "signal", "identity key"],
            [[row["id"], row["login"], row["pseudonym"], row["signal"], row["key"]]
             for row in report["matched"]],
            markdown=True,
        ),
        "",
        "## ambiguous (reported, never matched)",
        "",
        *_table(
            ["gh id", "login", "candidates"],
            [[row["id"], row["login"], "; ".join(row["candidates"])]
             for row in report["ambiguous"]],
            markdown=True,
        ),
        "",
        "## new (no match)",
        "",
        *_table(
            ["gh id", "login", "reason"],
            [[row["id"], row["login"], row.get("reason", "")] for row in report["new"]],
            markdown=True,
        ),
        "",
        "## already bound (left untouched)",
        "",
        *_table(
            ["gh id", "login", "pseudonym", "today's match", "disagrees"],
            [[row["id"], row["login"], row["pseudonym"],
              row.get("matched_pseudonym") or "-",
              "yes" if row.get("mismatch") else "no"]
             for row in report["existing"]],
            markdown=True,
        ),
        "",
        "## bots (never bound to a person)",
        "",
        *_table(["gh id", "login"],
                [[row["id"], row["login"]] for row in report["bots"]],
                markdown=True),
        "",
    ]
    if report["notes"]:
        lines.append("## notes")
        lines.append("")
        lines.extend(f"- {note}" for note in report["notes"])
        lines.append("")
    return "\n".join(lines)


def _print_report(report: dict) -> None:
    counts = report["counts"]
    head = "dry run" if report["dry_run"] else "apply"
    print(f"identity       {report['identity']}   ({head})")
    print(f"users          {report['users']}  ({report['entries_before']} entries in the map)")
    print(
        f"summary        matched {counts['matched']} · ambiguous {counts['ambiguous']}"
        f" · new {counts['new']} · bots {counts['bots']}"
        f" · already bound {counts['existing']}"
    )
    print()
    print("matched")
    for line in _table(
        ["gh id", "login", "pseudonym", "signal", "identity key"],
        [[row["id"], row["login"], row["pseudonym"], row["signal"], row["key"]]
         for row in report["matched"]],
        markdown=False,
    ):
        print(line)
    print()
    print("ambiguous")
    for line in _table(
        ["gh id", "login", "candidates"],
        [[row["id"], row["login"], "; ".join(row["candidates"])]
         for row in report["ambiguous"]],
        markdown=False,
    ):
        print(line)
    print()
    print("new")
    for line in _table(
        ["gh id", "login", "reason"],
        [[row["id"], row["login"], row.get("reason", "")] for row in report["new"]],
        markdown=False,
    ):
        print(line)
    if report["existing"]:
        print()
        print("already bound")
        for line in _table(
            ["gh id", "login", "pseudonym", "today's match", "disagrees"],
            [[row["id"], row["login"], row["pseudonym"],
              row.get("matched_pseudonym") or "-",
              "yes" if row.get("mismatch") else "no"]
             for row in report["existing"]],
            markdown=False,
        ):
            print(line)
    if report["bots"]:
        print()
        print("bots")
        for line in _table(["gh id", "login"],
                           [[row["id"], row["login"]] for row in report["bots"]],
                           markdown=False):
            print(line)
    print()
    if report["written"]:
        print(f"written        {len(report['written'])} gh: entr(ies) into the identity map")
    elif report["dry_run"]:
        print("plan           nothing written (dry run)")
    else:
        print("plan           nothing to write")
    if report.get("report_written"):
        print(f"report         {report['report_written']}")
    for note in report["notes"]:
        print(f"note           {note}")


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def build_parser(prog: str = "python3 -m ingest pseudonym-rebind") -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog=prog,
        description="Match GitHub users to the identity map's pseudonyms and add the"
                    " gh:{id} entries that bind them (dry run by default).",
    )
    ap.add_argument("--identity", required=True, metavar="PATH",
                    help="raw-zone identity.json (never committed, never served)")
    ap.add_argument("--users", required=True, metavar="PATH",
                    help="JSON list of {id, login, name?, emails?} gathered by the operator")
    ap.add_argument("--apply", action="store_true",
                    help="write the gh:{id} entries (never rewrites an existing mapping)")
    ap.add_argument("--report", default=None, metavar="PATH",
                    help="also write the table as markdown to this path")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    return ap


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    args = build_parser().parse_args(argv)
    try:
        report = rebind(
            identity_path=args.identity,
            users_path=args.users,
            apply=bool(args.apply),
            report_path=args.report,
        )
    except (RebindError, OSError) as exc:
        print(f"pseudonym-rebind refused: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, indent=2, default=str))
    else:
        _print_report(report)
    return 0


__all__ = [
    "NOREPLY_RE",
    "RebindError",
    "build_parser",
    "canonical_key",
    "entry_emails",
    "is_bot",
    "main",
    "match_user",
    "name_token",
    "normalise",
    "plan",
    "rebind",
    "render_markdown",
]
