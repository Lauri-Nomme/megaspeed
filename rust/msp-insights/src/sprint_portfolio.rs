//! analysis.jira.sprints' per-sprint facts, `/api/digest/sprints`' portfolio
//! assembly, and trend's sprint-bucket cycle columns.
//!
//! The route was the slowest left (465 ms at 1882) because the portfolio ran
//! the sprint lens over every story, then walked the store twice for the two
//! cycle-metric trends. All three are derived here, over the same court and
//! ticket layer: the sprint membership and outcome, the per-sprint scope and
//! `done_by_end` counts, the delivered-by-issue-type split, the cycle
//! median/p85 of the PRs opened in each sprint's own band, and the calendar
//! length/clock/cohort labels the row carries. The digest's envelope (answer,
//! kpis, caveats) stays Python.

use std::collections::{BTreeMap, HashMap, HashSet};

use chrono::{DateTime, NaiveDate};

use crate::calendar::Calendar;
use crate::jira::{self, JiraData, SprintRow, Story, StoryEvent};
use crate::json::*;
use crate::metrics::{self, pyr};
use crate::model::Court;
use crate::substrate::Substrate;

/// analysis.trend.METRICS["cycle_median"]["definition"], kept verbatim: the
/// payload quotes it, so the two must be one string.
const CYCLE_DEFINITION: &str = "median PR open → merged hours over the PRs \
opened in the bucket — the same cycle time as the headline";

/// analysis.digest.sprint_stamp: an ISO instant, a date-only plan at 00:00.
/// The sprint lens's own `_sprint_datetime` puts a date-only plan at 16:00; the
/// digest's window helper does not, and the two numbers travel separately.
fn parse_stamp(text: Option<&str>) -> Option<i64> {
    let text = text?.trim();
    if text.is_empty() {
        return None;
    }
    if text.len() == 10 {
        if let Ok(date) = chrono::NaiveDate::parse_from_str(text, "%Y-%m-%d") {
            return Some(date.and_hms_opt(0, 0, 0)?.and_utc().timestamp_micros());
        }
    }
    let normalised = text.replace('Z', "+00:00");
    if let Ok(parsed) = chrono::DateTime::parse_from_rfc3339(&normalised) {
        return Some(parsed.naive_local().and_utc().timestamp_micros());
    }
    for format in ["%Y-%m-%dT%H:%M:%S%.f", "%Y-%m-%d %H:%M:%S%.f", "%Y-%m-%dT%H:%M:%S"] {
        if let Ok(parsed) = chrono::NaiveDateTime::parse_from_str(text, format) {
            return Some(parsed.and_utc().timestamp_micros());
        }
    }
    None
}

fn utc_date(micros: i64) -> NaiveDate {
    DateTime::from_timestamp_micros(micros)
        .map(|value| value.naive_utc().date())
        .unwrap_or_default()
}

/// analysis.digest.sprint_state.
fn sprint_state(band: &crate::sprint_lens::Band, snapshot: i64) -> &'static str {
    let raw = band.state.as_deref().unwrap_or("").to_lowercase();
    match raw.as_str() {
        "future" => return "future",
        "active" => return "active",
        "closed" => return "closed",
        _ => {}
    }
    if let Some(start) = band.start {
        if start > snapshot {
            return "future";
        }
    }
    if band.closed || band.end.is_some() {
        return "closed";
    }
    if band.open {
        return "active";
    }
    "unknown"
}

/// analysis.digest.sprint_window: the planned window, the actual close and the
/// length the sprint ran.
struct Length {
    start: Option<i64>,
    end: Option<i64>,
    planned_end: Option<i64>,
    closed_on: Option<i64>,
    calendar_days: Option<i64>,
    business_days: Option<i64>,
}

fn sprint_window(
    calendar: Option<&Calendar>,
    band: &crate::sprint_lens::Band,
    state: &str,
) -> Length {
    let start = band.start;
    let planned = parse_stamp(band.planned_end.as_deref());
    let stored_end = band.end;
    let ran_to = match state {
        "closed" => stored_end.or(band.band_end),
        "future" => planned.or(stored_end),
        _ => band.band_end.or(planned).or(stored_end),
    };
    let planned_to = planned.or(stored_end);
    let length_days = match (start, ran_to) {
        (Some(start), Some(end)) if end >= start => {
            Some((utc_date(end) - utc_date(start)).num_days() + 1)
        }
        _ => None,
    };
    let business_days = match (calendar, start, ran_to) {
        (Some(calendar), Some(start), Some(end)) if end >= start => {
            Some(calendar.working_days(None, utc_date(start), utc_date(end)))
        }
        _ => None,
    };
    Length {
        start,
        end: planned_to,
        planned_end: planned,
        closed_on: match state {
            "closed" => stored_end,
            _ => None,
        },
        calendar_days: length_days,
        business_days,
    }
}

/// analysis.digest.sprint_clock_block.
fn clock_block(snapshot: i64, state: &str, length: &Length) -> Json {
    let closed = state == "closed";
    let mut labels = jobject();
    labels
        .set(
            "kpis",
            jstr(if closed { "as of close" } else { "as of snapshot" }),
        )
        .set(
            "rows",
            jstr(if closed { "as of now" } else { "as of snapshot" }),
        )
        .set("at_risk_now", jstr("as of now"));
    let mut out = jobject();
    out.set("as_of", jstr(metrics::iso(snapshot)))
        .set("basis", jstr(if closed { "close" } else { "snapshot" }))
        .set("labels", labels);
    if closed {
        out.set("closed_at", jopt_str(length.closed_on.map(metrics::iso)));
    }
    out
}

/// analysis.digest.sprint_cohorts: the population each number counted.
fn sprint_cohorts(state: &str) -> Json {
    let closed = state == "closed";
    let basis = if closed { "close" } else { "snapshot" };
    let mut in_sprint = jobject();
    in_sprint
        .set("dimension", jstr("sprint_member"))
        .set("basis", jstr(basis));
    let mut in_sprint_now = jobject();
    in_sprint_now
        .set("dimension", jstr("sprint_current"))
        .set("basis", jstr("snapshot"));
    let mut done = jobject();
    done.set("dimension", jstr("sprint_member"))
        .set(
            "state",
            jstr(if closed { "state_at_close" } else { "state_now" }),
        )
        .set("basis", jstr(basis));
    let mut at_risk = jobject();
    at_risk
        .set("dimension", jstr("state_now"))
        .set("basis", jstr("snapshot"))
        .set("label", jstr("as of now"));
    let mut out = jobject();
    out.set("in_sprint", in_sprint)
        .set("in_sprint_now", in_sprint_now)
        .set("done", done)
        .set("at_risk_now", at_risk);
    out
}

/// server/app._sprint_portfolio: the comparison rows, one per sprint.
///
/// `bands_in_window` applies server/app._sprint_bands_in_window: the route that
/// filters its lens to the requested window passes the same set here, so the
/// rows, `rows_total` and the active band describe the bands the caller kept.
/// The digest sends the whole store and leaves it off.
pub fn portfolio(
    court: &Court,
    sub: &Substrate,
    calendar: Option<&Calendar>,
    data: &JiraData,
    window: (i64, i64),
    bands_in_window: bool,
) -> Json {
    let snapshot = court.snapshot;
    let (start, end) = window;

    // One derivation, two payloads: the lens builds the bands (membership,
    // scope, outcomes, length outliers); the portfolio reads them.
    let facts = crate::sprint::SprintFacts::build(data, court);
    let mut bands: Vec<crate::sprint_lens::Band> =
        crate::sprint_lens::bands(court, calendar, data, &facts);
    // server/app._sprint_bands_in_window, for the route that had already
    // filtered its lens: a band belongs when it had started by the window's end
    // and had not ended before its start. A dateless band belongs to no window,
    // and a future sprint with no stories never ran in one.
    if bands_in_window {
        let (low, high) = window;
        bands.retain(|band| {
            let began = match band.start {
                Some(began) => began,
                None => return false,
            };
            if band.state.as_deref() == Some("future") && band.story_count == 0 {
                return false;
            }
            if began > high {
                return false;
            }
            match band.band_end {
                Some(finished) if finished < low => false,
                _ => true,
            }
        });
    }

    // The delivered population, split by the store's own issue type.
    let mut delivered: HashMap<i64, BTreeMap<String, i64>> = HashMap::new();
    for story in &data.stories {
        let outcome = match facts.outcomes.get(&story.key) {
            Some(outcome) => outcome,
            None => continue,
        };
        let done = match outcome.done_at {
            Some(done) if outcome.delivered => done,
            _ => continue,
        };
        let kind = story
            .issue_type
            .as_deref()
            .unwrap_or("unknown")
            .to_lowercase();
        for band in &bands {
            let (low, high) = match (band.band_start, band.band_end) {
                (Some(low), Some(high)) => (low, high),
                _ => continue,
            };
            if !(low < done && done <= high) {
                continue;
            }
            *delivered
                .entry(band.sprint_id)
                .or_default()
                .entry(kind.clone())
                .or_insert(0) += 1;
        }
    }

    // trend's sprint buckets for the two cycle columns, clipped to the window
    // the way `trend` clips them. One fold per sprint carries both.
    let mut cycle_p50: HashMap<i64, (Option<f64>, i64)> = HashMap::new();
    let mut cycle_p85: HashMap<i64, (Option<f64>, i64)> = HashMap::new();
    for row in &data.sprint_rows {
        let id = match row.id {
            Some(id) => id,
            None => continue,
        };
        let begin = match row.start {
            Some(begin) => begin,
            None => continue,
        };
        if row.state.as_deref() == Some("future") || begin > snapshot {
            continue;
        }
        let low = begin.max(start);
        let high = row.end.unwrap_or(snapshot).min(end);
        if high < low {
            continue;
        }
        let (median, p85, n) =
            crate::rules::cycle_summary(court, sub, calendar, (low, high));
        cycle_p50.insert(id, (median, n));
        cycle_p85.insert(id, (p85, n));
    }

    // The lens order: by start, then id (an object-less band sorts last; the
    // rows skip it, having no score).
    let ordered: Vec<&crate::sprint_lens::Band> = bands.iter().collect();

    // prd/100 §4: the sprint in flight is the active band, or (a store whose
    // scrape lost the state) the state-less open one that started by now.
    let active = ordered
        .iter()
        .find(|band| band.state.as_deref() == Some("active"))
        .map(|band| band.sprint_id)
        .or_else(|| {
            ordered
                .iter()
                .find(|band| {
                    band.open
                        && band
                            .state
                            .as_deref()
                            .map(|state| state.is_empty())
                            .unwrap_or(true)
                        && band.start.unwrap_or(end) <= end
                })
                .map(|band| band.sprint_id)
        });

    let mut rows: Vec<Json> = Vec::new();
    let mut kinds: HashSet<String> = HashSet::new();
    for band in &ordered {
        let score = match band.start {
            Some(score) => score,
            None => continue,
        };
        if score > end || band.band_end.map(|band_end| band_end < start).unwrap_or(false) {
            continue;
        }
        let state = sprint_state(band, snapshot);
        let length = sprint_window(calendar, band, state);
        let closed = state == "closed";
        let throughput = delivered.get(&band.sprint_id).cloned().unwrap_or_default();
        let total: i64 = throughput.values().sum();
        for kind in throughput.keys() {
            kinds.insert(kind.clone());
        }
        // An absent trend point (its bucket fell outside the window) is null,
        // the Python's `cycle.get("value")` on `{}`; a present point carries
        // its own `n`, which may be zero.
        let p50 = cycle_p50.get(&band.sprint_id).copied();
        let p85 = cycle_p85.get(&band.sprint_id).copied();
        let mut row = jobject();
        row.set("sprint_id", Json::from(band.sprint_id))
            .set("label", jstr(&band.label))
            .set("sprint_no", jopt_int(band.sprint_no))
            .set("state", jstr(state))
            .set("current", Json::from(Some(band.sprint_id) == active))
            .set("start", jopt_str(length.start.map(metrics::iso)))
            .set("end", jopt_str(length.end.map(metrics::iso)))
            .set("closed_on", jopt_str(length.closed_on.map(metrics::iso)))
            .set("calendar_days", jopt_int(length.calendar_days))
            .set("business_days", jopt_int(length.business_days))
            .set("in_sprint", Json::from(band.story_count))
            .set("in_sprint_now", Json::from(band.current_count))
            .set("committed", Json::from(band.committed))
            .set("adopted", Json::from(band.adopted))
            .set("done", Json::from(band.done_by_end))
            .set("done_points", Json::from(band.done_points))
            .set("carry_in", Json::from(band.carried_in.len() as i64))
            .set(
                "carry_out",
                if closed {
                    Json::from(band.carried_out.len() as i64)
                } else {
                    Json::Null
                },
            )
            .set("cycle_p50", jopt_float(p50.and_then(|point| point.0)))
            .set("cycle_p50_n", jopt_int(p50.map(|point| point.1)))
            .set("cycle_p85", jopt_float(p85.and_then(|point| point.0)))
            .set("cycle_p85_n", jopt_int(p85.map(|point| point.1)))
            .set(
                "throughput",
                {
                    let mut value = jobject();
                    for (kind, count) in &throughput {
                        value.set(kind, Json::from(*count));
                    }
                    value
                },
            )
            .set("throughput_total", Json::from(total))
            .set("clock", clock_block(snapshot, state, &length))
            .set("cohorts", sprint_cohorts(state));
        rows.push(row);
    }
    rows.sort_by(|left, right| {
        let key = |row: &Json| {
            (
                match row.get("start") {
                    Some(Json::String(start)) => start.clone(),
                    _ => String::new(),
                },
                row.get("sprint_id").and_then(|value| value.as_i64()).unwrap_or(0),
            )
        };
        key(left).cmp(&key(right))
    });
    let total = rows.len() as i64;
    let mut window_days = (end - start) as f64 / 1e6 / 86400.0;
    if window_days < 0.0 {
        window_days = 0.0;
    }
    let mut kinds: Vec<String> = kinds.into_iter().collect();
    kinds.sort();
    let mut out = jobject();
    out.set("basis", jstr("as of snapshot"))
        .set("sorted", jstr("start"))
        .set("current", jopt_int(active))
        .set(
            "window",
            {
                let mut value = jobject();
                value
                    .set("start", jstr(metrics::iso(start)))
                    .set("end", jstr(metrics::iso(end)))
                    .set("days", Json::from(pyr(window_days, 1)));
                value
            },
        )
        .set(
            "cohorts",
            {
                let mut value = jobject();
                value
                    .set(
                        "in_sprint",
                        jstr("sprint_member (any story attached during the sprint)"),
                    )
                    .set(
                        "in_sprint_now",
                        jstr("sprint_current (the sprint the story is in today)"),
                    )
                    .set(
                        "done",
                        jstr("sprint_member, state at close (closed) / at snapshot (active)"),
                    )
                    .set("at_risk_now", jstr("state_now, as of now"));
                value
            },
        )
        .set("cycle_definition", jstr(CYCLE_DEFINITION))
        .set(
            "throughput_definition",
            jstr("stories delivered inside the sprint's own band (Jira done with \
no open PR), split by the store's issue type"),
        )
        .set(
            "kinds",
            Json::Array(kinds.into_iter().map(Json::from).collect()),
        )
        .set("rows", Json::Array(rows))
        .set("rows_total", Json::from(total));
    out
}
