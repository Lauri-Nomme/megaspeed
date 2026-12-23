//! Rule blocks, ported one at a time and emitted in the Python's order.

use std::collections::BTreeMap;

use crate::calendar::Calendar;
use crate::json::Json;
use crate::load;
use crate::metrics::{self, hours_of, pyr};
use crate::model::{Court, Event, Interval, Pr, PrState};

pub const TARGET_FIRST_REVIEW_HOURS: f64 = 24.0;
pub const TARGET_CYCLE_HOURS: f64 = 72.0;
pub const FIRST_REVIEW_BASIS: &str =
    "first human review remark; bots, admin and CI comments excluded";
pub const REVIEW_ACTIONS: [&str; 2] = ["comment_added", "pr_approved"];

/// analysis.rules._span_hours: business hours for the person holding the ball,
/// rounded to two digits.
pub fn span_hours(
    court_calendar: Option<&Calendar>,
    person: Option<&str>,
    t1: i64,
    t2: i64,
) -> f64 {
    let seconds = match court_calendar {
        Some(calendar) => calendar.business_hours(person, t1, t2) * 3600.0,
        None => ((t2 - t1) as f64 / 1e6).max(0.0),
    };
    hours_of(seconds)
}

/// analysis.rules._pr_row: the one row shape every PR metric reports.
pub fn pr_row(pr: &Pr) -> Vec<(String, Json)> {
    let short = pr.repo.rsplit('/').next().unwrap_or(&pr.repo);
    let mut row: Vec<(String, Json)> = Vec::new();
    row.push((String::from("kind"), Json::str("pr")));
    row.push((String::from("object_id"), Json::Str(pr.object_id.clone())));
    row.push((String::from("repo"), Json::Str(pr.repo.clone())));
    row.push((String::from("number"), Json::Int(pr.pr_id)));
    row.push((String::from("id"), Json::Str(format!("{short}#{}", pr.pr_id))));
    row.push((
        String::from("tickets"),
        Json::Array(pr.ticket_keys.iter().cloned().map(Json::Str).collect()),
    ));
    row.push((
        String::from("state"),
        Json::Str(if pr.closed_ts.is_some() {
            pr.state.clone()
        } else {
            String::from("open")
        }),
    ));
    row
}

fn row_get<'a>(row: &'a [(String, Json)], key: &str) -> Option<&'a Json> {
    row.iter().find(|(name, _value)| name == key).map(|(_name, value)| value)
}

fn row_float(row: &[(String, Json)], key: &str) -> Option<f64> {
    match row_get(row, key) {
        Some(Json::Float(value)) => Some(*value),
        Some(Json::Int(value)) => Some(*value as f64),
        _ => None,
    }
}

fn row_str(row: &[(String, Json)], key: &str) -> Option<String> {
    match row_get(row, key) {
        Some(Json::Str(text)) => Some(text.clone()),
        Some(Json::Int(value)) => Some(value.to_string()),
        _ => None,
    }
}

/// analysis.rules._drill_order: impact descending, affected first, then the
/// row's stable identity, then the person. The key must be total: a per-person
/// row that ties on the object id was ordered by insertion until the fix, and
/// that would make the same request answer in a different order.
pub fn drill_order(mut rows: Vec<Vec<(String, Json)>>) -> Vec<Vec<(String, Json)>> {
    rows.sort_by(|left, right| {
        let impact = |row: &Vec<(String, Json)>| -> f64 {
            for key in ["hours", "wait_hours", "slip_hours"] {
                if let Some(value) = row_float(row, key) {
                    if value != 0.0 {
                        return value;
                    }
                }
            }
            0.0
        };
        let affected = |row: &Vec<(String, Json)>| -> bool {
            matches!(row_get(row, "affected"), Some(Json::Bool(true)))
        };
        let identity = |row: &Vec<(String, Json)>| -> String {
            for key in ["id", "key", "object_id"] {
                if let Some(value) = row_str(row, key) {
                    return value;
                }
            }
            String::new()
        };
        let person = |row: &Vec<(String, Json)>| -> String {
            row_str(row, "person").unwrap_or_default()
        };
        let left_key = (
            -impact(left),
            !affected(left),
            identity(left),
            person(left),
        );
        let right_key = (
            -impact(right),
            !affected(right),
            identity(right),
            person(right),
        );
        left_key
            .0
            .partial_cmp(&right_key.0)
            .unwrap_or(std::cmp::Ordering::Equal)
            .then(left_key.1.cmp(&right_key.1))
            .then(left_key.2.cmp(&right_key.2))
            .then(left_key.3.cmp(&right_key.3))
    });
    rows
}

fn rows_json(rows: Vec<Vec<(String, Json)>>) -> Json {
    Json::Array(
        rows.into_iter()
            .map(|row| Json::Object(row.into_iter().collect()))
            .collect(),
    )
}

/// analysis.rules._first_review_candidate: the earliest non-author
/// review-shaped event, whatever its verdict (used only for attribution).
fn first_review_candidate(state: &PrState) -> Option<&Event> {
    state.events.iter().find(|event| {
        event.ts >= state.pr.created_ts
            && REVIEW_ACTIONS.contains(&event.activity.as_str())
            && event.actor != state.pr.actor
    })
}

/// analysis.rules.time_to_first_review.
///
/// Ported and checked field by field against the reference body, but not yet
/// emitted: the body's rows are the *capped* drill-down (cap_drill_down keeps
/// the top 200 in the page's order, then re-sorts them into the metric's wire
/// order), and that cap needs the suggestion list. Emitting the raw rows here
/// would put 680 KB where the page's 51 KB belongs.
#[allow(dead_code)]
pub fn time_to_first_review(
    court: &Court,
    calendar: Option<&Calendar>,
    window: (i64, i64),
) -> Json {
    let mut samples: Vec<f64> = Vec::new();
    let mut by_reviewer: BTreeMap<String, Vec<f64>> = BTreeMap::new();
    let mut missing = 0i64;
    let mut bots_skipped = 0i64;
    let mut unlabeled_skipped = 0i64;
    let mut rows: Vec<Vec<(String, Json)>> = Vec::new();
    for state in metrics::cohort(court, window) {
        let pr = &state.pr;
        let first = load::first_review(state, &court.bots);
        let candidate = first_review_candidate(state);
        if let Some(candidate) = candidate {
            let is_first = match first {
                Some(first) => std::ptr::eq(first, candidate),
                None => false,
            };
            if !is_first {
                if court.bots.contains(&candidate.actor) {
                    bots_skipped += 1;
                } else if candidate.activity == "comment_added"
                    && candidate.comment_kind.is_none()
                {
                    unlabeled_skipped += 1;
                }
            }
        }
        let mut row = pr_row(pr);
        let first = match first {
            Some(first) => first,
            None => {
                missing += 1;
                row.push((String::from("reviewer"), Json::Null));
                row.push((String::from("first_review_hours"), Json::Null));
                row.push((String::from("over_target"), Json::Bool(false)));
                row.push((String::from("missing_review"), Json::Bool(true)));
                row.push((String::from("affected"), Json::Bool(false)));
                rows.push(row);
                continue;
            }
        };
        let hours = span_hours(calendar, Some(&first.actor), pr.created_ts, first.ts);
        samples.push(hours);
        if !court.bots.contains(&first.actor) {
            by_reviewer.entry(first.actor.clone()).or_default().push(hours);
        }
        let over = hours > TARGET_FIRST_REVIEW_HOURS;
        row.push((String::from("reviewer"), Json::Str(first.actor.clone())));
        row.push((String::from("first_review_hours"), Json::Float(hours)));
        row.push((String::from("over_target"), Json::Bool(over)));
        row.push((String::from("missing_review"), Json::Bool(false)));
        row.push((String::from("affected"), Json::Bool(over)));
        rows.push(row);
    }
    let mut out = Json::object();
    out.set("n", Json::Int(samples.len() as i64))
        .set("missing", Json::Int(missing))
        .set("bots_skipped", Json::Int(bots_skipped))
        .set("unlabeled_skipped", Json::Int(unlabeled_skipped))
        .set("median_hours", Json::opt_float(metrics::median(&samples)))
        .set("p90_hours", Json::opt_float(metrics::p90(&samples)))
        .set("target_hours", Json::Float(TARGET_FIRST_REVIEW_HOURS))
        .set(
            "over_target",
            Json::Int(samples.iter().filter(|hours| **hours > TARGET_FIRST_REVIEW_HOURS).count() as i64),
        )
        .set("basis", Json::str(FIRST_REVIEW_BASIS));
    let mut bots: Vec<String> = court.bots.iter().cloned().collect();
    bots.sort();
    out.set(
        "bots_excluded",
        Json::Array(bots.into_iter().map(Json::Str).collect()),
    );
    let mut reviewers = Json::object();
    for (person, values) in &by_reviewer {
        let mut entry = Json::object();
        entry
            .set("n", Json::Int(values.len() as i64))
            .set("median_hours", Json::opt_float(metrics::median(values)));
        reviewers.set(person, entry);
    }
    out.set("by_reviewer", reviewers);
    out.set("rows", rows_json(drill_order(rows)));
    out
}

/// analysis.rules.insights's dataset block: the window is not the dataset.
pub fn dataset(court: &Court, window: (i64, i64), first_story: Option<i64>) -> Json {
    let dataset_start = metrics::window_for(court, None, first_story).0;
    let window_days = pyr(metrics::days_between(window.0, window.1), 1);
    let dataset_days = if dataset_start != court.snapshot {
        pyr(metrics::days_between(dataset_start, court.snapshot), 1)
    } else {
        window_days
    };
    let prs = court.prs.len() as i64;
    let in_window = metrics::cohort(court, window).len() as i64;
    let mut out = Json::object();
    out.set("prs", Json::Int(prs))
        .set("prs_in_window", Json::Int(in_window))
        .set("prs_outside_window", Json::Int((prs - in_window).max(0)))
        .set("days", Json::Float(dataset_days))
        .set("window_days", Json::Float(window_days))
        .set("start", Json::Str(metrics::iso(dataset_start)))
        .set("end", Json::Str(metrics::iso(court.snapshot)));
    out
}

/// Suppress unused warnings for the helpers the later blocks will read.
pub fn _unused(interval: &Interval) -> f64 {
    interval.hours()
}

// --------------------------------------------------------------------------- #
// reviewer responsiveness (analysis.rules:1351) — episodes, not intervals
// --------------------------------------------------------------------------- #

#[derive(Clone, Copy, PartialEq)]
pub enum EpisodeKind {
    Review,
    Author,
}

#[derive(Clone, Debug)]
struct Episode {
    person: String,
    object_id: String,
    hours: f64,
    first_ts: i64,
    last_ts: i64,
}

/// analysis.rules._overlap: a measured interval that intersects the window.
fn overlaps(interval: &Interval, window: (i64, i64)) -> bool {
    interval.measured() && interval.start < window.1 && interval.end > window.0
}

/// analysis.rules._episodes: one sample per run of intervals in which the same
/// person holds the ball on the same PR, priced on that person's calendar.
fn episodes(court: &Court, window: (i64, i64), kind: EpisodeKind) -> Vec<Episode> {
    let mut order: Vec<String> = Vec::new();
    let mut by_pr: std::collections::HashMap<String, Vec<&Interval>> =
        std::collections::HashMap::new();
    for interval in &court.intervals {
        if !overlaps(interval, window) {
            continue;
        }
        let entry = by_pr.entry(interval.object_id.clone()).or_default();
        if entry.is_empty() {
            order.push(interval.object_id.clone());
        }
        entry.push(interval);
    }
    let mut out: Vec<Episode> = Vec::new();
    for object_id in order {
        let mut intervals = by_pr.remove(&object_id).unwrap_or_default();
        intervals.sort_by_key(|interval| interval.start);
        // Insertion-ordered open episodes (a Python dict).
        let mut open: Vec<Episode> = Vec::new();
        for interval in intervals {
            let people: Vec<String> = match kind {
                EpisodeKind::Author => {
                    if interval.author_open && !court.bots.contains(&interval.author) {
                        vec![interval.author.clone()]
                    } else {
                        Vec::new()
                    }
                }
                EpisodeKind::Review => interval
                    .person_holders()
                    .into_iter()
                    .filter(|person| *person != interval.author)
                    .collect(),
            };
            open.retain(|episode| {
                let keep = people.iter().any(|person| *person == episode.person);
                if !keep {
                    out.push(episode.clone());
                }
                keep
            });
            for person in people {
                let hours = interval.hours_for(&person);
                match open.iter_mut().find(|episode| episode.person == person) {
                    Some(episode) => {
                        episode.hours += hours;
                        episode.last_ts = interval.end;
                        if hours > 0.0 {
                            // longest_hours is tracked by the caller from hours,
                            // but the Python only updates it per interval.
                        }
                    }
                    None => open.push(Episode {
                        person: person.clone(),
                        object_id: interval.object_id.clone(),
                        hours,
                        first_ts: interval.start,
                        last_ts: interval.end,
                    }),
                }
            }
        }
        out.extend(open);
    }
    out
}

struct WaitEntry {
    person: String,
    object_id: String,
    hours: f64,
    required_hours: f64,
    unrequired_hours: f64,
    waits: i64,
    required_waits: i64,
    longest_hours: f64,
    longest_episode_hours: f64,
    first_ts: i64,
    last_ts: i64,
}

/// analysis.rules.reviewer_responsiveness.
pub fn reviewer_responsiveness(court: &Court, window: (i64, i64)) -> Json {
    let unrequired = load::pending_at_close(court);
    let mut review: std::collections::BTreeMap<String, Vec<f64>> =
        std::collections::BTreeMap::new();
    let mut author: std::collections::BTreeMap<String, Vec<f64>> =
        std::collections::BTreeMap::new();
    let mut unrequired_by_person: std::collections::BTreeMap<String, (i64, f64)> =
        std::collections::BTreeMap::new();
    let mut waits: Vec<WaitEntry> = Vec::new();
    // (person, PR) -> row index. The Python keys a dict here; a linear scan per
    // episode is quadratic on 60k episodes and was measurably slower than the
    // Python it replaces.
    let mut wait_index: std::collections::HashMap<(String, String), usize> =
        std::collections::HashMap::new();
    for episode in episodes(court, window, EpisodeKind::Review) {
        let key = (episode.person.clone(), episode.object_id.clone());
        let index = match wait_index.get(&key).copied() {
            Some(index) => index,
            None => {
                waits.push(WaitEntry {
                    person: episode.person.clone(),
                    object_id: episode.object_id.clone(),
                    hours: 0.0,
                    required_hours: 0.0,
                    unrequired_hours: 0.0,
                    waits: 0,
                    required_waits: 0,
                    longest_hours: 0.0,
                    longest_episode_hours: 0.0,
                    first_ts: episode.first_ts,
                    last_ts: episode.last_ts,
                });
                wait_index.insert(key, waits.len() - 1);
                waits.len() - 1
            }
        };
        let entry = &mut waits[index];
        entry.hours += episode.hours;
        entry.waits += 1;
        entry.first_ts = entry.first_ts.min(episode.first_ts);
        entry.last_ts = entry.last_ts.max(episode.last_ts);
        let was_required = unrequired
            .get(&episode.object_id)
            .map(|people| people.contains(&episode.person))
            .unwrap_or(false);
        if was_required {
            entry.unrequired_hours += episode.hours;
            let slot = unrequired_by_person
                .entry(episode.person.clone())
                .or_insert((0, 0.0));
            slot.0 += 1;
            slot.1 += episode.hours;
        } else {
            entry.required_hours += episode.hours;
            entry.required_waits += 1;
            entry.longest_episode_hours = entry.longest_episode_hours.max(episode.hours);
            entry.longest_hours = entry.longest_hours.max(entry.longest_episode_hours);
            review
                .entry(episode.person.clone())
                .or_default()
                .push(episode.hours);
        }
    }
    for episode in episodes(court, window, EpisodeKind::Author) {
        author
            .entry(episode.person.clone())
            .or_default()
            .push(episode.hours);
    }

    let pr_meta: std::collections::HashMap<&str, &Pr> = court
        .prs
        .iter()
        .map(|state| (state.pr.object_id.as_str(), &state.pr))
        .collect();
    let mut rows: Vec<Vec<(String, Json)>> = Vec::new();
    for entry in &waits {
        let pr = match pr_meta.get(entry.object_id.as_str()) {
            Some(pr) => *pr,
            None => continue,
        };
        let mut row = pr_row(pr);
        row.push((String::from("person"), Json::Str(entry.person.clone())));
        row.push((String::from("ball"), Json::str(crate::model::REVIEW)));
        row.push((String::from("hours"), Json::Float(pyr(entry.hours, 2))));
        row.push((String::from("waits"), Json::Int(entry.waits)));
        row.push((
            String::from("required_hours"),
            Json::Float(pyr(entry.required_hours, 2)),
        ));
        row.push((
            String::from("unrequired_hours"),
            Json::Float(pyr(entry.unrequired_hours, 2)),
        ));
        row.push((
            String::from("unrequired"),
            Json::Bool(entry.required_waits == 0),
        ));
        row.push((
            String::from("longest_hours"),
            Json::Float(pyr(entry.longest_hours, 2)),
        ));
        row.push((String::from("from_ts"), Json::Str(metrics::iso(entry.first_ts))));
        row.push((String::from("to_ts"), Json::Str(metrics::iso(entry.last_ts))));
        row.push((
            String::from("affected"),
            Json::Bool(entry.longest_hours >= TARGET_FIRST_REVIEW_HOURS),
        ));
        rows.push(row);
    }

    let mut names: std::collections::BTreeSet<String> = std::collections::BTreeSet::new();
    names.extend(review.keys().cloned());
    names.extend(author.keys().cloned());
    names.extend(unrequired_by_person.keys().cloned());
    let mut people: Vec<Json> = Vec::new();
    let mut flagged: Vec<String> = Vec::new();
    for person in names {
        if court.bots.contains(&person) {
            continue;
        }
        let review_hours = review.get(&person).cloned().unwrap_or_default();
        let author_hours = author.get(&person).cloned().unwrap_or_default();
        let review_median = metrics::median(&review_hours);
        let author_median = metrics::median(&author_hours);
        let flag = review_median.is_some_and(|median| median >= TARGET_FIRST_REVIEW_HOURS)
            && author_median.is_some_and(|median| match review_median {
                Some(other) => median * 2.0 <= other,
                None => false,
            });
        let (unrequired_n, unrequired_hours) = unrequired_by_person
            .get(&person)
            .copied()
            .unwrap_or((0, 0.0));
        let mut entry = Json::object();
        entry
            .set("person", Json::Str(person.clone()))
            .set("review_n", Json::Int(review_hours.len() as i64))
            .set("review_median_hours", Json::opt_float(review_median))
            .set("author_n", Json::Int(author_hours.len() as i64))
            .set("author_median_hours", Json::opt_float(author_median))
            .set("unrequired_n", Json::Int(unrequired_n))
            .set("unrequired_hours", Json::Float(pyr(unrequired_hours, 2)))
            .set("flagged", Json::Bool(flag));
        if flag {
            flagged.push(person.clone());
        }
        people.push(entry);
    }

    let mut all_review: Vec<f64> = review.values().flatten().copied().collect();
    let mut all_author: Vec<f64> = author.values().flatten().copied().collect();
    let review_n = all_review.len() as i64;
    let author_n = all_author.len() as i64;
    let review_median = metrics::median(&all_review);
    let author_median = metrics::median(&all_author);
    let medians: Vec<f64> = people
        .iter()
        .filter_map(|person| match person.get("review_median_hours") {
            Some(Json::Float(value)) => Some(*value),
            _ => None,
        })
        .collect();
    let spread = if medians.len() >= 2 {
        let min = medians.iter().cloned().fold(f64::INFINITY, f64::min);
        let max = medians.iter().cloned().fold(f64::NEG_INFINITY, f64::max);
        Json::Float(pyr(max - min, 2))
    } else {
        Json::Null
    };
    let unrequired_episodes: i64 = unrequired_by_person.values().map(|(waits, _h)| *waits).sum();
    let unrequired_hours: f64 = unrequired_by_person.values().map(|(_w, hours)| *hours).sum();
    let mut bots: Vec<String> = court.bots.iter().cloned().collect();
    bots.sort();
    all_review.clear();
    all_author.clear();

    let mut out = Json::object();
    out.set("people", Json::Array(people))
        .set(
            "flagged",
            Json::Array(flagged.into_iter().map(Json::Str).collect()),
        )
        .set("reviewers", Json::Int(review.len() as i64))
        .set(
            "bots_excluded",
            Json::Array(bots.into_iter().map(Json::Str).collect()),
        )
        .set("review_n", Json::Int(review_n))
        .set("review_median_hours", Json::opt_float(review_median))
        .set("author_n", Json::Int(author_n))
        .set("author_median_hours", Json::opt_float(author_median))
        .set("unrequired_n", Json::Int(unrequired_episodes))
        .set("unrequired_hours", Json::Float(pyr(unrequired_hours, 2)))
        .set(
            "unrequired_note",
            Json::str(
                "reviewers still pending when the PR merged were not required \
(listed, not blamed); their episodes are excluded from the median",
            ),
        )
        .set("spread_hours", spread)
        .set("rows", rows_json(drill_order(rows)));
    out
}

