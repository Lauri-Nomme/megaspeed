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
use crate::thresholds;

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
        if !thresholds::ACTIVE_PHASES.contains(&interval.phase) {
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
            .push(scan.credited as f64 * thresholds::TOUCH_HOURS);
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

// --------------------------------------------------------------------------- #
// the event and holder surface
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
                .push(text_opt(event.thread_outcome));
            out.comment_kind
                .push(text_opt(event.comment_kind));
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
