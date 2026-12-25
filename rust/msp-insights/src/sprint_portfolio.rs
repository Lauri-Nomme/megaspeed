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

/// analysis.trend.sprint_bounds: a sprint's measured band, active → snapshot.
struct Band {
    sprint_id: i64,
    sprint_no: Option<i64>,
    state: Option<String>,
    start: Option<i64>,
    end: Option<i64>,
    planned_end: Option<String>,
    band_start: Option<i64>,
    band_end: Option<i64>,
    open: bool,
    closed: bool,
    stories: i64,
    current_stories: i64,
    committed: i64,
    adopted: i64,
    done_by_end: i64,
    done_points: i64,
    carried_in: i64,
    carried_out: i64,
}

impl Band {
    /// analysis.jira._empty_sprint_row, the fields the portfolio reads.
    fn from_row(row: &SprintRow, snapshot: i64) -> Option<Band> {
        let sprint_id = row.id?;
        let start = row.start;
        let end = row.end;
        let future = row.state.as_deref() == Some("future")
            || start.map(|start| start > snapshot).unwrap_or(false);
        let band_end = match start {
            None => None,
            Some(start) => match end {
                Some(end) => Some(end),
                // prd/68 F-02: a future sprint's band is its plan, never
                // start → snapshot.
                None if future => parse_planned(row.planned_end.as_deref())
                    .filter(|planned| *planned > start),
                None => Some(snapshot),
            },
        };
        Some(Band {
            sprint_id,
            sprint_no: row.sprint_no,
            state: row.state.clone(),
            start,
            end,
            planned_end: row.planned_end.clone(),
            band_start: start,
            band_end,
            open: end.is_none() && row.state.as_deref() != Some("future"),
            closed: false,
            stories: 0,
            current_stories: 0,
            committed: 0,
            adopted: 0,
            done_by_end: 0,
            done_points: 0,
            carried_in: 0,
            carried_out: 0,
        })
    }
}

/// analysis.jira._sprint_id: `SPRINT:PROJ#3` -> `3`.
fn sprint_id_of(object_id: &str) -> Option<i64> {
    object_id
        .split_once('#')
        .and_then(|(_head, rest)| rest.parse::<i64>().ok())
}

/// analysis.jira.event_sprint_id: the attribute, else the SPRINT object link.
fn event_sprint_id(event: &StoryEvent) -> Option<i64> {
    if let Some(sid) = event.attr_i64("sprint_id") {
        return Some(sid);
    }
    for linked in &event.sprints {
        if let Some(found) = sprint_id_of(linked) {
            return Some(found);
        }
    }
    None
}

/// analysis.jira._sprint_datetime: an ISO instant, or a date-only plan at
/// 16:00 (the store's convention for a sprint's planned end).
fn parse_planned(text: Option<&str>) -> Option<i64> {
    let text = text?.trim();
    if text.is_empty() {
        return None;
    }
    if text.len() == 10 {
        if let Ok(date) = NaiveDate::parse_from_str(text, "%Y-%m-%d") {
            return Some(date.and_hms_opt(16, 0, 0)?.and_utc().timestamp_micros());
        }
    }
    let normalised = text.replace('Z', "+00:00");
    if let Ok(parsed) = DateTime::parse_from_rfc3339(&normalised) {
        return Some(parsed.naive_local().and_utc().timestamp_micros());
    }
    for format in ["%Y-%m-%dT%H:%M:%S%.f", "%Y-%m-%d %H:%M:%S%.f", "%Y-%m-%dT%H:%M:%S"] {
        if let Ok(parsed) = chrono::NaiveDateTime::parse_from_str(text, format) {
            return Some(parsed.and_utc().timestamp_micros());
        }
    }
    None
}

/// analysis.digest.sprint_stamp: an ISO instant, a date-only plan at 00:00.
/// The sprint lens's own `_sprint_datetime` puts a date-only plan at 16:00; the
/// digest's window helper does not, and the two numbers travel separately.
fn parse_stamp(text: Option<&str>) -> Option<i64> {
    let text = text?.trim();
    if text.is_empty() {
        return None;
    }
    if text.len() == 10 {
        if let Ok(date) = NaiveDate::parse_from_str(text, "%Y-%m-%d") {
            return Some(date.and_hms_opt(0, 0, 0)?.and_utc().timestamp_micros());
        }
    }
    let normalised = text.replace('Z', "+00:00");
    if let Ok(parsed) = DateTime::parse_from_rfc3339(&normalised) {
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

/// analysis.jira._membership: the sprints a story was committed to, and the one
/// it is attached to now.
struct Membership {
    sprints: Vec<i64>,
    current: Option<i64>,
}

fn membership(story: &Story) -> Membership {
    let mut adds: Vec<(i64, i64)> = Vec::new();
    let mut removes: HashMap<i64, i64> = HashMap::new();
    for event in story
        .events
        .iter()
        .filter(|event| event.activity == "sprint_added")
    {
        if let Some(sid) = event_sprint_id(event) {
            adds.push((event.ts, sid));
        }
    }
    for event in story
        .events
        .iter()
        .filter(|event| event.activity == "sprint_removed")
    {
        if let Some(sid) = event_sprint_id(event) {
            let entry = removes.entry(sid).or_insert(event.ts);
            *entry = (*entry).max(event.ts);
        }
    }
    let mut sprints: Vec<i64> = Vec::new();
    for (_ts, sid) in &adds {
        if !sprints.contains(sid) {
            sprints.push(*sid);
        }
    }
    let mut current: Option<i64> = None;
    for (ts, sid) in &adds {
        if let Some(removed) = removes.get(sid) {
            if *removed > *ts {
                continue;
            }
        }
        current = Some(*sid);
    }
    Membership { sprints, current }
}

/// analysis.jira._added_at_start: `at_start`, or an add on the start day.
fn added_at_start(story: &Story, sid: i64, starts: &HashMap<i64, Option<i64>>) -> bool {
    let start = starts.get(&sid).copied().flatten();
    for event in story
        .events
        .iter()
        .filter(|event| event.activity == "sprint_added")
    {
        if event_sprint_id(event) != Some(sid) {
            continue;
        }
        if event.attributes.at_start.unwrap_or(false) {
            return true;
        }
        return match start {
            Some(start) => utc_date(event.ts) <= utc_date(start),
            None => false,
        };
    }
    false
}

/// analysis.jira._done_at: the first done status, else a done object's close.
fn done_at(story: &Story) -> Option<i64> {
    jira::first_status(story, "done").or_else(|| {
        if story.state.as_deref() == Some("done") {
            story.closed
        } else {
            None
        }
    })
}

/// analysis.jira.story_unmerged_prs: the story has a PR still open.
fn has_open_pr(court: &Court, story: &Story) -> bool {
    story
        .prs
        .iter()
        .any(|index| court.prs[*index].pr.closed_ts.is_none())
}

/// One story's sprint facts, derived once for the scope counts and the
/// delivered population.
struct StoryFacts<'a> {
    story: &'a Story,
    sprints: Vec<i64>,
    current: Option<i64>,
    done_at: Option<i64>,
    delivered: bool,
    per: Vec<(i64, &'static str)>,
}

/// analysis.digest.sprint_state.
fn sprint_state(band: &Band, snapshot: i64) -> &'static str {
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
    band: &Band,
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
            Some(calendar.working_days(utc_date(start), utc_date(end)))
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

/// analysis.jira.sprint_label, from the number the store parsed.
fn sprint_label(sprint_no: Option<i64>, sprint_id: i64) -> String {
    match sprint_no {
        Some(number) if number >= 0 => format!("S{number}"),
        _ => format!("S{sprint_id}"),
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

    // Sprint objects and their outcome boundaries.
    let mut starts: HashMap<i64, Option<i64>> = HashMap::new();
    let mut boundaries: HashMap<i64, (Option<i64>, bool)> = HashMap::new();
    let mut bands: HashMap<i64, Band> = HashMap::new();
    let mut band_order: Vec<i64> = Vec::new();
    for row in &data.sprint_rows {
        if let Some(id) = row.id {
            starts.insert(id, row.start);
            let boundary = row.end.or(Some(snapshot));
            boundaries.insert(id, (boundary, row.end.is_some() || row.state.as_deref() == Some("closed")));
            if let Some(band) = Band::from_row(row, snapshot) {
                bands.insert(id, band);
                band_order.push(id);
            }
        }
    }
    for band in bands.values_mut() {
        if let Some((_boundary, closed)) = boundaries.get(&band.sprint_id) {
            band.closed = *closed;
        }
    }

    // One pass over the stories: membership, done, delivered.
    let mut stories: Vec<StoryFacts<'_>> = Vec::with_capacity(data.stories.len());
    for story in &data.stories {
        let membership = membership(story);
        let done = done_at(story);
        let delivered = done.is_some() && !has_open_pr(court, story);
        let mut per: Vec<(i64, &'static str)> = Vec::with_capacity(membership.sprints.len());
        for sid in &membership.sprints {
            let verdict = match boundaries.get(sid) {
                Some((None, _)) => "unknown",
                Some((Some(boundary), _)) => match done {
                    None => "never",
                    Some(done) if done <= *boundary => "by_end",
                    Some(_) => "late",
                },
                None => "unknown",
            };
            per.push((*sid, verdict));
        }
        stories.push(StoryFacts {
            story,
            current: membership.current,
            sprints: membership.sprints,
            done_at: done,
            delivered,
            per,
        });
    }

    // The lens' per-sprint scope and outcome counts.
    for facts in &stories {
        let points = facts.story.points.unwrap_or(0);
        for (index, sid) in facts.sprints.iter().enumerate() {
            let row = match bands.get_mut(sid) {
                Some(row) => row,
                None => continue,
            };
            row.stories += 1;
            if facts.current == Some(*sid) {
                row.current_stories += 1;
            }
            if added_at_start(facts.story, *sid, &starts) {
                row.committed += 1;
            } else {
                row.adopted += 1;
            }
            let verdict = facts
                .per
                .iter()
                .find(|(id, _verdict)| id == sid)
                .map(|(_id, verdict)| *verdict)
                .unwrap_or("unknown");
            let closed = boundaries.get(sid).map(|(_, closed)| *closed).unwrap_or(false);
            match verdict {
                "by_end" if !facts.delivered => {}
                "by_end" => {
                    row.done_by_end += 1;
                    row.done_points += points;
                }
                "late" | "never" => {
                    if closed {
                        row.carried_out += 1;
                    }
                }
                _ => {}
            }
            if index > 0 {
                let previous = facts.sprints[index - 1];
                let previous_closed = boundaries
                    .get(&previous)
                    .map(|(_, closed)| *closed)
                    .unwrap_or(false);
                let previous_verdict = facts
                    .per
                    .iter()
                    .find(|(id, _verdict)| *id == previous)
                    .map(|(_id, verdict)| *verdict)
                    .unwrap_or("unknown");
                if previous_closed
                    && (previous_verdict == "late" || previous_verdict == "never")
                {
                    row.carried_in += 1;
                }
            }
        }
    }

    // prd/68 F-02: a future placeholder with no stories is not a band. It stays
    // in the lens (its id is real) but must not paint the canvas — nor count a
    // delivered population inside a window it never ran.
    for band in bands.values_mut() {
        if band.state.as_deref() == Some("future") && band.stories == 0 {
            band.band_start = None;
            band.band_end = None;
        }
    }

    // server/app._sprint_bands_in_window, for the route that had already
    // filtered its lens: a band belongs when it had started by the window's end
    // and had not ended before its start. A dateless band belongs to no window,
    // and a future sprint with no stories never ran in one.
    if bands_in_window {
        bands.retain(|_id, band| {
            let began = match band.start {
                Some(began) => began,
                None => return false,
            };
            if band.state.as_deref() == Some("future") && band.stories == 0 {
                return false;
            }
            if began > window.1 {
                return false;
            }
            match band.band_end {
                Some(finished) if finished < window.0 => false,
                _ => true,
            }
        });
        band_order.retain(|id| bands.contains_key(id));
    }

    // The delivered population, split by the store's own issue type.
    let mut delivered: HashMap<i64, BTreeMap<String, i64>> = HashMap::new();
    for facts in &stories {
        let done = match facts.done_at {
            Some(done) if facts.delivered => done,
            _ => continue,
        };
        let kind = facts
            .story
            .issue_type
            .as_deref()
            .unwrap_or("unknown")
            .to_lowercase();
        for band in bands.values() {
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

    // The lens order: by start, then id. An object-less membership row has no
    // start and sorts last; the portfolio skips it (no score), so it is absent.
    band_order.sort_by_key(|id| {
        let band = &bands[id];
        (
            band.start.map(metrics::iso).unwrap_or_else(|| String::from("9999")),
            *id,
        )
    });
    let ordered: Vec<&Band> = band_order.iter().map(|id| &bands[id]).collect();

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
            .set("label", jstr(sprint_label(band.sprint_no, band.sprint_id)))
            .set("sprint_no", jopt_int(band.sprint_no))
            .set("state", jstr(state))
            .set("current", Json::from(Some(band.sprint_id) == active))
            .set("start", jopt_str(length.start.map(metrics::iso)))
            .set("end", jopt_str(length.end.map(metrics::iso)))
            .set("closed_on", jopt_str(length.closed_on.map(metrics::iso)))
            .set("calendar_days", jopt_int(length.calendar_days))
            .set("business_days", jopt_int(length.business_days))
            .set("in_sprint", Json::from(band.stories))
            .set("in_sprint_now", Json::from(band.current_stories))
            .set("committed", Json::from(band.committed))
            .set("adopted", Json::from(band.adopted))
            .set("done", Json::from(band.done_by_end))
            .set("done_points", Json::from(band.done_points))
            .set("carry_in", Json::from(band.carried_in))
            .set(
                "carry_out",
                if closed {
                    Json::from(band.carried_out)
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
