//! analysis.jira.sprints: the sprint lens (prd/26 P6) — bands, scope and
//! carry-over — plus the at-risk forecast (prd/52).
//!
//! The membership/outcome facts are `sprint::SprintFacts` (one derivation
//! shared with `sprint_delivery`, `carry_over` and the portfolio); the bands are
//! built once here and read by both this payload and `sprint_portfolio`, so the
//! route and the digest cannot disagree about a sprint's scope.

use std::collections::{BTreeMap, BTreeSet, HashMap};

use crate::calendar::Calendar;
use crate::cycle::raw_hours;
use crate::jira::{JiraData, SprintRow, Story, StoryEvent};
use crate::json::*;
use crate::metrics::{self, py_g, pyr};
use crate::model::Court;
use crate::sprint::{self, SprintFacts};

/// analysis.jira.SPRINT_SCOPE_CREEP_GRACE: an add more than a day after the
/// start is scope creep, not planning jitter.
const SCOPE_CREEP_GRACE: i64 = 86_400_000_000;
/// analysis.jira.CARRY_OVER_SHARE_TARGET.
const CARRY_OVER_SHARE_TARGET: f64 = 0.10;

const RISK_REASONS: [(&str, &str); 4] = [
    ("done-but-unmerged", "Done in Jira, PR unmerged"),
    ("stuck-on", "stuck on a person"),
    ("approved-unmerged", "approved but never merged"),
    ("no-live-pr", "no live PR"),
];

fn risk_order(reason: &str) -> usize {
    RISK_REASONS
        .iter()
        .position(|(name, _label)| *name == reason)
        .unwrap_or(RISK_REASONS.len())
}

fn risk_label(reason: &str) -> &'static str {
    RISK_REASONS
        .iter()
        .find(|(name, _label)| *name == reason)
        .map(|(_name, label)| *label)
        .unwrap_or("no live PR")
}

/// analysis.jira._share: a 4-decimal share, 0.0 when the whole is zero.
pub fn share(part: f64, whole: f64) -> f64 {
    if whole == 0.0 {
        0.0
    } else {
        pyr(part / whole, 4)
    }
}

/// analysis.jira.sprint_label, from the number the store parsed.
pub fn sprint_label(sprint_no: Option<i64>, sprint_id: i64) -> String {
    match sprint_no {
        Some(number) if number >= 0 => format!("S{number}"),
        _ => format!("S{sprint_id}"),
    }
}

/// analysis.jira._sprint_id: `SPRINT:PROJ#3` -> `3`.
pub fn sprint_id_of(object_id: &str) -> Option<i64> {
    object_id
        .split_once('#')
        .and_then(|(_head, rest)| rest.parse::<i64>().ok())
}

/// analysis.jira.event_sprint_id: the attribute, else the SPRINT object link.
fn event_sprint_id(event: &StoryEvent) -> Option<i64> {
    if let Some(sid) = event.attr_i64("sprint_id") {
        return Some(sid);
    }
    for linked in &event.sprints {
        if let Some(found) = sprint_id_of(linked) {
            return Some(found);
        }
    }
    None
}

/// analysis.jira._sprint_datetime: an ISO instant, or a date-only plan at
/// 16:00 (the store's convention for a sprint's planned end).
pub fn parse_sprint_time(text: Option<&str>) -> Option<i64> {
    let text = text?.trim();
    if text.is_empty() {
        return None;
    }
    if text.len() == 10 {
        if let Ok(date) = chrono::NaiveDate::parse_from_str(text, "%Y-%m-%d") {
            return Some(date.and_hms_opt(16, 0, 0)?.and_utc().timestamp_micros());
        }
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

/// One sprint band, with every field the lens and the portfolio read.
#[derive(Clone, Default)]
pub struct Band {
    pub sprint_id: i64,
    pub sprint_no: Option<i64>,
    pub label: String,
    pub dateless: bool,
    pub object_id: Option<String>,
    pub state: Option<String>,
    pub start: Option<i64>,
    pub end: Option<i64>,
    pub planned_end: Option<String>,
    pub goal_class: Option<String>,
    pub open: bool,
    pub closed: bool,
    pub date_known: bool,
    pub dates_known: bool,
    pub state_known: bool,
    pub band_start: Option<i64>,
    pub band_end: Option<i64>,
    pub days: Option<f64>,
    pub planned_days: Option<f64>,
    pub length_outlier: bool,
    pub length_note: Option<String>,
    pub note: Option<String>,
    pub stories: Vec<String>,
    pub current_stories: Vec<String>,
    pub carried_in: Vec<String>,
    pub carried_out: Vec<String>,
    pub added_after_start_stories: Vec<String>,
    pub committed_stories: Vec<String>,
    pub adopted_stories: Vec<String>,
    pub committed_points: i64,
    pub adopted_points: i64,
    pub points: i64,
    pub done_points: i64,
    pub done: i64,
    pub done_by_end: i64,
    pub unmerged: i64,
    pub done_late: i64,
    pub never_done: i64,
    pub late_points: i64,
    pub never_points: i64,
    pub unmerged_points: i64,
    pub late_hours: f64,
    pub open_stories: i64,
    pub story_count: i64,
    pub current_count: i64,
    pub added_after_start: i64,
    pub added_after_start_share: f64,
    pub committed: i64,
    pub adopted: i64,
    pub committed_share: f64,
    pub done_share: f64,
    pub on_time: bool,
    pub window_done: i64,
    pub window_points: i64,
    pub window_carry_in: i64,
    pub window_carry_in_points: i64,
    pub window_own: i64,
}

impl Band {
    fn empty(sprint: Option<&SprintRow>, sid: i64, snapshot: i64, facts: &SprintFacts) -> Band {
        let start = sprint.and_then(|row| row.start);
        let end = sprint.and_then(|row| row.end);
        let state = sprint.and_then(|row| row.state.clone());
        let future = state.as_deref() == Some("future")
            || start.map(|start| start > snapshot).unwrap_or(false);
        let band_start = start;
        // prd/68 F-02: a future sprint's band is its plan, never start →
        // snapshot; a dateless sprint has no band at all.
        let band_end = match start {
            None => None,
            Some(start) => match end {
                Some(end) => Some(end),
                None if future => sprint
                    .and_then(|row| parse_sprint_time(row.planned_end.as_deref()))
                    .filter(|planned| *planned > start),
                None => Some(snapshot),
            },
        };
        Band {
            sprint_id: sid,
            sprint_no: sprint.and_then(|row| row.sprint_no),
            label: sprint_label(sprint.and_then(|row| row.sprint_no), sid),
            dateless: start.is_none(),
            object_id: sprint.map(|row| row.object_id.clone()),
            state: state.clone(),
            start,
            end,
            planned_end: sprint.and_then(|row| row.planned_end.clone()),
            goal_class: sprint.and_then(|row| row.goal_class.clone()),
            open: sprint.is_some() && end.is_none() && state.as_deref() != Some("future"),
            closed: facts.closed(sid),
            date_known: start.is_some() && end.is_some(),
            dates_known: band_start.is_some() && band_end.is_some(),
            state_known: state.is_some(),
            band_start,
            band_end,
            days: match (band_start, band_end) {
                (Some(low), Some(high)) if high > low => {
                    Some(pyr((high - low) as f64 / 1e6 / 86400.0, 1))
                }
                _ => None,
            },
            ..Band::default()
        }
    }

    pub fn to_json(&self) -> Json {
        let mut out = jobject();
        out.set("sprint_id", Json::from(self.sprint_id))
            .set("sprint_no", jopt_int(self.sprint_no))
            .set("label", jstr(&self.label))
            .set("dateless", Json::from(self.dateless))
            .set("object_id", jopt_str(self.object_id.clone()))
            .set("state", jopt_str(self.state.clone()))
            .set("start", jopt_str(self.start.map(metrics::iso)))
            .set("end", jopt_str(self.end.map(metrics::iso)))
            .set("planned_end", jopt_str(self.planned_end.clone()))
            .set("goal_class", jopt_str(self.goal_class.clone()))
            .set("open", Json::from(self.open))
            .set("closed", Json::from(self.closed))
            .set("date_known", Json::from(self.date_known))
            .set("dates_known", Json::from(self.dates_known))
            .set("state_known", Json::from(self.state_known))
            .set("band_start", jopt_str(self.band_start.map(metrics::iso)))
            .set("band_end", jopt_str(self.band_end.map(metrics::iso)))
            .set("days", jopt_float(self.days))
            .set("planned_days", jopt_float(self.planned_days))
            .set("length_outlier", Json::from(self.length_outlier))
            .set("length_note", jopt_str(self.length_note.clone()))
            .set(
                "stories",
                Json::Array(self.stories.iter().cloned().map(Json::from).collect()),
            )
            .set(
                "current_stories",
                Json::Array(self.current_stories.iter().cloned().map(Json::from).collect()),
            )
            .set(
                "carried_in",
                Json::Array(self.carried_in.iter().cloned().map(Json::from).collect()),
            )
            .set(
                "carried_out",
                Json::Array(self.carried_out.iter().cloned().map(Json::from).collect()),
            )
            .set(
                "added_after_start_stories",
                Json::Array(
                    self.added_after_start_stories
                        .iter()
                        .cloned()
                        .map(Json::from)
                        .collect(),
                ),
            )
            .set(
                "committed_stories",
                Json::Array(self.committed_stories.iter().cloned().map(Json::from).collect()),
            )
            .set(
                "adopted_stories",
                Json::Array(self.adopted_stories.iter().cloned().map(Json::from).collect()),
            )
            .set("committed_points", Json::from(self.committed_points))
            .set("adopted_points", Json::from(self.adopted_points))
            .set("points", Json::from(self.points))
            .set("done_points", Json::from(self.done_points))
            .set("done", Json::from(self.done))
            .set("done_by_end", Json::from(self.done_by_end))
            .set("unmerged", Json::from(self.unmerged))
            .set("done_late", Json::from(self.done_late))
            .set("never_done", Json::from(self.never_done))
            .set("late_points", Json::from(self.late_points))
            .set("never_points", Json::from(self.never_points))
            .set("unmerged_points", Json::from(self.unmerged_points))
            .set("late_hours", Json::from(self.late_hours))
            .set("open_stories", Json::from(self.open_stories))
            .set("story_count", Json::from(self.story_count))
            .set("current_count", Json::from(self.current_count))
            .set("added_after_start", Json::from(self.added_after_start))
            .set(
                "added_after_start_share",
                Json::from(self.added_after_start_share),
            )
            .set("committed", Json::from(self.committed))
            .set("adopted", Json::from(self.adopted))
            .set("committed_share", Json::from(self.committed_share))
            .set("done_share", Json::from(self.done_share))
            .set("on_time", Json::from(self.on_time))
            .set("window_done", Json::from(self.window_done))
            .set("window_points", Json::from(self.window_points))
            .set("window_carry_in", Json::from(self.window_carry_in))
            .set(
                "window_carry_in_points",
                Json::from(self.window_carry_in_points),
            )
            .set("window_own", Json::from(self.window_own));
        if let Some(note) = &self.note {
            out.set("note", jstr(note));
        }
        out
    }
}

/// analysis.jira.sprints' bands: the scope counters, the finalised fields and
/// the length outliers. One build, read by the lens and the portfolio.
pub fn bands(
    court: &Court,
    calendar: Option<&Calendar>,
    data: &JiraData,
    facts: &SprintFacts,
) -> Vec<Band> {
    let snapshot = court.snapshot;
    let mut rows: BTreeMap<i64, Band> = BTreeMap::new();
    for sprint in &data.sprint_rows {
        if let Some(sid) = sprint.id {
            rows.insert(sid, Band::empty(Some(sprint), sid, snapshot, facts));
        }
    }
    let by_key: HashMap<&str, &Story> = data
        .stories
        .iter()
        .map(|story| (story.key.as_str(), story))
        .collect();
    // In store order: the per-band float sums (late_hours) accumulate in the
    // order the Python walks `data.stories`, so the last bits — and a rounded
    // half-way value — cannot drift.
    for story in &data.stories {
        let key = &story.key;
        let membership = match facts.memberships.get(key) {
            Some(membership) => membership,
            None => continue,
        };
        let outcome = match facts.outcomes.get(key) {
            Some(outcome) => outcome,
            None => continue,
        };
        for (index, sid) in membership.sprints.iter().enumerate() {
            let known = rows.contains_key(sid);
            let row = if known {
                rows.get_mut(sid).unwrap()
            } else {
                // a membership for a sprint object the store did not keep:
                // still a fact, reported without a band
                let mut fresh = Band::empty(None, *sid, snapshot, facts);
                fresh.note = Some(String::from(
                    "no SPRINT object carries this id; the membership event does",
                ));
                rows.insert(*sid, fresh);
                rows.get_mut(sid).unwrap()
            };
            row.stories.push(key.clone());
            if membership.current == Some(*sid) {
                row.current_stories.push(key.clone());
            }
            let points = story.points.unwrap_or(0);
            if sprint::added_at_start(story, *sid, facts) {
                row.committed_stories.push(key.clone());
                row.committed_points += points;
            } else {
                row.adopted_stories.push(key.clone());
                row.adopted_points += points;
            }
            // prd/42 M5: an add after the sprint's measured start, without the
            // `at_start` marker, is scope added mid-sprint.
            let band_start = facts.index.get(sid).and_then(|sprint| sprint.start);
            for event in story.of("sprint_added") {
                if event_sprint_id(event) != Some(*sid) {
                    continue;
                }
                if !event.attributes.at_start.unwrap_or(false)
                    && band_start
                        .map(|start| event.ts > start + SCOPE_CREEP_GRACE)
                        .unwrap_or(false)
                    && !row.added_after_start_stories.contains(key)
                {
                    row.added_after_start_stories.push(key.clone());
                }
            }
            let verdict = outcome.outcomes.get(sid).copied().unwrap_or("unknown");
            row.points += points;
            match verdict {
                "by_end" if !outcome.delivered => {
                    row.unmerged += 1;
                    row.unmerged_points += points;
                }
                "by_end" => {
                    row.done += 1;
                    row.done_by_end += 1;
                    row.done_points += points;
                }
                "late" => {
                    row.done_late += 1;
                    row.late_points += points;
                    if let (Some(done), Some(start)) =
                        (outcome.done_at, facts.boundaries.get(sid).copied().flatten())
                    {
                        if done > start {
                            row.late_hours +=
                                raw_hours(calendar, story.actor.as_deref(), start, done);
                        }
                    }
                }
                "never" => {
                    row.never_done += 1;
                    row.never_points += points;
                    row.open_stories += 1;
                }
                _ => {}
            }
            if matches!(verdict, "late" | "never") && facts.closed(*sid) {
                row.carried_out.push(key.clone());
            }
            if index > 0 {
                let previous = membership.sprints[index - 1];
                let previous_verdict =
                    outcome.outcomes.get(&previous).copied().unwrap_or("unknown");
                if facts.closed(previous) && matches!(previous_verdict, "late" | "never") {
                    row.carried_in.push(key.clone());
                }
            }
        }
    }

    let mut ordered: Vec<Band> = rows.into_values().collect();
    ordered.sort_by_key(|band| {
        (
            band.start.map(metrics::iso).unwrap_or_else(|| String::from("9999")),
            band.sprint_id,
        )
    });
    for row in ordered.iter_mut() {
        row.stories.sort();
        row.current_stories.sort();
        row.carried_in.sort();
        row.carried_out.sort();
        row.story_count = row.stories.len() as i64;
        row.current_count = row.current_stories.len() as i64;
        // prd/68 F-02: a future placeholder with no stories is not a band.
        if row.state.as_deref() == Some("future") && row.story_count == 0 {
            row.band_start = None;
            row.band_end = None;
            row.dates_known = false;
            row.days = None;
        }
        row.added_after_start_stories.sort();
        row.added_after_start = row.added_after_start_stories.len() as i64;
        row.added_after_start_share =
            share(row.added_after_start as f64, row.story_count as f64);
        row.committed_stories.sort();
        row.adopted_stories.sort();
        row.committed = row.committed_stories.len() as i64;
        row.adopted = row.adopted_stories.len() as i64;
        row.committed_share = share(row.committed as f64, row.story_count as f64);
        let committed = row.done_by_end + row.done_late + row.never_done + row.unmerged;
        row.done_share = share(row.done_by_end as f64, committed as f64);
        row.on_time = committed > 0 && row.done_by_end == committed;
        row.late_hours = pyr(row.late_hours, 2);
        // prd/63 V-A9/V-C3: the sprint *window's* velocity, beside the
        // membership verdict.
        if let (Some(window_start), Some(window_end)) = (row.start, row.band_end.or(row.end)) {
            for story in &data.stories {
                let done_at = match facts.outcomes.get(&story.key).and_then(|o| o.done_at) {
                    Some(done_at) => done_at,
                    None => continue,
                };
                if !(window_start < done_at && done_at <= window_end) {
                    continue;
                }
                let story_points = story.points.unwrap_or(0);
                row.window_done += 1;
                row.window_points += story_points;
                let member = facts
                    .memberships
                    .get(&story.key)
                    .map(|membership| membership.sprints.contains(&row.sprint_id))
                    .unwrap_or(false);
                if !member {
                    row.window_carry_in += 1;
                    row.window_carry_in_points += story_points;
                }
            }
        }
        row.window_own = row.window_done - row.window_carry_in;
    }
    flag_lengths(&mut ordered);
    ordered
}

/// analysis.jira._flag_sprint_lengths: a sprint whose *plan* is an outlier.
fn flag_lengths(rows: &mut [Band]) {
    for row in rows.iter_mut() {
        row.planned_days = match (row.start, parse_sprint_time(row.planned_end.as_deref())) {
            (Some(start), Some(planned)) if planned > start => {
                Some(pyr((planned - start) as f64 / 1e6 / 86400.0, 1))
            }
            _ => None,
        };
    }
    let lengths: Vec<f64> = rows.iter().filter_map(|row| row.planned_days).collect();
    for row in rows.iter_mut() {
        let days = row.planned_days;
        let mut others: Vec<f64> = lengths
            .iter()
            .copied()
            .filter(|value| Some(*value) != days)
            .collect();
        others.sort_by(|left, right| left.partial_cmp(right).unwrap_or(std::cmp::Ordering::Equal));
        if others.len() >= 2 {
            let middle = others.len() / 2;
            let median = if others.len() % 2 == 1 {
                others[middle]
            } else {
                pyr((others[middle - 1] + others[middle]) / 2.0, 1)
            };
            if median > 0.0
                && days
                    .map(|days| days >= 1.5 * median && days - median >= 5.0)
                    .unwrap_or(false)
            {
                let days = days.unwrap_or(0.0);
                row.length_outlier = true;
                row.length_note = Some(format!(
                    "planned {} calendar days vs {}–{} for the other sprints — \
its delivery share is not comparable",
                    py_g(days),
                    py_g(others[0]),
                    py_g(others[others.len() - 1]),
                ));
                continue;
            }
        }
        row.length_outlier = false;
        row.length_note = None;
    }
}

/// analysis.jira._dateless_gap.
fn dateless_gap(bands: &[Band]) -> Json {
    let dateless = bands.iter().filter(|band| band.dateless).count();
    if dateless == 0 {
        return Json::Array(Vec::new());
    }
    let mut gap = jobject();
    gap.set("field", jstr("sprint_dates")).set(
        "why",
        jstr(format!(
            "{dateless} of the store's {} sprint bands are referenced by stories \
but carry no dates (and no number); they cannot be placed in a window, so they \
are listed only when no `days` window is asked for",
            bands.len()
        )),
    );
    Json::Array(vec![gap])
}

// --------------------------------------------------------------------------- #
// prd/52: the active sprint's forecast
// --------------------------------------------------------------------------- #
fn latest_interval<'a>(
    court: &'a Court,
    state: &'a crate::model::PrState,
) -> Option<&'a crate::model::Interval> {
    court.intervals_of(state).last()
}

fn pr_holders(court: &Court, state: &crate::model::PrState) -> Vec<String> {
    let latest = match latest_interval(court, state) {
        Some(latest) => latest,
        None => return Vec::new(),
    };
    let mut holders: BTreeSet<String> = latest
        .pending_all
        .iter()
        .map(|person| person.to_string())
        .collect();
    let author = &state.pr.actor;
    if latest.author_open && !author.is_empty() && !court.bots.contains(author) {
        holders.insert(author.clone());
    }
    holders.into_iter().collect()
}

fn pr_wait(
    court: &Court,
    calendar: Option<&Calendar>,
    state: &crate::model::PrState,
) -> (Option<f64>, Option<i64>) {
    let latest = match latest_interval(court, state) {
        Some(latest) => latest,
        None => return (None, None),
    };
    if state.pr.closed_ts.is_some() {
        return (None, None);
    }
    let end = court.snapshot;
    let start = latest.start;
    if end <= start {
        return (None, None);
    }
    (
        Some(pyr(
            raw_hours(calendar, latest.owner().as_deref(), start, end),
            2,
        )),
        Some(start),
    )
}

fn approved_wait(
    court: &Court,
    calendar: Option<&Calendar>,
    state: &crate::model::PrState,
) -> (Option<f64>, Option<i64>) {
    let approvals: Vec<i64> = state
        .events
        .iter()
        .filter(|event| event.activity == "pr_approved")
        .map(|event| event.ts)
        .collect();
    if approvals.is_empty() {
        return (None, None);
    }
    let start = approvals.into_iter().max().unwrap_or(0);
    let end = state.pr.closed_ts.unwrap_or(court.snapshot);
    if end <= start {
        return (None, Some(start));
    }
    (
        Some(pyr(
            raw_hours(calendar, Some(state.pr.actor.as_str()), start, end),
            2,
        )),
        Some(start),
    )
}

/// analysis.jira._risk_row: classify one not-delivered story of the sprint.
fn risk_row(court: &Court, calendar: Option<&Calendar>, story: &Story, done: Option<i64>) -> Json {
    let prs: Vec<&crate::model::PrState> =
        story.prs.iter().map(|index| &court.prs[*index]).collect();
    let live: Vec<&crate::model::PrState> = prs
        .iter()
        .copied()
        .filter(|state| state.pr.closed_ts.is_none())
        .collect();
    let mut approved_unmerged: Vec<&crate::model::PrState> = Vec::new();
    for state in &prs {
        if state.pr.state == "merged" {
            continue;
        }
        let latest = match latest_interval(court, state) {
            Some(latest) => latest,
            None => continue,
        };
        if latest.roster.is_empty() {
            continue;
        }
        let approved: BTreeSet<&str> = latest.approved.iter().copied().collect();
        let roster: BTreeSet<&str> = latest.roster.iter().copied().collect();
        if !approved.is_empty() && approved == roster {
            approved_unmerged.push(state);
        }
    }

    struct Progress {
        number: i64,
        state: String,
        open: bool,
        waiting: Option<f64>,
        who: Vec<String>,
        opened: String,
        json: Json,
    }
    let mut progress: Vec<Progress> = Vec::new();
    for state in &prs {
        let latest = latest_interval(court, state);
        let (wait, since) = pr_wait(court, calendar, state);
        let short = state.pr.repo.rsplit('/').next().unwrap_or(&state.pr.repo);
        let who = if state.pr.closed_ts.is_none() {
            pr_holders(court, state)
        } else {
            Vec::new()
        };
        let mut approved: Vec<String> = latest
            .map(|latest| latest.approved.iter().map(|p| p.to_string()).collect())
            .unwrap_or_default();
        approved.sort();
        let mut roster: Vec<String> = latest
            .map(|latest| latest.roster.iter().map(|p| p.to_string()).collect())
            .unwrap_or_default();
        roster.sort();
        let opened = metrics::iso(state.pr.created_ts);
        let mut row = jobject();
        row.set("object_id", jstr(&state.pr.object_id))
            .set("number", Json::from(state.pr.pr_id))
            .set("repo", jstr(&state.pr.repo))
            .set("repo_short", jstr(short))
            .set("state", jstr(&state.pr.state))
            .set("open", Json::from(state.pr.closed_ts.is_none()))
            .set("author", jstr(&state.pr.actor))
            .set("opened", jstr(&opened))
            .set(
                "who",
                Json::Array(who.iter().cloned().map(Json::from).collect()),
            )
            .set("waiting_hours", jopt_float(wait))
            .set("waiting_since", jopt_str(since.map(metrics::iso)))
            .set(
                "approved",
                Json::Array(approved.iter().cloned().map(Json::from).collect()),
            )
            .set(
                "roster",
                Json::Array(roster.iter().cloned().map(Json::from).collect()),
            )
            .set(
                "last_event",
                jopt_str(state.events.last().map(|event| metrics::iso(event.ts))),
            );
        progress.push(Progress {
            number: state.pr.pr_id,
            state: state.pr.state.clone(),
            open: state.pr.closed_ts.is_none(),
            waiting: wait,
            who,
            opened,
            json: row,
        });
    }

    let reason: &str;
    let mut who: Vec<String> = Vec::new();
    let mut wait: Option<f64> = None;
    let mut since: Option<i64> = None;
    let mut detail = jobject();
    if done.is_some() && !live.is_empty() {
        reason = "done-but-unmerged";
        let open_rows: Vec<&Progress> = progress.iter().filter(|row| row.open).collect();
        let mut holder_set: BTreeSet<String> = BTreeSet::new();
        for row in &open_rows {
            holder_set.extend(row.who.iter().cloned());
        }
        who = holder_set.into_iter().collect();
        wait = open_rows.iter().filter_map(|row| row.waiting).fold(
            None,
            |best: Option<f64>, value| Some(best.map(|best| best.max(value)).unwrap_or(value)),
        );
        let done_iso = done.map(metrics::iso).unwrap_or_default();
        detail
            .set(
                "prs",
                Json::Array(open_rows.iter().map(|row| Json::from(row.number)).collect()),
            )
            .set("done_at", jstr(&done_iso))
            .set(
                "opened_after_close",
                Json::Array(
                    open_rows
                        .iter()
                        .filter(|row| row.opened > done_iso)
                        .map(|row| Json::from(row.number))
                        .collect(),
                ),
            );
    } else if !approved_unmerged.is_empty() {
        let state = approved_unmerged
            .iter()
            .copied()
            .max_by(|left, right| {
                let (left_wait, _) = approved_wait(court, calendar, left);
                let (right_wait, _) = approved_wait(court, calendar, right);
                left_wait
                    .unwrap_or(0.0)
                    .partial_cmp(&right_wait.unwrap_or(0.0))
                    .unwrap_or(std::cmp::Ordering::Equal)
            })
            .unwrap();
        reason = "approved-unmerged";
        let (approved_for, approved_since) = approved_wait(court, calendar, state);
        wait = approved_for;
        since = approved_since;
        if !state.pr.actor.is_empty() {
            who = vec![state.pr.actor.clone()];
        }
        let closed_by = state
            .events
            .iter()
            .rev()
            .find(|event| matches!(event.activity, "pr_declined" | "pr_closed"))
            .map(|event| event.actor.to_string());
        let latest = latest_interval(court, state);
        let mut approved_by: Vec<String> = latest
            .map(|latest| latest.approved.iter().map(|p| p.to_string()).collect())
            .unwrap_or_default();
        approved_by.sort();
        detail
            .set("pr", Json::from(state.pr.pr_id))
            .set("repo", jstr(&state.pr.repo))
            .set("state", jstr(&state.pr.state))
            .set(
                "approved_by",
                Json::Array(approved_by.into_iter().map(Json::from).collect()),
            )
            .set("closed_at", jopt_str(state.pr.closed_ts.map(metrics::iso)))
            .set("closed_by", jopt_str(closed_by.clone()))
            .set(
                "bot_closed",
                Json::from(
                    closed_by
                        .map(|person| court.bots.contains(&person))
                        .unwrap_or(false),
                ),
            );
    } else if !live.is_empty() {
        reason = "stuck-on";
        let open_rows: Vec<&Progress> = progress.iter().filter(|row| row.open).collect();
        let mut holder_set: BTreeSet<String> = BTreeSet::new();
        for row in &open_rows {
            holder_set.extend(row.who.iter().cloned());
        }
        who = holder_set.into_iter().collect();
        wait = open_rows.iter().filter_map(|row| row.waiting).fold(
            None,
            |best: Option<f64>, value| Some(best.map(|best| best.max(value)).unwrap_or(value)),
        );
        detail.set(
            "prs",
            Json::Array(open_rows.iter().map(|row| Json::from(row.number)).collect()),
        );
    } else {
        reason = "no-live-pr";
        if let Some(actor) = &story.actor {
            if !actor.is_empty() {
                who = vec![actor.clone()];
            }
        }
        detail
            .set(
                "prs",
                Json::Array(progress.iter().map(|row| Json::from(row.number)).collect()),
            )
            .set(
                "merged_prs",
                Json::Array(
                    progress
                        .iter()
                        .filter(|row| row.state == "merged")
                        .map(|row| Json::from(row.number))
                        .collect(),
                ),
            );
    }

    let mut row = jobject();
    row.set("kind", jstr("story"))
        .set("object_id", jstr(&story.object_id))
        .set("key", jstr(&story.key))
        .set("tickets", Json::Array(vec![jstr(&story.key)]))
        .set("points", jopt_int(story.points))
        .set("reason", jstr(reason))
        .set("label", jstr(risk_label(reason)))
        .set("who", Json::Array(who.into_iter().map(Json::from).collect()))
        .set("waiting_hours", jopt_float(wait))
        .set("waiting_since", jopt_str(since.map(metrics::iso)))
        .set("detail", detail)
        .set(
            "prs",
            Json::Array(progress.into_iter().map(|row| row.json).collect()),
        )
        .set("affected", Json::from(true));
    row
}

/// analysis.jira._at_risk: the active sprint's forecast.
fn at_risk(
    court: &Court,
    calendar: Option<&Calendar>,
    data: &JiraData,
    facts: &SprintFacts,
    sid: i64,
    band: &Band,
) -> Json {
    let by_key: HashMap<&str, &Story> = data
        .stories
        .iter()
        .map(|story| (story.key.as_str(), story))
        .collect();
    let mut rows: Vec<Json> = Vec::new();
    let mut points: i64 = 0;
    for key in &band.stories {
        let story = match by_key.get(key.as_str()) {
            Some(story) => *story,
            None => continue,
        };
        let outcome = match facts.outcomes.get(key) {
            Some(outcome) => outcome,
            None => continue,
        };
        let verdict = match outcome.outcomes.get(&sid) {
            Some(verdict) => *verdict,
            None => continue,
        };
        if verdict == "by_end" && outcome.delivered {
            continue;
        }
        let mut risk = risk_row(court, calendar, story, sprint::done_at(story));
        risk.set("verdict", jstr(verdict));
        rows.push(risk);
        points += story.points.unwrap_or(0);
    }
    rows.sort_by(|left, right| {
        let reason = |row: &Json| match row.get("reason") {
            Some(Json::String(reason)) => risk_order(reason),
            _ => RISK_REASONS.len(),
        };
        let number = |row: &Json, key: &str| {
            row.get(key).and_then(|value| value.as_f64()).unwrap_or(0.0)
        };
        let name = |row: &Json| match row.get("key") {
            Some(Json::String(key)) => key.clone(),
            _ => String::new(),
        };
        reason(left).cmp(&reason(right)).then(
            number(right, "points")
                .partial_cmp(&number(left, "points"))
                .unwrap_or(std::cmp::Ordering::Equal),
        ).then(
            number(right, "waiting_hours")
                .partial_cmp(&number(left, "waiting_hours"))
                .unwrap_or(std::cmp::Ordering::Equal),
        ).then(name(left).cmp(&name(right)))
    });
    let mut out = jobject();
    out.set("available", Json::from(true))
        .set("sprint_id", Json::from(sid))
        .set("sprint_no", jopt_int(band.sprint_no))
        .set("planned_end", jopt_str(band.planned_end.clone()))
        .set("band_end", jopt_str(band.band_end.map(metrics::iso)))
        .set("stories", Json::from(band.story_count))
        .set("done_by_end", Json::from(band.done_by_end))
        .set("points", Json::from(band.points))
        .set("count", Json::from(rows.len() as i64))
        .set("points_at_risk", Json::from(points))
        .set(
            "share",
            Json::from(share(rows.len() as f64, band.story_count as f64)),
        )
        .set(
            "points_share",
            Json::from(share(points as f64, band.points as f64)),
        )
        .set("rows", Json::Array(rows))
        .set(
            "basis",
            jstr("the active sprint's not-delivered stories (Jira done with an \
open PR, a live PR held by people, an approved-but-unmerged PR, or no live PR), \
with the current wait priced to the snapshot"),
        );
    out
}

fn unavailable_at_risk() -> Json {
    let mut out = jobject();
    out.set("available", Json::from(false))
        .set("sprint_id", Json::Null)
        .set("sprint_no", Json::Null)
        .set("rows", Json::Array(Vec::new()))
        .set(
            "note",
            jstr("no active sprint in this store: at-risk is a forecast for the \
sprint in flight, while a closed sprint has a measured verdict"),
        )
        .set(
            "basis",
            jstr("the active sprint's not-delivered stories; a closed sprint has \
no at-risk list"),
        );
    out
}

// --------------------------------------------------------------------------- #
// the payload
// --------------------------------------------------------------------------- #
/// analysis.jira.sprints: bands, scope, carry-over and the active sprint's
/// at-risk forecast.
pub fn payload(
    court: &Court,
    calendar: Option<&Calendar>,
    data: &JiraData,
    window: (i64, i64),
) -> Json {
    let facts = SprintFacts::build(data, court);
    let bands = bands(court, calendar, data, &facts);
    let in_window = crate::jira::cohort(data, window);

    let mut ever = 0i64;
    let mut planned: Vec<&Story> = Vec::new();
    let mut unplanned: Vec<&Story> = Vec::new();
    let mut never_added = 0i64;
    let mut removed = 0i64;
    let mut carried: Vec<&Story> = Vec::new();
    for story in &in_window {
        let membership = facts.memberships.get(&story.key);
        let sprints = membership.map(|m| !m.sprints.is_empty()).unwrap_or(false);
        if sprints {
            ever += 1;
        }
        let current = membership.and_then(|m| m.current).is_some();
        if current {
            planned.push(story);
        } else {
            unplanned.push(story);
            if sprints {
                removed += 1;
            } else {
                never_added += 1;
            }
        }
        if !facts.missed(&story.key).is_empty() {
            carried.push(story);
        }
    }

    let mut rows: Vec<Json> = Vec::new();
    for story in &in_window {
        let membership = match facts.memberships.get(&story.key) {
            Some(membership) => membership,
            None => continue,
        };
        let outcome = match facts.outcomes.get(&story.key) {
            Some(outcome) => outcome,
            None => continue,
        };
        let missed = facts.missed(&story.key);
        let mut row = jobject();
        row.set("kind", jstr("story"))
            .set("object_id", jstr(&story.object_id))
            .set("key", jstr(&story.key))
            .set("tickets", Json::Array(vec![jstr(&story.key)]))
            .set("state", jopt_str(story.state.clone()))
            .set("points", jopt_int(story.points))
            .set("created", jopt_str(story.start().map(metrics::iso)))
            .set(
                "sprints",
                Json::Array(membership.sprints.iter().map(|sid| Json::from(*sid)).collect()),
            )
            .set("first_sprint", jopt_int(membership.sprints.first().copied()))
            .set("last_sprint", jopt_int(membership.sprints.last().copied()))
            .set("current_sprint", jopt_int(membership.current))
            .set("added", jopt_str(membership.first_add.map(metrics::iso)))
            .set("removed", jopt_str(membership.last_remove.map(metrics::iso)))
            .set("at_start", Json::from(membership.at_start))
            .set("adds", Json::from(membership.adds as i64))
            .set("explicit_readd", Json::from(membership.sprints.len() > 1))
            .set("carried_over", Json::from(!missed.is_empty()))
            .set(
                "missed_sprints",
                Json::Array(missed.iter().map(|sid| Json::from(*sid)).collect()),
            )
            .set(
                "sprint_outcomes",
                {
                    let mut value = jobject();
                    for (sid, verdict) in &outcome.outcomes {
                        value.set(&sid.to_string(), jstr(*verdict));
                    }
                    value
                },
            )
            .set("done_at", jopt_str(outcome.done_at.map(metrics::iso)))
            .set(
                "slip_hours",
                Json::from(facts.slip_hours(court, calendar, story, &missed)),
            )
            .set("in_sprint", Json::from(membership.current.is_some()))
            .set("affected", Json::from(!missed.is_empty()));
        rows.push(row);
    }
    rows.sort_by(|left, right| {
        let flag = |row: &Json| read_bool(row.get("carried_over"));
        let number = |row: &Json, key: &str| {
            row.get(key).and_then(|value| value.as_f64()).unwrap_or(0.0)
        };
        let first = |row: &Json| {
            row.get("first_sprint")
                .and_then(|value| value.as_i64())
                .unwrap_or(i64::MAX)
        };
        let name = |row: &Json| match row.get("key") {
            Some(Json::String(key)) => key.clone(),
            _ => String::new(),
        };
        flag(right).cmp(&flag(left)).then(
            number(right, "slip_hours")
                .partial_cmp(&number(left, "slip_hours"))
                .unwrap_or(std::cmp::Ordering::Equal),
        ).then(first(left).cmp(&first(right))).then(name(left).cmp(&name(right)))
    });

    // prd/42 M5: where a carried-over story went next.
    let ordered_ids: Vec<i64> = bands.iter().map(|band| band.sprint_id).collect();
    let mut carry_rows: Vec<Json> = Vec::new();
    for row in &rows {
        if !read_bool(row.get("carried_over")) {
            continue;
        }
        let row_key = match row.get("key") {
            Some(Json::String(key)) => key.clone(),
            _ => String::new(),
        };
        let membership = match facts.memberships.get(&row_key) {
            Some(membership) => membership,
            None => continue,
        };
        let missed = facts.missed(&row_key);
        let (destination, reappears) = match missed.last().copied() {
            Some(sid) => match ordered_ids.iter().position(|known| *known == sid) {
                Some(index) if index + 1 < ordered_ids.len() => {
                    let next = ordered_ids[index + 1];
                    (Some(next), Some(membership.sprints.contains(&next)))
                }
                _ => (None, None),
            },
            None => (None, None),
        };
        let done = facts.outcomes.get(&row_key).and_then(|o| o.done_at);
        let story = match data.stories.iter().find(|story| story.key == row_key) {
            Some(story) => story,
            None => continue,
        };
        let mut carry = jobject();
        carry
            .set("kind", jstr("story"))
            .set("object_id", jstr(&story.object_id))
            .set("key", jstr(&row_key))
            .set("tickets", Json::Array(vec![jstr(&row_key)]))
            .set(
                "sprints",
                Json::Array(membership.sprints.iter().map(|sid| Json::from(*sid)).collect()),
            )
            .set(
                "missed_sprints",
                Json::Array(missed.iter().map(|sid| Json::from(*sid)).collect()),
            )
            .set("first_sprint", jopt_int(membership.sprints.first().copied()))
            .set("last_sprint", jopt_int(membership.sprints.last().copied()))
            .set("points", jopt_int(story.points))
            .set("added", jopt_str(membership.first_add.map(metrics::iso)))
            .set("done_at", jopt_str(done.map(metrics::iso)))
            .set(
                "status",
                jstr(if done.is_some() { "late" } else { "never" }),
            )
            .set(
                "wait_hours",
                Json::from(facts.slip_hours(court, calendar, story, &missed)),
            )
            .set("destination_sprint", jopt_int(destination))
            .set("reappears", match reappears {
                Some(flag) => Json::from(flag),
                None => Json::Null,
            })
            .set("affected", Json::from(true));
        carry_rows.push(carry);
    }
    let late = carry_rows
        .iter()
        .filter(|row| match row.get("status") {
            Some(Json::String(status)) => status == "late",
            _ => false,
        })
        .count() as i64;
    let reappeared = carry_rows
        .iter()
        .filter(|row| matches!(row.get("reappears"), Some(Json::Bool(true))))
        .count() as i64;
    let never_reappeared = carry_rows
        .iter()
        .filter(|row| matches!(row.get("reappears"), Some(Json::Bool(false))))
        .count() as i64;
    let no_destination = carry_rows
        .iter()
        .filter(|row| matches!(row.get("reappears"), Some(Json::Null)))
        .count() as i64;
    let mut sprints_involved: BTreeSet<i64> = BTreeSet::new();
    for row in &carry_rows {
        if let Some(Json::Array(missed)) = row.get("missed_sprints") {
            for sid in missed {
                if let Some(sid) = sid.as_i64() {
                    sprints_involved.insert(sid);
                }
            }
        }
    }

    let active = bands.iter().find(|band| {
        band.state.as_deref() == Some("active")
            || (band.open
                && band.state.is_none()
                && band.start.map(|start| start <= court.snapshot).unwrap_or(false))
    });
    let at_risk_block = match active {
        Some(band) => at_risk(court, calendar, data, &facts, band.sprint_id, band),
        None => unavailable_at_risk(),
    };
    let available =
        !data.sprint_rows.is_empty() || facts.memberships.values().any(|m| !m.sprints.is_empty());
    let note = if data.sprint_rows.is_empty() && !available {
        Some("no SPRINT object and no 'sprint_added' event in this store: the \
sprint lens needs the Jira ingest")
    } else if data.sprint_rows.is_empty() {
        Some("the store holds sprint memberships but no SPRINT objects: \
membership is shown without bands")
    } else if planned.is_empty() {
        Some("no story created in this window was committed to a sprint: the \
bands are the store's sprints, the scope is the window's cohort")
    } else {
        None
    };

    let mut out = jobject();
    out.set("available", Json::from(available))
        .set(
            "sprints",
            Json::Array(bands.iter().map(|band| band.to_json()).collect()),
        )
        .set("count", Json::from(bands.len() as i64))
        .set("gaps", dateless_gap(&bands))
        .set(
            "window",
            {
                let mut value = jobject();
                value
                    .set("start", jstr(metrics::iso(window.0)))
                    .set("end", jstr(metrics::iso(window.1)))
                    .set(
                        "days",
                        Json::from(pyr((window.1 - window.0) as f64 / 1e6 / 86400.0, 1)),
                    );
                value
            },
        )
        .set("active", jopt_int(active.map(|band| band.sprint_id)))
        .set("at_risk", at_risk_block)
        .set(
            "scope",
            {
                let mut scope = jobject();
                scope
                    .set("stories", Json::from(in_window.len() as i64))
                    .set("in_sprint", Json::from(planned.len() as i64))
                    .set("out_of_sprint", Json::from(unplanned.len() as i64))
                    .set(
                        "in_share",
                        Json::from(share(planned.len() as f64, in_window.len() as f64)),
                    )
                    .set(
                        "out_share",
                        Json::from(share(unplanned.len() as f64, in_window.len() as f64)),
                    )
                    .set("never_in_sprint", Json::from(never_added))
                    .set("removed_to_backlog", Json::from(removed))
                    .set(
                        "unplanned",
                        Json::Array({
                            let mut keys: Vec<String> =
                                unplanned.iter().map(|story| story.key.clone()).collect();
                            keys.sort();
                            keys.into_iter().map(Json::from).collect()
                        }),
                    );
                scope
            },
        )
        .set(
            "delivery",
            sprint::sprint_delivery(court, calendar, data, &facts),
        )
        .set(
            "carry_over",
            {
                let mut value = jobject();
                value
                    .set("count", Json::from(carried.len() as i64))
                    .set(
                        "share",
                        Json::from(share(carried.len() as f64, ever as f64)),
                    )
                    .set(
                        "stories",
                        Json::Array({
                            let mut keys: Vec<String> =
                                carried.iter().map(|story| story.key.clone()).collect();
                            keys.sort();
                            keys.into_iter().map(Json::from).collect()
                        }),
                    )
                    .set("late", Json::from(late))
                    .set("never", Json::from(carry_rows.len() as i64 - late))
                    .set("reappeared", Json::from(reappeared))
                    .set("never_reappeared", Json::from(never_reappeared))
                    .set("no_next_sprint", Json::from(no_destination))
                    .set("sprints_involved", Json::from(sprints_involved.len() as i64))
                    .set("rows", Json::Array(carry_rows))
                    .set("target_share", Json::from(CARRY_OVER_SHARE_TARGET));
                value
            },
        )
        .set("rows", Json::Array(rows))
        .set("membership_basis", jstr("all stories in the store"))
        .set(
            "heuristic",
            jstr("a story is in a sprint when a 'sprint_added' names it; the \
current sprint is the last add not removed afterwards; done-by-end is measured \
at the sprint's close; carried over = committed to a closed sprint but not done \
by its close; a band spans a SPRINT object's start to its completion, or to the \
snapshot while active"),
        )
        .set("note", jopt_str(note));
    out
}

fn read_bool(value: Option<&Json>) -> bool {
    value.and_then(|value| value.as_bool()).unwrap_or(false)
}
