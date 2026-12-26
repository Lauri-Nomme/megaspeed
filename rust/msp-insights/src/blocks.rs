//! Rule blocks, ported one at a time and emitted in the Python's order.

use std::collections::{BTreeMap, HashSet};

use crate::calendar::Calendar;
use crate::json::*;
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

/// One PR's first-review row source.
struct TfrSource<'a> {
    pr: &'a Pr,
    reviewer: Option<&'a str>,
    hours: Option<f64>,
    over: bool,
    missing: bool,
}

pub(crate) struct Tfr<'a> {
    samples: Vec<f64>,
    by_reviewer: BTreeMap<String, Vec<f64>>,
    missing: i64,
    bots_skipped: i64,
    unlabeled_skipped: i64,
    sources: Vec<TfrSource<'a>>,
}

impl<'a> Tfr<'a> {
    pub(crate) fn new() -> Tfr<'a> {
        Tfr {
            samples: Vec::new(),
            by_reviewer: BTreeMap::new(),
            missing: 0,
            bots_skipped: 0,
            unlabeled_skipped: 0,
            sources: Vec::new(),
        }
    }

    /// One cohort PR, fed by the shared event scan in `prpass`: `first` and
    /// `candidate` are the two earliest matching events, in the same order the
    /// two separate `find`s would have returned them.
    pub(crate) fn feed(
        &mut self,
        state: &'a PrState,
        bots: &HashSet<String>,
        calendar: Option<&Calendar>,
        first: Option<&'a Event>,
        candidate: Option<&'a Event>,
    ) {
        let pr = &state.pr;
        if let Some(candidate) = candidate {
            let is_first = match first {
                Some(first) => std::ptr::eq(first, candidate),
                None => false,
            };
            if !is_first {
                if bots.contains(candidate.actor) {
                    self.bots_skipped += 1;
                } else if candidate.activity == "comment_added"
                    && candidate.comment_kind.is_none()
                {
                    self.unlabeled_skipped += 1;
                }
            }
        }
        let first = match first {
            Some(first) => first,
            None => {
                self.missing += 1;
                self.sources.push(TfrSource {
                    pr,
                    reviewer: None,
                    hours: None,
                    over: false,
                    missing: true,
                });
                return;
            }
        };
        let hours = span_hours(calendar, Some(&first.actor), pr.created_ts, first.ts);
        self.samples.push(hours);
        if !bots.contains(first.actor) {
            self.by_reviewer
                .entry(first.actor.to_string())
                .or_default()
                .push(hours);
        }
        let over = hours > TARGET_FIRST_REVIEW_HOURS;
        self.sources.push(TfrSource {
            pr,
            reviewer: Some(&first.actor),
            hours: Some(hours),
            over,
            missing: false,
        });
    }
}

/// analysis.rules.time_to_first_review: the cohort pass and its aggregates.
fn fold_time_to_first_review<'a>(
    court: &'a Court,
    calendar: Option<&Calendar>,
    window: (i64, i64),
) -> Tfr<'a> {
    let mut fold = Tfr::new();
    for state in metrics::cohort(court, window) {
        let scan = crate::prpass::scan_events(state, &court.bots, &[]);
        fold.feed(state, &court.bots, calendar, scan.first, scan.candidate);
    }
    fold
}

/// The block's own numbers, everything except the drill rows.
fn tfr_block(court: &Court, fold: &Tfr<'_>) -> Json {
    let samples = &fold.samples;
    let mut out = jobject();
    out.set("n", Json::from(samples.len() as i64))
        .set("missing", Json::from(fold.missing))
        .set("bots_skipped", Json::from(fold.bots_skipped))
        .set("unlabeled_skipped", Json::from(fold.unlabeled_skipped))
        .set("median_hours", jopt_float(metrics::median(samples)))
        .set("p90_hours", jopt_float(metrics::p90(samples)))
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
    for (person, values) in &fold.by_reviewer {
        let mut entry = jobject();
        entry
            .set("n", Json::from(values.len() as i64))
            .set("median_hours", jopt_float(metrics::median(values)));
        reviewers.set(person, entry);
    }
    out.set("by_reviewer", reviewers);
    out
}

/// The value pass's rows, drill-ordered.
fn tfr_rows(fold: &Tfr<'_>) -> Json {
    let mut rows: Vec<Vec<(String, Json)>> = Vec::new();
    for source in &fold.sources {
        let mut row = pr_row(source.pr);
        row.push((
            String::from("reviewer"),
            match source.reviewer {
                Some(reviewer) => Json::from(reviewer.to_string()),
                None => Json::Null,
            },
        ));
        row.push((
            String::from("first_review_hours"),
            match source.hours {
                Some(hours) => Json::from(hours),
                None => Json::Null,
            },
        ));
        row.push((String::from("over_target"), Json::from(source.over)));
        row.push((
            String::from("missing_review"),
            Json::from(source.missing),
        ));
        row.push((String::from("affected"), Json::from(source.over)));
        rows.push(row);
    }
    rows_json(drill_order(rows))
}

pub fn time_to_first_review(
    court: &Court,
    calendar: Option<&Calendar>,
    window: (i64, i64),
) -> Json {
    let fold = fold_time_to_first_review(court, calendar, window);
    let mut out = tfr_block(court, &fold);
    out.set("rows", tfr_rows(&fold));
    out
}

/// The push producer: the same fold and numbers, one typed PR item per row.

pub(crate) fn time_to_first_review_emit(
    court: &Court,
    fold: Tfr<'_>,
    cap: usize,
) -> (Json, rowpipe::RowSet) {
    let out = tfr_block(court, &fold);
    let mut rows = rowpipe::RowSet::new(cap);
    let mut fields: Vec<(rowpipe::FieldId, rowpipe::Scalar<'_>)> = Vec::with_capacity(4);
    for (seq, source) in fold.sources.iter().enumerate() {
        let id = rowpipe::pr_label(source.pr);
        fields.clear();
        fields.push((
            rowpipe::FieldId::Reviewer,
            match source.reviewer {
                Some(reviewer) => rowpipe::Scalar::Str(reviewer),
                None => rowpipe::Scalar::Null,
            },
        ));
        fields.push((
            rowpipe::FieldId::FirstReviewHours,
            match source.hours {
                Some(hours) => rowpipe::Scalar::F64(hours),
                None => rowpipe::Scalar::Null,
            },
        ));
        fields.push((
            rowpipe::FieldId::OverTarget,
            rowpipe::Scalar::Bool(source.over),
        ));
        fields.push((
            rowpipe::FieldId::MissingReview,
            rowpipe::Scalar::Bool(source.missing),
        ));
        rowpipe::feed_pr(
            &mut rows,
            source.pr,
            &id,
            0.0,
            source.hours.unwrap_or(0.0),
            source.over,
            rowpipe::Order::Drill,
            0.0,
            &fields,
            seq as u64,
        );
    }
    (out, rows)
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
            order: rowpipe::Order::Drill,
            rank: 0.0,
            wire: &[],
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
pub(crate) const ACTIVE_PHASES: [&str; 2] = ["active", "rebasing"];
pub(crate) const TOUCH_ACTIVITIES: [&str; 8] = [
    "comment_added", "pr_approved", "pr_needs_work", "pr_unapproved",
    "pr_pushed", "rebased", "question_raised", "question_answered",
];

/// A touch-shaped event on or after the PR opened.
pub(crate) fn is_touch(event: &Event, created: i64) -> bool {
    TOUCH_ACTIVITIES.contains(&event.activity) && event.ts >= created
}

/// analysis.rules._within: a stamp inside one of the spans (inclusive).
///
/// The spans handed in are the pairwise disjoint union of the PR's active
/// intervals, in start order (`flow_pr`), so the last span that starts at or
/// before the stamp decides it: membership there is membership anywhere.
pub(crate) fn within(stamp: i64, spans: &[(i64, i64)]) -> bool {
    let index = spans.partition_point(|(start, _end)| *start <= stamp);
    index > 0 && stamp <= spans[index - 1].1
}

/// One PR's flow-efficiency row source.
struct FlowSource<'a> {
    pr: &'a Pr,
    elapsed: f64,
    active: f64,
    rework: f64,
    touch_hours: f64,
    working: f64,
    waiting: f64,
    efficiency: Option<f64>,
    measured: Option<f64>,
    touches: i64,
    credited: i64,
    commits: i64,
    affected: bool,
}

pub(crate) struct Flow<'a> {
    active_intervals: i64,
    efficiencies: Vec<f64>,
    measured: Vec<f64>,
    elapsed_total: f64,
    active_total: f64,
    rework_total: f64,
    touch_total: f64,
    working_total: f64,
    waiting_total: f64,
    elapsed_all: Vec<f64>,
    active_all: Vec<f64>,
    waiting_all: Vec<f64>,
    waiting_by_phase: BTreeMap<String, f64>,
    by_state: BTreeMap<String, Vec<f64>>,
    touches_total: i64,
    credited_total: i64,
    clamped: i64,
    sources: Vec<FlowSource<'a>>,
}

/// One PR's interval side of the flow fold, plus the active spans the touch
/// scan needs. The spans are merged into disjoint ranges, in start order.
pub(crate) struct FlowPr<'a> {
    pr: &'a Pr,
    elapsed: f64,
    active: f64,
    rework: f64,
    active_intervals: i64,
    waiting: Vec<(&'static str, f64)>,
    pub(crate) spans: Vec<(i64, i64)>,
    pub(crate) touches: i64,
    pub(crate) credited: i64,
    commits: i64,
}

pub(crate) fn flow_pr<'a>(
    state: &'a PrState,
    sub: &Substrate,
    calendar: Option<&Calendar>,
    court: &Court,
) -> FlowPr<'a> {
    let pr = &state.pr;
    let empty: Vec<&Interval> = Vec::new();
    let intervals = sub.by_pr.get(pr.object_id.as_str()).unwrap_or(&empty);
    let mut elapsed: f64 = metrics::py_sum(intervals.iter().map(|interval| interval.hours()));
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
    let mut active_intervals = 0i64;
    let mut waiting: Vec<(&'static str, f64)> = Vec::new();
    let mut spans: Vec<(i64, i64)> = Vec::new();
    for interval in intervals {
        let hours = interval.hours();
        if ACTIVE_PHASES.contains(&interval.phase) {
            active += hours;
            active_intervals += 1;
            // The intervals arrive in start order; fold overlapping active
            // intervals into one disjoint span (membership is the union).
            match spans.last_mut() {
                Some(last) if interval.start <= last.1 => {
                    if interval.end > last.1 {
                        last.1 = interval.end;
                    }
                }
                _ => spans.push((interval.start, interval.end)),
            }
            if interval.phase == "rebasing" {
                rework += hours;
            }
        } else {
            waiting.push((interval.phase, hours));
        }
    }
    FlowPr {
        pr,
        elapsed,
        active,
        rework,
        active_intervals,
        waiting,
        spans,
        touches: 0,
        credited: 0,
        commits: state.commits.len() as i64,
    }
}

impl<'a> Flow<'a> {
    pub(crate) fn new() -> Flow<'a> {
        Flow {
            active_intervals: 0,
            efficiencies: Vec::new(),
            measured: Vec::new(),
            elapsed_total: 0.0,
            active_total: 0.0,
            rework_total: 0.0,
            touch_total: 0.0,
            working_total: 0.0,
            waiting_total: 0.0,
            elapsed_all: Vec::new(),
            active_all: Vec::new(),
            waiting_all: Vec::new(),
            waiting_by_phase: BTreeMap::new(),
            by_state: BTreeMap::new(),
            touches_total: 0,
            credited_total: 0,
            clamped: 0,
            sources: Vec::new(),
        }
    }

    /// One cohort PR. `scan.touches` and `scan.credited` are filled by the
    /// shared event scan (`prpass`), against the same active spans.
    pub(crate) fn feed(&mut self, scan: FlowPr<'a>) {
        let pr = scan.pr;
        self.active_intervals += scan.active_intervals;
        for (phase, hours) in scan.waiting {
            *self.waiting_by_phase.entry(phase.to_string()).or_insert(0.0) += hours;
        }
        let touch_hours = scan.credited as f64 * TOUCH_HOURS;
        let mut working = scan.active + touch_hours;
        if working > scan.elapsed {
            working = scan.elapsed;
            self.clamped += 1;
        }
        let waiting = (scan.elapsed - scan.active).max(0.0);
        let efficiency = if scan.elapsed > 0.0 {
            Some(pyr(working / scan.elapsed, 4))
        } else {
            None
        };
        self.elapsed_total += scan.elapsed;
        self.active_total += scan.active;
        self.touch_total += touch_hours;
        self.working_total += working;
        self.waiting_total += waiting;
        self.rework_total += scan.rework;
        self.touches_total += scan.touches;
        self.credited_total += scan.credited;
        if scan.elapsed > 0.0 {
            let measured = pyr(scan.active / scan.elapsed, 4);
            if let Some(value) = efficiency {
                self.efficiencies.push(value);
                self.measured.push(measured);
                self.elapsed_all.push(scan.elapsed);
                self.active_all.push(scan.active);
                self.waiting_all.push(waiting);
            }
        }
        if let Some(value) = efficiency {
            let state_name = if pr.closed_ts.is_some() {
                pr.state.clone()
            } else {
                String::from("open")
            };
            self.by_state.entry(state_name).or_default().push(value);
        }
        self.sources.push(FlowSource {
            pr,
            elapsed: scan.elapsed,
            active: scan.active,
            rework: scan.rework,
            touch_hours,
            working,
            waiting,
            efficiency,
            measured: Some(pyr(scan.active / scan.elapsed, 4)).filter(|_| scan.elapsed > 0.0),
            touches: scan.touches,
            credited: scan.credited,
            commits: scan.commits,
            affected: scan.elapsed > 0.0
                && waiting > scan.elapsed * (1.0 - TARGET_FLOW_EFFICIENCY),
        });
    }
}

fn fold_flow_efficiency<'a>(
    court: &'a Court,
    sub: &Substrate,
    calendar: Option<&Calendar>,
    window: (i64, i64),
) -> Flow<'a> {
    let mut fold = Flow::new();
    for state in metrics::cohort(court, window) {
        let mut scan = flow_pr(state, sub, calendar, court);
        let events = crate::prpass::scan_events(state, &court.bots, &scan.spans);
        scan.touches = events.touches;
        scan.credited = events.credited;
        fold.feed(scan);
    }
    fold
}

/// The block's own numbers, everything except the rows.
fn flow_block(fold: &Flow<'_>) -> Json {
    let active_intervals = fold.active_intervals;
    let efficiencies = &fold.efficiencies;
    let measured = &fold.measured;
    let elapsed_total = fold.elapsed_total;
    let active_total = fold.active_total;
    let rework_total = fold.rework_total;
    let touch_total = fold.touch_total;
    let working_total = fold.working_total;
    let waiting_total_acc = fold.waiting_total;
    let elapsed_all = &fold.elapsed_all;
    let active_all = &fold.active_all;
    let waiting_all = &fold.waiting_all;
    let waiting_by_phase = &fold.waiting_by_phase;
    let by_state = &fold.by_state;
    let touches_total = fold.touches_total;
    let credited_total = fold.credited_total;
    let clamped = fold.clamped;
    let aggregate = if elapsed_total > 0.0 {
        Some(pyr(working_total / elapsed_total, 4))
    } else {
        None
    };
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
    for (state_name, values) in by_state {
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
        );
    out
}


/// The value pass's rows, in the block's own (efficiency, object_id) order.
fn flow_rows(fold: &Flow<'_>) -> Json {
    let mut rows: Vec<Json> = Vec::new();
    for source in &fold.sources {
        let pr = source.pr;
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
            .set("author", Json::from(pr.actor.to_string()))
            .set(
                "state",
                Json::from(if pr.closed_ts.is_some() {
                    pr.state.clone()
                } else {
                    String::from("open")
                }),
            )
            .set("elapsed_hours", Json::from(pyr(source.elapsed, 2)))
            .set("active_hours", Json::from(pyr(source.active, 2)))
            .set("rework_hours", Json::from(pyr(source.rework, 2)))
            .set("touch_hours", Json::from(pyr(source.touch_hours, 2)))
            .set("working_hours", Json::from(pyr(source.working, 2)))
            .set("waiting_hours", Json::from(pyr(source.waiting, 2)))
            .set("efficiency", jopt_float(source.efficiency))
            .set("measured_efficiency", jopt_float(source.measured))
            .set("touches", Json::from(source.touches))
            .set("credited_touches", Json::from(source.credited))
            .set("commits", Json::from(source.commits))
            .set("affected", Json::from(source.affected));
        rows.push(row);
    }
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
    Json::Array(rows)
}

/// The flow-efficiency rule's excess hours: the waiting each PR would lose at
/// the target efficiency, read from the same two-decimal values the block's
/// rows carry and summed in the block's row order (analysis.rules.templates
/// sums ``fe["prs"]``, which is sorted by ``(efficiency, object_id)``).
///
/// `flow_efficiency_emit` moves those rows into the push pipeline, so the
/// `metrics` tree the suggestions read has no `prs` array: this is computed
/// from the fold instead of from the block.
pub(crate) fn flow_excess(fold: &Flow<'_>) -> f64 {
    /// The block's row order: `(efficiency, object_id)`, the Python's own key.
    fn order_key<'a>(source: &FlowSource<'a>) -> (f64, &'a str) {
        (source.efficiency.unwrap_or(2.0), source.pr.object_id.as_str())
    }
    let mut order: Vec<&FlowSource<'_>> = fold.sources.iter().collect();
    order.sort_by(|left, right| {
        let (left_efficiency, left_id) = order_key(left);
        let (right_efficiency, right_id) = order_key(right);
        left_efficiency
            .partial_cmp(&right_efficiency)
            .unwrap_or(std::cmp::Ordering::Equal)
            .then(left_id.cmp(right_id))
    });
    crate::metrics::py_sum(order.into_iter().filter_map(|source| {
        let elapsed = pyr(source.elapsed, 2);
        if elapsed > 0.0 {
            let waiting = pyr(source.waiting, 2);
            // TARGET_FLOW_EFFICIENCY, as suggestions.rs spells it
            Some((waiting - elapsed * (1.0 - 0.25)).max(0.0))
        } else {
            None
        }
    }))
}

#[allow(clippy::too_many_arguments)]
pub fn flow_efficiency(
    court: &Court,
    sub: &Substrate,
    calendar: Option<&Calendar>,
    window: (i64, i64),
) -> Json {
    let fold = fold_flow_efficiency(court, sub, calendar, window);
    let mut out = flow_block(&fold);
    out.set("prs", flow_rows(&fold));
    out
}


pub(crate) fn flow_efficiency_emit(
    fold: Flow<'_>,
    cap: usize,
) -> (Json, rowpipe::RowSet) {
    let out = flow_block(&fold);
    let mut rows = rowpipe::RowSet::prs(cap);
    let mut fields: Vec<(rowpipe::FieldId, rowpipe::Scalar<'_>)> = Vec::with_capacity(12);
    for (seq, source) in fold.sources.iter().enumerate() {
        let id = rowpipe::pr_label(source.pr);
        fields.clear();
        fields.push((
            rowpipe::FieldId::Author,
            rowpipe::Scalar::Str(&source.pr.actor),
        ));
        fields.push((
            rowpipe::FieldId::ElapsedHours,
            rowpipe::Scalar::F64(pyr(source.elapsed, 2)),
        ));
        fields.push((
            rowpipe::FieldId::ActiveHours,
            rowpipe::Scalar::F64(pyr(source.active, 2)),
        ));
        fields.push((
            rowpipe::FieldId::ReworkHours,
            rowpipe::Scalar::F64(pyr(source.rework, 2)),
        ));
        fields.push((
            rowpipe::FieldId::TouchHours,
            rowpipe::Scalar::F64(pyr(source.touch_hours, 2)),
        ));
        fields.push((
            rowpipe::FieldId::WorkingHours,
            rowpipe::Scalar::F64(pyr(source.working, 2)),
        ));
        fields.push((
            rowpipe::FieldId::WaitingHours,
            rowpipe::Scalar::F64(pyr(source.waiting, 2)),
        ));
        fields.push((
            rowpipe::FieldId::Efficiency,
            match source.efficiency {
                Some(value) => rowpipe::Scalar::F64(value),
                None => rowpipe::Scalar::Null,
            },
        ));
        fields.push((
            rowpipe::FieldId::MeasuredEfficiency,
            match source.measured {
                Some(value) => rowpipe::Scalar::F64(value),
                None => rowpipe::Scalar::Null,
            },
        ));
        fields.push((
            rowpipe::FieldId::Touches,
            rowpipe::Scalar::I64(source.touches),
        ));
        fields.push((
            rowpipe::FieldId::CreditedTouches,
            rowpipe::Scalar::I64(source.credited),
        ));
        fields.push((
            rowpipe::FieldId::Commits,
            rowpipe::Scalar::I64(source.commits),
        ));
        rowpipe::feed_pr(
            &mut rows,
            source.pr,
            &id,
            0.0,
            source.waiting,
            source.affected,
            rowpipe::Order::Ranked,
            source.efficiency.unwrap_or(2.0),
            &fields,
            seq as u64,
        );
    }
    (out, rows)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::model::{Interval, PrState};
    use crate::substrate::Substrate;

    fn interval(
        object_id: &'static str,
        person: &'static str,
        phase: &'static str,
        start: i64,
        end: i64,
        hours: f64,
    ) -> Interval {
        Interval {
            object_id,
            author: "AaAa",
            start,
            end,
            phase,
            ball: "review",
            ball_person: Some(person),
            by: "AaAa",
            kind: "pr_opened",
            evidence: Some("review"),
            commits: 0,
            open: false,
            ball_people: vec![person],
            roster: vec![person],
            pending_all: vec![person],
            approved: Vec::new(),
            author_open: false,
            ready: false,
            ci: false,
            business_seconds: Some(hours * 3600.0),
            hours: crate::metrics::hours_of(hours * 3600.0),
            holder_hours: vec![(person, hours)],
            abandoned: false,
            activity: "pr_opened",
        }
    }

    fn court_with(intervals: Vec<Interval>, pr_count: i64) -> Court {
        let mut prs: Vec<PrState> = Vec::new();
        let mut flat: Vec<Interval> = Vec::new();
        for index in 0..pr_count {
            let object_id = format!("PR:demo/widget#{}", index + 1);
            let start = flat.len();
            for interval in &intervals {
                if interval.object_id == object_id {
                    flat.push(interval.clone());
                }
            }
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
                interval_start: start as u32,
                interval_len: (flat.len() - start) as u32,
            });
        }
        let mut order: Vec<u32> = (0..flat.len() as u32).collect();
        order.sort_by(|left, right| {
            let left = &flat[*left as usize];
            let right = &flat[*right as usize];
            (left.start, &left.object_id).cmp(&(right.start, &right.object_id))
        });
        Court {
            intervals: flat,
            order,
            prs,
            snapshot: 2_000_000_000,
            events: 0,
            sentinels: Default::default(),
            bots: Default::default(),
            sentinel_after_peers: true,
            calendar_error: None,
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

    #[test]
    fn the_flow_excess_is_the_rules_sum_over_the_blocks_rows() {
        // The push pipeline takes `prs` out of the body's block, so the rule
        // reads this helper instead; it must equal the sum over the block's own
        // two-decimal rows, in that order.
        let court = court_with(
            vec![
                interval("PR:demo/widget#1", "BbBb", "review", 0, 1000, 6.0),
                interval("PR:demo/widget#1", "AaAa", "active", 1000, 2000, 2.0),
                interval("PR:demo/widget#1", "AaAa", "waiting", 2000, 3000, 4.0),
                interval("PR:demo/widget#2", "AaAa", "active", 0, 4000, 20.0),
            ],
            2,
        );
        let sub = Substrate::build(&court, (0, 4000), None);
        let window = (0, 4000);
        let fold = fold_flow_efficiency(&court, &sub, None, window);
        let block = flow_efficiency(&court, &sub, None, window);
        let mut want = 0.0;
        let rows = block
            .get("prs")
            .and_then(|value| value.as_array())
            .expect("prs must be an array");
        for row in rows {
            let elapsed = row.get("elapsed_hours").and_then(|v| v.as_f64()).unwrap();
            if elapsed > 0.0 {
                let waiting = row.get("waiting_hours").and_then(|v| v.as_f64()).unwrap();
                want += (waiting - elapsed * (1.0 - 0.25)).max(0.0);
            }
        }
        assert!(want > 0.0);
        assert!(
            (flow_excess(&fold) - want).abs() < 1e-9,
            "{} vs {}",
            flow_excess(&fold),
            want
        );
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
