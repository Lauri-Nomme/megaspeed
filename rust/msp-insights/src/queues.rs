//! analysis/ballcourt.queue_series and the response_times block it carries.
//!
//! Per-person (or per-role) queue streams over the window: sampled WIP at the
//! bucket midpoints, arrivals/completions in the bucket containing the stamp,
//! person-hours and solo-hours, the diagnosis, and the response-time table
//! (the per-person first-response stats and the canonical sentinel wait).

use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};

use crate::calendar::Calendar;
use crate::cycle::raw_hours;
use crate::delivery::{bench_contrast, bench_stats, Cohort};
use crate::json::*;
use crate::metrics::{self, pyr};
use crate::model::{Court, Event, Interval, PrState};
use crate::substrate::Substrate;

const CI: &str = "CI";
const REVIEW: &str = "review";
const CALENDAR_LABEL: &str = "calendar";
const READY: &str = "ready";
const SYNTHETIC: [&str; 4] = [REVIEW, CI, CALENDAR_LABEL, READY];
const BUSINESS_HOURS_PER_DAY: f64 = 8.0;
const ASSUMPTION: &str = "wall-clock hours (no working-hours calendar configured)";

const RESPONSE_BENCHMARK_BASIS: &str =
    "median response over every reviewer answer in the window (the sentinel's \
clock opens at the last peer answer)";

const SENTINEL_WAIT_DEFINITION: &str =
    "sentinel wait = last peer answer → the sentinel's first response (approval, \
needs-work or comment), priced on the sentinel's calendar; the gate is \
precedence-aware, so the peer phase is not charged to them";

const RESPONSE_BASIS: &str =
    "hours from 'added as reviewer' to that person's first response (approval, \
needs-work, unapproval or comment), priced on the responder's calendar; the \
sentinel's clock opens at the last peer answer (their ball only arrives after \
the peers), so the peer phase is not charged to them; a reviewer who never \
answered is counted under 'never' only while the PR is still open and, for a \
sentinel, only once the peer gate has opened — a merged or declined PR was \
never their turn, and the age of the oldest open request is stated";

const SENTINEL_LAG_BASIS: &str =
    "hours from the last peer approval to the sentinel's approval; the \
precedence gate's own wait, not a response to being added";

/// analysis.ballcourt._median: rounded to two digits.
fn court_median(values: &[f64]) -> Option<f64> {
    if values.is_empty() {
        return None;
    }
    let mut ordered: Vec<f64> = values.to_vec();
    ordered.sort_by(|left, right| left.partial_cmp(right).unwrap_or(std::cmp::Ordering::Equal));
    let middle = ordered.len() / 2;
    let value = if ordered.len() % 2 == 1 {
        ordered[middle]
    } else {
        (ordered[middle - 1] + ordered[middle]) / 2.0
    };
    Some(pyr(value, 2))
}

/// analysis.ballcourt._p90: nearest rank on `round(0.9 * (n - 1))`.
fn court_p90(values: &[f64]) -> Option<f64> {
    if values.is_empty() {
        return None;
    }
    let mut ordered: Vec<f64> = values.to_vec();
    ordered.sort_by(|left, right| left.partial_cmp(right).unwrap_or(std::cmp::Ordering::Equal));
    let index = (pyr(0.9 * (ordered.len() - 1) as f64, 0) as i64)
        .clamp(0, ordered.len() as i64 - 1) as usize;
    Some(pyr(ordered[index], 2))
}

fn plain_mean(values: &[f64]) -> Option<f64> {
    if values.is_empty() {
        None
    } else {
        Some(pyr(values.iter().sum::<f64>() / values.len() as f64, 2))
    }
}

fn max_rounded(values: &[f64]) -> Option<f64> {
    values
        .iter()
        .copied()
        .reduce(f64::max)
        .map(|value| pyr(value, 2))
}

fn iso_opt(value: Option<i64>) -> Json {
    match value {
        Some(value) => jstr(metrics::iso(value)),
        None => Json::Null,
    }
}

// --------------------------------------------------------------------------- //
// response_times
// --------------------------------------------------------------------------- //

struct ResponseRequest {
    person: String,
    object_id: String,
    number: i64,
    repo: String,
    tickets: Vec<String>,
    start: i64,
    end: i64,
    hours: f64,
}

struct ResponseData {
    samples: BTreeMap<String, Vec<f64>>,
    never: HashMap<String, i64>,
    never_since: HashMap<String, i64>,
    never_only_holder: HashMap<String, i64>,
    never_other_holder: HashMap<String, i64>,
    never_only_oldest: HashMap<String, i64>,
    lags: BTreeMap<String, Vec<f64>>,
    requests: Vec<ResponseRequest>,
    gate_aware_n: i64,
    never_closed: i64,
    never_gate_closed: i64,
}

fn response_times(court: &Court, sub: &Substrate, calendar: Option<&Calendar>, window: (i64, i64)) -> Json {
    let (start, end) = window;
    let sentinels = &court.sentinels;
    let bots = &court.bots;
    let unrequired = sub.pending_at_close(court);
    let mut data = ResponseData {
        samples: BTreeMap::new(),
        never: HashMap::new(),
        never_since: HashMap::new(),
        never_only_holder: HashMap::new(),
        never_other_holder: HashMap::new(),
        never_only_oldest: HashMap::new(),
        lags: BTreeMap::new(),
        requests: Vec::new(),
        gate_aware_n: 0,
        never_closed: 0,
        never_gate_closed: 0,
    };
    for state in &court.prs {
        let pr = &state.pr;
        let author = pr.actor.as_str();
        let still_open = pr.closed_ts.is_none();
        let mut added: Vec<(String, i64)> = Vec::new();
        let mut answered: HashSet<String> = HashSet::new();
        let mut approvals: Vec<(i64, String)> = Vec::new();
        let mut peer_responses: Vec<i64> = Vec::new();
        for event in &state.events {
            let activity = event.activity;
            let actor = event.actor;
            let attrs = &event.attributes;
            if activity == "reviewer_changed" && attrs.change.as_deref() == Some("added") {
                for person in &event.people {
                    if person.is_empty() || *person == author || bots.contains(*person) {
                        continue;
                    }
                    if !added.iter().any(|(name, _stamp)| name == person) {
                        added.push((person.to_string(), event.ts));
                    }
                }
            }
            if bots.contains(actor) || actor == author {
                continue;
            }
            let responded = crate::model::RESPONSE_ACTIONS.contains(&activity)
                || (activity == "reviewer_changed" && attrs.change.as_deref() == Some("reviewed"));
            let is_sentinel = sentinels.contains(actor);
            if responded
                && !answered.contains(actor)
                && (added.iter().any(|(name, _stamp)| name == actor)
                    || (is_sentinel && added.is_empty()))
            {
                answered.insert(actor.to_string());
                let added_at = added
                    .iter()
                    .find(|(name, _stamp)| name == actor)
                    .map(|(_name, stamp)| *stamp);
                let mut clock_start = added_at.or(Some(pr.created_ts));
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
                                if let Some(added_stamp) = added_at {
                                    if last > added_stamp {
                                        data.gate_aware_n += 1;
                                    }
                                }
                            }
                        }
                    }
                }
                if let Some(begin) = clock_start {
                    if start <= begin && begin < end {
                        let hours = raw_hours(calendar, Some(actor), begin, event.ts);
                        let required = !unrequired
                            .get(&pr.object_id)
                            .map(|people| people.contains(actor))
                            .unwrap_or(false);
                        if required || !is_sentinel {
                            data.samples
                                .entry(actor.to_string())
                                .or_default()
                                .push(hours);
                        }
                        if is_sentinel && required {
                            data.requests.push(ResponseRequest {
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
            if activity == "pr_approved" {
                approvals.push((event.ts, actor.to_string()));
            }
        }
        for (person, stamp) in &added {
            if answered.contains(person) {
                continue;
            }
            if !still_open {
                data.never_closed += 1;
                continue;
            }
            if sentinels.contains(person.as_str()) && court.sentinel_after_peers {
                let peers_added: Vec<&String> = added
                    .iter()
                    .map(|(name, _stamp)| name)
                    .filter(|name| {
                        !sentinels.contains(name.as_str()) && *name != person
                    })
                    .collect();
                if !peers_added.iter().all(|peer| answered.contains(*peer)) {
                    data.never_gate_closed += 1;
                    continue;
                }
            }
            *data.never.entry(person.clone()).or_insert(0) += 1;
            let mut opened = *stamp;
            if sentinels.contains(person.as_str())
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
            match data.never_since.get(person) {
                Some(current) if *current <= opened => {}
                _ => {
                    data.never_since.insert(person.clone(), opened);
                }
            }
            let last = state
                .interval_range()
                .last()
                .map(|index| &court.intervals[index]);
            let others_pending = last
                .map(|interval| {
                    interval
                        .pending_all
                        .iter()
                        .any(|peer| peer != person && *peer != author && !sentinels.contains(*peer))
                })
                .unwrap_or(false);
            let author_owes = last.map(|interval| interval.author_open).unwrap_or(false);
            if sentinels.contains(person.as_str()) && !others_pending && !author_owes {
                *data.never_only_holder.entry(person.clone()).or_insert(0) += 1;
                match data.never_only_oldest.get(person) {
                    Some(current) if *current <= opened => {}
                    _ => {
                        data.never_only_oldest.insert(person.clone(), opened);
                    }
                }
            } else if sentinels.contains(person.as_str()) {
                *data.never_other_holder.entry(person.clone()).or_insert(0) += 1;
            }
        }
        for (stamp, actor) in &approvals {
            if !sentinels.contains(actor.as_str()) {
                continue;
            }
            let peers: Vec<i64> = approvals
                .iter()
                .filter(|(peer_stamp, peer)| {
                    !sentinels.contains(peer.as_str()) && *peer_stamp <= *stamp
                })
                .map(|(peer_stamp, _peer)| *peer_stamp)
                .collect();
            if !peers.is_empty() && start <= *stamp && *stamp < end {
                let begin = peers.iter().copied().reduce(i64::max).unwrap_or(*stamp);
                data.lags
                    .entry(actor.clone())
                    .or_default()
                    .push(raw_hours(calendar, Some(actor), begin, *stamp));
            }
        }
    }

    // The cohort every per-person response median is read against.
    let response_values: Vec<f64> = data
        .samples
        .values()
        .flat_map(|values| values.iter().copied())
        .collect();
    let response_cohort = Cohort::of(&response_values);
    let response_benchmark = bench_stats(&response_cohort, RESPONSE_BENCHMARK_BASIS);

    let mut people_keys: BTreeSet<String> = BTreeSet::new();
    people_keys.extend(data.samples.keys().cloned());
    people_keys.extend(data.never.keys().cloned());
    people_keys.extend(data.lags.keys().cloned());
    let mut people: Vec<Json> = Vec::new();
    let mut reviewer_values: Vec<f64> = Vec::new();
    for person in &people_keys {
        if bots.contains(person) {
            continue;
        }
        let values = data.samples.get(person).cloned().unwrap_or_default();
        let lags = data.lags.get(person).cloned().unwrap_or_default();
        let since = data.never_since.get(person).copied();
        let only_oldest = data.never_only_oldest.get(person).copied();
        let is_sentinel = sentinels.contains(person.as_str());
        let median_hours = court_median(&values);
        let row = {
            let mut out = jobject();
            out.set("person", jstr(person.clone()))
                .set("role", jstr(if is_sentinel { "sentinel" } else { "reviewer" }))
                .set("n", Json::from(values.len() as i64))
                .set("median_hours", jopt_float(median_hours))
                .set("mean_hours", jopt_float(plain_mean(&values)))
                .set("p90_hours", jopt_float(court_p90(&values)))
                .set("max_hours", jopt_float(max_rounded(&values)))
                .set(
                    "never",
                    Json::from(data.never.get(person).copied().unwrap_or(0)),
                )
                .set(
                    "never_only_holder",
                    Json::from(data.never_only_holder.get(person).copied().unwrap_or(0)),
                )
                .set(
                    "never_other_holder",
                    Json::from(data.never_other_holder.get(person).copied().unwrap_or(0)),
                )
                .set(
                    "never_only_holder_oldest_hours",
                    jopt_float(
                        only_oldest
                            .map(|stamp| pyr(raw_hours(calendar, Some(person), stamp, court.snapshot), 2)),
                    ),
                )
                .set(
                    "never_oldest_hours",
                    jopt_float(
                        since.map(|stamp| pyr(raw_hours(calendar, Some(person), stamp, court.snapshot), 2)),
                    ),
                )
                .set("sentinel_lag_n", Json::from(lags.len() as i64))
                .set(
                    "sentinel_lag_median_hours",
                    jopt_float(court_median(&lags)),
                )
                .set("sentinel_lag_p90_hours", jopt_float(court_p90(&lags)));
            out.set(
                "response_benchmark",
                bench_contrast(
                    median_hours,
                    &response_cohort,
                    RESPONSE_BENCHMARK_BASIS,
                    Some(values.len()),
                ),
            );
            out
        };
        if !is_sentinel {
            if let Some(median) = median_hours {
                reviewer_values.push(median);
            }
        }
        people.push(row);
    }
    people.sort_by(|left, right| {
        let key = |row: &Json| -> (f64, String) {
            let median = row
                .get("median_hours")
                .and_then(|value| value.as_f64())
                .unwrap_or(-1.0);
            let person = match row.get("person") {
                Some(Json::String(text)) => text.clone(),
                _ => String::new(),
            };
            (-median, person)
        };
        key(left)
            .0
            .partial_cmp(&key(right).0)
            .unwrap_or(std::cmp::Ordering::Equal)
            .then(key(left).1.cmp(&key(right).1))
    });

    let mut sentinel_values: Vec<f64> = Vec::new();
    let mut sentinel_never = 0i64;
    let mut sentinel_since: Vec<i64> = Vec::new();
    for person in sentinels {
        if let Some(values) = data.samples.get(person) {
            sentinel_values.extend(values.iter().copied());
        }
        sentinel_never += data.never.get(person).copied().unwrap_or(0);
        if let Some(since) = data.never_since.get(person) {
            sentinel_since.push(*since);
        }
    }
    let sentinel_only: i64 = sentinels
        .iter()
        .map(|person| data.never_only_holder.get(person).copied().unwrap_or(0))
        .sum();
    let sentinel_other: i64 = sentinels
        .iter()
        .map(|person| data.never_other_holder.get(person).copied().unwrap_or(0))
        .sum();
    let sentinel_oldest = sentinel_since
        .iter()
        .map(|stamp| raw_hours(calendar, None, *stamp, court.snapshot))
        .reduce(f64::min)
        .map(|value| pyr(value, 2));
    let mut requests: Vec<&ResponseRequest> = data.requests.iter().collect();
    requests.sort_by(|left, right| {
        (-left.hours)
            .partial_cmp(&-right.hours)
            .unwrap_or(std::cmp::Ordering::Equal)
            .then(left.object_id.cmp(&right.object_id))
    });
    let mut sentinel_wait = jobject();
    sentinel_wait
        .set("definition", jstr(SENTINEL_WAIT_DEFINITION))
        .set("gate_aware", Json::from(court.sentinel_after_peers))
        .set(
            "sentinels",
            Json::Array(sentinels.iter().map(|p| jstr(p.clone())).collect()),
        )
        .set("n", Json::from(sentinel_values.len() as i64))
        .set("median_hours", jopt_float(court_median(&sentinel_values)))
        .set("mean_hours", jopt_float(plain_mean(&sentinel_values)))
        .set("p90_hours", jopt_float(court_p90(&sentinel_values)))
        .set("max_hours", jopt_float(max_rounded(&sentinel_values)))
        .set("never", Json::from(sentinel_never))
        .set("never_only_holder", Json::from(sentinel_only))
        .set("never_other_holder", Json::from(sentinel_other))
        .set("never_oldest_hours", jopt_float(sentinel_oldest))
        .set(
            "requests",
            Json::Array(
                requests
                    .into_iter()
                    .map(|request| {
                        let mut row = jobject();
                        row.set("person", jstr(request.person.clone()))
                            .set("object_id", jstr(request.object_id.clone()))
                            .set("number", Json::from(request.number))
                            .set("repo", jstr(request.repo.clone()))
                            .set(
                                "tickets",
                                Json::Array(request.tickets.iter().cloned().map(jstr).collect()),
                            )
                            .set("start", jstr(metrics::iso(request.start)))
                            .set("end", jstr(metrics::iso(request.end)))
                            .set("hours", Json::from(request.hours));
                        row
                    })
                    .collect(),
            ),
        );

    let mut bot_list: Vec<String> = bots.iter().cloned().collect();
    bot_list.sort();
    let mut out = jobject();
    out.set("people", Json::Array(people))
        .set("response_benchmark", response_benchmark)
        .set("sentinel_wait", sentinel_wait)
        .set(
            "sentinels",
            Json::Array(sentinels.iter().map(|p| jstr(p.clone())).collect()),
        )
        .set(
            "bots_excluded",
            Json::Array(bot_list.into_iter().map(jstr).collect()),
        )
        .set("sentinel_after_peers", Json::from(court.sentinel_after_peers))
        .set("gate_aware_n", Json::from(data.gate_aware_n))
        .set(
            "never_excluded",
            {
                let mut block = jobject();
                block
                    .set("closed_prs", Json::from(data.never_closed))
                    .set("gate_not_open", Json::from(data.never_gate_closed));
                block
            },
        )
        .set(
            "reviewer_median_hours",
            jopt_float(court_median(&reviewer_values)),
        )
        .set("basis", jstr(RESPONSE_BASIS))
        .set("sentinel_lag_basis", jstr(SENTINEL_LAG_BASIS))
        .set(
            "hours_mode",
            jstr(if calendar.is_some() { "business" } else { "wall-clock" }),
        );
    out
}

// --------------------------------------------------------------------------- //
// queue_series
// --------------------------------------------------------------------------- //

struct Stream {
    id: String,
    role: &'static str,
    people: Vec<String>,
    wip: Vec<i64>,
    arrivals: Vec<i64>,
    completions: Vec<i64>,
    hours: f64,
    solo_hours: f64,
    count: i64,
    prs: HashSet<String>,
    served: HashSet<String>,
}

fn is_synthetic(name: &str) -> bool {
    SYNTHETIC.contains(&name)
}

fn queue_name(court: &Court, person: &str, pr: &crate::model::Pr) -> String {
    if is_synthetic(person) {
        return person.to_string();
    }
    if person == pr.actor {
        return String::from("author");
    }
    if court.sentinels.contains(person) {
        String::from("sentinel")
    } else {
        String::from("review")
    }
}

fn bisect_left(values: &[i64], target: i64) -> usize {
    values.partition_point(|value| *value < target)
}

pub fn series(
    court: &Court,
    sub: &Substrate,
    calendar: Option<&Calendar>,
    level: &str,
    window: (i64, i64),
    bucket_hours: Option<f64>,
) -> Result<Json, String> {
    if level != "person" && level != "queue" {
        return Err(format!("level must be 'queue' or 'person'"));
    }
    let (start, end) = window;
    let span_seconds = ((end - start) as f64) / 1e6;
    let span_hours = (span_seconds / 3600.0).max(1.0);
    let service_hours = raw_hours(calendar, None, start, end).max(1e-9);
    let bucket_hours = bucket_hours.unwrap_or_else(|| {
        if span_hours > 24.0 * 12.0 {
            24.0
        } else {
            (pyr(span_hours / 60.0, 1)).max(1.0)
        }
    });
    let buckets = ((span_hours / bucket_hours).floor() as i64 + 1).max(1);

    let mut by_id: HashMap<&str, &crate::model::Pr> = HashMap::new();
    for state in &court.prs {
        by_id.insert(state.pr.object_id.as_str(), &state.pr);
    }
    let mut streams: Vec<Stream> = Vec::new();
    let mut index: HashMap<String, usize> = HashMap::new();
    // analysis.ballcourt keeps `intervals` sorted by (start, object_id); the
    // queue fold sums in that order, so anything else drifts in the last bits
    // and can flip a one-decimal round at a half-way value.
    let mut measured: Vec<&Interval> = court
        .ordered()
        .filter(|interval| {
            interval.measured() && interval.start < end && interval.end > start
        })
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

    let midpoints: Vec<i64> = if measured.is_empty() {
        Vec::new()
    } else {
        (0..buckets)
            .map(|bucket| {
                start
                    + ((bucket as f64 + 0.5) * bucket_hours * 3.6e9).round() as i64
            })
            .collect()
    };
    let mut wip_diff: HashMap<String, Vec<i64>> = HashMap::new();

    for interval in &measured {
        let pr = match by_id.get(interval.object_id) {
            Some(pr) => *pr,
            None => continue,
        };
        let people: Vec<String> = if level == "person" {
            interval.holders()
        } else if interval.phase == "ci" {
            vec![CI.to_string()]
        } else {
            match interval.waited_on() {
                Some(person) => vec![person],
                None => Vec::new(),
            }
        };
        for person in people {
            if person.is_empty() {
                continue;
            }
            if level == "person" && court.bots.contains(&person) {
                continue;
            }
            let name = if level == "person" {
                person.clone()
            } else {
                queue_name(court, &person, pr)
            };
            let role = if is_synthetic(&name) {
                "synthetic"
            } else if court.sentinels.contains(&name) {
                "sentinel"
            } else {
                "person"
            };
            let stream_index = match index.get(&name) {
                Some(stream_index) => *stream_index,
                None => {
                    let stream_index = streams.len();
                    streams.push(Stream {
                        id: name.clone(),
                        role,
                        people: Vec::new(),
                        wip: vec![0; buckets as usize],
                        arrivals: vec![0; buckets as usize],
                        completions: vec![0; buckets as usize],
                        hours: 0.0,
                        solo_hours: 0.0,
                        count: 0,
                        prs: HashSet::new(),
                        served: HashSet::new(),
                    });
                    index.insert(name.clone(), stream_index);
                    stream_index
                }
            };
            let entry = &mut streams[stream_index];
            if level == "queue" && !is_synthetic(&person) {
                entry.people.push(person.clone());
            }
            let hours = interval.hours_for(&person);
            entry.hours += hours;
            if level == "person" && interval.solo() {
                entry.solo_hours += hours;
            }
            entry.count += 1;
            entry.prs.insert(interval.object_id.to_string());
            if !interval.open {
                entry.served.insert(interval.object_id.to_string());
            }
            for (stamp, series) in [
                (interval.start, &mut entry.arrivals),
                (interval.end, &mut entry.completions),
            ] {
                let bucket = (((stamp - start) as f64 / 1e6) / (bucket_hours * 3600.0)).floor() as i64;
                if bucket >= 0 && bucket < buckets {
                    series[bucket as usize] += 1;
                }
            }
            let diff = wip_diff
                .entry(name)
                .or_insert_with(|| vec![0; buckets as usize + 1]);
            let lo = bisect_left(&midpoints, interval.start);
            let hi = bisect_left(&midpoints, interval.end);
            if lo < hi {
                diff[lo] += 1;
                diff[hi] -= 1;
            }
        }
    }

    for (name, diff) in &wip_diff {
        if let Some(stream_index) = index.get(name) {
            let entry = &mut streams[*stream_index];
            let mut running = 0i64;
            for bucket in 0..buckets as usize {
                running += diff[bucket];
                entry.wip[bucket] = running;
            }
        }
    }

    let calendar_days = ((end - start) as f64 / 1e6) / 86400.0;
    let business_days = span_hours / BUSINESS_HOURS_PER_DAY;
    let mut all_hours: Vec<f64> = measured.iter().map(|interval| interval.hours()).collect();
    all_hours.sort_by(|left, right| left.partial_cmp(right).unwrap_or(std::cmp::Ordering::Equal));
    let baseline = if all_hours.is_empty() {
        0.0
    } else {
        all_hours[all_hours.len() / 2]
    };
    let mut person_means: Vec<f64> = streams
        .iter()
        .filter(|stream| stream.role != "synthetic" && !is_synthetic(&stream.id))
        .map(|stream| stream.hours / stream.prs.len().max(1) as f64)
        .collect();
    person_means.sort_by(|left, right| left.partial_cmp(right).unwrap_or(std::cmp::Ordering::Equal));
    let person_baseline = if person_means.is_empty() {
        0.0
    } else {
        person_means[person_means.len() / 2]
    };
    let level_baseline = if level == "person" { person_baseline } else { baseline };

    let mut out: Vec<Json> = Vec::new();
    for entry in &streams {
        let items = entry.prs.len() as i64;
        let mean_hours = if items > 0 { entry.hours / items as f64 } else { 0.0 };
        let mean_wip = entry.wip.iter().sum::<i64>() as f64 / entry.wip.len().max(1) as f64;
        let queue_length = entry.hours / service_hours;
        let served = entry.served.len() as f64;
        let per_day = if business_days != 0.0 { served / business_days } else { 0.0 };
        let diagnosis = if level == "person" && entry.role != "synthetic" {
            let threshold = person_baseline * 2.0;
            if mean_hours > threshold && queue_length >= 1.0 {
                "overloaded"
            } else if mean_hours > threshold {
                "slow"
            } else {
                "healthy"
            }
        } else if mean_hours > baseline * 1.25 && queue_length >= 1.0 {
            "overloaded"
        } else if mean_hours > baseline * 1.25 {
            "slow"
        } else if queue_length >= 2.0 {
            "overloaded"
        } else {
            "healthy"
        };
        let mut people: Vec<String> = entry.people.clone();
        people.sort();
        people.dedup();
        let mut summary = jobject();
        summary
            .set("mean_wip", Json::from(pyr(mean_wip, 2)))
            .set(
                "peak_wip",
                Json::from(entry.wip.iter().copied().max().unwrap_or(0)),
            )
            .set("mean_queue_length", Json::from(pyr(queue_length, 2)))
            .set("items", Json::from(items))
            .set("intervals", Json::from(entry.count))
            .set("hours", Json::from(pyr(entry.hours, 1)))
            .set("solo_hours", Json::from(pyr(entry.solo_hours, 1)))
            .set(
                "solo_share",
                if entry.hours > 0.0 {
                    Json::from(pyr(entry.solo_hours / entry.hours, 4))
                } else {
                    Json::Null
                },
            )
            .set("mean_wait_hours", Json::from(pyr(mean_hours, 1)))
            .set("throughput_per_day", Json::from(pyr(per_day, 2)))
            .set("diagnosis", jstr(diagnosis))
            .set("diagnosis_kind", jstr("queue-wait"))
            .set("prs", Json::from(items));
        let mut row = jobject();
        row.set("id", jstr(entry.id.clone()))
            .set("role", jstr(entry.role))
            .set("people", Json::Array(people.into_iter().map(jstr).collect()))
            .set(
                "wip",
                Json::Array(entry.wip.iter().map(|value| Json::from(*value)).collect()),
            )
            .set(
                "arrivals",
                Json::Array(entry.arrivals.iter().map(|value| Json::from(*value)).collect()),
            )
            .set(
                "completions",
                Json::Array(
                    entry
                        .completions
                        .iter()
                        .map(|value| Json::from(*value))
                        .collect(),
                ),
            )
            .set("summary", summary);
        out.push(row);
    }
    out.sort_by(|left, right| {
        let key = |row: &Json| -> (f64, String) {
            let mean = row
                .get("summary")
                .and_then(|summary| summary.get("mean_wait_hours"))
                .and_then(|value| value.as_f64())
                .unwrap_or(0.0);
            let id = match row.get("id") {
                Some(Json::String(text)) => text.clone(),
                _ => String::new(),
            };
            (-mean, id)
        };
        key(left)
            .0
            .partial_cmp(&key(right).0)
            .unwrap_or(std::cmp::Ordering::Equal)
            .then(key(left).1.cmp(&key(right).1))
    });

    let totals_items: i64 = out
        .iter()
        .map(|row| {
            row.get("summary")
                .and_then(|summary| summary.get("items"))
                .and_then(|value| value.as_i64())
                .unwrap_or(0)
        })
        .sum();
    let totals_hours: f64 = out
        .iter()
        .map(|row| {
            row.get("summary")
                .and_then(|summary| summary.get("hours"))
                .and_then(|value| value.as_f64())
                .unwrap_or(0.0)
        })
        .sum();
    let streams_len = out.len() as i64;

    let mut totals = jobject();
    totals
        .set("items", Json::from(totals_items))
        .set("hours", Json::from(pyr(totals_hours, 1)))
        .set("abandoned_hours", abandoned_hours)
        .set("streams", Json::from(streams_len));
    let mut window_json = jobject();
    window_json
        .set("start", jstr(metrics::iso(start)))
        .set("end", jstr(metrics::iso(end)))
        .set("days", Json::from(pyr(calendar_days, 1)))
        .set("service_hours", Json::from(pyr(service_hours, 1)));
    let mut bots: Vec<String> = court.bots.iter().cloned().collect();
    bots.sort();

    let response = response_times(court, sub, calendar, window);
    let mut payload = jobject();
    payload
        .set("ok", Json::from(true))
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
            "diagnosis_note",
            jstr(
                "queue wait, not calendar utilisation: 'overloaded' = long wait with a \
standing queue, 'slow' = long wait with little WIP. At people level a person is \
flagged only when their mean wait is more than twice the median person's mean — the \
per-request baseline is not the person cohort. Person-level mean wait is person-hours \
from 'added as reviewer' to the answer, so it includes the peer phase and is NOT the \
sentinel wait (Queue → response time: last peer answer → first response); the policy \
lab's 'busy' is calendar share, a third metric",
            ),
        )
        .set("diagnosis_kind", jstr("queue-wait"))
        .set("baseline_mean_wait_hours", Json::from(pyr(level_baseline, 1)))
        .set(
            "baseline_kind",
            jstr(if level == "person" {
                "median person mean wait; a flag needs > 2x this"
            } else {
                "median per-wait hours in the window; a flag needs > 1.25x this"
            }),
        )
        .set(
            "outlier_threshold_hours",
            Json::from(pyr(
                if level == "person" { person_baseline * 2.0 } else { baseline * 1.25 },
                2,
            )),
        )
        .set("level", jstr(level))
        .set(
            "hours_kind",
            jstr(if level == "person" { "person-hours" } else { "wait-hours" }),
        )
        .set("bots_excluded", Json::Array(bots.into_iter().map(jstr).collect()))
        .set(
            "hours_note",
            jstr(if level == "person" {
                "person-hours charge every concurrent holder; solo_hours is the part where \
that person was the only open ball"
            } else {
                "wait-hours count each wait once, under the role/queue that held it"
            }),
        )
        .set("window", window_json)
        .set("bucket_hours", Json::from(bucket_hours))
        .set("buckets", Json::from(buckets))
        .set("response", response)
        .set("streams", Json::Array(out))
        .set("totals", totals);
    Ok(payload)
}
