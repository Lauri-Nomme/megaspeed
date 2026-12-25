# Python in Rust: the seam the service never had

Why replacing `/api/insights` deleted no Python, what was considered instead, and
the design of the spike that tries the one shape where Python's logic can stay
while Rust owns the data.

## 1. The problem, stated precisely

The Python is not layered. Views import the analysis package and call metric
functions directly, passing the **in-memory court by reference**:

```python
court = bundle.court                       # 34,721 intervals, 79,626 events, ~200 MB
cycle = insights_rules.cycle_time(court, window)     # digest.py does this
rounds = insights_rules.rework_loops(court, window)
```

So there is no substitution point smaller than a *view*. Measured callers:

| layer | callers |
|---|---|
| `ballcourt.load`, `jira.load`, `calendar` | ~35 routes |
| the 27 metric functions | `digest.py`, `trend.py`, `stability.py`, `tickets.py`, `query_facts.py`, `before_after.py` |
| `insights()`, `templates()`, `rank()`, `at_stake()`, `cap_drill_down()` | `/api/insights`, `/api/verdict`, `/api/digest/overview` |

That is why the completed Rust port of the insights route deleted **zero** Python
lines, and why the deletion ladder is coarse:

| tier | Python deleted | effort |
|---|---:|---|
| T1 assembly (insights/verdict/overview) | ~2.3k lines (5 %) | 2–3 units |
| T2 metric callers (digests, tickets, trend, stability, query) | ~11.4k (27 %) | 6–10 units |
| T3 substrate + statistics (ballcourt, jira, calendar, aging, forecast, lab, query layer) | ~32k (77 %) | 10–16 units |

## 2. Options considered, and why they lose

**gRPC service.** A transport does not create a seam. Either the service exposes
the court (≈200 MB per call, absurd) or pre-aggregated results (then the
aggregation is the view logic and has to move to Rust anyway). It doubles the
court during any partial migration and adds a cache-coherence protocol. It is
the right answer only when there are several workers or several boxes; this
service is one process, 305 MB.

**CPython in WASM.** Feasible on the interpreter side — `analysis/` is pure
stdlib, no numpy/pandas/C extensions (only `zoneinfo` tzdata, `pathlib` configs,
one `threading` lock). But the views walk a Python object graph: inside a guest,
either copy ~200 MB of objects in (Rust court + guest court ≈ 400 MB, plus
marshal per request) or proxy every attribute access over the boundary
(10⁵–10⁶ crossings, seconds). Both require writing the data shim first, so
"everything works from day one" is false; and it deletes nothing — the Python
stays Python, just slower (CPython-on-WASI is 1.5–3× native). Sandbox isolation
is its real use case; our code is trusted.

**Port the views.** Deletes everything, but it is T2/T3: 20–30 units, and every
view is rewritten against `Json` instead of dicts.

## 3. The shape this document proposes

**Rust owns the data; Python stays the view layer; nothing but flat columns
crosses the boundary.**

```
Python process
  ├── views (digests, tickets, trend, …)        ← unchanged logic, new data access
  └── msp_insights (PyO3 extension)
        ├── Court handle  (opaque; owns intervals, events, facts, cycles)
        └── coarse queries → flat columns / small structs
DuckDB  ← opened once by the extension, read-only
```

Two rules make it work:

1. **No object graph crosses.** A query returns columns — e.g. 2,758 PR rows as
   `(object_id, created, closed, hours, rounds, …)` in parallel arrays — not a
   list of proxies. Attribute-by-attribute proxying is the WASM failure mode at
   a cheaper price.
2. **Queries are named after what a view needs**, not after the storage. Ten to
   twenty of them cover the digests, tickets, trend and rules views.

Sketch of the Python-visible surface:

```python
import msp_insights
court = msp_insights.open(store, tenant)          # loads once; cached in the extension
court.pr_rows(days)          -> {"object_id": [...], "created": [...], "hours": [...], ...}
court.interval_rows(days)    -> {"pr": [...], "start": [...], "phase": [...], "hours": [...]}
court.story_rows(days)       -> {...}
court.metric("flow_efficiency", days)             # a whole metric block, for porting incrementally
court.insights(days, level="team")                # the full body (already ported)
```

The metric block and the body are already ported and verified, so they can be
exposed immediately; the row queries are the new piece.

## 4. Why this deletes Python (and where)

* `ballcourt.py` (3,245), `jira.py` (4,318), `calendar.py` (1,024) leave Python
  as soon as the views read columns instead of the graph — **8.6k lines**, and
  the 200 MB court exists once, in Rust.
* The views keep their aggregation logic; only their data access changes. That
  is the "seam" the codebase lacks today.
* Each later port (a metric block, a view) shrinks the remaining Python instead
  of duplicating it. The full-service target stays T3, but the intermediate
  states are coherent: one court, one cache, no double implementation of the
  same numbers.
* The Rust already owns: court, jira load, calendar, 27 metrics, suggestions,
  legend, delivery rows, aging thresholds. The spike's job is the boundary.

## 5. Costs and risks

* **Boundary cost.** A PyO3 call is ~0.1–1 µs; 2,758 PR rows as 6 `f64`/`u64`
  columns is ~130 KB, passed as `Vec<…>` in microseconds. Compare with
  materialising 200 MB of Python objects today.
* **Python 3.14.** The venv is 3.14; the pyo3 version must support it. If it
  does not, that is a finding, not a detail — it decides the architecture.
* **GIL and threads.** Views are sync; the classify worker pool is separate.
  Queries must not hold the GIL across a long load, or must document it.
* **DuckDB ownership.** One read-only connection owned by the extension; the
  rpath must find `libduckdb.so` exactly as the binary does.
* **Caches.** The extension replaces `_analysis_bundle`; invalidation on ingest
  and calendar edits becomes the extension's job (store mtime, calendar hash).
* **Tests.** pytest needs the extension built; CI needs a build step.
* **Error mapping.** Rust errors must surface as Python exceptions the views can
  handle.

## 6. Spike scope (this branch)

A spike, not the product:

1. Make the crate build as a library as well as a binary.
2. A PyO3 extension that opens a court once and exposes **one handle and two
   coarse queries** (PR rows; interval rows) plus the already-ported
   `metric("flow_efficiency")` and `insights()`.
3. A Python driver that computes a real view (cycle median + flow efficiency
   over the cohort) from the columns and compares it with the Python
   implementation, both values and time.
4. Measured: open (once), query latency, view time, and the boundary overhead
   versus building the same data as Python objects.
5. A go/no-go on the architecture with the numbers, including whether pyo3
   supports the venv's Python.

Success is not "it runs": it is **the same numbers in less time with one court**,
and a measured boundary cost small enough that the views' remaining Python is
not the bottleneck.
