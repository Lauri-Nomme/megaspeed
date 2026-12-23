//! Rule metrics (analysis/rules.py). Built block by block in the order the
//! Python assembles them, because the payload's bytes are the dict's order.

use chrono::{DateTime, Duration, NaiveDateTime, TimeZone, Utc};

use crate::model::Court;

/// CPython's round(value, digits).
///
/// Python rounds the *decimal* image of the binary value, half to even, and
/// returns the nearest double to that decimal. Formatting with the same digit
/// count and parsing back is exactly that (Rust's float formatting is
/// correctly rounded too), which keeps the payload byte-identical where a
/// naive (x * 100).round() / 100 would differ in the last bit.
pub fn pyr(value: f64, digits: usize) -> f64 {
    let text = format!("{value:.digits$}");
    text.parse::<f64>().unwrap_or(value)
}

pub fn hours_of(seconds: f64) -> f64 {
    pyr(seconds.max(0.0) / 3600.0, 2)
}

/// analysis.rules._median: sorted middle (or the mean of the two middles),
/// rounded to two digits.
pub fn median(values: &[f64]) -> Option<f64> {
    if values.is_empty() {
        return None;
    }
    let mut sorted = values.to_vec();
    sorted.sort_by(|left, right| left.partial_cmp(right).unwrap_or(std::cmp::Ordering::Equal));
    let count = sorted.len();
    let value = if count % 2 == 1 {
        sorted[count / 2]
    } else {
        (sorted[count / 2 - 1] + sorted[count / 2]) / 2.0
    };
    Some(pyr(value, 2))
}

/// analysis.rules._percentile (linear interpolation between closest ranks).
pub fn percentile(values: &[f64], q: f64) -> Option<f64> {
    if values.is_empty() {
        return None;
    }
    let mut sorted = values.to_vec();
    sorted.sort_by(|left, right| left.partial_cmp(right).unwrap_or(std::cmp::Ordering::Equal));
    let position = (sorted.len() - 1) as f64 * q;
    let lower = position.floor() as usize;
    let upper = position.ceil() as usize;
    let weight = position - lower as f64;
    let value = sorted[lower] * (1.0 - weight) + sorted[upper] * weight;
    Some(pyr(value, 2))
}

pub fn p90(values: &[f64]) -> Option<f64> {
    percentile(values, 0.9)
}

pub fn iso(micros: i64) -> String {
    let utc: DateTime<Utc> = Utc.timestamp_micros(micros).single().unwrap();
    utc.format("%Y-%m-%dT%H:%M:%SZ").to_string()
}

pub fn iso_opt(micros: Option<i64>) -> Option<String> {
    micros.map(iso)
}

pub fn days_between(start: i64, end: i64) -> f64 {
    ((end - start) as f64 / 1e6 / 86400.0).max(0.0)
}

pub fn window_bounds(snapshot: i64, days: Option<f64>, first: Option<i64>) -> (i64, i64) {
    let floor = match first {
        Some(first) => first.min(snapshot),
        None => snapshot,
    };
    match days {
        Some(days) if days != 0.0 => (snapshot - (days * 86400.0 * 1e6) as i64, snapshot),
        _ => (floor, snapshot),
    }
}

pub fn window_for(court: &Court, days: Option<f64>, first_story: Option<i64>) -> (i64, i64) {
    let first = [court.first_pr_created(), court.first_interval_start(), first_story]
        .into_iter()
        .flatten()
        .min();
    window_bounds(court.snapshot, days, first)
}

pub fn cohort<'a>(court: &'a Court, window: (i64, i64)) -> Vec<&'a crate::model::PrState> {
    court
        .prs
        .iter()
        .filter(|state| state.pr.created_ts >= window.0 && state.pr.created_ts <= window.1)
        .collect()
}

pub fn naive(micros: i64) -> NaiveDateTime {
    Utc.timestamp_micros(micros).single().unwrap().naive_utc()
}

pub fn days_rounded(start: i64, end: i64) -> f64 {
    pyr(days_between(start, end), 1)
}

pub fn after_days(stamp: i64, days: f64) -> i64 {
    stamp + Duration::seconds((days * 86400.0) as i64)
        .num_microseconds()
        .unwrap_or(0)
}
