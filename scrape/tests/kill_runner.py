#!/usr/bin/env python3
"""Kill a scrape at one exact write boundary, the way kill -9 would.

Round 2's interruption tests raise an exception from the transport, which is a
*clean* stop: every finally runs, every buffer flushes, and the state on disk is
one the process chose to leave. A kill is not that. It lands inside
write_bytes, between two parts of one checkpoint, or after the tgz landed but
before the state recorded it -- and nothing runs afterwards.

Subprocess + os._exit is the only honest way to reproduce that, so this script
does exactly one thing: build the fixture, patch one step, run the scrape, and
die at the chosen boundary with exit code 137. os._exit skips finally blocks,
atexit handlers and stdio flushing, which is what a SIGKILL does to the real
process.

Usage (the test module drives it):

    python kill_runner.py torn-part 2 out.tgz state_dir 40 4 2
                             ^step  ^n  ^out    ^state    ^prs ^page ^ckpt

Steps and what they leave behind:

torn-part      half of a spool part's bytes, then dead (a SIGKILL mid-write)
between-parts  the events part of one checkpoint, no objects part, then dead
after-spool    the checkpoint's rows staged, prs.json not yet written
after-prs      prs.json written, the advanced cursor not yet
after-cursor   both state files advanced (complete: false), run dies
torn-tgz       half of the final tgz's bytes, then dead
mid-page       dead between two pages of the repo walk
mid-pr         dead between a PR's activities and its commits
"""

from __future__ import annotations

import io
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve()
REPO = HERE.parent.parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from ingest import bundle as bundle_mod  # noqa: E402
from ingest.config import Config  # noqa: E402
from ingest.progress import ProgressReporter  # noqa: E402
from ingest.bitbucket import BitbucketClient  # noqa: E402
from ingest.scrape import PullRequestState, ScrapeState, scrape  # noqa: E402
from ingest.transport import FixtureTransport  # noqa: E402

T0 = 1_790_000_000_000  # epoch ms
MINUTE = 60_000
HASH = "a" * 40
ADA = {"name": "ada", "displayName": "Ada Lovelace", "type": "NORMAL"}
GRACE = {"name": "grace", "displayName": "Grace Hopper", "type": "NORMAL"}
NO_CUTOFF = 24 * 365


def record(pr_id: int) -> dict:
    """One MERGED fixture PR: opened, approved, a review comment, merged.

    Four activities and one commit per PR, so a lost or doubled row is visible
    by counting rather than by reading the report.
    """
    stamp = T0 + pr_id * MINUTE
    key = f"DEL-{pr_id}"
    sha = f"{pr_id:040d}"
    comment = {
        "id": pr_id * 100 + 3,
        "text": "zzcanary nice",
        "author": GRACE,
        "createdDate": stamp + 2 * MINUTE,
        "comments": [],
        "severity": "NORMAL",
        "anchor": {"path": "src/x.py", "line": 1, "lineType": "ADDED", "fileType": "TO"},
    }
    activities = [
        {"id": pr_id * 100 + 1, "createdDate": stamp, "action": "OPENED", "user": ADA},
        {"id": pr_id * 100 + 2, "createdDate": stamp + MINUTE, "action": "APPROVED",
         "user": GRACE},
        {"id": pr_id * 100 + 3, "createdDate": stamp + 2 * MINUTE, "action": "COMMENTED",
         "user": GRACE, "comment": comment},
        {"id": pr_id * 100 + 4, "createdDate": stamp + 3 * MINUTE, "action": "MERGED",
         "user": ADA,
         "commit": {"id": sha, "author": ADA, "committer": ADA,
                    "authorTimestamp": stamp + 3 * MINUTE,
                    "committerTimestamp": stamp + 3 * MINUTE,
                    "message": f"{key} merge the thing"}},
    ]
    return {
        "pull_request": {
            "id": pr_id,
            "version": 1,
            "title": f"{key}: thing {pr_id}",
            "description": "zzcanary description",
            "state": "MERGED",
            "open": False,
            "closed": True,
            "draft": False,
            "createdDate": stamp,
            "updatedDate": stamp + 3 * MINUTE,
            "closedDate": stamp + 3 * MINUTE,
            "fromRef": {"id": f"refs/heads/feature/{key}", "displayId": f"feature/{key}",
                        "type": "BRANCH", "latestCommit": sha},
            "toRef": {"id": "refs/heads/main", "displayId": "main", "type": "BRANCH",
                      "latestCommit": HASH},
            "author": {"user": ADA, "role": "AUTHOR", "approved": False},
            "reviewers": [{"user": GRACE, "role": "REVIEWER", "approved": True}],
            "participants": [],
            "properties": {},
        },
        "activities": activities,
        "commits": [{
            "id": sha, "displayId": sha[:7], "author": ADA,
            "authorTimestamp": stamp, "committer": ADA, "committerTimestamp": stamp,
            "message": f"{key} add the thing",
        }],
    }


def build_bundle(count: int) -> dict:
    records = [record(pr_id) for pr_id in range(1, count + 1)]
    # NEWEST first, like DC 9.4.18's order=NEWEST walk.
    records.sort(key=lambda row: row["pull_request"]["updatedDate"], reverse=True)
    return {
        "schema": "megaspeed.fixture/1",
        "projects": [{"key": "DEL", "repos": [{"slug": "huge", "pull_requests": records}]}],
    }


def make_config(root: Path, *, page_limit: int = 25) -> Config:
    return Config(
        db_path=root / "unused.duckdb",
        identity_path=root / "identity.json",
        ticket_regex=r"\b[A-Z]+-\d+\b",
        key_shape=r"^[A-Z][A-Z0-9_]{0,9}-\d{1,6}$",
        repos=[("DEL", "huge")],
        ticket_projects=("DEL",),
        page_limit=page_limit,
    )


class Counting:
    """Forwards to the fixture transport and counts the request kinds."""

    def __init__(self, bundle: dict):
        self.inner = FixtureTransport(bundle)
        self.pages = 0
        self.activities = 0

    def get(self, path: str, params: dict | None = None) -> dict:
        params = params or {}
        if path.rstrip("/").endswith("/pull-requests"):
            self.pages += 1
            if STEP == "mid-page" and self.pages == NTH:
                os._exit(137)
        if path.endswith("/activities"):
            self.activities += 1
            if STEP == "mid-pr" and self.activities == NTH:
                os._exit(137)
        return self.inner.get(path, params)


STEP = ""
NTH = 0


def install(step: str, nth: int) -> None:
    """Patch the one step the kill lands in (a no-op for the transport steps)."""
    if step == "torn-part":
        original = bundle_mod.BundleSpool._part
        calls = {"n": 0}

        def half_written(self, name, rows):
            calls["n"] += 1
            if calls["n"] != nth:
                return original(self, name, rows)
            payload = bundle_mod._jsonl(rows)
            self.directory.mkdir(parents=True, exist_ok=True)
            # A real SIGKILL truncates wherever the write stood. Cut inside the
            # middle line (never on a boundary), so the tear is a *short* file
            # that no reader can parse -- the harder of the two shapes, and the
            # one a checkpoint boundary at an arbitrary byte offset produces.
            mid = max(1, len(payload) // 2)
            end = payload.find(b"\n", mid)
            cut = (end - 5) if end > 5 else mid
            (self.directory / name).write_bytes(payload[: max(1, cut)])
            os._exit(137)

        bundle_mod.BundleSpool._part = half_written
    elif step == "between-parts":
        original = bundle_mod.BundleSpool._part
        calls = {"n": 0}

        def no_objects(self, name, rows):
            if name.endswith(f".{bundle_mod.OBJECTS}"):
                calls["n"] += 1
                if calls["n"] == nth:
                    os._exit(137)
            return original(self, name, rows)

        bundle_mod.BundleSpool._part = no_objects
    elif step == "after-spool":
        original = bundle_mod.BundleSpool.append
        calls = {"n": 0}

        def die_after(self, **kwargs):
            written = original(self, **kwargs)
            calls["n"] += 1
            if calls["n"] == nth:
                os._exit(137)
            return written

        bundle_mod.BundleSpool.append = die_after
    elif step == "after-prs":
        original_prs = PullRequestState.save
        original_state = ScrapeState.save
        calls = {"n": 0}
        seen = {"cursor": -1}

        def mark(self):
            # prs.json is saved inside a checkpoint, right after the spool and
            # right before the advanced cursor lands.
            seen["cursor"] = calls["n"]
            return original_prs(self)

        def die_after(self):
            if calls["n"] == seen["cursor"]:
                calls["n"] += 1
                os._exit(137)
            return original_state(self)

        PullRequestState.save = mark
        ScrapeState.save = die_after
    elif step == "after-cursor":
        original_state = ScrapeState.save
        calls = {"n": 0}

        def die_after(self):
            written = original_state(self)
            calls["n"] += 1
            if calls["n"] == nth:
                os._exit(137)
            return written

        ScrapeState.save = die_after
    elif step == "mid-identity":
        # Die inside the identity map's write: the file being written gets half
        # its bytes and the process is gone. Which file that is -- the map
        # itself, or a temp beside it -- is exactly what this kill tells apart.
        real_write = Path.write_text
        armed = {"spent": False}

        def dying_write(self, data, *args, **kwargs):
            if self.name.startswith("identity.json") and not armed["spent"]:
                armed["spent"] = True
                real_write(self, str(data)[: max(1, len(str(data)) // 2)], *args, **kwargs)
                os._exit(137)
            return real_write(self, data, *args, **kwargs)

        Path.write_text = dying_write
    elif step == "torn-tgz":
        original_write = bundle_mod.write_bundle

        def half_tgz(path, **kwargs):
            written = original_write(path, **kwargs)
            payload = Path(path).read_bytes()
            Path(path).write_bytes(payload[: len(payload) // 2])
            os._exit(137)
            return written

        bundle_mod.write_bundle = half_tgz
    elif step in ("mid-page", "mid-pr"):
        pass  # the transport wrapper does it
    else:
        raise SystemExit(f"unknown kill step {step!r}")


def main(argv: list[str]) -> int:
    global STEP, NTH
    if len(argv) < 8:
        raise SystemExit("usage: kill_runner.py STEP N OUT STATE_DIR PRS PAGE_LIMIT "
                         "CHECKPOINT_EVERY")
    STEP = argv[1]
    NTH = int(argv[2])
    out = Path(argv[3])
    state_dir = Path(argv[4])
    count = int(argv[5])
    page_limit = int(argv[6])
    checkpoint_every = int(argv[7])

    install(STEP, NTH)
    # The list walk's page size is a client default, not config: shrink it so a
    # kill between two pages of one repo is reachable with a small fixture. The
    # default is bound at def time, so the instance is patched, not the class.
    original_init = BitbucketClient.__init__

    def small_pages(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        self.list_page_limit = page_limit

    BitbucketClient.__init__ = small_pages
    bundle = build_bundle(count)
    scrape(
        make_config(out.parent, page_limit=page_limit),
        Counting(bundle),
        "fixture",
        out=out,
        state_dir=state_dir,
        overlap_hours=NO_CUTOFF,
        checkpoint_every=checkpoint_every,
        progress=ProgressReporter(stream=io.StringIO(), interval=0),
    )
    print("no-kill", file=sys.stderr)
    return 3


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
