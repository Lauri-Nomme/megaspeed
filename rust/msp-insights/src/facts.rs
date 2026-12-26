//! The per-PR facts several rule blocks read (analysis/rules.py:_PrFacts).
//!
//! Five blocks used to rescan the same PR's events for the same things: the
//! first human review, the review rounds, the approval list, and the two spans
//! a PR's hours are priced on. One pass per PR answers all of them, and the
//! substrate holds the result for the request.

use std::collections::{BTreeMap, HashMap};

use crate::blocks::span_hours;
use crate::calendar::Calendar;
use crate::load;
use crate::metrics::{py_sum, pyr};
use crate::model::{Court, PrState};
use crate::stats;

#[derive(Clone, Debug, Default)]
pub struct PrFacts {
    /// Open -> first review, on the reviewer's calendar (None without a first).
    pub first_review_hours: Option<f64>,
    /// `push_class` of each round-counting push, in event order.
    pub push_classes: Vec<String>,
    pub unapprovals: i64,
    /// Every `pr_approved` event on the PR, approval count (conformance's sample).
    pub approvals: i64,
    pub rounds: i64,
    /// What `#pr_pushed + #pr_unapproved` would have over-counted.
    pub pre_first_review: i64,
    pub pure_rebase: i64,
    pub push_unapprovals: i64,
    pub closed_hours: Option<f64>,
    pub age_hours: Option<f64>,
}

/// analysis.rules._PrFacts, built eagerly for one PR.
pub fn facts_for(state: &PrState, court: &Court, calendar: Option<&Calendar>) -> PrFacts {
    let first = load::first_review(state, &court.bots);
    let (pushes, unapprovals) = load::review_round_events(state, &court.bots);
    let push_classes: Vec<String> = pushes
        .iter()
        .map(|event| push_class(event))
        .collect();
    let cutoff = first.map(|event| event.ts);
    let mut pre_first_review = 0i64;
    let mut pure_rebase = 0i64;
    let mut push_unapprovals = 0i64;
    for event in &state.events {
        if event.activity != "pr_pushed" && event.activity != "pr_unapproved" {
            continue;
        }
        let before = match cutoff {
            Some(cutoff) => event.ts < cutoff,
            None => true,
        };
        if before {
            pre_first_review += 1;
            continue;
        }
        if event.activity == "pr_pushed" {
            if event.attr_str("push_class") == Some("pure_rebase")
                && !event.attr_bool("approvals_lost")
            {
                pure_rebase += 1;
            }
        } else if event.attr_str("cause") == Some("push") {
            push_unapprovals += 1;
        }
    }
    let approvals = state
        .events
        .iter()
        .filter(|event| event.activity == "pr_approved")
        .count() as i64;
    let closed_hours = state
        .pr
        .closed_ts
        .map(|closed| span_hours(calendar, None, state.pr.created_ts, closed));
    let age_hours = match state.pr.closed_ts {
        Some(_closed) => None,
        None => Some(span_hours(
            calendar,
            None,
            state.pr.created_ts,
            court.snapshot,
        )),
    };
    let first_review_hours = first.map(|event| {
        span_hours(calendar, Some(event.actor), state.pr.created_ts, event.ts)
    });
    PrFacts {
        first_review_hours,
        push_classes,
        unapprovals: unapprovals.len() as i64,
        approvals,
        rounds: (pushes.len() + unapprovals.len()) as i64,
        pre_first_review,
        pure_rebase,
        push_unapprovals,
        closed_hours,
        age_hours,
    }
}

/// analysis.rules._push_class: the class of a push event, `other` when absent.
pub fn push_class(event: &crate::model::Event) -> String {
    event
        .attr_str("push_class")
        .map(|text| text.to_string())
        .unwrap_or_else(|| String::from("other"))
}

/// The facts for every PR on the court, keyed by object id.
pub fn build(court: &Court, calendar: Option<&Calendar>) -> HashMap<String, PrFacts> {
    court
        .prs
        .iter()
        .map(|state| {
            (
                state.pr.object_id.clone(),
                facts_for(state, court, calendar),
            )
        })
        .collect()
}

/// analysis.rules._pearson: Pearson correlation, or `None` without variance.
pub fn pearson(xs: &[f64], ys: &[f64]) -> Option<f64> {
    let n = xs.len().min(ys.len());
    if n < 3 {
        return None;
    }
    let x = &xs[..n];
    let y = &ys[..n];
    let mean_x = py_sum(x.iter().copied()) / n as f64;
    let mean_y = py_sum(y.iter().copied()) / n as f64;
    let cov = py_sum(
        x.iter()
            .zip(y.iter())
            .map(|(a, b)| (a - mean_x) * (b - mean_y)),
    );
    let var_x = py_sum(x.iter().map(|a| (a - mean_x) * (a - mean_x)));
    let var_y = py_sum(y.iter().map(|b| (b - mean_y) * (b - mean_y)));
    if var_x <= 0.0 || var_y <= 0.0 {
        return None;
    }
    Some(pyr(cov / (var_x * var_y).sqrt(), 3))
}

/// analysis.rules._slope: the marginal hours per extra round.
pub fn slope(pairs: &[(f64, f64)]) -> Option<f64> {
    if pairs.len() < 3 {
        return None;
    }
    let count = pairs.len() as f64;
    let mean_x = py_sum(pairs.iter().map(|(x, _y)| *x)) / count;
    let mean_y = py_sum(pairs.iter().map(|(_x, y)| *y)) / count;
    let variance = py_sum(pairs.iter().map(|(x, _y)| (x - mean_x) * (x - mean_x)));
    if variance <= 0.0 {
        return None;
    }
    let cov = py_sum(
        pairs
            .iter()
            .map(|(x, y)| (x - mean_x) * (y - mean_y)),
    );
    Some(pyr(cov / variance, 2))
}

/// analysis.rules._median over a map of samples, keyed by an integer bucket.
pub fn medians_by_rounds(
    by_rounds: &BTreeMap<i64, Vec<f64>>,
) -> Vec<(String, Option<f64>)> {
    by_rounds
        .iter()
        .map(|(rounds, values)| (rounds.to_string(), stats::median_rounded2(values)))
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    /// CPython's `_pearson` / `_slope` on the same six pairs.
    #[test]
    fn pearson_and_slope_match_the_reference() {
        let pairs: Vec<(f64, f64)> = vec![
            (1.0, 10.0),
            (2.0, 20.0),
            (2.0, 22.0),
            (3.0, 28.0),
            (4.0, 44.0),
            (4.0, 40.0),
        ];
        let xs: Vec<f64> = pairs.iter().map(|(x, _y)| *x).collect();
        let ys: Vec<f64> = pairs.iter().map(|(_x, y)| *y).collect();
        // The reference values, from analysis.rules._pearson / _slope.
        assert_eq!(pearson(&xs, &ys), Some(0.988));
        assert_eq!(slope(&pairs), Some(10.45));
    }

    /// Fewer than three points has no correlation to report.
    #[test]
    fn pearson_needs_three_points_and_variance() {
        assert_eq!(pearson(&[1.0, 2.0], &[2.0, 4.0]), None);
        assert_eq!(pearson(&[1.0, 1.0, 1.0], &[2.0, 4.0, 8.0]), None);
        assert_eq!(slope(&[(1.0, 1.0), (2.0, 2.0)]), None);
    }
}
