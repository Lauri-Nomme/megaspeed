//! Review threads and their classifier disclosure (analysis/rules.py:
//! load_threads / thread_label_disclosure).

use std::collections::BTreeMap;

use serde_json::Value;

use crate::duck::{Col, Duckdb};
use crate::json::*;
use crate::metrics;

/// The shape analysis.rules.load_threads returns, field for field. Not every
/// field is read by comment_tax yet; the reader stays faithful to the store.
#[allow(dead_code)]
#[derive(Clone, Debug, Default)]
pub struct Thread {
    pub object_id: String,
    pub repo: String,
    pub pr_id: Option<i64>,
    pub state: Option<String>,
    pub created_at: Option<i64>,
    pub closed_at: Option<i64>,
    pub comment_type: Option<String>,
    pub thread_outcome: Option<String>,
    pub classifier_version: Option<String>,
    /// prd/75: review / ci_notice / ci_finding / bot / bot_request / admin.
    pub comment_kind: Option<String>,
    pub severity: Option<String>,
    pub anchor_class: Option<String>,
}

impl Thread {
    /// The PR label a thread carries: `PR:repo#number`.
    pub fn pr_object(&self) -> Option<String> {
        self.pr_id.map(|number| format!("PR:{}#{number}", self.repo))
    }
}

/// analysis.rules.load_threads: the THREAD objects with their closed labels.
pub fn load(db: &mut Duckdb) -> Result<Vec<Thread>, String> {
    let mut query = db.query(
        "SELECT object_id, coalesce(repo, ''), pr_id, state, epoch_us(created_at), \
         epoch_us(closed_at), CAST(attributes AS VARCHAR) FROM objects \
         WHERE object_type = 'THREAD' ORDER BY object_id",
        &[
            Col::Text,
            Col::Text,
            Col::Int,
            Col::Text,
            Col::Int,
            Col::Int,
            Col::Text,
        ],
    )?;
    let mut out: Vec<Thread> = Vec::new();
    while let Some(row) = query.next() {
        let attributes: Value = serde_json::from_str(&row[6].text()).unwrap_or(Value::Null);
        let field = |key: &str| -> Option<String> {
            attributes
                .get(key)
                .and_then(|item| item.as_str())
                .map(|text| text.to_string())
        };
        let state = match row[3].text() {
            text if text.is_empty() => None,
            text => Some(text),
        };
        out.push(Thread {
            object_id: row[0].text(),
            repo: row[1].text(),
            pr_id: row[2].opt_int(),
            state,
            created_at: row[4].opt_int(),
            closed_at: row[5].opt_int(),
            comment_type: field("comment_type"),
            thread_outcome: field("thread_outcome"),
            classifier_version: field("classifier_version"),
            comment_kind: field("comment_kind"),
            severity: field("severity"),
            anchor_class: field("anchor_class"),
        });
    }
    Ok(out)
}

/// analysis.rules._classifier_kind: mock vs model.
pub fn classifier_kind(version: &str) -> &'static str {
    if version.starts_with("mock") {
        "mock"
    } else {
        "model"
    }
}

/// analysis.rules.thread_label_disclosure: who labelled the threads, and how
/// much of the store.
pub fn thread_label_disclosure(versions: &BTreeMap<String, i64>) -> Json {
    let mut counts: Vec<(String, i64)> = versions
        .iter()
        .filter(|(_version, count)| **count != 0)
        .map(|(version, count)| (version.clone(), *count))
        .collect();
    counts.sort_by(|left, right| (-left.1, left.0.clone()).cmp(&(-right.1, right.0.clone())));
    let total: i64 = counts.iter().map(|(_version, count)| *count).sum();
    let mut out = jobject();
    if total == 0 {
        out.set("available", Json::from(false))
            .set("total", Json::from(0))
            .set("version", Json::Null)
            .set("share", Json::from(0.0))
            .set("kind", jstr("none"))
            .set("mock", Json::from(false))
            .set("versions", jobject())
            .set("note", jstr("no classified threads in this window"));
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
        Json::from(version.clone())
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
            let mut names: Vec<String> =
                mock.iter().map(|(version, _count)| version.clone()).collect();
            names.sort();
            parts.push(format!(
                "{}% are {} placeholders",
                py_round_0(100.0 * mock_total as f64 / total as f64),
                names.join("/")
            ));
        }
        if model_total > 0 {
            let mut names: Vec<String> =
                model.iter().map(|(version, _count)| version.clone()).collect();
            names.sort();
            parts.push(format!(
                "{}% are {} model labels",
                py_round_0(100.0 * model_total as f64 / total as f64),
                names.join("/")
            ));
        }
        if unknown > 0 {
            parts.push(format!(
                "{}% record no version",
                py_round_0(100.0 * unknown as f64 / total as f64)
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
    let mut versions_out = jobject();
    for (version, count) in &counts {
        versions_out.set(version, Json::from(*count));
    }
    out.set("available", Json::from(true))
        .set("total", Json::from(total))
        .set("version", single)
        .set(
            "share",
            Json::from(metrics::pyr(dominant as f64 / total as f64, 2)),
        )
        .set("kind", jstr(kind))
        .set("mock", Json::from(mock_total > 0))
        .set("versions", versions_out)
        .set("note", Json::from(note));
    out
}

/// CPython's `round(x)` with one argument: the nearest integer, half to even.
fn py_round_0(value: f64) -> i64 {
    metrics::pyr(value, 0) as i64
}

/// CPython's `"{:,}".format` for a non-negative integer.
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

#[cfg(test)]
mod tests {
    use super::*;

    /// A store entirely labelled by the deterministic placeholder must be
    /// disclosed as a mock, never as a model read.
    #[test]
    fn a_mock_label_reads_as_mock() {
        let mut versions: BTreeMap<String, i64> = BTreeMap::new();
        versions.insert(String::from("mock-v1"), 1837);
        let disclosure = thread_label_disclosure(&versions);
        assert_eq!(disclosure.get("kind"), Some(&jstr("mock")));
        assert_eq!(disclosure.get("mock"), Some(&Json::from(true)));
        assert_eq!(disclosure.get("version"), Some(&jstr("mock-v1")));
        assert_eq!(disclosure.get("share"), Some(&Json::from(1.0)));
        let note = disclosure
            .get("note")
            .and_then(|value| value.as_str())
            .unwrap_or_default();
        assert!(note.contains("1,837"), "{note}");
        assert!(note.contains("placeholder"), "{note}");
    }

    /// No classified thread is not "a perfect model": available false, kind none.
    #[test]
    fn no_labels_is_not_available() {
        let disclosure = thread_label_disclosure(&BTreeMap::new());
        assert_eq!(disclosure.get("available"), Some(&Json::from(false)));
        assert_eq!(disclosure.get("kind"), Some(&jstr("none")));
        assert_eq!(disclosure.get("version"), Some(&Json::Null));
    }
}
