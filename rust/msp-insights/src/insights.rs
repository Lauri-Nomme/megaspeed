//! analysis/rules.py's `metrics`, `rank`, `attribute_at_stake`,
//! `cap_drill_down` and analysis/advice.py's `attach`: the orchestration the
//! payload's `metrics`, `suggestions`, `at_stake` and `policy_lab` keys come
//! from.
//!
//! The blocks are called in the Python's own order (`metrics()`), because the
//! order is what the capped dict and the suggestion list are built from.

use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};

use crate::aging;
use crate::blocks;
use crate::calendar::Calendar;
use crate::delivery;
use crate::jira::{self, JiraData};
use crate::json::*;
use crate::metrics::{self, pyr};
use crate::model::Court;
use crate::prpass;
use crate::rowpipe;
use crate::rules;
use crate::sentinels;
use crate::sprint::{self, SprintFacts};
use crate::stack;
use crate::substrate::Substrate;
use crate::survival;
use crate::threads::Thread;
use crate::worklog;
use crate::wtd;
use crate::yield_block;

/// prd/70 F-11: the Rules page renders at most this many drill-down rows.
pub const DRILL_CAP: usize = 200;
pub const CONFIDENCE_SAMPLE: f64 = 20.0;

/// Read one field of a block, or null (the Python's `m["x"]["y"]` raising is a
/// port bug, not an input state).
pub fn at<'a>(value: &'a Json, key: &str) -> &'a Json {
    value.get(key).unwrap_or(&Json::Null)
}

pub fn num(value: &Json) -> Option<f64> {
    value.as_f64()
}

pub fn int(value: &Json) -> Option<i64> {
    match value {
        Json::Number(number) => number.as_i64(),
        _ => None,
    }
}

pub fn text(value: &Json) -> Option<&str> {
    value.as_str()
}

pub fn flag(value: &Json) -> bool {
    value.as_bool().unwrap_or(false)
}

pub fn list(value: &Json) -> &[Json] {
    value.as_array().map(|items| items.as_slice()).unwrap_or(&[])
}

/// The Python's `x or default` for a numeric field.
pub fn num_or(value: &Json, default: f64) -> f64 {
    match num(value) {
        Some(value) if value != 0.0 => value,
        _ => default,
    }
}

/// `float(round(x, 1))` with Python's rounding.
pub fn round1(value: f64) -> f64 {
    pyr(value, 1)
}

struct MetricsInput<'a> {
    court: &'a Court,
    sub: &'a Substrate<'a>,
    calendar: Option<&'a Calendar>,
    data: &'a JiraData,
    threads: &'a [Thread],
    sizes: &'a HashMap<String, rules::SizeInfo>,
    caps: (i64, i64),
    window: (i64, i64),
    sprint_facts: &'a SprintFacts<'a>,
    policy_lab: &'a Json,
}

/// analysis.rules.metrics: every prd/17 metric, in one deterministic pass.
///
/// The fourth element is the flow-efficiency rule's excess hours, computed from
/// the fold: `flow_efficiency_emit` moves the per-PR rows into the push
/// pipeline, so the block the suggestions read has no `prs` array and the rule
/// cannot sum it there (it reported impact 0 on the reference store at 1882
/// once the pipeline landed).
fn metrics(
    input: &MetricsInput,
) -> (
    Json,
    BTreeMap<String, rowpipe::RowSet>,
    BTreeMap<String, Vec<String>>,
    f64,
) {
    let MetricsInput {
        court,
        sub,
        calendar,
        data,
        threads,
        sizes,
        caps,
        window,
        sprint_facts,
        policy_lab: _,
    } = *input;
    // prd/59: the two stale constants are supplied by the aging helper, so the
    // rule, the delivery list and the aging tab quote one threshold.
    let debug = std::env::var_os("MSP_BUILD_TIMING").is_some();
    let build_started = std::time::Instant::now();
    let thresholds = aging::rule_thresholds(court, sub, calendar, data, window);
    if debug {
        eprintln!(
            "{:28} {:8.4}s",
            "aging",
            build_started.elapsed().as_secs_f64()
        );
    }
    let stale_threshold = {
        let block = at(&thresholds, "stale_prs");
        Some((
            num_or(at(block, "threshold_hours"), delivery::STALE_BUSINESS_DAYS * 8.0),
            text(at(block, "source"))
                .map(|text| text.to_string())
                .unwrap_or_default(),
            int(at(block, "min_n")),
        ))
    };
    let done = jira::done_keys(data);

    macro_rules! timed {
        ($name:expr, $body:expr) => {{
            let started = std::time::Instant::now();
            let value = $body;
            if debug {
                eprintln!("{:28} {:8.4}s", $name, started.elapsed().as_secs_f64());
            }
            value
        }};
    }
    // docs/row-pipeline.md step 1: this metric's rows are fed into sinks while
    // the block's numbers are computed, so only a bounded prefix is retained.
    let mut row_sets: BTreeMap<String, rowpipe::RowSet> = BTreeMap::new();
    let (responsiveness, responsiveness_rows) = timed!(
        "reviewer_responsiveness",
        blocks::reviewer_responsiveness_streamed(court, sub, DRILL_CAP)
    );
    row_sets.insert(String::from("reviewer_responsiveness"), responsiveness_rows);
    let (comment_tax, comment_tax_rows) = timed!(
        "comment_tax",
        rules::comment_tax_streamed(court, threads, window, DRILL_CAP)
    );
    row_sets.insert(String::from("comment_tax"), comment_tax_rows);

    // The PR-row family: one cohort walk feeds all eight folds, then each
    // metric finishes (block numbers + its bounded row set) in body order.
    let peers = timed!(
        "pr pass (8 metrics)",
        prpass::run(
            court,
            sub,
            calendar,
            window,
            sizes,
            (Some(caps.0), Some(caps.1)),
        )
    );
    let (time_to_first_review, time_to_first_review_rows) = timed!(
        "time_to_first_review (finish)",
        blocks::time_to_first_review_emit(court, peers.tfr, DRILL_CAP)
    );
    row_sets.insert(
        String::from("time_to_first_review"),
        time_to_first_review_rows,
    );
    let (cycle_time, cycle_time_rows) = timed!(
        "cycle_time (finish)",
        rules::cycle_time_emit(court, sub, calendar, peers.cycle, DRILL_CAP)
    );
    row_sets.insert(String::from("cycle_time"), cycle_time_rows);
    // The rule's input is the fold's rows, in the block's own order: the push
    // pipeline takes them out of the block below.
    let flow_excess = timed!(
        "flow_efficiency (excess)",
        blocks::flow_excess(&peers.flow)
    );
    let (flow_efficiency, flow_efficiency_rows) = timed!(
        "flow_efficiency (finish)",
        blocks::flow_efficiency_emit(peers.flow, DRILL_CAP)
    );
    row_sets.insert(String::from("flow_efficiency"), flow_efficiency_rows);
    let (survival_block, survival_rows) = timed!(
        "survival (finish)",
        survival::time_to_merge_emit(peers.survival, DRILL_CAP)
    );
    row_sets.insert(String::from("survival"), survival_rows);
    let (rework_loops, rework_loops_rows) = timed!(
        "rework_loops (finish)",
        rules::rework_loops_emit(peers.rework, DRILL_CAP)
    );
    row_sets.insert(String::from("rework_loops"), rework_loops_rows);
    let (pr_size, pr_size_rows) = timed!(
        "pr_size (finish)",
        rules::pr_size_emit(peers.size, DRILL_CAP)
    );
    row_sets.insert(String::from("pr_size"), pr_size_rows);
    let (rebase_waste, rebase_waste_rows) = timed!(
        "rebase_waste (finish)",
        rules::rebase_waste_emit(peers.rebase, DRILL_CAP)
    );
    row_sets.insert(String::from("rebase_waste"), rebase_waste_rows);
    let (conformance, conformance_rows) = timed!(
        "conformance (finish)",
        rules::conformance_emit(peers.conform, DRILL_CAP)
    );
    row_sets.insert(String::from("conformance"), conformance_rows);

    // The story/Jira family: fields-only items (plus one PR-shaped metric).
    let (waiting_time_decomposition, waiting_time_decomposition_rows) = timed!(
        "waiting_time_decomposition",
        wtd::waiting_time_decomposition_streamed(court, sub, calendar, data, window, DRILL_CAP)
    );
    row_sets.insert(
        String::from("waiting_time_decomposition"),
        waiting_time_decomposition_rows,
    );
    let (worklog_cross_check, worklog_cross_check_rows) = timed!(
        "worklog_cross_check",
        worklog::worklog_cross_check_streamed(court, data, sub, calendar, window, DRILL_CAP)
    );
    row_sets.insert(String::from("worklog_cross_check"), worklog_cross_check_rows);
    let (sprint_delivery, sprint_delivery_rows) = timed!(
        "sprint_delivery",
        sprint::sprint_delivery_streamed(court, calendar, data, sprint_facts, DRILL_CAP)
    );
    row_sets.insert(String::from("sprint_delivery"), sprint_delivery_rows);
    let carry = sprint::fold_carry_over(court, calendar, data, sprint_facts, window);
    let (carry_over, carry_over_rows) = timed!(
        "carry_over",
        sprint::carry_over_streamed(
            &carry,
            data,
            sprint_facts,
            window,
            Some(&sprint_delivery),
            DRILL_CAP
        )
    );
    row_sets.insert(String::from("carry_over"), carry_over_rows);
    let churn = jira::fold_point_churn(data, window);
    let (point_churn, point_churn_rows) = timed!(
        "point_churn",
        jira::point_churn_streamed(data, &churn, DRILL_CAP)
    );
    row_sets.insert(String::from("point_churn"), point_churn_rows);
    let (sentinel_queue, sentinel_queue_rows) = timed!(
        "sentinel_queue",
        sentinels::sentinel_queue_streamed(court, sub, calendar, window, DRILL_CAP)
    );
    row_sets.insert(String::from("sentinel_queue"), sentinel_queue_rows);
    let (jira_conformance, jira_conformance_rows) = timed!(
        "jira_conformance",
        sprint::conformance_streamed(court, sub, data, window, &carry, &churn, DRILL_CAP)
    );
    row_sets.insert(String::from("jira_conformance"), jira_conformance_rows);
    let (stacked_cascade, stacked_cascade_rows) = timed!(
        "stacked_cascade",
        stack::metrics_streamed(court, calendar, window, DRILL_CAP)
    );
    row_sets.insert(String::from("stacked_cascade"), stacked_cascade_rows);
    let (stale_prs, stale_prs_rows, stale_examples) = timed!(
        "stale_prs",
        delivery::stale_prs_streamed(
            court,
            sub,
            calendar,
            &done,
            stale_threshold,
            window,
            DRILL_CAP
        )
    );
    row_sets.insert(String::from("stale_prs"), stale_prs_rows);

    // The rule layer reads the first few row keys for its evidence examples;
    // the streamed block has no row list, so the folds hand them over.
    let mut example_keys: BTreeMap<String, Vec<String>> = BTreeMap::new();
    example_keys.insert(String::from("carry_over"), sprint::carry_example_keys(&carry));
    example_keys.insert(String::from("stale_prs"), stale_examples);
    example_keys.insert(
        String::from("point_churn"),
        churn
            .sources
            .iter()
            .take(5)
            .map(|source| source.story.key.clone())
            .collect(),
    );

    let mut out = jobject();
    out.set("reviewer_responsiveness", responsiveness)
        .set("comment_tax", comment_tax)
        .set("time_to_first_review", time_to_first_review)
        .set("cycle_time", cycle_time)
        .set("flow_efficiency", flow_efficiency)
        .set("survival", survival_block)
        .set("rework_loops", rework_loops)
        .set("pr_size", pr_size)
        .set("rebase_waste", rebase_waste)
        .set("conformance", conformance)
    .set("sentinel_queue", sentinel_queue)
    .set(
        "sentinel_tail",
        timed!(
            "sentinel_tail",
            sentinels::sentinel_tail(
                court,
                sub,
                calendar,
                window,
                thresholds.get("sentinel_tail"),
            )
        ),
    )
    .set("aging", thresholds.clone())
    .set(
        "vacation_blocking",
        timed!(
            "vacation_blocking",
            sentinels::vacation_blocking(court, calendar, window)
        ),
    )
    .set("stacked_cascade", stacked_cascade)
    .set("stale_prs", stale_prs)
    .set(
        "review_cost",
        timed!("review_cost", rules::review_cost(court, sub, calendar, window)),
    )
    .set(
        "yield",
        timed!(
            "yield",
            yield_block::first_pass_yield(court, sub, data, calendar, window, at(input.policy_lab, "implied_yield"))
        ),
    )
    .set(
        "stability",
        timed!("stability", jira::stability(court, data, sub, window)),
    )
    .set("jira", jira::summary(data))
    .set("waiting_time_decomposition", waiting_time_decomposition)
    .set("carry_over", carry_over)
    .set("sprint_delivery", sprint_delivery)
    .set("point_churn", point_churn)
    .set("worklog_cross_check", worklog_cross_check)
    .set("jira_conformance", jira_conformance)
    .set(
        "refinement_cost",
        timed!(
            "refinement_cost",
            jira::refinement_cost(data, window, calendar)
        ),
    );
    (out, row_sets, example_keys, flow_excess)
}

/// analysis.rules._confidence: a sample-size ramp in [0.05, 1].
pub fn confidence(sample: i64) -> f64 {
    pyr(
        (0.05f64)
            .max((1.0f64).min(sample.max(0) as f64 / CONFIDENCE_SAMPLE)),
        2,
    )
}

/// analysis.rules._suggestion.
#[allow(clippy::too_many_arguments)]
pub fn suggestion(
    id: &str,
    metric: &str,
    title: String,
    evidence: Json,
    advice: String,
    severity: &str,
    impact_hours: f64,
    sample: i64,
    scope: Option<Json>,
) -> Json {
    let impact = round1(impact_hours.max(0.0));
    let confidence = confidence(sample);
    let mut out = jobject();
    out.set("id", jstr(id))
        .set("metric", jstr(metric))
        .set("title", Json::from(title))
        .set("evidence", evidence)
        .set("suggestion", Json::from(advice))
        .set("severity", jstr(severity))
        .set("impact_hours", Json::from(impact))
        .set("confidence", Json::from(confidence))
        .set("impact_score", Json::from(pyr(impact * confidence, 1)))
        .set("sample", Json::from(sample))
        .set(
            "scope",
            scope.unwrap_or_else(|| {
                let mut scope = jobject();
                scope.set("kind", jstr("team"));
                scope
            }),
        );
    out
}

pub fn severity_rank(severity: &str) -> i64 {
    match severity {
        "critical" => 0,
        "warning" => 1,
        "info" => 2,
        _ => 9,
    }
}

fn id_of(suggestion: &Json) -> &str {
    text(at(suggestion, "id")).unwrap_or("")
}

/// analysis.rules.rank: impact x confidence, then severity, then a stable id.
pub fn rank(suggestions: &mut [Json], lab_aware: bool) {
    let contradicted = |suggestion: &Json| -> i64 {
        if !lab_aware {
            return 0;
        }
        if flag(at(at(suggestion, "policy_lab"), "contradiction")) {
            1
        } else {
            0
        }
    };
    suggestions.sort_by(|left, right| {
        contradicted(left)
            .cmp(&contradicted(right))
            .then(
                num_or(at(right, "impact_score"), 0.0)
                    .partial_cmp(&num_or(at(left, "impact_score"), 0.0))
                    .unwrap_or(std::cmp::Ordering::Equal),
            )
            .then(
                severity_rank(text(at(left, "severity")).unwrap_or(""))
                    .cmp(&severity_rank(text(at(right, "severity")).unwrap_or(""))),
            )
            .then(id_of(left).cmp(id_of(right)))
    });
    for (index, suggestion) in suggestions.iter_mut().enumerate() {
        suggestion.set("rank", Json::from(index as i64 + 1));
    }
}

/// The `(pool, specificity)` table of analysis.rules.STAKE_RULES.
fn stake_rule(id: &str) -> (String, i64) {
    if id.starts_with("reviewer-") {
        return (String::from("pr_wait"), 3);
    }
    if id.starts_with("vacation-") {
        return (String::from("pr_wait"), 11);
    }
    let fixed = match id {
        "rebase-waste" => Some(("pr_wait", 1)),
        "conformance-unapproved" => Some(("pr_wait", 2)),
        "sentinel-tail" => Some(("pr_wait", 3)),
        "pr-size" => Some(("pr_wait", 4)),
        "review-tail" => Some(("pr_wait", 5)),
        "conformance-rounds" => Some(("pr_wait", 6)),
        "round-cap" | "rework-loops" => Some(("pr_wait", 7)),
        "comment-tax" => Some(("pr_wait", 8)),
        "stale-prs" => Some(("pr_wait", 9)),
        "cycle-time-censoring" => Some(("pr_wait", 10)),
        "vacation-blocking" => Some(("pr_wait", 11)),
        "stacked-cascade" => Some(("pr_wait", 12)),
        "sentinel-queue" => Some(("pr_wait", 13)),
        "review-sla" => Some(("pr_wait", 14)),
        "reviewer-spread" => Some(("pr_wait", 15)),
        "cycle-time" => Some(("pr_wait", 16)),
        "time-to-merge" => Some(("pr_wait", 17)),
        "flow-efficiency" => Some(("pr_wait", 18)),
        "jira-waiting-time" => Some(("ticket_wait", 20)),
        "jira-carry-over" => Some(("sprint_late", 1)),
        "sprint-on-time" => Some(("sprint_late", 2)),
        "jira-point-churn" => Some(("refinement", 1)),
        "jira-conformance" => Some(("refinement", 2)),
        "jira-worklog-noise" => Some(("worklog", 1)),
        "jira-worklog-mismatch" => Some(("worklog", 2)),
        _ => None,
    };
    match fixed {
        Some((pool, specificity)) => (String::from(pool), specificity),
        None => (format!("rule:{id}"), 1),
    }
}

fn at_stake_mut(suggestion: &mut Json) -> &mut Json {
    if suggestion.get("at_stake").is_none() {
        suggestion.set("at_stake", jobject());
    }
    suggestion.get_mut("at_stake").unwrap()
}

/// analysis.rules.attribute_at_stake: every at-stake hour to exactly one rule.
pub fn attribute_at_stake(suggestions: &mut [Json]) -> Json {
    for suggestion in suggestions.iter_mut() {
        let id = id_of(suggestion).to_string();
        let (pool, mut specificity) = stake_rule(&id);
        let scope = at(suggestion, "scope");
        if text(at(scope, "kind")) == Some("person") {
            specificity = (specificity - 2).max(1);
        }
        let impact = num_or(at(suggestion, "impact_hours"), 0.0);
        let block = at_stake_mut(suggestion);
        block
            .set("pool", Json::from(pool))
            .set("specificity", Json::from(specificity))
            .set("hours", Json::from(impact))
            .set("attributed_hours", Json::from(0.0))
            .set("attributed_to", Json::Null);
    }
    let mut pools: BTreeMap<String, Vec<usize>> = BTreeMap::new();
    for (index, suggestion) in suggestions.iter().enumerate() {
        let pool = text(at(at(suggestion, "at_stake"), "pool"))
            .unwrap_or("")
            .to_string();
        pools.entry(pool).or_default().push(index);
    }
    let mut summary: Vec<Json> = Vec::new();
    for (pool, group) in &pools {
        let ceiling = round1(
            group
                .iter()
                .map(|index| num_or(at(&suggestions[*index], "impact_hours"), 0.0))
                .reduce(f64::max)
                .unwrap_or(0.0),
        );
        let mut ordered: Vec<usize> = group.clone();
        ordered.sort_by(|left, right| {
            let a = &suggestions[*left];
            let b = &suggestions[*right];
            int(at(at(a, "at_stake"), "specificity"))
                .unwrap_or(0)
                .cmp(&int(at(at(b, "at_stake"), "specificity")).unwrap_or(0))
                .then(
                    int(at(a, "sample"))
                        .unwrap_or(0)
                        .cmp(&int(at(b, "sample")).unwrap_or(0)),
                )
                .then(
                    num_or(at(b, "impact_hours"), 0.0)
                        .partial_cmp(&num_or(at(a, "impact_hours"), 0.0))
                        .unwrap_or(std::cmp::Ordering::Equal),
                )
                .then(id_of(a).cmp(id_of(b)))
        });
        let mut remaining = ceiling;
        for index in &ordered {
            if remaining <= 0.0 {
                break;
            }
            let impact = num_or(at(&suggestions[*index], "impact_hours"), 0.0);
            let attributed = round1(impact.min(remaining));
            let block = at_stake_mut(&mut suggestions[*index]);
            block.set("attributed_hours", Json::from(attributed));
            remaining = round1(remaining - attributed);
        }
        // The owner is the rule the headline counts most of; ties go to the
        // broader estimate (Python's max keeps the first maximum).
        let mut owner = ordered[0];
        for index in ordered.iter().copied() {
            let current = &suggestions[index];
            let best = &suggestions[owner];
            let key = |suggestion: &Json| {
                (
                    num_or(at(at(suggestion, "at_stake"), "attributed_hours"), 0.0),
                    num_or(at(suggestion, "impact_hours"), 0.0),
                    -int(at(at(suggestion, "at_stake"), "specificity")).unwrap_or(0) as f64,
                )
            };
            if key(current) > key(best) {
                owner = index;
            }
        }
        let owner_id = id_of(&suggestions[owner]).to_string();
        let owner_rank = at(&suggestions[owner], "rank").clone();
        for index in ordered.iter().copied() {
            let attributed = num_or(at(at(&suggestions[index], "at_stake"), "attributed_hours"), 0.0);
            let impact = num_or(at(&suggestions[index], "impact_hours"), 0.0);
            let self_owned = id_of(&suggestions[index]) == owner_id;
            if attributed <= 0.0 && impact > 0.0 && !self_owned {
                let block = at_stake_mut(&mut suggestions[index]);
                block.set("attributed_to", Json::from(owner_id.clone()));
            }
        }
        let pool_total = round1(metrics::py_sum(ordered.iter().map(|index| {
            num_or(at(at(&suggestions[*index], "at_stake"), "attributed_hours"), 0.0)
        })));
        for index in ordered.iter().copied() {
            let attributed_to = at(at(&suggestions[index], "at_stake"), "attributed_to").clone();
            let block = at_stake_mut(&mut suggestions[index]);
            block
                .set("pool_hours", Json::from(pool_total))
                .set("pool_rules", Json::from(ordered.len() as i64));
            if !attributed_to.is_null() {
                block.set("attributed_to_rank", owner_rank.clone());
            }
        }
        let total = pool_total;
        let mut rules: Vec<Json> = Vec::new();
        let mut ranked = ordered.clone();
        ranked.sort_by(|left, right| {
            let a = &suggestions[*left];
            let b = &suggestions[*right];
            num_or(at(at(b, "at_stake"), "attributed_hours"), 0.0)
                .partial_cmp(&num_or(at(at(a, "at_stake"), "attributed_hours"), 0.0))
                .unwrap_or(std::cmp::Ordering::Equal)
                .then(
                    int(at(a, "rank"))
                        .unwrap_or(999)
                        .cmp(&int(at(b, "rank")).unwrap_or(999)),
                )
        });
        for index in ranked {
            let suggestion = &suggestions[index];
            let mut row = jobject();
            row.set("id", Json::from(id_of(suggestion).to_string()))
                .set("rank", at(suggestion, "rank").clone())
                .set(
                    "hours",
                    Json::from(num_or(at(suggestion, "impact_hours"), 0.0)),
                )
                .set(
                    "attributed_hours",
                    Json::from(num_or(
                        at(at(suggestion, "at_stake"), "attributed_hours"),
                        0.0,
                    )),
                );
            rules.push(row);
        }
        let mut row = jobject();
        row.set("pool", Json::from(pool.clone()))
            .set("hours", Json::from(total))
            .set("ceiling_hours", Json::from(ceiling))
            .set("owner", Json::from(owner_id))
            .set("owner_rank", owner_rank)
            .set("rules", Json::Array(rules));
        summary.push(row);
    }
    let own_total = round1(metrics::py_sum(
        suggestions
            .iter()
            .map(|suggestion| num_or(at(suggestion, "impact_hours"), 0.0)),
    ));
    let total = round1(metrics::py_sum(
        summary
            .iter()
            .map(|row| num_or(at(row, "hours"), 0.0)),
    ));
    let attributed_rules = suggestions
        .iter()
        .filter(|suggestion| {
            num_or(at(at(suggestion, "at_stake"), "attributed_hours"), 0.0) > 0.0
        })
        .count();
    let mut out = jobject();
    out.set("hours", Json::from(total))
        .set("rules", Json::from(suggestions.len() as i64))
        .set("attributed_rules", Json::from(attributed_rules as i64))
        .set(
            "overlap_hours",
            Json::from(round1((own_total - total).max(0.0))),
        )
        .set("pools", Json::Array(summary))
        .set(
            "note",
            jstr(
                "each at-stake hour is attributed once: a pool of rules that price \
                 the same hours is counted at its broadest estimate, allocated from \
                 the most specific rule outwards (a subset rule such as \
                 rebase-waste is not added to rework-loops). Per-rule estimates \
                 still show the hours that rule measured; the headline does not \
                 add them twice",
            ),
        );
    out
}

/// The impact number the page sorts a drill-down row by (`rules._drill_impact`).
fn drill_impact(row: &Json, metric: &str) -> f64 {
    let keys: &[&str] = match metric {
        "time_to_first_review" => &["first_review_hours"],
        "cycle_time" | "survival" => &["hours"],
        "flow_efficiency" => &["waiting_hours", "elapsed_hours"],
        "reviewer_responsiveness" | "sentinel_queue" | "sentinel_tail"
        | "vacation_blocking" => &["hours"],
        "stale_prs" => &["hours", "age_hours"],
        "rework_loops" | "conformance" => &["rounds"],
        "rebase_waste" => &["unapprovals"],
        "comment_tax" => &["wasted", "rounds"],
        "pr_size" => &["commits"],
        "stacked_cascade" => &["re_review_hours"],
        "waiting_time_decomposition" => &["largest_hours"],
        "carry_over" => &["wait_hours", "slip_hours"],
        "sprint_delivery" => &["slip_hours"],
        "point_churn" => &["events"],
        "worklog_cross_check" => &["logged_hours"],
        _ => &[
            "hours",
            "wait_hours",
            "slip_hours",
            "age_hours",
            "first_review_hours",
        ],
    };
    for key in keys {
        let value = match row.get(*key) {
            Some(value) => value,
            None => continue,
        };
        match value {
            Json::Bool(_) => return 1.0,
            Json::Number(number) => return number.as_f64().unwrap_or(0.0),
            Json::Null => return 0.0,
            Json::String(text) => match text.parse::<f64>() {
                Ok(value) => return value,
                Err(_) => continue,
            },
            _ => continue,
        }
    }
    0.0
}

/// The page's key for every row of one drill-down list, computed once.
fn render_keys(rows: &[Json], metric: &str) -> Vec<(bool, f64)> {
    rows.iter()
        .map(|row| {
            let impact = drill_impact(row, metric);
            let impact = if impact.is_nan() { 0.0 } else { impact };
            (!flag(at(row, "affected")), -impact)
        })
        .collect()
}

/// The first `cap` of `candidates` (positions into `keys`) in the page's order.
///
/// `heapq.nsmallest(cap, rows, key=...)` is `sorted(rows, key=...)[:cap]` by
/// contract, so the survivors are that prefix. The prefix is selected with one
/// pass of `select_nth_unstable_by` (O(n) expected) instead of sorting all n or
/// pushing n times into a bounded heap: at days=1882 the payload caps ~90,000
/// rows over 18 lists, and `comment_tax` alone is 15,685. The row's position is
/// part of the comparison, so equal keys keep the earliest rows — the same
/// answer as the stable prefix Python takes.
fn render_prefix(keys: &[(bool, f64)], candidates: &[usize], cap: usize) -> Vec<usize> {
    if cap == 0 || candidates.is_empty() {
        return Vec::new();
    }
    let order = |left: &(bool, f64, usize), right: &(bool, f64, usize)| {
        left.0
            .cmp(&right.0)
            .then(left.1.partial_cmp(&right.1).unwrap_or(std::cmp::Ordering::Equal))
            .then(left.2.cmp(&right.2))
    };
    let mut entries: Vec<(bool, f64, usize)> = candidates
        .iter()
        .map(|index| (keys[*index].0, keys[*index].1, *index))
        .collect();
    if entries.len() <= cap {
        entries.sort_by(order);
    } else {
        let (before, _, _) = entries.select_nth_unstable_by(cap - 1, order);
        before.sort_by(order);
        entries.truncate(cap);
    }
    entries.into_iter().map(|(_affected, _impact, index)| index).collect()
}

/// The scopes the suggestions drill into, as `rows_scopes` keys
/// (`"person:x"` / `"sprint:y"`), one set per metric.
///
/// The same keys drive the emit step for streamed metrics, so the two paths
/// cannot disagree about which scope a suggestion names.
pub fn suggestion_scopes(suggestions: &[Json]) -> BTreeMap<String, BTreeSet<String>> {
    let mut scopes: BTreeMap<String, BTreeSet<String>> = BTreeMap::new();
    for suggestion in suggestions {
        let scope = at(suggestion, "scope");
        let metric = text(at(suggestion, "metric")).unwrap_or("").to_string();
        let key = match text(at(scope, "kind")) {
            Some("person") => text(at(scope, "person"))
                .filter(|person| !person.is_empty())
                .map(|person| format!("person:{person}")),
            Some("sprint") => sprint_scope_value(at(scope, "sprint"))
                .map(|sprint| format!("sprint:{sprint}")),
            _ => None,
        };
        if let Some(key) = key {
            scopes.entry(metric).or_default().insert(key);
        }
    }
    scopes
}

/// `str(scope["sprint"])` for the value shapes a suggestion can carry.
fn sprint_scope_value(value: &Json) -> Option<String> {
    match value {
        Json::Number(number) => match number.as_i64() {
            Some(value) => Some(value.to_string()),
            None => number.as_f64().map(|value| {
                if value == value.trunc() {
                    format!("{}", value as i64)
                } else {
                    value.to_string()
                }
            }),
        },
        Json::String(text) => Some(text.clone()),
        _ => None,
    }
}

/// `str(row.get("sprint_id")) == value`, for the shapes a row can carry.
fn sprint_matches(row: &Json, value: &str) -> bool {
    match row.get("sprint_id") {
        Some(Json::Number(number)) => match number.as_i64() {
            Some(id) => id.to_string() == value,
            None => number
                .as_f64()
                .map(|id| {
                    if id == id.trunc() {
                        format!("{}", id as i64)
                    } else {
                        id.to_string()
                    }
                })
                .map(|id| id == value)
                .unwrap_or(false),
        },
        Some(Json::String(text)) => text == value,
        Some(Json::Null) | None => false,
        Some(other) => other == value,
    }
}

/// analysis.rules.cap_drill_down: ship the rows the page renders, count the rest.
///
/// The rows are moved, not cloned: the Python replaces `block[key]` with the
/// survivors and drops the rest, and copying ~90,000 row objects first cost
/// 0.082 s of the body build (a select-then-move pass is 0.046 s).
///
/// A metric migrated to the push pipeline has no `rows` array here; its rows
/// are emitted from the `rowpipe` sinks and already carry their counts.
pub fn cap_drill_down(
    mut computed: Json,
    scopes: &BTreeMap<String, BTreeSet<String>>,
    cap: usize,
) -> Json {
    let metric_names: Vec<String> = match &computed {
        Json::Object(map) => map.keys().cloned().collect(),
        _ => Vec::new(),
    };
    for metric in metric_names {
        for key in ["rows", "prs"] {
            let rows = match computed.get_mut(&metric) {
                Some(Json::Object(map)) => match map.get_mut(key) {
                    Some(Json::Array(items)) if !items.is_empty() => std::mem::take(items),
                    _ => continue,
                },
                _ => continue,
            };
            if !rows.iter().all(|row| row.is_object()) {
                if let Some(Json::Object(map)) = computed.get_mut(&metric) {
                    map.insert(key.to_string(), Json::Array(rows));
                }
                continue;
            }
            let total = rows.len() as i64;
            let affected = rows
                .iter()
                .filter(|row| flag(at(row, "affected")))
                .count() as i64;
            let keys = render_keys(&rows, &metric);
            let all: Vec<usize> = (0..rows.len()).collect();
            let mut selected: BTreeSet<usize> = BTreeSet::new();
            for index in render_prefix(&keys, &all, cap) {
                selected.insert(index);
            }
            let mut scope_totals = jobject();
            let empty = BTreeSet::new();
            let metric_scopes = scopes.get(&metric).unwrap_or(&empty);
            for wanted in metric_scopes {
                let matches: Vec<usize> = (0..rows.len())
                    .filter(|index| {
                        let row = &rows[*index];
                        match wanted.split_once(':') {
                            Some(("person", value)) => text(at(row, "person")) == Some(value),
                            Some(("sprint", value)) => sprint_matches(row, value),
                            _ => false,
                        }
                    })
                    .collect();
                if matches.is_empty() {
                    continue;
                }
                let scope_affected = matches
                    .iter()
                    .filter(|index| flag(at(&rows[**index], "affected")))
                    .count() as i64;
                let mut entry = jobject();
                entry
                    .set("total", Json::from(matches.len() as i64))
                    .set("affected", Json::from(scope_affected));
                scope_totals.set(wanted, entry);
                for index in render_prefix(&keys, &matches, cap) {
                    selected.insert(index);
                }
            }
            let kept: Vec<Json> = rows
                .into_iter()
                .enumerate()
                .filter(|(index, _row)| selected.contains(index))
                .map(|(_index, row)| row)
                .collect();
            if let Some(Json::Object(map)) = computed.get_mut(&metric) {
                map.insert(format!("{key}_total"), Json::from(total));
                map.insert(format!("{key}_affected"), Json::from(affected));
                map.insert(key.to_string(), Json::Array(kept));
                if scope_totals
                    .as_object()
                    .map(|map| !map.is_empty())
                    .unwrap_or(false)
                {
                    map.insert(format!("{key}_scopes"), scope_totals);
                }
            }
        }
    }
    computed
}

// ------------------------------------------------------------------------- //
// analysis/advice.py: the policy-lab cross-check attached to a suggestion
// ------------------------------------------------------------------------- //

/// analysis.advice.POLICIES: the lab presets, the rules each one bears on, and
/// the per-rule evidence guard (the refine note rides only the created → ready
/// card, never a review-rounds card that happens to share the rule id).
type AdvicePolicy = (&'static str, &'static [&'static str], &'static [(&'static str, &'static str)]);
const ADVICE_POLICIES: [AdvicePolicy; 5] = [
    (
        "refine",
        &["jira-waiting-time", "jira-conformance"],
        &[("jira-waiting-time", "created_ready")],
    ),
    ("sentinel2", &["sentinel-queue", "sentinel-tail"], &[]),
    ("size3", &["pr-size", "flow-efficiency"], &[]),
    ("sla4", &["review-sla", "review-tail"], &[]),
    ("roundcap2", &["round-cap"], &[]),
];

/// analysis.advice.attach, in place: the lab's verdict travels with its rule.
///
/// Everything the block carries is the report's own entry (one source, the
/// artefact the Policy page shows); `applies_to` and `best` are the only facts
/// this function derives.
pub fn advice_attach(suggestions: &mut [Json], cross_check: &Json) {
    if !flag(at(cross_check, "available")) {
        return;
    }
    let best_id = text(at(at(cross_check, "best"), "id")).map(|text| text.to_string());
    let entries = list(at(cross_check, "policies"));
    let mut by_rule: Vec<(&str, &'static str, Json, Option<&str>)> = Vec::new();
    for (policy, rules, scopes) in ADVICE_POLICIES {
        let entry = match entries
            .iter()
            .find(|entry| text(at(entry, "id")) == Some(policy))
        {
            Some(entry) => entry.clone(),
            None => continue,
        };
        for rule_id in rules {
            let scope = scopes
                .iter()
                .find(|(rule, _segment)| rule == rule_id)
                .map(|(_rule, segment)| *segment);
            by_rule.push((rule_id, policy, entry.clone(), scope));
        }
    }
    for suggestion in suggestions.iter_mut() {
        let id = id_of(suggestion).to_string();
        let (policy, entry, metric_scope) = match by_rule
            .iter()
            .find(|(rule_id, _policy, _entry, _scope)| *rule_id == id)
        {
            Some(found) => (found.1, found.2.clone(), found.3),
            None => continue,
        };
        // prd/46 §3 / prd/55 §2: attach the note only to the metric it models.
        if let Some(segment) = metric_scope {
            let evidence = at(suggestion, "evidence");
            if text(at(evidence, "segment_key")) != Some(segment) {
                continue;
            }
        }
        let applies_to = if metric_scope.is_some() {
            String::from("the created → ready segment")
        } else {
            text(at(suggestion, "metric")).unwrap_or("").to_string()
        };
        let mut block = jobject();
        block
            .set("policy", jstr(policy))
            .set("label", at(&entry, "label").clone())
            .set("cycle_percent", at(&entry, "cycle_percent").clone())
            .set(
                "delivered_percent",
                at(&entry, "delivered_percent").clone(),
            )
            .set("within_noise", at(&entry, "within_noise").clone())
            .set("contradiction", at(&entry, "contradiction").clone())
            .set("supports", at(&entry, "supports").clone())
            .set("applies_to", Json::from(applies_to))
            .set("best", Json::from(best_id.as_deref() == Some(policy)))
            .set("note", at(&entry, "note").clone())
            .set("guardrail", at(&entry, "guardrail").clone());
        suggestion.set("policy_lab", block);
    }
}

/// The whole suggestion pipeline, in the Python's order: each step feeds the next.
pub struct Pipeline {
    pub metrics: Json,
    pub suggestions: Vec<Json>,
    pub at_stake: Json,
    /// Drill rows retained by the push pipeline, keyed by metric. A metric in
    /// here has no `rows` array in `metrics`; the emitter writes it.
    pub rows: BTreeMap<String, rowpipe::RowSet>,
    /// `rows_scopes` keys the suggestions name, per metric.
    pub scopes: BTreeMap<String, BTreeSet<String>>,
}

impl Pipeline {
    /// Put the streamed rows into `metrics` as JSON (the `--block insights`
    /// path, which prints a value rather than streaming a body).
    pub fn materialise_rows(&mut self) {
        let row_sets = std::mem::take(&mut self.rows);
        if row_sets.is_empty() {
            return;
        }
        let Json::Object(metrics) = &mut self.metrics else {
            return;
        };
        for (metric, row_set) in row_sets {
            let Some(Json::Object(block)) = metrics.get_mut(&metric) else {
                continue;
            };
            if let Json::Object(extra) = row_set.to_json(self.scopes.get(&metric)) {
                for (key, value) in extra {
                    block.insert(key, value);
                }
            }
        }
    }
}

#[allow(clippy::too_many_arguments)]
pub fn run(
    court: &Court,
    sub: &Substrate,
    calendar: Option<&Calendar>,
    data: &JiraData,
    threads: &[Thread],
    sizes: &HashMap<String, rules::SizeInfo>,
    caps: (i64, i64),
    window: (i64, i64),
    sprint_facts: &SprintFacts,
    level: &str,
    bots: &HashSet<String>,
    policy_lab: &Json,
) -> Pipeline {
    let input = MetricsInput {
        court,
        sub,
        calendar,
        data,
        threads,
        sizes,
        caps,
        window,
        sprint_facts,
        policy_lab,
    };
    let (computed, rows, example_keys, flow_excess) = metrics(&input);
    let round_hours = num_or(at(at(&computed, "review_cost"), "hours_per_round"), 24.0);
    let debug = std::env::var_os("MSP_BUILD_TIMING").is_some();
    let mark = |name: &str, started: &mut std::time::Instant| {
        if debug {
            eprintln!("{:28} {:8.4}s", name, started.elapsed().as_secs_f64());
        }
        *started = std::time::Instant::now();
    };
    let mut phase = std::time::Instant::now();
    let mut suggestions = crate::suggestions::templates(
        &computed,
        level,
        round_hours,
        bots,
        Some(window),
        &example_keys,
        Some(flow_excess),
    );
    rank(&mut suggestions, false);
    mark("templates + rank", &mut phase);
    advice_attach(&mut suggestions, policy_lab);
    rank(&mut suggestions, true);
    mark("attach + rank(lab)", &mut phase);
    let at_stake = attribute_at_stake(&mut suggestions);
    mark("at_stake", &mut phase);
    let scopes = suggestion_scopes(&suggestions);
    let computed = cap_drill_down(computed, &scopes, DRILL_CAP);
    mark("cap_drill_down", &mut phase);
    Pipeline {
        metrics: computed,
        suggestions,
        at_stake,
        rows,
        scopes,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Python's `rules.attribute_at_stake` on this list (v0.57.1, run on the
    /// same objects): the pool allocation, the person-scope specificity shift,
    /// the attribution to the owner and the zero-hours correlation rule.
    const STAKE_INPUT: &str = r#"[
 {"id":"reviewer-p1","metric":"reviewer_responsiveness","impact_hours":5.0,"impact_score":1.0,"severity":"warning","sample":10,"scope":{"kind":"person","person":"p1"},"rank":1},
 {"id":"vacation-p2-2024-05-01","metric":"vacation_blocking","impact_hours":3.0,"impact_score":1.0,"severity":"warning","sample":10,"scope":{"kind":"person","person":"p2"},"rank":2},
 {"id":"rebase-waste","metric":"rebase_waste","impact_hours":2.0,"impact_score":1.0,"severity":"warning","sample":10,"scope":{"kind":"team"},"rank":3},
 {"id":"round-cap","metric":"rework_loops","impact_hours":20.0,"impact_score":1.0,"severity":"warning","sample":10,"scope":{"kind":"team"},"rank":4},
 {"id":"jira-worklog-mismatch","metric":"worklog_cross_check","impact_hours":0.0,"impact_score":0.0,"severity":"warning","sample":10,"scope":{"kind":"team"},"rank":5},
 {"id":"jira-worklog-noise","metric":"worklog_cross_check","impact_hours":4.0,"impact_score":1.0,"severity":"warning","sample":10,"scope":{"kind":"team"},"rank":6},
 {"id":"sprint-on-time","metric":"sprint_delivery","impact_hours":30.0,"impact_score":1.0,"severity":"critical","sample":10,"scope":{"kind":"sprint","sprint":7},"rank":7},
 {"id":"mystery","metric":"x","impact_hours":1.5,"impact_score":1.0,"severity":"info","sample":1,"scope":{"kind":"team"},"rank":8}
]"#;

    const STAKE_EXPECTED: &str = r#"{"hours":55.5,"rules":8,"attributed_rules":6,"overlap_hours":10.0,"pools":[
 {"pool":"pr_wait","hours":20.0,"ceiling_hours":20.0,"owner":"round-cap","owner_rank":4,"rules":[
   {"id":"round-cap","rank":4,"hours":20.0,"attributed_hours":13.0},
   {"id":"reviewer-p1","rank":1,"hours":5.0,"attributed_hours":5.0},
   {"id":"rebase-waste","rank":3,"hours":2.0,"attributed_hours":2.0},
   {"id":"vacation-p2-2024-05-01","rank":2,"hours":3.0,"attributed_hours":0.0}]},
 {"pool":"rule:mystery","hours":1.5,"ceiling_hours":1.5,"owner":"mystery","owner_rank":8,"rules":[
   {"id":"mystery","rank":8,"hours":1.5,"attributed_hours":1.5}]},
 {"pool":"sprint_late","hours":30.0,"ceiling_hours":30.0,"owner":"sprint-on-time","owner_rank":7,"rules":[
   {"id":"sprint-on-time","rank":7,"hours":30.0,"attributed_hours":30.0}]},
 {"pool":"worklog","hours":4.0,"ceiling_hours":4.0,"owner":"jira-worklog-noise","owner_rank":6,"rules":[
   {"id":"jira-worklog-noise","rank":6,"hours":4.0,"attributed_hours":4.0},
   {"id":"jira-worklog-mismatch","rank":5,"hours":0.0,"attributed_hours":0.0}]}]}"#;

    fn parse(text: &str) -> Json {
        serde_json::from_str(text).expect("test fixture is JSON")
    }

    #[test]
    fn attribute_at_stake_matches_python() {
        let mut suggestions: Vec<Json> = parse(STAKE_INPUT)
            .as_array()
            .unwrap()
            .clone();
        let out = attribute_at_stake(&mut suggestions);
        let expected = parse(STAKE_EXPECTED);
        for key in ["hours", "rules", "attributed_rules", "overlap_hours", "pools"] {
            assert_eq!(out.get(key), expected.get(key), "{key}");
        }
        // The per-suggestion blocks, in the list's own order.
        let blame: Vec<&Json> = suggestions
            .iter()
            .map(|suggestion| suggestion.get("at_stake").unwrap())
            .collect();
        assert_eq!(blame[0].get("specificity"), Some(&Json::from(1)));
        assert_eq!(blame[1].get("specificity"), Some(&Json::from(9)));
        assert_eq!(
            blame[1].get("attributed_to"),
            Some(&Json::from("round-cap"))
        );
        assert_eq!(blame[1].get("attributed_to_rank"), Some(&Json::from(4)));
        assert_eq!(blame[2].get("attributed_hours"), Some(&Json::from(2.0)));
        assert_eq!(blame[3].get("attributed_hours"), Some(&Json::from(13.0)));
        assert_eq!(blame[4].get("attributed_to"), Some(&Json::Null));
    }

    /// Python's `advice.attach` + `rank(lab_aware=True)` on this report: the
    /// refine note rides only the created → ready card, a contradicted rule is
    /// demoted below every rule the lab does not contradict, and `best` names
    /// the banner's own scenario.
    const REPORT: &str = r#"{"available":true,"policies":[
 {"id":"refine","label":"refine before start","cycle_percent":81.0,"delivered_percent":4.0,
  "within_noise":false,"contradiction":false,"supports":true,
  "note":"the policy lab models this at +81 % cycle (caveat)",
  "guardrail":{"modelled":true,"label":"rounds","text":"rounds 2.1 → 2.4 (model)","worsens":true,
   "parts":[{"text":"rounds 2.1 → 2.4 (model)","tone":"warning"}]}},
 {"id":"sla4","label":"review SLA 4 h","cycle_percent":-3.0,"delivered_percent":-12.0,
  "within_noise":true,"contradiction":true,"supports":false,
  "note":"the policy lab finds no clear effect (−3 % cycle, within its run-to-run spread) (caveat)",
  "guardrail":null},
 {"id":"roundcap2","label":"cap review at 2 rounds","cycle_percent":-9.0,"delivered_percent":1.0,
  "within_noise":false,"contradiction":false,"supports":true,
  "note":"the policy lab models this at −9 % cycle (caveat)",
  "guardrail":{"modelled":true,"label":"rounds","text":"rounds 2.1 → 2.0 (model)","worsens":false,
   "parts":[{"text":"rounds 2.1 → 2.0 (model)","tone":"neutral"}]}}],
 "best":{"id":"roundcap2","label":"cap review at 2 rounds","cycle_percent":-9.0,"delivered_percent":1.0},
 "note":"the lab's best scenario is cap review at 2 rounds — −9 % cycle","basis":"b"}"#;

    const ATTACH_INPUT: &str = r#"[
 {"id":"jira-waiting-time","metric":"waiting_time_decomposition","evidence":{"segment_key":"created_ready"},"impact_score":7.0,"impact_hours":7.0,"severity":"warning","sample":10},
 {"id":"jira-waiting-time","metric":"waiting_time_decomposition","evidence":{"segment_key":"review_rounds"},"impact_score":7.0,"impact_hours":7.0,"severity":"warning","sample":10},
 {"id":"review-sla","metric":"time_to_first_review","evidence":{},"impact_score":7.0,"impact_hours":7.0,"severity":"critical","sample":10},
 {"id":"round-cap","metric":"rework_loops","evidence":{},"impact_score":7.0,"impact_hours":7.0,"severity":"warning","sample":10},
 {"id":"jira-conformance","metric":"jira_conformance","evidence":{},"impact_score":7.0,"impact_hours":7.0,"severity":"info","sample":10},
 {"id":"no-such-rule","metric":"x","evidence":{},"impact_score":1.0,"impact_hours":1.0,"severity":"info","sample":1}
]"#;

    #[test]
    fn attach_and_lab_aware_rank_match_python() {
        let mut suggestions: Vec<Json> = parse(ATTACH_INPUT).as_array().unwrap().clone();
        advice_attach(&mut suggestions, &parse(REPORT));
        rank(&mut suggestions, true);
        let ids: Vec<&str> = suggestions
            .iter()
            .map(|suggestion| suggestion.get("id").unwrap().as_str().unwrap())
            .collect();
        // The two uncontradicted rules first, then round-cap (best scenario),
        // then the contradicted SLA rule, then the zero-score rules by id.
        assert_eq!(
            ids,
            vec![
                "jira-waiting-time",
                "jira-waiting-time",
                "round-cap",
                "jira-conformance",
                "no-such-rule",
                "review-sla",
            ]
        );
        // The review-rounds card keeps the same id but must not carry the note.
        assert!(suggestions[1].get("policy_lab").is_none());
        let first = suggestions[0].get("policy_lab").unwrap();
        assert_eq!(first.get("policy"), Some(&Json::from("refine")));
        assert_eq!(
            first.get("applies_to"),
            Some(&Json::from("the created → ready segment"))
        );
        assert_eq!(first.get("best"), Some(&Json::from(false)));
        assert_eq!(
            first.get("guardrail").unwrap().get("worsens"),
            Some(&Json::from(true))
        );
        let best = suggestions[2].get("policy_lab").unwrap();
        assert_eq!(best.get("best"), Some(&Json::from(true)));
        assert_eq!(
            suggestions[2].get("rank"),
            Some(&Json::from(3)),
            "the best-scenario rule ranks above the contradicted one"
        );
        assert_eq!(suggestions[5].get("rank"), Some(&Json::from(6)));
    }

    /// Python's `rules.cap_drill_down(computed, suggestions, cap=2)` on this
    /// block: the survivor set is the page's prefix plus each scope's prefix,
    /// kept in the metric's own order, with honest totals and scope counts.
    const CAP_COMPUTED: &str = r#"{"cycle_time":{"hours":1.0,"rows":[
 {"id":"p1","person":"b","hours":1.0,"affected":false,"commit":1},
 {"id":"p2","person":"a","hours":2.0,"affected":false,"commit":1},
 {"id":"p3","person":"a","hours":3.0,"affected":true,"commit":1},
 {"id":"p4","person":"b","hours":4.0,"affected":false,"commit":1},
 {"id":"p5","person":"a","hours":5.0,"affected":false,"commit":1},
 {"id":"p6","person":"b","hours":6.0,"affected":true,"commit":1},
 {"id":"p7","person":"a","hours":7.0,"affected":false,"commit":1},
 {"id":"p8","person":"b","hours":8.0,"affected":false,"commit":1}],"prs":[]},
 "jira":{"available":true}}"#;

    const CAP_EXPECTED: &str = r#"{"cycle_time":{"hours":1.0,"rows":[
 {"id":"p3","person":"a","hours":3.0,"affected":true,"commit":1},
 {"id":"p6","person":"b","hours":6.0,"affected":true,"commit":1},
 {"id":"p7","person":"a","hours":7.0,"affected":false,"commit":1},
 {"id":"p8","person":"b","hours":8.0,"affected":false,"commit":1}],"prs":[],
 "rows_total":8,"rows_affected":2,
 "rows_scopes":{"person:a":{"total":4,"affected":1},"person:b":{"total":4,"affected":1}}},
 "jira":{"available":true}}"#;

    #[test]
    fn cap_drill_down_matches_python() {
        let computed = parse(CAP_COMPUTED);
        let suggestions: Vec<Json> = vec![
            parse(r#"{"id":"reviewer-a","metric":"cycle_time","scope":{"kind":"person","person":"a"}}"#),
            parse(r#"{"id":"reviewer-b","metric":"cycle_time","scope":{"kind":"person","person":"b"}}"#),
        ];
        let out = cap_drill_down(computed, &suggestion_scopes(&suggestions), 2);
        assert_eq!(out, parse(CAP_EXPECTED));
    }
}
