//! Rule metrics (analysis/rules.py). Built block by block in the order the
//! Python assembles them, because the payload's bytes are the dict's order.

use chrono::{DateTime, Duration, NaiveDateTime, TimeZone, Utc};

use crate::model::Court;

/// CPython's round(value, digits).
///
/// Kept because the cheap (x * 100).round() / 100 does not pass the block
/// diffs on the real store: Rust's round() is half-away-from-zero and Python's
/// is half-even on the decimal image of the binary value, and a tenth of a
/// percent of the store's values sit on such a tie — 0.01 apart, far outside
/// the 1e-9 tolerance, and enough to move drill rows. Format-and-parse is
/// exactly Python's rule; it is the smallest thing that agrees.
pub fn pyr(value: f64, digits: usize) -> f64 {
    let text = format!("{value:.digits$}");
    text.parse::<f64>().unwrap_or(value)
}

/// Python's ``format(value, "g")``: six significant digits, trailing zeros
/// dropped, and the exponent form outside ``[1e-4, 1e6)``.
///
/// The rule titles and threshold sources print numbers this way ("p85 of 106
/// merged PRs (22.7 h)"), so a title cannot say 22.70 where the Python says
/// 22.7 — Rust's `{}` would, and `{:g}` does not exist.
pub fn py_g(value: f64) -> String {
    if value == 0.0 {
        return String::from("0");
    }
    if !value.is_finite() {
        return format!("{value}");
    }
    let exponent = value.abs().log10().floor() as i32;
    if exponent < -4 || exponent >= 6 {
        let text = format!("{value:.5e}");
        let (mantissa, power) = text.split_once('e').unwrap_or((&text, "0"));
        let mantissa = mantissa.trim_end_matches('0').trim_end_matches('.');
        let power: i32 = power.parse().unwrap_or(0);
        let sign = if power < 0 { '-' } else { '+' };
        return format!("{mantissa}e{sign}{:02}", power.abs());
    }
    let decimals = (5 - exponent).max(0) as usize;
    let text = format!("{value:.decimals$}");
    let text = if text.contains('.') {
        text.trim_end_matches('0').trim_end_matches('.')
    } else {
        text.as_str()
    };
    text.to_string()
}

pub fn hours_of(seconds: f64) -> f64 {
    pyr(seconds.max(0.0) / 3600.0, 2)
}

/// CPython 3.12's sum() over floats: Neumaier compensated.
///
/// Tried as a plain left fold (the byte rule is gone, and the difference is
/// ~1e-16 relative): flow_efficiency went to 35 differences, all of them *row
/// order*, because the block sorts by an efficiency computed from two sums and
/// the fourth decimal flipped. The semantic diff compares lists positionally,
/// so the tolerance does not save it. Kept, and the block diffs are why.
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

#[cfg(test)]
mod tests {
    use super::*;

    /// CPython values for the same lists, taken from sum() directly.
    #[test]
    fn py_sum_matches_the_builtin() {
        let cases: &[(&[f64], f64)] = &[
            (&[0.1, 0.2, 0.3], 0.6),
            (&[0.7, 0.1, 0.2], 1.0),
            (&[1e16, 1.0, -1e16], 1.0),
            (&[0.1; 10], 1.0),
            (&[], 0.0),
            (
                &[1.87, 0.13, 0.1, 12.96, 0.03, 0.08, 0.59, 15.3, 2.7],
                33.760000000000005,
            ),
        ];
        for (values, expected) in cases {
            assert_eq!(py_sum(values.iter().copied()), *expected, "{values:?}");
        }
    }

    /// The block case: a naive left fold gives 15.999999999999998 where the
    /// Python divides by 16.0 exactly, which flips a half-even rounding.
    #[test]
    fn compensated_sum_beats_the_naive_accumulator() {
        let values = [1.87, 0.13, 0.1, 12.96, 0.03, 0.08, 0.59, 15.3, 2.7];
        assert_eq!(py_sum(values.iter().copied()), 33.760000000000005);
        let naive: f64 = values.iter().sum();
        assert_eq!(naive, 15.999999999999998_f64 + 17.760000000000005);
    }

    /// Python's "g" formatting, which the titles and sources quote.
    #[test]
    fn py_g_matches_python() {
        assert_eq!(py_g(24.0), "24");
        assert_eq!(py_g(22.7), "22.7");
        assert_eq!(py_g(0.013), "0.013");
        assert_eq!(py_g(40.0), "40");
        assert_eq!(py_g(1e6), "1e+06");
        assert_eq!(py_g(0.0001), "0.0001");
        assert_eq!(py_g(-12.5), "-12.5");
    }

    /// analysis.rules._percentile is nearest-rank, not interpolated.
    #[test]
    fn percentile_is_nearest_rank() {
        assert_eq!(percentile(&[1.0, 2.0, 3.0, 4.0], 0.1), Some(1.0));
        assert_eq!(percentile(&[1.0, 2.0, 3.0, 4.0], 0.9), Some(4.0));
        assert_eq!(percentile(&[5.0], 0.5), Some(5.0));
        assert_eq!(percentile(&[], 0.5), None);
    }

    /// round(x, 2) the way CPython does it (half to even on the decimal image).
    #[test]
    fn pyr_matches_python_round() {
        assert_eq!(pyr(0.625, 2), 0.62);
        assert_eq!(pyr(0.635, 2), 0.64);
        assert_eq!(pyr(1.005, 2), 1.0);
        assert_eq!(pyr(0.62625, 4), 0.6262);
    }
}
