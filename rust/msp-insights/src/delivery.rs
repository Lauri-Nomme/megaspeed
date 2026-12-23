//! analysis/ballcourt.delivery_list: the triage list every delivery surface
//! reads, and analysis/rules.stale_prs, which prices the same rows.
//!
//! One row per open PR with its age, wait, phase clocks, charges and
//! benchmarks; stale_prs reads the row slice the rule needs from the same
//! builder, so the rule and /api/delivery can never quote a different fact.

use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};

use crate::blocks::{drill_order, rows_json};
use crate::calendar::Calendar;
use crate::json::*;
use crate::metrics::{self, hours_of, pyr};
use crate::model::{is_synthetic, Court, Interval, Pr};
use crate::substrate::Substrate;

pub const BUSINESS_HOURS_PER_DAY: f64 = 8.0;
pub const STALE_BUSINESS_DAYS: f64 = 5.0;
pub const PARENT_KEY_SHARE: f64 = 0.25;
pub const PARENT_KEY_MIN_PRS: i64 = 3;
pub const WAITING_WEEK_HOURS: f64 = 40.0;
pub const STALLED_MULTIPLE: f64 = 3.0;
pub const STALLED_FLOOR_HOURS: f64 = 40.0;
pub const BENCHMARK_MIN_N: usize = 10;
pub const WAIT_BENCHMARK_BASIS: &str =
    "median current wait over the window cohort (open PRs)";
pub const PHASE_BENCHMARK_BASIS: &str =
    "median hours in the same PR phase over merged PRs";
pub const READY_TO_MERGE: &str = "ready to merge";
pub const REVIEW_QUEUE: &str = "review queue";
pub const SNAPSHOT_PHASE: &str = "unobserved";

/// analysis.ballcourt.human_hours: the shared "Nd Nh" rendering (8 h days).
pub fn human_hours(hours: Option<f64>) -> String {
    let hours = match hours {
        Some(hours) => hours,
        None => return String::from("—"),
    };
    let minutes = (hours * 60.0).round() as i64;
    if minutes < 60 {
        return format!("{minutes} min");
    }
    let whole = minutes / 60;
    let rest = minutes % 60;
    if whole < 8 {
        return if rest == 0 {
            format!("{whole} h")
        } else {
            format!("{whole} h {rest} min")
        };
    }
    let days = whole / 8;
    let rest_hours = whole % 8;
    format!("{days} d {rest_hours} h")
}

// ------------------------------------------------------------------------- //
// benchmark (analysis/benchmark.py): a value next to its cohort median
// ------------------------------------------------------------------------- //

/// A cohort's size and median, computed once per cohort.
///
/// The Python recomputes both per row: `benchmark.contrast` calls
/// `stats`, which calls `median`, which sorts the whole cohort — for each of
/// the 56 rows and each of its phases. Sorting once per phase is the same
/// answer for O(rows x phases) fewer sorts.
pub struct Cohort {
    n: usize,
    median: Option<f64>,
}

impl Cohort {
    fn of(values: &[f64]) -> Cohort {
        let mut ordered: Vec<f64> = values.to_vec();
        ordered.sort_by(|left, right| left.partial_cmp(right).unwrap());
        let median = if ordered.is_empty() {
            None
        } else {
            let middle = ordered.len() / 2;
            if ordered.len() % 2 == 1 {
                Some(ordered[middle])
            } else {
                Some((ordered[middle - 1] + ordered[middle]) / 2.0)
            }
        };
        Cohort {
            n: ordered.len(),
            median,
        }
    }
}

/// benchmark.stats: the cohort half of a contrast.
fn bench_stats(cohort: &Cohort, basis: &str) -> Json {
    let available =
        matches!(cohort.median, Some(value) if value > 0.0) && cohort.n >= BENCHMARK_MIN_N;
    let note = if available {
        Json::Null
    } else if cohort.n < BENCHMARK_MIN_N && cohort.median.is_some() {
        jstr(format!(
            "cohort too small (N={} < {}) — no benchmark shown",
            cohort.n, BENCHMARK_MIN_N
        ))
    } else {
        jstr("no measured value in the cohort, so there is no median")
    };
    let mut out = jobject();
    out.set("available", Json::from(available))
        .set(
            "median",
            jopt_float(cohort.median.map(|value| pyr(value, 2))),
        )
        .set("n", Json::from(cohort.n as i64))
        .set("min_n", Json::from(BENCHMARK_MIN_N as i64))
        .set("basis", jstr(basis))
        .set("note", note);
    out
}

/// benchmark.contrast: one duration, its cohort, the multiple.
fn bench_contrast(value: Option<f64>, cohort: &Cohort, basis: &str) -> Json {
    let mut out = bench_stats(cohort, basis);
    out.set("value", jopt_float(value.map(|value| pyr(value, 2))))
        .set("multiple", Json::Null);
    let value = match value {
        Some(value) => value,
        None => {
            out.set("note", jstr("no measured value to compare"));
            return out;
        }
    };
    let available = matches!(out.get("available"), Some(Json::Bool(true)));
    if !available {
        return out;
    }
    if let Some(median) = cohort.median {
        // The Python divides by the *rounded* median it publishes, not the raw
        // one: `contrast` reads `result["median"]` back out of `stats`.
        out.set("multiple", Json::from(pyr(value / pyr(median, 2), 2)));
    }
    out
}

fn read_f64(value: Option<&Json>) -> Option<f64> {
    value.and_then(|value| value.as_f64())
}

fn read_bool(value: Option<&Json>) -> bool {
    matches!(value, Some(Json::Bool(true)))
}

// ------------------------------------------------------------------------- //
// the derived phase and the person's own clock (prd/102 P3)
// ------------------------------------------------------------------------- //

/// analysis.ballcourt.phase_of: the measured phase, or the page's now.
fn phase_of(interval: Option<&Interval>, last_measured: Option<&Interval>) -> String {
    let interval = match interval {
        Some(interval) => interval,
        None => return String::from("no events"),
    };
    if interval.phase != SNAPSHOT_PHASE {
        return interval.phase.clone();
    }
    if !interval.pending_all.is_empty() {
        return String::from("review");
    }
    if interval.ci && !interval.author_open {
        return String::from("ci");
    }
    if interval.author_open || interval.ball == "author" {
        if let Some(last) = last_measured {
            if last.phase == "rebasing" {
                return String::from("rebasing");
            }
            if last.phase == "active" && last.commits > 0 {
                return String::from("active");
            }
        }
        return String::from("waiting");
    }
    if let Some(last) = last_measured {
        return last.phase.clone();
    }
    if interval.ball == "ready" || interval.ball == "review" {
        return String::from("review");
    }
    interval.phase.clone()
}

fn sorted_intervals<'a>(intervals: &[&'a Interval]) -> Vec<&'a Interval> {
    let mut ordered = intervals.to_vec();
    ordered.sort_by_key(|interval| (interval.start, interval.end));
    ordered
}

fn derived_phases(intervals: &[&Interval]) -> Vec<String> {
    let mut derived = Vec::with_capacity(intervals.len());
    let mut measured: Option<&Interval> = None;
    for interval in intervals {
        derived.push(phase_of(Some(interval), measured));
        if interval.measured() {
            measured = Some(interval);
        }
    }
    derived
}

/// analysis.ballcourt.phase_run: business hours in the derived phase at the tail.
fn phase_run(intervals: &[&Interval]) -> Option<f64> {
    let ordered = sorted_intervals(intervals);
    if ordered.is_empty() {
        return None;
    }
    let derived = derived_phases(&ordered);
    let phase = derived[derived.len() - 1].clone();
    let mut hours = 0.0;
    for position in (0..derived.len()).rev() {
        if derived[position] != phase {
            break;
        }
        hours += ordered[position].hours();
    }
    Some(pyr(hours, 2))
}

/// analysis.ballcourt.phase_cohort: phase -> one sample per merged PR.
fn phase_cohort(court: &Court) -> HashMap<String, Vec<f64>> {
    let mut out: HashMap<String, Vec<f64>> = HashMap::new();
    for state in &court.prs {
        if state.pr.state != "merged" || state.pr.closed_ts.is_none() {
            continue;
        }
        let mut spans: BTreeMap<String, f64> = BTreeMap::new();
        for interval in &state.intervals {
            if interval.hours() > 0.0 {
                *spans.entry(interval.phase.clone()).or_insert(0.0) += pyr(interval.hours(), 2);
            }
        }
        for (phase, hours) in spans {
            out.entry(phase).or_default().push(pyr(hours, 2));
        }
    }
    out
}

fn phase_benchmarks(cohorts: &HashMap<String, Cohort>) -> Json {
    let mut out = jobject();
    let mut phases: Vec<&String> = cohorts.keys().collect();
    phases.sort();
    for phase in phases {
        if let Some(cohort) = cohorts.get(phase) {
            out.set(phase, bench_stats(cohort, PHASE_BENCHMARK_BASIS));
        }
    }
    out
}

// ------------------------------------------------------------------------- //
// charges: one clock per person who owes
// ------------------------------------------------------------------------- //

#[derive(Clone, Debug)]
pub struct Charge {
    pub person: String,
    pub role: String,
    pub asked_since: Option<i64>,
    pub hours: Option<f64>,
    pub charged: bool,
}

impl Charge {
    fn fields(&self) -> Json {
        let mut out = jobject();
        out.set("person", jstr(&self.person))
            .set("role", jstr(&self.role))
            .set("asked_since", jopt_str(self.asked_since.map(metrics::iso)))
            .set("turn_h", jopt_float(self.hours))
            .set("charged", Json::from(self.charged));
        out
    }
}

fn open_charges(court: &Court) -> HashMap<(String, String), Charge> {
    let mut out: HashMap<(String, String), Charge> = HashMap::new();
    for state in &court.prs {
        let ordered = sorted_intervals(&state.intervals.iter().collect::<Vec<_>>());
        if ordered.is_empty() {
            continue;
        }
        let author = state.pr.actor.as_str();
        for person in ordered[ordered.len() - 1].person_holders() {
            let mut run: Vec<&Interval> = Vec::new();
            for interval in ordered.iter().rev() {
                if interval.abandoned || !interval.person_holders().contains(&person) {
                    break;
                }
                run.push(interval);
            }
            if run.is_empty() {
                continue;
            }
            let role = if person == author {
                "author"
            } else if court.sentinels.contains(&person) {
                "sentinel"
            } else {
                "reviewer"
            };
            let asked_since = run.iter().map(|interval| interval.start).min();
            let hours = pyr(
                metrics::py_sum(run.iter().map(|interval| interval.hours_for(&person))),
                2,
            );
            out.insert(
                (state.pr.object_id.clone(), person.clone()),
                Charge {
                    person,
                    role: String::from(role),
                    asked_since,
                    hours: Some(hours),
                    charged: true,
                },
            );
        }
    }
    out
}

fn charge_for(
    charges: &HashMap<(String, String), Charge>,
    object_id: &str,
    person: &str,
    role: &str,
) -> Charge {
    match charges.get(&(object_id.to_string(), person.to_string())) {
        Some(charge) => charge.clone(),
        None => Charge {
            person: person.to_string(),
            role: role.to_string(),
            asked_since: None,
            hours: None,
            charged: false,
        },
    }
}

/// analysis.ballcourt.holder_attribution: the one holder string a queue cell prints.
fn holder_attribution(
    latest: Option<&Interval>,
    author: Option<&str>,
    sentinels: &BTreeSet<String>,
    bots: &HashSet<String>,
) -> (String, String) {
    let mut people: BTreeMap<String, String> = BTreeMap::new();
    if let Some(latest) = latest {
        for person in latest.person_holders() {
            if person.is_empty() || bots.contains(&person) {
                continue;
            }
            let role = if author == Some(person.as_str()) {
                "author"
            } else if sentinels.contains(&person) {
                "sentinel"
            } else {
                "review"
            };
            people.insert(person, String::from(role));
        }
        if let Some(author) = author {
            if latest.author_open && !bots.contains(author) {
                people.insert(author.to_string(), String::from("author"));
            }
        }
    }
    if !people.is_empty() {
        let label = people.keys().cloned().collect::<Vec<String>>().join(" + ");
        let role = if people.len() == 1 {
            people.values().next().cloned().unwrap_or_default()
        } else {
            String::new()
        };
        return (label, role);
    }
    let ready = matches!(latest, Some(latest)
        if (latest.ball == "ready" || latest.ready) && !latest.author_open);
    if ready {
        return (String::from(READY_TO_MERGE), String::from("merge"));
    }
    (String::from(REVIEW_QUEUE), String::from("review"))
}

// ------------------------------------------------------------------------- //
// delivery_list
// ------------------------------------------------------------------------- //

fn last_by_end<'a>(intervals: &[&'a Interval], measured_only: bool) -> Option<&'a Interval> {
    let mut best: Option<&Interval> = None;
    for interval in intervals {
        if measured_only && !interval.measured() {
            continue;
        }
        best = Some(match best {
            Some(previous) if interval.end < previous.end => previous,
            _ => interval,
        });
    }
    best
}

/// analysis.ballcourt.delivery_list.
pub fn delivery_list(
    court: &Court,
    sub: &Substrate,
    calendar: Option<&Calendar>,
    window: (i64, i64),
    stale_business_days: f64,
    done_tickets: &BTreeSet<String>,
) -> Json {
    let (start, end) = window;
    let snapshot = court.snapshot;
    let parents = sub.parents(court);

    let mut last_event: HashMap<&str, &Interval> = HashMap::new();
    let mut last_measured: HashMap<&str, &Interval> = HashMap::new();
    for interval in &court.intervals {
        match last_event.get(interval.object_id.as_str()) {
            Some(previous) if interval.end < previous.end => {}
            _ => {
                last_event.insert(interval.object_id.as_str(), interval);
            }
        }
        if !interval.measured() {
            continue;
        }
        match last_measured.get(interval.object_id.as_str()) {
            Some(previous) if interval.end < previous.end => {}
            _ => {
                last_measured.insert(interval.object_id.as_str(), interval);
            }
        }
    }

    let mut commit_totals: HashMap<&str, i64> = HashMap::new();
    let mut phase_hours: HashMap<&str, BTreeMap<String, f64>> = HashMap::new();
    for state in &court.prs {
        commit_totals.insert(state.pr.object_id.as_str(), state.commits.len() as i64);
        let mut spans: BTreeMap<String, f64> = BTreeMap::new();
        for interval in &state.intervals {
            if interval.hours() > 0.0 {
                *spans.entry(interval.phase.clone()).or_insert(0.0) += pyr(interval.hours(), 2);
            }
        }
        let rounded: BTreeMap<String, f64> = spans
            .into_iter()
            .map(|(phase, hours)| (phase, pyr(hours, 2)))
            .collect();
        phase_hours.insert(state.pr.object_id.as_str(), rounded);
    }

    // Dependents are other open PRs on the same story ticket.
    let mut open_tickets: HashMap<&str, BTreeSet<&str>> = HashMap::new();
    for state in &court.prs {
        if state.pr.closed_ts.is_some() {
            continue;
        }
        for key in &state.pr.ticket_keys {
            if !parents.contains(key) {
                open_tickets
                    .entry(key.as_str())
                    .or_default()
                    .insert(state.pr.object_id.as_str());
            }
        }
    }

    let charges = open_charges(court);
    let mut rows: Vec<Json> = Vec::new();
    let mut seen: HashSet<&str> = HashSet::new();
    for state in &court.prs {
        let pr: &Pr = &state.pr;
        if !seen.insert(pr.object_id.as_str()) {
            continue;
        }
        if pr.closed_ts.is_some() {
            continue;
        }
        let object_id = pr.object_id.as_str();
        let empty: Vec<&Interval> = Vec::new();
        let intervals: &Vec<&Interval> = sub.by_pr.get(object_id).unwrap_or(&empty);
        let tail = last_by_end(intervals, false);
        let current = last_by_end(intervals, true);
        let waiting_since = match (tail, current) {
            (Some(tail), _) => tail.start,
            (None, Some(current)) => current.start,
            _ => pr.created_ts,
        };
        let author_open = tail
            .map(|interval| interval.author_open)
            .or_else(|| current.map(|interval| interval.author_open))
            .unwrap_or(false);
        let roster: Vec<String> = tail
            .map(|interval| interval.roster.clone())
            .or_else(|| current.map(|interval| interval.roster.clone()))
            .unwrap_or_default();
        let latest = tail.or(current);
        let owes: Vec<String> = latest
            .map(|interval| {
                interval
                    .pending_all
                    .iter()
                    .filter(|person| !is_synthetic(person))
                    .cloned()
                    .collect()
            })
            .unwrap_or_default();
        let waiting_on: Vec<String> = if !roster.is_empty() || !owes.is_empty() {
            let mut people: BTreeSet<String> = owes.into_iter().collect();
            if author_open && !court.bots.contains(&pr.actor) {
                people.insert(pr.actor.clone());
            }
            people.into_iter().collect()
        } else {
            let holders = tail
                .map(|interval| interval.holders())
                .or_else(|| current.map(|interval| interval.holders()))
                .unwrap_or_default();
            holders
                .into_iter()
                .filter(|person| !is_synthetic(person))
                .collect()
        };
        let pending: Vec<String> = waiting_on
            .iter()
            .filter(|person| **person != pr.actor)
            .cloned()
            .collect();
        let approved: Vec<String> = latest
            .map(|interval| interval.approved.clone())
            .unwrap_or_default();
        let ball = tail
            .map(|interval| interval.ball.clone())
            .or_else(|| current.map(|interval| interval.ball.clone()))
            .unwrap_or_else(|| String::from("unknown"));
        let role_label = if ball == "review" || ball == "sentinel" {
            String::from("review")
        } else {
            ball.clone()
        };
        let owner = latest.and_then(|interval| interval.owner());
        let waiting_for = owner.clone().unwrap_or_else(|| role_label.clone());
        let mut waiting_roles: Vec<(String, Json)> = Vec::new();
        for person in &waiting_on {
            let role = if *person == pr.actor {
                "author"
            } else if court.sentinels.contains(person) {
                "sentinel"
            } else {
                "review"
            };
            waiting_roles.push((person.clone(), jstr(role)));
        }
        let ball_label = tail
            .map(|interval| interval.ball_label())
            .or_else(|| current.map(|interval| interval.ball_label()))
            .unwrap_or_else(|| role_label.clone());
        let (holder_label, holder_role) = holder_attribution(
            latest,
            Some(pr.actor.as_str()),
            &court.sentinels,
            &court.bots,
        );
        let waiting_hours = hours_of(match calendar {
            Some(calendar) => {
                calendar.business_hours(Some(&waiting_for), waiting_since, snapshot) * 3600.0
            }
            None => ((snapshot - waiting_since) as f64 / 1e6).max(0.0),
        });
        let age_hours = hours_of(match calendar {
            Some(calendar) => calendar.business_hours(None, pr.created_ts, snapshot) * 3600.0,
            None => ((snapshot - pr.created_ts) as f64 / 1e6).max(0.0),
        });
        let story_keys: Vec<String> = pr
            .ticket_keys
            .iter()
            .filter(|key| !parents.contains(*key))
            .cloned()
            .collect();
        let dependents: i64 = if story_keys.is_empty() {
            0
        } else {
            let mut union: BTreeSet<&str> = BTreeSet::new();
            for key in &story_keys {
                if let Some(objects) = open_tickets.get(key.as_str()) {
                    union.extend(objects.iter().copied());
                }
            }
            union.remove(object_id);
            union.len() as i64
        };
        let kind = tail
            .map(|interval| interval.kind.clone())
            .filter(|kind| !kind.is_empty())
            .unwrap_or_else(|| String::from("no_events"));
        let age_business_days = pyr(age_hours / BUSINESS_HOURS_PER_DAY, 2);
        let mut done_keys: Vec<String> = story_keys
            .iter()
            .filter(|key| done_tickets.contains(*key))
            .cloned()
            .collect();
        done_keys.sort();
        let mut stale_reasons: Vec<String> = Vec::new();
        if age_business_days > stale_business_days {
            stale_reasons.push(format!(
                "open {} (limit {})",
                human_hours(Some(age_hours)),
                human_hours(Some(stale_business_days * BUSINESS_HOURS_PER_DAY))
            ));
        }
        if !done_keys.is_empty() {
            stale_reasons.push(format!(
                "ticket {} is Done in Jira but this PR is open",
                done_keys.join(", ")
            ));
        }
        let unobserved = tail.map(|interval| interval.phase == SNAPSHOT_PHASE).unwrap_or(false);
        let latest = tail.or(current);
        let phase_now = phase_of(latest, current);
        let phase_h = phase_run(states_intervals(sub, object_id));
        let row_charges: Vec<Json> = waiting_on
            .iter()
            .filter(|person| !court.bots.contains(*person) && !is_synthetic(person))
            .map(|person| {
                let role = if *person == pr.actor && author_open {
                    "author"
                } else if court.sentinels.contains(person) {
                    "sentinel"
                } else {
                    "reviewer"
                };
                charge_for(&charges, object_id, person, role).fields()
            })
            .collect();
        let short = pr.repo.rsplit('/').next().unwrap_or(&pr.repo);
        let mut row = jobject();
        row.set("object_id", jstr(object_id))
            .set("id", jstr(format!("{short}#{}", pr.pr_id)))
            .set("repo", jstr(&pr.repo))
            .set("repo_short", jstr(short))
            .set("number", Json::from(pr.pr_id))
            .set(
                "tickets",
                Json::Array(pr.ticket_keys.iter().cloned().map(Json::from).collect()),
            )
            .set(
                "story_tickets",
                Json::Array(story_keys.iter().cloned().map(Json::from).collect()),
            )
            .set("author", jstr(&pr.actor))
            .set("state", jstr(&pr.state))
            .set("ball", jstr(&ball))
            .set("waiting_for", jstr(&waiting_for))
            .set(
                "waiting_on",
                Json::Array(waiting_on.iter().cloned().map(Json::from).collect()),
            )
            .set("waiting_roles", jobject_of(waiting_roles))
            .set("ball_label", jstr(&ball_label))
            .set("holder_label", jstr(&holder_label))
            .set("holder_role", jstr(&holder_role))
            .set("stale", Json::from(!stale_reasons.is_empty()))
            .set(
                "stale_reasons",
                Json::Array(stale_reasons.iter().cloned().map(Json::from).collect()),
            )
            .set("stale_business_days", Json::from(stale_business_days))
            .set("age_business_days", Json::from(age_business_days))
            .set("unobserved", Json::from(unobserved))
            .set(
                "unobserved_since",
                jopt_str(if unobserved {
                    tail.map(|interval| metrics::iso(interval.start))
                } else {
                    None
                }),
            )
            .set(
                "stalled_h",
                jopt_float(if unobserved {
                    tail.map(|interval| {
                        hours_of(match calendar {
                            Some(calendar) => {
                                calendar.business_hours(None, interval.start, snapshot) * 3600.0
                            }
                            None => ((snapshot - interval.start) as f64 / 1e6).max(0.0),
                        })
                    })
                } else {
                    None
                }),
            )
            .set("author_open", Json::from(author_open))
            .set("doubly_blocked", Json::from(author_open && !pending.is_empty()))
            .set(
                "ready_since",
                jopt_str(if ball == "ready" {
                    Some(metrics::iso(waiting_since))
                } else {
                    None
                }),
            )
            .set("reviewers_total", Json::from(roster.len() as i64))
            .set("reviewers_pending", Json::from(pending.len() as i64))
            .set("reviewers_approved", Json::from(approved.len() as i64))
            .set(
                "approved",
                Json::Array(approved.iter().cloned().map(Json::from).collect()),
            )
            .set("phase", jstr(&phase_now))
            .set(
                "last_phase",
                jstr(current
                    .map(|interval| interval.phase.clone())
                    .unwrap_or_else(|| String::from("no events"))),
            )
            .set("kind", jstr(&kind))
            .set(
                "last_event",
                jopt_str(tail.map(|interval| metrics::iso(interval.start))),
            )
            .set(
                "last_event_activity",
                jstr(match tail {
                    Some(interval) if !interval.activity.is_empty() => interval.activity.clone(),
                    _ => kind.clone(),
                }),
            )
            .set(
                "last_event_actor",
                jopt_str(tail.map(|interval| interval.by.clone())),
            )
            .set(
                "ci",
                Json::from(latest.map(|interval| interval.ci).unwrap_or(false)),
            )
            .set(
                "rebasing",
                Json::from(matches!(current, Some(interval) if interval.phase == "rebasing")),
            )
            .set("waiting_since", jstr(metrics::iso(waiting_since)))
            .set("waiting_hours", Json::from(waiting_hours))
            .set("age_hours", Json::from(age_hours))
            .set("charges", Json::Array(row_charges))
            .set("phase_h", jopt_float(phase_h))
            .set("open_h", Json::from(age_hours))
            .set(
                "blocked",
                Json::from(
                    ball != "ready"
                        && matches!(
                            kind.as_str(),
                            "pr_needs_work"
                                | "pr_unapproved"
                                | "needs_work"
                                | "blocker_comment"
                                | "unapproved"
                        ),
                ),
            )
            .set("dependents", Json::from(dependents))
            .set("impact_hours", Json::from(pyr(dependents as f64 * waiting_hours, 1)))
            .set(
                "measured_hours",
                Json::from(match current {
                    Some(interval) => pyr(interval.hours(), 1),
                    None => 0.0,
                }),
            )
            .set(
                "commits",
                Json::from(commit_totals.get(object_id).copied().unwrap_or(0)),
            )
            .set(
                "phase_hours",
                jobject_of(
                    phase_hours
                        .get(object_id)
                        .map(|spans| {
                            spans
                                .iter()
                                .map(|(phase, hours)| (phase.clone(), Json::from(*hours)))
                                .collect()
                        })
                        .unwrap_or_default(),
                ),
            )
            .set(
                "in_window",
                Json::from(matches!(tail, Some(interval)
                    if interval.start < end && interval.end > start)),
            );
        let _ = owner;
        rows.push(row);
    }
    let open_total = rows.len();

    rows.sort_by(|left, right| {
        let flag = |row: &Json| read_bool(row.get("blocked"));
        let number = |row: &Json, key: &str| read_f64(row.get(key)).unwrap_or(0.0);
        flag(right)
            .cmp(&flag(left))
            .then(
                number(right, "impact_hours")
                    .partial_cmp(&number(left, "impact_hours"))
                    .unwrap_or(std::cmp::Ordering::Equal),
            )
            .then(
                number(right, "waiting_hours")
                    .partial_cmp(&number(left, "waiting_hours"))
                    .unwrap_or(std::cmp::Ordering::Equal),
            )
    });

    let mut wait_cohort_values: Vec<f64> = rows
        .iter()
        .filter(|row| read_bool(row.get("in_window")))
        .filter_map(|row| read_f64(row.get("waiting_hours")))
        .collect();
    if wait_cohort_values.is_empty() {
        wait_cohort_values = rows
            .iter()
            .filter_map(|row| read_f64(row.get("waiting_hours")))
            .collect();
    }
    // One cohort, one sort: the Python sorts the same cohort again for every
    // row that quotes it.
    let wait_cohort = Cohort::of(&wait_cohort_values);
    let mut phase_cohorts: HashMap<String, Cohort> = HashMap::new();
    for (phase, values) in phase_cohort(court) {
        phase_cohorts.insert(phase, Cohort::of(&values));
    }
    let empty_cohort = Cohort { n: 0, median: None };
    for row in rows.iter_mut() {
        let wait = read_f64(row.get("waiting_hours"));
        row.set(
            "wait_benchmark",
            bench_contrast(wait, &wait_cohort, WAIT_BENCHMARK_BASIS),
        );
        let phase_hours = match row.get("phase_hours") {
            Some(Json::Object(map)) => map.clone(),
            _ => JsonMap::new(),
        };
        let mut benchmarks = jobject();
        for (phase, hours) in &phase_hours {
            let cohort = phase_cohorts.get(phase).unwrap_or(&empty_cohort);
            benchmarks.set(
                phase,
                bench_contrast(hours.as_f64(), cohort, PHASE_BENCHMARK_BASIS),
            );
        }
        row.set("phase_benchmarks", benchmarks);
    }

    for row in rows.iter_mut() {
        let phase = match row.get("phase") {
            Some(Json::String(phase)) => phase.clone(),
            _ => String::from("no events"),
        };
        let bench_median = row
            .get("phase_benchmarks")
            .and_then(|benchmarks| benchmarks.get(&phase))
            .and_then(|bench| {
                let available = read_bool(bench.get("available"));
                let median = read_f64(bench.get("median"));
                if available && median.is_some() {
                    median
                } else {
                    None
                }
            });
        let threshold = match bench_median {
            Some(median) => STALLED_FLOOR_HOURS.max(STALLED_MULTIPLE * median),
            None => STALLED_FLOOR_HOURS,
        };
        row.set("stalled_threshold_h", Json::from(pyr(threshold, 2)));
        let unobserved = read_bool(row.get("unobserved"));
        let stalled_h = read_f64(row.get("stalled_h"));
        let stalled = unobserved && matches!(stalled_h, Some(hours) if hours >= pyr(threshold, 2));
        row.set("stalled", Json::from(stalled));
    }

    let blocked = rows
        .iter()
        .filter(|row| read_bool(row.get("blocked")))
        .count();
    let oldest = rows
        .iter()
        .filter(|row| !read_bool(row.get("blocked")))
        .filter(|row| read_f64(row.get("waiting_hours")).unwrap_or(0.0) >= WAITING_WEEK_HOURS)
        .count();
    let ready = rows
        .iter()
        .filter(|row| matches!(row.get("ball"), Some(Json::String(ball)) if ball == "ready"))
        .count();
    let count_if = |key: &str| rows.iter().filter(|row| read_bool(row.get(key))).count() as i64;
    let waiting_over_week = rows
        .iter()
        .filter(|row| read_f64(row.get("waiting_hours")).unwrap_or(0.0) >= WAITING_WEEK_HOURS)
        .count() as i64;

    let mut out = jobject();
    out.set("ok", Json::from(true))
        .set("hours_mode", jstr(court.hours_mode()))
        .set(
            "assumption",
            jstr(match calendar {
                Some(calendar) => calendar.describe(),
                None => String::from("wall clock: no calendar configured"),
            }),
        )
        .set(
            "impact_note",
            jstr("impact = other OPEN PRs on the same story ticket × current wait (≈); \
shared parent/epic keys are excluded and a PR counts once"),
        )
        .set(
            "parent_keys",
            Json::Array(
                parents
                    .iter()
                    .cloned()
                    .collect::<BTreeSet<String>>()
                    .into_iter()
                    .map(Json::from)
                    .collect(),
            ),
        )
        .set(
            "parent_key_note",
            jstr(format!(
                "v1 heuristic: a ticket key on >= {}% of PRs (min {}) is treated as a parent/epic link",
                (PARENT_KEY_SHARE * 100.0) as i64,
                PARENT_KEY_MIN_PRS
            )),
        )
        .set("snapshot", jstr(metrics::iso(snapshot)))
        .set("hours_kind", jstr("wait-hours"))
        .set(
            "bots_excluded",
            Json::Array({
                let mut bots: Vec<String> = court.bots.iter().cloned().collect();
                bots.sort();
                bots.into_iter().map(Json::from).collect()
            }),
        )
        .set(
            "scope_note",
            jstr("the person scope means 'waiting on X' here and in the queue view: a row matches when X is one of its holders (pending reviewer or the author whose debt stands), not when X authored it"),
        )
        .set("person_filter", Json::Null)
        .set(
            "clock_note",
            jstr("charges is one entry per person who owes: turn_h is that person's own open charge (business hours since the current enlistment, or the sentinel gate opening) and asked_since is that instant; a gated sentinel is charged:false with no clock. open_h is since created, phase_h is the business hours in the item's current derived phase, and waiting_hours stays the PR's last handover."),
        )
        .set(
            "stale_note",
            jstr(format!(
                "stale = open longer than {} or a ticket that is Done in Jira while its PR is still open",
                human_hours(Some(stale_business_days * BUSINESS_HOURS_PER_DAY))
            )),
        )
        .set(
            "stalled_note",
            jstr(format!(
                "stalled = no event since unobserved_since for at least the greater of {} (one business week) and {}× the median of this PR's own phase; stalled_threshold_h states the one that applied",
                human_hours(Some(STALLED_FLOOR_HOURS)),
                STALLED_MULTIPLE
            )),
        )
        .set(
            "unobserved_note",
            jstr("unobserved = no events since the snapshot: the blocking graph excludes that tail, so the row stays here rather than disappearing"),
        )
        .set(
            "window",
            {
                let mut value = jobject();
                value
                    .set("start", jstr(metrics::iso(start)))
                    .set("end", jstr(metrics::iso(end)));
                value
            },
        )
        .set(
            "wait_benchmark",
            bench_stats(&wait_cohort, WAIT_BENCHMARK_BASIS),
        )
        .set("phase_benchmarks", phase_benchmarks(&phase_cohorts))
        .set(
            "counts",
            {
                let mut counts = jobject();
                counts
                    .set("open", Json::from(rows.len() as i64))
                    .set("blocked", Json::from(blocked as i64))
                    .set("ready", Json::from(ready as i64))
                    .set("doubly_blocked", Json::from(count_if("doubly_blocked")))
                    .set("oldest_waiting", Json::from(oldest as i64))
                    .set("all", Json::from(rows.len() as i64))
                    .set("waiting_over_week", Json::from(waiting_over_week))
                    .set("waiting_week_hours", Json::from(WAITING_WEEK_HOURS))
                    .set(
                        "waiting_week_days",
                        Json::from(pyr(WAITING_WEEK_HOURS / BUSINESS_HOURS_PER_DAY, 1)),
                    )
                    .set("stale", Json::from(count_if("stale")))
                    .set("unobserved", Json::from(count_if("unobserved")))
                    .set("stalled", Json::from(count_if("stalled")));
                counts
            },
        )
        .set("rows", Json::Array(rows));
    let _ = open_total;
    out
}

fn states_intervals<'a>(sub: &'a Substrate, object_id: &str) -> &'a [&'a Interval] {
    match sub.by_pr.get(object_id) {
        Some(intervals) => intervals.as_slice(),
        None => &[],
    }
}

/// analysis.rules.stale_prs, priced off the delivery rows the list already built.
pub fn stale_prs(
    court: &Court,
    sub: &Substrate,
    calendar: Option<&Calendar>,
    done_tickets: &BTreeSet<String>,
    threshold: Option<(f64, String, Option<i64>)>,
    window: (i64, i64),
) -> Json {
    let (limit_hours, threshold_source, min_n) = match threshold {
        Some((hours, source, min_n)) => (hours, source, min_n),
        None => (
            STALE_BUSINESS_DAYS * BUSINESS_HOURS_PER_DAY,
            format!("fixed ({} business days)", STALE_BUSINESS_DAYS as i64),
            None,
        ),
    };
    let limit_days = pyr(limit_hours / BUSINESS_HOURS_PER_DAY, 2);
    let delivery = delivery_list(
        court,
        sub,
        calendar,
        window,
        limit_days,
        done_tickets,
    );
    let empty: Vec<Json> = Vec::new();
    let delivery_rows = match delivery.get("rows") {
        Some(Json::Array(rows)) => rows,
        _ => &empty,
    };
    let mut rows: Vec<Vec<(String, Json)>> = Vec::new();
    let mut stale: Vec<(f64, f64, bool, bool, i64)> = Vec::new();
    let mut stale_created: Vec<i64> = Vec::new();
    let created: HashMap<&str, i64> = court
        .prs
        .iter()
        .map(|state| (state.pr.object_id.as_str(), state.pr.created_ts))
        .collect();
    for row in delivery_rows {
        let reasons: Vec<String> = match row.get("stale_reasons") {
            Some(Json::Array(items)) => items
                .iter()
                .filter_map(|item| match item {
                    Json::String(text) => Some(text.clone()),
                    _ => None,
                })
                .collect(),
            _ => Vec::new(),
        };
        let ticket_done = reasons.iter().any(|reason| reason.contains("Done in Jira"));
        let age_hours = read_f64(row.get("age_hours")).unwrap_or(0.0);
        let waiting_hours = read_f64(row.get("waiting_hours")).unwrap_or(0.0);
        let age_excess = (age_hours - limit_hours).max(0.0);
        let impact = if ticket_done {
            age_excess.max(waiting_hours)
        } else {
            age_excess
        };
        let object_id = match row.get("object_id") {
            Some(Json::String(text)) => text.clone(),
            _ => String::new(),
        };
        let tickets: Vec<Json> = match row.get("tickets") {
            Some(Json::Array(items)) => items.clone(),
            _ => Vec::new(),
        };
        let affected = read_bool(row.get("stale"));
        let mut out = jobject();
        out.set("kind", jstr("pr"))
            .set("object_id", jstr(&object_id))
            .set(
                "repo",
                row.get("repo").cloned().unwrap_or(Json::Null),
            )
            .set("number", row.get("number").cloned().unwrap_or(Json::Null))
            .set("id", row.get("id").cloned().unwrap_or(Json::Null))
            .set("tickets", Json::Array(tickets))
            .set("state", row.get("state").cloned().unwrap_or(Json::Null))
            .set("hours", Json::from(pyr(impact, 2)))
            .set("age_hours", Json::from(pyr(age_hours, 2)))
            .set(
                "age_business_days",
                row.get("age_business_days").cloned().unwrap_or(Json::Null),
            )
            .set("waiting_hours", Json::from(pyr(waiting_hours, 2)))
            .set("limit_days", Json::from(limit_days))
            .set("ticket_done", Json::from(ticket_done))
            .set(
                "reasons",
                Json::Array(reasons.iter().cloned().map(Json::from).collect()),
            )
            .set("affected", Json::from(affected));
        rows.push(
            match out {
                Json::Object(map) => map.into_iter().collect(),
                _ => Vec::new(),
            },
        );
        if affected {
            let age_days = read_f64(row.get("age_business_days")).unwrap_or(0.0);
            stale.push((
                pyr(impact, 2),
                age_hours,
                age_days > limit_days,
                ticket_done,
                read_f64(row.get("number")).map(|number| number as i64).unwrap_or(0),
            ));
            if let Some(created_ts) = created.get(object_id.as_str()) {
                stale_created.push(*created_ts);
            }
        }
    }
    let stale_count = stale.len() as i64;
    let over_age = stale.iter().filter(|row| row.2).count() as i64;
    let ticket_done_open = stale.iter().filter(|row| row.3).count() as i64;
    let oldest = stale.iter().map(|row| row.1).fold(None::<f64>, |best, value| {
        Some(match best {
            Some(best) if best >= value => best,
            _ => value,
        })
    });
    let hours = metrics::py_sum(stale.iter().map(|row| row.0));
    let mut out = jobject();
    out.set("available", Json::from(true))
        .set("open_prs", Json::from(delivery_rows.len() as i64))
        .set("stale_prs", Json::from(stale_count))
        .set("over_age", Json::from(over_age))
        .set("ticket_done_open", Json::from(ticket_done_open))
        .set("limit_days", Json::from(limit_days))
        .set("limit_hours", Json::from(limit_hours))
        .set("threshold_source", jstr(threshold_source))
        .set("min_n", jopt_int(min_n))
        .set("oldest_age_hours", jopt_float(oldest))
        .set(
            "cohort_end",
            jopt_str(stale_created.iter().max().map(|stamp| metrics::iso(*stamp))),
        )
        .set("hours", Json::from(pyr(hours, 2)))
        .set("rows", rows_json(drill_order(rows)))
        .set(
            "note",
            jstr(format!(
                "stale = open longer than {} or the ticket is Done in Jira while the PR is open; hours = the age past the limit, or the current wait when the ticket is Done",
                human_hours(Some(limit_days * 8.0))
            )),
        );
    out
}
