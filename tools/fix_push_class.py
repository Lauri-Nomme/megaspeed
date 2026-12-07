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

Evidence contract (prd/101 §1):

  * the input is read-only; ``--out`` is a different path and must not exist;
  * the run prints its delta (``labels_applied``, ``sizes_measured``) and
    counts only rows whose value actually changed;
  * an empty delta prints the reasons it collected, removes the output and
    exits non-zero -- a byte-identical "correction" looks exactly like a
    successful one;
  * a partial failure writes the artifact but exits non-zero, so it cannot be
    imported by accident;
  * the written bundle is re-read and every changed row must be present, or the
    run fails and removes the artifact.

It never overwrites --out. Import the corrected bundle instead of the original.
If the original was already imported, this bundle cannot rewrite the existing
event rows (import is INSERT OR IGNORE for events); re-import into a fresh DB or
ask for a DB-update mode.
"""

from __future__ import annotations

import argparse
import json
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
from ingest.bundle import BundleError, read_bundle, write_bundle  # noqa: E402
from ingest.config import load_config  # noqa: E402
from ingest.gitclass import PushClassifier  # noqa: E402
from ingest.scrape_cli import (  # noqa: E402
    cli_provenance,
    print_provenance,
    provenance_problem,
)
from ingest.transport import HttpTransport  # noqa: E402


def _ordered(activities: list[dict]) -> list[dict]:
    """The reducer's order: createdDate, then activity id."""
    return sorted(activities, key=lambda a: (a.get("createdDate") or 0, a.get("id") or 0))


def _verify_written(
    path: Path,
    *,
    events: dict[str, str],
    revisions: dict[str, str],
    sizes: dict[str, tuple[int, int]],
) -> list[str]:
    """Re-read ``path`` and name every changed row that is not in it.

    "We wrote it" and "it contains what we measured" are two claims (prd/101
    §1). This checks the second one row by row: a label is present when the
    stored value is the one the classifier produced, a size when both totals
    are the integers that were measured.
    """
    written = read_bundle(path)
    by_event = {str(event.get("event_key")): event for event in written.events}
    by_object = {str(obj.get("object_id")): obj for obj in written.objects}
    missing: list[str] = []
    for event_key, expected in events.items():
        row = by_event.get(event_key)
        actual = ((row or {}).get("attributes") or {}).get("push_class")
        if actual != expected:
            missing.append(f"event {event_key}: push_class {actual!r} != {expected!r}")
    for object_id, expected in revisions.items():
        row = by_object.get(object_id)
        actual = ((row or {}).get("attributes") or {}).get("push_class")
        if actual != expected:
            missing.append(f"object {object_id}: push_class {actual!r} != {expected!r}")
    for object_id, (added, removed) in sizes.items():
        row = by_object.get(object_id)
        attributes = (row or {}).get("attributes") or {}
        if (attributes.get("lines_added"), attributes.get("lines_removed")) != (added, removed):
            missing.append(
                f"object {object_id}: lines {attributes.get('lines_added')!r}/"
                f"{attributes.get('lines_removed')!r} != {added}/{removed}"
            )
    return missing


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
    parser.add_argument("--json", action="store_true",
                        help="machine-readable provenance, delta and verification result")
    args = parser.parse_args()
    as_json = bool(args.json)

    # Read-only input, separate output: refuse everything before any network or
    # compute work (prd/101 §1).
    bundle_path = Path(args.bundle).expanduser().absolute()
    out = Path(args.out).expanduser().absolute()
    if out == bundle_path:
        print(f"refusing --out {out}: the input bundle is read-only", file=sys.stderr)
        return 2
    if out.exists():
        print(f"refusing to overwrite existing --out {out}", file=sys.stderr)
        return 2
    if not bundle_path.is_file():
        print(f"no bundle at {bundle_path}", file=sys.stderr)
        return 2

    cfg = load_config(args.config)
    state_dir = Path(args.state_dir).expanduser().absolute()
    # prd/101 §4: name the target (the store is named, never opened here).
    prov = cli_provenance(cfg, config_arg=args.config, state_dir=state_dir)
    problem = provenance_problem(prov)
    if problem:
        print(problem, file=sys.stderr)
        return 2
    if not as_json:
        print_provenance(prov)
        print(f"bundle in      {bundle_path}")
        print(f"bundle out     {out}")
        print()

    if not cfg.base_url:
        print("MEGASPEED_BB_BASE_URL is not set", file=sys.stderr)
        return 2
    transport = HttpTransport(
        cfg.base_url, token=cfg.auth_token, user=cfg.auth_user, password=cfg.auth_password,
    )
    client = BitbucketClient(transport, page_limit=cfg.page_limit,
                             min_interval=args.min_interval)
    # The state dir is absolute here and the classifier keeps it absolute, so a
    # relative --state-dir can never be resolved twice (prd/101 §3).
    classifier = PushClassifier.for_scrape(cfg, "bitbucket-dc", state_dir)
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
    #: rows whose stored value actually changed -- the delta (prd/101 P1).
    changed_events: dict[str, str] = {}
    changed_revisions: dict[str, str] = {}
    changed_sizes: dict[str, tuple[int, int]] = {}
    measured = 0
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
                if idx not in classes:
                    continue
                value = classes[idx]
                attributes = event.setdefault("attributes", {})
                if attributes.get("push_class") == value:
                    continue  # already correct: not a delta
                attributes["push_class"] = value
                changed_events[str(event["event_key"])] = value
            for obj in objects_by_pr.get((repo, pr_id), ()):
                idx = int((obj.get("attributes") or {}).get("push_index") or 0)
                if idx not in classes:
                    continue
                value = classes[idx]
                attributes = obj.setdefault("attributes", {})
                if attributes.get("push_class") == value:
                    continue
                attributes["push_class"] = value
                changed_revisions[str(obj["object_id"])] = value

            size = detail.get("megaspeedDiffSize") or {}
            added, removed = size.get("lines_added"), size.get("lines_removed")
            if isinstance(added, int) and isinstance(removed, int):
                measured += 1
                attributes = pr.setdefault("attributes", {})
                if (attributes.get("lines_added"), attributes.get("lines_removed")) != (added, removed):
                    attributes["lines_added"] = added
                    attributes["lines_removed"] = removed
                    changed_sizes[str(pr["object_id"])] = (added, removed)

            if index % 10 == 0 or index == len(prs):
                print(f"  {index}/{len(prs)} PRs", file=sys.stderr)
        except Exception as exc:  # one bad PR must not lose the rest
            failures.append(f"{repo}#{pr_id}: {exc}")

    labels_applied = len(changed_events) + len(changed_revisions)
    sizes_measured = measured
    sizes_changed = len(changed_sizes)
    reasons = classifier.report().get("reasons") or {}
    if not as_json:
        print(f"PRs processed: {len(prs) - len(failures)}/{len(prs)}")
        print(
            f"delta          labels_applied={labels_applied}"
            f" sizes_measured={sizes_measured}"
            f" (sizes_changed={sizes_changed})"
        )
    if not labels_applied and not sizes_changed:
        # A byte-identical bundle is worse than no bundle: importing it looks
        # exactly like a successful correction. Say why and leave nothing behind.
        detail_text = ", ".join(f"{k}={v}" for k, v in reasons.items()) or "no reasons collected"
        out.unlink(missing_ok=True)
        if as_json:
            print(json.dumps({
                "status": "empty-delta",
                "bundle": str(bundle_path),
                "out": str(out),
                "delta": {
                    "labels_applied": labels_applied,
                    "sizes_measured": sizes_measured,
                    "sizes_changed": sizes_changed,
                },
                "reasons": dict(reasons),
                "prs": len(prs),
                "meta": prov,
            }, indent=2, default=str))
        else:
            print(
                f"nothing was corrected ({detail_text}); refusing to keep {out}\n"
                f"the bundle holds {len(prs)} PR object(s), the classifier changed 0"
                f" label(s) and 0 size(s); check the git cache under"
                f" {state_dir / 'git'} and the remote URL/token, then rerun",
                file=sys.stderr,
            )
        return 3

    report = write_bundle(
        out, manifest=bundle.manifest, events=bundle.events,
        objects=bundle.objects, relations=bundle.relations,
    )
    if not as_json:
        print(f"wrote {report['path']} ({report['bytes']} bytes, {report['sha256']})")

    # prd/101 §1: re-read what we wrote and assert the changed rows are there.
    missing: list[str] = []
    try:
        missing = _verify_written(
            out,
            events=changed_events,
            revisions=changed_revisions,
            sizes=changed_sizes,
        )
    except BundleError as exc:
        missing = [f"the written bundle is not readable: {exc}"]
    if missing:
        out.unlink(missing_ok=True)
        if as_json:
            print(json.dumps({
                "status": "verification-failed",
                "bundle": str(bundle_path),
                "out": str(out),
                "delta": {
                    "labels_applied": labels_applied,
                    "sizes_measured": sizes_measured,
                    "sizes_changed": sizes_changed,
                },
                "missing": missing,
                "failures": failures,
                "meta": prov,
            }, indent=2, default=str))
        else:
            print(
                f"written bundle does not contain {len(missing)} changed row(s);"
                f" removing {out}:",
                file=sys.stderr,
            )
            for row in missing:
                print(f"  {row}", file=sys.stderr)
        return 4
    if not as_json:
        print(
            f"verified       {labels_applied} label row(s) and {sizes_changed} size row(s)"
            " re-read from the written bundle"
        )

    status = "partial" if failures else "ok"
    if as_json:
        print(json.dumps({
            "status": status,
            "bundle": str(bundle_path),
            "out": str(out),
            "bytes": report["bytes"],
            "sha256": report["sha256"],
            "delta": {
                "labels_applied": labels_applied,
                "sizes_measured": sizes_measured,
                "sizes_changed": sizes_changed,
            },
            "verified": True,
            "failures": failures,
            "meta": prov,
        }, indent=2, default=str))
    if failures:
        if not as_json:
            print("failures (the artifact was written but is incomplete):", file=sys.stderr)
            for failure in failures:
                print(f"  {failure}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
