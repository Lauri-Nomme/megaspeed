# msp-insights-py

The PyO3 seam spike (see `../msp-insights/docs/pyo3-seam.md`): one loaded
court, flat column queries, the ported metric blocks and the body.

## Build

The extension links the port as a library and DuckDB the same way the binary
does. The default DuckDB directory is `<repo>/duckdb` for both build scripts, so
a clean checkout needs no environment:

```bash
bash rust/msp-insights/tools/fetch-duckdb.sh   # -> <repo>/duckdb
./rust/msp-insights-py/build.sh                # builds and installs into the venv
```

`build.sh` uses `<repo>/.venv/bin/python` by default; override the library
directory with `MSP_DUCKDB_DIR`, the interpreter with `MSP_SERVICE_PYTHON`, and
the install path with `MSP_INSIGHTS_INSTALL`. To build the `.so` without
installing it:

```bash
cd rust/msp-insights-py && cargo build --release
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
court.business_hours(t1, t2, person=None)  # arbitrary spans, micros or ISO
court.insights(days, level="team")         # the /api/insights body, as a dict
```

`prove_data.py` compares the column queries with `analysis.ballcourt` and
`analysis.calendar` on a live store and computes `rework_loops` from the
columns alone. The single-block `metric()` and the `story_rows`/`sprint_rows`
column queries are gone: they had no production caller (docs/port-review.md
§6.7), and the ticket layer's live shape is `jira_adapter`.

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
