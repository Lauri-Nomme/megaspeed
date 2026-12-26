"""The tool-facing digests (prd/95): one small envelope per question.

A digest is **composition, not a projection**: every number here comes from the
analysis function the page for the same question already calls — the verdict,
the ranked rules, ``cycle_time``, ``flow_efficiency``,
``waiting_time_decomposition``, the epic/sprint/ticket payloads, the delivery
list, the queues and aging views. This module only chooses what to keep, ranks
the rows, and writes the one-sentence ``answer``; it never re-derives a metric.
That is the contract prd/95 §"What follows for the API" makes non-negotiable:
a tool answer and a screen cannot disagree because they are the same function.

The envelope (prd/95 §"The envelope") is fixed::

    {ok, as_of, tenant, window: {days, label}, hours_mode, answer,
     kpis: [{label, value, unit, n}], rows: [...], rows_total,
     caveats: [...], gaps: [{field, why}]}

Rules enforced here, in code rather than in prose:

* ``answer`` contains no number that is not in ``kpis``/``rows`` — the sentence
  is assembled from the same values the reader can see (``_k`` / ``rows``).
* a percentage kpi always carries ``n``; a duration kpi is read against
  ``hours_mode`` (wall-clock or the tenant's business calendar).
* ``rows`` is the top-N list and ``rows_total`` is the honest population, so a
  truncated list never hides how much it left out.
* ``gaps`` names a field the store cannot answer (targets, links, the
  assignee/reporter split, titles) instead of fabricating a ``null`` value.
* every payload is trimmed to **4096 bytes** by dropping tail rows — never a
  number, never a kpi, never the answer.

The module is pure: the server builds the cached analysis bundle once and passes
the already-computed page payloads / ``court`` / ``jira`` in.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

from analysis import jira as jira_analysis
from analysis import query_facts as query_view
from analysis import rules as insights_rules
from analysis import stability as stability_view
from analysis import verdict as verdict_analysis
from server import rust_compute
from analysis.effort import ACTIVE_PHASES
from analysis.vocabulary import SYNTHETIC
from ingest.store import iso

#: prd/95: every digest is ≤ 16 KB — the plugin's own response cap is the same
#: number (`deploy/opencode-plugin/lib/client.js` DIGEST_CAP), so a digest that
#: passed here cannot be silently truncated there.
BUDGET_BYTES = 16 * 1024

#: The previous-window delta needs this many merged PRs before it is quoted.
#: Below it the digest states the population and the minimum instead of a
#: difference between two noisy samples (prd/95 Q6).
MIN_DELTA_N = 5



# --------------------------------------------------------------------------- #
# small, shared helpers
# --------------------------------------------------------------------------- #
def render(payload: dict) -> str:
    """The exact bytes ``JSONResponse`` will send (compact, UTF-8, no ASCII escape)."""
    return json.dumps(
        payload, ensure_ascii=False, allow_nan=False,
        separators=(",", ":"),
    )


def size(payload: dict) -> int:
    return len(render(payload).encode("utf-8"))


def _stability(path, tenant, court, jira, window, paths=None):
    """The stability strip from the extension; a refusal raises.

    ``path is None`` is the *reference* mode the cross-engine tests use (no
    store, the Python view as the oracle). Every route passes a store, so a
    refusal there is a 503, never a Python strip. ``paths`` is the caller's
    ``rust_compute.Paths`` (the route's effective calendar/tenants dirs).
    """
    if path is None:
        return stability_view.payload(court, jira, window)
    return rust_compute.stability(
        window=window, tenant=tenant, path=path, paths=paths,
    )


def _batched(path, tenant, names, window, paths=None):
    """The ported metric blocks over one window; a refusal raises.

    ``path is None`` is the reference mode (see :func:`_stability`): the
    callers then compute the Python blocks, which is what the cross-engine
    tests compare. A route always passes the store.
    """
    if path is None:
        return None
    return rust_compute.metrics(
        names=names, tenant=tenant, path=path, window=window, paths=paths,
    )


def window_label(days: float | None) -> str:
    """A human window label that matches the number in ``window.days``."""
    if days is None:
        return "all"
    days = float(days)
    if days <= 0:
        # ``days=0`` is the analysis layer's smallest window (``_days`` clamps
        # it to 0.1 day); "1 day" was a lie and "all" would be a bigger one.
        return "0 days"
    if days <= 1.5:
        return "1 day"
    if days < 13:
        return f"{round(days):g} days"
    if days < 60:
        return f"{round(days / 7):g} weeks"
    if days <= 370:
        return f"{round(days / 30):g} months"
    # Only ``days=None`` is "all". An explicit window keeps a label that
    # matches its own number: ``days=3650`` said "all" while the answer said
    # "the last 3650 days" — two statements of the same window (round 2).
    return f"{round(days):g} days"


def _window(days: float | None) -> dict:
    return {"days": None if days is None else round(float(days), 1),
            "label": window_label(days)}


def _scope_phrase(days: float | None, scope: str | None = None) -> str:
    """The window clause every answer ends with (M2).

    A five-year total must never read as "this week": the sentence says
    "all time", "the last 28 days" or the digest's own scope word ("store-wide"
    for the consistency checks).
    """
    if scope:
        return f"Window: {scope}."
    if days is None:
        return "Window: all time."
    value = float(days)
    return f"Window: the last {value:g} day{'' if value == 1 else 's'}."


def _k(label: str, value, unit: str, n) -> dict:
    """One kpi: the value, its unit and the population it was measured over."""
    return {"label": label, "value": value, "unit": unit, "n": int(n or 0)}


def _r(value, digits: int = 2):
    return None if value is None else round(float(value), digits)


def _pct(fraction, digits: int = 1):
    return None if fraction is None else round(float(fraction) * 100.0, digits)


def _median(values) -> float | None:
    ordered = sorted(float(value) for value in values if value is not None)
    if not ordered:
        return None
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2.0


def _fmt(value) -> str:
    """Format a number the way an answer quotes it (no trailing ``.0``)."""
    number = float(value)
    if number == int(number):
        return str(int(number))
    return f"{number:.2f}".rstrip("0").rstrip(".")


def _things(n, one: str, many: str | None = None) -> str:
    """`1 Done ticket`, `2 Done tickets` — a count and its noun, agreed.

    Answers quote counts next to nouns, and ``1 tickets`` is the kind of slip
    that makes a digest read as generated rather than measured. ``many`` is for
    nouns that do not pluralise with a bare ``s`` (``entry``/``entries``).
    """
    count = int(n)
    return f"{_fmt(count)} {one if count == 1 else (many or one + 's')}"


def _top(text: str, limit: int = 160) -> str:
    """Trim free prose to a caveat-sized sentence, never a number-bearing kpi."""
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _verdict_note(verdict: dict) -> str:
    """The verdict's own note, with its one-character pluralisation slip fixed.

    ``analysis.verdict`` builds ``"N completed storie" + ("s" if n != 1 else
    "y")``, which spells "storiey" for a single story. The digest is the copy
    the model reads, so it normalises the word here rather than repeating the
    typo (the analysis module is out of this change's scope).
    """
    return _top(str(verdict.get("note") or "").replace("storiey", "story"))


#: prd/104: which forges a store holds, and what that does to a metric whose
#: meaning changes with the source. The mirror of ``store_gaps``: a gap is "the
#: store cannot answer", this is "the store answers two different questions".
#:
#: Every sentence is behavioural — a reader can act on it — and none of them
#: names a product. A caveat that cannot change a decision is noise, so
#: ``pr_size`` and ``cycle`` get none: their definitions did not move.
#:
#: The unit here is the **forge**, not the source label: ``hans`` is an offline
#: capture of the same forge as ``bitbucket-dc``, ``fixture`` is the same shape
#: generated for tests and the bench, and the ``jira-*`` sources carry no PRs at
#: all. Counting sources instead calls a one-forge store "mixed" and withholds
#: deltas that are perfectly comparable.
PR_FORGE: dict[str, str] = {
    "bitbucket-dc": "bitbucket",
    "hans": "bitbucket",
    "fixture": "bitbucket",
    "github": "github",
}


def pr_forges(court) -> frozenset[str]:
    """The forges this store's *PRs* were read from (§8.8's real question)."""
    sources = getattr(court, "sources", frozenset()) or frozenset()
    return frozenset(PR_FORGE[source] for source in sources if source in PR_FORGE)


def _rounds_delta_withheld(court) -> bool:
    """Refuse the review-round delta only when two forges are really present.

    A round is a push after the first review plus an unapproval; how a push
    interacts with an approval is a repository setting, so the *definition* is
    only comparable within one forge. Two source labels for one forge (a live
    scrape and an offline capture of it) do not make that true.
    """
    return len(pr_forges(court)) > 1


def source_gaps(court) -> list[dict]:
    sources = getattr(court, "sources", frozenset()) or frozenset()
    if "github" not in sources:
        return []
    gaps: list[dict] = [
        {
            "field": "push history",
            "why": (
                "a push-derived count is a floor wherever this store was read "
                "from the newer forge: a force push there is an exact event "
                "with both heads, while a fast-forward push is only seen as a "
                "head change between runs, so the pushes it hides are unknown"
            ),
        },
        {
            "field": "review rounds",
            "why": (
                "a round is a push after the first review plus an unapproval "
                "that was not caused by one; only a repository configured to "
                "dismiss stale approvals resets an approval on a push, so a "
                "round count from the newer forge is a floor there, and a "
                "window that spans both forges is read per forge rather than "
                "as one trend"
            ),
        },
        {
            "field": "first review",
            "why": (
                "time to first review is measured from PR creation, and the "
                "newer forge can keep a PR unreviewable for a while (opened as "
                "a draft, made ready later), so the cohort that could have been "
                "reviewed is smaller on that side and the two sides of a change "
                "are not one cohort"
            ),
        },
    ]
    gaps.append(_approval_loss_gap(court))
    return gaps


def _approval_loss_gap(court) -> dict:
    """Is approval loss measurable on this repo, or only on the older side?"""
    facts = getattr(court, "source_facts", {}) or {}
    github = facts.get("github") or {}
    measured = int(github.get("measured_runs") or 0)
    without = github.get("pushes_without_dismissal")
    if not measured or without is None:
        why = (
            "a rate that spans the change compares two repository settings "
            "rather than two behaviours, and this store's runs did not record "
            "whether the newer side dismisses stale approvals — re-scrape to "
            "measure it before quoting a cross-forge rate"
        )
    elif without:
        why = (
            f"{_fmt(without)} push(es) were seen on the newer side with no "
            "review dismissal beside them, so that repository probably keeps "
            "approvals through a push: approval loss is not measurable there, "
            "and a rate that includes it understates loss"
        )
    else:
        why = (
            "every push on the newer side came with a review dismissal, so "
            "approval loss is measurable there and the two sides can be "
            "compared"
        )
    return {"field": "approval loss", "why": why}


def store_gaps(jira) -> list[dict]:
    """The store fields the API cannot answer yet (prd/95's data gaps).

    Every digest carries these, so a model learns the boundary once instead of
    guessing an owner, a target or a dependency. A field that *is* present is
    not listed — the gap is about the store, not a permanent disclaimer.
    """
    stories = list(getattr(jira, "stories", ()) or ())
    epics = dict(getattr(jira, "epic_objects", {}) or {})
    gaps: list[dict] = []
    targets = any(getattr(story, "target_end", None) for story in stories) or any(
        (epic or {}).get("target_end") for epic in epics.values()
    )
    if not targets:
        gaps.append({"field": "target_end", "why": "not ingested yet"})
    links = any(
        getattr(story, "links_out", ()) or getattr(story, "links_in", ())
        for story in stories
    ) or any(
        (epic or {}).get("links_out") or (epic or {}).get("links_in")
        for epic in epics.values()
    )
    if not links:
        gaps.append({"field": "links", "why": "not ingested yet"})
    split = any(getattr(story, "owner_kind", None) for story in stories) or any(
        (epic or {}).get("owner_kind") for epic in epics.values()
    )
    if not split:
        gaps.append({"field": "assignee", "why": "not split from reporter yet"})
    gaps.append(
        {"field": "titles", "why": "never in the API by design; use titles_csv"}
    )
    return gaps


def _envelope(*, tenant: str, court, days: float | None, answer: str,
              kpis: list[dict], rows: list[dict], rows_total: int,
              caveats: list[str], gaps: list[dict],
              scope: str | None = None, window: dict | None = None,
              rows_total_shown: bool = False, extra: dict | None = None) -> dict:
    # M2: the answer always names its window, so a store-wide total is never
    # read as "this week". ``scope`` overrides the phrase for hygiene's
    # store-wide checks; ``window`` overrides the envelope's own window block.
    answer = f"{answer} {_scope_phrase(days, scope)}".strip()
    payload = {
        "ok": True,
        "as_of": iso(court.snapshot),
        "tenant": tenant,
        "window": window if window is not None else _window(days),
        "hours_mode": court.hours_mode,
        "answer": answer,
        # a percentage/duration kpi without a value is not a measurement; keep
        # the entry (the label is the gap) but let ``value: null`` say so.
        "kpis": [kpi for kpi in kpis if kpi is not None],
        "rows": rows,
        "rows_total": int(rows_total),
        "caveats": [c for c in caveats if c],
        "gaps": _dedupe_gaps(gaps),
    }
    if extra:
        # prd/100: the clock and cohort blocks travel with the envelope so a
        # closed sprint's "as of close" KPIs sit beside its "as of now" rows.
        payload.update(extra)
    payload = _fit(payload)
    if rows_total_shown:
        # M8: hygiene's ``rows_total`` is the number of rows the reader got,
        # with each kind's population in ``kpis`` beside it.
        payload["rows_total"] = len(payload["rows"])
    return payload


def _dedupe_gaps(gaps: list[dict]) -> list[dict]:
    """One entry per field; the first (most specific) reason wins."""
    seen: set[str] = set()
    out: list[dict] = []
    for gap in gaps:
        field = str(gap.get("field") or "")
        if field in seen:
            continue
        seen.add(field)
        out.append(gap)
    return out


def _truncation_note(kept: int, total, budget: int) -> str:
    """The one sentence a truncated digest may never lose."""
    return (
        f"rows truncated to the top {kept} of {total} for the {budget // 1024} KB budget"
    )


def _cap_caveat(kept: int, total: int, noun: str, order: str) -> str | None:
    """State a page-level top-N slice, in the reader's sentence.

    ``rows_total`` is the population, but a model reading the digest never
    sees the page's ``[:N]``; a list shorter than its own total must say why.
    The budget fitter's own note (``_truncation_note``) is a different cut —
    this one is the route's deliberate order.
    """
    if total <= kept:
        return None
    return f"rows are {kept} of {total} {noun}, {order}"


def _fit(payload: dict, budget: int = BUDGET_BYTES) -> dict:
    """Drop tail rows until the payload fits; never drop a number or the answer.

    The truncation note is **budgeted for before it is written** and placed
    first in ``caveats``. Both halves matter: the note used to be appended last
    and the prose trim (which pops from the tail) removed it first, so a payload
    could lose 42 of its 50 rows and say nothing at all. A digest that is under
    budget and silent about what it dropped is worse than one that is honest and
    a few bytes over, so if the answer and kpis cannot fit beside the note the
    payload stays over budget with the note present.
    """
    rows = payload["rows"]
    total = payload["rows_total"]
    offered = len(rows)
    caveats = payload["caveats"]
    base = list(caveats)

    def place(kept: int) -> None:
        """Write the caveat list as it would be with ``kept`` rows kept."""
        note = [_truncation_note(kept, total, budget)] if kept < offered else []
        caveats[:] = note + base

    # Pop the tail until the payload *including the note it would need* fits:
    # the space for the last sentence is reserved before it is written, so the
    # note can never be the thing that pushes the payload over.
    while rows:
        place(len(rows))
        if size(payload) <= budget:
            break
        rows.pop()
    place(len(rows))

    # The answer and kpis are protected; caveats/gaps are prose and can shrink.
    # The note is at index 0, so a tail-pop reaches it only after every other
    # caveat is gone — and then stops, because it is the last one standing.
    while size(payload) > budget and len(caveats) > 1:
        caveats.pop()
    while size(payload) > budget and len(payload["gaps"]) > 1:
        payload["gaps"].pop()
    return payload


# --------------------------------------------------------------------------- #
# /api/digest/overview — Q1 (the constraint) and Q2 (the one thing)
# --------------------------------------------------------------------------- #
def _lever_row(suggestion: dict) -> dict:
    """One ranked lever, with its hours and the population they cover (M-4).

    ``impact_hours`` is the rule's **at-stake pool**: for ``sprint-on-time`` it
    is every closed sprint's late hours (``sprint_delivery.late_hours``), while
    ``sample`` is the cohort the evidence comes from — the worst sprint's
    committed stories. Pairing the pool total with that 15-story sample read as
    "15 stories cost 504,082.9 h". The row keeps the pool total under
    ``at_stake_hours`` and pairs ``hours`` with ``n`` and ``n_basis``.
    """
    evidence = suggestion.get("evidence") or {}
    at_stake = _r((suggestion.get("at_stake") or {}).get(
        "hours", suggestion.get("impact_hours")), 1)
    hours = at_stake
    n_basis = "the rule's own cohort"
    if suggestion.get("id") == "sprint-on-time":
        if evidence.get("late_hours") is not None:
            hours = _r(evidence.get("late_hours"), 1)
        n_basis = "the evidence sprint's committed stories"
    return {
        "id": suggestion.get("id"),
        "label": suggestion.get("title"),
        "hours": hours,
        "n": int(suggestion.get("sample") or 0),
        "n_basis": n_basis,
        "scope": suggestion.get("scope") or {"kind": "team"},
        "at_stake_hours": at_stake,
    }


def _lever_sentence(row: dict) -> str:
    """The top lever in words, naming the population its hours cover (M-4)."""
    at_stake = float(row.get("at_stake_hours") or 0.0)
    hours = row.get("hours")
    n = int(row.get("n") or 0)
    if hours is not None and at_stake - float(hours) > 0.05:
        where = (
            " in one sprint"
            if (row.get("scope") or {}).get("kind") == "sprint" else ""
        )
        return (
            f"{row.get('id')}: {_fmt(at_stake)} h at stake across the pool, with "
            f"evidence from {_things(n, 'story', 'stories')}{where}"
        )
    return f"{row.get('id')} at {_fmt(at_stake)} h"


def overview(*, tenant: str, court, verdict: dict, insights: dict, jira,
             days: float | None) -> dict:
    """The verdict's one constraint plus the top three ranked levers.

    ``verdict`` and ``insights`` are the page payloads verbatim (the same
    cached deterministic pass ``/api/verdict`` and ``/api/insights`` send), so
    the constraint hours, the cycle median, the efficiency and the %C&A are
    literally the page's numbers.
    """
    metrics = insights.get("metrics") or {}
    cycle = metrics.get("cycle_time") or {}
    flow = metrics.get("flow_efficiency") or {}
    yield_block = metrics.get("yield") or {}
    suggestions = list(insights.get("suggestions") or ())
    constraint = verdict.get("constraint") or {}
    # M1: below the statistical minimum the verdict says ``available: false``
    # and names the population it needs. The digest must not dress a pool up as
    # a verdict; the reason travels in the answer, caveats and gaps.
    available = verdict.get("available") is not False
    completed_n = max(
        (int(pool.get("n_completed") or 0) for pool in verdict.get("pools") or ()),
        default=0,
    )

    kpis = []
    if available and constraint:
        # m3: the removable number is live + tail, over two different
        # populations. Pair each half with its own n instead of reusing the
        # completed-story count for a live-PR figure.
        kpis.append(_k(
            "constraint live",
            _r(constraint.get("removable_now_hours")),
            "h", constraint.get("open_n"),
        ))
        kpis.append(_k(
            "constraint tail",
            _r(constraint.get("tail_hours")),
            "h", constraint.get("n_completed"),
        ))
    if not available:
        kpis.append(_k("completed stories", completed_n, "stories", completed_n))
    kpis.extend([
        _k("cycle median", _r(cycle.get("median_hours")), "h", cycle.get("n")),
        _k("flow efficiency", _pct(flow.get("aggregate_efficiency")), "%", flow.get("n")),
    ])
    # m3 (round 2): a null rolled yield over a real population is not a
    # measurement. Drop the kpi and carry the page's own reason in ``gaps``
    # instead of a bare null the model can only guess at.
    rolled_yield = _pct(yield_block.get("rolled"))
    rolled_gap = None
    if rolled_yield is None:
        rolled_gap = {
            "field": "rolled yield",
            "why": _top(
                yield_block.get("rolled_reason")
                or "the store cannot compute a rolled yield in this window",
                140,
            ),
        }
    else:
        kpis.append(_k("rolled yield", rolled_yield, "%", yield_block.get("n")))
    # Q2's levers: the page's own ranked suggestions, with their population.
    rows = [_lever_row(suggestion) for suggestion in suggestions[:3]]
    note = _verdict_note(verdict)
    if not available:
        why = (
            f"only {_fmt(completed_n)} completed stories, below the "
            "minimum the verdict needs"
            if completed_n < verdict_analysis.MIN_COMPLETED
            else "the largest removable pool is under one waiting week"
        )
        answer = f"No verdict is available in this window: {why}, so no constraint is named."
        if rows:
            answer += (
                f" The highest-ranked lever is {_lever_sentence(rows[0])}."
            )
    elif constraint and rows:
        answer = (
            f"The constraint is {constraint.get('label')}: "
            f"{_fmt(constraint.get('removable_now_hours'))} h owed now across "
            f"{_fmt(constraint.get('open_n'))} open stories"
        )
        if (constraint.get("tail_hours") or 0) > 0:
            answer += (
                f", plus a {_fmt(constraint.get('tail_hours'))} h historical "
                f"tail across {_fmt(constraint.get('n_completed'))} completed stories"
            )
        answer += f"; the top lever is {_lever_sentence(rows[0])}."
    elif constraint:
        answer = (
            f"The constraint is {constraint.get('label')}: "
            f"{_fmt(constraint.get('removable_now_hours'))} h owed now across "
            f"{_fmt(constraint.get('open_n'))} open stories."
        )
    elif rows:
        answer = (
            "No station owes live wait in this window; the top lever is "
            f"{_lever_sentence(rows[0])}."
        )
    else:
        answer = "The window has no ranked lever yet; the store cannot name a constraint."
    caveats = [
        note,
        "levers are ranked by impact × confidence in the same window as the pages",
    ]
    capped = _cap_caveat(
        len(rows), len(suggestions), "ranked levers", "impact × confidence first",
    )
    if capped:
        caveats.insert(0, capped)
    gaps = store_gaps(jira)
    if rolled_gap is not None:
        gaps.insert(0, rolled_gap)
    if not available or not constraint:
        gaps.insert(0, {"field": "constraint", "why": _top(note, 100)})
    return _envelope(
        tenant=tenant, court=court, days=days, answer=answer, kpis=kpis,
        rows=rows, rows_total=len(suggestions), caveats=caveats, gaps=gaps,
    )


# --------------------------------------------------------------------------- #
# /api/digest/flow — Q3, Q4, Q5, Q6
# --------------------------------------------------------------------------- #
def flow(*, tenant: str, court, jira, window, previous_window,
         days: float | None, path=None, paths=None) -> dict:
    """Cycle + tail, efficiency, the waiting split, and the previous-window delta.

    Every metric is the function the Rules/Aging pages call: ``cycle_time`` for
    the merged PR cycle, ``flow_efficiency`` for active ÷ elapsed,
    ``waiting_time_decomposition`` for the story segments,
    ``rework_loops`` for the rounds, and the stability strip for WIP.
    """
    # The stability strip is the full Stability view payload, not the ported
    # `stability` block the insights body carries, so it stays Python here.
    names = [
        "cycle_time", "flow_efficiency", "waiting_time_decomposition",
        "rework_loops",
    ]
    current = _batched(path, tenant, names, window, paths)
    # The delta only reads cycle, efficiency and rounds from the previous
    # window; the decomposition and the stability strip are current-window.
    previous_blocks = _batched(
        path, tenant,
        ["cycle_time", "flow_efficiency", "rework_loops"],
        previous_window, paths,
    )
    if current is None:
        cycle = insights_rules.cycle_time(court, window)
        flow_eff = insights_rules.flow_efficiency(court, window)
        decomposition = jira_analysis.waiting_time_decomposition(court, jira, window)
        rounds = insights_rules.rework_loops(court, window)
    else:
        cycle = current["cycle_time"]
        flow_eff = current["flow_efficiency"]
        decomposition = current["waiting_time_decomposition"]
        rounds = current["rework_loops"]
    wip = _stability(path, tenant, court, jira, window, paths)
    if previous_blocks is None:
        previous_cycle = insights_rules.cycle_time(court, previous_window)
        previous_eff = insights_rules.flow_efficiency(court, previous_window)
        previous_rounds = insights_rules.rework_loops(court, previous_window)
    else:
        previous_cycle = previous_blocks["cycle_time"]
        previous_eff = previous_blocks["flow_efficiency"]
        previous_rounds = previous_blocks["rework_loops"]
    previous_wip = _stability(
        path, tenant, court, jira, previous_window, paths,
    )

    p85 = cycle.get("p85_hours")
    merged = [row for row in cycle.get("rows") or () if row.get("merged")]
    tail = [row for row in merged if p85 is not None and (row.get("hours") or 0) > p85]
    # Q3's "where is the tail": the tail PRs' own measured waiting, by phase —
    # the same intervals flow_efficiency prices, not a second clock.
    tail_ids = {row.get("object_id") for row in tail}
    tail_wait: dict[str, float] = {}
    for interval in court.intervals:
        if interval.object_id not in tail_ids or interval.phase in ACTIVE_PHASES:
            continue
        if interval.hours > 0:
            tail_wait[interval.phase] = round(
                tail_wait.get(interval.phase, 0.0) + interval.hours, 2)
    tail_total = round(sum(tail_wait.values()), 2)
    tail_phase = max(tail_wait, key=tail_wait.get) if tail_wait else None
    tail_label = {
        "review": "review", "ci": "CI", "waiting": "an idle author",
        "unobserved": "an unobserved tail", "closed": "a closed wait",
    }.get(tail_phase, tail_phase)
    largest = decomposition.get("largest")
    segments = decomposition.get("segments") or {}
    largest_entry = segments.get(largest) or {}

    kpis = [
        _k("cycle median", _r(cycle.get("median_hours")), "h", cycle.get("n")),
        _k("cycle p85", _r(p85), "h", cycle.get("n")),
        _k("cycle tail", len(tail), "PRs", cycle.get("n")),
        _k("flow efficiency", _pct(flow_eff.get("aggregate_efficiency")), "%",
           flow_eff.get("n")),
        _k("review rounds", _r(rounds.get("mean_rounds")), "rounds/PR",
           rounds.get("n")),
    ]
    # m2 (round 2): 0 % over no population is not a measurement; omit it and
    # let the rows state their own (smaller, non-zero) populations.
    if largest_entry.get("n"):
        kpis.insert(4, _k(
            "largest wait share", _pct(largest_entry.get("share")), "%",
            largest_entry.get("n"),
        ))
    if tail_phase and tail_total > 0:
        kpis.append(_k(
            "tail wait share", _pct(tail_wait[tail_phase] / tail_total), "%",
            len(tail),
        ))

    caveats = [
        "cycle median/p85 are over merged PRs only; open PRs are right-censored "
        "and declined PRs never enter the sample",
        "story segment hours and PR wait hours overlap; they are never summed",
    ]
    gaps = store_gaps(jira) + source_gaps(court)

    # Q6: the delta vs the previous window. B1: a delta needs **both** windows
    # at MIN_DELTA_N and a non-null current median/p85 — never ``null or 0``.
    current_n = int(cycle.get("n") or 0)
    previous_n = int(previous_cycle.get("n") or 0)
    delta_n = min(current_n, previous_n)
    current_median = cycle.get("median_hours")
    previous_median = previous_cycle.get("median_hours")
    current_p85 = cycle.get("p85_hours")
    previous_p85 = previous_cycle.get("p85_hours")
    cycle_delta = None
    if (current_n >= MIN_DELTA_N and previous_n >= MIN_DELTA_N
            and current_median is not None and previous_median is not None
            and current_p85 is not None and previous_p85 is not None):
        delta_median = _r(float(current_median) - float(previous_median))
        delta_p85 = _r(float(current_p85) - float(previous_p85))
        kpis.append(_k("Δ cycle median", delta_median, "h", delta_n))
        kpis.append(_k("Δ cycle p85", delta_p85, "h", delta_n))
        caveats.append(
            f"Δ compares this window ({current_n} merged PRs) with the equally "
            f"long window before it ({previous_n} merged PRs)"
        )
        cycle_delta = (delta_median, delta_p85)
    else:
        gaps.insert(0, {
            "field": "flow.delta",
            "why": (
                f"current window has {current_n} merged PRs; previous window has "
                f"{previous_n}; minimum {MIN_DELTA_N}"
            ),
        })
    # M15: Q4's "is efficiency improving?" needs the same paired guard. The
    # movement is percentage points, not a relative percent (round-2 n-4).
    current_eff = flow_eff.get("aggregate_efficiency")
    previous_efficiency = previous_eff.get("aggregate_efficiency")
    eff_n = min(int(flow_eff.get("n") or 0), int(previous_eff.get("n") or 0))
    efficiency_delta = None
    if (current_eff is not None and previous_efficiency is not None
            and int(flow_eff.get("n") or 0) >= MIN_DELTA_N
            and int(previous_eff.get("n") or 0) >= MIN_DELTA_N):
        efficiency_delta = round(
            (float(current_eff) - float(previous_efficiency)) * 100.0, 1)
        kpis.append(_k(
            "Δ flow efficiency", efficiency_delta, "pp", eff_n,
        ))
    current_rounds_mean = rounds.get("mean_rounds")
    previous_rounds_mean = previous_rounds.get("mean_rounds")
    two_forges = _rounds_delta_withheld(court)
    if two_forges:
        # prd/104 §8.8: the round *definition* did not change, the population
        # did. A delta between two windows cannot be shown to sit inside one
        # forge, so it is refused rather than printed with a caveat beside it
        # (a reader cannot un-read a number).
        gaps.insert(0, {
            "field": "flow.delta_rounds",
            "why": (
                "the review-round delta is withheld: this store spans two forges "
                "and a push that dismisses a stale approval counts as a round on "
                "one side and not on the other, so a delta across the change "
                "would measure a repository setting"
            ),
        })
    elif (current_rounds_mean is not None and previous_rounds_mean is not None
            and int(rounds.get("n") or 0) >= MIN_DELTA_N
            and int(previous_rounds.get("n") or 0) >= MIN_DELTA_N):
        kpis.append(_k(
            "Δ review rounds",
            _r(float(current_rounds_mean) - float(previous_rounds_mean)),
            "rounds/PR",
            min(int(rounds.get("n") or 0), int(previous_rounds.get("n") or 0)),
        ))
    current_to = (wip.get("wip") or {}).get("to")
    previous_to = (previous_wip.get("wip") or {}).get("to")
    if (wip.get("available") and previous_wip.get("available")
            and current_to is not None and previous_to is not None):
        kpis.append(_k(
            "Δ WIP", _r(float(current_to) - float(previous_to)),
            "PRs", wip.get("buckets"),
        ))

    rows = []
    for key in decomposition.get("order") or ():
        entry = segments.get(key) or {}
        if not entry.get("n"):
            continue
        rows.append({
            "key": key,
            "label": entry.get("label"),
            "hours": _r(entry.get("hours")),
            "share": _pct(entry.get("share")),
            "n": int(entry.get("n") or 0),
        })
    rows.sort(key=lambda row: (-(row["hours"] or 0), row["key"]))
    if (merged and cycle.get("median_hours") is not None
            and p85 is not None):
        tail_sentence = (
            f"{len(tail)} sit past p85 and their queue is mostly {tail_label} "
            f"({_fmt(_pct(tail_wait[tail_phase] / tail_total))}% of their waiting)"
            if tail_phase and tail_total > 0 else
            f"{len(tail)} sit past p85"
        )
        answer = (
            f"Cycle is {_fmt(cycle.get('median_hours'))} h median and "
            f"{_fmt(p85)} h p85 over {_fmt(cycle.get('n'))} merged PRs; "
            f"{tail_sentence}"
        )
        # m2: the share is only stated when its population exists.
        if largest_entry.get("n"):
            answer += (
                f"; the largest story segment is "
                f"{largest_entry.get('label')} at "
                f"{_fmt(_pct(largest_entry.get('share')))}% of measured story time"
            )
        answer += "."
    else:
        answer = (
            "The window has no merged PR cycle to quote; the waiting split still "
            f"covers {_fmt(decomposition.get('stories'))} stories."
        )
    if cycle_delta is not None:
        # Q4/Q6 answerable from the sentence, not only the kpis. The signed
        # value is the kpi's own number (no abs() that would be invisible).
        answer += (
            f" Against the equally long previous window the cycle median "
            f"moved {_fmt(cycle_delta[0])} h and p85 moved "
            f"{_fmt(cycle_delta[1])} h."
        )
    if efficiency_delta is not None:
        # Q4 asks about efficiency; the sentence names its movement beside the
        # cycle/p85 movement instead of leaving it to the kpis alone.
        answer += (
            f" Flow efficiency moved {_fmt(efficiency_delta)} pp against the "
            "same previous window."
        )
    return _envelope(
        tenant=tenant, court=court, days=days, answer=answer, kpis=kpis,
        rows=rows, rows_total=len([e for e in segments.values() if e.get("n")]),
        caveats=caveats, gaps=gaps,
    )


# --------------------------------------------------------------------------- #
# /api/digest/epics — Q10, Q11
# --------------------------------------------------------------------------- #
def epics(*, tenant: str, court, payload: dict, jira, days: float | None) -> dict:
    """The portfolio ranked by open points × oldest wait, with the target gap."""
    rows_in = list(payload.get("rows") or ())
    ranked = []
    for row in rows_in:
        open_points = max(0, int(row.get("points_total") or 0) - int(row.get("points_done") or 0))
        oldest = row.get("oldest_wait_hours")
        ranked.append({
            "key": row.get("key"),
            "state": row.get("state"),
            "open_points": open_points,
            "oldest_wait_h": _r(oldest),
            "done": f"{row.get('stories_done') or 0}/{row.get('stories_total') or 0}",
            "target": "target_end" in row,
        })
    ranked.sort(key=lambda row: (
        -((row["open_points"] or 0) * (row["oldest_wait_h"] or 0.0)),
        row["key"] or "",
    ))
    total = len(ranked)
    # B3: the page's state vocabulary is open / done / wont_do / duplicate —
    # there is no "closed". Only ``open`` epics are rankable work.
    states: dict[str, int] = {}
    for row in ranked:
        state = str(row.get("state") or "").lower()
        states[state] = states.get(state, 0) + 1
    open_epics = [row for row in ranked if str(row.get("state") or "").lower() == "open"]
    unplanned = [row for row in open_epics if not row["target"]]
    store_total = int(payload.get("total") or total)
    kpis = [
        _k("epics", total, "epics", total),
        _k("open epics", len(open_epics), "epics", total),
        _k("done epics", states.get("done", 0), "epics", total),
        _k("won't-do epics", states.get("wont_do", 0), "epics", total),
        _k("duplicate epics", states.get("duplicate", 0), "epics", total),
        _k("unplannable", len(unplanned), "epics", len(open_epics)),
        _k("open points", sum(row["open_points"] or 0 for row in open_epics),
           "pts", len(open_epics)),
    ]
    if store_total != total:
        kpis.append(_k("epics in store", store_total, "epics", store_total))
    rows = open_epics[:10]
    if rows:
        top = rows[0]
        answer = (
            f"{total} epics in this window: {len(open_epics)} open, "
            f"{states.get('done', 0)} done, {states.get('wont_do', 0)} won't-do "
            f"and {states.get('duplicate', 0)} duplicate; {len(unplanned)} open "
            f"epics have no target window; {top['key']} carries the most open "
            f"points ({top['open_points']}) with its oldest wait at "
            f"{_fmt(top['oldest_wait_h'] or 0)} h."
        )
    elif store_total > total:
        # m1: a window with no activity is not an empty store.
        answer = (
            f"No epic changed in this window; {store_total} exist in the store."
        )
    elif total:
        answer = (
            f"No open epic in this window; all {total} are done, won't-do or "
            "duplicate."
        )
    else:
        answer = "The store holds no EPIC objects, so there is no portfolio to rank."
    caveats = [
        "rank = open points × oldest current wait, the portfolio table's own "
        "order; only open epics are ranked",
    ]
    capped = _cap_caveat(
        len(rows), len(open_epics), "open epics", "open points × oldest wait first",
    )
    if capped:
        caveats.insert(0, capped)
    gaps = store_gaps(jira)
    if not payload.get("target_known"):
        gaps.insert(0, {"field": "target_end", "why": "not ingested yet"})
    return _envelope(
        tenant=tenant, court=court, days=days, answer=answer, kpis=kpis,
        rows=rows, rows_total=len(open_epics), caveats=caveats, gaps=gaps,
    )


# --------------------------------------------------------------------------- #
# /api/digest/epic/{key} — Q7, Q8, Q9, Q12
# --------------------------------------------------------------------------- #
def epic(*, tenant: str, court, payload: dict, jira, key: str) -> dict:
    """One epic trimmed to its head, its stuck children and its segment totals."""
    if not payload:
        return _envelope(
            tenant=tenant, court=court, days=None,
            answer=f"The store has no epic {key}.",
            kpis=[], rows=[], rows_total=0,
            caveats=[], gaps=[{"field": "epic", "why": "unknown key in this store"}],
        )
    head = payload.get("epic") or {}
    children = list(payload.get("stories") or ())
    open_children = [child for child in children if child.get("censored")]
    medians = payload.get("segment_medians") or {}
    stuck = []
    for child in open_children:
        current = child.get("current") or {}
        segment = current.get("segment")
        median = (medians.get(segment) or {}).get("median")
        hours = current.get("hours")
        if median is not None and hours is not None and hours >= median:
            stuck.append(child)
    done_points = head.get("points_done") or 0
    total_points = head.get("points") or 0
    created = head.get("created")
    elapsed = None
    if created:
        start = datetime.fromisoformat(str(created).replace("Z", "+00:00")).replace(tzinfo=None)
        if court.snapshot > start:
            elapsed = round(court.business_hours(None, start, court.snapshot), 1)

    # Q9: the segment totals the children's own rows already carry, summed.
    totals: dict[str, dict] = {}
    for child in children:
        for segment in child.get("segments") or ():
            hours = segment.get("hours")
            entry = totals.setdefault(
                segment.get("key"),
                {"key": segment.get("key"), "hours": 0.0, "n": 0},
            )
            if hours is not None:
                entry["hours"] = round(entry["hours"] + float(hours), 2)
                entry["n"] += 1
    segment_rows = sorted(
        (entry for entry in totals.values() if entry["n"]),
        key=lambda entry: (-entry["hours"], entry["key"] or ""),
    )

    kpis = [
        _k("stories done", head.get("stories_done") or 0, "stories",
           head.get("story_count") or 0),
        _k("stories total", head.get("story_count") or 0, "stories",
           head.get("story_count") or 0),
        _k("points done", done_points, "pts", head.get("story_count") or 0),
        _k("points total", total_points, "pts", head.get("story_count") or 0),
        _k("open stories", head.get("open_stories") or 0, "stories",
           head.get("story_count") or 0),
        _k("stuck stories", len(stuck), "stories", len(open_children)),
    ]
    if elapsed is not None:
        kpis.append(_k("elapsed", elapsed, "h", 1))
    for entry in segment_rows[:3]:
        kpis.append(_k(
            f"segment {entry['key']}", _r(entry["hours"]), "h", entry["n"],
        ))

    rows = []
    stuck.sort(
        key=lambda item: -float((item.get("current") or {}).get("hours") or 0.0),
    )
    for child in stuck[:6]:
        current = child.get("current") or {}
        rows.append({
            "key": child.get("key"),
            "segment": current.get("segment"),
            "age_h": _r(current.get("hours")),
            "owner": child.get("assignee") or child.get("actor"),
            "why": child.get("answer_kind"),
        })

    if children:
        top = rows[0] if rows else {}
        answer = (
            f"{_fmt(head.get('stories_done') or 0)} of "
            f"{_fmt(head.get('story_count') or 0)} stories and "
            f"{_fmt(done_points)} of {_fmt(total_points)} points are done; "
            f"{len(stuck)} open stories are past their segment median"
            + (
                f", the oldest stuck {_fmt(top.get('age_h'))} h in "
                f"{top.get('segment')}."
                if top and top.get("age_h") is not None else "."
            )
        )
    else:
        answer = f"{key} has no child stories in this store, so it has no decomposition."
    notes = payload.get("notes") or {}
    caveats = [
        _top(notes.get("target")),
        "story segment hours overlap PR hours; the two-bar view is never summed",
    ]
    capped = _cap_caveat(
        len(rows), len(stuck), "stuck stories", "longest current wait first",
    )
    if capped:
        caveats.append(capped)
    gaps = store_gaps(jira)
    if notes.get("target"):
        gaps.insert(0, {"field": "target_end", "why": "not ingested yet"})
    if notes.get("links"):
        gaps.insert(0, {"field": "links", "why": "not ingested yet"})
    return _envelope(
        tenant=tenant, court=court, days=None, answer=answer, kpis=kpis,
        rows=rows, rows_total=len(stuck), caveats=caveats, gaps=gaps,
    )


# --------------------------------------------------------------------------- #
# sprint addresses (prd/99 §2) — one resolver for every sprint route
# --------------------------------------------------------------------------- #
#: The address forms a sprint accepts, in the order a failure should name them.
SPRINT_ADDRESS_FORMS = ["id", "label", "number", "state"]

#: The relative addresses, resolved against the sprint clock at the snapshot.
SPRINT_STATE_WORDS = ("active", "next", "previous", "latest")

_SPRINT_ADDRESS_HINT = (
    "A sprint is addressable by id (e.g. 18568), label (e.g. S353), number "
    "(e.g. 353), or state (active, next, previous, latest). A label and a "
    "number are the same sprint; `active` is the sprint in flight at the snapshot."
)


class SprintAddressError(ValueError):
    """A sprint address that names nothing, names several, or is malformed.

    Carries the HTTP status and the envelope prd/99 §1 asks for, so the route
    does not have to translate a resolver outcome into a second vocabulary.
    """

    def __init__(self, status: int, code: str, error: str, *, path: str = "address",
                 valid: list[str] | None = None, hint: str | None = None,
                 candidates: list[dict] | None = None) -> None:
        super().__init__(error)
        self.status = status
        self.code = code
        self.error = error
        self.path = path
        self.valid = list(valid) if valid else None
        self.hint = hint
        self.candidates = candidates

    def payload(self, tenant: str | None = None) -> dict:
        body: dict = {"ok": False}
        if tenant is not None:
            body["tenant"] = tenant
        body.update({"code": self.code, "error": self.error, "path": self.path})
        if self.valid:
            body["valid"] = self.valid
        if self.hint:
            body["hint"] = self.hint
        if self.candidates:
            body["candidates"] = self.candidates
        return body


# --------------------------------------------------------------------------- #
# person addresses (prd/102 §3) — the forms, never a pasted set
# --------------------------------------------------------------------------- #
#: The address forms a person accepts, in the order a failure should name them.
#: A pseudonym is one form (the store writes it), whatever kind of actor it is.
PERSON_ADDRESS_FORMS = ["pseudonym"]

_PERSON_ADDRESS_HINT = (
    "A person is addressed by their pseudonym exactly as the store writes it — "
    "mixed case is data (AaAa), never upper-cased. The actors in this store are "
    "PR authors, review holders and story actors, plus declared bots and derived "
    "sentinels; list them with describe {what:'values', name:'person'} or GET "
    "/api/delivery. This route answers a person only: a PR is addressed "
    "repo#number and a ticket by its key."
)


class PersonAddressError(SprintAddressError):
    """A pseudonym that is not an actor in this store (prd/102 §3, prd/99 §1).

    ``404`` is reserved for "not an actor in this store": a person with zero
    debt is a real answer (the digest's zero row), not a 404. The hint names the
    address **forms**, not a pasted value set.
    """

    def __init__(self, person: str) -> None:
        super().__init__(
            404, "unaddressable",
            f"unknown person {person!r}: not an actor in this store",
            path="person", valid=PERSON_ADDRESS_FORMS,
            hint=_PERSON_ADDRESS_HINT,
        )


def store_actors(court, jira) -> set[str]:
    """Every pseudonym this store can address: humans, bots and sentinels.

    The human set is the query layer's own ``values person`` (PR authors,
    interval holders/authors, story actors), so the two surfaces cannot drift;
    bots and derived sentinels are added because they hold balls even though
    ``values person`` excludes them from *human* filters.
    """
    people: set[str] = set(getattr(court, "bots", ()) or ())
    people.update(getattr(court, "sentinels", ()) or ())
    offset = 0
    while True:
        page = query_view.describe_values("person", court, jira, offset=offset)
        people.update(page.get("values") or ())
        if not page.get("has_more"):
            break
        offset = int(page.get("next_offset") or 0)
    return people


def resolve_person_kind(court, jira, person: str) -> str:
    """``person_kind`` for an addressable pseudonym, or a 404.

    ``person_kind`` needs no new state (prd/102 §3): it reads ``court.bots`` and
    the sentinels derived at load. The comparison is exact — nothing uppercases
    a pseudonym.
    """
    wanted = str(person or "")
    if not wanted or wanted not in store_actors(court, jira):
        raise PersonAddressError(wanted)
    return query_view._person_kind(court, wanted)


def _sprint_int(value) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _sprint_clock(value) -> datetime | None:
    """A band timestamp as a naive UTC datetime (`None` when unparseable)."""
    if value is None:
        return None
    if isinstance(value, datetime):
        stamp = value
    else:
        try:
            stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
    if stamp.tzinfo is not None:
        stamp = stamp.astimezone(timezone.utc).replace(tzinfo=None)
    return stamp


def _sprint_row(sprint: dict) -> dict:
    """Normalize one SPRINT object or sprint-lens band to the resolver's shape."""
    sid = _sprint_int(sprint.get("sprint_id", sprint.get("id")))
    number = _sprint_int(sprint.get("sprint_no"))
    return {
        "id": sid,
        "sprint_no": number,
        "state": sprint.get("state"),
        "start": _sprint_clock(sprint.get("start")),
        "end": _sprint_clock(sprint.get("end")),
        "open": sprint.get("open"),
    }


def _sprint_label(row: dict) -> str:
    """`S352` when the store parsed the number, else `S<id>` (jira.sprint_label)."""
    return jira_analysis.sprint_label({"id": row.get("id"), "sprint_no": row.get("sprint_no")})


def _sprint_candidate(row: dict) -> dict:
    start = row.get("start")
    return {
        "id": row.get("id"),
        "label": _sprint_label(row),
        "state": row.get("state"),
        "start": start.isoformat() if start is not None else None,
    }


def _sprint_is_active(row: dict, snapshot: datetime | None) -> bool:
    """The lens' own active rule, not "the newest row"."""
    if row.get("state") == "active":
        return True
    if row.get("state"):
        return False
    start = row.get("start")
    return (
        row.get("end") is None
        and row.get("open") is not False
        and start is not None
        and snapshot is not None
        and start <= snapshot
    )


def _one_or_ambiguous(rows: list[dict], what: str, *, hint: str | None = None) -> dict:
    if len(rows) == 1:
        return rows[0]
    candidates = [_sprint_candidate(row) for row in rows]
    labels = ", ".join(candidate["label"] for candidate in candidates)
    raise SprintAddressError(
        409, "ambiguous",
        f"{what} matches {len(rows)} sprints: {labels}",
        valid=SPRINT_ADDRESS_FORMS,
        hint=hint or "Use the numeric id (or an unambiguous label) to choose one of the candidates.",
        candidates=candidates,
    )


def _resolve_relative(word: str, rows: list[dict], snapshot: datetime | None) -> dict:
    """`active` / `next` / `previous` / `latest` against the sprint clock."""
    if word == "active":
        found = [row for row in rows if _sprint_is_active(row, snapshot)]
        if not found:
            raise SprintAddressError(
                404, "unaddressable", "no sprint in flight",
                valid=SPRINT_ADDRESS_FORMS, hint=_SPRINT_ADDRESS_HINT,
            )
        return _one_or_ambiguous(found, "active")

    started = [row for row in rows if row.get("start") is not None]
    if snapshot is not None:
        past = [row for row in started if row["start"] <= snapshot]
        future = [row for row in started if row["start"] > snapshot]
    else:
        past, future = [], started

    if word == "latest":
        if not past:
            raise SprintAddressError(
                404, "unaddressable", "no sprint has started at the snapshot",
                valid=SPRINT_ADDRESS_FORMS, hint=_SPRINT_ADDRESS_HINT,
            )
        newest = max(row["start"] for row in past)
        return _one_or_ambiguous(
            [row for row in past if row["start"] == newest], "latest sprint",
        )

    if word == "next":
        if not future:
            raise SprintAddressError(
                404, "unaddressable", "no sprint starts after the snapshot",
                valid=SPRINT_ADDRESS_FORMS, hint=_SPRINT_ADDRESS_HINT,
            )
        soonest = min(row["start"] for row in future)
        return _one_or_ambiguous(
            [row for row in future if row["start"] == soonest], "next sprint",
        )

    # previous: the sprint immediately before the one the clock is in. With no
    # active sprint, it is the sprint before the latest started one.
    active = [row for row in rows if _sprint_is_active(row, snapshot)]
    if active:
        reference = _one_or_ambiguous(active, "active")
    elif past:
        newest = max(row["start"] for row in past)
        reference = _one_or_ambiguous(
            [row for row in past if row["start"] == newest], "latest sprint",
        )
    else:
        reference = None
    reference_start = reference.get("start") if reference else None
    if reference_start is None:
        raise SprintAddressError(
            404, "unaddressable", "no sprint precedes the snapshot",
            valid=SPRINT_ADDRESS_FORMS, hint=_SPRINT_ADDRESS_HINT,
        )
    earlier = [row for row in started if row["start"] < reference_start]
    if not earlier:
        raise SprintAddressError(
            404, "unaddressable", "no sprint precedes the current one",
            valid=SPRINT_ADDRESS_FORMS, hint=_SPRINT_ADDRESS_HINT,
        )
    latest_start = max(row["start"] for row in earlier)
    return _one_or_ambiguous(
        [row for row in earlier if row["start"] == latest_start], "previous sprint",
    )


def resolve_sprint_address(address, sprints, snapshot: datetime | None) -> dict:
    """Resolve one sprint address against the store's sprint table (prd/99 §2).

    ``sprints`` is the sprint lens' own band list (or SPRINT objects); the
    resolver reads only ``sprint_id``/``id``, ``sprint_no``, ``state``, ``start``
    and ``end``. It never re-derives a sprint's identity from its position in a
    list: relative words are placed on the clock at ``snapshot``.

    Returns ``{"id", "label", "form"}``. Raises :class:`SprintAddressError` for a
    malformed form (400 ``invalid_value``), an address that names nothing (404
    ``unaddressable``), or one that names several sprints (409 ``ambiguous``).
    """
    raw = str(address if address is not None else "").strip()
    if not raw:
        raise SprintAddressError(
            400, "invalid_value", "a sprint address must not be empty",
            valid=SPRINT_ADDRESS_FORMS, hint=_SPRINT_ADDRESS_HINT,
        )
    word = raw.lower()
    rows = [row for row in (_sprint_row(sprint) for sprint in sprints)
            if row["id"] is not None or row["sprint_no"] is not None]

    if word in SPRINT_STATE_WORDS:
        row = _resolve_relative(word, rows, snapshot)
        return {"id": row["id"], "label": _sprint_label(row), "form": word}

    if word.startswith("s") and word[1:].isdigit():
        number = int(word[1:])
        found = [
            row for row in rows
            if row["sprint_no"] == number
            or (row["sprint_no"] is None and row["id"] == number)
        ]
        if not found:
            raise SprintAddressError(
                404, "unaddressable", f"unknown sprint {raw}",
                valid=SPRINT_ADDRESS_FORMS, hint=_SPRINT_ADDRESS_HINT,
            )
        row = _one_or_ambiguous(found, f"sprint {raw}")
        return {"id": row["id"], "label": _sprint_label(row), "form": "label"}

    if raw.isdigit():
        number = int(raw)
        by_id = [row for row in rows if row["id"] == number]
        by_number = [row for row in rows if row["sprint_no"] == number]
        if by_id and by_number:
            ids = {row["id"] for row in by_id}
            numbers = {row["id"] for row in by_number}
            if ids == numbers:
                row = by_id[0]
                return {"id": row["id"], "label": _sprint_label(row), "form": "id"}
            seen: set[int] = set()
            candidates = []
            for row in [*by_id, *by_number]:
                if row["id"] in seen:
                    continue
                seen.add(row["id"])
                candidates.append(_sprint_candidate(row))
            raise SprintAddressError(
                409, "ambiguous",
                f"sprint {raw} is both an id and a number for different sprints",
                valid=SPRINT_ADDRESS_FORMS,
                hint="Use the numeric id or the S-number label to choose one of the candidates.",
                candidates=candidates,
            )
        if by_id:
            row = by_id[0]
            return {"id": row["id"], "label": _sprint_label(row), "form": "id"}
        if by_number:
            row = _one_or_ambiguous(by_number, f"sprint number {raw}")
            return {"id": row["id"], "label": _sprint_label(row), "form": "number"}
        raise SprintAddressError(
            404, "unaddressable", f"unknown sprint {raw}",
            valid=SPRINT_ADDRESS_FORMS, hint=_SPRINT_ADDRESS_HINT,
        )

    raise SprintAddressError(
        400, "invalid_value",
        f"sprint address {raw!r} is not an id, label, number or state",
        valid=SPRINT_ADDRESS_FORMS, hint=_SPRINT_ADDRESS_HINT,
    )


# --------------------------------------------------------------------------- #
# /api/digest/sprint/{id} — Q13, Q14, Q16
# --------------------------------------------------------------------------- #
#: prd/100: a sprint's state in the three words the payload promises. The
#: store's own ``state`` wins; only a state-less sprint is inferred from its
#: dates, and a dateless one stays ``unknown`` rather than guessed.
SPRINT_STATES = ("future", "active", "closed")


def sprint_stamp(value) -> datetime | None:
    """A sprint boundary as a naive UTC instant (a date-only plan included)."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    text = str(value).strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def sprint_state(band: dict, court) -> str:
    state = str(band.get("state") or "").lower()
    if state in SPRINT_STATES:
        return state
    start = sprint_stamp(band.get("start"))
    if start is not None and court is not None and start > court.snapshot:
        return "future"
    if band.get("closed") or band.get("end"):
        return "closed"
    if band.get("open"):
        return "active"
    return "unknown"


def sprint_business_days(court, start: datetime | None, end: datetime | None) -> int | None:
    """Working days in ``[start, end]`` on the team calendar, or ``None``.

    A store without a calendar has no business day, so the payload omits the
    number instead of calling a calendar day a business day (prd/35).
    """
    calendar = getattr(court, "calendar", None)
    if calendar is None or start is None or end is None or end < start:
        return None
    return calendar.working_days(None, start.date(), end.date())


def sprint_calendar_days(start: datetime | None, end: datetime | None) -> int | None:
    if start is None or end is None or end < start:
        return None
    return (end.date() - start.date()).days + 1


def sprint_window(court, band: dict, state: str) -> dict:
    """prd/100 §3: the planned window, the actual close and the sprint's length.

    ``start``/``end`` are the planned window the board configured (``end`` falls
    back to the stored close when the plan was not ingested); ``closed_on`` is
    the instant the sprint actually closed, which may differ from ``end``.
    ``calendar_days``/``business_days`` are the length **it ran** — the close for
    a closed sprint, the snapshot for the one in flight, the plan for a future
    one — so "this sprint was worse" can be read against how long it was.
    """
    start = sprint_stamp(band.get("start"))
    planned = sprint_stamp(band.get("planned_end"))
    stored_end = sprint_stamp(band.get("end"))
    band_end = sprint_stamp(band.get("band_end"))
    if state == "closed":
        ran_to = stored_end or band_end
    elif state == "future":
        ran_to = planned or stored_end
    else:
        ran_to = band_end or planned or stored_end
    planned_to = planned or stored_end
    return {
        "start": iso(start) if start else None,
        "end": iso(planned_to) if planned_to else None,
        "planned_end": iso(planned) if planned else None,
        "closed_on": (
            iso(stored_end) if state == "closed" and stored_end else None
        ),
        "calendar_days": sprint_calendar_days(start, ran_to),
        "business_days": sprint_business_days(court, start, ran_to),
    }


def sprint_clock_block(court, state: str, window: dict) -> dict:
    """prd/100 §2: the as-of contract, stated rather than implied.

    A closed sprint answers ``basis: close`` for its outcome KPIs and
    ``snapshot`` for its "where is it now" rows; both labels are present, so no
    number pretends to be the other.
    """
    closed = state == "closed"
    block = {
        "as_of": iso(court.snapshot),
        "basis": "close" if closed else "snapshot",
        "labels": {
            "kpis": "as of close" if closed else "as of snapshot",
            "rows": "as of now" if closed else "as of snapshot",
            "at_risk_now": "as of now",
        },
    }
    if closed:
        block["closed_at"] = window.get("closed_on")
    return block


def sprint_cohorts(state: str) -> dict:
    """The population each sprint number counted (prd/100 §1).

    ``sprint_member`` is the sprint's story set (every story attached during
    its window); ``sprint_current`` is the sprint the story is attached to
    today. They differ for a story pulled back to the backlog, so both travel
    with their name — never one number under two labels.
    """
    closed = state == "closed"
    basis = "close" if closed else "snapshot"
    return {
        "in_sprint": {"dimension": "sprint_member", "basis": basis},
        "in_sprint_now": {
            "dimension": "sprint_current", "basis": "snapshot",
        },
        "done": {
            "dimension": "sprint_member",
            "state": "state_at_close" if closed else "state_now",
            "basis": basis,
        },
        "at_risk_now": {
            "dimension": "state_now", "basis": "snapshot", "label": "as of now",
        },
    }


def _carry_out(court, jira, band: dict, sid, limit: int = 6) -> dict:
    """The stories a closed sprint did not deliver, and where they went next.

    prd/100 §3: "carried out" is only half the fact; the other half is the
    **destination** sprint. A story never re-committed to a later sprint was
    dropped, not carried, and says so (``destination: null``).
    """
    keys = list(band.get("carried_out") or ())
    sprints = getattr(jira, "sprints", {}) or {}
    ordered = sorted(
        (sprint for sprint in sprints.values() if sprint.get("id") is not None),
        key=lambda sprint: (
            sprint_stamp(sprint.get("start")) or datetime.max,
            sprint.get("id") or 0,
        ),
    )
    ids = [sprint.get("id") for sprint in ordered]
    by_id = {sprint.get("id"): sprint for sprint in ordered}
    later = ids[ids.index(sid) + 1:] if sid in ids else []
    memberships = jira_analysis.sprint_outcomes(court, jira)[0]
    all_rows: list[dict] = []
    for key in keys:
        history = list((memberships.get(key) or {}).get("sprints") or ())
        destination = next(
            (candidate for candidate in later if candidate in history), None,
        )
        all_rows.append({
            "key": key,
            "destination": (
                jira_analysis.sprint_label(by_id.get(destination))
                if destination is not None else None
            ),
            "destination_sprint_id": destination,
            "reappears": destination is not None,
        })
    named = sum(1 for row in all_rows if row["destination"])
    return {
        "basis": "as of close",
        "total": len(all_rows),
        "named": named,
        "unassigned": len(all_rows) - named,
        "rows": all_rows[:limit],
    }


def sprint(*, tenant: str, court, payload: dict, jira, days: float | None = None) -> dict:
    """The sprint head, at-risk top N, carry counts and the forecast/refusal.

    prd/100: a closed sprint is not a live one. Its outcome KPIs are the state
    at its close (``committed``/``adopted``/``done``/``done points``/
    ``carry out``), its ``clock`` says ``basis: close`` with ``closed_at``, and
    it carries ``closed_on`` and its length instead of "day N of M" or
    "business days left". ``at risk (as of now)`` is the snapshot cohort and is
    labelled as such, never folded into the close numbers.
    """
    if not payload:
        return _envelope(
            tenant=tenant, court=court, days=days,
            answer="The store holds no such sprint.",
            kpis=[], rows=[], rows_total=0,
            caveats=[], gaps=[{"field": "sprint", "why": "unknown id in this store"}],
        )
    band = payload.get("sprint") or {}
    risk = payload.get("at_risk") or {}
    carry = payload.get("carry_over") or {}
    page_clock = payload.get("clock") or {}
    forecast = payload.get("forecast") or {}
    sprint_no = band.get("sprint_no")
    sprint_id = band.get("sprint_id")
    state = sprint_state(band, court)
    closed = state == "closed"
    window = sprint_window(court, band, state)
    members = band.get("story_count") or 0
    current = band.get("current_count")
    done_label = "done (as of close)" if closed else "done (as of now)"
    kpis = [
        _k("committed", band.get("committed") or 0, "stories", members),
        _k("adopted", band.get("adopted") or 0, "stories", members),
        # prd/100 §1: the two sprint numbers, each naming its population.
        _k("in sprint (members)", members, "stories", members),
        _k("in sprint (current field)", current or 0, "stories", members),
        _k(done_label, band.get("done_by_end") or 0, "stories", members),
        _k(
            "done points (as of close)" if closed else "done points (as of now)",
            band.get("done_points") or 0, "pts", members,
        ),
        # prd/100 §3: the snapshot cohort, explicitly "as of now".
        _k("at risk (as of now)", risk.get("count") or 0, "stories", members),
        _k("points at risk (as of now)", risk.get("points_at_risk") or 0, "pts",
           members),
        _k("carry in", carry.get("count_in") or 0, "stories",
           len(payload.get("stories") or ())),
    ]
    if closed:
        # an active sprint has not missed anything yet: no carry-out until it
        # closes, and never the still-open set renamed as one (prd/100 §3).
        kpis.append(_k("carry out (as of close)",
                       len(band.get("carried_out") or ()), "stories",
                       len(payload.get("stories") or ())))
    if window.get("business_days") is not None:
        kpis.append(_k("business days", window["business_days"], "days", 1))
    if window.get("calendar_days") is not None:
        kpis.append(_k("calendar days", window["calendar_days"], "days", 1))
    # M12: the sprint's own identity, so a model can confirm it is S353 and
    # quote the numeric id the route takes without a 2.2 MB /api/sprints read.
    if sprint_no is not None:
        kpis.append(_k("sprint no", sprint_no, "sprint", 1))
    if sprint_id is not None:
        kpis.append(_k("sprint id", sprint_id, "id", 1))
    # prd/100 §2: day counters are emitted **only while open**; a closed sprint
    # gets closed_on and its length instead of "day 34 of 34".
    if not closed:
        if page_clock.get("day") is not None:
            kpis.append(_k("day", page_clock.get("day"), "day",
                           page_clock.get("days") or 1))
        if page_clock.get("business_days_left") is not None:
            kpis.append(_k("business days left", page_clock.get("business_days_left"),
                           "days", 1))

    rows = [
        {
            "key": row.get("key"),
            "segment": row.get("label") or row.get("reason"),
            "age_h": _r(row.get("waiting_hours")),
            "owner": ", ".join(row.get("who") or ()) or None,
            "pts": row.get("points"),
            "why": row.get("reason"),
        }
        for row in (risk.get("rows") or ())[:6]
    ]
    refused = None
    if not forecast.get("available") and not forecast.get("forecast"):
        reasons = (forecast.get("assess") or {}).get("reasons") or []
        refused = (reasons[0] or {}).get("sentence") if reasons else forecast.get("note")
    elif (forecast.get("delegate") or {}) and not forecast.get("forecast"):
        refused = (forecast.get("delegate") or {}).get("reason")

    identity = f"Sprint S{_fmt(sprint_no)} " if sprint_no is not None else "This sprint "
    if closed:
        carried = len(band.get("carried_out") or ())
        if window.get("business_days") is not None:
            length = (
                f"after {_fmt(window.get('business_days'))} business days "
                f"({_fmt(window.get('calendar_days'))} calendar days)"
            )
        else:
            length = (
                f"after {_fmt(window.get('calendar_days'))} calendar days"
            )
        done_now = band.get("done_by_end") or 0
        answer = (
            f"{identity}closed {length}: "
            f"{_fmt(done_now)} of "
            f"{_fmt(band.get('committed') or 0)} committed stories "
            f"{'was' if done_now == 1 else 'were'} done by "
            f"the close and {_fmt(carried)} "
            f"{'was' if carried == 1 else 'were'} carried out; "
            f"{_fmt(risk.get('count') or 0)} of {_fmt(members)} member stories "
            f"{'is' if (risk.get('count') or 0) == 1 else 'are'} at risk as of now."
        )
    elif page_clock.get("day") is not None:
        at_risk = risk.get("count") or 0
        answer = (
            f"{identity}is day {_fmt(page_clock.get('day'))} of "
            f"{_fmt(page_clock.get('days'))}: {_fmt(band.get('done_by_end') or 0)} "
            f"of {_fmt(band.get('committed') or 0)} committed stories are done and "
            f"{_fmt(at_risk)} of "
            f"{_fmt(members)} in-sprint stories "
            f"{'is' if at_risk == 1 else 'are'} at risk as of now "
            f"({_fmt(risk.get('points_at_risk') or 0)} points, from "
            f"{_fmt(band.get('committed') or 0)} committed + "
            f"{_fmt(band.get('adopted') or 0)} adopted)."
        )
    else:
        at_risk = risk.get("count") or 0
        answer = (
            f"{identity}has no dated clock; {_fmt(at_risk)} of "
            f"{_fmt(members)} in-sprint stories "
            f"{'is' if at_risk == 1 else 'are'} at risk as of now "
            f"({_fmt(band.get('committed') or 0)} committed + "
            f"{_fmt(band.get('adopted') or 0)} adopted)."
        )
    caveats = [
        _top(refused) if refused else None,
        "at-risk rows are the sprint page's own classes (done-but-unmerged, "
        "stuck-on, approved-unmerged, no-live-pr)",
    ]
    if closed:
        caveats.append(
            "outcome KPIs are measured at the sprint's close; the at-risk rows "
            "are the snapshot's state and are labelled as of now"
        )
        if window.get("closed_on") is None:
            caveats.append(
                "the store did not keep this sprint's close instant; closed_on "
                "is null and the length stops at the snapshot"
            )
    capped = _cap_caveat(
        len(rows), len(risk.get("rows") or ()), "at-risk stories",
        "the sprint page's own order",
    )
    if capped:
        caveats.append(capped)
    gaps = store_gaps(jira)
    if refused:
        gaps.insert(0, {"field": "forecast", "why": _top(refused, 100)})
    notes = payload.get("notes") or {}
    if notes.get("owner"):
        gaps.insert(0, {"field": "assignee", "why": "not split from reporter yet"})
    clock_block = sprint_clock_block(court, state, window)
    extra = {
        "sprint": {
            "id": sprint_id,
            "no": sprint_no,
            "state": state,
            **window,
        },
        "clock": clock_block,
        "cohorts": sprint_cohorts(state),
    }
    if closed:
        extra["carry_out"] = _carry_out(court, jira, band, sprint_id)
    return _envelope(
        tenant=tenant, court=court, days=days, answer=answer, kpis=kpis,
        rows=rows, rows_total=len(risk.get("rows") or ()), caveats=caveats, gaps=gaps,
        extra=extra,
    )


def sprints(*, tenant: str, court, portfolio: dict, jira, days: float | None = None) -> dict:
    """prd/100 §4: how the last N sprints went, one row per sprint.

    The sprint analogue of ``epics``: the comparison a lead actually asks for
    ("352 and 353 — how did they go?") without four separate queries. Every row
    carries the same cohorts and clock the single-sprint digest uses; the
    columns are the portfolio's own, not redefined here.
    """
    rows_in = [
        row for row in (portfolio.get("rows") or ())
        if isinstance(row, dict)
        # a placeholder future sprint carries no work and no history: it is a
        # board artefact, not a sprint that went anywhere
        and not (row.get("state") == "future" and not row.get("in_sprint"))
    ]
    rows_in.sort(key=lambda row: str(row.get("start") or ""))
    rows = [{
        "label": row.get("label"),
        "state": row.get("state"),
        "current": bool(row.get("current")),
        "closed_on": row.get("closed_on"),
        "days": (row.get("business_days") if row.get("business_days") is not None
                 else row.get("calendar_days")),
        "committed": row.get("committed"),
        "adopted": row.get("adopted"),
        "in_sprint": row.get("in_sprint"),
        "done": row.get("done"),
        "carry_out": row.get("carry_out"),
        "delivered": row.get("throughput_total"),
        "cycle_p50": _r(row.get("cycle_p50")),
        "cycle_p85": _r(row.get("cycle_p85")),
        # the cycle columns are the PRs **opened** in the sprint (open→merged),
        # not the sprint digest's closed-in cohort. Two populations, each named.
        "cycle_basis": "prs opened in the sprint",
    } for row in rows_in]
    closed = [row for row in rows if row.get("state") == "closed"]
    latest = closed[-1] if closed else None
    live = next((row for row in rows if row.get("current")), None)
    delivered = sum(int(row.get("delivered") or 0) for row in closed)
    kpis = [
        _k("sprints", len(rows), "sprints", len(rows)),
        _k("closed", len(closed), "sprints", len(rows)),
        _k("delivered (closed sprints)", delivered, "items", len(closed)),
    ]
    if latest is not None:
        kpis.append(_k("last closed done", latest.get("done"), "stories", 1))
        kpis.append(_k("last closed p50 cycle", latest.get("cycle_p50"), "h", 1))
    if latest is not None:
        answer = (
            f"{len(rows)} sprint(s) in the window and {len(closed)} closed; the "
            f"last closed, {latest.get('label')}, finished {latest.get('done')} "
            f"of {latest.get('in_sprint')} in-sprint stories and carried out "
            f"{latest.get('carry_out')}."
        )
    else:
        answer = f"{len(rows)} sprint(s) in the window; none has closed yet."
    if live is not None:
        answer += f" {live.get('label')} is in flight."
    caveats = [
        "rows are the sprint lens' own bands; a closed row's outcome columns are "
        "as of its close, the current row's are as of the snapshot",
        "cycle columns are the PRs opened in the sprint (open→merged); the "
        "single-sprint digest's p50 is the closed-in cohort",
    ]
    capped = _cap_caveat(
        len(rows[-8:]), len(rows), "sprints in the window", "newest last",
    )
    if capped:
        caveats.append(capped)
    gaps = store_gaps(jira)
    gaps.insert(0, {
        "field": "forecast",
        "why": "a portfolio is descriptive; ask `sprint` for one sprint's forecast",
    })
    return _envelope(
        tenant=tenant, court=court, days=days, answer=answer, kpis=kpis,
        rows=rows[-8:], rows_total=len(rows), caveats=caveats, gaps=gaps,
        extra={
            "clock": {"basis": portfolio.get("basis"), "as_of": iso(court.snapshot)},
            "cohorts": portfolio.get("cohorts"),
            "definitions": {
                "cycle": portfolio.get("cycle_definition"),
                "throughput": portfolio.get("throughput_definition"),
            },
        },
    )


# --------------------------------------------------------------------------- #
# /api/digest/ticket/{key} — Q23
# --------------------------------------------------------------------------- #
def ticket(*, tenant: str, court, payload: dict, jira, key: str) -> dict:
    """One ticket: the page's answer in caveats, the numbers as kpis/rows."""
    if not payload:
        return _envelope(
            tenant=tenant, court=court, days=None,
            answer=f"The store has never seen ticket {key}.",
            kpis=[], rows=[], rows_total=0,
            caveats=[], gaps=[{"field": "ticket", "why": "unknown key in this store"}],
        )
    story = payload.get("story") or {}
    epic_key = story.get("epic_key")
    segments = payload.get("segments") or {}
    measured = [
        row for row in segments.get("rows") or ()
        if row.get("available") and row.get("hours") is not None
    ]
    measured.sort(key=lambda row: -(row.get("hours") or 0.0))
    total = segments.get("total_hours")
    biggest = measured[0] if measured else None
    open_prs = payload.get("open_prs") or []
    # B2: a right-censored story's cycle is elapsed-so-far, not a completed
    # cycle. The page's own ``story.censored`` flag is the truth.
    censored = bool(story.get("censored"))
    cycle_hours = _r(segments.get("cycle_hours") or story.get("cycle_hours"))
    kpis = [
        _k("open for" if censored else "cycle", cycle_hours, "h", 1),
        _k("segments measured", segments.get("measured") or len(measured), "segments",
           len(segments.get("rows") or ())),
        _k("PRs", payload.get("pr_count") or 0, "PRs", payload.get("pr_count") or 0),
        _k("open PRs", len(open_prs), "PRs", payload.get("pr_count") or 0),
        _k("efficiency", _pct(segments.get("efficiency")), "%", len(measured)),
    ]
    if biggest:
        kpis.append(_k("largest segment", _r(biggest.get("hours")), "h",
                       segments.get("measured") or len(measured)))
        kpis.append(_k("largest share", _pct(biggest.get("share")), "%",
                       segments.get("measured") or len(measured)))
    rows = [
        {
            "key": row.get("key"),
            "label": row.get("label"),
            "hours": _r(row.get("hours")),
            "share": _pct(row.get("share")),
            # the story's epic travels on every row so the answer can name it
            # without quoting a key the payload does not carry (round-1
            # "which epic owns this story?" was a no-tool gap).
            **({"epic": epic_key} if epic_key else {}),
        }
        for row in measured
    ]
    if biggest and cycle_hours is not None and censored:
        answer = (
            f"The ticket is open for {_fmt(cycle_hours)} h so far; most measured "
            f"time has gone to {biggest.get('label')} "
            f"({_fmt(_r(biggest.get('hours')))} h, "
            f"{_fmt(_pct(biggest.get('share')))}% of measured). "
            "No completed cycle yet."
        )
    elif biggest and cycle_hours is not None:
        answer = (
            f"The ticket took {_fmt(cycle_hours)} h "
            f"from created to done; most went to {biggest.get('label')} "
            f"({_fmt(_r(biggest.get('hours')))} h, "
            f"{_fmt(_pct(biggest.get('share')))}% of measured)."
        )
    elif biggest:
        answer = (
            "The ticket is still open; most measured time went to "
            f"{biggest.get('label')} ({_fmt(_r(biggest.get('hours')))} h)."
        )
    else:
        if censored:
            if cycle_hours is not None:
                answer = (
                    f"The ticket is open for {_fmt(cycle_hours)} h so far; the "
                    "store cannot decompose it because no segment has both "
                    "boundaries. No completed cycle yet."
                )
            else:
                answer = (
                    "The ticket is open; the store cannot decompose it because no "
                    "segment has both boundaries. No completed cycle yet."
                )
        else:
            answer = (
                "The store cannot decompose this ticket: no segment has both boundaries."
            )
    # "Which epic owns this story?" — the key the page's story row carries.
    # It travels on the segment rows; a ticket with no measured segment states
    # it in the caveats instead (there is no kpi/row to anchor the key to).
    epic_caveat = None
    if epic_key:
        if rows:
            answer += f" It belongs to epic {epic_key}."
        else:
            epic_caveat = f"The story belongs to epic {epic_key}."
    if censored:
        caveats = [
            "the story is still open: its cycle is elapsed so far, right-censored "
            "at the snapshot (not a completed cycle)",
            _top(payload.get("answer"), 240),
            "segment hours are business hours on the assignee's calendar",
        ]
    else:
        caveats = [
            _top(payload.get("answer"), 300),
            "segment hours are business hours on the assignee's calendar",
        ]
    if epic_caveat:
        caveats.append(epic_caveat)
    gaps = store_gaps(jira)
    missing = list(segments.get("missing") or ())
    if missing:
        gaps.insert(0, {"field": "boundary", "why": ", ".join(missing)})
    if not story:
        gaps.insert(0, {"field": "story", "why": "no STORY object carries this key"})
    if not payload.get("links", {}).get("out") and not payload.get("links", {}).get("in"):
        gaps.insert(0, {"field": "links", "why": "not ingested yet"})
    return _envelope(
        tenant=tenant, court=court, days=None, answer=answer, kpis=kpis,
        rows=rows, rows_total=len(measured), caveats=caveats, gaps=gaps,
    )


# --------------------------------------------------------------------------- #
# /api/digest/people — Q15, Q17, Q18
# --------------------------------------------------------------------------- #
def people(*, tenant: str, court, delivery: dict, queues: dict, aging: dict,
           jira, days: float | None) -> dict:
    """Per person: PRs owed + oldest/median wait, WIP, stories in flight."""
    bots = set(court.bots or ())
    # prd/102 P3: the person's **own** open charge, not the PR's last handover.
    # ``waiting_hours`` resets for every holder whenever anyone joins, so
    # copying it onto each pending reviewer said ``oldest_h: 0`` for a reviewer
    # who had been asked 40 h earlier. ``charges`` is one entry per person who
    # owes, each with their own episode (``turn_h``/``asked_since``/``charged``).
    owed: dict[str, list[float | None]] = {}
    for row in delivery.get("rows") or ():
        for charge in row.get("charges") or ():
            person = charge.get("person")
            if not person or person in bots:
                continue
            owed.setdefault(person, []).append(charge.get("turn_h"))
    wip: dict[str, dict] = {}
    for stream in queues.get("streams") or ():
        if stream.get("role") == "synthetic" or stream.get("id") in bots:
            continue
        summary = stream.get("summary") or {}
        wip[stream.get("id")] = {
            "wip": summary.get("mean_wip"),
            "items": summary.get("items"),
        }
    stories: dict[str, int] = {}
    for row in aging.get("rows") or ():
        for holder in row.get("holder") or ():
            if holder.get("role") != "owner" or holder.get("queue"):
                continue
            person = holder.get("person")
            if person and person not in bots:
                stories[person] = stories.get(person, 0) + 1

    people_ids = set(owed) | set(wip) | set(stories)
    rows = []
    for person in people_ids:
        slots_for = owed.get(person) or []
        waits = [float(hours) for hours in slots_for if hours is not None]
        row = {
            "person": person,
            "reviews": len(slots_for),
            "oldest_h": _r(max(waits)) if waits else None,
            "median_h": _r(_median(waits)) if waits else None,
            "wip": _r((wip.get(person) or {}).get("wip")),
            "stories": stories.get(person, 0),
        }
        if row["reviews"] or row["stories"] or (row["wip"] or 0) > 0:
            rows.append(row)
    rows.sort(key=lambda row: (
        -(row["reviews"] or 0), -(row["wip"] or 0.0), row["person"] or "",
    ))
    visible = rows[:10]
    owed_rows = [
        row for row in delivery.get("rows") or ()
        if any(person and person not in bots for person in (row.get("waiting_on") or ()))
    ]
    total_prs = len(owed_rows)
    slots = sum(row["reviews"] for row in rows)
    debtors = [row for row in rows if row["reviews"] > 0]
    oldest = max((row["oldest_h"] or 0.0 for row in debtors), default=0.0)
    # M5: the unassigned open-PR wait the review slots cannot see.
    unassigned_waits = [
        float(row["waiting_hours"]) for row in delivery.get("rows") or ()
        if not (row.get("waiting_on") or ())
        and row.get("waiting_hours") is not None
    ]
    unassigned = max(unassigned_waits) if unassigned_waits else None
    kpis = [
        _k("people owing reviews", len(debtors), "people", len(debtors)),
        _k("people active", len(rows), "people", len(rows)),
        _k("PRs owed", total_prs, "PRs", total_prs),
        _k("review slots", slots, "slots", total_prs),
        _k("oldest wait", _r(oldest), "h", slots),
        _k("bots excluded", len(bots), "bots", len(bots)),
    ]
    if unassigned is not None:
        kpis.append(_k("unassigned wait", _r(unassigned), "h",
                       len(unassigned_waits)))
    if visible:
        carriers = [row for row in rows if (row["wip"] or 0) > 0]
        carrier = max(
            carriers, key=lambda row: (row["wip"] or 0.0, row["person"] or ""),
        ) if carriers else None
        answer = (
            f"{_fmt(total_prs)} PRs are owed across {_fmt(slots)} review slots by "
            f"{_fmt(len(debtors))} people; {_fmt(len(rows))} people are active in "
            f"the window and the oldest assigned review wait is {_fmt(oldest)} h."
        )
        if unassigned is not None:
            if unassigned > oldest:
                answer += (
                    f" The longest open-PR wait with no pending reviewer is "
                    f"{_fmt(unassigned)} h, longer than any assigned wait."
                )
            else:
                answer += (
                    f" The longest open-PR wait with no pending reviewer is "
                    f"{_fmt(unassigned)} h."
                )
        if carrier is not None:
            answer += (
                f" {carrier['person']} carries the highest mean concurrent WIP "
                f"({_fmt(carrier['wip'])} on average)."
            )
    else:
        answer = "No human holds an open PR in this window."
    caveats = [
        "bots excluded from every queue and count",
        "oldest_h and median_h are each person's own open charge (business "
        "hours since their current enlistment or the sentinel gate), never the "
        "PR's waiting_hours — a handover around them does not reset it",
    ]
    capped = _cap_caveat(
        len(visible), len(rows), "people active in the window",
        "most review slots first",
    )
    if capped:
        caveats.append(capped)
    return _envelope(
        tenant=tenant, court=court, days=days, answer=answer, kpis=kpis,
        rows=visible, rows_total=len(rows), caveats=caveats,
        gaps=store_gaps(jira),
        # prd/102 §3: a capped list says so; `rows_total` above is the
        # population, never the page.
        extra={"capped": len(rows) > len(visible)},
    )


# --------------------------------------------------------------------------- #
# /api/digest/person/{pseudonym} — prd/102: the one-call person answer
# --------------------------------------------------------------------------- #
#: prd/102 P1: the team diagnoses that name the **author** as the actor, so the
#: author's item is an ``owes`` row here with the brief's own kind and action.
AUTHOR_DECIDES = frozenset({
    "duplicate_ticket", "stacked_ticket", "stale_done_pr", "no_reviewer",
})

#: prd/102 §1/P9: the typed field allowlist of the one flat ``rows`` list.
#: ``person()`` asserts every row against it, so the contract lives beside the
#: builder instead of only in a test.
_ROW_BASE = frozenset({
    "row_type", "direction", "pr", "role", "phase", "phase_h", "open_h",
    "action",
})
PERSON_ROW_FIELDS: dict[str, frozenset[str]] = {
    "review_owed": _ROW_BASE | frozenset({
        "turn_h", "asked_since", "charged", "reviewers_pending",
        "reviewers_total", "author_owed", "kind",
    }),
    "author_waiting": _ROW_BASE | frozenset({"blocked_by_h", "blocked_on", "kind"}),
    "service_wait": _ROW_BASE | frozenset({"court", "kind"}),
}


def _fallback_kind(row: dict, person: str) -> str:
    """The kind when the brief has no item for this PR (a rare catch-all)."""
    if row.get("author") == person:
        return "author_action"
    if (row.get("reviewers_pending") or 0) >= 2 and not (
        row.get("reviewers_approved") or 0
    ):
        return "blocked_review"
    return "review"


def _review_owed_row(row: dict, person: str, charge: dict | None, *,
                     kind: str | None = None,
                     action: str | None = None) -> dict:
    """A row where the person holds the ball (prd/102 §1's ``owes``).

    ``kind`` is the team brief's own diagnosis for this PR (P1): the digest is
    an answer about the person, never a second opinion about the PR.
    """
    return {
        "row_type": "review_owed",
        "direction": "owes",
        "pr": f"{row.get('repo')}#{row.get('number')}",
        "role": (charge or {}).get("role") or (
            "author" if row.get("author") == person else "reviewer"
        ),
        "phase": row.get("phase"),
        "turn_h": (charge or {}).get("turn_h"),
        "asked_since": (charge or {}).get("asked_since"),
        "charged": bool((charge or {}).get("charged")),
        "phase_h": row.get("phase_h"),
        "open_h": row.get("open_h"),
        "kind": kind or _fallback_kind(row, person),
        "action": action,
        "reviewers_pending": row.get("reviewers_pending"),
        "reviewers_total": row.get("reviewers_total"),
        # the author's own debt (P4): a reviewer can never be the author
        # (``enlist()`` skips them), so this is not "self-review"
        "author_owed": bool(row.get("author") == person),
    }


def _wait_row(row: dict, person: str, bots: set[str], *,
              kind: str | None = None,
              action: str | None = None) -> dict:
    """A row where someone else holds the ball (prd/102 §1's ``waits``).

    ``waits`` rows never carry ``turn_h``: the author has no charge of their
    own, so the clock is the longest pending reviewer's, named
    ``blocked_by_h`` (P3: one clock per name, and it must be the person's).
    """
    base = {
        "direction": "waits",
        "pr": f"{row.get('repo')}#{row.get('number')}",
        "role": "author",
        "phase": row.get("phase"),
        "phase_h": row.get("phase_h"),
        "open_h": row.get("open_h"),
        "action": action,
    }
    pending = [
        name for name in (row.get("waiting_on") or ())
        if name != person
        and name not in bots
        and name not in SYNTHETIC
    ]
    if pending:
        charges = {
            charge.get("person"): charge for charge in (row.get("charges") or ())
        }
        turns = [
            charges[name].get("turn_h") for name in pending
            if name in charges and charges[name].get("turn_h") is not None
        ]
        return {
            **base,
            "row_type": "author_waiting",
            "blocked_by_h": max(turns) if turns else None,
            "blocked_on": sorted(pending),
            "kind": kind or row.get("ball") or row.get("phase"),
        }
    if row.get("ball") == "ready":
        # nobody personally owes this: the merge click is a service court
        return {**base, "row_type": "service_wait", "court": "ready",
                "kind": None, "action": None}
    if row.get("ci"):
        return {**base, "row_type": "service_wait", "court": "ci",
                "kind": None, "action": None}
    # no reviewer asked and no service court: the review queue itself
    return {
        **base,
        "row_type": "author_waiting",
        "blocked_by_h": None,
        "blocked_on": [],
        "kind": kind or row.get("ball") or row.get("phase"),
    }


def person(*, tenant: str, court, delivery: dict, jira, person: str,
           days: float | None = None) -> dict:
    """One person, both directions, in one ≤ 4 KB payload (prd/102).

    ``owes`` is the person in the delivery row's holders (pending reviewer, or
    the author whose debt stands); ``waits`` is the author/assignee of an item
    they are not holding — a review ball or a service court. One flat ``rows``
    list with ``direction`` on every row and a typed ``row_type`` allowlist, so
    the two families do not have to share a shape (F3/N7). The clocks never
    cross: ``turn_h`` is ``owes`` only, ``waits`` carries ``blocked_by_h``.

    Every row's ``kind``/``action`` is the **team brief's own diagnosis** for
    that PR (prd/102 P1, ``what_next.diagnoses``): the digest cannot call a
    duplicate ``review`` or an un-reviewed PR ``author_waiting``. A service
    court (``ready``/``ci``) keeps its own row family, since nobody personally
    owes it.
    """
    # Local import: server.what_next imports this module, so the diagnosis is
    # shared without a module-level cycle.
    from server import what_next as what_next_view

    kind = resolve_person_kind(court, jira, person)
    bots = set(getattr(court, "bots", ()) or ())
    rows_in = list(delivery.get("rows") or ())
    diagnosis = what_next_view.diagnoses(court, jira) if kind != "bot" else {}
    owed: list[dict] = []
    waits: list[dict] = []

    def service_court(row: dict) -> bool:
        pending = [
            name for name in (row.get("waiting_on") or ())
            if name not in bots and name not in SYNTHETIC
        ]
        return not pending and (row.get("ball") == "ready" or bool(row.get("ci")))

    if kind != "bot":
        for row in rows_in:
            waiting = list(row.get("waiting_on") or ())
            charge = next(
                (entry for entry in row.get("charges") or ()
                 if entry.get("person") == person),
                None,
            )
            pr_id = f"{row.get('repo')}#{row.get('number')}"
            item = diagnosis.get(pr_id)
            brief_kind = (item or {}).get("kind")
            brief_action = what_next_view.action_for(item, person)
            if person in waiting:
                owed.append(_review_owed_row(
                    row, person, charge, kind=brief_kind, action=brief_action,
                ))
            elif row.get("author") == person:
                if service_court(row):
                    # the merge click / a running build is a service court
                    waits.append(_wait_row(row, person, bots))
                elif (
                    item is not None
                    and brief_kind in AUTHOR_DECIDES
                    and person in (item.get("people") or ())
                ):
                    # the brief names the author as the actor (no_reviewer,
                    # duplicate, stacked, Done): the action is theirs, so the
                    # row is `owes` with the brief's kind — never a bare
                    # `author_waiting` with nobody to wait on (P1).
                    owed.append(_review_owed_row(
                        row, person, charge,
                        kind=brief_kind, action=brief_action,
                    ))
                else:
                    waits.append(_wait_row(
                        row, person, bots,
                        kind=brief_kind, action=brief_action,
                    ))

    def order(rows: list[dict], *, owed_rows: bool) -> list[dict]:
        if owed_rows:
            return sorted(
                rows,
                key=lambda item: (-(item.get("turn_h") or 0.0), item["pr"]),
            )
        return sorted(
            rows,
            key=lambda item: (
                -(item.get("blocked_by_h") or item.get("open_h") or 0.0),
                item["pr"],
            ),
        )

    rows = order(owed, owed_rows=True) + order(waits, owed_rows=False)
    for row in rows:
        allowed = PERSON_ROW_FIELDS.get(row["row_type"])
        if allowed is None or not set(row) <= allowed:
            raise ValueError(
                f"person row {row['row_type']} carries unlisted field(s): "
                f"{sorted(set(row) - set(allowed or ())) }"
            )
    open_total = len(rows_in)
    own_items = sum(1 for row in rows_in if row.get("author") == person)
    oldest = max(
        (row.get("open_h") for row in rows if row.get("open_h") is not None),
        default=None,
    )
    kpis = [
        {**_k("owes", len(owed), "PRs", len(owed)), "of": open_total},
        {**_k("waits", len(waits), "PRs", len(waits)), "of": own_items},
        _k("oldest item", _r(oldest), "h", len(rows)),
    ]
    if rows:
        answer = (
            f"{person} owes {_fmt(len(owed))} of {_fmt(open_total)} open PRs and "
            f"waits on {_fmt(len(waits))} of {_fmt(own_items)} of their own; the "
            f"oldest item is {_fmt(_r(oldest))} h old."
        )
    else:
        answer = (
            f"{person} owes {_fmt(len(owed))} of {_fmt(open_total)} open PRs and "
            f"waits on {_fmt(len(waits))} of {_fmt(own_items)} of their own; "
            "nothing is blocked on them."
        )
    caveats = [
        "turn_h is the person's own open charge (business hours since the "
        "current enlistment or the sentinel gate), never the PR's last handover",
        "waits rows carry blocked_by_h (the longest pending reviewer's own "
        "charge) and never a turn_h: the author has no charge of their own",
        "open_h is since the item was created; phase_h is the current derived "
        "phase's run",
        "kind and action are the team brief's own diagnosis for that PR; a "
        "service court (ready/ci) keeps its own row because nobody owes it",
    ]
    if any(row.get("row_type") == "review_owed"
           and row.get("charged") is False for row in rows):
        caveats.append(
            "charged:false with no clock means nobody is charged on the item "
            "yet: a gated sentinel before its peers answer, or an author-owned "
            "item with no reviewer (the review queue holds it)"
        )
    if kind == "bot":
        caveats.append(
            "this pseudonym is a bot: bots hold no human debt and are excluded "
            "from every wait-hour projection"
        )
    elif kind == "sentinel":
        caveats.append(
            "this pseudonym is a sentinel: it is counted and its charge opens at "
            "the gate (every peer answered), never before"
        )
    gaps = store_gaps(jira) + [
        {
            "field": "sprint",
            "why": "sprint scope is not a dimension of the person answer "
                   "(prd/85 owns the sprint surface)",
        },
    ]
    # prd/102 §5: assignee-owned work with no PR is only a count today, so it
    # ships as a named gap rather than as silence on the `waits` side.
    open_keys = {
        str(key)
        for row in rows_in
        for key in (row.get("tickets") or ())
    }
    unlinked = [
        story for story in (getattr(jira, "stories", ()) or ())
        if (story.assignee or story.actor) == person
        and (story.state or "open") == "open"
        and str(story.key) not in open_keys
    ]
    if unlinked:
        gaps.append({
            "field": "assignee_work",
            "why": (
                f"{len(unlinked)} open story{'ies' if len(unlinked) != 1 else ''} "
                "this person owns name no open PR; the store keeps no per-story "
                "hours or cause for them (the people digest counts them only) "
                "and cannot always split assignee from reporter"
            ),
        })
    return _envelope(
        tenant=tenant, court=court, days=days, answer=answer, kpis=kpis,
        rows=rows, rows_total=len(rows), caveats=caveats, gaps=gaps,
        extra={
            "person": person,
            "person_kind": kind,
            "scope": {
                "kind": "person",
                "population": "open PRs",
                "of": open_total,
            },
        },
    )


# --------------------------------------------------------------------------- #
# /api/digest/reviews — Q19, Q20, Q21
# --------------------------------------------------------------------------- #
def reviews(*, tenant: str, court, jira, sizes: dict, window,
            days: float | None, path=None, paths=None) -> dict:
    """First human review, rounds, size caps and the oversize PRs' cost."""
    blocks = _batched(
        path, tenant,
        ["time_to_first_review", "rework_loops", "pr_size", "review_cost"],
        window, paths,
    )
    if blocks is None:
        first = insights_rules.time_to_first_review(court, window)
        rounds = insights_rules.rework_loops(court, window)
        pr_size = insights_rules.pr_size(court, window, sizes)
        cost = insights_rules.review_cost(court, window)
    else:
        first = blocks["time_to_first_review"]
        rounds = blocks["rework_loops"]
        pr_size = blocks["pr_size"]
        cost = blocks["review_cost"]
    per_round = cost.get("hours_per_round") or 0.0
    large = [row for row in pr_size.get("rows") or () if row.get("large")]
    large.sort(key=lambda row: (-(row.get("commits") or 0), row.get("id") or ""))
    # M-5: ``median_rounds_merged`` is measured over merged PRs only, so its
    # ``n`` is that population (``rounds_cycle_n``), never the all-PR
    # ``rounds.n``. The p90 / over-target rows below are all-PR and keep it.
    merged_basis = "merged" in str(rounds.get("rounds_median_basis") or "")
    median_rounds = (
        rounds.get("median_rounds_merged") if merged_basis
        else rounds.get("median_rounds")
    )
    median_rounds_n = (
        rounds.get("rounds_cycle_n") if merged_basis else rounds.get("n")
    )
    kpis = [
        _k("first review median", _r(first.get("median_hours")), "h", first.get("n")),
        _k("first review p90", _r(first.get("p90_hours")), "h", first.get("n")),
        _k("median rounds", _r(median_rounds), "rounds", median_rounds_n),
        # M11: the rounds distribution Q19 asks for, from the same
        # ``rework_loops`` the Rules card reads (no invented p85).
        _k("rounds p90", _r(rounds.get("p90_rounds")), "rounds", rounds.get("n")),
        _k("rounds target", rounds.get("target_rounds"), "rounds", rounds.get("n")),
        _k("PRs over round target", rounds.get("prs_over_target") or 0, "PRs",
           rounds.get("n")),
        _k("large PRs", pr_size.get("large_prs") or 0, "PRs", pr_size.get("n")),
        _k("median commits", _r((pr_size.get("commits") or {}).get("median")), "commits",
           pr_size.get("n")),
        _k("hours per round", _r(per_round, 1), "h", cost.get("n")),
    ]
    rows = [
        {
            "pr": row.get("id"),
            "commits": row.get("commits"),
            "rounds": row.get("rounds"),
            "first_review_h": _r(row.get("first_review_hours")),
            "est_h": _r(per_round * float(row.get("rounds") or 0), 1),
        }
        for row in large[:6]
    ]
    if first.get("median_hours") is not None:
        answer = (
            f"First human review waits {_fmt(_r(first.get('median_hours')))} h "
            f"median over {_fmt(first.get('n') or 0)} PRs; "
            f"{_fmt(pr_size.get('large_prs') or 0)} PRs are over the size cap and "
            f"an extra round costs about {_fmt(_r(per_round, 1))} h."
        )
    else:
        # No first review is *measured* (an empty window, or PRs with no review
        # remark yet). The old sentence called ``_fmt(None)`` and turned a legal
        # call into a 503; a null is not a number and must read as one.
        answer = (
            "No measured first human review in this window; "
            f"{_fmt(pr_size.get('large_prs') or 0)} PRs are over the size cap and "
            f"an extra round costs about {_fmt(_r(per_round, 1))} h."
        )
    if rounds.get("p90_rounds") is not None:
        # the target is a constant in ``rework_loops``, but a cached/older
        # payload may not carry it — never format a null into the sentence
        target = rounds.get("target_rounds")
        against = (
            f"against a target of {_fmt(target)}; " if target is not None
            else "against the round target; "
        )
        answer += (
            f" The p90 PR has {_fmt(rounds.get('p90_rounds'))} review rounds "
            f"{against}{_fmt(rounds.get('prs_over_target') or 0)} PRs exceed "
            "the target."
        )
    caveats = [
        _top(first.get("basis"), 300),
        "diff size is not captured yet, so the size cap reads commits only"
        if (pr_size.get("diff_size") or {}).get("pending") else None,
    ]
    gaps = store_gaps(jira) + source_gaps(court)
    if first.get("median_hours") is None:
        # the null kpi is honest only with the reason beside it
        gaps.insert(0, {
            "field": "first review",
            "why": "no measured first human review in this window",
        })
    if median_rounds is None:
        # M-5: a null median with a non-zero population was the bug; say why
        # the median has no population of its own instead of pairing it with
        # the all-PR count.
        gaps.insert(0, {
            "field": "median rounds",
            "why": (
                f"{_fmt(median_rounds_n or 0)} merged PRs in this window; the "
                "median rounds is measured over merged PRs only"
            ),
        })
    if (pr_size.get("diff_size") or {}).get("pending"):
        gaps.insert(0, {"field": "diff_size", "why": "not captured yet"})
    capped = _cap_caveat(
        len(rows), len(large), "oversize PRs", "most commits first",
    )
    if capped:
        caveats.append(capped)
    return _envelope(
        tenant=tenant, court=court, days=days, answer=answer, kpis=kpis,
        rows=rows, rows_total=pr_size.get("large_prs") or 0,
        caveats=caveats, gaps=gaps,
    )


# --------------------------------------------------------------------------- #
# /api/digest/worklog — Q22
# --------------------------------------------------------------------------- #
def worklog(*, tenant: str, court, jira, window, days: float | None,
            path=None, paths=None) -> dict:
    """Logged vs active hours, the late share and the per-story delay rows."""
    blocks = _batched(path, tenant, ["worklog_cross_check"], window, paths)
    check = (
        jira_analysis.worklog_cross_check(court, jira, window)
        if blocks is None
        else blocks["worklog_cross_check"]
    )
    kpis = [
        _k("logged", _r(check.get("logged_hours")), "h", check.get("worklogs")),
        _k("active (PR)", _r(check.get("active_hours")), "h",
           check.get("stories_with_prs")),
        _k("logged / active", _r(check.get("logged_to_active_ratio")), "ratio",
           check.get("stories_with_prs")),
        _k("mean delay", _r(check.get("mean_delay_days")), "d", check.get("worklogs")),
        _k("stories logged", check.get("stories_with_worklogs") or 0, "stories",
           check.get("stories")),
    ]
    # m2 (round 2): "0 % late" over zero worklogs is not a measurement; the
    # answer already says the window has no worklog events.
    if check.get("worklogs"):
        kpis.insert(3, _k(
            "logged late", _pct(check.get("late_share")), "%", check.get("worklogs"),
        ))
    rows = [
        {
            "key": row.get("key"),
            "logged_h": _r(row.get("logged_hours")),
            "logs": row.get("worklogs"),
            "late": row.get("late_worklogs"),
            "delay_d": _r(row.get("mean_delay_days")),
        }
        for row in (check.get("rows") or ())[:6]
    ]
    if check.get("available"):
        answer = (
            f"{_fmt(_r(check.get('logged_hours')))} h were logged against "
            f"{_fmt(_r(check.get('active_hours')))} h of visible PR work, and "
            f"{_fmt(_pct(check.get('late_share')))}% of "
            f"{_fmt(check.get('worklogs'))} worklogs were a week late."
        )
    else:
        answer = "The window has no worklog events, so logging cannot be cross-checked."
    caveats = [
        "active (PR) counts only PR intervals in an active/rebasing phase; a "
        "story with no PR adds nothing to the denominator",
    ]
    capped = _cap_caveat(
        len(rows), len(check.get("rows") or ()), "stories with a logged delay",
        "longest mean delay first",
    )
    if capped:
        caveats.append(capped)
    gaps = store_gaps(jira)
    if not check.get("available"):
        gaps.insert(0, {"field": "worklogs", "why": _top(check.get("note"), 100)})
    return _envelope(
        tenant=tenant, court=court, days=days, answer=answer, kpis=kpis,
        rows=rows, rows_total=check.get("stories_with_worklogs") or 0,
        caveats=caveats, gaps=gaps,
    )


# --------------------------------------------------------------------------- #
# /api/digest/hygiene — Q11, Q24 (the new composition)
# --------------------------------------------------------------------------- #
def hygiene(*, tenant: str, court, jira, threads: list[dict], delivery: dict,
            window, days: float | None, path=None, done=None,
            paths=None) -> dict:
    """The data inconsistencies in one place: the four lists, boundaries, labels.

    This is the digest prd/95 calls **new composition**: each piece already
    exists (``done_but_open``, the Done-without-merge predicate, the
    decomposition's missing-boundary census, ``comment_tax``'s label counts),
    but no screen puts them together.
    """
    # One engine: ``done`` is the ported ``done_keys`` from the extension, and
    # the route always passes it. A refusal is a stated 503 — the digest never
    # recomputes the keys with ``analysis.jira.done_keys`` and answers 200 from
    # Python (port review 2, §1 row 4).
    if done is None:
        raise rust_compute.EngineUnavailable(
            "the hygiene digest needs the analysis engine's done keys")
    done_open = delivery.get("done_open") or {}
    merged_open_rows = list(done_open.get("rows") or ())
    merged_open_keys = {row.get("key") for row in merged_open_rows if row.get("key")}

    closed_unmerged: list[str] = []
    no_pr: list[str] = []
    for story in jira.stories:
        if not story.prs:
            no_pr.append(story.key)
            continue
        if story.key not in done:
            continue
        merged = any(state.pr.get("state") == "merged" for state in story.prs)
        open_pr = any(state.pr.get("closed_ts") is None for state in story.prs)
        if not merged and not open_pr:
            closed_unmerged.append(story.key)

    # M6: these are store-consistency checks, not a windowed metric. Every
    # population below is all-time, so ``days`` cannot change a count.
    store_window = insights_rules.window_for(court, None, jira)
    store_blocks = _batched(
        path, tenant,
        ["waiting_time_decomposition", "comment_tax"],
        store_window, paths,
    )
    if store_blocks is None:
        decomposition = jira_analysis.waiting_time_decomposition(
            court, jira, store_window)
        labels = insights_rules.comment_tax(court, threads, store_window)
    else:
        decomposition = store_blocks["waiting_time_decomposition"]
        labels = store_blocks["comment_tax"]
    missing = decomposition.get("missing_boundaries") or {}
    missing_total = sum(int(value) for value in missing.values())
    kinds = labels.get("kinds") or {}
    considered = int(labels.get("threads") or 0)
    classified = int(labels.get("classified") or 0)
    review = int(kinds.get("review") or 0)
    admin = int(kinds.get("admin") or 0)
    bots = int(kinds.get("bot") or 0) + int(kinds.get("bot_request") or 0)
    ci = int(kinds.get("ci_notice") or 0) + int(kinds.get("ci_finding") or 0)
    # M7: the kinds partition the considered threads; "unclassified" is the
    # complement of ``classified``, a second axis — never a label beside them.
    other = max(0, considered - (review + admin + bots + ci))
    unclassified = max(0, considered - classified)
    snapshot_age = max(0, (datetime.now(timezone.utc).date() - court.snapshot.date()).days)

    kpis = [
        _k("merged but open", len(merged_open_keys), "stories", len(jira.stories)),
        _k("closed without merge", len(closed_unmerged), "stories", len(jira.stories)),
        _k("stories with no PR", len(no_pr), "stories", len(jira.stories)),
        _k("missing boundaries", missing_total, "events", decomposition.get("stories")),
        _k("boundary kinds", len(missing), "kinds", len(missing)),
        _k("considered threads", considered, "threads", considered),
        _k("classified threads", classified, "threads", considered),
        _k("unclassified threads", unclassified, "threads", considered),
        _k("label review", review, "threads", considered),
        _k("label admin", admin, "threads", considered),
        # bot_request/ci_notice/ci_finding are folded into their family so the
        # four label kinds below sum to the considered threads.
        _k("label bot", bots, "threads", considered),
        _k("label ci", ci, "threads", considered),
        _k("snapshot age", snapshot_age, "d", 1),
    ]
    if other:
        kpis.append(_k("label other", other, "threads", considered))
    rows: list[dict] = []
    for row in merged_open_rows[:4]:
        rows.append({"kind": "merged_open", "key": row.get("key"),
                     "pr": row.get("number")})
    for key in sorted(closed_unmerged)[:4]:
        rows.append({"kind": "closed_unmerged", "key": key})
    for key in sorted(no_pr)[:4]:
        rows.append({"kind": "no_pr", "key": key})
    for boundary, count in sorted(missing.items()):
        rows.append({"kind": "boundary", "boundary": boundary, "count": count})
    answer = (
        f"Store-wide, {_things(len(merged_open_keys), 'Done ticket')} "
        f"{'has' if len(merged_open_keys) == 1 else 'have'} an open PR, "
        f"{_fmt(len(closed_unmerged))} are Done with only unmerged PRs and "
        f"{_fmt(len(no_pr))} stories have no PR at all; "
        f"{_fmt(missing_total)} boundaries are missing across "
        f"{_fmt(len(missing))} kinds. The rows list the first few of each story "
        "list plus every boundary kind."
    )
    caveats = [
        _top((labels.get("classifier") or {}).get("note"), 240),
        "store-wide consistency checks: days does not change these counts",
        "'closed without merge' excludes Done tickets with an open PR — that is "
        "the merged-but-open list above it",
    ]
    gaps = store_gaps(jira)
    if not jira.stories:
        gaps.insert(0, {"field": "stories", "why": "no Jira layer in this store"})
    if not done_open.get("available") and done_open.get("unavailable_reason"):
        gaps.insert(0, {"field": "merged_open",
                        "why": _top(done_open.get("unavailable_reason"), 100)})
    return _envelope(
        tenant=tenant, court=court, days=None, answer=answer, kpis=kpis,
        rows=rows, rows_total=len(rows),
        caveats=caveats, gaps=gaps, scope="store-wide",
        window={"days": None, "label": "store"}, rows_total_shown=True,
    )
