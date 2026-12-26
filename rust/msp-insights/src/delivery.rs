//! analysis/ballcourt.delivery_list: the triage list every delivery surface
//! reads, and analysis/rules.stale_prs, which prices the same rows.
//!
//! One row per open PR with its age, wait, phase clocks, charges and
//! benchmarks; stale_prs reads the row slice the rule needs from the same
//! builder, so the rule and /api/delivery can never quote a different fact.

use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};

use crate::blocks::{drill_order, rows_json};
use crate::calendar::Calendar;
use crate::jira::JiraData;
use crate::json::*;
use crate::metrics::{self, hours_of, pyr};
use crate::model::{is_synthetic, Court, Interval, Pr, REVIEW};
use crate::rowpipe::{feed_fields, FieldId, RowSet, Scalar, Scope, SortTerm};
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
pub(crate) struct Cohort {
    n: usize,
    median: Option<f64>,
}

impl Cohort {
    pub(crate) fn of(values: &[f64]) -> Cohort {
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
pub(crate) fn bench_stats(cohort: &Cohort, basis: &str) -> Json {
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
pub(crate) fn bench_contrast(
    value: Option<f64>,
    cohort: &Cohort,
    basis: &str,
    item_n: Option<usize>,
) -> Json {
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
    if let Some(item_n) = item_n {
        if item_n < BENCHMARK_MIN_N {
            out.set(
                "note",
                jstr(format!(
                    "this value is a median of {item_n} sample{} (N < {}) — no benchmark shown",
                    if item_n == 1 { "" } else { "s" },
                    BENCHMARK_MIN_N
                )),
            );
            return out;
        }
    }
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
        return interval.phase.to_string();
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
        return last.phase.to_string();
    }
    if interval.ball == "ready" || interval.ball == "review" {
        return String::from("review");
    }
    interval.phase.to_string()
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
        for interval in court.intervals_of(state) {
            if interval.hours() > 0.0 {
                *spans.entry(interval.phase.to_string()).or_insert(0.0) += pyr(interval.hours(), 2);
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

pub(crate) fn open_charges(court: &Court) -> HashMap<(String, String), Charge> {
    let mut out: HashMap<(String, String), Charge> = HashMap::new();
    for state in &court.prs {
        // Charges are only read for the open rows the list contains.
        if state.pr.closed_ts.is_some() {
            continue;
        }
        let ordered = sorted_intervals(&court.intervals_of(state).iter().collect::<Vec<_>>());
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

/// analysis.ballcourt.holder_attribution's full answer: the named holders with
/// their roles, the one label a queue cell prints, and whether that label is a
/// live queue rather than a person.
pub(crate) struct Attribution {
    pub people: Vec<(String, String)>,
    pub label: String,
    pub role: String,
    pub queue: bool,
}

/// analysis.ballcourt.holder_attribution: the one holder string a queue cell prints.
pub(crate) fn attribution(
    latest: Option<&Interval>,
    author: Option<&str>,
    sentinels: &BTreeSet<String>,
    bots: &HashSet<String>,
) -> Attribution {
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
        let named: Vec<(String, String)> = people.into_iter().collect();
        let label = named
            .iter()
            .map(|(person, _role)| person.clone())
            .collect::<Vec<String>>()
            .join(" + ");
        let role = if named.len() == 1 {
            named[0].1.clone()
        } else {
            String::new()
        };
        return Attribution {
            people: named,
            label,
            role,
            queue: false,
        };
    }
    let ready = matches!(latest, Some(latest)
        if (latest.ball == "ready" || latest.ready) && !latest.author_open);
    if ready {
        return Attribution {
            people: Vec::new(),
            label: String::from(READY_TO_MERGE),
            role: String::from("merge"),
            queue: true,
        };
    }
    Attribution {
        people: Vec::new(),
        label: String::from(REVIEW_QUEUE),
        role: String::from(REVIEW),
        queue: true,
    }
}

/// The `(label, role)` pair the delivery row carries.
fn holder_attribution(
    latest: Option<&Interval>,
    author: Option<&str>,
    sentinels: &BTreeSet<String>,
    bots: &HashSet<String>,
) -> (String, String) {
    let attribution = attribution(latest, author, sentinels, bots);
    (attribution.label, attribution.role)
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
/// One consumer of the delivery walk. The producer runs once; the page, the
/// stale rule and the body's row set each keep their own selection over the
/// same rows.
pub trait DeliveryConsumer {
    fn consume(&mut self, pr: &Pr, row: &Json);
}

#[derive(Default)]
struct CollectRows {
    rows: Vec<Json>,
}

impl DeliveryConsumer for CollectRows {
    fn consume(&mut self, _pr: &Pr, row: &Json) {
        self.rows.push(row.clone());
    }
}

/// The delivery walk: one row per open PR, fanned out to every consumer.
fn walk_delivery(
    court: &Court,
    sub: &Substrate,
    calendar: Option<&Calendar>,
    window: (i64, i64),
    stale_business_days: f64,
    done_tickets: &BTreeSet<String>,
    consumers: &mut [&mut dyn DeliveryConsumer],
) -> BTreeSet<String> {
    let (start, end) = window;
    let snapshot = court.snapshot;
    let parents = sub.parents(court);

    let mut last_event: HashMap<&str, &Interval> = HashMap::new();
    let mut last_measured: HashMap<&str, &Interval> = HashMap::new();
    for interval in court.ordered() {
        match last_event.get(interval.object_id) {
            Some(previous) if interval.end < previous.end => {}
            _ => {
                last_event.insert(interval.object_id, interval);
            }
        }
        if !interval.measured() {
            continue;
        }
        match last_measured.get(interval.object_id) {
            Some(previous) if interval.end < previous.end => {}
            _ => {
                last_measured.insert(interval.object_id, interval);
            }
        }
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
        let commit_total = state.commits.len() as i64;
        let mut spans: BTreeMap<String, f64> = BTreeMap::new();
        for interval in court.intervals_of(state) {
            if interval.hours() > 0.0 {
                *spans.entry(interval.phase.to_string()).or_insert(0.0) +=
                    pyr(interval.hours(), 2);
            }
        }
        let phase_hours_row: BTreeMap<String, f64> = spans
            .into_iter()
            .map(|(phase, hours)| (phase, pyr(hours, 2)))
            .collect();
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
            .map(|interval| {
                interval
                    .roster
                    .iter()
                    .map(|person| person.to_string())
                    .collect()
            })
            .or_else(|| {
                current.map(|interval| {
                    interval
                        .roster
                        .iter()
                        .map(|person| person.to_string())
                        .collect()
                })
            })
            .unwrap_or_default();
        let latest = tail.or(current);
        let owes: Vec<String> = latest
            .map(|interval| {
                interval
                    .pending_all
                    .iter()
                    .filter(|person| !is_synthetic(person))
                    .map(|person| person.to_string())
                    .collect()
            })
            .unwrap_or_default();
        let waiting_on: Vec<String> = if !roster.is_empty() || !owes.is_empty() {
            let mut people: BTreeSet<String> = owes.into_iter().collect();
            if author_open && !court.bots.contains(&pr.actor) {
                people.insert(pr.actor.to_string());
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
            .map(|interval| {
                interval
                    .approved
                    .iter()
                    .map(|person| person.to_string())
                    .collect()
            })
            .unwrap_or_default();
        let ball = tail
            .map(|interval| interval.ball.to_string())
            .or_else(|| current.map(|interval| interval.ball.to_string()))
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
            .map(|interval| interval.kind.to_string())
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
                    .map(|interval| interval.phase.to_string())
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
                    Some(interval) if !interval.activity.is_empty() => interval.activity.to_string(),
                    _ => kind.clone(),
                }),
            )
            .set(
                "last_event_actor",
                jopt_str(tail.map(|interval| interval.by.to_string())),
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
                Json::from(commit_total),
            )
            .set(
                "phase_hours",
                jobject_of(
                    phase_hours_row
                        .iter()
                        .map(|(phase, hours)| (phase.clone(), Json::from(*hours)))
                        .collect(),
                ),
            )
            .set(
                "in_window",
                Json::from(matches!(tail, Some(interval)
                    if interval.start < end && interval.end > start)),
            );
        let _ = owner;
        for consumer in consumers.iter_mut() {
            consumer.consume(pr, &row);
        }
    }
    parents.iter().cloned().collect()
}

#[allow(clippy::too_many_arguments)]
pub fn delivery_list(
    court: &Court,
    sub: &Substrate,
    calendar: Option<&Calendar>,
    window: (i64, i64),
    stale_business_days: f64,
    done_tickets: &BTreeSet<String>,
    person: Option<&str>,
    direction: &str,
) -> Json {
    let mut collector = CollectRows::default();
    let parents = walk_delivery(
        court,
        sub,
        calendar,
        window,
        stale_business_days,
        done_tickets,
        &mut [&mut collector],
    );
    let mut rows = collector.rows;
    let (start, end) = window;
    let snapshot = court.snapshot;
    let open_total = rows.len();

    // prd/102 §1: filter before rank. When a person is named, only the rows in
    // the requested direction stay, and the cohort/counts below are recomputed
    // over them; the unfiltered population travels as `of`. The unfiltered sort
    // is stable, so sorting the survivors by the same key is the same order the
    // Python gets by filtering first.
    if let Some(person) = person {
        if direction == "waits" {
            rows.retain(|row| {
                let author = matches!(row.get("author"), Some(Json::String(author)) if author == person);
                let holds = match row.get("waiting_on") {
                    Some(Json::Array(waiting)) => {
                        waiting.iter().any(|other| matches!(other, Json::String(other) if other == person))
                    }
                    _ => false,
                };
                author && !holds
            });
        } else {
            rows.retain(|row| match row.get("waiting_on") {
                Some(Json::Array(waiting)) => waiting
                    .iter()
                    .any(|other| matches!(other, Json::String(other) if other == person)),
                _ => false,
            });
        }
    }
    let filtered_n = rows.len();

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
            bench_contrast(wait, &wait_cohort, WAIT_BENCHMARK_BASIS, None),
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
                bench_contrast(hours.as_f64(), cohort, PHASE_BENCHMARK_BASIS, None),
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
        .set(
            "person_filter",
            match person {
                None => Json::Null,
                Some(person) => {
                    let mut value = jobject();
                    value
                        .set("person", jstr(person))
                        .set("direction", jstr(direction))
                        .set("population", jstr("open PRs"))
                        .set("rows", Json::from(filtered_n as i64))
                        .set("of", Json::from(open_total as i64));
                    value
                }
            },
        )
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
    out
}

fn states_intervals<'a>(sub: &'a Substrate, object_id: &str) -> &'a [&'a Interval] {
    match sub.by_pr.get(object_id) {
        Some(intervals) => intervals.as_slice(),
        None => &[],
    }
}

/// analysis.rules.stale_prs, priced off the delivery rows the list already built.
/// The fields the stale rule reads off a delivery row, and its own priced row.
struct StaleInfo {
    object_id: String,
    repo: Option<String>,
    number: Option<i64>,
    id: Option<String>,
    tickets: Vec<String>,
    state: Option<String>,
    hours: f64,
    age_hours: f64,
    age_business_days: Option<f64>,
    waiting_hours: f64,
    limit_days: f64,
    ticket_done: bool,
    reasons: Vec<String>,
    affected: bool,
}

fn stale_info(row: &Json, limit_hours: f64, limit_days: f64) -> StaleInfo {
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
    let tickets: Vec<String> = match row.get("tickets") {
        Some(Json::Array(items)) => items
            .iter()
            .filter_map(|item| match item {
                Json::String(text) => Some(text.clone()),
                _ => None,
            })
            .collect(),
        _ => Vec::new(),
    };
    StaleInfo {
        object_id,
        repo: row.get("repo").and_then(|value| value.as_str()).map(str::to_string),
        number: row.get("number").and_then(|value| value.as_i64()),
        id: row.get("id").and_then(|value| value.as_str()).map(str::to_string),
        tickets,
        state: row.get("state").and_then(|value| value.as_str()).map(str::to_string),
        hours: pyr(impact, 2),
        age_hours,
        age_business_days: read_f64(row.get("age_business_days")),
        waiting_hours,
        limit_days,
        ticket_done,
        reasons,
        affected: read_bool(row.get("stale")),
    }
}

/// Counters over the whole stream, never over the kept rows.
#[derive(Default)]
struct StaleMeta {
    open_prs: i64,
    stale: i64,
    over_age: i64,
    ticket_done_open: i64,
    oldest: Option<f64>,
    hours: f64,
    cohort_end: Option<i64>,
}

impl StaleMeta {
    fn add(&mut self, info: &StaleInfo, created: Option<i64>) {
        self.open_prs += 1;
        if !info.affected {
            return;
        }
        self.stale += 1;
        if matches!(info.age_business_days, Some(days) if days > info.limit_days) {
            self.over_age += 1;
        }
        if info.ticket_done {
            self.ticket_done_open += 1;
        }
        self.oldest = Some(match self.oldest {
            Some(current) if current >= info.age_hours => current,
            _ => info.age_hours,
        });
        self.hours += info.hours;
        if let Some(created) = created {
            self.cohort_end = Some(match self.cohort_end {
                Some(current) if current >= created => current,
                _ => created,
            });
        }
    }
}

fn stale_block(
    meta: &StaleMeta,
    limit_hours: f64,
    limit_days: f64,
    threshold_source: &str,
    min_n: Option<i64>,
) -> Json {
    let mut out = jobject();
    out.set("available", Json::from(true))
        .set("open_prs", Json::from(meta.open_prs))
        .set("stale_prs", Json::from(meta.stale))
        .set("over_age", Json::from(meta.over_age))
        .set("ticket_done_open", Json::from(meta.ticket_done_open))
        .set("limit_days", Json::from(limit_days))
        .set("limit_hours", Json::from(limit_hours))
        .set("threshold_source", jstr(threshold_source))
        .set("min_n", jopt_int(min_n))
        .set("oldest_age_hours", jopt_float(meta.oldest))
        .set(
            "cohort_end",
            jopt_str(meta.cohort_end.map(metrics::iso)),
        )
        .set("hours", Json::from(pyr(meta.hours, 2)))
        .set(
            "note",
            jstr(format!(
                "stale = open longer than {} or the ticket is Done in Jira while the PR is open; hours = the age past the limit, or the current wait when the ticket is Done",
                human_hours(Some(limit_days * 8.0))
            )),
        );
    out
}

/// The stale rule as a consumer of the delivery walk: its own rows and its own
/// counters, over the same stream.
struct StaleCollect<'a> {
    limit_hours: f64,
    limit_days: f64,
    created: &'a HashMap<&'a str, i64>,
    rows: Vec<Vec<(String, Json)>>,
    meta: StaleMeta,
}

impl DeliveryConsumer for StaleCollect<'_> {
    fn consume(&mut self, _pr: &Pr, row: &Json) {
        let info = stale_info(row, self.limit_hours, self.limit_days);
        let mut out = jobject();
        out.set("kind", jstr("pr"))
            .set("object_id", jstr(&info.object_id))
            .set("repo", jopt_str(info.repo.clone()))
            .set("number", jopt_int(info.number))
            .set("id", jopt_str(info.id.clone()))
            .set(
                "tickets",
                Json::Array(info.tickets.iter().cloned().map(Json::from).collect()),
            )
            .set("state", jopt_str(info.state.clone()))
            .set("hours", Json::from(info.hours))
            .set("age_hours", Json::from(pyr(info.age_hours, 2)))
            .set("age_business_days", jopt_float(info.age_business_days))
            .set("waiting_hours", Json::from(pyr(info.waiting_hours, 2)))
            .set("limit_days", Json::from(info.limit_days))
            .set("ticket_done", Json::from(info.ticket_done))
            .set(
                "reasons",
                Json::Array(info.reasons.iter().cloned().map(Json::from).collect()),
            )
            .set("affected", Json::from(info.affected));
        self.rows.push(
            match out {
                Json::Object(map) => map.into_iter().collect(),
                _ => Vec::new(),
            },
        );
        let created = self.created.get(info.object_id.as_str()).copied();
        self.meta.add(&info, created);
    }
}

/// The body's consumer: the same stream, only the typed rows a drill-down can
/// render, written through `json::Out`.
struct StaleSink<'a> {
    limit_hours: f64,
    limit_days: f64,
    created: &'a HashMap<&'a str, i64>,
    rows: RowSet,
    meta: StaleMeta,
    seq: u64,
}

impl DeliveryConsumer for StaleSink<'_> {
    fn consume(&mut self, _pr: &Pr, row: &Json) {
        let info = stale_info(row, self.limit_hours, self.limit_days);
        let fields: Vec<(FieldId, Scalar<'_>)> = vec![
            (FieldId::Kind, Scalar::Str("pr")),
            (FieldId::ObjectId, Scalar::Str(&info.object_id)),
            (
                FieldId::Repo,
                match info.repo.as_deref() {
                    Some(repo) => Scalar::Str(repo),
                    None => Scalar::Null,
                },
            ),
            (
                FieldId::Number,
                match info.number {
                    Some(number) => Scalar::I64(number),
                    None => Scalar::Null,
                },
            ),
            (
                FieldId::Id,
                match info.id.as_deref() {
                    Some(id) => Scalar::Str(id),
                    None => Scalar::Null,
                },
            ),
            (FieldId::Tickets, Scalar::StrArray(&info.tickets)),
            (
                FieldId::State,
                match info.state.as_deref() {
                    Some(state) => Scalar::Str(state),
                    None => Scalar::Null,
                },
            ),
            (FieldId::Hours, Scalar::F64(info.hours)),
            (FieldId::AgeHours, Scalar::F64(pyr(info.age_hours, 2))),
            (
                FieldId::AgeBusinessDays,
                match info.age_business_days {
                    Some(days) => Scalar::F64(days),
                    None => Scalar::Null,
                },
            ),
            (
                FieldId::WaitingHours,
                Scalar::F64(pyr(info.waiting_hours, 2)),
            ),
            (FieldId::LimitDays, Scalar::F64(info.limit_days)),
            (FieldId::TicketDone, Scalar::Bool(info.ticket_done)),
            (FieldId::Reasons, Scalar::StrArray(&info.reasons)),
            (FieldId::Affected, Scalar::Bool(info.affected)),
        ];
        let id = info.id.clone().unwrap_or_else(|| info.object_id.clone());
        // The reference's wire order for this metric: (-hours, affected, id,
        // person, sequence).
        let wire = [
            SortTerm::F64(-info.hours),
            SortTerm::Bool(!info.affected),
            SortTerm::Str(id.as_str()),
            SortTerm::Str(""),
            SortTerm::I64(self.seq as i64),
        ];
        feed_fields(
            &mut self.rows,
            &id,
            info.hours,
            info.affected,
            Scope::Team,
            &wire,
            &fields,
            self.seq,
        );
        let created = self.created.get(info.object_id.as_str()).copied();
        self.meta.add(&info, created);
        self.seq += 1;
    }
}

/// analysis.rules.stale_prs: the value pass (`--block` oracle).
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
    let created: HashMap<&str, i64> = court
        .prs
        .iter()
        .map(|state| (state.pr.object_id.as_str(), state.pr.created_ts))
        .collect();
    let mut collect = StaleCollect {
        limit_hours,
        limit_days,
        created: &created,
        rows: Vec::new(),
        meta: StaleMeta::default(),
    };
    walk_delivery(
        court,
        sub,
        calendar,
        window,
        limit_days,
        done_tickets,
        &mut [&mut collect],
    );
    let StaleCollect { rows, meta, .. } = collect;
    let mut out = stale_block(&meta, limit_hours, limit_days, &threshold_source, min_n);
    out.set("rows", rows_json(drill_order(rows)));
    out
}

/// The push producer: one delivery walk feeds the stale rule's typed row set;
/// the delivery page is the same walk with its own consumer.
pub fn stale_prs_streamed(
    court: &Court,
    sub: &Substrate,
    calendar: Option<&Calendar>,
    done_tickets: &BTreeSet<String>,
    threshold: Option<(f64, String, Option<i64>)>,
    window: (i64, i64),
    cap: usize,
) -> (Json, RowSet, Vec<String>) {
    let (limit_hours, threshold_source, min_n) = match threshold {
        Some((hours, source, min_n)) => (hours, source, min_n),
        None => (
            STALE_BUSINESS_DAYS * BUSINESS_HOURS_PER_DAY,
            format!("fixed ({} business days)", STALE_BUSINESS_DAYS as i64),
            None,
        ),
    };
    let limit_days = pyr(limit_hours / BUSINESS_HOURS_PER_DAY, 2);
    let created: HashMap<&str, i64> = court
        .prs
        .iter()
        .map(|state| (state.pr.object_id.as_str(), state.pr.created_ts))
        .collect();
    let mut sink = StaleSink {
        limit_hours,
        limit_days,
        created: &created,
        rows: RowSet::new(cap),
        meta: StaleMeta::default(),
        seq: 0,
    };
    walk_delivery(
        court,
        sub,
        calendar,
        window,
        limit_days,
        done_tickets,
        &mut [&mut sink],
    );
    let StaleSink { rows, meta, .. } = sink;
    let out = stale_block(&meta, limit_hours, limit_days, &threshold_source, min_n);
    let examples = rows
        .rows_in_order(None)
        .iter()
        .map(|row| row.to_json())
        .filter(|row| crate::insights::flag(crate::insights::at(row, "affected")))
        .map(|row| {
            let id = crate::insights::text(crate::insights::at(&row, "id"))
                .unwrap_or("")
                .to_string();
            match crate::insights::list(crate::insights::at(&row, "tickets")).last() {
                Some(ticket) => format!(
                    "{} {}",
                    ticket.as_str().unwrap_or(""),
                    id
                ),
                None => id,
            }
        })
        .collect();
    (out, rows, examples)
}


// ------------------------------------------------------------------------- //
// the delivery page: the list plus the two extras the route used to build
// ------------------------------------------------------------------------- //

/// analysis.tickets.done_but_open: open PRs whose ticket is already Done.
///
/// The page carried this list from the Python bundle, which forced a second
/// court load on a cold request. The same source is used here: the Done
/// boundary of the story's cycle, the canonical ticket per PR, and the delivery
/// row's own holder/wait fields.
fn done_but_open(
    court: &Court,
    sub: &Substrate,
    calendar: Option<&Calendar>,
    data: &JiraData,
    done: &BTreeSet<String>,
    rows: &[Json],
) -> Json {
    let (kind_by_key, state_by_key) = crate::jira::ticket_maps(data);
    let by_key: HashMap<&str, &crate::jira::Story> = data
        .stories
        .iter()
        .map(|story| (story.key.as_str(), story))
        .collect();
    let rows_by_id: HashMap<&str, &Json> = rows
        .iter()
        .filter_map(|row| match row.get("object_id") {
            Some(Json::String(object_id)) => Some((object_id.as_str(), row)),
            _ => None,
        })
        .collect();
    let mut out: Vec<Json> = Vec::new();
    for state in &court.prs {
        let pr = &state.pr;
        if pr.closed_ts.is_some() {
            continue;
        }
        let canonical = crate::jira::primary_ticket(&pr.ticket_keys, &kind_by_key, &state_by_key);
        for key in &pr.ticket_keys {
            let story = match by_key.get(key.as_str()) {
                Some(story) => *story,
                None => continue,
            };
            if canonical.as_deref() != Some(key.as_str()) || !done.contains(key) {
                continue;
            }
            let closed = sub
                .cycle(court, data, story)
                .and_then(|cycle| cycle.get("done"));
            let opened = pr.created_ts;
            let after = match closed {
                Some(closed) => opened > closed,
                None => false,
            };
            let empty = Json::Object(JsonMap::new());
            let row = rows_by_id.get(pr.object_id.as_str()).copied().unwrap_or(&empty);
            let short = pr.repo.rsplit('/').next().unwrap_or(&pr.repo);
            let mut entry = jobject();
            entry
                .set("key", jstr(key))
                .set("object_id", jstr(&pr.object_id))
                .set("id", jstr(format!("{short}#{}", pr.pr_id)))
                .set("repo", jstr(&pr.repo))
                .set("repo_short", jstr(short))
                .set("number", Json::from(pr.pr_id))
                .set("state", jstr(&pr.state))
                .set("author", jstr(&pr.actor))
                .set("ticket_closed", jopt_str(closed.map(metrics::iso)))
                .set("pr_opened", jstr(metrics::iso(opened)))
                .set("opened_after_close", Json::from(after))
                .set(
                    "opened_after_close_hours",
                    Json::from(match closed {
                        Some(closed) if after => pyr(
                            crate::cycle::raw_hours(
                                calendar,
                                Some(pr.actor.as_str()),
                                closed,
                                opened,
                            ),
                            2,
                        ),
                        _ => 0.0,
                    }),
                )
                .set(
                    "waiting_on",
                    row.get("waiting_on").cloned().unwrap_or(Json::Array(Vec::new())),
                )
                .set("holder_label", row.get("holder_label").cloned().unwrap_or(Json::Null))
                .set("holder_role", row.get("holder_role").cloned().unwrap_or(Json::Null))
                .set("ball_label", row.get("ball_label").cloned().unwrap_or(Json::Null))
                .set("ball", row.get("ball").cloned().unwrap_or(Json::Null))
                .set(
                    "waiting_roles",
                    row.get("waiting_roles").cloned().unwrap_or(Json::Object(JsonMap::new())),
                )
                .set("waiting_hours", row.get("waiting_hours").cloned().unwrap_or(Json::Null))
                .set("age_hours", row.get("age_hours").cloned().unwrap_or(Json::Null))
                .set(
                    "stale_reasons",
                    row.get("stale_reasons").cloned().unwrap_or(Json::Array(Vec::new())),
                )
                .set(
                    "reviewers_approved",
                    row.get("reviewers_approved").cloned().unwrap_or(Json::Null),
                )
                .set(
                    "reviewers_total",
                    row.get("reviewers_total").cloned().unwrap_or(Json::Null),
                );
            out.push(entry);
        }
    }
    out.sort_by(|left, right| {
        let flag = |row: &Json| read_bool(row.get("opened_after_close"));
        let hours = |row: &Json| read_f64(row.get("waiting_hours")).unwrap_or(0.0);
        let key = |row: &Json| match row.get("key") {
            Some(Json::String(key)) => key.clone(),
            _ => String::new(),
        };
        flag(left)
            .cmp(&flag(right))
            .then(
                hours(right)
                    .partial_cmp(&hours(left))
                    .unwrap_or(std::cmp::Ordering::Equal),
            )
            .then(key(left).cmp(&key(right)))
    });
    let unavailable = if court.prs.is_empty() {
        Some(
            "unavailable: this dataset holds no pull requests, so whether a Done \
ticket's code was merged cannot be checked here",
        )
    } else if data.stories.is_empty() {
        Some(
            "unavailable: this dataset holds no Jira stories, so there is no Done \
ticket to check against the PRs",
        )
    } else {
        None
    };
    let opened_after = out
        .iter()
        .filter(|row| read_bool(row.get("opened_after_close")))
        .count() as i64;
    let mut block = jobject();
    block
        .set("available", Json::from(unavailable.is_none()))
        .set("count", Json::from(out.len() as i64))
        .set("opened_after_close", Json::from(opened_after))
        .set("rows", Json::Array(out))
        .set("unavailable_reason", jopt_str(unavailable))
        .set(
            "note",
            jstr(unavailable.unwrap_or(
                "a ticket is Done when its final done boundary exists; the PR is still \
open at the snapshot. 'PR opened after the ticket closed' is a stronger finding: \
the work cannot have been part of the delivered story",
            )),
        );
    block
}

/// Why the page refused: the route maps an unknown person to its 404 and
/// everything else to the generic error path.
pub struct PageRefused {
    pub message: String,
    pub unknown_person: bool,
}

impl PageRefused {
    fn person(person: &str) -> PageRefused {
        PageRefused {
            message: format!("unknown person {person:?}: not an actor in this store"),
            unknown_person: true,
        }
    }
}

impl From<String> for PageRefused {
    fn from(message: String) -> Self {
        PageRefused {
            message,
            unknown_person: false,
        }
    }
}

/// The delivery page body: the list, `done_open`, the per-row open-thread
/// counts and the identity fields the route used to add from the bundle.
#[allow(clippy::too_many_arguments)]
pub fn page(
    court: &Court,
    sub: &Substrate,
    calendar: Option<&Calendar>,
    data: &JiraData,
    threads: &[crate::threads::Thread],
    window: (i64, i64),
    stale_business_days: f64,
    person: Option<&str>,
    direction: &str,
    repo: Option<&str>,
) -> Result<Json, PageRefused> {
    // prd/102 §3: an unaddressable pseudonym is a 404, not an empty list. The
    // route cannot know without the bundle, so the page decides.
    if let Some(person) = person {
        if !store_actors(court, data).contains(person) {
            return Err(PageRefused::person(person));
        }
    }
    let done = crate::jira::done_keys(data);
    let mut out = delivery_list(
        court,
        sub,
        calendar,
        window,
        stale_business_days,
        &done,
        person,
        direction,
    );
    let rows: Vec<Json> = match out.get("rows") {
        Some(Json::Array(rows)) => rows.clone(),
        _ => Vec::new(),
    };
    out.set(
        "done_open",
        done_but_open(court, sub, calendar, data, &done, &rows),
    );
    // prd/42 M6: the PR drawer shows open threads instead of a dash.
    let mut open_threads: HashMap<(String, i64), i64> = HashMap::new();
    for thread in threads {
        if thread.closed_at.is_some() {
            continue;
        }
        if let Some(pr_id) = thread.pr_id {
            *open_threads
                .entry((thread.repo.clone(), pr_id))
                .or_insert(0) += 1;
        }
    }
    if let Some(Json::Array(rows)) = out.get_mut("rows") {
        for row in rows.iter_mut() {
            let repo = match row.get("repo") {
                Some(Json::String(repo)) => repo.clone(),
                _ => String::new(),
            };
            let number = row.get("number").and_then(|value| value.as_i64()).unwrap_or(0);
            let count = open_threads.get(&(repo, number)).copied().unwrap_or(0);
            row.set("open_threads", Json::from(count));
        }
    }
    out.set(
        "calendar_id",
        jstr(match calendar {
            Some(calendar) => calendar.calendar_id(),
            None => String::from("none"),
        }),
    );
    out.set("repo", jopt_str(repo));
    Ok(out)
}

/// analysis.digest.store_actors: every pseudonym this store can address.
///
/// The human set is the query layer's `values person` (PR authors, interval
/// holders/authors, story actors; bots, sentinels and the synthetic roles are
/// excluded there), and bots and derived sentinels are added back because they
/// hold balls. Only membership is asked, so the order does not matter.
pub fn store_actors(court: &Court, data: &JiraData) -> HashSet<String> {
    let mut people: HashSet<String> = HashSet::new();
    for state in &court.prs {
        if !state.pr.actor.is_empty() {
            people.insert(state.pr.actor.clone());
        }
    }
    for interval in &court.intervals {
        for person in interval.holders() {
            people.insert(person);
        }
        if !interval.author.is_empty() {
            people.insert(interval.author.to_string());
        }
    }
    for story in &data.stories {
        if let Some(actor) = &story.actor {
            if !actor.is_empty() {
                people.insert(actor.clone());
            }
        }
    }
    // `values person` excludes bots, sentinels and the synthetic roles, and the
    // store's actors add the first two back.
    people.retain(|person| {
        !court.bots.contains(person)
            && !court.sentinels.contains(person)
            && !is_synthetic(person)
    });
    people.extend(court.bots.iter().cloned());
    people.extend(court.sentinels.iter().cloned());
    people
}

#[cfg(test)]
mod tests {
    use super::*;

    fn pr() -> Pr {
        Pr {
            object_id: String::from("PR:widget#0"),
            repo: String::from("demo/widget"),
            pr_id: 0,
            ticket_keys: vec![String::from("DEMO-1")],
            actor: String::from("author"),
            state: String::from("open"),
            created_ts: 0,
            closed_ts: None,
            source_ref: None,
            target_ref: None,
            lines_added: None,
            lines_removed: None,
        }
    }

    fn delivery_row(id: &str, stale: bool, age: f64, waiting: f64) -> Json {
        let number: i64 = id.rsplit('#').next().unwrap().parse().unwrap();
        let mut row = jobject();
        row.set("object_id", jstr(&format!("PR:{id}")))
            .set("repo", jstr("demo/widget"))
            .set("number", Json::from(number))
            .set("id", jstr(id))
            .set("tickets", Json::Array(vec![jstr("DEMO-1")]))
            .set("state", jstr("open"))
            .set("age_hours", Json::from(age))
            .set("waiting_hours", Json::from(waiting))
            .set("age_business_days", Json::from(age / 8.0))
            .set("stale", Json::from(stale))
            .set("stale_reasons", Json::Array(Vec::new()));
        row
    }

    /// One delivery stream, two consumers: the page keeps every row in feed
    /// order; the stale rule keeps only its own top two, in its own order.
    #[test]
    fn one_delivery_stream_feeds_two_consumers_with_their_own_selection() {
        let pr = pr();
        let rows = [
            delivery_row("widget#1", true, 100.0, 10.0),
            delivery_row("widget#2", false, 10.0, 1.0),
            delivery_row("widget#3", true, 200.0, 20.0),
        ];
        let mut created: HashMap<&str, i64> = HashMap::new();
        created.insert("PR:widget#1", 1);
        created.insert("PR:widget#2", 2);
        created.insert("PR:widget#3", 3);
        let mut collector = CollectRows::default();
        let mut sink = StaleSink {
            limit_hours: 40.0,
            limit_days: 5.0,
            created: &created,
            rows: RowSet::new(2),
            meta: StaleMeta::default(),
            seq: 0,
        };
        for row in &rows {
            collector.consume(&pr, row);
            sink.consume(&pr, row);
        }
        assert_eq!(collector.rows.len(), 3, "the page keeps every row");
        let value = sink.rows.to_json(None);
        assert_eq!(value["rows_total"], Json::from(3));
        assert_eq!(value["rows_affected"], Json::from(2));
        let ids: Vec<&str> = value["rows"]
            .as_array()
            .unwrap()
            .iter()
            .map(|row| row["id"].as_str().unwrap())
            .collect();
        assert_eq!(
            ids,
            vec!["widget#3", "widget#1"],
            "the stale rule's own hours key, not the page's feed order"
        );
        assert_eq!(sink.meta.open_prs, 3);
        assert_eq!(sink.meta.stale, 2);
        assert_eq!(sink.meta.hours, 220.0);
    }
}
