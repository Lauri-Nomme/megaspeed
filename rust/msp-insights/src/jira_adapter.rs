//! The ticket layer as columns: STORY/EPIC objects with their raw attributes,
//! the SPRINT objects, and the STORY/EPIC events with their raw attributes and
//! SPRINT links — exactly what `analysis.jira.load` reads, so the Python side
//! can rebuild the same `Story`/`JiraData` objects without the DuckDB loader.

use crate::duck::{Col, Duckdb};
use crate::json::*;

pub struct AdapterStory {
    pub object_id: String,
    pub key: String,
    pub actor: Option<String>,
    pub state: Option<String>,
    pub created: Option<i64>,
    pub closed: Option<i64>,
    /// The object's raw `attributes` JSON (the loader parses it).
    pub attributes: String,
}

pub struct AdapterEpic {
    pub object_id: String,
    pub key: String,
    pub actor: Option<String>,
    pub state: Option<String>,
    pub created: Option<i64>,
    pub closed: Option<i64>,
    pub attributes: String,
}

pub struct AdapterSprint {
    pub object_id: String,
    pub id: Option<i64>,
    pub sprint_no: Option<i64>,
    pub state: Option<String>,
    pub start: Option<i64>,
    pub end: Option<i64>,
    pub planned_end: Option<String>,
    pub goal_class: Option<String>,
}

pub struct AdapterEvent {
    /// The owner's index in the story or epic list.
    pub owner: usize,
    pub key: String,
    pub ts: i64,
    pub activity: String,
    pub actor: String,
    /// The event's raw `attributes` JSON.
    pub attributes: String,
    /// The SPRINT object ids the event links to, in link order.
    pub sprints: Vec<String>,
}

pub struct JiraAdapter {
    pub stories: Vec<AdapterStory>,
    pub epics: Vec<AdapterEpic>,
    pub sprints: Vec<AdapterSprint>,
    pub story_events: Vec<AdapterEvent>,
    pub epic_events: Vec<AdapterEvent>,
}

fn optional(text: String) -> Option<String> {
    if text.is_empty() {
        None
    } else {
        Some(text)
    }
}

fn key_of(object_id: &str, ticket_keys: &str) -> String {
    ticket_keys
        .split('\u{1f}')
        .next()
        .filter(|text| !text.is_empty())
        .map(|text| text.to_string())
        .unwrap_or_else(|| {
            object_id
                .split_once(':')
                .map(|(_kind, rest)| rest.to_string())
                .unwrap_or_default()
        })
}

/// analysis.jira.load's three reads, with the raw attributes kept.
///
/// `with_events` = false skips the event and event→sprint reads: a caller that
/// only needs the stories' fields (the reviews digest's data gaps) does not pay
/// for 37k event rows.
pub fn load(db: &mut Duckdb, with_events: bool) -> Result<JiraAdapter, String> {
    let mut stories: Vec<AdapterStory> = Vec::new();
    let mut epics: Vec<AdapterEpic> = Vec::new();
    let mut sprints: Vec<AdapterSprint> = Vec::new();
    let mut query = db.query(
        "select object_type, object_id, coalesce(array_to_string(ticket_keys, chr(31)), ''), \
         coalesce(actor, ''), coalesce(state, ''), epoch_us(created_at), epoch_us(closed_at), \
         coalesce(cast(attributes as varchar), '') from objects \
         where object_type in ('STORY','EPIC','SPRINT') order by object_type, object_id",
        &[Col::Text, Col::Text, Col::Text, Col::Text, Col::Text, Col::Int, Col::Int, Col::Text],
    )?;
    while let Some(row) = query.next() {
        let kind = row[0].text();
        let object_id = row[1].text();
        let key = key_of(&object_id, &row[2].text());
        match kind.as_str() {
            "STORY" => stories.push(AdapterStory {
                object_id,
                key,
                actor: optional(row[3].text()),
                state: optional(row[4].text()),
                created: row[5].opt_int(),
                closed: row[6].opt_int(),
                attributes: row[7].text(),
            }),
            "EPIC" => epics.push(AdapterEpic {
                object_id,
                key,
                actor: optional(row[3].text()),
                state: optional(row[4].text()),
                created: row[5].opt_int(),
                closed: row[6].opt_int(),
                attributes: row[7].text(),
            }),
            "SPRINT" => {
                let id = object_id
                    .split_once('#')
                    .and_then(|(_head, rest)| rest.parse::<i64>().ok());
                let attributes: serde_json::Value =
                    serde_json::from_str(&row[7].text()).unwrap_or(serde_json::Value::Null);
                sprints.push(AdapterSprint {
                    object_id,
                    id,
                    sprint_no: attributes
                        .get("sprint_no")
                        .and_then(|value| value.as_i64()),
                    state: optional(row[4].text()),
                    start: row[5].opt_int(),
                    end: row[6].opt_int(),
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
            _ => {}
        }
    }
    drop(query);

    let mut story_events: Vec<AdapterEvent> = Vec::new();
    let mut epic_events: Vec<AdapterEvent> = Vec::new();
    if !with_events {
        return Ok(JiraAdapter {
            stories,
            epics,
            sprints,
            story_events,
            epic_events,
        });
    }
    // The sprint links an event names, in link order (analysis.jira's
    // SPRINT_LINK_SQL), so a membership written by an older reducer still
    // answers.
    let mut links: std::collections::HashMap<String, Vec<String>> =
        std::collections::HashMap::new();
    let mut query = db.query(
        "select event_key, object_id from event_objects where object_type = 'SPRINT' \
         order by event_key, object_id",
        &[Col::Text, Col::Text],
    )?;
    while let Some(row) = query.next() {
        links
            .entry(row[0].text())
            .or_default()
            .push(row[1].text());
    }
    drop(query);

    let mut story_index: std::collections::HashMap<String, usize> =
        std::collections::HashMap::new();
    for (index, story) in stories.iter().enumerate() {
        story_index.insert(story.object_id.clone(), index);
    }
    let mut epic_index: std::collections::HashMap<String, usize> =
        std::collections::HashMap::new();
    for (index, epic) in epics.iter().enumerate() {
        epic_index.insert(epic.object_id.clone(), index);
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
    while let Some(row) = query.next() {
        let event_key = row[0].text();
        let owner_id = row[6].text();
        let event = AdapterEvent {
            owner: 0,
            key: event_key.clone(),
            ts: row[1].int(),
            activity: row[2].text(),
            actor: row[3].text(),
            attributes: row[4].text(),
            sprints: links.get(&event_key).cloned().unwrap_or_default(),
        };
        match row[5].text().as_str() {
            "STORY" => {
                if let Some(index) = story_index.get(&owner_id) {
                    story_events.push(AdapterEvent {
                        owner: *index,
                        ..event
                    });
                }
            }
            "EPIC" => {
                if let Some(index) = epic_index.get(&owner_id) {
                    epic_events.push(AdapterEvent {
                        owner: *index,
                        ..event
                    });
                }
            }
            _ => {}
        }
    }
    Ok(JiraAdapter {
        stories,
        epics,
        sprints,
        story_events,
        epic_events,
    })
}

impl JiraAdapter {
    /// Parallel columns, so 45k event dicts do not cross the seam one by one.
    pub fn to_json(&self) -> Json {
        let mut out = jobject();
        let mut story_object_id: Vec<Json> = Vec::new();
        let mut story_key: Vec<Json> = Vec::new();
        let mut story_actor: Vec<Json> = Vec::new();
        let mut story_state: Vec<Json> = Vec::new();
        let mut story_created: Vec<Json> = Vec::new();
        let mut story_closed: Vec<Json> = Vec::new();
        let mut story_attributes: Vec<Json> = Vec::new();
        for story in &self.stories {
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
        for epic in &self.epics {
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
        for sprint in &self.sprints {
            sprint_object_id.push(jstr(&sprint.object_id));
            sprint_id.push(jopt_int(sprint.id));
            sprint_no.push(jopt_int(sprint.sprint_no));
            sprint_state.push(jopt_str(sprint.state.clone()));
            sprint_start.push(jopt_int(sprint.start));
            sprint_end.push(jopt_int(sprint.end));
            sprint_planned_end.push(jopt_str(sprint.planned_end.clone()));
            sprint_goal_class.push(jopt_str(sprint.goal_class.clone()));
        }
        let mut events = |list: &[AdapterEvent]| -> Vec<Json> {
            let mut owner: Vec<Json> = Vec::new();
            let mut key: Vec<Json> = Vec::new();
            let mut ts: Vec<Json> = Vec::new();
            let mut activity: Vec<Json> = Vec::new();
            let mut actor: Vec<Json> = Vec::new();
            let mut attributes: Vec<Json> = Vec::new();
            let mut sprints: Vec<Json> = Vec::new();
            for event in list {
                owner.push(Json::from(event.owner as i64));
                key.push(jstr(&event.key));
                ts.push(Json::from(event.ts));
                activity.push(jstr(&event.activity));
                actor.push(jstr(&event.actor));
                attributes.push(jstr(&event.attributes));
                // joined: 45k events mostly carry none, and one string per
                // event beats a Python list per event across the seam
                sprints.push(jstr(&event.sprints.join("\u{1f}")));
            }
            vec![
                Json::Array(owner),
                Json::Array(key),
                Json::Array(ts),
                Json::Array(activity),
                Json::Array(actor),
                Json::Array(attributes),
                Json::Array(sprints),
            ]
        };
        let story = events(&self.story_events);
        let epic = events(&self.epic_events);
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
            .set("sprint_goal_class", Json::Array(sprint_goal_class));
        for (name, column) in [
            ("story_event_owner", 0),
            ("story_event_key", 1),
            ("story_event_ts", 2),
            ("story_event_activity", 3),
            ("story_event_actor", 4),
            ("story_event_attributes", 5),
            ("story_event_sprints", 6),
        ] {
            out.set(name, story[column].clone());
        }
        for (name, column) in [
            ("epic_event_owner", 0),
            ("epic_event_key", 1),
            ("epic_event_ts", 2),
            ("epic_event_activity", 3),
            ("epic_event_actor", 4),
            ("epic_event_attributes", 5),
            ("epic_event_sprints", 6),
        ] {
            out.set(name, epic[column].clone());
        }
        out
    }
}
