"""Projection and fixtures for the prd/104 parity goldens.

One module, so the frozen goldens and the asserting test cannot drift apart in
how they normalise a bundle or how they seed the pepper.

Only the fields that carry meaning are kept: `as_of`, run ids, watermarks and
the manifest are excluded on purpose — they depend on when a run happened, not
on what the pipeline decided. The **ref digests are kept**: they are a
`decision too, so every parity fixture pins the pepper to one fixed key.
"""

from __future__ import annotations

import json
from pathlib import Path

from ingest.bundle import read_bundle

EVENT_FIELDS = (
    "event_key", "ts", "activity", "actor", "repo", "pr_id", "attributes",
    "classifier_version",
)
OBJECT_FIELDS = (
    "object_id", "object_type", "repo", "pr_id", "state", "created_at",
    "closed_at", "head_commit", "message_class", "attributes",
)
#: Not a secret: it exists so ref digests are reproducible in tests. A real
#: state dir generates its own with `secrets.token_bytes` (ingest.pepper).
PARITY_PEPPER_HEX = "00112233445566778899aabbccddeeff" * 2


def seed_pepper(state_dir: str | Path) -> bytes:
    """Write the fixed parity pepper into a state dir before a scrape."""
    path = Path(state_dir) / "pepper.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "schema_version": 1,
        "pepper": PARITY_PEPPER_HEX,
    }) + "\n")
    return bytes.fromhex(PARITY_PEPPER_HEX)


def _event_row(event: dict) -> dict:
    row = {name: event.get(name) for name in EVENT_FIELDS}
    row["ts"] = str(row["ts"])
    row["objects"] = sorted(event.get("objects") or [])
    row["attributes"] = row["attributes"] or {}
    return row


def _object_row(obj: dict) -> dict:
    row = {name: obj.get(name) for name in OBJECT_FIELDS}
    row["created_at"] = str(row["created_at"])
    row["closed_at"] = str(row["closed_at"])
    row["ticket_keys"] = sorted(obj.get("ticket_keys") or [])
    row["attributes"] = row["attributes"] or {}
    return row


def rows_from(path: str | Path) -> dict:
    """A bundle's meaningful rows, in a stable order."""
    bundle = read_bundle(path)
    return {
        "source": bundle.source,
        "events": sorted((_event_row(e) for e in bundle.events),
                         key=lambda row: row["event_key"]),
        "objects": sorted((_object_row(o) for o in bundle.objects),
                          key=lambda row: row["object_id"]),
    }
