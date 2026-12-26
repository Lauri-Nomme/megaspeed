//! Flat column queries for the Python seam (docs/pyo3-seam.md).
//!
//! Nothing here is a new computation: the columns are the same court, the same
//! facts and the same per-PR scan the blocks read, shaped so a Python view can
//! aggregate them without crossing an object graph. The two queries are named
//! after what a view needs (PR cohort rows; interval rows), not after storage.

use crate::blocks;
use crate::calendar::Calendar;
use crate::facts;
use crate::metrics;
use crate::model::Court;
use crate::prpass;

/// The PR cohort as parallel columns, in `metrics::cohort` order.
pub struct PrColumns {
    pub object_id: Vec<String>,
    pub repo: Vec<String>,
    pub number: Vec<i64>,
    /// The PR's ticket keys and refs: the stack graph (`analysis.stack.build`)
    /// and the row builders read them off the PR row.
    pub ticket_keys: Vec<Vec<String>>,
    pub source_ref: Vec<Option<String>>,
    pub target_ref: Vec<Option<String>>,
    /// The PR object's changed-line counts (prd/63 V-A6): the ticket page's
    /// unmerged share reads them off the PR row.
    pub lines_added: Vec<Option<i64>>,
    pub lines_removed: Vec<Option<i64>>,
    pub created: Vec<i64>,
    pub closed: Vec<Option<i64>>,
    pub state: Vec<String>,
    pub author: Vec<String>,
    pub commits: Vec<i64>,
    pub rounds: Vec<i64>,
    pub approvals: Vec<i64>,
    pub first_review_hours: Vec<Option<f64>>,
    pub closed_hours: Vec<Option<f64>>,
    pub age_hours: Vec<Option<f64>>,
    /// The flow metric's elapsed: the sum of the PR's interval hours, or the
    /// created → closed/snapshot span when the PR has no intervals.
    pub elapsed_hours: Vec<f64>,
    pub touches: Vec<i64>,
    pub credited_touches: Vec<i64>,
    pub touch_hours: Vec<f64>,
}

/// The disjoint union of a PR's active intervals, in start order.
fn active_spans(court: &Court, state: &crate::model::PrState) -> Vec<(i64, i64)> {
    let mut spans: Vec<(i64, i64)> = Vec::new();
    for interval in court.intervals_of(state) {
        if !blocks::ACTIVE_PHASES.contains(&interval.phase) {
            continue;
        }
        match spans.last_mut() {
            Some(last) if interval.start <= last.1 => {
                if interval.end > last.1 {
                    last.1 = interval.end;
                }
            }
            _ => spans.push((interval.start, interval.end)),
        }
    }
    spans
}

pub fn pr_columns(
    court: &Court,
    calendar: Option<&Calendar>,
    days: Option<f64>,
    all_prs: bool,
) -> PrColumns {
    let all_facts = facts::build(court, calendar);
    // `all_prs`: every PR object the store holds (the loader's `prs` list),
    // not the window's cohort — the court adapter needs the former, because a
    // PR created after the snapshot still exists as an object.
    let cohort = if all_prs {
        court.prs.iter().collect()
    } else {
        metrics::cohort(court, metrics::window_for(court, days, None))
    };
    let mut out = PrColumns {
        object_id: Vec::with_capacity(cohort.len()),
        repo: Vec::with_capacity(cohort.len()),
        number: Vec::with_capacity(cohort.len()),
        ticket_keys: Vec::with_capacity(cohort.len()),
        source_ref: Vec::with_capacity(cohort.len()),
        target_ref: Vec::with_capacity(cohort.len()),
        lines_added: Vec::with_capacity(cohort.len()),
        lines_removed: Vec::with_capacity(cohort.len()),
        created: Vec::with_capacity(cohort.len()),
        closed: Vec::with_capacity(cohort.len()),
        state: Vec::with_capacity(cohort.len()),
        author: Vec::with_capacity(cohort.len()),
        commits: Vec::with_capacity(cohort.len()),
        rounds: Vec::with_capacity(cohort.len()),
        approvals: Vec::with_capacity(cohort.len()),
        first_review_hours: Vec::with_capacity(cohort.len()),
        closed_hours: Vec::with_capacity(cohort.len()),
        age_hours: Vec::with_capacity(cohort.len()),
        elapsed_hours: Vec::with_capacity(cohort.len()),
        touches: Vec::with_capacity(cohort.len()),
        credited_touches: Vec::with_capacity(cohort.len()),
        touch_hours: Vec::with_capacity(cohort.len()),
    };
    for state in &cohort {
        let pr = &state.pr;
        let facts = all_facts.get(pr.object_id.as_str());
        let intervals = court.intervals_of(state);
        let elapsed = if intervals.is_empty() {
            blocks::span_hours(
                calendar,
                None,
                pr.created_ts,
                pr.closed_ts.unwrap_or(court.snapshot),
            )
        } else {
            metrics::py_sum(intervals.iter().map(|interval| interval.hours()))
        };
        let scan = prpass::scan_events(state, &court.bots, &active_spans(court, state));
        out.object_id.push(pr.object_id.clone());
        out.repo.push(pr.repo.clone());
        out.number.push(pr.pr_id);
        out.ticket_keys.push(pr.ticket_keys.clone());
        out.source_ref.push(pr.source_ref.clone());
        out.target_ref.push(pr.target_ref.clone());
        out.lines_added.push(pr.lines_added);
        out.lines_removed.push(pr.lines_removed);
        out.created.push(pr.created_ts);
        out.closed.push(pr.closed_ts);
        out.state.push(pr.state.clone());
        out.author.push(pr.actor.clone());
        out.commits.push(state.commits.len() as i64);
        out.rounds.push(facts.map(|facts| facts.rounds).unwrap_or(0));
        out.approvals.push(facts.map(|facts| facts.approvals).unwrap_or(0));
        out.first_review_hours
            .push(facts.and_then(|facts| facts.first_review_hours));
        out.closed_hours
            .push(facts.and_then(|facts| facts.closed_hours));
        out.age_hours.push(facts.and_then(|facts| facts.age_hours));
        out.elapsed_hours.push(elapsed);
        out.touches.push(scan.touches);
        out.credited_touches.push(scan.credited);
        out.touch_hours
            .push(scan.credited as f64 * blocks::TOUCH_HOURS);
    }
    out
}

/// The cohort PRs' intervals as parallel columns, grouped by PR (the order
/// inside a PR is the court's start order).
pub struct IntervalColumns {
    pub pr: Vec<i64>,
    /// The PR's object id: the court adapter names an interval by its PR, and
    /// the court object kept it on every interval.
    pub object_id: Vec<String>,
    pub start: Vec<i64>,
    pub end: Vec<i64>,
    pub phase: Vec<String>,
    pub ball: Vec<String>,
    pub holder: Vec<Option<String>>,
    pub hours: Vec<f64>,
    pub commits: Vec<i64>,
    /// The interval's own identity: the court adapter rebuilds
    /// `ballcourt.Interval` from these, so the lab's helpers read a real one.
    pub author: Vec<String>,
    pub by: Vec<String>,
    pub kind: Vec<String>,
    pub evidence: Vec<Option<String>>,
    pub open: Vec<bool>,
    pub abandoned: Vec<bool>,
    pub activity: Vec<String>,
    /// The two dimensions the label derives from, and a running build: the
    /// delivery view and the rules read them off the interval.
    pub author_open: Vec<bool>,
    pub ready: Vec<bool>,
    pub ci: Vec<bool>,
}

pub fn interval_columns(
    court: &Court,
    days: Option<f64>,
    window: Option<(i64, i64)>,
) -> IntervalColumns {
    let window = window.unwrap_or_else(|| metrics::window_for(court, days, None));
    let cohort = metrics::cohort(court, window);
    let total: usize = cohort.iter().map(|state| state.interval_len as usize).sum();
    let mut out = IntervalColumns {
        pr: Vec::with_capacity(total),
        object_id: Vec::with_capacity(total),
        start: Vec::with_capacity(total),
        end: Vec::with_capacity(total),
        phase: Vec::with_capacity(total),
        ball: Vec::with_capacity(total),
        holder: Vec::with_capacity(total),
        hours: Vec::with_capacity(total),
        commits: Vec::with_capacity(total),
        author: Vec::with_capacity(total),
        by: Vec::with_capacity(total),
        kind: Vec::with_capacity(total),
        evidence: Vec::with_capacity(total),
        open: Vec::with_capacity(total),
        abandoned: Vec::with_capacity(total),
        activity: Vec::with_capacity(total),
        author_open: Vec::with_capacity(total),
        ready: Vec::with_capacity(total),
        ci: Vec::with_capacity(total),
    };
    for (index, state) in cohort.iter().enumerate() {
        for interval in court.intervals_of(state) {
            out.pr.push(index as i64);
            out.object_id.push(interval.object_id.to_string());
            out.start.push(interval.start);
            out.end.push(interval.end);
            out.phase.push(interval.phase.to_string());
            out.ball.push(interval.ball.to_string());
            out.holder
                .push(interval.ball_person.map(|person| person.to_string()));
            out.hours.push(interval.hours());
            out.commits.push(interval.commits);
            out.author.push(interval.author.to_string());
            out.by.push(interval.by.to_string());
            out.kind.push(interval.kind.to_string());
            out.evidence
                .push(interval.evidence.map(|text| text.to_string()));
            out.open.push(interval.open);
            out.abandoned.push(interval.abandoned);
            out.activity.push(interval.activity.to_string());
            out.author_open.push(interval.author_open);
            out.ready.push(interval.ready);
            out.ci.push(interval.ci);
        }
    }
    out
}

/// One of the already-ported metric blocks, for incremental porting.
pub fn metric_block(
    court: &Court,
    calendar: Option<&Calendar>,
    days: Option<f64>,
    name: &str,
) -> Result<crate::json::Json, String> {
    let window = metrics::window_for(court, days, None);
    let sub = crate::substrate::Substrate::build(court, window, None);
    match name {
        "flow_efficiency" => Ok(blocks::flow_efficiency(court, &sub, calendar, window)),
        "cycle_time" => Ok(crate::rules::cycle_time(court, &sub, calendar, window)),
        "rework_loops" => Ok(crate::rules::rework_loops(court, &sub, calendar, window)),
        "rebase_waste" => Ok(crate::rules::rebase_waste(court, window)),
        "conformance" => Ok(crate::rules::conformance(court, &sub, calendar, window)),
        "time_to_first_review" => Ok(blocks::time_to_first_review(court, calendar, window)),
        "survival" => Ok(crate::survival::time_to_merge(court, &sub, calendar)),
        other => Err(format!(
            "unknown metric {other:?}; the extension exposes flow_efficiency, cycle_time, \
             rework_loops, rebase_waste, conformance, time_to_first_review, survival"
        )),
    }
}

// --------------------------------------------------------------------------- #
// the full data surface: events, holders, stories, sprints
// --------------------------------------------------------------------------- #

/// One row per PR event, in the PR's own (ts, key) order.
pub struct EventColumns {
    pub pr: Vec<i64>,
    pub object_id: Vec<String>,
    /// The store's event key (`query_facts` breaks a ts tie with it).
    pub key: Vec<String>,
    pub ts: Vec<i64>,
    pub activity: Vec<String>,
    pub actor: Vec<String>,
    pub push_class: Vec<Option<String>>,
    pub cause: Vec<Option<String>>,
    pub to_status: Vec<Option<String>>,
    pub from_status: Vec<Option<String>>,
    pub change: Vec<Option<String>>,
    pub severity: Vec<Option<String>>,
    pub result: Vec<Option<String>>,
    pub state: Vec<Option<String>>,
    pub points: Vec<Option<i64>>,
    pub sentinel: Vec<Option<bool>>,
    pub approvals_lost: Vec<bool>,
    pub thread_outcome: Vec<Option<String>>,
    pub comment_kind: Vec<Option<String>>,
}

fn text_opt(value: Option<&str>) -> Option<String> {
    value.map(|text| text.to_string())
}

pub fn event_columns(
    court: &Court,
    days: Option<f64>,
    window: Option<(i64, i64)>,
) -> EventColumns {
    let window = window.unwrap_or_else(|| metrics::window_for(court, days, None));
    let cohort = metrics::cohort(court, window);
    let total: usize = cohort.iter().map(|state| state.events.len()).sum();
    let mut out = EventColumns {
        pr: Vec::with_capacity(total),
        object_id: Vec::with_capacity(total),
        key: Vec::with_capacity(total),
        ts: Vec::with_capacity(total),
        activity: Vec::with_capacity(total),
        actor: Vec::with_capacity(total),
        push_class: Vec::with_capacity(total),
        cause: Vec::with_capacity(total),
        to_status: Vec::with_capacity(total),
        from_status: Vec::with_capacity(total),
        change: Vec::with_capacity(total),
        severity: Vec::with_capacity(total),
        result: Vec::with_capacity(total),
        state: Vec::with_capacity(total),
        points: Vec::with_capacity(total),
        sentinel: Vec::with_capacity(total),
        approvals_lost: Vec::with_capacity(total),
        thread_outcome: Vec::with_capacity(total),
        comment_kind: Vec::with_capacity(total),
    };
    for (index, state) in cohort.iter().enumerate() {
        for event in &state.events {
            let attributes = &event.attributes;
            out.pr.push(index as i64);
            out.object_id.push(state.pr.object_id.clone());
            out.key.push(event.key.clone());
            out.ts.push(event.ts);
            out.activity.push(event.activity.to_string());
            out.actor.push(event.actor.to_string());
            out.push_class.push(text_opt(attributes.push_class.as_deref()));
            out.cause.push(text_opt(attributes.cause.as_deref()));
            out.to_status.push(text_opt(attributes.to_status.as_deref()));
            out.from_status.push(text_opt(attributes.from_status.as_deref()));
            out.change.push(text_opt(attributes.change.as_deref()));
            out.severity.push(text_opt(attributes.severity.as_deref()));
            out.result.push(text_opt(attributes.result.as_deref()));
            out.state.push(text_opt(attributes.state.as_deref()));
            out.points.push(attributes.points);
            out.sentinel.push(attributes.sentinel);
            out.approvals_lost.push(attributes.approvals_lost);
            out.thread_outcome
                .push(text_opt(event.thread_outcome.as_deref()));
            out.comment_kind
                .push(text_opt(event.comment_kind.as_deref()));
        }
    }
    out
}

/// Per interval, its holders' priced hours and the three person sets.
pub struct HolderColumns {
    pub interval: Vec<i64>,
    pub person: Vec<String>,
    pub hours: Vec<f64>,
    pub set_interval: Vec<i64>,
    pub set_kind: Vec<String>,
    pub position: Vec<i64>,
    pub set_person: Vec<String>,
}

pub fn holder_columns(
    court: &Court,
    days: Option<f64>,
    window: Option<(i64, i64)>,
) -> HolderColumns {
    let window = window.unwrap_or_else(|| metrics::window_for(court, days, None));
    let cohort = metrics::cohort(court, window);
    let mut out = HolderColumns {
        interval: Vec::new(),
        person: Vec::new(),
        hours: Vec::new(),
        set_interval: Vec::new(),
        set_kind: Vec::new(),
        position: Vec::new(),
        set_person: Vec::new(),
    };
    let mut index = 0i64;
    for state in &cohort {
        for interval in court.intervals_of(state) {
            for (person, hours) in &interval.holder_hours {
                out.interval.push(index);
                out.person.push(person.to_string());
                out.hours.push(*hours);
            }
            for (kind, people) in [
                ("ball_people", &interval.ball_people),
                ("roster", &interval.roster),
                ("pending_all", &interval.pending_all),
                ("approved", &interval.approved),
            ] {
                for (position, person) in people.iter().enumerate() {
                    out.set_interval.push(index);
                    out.set_kind.push(kind.to_string());
                    out.position.push(position as i64);
                    out.set_person.push(person.to_string());
                }
            }
            index += 1;
        }
    }
    out
}

/// The story table, its event table, the event→sprint links and the reduced
/// sprint membership, all one row per item.
pub struct StoryColumns {
    pub object_id: Vec<String>,
    pub key: Vec<String>,
    pub actor: Vec<Option<String>>,
    pub assignee: Vec<Option<String>>,
    pub reporter: Vec<Option<String>>,
    pub state: Vec<Option<String>>,
    pub created: Vec<Option<i64>>,
    pub closed: Vec<Option<i64>>,
    pub points: Vec<Option<i64>>,
    pub epic: Vec<Option<String>>,
    pub summary_class: Vec<Option<String>>,
    pub issue_type: Vec<Option<String>>,
    pub owner_kind: Vec<Option<String>>,
    pub target_start: Vec<Option<String>>,
    pub target_end: Vec<Option<String>>,
    pub target_start_field: Vec<Option<String>>,
    pub target_end_field: Vec<Option<String>>,
    pub event_story: Vec<i64>,
    pub event_ts: Vec<i64>,
    pub event_activity: Vec<String>,
    pub event_actor: Vec<String>,
    pub event_to_status: Vec<Option<String>>,
    pub event_from_status: Vec<Option<String>>,
    pub event_points: Vec<Option<i64>>,
    pub event_change: Vec<Option<String>>,
    pub event_sprint_id: Vec<Option<i64>>,
    pub event_at_start: Vec<Option<bool>>,
    pub event_time_spent_seconds: Vec<Option<i64>>,
    pub event_log_delay_seconds: Vec<Option<i64>>,
    pub event_log_delay_bucket: Vec<Option<String>>,
    pub link_event: Vec<i64>,
    pub link_position: Vec<i64>,
    pub link_sprint: Vec<String>,
    pub member_story: Vec<i64>,
    pub member_sprint: Vec<i64>,
    pub member_ts: Vec<i64>,
    pub member_added: Vec<bool>,
    pub story_pr: Vec<i64>,
    pub story_pr_index: Vec<i64>,
    pub story_pr_object: Vec<String>,
    pub story_pr_repo: Vec<String>,
}

fn event_sprint_id(event: &crate::jira::StoryEvent) -> Option<i64> {
    event.attributes.sprint_id.or_else(|| {
        event.sprints.iter().find_map(|linked| {
            linked
                .split_once('#')
                .and_then(|(_head, rest)| rest.parse::<i64>().ok())
        })
    })
}

pub fn story_columns(
    data: &crate::jira::JiraData,
    court: &Court,
    days: Option<f64>,
) -> StoryColumns {
    // The window's cohort rule is `analysis.jira.cohort` (story start in the
    // window); "all time" keeps every story, as `jira.load` does.
    let stories: Vec<&crate::jira::Story> = match days {
        Some(days) => {
            let window = metrics::window_for(court, Some(days), None);
            crate::jira::cohort(data, window)
        }
        None => data.stories.iter().collect(),
    };
    let mut out = StoryColumns {
        object_id: Vec::with_capacity(stories.len()),
        key: Vec::with_capacity(stories.len()),
        actor: Vec::with_capacity(stories.len()),
        assignee: Vec::with_capacity(stories.len()),
        reporter: Vec::with_capacity(stories.len()),
        state: Vec::with_capacity(stories.len()),
        created: Vec::with_capacity(stories.len()),
        closed: Vec::with_capacity(stories.len()),
        points: Vec::with_capacity(stories.len()),
        epic: Vec::with_capacity(stories.len()),
        summary_class: Vec::with_capacity(stories.len()),
        issue_type: Vec::with_capacity(stories.len()),
        owner_kind: Vec::with_capacity(stories.len()),
        target_start: Vec::with_capacity(stories.len()),
        target_end: Vec::with_capacity(stories.len()),
        target_start_field: Vec::with_capacity(stories.len()),
        target_end_field: Vec::with_capacity(stories.len()),
        event_story: Vec::new(),
        event_ts: Vec::new(),
        event_activity: Vec::new(),
        event_actor: Vec::new(),
        event_to_status: Vec::new(),
        event_from_status: Vec::new(),
        event_points: Vec::new(),
        event_change: Vec::new(),
        event_sprint_id: Vec::new(),
        event_at_start: Vec::new(),
        event_time_spent_seconds: Vec::new(),
        event_log_delay_seconds: Vec::new(),
        event_log_delay_bucket: Vec::new(),
        link_event: Vec::new(),
        link_position: Vec::new(),
        link_sprint: Vec::new(),
        member_story: Vec::new(),
        member_sprint: Vec::new(),
        member_ts: Vec::new(),
        member_added: Vec::new(),
        story_pr: Vec::new(),
        story_pr_index: Vec::new(),
        story_pr_object: Vec::new(),
        story_pr_repo: Vec::new(),
    };
    for (story_index, story) in stories.iter().enumerate() {
        out.object_id.push(story.object_id.clone());
        out.key.push(story.key.clone());
        out.actor.push(story.actor.clone());
        out.assignee.push(story.assignee.clone());
        out.reporter.push(story.reporter.clone());
        out.state.push(story.state.clone());
        out.created.push(story.created);
        out.closed.push(story.closed);
        out.points.push(story.points);
        out.epic.push(story.epic_key.clone());
        out.summary_class.push(story.summary_class.clone());
        out.issue_type.push(story.issue_type.clone());
        out.owner_kind.push(story.owner_kind.clone());
        out.target_start.push(story.target_start.clone());
        out.target_end.push(story.target_end.clone());
        out.target_start_field.push(story.target_start_field.clone());
        out.target_end_field.push(story.target_end_field.clone());
        for pr_index in &story.prs {
            if let Some(state) = court.prs.get(*pr_index) {
                out.story_pr.push(story_index as i64);
                out.story_pr_index.push(*pr_index as i64);
                out.story_pr_object.push(state.pr.object_id.clone());
                out.story_pr_repo.push(state.pr.repo.clone());
            }
        }
        for event in &story.events {
            let index = out.event_ts.len() as i64;
            let attributes = &event.attributes;
            out.event_story.push(story_index as i64);
            out.event_ts.push(event.ts);
            out.event_activity.push(event.activity.clone());
            out.event_actor.push(event.actor.clone());
            out.event_to_status
                .push(text_opt(attributes.to_status.as_deref()));
            out.event_from_status
                .push(text_opt(attributes.from_status.as_deref()));
            out.event_points.push(attributes.points);
            out.event_change.push(text_opt(attributes.change.as_deref()));
            out.event_sprint_id.push(event_sprint_id(event));
            out.event_at_start.push(attributes.at_start);
            out.event_time_spent_seconds
                .push(attributes.time_spent_seconds);
            out.event_log_delay_seconds
                .push(attributes.log_delay_seconds);
            out.event_log_delay_bucket
                .push(text_opt(attributes.log_delay_bucket.as_deref()));
            for (position, sprint) in event.sprints.iter().enumerate() {
                out.link_event.push(index);
                out.link_position.push(position as i64);
                out.link_sprint.push(sprint.clone());
            }
            if let Some(sprint) = event_sprint_id(event) {
                if event.activity == "sprint_added" || event.activity == "sprint_removed" {
                    out.member_story.push(story_index as i64);
                    out.member_sprint.push(sprint);
                    out.member_ts.push(event.ts);
                    out.member_added.push(event.activity == "sprint_added");
                }
            }
        }
    }
    out
}

/// The SPRINT objects: planning windows and their calendar-free facts.
pub struct SprintColumns {
    pub object_id: Vec<String>,
    pub id: Vec<Option<i64>>,
    pub sprint_no: Vec<Option<i64>>,
    pub state: Vec<Option<String>>,
    pub start: Vec<Option<i64>>,
    pub end: Vec<Option<i64>>,
    pub planned_end: Vec<Option<String>>,
    pub goal_class: Vec<Option<String>>,
}

pub fn sprint_columns(data: &crate::jira::JiraData) -> SprintColumns {
    let mut out = SprintColumns {
        object_id: Vec::with_capacity(data.sprint_rows.len()),
        id: Vec::with_capacity(data.sprint_rows.len()),
        sprint_no: Vec::with_capacity(data.sprint_rows.len()),
        state: Vec::with_capacity(data.sprint_rows.len()),
        start: Vec::with_capacity(data.sprint_rows.len()),
        end: Vec::with_capacity(data.sprint_rows.len()),
        planned_end: Vec::with_capacity(data.sprint_rows.len()),
        goal_class: Vec::with_capacity(data.sprint_rows.len()),
    };
    for sprint in &data.sprint_rows {
        out.object_id.push(sprint.object_id.clone());
        out.id.push(sprint.id);
        out.sprint_no.push(sprint.sprint_no);
        out.state.push(sprint.state.clone());
        out.start.push(sprint.start);
        out.end.push(sprint.end);
        out.planned_end.push(sprint.planned_end.clone());
        out.goal_class.push(sprint.goal_class.clone());
    }
    out
}
