//! analysis.ballcourt.person_legend: who is who, by role, over the same window
//! the rules describe (prd/42 M7, prd/67 W-02).

use std::collections::{BTreeMap, BTreeSet};

use crate::jira::{first_status, JiraData, Story};
use crate::json::*;
use crate::model::Court;

pub const LEGEND_BASIS: &str = "roles, not names: the store holds pseudonyms only. \
sentinel = mandatory approver on every PR; bot = automation, never a constraint; \
story owner = assigned Jira stories, not PRs";

/// The response activities a reviewer's answer is counted from.
const RESPONSE_ACTIONS: [&str; 4] =
    ["pr_approved", "pr_needs_work", "pr_unapproved", "comment_added"];

/// analysis.jira._done_at: the story's first done status, else its close.
fn story_done_at(story: &Story) -> Option<i64> {
    first_status(story, "done").or_else(|| {
        if story.state.as_deref() == Some("done") {
            story.closed
        } else {
            None
        }
    })
}

fn story_in_window(story: &Story, window: (i64, i64)) -> bool {
    let created = match story.start() {
        Some(created) => created,
        None => return false,
    };
    if created > window.1 {
        return false;
    }
    match story_done_at(story) {
        Some(done) => done >= window.0,
        None => true,
    }
}

/// Count one person's activity in a map, the way the Python's defaultdict does.
fn bump(map: &mut BTreeMap<String, i64>, person: &str) {
    *map.entry(person.to_string()).or_insert(0) += 1;
}

pub fn person_legend(court: &Court, data: &JiraData, window: (i64, i64)) -> Json {
    let in_window = |stamp: i64| stamp >= window.0 && stamp <= window.1;
    let bots = &court.bots;
    let mut authored: BTreeMap<String, i64> = BTreeMap::new();
    let mut approvals: BTreeMap<String, i64> = BTreeMap::new();
    let mut reviews: BTreeMap<String, i64> = BTreeMap::new();
    let mut authored_all: BTreeMap<String, i64> = BTreeMap::new();
    let mut approvals_all: BTreeMap<String, i64> = BTreeMap::new();
    let mut reviews_all: BTreeMap<String, i64> = BTreeMap::new();
    let mut bots_active: BTreeSet<String> = BTreeSet::new();
    for state in &court.prs {
        let author = state.pr.actor.as_str();
        if in_window(state.pr.created_ts) && bots.contains(author) {
            bots_active.insert(author.to_string());
        }
        if !bots.contains(author) {
            bump(&mut authored_all, author);
            if in_window(state.pr.created_ts) {
                bump(&mut authored, author);
            }
        }
        for event in &state.events {
            let actor = event.actor.as_str();
            let windowed = in_window(event.ts);
            if windowed && bots.contains(actor) {
                bots_active.insert(actor.to_string());
            }
            if bots.contains(actor) || actor == author {
                continue;
            }
            if event.activity == "pr_approved" {
                bump(&mut approvals_all, actor);
            }
            if RESPONSE_ACTIONS.contains(&event.activity.as_str()) {
                bump(&mut reviews_all, actor);
            }
            if !windowed {
                continue;
            }
            if event.activity == "pr_approved" {
                bump(&mut approvals, actor);
            }
            if RESPONSE_ACTIONS.contains(&event.activity.as_str()) {
                bump(&mut reviews, actor);
            }
        }
    }
    let mut owned: BTreeMap<String, i64> = BTreeMap::new();
    let mut owned_all: BTreeMap<String, i64> = BTreeMap::new();
    for story in &data.stories {
        let actor = match story.actor.as_deref() {
            Some(actor) if !actor.is_empty() => actor,
            _ => continue,
        };
        bump(&mut owned_all, actor);
        if story_in_window(story, window) {
            bump(&mut owned, actor);
        }
    }
    let mut everyone: BTreeSet<String> = BTreeSet::new();
    for map in [&authored, &approvals, &reviews, &owned] {
        everyone.extend(map.keys().cloned());
    }
    everyone.extend(bots_active.iter().cloned());
    let mut roster: BTreeSet<String> = BTreeSet::new();
    for map in [&authored_all, &approvals_all, &reviews_all, &owned_all] {
        roster.extend(map.keys().cloned());
    }
    roster.extend(bots.iter().cloned());

    let count = |map: &BTreeMap<String, i64>, person: &str| -> i64 {
        map.get(person).copied().unwrap_or(0)
    };
    struct PersonRow {
        person: String,
        role: &'static str,
        sentinel: bool,
        bot: bool,
        authored: i64,
        approvals: i64,
        reviews: i64,
        owned: i64,
    }
    let role_rank = |role: &str| -> i64 {
        match role {
            "sentinel" => 0,
            "bot" => 1,
            "story owner" => 2,
            "author" => 3,
            _ => 4,
        }
    };
    let mut people: Vec<PersonRow> = Vec::new();
    for person in &everyone {
        let is_bot = bots.contains(person);
        let is_sentinel = court.sentinels.contains(person);
        let role = if is_bot {
            "bot"
        } else if is_sentinel {
            "sentinel"
        } else if count(&owned, person) != 0
            && count(&authored, person) == 0
            && count(&approvals, person) == 0
        {
            "story owner"
        } else if count(&authored, person) != 0 {
            "author"
        } else {
            "reviewer"
        };
        people.push(PersonRow {
            person: person.clone(),
            role,
            sentinel: is_sentinel,
            bot: is_bot,
            authored: count(&authored, person),
            approvals: count(&approvals, person),
            reviews: count(&reviews, person),
            owned: count(&owned, person),
        });
    }
    people.sort_by(|left, right| {
        role_rank(left.role)
            .cmp(&role_rank(right.role))
            .then((-left.approvals).cmp(&-right.approvals))
            .then(left.person.cmp(&right.person))
    });
    let mut rows: Vec<Json> = Vec::new();
    for row in &people {
        let mut out = jobject();
        out.set("person", Json::from(row.person.clone()))
            .set("role", jstr(row.role))
            .set("sentinel", Json::from(row.sentinel))
            .set("bot", Json::from(row.bot))
            .set("prs_authored", Json::from(row.authored))
            .set("approvals", Json::from(row.approvals))
            .set("review_responses", Json::from(row.reviews))
            .set("stories_owned", Json::from(row.owned));
        rows.push(out);
    }
    let shown: BTreeSet<&str> = people.iter().map(|row| row.person.as_str()).collect();
    let hidden = roster
        .iter()
        .filter(|person| !shown.contains(person.as_str()))
        .count();
    let note = if hidden == 0 {
        String::from(LEGEND_BASIS)
    } else {
        format!(
            "{hidden} {} with no activity in this window {} hidden — {LEGEND_BASIS}",
            if hidden == 1 { "person" } else { "people" },
            if hidden == 1 { "is" } else { "are" },
        )
    };
    let mut out = jobject();
    out.set("people", Json::Array(rows))
        .set("hidden", Json::from(hidden as i64))
        .set("note", Json::from(note));
    out
}
