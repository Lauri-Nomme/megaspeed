//! analysis/stability.py: the stability strip (prd/61) and the in-flight
//! story path its Little's Law sentence reads (analysis/aging.py).
//!
//! The strip is a projection of the court and the ticket layer: per bucket,
//! WIP at the end, throughput inside and arrivals inside; Theil–Sen slopes over
//! the settled buckets, Little's Law against the Kaplan–Meier median, and the
//! arrivals gap. The in-flight path is reduced to the only fact the strip
//! quotes from it: how many open items have no live PR (the `dead_items`
//! count), which is `len(replan(in_flight(court, data, "story")))`.

use chrono::Datelike;

use crate::calendar::Calendar;
use crate::cycle;
use crate::jira::{self, JiraData};
use crate::json::*;
use crate::metrics::{self, pyr};
use crate::model::{Court, Pr};
use crate::survival;
use crate::substrate::Substrate;

pub const MIN_BUCKETS: i64 = 4;
pub const WIP_SLOPE: f64 = 0.25;
pub const THROUGHPUT_SLOPE: f64 = 0.05;
pub const FILLING_RATIO: f64 = 2.0;
pub const DEAD_WIP_RATIO: f64 = 2.0;
pub const BUSINESS_HOURS_PER_WEEK: f64 = 40.0;

const WEEK_US: i64 = 7 * 86_400 * 1_000_000;
const MONTHS: [&str; 12] = [
    "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
];

struct Bound {
    start: i64,
    end: i64,
    exclusive_end: bool,
    in_progress: bool,
    sprint_id: Option<i64>,
    label: String,
}

fn floor_week(micros: i64) -> i64 {
    let naive = metrics::naive(micros);
    let days = naive.date().weekday().num_days_from_monday() as i64;
    let midnight = micros - micros.rem_euclid(86_400 * 1_000_000);
    midnight - days * 86_400 * 1_000_000
}

fn week_bounds(window: (i64, i64)) -> Vec<Bound> {
    let mut bounds = Vec::new();
    let mut cursor = floor_week(window.0);
    while cursor <= window.1 {
        let naive = metrics::naive(cursor);
        bounds.push(Bound {
            start: cursor,
            end: cursor + WEEK_US,
            exclusive_end: true,
            in_progress: cursor + WEEK_US > 0, // replaced below with the snapshot check
            sprint_id: None,
            label: format!(
                "{} {}",
                naive.day(),
                MONTHS[naive.month() as usize - 1]
            ),
        });
        cursor += WEEK_US;
    }
    bounds
}

fn sprint_label(row: &jira::SprintRow) -> String {
    if let Some(number) = row.sprint_no {
        if number >= 0 {
            return format!("S{number}");
        }
    }
    match row.id {
        Some(id) => format!("S{id}"),
        None => String::from("sprint"),
    }
}

fn sprint_bounds(court: &Court, data: &JiraData) -> Vec<Bound> {
    let mut bounds: Vec<Bound> = Vec::new();
    for row in &data.sprint_rows {
        let start = match row.start {
            Some(start) => start,
            None => continue,
        };
        if row.state.as_deref() == Some("future") || start > court.snapshot {
            continue;
        }
        let end = row.end.unwrap_or(court.snapshot);
        let closed = row.end.is_some();
        bounds.push(Bound {
            start,
            end,
            exclusive_end: false,
            in_progress: !closed,
            sprint_id: row.id,
            label: sprint_label(row),
        });
    }
    bounds.sort_by(|left, right| {
        (left.start, left.sprint_id.unwrap_or(0))
            .cmp(&(right.start, right.sprint_id.unwrap_or(0)))
    });
    bounds
}

struct Point {
    label: String,
    start: i64,
    end: i64,
    weeks: f64,
    wip: i64,
    throughput: i64,
    arrivals: i64,
    in_progress: bool,
    sprint_id: Option<i64>,
}

impl Point {
    fn json(&self) -> Json {
        let mut out = jobject();
        out.set("label", jstr(self.label.clone()))
            .set("start", jstr(metrics::iso(self.start)))
            .set("end", jstr(metrics::iso(self.end)))
            .set("weeks", Json::from(self.weeks))
            .set("wip", Json::from(self.wip))
            .set("throughput", Json::from(self.throughput))
            .set("arrivals", Json::from(self.arrivals))
            .set("in_progress", Json::from(self.in_progress));
        match self.sprint_id {
            Some(id) => out.set("sprint_id", Json::from(id)),
            None => out.set("sprint_id", Json::Null),
        };
        out
    }
}

fn series(court: &Court, window: (i64, i64), bounds: &[Bound]) -> Vec<Point> {
    let mut points = Vec::new();
    for bound in bounds {
        let low = bound.start.max(window.0);
        let high = bound.end.min(window.1);
        if high <= low && !(!bound.exclusive_end && high == low) {
            continue;
        }
        let end_inclusive = if bound.exclusive_end { high - 1 } else { high };
        let point = end_inclusive.min(court.snapshot);
        let mut wip = 0i64;
        let mut merged = 0i64;
        let mut arrivals = 0i64;
        for state in &court.prs {
            let pr: &Pr = &state.pr;
            if pr.created_ts <= point
                && (pr.closed_ts.is_none() || pr.closed_ts.unwrap() > point)
            {
                wip += 1;
            }
            if let Some(closed) = pr.closed_ts {
                if pr.state == "merged" && low <= closed && closed <= end_inclusive {
                    merged += 1;
                }
            }
            if low <= pr.created_ts && pr.created_ts <= end_inclusive {
                arrivals += 1;
            }
        }
        let weeks = (((high - low) as f64) / (WEEK_US as f64)).max(1.0 / 7.0);
        points.push(Point {
            label: bound.label.clone(),
            start: bound.start,
            end: high,
            weeks,
            wip,
            throughput: merged,
            arrivals,
            in_progress: bound.in_progress,
            sprint_id: bound.sprint_id,
        });
    }
    points
}

fn median(values: &[f64]) -> Option<f64> {
    if values.is_empty() {
        return None;
    }
    let mut ordered = values.to_vec();
    ordered.sort_by(|left, right| left.partial_cmp(right).unwrap_or(std::cmp::Ordering::Equal));
    let middle = ordered.len() / 2;
    if ordered.len() % 2 == 1 {
        Some(ordered[middle])
    } else {
        Some((ordered[middle - 1] + ordered[middle]) / 2.0)
    }
}

fn theil_sen(xs: &[f64], ys: &[f64]) -> Option<f64> {
    if xs.len() != ys.len() || xs.len() < 2 {
        return None;
    }
    let mut slopes = Vec::new();
    for i in 0..xs.len() {
        for j in i + 1..xs.len() {
            if xs[j] != xs[i] {
                slopes.push((ys[j] - ys[i]) / (xs[j] - xs[i]));
            }
        }
    }
    median(&slopes).map(|value| pyr(value, 3))
}

fn direction(slope: Option<f64>, threshold: f64) -> &'static str {
    match slope {
        None => "flat",
        Some(slope) if slope > threshold => "rising",
        Some(slope) if slope < -threshold => "falling",
        _ => "flat",
    }
}

fn classify(wip_slope: Option<f64>, throughput_slope: Option<f64>) -> (&'static str, &'static str) {
    let wip = match wip_slope {
        Some(value) => value,
        None => return ("insufficient", "no_slope"),
    };
    let throughput = throughput_slope.unwrap_or(0.0);
    if wip > WIP_SLOPE && throughput <= THROUGHPUT_SLOPE {
        return ("overload", "queue grows while exits do not");
    }
    if wip > WIP_SLOPE && throughput > THROUGHPUT_SLOPE && wip > FILLING_RATIO * throughput {
        return ("filling", "queue grows faster than the exit rate");
    }
    if wip.abs() <= WIP_SLOPE {
        return ("stable", "WIP is flat");
    }
    if wip < -WIP_SLOPE && throughput >= 0.0 {
        return ("draining", "queue shrinks while exits hold");
    }
    ("stable", "WIP and throughput grow together")
}

/// `len(replan(in_flight(court, data, "story")))`: the open items with no live
/// PR. Every such row is `dead` or `unobserved`, and `replan` keeps both; the
/// age only decides which word the row carries, not whether it is counted.
fn dead_items(court: &Court, data: &JiraData) -> i64 {
    let mut count = 0i64;
    for story in &data.stories {
        let cycle = cycle::build(story, court);
        if cycle.get("done").is_some() {
            continue;
        }
        let created = cycle.get("created").or_else(|| story.start());
        let entered = match created {
            Some(entered) if entered <= court.snapshot => entered,
            _ => continue,
        };
        let _ = entered;
        let open_prs = story
            .prs
            .iter()
            .filter(|index| {
                court
                    .prs
                    .get(**index)
                    .map(|state| state.pr.closed_ts.is_none())
                    .unwrap_or(false)
            })
            .count();
        if open_prs > 0 {
            continue;
        }
        count += 1;
    }
    count
}

fn little(
    court: &Court,
    calendar: Option<&Calendar>,
    data: &JiraData,
    window: (i64, i64),
    mean_wip: f64,
    mean_throughput: f64,
) -> Json {
    let implied = if mean_throughput > 0.0 {
        Some(mean_wip / mean_throughput)
    } else {
        None
    };
    let sub = Substrate::build(court, window, None);
    let km = survival::compute(court, &sub, calendar, window);
    let measured_hours = km.get("median_hours").and_then(|value| value.as_f64());
    let measured = measured_hours.map(|hours| hours / BUSINESS_HOURS_PER_WEEK);
    let ratio = match (implied, measured) {
        (Some(implied), Some(measured)) if measured > 0.0 => Some(implied / measured),
        _ => None,
    };
    let flag = if ratio.map(|ratio| ratio > DEAD_WIP_RATIO).unwrap_or(false) {
        "dead_wip"
    } else {
        "ok"
    };
    let dead = if flag == "dead_wip" {
        dead_items(court, data)
    } else {
        0
    };
    let note = if flag == "dead_wip" {
        let implied = implied.unwrap_or(0.0);
        let measured = measured.unwrap_or(0.0);
        let mut text = format!(
            "Little's Law implies {implied:.1} wk of cycle time but the measured \
             (Kaplan–Meier) median is {measured:.1} wk"
        );
        if dead > 0 {
            text.push_str(&format!(
                ": {dead} items have no live PR; they inflate WIP without ever departing."
            ));
        } else {
            text.push('.');
        }
        Json::from(text)
    } else {
        Json::Null
    };
    let mut out = jobject();
    out.set("implied_weeks", jopt_float(implied.map(|value| pyr(value, 2))))
        .set("measured_weeks", jopt_float(measured.map(|value| pyr(value, 2))))
        .set("ratio", jopt_float(ratio.map(|value| pyr(value, 2))))
        .set("flag", jstr(flag))
        .set("dead_items", Json::from(dead))
        .set("estimator", jstr("Kaplan–Meier"))
        .set("note", note);
    out
}

/// analysis.stability.payload.
pub fn payload(
    court: &Court,
    calendar: Option<&Calendar>,
    data: &JiraData,
    window: (i64, i64),
    bucket: &str,
) -> Result<Json, String> {
    let mut bounds = match bucket {
        "week" => {
            let mut bounds = week_bounds(window);
            for bound in bounds.iter_mut() {
                bound.in_progress = bound.end > court.snapshot;
            }
            bounds
        }
        "sprint" => sprint_bounds(court, data),
        other => return Err(format!("bucket must be one of ['sprint', 'week'], not {other:?}")),
    };
    bounds.sort_by(|left, right| (left.start, left.sprint_id.unwrap_or(0)).cmp(&(right.start, right.sprint_id.unwrap_or(0))));
    let points = series(court, window, &bounds);
    let settled: Vec<&Point> = points.iter().filter(|point| !point.in_progress).collect();
    let mut active: Vec<&Point> = settled.clone();
    let mut leading_empty = 0i64;
    while let Some(first) = active.first() {
        if first.wip != 0 || first.throughput != 0 || first.arrivals != 0 {
            break;
        }
        active.remove(0);
        leading_empty += 1;
    }
    let point_json = |point: &Point| point.json();
    if active.len() < MIN_BUCKETS as usize {
        let mut out = jobject();
        out.set("available", Json::from(false))
            .set("bucket", jstr(bucket))
            .set("flag", jstr("insufficient"))
            .set("refuses_forecast", Json::from(false))
            .set("buckets", Json::from(active.len() as i64))
            .set("min_buckets", Json::from(MIN_BUCKETS))
            .set("leading_empty", Json::from(leading_empty))
            .set(
                "points",
                Json::Array(points.iter().map(point_json).collect()),
            )
            .set(
                "note",
                jstr(format!(
                    "Stability needs at least {MIN_BUCKETS} settled {bucket} buckets; \
                     this window has {}.",
                    active.len()
                )),
            );
        return Ok(out);
    }

    let first = active[0].start;
    let xs: Vec<f64> = active
        .iter()
        .map(|point| (point.start - first) as f64 / WEEK_US as f64)
        .collect();
    let wip_values: Vec<f64> = active.iter().map(|point| point.wip as f64).collect();
    let throughput_values: Vec<f64> = active.iter().map(|point| point.throughput as f64).collect();
    let wip_slope = theil_sen(&xs, &wip_values);
    let throughput_slope = theil_sen(&xs, &throughput_values);
    let total_weeks = active.iter().map(|point| point.weeks).sum::<f64>().max(1.0);
    let mean_wip = wip_values.iter().sum::<f64>() / wip_values.len() as f64;
    let mean_throughput = throughput_values.iter().sum::<f64>() / total_weeks;
    let (flag, reason) = classify(wip_slope, throughput_slope);
    let ratio = match (wip_slope, throughput_slope) {
        (Some(wip), Some(throughput)) if throughput > 0.0 => Some(wip / throughput),
        _ => None,
    };
    let note = match flag {
        "overload" | "filling" => format!(
            "The queue is {}: WIP grows {:.1}× faster than throughput. Little's Law says \
             cycle time will rise; treat any cycle-time gain in this window with suspicion.",
            if flag == "overload" { "overloading" } else { "filling" },
            ratio.unwrap_or(0.0)
        ),
        "draining" => format!(
            "The queue is draining: WIP falls {:.1} items/wk while throughput holds at {:.1}/wk.",
            wip_slope.unwrap_or(0.0).abs(),
            mean_throughput
        ),
        _ => {
            if reason == "WIP is flat" {
                format!(
                    "WIP is stable ({:+.1} items/wk) against throughput {:.1}/wk; the queue \
                     is not the story.",
                    wip_slope.unwrap_or(0.0),
                    mean_throughput
                )
            } else {
                String::from(
                    "WIP and throughput grow together, so the queue is not growing relative \
                     to the exit rate; the absolute length is longer.",
                )
            }
        }
    };

    let arrivals: i64 = active.iter().map(|point| point.arrivals).sum();
    let departures: i64 = active.iter().map(|point| point.throughput).sum();
    let arrivals_per_week = arrivals as f64 / total_weeks;
    let gap = arrivals - departures;
    let mut cumulative = Vec::new();
    let mut running_arrivals = 0i64;
    let mut running_departures = 0i64;
    for point in &active {
        running_arrivals += point.arrivals;
        running_departures += point.throughput;
        let mut entry = jobject();
        entry
            .set("label", jstr(point.label.clone()))
            .set("gap", Json::from(running_arrivals - running_departures));
        cumulative.push(entry);
    }
    let gap_sentence = format!(
        "Arrivals {arrivals_per_week:.1}/wk vs departures {mean_throughput:.1}/wk \
         ({gap:+} item{}).",
        if gap != 1 { "s" } else { "" }
    );
    let little = little(court, calendar, data, window, mean_wip, mean_throughput);

    let mut wip = jobject();
    wip.set("slope_per_week", jopt_float(wip_slope))
        .set("from", Json::from(active[0].wip))
        .set("to", Json::from(active[active.len() - 1].wip))
        .set("mean", Json::from(pyr(mean_wip, 2)))
        .set("trend", jstr(direction(wip_slope, WIP_SLOPE)))
        .set("population", jstr("open PRs at the bucket end"));
    let mut throughput = jobject();
    throughput
        .set("slope_per_week", jopt_float(throughput_slope))
        .set("mean", Json::from(pyr(mean_throughput, 2)))
        .set("trend", jstr(direction(throughput_slope, THROUGHPUT_SLOPE)))
        .set("unit", jstr("PRs merged per week"));
    let mut arrivals_departures = jobject();
    arrivals_departures
        .set("arrivals_per_week", Json::from(pyr(arrivals_per_week, 2)))
        .set("departures_per_week", Json::from(pyr(mean_throughput, 2)))
        .set("gap_items", Json::from(gap))
        .set("sentence", jstr(gap_sentence))
        .set("cumulative", Json::Array(cumulative));
    let mut thresholds = jobject();
    thresholds
        .set("wip_slope_per_week", Json::from(WIP_SLOPE))
        .set("throughput_slope_per_week", Json::from(THROUGHPUT_SLOPE))
        .set("filling_ratio", Json::from(FILLING_RATIO))
        .set("dead_wip_ratio", Json::from(DEAD_WIP_RATIO));
    let mut window_json = jobject();
    window_json
        .set("start", jstr(metrics::iso(active[0].start)))
        .set("end", jstr(metrics::iso(active[active.len() - 1].end)));

    let mut out = jobject();
    out.set("available", Json::from(true))
        .set("bucket", jstr(bucket))
        .set("flag", jstr(flag))
        .set("reason", jstr(reason))
        .set("refuses_forecast", Json::from(flag == "overload"))
        .set("buckets", Json::from(active.len() as i64))
        .set("min_buckets", Json::from(MIN_BUCKETS))
        .set("leading_empty", Json::from(leading_empty))
        .set("wip", wip)
        .set("throughput", throughput)
        .set("little", little)
        .set("arrivals_departures", arrivals_departures)
        .set("thresholds", thresholds)
        .set(
            "points",
            Json::Array(points.iter().map(point_json).collect()),
        )
        .set("window", window_json)
        .set("note", jstr(note));
    Ok(out)
}
