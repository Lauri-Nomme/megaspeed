//! The /api/insights body, assembled in the Python's construction order.
//!
//! Every block is added by the same key, in the same position, with the same
//! value the Python computes; where a block is not ported yet it is *absent*
//! and the caller reports which ones, because a placeholder that happens to
//! compare equal would make cmp meaningless.

use std::collections::BTreeMap;
use std::fs;
use std::path::Path;

use serde_json::Value;
use sha2::{Digest, Sha256};

use crate::calendar::Calendar;
use crate::duck::{Col, Duckdb};
use crate::json::Json;
use crate::metrics;
use crate::model::Court;

pub struct Options {
    pub tenant: String,
    pub level: String,
    pub days: Option<f64>,
    pub now: String,
    pub service_root: String,
    pub data_dir: String,
    pub repo: Option<String>,
}

impl Options {
    pub fn calendar_config(&self) -> String {
        format!("{}/config/calendar.default.yaml", self.service_root)
    }
    pub fn tenant_calendar(&self) -> String {
        format!("{}/{}/calendar.yaml", self.data_dir, self.tenant)
    }
    pub fn advice_dir(&self) -> String {
        format!("{}/.cache/advice", self.data_dir)
    }
}

/// Python's str(datetime) for a naive UTC instant ("2021-10-12 19:47:47.896222").
fn py_datetime(micros: i64) -> String {
    let naive = metrics::naive(micros);
    let mut out = naive.format("%Y-%m-%d %H:%M:%S").to_string();
    let micros = naive.and_utc().timestamp_subsec_micros();
    if micros > 0 {
        out.push_str(&format!(".{micros:06}"));
    }
    out
}

fn file_stamp(path: &str) -> String {
    match fs::metadata(path) {
        Ok(meta) => {
            use std::os::unix::fs::MetadataExt;
            let modified = meta.mtime() as i64 * 1_000_000_000 + meta.mtime_nsec();
            format!("[{modified}, {}]", meta.len())
        }
        Err(_) => String::from("null"),
    }
}

/// server.app._advice_disk_path: sha256 of the key list, truncated to 32 hex.
fn advice_path(options: &Options, store: &str, window: (i64, i64)) -> String {
    let tenant_calendar = options.tenant_calendar();
    let tenant_stamp = if Path::new(&tenant_calendar).exists() {
        file_stamp(&tenant_calendar)
    } else {
        String::from("null")
    };
    let calendar_key = format!(
        "[\"{}\", {}, \"{}\", {}]",
        options.calendar_config(),
        file_stamp(&options.calendar_config()),
        tenant_calendar,
        tenant_stamp
    );
    let payload = format!(
        "[\"v1\", \"{}\", \"{}\", {}, {}, \"{}\", \"{}\", \"{}\"]",
        options.tenant,
        store,
        file_stamp(store),
        calendar_key,
        py_datetime(window.0),
        py_datetime(window.1),
        options.repo.clone().unwrap_or_default(),
    );
    if std::env::var("MSP_DEBUG_KEY").is_ok() {
        eprintln!("advice key payload: {payload}");
    }
    let mut hasher = Sha256::new();
    hasher.update(payload.as_bytes());
    let digest = format!("{:x}", hasher.finalize());
    format!("{}/{}.json", options.advice_dir(), &digest[..32])
}

/// Read a JSON document, keeping the file's object order (the Python re-emits
/// the dict it loaded, and Python dicts keep insertion order).
pub fn load_ordered(path: &str) -> Result<Option<Json>, String> {
    let text = match fs::read_to_string(path) {
        Ok(text) => text,
        Err(_) => return Ok(None),
    };
    let value: Value = serde_json::from_str(&text).map_err(|error| error.to_string())?;
    Ok(Some(convert(&value)))
}

fn convert(value: &Value) -> Json {
    match value {
        Value::Null => Json::Null,
        Value::Bool(flag) => Json::Bool(*flag),
        Value::Number(number) => {
            if let Some(int) = number.as_i64() {
                Json::Int(int)
            } else if let Some(float) = number.as_f64() {
                Json::Float(float)
            } else {
                Json::Null
            }
        }
        Value::String(text) => Json::Str(text.clone()),
        Value::Array(items) => Json::Array(items.iter().map(convert).collect()),
        Value::Object(pairs) => Json::Object(
            pairs
                .iter()
                .map(|(key, item)| (key.clone(), convert(item)))
                .collect(),
        ),
    }
}

struct JiraCounts {
    stories: i64,
    epics: i64,
    sprints: i64,
    events: i64,
}

fn jira_counts(db: &mut Duckdb) -> Result<JiraCounts, String> {
    let mut counts = JiraCounts {
        stories: 0,
        epics: 0,
        sprints: 0,
        events: 0,
    };
    let mut query = db.query(
        "select object_type, count(*) from objects \
         where object_type in ('STORY','EPIC','SPRINT') group by 1",
        &[Col::Text, Col::Int],
    )?;
    let mut story_ids: Vec<String> = Vec::new();
    while let Some(row) = query.next() {
        let kind = row[0].text();
        let count = row[1].int();
        match kind.as_str() {
            "STORY" => counts.stories = count,
            "EPIC" => counts.epics = count,
            "SPRINT" => counts.sprints = count,
            _ => {}
        }
    }
    drop(query);
    if counts.stories > 0 {
        let mut stories = db.query(
            "select object_id from objects where object_type = 'STORY'",
            &[Col::Text],
        )?;
        while let Some(row) = stories.next() {
            story_ids.push(row[0].text());
        }
        drop(stories);
        // STORY_EVENT_SQL: one row per (event, story) link, replies excluded.
        let mut events = db.query(
            "select eo.object_id, count(*) from events e \
             join event_objects eo on eo.event_key = e.event_key \
             where eo.object_type = 'STORY' \
             and coalesce(json_extract_string(e.attributes, '$.reply'), 'false') <> 'true' \
             group by 1",
            &[Col::Text, Col::Int],
        )?;
        while let Some(row) = events.next() {
            counts.events += row[1].int();
        }
    }
    Ok(counts)
}

/// One review thread, as far as the comment tax / label disclosure reads it.
struct Thread {
    pr_object: Option<String>,
    created_at: Option<i64>,
    comment_type: Option<String>,
    classifier_version: Option<String>,
}

fn load_threads(db: &mut Duckdb) -> Result<Vec<Thread>, String> {
    let mut query = db.query(
        "select coalesce(repo, ''), pr_id, epoch_us(created_at), \
         coalesce(cast(attributes as varchar), '') from objects \
         where object_type = 'THREAD' order by object_id",
        &[Col::Text, Col::Int, Col::Int, Col::Text],
    )?;
    let mut out: Vec<Thread> = Vec::new();
    while let Some(row) = query.next() {
        let repo = row[0].text();
        let pr_id = row[1].opt_int();
        let attributes: Value = serde_json::from_str(&row[3].text()).unwrap_or(Value::Null);
        let field = |key: &str| -> Option<String> {
            attributes.get(key).and_then(|item| item.as_str()).map(|text| text.to_string())
        };
        out.push(Thread {
            pr_object: pr_id.map(|pr_id| format!("PR:{repo}#{pr_id}")),
            created_at: row[2].opt_int(),
            comment_type: field("comment_type"),
            classifier_version: field("classifier_version"),
        });
    }
    Ok(out)
}

fn classifier_kind(version: &str) -> &'static str {
    if version.starts_with("mock") {
        "mock"
    } else {
        "model"
    }
}

/// analysis.rules.thread_label_disclosure.
fn thread_label_disclosure(versions: &BTreeMap<String, i64>) -> Json {
    let mut counts: Vec<(String, i64)> = versions
        .iter()
        .filter(|(_version, count)| **count != 0)
        .map(|(version, count)| (version.clone(), *count))
        .collect();
    counts.sort_by(|left, right| (-left.1, left.0.clone()).cmp(&(-right.1, right.0.clone())));
    let total: i64 = counts.iter().map(|(_version, count)| *count).sum();
    let mut out = Json::object();
    if total == 0 {
        out.set("available", Json::Bool(false))
            .set("total", Json::Int(0))
            .set("version", Json::Null)
            .set("share", Json::Float(0.0))
            .set("kind", Json::str("none"))
            .set("mock", Json::Bool(false))
            .set("versions", Json::object())
            .set(
                "note",
                Json::str("no classified threads in this window"),
            );
        return out;
    }
    let mock: Vec<&(String, i64)> = counts
        .iter()
        .filter(|(version, _count)| version != "unknown" && classifier_kind(version) == "mock")
        .collect();
    let model: Vec<&(String, i64)> = counts
        .iter()
        .filter(|(version, _count)| version != "unknown" && classifier_kind(version) == "model")
        .collect();
    let unknown: i64 = counts
        .iter()
        .filter(|(version, _count)| version == "unknown")
        .map(|(_version, count)| *count)
        .sum();
    let mock_total: i64 = mock.iter().map(|(_version, count)| *count).sum();
    let model_total: i64 = model.iter().map(|(_version, count)| *count).sum();
    let (version, dominant) = counts[0].clone();
    let single = if counts.len() == 1 && version != "unknown" {
        Json::Str(version.clone())
    } else {
        Json::Null
    };
    let (kind, note) = if mock.is_empty() && model.is_empty() {
        (
            "unknown",
            format!(
                "labels: classifier version not recorded — {} classified threads predate label versioning",
                thousands(total)
            ),
        )
    } else if !mock.is_empty() && model.is_empty() && unknown == 0 {
        (
            "mock",
            format!(
                "labels: deterministic mock ({version}) — all {} classified threads carry placeholder labels; a model relabel is pending",
                thousands(total)
            ),
        )
    } else if !model.is_empty() && mock.is_empty() && unknown == 0 {
        (
            "model",
            format!(
                "labels: model ({version}) — {} classified threads carry model labels",
                thousands(total)
            ),
        )
    } else {
        let mut parts: Vec<String> = Vec::new();
        if mock_total > 0 {
            let names: Vec<String> = {
                let mut names: Vec<String> =
                    mock.iter().map(|(version, _count)| version.clone()).collect();
                names.sort();
                names
            };
            parts.push(format!(
                "{}% are {} placeholders",
                metrics::pyr(100.0 * mock_total as f64 / total as f64, 0),
                names.join("/")
            ));
        }
        if model_total > 0 {
            let names: Vec<String> = {
                let mut names: Vec<String> =
                    model.iter().map(|(version, _count)| version.clone()).collect();
                names.sort();
                names
            };
            parts.push(format!(
                "{}% are {} model labels",
                metrics::pyr(100.0 * model_total as f64 / total as f64, 0),
                names.join("/")
            ));
        }
        if unknown > 0 {
            parts.push(format!(
                "{}% record no version",
                metrics::pyr(100.0 * unknown as f64 / total as f64, 0)
            ));
        }
        let mut note = format!(
            "labels: mixed — {} classified threads: {}",
            thousands(total),
            parts.join(", ")
        );
        if mock_total > 0 {
            note.push_str("; a model relabel is pending for the placeholders");
        }
        ("mixed", note)
    };
    let mut versions_out = Json::object();
    for (version, count) in &counts {
        versions_out.set(version, Json::Int(*count));
    }
    out.set("available", Json::Bool(true))
        .set("total", Json::Int(total))
        .set("version", single)
        .set(
            "share",
            Json::Float(metrics::pyr(dominant as f64 / total as f64, 2)),
        )
        .set("kind", Json::str(kind))
        .set("mock", Json::Bool(mock_total > 0))
        .set("versions", versions_out)
        .set("note", Json::Str(note));
    out
}

/// The earliest STORY start: its object timestamp, else its first event
/// (analysis.jira.Story.start).
fn first_story_start(db: &mut Duckdb) -> Result<Option<i64>, String> {
    let mut query = db.query(
        "select min(coalesce(epoch_us(o.created_at), (              select min(epoch_us(e.ts)) from events e              join event_objects eo on eo.event_key = e.event_key              where eo.object_type = 'STORY' and eo.object_id = o.object_id)) )          from objects o where o.object_type = 'STORY'",
        &[Col::Int],
    )?;
    let mut out = None;
    for row in query.by_ref() {
        out = row[0].opt_int();
    }
    Ok(out)
}

/// CPython's "{:,}".format for a non-negative integer.
fn thousands(value: i64) -> String {
    let digits = value.abs().to_string();
    let mut out = String::with_capacity(digits.len() + digits.len() / 3);
    for (index, character) in digits.chars().enumerate() {
        if index > 0 && (digits.len() - index) % 3 == 0 {
            out.push(',');
        }
        out.push(character);
    }
    if value < 0 {
        format!("-{out}")
    } else {
        out
    }
}

pub struct Built {
    pub body: Json,
    pub missing: Vec<&'static str>,
}

pub fn build(
    db: &mut Duckdb,
    court: &Court,
    calendar: Option<&Calendar>,
    options: &Options,
    store: &str,
) -> Result<Built, String> {
    let window = metrics::window_for(court, options.days, None);
    let days = metrics::pyr(metrics::days_between(window.0, window.1), 1);

    let mut body = Json::object();
    body.set("ok", Json::Bool(true))
        .set("generated_at", Json::Str(options.now.clone()))
        .set("as_of", Json::Str(metrics::iso(court.snapshot)))
        .set(
            "hours_mode",
            Json::str(match calendar {
                Some(_) => "business",
                None => "wall-clock",
            }),
        )
        .set(
            "assumption",
            Json::Str(match calendar {
                Some(calendar) => calendar.describe(),
                None => String::from("wall-clock hours (no working-hours calendar configured)"),
            }),
        )
        .set("level", Json::Str(options.level.clone()));

    // policy_lab: the lab's own report, read from the same artefact the server
    // persists keyed by (store, calendar, window) — prd/43 §1, prd/77.
    let path = advice_path(options, store, window);
    match load_ordered(&path)? {
        Some(report) => {
            body.set("policy_lab", report);
        }
        None => {
            return Err(format!(
                "no policy-lab artefact at {path}; the Python would compute it (a \
                 calibrated simulation), which this binary does not port"
            ))
        }
    }

    let counts = jira_counts(db)?;
    let mut jira = Json::object();
    if counts.stories == 0 {
        jira.set("available", Json::Bool(false))
            .set("stories", Json::Int(0))
            .set("epics", Json::Int(counts.epics))
            .set("sprints", Json::Int(counts.sprints))
            .set("events", Json::Int(0))
            .set(
                "note",
                Json::str("no STORY objects in this store: the ticket layer is absent"),
            );
    } else {
        jira.set("available", Json::Bool(true))
            .set("stories", Json::Int(counts.stories))
            .set("epics", Json::Int(counts.epics))
            .set("sprints", Json::Int(counts.sprints))
            .set("events", Json::Int(counts.events))
            .set(
                "note",
                Json::str("STORY/SPRINT/EPIC objects and the story-key join to PRs"),
            );
    }

    body.set("jira", jira);
    let mut window_json = Json::object();
    window_json
        .set("start", Json::Str(metrics::iso(window.0)))
        .set("end", Json::Str(metrics::iso(window.1)))
        .set("days", Json::Float(days));
    body.set("window", window_json);

    // thread_labels: comment_tax's classifier disclosure. The metric block
    // itself is not ported, so the versions are counted here with the same
    // cohort rule the Python applies.
    let threads = load_threads(db)?;
    let cohort: std::collections::HashSet<String> = metrics::cohort(court, window)
        .iter()
        .map(|state| state.pr.object_id.clone())
        .collect();
    let mut versions: BTreeMap<String, i64> = BTreeMap::new();
    for thread in &threads {
        let in_cohort = thread
            .pr_object
            .as_ref()
            .map(|object| cohort.contains(object))
            .unwrap_or(false);
        if !in_cohort {
            match thread.created_at {
                Some(created) if created >= window.0 && created <= window.1 => {}
                _ => continue,
            }
        }
        if thread.comment_type.is_none() {
            continue;
        }
        let version = thread
            .classifier_version
            .clone()
            .unwrap_or_else(|| String::from("unknown"));
        *versions.entry(version).or_insert(0) += 1;
    }
    body.set("thread_labels", thread_label_disclosure(&versions));

    // dataset: the window is not the dataset (prd/55 §6). Its floor is the
    // first observation, including a story when the store's ticket side is
    // older than its PR side.
    let first_story = first_story_start(db)?;
    body.set("dataset", crate::blocks::dataset(court, window, first_story));

    Ok(Built {
        body,
        missing: vec![
            "sample",
            "targets",
            "metrics",
            "rework",
            "suggestions",
            "at_stake",
            "note",
            "tenant",
            "calendar_id",
            "repo",
            "legend",
        ],
    })
}
