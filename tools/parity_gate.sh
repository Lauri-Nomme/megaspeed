#!/usr/bin/env bash
# The parity gate: one server on a deterministic store, the whole surface
# against a checked-in baseline.
#
# `tools/parity_sweep.py` compares every route the server answers (the read
# matrix, every catalog projection, every query document) with
# `tools/baselines/large_store.json`. The store is the checked-in generator
# (`tests/support/large_store_fixture.py`: 720 PRs, four repos, 400 stories,
# one seed, no clock), so CI never needs a production store.
#
# What this adds over remembering to run the tool: the baseline is in the repo
# and the gate runs it **twice, across a restart** — a baseline that is
# order-dependent (or an answer that depends on a warm process) fails the run.
#
#   tools/parity_gate.sh              # check the tree
#   tools/parity_gate.sh --record     # re-record the checked-in baseline
#
# `--record` builds the store and records the surface twice, refuses to write
# the file unless the two recordings are byte-identical, then replaces
# `tools/baselines/large_store.json`. Re-record only for a **deliberate**
# behaviour change, in the same commit as the change: the diff of the baseline
# is the review of the surface change. A record is a canonical SHA-256 per
# answer (clock and query run-fields dropped), never the bodies, so the file is
# ~15 kB and carries no timestamps or ports.
#
# The interpreter needs the built extension importable (CI builds it in the
# preceding step; locally set MSP_INSIGHTS_INSTALL + PYTHONPATH or install it
# in the venv). MEGASPEED_PYTHON overrides the interpreter; the repo's venv
# is used when present, the `python3` on PATH otherwise.

set -euo pipefail

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
repo=$(cd "$here/.." && pwd)
baseline=${MEGASPEED_PARITY_BASELINE:-$here/baselines/large_store.json}
mode=check
case "${1:-}" in
    "") ;;
    --record) mode=record ;;
    *) echo "usage: $0 [--record]" >&2; exit 2 ;;
esac

python=${MEGASPEED_PYTHON:-}
if [ -z "$python" ]; then
    if [ -x "$repo/.venv/bin/python" ]; then
        python=$repo/.venv/bin/python
    else
        python=$(command -v python || command -v python3)
    fi
fi

work=$(mktemp -d "${TMPDIR:-/tmp}/parity-gate.XXXXXX")
server_pid=
cleanup() {
    if [ -n "$server_pid" ] && kill -0 "$server_pid" 2>/dev/null; then
        kill "$server_pid" 2>/dev/null || true
        wait "$server_pid" 2>/dev/null || true
    fi
    rm -rf "$work"
}
trap cleanup EXIT

cd "$repo"
export PYTHONPATH="$repo${PYTHONPATH:+:$PYTHONPATH}"

echo "building the deterministic large store under $work"
"$python" - "$work" <<'PY'
import sys
from pathlib import Path

from tests.support.large_store_fixture import build_large_store, tenant_calendar

directory = Path(sys.argv[1])
store = build_large_store(directory / "large.duckdb")
tenant_calendar(directory, store.stem)
print(f"store {store.name}: {store.stat().st_size} bytes")
PY

export MEGASPEED_DB="$work/large.duckdb"
export MEGASPEED_TENANTS_DIR="$work"
export MEGASPEED_TENANT=large

port=${MEGASPEED_PARITY_PORT:-$(
    "$python" -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1]); s.close()'
)}
base=http://127.0.0.1:$port

start_server() {
    "$python" -m server --port "$port" >"$work/server.log" 2>&1 &
    server_pid=$!
    for _ in $(seq 1 300); do
        if curl -sf "$base/api/health" >/dev/null 2>&1; then
            return 0
        fi
        if ! kill -0 "$server_pid" 2>/dev/null; then
            echo "server exited before becoming healthy" >&2
            tail -40 "$work/server.log" >&2
            return 1
        fi
        sleep 0.2
    done
    echo "server on $port never became healthy" >&2
    tail -40 "$work/server.log" >&2
    return 1
}

stop_server() {
    if [ -n "$server_pid" ] && kill -0 "$server_pid" 2>/dev/null; then
        kill "$server_pid" 2>/dev/null || true
        wait "$server_pid" 2>/dev/null || true
    fi
    server_pid=
}

sweep() {
    "$python" tools/parity_sweep.py --server "$base" --query "$@"
}

if [ "$mode" = record ]; then
    echo "recording the surface twice (a restart between the runs)"
    start_server
    sweep --record "$work/one.json"
    stop_server
    start_server
    sweep --record "$work/two.json"
    stop_server
    if ! cmp -s "$work/one.json" "$work/two.json"; then
        # a baseline that cannot reproduce itself is not a gate
        echo "the two recordings differ; not writing the baseline" >&2
        diff -u "$work/one.json" "$work/two.json" | head -60 >&2 || true
        exit 1
    fi
    mkdir -p "$(dirname "$baseline")"
    cp "$work/one.json" "$baseline"
    printf '\nrecorded %s (%s bytes); review the diff before committing it\n' \
        "$baseline" "$(wc -c <"$baseline")"
    exit 0
fi

if [ ! -f "$baseline" ]; then
    echo "no baseline at $baseline; run $0 --record on a tree you trust" >&2
    exit 1
fi

echo "checking the surface against $baseline"
start_server
sweep --baseline "$baseline"
stop_server
echo "restarting the server and checking the same baseline again"
start_server
sweep --baseline "$baseline"
stop_server
echo "the baseline matched twice, across a restart"
