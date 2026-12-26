//! The ticket layer: stories, their status history, and the derived cycle
//! boundaries (analysis/jira.py).

use std::collections::HashMap;

use serde_json::Value;

use crate::calendar::Calendar;
use crate::duck::{Col, Duckdb};
use crate::json::*;
use crate::rowpipe;
use crate::rows;
use crate::metrics::{self, pyr};
use crate::model::{Court, PrState};
use crate::stats;
use crate::thresholds::{MIN_DELIVERIES, POINT_CHURN_SHARE_TARGET};


pub const NO_JIRA_NOTE: &str = "no Jira data in this store (no STORY objects): the \
ticket layer needs the Jira ingest. The PR-side metrics are unaffected.";

#[derive(Clone, Debug)]
pub struct StoryEvent {
    pub key: String,
    pub ts: i64,
    pub activity: String,
    pub actor: String,
    pub raw_attributes: String,
    pub attributes: crate::model::Attributes,
    /// The `SPRINT:` objects linked to this event, in link order (the store's
    /// own answer when the event predates the `sprint_id` attribute).
    pub sprints: Vec<String>,
}

impl StoryEvent {
    pub fn attr_str(&self, key: &str) -> Option<&str> {
        self.attributes.attr_str(key)
    }
    pub fn attr_i64(&self, key: &str) -> Option<i64> {
        self.attributes.attr_i64(key)
    }
}

#[derive(Clone, Debug)]
pub struct Story {
    pub object_id: String,
    pub key: String,
    /// The object's raw `attributes` JSON (the adapter projection).
    pub attributes: String,
    pub actor: Option<String>,
    pub state: Option<String>,
    pub created: Option<i64>,
    pub closed: Option<i64>,
    pub points: Option<i64>,
    /// The Jira *issue type* (never ``summary_class``, a different fact).
    pub issue_type: Option<String>,
    pub summary_class: Option<String>,
    pub epic_key: Option<String>,
    pub assignee: Option<String>,
    pub reporter: Option<String>,
    pub owner_kind: Option<String>,
    pub target_start: Option<String>,
    pub target_end: Option<String>,
    pub target_start_field: Option<String>,
    pub target_end_field: Option<String>,
    pub events: Vec<StoryEvent>,
    /// Indices into the court's PR states that name this story's key.
    pub prs: Vec<usize>,
}

impl Story {
    pub fn start(&self) -> Option<i64> {
        self.created
            .or_else(|| self.events.iter().map(|event| event.ts).min())
    }

    pub fn of(&self, activity: &str) -> Vec<&StoryEvent> {
        self.events
            .iter()
            .filter(|event| event.activity == activity)
            .collect()
    }

    pub fn first_event_at(&self, activity: &str) -> Option<i64> {
        self.events
            .iter()
            .filter(|event| event.activity == activity)
            .map(|event| event.ts)
            .min()
    }
}

/// ingest.taxonomy.normalize_stage: a status label -> a stage.
///
/// Returns a `&'static str`, not a `String`: the answers are a closed set, and
/// this runs once per status event per block. The allocation was measurable —
/// `point_churn` alone asked it ~12,000 times a call over a 2,361-story cohort.
pub fn normalize_stage(value: Option<&str>) -> &'static str {
    match value.unwrap_or("").trim() {
        "backlog" => "backlog",
        "ready" => "ready",
        "in_progress" => "in_progress",
        "in_review" => "in_review",
        "in_verification" => "in_verification",
        "done" => "done",
        "other" => "other",
        "todo" => "backlog",
        _ => "other",
    }
}

/// analysis.jira._first_status: earliest status_changed whose *to* stage matches.
///
/// The story's events are sorted by `(ts, key)` at load, so the first match is
/// the earliest and the scan can stop there.
pub fn first_status(story: &Story, stage: &str) -> Option<i64> {
    story
        .events
        .iter()
        .filter(|event| event.activity == "status_changed")
        .find(|event| normalize_stage(event.attr_str("to_status")) == stage)
        .map(|event| event.ts)
}

/// One EPIC object with its raw attributes and events, kept for the column
/// adapter (analysis.jira.load's epic objects).
#[derive(Clone, Debug)]
pub struct EpicRow {
    pub object_id: String,
    pub key: String,
    pub actor: Option<String>,
    pub state: Option<String>,
    pub created: Option<i64>,
    pub closed: Option<i64>,
    pub attributes: String,
    pub events: Vec<EpicEvent>,
}

#[derive(Clone, Debug)]
pub struct EpicEvent {
    pub key: String,
    pub ts: i64,
    pub activity: String,
    pub actor: String,
    pub attributes: String,
    pub sprints: Vec<String>,
}

#[derive(Clone, Debug)]
pub struct SprintRow {
    pub object_id: String,
    pub id: Option<i64>,
    pub sprint_no: Option<i64>,
    pub state: Option<String>,
    pub start: Option<i64>,
    pub end: Option<i64>,
    pub planned_end: Option<String>,
    pub goal_class: Option<String>,
}

pub struct JiraData {
    pub stories: Vec<Story>,
    pub epic_rows: Vec<EpicRow>,
    pub sprint_rows: Vec<SprintRow>,
    pub sprints: i64,
    pub epics: i64,
    /// EPIC ticket key -> the epic's own state (analysis.jira.epic_objects).
    /// Only that pair is read: primary_ticket ranks a story above an epic and
    /// an open ticket above a closed one.
    pub epic_states: std::collections::BTreeMap<String, Option<String>>,
    pub events: i64,
    pub note: Option<String>,
}

impl JiraData {
    pub fn available(&self) -> bool {
        !self.stories.is_empty()
    }
}

/// analysis.jira.scope_to_repo: keep the stories joined to a PR in `repo` and
/// only that repo's PR indices; sprints and epics are planning windows and
/// parent links, not repo-specific objects, so they survive unchanged.
///
/// `court` is the unscoped court the story indices point into; the returned
/// data's `Story::prs` indices are remapped to the scoped court's order.
pub fn scope_to_repo(data: &JiraData, court: &Court, repo: &str) -> JiraData {
    let mut mapping: Vec<Option<usize>> = vec![None; court.prs.len()];
    let mut next = 0usize;
    for (old, state) in court.prs.iter().enumerate() {
        if state.pr.repo == repo {
            mapping[old] = Some(next);
            next += 1;
        }
    }
    let mut stories: Vec<Story> = Vec::new();
    for story in &data.stories {
        let prs: Vec<usize> = story
            .prs
            .iter()
            .filter_map(|old| mapping[*old])
            .collect();
        if prs.is_empty() {
            continue;
        }
        let mut scoped = story.clone();
        scoped.prs = prs;
        stories.push(scoped);
    }
    let events = stories.iter().map(|story| story.events.len() as i64).sum();
    JiraData {
        stories,
        epic_rows: data.epic_rows.clone(),
        sprint_rows: data.sprint_rows.clone(),
        sprints: data.sprints,
        epics: data.epics,
        epic_states: data.epic_states.clone(),
        events,
        note: data.note.clone(),
    }
}

/// analysis.jira.load's single scan of the ticket layer: the STORY objects
/// with their attributes, the EPIC objects, the SPRINTs, their events and the
/// sprint links. The raw attribute strings and epic events are kept so the
/// column adapter is a projection of this one loaded model.
pub fn load(db: &mut Duckdb, court: &Court) -> Result<JiraData, String> {
    let mut stories: Vec<Story> = Vec::new();
    let mut epic_rows: Vec<EpicRow> = Vec::new();
    let mut sprint_rows: Vec<SprintRow> = Vec::new();
    let mut epic_states: std::collections::BTreeMap<String, Option<String>> =
        std::collections::BTreeMap::new();
    let mut sprints = 0i64;
    let mut epics = 0i64;
    let mut query = db.query(
        "select object_type, object_id, coalesce(array_to_string(ticket_keys, chr(31)), ''), \
         coalesce(actor, ''), coalesce(state, ''), epoch_us(created_at), epoch_us(closed_at), \
         coalesce(cast(attributes as varchar), '') from objects \
         where object_type in ('STORY','EPIC','SPRINT') order by object_type, object_id",
        &[Col::Text, Col::Text, Col::Text, Col::Text, Col::Text, Col::Int, Col::Int, Col::Text],
    )?;
    for row in query.by_ref() {
        let kind = row[0].text();
        let object_id = row[1].text();
        let ticket_keys = row[2].text();
        let actor_text = row[3].text();
        let state_text = row[4].text();
        let created = row[5].opt_int();
        let closed = row[6].opt_int();
        let raw = row[7].text();
        match kind.as_str() {
            "SPRINT" => {
                sprints += 1;
                let attributes: Value = serde_json::from_str(&raw).unwrap_or(Value::Null);
                let id = object_id
                    .split_once('#')
                    .and_then(|(_head, rest)| rest.parse::<i64>().ok());
                sprint_rows.push(SprintRow {
                    object_id,
                    id,
                    sprint_no: attributes.get("sprint_no").and_then(|value| value.as_i64()),
                    state: match state_text {
                        text if text.is_empty() => None,
                        text => Some(text),
                    },
                    start: created,
                    end: closed,
                    planned_end: attributes
                        .get("end_date")
                        .and_then(|value| value.as_str())
                        .map(|text| text.to_string()),
                    goal_class: attributes
                        .get("goal_class")
                        .and_then(|value| value.as_str())
                        .map(|text| text.to_string()),
                });
            }
            "EPIC" => {
                epics += 1;
                // analysis.jira.load: the key is the first ticket key, else the
                // object id after its `KIND:` prefix.
                let key = ticket_keys
                    .split('\u{1f}')
                    .next()
                    .filter(|text| !text.is_empty())
                    .map(|text| text.to_string())
                    .or_else(|| {
                        object_id
                            .split_once(':')
                            .map(|(_kind, rest)| rest.to_string())
                    })
                    .unwrap_or_default();
                let state = match state_text {
                    text if text.is_empty() => None,
                    text => Some(text),
                };
                epic_states.insert(key.clone(), state.clone());
                epic_rows.push(EpicRow {
                    object_id,
                    key,
                    actor: match actor_text {
                        text if text.is_empty() => None,
                        text => Some(text),
                    },
                    state,
                    created,
                    closed,
                    attributes: raw,
                    events: Vec::new(),
                });
            }
            "STORY" => {
                let attributes: Value = serde_json::from_str(&raw).unwrap_or(Value::Null);
                let key = ticket_keys
                    .split('\u{1f}')
                    .next()
                    .filter(|text| !text.is_empty())
                    .map(|text| text.to_string())
                    .unwrap_or_else(|| {
                        object_id
                            .split_once(':')
                            .map(|(_kind, rest)| rest.to_string())
                            .unwrap_or_default()
                    });
                let actor = match actor_text {
                    text if text.is_empty() => None,
                    text => Some(text),
                };
                let state = match state_text {
                    text if text.is_empty() => None,
                    text => Some(text),
                };
                let text_attr = |key: &str| {
                    attributes
                        .get(key)
                        .and_then(|value| value.as_str())
                        .filter(|text| !text.is_empty())
                        .map(|text| text.to_string())
                };
                stories.push(Story {
                    object_id,
                    key,
                    attributes: raw,
                    actor,
                    state,
                    created,
                    closed,
                    points: attributes.get("points").and_then(|value| value.as_i64()),
                    // Python's `a or b`: an empty issue_type falls through.
                    issue_type: text_attr("issue_type")
                        .or_else(|| text_attr("issuetype")),
                    summary_class: text_attr("summary_class"),
                    epic_key: text_attr("epic_key"),
                    assignee: text_attr("assignee"),
                    reporter: text_attr("reporter"),
                    owner_kind: text_attr("owner_kind"),
                    target_start: text_attr("target_start"),
                    target_end: text_attr("target_end"),
                    target_start_field: text_attr("target_start_field"),
                    target_end_field: text_attr("target_end_field"),
                    events: Vec::new(),
                    prs: Vec::new(),
                });
            }
            _ => {}
        }
    }
    drop(query);

    // Story and epic events: one row per (event, owner link), replies excluded.
    let mut by_id: HashMap<String, usize> = HashMap::new();
    for (index, story) in stories.iter().enumerate() {
        by_id.insert(story.object_id.clone(), index);
    }
    let mut epic_by_id: HashMap<String, usize> = HashMap::new();
    for (index, epic) in epic_rows.iter().enumerate() {
        epic_by_id.insert(epic.object_id.clone(), index);
    }
    let mut query = db.query(
        "select e.event_key, epoch_us(e.ts), e.activity, e.actor, \
         coalesce(cast(e.attributes as varchar), ''), eo.object_type, eo.object_id \
         from events e join event_objects eo on eo.event_key = e.event_key \
         where eo.object_type in ('STORY','EPIC') \
         and coalesce(json_extract_string(e.attributes, '$.reply'), 'false') <> 'true' \
         order by e.ts asc, e.event_key asc",
        &[Col::Text, Col::Int, Col::Text, Col::Text, Col::Text, Col::Text, Col::Text],
    )?;
    let mut event_count = 0i64;
    for row in query.by_ref() {
        let key = row[0].text();
        let ts = row[1].int();
        let activity = row[2].text();
        let actor = row[3].text();
        let object_id = row[6].text();
        match row[5].text().as_str() {
            "STORY" => {
                let index = match by_id.get(&object_id) {
                    Some(index) => *index,
                    None => continue,
                };
                let raw = row[4].text();
                let parsed: Value = serde_json::from_str(&raw).unwrap_or(Value::Null);
                stories[index].events.push(StoryEvent {
                    key,
                    ts,
                    activity,
                    actor,
                    raw_attributes: raw,
                    attributes: crate::model::Attributes::from_value(&parsed),
                    sprints: Vec::new(),
                });
                event_count += 1;
            }
            "EPIC" => {
                let index = match epic_by_id.get(&object_id) {
                    Some(index) => *index,
                    None => continue,
                };
                epic_rows[index].events.push(EpicEvent {
                    key,
                    ts,
                    activity,
                    actor,
                    attributes: row[4].text(),
                    sprints: Vec::new(),
                });
            }
            _ => {}
        }
    }
    drop(query);
    // analysis.jira.load's SPRINT_LINK_SQL: the sprint objects an event links
    // to, in link order. Membership's `sprint_id` attribute is the fast path;
    // this is the store's own answer when the row predates it.
    let mut sprint_links: HashMap<String, Vec<String>> = HashMap::new();
    let mut query = db.query(
        "select event_key, object_id from event_objects where object_type = 'SPRINT'          order by event_key, object_id",
        &[Col::Text, Col::Text],
    )?;
    for row in query.by_ref() {
        sprint_links
            .entry(row[0].text())
            .or_default()
            .push(row[1].text());
    }
    drop(query);
    for story in stories.iter_mut() {
        for event in story.events.iter_mut() {
            if let Some(links) = sprint_links.get(&event.key) {
                event.sprints = links.clone();
            }
        }
        story
            .events
            .sort_by(|left, right| (left.ts, &left.key).cmp(&(right.ts, &right.key)));
    }
    for epic in epic_rows.iter_mut() {
        for event in epic.events.iter_mut() {
            if let Some(links) = sprint_links.get(&event.key) {
                event.sprints = links.clone();
            }
        }
        epic.events
            .sort_by(|left, right| (left.ts, &left.key).cmp(&(right.ts, &right.key)));
    }

    // The story-key join to the PR half (analysis.jira.load's prs_by_key).
    let mut prs_by_key: HashMap<String, Vec<usize>> = HashMap::new();
    for (index, state) in court.prs.iter().enumerate() {
        for key in &state.pr.ticket_keys {
            prs_by_key.entry(key.clone()).or_default().push(index);
        }
    }
    for story in stories.iter_mut() {
        story.prs = prs_by_key.get(&story.key).cloned().unwrap_or_default();
    }

    let note = if stories.is_empty() {
        Some(String::from(NO_JIRA_NOTE))
    } else {
        None
    };
    Ok(JiraData {
        stories,
        epic_rows,
        sprint_rows,
        sprints,
        epics,
        epic_states,
        events: event_count,
        note,
    })
}

/// analysis.jira.cohort: stories created in the window.
pub fn cohort(data: &JiraData, window: (i64, i64)) -> Vec<&Story> {
    data.stories
        .iter()
        .filter(|story| match story.start() {
            Some(start) => start >= window.0 && start <= window.1,
            None => false,
        })
        .collect()
}

pub fn note(data: &JiraData, empty: &str, available: bool) -> Json {
    match &data.note {
        Some(text) => Json::from(text.clone()),
        None => {
            if available {
                Json::Null
            } else {
                Json::from(empty.to_string())
            }
        }
    }
}

/// analysis.jira.point_churn: estimates that moved after work started.
pub(crate) struct ChurnSource<'a> {
    pub(crate) story: &'a Story,
    pub(crate) events: i64,
    pub(crate) started: String,
    pub(crate) last: String,
    pub(crate) points: Option<i64>,
    object_points: Option<i64>,
}

pub struct Churn<'a> {
    stories: i64,
    pointed_stories: i64,
    churned_events: i64,
    pub(crate) sources: Vec<ChurnSource<'a>>,
}

pub fn fold_point_churn<'a>(data: &'a JiraData, window: (i64, i64)) -> Churn<'a> {
    let stories = cohort(data, window);
    let mut pointed_stories = 0i64;
    let mut churned_events = 0i64;
    let mut sources: Vec<ChurnSource<'a>> = Vec::new();
    for story in &stories {
        let pointed = story.of("pointed");
        if !pointed.is_empty() {
            pointed_stories += 1;
        }
        let started = match first_status(story, "in_progress") {
            Some(started) => started,
            None => continue,
        };
        let mut after_count = 0i64;
        let mut last: Option<&StoryEvent> = None;
        for event in &pointed {
            if event.ts > started {
                after_count += 1;
                last = Some(event);
            }
        }
        if after_count == 0 {
            continue;
        }
        churned_events += after_count;
        let last = match last {
            Some(last) => last,
            None => continue,
        };
        let points = last.attr_i64("points").or(story.points);
        sources.push(ChurnSource {
            story,
            events: after_count,
            started: metrics::iso(started),
            last: metrics::iso(last.ts),
            points,
            object_points: story.points,
        });
    }
    Churn {
        stories: stories.len() as i64,
        pointed_stories,
        churned_events,
        sources,
    }
}

fn churn_block(data: &JiraData, fold: &Churn<'_>) -> Json {
    let churned = fold.sources.len() as i64;
    let mut out = jobject();
    out.set("available", Json::from(fold.pointed_stories > 0))
        .set("stories", Json::from(fold.stories))
        .set("stories_pointed", Json::from(fold.pointed_stories))
        .set("churned", Json::from(churned))
        .set("churned_events", Json::from(fold.churned_events))
        .set(
            "share",
            Json::from(stats::share(churned as f64, fold.pointed_stories as f64)),
        )
        .set("target_share", Json::from(POINT_CHURN_SHARE_TARGET))
        .set(
            "heuristic",
            jstr(
                "a 'pointed' event with a timestamp after the first status_changed \
                 to in_progress is a re-point after work started",
            ),
        )
        .set(
            "note",
            note(
                data,
                "no 'pointed' event in this window, so the store cannot tell whether \
                 an estimate moved",
                fold.pointed_stories > 0,
            ),
        );
    out
}

fn churn_items(rows: &mut rowpipe::RowSet, fold: &Churn<'_>) {
    let mut wire: Vec<rowpipe::SortTerm<'_>> = Vec::with_capacity(1);
    for (seq, source) in fold.sources.iter().enumerate() {
        let story = source.story;
        let row = rows::PointChurnRow {
            kind: "story",
            object_id: story.object_id.clone(),
            key: story.key.clone(),
            tickets: vec![story.key.clone()],
            events: source.events,
            started: source.started.clone(),
            last_pointed: source.last.clone(),
            points: source.points,
            object_points: source.object_points,
            affected: true,
        };
        wire.clear();
        wire.push(rowpipe::SortTerm::I64(seq as i64));
        rowpipe::feed_fields(
            rows,
            &story.key,
            source.events as f64,
            true,
            rowpipe::Scope::Team,
            &wire,
            rows::RowBody::PointChurn(row),
            seq as u64,
        );
    }
}

pub fn point_churn(data: &JiraData, window: (i64, i64)) -> Json {
    let fold = fold_point_churn(data, window);
    let mut out = churn_block(data, &fold);
    let mut rows = rowpipe::RowSet::collect();
    churn_items(&mut rows, &fold);
    out.set("rows", rows.collected_json());
    out
}

/// The push producer: one fields-only story item per churned story, in the
/// block's insertion order.
pub fn point_churn_streamed(
    data: &JiraData,
    fold: &Churn<'_>,
    cap: usize,
) -> (Json, rowpipe::RowSet) {
    let out = churn_block(data, fold);
    let mut rows = rowpipe::RowSet::new(cap);
    churn_items(&mut rows, fold);
    (out, rows)
}

/// The PR state a story joins on, for the blocks that price a PR's waits.
pub fn pr_states<'a>(court: &'a Court, story: &Story) -> Vec<&'a PrState> {
    story
        .prs
        .iter()
        .filter_map(|index| court.prs.get(*index))
        .collect()
}

/// analysis.jira.refinement_cost: the median created -> ready segment.
pub fn refinement_cost(
    data: &JiraData,
    window: (i64, i64),
    calendar: Option<&Calendar>,
) -> Json {
    let mut spans: Vec<f64> = Vec::new();
    for story in cohort(data, window) {
        let begin = match story.start() {
            Some(begin) => begin,
            None => continue,
        };
        let pointed = story.first_event_at("pointed");
        let ready = ready_boundary(story).or(pointed);
        let ready = match ready {
            Some(ready) => ready,
            None => continue,
        };
        if ready < begin {
            continue;
        }
        let seconds = match calendar {
            Some(calendar) => calendar.business_hours(story.actor.as_deref(), begin, ready) * 3600.0,
            None => ((ready - begin) as f64 / 1e6).max(0.0),
        };
        spans.push(pyr(seconds / 3600.0, 2));
    }
    let measured = stats::median_rounded2(&spans);
    let mut out = jobject();
    out.set("hours", jopt_float(measured))
        .set("n", Json::from(spans.len() as i64))
        .set(
            "basis",
            jstr(if measured.is_some() {
                "median created → ready segment of this cohort"
            } else {
                "no measured created → ready segment in this cohort"
            }),
        );
    out
}

/// analysis.jira.done_keys: story keys whose cycle reaches a final done.
///
/// The cycle's done is the last status -> done stamp at or after the story
/// started, else the object's own closed timestamp -- and None when the story
/// was reopened after that stamp and left open ``(prd/36 §4)``, so an open
/// story is never reported as Done.
/// analysis.ballcourt._ticket_number: `DEMO-60130` -> `60130`, `-1` without one.
fn ticket_number(key: &str) -> i64 {
    key.rsplit_once('-')
        .map(|(_head, suffix)| suffix)
        .unwrap_or("")
        .parse::<i64>()
        .unwrap_or(-1)
}

/// analysis.ballcourt.ticket_maps: `(kind_by_key, state_by_key)`.
///
/// Stories are `STORY`; epics fill the gaps via `setdefault`, so a key that is
/// both stays a story.
pub fn ticket_maps(
    data: &JiraData,
) -> (
    std::collections::HashMap<String, &'static str>,
    std::collections::HashMap<String, Option<String>>,
) {
    let mut kinds: std::collections::HashMap<String, &'static str> =
        std::collections::HashMap::new();
    let mut states: std::collections::HashMap<String, Option<String>> =
        std::collections::HashMap::new();
    for story in &data.stories {
        kinds.insert(story.key.clone(), "STORY");
        if let Some(state) = &story.state {
            states.insert(story.key.clone(), Some(state.clone()));
        }
    }
    for (key, state) in &data.epic_states {
        kinds.entry(key.clone()).or_insert("EPIC");
        if let Some(state) = state {
            states.entry(key.clone()).or_insert_with(|| Some(state.clone()));
        }
    }
    (kinds, states)
}

/// analysis.ballcourt.primary_ticket: the one canonical key for a PR.
///
/// Rules, first match wins: a story/ticket key over an epic key; among those a
/// live (`open`) ticket over a closed one; then the newest ticket number.
pub fn primary_ticket(
    keys: &[String],
    kinds: &std::collections::HashMap<String, &'static str>,
    states: &std::collections::HashMap<String, Option<String>>,
) -> Option<String> {
    let mut best: Option<(String, (i32, i32, i64))> = None;
    for key in keys {
        let key = key.trim();
        if key.is_empty() {
            continue;
        }
        let kind = kinds.get(key).copied().unwrap_or("");
        let kind_rank = if kind == "STORY" || kind == "TICKET" {
            0
        } else if kind == "EPIC" {
            2
        } else {
            1
        };
        let state = states
            .get(key)
            .and_then(|state| state.as_deref())
            .unwrap_or("")
            .trim()
            .to_lowercase();
        let live_rank = if state == "open" {
            0
        } else if state.is_empty() {
            1
        } else {
            2
        };
        let rank = (kind_rank, live_rank, -ticket_number(key));
        match &best {
            Some((_, current)) if *current <= rank => {}
            _ => best = Some((key.to_string(), rank)),
        }
    }
    best.map(|(key, _rank)| key)
}

pub fn done_keys(data: &JiraData) -> std::collections::BTreeSet<String> {
    let mut out = std::collections::BTreeSet::new();
    for story in &data.stories {
        let started = first_status(story, "in_progress");
        // Two allocation-free scans of the already-sorted events, instead of a
        // Vec of status events per story plus four filter chains that built a
        // String per comparison.
        let mut first_done: Option<i64> = None;
        let mut last_done: Option<i64> = None;
        for event in story.events.iter().filter(|event| event.activity == "status_changed") {
            if normalize_stage(event.attr_str("to_status")) != "done" {
                continue;
            }
            if started.map(|start| event.ts >= start).unwrap_or(true) {
                first_done.get_or_insert(event.ts);
                last_done = Some(event.ts);
            }
        }
        let mut last_reopen: Option<i64> = None;
        if let Some(first) = first_done {
            for event in story.events.iter().filter(|event| event.activity == "status_changed") {
                if normalize_stage(event.attr_str("from_status")) == "done"
                    && normalize_stage(event.attr_str("to_status")) != "done"
                    && event.ts >= first
                {
                    last_reopen = Some(event.ts);
                }
            }
        }
        let reopened_and_open = match (last_reopen, last_done) {
            (Some(reopen), Some(done)) => reopen >= done,
            _ => false,
        };
        let done = if reopened_and_open { None } else { last_done.or(story.closed) };
        if done.is_some() {
            out.insert(story.key.clone());
        }
    }
    out
}

/// The first status -> ready before work started (analysis.jira._cycle's
/// ready_status): a done -> ready reopen is not the refinement boundary.
///
/// One scan of the already-sorted events instead of collecting every ready
/// stamp and sorting it again — that sort cost more than the calendar call it
/// guarded in `refinement_cost`.
pub fn ready_boundary(story: &Story) -> Option<i64> {
    let started = first_status(story, "in_progress");
    story
        .events
        .iter()
        .filter(|event| event.activity == "status_changed")
        .find(|event| {
            normalize_stage(event.attr_str("to_status")) == "ready"
                && started.map(|started| event.ts <= started).unwrap_or(true)
        })
        .map(|event| event.ts)
}

/// analysis.jira.JiraData.summary: the ticket layer's availability block.
pub fn summary(data: &JiraData) -> Json {
    let mut out = jobject();
    out.set("available", Json::from(data.available()))
        .set("stories", Json::from(data.stories.len() as i64))
        .set("epics", Json::from(data.epics))
        .set("sprints", Json::from(data.sprints))
        .set("events", Json::from(data.events))
        .set(
            "note",
            match &data.note {
                Some(text) => Json::from(text.clone()),
                None => jstr("STORY/SPRINT/EPIC objects and the story-key join to PRs"),
            },
        );
    out
}

/// The stability signals a story's status history can produce.
pub const STABILITY_FLIPS: [(&str, &str, &str, &str); 3] = [
    ("reopen", "reopened after done", "done", "ready"),
    (
        "failed_verification",
        "failed verification",
        "in_verification",
        "in_progress",
    ),
    ("review_bounce", "review bounced", "in_review", "in_progress"),
];

/// The three flip counts of one story, from a single scan of its status events.
///
/// The Python memoises `_status_flips` per story and the lens asks it three
/// times per story in this block alone; one pass derives all three here.
fn stability_counts(story: &Story) -> [i64; 3] {
    let mut counts = [0i64; 3];
    for event in story.events.iter().filter(|event| event.activity == "status_changed") {
        let from = normalize_stage(event.attr_str("from_status"));
        let to = normalize_stage(event.attr_str("to_status"));
        for (index, (_field, _label, want_from, want_to)) in STABILITY_FLIPS.iter().enumerate() {
            if from == *want_from && to == *want_to {
                counts[index] += 1;
            }
        }
    }
    counts
}

/// analysis.jira.stability: DORA's instability factor from tracker data.
pub fn stability(
    court: &Court,
    data: &JiraData,
    sub: &crate::substrate::Substrate,
    window: (i64, i64),
) -> Json {
    // The cohort is the completed stories created in the window; the substrate
    // already derived exactly those cycles (one per story, in the window).
    let mut cohort: Vec<&Story> = Vec::new();
    for story in &data.stories {
        let start = match story.start() {
            Some(start) => start,
            None => continue,
        };
        if start < window.0 || start > window.1 {
            continue;
        }
        let cycle = match sub.cycles.get(&story.key) {
            Some(cycle) => cycle,
            None => continue,
        };
        let completed = match (cycle.get("created"), cycle.get("done")) {
            (Some(created), Some(done)) => done > created,
            _ => false,
        };
        if completed {
            cohort.push(story);
        }
    }
    let n = cohort.len() as i64;
    let hidden = n < MIN_DELIVERIES;
    let mut out = jobject();
    out.set("available", Json::from(!cohort.is_empty()))
        .set("n", Json::from(n))
        .set("min_deliveries", Json::from(MIN_DELIVERIES));
    let mut counts = [0i64; 3];
    let mut items: [Vec<&str>; 3] = [Vec::new(), Vec::new(), Vec::new()];
    for story in &cohort {
        let story_counts = stability_counts(story);
        for (index, count) in story_counts.iter().enumerate() {
            counts[index] += count;
            if *count != 0 {
                items[index].push(story.key.as_str());
            }
        }
    }
    for (index, (field, label, from_stage, to_stage)) in
        STABILITY_FLIPS.iter().enumerate()
    {
        let count = counts[index];
        let mut sorted = items[index].clone();
        sorted.sort_unstable();
        let mut entry = jobject();
        entry
            .set("label", jstr(*label))
            .set("count", Json::from(count))
            .set(
                "rate",
                if n != 0 && !hidden {
                    Json::from(pyr(count as f64 / n as f64, 3))
                } else {
                    Json::Null
                },
            )
            .set(
                "signals",
                Json::Array(vec![jstr(format!("{from_stage} → {to_stage}"))]),
            )
            .set(
                "items",
                Json::Array(sorted.into_iter().map(jstr).collect()),
            );
        if hidden {
            entry.set(
                "note",
                jstr(format!(
                    "{n} deliveries — too few for a rate (minimum {MIN_DELIVERIES})"
                )),
            );
        }
        out.set(field, entry);
    }
    // The bug share needs the Jira issue type, which the store may not carry.
    let typed = cohort
        .iter()
        .filter(|story| story.issue_type.is_some())
        .count() as i64;
    let mut bug_share = jobject();
    if typed == 0 {
        bug_share
            .set("available", Json::from(false))
            .set("count", Json::Null)
            .set("rate", Json::Null)
            .set(
                "reason",
                jstr("the store's issue objects carry no issue type"),
            );
    } else if typed < n {
        bug_share
            .set("available", Json::from(false))
            .set("count", Json::Null)
            .set("rate", Json::Null)
            .set(
                "reason",
                jstr(format!(
                    "only {typed} of {n} stories carry an issue type in this store"
                )),
            );
    } else {
        let bugs = cohort
            .iter()
            .filter(|story| {
                matches!(
                    story
                        .issue_type
                        .as_deref()
                        .unwrap_or("")
                        .trim()
                        .to_lowercase()
                        .as_str(),
                    "bug" | "defect"
                )
            })
            .count() as i64;
        bug_share
            .set("available", Json::from(true))
            .set("label", jstr("bug share"))
            .set("count", Json::from(bugs))
            .set("n", Json::from(n))
            .set(
                "rate",
                if n != 0 && !hidden {
                    Json::from(pyr(bugs as f64 / n as f64, 3))
                } else {
                    Json::Null
                },
            )
            .set("basis", jstr("bug-type stories ÷ deliveries"))
            .set("proxy", Json::from(true))
            .set(
                "note",
                jstr(
                    "a labelled proxy for a rework rate: a bug-type story is not \
                     proof that the bug came from a failed change",
                ),
            );
    }
    out.set("bug_share", bug_share);
    let proxy = counts[0] + counts[1];
    let mut proxy_block = jobject();
    proxy_block
        .set("label", jstr("rework proxy"))
        .set("count", Json::from(proxy))
        .set(
            "rate",
            if n != 0 && !hidden {
                Json::from(pyr(proxy as f64 / n as f64, 3))
            } else {
                Json::Null
            },
        )
        .set("basis", jstr("reopened or failed verification / deliveries"))
        .set("proxy", Json::from(true))
        .set(
            "note",
            jstr("not DORA's rework rate: this store has no deploy or incident data"),
        );
    out.set("rework_proxy", proxy_block);

    let mut merged = 0i64;
    let mut no_approval: Vec<&str> = Vec::new();
    for state in &court.prs {
        if state.pr.created_ts < window.0 || state.pr.created_ts > window.1 {
            continue;
        }
        if state.pr.state != "merged" {
            continue;
        }
        merged += 1;
        if !state.events.iter().any(|event| event.activity == "pr_approved") {
            no_approval.push(state.pr.object_id.as_str());
        }
    }
    no_approval.sort_unstable();
    let mut zero = jobject();
    zero.set("label", jstr("merged with no approval"))
        .set("count", Json::from(no_approval.len() as i64))
        .set("n", Json::from(merged))
        .set(
            "rate",
            if merged != 0 {
                Json::from(pyr(no_approval.len() as f64 / merged as f64, 3))
            } else {
                Json::Null
            },
        )
        .set(
            "items",
            Json::Array(no_approval.into_iter().map(jstr).collect()),
        );
    out.set("zero_approval_merges", zero);
    out.set(
        "basis",
        jstr(
            "each direct rate is a loop-back count ÷ deliveries in the window; the \
             bug share and the rework proxy are labelled proxies, never DORA's \
             change-failure or rework rate (no deploy/incident source)",
        ),
    )
    .set(
        "note",
        note(
            data,
            "no STORY objects in this store: there is no status history to derive \
             loop-back rates from",
            !cohort.is_empty(),
        ),
    );
    out
}

/// Where a bounce is over: the story reached the stage it fell out of again.
const REWORK_FLIPS: [(&str, &str, &str); 2] = [
    ("failed_verification", "in_verification", "in_progress"),
    ("review_bounces", "in_review", "in_progress"),
];

fn rework_recovery(group: &str) -> &'static [&'static str] {
    match group {
        "failed_verification" => &["in_verification", "done"],
        _ => &["in_review", "in_verification", "done"],
    }
}

/// analysis.jira._rework_group: one signal group's rows, count and hours.
fn rework_group(label: &str, note: &str, mut rows: Vec<Json>) -> Json {
    rows.sort_by(|left, right| {
        (-get_num(left, "hours").unwrap_or(0.0))
            .partial_cmp(&-get_num(right, "hours").unwrap_or(0.0))
            .unwrap_or(std::cmp::Ordering::Equal)
            .then(get_text(left, "key").unwrap_or("").cmp(get_text(right, "key").unwrap_or("")))
            .then(get_int(left, "number").unwrap_or(0).cmp(&get_int(right, "number").unwrap_or(0)))
    });
    let count: i64 = rows.iter().map(|row| get_int(row, "count").unwrap_or(0)).sum();
    let stories = {
        let mut keys: Vec<&str> = rows
            .iter()
            .map(|row| get_text(row, "key").unwrap_or(""))
            .filter(|key| !key.is_empty())
            .collect();
        keys.sort_unstable();
        keys.dedup();
        keys.len()
    };
    let total: f64 = crate::metrics::py_sum(rows.iter().map(|row| get_num(row, "hours").unwrap_or(0.0)));
    let mut out = jobject();
    out.set("label", jstr(label))
        .set("note", jstr(note))
        .set("count", Json::from(count))
        .set("stories", Json::from(stories as i64))
        .set("hours", Json::from(pyr(total, 2)))
        .set("rows", Json::Array(rows))
        .set("affected", Json::from(stories > 0));
    out
}

/// analysis.jira.rework: story-level rework over the whole store (prd/51).
///
/// The cohort is every story in the store, not the Rules window, so the cycle
/// of each one is derived here when the substrate (which is window-scoped) does
/// not carry it. The derivation is a pure function of the story, so reusing the
/// substrate's copy can never read a different answer.
pub fn rework(
    court: &Court,
    data: &JiraData,
    sub: &crate::substrate::Substrate,
    calendar: Option<&Calendar>,
) -> Json {
    // All 2,361 cycles are derived here (the Python memoises them per Story, and
    // the aging thresholds ask for the same ones), so `rework` and the aging
    // block share one store-wide map on the substrate.
    let cycle_of = |story: &Story| -> Option<&crate::cycle::Cycle> {
        sub.cycle(court, data, story)
    };
    let hours_between = |person: Option<&str>, t1: i64, t2: i64| -> f64 {
        if t2 > t1 {
            crate::metrics::pyr(crate::cycle::raw_hours(calendar, person, t1, t2), 2)
        } else {
            0.0
        }
    };
    let mut reopened: Vec<Json> = Vec::new();
    let mut verification: Vec<Json> = Vec::new();
    let mut bounces: Vec<Json> = Vec::new();
    let mut unmerged: Vec<Json> = Vec::new();
    for story in &data.stories {
        let cycle = match cycle_of(story) {
            Some(cycle) => cycle,
            None => continue,
        };
        let status: Vec<&StoryEvent> = story
            .events
            .iter()
            .filter(|event| event.activity == "status_changed")
            .collect();
        let flips: Vec<&&StoryEvent> = status
            .iter()
            .filter(|event| {
                normalize_stage(event.attr_str("from_status")) == "done"
                    && normalize_stage(event.attr_str("to_status")) == "ready"
            })
            .collect();
        if !flips.is_empty() {
            let first_done = cycle.get("first_done").or(Some(flips[0].ts));
            let final_done = cycle.get("done");
            let end = final_done.unwrap_or(court.snapshot);
            let hours = match first_done {
                Some(first_done) => hours_between(story.actor.as_deref(), first_done, end),
                None => 0.0,
            };
            let mut row = jobject();
            row.set("kind", jstr("story"))
                .set("object_id", Json::from(story.object_id.clone()))
                .set("key", Json::from(story.key.clone()))
                .set("tickets", Json::Array(vec![Json::from(story.key.clone())]))
                .set("points", jopt_int(story.points))
                .set("count", Json::from(flips.len() as i64))
                .set("hours", Json::from(hours))
                .set("first_done", jopt_str(first_done.map(metrics::iso)))
                .set("final_done", jopt_str(final_done.map(metrics::iso)))
                .set("open", Json::from(final_done.is_none()))
                .set(
                    "events",
                    Json::Array(
                        flips
                            .iter()
                            .map(|event| {
                                let mut item = jobject();
                                item.set("ts", Json::from(metrics::iso(event.ts)))
                                    .set("from", jstr("done"))
                                    .set("to", jstr("ready"));
                                item
                            })
                            .collect(),
                    ),
                )
                .set("affected", Json::from(true));
            reopened.push(row);
        }
        let end = cycle.get("done").unwrap_or(court.snapshot);
        for (group, from_stage, to_stage) in REWORK_FLIPS {
            let recovered = rework_recovery(group);
            let mut loops: Vec<Json> = Vec::new();
            for (index, event) in status.iter().enumerate() {
                if normalize_stage(event.attr_str("from_status")) != from_stage {
                    continue;
                }
                if normalize_stage(event.attr_str("to_status")) != to_stage {
                    continue;
                }
                let recovered_at = status[index + 1..]
                    .iter()
                    .find(|later| recovered.contains(&normalize_stage(later.attr_str("to_status"))))
                    .map(|later| later.ts)
                    .unwrap_or(end);
                let hours = hours_between(story.actor.as_deref(), event.ts, recovered_at);
                let mut loop_row = jobject();
                loop_row
                    .set("ts", Json::from(metrics::iso(event.ts)))
                    .set("from", jstr(from_stage))
                    .set("to", jstr(to_stage))
                    .set("recovered", Json::from(metrics::iso(recovered_at)))
                    .set("hours", Json::from(hours));
                loops.push(loop_row);
            }
            if loops.is_empty() {
                continue;
            }
            let total = crate::metrics::py_sum(
                loops
                    .iter()
                    .map(|item| item.get("hours").and_then(|v| v.as_f64()).unwrap_or(0.0)),
            );
            let mut row = jobject();
            row.set("kind", jstr("story"))
                .set("object_id", Json::from(story.object_id.clone()))
                .set("key", Json::from(story.key.clone()))
                .set("tickets", Json::Array(vec![Json::from(story.key.clone())]))
                .set("points", jopt_int(story.points))
                .set("count", Json::from(loops.len() as i64))
                .set("hours", Json::from(pyr(total, 2)))
                .set("events", Json::Array(loops))
                .set("affected", Json::from(true));
            if group == "failed_verification" {
                verification.push(row);
            } else {
                bounces.push(row);
            }
        }
        for state in pr_states(court, story) {
            let pr = &state.pr;
            if pr.state == "merged" {
                continue;
            }
            let latest = match court.intervals_of(state).last() {
                Some(latest) if !latest.roster.is_empty() => latest,
                _ => continue,
            };
            let mut approved: Vec<&str> = latest.approved.to_vec();
            approved.sort_unstable();
            let mut roster: Vec<&str> = latest.roster.to_vec();
            roster.sort_unstable();
            if approved.is_empty() || approved != roster {
                continue;
            }
            let approved_at = match state
                .events
                .iter()
                .filter(|event| event.activity == "pr_approved")
                .map(|event| event.ts)
                .max()
            {
                Some(stamp) => stamp,
                None => continue,
            };
            let closed_at = pr.closed_ts;
            let end = closed_at.unwrap_or(court.snapshot);
            let hours = hours_between(Some(pr.actor.as_str()), approved_at, end);
            let closed_by = state
                .events
                .iter()
                .rev()
                .find(|event| event.activity == "pr_declined" || event.activity == "pr_closed")
                .map(|event| event.actor.to_string());
            let repo_short = pr.repo.rsplit('/').next().unwrap_or(&pr.repo).to_string();
            let mut row = jobject();
            row.set("kind", jstr("pr"))
                .set("object_id", Json::from(pr.object_id.clone()))
                .set("key", Json::from(story.key.clone()))
                .set("tickets", Json::Array(vec![Json::from(story.key.clone())]))
                .set("id", Json::from(format!("{repo_short}#{}", pr.pr_id)))
                .set("number", Json::from(pr.pr_id))
                .set("repo", Json::from(pr.repo.clone()))
                .set("repo_short", Json::from(repo_short.clone()))
                .set("state", jopt_str(Some(pr.state.clone())))
                .set("author", jopt_str(Some(pr.actor.to_string())))
                .set("points", jopt_int(story.points))
                .set("count", Json::from(1))
                .set("hours", Json::from(hours))
                .set(
                    "approved_by",
                    Json::Array(approved.iter().map(|person| jstr(*person)).collect()),
                )
                .set("approved_at", Json::from(metrics::iso(approved_at)))
                .set("closed_at", jopt_str(closed_at.map(metrics::iso)))
                .set("closed_by", jopt_str(closed_by.clone()))
                .set(
                    "bot_closed",
                    Json::from(
                        closed_by
                            .as_ref()
                            .map(|person| court.bots.contains(person))
                            .unwrap_or(false),
                    ),
                )
                .set(
                    "waiting_on",
                    Json::Array(vec![Json::from(pr.actor.to_string())]),
                )
                .set("affected", Json::from(true));
            unmerged.push(row);
        }
    }
    let reopened_group = rework_group(
        "reopened after done",
        "a done → ready flip: the story came back after it was closed",
        reopened,
    );
    let verification_group = rework_group(
        "failed verification",
        "in verification → in progress: QA sent the story back",
        verification,
    );
    let bounce_group = rework_group(
        "review bounces",
        "in review → in progress: review sent the story back",
        bounces,
    );
    let unmerged_group = rework_group(
        "approved but never merged",
        "every reviewer approved and the PR never merged",
        unmerged,
    );
    let groups = [
        &reopened_group,
        &verification_group,
        &bounce_group,
        &unmerged_group,
    ];
    let count: i64 = groups
        .iter()
        .map(|group| group.get("count").and_then(|v| v.as_i64()).unwrap_or(0))
        .sum();
    let hours = pyr(
        crate::metrics::py_sum(
            groups
                .iter()
                .map(|group| group.get("hours").and_then(|v| v.as_f64()).unwrap_or(0.0)),
        ),
        2,
    );
    let mut out = jobject();
    out.set("available", Json::from(!data.stories.is_empty()))
        .set(
            "scope",
            jstr(
                "every story in the store unless a repo scope narrows it (not the \
                 Rules window)",
            ),
        )
        .set("stories", Json::from(data.stories.len() as i64))
        .set("reopened", reopened_group)
        .set("failed_verification", verification_group)
        .set("review_bounces", bounce_group)
        .set("approved_unmerged", unmerged_group)
        .set("count", Json::from(count))
        .set("hours", Json::from(hours))
        .set(
            "basis",
            jstr(
                "reopened = done → ready flips, priced first done → final done (or \
                 the snapshot); a verification/review bounce is priced from the \
                 backward flip to the next return to that stage (or done); an \
                 approved-but-unmerged PR is priced final approval → its close (or \
                 the snapshot)",
            ),
        )
        .set(
            "note",
            note(
                data,
                "no STORY objects in this store: there is no status history to \
                 derive rework from",
                !data.stories.is_empty(),
            ),
        );
    out
}
