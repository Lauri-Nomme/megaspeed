"""``megaspeed-scrape`` — the scrape-side CLI (airgapped, next to the source).

This module is the entry point of the self-contained artifact built by
``scrape/build.sh``. It imports **nothing that needs DuckDB**: the scrape side is
source -> classify -> pseudonymise -> tgz (prd/11 §7, prd/13).

```
megaspeed-scrape --live --repo DEL/delivery-api --repo DEL/delivery-web \\
                 --out export/del.tgz --state-dir export/del.state

# the Jira half: the ticket layer (Epic/Story/Sprint + worklogs)
megaspeed-scrape --jira --live --project DEL \\
                 --out export/del-jira.tgz --state-dir export/del.state

# no source credentials needed: replay/produce a synthetic bundle
megaspeed-scrape --fixture --n 50 --out /tmp/fixture.tgz
megaspeed-scrape --jira --fixture --out /tmp/jira-fixture.tgz

# the Bitbucket half from a hans scrape directory (prd/31): no credentials,
# no server -- the REST dumps + the git mirror the migration capture holds
megaspeed-scrape --hans-scrape ~/dev/hans/scrape/golden10 --out export/hans.tgz
```

Credentials are **never baked into the artifact**: they come from the
environment (``MEGASPEED_BB_BASE_URL`` + ``MEGASPEED_BB_TOKEN`` or
``MEGASPEED_BB_USER``/``MEGASPEED_BB_PASSWORD`` for Bitbucket;
``MEGASPEED_JIRA_BASE_URL`` + ``MEGASPEED_JIRA_USER``/``MEGASPEED_JIRA_PASSWORD``
or ``MEGASPEED_JIRA_TOKEN`` for Jira), and ticket keys/projects / bot slugs /
repos from the environment or a runtime ``--config`` TOML file.

Also available as ``python3 -m ingest scrape ...``.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from pathlib import Path

from . import __version__, classify, gitclass
from .config import (
    DEFAULT_CONFIG_PATH,
    REPO_ROOT,
    Config,
    filter_scope,
    load_config,
    parse_teams,
)
from .hans import HansTransport
from .progress import DEFAULT_INTERVAL as DEFAULT_PROGRESS_INTERVAL
from .progress import ProgressReporter
from .scrape import (
    DEFAULT_CHECKPOINT_EVERY,
    DEFAULT_OVERLAP_HOURS,
    default_state_dir,
    scrape,
)
from .transport import BitbucketError, FixtureTransport, HttpTransport

DEFAULT_OUT = "export/megaspeed-scrape.tgz"
DEFAULT_JIRA_OUT = "export/megaspeed-jira.tgz"
#: prd/31: a hans scrape directory, the offline source for the Bitbucket half.
HANS_ENV = "MEGASPEED_HANS_SCRAPE"


# --------------------------------------------------------------------------- #
# provenance (prd/101 §4): every command names its target before it works
# --------------------------------------------------------------------------- #
def _config_path(config_arg: str | os.PathLike[str] | None) -> tuple[Path, str]:
    """Resolve the config file the way :func:`load_config` does, plus its origin.

    Returned absolute even when the file is missing: the *path the command
    would have read* is the useful fact (a typo'd ``MEGASPEED_CONFIG`` must be
    visible, not silently replaced by the default).
    """
    if config_arg:
        raw, source = str(config_arg), "--config"
    elif os.environ.get("MEGASPEED_CONFIG"):
        raw, source = os.environ["MEGASPEED_CONFIG"], "MEGASPEED_CONFIG"
    else:
        raw, source = str(DEFAULT_CONFIG_PATH), "default"
    path = Path(raw).expanduser()
    return (path.resolve() if path.exists() else path.absolute()), source


def cli_provenance(
    cfg: Config,
    *,
    config_arg: str | os.PathLike[str] | None = None,
    state_dir: str | os.PathLike[str] | None = None,
    db_flag: bool = False,
    configured_db: str | os.PathLike[str] | None = None,
    identity_path: str | os.PathLike[str] | None = None,
) -> dict:
    """The resolved target of one command (prd/101 P4).

    ``tenant`` is the store's own name (its file stem), which is what the server
    serves as ``?tenant=`` (prd/12); ``tenant_named`` is the explicit
    ``MEGASPEED_TENANT``, when set. A command that would write one tenant's
    database while the environment names another refuses (see
    :func:`provenance_problem`) instead of touching the wrong store.
    """
    cfg_path, cfg_source = _config_path(config_arg)
    db = Path(cfg.db_path).expanduser().absolute()
    configured = Path(configured_db or cfg.db_path).expanduser().absolute()
    if db_flag:
        db_source = "--db"
    elif os.environ.get("MEGASPEED_DB", "").strip():
        db_source = "MEGASPEED_DB"
    elif cfg_source == "default":
        db_source = "default"
    else:
        db_source = "config"
    named_tenant = os.environ.get("MEGASPEED_TENANT", "").strip()
    identity = Path(identity_path or cfg.identity_path).expanduser().absolute()
    state = Path(state_dir).expanduser().absolute() if state_dir else None
    return {
        "config": str(cfg_path),
        "config_source": cfg_source,
        "config_exists": cfg_path.is_file(),
        "db": str(db),
        "configured_db": str(configured),
        "db_source": db_source,
        "tenant": db.stem,
        "tenant_named": named_tenant,
        "identity": str(identity),
        "state_dir": str(state) if state is not None else None,
    }


def provenance_problem(prov: dict) -> str | None:
    """Why the resolved target may not be used, or ``None`` (prd/101 §4).

    Only an *explicit* tenant name can contradict the resolved database: a
    ``--db`` override is the documented way to pick a tenant (prd/12), so it is
    labelled (``db_source``), never refused. ``MEGASPEED_TENANT`` names the
    dataset, and writing a different file under that name is the one mistake
    that silently corrupts a tenant.
    """
    tenant = str(prov.get("tenant") or "")
    named = str(prov.get("tenant_named") or "")
    if not tenant:
        return f"refusing: the resolved database {prov.get('db')} has no tenant name"
    if named and named != tenant:
        return (
            f"refusing: the resolved database {prov['db']} is tenant {tenant!r},"
            f" but MEGASPEED_TENANT names {named!r}; point --db/MEGASPEED_DB at"
            f" {named}.duckdb (or unset MEGASPEED_TENANT)"
        )
    return None


def print_provenance(prov: dict, *, db_first: bool = False, stream=None) -> None:
    """Prose form of :func:`cli_provenance`; ``db_first`` for ``--verify``."""
    stream = stream or sys.stdout
    source = prov.get("config_source")
    suffix = "" if prov.get("config_exists") else "  (missing: defaults + environment only)"
    if db_first:
        print(f"store          {prov['db']}  (tenant {prov['tenant']})", file=stream)
    print(f"config         {prov['config']}  ({source}){suffix}", file=stream)
    if not db_first:
        print(f"db             {prov['db']}  ({prov.get('db_source')})", file=stream)
        if prov.get("configured_db") and prov["configured_db"] != prov["db"]:
            print(f"               --db overrides the configured store {prov['configured_db']}",
                  file=stream)
    print(f"tenant         {prov['tenant']}", file=stream)
    print(f"identity       {prov['identity']}", file=stream)
    print(
        f"state          {prov['state_dir'] or '— (this command writes no raw-zone state)'}",
        file=stream,
    )
    github = prov.get("github") or {}
    if github:
        print(
            f"github         {github.get('base_url')}"
            f"  api {github.get('api_version')} · token {github.get('token')}",
            file=stream,
        )
        print(
            f"               repos {', '.join(github.get('repos') or []) or '—'}"
            f" · since {github.get('since') or '—'}"
            f" · concurrency {github.get('concurrency')}",
            file=stream,
        )
        if github.get("ref_digest_repo"):
            print(
                f"               ref digests keyed on {github['ref_digest_repo']}",
                file=stream,
            )


def _probe(cfg: Config, as_json: bool, bypass_filter: bool, meta: dict | None = None) -> int:
    from .bitbucket import BitbucketClient
    from .probe import probe as run_probe

    transport = HttpTransport(
        cfg.base_url, token=cfg.auth_token, user=cfg.auth_user, password=cfg.auth_password
    )
    transport.check()
    client = BitbucketClient(transport, page_limit=cfg.page_limit, min_interval=0.05)
    report = run_probe(cfg, client, bypass_filter=bypass_filter)
    if meta is not None:
        report["meta"] = meta
    if as_json:
        print(json.dumps(report, indent=2, default=str))
        return 0
    print(f"probe          {report['as_of']} · {report['requests']} requests · read-only, nothing written")
    for repo in report["repos"]:
        states = ", ".join(f"{k}={v}" for k, v in sorted(repo["by_state"].items()))
        print(f"repo           {repo['repo']}: {repo['prs']} PRs ({states}), {repo['commits']} commits")
        print(f"filter         {len(repo['matched_prs'])} matched · {len(repo['unmatched_prs'])} dropped")
    return 0


def _tempo(cfg: Config, args) -> bool:
    """prd/30: ``--tempo`` overrides, else ``MEGASPEED_JIRA_TEMPO`` / ``[jira] tempo``."""
    return bool(getattr(args, "tempo", False) or cfg.jira_tempo)


def _jira_transport(cfg: Config, args) -> tuple[object, str, int | None, object | None]:
    """Build the Jira transport + source name (+ the Cloud client) for the mode."""
    from .jira_fixtures import generate
    from .transport import FixtureJiraTransport

    tempo = _tempo(cfg, args)
    # prd/72: a sprint refresh reads the configured installation directly, so it
    # counts as a live read unless a fixture source was named.
    live = bool(
        args.live
        or args.probe
        or (
            getattr(args, "sprints_only", False)
            and not (args.fixture or args.fixture_file or args.hans_scrape)
        )
    )
    if live:
        if args.jira_cloud:
            # prd/24: the Cloud shape -- v3, Bearer PAT, cursor search, Cloud
            # field ids. Point the base URL at a real site in production, or at
            # the local emulation proxy (proxy/cloud_jira_proxy.py) in dev.
            if not cfg.jira_cloud_base_url:
                raise SystemExit(
                    "jira cloud mode needs MEGASPEED_JIRA_CLOUD_BASE_URL (and"
                    " MEGASPEED_JIRA_CLOUD_TOKEN, or MEGASPEED_JIRA_CLOUD_USER +"
                    " MEGASPEED_JIRA_CLOUD_API_TOKEN); in dev that is the proxy URL"
                )
            from .jira_cloud import CloudJiraClient

            transport = HttpTransport(
                cfg.jira_cloud_base_url,
                token=cfg.jira_cloud_token,
                user=cfg.jira_cloud_user,
                password=cfg.jira_cloud_api_token,
            )
            client = CloudJiraClient(transport, page_limit=cfg.jira_page_limit, tempo=tempo)
            client.check()
            return transport, "jira-cloud", args.limit, client
        if not cfg.jira_base_url:
            raise SystemExit(
                "jira live mode needs MEGASPEED_JIRA_BASE_URL (and"
                " MEGASPEED_JIRA_USER/MEGASPEED_JIRA_PASSWORD or MEGASPEED_JIRA_TOKEN)"
            )
        from .jira import JiraClient

        transport = HttpTransport(
            cfg.jira_base_url,
            token=cfg.jira_auth_token,
            user=cfg.jira_auth_user,
            password=cfg.jira_auth_password,
        )
        client = JiraClient(
            transport,
            page_limit=cfg.jira_page_limit,
            # a probe is a handful of reads: keep its old 0.05 s cadence.
            min_interval=0.05 if getattr(args, "probe", False) else cfg.jira_min_interval,
            tempo=tempo,
        )
        client.check()
        return transport, "jira-dc", args.limit, client
    if args.jira_cloud:
        # Cloud has no local install and no fixture corpus of its own: the
        # emulation proxy (proxy/cloud_jira_proxy.py) *is* the local Cloud, and
        # it is reached over HTTP like the real thing.
        raise SystemExit(
            "jira cloud mode needs --live: point MEGASPEED_JIRA_CLOUD_BASE_URL at a"
            " real Cloud site or at the local emulation proxy"
            " (python3 -m proxy.cloud_jira_proxy)"
        )
    path = Path(args.fixture_file).expanduser() if args.fixture_file else cfg.fixture_path
    bundle = (
        json.loads(path.read_text())
        if path and path.exists() and args.fixture_file
        else generate(n=args.n, seed=args.seed if args.seed is not None else cfg.seed)
    )
    # FR-8: --limit means the same thing in every mode. The fixture path used to
    # return None, so `--jira --fixture --limit 3` read all 13 issues.
    if tempo:
        # prd/30: the lab cannot run Tempo, so the fixture serves its shape over
        # the same worklog records; `--jira --fixture --tempo` exercises it.
        from .jira import JiraClient
        from .jira_fixtures import TempoFixtureTransport

        transport = TempoFixtureTransport(bundle)
        client = JiraClient(
            transport, page_limit=cfg.jira_page_limit, min_interval=0.0, tempo=True
        )
        return transport, "jira-fixture", args.limit, client
    return FixtureJiraTransport(bundle), "jira-fixture", args.limit, None


def _issue_type_name(row: dict) -> str:
    """The issue-type *name* out of a search row (Jira returns an object)."""
    value = (row.get("fields") or {}).get("issuetype")
    if isinstance(value, dict):
        return str(value.get("name") or "?")
    return str(value or "?")


#: The probe's issue-type sample. Counting every issue in a large project is a
#: silent multi-minute walk; a bounded sample + an exact/approximate count is
#: what a diagnostic needs.
PROBE_SAMPLE = 200


def _jira_probe(cfg: Config, transport, as_json: bool, client=None,
                projects: tuple[str, ...] | None = None,
                meta: dict | None = None) -> int:
    """Read-only Jira diagnostics: version, board, sprints, issue counts.

    Every step prints as it completes (``flush=True``): the old version only
    printed at the end, and on a large Cloud project the "count the issues"
    walk could run for minutes with no sign of life. Issue types come from a
    bounded sample; the count is exact on DC and approximate on Cloud.
    """
    import itertools

    from .jira import FIELD_EPIC_LINK, FIELD_SPRINT, FIELD_STORY_POINTS, JiraClient
    from .scrape_jira import ISSUE_TYPES, TEAM_FIELD_NAME, jql_for

    stream = sys.stderr if as_json else sys.stdout

    def say(line: str) -> None:
        print(line, file=stream, flush=True)

    client = client or JiraClient(transport, page_limit=cfg.jira_page_limit, min_interval=0.05)
    version = (client.check() or {}).get("version")
    say(f"probe          jira {version or '?'} · connected · read-only")
    fields = client.field_ids()
    projects = tuple(projects or cfg.jira_projects or cfg.ticket_projects)
    report: dict = {
        "version": version,
        "projects": list(projects),
        "requests": client.requests,
        "fields": {
            "epic_link": cfg.jira_epic_link_field or fields.get(FIELD_EPIC_LINK),
            "sprint": cfg.jira_sprint_field or fields.get(FIELD_SPRINT),
            "story_points": cfg.jira_story_points_field or fields.get(FIELD_STORY_POINTS),
            # prd/66: "Team" is a custom field, so showing the discovered id here
            # is the quickest way to see whether this site has one.
            "team": cfg.jira_team_field or fields.get(TEAM_FIELD_NAME),
        },
        "boards": {},
        "sprints": {},
        "issues": {},
    }
    say(f"projects       {', '.join(projects)}  (issue types: {', '.join(ISSUE_TYPES)})")
    for name, field_id in report["fields"].items():
        say(f"field          {name:14} {field_id or '— (not discovered)'}")
    for project in projects:
        say(f"project        {project}: reading board and sprints…")
        board = cfg.jira_board or client.scrum_board(project)
        report["boards"][project] = board
        if board:
            sprints = client.sprints(board)
            report["sprints"][project] = [
                {"id": int(s["id"]), "state": s.get("state"), "name": s.get("name")}
                for s in sprints
            ]
            say(f"board          {project}: {board} · {len(sprints)} sprint(s)")
        else:
            say(f"board          {project}: — (no scrum board)")
        jql = jql_for(project)
        # A custom/older client shape may not implement ``count``; sample one
        # extra row to know whether the sample covered the whole project, so a
        # small project still reports an exact number.
        rows = list(itertools.islice(
            client.search(jql, fields="key,issuetype"), PROBE_SAMPLE + 1
        ))
        complete = len(rows) <= PROBE_SAMPLE
        rows = rows[:PROBE_SAMPLE]
        types: Counter = Counter(_issue_type_name(row) for row in rows)
        sample = len(rows)
        total = client.count(jql) if hasattr(client, "count") else None
        if total is None and complete:
            total = sample
        partial = (not complete) or (total is not None and sample < total)
        report["issues"][project] = {
            "total": total,
            "sample": sample,
            "types": dict(sorted(types.items())),
            "partial": partial,
        }
        shown = ", ".join(f"{k}={v}" for k, v in sorted(types.items())) or "—"
        label = f"{total:,}" if total is not None else f"≥{sample:,}"
        basis = f"first {sample}" if partial else "all"
        say(f"issues         {project}: {label} ({basis}: {shown})")
    report["requests"] = client.requests
    report["requests_by_kind"] = dict(sorted(client.requests_by_kind.items()))
    if meta is not None:
        report["meta"] = meta
    if as_json:
        print(json.dumps(report, indent=2, default=str))
        return 0
    for project, board in report["boards"].items():
        for sprint in report["sprints"].get(project, []):
            say(f"  sprint {sprint['id']:>4}  {sprint['state']:<7} {sprint['name']}")
    say(f"requests       {report['requests']}  ({report['requests_by_kind']})")
    return 0


def _scrape_limit(args, hans) -> int | None:
    """``--limit`` caps every source; ``--n`` is the legacy fixture-file cap.

    The hans path used to honour only ``--n``, so ``--limit 1`` silently walked
    the whole capture (the "still lagging" report). ``--limit`` is the documented
    cap and always wins; ``--n`` remains the fixture-file replay cap.
    """
    if getattr(args, "limit", None) is not None:
        return args.limit
    if (getattr(args, "fixture_file", None) or hans is not None) and args.n is not None:
        return args.n
    return None


def _print_jira_scrape(r: dict) -> None:
    print(f"source         {r['source']} (run {r['run_id']})")
    print(f"bundle         {r['bundle']}  ({r['bundle_bytes']} bytes)")
    print(f"sha256         {r['bundle_sha256']}")
    print(f"state          {r['state_dir']}  (watermark + issues + identity, raw zone, never transferred)")
    print(f"identity map   {r['identity_map']}")
    aliases = tuple(r.get("identity_aliases") or ())
    if aliases:
        # prd/03: the same human behind a renumbered account. Never print the
        # raw account or address -- the pseudonyms are the store's identifiers
        # and the pair is what `rekey --map` takes.
        pairs = ", ".join(f"{a['alias']}->{a['of']}" for a in aliases)
        print(
            f"identity       {len(aliases)} split identity(ies): {pairs}"
            "  (merge: python -m ingest rekey --map ALIAS=OF --apply)"
        )
    print(f"projects       {', '.join(r['projects'])}")
    epics = tuple(r.get("jira_epics") or ())
    teams = tuple(r.get("jira_teams") or ())
    keys = tuple(r.get("ticket_keys") or ())
    scope = (
        # prd/27: the epic set resolved to epics + children; listing 100 keys
        # would bury the line, so name the epics and count the union.
        f"epics {','.join(epics)} -> {len(keys)} key(s)"
        if epics and not teams
        # prd/66: teams are an AND criterion; say so when both are in play.
        else f"epics {','.join(epics)} AND teams {', '.join(teams)} -> {len(keys)} key(s)"
        if epics and teams
        else f"teams {', '.join(teams)} -> {len(keys)} key(s)"
        if teams
        else filter_scope(tuple(r['ticket_projects']), keys)
    )
    print(f"ticket filter  {r['ticket_regex']}   ({scope})")
    fields = ", ".join(f"{k}={v}" for k, v in r["fields"].items())
    print(f"fields         {fields or '—'}")
    print(
        f"issues         {r['issues_seen']} seen -> {r['issues_kept']} kept,"
        f" {r['issues_skipped']} skipped"
        + (
            f" ({r['issues_skipped_type']} of the kept ones are an unsupported issue type)"
            if r['issues_skipped_type']
            else ""
        )
    )
    if r.get("issues_failed"):
        print(
            f"issues failed  {r['issues_failed']} skipped after a fetch error"
            " (not marked done; a later run inside the overlap window retries them)"
        )
        for failure in r.get("failures") or []:
            print(f"  {failure.get('key')}: {failure.get('error')}")
    if r.get("keys_not_found"):
        print(
            f"keys missing   {len(r['keys_not_found'])} requested key(s) do not exist"
            " on this site, so the bundle cannot cover them:"
            f" {', '.join(r['keys_not_found'])}"
        )
    if r.get("keys_out_of_team"):
        print(
            f"keys out       {len(r['keys_out_of_team'])} key(s) were dropped by the"
            " team AND before the walk and were never read, so this run cannot"
            " say whether they exist -- only that they are out of the selected"
            f" team(s): {', '.join(r['keys_out_of_team'])}"
        )
    if r.get("pages_failed"):
        print(
            f"pages failed   {r['pages_failed']} paged read(s) ended before the"
            " server's own total; the watermark was NOT advanced"
        )
    if r.get("truncated"):
        print(
            f"truncated      --limit reached: the watermark was NOT advanced, so the"
            f" issues not read ({r['issues_seen']} seen) stay queued for the next run"
        )
    if r.get("resumed"):
        print(
            f"resumed        from {r.get('resumed_from') or '—'}"
            f" · {r.get('events_carried', 0)} event(s) carried"
            f" · {r.get('issues_skipped_resumed', 0)} issue(s) already checkpointed"
        )
    counts = r["counts"]
    print(
        f"objects        {r['objects']}  (epics={counts['epics']}, stories={counts['stories']},"
        f" sprints={counts['sprints']}, people={counts['people']})"
    )
    print(f"events         {r['events']}")
    acts = ", ".join(f"{k}={v}" for k, v in r["activities_by_activity"].items())
    print(f"activities     {acts}")
    print(
        f"changelog      {r['changelog_items']} item(s) -> {r['transitions']} status,"
        f" {r['points_changes']} points, {r['sprint_changes']} sprint,"
        f" {r['assigned_changes']} assignee · {r['changelog_ignored']} dropped"
    )
    if r["points_rounded"]:
        print(f"points         {r['points_rounded']} fractional value(s) rounded to whole points")
    if r.get("worklogs_dropped"):
        print(
            f"worklogs drop  {sum(r['worklogs_dropped'].values())} refused"
            f" ({', '.join(f'{k}={v}' for k, v in r['worklogs_dropped'].items())})"
            " -- logged hours must not shrink in silence"
        )
    if r.get("unidentified_actors"):
        print(
            f"unidentified   {r['unidentified_actors']} actor record(s) carried no name,"
            " e-mail, display name or key: they share the single jira:unknown identity"
        )
    print(
        f"worklogs       {r['worklogs']}  (delay: "
        + ", ".join(f"{k}={v}" for k, v in r["log_delays"].items())
        + ")"
    )
    if r["sprint_at_start"]:
        print(f"sprint start   {r['sprint_at_start']} membership-at-start event(s) synthesised")
    if r.get("sprint_at_start_clamped"):
        print(
            f"sprint clamp   {r['sprint_at_start_clamped']} membership(s) were in a"
            " sprint that began before the ticket existed: stamped at the ticket's"
            " creation and counted as adopted, not committed"
        )
    if r.get("sprint_refs_unresolved"):
        print(
            f"sprints        {r['sprint_refs_unresolved']} sprint reference(s) have no"
            " SPRINT object in the bundle (a deleted sprint, or a board the walk did"
            " not read): the membership is kept, its band will be dateless"
        )
    if r.get("duplicate_events"):
        print(
            f"duplicates     {r['duplicate_events']} event(s) were read twice under one"
            " natural key (an overlapping history page or a repeated record); only one"
            " row is written, because the store keys on it"
        )
    if r.get("issues_moved"):
        print(
            f"issues moved   {r['issues_moved']} changelog Key change(s): Jira"
            " renumbered a moved issue and its history is re-read under the new"
            " key. The old key is never deleted, so a store that already held it"
            " now counts one ticket twice (keys are merged by hand)"
        )
    if r.get("changelog_unstamped"):
        print(
            f"changelog      {r['changelog_unstamped']} history(ies) carried no"
            " readable timestamp: every item in them was dropped"
        )
    by_kind = ", ".join(f"{k}={v}" for k, v in r["requests_by_kind"].items())
    print(f"requests       {r['requests']}" + (f"  ({by_kind})" if by_kind else ""))
    print(f"watermark      {r['previous_watermark'] or '—'} -> {r['watermark'] or '—'}"
          f"   (overlap {r['overlap_hours']}h{', full' if r['full'] else ''})")


def _print_sprint_refresh(r: dict) -> None:
    """The sprint-only report (prd/72): a tiny tgz, no events, no cursor."""
    print(f"source         {r['source']}  (sprint metadata only)")
    print(f"bundle         {r['bundle']}  ({r['bundle_bytes']} bytes)")
    print(f"sha256         {r['bundle_sha256']}")
    print(f"projects       {', '.join(r['projects'])}")
    boards = ", ".join(f"{k}={v}" for k, v in r["boards"].items())
    print(f"boards         {boards or '—'}")
    print(
        f"sprints        {r['sprints']}  ({r['sprints_numbered']} numbered,"
        f" {r['sprints_unnumbered']} without a parseable number)"
    )
    print(f"objects        {r['objects']} SPRINT row(s)")
    print(f"events         {r['events']}  (a metadata refresh emits none)")
    by_kind = ", ".join(f"{k}={v}" for k, v in r["requests_by_kind"].items())
    print(f"requests       {r['requests']}" + (f"  ({by_kind})" if by_kind else ""))
    print("watermark      untouched (no ingest run, no issue read)")
    print("state          untouched (no identity map, no issue/sprint cursor)")


def _print_scrape(r: dict) -> None:
    print(f"source         {r['source']} (run {r['run_id']})")
    hans = r.get("hans_scrape") or {}
    if hans:
        print(
            f"hans scrape    {hans['scrape']}  ({hans['project']}/{hans['repo']},"
            f" {hans['prs']} PR(s), {hans['users']} user(s),"
            f" mirror {'yes' if hans.get('mirror') else '—'})"
        )
    print(f"bundle         {r['bundle']}  ({r['bundle_bytes']} bytes)")
    print(f"sha256         {r['bundle_sha256']}")
    print(f"state          {r['state_dir']}  (watermark + prs + identity, raw zone, never transferred)")
    print(f"identity map   {r['identity_map']}")
    scope = filter_scope(tuple(r['ticket_projects']), tuple(r.get('ticket_keys') or ()))
    print(f"ticket filter  {r['ticket_regex']}   ({scope})")
    print(
        f"PRs            {r['prs_seen']} seen -> {r['prs_kept']} kept, {r['prs_dropped']} dropped "
        f"(no ticket key)"
    )
    if r.get("prs_failed"):
        print(f"PRs failed     {r['prs_failed']} skipped after a fetch error (retried next run)")
    if r.get("resumed"):
        print(
            f"resumed        from {r.get('resumed_from') or '—'}"
            f" · {r.get('events_carried', 0)} event(s) carried"
            f" · {r.get('prs_skipped_resumed', 0)} PR(s) already checkpointed"
        )
    if r.get("source_moved"):
        print(f"source moved   {', '.join(r['source_moved'])} (not quiescent during the walk)")
    partial = r.get("partial") or {}
    for reason in partial.get("reasons") or []:
        print(f"partial        {reason.get('repo')}: {reason.get('reason')} — {reason.get('detail')}")
    print(
        f"settled        {r['prs_skipped_settled']} skipped (closed, unchanged)"
        f" · {r['prs_settled']} marked done · {r['prs_settled_total']} in prs.json"
    )
    print(f"unchanged      {r['prs_skipped_watermark']} skipped (open/recent, at the watermark)")
    print(
        f"events         {r['events']} emitted"
        + (f" (of {r['events_collected']} collected; watermark overlap)" if r["events"] != r["events_collected"] else "")
    )
    print(f"objects        {r['objects']}")
    by_kind = ", ".join(f"{k}={v}" for k, v in r["requests_by_kind"].items())
    print(f"requests       {r['requests']}" + (f"  ({by_kind})" if by_kind else ""))
    print(f"watermark      {r['previous_watermark'] or '—'} -> {r['watermark'] or '—'}"
          f"   (overlap {r['overlap_hours']}h{', full' if r['full'] else ''})")
    cursors = ", ".join(f"{k}={v or '—'}" for k, v in r["repo_watermarks"].items())
    print(f"repo cursors   {cursors}")
    if r["early_stopped"]:
        print(f"early stop     {', '.join(r['early_stopped'])} (full page at/below the watermark)")
    if r.get("truncated"):
        # prd/72's rule, said out loud: a capped walk is not a small repo. The
        # watermark is untouched, so the next run picks up where this one stopped.
        repos = ", ".join(r.get("truncated_repos") or ()) or "the walk"
        print(
            f"truncated      --limit reached on {repos}: the watermark was NOT"
            f" advanced, so the next run continues from {r['previous_watermark'] or 'the beginning'}"
        )
    placements = ", ".join(f"{k}={v}" for k, v in r["keys_by_placement"].items())
    print(f"key found in   {placements}")
    if r.get("source") == "github":
        print(
            f"pushes         {r.get('pushes_force', 0)} exact (timeline)"
            f" · {r.get('pushes_inferred', 0)} inferred (snapshot)"
        )
        not_read = ", ".join(f"{k}={v}" for k, v in (r.get("not_read") or {}).items())
        if not_read:
            print(f"not read       {not_read}  (read from the PR, never stored)")
        not_mapped = ", ".join(f"{k}={v}" for k, v in (r.get("not_mapped") or {}).items())
        if not_mapped:
            print(f"not mapped     {not_mapped}")
        since = r.get("since_skipped") or 0
        if since:
            print(
                f"since bound    {since} PR(s) created before"
                f" {r.get('meta', {}).get('github', {}).get('since') or 'the bound'}"
                f" skipped · {r.get('since_skipped_open') or 0} of them open"
                " (an open PR skipped on age is a gap, not history)"
            )
        if r.get("team_requests"):
            print(f"team requests  {r['team_requests']} (not a person; no PERSON object)")
        if r.get("dismissals_out_of_window"):
            print(
                f"dismissals     {r['dismissals_out_of_window']} withdrawn review(s) whose"
                " dismissal event is outside the read window"
            )
        if r.get("dismissal_setting_unknown"):
            print(
                "approval loss  unknown: pushes were seen with no review dismissal"
                " (the repo may not dismiss stale approvals) — a cross-boundary rate"
                " cannot be read"
            )
    push = r.get("push_class") or {}
    if push.get("enabled"):
        counts = ", ".join(f"{k}={v}" for k, v in (push.get("counts") or {}).items()) or "none"
        reasons = ", ".join(f"{k}={v}" for k, v in (push.get("reasons") or {}).items())
        print(f"push class     {counts}")
        if reasons:
            print(f"push reasons   {reasons}")
        size = push.get("diff_size") or {}
        unknown = ", ".join(
            f"{k}={v}" for k, v in (size.get("reasons") or {}).items()
        )
        print(f"diff size      {size.get('measured', 0)} PR(s) measured"
              + (f" · unknown: {unknown}" if unknown else ""))
    elif push:
        why = "git not installed" if "git" in push and not push.get("git") else "off"
        print(f"push class     {why} (no local git cache)")
    text = r.get("text_classify") or {}
    if text.get("enabled"):
        detail = " ".join(
            str(part) for part in (text.get("backend"), text.get("model") or text.get("version"))
            if part
        )
        print(
            f"text classify  {detail}"
            + f" · {text.get('calls', 0)} calls"
            + (f", {text['fallbacks']} fallback(s)" if text.get("fallbacks") else "")
        )
        kinds = ", ".join(f"{k}={v}" for k, v in (text.get("comment_types") or {}).items())
        if kinds:
            print(f"comment types  {kinds}")
        outcomes = ", ".join(f"{k}={v}" for k, v in (text.get("thread_outcomes") or {}).items())
        if outcomes:
            print(f"thread outcome {outcomes}")
        print(
            f"questions      {text.get('questions_raised', 0)} raised · "
            f"{text.get('questions_answered', 0)} answered"
        )
        if text.get("bot_comments_skipped"):
            print(f"bot notices    {text['bot_comments_skipped']} skipped (not dialogue)")
    elif text:
        print("text classify  off (no comment/description labels)")
    trace = r.get("text_trace") or {}
    if trace.get("enabled"):
        print(
            f"text trace     {trace.get('path')} · {trace.get('records', 0)} call(s),"
            f" {trace.get('bytes', 0):,} bytes  (raw zone; `python3 -m ingest relabel`)"
        )


def build_parser(prog: str = "megaspeed-scrape") -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog=prog,
        description="Scrape a source, classify + pseudonymise it, and write a transfer bundle (.tgz).",
    )
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--live", action="store_true", help="call the real Bitbucket DC REST API")
    mode.add_argument("--fixture", action="store_true", help="scrape synthetic data (no credentials)")
    mode.add_argument("--fixture-file", metavar="PATH", help="scrape a committed fixture bundle")
    mode.add_argument("--hans-scrape", metavar="DIR", default=None,
                      help="import a hans scrape directory (REST dumps + git mirror) offline;"
                           f" also MEGASPEED_HANS_SCRAPE ({HANS_ENV})")
    ap.add_argument("--github", action="store_true",
                    help="scrape the GitHub PR side (prd/104): MEGASPEED_GH_REPOS + "
                         "MEGASPEED_GH_TOKEN, or --repo owner/repo")
    ap.add_argument("--since", default=None, metavar="YYYY-MM-DD",
                    help="GitHub only: skip PRs created before this date")
    ap.add_argument("--jira", action="store_true",
                    help="scrape Jira (Epic/Story/Sprint + worklogs) instead of Bitbucket")
    ap.add_argument("--jira-cloud", action="store_true",
                    help="scrape Jira **Cloud** (v3 + Bearer PAT, prd/24) instead of DC;"
                         " implies --jira and reads MEGASPEED_JIRA_CLOUD_BASE_URL"
                         " + MEGASPEED_JIRA_CLOUD_TOKEN, or MEGASPEED_JIRA_CLOUD_USER"
                         " + MEGASPEED_JIRA_CLOUD_API_TOKEN (Basic)")
    ap.add_argument("--tempo", action="store_true",
                    help="read worklogs through the Tempo add-on instead of Jira's native"
                         " worklog (prd/30); implies --jira, and applies to --jira-cloud too")
    ap.add_argument("--sprints-only", dest="sprints_only", action="store_true",
                    help="--jira: refresh sprint metadata only -- each configured board's"
                         " sprints as SPRINT objects in a tiny bundle with no events and no"
                         " watermark move (prd/72); implies --jira")
    ap.add_argument("--keys-only", action="store_true",
                    help="hans only: keep only PRs carrying a ticket key from"
                         " MEGASPEED_TICKET_KEYS / MEGASPEED_TICKET_KEYS_FILE; drop"
                         " keyless PRs before activities and text classification")
    ap.add_argument("--project", action="append", default=None, metavar="KEY",
                    help="--jira: override the configured Jira projects (repeatable)")
    ap.add_argument("--team", action="append", default=None, metavar="NAME",
                    help="--jira: scrape only the issues carrying one of these team values in"
                         " the team field (repeatable; prd/66). AND-ed with keys/epics/projects")
    ap.add_argument("--team-field", default=None, metavar="NAME|ID",
                    help="--jira: the team field's name or id (default: discover the field"
                         " named 'Team'; see `python3 -m ingest.jira_fields --list`)")
    ap.add_argument("--limit", type=int, default=None, metavar="N",
                    help="--jira: read at most N issues; --github: examine at most N PR "
                         "list rows (a row is not necessarily a kept PR)")
    ap.add_argument("--out", default=None, metavar="PATH.tgz",
                    help=f"bundle to write (default {DEFAULT_OUT}, or {DEFAULT_JIRA_OUT} for --jira)")
    ap.add_argument("--state-dir", default=None, metavar="DIR",
                    help="watermark cursor + identity map (default: next to --out, <out>.state/)")
    ap.add_argument("--identity", default=None, metavar="PATH",
                    help="raw-zone identity map to use instead of <state-dir>/identity.json")
    ap.add_argument("--overlap-hours", type=int, default=DEFAULT_OVERLAP_HOURS, metavar="N",
                    help=f"re-emit this far before the watermark (default {DEFAULT_OVERLAP_HOURS})")
    ap.add_argument("--checkpoint-every", type=int, default=DEFAULT_CHECKPOINT_EVERY, metavar="N",
                    help="checkpoint the new rows + cursors every N kept PRs, and at every"
                         f" repo boundary (default {DEFAULT_CHECKPOINT_EVERY}; 0 disables)")
    ap.add_argument("--allow-partial", "--force", dest="allow_partial", action="store_true",
                    help="write the bundle even when the run looks implausibly partial"
                         " (few PRs vs the previous run); without it a suspicious run exits 3")
    ap.add_argument("--no-source-check", action="store_true",
                    help="skip the quiescence guard (the per-repo newest-PR re-read that"
                         " notices a source changing mid-scrape)")
    ap.add_argument("--full", action="store_true", help="ignore the watermark and re-scrape everything")
    ap.add_argument("--no-prefilter", action="store_true",
                    help="fetch every PR's commits before filtering (old, slower path; prd/14)")
    ap.add_argument("--no-push-class", action="store_true",
                    help="skip the deterministic push_class (no local git cache; prd/16)")
    ap.add_argument("--no-text-classify", action="store_true",
                    help="skip comment/description classification (no local LLM; prd/16)")
    ap.add_argument("--text-backend", choices=("ollama", "mock"), default=None,
                    help="classifier for comment text (default: mock for --fixture, ollama for --live)")
    ap.add_argument("--llm-url", default=None, metavar="URL",
                    help="local Ollama base URL (default MEGASPEED_LLM_URL, "
                         f"{classify.DEFAULT_URL})")
    ap.add_argument("--llm-model", default=None, metavar="MODEL",
                    help=f"local Ollama model (default MEGASPEED_LLM_MODEL, {classify.DEFAULT_MODEL})")
    ap.add_argument("--llm-workers", type=int, default=None, metavar="N",
                    help="in-flight classification requests per PR (default"
                         f" MEGASPEED_LLM_WORKERS, {classify.DEFAULT_WORKERS});"
                         " 1 restores the strictly serial client")
    ap.add_argument("--llm-think", dest="llm_think", action="store_true", default=None,
                    help="let the model think and keep the deliberation in the trace"
                         " (the default; a thinking model spends extra tokens/time)")
    ap.add_argument("--no-llm-think", dest="llm_think", action="store_false",
                    help="send think:false for throughput (the JSON labels do not need"
                         " the reasoning; the trace then has no thinking text)")
    ap.add_argument("--no-llm-trace", action="store_true",
                    help="do not write <state-dir>/classify-trace.jsonl (the raw-zone"
                         " record of every model call that `ingest relabel` replays)")
    ap.add_argument("--classify-cache", default=None, metavar="PATH",
                    help="digest-keyed label cache shared with `ingest relabel`"
                         " (default <state-dir>/classify-cache.jsonl); a hit costs no"
                         " model call and is still written to the trace (prd/74)")
    ap.add_argument("--no-classify-cache", action="store_true",
                    help="do not read or write the label cache")
    ap.add_argument("--progress-interval", type=float, default=None, metavar="SECONDS",
                    help="progress line on stderr every N seconds; 0 disables"
                         f" (default {DEFAULT_PROGRESS_INTERVAL:g})")
    ap.add_argument("--quiet", action="store_true",
                    help="no progress lines on stderr (the final summary still prints)")
    ap.add_argument("--n", type=int, default=None,
                    help="fixture PRs to generate (default 50); with --fixture-file or"
                         " --hans-scrape, cap how many PRs are read")
    ap.add_argument("--seed", type=int, default=None)
    ap.add_argument("--config", default=None, help="runtime config TOML (non-secret)")
    ap.add_argument("--repo", action="append", default=None, metavar="PROJECT/REPO",
                    help="override configured repos (repeatable)")
    ap.add_argument("--probe", action="store_true",
                    help="--live only: read-only diagnostics, write no bundle")
    ap.add_argument("--probe-bypass-filter", action="store_true", help="probe only: map the reducer in memory")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    ap.add_argument("--version", action="version", version=f"megaspeed-scrape {__version__}")
    return ap


def main(argv: list[str] | None = None) -> int:
    # Windows consoles (and redirected pipes) default to a legacy code page; the
    # scrape report and progress lines contain '·', '—', '≥', '…'.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    ap = build_parser()
    args = ap.parse_args(argv)

    # prd/31: the offline Bitbucket source can come from the environment, the
    # same way credentials and the repo list do (the airgapped artifact ships
    # no config file). An explicit source flag always wins over the default.
    if not (
        args.hans_scrape or args.live or args.fixture or args.fixture_file
        or args.probe or args.sprints_only or args.github
    ):
        args.hans_scrape = os.environ.get(HANS_ENV, "").strip() or None

    if not (
        args.live or args.fixture or args.fixture_file or args.probe
        or args.hans_scrape or args.sprints_only or args.github
    ):
        # No default: a scraper that silently generated synthetic data would be
        # a nasty surprise in an airgapped run.
        ap.error(
            "choose a source: --live, --fixture, --fixture-file PATH,"
            f" --hans-scrape DIR ({HANS_ENV}), --github or"
            " --jira/--jira-cloud (optionally --sprints-only)"
        )
    if args.n is not None and args.n < 1:
        print(f"--n must be at least 1 (got {args.n})", file=sys.stderr)
        return 2
    if args.overlap_hours < 0:
        print("--overlap-hours must be >= 0", file=sys.stderr)
        return 2
    if args.limit is not None and args.limit < 1:
        print(f"--limit must be at least 1 (got {args.limit})", file=sys.stderr)
        return 2
    if args.progress_interval is not None and args.progress_interval < 0:
        print("--progress-interval must be >= 0 (0 disables)", file=sys.stderr)
        return 2
    if args.checkpoint_every < 0:
        print("--checkpoint-every must be >= 0 (0 disables)", file=sys.stderr)
        return 2
    if args.sprints_only:
        # prd/72: a sprint-only refresh is a Jira read (DC or Cloud). Promote it
        # before any source setup below, so `--sprints-only` alone never falls
        # through to the fixture branch (or builds a hans transport it will not
        # use).
        args.jira = True
        if args.probe:
            print("--probe and --sprints-only are different reads: pick one", file=sys.stderr)
            return 2
        if args.tempo:
            print("--sprints-only reads no worklogs, so --tempo does nothing", file=sys.stderr)
            return 2

    try:
        cfg = load_config(args.config)
    except SystemExit as exc:  # config.py reports operator errors this way
        print(str(exc.code) if exc.code not in (0, None) else "bad configuration", file=sys.stderr)
        return 2
    if args.repo:
        repos = []
        for item in args.repo:
            project, _, repo = item.partition("/")
            if not project or not repo:
                print(f"bad --repo {item!r}, expected PROJECT/REPO", file=sys.stderr)
                return 2
            repos.append((project, repo))
        # prd/104: the two forges are separate scopes, never a merged one.
        if args.github:
            cfg.gh_repos = tuple(repos)
        else:
            cfg.repos = repos
    if args.since:
        if not args.github:
            print("--since is a GitHub option (--github)", file=sys.stderr)
            return 2
        cfg.gh_since = str(args.since).strip()
    if args.github and args.hans_scrape:
        print("--github and --hans-scrape read different forges: pick one", file=sys.stderr)
        return 2
    if args.github and args.no_prefilter:
        # The GitHub source is ticket-filtered by contract: only a *capture*
        # (``hans``) is its own scope, so a bundle of keyless PRs is refused by
        # the import gate. Failing here beats producing an artifact that can
        # never be imported.
        print(
            "--no-prefilter is not available for --github: only a capture is"
            " repo-scoped, and a GitHub bundle with keyless PRs is refused by the"
            " import gate (set MEGASPEED_TICKET_PROJECTS/KEYS to the tenant's scope)",
            file=sys.stderr,
        )
        return 2
    # prd/66: --team / --team-field override the environment for one run.
    if args.team:
        try:
            cfg.jira_teams = parse_teams(args.team)
        except SystemExit as exc:
            print(str(exc.code) if exc.code not in (0, None) else "bad --team", file=sys.stderr)
            return 2
    if args.team_field:
        cfg.jira_team_field = str(args.team_field).strip()
    if args.no_prefilter:
        cfg.prefilter = False
    if args.no_push_class:
        cfg.push_class = False
    if args.no_text_classify:
        cfg.text_classify = False
    if args.text_backend:
        cfg.text_backend = args.text_backend
    if args.llm_url:
        cfg.llm_url = args.llm_url
    if args.llm_model:
        cfg.llm_model = args.llm_model
    if args.llm_workers is not None:
        cfg.llm_workers = max(1, int(args.llm_workers))
    if args.llm_think is not None:
        cfg.llm_think = bool(args.llm_think)
    if args.no_llm_trace:
        cfg.classify_trace = False

    # prd/31: the hans scrape names its own project/repo, and needs no
    # credentials and no server -- the transport reads the capture on disk.
    hans: HansTransport | None = None
    if args.hans_scrape and not (args.jira or args.jira_cloud):
        try:
            hans = HansTransport(args.hans_scrape)
        except BitbucketError as exc:
            print(f"hans scrape error: {exc}", file=sys.stderr)
            return 2
        if not args.repo:
            cfg.repos = [(hans.project, hans.repo)]
        if args.keys_only:
            # prd/31: a capture is normally its own scope, so a keyless PR is
            # kept. --keys-only restores the usual ticket scope: a PR with no
            # key in the configured set is dropped *before* activities/text are
            # read, which is what turns a 10k-PR repo capture into the team's
            # few thousand PRs.
            if not cfg.ticket_keys:
                print(
                    "--keys-only needs MEGASPEED_TICKET_KEYS or"
                    " MEGASPEED_TICKET_KEYS_FILE (the keys to keep)",
                    file=sys.stderr,
                )
                return 2
            hans.unscoped = False
        # Offline: there is no local LLM next to an airgapped capture, and the
        # deterministic mock is the same classifier the fixture path uses.
        if not cfg.text_backend:
            cfg.text_backend = "mock"
        if not hans.mirror_available:
            why = "git is not installed" if not hans.git else f"no bare repo at {hans.mirror}"
            print(
                f"warning: {hans.root}: {why} -- PR commits, push_class and diff"
                " size cannot be derived",
                file=sys.stderr,
            )
    elif args.keys_only:
        print("--keys-only is a --hans-scrape option", file=sys.stderr)
        return 2

    if args.jira_cloud:
        # prd/24: one source, two shapes. ``--jira-cloud`` is a Jira scrape with
        # the Cloud adapter, so every downstream flag (--project, --limit, ...)
        # means the same thing.
        args.jira = True
    if args.tempo:
        # prd/30: Tempo is a Jira add-on, so ``--tempo`` implies a Jira scrape.
        # With ``--jira-cloud`` it reads Tempo Cloud instead of Tempo DC.
        args.jira = True

    seed = args.seed if args.seed is not None else cfg.seed
    generate_n = args.n if args.n is not None else 50
    out = Path(args.out).expanduser() if args.out else Path(
        DEFAULT_JIRA_OUT if args.jira else DEFAULT_OUT
    )
    state_dir = Path(args.state_dir).expanduser() if args.state_dir else default_state_dir(out)

    # Progress goes to stderr only, so a piped --json report stays machine
    # readable (prd/14 "Progress reporting").
    interval = 0.0 if args.quiet else (
        args.progress_interval
        if args.progress_interval is not None
        else cfg.progress_interval
    )
    progress = ProgressReporter(interval=interval)

    # prd/101 §4: name the target before the work. A database that belongs to a
    # different tenant than MEGASPEED_TENANT names is refused here, before any
    # request is made or bundle is written.
    prov = cli_provenance(
        cfg, config_arg=args.config, state_dir=state_dir, identity_path=args.identity
    )
    if args.github:
        # prd/104 §7 / prd/101 §4: name the forge, its scope and whether a token
        # is present -- never the token.
        prov["github"] = {
            "base_url": cfg.gh_base_url,
            "api_version": cfg.gh_api_version,
            "repos": [f"{owner}/{repo}" for owner, repo in cfg.gh_repos],
            "since": cfg.gh_since or None,
            "concurrency": cfg.gh_concurrency,
            "token": "present" if cfg.has_github_credentials else "absent",
            "ref_digest_repo": cfg.ref_digest_repo or None,
        }
    problem = provenance_problem(prov)
    if problem:
        print(problem, file=sys.stderr)
        return 2
    if not args.json:
        print_provenance(prov)
        print()

    if args.jira:
        from .jira import JiraError
        from .scrape_jira import scrape as scrape_jira
        from .scrape_jira import scrape_sprints

        projects = None
        if args.project:
            projects = tuple(str(p).strip().upper() for p in args.project if str(p).strip())
        try:
            if args.probe:
                if args.jira_cloud and not cfg.jira_cloud_base_url:
                    print("--jira-cloud --probe needs MEGASPEED_JIRA_CLOUD_BASE_URL", file=sys.stderr)
                    return 2
                if not args.jira_cloud and not cfg.jira_base_url:
                    print("--jira --probe needs MEGASPEED_JIRA_BASE_URL", file=sys.stderr)
                    return 2
                transport, _source, _limit, client = _jira_transport(cfg, args)
                return _jira_probe(
                    cfg, transport, args.json, client=client, projects=projects,
                    meta=prov,
                )
            transport, source, limit, client = _jira_transport(cfg, args)
            if args.sprints_only:
                # prd/72: no watermark, no issue state, no identity save -- a
                # metadata refresh writes one small tgz and nothing else.
                report = scrape_sprints(
                    cfg,
                    transport,
                    source,
                    out=out,
                    projects=projects,
                    progress=progress,
                    client=client,
                )
            else:
                report = scrape_jira(
                    cfg,
                    transport,
                    source,
                    out=out,
                    state_dir=state_dir,
                    limit=limit,
                    overlap_hours=args.overlap_hours,
                    full=args.full,
                    identity_path=args.identity,
                    progress=progress,
                    projects=projects,
                    checkpoint_every=args.checkpoint_every,
                    client=client,
                )
        except (JiraError, BitbucketError) as exc:
            print(f"jira error: {exc}", file=sys.stderr)
            return 2
        except SystemExit as exc:
            print(str(exc.code) if exc.code not in (0, None) else "bad configuration", file=sys.stderr)
            return 2
        report.setdefault("meta", prov)
        if args.json:
            print(json.dumps(report, indent=2, default=str))
        else:
            if report.get("mode") == "sprint-refresh":
                _print_sprint_refresh(report)
            else:
                _print_jira_scrape(report)
            print(f"\nnext           python3 -m ingest import {report['bundle']}")
        return 0

    if args.github:
        if not cfg.gh_repos:
            print(
                "no GitHub repos configured: set MEGASPEED_GH_REPOS=owner/repo,owner/repo"
                " (or --repo owner/repo)",
                file=sys.stderr,
            )
            return 2
        from .github import GithubError, HttpGithubTransport

        transport = HttpGithubTransport(cfg.gh_base_url, token=cfg.gh_token)
        try:
            report = scrape(
                cfg, transport, "github",
                out=out,
                state_dir=state_dir,
                limit=args.limit,
                overlap_hours=args.overlap_hours,
                full=args.full,
                identity_path=args.identity,
                progress=progress,
                push_classifier=None,
                classify_cache=args.classify_cache,
                use_classify_cache=not args.no_classify_cache,
                checkpoint_every=args.checkpoint_every,
                verify_quiet=False if args.no_source_check else None,
            )
        except GithubError as exc:
            print(f"github error: {exc}", file=sys.stderr)
            return 2
        report.setdefault("meta", prov)
        if args.json:
            print(json.dumps(report, indent=2, default=str))
        else:
            _print_scrape(report)
            print(f"\nnext           python3 -m ingest import {report['bundle']}")
        return _partial_exit(report, allow_partial=args.allow_partial)

    if not cfg.repos:
        print(
            "no repos configured: set MEGASPEED_REPOS=PROJECT/REPO,PROJECT/REPO"
            " (or --repo) for the Bitbucket scrape",
            file=sys.stderr,
        )
        return 2

    try:
        if args.live or args.probe:
            if not cfg.base_url:
                print("live mode needs MEGASPEED_BB_BASE_URL (and MEGASPEED_BB_TOKEN)", file=sys.stderr)
                return 2
            if args.probe:
                return _probe(cfg, args.json, args.probe_bypass_filter, meta=prov)
            transport = HttpTransport(
                cfg.base_url, token=cfg.auth_token, user=cfg.auth_user, password=cfg.auth_password
            )
            transport.check()
            source = "bitbucket-dc"
        elif hans is not None:
            # prd/31: the Bitbucket half, read from the capture on disk. The
            # bundle is the normal one, so the import path does not change; the
            # source label is ``hans`` because a capture is repo-scoped (a PR
            # without a ticket key is real data, see store.REPO_SCOPED_SOURCES).
            transport = hans
            source = "hans"
        else:
            from . import fixtures as fixtures_mod

            path = Path(args.fixture_file).expanduser() if args.fixture_file else cfg.fixture_path
            bundle = json.loads(path.read_text()) if path and path.exists() else fixtures_mod.generate(
                n=generate_n, seed=seed
            )
            transport = FixtureTransport(bundle)
            source = "fixture"
            if args.fixture_file and args.n is not None:
                available = sum(
                    len(repo.get("pull_requests") or [])
                    for project in bundle.get("projects", [])
                    for repo in project.get("repos", [])
                )
                if args.n > available:
                    print(
                        f"warning: --n {args.n} exceeds the {available} PR(s) in {args.fixture_file};"
                        f" reading all {available}",
                        file=sys.stderr,
                    )

        report = scrape(
            cfg,
            transport,
            source,
            out=out,
            state_dir=state_dir,
            limit=_scrape_limit(args, hans),
            overlap_hours=args.overlap_hours,
            full=args.full,
            identity_path=args.identity,
            progress=progress,
            # prd/31: the mirror answers push_class/diff size in place; a capture
            # is a static snapshot, so the quiescence guard has nothing to say.
            push_classifier=(
                gitclass.PushClassifier.for_mirror(hans.mirror)
                if hans is not None and cfg.push_class
                else None
            ),
            classify_cache=args.classify_cache,
            use_classify_cache=not args.no_classify_cache,
            checkpoint_every=args.checkpoint_every,
            verify_quiet=False if (args.no_source_check or hans is not None) else None,
        )
    except BitbucketError as exc:
        print(f"bitbucket error: {exc}", file=sys.stderr)
        return 2

    if hans is not None:
        # Provenance for the report: which capture produced this bundle. The
        # bundle's own ``source`` is ``hans`` (repo-scoped: see prd/31).
        report["hans_scrape"] = hans.report()

    report.setdefault("meta", prov)
    if args.json:
        print(json.dumps(report, indent=2, default=str))
    else:
        _print_scrape(report)
        print(f"\nnext           python3 -m ingest import {report['bundle']}")
    return _partial_exit(report, allow_partial=args.allow_partial)


def _partial_exit(report: dict, *, allow_partial: bool) -> int:
    """Warn about a partial-looking run; exit non-zero unless overridden.

    A bundle that is *valid* but implausibly small used to exit 0, so a run that
    saw 5 PRs where the previous one saw 400 looked like success and became the
    new baseline. Failures (PRs skipped after a 404/reset) are always warned
    about; the size heuristic decides the exit code.
    """
    partial = report.get("partial") or {}
    for failure in partial.get("failures") or []:
        if failure.get("pr_id") is None:
            # A repo the token cannot read (404/403): the failure is the repo,
            # not a PR in it (``--full`` or a fixed scope re-walks it).
            print(
                f"warning: skipped {failure.get('repo')} (the repo could not be"
                f" read): {failure.get('error')}",
                file=sys.stderr,
            )
            continue
        print(
            f"warning: skipped {failure.get('repo')}#{failure.get('pr_id')}:"
            f" {failure.get('error')}",
            file=sys.stderr,
        )
    if report.get("prs_failed"):
        print(
            f"warning: {report['prs_failed']} PR(s)/repo(s) could not be fetched and"
            " were skipped (they are not marked done; the next run retries them)",
            file=sys.stderr,
        )
    for reason in partial.get("reasons") or []:
        print(
            f"warning: {reason.get('repo')}: {reason.get('reason')}"
            f" -- {reason.get('detail')}",
            file=sys.stderr,
        )
    if report.get("source_moved"):
        print(
            "warning: the source changed during the scrape: "
            + ", ".join(report["source_moved"])
            + " (a corpus rebuild must not run concurrently with a scrape)",
            file=sys.stderr,
        )
    if report.get("prs_failed") and not allow_partial:
        # A PR that could not be read is a hole in the history, not a warning:
        # its cursor was not written, so the next run heals it -- but this run's
        # exit code must not say "done" (prd/104 phase-1 review F2).
        print(
            f"error: {report['prs_failed']} PR(s) could not be read at all; they are"
            " not cursored and the next run re-reads them. Fix the cause (see the"
            " failures above) and re-run, or pass --allow-partial/--force to accept"
            " a bundle with holes.",
            file=sys.stderr,
        )
        return 4
    if partial.get("suspicious") and not allow_partial:
        print(
            "error: this run looks partial (see the warnings above), so the bundle is"
            " probably missing PRs; the state cursors were advanced anyway.\n"
            "       re-run with --full to re-read everything, or pass"
            " --allow-partial/--force to accept it",
            file=sys.stderr,
        )
        return 3
    return 0


__all__ = ["DEFAULT_JIRA_OUT", "DEFAULT_OUT", "build_parser", "main", "REPO_ROOT"]
