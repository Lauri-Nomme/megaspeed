//! One substrate pass for a set of metric blocks (the digests' batched read).
//!
//! Each metric function builds its own substrate when called alone (the
//! episodes, the PR grouping, the facts), which measured 25–38 ms per call.
//! This module builds it once and dispatches the ported blocks, so a caller
//! asking for four metrics pays the substrate once, not four times.

use std::cell::OnceCell;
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

/// The shared dispatch state: one place maps a metric name to its block, used
/// by the batched digests and the CLI's `--block` debug mode. The substrate and
/// sprint facts are built on first use so a block that reads neither pays for
/// neither, and a batch that reads several pays for them once.
pub struct Dispatch<'a> {
    pub court: &'a Court,
    pub calendar: Option<&'a Calendar>,
    pub data: &'a JiraData,
    pub threads: &'a [Thread],
    pub sizes: &'a HashMap<String, SizeInfo>,
    pub window: (i64, i64),
    /// The requested PR-size caps, or `None` for the v1 defaults.
    pub caps: (Option<i64>, Option<i64>),
    /// The `?thresholds=` mode for the aging block, or `None` for the env.
    pub mode: Option<&'a str>,
    with_jira: bool,
    sub: OnceCell<Substrate<'a>>,
    sprint_facts: OnceCell<sprint::SprintFacts<'a>>,
}

impl<'a> Dispatch<'a> {
    /// `with_jira` includes the ticket layer's story cycles in the substrate;
    /// only a metric that reads them needs it.
    #[allow(clippy::too_many_arguments)]
    pub fn new(
        court: &'a Court,
        calendar: Option<&'a Calendar>,
        data: &'a JiraData,
        threads: &'a [Thread],
        sizes: &'a HashMap<String, SizeInfo>,
        window: (i64, i64),
        caps: (Option<i64>, Option<i64>),
        mode: Option<&'a str>,
        with_jira: bool,
    ) -> Dispatch<'a> {
        Dispatch {
            court,
            calendar,
            data,
            threads,
            sizes,
            window,
            caps,
            mode,
            with_jira,
            sub: OnceCell::new(),
            sprint_facts: OnceCell::new(),
        }
    }

    fn sub(&self) -> &Substrate<'a> {
        self.sub.get_or_init(|| {
            Substrate::build(
                self.court,
                self.window,
                if self.with_jira {
                    Some(self.data)
                } else {
                    None
                },
            )
        })
    }

    fn sprint_facts(&self) -> &sprint::SprintFacts<'a> {
        self.sprint_facts
            .get_or_init(|| sprint::SprintFacts::build(self.data, self.court))
    }

    /// One ported metric by name, or `None` when the name is not in the
    /// batched set (the CLI has more blocks and falls through to its own).
    pub fn metric(&self, name: &str) -> Option<Json> {
        Some(match name {
            "cycle_time" => rules::cycle_time(self.court, self.sub(), self.calendar, self.window),
            "flow_efficiency" => {
                blocks::flow_efficiency(self.court, self.sub(), self.calendar, self.window)
            }
            "rework_loops" => {
                rules::rework_loops(self.court, self.sub(), self.calendar, self.window)
            }
            "time_to_first_review" => {
                blocks::time_to_first_review(self.court, self.calendar, self.window)
            }
            "pr_size" => rules::pr_size(
                self.court,
                self.sub(),
                self.calendar,
                self.window,
                self.sizes,
                self.caps,
            ),
            "review_cost" => {
                rules::review_cost(self.court, self.sub(), self.calendar, self.window)
            }
            "comment_tax" => rules::comment_tax(self.court, self.threads, self.window),
            "waiting_time_decomposition" => wtd::waiting_time_decomposition(
                self.court,
                self.sub(),
                self.calendar,
                self.data,
                self.window,
            ),
            "survival" => survival::time_to_merge(self.court, self.sub(), self.calendar),
            "stability" => jira::stability(self.court, self.data, self.sub(), self.window),
            "worklog_cross_check" => worklog::worklog_cross_check(
                self.court,
                self.data,
                self.sub(),
                self.calendar,
                self.window,
            ),
            "conformance" => {
                rules::conformance(self.court, self.sub(), self.calendar, self.window)
            }
            "rebase_waste" => rules::rebase_waste(self.court, self.window),
            "refinement_cost" => jira::refinement_cost(self.data, self.window, self.calendar),
            "aging" => aging::rule_thresholds(
                self.court,
                self.sub(),
                self.calendar,
                self.data,
                self.window,
                self.mode,
            ),
            "sprint_delivery" => sprint::sprint_delivery(
                self.court,
                self.calendar,
                self.data,
                self.sprint_facts(),
            ),
            "point_churn" => jira::point_churn(self.data, self.window),
            _ => return None,
        })
    }
}

#[allow(clippy::too_many_arguments)]
pub fn metrics(
    court: &Court,
    calendar: Option<&Calendar>,
    window: (i64, i64),
    data: &JiraData,
    threads: &[Thread],
    sizes: &HashMap<String, SizeInfo>,
    caps: (i64, i64),
    mode: Option<&str>,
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
    let dispatch = Dispatch::new(
        court,
        calendar,
        data,
        threads,
        sizes,
        window,
        (Some(caps.0), Some(caps.1)),
        mode,
        needs_jira,
    );
    let mut out: BTreeMap<String, Json> = BTreeMap::new();
    for name in names {
        let block = dispatch.metric(name).ok_or_else(|| {
            format!(
                "metric {name:?} is not ported for the batched call; accepted: {}",
                NAMES.join(", ")
            )
        })?;
        out.insert(name.clone(), block);
    }
    Ok(out)
}
