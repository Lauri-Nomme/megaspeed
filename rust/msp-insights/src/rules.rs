//! The remaining PR-level rule blocks (analysis/rules.py), each one a fold over
//! the shared per-PR facts.
//!
//! Ported one at a time; a block only appears here once its return value is
//! semantically identical to the Python's (`semantic_diff.py` differences 0).

use std::collections::{BTreeMap, BTreeSet, HashMap};

use serde_json::Value;

use crate::blocks::{drill_order, pr_row, rows_json};
use crate::calendar::Calendar;
use crate::duck::{Col, Duckdb};
use crate::facts::{self, PrFacts};
use crate::json::*;
use crate::metrics::{self, py_sum, pyr};
use crate::model::Court;
use crate::rowpipe;
use crate::substrate::Substrate;
use crate::survival;

pub const MAX_REVIEW_ROUNDS: i64 = 3;
pub const REVIEW_ROUND_CAP_TARGET: i64 = 2;
pub const TARGET_CYCLE_HOURS: f64 = 72.0;
pub const DEFAULT_ROUND_HOURS: f64 = 24.0;
pub const SIZE_COMMIT_CAP: i64 = 10;
pub const SIZE_LINE_CAP: i64 = 400;
pub const SIZE_CAP_MIN: i64 = 1;
pub const SIZE_CAP_MAX: i64 = 10_000;

pub const ROUND_COST_BASIS: &str = "median PR cycle time ÷ its review rounds";
pub const ROUND_SLOPE_BASIS: &str = "marginal hours per extra round (regression \
over merged PRs) — the same basis as 'each extra round adds' on the round-cap rule";

// --------------------------------------------------------------------------- #
// rework_loops (analysis.rules:1908)
// --------------------------------------------------------------------------- #

pub fn rework_loops(court: &Court, sub: &Substrate, calendar: Option<&Calendar>, window: (i64, i64)) -> Json {
    let all_facts = sub.facts_for(court, calendar);
    let mut rounds: Vec<i64> = Vec::new();
    let mut by_class: BTreeMap<String, (i64, BTreeSet<String>)> = BTreeMap::new();
    let mut rows: Vec<Vec<(String, Json)>> = Vec::new();
    let mut excluded_pure_rebase = 0i64;
    let mut excluded_push_unapprovals = 0i64;
    let mut excluded_pre_first_review = 0i64;
    let mut pairs: Vec<(f64, f64)> = Vec::new();
    let mut cycle_by_rounds: BTreeMap<i64, Vec<f64>> = BTreeMap::new();
    let mut merged_rounds: Vec<i64> = Vec::new();
    for state in metrics::cohort(court, window) {
        let facts: &PrFacts = match all_facts.get(state.pr.object_id.as_str()) {
            Some(facts) => facts,
            None => continue,
        };
        let count = facts.rounds;
        rounds.push(count);
        if state.pr.state == "merged" && state.pr.closed_ts.is_some() {
            merged_rounds.push(count);
            if let Some(cycle) = facts.closed_hours {
                pairs.push((count as f64, cycle));
                cycle_by_rounds.entry(count).or_default().push(cycle);
            }
        }
        excluded_pre_first_review += facts.pre_first_review;
        excluded_pure_rebase += facts.pure_rebase;
        excluded_push_unapprovals += facts.push_unapprovals;
        let mut classes: BTreeSet<String> = BTreeSet::new();
        for class in &facts.push_classes {
            by_class.entry(class.clone()).or_insert((0, BTreeSet::new())).0 += 1;
            classes.insert(class.clone());
        }
        for class in &classes {
            by_class
                .entry(class.clone())
                .or_insert((0, BTreeSet::new()))
                .1
                .insert(state.pr.object_id.clone());
        }
        let mut row = pr_row(&state.pr);
        row.push((String::from("rounds"), Json::from(count)));
        row.push((
            String::from("pushes"),
            Json::from(facts.push_classes.len() as i64),
        ));
        row.push((String::from("unapprovals"), Json::from(facts.unapprovals)));
        row.push((
            String::from("push_classes"),
            Json::Array(classes.into_iter().map(Json::from).collect()),
        ));
        row.push((
            String::from("over_max_rounds"),
            Json::from(count > MAX_REVIEW_ROUNDS),
        ));
        row.push((
            String::from("affected"),
            Json::from(count > REVIEW_ROUND_CAP_TARGET),
        ));
        rows.push(row);
    }
    let xs: Vec<f64> = pairs.iter().map(|(value, _cycle)| *value).collect();
    let ys: Vec<f64> = pairs.iter().map(|(_value, cycle)| *cycle).collect();
    let correlation = facts::pearson(&xs, &ys);
    let slope = facts::slope(&pairs);
    let total_rounds: i64 = rounds.iter().sum();
    let mean_rounds = if rounds.is_empty() {
        None
    } else {
        Some(pyr(total_rounds as f64 / rounds.len() as f64, 2))
    };
    let rounds_all: Vec<f64> = rounds.iter().map(|value| *value as f64).collect();
    let merged_floats: Vec<f64> = merged_rounds.iter().map(|value| *value as f64).collect();
    let mut by_class_json = BTreeMap::new();
    for (class, (pushes, prs)) in &by_class {
        let mut entry = jobject();
        entry
            .set("pushes", Json::from(*pushes))
            .set("prs", Json::from(prs.len() as i64));
        by_class_json.insert(class.clone(), entry);
    }
    let mut median_cycle = jobject();
    for (count, median) in facts::medians_by_rounds(&cycle_by_rounds) {
        median_cycle.set(&count, jopt_float(median));
    }
    let mut out = jobject();
    out.set("n", Json::from(rounds.len() as i64))
        .set("total_rounds", Json::from(total_rounds))
        .set("mean_rounds", jopt_float(mean_rounds))
        .set("median_rounds", jopt_float(metrics::median(&rounds_all)))
        .set(
            "median_rounds_merged",
            jopt_float(metrics::median(&merged_floats)),
        )
        .set("median_rounds_all", jopt_float(metrics::median(&rounds_all)))
        .set(
            "rounds_median_basis",
            jstr("median over merged PRs (the same cohort as r and the slope); \
median_rounds_all includes open and declined PRs"),
        )
        .set("p90_rounds", jopt_float(metrics::p90(&rounds_all)))
        .set(
            "prs_over_target",
            Json::from(
                rounds
                    .iter()
                    .filter(|value| **value > REVIEW_ROUND_CAP_TARGET)
                    .count() as i64,
            ),
        )
        .set(
            "prs_over_max",
            Json::from(
                rounds
                    .iter()
                    .filter(|value| **value > MAX_REVIEW_ROUNDS)
                    .count() as i64,
            ),
        )
        .set(
            "excess_rounds",
            Json::from(
                rounds
                    .iter()
                    .map(|value| (*value - REVIEW_ROUND_CAP_TARGET).max(0))
                    .sum::<i64>(),
            ),
        )
        .set("target_rounds", Json::from(REVIEW_ROUND_CAP_TARGET))
        .set("max_rounds", Json::from(MAX_REVIEW_ROUNDS))
        .set("rounds_cycle_n", Json::from(pairs.len() as i64))
        .set("rounds_cycle_correlation", jopt_float(correlation))
        .set("rounds_cycle_slope_hours", jopt_float(slope))
        .set("median_cycle_by_rounds", median_cycle)
        .set(
            "rounds_cycle_basis",
            jstr("Pearson r between a PR's review rounds and its created → merged \
cycle, over merged PRs with a measured cycle; the slope is the marginal hours per \
extra round"),
        )
        .set("excluded_pure_rebase", Json::from(excluded_pure_rebase))
        .set(
            "excluded_push_unapprovals",
            Json::from(excluded_push_unapprovals),
        )
        .set(
            "excluded_pre_first_review",
            Json::from(excluded_pre_first_review),
        )
        .set(
            "round_note",
            jstr("rounds = #pr_pushed (after first review, excluding a pure rebase \
that lost no approval) + #pr_unapproved with cause != push (after first review); \
the excluded events are counted above"),
        )
        .set("rows", rows_json(drill_order(rows)))
        .set("by_push_class", jobject_of(by_class_json.into_iter().collect()));
    out
}

// --------------------------------------------------------------------------- #
// rebase_waste (analysis.rules:2027)
// --------------------------------------------------------------------------- #

pub fn rebase_waste(court: &Court, window: (i64, i64)) -> Json {
    let states = metrics::cohort(court, window);
    let mut lost: BTreeMap<String, i64> = BTreeMap::new();
    let mut prs: BTreeSet<String> = BTreeSet::new();
    let mut unapprovals = 0i64;
    let mut rows: Vec<Vec<(String, Json)>> = Vec::new();
    for state in &states {
        let mut last_push_class: Option<String> = None;
        let mut lost_here: BTreeMap<String, i64> = BTreeMap::new();
        for event in &state.events {
            if event.activity == "pr_pushed" {
                last_push_class = Some(facts::push_class(event));
            } else if event.activity == "pr_unapproved" {
                unapprovals += 1;
                prs.insert(state.pr.object_id.clone());
                let cause = if event.attr_str("cause") == Some("manual") {
                    String::from("manual")
                } else {
                    last_push_class
                        .clone()
                        .unwrap_or_else(|| String::from("other"))
                };
                *lost.entry(cause.clone()).or_insert(0) += 1;
                *lost_here.entry(cause).or_insert(0) += 1;
            }
        }
        if !lost_here.is_empty() {
            let mut row = pr_row(&state.pr);
            let total: i64 = lost_here.values().sum();
            let mut lost_json = jobject();
            for (cause, count) in &lost_here {
                lost_json.set(cause, Json::from(*count));
            }
            row.push((String::from("unapprovals"), Json::from(total)));
            row.push((String::from("lost"), lost_json));
            row.push((
                String::from("lost_on_pure_rebase"),
                Json::from(lost_here.get("pure_rebase").copied().unwrap_or(0)),
            ));
            row.push((String::from("affected"), Json::from(true)));
            rows.push(row);
        }
    }
    let share_pure_rebase = if unapprovals != 0 {
        pyr(lost.get("pure_rebase").copied().unwrap_or(0) as f64 / unapprovals as f64, 2)
    } else {
        0.0
    };
    let mut out = jobject();
    out.set("n", Json::from(unapprovals))
        .set("prs", Json::from(states.len() as i64))
        .set("prs_affected", Json::from(prs.len() as i64))
        .set(
            "lost_on_pure_rebase",
            Json::from(lost.get("pure_rebase").copied().unwrap_or(0)),
        )
        .set(
            "lost_on_rebase_conflict",
            Json::from(lost.get("rebase_conflict").copied().unwrap_or(0)),
        )
        .set(
            "lost_on_content",
            Json::from(lost.get("content").copied().unwrap_or(0)),
        )
        .set(
            "lost_on_other",
            Json::from(lost.get("other").copied().unwrap_or(0)),
        )
        .set(
            "lost_manual",
            Json::from(lost.get("manual").copied().unwrap_or(0)),
        )
        .set("share_pure_rebase", Json::from(share_pure_rebase))
        .set("rows", rows_json(drill_order(rows)));
    out
}

// --------------------------------------------------------------------------- #
// conformance (analysis.rules:2279)
// --------------------------------------------------------------------------- #

pub fn conformance(court: &Court, sub: &Substrate, calendar: Option<&Calendar>, window: (i64, i64)) -> Json {
    let all_facts = sub.facts_for(court, calendar);
    let states = metrics::cohort(court, window);
    let mut merged = 0i64;
    let mut without_approval: Vec<String> = Vec::new();
    let mut over_rounds: Vec<(String, i64)> = Vec::new();
    let mut rows: Vec<Vec<(String, Json)>> = Vec::new();
    for state in &states {
        let facts: &PrFacts = match all_facts.get(state.pr.object_id.as_str()) {
            Some(facts) => facts,
            None => continue,
        };
        let approvals = facts.approvals;
        let rounds = facts.rounds;
        let unapproved = state.pr.state == "merged" && approvals == 0;
        if state.pr.state == "merged" {
            merged += 1;
            if unapproved {
                without_approval.push(state.pr.object_id.clone());
            }
        }
        if rounds > MAX_REVIEW_ROUNDS {
            over_rounds.push((state.pr.object_id.clone(), rounds));
        }
        if unapproved || rounds > MAX_REVIEW_ROUNDS {
            let mut row = pr_row(&state.pr);
            row.push((
                String::from("merged"),
                Json::from(state.pr.state == "merged"),
            ));
            row.push((String::from("approvals"), Json::from(approvals)));
            row.push((String::from("rounds"), Json::from(rounds)));
            row.push((
                String::from("merged_without_approval"),
                Json::from(unapproved),
            ));
            row.push((
                String::from("over_max_rounds"),
                Json::from(rounds > MAX_REVIEW_ROUNDS),
            ));
            row.push((String::from("affected"), Json::from(true)));
            rows.push(row);
        }
    }
    let excess: i64 = over_rounds
        .iter()
        .map(|(_object, rounds)| rounds - MAX_REVIEW_ROUNDS)
        .sum();
    without_approval.sort();
    let mut out = jobject();
    out.set("n", Json::from(states.len() as i64))
        .set("merged", Json::from(merged))
        .set(
            "merged_without_approval",
            Json::from(without_approval.len() as i64),
        )
        .set("prs_over_max_rounds", Json::from(over_rounds.len() as i64))
        .set("excess_rounds", Json::from(excess))
        .set("max_rounds", Json::from(MAX_REVIEW_ROUNDS))
        .set(
            "examples",
            Json::Array(
                without_approval
                    .iter()
                    .take(5)
                    .cloned()
                    .map(Json::from)
                    .collect(),
            ),
        )
        .set("rows", rows_json(drill_order(rows)));
    out
}

// --------------------------------------------------------------------------- #
// review_cost (analysis.rules:1088)
// --------------------------------------------------------------------------- #

pub fn review_cost(court: &Court, sub: &Substrate, calendar: Option<&Calendar>, window: (i64, i64)) -> Json {
    let all_facts = sub.facts_for(court, calendar);
    let states = metrics::cohort(court, window);
    let mut pairs: Vec<(f64, f64)> = Vec::new();
    for state in &states {
        let facts: &PrFacts = match all_facts.get(state.pr.object_id.as_str()) {
            Some(facts) => facts,
            None => continue,
        };
        let hours = match facts.closed_hours {
            Some(hours) => hours,
            None => continue,
        };
        if state.pr.state != "merged" {
            continue;
        }
        let closed = match state.pr.closed_ts {
            Some(closed) => closed,
            None => continue,
        };
        if closed <= state.pr.created_ts {
            continue;
        }
        pairs.push((facts.rounds as f64, hours));
    }
    let slope = facts::slope(&pairs);
    if let Some(slope) = slope {
        if slope > 0.0 {
            let mut out = jobject();
            out.set("hours_per_round", Json::from(slope.max(1.0)))
                .set("basis", jstr(ROUND_SLOPE_BASIS))
                .set("n", Json::from(pairs.len() as i64));
            return out;
        }
    }
    let mut per_round: Vec<f64> = Vec::new();
    for state in &states {
        let facts: &PrFacts = match all_facts.get(state.pr.object_id.as_str()) {
            Some(facts) => facts,
            None => continue,
        };
        if state.pr.closed_ts.is_none() {
            continue;
        }
        if facts.rounds <= 0 {
            continue;
        }
        if let Some(hours) = facts.closed_hours {
            per_round.push(hours / facts.rounds as f64);
        }
    }
    if !per_round.is_empty() {
        let median = metrics::median(&per_round).unwrap_or(DEFAULT_ROUND_HOURS);
        let mut out = jobject();
        out.set("hours_per_round", Json::from(median.max(1.0)))
            .set("basis", jstr(ROUND_COST_BASIS))
            .set("n", Json::from(per_round.len() as i64));
        return out;
    }
    let (start, end) = window;
    let waits: Vec<f64> = court
        .intervals
        .iter()
        .filter(|interval| interval.ball == "review")
        .filter(|interval| crate::substrate::overlaps(interval, (start, end)))
        .map(|interval| interval.hours())
        .collect();
    let median = metrics::median(&waits).unwrap_or(DEFAULT_ROUND_HOURS);
    let mut out = jobject();
    out.set("hours_per_round", Json::from(median.max(1.0)))
        .set(
            "basis",
            jstr("median review-queue wait (no closed PR with rounds yet)"),
        )
        .set("n", Json::from(waits.len() as i64));
    out
}

// --------------------------------------------------------------------------- #
// cycle_time (analysis.rules:1346)
// --------------------------------------------------------------------------- #

pub fn cycle_time(court: &Court, sub: &Substrate, calendar: Option<&Calendar>, window: (i64, i64)) -> Json {
    let all_facts = sub.facts_for(court, calendar);
    let states = metrics::cohort(court, window);
    let mut samples: Vec<f64> = Vec::new();
    let mut open_ages: Vec<f64> = Vec::new();
    let mut declined = 0i64;
    let mut rows: Vec<Vec<(String, Json)>> = Vec::new();
    for state in &states {
        let pr = &state.pr;
        let facts: &PrFacts = match all_facts.get(pr.object_id.as_str()) {
            Some(facts) => facts,
            None => continue,
        };
        if pr.closed_ts.is_none() {
            let hours = facts.age_hours.unwrap_or(0.0);
            open_ages.push(hours);
            let mut row = pr_row(pr);
            row.push((String::from("hours"), Json::from(hours)));
            row.push((String::from("censored"), Json::from(true)));
            row.push((String::from("declined"), Json::from(false)));
            row.push((String::from("merged"), Json::from(false)));
            row.push((
                String::from("over_target"),
                Json::from(hours > TARGET_CYCLE_HOURS),
            ));
            row.push((
                String::from("affected"),
                Json::from(hours > TARGET_CYCLE_HOURS),
            ));
            rows.push(row);
            continue;
        }
        let hours = match facts.closed_hours {
            Some(hours) => hours,
            None => continue,
        };
        if pr.state != "merged" {
            declined += 1;
            let mut row = pr_row(pr);
            row.push((String::from("hours"), Json::from(hours)));
            row.push((String::from("censored"), Json::from(true)));
            row.push((String::from("declined"), Json::from(true)));
            row.push((String::from("merged"), Json::from(false)));
            row.push((String::from("over_target"), Json::from(false)));
            row.push((String::from("affected"), Json::from(false)));
            rows.push(row);
            continue;
        }
        samples.push(hours);
        let mut row = pr_row(pr);
        row.push((String::from("hours"), Json::from(hours)));
        row.push((String::from("censored"), Json::from(false)));
        row.push((String::from("declined"), Json::from(false)));
        row.push((String::from("merged"), Json::from(true)));
        row.push((
            String::from("over_target"),
            Json::from(hours > TARGET_CYCLE_HOURS),
        ));
        row.push((
            String::from("affected"),
            Json::from(hours > TARGET_CYCLE_HOURS),
        ));
        rows.push(row);
    }
    let fit = survival::time_to_merge(court, sub, calendar);
    let mut censored = jobject();
    censored
        .set("open", Json::from(open_ages.len() as i64))
        .set("declined", Json::from(declined))
        .set(
            "open_median_age_hours",
            jopt_float(metrics::median(&open_ages)),
        )
        .set(
            "open_over_target",
            Json::from(
                open_ages
                    .iter()
                    .filter(|hours| **hours > TARGET_CYCLE_HOURS)
                    .count() as i64,
            ),
        )
        .set(
            "note",
            jstr("median/p90 are over merged PRs only; open PRs are right-censored \
(still running) and declined PRs never merge, so neither is in the sample — \
metrics.survival is the censoring-aware estimate"),
        );
    let mut out = jobject();
    out.set("n", Json::from(samples.len() as i64))
        .set("median_hours", jopt_float(metrics::median(&samples)))
        .set(
            "p85_hours",
            jopt_float(metrics::percentile(&samples, 0.85)),
        )
        .set("p90_hours", jopt_float(metrics::p90(&samples)))
        .set("target_hours", Json::from(TARGET_CYCLE_HOURS))
        .set(
            "over_target",
            Json::from(
                samples
                    .iter()
                    .filter(|hours| **hours > TARGET_CYCLE_HOURS)
                    .count() as i64,
            ),
        )
        .set("cohort", Json::from(states.len() as i64))
        .set("rows", rows_json(drill_order(rows)))
        .set("censored", censored)
        .set(
            "survival_median_hours",
            fit.get("median_hours").cloned().unwrap_or(Json::Null),
        )
        .set("survival_estimator", jstr("Kaplan–Meier"));
    out
}

// --------------------------------------------------------------------------- #
// pr_size (analysis.rules:2318)
// --------------------------------------------------------------------------- #

#[derive(Clone, Debug, Default)]
pub struct SizeInfo {
    pub diff_size: Option<i64>,
}

/// analysis.rules._diff_size: changed lines, or a combined `diff_size`.
fn diff_size(attributes: &Value) -> Option<i64> {
    let added = attributes.get("lines_added").and_then(|value| value.as_i64());
    let removed = attributes
        .get("lines_removed")
        .and_then(|value| value.as_i64());
    if let (Some(added), Some(removed)) = (added, removed) {
        return Some(added.max(0) + removed.max(0));
    }
    attributes
        .get("diff_size")
        .and_then(|value| value.as_i64())
        .map(|size| size.max(0))
}

/// analysis.rules.load_pr_sizes: `object_id -> {diff_size}` when captured.
pub fn load_pr_sizes(db: &mut Duckdb) -> Result<HashMap<String, SizeInfo>, String> {
    let mut out: HashMap<String, SizeInfo> = HashMap::new();
    let mut query = db.query(
        "select object_id, cast(attributes as varchar) from objects \
         where object_type = 'PR' order by object_id",
        &[Col::Text, Col::Text],
    )?;
    while let Some(row) = query.next() {
        let object_id = row[0].text();
        let attributes: Value = serde_json::from_str(&row[1].text()).unwrap_or(Value::Null);
        let size = diff_size(&attributes);
        if size.is_none() && attributes.get("lines_added").is_none() {
            continue;
        }
        out.insert(object_id, SizeInfo { diff_size: size });
    }
    Ok(out)
}

/// analysis.rules._cap: one validated size cap.
fn cap(value: Option<i64>, default: i64) -> i64 {
    match value {
        Some(number) => number.clamp(SIZE_CAP_MIN, SIZE_CAP_MAX),
        None => default,
    }
}

pub fn size_caps(commits: Option<i64>, lines: Option<i64>) -> (i64, i64) {
    (cap(commits, SIZE_COMMIT_CAP), cap(lines, SIZE_LINE_CAP))
}

pub fn pr_size(
    court: &Court,
    sub: &Substrate,
    calendar: Option<&Calendar>,
    window: (i64, i64),
    sizes: &HashMap<String, SizeInfo>,
    caps: (Option<i64>, Option<i64>),
) -> Json {
    let (commit_cap, line_cap) = size_caps(caps.0, caps.1);
    let all_facts = sub.facts_for(court, calendar);
    let mut rows: Vec<Vec<(String, Json)>> = Vec::new();
    for state in metrics::cohort(court, window) {
        let pr = &state.pr;
        let facts: &PrFacts = match all_facts.get(pr.object_id.as_str()) {
            Some(facts) => facts,
            None => continue,
        };
        let info = sizes.get(&pr.object_id);
        let size = info.and_then(|info| info.diff_size);
        let commits = state.commits.len() as i64;
        let large = commits > commit_cap || matches!(size, Some(size) if size > line_cap);
        let mut row = pr_row(pr);
        row.push((String::from("commits"), Json::from(commits)));
        row.push((String::from("diff_size"), jopt_int(size)));
        row.push((String::from("large"), Json::from(large)));
        row.push((
            String::from("first_review_hours"),
            jopt_float(facts.first_review_hours),
        ));
        row.push((String::from("rounds"), Json::from(facts.rounds)));
        row.push((String::from("affected"), Json::from(large)));
        rows.push(row);
    }

    let large: Vec<&Vec<(String, Json)>> = rows
        .iter()
        .filter(|row| row_bool(row, "large"))
        .collect();
    let small: Vec<&Vec<(String, Json)>> = rows
        .iter()
        .filter(|row| !row_bool(row, "large"))
        .collect();
    let diff_sizes: Vec<f64> = rows
        .iter()
        .filter_map(|row| row_int(row, "diff_size"))
        .map(|value| value as f64)
        .collect();
    let commits: Vec<f64> = rows
        .iter()
        .filter_map(|row| row_int(row, "commits"))
        .map(|value| value as f64)
        .collect();
    let latency = |group: &[&Vec<(String, Json)>]| -> Option<f64> {
        let values: Vec<f64> = group
            .iter()
            .filter_map(|row| row_float(row, "first_review_hours"))
            .collect();
        metrics::median(&values)
    };
    let mut commits_json = jobject();
    commits_json
        .set("median", jopt_float(metrics::median(&commits)))
        .set("p90", jopt_float(metrics::p90(&commits)))
        .set(
            "max",
            Json::from(
                commits
                    .iter()
                    .cloned()
                    .fold(None::<f64>, |best, value| {
                        Some(match best {
                            Some(best) if best >= value => best,
                            _ => value,
                        })
                    })
                    .map(|value| value as i64)
                    .unwrap_or(0),
            ),
        )
        .set("total", Json::from(py_sum(commits.iter().copied()) as i64));
    let mut diff_json = jobject();
    diff_json
        .set("available", Json::from(!diff_sizes.is_empty()))
        .set("pending", Json::from(diff_sizes.is_empty()))
        .set("n", Json::from(diff_sizes.len() as i64))
        .set("median", jopt_float(metrics::median(&diff_sizes)))
        .set("p90", jopt_float(metrics::p90(&diff_sizes)))
        .set(
            "max",
            Json::from(
                diff_sizes
                    .iter()
                    .cloned()
                    .fold(None::<f64>, |best, value| {
                        Some(match best {
                            Some(best) if best >= value => best,
                            _ => value,
                        })
                    })
                    .map(|value| value as i64)
                    .unwrap_or(0),
            ),
        );
    let large_rounds: Vec<f64> = large
        .iter()
        .filter_map(|row| row_int(row, "rounds"))
        .map(|value| value as f64)
        .collect();
    let small_rounds: Vec<f64> = small
        .iter()
        .filter_map(|row| row_int(row, "rounds"))
        .map(|value| value as f64)
        .collect();
    let mut chosen = jobject();
    chosen
        .set("commits", Json::from(commit_cap))
        .set("lines", Json::from(line_cap));
    let mut defaults = jobject();
    defaults
        .set("commits", Json::from(SIZE_COMMIT_CAP))
        .set("lines", Json::from(SIZE_LINE_CAP));
    let mut out = jobject();
    out.set("n", Json::from(rows.len() as i64))
        .set("commits", commits_json)
        .set("diff_size", diff_json)
        .set("commits_cap", Json::from(commit_cap))
        .set("lines_cap", Json::from(line_cap))
        .set("caps", chosen)
        .set("default_caps", defaults)
        .set(
            "over_commits_cap",
            Json::from(
                rows.iter()
                    .filter(|row| row_int(row, "commits").unwrap_or(0) > commit_cap)
                    .count() as i64,
            ),
        )
        .set(
            "over_lines_cap",
            Json::from(
                rows.iter()
                    .filter(|row| matches!(row_int(row, "diff_size"), Some(size) if size > line_cap))
                    .count() as i64,
            ),
        )
        .set("large_prs", Json::from(large.len() as i64))
        .set("small_prs", Json::from(small.len() as i64))
        .set(
            "large_share",
            Json::from(if rows.is_empty() {
                0.0
            } else {
                pyr(large.len() as f64 / rows.len() as f64, 2)
            }),
        )
        .set(
            "large_median_first_review_hours",
            jopt_float(latency(&large)),
        )
        .set(
            "small_median_first_review_hours",
            jopt_float(latency(&small)),
        )
        .set(
            "large_median_rounds",
            jopt_float(metrics::median(&large_rounds)),
        )
        .set(
            "small_median_rounds",
            jopt_float(metrics::median(&small_rounds)),
        )
        .set("rows", rows_json(drill_order(rows)));
    out
}

fn row_get<'a>(row: &'a [(String, Json)], key: &str) -> Option<&'a Json> {
    row.iter()
        .find(|(name, _value)| name == key)
        .map(|(_name, value)| value)
}

fn row_int(row: &[(String, Json)], key: &str) -> Option<i64> {
    row_get(row, key).and_then(|value| value.as_i64())
}

fn row_float(row: &[(String, Json)], key: &str) -> Option<f64> {
    row_get(row, key).and_then(|value| value.as_f64())
}

fn row_bool(row: &[(String, Json)], key: &str) -> bool {
    matches!(row_get(row, key), Some(Json::Bool(true)))
}

// --------------------------------------------------------------------------- #
// comment_tax (analysis.rules:2163)
// --------------------------------------------------------------------------- #

pub fn comment_tax(
    court: &Court,
    threads: &[crate::threads::Thread],
    window: (i64, i64),
) -> Json {
    let fold = fold_comment_tax(court, threads, window);
    let mut out = comment_block(&fold);
    out.set("rows", comment_rows(&fold));
    out
}

/// One classified thread as a row source: enough to build either the value row
/// or a typed item, with the thread and its PR held by reference.
struct CommentSource<'a> {
    thread: &'a crate::threads::Thread,
    pr: Option<&'a crate::model::Pr>,
    comment_type: &'a str,
    outcome: &'a str,
    wasted: bool,
}

/// The full-stream fold behind `comment_tax`: every aggregate counter plus one
/// source per classified thread, in the reference's insertion order.
struct CommentTax<'a> {
    considered: i64,
    classified: i64,
    wasted: i64,
    kinds: BTreeMap<String, i64>,
    outcomes: BTreeMap<String, i64>,
    matrix: BTreeMap<String, BTreeMap<String, i64>>,
    by_type: BTreeMap<String, (i64, i64)>,
    versions: BTreeMap<String, i64>,
    sources: Vec<CommentSource<'a>>,
}

/// analysis.rules.comment_tax, step 1: the one pass that classifies threads and
/// records their order. Row data is not built here; `sources` is the stream the
/// value path and the push pipeline both read.
fn fold_comment_tax<'a>(
    court: &'a Court,
    threads: &'a [crate::threads::Thread],
    window: (i64, i64),
) -> CommentTax<'a> {
    let (start, end) = window;
    let states = metrics::cohort(court, window);
    let cohort: std::collections::HashSet<&str> = states
        .iter()
        .map(|state| state.pr.object_id.as_str())
        .collect();
    let pr_by_label: HashMap<String, &'a crate::model::Pr> = court
        .prs
        .iter()
        .map(|state| {
            (
                format!("PR:{}#{}", state.pr.repo, state.pr.pr_id),
                &state.pr,
            )
        })
        .collect();
    let mut matrix: BTreeMap<String, BTreeMap<String, i64>> = BTreeMap::new();
    let mut by_type: BTreeMap<String, (i64, i64)> = BTreeMap::new();
    let mut outcomes: BTreeMap<String, i64> = BTreeMap::new();
    let mut versions: BTreeMap<String, i64> = BTreeMap::new();
    let mut kinds: BTreeMap<String, i64> = BTreeMap::new();
    let mut considered = 0i64;
    let mut classified = 0i64;
    let mut wasted = 0i64;
    let mut sources: Vec<CommentSource<'a>> = Vec::new();
    for thread in threads {
        let label = thread.pr_object();
        let in_cohort = match &label {
            Some(label) => thread.pr_id.is_some() && cohort.contains(label.as_str()),
            None => false,
        };
        if !in_cohort {
            match thread.created_at {
                Some(created) if start <= created && created <= end => {}
                _ => continue,
            }
        }
        considered += 1;
        *kinds
            .entry(
                thread
                    .comment_kind
                    .clone()
                    .unwrap_or_else(|| String::from("review")),
            )
            .or_insert(0) += 1;
        let comment_type = match &thread.comment_type {
            Some(comment_type) if !comment_type.is_empty() => comment_type.as_str(),
            _ => continue,
        };
        classified += 1;
        *versions
            .entry(
                thread
                    .classifier_version
                    .clone()
                    .unwrap_or_else(|| String::from("unknown")),
            )
            .or_insert(0) += 1;
        let outcome = match &thread.thread_outcome {
            Some(outcome) if !outcome.is_empty() => outcome.as_str(),
            _ => "unresolved",
        };
        *matrix
            .entry(comment_type.to_string())
            .or_default()
            .entry(outcome.to_string())
            .or_insert(0) += 1;
        *outcomes.entry(outcome.to_string()).or_insert(0) += 1;
        by_type
            .entry(comment_type.to_string())
            .or_insert((0, 0))
            .0 += 1;
        let wasted_here = outcome == "rejected" || outcome == "walked_back";
        if wasted_here {
            wasted += 1;
            by_type
                .entry(comment_type.to_string())
                .or_insert((0, 0))
                .1 += 1;
        }
        let pr = label
            .as_ref()
            .and_then(|label| pr_by_label.get(label))
            .copied();
        sources.push(CommentSource {
            thread,
            pr,
            comment_type,
            outcome,
            wasted: wasted_here,
        });
    }
    CommentTax {
        considered,
        classified,
        wasted,
        kinds,
        outcomes,
        matrix,
        by_type,
        versions,
        sources,
    }
}

/// The block's own numbers, everything except the drill rows.
fn comment_block(fold: &CommentTax<'_>) -> Json {
    let considered = fold.considered;
    let classified = fold.classified;
    let wasted = fold.wasted;
    let kinds = &fold.kinds;
    let outcomes = &fold.outcomes;
    let matrix = &fold.matrix;
    let by_type = &fold.by_type;
    let versions = &fold.versions;
    let disclosure = crate::threads::thread_label_disclosure(versions);
    let kind = disclosure
        .get("kind")
        .and_then(|value| value.as_str())
        .unwrap_or("");
    let read_source = if kind == "mock" {
        "or a label from the deterministic mock classifier (a placeholder, not a model read)"
    } else if kind == "model" || kind == "mixed" {
        "or a classifier read"
    } else {
        "or a definite classifier read"
    };
    let mut outcome_note = format!(
        "acted_on means a deterministic signal (the diff moved at the anchor) \
{read_source}; unresolved includes threads whose outcome could not be \
determined, so wasted_share is a floor, not a flattering estimate"
    );
    let available = disclosure
        .get("available")
        .and_then(|value| value.as_bool())
        .unwrap_or(false);
    if available {
        let note = disclosure
            .get("note")
            .and_then(|value| value.as_str())
            .unwrap_or("");
        let mut chars = note.chars();
        let head = chars
            .next()
            .map(|first| first.to_uppercase().to_string())
            .unwrap_or_default();
        outcome_note.push_str(". ");
        outcome_note.push_str(&head);
        outcome_note.push_str(chars.as_str());
    }
    let mut kinds_sorted: Vec<(String, i64)> = kinds
        .iter()
        .map(|(kind, count)| (kind.clone(), *count))
        .collect();
    kinds_sorted.sort_by(|left, right| (-left.1, left.0.clone()).cmp(&(-right.1, right.0.clone())));
    let mut kinds_json = jobject();
    for (kind, count) in &kinds_sorted {
        kinds_json.set(kind, Json::from(*count));
    }
    let mut by_type_json = jobject();
    for (comment_type, (threads, wasted)) in by_type {
        let mut entry = jobject();
        entry
            .set("threads", Json::from(*threads))
            .set("wasted", Json::from(*wasted));
        by_type_json.set(comment_type, entry);
    }
    let mut matrix_json = jobject();
    for (comment_type, by_outcome) in matrix {
        let mut entry = jobject();
        for (outcome, count) in by_outcome {
            entry.set(outcome, Json::from(*count));
        }
        matrix_json.set(comment_type, entry);
    }
    let mut out = jobject();
    out.set("available", Json::from(classified > 0))
        .set("threads", Json::from(considered))
        .set("classified", Json::from(classified))
        .set("kinds", kinds_json)
        .set("wasted", Json::from(wasted))
        .set(
            "wasted_share",
            Json::from(if classified > 0 {
                pyr(wasted as f64 / classified as f64, 2)
            } else {
                0.0
            }),
        )
        .set(
            "rejected",
            Json::from(outcomes.get("rejected").copied().unwrap_or(0)),
        )
        .set(
            "walked_back",
            Json::from(outcomes.get("walked_back").copied().unwrap_or(0)),
        )
        .set(
            "unresolved",
            Json::from(outcomes.get("unresolved").copied().unwrap_or(0)),
        )
        .set(
            "acted_on",
            Json::from(outcomes.get("acted_on").copied().unwrap_or(0)),
        )
        .set("classifier", disclosure)
        .set("outcome_note", Json::from(outcome_note))
        .set("by_type", by_type_json)
        .set("matrix", matrix_json);
    out
}

/// The value pass: every row, drill-ordered. Kept as the `--block` oracle while
/// the push producer below is the body's path.
fn comment_rows(fold: &CommentTax<'_>) -> Json {
    let mut rows: Vec<Vec<(String, Json)>> = Vec::new();
    for source in &fold.sources {
        let thread = source.thread;
        let tickets: Vec<Json> = match source.pr {
            Some(pr) => pr.ticket_keys.iter().cloned().map(Json::from).collect(),
            None => Vec::new(),
        };
        let short = thread.repo.rsplit('/').next().unwrap_or(&thread.repo);
        let mut row: Vec<(String, Json)> = Vec::new();
        row.push((String::from("kind"), jstr("thread")));
        row.push((
            String::from("object_id"),
            Json::from(thread.object_id.clone()),
        ));
        row.push((String::from("repo"), Json::from(thread.repo.clone())));
        row.push(("number".to_string(), jopt_int(thread.pr_id)));
        row.push((
            String::from("id"),
            Json::from(format!(
                "{short}#{}",
                thread
                    .pr_id
                    .map(|number| number.to_string())
                    .unwrap_or_default()
            )),
        ));
        row.push((String::from("tickets"), Json::Array(tickets)));
        row.push((
            String::from("comment_type"),
            Json::from(source.comment_type.to_string()),
        ));
        row.push((
            String::from("outcome"),
            Json::from(source.outcome.to_string()),
        ));
        row.push((String::from("wasted"), Json::from(source.wasted)));
        row.push((String::from("affected"), Json::from(source.wasted)));
        row.push((
            String::from("created_at"),
            match thread.created_at {
                Some(created) if created != 0 => Json::from(metrics::iso(created)),
                _ => Json::Null,
            },
        ));
        rows.push(row);
    }
    rows_json(drill_order(rows))
}

/// The push producer: the same fold and the same block numbers, but one typed
/// item per classified thread is fed into the sinks. `seq` is the thread's
/// position in the reference's row list, the final tiebreak for the many rows
/// that share `id` (the PR's label) and have no `person`.
pub fn comment_tax_streamed(
    court: &Court,
    threads: &[crate::threads::Thread],
    window: (i64, i64),
    cap: usize,
) -> (Json, rowpipe::RowSet) {
    let fold = fold_comment_tax(court, threads, window);
    let out = comment_block(&fold);
    let mut rows = rowpipe::RowSet::new(cap);
    for (seq, source) in fold.sources.iter().enumerate() {
        let thread = source.thread;
        let short = thread.repo.rsplit('/').next().unwrap_or(&thread.repo);
        let id = format!(
            "{short}#{}",
            thread
                .pr_id
                .map(|number| number.to_string())
                .unwrap_or_default()
        );
        let tickets: &[String] = match source.pr {
            Some(pr) => pr.ticket_keys.as_slice(),
            None => &[],
        };
        let item = rowpipe::Item {
            render: rowpipe::RenderKey {
                affected: source.wasted,
                impact: if source.wasted { 1.0 } else { 0.0 },
            },
            drill: rowpipe::DrillKey {
                // A thread row carries no hours: the reference's impact term
                // is `wasted` (1.0 / 0.0) and its wire key has 0 hours.
                hours: 0.0,
                affected: source.wasted,
                id: &id,
                person: "",
                seq: seq as u64,
            },
            scope: rowpipe::Scope::Team,
            body: rowpipe::ItemBody::Comment(rowpipe::CommentBody {
                object_id: &thread.object_id,
                repo: &thread.repo,
                number: thread.pr_id,
                tickets,
                comment_type: source.comment_type,
                outcome: source.outcome,
                wasted: source.wasted,
                created_at: thread.created_at.filter(|created| *created != 0),
            }),
        };
        rows.feed(&item);
    }
    (out, rows)
}

#[cfg(test)]
mod tests {
    use super::*;

    /// analysis.rules._cap: a missing cap is the default, a bad one is clamped.
    #[test]
    fn size_caps_are_validated() {
        assert_eq!(size_caps(None, None), (SIZE_COMMIT_CAP, SIZE_LINE_CAP));
        assert_eq!(size_caps(Some(0), Some(99_999)), (SIZE_CAP_MIN, SIZE_CAP_MAX));
        assert_eq!(size_caps(Some(25), Some(800)), (25, 800));
    }
}
