"""The extension's failure modes: a wrong library and a panicking query.

Two rows of docs/port-review.md §5 are about how the seam *fails*, and neither
had a test:

* a `libduckdb.so` from another release is silent memory corruption, because
  `duck.rs` passes `duckdb_result` by value — the extension now refuses at
  import and at every `open`;
* a Rust panic reaches Python as `PanicException`, a `BaseException`, so every
  `except Exception` in `server/rust_compute.py` misses it and the request dies
  as an unhandled ASGI error — the entry points now catch it and return the
  same `PyRuntimeError` a refusal uses.

What this module can and cannot exercise: the refusal *predicate* and its
message are unit-tested in `duck.rs` (`cargo test`), and the wired-in check is
proved here against the one library this process links (a second `libduckdb.so`
is not in the repo). The panic boundary is proved end to end through
`msp_insights._panic_guard`, which runs a real panicking closure through the
same `guard` every query body uses, and then through the wrapper, so the
`EngineUnavailable` a route turns into a 503 is exercised too.

    python -m pytest tests/test_rust_failure_modes.py
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path
from unittest import mock

import msp_insights

from server import rust_compute


class PanicBoundaryTests(unittest.TestCase):
    def test_a_panic_arrives_as_a_runtime_error(self):
        with self.assertRaises(RuntimeError) as caught:
            msp_insights._panic_guard("panic")
        # RuntimeError, so the wrapper's `except Exception` sees it: a
        # PanicException would not be an Exception and would escape every one.
        self.assertIsInstance(caught.exception, Exception)
        self.assertIn("the panic boundary panicked", str(caught.exception))
        self.assertIn("the boundary probe", str(caught.exception))

    def test_a_formatted_panic_payload_keeps_its_text(self):
        with self.assertRaises(RuntimeError) as caught:
            msp_insights._panic_guard("message")
        self.assertIn("the boundary probe: 3", str(caught.exception))

    def test_the_guard_does_not_change_an_answer(self):
        self.assertEqual(msp_insights._panic_guard("ok"), "no panic")

    def test_the_wrapper_turns_a_panic_into_a_refusal(self):
        with mock.patch.object(
            rust_compute, "_handle",
            side_effect=RuntimeError("delivery panicked: index out of bounds"),
        ):
            with self.assertRaises(rust_compute.EngineUnavailable) as caught:
                rust_compute.delivery(
                    tenant="fixture", path=Path("store.duckdb"),
                )
        # the route maps this to a 503 with the extension's reason; a panic is
        # not the artefact case, so it is not retryable
        self.assertIn("delivery panicked: index out of bounds",
                      caught.exception.reason)
        self.assertFalse(caught.exception.retryable)
        self.assertFalse(caught.exception.artifact)


class DuckDbVersionTests(unittest.TestCase):
    def test_the_linked_library_is_the_header_line(self):
        version = msp_insights.build_info()["duckdb"]
        self.assertRegex(version, re.compile(r"^v2\.0(\.|$)"))

    def test_the_extension_runs_its_version_check_at_import(self):
        # `build_info` reads the checked version, so a library from another
        # line would fail here rather than report it: the same helper the
        # module initialiser calls.
        from importlib import reload

        module = reload(msp_insights)
        self.assertRegex(module.build_info()["duckdb"], re.compile(r"^v2\.0"))


if __name__ == "__main__":
    unittest.main()
