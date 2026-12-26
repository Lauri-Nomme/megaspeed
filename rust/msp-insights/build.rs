// Link against a DuckDB 2.0 shared library.
//
// The store is written in DuckDB 2.0's storage format (storage version 999).
// The newest libduckdb-sys on crates.io bundles DuckDB 1.2.1, whose reader stops
// at storage version 65, so it cannot even open the file. DuckDB itself ships
// the C API, which is stable, so this crate links the official 2.0 shared
// library directly and speaks the C API from src/duck.rs.
//
// MSP_DUCKDB_DIR points at a directory holding libduckdb.so and duckdb.h
// (tools/fetch-duckdb.sh downloads the release artifact into `<repo>/duckdb/`,
// which is the default these build scripts share — `../duckdb_dir.rs`).
use std::env;
use std::path::PathBuf;

include!("../duckdb_dir.rs");

fn main() {
    let dir = duckdb_dir(&PathBuf::from(env::var("CARGO_MANIFEST_DIR").unwrap()));
    let header = dir.join("duckdb.h");
    println!("cargo:rerun-if-env-changed=MSP_DUCKDB_DIR");
    println!("cargo:rerun-if-changed=../duckdb_dir.rs");
    println!("cargo:rerun-if-changed={}", header.display());
    if !header.exists() {
        panic!(
            "no duckdb.h at {}; run tools/fetch-duckdb.sh or set MSP_DUCKDB_DIR",
            dir.display()
        );
    }
    println!("cargo:rustc-link-search=native={}", dir.display());
    println!("cargo:rustc-link-lib=dylib=duckdb");
    println!("cargo:rustc-link-arg=-Wl,-rpath,{}", dir.display());
}
