# msp-insights-py

The PyO3 seam spike (see `../msp-insights/docs/pyo3-seam.md`): one loaded
court, flat column queries, the ported metric blocks and the body.

## Build

The extension links the port as a library and DuckDB the same way the binary
does:

```bash
export MSP_DUCKDB_DIR=/path/to/duckdb    # holds libduckdb.so and duckdb.h
export PYO3_PYTHON=/vokk/home/lauri/dev/megaspeed/.venv/bin/python
cargo build --release
```

The result is `target/release/libmsp_insights.so`. Python imports it as
`msp_insights`, so give it that name on `sys.path`:

```bash
cp target/release/libmsp_insights.so /tmp/opencode/pyo3-scratch/msp_insights.so
```

`build.rs` bakes the DuckDB directory into the rpath, so a Python-loaded `.so`
finds `libduckdb.so` without `LD_LIBRARY_PATH` (verify with `ldd`).

## Surface

```python
import msp_insights

court = msp_insights.open(store, tenant)   # loads once; ~0.35 s
court.pr_rows(days)          # {"object_id": [...], "created": [...], ...}
court.interval_rows(days)    # {"pr": [...], "start": [...], "phase": [...], ...}
court.event_rows(days)       # one row per PR event; attributes as columns
court.holder_rows(days)      # holder hours + roster/pending_all/approved sets
court.story_rows(days)       # stories, events, event→sprint links, story→PR join
court.sprint_rows(days)      # SPRINT windows
court.business_hours(t1, t2, person=None)  # arbitrary spans, micros or ISO
court.metric("flow_efficiency", days)      # a whole ported block, as a dict
court.insights(days, level="team")         # the /api/insights body, as a dict
```

`prove_data.py` compares every query with `analysis.ballcourt`,
`analysis.jira` and `analysis.calendar` on a live store and computes
`rework_loops` from the columns alone.

Properties: `store`, `tenant`, `prs`, `intervals`, `snapshot`.

The handle owns the court; queries never reload it. `open()` and every query
run under `Python::detach` (the GIL is released). Errors are `RuntimeError`s
carrying the Rust message. There is no process-wide cache: a second `open()`
loads again (~0.34 s); the cache key (store mtime/size, tenant, calendar file
stamps) is the product's job.

## Driver

`spike.py` computes the cycle median and the flow-efficiency numbers from the
columns, compares them with `analysis.rules.cycle_time` and
`analysis.rules.flow_efficiency` on the same store, and prints the timings:

```bash
MSP_INSIGHTS_SO=$PWD/target/release/libmsp_insights.so \
  /vokk/home/lauri/dev/megaspeed/.venv/bin/python spike.py
```
