//! Flat column queries for the Python seam (docs/pyo3-seam.md).
//!
//! Nothing here is a new computation: the columns are the same court, the same
//! facts and the same per-PR scan the blocks read, shaped so a Python view can
//! aggregate them without crossing an object graph. The two queries are named
//! after what a view needs (PR cohort rows; interval rows), not after storage.

use crate::blocks;
use crate::calendar::Calendar;
use crate::facts;
use crate::metrics;
use crate::model::Court;
use crate::prpass;

/// The PR cohort as parallel columns, in `metrics::cohort` order.
pub struct PrColumns {
    pub object_id: Vec<String>,
    pub repo: Vec<String>,
    pub number: Vec<i64>,
    pub created: Vec<i64>,
    pub closed: Vec<Option<i64>>,
    pub state: Vec<String>,
    pub author: Vec<String>,
    pub commits: Vec<i64>,
    pub rounds: Vec<i64>,
    pub approvals: Vec<i64>,
    pub first_review_hours: Vec<Option<f64>>,
    pub closed_hours: Vec<Option<f64>>,
    pub age_hours: Vec<Option<f64>>,
    /// The flow metric's elapsed: the sum of the PR's interval hours, or the
    /// created → closed/snapshot span when the PR has no intervals.
    pub elapsed_hours: Vec<f64>,
    pub touches: Vec<i64>,
    pub credited_touches: Vec<i64>,
    pub touch_hours: Vec<f64>,
}

/// The disjoint union of a PR's active intervals, in start order.
fn active_spans(court: &Court, state: &crate::model::PrState) -> Vec<(i64, i64)> {
    let mut spans: Vec<(i64, i64)> = Vec::new();
    for interval in court.intervals_of(state) {
        if !blocks::ACTIVE_PHASES.contains(&interval.phase) {
            continue;
        }
        match spans.last_mut() {
            Some(last) if interval.start <= last.1 => {
                if interval.end > last.1 {
                    last.1 = interval.end;
                }
            }
            _ => spans.push((interval.start, interval.end)),
        }
    }
    spans
}

pub fn pr_columns(court: &Court, calendar: Option<&Calendar>, days: Option<f64>) -> PrColumns {
    let window = metrics::window_for(court, days, None);
    let all_facts = facts::build(court, calendar);
    let cohort = metrics::cohort(court, window);
    let mut out = PrColumns {
        object_id: Vec::with_capacity(cohort.len()),
        repo: Vec::with_capacity(cohort.len()),
        number: Vec::with_capacity(cohort.len()),
        created: Vec::with_capacity(cohort.len()),
        closed: Vec::with_capacity(cohort.len()),
        state: Vec::with_capacity(cohort.len()),
        author: Vec::with_capacity(cohort.len()),
        commits: Vec::with_capacity(cohort.len()),
        rounds: Vec::with_capacity(cohort.len()),
        approvals: Vec::with_capacity(cohort.len()),
        first_review_hours: Vec::with_capacity(cohort.len()),
        closed_hours: Vec::with_capacity(cohort.len()),
        age_hours: Vec::with_capacity(cohort.len()),
        elapsed_hours: Vec::with_capacity(cohort.len()),
        touches: Vec::with_capacity(cohort.len()),
        credited_touches: Vec::with_capacity(cohort.len()),
        touch_hours: Vec::with_capacity(cohort.len()),
    };
    for state in &cohort {
        let pr = &state.pr;
        let facts = all_facts.get(pr.object_id.as_str());
        let intervals = court.intervals_of(state);
        let elapsed = if intervals.is_empty() {
            blocks::span_hours(
                calendar,
                None,
                pr.created_ts,
                pr.closed_ts.unwrap_or(court.snapshot),
            )
        } else {
            metrics::py_sum(intervals.iter().map(|interval| interval.hours()))
        };
        let scan = prpass::scan_events(state, &court.bots, &active_spans(court, state));
        out.object_id.push(pr.object_id.clone());
        out.repo.push(pr.repo.clone());
        out.number.push(pr.pr_id);
        out.created.push(pr.created_ts);
        out.closed.push(pr.closed_ts);
        out.state.push(pr.state.clone());
        out.author.push(pr.actor.clone());
        out.commits.push(state.commits.len() as i64);
        out.rounds.push(facts.map(|facts| facts.rounds).unwrap_or(0));
        out.approvals.push(facts.map(|facts| facts.approvals).unwrap_or(0));
        out.first_review_hours
            .push(facts.and_then(|facts| facts.first_review_hours));
        out.closed_hours
            .push(facts.and_then(|facts| facts.closed_hours));
        out.age_hours.push(facts.and_then(|facts| facts.age_hours));
        out.elapsed_hours.push(elapsed);
        out.touches.push(scan.touches);
        out.credited_touches.push(scan.credited);
        out.touch_hours
            .push(scan.credited as f64 * blocks::TOUCH_HOURS);
    }
    out
}

/// The cohort PRs' intervals as parallel columns, grouped by PR (the order
/// inside a PR is the court's start order).
pub struct IntervalColumns {
    pub pr: Vec<i64>,
    pub start: Vec<i64>,
    pub end: Vec<i64>,
    pub phase: Vec<String>,
    pub ball: Vec<String>,
    pub holder: Vec<Option<String>>,
    pub hours: Vec<f64>,
    pub commits: Vec<i64>,
}

pub fn interval_columns(court: &Court, days: Option<f64>) -> IntervalColumns {
    let window = metrics::window_for(court, days, None);
    let cohort = metrics::cohort(court, window);
    let total: usize = cohort.iter().map(|state| state.interval_len as usize).sum();
    let mut out = IntervalColumns {
        pr: Vec::with_capacity(total),
        start: Vec::with_capacity(total),
        end: Vec::with_capacity(total),
        phase: Vec::with_capacity(total),
        ball: Vec::with_capacity(total),
        holder: Vec::with_capacity(total),
        hours: Vec::with_capacity(total),
        commits: Vec::with_capacity(total),
    };
    for (index, state) in cohort.iter().enumerate() {
        for interval in court.intervals_of(state) {
            out.pr.push(index as i64);
            out.start.push(interval.start);
            out.end.push(interval.end);
            out.phase.push(interval.phase.to_string());
            out.ball.push(interval.ball.to_string());
            out.holder
                .push(interval.ball_person.map(|person| person.to_string()));
            out.hours.push(interval.hours());
            out.commits.push(interval.commits);
        }
    }
    out
}

/// One of the already-ported metric blocks, for incremental porting.
pub fn metric_block(
    court: &Court,
    calendar: Option<&Calendar>,
    days: Option<f64>,
    name: &str,
) -> Result<crate::json::Json, String> {
    let window = metrics::window_for(court, days, None);
    let sub = crate::substrate::Substrate::build(court, window, None);
    match name {
        "flow_efficiency" => Ok(blocks::flow_efficiency(court, &sub, calendar, window)),
        "cycle_time" => Ok(crate::rules::cycle_time(court, &sub, calendar, window)),
        "rework_loops" => Ok(crate::rules::rework_loops(court, &sub, calendar, window)),
        "rebase_waste" => Ok(crate::rules::rebase_waste(court, window)),
        "conformance" => Ok(crate::rules::conformance(court, &sub, calendar, window)),
        "time_to_first_review" => Ok(blocks::time_to_first_review(court, calendar, window)),
        "survival" => Ok(crate::survival::time_to_merge(court, &sub, calendar)),
        other => Err(format!(
            "unknown metric {other:?}; the extension exposes flow_efficiency, cycle_time, \
             rework_loops, rebase_waste, conformance, time_to_first_review, survival"
        )),
    }
}
