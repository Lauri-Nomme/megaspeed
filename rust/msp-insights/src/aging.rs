//! analysis/aging.py, the part the rules read: the two self-calibrated
//! thresholds (`rule_thresholds`) and the cohorts behind them.
//!
//! The Aging page's own payload is not ported; this is the selection the stale
//! PR and sentinel-tail rules quote, so a rule and the tab cannot disagree
//! about a threshold.

use crate::calendar::Calendar;
use crate::cycle::raw_hours;
use crate::jira::JiraData;
use crate::json::*;
use crate::metrics::{self, pyr};
use crate::model::Court;
use crate::substrate::Substrate;

/// Below this many finished items a percentile is noise.
pub const MIN_N: i64 = 20;
/// The fixed fallbacks the rules keep when a cohort is too small.
pub const FIXED_STALE_HOURS: f64 = 5.0 * crate::model::BUSINESS_HOURS_PER_DAY;
pub const FIXED_SENTINEL_TAIL_HOURS: f64 = 24.0;
pub const FIXED_MODE_ENV: &str = "MEGASPEED_AGING_THRESHOLDS";

pub const BASIS_REVIEW: &str = "hours with the ball in review over merged PRs \
(phase review, role-level once, team calendar)";
pub const BASIS_STAGE: &str = "completed stories' hours in the same workflow stage \
(entered → left), assignee's calendar";
const REVIEW_TIME: &str = "review_time";
const STORY_CYCLE: &str = "story_cycle";

/// analysis.aging.thresholds_mode: `self` (default) or `fixed`.
pub fn thresholds_mode() -> String {
    let raw = std::env::var(FIXED_MODE_ENV)
        .unwrap_or_default()
        .trim()
        .to_lowercase();
    if matches!(raw.as_str(), "fixed" | "constant" | "constants" | "old") {
        String::from("fixed")
    } else {
        String::from("self")
    }
}

/// analysis.aging.percentile: nearest-rank on `round(q * (n - 1))`.
fn percentile(values: &[f64], q: f64) -> Option<f64> {
    if values.is_empty() {
        return None;
    }
    let mut ordered = values.to_vec();
    ordered.sort_by(|left, right| left.partial_cmp(right).unwrap_or(std::cmp::Ordering::Equal));
    let index = pyr(q * (ordered.len() - 1) as f64, 0) as i64;
    let index = index.clamp(0, ordered.len() as i64 - 1) as usize;
    Some(pyr(ordered[index], 2))
}

/// analysis.aging._entry: one threshold chip.
fn entry(id: &str, label: &str, values: &[f64], basis: &str, with_p75: bool) -> Json {
    let n = values.len() as i64;
    let available = n >= MIN_N;
    let pick = |q: f64| -> Json {
        if available {
            jopt_float(percentile(values, q))
        } else {
            Json::Null
        }
    };
    let mut out = jobject();
    out.set("p50", pick(0.50)).set("p85", pick(0.85)).set("p95", pick(0.95));
    if with_p75 {
        out.set("p75", pick(0.75));
    }
    out.set("id", jstr(id))
        .set("label", jstr(label))
        .set("unit", jstr("hours"))
        .set("n", Json::from(n))
        .set("min_n", Json::from(MIN_N))
        .set("available", Json::from(available))
        .set("source", jstr("self-calibrated"))
        .set("basis", jstr(basis))
        .set(
            "note",
            if available {
                Json::Null
            } else {
                jstr(format!(
                    "insufficient history: {n} finished item{} (needs {MIN_N}) — no \
                     percentile shown",
                    if n == 1 { "" } else { "s" }
                ))
            },
        );
    out
}

/// analysis.aging.review_hours: one merged PR's review wait.
fn review_hours(court: &Court, state: &crate::model::PrState) -> f64 {
    let mut total = 0.0;
    for interval in court.intervals_of(state) {
        if interval.ball != crate::model::REVIEW {
            continue;
        }
        if interval.phase == crate::model::REVIEW || !interval.measured() {
            total += interval.hours();
        }
    }
    pyr(total, 2)
}

/// analysis.aging.review_thresholds: the time-in-review cohort.
fn review_thresholds(court: &Court, window: (i64, i64)) -> Json {
    let mut values: Vec<f64> = Vec::new();
    for state in &court.prs {
        let pr = &state.pr;
        if pr.state != "merged" {
            continue;
        }
        let closed = match pr.closed_ts {
            Some(closed) => closed,
            None => continue,
        };
        if closed < window.0 || closed > window.1 {
            continue;
        }
        values.push(review_hours(court, state));
    }
    let mut block = entry(REVIEW_TIME, "Time in review", &values, BASIS_REVIEW, true);
    let p85 = percentile(&values, 0.85);
    block.set(
        "source_label",
        match p85 {
            Some(hours) => jstr(format!(
                "p85 of {} merged PR{} ({} h)",
                values.len(),
                if values.len() == 1 { "" } else { "s" },
                metrics::py_g(hours)
            )),
            None => jstr("no merged PRs, no p85"),
        },
    );
    block
}

/// analysis.jira.segment_hours for one key: the ordered pair prices the span,
/// and a raw inversion is an empty segment.
pub fn segment_hours(
    calendar: Option<&Calendar>,
    cycle: &crate::cycle::Cycle,
    key: &str,
) -> Option<f64> {
    let (left, right) = crate::cycle::bounds_for(key);
    let raw1 = cycle.get(left);
    let raw2 = cycle.get(right);
    let t1 = cycle.ordered_of(left).or(raw1)?;
    let t2 = cycle.ordered_of(right).or(raw2)?;
    if let (Some(raw1), Some(raw2)) = (raw1, raw2) {
        if raw2 < raw1 {
            return Some(0.0);
        }
    }
    Some(pyr(raw_hours(calendar, cycle.person.as_deref(), t1, t2), 2))
}

/// analysis.jira.segment_cohort, for the one segment the thresholds read.
///
/// The Python prices all eleven segments of every story and keeps the dict; the
/// only consumer of this cohort is `review_rounds`, so the fold prices that one
/// (11x fewer calendar calls, same samples and order).
fn review_segment_cohort(
    court: &Court,
    sub: &Substrate,
    calendar: Option<&Calendar>,
    data: &JiraData,
) -> Vec<f64> {
    let mut out: Vec<f64> = Vec::new();
    for story in &data.stories {
        let cycle = match sub.cycle(court, data, story) {
            Some(cycle) => cycle,
            None => continue,
        };
        let begin = cycle.get("created");
        let done = cycle.get("done");
        match (begin, done) {
            (Some(begin), Some(done)) if done > begin => {}
            _ => continue,
        }
        if let Some(hours) = segment_hours(calendar, cycle, "review_rounds") {
            out.push(hours);
        }
    }
    out
}

/// The `pick` closure of `rule_thresholds`.
fn pick(
    entry: &Json,
    fixed_hours: f64,
    fixed_label: &str,
    cohort_label: &str,
    mode: &str,
) -> Json {
    let n = entry.get("n").and_then(|value| value.as_i64()).unwrap_or(0);
    let available = entry
        .get("available")
        .and_then(|value| value.as_bool())
        .unwrap_or(false);
    let p85 = entry.get("p85").cloned().unwrap_or(Json::Null);
    let mut out = jobject();
    if mode == "fixed" {
        out.set("threshold_hours", Json::from(fixed_hours))
            .set("available", Json::from(true))
            .set("n", Json::from(n))
            .set("min_n", Json::from(MIN_N))
            .set(
                "source",
                jstr(format!("fixed ({fixed_label}) by setting")),
            )
            .set("self_calibrated", p85);
        return out;
    }
    if available && !p85.is_null() {
        let hours = p85.as_f64().unwrap_or(0.0);
        out.set("threshold_hours", Json::from(hours))
            .set("available", Json::from(true))
            .set("n", Json::from(n))
            .set("min_n", Json::from(MIN_N))
            .set(
                "source",
                jstr(format!(
                    "p85 of {n} {cohort_label} ({} h)",
                    metrics::py_g(hours)
                )),
            )
            .set("self_calibrated", Json::from(hours));
        return out;
    }
    out.set("threshold_hours", Json::from(fixed_hours))
        .set("available", Json::from(false))
        .set("n", Json::from(n))
        .set("min_n", Json::from(MIN_N))
        .set(
            "source",
            jstr(format!(
                "fixed ({fixed_label}) — insufficient history: {n} finished item{} \
                 (needs {MIN_N})",
                if n == 1 { "" } else { "s" }
            )),
        )
        .set("self_calibrated", Json::Null);
    out
}

/// analysis.aging.rule_thresholds: the two rules' thresholds and their source.
pub fn rule_thresholds(
    court: &Court,
    sub: &Substrate,
    calendar: Option<&Calendar>,
    data: &JiraData,
    window: (i64, i64),
) -> Json {
    let mode = thresholds_mode();
    let review = review_thresholds(court, window);
    let segment_values = review_segment_cohort(court, sub, calendar, data);
    let segment_entry = entry(
        "story_review_segment",
        "Story review segment",
        &segment_values,
        BASIS_STAGE,
        false,
    );
    let mut stale = pick(
        &review,
        FIXED_STALE_HOURS,
        "5 business days",
        "merged PRs",
        &mode,
    );
    let threshold_hours = stale
        .get("threshold_hours")
        .and_then(|value| value.as_f64())
        .unwrap_or(0.0);
    stale.set(
        "threshold_days",
        Json::from(pyr(
            threshold_hours / crate::model::BUSINESS_HOURS_PER_DAY,
            2,
        )),
    );
    let tail = pick(
        &segment_entry,
        FIXED_SENTINEL_TAIL_HOURS,
        "24 h",
        "completed stories' review segment",
        &mode,
    );
    let mut out = jobject();
    out.set("stale_prs", stale)
        .set("sentinel_tail", tail)
        .set("mode", Json::from(mode))
        .set("min_n", Json::from(MIN_N));
    let _ = (STORY_CYCLE, metrics::days_between);
    out
}
