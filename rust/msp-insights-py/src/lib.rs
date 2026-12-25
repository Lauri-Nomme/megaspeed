//! The PyO3 seam: one loaded court, coarse column queries (docs/pyo3-seam.md).
//!
//! Rust owns the data; the Python views read flat columns. The handle owns the
//! court for its lifetime; every query computes what it needs from that court
//! under `Python::detach` (the GIL is released), and only column vectors cross
//! back.

use pyo3::exceptions::PyRuntimeError;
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

/// The default calendar, layered with the tenant's, exactly as the binary's
/// `calendar_for` does: `MSP_CALENDAR` or `<repo>/config/calendar.default.yaml`
/// plus `<store dir>/<tenant>/calendar.yaml` when it exists.
fn calendar_for(store: &str, tenant: &str) -> Result<Option<Calendar>, String> {
    let calendar_path = std::env::var("MSP_CALENDAR").unwrap_or_else(|_| {
        format!(
            "{}/../../config/calendar.default.yaml",
            env!("CARGO_MANIFEST_DIR")
        )
    });
    let dir = match store.rsplit_once('/') {
        Some((dir, _file)) => dir,
        None => ".",
    };
    let tenant_path = format!("{dir}/{tenant}/calendar.yaml");
    if std::path::Path::new(&calendar_path).exists() {
        Ok(Some(Calendar::load(&calendar_path, Some(&tenant_path))?))
    } else {
        Ok(None)
    }
}

fn load_court(store: &str, tenant: &str) -> Result<(PortCourt, Option<Calendar>), String> {
    let calendar = calendar_for(store, tenant)?;
    let mut db = Duckdb::open_read_only(store)?;
    let court = load::load(&mut db, store, tenant, calendar.as_ref(), true)?;
    Ok((court, calendar))
}

/// The service root the binary defaults to: the calendar config and the
/// policy-lab artefact path are keyed from it (the artefact under
/// `<store dir>/.cache/advice` is stamped with the reference config's mtime).
fn service_root() -> String {
    std::env::var("MSP_SERVICE_ROOT")
        .unwrap_or_else(|_| String::from("/vokk/home/lauri/dev/megaspeed"))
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

    /// The ingest watermark (epoch micros), the anchor every window uses.
    #[getter]
    fn snapshot(&self) -> i64 {
        self.court.snapshot
    }

    /// The window's PR cohort as parallel columns.
    #[pyo3(signature = (days=None))]
    fn pr_rows(&self, py: Python<'_>, days: Option<f64>) -> PyResult<Py<PyAny>> {
        let columns =
            py.detach(|| pyapi::pr_columns(&self.court, self.calendar.as_ref(), days));
        let dict = PyDict::new(py);
        dict.set_item("object_id", columns.object_id)?;
        dict.set_item("repo", columns.repo)?;
        dict.set_item("number", columns.number)?;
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
    }

    /// The cohort PRs' intervals as parallel columns (pr index, start, end,
    /// phase, ball, holder, hours, commits).
    #[pyo3(signature = (days=None))]
    fn interval_rows(&self, py: Python<'_>, days: Option<f64>) -> PyResult<Py<PyAny>> {
        let columns = py.detach(|| pyapi::interval_columns(&self.court, days));
        let dict = PyDict::new(py);
        dict.set_item("pr", columns.pr)?;
        dict.set_item("start", columns.start)?;
        dict.set_item("end", columns.end)?;
        dict.set_item("phase", columns.phase)?;
        dict.set_item("ball", columns.ball)?;
        dict.set_item("holder", columns.holder)?;
        dict.set_item("hours", columns.hours)?;
        dict.set_item("commits", columns.commits)?;
        Ok(dict.into_any().unbind())
    }

    /// One of the already-ported metric blocks, as a Python dict.
    #[pyo3(signature = (name, days=None))]
    fn metric(
        &self,
        py: Python<'_>,
        name: &str,
        days: Option<f64>,
    ) -> PyResult<Py<PyAny>> {
        let name = name.to_string();
        let block = py
            .detach(|| pyapi::metric_block(&self.court, self.calendar.as_ref(), days, &name))
            .map_err(runtime)?;
        Ok(pythonize::pythonize(py, &block)?.unbind())
    }

    /// The whole `/api/insights` body, built from the same handle.
    #[pyo3(signature = (days=None, level=None))]
    fn insights(
        &self,
        py: Python<'_>,
        days: Option<f64>,
        level: Option<String>,
    ) -> PyResult<Py<PyAny>> {
        let level = level.unwrap_or_else(|| String::from("team"));
        let body = py
            .detach(|| -> Result<Vec<u8>, String> {
                let mut db = Duckdb::open_read_only(&self.store)?;
                let inputs = payload::Inputs::load(&mut db, &self.court)?;
                let options = payload::Options {
                    tenant: self.tenant.clone(),
                    level,
                    days,
                    now: port::metrics::iso(chrono::Utc::now().timestamp_micros()),
                    service_root: service_root(),
                    data_dir: store_dir(&self.store).to_string(),
                    repo: None,
                };
                let mut buffer: Vec<u8> = Vec::new();
                {
                    let mut out = Out::new(&mut buffer);
                    payload::build(
                        &mut out,
                        &self.court,
                        self.calendar.as_ref(),
                        &inputs,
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
    }
}

/// Load a store once and return the handle.
#[pyfunction]
fn open(py: Python<'_>, store: String, tenant: String) -> PyResult<Handle> {
    let store_for_load = store.clone();
    let tenant_for_load = tenant.clone();
    let (court, calendar) = py
        .detach(move || load_court(&store_for_load, &tenant_for_load))
        .map_err(runtime)?;
    Ok(Handle {
        store,
        tenant,
        court,
        calendar,
    })
}

#[pymodule]
fn msp_insights(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_function(wrap_pyfunction!(open, module)?)?;
    module.add_class::<Handle>()?;
    module.add("__doc__", "The insights port: one court, coarse column queries.")?;
    Ok(())
}
