# Should the DuckDB store be replaced, and by what?

**Short answer: no engine swap pays for itself at this shape.** The database is
5.7 % of the work; 94.3 % is Python compute over rows that are already in memory.
An infinitely fast engine would save at most **0.169 s of a cold request and 0 of
a warm one**.

## How this was measured

Live store (77 MB, 85,895 events, 2,758 PRs, 1,315 tickets), read-only, quiet box.

| what | how | result |
|---|---|---|
| SQL share of one payload | every `con.execute` wrapped and timed during a cold `_insights_payload` | **0.169 s of 2.977 s = 5.7 %**, 24 queries, slowest single 34.6 ms |
| storage format | same engine, full scan of 85,895 events, best of 3 | native table **60.1 ms**, Parquet zstd **70.7 ms** |
| engine vs language | Rust reimplementation's phase split against `_analysis_bundle` | DuckDB read + materialisation **0.159 s (rust) vs 0.169 s (python)** — the engine is not the differentiator; every other phase is (JSON 2.5×, timeline 3.4×, business hours 8.9×) |
| route totals, warm | handlers called in-process, real store | 0.02 s (`/api/verdict`) to 0.90 s (`/api/insights`); the DB appears only in the once-per-process bundle build and in `/api/events`' three queries (~54 ms) |

Two things this measurement does **not** do, stated so the numbers are not
over-read: it does not time individual queries inside a warm route (the
connection outlives the query, so connection lifetime is not SQL time), and
third-party benchmarks are absent — the web search tool returned 401 during this
work, so every number here is local and none is cited.

## The ceiling

```
cold payload build      2.977 s
  SQL                   0.169 s   5.7 %   <- the entire prize
  compute outside SQL   2.808 s  94.3 %
warm payload build      0.72-0.90 s      <- bundle cached, SQL ~0
```

The bundle is cached per process, so a warm request issues no bundle SQL at all.
Replacing the engine therefore speeds up **the first request after a restart or
an import**, and nothing else.

## Candidates, and what each would actually buy

| engine | shape | expected here | cost |
|---|---|---|---|
| **ClickHouse** | columnar server | scanning 2-4× faster than DuckDB on large data; at a 60 ms full-table scan that is tens of milliseconds. Best case still inside the 0.169 s ceiling | a daemon, a client library, a migration, and **it loses the single-file artifact** the airgap import depends on |
| **Polars / Arrow** | in-process columnar, not a database | would replace *the store read and JSON decode* (~0.169 s) and could host the analysis itself — the only candidate that touches the 2.808 s | rewrites the analysis layer, not the storage |
| **DataFusion** | embedded Arrow, Rust | same class as DuckDB at this size; no measured reason to move | a Rust dependency in a Python service |
| **SQLite** | row store | slower on JSON attribute scans, faster on point lookups; net negative for these queries | simpler ops only — a legitimate non-performance reason |
| **PostgreSQL / Timescale** | row store, server | worse on scans, better on concurrency and durability | server, migration, and the airgap story changes |
| **QuestDB / InfluxDB** | time-series ingest | the write path is not a bottleneck either: the whole events table exports to Parquet in 0.20 s | wrong problem |

## Where the time actually is

```
_analysis_bundle   1.00 s   of which SQL 0.169
  attribute JSON   0.173 s  (2.5x faster in Rust)
  timeline walk    0.340 s  (3.4x faster in Rust)
  business hours   0.130 s  (8.9x faster in Rust, now fixed in Python)
  grouping/sort    0.252 s  (2.0x faster in Rust)
rules.insights     0.91 s -> 0.55 s target
```

Every line is an algorithm, not a storage engine: parse each row once, index the
calendar day table, walk each PR once, sort each cohort once instead of per row.
The measured proof that algorithms beat engines here: `delivery_list` went
**0.092 s -> 0.032 s** by moving one sort out of a per-row loop, with the same
DuckDB and the same rows.

## When to revisit

- **The store grows ~10×.** At 860k events the full scan is ~600 ms and the read
  share rises toward 20 %; an engine choice starts to matter.
- **Concurrency becomes a requirement.** DuckDB allows many readers *or* one
  writer. Today an ingest run makes reads retry and then 503 (`StoreBusy`). If
  the service must read while an import writes, that is a real reason to move —
  to PostgreSQL for transactional concurrency, or ClickHouse for analytical
  scale. Not for speed.
- **The analysis moves into SQL.** If the per-person episode math were expressed
  as SQL, the engine would become the hot path and the comparison would be worth
  redoing.

## One fragility found while measuring

`server/query.py:176` joins a relation built by `con.values(...)` and refers to it
by the Python variable name `scope`. DuckDB resolves that through a replacement
scan of the caller's local variables, so **any proxy or wrapper around the
connection breaks the query** (observed: `Catalog Error: Table with name scope
does not exist`). It works in production, but it is a hidden coupling between a
SQL string and a local variable name; registering the relation as a view would
remove it.
