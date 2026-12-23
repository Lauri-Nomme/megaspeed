//! analysis.jira.waiting_time_decomposition: where the cycle time goes, per
//! segment (prd/21 §1, prd/46 §1).
//!
//! Folds over the substrate's cycles: the boundaries, spans and touches are
//! derived once per story there, and this block prices the segments.

use std::collections::{BTreeMap, HashMap};

use crate::calendar::Calendar;
use crate::cycle::{bounds_for, label, raw_hours, segment_keys, Cycle};
use crate::jira::{self, first_status, JiraData};
use crate::json::Json;
use crate::metrics::{self, pyr};
use crate::model::Court;
use crate::substrate::Substrate;

pub const SEGMENT_TIE_POINTS: f64 = 1.0;

/// analysis.jira.uses_verification: does this store's workflow have the stage?
fn uses_verification(data: &JiraData) -> bool {
    data.stories
        .iter()
        .any(|story| first_status(story, "in_verification").is_some())
}

struct Segment {
    hours: f64,
    active_hours: f64,
    n: i64,
    missing: i64,
    inverted: i64,
    efficiencies: Vec<f64>,
    no_pr_open_hours: f64,
}

pub fn waiting_time_decomposition(
    court: &Court,
    sub: &Substrate,
    calendar: Option<&Calendar>,
    data: &JiraData,
    window: (i64, i64),
) -> Json {
    let stories = jira::cohort(data, window);
    let verification = uses_verification(data);
    let keys = segment_keys(verification);
    let mut segments: HashMap<&'static str, Segment> = keys
        .iter()
        .map(|key| {
            (
                *key,
                Segment {
                    hours: 0.0,
                    active_hours: 0.0,
                    n: 0,
                    missing: 0,
                    inverted: 0,
                    efficiencies: Vec::new(),
                    no_pr_open_hours: 0.0,
                },
            )
        })
        .collect();
    let mut missing_boundaries: BTreeMap<&'static str, i64> = BTreeMap::new();
    let mut rows: Vec<Json> = Vec::new();
    let mut cycle_total = 0.0;
    let mut clamped = 0i64;
    let mut decomposed = 0i64;
    let mut rounds_total = 0i64;
    let mut reopened_stories = 0i64;
    let mut out_of_order: Vec<String> = Vec::new();
    let mut per_story_largest: Vec<f64> = Vec::new();

    for story in &stories {
        let cycle: &Cycle = match sub.cycles.get(&story.key) {
            Some(cycle) => cycle,
            None => continue,
        };
        for name in &cycle.missing {
            *missing_boundaries.entry(*name).or_insert(0) += 1;
        }
        if cycle.reopens > 0 {
            reopened_stories += 1;
        }
        if cycle.out_of_order > 0 {
            out_of_order.push(story.key.clone());
        }
        let end = cycle.get("done").unwrap_or(court.snapshot);
        let begin = cycle.get("created");
        let person = cycle.person.as_deref();
        let cycle_hours = match begin {
            Some(begin) if end > begin => {
                pyr(raw_hours(calendar, person, begin, end), 2)
            }
            _ => 0.0,
        };
        cycle_total += cycle_hours;
        let mut segments_row: Vec<(&'static str, Json)> = Vec::new();
        let mut no_pr_row: Vec<(&'static str, Json)> = Vec::new();
        let mut measured = 0i64;
        for key in &keys {
            let (left, right) = bounds_for(key);
            let t1_raw = cycle.get(left);
            let t2_raw = cycle.get(right);
            let t1 = cycle.ordered_of(left).or(t1_raw);
            let t2 = cycle.ordered_of(right).or(t2_raw);
            let entry = match segments.get_mut(*key) {
                Some(entry) => entry,
                None => continue,
            };
            let (t1_raw, t2_raw) = match (t1_raw, t2_raw) {
                (Some(t1_raw), Some(t2_raw)) => (t1_raw, t2_raw),
                _ => {
                    entry.missing += 1;
                    segments_row.push((*key, Json::Null));
                    continue;
                }
            };
            if t2_raw < t1_raw {
                entry.inverted += 1;
            }
            let (t1, t2) = match (t1, t2) {
                (Some(t1), Some(t2)) => (t1, t2),
                _ => {
                    entry.missing += 1;
                    segments_row.push((*key, Json::Null));
                    continue;
                }
            };
            let elapsed = pyr(raw_hours(calendar, person, t1, t2), 2);
            let mut active = pyr(cycle.active_hours(calendar, t1, t2), 2);
            if active > elapsed {
                active = elapsed;
                clamped += 1;
            }
            let no_pr = pyr(
                metrics::py_sum(
                    cycle
                        .no_pr_open_spans(t1, t2)
                        .into_iter()
                        .map(|(low, high)| raw_hours(calendar, person, low, high)),
                ),
                2,
            );
            entry.hours += elapsed;
            entry.active_hours += active;
            entry.no_pr_open_hours += no_pr;
            entry.n += 1;
            if elapsed > 0.0 {
                entry.efficiencies.push(pyr(active / elapsed, 4));
            }
            segments_row.push((*key, Json::Float(elapsed)));
            if no_pr != 0.0 {
                no_pr_row.push((*key, Json::Float(no_pr)));
            }
            measured += 1;
        }
        if measured > 0 {
            decomposed += 1;
        }
        let mut row = Json::object();
        row.set("key", Json::Str(story.key.clone()))
            .set("cycle_hours", Json::Float(cycle_hours))
            .set(
                "segments",
                Json::Object(
                    segments_row
                        .into_iter()
                        .map(|(key, value)| (key.to_string(), value))
                        .collect(),
                ),
            );
        if !no_pr_row.is_empty() {
            row.set(
                "no_pr_open",
                Json::Object(
                    no_pr_row
                        .into_iter()
                        .map(|(key, value)| (key.to_string(), value))
                        .collect(),
                ),
            );
        }
        rows.push(row);
        rounds_total += cycle.rounds;
    }

    let total_hours = pyr(
        metrics::py_sum(keys.iter().map(|key| {
            segments.get(key).map(|entry| entry.hours).unwrap_or(0.0)
        })),
        2,
    );
    let mut out_segments: Vec<(&'static str, Json)> = Vec::new();
    for key in &keys {
        let entry = match segments.get(*key) {
            Some(entry) => entry,
            None => continue,
        };
        let hours = pyr(entry.hours, 2);
        let active = pyr(entry.active_hours, 2);
        let no_pr_open_hours = pyr(entry.no_pr_open_hours, 2);
        let mut out = Json::object();
        out.set("label", Json::Str(label(key).to_string()))
            .set("hours", Json::Float(hours))
            .set("share", Json::Float(jira::share(hours, total_hours)))
            .set("active_hours", Json::Float(active))
            .set(
                "efficiency",
                if hours > 0.0 {
                    Json::Float(pyr(active / hours, 4))
                } else {
                    Json::Null
                },
            )
            .set(
                "median_efficiency",
                Json::opt_float(metrics::median_digits(&entry.efficiencies, 4)),
            )
            .set("no_pr_open_hours", Json::Float(no_pr_open_hours))
            .set(
                "no_pr_open_share",
                Json::Float(jira::share(entry.no_pr_open_hours, hours)),
            )
            .set("n", Json::Int(entry.n))
            .set("missing", Json::Int(entry.missing))
            .set("inverted", Json::Int(entry.inverted))
            .set(
                "bounds",
                Json::Array(vec![
                    Json::str(bounds_for(key).0),
                    Json::str(bounds_for(key).1),
                ]),
            );
        out_segments.push((*key, out));
    }
    let hours_of_key = |key: &str| -> f64 {
        out_segments
            .iter()
            .find(|(name, _value)| *name == key)
            .and_then(|(_name, value)| value.get("hours"))
            .and_then(|value| match value {
                Json::Float(hours) => Some(*hours),
                _ => None,
            })
            .unwrap_or(0.0)
    };
    let mut largest = keys[0];
    for key in &keys {
        if (hours_of_key(key), *key) >= (hours_of_key(largest), largest) {
            largest = key;
        }
    }
    let mut runners: Vec<&'static str> = keys
        .iter()
        .filter(|key| **key != largest)
        .copied()
        .collect();
    runners.sort_by(|left, right| {
        hours_of_key(right)
            .partial_cmp(&hours_of_key(left))
            .unwrap_or(std::cmp::Ordering::Equal)
            .then(left.cmp(right))
    });
    let runner_up = runners.first().copied();
    let largest_share = jira::share(hours_of_key(largest), total_hours);
    let runner_share = runner_up.map(|key| jira::share(hours_of_key(key), total_hours));
    let tie_points = runner_share.map(|share| pyr((largest_share - share) * 100.0, 2));
    let tied = tie_points.map(|points| points <= SEGMENT_TIE_POINTS).unwrap_or(false);

    for row in rows.iter_mut() {
        let largest_hours = row
            .get("segments")
            .and_then(|segments| match segments {
                Json::Object(entries) => entries
                    .iter()
                    .find(|(key, _value)| *key == largest)
                    .and_then(|(_key, value)| match value {
                        Json::Float(hours) => Some(*hours),
                        _ => None,
                    }),
                _ => None,
            });
        row.set(
            "largest_hours",
            match largest_hours {
                Some(hours) => Json::Float(hours),
                None => Json::Null,
            },
        );
        let affected = matches!(largest_hours, Some(hours) if hours != 0.0);
        row.set("affected", Json::Bool(affected));
        if let Some(hours) = largest_hours {
            if hours != 0.0 {
                per_story_largest.push(hours);
            }
        }
    }

    let mut examples: Vec<(String, f64)> = Vec::new();
    for row in &rows {
        let key = match row.get("key") {
            Some(Json::Str(key)) => key.clone(),
            _ => continue,
        };
        let hours = match row.get("largest_hours") {
            Some(Json::Float(hours)) if *hours != 0.0 => *hours,
            _ => continue,
        };
        examples.push((key, hours));
    }
    examples.sort_by(|left, right| {
        right
            .1
            .partial_cmp(&left.1)
            .unwrap_or(std::cmp::Ordering::Equal)
            .then(left.0.cmp(&right.0))
    });
    let largest_examples: Vec<Json> = examples
        .iter()
        .take(5)
        .map(|(key, _hours)| Json::Str(key.clone()))
        .collect();

    let available = segments.values().any(|entry| entry.n > 0);
    let mut out = Json::object();
    out.set("available", Json::Bool(available))
        .set("stories", Json::Int(stories.len() as i64))
        .set("stories_decomposed", Json::Int(decomposed))
        .set(
            "segments",
            Json::Object(
                out_segments
                    .iter()
                    .map(|(key, value)| (key.to_string(), value.clone()))
                    .collect(),
            ),
        )
        .set(
            "order",
            Json::Array(keys.iter().map(|key| Json::str(*key)).collect()),
        )
        .set("total_hours", Json::Float(total_hours))
        .set("cycle_hours", Json::Float(pyr(cycle_total, 2)))
        .set(
            "explained_share",
            Json::Float(jira::share(total_hours, cycle_total)),
        )
        .set("out_of_order_stories", Json::Int(out_of_order.len() as i64))
        .set(
            "out_of_order_examples",
            Json::Array({
                let mut keys_out: Vec<String> = out_of_order.clone();
                keys_out.sort();
                keys_out.into_iter().take(5).map(Json::Str).collect()
            }),
        )
        .set("largest", Json::str(largest))
        .set("largest_label", Json::str(label(largest)))
        .set("largest_hours", Json::Float(hours_of_key(largest)))
        .set("largest_share", Json::Float(largest_share))
        .set(
            "largest_efficiency",
            out_segments
                .iter()
                .find(|(key, _value)| *key == largest)
                .and_then(|(_key, value)| value.get("efficiency").cloned())
                .unwrap_or(Json::Null),
        )
        .set(
            "runner_up",
            match runner_up {
                Some(key) => Json::str(key),
                None => Json::Null,
            },
        )
        .set(
            "runner_up_label",
            match runner_up {
                Some(key) => Json::str(label(key)),
                None => Json::Null,
            },
        )
        .set(
            "runner_up_hours",
            match runner_up {
                Some(key) => Json::Float(hours_of_key(key)),
                None => Json::Null,
            },
        )
        .set(
            "runner_up_share",
            Json::opt_float(runner_share),
        )
        .set("tie_points", Json::opt_float(tie_points))
        .set("tie_threshold_points", Json::Float(SEGMENT_TIE_POINTS))
        .set("tied", Json::Bool(tied))
        .set(
            "largest_per_story_hours",
            Json::opt_float(metrics::median(&per_story_largest)),
        )
        .set(
            "largest_per_story_mean_hours",
            if per_story_largest.is_empty() {
                Json::Null
            } else {
                Json::Float(pyr(
                    metrics::py_sum(per_story_largest.iter().copied())
                        / per_story_largest.len() as f64,
                    2,
                ))
            },
        )
        .set(
            "largest_per_story_basis",
            Json::str("median across the stories that measured it"),
        )
        .set(
            "largest_examples",
            Json::Array(largest_examples),
        )
        .set("review_rounds", Json::Int(rounds_total))
        .set("reopened_stories", Json::Int(reopened_stories))
        .set("reopens", Json::Int(reopened_stories))
        .set(
            "no_pr_open_hours",
            Json::Float(pyr(
                metrics::py_sum(
                    out_segments
                        .iter()
                        .filter_map(|(_key, value)| value.get("no_pr_open_hours"))
                        .filter_map(|value| match value {
                            Json::Float(hours) => Some(*hours),
                            _ => None,
                        }),
                ),
                2,
            )),
        )
        .set(
            "missing_boundaries",
            Json::Object(
                missing_boundaries
                    .iter()
                    .map(|(name, count)| (name.to_string(), Json::Int(*count)))
                    .collect(),
            ),
        )
        .set("clamped", Json::Int(clamped))
        .set("hours_mode", Json::str(court.hours_mode()))
        .set("rows", Json::Array(rows))
        .set(
            "heuristic",
            Json::str(
                "created → ready = created to the first status → ready, falling back \
to the first 'pointed' event (the estimate refinement produces); ready → sprint = \
that same ready boundary to the first 'sprint_added'; in progress / done = the \
status *stage* transitions (the Jira category when no [jira.stages] map is \
configured); in review / in verification bound the review and QA waits when the \
workflow map names those stages; PR open / first review / approval / merge come \
from the story's PRs via PR.ticket_keys. A segment needs both boundaries, \
otherwise it is counted as missing",
            ),
        )
        .set(
            "efficiency_note",
            Json::Str(format!(
                "active = measured work spans inside the segment (PR intervals with \
commits/pushes, worklog durations) plus {} h per touch (status change, re-point, \
sprint move, comment, approval), clamped to the segment; elapsed is business \
hours of the story assignee's calendar",
                crate::cycle::TOUCH_HOURS
            )),
        )
        .set(
            "note",
            crate::jira::note(data, "no story in this window had two measurable boundaries, so no segment could be priced", available),
        );
    out
}
