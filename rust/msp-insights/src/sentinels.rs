//! The sentinel's clock and the vacation signal (analysis/ballcourt.py's
//! response_times, analysis/rules.py's sentinel_queue / sentinel_tail /
//! vacation_blocking).
//!
//! `response_times` is ported as far as the rules read it: the canonical
//! `sentinel_wait` block. The per-person response table, the benchmark
//! contrasts and the sentinel lags are Queue-page views, not Rules inputs, so
//! the fold here keeps the sentinel's samples, its request rows and the
//! never-answered counts — one event scan per PR, as the Python does.

use std::collections::{BTreeMap, BTreeSet, HashMap};

use crate::calendar::Calendar;
use crate::json::*;
use crate::rowpipe;
use crate::metrics::{self, py_sum, pyr};
use crate::model::{Court, Interval, PrState};
use crate::substrate::Substrate;

pub const TARGET_FIRST_REVIEW_HOURS: f64 = 24.0;

/// prd/37 §6: an item waiting *only* on the sentinel past this many business
/// hours is the sentinel-tail the rule names (24 h = 3 working days).
pub const SENTINEL_TAIL_HOURS: f64 = 24.0;

pub const SENTINEL_WAIT_DEFINITION: &str =
    "sentinel wait = last peer answer → the sentinel's first response (approval, \
needs-work or comment), priced on the sentinel's calendar; the gate is \
precedence-aware, so the peer phase is not charged to them";

/// analysis.ballcourt._p90: nearest-rank on `round(q * (n - 1))`.
///
/// Not `rules._percentile`: this one indexes the n-1 interval and rounds
/// half-even (CPython's `round`), which differ from `ceil(q*n) - 1` at a
/// six-item cohort and would move the sentinel's p90 there.
pub fn court_p90(values: &[f64]) -> Option<f64> {
    if values.is_empty() {
        return None;
    }
    let mut ordered = values.to_vec();
    ordered.sort_by(|left, right| left.partial_cmp(right).unwrap_or(std::cmp::Ordering::Equal));
    let index = pyr(0.9 * (ordered.len() - 1) as f64, 0) as i64;
    let index = index.clamp(0, ordered.len() as i64 - 1) as usize;
    Some(pyr(ordered[index], 2))
}

pub fn mean(values: &[f64]) -> Option<f64> {
    if values.is_empty() {
        None
    } else {
        Some(pyr(py_sum(values.iter().copied()) / values.len() as f64, 2))
    }
}

pub fn max_rounded(values: &[f64]) -> Option<f64> {
    values
        .iter()
        .copied()
        .reduce(f64::max)
        .map(|value| pyr(value, 2))
}

/// One sentinel request: the clock from the last peer answer to the response.
struct Request {
    person: String,
    object_id: String,
    number: i64,
    repo: String,
    tickets: Vec<String>,
    start: i64,
    end: i64,
    hours: f64,
}

struct SentinelWait {
    values: Vec<f64>,
    requests: Vec<Request>,
    never: i64,
    never_since: BTreeMap<String, i64>,
    never_closed: i64,
    gate_not_open: i64,
    gate_aware: bool,
}

/// analysis.ballcourt.response_times, the half the rules read.
fn sentinel_wait(
    court: &Court,
    sub: &Substrate,
    calendar: Option<&Calendar>,
    window: (i64, i64),
) -> SentinelWait {
    let (start, end) = window;
    let sentinels: BTreeSet<&String> = court.sentinels.iter().collect();
    let bots = &court.bots;
    let unrequired = sub.pending_at_close(court);
    let mut values: Vec<f64> = Vec::new();
    let mut requests: Vec<Request> = Vec::new();
    let mut never: BTreeMap<&str, i64> = BTreeMap::new();
    let mut never_since: BTreeMap<String, i64> = BTreeMap::new();
    let mut never_closed = 0i64;
    let mut gate_not_open = 0i64;
    for state in &court.prs {
        let pr = &state.pr;
        let author = pr.actor.as_str();
        let still_open = pr.closed_ts.is_none();
        let mut added: Vec<(&str, i64)> = Vec::new();
        let mut answered: BTreeSet<&str> = BTreeSet::new();
        let mut peer_responses: Vec<i64> = Vec::new();
        for event in &state.events {
            let activity = event.activity.as_str();
            let actor = event.actor.as_str();
            if activity == "reviewer_changed" && event.attr_str("change") == Some("added") {
                for person in &event.people {
                    if person.is_empty() || person == author || bots.contains(person) {
                        continue;
                    }
                    if !added.iter().any(|(name, _stamp)| *name == person) {
                        added.push((person.as_str(), event.ts));
                    }
                }
            }
            if bots.contains(actor) || actor == author {
                continue;
            }
            let responded = matches!(
                activity,
                "pr_approved" | "pr_needs_work" | "pr_unapproved" | "comment_added"
            ) || (activity == "reviewer_changed"
                && event.attr_str("change") == Some("reviewed"));
            let is_sentinel = sentinels.contains(&actor.to_string());
            if responded && !answered.contains(actor) && (
                added.iter().any(|(name, _stamp)| *name == actor)
                    // a store with no roster at all: the sentinel's wait can
                    // only be timed from the PR opening
                    || (is_sentinel && added.is_empty())
            ) {
                answered.insert(actor);
                let mut clock_start = added
                    .iter()
                    .find(|(name, _stamp)| *name == actor)
                    .map(|(_name, stamp)| *stamp)
                    .or(Some(pr.created_ts));
                if is_sentinel && court.sentinel_after_peers {
                    let peers: Vec<i64> = peer_responses
                        .iter()
                        .copied()
                        .filter(|stamp| *stamp <= event.ts)
                        .collect();
                    if let Some(last) = peers.iter().copied().reduce(i64::max) {
                        if let Some(begin) = clock_start {
                            if begin < last {
                                clock_start = Some(last);
                            }
                        }
                    }
                }
                if let Some(begin) = clock_start {
                    if begin >= start && begin < end {
                        let hours = crate::cycle::raw_hours(
                            calendar,
                            Some(actor),
                            begin,
                            event.ts,
                        );
                        let required = !unrequired
                            .get(&pr.object_id)
                            .map(|people| people.contains(actor))
                            .unwrap_or(false);
                        if required || !is_sentinel {
                            // The per-person response table is a Queue view; the
                            // Rules card reads only the sentinel's own series.
                            if is_sentinel {
                                values.push(hours);
                            }
                        }
                        if is_sentinel && required {
                            requests.push(Request {
                                person: actor.to_string(),
                                object_id: pr.object_id.clone(),
                                number: pr.pr_id,
                                repo: pr.repo.clone(),
                                tickets: pr.ticket_keys.clone(),
                                start: begin,
                                end: event.ts,
                                hours: pyr(hours, 2),
                            });
                        }
                    }
                }
            }
            if responded && !is_sentinel {
                peer_responses.push(event.ts);
            }
        }
        for (person, stamp) in &added {
            if answered.contains(person) {
                continue;
            }
            // "Never answered" is only a wait the person owed: a PR that closed
            // was never their turn, and a sentinel whose peer gate never opened
            // has not had the ball yet.
            if !still_open {
                never_closed += 1;
                continue;
            }
            if sentinels.contains(&person.to_string()) && court.sentinel_after_peers {
                let peers_added: Vec<&str> = added
                    .iter()
                    .map(|(name, _stamp)| *name)
                    .filter(|name| {
                        !sentinels.contains(&name.to_string()) && *name != *person
                    })
                    .collect();
                if !peers_added.iter().all(|peer| answered.contains(peer)) {
                    gate_not_open += 1;
                    continue;
                }
            }
            *never.entry(person).or_insert(0) += 1;
            let mut opened = *stamp;
            if sentinels.contains(&person.to_string())
                && court.sentinel_after_peers
                && !peer_responses.is_empty()
            {
                opened = opened.max(
                    peer_responses
                        .iter()
                        .copied()
                        .reduce(i64::max)
                        .unwrap_or(opened),
                );
            }
            match never_since.get(*person) {
                Some(current) if *current <= opened => {}
                _ => {
                    never_since.insert(person.to_string(), opened);
                }
            }
        }
    }
    let never_total: i64 = court
        .sentinels
        .iter()
        .map(|person| never.get(person.as_str()).copied().unwrap_or(0))
        .sum();
    SentinelWait {
        values,
        requests,
        never: never_total,
        never_since,
        never_closed,
        gate_not_open,
        gate_aware: court.sentinel_after_peers,
    }
}

/// The canonical `sentinel_wait` block, as `response_times` reports it.
fn sentinel_wait_json(court: &Court, calendar: Option<&Calendar>, wait: &SentinelWait) -> Json {
    let mut requests: Vec<&Request> = wait.requests.iter().collect();
    requests.sort_by(|left, right| {
        (-left.hours)
            .partial_cmp(&-right.hours)
            .unwrap_or(std::cmp::Ordering::Equal)
            .then(left.object_id.cmp(&right.object_id))
    });
    let mut oldest: Option<f64> = None;
    for person in &court.sentinels {
        if let Some(since) = wait.never_since.get(person) {
            let value = pyr(
                crate::cycle::raw_hours(calendar, Some(person), *since, court.snapshot),
                2,
            );
            oldest = Some(match oldest {
                Some(current) if current <= value => current,
                _ => value,
            });
        }
    }
    let mut out = jobject();
    out.set("definition", jstr(SENTINEL_WAIT_DEFINITION))
        .set("gate_aware", Json::from(wait.gate_aware))
        .set(
            "sentinels",
            Json::Array(court.sentinels.iter().map(|p| jstr(p.clone())).collect()),
        )
        .set("n", Json::from(wait.values.len() as i64))
        .set("median_hours", jopt_float(metrics::median(&wait.values)))
        .set("mean_hours", jopt_float(mean(&wait.values)))
        .set("p90_hours", jopt_float(court_p90(&wait.values)))
        .set("max_hours", jopt_float(max_rounded(&wait.values)))
        .set("never", Json::from(wait.never))
        .set("never_oldest_hours", jopt_float(oldest))
        .set(
            "requests",
            Json::Array(
                requests
                    .into_iter()
                    .map(|request| {
                        let mut row = jobject();
                        row.set("person", Json::from(request.person.clone()))
                            .set("object_id", Json::from(request.object_id.clone()))
                            .set("number", Json::from(request.number))
                            .set("repo", Json::from(request.repo.clone()))
                            .set(
                                "tickets",
                                Json::Array(
                                    request.tickets.iter().cloned().map(Json::from).collect(),
                                ),
                            )
                            .set("start", Json::from(metrics::iso(request.start)))
                            .set("end", Json::from(metrics::iso(request.end)))
                            .set("hours", Json::from(request.hours));
                        row
                    })
                    .collect(),
            ),
        );
    out
}

/// One sentinel request as a PR row source.
struct SentinelSource<'a> {
    state: &'a PrState,
    person: String,
    hours: f64,
    start: Option<String>,
    end: Option<String>,
}

struct SentinelQueue<'a> {
    wait: SentinelWait,
    canonical: Json,
    sources: Vec<SentinelSource<'a>>,
}

fn fold_sentinel_queue<'a>(
    court: &'a Court,
    sub: &Substrate,
    calendar: Option<&Calendar>,
    window: (i64, i64),
) -> SentinelQueue<'a> {
    let wait = sentinel_wait(court, sub, calendar, window);
    let canonical = sentinel_wait_json(court, calendar, &wait);
    let pr_meta: HashMap<&str, &PrState> = court
        .prs
        .iter()
        .map(|state| (state.pr.object_id.as_str(), state))
        .collect();
    let requests = canonical
        .get("requests")
        .and_then(|value| value.as_array())
        .cloned()
        .unwrap_or_default();
    let mut sources: Vec<SentinelSource<'a>> = Vec::new();
    for request in &requests {
        let object_id = request
            .get("object_id")
            .and_then(|value| value.as_str())
            .unwrap_or("");
        let state = match pr_meta.get(object_id) {
            Some(state) => *state,
            None => continue,
        };
        let hours = request.get("hours").and_then(|value| value.as_f64()).unwrap_or(0.0);
        sources.push(SentinelSource {
            state,
            person: request
                .get("person")
                .and_then(|value| value.as_str())
                .unwrap_or("")
                .to_string(),
            hours,
            start: request
                .get("start")
                .and_then(|value| value.as_str())
                .map(|text| text.to_string()),
            end: request
                .get("end")
                .and_then(|value| value.as_str())
                .map(|text| text.to_string()),
        });
    }
    SentinelQueue {
        wait,
        canonical,
        sources,
    }
}

fn sentinel_queue_block(court: &Court, fold: &SentinelQueue<'_>) -> Json {
    let canonical = &fold.canonical;
    let wait = &fold.wait;
    let mut by_person: BTreeMap<String, Vec<f64>> = BTreeMap::new();
    for request in canonical
        .get("requests")
        .and_then(|value| value.as_array())
        .into_iter()
        .flatten()
    {
        let person = request
            .get("person")
            .and_then(|value| value.as_str())
            .unwrap_or("")
            .to_string();
        let hours = request.get("hours").and_then(|value| value.as_f64()).unwrap_or(0.0);
        by_person.entry(person).or_default().push(hours);
    }
    let mut by_person_out = jobject();
    for (person, hours) in &by_person {
        let mut entry = jobject();
        entry
            .set("n", Json::from(hours.len() as i64))
            .set("median_hours", jopt_float(metrics::median(hours)));
        by_person_out.set(person, entry);
    }
    let mut never_excluded = jobject();
    never_excluded
        .set("closed_prs", Json::from(wait.never_closed))
        .set("gate_not_open", Json::from(wait.gate_not_open));
    let n = canonical.get("n").and_then(|value| value.as_i64()).unwrap_or(0);
    let mut out = jobject();
    out.set("available", Json::from(n != 0))
        .set(
            "sentinels",
            Json::Array(court.sentinels.iter().map(|p| jstr(p.clone())).collect()),
        )
        .set("n", canonical.get("n").cloned().unwrap_or(Json::from(0)))
        .set(
            "median_hours",
            canonical.get("median_hours").cloned().unwrap_or(Json::Null),
        )
        .set(
            "p90_hours",
            canonical.get("p90_hours").cloned().unwrap_or(Json::Null),
        )
        .set("target_hours", Json::from(TARGET_FIRST_REVIEW_HOURS))
        .set(
            "sentinel_after_peers",
            Json::from(court.sentinel_after_peers),
        )
        .set("unrequired_n", Json::from(wait.never_closed))
        .set("by_person", by_person_out)
        .set("definition", jstr(SENTINEL_WAIT_DEFINITION))
        .set(
            "never",
            canonical.get("never").cloned().unwrap_or(Json::from(0)),
        )
        .set(
            "never_oldest_hours",
            canonical
                .get("never_oldest_hours")
                .cloned()
                .unwrap_or(Json::Null),
        )
        .set("never_excluded", never_excluded);
    out
}

/// The early return for a court with no sentinel: the block's own shape.
fn sentinel_queue_empty() -> Json {
    let mut out = jobject();
    out.set("available", Json::from(false))
        .set("sentinels", Json::Array(Vec::new()))
        .set("n", Json::from(0))
        .set("median_hours", Json::Null)
        .set("p90_hours", Json::Null)
        .set("target_hours", Json::from(TARGET_FIRST_REVIEW_HOURS))
        .set("by_person", jobject())
        .set("rows", Json::Array(Vec::new()))
        .set("definition", jstr(SENTINEL_WAIT_DEFINITION));
    out
}

fn sentinel_queue_rows(fold: &SentinelQueue<'_>) -> Json {
    let mut rows: Vec<Vec<(String, Json)>> = Vec::new();
    for source in &fold.sources {
        let mut row = crate::blocks::pr_row(&source.state.pr);
        row.push((String::from("person"), Json::from(source.person.clone())));
        row.push((String::from("hours"), Json::from(source.hours)));
        row.push((String::from("waits"), Json::from(1)));
        row.push((String::from("longest_hours"), Json::from(source.hours)));
        row.push((
            String::from("from_ts"),
            match &source.start {
                Some(text) => Json::from(text.clone()),
                None => Json::Null,
            },
        ));
        row.push((
            String::from("to_ts"),
            match &source.end {
                Some(text) => Json::from(text.clone()),
                None => Json::Null,
            },
        ));
        row.push((
            String::from("affected"),
            Json::from(source.hours > TARGET_FIRST_REVIEW_HOURS),
        ));
        rows.push(row);
    }
    crate::blocks::rows_json(crate::blocks::drill_order(rows))
}

pub fn sentinel_queue(
    court: &Court,
    sub: &Substrate,
    calendar: Option<&Calendar>,
    window: (i64, i64),
) -> Json {
    if court.sentinels.is_empty() {
        return sentinel_queue_empty();
    }
    let fold = fold_sentinel_queue(court, sub, calendar, window);
    let mut out = sentinel_queue_block(court, &fold);
    out.set("rows", sentinel_queue_rows(&fold));
    out
}

/// The push producer: one PR item per sentinel request, in the reference's
/// drill order. The rule's scope is `role`, which `cap_drill_down` ignores, so
/// this metric has no scope heap.
pub fn sentinel_queue_streamed(
    court: &Court,
    sub: &Substrate,
    calendar: Option<&Calendar>,
    window: (i64, i64),
    cap: usize,
) -> (Json, rowpipe::RowSet) {
    if court.sentinels.is_empty() {
        return (sentinel_queue_empty(), rowpipe::RowSet::new(cap));
    }
    let fold = fold_sentinel_queue(court, sub, calendar, window);
    let out = sentinel_queue_block(court, &fold);
    let mut rows = rowpipe::RowSet::new(cap);
    let mut fields: Vec<(rowpipe::FieldId, rowpipe::Scalar<'_>)> = Vec::with_capacity(6);
    for (seq, source) in fold.sources.iter().enumerate() {
        let id = rowpipe::pr_label(&source.state.pr);
        let affected = source.hours > TARGET_FIRST_REVIEW_HOURS;
        fields.clear();
        fields.push((
            rowpipe::FieldId::Person,
            rowpipe::Scalar::Str(&source.person),
        ));
        fields.push((
            rowpipe::FieldId::Hours,
            rowpipe::Scalar::F64(source.hours),
        ));
        fields.push((rowpipe::FieldId::Waits, rowpipe::Scalar::I64(1)));
        fields.push((
            rowpipe::FieldId::LongestHours,
            rowpipe::Scalar::F64(source.hours),
        ));
        fields.push((
            rowpipe::FieldId::FromTs,
            match &source.start {
                Some(text) => rowpipe::Scalar::Str(text),
                None => rowpipe::Scalar::Null,
            },
        ));
        fields.push((
            rowpipe::FieldId::ToTs,
            match &source.end {
                Some(text) => rowpipe::Scalar::Str(text),
                None => rowpipe::Scalar::Null,
            },
        ));
        rowpipe::feed_pr(
            &mut rows,
            &source.state.pr,
            &id,
            source.hours,
            source.hours,
            affected,
            rowpipe::Order::Drill,
            0.0,
            &fields,
            seq as u64,
        );
    }
    (out, rows)
}

/// analysis.rules.sentinel_tail: open items waiting **only** on the sentinel.
pub fn sentinel_tail(
    court: &Court,
    sub: &Substrate,
    calendar: Option<&Calendar>,
    window: (i64, i64),
    threshold: Option<&Json>,
) -> Json {
    let threshold_hours = threshold
        .and_then(|value| value.get("threshold_hours"))
        .and_then(|value| value.as_f64())
        .filter(|value| *value != 0.0)
        .unwrap_or(SENTINEL_TAIL_HOURS);
    let threshold_source = threshold
        .and_then(|value| value.get("source"))
        .and_then(|value| value.as_str())
        .map(|text| text.to_string())
        .unwrap_or_else(|| format!("fixed ({} h)", metrics::py_g(SENTINEL_TAIL_HOURS)));
    if court.sentinels.is_empty() {
        let _ = (sub, calendar, window);
        let mut out = jobject();
        out.set("available", Json::from(false))
            .set("sentinels", Json::Array(Vec::new()))
            .set("threshold_hours", Json::from(threshold_hours))
            .set("threshold_source", Json::from(threshold_source))
            .set("n", Json::from(0))
            .set("tail_items", Json::from(0))
            .set("hours", Json::from(0.0))
            .set("excess_hours", Json::from(0.0))
            .set("median_hours", Json::Null)
            .set("p90_hours", Json::Null)
            .set("longest_hours", Json::Null)
            .set("rows", Json::Array(Vec::new()));
        return out;
    }
    let mut rows: Vec<Vec<(String, Json)>> = Vec::new();
    let mut since_values: Vec<i64> = Vec::new();
    // The court's own per-PR lists are already in start order (the substrate
    // groups them from the interval list, which is sorted), so the reversed
    // walk below is the Python's sorted() without the sort.
    for (object_id, intervals) in &sub.by_pr {
        let pr = match sub.pr_meta.get(object_id) {
            Some(pr) => *pr,
            None => continue,
        };
        if pr.closed_ts.is_some() {
            continue;
        }
        let mut tail: Vec<&Interval> = Vec::new();
        for interval in intervals.iter().rev() {
            let holders = interval.person_holders();
            if holders.len() == 1
                && court.sentinels.contains(&holders[0])
                && !interval.author_open
            {
                tail.push(interval);
            } else {
                break;
            }
        }
        if tail.is_empty() {
            continue;
        }
        let person = tail[0].person_holders()[0].clone();
        let hours = py_sum(tail.iter().map(|interval| interval.hours_for(&person)));
        let since = tail[tail.len() - 1].start;
        since_values.push(since);
        let mut row = crate::blocks::pr_row(pr);
        row.push((String::from("person"), Json::from(person)));
        row.push((String::from("hours"), Json::from(pyr(hours, 2))));
        row.push((String::from("waiting_since"), Json::from(metrics::iso(since))));
        row.push((String::from("threshold_hours"), Json::from(threshold_hours)));
        row.push((
            String::from("affected"),
            Json::from(hours > threshold_hours),
        ));
        rows.push(row);
    }
    let rows = crate::blocks::drill_order(rows);
    let mut hours = 0.0;
    let mut excess = 0.0;
    let mut tail_items = 0i64;
    let mut waits: Vec<f64> = Vec::new();
    for row in &rows {
        let row_hours = row
            .iter()
            .find(|(name, _value)| name == "hours")
            .and_then(|(_name, value)| value.as_f64())
            .unwrap_or(0.0);
        waits.push(row_hours);
        let affected = row
            .iter()
            .find(|(name, _value)| name == "affected")
            .map(|(_name, value)| value.as_bool().unwrap_or(false))
            .unwrap_or(false);
        if affected {
            tail_items += 1;
            hours += row_hours;
            excess += row_hours - threshold_hours;
        }
    }
    let cohort_end = since_values.iter().copied().reduce(i64::max);
    let mut out = jobject();
    out.set("available", Json::from(true))
        .set(
            "sentinels",
            Json::Array(court.sentinels.iter().map(|p| jstr(p.clone())).collect()),
        )
        .set("threshold_hours", Json::from(threshold_hours))
        .set("threshold_source", Json::from(threshold_source.clone()))
        .set(
            "min_n",
            threshold
                .and_then(|value| value.get("min_n"))
                .cloned()
                .unwrap_or(Json::Null),
        )
        .set("n", Json::from(rows.len() as i64))
        .set("tail_items", Json::from(tail_items))
        // Python writes round(sum(...), 2), and sum() over an empty generator
        // is the int 0: a store whose tail is measured-empty emits `0`, not
        // `0.0`. Only the empty case: an affected row's hours exceeds a
        // positive threshold, so the non-empty sums are always floats.
        .set(
            "hours",
            if tail_items == 0 {
                Json::from(0i64)
            } else {
                Json::from(pyr(hours, 2))
            },
        )
        .set(
            "excess_hours",
            if tail_items == 0 {
                Json::from(0i64)
            } else {
                Json::from(pyr(excess, 2))
            },
        )
        .set("median_hours", jopt_float(metrics::median(&waits)))
        .set("p90_hours", jopt_float(metrics::p90(&waits)))
        .set("longest_hours", jopt_float(max_rounded(&waits)))
        .set("cohort_end", jopt_str(cohort_end.map(metrics::iso)))
        .set("rows", crate::blocks::rows_json(rows))
        .set(
            "note",
            jstr(format!(
                "an item is in the sentinel tail when the sentinel is its only \
                 human holder (no peer reviewer pending, no author debt) and that \
                 wait exceeds {} business hours; threshold source: \
                 {threshold_source}",
                metrics::py_g(threshold_hours)
            )),
        );
    out
}

/// analysis.rules.vacation_blocking: what waited on a person while they were
/// away, priced with the vacation ignored.
pub fn vacation_blocking(
    court: &Court,
    calendar: Option<&Calendar>,
    window: (i64, i64),
) -> Json {
    let calendar = match calendar {
        Some(calendar) => calendar,
        None => {
            let mut out = jobject();
            out.set("available", Json::from(false))
                .set("vacations", Json::Array(Vec::new()))
                .set("n", Json::from(0))
                .set("items", Json::from(0))
                .set("hours", Json::from(0.0))
                .set("blocked_items", Json::from(0))
                .set("blocked_hours", Json::from(0.0))
                .set("delegated_items", Json::from(0))
                .set("rows", Json::Array(Vec::new()))
                .set(
                    "note",
                    jstr("no calendar configured, so no vacations are known"),
                );
            return out;
        }
    };
    let (start, end) = window;
    let pseudo = ["review", crate::model::CI, crate::model::CALENDAR];
    let pr_meta: HashMap<&str, &crate::model::Pr> = court
        .prs
        .iter()
        .map(|state| (state.pr.object_id.as_str(), &state.pr))
        .collect();
    let mut rows: Vec<Json> = Vec::new();
    let mut drill: Vec<Vec<(String, Json)>> = Vec::new();
    for vacation in calendar.vacation_list() {
        let person = vacation.person.as_str();
        let (v_start, v_end) = calendar.day_bounds(vacation.start, vacation.end);
        if v_end <= start || v_start >= end {
            continue;
        }
        let mut per_item: BTreeMap<&str, f64> = BTreeMap::new();
        for interval in &court.intervals {
            if !interval.measured()
                || !interval.holders().iter().any(|holder| holder == person)
                || interval.start >= v_end
                || interval.end <= v_start
                || !crate::substrate::overlaps(interval, window)
            {
                continue;
            }
            let low = interval.start.max(v_start);
            let high = interval.end.min(v_end);
            let hours = calendar.business_hours_ignoring_vacations(low, high);
            *per_item.entry(interval.object_id.as_str()).or_insert(0.0) += hours;
        }
        let delegated: BTreeSet<&str> = court
            .intervals
            .iter()
            .filter(|interval| {
                interval.measured()
                    && interval
                        .holders()
                        .iter()
                        .any(|holder| !pseudo.contains(&holder.as_str()) && holder != person)
                    && per_item.contains_key(interval.object_id.as_str())
                    && interval.start < v_end
                    && interval.end > v_start
            })
            .map(|interval| interval.object_id.as_str())
            .collect();
        let blocked: Vec<&str> = per_item
            .keys()
            .copied()
            .filter(|object_id| !delegated.contains(object_id))
            .collect();
        let mut hours = 0.0;
        let mut blocked_hours = 0.0;
        for (object_id, value) in &per_item {
            hours += *value;
            if !delegated.contains(object_id) {
                blocked_hours += *value;
            }
        }
        let mut prs: Vec<&str> = per_item.keys().copied().collect();
        prs.truncate(10);
        let mut row = jobject();
        row.set("person", Json::from(vacation.person.clone()))
            .set("start", Json::from(vacation.start.to_string()))
            .set("end", Json::from(vacation.end.to_string()))
            .set("days", Json::from(vacation.days))
            .set("business_days", Json::from(vacation.business_days))
            .set("items", Json::from(per_item.len() as i64))
            .set("hours", Json::from(pyr(hours, 1)))
            .set(
                "delegated_items",
                Json::from(per_item.keys().filter(|key| delegated.contains(*key)).count()
                    as i64),
            )
            .set("blocked_items", Json::from(blocked.len() as i64))
            .set("blocked_hours", Json::from(pyr(blocked_hours, 1)))
            .set(
                "prs",
                Json::Array(prs.into_iter().map(jstr).collect()),
            );
        rows.push(row);
        for (object_id, value) in &per_item {
            let pr = match pr_meta.get(object_id) {
                Some(pr) => *pr,
                None => continue,
            };
            let delegated_here = delegated.contains(object_id);
            let mut item = crate::blocks::pr_row(pr);
            item.push((String::from("person"), Json::from(vacation.person.clone())));
            item.push((String::from("hours"), Json::from(pyr(*value, 2))));
            item.push((String::from("delegated"), Json::from(delegated_here)));
            item.push((String::from("affected"), Json::from(!delegated_here)));
            item.push((
                String::from("vacation_start"),
                Json::from(vacation.start.to_string()),
            ));
            item.push((
                String::from("vacation_end"),
                Json::from(vacation.end.to_string()),
            ));
            drill.push(item);
        }
    }
    rows.sort_by(|left, right| {
        let blocked = |row: &Json| {
            row.get("blocked_hours")
                .and_then(|value| value.as_f64())
                .unwrap_or(0.0)
        };
        let person = |row: &Json| {
            row.get("person")
                .and_then(|value| value.as_str())
                .unwrap_or("")
                .to_string()
        };
        let start = |row: &Json| {
            row.get("start")
                .and_then(|value| value.as_str())
                .unwrap_or("")
                .to_string()
        };
        (-blocked(left))
            .partial_cmp(&-blocked(right))
            .unwrap_or(std::cmp::Ordering::Equal)
            .then(person(left).cmp(&person(right)))
            .then(start(left).cmp(&start(right)))
    });
    let sum_i = |key: &str| -> i64 {
        rows.iter()
            .map(|row| row.get(key).and_then(|value| value.as_i64()).unwrap_or(0))
            .sum()
    };
    let sum_f = |key: &str| -> f64 {
        py_sum(
            rows.iter()
                .map(|row| row.get(key).and_then(|value| value.as_f64()).unwrap_or(0.0)),
        )
    };
    let items = sum_i("items");
    let hours = sum_f("hours");
    let blocked_items = sum_i("blocked_items");
    let blocked_hours = sum_f("blocked_hours");
    let delegated_items = sum_i("delegated_items");
    let mut out = jobject();
    // Python's sum([]) is the int 0, and round(0, 1) keeps it an int: a store
    // with no vacations reports 0, not 0.0.
    let rounded = |value: f64| -> Json {
        if rows.is_empty() {
            Json::from(0)
        } else {
            Json::from(pyr(value, 1))
        }
    };
    out.set("available", Json::from(true))
        .set("vacations", Json::Array(rows.clone()))
        .set("n", Json::from(rows.len() as i64))
        .set("items", Json::from(items))
        .set("hours", rounded(hours))
        .set("blocked_items", Json::from(blocked_items))
        .set("blocked_hours", rounded(blocked_hours))
        .set("delegated_items", Json::from(delegated_items))
        .set("rows", crate::blocks::rows_json(crate::blocks::drill_order(drill)))
        .set(
            "note",
            jstr(
                "hours are the working time an item lost while it waited on the \
                 person, priced with that person's vacation ignored",
            ),
        );
    out
}
