//! One story's cycle: the boundaries, the evidence spans, and the ordered
//! bounds the segments price (analysis/jira.py:_cycle, prd/21 §1, prd/46 §1).
//!
//! Derived once per story and kept on the substrate, because every ticket
//! block asks the same story for the same cycle -- the Python memoises it per
//! Story (\`Story._cycle_cache\`) for exactly that reason.

use std::collections::HashMap;

use crate::calendar::Calendar;
use crate::jira::{first_status, normalize_stage, ready_boundary, Story};
use crate::model::{Court, PrState};

pub const TOUCH_HOURS: f64 = 0.5;
pub const ACTIVE_PHASES: [&str; 2] = ["active", "rebasing"];
pub const TOUCH_ACTIVITIES: [&str; 8] = [
    "comment_added",
    "pr_approved",
    "pr_needs_work",
    "pr_unapproved",
    "pr_pushed",
    "rebased",
    "question_raised",
    "question_answered",
];
pub const TICKET_TOUCHES: [&str; 5] = [
    "status_changed",
    "pointed",
    "assigned",
    "sprint_added",
    "sprint_removed",
];

/// The boundary chain, in lifecycle order (analysis.jira._ordered_segment_bounds).
pub const CHAIN: [&str; 11] = [
    "created",
    "ready",
    "sprint",
    "started",
    "pr_open",
    "reviewer_added",
    "first_review",
    "approval",
    "merged",
    "in_verification",
    "done",
];

/// SEGMENT_BOUNDS: which two boundaries delimit each segment.
pub const SEGMENT_BOUNDS: [(&str, &str, &str); 11] = [
    ("created_ready", "created", "ready"),
    ("ready_sprint", "ready", "sprint"),
    ("sprint_in_progress", "sprint", "started"),
    ("in_progress_pr_open", "started", "pr_open"),
    ("pr_open_reviewer_added", "pr_open", "reviewer_added"),
    ("pr_open_first_review", "reviewer_added", "first_review"),
    ("review_rounds", "first_review", "approval"),
    ("final_approval_merge", "approval", "merged"),
    ("merge_done", "merged", "done"),
    ("merge_verification", "merged", "in_verification"),
    ("verification_done", "in_verification", "done"),
];

pub const SEGMENT_LABEL: [(&str, &str); 11] = [
    ("created_ready", "created → ready"),
    ("ready_sprint", "ready → sprint"),
    ("sprint_in_progress", "sprint → in progress"),
    ("in_progress_pr_open", "in progress → PR open"),
    ("pr_open_reviewer_added", "waiting for a reviewer"),
    ("pr_open_first_review", "reviewer added → first review"),
    ("review_rounds", "review rounds"),
    ("final_approval_merge", "final approval → merge"),
    ("merge_done", "merge → done"),
    ("merge_verification", "merge → verification"),
    ("verification_done", "verification → done"),
];

pub const BASE_KEYS: [&str; 9] = [
    "created_ready",
    "ready_sprint",
    "sprint_in_progress",
    "in_progress_pr_open",
    "pr_open_reviewer_added",
    "pr_open_first_review",
    "review_rounds",
    "final_approval_merge",
    "merge_done",
];
pub const VERIFICATION_KEYS: [&str; 2] = ["merge_verification", "verification_done"];

/// analysis.jira.segment_keys: the segment order for one store.
pub fn segment_keys(verification: bool) -> Vec<&'static str> {
    let mut keys: Vec<&'static str> = BASE_KEYS.to_vec();
    if verification {
        keys.pop();
        keys.extend(VERIFICATION_KEYS.iter().copied());
    }
    keys
}

pub fn label(key: &str) -> &'static str {
    SEGMENT_LABEL
        .iter()
        .find(|(name, _label)| *name == key)
        .map(|(_name, label)| *label)
        .unwrap_or("")
}

pub fn bounds_for(key: &str) -> (&'static str, &'static str) {
    SEGMENT_BOUNDS
        .iter()
        .find(|(name, _left, _right)| *name == key)
        .map(|(_name, left, right)| (*left, *right))
        .unwrap_or(("created", "created"))
}

/// BallCourt.business_hours: the calendar's hours, or wall-clock without one.
pub fn raw_hours(calendar: Option<&Calendar>, person: Option<&str>, t1: i64, t2: i64) -> f64 {
    let hours = match calendar {
        Some(calendar) => calendar.business_hours(person, t1, t2),
        None => {
            if t2 <= t1 {
                0.0
            } else {
                (t2 - t1) as f64 / 1e6 / 3600.0
            }
        }
    };
    hours
}

#[derive(Clone, Debug)]
pub struct Cycle {
    pub key: String,
    pub person: Option<String>,
    /// The raw derivation, in the Python's insertion order.
    pub boundaries: Vec<(&'static str, Option<i64>)>,
    /// The ordered bounds the segments read.
    pub ordered: HashMap<&'static str, i64>,
    pub spans: Vec<(i64, i64, Option<String>)>,
    pub touches: Vec<i64>,
    pub rounds: i64,
    pub missing: Vec<&'static str>,
    pub reopens: usize,
    pub out_of_order: usize,
    /// Gaps between consecutive PRs, with no PR open.
    pub gaps: Vec<(i64, i64)>,
    /// The spans' union as disjoint, sorted windows.
    pub windows: Vec<(i64, i64)>,
}

impl Cycle {
    pub fn get(&self, name: &str) -> Option<i64> {
        self.boundaries
            .iter()
            .find(|(key, _value)| *key == name)
            .and_then(|(_key, value)| *value)
    }

    pub fn ordered_of(&self, name: &str) -> Option<i64> {
        self.ordered.get(name).copied()
    }

    /// The touches strictly inside (t1, t2).
    pub fn touches_between(&self, t1: i64, t2: i64) -> &[i64] {
        let low = self.touches.partition_point(|stamp| *stamp <= t1);
        let high = self.touches.partition_point(|stamp| *stamp < t2);
        if low >= high {
            return &[];
        }
        &self.touches[low..high]
    }

    pub fn inside_span(&self, stamp: i64) -> bool {
        match self.windows.binary_search_by(|(start, _end)| start.cmp(&stamp)) {
            Ok(_) => true,
            Err(index) => index > 0 && stamp <= self.windows[index - 1].1,
        }
    }

    /// analysis.jira._active_hours: measured work inside [t1, t2).
    pub fn active_hours(&self, calendar: Option<&Calendar>, t1: i64, t2: i64) -> f64 {
        let mut total = 0.0;
        for (start, end, person) in &self.spans {
            let low = (*start).max(t1);
            let high = (*end).min(t2);
            if high > low {
                total += raw_hours(calendar, person.as_deref(), low, high);
            }
        }
        for stamp in self.touches_between(t1, t2) {
            if !self.inside_span(*stamp) {
                total += TOUCH_HOURS;
            }
        }
        total
    }

    /// analysis.jira.no_pr_open_spans: the parts of [t1, t2) between two PRs.
    pub fn no_pr_open_spans(&self, t1: i64, t2: i64) -> Vec<(i64, i64)> {
        let mut out = Vec::new();
        for (start, end) in &self.gaps {
            let low = (*start).max(t1);
            let high = (*end).min(t2);
            if high > low {
                out.push((low, high));
            }
        }
        out
    }
}

fn merged_windows(spans: &[(i64, i64, Option<String>)]) -> Vec<(i64, i64)> {
    let mut sorted: Vec<&(i64, i64, Option<String>)> = spans.iter().collect();
    sorted.sort_by_key(|span| span.0);
    let mut windows: Vec<(i64, i64)> = Vec::new();
    for (start, end, _person) in sorted {
        if *end <= *start {
            continue;
        }
        match windows.last_mut() {
            Some(last) if *start <= last.1 => {
                if *end > last.1 {
                    last.1 = *end;
                }
            }
            _ => windows.push((*start, *end)),
        }
    }
    windows
}

/// analysis.jira._ordered_segment_bounds: clamp into [created, done-or-snapshot]
/// and make the chain non-decreasing, naming every boundary it moved.
fn ordered_bounds(
    boundaries: &[(&'static str, Option<i64>)],
    end: i64,
) -> (HashMap<&'static str, i64>, usize) {
    let start = boundaries
        .iter()
        .find(|(key, _value)| *key == "created")
        .and_then(|(_key, value)| *value);
    let mut ordered: HashMap<&'static str, i64> = HashMap::new();
    let mut quirks = 0usize;
    let mut previous: Option<i64> = None;
    for name in CHAIN {
        let raw = boundaries
            .iter()
            .find(|(key, _value)| *key == name)
            .and_then(|(_key, value)| *value);
        let mut value = match raw {
            Some(value) => value,
            None => continue,
        };
        let mut moved = false;
        if let Some(start) = start {
            if value < start {
                value = start;
                moved = true;
            }
        }
        if !moved && name != "done" && value > end {
            value = end;
            moved = true;
        }
        if let Some(previous) = previous {
            if value < previous {
                value = previous;
                moved = true;
            }
        }
        if moved {
            quirks += 1;
        }
        ordered.insert(name, value);
        previous = Some(value);
    }
    (ordered, quirks)
}

fn between_pr_gaps(story: &Story, court: &Court) -> Vec<(i64, i64)> {
    let mut prs: Vec<(i64, i64, i64)> = story
        .prs
        .iter()
        .map(|index| &court.prs[*index])
        .map(|state| {
            (
                state.pr.created_ts,
                state.pr.closed_ts.unwrap_or(court.snapshot),
                state.pr.pr_id,
            )
        })
        .collect();
    prs.sort_by_key(|(created, _end, number)| (*created, *number));
    let mut gaps: Vec<(i64, i64)> = Vec::new();
    for pair in prs.windows(2) {
        let (start, end, _number) = pair[0];
        let (next_start, _next_end, _next_number) = pair[1];
        if next_start <= end {
            continue;
        }
        gaps.push((end, next_start));
    }
    gaps
}

/// analysis.jira._cycle, over the story's own events and PRs.
pub fn build(story: &Story, court: &Court) -> Cycle {
    let created = story.start();
    let pointed = story.first_event_at("pointed");
    let sprint = story.first_event_at("sprint_added");
    let started = first_status(story, "in_progress");
    let ready_status = ready_boundary(story);
    let refined = pointed.or(ready_status);
    let ready = ready_status.or(refined);
    let in_review = first_status(story, "in_review");
    let in_verification = first_status(story, "in_verification");
    let status = story.of("status_changed");
    let mut done_stamps: Vec<i64> = status
        .iter()
        .filter(|event| normalize_stage(event.attr_str("to_status")) == "done")
        .filter(|event| started.map(|start| event.ts >= start).unwrap_or(true))
        .map(|event| event.ts)
        .collect();
    done_stamps.sort();
    let first_done = done_stamps.first().copied();
    let reopens: Vec<i64> = status
        .iter()
        .filter(|event| normalize_stage(event.attr_str("from_status")) == "done")
        .filter(|event| normalize_stage(event.attr_str("to_status")) != "done")
        .filter(|event| first_done.map(|first| event.ts >= first).unwrap_or(true))
        .map(|event| event.ts)
        .collect();
    let last_done = done_stamps.last().copied();
    let reopened_and_open = match (reopens.last(), last_done) {
        (Some(reopen), Some(done)) => *reopen >= done,
        _ => false,
    };
    let done = if reopened_and_open {
        None
    } else {
        last_done.or(story.closed)
    };

    let states: Vec<&PrState> = story.prs.iter().map(|index| &court.prs[*index]).collect();
    let pr_open = states.iter().map(|state| state.pr.created_ts).min();
    let mut first_review: Option<i64> = None;
    for state in &states {
        if let Some(event) = crate::load::first_review(state, &court.bots) {
            first_review = Some(match first_review {
                Some(best) if best <= event.ts => best,
                _ => event.ts,
            });
        }
    }
    let mut adds: Vec<i64> = states
        .iter()
        .flat_map(|state| state.events.iter())
        .filter(|event| event.activity == "reviewer_changed")
        .filter(|event| event.attr_str("change") == Some("added"))
        .map(|event| event.ts)
        .collect();
    adds.sort();
    let mut reviewer_added = adds.first().copied().or(pr_open);
    if let (Some(open), Some(added)) = (pr_open, reviewer_added) {
        if added < open {
            reviewer_added = Some(open);
        }
    }
    if let (Some(review), Some(added)) = (first_review, reviewer_added) {
        if added > review {
            reviewer_added = Some(review);
        }
    }
    let merged = states
        .iter()
        .filter_map(|state| {
            if state.pr.state == "merged" {
                state.pr.closed_ts
            } else {
                None
            }
        })
        .max();
    let approval = states
        .iter()
        .flat_map(|state| state.events.iter())
        .filter(|event| event.activity == "pr_approved")
        .filter(|event| merged.map(|merged| event.ts <= merged).unwrap_or(true))
        .map(|event| event.ts)
        .max();

    let boundaries: Vec<(&'static str, Option<i64>)> = vec![
        ("created", created),
        ("ready", ready),
        ("refined", refined),
        ("sprint", sprint),
        ("started", started),
        ("in_review", in_review),
        ("in_verification", in_verification),
        ("pr_open", pr_open),
        ("reviewer_added", reviewer_added),
        ("first_review", first_review),
        ("approval", approval),
        ("merged", merged),
        ("done", done),
        ("first_done", first_done),
    ];
    let missing: Vec<&'static str> = boundaries
        .iter()
        .filter(|(name, value)| value.is_none() && *name != "first_done")
        .map(|(name, _value)| *name)
        .collect();

    let mut spans: Vec<(i64, i64, Option<String>)> = Vec::new();
    let mut touches: Vec<i64> = Vec::new();
    let mut rounds = 0i64;
    for state in &states {
        for interval in court.intervals_of(state) {
            if ACTIVE_PHASES.contains(&interval.phase.as_str()) {
                spans.push((interval.start, interval.end, Some(state.pr.actor.clone())));
            }
        }
        for event in &state.events {
            if TOUCH_ACTIVITIES.contains(&event.activity.as_str()) {
                touches.push(event.ts);
            }
        }
        let (pushes, unapprovals) = crate::load::review_round_events(state, &court.bots);
        rounds += (pushes.len() + unapprovals.len()) as i64;
    }
    for event in story.of("worklogged") {
        let seconds = event.attr_i64("time_spent_seconds").unwrap_or(0);
        let delay = event.attr_i64("log_delay_seconds").unwrap_or(0);
        let start = event.ts - delay * 1_000_000;
        spans.push((start, start + seconds * 1_000_000, Some(event.actor.clone())));
    }
    touches.extend(
        story
            .events
            .iter()
            .filter(|event| TICKET_TOUCHES.contains(&event.activity.as_str()))
            .map(|event| event.ts),
    );
    touches.sort();
    let windows = merged_windows(&spans);

    let person = story
        .actor
        .clone()
        .or_else(|| states.first().map(|state| state.pr.actor.clone()));
    let cycle_end = done.unwrap_or(court.snapshot);
    let (ordered, out_of_order) = ordered_bounds(&boundaries, cycle_end);

    Cycle {
        key: story.key.clone(),
        person,
        boundaries,
        ordered,
        spans,
        touches,
        rounds,
        missing,
        reopens: reopens.len(),
        out_of_order,
        gaps: between_pr_gaps(story, court),
        windows,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn cycle(touches: Vec<i64>, spans: Vec<(i64, i64, Option<String>)>) -> Cycle {
        Cycle {
            key: String::from("DEMO-1"),
            person: None,
            boundaries: Vec::new(),
            ordered: HashMap::new(),
            spans: spans.clone(),
            touches,
            rounds: 0,
            missing: Vec::new(),
            reopens: 0,
            out_of_order: 0,
            gaps: vec![(100, 200)],
            windows: merged_windows(&spans),
        }
    }

    #[test]
    fn touches_between_is_strictly_inside() {
        // analysis.jira.Cycle.touches_between: bisect_right(t1):bisect_left(t2).
        let subject = cycle(vec![10, 20, 20, 30], Vec::new());
        assert_eq!(subject.touches_between(10, 30), &[20, 20]);
        assert_eq!(subject.touches_between(20, 20), &[] as &[i64]);
        assert_eq!(subject.touches_between(30, 10), &[] as &[i64]);
    }

    #[test]
    fn inside_span_uses_merged_windows() {
        let subject = cycle(
            Vec::new(),
            vec![(100, 200, None), (150, 250, None), (400, 400, None)],
        );
        assert!(subject.inside_span(100));
        assert!(subject.inside_span(250));
        assert!(!subject.inside_span(251));
        assert!(!subject.inside_span(400));
    }

    #[test]
    fn active_hours_clips_spans_and_credits_outside_touches() {
        // One span of 2 h wall-clock, a touch inside it (no credit) and one
        // outside it (TOUCH_HOURS), with the window clipping the span.
        let hour = 3_600_000_000i64;
        let subject = cycle(vec![hour * 3], vec![(0, hour * 2, None)]);
        let hours = subject.active_hours(None, hour, hour * 4);
        assert!((hours - (1.0 + TOUCH_HOURS)).abs() < 1e-12, "got {hours}");
    }

    #[test]
    fn no_pr_open_spans_clip_the_gaps() {
        let subject = cycle(Vec::new(), Vec::new());
        assert_eq!(subject.no_pr_open_spans(150, 400), vec![(150, 200)]);
        assert!(subject.no_pr_open_spans(200, 400).is_empty());
    }

    #[test]
    fn verification_splits_only_the_last_segment() {
        let base = segment_keys(false);
        let split = segment_keys(true);
        assert_eq!(base.len(), 9);
        assert_eq!(split.len(), 10);
        assert_eq!(split[8], "merge_verification");
        assert_eq!(split[9], "verification_done");
        assert_eq!(bounds_for("verification_done"), ("in_verification", "done"));
        assert_eq!(label("merge_done"), "merge → done");
    }
}
