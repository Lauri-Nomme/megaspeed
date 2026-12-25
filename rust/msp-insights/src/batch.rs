//! One substrate pass for a set of metric blocks (the digests' batched read).
//!
//! Each metric function builds its own substrate when called alone (the
//! episodes, the PR grouping, the facts), which measured 25–38 ms per call.
//! This module builds it once and dispatches the ported blocks, so a caller
//! asking for four metrics pays the substrate once, not four times.

use std::collections::{BTreeMap, HashMap};

use crate::aging;
use crate::blocks;
use crate::calendar::Calendar;
use crate::jira::{self, JiraData};
use crate::json::Json;
use crate::model::Court;
use crate::rules::{self, SizeInfo};
use crate::sprint;
use crate::substrate::Substrate;
use crate::survival;
use crate::threads::Thread;
use crate::worklog;
use crate::wtd;

/// The metric names the batch accepts. A name outside the set is an error, so
/// the caller can fall back to the Python metric rather than get a partial map.
pub const NAMES: &[&str] = &[
    "cycle_time",
    "flow_efficiency",
    "rework_loops",
    "time_to_first_review",
    "pr_size",
    "review_cost",
    "comment_tax",
    "waiting_time_decomposition",
    "survival",
    "stability",
    "worklog_cross_check",
    "conformance",
    "rebase_waste",
    "refinement_cost",
    "aging",
    "sprint_delivery",
    "point_churn",
];

#[allow(clippy::too_many_arguments)]
pub fn metrics(
    court: &Court,
    calendar: Option<&Calendar>,
    window: (i64, i64),
    data: &JiraData,
    threads: &[Thread],
    sizes: &HashMap<String, SizeInfo>,
    caps: (i64, i64),
    names: &[String],
) -> Result<BTreeMap<String, Json>, String> {
    // The substrate's story cycles are only built when a requested metric
    // reads them; a worklog or cycle-time batch must not pay for 2,363 story
    // cycles it never looks at.
    let needs_jira = names.iter().any(|name| {
        matches!(
            name.as_str(),
            "waiting_time_decomposition" | "stability" | "aging" | "sprint_delivery"
        )
    });
    let sub = Substrate::build(court, window, if needs_jira { Some(data) } else { None });
    let mut sprint_facts: Option<sprint::SprintFacts> = None;
    let mut out: BTreeMap<String, Json> = BTreeMap::new();
    for name in names {
        let block = match name.as_str() {
            "cycle_time" => rules::cycle_time(court, &sub, calendar, window),
            "flow_efficiency" => blocks::flow_efficiency(court, &sub, calendar, window),
            "rework_loops" => rules::rework_loops(court, &sub, calendar, window),
            "time_to_first_review" => blocks::time_to_first_review(court, calendar, window),
            "pr_size" => rules::pr_size(
                court,
                &sub,
                calendar,
                window,
                sizes,
                (Some(caps.0), Some(caps.1)),
            ),
            "review_cost" => rules::review_cost(court, &sub, calendar, window),
            "comment_tax" => rules::comment_tax(court, threads, window),
            "waiting_time_decomposition" => {
                wtd::waiting_time_decomposition(court, &sub, calendar, data, window)
            }
            "survival" => survival::time_to_merge(court, &sub, calendar),
            "stability" => jira::stability(court, data, &sub, window),
            "worklog_cross_check" => {
                worklog::worklog_cross_check(court, data, &sub, calendar, window)
            }
            "conformance" => rules::conformance(court, &sub, calendar, window),
            "rebase_waste" => rules::rebase_waste(court, window),
            "refinement_cost" => jira::refinement_cost(data, window, calendar),
            "aging" => aging::rule_thresholds(court, &sub, calendar, data, window),
            "sprint_delivery" => {
                let facts = sprint_facts
                    .get_or_insert_with(|| sprint::SprintFacts::build(data, court));
                sprint::sprint_delivery(court, calendar, data, facts)
            }
            "point_churn" => jira::point_churn(data, window),
            other => {
                return Err(format!(
                    "metric {other:?} is not ported for the batched call; accepted: {}",
                    NAMES.join(", ")
                ))
            }
        };
        out.insert(name.clone(), block);
    }
    Ok(out)
}
