// Link the DuckDB 2.0 shared library the same way the binary does.
//
// The port's build script links it into the rlib's metadata, but the rpath is
// a final-link flag for this cdylib, so it has to be emitted here too: a
// Python-loaded .so must find libduckdb.so without LD_LIBRARY_PATH.
use std::env;
use std::path::PathBuf;

fn main() {
    let dir = env::var("MSP_DUCKDB_DIR")
        .map(PathBuf::from)
        .unwrap_or_else(|_| PathBuf::from(env::var("OUT_DIR").unwrap()).join("../../../../../duckdb"));
    println!("cargo:rerun-if-env-changed=MSP_DUCKDB_DIR");
    println!("cargo:rustc-link-search=native={}", dir.display());
    println!("cargo:rustc-link-lib=dylib=duckdb");
    println!("cargo:rustc-link-arg=-Wl,-rpath,{}", dir.display());
}
