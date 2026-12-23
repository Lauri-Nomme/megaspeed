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

/// CPython's sum() over floats.
///
/// Since 3.12 the builtin uses Neumaier compensated summation for floats, so
/// sum(...) is *more* accurate than a left fold — and a block that divides one
/// sum by another lands on a half-even boundary with the last bit deciding the
/// fourth decimal. A naive loop here produced 0.6263 where the Python's
/// round(working / elapsed, 4) is 0.6262; this reproduces its arithmetic.
pub fn py_sum(values: impl IntoIterator<Item = f64>) -> f64 {
    let mut hi = 0.0f64;
    let mut lo = 0.0f64;
    for value in values {
        if !value.is_finite() {
            return hi + value;
        }
        let next = hi + value;
        if hi.abs() >= value.abs() {
            lo += (hi - next) + value;
        } else {
            lo += (value - next) + hi;
        }
        hi = next;
    }
    if !lo.is_finite() {
        return hi;
    }
    hi + lo
}

/// An interval's hours as exact hundredths.
///
/// Every interval's hours is itself round(..., 2), so it is a two-decimal
/// value. Adding those as f64 accumulates representation error, and a block
/// that divides a sum by a sum lands on a half-even boundary (0.62625) with the
/// last bit deciding the 4th decimal. Summing hundredths as integers makes the
/// quotient the exact decimal one, which is the value the Python's rounded
/// float stands for.
pub fn hundredths(hours: f64) -> i64 {
    (hours * 100.0).round() as i64
}

pub fn from_hundredths(value: i64) -> f64 {
    value as f64 / 100.0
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

/// analysis.rules._median with a custom digit count (4 for efficiencies).
pub fn median_digits(values: &[f64], digits: usize) -> Option<f64> {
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
    Some(pyr(value, digits))
}

/// analysis.rules._percentile: the **nearest-rank** percentile, not an
/// interpolated one (index = ceil(q*n) - 1, clamped).
pub fn percentile_digits(values: &[f64], q: f64, digits: usize) -> Option<f64> {
    if values.is_empty() {
        return None;
    }
    let mut sorted = values.to_vec();
    sorted.sort_by(|left, right| left.partial_cmp(right).unwrap_or(std::cmp::Ordering::Equal));
    let count = sorted.len() as f64;
    let index = ((q * count).ceil() as i64 - 1).clamp(0, sorted.len() as i64 - 1) as usize;
    Some(pyr(sorted[index], digits))
}

pub fn percentile(values: &[f64], q: f64) -> Option<f64> {
    percentile_digits(values, q, 2)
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
