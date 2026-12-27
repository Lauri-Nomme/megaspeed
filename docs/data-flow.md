# Data flow across components

A navigable map of where data comes from, how a request travels through the
service, and where the **Rust / Python boundary** sits. Written against
`v0.68.0` (`50106437`) and the `con-cleanup` that follows it.

The diagrams are [Mermaid](https://mermaid.js.org/): they render on GitHub, in
VS Code's Markdown preview, and on <https://mermaid.live> if you paste a block.
File paths are relative to the repository root and link to the source.

## Contents

- [0. In one screen](#0-in-one-screen)
- [1. Component map](#1-component-map)
- [2. The three request lanes](#2-the-three-request-lanes)
  - [Lane A — Rust computes, Python forwards](#lane-a--rust-computes-python-forwards)
  - [Lane B — Rust loads, Python views](#lane-b--rust-loads-python-views)
  - [Lane C — Python reads DuckDB directly](#lane-c--python-reads-duckdb-directly)
- [3. DuckDB data map](#3-duckdb-data-map)
  - [3.1 Tables and who reads them](#31-tables-and-who-reads-them)
  - [3.2 What actually crosses into Python](#32-what-actually-crosses-into-python)
  - [3.3 Direct Python SQL](#33-direct-python-sql)
- [4. The Rust/Python boundary (PyO3 seam)](#4-the-rustpython-boundary-pyo3-seam)
- [5. Route → lane map](#5-route--lane-map)
- [6. The policy-lab artefact](#6-the-policy-lab-artefact)
- [7. The query API](#7-the-query-api)
- [8. Startup, identity and failure modes](#8-startup-identity-and-failure-modes)
- [9. What remains Python (by design)](#9-what-remains-python-by-design)
- [10. File index](#10-file-index)
- [11. Invariants — what to touch when](#11-invariants--what-to-touch-when)

---

## 0. In one screen

- **DuckDB** is the only persistent source: five tables (`events`, `objects`,
  `event_objects`, `ingest_runs`, `annotations`).
- **Rust (`msp_insights`)** is the only analysis engine. It reads the store with
  its own DuckDB C-API binding (`duck.rs`), builds one `Court` and one
  `JiraData` per store version, and answers every analysis call.
- **Python (`server/app.py` + `analysis/*`)** owns the HTTP surface, the page
  views, the query document layer, the policy-lab maths and the annotations
  table. It reaches Rust through one PyO3 extension in three shapes: computed
  **JSON payloads**, **column adapters** that rebuild Python objects for the
  views, and a few **getters**.
- **The boundary** is `server/rust_*.py` on the Python side and
  `rust/msp-insights-py/src/lib.rs` (`Handle`) on the Rust side. A refusal is a
  loud 503 (`EngineUnavailable` / retryable `StoreLocked`); there is no Python
  engine to fall back to.

---

## 1. Component map

```mermaid
flowchart LR
  UI["Browser UI<br/>OpenCode plugin<br/>(digest · query · delivery)"]

  subgraph HTTP["HTTP surface — Python"]
    API["server/app.py<br/>45 routes"]
    VIEWS["Python views<br/>server/digest.py · server/what_next.py<br/>analysis/tickets.py · verdict.py · trend.py<br/>forecast.py · before_after.py · aging.py · stability.py"]
    QL["Query layer — Python<br/>server/query_layer.py<br/>analysis/query_facts.py<br/>analysis/query_registry.py"]
    LAB["Policy lab — Python<br/>analysis/simulation.py<br/>analysis/advice.py"]
  end

  subgraph SEAM["Python seam — server/rust_*.py"]
    RC["server/rust_compute.py<br/>wrappers · handle/inputs cache<br/>Paths · refusal mapping · identity"]
    SI["server/rust_tickets.py<br/>StoreInputs — lazy adapter inputs"]
    RCourt["server/rust_court.py<br/>BallCourt from columns<br/>cheap shell + graph"]
    RJira["server/rust_jira.py<br/>JiraData from columns"]
  end

  subgraph RS["Rust extension — msp_insights"]
    HANDLE["PyO3 Handle<br/>rust/msp-insights-py/src/lib.rs<br/>39 methods + module fns"]
    ENGINE["Engine<br/>rust/msp-insights/src/*.rs<br/>court · substrate · blocks · rows<br/>payloads · insights · query_samples"]
    DUCK["duck.rs<br/>DuckDB 2.0 C API<br/>version check · read-only open"]
  end

  DB[("DuckDB store<br/>events · objects · event_objects<br/>ingest_runs · annotations")]
  CAL["Calendar YAML<br/>config/ + data/TENANT/"]
  ART[("Policy-lab artefact<br/>data/TENANT/.cache/advice/SHA.json")]
  GOLD["Golden + baseline gates<br/>tests/support/golden/ · tools/parity_gate.sh"]

  UI --> API
  API --> VIEWS
  API --> QL
  API --> RC
  API --> SI
  VIEWS --> SI
  VIEWS --> RC
  QL --> SI
  QL --> RC
  LAB --> RC
  API -.->|"annotations · health · raw browse"| DB
  SI --> RCourt
  SI --> RJira
  RCourt -->|"pr_rows · interval_rows · event_rows · holder_rows"| HANDLE
  RJira -->|"jira_adapter"| HANDLE
  SI -->|"threads · sizes · bots"| HANDLE
  RC --> HANDLE
  HANDLE --> ENGINE
  ENGINE --> DUCK
  DUCK -->|"read-only"| DB
  ENGINE -.->|"reads"| CAL
  ENGINE -.->|"reads"| ART
  LAB -.->|"writes artefact"| ART
  API -.->|"writes annotations (read-write conn)"| DB
  GOLD -.->|"verifies"| ENGINE
```

---

## 2. The three request lanes

Every route is one of three shapes. The choice is per route, not per layer.

```mermaid
flowchart TD
  R["HTTP request"] --> LANE{"what does the route need?"}
  LANE -->|"a computed answer"| A["Lane A<br/>Rust payload / block → Python forwards JSON"]
  LANE -->|"page/view over objects"| B["Lane B<br/>Rust columns → Python objects → Python view"]
  LANE -->|"annotations · health · raw browse"| C["Lane C<br/>Python reads DuckDB directly"]
  A --> OUT["JSONResponse"]
  B --> OUT
  C --> OUT
```

### Lane A — Rust computes, Python forwards

The route calls a wrapper in [`server/rust_compute.py`](../server/rust_compute.py);
the wrapper resolves/caches a `Handle` (one per store version) and calls a
PyO3 method. The engine works inside `py.detach` (GIL released), builds a
`serde_json::Value`, and the handle `pythonize`s it into a Python dict. The
route only adds the envelope (`ok`, `tenant`, `repo`, calendar identity) and
serialises.

```mermaid
sequenceDiagram
  autonumber
  participant C as Client
  participant A as server/app.py route
  participant W as server/rust_compute.py
  participant H as msp_insights.Handle (PyO3)
  participant E as Rust engine
  participant D as DuckDB

  C->>A: GET /api/insights?days=28
  A->>W: rust_compute.insights(days=28, level, repo, caps, paths)
  W->>H: handle.insights(...) (cached per store version)
  rect rgba(230, 240, 255, 0.5)
    Note over H,E: GIL released — engine work
    H->>E: insights::body(...)
    E->>D: court/Jira already loaded (first call only)
    E-->>H: serde_json::Value (body)
  end
  H-->>W: pythonized dict
  W-->>A: dict
  A-->>C: JSONResponse
  Note over W,H: refusal → EngineUnavailable → 503<br/>retryable only for a missing lab artefact
```

Wrappers in `server/rust_compute.py` (grouped):

| group | wrapper → Handle method | returns |
|---|---|---|
| body | `insights` → `insights` | the 22-key insights body |
| blocks | `metrics` → `metrics` | batched ported blocks (17 names) |
| payloads | `delivery`, `aging`, `queues`, `blocking_graph`, `stability`, `sprints`, `sprint_portfolio`, `sprint_outcomes`, `pr_size_distribution`, `done_keys` | one page/analysis payload each |
| query | `query_samples`, `query_session`, `query_context`, `query_sprint_lens`, `query_pr_size_distribution` | sample batches, sprint lens, PR-size histogram |
| adapters | `store_inputs`, `court_adapter` | Lane B inputs |
| identity | `available`, `engine_status`, `check_engine`, `engine_build_info` | build/SHA/duckdb status |

### Lane B — Rust loads, Python views

Page views still live in Python (`analysis/tickets.py`, `verdict.py`,
`trend.py`, `forecast.py`, `before_after.py`, `aging.py`, `server/digest.py`,
`what_next.py`, …). They read the same `BallCourt` / `JiraData` objects the
old loaders produced, but those objects are now rebuilt from **columns** the
extension projects out of its Rust model.

```mermaid
flowchart LR
  R["route with ?repo= / view"] --> SI["_store_inputs(tenant, path)<br/>server/app.py → rust_compute.store_inputs"]
  SI --> ST["StoreInputs (rust_tickets.py)<br/>lazy per part, cached per store version"]
  ST -->|"cheap shell — any route"| SH["_LazyCourt cheap fields<br/>snapshot · calendar · bots · sentinels<br/>repos · source_facts · events count"]
  ST -->|"first graph field read"| CT["rust_court.build<br/>pr_rows · interval_rows · event_rows · holder_rows"]
  ST -->|"first field read"| JR["rust_jira.build<br/>jira_adapter columns"]
  ST -->|"first read"| TH["threads · open_threads · sizes · gaps"]
  CT --> PY["Python BallCourt<br/>PRState · Interval · Event · Charge"]
  JR --> PYJ["Python JiraData<br/>Story · Cycle · Sprint"]
  PT["analysis.tickets · verdict · trend · forecast<br/>before_after · digest · what_next"] --> PY
  PT --> PYJ
  TH --> PT
  HANDLE["msp_insights.Handle"] --> CT
  HANDLE --> JR
  HANDLE --> TH
```

Key details:

- **Cheap shell.** `_LazyCourt._CHEAP_COURT` answers snapshot, calendar,
  sentinels, bots, `repos`, sources, `source_facts`, events count, `hours_mode`,
  `business_hours`, … without materialising the object graph. `repos` comes
  from the handle's in-memory court (`StoreInputs.repos`), so `_repo_param`
  validates `?repo=` without building the graph. Routes that only need those
  (e.g. `/api/delivery`, `/api/blocking?days=…`, `/api/aging?days=…`) never
  build the court object graph.
- **Lazy parts.** `court`, `jira`, `threads`, `open_threads`, `sizes`, `gaps`,
  `benchmarks` build on first attribute access, once, under the store inputs'
  lock; a lock at that point raises `StoreLocked` (the retryable 503).
- **One Python graph per store version** (cached by `rust_compute`); the
  extension keeps its own Rust `Court`/`JiraData` in memory for the same store
  (the double representation is the main remaining duplication — see §11).

### Lane C — Python reads DuckDB directly

Only where Python owns a read the extension does not serve:

```mermaid
flowchart LR
  R1["/api/annotations GET"] --> AC["analysis/annotations.py<br/>load · save · delete"]
  R2["/api/trend · /api/trend/compare<br/>/api/query/catalog · /api/query"] --> AC
  AC --> AN[("annotations")]
  R3["/api/health"] --> SUM["ingest.store.summary(con)<br/>events · objects · ingest_runs counts"]
  R3 --> BOTS["analysis.ballcourt.load_bots(con)<br/>objects WHERE PERSON"]
  SUM --> DB
  BOTS --> DB
  R4["/api/events · /api/events/counts · /api/objects"] --> Q["server/query.py<br/>raw filters/paging/aggregation"]
  Q --> DB
  R5["/api/query/catalog"] --> SNAP["_catalog_snapshot(con)<br/>max(as_of) ingest_runs / max(ts) events"]
  SNAP --> DB
  DB[("DuckDB store")]
```

`store_conn(path)` is the read-only connection (retry + `StoreBusy` on an
ingest lock); `store_write_conn(path)` is the single read-write connection,
used only by the annotation endpoints (BEGIN/COMMIT/ROLLBACK around one row).
After the `con-cleanup`, `/api/insights`, `/api/verdict`, `/api/digest/overview`
and `/api/simulate` open no connection at all; Lane C's direct SQL and the
annotation read/write paths are the callers left.

---

## 3. DuckDB data map

### 3.1 Tables and who reads them

```mermaid
flowchart LR
  subgraph TABLES["DuckDB tables"]
    EV[("events<br/>bitemporal event log<br/>as_of · ts · activity · actor<br/>repo · pr_id · attributes")]
    OB[("objects<br/>PR · COMMIT · PRREV · THREAD<br/>STORY · EPIC · SPRINT · PERSON · TICKET<br/>attributes JSON")]
    EO[("event_objects<br/>event_key → object_type/object_id")]
    IR[("ingest_runs<br/>as_of · source · counters")]
    AN[("annotations<br/>Python-owned writes")]
  end

  subgraph RSQL["Rust SQL — duck.rs"]
    L["load.rs — court<br/>PR/COMMIT objects · events · event_objects"]
    J["jira.rs — ticket layer<br/>STORY/EPIC/SPRINT · story events · sprint links"]
    T["threads.rs — review threads"]
    S["sources.rs — ingest_runs"]
  end

  subgraph RMODEL["Rust model (one per handle)"]
    COURT["Court — PRs · intervals (derived)<br/>events · holders · calendar"]
    JIRA["JiraData — stories · events · sprints"]
    THREADS["Thread rows · sizes · bots"]
  end

  subgraph OUT["Crosses into Python"]
    JSON["JSON payloads<br/>insights · blocks · delivery · queues<br/>sprint lens · pr-size · stability ..."]
    COLS["column adapters<br/>pr_rows · interval_rows · event_rows<br/>holder_rows · jira_adapter · thread_rows · pr_sizes"]
  end

  EV --> L
  OB --> L
  EO --> L
  EV --> J
  OB --> J
  EO --> J
  OB --> T
  IR --> S
  L --> COURT
  J --> JIRA
  T --> THREADS
  COURT --> JSON
  JIRA --> JSON
  THREADS --> JSON
  COURT --> COLS
  JIRA --> COLS
  THREADS --> COLS
```

Rust reads `events`, `objects`, `event_objects`, `ingest_runs` (plus
`information_schema` probes for old stores). **Intervals, holders, rounds and
the other derived shapes are not tables** — they are computed in Rust from the
event log and projected either into payloads or into adapter columns.

On the reference store (2,758 PRs / 34,721 intervals / 85,895 event rows /
44,964 objects / 220,392 links / 5 runs):

| table / kind | rows | shape | read by |
|---|---:|---|---|
| `events` | 85,895 | bitemporal event log (activity, actor, attributes) | Rust `load.rs` + `jira.rs`; Python `/api/events`, counts, `summary` |
| `objects` PR | 2,758 | PR attributes, refs, diff sizes | Rust `load.rs`, `rules.rs` (pr_sizes) |
| `objects` STORY / EPIC / SPRINT | 2,363 / 72 / 107 | ticket objects + attributes | Rust `jira.rs` |
| `objects` THREAD | 14,204 | review threads + labels | Rust `threads.rs` |
| `objects` PERSON | 217 | actor kind → bots | Rust load; Python `load_bots` (health) |
| `objects` COMMIT / PRREV / TICKET | 18,021 / 5,907 / 1,315 | consumed inside Rust (counts/joins only; not exported as rows) | Rust `load.rs`, `jira.rs` |
| `event_objects` | 220,392 | event ↔ object links | Rust `load.rs`, `jira.rs`; Python raw browse |
| `ingest_runs` | 5 | run summary / source facts | Rust `sources.rs`; Python `summary`, `_catalog_snapshot` |
| `annotations` | 0 | team annotations | **Python only** (`analysis/annotations.py`) |

### 3.2 What actually crosses into Python

The adapter columns are the projection of the Rust model a view needs. On the
reference store, for a request that builds the **full all-time** graph:

| Python input (`StoreInputs.*`) | Handle call | rows × cols | trigger |
|---|---|---:|---|
| `court` (graph) | `pr_rows(None, True)` | 2,758 × 22 | first graph field read (`prs`, `intervals`, …) |
| | `interval_rows(None, span)` | 34,721 × 19 | same |
| | `event_rows(None, span)` | 45,104 × 19 | same (PR events in window) |
| | `holder_rows(None, span)` | 53,506 × 7 | same |
| `jira` | `jira_adapter()` | 2,363 stories · 34,251 story events · 107 sprints · 72 epics × 36 cols | first `inputs.jira` field read |
| `gaps` | `jira_adapter(False)` | stories only (no event columns) | first `inputs.gaps` |
| `threads` | `thread_rows()` | 14,204 × 12 | first `inputs.threads` |
| `open_threads` | `open_thread_rows()` | 11,765 × 2 | first `inputs.open_threads` |
| `sizes` | `pr_sizes()` | 2,758 entries | first `inputs.sizes` |
| cheap shell | getters: `snapshot`, `events`, `bots`, `sentinels`, `repos`, `source_facts`, `calendar_info` | tiny | any `_store_inputs` call |

That is ~190k row-records on a full all-time load. The rest of the DuckDB rows
(COMMIT/PRREV/TICKET objects, `event_objects` links) stay inside Rust.

Separately, **computed payloads** cross the same boundary as JSON dicts — e.g.
the insights body is ~1 MB (22 keys, 27 metric blocks) at `days=1882`. Those
are answers, not raw rows.

### 3.3 Direct Python SQL

| module | SQL | routes | why Python |
|---|---|---|---|
| `analysis/annotations.py` | `SELECT`/`INSERT`/`DELETE` on `annotations` | `/api/annotations`, `/api/trend`, `/api/trend/compare`, `/api/query/catalog`, `/api/query` | the table is Python-owned (the only writer) |
| `ingest/store.py:summary` | `events` count/min/max; `objects` count by type; `ingest_runs` latest/last-PR/all runs | `/api/health`, `_tenant_health` | cheap read; opening a handle loads the whole court |
| `analysis/ballcourt.py:load_bots` | `objects WHERE object_type='PERSON'` attributes | `/api/health` | cheap bot list without a handle |
| `server/query.py` | `events`, `objects`, `event_objects` filters/counts/paging/groups | `/api/events`, `/api/events/counts`, `/api/objects` | raw browse API (pre-dates the port) |
| `server/app.py:_catalog_snapshot` | `SELECT max(as_of) FROM ingest_runs` / `max(ts) FROM events` | `/api/query/catalog` | catalog snapshot without a handle |

No other shipped Python module touches DuckDB. In particular, after the
`con-cleanup`, `/api/insights`, `/api/verdict`, `/api/digest/overview` and
`/api/simulate` do **not** open a connection: the lab takes its sizes/bots from
the adapter and its blocks from the extension.

---

## 4. The Rust/Python boundary (PyO3 seam)

```mermaid
flowchart LR
  subgraph PYSIDE["Python — server/rust_*.py"]
    RC["rust_compute.py<br/>_handle · _store_inputs caches<br/>Paths · wrappers · StoreLocked/EngineUnavailable"]
    RT["rust_tickets.py<br/>StoreInputs · _LazyCourt · _LazyJira"]
    RCO["rust_court.py<br/>_dt · shell · build · _CalendarShim"]
    RJ["rust_jira.py<br/>build from columns"]
  end
  subgraph BRIDGE["PyO3 — rust/msp-insights-py/src/lib.rs"]
    H["Handle pyclass<br/>interior Mutex caches + OnceCell<br/>py.detach · guard catch_unwind"]
    F["module fns: open · build_info<br/>column_schema · _panic_guard · __version__"]
  end
  subgraph ENGINE["Rust — rust/msp-insights/src"]
    PYAPI["pyapi.rs · jira_adapter.rs — columns"]
    LOAD["load.rs · model.rs · calendar.rs · sources.rs · threads.rs"]
    SUB["substrate.rs · facts.rs · prpass.rs · cycle.rs"]
    BLK["blocks · rules · survival · rules · jira · wtd<br/>worklog · sprint · sprint_lens · sprint_portfolio<br/>stability · yield_block · delivery · queues<br/>blocking · sentinels · aging · stack · legend"]
    BODY["insights.rs · suggestions.rs · payload.rs · batch.rs"]
    QS["query_samples.rs"]
    DUCK["duck.rs"]
  end
  RC --> H
  RT --> H
  RCO --> H
  RJ --> H
  H --> PYAPI
  H --> LOAD
  H --> SUB
  H --> BLK
  H --> BODY
  H --> QS
  LOAD --> DUCK
```

`Handle` surface (39 methods, grouped):

| group | methods |
|---|---|
| store & court getters | `store`, `store_floor`, `snapshot`, `events`, `prs`, `intervals`, `repos`, `first_pr`, `first_interval`, `bots`, `sentinels`, `sentinel_after_peers`, `source_facts` |
| calendar | `calendar_info`, `calendar_summary`, `business_hours`, `day_bounds`, `working_days` |
| column adapters | `pr_rows`, `interval_rows`, `event_rows`, `holder_rows`, `thread_rows`, `open_thread_rows`, `jira_adapter`, `pr_sizes` |
| analysis payloads | `insights`, `delivery`, `aging`, `queues`, `blocking_graph`, `stability`, `sprints`, `sprint_portfolio`, `sprint_outcomes`, `pr_size_distribution`, `done_keys` |
| batched blocks | `metrics` (17 ported block names; optional `mode` for aging) |
| query samples | `query_samples` (called inside a `query_session` context) |
| module functions | `open(store, tenant, calendar, data_dir, service_root)`, `build_info()`, `column_schema()`, `_panic_guard(kind)`, `__version__` |

What the boundary **is**:

- **Arguments in:** store path, tenant, `Paths(calendar, data_dir, service_root)`,
  epoch-microsecond windows `(start, end)`, `days`, `repo`, caps `(commits, lines)`,
  `level`, `mode`, small flags (`legend`, `kind`, `only`, `limit`, `bucket`).
- **Values out:** either JSON-shaped Python objects (`dict`/`list`/`str`/`int`/
  `float`/`None` via `pythonize`) for payloads and column adapters, or plain
  getters (`int`, `str`, `list[str]`, `set[str]`).
- **Events:** panics are caught at the boundary (`guard.rs`, `catch_unwind`)
  and raised as `RuntimeError`; a refusal is mapped by
  `rust_compute._refusal` to `EngineUnavailable` (503, `retryable` only for a
  missing policy-lab artefact); a DuckDB lock is `StoreLocked` (503
  `retryable: true`); driver text (path/PID/user) is scrubbed from bodies.
- **Identity:** `build_info()` carries version, git SHA, dirty flag, `built_at`,
  source hash and the linked DuckDB version; `check_engine` compares it with
  `.git/HEAD` and the Rust sources at import (§8).

---

## 5. Route → lane map

```mermaid
flowchart TD
  API["server/app.py — 45 routes"]
  API --> META["service / meta<br/>/api/tenants · /api/meta · /api/calendar<br/>/api/eval · /api/screenshot"]
  API --> PURE["mostly Rust payloads (+ cheap shell)<br/>/api/insights · /api/verdict · /api/digest/overview<br/>/api/delivery · /api/blocking · /api/aging · /api/queues<br/>/api/sprints · /api/sprint/{id} · /api/pr-size"]
  API --> VIEW["Python view over adapter graph<br/>/api/ticket/{key} · /api/epic/{key} · /api/epics<br/>/api/trend · /api/trend/compare · /api/forecast<br/>/api/digest/* (views) · /api/simulate · /api/query"]
  API --> DIRECT["direct DuckDB<br/>/api/health · /api/events · /api/events/counts<br/>/api/objects · /api/annotations · /api/query/catalog"]
```

| route group | lane | Rust provides | Python still does |
|---|---|---|---|
| `/api/insights` | A (+lab) | the whole 22-key body | lab artefact build on first miss; envelope |
| `/api/verdict`, `/api/digest/overview` | A + B | insights body (ranked rules) | Python verdict ladder / digest view; reads the adapter court for rules |
| `/api/delivery`, `/api/blocking`, `/api/aging`, `/api/queues` | A (cheap shell) | whole payload (`queues` legend included; aging thresholds for all modes) | envelope, repo validation from the handle's `repos`, calendar id |
| `/api/sprints`, `/api/sprint/{id}` | A + B | sprint lens, portfolio, outcomes | sprint detail view |
| `/api/pr-size` | A | `pr_size_distribution` | envelope |
| `/api/digest/{flow,reviews,worklog,hygiene}` | A + B | `metrics`/`stability`/`delivery`/`done_keys` blocks | digest page composition over the adapter objects |
| `/api/digest/{people,person,sprints,sprint,ticket,epic,epics,what-next}` | B (+A blocks) | `queues`/`delivery`/`aging`/`sprint_portfolio`/`sprint_outcomes` | page views, ticket/epic views, what-next ranking |
| `/api/ticket/{key}`, `/api/epic/{key}`, `/api/epics` | B | columns via adapter (court, Jira, threads, benchmarks) | ticket/epic page views |
| `/api/trend` | B + A | blocks via provider (`rust_compute.metrics`), stability strip | series orchestration, custom counts, annotations |
| `/api/trend/compare` | B | — (same trend functions) | comparison view, annotations |
| `/api/forecast` | B + A | stability strip | Monte Carlo / bootstrap |
| `/api/simulate` | B + A | blocks (`refinement_cost`, `stability`, historical `cycle_time`/`flow_efficiency`) + sizes/bots from adapter | policy-lab simulation maths |
| `/api/query` | A + B | `query_samples` batches, `pr_size_distribution`, sprint lens (inside session) | document compile/validate, dims, filters, aggregation, annotations |
| `/api/query/catalog` | direct + registry | — | registry projection, annotations, catalog snapshot |
| `/api/health`, `/api/events`, `/api/events/counts`, `/api/objects` | C | — (other than version/meta) | direct SQL |
| `/api/annotations` (GET/POST/DELETE) | C | — | annotations CRUD (read-write connection) |
| `/api/tenants`, `/api/meta`, `/api/calendar`, `/api/eval`, `/api/screenshot` | — | `build_info` for `/api/meta` | config/filesystem/harness |

---

## 6. The policy-lab artefact

The policy lab is the one calibrated simulation: `analysis/simulation.py` +
`advice.py`. It is not a second engine — the extension reads its **artefact**.
`_ensure_policy_lab` (app.py) builds it once, under one lock, per
`(tenant, store, stamp, calendar, window, repo)`.

```mermaid
sequenceDiagram
  autonumber
  participant R as /api/insights · /api/verdict · /api/digest/overview
  participant W as rust_compute.insights
  participant E as Rust insights body
  participant L as _ensure_policy_lab
  participant S as simulation.calibrate (Python)
  participant M as rust_compute.metrics
  participant F as .cache/advice/SHA.json

  R->>W: rust_compute.insights(days, level, repo, caps)
  W->>E: handle.insights(...)
  E-->>W: refusal: no policy-lab artefact
  W-->>R: EngineUnavailable(artifact=True, retryable=True)
  R->>L: _ensure_policy_lab(inputs, tenant, path, days, repo)
  L->>F: exists?
  alt artefact present
    F-->>L: report
  else missing
    L->>S: calibrate(court, window, ..., blocks=provider, sizes, bots)
    S->>M: metrics(["cycle_time","flow_efficiency"], window)
    M-->>S: historical block
    S-->>L: report, cacheable
    L->>F: write atomically (only if cacheable)
  end
  L-->>R: report
  R->>W: rust_compute.insights(...) again
  W->>E: reads the file, returns the 22-key body
  E-->>R: body 200
  Note over L,F: a failed build is memoised for a 30 s cooldown<br/>retryable 503 with the remaining cooldown; never a Python body
```

Artefact key = `(tenant, store path, file stamp, calendar key, window[0],
window[1], repo)`. The file is the one input both the engine and the lab
share.

---

## 7. The query API

`POST /api/query` takes a document (aggregate / series / compare / rows /
point) and executes it in `server/query_layer.py` over the adapter inputs.

```mermaid
flowchart TD
  Q["POST /api/query"] --> V["validate document<br/>query_layer + query_registry"]
  V --> S{"sample-only document?<br/>(no court dimension needed)"}
  S -->|"yes fast path"| CTX["rust_compute.query_context<br/>snapshot · floor · calendar"]
  CTX --> STUB["rust_court.sample_court<br/>a stub court with no graph"]
  STUB --> SES1["rust_compute.query_session(document metrics)"]
  S -->|"no — needs dims"| IN["_query_inputs → StoreInputs<br/>adapter court / Jira / threads / sizes"]
  IN --> SES2["rust_compute.query_session(...)"]
  SES1 --> EXEC["query_layer.execute(document, court, ...)"]
  SES2 --> EXEC
  EXEC --> EMIT["query_facts.emit per metric"]
  EMIT -->|"inside a session"| RS["extension query_samples batch<br/>one substrate per window"]
  RS --> EMIT
  EMIT --> ENV["envelope → trim to wire budget → cache"]
  ENV --> OUT["JSONResponse"]
  EXEC -.->|"dims only where needed"| DIMS["query_facts dims helpers<br/>first_review · review_round_events · sprint lens ·<br/>pr_size_distribution · delivery_list · blocking_graph"]
  DIMS --> IN
```

Inside a session, `query_facts.SAMPLE_SOURCE` is `rust_compute.query_samples`;
a refusal is a 503. Outside a session (unit callers) the hook answers `None`
and the test reference emitters are used. The catalog (`/api/query/catalog`)
reads `analysis/query_registry.py` (no court) plus annotations and the store
snapshot (direct SQL, Lane C).

---

## 8. Startup, identity and failure modes

```mermaid
flowchart TD
  B["boot server/app.py"] --> I["import msp_insights (hard dependency)"]
  I -->|"missing / import error"| F["refuse to start (RuntimeError)"]
  I -->|"ok"| E["rust_compute.check_engine()"]
  E --> S["compare build_info with checkout:<br/>SHA vs .git/HEAD · dirty flag<br/>source mtime/hash vs built_at<br/>Cargo.lock and Rust digest"]
  S -->|"problems & MEGASPEED_STRICT_ENGINE=1"| F2["refuse to start"]
  S -->|"problems, default"| W["log one 'engine identity:' warning<br/>/api/meta.engine shows problems"]
  S -->|"clean"| OK["serve"]
  OK --> O["Handle::open → check_library_version<br/>(DuckDB v2.0 line)"]
  O -->|"wrong library"| ERR["import/open error → 503"]
  O -->|"ok"| RUN["requests"]
  RUN --> P["engine panic → catch_unwind → RuntimeError"]
  P --> R503["EngineUnavailable → 503<br/>(no Python fallback)"]
  RUN --> LOCK["ingest lock → StoreLocked → 503 retryable"]
```

- `MEGASPEED_STRICT_ENGINE=1` (in the unit and the env template) fails closed.
- `/api/meta.engine` reports `{version, sha, dirty, built_at, duckdb, head,
  match, problems, source_newest_at}`.
- `msp_insights` is the only analysis engine; no route has a Python fallback.

---

## 9. What remains Python (by design)

| area | modules (≈ lines at v0.68.0) | why Python |
|---|---|---|
| policy lab maths | `analysis/simulation.py` (2,404), `advice.py` | calibrated simulation producing the artefact; not a second engine |
| page views | `analysis/tickets.py` (2,720), `verdict.py` (1,034), `forecast.py` (888), `trend.py` (828), `before_after.py` (612), `stability.py` (367, fallback only), `aging.py`, `analysis/rules.py` (1,109, helpers), `analysis/jira.py` (2,529, model+helpers), `analysis/ballcourt.py` (2,338, model+helpers), `server/digest.py` (2,722), `server/what_next.py` (1,043) | page composition, formatting, orchestration; numbers come from Rust blocks or helpers over the adapter objects |
| query document layer | `server/query_layer.py` (3,917), `analysis/query_facts.py` (1,910), `analysis/query_registry.py` (1,639) | compile/validate/aggregate documents; samples + sprint lens + PR-size distribution come from Rust |
| annotations | `analysis/annotations.py` | the server owns the `annotations` table |
| calendar loader | `analysis/calendar.py` (1,019) | YAML parsing/validation and the `_CalendarShim` fallback; day table is Rust-priced via the shim |
| vocabulary & classes | `analysis/vocabulary.py` (144), model classes | values only; classes the adapters type on |
| HTTP/boot | `server/app.py` (≈4,660), `server/query.py`, `server/rust_*.py` | routing, envelope, direct-SQL lanes, seam |
| test reference | `tests/support/court_fixture.py`, `large_store_fixture.py`, `golden/` | Python loaders for view tests; golden expectations recorded before the oracles were deleted |

---

## 10. File index

| path | role |
|---|---|
| [server/app.py](../server/app.py) | FastAPI app, 45 routes, `_store_inputs`, `_ensure_policy_lab`, route-level direct SQL |
| [server/rust_compute.py](../server/rust_compute.py) | PyO3 wrapper: handle/inputs cache, `Paths`, identity check, refusal mapping, all analysis wrappers |
| [server/rust_tickets.py](../server/rust_tickets.py) | `StoreInputs`, lazy court/Jira/threads/sizes/gaps adapters |
| [server/rust_court.py](../server/rust_court.py) | `BallCourt` shell + graph from columns, `_CalendarShim` |
| [server/rust_jira.py](../server/rust_jira.py) | `JiraData` from `jira_adapter` columns |
| [server/query_layer.py](../server/query_layer.py), [analysis/query_facts.py](../analysis/query_facts.py), [analysis/query_registry.py](../analysis/query_registry.py) | query document execution, sample emitters, catalog |
| [server/digest.py](../server/digest.py), [server/what_next.py](../server/what_next.py) | digest pages and morning brief views |
| [analysis/simulation.py](../analysis/simulation.py), [analysis/advice.py](../analysis/advice.py) | policy lab (artefact builder) |
| [analysis/annotations.py](../analysis/annotations.py) | annotations table (read/write) |
| [analysis/ballcourt.py](../analysis/ballcourt.py), [analysis/jira.py](../analysis/jira.py), [analysis/rules.py](../analysis/rules.py) | Python model classes + view helpers |
| [rust/msp-insights-py/src/lib.rs](../rust/msp-insights-py/src/lib.rs) | PyO3 `Handle`, module functions, `build.sh` install |
| [rust/msp-insights-py/src/guard.rs](../rust/msp-insights/src/guard.rs) | panic boundary (`catch_unwind`) |
| [rust/msp-insights/src/load.rs](../rust/msp-insights/src/load.rs), [model.rs](../rust/msp-insights/src/model.rs), [calendar.rs](../rust/msp-insights/src/calendar.rs), [sources.rs](../rust/msp-insights/src/sources.rs), [threads.rs](../rust/msp-insights/src/threads.rs) | court/Jira/thread loaders and Rust model |
| [rust/msp-insights/src/duck.rs](../rust/msp-insights/src/duck.rs) | DuckDB 2.0 C API binding |
| [rust/msp-insights/src/substrate.rs](../rust/msp-insights/src/substrate.rs), [facts.rs](../rust/msp-insights/src/facts.rs), [prpass.rs](../rust/msp-insights/src/prpass.rs), [cycle.rs](../rust/msp-insights/src/cycle.rs) | shared pass, facts, fused PR scan |
| [rust/msp-insights/src/blocks.rs](../rust/msp-insights/src/blocks.rs), [rules.rs](../rust/msp-insights/src/rules.rs), [survival.rs](../rust/msp-insights/src/survival.rs), [jira.rs](../rust/msp-insights/src/jira.rs), [wtd.rs](../rust/msp-insights/src/wtd.rs), [worklog.rs](../rust/msp-insights/src/worklog.rs), [sprint.rs](../rust/msp-insights/src/sprint.rs), [sprint_lens.rs](../rust/msp-insights/src/sprint_lens.rs), [sprint_portfolio.rs](../rust/msp-insights/src/sprint_portfolio.rs), [stability.rs](../rust/msp-insights/src/stability.rs), [yield_block.rs](../rust/msp-insights/src/yield_block.rs), [delivery.rs](../rust/msp-insights/src/delivery.rs), [queues.rs](../rust/msp-insights/src/queues.rs), [blocking.rs](../rust/msp-insights/src/blocking.rs), [sentinels.rs](../rust/msp-insights/src/sentinels.rs), [aging.rs](../rust/msp-insights/src/aging.rs), [stack.rs](../rust/msp-insights/src/stack.rs), [legend.rs](../rust/msp-insights/src/legend.rs) | the 31 metric blocks and page payloads |
| [rust/msp-insights/src/insights.rs](../rust/msp-insights/src/insights.rs), [suggestions.rs](../rust/msp-insights/src/suggestions.rs), [payload.rs](../rust/msp-insights/src/payload.rs), [batch.rs](../rust/msp-insights/src/batch.rs) | insights body, rules/suggestions, envelope, batched dispatch |
| [rust/msp-insights/src/query_samples.rs](../rust/msp-insights/src/query_samples.rs) | the ten query sample emitters |
| [rust/msp-insights/src/pyapi.rs](../rust/msp-insights/src/pyapi.rs), [jira_adapter.rs](../rust/msp-insights/src/jira_adapter.rs) | the one column-schema declaration and adapter projections |
| [tools/parity_gate.sh](../tools/parity_gate.sh), [tools/baselines/large_store.json](../tools/baselines/large_store.json) | checked-in surface baseline (122 answers) run twice across a restart |
| [tests/support/golden/](../tests/support/golden/) | golden expectations for blocks, body, court dump, query samples, sprint/queue/delivery payloads |
| [docs/port-status.md](port-status.md), [docs/arch-review.md](arch-review.md), [docs/port-review-2.md](port-review-2.md) | the living port map, architecture review, closure verification |

---

## 11. Invariants — what to touch when

- **A new analysis route**: call a `rust_compute` wrapper, let a refusal map
  through `_store_error` to 503; never fall back to a Python computation.
- **A new Rust block**: implement in `rust/msp-insights/src`, add it to
  `batch::NAMES` if it is a block, expose it through `Handle` (reusing the
  handle's `OnceCell` court/Jira/threads/sizes and cached calendar — no new
  DuckDB open per call), add a golden/parity test, and a wrapper in
  `rust_compute.py`.
- **A new column on an adapter**: declare it in the one `columns!` table in
  `pyapi.rs` (or `jira_adapter::COLUMN_KEYS`); the Rust test dumps
  `column_schema()` and a Python test checks every reader key against it.
- **A new view input**: prefer `inputs.court`/`inputs.jira` (lazy) only when
  the view genuinely walks the graph; otherwise use the cheap shell
  (`_CHEAP_COURT`) or a Rust payload.
- **Never** add a second DuckDB read for something the handle already loads;
  direct SQL is reserved for `annotations`, `/api/health`, the raw
  `/api/events`/`/api/objects` browse API, and the catalog snapshot.
- **Refusal semantics**: `EngineUnavailable` → 503 with `reason`/`detail`
  (driver text never in the body); `StoreLocked` → 503 `retryable: true`;
  a missing lab artefact is the one retryable repair (`_ensure_policy_lab`).
- **Gates**: full suite, `cargo test --release`, `tools/parity_gate.sh` (122
  matched twice, baseline byte-identical), large-fixture goldens, court dump,
  body oracle. The goldens are the reference — a change is a failure unless
  deliberate.
- **Identity**: bump/rebuild the extension when Rust changes; the service
  compares the baked SHA/source hash with the checkout at import
  (`MEGASPEED_STRICT_ENGINE=1` refuses on mismatch).
