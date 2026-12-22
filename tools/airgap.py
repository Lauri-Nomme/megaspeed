#!/usr/bin/env python3
"""One-command airgap loop: prepare bundles on the laptop, apply them on the server.

    python tools/airgap.py check  -c airgap.toml --hans /path/to/hans-capture
    python tools/airgap.py run    -c airgap.toml --hans /path/to/hans-capture
    scp -r export/airgap-<stamp> server:/data/personal/work/megaspeed/imports/
    python tools/airgap.py apply  /path/to/airgap-<stamp> --db <store.duckdb> --service megaspeed

`run` does the whole laptop-side preparation in one go:

  * reads the Jira credentials, scope, team, field ids and link classes from a
    local TOML file (never committed) instead of a hand-typed PowerShell env
    dance, and **strips every inherited MEGASPEED_* variable** from the child
    scrape so a stale value from an earlier attempt cannot change the scope;
  * runs the incremental Jira scrape (same state dir, identity and cursor);
  * derives the key file for `--keys-only` from the Jira bundle's declared
    ticket-key scope (so the hans capture keeps exactly the team's PRs) and
    runs the offline hans scrape from the capture directory;
  * writes `manifest.json` + `SHA256SUMS` next to the bundles and prints the
    exact `scp` and `apply` lines.

`apply` is the server half: verifies the hashes, stops the service (optional),
backs up the store, imports every bundle in manifest order, runs `--verify`
against the manifest's ticket projects, and restarts the service. On any
failure it restores the backup and restarts the service.

Exit codes: 0 ok, 1 a check/run/apply failed, 2 usage/config error.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

#: Variables a previous PowerShell session may still hold. The child process gets
#: a clean slate: only what this script sets from the config reaches the scrape.
def _clean_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("MEGASPEED_")}
    env["PYTHONUNBUFFERED"] = "1"
    return env


class ConfigError(Exception):
    """The local airgap.toml is missing something; the message says what."""


def _read_toml(path: Path) -> dict:
    if not path.is_file():
        raise ConfigError(f"no config file at {path}")
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path}: not valid TOML ({exc})") from exc


def _resolve(base: Path, value: str | None, *, default: str | None = None) -> Path | None:
    text = (value if value is not None else default)
    if text in (None, ""):
        return None
    p = Path(os.path.expandvars(os.path.expanduser(str(text))))
    return p if p.is_absolute() else (base / p)


def load_config(path: Path, *, require_jira: bool = True) -> dict:
    """Parse and validate the local config; return resolved paths and values.

    ``require_jira`` is false for a ``--only github`` run: the key filter still
    needs ``jira.ticket_projects``, but the site URL and the credential belong to
    a scrape that will not run, and refusing a github-only run for a missing
    Jira token is noise.
    """
    raw = _read_toml(path)
    paths = raw.get("paths") or {}
    jira = raw.get("jira") or {}
    hans = raw.get("hans") or {}
    github = raw.get("github") or {}
    transfer = raw.get("transfer") or {}

    base_raw = paths.get("base")
    base = _resolve(path.parent, base_raw) if base_raw else REPO
    base = base.resolve()

    export_dir = _resolve(base, paths.get("export_dir"), default="export")
    state_dir = _resolve(base, paths.get("state_dir"), default="export/state")
    identity = _resolve(base, paths.get("identity"))
    hans_state = _resolve(base, paths.get("hans_state_dir"), default="export/hans.state")
    github_state = _resolve(base, paths.get("github_state_dir"), default="export/github.state")
    keys_file = _resolve(base, paths.get("keys_file"))

    problems: list[str] = []
    if require_jira:
        if not jira.get("base_url"):
            problems.append("jira.base_url is required (the Atlassian site URL)")
        if not jira.get("token") and not jira.get("token_env") and not (
            jira.get("user") and jira.get("api_token")
        ):
            problems.append(
                "jira credentials: set jira.token (or jira.token_env), or jira.user + jira.api_token"
            )
        if not jira.get("project"):
            problems.append("jira.project is required (e.g. \"DEMO\")")
    if not jira.get("ticket_projects"):
        problems.append(
            "jira.ticket_projects is required (the key prefixes the store knows, e.g. \"DEMO\")"
        )
    token = str(jira.get("token") or "")
    if not token and jira.get("token_env"):
        token = os.environ.get(str(jira["token_env"]), "")
        if not token and require_jira:
            problems.append(f"jira.token_env names {jira['token_env']!r} but it is not set")
    if identity is None:
        problems.append("paths.identity is required (the raw-zone identity.json, never transferred)")
    if problems:
        raise ConfigError("; ".join(problems))

    gh_token = str(github.get("token") or "")
    if not gh_token and github.get("token_env"):
        gh_token = os.environ.get(str(github["token_env"]), "")

    return {
        "config_path": path.resolve(),
        "base": base,
        "export_dir": export_dir,
        "state_dir": state_dir,
        "identity": identity,
        "hans_state_dir": hans_state,
        "keys_file": keys_file,
        "jira": {
            "base_url": str(jira.get("base_url") or "").rstrip("/"),
            "token": token,
            "user": str(jira.get("user") or ""),
            "api_token": str(jira.get("api_token") or ""),
            "project": str(jira.get("project") or "").strip().upper(),
            "ticket_projects": str(jira["ticket_projects"]),
            "team": str(jira.get("team") or "").strip(),
            "team_field": str(jira.get("team_field") or "").strip(),
            "target_start_field": str(jira.get("target_start_field") or "").strip(),
            "target_end_field": str(jira.get("target_end_field") or "").strip(),
            "link_classes": str(jira.get("link_classes") or "").strip(),
            "checkpoint_every": int(jira.get("checkpoint_every", 10)),
            "overlap_hours": int(jira.get("overlap_hours", 72)),
        },
        "hans": {
            "capture": _resolve(base, hans.get("capture")),
            "keys_only": bool(hans.get("keys_only", True)),
            "full": bool(hans.get("full", False)),
            "repo": str(hans.get("repo") or "").strip(),
            "ticket_projects": str(hans.get("ticket_projects") or jira["ticket_projects"]),
        },
        "github": {
            "base_url": str(github.get("base_url") or "https://api.github.com").rstrip("/"),
            "token": gh_token,
            "token_env": str(github.get("token_env") or "GH_TOKEN"),
            "repos": [r.strip() for r in (github.get("repos") or []) if str(r).strip()],
            "since": str(github.get("since") or "").strip(),
            "concurrency": int(github.get("concurrency", 4)),
        },
        "github_state": github_state,
        "transfer": {
            "target": str(transfer.get("target") or "").strip(),
        },
    }


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _version() -> str:
    try:
        return (REPO / "VERSION").read_text().strip()
    except OSError:
        return "unknown"


def _capture_info(path: Path) -> dict:
    index = path / "index.json"
    if not index.is_file():
        raise ConfigError(f"{path}: not a hans capture (no index.json)")
    try:
        data = json.loads(index.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"{index}: cannot read ({exc})") from exc
    return {
        "project": str(data.get("project") or ""),
        "repo": str(data.get("repo") or ""),
        "prs": len(data.get("prs") or []),
        "mirror": (path / "git" / "HEAD").is_file(),
        "scraped_at": data.get("scraped_at"),
    }


def _redacted(cmd: list[str], env_added: dict[str, str]) -> str:
    parts = [f"{k}=***" if "TOKEN" in k or "PASSWORD" in k else f"{k}={v}"
             for k, v in env_added.items()]
    return (" ".join(parts + [" "] if parts else []) + " ".join(cmd)).strip()


def _run(cmd: list[str], env: dict[str, str], *, dry: bool = False) -> subprocess.CompletedProcess | None:
    if dry:
        print("   " + " ".join(cmd))
        return None
    return subprocess.run(cmd, cwd=str(REPO), env=env, text=True, capture_output=True)


_JSON_START = re.compile(r"^\s*\{", re.M)


def _parse_report(stdout: str) -> dict:
    """The scrape prints one JSON object on stdout (progress goes to stderr)."""
    text = stdout or ""
    match = _JSON_START.search(text)
    if not match:
        raise ValueError("no JSON object on stdout")
    return json.loads(text[match.start():])


def _stamp(label: str | None) -> str:
    if label:
        return re.sub(r"[^A-Za-z0-9._-]+", "-", label).strip("-") or "run"
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")


def _fresh_dir(export_dir: Path, stamp: str) -> Path:
    export_dir.mkdir(parents=True, exist_ok=True)
    candidate = export_dir / f"airgap-{stamp}"
    n = 2
    while candidate.exists():
        candidate = export_dir / f"airgap-{stamp}-{n}"
        n += 1
    return candidate


def _scrape_section(report: dict) -> dict:
    keys = ("source", "run_id", "as_of", "events", "objects", "counts", "issues_kept",
            "issues_seen", "prs_kept", "prs_seen", "watermark", "previous_watermark")
    return {k: report[k] for k in keys if k in report}


def keys_from_bundle(path: Path) -> list[str]:
    """The ticket-key scope the Jira bundle declares (its manifest's ticket_keys)."""
    from ingest.bundle import read_bundle

    return sorted(read_bundle(path).ticket_keys)


def _latest_keys(export_dir: Path) -> Path | None:
    files = sorted(export_dir.glob("keys-*.txt"), key=lambda p: p.stat().st_mtime)
    return files[-1] if files else None


def _plan_transfer_dir(export_dir: Path, stamp: str, *, dry: bool) -> Path:
    if dry:
        candidate = export_dir / f"airgap-{stamp}"
        n = 2
        while candidate.exists():
            candidate = export_dir / f"airgap-{stamp}-{n}"
            n += 1
        return candidate
    return _fresh_dir(export_dir, stamp)


# --------------------------------------------------------------------------- #
# check
# --------------------------------------------------------------------------- #
def cmd_check(args: argparse.Namespace) -> int:
    try:
        cfg = load_config(Path(args.config).expanduser(),
                          require_jira=getattr(args, "only", None) != "github")
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2
    capture = _resolve(cfg["base"], args.hans) if args.hans else cfg["hans"]["capture"]

    rows: list[tuple[str, bool, str]] = []
    ident = cfg["identity"]
    ident_ok = ident.is_file()
    rows.append(("identity", ident_ok, f"{ident}" + ("" if ident_ok else "  (missing)")))
    state_ok = cfg["state_dir"].is_dir()
    rows.append(("jira state", True, f"{cfg['state_dir']}" + ("" if state_ok else "  (will be created)")))
    rows.append(("export dir", True, f"{cfg['export_dir']}" + ("" if cfg["export_dir"].is_dir() else "  (will be created)")))
    if cfg["github"]["repos"]:
        gs = cfg["github_state"]
        rows.append(("github state", True, f"{gs}" + ("" if gs.is_dir() else "  (will be created)")))

    j = cfg["jira"]
    if j["base_url"]:
        rows.append(("jira auth", True, f"{j['base_url']}  "
                     + ("token" if j["token"] else f"user {j['user']} + api token")))
    rows.append(("jira scope", True,
                 f"project {j['project']}  team {j['team'] or '(none)'}  field {j['team_field'] or '(discover)'}"))
    rows.append(("jira keys", True, f"ticket_projects {j['ticket_projects']}"))

    hans_ok, hans_note = False, "(no capture given: pass --hans DIR or set hans.capture)"
    only = getattr(args, "only", None)
    if only == "github":
        capture = None          # a github-only run reads no capture
    if capture is not None:
        try:
            info = _capture_info(capture)
            hans_ok = True
            hans_note = (f"{capture}  {info['project']}/{info['repo']}  "
                         f"{info['prs']} PR(s)  mirror={'yes' if info['mirror'] else 'NO'}")
        except ConfigError as exc:
            hans_note = str(exc)
        rows.append(("hans capture", hans_ok, hans_note))
    elif only != "github":
        rows.append(("hans capture", False, hans_note))

    if cfg["hans"]["keys_only"] and capture is not None:
        keys = cfg["keys_file"] or _latest_keys(cfg["export_dir"])
        rows.append(("hans keys", keys is not None,
                     str(keys) if keys else "none yet (a jira run writes export/keys-<stamp>.txt)"))
    gh = cfg["github"]
    if gh["repos"]:
        rows.append((
            "github", bool(gh["token"]),
            f"{gh['base_url']}  {len(gh['repos'])} repo(s)  "
            + ("token" if gh["token"] else "NO TOKEN (set token or token_env)")
            + (f"  since {gh['since']}" if gh["since"] else ""),
        ))
    rows.append(("transfer", True, cfg["transfer"]["target"] or "(set transfer.target for a ready scp line)"))
    rows.append(("megaspeed", True, _version()))

    ok = True
    for name, good, note in rows:
        mark = "ok  " if good else "FAIL"
        print(f"[{mark}] {name:13s} {note}")
        if not good and name not in ("hans keys",):
            ok = False
    print(f"config: {cfg['config_path']}")
    return 0 if ok else 1


# --------------------------------------------------------------------------- #
# run (laptop)
# --------------------------------------------------------------------------- #
def cmd_run(args: argparse.Namespace) -> int:
    try:
        cfg = load_config(Path(args.config).expanduser(),
                          require_jira=getattr(args, "only", None) != "github")
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2
    capture = _resolve(cfg["base"], args.hans) if args.hans else cfg["hans"]["capture"]
    only = args.only
    dry = bool(args.dry_run)

    if cfg["identity"] is None or not cfg["identity"].is_file():
        print(f"identity map not found: {cfg['identity']} (it must exist; never regenerate on the laptop)",
              file=sys.stderr)
        return 2
    if only in (None, "hans"):
        if capture is None:
            print("no hans capture: pass --hans DIR or set [hans].capture", file=sys.stderr)
            return 2
        try:
            info = _capture_info(capture)
        except ConfigError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        print(f"hans capture   {capture}  ({info['project']}/{info['repo']}, {info['prs']} PR(s), "
              f"mirror={'yes' if info['mirror'] else 'NO'})")

    stamp = _stamp(args.label)
    out_dir = _plan_transfer_dir(cfg["export_dir"], stamp, dry=dry)
    print(f"label          {stamp}")
    print(f"transfer dir   {out_dir}")
    print(f"megaspeed      {_version()}")

    j = cfg["jira"]
    base_env = _clean_env()
    bundles: list[dict] = []
    jira_bundle: Path | None = None

    # ---- jira ------------------------------------------------------------
    if only != "hans":
        print("\n== jira scrape (incremental, team scope)")
        env = dict(base_env)
        env["MEGASPEED_JIRA_CLOUD_BASE_URL"] = j["base_url"]
        if j["token"]:
            env["MEGASPEED_JIRA_CLOUD_TOKEN"] = j["token"]
        else:
            env["MEGASPEED_JIRA_CLOUD_USER"] = j["user"]
            env["MEGASPEED_JIRA_CLOUD_API_TOKEN"] = j["api_token"]
        env["MEGASPEED_TICKET_PROJECTS"] = j["ticket_projects"]
        if j["target_start_field"]:
            env["MEGASPEED_JIRA_TARGET_START_FIELD"] = j["target_start_field"]
        if j["target_end_field"]:
            env["MEGASPEED_JIRA_TARGET_END_FIELD"] = j["target_end_field"]
        if j["link_classes"]:
            env["MEGASPEED_JIRA_LINK_CLASSES"] = j["link_classes"]
        if j["team_field"]:
            env["MEGASPEED_JIRA_TEAM_FIELD"] = j["team_field"]

        jira_bundle = out_dir / f"jira-{stamp}.tgz"
        cmd = [
            sys.executable, "-m", "ingest", "scrape", "--jira-cloud",
            "--project", j["project"],
            "--state-dir", str(cfg["state_dir"]),
            "--identity", str(cfg["identity"]),
            "--out", str(jira_bundle),
            "--checkpoint-every", str(j["checkpoint_every"]),
            "--overlap-hours", str(j["overlap_hours"]),
            "--json",
        ]
        if j["team"]:
            cmd += ["--team", j["team"]]
        if dry:
            print("   " + _redacted(cmd, {k: v for k, v in env.items()
                                           if k not in base_env or base_env.get(k) != v}))
        else:
            out_dir.mkdir(parents=True, exist_ok=True)
            proc = _run(cmd, env)
            if proc.returncode != 0:
                print(proc.stderr.strip()[-1500:], file=sys.stderr)
                print(f"jira scrape failed (exit {proc.returncode}); nothing to transfer", file=sys.stderr)
                return 1
            try:
                report = _parse_report(proc.stdout)
            except (ValueError, json.JSONDecodeError) as exc:
                print(f"could not read the jira report: {exc}\n{proc.stdout[-800:]}", file=sys.stderr)
                return 1
            (out_dir / f"jira-{stamp}.report.json").write_text(json.dumps(report, indent=2))
            if not jira_bundle.is_file():
                print(f"jira scrape reported success but wrote no {jira_bundle}", file=sys.stderr)
                return 1
            print(f"   issues kept {report.get('issues_kept')}  events {report.get('events')}  "
                  f"objects {report.get('objects')}  as_of {report.get('as_of')}")

    # ---- keys for --keys-only --------------------------------------------
    keys_path: Path | None = None
    keys_only = cfg["hans"]["keys_only"] and only != "jira"
    if keys_only:
        if only != "hans" and jira_bundle is not None and not dry:
            keys = keys_from_bundle(jira_bundle)
            if not keys:
                print("the jira bundle declares no ticket keys; cannot scope --keys-only", file=sys.stderr)
                return 1
            keys_path = cfg["export_dir"] / f"keys-{stamp}.txt"
            keys_path.parent.mkdir(parents=True, exist_ok=True)
            keys_path.write_text("\n".join(keys) + "\n")
            print(f"\nkeys           {len(keys)} ticket key(s) -> {keys_path}")
        else:
            keys_path = (Path(args.keys_file).expanduser() if args.keys_file
                         else cfg["keys_file"] or _latest_keys(cfg["export_dir"]))
            if keys_path is None or not keys_path.is_file():
                print("--keys-only needs ticket keys: run the jira scrape first (or pass --keys-file)",
                      file=sys.stderr)
                return 2
            print(f"\nkeys           {keys_path}")

    # ---- hans ------------------------------------------------------------
    if only != "jira":
        print("\n== hans scrape (offline capture)")
        env = dict(base_env)
        env["MEGASPEED_TICKET_PROJECTS"] = cfg["hans"]["ticket_projects"]
        if keys_only and keys_path is not None:
            env["MEGASPEED_TICKET_KEYS_FILE"] = str(keys_path)
        hans_bundle = out_dir / f"hans-{stamp}.tgz"
        cmd = [
            sys.executable, "-m", "ingest", "scrape",
            "--hans-scrape", str(capture),
            "--state-dir", str(cfg["hans_state_dir"]),
            "--identity", str(cfg["identity"]),
            "--out", str(hans_bundle),
            "--json",
        ]
        if keys_only:
            cmd.append("--keys-only")
        if cfg["hans"]["full"]:
            cmd.append("--full")
        if cfg["hans"]["repo"]:
            cmd += ["--repo", cfg["hans"]["repo"]]
        if dry:
            print("   " + _redacted(cmd, {k: v for k, v in env.items()
                                           if k not in base_env or base_env.get(k) != v}))
        else:
            out_dir.mkdir(parents=True, exist_ok=True)
            proc = _run(cmd, env)
            if proc.returncode != 0:
                print(proc.stderr.strip()[-1500:], file=sys.stderr)
                print(f"hans scrape failed (exit {proc.returncode}); nothing to transfer", file=sys.stderr)
                return 1
            try:
                report = _parse_report(proc.stdout)
            except (ValueError, json.JSONDecodeError) as exc:
                print(f"could not read the hans report: {exc}\n{proc.stdout[-800:]}", file=sys.stderr)
                return 1
            (out_dir / f"hans-{stamp}.report.json").write_text(json.dumps(report, indent=2))
            if not hans_bundle.is_file():
                print(f"hans scrape reported success but wrote no {hans_bundle}", file=sys.stderr)
                return 1
            print(f"   prs kept {report.get('prs_kept')}  events {report.get('events')}  "
                  f"objects {report.get('objects')}  as_of {report.get('as_of')}")

    # ---- github ------------------------------------------------------------
    if only == "github":
        gh = cfg["github"]
        print("\n== github scrape (incremental, ticket-key filtered)")
        if not gh["repos"]:
            print("no github repos configured: set [github].repos", file=sys.stderr)
            return 2
        if not gh["token"]:
            print(f"no github token: set [github].token or export {gh['token_env']}", file=sys.stderr)
            return 2
        env = dict(base_env)
        env["MEGASPEED_GH_BASE_URL"] = gh["base_url"]
        env["MEGASPEED_GH_TOKEN"] = gh["token"]
        env["MEGASPEED_GH_REPOS"] = ",".join(gh["repos"])
        env["MEGASPEED_GH_CONCURRENCY"] = str(gh["concurrency"])
        env["MEGASPEED_TICKET_PROJECTS"] = j["ticket_projects"]
        if gh["since"]:
            env["MEGASPEED_GH_SINCE"] = gh["since"]
        gh_bundle = out_dir / f"github-{stamp}.tgz"
        cmd = [
            sys.executable, "-m", "ingest", "scrape", "--github",
            "--state-dir", str(cfg["github_state"]),
            "--identity", str(cfg["identity"]),
            "--out", str(gh_bundle),
            "--checkpoint-every", str(j["checkpoint_every"]),
            "--json",
        ]
        for repo in gh["repos"]:
            cmd += ["--repo", repo]
        if gh["since"]:
            cmd += ["--since", gh["since"]]
        if dry:
            print("   " + _redacted(cmd, {k: v for k, v in env.items()
                                           if k not in base_env or base_env.get(k) != v}))
        else:
            out_dir.mkdir(parents=True, exist_ok=True)
            proc = _run(cmd, env)
            if proc.returncode != 0:
                print(proc.stderr.strip()[-1500:], file=sys.stderr)
                print(f"github scrape failed (exit {proc.returncode}); nothing to transfer", file=sys.stderr)
                return 1
            try:
                report = _parse_report(proc.stdout)
            except (ValueError, json.JSONDecodeError) as exc:
                print(f"could not read the github report: {exc}\n{proc.stdout[-800:]}", file=sys.stderr)
                return 1
            (out_dir / f"github-{stamp}.report.json").write_text(json.dumps(report, indent=2))
            if not gh_bundle.is_file():
                print(f"github scrape reported success but wrote no {gh_bundle}", file=sys.stderr)
                return 1
            print(f"   prs kept {report.get('prs_kept')}  events {report.get('events')}  "
                  f"objects {report.get('objects')}  as_of {report.get('as_of')}  "
                  f"pushes force/inferred {report.get('pushes_force')}/{report.get('pushes_inferred')}")

    if dry:
        print("\n(dry run: nothing was written)")
        return 0

    # ---- manifest ----------------------------------------------------------
    for b in sorted(out_dir.glob("*.tgz")):
        if b.name.startswith("jira-"):
            kind = "jira"
        elif b.name.startswith("hans-"):
            kind = "hans"
        elif b.name.startswith("github-"):
            kind = "github"
        else:
            kind = "bundle"
        rep_path = b.with_name(b.name.replace(".tgz", ".report.json"))
        rep = json.loads(rep_path.read_text()) if rep_path.is_file() else {}
        bundles.append({
            "kind": kind,
            "file": b.name,
            "bytes": b.stat().st_size,
            "sha256": _sha256(b),
            "summary": _scrape_section(rep),
            "report": rep_path.name if rep_path.is_file() else None,
        })
    if not bundles:
        print("no bundles were produced", file=sys.stderr)
        return 1
    manifest = {
        "schema": "airgap-manifest/1",
        "label": stamp,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "megaspeed": _version(),
        "ticket_projects": [p.strip().upper() for p in j["ticket_projects"].split(",") if p.strip()],
        "jira_scope": {"project": j["project"], "team": j["team"] or None, "team_field": j["team_field"] or None},
        "bundles": bundles,
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    sums = "".join(f"{b['sha256']}  {b['file']}\n" for b in bundles)
    (out_dir / "SHA256SUMS").write_text(sums)

    print(f"\nmanifest       {out_dir / 'manifest.json'}")
    for b in bundles:
        print(f"  {b['kind']:5s} {b['file']:24s} {b['bytes']:>9d} B  {b['sha256'][:16]}…")
    target = cfg["transfer"]["target"]
    dest = f"{target}/{out_dir.name}" if target else "<server>:/data/personal/work/megaspeed/imports"
    print("\nnext:")
    print(f"  scp -r {out_dir} {dest}")
    print(f"  python tools/airgap.py apply <where-it-landed>/{out_dir.name} --db <store.duckdb> --service megaspeed")
    return 0


# --------------------------------------------------------------------------- #
# apply (server)
# --------------------------------------------------------------------------- #
def _systemctl(action: str, service: str) -> subprocess.CompletedProcess:
    return subprocess.run(["systemctl", "--user", action, service], text=True,
                          capture_output=True)


def cmd_apply(args: argparse.Namespace) -> int:
    root = Path(args.dir).expanduser().resolve()
    manifest_path = root / "manifest.json"
    if not manifest_path.is_file():
        print(f"no manifest.json in {root}", file=sys.stderr)
        return 2
    try:
        manifest = json.loads(manifest_path.read_text())
    except json.JSONDecodeError as exc:
        print(f"{manifest_path}: not JSON ({exc})", file=sys.stderr)
        return 2
    if manifest.get("schema") != "airgap-manifest/1":
        print(f"{manifest_path}: unknown schema {manifest.get('schema')!r}", file=sys.stderr)
        return 2
    bundles = manifest.get("bundles") or []
    if not bundles:
        print(f"{manifest_path}: no bundles listed", file=sys.stderr)
        return 2

    bad = False
    for b in bundles:
        path = root / b["file"]
        if not path.is_file():
            print(f"[FAIL] {b['file']}: missing", file=sys.stderr)
            bad = True
            continue
        if path.stat().st_size != b.get("bytes"):
            print(f"[FAIL] {b['file']}: size {path.stat().st_size} != manifest {b.get('bytes')}",
                  file=sys.stderr)
            bad = True
        got = _sha256(path)
        if got != b.get("sha256"):
            print(f"[FAIL] {b['file']}: sha256 {got[:16]}… != manifest {str(b.get('sha256'))[:16]}…",
                  file=sys.stderr)
            bad = True
    if bad:
        print("bundle check failed; nothing imported", file=sys.stderr)
        return 1

    db = Path(args.db).expanduser().resolve()
    label = str(manifest.get("label") or "import")
    service = args.service if args.service else ""
    verify_projects = (args.verify_projects
                       or ",".join(manifest.get("ticket_projects") or []))
    env = _clean_env()
    if verify_projects:
        env["MEGASPEED_TICKET_PROJECTS"] = verify_projects

    print(f"manifest       {manifest_path}  label {label}")
    print(f"store          {db}")
    print(f"bundles        {', '.join(b['file'] for b in bundles)}")
    print(f"service        {service or '(not managed)'}")
    if args.dry_run:
        for b in bundles:
            print(f"   would import {b['file']}  ({b['bytes']} B)")
        print(f"   would verify with ticket_projects={verify_projects or '(none)'}")
        print("(dry run: nothing was changed)")
        return 0
    fresh_store = not db.is_file()

    stopped = False
    if service:
        r = _systemctl("stop", service)
        if r.returncode != 0:
            print(f"could not stop {service}: {r.stderr.strip()}", file=sys.stderr)
            return 1
        stopped = True
    backup: Path | None = None
    if fresh_store:
        print("store          (missing: the import will create it, no backup needed)")
    else:
        backup = db.with_name(f"{db.name}.bak-{label}")
        n = 2
        while backup.exists():
            backup = db.with_name(f"{db.name}.bak-{label}-{n}")
            n += 1
        shutil.copy2(db, backup)
        print(f"backup         {backup}")

    def restore() -> None:
        if backup is not None:
            shutil.copy2(backup, db)
            print(f"restored       {db} from {backup}", file=sys.stderr)
        elif db.is_file():
            # the store did not exist before this apply: do not leave a half one
            db.unlink(missing_ok=True)
            print(f"removed        {db} (it did not exist before)", file=sys.stderr)
        if stopped:
            _systemctl("start", service)

    try:
        for b in bundles:
            cmd = [sys.executable, "-m", "ingest", "import", str(root / b["file"]),
                   "--db", str(db), "--json"]
            proc = _run(cmd, env)
            if proc.returncode != 0:
                print((proc.stderr or proc.stdout).strip()[-2000:], file=sys.stderr)
                raise RuntimeError(f"import of {b['file']} failed (exit {proc.returncode})")
            try:
                rep = _parse_report(proc.stdout)
                print(f"imported       {b['file']}  events_new={rep.get('events_new')} "
                      f"objects_new={rep.get('objects_new')}  verified={rep.get('verified')}")
            except (ValueError, json.JSONDecodeError):
                print(f"imported       {b['file']}")
        vcmd = [sys.executable, "-m", "ingest", "--db", str(db), "--verify"]
        proc = _run(vcmd, env)
        tail = (proc.stdout or "").strip().splitlines()
        summary = next((line for line in tail if line.strip().startswith("contract")), "")
        print(f"verify         {summary.strip() or proc.stdout.strip()[-160:]}")
        if proc.returncode != 0:
            print((proc.stderr or "").strip()[-1000:], file=sys.stderr)
            raise RuntimeError(f"verify failed (exit {proc.returncode})")
    except RuntimeError as exc:
        print(f"apply failed: {exc}", file=sys.stderr)
        restore()
        return 1

    if stopped:
        r = _systemctl("start", service)
        if r.returncode != 0:
            print(f"import ok but could not start {service}: {r.stderr.strip()}", file=sys.stderr)
            return 1
        print(f"service        {service} restarted")
    print("done")
    return 0


# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="airgap", description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("check", help="validate the config, identity and capture; no network")
    c.add_argument("-c", "--config", required=True, help="local airgap.toml (never committed)")
    c.add_argument("--hans", metavar="DIR", help="hans capture directory (overrides [hans].capture)")
    c.add_argument("--only", choices=("jira", "hans", "github"),
                   help="check only what that run would need")
    c.set_defaults(func=cmd_check)

    r = sub.add_parser("run", help="prepare the bundles on the laptop")
    r.add_argument("-c", "--config", required=True, help="local airgap.toml (never committed)")
    r.add_argument("--hans", metavar="DIR", help="hans capture directory (overrides [hans].capture)")
    r.add_argument("--only", choices=("jira", "hans", "github"), help="run one source only")
    r.add_argument("--keys-file", help="ticket keys for --keys-only (hans-only runs)")
    r.add_argument("--label", help="name for the transfer dir (default: UTC timestamp)")
    r.add_argument("--dry-run", action="store_true", help="print the planned commands only")
    r.set_defaults(func=cmd_run)

    a = sub.add_parser("apply", help="import a transfer directory on the server")
    a.add_argument("dir", help="the airgap-<label> directory scp'd from the laptop")
    a.add_argument("--db", required=True, help="the DuckDB store to import into")
    a.add_argument("--service", default="", help="systemd --user unit to stop/start (optional)")
    a.add_argument("--verify-projects", default="", help="override MEGASPEED_TICKET_PROJECTS for --verify")
    a.add_argument("--dry-run", action="store_true", help="verify hashes and print the plan only")
    a.set_defaults(func=cmd_apply)
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
