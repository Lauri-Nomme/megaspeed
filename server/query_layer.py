"""The flexible query layer (prd/96): validation, execution, budgets.

Protocol 2's server half. It takes a closed JSON document, validates it against
the registry, resolves the window at the snapshot, emits samples through
``analysis.query_facts``, filters before aggregation, groups, aggregates and
builds the response blocks.

Phase 0/1 executes **S1 aggregate**, **S2 quantiles** and **S3 series** only.
``rows``/``point``/``compare``, joined dimensions (``epic`` on PR samples,
``sprint``), absence predicates (phase 2), ``explode`` fan-out and ``clip`` are
refused with ``not_implemented`` and the phase that will add them — never
silently substituted.

The module is pure with respect to transport: :mod:`server.app` owns the store,
the cached bundle, the semaphore, the deadline and the log line.
"""

from __future__ import annotations

import copy
import json
import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from ingest.timeutil import iso, to_naive_utc
from analysis import jira as jira_analysis
from analysis import query_facts
from analysis import query_registry as registry
from analysis import trend as trend_view

MAX_METRICS = 3
MAX_GROUPS = 2
MAX_LIMIT = 25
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
        f"{what} is not implemented in phase 0/1",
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
    if shape in {"rows", "point", "compare"}:
        phase = {"rows": 2, "point": 3, "compare": 4}[shape]
        _not_implemented(f"shape {shape!r}", phase, path="shape",
                         hint=f"phase 0/1 executes aggregate and series; {shape} arrives in phase {phase}")
    if "compare" in document:
        _not_implemented("compare", 4, path="compare")
    if "reference" in document:
        _not_implemented("reference", 6, path="reference")

    for forbidden in ("at", "entity", "where", "fields"):
        if forbidden in document:
            raise QueryError(
                "invalid_document",
                f"{forbidden} is not valid for shape {shape}",
                path=forbidden,
            )

    clip = document.get("clip", False)
    if not isinstance(clip, bool):
        raise QueryError("invalid_document", "clip must be a boolean", path="clip")
    if clip:
        _not_implemented(
            "clip:true", 3, path="clip",
            hint="overlapped samples are whole-span in phase 0/1 (clip:false); "
                 "clipped values arrive with the point/fan-out unit",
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
    )


def _validate_window(spec, snapshot: datetime) -> Window:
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
        policy = item.get("fanout", "primary")
        if policy not in {"primary", "explode"}:
            raise QueryError("invalid_document", "fanout must be primary or explode",
                             path=f"{path}.fanout", valid=["primary", "explode"])
        if policy == "explode":
            _not_implemented("fan-out explode", 3, path=f"{path}.fanout",
                             hint="primary fan-out is supported; explode arrives with joins")
        _check_dimension(dim, metrics, path)
        dims.append(dim)
        fanout.append({"dim": dim, "policy": policy})
    return dims, fanout


def _metric_supports_dim(metric: MetricRequest, dim: str) -> bool:
    if dim not in registry.METRICS[metric.name]["dims"]:
        return False
    if registry.DIMENSIONS[dim]["available"]:
        return True
    # ``epic`` is direct for story samples but a join for PR samples
    return dim == "epic" and metric.name in {"story_count", "segment_hours"}


def _check_dimension(dim: str, metrics: list[MetricRequest], path: str) -> None:
    meta = registry.DIMENSIONS[dim]
    if not meta["available"]:
        if dim == "epic" and all(
            m.name in {"story_count", "segment_hours"} for m in metrics
        ):
            return
        if dim in registry.ABSENCE_DIMENSIONS:
            _not_implemented(f"absence dimension {dim!r}", 2, path=path,
                             hint="boolean dimensions arrive with phase 2")
        _not_implemented(f"joined dimension {dim!r}", 3, path=path,
                         hint="join/fan-out arrives with phase 3")
    for metric in metrics:
        if not _metric_supports_dim(metric, dim):
            raise QueryError(
                "unknown_dimension",
                f"dimension {dim!r} is not available for metric {metric.name}",
                path=path,
                valid=[d for d in registry.METRICS[metric.name]["dims"]
                       if registry.DIMENSIONS[d]["available"]],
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
        if dim in registry.ABSENCE_DIMENSIONS:
            _not_implemented(f"absence filter {dim!r}", 2, path=path,
                             hint="boolean dimensions arrive with phase 2")
        if not registry.DIMENSIONS[dim]["available"]:
            direct_story = dim == "epic" and all(
                metric.name in {"story_count", "segment_hours"} for metric in metrics
            )
            if not direct_story:
                _not_implemented(f"joined filter {dim!r}", 3, path=path,
                                 hint="join/fan-out arrives with phase 3")
        for metric in metrics:
            if not _metric_supports_dim(metric, dim):
                raise QueryError(
                    "bad_filter",
                    f"dimension {dim!r} is not available for metric {metric.name}",
                    path=path,
                    valid=[d for d in registry.METRICS[metric.name]["dims"]
                           if registry.DIMENSIONS[d]["available"]],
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
            catalog_version: str | None = None) -> dict:
    """Validate and execute an aggregate or series query.

    ``deadline`` is a ``time.monotonic()`` instant; it is checked **between**
    stages, never inside a metric function (Python cannot cancel one).
    """
    _check_deadline(deadline, "validate")
    doc = validate_document(document, snapshot=snapshot)
    catalog_version = catalog_version or registry.CATALOG_VERSION
    _check_deadline(deadline, "window")

    blocks: list[dict] = []
    gaps: list[dict] = []
    caveats: list[str] = []
    for metric in doc.metrics:
        _check_deadline(deadline, f"metric:{metric.name}")
        result = query_facts.emit(metric.name, court, data, (doc.window.start, doc.window.end),
                                  metric.window_kind)
        if not result.available:
            gaps.append({"metric": metric.name, "why": result.reason})
            blocks.append({
                "metric": metric.name,
                "shape": doc.shape,
                "available": False,
                "reason": result.reason,
            })
            continue
        samples = _filtered(result, metric)
        record = registry.METRICS[metric.name]
        actual_basis = _actual_basis(record, court)
        if record["basis"] == "business" and actual_basis == "wall":
            caveat = f"{metric.name}: no business-hours calendar; values are wall-clock hours"
            if caveat not in caveats:
                caveats.append(caveat)
        if doc.shape == "aggregate":
            blocks.append(_aggregate_block(doc, metric, record, samples, court,
                                           actual_basis, doc.window))
        else:
            blocks.append(_series_block(doc, metric, record, samples, court, data,
                                        actual_basis))
        _check_deadline(deadline, f"aggregate:{metric.name}")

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


def _actual_basis(record: dict, court) -> str:
    if record["basis"] == "business":
        return "business" if getattr(court, "calendar", None) is not None else "wall"
    return record["basis"]


def _base_block(metric: MetricRequest, record: dict, doc: Document, basis: str) -> dict:
    return {
        "metric": metric.name,
        "shape": doc.shape,
        "unit": record["unit"],
        "basis": basis,
        "sample": record["sample"],
        "cohort": metric.cohort,
        "censored": metric.censored,
        "window_kind": metric.window_kind,
        "window": {"start": iso(doc.window.start), "end": iso(doc.window.end)},
        "clip": False,
        "fanout": list(doc.fanout),
        "min_n": _effective_min_n(metric, record, doc),
        "n_basis": record["n_basis"],
    }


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


def _aggregate_block(doc: Document, metric: MetricRequest, record: dict,
                     samples: list, court, basis: str, window: Window) -> dict:
    block = _base_block(metric, record, doc, basis)
    straddling = _straddling(samples, window, metric.window_kind)
    if straddling is not None:
        block["straddling_n"] = straddling
    min_n = block["min_n"]
    columns = _columns(doc.group_by, metric.aggs, doc.group_by)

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
                  samples: list, court, data, basis: str) -> dict:
    block = _base_block(metric, record, doc, basis)
    block["bucket"] = doc.bucket
    block["gap"] = doc.gap
    straddling = _straddling(samples, doc.window, metric.window_kind)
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
