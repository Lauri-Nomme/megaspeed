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
                 why, actions}],
     people: [{person, person_kind, wip, next, alternates, authored}],
     idle: {count, suggestion[, people]}, blocker_total, caveats, gaps}

``blockers_requested`` echoes the ``blockers`` parameter — the response's
``blockers`` array is already named ``blockers``, so the echo needs its own key;
nothing in the builder assumes three. The payload is trimmed to 4096 bytes by
dropping alternates first, then idle details, then the lowest-ranked people,
then a blocker's action list; a returned blocker's PR and ticket keys are never
trimmed.

``days`` is the brief's stated window (default 28, echo in ``window``). v1 ranks
the **current** snapshot — there is no historical weight yet — so an open PR of
any age is still a blocker and ``days`` changes the label, not the rank.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone

from analysis import ballcourt
from analysis import query_facts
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

#: The same 4 KB budget as every digest (prd/95).
BUDGET_BYTES = digest_view.BUDGET_BYTES

#: The only gaps this digest owns (prd/98 §B3): an owner, a target, a link.
#: ``titles`` is not listed because the digest never carries a title.
_GAP_FIELDS = ("assignee", "target_end", "links")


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
            if person and person not in ballcourt.SYNTHETIC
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
        "oldest_open": "review this PR",
    }.get(kind, "review this PR")
    return [{"person": person, "action": verb} for person in people]


def _item(*, kind: str, tickets: list[str], prs: list[str],
          people: list[str], score: float, age_h, pending: int,
          why: str, extra: dict | None = None) -> dict:
    item = {
        "kind": kind,
        "tickets": tickets,
        "prs": prs,
        "people": people,
        "score": round(float(score), 2),
        "age_h": age_h,
        "pending": pending,
        "why": why,
        "actions": _actions(kind, people),
    }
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


def _blockers(facts: list[dict], tickets: dict[str, dict]) -> list[dict]:
    """One candidate per kind that fired, best instance, prd/98 §B4.

    Which tickets are duplicates is the ``ticket`` entity row's own
    ``open_prs`` count (prd/98 A2); the PR list is the matching open rows.
    """
    candidates: list[dict] = []

    # duplicate_ticket — one ticket, >= 2 open PRs.
    duplicate_tickets: dict[str, list[dict]] = defaultdict(list)
    for fact in facts:
        for ticket in fact["tickets"]:
            duplicate_tickets[ticket].append(fact)
    best = None
    for ticket in sorted(duplicate_tickets):
        group = duplicate_tickets[ticket]
        row = tickets.get(ticket)
        if row is None or int(row.get("open_prs") or 0) < 2:
            continue
        if len(group) < 2:
            continue
        people = sorted({p for fact in group for p in fact["pending"]})
        approved_prs = sum(1 for fact in group if fact["approved_n"] > 0)
        score = 100 + 10 * (len(group) - 2) + 5 * len(people)
        age = max((fact["age_h"] or 0.0) for fact in group)
        why = (
            f"{len(group)} open PRs for one ticket; "
            f"{len(people)} people are asked to review"
        )
        if approved_prs:
            why += f"; {approved_prs} of them already have approvals"
        item = _item(
            kind="duplicate_ticket", tickets=[ticket],
            prs=sorted(fact["pr"] for fact in group), people=people,
            score=score, age_h=round(age, 2), pending=len(people), why=why,
            extra={"open_prs": len(group), "approved_prs": approved_prs},
        )
        if _better(item, best):
            best = item
    if best is not None:
        candidates.append(best)

    # stale_done_pr — an open PR whose ticket is Done. Every Done PR is
    # "diagnosed" by this kind, even when only the best instance is returned:
    # a Done ticket must never reappear as "assign a reviewer" or "oldest".
    diagnosed: set[str] = {
        fact["pr"] for fact in facts if fact["done_tickets"]
    }
    best = None
    for fact in facts:
        if not fact["done_tickets"]:
            continue
        age = fact["age_h"] or 0.0
        score = 90 + age / 8.0 + 5 * fact["pending_n"]
        why = (
            f"its ticket is Done while the PR is open; "
            f"{_fmt(age)} h old with {fact['pending_n']} pending reviewer(s)"
        )
        item = _item(
            kind="stale_done_pr", tickets=list(fact["done_tickets"]),
            prs=[fact["pr"]], people=list(fact["pending"]),
            score=score, age_h=fact["age_h"], pending=fact["pending_n"],
            why=why,
        )
        if _better(item, best):
            best = item
    if best is not None:
        candidates.append(best)
        diagnosed.update(best["prs"])

    # blocked_review — pending >= 2 and no approval. A PR already diagnosed as
    # ``stale_done_pr`` is not also a blocked review: the Done fact is the
    # action, and one PR must not fill two blocker slots (prd/98 §B8).
    best = None
    for fact in facts:
        if fact["pr"] in diagnosed:
            continue
        if fact["pending_n"] < 2 or fact["approved_n"] > 0:
            continue
        age = fact["age_h"] or 0.0
        score = 80 + 10 * fact["pending_n"] + age / SCORE_DAY_HOURS
        why = (
            f"{fact['pending_n']} reviewers are pending and none has approved; "
            f"{_fmt(age)} h old"
        )
        item = _item(
            kind="blocked_review", tickets=_tickets_of(fact), prs=[fact["pr"]],
            people=list(fact["pending"]), score=score, age_h=fact["age_h"],
            pending=fact["pending_n"], why=why,
        )
        if _better(item, best):
            best = item
    if best is not None:
        candidates.append(best)
        diagnosed.update(best["prs"])

    # no_reviewer — open, nobody was ever asked, at least four hours old.
    # ``has_reviewer`` (prd/98 A3) counts a *pending* reviewer, so a fully
    # approved PR also has none pending; "no reviewer" means no roster and no
    # approval, never a review that already landed.
    best = None
    for fact in facts:
        if fact["pr"] in diagnosed:
            continue
        if (fact["pending_n"] or fact["approved_n"]
                or (fact["reviewers_total"] or 0) > 0):
            continue
        if fact["age_h"] is None or fact["age_h"] < 4:
            continue
        age = fact["age_h"]
        score = 60 + age / 8.0
        why = f"no reviewer has been asked; {_fmt(age)} h old"
        item = _item(
            kind="no_reviewer", tickets=_tickets_of(fact), prs=[fact["pr"]],
            people=[], score=score, age_h=age, pending=0, why=why,
        )
        if _better(item, best):
            best = item
    if best is not None:
        candidates.append(best)
        diagnosed.update(best["prs"])

    # stacked_ticket — >= 3 open PRs on one ticket.
    best = None
    for ticket in sorted(duplicate_tickets):
        group = duplicate_tickets[ticket]
        row = tickets.get(ticket)
        if row is None or int(row.get("open_prs") or 0) < 3:
            continue
        if len(group) < 3:
            continue
        people = sorted({p for fact in group for p in fact["pending"]})
        score = 40 + 5 * (len(group) - 3)
        age = max((fact["age_h"] or 0.0) for fact in group)
        item = _item(
            kind="stacked_ticket", tickets=[ticket],
            prs=sorted(fact["pr"] for fact in group), people=people,
            score=score, age_h=round(age, 2), pending=len(people),
            why=f"{len(group)} open PRs on one ticket",
            extra={"open_prs": len(group)},
        )
        if _better(item, best):
            best = item
    if best is not None:
        candidates.append(best)

    # oldest_open — the oldest open PR not covered by another kind.
    covered = {pr for candidate in candidates for pr in candidate["prs"]}
    covered |= diagnosed
    uncovered = [
        fact for fact in facts
        if fact["pr"] not in covered and fact["age_h"] is not None
    ]
    if uncovered:
        fact = sorted(
            uncovered, key=lambda item: (-(item["age_h"]), item["pr"]),
        )[0]
        age = fact["age_h"]
        item = _item(
            kind="oldest_open", tickets=_tickets_of(fact), prs=[fact["pr"]],
            people=list(fact["pending"]),
            score=50 + age / SCORE_DAY_HOURS, age_h=age, pending=fact["pending_n"],
            why=f"the oldest open PR no other blocker covers; {_fmt(age)} h old",
        )
        candidates.append(item)

    candidates.sort(key=lambda item: (
        -item["score"], -(item["age_h"] or 0.0), item["_key"],
    ))
    for index, item in enumerate(candidates, start=1):
        item["rank"] = index
        item.pop("_key", None)
    return candidates


def _tickets_of(fact: dict) -> list[str]:
    """The PR's primary ticket when the page names one, else every ticket."""
    if fact["ticket"]:
        return [fact["ticket"]]
    return list(fact["tickets"])


# --------------------------------------------------------------------------- #
# per-person next actions (prd/98 §B5)
# --------------------------------------------------------------------------- #
def _next_candidate(kind: str, fact: dict) -> dict:
    """One action for one PR, with the numbers its ``why`` may quote."""
    age = fact["age_h"]
    item = {
        "kind": kind,
        "pr": fact["pr"],
        "tickets": _tickets_of(fact),
        "age_h": age,
        "ticket_state": fact["ticket_state"],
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
                and not (fact["reviewers_total"] or 0)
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
        idle["people"] = idle_people
    return rows, idle


# --------------------------------------------------------------------------- #
# the 4 KB trim (prd/98 §B3)
# --------------------------------------------------------------------------- #
#: Room reserved for the truncation flag and its caveat once trimming begins,
#: so the final payload cannot cross 4096 bytes *after* the trim loop stops.
TRIM_RESERVE = 192


def _truncation_caveat(offered: int, kept: int) -> str:
    if kept < offered:
        return (
            f"people truncated to the top {kept} of {offered} for the 4 KB "
            "budget"
        )
    return "alternates, idle details or blocker actions trimmed for the 4 KB budget"


def _fit(payload: dict, budget: int = BUDGET_BYTES) -> dict:
    """Trim alternates, then idle details, then people; never a blocker key.

    The reserve is the point: the trim loops must stop below the budget minus
    the caveat they are about to add, or the final payload crosses 4 KB the
    moment it explains itself.
    """
    if digest_view.size(payload) <= budget:
        return payload
    limit = max(0, budget - TRIM_RESERVE)
    people = payload["people"]
    offered = len(people)

    while digest_view.size(payload) > limit:
        trimmed = False
        for row in reversed(people):
            if row["alternates"]:
                row["alternates"].pop()
                trimmed = True
                break
        if not trimmed:
            break

    idle_people = payload["idle"].get("people")
    while digest_view.size(payload) > limit and idle_people:
        idle_people.pop()
    if idle_people == []:
        payload["idle"].pop("people", None)

    while digest_view.size(payload) > limit and people:
        people.pop()

    # A blocker's PR/ticket keys are never trimmed, but its action list is a
    # presentation detail; drop those last if even an empty people list is not
    # enough (a very wide stacked blocker).
    while digest_view.size(payload) > limit and any(
        item["actions"] for item in payload["blockers"]
    ):
        for item in reversed(payload["blockers"]):
            if item["actions"]:
                item["actions"].pop()
                break

    payload["truncated"] = True
    payload["caveats"].append(_truncation_caveat(offered, len(people)))

    # The reserve is generous, not an assumption: if the caveat was larger than
    # expected, keep dropping people (then actions) and rewrite the sentence.
    while digest_view.size(payload) > budget and people:
        people.pop()
        payload["caveats"][-1] = _truncation_caveat(offered, len(people))
    while digest_view.size(payload) > budget and any(
        item["actions"] for item in payload["blockers"]
    ):
        for item in reversed(payload["blockers"]):
            if item["actions"]:
                item["actions"].pop()
                break
    return payload


# --------------------------------------------------------------------------- #
# the digest
# --------------------------------------------------------------------------- #
def build(*, tenant: str, court, jira, days: float = DAYS_DEFAULT,
          blockers: int = BLOCKER_DEFAULT, include_idle: bool = False,
          now: datetime | None = None) -> dict:
    """The morning brief for one store snapshot (prd/98 Part B)."""
    if not BLOCKER_MIN <= int(blockers) <= BLOCKER_MAX:
        raise ValueError(
            f"blockers must be between {BLOCKER_MIN} and {BLOCKER_MAX}"
        )
    if not DAYS_MIN <= float(days) <= DAYS_MAX:
        raise ValueError(f"days must be between {DAYS_MIN} and {DAYS_MAX}")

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
    ranked = _blockers(facts, tickets) if facts else []
    people, idle = _people(court, jira, facts, include_idle=include_idle)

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

    payload = {
        "ok": True,
        "as_of": iso(court.snapshot),
        "tenant": tenant,
        "snapshot_age_h": snapshot_age_h,
        "fresh": fresh,
        "window": _window(days),
        "blockers_requested": int(blockers),
        "blockers": ranked[:int(blockers)],
        "people": people,
        "idle": idle,
        "blocker_total": len(ranked),
        "caveats": caveats,
        "gaps": _gaps(jira),
    }
    return _fit(payload)
