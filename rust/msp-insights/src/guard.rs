//! The panic boundary: a panic in a query is a refusal, not a `PanicException`.
//!
//! A Rust panic that reaches Python through PyO3 arrives as `PanicException`,
//! which is a **`BaseException`** — so every `except Exception` on the Python
//! side (`server/rust_compute.py`'s wrappers, the routes' error handling) misses
//! it, and the request dies as an unhandled ASGI error instead of the 503 a
//! refusal produces. The seam had no failure mode between "answer" and "crash";
//! this is that mode.
//!
//! The compute is worth guarding because a malformed store reaches panics the
//! Rust code cannot refuse: `duck.rs` panics when a query's column count does
//! not match the reader's, and indexing a mis-shaped row panics anywhere in the
//! blocks. Those are the failure modes the review's §5 "Rust panic in a query"
//! row names.
//!
//! Nothing here touches the Python C API, so it is unit-tested in this crate
//! (`cargo test`); the PyO3 crate's `guard` turns the `Err` into a
//! `PyRuntimeError`, and `tests/test_rust_panic.py` proves the whole path.

use std::panic::{catch_unwind, AssertUnwindSafe};
use std::sync::{Mutex, MutexGuard};

/// A panic payload as text: `panic!("{x}")` and `panic_any(String)` both.
pub fn panic_message(payload: &(dyn std::any::Any + Send)) -> String {
    if let Some(text) = payload.downcast_ref::<&str>() {
        (*text).to_string()
    } else if let Some(text) = payload.downcast_ref::<String>() {
        text.clone()
    } else {
        String::from("unknown panic payload")
    }
}

/// Lock a cache, recovering the value if an earlier holder panicked.
///
/// A panic while a standard `Mutex` is held poisons it, and every later
/// `lock().unwrap()` panics forever — one failed request would turn every
/// subsequent request into a 503 until restart. The handle's caches hold only
/// `Arc`s of immutable values built before the lock is taken (or insert-only
/// maps of them), so the inner value is consistent after a panic; recovering it
/// is the right behaviour.
pub fn lock<T>(cell: &Mutex<T>) -> MutexGuard<'_, T> {
    cell.lock().unwrap_or_else(|poisoned| poisoned.into_inner())
}

/// Run `body`, turning a panic into the same `Err(String)` a refusal uses.
///
/// `what` names the entry point, so the refusal text says which query failed
/// and keeps the log line actionable.
pub fn catch<T>(what: &str, body: impl FnOnce() -> Result<T, String>) -> Result<T, String> {
    match catch_unwind(AssertUnwindSafe(body)) {
        Ok(result) => result,
        Err(payload) => Err(format!("{what} panicked: {}", panic_message(&*payload))),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_panic_becomes_the_refusal_message() {
        let refused = catch::<i64>("a query", || panic!("column count 2, reader 3"))
            .expect_err("a panic must not escape");
        assert_eq!(refused, "a query panicked: column count 2, reader 3");
    }

    #[test]
    fn an_answer_and_an_error_pass_through_unchanged() {
        assert_eq!(catch("a query", || Ok(7)).unwrap(), 7);
        assert_eq!(
            catch::<i64>("a query", || Err(String::from("store is locked"))).unwrap_err(),
            "store is locked"
        );
    }

    #[test]
    fn a_poisoned_lock_recovers_its_value() {
        use std::sync::Arc;
        let cell = Arc::new(Mutex::new(7i64));
        let other = cell.clone();
        let _ = std::thread::spawn(move || {
            let _guard = other.lock().unwrap();
            panic!("poison the lock");
        })
        .join();
        assert!(cell.is_poisoned());
        {
            let mut guard = lock(&cell);
            assert_eq!(*guard, 7);
            *guard = 8;
        }
        assert_eq!(*lock(&cell), 8);
    }

    #[test]
    fn a_non_string_payload_still_names_the_entry_point() {
        let refused = catch::<()>("the blocks", || std::panic::panic_any(42u8))
            .expect_err("a panic must not escape");
        assert_eq!(refused, "the blocks panicked: unknown panic payload");
    }
}
