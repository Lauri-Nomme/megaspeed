//! The remaining PR-level rule blocks (analysis/rules.py), each one a fold over
//! the shared per-PR facts.
//!
//! Ported one at a time; a block only appears here once its return value is
//! semantically identical to the Python's (`semantic_diff.py` differences 0).

use std::collections::{BTreeMap, BTreeSet, HashMap};

use serde_json::Value;

use crate::calendar::Calendar;
use crate::cycle::raw_hours;
use crate::duck::{Col, Duckdb};
use crate::facts::{self, PrFacts};
use crate::json::*;
use crate::metrics::{self, py_sum, pyr};
use crate::model::Court;
use crate::rowpipe;
use crate::rows;
use crate::substrate::Substrate;
use crate::stats;
use crate::thresholds::{REVIEW_ROUND_CAP_TARGET, TARGET_CYCLE_HOURS};

pub const MAX_REVIEW_ROUNDS: i64 = 3;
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

/// One PR's review-round row source.
struct ReworkSource<'a> {
    pr: &'a crate::model::Pr,
    rounds: i64,
    pushes: i64,
    unapprovals: i64,
    classes: Vec<String>,
    over_max: bool,
    affected: bool,
}

pub(crate) struct Rework<'a> {
    rounds: Vec<i64>,
    merged_rounds: Vec<i64>,
    pairs: Vec<(f64, f64)>,
    cycle_by_rounds: BTreeMap<i64, Vec<f64>>,
    by_class: BTreeMap<String, (i64, BTreeSet<String>)>,
    excluded_pure_rebase: i64,
    excluded_push_unapprovals: i64,
    excluded_pre_first_review: i64,
    sources: Vec<ReworkSource<'a>>,
}

impl<'a> Rework<'a> {
    pub(crate) fn new() -> Rework<'a> {
        Rework {
            rounds: Vec::new(),
            merged_rounds: Vec::new(),
            pairs: Vec::new(),
            cycle_by_rounds: BTreeMap::new(),
            by_class: BTreeMap::new(),
            excluded_pure_rebase: 0,
            excluded_push_unapprovals: 0,
            excluded_pre_first_review: 0,
            sources: Vec::new(),
        }
    }

    pub(crate) fn feed(&mut self, state: &'a crate::model::PrState, facts: &PrFacts) {
        let count = facts.rounds;
        self.rounds.push(count);
        if state.pr.state == "merged" && state.pr.closed_ts.is_some() {
            self.merged_rounds.push(count);
            if let Some(cycle) = facts.closed_hours {
                self.pairs.push((count as f64, cycle));
                self.cycle_by_rounds.entry(count).or_default().push(cycle);
            }
        }
        self.excluded_pre_first_review += facts.pre_first_review;
        self.excluded_pure_rebase += facts.pure_rebase;
        self.excluded_push_unapprovals += facts.push_unapprovals;
        let mut classes: BTreeSet<String> = BTreeSet::new();
        for class in &facts.push_classes {
            self.by_class
                .entry(class.clone())
                .or_insert((0, BTreeSet::new()))
                .0 += 1;
            classes.insert(class.clone());
        }
        for class in &classes {
            self.by_class
                .entry(class.clone())
                .or_insert((0, BTreeSet::new()))
                .1
                .insert(state.pr.object_id.clone());
        }
        self.sources.push(ReworkSource {
            pr: &state.pr,
            rounds: count,
            pushes: facts.push_classes.len() as i64,
            unapprovals: facts.unapprovals,
            classes: classes.into_iter().collect(),
            over_max: count > MAX_REVIEW_ROUNDS,
            affected: count > REVIEW_ROUND_CAP_TARGET,
        });
    }
}

fn fold_rework_loops<'a>(
    court: &'a Court,
    sub: &Substrate,
    calendar: Option<&Calendar>,
    window: (i64, i64),
) -> Rework<'a> {
    let all_facts = sub.facts_for(court, calendar);
    let mut fold = Rework::new();
    for state in metrics::cohort(court, window) {
        if let Some(facts) = all_facts.get(state.pr.object_id.as_str()) {
            fold.feed(state, facts);
        }
    }
    fold
}

fn rework_block(fold: &Rework<'_>) -> Json {
    let rounds = &fold.rounds;
    let xs: Vec<f64> = fold.pairs.iter().map(|(value, _cycle)| *value).collect();
    let ys: Vec<f64> = fold.pairs.iter().map(|(_value, cycle)| *cycle).collect();
    let correlation = facts::pearson(&xs, &ys);
    let slope = facts::slope(&fold.pairs);
    let total_rounds: i64 = rounds.iter().sum();
    let mean_rounds = if rounds.is_empty() {
        None
    } else {
        Some(pyr(total_rounds as f64 / rounds.len() as f64, 2))
    };
    let rounds_all: Vec<f64> = rounds.iter().map(|value| *value as f64).collect();
    let merged_floats: Vec<f64> = fold.merged_rounds.iter().map(|value| *value as f64).collect();
    let mut by_class_json = BTreeMap::new();
    for (class, (pushes, prs)) in &fold.by_class {
        let mut entry = jobject();
        entry
            .set("pushes", Json::from(*pushes))
            .set("prs", Json::from(prs.len() as i64));
        by_class_json.insert(class.clone(), entry);
    }
    let mut median_cycle = jobject();
    for (count, median) in facts::medians_by_rounds(&fold.cycle_by_rounds) {
        median_cycle.set(&count, jopt_float(median));
    }
    let mut out = jobject();
    out.set("n", Json::from(rounds.len() as i64))
        .set("total_rounds", Json::from(total_rounds))
        .set("mean_rounds", jopt_float(mean_rounds))
        .set("median_rounds", jopt_float(stats::median_rounded2(&rounds_all)))
        .set(
            "median_rounds_merged",
            jopt_float(stats::median_rounded2(&merged_floats)),
        )
        .set("median_rounds_all", jopt_float(stats::median_rounded2(&rounds_all)))
        .set(
            "rounds_median_basis",
            jstr("median over merged PRs (the same cohort as r and the slope); \
median_rounds_all includes open and declined PRs"),
        )
        .set("p90_rounds", jopt_float(stats::p90_ceil(&rounds_all)))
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
        .set("rounds_cycle_n", Json::from(fold.pairs.len() as i64))
        .set("rounds_cycle_correlation", jopt_float(correlation))
        .set("rounds_cycle_slope_hours", jopt_float(slope))
        .set("median_cycle_by_rounds", median_cycle)
        .set(
            "rounds_cycle_basis",
            jstr("Pearson r between a PR's review rounds and its created → merged \
cycle, over merged PRs with a measured cycle; the slope is the marginal hours per \
extra round"),
        )
        .set("excluded_pure_rebase", Json::from(fold.excluded_pure_rebase))
        .set(
            "excluded_push_unapprovals",
            Json::from(fold.excluded_push_unapprovals),
        )
        .set(
            "excluded_pre_first_review",
            Json::from(fold.excluded_pre_first_review),
        )
        .set(
            "round_note",
            jstr("rounds = #pr_pushed (after first review, excluding a pure rebase \
that lost no approval) + #pr_unapproved with cause != push (after first review); \
the excluded events are counted above"),
        )
        .set("by_push_class", jobject_of(by_class_json.into_iter().collect()));
    out
}

fn rework_items(rows: &mut rowpipe::RowSet, fold: &Rework<'_>) {
    for (seq, source) in fold.sources.iter().enumerate() {
        let pr = source.pr;
        let id = rowpipe::pr_label(pr);
        let row = rows::ReworkRow {
            kind: "pr",
            object_id: pr.object_id.clone(),
            repo: pr.repo.clone(),
            number: pr.pr_id,
            id: id.clone(),
            tickets: pr.ticket_keys.clone(),
            state: rows::pr_state(pr),
            rounds: source.rounds,
            pushes: source.pushes,
            unapprovals: source.unapprovals,
            push_classes: source.classes.clone(),
            over_max_rounds: source.over_max,
            affected: source.affected,
        };
        rowpipe::feed_pr(
            rows,
            &id,
            0.0,
            source.rounds as f64,
            source.affected,
            rowpipe::Order::Drill,
            0.0,
            rows::RowBody::Rework(row),
            seq as u64,
        );
    }
}

pub fn rework_loops(court: &Court, sub: &Substrate, calendar: Option<&Calendar>, window: (i64, i64)) -> Json {
    let fold = fold_rework_loops(court, sub, calendar, window);
    let mut out = rework_block(&fold);
    let mut rows = rowpipe::RowSet::collect();
    rework_items(&mut rows, &fold);
    out.set("rows", rows.collected_json());
    out
}

pub(crate) fn rework_loops_emit(
    fold: Rework<'_>,
    cap: usize,
) -> (Json, rowpipe::RowSet) {
    let out = rework_block(&fold);
    let mut rows = rowpipe::RowSet::new(cap);
    rework_items(&mut rows, &fold);
    (out, rows)
}

// --------------------------------------------------------------------------- #
// rebase_waste (analysis.rules:2027)
// --------------------------------------------------------------------------- #

/// One PR's lost-approval row source.
struct RebaseSource<'a> {
    pr: &'a crate::model::Pr,
    unapprovals: i64,
    lost: Json,
    lost_on_pure_rebase: i64,
}

pub(crate) struct Rebase<'a> {
    lost: BTreeMap<String, i64>,
    prs: BTreeSet<String>,
    unapprovals: i64,
    cohort: i64,
    sources: Vec<RebaseSource<'a>>,
}

impl<'a> Rebase<'a> {
    pub(crate) fn new() -> Rebase<'a> {
        Rebase {
            lost: BTreeMap::new(),
            prs: BTreeSet::new(),
            unapprovals: 0,
            cohort: 0,
            sources: Vec::new(),
        }
    }

    pub(crate) fn set_cohort(&mut self, cohort: i64) {
        self.cohort = cohort;
    }

    /// One cohort PR and its unapprovals by cause, in event order (the shared
    /// scan in `prpass` builds the map).
    pub(crate) fn feed(&mut self, state: &'a crate::model::PrState, lost_here: BTreeMap<String, i64>) {
        if !lost_here.is_empty() {
            let total: i64 = lost_here.values().sum();
            self.unapprovals += total;
            self.prs.insert(state.pr.object_id.clone());
            for (cause, count) in &lost_here {
                *self.lost.entry(cause.clone()).or_insert(0) += count;
            }
            let mut lost_json = jobject();
            for (cause, count) in &lost_here {
                lost_json.set(cause, Json::from(*count));
            }
            self.sources.push(RebaseSource {
                pr: &state.pr,
                unapprovals: total,
                lost: lost_json,
                lost_on_pure_rebase: lost_here.get("pure_rebase").copied().unwrap_or(0),
            });
        }
    }
}

fn fold_rebase_waste<'a>(court: &'a Court, window: (i64, i64)) -> Rebase<'a> {
    let states = metrics::cohort(court, window);
    let mut fold = Rebase::new();
    for state in &states {
        let scan = crate::prpass::scan_events(state, &court.bots, &[]);
        fold.feed(state, scan.lost);
    }
    fold.set_cohort(states.len() as i64);
    fold
}

fn rebase_block(fold: &Rebase<'_>) -> Json {
    let lost = &fold.lost;
    let unapprovals = fold.unapprovals;
    let share_pure_rebase = if unapprovals != 0 {
        pyr(lost.get("pure_rebase").copied().unwrap_or(0) as f64 / unapprovals as f64, 2)
    } else {
        0.0
    };
    let mut out = jobject();
    out.set("n", Json::from(unapprovals))
        .set("prs", Json::from(fold.cohort))
        .set("prs_affected", Json::from(fold.prs.len() as i64))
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
        .set("share_pure_rebase", Json::from(share_pure_rebase));
    out
}

fn rebase_items(rows: &mut rowpipe::RowSet, fold: &Rebase<'_>) {
    for (seq, source) in fold.sources.iter().enumerate() {
        let pr = source.pr;
        let id = rowpipe::pr_label(pr);
        let row = rows::RebaseRow {
            kind: "pr",
            object_id: pr.object_id.clone(),
            repo: pr.repo.clone(),
            number: pr.pr_id,
            id: id.clone(),
            tickets: pr.ticket_keys.clone(),
            state: rows::pr_state(pr),
            unapprovals: source.unapprovals,
            lost: source.lost.clone(),
            lost_on_pure_rebase: source.lost_on_pure_rebase,
            affected: true,
        };
        rowpipe::feed_pr(
            rows,
            &id,
            0.0,
            source.unapprovals as f64,
            true,
            rowpipe::Order::Drill,
            0.0,
            rows::RowBody::Rebase(row),
            seq as u64,
        );
    }
}

pub fn rebase_waste(court: &Court, window: (i64, i64)) -> Json {
    let fold = fold_rebase_waste(court, window);
    let mut out = rebase_block(&fold);
    let mut rows = rowpipe::RowSet::collect();
    rebase_items(&mut rows, &fold);
    out.set("rows", rows.collected_json());
    out
}

pub(crate) fn rebase_waste_emit(
    fold: Rebase<'_>,
    cap: usize,
) -> (Json, rowpipe::RowSet) {
    let out = rebase_block(&fold);
    let mut rows = rowpipe::RowSet::new(cap);
    rebase_items(&mut rows, &fold);
    (out, rows)
}

// --------------------------------------------------------------------------- #
// conformance (analysis.rules:2279)
// --------------------------------------------------------------------------- #

/// One PR's conformance row source.
struct ConformSource<'a> {
    pr: &'a crate::model::Pr,
    merged: bool,
    approvals: i64,
    rounds: i64,
    unapproved: bool,
    over_max: bool,
}

pub(crate) struct Conform<'a> {
    merged: i64,
    without_approval: Vec<String>,
    over_rounds: Vec<(String, i64)>,
    cohort: i64,
    sources: Vec<ConformSource<'a>>,
}

impl<'a> Conform<'a> {
    pub(crate) fn new() -> Conform<'a> {
        Conform {
            merged: 0,
            without_approval: Vec::new(),
            over_rounds: Vec::new(),
            cohort: 0,
            sources: Vec::new(),
        }
    }

    pub(crate) fn set_cohort(&mut self, cohort: i64) {
        self.cohort = cohort;
    }

    pub(crate) fn feed(&mut self, state: &'a crate::model::PrState, facts: &PrFacts) {
        let approvals = facts.approvals;
        let rounds = facts.rounds;
        let unapproved = state.pr.state == "merged" && approvals == 0;
        if state.pr.state == "merged" {
            self.merged += 1;
            if unapproved {
                self.without_approval.push(state.pr.object_id.clone());
            }
        }
        if rounds > MAX_REVIEW_ROUNDS {
            self.over_rounds
                .push((state.pr.object_id.clone(), rounds));
        }
        if unapproved || rounds > MAX_REVIEW_ROUNDS {
            self.sources.push(ConformSource {
                pr: &state.pr,
                merged: state.pr.state == "merged",
                approvals,
                rounds,
                unapproved,
                over_max: rounds > MAX_REVIEW_ROUNDS,
            });
        }
    }
}

fn fold_conformance<'a>(
    court: &'a Court,
    sub: &Substrate,
    calendar: Option<&Calendar>,
    window: (i64, i64),
) -> Conform<'a> {
    let all_facts = sub.facts_for(court, calendar);
    let states = metrics::cohort(court, window);
    let mut fold = Conform::new();
    for state in &states {
        if let Some(facts) = all_facts.get(state.pr.object_id.as_str()) {
            fold.feed(state, facts);
        }
    }
    fold.set_cohort(states.len() as i64);
    fold
}

fn conform_block(fold: &Conform<'_>) -> Json {
    let mut without_approval = fold.without_approval.clone();
    let excess: i64 = fold
        .over_rounds
        .iter()
        .map(|(_object, rounds)| rounds - MAX_REVIEW_ROUNDS)
        .sum();
    without_approval.sort();
    let mut out = jobject();
    out.set("n", Json::from(fold.cohort))
        .set("merged", Json::from(fold.merged))
        .set(
            "merged_without_approval",
            Json::from(without_approval.len() as i64),
        )
        .set("prs_over_max_rounds", Json::from(fold.over_rounds.len() as i64))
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
        );
    out
}

fn conform_items(rows: &mut rowpipe::RowSet, fold: &Conform<'_>) {
    for (seq, source) in fold.sources.iter().enumerate() {
        let pr = source.pr;
        let id = rowpipe::pr_label(pr);
        let row = rows::ConformanceRow {
            kind: "pr",
            object_id: pr.object_id.clone(),
            repo: pr.repo.clone(),
            number: pr.pr_id,
            id: id.clone(),
            tickets: pr.ticket_keys.clone(),
            state: rows::pr_state(pr),
            merged: source.merged,
            approvals: source.approvals,
            rounds: source.rounds,
            merged_without_approval: source.unapproved,
            over_max_rounds: source.over_max,
            affected: true,
        };
        rowpipe::feed_pr(
            rows,
            &id,
            0.0,
            source.rounds as f64,
            true,
            rowpipe::Order::Drill,
            0.0,
            rows::RowBody::Conformance(row),
            seq as u64,
        );
    }
}

pub fn conformance(court: &Court, sub: &Substrate, calendar: Option<&Calendar>, window: (i64, i64)) -> Json {
    let fold = fold_conformance(court, sub, calendar, window);
    let mut out = conform_block(&fold);
    let mut rows = rowpipe::RowSet::collect();
    conform_items(&mut rows, &fold);
    out.set("rows", rows.collected_json());
    out
}

pub(crate) fn conformance_emit(
    fold: Conform<'_>,
    cap: usize,
) -> (Json, rowpipe::RowSet) {
    let out = conform_block(&fold);
    let mut rows = rowpipe::RowSet::new(cap);
    conform_items(&mut rows, &fold);
    (out, rows)
}

// --------------------------------------------------------------------------- #
// review_cost (analysis.rules:1088)
// --------------------------------------------------------------------------- #

/// Python's `max(1.0, _median(values) or DEFAULT_ROUND_HOURS)`: a 0.0
/// median is falsy in Python and falls back to the 24 h default, not to the
/// 1 h floor (`stats::median_rounded2(&values).unwrap_or(DEFAULT)` kept it).
fn round_hours_or_default(median: Option<f64>) -> f64 {
    median
        .filter(|value| *value != 0.0)
        .unwrap_or(DEFAULT_ROUND_HOURS)
        .max(1.0)
}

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
        let hours = round_hours_or_default(stats::median_rounded2(&per_round));
        let mut out = jobject();
        out.set("hours_per_round", Json::from(hours))
            .set("basis", jstr(ROUND_COST_BASIS))
            .set("n", Json::from(per_round.len() as i64));
        return out;
    }
    let (start, end) = window;
    let waits: Vec<f64> = court
        .ordered()
        .filter(|interval| interval.ball == "review")
        .filter(|interval| crate::substrate::overlaps(interval, (start, end)))
        .map(|interval| interval.hours())
        .collect();
    let hours = round_hours_or_default(stats::median_rounded2(&waits));
    let mut out = jobject();
    out.set("hours_per_round", Json::from(hours))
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

/// One PR's cycle-time row source.
struct CycleSource<'a> {
    pr: &'a crate::model::Pr,
    hours: f64,
    censored: bool,
    declined: bool,
    merged: bool,
    over: bool,
}

pub(crate) struct Cycle<'a> {
    samples: Vec<f64>,
    open_ages: Vec<f64>,
    declined: i64,
    cohort: i64,
    sources: Vec<CycleSource<'a>>,
}

impl<'a> Cycle<'a> {
    pub(crate) fn new() -> Cycle<'a> {
        Cycle {
            samples: Vec::new(),
            open_ages: Vec::new(),
            declined: 0,
            cohort: 0,
            sources: Vec::new(),
        }
    }

    pub(crate) fn set_cohort(&mut self, cohort: i64) {
        self.cohort = cohort;
    }

    pub(crate) fn feed(&mut self, state: &'a crate::model::PrState, facts: &PrFacts) {
        let pr = &state.pr;
        if pr.closed_ts.is_none() {
            let hours = facts.age_hours.unwrap_or(0.0);
            self.open_ages.push(hours);
            self.sources.push(CycleSource {
                pr,
                hours,
                censored: true,
                declined: false,
                merged: false,
                over: hours > TARGET_CYCLE_HOURS,
            });
            return;
        }
        let hours = match facts.closed_hours {
            Some(hours) => hours,
            None => return,
        };
        if pr.state != "merged" {
            self.declined += 1;
            self.sources.push(CycleSource {
                pr,
                hours,
                censored: true,
                declined: true,
                merged: false,
                over: false,
            });
            return;
        }
        self.samples.push(hours);
        self.sources.push(CycleSource {
            pr,
            hours,
            censored: false,
            declined: false,
            merged: true,
            over: hours > TARGET_CYCLE_HOURS,
        });
    }
}

fn fold_cycle_time<'a>(
    court: &'a Court,
    sub: &Substrate,
    calendar: Option<&Calendar>,
    window: (i64, i64),
) -> Cycle<'a> {
    let all_facts = sub.facts_for(court, calendar);
    let states = metrics::cohort(court, window);
    let mut fold = Cycle::new();
    for state in &states {
        if let Some(facts) = all_facts.get(state.pr.object_id.as_str()) {
            fold.feed(state, facts);
        }
    }
    fold.set_cohort(states.len() as i64);
    fold
}

/// analysis.rules.cycle_time's two trend columns, one fold per bucket: the
/// median, the p85 and the cohort size (`n`), without the block, the drill rows
/// or the Kaplan–Meier fit the payload does not read.
pub(crate) fn cycle_summary(
    court: &Court,
    sub: &Substrate,
    calendar: Option<&Calendar>,
    window: (i64, i64),
) -> (Option<f64>, Option<f64>, i64) {
    let fold = fold_cycle_time(court, sub, calendar, window);
    (
        stats::median_rounded2(&fold.samples),
        stats::percentile_ceil(&fold.samples, 0.85),
        fold.samples.len() as i64,
    )
}

fn cycle_block(court: &Court, sub: &Substrate, calendar: Option<&Calendar>, fold: &Cycle<'_>) -> Json {
    let samples = &fold.samples;
    let open_ages = &fold.open_ages;
    let fit = sub.survival(court, calendar);
    let mut censored = jobject();
    censored
        .set("open", Json::from(open_ages.len() as i64))
        .set("declined", Json::from(fold.declined))
        .set(
            "open_median_age_hours",
            jopt_float(stats::median_rounded2(open_ages)),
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
        .set("median_hours", jopt_float(stats::median_rounded2(samples)))
        .set(
            "p85_hours",
            jopt_float(stats::percentile_ceil(samples, 0.85)),
        )
        .set("p90_hours", jopt_float(stats::p90_ceil(samples)))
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
        .set("cohort", Json::from(fold.cohort))
        .set("censored", censored)
        .set(
            "survival_median_hours",
            fit.get("median_hours").cloned().unwrap_or(Json::Null),
        )
        .set("survival_estimator", jstr("Kaplan–Meier"));
    out
}

fn cycle_items(rows: &mut rowpipe::RowSet, fold: &Cycle<'_>) {
    for (seq, source) in fold.sources.iter().enumerate() {
        let pr = source.pr;
        let id = rowpipe::pr_label(pr);
        let row = rows::CycleRow {
            kind: "pr",
            object_id: pr.object_id.clone(),
            repo: pr.repo.clone(),
            number: pr.pr_id,
            id: id.clone(),
            tickets: pr.ticket_keys.clone(),
            state: rows::pr_state(pr),
            hours: source.hours,
            censored: source.censored,
            declined: source.declined,
            merged: source.merged,
            over_target: source.over,
            affected: source.over,
        };
        rowpipe::feed_pr(
            rows,
            &id,
            source.hours,
            source.hours,
            source.over,
            rowpipe::Order::Drill,
            0.0,
            rows::RowBody::Cycle(row),
            seq as u64,
        );
    }
}

pub fn cycle_time(court: &Court, sub: &Substrate, calendar: Option<&Calendar>, window: (i64, i64)) -> Json {
    let fold = fold_cycle_time(court, sub, calendar, window);
    let mut out = cycle_block(court, sub, calendar, &fold);
    let mut rows = rowpipe::RowSet::collect();
    cycle_items(&mut rows, &fold);
    out.set("rows", rows.collected_json());
    out
}

pub(crate) fn cycle_time_emit(
    court: &Court,
    sub: &Substrate,
    calendar: Option<&Calendar>,
    fold: Cycle<'_>,
    cap: usize,
) -> (Json, rowpipe::RowSet) {
    let out = cycle_block(court, sub, calendar, &fold);
    let mut rows = rowpipe::RowSet::new(cap);
    cycle_items(&mut rows, &fold);
    (out, rows)
}

// --------------------------------------------------------------------------- #
// pr_size (analysis.rules:2318)
// --------------------------------------------------------------------------- #

#[derive(Clone, Debug, Default)]
pub struct SizeInfo {
    pub diff_size: Option<i64>,
    /// The two halves the diff size is built from, for the ticket layer's
    /// `analysis.rules.load_pr_sizes` shape (the metrics read `diff_size`).
    pub lines_added: Option<i64>,
    pub lines_removed: Option<i64>,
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
    let query = db.query(
        "select object_id, cast(attributes as varchar) from objects \
         where object_type = 'PR' order by object_id",
        &[Col::Text, Col::Text],
    )?;
    for row in query {
        let object_id = row[0].text();
        let attributes: Value = serde_json::from_str(&row[1].text()).unwrap_or(Value::Null);
        let size = diff_size(&attributes);
        if size.is_none() && attributes.get("lines_added").is_none() {
            continue;
        }
        out.insert(object_id, SizeInfo {
            diff_size: size,
            lines_added: attributes.get("lines_added").and_then(|value| value.as_i64()),
            lines_removed: attributes.get("lines_removed").and_then(|value| value.as_i64()),
        });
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

/// One PR's size row source.
struct SizeSource<'a> {
    pr: &'a crate::model::Pr,
    commits: i64,
    diff_size: Option<i64>,
    large: bool,
    first_review_hours: Option<f64>,
    rounds: i64,
}

pub(crate) struct Size<'a> {
    sources: Vec<SizeSource<'a>>,
    commit_cap: i64,
    line_cap: i64,
    commits: Vec<f64>,
    diff_sizes: Vec<f64>,
    large: i64,
    small: i64,
    large_rounds: Vec<f64>,
    small_rounds: Vec<f64>,
    large_latency: Vec<f64>,
    small_latency: Vec<f64>,
    over_commits_cap: i64,
    over_lines_cap: i64,
}

impl<'a> Size<'a> {
    pub(crate) fn new(caps: (Option<i64>, Option<i64>)) -> Size<'a> {
        let (commit_cap, line_cap) = size_caps(caps.0, caps.1);
        Size {
            sources: Vec::new(),
            commit_cap,
            line_cap,
            commits: Vec::new(),
            diff_sizes: Vec::new(),
            large: 0,
            small: 0,
            large_rounds: Vec::new(),
            small_rounds: Vec::new(),
            large_latency: Vec::new(),
            small_latency: Vec::new(),
            over_commits_cap: 0,
            over_lines_cap: 0,
        }
    }

    pub(crate) fn feed(
        &mut self,
        state: &'a crate::model::PrState,
        facts: &PrFacts,
        sizes: &HashMap<String, SizeInfo>,
    ) {
        let pr = &state.pr;
        let info = sizes.get(&pr.object_id);
        let size = info.and_then(|info| info.diff_size);
        let commits = state.commits.len() as i64;
        let is_large =
            commits > self.commit_cap || matches!(size, Some(size) if size > self.line_cap);
        self.commits.push(commits as f64);
        if let Some(size) = size {
            self.diff_sizes.push(size as f64);
        }
        if commits > self.commit_cap {
            self.over_commits_cap += 1;
        }
        if matches!(size, Some(size) if size > self.line_cap) {
            self.over_lines_cap += 1;
        }
        if is_large {
            self.large += 1;
            self.large_rounds.push(facts.rounds as f64);
            if let Some(hours) = facts.first_review_hours {
                self.large_latency.push(hours);
            }
        } else {
            self.small += 1;
            self.small_rounds.push(facts.rounds as f64);
            if let Some(hours) = facts.first_review_hours {
                self.small_latency.push(hours);
            }
        }
        self.sources.push(SizeSource {
            pr,
            commits,
            diff_size: size,
            large: is_large,
            first_review_hours: facts.first_review_hours,
            rounds: facts.rounds,
        });
    }
}

fn fold_pr_size<'a>(
    court: &'a Court,
    sub: &Substrate,
    calendar: Option<&Calendar>,
    window: (i64, i64),
    sizes: &HashMap<String, SizeInfo>,
    caps: (Option<i64>, Option<i64>),
) -> Size<'a> {
    let all_facts = sub.facts_for(court, calendar);
    let mut fold = Size::new(caps);
    for state in metrics::cohort(court, window) {
        if let Some(facts) = all_facts.get(state.pr.object_id.as_str()) {
            fold.feed(state, facts, sizes);
        }
    }
    fold
}

fn pr_size_block(fold: &Size<'_>) -> Json {
    let commits = &fold.commits;
    let diff_sizes = &fold.diff_sizes;
    let mut commits_json = jobject();
    commits_json
        .set("median", jopt_float(stats::median_rounded2(commits)))
        .set("p90", jopt_float(stats::p90_ceil(commits)))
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
        .set("median", jopt_float(stats::median_rounded2(diff_sizes)))
        .set("p90", jopt_float(stats::p90_ceil(diff_sizes)))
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
    let mut chosen = jobject();
    chosen
        .set("commits", Json::from(fold.commit_cap))
        .set("lines", Json::from(fold.line_cap));
    let mut defaults = jobject();
    defaults
        .set("commits", Json::from(SIZE_COMMIT_CAP))
        .set("lines", Json::from(SIZE_LINE_CAP));
    let n = fold.sources.len() as i64;
    let mut out = jobject();
    out.set("n", Json::from(n))
        .set("commits", commits_json)
        .set("diff_size", diff_json)
        .set("commits_cap", Json::from(fold.commit_cap))
        .set("lines_cap", Json::from(fold.line_cap))
        .set("caps", chosen)
        .set("default_caps", defaults)
        .set("over_commits_cap", Json::from(fold.over_commits_cap))
        .set("over_lines_cap", Json::from(fold.over_lines_cap))
        .set("large_prs", Json::from(fold.large))
        .set("small_prs", Json::from(fold.small))
        .set(
            "large_share",
            Json::from(if n == 0 {
                0.0
            } else {
                pyr(fold.large as f64 / n as f64, 2)
            }),
        )
        .set(
            "large_median_first_review_hours",
            jopt_float(stats::median_rounded2(&fold.large_latency)),
        )
        .set(
            "small_median_first_review_hours",
            jopt_float(stats::median_rounded2(&fold.small_latency)),
        )
        .set(
            "large_median_rounds",
            jopt_float(stats::median_rounded2(&fold.large_rounds)),
        )
        .set(
            "small_median_rounds",
            jopt_float(stats::median_rounded2(&fold.small_rounds)),
        );
    out
}

fn pr_size_items(rows: &mut rowpipe::RowSet, fold: &Size<'_>) {
    for (seq, source) in fold.sources.iter().enumerate() {
        let pr = source.pr;
        let id = rowpipe::pr_label(pr);
        let row = rows::PrSizeRow {
            kind: "pr",
            object_id: pr.object_id.clone(),
            repo: pr.repo.clone(),
            number: pr.pr_id,
            id: id.clone(),
            tickets: pr.ticket_keys.clone(),
            state: rows::pr_state(pr),
            commits: source.commits,
            diff_size: source.diff_size,
            large: source.large,
            first_review_hours: source.first_review_hours,
            rounds: source.rounds,
            affected: source.large,
        };
        rowpipe::feed_pr(
            rows,
            &id,
            0.0,
            source.commits as f64,
            source.large,
            rowpipe::Order::Drill,
            0.0,
            rows::RowBody::PrSize(row),
            seq as u64,
        );
    }
}

pub fn pr_size(
    court: &Court,
    sub: &Substrate,
    calendar: Option<&Calendar>,
    window: (i64, i64),
    sizes: &HashMap<String, SizeInfo>,
    caps: (Option<i64>, Option<i64>),
) -> Json {
    let fold = fold_pr_size(court, sub, calendar, window, sizes, caps);
    let mut out = pr_size_block(&fold);
    let mut rows = rowpipe::RowSet::collect();
    pr_size_items(&mut rows, &fold);
    out.set("rows", rows.collected_json());
    out
}

pub(crate) fn pr_size_emit(
    fold: Size<'_>,
    cap: usize,
) -> (Json, rowpipe::RowSet) {
    let out = pr_size_block(&fold);
    let mut rows = rowpipe::RowSet::new(cap);
    pr_size_items(&mut rows, &fold);
    (out, rows)
}

// --------------------------------------------------------------------------- #
// comment_tax (analysis.rules:2163)
// --------------------------------------------------------------------------- #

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
    kinds_sorted.sort_by_key(|left| (-left.1, left.0.clone()));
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

/// The one row definition for comment_tax: a thread row per classified
/// thread, in the reference's insertion order.
fn comment_items(rows: &mut rowpipe::RowSet, fold: &CommentTax<'_>) {
    for (seq, source) in fold.sources.iter().enumerate() {
        let thread = source.thread;
        let id = format!(
            "{}#{}",
            thread.repo.rsplit('/').next().unwrap_or(&thread.repo),
            thread
                .pr_id
                .map(|number| number.to_string())
                .unwrap_or_default()
        );
        let tickets: Vec<String> = match source.pr {
            Some(pr) => pr.ticket_keys.clone(),
            None => Vec::new(),
        };
        let body = rows::CommentRow {
            kind: "thread",
            object_id: thread.object_id.clone(),
            repo: thread.repo.clone(),
            number: thread.pr_id,
            id: id.clone(),
            tickets,
            comment_type: source.comment_type.to_string(),
            outcome: source.outcome.to_string(),
            wasted: source.wasted,
            affected: source.wasted,
            created_at: thread
                .created_at
                .filter(|created| *created != 0)
                .map(metrics::iso),
        };
        let item = rowpipe::Row::new(
            rowpipe::RenderKey {
                affected: source.wasted,
                impact: if source.wasted { 1.0 } else { 0.0 },
            },
            rowpipe::DrillKey {
                hours: 0.0,
                affected: source.wasted,
                id: &id,
                person: "",
                seq: seq as u64,
            },
            rowpipe::Scope::Team,
            rowpipe::Order::Drill,
            0.0,
            &[],
            rows::RowBody::Comment(body),
        );
        rows.feed(item);
    }
}

pub fn comment_tax(
    court: &Court,
    threads: &[crate::threads::Thread],
    window: (i64, i64),
) -> Json {
    let fold = fold_comment_tax(court, threads, window);
    let mut out = comment_block(&fold);
    let mut rows = rowpipe::RowSet::collect();
    comment_items(&mut rows, &fold);
    out.set("rows", rows.collected_json());
    out
}

/// The push producer: the same fold and block numbers, one typed item per
/// classified thread fed into the sinks. `seq` is the thread's position in
/// the reference's row list, the final tiebreak for the many rows that share
/// `id` (the PR's label) and have no `person`.
pub fn comment_tax_streamed(
    court: &Court,
    threads: &[crate::threads::Thread],
    window: (i64, i64),
    cap: usize,
) -> (Json, rowpipe::RowSet) {
    let fold = fold_comment_tax(court, threads, window);
    let out = comment_block(&fold);
    let mut rows = rowpipe::RowSet::new(cap);
    comment_items(&mut rows, &fold);
    (out, rows)
}


// --------------------------------------------------------------------------- #
// pr_size_distribution (analysis.rules.pr_size_distribution)
// --------------------------------------------------------------------------- #

const SIZE_HISTOGRAM_BUCKETS: usize = 18;
const SIZE_HISTOGRAM_NICE: [i64; 16] = [
    1, 2, 5, 10, 20, 25, 50, 100, 200, 250, 500, 1_000, 2_000, 2_500,
    5_000, 10_000,
];

fn histogram_edges(values: &[i64], cap: i64, buckets: usize) -> Vec<i64> {
    let mut top = cap.max(1);
    for value in values {
        if *value > top {
            top = *value;
        }
    }
    let step = if top <= buckets as i64 {
        1
    } else {
        let raw = top as f64 / buckets as f64;
        SIZE_HISTOGRAM_NICE
            .iter()
            .copied()
            .find(|size| *size as f64 >= raw)
            .unwrap_or(*SIZE_HISTOGRAM_NICE.last().unwrap())
    };
    let mut edges: Vec<i64> = (0..=top + step).step_by(step as usize).collect();
    if cap >= 0 && cap <= *edges.last().unwrap() && !edges.contains(&cap) {
        edges.push(cap);
        edges.sort_unstable();
        edges.dedup();
    }
    if edges.len() < 2 {
        edges = vec![0, 1];
    }
    edges
}

fn histogram(values: &[i64], edges: &[i64]) -> Vec<i64> {
    let mut counts: Vec<i64> = vec![0; edges.len().saturating_sub(1)];
    if counts.is_empty() {
        return counts;
    }
    for value in values {
        let mut placed = false;
        for index in 0..edges.len() - 1 {
            if edges[index] <= *value && *value < edges[index + 1] {
                counts[index] += 1;
                placed = true;
                break;
            }
        }
        if !placed && *value >= *edges.last().unwrap() {
            let last = counts.len() - 1;
            counts[last] += 1;
        }
    }
    counts
}

/// analysis.rules.pr_size_distribution: the two size distributions behind the
/// caps (prd/39), one row per PR and the size/cycle correlations over merged
/// PRs.
pub fn pr_size_distribution(
    court: &Court,
    calendar: Option<&Calendar>,
    window: (i64, i64),
    sizes: &HashMap<String, SizeInfo>,
    caps: (Option<i64>, Option<i64>),
) -> Json {
    let chosen = size_caps(caps.0, caps.1);
    let mut rows: Vec<Json> = Vec::new();
    let mut commit_values: Vec<i64> = Vec::new();
    let mut line_values: Vec<i64> = Vec::new();
    let states = metrics::cohort(court, window);
    for state in &states {
        let pr = &state.pr;
        let info = sizes.get(&pr.object_id);
        let diff_size = info.and_then(|info| info.diff_size);
        let commits = state.commits.len() as i64;
        let (pushes, unapprovals) = crate::load::review_round_events(state, &court.bots);
        let rounds = (pushes.len() + unapprovals.len()) as i64;
        let closed = pr.closed_ts.is_some();
        let end = pr.closed_ts.unwrap_or(court.snapshot);
        let cycle = if end > pr.created_ts {
            Some(pyr(raw_hours(calendar, Some(pr.actor.as_str()), pr.created_ts, end), 2))
        } else {
            None
        };
        let short = pr.repo.rsplit('/').next().unwrap_or(&pr.repo);
        let mut row = jobject();
        row.set("kind", jstr("pr"))
            .set("object_id", jstr(&pr.object_id))
            .set("id", jstr(format!("{short}#{}", pr.pr_id)))
            .set("repo", jstr(&pr.repo))
            .set("number", Json::from(pr.pr_id))
            .set(
                "tickets",
                Json::Array(pr.ticket_keys.iter().cloned().map(Json::from).collect()),
            )
            .set(
                "state",
                jstr(if closed { &pr.state } else { "open" }),
            )
            .set("commits", Json::from(commits))
            .set("diff_size", jopt_int(diff_size))
            .set("rounds", Json::from(rounds))
            .set("cycle_hours", jopt_float(cycle))
            .set("censored", Json::from(!closed));
        commit_values.push(commits);
        if let Some(lines) = diff_size {
            line_values.push(lines);
        }
        rows.push(row);
    }
    rows.sort_by(|left, right| {
        let key = |row: &Json| match row.get("object_id") {
            Some(Json::String(value)) => value.clone(),
            _ => String::new(),
        };
        key(left).cmp(&key(right))
    });
    let commit_edges = histogram_edges(&commit_values, chosen.0, SIZE_HISTOGRAM_BUCKETS);
    let line_edges = histogram_edges(&line_values, chosen.1, SIZE_HISTOGRAM_BUCKETS);
    let commit_counts = histogram(&commit_values, &commit_edges);
    let line_counts = histogram(&line_values, &line_edges);
    let mut commit_sorted = commit_values.clone();
    commit_sorted.sort_unstable();
    let mut line_sorted = line_values.clone();
    line_sorted.sort_unstable();

    let closed_rows: Vec<(i64, Option<i64>, i64, Option<f64>)> = rows
        .iter()
        .filter(|row| {
            row.get("state").and_then(Json::as_str) == Some("merged")
                && !matches!(row.get("cycle_hours"), Some(Json::Null) | None)
        })
        .map(|row| {
            (
                row.get("commits").and_then(Json::as_i64).unwrap_or(0),
                row.get("diff_size").and_then(Json::as_i64),
                row.get("rounds").and_then(Json::as_i64).unwrap_or(0),
                row.get("cycle_hours").and_then(Json::as_f64),
            )
        })
        .collect();
    let correlations = {
        let commit_pairs: Vec<f64> = closed_rows
            .iter()
            .filter(|(_c, _l, _r, cycle)| cycle.is_some())
            .map(|(commits, _l, _r, _cycle)| *commits as f64)
            .collect();
        let line_pairs: Vec<(f64, f64)> = closed_rows
            .iter()
            .filter_map(|(_c, lines, _r, cycle)| match (lines, cycle) {
                (Some(lines), Some(cycle)) => Some((*lines as f64, *cycle)),
                _ => None,
            })
            .collect();
        let round_pairs: Vec<f64> = closed_rows
            .iter()
            .filter(|(_c, _l, _r, cycle)| cycle.is_some())
            .map(|(_c, _l, rounds, _cycle)| *rounds as f64)
            .collect();
        // The cycles list is in the same filtered row order for all three.
        let all_cycles: Vec<f64> = closed_rows
            .iter()
            .filter_map(|(_c, _l, _r, cycle)| *cycle)
            .collect();
        let mut out = jobject();
        out.set("n", Json::from(closed_rows.len() as i64))
            .set(
                "commits",
                jopt_float(facts::pearson(&commit_pairs, &all_cycles)),
            )
            .set(
                "lines",
                jopt_float(facts::pearson(
                    &line_pairs.iter().map(|(x, _)| *x).collect::<Vec<_>>(),
                    &line_pairs.iter().map(|(_, y)| *y).collect::<Vec<_>>(),
                )),
            )
            .set("rounds", jopt_float(facts::pearson(&round_pairs, &all_cycles)))
            .set(
                "basis",
                jstr("Pearson r over MERGED PRs with a measured created → merged cycle \
(open PRs are censored and declined PRs are not delivered work); \
rounds = the review rounds a push or a withdrawn approval starts. \
A weak r means size is \
not the lever, even when the size rule fires."),
            );
        out
    };

    let large_ids: BTreeSet<String> = rows
        .iter()
        .filter(|row| {
            let commits = row.get("commits").and_then(Json::as_i64).unwrap_or(0);
            let lines = row.get("diff_size").and_then(Json::as_i64);
            commits > chosen.0
                || lines.map(|value| value > chosen.1).unwrap_or(false)
        })
        .filter_map(|row| match row.get("object_id") {
            Some(Json::String(value)) => Some(value.clone()),
            _ => None,
        })
        .collect();
    for row in rows.iter_mut() {
        let id = match row.get("object_id") {
            Some(Json::String(value)) => value.clone(),
            _ => String::new(),
        };
        row.set("large", Json::from(large_ids.contains(&id)));
    }
    let over_commits = rows
        .iter()
        .filter(|row| {
            row.get("commits").and_then(Json::as_i64).unwrap_or(0) > chosen.0
        })
        .count() as i64;
    let over_lines = rows
        .iter()
        .filter(|row| {
            row.get("diff_size")
                .and_then(Json::as_i64)
                .map(|value| value > chosen.1)
                .unwrap_or(false)
        })
        .count() as i64;
    let n = rows.len() as i64;
    let large = large_ids.len() as i64;

    let mut commit_block = jobject();
    commit_block
        .set(
            "edges",
            Json::Array(commit_edges.iter().map(|v| Json::from(*v)).collect()),
        )
        .set(
            "counts",
            Json::Array(commit_counts.iter().map(|v| Json::from(*v)).collect()),
        )
        .set("max", Json::from(commit_sorted.last().copied().unwrap_or(0)))
        .set(
            "values",
            Json::Array(commit_sorted.iter().map(|v| Json::from(*v)).collect()),
        );
    let mut lines_block = jobject();
    lines_block
        .set(
            "edges",
            Json::Array(line_edges.iter().map(|v| Json::from(*v)).collect()),
        )
        .set(
            "counts",
            Json::Array(line_counts.iter().map(|v| Json::from(*v)).collect()),
        )
        .set("max", Json::from(line_sorted.last().copied().unwrap_or(0)))
        .set(
            "values",
            Json::Array(line_sorted.iter().map(|v| Json::from(*v)).collect()),
        )
        .set("available", Json::from(!line_values.is_empty()))
        .set("n", Json::from(line_values.len() as i64));

    let mut caps = jobject();
    caps.set("commits", Json::from(chosen.0))
        .set("lines", Json::from(chosen.1));
    let mut defaults = jobject();
    defaults
        .set("commits", Json::from(SIZE_COMMIT_CAP))
        .set("lines", Json::from(SIZE_LINE_CAP));
    let mut out = jobject();
    out.set("n", Json::from(n))
        .set("caps", caps)
        .set("defaults", defaults)
        .set("commits", commit_block)
        .set("lines", lines_block)
        .set("large_prs", Json::from(large))
        .set("small_prs", Json::from(n - large))
        .set(
            "large_share",
            Json::from(if n > 0 { pyr(large as f64 / n as f64, 2) } else { 0.0 }),
        )
        .set("over_commits_cap", Json::from(over_commits))
        .set("over_lines_cap", Json::from(over_lines))
        .set("correlations", correlations)
        .set("rows", Json::Array(rows))
        .set(
            "definition",
            jstr("large = commits > commit cap OR changed lines > line cap"),
        )
        .set(
            "note",
            jstr("changed lines come from the PR object's lines_added + lines_removed \
(or diff_size); a store ingested before the diff-size capture reports \
lines.available: false and calibrates on commits alone"),
        );
    out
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

    /// Python's `_median(...) or DEFAULT_ROUND_HOURS` treats a 0.0 median as
    /// absent. A repo-scoped 28-day window on the large fixture has review
    /// intervals whose median is exactly 0.0: the reference says 24 h and the
    /// engine used to say 1 h (the `.max(1.0)` floor), diverging the whole
    /// suggestions tree.
    #[test]
    fn pr_size_distribution_counts_large_prs_and_buckets() {
        use crate::model::{Court, Pr, PrState};
        let mut court = Court {
            snapshot: 1_000_000_000,
            ..Court::default()
        };
        let make = |id: &str, number: i64, state: &str, closed: Option<i64>, commits: usize| {
            PrState {
                pr: Pr {
                    object_id: format!("PR:demo/widget#{id}"),
                    repo: String::from("demo/widget"),
                    pr_id: number,
                    ticket_keys: vec![String::from("DEMO-1")],
                    actor: String::from("AaAa"),
                    state: state.to_string(),
                    created_ts: 1,
                    closed_ts: closed,
                    source_ref: None,
                    target_ref: None,
                    lines_added: None,
                    lines_removed: None,
                },
                events: Vec::new(),
                commits: vec![1; commits],
                interval_start: 0,
                interval_len: 0,
            }
        };
        court.prs = vec![
            make("2", 2, "open", None, 2),
            make("1", 1, "merged", Some(500_000_000), 12),
        ];
        let mut sizes = HashMap::new();
        sizes.insert(
            String::from("PR:demo/widget#1"),
            SizeInfo {
                diff_size: Some(15),
                lines_added: Some(15),
                lines_removed: Some(0),
            },
        );
        let out = pr_size_distribution(
            &court, None, (0, 1_000_000_000), &sizes, (None, None),
        );
        assert_eq!(get_int(&out, "n"), Some(2));
        assert_eq!(get_int(&out, "large_prs"), Some(1));
        assert_eq!(get_int(&out, "over_commits_cap"), Some(1));
        assert_eq!(get_int(&out, "over_lines_cap"), Some(0));
        let commits = at(&out, "commits");
        assert_eq!(
            at(commits, "values").as_array().map(|v| v.len()),
            Some(2)
        );
        assert_eq!(get_int(commits, "max"), Some(12));
        let lines = at(&out, "lines");
        assert_eq!(lines.get("available").and_then(Json::as_bool), Some(true));
        assert_eq!(get_int(lines, "n"), Some(1));
        let rows = at(&out, "rows").as_array().unwrap();
        assert_eq!(get_text(&rows[0], "id"), Some("widget#1"));
        assert_eq!(rows[0].get("large").and_then(Json::as_bool), Some(true));
        assert_eq!(rows[1].get("large").and_then(Json::as_bool), Some(false));
        assert_eq!(get_int(at(&out, "correlations"), "n"), Some(1));
    }

    #[test]
    fn histogram_edges_include_the_cap_and_count_the_last_bucket() {
        let edges = histogram_edges(&[1, 20, 30], 10, 18);
        assert_eq!(edges.first(), Some(&0));
        assert_eq!(edges.last(), Some(&32));
        assert!(edges.contains(&10));
        let edges = histogram_edges(&[1, 2], 10, 18);
        assert_eq!(edges, (0..=11).collect::<Vec<i64>>());
        let counts = histogram(&[0, 1, 10, 11], &edges);
        assert_eq!(counts.iter().sum::<i64>(), 4);
        assert_eq!(counts[0], 1);
        assert_eq!(counts[10], 2);
    }

    #[test]
    fn a_zero_review_cost_median_is_python_falsy() {
        assert_eq!(round_hours_or_default(Some(0.0)), DEFAULT_ROUND_HOURS);
        assert_eq!(round_hours_or_default(None), DEFAULT_ROUND_HOURS);
        assert_eq!(round_hours_or_default(Some(3.25)), 3.25);
        assert_eq!(round_hours_or_default(Some(0.4)), 1.0);
    }
}
