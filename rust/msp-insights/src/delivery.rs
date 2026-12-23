//! The delivery facts stale_prs consumes (analysis/ballcourt.delivery_list),
//! and the stale-PR rule built on them (analysis/rules.stale_prs).
//!
//! Only the fields the rule reads are computed here — the endpoint payload
//! carries thirty more (charges, benchmarks, the stalled run) and those are not
//! ported. Saying that plainly is the difference between "delivery_list is
//! ported" and "the rule is".

use std::collections::BTreeSet;

use crate::blocks::{drill_order, rows_json};
use crate::calendar::Calendar;
use crate::json::Json;
use crate::metrics::{self, hours_of, pyr};
use crate::model::{is_synthetic, Court, Interval, Pr};
use crate::substrate::Substrate;

pub const BUSINESS_HOURS_PER_DAY: f64 = 8.0;
pub const STALE_BUSINESS_DAYS: f64 = 5.0;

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

/// What the stale rule reads from one open PR.
pub struct OpenFact {
    pub object_id: String,
    pub repo: String,
    pub number: i64,
    pub id: String,
    pub tickets: Vec<String>,
    pub state: String,
    pub age_hours: f64,
    pub waiting_hours: f64,
    pub age_business_days: f64,
    pub reasons: Vec<String>,
    pub stale: bool,
    pub created_ts: i64,
}

fn last_of<'a>(intervals: &'a [&'a Interval], measured_only: bool) -> Option<&'a Interval> {
    intervals
        .iter()
        .filter(|interval| !measured_only || interval.measured())
        .fold(None, |best: Option<&Interval>, interval| match best {
            Some(previous) if interval.end < previous.end => Some(previous),
            _ => Some(interval),
        })
}

/// analysis.ballcourt.delivery_list, restricted to the fields stale_prs reads.
pub fn open_facts(
    court: &Court,
    sub: &Substrate,
    calendar: Option<&Calendar>,
    stale_business_days: f64,
    done_tickets: &BTreeSet<String>,
) -> Vec<OpenFact> {
    let parents = &sub.parents;
    let mut facts: Vec<OpenFact> = Vec::new();
    for state in &court.prs {
        let pr: &Pr = &state.pr;
        if pr.closed_ts.is_some() {
            continue;
        }
        let empty: Vec<&Interval> = Vec::new();
        let intervals = sub.by_pr.get(pr.object_id.as_str()).unwrap_or(&empty);
        let tail = last_of(intervals, false);
        let current = last_of(intervals, true);
        let waiting_since = match (tail, current) {
            (Some(tail), _) => tail.start,
            (None, Some(current)) => current.start,
            _ => pr.created_ts,
        };
        let author_open = tail
            .map(|interval| interval.author_open)
            .or_else(|| current.map(|interval| interval.author_open))
            .unwrap_or(false);
        let roster = tail
            .map(|interval| interval.roster.clone())
            .or_else(|| current.map(|interval| interval.roster.clone()))
            .unwrap_or_default();
        let latest = tail.or(current);
        let owes: BTreeSet<String> = latest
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
            let mut people = owes.clone();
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
        let _ = pending;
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
        let waiting_for = owner.unwrap_or(role_label);
        let waiting_hours = hours_of(
            match calendar {
                Some(calendar) => {
                    calendar.business_hours(Some(&waiting_for), waiting_since, court.snapshot)
                        * 3600.0
                }
                None => ((court.snapshot - waiting_since) as f64 / 1e6).max(0.0),
            },
        );
        let age_hours = hours_of(match calendar {
            Some(calendar) => calendar.business_hours(None, pr.created_ts, court.snapshot) * 3600.0,
            None => ((court.snapshot - pr.created_ts) as f64 / 1e6).max(0.0),
        });
        let story_keys: Vec<String> = pr
            .ticket_keys
            .iter()
            .filter(|key| !parents.contains(*key))
            .cloned()
            .collect();
        let age_business_days = pyr(age_hours / BUSINESS_HOURS_PER_DAY, 2);
        let mut done_keys: Vec<String> = story_keys
            .iter()
            .filter(|key| done_tickets.contains(*key))
            .cloned()
            .collect();
        done_keys.sort();
        let mut reasons: Vec<String> = Vec::new();
        if age_business_days > stale_business_days {
            reasons.push(format!(
                "open {} (limit {})",
                human_hours(Some(age_hours)),
                human_hours(Some(stale_business_days * BUSINESS_HOURS_PER_DAY))
            ));
        }
        if !done_keys.is_empty() {
            reasons.push(format!(
                "ticket {} is Done in Jira but this PR is open",
                done_keys.join(", ")
            ));
        }
        let short = pr.repo.rsplit('/').next().unwrap_or(&pr.repo);
        facts.push(OpenFact {
            object_id: pr.object_id.clone(),
            repo: pr.repo.clone(),
            number: pr.pr_id,
            id: format!("{short}#{}", pr.pr_id),
            tickets: pr.ticket_keys.clone(),
            state: pr.state.clone(),
            age_hours,
            waiting_hours,
            age_business_days,
            stale: !reasons.is_empty(),
            reasons,
            created_ts: pr.created_ts,
        });
    }
    facts
}

/// analysis.rules.stale_prs.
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
    let _ = window;
    let facts = open_facts(court, sub, calendar, limit_days, done_tickets);
    let mut rows: Vec<Vec<(String, Json)>> = Vec::new();
    let mut stale_rows: Vec<(f64, f64, bool, i64)> = Vec::new();
    let mut stale_created: Vec<i64> = Vec::new();
    for fact in &facts {
        let ticket_done = fact
            .reasons
            .iter()
            .any(|reason| reason.contains("Done in Jira"));
        let age_excess = (fact.age_hours - limit_hours).max(0.0);
        let impact = if ticket_done {
            age_excess.max(fact.waiting_hours)
        } else {
            age_excess
        };
        let mut row: Vec<(String, Json)> = vec![
            (String::from("kind"), Json::str("pr")),
            (String::from("object_id"), Json::Str(fact.object_id.clone())),
            (String::from("repo"), Json::Str(fact.repo.clone())),
            (String::from("number"), Json::Int(fact.number)),
            (String::from("id"), Json::Str(fact.id.clone())),
            (
                String::from("tickets"),
                Json::Array(fact.tickets.iter().cloned().map(Json::Str).collect()),
            ),
            (String::from("state"), Json::Str(fact.state.clone())),
            (String::from("hours"), Json::Float(pyr(impact, 2))),
            (String::from("age_hours"), Json::Float(pyr(fact.age_hours, 2))),
            (
                String::from("age_business_days"),
                Json::Float(fact.age_business_days),
            ),
            (
                String::from("waiting_hours"),
                Json::Float(pyr(fact.waiting_hours, 2)),
            ),
            (String::from("limit_days"), Json::Float(limit_days)),
            (String::from("ticket_done"), Json::Bool(ticket_done)),
            (
                String::from("reasons"),
                Json::Array(fact.reasons.iter().cloned().map(Json::Str).collect()),
            ),
            (String::from("affected"), Json::Bool(fact.stale)),
        ];
        rows.push(std::mem::take(&mut row));
        if fact.stale {
            stale_rows.push((
                pyr(impact, 2),
                fact.age_hours,
                fact.age_business_days > limit_days,
                fact.number,
            ));
            stale_created.push(fact.created_ts);
        }
    }
    let stale_count = stale_rows.len() as i64;
    let ticket_done_open = facts
        .iter()
        .filter(|fact| {
            fact.stale
                && fact
                    .reasons
                    .iter()
                    .any(|reason| reason.contains("Done in Jira"))
        })
        .count() as i64;
    let over_age = stale_rows.iter().filter(|row| row.2).count() as i64;
    let oldest = stale_rows.iter().map(|row| row.1).fold(None::<f64>, |best, value| {
        Some(match best {
            Some(best) if best >= value => best,
            _ => value,
        })
    });
    let stale_hours = metrics::py_sum(stale_rows.iter().map(|row| row.0));
    let cohort_end = stale_created.iter().max().map(|stamp| metrics::iso(*stamp));
    let mut out = Json::object();
    out.set("available", Json::Bool(true))
        .set("open_prs", Json::Int(facts.len() as i64))
        .set("stale_prs", Json::Int(stale_count))
        .set("over_age", Json::Int(over_age))
        .set("ticket_done_open", Json::Int(ticket_done_open))
        .set("limit_days", Json::Float(limit_days))
        .set("limit_hours", Json::Float(limit_hours))
        .set("threshold_source", Json::Str(threshold_source))
        .set("min_n", Json::opt_int(min_n))
        .set("oldest_age_hours", Json::opt_float(oldest))
        .set("cohort_end", Json::opt_str(cohort_end))
        .set("hours", Json::Float(pyr(stale_hours, 2)))
        .set("rows", rows_json(drill_order(rows)))
        .set(
            "note",
            Json::Str(format!(
                "stale = open longer than {} or the ticket is Done in Jira while the PR is open; hours = the age past the limit, or the current wait when the ticket is Done",
                human_hours(Some(limit_days * 8.0))
            )),
        );
    out
}
