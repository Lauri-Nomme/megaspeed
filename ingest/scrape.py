"""Scrape side of the airgap: source -> classify -> pseudonymise -> tgz.

This is the half that runs **next to the source** (prd/11 §1). It reads raw
Bitbucket DC payloads, reduces them to keys / pseudonyms / closed labels with
:mod:`ingest.pipeline`, and writes a transfer bundle (:mod:`ingest.bundle`).
It never opens the DuckDB store: the scraper artifact is stdlib-only, and the
pseudonymised zone is the *import* side's business.

Local state, kept **next to the output** and never inside the tgz (prd/11 §3,§5):

```
<state-dir>/
  watermark.json   # per-source event cursor + per-repo updatedDate cursor
  prs.json         # per-PR cursor: {state, updated_date, done} (settled)
  identity.json    # RAW ZONE: slug/email -> pseudonym. Back this up.
  pepper.json      # RAW ZONE: HMAC pepper for the prd/22 ref digests (0600).
                   #   Back it up: a new pepper cannot match old digests.
  git/             # RAW ZONE: shallow/partial bare repo per PROJECT/repo,
                   #   used only for the deterministic push_class (prd/16)
```

The identity map is the one irreplaceable piece of scrape-side state: losing it
breaks pseudonym continuity across incremental transfers. The git cache is
disposable -- losing it only costs a re-fetch (and an old force-pushed head
becomes unclassifiable, see :mod:`ingest.gitclass`).

A huge Bitbucket project is made affordable by four layers (prd/14):

1. **Ticket-key pre-filter on the PR list.** The list endpoint returns cheap
   summaries (``title``, ``fromRef.displayId``, ``description``, ``state``,
   ``updatedDate``); a PR that carries no target ticket key on any of them never
   costs a detail, commit or activity request. The key matcher is the ingest's
   own (:class:`ingest.pipeline.KeyFilter`), so scrape and store agree on what a
   ticket is.
2. **Per-repo ``updatedDate`` watermark** in ``watermark.json``: a PR that has
   not moved since the last run has nothing new to tell us.
3. **Settled finality** in ``prs.json``: a MERGED/DECLINED PR that was scraped
   once and has not been updated since is *done* -- it is never fetched again
   unless its ``updatedDate`` moves.
4. **NEWEST-first listing with early termination**: DC 9.4.18 sorts
   ``order=NEWEST`` by ``updatedDate`` descending, so pagination stops at the
   first full page that is entirely at/below the watermark. A huge project is
   walked back only to the cursor, not to the beginning of time.

``--full`` ignores all of the cursors and re-scrapes everything (a rebuild of
the main side's store needs that); the pre-filter still applies, because a
non-matching PR has nothing we would ever store.

The push classifier (prd/16) runs here, between the activity fetch and the
reduction: every RESCOPED activity is stamped with the deterministic
``push_class`` before :class:`ingest.pipeline.Reducer` turns it into a
``pr_pushed`` event. It needs a local shallow git cache, so it is on for live
runs only (``--no-push-class`` / ``MEGASPEED_PUSH_CLASS=0`` turns it off).

The **text classifier** (prd/16) runs in the same window, on the same PR: the
raw comment bodies and the PR description are read, projected onto the closed
vocabulary by :mod:`ingest.classify` (local Ollama on a live run, deterministic
mock for a fixture), and dropped. Only ``comment_type`` / ``thread_outcome`` on
the THREAD objects and the ``question_raised`` / ``question_answered`` events
leave the raw zone. The git cache also answers "did the diff move at this
comment's anchor?" -- the deterministic half of ``thread_outcome``.

The source can also be a **hans scrape directory** (prd/31): a read-only
capture of the same REST payloads plus a bare git mirror, produced during a
migration. :class:`ingest.hans.HansTransport` serves those paths, the mirror
answers the push/diff questions, and everything below is unchanged. Such a
capture *is* its own scope, so a PR without a ticket key is imported rather than
dropped (``HansTransport.unscoped``).

Preconditions and crash safety
------------------------------

**The source must be quiescent.** A scrape is not a snapshot transaction: it
walks a repo page by page while people keep pushing. A corpus *rebuild* (e.g.
``corpus/generate.py`` re-seeding the lab, or a restore that rewrites PR ids)
running concurrently is worse than a normal push -- it can renumber or delete
rows mid-walk, so the run may see a PR twice, miss one, or record a cursor that
never existed. Keep rebuilds and scrapes mutually exclusive: do not start a
scrape while a rebuild/restore is in flight, and do not start a rebuild while a
scrape runs. Two guards help, neither is a substitute for that discipline:

* a **quiescence check** (live runs; ``verify_quiet``) re-reads the repo's
  newest row before and after the walk. A ``updatedDate`` that moved means the
  source changed under us: the run is reported as ``source_moved`` (and the
  operator is warned), so a torn snapshot is never mistaken for a clean one.
* an **in-flight state dir lock** is *not* taken; two scrapes sharing one
  ``--state-dir`` will still race on ``watermark.json``/``prs.json``. Use one
  state dir per source and one scrape at a time.

**A crash must not cost the whole run.** The bundle rows and the cursors are
checkpointed as the walk progresses (``checkpoint_every`` PRs and at every repo
boundary, :func:`scrape`), not only at the end. A checkpoint is **incremental**:
it stages only the rows added since the last one in ``<out>.parts/`` (an
append-only spool, :class:`ingest.bundle.BundleSpool`), so its cost is
proportional to the new work rather than to the bundle so far, and the tgz is
built once when the run finishes. Order is deliberate: the in-flight marker
(``complete: false``, cursors unchanged), the identity map, the staged rows,
``prs.json``, and only then ``watermark.json`` with the advanced cursors -- the
last one is the commit marker. A run that dies leaves a readable spool plus
``complete: false``; the next run loads that checkpoint (``resumed: true``),
skips the PRs the interrupted run already checkpointed, and finishes the walk
instead of starting over.

**... and a corrupt checkpoint must not cost it either.** While a run is in
flight the state also records the **chain** it belongs to (the watermark and
per-repo cursors the original run started from, and the run ids whose
``prs.json`` entries are covered only by the spool -- :meth:`ScrapeState.chain`).
If the spool of an incomplete run cannot be read, the resume does **not** start
from the advanced cursor: it forgets exactly that chain's PR entries, rewinds
both cursors to the chain's start, says ``recovering from lost spool;
reprocessing from <ts>``, and walks the span again. A state file from a build
that recorded no chain cannot be recovered safely, so the run **aborts** with a
precise message instead of silently skipping the rows.
"""

from __future__ import annotations

import json
import os
import tempfile
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from . import bundle as bundle_mod
from . import classify, forge, gitclass, labelcache, llmtrace, pepper as pepper_mod, taxonomy
from .bitbucket import BitbucketClient, PullRequest
from .config import Config
from .pipeline import KeyFilter, Reducer, Stats, _object
from .progress import DEFAULT_INTERVAL as DEFAULT_PROGRESS_INTERVAL
from .progress import ProgressReporter
from .pseudonym import IdentityTable
from .timeutil import iso, iso_precise, to_naive_utc, utcnow
from .transport import BitbucketError

STATE_SCHEMA_VERSION = 2
#: ``watermark.json`` written by earlier versions is still readable (the per-repo
#: cursor was added in v2; a v1 file simply has no repo watermarks yet).
SUPPORTED_STATE_VERSIONS = frozenset({1, STATE_SCHEMA_VERSION})
#: "leave this field exactly as it is" for :meth:`ScrapeState.record`. A present
#: ``None`` is a *value* here: "the in-flight chain started from no cursor yet".
_KEEP = object()
PR_STATE_SCHEMA_VERSION = 1
STATE_FILE = "watermark.json"
PR_STATE_FILE = "prs.json"
IDENTITY_FILE = "identity.json"
#: The state files are the *only* record of what this scraper has read. A
#: truncated or unreadable one is not a cosmetic problem: loading it as "empty"
#: throws the cursor away and re-reads the whole source (or, worse, forgets a
#: resume chain), silently. Both readers raise this instead, before a request is
#: made, and the message names the file and the two honest ways out.
class StateError(SystemExit):
    """A state file is unreadable or from a newer build: refuse, do not guess."""


#: RAW ZONE: the per-tenant HMAC pepper for the prd/22 ref digests
#: (:mod:`ingest.pepper`). Never enters the bundle or the store.
PEPPER_FILE = pepper_mod.PEPPER_FILE
# How far back to re-emit before the watermark, so a backdated/late activity is
# not lost between transfers (prd/11 §3/§8: default 1-7 days).
DEFAULT_OVERLAP_HOURS = 72
#: Persist the bundle + cursors this often (kept PRs), plus at every repo
#: boundary. 0 disables checkpointing (the pre-crash-safety behaviour).
DEFAULT_CHECKPOINT_EVERY = 50
#: prd/104: the GitHub source label. The collector lives in :mod:`ingest.github`
#: (which imports this module), so the name lives here, not there.
GITHUB_SOURCE = "github"

# Fields the reducer needs from a PR record. DC's list rows carry them all, so a
# detail request is only made when a source returns a trimmed summary row.
# ``description`` is here on purpose (FR-2): it is a *filter* input, and a list
# projection that omits it cannot decide whether a description-only key matches.
_DETAIL_FIELDS = ("createdDate", "state", "author", "fromRef", "toRef", "properties", "description")


# --------------------------------------------------------------------------- #
# local state
# --------------------------------------------------------------------------- #
class ScrapeState:
    """Per-source watermark cursor, persisted next to the output bundle.

    Two cursors live here, with different jobs:

    * ``watermark_ts`` (per source) -- the max **event** ts emitted; it is what
      the tgz manifest carries and what import checks for monotonicity.
    * ``repos[label].updated_ts`` (per repo) -- the max **PR updatedDate** seen;
      it is the scrape-time cursor from prd/14 §2 and never moves backwards.

    Plus the crash marker: ``complete`` is ``False`` while a run is in flight
    (each checkpoint rewrites the file) and ``True`` once the final bundle is
    written. ``last_bundle_path`` points at that in-flight bundle so a later run
    can resume from it (:func:`scrape`).

    While ``complete`` is ``False`` the entry also carries the **chain**
    (``started_watermark`` / ``started_repos`` / ``started_run_ids``): what the
    current uninterrupted sequence of runs -- the original run plus every resume
    of it -- started from, and which runs contributed the rows that only live in
    the checkpoint spool. It is what lets :func:`scrape` rewind precisely when
    the spool turns out to be unreadable, instead of skipping the rows (see
    :meth:`chain`). A completed run drops it: a finished bundle has no in-flight
    rows left to lose.
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.sources: dict[str, dict] = {}
        if self.path.exists():
            try:
                payload = json.loads(self.path.read_text())
            except (json.JSONDecodeError, OSError) as exc:
                raise StateError(
                    f"[scrape] {self.path} is not readable JSON ({exc}). It holds"
                    " the watermark, the resume chain and the per-repo cursors;"
                    " starting from an empty one would skip or re-read rows"
                    " silently. Restore it from a backup, or re-scrape with"
                    " --full to rebuild the source from the beginning."
                ) from exc
            version = payload.get("schema_version")
            if version not in (None, *SUPPORTED_STATE_VERSIONS):
                raise StateError(
                    f"[scrape] {self.path} has schema_version {version!r}; this"
                    f" build reads {sorted(SUPPORTED_STATE_VERSIONS)}. A newer"
                    " state file cannot be read safely here (the cursors would be"
                    " dropped); use the build that wrote it, or re-scrape with"
                    " --full."
                )
            self.sources = dict(payload.get("sources") or {})

    def watermark(self, source: str) -> datetime | None:
        entry = self.sources.get(source) or {}
        value = entry.get("watermark_ts")
        return to_naive_utc(value) if value else None

    def runs(self, source: str) -> int:
        return int((self.sources.get(source) or {}).get("runs") or 0)

    def last_run_id(self, source: str) -> str | None:
        value = (self.sources.get(source) or {}).get("last_run_id")
        return str(value) if value else None

    def incomplete(self, source: str) -> bool:
        """Was the last run for this source interrupted (checkpointed, unfinished)?

        A state file written by an older build has no ``complete`` key at all;
        that is read as "complete" so a pre-checkpoint run is never resumed.
        """
        entry = self.sources.get(source) or {}
        return bool(entry) and entry.get("complete") is False

    def last_bundle_path(self, source: str) -> Path | None:
        entry = self.sources.get(source) or {}
        value = entry.get("last_bundle_path")
        return Path(value) if value else None

    def chain(self, source: str) -> dict | None:
        """The in-flight chain's start snapshot, or ``None`` when not recorded.

        ``{"watermark": datetime | None, "repos": {...}, "run_ids": [...]}``

        ``watermark`` is the source cursor the original run started from
        (``None``: there was none yet, i.e. a first full walk); ``repos`` is the
        per-repo cursor block at that moment; ``run_ids`` are the runs whose
        ``prs.json`` entries were written *while their rows were only in the
        spool*. ``None`` means "unknown" -- a state file from a build that did
        not record it, or a completed run -- and the caller must not guess.
        """
        entry = self.sources.get(source) or {}
        if "started_watermark" not in entry and not entry.get("started_run_ids"):
            return None
        value = entry.get("started_watermark")
        return {
            "watermark": to_naive_utc(value) if value else None,
            "repos": dict(entry.get("started_repos") or {}),
            "run_ids": [str(run) for run in (entry.get("started_run_ids") or []) if run],
        }

    def repo_entries(self, source: str) -> dict[str, dict]:
        return dict((self.sources.get(source) or {}).get("repos") or {})

    def repo_watermarks(self, source: str) -> dict[str, datetime]:
        entry = self.sources.get(source) or {}
        out: dict[str, datetime] = {}
        for label, cursor in (entry.get("repos") or {}).items():
            value = (cursor or {}).get("updated_ts")
            if value:
                out[label] = to_naive_utc(value)
        return out

    def repo_watermark(self, source: str, repo_label: str) -> datetime | None:
        return self.repo_watermarks(source).get(repo_label)

    def record(
        self,
        source: str,
        watermark: datetime | None,
        run_id: str,
        bundle: Path,
        *,
        repos: dict[str, dict] | None = None,
        complete: bool = True,
        resumed: bool = False,
        count_run: bool = True,
        ref_digest_key_id: str | None = None,
        chain: dict | None = _KEEP,
    ) -> None:
        entry = dict(self.sources.get(source) or {})
        stored = dict(entry.get("repos") or {})
        if repos is not None:
            stored = repos
        # The ref-digest key id travels with the cursor: a changed pepper makes
        # every new digest incomparable with the rows already in the store, so
        # the next run must notice (see scrape()).
        key_id = ref_digest_key_id or entry.get("ref_digest_key_id")
        self.sources[source] = {
            "watermark_ts": iso(watermark),
            # A checkpoint is not a run: only the final write counts.
            "runs": self.runs(source) + (1 if count_run else 0),
            "last_run_id": run_id,
            "last_bundle": bundle.name,
            # Absolute on purpose: a resume may be asked for a different --out.
            "last_bundle_path": str(Path(bundle).resolve()),
            # False while a run is in flight; the resume contract (see scrape()).
            "complete": bool(complete),
            "resumed": bool(resumed),
            "ref_digest_key_id": key_id,
            "updated_at": iso(utcnow()),
            "repos": stored,
        }
        target = self.sources[source]
        # The chain lives exactly as long as the run is in flight: a completed
        # run has no spool rows left to find or rewind to, so it drops it. While
        # incomplete, ``_KEEP`` leaves it alone and ``None`` removes it (the
        # interrupted chain is over: its spool is gone and its cursors are
        # rewound).
        if complete or chain is None:
            for key in ("started_watermark", "started_repos", "started_run_ids"):
                target.pop(key, None)
        elif chain is not _KEEP:
            target["started_watermark"] = iso(chain.get("watermark"))
            target["started_repos"] = dict(chain.get("repos") or {})
            target["started_run_ids"] = [
                str(run) for run in (chain.get("run_ids") or []) if run
            ]

    def save(self) -> None:
        _write_state_atomic(
            self.path,
            {
                "_comment": (
                    "Scraper-side watermark cursor. Local state, never transferred."
                ),
                "schema_version": STATE_SCHEMA_VERSION,
                "sources": self.sources,
            },
        )


class PullRequestState:
    """Per-PR scrape cursor (``prs.json``), the settled-PR set of prd/14 §3.

    ``done`` means "this PR is closed and we have everything it will ever emit":
    a MERGED/DECLINED PR that has been fully scraped. Such a PR is skipped with
    **zero** requests while it sits strictly below the repo watermark, and comes
    back as soon as its ``updatedDate`` moves.
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.sources: dict[str, dict[str, dict]] = {}
        if self.path.exists():
            try:
                payload = json.loads(self.path.read_text())
            except (json.JSONDecodeError, OSError) as exc:
                raise StateError(
                    f"[scrape] {self.path} is not readable JSON ({exc}). It is the"
                    " per-PR cursor -- which PRs were read, whether they settled"
                    " and the head a push is diffed against. Discarding it"
                    " silently re-reads (and re-emits) the whole source with no"
                    " change in the report. Restore it, or delete it and re-scrape"
                    " with --full if a full re-read is what you want."
                ) from exc
            version = payload.get("schema_version")
            if version not in (None, PR_STATE_SCHEMA_VERSION):
                raise StateError(
                    f"[scrape] {self.path} has schema_version {version!r}; this"
                    f" build writes {PR_STATE_SCHEMA_VERSION}. A newer cursor"
                    " cannot be read safely here; use the build that wrote it, or"
                    " re-scrape with --full."
                )
            self.sources = {
                str(source): dict(entries or {})
                for source, entries in (payload.get("sources") or {}).items()
            }

    def get(self, source: str, pr_key: str) -> dict | None:
        return (self.sources.get(source) or {}).get(pr_key)

    def entries(self, source: str) -> dict[str, dict]:
        return dict(self.sources.get(source) or {})

    def forget_runs(self, source: str, run_ids: set[str]) -> int:
        """Drop the entries written by ``run_ids``; return how many were dropped.

        Used by the lost-spool recovery (:func:`scrape`): an entry says "this PR
        was read", but the only copy of the rows it produced is the spool that
        turned out to be unreadable, so the PR must be read again. Entries from
        other runs -- a completed run's history -- are left untouched, which is
        what keeps the recovery proportional to the interrupted run.
        """
        doomed = set(run_ids) - {""}
        if not doomed:
            return 0
        entries = self.sources.get(source) or {}
        keys = [
            key for key, entry in entries.items()
            if str(entry.get("run_id") or "") in doomed
        ]
        for key in keys:
            del entries[key]
        return len(keys)

    def done_count(self, source: str) -> int:
        return sum(1 for entry in self.entries(source).values() if entry.get("done"))

    def record(
        self,
        source: str,
        pr_key: str,
        *,
        state: str,
        updated: datetime | None,
        done: bool,
        ticket_keys: list[str],
        run_id: str = "",
        head: str = "",
    ) -> None:
        self.sources.setdefault(source, {})[pr_key] = {
            "state": str(state or "OPEN").upper(),
            # Precise on purpose: DC's updatedDate is epoch **milliseconds**, and
            # a second-truncated cursor would read as "moved" on every run.
            "updated_date": iso_precise(updated),
            "done": bool(done),
            "ticket_keys": sorted(ticket_keys),
            # prd/104 §8.3: the head we last saw. It is the only baseline a
            # between-runs head change (and therefore a snapshot push) can be
            # diffed against; without it the first GitHub run either invented a
            # push for every PR or emitted a force push twice. Additive: a
            # source that keeps no head leaves it empty.
            "head": str(head or ""),
            # Which run wrote this entry. A resumed run skips exactly the entries
            # of the interrupted run it is resuming (see ``_unchanged``).
            "run_id": str(run_id or ""),
            "scraped_at": iso(utcnow()),
        }

    def save(self) -> None:
        _write_state_atomic(
            self.path,
            {
                "_comment": (
                    "Scraper-side per-PR cursor: settled (MERGED/DECLINED) PRs"
                    " are never re-fetched unless updatedDate moves. Local"
                    " state, never transferred."
                ),
                "schema_version": PR_STATE_SCHEMA_VERSION,
                "sources": self.sources,
            },
        )


# --------------------------------------------------------------------------- #
# reduction (source -> in-memory pseudonymised rows)
# --------------------------------------------------------------------------- #
@dataclass
class Collected:
    source: str
    as_of: datetime
    run_id: str
    events: list[dict] = field(default_factory=list)
    relations: list[tuple[str, str, str]] = field(default_factory=list)
    objects: list[dict] = field(default_factory=list)
    stats: Stats = field(default_factory=Stats)
    requests: int = 0
    requests_by_kind: dict[str, int] = field(default_factory=dict)
    keys_by_placement: dict[str, int] = field(default_factory=dict)
    ticket_regex: str = ""
    ticket_projects: tuple[str, ...] = ()
    #: Explicit ticket-key set the run was scoped to (prd/18); empty = prefixes.
    ticket_keys: tuple[str, ...] = ()
    identity: IdentityTable | None = None
    #: repo label -> the PR-updatedDate cursor after this run (None = unknown)
    repo_watermarks: dict[str, datetime | None] = field(default_factory=dict)
    #: repo label -> per-repo counters for the report / state file
    repos: dict[str, dict] = field(default_factory=dict)
    #: the push classifier that ran (None when this source needs none)
    push_classifier: gitclass.PushClassifier | None = None
    #: the prd/16 text classifier (None when text classification is off)
    text_classifier: classify.Classifier | None = None
    #: PRs whose per-PR fetch failed (404, reset, ...) and were skipped, so one
    #: bad PR can never abort the run: ``{repo, pr_id, error}`` per row.
    failures: list[dict] = field(default_factory=list)
    #: Events/objects loaded from the bundle of an interrupted run (resume).
    carried_events: list[dict] = field(default_factory=list)
    #: True when this run resumed an interrupted one (see ``scrape``).
    resumed: bool = False
    #: Repos whose newest PR moved *while* the walk was running (quiescence).
    source_moved: list[str] = field(default_factory=list)
    #: True when ``--limit`` cut the walk short. A truncated walk has not seen
    #: the whole repo, so its event watermark must not advance: the watermark
    #: means "everything before this instant is known", and the rows this run
    #: *did* read carry older events that the next run's overlap window would
    #: then drop (the same invariant as a capped Jira run, prd/72).
    truncated: bool = False
    #: prd/104: the GitHub fidelity report (push provenance, what was not read,
    #: what a timeline type meant, the request budget). Empty for other sources.
    github: dict = field(default_factory=dict)

    def counts(self) -> dict:
        stats = self.stats
        by_type: dict[str, int] = {}
        for record in self.objects:
            by_type[record["object_type"]] = by_type.get(record["object_type"], 0) + 1
        return {
            "events": len(self.events),
            "objects": len(self.objects),
            "prs": by_type.get("PR", 0),
            "commits": by_type.get("COMMIT", 0),
            "tickets": by_type.get("TICKET", 0),
            "people": by_type.get("PERSON", 0),
            "prs_seen": stats.prs_seen,
            "prs_kept": stats.prs_kept,
            "prs_dropped": stats.prs_dropped,
            "prs_failed": len(self.failures),
            "prs_settled": stats.prs_settled,
            "prs_skipped_settled": stats.prs_skipped_settled,
            "prs_skipped_watermark": stats.prs_skipped_watermark,
            "prs_skipped_resumed": stats.prs_skipped_resumed,
        }


def collect(
    cfg: Config,
    transport,
    source: str,
    limit: int | None = None,
    *,
    identity: IdentityTable | None = None,
    state: ScrapeState | None = None,
    pr_state: PullRequestState | None = None,
    full: bool = False,
    progress: ProgressReporter | None = None,
    push_classifier: gitclass.PushClassifier | None = None,
    text_classifier: classify.Classifier | None = None,
    resume_run_id: str | None = None,
    carry_events: list[dict] | None = None,
    carry_objects: list[dict] | None = None,
    checkpoint=None,
    checkpoint_every: int = 0,
    verify_quiet: bool = False,
    pepper: bytes | None = None,
) -> Collected:
    """Read the source and reduce it in memory. Nothing is written here.

    ``state`` / ``pr_state`` enable the incremental cursors; without them every
    PR that matches the filter is scraped (a plain full read). ``progress``
    emits interval-gated status lines to stderr (prd/14); nothing there can
    reach the bundle. ``push_classifier`` (prd/16) may be ``None``: a fixture
    bundle already carries its labels and needs no git cache.

    ``text_classifier`` (prd/16) reads the raw comment bodies and PR
    descriptions **before they are discarded** and hands back only closed
    labels; ``None`` disables text classification entirely (no text is read).

    Crash safety (see the module docstring):

    * ``checkpoint(collected, completed, current)`` is called every
      ``checkpoint_every`` kept PRs and at every repo boundary, so the caller can
      persist a partial bundle + cursor without waiting for the end of the run.
    * ``resume_run_id`` / ``carry_events`` / ``carry_objects`` resume an
      interrupted run: the PRs it already checkpointed (same ``run_id``, same
      ``updatedDate``) are skipped, and the rows it wrote are carried into this
      run's bundle so nothing is lost.
    * ``verify_quiet`` re-reads each repo's newest row after the walk and records
      a repo that moved under us in ``source_moved`` (the quiescence guard).

    A per-PR fetch failure (a 404 on one PR's commits, a reset that outlived the
    transport retries) is **skipped and counted** in ``failures`` -- one bad PR
    never aborts the run, and it is not recorded as done, so the next run retries
    it.
    """
    if source == "github":
        # prd/104: the same collection contract, a different read path. The
        # import is local so the Bitbucket path never pulls the GitHub client.
        from .github import collect_github

        return collect_github(
            cfg, transport, source, limit,
            identity=identity, state=state, pr_state=pr_state, full=full,
            progress=progress, push_classifier=push_classifier,
            text_classifier=text_classifier, resume_run_id=resume_run_id,
            carry_events=carry_events, carry_objects=carry_objects,
            checkpoint=checkpoint, checkpoint_every=checkpoint_every,
            verify_quiet=verify_quiet, pepper=pepper,
        )

    as_of = utcnow()
    run_id = f"{source}-{as_of.strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:6]}"
    key_filter = KeyFilter.build(
        cfg.ticket_regex, cfg.key_shape, cfg.ticket_projects, cfg.ticket_keys
    )
    ident = identity or IdentityTable(cfg.identity_path)
    # prd/31: a hans scrape ships the instance's user list. Seeding it makes the
    # pseudonyms independent of PR order -- someone who only ever commented (or
    # was mentioned) gets the same pseudonym as someone who authored a PR.
    for user in getattr(transport, "users", None) or ():
        if isinstance(user, dict) and user:
            ident.pseudonym(user)
    # prd/31: a hans scrape *is* the scope: it holds exactly the PRs that were
    # captured, so a PR with no ticket key is still imported (its PR/commit/
    # review history is real data). The filter still attaches keys where present.
    unscoped = bool(getattr(transport, "unscoped", False))
    client = BitbucketClient(
        transport,
        page_limit=cfg.page_limit,
        min_interval=0.0 if source in ("fixture", "hans") else 0.2,
    )
    reducer = Reducer(cfg, ident, key_filter, as_of, classifier=text_classifier, pepper=pepper)
    stats = Stats()
    out = Collected(
        source=source,
        as_of=as_of,
        run_id=run_id,
        stats=stats,
        ticket_regex=cfg.ticket_regex,
        ticket_projects=cfg.ticket_projects,
        ticket_keys=cfg.ticket_keys,
        push_classifier=push_classifier,
        text_classifier=text_classifier,
        resumed=bool(carry_events or carry_objects),
    )
    prefilter = getattr(cfg, "prefilter", True)

    def tick() -> None:
        """Interval-gated progress line (prd/14): a no-op most of the time."""
        if progress is None:
            return
        progress.tick(
            prs_seen=stats.prs_seen,
            prs_kept=stats.prs_kept,
            prs_skipped=(
                stats.prs_dropped + stats.prs_skipped_settled + stats.prs_skipped_watermark
            ),
            requests=client.requests,
            events=len(stats.events),
            # A bounded walk (fixture, `--limit`) knows where it is going; an
            # unbounded one does not and prints no share.
            done=stats.prs_seen,
            total=limit,
        )

    def _refresh(collected_now: Collected) -> None:
        """Refresh the row views from the in-flight accumulator.

        ``stats`` is the accumulator during the walk (``collected.events`` is
        only filled at the end), so a mid-run checkpoint must ask for a refresh
        first -- otherwise it would write an empty bundle.
        """
        collected_now.events = list(stats.events)
        collected_now.relations = list(stats.relations)
        collected_now.objects = _merge_objects(
            carry_objects or [], [*stats.objects, *_people_objects(stats, reducer)]
        )
        collected_now.carried_events = list(carry_events or [])

    stop = False
    completed: list[str] = []
    pending = 0  # kept PRs since the last checkpoint
    for project, repo in cfg.repos:
        label = f"{project}/{repo}"
        previous = None if full else (state.repo_watermark(source, label) if state else None)
        cursor = previous
        newest: datetime | None = None
        truncated = False
        early_stopped = False
        repo_seen = repo_kept = repo_settled = repo_skipped = repo_failed = 0
        # Quiescence guard, half 1: the newest row before the walk.
        opened_at = _newest_stamp(client, project, repo) if verify_quiet else None

        # NEWEST-first (DC 9.4.18 sorts by updatedDate desc), so pagination can
        # stop at the first full page that is entirely at/below the watermark.
        for page in client.iter_pull_request_pages(project, repo):
            for row in page:
                if limit is not None and stats.prs_seen >= limit:
                    truncated = True
                    stop = True
                    # A capped walk has not seen the repo (see
                    # ``Collected.truncated``): the event watermark must not move.
                    out.truncated = True
                    break
                stats.prs_seen += 1
                repo_seen += 1
                tick()
                pr = PullRequest(project, repo, dict(row))
                stamp = _updated_stamp(pr.pr)
                if stamp is not None:
                    newest = stamp if newest is None else max(newest, stamp)
                    stats.watermark = (
                        stamp if stats.watermark is None else max(stats.watermark, stamp)
                    )

                reason = _unchanged(pr, stamp, pr_state, source, previous, full, resume_run_id)
                if reason is not None:
                    repo_skipped += 1
                    if reason == "settled":
                        stats.prs_skipped_settled += 1
                        repo_settled += 1
                    elif reason == "resumed":
                        stats.prs_skipped_resumed += 1
                    else:
                        stats.prs_skipped_watermark += 1
                    continue

                # A per-PR fetch failure (a 404 on one PR's commits, a reset that
                # outlived the transport retries) skips *this* PR: one bad row
                # must never abort a two-hour walk. Nothing is recorded for it,
                # so the next run retries it (and the partial guard counts it).
                try:
                    # -- layer 1: the cheap ticket-key pre-filter --------------
                    cheap_keys = _list_keys(key_filter, pr.pr) if prefilter else []
                    detail_fetched = False
                    if prefilter and not cheap_keys and not unscoped:
                        if "description" in pr.pr:
                            stats.prs_dropped += 1
                            continue
                        # The list projection omitted ``description``. If it is
                        # otherwise a complete PR record, the only key may be in
                        # the body, so one detail request decides it (FR-2). A
                        # wholly trimmed projection is different: fetching detail
                        # for every PR would defeat the pre-filter, so its cheap
                        # fields are treated as authoritative (the detail is
                        # still fetched for every PR that *does* match).
                        if not all(
                            field in pr.pr for field in _DETAIL_FIELDS if field != "description"
                        ):
                            stats.prs_dropped += 1
                            continue
                        pr.pr = _with_detail(pr.pr, client.pull_request(project, repo, pr.id))
                        detail_fetched = True
                        cheap_keys = _list_keys(key_filter, pr.pr)
                        if not cheap_keys:
                            stats.prs_dropped += 1
                            continue

                    # -- expensive: detail (only if the list row is trimmed) ----
                    if not detail_fetched and _needs_detail(pr.pr):
                        pr.pr = _with_detail(pr.pr, client.pull_request(project, repo, pr.id))
                    pr.commits = list(client.iter_commits(project, repo, pr.id))
                    # hans only: stamp the mirror-derived base on the kept PR's
                    # record for the diff-size classifier. iter_commits already
                    # computed and cached it, so this is a dictionary lookup.
                    if push_classifier is not None and "megaspeedDiffBase" not in pr.pr:
                        base = client.diff_base(project, repo, pr.id)
                        if base:
                            pr.pr["megaspeedDiffBase"] = base
                    keys = key_filter.keys(
                        (pr.pr.get("fromRef") or {}).get("displayId"),
                        pr.pr.get("title"),
                        pr.pr.get("description"),
                        *[c.get("message") for c in pr.commits],
                    )
                    if not keys and not unscoped:
                        stats.prs_dropped += 1
                        # Nothing to store now or ever: remember it so a
                        # non-prefilter run does not pay for its commits again.
                        if pr_state is not None:
                            pr_state.record(
                                source, pr.label, state=pr.state, updated=stamp,
                                done=pr.closed, ticket_keys=[], run_id=run_id,
                            )
                        continue

                    stats.prs_kept += 1
                    repo_kept += 1
                    _note_placements(reducer.key_filter, pr, stats)
                    # activities are fetched only for PRs that survived the filter
                    pr.activities = list(client.iter_activities(project, repo, pr.id))
                    # prd/44 DES-2: the commit's CI build is a separate DC
                    # resource. One request for the head commit; a forge
                    # without the module (404) is "no CI data", never a
                    # skipped PR.
                    head_sha = (pr.pr.get("fromRef") or {}).get("latestCommit")
                    if head_sha:
                        try:
                            pr.build_statuses = [
                                {**record, "commitId": head_sha}
                                for record in client.build_statuses(head_sha)
                                if isinstance(record, dict)
                            ]
                        except BitbucketError:
                            pr.build_statuses = []
                    if push_classifier is not None:
                        # prd/16: classify the rescopes from the local git cache
                        # before the reduction turns them into pr_pushed events.
                        push_classifier.annotate(project, repo, pr.pr, pr.activities)
                        for name, value in push_classifier.counts.items():
                            stats.push_classes[name] = value
                        # ... and measure the PR's final diff size (numstat totals)
                        # from the same cache, for the analysis-side pr_size metric.
                        push_classifier.annotate_diff_size(project, repo, pr.pr, pr.commits)
                        if text_classifier is not None:
                            # ... and whether the diff moved at each comment
                            # anchor, the deterministic half of thread_outcome.
                            push_classifier.annotate_threads(
                                project, repo, pr.pr, pr.activities, pr.commits
                            )
                    tick()
                    if (source != "fixture" and text_classifier is not None
                            and progress is not None and progress.enabled
                            and stats.prs_kept <= 3):
                        progress.emit(
                            f"[scrape] {pr.label}: classifying text with {text_classifier.version}…"
                        )
                    reducer.reduce(
                        pr, keys,
                        forge.dc_activities(
                            pr, fallback=as_of, report=stats.activities_by_action
                        ),
                        stats,
                    )
                    if pr_state is not None:
                        pr_state.record(
                            source, pr.label, state=pr.state, updated=stamp,
                            done=pr.closed, ticket_keys=keys, run_id=run_id,
                        )
                        if pr.closed:
                            stats.prs_settled += 1
                except BitbucketError as exc:
                    repo_failed += 1
                    out.failures.append({"repo": label, "pr_id": pr.id, "error": str(exc)})
                    if progress is not None:
                        progress.emit(f"[scrape] skipped {pr.label}: {exc}")
                    continue

                # Checkpoint the bundle + cursors as we go (see scrape()): a crash
                # costs the PRs since the last checkpoint, not the whole run.
                if checkpoint is not None and checkpoint_every > 0:
                    pending += 1
                    if pending >= checkpoint_every:
                        pending = 0
                        _refresh(out)
                        checkpoint(out, completed, label)

            if stop:
                break
            # -- layer 4: early termination (prd/14 §4) --------------------
            # A full page strictly below the watermark means every *older* page
            # is too (DC sorts NEWEST by updatedDate desc): stop paginating.
            # Strict `<` on purpose: a page tying the watermark is ambiguous and
            # is read through, which is safer and idempotent.
            if previous is not None and len(page) >= client.list_page_limit:
                stamps = [_updated_stamp(row) for row in page]
                if all(s is not None and s < previous for s in stamps):
                    early_stopped = True
                    break

        # Quiescence guard, half 2: did the newest row move under the walk?
        if verify_quiet:
            closed_at = _newest_stamp(client, project, repo)
            if opened_at is not None and closed_at is not None and closed_at > opened_at:
                out.source_moved.append(label)
                if progress is not None:
                    progress.emit(
                        f"[scrape] warning: {label} changed during the walk"
                        f" (newest PR {iso(opened_at)} -> {iso(closed_at)});"
                        " the source was not quiescent"
                    )

        if not truncated and newest is not None:
            cursor = newest if cursor is None else max(cursor, newest)
        out.repo_watermarks[label] = cursor
        tick()
        out.repos[label] = {
            "prs_seen": repo_seen,
            "prs_kept": repo_kept,
            "prs_settled": repo_settled,
            "prs_skipped": repo_skipped,
            "prs_failed": repo_failed,
            "truncated": truncated,
            "early_stopped": early_stopped,
        }
        if stop:
            break
        completed.append(label)
        if checkpoint is not None and checkpoint_every > 0:
            pending = 0
            _refresh(out)
            checkpoint(out, completed, None)

    _refresh(out)
    out.requests = client.requests
    out.requests_by_kind = dict(sorted(client.requests_by_kind.items()))
    out.keys_by_placement = dict(sorted(stats.keys_by_placement.items()))
    out.identity = ident
    return out


def _people_objects(stats: Stats, reducer: Reducer) -> list[dict]:
    """PERSON rows for every actor seen so far (idempotent; derived, not stored)."""
    return [
        _object(
            "PERSON",
            f"PERSON:{pseudonym}",
            actor=pseudonym,
            attributes={"actor_kind": reducer.actor_kind(pseudonym)},
        )
        for pseudonym in sorted(stats.people)
    ]


def _newest_stamp(client, project: str, repo: str) -> datetime | None:
    """The repo's newest PR ``updatedDate`` (one cheap ``limit=1`` request).

    ``None`` when the probe itself fails: a guard must never be the reason a
    scrape dies.
    """
    try:
        row = client.newest_pull_request(project, repo)
    except BitbucketError:
        return None
    return _updated_stamp(row) if row else None


def _merge_objects(carried: list[dict], fresh: list[dict]) -> list[dict]:
    """Resume merge: the rows of the interrupted bundle, then this run's rows.

    This run's row wins over a carried one for a shared ``object_id`` (it is the
    newer read of the same object), so the merged set is exactly the union the
    final bundle needs.

    The de-duplication runs even without a carry-over: the reducer can emit the
    same id twice in one run (a stacked PR reports the commit its child branch
    also reports, so the two rows disagree on ``pr_id``), and the store keeps the
    **first** row it is handed for a natural key. Keeping one row per id -- first
    wins inside this run -- therefore leaves the store's contents exactly as they
    were, and it is what lets an incremental checkpoint stage each object once.
    """
    merged: dict[str, dict] = {}
    for row in fresh:
        merged.setdefault(str(row["object_id"]), row)
    if not carried:
        return list(merged.values())
    union = {str(row["object_id"]): row for row in carried}
    union.update(merged)  # this run's row wins over the carried one
    return list(union.values())


def _updated_stamp(row: dict) -> datetime | None:
    """The row's ``updatedDate`` (DC epochs are ms); ``None`` when it has none."""
    value = row.get("updatedDate") or row.get("createdDate") or 0
    return to_naive_utc(value) if value else None


def _list_keys(key_filter: KeyFilter, row: dict) -> list[str]:
    """The keys visible on the *cheap* list row (prd/14 §1).

    Title, source branch **and description** all arrive with the list page, so
    the pre-filter never needs a per-PR request to decide.
    """
    return key_filter.keys(
        (row.get("fromRef") or {}).get("displayId"),
        row.get("title"),
        row.get("description"),
    )


def _unchanged(
    pr: PullRequest,
    stamp: datetime | None,
    pr_state: PullRequestState | None,
    source: str,
    repo_watermark: datetime | None,
    full: bool,
    resume_run_id: str | None = None,
) -> str | None:
    """Why this PR needs no per-PR request, or ``None`` when it must be read.

    ``"settled"`` -- a MERGED/DECLINED PR we already scraped below the
    watermark: its history is final (prd/14 §3).

    ``"watermark"`` -- any other PR already seen below the watermark: there is
    nothing new in it (prd/14 §2).

    ``"resumed"`` -- this PR was already read and checkpointed by the run we are
    resuming (its entry carries that run's ``run_id`` and the same
    ``updatedDate``). The events live in the carried-over bundle, so paying for
    the PR again would only re-do work a crash already paid for.

    The comparisons are **strict**: ``updatedDate >= watermark`` means "needs
    processing". ``updatedDate`` ties are common, so a row exactly *at* the
    cursor is ambiguous and is re-read -- import is idempotent, so that is
    harmless, while dropping it could lose an event. The per-PR cursor catches
    the other half of the ambiguity: a PR below the watermark but newer than the
    ``updatedDate`` we recorded has moved since we read it and is fetched too.
    An untracked PR is never skipped here -- the free list filter decides.
    """
    if full or pr_state is None or stamp is None:
        return None
    entry = pr_state.get(source, pr.label)
    if resume_run_id and entry and entry.get("run_id") == resume_run_id:
        recorded = entry.get("updated_date")
        if not recorded or stamp <= to_naive_utc(recorded):
            return "resumed"
    if repo_watermark is None or stamp >= repo_watermark:
        return None
    if not entry:
        return None
    recorded = entry.get("updated_date")
    if recorded and stamp > to_naive_utc(recorded):
        return None
    return "settled" if (pr.closed and entry.get("done")) else "watermark"


def _needs_detail(row: dict) -> bool:
    """Does the list row lack something the reduction reads?

    DC 9.x's PR list returns full PR records, so this is normally ``False`` and a
    matching PR costs three requests (commits, activities, detail only if the
    summary was trimmed). The check keeps the scrape correct against a source
    that returns a leaner summary without making every run pay for it.
    """
    return any(field_name not in row for field_name in _DETAIL_FIELDS)


def _with_detail(row: dict, detail: dict) -> dict:
    """Merge a detail fetch *under* the list row (the summary stays authoritative).

    Empty values from the summary never overwrite a real value from the detail
    record: a list projection that carries ``properties: {}`` must not hide the
    merge commit the detail endpoint returned.
    """
    merged = dict(detail)
    for key, value in row.items():
        if value not in (None, "", [], {}):
            merged[key] = value
        else:
            merged.setdefault(key, value)
    return merged


def _note_placements(key_filter: KeyFilter, pr: PullRequest, stats: Stats) -> None:
    placements = {
        "branch": (pr.pr.get("fromRef") or {}).get("displayId") or "",
        "title": pr.pr.get("title") or "",
        "description": pr.pr.get("description") or "",
        "commit": "\n".join(c.get("message") or "" for c in pr.commits),
    }
    for name, text in placements.items():
        if key_filter.keys(text):
            stats.keys_by_placement[name] = stats.keys_by_placement.get(name, 0) + 1


# --------------------------------------------------------------------------- #
# scrape (reduction -> tgz)
# --------------------------------------------------------------------------- #
def _write_state_atomic(path: Path, payload: dict) -> None:
    """Write a state file atomically (temp in the same dir + ``os.replace``).

    ``prs.json`` carries the per-PR cursor *and* the head baseline a push is
    diffed against: a truncated file would forget every entry, and a *reader*
    cannot tell "no cursor yet" from "the cursor was lost". The write is atomic
    (a reader sees the previous file or the new one, never half of either), and
    a torn file is refused by :class:`PullRequestState` instead of silently
    loading as empty (prd/104 phase-0 review F13, phase-1 review F8).

    The temp name carries the pid: with a fixed name, two runs that share a state
    dir (which :class:`StateLock` refuses, but a killed run's stale lock must not
    be a second gate) race on the same temp file and the loser's ``os.replace``
    raises ``FileNotFoundError`` -- a traceback, mid-checkpoint.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, path)


def default_state_dir(out: Path) -> Path:
    """``export/del.tgz`` -> ``export/del.state/`` (state stays next to output)."""
    out = Path(out)
    return out.parent / f"{out.stem}.state"


class StateLock:
    """One scrape per state dir (or a clear refusal naming the holder).

    Four files under a state dir are rewritten by a run -- ``watermark.json``,
    ``prs.json``, ``identity.json`` and the checkpoint spool -- and none of them
    is a transaction across the others. Two runs sharing a dir therefore race:
    one overwrites the other's cursors, the loser's checkpoint can die halfway,
    and the survivor's state need not describe its own bundle. (History: the
    shared ``prs.json.tmp`` made the loser die with a bare ``FileNotFoundError``.)

    The lock is a pid file. A **live** holder is refused with a message that
    names it; a file whose process is gone (``kill -9``, a crash, a reboot) is
    taken over, because crash-resume is a promised feature and a stale lock must
    never be the thing that stops it.
    """

    FILE = "scrape.lock"

    def __init__(self, state_dir: str | Path):
        self.directory = Path(state_dir)
        self.path = self.directory / self.FILE
        self.held = False

    @staticmethod
    def _alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except (PermissionError, OSError):
            # A pid we may not signal is somebody's process: treat it as live.
            return True
        return True

    def _holder(self) -> int | None:
        try:
            return int((self.path.read_text().split() or ["0"])[0])
        except (OSError, ValueError):
            return None

    def acquire(self) -> "StateLock":
        self.directory.mkdir(parents=True, exist_ok=True)
        for _ in range(2):
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                holder = self._holder()
                if holder and self._alive(holder):
                    raise SystemExit(
                        f"[scrape] another scrape is running on {self.directory}"
                        f" (pid {holder}). Two runs must not share a state dir:"
                        " they overwrite each other's cursors. Wait for it, or"
                        f" remove {self.path} if that process is gone."
                    )
                # Stale (a killed run) or our own: take it over.
                try:
                    self.path.unlink()
                except FileNotFoundError:
                    pass
                continue
            with os.fdopen(fd, "w") as handle:
                handle.write(f"{os.getpid()}\n")
            self.held = True
            return self
        raise SystemExit(
            f"[scrape] could not take the state lock {self.path}: another run"
            " keeps recreating it. One state dir, one scrape."
        )

    def release(self) -> None:
        if not self.held:
            return
        self.held = False
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass

    def __enter__(self) -> "StateLock":
        return self.acquire()

    def __exit__(self, *_exc) -> None:
        self.release()


def build_manifest(collected: Collected, *, previous: datetime | None, watermark: datetime | None,
                   overlap_hours: int, full: bool, events_emitted: int,
                   checkpoint: bool = False, ref_digest_key_id: str | None = None) -> dict:
    """The bundle's manifest: provenance + counts, and nothing raw (prd/11 §2)."""
    counts = collected.counts()
    counts["events"] = events_emitted
    repos = sorted({
        str(e["repo"])
        for e in [*collected.carried_events, *collected.events]
        if e.get("repo")
    })
    return {
        "schema_version": bundle_mod.SCHEMA_VERSION,
        "generator": {"name": "megaspeed-scrape", "version": _version()},
        "created_at": iso(collected.as_of),
        "source": collected.source,
        "sources": [collected.source],
        "classifier_version": taxonomy.CLASSIFIER_VERSION,
        "ticket_projects": list(collected.ticket_projects),
        "ticket_keys": list(collected.ticket_keys),
        "ticket_regex": collected.ticket_regex,
        "projects": sorted({repo.partition("/")[0] for repo in repos}),
        "repos": repos,
        "watermark_ts": iso(watermark),
        "watermarks": {collected.source: iso(watermark)},
        "previous_watermark_ts": iso(previous),
        "overlap_hours": overlap_hours,
        "full": bool(full),
        "counts": counts,
        # prd/22 + SEC-1: *which* per-tenant pepper produced this bundle's ref
        # digests. A non-reversible label (never the key): two bundles with the
        # same id produce comparable digests, and a changed id means the store's
        # older ref rows can no longer be matched.
        "ref_digest_key_id": ref_digest_key_id,
        "text_classifier": (
            collected.text_classifier.report()
            if collected.text_classifier is not None
            else {"enabled": False}
        ),
        "run": {
            "run_id": collected.run_id,
            "as_of": iso_precise(collected.as_of),
            "source": collected.source,
            "classifier_version": taxonomy.CLASSIFIER_VERSION,
            "prs_seen": collected.stats.prs_seen,
            "prs_kept": collected.stats.prs_kept,
            "prs_dropped": collected.stats.prs_dropped,
            "prs_failed": len(collected.failures),
            "prs_settled": collected.stats.prs_settled,
            "prs_skipped_settled": collected.stats.prs_skipped_settled,
            "prs_skipped_watermark": collected.stats.prs_skipped_watermark,
            "prs_skipped_resumed": collected.stats.prs_skipped_resumed,
            # prd/104 §8.9: how many pushes this run saw with no review dismissal
            # beside them, and the verdict that follows. ``None`` for a source
            # that does not report it (a store then reads "not measured").
            "pushes_without_dismissal": (
                collected.github.get("pushes_without_dismissal")
                if getattr(collected, "github", None) else None
            ),
            "dismissal_setting_unknown": (
                collected.github.get("dismissal_setting_unknown")
                if getattr(collected, "github", None) else None
            ),
            # Provenance for the crash-safety machinery: this tgz is an
            # in-flight checkpoint, and/or continues an interrupted run.
            "checkpoint": bool(checkpoint),
            "resumed": bool(collected.resumed),
            "source_moved": list(collected.source_moved),
            "early_stopped": sorted(
                label for label, info in collected.repos.items() if info.get("early_stopped")
            ),
        },
        "requests": collected.requests,
        "requests_by_kind": dict(collected.requests_by_kind),
        "keys_by_placement": collected.keys_by_placement,
        "activities_by_kind": dict(sorted(collected.stats.activities_by_kind.items())),
        # prd/104: the fidelity split and the budget. Empty for a DC run.
        **(
            {
                "pushes_force": collected.github.get("pushes_force", 0),
                "pushes_inferred": collected.github.get("pushes_inferred", 0),
                "pushes_old_inferred": collected.github.get("pushes_old_inferred", 0),
                "pushes_unobserved_h": collected.github.get("pushes_unobserved_h", 0),
                "not_read": collected.github.get("not_read", {}),
                "not_mapped": collected.github.get("not_mapped", {}),
                "dismissal_setting_unknown": collected.github.get(
                    "dismissal_setting_unknown", False
                ),
                # The PRD promises the report says how many *open* PRs a
                # `--since` bound skipped (a closed one is history).
                "since_skipped": collected.github.get("since_skipped", 0),
                "since_skipped_open": collected.github.get("since_skipped_open", 0),
                "pushes_old_inferred": collected.github.get("pushes_old_inferred", 0),
                "team_requests": collected.github.get("team_requests", 0),
                "dismissals_out_of_window": collected.github.get(
                    "dismissals_out_of_window", 0
                ),
                "truncated_connections": collected.github.get("truncated_connections", {}),
                "github": collected.github,
            }
            if getattr(collected, "github", None)
            else {}
        ),
        # The source's own vocabulary, before the adapter (prd/104 review F6).
        "activities_by_action": dict(sorted(collected.stats.activities_by_action.items())),
    }


def _version() -> str:
    from . import __version__

    return __version__


#: A run that *lists* fewer than this share of the previous run's PRs is
#: suspicious (the bundle would be silently partial), unless it legitimately
#: stopped early at the watermark or was capped with ``--n``.
PARTIAL_RATIO = 0.5
#: ... and only once the previous run was big enough for a ratio to mean
#: anything: a 3-PR repo shrinking to 2 is not news.
PARTIAL_MIN_BASELINE = 20


def partial_report(collected: Collected, prior_repos: dict[str, dict]) -> dict:
    """Is this bundle implausibly small compared to the previous run?

    The failure this guards against is the worst kind: a run that saw a handful
    of PRs (a half-restored source, a repo whose listing silently ended, a
    broken filter) still wrote a *valid* bundle, reported success and exited 0.
    The next incremental run then treated that tiny snapshot as the new baseline
    and the gap was invisible.

    The baseline is the previous run's per-repo counters in ``watermark.json``.
    A legitimately smaller run is excluded on purpose: one that stopped at the
    watermark (``early_stopped``) or was capped by ``--n`` (``truncated``) *must*
    see fewer rows. A run whose PRs were all skipped as settled is explained by
    ``prs_skipped``, not by a shrinking source.

    The caller decides what to do with it (:mod:`ingest.scrape_cli` warns and
    exits non-zero unless ``--allow-partial``/``--force``).
    """
    reasons: list[dict] = []
    for label, info in sorted(collected.repos.items()):
        if info.get("early_stopped") or info.get("truncated"):
            continue
        prior = prior_repos.get(label) or {}
        seen = int(info.get("prs_seen") or 0)
        kept = int(info.get("prs_kept") or 0)
        skipped = int(info.get("prs_skipped") or 0)
        prior_seen = int(prior.get("prs_seen") or 0)
        prior_kept = int(prior.get("prs_kept") or 0)
        if prior_seen >= PARTIAL_MIN_BASELINE and seen < prior_seen * PARTIAL_RATIO:
            reasons.append({
                "repo": label,
                "reason": "too few PRs listed",
                "detail": f"saw {seen} PR(s); the previous run saw {prior_seen}",
            })
        elif (
            prior_kept >= PARTIAL_MIN_BASELINE
            and kept == 0
            and seen > 0
            and skipped == 0
        ):
            reasons.append({
                "repo": label,
                "reason": "no PR kept",
                "detail": (
                    f"kept 0 of {seen} PR(s); the previous run kept {prior_kept}"
                    " (ticket filter or source?)"
                ),
            })
    return {
        # ``prs_failed`` is the (prd/104 phase-1 review F2) half of "partial": a
        # PR that could not be read at all. Its per-PR cursor was not written and
        # its repo's watermark did not move, so the *next* run re-reads it — but
        # this run must not report success.
        "suspicious": bool(reasons) or bool(collected.failures),
        "reasons": reasons,
        "failures": list(collected.failures),
        "prs_failed": len(collected.failures),
        "baseline": {
            label: {"prs_seen": int(entry.get("prs_seen") or 0),
                    "prs_kept": int(entry.get("prs_kept") or 0)}
            for label, entry in sorted(prior_repos.items())
        },
    }


def _watermark(previous: datetime | None, emitted: datetime | None,
               collected: Collected) -> datetime | None:
    """The source watermark to persist: never backwards, never past a capped walk.

    ``--limit`` makes a run that read *part* of the source. The watermark says
    "everything before this instant is known", so a capped run must leave it
    exactly where it was: the PRs it did read carry events older than the newest
    one it saw, and the next run's overlap window would drop those for good.
    This is the rule a capped Jira run follows (prd/72), and it mirrors the
    per-repo cursor, which a truncated GitHub walk already refuses to advance.
    """
    if collected.truncated:
        return previous
    return max((w for w in (previous, emitted) if w is not None), default=None)


def _merge_events(carried: list[dict], fresh: list[dict]) -> list[dict]:
    """Resume merge: the interrupted run's events, then this run's.

    This run's row wins for a shared ``event_key`` (identical content in
    practice); the union is what the final bundle must carry, because the
    checkpointed bundle was never imported. One row per key -- also the shape an
    incremental checkpoint needs to stage each event exactly once.
    """
    merged = {str(event["event_key"]): event for event in carried}
    merged.update({str(event["event_key"]): event for event in fresh})
    return list(merged.values())


def _read_checkpoint(
    path: Path, source: str, run_ids: set[str]
) -> tuple[bundle_mod.Bundle | None, str]:
    """Read the in-flight checkpoint an interrupted run left at ``path``.

    ``run_ids`` are the runs whose rows may legitimately be in the artifact: the
    interrupted run, plus the rest of its chain (a checkpoint's marker names the
    new run before its first row is staged). Returns ``(bundle, "")`` for a
    readable checkpoint of one of them for ``source``, or ``(None, reason)`` --
    the caller then decides whether to rewind (see :func:`scrape`). What is
    refused on purpose:

    * no artifact at all (the spool was deleted, or the machine never wrote it);
    * an unreadable/torn spool (:class:`ingest.bundle.BundleError`);
    * an artifact that belongs to another source;
    * an artifact written by **another run**. ``inflight_path`` falls back to
      ``<out>`` itself, and for a run that died before its own tgz landed that
      file is the *previous* run's finished bundle: carrying its rows would
      resurrect rows the store already has and -- far worse -- let this run's
      ``prs.json`` entries keep their coverage although their rows are gone.
      ``run.run_id`` is the honest test, and unlike a "is it a checkpoint?" flag
      it also accepts the one good case: a run that wrote its final tgz and then
      died before committing the state.
    """
    try:
        if bundle_mod.inflight_path(path) is None:
            return None, f"no checkpoint at {path}"
        carried = bundle_mod.read_inflight(path)
    except bundle_mod.BundleError as exc:
        return None, str(exc)
    if carried.source != source:
        return None, f"it holds source {carried.source!r}, not {source!r}"
    recorded = str((carried.manifest.get("run") or {}).get("run_id") or "")
    if not recorded or recorded not in run_ids:
        known = ", ".join(sorted(run_ids)) or "(unknown)"
        return None, (
            f"it belongs to run {recorded or '(unknown)'}, not to the interrupted"
            f" run(s) {known}"
        )
    return carried, ""


def _quarantine_spool(directory: Path) -> Path | None:
    """Move an unreadable spool aside instead of deleting it, and say where.

    A spool the resume could not read is the *only* copy of rows a checkpoint
    already claimed (``prs.json`` + an advanced cursor). It is worthless to this
    run -- which reprocesses the span from the chain's start -- but it is the
    evidence an operator needs, so it is kept under a timestamped name rather
    than removed. Renaming (not copying) also keeps it out of the new bundle's
    staging directory.
    """
    if not directory.is_dir():
        return None
    stamp = utcnow().strftime("%Y%m%dT%H%M%SZ")
    aside = directory.with_name(f"{directory.name}.lost-{stamp}")
    suffix = 1
    while aside.exists():
        suffix += 1
        aside = directory.with_name(f"{directory.name}.lost-{stamp}-{suffix}")
    # A rename can fail on a read-only mount; refusing the run is better than
    # silently deleting the rows, so the error propagates.
    directory.rename(aside)
    return aside


def _write_bundle_atomic(
    path: Path,
    *,
    manifest: dict,
    events: list[dict],
    objects: list[dict],
    relations: list[tuple[str, str, str]],
) -> dict:
    """Write the tgz through a temp file + rename.

    A checkpoint runs after every N PRs, so a kill *during* a write must not
    leave a truncated tgz where the resume expects a readable one: the old file
    (or nothing) stays until the new one is complete.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    # A killed run leaves its temp beside the target: the os.replace never ran,
    # so those bytes are neither the old artifact nor the new one, and nothing
    # else ever removes them. Sweep this target's strays only -- a state dir has
    # one writer (StateLock), so a sibling here is a dead run's, and the export
    # directory is the one an operator ships.
    for stale in path.parent.glob(f".{path.name}.*.part"):
        stale.unlink(missing_ok=True)
    handle, temp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".part")
    os.close(handle)
    temp = Path(temp_name)
    try:
        written = bundle_mod.write_bundle(
            temp, manifest=manifest, events=events, objects=objects, relations=relations
        )
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)
    written["path"] = str(path)
    return written


def scrape(
    cfg: Config,
    transport,
    source: str,
    *,
    out: str | Path,
    state_dir: str | Path | None = None,
    limit: int | None = None,
    overlap_hours: int = DEFAULT_OVERLAP_HOURS,
    full: bool = False,
    identity_path: str | Path | None = None,
    progress: ProgressReporter | None = None,
    push_classifier: gitclass.PushClassifier | None = None,
    text_classifier: classify.Classifier | None = None,
    classify_cache: str | Path | None = None,
    use_classify_cache: bool = True,
    checkpoint_every: int = DEFAULT_CHECKPOINT_EVERY,
    verify_quiet: bool | None = None,
) -> dict:
    """Scrape one source into ``out`` (a tgz) and update local state.

    ``full`` ignores the watermark and the settled-PR set and re-emits
    everything; otherwise only events newer than ``watermark - overlap_hours``
    are emitted (the overlap keeps backdated activities from being lost). The
    new watermark never moves backwards.

    ``progress`` defaults to an stderr reporter every
    :data:`ingest.progress.DEFAULT_INTERVAL` seconds; pass
    ``ProgressReporter(interval=0)`` to silence it. It never writes to stdout or
    into the bundle -- the tgz contract is unaffected.

    ``push_classifier`` defaults to the one the config/source imply (a live run
    gets a local shallow git cache under ``<state-dir>/git/``, prd/16); pass one
    explicitly to point it somewhere else, or ``None`` after disabling
    ``cfg.push_class``.

    ``text_classifier`` is the local-LLM classifier (prd/16) that labels
    comment bodies and PR descriptions before they are discarded. It defaults to
    what the config/source imply: the deterministic mock for ``--fixture``, the
    local Ollama box for a live run, ``None`` when ``cfg.text_classify`` is off.
    Raw text never crosses into the bundle -- only the labels do.

    ``classify_cache`` is the digest-keyed label cache (prd/74) shared with
    ``ingest relabel``: a text that was already labelled by the same model /
    think flag / classifier version is served from it without a request, and the
    hit is still traced. It defaults to ``<state-dir>/classify-cache.jsonl`` and
    is used only for a real backend on a non-fixture source;
    ``use_classify_cache=False`` disables both the read and the write. The file
    holds labels and a text digest, never prose.

    **Crash safety.** The identity map, the rows added since the last checkpoint
    and both cursors are checkpointed every ``checkpoint_every`` kept PRs and at
    every repo boundary (``0`` disables, giving the old end-of-run-only
    behaviour). A checkpoint stages only the **delta** in ``<out>.parts/`` and
    the tgz is written once at the end, so checkpoints stay cheap however large
    the bundle grows (:class:`ingest.bundle.BundleSpool`). The write order is
    in-flight marker -> identity -> staged rows -> ``prs.json`` ->
    ``watermark.json``, and ``watermark.json`` is the commit marker
    (``complete: false`` until the final bundle lands). If the run dies, the next
    call with the same ``--state-dir`` resumes: it reads the checkpointed rows
    back, carries them into the new bundle, and skips the PRs the interrupted run
    already read (matched by ``run_id`` + ``updatedDate``). The report says so
    via ``resumed``.

    An interrupted run whose spool is missing or unreadable is never resumed from
    its advanced cursor (that would skip every row it checkpointed): the run
    forgets that chain's ``prs.json`` entries, rewinds the source and per-repo
    cursors to the ``started_watermark`` the chain recorded, reports
    ``recovering from lost spool; reprocessing from <ts>``, and walks the span
    again. When the state cannot say where the chain started (a file written by
    an older build), the run aborts with a message naming the spool and the state
    dir rather than guessing. The unreadable spool is moved aside, never deleted.
    ``--full`` ignores the cursors entirely, so it re-reads every PR; it says so
    instead of silently dropping the spool.

    **Quiescence.** ``verify_quiet`` (default: on for a live source, off for a
    fixture) re-reads each repo's newest PR before and after the walk; a repo
    that moved is listed in ``source_moved`` and warned about, so a corpus
    rebuild that raced the scrape is visible instead of silent. It costs one
    ``limit=1`` request per repo. It cannot make a scrape transactional -- see
    the module docstring for the precondition.
    """
    out = Path(out).expanduser()
    state_dir = Path(state_dir).expanduser() if state_dir else default_state_dir(out)
    state = ScrapeState(state_dir / STATE_FILE)
    pr_state = PullRequestState(state_dir / PR_STATE_FILE)
    ident_path = Path(identity_path).expanduser() if identity_path else state_dir / IDENTITY_FILE
    reporter = progress if progress is not None else ProgressReporter(
        interval=DEFAULT_PROGRESS_INTERVAL
    )
    # SEC-1: the per-tenant ref-digest pepper lives in the raw zone (the state
    # dir), never in the bundle. Loading it creates it on first use (0600).
    pepper_path = state_dir / PEPPER_FILE
    pepper = pepper_mod.load_pepper(pepper_path)
    ref_digest_key_id = pepper_mod.key_id(pepper)
    prior_key_id = (state.sources.get(source) or {}).get("ref_digest_key_id")
    if prior_key_id and prior_key_id != ref_digest_key_id:
        raise SystemExit(
            f"ref-digest pepper changed under {state_dir} (was {prior_key_id}, now"
            f" {ref_digest_key_id}): the new digests cannot be matched against the"
            " rows already in the store, so the stack DAG would silently split."
            " Restore the original pepper.json, or re-scrape with --full and"
            " re-import into a fresh store."
        )
    if not prior_key_id and state.watermark(source) is not None:
        reporter.emit(
            f"[scrape] warning: {state_dir} has no recorded ref-digest key id:"
            " refs scraped before this build were unkeyed (16 hex) and will not"
            " match this run's digests -- re-scrape with --full to re-key them"
        )
    classifier = (
        push_classifier
        if push_classifier is not None
        else (
            None
            if source == "github"
            else gitclass.PushClassifier.for_scrape(cfg, source, state_dir)
        )
    )
    text = (
        text_classifier
        if text_classifier is not None
        else classify.for_scrape(cfg, source)
    )
    # prd/74: a digest-keyed label cache makes a re-scrape (or an incremental run
    # that re-reads a changed PR) free for texts whose label cannot have changed.
    # It is shared with the relabel, carries no prose, and is keyed by the inner
    # classifier's model / think flag / version, so a changed model is a miss
    # rather than a silent mix. A mock or fixture run never uses it: the
    # deterministic labels are not worth a file, and fixture tests pin no state.
    cache_path: Path | None = None
    label_cache: labelcache.LabelCache | None = None
    if (
        use_classify_cache
        and text is not None
        and getattr(text, "backend", "mock") != "mock"
        and source != "fixture"
    ):
        cache_path = (
            Path(classify_cache).expanduser()
            if classify_cache
            else state_dir / labelcache.CACHE_FILE
        )
        label_cache = labelcache.LabelCache(
            cache_path,
            model=getattr(text, "model", None) or "",
            think=bool(getattr(text, "think", False)),
            version=text.version,
        )
        text = labelcache.CachedClassifier(text, label_cache)
    if reporter.enabled and source != "fixture":
        # Say what is about to happen *before* the first request: a text
        # classifier's first batch can take minutes on a CPU-only box, and the
        # interval tick does not fire until the first PR completes. Fixture runs
        # stay silent (their tests pin an empty stderr; they finish instantly).
        # The scope is the *source's*: a GitHub run reads ``cfg.gh_repos``, and
        # printing the DC list there named repos the run never touched.
        if source == GITHUB_SOURCE:
            scope = [f"{owner}/{repo}" for owner, repo in cfg.gh_repos]
            bounds = []
            if cfg.gh_since:
                bounds.append(f"since {cfg.gh_since}")
            if limit is not None:
                bounds.append(f"limit {limit}")
            repos_label = ", ".join(scope) or "—"
            if bounds:
                repos_label += f" ({', '.join(bounds)})"
        else:
            repos_label = ", ".join(f"{project}/{repo}" for project, repo in cfg.repos) or "—"
        key_scope = (
            f" · key-scoped ({len(cfg.ticket_keys)} key(s))"
            if cfg.ticket_keys and not getattr(transport, "unscoped", False) else ""
        )
        if text is None:
            text_label = "text off"
        else:
            model = getattr(text, "model", "") or text.version
            workers = getattr(text, "workers", 1)
            url = getattr(text, "url", "")
            text_label = (
                f"text {text.backend}:{model}{('@' + url) if url else ''} ({workers}w)"
            )
        trace_label = ""
        if text is not None and source != "fixture" and getattr(cfg, "classify_trace", True):
            trace_label = f" · trace {state_dir / llmtrace.TRACE_FILE}"
        cache_label = f" · cache {cache_path}" if cache_path is not None else ""
        reporter.emit(
            f"[scrape] {source} · {repos_label} · writing {out}"
            f"{key_scope} · {text_label}{trace_label}{cache_label}"
        )
        if text is not None:
            labeled = {"n": 0}

            def _text_progress(done: int, total: int) -> None:
                labeled["n"] += 1
                if labeled["n"] == 1 or labeled["n"] % 10 == 0:
                    reporter.emit(
                        f"[scrape] text labels: {labeled['n']} classified"
                        f" · {text.version} ({done}/{total} in this batch)"
                    )

            text.on_progress = _text_progress

            def _text_failed(exc: Exception) -> None:
                fallback = getattr(getattr(text, "fallback", None), "version", "mock")
                reporter.emit(
                    f"[scrape] text classifier failed: {exc} — falling back to"
                    f" {fallback} (later failures are silent)"
                )

            text.on_fallback = _text_failed
    quiet_check = (source not in ("fixture", "hans")) if verify_quiet is None else bool(verify_quiet)
    # Crash safety is incremental (see ``checkpoint``): the in-flight rows are
    # staged in ``<out>.parts/`` and the tgz is written once, at the end.
    spool_path = bundle_mod.spool_dir(out)

    # -- resume, or recover from, an interrupted run ------------------------
    # Module docstring "crash safety". A checkpoint advances the cursor and
    # writes ``complete: false`` while the rows it describes live *only* in the
    # spool, so the resume has to find those rows. "The spool cannot be read" is
    # never a reason to start from the advanced cursor: the PRs would be skipped
    # as seen (``prs.json``) and their events would never be emitted again --
    # that is how a 144-PR live run resumed with 11.
    resume_run_id: str | None = None
    resume_bundle: Path | None = None
    carried_bundle: bundle_mod.Bundle | None = None
    carry_events: list[dict] = []
    carry_objects: list[dict] = []
    lost_spool_recovery = False
    if full and state.incomplete(source):
        # --full re-reads every PR and ignores both cursors, so the interrupted
        # run's rows are redundant -- but dropping a spool is never silent.
        reporter.emit(
            f"[scrape] --full: ignoring interrupted run {state.last_run_id(source)}"
            " and its staged rows at"
            f" {bundle_mod.spool_dir(state.last_bundle_path(source) or out)}"
            " (--full re-reads every PR, so no row is skipped)"
        )
    elif state.incomplete(source):
        resume_run_id = state.last_run_id(source)
        resume_bundle = state.last_bundle_path(source) or out
        lost = state.chain(source)
        known = {resume_run_id} if resume_run_id else set()
        if lost is not None:
            known.update(lost["run_ids"])
        carried_bundle, reason = _read_checkpoint(resume_bundle, source, known)
        if carried_bundle is not None:
            carry_events, carry_objects = carried_bundle.events, carried_bundle.objects
            reporter.emit(
                f"[scrape] resuming interrupted run {resume_run_id}"
                f" from {resume_bundle}: carrying {len(carry_events)} event(s),"
                f" {len(carry_objects)} object(s)"
            )
        else:
            reporter.emit(
                f"[scrape] warning: cannot resume interrupted run {resume_run_id}"
                f" from {resume_bundle}: {reason}"
            )
            if lost is None:
                raise SystemExit(
                    f"[scrape] cannot resume {source}: the interrupted run"
                    f" {resume_run_id} advanced the cursors but left no readable"
                    f" checkpoint ({reason}), and {state.path} records neither a"
                    " started_watermark nor the run ids it checkpointed -- so the"
                    " rows that run already committed cannot be found, and"
                    " starting from its advanced watermark would skip every one"
                    " of them forever. Restore the checkpoint spool"
                    f" {bundle_mod.spool_dir(resume_bundle)}, or reset the state"
                    f" dir {state_dir} (or re-scrape with --full) to start over."
                )
            # Close the window the safe way: forget the coverage those runs
            # claimed, rewind both cursors to where the chain started, and let
            # the walk re-read and re-emit the whole span. Only this chain's
            # PRs are forgotten; a completed run's history is left alone.
            dropped = pr_state.forget_runs(source, set(lost["run_ids"]))
            if dropped:
                pr_state.save()
            state.record(
                source, lost["watermark"], resume_run_id or "", out,
                repos=lost["repos"], complete=True, count_run=False, chain=None,
            )
            state.save()
            aside = _quarantine_spool(bundle_mod.spool_dir(resume_bundle))
            if aside is None and bundle_mod.spool_dir(resume_bundle) != spool_path:
                aside = _quarantine_spool(spool_path)
            started = iso(lost["watermark"]) or "the beginning"
            reporter.emit(
                f"[scrape] recovering from lost spool; reprocessing from {started}"
                f" ({dropped} checkpointed PR entr{'y' if dropped == 1 else 'ies'}"
                f" dropped, {len(lost['run_ids'])} interrupted run(s) rewound)"
            )
            if aside is not None:
                reporter.emit(
                    f"[scrape] the unreadable checkpoint spool was kept, not"
                    f" deleted: {aside} (no row of it is imported; reuse only to"
                    " inspect why the resume could not read it)"
                )
            lost_spool_recovery = True
            resume_run_id, resume_bundle = None, None

    spool = bundle_mod.BundleSpool(spool_path)
    if carried_bundle is None:
        # A fresh run (or a recovered one): never let a dead run's staged rows
        # leak into this bundle.
        spool.reset()
    elif bundle_mod.inflight_path(resume_bundle) == spool_path:
        spool.resume(carried_bundle)
    else:
        # The checkpoint is at another ``--out``: its rows are not in this
        # spool, so stage them once (and drop anything this spool held).
        spool.reset()
        spool.resume(carried_bundle)

    previous = None if full else state.watermark(source)
    prior_repo_entries = state.repo_entries(source)
    # -- the in-flight chain (crash-resume bookkeeping) ---------------------
    # What this uninterrupted sequence of runs -- the original run plus every
    # resume of it -- started from, and which runs wrote the ``prs.json`` entries
    # whose rows only live in the spool. The first checkpoint records it; the
    # recovery above rewinds to it. ``None`` means "unknown" (a state file from a
    # build that did not record it, or a ``--full`` run): a later lost spool must
    # then abort rather than guess a cursor.
    chain: dict | None = None
    if not full:
        chain = state.chain(source)
        if chain is None and resume_run_id is None:
            chain = {
                "watermark": previous,
                "repos": state.repo_entries(source),
                "run_ids": [],
            }
    # A resuming run joins the marker its predecessor already wrote; a fresh or
    # recovered run has to write it at its first checkpoint (see ``checkpoint``).
    marked_in_flight = bool(state.incomplete(source)) and not full

    def _chain_payload(run_id: str) -> dict | None:
        """The chain block to persist, with this run's id added on first use."""
        if chain is None:
            return None
        if run_id and run_id not in chain["run_ids"]:
            chain["run_ids"].append(run_id)
        return chain
    # FR-1: the overlap cutoff is for PRs whose history is already in the store.
    # A PR this scraper has never kept (no ``prs.json`` entry, or one recorded
    # without ticket keys) must be emitted in full regardless of age, otherwise
    # its entire history is dropped and it is marked settled forever.
    prior_prs = {} if full else pr_state.entries(source)
    cutoff = previous - timedelta(hours=overlap_hours) if previous else None

    def _fresh_events(collected_now: Collected) -> list[dict]:
        if cutoff is None:
            return list(collected_now.events)

        def _already_kept(event: dict) -> bool:
            entry = prior_prs.get(f"{event.get('repo')}#{event.get('pr_id')}")
            return bool(entry and entry.get("ticket_keys"))

        return [e for e in collected_now.events if e["ts"] >= cutoff or not _already_kept(e)]

    def _emitted_events(collected_now: Collected) -> list[dict]:
        # The carried rows are unioned in *after* the cutoff on purpose: the
        # checkpointed bundle was never imported, so the overlap window (which
        # assumes the store already has the older history) must not drop them.
        return _merge_events(collected_now.carried_events, _fresh_events(collected_now))

    def _repo_entries(
        collected_now: Collected, current: str | None, *, final: bool
    ) -> dict[str, dict]:
        entries = {label: dict(entry) for label, entry in state.repo_entries(source).items()}
        for label, info in collected_now.repos.items():
            entries[label] = {
                # Milliseconds matter: the cursor is compared to DC's updatedDate.
                "updated_ts": iso_precise(collected_now.repo_watermarks.get(label)),
                **info,
                "complete": True,
            }
        if not final and current and current not in collected_now.repos:
            # Mid-repo: never advance that repo's cursor past PRs we have not
            # read (the resume re-walks from the previous cursor and skips the
            # per-PR entries this run checkpointed).
            entry = dict(entries.get(current) or {})
            entry.setdefault("updated_ts", None)
            entry["in_progress"] = True
            entries[current] = entry
        return entries

    def checkpoint(collected_now: Collected, completed: list[str], current: str | None) -> None:
        """Persist identity + the new rows + both cursors, mid-run.

        Incremental on purpose: only the rows added since the last checkpoint are
        staged (``<out>.parts/``), never the whole bundle re-serialised, and the
        tgz is written once when the run finishes (see
        :class:`ingest.bundle.BundleSpool`). The crash-resume contract is
        unchanged -- a run that dies still leaves a readable checkpoint that the
        next run resumes from.

        The write order closes the crash window rather than just narrowing it:

        1. the **in-flight marker** (``complete: false`` + the chain block),
           written *before* any row is staged and without advancing a cursor, so
           a kill cannot leave ``complete: true`` next to orphaned parts (the
           next run would reset the spool and skip the rows), nor an advanced
           cursor whose rows never landed;
        2. the identity map -- the rows name its pseudonyms;
        3. the staged rows (the spool);
        4. ``prs.json`` -- last possible moment: an entry always claims coverage
           of a row that is *already* on disk;
        5. the advanced cursors (``watermark.json``), the commit marker.
        """
        nonlocal marked_in_flight
        events_now = _emitted_events(collected_now)
        emitted = max((e["ts"] for e in events_now), default=None)
        watermark_now = _watermark(previous, emitted, collected_now)
        manifest = build_manifest(
            collected_now,
            previous=previous,
            watermark=watermark_now,
            overlap_hours=overlap_hours,
            full=full,
            events_emitted=len(events_now),
            checkpoint=True,
            ref_digest_key_id=ref_digest_key_id,
        )
        chain_now = _chain_payload(collected_now.run_id)
        if not marked_in_flight:
            marked_in_flight = True
            # Cursors deliberately untouched: the commit of an advanced cursor
            # without its rows is the data-loss window this marker exists for.
            state.record(
                source, state.watermark(source), collected_now.run_id, out,
                repos=state.repo_entries(source),
                complete=False, resumed=collected_now.resumed, count_run=False,
                ref_digest_key_id=ref_digest_key_id, chain=chain_now,
            )
            state.save()
        if collected_now.identity is not None:
            collected_now.identity.save()
        spool.append(
            manifest=manifest,
            events=events_now,
            objects=collected_now.objects,
            relations=collected_now.relations,
        )
        pr_state.save()
        state.record(
            source, watermark_now, collected_now.run_id, out,
            repos=_repo_entries(collected_now, current, final=False),
            complete=False, resumed=collected_now.resumed, count_run=False,
            ref_digest_key_id=ref_digest_key_id, chain=chain_now,
        )
        state.save()

    text_trace: llmtrace.TraceWriter | None = None
    if text is not None and source != "fixture" and getattr(cfg, "classify_trace", True):
        text_trace = llmtrace.TraceWriter(state_dir / llmtrace.TRACE_FILE)
        text_trace.on_error = reporter.emit

        def _trace_call(record: dict) -> None:
            text_trace(record)
            if reporter.enabled:
                reporter.emit(llmtrace.call_line(record))

        text.on_call = _trace_call

    try:
        collected = collect(
            cfg,
            transport,
            source,
            limit,
            identity=IdentityTable(ident_path),
            state=state,
            pr_state=pr_state,
            full=full,
            progress=reporter,
            push_classifier=classifier,
            text_classifier=text,
            resume_run_id=resume_run_id,
            carry_events=carry_events,
            carry_objects=carry_objects,
            checkpoint=checkpoint,
            checkpoint_every=max(0, int(checkpoint_every)),
            verify_quiet=quiet_check,
            pepper=pepper,
        )
    finally:
        if text_trace is not None:
            text_trace.close()
        if label_cache is not None:
            # Flush/close the cache checkpoint even when the walk raised: every
            # label stored so far is paid for and reusable by the next run.
            label_cache.close()

    events = _emitted_events(collected)
    emitted = max((e["ts"] for e in events), default=None)
    watermark = _watermark(previous, emitted, collected)

    manifest = build_manifest(
        collected,
        previous=previous,
        watermark=watermark,
        overlap_hours=overlap_hours,
        full=full,
        events_emitted=len(events),
        ref_digest_key_id=ref_digest_key_id,
    )
    if text_trace is not None:
        # Provenance, not content: the trace stays in the raw zone; the bundle
        # only records that it exists and how many calls it holds.
        manifest["text_trace"] = text_trace.report()
    if collected.identity is not None:
        collected.identity.save()
    written = _write_bundle_atomic(
        out, manifest=manifest, events=events, objects=collected.objects,
        relations=collected.relations,
    )
    pr_state.save()
    state.record(
        source, watermark, collected.run_id, out,
        repos=_repo_entries(collected, None, final=True),
        complete=True, resumed=collected.resumed,
        ref_digest_key_id=ref_digest_key_id,
    )
    state.save()
    # The tgz is durable and the state file says the run is complete: the
    # in-flight rows have done their job.
    spool.finish()
    partial = partial_report(collected, prior_repo_entries)
    return {
        "mode": "scrape",
        "source": source,
        "run_id": collected.run_id,
        "as_of": collected.as_of,
        "bundle": str(out),
        "bundle_bytes": written["bytes"],
        "bundle_sha256": written["sha256"],
        "state_dir": str(state_dir),
        "pr_state": str(state_dir / PR_STATE_FILE),
        "identity_map": str(ident_path),
        # Where the incremental checkpoints were staged (removed on success).
        "checkpoint_spool": str(spool.directory),
        # SEC-1: the raw-zone pepper path + a non-reversible id for it. Neither
        # the pepper nor anything derived from it beyond the id is reported.
        "ref_digest_pepper": str(pepper_path),
        "ref_digest_key_id": ref_digest_key_id,
        "watermark": iso(watermark),
        "previous_watermark": iso(previous),
        "repo_watermarks": {
            label: iso(stamp) for label, stamp in sorted(collected.repo_watermarks.items())
        },
        "overlap_hours": overlap_hours,
        "full": bool(full),
        "resumed": bool(collected.resumed),
        "resumed_from": str(resume_bundle) if resume_bundle else None,
        # The interrupted run's spool could not be read: its span was
        # reprocessed from the chain's start instead of skipped (see scrape()).
        "recovered_from_lost_spool": lost_spool_recovery,
        "checkpoint_every": max(0, int(checkpoint_every)),
        "source_moved": list(collected.source_moved),
        "partial": partial,
        "events_collected": len(collected.events),
        "events_carried": len(collected.carried_events),
        "events_dropped_watermark": len(collected.events) - len(_fresh_events(collected)),
        "requests": collected.requests,
        "requests_by_kind": dict(collected.requests_by_kind),
        "prs_seen": collected.stats.prs_seen,
        "prs_kept": collected.stats.prs_kept,
        "prs_dropped": collected.stats.prs_dropped,
        "prs_failed": len(collected.failures),
        "failures": list(collected.failures),
        "prs_settled": collected.stats.prs_settled,
        "prs_skipped_settled": collected.stats.prs_skipped_settled,
        "prs_skipped_watermark": collected.stats.prs_skipped_watermark,
        "prs_skipped_resumed": collected.stats.prs_skipped_resumed,
        "early_stopped": sorted(
            label for label, info in collected.repos.items() if info.get("early_stopped")
        ),
        # ``--limit`` cut the walk: the watermark did not move and the next run
        # continues (the same sentence the Jira report prints).
        "truncated": bool(collected.truncated),
        "truncated_repos": sorted(
            label for label, info in collected.repos.items() if info.get("truncated")
        ),
        "prs_settled_total": pr_state.done_count(source),
        "events": len(events),
        "objects": len(collected.objects),
        "counts": manifest["counts"],
        "classifier_version": taxonomy.CLASSIFIER_VERSION,
        "ticket_regex": cfg.ticket_regex,
        "ticket_projects": list(cfg.ticket_projects),
        "ticket_keys": list(cfg.ticket_keys),
        "keys_by_placement": collected.keys_by_placement,
        "activities_by_kind": dict(sorted(collected.stats.activities_by_kind.items())),
        # prd/104: the fidelity split and the budget. Empty for a DC run.
        **(
            {
                "pushes_force": collected.github.get("pushes_force", 0),
                "pushes_inferred": collected.github.get("pushes_inferred", 0),
                "pushes_old_inferred": collected.github.get("pushes_old_inferred", 0),
                "pushes_unobserved_h": collected.github.get("pushes_unobserved_h", 0),
                "not_read": collected.github.get("not_read", {}),
                "not_mapped": collected.github.get("not_mapped", {}),
                "dismissal_setting_unknown": collected.github.get(
                    "dismissal_setting_unknown", False
                ),
                # The PRD promises the report says how many *open* PRs a
                # `--since` bound skipped (a closed one is history).
                "since_skipped": collected.github.get("since_skipped", 0),
                "since_skipped_open": collected.github.get("since_skipped_open", 0),
                "pushes_old_inferred": collected.github.get("pushes_old_inferred", 0),
                "team_requests": collected.github.get("team_requests", 0),
                "dismissals_out_of_window": collected.github.get(
                    "dismissals_out_of_window", 0
                ),
                "truncated_connections": collected.github.get("truncated_connections", {}),
                "github": collected.github,
            }
            if getattr(collected, "github", None)
            else {}
        ),
        # The source's own vocabulary, before the adapter (prd/104 review F6).
        "activities_by_action": dict(sorted(collected.stats.activities_by_action.items())),
        "push_class": (
            collected.push_classifier.report()
            if collected.push_classifier is not None
            else {"enabled": False, "counts": {}, "reasons": {}, "fetches": 0, "repos": []}
        ),
        "text_classify": (
            {
                **collected.text_classifier.report(),
                "comment_types": dict(sorted(collected.stats.comment_types.items())),
                "thread_outcomes": dict(sorted(collected.stats.thread_outcomes.items())),
                "questions_raised": collected.stats.questions_raised,
                "questions_answered": collected.stats.questions_answered,
                "bot_comments_skipped": collected.stats.bot_comments_skipped,
            }
            if collected.text_classifier is not None
            else {"enabled": False}
        ),
        "text_trace": (
            {**text_trace.report(), "path": str(text_trace.path)}
            if text_trace is not None
            else {"enabled": False}
        ),
    }


# --------------------------------------------------------------------------- #
# the public entry point: one state dir, one run
# --------------------------------------------------------------------------- #
#: The implementation above, before the lock was wrapped around it. The public
#: name is re-bound below so every caller (CLI, live dev loop, tests) takes the
#: lock without repeating it -- and so the body did not have to be re-indented
#: (a 1,200-line whitespace diff is a review hazard, not a fix).
_scrape_body = scrape


def scrape(
    cfg: Config,
    transport,
    source: str,
    *,
    out: str | Path,
    state_dir: str | Path | None = None,
    **kwargs,
) -> dict:
    """Scrape ``source`` into ``out``, holding the state dir for this run.

    The signature is :func:`_scrape_body`'s (see its docstring: the
    watermark rules, the overlap, the crash-resume contract, the quiescence
    guard). What this wrapper adds is the one thing a state dir cannot promise
    on its own: that two runs are not writing it at the same time. A live
    holder is a clear refusal; a stale one (a killed run) is taken over, so
    resuming an interrupted scrape still works.
    """
    out = Path(out).expanduser()
    state_dir = Path(state_dir).expanduser() if state_dir else default_state_dir(out)
    with StateLock(state_dir):
        return _scrape_body(
            cfg, transport, source, out=out, state_dir=state_dir, **kwargs
        )
