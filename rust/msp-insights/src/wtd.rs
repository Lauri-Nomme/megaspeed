//! analysis.jira.waiting_time_decomposition: where the cycle time goes, per
//! segment (prd/21 §1, prd/46 §1).
//!
//! Folds over the substrate's cycles: the boundaries, spans and touches are
//! derived once per story there, and this block prices the segments.

use std::collections::{BTreeMap, HashMap};

use crate::calendar::Calendar;
use crate::cycle::{bounds_for, label, raw_hours, segment_keys, Cycle};
use crate::jira::{self, first_status, JiraData};
use crate::json::*;
use crate::metrics::{self, pyr};
use crate::rowpipe;
use crate::model::Court;
use crate::substrate::Substrate;
use crate::stats;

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

/// One story's decomposition row source.
struct WtdSource<'a> {
    key: &'a str,
    cycle_hours: f64,
    segments: Json,
    no_pr_open: Option<Json>,
    largest_hours: Option<f64>,
    affected: bool,
}

struct Wtd<'a> {
    segments: HashMap<&'static str, Segment>,
    keys: Vec<&'static str>,
    missing_boundaries: BTreeMap<&'static str, i64>,
    stories: i64,
    cycle_total: f64,
    clamped: i64,
    decomposed: i64,
    rounds_total: i64,
    reopened_stories: i64,
    out_of_order: Vec<String>,
    per_story_largest: Vec<f64>,
    sources: Vec<WtdSource<'a>>,
}

/// The segment hours the block reports, rounded the same way its table is.
fn segment_hours(segments: &HashMap<&'static str, Segment>, key: &str) -> f64 {
    pyr(segments.get(key).map(|entry| entry.hours).unwrap_or(0.0), 2)
}

fn largest_segment(
    segments: &HashMap<&'static str, Segment>,
    keys: &[&'static str],
) -> &'static str {
    let mut largest = keys[0];
    for key in keys {
        if (segment_hours(segments, key), *key) >= (segment_hours(segments, largest), largest) {
            largest = key;
        }
    }
    largest
}

fn fold_wtd<'a>(
    court: &'a Court,
    sub: &Substrate,
    calendar: Option<&Calendar>,
    data: &'a JiraData,
    window: (i64, i64),
) -> Wtd<'a> {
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
    let mut sources: Vec<WtdSource<'a>> = Vec::new();
    let mut cycle_total = 0.0;
    let mut clamped = 0i64;
    let mut decomposed = 0i64;
    let mut rounds_total = 0i64;
    let mut reopened_stories = 0i64;
    let mut out_of_order: Vec<String> = Vec::new();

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
            segments_row.push((*key, Json::from(elapsed)));
            if no_pr != 0.0 {
                no_pr_row.push((*key, Json::from(no_pr)));
            }
            measured += 1;
        }
        if measured > 0 {
            decomposed += 1;
        }
        sources.push(WtdSource {
            key: &story.key,
            cycle_hours,
            segments: jobject_of(
                segments_row
                    .into_iter()
                    .map(|(key, value)| (key.to_string(), value))
                    .collect(),
            ),
            no_pr_open: if no_pr_row.is_empty() {
                None
            } else {
                Some(jobject_of(
                    no_pr_row
                        .into_iter()
                        .map(|(key, value)| (key.to_string(), value))
                        .collect(),
                ))
            },
            largest_hours: None,
            affected: false,
        });
        rounds_total += cycle.rounds;
    }

    // `largest` needs the completed segment table; the row's `largest_hours`
    // and `affected` are derived exactly as the block's tail does.
    let largest = largest_segment(&segments, &keys);
    let mut per_story_largest: Vec<f64> = Vec::new();
    for source in &mut sources {
        let largest_hours = source
            .segments
            .get(largest)
            .and_then(|value| value.as_f64());
        source.largest_hours = largest_hours;
        source.affected = matches!(largest_hours, Some(hours) if hours != 0.0);
        if let Some(hours) = largest_hours {
            if hours != 0.0 {
                per_story_largest.push(hours);
            }
        }
    }
    Wtd {
        segments,
        keys,
        missing_boundaries,
        stories: stories.len() as i64,
        cycle_total,
        clamped,
        decomposed,
        rounds_total,
        reopened_stories,
        out_of_order,
        per_story_largest,
        sources,
    }
}

fn wtd_block(court: &Court, data: &JiraData, fold: &Wtd<'_>) -> Json {
    let segments = &fold.segments;
    let keys = fold.keys.clone();
    let missing_boundaries = &fold.missing_boundaries;
    let cycle_total = fold.cycle_total;
    let clamped = fold.clamped;
    let decomposed = fold.decomposed;
    let rounds_total = fold.rounds_total;
    let reopened_stories = fold.reopened_stories;
    let out_of_order = &fold.out_of_order;
    let per_story_largest = &fold.per_story_largest;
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
        let mut out = jobject();
        out.set("label", Json::from(label(key).to_string()))
            .set("hours", Json::from(hours))
            .set("share", Json::from(stats::share(hours, total_hours)))
            .set("active_hours", Json::from(active))
            .set(
                "efficiency",
                if hours > 0.0 {
                    Json::from(pyr(active / hours, 4))
                } else {
                    Json::Null
                },
            )
            .set(
                "median_efficiency",
                jopt_float(stats::median_digits(&entry.efficiencies, 4)),
            )
            .set("no_pr_open_hours", Json::from(no_pr_open_hours))
            .set(
                "no_pr_open_share",
                Json::from(stats::share(entry.no_pr_open_hours, hours)),
            )
            .set("n", Json::from(entry.n))
            .set("missing", Json::from(entry.missing))
            .set("inverted", Json::from(entry.inverted))
            .set(
                "bounds",
                Json::Array(vec![
                    jstr(bounds_for(key).0),
                    jstr(bounds_for(key).1),
                ]),
            );
        out_segments.push((*key, out));
    }
    let hours_of_key = |key: &str| -> f64 {
        out_segments
            .iter()
            .find(|(name, _value)| *name == key)
            .and_then(|(_name, value)| value.get("hours"))
            .and_then(|value| value.as_f64())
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
    let largest_share = stats::share(hours_of_key(largest), total_hours);
    let runner_share = runner_up.map(|key| stats::share(hours_of_key(key), total_hours));
    let tie_points = runner_share.map(|share| pyr((largest_share - share) * 100.0, 2));
    let tied = tie_points.map(|points| points <= SEGMENT_TIE_POINTS).unwrap_or(false);

    let mut examples: Vec<(String, f64)> = Vec::new();
    for source in &fold.sources {
        if let Some(hours) = source.largest_hours {
            if hours != 0.0 {
                examples.push((source.key.to_string(), hours));
            }
        }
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
        .map(|(key, _hours)| Json::from(key.clone()))
        .collect();

    let available = segments.values().any(|entry| entry.n > 0);
    let mut out = jobject();
    out.set("available", Json::from(available))
        .set("stories", Json::from(fold.stories))
        .set("stories_decomposed", Json::from(decomposed))
        .set(
            "segments",
            jobject_of(
                out_segments
                    .iter()
                    .map(|(key, value)| (key.to_string(), value.clone()))
                    .collect(),
            ),
        )
        .set(
            "order",
            Json::Array(keys.iter().map(|key| jstr(*key)).collect()),
        )
        .set("total_hours", Json::from(total_hours))
        .set("cycle_hours", Json::from(pyr(cycle_total, 2)))
        .set(
            "explained_share",
            Json::from(stats::share(total_hours, cycle_total)),
        )
        .set("out_of_order_stories", Json::from(out_of_order.len() as i64))
        .set(
            "out_of_order_examples",
            Json::Array({
                let mut keys_out: Vec<String> = out_of_order.clone();
                keys_out.sort();
                keys_out.into_iter().take(5).map(Json::from).collect()
            }),
        )
        .set("largest", jstr(largest))
        .set("largest_label", jstr(label(largest)))
        .set("largest_hours", Json::from(hours_of_key(largest)))
        .set("largest_share", Json::from(largest_share))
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
                Some(key) => jstr(key),
                None => Json::Null,
            },
        )
        .set(
            "runner_up_label",
            match runner_up {
                Some(key) => jstr(label(key)),
                None => Json::Null,
            },
        )
        .set(
            "runner_up_hours",
            match runner_up {
                Some(key) => Json::from(hours_of_key(key)),
                None => Json::Null,
            },
        )
        .set(
            "runner_up_share",
            jopt_float(runner_share),
        )
        .set("tie_points", jopt_float(tie_points))
        .set("tie_threshold_points", Json::from(SEGMENT_TIE_POINTS))
        .set("tied", Json::from(tied))
        .set(
            "largest_per_story_hours",
            jopt_float(stats::median_rounded2(per_story_largest)),
        )
        .set(
            "largest_per_story_mean_hours",
            if per_story_largest.is_empty() {
                Json::Null
            } else {
                Json::from(pyr(
                    metrics::py_sum(per_story_largest.iter().copied())
                        / per_story_largest.len() as f64,
                    2,
                ))
            },
        )
        .set(
            "largest_per_story_basis",
            jstr("median across the stories that measured it"),
        )
        .set(
            "largest_examples",
            Json::Array(largest_examples),
        )
        .set("review_rounds", Json::from(rounds_total))
        .set("reopened_stories", Json::from(reopened_stories))
        .set("reopens", Json::from(reopened_stories))
        .set(
            "no_pr_open_hours",
            Json::from(pyr(
                metrics::py_sum(
                    out_segments
                        .iter()
                        .filter_map(|(_key, value)| value.get("no_pr_open_hours"))
                        .filter_map(|value| value.as_f64()),
                ),
                2,
            )),
        )
        .set(
            "missing_boundaries",
            jobject_of(
                missing_boundaries
                    .iter()
                    .map(|(name, count)| (name.to_string(), Json::from(*count)))
                    .collect(),
            ),
        )
        .set("clamped", Json::from(clamped))
        .set("hours_mode", jstr(court.hours_mode()))
        .set(
            "heuristic",
            jstr(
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
            Json::from(format!(
                "active = measured work spans inside the segment (PR intervals with \
commits/pushes, worklog durations) plus {} h per touch (status change, re-point, \
sprint move, comment, approval), clamped to the segment; elapsed is business \
hours of the story assignee's calendar",
                crate::thresholds::TOUCH_HOURS
            )),
        )
        .set(
            "note",
            crate::jira::note(data, "no story in this window had two measurable boundaries, so no segment could be priced", available),
        );
    out
}

fn wtd_rows(fold: &Wtd<'_>) -> Json {
    let mut rows: Vec<Json> = Vec::new();
    for source in &fold.sources {
        let mut row = jobject();
        row.set("key", jstr(source.key))
            .set("cycle_hours", Json::from(source.cycle_hours))
            .set("segments", source.segments.clone());
        if let Some(no_pr_open) = &source.no_pr_open {
            row.set("no_pr_open", no_pr_open.clone());
        }
        row.set(
            "largest_hours",
            match source.largest_hours {
                Some(hours) => Json::from(hours),
                None => Json::Null,
            },
        )
        .set("affected", Json::from(source.affected));
        rows.push(row);
    }
    Json::Array(rows)
}

pub fn waiting_time_decomposition(
    court: &Court,
    sub: &Substrate,
    calendar: Option<&Calendar>,
    data: &JiraData,
    window: (i64, i64),
) -> Json {
    let fold = fold_wtd(court, sub, calendar, data, window);
    let mut out = wtd_block(court, data, &fold);
    out.set("rows", wtd_rows(&fold));
    out
}

/// The push producer: one fields-only story item per decomposed story, in the
/// block's insertion order.
pub fn waiting_time_decomposition_streamed(
    court: &Court,
    sub: &Substrate,
    calendar: Option<&Calendar>,
    data: &JiraData,
    window: (i64, i64),
    cap: usize,
) -> (Json, rowpipe::RowSet) {
    let fold = fold_wtd(court, sub, calendar, data, window);
    let out = wtd_block(court, data, &fold);
    let mut rows = rowpipe::RowSet::new(cap);
    let mut wire: Vec<rowpipe::SortTerm<'_>> = Vec::with_capacity(1);
    for (seq, source) in fold.sources.iter().enumerate() {
        let fields: Vec<(rowpipe::FieldId, rowpipe::Scalar<'_>)> = vec![
            (rowpipe::FieldId::Key, rowpipe::Scalar::Str(source.key)),
            (
                rowpipe::FieldId::CycleHours,
                rowpipe::Scalar::F64(source.cycle_hours),
            ),
            (
                rowpipe::FieldId::Segments,
                rowpipe::Scalar::Value(&source.segments),
            ),
        ];
        let mut fields = fields;
        if let Some(no_pr_open) = &source.no_pr_open {
            fields.push((
                rowpipe::FieldId::NoPrOpen,
                rowpipe::Scalar::Value(no_pr_open),
            ));
        }
        fields.push((
            rowpipe::FieldId::LargestHours,
            match source.largest_hours {
                Some(hours) => rowpipe::Scalar::F64(hours),
                None => rowpipe::Scalar::Null,
            },
        ));
        fields.push((
            rowpipe::FieldId::Affected,
            rowpipe::Scalar::Bool(source.affected),
        ));
        wire.clear();
        wire.push(rowpipe::SortTerm::I64(seq as i64));
        rowpipe::feed_fields(
            &mut rows,
            source.key,
            source.largest_hours.unwrap_or(0.0),
            source.affected,
            rowpipe::Scope::Team,
            &wire,
            &fields,
            seq as u64,
        );
    }
    (out, rows)
}
