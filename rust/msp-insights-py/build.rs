// Link the DuckDB 2.0 shared library the same way the binary does, and bake the
// build identity into the module (docs/port-review.md §6.1).
//
// The port's build script links it into the rlib's metadata, but the rpath is
// a final-link flag for this cdylib, so it has to be emitted here too: a
// Python-loaded .so must find libduckdb.so without LD_LIBRARY_PATH.
//
// The identity (version, git SHA, dirty flag, build time) is a *build-time*
// fact: `git` runs here and never at import, because a production host may
// have no repository at all. Without git — a source tarball, an airgapped
// copy, a CI archive — the build still succeeds and bakes `unknown`, and the
// service reports that it cannot place the engine instead of failing to run.
use std::env;
use std::path::{Path, PathBuf};
use std::process::Command;

fn main() {
    let dir = env::var("MSP_DUCKDB_DIR")
        .map(PathBuf::from)
        .unwrap_or_else(|_| PathBuf::from(env::var("OUT_DIR").unwrap()).join("../../../../../duckdb"));
    println!("cargo:rerun-if-env-changed=MSP_DUCKDB_DIR");
    println!("cargo:rustc-link-search=native={}", dir.display());
    println!("cargo:rustc-link-lib=dylib=duckdb");
    println!("cargo:rustc-link-arg=-Wl,-rpath,{}", dir.display());

    identity();
}

/// One read-only git command from the manifest directory.
///
/// `Err` when git is missing or the directory is not a work tree; `Ok("")` is a
/// successful command with no output (the dirty check's clean case), which must
/// not be confused with "no git".
fn git(dir: &Path, args: &[&str]) -> Result<String, ()> {
    let output = Command::new("git")
        .arg("-C")
        .arg(dir)
        .args(args)
        // A build must never take the index lock or wait on a prompt.
        .env("GIT_OPTIONAL_LOCKS", "0")
        .env("GIT_TERMINAL_PROMPT", "0")
        .output()
        .map_err(|_| ())?;
    if !output.status.success() {
        return Err(());
    }
    Ok(String::from_utf8_lossy(&output.stdout).trim().to_string())
}

/// The `version` line of the engine crate's manifest (a path dependency, so no
/// Cargo API exposes it to this build script).
fn engine_version(manifest: &Path) -> Option<String> {
    let text = std::fs::read_to_string(manifest.join("../msp-insights/Cargo.toml")).ok()?;
    text.lines()
        .map(str::trim)
        .find(|line| line.starts_with("version"))
        .and_then(|line| line.split('=').nth(1))
        .map(|value| value.trim().trim_matches('"').to_string())
        .filter(|value| !value.is_empty())
}

fn identity() {
    let manifest = PathBuf::from(env::var("CARGO_MANIFEST_DIR").unwrap());
    let crate_version = env::var("CARGO_PKG_VERSION").unwrap_or_else(|_| "unknown".into());
    let engine = engine_version(&manifest).unwrap_or_else(|| crate_version.clone());

    let rev = git(&manifest, &["rev-parse", "--short=8", "HEAD"]).ok();
    let sha = match rev.as_deref() {
        Some(sha) if !sha.is_empty() => sha.to_string(),
        _ => "unknown".to_string(),
    };
    // Untracked files do not change what was compiled, so they are not dirty.
    let dirty = sha != "unknown"
        && git(&manifest, &["status", "--porcelain", "--untracked-files=no"])
            .map(|state| !state.is_empty())
            .unwrap_or(false);
    let built_at = chrono::Utc::now().to_rfc3339_opts(chrono::SecondsFormat::Secs, true);

    println!("cargo:rustc-env=MSP_BUILD_VERSION={crate_version}");
    println!("cargo:rustc-env=MSP_BUILD_ENGINE_VERSION={engine}");
    println!("cargo:rustc-env=MSP_BUILD_SHA={sha}");
    println!("cargo:rustc-env=MSP_BUILD_DIRTY={}", if dirty { "1" } else { "0" });
    println!("cargo:rustc-env=MSP_BUILD_AT={built_at}");
    // `__version__`: the crate version plus the identity as a PEP 440 local
    // version (`0.1.0+9c1f2ab4`, `0.1.0+9c1f2ab4.dirty`, `0.1.0+unknown`).
    let identity = if dirty {
        format!("{crate_version}+{sha}.dirty")
    } else {
        format!("{crate_version}+{sha}")
    };
    println!("cargo:rustc-env=MSP_BUILD_IDENTITY={identity}");

    // Re-run when the build identity can change: this script, the commit the
    // branch points at (or a detached HEAD), and the engine's version. Without
    // these cargo would keep the previous env vars, which is exactly the stale
    // build this exists to expose.
    println!("cargo:rerun-if-changed=build.rs");
    if let Ok(path) = git(&manifest, &["rev-parse", "--git-path", "HEAD"]) {
        if !path.is_empty() {
            println!("cargo:rerun-if-changed={path}");
        }
    }
    if let Ok(reference) = git(&manifest, &["symbolic-ref", "-q", "HEAD"]) {
        if !reference.is_empty() {
            if let Ok(path) = git(&manifest, &["rev-parse", "--git-path", &reference]) {
                if !path.is_empty() {
                    println!("cargo:rerun-if-changed={path}");
                }
            }
        }
    }
    println!("cargo:rerun-if-changed=../msp-insights/Cargo.toml");
}
