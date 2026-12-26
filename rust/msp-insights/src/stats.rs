//! The shared statistical helpers.
//!
//! Every block must reproduce CPython's arithmetic exactly, and the port grew
//! several near-identical copies of median/percentile/mean/share with subtly
//! different rounding rules. They live here once, named for the rule the
//! caller needs so mixing them up is a visible choice, not a copy-paste.

use crate::metrics::{py_sum, pyr};

/// Sorted middle (the mean of the two middles for an even count), rounded to
/// two digits: analysis.rules._median / analysis.ballcourt._median.
pub fn median_rounded2(values: &[f64]) -> Option<f64> {
    median_digits(values, 2)
}

/// The median with a custom digit count (4 for efficiencies).
pub fn median_digits(values: &[f64], digits: usize) -> Option<f64> {
    sorted_median(values).map(|value| pyr(value, digits))
}

/// The unrounded median (the Theil-Sen slope's centre).
pub fn median_raw(values: &[f64]) -> Option<f64> {
    sorted_median(values)
}

fn sorted_median(values: &[f64]) -> Option<f64> {
    if values.is_empty() {
        return None;
    }
    let mut sorted = values.to_vec();
    sorted.sort_by(|left, right| left.partial_cmp(right).unwrap_or(std::cmp::Ordering::Equal));
    let count = sorted.len();
    Some(if count % 2 == 1 {
        sorted[count / 2]
    } else {
        (sorted[count / 2 - 1] + sorted[count / 2]) / 2.0
    })
}

/// analysis.rules._percentile: **nearest-rank** at `ceil(q * n) - 1`, with the
/// index clamped.
pub fn percentile_ceil_digits(values: &[f64], q: f64, digits: usize) -> Option<f64> {
    if values.is_empty() {
        return None;
    }
    let mut sorted = values.to_vec();
    sorted.sort_by(|left, right| left.partial_cmp(right).unwrap_or(std::cmp::Ordering::Equal));
    let count = sorted.len() as f64;
    let index = ((q * count).ceil() as i64 - 1).clamp(0, sorted.len() as i64 - 1) as usize;
    Some(pyr(sorted[index], digits))
}

pub fn percentile_ceil(values: &[f64], q: f64) -> Option<f64> {
    percentile_ceil_digits(values, q, 2)
}

pub fn p90_ceil(values: &[f64]) -> Option<f64> {
    percentile_ceil(values, 0.9)
}

/// analysis.aging.percentile / analysis.ballcourt._p90: nearest rank at the
/// `round(q * (n - 1))` index (CPython half-even), rounded to two digits.
///
/// Not `percentile_ceil`: the two disagree at a six-item cohort.
pub fn percentile_round(values: &[f64], q: f64) -> Option<f64> {
    if values.is_empty() {
        return None;
    }
    let mut sorted = values.to_vec();
    sorted.sort_by(|left, right| left.partial_cmp(right).unwrap_or(std::cmp::Ordering::Equal));
    let index = pyr(q * (sorted.len() - 1) as f64, 0) as i64;
    let index = index.clamp(0, sorted.len() as i64 - 1) as usize;
    Some(pyr(sorted[index], 2))
}

pub fn p90_round(values: &[f64]) -> Option<f64> {
    percentile_round(values, 0.9)
}

/// CPython's compensated `sum()` over the values, then the mean to two digits
/// (analysis.ballcourt's `_mean`).
pub fn mean_compensated(values: &[f64]) -> Option<f64> {
    if values.is_empty() {
        None
    } else {
        Some(pyr(py_sum(values.iter().copied()) / values.len() as f64, 2))
    }
}

/// A plain left-fold mean to two digits: the response-time view rounds the
/// uncompensated accumulation, which differs from `mean_compensated` at the
/// last bit.
pub fn mean_plain(values: &[f64]) -> Option<f64> {
    if values.is_empty() {
        None
    } else {
        Some(pyr(values.iter().sum::<f64>() / values.len() as f64, 2))
    }
}

pub fn max_rounded(values: &[f64]) -> Option<f64> {
    values
        .iter()
        .copied()
        .reduce(f64::max)
        .map(|value| pyr(value, 2))
}

/// analysis.jira._share: a four-digit share, or 0.0 when the whole is zero.
pub fn share(part: f64, whole: f64) -> f64 {
    if whole == 0.0 {
        0.0
    } else {
        pyr(part / whole, 4)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn median_variants_keep_their_rounding() {
        let values = [1.005, 2.0, 4.0, 3.0];
        // The two middle values average to 2.5 here.
        assert_eq!(median_rounded2(&values), Some(2.5));
        assert_eq!(median_digits(&values, 4), Some(2.5));
        assert_eq!(median_raw(&[1.0, 2.0]), Some(1.5));
        // Median exactly 0.625: CPython half-even gives 0.62 at 2 digits.
        let tie = [0.5, 0.75];
        assert_eq!(median_rounded2(&tie), Some(0.62));
        assert_eq!(median_digits(&tie, 4), Some(0.625));
        assert_eq!(median_raw(&tie), Some(0.625));
        assert_eq!(median_rounded2(&[]), None);
        assert_eq!(median_rounded2(&[2.0, 2.0, 2.0, 2.0]), Some(2.0));
    }

    #[test]
    fn the_two_percentile_rules_disagree_where_they_should() {
        // Six items: ceil(0.9*6)-1 = 5 (the last) vs round(0.9*5)=round(4.5)=4
        // (CPython half-even), so the rounded-index rule picks the fifth.
        let six = [1.0, 2.0, 3.0, 4.0, 5.0, 6.0];
        assert_eq!(p90_ceil(&six), Some(6.0));
        assert_eq!(p90_round(&six), Some(5.0));
        assert_eq!(percentile_ceil(&six, 0.1), Some(1.0));
        assert_eq!(percentile_round(&six, 0.1), Some(1.0));
        assert_eq!(percentile_ceil_digits(&six, 0.5, 4), Some(3.0));
        assert_eq!(p90_ceil(&[]), None);
        assert_eq!(p90_round(&[]), None);
        assert_eq!(percentile_ceil(&[5.0], 0.5), Some(5.0));
        assert_eq!(percentile_round(&[5.0], 0.95), Some(5.0));
    }

    #[test]
    fn means_keep_compensated_and_plain_accumulation() {
        let values = [1.87, 0.13, 0.1, 12.96, 0.03, 0.08, 0.59, 15.3, 2.7];
        assert_eq!(mean_compensated(&values), Some(pyr(py_sum(values) / 9.0, 2)));
        assert_eq!(mean_plain(&values), Some(pyr(values.iter().sum::<f64>() / 9.0, 2)));
        assert_eq!(mean_compensated(&[]), None);
        assert_eq!(mean_plain(&[]), None);
        // A case where a plain fold loses the small terms.
        let wide = [1e16, 1.0, -1e16];
        assert_eq!(mean_compensated(&wide), Some(0.33));
        assert_eq!(mean_plain(&wide), Some(0.0));
    }

    #[test]
    fn max_and_share_follow_python() {
        assert_eq!(max_rounded(&[1.005, 2.5, 0.0]), Some(2.5));
        assert_eq!(max_rounded(&[]), None);
        assert_eq!(share(1.0, 3.0), 0.3333);
        assert_eq!(share(0.0, 0.0), 0.0);
        assert_eq!(share(2.0, 2.0), 1.0);
        assert_eq!(share(1.0, 8.0), 0.125);
    }
}
