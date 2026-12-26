"""The ``what_next`` morning brief (prd/98 Part B).

One deterministic answer to *"what should each person look at next to unblock
the team?"*: the top team blockers ranked by a fixed, documented score, and one
next action per human. It is a digest in the prd/95 sense — composition, not a
second analysis:

* the PR facts come from :func:`analysis.query_facts.entity_rows` (``pr``), the
  same rows ``POST /api/query {"shape": "rows", "entity": "pr"}`` returns, so
  the brief and the escape hatch cannot disagree about a PR's age, pending
  reviewers, approvals, ticket states or stale reasons;
* the duplicate/stacked counts come from the ``ticket`` entity row
  (``open_prs``), the same projection prd/98 A2 added;
* hours are the row's own business hours (or wall-clock without a calendar),
  the store's Done set is ``jira.done_keys`` — the fact the delivery page's
  stale reasons already use.

The score is a **product decision** (prd/98 §B4), not a model judgement, and
every number it uses is repeated as a field of the returned blocker, so ``why``
can quote only numbers the reader can see. No titles ever travel.

Envelope (prd/98 §B3)::

    {ok, as_of, tenant, snapshot_age_h, fresh, window, blockers_requested,
     blockers: [{rank, kind, tickets, prs, people, score, age_h, pending,
                 why, actions[, waiting]}],
     people: [{person, person_kind, wip, next, alternates, authored}],
     idle: {count, suggestion[, people, truncated]},
     blocker_total, blocker_instances_total, caveats, gaps}

``blockers_requested`` echoes the ``blockers`` parameter — the response's
``blockers`` array is already named ``blockers``, so the echo needs its own key;
nothing in the builder assumes three. ``blocker_total`` is the number of blocker
**kinds** that fired; ``blocker_instances_total`` counts the instances behind
them (a second Done-ticket PR is an instance even when only the best one is
returned).

The payload is trimmed to **16 KB** (prd/98 §B3's explicit exception to the
digest budget) in this order: idle list → alternates → authored details → ``why``
prose. Every **active** person and their ``next`` are mandatory — a brief that
still cannot fit raises a readable budget failure instead of losing one. A
returned blocker's PR and ticket keys are never trimmed.

``days`` is the brief's stated window (default 28, echo in ``window``). v1 ranks
the **current** snapshot — there is no historical weight yet — so an open PR of
any age is still a blocker and ``days`` changes the label, not the rank.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone

from analysis import query_facts
from analysis.vocabulary import SYNTHETIC
from ingest.store import iso
from server import digest as digest_view

#: prd/98 §B2: the parameter's default, bounds and the days window.
BLOCKER_DEFAULT = 3
BLOCKER_MIN = 1
BLOCKER_MAX = 10
DAYS_DEFAULT = 28
DAYS_MIN = 1
DAYS_MAX = 3650

#: The score's age weight (prd/98 §B4 weights the age term by a day). This is
#: a **ranking weight**, not a conversion from business hours to calendar days
#: — every duration the reader sees stays in the row's business hours. A named
#: constant keeps the conformance grep for "a business duration divided by a
#: day" meaningful (8 h is the one business-day divisor).
SCORE_DAY_HOURS = 24.0

#: prd/98 §B6: a snapshot is fresh for two days; older gets a caveat.
FRESH_HOURS = 48.0

#: The one sentence idle people share (prd/98 §B3).
IDLE_SUGGESTION = "take a zero-reviewer PR or pair on the oldest one"

#: prd/98 §B5: up to two alternates so a person is never told only "no".
MAX_ALTERNATES = 2
#: Authored PRs per person are a supporting detail, not the brief.
MAX_AUTHORED = 3
#: ``include_idle`` lists a bounded page; ``idle.count`` is still the population.
MAX_IDLE_PEOPLE = 100

#: prd/98 §B3: the brief's own **8 KB** budget (an explicit exception to the
#: 4 KB digest rule — every active person is mandatory).
BUDGET_BYTES = 16 * 1024

#: The only gaps this digest owns (prd/98 §B3): an owner, a target, a link.
#: ``titles`` is not listed because the digest never carries a title.
_GAP_FIELDS = ("assignee", "target_end", "links")


class BudgetExceeded(ValueError):
    """The brief cannot fit 8 KB without dropping an active person (§B3)."""


def _now() -> datetime:
    """The wall clock as naive UTC (the store's snapshot convention)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _label(days: float) -> str:
    """A label that matches the number in ``window.days`` (prd/98 §B3)."""
    value = float(days)
    return "1 day" if value == 1 else f"{value:g} days"


def _window(days: float) -> dict:
    return {"days": int(days) if float(days).is_integer() else round(days, 1),
            "label": _label(days)}


def _age(value) -> float | None:
    return None if value is None else round(float(value), 2)


def _fmt(value) -> str:
    return digest_view._fmt(value)


def _person_kind(court, person: str | None) -> str | None:
    """``human``/``bot``/``sentinel`` — the query layer's own classification."""
    return query_facts._person_kind(court, person)


def _human(court, person) -> bool:
    return bool(person) and _person_kind(court, person) == "human"


def _gaps(jira) -> list[dict]:
    """The store's missing owner/target/link facts, never a fabricated null."""
    gaps = [
        gap for gap in digest_view.store_gaps(jira)
        if gap.get("field") in _GAP_FIELDS
    ]
    if not list(getattr(jira, "stories", ()) or ()):
        gaps.insert(0, {"field": "stories", "why": "no Jira layer in this store"})
    return gaps


# --------------------------------------------------------------------------- #
# the facts: the query layer's own PR and ticket rows
# --------------------------------------------------------------------------- #
def _pr_facts(court, jira, ctx) -> tuple[list[dict], bool]:
    """Every open PR as one fact, from the same row ``entity: pr`` returns.

    ``pending`` counts named **human** reviewers still owing a verdict: a
    sentinel is a queue label, not a person to ask. A pending reviewer who is
    also the author is a self-review and never a person's action (prd/98 §B8);
    the second return value says one was seen, so the caller can caveat it.

    No creation window: the brief ranks the **current** snapshot, so an open PR
    older than ``days`` is still a blocker (prd/98 §B2).
    """
    rows = query_facts.entity_rows("pr", court, jira, window=None, ctx=ctx)
    by_id = {
        f"PR:{row.get('repo')}#{row.get('number')}": row for row in rows
    }
    facts: list[dict] = []
    self_review = False
    for state in sorted(court.prs, key=lambda item: item.pr["object_id"]):
        pr = state.pr
        if pr.get("closed_ts") is not None:
            continue
        row = by_id.get(pr["object_id"])
        if row is None:
            continue
        author = row.get("author")
        waiting_all = [
            person for person in (row.get("waiting_on") or ())
            if person and person not in SYNTHETIC
        ]
        if author and author in waiting_all:
            self_review = True
        pending = [
            person for person in waiting_all
            if person != author and _human(court, person)
        ]
        tickets = [str(key) for key in (row.get("tickets") or ())]
        facts.append({
            "pr": row.get("pr"),
            "author": author,
            "author_human": _human(court, author),
            "tickets": tickets,
            "ticket": row.get("ticket"),
            "ticket_state": row.get("primary_ticket_state"),
            "age_h": _age(row.get("age_hours")),
            "pending": pending,
            "pending_n": len(pending),
            "approved_n": int(
                row.get("reviewers_approved")
                if row.get("reviewers_approved") is not None
                else len(row.get("approved") or ())
            ),
            "stale": bool(row.get("stale")),
            "reviewers_total": row.get("reviewers_total"),
            "done_tickets": sorted(
                key for key in tickets if key in ctx.done_keys
            ),
        })
    facts.sort(key=lambda item: item["pr"] or "")
    return facts, self_review


# --------------------------------------------------------------------------- #
# blockers (prd/98 §B4)
# --------------------------------------------------------------------------- #
def _actions(kind: str, people: list[str]) -> list[dict]:
    verb = {
        "duplicate_ticket": "decide the canonical PR",
        "stacked_ticket": "decide the canonical PR",
        "stale_done_pr": "check with the author before reviewing",
        "blocked_review": "review this PR",
        "no_reviewer": "assign a reviewer",
        "oldest_open": "push or close this PR",
    }.get(kind, "review this PR")
    return [{"person": person, "action": verb} for person in people]


#: prd/102 §5: the structural action when a review is spread across too many
#: reviewers. It rides **beside** the personal `next` the brief guarantees, so
#: the reviewer is still told to review and the team is told to focus.
STRUCTURAL_ACTION = "narrow the reviewer set"
#: The pending-reviewer count from which the set is the problem, not the people.
UNFOCUSED_REVIEWERS = 3

#: prd/102 §5: `cause` refines `kind`; `action_kind` says whose move it is.
ACTION_KINDS = {"structural", "personal"}


def _action_kind(kind: str) -> str:
    """Whether the kind's action changes the process or one person's next step."""
    return "structural" if kind in (
        "duplicate_ticket", "stacked_ticket",
    ) else "personal"


#: The duplicate/stacked reviewers' action: they cannot decide the canonical PR.
WAITING_ACTION = "hold until the duplicate is resolved"


def _waiting(people: list[str]) -> list[dict]:
    return [{"person": person, "action": WAITING_ACTION} for person in people]


def _item(*, kind: str, tickets: list[str], prs: list[str],
          people: list[str], score: float, age_h, pending: int,
          why: str, extra: dict | None = None,
          waiting: list[str] | None = None,
          cause: str | None = None,
          action_kind: str | None = None,
          structural_action: dict | None = None) -> dict:
    item = {
        "kind": kind,
        # prd/102 §5: `cause` refines `kind` (never a fourth label) and
        # `action_kind` says whether the action is structural or personal.
        "cause": cause or kind,
        "action_kind": action_kind or _action_kind(kind),
        "tickets": tickets,
        "prs": prs,
        "people": people,
        "score": round(float(score), 2),
        "age_h": age_h,
        "pending": pending,
        "why": why,
        # prd/98's `actions` stays per-person (prd/102 P8); a structural fix
        # rides **beside** it so no consumer meets a `person: null` entry.
        "actions": _actions(kind, people),
    }
    if structural_action is not None:
        item["structural_action"] = structural_action
    if waiting is not None:
        item["waiting"] = _waiting(waiting)
    if extra:
        item.update(extra)
    item["_key"] = min(prs or tickets or [kind])
    return item


def _better(item: dict, best: dict | None) -> bool:
    """The §B4 tie-break: score desc, then age desc, then key asc."""
    if best is None:
        return True
    if item["score"] != best["score"]:
        return item["score"] > best["score"]
    age, other = item["age_h"] or 0.0, best["age_h"] or 0.0
    if age != other:
        return age > other
    return item["_key"] < best["_key"]


def _best(items: list[dict]) -> dict | None:
    best = None
    for item in items:
        if _better(item, best):
            best = item
    return best


def _blockers(facts: list[dict], tickets: dict[str, dict]) -> tuple[list[dict], list[dict]]:
    """One candidate per kind that fired, best instance, prd/98 §B4.

    Which tickets are duplicates is the ``ticket`` entity row's own
    ``open_prs`` count (prd/98 A2); the PR list is the matching open rows.
    A PR (and a ticket) is diagnosed by **one** kind only: the kinds run in a
    fixed order (duplicate → stale → blocked → stacked → no_reviewer → oldest)
    and every later kind excludes the PRs and tickets already covered, so
    duplicate+stacked can never return the same PR set twice (QA M8).

    Returns ``(candidates, instances)``: ``candidates`` is the best instance
    per kind (``blocker_total`` counts them) and ``instances`` is **every**
    instance behind them. prd/102 §2 selects from the instances, so a person's
    non-best debt is still visible and a selected row keeps the team's kind,
    role and action — filtering never re-derives the winner.
    """
    candidates: list[dict] = []
    instances: list[dict] = []
    covered: set[str] = set()
    covered_tickets: set[str] = set()

    # duplicate_ticket — one ticket, >= 2 open PRs. The deciding people are the
    # PR **authors**; the pending reviewers cannot decide and are reported as
    # waiting (prd/98 post-QA amendment 3).
    duplicate_tickets: dict[str, list[dict]] = defaultdict(list)
    for fact in facts:
        for ticket in fact["tickets"]:
            duplicate_tickets[ticket].append(fact)
    duplicate_items: list[dict] = []
    for ticket in sorted(duplicate_tickets):
        group = duplicate_tickets[ticket]
        row = tickets.get(ticket)
        if row is None or int(row.get("open_prs") or 0) < 2:
            continue
        if len(group) < 2:
            continue
        authors = sorted({
            fact["author"] for fact in group
            if fact["author_human"]
        })
        waiting = sorted({
            person for fact in group for person in fact["pending"]
            if person not in authors
        })
        approved_prs = sum(1 for fact in group if fact["approved_n"] > 0)
        score = 100 + 10 * (len(group) - 2) + 5 * len(waiting)
        age = max((fact["age_h"] or 0.0) for fact in group)
        why = (
            f"{len(group)} open PRs for one ticket; "
            f"{len(waiting)} reviewers are waiting on it"
        )
        if approved_prs:
            why += f"; {approved_prs} of the PRs already have approvals"
        duplicate_items.append(_item(
            kind="duplicate_ticket", tickets=[ticket],
            prs=sorted(fact["pr"] for fact in group), people=authors,
            score=score, age_h=round(age, 2), pending=len(waiting), why=why,
            extra={"open_prs": len(group), "approved_prs": approved_prs},
            waiting=waiting,
        ))
    instances.extend(duplicate_items)
    best = _best(duplicate_items)
    if best is not None:
        candidates.append(best)
        covered.update(best["prs"])
        covered_tickets.update(best["tickets"])

    # stale_done_pr — an open PR whose ticket is Done. Every Done PR is
    # "diagnosed" by this kind, even when only the best instance is returned:
    # a Done ticket must never reappear as "assign a reviewer" or "oldest".
    stale_items: list[dict] = []
    for fact in facts:
        if not fact["done_tickets"] or fact["pr"] in covered:
            continue
        if set(fact["done_tickets"]) & covered_tickets:
            continue
        age = fact["age_h"] or 0.0
        score = 90 + age / 8.0 + 5 * fact["pending_n"]
        why = (
            f"its ticket is Done while the PR is open; "
            f"{_fmt(age)} h old with {fact['pending_n']} pending reviewer(s)"
        )
        stale_items.append(_item(
            kind="stale_done_pr", tickets=list(fact["done_tickets"]),
            prs=[fact["pr"]], people=list(fact["pending"]),
            score=score, age_h=fact["age_h"], pending=fact["pending_n"],
            why=why,
        ))
    instances.extend(stale_items)
    best = _best(stale_items)
    if best is not None:
        candidates.append(best)
    # A Done PR is never "no reviewer" or "oldest": the Done ticket decides.
    covered.update(
        fact["pr"] for fact in facts if fact["done_tickets"]
    )
    covered_tickets.update(
        ticket for item in stale_items for ticket in item["tickets"]
    )

    # blocked_review — pending >= 2 and no approval. A PR already diagnosed as
    # ``stale_done_pr`` or a duplicate is not also a blocked review: one PR must
    # not fill two blocker slots (prd/98 §B8, post-QA amendment 2).
    blocked_items: list[dict] = []
    for fact in facts:
        if fact["pr"] in covered:
            continue
        if fact["pending_n"] < 2 or fact["approved_n"] > 0:
            continue
        fact_tickets = _tickets_of(fact)
        if set(fact_tickets) & covered_tickets:
            continue
        age = fact["age_h"] or 0.0
        score = 80 + 10 * fact["pending_n"] + age / SCORE_DAY_HOURS
        why = (
            f"{fact['pending_n']} reviewers are pending and none has approved; "
            f"{_fmt(age)} h old"
        )
        # prd/102 §5: "5 assigned, 0 approved" is a structural problem — the
        # reviewer set is the cause — but the reviewer's own `next` (in
        # `people[]`) is untouched: the brief still tells them to review.
        unfocused = (
            fact["pending_n"] >= UNFOCUSED_REVIEWERS and fact["approved_n"] == 0
        )
        blocked_items.append(_item(
            kind="blocked_review", tickets=fact_tickets, prs=[fact["pr"]],
            people=list(fact["pending"]), score=score, age_h=fact["age_h"],
            pending=fact["pending_n"], why=why,
            cause="reviewer_set_unfocused" if unfocused else None,
            action_kind="structural" if unfocused else "personal",
            structural_action=(
                {"action": STRUCTURAL_ACTION} if unfocused else None
            ),
        ))
    instances.extend(blocked_items)
    best = _best(blocked_items)
    if best is not None:
        candidates.append(best)
        covered.update(best["prs"])
        covered_tickets.update(best["tickets"])

    # stacked_ticket — >= 3 open PRs on one ticket. Suppressed when the
    # duplicate ticket already covers the same PRs; a different stacked ticket
    # is still a diagnosis of its own (post-QA amendment 2). It runs after the
    # higher-base per-PR kinds but before ``no_reviewer`` so a stacked ticket is
    # not silently stolen by "assign a reviewer".
    stacked_items: list[dict] = []
    for ticket in sorted(duplicate_tickets):
        if ticket in covered_tickets:
            continue
        group = duplicate_tickets[ticket]
        row = tickets.get(ticket)
        if row is None or int(row.get("open_prs") or 0) < 3:
            continue
        if len(group) < 3 or any(fact["pr"] in covered for fact in group):
            continue
        authors = sorted({
            fact["author"] for fact in group
            if fact["author_human"]
        })
        waiting = sorted({
            person for fact in group for person in fact["pending"]
            if person not in authors
        })
        score = 40 + 5 * (len(group) - 3)
        age = max((fact["age_h"] or 0.0) for fact in group)
        stacked_items.append(_item(
            kind="stacked_ticket", tickets=[ticket],
            prs=sorted(fact["pr"] for fact in group), people=authors,
            score=score, age_h=round(age, 2), pending=len(waiting),
            why=f"{len(group)} open PRs on one ticket",
            extra={"open_prs": len(group)}, waiting=waiting,
        ))
    instances.extend(stacked_items)
    best = _best(stacked_items)
    if best is not None:
        candidates.append(best)
        covered.update(best["prs"])
        covered_tickets.update(best["tickets"])

    # no_reviewer — open, no **current** reviewer and no approval, at least four
    # hours old. The condition is the pending/approved set, not a historical
    # roster: a PR whose only reviewer already landed is an author action
    # (post-QA amendment 5 / QA M7).
    no_reviewer_items: list[dict] = []
    for fact in facts:
        if fact["pr"] in covered:
            continue
        if fact["pending_n"] or fact["approved_n"]:
            continue
        if fact["age_h"] is None or fact["age_h"] < 4:
            continue
        fact_tickets = _tickets_of(fact)
        if set(fact_tickets) & covered_tickets:
            continue
        age = fact["age_h"]
        score = 60 + age / 8.0
        why = f"no reviewer has been asked; {_fmt(age)} h old"
        owner = [fact["author"]] if fact["author_human"] else []
        no_reviewer_items.append(_item(
            kind="no_reviewer", tickets=fact_tickets, prs=[fact["pr"]],
            people=owner, score=score, age_h=age, pending=0, why=why,
        ))
    instances.extend(no_reviewer_items)
    best = _best(no_reviewer_items)
    if best is not None:
        candidates.append(best)
        covered.update(best["prs"])
        covered_tickets.update(best["tickets"])

    # oldest_open — the oldest open PR not covered by another kind. Its owner is
    # the author (push/close), never an ownerless entry (post-QA amendment 5).
    uncovered = [
        fact for fact in facts
        if fact["pr"] not in covered and fact["age_h"] is not None
        and not (set(_tickets_of(fact)) & covered_tickets)
    ]
    if uncovered:
        fact = sorted(
            uncovered, key=lambda item: (-(item["age_h"]), item["pr"]),
        )[0]
        age = fact["age_h"]
        owner = [fact["author"]] if fact["author_human"] else []
        oldest = _item(
            kind="oldest_open", tickets=_tickets_of(fact), prs=[fact["pr"]],
            people=owner,
            score=50 + age / SCORE_DAY_HOURS, age_h=age, pending=fact["pending_n"],
            why=f"the oldest open PR no other blocker covers; {_fmt(age)} h old",
        )
        instances.append(oldest)
        candidates.append(oldest)

    candidates.sort(key=lambda item: (
        -item["score"], -(item["age_h"] or 0.0), item["_key"],
    ))
    for index, item in enumerate(candidates, start=1):
        item["rank"] = index
        item.pop("_key", None)
    return candidates, instances


def _tickets_of(fact: dict) -> list[str]:
    """The PR's primary ticket when the page names one, else every ticket."""
    if fact["ticket"]:
        return [fact["ticket"]]
    return list(fact["tickets"])


# --------------------------------------------------------------------------- #
# the shared diagnosis (prd/102 P1): the brief's own answer per PR
# --------------------------------------------------------------------------- #
def action_for(item: dict | None, person: str | None) -> str | None:
    """What the team brief tells ``person`` to do about one diagnosed item.

    ``waiting`` wins over ``actions``: a reviewer who cannot decide a duplicate
    is told to hold, not to review (prd/98 post-QA amendment 3).
    """
    if not item or not person:
        return None
    for entry in item.get("waiting") or ():
        if entry.get("person") == person:
            return entry.get("action")
    for entry in item.get("actions") or ():
        if entry.get("person") == person:
            return entry.get("action")
    return None


def diagnoses(court, jira, ctx=None) -> dict[str, dict]:
    """``pr -> the team's diagnosis item`` — the brief's one answer per PR.

    Built from the **same** ``_pr_facts``/``_blockers`` the brief uses, so a
    person answer cannot re-label a PR the team calls ``no_reviewer``,
    ``duplicate_ticket`` or ``stale_done_pr`` (prd/102 P1/N2). The brief's
    returned candidates win for their PRs (that is the kind a reader sees in
    the brief); a PR only present as a non-best instance keeps that instance's
    kind, so nobody's debt goes invisible.
    """
    ctx = ctx or query_facts.context(court, jira)
    facts, _self_review = _pr_facts(court, jira, ctx)
    if not facts:
        return {}
    tickets = {
        row.get("key"): row
        for row in query_facts.entity_rows(
            "ticket", court, jira, window=None, ctx=ctx,
        )
    }
    ranked, instances = _blockers(facts, tickets)
    out: dict[str, dict] = {}
    for item in [*ranked, *instances]:
        for pr in item["prs"]:
            out.setdefault(pr, item)
    return out


# --------------------------------------------------------------------------- #
# per-person next actions (prd/98 §B5)
# --------------------------------------------------------------------------- #
def _next_candidate(kind: str, fact: dict) -> dict:
    """One action for one PR, with the numbers its ``why`` may quote."""
    age = fact["age_h"]
    # A Done-ticket PR is diagnosed by the Done ticket: the person action must
    # name that ticket and its state, never the primary open ticket while the
    # why says "Done" (post-QA amendment 4 / QA M5).
    tickets = _tickets_of(fact)
    ticket_state = fact["ticket_state"]
    if kind in ("check_with_author", "resolve_stale") and fact["done_tickets"]:
        tickets = list(fact["done_tickets"])
        ticket_state = "done"
    item = {
        "kind": kind,
        "pr": fact["pr"],
        "tickets": tickets,
        "age_h": age,
        "ticket_state": ticket_state,
    }
    if kind == "review":
        item["approvals"] = fact["approved_n"]
        item["why"] = (
            "has an approval and is closest to landing"
            if fact["approved_n"] else
            "waiting on your review"
        )
    elif kind == "check_with_author":
        item["why"] = (
            "the ticket is Done; check with the author before reviewing"
            if fact["done_tickets"] else
            "the PR is stale; check with the author before reviewing"
        )
    elif kind == "assign_reviewer":
        item["why"] = "no reviewer has been asked"
    elif kind == "resolve_stale":
        item["why"] = (
            "its ticket is Done; resolve the ticket or rebase"
            if fact["done_tickets"] else
            "the PR is stale; rebase or close it"
        )
    else:  # merge
        item["why"] = "approved; merge if CI is green"
    return item


def _person_actions(reviews: list[dict], authored: list[dict]) -> list[tuple]:
    """Every candidate in priority order for one person (prd/98 §B5)."""
    out: list[tuple] = []
    for fact in reviews:
        if not (fact["stale"] or fact["done_tickets"]):
            out.append((0, -fact["approved_n"], -(fact["age_h"] or 0.0),
                        fact["pr"], "review", fact))
    for fact in reviews:
        if fact["stale"] or fact["done_tickets"]:
            out.append((1, 0, -(fact["age_h"] or 0.0),
                        fact["pr"], "check_with_author", fact))
    for fact in authored:
        if (not fact["pending_n"] and not fact["approved_n"]
                and not (fact["stale"] or fact["done_tickets"])):
            out.append((2, 0, -(fact["age_h"] or 0.0),
                        fact["pr"], "assign_reviewer", fact))
    for fact in authored:
        if fact["stale"] or fact["done_tickets"]:
            out.append((3, 0, -(fact["age_h"] or 0.0),
                        fact["pr"], "resolve_stale", fact))
    for fact in authored:
        if fact["approved_n"] > 0:
            out.append((4, 0, -(fact["age_h"] or 0.0),
                        fact["pr"], "merge", fact))
    # (kind, pr) can appear twice only when one row fits two buckets; the
    # earlier priority is the action, so the later duplicate is dropped.
    seen: set[tuple[str, str]] = set()
    unique: list[tuple] = []
    for entry in sorted(out, key=lambda item: item[:5]):
        key = (entry[4], entry[5]["pr"])
        if key in seen:
            continue
        seen.add(key)
        unique.append(entry)
    return unique


def _people(court, jira, facts: list[dict], *,
            include_idle: bool) -> tuple[list[dict], dict]:
    """Humans with current debt, plus the idle count/list (prd/98 §B3/B5)."""
    pending_by: dict[str, list[dict]] = defaultdict(list)
    authored_by: dict[str, list[dict]] = defaultdict(list)
    for fact in facts:
        for person in fact["pending"]:
            pending_by[person].append(fact)
        if _human(court, fact["author"]):
            authored_by[fact["author"]].append(fact)

    # The store's human population is the query layer's ``values person`` set:
    # PR authors, interval holders/authors and story actors, bots and sentinels
    # excluded. Page through its own list instead of re-deriving it.
    humans: list[str] = []
    offset = 0
    while True:
        page = query_facts.describe_values(
            "person", court, jira, offset=offset,
        )
        humans.extend(page.get("values") or ())
        if not page.get("has_more"):
            break
        offset = int(page.get("next_offset") or 0)

    active = sorted(set(pending_by) | set(authored_by))
    rows: list[dict] = []
    for person in active:
        reviews = sorted(pending_by.get(person) or (),
                         key=lambda fact: fact["pr"])
        authored = sorted(authored_by.get(person) or (),
                          key=lambda fact: fact["pr"])
        candidates = _person_actions(reviews, authored)
        oldest = max(
            [(fact["age_h"] or 0.0) for fact in reviews + authored] or [0.0],
        )
        wip = len({fact["pr"] for fact in reviews + authored})
        if candidates:
            priority, _approvals, _age, _key, kind, fact = candidates[0]
            next_action = _next_candidate(kind, fact)
            alts = [
                {"kind": entry[4], "pr": entry[5]["pr"]}
                for entry in candidates[1:1 + MAX_ALTERNATES]
            ]
        else:
            priority = 5
            next_action = {
                "kind": "none",
                "why": (
                    "nothing you own is ready to act on; your open PRs are "
                    "waiting on reviewers"
                ),
            }
            alts = []
        authored_rows = [
            {
                "pr": fact["pr"],
                "age_h": fact["age_h"],
                "has_reviewer": bool(fact["pending_n"]),
            }
            for fact in sorted(
                authored, key=lambda item: (-(item["age_h"] or 0.0), item["pr"]),
            )[:MAX_AUTHORED]
        ]
        row = {
            "person": person,
            "person_kind": _person_kind(court, person),
            "wip": wip,
            "next": next_action,
            "alternates": alts,
            "authored": authored_rows,
            "_priority": priority,
            "_oldest": oldest,
        }
        rows.append(row)

    rows.sort(key=lambda row: (row["_priority"], -row["_oldest"],
                               row["person"]))
    for row in rows:
        row.pop("_priority", None)
        row.pop("_oldest", None)

    idle_people = sorted(set(humans) - set(active))
    idle = {"count": len(idle_people), "suggestion": IDLE_SUGGESTION}
    if include_idle:
        # A bounded page, not a caveat: the caller asked for the people, and
        # ``count`` stays the honest population (post-QA amendment 1 / M3).
        idle["people"] = idle_people[:MAX_IDLE_PEOPLE]
        if len(idle_people) > MAX_IDLE_PEOPLE:
            idle["truncated"] = True
    return rows, idle


# --------------------------------------------------------------------------- #
# the 8 KB trim (prd/98 §B3)
# --------------------------------------------------------------------------- #
#: Room reserved for the truncation flag and its caveat once trimming begins,
#: so the final payload cannot cross the budget *after* the trim loop stops.
TRIM_RESERVE = 256


def _truncation_caveat(parts: list[str]) -> str:
    return (
        f"trimmed for the 8 KB budget: {', '.join(parts)}"
        if parts else "trimmed for the 8 KB budget"
    )


def _fit(payload: dict, budget: int = BUDGET_BYTES) -> dict:
    """Trim in the fixed §B3 order; never drop an active person or their next.

    Order: idle list → alternates → authored details → ``why`` prose. The
    blocker list, every active person, their ``next``, ``blocker_total`` and the
    freshness frame are mandatory. If even the prose cannot make it fit, raise a
    readable budget failure rather than lose a person (prd/98 §B3).
    """
    if digest_view.size(payload) <= budget:
        return payload
    limit = max(0, budget - TRIM_RESERVE)
    parts: list[str] = []

    def over() -> bool:
        return digest_view.size(payload) > limit

    idle = payload["idle"]
    idle_people = idle.get("people")
    while over() and idle_people:
        idle_people.pop()
        idle["truncated"] = True
        if "idle list" not in parts:
            parts.append("idle list")
    if idle_people == []:
        idle.pop("people", None)

    while over():
        trimmed = False
        for row in reversed(payload["people"]):
            if row["alternates"]:
                row["alternates"].pop()
                trimmed = True
                break
        if not trimmed:
            break
        if "alternates" not in parts:
            parts.append("alternates")

    while over():
        trimmed = False
        for row in reversed(payload["people"]):
            if row["authored"]:
                row["authored"].pop()
                trimmed = True
                break
        if not trimmed:
            break
        if "authored details" not in parts:
            parts.append("authored details")

    while over():
        trimmed = False
        for item in reversed(payload["blockers"]):
            if item.get("why"):
                item.pop("why")
                trimmed = True
                break
        if trimmed:
            if "why prose" not in parts:
                parts.append("why prose")
            continue
        for row in reversed(payload["people"]):
            if row["next"].get("why"):
                row["next"].pop("why")
                trimmed = True
                break
        if not trimmed:
            break
        if "why prose" not in parts:
            parts.append("why prose")

    if digest_view.size(payload) > budget:
        raise BudgetExceeded(
            "the what_next brief does not fit the 8 KB budget without dropping "
            "an active person; lower the store's open-PR count or raise the "
            "budget"
        )

    payload["truncated"] = True
    payload["caveats"].append(_truncation_caveat(parts))
    if digest_view.size(payload) > budget:
        raise BudgetExceeded(
            "the what_next brief does not fit the 8 KB budget without dropping "
            "an active person; lower the store's open-PR count or raise the "
            "budget"
        )
    return payload


# --------------------------------------------------------------------------- #
# the digest
# --------------------------------------------------------------------------- #
def _instance_people(item: dict) -> set[str]:
    """Every person an instance names: the deciders and the waiting reviewers."""
    names = {person for person in (item.get("people") or ()) if person}
    names.update(
        entry.get("person") for entry in (item.get("waiting") or ())
        if entry.get("person")
    )
    return names


def _per_person(rows: list[dict], only: set[str] | None = None) -> list[dict]:
    """How many returned blockers name each person (reconciles with the rows).

    ``only`` narrows the tally to the people the request named: in a person
    scope, a structural blocker names every pending reviewer, and reporting the
    others would contradict ``scope.people``.
    """
    counts: dict[str, int] = defaultdict(int)
    for item in rows:
        for person in _instance_people(item):
            if only is None or person in only:
                counts[person] += 1
    return [
        {"person": person, "blockers": count}
        for person, count in sorted(counts.items(), key=lambda pair: (-pair[1], pair[0]))
    ]


def build(*, tenant: str, court, jira, days: float = DAYS_DEFAULT,
          blockers: int = BLOCKER_DEFAULT, include_idle: bool = False,
          people: list[str] | None = None,
          now: datetime | None = None) -> dict:
    """The morning brief for one store snapshot (prd/98 Part B).

    ``people`` (prd/102 §2) **selects** from the team's candidates; it never
    re-derives them. ``_blockers`` is always run on the unfiltered facts, so a
    selected row keeps the team's ``kind``, role and action — a duplicate group
    stays a duplicate even when only one of its reviewers is named, instead of
    turning into "review this PR". The roster (``people[]``/``idle``) is
    unfiltered either way.
    """
    if not BLOCKER_MIN <= int(blockers) <= BLOCKER_MAX:
        raise ValueError(
            f"blockers must be between {BLOCKER_MIN} and {BLOCKER_MAX}"
        )
    if not DAYS_MIN <= float(days) <= DAYS_MAX:
        raise ValueError(f"days must be between {DAYS_MIN} and {DAYS_MAX}")
    wanted = [str(person) for person in (people or ()) if str(person or "")]
    for person in wanted:
        # prd/102 §3: the same address validation as the person digest, so an
        # unknown name is never a silent "nothing blocked" brief.
        digest_view.resolve_person_kind(court, jira, person)

    moment = now or _now()
    age_hours = max(
        0.0, (moment - court.snapshot).total_seconds() / 3600.0,
    )
    # Whole hours, and ``fresh`` is derived from the same displayed number so
    # the payload cannot say "48 h old" and "stale" (prd/98 §B6).
    snapshot_age_h = int(age_hours)
    fresh = snapshot_age_h <= FRESH_HOURS

    ctx = query_facts.context(court, jira)
    facts, self_review = _pr_facts(court, jira, ctx)
    tickets = {
        row.get("key"): row
        for row in query_facts.entity_rows(
            "ticket", court, jira, window=None, ctx=ctx,
        )
    }
    ranked, instances = (
        _blockers(facts, tickets) if facts else ([], [])
    )
    people_rows, idle = _people(court, jira, facts, include_idle=include_idle)

    caveats: list[str] = []
    if not fresh:
        caveats.append(f"store snapshot is {snapshot_age_h} h old")
    if not facts:
        caveats.append("no open PRs at the snapshot")
    if self_review:
        caveats.append(
            "a pending reviewer who is also the PR author was excluded from "
            "personal actions"
        )

    if wanted:
        # prd/102 §2: selection, not a fresh ranking. Instances are sorted by
        # the team's own score and re-ranked within the person's answer; a PR
        # keeps exactly one diagnosis (the highest-scoring instance that names
        # the person), so the same PR cannot be told two things.
        named = set(wanted)
        matched = [
            item for item in instances if _instance_people(item) & named
        ]
        matched.sort(
            key=lambda item: (
                -item["score"], -(item["age_h"] or 0.0), min(item["prs"] or ["~"]),
            )
        )
        selected: list[dict] = []
        seen_prs: set[str] = set()
        for item in matched:
            prs = set(item["prs"] or ())
            if prs & seen_prs:
                continue
            seen_prs.update(prs)
            selected.append(item)
        for index, item in enumerate(selected, start=1):
            item["rank"] = index
            item.pop("_key", None)
        rows = selected
        scope = {
            "kind": "person",
            "people": wanted,
            "population": "open PRs",
            "of": len(facts),
        }
        blocker_total = len({item["kind"] for item in rows})
        instance_total = len(rows)
        if not rows:
            caveats.append(
                f"no team blocker names {', '.join(wanted)}: this answers the "
                "team's candidate list only; the person digest lists every "
                "direction"
            )
        else:
            caveats.append(
                "ranked blockers only: the person digest lists every item the "
                "person owes or waits on, so its counts can be larger"
            )
    else:
        rows = ranked[:int(blockers)]
        scope = {
            "kind": "team",
            "people": [],
            "population": "open PRs",
            "of": len(facts),
        }
        blocker_total = len(ranked)
        instance_total = len(instances)

    payload = {
        "ok": True,
        "as_of": iso(court.snapshot),
        "tenant": tenant,
        "snapshot_age_h": snapshot_age_h,
        "fresh": fresh,
        "window": _window(days),
        "blockers_requested": int(blockers),
        "blockers": rows,
        "people": people_rows,
        "idle": idle,
        "blocker_total": blocker_total,
        "blocker_instances_total": instance_total,
        # prd/102 §2: the two counts reconcile with the rows returned, and the
        # scope names the population both payloads measure.
        "instances_matched": len(rows),
        "kinds_matched": len({item["kind"] for item in rows}),
        "per_person": _per_person(rows, only=set(wanted) if wanted else None),
        "scope": scope,
        "caveats": caveats,
        "gaps": _gaps(jira),
    }
    return _fit(payload)
