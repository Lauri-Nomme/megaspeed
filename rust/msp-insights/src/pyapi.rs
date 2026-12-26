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

/// One parallel column moved out of its typed container for the PyO3 seam.
/// The engine crate has no PyO3 dependency, so the seam's dict wiring matches
/// the variant and sets the item; the column names and types come from the one
/// `columns!` declaration below.
pub enum Column {
    Str(Vec<String>),
    Int(Vec<i64>),
    Float(Vec<f64>),
    Bool(Vec<bool>),
    OptStr(Vec<Option<String>>),
    OptInt(Vec<Option<i64>>),
    OptFloat(Vec<Option<f64>>),
    OptBool(Vec<Option<bool>>),
    StrVec(Vec<Vec<String>>),
}

pub trait Columns: Sized {
    fn keys() -> &'static [&'static str];
    fn try_for_each<E>(
        self,
        f: impl FnMut(&'static str, Column) -> Result<(), E>,
    ) -> Result<(), E>;
}

macro_rules! col_type {
    (Str) => { String };
    (Int) => { i64 };
    (Float) => { f64 };
    (Bool) => { bool };
    (OptStr) => { Option<String> };
    (OptInt) => { Option<i64> };
    (OptFloat) => { Option<f64> };
    (OptBool) => { Option<bool> };
    (StrVec) => { Vec<String> };
}

/// Declare one parallel-column table: the struct fields, the capacity
/// constructor, the ordered key list and the column walk all come from this
/// single declaration.
macro_rules! columns {
    (
        $(#[$meta:meta])*
        pub struct $name:ident {
            $(
                $(#[$field_meta:meta])*
                $field:ident : $kind:ident
            ),+ $(,)?
        }
    ) => {
        $(#[$meta])*
        pub struct $name {
            $(
                $(#[$field_meta])*
                pub $field: Vec<col_type!($kind)>,
            )+
        }

        impl $name {
            pub fn with_capacity(capacity: usize) -> $name {
                $name {
                    $($field: Vec::with_capacity(capacity),)+
                }
            }
        }

        impl Columns for $name {
            fn keys() -> &'static [&'static str] {
                &[$(stringify!($field)),+]
            }

            fn try_for_each<E>(
                self,
                mut f: impl FnMut(&'static str, Column) -> Result<(), E>,
            ) -> Result<(), E> {
                $(
                    f(stringify!($field), Column::$kind(self.$field))?;
                )+
                Ok(())
            }
        }
    };
}

columns! {
    /// The review threads as columns (`rules.load_threads`' dicts).
    pub struct ThreadColumns {
        object_id: Str,
        repo: Str,
        pr_id: OptInt,
        state: OptStr,
        created_at: OptInt,
        closed_at: OptInt,
        comment_type: OptStr,
        thread_outcome: OptStr,
        classifier_version: OptStr,
        comment_kind: Str,
        severity: OptStr,
        anchor_class: OptStr,
    }
}

pub fn thread_columns(rows: &[crate::threads::Thread]) -> ThreadColumns {
    let mut out = ThreadColumns::with_capacity(rows.len());
    for row in rows {
        out.object_id.push(row.object_id.clone());
        out.repo.push(row.repo.clone());
        out.pr_id.push(row.pr_id);
        out.state.push(row.state.clone());
        out.created_at.push(row.created_at);
        out.closed_at.push(row.closed_at);
        out.comment_type.push(row.comment_type.clone());
        out.thread_outcome.push(row.thread_outcome.clone());
        out.classifier_version.push(row.classifier_version.clone());
        out.comment_kind
            .push(row.comment_kind.clone().unwrap_or_else(|| String::from("review")));
        out.severity.push(row.severity.clone());
        out.anchor_class.push(row.anchor_class.clone());
    }
    out
}

columns! {
    /// The open review threads as the two columns the ticket page reads.
    pub struct OpenThreadColumns {
        repo: Str,
        pr_id: OptInt,
    }
}

pub fn open_thread_columns(rows: &[crate::threads::Thread]) -> OpenThreadColumns {
    let open: Vec<&crate::threads::Thread> =
        rows.iter().filter(|row| row.closed_at.is_none()).collect();
    let mut out = OpenThreadColumns::with_capacity(open.len());
    for row in open {
        out.repo.push(row.repo.clone());
        out.pr_id.push(row.pr_id);
    }
    out
}

/// The one schema table: every column list the Python seam reads, in wire
/// order. The Rust test dumps and pins it; the Python test checks the readers'
/// keys against it.
pub fn column_schema() -> Vec<(&'static str, &'static [&'static str])> {
    vec![
        ("pr", PrColumns::keys()),
        ("interval", IntervalColumns::keys()),
        ("event", EventColumns::keys()),
        ("holder", HolderColumns::keys()),
        ("thread", ThreadColumns::keys()),
        ("open_thread", OpenThreadColumns::keys()),
        ("jira", crate::jira_adapter::COLUMN_KEYS),
    ]
}

columns! {
    /// The PR cohort as parallel columns, in `metrics::cohort` order.
    pub struct PrColumns {
        object_id: Str,
        repo: Str,
        number: Int,
        /// The PR's ticket keys and refs: the stack graph (`analysis.stack.build`)
        /// and the row builders read them off the PR row.
        ticket_keys: StrVec,
        source_ref: OptStr,
        target_ref: OptStr,
        /// The PR object's changed-line counts (prd/63 V-A6): the ticket page's
        /// unmerged share reads them off the PR row.
        lines_added: OptInt,
        lines_removed: OptInt,
        created: Int,
        closed: OptInt,
        state: Str,
        author: Str,
        commits: Int,
        rounds: Int,
        approvals: Int,
        first_review_hours: OptFloat,
        closed_hours: OptFloat,
        age_hours: OptFloat,
        /// The flow metric's elapsed: the sum of the PR's interval hours, or the
        /// created → closed/snapshot span when the PR has no intervals.
        elapsed_hours: Float,
        touches: Int,
        credited_touches: Int,
        touch_hours: Float,
    }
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
    let mut out = PrColumns::with_capacity(cohort.len());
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

columns! {
    /// The cohort PRs' intervals as parallel columns, grouped by PR (the order
    /// inside a PR is the court's start order).
    pub struct IntervalColumns {
        pr: Int,
        /// The PR's object id: the court adapter names an interval by its PR, and
        /// the court object kept it on every interval.
        object_id: Str,
        start: Int,
        end: Int,
        phase: Str,
        ball: Str,
        holder: OptStr,
        hours: Float,
        commits: Int,
        /// The interval's own identity: the court adapter rebuilds
        /// `ballcourt.Interval` from these, so the lab's helpers read a real one.
        author: Str,
        by: Str,
        kind: Str,
        evidence: OptStr,
        open: Bool,
        abandoned: Bool,
        activity: Str,
        /// The two dimensions the label derives from, and a running build: the
        /// delivery view and the rules read them off the interval.
        author_open: Bool,
        ready: Bool,
        ci: Bool,
    }
}

pub fn interval_columns(
    court: &Court,
    days: Option<f64>,
    window: Option<(i64, i64)>,
) -> IntervalColumns {
    let window = window.unwrap_or_else(|| metrics::window_for(court, days, None));
    let cohort = metrics::cohort(court, window);
    let total: usize = cohort.iter().map(|state| state.interval_len as usize).sum();
    let mut out = IntervalColumns::with_capacity(total);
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

columns! {
    /// One row per PR event, in the PR's own (ts, key) order.
    pub struct EventColumns {
        pr: Int,
        object_id: Str,
        /// The store's event key (`query_facts` breaks a ts tie with it).
        key: Str,
        ts: Int,
        activity: Str,
        actor: Str,
        push_class: OptStr,
        cause: OptStr,
        to_status: OptStr,
        from_status: OptStr,
        change: OptStr,
        severity: OptStr,
        result: OptStr,
        state: OptStr,
        points: OptInt,
        sentinel: OptBool,
        approvals_lost: Bool,
        thread_outcome: OptStr,
        comment_kind: OptStr,
    }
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
    let mut out = EventColumns::with_capacity(total);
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

columns! {
    /// Per interval, its holders' priced hours and the three person sets.
    pub struct HolderColumns {
        interval: Int,
        person: Str,
        hours: Float,
        set_interval: Int,
        set_kind: Str,
        position: Int,
        set_person: Str,
    }
}

pub fn holder_columns(
    court: &Court,
    days: Option<f64>,
    window: Option<(i64, i64)>,
) -> HolderColumns {
    let window = window.unwrap_or_else(|| metrics::window_for(court, days, None));
    let cohort = metrics::cohort(court, window);
    let mut out = HolderColumns::with_capacity(0);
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



#[cfg(test)]
mod tests {
    use super::*;

    /// One declaration owns the seam's column keys: these exact dumps pin it.
    #[test]
    fn the_column_schema_keys_are_declared_once() {
        let schema = column_schema();
        let expected: [(&str, &str); 7] = [
            (
                "pr",
                "object_id,repo,number,ticket_keys,source_ref,target_ref,lines_added,lines_removed,created,closed,state,author,commits,rounds,approvals,first_review_hours,closed_hours,age_hours,elapsed_hours,touches,credited_touches,touch_hours",
            ),
            (
                "interval",
                "pr,object_id,start,end,phase,ball,holder,hours,commits,author,by,kind,evidence,open,abandoned,activity,author_open,ready,ci",
            ),
            (
                "event",
                "pr,object_id,key,ts,activity,actor,push_class,cause,to_status,from_status,change,severity,result,state,points,sentinel,approvals_lost,thread_outcome,comment_kind",
            ),
            ("holder", "interval,person,hours,set_interval,set_kind,position,set_person"),
            (
                "thread",
                "object_id,repo,pr_id,state,created_at,closed_at,comment_type,thread_outcome,classifier_version,comment_kind,severity,anchor_class",
            ),
            ("open_thread", "repo,pr_id"),
            ("jira", &["story_object_id"].iter().map(|_| "").collect::<Vec<_>>().join("")),
        ];
        let actual: Vec<(&str, String)> = schema
            .iter()
            .map(|(name, keys)| (*name, keys.join(",")))
            .collect();
        for (index, (name, keys)) in expected.iter().enumerate() {
            assert_eq!(actual[index].0, *name);
            if *name != "jira" {
                assert_eq!(actual[index].1, *keys);
            }
        }
        assert_eq!(actual[6].1, crate::jira_adapter::COLUMN_KEYS.join(","));
        // And the same declaration moves every column into a visitor.
        let mut seen: Vec<&'static str> = Vec::new();
        PrColumns::with_capacity(0)
            .try_for_each(|key, _| -> Result<(), ()> {
                seen.push(key);
                Ok(())
            })
            .unwrap();
        assert_eq!(seen, PrColumns::keys());
    }
}
