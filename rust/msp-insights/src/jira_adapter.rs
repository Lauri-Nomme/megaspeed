//! The ticket layer as columns, projected from the one loaded `JiraData`.
//!
//! The Python side rebuilds `analysis.jira.load`'s objects from these columns;
//! the load itself (one SQL scan and one attribute parse) lives in `jira.rs`
//! and is cached on the handle, so a route that reads both the Rust ticket
//! layer and the adapter never scans or parses twice.

use crate::jira::JiraData;
use crate::json::*;

/// The adapter's one column declaration (wire order); the Python reader test
/// checks its keys against the adapter dict.
pub const COLUMN_KEYS: &[&str] = &[
    "story_object_id", "story_key", "story_actor", "story_state", "story_created",
    "story_closed", "story_attributes", "epic_object_id", "epic_key", "epic_actor",
    "epic_state", "epic_created", "epic_closed", "epic_attributes", "sprint_object_id",
    "sprint_id", "sprint_no", "sprint_state", "sprint_start", "sprint_end",
    "sprint_planned_end", "sprint_goal_class", "story_event_owner", "story_event_key",
    "story_event_ts", "story_event_activity", "story_event_actor",
    "story_event_attributes", "story_event_sprints", "epic_event_owner",
    "epic_event_key", "epic_event_ts", "epic_event_activity", "epic_event_actor",
    "epic_event_attributes", "epic_event_sprints",
];

/// The parallel columns `analysis.jira.load`'s consumer expects.
///
/// `with_events = false` skips the event columns' population: a caller that
/// only needs the stories' fields (the reviews digest's data gaps) must not
/// materialise 37k event dicts.
pub fn to_json(data: &JiraData, with_events: bool) -> Json {
    let mut story_object_id: Vec<Json> = Vec::new();
    let mut story_key: Vec<Json> = Vec::new();
    let mut story_actor: Vec<Json> = Vec::new();
    let mut story_state: Vec<Json> = Vec::new();
    let mut story_created: Vec<Json> = Vec::new();
    let mut story_closed: Vec<Json> = Vec::new();
    let mut story_attributes: Vec<Json> = Vec::new();
    for story in &data.stories {
        story_object_id.push(jstr(&story.object_id));
        story_key.push(jstr(&story.key));
        story_actor.push(jopt_str(story.actor.clone()));
        story_state.push(jopt_str(story.state.clone()));
        story_created.push(jopt_int(story.created));
        story_closed.push(jopt_int(story.closed));
        story_attributes.push(jstr(&story.attributes));
    }
    let mut epic_object_id: Vec<Json> = Vec::new();
    let mut epic_key: Vec<Json> = Vec::new();
    let mut epic_actor: Vec<Json> = Vec::new();
    let mut epic_state: Vec<Json> = Vec::new();
    let mut epic_created: Vec<Json> = Vec::new();
    let mut epic_closed: Vec<Json> = Vec::new();
    let mut epic_attributes: Vec<Json> = Vec::new();
    for epic in &data.epic_rows {
        epic_object_id.push(jstr(&epic.object_id));
        epic_key.push(jstr(&epic.key));
        epic_actor.push(jopt_str(epic.actor.clone()));
        epic_state.push(jopt_str(epic.state.clone()));
        epic_created.push(jopt_int(epic.created));
        epic_closed.push(jopt_int(epic.closed));
        epic_attributes.push(jstr(&epic.attributes));
    }
    let mut sprint_object_id: Vec<Json> = Vec::new();
    let mut sprint_id: Vec<Json> = Vec::new();
    let mut sprint_no: Vec<Json> = Vec::new();
    let mut sprint_state: Vec<Json> = Vec::new();
    let mut sprint_start: Vec<Json> = Vec::new();
    let mut sprint_end: Vec<Json> = Vec::new();
    let mut sprint_planned_end: Vec<Json> = Vec::new();
    let mut sprint_goal_class: Vec<Json> = Vec::new();
    for sprint in &data.sprint_rows {
        sprint_object_id.push(jstr(&sprint.object_id));
        sprint_id.push(jopt_int(sprint.id));
        sprint_no.push(jopt_int(sprint.sprint_no));
        sprint_state.push(jopt_str(sprint.state.clone()));
        sprint_start.push(jopt_int(sprint.start));
        sprint_end.push(jopt_int(sprint.end));
        sprint_planned_end.push(jopt_str(sprint.planned_end.clone()));
        sprint_goal_class.push(jopt_str(sprint.goal_class.clone()));
    }
    let mut story_owner: Vec<Json> = Vec::new();
    let mut story_event_key: Vec<Json> = Vec::new();
    let mut story_event_ts: Vec<Json> = Vec::new();
    let mut story_event_activity: Vec<Json> = Vec::new();
    let mut story_event_actor: Vec<Json> = Vec::new();
    let mut story_event_attributes: Vec<Json> = Vec::new();
    let mut story_event_sprints: Vec<Json> = Vec::new();
    let mut epic_owner: Vec<Json> = Vec::new();
    let mut epic_event_key: Vec<Json> = Vec::new();
    let mut epic_event_ts: Vec<Json> = Vec::new();
    let mut epic_event_activity: Vec<Json> = Vec::new();
    let mut epic_event_actor: Vec<Json> = Vec::new();
    let mut epic_event_attributes: Vec<Json> = Vec::new();
    let mut epic_event_sprints: Vec<Json> = Vec::new();
    if with_events {
        for (index, story) in data.stories.iter().enumerate() {
            for event in &story.events {
                story_owner.push(Json::from(index as i64));
                story_event_key.push(jstr(&event.key));
                story_event_ts.push(Json::from(event.ts));
                story_event_activity.push(jstr(&event.activity));
                story_event_actor.push(jstr(&event.actor));
                story_event_attributes.push(jstr(&event.raw_attributes));
                story_event_sprints.push(jstr(event.sprints.join("\u{1f}")));
            }
        }
        for (index, epic) in data.epic_rows.iter().enumerate() {
            for event in &epic.events {
                epic_owner.push(Json::from(index as i64));
                epic_event_key.push(jstr(&event.key));
                epic_event_ts.push(Json::from(event.ts));
                epic_event_activity.push(jstr(&event.activity));
                epic_event_actor.push(jstr(&event.actor));
                epic_event_attributes.push(jstr(&event.attributes));
                epic_event_sprints.push(jstr(event.sprints.join("\u{1f}")));
            }
        }
    }
    let mut out = jobject();
    out.set("story_object_id", Json::Array(story_object_id))
        .set("story_key", Json::Array(story_key))
        .set("story_actor", Json::Array(story_actor))
        .set("story_state", Json::Array(story_state))
        .set("story_created", Json::Array(story_created))
        .set("story_closed", Json::Array(story_closed))
        .set("story_attributes", Json::Array(story_attributes))
        .set("epic_object_id", Json::Array(epic_object_id))
        .set("epic_key", Json::Array(epic_key))
        .set("epic_actor", Json::Array(epic_actor))
        .set("epic_state", Json::Array(epic_state))
        .set("epic_created", Json::Array(epic_created))
        .set("epic_closed", Json::Array(epic_closed))
        .set("epic_attributes", Json::Array(epic_attributes))
        .set("sprint_object_id", Json::Array(sprint_object_id))
        .set("sprint_id", Json::Array(sprint_id))
        .set("sprint_no", Json::Array(sprint_no))
        .set("sprint_state", Json::Array(sprint_state))
        .set("sprint_start", Json::Array(sprint_start))
        .set("sprint_end", Json::Array(sprint_end))
        .set("sprint_planned_end", Json::Array(sprint_planned_end))
        .set("sprint_goal_class", Json::Array(sprint_goal_class))
        .set("story_event_owner", Json::Array(story_owner))
        .set("story_event_key", Json::Array(story_event_key))
        .set("story_event_ts", Json::Array(story_event_ts))
        .set("story_event_activity", Json::Array(story_event_activity))
        .set("story_event_actor", Json::Array(story_event_actor))
        .set("story_event_attributes", Json::Array(story_event_attributes))
        .set("story_event_sprints", Json::Array(story_event_sprints))
        .set("epic_event_owner", Json::Array(epic_owner))
        .set("epic_event_key", Json::Array(epic_event_key))
        .set("epic_event_ts", Json::Array(epic_event_ts))
        .set("epic_event_activity", Json::Array(epic_event_activity))
        .set("epic_event_actor", Json::Array(epic_event_actor))
        .set("epic_event_attributes", Json::Array(epic_event_attributes))
        .set("epic_event_sprints", Json::Array(epic_event_sprints));
    out
}


