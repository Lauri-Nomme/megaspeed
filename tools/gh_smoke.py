#!/usr/bin/env python3
"""A live smoke gate for the GitHub source: real API -> bundle -> store -> verify.

A recorded fixture answers whatever the query asks; it cannot tell you that the
query is legal, that a real payload parses, or that the counters reconcile. This
runs the whole path once against a repository the operator names in the
environment, imports the bundle into a throwaway store, and asserts the facts a
release depends on:

  * the run read something (`prs_kept > 0`) and produced events (`events > 0`);
  * nothing failed (`prs_failed == 0`);
  * the counters reconcile (`seen == kept + dropped + skipped_* + failed`);
  * the query is legal (a schema error would have failed the run);
  * the bundle imports and the store passes the pseudonymisation contract.

    MEGASPEED_GH_TOKEN=$(gh auth token) \
    MEGASPEED_GH_SMOKE_REPO=owner/repo \
    MEGASPEED_TICKET_PROJECTS=PROJ \
    python tools/gh_smoke.py [--keep]

Nothing is written outside a temporary directory unless `--keep` is given, and
the repository name is never part of anything committed.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def reconcile(report: dict) -> tuple[bool, str]:
    """`seen == kept + dropped + skipped_settled + skipped_watermark + skipped_resumed + failed`.

    The identity a report must satisfy, as a function so the rule is testable
    without a network: an operator reading a report should never have to work
    out where a row went.
    """
    seen = int(report.get("prs_seen") or 0)
    parts = {
        "kept": int(report.get("prs_kept") or 0),
        "dropped": int(report.get("prs_dropped") or 0),
        "settled": int(report.get("prs_skipped_settled") or 0),
        "watermark": int(report.get("prs_skipped_watermark") or 0),
        "resumed": int(report.get("prs_skipped_resumed") or 0),
        "failed": int(report.get("prs_failed") or 0),
    }
    total = sum(parts.values())
    if seen != total:
        detail = ", ".join(f"{k}={v}" for k, v in parts.items())
        return False, f"seen={seen} != {total} ({detail})"
    return True, f"seen={seen} = " + " + ".join(f"{v}" for v in parts.values())


def checks(report: dict) -> list[tuple[str, bool, str]]:
    """Every fact the smoke gate asserts, as (name, ok, note)."""
    ok_count, note = reconcile(report)
    kept = int(report.get("prs_kept") or 0)
    events = int(report.get("events") or 0)
    failed = int(report.get("prs_failed") or 0)
    requests = int(report.get("requests") or 0)
    return [
        ("source", report.get("source") == "github", str(report.get("source"))),
        ("read something", kept > 0, f"prs_kept={kept}"),
        ("produced events", events > 0, f"events={events}"),
        ("nothing failed", failed == 0, f"prs_failed={failed}"),
        ("counters reconcile", ok_count, note),
        ("requests happened", requests > 0, f"requests={requests}"),
    ]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--repo", default=os.environ.get("MEGASPEED_GH_SMOKE_REPO", ""),
                    help="owner/repo the smoke reads (env MEGASPEED_GH_SMOKE_REPO)")
    ap.add_argument("--limit", type=int, default=200,
                    help="the scrape's --limit: it bounds the number of PR list rows "
                         "examined, not the number kept (default: %(default)s). A repo "
                         "whose newest PRs carry no key needs a larger bound")
    ap.add_argument("--since", default=os.environ.get("MEGASPEED_GH_SMOKE_SINCE", ""),
                    help="only PRs created on or after this date (bounded walk)")
    ap.add_argument("--keep", action="store_true", help="keep the temp dir and print it")
    args = ap.parse_args(argv)

    repo = (args.repo or "").strip().strip("/")
    if "/" not in repo:
        print("set --repo owner/repo or MEGASPEED_GH_SMOKE_REPO (a repository with "
              "ticket keys in its PR titles or branches)", file=sys.stderr)
        return 2
    token = os.environ.get("MEGASPEED_GH_TOKEN") or os.environ.get("GH_TOKEN") or ""
    if not token:
        print("no token: set MEGASPEED_GH_TOKEN (or GH_TOKEN)", file=sys.stderr)
        return 2
    projects = os.environ.get("MEGASPEED_TICKET_PROJECTS", "")
    if not projects:
        print("set MEGASPEED_TICKET_PROJECTS to the key prefixes the repository uses",
              file=sys.stderr)
        return 2

    work = Path(tempfile.mkdtemp(prefix="gh-smoke-"))
    env = {k: v for k, v in os.environ.items() if not k.startswith("MEGASPEED_")}
    env.update({
        "MEGASPEED_GH_TOKEN": token,
        "MEGASPEED_GH_REPOS": repo,
        "MEGASPEED_TICKET_PROJECTS": projects,
        "MEGASPEED_IDENTITY": str(work / "identity.json"),
    })
    bundle = work / "smoke.tgz"
    cmd = [sys.executable, "-m", "ingest", "scrape", "--github",
           "--repo", repo,
           "--state-dir", str(work / "state"),
           "--identity", str(work / "identity.json"),
           "--out", str(bundle), "--json"]
    if args.limit:
        cmd += ["--limit", str(args.limit)]
    if args.since:
        cmd += ["--since", args.since]
    print("run:", " ".join(cmd))
    proc = subprocess.run(cmd, cwd=str(ROOT), env=env, text=True, capture_output=True)
    if proc.returncode != 0:
        print(proc.stderr.strip()[-2000:], file=sys.stderr)
        print(f"FAIL: the scrape exited {proc.returncode}", file=sys.stderr)
        return 1
    text = proc.stdout
    start = text.find("{")
    if start < 0:
        print(f"FAIL: no JSON report\n{text[-800:]}", file=sys.stderr)
        return 1
    report = json.loads(text[start:])
    results = checks(report)
    width = max(len(name) for name, _ok, _note in results)
    failed = False
    for name, ok, note in results:
        print(f"[{'ok  ' if ok else 'FAIL'}] {name:<{width}}  {note}")
        failed = failed or not ok
    for key in ("pushes_force", "pushes_inferred", "requests_by_kind", "github"):
        if key in report:
            print(f"       {key}: {json.dumps(report[key])[:300]}")
    if failed:
        if int(report.get("prs_seen") or 0) and not int(report.get("prs_kept") or 0):
            print(f"note: {report.get('prs_seen')} row(s) examined and none kept — the "
                  "repository's newest PRs may carry no key; raise --limit or pick a "
                  "repository whose PRs name tickets", file=sys.stderr)
        print(f"\nFAIL (the state dir is {work / 'state'})", file=sys.stderr)
        if not args.keep:
            shutil.rmtree(work, ignore_errors=True)
        return 1

    # ---- import + verify ------------------------------------------------
    db = work / "smoke.duckdb"
    imp = subprocess.run(
        [sys.executable, "-m", "ingest", "import", str(bundle), "--db", str(db), "--json"],
        cwd=str(ROOT), env=env, text=True, capture_output=True,
    )
    if imp.returncode != 0:
        print((imp.stderr or imp.stdout).strip()[-1500:], file=sys.stderr)
        print("FAIL: the bundle did not import", file=sys.stderr)
        if not args.keep:
            shutil.rmtree(work, ignore_errors=True)
        return 1
    ver = subprocess.run(
        [sys.executable, "-m", "ingest", "--db", str(db), "--verify"],
        cwd=str(ROOT), env=env, text=True, capture_output=True,
    )
    line = next((l.strip() for l in (ver.stdout or "").splitlines()
                 if l.strip().startswith("contract")), "")
    print(f"[{'ok  ' if ver.returncode == 0 else 'FAIL'}] import + verify    {line}")
    if ver.returncode != 0:
        print((ver.stdout or ver.stderr)[-1200:], file=sys.stderr)
        if not args.keep:
            shutil.rmtree(work, ignore_errors=True)
        return 1
    if args.keep:
        print(f"\nkept: {work}")
    else:
        shutil.rmtree(work, ignore_errors=True)
    print("\nPASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
