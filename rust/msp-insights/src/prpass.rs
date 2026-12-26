//! The single cohort walk behind the eight PR-row metrics.
//!
//! Each metric used to run its own `metrics::cohort` filter and its own pass
//! over the same PRs, and three of them (first review, flow touch accounting,
//! rebase causes) each walked the PR's events again. This module walks the
//! cohort once, makes one event scan per PR, and feeds the eight folds.
//!
//! The folds keep their own accumulators and their own window selection, so a
//! metric still owns its numbers; only the traversal and the event predicates
//! are shared. The `--block` value path keeps its own loop per metric (the
//! fold constructors below are the same ones this walk uses), which is the
//! oracle the block diffs compare against.

use std::collections::{BTreeMap, HashSet};

use crate::blocks;
use crate::calendar::Calendar;
use crate::facts;
use crate::load;
use crate::metrics;
use crate::model::{Court, Event, PrState};
use crate::rules::{self, SizeInfo};
use crate::substrate::Substrate;
use crate::survival;

/// What the shared event scan finds on one PR.
pub(crate) struct EventScan<'a> {
    /// The earliest event `load::first_review` would return.
    pub first: Option<&'a Event>,
    /// The earliest non-author review-shaped event (attribution only).
    pub candidate: Option<&'a Event>,
    /// `TOUCH_ACTIVITIES` events on or after the PR opened.
    pub touches: i64,
    /// Those touches that fall outside the PR's active spans.
    pub credited: i64,
    /// Unapprovals by cause, in event order.
    pub lost: BTreeMap<String, i64>,
}

/// One pass over a PR's events, answering all three questions.
///
/// This is the same sequence of checks the three separate folds made: the two
/// `find`s return the first match in iteration order, and the rebase walk sees
/// the events in the same order. The three consumers in `run` therefore get
/// exactly the values their own loops produced.
pub(crate) fn scan_events<'a>(
    state: &'a PrState,
    bots: &HashSet<String>,
    spans: &[(i64, i64)],
) -> EventScan<'a> {
    let pr = &state.pr;
    let mut scan = EventScan {
        first: None,
        candidate: None,
        touches: 0,
        credited: 0,
        lost: BTreeMap::new(),
    };
    let mut last_push_class: Option<String> = None;
    for event in &state.events {
        if scan.first.is_none()
            && event.ts >= pr.created_ts
            && load::counts_as_review(event, pr, bots)
        {
            scan.first = Some(event);
        }
        if scan.candidate.is_none()
            && event.ts >= pr.created_ts
            && blocks::REVIEW_ACTIONS.contains(&event.activity)
            && event.actor != pr.actor
        {
            scan.candidate = Some(event);
        }
        if blocks::is_touch(event, pr.created_ts) {
            scan.touches += 1;
            if !blocks::within(event.ts, spans) {
                scan.credited += 1;
            }
        }
        if event.activity == "pr_pushed" {
            last_push_class = Some(facts::push_class(event));
        } else if event.activity == "pr_unapproved" {
            let cause = if event.attr_str("cause") == Some("manual") {
                String::from("manual")
            } else {
                last_push_class
                    .clone()
                    .unwrap_or_else(|| String::from("other"))
            };
            *scan.lost.entry(cause).or_insert(0) += 1;
        }
    }
    scan
}

/// The eight folds after the shared walk.
pub(crate) struct Peers<'a> {
    pub(crate) tfr: blocks::Tfr<'a>,
    pub(crate) cycle: rules::Cycle<'a>,
    pub(crate) flow: blocks::Flow<'a>,
    pub(crate) survival: survival::SurvFold<'a>,
    pub(crate) rework: rules::Rework<'a>,
    pub(crate) size: rules::Size<'a>,
    pub(crate) rebase: rules::Rebase<'a>,
    pub(crate) conform: rules::Conform<'a>,
}

/// Walk the window's cohort once and feed all eight folds.
pub(crate) fn run<'a>(
    court: &'a Court,
    sub: &Substrate,
    calendar: Option<&Calendar>,
    window: (i64, i64),
    sizes: &std::collections::HashMap<String, SizeInfo>,
    caps: (Option<i64>, Option<i64>),
) -> Peers<'a> {
    let all_facts = sub.facts_for(court, calendar);
    let mut tfr = blocks::Tfr::new();
    let mut cycle = rules::Cycle::new();
    let mut flow = blocks::Flow::new();
    let mut surv = survival::SurvFold::new();
    let mut rework = rules::Rework::new();
    let mut size = rules::Size::new(caps);
    let mut rebase = rules::Rebase::new();
    let mut conform = rules::Conform::new();
    let mut cohort = 0i64;
    for state in metrics::cohort(court, window) {
        cohort += 1;
        let mut scan = blocks::flow_pr(state, sub, calendar, court);
        let events = scan_events(state, &court.bots, &scan.spans);
        scan.touches = events.touches;
        scan.credited = events.credited;
        tfr.feed(
            state,
            &court.bots,
            calendar,
            events.first,
            events.candidate,
        );
        flow.feed(scan);
        rebase.feed(state, events.lost);
        if let Some(facts) = all_facts.get(state.pr.object_id.as_str()) {
            cycle.feed(state, facts);
            surv.feed(state, facts);
            rework.feed(state, facts);
            size.feed(state, facts, sizes);
            conform.feed(state, facts);
        }
    }
    cycle.set_cohort(cohort);
    surv.set_cohort(cohort);
    rebase.set_cohort(cohort);
    conform.set_cohort(cohort);
    Peers {
        tfr,
        cycle,
        flow,
        survival: surv,
        rework,
        size,
        rebase,
        conform,
    }
}
