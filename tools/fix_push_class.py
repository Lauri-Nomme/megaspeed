#!/usr/bin/env python3
"""Correct push_class and diff size for the PRs in a scrape bundle.

Run from the megaspeed repo root, with the same BB env as the scrape:

    python fix_push_class.py \
      --bundle export/bb-20261207.tgz \
      --out export/bb-20261207-fixed.tgz \
      --state-dir bb-live-seed-20261122

It reads the bundle, re-fetches each PR's detail/commits/activities from BB,
runs the normal PushClassifier (git cache under --state-dir), and writes a new
bundle with:

  * pr_pushed event attributes.push_class
  * PRREV object attributes.push_class
  * PR object attributes.lines_added / lines_removed

It never overwrites --out. Import the corrected bundle instead of the original.
If the original was already imported, this bundle cannot rewrite the existing
event rows (import is INSERT OR IGNORE for events); re-import into a fresh DB or
ask for a DB-update mode.
"""

from __future__ import annotations

import argparse
import sys
from collections import defaultdict
from pathlib import Path

# Make `ingest` importable whether this runs from the repo root, `tools/`, or
# a copied seed directory.
for _candidate in (Path.cwd(), *Path(__file__).resolve().parents):
    if (_candidate / "ingest").is_dir():
        sys.path.insert(0, str(_candidate))
        break

from ingest.bitbucket import BitbucketClient  # noqa: E402
from ingest.bundle import read_bundle, write_bundle  # noqa: E402
from ingest.config import load_config  # noqa: E402
from ingest.gitclass import PushClassifier  # noqa: E402
from ingest.transport import HttpTransport  # noqa: E402


def _ordered(activities: list[dict]) -> list[dict]:
    """The reducer's order: createdDate, then activity id."""
    return sorted(activities, key=lambda a: (a.get("createdDate") or 0, a.get("id") or 0))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--bundle", required=True, help="input .tgz from the scrape")
    parser.add_argument("--out", required=True, help="corrected .tgz (must not exist)")
    parser.add_argument("--state-dir", default="bb-live-seed-20261122",
                        help="git cache / scrape state dir (default: %(default)s)")
    parser.add_argument("--config", default=None)
    parser.add_argument("--min-interval", type=float, default=0.2,
                        help="seconds between BB requests (default: %(default)s)")
    parser.add_argument("--limit", type=int, default=0,
                        help="only the first N PRs (debug)")
    args = parser.parse_args()

    out = Path(args.out)
    if out.exists():
        print(f"refusing to overwrite existing --out {out}", file=sys.stderr)
        return 2
    bundle_path = Path(args.bundle)
    if not bundle_path.is_file():
        print(f"no bundle at {bundle_path}", file=sys.stderr)
        return 2

    cfg = load_config(args.config)
    if not cfg.base_url:
        print("MEGASPEED_BB_BASE_URL is not set", file=sys.stderr)
        return 2
    transport = HttpTransport(
        cfg.base_url, token=cfg.auth_token, user=cfg.auth_user, password=cfg.auth_password,
    )
    client = BitbucketClient(transport, page_limit=cfg.page_limit,
                             min_interval=args.min_interval)
    classifier = PushClassifier.for_scrape(cfg, "bitbucket-dc", args.state_dir)
    if classifier is None:
        print("push classification is disabled (MEGASPEED_PUSH_CLASS)", file=sys.stderr)
        return 2

    bundle = read_bundle(bundle_path)
    prs = [o for o in bundle.objects if o.get("object_type") == "PR"]
    if args.limit:
        prs = prs[: args.limit]

    events_by_pr: dict[tuple[str, int], list[dict]] = defaultdict(list)
    for event in bundle.events:
        if event.get("activity") == "pr_pushed":
            events_by_pr[(str(event.get("repo")), int(event.get("pr_id") or 0))].append(event)

    objects_by_pr: dict[tuple[str, int], list[dict]] = defaultdict(list)
    for obj in bundle.objects:
        if obj.get("object_type") == "PRREV":
            objects_by_pr[(str(obj.get("repo")), int(obj.get("pr_id") or 0))].append(obj)

    failures: list[str] = []
    pushes = 0
    sized = 0
    for index, pr in enumerate(prs, 1):
        repo = str(pr.get("repo") or "")
        pr_id = int(pr.get("pr_id") or 0)
        if "/" not in repo or not pr_id:
            failures.append(f"{pr.get('object_id')}: bad repo/pr_id")
            continue
        project, repo_name = repo.split("/", 1)
        try:
            detail = client.pull_request(project, repo_name, pr_id)
            commits = list(client.iter_commits(project, repo_name, pr_id))
            activities = list(client.iter_activities(project, repo_name, pr_id))
            classifier.annotate(project, repo_name, detail, activities)
            classifier.annotate_diff_size(project, repo_name, detail, commits)

            # push_index is 1-based over push-shaped activities, in reducer order.
            classes: dict[int, str] = {}
            push_index = 0
            for activity in _ordered(activities):
                patch = activity.get("megaspeedPatchId") or {}
                if patch:
                    push_index += 1
                    classes[push_index] = str(patch.get("push_class") or "other")

            for event in events_by_pr.get((repo, pr_id), ()):
                idx = int((event.get("attributes") or {}).get("push_index") or 0)
                if idx in classes:
                    event.setdefault("attributes", {})["push_class"] = classes[idx]
                    pushes += 1
            for obj in objects_by_pr.get((repo, pr_id), ()):
                idx = int((obj.get("attributes") or {}).get("push_index") or 0)
                if idx in classes:
                    obj.setdefault("attributes", {})["push_class"] = classes[idx]

            size = detail.get("megaspeedDiffSize") or {}
            added, removed = size.get("lines_added"), size.get("lines_removed")
            if isinstance(added, int) and isinstance(removed, int):
                pr.setdefault("attributes", {})["lines_added"] = added
                pr["attributes"]["lines_removed"] = removed
                sized += 1

            if index % 10 == 0 or index == len(prs):
                print(f"  {index}/{len(prs)} PRs", file=sys.stderr)
        except Exception as exc:  # one bad PR must not lose the rest
            failures.append(f"{repo}#{pr_id}: {exc}")

    print(f"PRs processed: {len(prs) - len(failures)}/{len(prs)}")
    print(f"push_class applied to {pushes} event(s), diff size measured for {sized} PR(s)")
    if not pushes and not sized:
        # A byte-identical bundle is worse than no bundle: importing it looks
        # exactly like a successful correction. Say why and leave nothing behind.
        reasons = classifier.report().get("reasons") or {}
        detail_text = ", ".join(f"{k}={v}" for k, v in reasons.items()) or "no labels"
        print(
            f"nothing was corrected ({detail_text}); refusing to keep {out}\n"
            f"check the git cache under {Path(args.state_dir) / 'git'} and the "
            "remote URL/token, then rerun",
            file=sys.stderr,
        )
        out.unlink(missing_ok=True)
        return 3
    report = write_bundle(
        out, manifest=bundle.manifest, events=bundle.events,
        objects=bundle.objects, relations=bundle.relations,
    )
    print(f"wrote {report['path']} ({report['bytes']} bytes, {report['sha256']})")
    if failures:
        print("failures:", file=sys.stderr)
        for failure in failures:
            print(f"  {failure}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
