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

fn rework_rows(fold: &Rework<'_>) -> Json {
    let mut rows: Vec<Vec<(String, Json)>> = Vec::new();
    for source in &fold.sources {
        let mut row = pr_row(source.pr);
        row.push((String::from("rounds"), Json::from(source.rounds)));
        row.push((String::from("pushes"), Json::from(source.pushes)));
        row.push((String::from("unapprovals"), Json::from(source.unapprovals)));
        row.push((
            String::from("push_classes"),
            Json::Array(source.classes.iter().cloned().map(Json::from).collect()),
        ));
        row.push((
            String::from("over_max_rounds"),
            Json::from(source.over_max),
        ));
        row.push((String::from("affected"), Json::from(source.affected)));
        rows.push(row);
    }
    rows_json(drill_order(rows))
}

pub fn rework_loops(court: &Court, sub: &Substrate, calendar: Option<&Calendar>, window: (i64, i64)) -> Json {
    let fold = fold_rework_loops(court, sub, calendar, window);
    let mut out = rework_block(&fold);
    out.set("rows", rework_rows(&fold));
    out
}


pub(crate) fn rework_loops_emit(
    fold: Rework<'_>,
    cap: usize,
) -> (Json, rowpipe::RowSet) {
    let out = rework_block(&fold);
    let mut rows = rowpipe::RowSet::new(cap);
    let mut fields: Vec<(rowpipe::FieldId, rowpipe::Scalar<'_>)> = Vec::with_capacity(5);
    for (seq, source) in fold.sources.iter().enumerate() {
        let id = rowpipe::pr_label(source.pr);
        fields.clear();
        fields.push((
            rowpipe::FieldId::Rounds,
            rowpipe::Scalar::I64(source.rounds),
        ));
        fields.push((
            rowpipe::FieldId::Pushes,
            rowpipe::Scalar::I64(source.pushes),
        ));
        fields.push((
            rowpipe::FieldId::Unapprovals,
            rowpipe::Scalar::I64(source.unapprovals),
        ));
        fields.push((
            rowpipe::FieldId::PushClasses,
            rowpipe::Scalar::StrArray(&source.classes),
        ));
        fields.push((
            rowpipe::FieldId::OverMaxRounds,
            rowpipe::Scalar::Bool(source.over_max),
        ));
        rowpipe::feed_pr(
            &mut rows,
            source.pr,
            &id,
            0.0,
            source.rounds as f64,
            source.affected,
            rowpipe::Order::Drill,
            0.0,
            &fields,
            seq as u64,
        );
    }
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

fn rebase_rows(fold: &Rebase<'_>) -> Json {
    let mut rows: Vec<Vec<(String, Json)>> = Vec::new();
    for source in &fold.sources {
        let mut row = pr_row(source.pr);
        row.push((String::from("unapprovals"), Json::from(source.unapprovals)));
        row.push((String::from("lost"), source.lost.clone()));
        row.push((
            String::from("lost_on_pure_rebase"),
            Json::from(source.lost_on_pure_rebase),
        ));
        row.push((String::from("affected"), Json::from(true)));
        rows.push(row);
    }
    rows_json(drill_order(rows))
}

pub fn rebase_waste(court: &Court, window: (i64, i64)) -> Json {
    let fold = fold_rebase_waste(court, window);
    let mut out = rebase_block(&fold);
    out.set("rows", rebase_rows(&fold));
    out
}


pub(crate) fn rebase_waste_emit(
    fold: Rebase<'_>,
    cap: usize,
) -> (Json, rowpipe::RowSet) {
    let out = rebase_block(&fold);
    let mut rows = rowpipe::RowSet::new(cap);
    let mut fields: Vec<(rowpipe::FieldId, rowpipe::Scalar<'_>)> = Vec::with_capacity(3);
    for (seq, source) in fold.sources.iter().enumerate() {
        let id = rowpipe::pr_label(source.pr);
        fields.clear();
        fields.push((
            rowpipe::FieldId::Unapprovals,
            rowpipe::Scalar::I64(source.unapprovals),
        ));
        fields.push((
            rowpipe::FieldId::Lost,
            rowpipe::Scalar::Value(&source.lost),
        ));
        fields.push((
            rowpipe::FieldId::LostOnPureRebase,
            rowpipe::Scalar::I64(source.lost_on_pure_rebase),
        ));
        rowpipe::feed_pr(
            &mut rows,
            source.pr,
            &id,
            0.0,
            source.unapprovals as f64,
            true,
            rowpipe::Order::Drill,
            0.0,
            &fields,
            seq as u64,
        );
    }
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

fn conform_rows(fold: &Conform<'_>) -> Json {
    let mut rows: Vec<Vec<(String, Json)>> = Vec::new();
    for source in &fold.sources {
        let mut row = pr_row(source.pr);
        row.push((String::from("merged"), Json::from(source.merged)));
        row.push((String::from("approvals"), Json::from(source.approvals)));
        row.push((String::from("rounds"), Json::from(source.rounds)));
        row.push((
            String::from("merged_without_approval"),
            Json::from(source.unapproved),
        ));
        row.push((String::from("over_max_rounds"), Json::from(source.over_max)));
        row.push((String::from("affected"), Json::from(true)));
        rows.push(row);
    }
    rows_json(drill_order(rows))
}

pub fn conformance(court: &Court, sub: &Substrate, calendar: Option<&Calendar>, window: (i64, i64)) -> Json {
    let fold = fold_conformance(court, sub, calendar, window);
    let mut out = conform_block(&fold);
    out.set("rows", conform_rows(&fold));
    out
}


pub(crate) fn conformance_emit(
    fold: Conform<'_>,
    cap: usize,
) -> (Json, rowpipe::RowSet) {
    let out = conform_block(&fold);
    let mut rows = rowpipe::RowSet::new(cap);
    let mut fields: Vec<(rowpipe::FieldId, rowpipe::Scalar<'_>)> = Vec::with_capacity(5);
    for (seq, source) in fold.sources.iter().enumerate() {
        let id = rowpipe::pr_label(source.pr);
        fields.clear();
        fields.push((
            rowpipe::FieldId::Merged,
            rowpipe::Scalar::Bool(source.merged),
        ));
        fields.push((
            rowpipe::FieldId::Approvals,
            rowpipe::Scalar::I64(source.approvals),
        ));
        fields.push((
            rowpipe::FieldId::Rounds,
            rowpipe::Scalar::I64(source.rounds),
        ));
        fields.push((
            rowpipe::FieldId::MergedWithoutApproval,
            rowpipe::Scalar::Bool(source.unapproved),
        ));
        fields.push((
            rowpipe::FieldId::OverMaxRounds,
            rowpipe::Scalar::Bool(source.over_max),
        ));
        rowpipe::feed_pr(
            &mut rows,
            source.pr,
            &id,
            0.0,
            source.rounds as f64,
            true,
            rowpipe::Order::Drill,
            0.0,
            &fields,
            seq as u64,
        );
    }
    (out, rows)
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
        let median = stats::median_rounded2(&per_round).unwrap_or(DEFAULT_ROUND_HOURS);
        let mut out = jobject();
        out.set("hours_per_round", Json::from(median.max(1.0)))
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
    let median = stats::median_rounded2(&waits).unwrap_or(DEFAULT_ROUND_HOURS);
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

fn cycle_rows(fold: &Cycle<'_>) -> Json {
    let mut rows: Vec<Vec<(String, Json)>> = Vec::new();
    for source in &fold.sources {
        let mut row = pr_row(source.pr);
        row.push((String::from("hours"), Json::from(source.hours)));
        row.push((String::from("censored"), Json::from(source.censored)));
        row.push((String::from("declined"), Json::from(source.declined)));
        row.push((String::from("merged"), Json::from(source.merged)));
        row.push((String::from("over_target"), Json::from(source.over)));
        row.push((String::from("affected"), Json::from(source.over)));
        rows.push(row);
    }
    rows_json(drill_order(rows))
}

pub fn cycle_time(court: &Court, sub: &Substrate, calendar: Option<&Calendar>, window: (i64, i64)) -> Json {
    let fold = fold_cycle_time(court, sub, calendar, window);
    let mut out = cycle_block(court, sub, calendar, &fold);
    out.set("rows", cycle_rows(&fold));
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
    let mut fields: Vec<(rowpipe::FieldId, rowpipe::Scalar<'_>)> = Vec::with_capacity(6);
    for (seq, source) in fold.sources.iter().enumerate() {
        let id = rowpipe::pr_label(source.pr);
        fields.clear();
        fields.push((rowpipe::FieldId::Hours, rowpipe::Scalar::F64(source.hours)));
        fields.push((
            rowpipe::FieldId::Censored,
            rowpipe::Scalar::Bool(source.censored),
        ));
        fields.push((
            rowpipe::FieldId::Declined,
            rowpipe::Scalar::Bool(source.declined),
        ));
        fields.push((
            rowpipe::FieldId::Merged,
            rowpipe::Scalar::Bool(source.merged),
        ));
        fields.push((
            rowpipe::FieldId::OverTarget,
            rowpipe::Scalar::Bool(source.over),
        ));
        rowpipe::feed_pr(
            &mut rows,
            source.pr,
            &id,
            source.hours,
            source.hours,
            source.over,
            rowpipe::Order::Drill,
            0.0,
            &fields,
            seq as u64,
        );
    }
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

fn pr_size_rows(fold: &Size<'_>) -> Json {
    let mut rows: Vec<Vec<(String, Json)>> = Vec::new();
    for source in &fold.sources {
        let mut row = pr_row(source.pr);
        row.push((String::from("commits"), Json::from(source.commits)));
        row.push((String::from("diff_size"), jopt_int(source.diff_size)));
        row.push((String::from("large"), Json::from(source.large)));
        row.push((
            String::from("first_review_hours"),
            jopt_float(source.first_review_hours),
        ));
        row.push((String::from("rounds"), Json::from(source.rounds)));
        row.push((String::from("affected"), Json::from(source.large)));
        rows.push(row);
    }
    rows_json(drill_order(rows))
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
    out.set("rows", pr_size_rows(&fold));
    out
}


pub(crate) fn pr_size_emit(
    fold: Size<'_>,
    cap: usize,
) -> (Json, rowpipe::RowSet) {
    let out = pr_size_block(&fold);
    let mut rows = rowpipe::RowSet::new(cap);
    let mut fields: Vec<(rowpipe::FieldId, rowpipe::Scalar<'_>)> = Vec::with_capacity(5);
    for (seq, source) in fold.sources.iter().enumerate() {
        let id = rowpipe::pr_label(source.pr);
        fields.clear();
        fields.push((
            rowpipe::FieldId::Commits,
            rowpipe::Scalar::I64(source.commits),
        ));
        fields.push((
            rowpipe::FieldId::DiffSize,
            match source.diff_size {
                Some(size) => rowpipe::Scalar::I64(size),
                None => rowpipe::Scalar::Null,
            },
        ));
        fields.push((
            rowpipe::FieldId::Large,
            rowpipe::Scalar::Bool(source.large),
        ));
        fields.push((
            rowpipe::FieldId::FirstReviewHours,
            match source.first_review_hours {
                Some(hours) => rowpipe::Scalar::F64(hours),
                None => rowpipe::Scalar::Null,
            },
        ));
        fields.push((
            rowpipe::FieldId::Rounds,
            rowpipe::Scalar::I64(source.rounds),
        ));
        rowpipe::feed_pr(
            &mut rows,
            source.pr,
            &id,
            0.0,
            source.commits as f64,
            source.large,
            rowpipe::Order::Drill,
            0.0,
            &fields,
            seq as u64,
        );
    }
    (out, rows)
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
            order: rowpipe::Order::Drill,
            rank: 0.0,
            wire: &[],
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
