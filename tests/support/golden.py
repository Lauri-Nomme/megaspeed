"""Checked-in golden expectations for the ported engine (tests only).

The golden files under ``tests/support/golden/`` were recorded **from the
Python reference** (the moved implementations in ``insights_reference.py``,
``aging_reference.py``, ``query_reference.py`` and the shipped Python views),
on deterministic fixtures, before those reference implementations were
retired. Each test compares the extension's answer with the recorded value;
no test computes its expectation with a second Python engine any more.

Two forms are stored, both canonical JSON (``sort_keys=True``, compact
separators, UTF-8, no ASCII escapes):

* **full payloads** for small fixture fixtures where a failure should print
  the exact value (query sample blocks, small delivery/aging/queue payloads);
* **digests** (``sha256`` + ``bytes``) for the large generated store's court
  dump, blocks and insights bodies, where the bodies are megabytes.

Normalisation before hashing: datetimes/tuples/sets are made JSON-ready,
``generated_at`` is dropped (the request clock), and the wall-clock
``snapshot age`` KPI is dropped (it moves with the UTC date).

``GOLDEN_FORMAT`` in the README under this directory documents the files.
"""
from __future__ import annotations

import hashlib
import json
from datetime import date, datetime
from pathlib import Path
from typing import Any

GOLDEN_DIR = Path(__file__).resolve().parent / "golden"


def _jsonable(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, float) and value.is_integer():
        # Python's == treats 0 and 0.0 as the same answer; the canonical
        # digest must too, or an int/float spelling difference fails parity.
        return int(value)
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return sorted((_jsonable(item) for item in value), key=str)
    return value


def normalise(value: Any, *, drop_clock: bool = False) -> Any:
    """A canonical value: JSON-ready, optional clock fields removed."""
    value = _jsonable(value)
    if not drop_clock or not isinstance(value, dict):
        return value
    value = dict(value)
    value.pop("generated_at", None)
    kpis = value.get("kpis")
    if isinstance(kpis, list):
        value["kpis"] = [
            kpi for kpi in kpis
            if not (isinstance(kpi, dict) and kpi.get("label") == "snapshot age")
        ]
    return value


def canon(value: Any, *, drop_clock: bool = False) -> str:
    return json.dumps(
        normalise(value, drop_clock=drop_clock),
        sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        allow_nan=False,
    )


def digest(value: Any, *, drop_clock: bool = False) -> str:
    text = canon(value, drop_clock=drop_clock)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def entry(value: Any, *, drop_clock: bool = False) -> dict:
    """A golden entry for a large value: its canonical digest and size."""
    text = canon(value, drop_clock=drop_clock)
    return {
        "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "bytes": len(text.encode("utf-8")),
    }


def load(name: str) -> dict:
    return json.loads((GOLDEN_DIR / name).read_text(encoding="utf-8"))


_EPOCH = datetime(1970, 1, 1)
_MICRO = __import__("datetime").timedelta(microseconds=1)


def _micros(value: datetime | None) -> int | None:
    if value is None:
        return None
    return (value - _EPOCH) // _MICRO


def query_block(result) -> dict:
    """One query ``EmitResult`` as the extension's parallel-column block."""
    shapes: list[list[str]] = []
    shape_of: list[int] = []
    for sample in result.samples:
        keys = list(sample.dims)
        if keys not in shapes:
            shapes.append(keys)
        shape_of.append(shapes.index(keys))
    union: list[str] = []
    for keys in shapes:
        for key in keys:
            if key not in union:
                union.append(key)
    block = {
        "available": result.available,
        "reason": result.reason,
        "dim_shapes": shapes,
        "dim_shape": shape_of,
        "sample_id": [sample.sample_id for sample in result.samples],
        "value": [sample.value for sample in result.samples],
        "start": [_micros(sample.start) for sample in result.samples],
        "end": [_micros(sample.end) for sample in result.samples],
        "sample_time": [_micros(sample.sample_time) for sample in result.samples],
        "cohort": [sample.cohort for sample in result.samples],
    }
    for key in union:
        block[key] = [
            sample.dims.get(key) if key in sample.dims else None
            for sample in result.samples
        ]
    return block
