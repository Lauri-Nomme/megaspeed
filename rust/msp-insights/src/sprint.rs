//! The sprint layer: SPRINT objects, per-story membership, per-sprint outcomes
//! and the slip hours every sprint metric quotes (analysis/jira.py:
//! _membership, sprint_outcomes, sprint_boundary, sprint_closed, _missed_sprints,
//! _slip_hours).
//!
//! Derived once per request and read by sprint_delivery, carry_over and
//! conformance — the Python hoists the same triple in jira.metrics for exactly
//! that reason.

use std::collections::{BTreeMap, HashMap};

use crate::calendar::Calendar;
use crate::cycle::raw_hours;
use crate::jira::{first_status, JiraData, Story, SprintRow};
use crate::json::*;
use crate::metrics::{self, pyr};
use crate::model::Court;

#[derive(Clone, Debug, Default)]
pub struct Membership {
    pub sprints: Vec<i64>,
    pub adds: usize,
}

#[derive(Clone, Debug)]
pub struct Outcome {
    pub done_at: Option<i64>,
    pub outcomes: BTreeMap<i64, &'static str>,
    pub unmerged_prs: Vec<String>,
    pub delivered: bool,
}

pub struct SprintFacts<'a> {
    pub index: BTreeMap<i64, &'a SprintRow>,
    pub memberships: HashMap<String, Membership>,
    pub outcomes: HashMap<String, Outcome>,
    /// sprint id -> the moment its plan closed (its own end, else the snapshot).
    pub boundaries: BTreeMap<i64, Option<i64>>,
    pub snapshot: i64,
}

fn event_sprint_id(event: &crate::jira::StoryEvent) -> Option<i64> {
    if let Some(value) = event.attributes.get("sprint_id") {
        if let Some(number) = value.as_i64() {
            return Some(number);
        }
        if let Some(text) = value.as_str() {
            return text.parse::<i64>().ok();
        }
    }
    None
}

fn at_start(event: &crate::jira::StoryEvent) -> bool {
    matches!(
        event.attributes.get("at_start").and_then(|value| value.as_bool()),
        Some(true)
    )
}

/// analysis.jira._membership.
pub fn membership(story: &Story) -> Membership {
    let mut adds: Vec<(i64, i64, bool)> = Vec::new();
    for event in story.of("sprint_added") {
        if let Some(sid) = event_sprint_id(event) {
            adds.push((event.ts, sid, at_start(event)));
        }
    }
    let mut sprints: Vec<i64> = Vec::new();
    for (_ts, sid, _flag) in &adds {
        if !sprints.contains(sid) {
            sprints.push(*sid);
        }
    }
    Membership {
        sprints,
        adds: adds.len(),
    }
}

/// analysis.jira._done_at: the status event, else the object's close.
pub fn done_at(story: &Story) -> Option<i64> {
    first_status(story, "done").or_else(|| {
        if story.state.as_deref() == Some("done") {
            story.closed
        } else {
            None
        }
    })
}

fn unmerged_prs(story: &Story, court: &Court) -> Vec<String> {
    story
        .prs
        .iter()
        .map(|index| &court.prs[*index])
        .filter(|state| state.pr.closed_ts.is_none())
        .map(|state| state.pr.object_id.clone())
        .collect()
}

impl<'a> SprintFacts<'a> {
    /// analysis.jira.sprint_outcomes.
    pub fn build(data: &'a JiraData, court: &Court) -> SprintFacts<'a> {
        let mut index: BTreeMap<i64, &SprintRow> = BTreeMap::new();
        for sprint in &data.sprint_rows {
            if let Some(id) = sprint.id {
                index.insert(id, sprint);
            }
        }
        let mut boundaries: BTreeMap<i64, Option<i64>> = BTreeMap::new();
        for (id, sprint) in &index {
            boundaries.insert(*id, sprint.end.or(Some(court.snapshot)));
        }
        let mut memberships: HashMap<String, Membership> = HashMap::new();
        let mut outcomes: HashMap<String, Outcome> = HashMap::new();
        for story in &data.stories {
            let membership = membership(story);
            let done = done_at(story);
            let unmerged = unmerged_prs(story, court);
            let mut per: BTreeMap<i64, &'static str> = BTreeMap::new();
            for sid in &membership.sprints {
                let boundary = boundaries.get(sid).copied().flatten();
                let outcome = match (boundary, done) {
                    (None, _) => "unknown",
                    (Some(_), None) => "never",
                    (Some(boundary), Some(done)) if done <= boundary => "by_end",
                    (Some(_), Some(_)) => "late",
                };
                per.insert(*sid, outcome);
            }
            outcomes.insert(
                story.key.clone(),
                Outcome {
                    done_at: done,
                    outcomes: per,
                    delivered: done.is_some() && unmerged.is_empty(),
                    unmerged_prs: unmerged,
                },
            );
            memberships.insert(story.key.clone(), membership);
        }
        SprintFacts {
            index,
            memberships,
            outcomes,
            boundaries,
            snapshot: court.snapshot,
        }
    }

    pub fn closed(&self, sid: i64) -> bool {
        match self.index.get(&sid) {
            Some(sprint) => sprint.end.is_some() || sprint.state.as_deref() == Some("closed"),
            None => false,
        }
    }

    /// analysis.jira._missed_sprints.
    pub fn missed(&self, key: &str) -> Vec<i64> {
        let membership = match self.memberships.get(key) {
            Some(membership) => membership,
            None => return Vec::new(),
        };
        let outcome = match self.outcomes.get(key) {
            Some(outcome) => outcome,
            None => return Vec::new(),
        };
        let mut missed = Vec::new();
        for sid in &membership.sprints {
            if !self.closed(*sid) {
                continue;
            }
            if matches!(outcome.outcomes.get(sid), Some(&"late") | Some(&"never")) {
                missed.push(*sid);
            }
        }
        missed
    }

    /// analysis.jira._slip_hours: first missed close -> done (or the snapshot).
    pub fn slip_hours(
        &self,
        court: &Court,
        calendar: Option<&Calendar>,
        story: &Story,
        missed: &[i64],
    ) -> f64 {
        if missed.is_empty() {
            return 0.0;
        }
        let start = missed
            .iter()
            .filter_map(|sid| self.boundaries.get(sid).copied().flatten())
            .min();
        let outcome = match self.outcomes.get(&story.key) {
            Some(outcome) => outcome,
            None => return 0.0,
        };
        let end = outcome.done_at.or(Some(court.snapshot));
        match (start, end) {
            (Some(start), Some(end)) if end > start => {
                pyr(raw_hours(calendar, story.actor.as_deref(), start, end), 2)
            }
            _ => 0.0,
        }
    }
}


// ------------------------------------------------------------------------- //
// sprint_delivery (analysis/jira.py:2616)
// ------------------------------------------------------------------------- //

pub const SPRINT_ON_TIME_TARGET: f64 = 0.80;
pub const SPRINT_MIN_STORIES: i64 = 3;

/// analysis.jira._sprint_datetime: a date-only plan lands at 16:00 UTC.
fn sprint_datetime(text: Option<&str>) -> Option<i64> {
    let text = text?.trim();
    if text.is_empty() {
        return None;
    }
    if text.len() == 10 {
        let date = chrono::NaiveDate::parse_from_str(text, "%Y-%m-%d").ok()?;
        return Some(date.and_hms_opt(16, 0, 0)?.and_utc().timestamp_micros());
    }
    chrono::DateTime::parse_from_rfc3339(&text.replace('Z', "+00:00"))
        .ok()
        .map(|stamp| stamp.naive_utc().and_utc().timestamp_micros())
}

/// analysis.jira._added_at_start: in the sprint when it started?
fn added_at_start(story: &Story, sid: i64, facts: &SprintFacts) -> bool {
    let start = facts.index.get(&sid).and_then(|sprint| sprint.start);
    for event in story.of("sprint_added") {
        if event_sprint_id(event) != Some(sid) {
            continue;
        }
        if at_start(event) {
            return true;
        }
        return match start {
            Some(start) => metrics::naive(event.ts).date() <= metrics::naive(start).date(),
            None => false,
        };
    }
    false
}

struct SprintRow_ {
    sprint_id: i64,
    sprint_no: Option<i64>,
    object_id: String,
    state: Option<String>,
    start: Option<i64>,
    end: Option<i64>,
    planned_end: Option<String>,
    planned_days: Option<f64>,
    length_outlier: bool,
    length_note: Option<String>,
    stories: i64,
    points: i64,
    done_by_end: i64,
    window_done: i64,
    window_points: i64,
    window_carry_in: i64,
    window_carry_in_points: i64,
    committed: i64,
    adopted: i64,
    committed_points: i64,
    adopted_points: i64,
    committed_done_by_end: i64,
    adopted_done_by_end: i64,
    done_by_end_jira: i64,
    unmerged: i64,
    unmerged_points: i64,
    done_late: i64,
    never_done: i64,
    done_by_end_points: i64,
    late_points: i64,
    never_points: i64,
    done_share: f64,
    late_hours: f64,
    on_time: bool,
    measured: bool,
}

fn flag_sprint_lengths(rows: &mut [SprintRow_]) {
    for row in rows.iter_mut() {
        row.planned_days = match (row.start, sprint_datetime(row.planned_end.as_deref())) {
            (Some(start), Some(planned)) if planned > start => {
                Some(pyr((planned - start) as f64 / 1e6 / 86400.0, 1))
            }
            _ => None,
        };
    }
    let lengths: Vec<f64> = rows.iter().filter_map(|row| row.planned_days).collect();
    for row in rows.iter_mut() {
        let days = row.planned_days;
        let mut others: Vec<f64> = lengths
            .iter()
            .copied()
            .filter(|value| Some(*value) != days)
            .collect();
        if lengths.len() > 1 {
            others.sort_by(|left, right| left.partial_cmp(right).unwrap());
        } else {
            others.clear();
        }
        if others.len() >= 2 {
            let middle = others.len() / 2;
            let median = if others.len() % 2 == 1 {
                others[middle]
            } else {
                pyr((others[middle - 1] + others[middle]) / 2.0, 1)
            };
            if let Some(days) = days {
                if median > 0.0 && days >= 1.5 * median && days - median >= 5.0 {
                    row.length_outlier = true;
                    row.length_note = Some(format!(
                        "planned {days} calendar days vs {}–{} for the other sprints — its delivery share is not comparable",
                        others[0], others[others.len() - 1]
                    ));
                    continue;
                }
            }
        }
        row.length_outlier = false;
        row.length_note = None;
    }
}

fn sprint_row_json(row: &SprintRow_) -> Json {
    let mut out = jobject();
    out.set("sprint_id", Json::from(row.sprint_id))
        .set("sprint_no", jopt_int(row.sprint_no))
        .set("object_id", jstr(&row.object_id))
        .set("state", jopt_str(row.state.clone()))
        .set("start", jopt_str(row.start.map(metrics::iso)))
        .set("end", jopt_str(row.end.map(metrics::iso)))
        .set("planned_end", jopt_str(row.planned_end.clone()))
        .set("planned_days", jopt_float(row.planned_days))
        .set("length_outlier", Json::from(row.length_outlier))
        .set("length_note", jopt_str(row.length_note.clone()))
        .set("stories", Json::from(row.stories))
        .set("points", Json::from(row.points))
        .set("done_by_end", Json::from(row.done_by_end))
        .set("window_done", Json::from(row.window_done))
        .set("window_points", Json::from(row.window_points))
        .set("window_carry_in", Json::from(row.window_carry_in))
        .set("window_carry_in_points", Json::from(row.window_carry_in_points))
        .set("window_own", Json::from(row.window_done - row.window_carry_in))
        .set("committed", Json::from(row.committed))
        .set("adopted", Json::from(row.adopted))
        .set("committed_points", Json::from(row.committed_points))
        .set("adopted_points", Json::from(row.adopted_points))
        .set("committed_done_by_end", Json::from(row.committed_done_by_end))
        .set("adopted_done_by_end", Json::from(row.adopted_done_by_end))
        .set("points_share", Json::from(share(
            row.done_by_end_points as f64,
            row.points as f64,
        )))
        .set("done_by_end_jira", Json::from(row.done_by_end_jira))
        .set("unmerged", Json::from(row.unmerged))
        .set("unmerged_points", Json::from(row.unmerged_points))
        .set("done_late", Json::from(row.done_late))
        .set("never_done", Json::from(row.never_done))
        .set("done_by_end_points", Json::from(row.done_by_end_points))
        .set("late_points", Json::from(row.late_points))
        .set("never_points", Json::from(row.never_points))
        .set("done_share", Json::from(row.done_share))
        .set("late_hours", Json::from(pyr(row.late_hours, 2)))
        .set("on_time", Json::from(row.on_time))
        .set("measured", Json::from(row.measured));
    out
}

/// analysis.jira._share.
fn share(part: f64, whole: f64) -> f64 {
    if whole == 0.0 {
        0.0
    } else {
        pyr(part / whole, 4)
    }
}

/// analysis.jira.sprint_delivery.
pub fn sprint_delivery(
    court: &Court,
    calendar: Option<&Calendar>,
    data: &JiraData,
    facts: &SprintFacts,
) -> Json {
    // Inverted once, in store order: a sprint asks for its own members.
    let mut members_of: BTreeMap<i64, Vec<&Story>> = BTreeMap::new();
    for story in &data.stories {
        if let Some(membership) = facts.memberships.get(&story.key) {
            for sid in &membership.sprints {
                members_of.entry(*sid).or_default().push(story);
            }
        }
    }
    let mut done_index: Vec<(i64, &Story)> = data
        .stories
        .iter()
        .filter_map(|story| {
            facts
                .outcomes
                .get(&story.key)
                .and_then(|outcome| outcome.done_at)
                .map(|done| (done, story))
        })
        .collect();
    done_index.sort_by_key(|(done, _story)| *done);
    let done_stamps: Vec<i64> = done_index.iter().map(|(done, _)| *done).collect();

    let mut spans: Vec<SprintRow_> = Vec::new();
    let mut rows: Vec<Json> = Vec::new();
    for (sid, boundary) in &facts.boundaries {
        let sprint = match facts.index.get(sid) {
            Some(sprint) => *sprint,
            None => continue,
        };
        if !facts.closed(*sid) {
            continue;
        }
        let members = match members_of.get(sid) {
            Some(members) if !members.is_empty() => members.clone(),
            _ => continue,
        };
        let end = boundary.or(Some(court.snapshot));
        let sprint_no = sprint.sprint_no;
        let mut counts: BTreeMap<&str, i64> =
            [("by_end", 0), ("late", 0), ("never", 0), ("unmerged", 0)]
                .into_iter()
                .collect();
        let mut points: BTreeMap<&str, i64> = counts.clone();
        let mut committed_at_start = 0i64;
        let mut adopted_count = 0i64;
        let mut committed_points = 0i64;
        let mut adopted_points = 0i64;
        let mut committed_done = 0i64;
        let mut adopted_done = 0i64;
        let mut late_hours = 0.0f64;
        for story in &members {
            let outcome_entry = match facts.outcomes.get(&story.key) {
                Some(outcome) => outcome,
                None => continue,
            };
            let outcome = match outcome_entry.outcomes.get(sid) {
                Some(outcome) => *outcome,
                None => continue,
            };
            if !counts.contains_key(outcome) {
                continue;
            }
            let start_flag = added_at_start(story, *sid, facts);
            let story_points = story.points.unwrap_or(0);
            if start_flag {
                committed_at_start += 1;
                committed_points += story_points;
            } else {
                adopted_count += 1;
                adopted_points += story_points;
            }
            if outcome == "by_end" && !outcome_entry.delivered {
                *counts.get_mut("unmerged").unwrap() += 1;
                *points.get_mut("unmerged").unwrap() += story_points;
                let mut row = jobject();
                row.set("kind", jstr("story"))
                    .set("object_id", jstr(&story.object_id))
                    .set("key", jstr(&story.key))
                    .set("tickets", Json::Array(vec![jstr(&story.key)]))
                    .set("sprint_id", Json::from(*sid))
                    .set("sprint_no", jopt_int(sprint_no))
                    .set("status", jstr("unmerged"))
                    .set("points", jopt_int(story.points))
                    .set("slip_hours", Json::Null)
                    .set(
                        "done_at",
                        jstr(metrics::iso(outcome_entry.done_at.unwrap_or(0))),
                    )
                    .set(
                        "unmerged_prs",
                        Json::Array(
                            outcome_entry
                                .unmerged_prs
                                .iter()
                                .cloned()
                                .map(Json::from)
                                .collect(),
                        ),
                    )
                    .set("affected", Json::from(true));
                rows.push(row);
                continue;
            }
            *counts.get_mut(outcome).unwrap() += 1;
            *points.get_mut(outcome).unwrap() += story_points;
            if outcome == "by_end" {
                if start_flag {
                    committed_done += 1;
                } else {
                    adopted_done += 1;
                }
            }
            if outcome == "late" {
                let done = outcome_entry.done_at;
                let start = *boundary;
                let slip = match (start, done) {
                    (Some(start), Some(done)) => {
                        raw_hours(calendar, story.actor.as_deref(), start, done)
                    }
                    _ => 0.0,
                };
                if let (Some(start), Some(done)) = (start, done) {
                    if done > start {
                        late_hours += slip;
                    }
                }
                let mut row = jobject();
                row.set("kind", jstr("story"))
                    .set("object_id", jstr(&story.object_id))
                    .set("key", jstr(&story.key))
                    .set("tickets", Json::Array(vec![jstr(&story.key)]))
                    .set("sprint_id", Json::from(*sid))
                    .set("sprint_no", jopt_int(sprint_no))
                    .set("status", jstr("late"))
                    .set("points", jopt_int(story.points))
                    .set("slip_hours", Json::from(pyr(slip, 2)))
                    .set(
                        "done_at",
                        jopt_str(done.map(metrics::iso)),
                    )
                    .set("affected", Json::from(true));
                rows.push(row);
            } else if outcome == "never" {
                let mut row = jobject();
                row.set("kind", jstr("story"))
                    .set("object_id", jstr(&story.object_id))
                    .set("key", jstr(&story.key))
                    .set("tickets", Json::Array(vec![jstr(&story.key)]))
                    .set("sprint_id", Json::from(*sid))
                    .set("sprint_no", jopt_int(sprint_no))
                    .set("status", jstr("never"))
                    .set("points", jopt_int(story.points))
                    .set("slip_hours", Json::Null)
                    .set("done_at", Json::Null)
                    .set("affected", Json::from(true));
                rows.push(row);
            }
        }
        let committed: i64 = counts.values().sum();
        let delivered = counts["by_end"];
        let mut window_done = 0i64;
        let mut window_carry_in = 0i64;
        let mut window_points = 0i64;
        let mut window_carry_points = 0i64;
        if let (Some(start), Some(end)) = (sprint.start, end) {
            let low = done_stamps.partition_point(|stamp| *stamp <= start);
            let high = done_stamps.partition_point(|stamp| *stamp <= end);
            for (index, (_stamp, story)) in done_index.iter().enumerate() {
                if index < low || index >= high {
                    continue;
                }
                let story_points = story.points.unwrap_or(0);
                window_done += 1;
                window_points += story_points;
                let member = facts
                    .memberships
                    .get(&story.key)
                    .map(|membership| membership.sprints.contains(sid))
                    .unwrap_or(false);
                if !member {
                    window_carry_in += 1;
                    window_carry_points += story_points;
                }
            }
        }
        spans.push(SprintRow_ {
            sprint_id: *sid,
            sprint_no,
            object_id: sprint.object_id.clone(),
            state: sprint.state.clone(),
            start: sprint.start,
            end,
            planned_end: sprint.planned_end.clone(),
            planned_days: None,
            length_outlier: false,
            length_note: None,
            stories: committed,
            points: points.values().sum(),
            done_by_end: delivered,
            window_done,
            window_points,
            window_carry_in,
            window_carry_in_points: window_carry_points,
            committed: committed_at_start,
            adopted: adopted_count,
            committed_points,
            adopted_points,
            committed_done_by_end: committed_done,
            adopted_done_by_end: adopted_done,
            done_by_end_jira: counts["by_end"] + counts["unmerged"],
            unmerged: counts["unmerged"],
            unmerged_points: points["unmerged"],
            done_late: counts["late"],
            never_done: counts["never"],
            done_by_end_points: points["by_end"],
            late_points: points["late"],
            never_points: points["never"],
            done_share: share(delivered as f64, committed as f64),
            late_hours,
            on_time: committed > 0 && delivered == committed,
            measured: committed >= SPRINT_MIN_STORIES,
        });
    }
    flag_sprint_lengths(&mut spans);
    rows.sort_by(|left, right| {
        let slip = |row: &Json| {
            row.get("slip_hours")
                .and_then(|value| value.as_f64())
                .unwrap_or(0.0)
        };
        let key = |row: &Json, name: &str| -> String {
            match row.get(name) {
                Some(Json::String(text)) => text.clone(),
                _ => String::new(),
            }
        };
        let sid = |row: &Json| row.get("sprint_id").and_then(|value| value.as_i64()).unwrap_or(0);
        slip(right)
            .partial_cmp(&slip(left))
            .unwrap_or(std::cmp::Ordering::Equal)
            .then(key(left, "key").cmp(&key(right, "key")))
            .then(sid(left).cmp(&sid(right)))
    });
    let measured: Vec<&SprintRow_> = spans.iter().filter(|row| row.measured).collect();
    let worst = measured
        .iter()
        .min_by(|left, right| {
            left.done_share
                .partial_cmp(&right.done_share)
                .unwrap_or(std::cmp::Ordering::Equal)
                .then(right.stories.cmp(&left.stories))
                .then(left.sprint_id.cmp(&right.sprint_id))
        })
        .copied();
    let late_rows = rows
        .iter()
        .filter(|row| matches!(row.get("status"), Some(Json::String(text)) if text == "late"))
        .count() as i64;
    let never_rows = rows
        .iter()
        .filter(|row| matches!(row.get("status"), Some(Json::String(text)) if text == "never"))
        .count() as i64;

    let mut out = jobject();
    out.set("available", Json::from(!spans.is_empty()))
        .set("target_share", Json::from(SPRINT_ON_TIME_TARGET))
        .set("min_stories", Json::from(SPRINT_MIN_STORIES))
        .set("closed_sprints", Json::from(spans.len() as i64))
        .set("measured_sprints", Json::from(measured.len() as i64))
        .set(
            "on_time_sprints",
            Json::from(spans.iter().filter(|row| row.on_time).count() as i64),
        )
        .set(
            "stories",
            Json::from(spans.iter().map(|row| row.stories).sum::<i64>()),
        )
        .set(
            "done_by_end",
            Json::from(spans.iter().map(|row| row.done_by_end).sum::<i64>()),
        )
        .set(
            "committed",
            Json::from(spans.iter().map(|row| row.committed).sum::<i64>()),
        )
        .set(
            "adopted",
            Json::from(spans.iter().map(|row| row.adopted).sum::<i64>()),
        )
        .set(
            "unmerged",
            Json::from(spans.iter().map(|row| row.unmerged).sum::<i64>()),
        )
        .set("done_late", Json::from(late_rows))
        .set("never_done", Json::from(never_rows))
        .set(
            "late_hours",
            Json::from(pyr(
                metrics::py_sum(
                    rows.iter().filter_map(|row| {
                        if matches!(row.get("status"), Some(Json::String(text)) if text == "late") {
                            row.get("slip_hours").and_then(|value| value.as_f64())
                        } else {
                            None
                        }
                    }),
                ),
                2,
            )),
        )
        .set(
            "worst",
            match worst {
                Some(row) => sprint_row_json(row),
                None => Json::Null,
            },
        )
        .set(
            "sprints",
            Json::Array(spans.iter().map(sprint_row_json).collect()),
        )
        .set("rows", Json::Array(rows))
        .set(
            "note",
            if spans.is_empty() {
                jstr("no closed sprint with committed stories in this store: on-time delivery is measured at a sprint's close, so an active sprint has no verdict yet")
            } else {
                Json::Null
            },
        );
    out
}



// ------------------------------------------------------------------------- //
// carry_over (analysis/jira.py:1687)
// ------------------------------------------------------------------------- //

pub const CARRY_OVER_SHARE_TARGET: f64 = 0.10;

fn share_of(part: f64, whole: f64) -> f64 {
    if whole == 0.0 {
        0.0
    } else {
        pyr(part / whole, 4)
    }
}

/// analysis.jira._sprints_closed_in: closed sprints with members that closed
/// inside the window.
fn sprints_closed_in(
    window: (i64, i64),
    facts: &SprintFacts,
    committed: &std::collections::BTreeSet<i64>,
) -> i64 {
    let mut count = 0;
    for (sid, end) in &facts.boundaries {
        let end = match end {
            Some(end) => *end,
            None => continue,
        };
        if !committed.contains(sid) || !facts.closed(*sid) {
            continue;
        }
        if end >= window.0 && end <= window.1 {
            count += 1;
        }
    }
    count
}

/// analysis.jira.carry_over.
pub fn carry_over(
    court: &Court,
    calendar: Option<&Calendar>,
    data: &JiraData,
    facts: &SprintFacts,
    window: (i64, i64),
    delivery: Option<&Json>,
) -> Json {
    let stories = crate::jira::cohort(data, window);
    let mut rows: Vec<Json> = Vec::new();
    let mut readded = 0i64;
    let mut with_sprints = 0i64;
    let mut committed: std::collections::BTreeSet<i64> = std::collections::BTreeSet::new();
    for story in &stories {
        let membership = match facts.memberships.get(&story.key) {
            Some(membership) => membership,
            None => continue,
        };
        if !membership.sprints.is_empty() {
            with_sprints += 1;
        }
        for sid in &membership.sprints {
            committed.insert(*sid);
        }
        let added = story.of("sprint_added");
        if added.is_empty() {
            continue;
        }
        if membership.sprints.len() > 1 {
            readded += 1;
        }
        let missed = facts.missed(&story.key);
        if missed.is_empty() {
            continue;
        }
        let wait = facts.slip_hours(court, calendar, story, &missed);
        let outcome = facts.outcomes.get(&story.key);
        let done = outcome.and_then(|outcome| outcome.done_at);
        let started = first_status(story, "in_progress");
        let first_added = added.iter().map(|event| event.ts).min();
        let sprint_nos: Vec<Json> = membership
            .sprints
            .iter()
            .map(|sid| {
                jopt_int(
                    facts
                        .index
                        .get(sid)
                        .and_then(|sprint| sprint.sprint_no),
                )
            })
            .collect();
        let mut row = jobject();
        row.set("kind", jstr("story"))
            .set("object_id", jstr(&story.object_id))
            .set("key", jstr(&story.key))
            .set("tickets", Json::Array(vec![jstr(&story.key)]))
            .set(
                "sprints",
                Json::Array(membership.sprints.iter().map(|sid| Json::from(*sid)).collect()),
            )
            .set("sprint_nos", Json::Array(sprint_nos))
            .set(
                "missed_sprints",
                Json::Array(missed.iter().map(|sid| Json::from(*sid)).collect()),
            )
            .set(
                "status",
                jstr(if done.is_some() { "late" } else { "never" }),
            )
            .set("done_at", jopt_str(done.map(metrics::iso)))
            .set("added_events", Json::from(added.len() as i64))
            .set(
                "first_added",
                jopt_str(first_added.map(metrics::iso)),
            )
            .set("started", jopt_str(started.map(metrics::iso)))
            .set("wait_hours", Json::from(wait))
            .set("slip_hours", Json::from(wait))
            .set("points", jopt_int(story.points))
            .set("affected", Json::from(true));
        rows.push(row);
    }
    rows.sort_by(|left, right| {
        let wait = |row: &Json| {
            row.get("wait_hours")
                .and_then(|value| value.as_f64())
                .unwrap_or(0.0)
        };
        let key = |row: &Json| match row.get("key") {
            Some(Json::String(text)) => text.clone(),
            _ => String::new(),
        };
        wait(right)
            .partial_cmp(&wait(left))
            .unwrap_or(std::cmp::Ordering::Equal)
            .then(key(left).cmp(&key(right)))
    });
    let carried = rows.len() as i64;
    let late = rows
        .iter()
        .filter(|row| matches!(row.get("status"), Some(Json::String(text)) if text == "late"))
        .count() as i64;
    let never = carried - late;
    let wait_values: Vec<f64> = rows
        .iter()
        .filter_map(|row| row.get("wait_hours").and_then(|value| value.as_f64()))
        .collect();
    let late_values: Vec<f64> = rows
        .iter()
        .filter(|row| matches!(row.get("status"), Some(Json::String(text)) if text == "late"))
        .filter_map(|row| row.get("wait_hours").and_then(|value| value.as_f64()))
        .collect();
    let mut missed_set: std::collections::BTreeSet<i64> = std::collections::BTreeSet::new();
    for row in &rows {
        if let Some(Json::Array(items)) = row.get("missed_sprints") {
            for item in items {
                if let Some(sid) = item.as_i64() {
                    missed_set.insert(sid);
                }
            }
        }
    }
    let (store_carried, store_sprints): (Option<i64>, Option<i64>) = match delivery {
        Some(delivery) => match delivery.get("sprints") {
            Some(Json::Array(sprints)) if !sprints.is_empty() => {
                let carried: i64 = sprints
                    .iter()
                    .map(|row| {
                        let late = row
                            .get("done_late")
                            .and_then(|value| value.as_i64())
                            .unwrap_or(0);
                        let never = row
                            .get("never_done")
                            .and_then(|value| value.as_i64())
                            .unwrap_or(0);
                        late + never
                    })
                    .sum();
                (Some(carried), Some(sprints.len() as i64))
            }
            _ => (None, None),
        },
        None => (None, None),
    };
    let readded_same = stories
        .iter()
        .filter(|story| {
            let adds = story.of("sprint_added").len();
            let sprints = facts
                .memberships
                .get(&story.key)
                .map(|membership| membership.sprints.len())
                .unwrap_or(0);
            adds > sprints
        })
        .count() as i64;
    let mut out = jobject();
    out.set("available", Json::from(with_sprints > 0))
        .set("stories", Json::from(stories.len() as i64))
        .set("stories_in_a_sprint", Json::from(with_sprints))
        .set(
            "window",
            {
                let mut value = jobject();
                value
                    .set("start", jstr(metrics::iso(window.0)))
                    .set("end", jstr(metrics::iso(window.1)))
                    .set(
                        "days",
                        Json::from(pyr((window.1 - window.0) as f64 / 1e6 / 86400.0, 1)),
                    );
                value
            },
        )
        .set("carried_over", Json::from(carried))
        .set("share", Json::from(share_of(carried as f64, with_sprints as f64)))
        .set(
            "share_of_stories",
            Json::from(share_of(carried as f64, stories.len() as f64)),
        )
        .set("late", Json::from(late))
        .set("never", Json::from(never))
        .set("wait_hours", Json::from(pyr(metrics::py_sum(wait_values.iter().copied()), 2)))
        .set(
            "late_hours",
            Json::from(pyr(metrics::py_sum(late_values.iter().copied()), 2)),
        )
        .set(
            "median_wait_hours",
            jopt_float(metrics::median(&wait_values)),
        )
        .set("sprints_involved", Json::from(missed_set.len() as i64))
        .set(
            "window_sprints",
            Json::from(sprints_closed_in(window, facts, &committed)),
        )
        .set("store_carried_over", jopt_int(store_carried))
        .set("store_sprints", jopt_int(store_sprints))
        .set("explicit_readds", Json::from(readded))
        .set("readded_same_sprint", Json::from(readded_same))
        .set("rows", Json::Array(rows))
        .set("target_share", Json::from(CARRY_OVER_SHARE_TARGET))
        .set(
            "heuristic",
            jstr("a story is carried over when a closed sprint it was committed to ended before the story reached done; wait_hours is that close → done (or the snapshot), priced on the assignee's calendar"),
        )
        .set(
            "note",
            if with_sprints > 0 {
                Json::Null
            } else {
                jstr("no 'sprint_added' event in this window, so there is no sprint membership to check for carry-over")
            },
        );
    out
}



// ------------------------------------------------------------------------- //
// conformance (analysis/jira.py:4119)
// ------------------------------------------------------------------------- //

/// analysis.jira.conformance: the ticket-layer order check.
pub fn conformance(
    court: &Court,
    sub: &crate::substrate::Substrate,
    data: &JiraData,
    window: (i64, i64),
    carry: &Json,
    churn: &Json,
) -> Json {
    let stories = crate::jira::cohort(data, window);
    let mut started_before: Vec<String> = Vec::new();
    let mut started_unrefined: Vec<String> = Vec::new();
    let mut pr_before_start: Vec<String> = Vec::new();
    let mut in_review_without_pr: Vec<String> = Vec::new();
    let mut rows: Vec<Json> = Vec::new();
    for story in &stories {
        let cycle = match sub.cycles.get(&story.key) {
            Some(cycle) => cycle,
            None => continue,
        };
        let started = cycle.get("started");
        let in_review = cycle.get("in_review");
        if in_review.is_some() && story.prs.is_empty() {
            in_review_without_pr.push(story.key.clone());
            let mut row = jobject();
            row.set("kind", jstr("story"))
                .set("object_id", jstr(&story.object_id))
                .set("key", jstr(&story.key))
                .set("tickets", Json::Array(vec![jstr(&story.key)]))
                .set("state", jopt_str(story.state.clone()))
                .set("points", jopt_int(story.points))
                .set("started", jopt_str(started.map(metrics::iso)))
                .set("in_review", jstr(metrics::iso(in_review.unwrap_or(0))))
                .set("violations", Json::Array(vec![jstr("in_review_without_pr")]))
                .set("affected", Json::from(true));
            rows.push(row);
        }
        let started = match started {
            Some(started) => started,
            None => continue,
        };
        let refined = cycle.get("refined");
        let mut violations: Vec<Json> = Vec::new();
        match refined {
            None => started_unrefined.push(story.key.clone()),
            Some(refined) if started < refined => {
                started_before.push(story.key.clone());
                violations.push(jstr("started_before_refined"));
            }
            Some(_) => {}
        }
        if let Some(pr_open) = cycle.get("pr_open") {
            if pr_open < started {
                pr_before_start.push(story.key.clone());
            }
        }
        if !violations.is_empty() {
            let mut row = jobject();
            row.set("kind", jstr("story"))
                .set("object_id", jstr(&story.object_id))
                .set("key", jstr(&story.key))
                .set("tickets", Json::Array(vec![jstr(&story.key)]))
                .set("state", jopt_str(story.state.clone()))
                .set("points", jopt_int(story.points))
                .set("started", jstr(metrics::iso(started)))
                .set("refined", jopt_str(refined.map(metrics::iso)))
                .set("violations", Json::Array(violations))
                .set("affected", Json::from(true));
            rows.push(row);
        }
    }
    // The churn and carry-over rows already name their story; merge them in so
    // one drill-down answers "which tickets" for every conformance rule.
    if let Some(Json::Array(churn_rows)) = churn.get("rows") {
        for row in churn_rows {
            let key = match row.get("key") {
                Some(Json::String(text)) => text.clone(),
                _ => continue,
            };
            let mut out = jobject();
            out.set("kind", jstr("story"))
                .set("key", jstr(&key))
                .set("tickets", Json::Array(vec![jstr(&key)]))
                .set("object_id", jstr(format!("STORY:{key}")))
                .set("points", row.get("points").cloned().unwrap_or(Json::Null))
                .set("started", row.get("started").cloned().unwrap_or(Json::Null))
                .set(
                    "refined",
                    row.get("last_pointed").cloned().unwrap_or(Json::Null),
                )
                .set(
                    "violations",
                    Json::Array(vec![jstr("re_pointed_after_start")]),
                )
                .set("affected", Json::from(true));
            rows.push(out);
        }
    }
    if let Some(Json::Array(carry_rows)) = carry.get("rows") {
        for row in carry_rows {
            let key = match row.get("key") {
                Some(Json::String(text)) => text.clone(),
                _ => continue,
            };
            let mut out = jobject();
            out.set("kind", jstr("story"))
                .set("key", jstr(&key))
                .set("tickets", Json::Array(vec![jstr(&key)]))
                .set("object_id", jstr(format!("STORY:{key}")))
                .set("points", row.get("points").cloned().unwrap_or(Json::Null))
                .set("sprints", row.get("sprints").cloned().unwrap_or(Json::Null))
                .set("violations", Json::Array(vec![jstr("carried_over")]))
                .set("affected", Json::from(true));
            rows.push(out);
        }
    }
    let started_total = stories
        .iter()
        .filter(|story| first_status(story, "in_progress").is_some())
        .count() as i64;
    let churned = churn
        .get("churned")
        .and_then(|value| value.as_i64())
        .unwrap_or(0);
    let carried = carry
        .get("carried_over")
        .and_then(|value| value.as_i64())
        .unwrap_or(0);
    let violations = started_before.len() as i64
        + churned
        + carried
        + in_review_without_pr.len() as i64;
    let mut examples = started_before.clone();
    examples.sort();
    let mut unrefined = started_unrefined.clone();
    unrefined.sort();
    let mut review_examples = in_review_without_pr.clone();
    review_examples.sort();
    let mut out = jobject();
    out.set("available", Json::from(!stories.is_empty()))
        .set("stories", Json::from(stories.len() as i64))
        .set("stories_started", Json::from(started_total))
        .set("started_before_refined", Json::from(started_before.len() as i64))
        .set(
            "started_before_refined_share",
            Json::from(share_of(started_before.len() as f64, started_total as f64)),
        )
        .set("started_unrefined", Json::from(started_unrefined.len() as i64))
        .set("points_changed_after_start", Json::from(churned))
        .set("carried_over", Json::from(carried))
        .set(
            "pr_opened_before_start",
            Json::from(pr_before_start.len() as i64),
        )
        .set(
            "in_review_without_pr",
            Json::from(in_review_without_pr.len() as i64),
        )
        .set("violations", Json::from(violations))
        .set(
            "examples",
            Json::Array(examples.iter().take(5).cloned().map(Json::from).collect()),
        )
        .set(
            "unrefined_examples",
            Json::Array(unrefined.iter().take(5).cloned().map(Json::from).collect()),
        )
        .set(
            "in_review_examples",
            Json::Array(review_examples.iter().take(5).cloned().map(Json::from).collect()),
        )
        .set("rows", Json::Array(rows))
        .set(
            "heuristic",
            jstr("refined = first 'pointed' (fallback: first status → ready); started = first status_changed to in_progress; a story with no pointed event is reported as started_unrefined, not as a violation, because the store cannot tell refinement from a missing estimate; in_review_without_pr = a status → in_review with no PR naming the key (the workflow map must name a review status for this boundary to exist)"),
        )
        .set(
            "note",
            if stories.is_empty() {
                jstr("no story in this window")
            } else {
                Json::Null
            },
        );
    let _ = court;
    out
}

