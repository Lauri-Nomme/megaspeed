"""The flexible query layer (prd/96): validation, execution, budgets.

Protocol 2's server half. It takes a closed JSON document, validates it against
the registry, resolves the window at the snapshot, emits samples through
``analysis.query_facts``, filters before aggregation, groups, aggregates and
builds the response blocks.

Phase 2/3 executes **S1 aggregate**, **S2 quantiles**, **S3 series**, **S5
rows**, **S8 absence predicates**, **S7 joined dimensions** (``epic`` /
``sprint`` with an explicit ``primary``/``explode`` fan-out) and **S4 point**
(``holder``/``wip`` at an instant, defaulting to the snapshot), plus
``clip: true`` for overlapped metrics. Phase 4 adds **S6 compare**
(``previous``/``window``/``annotation`` over aggregate metrics, older side on
the left). Phase 6 adds **S9**: ``corr``/``slope`` only for the registry's
pinned pairs, ``histogram`` only for the page's versioned PR-size bins, and
``share_over`` with a top-level ``reference`` drawn from a named population.
Series comparison stays out of scope.

prd/100 adds the **cohort-qualified** dimension names (``sprint_member`` /
``sprint_primary`` / ``sprint_current``, ``epic_member`` / ``epic_primary``,
``state_now`` / ``state_at_close``): a value that describes a population names
it, the bare names stay as deprecated aliases of the primary cohort, and every
response that used one echoes the resolution in ``dimension_cohorts``.

The module is pure with respect to transport: :mod:`server.app` owns the store,
the cached bundle, the semaphore, the deadline and the log line.
"""

from __future__ import annotations

import copy
import json
import math
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta

from ingest.timeutil import iso, to_naive_utc
from analysis import jira as jira_analysis
from analysis import query_facts
from analysis import query_registry as registry
from analysis import trend as trend_view

MAX_METRICS = 3
MAX_GROUPS = 2
MAX_LIMIT = 25
ROW_DEFAULT_LIMIT = 20
#: prd/98 A4: rows and point page with ``limit`` + ``offset`` (the
#: ``describe.values`` convention). ``limit`` stays the page-size cap; the
#: offset has a large ceiling so a nonsense value is refused, not wrapped.
MAX_OFFSET = 1_000_000_000
MAX_POINTS = 60
MAX_WINDOW_DAYS = 3650
WIRE_BYTES = 3584
#: bytes reserved for the envelope fields the app adds after execution
#: (tenant, query_id, server_ms, bytes), so a series never crosses the cap.
ENVELOPE_RESERVE = 320

# --------------------------------------------------------------------------- #
# prd/100 — cohort-qualified dimensions and the alias path
# --------------------------------------------------------------------------- #
#: A value that describes a **population** must name it. Three dimensions
#: depend on *when* you ask, so each gains an explicit cohort name; the bare
#: name keeps working as a deprecated alias of the primary cohort for one
#: catalog version (prd/96 §9.1), and every response that used one echoes the
#: resolved cohort in ``dimension_cohorts``.
#:
#: ``base`` is the registry dimension a name refines, ``values`` the sample
#: field that carries its values, and ``cohort`` the population:
#:
#: * ``member`` — every value the sample was attached to during the window
#:   (many-valued; grouped with ``fanout: explode`` and ``count_distinct``);
#: * ``primary`` — the one value the store keeps for the sample (the story's
#:   sprint field / the canonical ticket's epic);
#: * ``current`` — the attachment that holds today (the last add not removed);
#: * ``now`` — the state at the snapshot.
COHORT_DIMENSIONS: dict[str, dict] = {
    "sprint_member": {
        "base": "sprint", "cohort": "member", "values": "sprints",
        "label": (
            "any sprint the story was attached to during its window; "
            "many-valued, so a group needs count_distinct"
        ),
    },
    "sprint_primary": {
        "base": "sprint", "cohort": "primary", "values": "sprint",
        "label": (
            "the story's sprint field as the store keeps it (its primary, "
            "committed sprint); one value per sample"
        ),
    },
    "sprint_current": {
        "base": "sprint", "cohort": "current", "values": "sprint_current",
        "many": False, "membership_key": "current_sprint",
        "label": (
            "the sprint the story is attached to today (the last add not "
            "removed afterwards); null once it is back in the backlog"
        ),
    },
    "epic_member": {
        "base": "epic", "cohort": "member", "values": "epics",
        "label": (
            "every epic the sample reaches through its tickets; many-valued, "
            "so a group needs count_distinct"
        ),
    },
    "epic_primary": {
        "base": "epic", "cohort": "primary", "values": "epic",
        "label": "the epic field today (the canonical ticket's epic)",
    },
    "state_now": {
        "base": "state", "cohort": "now", "values": "state",
        "label": "the ticket's state at the snapshot",
    },
    "state_at_close": {
        "base": "state", "cohort": "at_close", "values": None,
        "label": "the state when it was closed / when the sprint closed",
        "available": False,
        "why": (
            "the store keeps each ticket's current state, not a per-ticket "
            "state-at-close history; sprint outcome aggregates carry "
            "'as of close' in the sprint digest (prd/100), and the per-ticket "
            "timeline is prd/93"
        ),
    },
}

#: prd/100 §1: the bare names are aliases of the **primary** cohort for one
#: catalog version, marked deprecated and echoed in every response that used
#: one. A rename is a versioned move with an alias, never a silent
#: redefinition (prd/96 P4).
DIMENSION_ALIASES: dict[str, str] = {
    "sprint": "sprint_primary",
    "epic": "epic_primary",
    "state": "state_now",
}

#: The cohort layer's own version: bumped whenever a cohort name, its base or
#: its population changes. It travels in the catalog projection
#: (:func:`catalog_cohort_dimensions`) so an old document can be told apart
#: from one written against the renamed vocabulary.
COHORT_VERSION = 1


def resolve_dimension(name: str) -> tuple[str, dict | None]:
    """The resolved cohort name and its record (``None`` = a plain dimension).

    Never substitutes silently: the caller echoes the pair in the response, and
    a bare name resolves to its deprecated alias.
    """
    meta = COHORT_DIMENSIONS.get(name)
    if meta is not None:
        return name, meta
    alias = DIMENSION_ALIASES.get(name)
    if alias is not None:
        return alias, COHORT_DIMENSIONS[alias]
    return name, None


def dimension_valid() -> list[str]:
    """Every dimension name a document may name, aliases included."""
    return sorted(set(registry.DIMENSIONS) | set(COHORT_DIMENSIONS))


def catalog_cohort_dimensions() -> dict:
    """The catalog projection of the cohort dims and the alias table (prd/100).

    ``analysis.query_registry`` publishes the catalog; this is the block it
    needs to add: the new names with their cohort and base, the deprecated
    aliases and the cohort-layer version. Exposed here so the registry change
    is a copy, not a second definition.
    """
    return {
        "cohort_version": COHORT_VERSION,
        "dimensions": {
            name: {
                "base": meta["base"],
                "cohort": meta["cohort"],
                "deprecated": False,
                "label": meta["label"],
                "available": meta.get("available", True),
                **({"reason": meta["why"]} if meta.get("why") else {}),
            }
            for name, meta in COHORT_DIMENSIONS.items()
        },
        "aliases": {
            alias: {"resolves_to": target, "deprecated": True}
            for alias, target in DIMENSION_ALIASES.items()
        },
    }

TOP_LEVEL = {
    "shape", "metrics", "entity", "window", "at", "bucket", "group_by",
    "clip", "filters", "where", "compare", "reference", "order_by", "limit",
    "fields", "min_n", "v", "gap", "offset",
}
METRIC_KEYS = {"name", "aggs", "cohort", "window_kind"}
WINDOW_KEYS = {"days", "start", "end"}
GROUP_KEYS = {"dim", "fanout"}
FILTER_KEYS = ("eq", "in", "range", "exists")
RANGE_KEYS = {"gte", "gt", "lte", "lt"}
#: Under ``explode`` only a distinct count survives: every other aggregate
#: would count the repeated sample more than once (§5.6, §11.1).
EXPLODE_AGGREGATES = {"count_distinct"}
NUMERIC_AGGREGATES = {
    "n", "count_distinct", "mean", "sum", "min", "max", "last",
    "p50", "p75", "p85", "p90", "p95", "over", "share", "r",
    "slope_h_per_round", "slope_h_per_100_lines", "coverage",
}
EXACT_AGGREGATES = {"n", "count_distinct", "last"}
#: Aggregates that are a **page number** for one metric. ``records.aggs`` is
#: the query vocabulary; this is the smaller set the page actually renders, so
#: a block is page-equal only when **every** aggregate it asks for is here.
#: Derived from the equality source named in the registry (``computes``):
#:
#: * ``review_wait`` — ``rules.reviewer_responsiveness`` renders ``review_n``
#:   and ``review_median_hours``; the queue page's response table adds the p90.
#:   There is no p85.
#: * ``author_wait`` — the author side of the same function (``author_n`` /
#:   ``author_median_hours``).
#: * ``wip`` — the gauge has only the per-person mean (``mean_wip``); every
#:   quantile and the sample count are a slice the page never renders.
#: * ``in_flight_age`` — ``aging.in_flight``'s chips are n / p50 / p85 / p95.
#: * ``cycle`` — ``rules.cycle_time`` renders n, the median, p85 and p90 (the
#:   p85 also drives the cycle_p85 trend), but never the mean.
#: * ``segment_hours`` — the ticket/segment benchmark carries n and the median.
#: * ``throughput`` — the page's delivery count (``sum`` is the same one-per-item
#:   count).
#: * ``first_review`` — ``rules.time_to_first_review`` renders n, median, p85,
#:   p90.
#: * ``rounds`` — ``rules.rework_loops`` renders n, mean, total, median and p90.
#: * ``story_count`` — ``jira.cohort`` renders a count.
PAGE_EQUAL_AGGS = {
    "review_wait": frozenset({"count", "p50", "p90"}),
    "author_wait": frozenset({"count", "p50"}),
    "wip": frozenset({"mean"}),
    "in_flight_age": frozenset({"count", "p50", "p85", "p95"}),
    "cycle": frozenset({"count", "p50", "p85", "p90"}),
    "segment_hours": frozenset({"count", "p50"}),
    "throughput": frozenset({"count", "sum"}),
    "first_review": frozenset({"count", "p50", "p85", "p90"}),
    "rounds": frozenset({"count", "mean", "sum", "p50", "p90"}),
    "story_count": frozenset({"count"}),
}
#: Aggregates that are an **estimate from the sample**; only these are hidden
#: by ``min_n``. ``n``/``count``, ``count_distinct``, ``last`` and
#: ``share_over``'s exact counters are always returned (a zero included).
SUPPRESSIBLE_AGGS = frozenset({"mean", "sum", "min", "max"}) | frozenset(
    registry.QUANTILES
)


class QueryError(Exception):
    """A document error with the wire body the plugin passes through."""

    def __init__(self, code: str, error: str, *, path: str | None = None,
                 status: int = 400, hint: str | None = None,
                 valid: list | None = None, **extra):
        super().__init__(error)
        self.code = code
        self.error = error
        self.path = path
        self.status = status
        self.hint = hint
        self.valid = list(valid or ())[:20]
        self.extra = extra

    def body(self) -> dict:
        out = {"ok": False, "code": self.code, "error": self.error}
        if self.path is not None:
            out["path"] = self.path
        if self.valid:
            out["valid"] = self.valid
        if self.hint:
            out["hint"] = self.hint
        out.update(self.extra)
        return out


def _not_implemented(what: str, phase: int, *, path: str, hint: str | None = None):
    raise QueryError(
        "not_implemented",
        f"{what} is not implemented in this unit",
        path=path,
        hint=hint or f"this unit arrives in phase {phase}",
        phase=phase,
    )


# --------------------------------------------------------------------------- #
# validation
# --------------------------------------------------------------------------- #
@dataclass(slots=True)
class Window:
    start: datetime
    end: datetime
    days: int | None
    label: str
    #: rows only: the document sent no window, so the entity is not time-scoped
    omitted: bool = False

    def as_dict(self) -> dict:
        out = {"start": iso(self.start), "end": iso(self.end), "label": self.label}
        if self.days is not None:
            out["days"] = self.days
        return out


@dataclass(slots=True)
class MetricRequest:
    name: str
    aggs: list[str]
    cohort: str
    window_kind: str
    censored: bool
    filters: dict = field(default_factory=dict)
    #: True when the document named ``window_kind``. Compare defaults to
    #: ``closed_in`` when the metric declares it; an explicit choice (notably
    #: ``created`` with a completed cohort) is what ``immature_compare`` checks.
    window_kind_explicit: bool = False


@dataclass(slots=True)
class Document:
    shape: str
    metrics: list[MetricRequest]
    window: Window
    group_by: list[str]
    fanout: list[dict]
    bucket: str | None
    gap: str
    filters: dict
    order_by: list[str]
    limit: int
    min_n: int | None
    raw: dict
    version: int
    clip: bool = False
    entity: str | None = None
    fields: list[str] = field(default_factory=list)
    where: dict = field(default_factory=dict)
    timeline: bool = False
    #: rows/point: how many filtered, ordered rows to skip (default 0)
    offset: int = 0
    #: point only: the resolved instant, the literal the request sent, and
    #: whether the document omitted ``at`` (``at: "snapshot"`` is the default)
    at: datetime | None = None
    requested_at: str | None = None
    #: compare only: ``{"mode", "left", "right", "id"}`` after resolution
    compare: dict | None = None
    #: S9: ``{metric, quantile, quantile_name, population}`` after validation
    reference: dict | None = None
    #: prd/100: requested dimension name -> ``{resolved, cohort, deprecated}``
    cohorts: dict = field(default_factory=dict)

    @property
    def exploded(self) -> list[str]:
        return [item["dim"] for item in self.fanout if item["policy"] == "explode"]

    @property
    def cohort_names(self) -> list[str]:
        """The requested names that carry a cohort (group_by + filters)."""
        return [
            name for name in dict.fromkeys(
                list(self.group_by) + list(self.filters)
            ) if name in COHORT_DIMENSIONS
        ]


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _validate_offset(raw) -> int:
    """prd/98 A4: the pager offset — an integer in 0..MAX_OFFSET, default 0."""
    if raw is None:
        return 0
    if not _is_int(raw) or not 0 <= raw <= MAX_OFFSET:
        raise QueryError(
            "invalid_document",
            f"offset must be an integer in 0..{MAX_OFFSET}",
            path="offset", valid=["0"],
            hint="page with limit + offset; the block echoes next_offset when "
                 "more rows remain",
        )
    return raw


def _reject_unknown(obj: dict, allowed: set[str], path: str) -> None:
    unknown = sorted(set(obj) - allowed)
    if unknown:
        raise QueryError(
            "invalid_document",
            f"unknown field(s): {', '.join(unknown)}",
            path=path,
            valid=sorted(allowed),
        )


def validate_document(document: dict, *, snapshot: datetime) -> Document:
    """Validate a query document and apply the server defaults (§6.2, §7.1)."""
    if not isinstance(document, dict):
        raise QueryError("invalid_document", "the query document must be an object")
    _reject_unknown(document, TOP_LEVEL, "document")

    version = document.get("v", registry.DOCUMENT_VERSION)
    if not _is_int(version):
        raise QueryError("invalid_document", "v must be an integer", path="v")
    # prd/102 P3: the move to 2 was **additive** — `direction` defaults to
    # `owes` and the point's new fields are extra — so a saved v1 document is
    # still valid and is answered under the current grammar (echoed as 2).
    if version not in registry.ACCEPTED_DOCUMENT_VERSIONS:
        raise QueryError(
            "unknown_version",
            f"unsupported document version {version}",
            path="v",
            valid=list(registry.ACCEPTED_DOCUMENT_VERSIONS),
            hint="the plugin sends the current document_version; v1 stays valid",
        )

    shape = document.get("shape")
    if shape not in registry.SHAPES:
        raise QueryError(
            "invalid_document", "shape is required and must be a known shape",
            path="shape", valid=list(registry.SHAPES),
        )
    if "reference" in document and shape != "aggregate":
        raise QueryError(
            "invalid_document",
            "reference is only valid for shape aggregate",
            path="reference", valid=["aggregate"],
        )
    if shape == "point":
        return _validate_point_document(document, snapshot)
    if shape == "compare":
        return _validate_compare_document(document, snapshot)
    if "compare" in document:
        raise QueryError(
            "invalid_document", "compare is only valid for shape compare",
            path="compare", valid=list(registry.SHAPES),
        )
    if "offset" in document and shape != "rows":
        raise QueryError(
            "invalid_document",
            f"offset is not valid for shape {shape}",
            path="offset", valid=["rows", "point"],
            hint="only rows and point page; an aggregate is one block",
        )

    clip = document.get("clip", False)
    if not isinstance(clip, bool):
        raise QueryError("invalid_document", "clip must be a boolean", path="clip")

    if shape == "rows":
        return _validate_rows_document(document, snapshot, clip=clip)

    for forbidden in ("at", "entity", "where", "fields"):
        if forbidden in document:
            raise QueryError(
                "invalid_document",
                f"{forbidden} is not valid for shape {shape}",
                path=forbidden,
            )

    bucket = document.get("bucket")
    if shape == "series":
        if bucket is None:
            raise QueryError("invalid_document", "bucket is required for series",
                             path="bucket", valid=list(registry.BUCKETS))
        if bucket not in registry.BUCKETS:
            raise QueryError("invalid_document", "unknown bucket", path="bucket",
                             valid=list(registry.BUCKETS))
        gap = document.get("gap", "null")
        if gap not in {"null", "zero", "drop"}:
            raise QueryError("invalid_document", "unknown gap policy", path="gap",
                             valid=["null", "zero", "drop"])
    else:
        if bucket is not None:
            raise QueryError("invalid_document",
                             "bucket is only valid for shape series", path="bucket")
        if "gap" in document:
            raise QueryError("invalid_document",
                             "gap is only valid for shape series", path="gap")
        gap = "null"

    window = _validate_window(document.get("window"), snapshot)
    metrics = _validate_metrics(document.get("metrics"))
    _validate_clip(clip, shape, metrics)
    if shape != "aggregate" and any(_stat_name(metric) for metric in metrics):
        raise QueryError(
            "invalid_document",
            "corr/slope/histogram are whole-block statistics of shape aggregate",
            path="metrics", valid=["aggregate"],
        )
    if shape != "aggregate" and any(
        "share_over" in metric.aggs for metric in metrics
    ):
        raise QueryError(
            "invalid_document",
            "share_over counts one filtered aggregate block; use shape aggregate",
            path="metrics", valid=["aggregate"],
        )
    if clip and any(_stat_name(metric) for metric in metrics):
        raise QueryError(
            "invalid_document", "clip is not valid for a statistic block",
            path="clip",
        )

    reference = None
    if document.get("reference") is not None:
        reference = _validate_reference(
            document["reference"], metrics, window,
        )
    if any("share_over" in metric.aggs for metric in metrics) and reference is None:
        raise QueryError(
            "invalid_document",
            "share_over needs a top-level reference to count at or above",
            path="reference", valid=["reference"],
        )

    group_by, fanout, cohorts = _validate_group_by(document.get("group_by"), metrics)
    filters, filter_cohorts = _validate_filters(document.get("filters"), metrics)
    cohorts.update(filter_cohorts)
    histograms = [metric for metric in metrics if _stat_name(metric) == "histogram"]
    if histograms:
        # The page draws one whole-window distribution; extra selections are
        # refused rather than quietly ignored (§7.9).
        if group_by or filters:
            raise QueryError(
                "invalid_document",
                "histogram is the page's whole-window PR-size distribution; "
                "it takes no group_by or filters",
                path="group_by" if group_by else "filters",
            )
        if document.get("order_by"):
            raise QueryError(
                "invalid_document", "histogram has no rows to order",
                path="order_by",
            )
    order_by = document.get("order_by", [])
    if not isinstance(order_by, list) or any(not isinstance(v, str) for v in order_by):
        raise QueryError("invalid_document", "order_by must be a list of names",
                         path="order_by")

    limit = document.get("limit", MAX_LIMIT)
    if not _is_int(limit) or not 1 <= limit <= MAX_LIMIT:
        raise QueryError("invalid_document", f"limit must be an integer in 1..{MAX_LIMIT}",
                         path="limit", valid=[str(MAX_LIMIT)])
    min_n = document.get("min_n")
    if min_n is not None and (not _is_int(min_n) or min_n < 1):
        raise QueryError("invalid_document", "min_n must be an integer >= 1",
                         path="min_n")

    for metric in metrics:
        metric.filters = {
            dim: (dict(spec) if isinstance(spec, dict) else {"eq": spec})
            for dim, spec in registry.METRICS[metric.name]["default_filters"].items()
        }
        for dim, spec in filters.items():
            metric.filters[dim] = spec

    return Document(
        shape=shape,
        metrics=metrics,
        window=window,
        group_by=group_by,
        fanout=fanout,
        bucket=bucket,
        gap=gap,
        filters=filters,
        order_by=order_by,
        limit=limit,
        min_n=min_n,
        raw=document,
        version=version,
        clip=clip,
        reference=reference,
        cohorts=cohorts,
    )


def _validate_clip(clip: bool, shape: str, metrics: list[MetricRequest]) -> None:
    if not clip:
        return
    if shape not in {"aggregate", "compare"}:
        raise QueryError(
            "invalid_document",
            "clip applies to an aggregate or compare of an overlapped metric",
            path="clip",
            hint="series buckets and entity rows select, they do not price a span",
        )
    for metric in metrics:
        record = registry.METRICS[metric.name]
        if "overlapped" not in record["window_kinds"]:
            raise QueryError(
                "invalid_document",
                f"{metric.name} has no overlapped window to clip",
                path="clip", valid=list(record["window_kinds"]),
                hint="clip prices the hours inside the window for a span metric",
            )
        if metric.window_kind != "overlapped":
            raise QueryError(
                "invalid_document",
                f"clip needs window_kind 'overlapped', not {metric.window_kind!r}",
                path="clip", valid=["overlapped"],
            )


#: The fields a story timeline may expose: never the event ``attributes`` blob.
TIMELINE_FIELDS = registry.TIMELINE_FIELDS


def _validate_rows_document(document: dict, snapshot: datetime, *,
                            clip: bool) -> Document:
    """Validate an S5 rows document (§7.5) and apply its defaults."""
    if clip:
        raise QueryError("invalid_document",
                         "clip is not valid for shape rows", path="clip")
    for forbidden in ("metrics", "bucket", "at", "gap", "group_by", "min_n"):
        if forbidden in document:
            raise QueryError(
                "invalid_document",
                f"{forbidden} is not valid for shape rows", path=forbidden,
            )
    entity = document.get("entity")
    if not isinstance(entity, str) or entity not in registry.ENTITY_FIELDS:
        raise QueryError(
            "invalid_document", "entity is required for shape rows",
            path="entity", valid=list(registry.ENTITY_FIELDS),
        )
    meta = registry.ENTITY_META[entity]
    allowed = registry.entity_fields(entity)
    timeline = bool(meta["timeline"]) and any(
        name in {"ts", "activity"} for name in (document.get("fields") or ())
    )
    field_space = TIMELINE_FIELDS if timeline else tuple(allowed)

    raw_fields = document.get("fields")
    if not isinstance(raw_fields, list) or not raw_fields:
        raise QueryError("invalid_document", "fields is required for shape rows",
                         path="fields", valid=list(field_space))
    fields: list[str] = []
    for index, name in enumerate(raw_fields):
        if not isinstance(name, str) or name not in field_space:
            raise QueryError(
                "unknown_field",
                f"unknown field {name!r} for entity {entity}"
                + (" timeline" if timeline else ""),
                path=f"fields[{index}]", valid=list(field_space),
            )
        if name not in fields:
            fields.append(name)

    where = document.get("where") or {}
    if not isinstance(where, dict):
        raise QueryError("bad_filter", "where must be an object", path="where")
    types = (
        {name: "string" for name in TIMELINE_FIELDS} if timeline
        else {name: spec["type"] for name, spec in registry.entity_fields(entity).items()}
    )
    if timeline:
        types["ts"] = "timestamp"
    clean_where: dict = {}
    for name, spec in where.items():
        path = f"where.{name}"
        if name not in field_space:
            raise QueryError(
                "unknown_field", f"unknown field {name!r} for entity {entity}",
                path=path, valid=list(field_space),
            )
        if not isinstance(spec, dict):
            raise QueryError("bad_filter", "a where field must be an object", path=path)
        keys = [key for key in spec if key in FILTER_KEYS and key != "exists"]
        unknown = sorted(set(spec) - {"eq", "in", "range"})
        if unknown:
            raise QueryError(
                "bad_filter", f"unknown where operator(s): {', '.join(unknown)}",
                path=path, valid=["eq", "in", "range"],
            )
        if len(keys) != 1:
            raise QueryError(
                "bad_filter", "a where field needs exactly one of eq/in/range",
                path=path, valid=["eq", "in", "range"],
            )
        operator = keys[0]
        value = spec[operator]
        _validate_where_operator(operator, value, path, type_=types.get(name))
        clean_where[name] = dict(spec)

    clean_filters = _validate_row_filters(
        document.get("filters"), field_space, entity,
    )

    order_by = document.get("order_by") or []
    if not isinstance(order_by, list) or any(not isinstance(v, str) for v in order_by):
        raise QueryError("invalid_document", "order_by must be a list of names",
                         path="order_by")
    for index, name in enumerate(order_by):
        if name not in field_space:
            raise QueryError(
                "unknown_field", f"order_by names an unknown field {name!r}",
                path=f"order_by[{index}]", valid=list(field_space),
            )
    if timeline and order_by and order_by != ["ts"]:
        raise QueryError(
            "invalid_document", "a story timeline is ordered by ts",
            path="order_by", valid=["ts"],
        )

    limit = document.get("limit", ROW_DEFAULT_LIMIT)
    if not _is_int(limit) or not 1 <= limit <= MAX_LIMIT:
        raise QueryError(
            "invalid_document",
            f"limit must be an integer in 1..{MAX_LIMIT}",
            path="limit", valid=[str(MAX_LIMIT)],
        )

    window = _validate_window(document.get("window"), snapshot, optional=True)
    default_order = ["ts"] if timeline else list(meta["order"])

    return Document(
        shape="rows",
        metrics=[],
        window=window,
        group_by=[],
        fanout=[],
        bucket=None,
        gap="null",
        filters=clean_filters,
        order_by=order_by or default_order,
        limit=limit,
        min_n=None,
        raw=document,
        version=document.get("v", registry.DOCUMENT_VERSION),
        entity=entity,
        fields=fields,
        where=clean_where,
        timeline=timeline,
        offset=_validate_offset(document.get("offset")),
    )


def _validate_row_filters(raw, field_space, entity: str) -> dict:
    """A row ``filters`` block: an eq/in slice over the row's own fields.

    Rows already have ``where`` for one row's fields; ``filters`` is the
    *dimensional* slice a model reaches for (``filters: {state: {eq: merged}}``)
    and must never be accepted and dropped. It names a field of the same
    entity, takes exactly one eq/in operator, and is applied before
    ``rows_total``.
    """
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise QueryError("bad_filter", "filters must be an object", path="filters")
    out: dict = {}
    for dim, spec in raw.items():
        path = f"filters.{dim}"
        if dim not in field_space:
            raise QueryError(
                "unknown_field",
                f"filters names an unknown field {dim!r} for entity {entity}",
                path=path, valid=list(field_space),
            )
        if not isinstance(spec, dict):
            raise QueryError("bad_filter", "a filter must be an object", path=path)
        unknown = sorted(set(spec) - {"eq", "in"})
        if unknown:
            raise QueryError(
                "bad_filter",
                f"unknown filter operator(s): {', '.join(unknown)}",
                path=path, valid=["eq", "in"],
            )
        keys = [key for key in spec if key in {"eq", "in"}]
        if len(keys) != 1:
            raise QueryError(
                "bad_filter", "a filter needs exactly one of eq/in",
                path=path, valid=["eq", "in"],
            )
        operator, value = keys[0], spec[keys[0]]
        if operator == "in" and (not isinstance(value, list) or not value):
            raise QueryError("bad_filter", "in must be a non-empty list", path=path)
        out[dim] = dict(spec)
    return out


def _row_filter_matches(row: dict, filters: dict) -> bool:
    """eq/in over one row's field; a list field matches by membership."""
    for dim, spec in filters.items():
        value = row.get(dim)
        if "eq" in spec:
            wanted = spec["eq"]
            if isinstance(value, (list, tuple)):
                if wanted not in value:
                    return False
            elif value != wanted:
                return False
        else:
            wanted = set(spec["in"])
            if isinstance(value, (list, tuple)):
                if not wanted & set(value):
                    return False
            elif value not in wanted:
                return False
    return True


def _validate_point_document(document: dict, snapshot: datetime) -> Document:
    """Validate an S4 point document (§7.4) and resolve its instant.

    ``at`` is optional and defaults to the **snapshot**; a future explicit
    instant is ``point_after_snapshot`` with the snapshot named. A point has no
    window, no metric and no bucket — those belong to aggregate/series.
    """
    for forbidden in ("metrics", "window", "bucket", "where", "compare",
                      "reference", "gap", "clip", "order_by", "min_n",
                      "group_by"):
        if forbidden in document:
            raise QueryError(
                "invalid_document",
                f"{forbidden} is not valid for shape point", path=forbidden,
            )
    entity = document.get("entity")
    if not isinstance(entity, str) or entity not in registry.POINT_ENTITIES:
        raise QueryError(
            "invalid_document", "entity is required for shape point",
            path="entity", valid=list(registry.POINT_ENTITIES),
        )

    raw_at = document.get("at", "snapshot")
    if not isinstance(raw_at, str) or not raw_at.strip():
        raise QueryError("bad_point", "at must be an ISO instant or \"snapshot\"",
                         path="at")
    requested_at = raw_at.strip()
    if requested_at == "snapshot":
        at = snapshot
    else:
        try:
            at = to_naive_utc(requested_at)
        except (TypeError, ValueError):
            raise QueryError(
                "bad_point", "at must be an ISO instant or \"snapshot\"",
                path="at",
            ) from None
        if at > snapshot:
            raise QueryError(
                "point_after_snapshot",
                f"at {iso(at)} is after the snapshot {iso(snapshot)}",
                path="at", snapshot=iso(snapshot),
                hint="a point is measured at or before the snapshot",
            )

    allowed = registry.point_fields(entity)
    raw_fields = document.get("fields")
    fields: list[str]
    if raw_fields is None:
        fields = list(allowed)
    elif not isinstance(raw_fields, list) or not raw_fields:
        raise QueryError("invalid_document", "fields must be a non-empty list",
                         path="fields", valid=list(allowed))
    else:
        fields = []
        for index, name in enumerate(raw_fields):
            if not isinstance(name, str) or name not in allowed:
                raise QueryError(
                    "unknown_field",
                    f"unknown field {name!r} for point entity {entity}",
                    path=f"fields[{index}]", valid=list(allowed),
                )
            if name not in fields:
                fields.append(name)

    filters = _validate_point_filters(document.get("filters"), entity)
    limit = document.get("limit", MAX_LIMIT)
    if not _is_int(limit) or not 1 <= limit <= MAX_LIMIT:
        raise QueryError(
            "invalid_document",
            f"limit must be an integer in 1..{MAX_LIMIT}",
            path="limit", valid=[str(MAX_LIMIT)],
        )
    return Document(
        shape="point",
        metrics=[],
        window=Window(start=at, end=at, days=None, label=iso(at), omitted=True),
        group_by=[],
        fanout=[],
        bucket=None,
        gap="null",
        filters=filters,
        order_by=[],
        limit=limit,
        min_n=None,
        raw=document,
        version=document.get("v", registry.DOCUMENT_VERSION),
        entity=entity,
        fields=fields,
        at=at,
        requested_at=requested_at,
        offset=_validate_offset(document.get("offset")),
    )


def _validate_point_filters(raw, entity: str) -> dict:
    """A point filter names the PR/person identifiers, never a measure."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise QueryError("bad_filter", "filters must be an object", path="filters")
    allowed = set(registry.POINT_FILTER_DIMS[entity])
    out: dict = {}
    for dim, spec in raw.items():
        path = f"filters.{dim}"
        if dim not in allowed:
            raise QueryError(
                "unknown_dimension",
                f"dimension {dim!r} is not available for point entity {entity}",
                path=path, valid=sorted(allowed),
            )
        if not isinstance(spec, dict):
            raise QueryError("bad_filter", "a filter must be an object", path=path)
        unknown = sorted(set(spec) - {"eq", "in", "exists"})
        if unknown:
            raise QueryError(
                "bad_filter", f"unknown filter operator(s): {', '.join(unknown)}",
                path=path, valid=["eq", "in", "exists"],
            )
        keys = [key for key in spec if key in {"eq", "in", "exists"}]
        if len(keys) != 1:
            raise QueryError(
                "bad_filter", "a filter needs exactly one of eq/in/exists",
                path=path, valid=["eq", "in", "exists"],
            )
        operator, value = keys[0], spec[keys[0]]
        if dim == "direction":
            # prd/102 §1: two directions, both always available; `owes` is the
            # default (a document that omits the filter is unchanged).
            if operator != "eq" or value not in registry.POINT_DIRECTIONS:
                raise QueryError(
                    "bad_filter",
                    f"direction must be one of {', '.join(registry.POINT_DIRECTIONS)}",
                    path=path, valid=list(registry.POINT_DIRECTIONS),
                )
        if operator == "exists":
            if not isinstance(value, bool):
                raise QueryError("bad_filter", "exists must be a boolean", path=path)
        elif operator == "in":
            if not isinstance(value, list) or not value:
                raise QueryError("bad_filter", "in must be a non-empty list",
                                 path=path)
            if any(isinstance(item, (dict, list)) for item in value):
                raise QueryError("bad_filter", "in takes scalars", path=path)
        else:
            if isinstance(value, (dict, list)):
                raise QueryError("bad_filter", "eq takes a scalar", path=path)
        out[dim] = dict(spec)
    return out


def _validate_compare_document(document: dict, snapshot: datetime) -> Document:
    """Validate an S6 compare document (§7.6) and resolve both windows.

    ``previous`` derives the older window from the request's window; ``window``
    names the paired cohort explicitly; ``annotation`` forbids a window and
    splits on the annotation's date. The older side is always ``left``.
    """
    for forbidden in ("at", "entity", "bucket", "where", "fields", "gap",
                      "offset"):
        if forbidden in document:
            raise QueryError(
                "invalid_document",
                f"{forbidden} is not valid for shape compare", path=forbidden,
            )
    clip = document.get("clip", False)
    if not isinstance(clip, bool):
        raise QueryError("invalid_document", "clip must be a boolean", path="clip")

    metrics = _validate_metrics(document.get("metrics"), compare=True)
    _validate_clip(clip, "compare", metrics)
    group_by, fanout, cohorts = _validate_group_by(document.get("group_by"), metrics)
    filters, filter_cohorts = _validate_filters(document.get("filters"), metrics)
    cohorts.update(filter_cohorts)
    order_by = document.get("order_by", [])
    if not isinstance(order_by, list) or any(not isinstance(v, str) for v in order_by):
        raise QueryError("invalid_document", "order_by must be a list of names",
                         path="order_by")
    limit = document.get("limit", MAX_LIMIT)
    if not _is_int(limit) or not 1 <= limit <= MAX_LIMIT:
        raise QueryError(
            "invalid_document",
            f"limit must be an integer in 1..{MAX_LIMIT}",
            path="limit", valid=[str(MAX_LIMIT)],
        )
    min_n = document.get("min_n")
    if min_n is not None and (not _is_int(min_n) or min_n < 1):
        raise QueryError("invalid_document", "min_n must be an integer >= 1",
                         path="min_n")

    raw_compare = document.get("compare")
    if not isinstance(raw_compare, dict):
        raise QueryError("invalid_document", "compare is required for shape compare",
                         path="compare", valid=["previous", "window", "annotation"])
    _reject_unknown(raw_compare, {"mode", "window", "id"}, "compare")
    mode = raw_compare.get("mode")
    if mode not in {"previous", "window", "annotation"}:
        raise QueryError(
            "invalid_document", "compare.mode must be previous, window or annotation",
            path="compare.mode", valid=["previous", "window", "annotation"],
        )

    window_spec = document.get("window")
    if mode == "annotation":
        if window_spec is not None:
            raise QueryError(
                "invalid_document",
                "window is forbidden with compare.mode=annotation; the split "
                "is the annotation's date",
                path="window",
            )
        if raw_compare.get("window") is not None:
            raise QueryError(
                "invalid_document",
                "compare.window is forbidden with compare.mode=annotation",
                path="compare.window",
            )
        annotation_id = raw_compare.get("id")
        if annotation_id is None or isinstance(annotation_id, (dict, list)):
            raise QueryError(
                "invalid_document",
                "compare.id is required with compare.mode=annotation",
                path="compare.id",
                hint="list ids with describe.what=annotations",
            )
        window = Window(start=snapshot, end=snapshot, days=None,
                        label="annotation", omitted=True)
        compare = {"mode": mode, "id": annotation_id}
    else:
        window = _validate_window(window_spec, snapshot)
        if mode == "previous":
            if raw_compare.get("window") is not None:
                raise QueryError(
                    "invalid_document",
                    "compare.window is only valid with compare.mode=window",
                    path="compare.window",
                )
            length = window.end - window.start
            left = Window(
                start=window.start - length, end=window.start, days=None,
                label=f"{iso(window.start - length)} to {iso(window.start)}",
            )
            compare = {"mode": mode, "left": left, "right": window}
        else:
            raw_pair = raw_compare.get("window")
            if raw_pair is None:
                raise QueryError(
                    "invalid_document",
                    "compare.window is required with compare.mode=window",
                    path="compare.window",
                )
            pair = _validate_window(raw_pair, snapshot)
            older, newer = (
                (pair, window) if pair.start <= window.start else (window, pair)
            )
            if older.start == newer.start and older.end == newer.end:
                raise QueryError(
                    "invalid_document",
                    "compare.window must name a different window",
                    path="compare.window",
                )
            compare = {"mode": mode, "left": older, "right": newer}

    for metric in metrics:
        metric.filters = {
            dim: (dict(spec) if isinstance(spec, dict) else {"eq": spec})
            for dim, spec in registry.METRICS[metric.name]["default_filters"].items()
        }
        for dim, spec in filters.items():
            metric.filters[dim] = spec

    return Document(
        shape="compare",
        metrics=metrics,
        window=window,
        group_by=group_by,
        fanout=fanout,
        bucket=None,
        gap="null",
        filters=filters,
        order_by=order_by,
        limit=limit,
        min_n=min_n,
        cohorts=cohorts,
        raw=document,
        version=document.get("v", registry.DOCUMENT_VERSION),
        clip=clip,
        compare=compare,
    )


def _validate_where_operator(operator: str, value, path: str, *,
                             type_: str | None = None) -> None:
    if operator == "eq":
        if isinstance(value, (dict, list)):
            raise QueryError("bad_filter", "eq takes a scalar", path=path)
        if type_ == "timestamp" and (
            not isinstance(value, str) or _parse_timestamp(value) is None
        ):
            raise QueryError(
                "bad_filter",
                "a timestamp equality takes an ISO-8601 string",
                path=path,
            )
    elif operator == "in":
        if not isinstance(value, list) or not value:
            raise QueryError("bad_filter", "in must be a non-empty list", path=path)
        if any(isinstance(item, (dict, list)) for item in value):
            raise QueryError("bad_filter", "in takes scalars", path=path)
        if type_ == "timestamp" and any(
            not isinstance(item, str) or _parse_timestamp(item) is None
            for item in value
        ):
            raise QueryError(
                "bad_filter",
                "a timestamp in-list takes ISO-8601 strings",
                path=path,
            )
    else:
        if not isinstance(value, dict) or not value:
            raise QueryError("bad_filter", "range must be a non-empty object", path=path)
        _reject_unknown(value, RANGE_KEYS, f"{path}.range")
        if type_ == "timestamp":
            # a timestamp is an ISO-8601 instant, never a bare number: a
            # numeric bound used to compare against float() and match nothing
            for key, bound in value.items():
                if not isinstance(bound, str) or _parse_timestamp(bound) is None:
                    raise QueryError(
                        "bad_filter",
                        "a timestamp range takes ISO-8601 strings "
                        "(e.g. 2026-01-01T00:00:00Z), not a number or an "
                        "unparseable string",
                        path=f"{path}.range",
                        valid=sorted(RANGE_KEYS),
                    )
        elif any(not isinstance(bound, (int, float)) or isinstance(bound, bool)
                 for bound in value.values()):
            raise QueryError("bad_filter", "range bounds must be numbers",
                             path=f"{path}.range", valid=sorted(RANGE_KEYS))



def _validate_window(spec, snapshot: datetime, *, optional: bool = False) -> Window:
    if spec is None:
        if optional:
            # rows: no window is all time. The envelope still states the
            # measured bounds; the label says the scope is not time-limited.
            return Window(
                start=snapshot - timedelta(days=MAX_WINDOW_DAYS), end=snapshot,
                days=None, label="all time", omitted=True,
            )
        raise QueryError("bad_window", "window must be an object", path="window",
                         valid=["days", "start", "end"])
    if not isinstance(spec, dict):
        raise QueryError("bad_window", "window must be an object", path="window",
                         valid=["days", "start", "end"])
    _reject_unknown(spec, WINDOW_KEYS, "window")
    has_days = "days" in spec
    has_edges = "start" in spec or "end" in spec
    if has_days and has_edges:
        raise QueryError("bad_window", "window is either {days} or {start,end}",
                         path="window")
    if has_days:
        days = spec["days"]
        if not _is_int(days) or not 1 <= days <= MAX_WINDOW_DAYS:
            raise QueryError(
                "bad_window",
                f"days must be an integer in 1..{MAX_WINDOW_DAYS}",
                path="window.days", valid=[str(MAX_WINDOW_DAYS)],
            )
        end = snapshot
        start = end - timedelta(days=days)
        return Window(start=start, end=end, days=days, label=f"{days} days")
    if not ("start" in spec and "end" in spec):
        raise QueryError("bad_window", "window needs days, or both start and end",
                         path="window", valid=["days", "start", "end"])
    try:
        start = to_naive_utc(spec["start"])
        end = to_naive_utc(spec["end"])
    except (TypeError, ValueError):
        raise QueryError("bad_window", "start/end must be ISO timestamps",
                         path="window") from None
    if end <= start:
        raise QueryError("bad_window", "window end must be after start", path="window")
    if end > snapshot:
        raise QueryError(
            "bad_window",
            f"window ends after the snapshot ({iso(snapshot)})",
            path="window",
        )
    if (end - start).days > MAX_WINDOW_DAYS or (end - start) > timedelta(days=MAX_WINDOW_DAYS):
        raise QueryError("bad_window",
                         f"window is longer than {MAX_WINDOW_DAYS} days", path="window")
    label = f"{start.date().isoformat()} to {end.date().isoformat()}"
    return Window(start=start, end=end, days=None, label=label)


def _stat_name(metric: MetricRequest) -> str | None:
    """The S9 statistic an entry asks for, if its only aggregate is one."""
    if len(metric.aggs) != 1:
        return None
    base = metric.aggs[0].partition(":")[0]
    return base if base in registry.STAT_AGGREGATES else None


def _validate_stat(name: str, record: dict, agg: str, path: str) -> None:
    """Validate one ``corr``/``slope``/``histogram`` request and its registry name."""
    base, _, argument = agg.partition(":")
    if base in {"corr", "slope"}:
        pairs = list(record["pairs"])
        if not pairs:
            raise QueryError(
                "unknown_aggregate",
                f"{base} is not declared for {name}: it has no pinned pair",
                path=path, valid=list(record["aggs"]),
                hint="corr/slope run only on a registry-pinned pair",
                pairs=sorted(registry.CORR_PAIRS),
            )
        chosen = argument or pairs[0]
        if chosen not in pairs:
            raise QueryError(
                "unknown_aggregate",
                f"pair {chosen!r} is not declared for {name}",
                path=path, valid=[f"{base}:{pair}" for pair in pairs],
                pairs=pairs,
            )
        return
    bins = list(record["histograms"])
    if not bins:
        raise QueryError(
            "unknown_aggregate",
            f"histogram is not declared for {name}: it has no page bins",
            path=path, valid=list(record["aggs"]),
            hint="histogram draws the page's PR-size bins; request it on "
                 + ", ".join(
                     metric for metric, item in registry.METRICS.items()
                     if item["histograms"]
                 ),
            bins=sorted(registry.HISTOGRAMS),
        )
    chosen = argument or bins[0]
    if chosen not in bins:
        raise QueryError(
            "unknown_aggregate",
            f"histogram bin set {chosen!r} is not declared for {name}",
            path=path, valid=[f"histogram:{b}" for b in bins], bins=bins,
        )


def _validate_metrics(raw, *, compare: bool = False) -> list[MetricRequest]:
    if not isinstance(raw, list) or not raw:
        raise QueryError("invalid_document", "metrics is required (1..3)",
                         path="metrics")
    if len(raw) > MAX_METRICS:
        raise QueryError("invalid_document", f"at most {MAX_METRICS} metrics",
                         path="metrics", valid=list(registry.METRICS))
    out: list[MetricRequest] = []
    for index, item in enumerate(raw):
        path = f"metrics[{index}]"
        if not isinstance(item, dict):
            raise QueryError("invalid_document", "each metric must be an object", path=path)
        _reject_unknown(item, METRIC_KEYS, path)
        name = item.get("name")
        if not isinstance(name, str) or not name:
            raise QueryError("invalid_document", "metric name is required",
                             path=f"{path}.name", valid=list(registry.METRICS))
        record = registry.METRICS.get(name)
        if record is None:
            raise QueryError("unknown_metric", f"unknown metric {name!r}",
                             path=f"{path}.name", valid=list(registry.METRICS))
        aggs = item.get("aggs", record["default_aggs"])
        if not isinstance(aggs, list) or not aggs:
            raise QueryError("invalid_document", "aggs must be a non-empty list",
                             path=f"{path}.aggs", valid=list(record["aggs"]))
        clean: list[str] = []
        for agg_index, agg in enumerate(aggs):
            if not isinstance(agg, str) or not agg:
                raise QueryError(
                    "invalid_document", "aggregate names must be strings",
                    path=f"{path}.aggs[{agg_index}]", valid=list(record["aggs"]),
                )
            base, _sep, _argument = agg.partition(":")
            if base in registry.STAT_AGGREGATES:
                clean.append(agg)
                continue
            if ":" in agg or agg not in record["aggs"]:
                raise QueryError(
                    "unknown_aggregate",
                    f"unknown aggregate {agg!r} for {name}",
                    path=f"{path}.aggs[{agg_index}]",
                    valid=list(record["aggs"]),
                )
            if agg not in clean:
                clean.append(agg)
        specials = [
            agg for agg in clean
            if agg.partition(":")[0] in registry.STAT_AGGREGATES
        ]
        if specials and len(clean) > 1:
            raise QueryError(
                "invalid_document",
                f"{specials[0]} is a whole-block statistic; ask for it in its "
                "own metric entry",
                path=f"{path}.aggs", valid=list(record["aggs"]),
            )
        if specials:
            _validate_stat(name, record, specials[0], f"{path}.aggs[0]")
            if specials[0].partition(":")[0] == "histogram" and (
                "cohort" in item or "window_kind" in item
            ):
                raise QueryError(
                    "invalid_document",
                    "histogram draws the page's all-state PR cohort created in "
                    "the window; it takes no cohort or window_kind",
                    path=f"{path}.cohort" if "cohort" in item
                    else f"{path}.window_kind",
                )
        cohort = item.get("cohort", record["default_cohort"])
        if cohort not in record["cohorts"]:
            raise QueryError(
                "cohort_not_allowed",
                f"cohort {cohort!r} is not allowed for {name}",
                path=f"{path}.cohort", valid=list(record["cohorts"]),
            )
        window_kind_explicit = "window_kind" in item
        if window_kind_explicit:
            window_kind = item["window_kind"]
        elif compare and "closed_in" in record["window_kinds"]:
            # §7.6: a compare defaults to the completed-in-window cohort, so a
            # recent window is not biased by items that have not completed.
            window_kind = "closed_in"
        else:
            window_kind = record["default_window_kind"]
        if window_kind not in record["window_kinds"]:
            raise QueryError(
                "invalid_document",
                f"window_kind {window_kind!r} is not declared for {name}",
                path=f"{path}.window_kind", valid=list(record["window_kinds"]),
            )
        out.append(MetricRequest(
            name=name,
            aggs=clean,
            cohort=cohort,
            window_kind=window_kind,
            censored=cohort in record["censored_cohorts"],
            window_kind_explicit=window_kind_explicit,
        ))
    return out


def _validate_reference(raw, metrics: list[MetricRequest],
                        window: Window) -> dict:
    """Validate ``reference: {metric, quantile, population}`` (§7.9).

    The threshold is drawn from the reference metric's **own** declared cohort
    and default filters over a named population; the counted samples are the
    query's filtered cohort. Both populations are named in the response, so
    "≈15 % by construction" cannot be read as a finding.
    """
    if not isinstance(raw, dict):
        raise QueryError("invalid_document", "reference must be an object",
                         path="reference",
                         valid=["metric", "quantile", "population"])
    _reject_unknown(raw, {"metric", "quantile", "population"}, "reference")
    name = raw.get("metric")
    if not isinstance(name, str) or name not in registry.METRICS:
        raise QueryError(
            "unknown_metric", f"unknown reference metric {name!r}",
            path="reference.metric", valid=list(registry.METRICS),
        )
    record = registry.METRICS[name]
    quantile = raw.get("quantile")
    if (
        not isinstance(quantile, (int, float))
        or isinstance(quantile, bool)
    ):
        raise QueryError(
            "invalid_document", "reference.quantile must be a number in (0, 1)",
            path="reference.quantile",
            valid=[str(value) for value in registry.QUANTILES.values()],
        )
    quantile_name = registry.quantile_name(quantile)
    declared = [agg for agg in record["aggs"] if agg in registry.QUANTILES]
    if quantile_name is None or quantile_name not in record["aggs"]:
        raise QueryError(
            "unknown_aggregate",
            f"{name} declares no percentile at {quantile}",
            path="reference.quantile", valid=declared,
            hint="a reference threshold needs a metric that declares the "
                 "percentile aggregate",
        )
    population = raw.get("population", "previous")
    if population not in registry.REFERENCE_POPULATIONS:
        raise QueryError(
            "invalid_document",
            f"unknown reference population {population!r}",
            path="reference.population",
            valid=list(registry.REFERENCE_POPULATIONS),
        )
    for metric in metrics:
        if "share_over" not in metric.aggs:
            continue
        counted = registry.METRICS[metric.name]
        if counted["unit"] != record["unit"]:
            raise QueryError(
                "invalid_document",
                f"reference unit {record['unit']!r} does not match "
                f"{metric.name}'s unit {counted['unit']!r}",
                path="reference.metric",
            )
    if population == "previous" and window.omitted:
        raise QueryError(
            "invalid_document",
            "reference population 'previous' needs a time window",
            path="reference.population", valid=["window", "all"],
        )
    return {
        "metric": name,
        "quantile": float(quantile),
        "quantile_name": quantile_name,
        "population": population,
    }


def _cohort_echo(requested: str, resolved: str, meta: dict | None) -> dict | None:
    if meta is None:
        return None
    return {
        "resolved": resolved,
        "cohort": meta["cohort"],
        "deprecated": resolved != requested,
    }


def _group_multiplicity(name: str, meta: dict | None,
                        metrics: list[MetricRequest]) -> dict[str, str]:
    """Per metric: is this dimension many-valued for the metric's sample kind?

    A **membership** cohort is many by definition (it is the population, not a
    field), so every metric that carries its base is many. A cohort that is one
    value by construction (``sprint_current``) says so. Otherwise the primary
    cohort is exactly the registry dimension, multiplicity included (prd/96
    §5.3).
    """
    if meta is not None and meta["cohort"] == "member":
        return {metric.name: "many" for metric in metrics}
    if meta is not None and meta.get("many") is False:
        return {metric.name: "one" for metric in metrics}
    base = meta["base"] if meta else name
    return {
        metric.name: registry.multiplicity(
            base, registry.METRICS[metric.name]["sample"],
        )
        for metric in metrics
    }


def _validate_group_by(raw, metrics: list[MetricRequest],
                       ) -> tuple[list[str], list[dict], dict]:
    if raw is None:
        return [], [], {}
    if not isinstance(raw, list):
        raise QueryError("invalid_document", "group_by must be a list", path="group_by")
    if len(raw) > MAX_GROUPS:
        raise QueryError("invalid_document", f"at most {MAX_GROUPS} group dimensions",
                         path="group_by", valid=dimension_valid())
    dims: list[str] = []
    fanout: list[dict] = []
    cohorts: dict = {}
    resolved_dims: list[str] = []
    for index, item in enumerate(raw):
        path = f"group_by[{index}]"
        if not isinstance(item, dict):
            raise QueryError("invalid_document", "each group_by entry must be an object",
                             path=path)
        _reject_unknown(item, GROUP_KEYS, path)
        dim = item.get("dim")
        if not isinstance(dim, str) or (
            dim not in registry.DIMENSIONS and dim not in COHORT_DIMENSIONS
        ):
            raise QueryError("unknown_dimension", f"unknown dimension {dim!r}",
                             path=f"{path}.dim", valid=dimension_valid())
        resolved, meta = resolve_dimension(dim)
        if meta is not None and not meta.get("available", True):
            raise QueryError(
                "unsupported_cohort",
                f"{dim!r} cannot be answered in this cohort: {meta.get('why')}",
                path=f"{path}.dim",
                valid=[
                    name for name in dimension_valid()
                    if (COHORT_DIMENSIONS.get(name) or {}).get("available", True)
                ],
            )
        if dim in dims:
            raise QueryError("invalid_document", f"duplicate dimension {dim!r}", path=path)
        if resolved in resolved_dims:
            raise QueryError(
                "invalid_document",
                f"{dim!r} and {dims[resolved_dims.index(resolved)]!r} name the "
                "same cohort",
                path=path,
                hint="ask one cohort once",
            )
        member = meta is not None and meta["cohort"] == "member"
        default_policy = (
            "explode" if member
            else (registry.DIMENSIONS[meta["base"] if meta else dim]["join"]
                  or {}).get("fanout") or "primary"
        )
        policy = item.get("fanout", default_policy)
        if policy not in {"primary", "explode"}:
            raise QueryError("invalid_document", "fanout must be primary or explode",
                             path=f"{path}.fanout", valid=["primary", "explode"])
        _check_dimension(dim, meta, metrics, path)
        # multiplicity is per dimension **and sample kind** (§5.3): the same
        # dimension may be many for a PR sample and one for a story sample.
        mults = _group_multiplicity(dim, meta, metrics)
        many = [name for name, value in mults.items() if value == "many"]
        if member and policy == "primary":
            raise QueryError(
                "fanout_not_allowed",
                f"{dim} is the membership population; 'primary' would silently "
                f"turn it into {meta['base']}_primary",
                path=f"{path}.fanout", valid=["explode"],
                hint=f"ask for {meta['base']}_primary, or group {dim} with "
                     "count_distinct",
            )
        if "fanout" in item and not many:
            raise QueryError(
                "fanout_not_allowed",
                f"{dim} is single-valued for "
                + ("this metric" if len(metrics) == 1 else "every metric here"),
                path=f"{path}.fanout", valid=["primary"],
                hint="omit fanout; explode repeats samples and is only legal "
                     "where the dimension is many",
            )
        if policy == "explode":
            single = [name for name, value in mults.items() if value != "many"]
            if single:
                raise QueryError(
                    "fanout_not_allowed",
                    f"{dim} is single-valued for {', '.join(single)}",
                    path=f"{path}.fanout", valid=["primary"],
                )
            for metric in metrics:
                illegal = [agg for agg in metric.aggs if agg not in EXPLODE_AGGREGATES]
                if illegal:
                    raise QueryError(
                        "fanout_not_allowed",
                        f"explode repeats each sample, so {metric.name} cannot "
                        f"report {', '.join(illegal)}",
                        path=f"{path}.fanout", valid=["count_distinct"],
                        hint="an exploded join only supports count_distinct "
                             "(and the dimensions)",
                    )
        dims.append(dim)
        resolved_dims.append(resolved)
        echo = _cohort_echo(dim, resolved, meta)
        if echo is not None:
            cohorts[dim] = echo
        fanout.append({
            "dim": dim,
            "policy": policy,
            "multiplicity": "many" if many else "one",
        })
    return dims, fanout, cohorts


def _check_dimension(dim: str, meta: dict | None,
                     metrics: list[MetricRequest], path: str) -> None:
    base = meta["base"] if meta else dim
    registry_meta = registry.DIMENSIONS[base]
    if not registry_meta["available"]:
        if base in registry.ABSENCE_DIMENSIONS:
            _not_implemented(f"absence dimension {base!r}", 2, path=path,
                             hint="boolean dimensions arrive with phase 2")
        _not_implemented(f"joined dimension {base!r}", 3, path=path,
                         hint="join/fan-out arrives with phase 3")
    for metric in metrics:
        if base not in registry.METRICS[metric.name]["dims"]:
            raise QueryError(
                "unknown_dimension",
                f"dimension {dim!r} is not available for metric {metric.name}",
                path=path,
                valid=_metric_dimensions(metric),
            )


def _metric_dimensions(metric: MetricRequest) -> list[str]:
    """A metric's dimensions plus every cohort name that refines one of them."""
    base = list(registry.METRICS[metric.name]["dims"])
    extra = [
        name for name, meta in COHORT_DIMENSIONS.items()
        if meta["base"] in base and name not in base
    ]
    return list(dict.fromkeys(base + extra))


def _validate_filters(raw, metrics: list[MetricRequest]) -> tuple[dict, dict]:
    if raw is None:
        return {}, {}
    if not isinstance(raw, dict):
        raise QueryError("bad_filter", "filters must be an object", path="filters")
    out: dict = {}
    cohorts: dict = {}
    resolved_seen: dict[str, str] = {}
    for dim, spec in raw.items():
        path = f"filters.{dim}"
        if dim not in registry.DIMENSIONS and dim not in COHORT_DIMENSIONS:
            raise QueryError("unknown_dimension", f"unknown dimension {dim!r}",
                             path=path, valid=dimension_valid())
        resolved, meta = resolve_dimension(dim)
        if meta is not None and not meta.get("available", True):
            raise QueryError(
                "unsupported_cohort",
                f"{dim!r} cannot be answered in this cohort: {meta.get('why')}",
                path=path, valid=sorted(
                    name for name in dimension_valid()
                    if (COHORT_DIMENSIONS.get(name) or {}).get("available", True)
                ),
            )
        if resolved in resolved_seen:
            raise QueryError(
                "bad_filter",
                f"{dim!r} and {resolved_seen[resolved]!r} name the same cohort",
                path=path, hint="filter one cohort once",
            )
        resolved_seen[resolved] = dim
        base = meta["base"] if meta else dim
        registry_meta = registry.DIMENSIONS[base]
        if not registry_meta["available"]:
            _not_implemented(f"dimension {base!r}", registry_meta["phase"], path=path)
        for metric in metrics:
            if base not in registry.METRICS[metric.name]["dims"]:
                raise QueryError(
                    "bad_filter",
                    f"dimension {dim!r} is not available for metric {metric.name}",
                    path=path,
                    valid=_metric_dimensions(metric),
                )
        if not isinstance(spec, dict):
            raise QueryError("bad_filter", "a filter must be an object", path=path)
        keys = [key for key in spec if key in FILTER_KEYS]
        unknown = sorted(set(spec) - set(FILTER_KEYS))
        if unknown:
            raise QueryError("bad_filter", f"unknown filter operator(s): {', '.join(unknown)}",
                             path=path, valid=list(FILTER_KEYS))
        if len(keys) != 1:
            raise QueryError("bad_filter", "a filter needs exactly one of eq/in/range/exists",
                             path=path, valid=list(FILTER_KEYS))
        operator = keys[0]
        value = spec[operator]
        if operator == "exists":
            if not isinstance(value, bool):
                raise QueryError("bad_filter", "exists must be a boolean", path=path)
        elif operator == "in":
            if not isinstance(value, list) or not value:
                raise QueryError("bad_filter", "in must be a non-empty list", path=path)
            if registry_meta["type"] == "boolean" and any(
                not isinstance(item, bool) for item in value
            ):
                raise QueryError("bad_filter",
                                 f"{dim} is a boolean dimension; in takes booleans",
                                 path=path)
        elif operator == "range":
            if not isinstance(value, dict) or not value:
                raise QueryError("bad_filter", "range must be a non-empty object", path=path)
            _reject_unknown(value, RANGE_KEYS, f"{path}.range")
            if any(not isinstance(bound, (int, float)) or isinstance(bound, bool)
                   for bound in value.values()):
                raise QueryError("bad_filter", "range bounds must be numbers",
                                 path=f"{path}.range", valid=sorted(RANGE_KEYS))
        elif operator == "eq":
            if isinstance(value, (dict, list)):
                raise QueryError("bad_filter", "eq takes a scalar", path=path)
            if registry_meta["type"] == "boolean" and not isinstance(value, bool):
                raise QueryError(
                    "bad_filter",
                    f"{dim} is a boolean dimension; eq takes true or false",
                    path=path,
                )
        out[dim] = dict(spec)
        echo = _cohort_echo(dim, resolved, meta)
        if echo is not None:
            cohorts[dim] = echo
    return out, cohorts


# --------------------------------------------------------------------------- #
# filters and aggregation
# --------------------------------------------------------------------------- #
def _matches(sample: query_facts.Sample, dim: str, spec: dict) -> bool:
    meta = COHORT_DIMENSIONS.get(dim)
    if meta is not None and meta["cohort"] == "member":
        # a membership cohort is a set, not a field: "in sprint 352" means
        # *any* of its sprints, and the whole set answers ``exists``.
        return _matches_any(list(sample.dims.get(meta["values"]) or ()), spec)
    return _matches_value(sample.dims.get(dim), spec)


def _matches_any(values: list, spec: dict) -> bool:
    if "exists" in spec:
        return bool(values) == bool(spec["exists"])
    return any(_matches_value(value, spec) for value in values)


def _matches_value(value, spec: dict) -> bool:
    if "exists" in spec:
        return (value is not None) == bool(spec["exists"])
    if "eq" in spec:
        expected = spec["eq"]
        if isinstance(expected, str) and isinstance(value, str):
            return value == expected
        return value == expected
    if "in" in spec:
        return value in spec["in"]
    bounds = spec.get("range") or {}
    if value is None:
        return False
    try:
        number = float(value)
    except (TypeError, ValueError):
        return False
    if "gte" in bounds and number < bounds["gte"]:
        return False
    if "gt" in bounds and number <= bounds["gt"]:
        return False
    if "lte" in bounds and number > bounds["lte"]:
        return False
    if "lt" in bounds and number >= bounds["lt"]:
        return False
    return True


def _filtered_samples(samples: list, metric: MetricRequest) -> list:
    kept = [
        sample for sample in samples
        if metric.cohort == "all" or sample.cohort == metric.cohort
    ]
    for dim, spec in metric.filters.items():
        kept = [s for s in kept if _matches(s, dim, spec)]
    return kept


def _filtered(result: query_facts.EmitResult, metric: MetricRequest) -> list:
    return _filtered_samples(result.samples, metric)


def _quantile(values: list[float], q: float) -> float | None:
    """Nearest-rank, ``ceil(q·n) − 1`` — the same rule as ``rules._percentile``.

    ``p50`` is therefore the *lower* of the two middle samples when ``n`` is
    even, while the pages' and digests' "median" (`rules._median`) is the
    midpoint of the two: on the live store that is 4.07 h against 4.09 h for the
    same 172 PRs. The difference is stated in the catalogue
    (``quantiles.p50``, ``GET /api/query/catalog``) rather than removed here,
    because a ``v: 2`` document is promised to answer byte-identically to the
    build that answered it when it was written (tests/test_prd103_folded.py) and
    parity goldens record those answers.
    """
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, math.ceil(q * len(ordered)) - 1))
    return round(ordered[index], 2)


def _aggregate(samples: list, aggs: list[str], min_n: int,
               window_kind: str,
               reference_value: float | None = None,
               ) -> tuple[dict, bool, bool]:
    """``(values, suppressed, has_numbers)`` for one group or bucket."""
    n = len(samples)
    values = [sample.value for sample in samples if sample.value is not None]
    out: dict = {"n": n}
    # ``min_n`` protects an estimate from a tiny sample. An exact aggregate
    # (a count, a distinct count, the last value, the share's own counters) is
    # not an estimate: hiding it would make "who did 0 reviews" unanswerable
    # and drop a real group, so only the estimated aggregates are suppressed.
    estimated = any(agg in SUPPRESSIBLE_AGGS for agg in aggs)
    suppressed: bool = bool(estimated and min_n and n < min_n)
    for agg in aggs:
        if agg == "count":
            continue
        if agg == "count_distinct":
            out["count_distinct"] = len({sample.sample_id for sample in samples})
            continue
        if agg == "share_over":
            # exact counts, like count/count_distinct: the share says how much
            # of the filtered cohort sits at or above the reference threshold
            over = (
                0 if reference_value is None else
                sum(1 for value in values if value >= reference_value)
            )
            out["over"] = over
            out["share"] = (
                round(over / len(values), 3) if values and reference_value is not None
                else None
            )
            continue
        if agg == "last":
            chosen = None
            for sample in samples:
                stamp = sample.timestamp_for(window_kind)
                if chosen is None:
                    chosen = sample
                else:
                    previous = chosen.timestamp_for(window_kind)
                    if previous is None or (stamp is not None and stamp >= previous):
                        chosen = sample
            out["last"] = (
                round(float(chosen.value), 2)
                if chosen is not None and chosen.value is not None else None
            )
            continue
        if suppressed:
            out[agg] = None
            continue
        if agg == "mean":
            out[agg] = round(sum(values) / len(values), 2) if values else None
        elif agg == "sum":
            out[agg] = round(sum(values), 2) if values else None
        elif agg == "min":
            out[agg] = round(min(values), 2) if values else None
        elif agg == "max":
            out[agg] = round(max(values), 2) if values else None
        elif agg in registry.QUANTILES:
            out[agg] = _quantile(values, registry.QUANTILES[agg])
        else:  # pragma: no cover - validation rejects it earlier
            raise ValueError(agg)
    return out, suppressed, bool(values)


def _columns(group_by: list[str], aggs: list[str], dims_present: list[str]) -> list[str]:
    columns = list(group_by)
    columns.append("n")
    for agg in aggs:
        if agg == "count":
            continue
        if agg == "share_over":
            for name in ("over", "share"):
                if name not in columns:
                    columns.append(name)
            continue
        if agg not in columns:
            columns.append(agg)
    # Stable, deterministic rows: dimension keys always present so a JSON row
    # never changes shape between groups.
    for dim in dims_present:
        if dim not in columns:
            columns.append(dim)
    return columns


def _group_key(sample, dims: list[str]) -> tuple:
    return tuple(sample.dims.get(dim) for dim in dims)


def _key_sort(key: tuple) -> tuple:
    return tuple("" if value is None else str(value) for value in key)


def _sort_rows(rows: list[dict], order_by: list[str], group_by: list[str]) -> None:
    rows.sort(key=lambda row: tuple(str(row.get(dim) or "") for dim in group_by))
    for name in reversed(order_by):
        if name in NUMERIC_AGGREGATES:
            rows.sort(key=lambda row: (
                row.get(name) is None,
                -(float(row.get(name)) if row.get(name) is not None else 0.0),
            ))
        else:
            rows.sort(key=lambda row: (
                row.get(name) is None, str(row.get(name) or ""),
            ))


def _validate_order_by(order_by: list[str], columns: list[str], path: str) -> None:
    for index, name in enumerate(order_by):
        if name not in columns:
            raise QueryError(
                "invalid_document", f"order_by names an unreturned column {name!r}",
                path=f"order_by[{index}]", valid=columns,
            )


# --------------------------------------------------------------------------- #
# buckets
# --------------------------------------------------------------------------- #
def _floor_day(moment: datetime) -> datetime:
    return moment.replace(hour=0, minute=0, second=0, microsecond=0)


def _floor_month(moment: datetime) -> datetime:
    return moment.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def _next_month(moment: datetime) -> datetime:
    if moment.month == 12:
        return moment.replace(year=moment.year + 1, month=1)
    return moment.replace(month=moment.month + 1)


def _buckets(window: Window, bucket: str, court, data) -> list[dict]:
    if bucket == "day":
        cursor = _floor_day(window.start)
        rows = []
        while cursor <= window.end:
            rows.append({"start": cursor, "end": cursor + timedelta(days=1),
                         "exclusive": True})
            cursor += timedelta(days=1)
        return rows
    if bucket == "week":
        return [
            {"start": low, "end": high, "exclusive": True}
            for low, high in trend_view.week_bounds((window.start, window.end))
        ]
    if bucket == "month":
        cursor = _floor_month(window.start)
        rows = []
        while cursor <= window.end:
            nxt = _next_month(cursor)
            rows.append({"start": cursor, "end": nxt, "exclusive": True})
            cursor = nxt
        return rows
    # sprint
    bounds = trend_view.sprint_bounds(court, data or jira_analysis.EMPTY)
    rows = []
    for row in bounds:
        if row["end"] < window.start or row["start"] > window.end:
            continue
        rows.append({
            "start": row["start"],
            "end": row["end"],
            "exclusive": bool(row.get("exclusive_end", False)),
            "sprint_id": row.get("sprint_id"),
            "label": row.get("label"),
        })
    return rows


def _coarser(bucket: str) -> str | None:
    return {"day": "week", "week": "month", "sprint": "month", "month": None}[bucket]


# --------------------------------------------------------------------------- #
# folded axes (prd/103) — one position per sample, no interval list
# --------------------------------------------------------------------------- #
def position_of(bucket: str, stamp: datetime) -> int:
    """The recurring position of one timestamp on a folded axis (§3).

    ``monthday`` is the calendar day (1..31). ``monthweek`` is
    ``1 + (day-1)//7``, which puts the days of any real month in positions 1..5.
    One predicate, no intervals:
    every sample with a stamp lands in exactly one position, so a folded series
    still sums to the window.
    """
    if bucket == "monthday":
        return stamp.day
    if bucket == "monthweek":
        return 1 + (stamp.day - 1) // 7
    raise ValueError(bucket)


def folded_label(bucket: str, position: int) -> str:
    """Human text for one position: ``day 1`` / ``week 2``."""
    prefix = {"monthday": "day ", "monthweek": "week "}[bucket]
    return prefix + str(position)


def _folded_buckets(window: Window, bucket: str) -> list[dict]:
    """One row per position the window **actually contains**, ascending.

    ``days`` is how many calendar days in the window carry that position — the
    honest denominator for a per-day rate — and ``business_days`` is the same
    count, weekdays only. Holidays are not subtracted; ``bucket_axis`` says
    ``calendar: "weekdays"`` so nobody mistakes it for the team calendar.
    ``months`` is how many distinct months contributed, so a reader can see
    that a position rests on 3 observations rather than 30.
    """
    span = registry.FOLDED_BUCKETS[bucket]
    days = {position: 0 for position in range(1, span + 1)}
    business = dict.fromkeys(days, 0)
    months: dict[int, set] = {position: set() for position in days}
    cursor = _floor_day(window.start)
    last = _floor_day(window.end)
    while cursor <= last:
        position = position_of(bucket, cursor)
        days[position] += 1
        if cursor.weekday() < 5:
            business[position] += 1
        months[position].add((cursor.year, cursor.month))
        cursor += timedelta(days=1)
    return [
        {"position": position, "days": days[position],
         "business_days": business[position], "months": len(months[position])}
        for position in sorted(days) if days[position] > 0
    ]


def _bucket_axis(bucket: str) -> dict:
    """The folded axis block: a client branches on this, never on point keys."""
    return {
        "kind": "folded",
        "unit": bucket,
        "positions": registry.FOLDED_BUCKETS[bucket],
        "folded_over": "month",
        "business_days": True,
        "calendar": "weekdays",
    }


def _budget_points(bucket: str, points: int) -> QueryError:
    suggest = _coarser(bucket)
    hint = (
        f"ask for bucket {suggest!r}" if suggest
        else "ask for a shorter window"
    )
    return QueryError(
        "budget",
        f"{points} points exceeds the {MAX_POINTS}-point series cap",
        path="bucket", valid=[suggest] if suggest else [],
        hint=hint, suggestions=[suggest] if suggest else [],
    )


# --------------------------------------------------------------------------- #
# execution
# --------------------------------------------------------------------------- #
def execute(document: dict, *, court, data, snapshot: datetime, tenant: str,
            tenant_source: str = "request", deadline: float | None = None,
            catalog_version: str | None = None,
            threads: list[dict] | None = None,
            annotations: list[dict] | None = None,
            sizes: dict[str, dict] | None = None) -> dict:
    """Validate and execute one point, aggregate, series, rows or compare query.

    ``deadline`` is a ``time.monotonic()`` instant; it is checked **between**
    stages, never inside a metric function (Python cannot cancel one).
    ``threads`` is the review-thread list the skeleton rows read; it is
    optional so a direct caller that never asks for ``entity: thread`` need not
    pay for it. ``annotations`` is the tenant's dated annotation list; only
    ``compare.mode=annotation`` reads it. ``sizes`` is the optional
    ``load_pr_sizes`` map the S9 ``size_wait`` pair and PR-size histogram read;
    a caller that never asks for one need not pay for it.
    """
    _check_deadline(deadline, "validate")
    doc = validate_document(document, snapshot=snapshot)
    catalog_version = catalog_version or registry.CATALOG_VERSION
    _check_deadline(deadline, "window")

    if doc.window.omitted and doc.shape == "rows":
        # rows all time: name the measured bounds, never a fabricated 3650 days
        doc.window = Window(
            start=_store_floor(court, data, snapshot),
            end=doc.window.end, days=None, label="all time", omitted=True,
        )

    reference = None
    if doc.shape == "point":
        blocks, gaps, caveats = _execute_point(doc, court, data)
    elif doc.shape == "compare":
        blocks, gaps, caveats = _execute_compare(
            doc, court, data, deadline, annotations or [],
        )
    elif doc.shape == "rows":
        blocks, gaps, caveats = _execute_rows(doc, court, data, threads)
    else:
        reference, ref_gaps, ref_caveats = _resolve_reference(
            doc, court, data, deadline,
        )
        blocks, gaps, caveats = _execute_metrics(
            doc, court, data, deadline, sizes=sizes, reference=reference,
        )
        for gap in ref_gaps:
            if gap not in gaps:
                gaps.append(gap)
        for caveat in ref_caveats:
            if caveat not in caveats:
                caveats.append(caveat)

    # QA 2026-12-22: a window that ends before the store's first measured
    # instant is not "zero items" — it is a question the store cannot answer,
    # and it used to come back with every row suppressed and `gaps: []`, so the
    # only thing the model could report was a number it had been told to
    # distrust. Say once, in the list the plugin tells it to quote.
    floor = _store_floor(court, data, snapshot)
    if doc.shape != "point" and doc.window.end is not None and doc.window.end < floor:
        gaps.append({
            "field": "window",
            "why": (
                f"the window ends {iso(doc.window.end)} before the store's first "
                f"measured instant ({iso(floor)}); nothing in it can be measured"
            ),
        })

    if doc.shape == "point":
        envelope = {
            "ok": True,
            "shape": "point",
            "catalog_version": catalog_version,
            "document_version": registry.DOCUMENT_VERSION,
            "at": iso(doc.at),
            "requested_at": doc.requested_at,
            "as_of": iso(snapshot),
            "blocks": blocks,
            "caveats": caveats,
            "gaps": gaps,
            "truncated": any(block.get("truncated") for block in blocks),
            "tenant": tenant,
            "tenant_source": tenant_source,
        }
    elif doc.shape == "compare":
        right = doc.compare["right"]
        left = doc.compare["left"]
        envelope = {
            "ok": True,
            "shape": "compare",
            "catalog_version": catalog_version,
            "document_version": registry.DOCUMENT_VERSION,
            "as_of": iso(snapshot),
            "window": {"start": iso(right.start), "end": iso(right.end)},
            "compare": {
                "mode": doc.compare["mode"],
                "left": {"start": iso(left.start), "end": iso(left.end)},
                "right": {"start": iso(right.start), "end": iso(right.end)},
            },
            "group_by": list(doc.group_by),
            "fanout": doc.fanout,
            "blocks": blocks,
            "caveats": caveats,
            "gaps": gaps,
            "truncated": any(block.get("truncated") for block in blocks),
            "tenant": tenant,
            "tenant_source": tenant_source,
        }
    else:
        envelope = {
            "ok": True,
            "shape": doc.shape,
            "catalog_version": catalog_version,
            "document_version": registry.DOCUMENT_VERSION,
            "as_of": iso(snapshot),
            "window": doc.window.as_dict(),
            "group_by": list(doc.group_by),
            "fanout": doc.fanout,
            "blocks": blocks,
            "caveats": caveats,
            "gaps": gaps,
            "truncated": any(block.get("truncated") for block in blocks),
            "tenant": tenant,
            "tenant_source": tenant_source,
        }
        if reference is not None:
            envelope["reference"] = reference
    if doc.cohorts:
        # prd/100 §1: a response that used a cohort-qualified (or deprecated
        # alias) name says which population it resolved to, and which version
        # of the naming layer it was written against.
        envelope["dimension_cohorts"] = doc.cohorts
        envelope["cohort_version"] = COHORT_VERSION
        for name, echo in doc.cohorts.items():
            if not echo.get("deprecated"):
                continue
            envelope["caveats"].append(
                f"dimension {name!r} is deprecated; it resolved to cohort "
                f"{echo['resolved']!r} (population={echo['cohort']}). Name the "
                "cohort explicitly to keep the answer stable."
            )
    if tenant_source == "default":
        envelope["caveats"].append(
            f"tenant defaulted to {tenant!r}; pass ?tenant= to be explicit"
        )
    _check_deadline(deadline, "envelope")
    return envelope


def _store_floor(court, data, snapshot: datetime) -> datetime:
    """The earliest measured instant, for the 'all time' row window label."""
    stamps = [state.pr.get("created_ts") for state in court.prs]
    if data is not None:
        stamps.extend(story.start for story in data.stories)
    known = [stamp for stamp in stamps if stamp is not None]
    if not known:
        return snapshot - timedelta(days=MAX_WINDOW_DAYS)
    return min(known)


# --------------------------------------------------------------------------- #
# S4 point
# --------------------------------------------------------------------------- #
def _execute_point(doc: Document, court, data) -> tuple[list, list, list]:
    gaps: list[dict] = []
    caveats: list[str] = []
    if doc.entity == "holder":
        rows, skipped, reason = query_facts.point_holder(
            court, data, doc.at, filters=doc.filters,
            ctx=query_facts.context(court, data),
        )
    else:
        rows, reason = query_facts.point_wip(
            court, data, doc.at, filters=doc.filters,
        )
        skipped = 0
    rows_total = len(rows)
    offset = min(doc.offset, rows_total)
    kept = rows[offset:offset + doc.limit]
    projected = [
        {name: row.get(name) for name in doc.fields} for row in kept
    ]
    block = {
        "entity": doc.entity,
        "shape": "point",
        "at": iso(doc.at),
        "requested_at": doc.requested_at,
        "snapshot": iso(court.snapshot),
        "fields": list(doc.fields),
        "columns": list(doc.fields),
        "rows_total": rows_total,
        "rows_returned": len(projected),
        "offset": offset,
        "truncated": rows_total > offset + len(projected),
        "rows": projected,
    }
    if block["truncated"]:
        block["next_offset"] = offset + len(projected)
        block["has_more"] = True
    if skipped:
        block["skipped"] = skipped
    if reason:
        block["reason"] = reason
    if doc.entity == "wip":
        block["basis"] = "interval_overlap"
        block["page_equal"] = False
        block["page_equal_note"] = (
            "exact interval overlap at the instant; the page's mean_wip is a "
            "daily bucket average and has no value for one instant"
        )
        caveats.append(
            "wip point: counts are exact interval overlap at the instant, not "
            "the daily gauge's average"
        )
    else:
        caveats.append(
            "holder point: only PRs in flight at the instant are in scope; a "
            "merged or declined PR has no holder"
        )
    return [block], gaps, caveats


# --------------------------------------------------------------------------- #
# S6 compare
# --------------------------------------------------------------------------- #
#: The annotation mode forbids a request window, so the protocol derives
#: same-length sides around the annotation's date. 28 days is the QA window
#: convention; a side clipped by the snapshot is clipped symmetrically.
ANNOTATION_COMPARE_DAYS = 28


def _execute_compare(doc: Document, court, data, deadline,
                     annotations: list[dict]) -> tuple[list, list, list]:
    caveats: list[str] = []
    gaps: list[dict] = []
    if doc.compare["mode"] == "annotation":
        entry = next(
            (row for row in annotations
             if str(row.get("id")) == str(doc.compare.get("id"))),
            None,
        )
        if entry is None:
            raise QueryError(
                "invalid_document",
                f"unknown annotation id {doc.compare.get('id')!r}",
                path="compare.id",
                hint="list ids with describe.what=annotations; this store may "
                     "have none",
            )
        try:
            split = to_naive_utc(f"{entry['date']}T00:00:00Z")
        except (KeyError, TypeError, ValueError):
            raise QueryError(
                "invalid_document",
                "the annotation has no usable date", path="compare.id",
            ) from None
        if split > court.snapshot:
            raise QueryError(
                "bad_window",
                f"annotation date {entry['date']} is after the snapshot "
                f"{iso(court.snapshot)}",
                path="compare.id",
            )
        nominal = timedelta(days=ANNOTATION_COMPARE_DAYS)
        after = min(nominal, court.snapshot - split)
        if after <= timedelta(0):
            raise QueryError(
                "bad_window",
                "the annotation is at the snapshot, so there is no after side",
                path="compare.id",
            )
        left_window = Window(start=split - after, end=split, days=None,
                             label=f"{iso(split - after)} to {iso(split)}")
        right_window = Window(start=split, end=split + after, days=None,
                              label=f"{iso(split)} to {iso(split + after)}")
        if after < nominal:
            caveats.append(
                "annotation compare clipped at the snapshot: both sides are "
                f"{after.total_seconds() / 86400:.1f} days (the nominal "
                f"{ANNOTATION_COMPARE_DAYS} days would extend past the snapshot)"
            )
        doc.compare = {
            "mode": "annotation", "id": doc.compare.get("id"),
            "left": left_window, "right": right_window,
        }
        doc.window = right_window
    else:
        left_window = doc.compare["left"]
        right_window = doc.compare["right"]

    blocks: list[dict] = []
    ctx = query_facts.context(court, data)
    for index, metric in enumerate(doc.metrics):
        _check_deadline(deadline, f"compare:{metric.name}")
        record = registry.METRICS[metric.name]
        right = query_facts.emit(
            metric.name, court, data, (right_window.start, right_window.end),
            metric.window_kind, clip=doc.clip,
        )
        if not right.available:
            gaps.append({"metric": metric.name, "why": right.reason})
            blocks.append({
                "metric": metric.name, "shape": "compare",
                "available": False, "reason": right.reason,
            })
            continue
        _check_maturity(index, metric, record, right, right_window, court.snapshot)
        left = query_facts.emit(
            metric.name, court, data, (left_window.start, left_window.end),
            metric.window_kind, clip=doc.clip,
        )
        basis = _actual_basis(record, court)
        if record["basis"] == "business" and basis == "wall":
            caveat = (f"{metric.name}: no business-hours calendar; values are "
                      "wall-clock hours")
            if caveat not in caveats:
                caveats.append(caveat)
        left_block, pending = _compare_side(
            doc, metric, record, left, left_window, court, basis, ctx,
        )
        right_block, pending_right = _compare_side(
            doc, metric, record, right, right_window, court, basis, ctx,
        )
        for gap in pending + pending_right:
            if gap not in gaps:
                gaps.append(gap)
        if pending or pending_right:
            left_block["pending"] = True
            right_block["pending"] = True
        if metric.window_kind == "closed_in":
            note = (
                "completed-in-window cohort: each side counts items that "
                "finished inside it, not the page's created cohort"
            )
            for side in (left_block, right_block):
                side["page_equal"] = False
                side["page_equal_note"] = note
        block = {
            "metric": metric.name,
            "shape": "compare",
            "unit": record["unit"],
            "basis": basis,
            "sample": record["sample"],
            "cohort": metric.cohort,
            "censored": metric.censored,
            "window_kind": metric.window_kind,
            "clip": bool(doc.clip),
            "page_equal": bool(
                left_block.get("page_equal") and right_block.get("page_equal")
            ),
            "fanout": list(doc.fanout),
            "min_n": _effective_min_n(metric, record, doc),
            "n_basis": record["n_basis"],
            "left": left_block,
            "right": right_block,
            "delta": _delta(metric, left_block, right_block, doc.group_by),
            "truncated": bool(
                left_block.get("truncated") or right_block.get("truncated")
            ),
        }
        blocks.append(block)
        _check_deadline(deadline, f"compare-block:{metric.name}")
    return blocks, gaps, caveats


def _compare_side(doc: Document, metric: MetricRequest, record: dict,
                  result, window: Window, court, basis: str, ctx,
                  ) -> tuple[dict, list[dict]]:
    """One full aggregate block for one side of a compare, at its own window."""
    wanted = _used_dimensions(metric, doc)
    samples = result.samples
    if "epic" in wanted:
        query_facts.enrich_epic(samples, record["sample"], ctx)
    if "sprint" in wanted:
        query_facts.enrich_sprint(samples, record["sample"], ctx)
    if wanted & registry.ABSENCE_DIMENSIONS:
        query_facts.attach_absence(samples, record["sample"], ctx)
    _attach_cohort_dims(samples, doc.cohort_names, ctx)
    samples = _filtered(result, metric)
    straddling = _straddling(samples, window, metric.window_kind)
    total = len(samples)
    for dim in doc.exploded:
        samples = _explode(samples, dim, ctx)
    block = _aggregate_block(
        doc, metric, record, samples, court, basis, window,
        straddling=straddling, explode=doc.exploded,
    )
    if "straddling_n" not in block:
        # a compare side states the key even when the kind cannot straddle, so
        # the two sides always have the same shape
        block["straddling_n"] = None
    block["n"] = total
    return block, query_facts.pending_dimensions(wanted, ctx)


def _check_maturity(index: int, metric: MetricRequest, record: dict, result,
                    window: Window, snapshot: datetime) -> None:
    """Refuse a completion compare whose window is younger than one p85 (§7.6).

    A metric with a ``completed`` cohort and no ``closed_in`` kind, or an
    explicit ``created`` choice with that cohort, would compare two unfinished
    populations. It is allowed only when the right window ends at least one p85
    of the metric's own durations before the snapshot.
    """
    if metric.cohort != "completed":
        return
    # A completion-bias guard is about **durations**: a recent window may not
    # have had time to observe a full cycle. A count metric (story_count, wip,
    # throughput, rounds) is not priced in hours; its own window kind already
    # selects a complete population, so comparing it on p85 hours would be a
    # category error (M8).
    if record["unit"] != "h":
        return
    if "closed_in" in record["window_kinds"] and metric.window_kind != "created":
        return
    values = [
        sample.value for sample in result.samples
        if sample.value is not None
        and (metric.cohort == "all" or sample.cohort == metric.cohort)
    ]
    p85 = _quantile(values, registry.QUANTILES["p85"])
    mature = (
        p85 is not None
        and window.end + timedelta(hours=float(p85)) <= snapshot
    )
    if mature:
        return
    raise QueryError(
        "immature_compare",
        f"{metric.name} compares a completed cohort on "
        f"{metric.window_kind!r}, and the window ends at {iso(window.end)}, "
        f"less than one p85 ({p85 if p85 is not None else 'unmeasured'} h) "
        f"before the snapshot {iso(snapshot)}",
        path=f"metrics[{index}].window_kind",
        hint="compare a completion metric on closed_in, or end the window at "
             "least one p85 before the snapshot",
        snapshot=iso(snapshot), window_end=iso(window.end),
        p85_hours=p85,
    )


def _delta(metric: MetricRequest, left: dict, right: dict,
           group_by: list[str]) -> dict:
    """Align both sides by group key; a missing side is null, never zero."""
    min_n = min(left.get("min_n", 0), right.get("min_n", 0))
    left_rows = {_row_key(row, group_by): row for row in left.get("rows") or []}
    right_rows = {_row_key(row, group_by): row for row in right.get("rows") or []}
    keys = sorted(set(left_rows) | set(right_rows), key=_key_sort)
    aggs = [agg for agg in metric.aggs if agg != "count"]
    columns = list(group_by) + ["n_left", "n_right"]
    for side in ("left", "right"):
        columns.extend(f"{side}_{agg}" for agg in aggs)
    columns.extend(f"delta_{agg}" for agg in aggs)
    rows: list[dict] = []
    for key in keys:
        lrow = left_rows.get(key)
        rrow = right_rows.get(key)
        row: dict = {dim: value for dim, value in zip(group_by, key)}
        row["n_left"] = lrow.get("n") if lrow is not None else None
        row["n_right"] = rrow.get("n") if rrow is not None else None
        for agg in aggs:
            lvalue = lrow.get(agg) if lrow is not None else None
            rvalue = rrow.get(agg) if rrow is not None else None
            row[f"left_{agg}"] = lvalue
            row[f"right_{agg}"] = rvalue
            mature = (
                lrow is not None and rrow is not None
                and (lrow.get("n") or 0) >= min_n
                and (rrow.get("n") or 0) >= min_n
                and lvalue is not None and rvalue is not None
            )
            row[f"delta_{agg}"] = (
                round(float(rvalue) - float(lvalue), 2) if mature else None
            )
        rows.append(row)
    return {
        "n_left": left.get("n") or 0,
        "n_right": right.get("n") or 0,
        "columns": columns,
        "rows": rows,
    }


def _row_key(row: dict, group_by: list[str]) -> tuple:
    return tuple(row.get(dim) for dim in group_by)


def _population_window(reference: dict, doc: Document, court, data,
                       ) -> Window:
    """Resolve ``all``/``previous``/``window`` to explicit bounds (§7.9)."""
    population = reference["population"]
    if population == "window":
        return doc.window
    if population == "previous":
        length = doc.window.end - doc.window.start
        start = doc.window.start - length
        return Window(start=start, end=doc.window.start, days=None,
                      label=f"{iso(start)} to {iso(doc.window.start)}")
    start = _store_floor(court, data, court.snapshot)
    return Window(start=start, end=court.snapshot, days=None,
                  label=f"{iso(start)} to {iso(court.snapshot)}")


def _resolve_reference(doc: Document, court, data, deadline
                       ) -> tuple[dict | None, list, list]:
    """Compute the threshold from the named population with its own ``n``.

    The reference metric's **declared** cohort and default filters define the
    threshold population; the query's dimension filters deliberately do not
    (otherwise a filtered sample could set its own bar). ``reference_n`` is the
    population the threshold was drawn from, ``n`` on each share row is the
    filtered cohort it was counted over.
    """
    if doc.reference is None:
        return None, [], []
    _check_deadline(deadline, "reference")
    reference = doc.reference
    record = registry.METRICS[reference["metric"]]
    window = _population_window(reference, doc, court, data)
    result = query_facts.emit(
        reference["metric"], court, data, (window.start, window.end),
        record["default_window_kind"],
    )
    gaps: list[dict] = []
    caveats: list[str] = []
    if not result.available:
        gaps.append({"metric": reference["metric"], "why": result.reason})
        samples: list = []
    else:
        # the metric's own default filters + cohort, never the query's
        holder = MetricRequest(
            name=reference["metric"],
            aggs=[],
            cohort=record["default_cohort"],
            window_kind=record["default_window_kind"],
            censored=record["default_cohort"] in record["censored_cohorts"],
            filters={
                dim: (dict(spec) if isinstance(spec, dict) else {"eq": spec})
                for dim, spec in record["default_filters"].items()
            },
        )
        samples = _filtered_samples(result.samples, holder)
    values = [sample.value for sample in samples if sample.value is not None]
    value = _quantile(values, reference["quantile"])
    unit = record["unit"]
    out = {
        "metric": reference["metric"],
        "quantile": reference["quantile"],
        "quantile_name": reference["quantile_name"],
        "population": reference["population"],
        "value": value,
        "n": len(samples),
        "unit": unit,
        "basis": _actual_basis(record, court),
        "n_basis": record["n_basis"],
        "window": {"start": iso(window.start), "end": iso(window.end)},
        "cohort": record["default_cohort"],
        "threshold_population": (
            f"{reference['metric']} {record['default_cohort']} "
            f"{reference['population']}, n={len(samples)}"
        ),
        "counted_population": "the block's filtered query cohort",
    }
    if reference["population"] == "window":
        out["circular"] = True
        caveats.append(
            "reference population 'window' is circular: the threshold is drawn "
            "from the same filtered window it is used to count, so a share "
            "near the quantile (≈15% at p85) is arithmetic, not a finding"
        )
    if value is None:
        caveats.append(
            f"reference population '{reference['population']}' has no samples; "
            "share_over is null, never 0"
        )
    return out, gaps, caveats


def _stat_block_base(doc: Document, metric: MetricRequest, record: dict,
                     basis: str, window: Window) -> dict:
    """The shared identity fields of a corr/histogram block."""
    return {
        "metric": metric.name,
        "shape": doc.shape,
        "unit": record["unit"],
        "basis": basis,
        "sample": record["sample"],
        "window_kind": metric.window_kind,
        "window": {"start": iso(window.start), "end": iso(window.end)},
    }


def _corr_block(doc: Document, metric: MetricRequest, record: dict,
                definition: dict, samples: list, eligible: list, court,
                basis: str, window: Window, excluded: dict) -> dict:
    """One pinned pair's r / slope / n (and coverage), grouped or whole."""
    block = _stat_block_base(doc, metric, record, basis, window)
    page_equal, page_note = _page_equal(
        metric, record, doc, explode=doc.exploded,
    )
    if definition["id"] == "size_wait":
        page_equal = False
        page_note = (
            "size_wait is a registry-defined pair; the page's own size "
            "correlation is size vs cycle (rules.pr_size), not size vs the "
            "first-review wait, so there is no page-equal counterpart"
        )
    block.update({
        "pair": definition["id"],
        # the pair's units, not a second copy of the pair catalogue: describe
        # shapes carries the labels and the full population
        "units": {"x": definition["x"]["unit"], "y": definition["y"]["unit"]},
        "slope_key": definition["slope_key"],
        "slope_unit": definition["slope_unit"],
        "definition": definition["definition"],
        "exclusions": list(definition["exclusions"]),
        "cohort": metric.cohort,
        "min_n": _effective_min_n(metric, record, doc),
        "n_basis": record["n_basis"],
        "page_equal": page_equal,
        "coverage_reported": bool(definition["coverage"]),
        "fanout": list(doc.fanout),
    })
    if excluded:
        block["excluded"] = dict(excluded)
    if page_note:
        block["page_equal_note"] = page_note

    min_n = block["min_n"]
    slope_key = definition["slope_key"]
    scale = definition["slope_scale"]
    columns = list(doc.group_by) + ["n", "r", slope_key]
    if definition["coverage"]:
        columns.append("coverage")

    groups: dict[tuple, list] = {}
    for sample in samples:
        groups.setdefault(_group_key(sample, doc.group_by), []).append(sample)
    if not doc.group_by:
        groups.setdefault((), [])
    eligible_groups: dict[tuple, list] = {}
    for sample in eligible:
        eligible_groups.setdefault(_group_key(sample, doc.group_by), []).append(sample)

    # every group that has an eligible sample but no sized one is still a group
    # (n=0, coverage 0) — the missing subset is shown, never dropped
    for key in eligible_groups:
        groups.setdefault(key, [])

    rows: list[dict] = []
    suppressed_rows: list[dict] = []
    for key, group in groups.items():
        xs = [sample.value for sample in group if sample.value is not None]
        ys = [sample.dims.get(query_facts.PAIR_Y) for sample in group]
        pairs = [
            (float(x), float(y)) for x, y in zip(xs, ys) if y is not None
        ]
        count = len(pairs)
        r = _pearson_pairs(pairs)
        slope = _slope_pairs(pairs, scale)
        coverage = (
            round(count / len(eligible_groups.get(key) or ()), 3)
            if eligible_groups.get(key) else None
        )
        row: dict = {dim: value for dim, value in zip(doc.group_by, key)}
        row["n"] = count
        row["r"] = r
        row[slope_key] = slope
        if definition["coverage"]:
            row["coverage"] = coverage
        if count < min_n:
            row["suppressed"] = True
            row["reason"] = f"n={count} below min_n={min_n}"
            suppressed_rows.append(row)
        else:
            if r is None:
                row["degenerate"] = True
                row["reason"] = "no variance to correlate"
            rows.append(row)

    _validate_order_by(doc.order_by, columns, "order_by")
    _sort_rows(rows, doc.order_by, doc.group_by)
    _sort_rows(suppressed_rows, doc.order_by, doc.group_by)
    rows_total = len(rows) + len(suppressed_rows)
    kept_real = rows[:doc.limit]
    capacity = max(0, doc.limit - len(kept_real))
    kept_suppressed = suppressed_rows[:min(3, capacity)]
    kept = kept_real + kept_suppressed
    block.update({
        "rows_total": rows_total,
        "rows_returned": len(kept),
        "suppressed_omitted": len(suppressed_rows) - len(kept_suppressed),
        "columns": [name for name in columns if name in (kept[0] if kept else {})]
        or columns,
        "rows": kept,
    })
    block["truncated"] = bool(len(rows) > doc.limit
                              or block["suppressed_omitted"] > 0)
    if not doc.group_by and kept:
        # the ungrouped answer, mirrored for the common single-row read; the
        # trim guard nulls these if a byte squeeze empties the row list
        for name in ("n", "r", slope_key, "coverage"):
            if name in kept[0]:
                block[name] = kept[0][name]
    return block


def _pearson_pairs(pairs: list[tuple[float, float]]) -> float | None:
    """Pearson r — ``rules._pearson``'s arithmetic, on the pinned pair."""
    if len(pairs) < 3:
        return None
    xs = [x for x, _ in pairs]
    ys = [y for _, y in pairs]
    mean_x = sum(xs) / len(xs)
    mean_y = sum(ys) / len(ys)
    cov = sum((x - mean_x) * (y - mean_y) for x, y in pairs)
    var_x = sum((x - mean_x) ** 2 for x in xs)
    var_y = sum((y - mean_y) ** 2 for y in ys)
    if var_x <= 0 or var_y <= 0:
        return None
    return round(cov / math.sqrt(var_x * var_y), 3)


def _slope_pairs(pairs: list[tuple[float, float]], scale: int) -> float | None:
    """The marginal hours per x, scaled to the pair's named unit."""
    if len(pairs) < 3:
        return None
    xs = [x for x, _ in pairs]
    ys = [y for _, y in pairs]
    mean_x = sum(xs) / len(xs)
    mean_y = sum(ys) / len(ys)
    variance = sum((x - mean_x) ** 2 for x in xs)
    if variance <= 0:
        return None
    slope = sum((x - mean_x) * (y - mean_y) for x, y in pairs) / variance
    return round(slope * scale, 2)


def _histogram_block(doc: Document, metric: MetricRequest, record: dict,
                     bins: str, court, data, sizes) -> dict:
    """The page's versioned PR-size histogram block (§7.9)."""
    definition = registry.HISTOGRAMS[bins]
    result = query_facts.pr_size_histogram(
        court, (doc.window.start, doc.window.end), sizes, bins,
    )
    block = {
        "metric": metric.name,
        "shape": doc.shape,
        "histogram": bins,
        "label": definition["label"],
        "unit": definition["unit"],
        "basis": "count",
        "sample": "pr",
        "cohort": "all",
        "window_kind": "created",
        "window": {"start": iso(doc.window.start), "end": iso(doc.window.end)},
        "population": definition["population"],
        "definition": definition["definition"],
        "source": definition["source"],
        "page": "rules.pr_size_distribution",
        "page_equal": True,
        "n": result["n"],
        "eligible": result["eligible"],
        "coverage": result["coverage"],
        "edges": result["edges"],
        "counts": result["counts"],
        "under": result["under"],
        "over": result["over"],
        "max": result["max"],
        "available": result["available"],
    }
    if not result["available"]:
        block["reason"] = result["reason"]
    return block


def _execute_metrics(doc: Document, court, data, deadline, *,
                     sizes: dict[str, dict] | None = None,
                     reference: dict | None = None) -> tuple[list, list, list]:
    blocks: list[dict] = []
    gaps: list[dict] = []
    caveats: list[str] = []
    ctx = None
    for metric in doc.metrics:
        _check_deadline(deadline, f"metric:{metric.name}")
        record = registry.METRICS[metric.name]
        statistic = _stat_name(metric)
        if statistic is not None:
            _check_deadline(deadline, f"stat:{metric.name}")
            if statistic == "histogram":
                bins = metric.aggs[0].partition(":")[2] or record["histograms"][0]
                block = _histogram_block(doc, metric, record, bins, court, data,
                                         sizes)
                if not block["available"]:
                    gaps.append({"metric": metric.name, "why": block["reason"]})
                blocks.append(block)
                _check_deadline(deadline, f"histogram:{metric.name}")
                continue
            pair_id = (
                metric.aggs[0].partition(":")[2] or record["pairs"][0]
            )
            definition = registry.CORR_PAIRS[pair_id]
            result = query_facts.emit_pair(
                pair_id, court, data, (doc.window.start, doc.window.end),
                metric.window_kind, sizes=sizes,
            )
            if not result.available:
                gaps.append({"metric": metric.name, "why": result.reason})
                blocks.append({
                    "metric": metric.name,
                    "shape": doc.shape,
                    "pair": pair_id,
                    "available": False,
                    "reason": result.reason,
                })
                continue
            if ctx is None:
                ctx = query_facts.context(court, data)
            wanted = _used_dimensions(metric, doc)
            for collection in (result.samples, result.eligible):
                if "epic" in wanted:
                    query_facts.enrich_epic(collection, record["sample"], ctx)
                if "sprint" in wanted:
                    query_facts.enrich_sprint(collection, record["sample"], ctx)
                if wanted & registry.ABSENCE_DIMENSIONS:
                    query_facts.attach_absence(
                        collection, record["sample"], ctx,
                    )
                _attach_cohort_dims(collection, doc.cohort_names, ctx)
            samples = _filtered_samples(result.samples, metric)
            eligible = _filtered_samples(result.eligible, metric)
            actual_basis = _actual_basis(record, court)
            if record["basis"] == "business" and actual_basis == "wall":
                caveat = (
                    f"{metric.name}: no business-hours calendar; values are "
                    "wall-clock hours"
                )
                if caveat not in caveats:
                    caveats.append(caveat)
            block = _corr_block(
                doc, metric, record, definition, samples, eligible, court,
                actual_basis, doc.window, result.excluded,
            )
            if definition["coverage"]:
                coverage = block.get("coverage")
                if coverage is not None and coverage < 1:
                    caveats.append(
                        f"{pair_id}: changed lines were captured for "
                        f"{block.get('n')} of {len(eligible)} eligible PRs "
                        f"(coverage {coverage}); r is over the sized subset, "
                        "not the whole population"
                    )
                if block.get("n") == 0:
                    gaps.append({
                        "metric": metric.name,
                        "why": "no eligible PR carries a captured diff size",
                    })
            blocks.append(block)
            _check_deadline(deadline, f"corr:{metric.name}")
            continue
        result = query_facts.emit(
            metric.name, court, data, (doc.window.start, doc.window.end),
            metric.window_kind, clip=doc.clip,
        )
        if not result.available:
            gaps.append({"metric": metric.name, "why": result.reason})
            blocks.append({
                "metric": metric.name,
                "shape": doc.shape,
                "available": False,
                "reason": result.reason,
            })
            continue
        if ctx is None:
            ctx = query_facts.context(court, data)
        wanted = _used_dimensions(metric, doc)
        if "epic" in wanted:
            query_facts.enrich_epic(result.samples, record["sample"], ctx)
        if "sprint" in wanted:
            query_facts.enrich_sprint(result.samples, record["sample"], ctx)
        if wanted & registry.ABSENCE_DIMENSIONS:
            query_facts.attach_absence(result.samples, record["sample"], ctx)
        _attach_cohort_dims(result.samples, doc.cohort_names, ctx)

        samples = _filtered(result, metric)
        straddling = _straddling(samples, doc.window, metric.window_kind)
        for dim in doc.exploded:
            samples = _explode(samples, dim, ctx)
        actual_basis = _actual_basis(record, court)
        if record["basis"] == "business" and actual_basis == "wall":
            caveat = f"{metric.name}: no business-hours calendar; values are wall-clock hours"
            if caveat not in caveats:
                caveats.append(caveat)
        if doc.shape == "aggregate":
            block = _aggregate_block(doc, metric, record, samples, court,
                                     actual_basis, doc.window,
                                     straddling=straddling, explode=doc.exploded,
                                     reference=reference)
        else:
            block = _series_block(doc, metric, record, samples, court, data,
                                  actual_basis, straddling=straddling,
                                  explode=doc.exploded)
        pending = query_facts.pending_dimensions(wanted, ctx)
        if pending:
            block["pending"] = True
            for gap in pending:
                if gap not in gaps:
                    gaps.append(gap)
        blocks.append(block)
        _check_deadline(deadline, f"aggregate:{metric.name}")
    _check_deadline(deadline, "blocks")
    return blocks, gaps, caveats


def _used_dimensions(metric: MetricRequest, doc: Document) -> set[str]:
    """The **registry** dimensions the metric needs enriched.

    A cohort name is a refinement of a registry dimension, so the joiner is
    asked for the base: ``sprint_member`` needs the sprint history exactly like
    ``sprint`` did.
    """
    used: set[str] = set()
    for dim in set(metric.filters) | set(doc.group_by):
        resolved, meta = resolve_dimension(dim)
        name = meta["base"] if meta is not None else resolved
        if name in registry.DIMENSIONS:
            used.add(name)
    return used


def _attach_cohort_dims(samples: list, names: list[str], ctx=None) -> None:
    """Materialise the primary/current/now cohort names on every sample.

    A **membership** cohort keeps no single value: it is matched as a set by
    filters and exploded from its ``values`` list when grouped, so it is
    deliberately not attached here. ``sprint_current`` is the store's own
    "still attached" fact, read from the shared membership map.
    """
    wanted = [
        name for name in names
        if name in COHORT_DIMENSIONS
        and COHORT_DIMENSIONS[name]["cohort"] != "member"
    ]
    if not wanted:
        return
    memberships = getattr(ctx, "memberships", {}) or {}
    for sample in samples:
        for name in wanted:
            meta = COHORT_DIMENSIONS[name]
            key = meta.get("membership_key")
            if key:
                ticket = sample.dims.get("ticket")
                sample.dims[name] = (memberships.get(ticket) or {}).get(key)
            else:
                sample.dims[name] = sample.dims.get(meta["values"])


def _explode(samples: list, dim: str, ctx) -> list:
    """Repeat a multi-valued sample once per value of ``dim`` (§11.1).

    The ``sample_id`` is **not** changed: ``count_distinct`` under explode must
    count the distinct samples behind the join, not the repeated rows (which is
    why only it is legal here). A sample with no value keeps one row, so the
    "no epic"/"no sprint" group is stated rather than silently dropped.

    prd/100: a membership cohort (``sprint_member``/``epic_member``) explodes
    its own history list, so the group is the *population*, not the field.
    """
    meta = COHORT_DIMENSIONS.get(dim)
    base = meta["base"] if meta is not None else dim
    values_key = (
        meta["values"] if meta is not None and meta["cohort"] == "member"
        else f"{base}s"
    )
    out: list = []
    for sample in samples:
        values = sample.dims.get(values_key) or ()
        if not values:
            out.append(sample)
            continue
        for value in values:
            dims = dict(sample.dims)
            dims[dim] = value
            if base == "epic":
                dims["epic_state"] = (
                    (ctx.epic_objects.get(value) or {}).get("state") or "missing"
                )
            out.append(replace(sample, dims=dims))
    return out


# --------------------------------------------------------------------------- #
# S5 rows
# --------------------------------------------------------------------------- #
def _execute_rows(doc: Document, court, data, threads,
                  ) -> tuple[list, list, list]:
    ctx = query_facts.context(court, data)
    window = None if doc.window.omitted else (doc.window.start, doc.window.end)
    if doc.timeline:
        rows = _story_timeline(data, window)
        anchor = "ts"
    else:
        rows = query_facts.entity_rows(
            doc.entity, court, data, window=window, ctx=ctx, threads=threads,
        )
        anchor = registry.ENTITY_META[doc.entity]["anchor"]
        if window is not None and anchor is not None:
            rows = [
                row for row in rows
                if _in_time_window(row.get(anchor), window)
            ]
    types = (
        {name: spec["type"] for name, spec in registry.entity_fields(doc.entity).items()}
        if not doc.timeline else {name: "string" for name in TIMELINE_FIELDS}
    )
    if doc.timeline:
        types["ts"] = "timestamp"
    rows = [row for row in rows if _row_matches(row, doc.where, types)]
    if doc.filters:
        rows = [
            row for row in rows if _row_filter_matches(row, doc.filters)
        ]
    rows_total = len(rows)
    _order_rows(rows, doc.order_by, registry.ENTITY_META[doc.entity]["key"],
                timeline=doc.timeline, types=types)
    offset = min(doc.offset, rows_total)
    kept = rows[offset:offset + doc.limit]
    projected = [
        {name: row.get(name) for name in doc.fields} for row in kept
    ]
    block = {
        "entity": doc.entity,
        "shape": "rows",
        "window": doc.window.as_dict(),
        "fields": list(doc.fields),
        "columns": list(doc.fields),
        "rows_total": rows_total,
        "rows_returned": len(projected),
        "offset": offset,
        "truncated": rows_total > offset + len(projected),
        "rows": projected,
    }
    if block["truncated"]:
        block["next_offset"] = offset + len(projected)
        block["has_more"] = True
    if doc.timeline:
        block["timeline"] = True
        block["order"] = "ts ascending"
    gaps: list[dict] = []
    caveats: list[str] = []
    used = set(doc.where) | set(doc.fields)
    pending = query_facts.pending_dimensions(used, ctx)
    if pending:
        block["pending"] = True
        gaps.extend(pending)
    return [block], gaps, caveats


def _story_timeline(data, window) -> list[dict]:
    rows: list[dict] = []
    for story in (data.stories if data is not None else ()):
        for event in story.events:
            stamp = event.get("_ts")
            if window is not None and not _in_time_window(stamp, window):
                continue
            rows.append({
                "ts": iso(stamp),
                "activity": event.get("activity"),
                "actor": event.get("actor"),
                "state": (event.get("attributes") or {}).get("to_status"),
            })
    rows.sort(key=lambda row: (row["ts"] or "", row["activity"] or "",
                               row["actor"] or "", row["state"] or ""))
    return rows


def _in_time_window(value, window: tuple[datetime, datetime]) -> bool:
    stamp = _parse_timestamp(value)
    return stamp is not None and window[0] <= stamp <= window[1]


def _parse_timestamp(value) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    try:
        return to_naive_utc(value)
    except (TypeError, ValueError):
        return None


def _row_matches(row: dict, where: dict, types: dict | None = None) -> bool:
    types = types or {}
    for field, spec in where.items():
        value = row.get(field)
        if "eq" in spec:
            if types.get(field) == "timestamp":
                stamp, wanted = _parse_timestamp(value), _parse_timestamp(spec["eq"])
                if stamp is None or wanted is None or stamp != wanted:
                    return False
            elif value != spec["eq"]:
                return False
        elif "in" in spec:
            if types.get(field) == "timestamp":
                stamp = _parse_timestamp(value)
                wanted = {_parse_timestamp(item) for item in spec["in"]}
                if stamp is None or stamp not in wanted:
                    return False
            elif value not in spec["in"]:
                return False
        else:
            bounds = spec.get("range") or {}
            if value is None:
                return False
            if types.get(field) == "timestamp":
                # timestamps compare as instants; a numeric bound was rejected
                # by the validator, so both sides are ISO strings
                stamp = _parse_timestamp(value)
                if stamp is None:
                    return False
                parsed = {key: _parse_timestamp(bound)
                          for key, bound in bounds.items()}
                if any(bound is None for bound in parsed.values()):
                    return False
                if "gte" in parsed and stamp < parsed["gte"]:
                    return False
                if "gt" in parsed and stamp <= parsed["gt"]:
                    return False
                if "lte" in parsed and stamp > parsed["lte"]:
                    return False
                if "lt" in parsed and stamp >= parsed["lt"]:
                    return False
                continue
            try:
                number = float(value)
            except (TypeError, ValueError):
                return False
            if "gte" in bounds and number < bounds["gte"]:
                return False
            if "gt" in bounds and number <= bounds["gt"]:
                return False
            if "lte" in bounds and number > bounds["lte"]:
                return False
            if "lt" in bounds and number >= bounds["lt"]:
                return False
    return True


def _order_rows(rows: list[dict], order_by: list[str], key: str, *,
                timeline: bool = False, types: dict | None = None) -> None:
    """Order by ``order_by``, then break ties on the entity key (§7.5).

    A timeline is chronological. Otherwise a timestamp or a number is
    newest/largest first (top-N), a string ascending. The entity key is the
    **least** significant key: Python's sort is stable, so it is applied first
    and the caller's ordering passes are applied on top of it — the reverse
    would make the entity key the primary order and silently ignore
    ``order_by``.
    """
    types = types or {}
    rows.sort(key=lambda row: _sortable(row.get(key)))
    for name in reversed(order_by):
        kind = types.get(name)
        if timeline:
            rows.sort(key=lambda row: _sortable(row.get(name)))
        elif kind == "timestamp":
            rows.sort(key=lambda row: (
                row.get(name) is None, _descending(_sortable(row.get(name))),
            ))
        elif kind in {"number", "integer"}:
            rows.sort(key=lambda row: (row.get(name) is None, -_number(row.get(name))))
        else:
            numeric = any(
                isinstance(row.get(name), (int, float))
                and not isinstance(row.get(name), bool)
                for row in rows
            )
            if numeric:
                rows.sort(
                    key=lambda row: (row.get(name) is None, -_number(row.get(name))),
                )
            else:
                rows.sort(
                    key=lambda row: (row.get(name) is None, _sortable(row.get(name))),
                )


def _descending(text: str) -> tuple:
    """Sort ISO timestamps newest first without parsing them."""
    return tuple(-ord(char) for char in text)


def _number(value) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _sortable(value) -> str:
    return "" if value is None else str(value)



def _actual_basis(record: dict, court) -> str:
    if record["basis"] == "business":
        return "business" if getattr(court, "calendar", None) is not None else "wall"
    return record["basis"]


def _normalized_filters(values: dict) -> dict:
    return {
        dim: (dict(spec) if isinstance(spec, dict) else {"eq": spec})
        for dim, spec in (values or {}).items()
    }


def _page_equal(metric: MetricRequest, record: dict, doc: Document,
                *, explode: list | tuple = ()) -> tuple[bool, str | None]:
    """Is this block literally the page's number, or a slice of it? (M1)

    One definition for every block. True only when the metric has a page
    counterpart **and** the block keeps the page's population: the default
    cohort, the default window kind, the default filters (never a user slice),
    no grouping, no explosion, no clipping, **and every aggregate it asks for
    is one the page renders** (``PAGE_EQUAL_AGGS``). A censored cohort is not a
    page number. ``size_wait`` is handled by the correlation block itself (the
    page's size correlation is vs cycle).
    """
    if doc.clip:
        return False, (
            "clipped to the window: only the hours inside it are priced, "
            "the page prices whole episodes"
        )
    if explode:
        return False, (
            "exploded join: multi-valued samples are repeated, count_distinct "
            "is the only exact aggregate"
        )
    if doc.group_by:
        return False, (
            "grouped slice: the page's number is the whole population, not "
            f"the {', '.join(doc.group_by)} groups"
        )
    if metric.cohort != record["default_cohort"]:
        return False, (
            f"cohort {metric.cohort!r} is not the page's default "
            f"{record['default_cohort']!r} population"
        )
    if metric.censored:
        return False, "censored cohort: the page's number is not a censored sample"
    if metric.window_kind != record["default_window_kind"]:
        return False, (
            f"window kind {metric.window_kind!r} selects a different "
            f"population from the page's created cohort "
            f"({record['default_window_kind']!r})"
        )
    if metric.filters != _normalized_filters(record["default_filters"]):
        return False, (
            "filtered slice: the page's number is the unfiltered cohort"
        )
    allowed = PAGE_EQUAL_AGGS.get(metric.name, frozenset())
    extra = [
        agg for agg in metric.aggs
        if agg not in registry.STAT_AGGREGATES and agg not in allowed
    ]
    if extra:
        rendered = ", ".join(sorted(allowed)) or "no plain aggregate"
        return False, (
            f"{metric.name} {', '.join(extra)} has no page equivalent: "
            f"{registry.PAGE_COMPUTES.get(metric.name, record['computes'])} "
            f"renders {rendered} only"
        )
    return True, None


def _base_block(metric: MetricRequest, record: dict, doc: Document, basis: str,
                *, explode: list | tuple = (),
                window: Window | None = None) -> dict:
    shown = window or doc.window
    clipped = bool(doc.clip)
    exploded = bool(explode)
    page_equal, page_note = _page_equal(metric, record, doc, explode=explode)
    block = {
        "metric": metric.name,
        "shape": doc.shape,
        "unit": record["unit"],
        "basis": basis,
        "sample": record["sample"],
        "cohort": metric.cohort,
        "censored": metric.censored,
        "window_kind": metric.window_kind,
        "window": {"start": iso(shown.start), "end": iso(shown.end)},
        "clip": clipped,
        "page_equal": page_equal,
        "fanout": list(doc.fanout),
        "min_n": _effective_min_n(metric, record, doc),
        "n_basis": "joined_rows" if exploded else record["n_basis"],
    }
    if page_note:
        block["page_equal_note"] = page_note
    return block


def _effective_min_n(metric: MetricRequest, record: dict, doc: Document) -> int:
    return int(doc.min_n if doc.min_n is not None else record["min_n"])


def _straddling(samples: list, window: Window, kind: str) -> int | None:
    if kind != "overlapped":
        return None
    return sum(
        1 for sample in samples
        if (sample.start is not None and sample.start < window.start)
        or (sample.end is not None and sample.end > window.end)
    )


def _epic_group_name(dims: list[str]) -> str | None:
    """The grouped name whose population is an epic (``epic`` or a cohort)."""
    for name in dims:
        resolved, meta = resolve_dimension(name)
        if (meta["base"] if meta is not None else resolved) == "epic":
            return name
    return None


def _epic_state(samples: list) -> str:
    for sample in samples:
        value = sample.dims.get("epic_state")
        if value is not None:
            return value
    return "missing"


def _aggregate_block(doc: Document, metric: MetricRequest, record: dict,
                     samples: list, court, basis: str, window: Window,
                     *, straddling: int | None = None,
                     explode: list | tuple = (),
                     reference: dict | None = None) -> dict:
    block = _base_block(metric, record, doc, basis, explode=explode,
                        window=window)
    reference_value = reference["value"] if reference is not None else None
    if "share_over" in metric.aggs:
        if reference is None:  # pragma: no cover - validation rejects first
            raise ValueError("share_over without a reference")
        block.update({
            "reference_value": reference["value"],
            "reference_n": reference["n"],
            "reference_metric": reference["metric"],
            "reference_quantile": reference["quantile_name"],
            "reference_population": reference["population"],
            "threshold_population": reference["threshold_population"],
            "counted_population": (
                f"{metric.name} {metric.cohort} in {doc.window.label}"
                + (", filtered" if metric.filters else "")
            ),
            "threshold_circular": bool(reference.get("circular")),
        })
    if straddling is not None:
        block["straddling_n"] = straddling
    min_n = block["min_n"]
    columns = _columns(doc.group_by, metric.aggs, doc.group_by)
    epic_group = _epic_group_name(doc.group_by)
    if epic_group is not None:
        columns.insert(columns.index(epic_group) + 1, "epic_state")

    groups: dict[tuple, list] = {}
    if doc.group_by:
        for sample in samples:
            groups.setdefault(_group_key(sample, doc.group_by), []).append(sample)
    else:
        groups[()] = list(samples)

    all_rows: list[dict] = []
    suppressed_rows: list[dict] = []
    for key, group in groups.items():
        values, suppressed, _has_numbers = _aggregate(
            group, metric.aggs, min_n, metric.window_kind,
            reference_value=reference_value,
        )
        row: dict = {}
        for dim, value in zip(doc.group_by, key):
            row[dim] = value
        if epic_group is not None:
            row["epic_state"] = _epic_state(group)
        row.update({k: v for k, v in values.items() if k not in row})
        if suppressed:
            row["suppressed"] = True
            row["reason"] = f"n={len(group)} below min_n={min_n}"
            suppressed_rows.append(row)
        else:
            all_rows.append(row)

    _validate_order_by(doc.order_by, columns, "order_by")
    _sort_rows(all_rows, doc.order_by, doc.group_by)
    _sort_rows(suppressed_rows, doc.order_by, doc.group_by)

    rows_total = len(all_rows) + len(suppressed_rows)
    limit = doc.limit
    kept_real = all_rows[:limit]
    capacity = max(0, limit - len(kept_real))
    kept_suppressed = suppressed_rows[:min(3, capacity)]
    suppressed_omitted = len(suppressed_rows) - len(kept_suppressed)
    rows = kept_real + kept_suppressed

    block.update({
        "rows_total": rows_total,
        "rows_returned": len(rows),
        "suppressed_omitted": suppressed_omitted,
        "columns": [name for name in columns if name in (rows[0] if rows else {})]
        or columns,
        "rows": rows,
    })
    block["truncated"] = bool(
        len(all_rows) > limit or suppressed_omitted > 0
    )
    return block


def _series_block(doc: Document, metric: MetricRequest, record: dict,
                  samples: list, court, data, basis: str,
                  *, straddling: int | None = None,
                  explode: list | tuple = ()) -> dict:
    if doc.bucket in registry.FOLDED_BUCKETS:
        # A folded axis is not a time bucket: positions, not intervals, and it
        # can never reach the 60-point cap, so the budget path is not entered.
        return _folded_series_block(
            doc, metric, record, samples, basis,
            straddling=straddling, explode=explode,
        )
    block = _base_block(metric, record, doc, basis, explode=explode)
    block["bucket"] = doc.bucket
    block["gap"] = doc.gap
    if straddling is not None:
        block["straddling_n"] = straddling
    min_n = block["min_n"]
    columns = _columns(doc.group_by, metric.aggs, doc.group_by)
    epic_group = _epic_group_name(doc.group_by)
    _validate_order_by(doc.order_by, columns, "order_by")
    buckets = _buckets(doc.window, doc.bucket, court, data)
    if not buckets:
        raise QueryError(
            "bad_window", "no bucket covers this window", path="bucket",
            valid=list(registry.BUCKETS),
        )
    if len(buckets) > MAX_POINTS:
        raise _budget_points(doc.bucket, len(buckets))

    partial_first = _bucket_partial(buckets[0], doc.window)
    partial_last = _bucket_partial(buckets[-1], doc.window)

    groups: dict[tuple, list] = {}
    if doc.group_by:
        for sample in samples:
            groups.setdefault(_group_key(sample, doc.group_by), []).append(sample)
    else:
        groups[()] = list(samples)

    series: list[dict] = []
    for key, group in groups.items():
        points: list[dict] = []
        for bucket in buckets:
            selected: list = []
            for sample in group:
                stamp = sample.timestamp_for(metric.window_kind)
                if stamp is None:
                    continue
                if bucket["start"] <= stamp and (
                    stamp <= bucket["end"] if not bucket["exclusive"]
                    else stamp < bucket["end"]
                ):
                    selected.append(sample)
            values, suppressed, _has_numbers = _aggregate(
                selected, metric.aggs, min_n, metric.window_kind,
            )
            empty = not selected
            if empty and doc.gap == "drop":
                continue
            point = {
                "start": iso(bucket["start"]),
                "end": iso(bucket["end"]),
                "n": values.get("n", 0),
            }
            if bucket.get("label") is not None:
                point["label"] = bucket["label"]
            for agg in metric.aggs:
                if agg == "count":
                    continue
                point[agg] = 0.0 if (empty and doc.gap == "zero") else values.get(agg)
            partial = _bucket_partial(bucket, doc.window)
            if partial:
                point["partial"] = True
            points.append(point)
        group_row = {dim: value for dim, value in zip(doc.group_by, key)}
        if epic_group is not None:
            group_row["epic_state"] = _epic_state(group)
        series.append({
            "group": group_row,
            "points_total": len(points),
            "points_returned": len(points),
            "points": points,
        })

    _order_series_groups(
        series, groups, doc, metric, min_n, doc.order_by or [],
    )

    series_total = len(series)
    series = series[:doc.limit]
    block.update({
        "series_total": series_total,
        "series_returned": len(series),
        "partial_first": partial_first,
        "partial_last": partial_last,
        "series": series,
    })
    block["truncated"] = series_total > len(series)
    block["points_total"] = sum(row["points_total"] for row in series)
    block["points_returned"] = sum(row["points_returned"] for row in series)
    return block


def _folded_series_block(doc: Document, metric: MetricRequest, record: dict,
                         samples: list, basis: str,
                         *, straddling: int | None = None,
                         explode: list | tuple = ()) -> dict:
    """prd/103: one point per recurring position, no interval list.

    A sample enters position ``p`` iff its ``window_kind`` timestamp falls
    inside the window and ``position_of(stamp) == p`` — one predicate, one
    pass. Every such sample lands in exactly one position, so the folded ``n``
    sums to the metric's window total. Points carry ``monthday`` /
    ``monthweek``, ``label``, ``days``, ``business_days``, ``months`` and the
    aggregates, and **never** ``start``/``end`` or ``partial``: a fold has no
    single interval to draw as time.
    """
    unit = doc.bucket
    block = _base_block(metric, record, doc, basis, explode=explode)
    block["bucket"] = unit
    block["gap"] = doc.gap
    if straddling is not None:
        block["straddling_n"] = straddling
    block["bucket_axis"] = _bucket_axis(unit)
    min_n = block["min_n"]
    columns = _columns(doc.group_by, metric.aggs, doc.group_by)
    epic_group = _epic_group_name(doc.group_by)
    # `order_by` may name the position key: it orders the points (ascending,
    # the only meaningful order for a fold) and the groups stay ordered by
    # their own totals. The default is position order, never "bucket start".
    group_order = [name for name in doc.order_by if name != unit]
    _validate_order_by(doc.order_by, [*columns, unit], "order_by")

    positions = _folded_buckets(doc.window, unit)

    groups: dict[tuple, list] = {}
    if doc.group_by:
        for sample in samples:
            groups.setdefault(_group_key(sample, doc.group_by), []).append(sample)
    else:
        groups[()] = list(samples)

    series: list[dict] = []
    for key, group in groups.items():
        by_position: dict[int, list] = {}
        for sample in group:
            stamp = sample.timestamp_for(metric.window_kind)
            if stamp is None:
                continue
            if stamp < doc.window.start or stamp > doc.window.end:
                continue
            by_position.setdefault(position_of(unit, stamp), []).append(sample)
        points: list[dict] = []
        for row in positions:
            selected = by_position.get(row["position"], [])
            values, _suppressed, _has_numbers = _aggregate(
                selected, metric.aggs, min_n, metric.window_kind,
            )
            empty = not selected
            if empty and doc.gap == "drop":
                continue
            point = {
                unit: row["position"],
                "label": folded_label(unit, row["position"]),
                "days": row["days"],
                "business_days": row["business_days"],
                "months": row["months"],
                "n": values.get("n", 0),
            }
            for agg in metric.aggs:
                if agg == "count":
                    continue
                point[agg] = 0.0 if (empty and doc.gap == "zero") else values.get(agg)
            points.append(point)
        group_row = {dim: value for dim, value in zip(doc.group_by, key)}
        if epic_group is not None:
            group_row["epic_state"] = _epic_state(group)
        series.append({
            "group": group_row,
            "points_total": len(points),
            "points_returned": len(points),
            "points": points,
        })

    _order_series_groups(series, groups, doc, metric, min_n, group_order)

    series_total = len(series)
    series = series[:doc.limit]
    block.update({
        "series_total": series_total,
        "series_returned": len(series),
        "series": series,
    })
    block["truncated"] = series_total > len(series)
    block["points_total"] = sum(row["points_total"] for row in series)
    block["points_returned"] = sum(row["points_returned"] for row in series)
    return block


def _order_series_groups(series: list[dict], groups: dict, doc: Document,
                         metric: MetricRequest, min_n: int,
                         order_by: list[str]) -> None:
    """Order the series rows by a group's own totals, ties on the group key."""
    if order_by:
        for series_row in series:
            key = tuple(series_row["group"].get(d) for d in doc.group_by)
            totals = _aggregate(
                groups[key] if doc.group_by else groups[()],
                metric.aggs, min_n, metric.window_kind,
            )[0]
            series_row["_order"] = {**series_row["group"], **totals}
        series.sort(key=lambda r: _series_order(r["_order"], order_by, doc.group_by))
        for row in series:
            row.pop("_order", None)
    else:
        series.sort(key=lambda r: tuple(str(r["group"].get(d) or "") for d in doc.group_by))


def _series_order(values: dict, order_by: list[str], group_by: list[str]) -> tuple:
    parts: list = []
    for name in order_by:
        value = values.get(name)
        if name in NUMERIC_AGGREGATES:
            parts.append((value is None, -(float(value)) if value is not None else 0.0))
        else:
            parts.append((value is None, str(value or "")))
    parts.extend((str(values.get(dim) or ""),) for dim in group_by)
    return tuple(parts)


def _bucket_partial(bucket: dict, window: Window) -> bool:
    if bucket["start"] < window.start:
        return True
    if bucket.get("exclusive", True):
        return bucket["end"] > window.end
    return bucket["end"] > window.end


def _folded_axis(envelope: dict) -> bool:
    """True when every series block of the envelope is a folded axis."""
    blocks = envelope.get("blocks") or []
    return bool(blocks) and all(
        (block.get("bucket_axis") or {}).get("kind") == "folded"
        for block in blocks
    )


def _check_deadline(deadline: float | None, stage: str) -> None:
    if deadline is None:
        return
    import time
    if time.monotonic() > deadline:
        raise QueryError(
            "deadline_exceeded",
            "the query exceeded the 2 s server budget",
            status=503, path=stage,
            hint="cooperative deadline: retry once the bundle is warm",
        )


# --------------------------------------------------------------------------- #
# canonical form, byte accounting and the aggregate trim
# --------------------------------------------------------------------------- #
def needs_pr_sizes(document: dict) -> bool:
    """True when the document reads ``load_pr_sizes`` (S9 size statistics).

    The app uses this to load the optional diff-size map lazily: a plain
    aggregate never pays for it, and a size query cannot silently see an empty
    map. Defensive because it runs before validation, on a model-shaped body.
    """
    metrics = document.get("metrics") if isinstance(document, dict) else None
    if not isinstance(metrics, list):
        return False
    for item in metrics:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        aggs = item.get("aggs")
        if not isinstance(aggs, list):
            continue
        record = registry.METRICS.get(name) if isinstance(name, str) else None
        for agg in aggs:
            if not isinstance(agg, str):
                continue
            base, _sep, argument = agg.partition(":")
            if base == "histogram":
                return True
            if base in {"corr", "slope"} and record is not None:
                chosen = argument or (record["pairs"][0]
                                      if record["pairs"] else None)
                if chosen == "size_wait":
                    return True
    return False


def canonical(document: dict) -> str:
    """A stable serialisation for the result cache key (§9.6)."""
    return json.dumps(document, sort_keys=True, separators=(",", ":"), default=str)


def json_bytes(payload: dict) -> int:
    return len(json.dumps(
        payload, separators=(",", ":"), ensure_ascii=False, default=str,
    ).encode("utf-8"))


def _is_statistic_block(block: dict) -> bool:
    if block.get("pair") or block.get("histogram"):
        return True
    columns = block.get("columns") or ()
    return "share" in columns or "over" in columns


def _budget_hint(envelope: dict) -> str:
    """Name what actually has to give (M9), not just 'fewer metrics'."""
    blocks = envelope.get("blocks") or []
    statistics = sum(1 for block in blocks if _is_statistic_block(block))
    if statistics:
        return (
            f"this answer asks for {statistics} statistics; two S9 statistics "
            f"fit the {WIRE_BYTES:,}-byte wire budget — send corr+histogram and "
            "share_over as two queries (a block is never silently dropped)"
        )
    return "ask for fewer metrics or a narrower window"


def trim_to_budget(envelope: dict, max_bytes: int = WIRE_BYTES) -> dict:
    """Enforce the wire cap by dropping **tail rows**, never a kept number.

    A series is returned whole or refused (§7.3); it is never trimmed. An
    aggregate drops its last row (of the block with most rows first) and
    updates ``rows_returned``/``truncated`` until it fits. An S9 statistic
    block is never trimmed: its single row *is* the answer, so an over-budget
    multi-statistic envelope is refused with a hint that says how many fit.

    prd/103: a **folded** series (`monthday`/`monthweek`) is never refused for
    its point count — the axis is bounded to ≤31/≤6 positions, which is the
    failure the budget error exists to prevent — so it is returned whole. A
    long fold with many groups can therefore travel above the wire *guidance*;
    the plugin's own wire cap and tool budget are the backstop for that shape.
    """
    if envelope.get("shape") == "series":
        if json_bytes(envelope) > max_bytes and not _folded_axis(envelope):
            raise QueryError(
                "budget",
                "the complete series does not fit the wire budget",
                path="group_by",
                hint="ask for fewer groups or a coarser bucket",
            )
        return envelope
    if envelope.get("shape") == "compare":
        return _trim_compare(envelope, max_bytes)
    guard = 0
    while json_bytes(envelope) > max_bytes and guard < 10000:
        guard += 1
        candidates = [
            block for block in envelope.get("blocks", [])
            if block.get("rows")
            and not (
                (block.get("pair") or block.get("histogram"))
                and len(block["rows"]) <= 1
            )
        ]
        if not candidates:
            raise QueryError(
                "budget",
                "the envelope cannot fit the wire budget",
                hint=_budget_hint(envelope),
            )
        block = max(candidates, key=lambda b: len(b.get("rows") or []))
        block["rows"].pop()
        block["rows_returned"] = len(block["rows"])
        block["truncated"] = True
        envelope["truncated"] = True
        if not block["rows"]:
            block["rows"] = []
        # prd/98 A4: a page trimmed by the budget must not echo an offset that
        # names rows it no longer returned. Only rows/point blocks carry an
        # ``offset``; an aggregate block's rows are groups, not pages.
        if "offset" in block:
            next_offset = block["offset"] + len(block["rows"])
            if block.get("truncated") and next_offset < block.get("rows_total", 0):
                block["next_offset"] = next_offset
                block["has_more"] = True
            else:
                block.pop("next_offset", None)
                block.pop("has_more", None)
    if json_bytes(envelope) > max_bytes:
        raise QueryError(
            "budget", "the envelope cannot fit the wire budget",
            hint=_budget_hint(envelope),
        )
    return envelope


def _trim_compare(envelope: dict, max_bytes: int) -> dict:
    """Trim compare groups in lockstep so a delta row never outlives a side.

    A compare is two windows over the same groups; dropping only one side's row
    would make the delta lie. The last group is dropped from both sides and the
    delta until the envelope fits.
    """
    group_by = list(envelope.get("group_by") or ())
    guard = 0
    while json_bytes(envelope) > max_bytes and guard < 10000:
        guard += 1
        blocks = [block for block in envelope.get("blocks", ())
                  if block.get("delta", {}).get("rows")]
        if not blocks:
            blocks = [block for block in envelope.get("blocks", ())
                      if block.get("left", {}).get("rows")
                      or block.get("right", {}).get("rows")]
            if not blocks:
                raise QueryError(
                    "budget", "the envelope cannot fit the wire budget",
                    hint="ask for fewer metrics or a narrower window",
                )
            block = max(blocks, key=lambda b: (
                len(b.get("left", {}).get("rows") or ())
                + len(b.get("right", {}).get("rows") or ())
            ))
            for side in ("left", "right"):
                rows = block.get(side, {}).get("rows") or []
                if rows:
                    rows.pop()
                    block[side]["rows_returned"] = len(rows)
                    block[side]["truncated"] = True
            envelope["truncated"] = True
            continue
        block = max(blocks, key=lambda b: len(b["delta"]["rows"]))
        row = block["delta"]["rows"].pop()
        key = _row_key(row, group_by)
        for side in ("left", "right"):
            side_block = block.get(side) or {}
            rows = side_block.get("rows") or []
            kept = [item for item in rows if _row_key(item, group_by) != key]
            if len(kept) != len(rows):
                side_block["rows"] = kept
                side_block["rows_returned"] = len(kept)
                side_block["truncated"] = True
        block["delta"]["rows_returned"] = len(block["delta"]["rows"])
        block["delta"]["truncated"] = True
        envelope["truncated"] = True
    if json_bytes(envelope) > max_bytes:
        raise QueryError("budget", "the envelope cannot fit the wire budget")
    return envelope


def finalize(envelope: dict, *, query_id: str, server_ms: int) -> dict:
    """Add the per-request observability fields and the answer's byte count.

    ``bytes`` measures the **answer**, measured before the per-request fields
    are added. It used to be the wire size with ``query_id``, ``server_ms`` and
    its own digits counted, so two identical requests reported different sizes
    (the id and the timing differ every time) — a determinism test caught it.
    Callers that budget on it get the stable size of what the query returned.
    """
    out = copy.deepcopy(envelope)
    size = json_bytes(out)
    out["query_id"] = query_id
    out["server_ms"] = int(server_ms)
    out["bytes"] = size
    return out
