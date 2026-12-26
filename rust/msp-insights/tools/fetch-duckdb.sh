#!/usr/bin/env bash
# Download the DuckDB 2.0 shared library this crate links against.
#
# The store is written in DuckDB 2.0's storage format; the newest duckdb crate
# bundles 1.2.1 and cannot open it (storage version 999 vs 64..65). The C API is
# stable, so we link the official release artefact instead.
#
#   tools/fetch-duckdb.sh                  # -> <repo>/duckdb (the build default)
#   tools/fetch-duckdb.sh /tmp/demo-duckdb
#   export MSP_DUCKDB_DIR=/tmp/demo-duckdb
set -euo pipefail

version="v2.0.0"
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
repo=$(cd "$here/../../.." && pwd)
target="${1:-$repo/duckdb}"
url="https://github.com/duckdb/duckdb/releases/download/${version}/duckdb-shared-libs-linux-amd64.tar.gz"

mkdir -p "$target"
curl -fsSL "$url" -o "$target/shared.tar.gz"
tar -xzf "$target/shared.tar.gz" -C "$target"
rm -f "$target/shared.tar.gz"
ls -1 "$target"/libduckdb.so "$target"/duckdb.h
