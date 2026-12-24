//! Rule blocks, ported one at a time and emitted in the Python's order.

use std::collections::BTreeMap;

use crate::calendar::Calendar;
use crate::json::*;
use crate::load;
use crate::metrics::{self, hours_of, pyr};
use crate::substrate::Substrate;
use crate::model::{Court, Event, Interval, Pr, PrState};
use crate::rowpipe;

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
    row.push((String::from("kind"), jstr("pr")));
    row.push((String::from("object_id"), Json::from(pr.object_id.clone())));
    row.push((String::from("repo"), Json::from(pr.repo.clone())));
    row.push((String::from("number"), Json::from(pr.pr_id)));
    row.push((String::from("id"), Json::from(format!("{short}#{}", pr.pr_id))));
    row.push((
        String::from("tickets"),
        Json::Array(pr.ticket_keys.iter().cloned().map(Json::from).collect()),
    ));
    row.push((
        String::from("state"),
        Json::from(if pr.closed_ts.is_some() {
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
    row_get(row, key).and_then(|value| value.as_f64())
}

fn row_str(row: &[(String, Json)], key: &str) -> Option<String> {
    match row_get(row, key) {
        Some(Json::String(text)) => Some(text.clone()),
        Some(Json::Number(number)) => Some(number.to_string()),
        _ => None,
    }
}

/// analysis.rules._drill_order: impact descending, affected first, then the
/// row's stable identity, then the person. The key must be total: a per-person
/// row that ties on the object id was ordered by insertion until the fix, and
/// that would make the same request answer in a different order.
pub fn drill_order(rows: Vec<Vec<(String, Json)>>) -> Vec<Vec<(String, Json)>> {
    // The key is computed once per row (a comparison used to rebuild the
    // identity string on every one of the n log n comparisons): 5,686 rows go
    // from 0.019 s to a few hundred microseconds on cycle_time.
    let mut keyed: Vec<((f64, bool, String, String), Vec<(String, Json)>)> = rows
        .into_iter()
        .map(|row| {
            let impact: f64 = {
                let mut found = 0.0;
                for key in ["hours", "wait_hours", "slip_hours"] {
                    if let Some(value) = row_float(&row, key) {
                        if value != 0.0 {
                            found = value;
                            break;
                        }
                    }
                }
                found
            };
            let affected = matches!(row_get(&row, "affected"), Some(Json::Bool(true)));
            let identity = {
                let mut found = String::new();
                for key in ["id", "key", "object_id"] {
                    if let Some(value) = row_str(&row, key) {
                        found = value;
                        break;
                    }
                }
                found
            };
            let person = row_str(&row, "person").unwrap_or_default();
            ((-impact, !affected, identity, person), row)
        })
        .collect();
    keyed.sort_by(|left, right| {
        left.0
            .0
            .partial_cmp(&right.0 .0)
            .unwrap_or(std::cmp::Ordering::Equal)
            .then(left.0 .1.cmp(&right.0 .1))
            .then(left.0 .2.cmp(&right.0 .2))
            .then(left.0 .3.cmp(&right.0 .3))
    });
    keyed.into_iter().map(|(_key, row)| row).collect()
}

pub fn rows_json(rows: Vec<Vec<(String, Json)>>) -> Json {
    Json::Array(
        rows.into_iter()
            .map(jobject_of)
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
                row.push((String::from("over_target"), Json::from(false)));
                row.push((String::from("missing_review"), Json::from(true)));
                row.push((String::from("affected"), Json::from(false)));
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
        row.push((String::from("reviewer"), Json::from(first.actor.clone())));
        row.push((String::from("first_review_hours"), Json::from(hours)));
        row.push((String::from("over_target"), Json::from(over)));
        row.push((String::from("missing_review"), Json::from(false)));
        row.push((String::from("affected"), Json::from(over)));
        rows.push(row);
    }
    let mut out = jobject();
    out.set("n", Json::from(samples.len() as i64))
        .set("missing", Json::from(missing))
        .set("bots_skipped", Json::from(bots_skipped))
        .set("unlabeled_skipped", Json::from(unlabeled_skipped))
        .set("median_hours", jopt_float(metrics::median(&samples)))
        .set("p90_hours", jopt_float(metrics::p90(&samples)))
        .set("target_hours", Json::from(TARGET_FIRST_REVIEW_HOURS))
        .set(
            "over_target",
            Json::from(samples.iter().filter(|hours| **hours > TARGET_FIRST_REVIEW_HOURS).count() as i64),
        )
        .set("basis", jstr(FIRST_REVIEW_BASIS));
    let mut bots: Vec<String> = court.bots.iter().cloned().collect();
    bots.sort();
    out.set(
        "bots_excluded",
        Json::Array(bots.into_iter().map(Json::from).collect()),
    );
    let mut reviewers = jobject();
    for (person, values) in &by_reviewer {
        let mut entry = jobject();
        entry
            .set("n", Json::from(values.len() as i64))
            .set("median_hours", jopt_float(metrics::median(values)));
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
    let mut out = jobject();
    out.set("prs", Json::from(prs))
        .set("prs_in_window", Json::from(in_window))
        .set("prs_outside_window", Json::from((prs - in_window).max(0)))
        .set("days", Json::from(dataset_days))
        .set("window_days", Json::from(window_days))
        .set("start", Json::from(metrics::iso(dataset_start)))
        .set("end", Json::from(metrics::iso(court.snapshot)));
    out
}

/// Suppress unused warnings for the helpers the later blocks will read.
pub fn _unused(interval: &Interval) -> f64 {
    interval.hours()
}
// --------------------------------------------------------------------------- #
// reviewer responsiveness (analysis.rules:1351): a fold over the substrate
// --------------------------------------------------------------------------- #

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

/// The episode fold and the per-person series the aggregate numbers need.
struct ReviewFold {
    review: BTreeMap<String, Vec<f64>>,
    author: BTreeMap<String, Vec<f64>>,
    unrequired_by_person: BTreeMap<String, (i64, f64)>,
    waits: Vec<WaitEntry>,
}

/// analysis.rules.reviewer_responsiveness, step 1: fold the review and author
/// episodes exactly as the reference does. The (person, PR) waits are the row
/// source; the per-person series are the medians' source.
fn fold_review(court: &Court, sub: &Substrate) -> ReviewFold {
    let unrequired = sub.pending_at_close(court);
    let mut review: BTreeMap<String, Vec<f64>> = BTreeMap::new();
    let mut author: BTreeMap<String, Vec<f64>> = BTreeMap::new();
    let mut unrequired_by_person: BTreeMap<String, (i64, f64)> = BTreeMap::new();
    let mut waits: Vec<WaitEntry> = Vec::new();
    let mut wait_index: std::collections::HashMap<(String, String), usize> =
        std::collections::HashMap::new();
    for episode in &sub.review_episodes {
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
        let unrequired_here = unrequired
            .get(&episode.object_id)
            .map(|people| people.contains(&episode.person))
            .unwrap_or(false);
        if unrequired_here {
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
    for episode in &sub.author_episodes {
        author
            .entry(episode.person.clone())
            .or_default()
            .push(episode.hours);
    }

    ReviewFold {
        review,
        author,
        unrequired_by_person,
        waits,
    }
}

/// The block's own numbers, everything except the drill rows.
fn review_block(court: &Court, fold: &ReviewFold) -> Json {
    let review = &fold.review;
    let author = &fold.author;
    let unrequired_by_person = &fold.unrequired_by_person;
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
        let flag = matches!(review_median, Some(median) if median >= TARGET_FIRST_REVIEW_HOURS)
            && matches!((author_median, review_median), (Some(a), Some(r)) if a * 2.0 <= r);
        let (unrequired_n, unrequired_hours) = unrequired_by_person
            .get(&person)
            .copied()
            .unwrap_or((0, 0.0));
        let mut entry = jobject();
        entry
            .set("person", Json::from(person.clone()))
            .set("review_n", Json::from(review_hours.len() as i64))
            .set("review_median_hours", jopt_float(review_median))
            .set("author_n", Json::from(author_hours.len() as i64))
            .set("author_median_hours", jopt_float(author_median))
            .set("unrequired_n", Json::from(unrequired_n))
            .set("unrequired_hours", Json::from(pyr(unrequired_hours, 2)))
            .set("flagged", Json::from(flag));
        if flag {
            flagged.push(person.clone());
        }
        people.push(entry);
    }

    let all_review: Vec<f64> = review.values().flatten().copied().collect();
    let all_author: Vec<f64> = author.values().flatten().copied().collect();
    let review_n = all_review.len() as i64;
    let author_n = all_author.len() as i64;
    let review_median = metrics::median(&all_review);
    let author_median = metrics::median(&all_author);
    let medians: Vec<f64> = people
        .iter()
        .filter_map(|person| person.get("review_median_hours").and_then(|value| value.as_f64()))
        .collect();
    let spread = if medians.len() >= 2 {
        let min = medians.iter().cloned().fold(f64::INFINITY, f64::min);
        let max = medians.iter().cloned().fold(f64::NEG_INFINITY, f64::max);
        Json::from(pyr(max - min, 2))
    } else {
        Json::Null
    };
    let unrequired_episodes: i64 = unrequired_by_person.values().map(|(waits, _h)| *waits).sum();
    let unrequired_hours: f64 =
        metrics::py_sum(unrequired_by_person.values().map(|(_w, hours)| *hours));
    let mut bots: Vec<String> = court.bots.iter().cloned().collect();
    bots.sort();

    let mut out = jobject();
    out.set("people", Json::Array(people))
        .set("flagged", Json::Array(flagged.into_iter().map(Json::from).collect()))
        .set("reviewers", Json::from(review.len() as i64))
        .set("bots_excluded", Json::Array(bots.into_iter().map(Json::from).collect()))
        .set("review_n", Json::from(review_n))
        .set("review_median_hours", jopt_float(review_median))
        .set("author_n", Json::from(author_n))
        .set("author_median_hours", jopt_float(author_median))
        .set("unrequired_n", Json::from(unrequired_episodes))
        .set("unrequired_hours", Json::from(pyr(unrequired_hours, 2)))
        .set(
            "unrequired_note",
            jstr(
                "reviewers still pending when the PR merged were not required \
(listed, not blamed); their episodes are excluded from the median",
            ),
        )
        .set("spread_hours", spread);
    out
}

/// The value pass: every row, drill-ordered. Kept as the `--block` oracle while
/// the streaming producer below is the body's path (docs/row-pipeline.md).
pub fn reviewer_responsiveness(court: &Court, sub: &Substrate) -> Json {
    let fold = fold_review(court, sub);
    let mut out = review_block(court, &fold);
    out.set("rows", review_rows(sub, &fold));
    out
}

fn review_rows(sub: &Substrate, fold: &ReviewFold) -> Json {
    let pr_meta = &sub.pr_meta;
    let waits = &fold.waits;
    let mut rows: Vec<Vec<(String, Json)>> = Vec::new();
    for entry in waits {
        let pr = match pr_meta.get(entry.object_id.as_str()) {
            Some(pr) => *pr,
            None => continue,
        };
        let mut row = pr_row(pr);
        row.push((String::from("person"), Json::from(entry.person.clone())));
        row.push((String::from("ball"), jstr(crate::model::REVIEW)));
        row.push((String::from("hours"), Json::from(pyr(entry.hours, 2))));
        row.push((String::from("waits"), Json::from(entry.waits)));
        row.push((String::from("required_hours"), Json::from(pyr(entry.required_hours, 2))));
        row.push((
            String::from("unrequired_hours"),
            Json::from(pyr(entry.unrequired_hours, 2)),
        ));
        row.push((String::from("unrequired"), Json::from(entry.required_waits == 0)));
        row.push((String::from("longest_hours"), Json::from(pyr(entry.longest_hours, 2))));
        row.push((String::from("from_ts"), Json::from(metrics::iso(entry.first_ts))));
        row.push((String::from("to_ts"), Json::from(metrics::iso(entry.last_ts))));
        row.push((
            String::from("affected"),
            Json::from(entry.longest_hours >= TARGET_FIRST_REVIEW_HOURS),
        ));
        rows.push(row);
    }

    rows_json(drill_order(rows))
}

/// The push producer: the same fold and the same block numbers, but the rows
/// are typed items fed into the sinks instead of collected. Only the retained
/// prefixes are ever materialised.
pub fn reviewer_responsiveness_streamed(
    court: &Court,
    sub: &Substrate,
    cap: usize,
) -> (Json, rowpipe::RowSet) {
    let fold = fold_review(court, sub);
    let out = review_block(court, &fold);
    let mut rows = rowpipe::RowSet::new(cap);
    for (seq, entry) in fold.waits.iter().enumerate() {
        let pr = match sub.pr_meta.get(entry.object_id.as_str()) {
            Some(pr) => *pr,
            None => continue,
        };
        let short = pr.repo.rsplit('/').next().unwrap_or(&pr.repo);
        let id = format!("{short}#{}", pr.pr_id);
        let hours = pyr(entry.hours, 2);
        let affected = entry.longest_hours >= TARGET_FIRST_REVIEW_HOURS;
        let item = rowpipe::Item {
            render: rowpipe::RenderKey {
                affected,
                impact: hours,
            },
            drill: rowpipe::DrillKey {
                hours,
                affected,
                id: &id,
                person: &entry.person,
                seq: seq as u64,
            },
            scope: rowpipe::Scope::Person(&entry.person),
            body: rowpipe::ItemBody::Review(rowpipe::ReviewBody {
                pr,
                waits: entry.waits,
                required_hours: pyr(entry.required_hours, 2),
                unrequired_hours: pyr(entry.unrequired_hours, 2),
                unrequired: entry.required_waits == 0,
                longest_hours: pyr(entry.longest_hours, 2),
                first_ts: entry.first_ts,
                last_ts: entry.last_ts,
            }),
        };
        rows.feed(&item);
    }
    (out, rows)
}

// --------------------------------------------------------------------------- #
// flow efficiency (analysis.rules:983): a fold over the substrate
// --------------------------------------------------------------------------- #

pub const TOUCH_HOURS: f64 = 0.5;
pub const TARGET_FLOW_EFFICIENCY: f64 = 0.25;
pub const CRITICAL_FLOW_EFFICIENCY: f64 = 0.10;
const ACTIVE_PHASES: [&str; 2] = ["active", "rebasing"];
const TOUCH_ACTIVITIES: [&str; 8] = [
    "comment_added", "pr_approved", "pr_needs_work", "pr_unapproved",
    "pr_pushed", "rebased", "question_raised", "question_answered",
];

/// analysis.rules._within: a stamp inside one of the spans (inclusive).
fn within(stamp: i64, spans: &[(i64, i64)]) -> bool {
    spans
        .iter()
        .any(|(start, end)| *start <= stamp && stamp <= *end)
}

pub fn flow_efficiency(
    court: &Court,
    sub: &Substrate,
    calendar: Option<&Calendar>,
    window: (i64, i64),
) -> Json {
    let states = metrics::cohort(court, window);
    let mut rows: Vec<Json> = Vec::new();
    let mut efficiencies: Vec<f64> = Vec::new();
    let mut measured: Vec<f64> = Vec::new();
    let mut elapsed_all: Vec<f64> = Vec::new();
    let mut active_all: Vec<f64> = Vec::new();
    let mut waiting_all: Vec<f64> = Vec::new();
    let mut elapsed_total = 0.0;
    let mut active_total = 0.0;
    let mut touch_total = 0.0;
    let mut working_total = 0.0;
    let mut waiting_total_acc = 0.0;
    let mut rework_total = 0.0;
    let mut waiting_by_phase: BTreeMap<String, f64> = BTreeMap::new();
    let mut touches_total = 0i64;
    let mut credited_total = 0i64;
    let mut clamped = 0i64;
    let mut active_intervals = 0i64;

    for state in &states {
        let pr = &state.pr;
        let empty: Vec<&Interval> = Vec::new();
        let intervals = sub.by_pr.get(pr.object_id.as_str()).unwrap_or(&empty);
        let mut elapsed: f64 =
            metrics::py_sum(intervals.iter().map(|interval| interval.hours()));
        if intervals.is_empty() {
            elapsed = span_hours(
                calendar,
                None,
                pr.created_ts,
                pr.closed_ts.unwrap_or(court.snapshot),
            );
        }
        let mut active = 0.0;
        let mut rework = 0.0;
        let mut spans: Vec<(i64, i64)> = Vec::new();
        for interval in intervals {
            let hours = interval.hours();
            if ACTIVE_PHASES.contains(&interval.phase.as_str()) {
                active += hours;
                active_intervals += 1;
                spans.push((interval.start, interval.end));
                if interval.phase == "rebasing" {
                    rework += hours;
                }
            } else {
                *waiting_by_phase.entry(interval.phase.clone()).or_insert(0.0) += hours;
            }
        }
        let touches: Vec<&Event> = state
            .events
            .iter()
            .filter(|event| TOUCH_ACTIVITIES.contains(&event.activity.as_str()))
            .filter(|event| event.ts >= pr.created_ts)
            .collect();
        let credited: Vec<&&Event> = touches
            .iter()
            .filter(|event| !within(event.ts, &spans))
            .collect();
        let touch_hours = credited.len() as f64 * TOUCH_HOURS;
        let mut working = active + touch_hours;
        if working > elapsed {
            working = elapsed;
            clamped += 1;
        }
        let waiting = (elapsed - active).max(0.0);
        let efficiency = if elapsed > 0.0 {
            Some(pyr(working / elapsed, 4))
        } else {
            None
        };
        elapsed_total += elapsed;
        active_total += active;
        touch_total += touch_hours;
        working_total += working;
        waiting_total_acc += waiting;
        rework_total += rework;
        touches_total += touches.len() as i64;
        credited_total += credited.len() as i64;
        if elapsed > 0.0 && efficiency.is_some() {
            efficiencies.push(efficiency.unwrap());
            measured.push(pyr(active / elapsed, 4));
            elapsed_all.push(elapsed);
            active_all.push(active);
            waiting_all.push(waiting);
        }
        let short = pr.repo.rsplit('/').next().unwrap_or(&pr.repo);
        let mut row = jobject();
        row.set("kind", jstr("pr"))
            .set("object_id", Json::from(pr.object_id.clone()))
            .set("id", Json::from(format!("{short}#{}", pr.pr_id)))
            .set("repo", Json::from(pr.repo.clone()))
            .set("number", Json::from(pr.pr_id))
            .set(
                "tickets",
                Json::Array(pr.ticket_keys.iter().cloned().map(Json::from).collect()),
            )
            .set("author", Json::from(pr.actor.clone()))
            .set(
                "state",
                Json::from(if pr.closed_ts.is_some() {
                    pr.state.clone()
                } else {
                    String::from("open")
                }),
            )
            .set("elapsed_hours", Json::from(pyr(elapsed, 2)))
            .set("active_hours", Json::from(pyr(active, 2)))
            .set("rework_hours", Json::from(pyr(rework, 2)))
            .set("touch_hours", Json::from(pyr(touch_hours, 2)))
            .set("working_hours", Json::from(pyr(working, 2)))
            .set("waiting_hours", Json::from(pyr(waiting, 2)))
            .set("efficiency", jopt_float(efficiency))
            .set(
                "measured_efficiency",
                jopt_float(if elapsed > 0.0 {
                    Some(pyr(active / elapsed, 4))
                } else {
                    None
                }),
            )
            .set("touches", Json::from(touches.len() as i64))
            .set("credited_touches", Json::from(credited.len() as i64))
            .set("commits", Json::from(state.commits.len() as i64))
            .set(
                "affected",
                Json::from(elapsed > 0.0 && waiting > elapsed * (1.0 - TARGET_FLOW_EFFICIENCY)),
            );
        rows.push(row);
    }

    // The Python sorts by (efficiency or 2.0, object_id); a None sorts as 2.0.
    rows.sort_by(|left, right| {
        let key = |row: &Json| -> (f64, String) {
            let efficiency = row
                .get("efficiency")
                .and_then(|value| value.as_f64())
                .unwrap_or(2.0);
            let object_id = match row.get("object_id") {
                Some(Json::String(text)) => text.clone(),
                _ => String::new(),
            };
            (efficiency, object_id)
        };
        key(left)
            .0
            .partial_cmp(&key(right).0)
            .unwrap_or(std::cmp::Ordering::Equal)
            .then(key(left).1.cmp(&key(right).1))
    });

    let aggregate = if elapsed_total > 0.0 {
        Some(pyr(working_total / elapsed_total, 4))
    } else {
        None
    };
    let mut by_state: BTreeMap<String, Vec<f64>> = BTreeMap::new();
    for row in &rows {
        if let Some(value) = row.get("efficiency").and_then(|value| value.as_f64()) {
            if let Some(Json::String(state)) = row.get("state") {
                by_state.entry(state.clone()).or_default().push(value);
            }
        }
    }
    let waiting_total: f64 = metrics::py_sum(waiting_by_phase.values().copied());

    let mut out = jobject();
    out.set("available", Json::from(active_intervals > 0))
        .set("n", Json::from(efficiencies.len() as i64))
        .set(
            "median_efficiency",
            jopt_float(metrics::median_digits(&efficiencies, 4)),
        )
        .set(
            "mean_efficiency",
            jopt_float(if efficiencies.is_empty() {
                None
            } else {
                Some(pyr(
                    metrics::py_sum(efficiencies.iter().copied()) / efficiencies.len() as f64,
                    4,
                ))
            }),
        )
        .set(
            "p10_efficiency",
            jopt_float(metrics::percentile_digits(&efficiencies, 0.1, 4)),
        )
        .set(
            "p90_efficiency",
            jopt_float(metrics::percentile_digits(&efficiencies, 0.9, 4)),
        )
        .set("aggregate_efficiency", jopt_float(aggregate))
        .set(
            "measured_median_efficiency",
            jopt_float(metrics::median_digits(&measured, 4)),
        )
        .set("elapsed_hours", Json::from(pyr(elapsed_total, 1)))
        .set("active_hours", Json::from(pyr(active_total, 1)))
        .set("rework_hours", Json::from(pyr(rework_total, 1)))
        .set("touch_hours", Json::from(pyr(touch_total, 1)))
        .set("working_hours", Json::from(pyr(working_total, 1)))
        .set("waiting_hours", Json::from(pyr(waiting_total_acc, 1)))
        .set(
            "median_elapsed_hours",
            jopt_float(metrics::median(&elapsed_all)),
        )
        .set(
            "median_active_hours",
            jopt_float(metrics::median(&active_all)),
        )
        .set(
            "median_waiting_hours",
            jopt_float(metrics::median(&waiting_all)),
        )
        .set("touches", Json::from(touches_total))
        .set("credited_touches", Json::from(credited_total))
        .set("touch_hours_per_touch", Json::from(TOUCH_HOURS));
    let mut breakdown = jobject();
    for phase in ["review", "ci", "waiting", "unobserved", "closed"] {
        let hours = waiting_by_phase.get(phase).copied().unwrap_or(0.0);
        let mut entry = jobject();
        entry.set("hours", Json::from(pyr(hours, 1))).set(
            "share",
            Json::from(if waiting_total > 0.0 {
                pyr(hours / waiting_total, 2)
            } else {
                0.0
            }),
        );
        breakdown.set(phase, entry);
    }
    out.set("waiting_breakdown", breakdown);
    let mut by_state_json = jobject();
    for (state_name, values) in &by_state {
        let mut entry = jobject();
        entry
            .set("n", Json::from(values.len() as i64))
            .set(
                "median_efficiency",
                jopt_float(metrics::median_digits(values, 4)),
            );
        by_state_json.set(state_name, entry);
    }
    out.set("by_state", by_state_json)
        .set("clamped", Json::from(clamped))
        .set("target_efficiency", Json::from(TARGET_FLOW_EFFICIENCY))
        .set("critical_efficiency", Json::from(CRITICAL_FLOW_EFFICIENCY))
        .set(
            "heuristic",
            jstr(format!(
                "active = intervals where the ball-holder left evidence of work \
(commits, a push, a rebase, an author reply) plus {TOUCH_HOURS} h per activity touch \
(comment/approval/needs-work) that ends a queue wait; everything else — review, CI, an \
idle author, the unobserved tail — is waiting"
            )),
        )
        .set(
            "elapsed_basis",
            jstr(
                "sum of the PR's measured intervals, in business hours when a calendar is attached",
            ),
        )
        .set(
            "accounting",
            jstr(
                "working = active + touch; waiting is the measured queue time, so working + \
waiting = elapsed + touch_hours — a touch credit is attention spent inside time that is \
otherwise waiting, so it is added to active without being removed from the queue it interrupted",
            ),
        )
        .set("prs", Json::Array(rows));
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::model::{Interval, PrState};
    use crate::substrate::Substrate;

    fn interval(
        object_id: &str,
        person: &str,
        phase: &str,
        start: i64,
        end: i64,
        hours: f64,
    ) -> Interval {
        Interval {
            object_id: object_id.to_string(),
            repo: String::from("demo/widget"),
            number: 1,
            tickets: vec![String::from("DEMO-1")],
            author: String::from("AaAa"),
            start,
            end,
            phase: phase.to_string(),
            ball: String::from("review"),
            ball_person: Some(person.to_string()),
            by: String::from("AaAa"),
            kind: String::from("pr_opened"),
            evidence: Some(String::from("review")),
            commits: 0,
            open: false,
            ball_people: vec![person.to_string()],
            roster: vec![person.to_string()],
            pending_all: vec![person.to_string()],
            approved: Vec::new(),
            author_open: false,
            ready: false,
            ci: false,
            business_seconds: Some(hours * 3600.0),
            holder_hours: [(person.to_string(), hours)].into_iter().collect(),
            abandoned: false,
            activity: String::from("pr_opened"),
        }
    }

    fn court_with(intervals: Vec<Interval>, pr_count: i64) -> Court {
        let mut prs: Vec<PrState> = Vec::new();
        for index in 0..pr_count {
            let object_id = format!("PR:demo/widget#{}", index + 1);
            let own: Vec<Interval> = intervals
                .iter()
                .filter(|interval| interval.object_id == object_id)
                .cloned()
                .collect();
            prs.push(PrState {
                pr: Pr {
                    object_id,
                    repo: String::from("demo/widget"),
                    pr_id: index + 1,
                    ticket_keys: vec![String::from("DEMO-1")],
                    actor: String::from("AaAa"),
                    state: String::from("merged"),
                    created_ts: 0,
                    closed_ts: Some(1000),
                    source_ref: None,
                    target_ref: None,
                    lines_added: None,
                    lines_removed: None,
                },
                events: Vec::new(),
                commits: Vec::new(),
                intervals: own,
                bots: std::collections::HashSet::new(),
            });
        }
        Court {
            intervals,
            prs,
            snapshot: 2_000_000_000,
            sentinels: Default::default(),
            bots: Default::default(),
            sentinel_after_peers: true,
        }
    }

    /// A two-interval PR: 2 h active, 6 h review 4 h waiting. The block must
    /// report the measured split, not the wall clock of the PR.
    #[test]
    fn flow_efficiency_splits_active_from_waiting() {
        let court = court_with(
            vec![
                interval("PR:demo/widget#1", "BbBb", "review", 0, 1000, 6.0),
                interval("PR:demo/widget#1", "AaAa", "active", 1000, 2000, 2.0),
                interval("PR:demo/widget#1", "AaAa", "waiting", 2000, 3000, 4.0),
            ],
            1,
        );
        let sub = Substrate::build(&court, (0, 4000), None);
        let window = (0, 4000);
        let block = flow_efficiency(&court, &sub, None, window);
        assert_eq!(block.get("n"), Some(&Json::from(1)));
        assert_eq!(block.get("elapsed_hours"), Some(&Json::from(12.0)));
        assert_eq!(block.get("active_hours"), Some(&Json::from(2.0)));
        assert_eq!(block.get("waiting_hours"), Some(&Json::from(10.0)));
        let prs = match block.get("prs") {
            Some(Json::Array(rows)) => rows,
            _ => panic!("prs must be an array"),
        };
        assert_eq!(prs.len(), 1);
        let row = &prs[0];
        assert_eq!(row.get("elapsed_hours"), Some(&Json::from(12.0)));
        assert_eq!(row.get("active_hours"), Some(&Json::from(2.0)));
        assert_eq!(row.get("efficiency"), Some(&Json::from(0.1667)));
        assert_eq!(row.get("affected"), Some(&Json::from(true)));
    }

    /// One episode per (person, PR) run, not one per interval: two consecutive
    /// intervals with the same holder are a single wait.
    #[test]
    fn episodes_join_consecutive_intervals_for_one_holder() {
        let court = court_with(
            vec![
                interval("PR:demo/widget#1", "BbBb", "review", 0, 1000, 6.0),
                interval("PR:demo/widget#1", "BbBb", "review", 1000, 2000, 6.0),
            ],
            1,
        );
        let sub = Substrate::build(&court, (0, 4000), None);
        assert_eq!(sub.review_episodes.len(), 1);
        assert_eq!(sub.review_episodes[0].person, "BbBb");
        assert_eq!(sub.review_episodes[0].hours, 12.0);
        assert_eq!(sub.review_episodes[0].first_ts, 0);
        assert_eq!(sub.review_episodes[0].last_ts, 2000);
    }

    /// The drill order is total: impact desc, affected first, identity, person.
    #[test]
    fn drill_order_is_total() {
        let row = |person: &str, hours: f64, affected: bool| -> Vec<(String, Json)> {
            vec![
                (String::from("id"), jstr("widget#1")),
                (String::from("person"), jstr(person)),
                (String::from("hours"), Json::from(hours)),
                (String::from("affected"), Json::from(affected)),
            ]
        };
        let ordered = drill_order(vec![
            row("CcCc", 1.0, true),
            row("BbBb", 1.0, true),
            row("AaAa", 2.0, false),
        ]);
        let people: Vec<String> = ordered
            .iter()
            .map(|entry| match entry.iter().find(|(key, _)| key == "person") {
                Some((_, Json::String(person))) => person.clone(),
                _ => String::new(),
            })
            .collect();
        // 2 h beats 1 h; the two 1 h rows tie on everything but the person.
        assert_eq!(people, vec!["AaAa", "BbBb", "CcCc"]);
    }

    /// dataset: the window is not the dataset.
    #[test]
    fn dataset_reports_the_first_observation_floor() {
        let court = court_with(vec![], 2);
        let block = dataset(&court, (1000, 2000), None);
        assert_eq!(block.get("prs"), Some(&Json::from(2)));
        assert_eq!(block.get("window_days"), Some(&Json::from(0.0)));
    }
}
