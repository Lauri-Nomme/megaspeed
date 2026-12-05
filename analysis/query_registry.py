"""The unified metric registry (prd/96 §5) — contract and safety boundary.

This module is the *one* place a metric's semantics live: its unit, basis,
sample kind, stable sample id fields, window kinds, cohorts, defaults, minimum
sample size, dimensions, aggregates and the page function it must agree with.
The emitters in :mod:`analysis.query_facts` read these records; the query
server validates documents against them; the catalog endpoint projects them.

Three source catalogues seeded this registry but none is identical to it:

* ``analysis.trend`` has series ids with the quantile baked in and no samples;
* ``rules.metrics()`` and ``jira.metrics()`` are hand-written blocks with their
  cohorts inside each function and no samples either;
* the interval timeline has the facts but no metric vocabulary.

The registry therefore declares **samples**, and every metric has an emitter
proved against the page function named in ``computes``.

Only phase-0/1 surfaces are executable: S1 aggregate, S2 quantiles and S3
series. Rows/point/compare, joined dimensions and absence predicates are
declared in the dimension catalogue but their ``available`` flag is false and
the server refuses them with ``not_implemented`` rather than inventing a
number.
"""

from __future__ import annotations

#: A grammar/definition change bumps this. The result cache keys on it, so a
#: stale answer can never be served across a definition change (§9.6).
CATALOG_VERSION = "2026-12-05.1"

#: The wire/document grammar version the server accepts. It is sent as ``v``
#: in a query body and echoed as ``document_version`` in every response.
DOCUMENT_VERSION = 1

#: The aggregates the executor understands (phase 0/1). Phase-4 additions
#: (``corr``/``slope``/``histogram``/``share_over``) are deliberately absent.
AGGREGATES = (
    "count", "count_distinct", "mean", "sum", "min", "max", "last",
    "p50", "p75", "p85", "p90", "p95",
)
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
BUCKETS = ("day", "week", "sprint", "month")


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
        multiplicity={"pr": "many", "story": "one"},
        join={
            "from": "pr",
            "via": "ticket_keys",
            "to": "story.epic_key",
            "to_objects": "epic_objects",
            "fanout": "primary",
        },
        available=False, phase=3,
        note=(
            "direct on story samples (story.epic_key); a PR-sample join via "
            "tickets is phase 3"
        ),
    ),
    "sprint": _dim(
        "sprint", "string", "high",
        multiplicity={"story": "many", "pr": "one"},
        join={
            "from": "pr",
            "via": "ticket_keys",
            "to": "story.sprint_keys",
            "to_objects": "sprint",
            "fanout": "primary",
        },
        available=False, phase=3,
        note="multi-valued for stories across carries; not executable in v1",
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
    "has_pr": _dim("has_pr", "boolean", "low", available=False, phase=2),
    "has_target": _dim(
        "has_target", "boolean", "low", field_pending=True, available=False,
        phase=2,
    ),
    "has_links": _dim(
        "has_links", "boolean", "low", field_pending=True, available=False,
        phase=2,
    ),
    "merged_open": _dim("merged_open", "boolean", "low", available=False, phase=2),
    "boundary_missing": _dim(
        "boundary_missing", "boolean", "low", available=False, phase=2,
    ),
    "unobserved": _dim("unobserved", "boolean", "low", available=False, phase=2),
    "abandoned": _dim("abandoned", "boolean", "low", available=False, phase=2),
    "never_reviewed": _dim(
        "never_reviewed", "boolean", "low", available=False, phase=2,
    ),
}

#: Boolean absence dimensions. A query using one is phase 2, not a silently
#: empty group (§5.5).
ABSENCE_DIMENSIONS = frozenset({
    "has_pr", "has_target", "has_links", "merged_open", "boundary_missing",
    "unobserved", "abandoned", "never_reviewed",
})


# --------------------------------------------------------------------------- #
# metric records (§5.1, §5.2)
# --------------------------------------------------------------------------- #
def _metric(name, *, label, description, unit, basis, sample, sample_id,
            window_kinds, cohorts, censored_cohorts=(), default_cohort,
            default_window_kind=None, default_filters=None, min_n, dims, aggs,
            default_aggs, computes, n_basis="samples"):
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
    }


_REVIEW_AGGS = ["count", "count_distinct", "mean", "p50", "p75", "p85", "p90", "max"]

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
        dims=["person", "person_kind", "role", "repo", "pr", "ticket", "required", "state"],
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
        dims=["person", "person_kind", "repo", "pr", "ticket", "state"],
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
        aggs=["count", "count_distinct", "mean", "p50", "p75", "p85", "last"],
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
        dims=["person", "person_kind", "role", "repo", "pr", "ticket"],
        aggs=["count", "count_distinct", "mean", "p50", "p75", "p85", "p90", "max", "last"],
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
        dims=["person", "person_kind", "repo", "pr", "ticket", "state"],
        aggs=["count", "count_distinct", "mean", "p50", "p75", "p85", "p90", "max"],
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
        dims=["person", "person_kind", "ticket", "segment", "state", "epic"],
        aggs=["count", "count_distinct", "mean", "p50", "p75", "p85", "p90", "max"],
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
        dims=["person", "person_kind", "repo", "pr", "ticket", "state", "kind", "epic"],
        aggs=["count", "count_distinct", "sum"],
        default_aggs=["count"],
        computes="aging.pr_cycle_cohort / aging.story_cycle_cohort",
    ),
    "first_review": _metric(
        "first_review",
        label="Time to first review",
        description="PR opened → the first human review remark (prd/81).",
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
        dims=["person", "person_kind", "repo", "pr", "ticket", "state"],
        aggs=["count", "count_distinct", "mean", "p50", "p75", "p85", "p90", "max"],
        default_aggs=["count", "mean", "p50", "p85"],
        computes="rules.time_to_first_review",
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
        dims=["person", "person_kind", "repo", "pr", "ticket", "state"],
        aggs=["count", "count_distinct", "mean", "sum", "p50", "p75", "p85", "p90", "max"],
        default_aggs=["count", "mean", "p50", "p85"],
        computes="rules.rework_loops",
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
        dims=["person", "person_kind", "ticket", "state", "epic"],
        aggs=["count", "count_distinct"],
        default_aggs=["count"],
        computes="jira.cohort",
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


#: Metric name -> the emitter attribute in ``analysis.query_facts``. Tests
#: assert there is no metric without an emitter, and no emitter without a
#: record.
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
    if full:
        out.update({
            "description": record["description"],
            "default_filters": dict(record["default_filters"]),
            "default_aggs": list(record["default_aggs"]),
            "dims": [
                dimension_projection(DIMENSIONS[d]) for d in record["dims"]
            ],
            "computes": record["computes"],
            "examples": _examples(record["name"]),
        })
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
    """The hard caps the server enforces (§9.7)."""
    return {
        "metrics": 3,
        "group_by": 2,
        "limit": 25,
        "series_points": 60,
        "window_days": 3650,
        "wire_bytes": 3584,
        "budget_ms": 2000,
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
                         "window": {"days": 90}, "bucket": "week"}},
            {"name": "rows", "status": "not_implemented", "phase": 2},
            {"name": "point", "status": "not_implemented", "phase": 3},
            {"name": "compare", "status": "not_implemented", "phase": 4},
        ],
        "capabilities": [
            {"name": "joins", "status": "not_implemented", "phase": 3,
             "example": {"group_by": [{"dim": "epic", "fanout": "primary"}]}},
            {"name": "absence", "status": "not_implemented", "phase": 2,
             "example": {"filters": {"has_pr": {"eq": False}}}},
            {"name": "cohorts", "status": "available",
             "example": {"metrics": [{"name": "cycle", "cohort": "open"}]}},
            {"name": "S9", "status": "not_implemented", "phase": 6,
             "example": {"reference": {"metric": "review_wait", "quantile": 0.85}}},
        ],
    }


def catalog(section: str = "index", name: str | None = None) -> dict:
    """The registry projection for ``GET /api/query/catalog``.

    ``entity``, ``values`` and ``annotations`` are deliberately not guessed:
    the row-entity allowlists arrive with phase 2, so their projection says so
    instead of returning an empty surface a model would misread.
    """
    if section not in {"index", "metric", "dimensions", "shapes", "entity",
                       "values", "annotations"}:
        raise KeyError(section)
    if section in {"entity", "values", "annotations"}:
        return {
            "section": section,
            "implemented": False,
            "code": "not_implemented",
            "phase": 2 if section == "entity" else (3 if section == "values" else 4),
            "reason": (
                "row-entity allowlists and value lists are not implemented "
                "in phase 0/1; they arrive with the rows/point units"
            ),
        }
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
        "metric_names": list(METRICS),
        "dimensions": sorted(DIMENSIONS),
        "shapes": list(SHAPES),
        "limits": limits(),
        "aggregates": list(AGGREGATES),
        "buckets": list(BUCKETS),
        "cohorts": list(COHORTS),
        "window_kinds": list(WINDOW_KINDS),
        "document_version": DOCUMENT_VERSION,
        "catalog_version": CATALOG_VERSION,
    }


validate_registry()
