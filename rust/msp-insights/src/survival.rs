//! Kaplan-Meier time-to-merge (analysis/survival.py, rules.time_to_merge).
//!
//! A PR still open at the snapshot has no merge time yet. Dropping it from a
//! cycle-time median is not neutral: the items that linger are exactly the ones
//! a merged-only number cannot see. Survival analysis keeps them as
//! right-censored observations ("it survived at least this long") and estimates
//! the distribution from what is known.

use std::collections::BTreeMap;

use crate::calendar::Calendar;
use crate::facts::PrFacts;
use crate::json::*;
use crate::metrics::{self, pyr};
use crate::blocks::{drill_order, pr_row, rows_json};
use crate::model::Court;
use crate::rowpipe;
use crate::substrate::Substrate;
use crate::stats;
use crate::thresholds::TARGET_CYCLE_HOURS;

/// A "small" survival curve: enough points to draw, not the whole risk set.
pub const MAX_CURVE_POINTS: usize = 40;

pub const NOTE: &str =
    "Kaplan–Meier on time-to-merge; open PRs are right-censored at the snapshot \
and declined PRs at their close time (a competing risk folded into censoring), \
so the estimate includes the items a merged-only median drops";

#[derive(Clone, Copy, Debug)]
pub struct Observation {
    pub time: f64,
    pub event: bool,
}

struct Step {
    hours: f64,
    survival: f64,
    at_risk: i64,
    events: i64,
    censored: i64,
}

fn empty() -> Json {
    let mut quantiles = jobject();
    quantiles
        .set("p25", Json::Null)
        .set("p50", Json::Null)
        .set("p75", Json::Null);
    let mut out = jobject();
    out.set("n", Json::from(0))
        .set("events", Json::from(0))
        .set("censored", Json::from(0))
        .set("median_hours", Json::Null)
        .set("median_reached", Json::from(false))
        .set("quantiles", quantiles)
        .set("curve", Json::Array(Vec::new()))
        .set("note", jstr(NOTE));
    out
}

/// analysis.survival._quantile: the smallest time whose survival is at or
/// below `1 - q`.
fn quantile(steps: &[(f64, f64)], q: f64) -> Option<f64> {
    let threshold = 1.0 - q;
    for (hours, survival) in steps {
        if *survival <= threshold + 1e-12 {
            return Some(*hours);
        }
    }
    None
}

fn py_round_int(value: f64) -> i64 {
    pyr(value, 0) as i64
}

/// analysis.survival._downsample: an even stride, never dropping the median step.
fn downsample(steps: Vec<Step>, median_hours: Option<f64>, max_points: usize) -> Vec<Step> {
    if steps.len() <= max_points {
        return steps;
    }
    let stride = (steps.len() - 1) as f64 / (max_points - 1) as f64;
    let mut keep: Vec<bool> = vec![false; steps.len()];
    for index in 0..max_points {
        let slot = py_round_int(index as f64 * stride);
        if slot >= 0 && (slot as usize) < steps.len() {
            keep[slot as usize] = true;
        }
    }
    keep[0] = true;
    keep[steps.len() - 1] = true;
    if let Some(median_hours) = median_hours {
        for (index, step) in steps.iter().enumerate() {
            if pyr(step.hours, 2) >= median_hours {
                keep[index] = true;
                break;
            }
        }
    }
    steps
        .into_iter()
        .enumerate()
        .filter(|(index, _step)| keep[*index])
        .map(|(_index, step)| step)
        .collect()
}

/// analysis.survival.kaplan_meier: the estimator, ties grouped, events first.
pub fn kaplan_meier(observations: &[Observation]) -> Json {
    if observations.is_empty() {
        return empty();
    }
    // time -> [events, censored]
    let mut grouped: BTreeMap<u64, (f64, i64, i64)> = BTreeMap::new();
    for observation in observations {
        let time = observation.time.max(0.0);
        let slot = grouped
            .entry(time.to_bits())
            .or_insert((time, 0, 0));
        if observation.event {
            slot.1 += 1;
        } else {
            slot.2 += 1;
        }
    }
    let total = observations.len() as i64;
    let mut at_risk = total;
    let mut survival = 1.0f64;
    let mut steps: Vec<(f64, f64)> = Vec::new();
    let mut curve: Vec<Step> = Vec::new();
    let mut events_total = 0i64;
    let mut censored_total = 0i64;
    for (hours, events, censored) in grouped.values() {
        events_total += events;
        censored_total += censored;
        if *events > 0 {
            survival *= 1.0 - *events as f64 / at_risk as f64;
            steps.push((*hours, survival));
            curve.push(Step {
                hours: *hours,
                survival,
                at_risk,
                events: *events,
                censored: *censored,
            });
        }
        at_risk -= events + censored;
    }
    let median = quantile(&steps, 0.5);
    let p25 = quantile(&steps, 0.25);
    let p75 = quantile(&steps, 0.75);
    let curve = downsample(curve, median, MAX_CURVE_POINTS);
    let curve_json: Vec<Json> = curve
        .into_iter()
        .map(|step| {
            let mut entry = jobject();
            entry
                .set("hours", Json::from(pyr(step.hours, 2)))
                .set("survival", Json::from(pyr(step.survival, 4)))
                .set("at_risk", Json::from(step.at_risk))
                .set("events", Json::from(step.events))
                .set("censored", Json::from(step.censored));
            entry
        })
        .collect();
    let mut quantiles = jobject();
    quantiles
        .set("p25", jopt_float(p25.map(|value| pyr(value, 2))))
        .set("p50", jopt_float(median.map(|value| pyr(value, 2))))
        .set("p75", jopt_float(p75.map(|value| pyr(value, 2))));
    let mut out = jobject();
    out.set("n", Json::from(total))
        .set("events", Json::from(events_total))
        .set("censored", Json::from(censored_total))
        .set("median_hours", jopt_float(median.map(|value| pyr(value, 2))))
        .set("median_reached", Json::from(median.is_some()))
        .set("quantiles", quantiles)
        .set("curve", Json::Array(curve_json))
        .set("note", jstr(NOTE));
    out
}

/// The fit `time_to_merge` quotes: the median, for `cycle_time`.
pub fn fit_median(fit: &Json) -> Option<f64> {
    fit.get("median_hours").and_then(|value| value.as_f64())
}

/// One PR's time-to-merge row source.
struct SurvSource<'a> {
    pr: &'a crate::model::Pr,
    hours: f64,
    event: bool,
    censored: bool,
    declined: bool,
    over: bool,
}

pub(crate) struct SurvFold<'a> {
    observations: Vec<Observation>,
    merged: Vec<f64>,
    open_ages: Vec<f64>,
    open_excess: f64,
    declined: i64,
    cohort: i64,
    sources: Vec<SurvSource<'a>>,
}

impl<'a> SurvFold<'a> {
    pub(crate) fn new() -> SurvFold<'a> {
        SurvFold {
            observations: Vec::new(),
            merged: Vec::new(),
            open_ages: Vec::new(),
            open_excess: 0.0,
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
            self.open_excess += (hours - TARGET_CYCLE_HOURS).max(0.0);
            self.observations.push(Observation {
                time: hours,
                event: false,
            });
            self.sources.push(SurvSource {
                pr,
                hours,
                event: false,
                censored: true,
                declined: false,
                over: hours > TARGET_CYCLE_HOURS,
            });
            return;
        }
        let hours = match facts.closed_hours {
            Some(hours) => hours,
            None => return,
        };
        if pr.state == "merged" {
            self.merged.push(hours);
            self.observations.push(Observation {
                time: hours,
                event: true,
            });
            self.sources.push(SurvSource {
                pr,
                hours,
                event: true,
                censored: false,
                declined: false,
                over: hours > TARGET_CYCLE_HOURS,
            });
        } else {
            self.declined += 1;
            self.observations.push(Observation {
                time: hours,
                event: false,
            });
            self.sources.push(SurvSource {
                pr,
                hours,
                event: false,
                censored: true,
                declined: true,
                over: false,
            });
        }
    }
}

/// analysis.rules.time_to_merge: the cohort pass and its Kaplan-Meier inputs.
fn fold<'a>(
    court: &'a Court,
    sub: &Substrate,
    calendar: Option<&Calendar>,
    window: (i64, i64),
) -> SurvFold<'a> {
    let states = metrics::cohort(court, window);
    let all_facts = sub.facts_for(court, calendar);
    let mut fold = SurvFold::new();
    for state in &states {
        if let Some(facts) = all_facts.get(state.pr.object_id.as_str()) {
            fold.feed(state, facts);
        }
    }
    fold.set_cohort(states.len() as i64);
    fold
}

/// The block's own numbers, everything except the drill rows.
fn block(fold: &SurvFold<'_>) -> Json {
    let observations = &fold.observations;
    let merged = &fold.merged;
    let open_ages = &fold.open_ages;
    let open_excess = fold.open_excess;
    let declined = fold.declined;
    let fit = kaplan_meier(observations);
    let merged_median = stats::median_rounded2(merged);
    let merged_p90 = stats::p90_ceil(merged);
    let fit_median = fit_median(&fit);
    let understatement = match (fit_median, merged_median) {
        (Some(fit), Some(merged)) => Some(pyr(fit - merged, 2)),
        _ => None,
    };
    let understatement_share = match (fit_median, merged_median) {
        (Some(fit), Some(merged)) if merged != 0.0 => Some(pyr(fit / merged - 1.0, 3)),
        _ => None,
    };
    let mut censored = jobject();
    censored
        .set("open", Json::from(open_ages.len() as i64))
        .set("declined", Json::from(declined))
        .set("total", Json::from(open_ages.len() as i64 + declined))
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
            "oldest_open_age_hours",
            jopt_float(open_ages.iter().cloned().fold(None::<f64>, |best, hours| {
                Some(match best {
                    Some(best) if best >= hours => best,
                    _ => hours,
                })
            }).map(|value| pyr(value, 2))),
        )
        .set("open_excess_hours", Json::from(pyr(open_excess, 2)))
        .set(
            "note",
            jstr(
                "open PRs are right-censored at the snapshot (their age is a \
lower bound on the merge time they will have); declined PRs are censored at \
their close time",
            ),
        );

    let mut out = jobject();
    out.set("estimator", jstr("Kaplan–Meier"))
        .set("n", fit.get("n").cloned().unwrap_or(Json::from(0)))
        .set(
            "events",
            fit.get("events").cloned().unwrap_or(Json::from(0)),
        )
        .set("cohort", Json::from(fold.cohort))
        .set(
            "median_hours",
            fit.get("median_hours").cloned().unwrap_or(Json::Null),
        )
        .set(
            "median_reached",
            fit.get("median_reached").cloned().unwrap_or(Json::from(false)),
        )
        .set(
            "quantiles",
            fit.get("quantiles").cloned().unwrap_or(Json::Null),
        )
        .set("curve", fit.get("curve").cloned().unwrap_or(Json::Null))
        .set(
            "merged_only_median_hours",
            jopt_float(merged_median),
        )
        .set("merged_only_p90_hours", jopt_float(merged_p90))
        .set("understatement_hours", jopt_float(understatement))
        .set("understatement_share", jopt_float(understatement_share))
        .set("target_hours", Json::from(TARGET_CYCLE_HOURS))
        .set(
            "events_over_target",
            Json::from(
                merged
                    .iter()
                    .filter(|hours| **hours > TARGET_CYCLE_HOURS)
                    .count() as i64,
            ),
        )
        .set("censored", censored)
        .set("note", fit.get("note").cloned().unwrap_or(Json::Null));
    out
}

fn rows(fold: &SurvFold<'_>) -> Json {
    let mut rows: Vec<Vec<(String, Json)>> = Vec::new();
    for source in &fold.sources {
        let mut row = pr_row(source.pr);
        row.push((String::from("hours"), Json::from(source.hours)));
        row.push((String::from("event"), Json::from(source.event)));
        row.push((String::from("censored"), Json::from(source.censored)));
        row.push((String::from("declined"), Json::from(source.declined)));
        row.push((String::from("over_target"), Json::from(source.over)));
        row.push((String::from("affected"), Json::from(source.over)));
        rows.push(row);
    }
    rows_json(drill_order(rows))
}

/// The cached fit: numbers only, no rows. The body streams the rows; the
/// `--block` oracle rebuilds them from the same fold.
pub fn compute(
    court: &Court,
    sub: &Substrate,
    calendar: Option<&Calendar>,
    window: (i64, i64),
) -> Json {
    let fold = fold(court, sub, calendar, window);
    block(&fold)
}

/// analysis.rules.time_to_merge, the value pass (the `--block` oracle).
pub fn time_to_merge(
    court: &Court,
    sub: &Substrate,
    calendar: Option<&Calendar>,
) -> Json {
    let fold = fold(court, sub, calendar, sub.window);
    let mut out = block(&fold);
    out.set("rows", rows(&fold));
    out
}

/// The push producer: one typed PR item per survival row.
pub(crate) fn time_to_merge_emit(
    fold: SurvFold<'_>,
    cap: usize,
) -> (Json, rowpipe::RowSet) {
    let out = block(&fold);
    let mut rows = rowpipe::RowSet::new(cap);
    let mut fields: Vec<(rowpipe::FieldId, rowpipe::Scalar<'_>)> = Vec::with_capacity(5);
    for (seq, source) in fold.sources.iter().enumerate() {
        let id = rowpipe::pr_label(source.pr);
        fields.clear();
        fields.push((
            rowpipe::FieldId::Hours,
            rowpipe::Scalar::F64(source.hours),
        ));
        fields.push((
            rowpipe::FieldId::Event,
            rowpipe::Scalar::Bool(source.event),
        ));
        fields.push((
            rowpipe::FieldId::Censored,
            rowpipe::Scalar::Bool(source.censored),
        ));
        fields.push((
            rowpipe::FieldId::Declined,
            rowpipe::Scalar::Bool(source.declined),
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

#[cfg(test)]
mod tests {
    use super::*;

    /// A tie at t=1: both merges are events, and the two censored PRs leave the
    /// risk set after them (the standard convention).
    #[test]
    fn kaplan_meier_groups_ties_and_censors_after_the_events() {
        let observations = vec![
            Observation { time: 1.0, event: true },
            Observation { time: 1.0, event: true },
            Observation { time: 2.0, event: false },
            Observation { time: 3.0, event: false },
        ];
        let fit = kaplan_meier(&observations);
        assert_eq!(fit.get("n"), Some(&Json::from(4)));
        assert_eq!(fit.get("events"), Some(&Json::from(2)));
        assert_eq!(fit.get("censored"), Some(&Json::from(2)));
        assert_eq!(fit.get("median_hours"), Some(&Json::from(1.0)));
        assert_eq!(fit.get("median_reached"), Some(&Json::from(true)));
        let curve = match fit.get("curve") {
            Some(Json::Array(curve)) => curve.clone(),
            _ => panic!("curve must be an array"),
        };
        assert_eq!(curve.len(), 1, "one step, the two ties grouped");
        assert_eq!(curve[0].get("survival"), Some(&Json::from(0.5)));
        assert_eq!(curve[0].get("at_risk"), Some(&Json::from(4)));
        assert_eq!(curve[0].get("events"), Some(&Json::from(2)));
        // The censorings are at t=2 and t=3, so this step carries none.
        assert_eq!(curve[0].get("censored"), Some(&Json::from(0)));
    }

    /// No observation, no curve; the quantiles stay null, never zero.
    #[test]
    fn an_empty_fit_reports_nulls() {
        let fit = kaplan_meier(&[]);
        assert_eq!(fit.get("n"), Some(&Json::from(0)));
        assert_eq!(fit.get("median_hours"), Some(&Json::Null));
        assert_eq!(fit.get("median_reached"), Some(&Json::from(false)));
        assert_eq!(fit.get("curve"), Some(&Json::Array(Vec::new())));
    }

    /// A long curve keeps a drawable stride, the first and last steps, and the
    /// step where survival crosses the median.
    #[test]
    fn the_curve_is_downsampled_but_keeps_the_median() {
        let steps: Vec<Step> = (0..100)
            .map(|index| Step {
                hours: index as f64,
                survival: 1.0 - index as f64 / 100.0,
                at_risk: 100 - index,
                events: 1,
                censored: 0,
            })
            .collect();
        let kept = downsample(steps, Some(51.0), 10);
        assert!(kept.len() <= 12, "kept {}", kept.len());
        assert_eq!(kept.first().map(|step| step.hours), Some(0.0));
        assert_eq!(kept.last().map(|step| step.hours), Some(99.0));
        assert!(
            kept.iter().any(|step| step.hours == 51.0),
            "the median step must survive the downsample",
        );
    }
}
