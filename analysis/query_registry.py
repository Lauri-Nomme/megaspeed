"""The unified metric registry (prd/96 §5) — contract and safety boundary.

This module is the *one* place a metric's semantics live: its unit, basis,
sample kind, stable sample id fields, window kinds, cohorts, defaults, minimum
sample size, dimensions, aggregates and the page function it must agree with.
The extension's sample builders (and the retired reference emitters in
``tests/support/query_reference.py``) read these records; the query
server validates documents against them; the catalog endpoint projects them.

Three source catalogues seeded this registry but none is identical to it:

* ``analysis.trend`` has series ids with the quantile baked in and no samples;
* ``rules.metrics()`` and ``jira.metrics()`` are hand-written blocks with their
  cohorts inside each function and no samples either;
* the interval timeline has the facts but no metric vocabulary.

The registry therefore declares **samples**, and every metric has an emitter
proved against the page function named in ``computes``.

Phase 2 executes **S5 rows** (one entity per call, allowlisted fields and
types), **S8 absence** (boolean dimensions computed by the page's own
functions) and **S7 joins** (``epic``/``sprint`` with a per-sample-kind
multiplicity and an explicit ``primary``/``explode`` policy), plus
``clip: true`` for overlapped metrics. Phase 3 adds **S4 point** (``holder`` /
``wip`` at an instant; ``at`` defaults to the snapshot), phase 4 adds **S6
compare** (``previous``/``window``/``annotation`` over aggregate metrics) and
phase 6 adds **S9** — ``corr``/``slope`` only for the pinned pairs in
:data:`CORR_PAIRS`, ``histogram`` only for the page's versioned PR-size bins in
:data:`HISTOGRAMS`, and ``share_over`` with a top-level ``reference``. Series
comparison stays out of scope.

Row entities are listed in :data:`ENTITY_FIELDS`: each field is typed and
unit-labelled and comes from the page function that renders it, so
``describe.what=entity`` can answer *"does this row have ``owner``?"* without
the model guessing and retrying.
"""

from __future__ import annotations

#: A grammar/definition change bumps this. The result cache keys on it, so a
#: stale answer can never be served across a definition change (§9.6).
CATALOG_VERSION = "2026-12-11.1"

#: The wire/document grammar version the server accepts. It is sent as ``v``
#: in a query body and echoed as ``document_version`` in every response.
#:
#: v0.47.0 (S9) **keeps version 1**: the five shapes and every required key are
#: unchanged. ``corr``/``slope``/``histogram``/``share_over`` are additional
#: aggregate *names* and ``reference`` was already a reserved top-level key
#: (§6.2), so a v1 document never becomes invalid and no plugin upgrade is
#: forced. A new shape or a changed key would bump this.
#:
#: prd/102 §1 **bumps it to 2**: the holder point gains ``direction``
#: (``owes``|``waits``, defaulting to ``owes``) and the open-charge fields. A
#: ``filters.person`` on the holder point still means "is a holder" unless
#: ``direction: waits`` is asked for, so the default keeps today's rows
#: identical; the version says a caller knows the new default.
#:
#: The move is **additive**, so v1 documents stay valid (prd/102 P3): the
#: server accepts every version in :data:`ACCEPTED_DOCUMENT_VERSIONS` and echoes
#: the current one. Only a new shape or a changed key may retire a version.
DOCUMENT_VERSION = 2
ACCEPTED_DOCUMENT_VERSIONS = (1, DOCUMENT_VERSION)

#: The aggregates the executor understands. The S9 statistics are aggregate
#: names, not shapes, so adding them is additive (§5.6).
AGGREGATES = (
    "count", "count_distinct", "mean", "sum", "min", "max", "last",
    "p50", "p75", "p85", "p90", "p95",
    "corr", "slope", "histogram", "share_over",
)
#: Aggregates that may be qualified with a registry name (``corr:size_wait``,
#: ``histogram:pr_size_lines``). They are only legal on a metric whose record
#: declares the pinned pair / bin set, and never mix with ordinary aggregates
#: in one entry: one entry, one block.
STAT_AGGREGATES = ("corr", "slope", "histogram")
QUANTILES = {
    "p50": 0.50, "p75": 0.75, "p85": 0.85, "p90": 0.90, "p95": 0.95,
}
#: Exact aggregates: a count of zero is a measurement, not a sample, and the
#: current gauge is exact by definition. They are exempt from ``min_n`` (§5.6).
EXACT_AGGREGATES = frozenset({"count", "count_distinct", "last"})

SAMPLE_KINDS = (
    "episode", "interval", "pr", "story", "sprint", "thread", "worklog",
    "handover", "gauge_day", "snapshot", "story_segment", "pr/story",
)
WINDOW_KINDS = ("created", "overlapped", "closed_in", "sampled")
COHORTS = ("all", "completed", "open", "gauge_day", "snapshot")
N_BASES = ("samples", "joined_rows", "buckets")
SHAPES = ("aggregate", "series", "rows", "point", "compare")
#: Series axes. ``day``/``week``/``sprint``/``month`` are **contiguous** time
#: intervals; ``monthday``/``monthweek`` are **folded** positions (prd/103):
#: one point per recurring position, many disjoint month-long intervals
#: collapsed onto one axis.
BUCKETS = ("day", "week", "sprint", "month", "monthday", "monthweek")
#: A folded axis and the most positions it may emit. ``monthday`` is the
#: calendar day (1..31); ``monthweek`` is ``1 + (day-1)//7``, which puts the
#: days of any real month in weeks 1..5 (day 29 starts week 5, and no month
#: reaches day 36).
FOLDED_BUCKETS = {"monthday": 31, "monthweek": 5}


# --------------------------------------------------------------------------- #
# dimensions (§5.3, §5.5)
# --------------------------------------------------------------------------- #
def _dim(name, type_, cardinality, *, title_bearing=False, multiplicity=None,
         join=None, field_pending=False, available=True, phase=0, note=None):
    return {
        "name": name,
        "type": type_,
        "cardinality": cardinality,
        "title_bearing": title_bearing,
        "multiplicity": dict(multiplicity or {}),
        "join": join,
        "field_pending": field_pending,
        "available": available,
        "phase": phase,
        "note": note,
    }


#: The dimension catalogue. ``multiplicity`` is per **sample kind**; an empty
#: map means the dimension is single-valued for every sample kind that carries
#: it. ``join`` is the declaration a joined dimension needs (phase 3);
#: ``field_pending`` is a store fact the server detects per query, not a static
#: promise (§5.3, §5.5).
DIMENSIONS: dict[str, dict] = {
    "person": _dim("person", "string", "high", note=(
        "a human pseudonym; bots and the synthetic sentinel queue are not a "
        "person (§11.6)"
    )),
    "person_kind": _dim("person_kind", "string", "low", note="human|bot|sentinel"),
    "role": _dim("role", "string", "low", note="reviewer|author|owner|queue"),
    "repo": _dim("repo", "string", "low"),
    "pr": _dim("pr", "string", "high", note="repo#number, the page's PR identity"),
    "ticket": _dim(
        "ticket", "string", "high", title_bearing=True,
        multiplicity={"pr": "many", "story": "one"},
        note="primary ticket for a PR sample; the story key for a story sample",
    ),
    "epic": _dim(
        "epic", "string", "high", title_bearing=True,
        # per sample kind: a PR reaches epics through its tickets (many); a
        # story names one (``story.epic_key``). ``episode``/``snapshot`` are
        # PR-shaped samples, ``pr/story`` mixes both and is therefore many.
        multiplicity={
            "pr": "many", "episode": "many", "snapshot": "many",
            "story": "one", "story_segment": "one", "pr/story": "many",
        },
        join={
            "from": "pr",
            "via": "ticket_keys",
            "to": "story.epic_key",
            "to_objects": "epic_objects",
            "fanout": "primary",
        },
        phase=3,
        note=(
            "direct on story samples (story.epic_key); on PR-shaped samples a "
            "join via ticket_keys. ``primary`` is the canonical ticket's epic; "
            "``explode`` repeats a multi-ticket PR and needs count_distinct"
        ),
    ),
    "sprint": _dim(
        "sprint", "integer", "high",
        multiplicity={
            "story": "many", "story_segment": "many", "pr/story": "many",
            "pr": "one", "episode": "one", "snapshot": "one",
        },
        join={
            "from": "pr",
            "via": "ticket_keys",
            "to": "story.sprint_keys",
            "to_objects": "sprint",
            "fanout": "primary",
        },
        phase=3,
        note=(
            "multi-valued for stories across carries (primary = the committed "
            "sprint); single-valued for a PR sample through its ticket"
        ),
    ),
    "state": _dim("state", "string", "low", note=(
        "merged|declined|open for a PR; the store's story state otherwise"
    )),
    "required": _dim("required", "boolean", "low", note=(
        "review_wait: false when the reviewer was still pending at merge "
        "(pending_at_close); such an episode is listed, never blamed"
    )),
    "segment": _dim("segment", "string", "low", note=(
        "a workflow segment from jira.segment_keys"
    )),
    "kind": _dim("kind", "string", "low", note="pr|story sample kind"),
    "has_pr": _dim(
        "has_pr", "boolean", "low", phase=2,
        note=(
            "story samples: the story has at least one PR naming its key "
            "(the hygiene digest's 'stories with no PR'); a PR sample is "
            "always true"
        ),
    ),
    "has_target": _dim(
        "has_target", "boolean", "low", field_pending=True, phase=2,
        note=(
            "the ticket carries a target window (target_start/target_end); "
            "``field_pending`` when this store never ingested one — the block "
            "is then marked pending with a gap, never a bare negative"
        ),
    ),
    "has_links": _dim(
        "has_links", "boolean", "low", field_pending=True, phase=2,
        note=(
            "the ticket carries an issue link (links_out/links_in); pending "
            "on a store that never ingested links"
        ),
    ),
    "merged_open": _dim(
        "merged_open", "boolean", "low", phase=2,
        note=(
            "the ticket is Done while a PR is still open (aging.liveness "
            "``unmerged`` / the Delivery 'Done in Jira, PR open' list)"
        ),
    ),
    "boundary_missing": _dim(
        "boundary_missing", "boolean", "low", phase=2,
        note=(
            "the story's cycle is missing at least one status boundary "
            "(jira.waiting_time_decomposition's missing_boundaries)"
        ),
    ),
    "unobserved": _dim(
        "unobserved", "boolean", "low", phase=2,
        note=(
            "no open PR and no human event inside the dead window: the tail "
            "is unmeasured (aging.liveness ``unobserved``) — or, for a PR "
            "sample, the Delivery row's own unobserved flag"
        ),
    ),
    "abandoned": _dim(
        "abandoned", "boolean", "low", phase=2,
        note=(
            "no open PR and no human event for 10 business days "
            "(aging.liveness ``dead``); re-plan, never chase"
        ),
    ),
    "never_reviewed": _dim(
        "never_reviewed", "boolean", "low", phase=2,
        note=(
            "a PR sample with no human review remark (ballcourt.first_review "
            "is None — rules.time_to_first_review's ``missing``)"
        ),
    ),
}

#: Boolean absence dimensions. A query using one is phase 2, not a silently
#: empty group (§5.5).
ABSENCE_DIMENSIONS = frozenset({
    "has_pr", "has_target", "has_links", "merged_open", "boundary_missing",
    "unobserved", "abandoned", "never_reviewed",
})

#: Dimension -> the sample kind it was declared for. Multiplicity is per
#: dimension **and** sample kind (§5.3); the sample kinds that are not named in
#: a dimension's ``multiplicity`` map are single-valued for it.
SAMPLE_FAMILY = {
    "episode": "pr",
    "snapshot": "pr",
    "pr": "pr",
    "story": "story",
    "story_segment": "story",
    "pr/story": "pr/story",
    "gauge_day": "person",
    "interval": "pr",
    "thread": "thread",
    "worklog": "worklog",
    "sprint": "sprint",
    "handover": "handover",
}


def sample_family(sample_kind: str) -> str:
    return SAMPLE_FAMILY.get(sample_kind, sample_kind)


def multiplicity(dim: str, sample_kind: str) -> str:
    """``"many"``/``"one"`` for one dimension on one metric's sample kind."""
    declared = DIMENSIONS[dim]["multiplicity"]
    return declared.get(sample_family(sample_kind), "one")


# --------------------------------------------------------------------------- #
# row entities (S5, §7.5): allowlisted fields and their types
# --------------------------------------------------------------------------- #
#: ``(name, type, unit)``. The types are the store's, not JSON Schema enums:
#: ``string`` · ``integer`` · ``number`` · ``boolean`` · ``timestamp``,
#: ``string_map`` (a ``{key: state}`` lookup, never free text) and the two array
#: forms. A field is here only when a page renders the same fact; no comment
#: text, no event ``attributes`` blob and no title is ever listed.
ENTITY_FIELDS: dict[str, tuple[tuple, ...]] = {
    "pr": (
        ("pr", "string", None),
        ("repo", "string", None),
        ("number", "integer", None),
        ("ticket", "string", None),
        ("tickets", "string[]", None),
        ("author", "string", None),
        ("state", "string", None),
        ("created", "timestamp", None),
        ("waiting_since", "timestamp", None),
        ("waiting_hours", "number", "h"),
        ("age_hours", "number", "h"),
        ("age_business_days", "number", "d"),
        ("phase", "string", None),
        ("ball", "string", None),
        ("waiting_for", "string", None),
        ("holders", "string[]", None),
        ("waiting_on", "string[]", None),
        ("holder_label", "string", None),
        ("holder_role", "string", None),
        ("stale", "boolean", None),
        ("stale_reasons", "string[]", None),
        ("unobserved", "boolean", None),
        # prd/102 §5: `stalled` (no movement) sits beside `stale` (old); the
        # two flags discriminate, so a row can be one without the other.
        ("stalled", "boolean", None),
        ("blocked", "boolean", None),
        ("ci", "boolean", None),
        ("rebasing", "boolean", None),
        # prd/98 A1/A3: the ticket context a reader would otherwise join by hand
        ("ticket_states", "string_map", None),
        ("ticket_states_more", "integer", None),
        ("primary_ticket_state", "string", None),
        ("has_reviewer", "boolean", None),
        ("reviewers_total", "integer", None),
        ("reviewers_pending", "integer", None),
        ("reviewers_approved", "integer", None),
        ("approved", "string[]", None),
        ("dependents", "integer", None),
        ("impact_hours", "number", "h"),
        ("last_event", "timestamp", None),
        ("last_event_activity", "string", None),
        ("last_event_actor", "string", None),
        ("commits", "integer", None),
        ("never_reviewed", "boolean", None),
        ("has_pr", "boolean", None),
    ),
    "story": (
        ("key", "string", None),
        ("state", "string", None),
        ("assignee", "string", None),
        ("reporter", "string", None),
        ("owner_kind", "string", None),
        ("issue_type", "string", None),
        ("points", "integer", None),
        ("epic", "string", None),
        ("epic_state", "string", None),
        ("sprint", "integer", None),
        ("sprints", "integer[]", None),
        ("created", "timestamp", None),
        ("closed", "timestamp", None),
        ("done_at", "timestamp", None),
        ("age_hours", "number", "h"),
        ("segment", "string", None),
        ("segment_label", "string", None),
        ("waiting_hours", "number", "h"),
        ("waiting_since", "timestamp", None),
        ("segment_note", "string", None),
        ("prs", "string[]", None),
        ("has_pr", "boolean", None),
        ("has_target", "boolean", None),
        ("has_links", "boolean", None),
        ("merged_open", "boolean", None),
        ("boundary_missing", "boolean", None),
        ("unobserved", "boolean", None),
        ("abandoned", "boolean", None),
    ),
    # prd/98 A2: the same STORY object as ``story``, seen through the word the
    # morning question uses ("ticket"). A ticket default projection: no owner,
    # no timeline, and the PR counts that make duplicate work filterable.
    "ticket": (
        ("key", "string", None),
        ("state", "string", None),
        ("issue_type", "string", None),
        ("points", "integer", None),
        ("epic", "string", None),
        ("epic_state", "string", None),
        ("sprint", "integer", None),
        ("created", "timestamp", None),
        ("age_hours", "number", "h"),
        ("prs", "string[]", None),
        ("open_prs", "integer", None),
        ("merged_open", "boolean", None),
        ("done_with_open_pr", "boolean", None),
        ("has_pr", "boolean", None),
        ("has_target", "boolean", None),
        ("has_links", "boolean", None),
    ),
    "thread": (
        ("id", "string", None),
        ("repo", "string", None),
        ("number", "integer", None),
        ("pr", "string", None),
        ("state", "string", None),
        ("created", "timestamp", None),
        ("closed", "timestamp", None),
        ("age_hours", "number", "h"),
        ("comment_kind", "string", None),
        ("comment_type", "string", None),
        ("thread_outcome", "string", None),
        ("severity", "string", None),
        ("anchor_class", "string", None),
        ("classifier_version", "string", None),
    ),
    "worklog": (
        ("ts", "timestamp", None),
        ("actor", "string", None),
        ("key", "string", None),
        ("seconds", "integer", "s"),
        ("hours", "number", "h"),
        ("started", "timestamp", None),
        ("log_delay_hours", "number", "h"),
    ),
    "sprint": (
        ("sprint_id", "integer", None),
        ("sprint_no", "integer", None),
        ("state", "string", None),
        ("start", "timestamp", None),
        ("end", "timestamp", None),
        ("planned_end", "string", None),
        ("days", "number", "d"),
        ("goal_class", "string", None),
        ("stories", "integer", None),
        ("committed", "integer", None),
        ("adopted", "integer", None),
        ("points", "integer", None),
        ("committed_points", "integer", None),
        ("adopted_points", "integer", None),
        ("done", "integer", None),
        ("done_points", "integer", None),
        ("done_by_end", "integer", None),
        ("done_late", "integer", None),
        ("never_done", "integer", None),
        ("unmerged", "integer", None),
        ("open_stories", "integer", None),
        ("carried_in", "integer", None),
        ("carried_out", "integer", None),
        ("late_hours", "number", "h"),
    ),
    "epic": (
        ("epic", "string", None),
        ("state", "string", None),
        ("created", "timestamp", None),
        ("closed", "timestamp", None),
        ("stories", "integer", None),
        ("open_stories", "integer", None),
        ("done_stories", "integer", None),
        ("points", "integer", None),
        ("has_target", "boolean", None),
        ("has_links", "boolean", None),
    ),
    "handover": (
        ("from", "string", None),
        ("to", "string", None),
        ("hours", "number", "h"),
        ("count", "integer", None),
        ("mean_hours", "number", "h"),
        ("per_day", "number", "h"),
        ("prs", "integer", None),
    ),
}

#: Per entity: the deterministic tie-break key, the field a row window anchors
#: on, the default order and whether the entity has a timeline mode.
ENTITY_META: dict[str, dict] = {
    "pr": {
        "key": "pr", "anchor": "created", "order": ["waiting_hours"],
        "timeline": False,
        # The audit of prd/96 §7.5: the S5 example names ``holders``, so the
        # allowlist carries the exact word (not only ``waiting_on``), and the
        # page's canonical ticket is exposed as ``ticket`` for the §8.2 title
        # contract. Documented here so ``describe.what=entity`` answers it.
        "field_notes": {
            "ticket": (
                "the canonical ticket for this PR (ballcourt.primary_ticket, "
                "the same key the pages label it with)"
            ),
            "tickets": "every ticket key the PR names, in store order",
            "holders": (
                "the persons holding the ball now — the same set waiting_on "
                "names (pending reviewers plus the author while their debt "
                "stands); [] when unassigned"
            ),
            "waiting_on": (
                "kept for compatibility; the same persons as holders"
            ),
            "holder_label": (
                "the queue fallback (review queue / ready to merge) when no "
                "human holds the ball"
            ),
            "holder_role": "the holder's role, or the queue's role",
            "waiting_hours": (
                "business hours since the ball was last handed over"
            ),
            "stale_reasons": (
                "the delivery page's own reasons (open too long, ticket Done "
                "while the PR is open); [] when not stale"
            ),
            "ticket_states": (
                "state per ticket key the PR names, joined from the loaded "
                "Jira layer (STORY objects, and EPIC keys the store knows); a "
                "key the store does not know maps to null"
            ),
            "ticket_states_more": (
                "how many ticket keys the bounded map left out (0 when whole)"
            ),
            "primary_ticket_state": (
                "the state of the canonical ticket (``ticket``), so a reader "
                "does not have to look it up in the map"
            ),
            "has_reviewer": (
                "at least one reviewer is still pending (the delivery row's "
                "reviewers_pending > 0). false means nobody is pending: no "
                "reviewer was asked at all (reviewers_approved is 0 too) or "
                "everyone has answered"
            ),
            "reviewers_pending": "reviewers still owing a verdict",
            "reviewers_approved": "reviewers whose approval stands",
            "approved": "the approving reviewers, by pseudonym",
        },
    },
    "story": {"key": "key", "anchor": "created", "order": ["age_hours"],
              "timeline": True,
              "timeline_note": (
                  "state is the event's target status (attributes.to_status); "
                  "the raw attributes blob and comment text are never returned"
              ),
              "field_notes": {
                  "segment": (
                      "the workflow segment the story is in now: the last "
                      "segment with a measured left boundary (jira._cycle's "
                      "ordered bounds)"
                  ),
                  "segment_label": "the segment's human label",
                  "waiting_hours": (
                      "business hours from the segment's start to its right "
                      "boundary, or to the snapshot while it is still open"
                  ),
                  "waiting_since": "the segment's start instant",
                  "segment_note": (
                      "why the segment is not a plain finished span: censored "
                      "(no right boundary yet, hours run to the snapshot) or "
                      "unmeasurable (no created boundary); null when both "
                      "bounds are measured"
                  ),
              }},
    "ticket": {
        "key": "key", "anchor": "created", "order": ["age_hours"],
        "timeline": False,
        "alias_of": "story",
        "note": (
            "the same STORY/TICKET object as entity story, with a ticket "
            "default projection; 'ticket' is the morning vocabulary and "
            "'story' the planning one, so both names answer from one source"
        ),
        "field_notes": {
            "open_prs": (
                "how many of the ticket's ``prs`` are still open; "
                "where {open_prs: {range: {gte: 2}}} finds duplicate work"
            ),
            "prs": "every PR key that names this ticket (open and closed)",
            "merged_open": (
                "the hygiene 'merged but open' case: Done in Jira while a "
                "merged PR is still open"
            ),
            "done_with_open_pr": (
                "Done in Jira while any of its PRs is still open, merged or "
                "not; this is the stale-Done flag what_next ranks"
            ),
            "sprint": "the committed (first) sprint",
        },
    },
    "thread": {"key": "id", "anchor": "created", "order": ["created"],
               "timeline": False},
    "worklog": {"key": "ts", "anchor": "ts", "order": ["ts"], "timeline": False},
    "sprint": {"key": "sprint_id", "anchor": "start", "order": ["start"],
               "timeline": False},
    "epic": {"key": "epic", "anchor": "created", "order": ["stories"],
             "timeline": False},
    "handover": {"key": "from", "anchor": None, "order": ["hours"],
                 "timeline": False},
}

#: The four event fields a story timeline may expose (§7.5). Never the event
#: ``attributes`` blob.
TIMELINE_FIELDS = ("ts", "activity", "actor", "state")

#: S4 point entities (§7.4): one instant, no window and no metric. ``holder``
#: reads the interval row containing ``at`` for the filtered PRs; ``wip`` is the
#: per-person holder count at ``at`` by exact interval overlap — **not** the
#: page's daily gauge (``mean_wip``). The fields are the §7.4 allowlist, typed
#: like the row entities so the model never guesses a name.
POINT_ENTITIES = ("holder", "wip")
POINT_FIELDS: dict[str, tuple[tuple, ...]] = {
    "holder": (
        ("pr", "string", None),
        ("tickets", "string[]", None),
        ("author", "string", None),
        ("holders", "string[]", None),
        ("pending", "string[]", None),
        ("approved", "string[]", None),
        ("phase", "string", None),
        ("ball", "string", None),
        ("waiting_since", "timestamp", None),
        ("age_hours", "number", "h"),
        ("stale_interval", "boolean", None),
        ("gap_since", "timestamp", None),
        # prd/98 A1/A3: the same ticket context the PR rows carry, so a holder
        # point and a rows query cannot disagree about the same PR.
        ("ticket_states", "string_map", None),
        ("ticket_states_more", "integer", None),
        ("primary_ticket_state", "string", None),
        ("stale_reasons", "string[]", None),
        ("has_reviewer", "boolean", None),
        ("reviewers_total", "integer", None),
        ("reviewers_pending", "integer", None),
        ("reviewers_approved", "integer", None),
        # prd/102 §1: the two directions and the open-charge join. ``direction``
        # defaults to ``owes`` (person ∈ holders); ``turn_h``/``asked_since``
        # are that person's own episode, never the PR's last handover. A waits
        # row carries no turn_h (the author has no charge of their own).
        ("direction", "string", None),
        ("turn_h", "number", "h"),
        ("asked_since", "timestamp", None),
        ("charged", "boolean", None),
        ("phase_h", "number", "h"),
        ("open_h", "number", "h"),
    ),
    "wip": (
        ("person", "string", None),
        ("person_kind", "string", None),
        ("wip", "integer", "items"),
    ),
}

#: The dimensions a point filter may name. A holder is filtered by the PR it
#: belongs to (``pr``/``repo``/``ticket``), the person holding it, or the
#: direction that person has on it; a wip slice by the person (and the person
#: kind). These are the same identifiers the metric dimensions use, so a point
#: and an aggregate cannot drift.
POINT_FILTER_DIMS: dict[str, tuple[str, ...]] = {
    "holder": ("pr", "repo", "ticket", "person", "direction"),
    "wip": ("person", "person_kind"),
}

#: prd/102 §1: the two directions a holder point can ask for. ``owes`` is the
#: default, so a document that never mentions direction returns today's rows.
POINT_DIRECTIONS = ("owes", "waits")

#: Filter dimensions that only a point accepts (they are not metric dimensions):
#: ``direction`` is a property of the person-on-item pair, not of a sample.
POINT_ONLY_DIMS = frozenset({"direction"})


def point_fields(name: str) -> dict[str, dict]:
    """The typed allowlist of one point entity, field name -> ``{type, unit}``."""
    return {
        field: {"type": type_, **({"unit": unit} if unit else {})}
        for field, type_, unit in POINT_FIELDS.get(name, ())
    }


#: The high-value dimensions ``describe.what=values`` may list.
VALUE_SETS = ("person", "sprint", "annotation")


def entity_meta(name: str) -> dict | None:
    return ENTITY_META.get(name)


def entity_fields(name: str) -> dict[str, dict]:
    """The typed allowlist of one entity, field name -> ``{type, unit}``."""
    return {
        field: {"type": type_, **({"unit": unit} if unit else {})}
        for field, type_, unit in ENTITY_FIELDS.get(name, ())
    }


def entity_projection(name: str) -> dict:
    if name not in ENTITY_FIELDS:
        raise KeyError(name)
    fields = entity_fields(name)
    meta = ENTITY_META[name]
    notes = meta.get("field_notes") or {}
    projection = {
        "section": "entity",
        "entity": name,
        "key": meta["key"],
        "window_anchor": meta["anchor"],
        "timeline": meta["timeline"],
        "default_order": list(meta["order"]),
        "fields": [
            {
                "name": field,
                **spec,
                **({"note": notes[field]} if field in notes else {}),
            }
            for field, spec in fields.items()
        ],
        "field_count": len(fields),
    }
    if meta.get("alias_of"):
        projection["alias_of"] = meta["alias_of"]
    if meta.get("note"):
        projection["note"] = meta["note"]
    if meta["timeline"]:
        projection["timeline_fields"] = list(TIMELINE_FIELDS)
        if meta.get("timeline_note"):
            projection["timeline_note"] = meta["timeline_note"]
    return projection


# --------------------------------------------------------------------------- #
# S9 — pinned correlation pairs and versioned histograms (§7.9)
# --------------------------------------------------------------------------- #
#: The only correlations the service will compute. A pair is **pinned**: the
#: two variables, the population, the exclusions and the slope unit are registry
#: definitions, never model-provided x/y. ``metric`` is the record that declares
#: the pair (and therefore the anchor a query asks ``corr`` on); ``slope_key`` is
#: the wire name of the slope; ``slope_scale`` multiplies the raw marginal
#: hours-per-x by a readable unit; ``coverage`` says the pair reports the
#: fraction of the eligible population that carries the x variable.
CORR_PAIRS: dict[str, dict] = {
    "rounds_cycle": {
        "id": "rounds_cycle",
        "metric": "rounds",
        "label": "Review rounds vs cycle time",
        "x": {"name": "rounds", "metric": "rounds", "label": "review rounds",
              "unit": "rounds"},
        "y": {"name": "cycle", "metric": "cycle", "label": "cycle",
              "unit": "h"},
        "slope_key": "slope_h_per_round",
        "slope_scale": 1,
        "slope_unit": "h/round",
        "coverage": False,
        "page": "rules.rework_loops (rounds_cycle_correlation / _slope)",
        "definition": (
            "Pearson r between a PR's review rounds (pushes after the first "
            "human review plus unapprovals not caused by a push) and its "
            "created → merged business hours; slope = marginal hours per "
            "extra round."
        ),
        "population": (
            "merged PRs created in the window with a measured created → "
            "merged cycle"
        ),
        "exclusions": [
            "pre-first-review pushes",
            "a pure rebase that lost no approval",
            "push-induced unapprovals",
            "open cycles and declined PRs",
        ],
    },
    "size_wait": {
        "id": "size_wait",
        "metric": "first_review",
        "label": "PR size vs first-review wait",
        "x": {"name": "lines", "metric": None, "label": "changed lines",
              "unit": "lines"},
        "y": {"name": "first_review", "metric": "first_review",
              "label": "first human review wait", "unit": "h"},
        "slope_key": "slope_h_per_100_lines",
        "slope_scale": 100,
        "slope_unit": "h/100 lines",
        "coverage": True,
        "page": (
            "no page-equal counterpart: /api/pr-size correlates size with "
            "cycle time (rules.pr_size), not with first-review wait"
        ),
        "definition": (
            "Pearson r between a PR's captured changed lines (lines_added + "
            "lines_removed, or diff_size) and its created → first human "
            "review business hours; slope = marginal hours per 100 extra "
            "lines. This pair is registry-defined: the page's own size "
            "correlation is size vs **cycle** (rules.pr_size), so the block "
            "is never page-equal."
        ),
        "population": (
            "closed PRs created in the window with a first human review (the "
            "wait is observed at that review; a declined PR's wait is just as "
            "real); coverage = the subset with a captured diff size ÷ that "
            "eligible set"
        ),
        "exclusions": [
            "PRs without a captured diff size (coverage is reported)",
            "PRs with no human first review (bots and CI are not reviews)",
            "open PRs, whose wait is not yet complete",
        ],
    },
}

#: The page's versioned histogram bins (§7.9). Only these may be drawn; the
#: model never supplies edges. Both come from ``rules.pr_size_distribution``
#: verbatim, including the tenant's size cap on an edge, so the server's bars
#: are the page's bars.
HISTOGRAMS: dict[str, dict] = {
    "pr_size_lines": {
        "id": "pr_size_lines",
        "label": "Changed lines per PR",
        "unit": "lines",
        "source": "rules.pr_size_distribution(...)['lines']",
        "value": "diff_size",
        "population": (
            "PRs created in the window, all states; changed lines wherever "
            "the store captured them (coverage names the sized subset)"
        ),
        "definition": (
            "rules.pr_size_distribution's own edges (nice widths, the "
            "tenant's line cap forced onto an edge) and per-bar counts; the "
            "final bar is closed at the top"
        ),
    },
    "pr_size_commits": {
        "id": "pr_size_commits",
        "label": "Commits per PR",
        "unit": "commits",
        "source": "rules.pr_size_distribution(...)['commits']",
        "value": "commits",
        "population": "PRs created in the window, all states",
        "definition": (
            "rules.pr_size_distribution's commit-count edges and counts; the "
            "commit count is always measured, so there is no coverage caveat"
        ),
    },
}

#: The only populations a ``reference`` may be drawn from (§7.9): the whole
#: store history, the same-length window immediately before the query window
#: (default), or the query window itself (legal but circular).
REFERENCE_POPULATIONS = ("all", "previous", "window")


def pair(name: str) -> dict | None:
    return CORR_PAIRS.get(name)


def pairs_for(metric_name: str) -> list[str]:
    return list(METRICS[metric_name]["pairs"])


def histograms_for(metric_name: str) -> list[str]:
    return list(METRICS[metric_name]["histograms"])


def quantile_name(value) -> str | None:
    """The declared percentile name for a numeric quantile (0.85 → ``p85``)."""
    try:
        target = float(value)
    except (TypeError, ValueError):
        return None
    for name, q in QUANTILES.items():
        if abs(q - target) < 1e-9:
            return name
    return None


# --------------------------------------------------------------------------- #
# metric records (§5.1, §5.2)
# --------------------------------------------------------------------------- #
def _metric(name, *, label, description, unit, basis, sample, sample_id,
            window_kinds, cohorts, censored_cohorts=(), default_cohort,
            default_window_kind=None, default_filters=None, min_n, dims, aggs,
            default_aggs, computes, n_basis="samples",
            pairs=(), histograms=()):
    return {
        "name": name,
        "label": label,
        "description": description,
        "unit": unit,
        "basis": basis,
        "sample": sample,
        "sample_id": list(sample_id),
        "window_kinds": list(window_kinds),
        "cohorts": list(cohorts),
        "censored_cohorts": list(censored_cohorts),
        "default_cohort": default_cohort,
        "default_window_kind": default_window_kind or window_kinds[0],
        "default_filters": dict(default_filters or {}),
        "min_n": int(min_n),
        "dims": list(dims),
        "aggs": list(aggs),
        "default_aggs": list(default_aggs),
        "n_basis": n_basis,
        "computes": computes,
        # S9: pinned pair ids and versioned histogram bins this metric anchors.
        "pairs": list(pairs),
        "histograms": list(histograms),
    }


#: ``share_over`` is legal only beside a top-level ``reference`` (§7.9); it
#: counts the filtered samples at or above the reference threshold.
_REVIEW_AGGS = [
    "count", "count_distinct", "mean", "p50", "p75", "p85", "p90", "max",
    "share_over",
]

METRICS: dict[str, dict] = {
    "review_wait": _metric(
        "review_wait",
        label="Review wait (a reviewer's ball)",
        description="Hours a PR sat with a reviewer; not PR opened → merged (cycle).",
        unit="h",
        basis="business",
        sample="episode",
        sample_id=["person", "pr"],
        window_kinds=["overlapped", "closed_in"],
        cohorts=["completed", "open"],
        censored_cohorts=["open"],
        default_cohort="completed",
        default_filters={"required": True},
        min_n=5,
        dims=["person", "person_kind", "role", "repo", "pr", "ticket", "required", "state",
              "epic", "unobserved", "never_reviewed", "merged_open"],
        aggs=_REVIEW_AGGS,
        default_aggs=["count", "mean", "p50", "p85"],
        computes="rules.reviewer_responsiveness",
    ),
    "author_wait": _metric(
        "author_wait",
        label="Author wait (the author's own ball)",
        description="Hours a PR sat with its author carrying open debt.",
        unit="h",
        basis="business",
        sample="episode",
        sample_id=["person", "pr"],
        window_kinds=["overlapped", "closed_in"],
        cohorts=["completed", "open"],
        censored_cohorts=["open"],
        default_cohort="completed",
        min_n=5,
        dims=["person", "person_kind", "repo", "pr", "ticket", "state",
              "epic", "unobserved", "never_reviewed", "merged_open"],
        aggs=_REVIEW_AGGS,
        default_aggs=["count", "mean", "p50", "p85"],
        computes="rules.reviewer_responsiveness (author side)",
    ),
    "wip": _metric(
        "wip",
        label="Work in progress (daily gauge)",
        description=(
            "Open items a person held, sampled once per person per day — the "
            "queue series' own WIP buckets. Quantiles have no page equivalent."
        ),
        unit="items",
        basis="count",
        sample="gauge_day",
        sample_id=["person", "day"],
        window_kinds=["sampled"],
        cohorts=["gauge_day", "snapshot"],
        default_cohort="gauge_day",
        min_n=5,
        dims=["person", "person_kind"],
        aggs=["count", "count_distinct", "mean", "p50", "p75", "p85", "p90",
              "last", "share_over"],
        default_aggs=["count", "mean", "p50", "p85"],
        computes="ballcourt.queue_series (mean WIP)",
    ),
    "in_flight_age": _metric(
        "in_flight_age",
        label="In-flight age (censored)",
        description=(
            "Current age of an open PR on the review clock, at the snapshot. "
            "An age is censored: never add it to a cycle-time sample."
        ),
        unit="h",
        basis="business",
        sample="snapshot",
        sample_id=["pr"],
        window_kinds=["sampled"],
        cohorts=["all"],
        default_cohort="all",
        min_n=5,
        dims=["person", "person_kind", "role", "repo", "pr", "ticket",
              "epic", "sprint", "unobserved", "never_reviewed", "merged_open"],
        aggs=["count", "count_distinct", "mean", "p50", "p75", "p85", "p90",
              "max", "last", "share_over"],
        default_aggs=["count", "mean", "p50", "p85"],
        computes="aging.in_flight",
    ),
    "cycle": _metric(
        "cycle",
        label="Cycle time",
        description="PR created → merged business hours.",
        unit="h",
        basis="business",
        sample="pr",
        sample_id=["pr"],
        window_kinds=["created", "closed_in"],
        cohorts=["completed", "open"],
        censored_cohorts=["open"],
        default_cohort="completed",
        default_window_kind="created",
        min_n=5,
        dims=["person", "person_kind", "repo", "pr", "ticket", "state",
              "epic", "sprint", "unobserved", "never_reviewed", "merged_open"],
        aggs=["count", "count_distinct", "mean", "p50", "p75", "p85", "p90",
              "max", "share_over"],
        default_aggs=["count", "mean", "p50", "p85"],
        computes="rules.cycle_time",
    ),
    "segment_hours": _metric(
        "segment_hours",
        label="Story segment hours",
        description=(
            "Business hours in one ordered workflow segment of a story "
            "(created→review, review→approval, …)."
        ),
        unit="h",
        basis="business",
        sample="story_segment",
        sample_id=["ticket", "segment"],
        window_kinds=["created", "closed_in"],
        cohorts=["completed", "open"],
        censored_cohorts=["open"],
        default_cohort="completed",
        default_window_kind="created",
        min_n=5,
        dims=["person", "person_kind", "ticket", "segment", "state", "epic", "sprint",
              "has_pr", "has_target", "has_links", "merged_open",
              "boundary_missing", "unobserved", "abandoned"],
        aggs=["count", "count_distinct", "mean", "p50", "p75", "p85", "p90",
              "max", "share_over"],
        default_aggs=["count", "mean", "p50", "p85"],
        computes="jira.segment_hours / jira.segment_cohort",
    ),
    "throughput": _metric(
        "throughput",
        label="Throughput (delivered items)",
        description=(
            "One sample per merged PR and per done story completed inside the "
            "window; sum and count are deliveries."
        ),
        unit="items",
        basis="count",
        sample="pr/story",
        sample_id=["kind", "id"],
        window_kinds=["closed_in"],
        cohorts=["completed"],
        default_cohort="completed",
        min_n=0,
        dims=["person", "person_kind", "repo", "pr", "ticket", "state", "kind", "epic",
              "sprint", "has_pr", "has_target", "has_links", "merged_open"],
        aggs=["count", "count_distinct", "sum"],
        default_aggs=["count"],
        computes="aging.pr_cycle_cohort / aging.story_cycle_cohort",
    ),
    "first_review": _metric(
        "first_review",
        label="Time to first review",
        description=(
            "PR opened → the first human review remark (prd/81). The sample "
            "completes at that review, so an open PR already reviewed is in "
            "the completed cohort; open means no human review yet."
        ),
        unit="h",
        basis="business",
        sample="pr",
        sample_id=["pr"],
        window_kinds=["created", "closed_in"],
        cohorts=["completed", "open"],
        censored_cohorts=["open"],
        default_cohort="completed",
        default_window_kind="created",
        min_n=5,
        dims=["person", "person_kind", "repo", "pr", "ticket", "state",
              "epic", "never_reviewed", "merged_open"],
        aggs=["count", "count_distinct", "mean", "p50", "p75", "p85", "p90",
              "max", "share_over", "corr", "slope", "histogram"],
        default_aggs=["count", "mean", "p50", "p85"],
        computes="msp_insights.query_samples.emit_first_review",
        pairs=["size_wait"],
        histograms=["pr_size_lines", "pr_size_commits"],
    ),
    "rounds": _metric(
        "rounds",
        label="Review rounds",
        description=(
            "Review rounds per PR: pushes after the first review (excluding a "
            "pure rebase that lost no approval) plus manual unapprovals."
        ),
        unit="rounds",
        basis="count",
        sample="pr",
        sample_id=["pr"],
        window_kinds=["created", "closed_in"],
        cohorts=["completed"],
        default_cohort="completed",
        default_window_kind="created",
        min_n=5,
        dims=["person", "person_kind", "repo", "pr", "ticket", "state",
              "epic", "never_reviewed", "merged_open"],
        aggs=["count", "count_distinct", "mean", "sum", "p50", "p75", "p85",
              "p90", "max", "share_over", "corr", "slope"],
        default_aggs=["count", "mean", "p50", "p85"],
        computes="msp_insights.query_samples.emit_rounds",
        pairs=["rounds_cycle"],
    ),
    "story_count": _metric(
        "story_count",
        label="Story count",
        description=(
            "One sample per story created in the window; a current-state "
            "count gated by the window (cohort open means 'open stories "
            "created in the window')."
        ),
        unit="stories",
        basis="count",
        sample="story",
        sample_id=["ticket"],
        window_kinds=["created"],
        cohorts=["all", "completed", "open"],
        default_cohort="all",
        min_n=0,
        dims=["person", "person_kind", "ticket", "state", "epic", "sprint",
              "has_pr", "has_target", "has_links", "merged_open",
              "boundary_missing", "unobserved", "abandoned"],
        aggs=["count", "count_distinct"],
        default_aggs=["count"],
        computes="msp_insights.query_samples.emit_story_count",
    ),
}


# --------------------------------------------------------------------------- #
# validation and projections
# --------------------------------------------------------------------------- #
def validate_registry() -> None:
    """Fail loudly when a record breaks the registry's own invariants."""
    if set(METRICS) != {
        "review_wait", "author_wait", "wip", "in_flight_age", "cycle",
        "segment_hours", "throughput", "first_review", "rounds", "story_count",
    }:
        raise ValueError("the v1 registry must hold exactly the ten phase-0 metrics")
    for name, record in METRICS.items():
        if record["name"] != name:
            raise ValueError(f"{name}: record name mismatch")
        if record["sample"] not in SAMPLE_KINDS:
            raise ValueError(f"{name}: unknown sample {record['sample']!r}")
        if not set(record["window_kinds"]) <= set(WINDOW_KINDS):
            raise ValueError(f"{name}: unknown window kind")
        if record["default_window_kind"] not in record["window_kinds"]:
            raise ValueError(f"{name}: default window kind not declared")
        if not set(record["cohorts"]) <= set(COHORTS):
            raise ValueError(f"{name}: unknown cohort")
        if record["default_cohort"] not in record["cohorts"]:
            raise ValueError(f"{name}: default cohort not declared")
        if not set(record["censored_cohorts"]) <= set(record["cohorts"]):
            raise ValueError(f"{name}: censored cohort not declared")
        if not set(record["dims"]) <= set(DIMENSIONS):
            raise ValueError(f"{name}: unknown dimension")
        if not set(record["aggs"]) <= set(AGGREGATES):
            raise ValueError(f"{name}: unknown aggregate")
        if not set(record["default_aggs"]) <= set(record["aggs"]):
            raise ValueError(f"{name}: default aggregate not supported")
        if record["n_basis"] not in N_BASES:
            raise ValueError(f"{name}: unknown n_basis")
        if record["min_n"] < 0:
            raise ValueError(f"{name}: negative min_n")
        if not record["sample_id"]:
            raise ValueError(f"{name}: sample_id is required for count_distinct")
        # S9: a statistic aggregate is only declared beside the registry name
        # that defines it; a pair anchors exactly one metric record.
        for pair_id in record["pairs"]:
            if pair_id not in CORR_PAIRS:
                raise ValueError(f"{name}: unknown correlation pair {pair_id!r}")
            if CORR_PAIRS[pair_id]["metric"] != name:
                raise ValueError(
                    f"{name}: pair {pair_id!r} is anchored on "
                    f"{CORR_PAIRS[pair_id]['metric']!r}"
                )
        for bins in record["histograms"]:
            if bins not in HISTOGRAMS:
                raise ValueError(f"{name}: unknown histogram {bins!r}")
        special = set(record["aggs"]) & set(STAT_AGGREGATES)
        if ("corr" in special or "slope" in special) and not record["pairs"]:
            raise ValueError(f"{name}: corr/slope without a pinned pair")
        if "histogram" in special and not record["histograms"]:
            raise ValueError(f"{name}: histogram without a versioned bin set")
        if "share_over" in record["aggs"] and not (
            set(QUANTILES) & set(record["aggs"])
        ):
            raise ValueError(f"{name}: share_over without a declared percentile")
    for pair_id, definition in CORR_PAIRS.items():
        if definition["id"] != pair_id:
            raise ValueError(f"pair {pair_id}: id mismatch")
        if definition["metric"] not in METRICS:
            raise ValueError(f"pair {pair_id}: unknown anchor metric")
        if definition["metric"] not in METRICS or pair_id not in METRICS[
            definition["metric"]
        ]["pairs"]:
            raise ValueError(f"pair {pair_id}: anchor record does not declare it")
        if definition["slope_scale"] not in (1, 100):
            raise ValueError(f"pair {pair_id}: unsupported slope scale")
    for dim, meta in DIMENSIONS.items():
        for kind in meta["multiplicity"]:
            if kind not in SAMPLE_FAMILY:
                raise ValueError(f"{dim}: multiplicity names unknown sample {kind!r}")
    for entity, fields in ENTITY_FIELDS.items():
        names = [field for field, _type, _unit in fields]
        if len(names) != len(set(names)):
            raise ValueError(f"{entity}: duplicate field name")
        if entity not in ENTITY_META:
            raise ValueError(f"{entity}: entity fields without metadata")
        for field, type_, _unit in fields:
            if type_ not in {
                "string", "integer", "number", "boolean", "timestamp",
                "string[]", "integer[]", "string_map",
            }:
                raise ValueError(f"{entity}.{field}: unknown type {type_!r}")
        if ENTITY_META[entity]["key"] not in names:
            raise ValueError(f"{entity}: key field is not in the allowlist")
        for field in (ENTITY_META[entity].get("field_notes") or {}):
            if field not in names:
                raise ValueError(
                    f"{entity}: documented field {field!r} is not allowlisted"
                )
    for entity, meta in ENTITY_META.items():
        if entity not in ENTITY_FIELDS:
            raise ValueError(f"{entity}: entity metadata without fields")
        if meta["anchor"] is not None and meta["anchor"] not in entity_fields(entity):
            raise ValueError(f"{entity}: window anchor is not an allowlisted field")
        for field in meta["order"]:
            if field not in entity_fields(entity):
                raise ValueError(f"{entity}: default order field {field!r} is not listed")
    for entity, fields in POINT_FIELDS.items():
        if entity not in POINT_ENTITIES:
            raise ValueError(f"{entity}: point fields for an undeclared entity")
        names = [field for field, _type, _unit in fields]
        if len(names) != len(set(names)):
            raise ValueError(f"{entity}: duplicate point field name")
        for field, type_, _unit in fields:
            if type_ not in {
                "string", "integer", "number", "boolean", "timestamp",
                "string[]", "integer[]", "string_map",
            }:
                raise ValueError(f"{entity}.{field}: unknown point field type")
        for dim in POINT_FILTER_DIMS[entity]:
            if dim not in DIMENSIONS and dim not in POINT_ONLY_DIMS:
                raise ValueError(f"{entity}: point filter {dim!r} is not a dimension")


#: The page function a ``page_equal`` note names, for the metrics whose
#: ``computes`` now names the **engine** builder instead. The note explains
#: page equality ("<page function> renders count, p50, p85, p90 only"), so it
#: must keep the page's own name: a served body does not change because the
#: implementation behind it did.
PAGE_COMPUTES = {
    "first_review": "rules.time_to_first_review",
    "rounds": "rules.rework_loops",
    "story_count": "jira.cohort",
}

#: Metric name -> the function that emits it: the extension's
#: ``query_samples::emit_<name>`` builder for every metric. No shipped Python
#: emitter exists in ``analysis.query_facts``; the parity test's moved
#: reference (``tests/support/query_reference.py``) carries same-named
#: functions only for the tests. Tests assert every record has an emitter and
#: no emitter lacks a record.
EMITTERS = {name: f"emit_{name}" for name in METRICS}


def metric(name: str) -> dict | None:
    return METRICS.get(name)


def dimensions_for(name: str) -> list[str]:
    record = METRICS[name]
    return [d for d in record["dims"] if DIMENSIONS[d]["available"]]


def metric_projection(record: dict, *, full: bool = False) -> dict:
    """One metric as the catalog exposes it (``describe.metric`` is ``full``)."""
    out = {
        "name": record["name"],
        "label": record["label"],
        "unit": record["unit"],
        "basis": record["basis"],
        "sample": record["sample"],
        "sample_id": list(record["sample_id"]),
        "window_kinds": list(record["window_kinds"]),
        "default_window_kind": record["default_window_kind"],
        "cohorts": list(record["cohorts"]),
        "censored_cohorts": list(record["censored_cohorts"]),
        "default_cohort": record["default_cohort"],
        "min_n": record["min_n"],
        "aggs": list(record["aggs"]),
        "n_basis": record["n_basis"],
    }
    if record["pairs"]:
        out["pairs"] = [
            {
                "id": pair_id,
                "label": CORR_PAIRS[pair_id]["label"],
                "x": CORR_PAIRS[pair_id]["x"]["label"],
                "y": CORR_PAIRS[pair_id]["y"]["label"],
                "slope_key": CORR_PAIRS[pair_id]["slope_key"],
                "coverage": CORR_PAIRS[pair_id]["coverage"],
            }
            for pair_id in record["pairs"]
        ]
    if record["histograms"]:
        out["histograms"] = [
            {
                "id": bins,
                "label": HISTOGRAMS[bins]["label"],
                "unit": HISTOGRAMS[bins]["unit"],
            }
            for bins in record["histograms"]
        ]
    if full:
        dims = []
        for dim_name in record["dims"]:
            projection = dimension_projection(DIMENSIONS[dim_name])
            # ``describe.metric`` is bounded at 4 KB; the long note belongs to
            # ``describe.dimensions``, not to every metric that names the dim
            projection.pop("note", None)
            dims.append(projection)
        out.update({
            "description": record["description"],
            "default_filters": dict(record["default_filters"]),
            "default_aggs": list(record["default_aggs"]),
            "dims": dims,
            "computes": record["computes"],
            "examples": _examples(record["name"]),
        })
        if any(agg in QUANTILES for agg in record["aggs"]):
            # QA 2026-12-22: the estimator, stated where a caller reads an
            # aggregate. `p50` here is nearest-rank (the lower middle sample for
            # an even n) while the pages' and digests' "median" is the midpoint
            # of the two — 4.07 h against 4.09 h for the same 172 PRs on the live
            # store. A block already says `page_equal: false`; this says *how*.
            # Not in the index: that section has a pinned 4 KB budget.
            #
            # The names are the metric's own, never the whole vocabulary: this
            # block sits beside `aggs`, and a caller that read `p95` here used to
            # ask for one no metric declares (QA round 3: listed but unanswerable).
            out["quantiles"] = quantiles_projection(record["aggs"])
    else:
        out["dims"] = list(record["dims"])
        out["default_aggs"] = list(record["default_aggs"])
    return out


def metric_index_projection(record: dict) -> dict:
    """The compact index row: enough to choose a metric, not a full record.

    §6.1 bounds ``describe.index`` at 4 KB, so the index carries the family
    facts (unit, sample, floor, dimensions, window kinds, cohorts) and leaves
    the aggregate list to ``describe.metric``.
    """
    return {
        "name": record["name"],
        "label": record["label"],
        "unit": record["unit"],
        "sample": record["sample"],
        "min_n": record["min_n"],
        "dims": list(record["dims"]),
        "window_kinds": list(record["window_kinds"]),
        "cohorts": list(record["cohorts"]),
        "default_cohort": record["default_cohort"],
    }


def dimension_projection(dim: dict) -> dict:
    return {
        "name": dim["name"],
        "type": dim["type"],
        "cardinality": dim["cardinality"],
        "title_bearing": dim["title_bearing"],
        "multiplicity": dict(dim["multiplicity"]),
        "join": dict(dim["join"]) if dim["join"] else None,
        "field_pending": dim["field_pending"],
        "available": dim["available"],
        "phase": dim["phase"],
        **({"note": dim["note"]} if dim.get("note") else {}),
    }


def _examples(name: str) -> list[dict]:
    """Two mechanical examples: the percentile question and a grouped slice."""
    if name == "rounds":
        return [
            {"shape": "aggregate",
             "metrics": [{"name": "rounds", "aggs": ["corr"]}],
             "window": {"days": 90}},
            {"shape": "aggregate",
             "metrics": [{"name": "rounds", "aggs": ["count", "mean", "p85"]}],
             "window": {"days": 28}, "group_by": [{"dim": "repo"}]},
        ]
    if name == "first_review":
        return [
            {"shape": "aggregate",
             "metrics": [{"name": "first_review", "aggs": ["corr"]}],
             "window": {"days": 90}},
            {"shape": "aggregate",
             "metrics": [{"name": "first_review", "aggs": ["histogram"]}],
             "window": {"days": 90}},
        ]
    if name == "wip":
        return [
            {"shape": "aggregate",
             "metrics": [{"name": "wip", "aggs": ["count", "mean", "p50", "p85"]}],
             "window": {"days": 28},
             "filters": {"person": {"eq": "AbCd"}}},
            {"shape": "series",
             "metrics": [{"name": "wip", "aggs": ["mean"]}],
             "window": {"days": 28}, "bucket": "day"},
        ]
    if name in {"story_count", "segment_hours"}:
        return [
            {"shape": "aggregate",
             "metrics": [{"name": name, "aggs": ["count"]}],
             "window": {"days": 28}, "group_by": [{"dim": "state"}]},
            {"shape": "series",
             "metrics": [{"name": name, "aggs": ["count"]}],
             "window": {"days": 90}, "bucket": "week"},
        ]
    if name == "throughput":
        return [
            {"shape": "aggregate",
             "metrics": [{"name": "throughput", "aggs": ["sum"]}],
             "window": {"days": 28}, "group_by": [{"dim": "repo"}]},
            {"shape": "series",
             "metrics": [{"name": "throughput", "aggs": ["sum"]}],
             "window": {"days": 90}, "bucket": "week"},
        ]
    return [
        {"shape": "aggregate",
         "metrics": [{"name": name, "aggs": ["count", "mean", "p50", "p85"]}],
         "window": {"days": 28},
         "group_by": [{"dim": "repo"}]},
        {"shape": "series",
         "metrics": [{"name": name, "aggs": ["p50", "p85"]}],
         "window": {"days": 90}, "bucket": "week"},
    ]


def limits() -> dict:
    """The hard caps the server enforces (§9.7).

    ``limit`` is the page size ceiling for every shape and ``offset`` is the
    pager's default (rows/point page with ``limit`` + ``offset``, the same
    convention ``describe.values`` uses). ``wire_bytes`` is the answer cap.
    """
    return {
        "metrics": 3,
        "group_by": 2,
        "limit": 25,
        "offset": 0,
        "series_points": 60,
        "window_days": 3650,
        "wire_bytes": 3584,
        "budget_ms": 2000,
    }


def buckets_projection() -> list:
    """The bucket catalogue: contiguous names and folded positions.

    ``kind: folded`` (prd/103) names an axis that is **not** time: a point is a
    recurring position ("the 1st", "week 2"), its block carries
    ``bucket_axis``, and the sum of a folded series is still the window. The
    contiguous axes stay plain names so the 4 KB index has room for the two
    folded records and their bounds.
    """
    rows: list = ["day", "week", "sprint", "month"]
    for name, positions in FOLDED_BUCKETS.items():
        rows.append({"name": name, "kind": "folded", "positions": positions})
    return rows


def quantiles_projection(aggs) -> dict:
    """The quantile estimators this metric declares, named — and the two rules.

    ``names`` is intersected with the record's own ``aggs``: the full vocabulary
    is not a promise that every metric accepts every quantile (no metric
    declares ``p95`` today, so it must not appear beside ``aggs`` that refuse it).

    ``p50`` is nearest-rank: the sample at ``ceil(0.5·n) − 1``, which for an even
    ``n`` is the *lower* of the two middle samples. The pages and the digests
    call their number "median" and take the midpoint of the two middle samples
    (`analysis.rules._median`), so a query ``p50`` and a page median of the same
    population can differ by one sample — 4.07 h against 4.09 h for the same 172
    PRs on the live store. The estimator is stated here rather than changed
    because a ``v: 2`` document is promised to answer byte-identically to the
    build that answered it when it was written.

    Kept short: the index section has a 4 KB budget.
    """
    return {
        "names": [name for name in QUANTILES if name in aggs],
        "estimator": "nearest-rank: the sample at ceil(q*n)-1",
        "p50_note": (
            "nearest-rank, so for an even n it is the lower middle sample; a "
            "page's `median` is the midpoint of the two, so the two can differ "
            "by one sample"
        ),
    }


def shapes_projection() -> dict:
    """The five shapes and the four capabilities, with one example each."""
    return {
        "shapes": [
            {"name": "aggregate", "status": "available",
             "example": {"shape": "aggregate",
                         "metrics": [{"name": "review_wait",
                                      "aggs": ["count", "mean", "p50", "p85"]}],
                         "window": {"days": 28}}},
            {"name": "series", "status": "available",
             "example": {"shape": "series",
                         "metrics": [{"name": "review_wait", "aggs": ["p50", "p85"]}],
                         "window": {"days": 90}, "bucket": "week"},
             "note": ("folded buckets add block.bucket_axis; points carry the "
                      "position, days and months, no start/end")},
            {"name": "rows", "status": "available",
             "example": {"shape": "rows", "entity": "pr",
                         "where": {"waiting_hours": {"range": {"gte": 40}}},
                         "fields": ["pr", "tickets", "state", "waiting_hours",
                                    "holder_label"],
                         "order_by": ["waiting_hours"], "limit": 20}},
            {"name": "point", "status": "available",
             "example": {"shape": "point", "entity": "holder",
                         "at": "snapshot",
                         "filters": {"pr": {"in": ["DEMO/widget#123"]}},
                         "fields": ["pr", "tickets", "holders", "pending",
                                    "approved", "phase"]}},
            {"name": "compare", "status": "available",
             "example": {"shape": "compare",
                         "metrics": [{"name": "review_wait",
                                      "aggs": ["p50", "p85"]}],
                         "window": {"days": 28},
                         "compare": {"mode": "previous"}}},
        ],
        "capabilities": [
            {"name": "joins", "status": "available",
             "example": {"group_by": [{"dim": "epic", "fanout": "primary"}]},
             "note": "epic/sprint; explode needs count_distinct"},
            {"name": "absence", "status": "available",
             "example": {"filters": {"has_pr": {"eq": False}}}},
            {"name": "cohorts", "status": "available",
             "example": {"metrics": [{"name": "cycle", "cohort": "open"}]}},
            {"name": "S9", "status": "available",
             "pairs": [
                 {
                     "id": definition["id"],
                     "metric": definition["metric"],
                     "x": definition["x"],
                     "y": definition["y"],
                     "slope_key": definition["slope_key"],
                     "coverage": definition["coverage"],
                     "definition": definition["definition"],
                     "exclusions": definition["exclusions"],
                 }
                 for definition in CORR_PAIRS.values()
             ],
             "histogram_bins": [
                 {
                     "id": bins["id"],
                     "label": bins["label"],
                     "unit": bins["unit"],
                     "value": bins["value"],
                     "population": bins["population"],
                 }
                 for bins in HISTOGRAMS.values()
             ],
             "reference_populations": list(REFERENCE_POPULATIONS),
             "note": (
                 "corr/slope run only on a metric that declares the pair; "
                 "histogram only on the page's PR-size bins (first_review "
                 "anchors them); share_over needs a top-level reference. "
                 "Series comparison stays out of scope."
             )},
        ],
        "aggregates": [name for name in AGGREGATES],
        "buckets": buckets_projection(),
    }


def catalog(section: str = "index", name: str | None = None) -> dict:
    """The registry projection for ``GET /api/query/catalog``.

    ``entity`` returns the typed field allowlist of one row entity.
    ``values`` and ``annotations`` need the tenant store and are projected by
    :func:`analysis.query_facts.describe_values` /
    :func:`analysis.query_facts.describe_annotations` (the store has no
    annotations to fake here).
    """
    if section not in {"index", "metric", "dimensions", "shapes", "entity",
                       "values", "annotations"}:
        raise KeyError(section)
    if section in {"values", "annotations"}:
        raise ValueError(f"{section} requires the tenant store")
    if section == "entity":
        if not name:
            raise ValueError("entity requires name")
        if name in POINT_FIELDS:
            return {
                "section": "entity",
                "entity": name,
                "key": "pr" if name == "holder" else "person",
                "window_anchor": None,
                "timeline": False,
                "point": True,
                "default_order": (["pr"] if name == "holder"
                                  else ["wip", "person"]),
                "fields": [
                    {"name": field, **spec}
                    for field, spec in point_fields(name).items()
                ],
                "field_count": len(POINT_FIELDS[name]),
                # prd/102 §1: the filter dimensions a point accepts, so a model
                # learns `direction` from the catalogue and not from a 400.
                "filter_dims": list(POINT_FILTER_DIMS[name]),
            }
        if name not in ENTITY_FIELDS:
            raise KeyError(name)
        return entity_projection(name)
    if section == "metric":
        if not name:
            raise ValueError("metric requires name")
        if name not in METRICS:
            raise KeyError(name)
        return {"section": "metric", "metric": metric_projection(METRICS[name], full=True)}
    if section == "dimensions":
        rows = []
        for dim in (DIMENSIONS[d] for d in sorted(DIMENSIONS)):
            projection = dimension_projection(dim)
            projection.pop("note", None)
            rows.append(projection)
        return {"section": "dimensions", "dimensions": rows}
    if section == "shapes":
        return {"section": "shapes", **shapes_projection()}
    return {
        "section": "index",
        "metrics": [metric_index_projection(r) for r in METRICS.values()],
        "dimensions": sorted(DIMENSIONS),
        # prd/98 A6: the point entities and ``ticket`` are entities too, so the
        # index names every one a query may ask for (names only, ≤ 4 KB).
        "entities": list(ENTITY_FIELDS) + [
            point for point in POINT_ENTITIES if point not in ENTITY_FIELDS
        ],
        "values": list(VALUE_SETS),
        "shapes": list(SHAPES),
        "buckets": buckets_projection(),
        "limits": limits(),
        "window_kinds": list(WINDOW_KINDS),
        "document_version": DOCUMENT_VERSION,
        "catalog_version": CATALOG_VERSION,
    }


validate_registry()
