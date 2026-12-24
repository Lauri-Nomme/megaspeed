//! The ticket layer: stories, their status history, and the derived cycle
//! boundaries (analysis/jira.py).

use std::collections::HashMap;

use serde_json::Value;

use crate::calendar::Calendar;
use crate::duck::{Col, Duckdb};
use crate::json::*;
use crate::metrics::{self, pyr};
use crate::model::{Court, PrState};

pub const POINT_CHURN_SHARE_TARGET: f64 = 0.10;

#[derive(Clone, Debug)]
pub struct StoryEvent {
    pub key: String,
    pub ts: i64,
    pub activity: String,
    pub actor: String,
    pub attributes: Value,
}

impl StoryEvent {
    pub fn attr_str(&self, key: &str) -> Option<&str> {
        self.attributes.get(key).and_then(|value| value.as_str())
    }
    pub fn attr_i64(&self, key: &str) -> Option<i64> {
        self.attributes.get(key).and_then(|value| value.as_i64())
    }
}

#[derive(Clone, Debug)]
pub struct Story {
    pub object_id: String,
    pub key: String,
    pub actor: Option<String>,
    pub state: Option<String>,
    pub created: Option<i64>,
    pub closed: Option<i64>,
    pub points: Option<i64>,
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

#[derive(Clone, Debug)]
pub struct SprintRow {
    pub object_id: String,
    pub id: Option<i64>,
    pub sprint_no: Option<i64>,
    pub state: Option<String>,
    pub start: Option<i64>,
    pub end: Option<i64>,
    pub planned_end: Option<String>,
}

pub struct JiraData {
    pub stories: Vec<Story>,
    pub sprint_rows: Vec<SprintRow>,
    pub sprints: i64,
    pub epics: i64,
    pub events: i64,
    pub note: Option<String>,
}

impl JiraData {
    pub fn available(&self) -> bool {
        !self.stories.is_empty()
    }
}

/// analysis.jira.load, as far as the cycle boundary needs it: the STORY objects
/// with their attributes, their events, and the PR states joined on the key.
pub fn load(db: &mut Duckdb, court: &Court) -> Result<JiraData, String> {
    let mut stories: Vec<Story> = Vec::new();
    let mut sprint_rows: Vec<SprintRow> = Vec::new();
    let mut sprints = 0i64;
    let mut epics = 0i64;
    let mut query = db.query(
        "select object_type, object_id, coalesce(array_to_string(ticket_keys, chr(31)), ''), \
         coalesce(actor, ''), coalesce(state, ''), epoch_us(created_at), epoch_us(closed_at), \
         coalesce(cast(attributes as varchar), '') from objects \
         where object_type in ('STORY','EPIC','SPRINT') order by object_type, object_id",
        &[Col::Text, Col::Text, Col::Text, Col::Text, Col::Text, Col::Int, Col::Int, Col::Text],
    )?;
    while let Some(row) = query.next() {
        let kind = row[0].text();
        match kind.as_str() {
            "SPRINT" => {
                sprints += 1;
                let object_id = row[1].text();
                let attributes: Value =
                    serde_json::from_str(&row[7].text()).unwrap_or(Value::Null);
                let id = object_id
                    .split_once('#')
                    .and_then(|(_head, rest)| rest.parse::<i64>().ok());
                sprint_rows.push(SprintRow {
                    object_id,
                    id,
                    sprint_no: attributes.get("sprint_no").and_then(|value| value.as_i64()),
                    state: match row[4].text() {
                        text if text.is_empty() => None,
                        text => Some(text),
                    },
                    start: row[5].opt_int(),
                    end: row[6].opt_int(),
                    planned_end: attributes
                        .get("end_date")
                        .and_then(|value| value.as_str())
                        .map(|text| text.to_string()),
                });
            }
            "EPIC" => epics += 1,
            "STORY" => {
                let object_id = row[1].text();
                let attributes: Value = serde_json::from_str(&row[7].text()).unwrap_or(Value::Null);
                let key = row[2]
                    .text()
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
                let actor = match row[3].text() {
                    text if text.is_empty() => None,
                    text => Some(text),
                };
                let state = match row[4].text() {
                    text if text.is_empty() => None,
                    text => Some(text),
                };
                stories.push(Story {
                    object_id,
                    key,
                    actor,
                    state,
                    created: row[5].opt_int(),
                    closed: row[6].opt_int(),
                    points: attributes.get("points").and_then(|value| value.as_i64()),
                    events: Vec::new(),
                    prs: Vec::new(),
                });
            }
            _ => {}
        }
    }
    drop(query);

    // Story events: one row per (event, STORY link), replies excluded.
    let mut by_id: HashMap<String, usize> = HashMap::new();
    for (index, story) in stories.iter().enumerate() {
        by_id.insert(story.object_id.clone(), index);
    }
    let mut query = db.query(
        "select e.event_key, epoch_us(e.ts), e.activity, e.actor, \
         coalesce(cast(e.attributes as varchar), ''), eo.object_id \
         from events e join event_objects eo on eo.event_key = e.event_key \
         where eo.object_type = 'STORY' \
         and coalesce(json_extract_string(e.attributes, '$.reply'), 'false') <> 'true' \
         order by e.ts asc, e.event_key asc",
        &[Col::Text, Col::Int, Col::Text, Col::Text, Col::Text, Col::Text],
    )?;
    let mut event_count = 0i64;
    while let Some(row) = query.next() {
        let object_id = row[5].text();
        let index = match by_id.get(&object_id) {
            Some(index) => *index,
            None => continue,
        };
        let attributes: Value = serde_json::from_str(&row[4].text()).unwrap_or(Value::Null);
        stories[index].events.push(StoryEvent {
            key: row[0].text(),
            ts: row[1].int(),
            activity: row[2].text(),
            actor: row[3].text(),
            attributes,
        });
        event_count += 1;
    }
    drop(query);
    for story in stories.iter_mut() {
        story
            .events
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

    Ok(JiraData {
        stories,
        sprint_rows,
        sprints,
        epics,
        events: event_count,
        note: None,
    })
}

/// analysis.jira.cohort: stories created in the window.
pub fn cohort<'a>(data: &'a JiraData, window: (i64, i64)) -> Vec<&'a Story> {
    data.stories
        .iter()
        .filter(|story| match story.start() {
            Some(start) => start >= window.0 && start <= window.1,
            None => false,
        })
        .collect()
}

/// analysis.jira._share: a four-digit share, or 0.0 when the whole is empty.
pub fn share(part: f64, whole: f64) -> f64 {
    if whole == 0.0 {
        0.0
    } else {
        pyr(part / whole, 4)
    }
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
pub fn point_churn(data: &JiraData, window: (i64, i64)) -> Json {
    let stories = cohort(data, window);
    let mut rows: Vec<Json> = Vec::new();
    let mut pointed_stories = 0i64;
    let mut churned_events = 0i64;
    for story in &stories {
        let pointed = story.of("pointed");
        if !pointed.is_empty() {
            pointed_stories += 1;
        }
        let started = match first_status(story, "in_progress") {
            Some(started) => started,
            None => continue,
        };
        // One pass instead of collecting the churned events: the row needs the
        // count and the last one, and the collect allocated a Vec per story.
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
        let after_count = after_count as usize;
        churned_events += after_count as i64;
        let last = match last {
            Some(last) => last,
            None => continue,
        };
        let points = last
            .attr_i64("points")
            .or(story.points)
            .map(Json::from)
            .unwrap_or(Json::Null);
        let mut row = jobject();
        row.set("kind", jstr("story"))
            .set("object_id", Json::from(story.object_id.clone()))
            .set("key", Json::from(story.key.clone()))
            .set(
                "tickets",
                Json::Array(vec![Json::from(story.key.clone())]),
            )
            .set("events", Json::from(after_count as i64))
            .set("started", Json::from(metrics::iso(started)))
            .set("last_pointed", Json::from(metrics::iso(last.ts)))
            .set("points", points)
            .set("object_points", jopt_int(story.points))
            .set("affected", Json::from(true));
        rows.push(row);
    }
    let churned = rows.len() as i64;
    let mut out = jobject();
    out.set("available", Json::from(pointed_stories > 0))
        .set("stories", Json::from(stories.len() as i64))
        .set("stories_pointed", Json::from(pointed_stories))
        .set("churned", Json::from(churned))
        .set("churned_events", Json::from(churned_events))
        .set(
            "share",
            Json::from(share(churned as f64, pointed_stories as f64)),
        )
        .set("rows", Json::Array(rows))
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
                pointed_stories > 0,
            ),
        );
    out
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
    let measured = metrics::median(&spans);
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
