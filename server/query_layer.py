"""The flexible query layer (prd/96): validation, execution, budgets.

Protocol 2's server half. It takes a closed JSON document, validates it against
the registry, resolves the window at the snapshot, emits samples through
``analysis.query_facts``, filters before aggregation, groups, aggregates and
builds the response blocks.

Phase 2/3 executes **S1 aggregate**, **S2 quantiles**, **S3 series**, **S5
rows**, **S8 absence predicates** and **S7 joined dimensions** (``epic`` /
``sprint`` with an explicit ``primary``/``explode`` fan-out), plus
``clip: true`` for overlapped metrics. Point (S4), compare (S6) and S9 are
refused with ``not_implemented`` and the phase that will add them — never
silently substituted.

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
MAX_POINTS = 60
MAX_WINDOW_DAYS = 3650
WIRE_BYTES = 3584
#: bytes reserved for the envelope fields the app adds after execution
#: (tenant, query_id, server_ms, bytes), so a series never crosses the cap.
ENVELOPE_RESERVE = 320

TOP_LEVEL = {
    "shape", "metrics", "entity", "window", "at", "bucket", "group_by",
    "clip", "filters", "where", "compare", "reference", "order_by", "limit",
    "fields", "min_n", "v", "gap",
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
    "p50", "p75", "p85", "p90", "p95",
}
EXACT_AGGREGATES = {"n", "count_distinct", "last"}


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

    @property
    def exploded(self) -> list[str]:
        return [item["dim"] for item in self.fanout if item["policy"] == "explode"]


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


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
    if version != registry.DOCUMENT_VERSION:
        raise QueryError(
            "unknown_version",
            f"unsupported document version {version}",
            path="v",
            valid=[registry.DOCUMENT_VERSION],
            hint="the plugin sends the current document_version",
        )

    shape = document.get("shape")
    if shape not in registry.SHAPES:
        raise QueryError(
            "invalid_document", "shape is required and must be a known shape",
            path="shape", valid=list(registry.SHAPES),
        )
    if shape in {"point", "compare"}:
        phase = {"point": 3, "compare": 4}[shape]
        _not_implemented(f"shape {shape!r}", phase, path="shape",
                         hint=f"rows/aggregate/series execute here; {shape} arrives in phase {phase}")
    if "compare" in document:
        _not_implemented("compare", 4, path="compare")
    if "reference" in document:
        _not_implemented("reference (S9)", 6, path="reference",
                         hint="correlation/histogram/share_over arrive in phase 6")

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

    group_by, fanout = _validate_group_by(document.get("group_by"), metrics)
    filters = _validate_filters(document.get("filters"), metrics)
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
    )


def _validate_clip(clip: bool, shape: str, metrics: list[MetricRequest]) -> None:
    if not clip:
        return
    if shape != "aggregate":
        raise QueryError(
            "invalid_document",
            "clip applies to an aggregate of an overlapped metric",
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
    for forbidden in ("metrics", "bucket", "at", "gap"):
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
        _validate_where_operator(operator, value, path)
        clean_where[name] = dict(spec)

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
        filters={},
        order_by=order_by or default_order,
        limit=limit,
        min_n=None,
        raw=document,
        version=document.get("v", registry.DOCUMENT_VERSION),
        entity=entity,
        fields=fields,
        where=clean_where,
        timeline=timeline,
    )


def _validate_where_operator(operator: str, value, path: str) -> None:
    if operator == "eq":
        if isinstance(value, (dict, list)):
            raise QueryError("bad_filter", "eq takes a scalar", path=path)
    elif operator == "in":
        if not isinstance(value, list) or not value:
            raise QueryError("bad_filter", "in must be a non-empty list", path=path)
        if any(isinstance(item, (dict, list)) for item in value):
            raise QueryError("bad_filter", "in takes scalars", path=path)
    else:
        if not isinstance(value, dict) or not value:
            raise QueryError("bad_filter", "range must be a non-empty object", path=path)
        _reject_unknown(value, RANGE_KEYS, f"{path}.range")
        if any(not isinstance(bound, (int, float)) or isinstance(bound, bool)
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


def _validate_metrics(raw) -> list[MetricRequest]:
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
            if agg not in record["aggs"]:
                raise QueryError(
                    "unknown_aggregate",
                    f"unknown aggregate {agg!r} for {name}",
                    path=f"{path}.aggs[{agg_index}]",
                    valid=list(record["aggs"]),
                )
            if agg not in clean:
                clean.append(agg)
        cohort = item.get("cohort", record["default_cohort"])
        if cohort not in record["cohorts"]:
            raise QueryError(
                "cohort_not_allowed",
                f"cohort {cohort!r} is not allowed for {name}",
                path=f"{path}.cohort", valid=list(record["cohorts"]),
            )
        window_kind = item.get("window_kind", record["default_window_kind"])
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
        ))
    return out


def _validate_group_by(raw, metrics: list[MetricRequest]) -> tuple[list[str], list[dict]]:
    if raw is None:
        return [], []
    if not isinstance(raw, list):
        raise QueryError("invalid_document", "group_by must be a list", path="group_by")
    if len(raw) > MAX_GROUPS:
        raise QueryError("invalid_document", f"at most {MAX_GROUPS} group dimensions",
                         path="group_by", valid=sorted(registry.DIMENSIONS))
    dims: list[str] = []
    fanout: list[dict] = []
    for index, item in enumerate(raw):
        path = f"group_by[{index}]"
        if not isinstance(item, dict):
            raise QueryError("invalid_document", "each group_by entry must be an object",
                             path=path)
        _reject_unknown(item, GROUP_KEYS, path)
        dim = item.get("dim")
        if not isinstance(dim, str) or dim not in registry.DIMENSIONS:
            raise QueryError("unknown_dimension", f"unknown dimension {dim!r}",
                             path=f"{path}.dim", valid=sorted(registry.DIMENSIONS))
        if dim in dims:
            raise QueryError("invalid_document", f"duplicate dimension {dim!r}", path=path)
        policy = item.get(
            "fanout",
            (registry.DIMENSIONS[dim]["join"] or {}).get("fanout") or "primary",
        )
        if policy not in {"primary", "explode"}:
            raise QueryError("invalid_document", "fanout must be primary or explode",
                             path=f"{path}.fanout", valid=["primary", "explode"])
        _check_dimension(dim, metrics, path)
        # multiplicity is per dimension **and sample kind** (§5.3): the same
        # dimension may be many for a PR sample and one for a story sample.
        mults = {
            metric.name: registry.multiplicity(
                dim, registry.METRICS[metric.name]["sample"],
            )
            for metric in metrics
        }
        many = [name for name, value in mults.items() if value == "many"]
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
        fanout.append({
            "dim": dim,
            "policy": policy,
            "multiplicity": "many" if many else "one",
        })
    return dims, fanout


def _check_dimension(dim: str, metrics: list[MetricRequest], path: str) -> None:
    meta = registry.DIMENSIONS[dim]
    if not meta["available"]:
        if dim in registry.ABSENCE_DIMENSIONS:
            _not_implemented(f"absence dimension {dim!r}", 2, path=path,
                             hint="boolean dimensions arrive with phase 2")
        _not_implemented(f"joined dimension {dim!r}", 3, path=path,
                         hint="join/fan-out arrives with phase 3")
    for metric in metrics:
        if dim not in registry.METRICS[metric.name]["dims"]:
            raise QueryError(
                "unknown_dimension",
                f"dimension {dim!r} is not available for metric {metric.name}",
                path=path,
                valid=list(registry.METRICS[metric.name]["dims"]),
            )


def _validate_filters(raw, metrics: list[MetricRequest]) -> dict:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise QueryError("bad_filter", "filters must be an object", path="filters")
    out: dict = {}
    for dim, spec in raw.items():
        path = f"filters.{dim}"
        if dim not in registry.DIMENSIONS:
            raise QueryError("unknown_dimension", f"unknown dimension {dim!r}",
                             path=path, valid=sorted(registry.DIMENSIONS))
        meta = registry.DIMENSIONS[dim]
        if not meta["available"]:
            _not_implemented(f"dimension {dim!r}", meta["phase"], path=path)
        for metric in metrics:
            if dim not in registry.METRICS[metric.name]["dims"]:
                raise QueryError(
                    "bad_filter",
                    f"dimension {dim!r} is not available for metric {metric.name}",
                    path=path,
                    valid=list(registry.METRICS[metric.name]["dims"]),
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
            if meta["type"] == "boolean" and any(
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
            if meta["type"] == "boolean" and not isinstance(value, bool):
                raise QueryError(
                    "bad_filter",
                    f"{dim} is a boolean dimension; eq takes true or false",
                    path=path,
                )
        out[dim] = dict(spec)
    return out


# --------------------------------------------------------------------------- #
# filters and aggregation
# --------------------------------------------------------------------------- #
def _matches(sample: query_facts.Sample, dim: str, spec: dict) -> bool:
    value = sample.dims.get(dim)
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


def _filtered(result: query_facts.EmitResult, metric: MetricRequest) -> list:
    samples = [
        sample for sample in result.samples
        if metric.cohort == "all" or sample.cohort == metric.cohort
    ]
    for dim, spec in metric.filters.items():
        samples = [s for s in samples if _matches(s, dim, spec)]
    return samples


def _quantile(values: list[float], q: float) -> float | None:
    """Nearest-rank, ``ceil(q·n) − 1`` — the same rule as ``rules._percentile``."""
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, math.ceil(q * len(ordered)) - 1))
    return round(ordered[index], 2)


def _aggregate(samples: list, aggs: list[str], min_n: int,
               window_kind: str) -> tuple[dict, bool, bool]:
    """``(values, suppressed, has_numbers)`` for one group or bucket."""
    n = len(samples)
    values = [sample.value for sample in samples if sample.value is not None]
    out: dict = {"n": n}
    suppressed: bool = False
    if n and n < min_n:
        suppressed = True
    elif n == 0:
        suppressed = bool(min_n)
    for agg in aggs:
        if agg == "count":
            continue
        if agg == "count_distinct":
            out["count_distinct"] = len({sample.sample_id for sample in samples})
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
            threads: list[dict] | None = None) -> dict:
    """Validate and execute one aggregate, series or rows query.

    ``deadline`` is a ``time.monotonic()`` instant; it is checked **between**
    stages, never inside a metric function (Python cannot cancel one).
    ``threads`` is the review-thread list the skeleton rows read; it is
    optional so a direct caller that never asks for ``entity: thread`` need not
    pay for it.
    """
    _check_deadline(deadline, "validate")
    doc = validate_document(document, snapshot=snapshot)
    catalog_version = catalog_version or registry.CATALOG_VERSION
    _check_deadline(deadline, "window")

    if doc.window.omitted:
        # rows all time: name the measured bounds, never a fabricated 3650 days
        doc.window = Window(
            start=_store_floor(court, data, snapshot),
            end=doc.window.end, days=None, label="all time", omitted=True,
        )

    if doc.shape == "rows":
        blocks, gaps, caveats = _execute_rows(doc, court, data, threads)
    else:
        blocks, gaps, caveats = _execute_metrics(doc, court, data, deadline)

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


def _execute_metrics(doc: Document, court, data, deadline) -> tuple[list, list, list]:
    blocks: list[dict] = []
    gaps: list[dict] = []
    caveats: list[str] = []
    ctx = None
    for metric in doc.metrics:
        _check_deadline(deadline, f"metric:{metric.name}")
        record = registry.METRICS[metric.name]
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
                                     straddling=straddling, explode=doc.exploded)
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
    return {
        dim for dim in set(metric.filters) | set(doc.group_by)
        if dim in registry.DIMENSIONS
    }


def _explode(samples: list, dim: str, ctx) -> list:
    """Repeat a multi-valued sample once per value of ``dim`` (§11.1).

    The ``sample_id`` is **not** changed: ``count_distinct`` under explode must
    count the distinct samples behind the join, not the repeated rows (which is
    why only it is legal here). A sample with no value keeps one row, so the
    "no epic"/"no sprint" group is stated rather than silently dropped.
    """
    out: list = []
    for sample in samples:
        values = sample.dims.get(f"{dim}s") or ()
        if not values:
            out.append(sample)
            continue
        for value in values:
            dims = dict(sample.dims)
            dims[dim] = value
            if dim == "epic":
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
    rows = [row for row in rows if _row_matches(row, doc.where)]
    rows_total = len(rows)
    types = (
        {name: spec["type"] for name, spec in registry.entity_fields(doc.entity).items()}
        if not doc.timeline else {name: "string" for name in TIMELINE_FIELDS}
    )
    if doc.timeline:
        types["ts"] = "timestamp"
    _order_rows(rows, doc.order_by, registry.ENTITY_META[doc.entity]["key"],
                timeline=doc.timeline, types=types)
    kept = rows[:doc.limit]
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
        "truncated": rows_total > len(projected),
        "rows": projected,
    }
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


def _row_matches(row: dict, where: dict) -> bool:
    for field, spec in where.items():
        value = row.get(field)
        if "eq" in spec:
            if value != spec["eq"]:
                return False
        elif "in" in spec:
            if value not in spec["in"]:
                return False
        else:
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


def _base_block(metric: MetricRequest, record: dict, doc: Document, basis: str,
                *, explode: list | tuple = ()) -> dict:
    clipped = bool(doc.clip)
    exploded = bool(explode)
    page_equal = not (clipped or exploded)
    block = {
        "metric": metric.name,
        "shape": doc.shape,
        "unit": record["unit"],
        "basis": basis,
        "sample": record["sample"],
        "cohort": metric.cohort,
        "censored": metric.censored,
        "window_kind": metric.window_kind,
        "window": {"start": iso(doc.window.start), "end": iso(doc.window.end)},
        "clip": clipped,
        "page_equal": page_equal,
        "fanout": list(doc.fanout),
        "min_n": _effective_min_n(metric, record, doc),
        "n_basis": "joined_rows" if exploded else record["n_basis"],
    }
    if clipped:
        block["page_equal_note"] = (
            "clipped to the window: only the hours inside it are priced, "
            "the page prices whole episodes"
        )
    elif exploded:
        block["page_equal_note"] = (
            "exploded join: multi-valued samples are repeated, count_distinct "
            "is the only exact aggregate"
        )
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


def _epic_state(samples: list) -> str:
    for sample in samples:
        value = sample.dims.get("epic_state")
        if value is not None:
            return value
    return "missing"


def _aggregate_block(doc: Document, metric: MetricRequest, record: dict,
                     samples: list, court, basis: str, window: Window,
                     *, straddling: int | None = None,
                     explode: list | tuple = ()) -> dict:
    block = _base_block(metric, record, doc, basis, explode=explode)
    if straddling is not None:
        block["straddling_n"] = straddling
    min_n = block["min_n"]
    columns = _columns(doc.group_by, metric.aggs, doc.group_by)
    if "epic" in doc.group_by:
        columns.insert(columns.index("epic") + 1, "epic_state")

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
        )
        row: dict = {}
        for dim, value in zip(doc.group_by, key):
            row[dim] = value
        if "epic" in doc.group_by:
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
    block = _base_block(metric, record, doc, basis, explode=explode)
    block["bucket"] = doc.bucket
    block["gap"] = doc.gap
    if straddling is not None:
        block["straddling_n"] = straddling
    min_n = block["min_n"]
    columns = _columns(doc.group_by, metric.aggs, doc.group_by)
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
        if "epic" in doc.group_by:
            group_row["epic_state"] = _epic_state(group)
        series.append({
            "group": group_row,
            "points_total": len(points),
            "points_returned": len(points),
            "points": points,
        })

    order = doc.order_by or []
    if order:
        for series_row in series:
            key = tuple(series_row["group"].get(d) for d in doc.group_by)
            totals = _aggregate(
                groups[key] if doc.group_by else groups[()],
                metric.aggs, min_n, metric.window_kind,
            )[0]
            series_row["_order"] = {**series_row["group"], **totals}
        series.sort(key=lambda r: _series_order(r["_order"], order, doc.group_by))
        for row in series:
            row.pop("_order", None)
    else:
        series.sort(key=lambda r: tuple(str(r["group"].get(d) or "") for d in doc.group_by))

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
def canonical(document: dict) -> str:
    """A stable serialisation for the result cache key (§9.6)."""
    return json.dumps(document, sort_keys=True, separators=(",", ":"), default=str)


def json_bytes(payload: dict) -> int:
    return len(json.dumps(
        payload, separators=(",", ":"), ensure_ascii=False, default=str,
    ).encode("utf-8"))


def trim_to_budget(envelope: dict, max_bytes: int = WIRE_BYTES) -> dict:
    """Enforce the wire cap by dropping **tail rows**, never a kept number.

    A series is returned whole or refused (§7.3); it is never trimmed. An
    aggregate drops its last row (of the block with most rows first) and
    updates ``rows_returned``/``truncated`` until it fits.
    """
    if envelope.get("shape") == "series":
        if json_bytes(envelope) > max_bytes:
            raise QueryError(
                "budget",
                "the complete series does not fit the wire budget",
                path="group_by",
                hint="ask for fewer groups or a coarser bucket",
            )
        return envelope
    guard = 0
    while json_bytes(envelope) > max_bytes and guard < 10000:
        guard += 1
        candidates = [
            block for block in envelope.get("blocks", [])
            if block.get("rows")
        ]
        if not candidates:
            raise QueryError(
                "budget",
                "the envelope cannot fit the wire budget",
                hint="ask for fewer metrics or a narrower window",
            )
        block = max(candidates, key=lambda b: len(b.get("rows") or []))
        block["rows"].pop()
        block["rows_returned"] = len(block["rows"])
        block["truncated"] = True
        envelope["truncated"] = True
        if not block["rows"]:
            block["rows"] = []
    if json_bytes(envelope) > max_bytes:
        raise QueryError("budget", "the envelope cannot fit the wire budget")
    return envelope


def finalize(envelope: dict, *, query_id: str, server_ms: int) -> dict:
    """Add the per-request observability fields and the final byte count."""
    out = copy.deepcopy(envelope)
    out["query_id"] = query_id
    out["server_ms"] = int(server_ms)
    out["bytes"] = 0
    for _ in range(3):
        size = json_bytes(out)
        if out["bytes"] == size:
            break
        out["bytes"] = size
    return out
