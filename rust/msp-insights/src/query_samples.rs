//! analysis.query_facts' sample builders, for every emitter.
//!
//! One substrate per document: `wip` (the daily gauge), `in_flight_age`,
//! `review_wait`/`author_wait` (episode runs plus the open charge), `throughput`
//! and `segment_hours` (and `cycle`, which is a metrics call). The review-round
//! and story-sample surfaces (`first_review`, `rounds`, `story_count`) read the
//! PR events, the holders' calendars and the ticket layer directly. The
//! document API (validation, dims, filters, aggregations, catalog) stays
//! Python; this returns the same `Sample` rows — value, window stamps, cohort
//! and dims — as parallel columns, because 141k sample dicts cost more to cross
//! the seam than the emitter they replace.

use std::collections::HashMap;
use std::sync::Arc;

use crate::calendar::Calendar;
use crate::cycle::raw_hours;
use crate::jira::{self, JiraData};
use crate::json::*;
use crate::load;
use crate::metrics::{self, pyr};
use crate::model::Court;
use crate::sprint;
use crate::substrate::Substrate;

const SYNTHETIC: [&str; 4] = [
    crate::model::REVIEW,
    "CI",
    "calendar",
    crate::model::READY,
];

fn is_synthetic(name: &str) -> bool {
    SYNTHETIC.contains(&name)
}

/// analysis.query_facts._person_kind.
fn person_kind(court: &Court, person: Option<&str>) -> Option<String> {
    person.map(|person| {
        String::from(if court.bots.contains(person) {
            "bot"
        } else if court.sentinels.contains(person) {
            "sentinel"
        } else {
            "human"
        })
    })
}

/// analysis.query_facts._person_or_none: a bot never names a person.
fn person_or_none(court: &Court, person: Option<&str>) -> Option<String> {
    match person {
        None => None,
        Some(person) if court.bots.contains(person) => None,
        Some(person) => Some(person.to_string()),
    }
}

/// analysis.query_facts._pr_state.
fn pr_state(pr: &crate::model::Pr) -> String {
    if !pr.state.is_empty() {
        return pr.state.clone();
    }
    if pr.closed_ts.is_none() {
        String::from("open")
    } else {
        String::from("completed")
    }
}

/// analysis.query_facts._pr_dims, as the typed dims struct.
fn pr_dims(
    court: &Court,
    pr: &crate::model::Pr,
    kinds: &HashMap<String, &'static str>,
    states: &HashMap<String, Option<String>>,
    person: Option<&str>,
    role: Option<&str>,
    kind: Option<&str>,
) -> Dims {
    let person = person_or_none(court, person);
    let kind_of = person
        .clone()
        .or_else(|| Some(pr.actor.clone()));
    Dims {
        person,
        person_kind: person_kind(court, kind_of.as_deref()),
        role: role.map(|role| role.to_string()),
        repo: Some(pr.repo.clone()),
        pr: Some(format!("{}#{}", pr.repo, pr.pr_id)),
        ticket: jira::primary_ticket(&pr.ticket_keys, kinds, states),
        tickets: pr.ticket_keys.clone(),
        object_id: Some(pr.object_id.clone()),
        state: Some(pr_state(pr)),
        kind: kind.map(|kind| kind.to_string()),
        ..Dims::default()
    }
}

/// One sample's dimensions. The metric's own key set decides which travel.
#[derive(Default)]
struct Dims {
    person: Option<String>,
    person_kind: Option<String>,
    role: Option<String>,
    repo: Option<String>,
    pr: Option<String>,
    ticket: Option<String>,
    tickets: Vec<String>,
    object_id: Option<String>,
    state: Option<String>,
    kind: Option<String>,
    segment: Option<String>,
    epic: Option<String>,
    required: Option<bool>,
}

struct SampleRow {
    sample_id: String,
    value: Option<f64>,
    start: Option<i64>,
    end: Option<i64>,
    sample_time: Option<i64>,
    cohort: &'static str,
    dims: Dims,
    keys: &'static [&'static str],
}

// The per-metric dim key sets, matching `_pr_dims` and the emitters' own dicts.
const PR_DIMS: &[&str] = &[
    "person", "person_kind", "role", "repo", "pr", "ticket", "tickets",
    "object_id", "state",
];
const PR_KIND_DIMS: &[&str] = &[
    "person", "person_kind", "role", "repo", "pr", "ticket", "tickets",
    "object_id", "state", "kind",
];
const PERSON_DIMS: &[&str] = &["person", "person_kind"];
const IN_FLIGHT_DIMS: &[&str] = &[
    "person", "person_kind", "role", "repo", "pr", "ticket", "tickets",
    "object_id",
];
const SEGMENT_DIMS: &[&str] = &[
    "person", "person_kind", "ticket", "segment", "state", "epic",
];
const STORY_DIMS: &[&str] = &[
    "person", "person_kind", "repo", "pr", "ticket", "state", "kind", "epic",
];
const STORY_COUNT_DIMS: &[&str] = &[
    "person", "person_kind", "ticket", "state", "epic",
];
const EPISODE_DIMS: &[&str] = &[
    "person", "person_kind", "role", "repo", "pr", "ticket", "tickets",
    "object_id", "state", "required",
];

#[allow(clippy::too_many_arguments)]
fn row(
    sample_id: String,
    value: Option<f64>,
    start: Option<i64>,
    end: Option<i64>,
    sample_time: Option<i64>,
    cohort: &'static str,
    dims: Dims,
    keys: &'static [&'static str],
) -> SampleRow {
    SampleRow {
        sample_id,
        value,
        start,
        end,
        sample_time,
        cohort,
        dims,
        keys,
    }
}

fn dim_value(dims: &Dims, key: &str) -> Json {
    let text = match key {
        "person" => dims.person.as_ref(),
        "person_kind" => dims.person_kind.as_ref(),
        "role" => dims.role.as_ref(),
        "repo" => dims.repo.as_ref(),
        "pr" => dims.pr.as_ref(),
        "ticket" => dims.ticket.as_ref(),
        "object_id" => dims.object_id.as_ref(),
        "state" => dims.state.as_ref(),
        "kind" => dims.kind.as_ref(),
        "segment" => dims.segment.as_ref(),
        "epic" => dims.epic.as_ref(),
        _ => None,
    };
    jopt_str(text.map(|text| text.clone()))
}

/// One metric's block as parallel columns (the Python side zips them).
///
/// A metric can mix shapes (`throughput` carries PR rows and story rows with
/// different dims), so each row names one of the block's `dim_shapes`; the
/// columns cover their union.
fn block(rows: Vec<SampleRow>, available: bool, reason: Option<&str>) -> Json {
    let n = rows.len();
    let mut shapes: Vec<&'static [&'static str]> = Vec::new();
    let mut shape_of: Vec<usize> = Vec::with_capacity(n);
    for sample in &rows {
        let index = match shapes.iter().position(|shape| *shape == sample.keys) {
            Some(index) => index,
            None => {
                shapes.push(sample.keys);
                shapes.len() - 1
            }
        };
        shape_of.push(index);
    }
    let mut union: Vec<&'static str> = Vec::new();
    for shape in &shapes {
        for key in *shape {
            if !union.contains(key) {
                union.push(key);
            }
        }
    }
    let mut ids: Vec<Json> = Vec::with_capacity(n);
    let mut values: Vec<Json> = Vec::with_capacity(n);
    let mut starts: Vec<Json> = Vec::with_capacity(n);
    let mut ends: Vec<Json> = Vec::with_capacity(n);
    let mut times: Vec<Json> = Vec::with_capacity(n);
    let mut cohorts: Vec<Json> = Vec::with_capacity(n);
    let mut columns: Vec<(&str, Vec<Json>)> =
        union.iter().map(|key| (*key, Vec::with_capacity(n))).collect();
    for (index, sample) in rows.iter().enumerate() {
        ids.push(jstr(&sample.sample_id));
        values.push(jopt_float(sample.value));
        starts.push(jopt_int(sample.start));
        ends.push(jopt_int(sample.end));
        times.push(jopt_int(sample.sample_time));
        cohorts.push(jstr(sample.cohort));
        for (key, column) in columns.iter_mut() {
            if !sample.keys.contains(key) {
                column.push(Json::Null);
                continue;
            }
            match *key {
                "tickets" => column.push(Json::Array(
                    sample.dims.tickets.iter().cloned().map(Json::from).collect(),
                )),
                "required" => column.push(match sample.dims.required {
                    Some(flag) => Json::from(flag),
                    None => Json::Null,
                }),
                other => column.push(dim_value(&sample.dims, other)),
            }
        }
        let _ = index;
    }
    let mut out = jobject();
    out.set("available", Json::from(available))
        .set("reason", jopt_str(reason.map(|text| text.to_string())))
        .set(
            "dim_shapes",
            Json::Array(
                shapes
                    .iter()
                    .map(|shape| {
                        Json::Array(shape.iter().map(|key| jstr(*key)).collect())
                    })
                    .collect(),
            ),
        )
        .set(
            "dim_shape",
            Json::Array(shape_of.into_iter().map(|index| Json::from(index as i64)).collect()),
        )
        .set("sample_id", Json::Array(ids))
        .set("value", Json::Array(values))
        .set("start", Json::Array(starts))
        .set("end", Json::Array(ends))
        .set("sample_time", Json::Array(times))
        .set("cohort", Json::Array(cohorts));
    for (key, column) in columns {
        out.set(key, Json::Array(column));
    }
    out
}

fn wrap(name: &str, value: Json) -> Json {
    let mut out = jobject();
    out.set(name, value);
    out
}

fn unavailable(name: &str, reason: &str) -> Json {
    wrap(name, block(Vec::new(), false, Some(reason)))
}

/// analysis.query_facts.sample_batch: every requested metric's samples, built
/// over one substrate (the document's metrics share it).
pub fn samples(
    court: &Court,
    calendar: Option<&Calendar>,
    data: &JiraData,
    window: (i64, i64),
    metrics: &[String],
    cycles: Arc<HashMap<String, crate::cycle::Cycle>>,
) -> Json {
    let mut out = jobject();
    // The substrate is built on first need, and only as deep as the metrics
    // ask: `cycle` reads no walk, and the others read the PR index and the
    // cycles but not the episode runs.
    let mut sub: Option<Substrate> = None;
    let mut full = false;
    for metric in metrics {
        let needs_full = matches!(metric.as_str(), "review_wait" | "author_wait");
        let needs_sub = needs_full
            || matches!(
                metric.as_str(),
                "wip" | "in_flight_age" | "segment_hours" | "throughput"
            );
        if needs_sub && (sub.is_none() || (needs_full && !full)) {
            let built = if needs_full {
                Substrate::build(court, window, Some(data))
            } else {
                Substrate::build_shallow(court, window, Some(data))
            };
            sub = Some(built.with_cycles(cycles.clone()));
            full = needs_full;
        }
        let built = || sub.as_ref().expect("the substrate is built for this metric");
        let value = match metric.as_str() {
            "wip" => emit_wip(court, built(), calendar, window),
            "in_flight_age" => emit_in_flight_age(court, built(), calendar, data),
            "review_wait" => emit_episode(court, built(), data, "review"),
            "author_wait" => emit_episode(court, built(), data, "author"),
            "cycle" => emit_cycle(court, calendar, data),
            "segment_hours" => emit_segment_hours(court, built(), calendar, data),
            "throughput" => emit_throughput(court, built(), calendar, data, window),
            "first_review" => emit_first_review(court, calendar, data),
            "rounds" => emit_rounds(court, data),
            "story_count" => emit_story_count(court, data, window),
            _ => continue,
        };
        for (key, item) in value
            .as_object()
            .map(|map| map.clone())
            .unwrap_or_default()
        {
            out.set(&key, item);
        }
    }
    out
}

// --------------------------------------------------------------------------- //
// wip
// --------------------------------------------------------------------------- //
fn emit_wip(court: &Court, sub: &Substrate, calendar: Option<&Calendar>, window: (i64, i64)) -> Json {
    if court.prs.is_empty() || court.intervals.is_empty() {
        return unavailable("wip", "no PR interval timeline in this store");
    }
    let start = window.0;
    let mut rows: Vec<SampleRow> = Vec::new();
    // The queue series' own daily buckets: its per-person `wip` array is the
    // gauge, and its mean equals this metric's mean by construction.
    if let Ok(series) = crate::queues::series(court, sub, calendar, "person", window, Some(24.0)) {
        if let Some(Json::Array(streams)) = series.get("streams") {
            for entry in streams {
                let role = entry.get("role").and_then(|v| v.as_str()).unwrap_or("");
                if role != "person" && role != "sentinel" {
                    continue;
                }
                let person = match entry.get("id").and_then(|v| v.as_str()) {
                    Some(person) if !person.is_empty() => person,
                    _ => continue,
                };
                if court.bots.contains(person) {
                    continue;
                }
                let wip = match entry.get("wip").and_then(|v| v.as_array()) {
                    Some(wip) => wip,
                    None => continue,
                };
                for (index, value) in wip.iter().enumerate() {
                    let moment = start + (index as i64) * 86_400_000_000;
                    if moment > court.snapshot {
                        continue;
                    }
                    rows.push(row(
                        format!("{person}|{}", metrics::iso(moment)),
                        value.as_f64(),
                        Some(moment),
                        Some(moment),
                        Some(moment),
                        "gauge_day",
                        Dims {
                            person: Some(person.to_string()),
                            person_kind: person_kind(court, Some(person)),
                            ..Dims::default()
                        },
                        PERSON_DIMS,
                    ));
                }
            }
        }
    }
    // The instant gauge: open intervals by exact overlap (the tail included).
    let mut counts: Vec<(String, i64)> = Vec::new();
    let mut index: HashMap<String, usize> = HashMap::new();
    for interval in court.ordered() {
        if interval.abandoned {
            continue;
        }
        if !(interval.start <= court.snapshot && court.snapshot <= interval.end) {
            continue;
        }
        for person in interval.holders() {
            if is_synthetic(&person) || court.bots.contains(&person) {
                continue;
            }
            match index.get(&person) {
                Some(position) => counts[*position].1 += 1,
                None => {
                    index.insert(person.clone(), counts.len());
                    counts.push((person, 1));
                }
            }
        }
    }
    for (person, value) in counts {
        rows.push(row(
            format!("{person}|snapshot"),
            Some(value as f64),
            Some(court.snapshot),
            Some(court.snapshot),
            Some(court.snapshot),
            "snapshot",
            Dims {
                person: Some(person.clone()),
                person_kind: person_kind(court, Some(&person)),
                ..Dims::default()
            },
            PERSON_DIMS,
        ));
    }
    wrap("wip", block(rows, true, None))
}

// --------------------------------------------------------------------------- //
// in_flight_age
// --------------------------------------------------------------------------- //
fn emit_in_flight_age(
    court: &Court,
    sub: &Substrate,
    calendar: Option<&Calendar>,
    data: &JiraData,
) -> Json {
    if court.prs.is_empty() {
        return unavailable("in_flight_age", "no PR objects in this store");
    }
    let rows = crate::aging::pr_rows(court, sub, calendar, Some(data), Some(crate::model::REVIEW));
    let mut samples: Vec<SampleRow> = Vec::new();
    for value in &rows {
        let holders: Vec<&Json> = value
            .get("holder")
            .and_then(|item| item.as_array())
            .map(|holders| {
                holders
                    .iter()
                    .filter(|holder| {
                        let role = holder.get("role").and_then(|v| v.as_str()).unwrap_or("");
                        let queue = holder
                            .get("queue")
                            .and_then(|v| v.as_bool())
                            .unwrap_or(false);
                        !role.is_empty() && !queue
                    })
                    .collect()
            })
            .unwrap_or_default();
        let single = holders.len() == 1;
        let person = if single {
            holders[0].get("person").and_then(|v| v.as_str())
        } else {
            None
        };
        let role = if single {
            holders[0]
                .get("role")
                .and_then(|v| v.as_str())
                .map(|role| role.to_string())
        } else if holders.is_empty() {
            Some(String::from("queue"))
        } else {
            Some(String::from("multiple"))
        };
        let repo = value.get("repo").and_then(|v| v.as_str());
        let number = value
            .get("pr")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .trim_start_matches('#');
        let ticket = value.get("ticket").and_then(|v| v.as_str());
        let object_id = value.get("object_id").and_then(|v| v.as_str()).unwrap_or("");
        let age = value.get("age_hours").and_then(|v| v.as_f64());
        let entered = parse_iso(value.get("entered").and_then(|v| v.as_str()));
        samples.push(row(
            object_id.to_string(),
            age,
            entered,
            Some(court.snapshot),
            Some(court.snapshot),
            "all",
            Dims {
                person: person_or_none(court, person),
                person_kind: person_kind(court, person),
                role,
                repo: repo.map(|repo| repo.to_string()),
                pr: repo.map(|repo| format!("{repo}#{number}")),
                ticket: ticket.map(|ticket| ticket.to_string()),
                tickets: ticket.map(|ticket| vec![ticket.to_string()]).unwrap_or_default(),
                object_id: Some(object_id.to_string()),
                ..Dims::default()
            },
            IN_FLIGHT_DIMS,
        ));
    }
    wrap("in_flight_age", block(samples, true, None))
}

// --------------------------------------------------------------------------- //
// review_wait / author_wait
// --------------------------------------------------------------------------- //
fn emit_episode(court: &Court, sub: &Substrate, data: &JiraData, kind: &str) -> Json {
    let metric = if kind == "review" {
        "review_wait"
    } else {
        "author_wait"
    };
    if court.prs.is_empty() {
        return unavailable(metric, "no PR objects in this store");
    }
    if court.intervals.is_empty() {
        return unavailable(metric, "no interval timeline in this store");
    }
    let (kinds, states) = jira::ticket_maps(data);
    let mut by_id: HashMap<&str, &crate::model::Pr> = HashMap::new();
    for state in &court.prs {
        by_id.insert(state.pr.object_id.as_str(), &state.pr);
    }
    let unrequired = if kind == "review" {
        sub.pending_at_close(court).clone()
    } else {
        HashMap::new()
    };
    let episodes = if kind == "review" {
        &sub.review_episodes
    } else {
        &sub.author_episodes
    };
    let role = if kind == "review" { "reviewer" } else { "author" };
    let mut samples: Vec<SampleRow> = Vec::new();
    for episode in episodes {
        let pr = match by_id.get(episode.object_id.as_str()) {
            Some(pr) => *pr,
            None => continue,
        };
        let required = if kind != "review" {
            true
        } else {
            !unrequired
                .get(&episode.object_id)
                .map(|people| people.contains(&episode.person))
                .unwrap_or(false)
        };
        let mut dims = pr_dims(
            court,
            pr,
            &kinds,
            &states,
            Some(&episode.person),
            Some(role),
            None,
        );
        dims.required = Some(required);
        samples.push(row(
            format!(
                "{}|{}|{}",
                episode.person,
                episode.object_id,
                metrics::iso(episode.first_ts)
            ),
            Some(episode.hours),
            Some(episode.first_ts),
            Some(episode.last_ts),
            Some(episode.last_ts),
            "completed",
            dims,
            EPISODE_DIMS,
        ));
    }
    // The ``open`` cohort: the censored run that reaches the snapshot, from the
    // one charge walker the delivery list and the person digest read too.
    let charges = crate::delivery::open_charges(court);
    let mut by_object: HashMap<&str, Vec<&crate::delivery::Charge>> = HashMap::new();
    for ((object_id, _person), charge) in &charges {
        by_object
            .entry(object_id.as_str())
            .or_default()
            .push(charge);
    }
    for entries in by_object.values_mut() {
        entries.sort_by(|left, right| left.person.cmp(&right.person));
    }
    for state in &court.prs {
        let pr = &state.pr;
        if pr.closed_ts.is_some() || court.intervals_of(state).is_empty() {
            continue;
        }
        for charge in by_object.get(pr.object_id.as_str()).cloned().unwrap_or_default() {
            if kind == "review" && charge.role == "author" {
                continue;
            }
            if kind == "author" && charge.role != "author" {
                continue;
            }
            let mut dims = pr_dims(
                court,
                pr,
                &kinds,
                &states,
                Some(&charge.person),
                Some(role),
                None,
            );
            dims.required = Some(true);
            samples.push(row(
                format!("{}|{}|open", charge.person, pr.object_id),
                charge.hours,
                charge.asked_since,
                Some(court.snapshot),
                Some(court.snapshot),
                "open",
                dims,
                EPISODE_DIMS,
            ));
        }
    }
    wrap(metric, block(samples, true, None))
}

// --------------------------------------------------------------------------- //
// cycle
// --------------------------------------------------------------------------- //
fn emit_cycle(court: &Court, calendar: Option<&Calendar>, data: &JiraData) -> Json {
    if court.prs.is_empty() {
        return unavailable("cycle", "no PR objects in this store");
    }
    let (kinds, states) = jira::ticket_maps(data);
    let mut samples: Vec<SampleRow> = Vec::new();
    for state in &court.prs {
        let pr = &state.pr;
        let created = pr.created_ts;
        if pr.closed_ts.is_some() && pr.state != "merged" {
            continue;
        }
        let merged = pr.closed_ts.is_some();
        let end = pr.closed_ts.unwrap_or(court.snapshot);
        let hours = pyr(raw_hours(calendar, None, created, end), 2);
        let dims = pr_dims(court, pr, &kinds, &states, Some(&pr.actor), None, None);
        samples.push(row(
            pr.object_id.clone(),
            Some(hours),
            Some(created),
            Some(end),
            Some(end),
            if merged { "completed" } else { "open" },
            dims,
            PR_DIMS,
        ));
    }
    wrap("cycle", block(samples, true, None))
}

// --------------------------------------------------------------------------- //
// segment_hours
// --------------------------------------------------------------------------- //
fn emit_segment_hours(
    court: &Court,
    sub: &Substrate,
    calendar: Option<&Calendar>,
    data: &JiraData,
) -> Json {
    if data.stories.is_empty() {
        return unavailable(
            "segment_hours",
            "no STORY objects in this store (Jira layer absent)",
        );
    }
    let verification = data
        .stories
        .iter()
        .any(|story| jira::first_status(story, "in_verification").is_some());
    let keys = crate::cycle::segment_keys(verification);
    let mut samples: Vec<SampleRow> = Vec::new();
    for story in &data.stories {
        let cycle = match sub.cycle(court, data, story) {
            Some(cycle) => cycle,
            None => continue,
        };
        let done = cycle.get("done");
        for key in &keys {
            let hours = match crate::aging::segment_hours(calendar, cycle, key) {
                Some(hours) => hours,
                None => continue,
            };
            let (left, right) = crate::cycle::bounds_for(key);
            let t1 = cycle.ordered_of(left).or_else(|| cycle.get(left));
            let t2 = cycle.ordered_of(right).or_else(|| cycle.get(right));
            let (t1, t2) = match (t1, t2) {
                (Some(t1), Some(t2)) => (t1, t2),
                _ => continue,
            };
            let state = match &story.state {
                Some(state) if !state.is_empty() => state.clone(),
                _ => String::from(if done.is_some() { "completed" } else { "open" }),
            };
            samples.push(row(
                format!("{}|{}", story.key, key),
                Some(hours),
                Some(t1),
                Some(t2),
                Some(t2),
                if done.is_some() { "completed" } else { "open" },
                Dims {
                    person: person_or_none(court, story.actor.as_deref()),
                    person_kind: person_kind(court, story.actor.as_deref()),
                    ticket: Some(story.key.clone()),
                    segment: Some(key.to_string()),
                    state: Some(state),
                    epic: story.epic_key.clone(),
                    ..Dims::default()
                },
                SEGMENT_DIMS,
            ));
        }
    }
    wrap("segment_hours", block(samples, true, None))
}

// --------------------------------------------------------------------------- //
// throughput
// --------------------------------------------------------------------------- //
fn emit_throughput(
    court: &Court,
    sub: &Substrate,
    calendar: Option<&Calendar>,
    data: &JiraData,
    window: (i64, i64),
) -> Json {
    let (kinds, states) = jira::ticket_maps(data);
    let mut samples: Vec<SampleRow> = Vec::new();
    for state in &court.prs {
        let pr = &state.pr;
        let closed = match pr.closed_ts {
            Some(closed) if pr.state == "merged" => closed,
            _ => continue,
        };
        let dims = pr_dims(
            court,
            pr,
            &kinds,
            &states,
            Some(&pr.actor),
            None,
            Some("pr"),
        );
        samples.push(row(
            format!("pr:{}", pr.object_id),
            Some(1.0),
            Some(pr.created_ts),
            Some(closed),
            Some(closed),
            "completed",
            dims,
            PR_KIND_DIMS,
        ));
    }
    if !data.stories.is_empty() {
        for (key, _hours, _done) in
            crate::aging::story_cycle_cohort(court, sub, calendar, data, window)
        {
            let story = match data.stories.iter().find(|story| story.key == key) {
                Some(story) => story,
                None => continue,
            };
            let done = crate::sprint::done_at(story);
            samples.push(row(
                format!("story:{}", story.key),
                Some(1.0),
                story.start(),
                done,
                done,
                "completed",
                Dims {
                    person: person_or_none(court, story.actor.as_deref()),
                    person_kind: person_kind(court, story.actor.as_deref()),
                    ticket: Some(story.key.clone()),
                    state: Some(String::from("done")),
                    kind: Some(String::from("story")),
                    epic: story.epic_key.clone(),
                    ..Dims::default()
                },
                STORY_DIMS,
            ));
        }
    }
    if court.prs.is_empty() && data.stories.is_empty() {
        return unavailable("throughput", "no PR or STORY objects in this store");
    }
    wrap("throughput", block(samples, true, None))
}

// --------------------------------------------------------------------------- //
// first_review
// --------------------------------------------------------------------------- //
/// analysis.query_facts.emit_first_review: opened to the first human review
/// remark (prd/81), priced on the reviewer's calendar; a PR with no review yet
/// is right-censored at close (or the snapshot).
fn emit_first_review(court: &Court, calendar: Option<&Calendar>, data: &JiraData) -> Json {
    if court.prs.is_empty() {
        return unavailable("first_review", "no PR objects in this store");
    }
    let (kinds, states) = jira::ticket_maps(data);
    let mut samples: Vec<SampleRow> = Vec::new();
    for state in &court.prs {
        let pr = &state.pr;
        let created = pr.created_ts;
        match load::first_review(state, &court.bots) {
            Some(first) => {
                // the wait ends at the first human review: an open PR whose
                // review already happened is a **completed** measurement for
                // this metric. Censoring only applies to a PR with no review.
                let hours = pyr(raw_hours(calendar, Some(first.actor), created, first.ts), 2);
                let dims = pr_dims(
                    court,
                    pr,
                    &kinds,
                    &states,
                    Some(first.actor),
                    Some("reviewer"),
                    None,
                );
                samples.push(row(
                    pr.object_id.clone(),
                    Some(hours),
                    Some(created),
                    Some(first.ts),
                    Some(first.ts),
                    "completed",
                    dims,
                    PR_DIMS,
                ));
            }
            None => {
                // no human review yet: right-censored at close (or the snapshot)
                let end = pr.closed_ts.unwrap_or(court.snapshot);
                let hours = pyr(raw_hours(calendar, None, created, end), 2);
                let dims = pr_dims(
                    court,
                    pr,
                    &kinds,
                    &states,
                    Some(&pr.actor),
                    None,
                    None,
                );
                samples.push(row(
                    pr.object_id.clone(),
                    Some(hours),
                    Some(created),
                    Some(end),
                    Some(end),
                    "open",
                    dims,
                    PR_DIMS,
                ));
            }
        }
    }
    wrap("first_review", block(samples, true, None))
}

// --------------------------------------------------------------------------- //
// rounds
// --------------------------------------------------------------------------- //
/// analysis.query_facts.emit_rounds: ballcourt.review_round_events per closed
/// PR (the definition rules.rework_loops uses). The metric declares only a
/// completed cohort, so an open PR has no completed round count to report.
fn emit_rounds(court: &Court, data: &JiraData) -> Json {
    if court.prs.is_empty() {
        return unavailable("rounds", "no PR objects in this store");
    }
    let (kinds, states) = jira::ticket_maps(data);
    let mut samples: Vec<SampleRow> = Vec::new();
    for state in &court.prs {
        let pr = &state.pr;
        let closed = match pr.closed_ts {
            Some(closed) => closed,
            None => continue,
        };
        let (pushes, unapprovals) = load::review_round_events(state, &court.bots);
        let dims = pr_dims(court, pr, &kinds, &states, Some(&pr.actor), None, None);
        samples.push(row(
            pr.object_id.clone(),
            Some((pushes.len() + unapprovals.len()) as f64),
            Some(pr.created_ts),
            Some(closed),
            Some(closed),
            "completed",
            dims,
            PR_DIMS,
        ));
    }
    wrap("rounds", block(samples, true, None))
}

// --------------------------------------------------------------------------- //
// story_count
// --------------------------------------------------------------------------- //
/// analysis.query_facts.emit_story_count: one sample per story created in the
/// window (jira.cohort), a current-state count gated by the window.
fn emit_story_count(court: &Court, data: &JiraData, window: (i64, i64)) -> Json {
    if data.stories.is_empty() {
        return unavailable(
            "story_count",
            "no STORY objects in this store (Jira layer absent)",
        );
    }
    let mut samples: Vec<SampleRow> = Vec::new();
    for story in jira::cohort(data, window) {
        let start = match story.start() {
            Some(start) => start,
            None => continue,
        };
        let done = sprint::done_at(story);
        let open_story = story.state.as_deref() == Some("open") && done.is_none();
        let state = match &story.state {
            Some(state) if !state.is_empty() => state.clone(),
            _ => String::from(if open_story { "open" } else { "completed" }),
        };
        samples.push(row(
            story.key.clone(),
            Some(1.0),
            Some(start),
            done,
            Some(start),
            if open_story { "open" } else { "completed" },
            Dims {
                person: person_or_none(court, story.actor.as_deref()),
                person_kind: person_kind(court, story.actor.as_deref()),
                ticket: Some(story.key.clone()),
                state: Some(state),
                epic: story.epic_key.clone(),
                ..Dims::default()
            },
            STORY_COUNT_DIMS,
        ));
    }
    wrap("story_count", block(samples, true, None))
}

fn parse_iso(text: Option<&str>) -> Option<i64> {
    let text = text?.trim();
    if text.is_empty() {
        return None;
    }
    let normalised = text.replace('Z', "+00:00");
    if let Ok(parsed) = chrono::DateTime::parse_from_rfc3339(&normalised) {
        return Some(parsed.naive_utc().and_utc().timestamp_micros());
    }
    for format in ["%Y-%m-%dT%H:%M:%S%.f", "%Y-%m-%d %H:%M:%S%.f", "%Y-%m-%dT%H:%M:%S"] {
        if let Ok(parsed) = chrono::NaiveDateTime::parse_from_str(text, format) {
            return Some(parsed.and_utc().timestamp_micros());
        }
    }
    None
}
