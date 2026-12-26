// The one DuckDB directory both build scripts resolve, included by
// `msp-insights/build.rs` and `msp-insights-py/build.rs` so they cannot drift.
//
// `MSP_DUCKDB_DIR` wins. Otherwise the default is `<repo>/duckdb/`, which is
// where `rust/msp-insights/tools/fetch-duckdb.sh` puts it, so a clean checkout
// that has run that script builds — and `cargo test --release` needs no
// environment at all. The default used to be `$OUT_DIR/../../../../../duckdb`,
// which resolved to a different directory for each crate (one existed only if
// that crate had been built before), and that is why `cargo test` failed on a
// fresh checkout.
//
// The function is written with fully-qualified paths so the `include!` does not
// collide with the build scripts' own `use std::path::...` lines.

fn duckdb_dir(manifest_dir: &std::path::Path) -> std::path::PathBuf {
    if let Some(dir) = std::env::var_os("MSP_DUCKDB_DIR") {
        return std::path::PathBuf::from(dir);
    }
    // rust/msp-insights[-py]/ -> rust/ -> the repository root.
    manifest_dir.join("../../duckdb")
}
