#!/usr/bin/env bash
# Build the PyO3 extension and install it where the service's venv imports it.
#
#   MSP_DUCKDB_DIR=/path/to/duckdb ./rust/msp-insights-py/build.sh
#
# MSP_DUCKDB_DIR must hold libduckdb.so and duckdb.h (the port's build script
# needs the same directory). The default install is the service venv's platlib
# as `msp_insights.so`; override with MSP_INSIGHTS_INSTALL=/path/to/msp_insights.so.
# The crate's build.rs bakes the DuckDB directory into the rpath, so a
# Python-loaded .so finds libduckdb.so without LD_LIBRARY_PATH.
set -euo pipefail

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
service_root=${MSP_SERVICE_ROOT:-/vokk/home/lauri/dev/megaspeed}
python=${MSP_SERVICE_PYTHON:-$service_root/.venv/bin/python}

if [ -z "${MSP_DUCKDB_DIR:-}" ]; then
    for candidate in "$here/../duckdb" /tmp/opencode/perf73-rust/duckdb2; do
        if [ -f "$candidate/duckdb.h" ]; then
            MSP_DUCKDB_DIR=$candidate
            break
        fi
    done
fi
if [ -z "${MSP_DUCKDB_DIR:-}" ] || [ ! -f "$MSP_DUCKDB_DIR/duckdb.h" ]; then
    echo "build.sh: set MSP_DUCKDB_DIR to the directory holding libduckdb.so and duckdb.h" >&2
    exit 2
fi
export MSP_DUCKDB_DIR
export PYO3_PYTHON=$python

if [ -z "${MSP_INSIGHTS_INSTALL:-}" ]; then
    platlib=$("$python" -c 'import sysconfig; print(sysconfig.get_paths()["platlib"])')
    MSP_INSIGHTS_INSTALL="$platlib/msp_insights.so"
fi
mkdir -p "$(dirname "$MSP_INSIGHTS_INSTALL")"

cargo build --release --manifest-path "$here/Cargo.toml"
install -m 0755 "$here/target/release/libmsp_insights.so" "$MSP_INSIGHTS_INSTALL"

echo "installed $MSP_INSIGHTS_INSTALL"
if command -v ldd >/dev/null; then
    ldd "$MSP_INSIGHTS_INSTALL" | grep libduckdb || {
        echo "build.sh: $MSP_INSIGHTS_INSTALL does not resolve libduckdb.so" >&2
        exit 3
    }
fi
"$python" - "$MSP_INSIGHTS_INSTALL" <<'PY'
import importlib.util, sys
path = sys.argv[1]
spec = importlib.util.spec_from_file_location("msp_insights", path)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
print("imports:", module.__doc__)
PY
