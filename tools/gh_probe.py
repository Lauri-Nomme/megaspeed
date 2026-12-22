#!/usr/bin/env python3
"""Measure the forge API facts prd/104 depends on, without printing any content.

The probe answers, for one repository the operator names in the environment:

  * which fields the PR **list** row actually carries (the pre-filter's inputs,
    and whether `additions`/`deletions` are among them);
  * which fields the PR **detail** carries (diff size, merge, draft);
  * which **event types** the PR event stream really emits (the reviewer
    add/remove and dismissal claims live or die here);
  * whether `/pulls/{n}/commits` truncates, by comparing its length with the PR
    object's own `commits` count;
  * the review states, the review-comment shape (threading), and the CI shapes;
  * whether a conditional list request really answers `304` (the free-request
    lever);
  * the **GraphQL cost of a batched five-PR detail query** and its wall time
    (the backfill arithmetic);
  * the rate-limit ceiling the token actually has.

It prints field **names** and counts only: no bodies, no logins, no branch
names, no titles. Nothing it prints is committed — the report stays local.

    GH_TOKEN=… MEGASPEED_GH_PROBE_REPO=owner/repo python tools/gh_probe.py [--json out.json]

`gh auth token` is used when GH_TOKEN is unset.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

API = "https://api.github.com"

#: The repository root, so the probe can import the ingest package when it is run
#: from anywhere (a release checklist, a laptop, a CI shell).
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)
UA = "megaspeed-probe/1"


def _retry(fn, attempts: int = 4):
    """Transient DNS/network failures must not turn a probe into a traceback."""
    delay = 1.0
    for attempt in range(attempts):
        try:
            return fn()
        except (urllib.error.URLError, TimeoutError, OSError):
            if attempt == attempts - 1:
                raise
            time.sleep(delay)
            delay *= 2


def token() -> str:
    value = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    if value:
        return value
    try:
        return subprocess.run(["gh", "auth", "token"], capture_output=True, text=True,
                              check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        raise SystemExit("no token: set GH_TOKEN or run `gh auth login`")


class Client:
    def __init__(self, token_value: str):
        self.token = token_value
        self.calls = 0
        self.elapsed = 0.0

    def _open(self, url: str, *, method: str = "GET", body: dict | None = None,
              headers: dict | None = None):
        request = urllib.request.Request(url, method=method)
        request.add_header("Authorization", f"Bearer {self.token}")
        request.add_header("Accept", "application/vnd.github+json")
        request.add_header("User-Agent", UA)
        request.add_header("X-GitHub-Api-Version", "2022-11-28")
        for key, value in (headers or {}).items():
            request.add_header(key, value)
        payload = None
        if body is not None:
            payload = json.dumps(body).encode()
            request.data = payload
            request.add_header("Content-Type", "application/json")
        started = time.monotonic()
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                raw = response.read()
                status = response.status
                hdrs = dict(response.headers)
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            status = exc.code
            hdrs = dict(exc.headers or {})
        finally:
            self.calls += 1
            self.elapsed += time.monotonic() - started
        parsed = None
        if raw:
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                parsed = None
        return status, hdrs, parsed

    def get(self, path: str, **params):
        query = f"?{urllib.parse.urlencode(params)}" if params else ""
        return self._open(API + path + query)

    def graphql(self, query: str, variables: dict):
        return self._open(API + "/graphql", method="POST",
                          body={"query": query, "variables": variables})


def field_set(row) -> list[str]:
    if isinstance(row, dict):
        return sorted(row)
    return []


def keys_of(rows, key) -> list[str]:
    seen: set[str] = set()
    for row in rows or ():
        if isinstance(row, dict) and isinstance(row.get(key), dict):
            seen.update(row[key])
    return sorted(seen)



def _schema_probe(args) -> int:
    """Validate the ingest's detail query against the live GraphQL schema.

    A query with an unknown field fails *validation* before execution, and
    validation runs even when the PR does not exist — so one request against any
    repository is enough, and the answer does not depend on what is in it. This
    is the guard the fixture replay cannot provide: a recorded response says
    nothing about whether the query that asked for it is legal today.
    """
    import importlib

    try:
        github = importlib.import_module("ingest.github")
    except Exception as exc:  # noqa: BLE001 - a missing module is the answer
        print(f"cannot import ingest.github: {exc}", file=sys.stderr)
        return 2
    query = github.detail_query([1])
    target = (args.repo or os.environ.get("MEGASPEED_GH_PROBE_SCHEMA_REPO")
              or "octocat/Hello-World").strip().strip("/")
    owner, name = target.split("/", 1)
    report = schema_report(query, owner, name, Client(token()))
    print(json.dumps(report, indent=2)[:4000])
    return 0 if report["ok"] else 1


def schema_report(query: str, owner: str, name: str, client: "Client") -> dict:
    """Ask the live schema to validate ``query``; return the errors, if any.

    Split from the CLI so a test can drive the decision (ok / errors) with a
    stub client instead of the network.
    """
    status, _, body = client.graphql(query, {"owner": owner, "name": name})
    errors = (body or {}).get("errors") or []
    return {
        "status": status,
        "query_bytes": len(query),
        "errors": errors,
        "codes": sorted({str((e.get("extensions") or {}).get("code") or "?")
                         for e in errors}),
        "ok": not errors,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--json", help="write the full report here (local path)")
    ap.add_argument("--schema", action="store_true",
                    help="validate the ingest's GraphQL detail query against the live "
                         "schema (one request; no repository content is read)")
    ap.add_argument("--repo", help="owner/repo for --schema (default: a public one)")
    args = ap.parse_args()

    if args.schema:
        return _schema_probe(args)

    repo = (os.environ.get("MEGASPEED_GH_PROBE_REPO") or "").strip().strip("/")
    if "/" not in repo:
        raise SystemExit("set MEGASPEED_GH_PROBE_REPO=owner/repo (local env only)")
    owner, name = repo.split("/", 1)
    client = Client(token())
    report: dict = {"repo_is_set": True, "facts": {}}

    status, hdrs, limits = client.get("/rate_limit")
    core = ((limits or {}).get("resources") or {}).get("core") or {}
    gql = ((limits or {}).get("resources") or {}).get("graphql") or {}
    report["facts"]["rate_limit"] = {
        "status": status, "core_limit": core.get("limit"), "graphql_limit": gql.get("limit"),
    }

    # ---- list row ----------------------------------------------------------
    status, hdrs, page = client.get(f"/repos/{owner}/{name}/pulls", state="all",
                                    per_page=5, sort="updated", direction="desc")
    rows = (page or []) if isinstance(page, list) else []
    report["facts"]["list"] = {
        "status": status,
        "row_fields": field_set(rows[0]) if rows else [],
        "head_fields": keys_of(rows, "head"),
        "base_fields": keys_of(rows, "base"),
        "has_etag": bool(hdrs.get("ETag")),
        "link": bool(hdrs.get("Link")),
        "rows": len(rows),
    }
    etag = hdrs.get("ETag")
    if etag:
        status304, _, _ = client.get(f"/repos/{owner}/{name}/pulls", state="all",
                                     per_page=5, sort="updated", direction="desc")
        # a second identical GET cannot prove 304 (the body may be re-sent); use
        # the conditional form explicitly
        status_cond, _, _ = client._open(
            f"{API}/repos/{owner}/{name}/pulls?state=all&per_page=5&sort=updated&direction=desc",
            headers={"If-None-Match": etag},
        )
        report["facts"]["list"]["conditional_status"] = status_cond

    numbers = [row.get("number") for row in rows if isinstance(row, dict)]

    # ---- one PR in detail + its resources ----------------------------------
    if numbers:
        number = numbers[0]
        status, _, pr = client.get(f"/repos/{owner}/{name}/pulls/{number}")
        pr = pr or {}
        report["facts"]["detail"] = {
            "status": status,
            "fields": field_set(pr),
            "has_additions": "additions" in pr,
            "has_deletions": "deletions" in pr,
            "has_changed_files": "changed_files" in pr,
            "has_merged_by": "merged_by" in pr,
            "has_merge_commit_sha": "merge_commit_sha" in pr,
            "has_mergeable_state": "mergeable_state" in pr,
            "commits_declared": pr.get("commits"),
        }
        head_sha = ((pr.get("head") or {}).get("sha") or "")

        status, hdrs, commits = client.get(f"/repos/{owner}/{name}/pulls/{number}/commits",
                                           per_page=100)
        commits = commits if isinstance(commits, list) else []
        report["facts"]["commits"] = {
            "status": status, "returned": len(commits),
            "declared": pr.get("commits"),
            "paging": bool(hdrs.get("Link")),
            "row_fields": field_set(commits[0]) if commits else [],
            "commit_fields": keys_of(commits, "commit"),
        }

        status, _, reviews = client.get(f"/repos/{owner}/{name}/pulls/{number}/reviews",
                                        per_page=100)
        reviews = reviews if isinstance(reviews, list) else []
        report["facts"]["reviews"] = {
            "status": status, "count": len(reviews),
            "states": sorted({str(r.get("state")) for r in reviews if isinstance(r, dict)}),
            "fields": field_set(reviews[0]) if reviews else [],
        }

        status, _, rcomments = client.get(f"/repos/{owner}/{name}/pulls/{number}/comments",
                                          per_page=100)
        rcomments = rcomments if isinstance(rcomments, list) else []
        report["facts"]["review_comments"] = {
            "status": status, "count": len(rcomments),
            "fields": field_set(rcomments[0]) if rcomments else [],
            "has_in_reply_to": any("in_reply_to_id" in c for c in rcomments if isinstance(c, dict)),
        }

        status, _, comments = client.get(f"/repos/{owner}/{name}/issues/{number}/comments", per_page=100)
        comments = comments if isinstance(comments, list) else []
        report["facts"]["conversation_comments"] = {
            "status": status, "count": len(comments),
            "fields": field_set(comments[0]) if comments else [],
        }

        status, _, timeline = client.get(f"/repos/{owner}/{name}/issues/{number}/timeline", per_page=100)
        timeline = timeline if isinstance(timeline, list) else []
        report["facts"]["timeline"] = {
            "status": status, "count": len(timeline),
            "event_types": sorted({str(e.get("event")) for e in timeline if isinstance(e, dict)}),
            "has_review_dismissed": any(str(e.get("event")) == "review_dismissed" for e in timeline),
            "has_force_push": any("force" in str(e.get("event")) for e in timeline),
        }

        status, _, checks = client.get(f"/repos/{owner}/{name}/commits/{head_sha}/check-runs",
                                       per_page=100)
        runs = ((checks or {}).get("check_runs") or []) if isinstance(checks, dict) else []
        report["facts"]["check_runs"] = {
            "status": status, "count": len(runs),
            "fields": field_set(runs[0]) if runs else [],
            "conclusions": sorted({str(r.get("conclusion")) for r in runs if isinstance(r, dict)}),
            "statuses": sorted({str(r.get("status")) for r in runs if isinstance(r, dict)}),
        }
        status, _, statuses = client.get(f"/repos/{owner}/{name}/commits/{head_sha}/status")
        report["facts"]["commit_statuses"] = {
            "status": status,
            "state": (statuses or {}).get("state") if isinstance(statuses, dict) else None,
            "count": len(((statuses or {}).get("statuses") or []) if isinstance(statuses, dict) else []),
        }

    # ---- batched GraphQL: the backfill arithmetic --------------------------
    batch = numbers[:5]
    if batch:
        aliases = "\n".join(
            f"""    p{n}: pullRequest(number: {n}) {{
      number
      additions
      deletions
      changedFiles
      isDraft
      merged
      mergedAt
      mergeCommit {{ oid }}
      mergedBy {{ login }}
      commits(first: 100) {{ totalCount nodes {{ commit {{ oid messageHeadline committedDate author {{ user {{ login }} }} }} }} }}
      reviews(first: 100) {{ totalCount nodes {{ id state submittedAt author {{ login }} }} }}
      reviewThreads(first: 100) {{ totalCount nodes {{ id isResolved isOutdated comments(first: 100) {{ totalCount nodes {{ id body path createdAt author {{ login }} replyTo {{ id }} }} }} }} }}
      comments(first: 100) {{ totalCount nodes {{ id body createdAt author {{ login }} }} }}
    }}"""
            for n in batch
        )
        query = ("query batched {\n  repository(owner: \"%s\", name: \"%s\") {\n"
                 % (owner, name)) + aliases + "\n  }\n  rateLimit { cost remaining limit resetAt }\n}"
        started = time.monotonic()
        status, _, body = client.graphql(query, {})
        elapsed_ms = round((time.monotonic() - started) * 1000, 1)
        data = (body or {}).get("data") or {}
        rate = data.get("rateLimit") or {}
        errors = (body or {}).get("errors")
        report["facts"]["graphql_batch"] = {
            "status": status, "prs": len(batch), "ms": elapsed_ms,
            "cost": rate.get("cost"), "remaining": rate.get("remaining"),
            "limit": rate.get("limit"), "errors": errors,
            "threads_resolvable": all(
                isinstance(((data.get("repository") or {}).get(f"p{k}") or {}).get("reviewThreads"), dict)
                for k in batch
            ),
        }

    report["facts"]["requests"] = {"count": client.calls, "seconds": round(client.elapsed, 2)}
    text = json.dumps(report, indent=2, sort_keys=True)
    print(text)
    if args.json:
        with open(args.json, "w", encoding="utf-8") as stream:
            stream.write(text + "\n")
        print(f"\nwrote {args.json}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
