//! analysis.ballcourt.blocking_graph: the weighted directed waiting graph.
//!
//! ``X -> Y`` = "X waited on Y for N hours" over the window. One port, read by
//! `/api/blocking` and available to the remaining consumers that used to walk
//! the court object for it.

use std::collections::{BTreeSet, HashMap};

use crate::calendar::Calendar;
use crate::json::*;
use crate::metrics::{self, pyr};
use crate::model::{is_synthetic, Court, Interval, CI, REVIEW, SNAPSHOT_PHASE};

const ASSUMPTION: &str = "wall-clock hours (no working-hours calendar configured)";

/// analysis.ballcourt._queue_of: the role/queue label for an edge endpoint.
fn queue_of(court: &Court, person: &str, pr: Option<&crate::model::Pr>) -> String {
    if is_synthetic(person) {
        return person.to_string();
    }
    if matches!(pr, Some(pr) if pr.actor == person) {
        return String::from("author");
    }
    if court.sentinels.contains(person) {
        String::from("sentinel")
    } else {
        String::from(REVIEW)
    }
}

struct Edge {
    from: String,
    to: String,
    hours: f64,
    count: i64,
    prs: BTreeSet<String>,
}

struct Node {
    id: String,
    kind: &'static str,
    hours: f64,
    out_hours: f64,
    count: i64,
    wip_now: i64,
    solo_hours: f64,
}

pub fn graph(
    court: &Court,
    calendar: Option<&Calendar>,
    level: &str,
    window: (i64, i64),
) -> Result<Json, String> {
    if level != "queue" && level != "person" {
        return Err("level must be 'queue' or 'person'".to_string());
    }
    let (start, end) = window;
    let mut by_id: HashMap<&str, &crate::model::Pr> = HashMap::new();
    for state in &court.prs {
        by_id.insert(state.pr.object_id.as_str(), &state.pr);
    }
    let mut edges: HashMap<(String, String), Edge> = HashMap::new();
    let mut edge_order: Vec<(String, String)> = Vec::new();
    let mut nodes: HashMap<String, Node> = HashMap::new();
    let mut role_people: HashMap<String, BTreeSet<String>> = HashMap::new();

    // analysis.ballcourt keeps `intervals` in time order; the abandoned hours
    // sum in that order (a one-decimal round can flip at a half-way value).
    let mut measured: Vec<&Interval> = court
        .ordered()
        .filter(|interval| interval.measured() && interval.start < end && interval.end > start)
        .collect();
    let abandoned_count = measured.iter().filter(|interval| interval.abandoned).count();
    let abandoned_hours = if abandoned_count == 0 {
        Json::from(0i64)
    } else {
        Json::from(pyr(
            measured
                .iter()
                .filter(|interval| interval.abandoned)
                .map(|interval| interval.hours())
                .sum::<f64>(),
            1,
        ))
    };
    measured.retain(|interval| !interval.abandoned);

    for interval in &measured {
        let pr = by_id.get(interval.object_id).copied();
        let ci_wait = level == "queue" && interval.phase == "ci";
        let targets: Vec<String> = if ci_wait {
            vec![String::from(CI)]
        } else if level == "person" {
            interval.holders()
        } else {
            match interval.waited_on() {
                Some(person) => vec![person],
                None => Vec::new(),
            }
        };
        if targets.is_empty() {
            continue;
        }
        // concepts.md §2: a bot handover is not a person handover.
        let mut handed_by: Option<String> = if ci_wait {
            Some(interval.author.to_string())
        } else {
            Some(interval.by.to_string())
        };
        if handed_by
            .as_deref()
            .map(|person| court.bots.contains(person))
            .unwrap_or(false)
        {
            handed_by = if court.bots.contains(interval.author) {
                None
            } else {
                Some(interval.author.to_string())
            };
        }
        let handed_by = match handed_by {
            Some(person) => person,
            None => continue,
        };
        let (x, xkind) = endpoint(court, level, &handed_by, pr, &mut role_people);
        for person in targets {
            let hours = interval.hours_for(&person);
            let (y, ykind) = endpoint(court, level, &person, pr, &mut role_people);
            if x == y {
                continue;
            }
            let key = (x.clone(), y.clone());
            if !edges.contains_key(&key) {
                edge_order.push(key.clone());
                edges.insert(
                    key.clone(),
                    Edge {
                        from: x.clone(),
                        to: y.clone(),
                        hours: 0.0,
                        count: 0,
                        prs: BTreeSet::new(),
                    },
                );
            }
            let edge = edges.get_mut(&key).unwrap();
            edge.hours += hours;
            edge.count += 1;
            edge.prs.insert(interval.object_id.to_string());
            let solo = level == "person" && interval.solo();
            for (node_id, kind, waited_on) in [
                (x.clone(), xkind, false),
                (y.clone(), ykind, true),
            ] {
                let entry = nodes.entry(node_id.clone()).or_insert_with(|| Node {
                    id: node_id,
                    kind,
                    hours: 0.0,
                    out_hours: 0.0,
                    count: 0,
                    wip_now: 0,
                    solo_hours: 0.0,
                });
                if waited_on {
                    entry.hours += hours;
                    entry.count += 1;
                    if solo {
                        entry.solo_hours += hours;
                    }
                } else {
                    entry.out_hours += hours;
                }
            }
        }
    }

    // The current WIP per node: open PRs whose latest measured interval waits
    // on it.
    let mut latest: HashMap<&str, &Interval> = HashMap::new();
    for interval in court.ordered() {
        if !interval.open || interval.phase == SNAPSHOT_PHASE {
            continue;
        }
        match latest.get(interval.object_id) {
            Some(previous) if interval.start < previous.start => {}
            _ => {
                latest.insert(interval.object_id, interval);
            }
        }
    }
    for interval in latest.values() {
        let pr = by_id.get(interval.object_id).copied();
        let targets: Vec<String> = if level == "person" {
            interval.holders()
        } else {
            match interval.waited_on() {
                Some(person) => vec![person],
                None => Vec::new(),
            }
        };
        for person in targets {
            let (node_id, _kind) = endpoint(court, level, &person, pr, &mut role_people);
            if let Some(node) = nodes.get_mut(&node_id) {
                node.wip_now += 1;
            }
        }
    }

    let days = (((end - start) as f64) / 1e6 / 86400.0).max(1e-9);
    let mut out_edges: Vec<Json> = Vec::with_capacity(edge_order.len());
    for key in &edge_order {
        let edge = &edges[key];
        let hours = pyr(edge.hours, 1);
        let mut value = jobject();
        value
            .set("from", jstr(&edge.from))
            .set("to", jstr(&edge.to))
            .set("hours", Json::from(hours))
            .set("count", Json::from(edge.count))
            .set(
                "mean_hours",
                Json::from(if edge.count > 0 {
                    pyr(hours / edge.count as f64, 1)
                } else {
                    0.0
                }),
            )
            .set("per_day", Json::from(pyr(hours / days, 2)))
            .set("prs", Json::from(edge.prs.len() as i64));
        out_edges.push(value);
    }
    out_edges.sort_by(|left, right| {
        let hours = |row: &Json| row.get("hours").and_then(|value| value.as_f64()).unwrap_or(0.0);
        hours(right)
            .partial_cmp(&hours(left))
            .unwrap_or(std::cmp::Ordering::Equal)
    });

    let mut node_rows: Vec<Json> = Vec::new();
    for node in nodes.values() {
        let people: Vec<String> = if node.kind == "role" {
            role_people
                .get(&node.id)
                .map(|people| people.iter().cloned().collect())
                .unwrap_or_default()
        } else {
            Vec::new()
        };
        let hours = pyr(node.hours, 1);
        let out_hours = pyr(node.out_hours, 1);
        let solo_hours = pyr(node.solo_hours, 1);
        let mut value = jobject();
        value
            .set("id", jstr(&node.id))
            .set("label", jstr(&node.id))
            .set("kind", jstr(node.kind))
            .set("hours", Json::from(hours))
            .set("out_hours", Json::from(out_hours))
            .set("count", Json::from(node.count))
            .set("wip_now", Json::from(node.wip_now))
            .set("per_day", Json::from(pyr(hours / days, 2)))
            .set("solo_hours", Json::from(solo_hours))
            .set(
                "people",
                Json::Array(people.into_iter().map(Json::from).collect()),
            )
            .set(
                "solo_share",
                if hours > 0.0 {
                    Json::from(pyr(solo_hours / hours, 4))
                } else {
                    Json::Null
                },
            );
        node_rows.push(value);
    }
    node_rows.sort_by(|left, right| {
        let hours = |row: &Json| row.get("hours").and_then(|value| value.as_f64()).unwrap_or(0.0);
        let id = |row: &Json| match row.get("id") {
            Some(Json::String(id)) => id.clone(),
            _ => String::new(),
        };
        hours(right)
            .partial_cmp(&hours(left))
            .unwrap_or(std::cmp::Ordering::Equal)
            .then(id(left).cmp(&id(right)))
    });

    let total = pyr(
        out_edges
            .iter()
            .map(|edge| edge.get("hours").and_then(|value| value.as_f64()).unwrap_or(0.0))
            .sum::<f64>(),
        1,
    );
    let counts: i64 = out_edges
        .iter()
        .map(|edge| edge.get("count").and_then(|value| value.as_i64()).unwrap_or(0))
        .sum();
    let event_count = court.events;
    let mut bots: Vec<String> = court.bots.iter().cloned().collect();
    bots.sort();
    let mut out = jobject();
    out.set("ok", Json::from(true))
        .set(
            "hours_mode",
            jstr(if calendar.is_some() { "business" } else { "wall-clock" }),
        )
        .set(
            "assumption",
            jstr(match calendar {
                Some(calendar) => calendar.describe(),
                None => String::from(ASSUMPTION),
            }),
        )
        .set(
            "attribution",
            jstr(if level == "person" {
                "a wait is attributed to every party the ball was concurrently with \
(the author while their debt stands, plus every pending reviewer), priced on \
each holder's own calendar; solo_hours is the part where that party was the \
only open ball"
            } else {
                "a wait is attributed to the party the ball was with; the review \
queue counts one wait per PR, however many reviewers were asked"
            }),
        )
        .set(
            "hours_kind",
            jstr(if level == "person" { "person-hours" } else { "wait-hours" }),
        )
        .set("direction", jstr("waits_on"))
        .set("current", Json::from(false))
        .set(
            "direction_note",
            jstr("every edge is from -> to = 'from waited on to for N hours' over \
the window; this is an aggregate, not who holds the ball now"),
        )
        .set("level", jstr(level))
        .set(
            "bots_excluded",
            Json::Array(bots.into_iter().map(Json::from).collect()),
        )
        .set(
            "hours_note",
            jstr(if level == "person" {
                "person-hours charge every concurrent holder, so one wait with \
three holders is counted three times; solo_hours is the part where that person \
was the only open ball — read solo as the marginal load and hours as the shared \
wait it came from. This is not the sentinel's response time (Queue → response \
time: last peer answer → first response), which is a different metric"
            } else {
                "wait-hours count each wait once, under the role/queue that held \
it; this is not the sentinel's response time (a different metric)"
            }),
        )
        .set(
            "window",
            {
                let mut value = jobject();
                value
                    .set("start", jstr(metrics::iso(start)))
                    .set("end", jstr(metrics::iso(end)))
                    .set("days", Json::from(pyr(days, 1)));
                value
            },
        )
        .set("nodes", Json::Array(node_rows))
        .set("edges", Json::Array(out_edges))
        .set(
            "totals",
            {
                let mut totals = jobject();
                totals
                    .set("nodes", Json::from(nodes.len() as i64))
                    .set("edges", Json::from(edges.len() as i64))
                    .set("hours", Json::from(total))
                    .set("abandoned_hours", abandoned_hours)
                    .set(
                        "mean_wait_hours",
                        Json::from(pyr(total / (counts.max(1)) as f64, 1)),
                    )
                    .set("events", Json::from(event_count));
                totals
            },
        );
    Ok(out)
}

/// analysis.ballcourt.blocking_graph's `endpoint`: an id and its kind.
fn endpoint(
    court: &Court,
    level: &str,
    person: &str,
    pr: Option<&crate::model::Pr>,
    role_people: &mut HashMap<String, BTreeSet<String>>,
) -> (String, &'static str) {
    if level == "person" {
        if is_synthetic(person) {
            return (person.to_string(), "synthetic");
        }
        return (person.to_string(), "person");
    }
    let queue = queue_of(court, person, pr);
    if !is_synthetic(person) && !court.bots.contains(person) {
        role_people
            .entry(queue.clone())
            .or_default()
            .insert(person.to_string());
    }
    (queue, "role")
}
