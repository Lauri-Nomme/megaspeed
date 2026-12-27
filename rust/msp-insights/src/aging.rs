//! analysis/aging.py, the part the rules read: the two self-calibrated
//! thresholds (`rule_thresholds`) and the cohorts behind them.
//!
//! The Aging page's own payload is not ported; this is the selection the stale
//! PR and sentinel-tail rules quote, so a rule and the tab cannot disagree
//! about a threshold.

use std::collections::{BTreeMap, HashMap};

use crate::calendar::Calendar;
use crate::cycle::raw_hours;
use crate::jira::JiraData;
use crate::json::*;
use crate::metrics::{self, pyr};
use crate::model::{Court, REVIEW};
use crate::substrate::Substrate;
use crate::stats;

/// Below this many finished items a percentile is noise.
pub const MIN_N: i64 = 20;
/// The fixed fallbacks the rules keep when a cohort is too small.
pub const FIXED_STALE_HOURS: f64 = 5.0 * crate::model::BUSINESS_HOURS_PER_DAY;
pub const FIXED_SENTINEL_TAIL_HOURS: f64 = 24.0;
pub const FIXED_MODE_ENV: &str = "MEGASPEED_AGING_THRESHOLDS";

pub const BASIS_REVIEW: &str = "hours with the ball in review over merged PRs \
(phase review, role-level once, team calendar)";
pub const BASIS_STAGE: &str = "completed stories' hours in the same workflow stage \
(entered → left), assignee's calendar";
const REVIEW_TIME: &str = "review_time";
const STORY_CYCLE: &str = "story_cycle";
const PR_CYCLE: &str = "pr_cycle";
const CYCLE: &str = "cycle";
const DEAD_BUSINESS_DAYS: f64 = 10.0;
const DEAD_HOURS: f64 = DEAD_BUSINESS_DAYS * crate::model::BUSINESS_HOURS_PER_DAY;
const STAGE_VIEWS: [&str; 5] = [
    "backlog",
    "ready",
    "in_progress",
    "in_review",
    "in_verification",
];
const LIVE_STATES: [&str; 2] = ["live", "unmerged"];
const BASIS_STORY_CYCLE: &str =
    "completed stories' created \u{2192} done, assignee's calendar";
const BASIS_PR_CYCLE: &str = "merged PRs' created \u{2192} merged, author's calendar";
const NOTE: &str = "An age is a censored duration \u{2014} the item has not finished yet; \
compare it with finished work, never add it to a cycle-time median. Ages are \
business hours on the holder's calendar; a person on vacation accrues none. \
Calendar days in brackets.";

/// analysis.aging.thresholds_mode: `self` (default) or `fixed`.
pub fn thresholds_mode() -> String {
    let raw = std::env::var(FIXED_MODE_ENV)
        .unwrap_or_default()
        .trim()
        .to_lowercase();
    if matches!(raw.as_str(), "fixed" | "constant" | "constants" | "old") {
        String::from("fixed")
    } else {
        String::from("self")
    }
}

/// analysis.aging._entry: one threshold chip.
fn entry(id: &str, label: &str, values: &[f64], basis: &str, with_p75: bool) -> Json {
    let n = values.len() as i64;
    let available = n >= MIN_N;
    let pick = |q: f64| -> Json {
        if available {
            jopt_float(stats::percentile_round(values, q))
        } else {
            Json::Null
        }
    };
    let mut out = jobject();
    out.set("p50", pick(0.50)).set("p85", pick(0.85)).set("p95", pick(0.95));
    if with_p75 {
        out.set("p75", pick(0.75));
    }
    out.set("id", jstr(id))
        .set("label", jstr(label))
        .set("unit", jstr("hours"))
        .set("n", Json::from(n))
        .set("min_n", Json::from(MIN_N))
        .set("available", Json::from(available))
        .set("source", jstr("self-calibrated"))
        .set("basis", jstr(basis))
        .set(
            "note",
            if available {
                Json::Null
            } else {
                jstr(format!(
                    "insufficient history: {n} finished item{} (needs {MIN_N}) — no \
                     percentile shown",
                    if n == 1 { "" } else { "s" }
                ))
            },
        );
    out
}

/// analysis.aging.review_hours: one merged PR's review wait.
fn review_hours(court: &Court, state: &crate::model::PrState) -> f64 {
    let mut total = 0.0;
    for interval in court.intervals_of(state) {
        if interval.ball != crate::model::REVIEW {
            continue;
        }
        if interval.phase == crate::model::REVIEW || !interval.measured() {
            total += interval.hours();
        }
    }
    pyr(total, 2)
}

/// analysis.aging.review_thresholds: the time-in-review cohort.
fn review_thresholds(court: &Court, window: (i64, i64)) -> Json {
    let mut values: Vec<f64> = Vec::new();
    for state in &court.prs {
        let pr = &state.pr;
        if pr.state != "merged" {
            continue;
        }
        let closed = match pr.closed_ts {
            Some(closed) => closed,
            None => continue,
        };
        if closed < window.0 || closed > window.1 {
            continue;
        }
        values.push(review_hours(court, state));
    }
    let mut block = entry(REVIEW_TIME, "Time in review", &values, BASIS_REVIEW, true);
    let p85 = stats::percentile_round(&values, 0.85);
    block.set(
        "source_label",
        match p85 {
            Some(hours) => jstr(format!(
                "p85 of {} merged PR{} ({} h)",
                values.len(),
                if values.len() == 1 { "" } else { "s" },
                metrics::py_g(hours)
            )),
            None => jstr("no merged PRs, no p85"),
        },
    );
    block
}

/// analysis.jira.segment_hours for one key: the ordered pair prices the span,
/// and a raw inversion is an empty segment.
pub fn segment_hours(
    calendar: Option<&Calendar>,
    cycle: &crate::cycle::Cycle,
    key: &str,
) -> Option<f64> {
    let (left, right) = crate::cycle::bounds_for(key);
    let raw1 = cycle.get(left);
    let raw2 = cycle.get(right);
    let t1 = cycle.ordered_of(left).or(raw1)?;
    let t2 = cycle.ordered_of(right).or(raw2)?;
    if let (Some(raw1), Some(raw2)) = (raw1, raw2) {
        if raw2 < raw1 {
            return Some(0.0);
        }
    }
    Some(pyr(raw_hours(calendar, cycle.person.as_deref(), t1, t2), 2))
}

/// analysis.jira.segment_cohort, for the one segment the thresholds read.
///
/// The Python prices all eleven segments of every story and keeps the dict; the
/// only consumer of this cohort is `review_rounds`, so the fold prices that one
/// (11x fewer calendar calls, same samples and order).
fn review_segment_cohort(
    court: &Court,
    sub: &Substrate,
    calendar: Option<&Calendar>,
    data: &JiraData,
) -> Vec<f64> {
    let mut out: Vec<f64> = Vec::new();
    for story in &data.stories {
        let cycle = match sub.cycle(court, data, story) {
            Some(cycle) => cycle,
            None => continue,
        };
        let begin = cycle.get("created");
        let done = cycle.get("done");
        match (begin, done) {
            (Some(begin), Some(done)) if done > begin => {}
            _ => continue,
        }
        if let Some(hours) = segment_hours(calendar, cycle, "review_rounds") {
            out.push(hours);
        }
    }
    out
}

/// The `pick` closure of `rule_thresholds`.
fn pick(
    entry: &Json,
    fixed_hours: f64,
    fixed_label: &str,
    cohort_label: &str,
    mode: &str,
) -> Json {
    let n = entry.get("n").and_then(|value| value.as_i64()).unwrap_or(0);
    let available = entry
        .get("available")
        .and_then(|value| value.as_bool())
        .unwrap_or(false);
    let p85 = entry.get("p85").cloned().unwrap_or(Json::Null);
    let mut out = jobject();
    if mode == "fixed" {
        out.set("threshold_hours", Json::from(fixed_hours))
            .set("available", Json::from(true))
            .set("n", Json::from(n))
            .set("min_n", Json::from(MIN_N))
            .set(
                "source",
                jstr(format!("fixed ({fixed_label}) by setting")),
            )
            .set("self_calibrated", p85);
        return out;
    }
    if available && !p85.is_null() {
        let hours = p85.as_f64().unwrap_or(0.0);
        out.set("threshold_hours", Json::from(hours))
            .set("available", Json::from(true))
            .set("n", Json::from(n))
            .set("min_n", Json::from(MIN_N))
            .set(
                "source",
                jstr(format!(
                    "p85 of {n} {cohort_label} ({} h)",
                    metrics::py_g(hours)
                )),
            )
            .set("self_calibrated", Json::from(hours));
        return out;
    }
    out.set("threshold_hours", Json::from(fixed_hours))
        .set("available", Json::from(false))
        .set("n", Json::from(n))
        .set("min_n", Json::from(MIN_N))
        .set(
            "source",
            jstr(format!(
                "fixed ({fixed_label}) — insufficient history: {n} finished item{} \
                 (needs {MIN_N})",
                if n == 1 { "" } else { "s" }
            )),
        )
        .set("self_calibrated", Json::Null);
    out
}

/// analysis.aging.rule_thresholds: the two rules' thresholds and their source.
///
/// `mode` is the caller's `?thresholds=` choice (`self`/`fixed`); `None` falls
/// back to `MEGASPEED_AGING_THRESHOLDS` like the Python's `mode or
/// thresholds_mode()`.
pub fn rule_thresholds(
    court: &Court,
    sub: &Substrate,
    calendar: Option<&Calendar>,
    data: &JiraData,
    window: (i64, i64),
    mode: Option<&str>,
) -> Json {
    let mode = match mode.filter(|value| !value.is_empty()) {
        Some(mode) => String::from(mode),
        None => thresholds_mode(),
    };
    let review = review_thresholds(court, window);
    let segment_values = review_segment_cohort(court, sub, calendar, data);
    let segment_entry = entry(
        "story_review_segment",
        "Story review segment",
        &segment_values,
        BASIS_STAGE,
        false,
    );
    let mut stale = pick(
        &review,
        FIXED_STALE_HOURS,
        "5 business days",
        "merged PRs",
        &mode,
    );
    let threshold_hours = stale
        .get("threshold_hours")
        .and_then(|value| value.as_f64())
        .unwrap_or(0.0);
    stale.set(
        "threshold_days",
        Json::from(pyr(
            threshold_hours / crate::model::BUSINESS_HOURS_PER_DAY,
            2,
        )),
    );
    let tail = pick(
        &segment_entry,
        FIXED_SENTINEL_TAIL_HOURS,
        "24 h",
        "completed stories' review segment",
        &mode,
    );
    let mut out = jobject();
    out.set("stale_prs", stale)
        .set("sentinel_tail", tail)
        .set("mode", Json::from(mode))
        .set("min_n", Json::from(MIN_N));
    let _ = (STORY_CYCLE, metrics::days_between);
    out
}

// --------------------------------------------------------------------------- #
// the payload (prd/59): thresholds, the in-flight rows, the chase feed
// --------------------------------------------------------------------------- #

/// analysis.aging._in_window.
fn in_window(stamp: Option<i64>, window: (i64, i64)) -> bool {
    match stamp {
        Some(stamp) => stamp >= window.0 && stamp <= window.1,
        None => false,
    }
}

/// analysis.aging.review_cohort: merged PRs merged in the window.
fn review_cohort(court: &Court, window: (i64, i64)) -> Vec<f64> {
    let mut out: Vec<f64> = Vec::new();
    for state in &court.prs {
        let pr = &state.pr;
        if pr.state != "merged" {
            continue;
        }
        let closed = match pr.closed_ts {
            Some(closed) => closed,
            None => continue,
        };
        if !in_window(Some(closed), window) {
            continue;
        }
        out.push(review_hours(court, state));
    }
    out
}

/// analysis.aging.pr_cycle_cohort: merged PRs' created -> merged hours.
fn pr_cycle_cohort(
    court: &Court,
    calendar: Option<&Calendar>,
    window: (i64, i64),
) -> Vec<f64> {
    let mut values: Vec<f64> = Vec::new();
    for state in &court.prs {
        let pr = &state.pr;
        if pr.state != "merged" {
            continue;
        }
        let closed = match pr.closed_ts {
            Some(closed) => closed,
            None => continue,
        };
        if !in_window(Some(closed), window) {
            continue;
        }
        if closed <= pr.created_ts {
            continue;
        }
        values.push(pyr(
            raw_hours(calendar, Some(pr.actor.as_str()), pr.created_ts, closed),
            2,
        ));
    }
    values
}

/// analysis.aging.story_cycle_cohort: completed stories' cycle hours.
pub(crate) fn story_cycle_cohort(
    court: &Court,
    sub: &Substrate,
    calendar: Option<&Calendar>,
    data: &JiraData,
    window: (i64, i64),
) -> Vec<(String, f64, i64)> {
    let mut rows: Vec<(String, f64, i64)> = Vec::new();
    for story in &data.stories {
        let cycle = match sub.cycle(court, data, story) {
            Some(cycle) => cycle,
            None => continue,
        };
        let begin = cycle.get("created");
        let done = cycle.get("done");
        let (begin, done) = match (begin, done) {
            (Some(begin), Some(done)) if done > begin => (begin, done),
            _ => continue,
        };
        if !in_window(Some(done), window) {
            continue;
        }
        rows.push((
            story.key.clone(),
            pyr(
                raw_hours(calendar, story.actor.as_deref(), begin, done),
                2,
            ),
            done,
        ));
    }
    rows
}

/// analysis.aging.stage_events: `[(ts, stage)]`, ordered by the stamp.
fn stage_events(story: &crate::jira::Story) -> Vec<(i64, &'static str)> {
    let mut rows: Vec<(i64, &'static str)> = Vec::new();
    for event in story.events.iter().filter(|event| event.activity == "status_changed") {
        let stage = crate::jira::normalize_stage(event.attr_str("to_status"));
        rows.push((event.ts, stage));
    }
    rows.sort_by_key(|row| row.0);
    rows
}

/// analysis.aging.stage_clock: the story's current stage and when it entered.
fn stage_clock(story: &crate::jira::Story) -> (Option<&'static str>, Option<i64>) {
    match stage_events(story).last() {
        Some((stamp, stage)) => (Some(*stage), Some(*stamp)),
        None => (None, None),
    }
}

/// analysis.aging.stage_cohort: `stage -> [hours]`, one sample per visit.
fn stage_cohort(
    court: &Court,
    sub: &Substrate,
    calendar: Option<&Calendar>,
    data: &JiraData,
    window: (i64, i64),
) -> BTreeMap<String, Vec<f64>> {
    let mut out: BTreeMap<String, Vec<f64>> = BTreeMap::new();
    for story in &data.stories {
        let cycle = match sub.cycle(court, data, story) {
            Some(cycle) => cycle,
            None => continue,
        };
        let done = match cycle.get("done") {
            Some(done) => done,
            None => continue,
        };
        if !in_window(Some(done), window) {
            continue;
        }
        let events = stage_events(story);
        if events.is_empty() {
            continue;
        }
        for (index, (stamp, stage)) in events.iter().enumerate() {
            let end = match events.get(index + 1) {
                Some((next, _)) => *next,
                None => done,
            };
            if end <= *stamp {
                continue;
            }
            out.entry(String::from(*stage)).or_default().push(pyr(
                raw_hours(calendar, story.actor.as_deref(), *stamp, end),
                2,
            ));
        }
    }
    out
}

/// analysis.aging.pr_cycle_thresholds.
fn pr_cycle_thresholds(
    court: &Court,
    calendar: Option<&Calendar>,
    window: (i64, i64),
) -> Json {
    let values = pr_cycle_cohort(court, calendar, window);
    let mut block = entry(PR_CYCLE, "PR cycle", &values, BASIS_PR_CYCLE, false);
    let available = block
        .get("available")
        .and_then(|value| value.as_bool())
        .unwrap_or(false);
    let p85 = block.get("p85").and_then(|value| value.as_f64()).unwrap_or(0.0);
    block.set(
        "source_label",
        if available {
            jstr(format!(
                "p85 of {} merged PRs ({} h)",
                values.len(),
                metrics::py_g(p85)
            ))
        } else {
            jstr("no p85 (cohort too small)")
        },
    );
    block
}

/// analysis.aging.story_thresholds: the cycle plus every measured stage.
///
/// The two cohorts are the payload's own (`in_flight` derives them again in the
/// Python); they are priced once and handed in.
fn story_thresholds(
    cycle_values: &[f64],
    stage_cohorts: &BTreeMap<String, Vec<f64>>,
) -> BTreeMap<String, Json> {
    let mut blocks: BTreeMap<String, Json> = BTreeMap::new();
    let mut cycle = entry(
        STORY_CYCLE,
        "Story cycle",
        cycle_values,
        BASIS_STORY_CYCLE,
        false,
    );
    let available = cycle
        .get("available")
        .and_then(|value| value.as_bool())
        .unwrap_or(false);
    let p85 = cycle.get("p85").and_then(|value| value.as_f64()).unwrap_or(0.0);
    cycle.set(
        "source_label",
        if available {
            jstr(format!(
                "p85 of {} completed stories ({} h)",
                cycle_values.len(),
                metrics::py_g(p85)
            ))
        } else {
            jstr("no p85 (cohort too small)")
        },
    );
    blocks.insert(String::from(STORY_CYCLE), cycle);
    for (stage, values) in stage_cohorts {
        let key = format!("stage:{stage}");
        let mut block = entry(
            &key,
            &format!("Time in {}", stage.replace('_', " ")),
            values,
            BASIS_STAGE,
            false,
        );
        block.set("stage", jstr(stage));
        let available = block
            .get("available")
            .and_then(|value| value.as_bool())
            .unwrap_or(false);
        let p85 = block.get("p85").and_then(|value| value.as_f64()).unwrap_or(0.0);
        block.set(
            "source_label",
            if available {
                jstr(format!(
                    "p85 of {} completed stories ({} h)",
                    values.len(),
                    metrics::py_g(p85)
                ))
            } else {
                jstr("no p85 (cohort too small)")
            },
        );
        blocks.insert(key, block);
    }
    blocks
}

/// analysis.aging.normalize_mode.
fn normalize_mode(mode: &str) -> &'static str {
    if mode.trim().to_lowercase() == "fixed" {
        "fixed"
    } else {
        "self"
    }
}

/// analysis.aging.apply_mode: replace the p85 with the fixed constant when the
/// reader asks for the old constants; the distribution keeps its measurement.
fn apply_mode(block: Option<&Json>, key: &str, mode: &str) -> Option<Json> {
    let block = block?;
    if normalize_mode(mode) != "fixed" {
        return Some(block.clone());
    }
    let mut out = block.clone();
    let p85 = block.get("p85").cloned().unwrap_or(Json::Null);
    out.set("self_calibrated_p85", p85);
    out.set("source", jstr("fixed"));
    let fixed = match key {
        REVIEW_TIME => Some(FIXED_STALE_HOURS),
        "stage:in_review" => Some(FIXED_SENTINEL_TAIL_HOURS),
        _ => None,
    };
    match fixed {
        Some(fixed) => {
            out.set("p85", Json::from(fixed));
            out.set("source_label", jstr(format!("fixed ({} h)", metrics::py_g(fixed))));
        }
        None => {
            out.set(
                "source_label",
                jstr("self-calibrated (no fixed constant for this cohort)"),
            );
        }
    }
    Some(out)
}

/// analysis.aging.band_for: the band of one age (half-open; p85 is `aging`).
fn band_for(age_hours: Option<f64>, block: Option<&Json>) -> &'static str {
    let age_hours = match age_hours {
        Some(age_hours) => age_hours,
        None => return "insufficient",
    };
    let block = match block {
        Some(block) => block,
        None => return "insufficient",
    };
    if !block
        .get("available")
        .and_then(|value| value.as_bool())
        .unwrap_or(false)
    {
        return "insufficient";
    }
    let p50 = block.get("p50").and_then(|value| value.as_f64());
    let p85 = block.get("p85").and_then(|value| value.as_f64());
    let p95 = block.get("p95").and_then(|value| value.as_f64());
    let (p50, p85, p95) = match (p50, p85, p95) {
        (Some(p50), Some(p85), Some(p95)) => (p50, p85, p95),
        _ => return "insufficient",
    };
    if age_hours < p50 {
        return "normal";
    }
    if age_hours < p85 {
        return "watch";
    }
    if age_hours < p95 {
        return "aging";
    }
    "very_old"
}

/// analysis.aging.rank_pct: the share of the cohort <= the value, 4 decimals.
fn rank_pct(age_hours: Option<f64>, values: &[f64]) -> Option<f64> {
    let age_hours = age_hours?;
    if values.is_empty() {
        return None;
    }
    let below = values.iter().filter(|value| **value <= age_hours).count();
    Some(pyr(below as f64 / values.len() as f64, 4))
}

/// analysis.aging._last_human_event: the last human event on the story or any
/// of its PRs; bot sweeps and worklogs do not count.
fn last_human_event(court: &Court, story: &crate::jira::Story) -> Option<i64> {
    let counts = |actor: &str, activity: &str| {
        !actor.is_empty() && !court.bots.contains(actor) && activity != "worklogged"
    };
    let mut stamps: Vec<i64> = story
        .events
        .iter()
        .filter(|event| counts(&event.actor, &event.activity))
        .map(|event| event.ts)
        .collect();
    for index in &story.prs {
        let state = &court.prs[*index];
        if !court.bots.contains(&state.pr.actor) {
            stamps.push(state.pr.created_ts);
        }
        stamps.extend(
            state
                .events
                .iter()
                .filter(|event| counts(event.actor, event.activity))
                .map(|event| event.ts),
        );
    }
    stamps.into_iter().max()
}

/// analysis.aging.liveness: `live` · `unmerged` · `dead` · `unobserved`.
struct Liveness {
    state: &'static str,
    last_human: Option<i64>,
    reason: Option<&'static str>,
}

fn liveness(
    court: &Court,
    calendar: Option<&Calendar>,
    story: &crate::jira::Story,
    done: bool,
) -> Liveness {
    let open_prs = story
        .prs
        .iter()
        .any(|index| court.prs[*index].pr.closed_ts.is_none());
    let last = last_human_event(court, story);
    let age = last.map(|last| pyr(raw_hours(calendar, None, last, court.snapshot), 2));
    if open_prs {
        if done {
            return Liveness {
                state: "unmerged",
                last_human: last,
                reason: Some("the ticket is Done in Jira while a PR is still open"),
            };
        }
        return Liveness {
            state: "live",
            last_human: last,
            reason: None,
        };
    }
    match age {
        Some(age) if age < DEAD_HOURS => Liveness {
            state: "unobserved",
            last_human: last,
            reason: Some("no open PR, but a human acted recently — the tail is unmeasured"),
        },
        _ => Liveness {
            state: "dead",
            last_human: last,
            reason: Some(
                "no open PR and no human event for 10 business days — abandoned work, not a slow review",
            ),
        },
    }
}

/// analysis.aging._holder_block: who holds the item now, role-labelled.
fn holder_block(
    court: &Court,
    states: &[&crate::model::PrState],
    hours: Option<f64>,
    story: Option<&crate::jira::Story>,
) -> Vec<Json> {
    let mut people: BTreeMap<String, String> = BTreeMap::new();
    let mut queue: Option<crate::delivery::Attribution> = None;
    for state in states {
        let latest = court.intervals_of(state).last();
        let attribution = crate::delivery::attribution(
            latest,
            Some(state.pr.actor.as_str()),
            &court.sentinels,
            &court.bots,
        );
        if attribution.queue && queue.is_none() {
            queue = Some(attribution);
            continue;
        }
        for (person, role) in attribution.people {
            people.insert(person, role);
        }
    }
    if people.is_empty() {
        if let Some(actor) = story.and_then(|story| story.actor.as_deref()) {
            if !actor.is_empty() {
                people.insert(actor.to_string(), String::from("owner"));
            }
        }
    }
    if people.is_empty() {
        if let Some(queue) = queue {
            // A queue is not a person: the role stays empty so the cell prints
            // the live queue's own words ("review queue"), as Delivery does.
            let mut row = jobject();
            row.set("person", jstr(queue.label))
                .set("role", jstr(""))
                .set("hours", jopt_float(hours))
                .set("queue", Json::from(true));
            return vec![row];
        }
    }
    people
        .into_iter()
        .map(|(person, role)| {
            let mut row = jobject();
            row.set("person", jstr(person))
                .set("role", jstr(role))
                .set("hours", jopt_float(hours));
            row
        })
        .collect()
}

/// analysis.aging._active_in_window: did the item move inside the window?
fn active_in_window(
    created: Option<i64>,
    entered: Option<i64>,
    last_human: Option<i64>,
    window: (i64, i64),
) -> bool {
    [created, entered, last_human]
        .into_iter()
        .flatten()
        .any(|stamp| stamp >= window.0)
}

/// analysis.aging._story_rows.
fn story_rows(
    court: &Court,
    sub: &Substrate,
    calendar: Option<&Calendar>,
    data: &JiraData,
    stage: Option<&str>,
    window: (i64, i64),
    outside_window: &mut i64,
) -> Vec<Json> {
    let cycle_stage = stage.map(|stage| matches!(stage, CYCLE | STORY_CYCLE)).unwrap_or(true);
    let done = crate::jira::done_keys(data);
    let mut rows: Vec<Json> = Vec::new();
    for story in &data.stories {
        let cycle = match sub.cycle(court, data, story) {
            Some(cycle) => cycle,
            None => continue,
        };
        if cycle.get("done").is_some() {
            continue;
        }
        let created = cycle.get("created").or_else(|| story.start());
        let (current_stage, entered_stage) = stage_clock(story);
        let entered = if cycle_stage {
            created
        } else {
            let wanted = stage.unwrap_or("");
            if current_stage != Some(wanted) || entered_stage.is_none() {
                continue;
            }
            entered_stage
        };
        let entered = match entered {
            Some(entered) if entered <= court.snapshot => entered,
            _ => continue,
        };
        let open_states: Vec<&crate::model::PrState> = story
            .prs
            .iter()
            .map(|index| &court.prs[*index])
            .filter(|state| state.pr.closed_ts.is_none())
            .collect();
        let status = liveness(court, calendar, story, done.contains(&story.key));
        if !active_in_window(created, Some(entered), status.last_human, window) {
            *outside_window += 1;
            continue;
        }
        let age = pyr(
            raw_hours(calendar, story.actor.as_deref(), entered, court.snapshot),
            2,
        );
        let basis = if cycle_stage {
            BASIS_STORY_CYCLE
        } else {
            BASIS_STAGE
        };
        let mut row = jobject();
        row.set("kind", jstr("story"))
            .set("object_id", jstr(&story.object_id))
            .set("ticket", jstr(&story.key))
            .set("key", jstr(&story.key))
            .set("pr", Json::Null)
            .set(
                "stage",
                jstr(current_stage.map(String::from).unwrap_or_else(|| String::from(CYCLE))),
            )
            .set("entered", jstr(metrics::iso(entered)))
            .set("age_hours", Json::from(age))
            .set(
                "calendar_days",
                Json::from(
                    ((court.snapshot - entered) / 86_400_000_000i64).max(0),
                ),
            )
            .set("live", jstr(status.state))
            .set("reason", jopt_str(status.reason))
            .set("last_human", jopt_str(status.last_human.map(metrics::iso)))
            .set(
                "open_prs",
                Json::Array(
                    open_states
                        .iter()
                        .map(|state| jstr(&state.pr.object_id))
                        .collect(),
                ),
            )
            .set("holder", Json::Array(holder_block(court, &open_states, Some(age), Some(story))))
            .set("dependents", Json::from(0i64))
            .set("unobserved", Json::from(status.state == "unobserved"))
            .set("href", jstr(format!("#ticket/{}", story.key)))
            .set("basis", jstr(basis));
        rows.push(row);
    }
    rows
}

/// analysis.aging._pr_rows.
pub(crate) fn pr_rows(
    court: &Court,
    sub: &Substrate,
    calendar: Option<&Calendar>,
    data: Option<&JiraData>,
    stage: Option<&str>,
) -> Vec<Json> {
    let done = match data {
        Some(data) => crate::jira::done_keys(data),
        None => std::collections::BTreeSet::new(),
    };
    let stories: HashMap<&str, &crate::jira::Story> = match data {
        Some(data) => data
            .stories
            .iter()
            .map(|story| (story.key.as_str(), story))
            .collect(),
        None => HashMap::new(),
    };
    let (kind_by_key, state_by_key) = match data {
        Some(data) => crate::jira::ticket_maps(data),
        None => (HashMap::new(), HashMap::new()),
    };
    let delivery_window = (
        court.snapshot - 90 * 86_400_000_000i64,
        court.snapshot,
    );
    let delivery = crate::delivery::delivery_list(
        court,
        sub,
        calendar,
        &done,
        &crate::delivery::DeliveryQuery {
            window: delivery_window,
            stale_business_days: crate::delivery::STALE_BUSINESS_DAYS,
            person: None,
            direction: "owes",
        },
    );
    let mut by_id: HashMap<&str, &Json> = HashMap::new();
    if let Some(Json::Array(items)) = delivery.get("rows") {
        for row in items {
            if let Some(Json::String(object_id)) = row.get("object_id") {
                by_id.insert(object_id.as_str(), row);
            }
        }
    }
    let review_stage = match stage {
        None => true,
        Some(stage) => stage == REVIEW,
    };
    let mut rows: Vec<Json> = Vec::new();
    for state in &court.prs {
        let pr = &state.pr;
        if pr.closed_ts.is_some() {
            continue;
        }
        let (entered, age, basis) = if review_stage {
            let entered = court
                .intervals_of(state)
                .iter()
                .find(|interval| interval.ball == REVIEW)
                .map(|interval| interval.start);
            (entered, review_hours(court, state), BASIS_REVIEW)
        } else {
            let age = pyr(
                raw_hours(calendar, Some(pr.actor.as_str()), pr.created_ts, court.snapshot),
                2,
            );
            (Some(pr.created_ts), age, BASIS_PR_CYCLE)
        };
        let entered = match entered {
            Some(entered) if entered <= court.snapshot => entered,
            _ => continue,
        };
        let meta = by_id.get(pr.object_id.as_str()).copied();
        let ticket = crate::jira::primary_ticket(&pr.ticket_keys, &kind_by_key, &state_by_key);
        let story = ticket.as_deref().and_then(|ticket| stories.get(ticket).copied());
        let status = match story {
            Some(story) => liveness(court, calendar, story, done.contains(&story.key)),
            None => Liveness {
                state: "live",
                last_human: None,
                reason: None,
            },
        };
        // A PR row is never "dead": it is open, so it stays chasable.
        let status = if status.state == "unobserved" {
            Liveness {
                state: "live",
                last_human: status.last_human,
                reason: status.reason,
            }
        } else {
            status
        };
        let dependents = meta
            .and_then(|meta| meta.get("dependents"))
            .and_then(|value| value.as_i64())
            .unwrap_or(0);
        let unobserved = opt_bool(meta.and_then(|meta| meta.get("unobserved")));
        let repo_short = pr.repo.rsplit('/').next().unwrap_or(&pr.repo);
        let mut row = jobject();
        row.set("kind", jstr("pr"))
            .set("object_id", jstr(&pr.object_id))
            .set("ticket", jopt_str(ticket.clone()))
            .set("key", jopt_str(ticket.clone()))
            .set("pr", jstr(format!("#{}", pr.pr_id)))
            .set("repo", jstr(&pr.repo))
            .set("repo_short", jstr(repo_short))
            .set(
                "stage",
                jstr(if review_stage { REVIEW } else { CYCLE }),
            )
            .set("entered", jstr(metrics::iso(entered)))
            .set("age_hours", jopt_float(Some(age)))
            .set(
                "calendar_days",
                Json::from(
                    ((court.snapshot - entered) / 86_400_000_000i64).max(0),
                ),
            )
            .set("live", jstr(status.state))
            .set("reason", jopt_str(status.reason))
            .set("last_human", jopt_str(status.last_human.map(metrics::iso)))
            .set("open_prs", Json::Array(vec![jstr(&pr.object_id)]))
            .set(
                "holder",
                Json::Array(holder_block(court, &[state], Some(age), None)),
            )
            .set("dependents", Json::from(dependents))
            .set("unobserved", Json::from(unobserved))
            .set(
                "waiting_since",
                meta.and_then(|meta| meta.get("waiting_since"))
                    .cloned()
                    .unwrap_or(Json::Null),
            )
            .set(
                "waiting_hours",
                meta.and_then(|meta| meta.get("waiting_hours"))
                    .cloned()
                    .unwrap_or(Json::Null),
            )
            .set(
                "href",
                jopt_str(ticket.map(|ticket| format!("#ticket/{ticket}"))),
            )
            .set("basis", jstr(basis));
        rows.push(row);
    }
    rows
}

/// analysis.aging.chase_order: live rows in the aging/very-old bands, ranked by
/// the removable wait.
fn chase_order(rows: &[Json]) -> Vec<Json> {
    let mut ranked: Vec<Json> = rows
        .iter()
        .filter(|row| matches!(opt_text(row.get("live")), Some(live) if LIVE_STATES.contains(&live)))
        .filter(|row| matches!(opt_text(row.get("band")), Some(band) if band == "aging" || band == "very_old"))
        .cloned()
        .collect();
    ranked.sort_by(|left, right| {
        let number = |row: &Json, key: &str| opt_num(row.get(key)).unwrap_or(0.0);
        let int = |row: &Json, key: &str| {
            row.get(key).and_then(|value| value.as_i64()).unwrap_or(0) as f64
        };
        number(right, "hours_at_risk")
            .partial_cmp(&number(left, "hours_at_risk"))
            .unwrap_or(std::cmp::Ordering::Equal)
            .then(
                int(right, "dependents")
                    .partial_cmp(&int(left, "dependents"))
                    .unwrap_or(std::cmp::Ordering::Equal),
            )
            .then(
                number(right, "age_hours")
                    .partial_cmp(&number(left, "age_hours"))
                    .unwrap_or(std::cmp::Ordering::Equal),
            )
            .then(
                opt_text(left.get("object_id"))
                    .unwrap_or_default()
                    .cmp(opt_text(right.get("object_id")).unwrap_or_default()),
            )
    });
    ranked
}

/// analysis.aging.replan: the rows with no live PR (close or re-plan them).
fn replan(rows: &[Json]) -> Vec<Json> {
    let mut abandoned: Vec<Json> = rows
        .iter()
        .filter(|row| {
            matches!(opt_text(row.get("live")), Some(live) if live == "dead" || live == "unobserved")
        })
        .filter(|row| {
            !matches!(row.get("open_prs"), Some(Json::Array(open)) if !open.is_empty())
        })
        .cloned()
        .collect();
    abandoned.sort_by(|left, right| {
        let number = |row: &Json, key: &str| opt_num(row.get(key)).unwrap_or(0.0);
        number(right, "age_hours")
            .partial_cmp(&number(left, "age_hours"))
            .unwrap_or(std::cmp::Ordering::Equal)
            .then(
                opt_text(left.get("object_id"))
                    .unwrap_or_default()
                    .cmp(opt_text(right.get("object_id")).unwrap_or_default()),
            )
    });
    abandoned
}

/// analysis.aging.stages_for: the stage options this store can answer.
fn stages_for(
    kind: &str,
    measured: &BTreeMap<String, Vec<f64>>,
) -> Vec<String> {
    if kind == "pr" {
        return vec![String::from(REVIEW), String::from(CYCLE)];
    }
    let mut stages: Vec<String> = vec![String::from(CYCLE)];
    for stage in STAGE_VIEWS {
        if measured.get(stage).map(|values| !values.is_empty()).unwrap_or(false) {
            stages.push(String::from(stage));
        }
    }
    stages
}

/// analysis.aging.hidden_note: how many rows the window/`only` filter hid.
fn hidden_note(outside_window: i64, no_live_pr: i64) -> Option<String> {
    let total = outside_window + no_live_pr;
    if total <= 0 {
        return None;
    }
    if total == 1 {
        let reason = if outside_window > 0 {
            "is outside this window"
        } else {
            "has no live PR"
        };
        return Some(format!("1 open item {reason} — see re-plan"));
    }
    let reason = if outside_window > 0 && no_live_pr > 0 {
        "are outside this window or have no live PR"
    } else if outside_window > 0 {
        "are outside this window"
    } else {
        "have no live PR"
    };
    Some(format!("{total} open items {reason} — see re-plan"))
}

/// Why the payload refused. `invalid` marks the arguments the Python raises a
/// `ValueError` for (an unknown kind/stage), so the seam can surface a 400
/// instead of a generic failure.
pub struct Refused {
    pub message: String,
    pub invalid: bool,
}

impl Refused {
    fn invalid(message: String) -> Refused {
        Refused {
            message,
            invalid: true,
        }
    }
}

impl From<String> for Refused {
    fn from(message: String) -> Self {
        Refused {
            message,
            invalid: false,
        }
    }
}

/// The aging route's query parameters (`GET /api/aging`).
#[derive(Clone, Copy)]
pub struct Query<'a> {
    pub kind: &'a str,
    pub stage: Option<&'a str>,
    pub only: &'a str,
    pub limit: Option<i64>,
    pub mode: Option<&'a str>,
}

/// analysis.aging.payload: `GET /api/aging`.
pub fn payload(
    court: &Court,
    sub: &Substrate,
    calendar: Option<&Calendar>,
    data: &JiraData,
    window: (i64, i64),
    query: &Query<'_>,
) -> Result<Json, Refused> {
    let Query {
        kind,
        stage,
        only,
        limit,
        mode,
    } = *query;
    if kind != "story" && kind != "pr" {
        return Err(Refused::invalid(format!(
            "unknown kind '{kind}': kind must be one of story, pr"
        )));
    }
    let mode = mode
        .map(String::from)
        .unwrap_or_else(thresholds_mode);
    // story_stages is offered whatever cohort is on screen, so the stage map
    // is built for both kinds (as the Python does).
    let stage_cohorts = stage_cohort(court, sub, calendar, data, window);
    let stages = stages_for(kind, &stage_cohorts);
    if let Some(stage) = stage {
        if !stages.iter().any(|known| known.as_str() == stage) {
            return Err(Refused::invalid(format!(
                "unknown stage '{stage}': stage must be one of {}",
                stages.join(", ")
            )));
        }
    }

    // One threshold set, shared by the rows and the page (the Python derives
    // them twice, `in_flight` and the payload).
    let mut blocks: BTreeMap<String, Json> = BTreeMap::new();
    let mut values: BTreeMap<String, Vec<f64>> = BTreeMap::new();
    let mut outside_window = 0i64;
    let mut rows: Vec<Json>;
    let block_key: String;
    if kind == "story" {
        let cycle_values: Vec<f64> = story_cycle_cohort(court, sub, calendar, data, window)
            .into_iter()
            .map(|row| row.1)
            .collect();
        blocks = story_thresholds(&cycle_values, &stage_cohorts);
        values.insert(String::from(STORY_CYCLE), cycle_values);
        for (name, cohort) in &stage_cohorts {
            values.insert(format!("stage:{name}"), cohort.clone());
        }
        rows = story_rows(
            court,
            sub,
            calendar,
            data,
            stage,
            window,
            &mut outside_window,
        );
        block_key = match stage {
            Some(stage) if !matches!(stage, CYCLE | STORY_CYCLE) => {
                format!("stage:{stage}")
            }
            _ => String::from(STORY_CYCLE),
        };
    } else {
        blocks.insert(
            String::from(REVIEW_TIME),
            review_thresholds(court, window),
        );
        blocks.insert(
            String::from(PR_CYCLE),
            pr_cycle_thresholds(court, calendar, window),
        );
        values.insert(String::from(REVIEW_TIME), review_cohort(court, window));
        values.insert(
            String::from(PR_CYCLE),
            pr_cycle_cohort(court, calendar, window),
        );
        rows = pr_rows(court, sub, calendar, Some(data), stage);
        block_key = String::from(if stage == Some(REVIEW) || stage.is_none() {
            REVIEW_TIME
        } else {
            PR_CYCLE
        });
    }
    // The band fields belong to the row set `in_flight` returns: they are set
    // before `only`, the limit and the two feeds select from it.
    let mut block = apply_mode(blocks.get(&block_key), &block_key, &mode);
    let block_available = block
        .as_ref()
        .map(|block| {
            block
                .get("available")
                .and_then(|value| value.as_bool())
                .unwrap_or(false)
        })
        .unwrap_or(false);
    if !block_available && block.is_none() {
        block = Some(entry(&block_key, &block_key, &[], BASIS_STAGE, false));
    }
    let cohort: Vec<f64> = values.get(&block_key).cloned().unwrap_or_default();
    let p85 = block
        .as_ref()
        .and_then(|block| block.get("p85"))
        .and_then(|value| value.as_f64());
    for row in rows.iter_mut() {
        let age = opt_num(row.get("age_hours"));
        row.set("band", jstr(band_for(age, block.as_ref())));
        row.set("cohort_n", Json::from(cohort.len() as i64));
        row.set("rank_pct", jopt_float(rank_pct(age, &cohort)));
        let multiple = match (p85, age) {
            (Some(p85), Some(age)) if p85 != 0.0 => Some(pyr(age / p85, 2)),
            _ => None,
        };
        row.set("multiple", jopt_float(multiple));
        let p85 = p85.filter(|p85| *p85 != 0.0);
        let risk = match (age, p85) {
            (Some(age), Some(p85)) => pyr((age - p85).max(0.0), 2),
            _ => 0.0,
        };
        row.set("hours_at_risk", Json::from(risk));
        row.set(
            "threshold_id",
            block
                .as_ref()
                .and_then(|block| block.get("id"))
                .cloned()
                .unwrap_or(Json::Null),
        );
    }

    let in_window = rows.len() as i64;
    let window_rows = rows.clone();
    if only == "live" {
        rows.retain(|row| {
            matches!(opt_text(row.get("live")), Some(live) if LIVE_STATES.contains(&live))
        });
    }
    let all_rows = rows.clone();
    let no_live_pr = (in_window - all_rows.len() as i64).max(0);
    if let Some(limit) = limit {
        if limit > 0 {
            rows.truncate(limit as usize);
        }
    }
    let chase = chase_order(&all_rows);
    let abandoned = replan(&window_rows);

    let p50 = block
        .as_ref()
        .and_then(|block| block.get("p50"))
        .and_then(|value| value.as_f64());
    let count = |band: &str| {
        all_rows
            .iter()
            .filter(|row| opt_text(row.get("band")) == Some(band))
            .count() as i64
    };
    let live_n = all_rows
        .iter()
        .filter(|row| {
            matches!(opt_text(row.get("live")), Some(live) if LIVE_STATES.contains(&live))
        })
        .count() as i64;
    let dead_n = all_rows
        .iter()
        .filter(|row| opt_text(row.get("live")) == Some("dead"))
        .count() as i64;
    let over_p50 = all_rows
        .iter()
        .filter(|row| {
            p50.map(|p50| opt_num(row.get("age_hours")).map(|age| age >= p50).unwrap_or(false))
                .unwrap_or(false)
        })
        .count() as i64;
    let unmerged = {
        let done = crate::jira::done_keys(data);
        if done.is_empty() {
            0
        } else {
            all_rows
                .iter()
                .filter(|row| {
                    opt_text(row.get("kind")) == Some("pr")
                        && opt_text(row.get("ticket"))
                            .map(|ticket| done.contains(ticket))
                            .unwrap_or(false)
                })
                .count() as i64
        }
    };
    // Python: `round(sum(...), 2)` over a list, and an empty sum is the int 0.
    let hours_at_risk = if chase.is_empty() {
        Json::from(0i64)
    } else {
        Json::from(pyr(
            chase
                .iter()
                .map(|row| opt_num(row.get("hours_at_risk")).unwrap_or(0.0))
                .sum::<f64>(),
            2,
        ))
    };
    let review = blocks
        .get(REVIEW_TIME)
        .cloned()
        .unwrap_or_else(|| review_thresholds(court, window));
    let threshold_source = match block.as_ref() {
        Some(block) => match opt_text(block.get("source_label")) {
            Some(label) => jstr(label),
            None => block.get("note").cloned().unwrap_or(Json::Null),
        },
        None => Json::Null,
    };
    let threshold_hours = block
        .as_ref()
        .and_then(|block| block.get("p85"))
        .cloned()
        .unwrap_or(Json::Null);

    let order: Vec<String> = if kind == "story" {
        let mut order = vec![String::from(STORY_CYCLE)];
        for stage in &stages {
            if stage != CYCLE {
                order.push(format!("stage:{stage}"));
            }
        }
        order
    } else {
        vec![String::from(REVIEW_TIME), String::from(PR_CYCLE)]
    };
    let thresholds: Vec<Json> = order
        .iter()
        .filter_map(|key| {
            blocks
                .get(key)
                .and_then(|block| apply_mode(Some(block), key, &mode))
        })
        .collect();

    let mut out = jobject();
    out.set("ok", Json::from(true))
        .set("as_of", jstr(metrics::iso(court.snapshot)))
        .set("hours_mode", jstr(court.hours_mode()))
        .set(
            "calendar_id",
            jstr(match calendar {
                Some(calendar) => calendar.calendar_id(),
                None => String::from("none"),
            }),
        )
        .set("kind", jstr(kind))
        .set(
            "stage",
            jstr(stage
                .map(String::from)
                .unwrap_or_else(|| {
                    String::from(if kind == "pr" { REVIEW } else { STORY_CYCLE })
                })),
        )
        .set("only", jstr(only))
        .set(
            "window",
            {
                let mut value = jobject();
                value
                    .set("start", jstr(metrics::iso(window.0)))
                    .set("end", jstr(metrics::iso(window.1)));
                value
            },
        )
        .set("thresholds", Json::Array(thresholds))
        .set("active_threshold", jstr(&block_key))
        .set("rows", Json::Array(rows))
        .set(
            "counts",
            {
                let mut counts = jobject();
                counts
                    .set("open", Json::from(all_rows.len() as i64))
                    .set("live", Json::from(live_n))
                    .set("dead", Json::from(dead_n))
                    .set("no_live_pr", Json::from(abandoned.len() as i64))
                    .set("over_p50", Json::from(over_p50))
                    .set("over_p85", Json::from(count("aging") + count("very_old")))
                    .set("over_p95", Json::from(count("very_old")))
                    .set("insufficient", Json::from(count("insufficient")))
                    .set("chase", Json::from(chase.len() as i64))
                    .set("min_n", Json::from(MIN_N))
                    .set("unmerged", Json::from(unmerged));
                counts
            },
        )
        .set(
            "hidden",
            {
                let mut hidden = jobject();
                hidden
                    .set("outside_window", Json::from(outside_window))
                    .set("no_live_pr", Json::from(no_live_pr))
                    .set("total", Json::from(outside_window + no_live_pr))
                    .set("note", jopt_str(hidden_note(outside_window, no_live_pr)));
                hidden
            },
        )
        .set(
            "review_p75",
            {
                let mut value = jobject();
                value
                    .set("value", review.get("p75").cloned().unwrap_or(Json::Null))
                    .set("p50", review.get("p50").cloned().unwrap_or(Json::Null))
                    .set("p85", review.get("p85").cloned().unwrap_or(Json::Null))
                    .set("p95", review.get("p95").cloned().unwrap_or(Json::Null))
                    .set("n", review.get("n").cloned().unwrap_or(Json::Null))
                    .set("min_n", review.get("min_n").cloned().unwrap_or(Json::Null))
                    .set(
                        "available",
                        review.get("available").cloned().unwrap_or(Json::Null),
                    )
                    .set(
                        "basis",
                        jstr("holder-priced time in review (the ball clock, role-level once)"),
                    )
                    .set("note", review.get("note").cloned().unwrap_or(Json::Null));
                value
            },
        )
        .set(
            "feed",
            {
                let mut feed = jobject();
                feed.set(
                    "chase",
                    Json::Array(
                        chase
                            .iter()
                            .map(|row| {
                                row.get("object_id").cloned().unwrap_or(Json::Null)
                            })
                            .collect(),
                    ),
                )
                .set(
                    "items",
                    Json::Array(
                        chase
                            .iter()
                            .map(|row| {
                                let mut item = jobject();
                                item.set(
                                    "object_id",
                                    row.get("object_id").cloned().unwrap_or(Json::Null),
                                )
                                .set("kind", row.get("kind").cloned().unwrap_or(Json::Null))
                                .set("ticket", row.get("ticket").cloned().unwrap_or(Json::Null))
                                .set("pr", row.get("pr").cloned().unwrap_or(Json::Null))
                                .set(
                                    "age_hours",
                                    row.get("age_hours").cloned().unwrap_or(Json::Null),
                                )
                                .set("band", row.get("band").cloned().unwrap_or(Json::Null))
                                .set("holder", row.get("holder").cloned().unwrap_or(Json::Null))
                                .set(
                                    "hours_at_risk",
                                    row.get("hours_at_risk").cloned().unwrap_or(Json::Null),
                                )
                                .set("href", row.get("href").cloned().unwrap_or(Json::Null))
                                .set(
                                    "dependents",
                                    row.get("dependents").cloned().unwrap_or(Json::Null),
                                );
                                item
                            })
                            .collect(),
                    ),
                )
                .set("hours_at_risk", hours_at_risk)
                .set("threshold_source", threshold_source)
                .set("threshold_hours", threshold_hours)
                .set(
                    "replan",
                    Json::Array(
                        abandoned
                            .iter()
                            .map(|row| {
                                let mut item = jobject();
                                item.set(
                                    "object_id",
                                    row.get("object_id").cloned().unwrap_or(Json::Null),
                                )
                                .set("kind", row.get("kind").cloned().unwrap_or(Json::Null))
                                .set("ticket", row.get("ticket").cloned().unwrap_or(Json::Null))
                                .set("pr", row.get("pr").cloned().unwrap_or(Json::Null))
                                .set(
                                    "age_hours",
                                    row.get("age_hours").cloned().unwrap_or(Json::Null),
                                )
                                .set("reason", row.get("reason").cloned().unwrap_or(Json::Null))
                                .set("holder", row.get("holder").cloned().unwrap_or(Json::Null))
                                .set("live", row.get("live").cloned().unwrap_or(Json::Null))
                                .set("href", row.get("href").cloned().unwrap_or(Json::Null));
                                item
                            })
                            .collect(),
                    ),
                )
                .set(
                    "basis",
                    jstr("chase = live items older than the p85 of finished work; \
hours at risk = age − p85; dead rows are listed under replan"),
                );
                feed
            },
        )
        .set(
            "stages",
            Json::Array(stages.iter().cloned().map(Json::from).collect()),
        )
        .set(
            "story_stages",
            Json::Array(
                stages_for("story", &stage_cohorts)
                    .into_iter()
                    .map(Json::from)
                    .collect(),
            ),
        )
        .set("min_n", Json::from(MIN_N))
        .set(
            "bands",
            Json::Array(
                ["normal", "watch", "aging", "very_old", "insufficient"]
                    .iter()
                    .map(|band| jstr(*band))
                    .collect(),
            ),
        )
        .set(
            "band_labels",
            {
                let mut labels = jobject();
                for (band, label) in [
                    ("normal", "normal"),
                    ("watch", "watch"),
                    ("aging", "aging"),
                    ("very_old", "very old"),
                    ("insufficient", "insufficient history"),
                ] {
                    labels.set(band, jstr(label));
                }
                labels
            },
        )
        .set("note", jstr(NOTE))
        .set(
            "basis",
            jstr("percentiles are nearest-rank on the sorted cohort (index = round(q × (n − 1))); \
ages are business hours on the holder's calendar; one clock per row"),
        );
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::model::Court;

    fn block_with(mode: Option<&str>) -> Json {
        let court = Court {
            snapshot: 1_000,
            ..Court::default()
        };
        let data = JiraData {
            stories: Vec::new(),
            epic_rows: Vec::new(),
            sprint_rows: Vec::new(),
            sprints: 0,
            epics: 0,
            epic_states: BTreeMap::new(),
            events: 0,
            note: None,
        };
        let sub = Substrate::build(&court, (0, 1_000), Some(&data));
        rule_thresholds(&court, &sub, None, &data, (0, 1_000), mode)
    }

    /// The query-param mode reaches the threshold block without the env var,
    /// and the default mode still reads `MEGASPEED_AGING_THRESHOLDS`.
    #[test]
    fn mode_parameter_selects_fixed_or_self() {
        let fixed = block_with(Some("fixed"));
        assert_eq!(get_text(&fixed, "mode"), Some("fixed"));
        let stale = at(&fixed, "stale_prs");
        assert_eq!(stale.get("threshold_hours").and_then(Json::as_f64), Some(40.0));
        assert_eq!(stale.get("available").and_then(Json::as_bool), Some(true));
        assert_eq!(
            get_text(stale, "source"),
            Some("fixed (5 business days) by setting")
        );
        let tail = at(&fixed, "sentinel_tail");
        assert_eq!(tail.get("threshold_hours").and_then(Json::as_f64), Some(24.0));

        let self_mode = block_with(Some("self"));
        assert_eq!(get_text(&self_mode, "mode"), Some("self"));
        let stale = at(&self_mode, "stale_prs");
        assert_eq!(stale.get("threshold_hours").and_then(Json::as_f64), Some(40.0));
        assert_eq!(stale.get("available").and_then(Json::as_bool), Some(false));
        assert!(get_text(stale, "source").unwrap().contains("insufficient history"));
    }

    #[test]
    fn no_mode_falls_back_to_the_setting() {
        let expected = thresholds_mode();
        let block = block_with(None);
        assert_eq!(get_text(&block, "mode"), Some(expected.as_str()));
        let blank = block_with(Some(""));
        assert_eq!(get_text(&blank, "mode"), Some(expected.as_str()));
    }
}
