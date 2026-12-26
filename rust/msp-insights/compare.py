#!/usr/bin/env python3
"""Compare the Rust response body with the Python one, byte for byte.

The test the brief asks for is cmp. This tool runs both sides and reports:

  * the first differing byte offset,
  * the JSON path that offset falls on (so a difference names a block, not a
    column number),
  * how many bytes are identical before it.

    .venv/bin/python rust/msp-insights/compare.py --days 1882 --level team

The service body is captured from a running server (`--service`, default
http://127.0.0.1:8766/api/insights); the Rust binary is run with --now pinned to
that body's generated_at, because the timestamp is an input, not a computation. No body is cached: both sides are
produced fresh for the same store and the same request.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
SERVICE = "http://127.0.0.1:8766/api/insights"


def fetch_reference(days: int, level: str, service: str = SERVICE) -> bytes:
    query = f"?days={days}&level={level}"
    with urllib.request.urlopen(service + query, timeout=300) as response:
        return response.read()


def run_rust(binary: Path, store: str, days: int, level: str, now: str,
             service_root: str) -> tuple[bytes, str]:
    proc = subprocess.run(
        [str(binary), "--store", store, "--days", str(days), "--level", level,
         "--generated-at", now, "--service-root", service_root, "--json"],
        capture_output=True, text=True, check=False,
    )
    # `--json` writes the body as a line (so `... --json | jq` works), while
    # the service sends the bytes without a trailing newline: one newline is
    # the writer's, not the body's.
    body = proc.stdout.encode()
    if body.endswith(b"\n"):
        body = body[:-1]
    note = proc.stderr.strip()
    return body, note


def block_at(text: bytes, offset: int) -> tuple[str, int]:
    """Which top-level key's value spans this byte offset, and where it starts."""
    text = text.decode("utf-8", "ignore")
    offset = len(text.encode()[:offset].decode("utf-8", "ignore"))
    decoder = json.JSONDecoder()
    index = 1  # past the opening brace
    blocks: list[tuple[str, int, int]] = []
    while index < len(text):
        while index < len(text) and text[index] in " \t\r\n,":
            index += 1
        if index >= len(text) or text[index] == "}":
            break
        key, index = decoder.raw_decode(text, index)
        while index < len(text) and text[index] in " \t\r\n":
            index += 1
        if index >= len(text) or text[index] != ":":
            break
        start = index + 1
        _value, end = decoder.raw_decode(text, start)
        blocks.append((key, start, end))
        index = end
    for key, start, end in blocks:
        if start <= offset < end:
            return key, start
    for key, start, _end in blocks:
        if start > offset:
            return key + " (next block)", start
    return "$", 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--store", default=os.environ.get("MSP_STORE", ""))
    ap.add_argument("--days", type=int, default=1882)
    ap.add_argument("--level", default="team")
    ap.add_argument("--binary", type=Path, default=HERE / "target/release/msp-insights")
    ap.add_argument("--service-root", default="/vokk/home/lauri/dev/megaspeed")
    ap.add_argument(
        "--service", default=os.environ.get("MSP_SERVICE", SERVICE),
        help="the running server's /api/insights URL",
    )
    ap.add_argument("--keep", action="store_true", help="write both bodies under /tmp")
    args = ap.parse_args()
    if not args.store:
        raise SystemExit("pass --store or set MSP_STORE")

    reference = fetch_reference(args.days, args.level, args.service)
    generated_at = json.loads(reference)["generated_at"]
    body, note = run_rust(
        args.binary, args.store, args.days, args.level, generated_at,
        args.service_root,
    )
    if args.keep:
        tmp = Path("/tmp/opencode")
        (tmp / f"ref-{args.level}-{args.days}.json").write_bytes(reference)
        (tmp / f"rust-{args.level}-{args.days}.json").write_bytes(body)

    common = 0
    limit = min(len(body), len(reference))
    while common < limit and body[common] == reference[common]:
        common += 1
    print(f"request        days={args.days} level={args.level}")
    print(f"python body    {len(reference)} bytes")
    print(f"rust body      {len(body)} bytes")
    print(f"identical      {common} bytes")
    if common == len(reference) == len(body):
        print("cmp            clean (byte-identical)")
        return 0
    key, start = block_at(reference, common)
    print(f"first diff     byte {common}")
    print(f"block          {key} (python's value starts at byte {start})")
    print(f"python         {reference[max(0, common - 70):common + 70]!r}")
    print(f"rust           {body[max(0, common - 70):common + 70]!r}")
    if note:
        print(f"rust note      {note.splitlines()[0]}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
