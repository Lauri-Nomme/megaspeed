//! The PyO3 seam: one loaded court, coarse column queries (docs/pyo3-seam.md).
//!
//! Rust owns the data; the Python views read flat columns. The handle owns the
//! court for its lifetime; every query computes what it needs from that court
//! under `Python::detach` (the GIL is released), and only column vectors cross
//! back.

use std::collections::{BTreeMap, HashMap};
use std::sync::{Arc, Mutex};

use pyo3::exceptions::{PyRuntimeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::PyDict;

extern crate msp_insights as port;

use port::calendar::Calendar;
use port::duck::Duckdb;
use port::json::Out;
use port::load;
use port::model::Court as PortCourt;
use port::payload;
use port::pyapi;

fn runtime(error: String) -> PyErr {
    PyRuntimeError::new_err(error)
}

/// Run one entry point's body with a panic turned into a refusal.
///
/// A panic that crosses the PyO3 boundary arrives as `PanicException`, a
/// `BaseException`: no `except Exception` in `server/rust_compute.py` would see
/// it, so the route would die as an unhandled ASGI error instead of answering
/// the 503 a refusal produces. `port::guard::catch` is the same boundary for
/// plain `Result`s (and is unit-tested there); this is its PyO3 shape, and
/// `_panic_guard` below proves it end to end.
fn guard<T>(what: &str, body: impl FnOnce() -> PyResult<T>) -> PyResult<T> {
    match std::panic::catch_unwind(std::panic::AssertUnwindSafe(body)) {
        Ok(result) => result,
        Err(payload) => Err(runtime(format!(
            "{what} panicked: {}",
            port::guard::panic_message(&*payload)
        ))),
    }
}

/// A timestamp as epoch microseconds: an int/float is already one; a string is
/// ISO (`2026-06-24T12:19:27Z`) or the store's naive form.
fn micros(value: &Bound<'_, pyo3::PyAny>) -> PyResult<i64> {
    if let Ok(micros) = value.extract::<i64>() {
        return Ok(micros);
    }
    if let Ok(micros) = value.extract::<f64>() {
        return Ok(micros as i64);
    }
    let text: String = value.extract()?;
    if let Ok(parsed) = chrono::DateTime::parse_from_rfc3339(&text) {
        return Ok(parsed.timestamp_micros());
    }
    for format in ["%Y-%m-%dT%H:%M:%S%.f", "%Y-%m-%d %H:%M:%S%.f", "%Y-%m-%dT%H:%M:%S"] {
        if let Ok(parsed) = chrono::NaiveDateTime::parse_from_str(&text, format) {
            return Ok(parsed.and_utc().timestamp_micros());
        }
    }
    Err(PyValueError::new_err(format!(
        "cannot parse timestamp {text:?}; pass epoch microseconds or ISO-8601"
    )))
}

/// The default calendar, layered with the tenant's, exactly as the binary's
/// `calendar_for` does: `MSP_CALENDAR` or `<repo>/config/calendar.default.yaml`
/// plus `<data dir>/<tenant>/calendar.yaml` when it exists. A service passes
/// its effective files explicitly, so the numbers match its Python path.
fn calendar_for(
    store: &str,
    tenant: &str,
    calendar: Option<&str>,
    data_dir: Option<&str>,
) -> Result<(Option<Calendar>, Option<String>, Option<String>), String> {
    let calendar_path = calendar
        .map(|path| path.to_string())
        .or_else(|| std::env::var("MSP_CALENDAR").ok())
        .unwrap_or_else(|| {
            format!(
                "{}/../../config/calendar.default.yaml",
                env!("CARGO_MANIFEST_DIR")
            )
        });
    let dir = data_dir.unwrap_or_else(|| store_dir(store));
    let tenant_path = format!("{dir}/{tenant}/calendar.yaml");
    if std::path::Path::new(&calendar_path).exists() {
        match Calendar::load(&calendar_path, Some(&tenant_path)) {
            Ok(calendar) => Ok((Some(calendar), Some(calendar_path), None)),
            // a malformed calendar is never fatal (analysis.calendar): the
            // analysis runs wall-clock and every payload carries the reason
            Err(error) => Ok((None, Some(calendar_path), Some(error))),
        }
    } else {
        Ok((None, Some(calendar_path), None))
    }
}

fn load_court(
    store: &str,
    tenant: &str,
    calendar: Option<&str>,
    data_dir: Option<&str>,
) -> Result<(PortCourt, Option<Calendar>, Option<String>, Option<String>), String> {
    let (calendar, calendar_path, calendar_error) =
        calendar_for(store, tenant, calendar, data_dir)?;
    let mut db = Duckdb::open_read_only(store)?;
    // prd/40: process-level precedence policy, read once per store version
    // (`MEGASPEED_SENTINEL_AFTER_PEERS=0` lets the sentinel review in parallel)
    let sentinel_after_peers = std::env::var("MEGASPEED_SENTINEL_AFTER_PEERS")
        .map(|value| {
            !matches!(
                value.trim().to_ascii_lowercase().as_str(),
                "0" | "false" | "off" | "no"
            )
        })
        .unwrap_or(true);
    let mut court = load::load(
        &mut db, store, tenant, calendar.as_ref(), sentinel_after_peers,
    )?;
    court.calendar_error = calendar_error.clone();
    Ok((court, calendar, calendar_path, calendar_error))
}

/// The service root the Python module defaults to when the caller omits it.
///
/// The Python service always passes its own root; a direct caller gets the
/// checkout derived at build time (`CARGO_MANIFEST_DIR/../..`) or an explicit
/// `MSP_SERVICE_ROOT`, never a hard-coded machine path.
fn service_root() -> String {
    std::env::var("MSP_SERVICE_ROOT").unwrap_or_else(|_| {
        let manifest = std::path::Path::new(env!("CARGO_MANIFEST_DIR"));
        manifest
            .parent()
            .and_then(std::path::Path::parent)
            .map(|root| root.to_string_lossy().into_owned())
            .unwrap_or_else(|| String::from("."))
    })
}

fn store_dir(store: &str) -> &str {
    match store.rsplit_once('/') {
        Some((dir, _file)) => dir,
        None => ".",
    }
}

/// One loaded court, owned by the handle. `open()` builds it once; queries
/// never reload it.
#[pyclass(name = "Court")]
struct Handle {
    store: String,
    tenant: String,
    court: PortCourt,
    calendar: Option<Calendar>,
    /// The calendar file the advice key is built from (the service passes its
    /// effective `MEGASPEED_CALENDAR_CONFIG`).
    calendar_path: Option<String>,
    /// Why a configured calendar was ignored (a broken config), if it was.
    calendar_error: Option<String>,
    /// `<data dir>/.cache/advice` is where the policy-lab artefact lives; the
    /// service passes its tenants dir.
    data_dir: String,
    service_root: String,
    /// The store-wide request inputs (jira, threads, sizes), read once.
    inputs: Mutex<Option<Arc<payload::Inputs>>>,
    /// The ticket layer alone: the delivery list and the aging rows read the
    /// Jira and nothing else, so they must not load the threads and PR sizes
    /// `inputs()` carries.
    tickets: Mutex<Option<Arc<port::jira::JiraData>>>,
    /// The thread rows, loaded on first use: only the delivery page's
    /// `open_threads` counts read them.
    thread_rows: Mutex<Option<Arc<Vec<port::threads::Thread>>>>,
    /// The PR sizes, loaded on first use: the reviews digest and the size
    /// blocks read them.
    sizes: Mutex<Option<Arc<HashMap<String, port::rules::SizeInfo>>>>,
    /// The repo slices derived from the court and the ticket layer, per repo.
    scoped_courts: Mutex<HashMap<String, Arc<PortCourt>>>,
    scoped_jira: Mutex<HashMap<String, Arc<port::jira::JiraData>>>,
    /// Every story's cycle, per scope ("" is the whole court, else the repo):
    /// the Python memoises `_cycle` on the story, so a Jira-only request must
    /// not rebuild 2,000 cycles it already derived.
    cycles: Mutex<HashMap<String, Arc<HashMap<String, port::cycle::Cycle>>>>,
}

impl Handle {
    /// The store inputs, loaded on first use; the handle already invalidates
    /// on the store/calendar stamps the wrapper keys it by. The Jira half is
    /// the ticket layer's own cached `JiraData` — a route that reads both the
    /// batched metrics and the delivery page must not build it twice, and the
    /// Python adapter already built a `JiraData` from the same rows.
    fn inputs(&self) -> Result<Arc<payload::Inputs>, String> {
        if let Some(inputs) = self.inputs.lock().unwrap().as_ref() {
            return Ok(inputs.clone());
        }
        let data = self.jira()?;
        let threads = self.threads()?;
        let sizes = self.size_map()?;
        let inputs = Arc::new(payload::Inputs { data, threads, sizes });
        let mut guard = self.inputs.lock().unwrap();
        if let Some(existing) = guard.as_ref() {
            return Ok(existing.clone());
        }
        *guard = Some(inputs.clone());
        Ok(inputs)
    }

    /// `analysis.rules.load_pr_sizes`, cached: the reviews digest and the size
    /// blocks share one read of the PR objects.
    fn size_map(&self) -> Result<Arc<HashMap<String, port::rules::SizeInfo>>, String> {
        if let Some(sizes) = self.sizes.lock().unwrap().as_ref() {
            return Ok(sizes.clone());
        }
        let mut db = Duckdb::open_read_only(&self.store)?;
        let sizes = Arc::new(port::rules::load_pr_sizes(&mut db)?);
        let mut guard = self.sizes.lock().unwrap();
        if let Some(existing) = guard.as_ref() {
            return Ok(existing.clone());
        }
        *guard = Some(sizes.clone());
        Ok(sizes)
    }

    fn jira(&self) -> Result<Arc<port::jira::JiraData>, String> {
        if let Some(data) = self.tickets.lock().unwrap().as_ref() {
            return Ok(data.clone());
        }
        let mut db = Duckdb::open_read_only(&self.store)?;
        let data = Arc::new(port::jira::load(&mut db, &self.court)?);
        let mut guard = self.tickets.lock().unwrap();
        if let Some(existing) = guard.as_ref() {
            return Ok(existing.clone());
        }
        *guard = Some(data.clone());
        Ok(data)
    }

    fn threads(&self) -> Result<Arc<Vec<port::threads::Thread>>, String> {
        if let Some(rows) = self.thread_rows.lock().unwrap().as_ref() {
            return Ok(rows.clone());
        }
        let mut db = Duckdb::open_read_only(&self.store)?;
        let rows = Arc::new(port::threads::load(&mut db)?);
        let mut guard = self.thread_rows.lock().unwrap();
        if let Some(existing) = guard.as_ref() {
            return Ok(existing.clone());
        }
        *guard = Some(rows.clone());
        Ok(rows)
    }

    fn scoped_court(&self, repo: &str) -> Arc<PortCourt> {
        if let Some(court) = self.scoped_courts.lock().unwrap().get(repo) {
            return court.clone();
        }
        let court = Arc::new(self.court.scope_to_repo(repo));
        self.scoped_courts
            .lock()
            .unwrap()
            .insert(repo.to_string(), court.clone());
        court
    }

    /// Every story's cycle for one scope, built once per handle.
    fn all_cycles(
        &self,
        court: &PortCourt,
        data: &port::jira::JiraData,
        scope: &str,
    ) -> Arc<HashMap<String, port::cycle::Cycle>> {
        if let Some(hit) = self.cycles.lock().unwrap().get(scope) {
            return hit.clone();
        }
        let map: HashMap<String, port::cycle::Cycle> = data
            .stories
            .iter()
            .map(|story| (story.key.clone(), port::cycle::build(story, court)))
            .collect();
        let map = Arc::new(map);
        self.cycles
            .lock()
            .unwrap()
            .insert(scope.to_string(), map.clone());
        map
    }

    fn scoped_jira(
        &self,
        repo: &str,
        data: &port::jira::JiraData,
    ) -> Arc<port::jira::JiraData> {
        if let Some(scoped) = self.scoped_jira.lock().unwrap().get(repo) {
            return scoped.clone();
        }
        let scoped = Arc::new(port::jira::scope_to_repo(data, &self.court, repo));
        self.scoped_jira
            .lock()
            .unwrap()
            .insert(repo.to_string(), scoped.clone());
        scoped
    }
}

#[pymethods]
impl Handle {
    #[getter]
    fn store(&self) -> &str {
        &self.store
    }

    #[getter]
    fn tenant(&self) -> &str {
        &self.tenant
    }

    #[getter]
    fn prs(&self) -> usize {
        self.court.prs.len()
    }

    #[getter]
    fn intervals(&self) -> usize {
        self.court.intervals.len()
    }

    /// The whole live event log's size (`BallCourt.events`).
    #[getter]
    fn events(&self) -> i64 {
        self.court.events
    }

    /// The ingest watermark (epoch micros), the anchor every window uses.
    #[getter]
    fn snapshot(&self) -> i64 {
        self.court.snapshot
    }

    /// The store's PR repositories, sorted (the set `?repo=` validates against).
    #[getter]
    fn repos(&self) -> Vec<String> {
        self.court.repos().into_iter().map(String::from).collect()
    }

    /// The store-wide bot identities the review rules exclude.
    #[getter]
    fn bots(&self) -> Vec<String> {
        let mut bots: Vec<String> = self.court.bots.iter().cloned().collect();
        bots.sort();
        bots
    }

    /// The window's PR cohort as parallel columns (or every PR with
    /// `all_prs`, which is what the court adapter needs).
    #[pyo3(signature = (days=None, all_prs=false))]
    fn pr_rows(
        &self,
        py: Python<'_>,
        days: Option<f64>,
        all_prs: bool,
    ) -> PyResult<Py<PyAny>> {
        guard("pr_rows", || {
            let columns = py.detach(|| {
                pyapi::pr_columns(&self.court, self.calendar.as_ref(), days, all_prs)
            });
            let dict = PyDict::new(py);
            dict.set_item("object_id", columns.object_id)?;
            dict.set_item("repo", columns.repo)?;
            dict.set_item("number", columns.number)?;
            dict.set_item("ticket_keys", columns.ticket_keys)?;
            dict.set_item("source_ref", columns.source_ref)?;
            dict.set_item("target_ref", columns.target_ref)?;
            dict.set_item("lines_added", columns.lines_added)?;
            dict.set_item("lines_removed", columns.lines_removed)?;
            dict.set_item("created", columns.created)?;
            dict.set_item("closed", columns.closed)?;
            dict.set_item("state", columns.state)?;
            dict.set_item("author", columns.author)?;
            dict.set_item("commits", columns.commits)?;
            dict.set_item("rounds", columns.rounds)?;
            dict.set_item("approvals", columns.approvals)?;
            dict.set_item("first_review_hours", columns.first_review_hours)?;
            dict.set_item("closed_hours", columns.closed_hours)?;
            dict.set_item("age_hours", columns.age_hours)?;
            dict.set_item("elapsed_hours", columns.elapsed_hours)?;
            dict.set_item("touches", columns.touches)?;
            dict.set_item("credited_touches", columns.credited_touches)?;
            dict.set_item("touch_hours", columns.touch_hours)?;
            Ok(dict.into_any().unbind())
        })
    }

    /// The cohort PRs' intervals as parallel columns (pr index, start, end,
    /// phase, ball, holder, hours, commits).
    #[pyo3(signature = (days=None, window=None))]
    fn interval_rows(
        &self,
        py: Python<'_>,
        days: Option<f64>,
        window: Option<(i64, i64)>,
    ) -> PyResult<Py<PyAny>> {
        guard("interval_rows", || {
            let columns = py.detach(|| pyapi::interval_columns(&self.court, days, window));
            let dict = PyDict::new(py);
            dict.set_item("pr", columns.pr)?;
            dict.set_item("object_id", columns.object_id)?;
            dict.set_item("start", columns.start)?;
            dict.set_item("end", columns.end)?;
            dict.set_item("phase", columns.phase)?;
            dict.set_item("ball", columns.ball)?;
            dict.set_item("holder", columns.holder)?;
            dict.set_item("hours", columns.hours)?;
            dict.set_item("commits", columns.commits)?;
            dict.set_item("author", columns.author)?;
            dict.set_item("by", columns.by)?;
            dict.set_item("kind", columns.kind)?;
            dict.set_item("evidence", columns.evidence)?;
            dict.set_item("open", columns.open)?;
            dict.set_item("abandoned", columns.abandoned)?;
            dict.set_item("activity", columns.activity)?;
            dict.set_item("author_open", columns.author_open)?;
            dict.set_item("ready", columns.ready)?;
            dict.set_item("ci", columns.ci)?;
            Ok(dict.into_any().unbind())
        })
    }

    /// One row per event the court keeps, for the window's PR cohort.
    #[pyo3(signature = (days=None, window=None))]
    fn event_rows(
        &self,
        py: Python<'_>,
        days: Option<f64>,
        window: Option<(i64, i64)>,
    ) -> PyResult<Py<PyAny>> {
        guard("event_rows", || {
            let columns = py.detach(|| pyapi::event_columns(&self.court, days, window));
            let dict = PyDict::new(py);
            dict.set_item("pr", columns.pr)?;
            dict.set_item("object_id", columns.object_id)?;
            dict.set_item("key", columns.key)?;
            dict.set_item("ts", columns.ts)?;
            dict.set_item("activity", columns.activity)?;
            dict.set_item("actor", columns.actor)?;
            dict.set_item("push_class", columns.push_class)?;
            dict.set_item("cause", columns.cause)?;
            dict.set_item("to_status", columns.to_status)?;
            dict.set_item("from_status", columns.from_status)?;
            dict.set_item("change", columns.change)?;
            dict.set_item("severity", columns.severity)?;
            dict.set_item("result", columns.result)?;
            dict.set_item("state", columns.state)?;
            dict.set_item("points", columns.points)?;
            dict.set_item("sentinel", columns.sentinel)?;
            dict.set_item("approvals_lost", columns.approvals_lost)?;
            dict.set_item("thread_outcome", columns.thread_outcome)?;
            dict.set_item("comment_kind", columns.comment_kind)?;
            Ok(dict.into_any().unbind())
        })
    }

    /// Per interval: holders with their priced hours, and the three person
    /// sets the blocks read (in the Python list order).
    #[pyo3(signature = (days=None, window=None))]
    fn holder_rows(
        &self,
        py: Python<'_>,
        days: Option<f64>,
        window: Option<(i64, i64)>,
    ) -> PyResult<Py<PyAny>> {
        guard("holder_rows", || {
            let columns = py.detach(|| pyapi::holder_columns(&self.court, days, window));
            let dict = PyDict::new(py);
            dict.set_item("interval", columns.interval)?;
            dict.set_item("person", columns.person)?;
            dict.set_item("hours", columns.hours)?;
            dict.set_item("set_interval", columns.set_interval)?;
            dict.set_item("set_kind", columns.set_kind)?;
            dict.set_item("position", columns.position)?;
            dict.set_item("set_person", columns.set_person)?;
            Ok(dict.into_any().unbind())
        })
    }

    /// analysis.calendar.Calendar.business_hours for an arbitrary span.
    #[pyo3(signature = (t1, t2, person=None))]
    fn business_hours(
        &self,
        py: Python<'_>,
        t1: &Bound<'_, pyo3::PyAny>,
        t2: &Bound<'_, pyo3::PyAny>,
        person: Option<String>,
    ) -> PyResult<f64> {
        guard("business_hours", || {
            let start = micros(t1)?;
            let end = micros(t2)?;
            let calendar = match self.calendar.as_ref() {
                Some(calendar) => calendar,
                None => {
                    return Err(PyRuntimeError::new_err(
                        "no business-hours calendar configured for this handle",
                    ))
                }
            };
            Ok(py.detach(|| calendar.business_hours(person.as_deref(), start, end)))
        })
    }

    /// `analysis.calendar.Calendar.summary`: the day table the extension
    /// priced (the trend's holiday/vacation spans read it).
    fn calendar_summary(&self, py: Python<'_>) -> PyResult<Py<PyAny>> {
        guard("calendar_summary", || {
            let summary = match self.calendar.as_ref() {
                Some(calendar) => calendar.summary_json(),
                None => serde_json::Value::Null,
            };
            Ok(pythonize::pythonize(py, &summary)?.unbind())
        })
    }

    /// `analysis.calendar.Calendar.day_bounds`: the local day range as the
    /// store's naive-UTC micros (the vacation-impact rule reads it).
    fn day_bounds(&self, start: String, end: String) -> PyResult<(i64, i64)> {
        guard("day_bounds", || {
            let calendar = match self.calendar.as_ref() {
                Some(calendar) => calendar,
                None => {
                    return Err(PyRuntimeError::new_err(
                        "no business-hours calendar configured for this handle",
                    ))
                }
            };
            let start = chrono::NaiveDate::parse_from_str(&start, "%Y-%m-%d")
                .map_err(|exc| PyValueError::new_err(format!("bad start date: {exc}")))?;
            let end = chrono::NaiveDate::parse_from_str(&end, "%Y-%m-%d")
                .map_err(|exc| PyValueError::new_err(format!("bad end date: {exc}")))?;
            Ok(calendar.day_bounds(start, end))
        })
    }

    /// `analysis.calendar.working_days`: the working days in an inclusive
    /// date range (the sprint page's business-days-left and the digest's
    /// calendar math). The dates are the store's naive-UTC dates, and the walk
    /// interprets them the way the Python calendar does.
    fn working_days(&self, start: String, end: String) -> PyResult<i64> {
        guard("working_days", || {
            let calendar = match self.calendar.as_ref() {
                Some(calendar) => calendar,
                None => {
                    return Err(PyRuntimeError::new_err(
                        "no business-hours calendar configured for this handle",
                    ))
                }
            };
            let start = chrono::NaiveDate::parse_from_str(&start, "%Y-%m-%d")
                .map_err(|exc| PyValueError::new_err(format!("bad start date: {exc}")))?;
            let end = chrono::NaiveDate::parse_from_str(&end, "%Y-%m-%d")
                .map_err(|exc| PyValueError::new_err(format!("bad end date: {exc}")))?;
            Ok(calendar.working_days(None, start, end))
        })
    }

    /// analysis.ballcourt.delivery_list: the triage list.
    ///
    /// `window=(start_us, end_us)` or `days=` (the route's
    /// `window_from_events`); `repo` scopes the court and the ticket layer;
    /// `person`/`direction` ("owes" default, or "waits") narrow the rows the
    /// way prd/102 §1 does, and `person_filter` states the population.
    #[pyo3(signature = (window=None, days=None, repo=None, person=None, direction=None, page=false))]
    fn delivery(
        &self,
        py: Python<'_>,
        window: Option<(i64, i64)>,
        days: Option<f64>,
        repo: Option<String>,
        person: Option<String>,
        direction: Option<String>,
        page: bool,
    ) -> PyResult<Py<PyAny>> {
        guard("delivery", || {
            if let Some(repo) = repo.as_deref() {
                let repos = self.court.repos();
                if !repos.iter().any(|known| *known == repo) {
                    let list = if repos.is_empty() {
                        String::from("(none in this store)")
                    } else {
                        repos.join(", ")
                    };
                    return Err(PyValueError::new_err(format!(
                        "unknown repo {repo}: repo must be one of {list}"
                    )));
                }
            }
            let direction = direction.unwrap_or_else(|| String::from("owes"));
            // The page also carries `done_open` and the thread counts, so the route
            // does not need the Python bundle for them; `page=false` stays the bare
            // list the semantic tests compare with `delivery_list`.
            let block = py
                .detach(|| -> Result<serde_json::Value, port::delivery::PageRefused> {
                    let tickets = self.jira()?;
                    let threads = if page {
                        Some(self.threads()?)
                    } else {
                        None
                    };
                    let scoped = repo.as_deref().map(|repo| {
                        (
                            self.scoped_court(repo),
                            self.scoped_jira(repo, &tickets),
                        )
                    });
                    let court: &PortCourt = match &scoped {
                        Some((court, _data)) => court,
                        None => &self.court,
                    };
                    let data: &port::jira::JiraData = match &scoped {
                        Some((_court, data)) => data,
                        None => &tickets,
                    };
                    let window = match window {
                        Some(window) => window,
                        None => {
                            let first = court.first_interval_start().unwrap_or(court.snapshot);
                            port::metrics::window_bounds(court.snapshot, days, Some(first))
                        }
                    };
                    if page {
                        let cycles = self.all_cycles(court, data, repo.as_deref().unwrap_or(""));
                        let sub = port::substrate::Substrate::build(court, window, Some(data))
                            .with_cycles(cycles);
                        return Ok(port::delivery::page(
                            court,
                            &sub,
                            self.calendar.as_ref(),
                            data,
                            threads.as_deref().map(|rows| rows.as_slice()).unwrap_or(&[]),
                            window,
                            port::delivery::STALE_BUSINESS_DAYS,
                            person.as_deref(),
                            &direction,
                            repo.as_deref(),
                        )?);
                    }
                    let sub = port::substrate::Substrate::build(court, window, Some(data));
                    let done = port::jira::done_keys(data);
                    Ok(port::delivery::delivery_list(
                        court,
                        &sub,
                        self.calendar.as_ref(),
                        window,
                        port::delivery::STALE_BUSINESS_DAYS,
                        &done,
                        person.as_deref(),
                        &direction,
                    ))
                })
                .map_err(|refused| {
                    if refused.unknown_person {
                        pyo3::exceptions::PyLookupError::new_err(refused.message)
                    } else {
                        runtime(refused.message)
                    }
                })?;
            Ok(pythonize::pythonize(py, &block)?.unbind())
        })
    }

    /// The ticket layer as columns: STORY/EPIC objects with their raw
    /// attributes, the SPRINT objects and the STORY/EPIC events (raw attributes
    /// and SPRINT links), so the Python side can rebuild the loader's objects.
    #[pyo3(signature = (with_events = true))]
    fn jira_adapter(&self, py: Python<'_>, with_events: bool) -> PyResult<Py<PyAny>> {
        guard("jira_adapter", || {
            let block = py
                .detach(|| -> Result<serde_json::Value, String> {
                    let mut db = Duckdb::open_read_only(&self.store)?;
                    let adapter = port::jira_adapter::load(&mut db, with_events)?;
                    Ok(adapter.to_json())
                })
                .map_err(runtime)?;
            Ok(pythonize::pythonize(py, &block)?.unbind())
        })
    }

    /// `analysis.jira.done_keys`: the story keys that reached their done
    /// boundary, from the same ticket layer the batched blocks read.
    fn done_keys(&self, py: Python<'_>) -> PyResult<Vec<String>> {
        guard("done_keys", || {
            let data = self.jira().map_err(runtime)?;
            let keys: Vec<String> = py
                .detach(|| port::jira::done_keys(&data).into_iter().collect());
            Ok(keys)
        })
    }

    /// The review threads as columns (`rules.load_threads`' dicts).
    fn thread_rows(&self, py: Python<'_>) -> PyResult<Py<PyAny>> {
        guard("thread_rows", || {
            let rows = self.threads().map_err(runtime)?;
            let dict = PyDict::new(py);
            let mut object_id: Vec<String> = Vec::with_capacity(rows.len());
            let mut repo: Vec<String> = Vec::with_capacity(rows.len());
            let mut pr_id: Vec<Option<i64>> = Vec::with_capacity(rows.len());
            let mut state: Vec<Option<String>> = Vec::with_capacity(rows.len());
            let mut created: Vec<Option<i64>> = Vec::with_capacity(rows.len());
            let mut closed: Vec<Option<i64>> = Vec::with_capacity(rows.len());
            let mut comment_type: Vec<Option<String>> = Vec::with_capacity(rows.len());
            let mut outcome: Vec<Option<String>> = Vec::with_capacity(rows.len());
            let mut classifier: Vec<Option<String>> = Vec::with_capacity(rows.len());
            let mut comment_kind: Vec<String> = Vec::with_capacity(rows.len());
            let mut severity: Vec<Option<String>> = Vec::with_capacity(rows.len());
            let mut anchor: Vec<Option<String>> = Vec::with_capacity(rows.len());
            for row in rows.iter() {
                object_id.push(row.object_id.clone());
                repo.push(row.repo.clone());
                pr_id.push(row.pr_id);
                state.push(row.state.clone());
                created.push(row.created_at);
                closed.push(row.closed_at);
                comment_type.push(row.comment_type.clone());
                outcome.push(row.thread_outcome.clone());
                classifier.push(row.classifier_version.clone());
                comment_kind.push(
                    row.comment_kind
                        .clone()
                        .unwrap_or_else(|| String::from("review")),
                );
                severity.push(row.severity.clone());
                anchor.push(row.anchor_class.clone());
            }
            dict.set_item("object_id", object_id)?;
            dict.set_item("repo", repo)?;
            dict.set_item("pr_id", pr_id)?;
            dict.set_item("state", state)?;
            dict.set_item("created_at", created)?;
            dict.set_item("closed_at", closed)?;
            dict.set_item("comment_type", comment_type)?;
            dict.set_item("thread_outcome", outcome)?;
            dict.set_item("classifier_version", classifier)?;
            dict.set_item("comment_kind", comment_kind)?;
            dict.set_item("severity", severity)?;
            dict.set_item("anchor_class", anchor)?;
            Ok(dict.into_any().unbind())
        })
    }

    /// The open review threads, in the two columns the ticket page reads: its
    /// PR rows carry the open-thread count and nothing else about a thread.
    fn open_thread_rows(&self, py: Python<'_>) -> PyResult<Py<PyAny>> {
        guard("open_thread_rows", || {
            let rows = self.threads().map_err(runtime)?;
            let open: Vec<_> = rows.iter().filter(|row| row.closed_at.is_none()).collect();
            let dict = PyDict::new(py);
            dict.set_item(
                "repo",
                open.iter().map(|row| row.repo.clone()).collect::<Vec<String>>(),
            )?;
            dict.set_item(
                "pr_id",
                open.iter().map(|row| row.pr_id).collect::<Vec<Option<i64>>>(),
            )?;
            Ok(dict.into_any().unbind())
        })
    }

    /// `analysis.rules.load_pr_sizes`: one entry per PR whose size was
    /// captured, as `{diff_size, lines_added, lines_removed}`.
    fn pr_sizes(&self, py: Python<'_>) -> PyResult<Py<PyAny>> {
        guard("pr_sizes", || {
            let sizes = self.size_map().map_err(runtime)?;
            let out = PyDict::new(py);
            for (object_id, info) in sizes.iter() {
                let entry = PyDict::new(py);
                entry.set_item("diff_size", info.diff_size)?;
                entry.set_item("lines_added", info.lines_added)?;
                entry.set_item("lines_removed", info.lines_removed)?;
                out.set_item(object_id, entry)?;
            }
            Ok(out.into_any().unbind())
        })
    }

    /// The first PR's creation and the first interval start: the all-time
    /// window's floor for the ticket pages' court adapter.
    #[getter]
    fn first_pr(&self) -> Option<i64> {
        self.court.first_pr_created()
    }

    #[getter]
    fn first_interval(&self) -> Option<i64> {
        self.court.first_interval_start()
    }

    /// The earliest measured instant (`query_layer._store_floor`): the first PR
    /// or story, so a sample-only query can still name an all-time window.
    fn store_floor(&self) -> PyResult<Option<i64>> {
        guard("store_floor", || {
            let data = self.jira().map_err(runtime)?;
            let first_pr = self.court.prs.iter().map(|state| state.pr.created_ts).min();
            let first_story = data
                .stories
                .iter()
                .filter_map(|story| story.start())
                .min();
            Ok([first_pr, first_story].into_iter().flatten().min())
        })
    }

    /// prd/40: does the sentinel's pending clock open only after every peer
    /// answered? Read from `MEGASPEED_SENTINEL_AFTER_PEERS` at open.
    #[getter]
    fn sentinel_after_peers(&self) -> bool {
        self.court.sentinel_after_peers
    }

    /// prd/104: the forges built this store, and each run's measured facts
    /// (`analysis.ballcourt.load`'s `sources` / `source_facts`).
    fn source_facts(&self, py: Python<'_>) -> PyResult<Py<PyAny>> {
        guard("source_facts", || {
            let block = py
                .detach(|| -> Result<(Vec<String>, std::collections::HashMap<String, serde_json::Value>), String> {
                    let mut db = Duckdb::open_read_only(&self.store)?;
                    let facts = port::sources::load(&mut db)?;
                    Ok((facts.sources, facts.facts))
                })
                .map_err(runtime)?;
            let dict = PyDict::new(py);
            dict.set_item("sources", block.0)?;
            dict.set_item("facts", pythonize::pythonize(py, &block.1)?)?;
            Ok(dict.into_any().unbind())
        })
    }

    /// The store's sentinel pseudonyms, sorted: the one court identity the
    /// remaining consumers (the lab, the query layer) still read directly.
    fn sentinels(&self) -> Vec<String> {
        self.court.sentinels.iter().cloned().collect()
    }

    /// The calendar identity a court adapter presents: its id, its sentence and
    /// its default working window in minutes (the lab's hours-per-day).
    fn calendar_info(&self, py: Python<'_>) -> PyResult<Py<PyAny>> {
        guard("calendar_info", || {
            let dict = PyDict::new(py);
            match self.calendar.as_ref() {
                Some(calendar) => {
                    dict.set_item("available", true)?;
                    dict.set_item("id", calendar.calendar_id())?;
                    dict.set_item("description", calendar.describe())?;
                    let window = calendar.default_window_range();
                    dict.set_item("default_window", window)?;
                    dict.set_item("hours_per_day", calendar.default_window_hours())?;
                    dict.set_item("error", self.calendar_error.clone())?;
                }
                None => {
                    dict.set_item("available", false)?;
                    dict.set_item("id", "none")?;
                    dict.set_item(
                        "description",
                        "wall-clock hours (no working-hours calendar configured)",
                    )?;
                    dict.set_item("default_window", py.None())?;
                    dict.set_item("hours_per_day", py.None())?;
                    dict.set_item("error", self.calendar_error.clone())?;
                }
            }
            Ok(dict.into_any().unbind())
        })
    }

    /// analysis.ballcourt.blocking_graph: the weighted waiting graph.
    #[pyo3(signature = (window=None, days=None, level=None, repo=None))]
    fn blocking_graph(
        &self,
        py: Python<'_>,
        window: Option<(i64, i64)>,
        days: Option<f64>,
        level: Option<String>,
        repo: Option<String>,
    ) -> PyResult<Py<PyAny>> {
        guard("blocking_graph", || {
            let level = level.unwrap_or_else(|| String::from("queue"));
            if level != "queue" && level != "person" {
                return Err(PyValueError::new_err("level must be 'queue' or 'person'"));
            }
            if let Some(repo) = repo.as_deref() {
                let repos = self.court.repos();
                if !repos.iter().any(|known| *known == repo) {
                    let list = if repos.is_empty() {
                        String::from("(none in this store)")
                    } else {
                        repos.join(", ")
                    };
                    return Err(PyValueError::new_err(format!(
                        "unknown repo {repo}: repo must be one of {list}"
                    )));
                }
            }
            let block = py
                .detach(|| -> Result<serde_json::Value, String> {
                    let scoped = repo.as_deref().map(|repo| self.scoped_court(repo));
                    let court: &PortCourt = match &scoped {
                        Some(court) => court,
                        None => &self.court,
                    };
                    let window = match window {
                        Some(window) => window,
                        None => {
                            let first = court.first_interval_start().unwrap_or(court.snapshot);
                            port::metrics::window_bounds(court.snapshot, days, Some(first))
                        }
                    };
                    port::blocking::graph(court, self.calendar.as_ref(), &level, window)
                })
                .map_err(runtime)?;
            Ok(pythonize::pythonize(py, &block)?.unbind())
        })
    }

    /// analysis.query_facts' sample builders (wip, in_flight_age,
    /// review_wait/author_wait, cycle, segment_hours, throughput).
    ///
    /// One call, one substrate: a document's metrics share the walk. The rows
    /// carry the same sample id, value, window stamps, cohort and dims.
    #[pyo3(signature = (metrics, window=None, days=None, repo=None))]
    fn query_samples(
        &self,
        py: Python<'_>,
        metrics: Vec<String>,
        window: Option<(i64, i64)>,
        days: Option<f64>,
        repo: Option<String>,
    ) -> PyResult<Py<PyAny>> {
        guard("query_samples", || {
            if let Some(repo) = repo.as_deref() {
                let repos = self.court.repos();
                if !repos.iter().any(|known| *known == repo) {
                    let list = if repos.is_empty() {
                        String::from("(none in this store)")
                    } else {
                        repos.join(", ")
                    };
                    return Err(PyValueError::new_err(format!(
                        "unknown repo {repo}: repo must be one of {list}"
                    )));
                }
            }
            let block = py
                .detach(|| -> Result<serde_json::Value, String> {
                    let tickets = self.jira()?;
                    let scoped = repo.as_deref().map(|repo| {
                        (
                            self.scoped_court(repo),
                            self.scoped_jira(repo, &tickets),
                        )
                    });
                    let court: &PortCourt = match &scoped {
                        Some((court, _data)) => court,
                        None => &self.court,
                    };
                    let data: &port::jira::JiraData = match &scoped {
                        Some((_court, data)) => data,
                        None => &tickets,
                    };
                    let window = match window {
                        Some(window) => window,
                        None => {
                            let first = data
                                .stories
                                .iter()
                                .filter_map(|story| story.start())
                                .min();
                            port::metrics::window_for(court, days, first)
                        }
                    };
                    let cycles = self.all_cycles(court, data, repo.as_deref().unwrap_or(""));
                    Ok(port::query_samples::samples(
                        court,
                        self.calendar.as_ref(),
                        data,
                        window,
                        &metrics,
                        cycles,
                    ))
                })
                .map_err(runtime)?;
            Ok(pythonize::pythonize(py, &block)?.unbind())
        })
    }

    /// analysis.jira.sprints: the sprint lens — bands, scope and carry-over,
    /// plus the active sprint's at-risk forecast.
    ///
    /// `window=(start_us, end_us)` or `days=` (the routes' `rules.window_for`);
    /// `repo` scopes the court and the ticket layer.
    #[pyo3(signature = (window=None, days=None, repo=None))]
    fn sprints(
        &self,
        py: Python<'_>,
        window: Option<(i64, i64)>,
        days: Option<f64>,
        repo: Option<String>,
    ) -> PyResult<Py<PyAny>> {
        guard("sprints", || {
            if let Some(repo) = repo.as_deref() {
                let repos = self.court.repos();
                if !repos.iter().any(|known| *known == repo) {
                    let list = if repos.is_empty() {
                        String::from("(none in this store)")
                    } else {
                        repos.join(", ")
                    };
                    return Err(PyValueError::new_err(format!(
                        "unknown repo {repo}: repo must be one of {list}"
                    )));
                }
            }
            let block = py
                .detach(|| -> Result<serde_json::Value, String> {
                    let tickets = self.jira()?;
                    let scoped = repo.as_deref().map(|repo| {
                        (
                            self.scoped_court(repo),
                            self.scoped_jira(repo, &tickets),
                        )
                    });
                    let court: &PortCourt = match &scoped {
                        Some((court, _data)) => court,
                        None => &self.court,
                    };
                    let data: &port::jira::JiraData = match &scoped {
                        Some((_court, data)) => data,
                        None => &tickets,
                    };
                    let window = match window {
                        Some(window) => window,
                        None => {
                            let first = data
                                .stories
                                .iter()
                                .filter_map(|story| story.start())
                                .min();
                            port::metrics::window_for(court, days, first)
                        }
                    };
                    Ok(port::sprint_lens::payload(
                        court,
                        self.calendar.as_ref(),
                        data,
                        window,
                    ))
                })
                .map_err(runtime)?;
            Ok(pythonize::pythonize(py, &block)?.unbind())
        })
    }

    /// analysis.jira.sprints' per-sprint facts + the digest's sprint
    /// portfolio: one row per sprint in the window.
    ///
    /// `window=(start_us, end_us)` or `days=` (the route's `rules.window_for`);
    /// `repo` scopes the court and the ticket layer; `bands_in_window` applies
    /// the `/api/sprints` route's own band filter (the digest leaves it off).
    #[pyo3(signature = (window=None, days=None, repo=None, bands_in_window=false))]
    fn sprint_portfolio(
        &self,
        py: Python<'_>,
        window: Option<(i64, i64)>,
        days: Option<f64>,
        repo: Option<String>,
        bands_in_window: bool,
    ) -> PyResult<Py<PyAny>> {
        guard("sprint_portfolio", || {
            if let Some(repo) = repo.as_deref() {
                let repos = self.court.repos();
                if !repos.iter().any(|known| *known == repo) {
                    let list = if repos.is_empty() {
                        String::from("(none in this store)")
                    } else {
                        repos.join(", ")
                    };
                    return Err(PyValueError::new_err(format!(
                        "unknown repo {repo}: repo must be one of {list}"
                    )));
                }
            }
            let block = py
                .detach(|| -> Result<serde_json::Value, String> {
                    let tickets = self.jira()?;
                    let scoped = repo.as_deref().map(|repo| {
                        (
                            self.scoped_court(repo),
                            self.scoped_jira(repo, &tickets),
                        )
                    });
                    let court: &PortCourt = match &scoped {
                        Some((court, _data)) => court,
                        None => &self.court,
                    };
                    let data: &port::jira::JiraData = match &scoped {
                        Some((_court, data)) => data,
                        None => &tickets,
                    };
                    let window = match window {
                        Some(window) => window,
                        None => {
                            let first = data
                                .stories
                                .iter()
                                .filter_map(|story| story.start())
                                .min();
                            port::metrics::window_for(court, days, first)
                        }
                    };
                    let sub = port::substrate::Substrate::build(court, window, Some(data));
                    Ok(port::sprint_portfolio::portfolio(
                        court,
                        &sub,
                        self.calendar.as_ref(),
                        data,
                        window,
                        bands_in_window,
                    ))
                })
                .map_err(runtime)?;
            Ok(pythonize::pythonize(py, &block)?.unbind())
        })
    }

    /// analysis.aging.payload: the Aging page's thresholds, rows and feed.
    ///
    /// `window=(start_us, end_us)` or `days=` (the route's `window_for`);
    /// `kind` is "story" (default) or "pr", `stage` one of the stages the store
    /// can answer, `only` "all" (default) or "live", `mode` "self"/"fixed".
    #[pyo3(signature = (window=None, days=None, kind=None, stage=None, only=None, limit=None, mode=None, repo=None))]
    fn aging(
        &self,
        py: Python<'_>,
        window: Option<(i64, i64)>,
        days: Option<f64>,
        kind: Option<String>,
        stage: Option<String>,
        only: Option<String>,
        limit: Option<i64>,
        mode: Option<String>,
        repo: Option<String>,
    ) -> PyResult<Py<PyAny>> {
        guard("aging", || {
            let kind = kind.unwrap_or_else(|| String::from("story"));
            if kind != "story" && kind != "pr" {
                return Err(PyValueError::new_err(
                    "kind must be one of ['pr', 'story']",
                ));
            }
            let only = only.unwrap_or_else(|| String::from("all"));
            if only != "live" && only != "all" {
                return Err(PyValueError::new_err("only must be 'live' or 'all'"));
            }
            if let Some(repo) = repo.as_deref() {
                let repos = self.court.repos();
                if !repos.iter().any(|known| *known == repo) {
                    let list = if repos.is_empty() {
                        String::from("(none in this store)")
                    } else {
                        repos.join(", ")
                    };
                    return Err(PyValueError::new_err(format!(
                        "unknown repo {repo}: repo must be one of {list}"
                    )));
                }
            }
            let block = py
                .detach(|| -> Result<serde_json::Value, port::aging::Refused> {
                    let tickets = self.jira()?;
                    let scoped = repo.as_deref().map(|repo| {
                        (
                            self.scoped_court(repo),
                            self.scoped_jira(repo, &tickets),
                        )
                    });
                    let court: &PortCourt = match &scoped {
                        Some((court, _data)) => court,
                        None => &self.court,
                    };
                    let data: &port::jira::JiraData = match &scoped {
                        Some((_court, data)) => data,
                        None => &tickets,
                    };
                    let window = match window {
                        Some(window) => window,
                        None => {
                            let first = data
                                .stories
                                .iter()
                                .filter_map(|story| story.start())
                                .min();
                            port::metrics::window_for(court, days, first)
                        }
                    };
                    let cycles = self.all_cycles(court, data, repo.as_deref().unwrap_or(""));
                    let sub = port::substrate::Substrate::build(court, window, Some(data))
                        .with_cycles(cycles);
                    port::aging::payload(
                        court,
                        &sub,
                        self.calendar.as_ref(),
                        data,
                        &kind,
                        stage.as_deref(),
                        &only,
                        limit,
                        window,
                        mode.as_deref(),
                    )
                })
                .map_err(|refused| {
                    if refused.invalid {
                        PyValueError::new_err(refused.message)
                    } else {
                        runtime(refused.message)
                    }
                })?;
            Ok(pythonize::pythonize(py, &block)?.unbind())
        })
    }

    /// analysis.ballcourt.queue_series: per-person or per-queue streams.
    ///
    /// `window=(start_us, end_us)` or `days=` (the queues route's
    /// `window_from_events`); `level` is "person" (default) or "queue";
    /// `bucket_hours` defaults to the Python rule. `repo` scopes the court.
    #[pyo3(signature = (window=None, days=None, level=None, bucket_hours=None, repo=None))]
    fn queues(
        &self,
        py: Python<'_>,
        window: Option<(i64, i64)>,
        days: Option<f64>,
        level: Option<String>,
        bucket_hours: Option<f64>,
        repo: Option<String>,
    ) -> PyResult<Py<PyAny>> {
        guard("queues", || {
            let level = level.unwrap_or_else(|| String::from("person"));
            if level != "person" && level != "queue" {
                return Err(PyValueError::new_err("level must be 'queue' or 'person'"));
            }
            if let Some(repo) = repo.as_deref() {
                let repos = self.court.repos();
                if !repos.iter().any(|known| *known == repo) {
                    let list = if repos.is_empty() {
                        String::from("(none in this store)")
                    } else {
                        repos.join(", ")
                    };
                    return Err(PyValueError::new_err(format!(
                        "unknown repo {repo}: repo must be one of {list}"
                    )));
                }
            }
            let block = py
                .detach(|| -> Result<serde_json::Value, String> {
                    let scoped = repo.as_deref().map(|repo| self.scoped_court(repo));
                    let court: &PortCourt = match &scoped {
                        Some(court) => court,
                        None => &self.court,
                    };
                    let window = match window {
                        Some(window) => window,
                        None => {
                            let first = court.first_interval_start().unwrap_or(court.snapshot);
                            port::metrics::window_bounds(court.snapshot, days, Some(first))
                        }
                    };
                    let sub = port::substrate::Substrate::build(court, window, None);
                    port::queues::series(
                        court,
                        &sub,
                        self.calendar.as_ref(),
                        &level,
                        window,
                        bucket_hours,
                    )
                })
                .map_err(runtime)?;
            Ok(pythonize::pythonize(py, &block)?.unbind())
        })
    }

    /// analysis.stability.payload: the stability strip for one window.
    ///
    /// `window=(start_us, end_us)` or `days=`; `bucket` is "week" (default) or
    /// "sprint". One substrate is built for the Kaplan–Meier median; the
    /// in-flight dead count walks the story cycles only when Little's Law
    /// reports dead WIP.
    #[pyo3(signature = (window=None, days=None, bucket=None, repo=None))]
    fn stability(
        &self,
        py: Python<'_>,
        window: Option<(i64, i64)>,
        days: Option<f64>,
        bucket: Option<String>,
        repo: Option<String>,
    ) -> PyResult<Py<PyAny>> {
        guard("stability", || {
            if let Some(repo) = repo.as_deref() {
                let repos = self.court.repos();
                if !repos.iter().any(|known| *known == repo) {
                    let list = if repos.is_empty() {
                        String::from("(none in this store)")
                    } else {
                        repos.join(", ")
                    };
                    return Err(PyValueError::new_err(format!(
                        "unknown repo {repo}: repo must be one of {list}"
                    )));
                }
            }
            let bucket = bucket.unwrap_or_else(|| String::from("week"));
            if bucket != "week" && bucket != "sprint" {
                return Err(PyValueError::new_err(format!(
                    "bucket must be one of ['sprint', 'week'], not {bucket:?}"
                )));
            }
            let block = py
                .detach(|| -> Result<serde_json::Value, String> {
                    let inputs = self.inputs()?;
                    let scoped = repo
                        .as_deref()
                        .map(|repo| (self.scoped_court(repo), self.scoped_jira(repo, &inputs.data)));
                    let court: &PortCourt = match &scoped {
                        Some((court, _data)) => court,
                        None => &self.court,
                    };
                    let data: &port::jira::JiraData = match &scoped {
                        Some((_court, data)) => data,
                        None => &inputs.data,
                    };
                    let window = match window {
                        Some(window) => window,
                        None => {
                            let first = data
                                .stories
                                .iter()
                                .filter_map(|story| story.start())
                                .min();
                            port::metrics::window_for(court, days, first)
                        }
                    };
                    port::stability::payload(
                        court,
                        self.calendar.as_ref(),
                        data,
                        window,
                        &bucket,
                    )
                })
                .map_err(runtime)?;
            Ok(pythonize::pythonize(py, &block)?.unbind())
        })
    }

    /// A set of ported metric blocks over one window, sharing one substrate.
    ///
    /// `window=(start_us, end_us)` is explicit (the digests' previous-window
    /// calls); `days` resolves it like `pr_rows`/`insights` when omitted. An
    /// unported name is a ValueError, so the caller can fall back for the whole
    /// call rather than receive a partial map.
    #[pyo3(signature = (names, window=None, days=None, repo=None, caps=None))]
    fn metrics(
        &self,
        py: Python<'_>,
        names: Vec<String>,
        window: Option<(i64, i64)>,
        days: Option<f64>,
        repo: Option<String>,
        caps: Option<(i64, i64)>,
    ) -> PyResult<Py<PyAny>> {
        guard("metrics", || {
            for name in &names {
                if !port::batch::NAMES.contains(&name.as_str()) {
                    return Err(PyValueError::new_err(format!(
                        "metric {name:?} is not ported for the batched call"
                    )));
                }
            }
            if let Some(repo) = repo.as_deref() {
                let repos = self.court.repos();
                if !repos.iter().any(|known| *known == repo) {
                    let list = if repos.is_empty() {
                        String::from("(none in this store)")
                    } else {
                        repos.join(", ")
                    };
                    return Err(PyValueError::new_err(format!(
                        "unknown repo {repo}: repo must be one of {list}"
                    )));
                }
            }
            let blocks = py
                .detach(|| -> Result<BTreeMap<String, serde_json::Value>, String> {
                    let inputs = self.inputs()?;
                    let scoped = repo
                        .as_deref()
                        .map(|repo| (self.scoped_court(repo), self.scoped_jira(repo, &inputs.data)));
                    let court: &PortCourt = match &scoped {
                        Some((court, _data)) => court,
                        None => &self.court,
                    };
                    let data: &port::jira::JiraData = match &scoped {
                        Some((_court, data)) => data,
                        None => &inputs.data,
                    };
                    let window = match window {
                        Some(window) => window,
                        None => {
                            let first = data
                                .stories
                                .iter()
                                .filter_map(|story| story.start())
                                .min();
                            port::metrics::window_for(court, days, first)
                        }
                    };
                    let caps = match caps {
                        Some((commits, lines)) => {
                            port::rules::size_caps(Some(commits), Some(lines))
                        }
                        None => port::rules::size_caps(None, None),
                    };
                    port::batch::metrics(
                        court,
                        self.calendar.as_ref(),
                        window,
                        data,
                        &inputs.threads,
                        &inputs.sizes,
                        caps,
                        &names,
                    )
                })
                .map_err(runtime)?;
            let dict = PyDict::new(py);
            for (name, block) in &blocks {
                dict.set_item(name, pythonize::pythonize(py, block)?)?;
            }
            Ok(dict.into_any().unbind())
        })
    }

    /// The whole `/api/insights` body, built from the same handle.
    ///
    /// `repo` scopes the court and the ticket layer (an unknown repo is the
    /// same `ValueError` the Python `_repo_param` raises); `caps` is the
    /// requested PR-size `(commits, lines)`, `None` for the v1 defaults.
    #[pyo3(signature = (days=None, level=None, repo=None, caps=None))]
    fn insights(
        &self,
        py: Python<'_>,
        days: Option<f64>,
        level: Option<String>,
        repo: Option<String>,
        caps: Option<(i64, i64)>,
    ) -> PyResult<Py<PyAny>> {
        guard("insights", || {
            if let Some(repo) = repo.as_deref() {
                let repos = self.court.repos();
                if !repos.iter().any(|known| *known == repo) {
                    let list = if repos.is_empty() {
                        String::from("(none in this store)")
                    } else {
                        repos.join(", ")
                    };
                    return Err(PyValueError::new_err(format!(
                        "unknown repo {repo}: repo must be one of {list}"
                    )));
                }
            }
            let level = level.unwrap_or_else(|| String::from("team"));
            let body = py
                .detach(|| -> Result<Vec<u8>, String> {
                    let inputs = self.inputs()?;
                    let scoped = repo
                        .as_deref()
                        .map(|repo| (self.scoped_court(repo), self.scoped_jira(repo, &inputs.data)));
                    let court: &PortCourt = match &scoped {
                        Some((court, _data)) => court,
                        None => &self.court,
                    };
                    let data: &port::jira::JiraData = match &scoped {
                        Some((_court, data)) => data,
                        None => &inputs.data,
                    };
                    let options = payload::Options {
                        tenant: self.tenant.clone(),
                        level,
                        days,
                        now: port::metrics::iso(chrono::Utc::now().timestamp_micros()),
                        service_root: self.service_root.clone(),
                        data_dir: self.data_dir.clone(),
                        calendar_config: self.calendar_path.clone(),
                        repo: repo.clone(),
                        caps: caps.map(|(commits, lines)| (Some(commits), Some(lines))).unwrap_or((None, None)),
                    };
                    let mut buffer: Vec<u8> = Vec::new();
                    {
                        let mut out = Out::new(&mut buffer);
                        payload::build_parts(
                            &mut out,
                            court,
                            self.calendar.as_ref(),
                            data,
                            &inputs.threads,
                            &inputs.sizes,
                            &options,
                            &self.store,
                        )?;
                    }
                    Ok(buffer)
                })
                .map_err(runtime)?;
            let value: serde_json::Value =
                serde_json::from_slice(&body).map_err(|error| runtime(error.to_string()))?;
            Ok(pythonize::pythonize(py, &value)?.unbind())
        })
    }
}

/// Load a store once and return the handle.
///
/// `calendar` is the default calendar config file and `data_dir` is the
/// tenants directory (its `<tenant>/calendar.yaml` is layered, and its
/// `.cache/advice` holds the policy-lab artefact); `service_root` only
/// supplies the derived calendar path when `calendar` is omitted.
#[pyfunction]
#[pyo3(signature = (store, tenant, calendar=None, data_dir=None, service_root=None))]
fn open(
    py: Python<'_>,
    store: String,
    tenant: String,
    calendar: Option<String>,
    data_dir: Option<String>,
    service_root: Option<String>,
) -> PyResult<Handle> {
    guard("open", || {
        let store_for_load = store.clone();
        let tenant_for_load = tenant.clone();
        let calendar_for_load = calendar.clone();
        let data_dir_for_load = data_dir.clone();
        let (court, loaded_calendar, calendar_path, calendar_error) = py
            .detach(move || {
                load_court(
                    &store_for_load,
                    &tenant_for_load,
                    calendar_for_load.as_deref(),
                    data_dir_for_load.as_deref(),
                )
            })
            .map_err(runtime)?;
        let data_dir = data_dir.unwrap_or_else(|| store_dir(&store).to_string());
        let service_root = service_root.unwrap_or_else(crate::service_root);
        Ok(Handle {
            store,
            tenant,
            court,
            calendar: loaded_calendar,
            calendar_path,
            calendar_error,
            data_dir,
            service_root,
            inputs: Mutex::new(None),
            scoped_courts: Mutex::new(HashMap::new()),
            scoped_jira: Mutex::new(HashMap::new()),
            tickets: Mutex::new(None),
            thread_rows: Mutex::new(None),
            sizes: Mutex::new(None),
            cycles: Mutex::new(HashMap::new()),
        })
    })
}

/// The build identity `build.rs` baked: the crate version, the engine crate's
/// version, the git SHA the build came from (`unknown` without git), whether
/// the source tree was dirty, the build time, and the DuckDB the module links.
///
/// Everything here is a *build-time* fact except `duckdb`, which is read from
/// the linked C library. A stale module cannot lie about where it came from;
/// `server/rust_compute.py` compares `sha` with the repository's HEAD.
#[pyfunction]
fn build_info(py: Python<'_>) -> PyResult<Py<PyAny>> {
    let info = PyDict::new(py);
    info.set_item("version", env!("MSP_BUILD_VERSION"))?;
    info.set_item("engine_version", env!("MSP_BUILD_ENGINE_VERSION"))?;
    info.set_item("sha", env!("MSP_BUILD_SHA"))?;
    info.set_item("dirty", env!("MSP_BUILD_DIRTY") == "1")?;
    info.set_item("built_at", env!("MSP_BUILD_AT"))?;
    info.set_item("source_hash", env!("MSP_BUILD_SOURCE_HASH"))?;
    info.set_item("duckdb", port::duck::check_library_version().map_err(runtime)?)?;
    Ok(info.into_any().unbind())
}

/// The panic boundary, proved: run `kind` through the *real* guard.
///
/// `guard` is what every entry point wraps its body in, so a test that calls
/// this through Python exercises the same code path a panicking query takes —
/// a `PyRuntimeError` instead of the `PanicException` PyO3 would otherwise
/// raise. `kind` only selects the failure, so a test can pin the message:
///
/// * `"panic"`: `panic!("the boundary probe")`
/// * `"message"`: `panic!("...: {value}")` with a formatted payload
/// * `"ok"`: no panic (the guard must not change the answer)
///
/// A real query is not made to panic from Python: the input that panics
/// (`duck.rs`'s column-count mismatch) is a corrupt store, and shipping a
/// second store is worse than the probe this covers.
#[pyfunction]
#[pyo3(signature = (kind="panic"))]
fn _panic_guard(kind: &str) -> PyResult<String> {
    guard("the panic boundary", || match kind {
        "panic" => panic!("the boundary probe"),
        "message" => panic!("the boundary probe: {}", 3),
        "ok" => Ok(String::from("no panic")),
        other => Err(runtime(format!(
            "unknown probe {other:?}; use panic, message or ok"
        ))),
    })
}

#[pymodule]
fn msp_insights(module: &Bound<'_, PyModule>) -> PyResult<()> {
    // The declarations in `duck.rs` are one header's transcription and
    // `duckdb_result` crosses the ABI by value, so a library from another line
    // is silent corruption. Refuse at import, where it is one loud line, not
    // at the first query.
    port::duck::check_library_version().map_err(runtime)?;
    module.add_function(wrap_pyfunction!(open, module)?)?;
    module.add_function(wrap_pyfunction!(build_info, module)?)?;
    module.add_function(wrap_pyfunction!(_panic_guard, module)?)?;
    module.add_class::<Handle>()?;
    module.add("__doc__", "The insights port: one court, coarse column queries.")?;
    module.add("__version__", env!("MSP_BUILD_IDENTITY"))?;
    Ok(())
}
