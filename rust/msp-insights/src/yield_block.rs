//! analysis.jira.first_pass_yield: %C&A per step and the rolled figure over
//! completed stories (prd/62).

use std::collections::BTreeSet;

use crate::calendar::Calendar;
use crate::facts::PrFacts;
use crate::jira::{first_status, normalize_stage, Story};
use crate::json::*;
use crate::metrics::pyr;
use crate::model::Court;
use crate::substrate::Substrate;
use crate::thresholds::MIN_DELIVERIES;


pub const YIELD_STEPS: [(&str, &str, &str); 4] = [
    ("refine", "Refined", "created → ready"),
    ("develop", "Developed", "ready → first review"),
    ("review", "Reviewed", "first review → approval"),
    ("verify", "Verified", "merge → verification → done"),
];

pub const YIELD_SIGNALS: [(&str, &[&str]); 4] = [
    ("refine", &["ready → backlog", "pointed after started"]),
    ("develop", &["in_review → in_progress"]),
    ("review", &["zero review rounds across every merged PR"]),
    ("verify", &["in_verification → in_progress", "done → ready"]),
];

pub const ZERO_LOOPBACK_NOTE: &str =
    "no loop-back event in this store — check the workflow emits ready, in_review \
and in_verification transitions";

pub const IMPLIED_BASIS: &str =
    "the policy lab did not run for this request, so no step is marked below an \
implied yield";

pub const BASIS: &str = "%C&A = the share of items that left this step complete \
and accurate — no loop-back into it. Rolled %C&A is the product of the four steps; \
the joint count is the measured clean first pass and can differ slightly because a \
story can loop at more than one step.";

fn signals_of(step: &str) -> Vec<Json> {
    YIELD_SIGNALS
        .iter()
        .find(|(name, _signals)| *name == step)
        .map(|(_name, signals)| signals.iter().map(|signal| jstr(*signal)).collect())
        .unwrap_or_default()
}

/// The story's `(from_stage, to_stage)` transitions, as a set.
fn status_pairs(story: &Story) -> BTreeSet<(&'static str, &'static str)> {
    story
        .events
        .iter()
        .filter(|event| event.activity == "status_changed")
        .map(|event| {
            (
                normalize_stage(event.attr_str("from_status")),
                normalize_stage(event.attr_str("to_status")),
            )
        })
        .collect()
}

fn pair(stage_from: &'static str, stage_to: &'static str) -> (&'static str, &'static str) {
    (stage_from, stage_to)
}

fn has_merged(story: &Story, court: &Court) -> bool {
    story
        .prs
        .iter()
        .filter_map(|index| court.prs.get(*index))
        .any(|state| state.pr.state == "merged")
}

/// analysis.jira._story_step_clean: was this story clean at each step?
fn story_step_clean(
    story: &Story,
    court: &Court,
    facts: &std::collections::HashMap<String, PrFacts>,
) -> Vec<(&'static str, bool)> {
    let pairs = status_pairs(story);
    let started = first_status(story, "in_progress");
    let pointed_after_start = story
        .of("pointed")
        .iter()
        .any(|event| matches!(started, Some(start) if event.ts > start));
    let merged: Vec<&crate::model::PrState> = story
        .prs
        .iter()
        .filter_map(|index| court.prs.get(*index))
        .filter(|state| state.pr.state == "merged")
        .collect();
    let review_clean = !merged.is_empty()
        && merged.iter().all(|state| {
            facts
                .get(state.pr.object_id.as_str())
                .map(|entry| entry.rounds == 0)
                .unwrap_or(true)
        });
    vec![
        (
            "refine",
            !pairs.contains(&pair("ready", "backlog")) && !pointed_after_start,
        ),
        (
            "develop",
            !pairs.contains(&pair("in_review", "in_progress")),
        ),
        ("review", review_clean),
        (
            "verify",
            !pairs.contains(&pair("in_verification", "in_progress"))
                && !pairs.contains(&pair("done", "ready")),
        ),
    ]
}

/// analysis.jira._step_available: does the store carry the falsifying signals?
fn step_available(step: &str, cohort: &[&Story], court: &Court) -> bool {
    if cohort.is_empty() {
        return false;
    }
    match step {
        "refine" => cohort.iter().any(|story| {
            status_pairs(story)
                .iter()
                .any(|(_from, to)| *to == "ready")
                || !story.of("pointed").is_empty()
        }),
        "develop" => cohort.iter().any(|story| {
            let pairs = status_pairs(story);
            pairs.contains(&pair("in_review", "in_progress"))
                || pairs.iter().any(|(_from, to)| *to == "in_review")
        }),
        "review" => cohort.iter().any(|story| has_merged(story, court)),
        "verify" => cohort.iter().any(|story| {
            let pairs = status_pairs(story);
            pairs.contains(&pair("done", "ready"))
                || pairs.iter().any(|(_from, to)| *to == "done")
        }),
        _ => false,
    }
}

fn product(values: &[Option<f64>]) -> f64 {
    let mut out = 1.0;
    for value in values {
        match value {
            Some(value) => out *= value,
            None => return 0.0,
        }
    }
    out
}

/// analysis.jira.first_pass_yield.
pub fn first_pass_yield(
    court: &Court,
    sub: &Substrate,
    data: &crate::jira::JiraData,
    calendar: Option<&Calendar>,
    window: (i64, i64),
    implied: &Json,
) -> Json {
    let all_facts = sub.facts_for(court, calendar);
    let mut cohort: Vec<&Story> = Vec::new();
    for story in crate::jira::cohort(data, window) {
        let cycle = match sub.cycles.get(&story.key) {
            Some(cycle) => cycle,
            None => continue,
        };
        let begin = cycle.get("created");
        let done = cycle.get("done");
        let completed = match (begin, done) {
            (Some(begin), Some(done)) => done > begin,
            _ => false,
        };
        if completed {
            cohort.push(story);
        }
    }
    let n = cohort.len() as i64;
    let no_pr = cohort
        .iter()
        .filter(|story| !has_merged(story, court))
        .count() as i64;
    let clean: std::collections::HashMap<String, Vec<(&'static str, bool)>> = cohort
        .iter()
        .map(|story| {
            (
                story.key.clone(),
                story_step_clean(story, court, all_facts),
            )
        })
        .collect();
    let mut steps: Vec<Json> = Vec::new();
    let mut rates: Vec<Option<f64>> = Vec::new();
    for (step, label, step_window) in YIELD_STEPS {
        let available = step_available(step, &cohort, court);
        let (members, step_n): (Vec<&Story>, i64) = if step == "review" {
            let members: Vec<&Story> = cohort
                .iter()
                .filter(|story| has_merged(story, court))
                .copied()
                .collect();
            let count = members.len() as i64;
            (members, count)
        } else {
            (cohort.clone(), n)
        };
        let bounced: Vec<String> = members
            .iter()
            .filter(|story| {
                !clean
                    .get(&story.key)
                    .and_then(|entry| {
                        entry
                            .iter()
                            .find(|(name, _value)| *name == step)
                            .map(|(_name, value)| *value)
                    })
                    .unwrap_or(false)
            })
            .map(|story| story.key.clone())
            .collect();
        let clean_n = step_n - bounced.len() as i64;
        let hidden = step_n < MIN_DELIVERIES;
        let rate = if available && !hidden && step_n != 0 {
            Some(pyr(clean_n as f64 / step_n as f64, 3))
        } else {
            None
        };
        rates.push(rate);
        let mut entry = jobject();
        entry
            .set("id", jstr(step))
            .set("label", jstr(label))
            .set("window", jstr(step_window))
            .set(
                "clean_n",
                if available {
                    Json::from(clean_n)
                } else {
                    Json::Null
                },
            )
            .set("n", Json::from(step_n))
            .set("rate", jopt_float(rate))
            .set("available", Json::from(available))
            .set("unfalsifiable", Json::from(!available))
            .set("rate_hidden", Json::from(hidden && available))
            .set("signals", Json::Array(signals_of(step)))
            .set(
                "items",
                Json::Array(bounced.iter().cloned().map(Json::from).collect()),
            );
        if !available {
            let signals = signals_of(step)
                .iter()
                .filter_map(|value| value.as_str().map(|text| text.to_string()))
                .collect::<Vec<String>>()
                .join(", ");
            entry.set(
                "note",
                Json::from(format!(
                    "no {step} signal in this store: the transitions that would \
make it unclean ({signals}) do not occur"
                )),
            );
        } else if hidden {
            entry.set(
                "note",
                Json::from(format!(
                    "{step_n} deliveries — too few for a rate (minimum {MIN_DELIVERIES})"
                )),
            );
        } else if bounced.is_empty() && step_n != 0 {
            entry.set("note", jstr(ZERO_LOOPBACK_NOTE));
        }
        steps.push(entry);
    }
    let all_rated = rates.iter().all(|rate| rate.is_some());
    let rolled = if n >= MIN_DELIVERIES && all_rated {
        Some(pyr(product(&rates), 3))
    } else {
        None
    };
    let unavailable: Vec<(&'static str, &'static str)> = YIELD_STEPS
        .iter()
        .filter(|(step, _label, _window)| !step_available(step, &cohort, court))
        .map(|(step, label, _window)| (*step, *label))
        .collect();
    let clean_joint = if unavailable.is_empty() {
        Some(
            cohort
                .iter()
                .filter(|story| {
                    clean
                        .get(&story.key)
                        .map(|entry| entry.iter().all(|(_name, value)| *value))
                        .unwrap_or(false)
                })
                .count() as i64,
        )
    } else {
        None
    };
    let rolled_reason = if rolled.is_none() {
        if unavailable.iter().any(|(step, _label)| *step == "review") {
            Some(String::from(
                "Rolled %C&A is unavailable because Reviewed is not measured in \
this store (no merged PRs)",
            ))
        } else if !unavailable.is_empty() {
            let labels: Vec<&str> = unavailable.iter().map(|(_step, label)| *label).collect();
            Some(format!(
                "Rolled %C&A is unavailable because {} {} not measured in this store",
                labels.join(", "),
                if labels.len() == 1 { "is" } else { "are" }
            ))
        } else if n < MIN_DELIVERIES {
            Some(format!(
                "{n} deliveries — too few for a rate (minimum {MIN_DELIVERIES})"
            ))
        } else {
            None
        }
    } else {
        None
    };
    let joint_rate = match clean_joint {
        Some(clean_joint) if n != 0 => Some(pyr(clean_joint as f64 / n as f64, 3)),
        _ => None,
    };
    // The lab-implied per-step yield is a warning threshold, not a measured
    // number: the server's policy-lab artefact supplies it (prd/62). An absent
    // or empty report states that no step is marked.
    let implied = if implied
        .as_object()
        .map(|object| !object.is_empty())
        .unwrap_or(false)
    {
        implied.clone()
    } else {
        let mut fallback = jobject();
        fallback
            .set("steps", jobject())
            .set("basis", jstr(IMPLIED_BASIS));
        fallback
    };
    let mut out = jobject();
    out.set("available", Json::from(!cohort.is_empty()))
        .set("cohort", jstr("completed stories"))
        .set("n", Json::from(n))
        .set("min_deliveries", Json::from(MIN_DELIVERIES))
        .set("steps", Json::Array(steps))
        .set("rolled", jopt_float(rolled))
        .set(
            "rolled_reason",
            match rolled_reason {
                Some(reason) => Json::from(reason),
                None => Json::Null,
            },
        )
        .set("clean_joint", jopt_int(clean_joint))
        .set("joint_rate", jopt_float(joint_rate))
        .set("no_pr", Json::from(no_pr))
        .set("basis", jstr(BASIS))
        .set(
            "note",
            crate::jira::note(
                data,
                "no STORY objects in this store: there is no pipeline to measure \
first-pass yield over",
                !cohort.is_empty(),
            ),
        );
    if rolled.is_some() {
        if let Some(clean_joint) = clean_joint {
            out.set(
                "note",
                Json::from(format!(
                    "only {clean_joint} of {n} stories went through without a loop-back"
                )),
            );
        }
    }
    out.set("implied", implied);
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Rolled %C&A is the product of the steps; a missing step is not 1.0.
    #[test]
    fn the_product_of_missing_rates_is_zero() {
        assert_eq!(product(&[Some(0.5), Some(0.5)]), 0.25);
        assert_eq!(product(&[Some(0.5), None]), 0.0);
        assert_eq!(product(&[]), 1.0);
    }
}
