//! The row schemas: one typed, serde-serializable struct per metric row.
//!
//! Field declaration order is the wire order (serde_json preserves struct
//! field order; `preserve_order` keeps it in a materialised `Value` too). The
//! only hand-built values left are nested dynamic payloads (`Json` fields such
//! as `lost`, `segments`, `sprint_nos`), which stay serde_json values.

use serde::Serialize;

use crate::json::Json;
use crate::model::Pr;

/// The state label a PR row carries: the store state for a closed PR, `open`
/// while it is still live.
pub fn pr_state(pr: &Pr) -> String {
    if pr.closed_ts.is_some() {
        pr.state.clone()
    } else {
        String::from("open")
    }
}

#[derive(Clone, Serialize)]
#[serde(untagged)]
pub enum RowBody {
    Tfr(TfrRow),
    Review(ReviewRow),
    Comment(CommentRow),
    Flow(FlowRow),
    Cycle(CycleRow),
    Rework(ReworkRow),
    Rebase(RebaseRow),
    Conformance(ConformanceRow),
    PrSize(PrSizeRow),
    Survival(SurvivalRow),
    Stack(StackRow),
    Sentinel(SentinelRow),
    Stale(StaleRow),
    SprintDelivery(SprintDeliveryRow),
    Carry(CarryRow),
    ConformStory(ConformStoryRow),
    ConformChurn(ConformChurnRow),
    ConformCarry(ConformCarryRow),
    PointChurn(PointChurnRow),
    Wtd(WtdRow),
    Worklog(WorklogRow),
}

impl RowBody {
    pub fn to_json(&self) -> Json {
        serde_json::to_value(self).expect("a row always serializes")
    }

    /// The PR object id the `Ranked` order compares after rank.
    pub fn object_id(&self) -> &str {
        match self {
            RowBody::Flow(row) => &row.object_id,
            RowBody::Tfr(row) => &row.object_id,
            RowBody::Review(row) => &row.object_id,
            RowBody::Comment(row) => &row.object_id,
            RowBody::Cycle(row) => &row.object_id,
            RowBody::Rework(row) => &row.object_id,
            RowBody::Rebase(row) => &row.object_id,
            RowBody::Conformance(row) => &row.object_id,
            RowBody::PrSize(row) => &row.object_id,
            RowBody::Survival(row) => &row.object_id,
            RowBody::Stack(row) => &row.object_id,
            RowBody::Sentinel(row) => &row.object_id,
            RowBody::Stale(row) => &row.object_id,
            RowBody::SprintDelivery(row) => &row.object_id,
            RowBody::Carry(row) => &row.object_id,
            RowBody::ConformStory(row) => &row.object_id,
            RowBody::ConformChurn(row) => &row.object_id,
            RowBody::ConformCarry(row) => &row.object_id,
            RowBody::PointChurn(row) => &row.object_id,
            RowBody::Worklog(row) => &row.object_id,
            RowBody::Wtd(_) => "",
        }
    }
}

#[derive(Clone, Serialize)]
pub struct TfrRow {
    pub kind: &'static str,
    pub object_id: String,
    pub repo: String,
    pub number: i64,
    pub id: String,
    pub tickets: Vec<String>,
    pub state: String,
    pub reviewer: Option<String>,
    pub first_review_hours: Option<f64>,
    pub over_target: bool,
    pub missing_review: bool,
    pub affected: bool,
}

#[derive(Clone, Serialize)]
pub struct ReviewRow {
    pub kind: &'static str,
    pub object_id: String,
    pub repo: String,
    pub number: i64,
    pub id: String,
    pub tickets: Vec<String>,
    pub state: String,
    pub person: String,
    pub ball: &'static str,
    pub hours: f64,
    pub waits: i64,
    pub required_hours: f64,
    pub unrequired_hours: f64,
    pub unrequired: bool,
    pub longest_hours: f64,
    pub from_ts: String,
    pub to_ts: String,
    pub affected: bool,
}

#[derive(Clone, Serialize)]
pub struct CommentRow {
    pub kind: &'static str,
    pub object_id: String,
    pub repo: String,
    pub number: Option<i64>,
    pub id: String,
    pub tickets: Vec<String>,
    pub comment_type: String,
    pub outcome: String,
    pub wasted: bool,
    pub affected: bool,
    pub created_at: Option<String>,
}

#[derive(Clone, Serialize)]
pub struct FlowRow {
    pub kind: &'static str,
    pub object_id: String,
    pub repo: String,
    pub number: i64,
    pub id: String,
    pub tickets: Vec<String>,
    pub state: String,
    pub author: String,
    pub elapsed_hours: f64,
    pub active_hours: f64,
    pub rework_hours: f64,
    pub touch_hours: f64,
    pub working_hours: f64,
    pub waiting_hours: f64,
    pub efficiency: Option<f64>,
    pub measured_efficiency: Option<f64>,
    pub touches: i64,
    pub credited_touches: i64,
    pub commits: i64,
    pub affected: bool,
}

#[derive(Clone, Serialize)]
pub struct CycleRow {
    pub kind: &'static str,
    pub object_id: String,
    pub repo: String,
    pub number: i64,
    pub id: String,
    pub tickets: Vec<String>,
    pub state: String,
    pub hours: f64,
    pub censored: bool,
    pub declined: bool,
    pub merged: bool,
    pub over_target: bool,
    pub affected: bool,
}

#[derive(Clone, Serialize)]
pub struct ReworkRow {
    pub kind: &'static str,
    pub object_id: String,
    pub repo: String,
    pub number: i64,
    pub id: String,
    pub tickets: Vec<String>,
    pub state: String,
    pub rounds: i64,
    pub pushes: i64,
    pub unapprovals: i64,
    pub push_classes: Vec<String>,
    pub over_max_rounds: bool,
    pub affected: bool,
}

#[derive(Clone, Serialize)]
pub struct RebaseRow {
    pub kind: &'static str,
    pub object_id: String,
    pub repo: String,
    pub number: i64,
    pub id: String,
    pub tickets: Vec<String>,
    pub state: String,
    pub unapprovals: i64,
    pub lost: Json,
    pub lost_on_pure_rebase: i64,
    pub affected: bool,
}

#[derive(Clone, Serialize)]
pub struct ConformanceRow {
    pub kind: &'static str,
    pub object_id: String,
    pub repo: String,
    pub number: i64,
    pub id: String,
    pub tickets: Vec<String>,
    pub state: String,
    pub merged: bool,
    pub approvals: i64,
    pub rounds: i64,
    pub merged_without_approval: bool,
    pub over_max_rounds: bool,
    pub affected: bool,
}

#[derive(Clone, Serialize)]
pub struct PrSizeRow {
    pub kind: &'static str,
    pub object_id: String,
    pub repo: String,
    pub number: i64,
    pub id: String,
    pub tickets: Vec<String>,
    pub state: String,
    pub commits: i64,
    pub diff_size: Option<i64>,
    pub large: bool,
    pub first_review_hours: Option<f64>,
    pub rounds: i64,
    pub affected: bool,
}

#[derive(Clone, Serialize)]
pub struct SurvivalRow {
    pub kind: &'static str,
    pub object_id: String,
    pub repo: String,
    pub number: i64,
    pub id: String,
    pub tickets: Vec<String>,
    pub state: String,
    pub hours: f64,
    pub event: bool,
    pub censored: bool,
    pub declined: bool,
    pub over_target: bool,
    pub affected: bool,
}

#[derive(Clone, Serialize)]
pub struct StackRow {
    pub kind: &'static str,
    pub object_id: String,
    pub repo: String,
    pub number: i64,
    pub id: String,
    pub tickets: Vec<String>,
    pub state: String,
    pub depth: i64,
    pub re_review_hours: f64,
    pub rebases: i64,
    pub hours: f64,
    pub affected: bool,
}

#[derive(Clone, Serialize)]
pub struct SentinelRow {
    pub kind: &'static str,
    pub object_id: String,
    pub repo: String,
    pub number: i64,
    pub id: String,
    pub tickets: Vec<String>,
    pub state: String,
    pub person: String,
    pub hours: f64,
    pub waits: i64,
    pub longest_hours: f64,
    pub from_ts: Option<String>,
    pub to_ts: Option<String>,
    pub affected: bool,
}

#[derive(Clone, Serialize)]
pub struct StaleRow {
    pub kind: &'static str,
    pub object_id: String,
    pub repo: Option<String>,
    pub number: Option<i64>,
    pub id: Option<String>,
    pub tickets: Vec<String>,
    pub state: Option<String>,
    pub hours: f64,
    pub age_hours: f64,
    pub age_business_days: Option<f64>,
    pub waiting_hours: f64,
    pub limit_days: f64,
    pub ticket_done: bool,
    pub reasons: Vec<String>,
    pub affected: bool,
}

#[derive(Clone, Serialize)]
pub struct SprintDeliveryRow {
    pub kind: &'static str,
    pub object_id: String,
    pub key: String,
    pub tickets: Vec<String>,
    pub sprint_id: i64,
    pub sprint_no: Option<i64>,
    pub status: String,
    pub points: Option<i64>,
    pub slip_hours: Option<f64>,
    pub done_at: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub unmerged_prs: Option<Vec<String>>,
    pub affected: bool,
}

#[derive(Clone, Serialize)]
pub struct CarryRow {
    pub kind: &'static str,
    pub object_id: String,
    pub key: String,
    pub tickets: Vec<String>,
    pub sprints: Vec<i64>,
    pub sprint_nos: Json,
    pub missed_sprints: Vec<i64>,
    pub status: String,
    pub done_at: Option<String>,
    pub added_events: i64,
    pub first_added: Option<String>,
    pub started: Option<String>,
    pub wait_hours: f64,
    pub slip_hours: f64,
    pub points: Option<i64>,
    pub affected: bool,
}

#[derive(Clone, Serialize)]
pub struct ConformStoryRow {
    pub kind: &'static str,
    pub object_id: String,
    pub key: String,
    pub tickets: Vec<String>,
    pub state: Option<String>,
    pub points: Option<i64>,
    pub started: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub in_review: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub refined: Option<String>,
    pub violations: Vec<String>,
    pub affected: bool,
}

#[derive(Clone, Serialize)]
pub struct ConformChurnRow {
    pub kind: &'static str,
    pub key: String,
    pub tickets: Vec<String>,
    pub object_id: String,
    pub points: Option<i64>,
    pub started: String,
    pub refined: String,
    pub violations: Vec<String>,
    pub affected: bool,
}

#[derive(Clone, Serialize)]
pub struct ConformCarryRow {
    pub kind: &'static str,
    pub key: String,
    pub tickets: Vec<String>,
    pub object_id: String,
    pub points: Option<i64>,
    pub sprints: Vec<i64>,
    pub violations: Vec<String>,
    pub affected: bool,
}

#[derive(Clone, Serialize)]
pub struct PointChurnRow {
    pub kind: &'static str,
    pub object_id: String,
    pub key: String,
    pub tickets: Vec<String>,
    pub events: i64,
    pub started: String,
    pub last_pointed: String,
    pub points: Option<i64>,
    pub object_points: Option<i64>,
    pub affected: bool,
}

#[derive(Clone, Serialize)]
pub struct WtdRow {
    pub key: String,
    pub cycle_hours: f64,
    pub segments: Json,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub no_pr_open: Option<Json>,
    pub largest_hours: Option<f64>,
    pub affected: bool,
}

#[derive(Clone, Serialize)]
pub struct WorklogRow {
    pub kind: &'static str,
    pub object_id: String,
    pub key: String,
    pub tickets: Vec<String>,
    pub state: Option<String>,
    pub worklogs: i64,
    pub logged_hours: f64,
    pub late_worklogs: i64,
    pub mean_delay_days: Option<f64>,
    pub affected: bool,
}

#[cfg(test)]
mod tests {
    use super::*;

    fn keys(row: &RowBody) -> Vec<String> {
        match row.to_json() {
            Json::Object(map) => map.keys().cloned().collect(),
            other => panic!("a row is an object: {other}"),
        }
    }

    #[test]
    fn serde_keeps_the_wire_field_order() {
        let tfr = RowBody::Tfr(TfrRow {
            kind: "pr",
            object_id: String::from("PR:demo/widget#1"),
            repo: String::from("demo/widget"),
            number: 1,
            id: String::from("widget#1"),
            tickets: vec![String::from("DEMO-1")],
            state: String::from("merged"),
            reviewer: None,
            first_review_hours: Some(1.5),
            over_target: false,
            missing_review: false,
            affected: false,
        });
        assert_eq!(
            keys(&tfr),
            vec![
                "kind",
                "object_id",
                "repo",
                "number",
                "id",
                "tickets",
                "state",
                "reviewer",
                "first_review_hours",
                "over_target",
                "missing_review",
                "affected",
            ]
        );
        let raw = serde_json::to_string(&tfr).unwrap();
        assert!(raw.contains(r#""reviewer":null"#), "{raw}");
        let comment = RowBody::Comment(CommentRow {
            kind: "thread",
            object_id: String::from("THREAD:1"),
            repo: String::from("demo/widget"),
            number: Some(7),
            id: String::from("widget#7"),
            tickets: Vec::new(),
            comment_type: String::from("question"),
            outcome: String::from("rejected"),
            wasted: true,
            affected: true,
            created_at: None,
        });
        assert_eq!(
            keys(&comment),
            vec![
                "kind",
                "object_id",
                "repo",
                "number",
                "id",
                "tickets",
                "comment_type",
                "outcome",
                "wasted",
                "affected",
                "created_at",
            ]
        );
    }

    #[test]
    fn optional_fields_serialise_only_when_present() {
        let wtd = RowBody::Wtd(WtdRow {
            key: String::from("DEMO-1"),
            cycle_hours: 1.0,
            segments: Json::Array(Vec::new()),
            no_pr_open: None,
            largest_hours: None,
            affected: false,
        });
        assert_eq!(
            keys(&wtd),
            vec!["key", "cycle_hours", "segments", "largest_hours", "affected"]
        );
        let delivery = RowBody::SprintDelivery(SprintDeliveryRow {
            kind: "story",
            object_id: String::from("STORY:1"),
            key: String::from("DEMO-1"),
            tickets: vec![String::from("DEMO-1")],
            sprint_id: 7,
            sprint_no: None,
            status: String::from("open"),
            points: None,
            slip_hours: None,
            done_at: None,
            unmerged_prs: None,
            affected: true,
        });
        assert_eq!(
            keys(&delivery),
            vec![
                "kind",
                "object_id",
                "key",
                "tickets",
                "sprint_id",
                "sprint_no",
                "status",
                "points",
                "slip_hours",
                "done_at",
                "affected",
            ]
        );
    }
}
