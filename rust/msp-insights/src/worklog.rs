//! analysis.jira.worklog_cross_check: worklog hours vs the activity signal,
//! and the logging-delay distribution (prd/21 §4, prd/53 §3).

use std::collections::BTreeMap;

use chrono::Duration;

use crate::calendar::Calendar;
use crate::cycle::raw_hours;
use crate::facts;
use crate::jira::{self, JiraData};
use crate::json::*;
use crate::metrics::{self, py_sum, pyr};
use crate::model::Court;
use crate::substrate::Substrate;

pub const ACTIVE_PHASES: [&str; 2] = ["active", "rebasing"];
pub const LOG_DELAY_BUCKETS: [&str; 4] = ["same_day", "next_day", "within_week", "late"];
pub const WORKLOG_DELAY_TARGET_DAYS: f64 = 1.0;
pub const WORKLOG_LATE_SHARE_TARGET: f64 = 0.25;
pub const WORKLOG_RATIO_LOW: f64 = 0.5;
pub const WORKLOG_RATIO_HIGH: f64 = 2.0;

const TREND_NOTE: &str = "weekly buckets by the week the story started (Monday \
00:00 UTC, dense between the first and last story); correlation is the same points \
↔ logged-hours Pearson r over that week's stories (None when the week has fewer \
than three — a two-point r is ±1 by construction), and median_hours_per_point is \
the per-story logged ÷ points median; the last bucket is the most recent week";

const HEURISTIC: &str = "delay = worklog.created − worklog.started, bucketed by \
the ingest (same_day / next_day / within_week / late); 'logged a week late' is the \
late bucket (> 7 days) only, never within_week (2–7 d); active_hours is PR \
intervals in an active or rebasing phase, so a story with no PR adds nothing to \
the denominator; points_logged_correlation is Pearson r between a story's points \
and its logged hours — near zero means the logs do not measure effort";

/// analysis.jira._week_floor: the Monday 00:00 of `stamp`'s week.
fn week_floor(stamp: i64) -> i64 {
    const DAY_MICROS: i64 = 86_400_000_000;
    let day = stamp.div_euclid(DAY_MICROS);
    // 1970-01-01 was a Thursday, so Monday is index 3 with Monday = 0.
    let offset = (day + 3).rem_euclid(7);
    (day - offset) * DAY_MICROS
}

/// The week bucket's `%Y-%m-%d` label (its midnight, so the date is the prefix).
fn week_label(stamp: i64) -> String {
    let text = metrics::iso(stamp);
    text.chars().take(10).collect()
}

/// analysis.jira._size_key: an integral size written without a decimal tail.
fn size_key(points: f64) -> String {
    if points.fract() == 0.0 {
        format!("{}", points as i64)
    } else {
        format!("{points}")
    }
}

/// analysis.jira.worklog_cross_check.
pub fn worklog_cross_check(
    court: &Court,
    data: &JiraData,
    sub: &Substrate,
    calendar: Option<&Calendar>,
    window: (i64, i64),
) -> Json {
    let stories = jira::cohort(data, window);
    let mut buckets: BTreeMap<&'static str, i64> =
        LOG_DELAY_BUCKETS.iter().map(|name| (*name, 0)).collect();
    let mut delays_days: Vec<f64> = Vec::new();
    let mut logged_hours = 0.0;
    let mut worklogs = 0i64;
    let mut stories_with_worklogs = 0i64;
    let mut active_hours = 0.0;
    let mut stories_with_prs = 0i64;
    let mut rows: Vec<Vec<(String, Json)>> = Vec::new();
    let mut points_logged: Vec<(f64, f64)> = Vec::new();
    let mut points_active: Vec<(f64, f64)> = Vec::new();
    let mut timeline: Vec<(Option<i64>, f64, f64)> = Vec::new();
    for story in &stories {
        let entries = story.of("worklogged");
        if !entries.is_empty() {
            stories_with_worklogs += 1;
        }
        let mut story_hours = 0.0;
        let mut story_active = 0.0;
        let mut story_delays: Vec<f64> = Vec::new();
        let mut story_late = 0i64;
        for event in &entries {
            let seconds = event.attr_i64("time_spent_seconds").unwrap_or(0);
            story_hours += seconds as f64 / 3600.0;
            logged_hours += seconds as f64 / 3600.0;
            worklogs += 1;
            if let Some(bucket) = event.attr_str("log_delay_bucket") {
                if let Some(slot) = buckets.get_mut(bucket) {
                    *slot += 1;
                    if bucket == "late" {
                        story_late += 1;
                    }
                }
            }
            if let Some(delay) = event.attr_i64("log_delay_seconds") {
                let days = delay as f64 / 86400.0;
                delays_days.push(days);
                story_delays.push(days);
            }
        }
        if !entries.is_empty() {
            let mut row: Vec<(String, Json)> = Vec::new();
            row.push((String::from("kind"), jstr("story")));
            row.push((
                String::from("object_id"),
                Json::from(story.object_id.clone()),
            ));
            row.push((String::from("key"), Json::from(story.key.clone())));
            row.push((
                String::from("tickets"),
                Json::Array(vec![Json::from(story.key.clone())]),
            ));
            row.push((String::from("state"), jopt_str(story.state.clone())));
            row.push((
                String::from("worklogs"),
                Json::from(entries.len() as i64),
            ));
            row.push((
                String::from("logged_hours"),
                Json::from(pyr(story_hours, 2)),
            ));
            row.push((
                String::from("late_worklogs"),
                Json::from(story_late),
            ));
            row.push((
                String::from("mean_delay_days"),
                jopt_float(if story_delays.is_empty() {
                    None
                } else {
                    Some(pyr(
                        py_sum(story_delays.iter().copied())
                            / story_delays.len() as f64,
                        2,
                    ))
                }),
            ));
            row.push((
                String::from("affected"),
                Json::from(story_late > 0),
            ));
            rows.push(row);
        }
        if !story.prs.is_empty() {
            stories_with_prs += 1;
            for index in &story.prs {
                let state = match court.prs.get(*index) {
                    Some(state) => state,
                    None => continue,
                };
                for interval in &state.intervals {
                    if ACTIVE_PHASES.contains(&interval.phase.as_str()) {
                        active_hours += interval.hours();
                        story_active += interval.hours();
                    }
                }
            }
        }
        if !entries.is_empty() {
            if let Some(points) = story.points {
                let points = points as f64;
                points_logged.push((points, story_hours));
                points_active.push((points, story_active));
                timeline.push((story.start(), points, story_hours));
            }
        }
    }
    let xs: Vec<f64> = points_logged.iter().map(|(points, _hours)| *points).collect();
    let logged_ys: Vec<f64> = points_logged.iter().map(|(_points, hours)| *hours).collect();
    let active_ys: Vec<f64> = points_active.iter().map(|(_points, hours)| *hours).collect();
    let points_logged_r = facts::pearson(&xs, &logged_ys);
    let points_active_r = facts::pearson(&xs, &active_ys);

    let mut cycle_hours = 0.0;
    for story in &stories {
        let cycle = match sub.cycles.get(&story.key) {
            Some(cycle) => cycle,
            None => continue,
        };
        let begin = cycle.get("created");
        let end = cycle.get("done").or(Some(court.snapshot));
        if let (Some(begin), Some(end)) = (begin, end) {
            if end > begin {
                cycle_hours += raw_hours(calendar, cycle.person.as_deref(), begin, end);
            }
        }
    }

    let late = buckets.get("late").copied().unwrap_or(0);
    let untrusted_share = jira::share(late as f64, worklogs as f64);
    let ratio = if active_hours > 0.0 {
        Some(pyr(logged_hours / active_hours, 2))
    } else {
        None
    };
    let per_point_all: Vec<f64> = points_logged
        .iter()
        .filter(|(points, _hours)| *points > 0.0)
        .map(|(points, hours)| hours / points)
        .collect();

    // One bucket per story, keyed by the week it started; dense between the
    // first and the last week.
    let mut by_week: BTreeMap<i64, Vec<(f64, f64)>> = BTreeMap::new();
    for (start, points, hours) in &timeline {
        if let Some(start) = start {
            by_week.entry(week_floor(*start)).or_default().push((*points, *hours));
        }
    }
    let mut trend: Vec<Json> = Vec::new();
    if let (Some(first), Some(last)) = (by_week.keys().next().copied(), by_week.keys().next_back().copied()) {
        let last_week = last;
        let mut cursor = first;
        while cursor <= last_week {
            let entries: &[(f64, f64)] = by_week.get(&cursor).map(|entry| entry.as_slice()).unwrap_or(&[]);
            let per_point: Vec<f64> = entries
                .iter()
                .filter(|(points, _hours)| *points > 0.0)
                .map(|(points, hours)| hours / points)
                .collect();
            let week_correlation = if entries.len() >= 2 {
                facts::pearson(
                    &entries.iter().map(|(points, _hours)| *points).collect::<Vec<f64>>(),
                    &entries.iter().map(|(_points, hours)| *hours).collect::<Vec<f64>>(),
                )
            } else {
                None
            };
            let mut entry = jobject();
            entry
                .set("week_start", Json::from(metrics::iso(cursor)))
                .set(
                    "week_end",
                    Json::from(metrics::iso(
                        cursor + Duration::days(7).num_microseconds().unwrap_or(0),
                    )),
                )
                .set("label", Json::from(week_label(cursor)))
                .set("stories", Json::from(entries.len() as i64))
                .set(
                    "logged_hours",
                    // CPython: sum([]) is the int 0, so round(0, 2) stays an
                    // int; a week with stories sums floats and stays a float.
                    if entries.is_empty() {
                        Json::from(0)
                    } else {
                        Json::from(pyr(
                            py_sum(entries.iter().map(|(_points, hours)| *hours)),
                            2,
                        ))
                    },
                )
                .set("correlation", jopt_float(week_correlation))
                .set(
                    "median_hours_per_point",
                    jopt_float(metrics::median(&per_point)),
                )
                .set(
                    "median_logged_hours",
                    jopt_float(metrics::median(
                        &entries.iter().map(|(_points, hours)| *hours).collect::<Vec<f64>>(),
                    )),
                )
                .set("current", Json::from(cursor == last_week));
            trend.push(entry);
            cursor += Duration::days(7).num_microseconds().unwrap_or(0);
        }
    }

    let mut points_sizes: Vec<f64> = points_logged.iter().map(|(points, _hours)| *points).collect();
    points_sizes.sort_by(|left, right| left.partial_cmp(right).unwrap_or(std::cmp::Ordering::Equal));
    points_sizes.dedup();
    let mut logged_by_points = jobject();
    for points in &points_sizes {
        let values: Vec<f64> = points_logged
            .iter()
            .filter(|(size, _hours)| size == points)
            .map(|(_size, hours)| *hours)
            .collect();
        logged_by_points.set(&size_key(*points), jopt_float(metrics::median(&values)));
    }

    rows.sort_by(|left, right| {
        let affected = |row: &Vec<(String, Json)>| -> bool {
            matches!(row_value(row, "affected"), Some(Json::Bool(true)))
        };
        let late = |row: &Vec<(String, Json)>| -> i64 {
            row_value(row, "late_worklogs")
                .and_then(|value| value.as_i64())
                .unwrap_or(0)
        };
        let delay = |row: &Vec<(String, Json)>| -> f64 {
            row_value(row, "mean_delay_days")
                .and_then(|value| value.as_f64())
                .unwrap_or(0.0)
        };
        let key = |row: &Vec<(String, Json)>| -> String {
            match row_value(row, "key") {
                Some(Json::String(text)) => text.clone(),
                _ => String::new(),
            }
        };
        (!affected(left), -late(left))
            .cmp(&(!affected(right), -late(right)))
            .then(
                (-delay(left))
                    .partial_cmp(&(-delay(right)))
                    .unwrap_or(std::cmp::Ordering::Equal),
            )
            .then(key(left).cmp(&key(right)))
    });

    let mut buckets_json = jobject();
    let mut shares_json = jobject();
    for name in LOG_DELAY_BUCKETS {
        let count = buckets.get(name).copied().unwrap_or(0);
        buckets_json.set(name, Json::from(count));
        shares_json.set(name, Json::from(jira::share(count as f64, worklogs as f64)));
    }
    let mut out = jobject();
    out.set("available", Json::from(worklogs > 0))
        .set("stories", Json::from(stories.len() as i64))
        .set(
            "stories_with_worklogs",
            Json::from(stories_with_worklogs),
        )
        .set("stories_with_prs", Json::from(stories_with_prs))
        .set("worklogs", Json::from(worklogs))
        .set("logged_hours", Json::from(pyr(logged_hours, 2)))
        .set("active_hours", Json::from(pyr(active_hours, 2)))
        .set("cycle_hours", Json::from(pyr(cycle_hours, 2)))
        .set("logged_to_active_ratio", jopt_float(ratio))
        .set(
            "logged_to_cycle_ratio",
            jopt_float(if cycle_hours > 0.0 {
                Some(pyr(logged_hours / cycle_hours, 2))
            } else {
                None
            }),
        )
        .set("points_logged_correlation", jopt_float(points_logged_r))
        .set("points_logged_n", Json::from(points_logged.len() as i64))
        .set("points_active_correlation", jopt_float(points_active_r))
        .set("points_active_n", Json::from(points_active.len() as i64))
        .set(
            "median_logged_hours",
            jopt_float(metrics::median(&logged_ys)),
        )
        .set(
            "median_hours_per_point",
            jopt_float(metrics::median(&per_point_all)),
        )
        .set("logged_by_points", logged_by_points)
        .set("trend", Json::Array(trend))
        .set("trend_note", jstr(TREND_NOTE))
        .set("buckets", buckets_json)
        .set("bucket_shares", shares_json)
        .set("late_share", Json::from(untrusted_share))
        .set(
            "untrusted_hours",
            Json::from(pyr(logged_hours * untrusted_share, 2)),
        )
        .set(
            "mean_delay_days",
            jopt_float(if delays_days.is_empty() {
                None
            } else {
                Some(pyr(
                    py_sum(delays_days.iter().copied()) / delays_days.len() as f64,
                    2,
                ))
            }),
        )
        .set(
            "median_delay_days",
            jopt_float(metrics::median(&delays_days)),
        )
        .set(
            "p90_delay_days",
            jopt_float(metrics::p90(&delays_days)),
        )
        .set("delay_target_days", Json::from(WORKLOG_DELAY_TARGET_DAYS))
        .set("late_share_target", Json::from(WORKLOG_LATE_SHARE_TARGET))
        .set("ratio_low", Json::from(WORKLOG_RATIO_LOW))
        .set("ratio_high", Json::from(WORKLOG_RATIO_HIGH))
        .set("rows", rows_json(rows))
        .set("heuristic", jstr(HEURISTIC))
        .set(
            "note",
            jira::note(
                data,
                "no 'worklogged' event in this window",
                worklogs > 0,
            ),
        );
    out
}

fn row_value<'a>(row: &'a [(String, Json)], key: &str) -> Option<&'a Json> {
    row.iter()
        .find(|(name, _value)| name == key)
        .map(|(_name, value)| value)
}

fn rows_json(rows: Vec<Vec<(String, Json)>>) -> Json {
    Json::Array(rows.into_iter().map(jobject_of).collect())
}

#[cfg(test)]
mod tests {
    use super::*;

    /// analysis.jira._week_floor: the Monday 00:00 of the stamp's week, so a
    /// Thursday bucket starts on the Monday before it.
    #[test]
    fn week_floor_is_the_monday_before() {
        let thursday = chrono::NaiveDate::from_ymd_opt(2026, 11, 5)
            .unwrap()
            .and_hms_opt(13, 45, 0)
            .unwrap()
            .and_utc()
            .timestamp_micros();
        assert_eq!(metrics::iso(week_floor(thursday)), "2026-11-02T00:00:00Z");
        assert_eq!(week_label(week_floor(thursday)), "2026-11-02");
        // A Monday midnight is its own bucket, and stepping back a second lands
        // in the previous week.
        let monday = chrono::NaiveDate::from_ymd_opt(2026, 11, 2)
            .unwrap()
            .and_hms_opt(0, 0, 0)
            .unwrap()
            .and_utc()
            .timestamp_micros();
        assert_eq!(week_floor(monday), monday);
        assert_eq!(metrics::iso(week_floor(monday - 1)), "2026-10-26T00:00:00Z");
    }

    /// A size is a name: an integral point count is "1", never "1.0".
    #[test]
    fn size_keys_are_plain_numbers() {
        assert_eq!(size_key(1.0), "1");
        assert_eq!(size_key(13.0), "13");
        assert_eq!(size_key(2.5), "2.5");
    }
}
