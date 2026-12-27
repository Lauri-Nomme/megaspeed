//! Reading the store and rebuilding every PR's timeline (analysis/ballcourt.py
//! load + _timeline).

use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};

use serde_json::Value;

use crate::calendar::Calendar;
use crate::duck::{Col, Duckdb, Val};
use crate::model::*;

struct Objects {
    prs: BTreeMap<String, Pr>,
    commits_by_pr: HashMap<(String, i64), Vec<i64>>,
}

fn text(value: &Val) -> String {
    value.text()
}

fn opt_text(value: &Val) -> Option<String> {
    if value.is_null() {
        None
    } else {
        Some(value.text())
    }
}

fn parse_attributes(value: &Val) -> Value {
    let text = value.text();
    if text.is_empty() {
        Value::Object(serde_json::Map::new())
    } else {
        serde_json::from_str(&text).unwrap_or(Value::Object(serde_json::Map::new()))
    }
}

/// One event's attributes, projected into the closed struct the blocks read.
fn parse_event_attributes(value: &Val) -> crate::model::Attributes {
    let text = value.text();
    if text.is_empty() {
        return crate::model::Attributes::default();
    }
    match serde_json::from_str::<Value>(&text) {
        Ok(raw) => crate::model::Attributes::from_value(&raw),
        Err(_) => crate::model::Attributes::default(),
    }
}

fn split_tickets(value: &Val) -> Vec<String> {
    let text = value.text();
    if text.is_empty() {
        Vec::new()
    } else {
        text.split('\u{1f}').map(|item| item.to_string()).collect()
    }
}

/// The person in a PERSON object id, i.e. everything after the first colon
/// ("PERSON:AaAa" -> "AaAa"), matching the Python's str.partition(":")[2].
fn person_of(object_id: &str) -> Option<String> {
    object_id
        .split_once(':')
        .map(|(_kind, person)| person.to_string())
}

/// PR-related facts that ride on the object's attributes JSON.
fn attributes_of(db: &mut Duckdb, sql: &str, cols: &[Col]) -> Result<Vec<Vec<Val>>, String> {
    let mut query = db.query(sql, cols)?;
    Ok(query.by_ref().collect())
}

/// Phase timing for `--load`, so the reconstruction can be attributed rather
/// than asserted. Off unless MSP_LOAD_TIMING is set.
struct Phase {
    started: std::time::Instant,
    enabled: bool,
}

impl Phase {
    fn new() -> Phase {
        Phase {
            started: std::time::Instant::now(),
            enabled: std::env::var("MSP_LOAD_TIMING").is_ok(),
        }
    }
    fn mark(&mut self, name: &str) {
        if self.enabled {
            eprintln!("{:24} {:8.4}s", name, self.started.elapsed().as_secs_f64());
        }
        self.started = std::time::Instant::now();
    }
}

pub fn load(
    db: &mut Duckdb,
    store: &str,
    tenant: &str,
    calendar: Option<&Calendar>,
    sentinel_after_peers: bool,
) -> Result<Court, String> {
    let mut phase = Phase::new();
    let mut interner = Interner::default();
    let _ = store;
    // -- snapshot: the ingest watermark ------------------------------------
    let mut snapshot: Option<i64> = None;
    for row in attributes_of(db, "select epoch_us(max(as_of)) from ingest_runs", &[Col::Int])?
    {
        snapshot = row[0].opt_int();
    }
    if snapshot.is_none() {
        for row in attributes_of(db, "select epoch_us(max(ts)) from events", &[Col::Int])? {
            snapshot = row[0].opt_int();
        }
    }
    let snapshot = snapshot.ok_or_else(|| String::from("store has no timestamps"))?;
    phase.mark("snapshot");

    // -- who an event is about ---------------------------------------------
    let mut people_by_event: HashMap<String, Vec<&'static str>> = HashMap::new();
    let mut people_query = db.query(
        "select event_key, object_id from event_objects where object_type = 'PERSON' \
         order by event_key, object_id",
        &[Col::Text, Col::Text],
    )?;
    for row in people_query.by_ref() {
        let key = text(&row[0]);
        if let Some(person) = person_of(&text(&row[1])) {
            if !person.is_empty() {
                people_by_event
                    .entry(key)
                    .or_default()
                    .push(interner.intern(&person));
            }
        }
    }
    drop(people_query);

    phase.mark("people (event_objects)");
    // -- thread outcome and comment kind (prd/41 B6, prd/81) ----------------
    let mut thread_outcome: HashMap<String, &'static str> = HashMap::new();
    let mut thread_kind: HashMap<String, &'static str> = HashMap::new();
    let mut thread_query = db.query(
        "select object_id, json_extract_string(attributes, '$.thread_outcome'), \
         json_extract_string(attributes, '$.comment_kind') from objects \
         where object_type = 'THREAD' order by object_id",
        &[Col::Text, Col::Text, Col::Text],
    )?;
    for row in thread_query.by_ref() {
        let object_id = text(&row[0]);
        if let Some(outcome) = opt_text(&row[1]) {
            thread_outcome.insert(object_id.clone(), interner.intern(&outcome));
        }
        if let Some(kind) = opt_text(&row[2]) {
            thread_kind.insert(object_id, interner.intern(&kind));
        }
    }
    drop(thread_query);
    let mut outcome_by_event: HashMap<String, &'static str> = HashMap::new();
    let mut kind_by_event: HashMap<String, &'static str> = HashMap::new();
    if !thread_outcome.is_empty() || !thread_kind.is_empty() {
        let mut link_query = db.query(
            "select event_key, object_id from event_objects where object_type = 'THREAD' \
             order by event_key, object_id",
            &[Col::Text, Col::Text],
        )?;
        for row in link_query.by_ref() {
            let key = text(&row[0]);
            let object_id = text(&row[1]);
            if let Some(outcome) = thread_outcome.get(&object_id) {
                outcome_by_event.insert(key.clone(), *outcome);
            }
            if let Some(kind) = thread_kind.get(&object_id) {
                kind_by_event.insert(key, *kind);
            }
        }
        drop(link_query);
    }

    phase.mark("threads (parse + links)");
    // -- objects: PRs and the commits that carry a PR id --------------------
    let mut objects = Objects {
        prs: BTreeMap::new(),
        commits_by_pr: HashMap::new(),
    };
    let mut object_query = db.query(
        "select object_type, object_id, coalesce(repo, ''), pr_id, \
         coalesce(array_to_string(ticket_keys, chr(31)), ''), coalesce(actor, ''), \
         coalesce(state, ''), epoch_us(created_at), epoch_us(closed_at), \
         coalesce(case when object_type = 'PR' then cast(attributes as varchar) else '' end, '') \
         from objects where object_type in ('PR', 'COMMIT') \
         order by object_type, object_id",
        &[
            Col::Text, Col::Text, Col::Text, Col::Int, Col::Text, Col::Text, Col::Text, Col::Int,
            Col::Int, Col::Text,
        ],
    )?;
    for row in object_query.by_ref() {
        let object_type = text(&row[0]);
        if object_type == "PR" {
            let object_id = text(&row[1]);
            let payload = parse_attributes(&row[9]);
            let created = row[7].opt_int().unwrap_or(snapshot);
            objects.prs.insert(
                object_id.clone(),
                Pr {
                    object_id,
                    repo: text(&row[2]),
                    pr_id: row[3].opt_int().unwrap_or(0),
                    ticket_keys: split_tickets(&row[4]),
                    actor: match text(&row[5]) {
                        empty if empty.is_empty() => String::from("system"),
                        other => other,
                    },
                    state: match text(&row[6]) {
                        empty if empty.is_empty() => String::from("open"),
                        other => other,
                    },
                    created_ts: created,
                    closed_ts: row[8].opt_int(),
                    source_ref: json_str(&payload, "source_ref"),
                    target_ref: json_str(&payload, "target_ref"),
                    lines_added: json_i64(&payload, "lines_added"),
                    lines_removed: json_i64(&payload, "lines_removed"),
                },
            );
        } else if object_type == "COMMIT" {
            let repo = text(&row[2]);
            if let (false, Some(pr_id), Some(created)) =
                (repo.is_empty(), row[3].opt_int(), row[7].opt_int())
            {
                objects
                    .commits_by_pr
                    .entry((repo, pr_id))
                    .or_default()
                    .push(created);
            }
        }
    }
    drop(object_query);

    phase.mark("objects (PRs, commits)");
    // -- bots (concepts.md §2) ---------------------------------------------
    let mut bots: HashSet<String> = HashSet::new();
    let mut bot_query = db.query(
        "select object_id, coalesce(json_extract_string(attributes, '$.actor_kind'), '') \
         from objects where object_type = 'PERSON'",
        &[Col::Text, Col::Text],
    )?;
    for row in bot_query.by_ref() {
        if text(&row[1]) == "bot" {
            if let Some(person) = person_of(&text(&row[0])) {
                bots.insert(person);
            }
        }
    }
    drop(bot_query);

    phase.mark("bots");

    // -- events, straight into their PR's vector ----------------------------
    // One transient copy, not two: each parsed event is moved into its PR's
    // vector as it is read, and the sentinel scan runs in the same pass. The
    // query orders by (ts, event_key), so each PR's list is already in walk
    // order (the explicit sort below still guards it).
    let pr_index: HashMap<String, usize> = objects
        .prs
        .keys()
        .enumerate()
        .map(|(index, object_id)| (object_id.clone(), index))
        .collect();
    let mut by_pr: Vec<Vec<Event>> = (0..objects.prs.len()).map(|_| Vec::new()).collect();
    let mut sentinels: BTreeSet<String> = BTreeSet::new();
    let mut query = db.query(
        "select event_key, epoch_us(ts), activity, actor, coalesce(repo, ''), pr_id, \
         coalesce(cast(attributes as varchar), '') from events \
         where coalesce(json_extract_string(attributes, '$.reply'), 'false') <> 'true' \
         order by ts asc, event_key asc",
        &[Col::Text, Col::Int, Col::Text, Col::Text, Col::Text, Col::Int, Col::Text],
    )?;
    let mut event_count = 0i64;
    for row in query.by_ref() {
        let key = text(&row[0]);
        let attributes = parse_event_attributes(&row[6]);
        let activity = interner.intern(&text(&row[2]));
        let actor = interner.intern(&text(&row[3]));
        let repo = text(&row[4]);
        let pr_id = row[5].opt_int();
        let event = Event {
            people: people_by_event.get(&key).cloned().unwrap_or_default(),
            thread_outcome: outcome_by_event.get(&key).copied(),
            comment_kind: kind_by_event.get(&key).copied(),
            key,
            ts: row[1].int(),
            activity,
            actor,
            attributes,
        };
        event_count += 1;
        if event.attributes.sentinel == Some(true) {
            sentinels.insert(event.actor.to_string());
            for person in &event.people {
                sentinels.insert(person.to_string());
            }
        }
        if let Some(pr_id) = pr_id {
            let pr_key_value = pr_key(&repo, pr_id);
            if let Some(index) = pr_index.get(&pr_key_value) {
                by_pr[*index].push(event);
            }
        }
    }
    drop(query);
    // The thread maps were read per event above; nothing reads them again, and
    // they are 14,204 threads' worth of attributes.
    drop(people_by_event);
    drop(outcome_by_event);
    drop(kind_by_event);

    phase.mark("events (stream + parse + group)");
    // -- one timeline per PR ------------------------------------------------
    // The court's flat vector is the only owner of the intervals; each PR
    // records its contiguous range. Pricing happens on that range right after
    // the walk, so there is no second vector and no clone.
    let mut prs: Vec<PrState> = Vec::new();
    let mut intervals: Vec<Interval> = Vec::new();
    for (index, (object_id, pr)) in objects.prs.iter().enumerate() {
        let mut pr_events = std::mem::take(&mut by_pr[index]);
        pr_events.sort_by(|left, right| (left.ts, &left.key).cmp(&(right.ts, &right.key)));
        // The store key stays on the event: `query_facts` breaks a timestamp
        // tie with it (the loader's dict carries it too), and the column
        // surface needs one per row. It is the event's own key, not a copy of
        // the SQL text, so the cost is one allocation per row.
        let mut commits = objects
            .commits_by_pr
            .get(&(pr.repo.clone(), pr.pr_id))
            .cloned()
            .unwrap_or_default();
        commits.sort();
        let start = intervals.len();
        let object_id_static = interner.intern(object_id);
        let mut state = PrState {
            pr: pr.clone(),
            events: pr_events,
            commits,
            interval_start: start as u32,
            interval_len: 0,
        };
        let scene = TimelineScene {
            object_id: object_id_static,
            snapshot,
            open_pr: pr.closed_ts.is_none(),
            sentinels: &sentinels,
            sentinel_after_peers,
            bots: &bots,
        };
        timeline(&mut state, &mut intervals, &mut interner, &scene);
        state.interval_len = (intervals.len() - start) as u32;
        price(&mut intervals[start..], calendar, &mut interner);
        prs.push(state);
    }

    phase.mark("timeline + business hours");
    // Time order is a position list, not a move: the intervals stay in build
    // order and the blocks iterate `order`.
    let mut order: Vec<u32> = (0..intervals.len() as u32).collect();
    order.sort_by(|left, right| {
        let left = &intervals[*left as usize];
        let right = &intervals[*right as usize];
        (left.start, &left.object_id).cmp(&(right.start, &right.object_id))
    });
    phase.mark("interval order");
    let _ = tenant;
    let _ = event_count;
    // The live log's size: `BallCourt.events` counts a story row no PR claims.
    let mut query = db.query(
        "select count(*) from events where \
         coalesce(json_extract_string(attributes, '$.reply'), 'false') <> 'true'",
        &[Col::Int],
    )?;
    let events = query.next().map(|row| row[0].int()).unwrap_or(0);
    drop(query);
    Ok(Court {
        intervals,
        order,
        prs,
        snapshot,
        events,
        sentinels,
        bots,
        sentinel_after_peers,
        calendar_error: None,
    })
}

/// Business hours per interval and per holder (prd/19, prd/40 S8).
fn price(intervals: &mut [Interval], calendar: Option<&Calendar>, interner: &mut Interner) {
    for interval in intervals.iter_mut() {
        interval.business_seconds = calendar
            .map(|calendar| calendar.business_hours(None, interval.start, interval.end) * 3600.0);
        // One rounding per interval, after pricing: `hours()` is a field read
        // because the blocks ask for it tens of thousands of times a request.
        interval.hours = match interval.business_seconds {
            Some(seconds) => crate::metrics::hours_of(seconds),
            None => crate::metrics::hours_of(interval.seconds()),
        };
        let mut holder_hours: BTreeMap<String, f64> = BTreeMap::new();
        for person in interval.holders() {
            let hours = match calendar {
                Some(calendar) => calendar.business_hours(Some(&person), interval.start, interval.end),
                None => interval.hours,
            };
            holder_hours.insert(person, hours);
        }
        interval.holder_hours = holder_hours
            .into_iter()
            .map(|(person, hours)| (interner.intern(&person), hours))
            .collect();
    }
}

fn derive(state: &mut Status, sentinels: &BTreeSet<String>, sentinel_after_peers: bool) {
    let pending_all: BTreeSet<String> = state
        .reviewers
        .iter()
        .filter(|person| {
            state
                .status
                .get(*person)
                .map(|value| value == STATUS_NONE)
                .unwrap_or(true)
        })
        .cloned()
        .collect();
    let mut pending = pending_all.clone();
    if sentinel_after_peers && !sentinels.is_empty() {
        let peers: BTreeSet<String> = pending
            .iter()
            .filter(|person| !sentinels.contains(*person))
            .cloned()
            .collect();
        let unasked = peers.iter().any(|person| !state.answered.contains(person));
        if unasked {
            pending.retain(|person| peers.contains(person));
        }
    }
    state.author_open = !state.debt.is_empty();
    state.ready = !state.author_open && pending.is_empty() && !state.reviewers.is_empty();
    state.ball = if state.author_open {
        String::from("author")
    } else if !pending.is_empty() || state.reviewers.is_empty() {
        String::from(REVIEW)
    } else {
        String::from(READY)
    };
    state.pending = pending;
    state.pending_all = pending_all;
}

pub fn state_after(
    pr: &Pr,
    previous: Option<&Status>,
    event: &Event,
    sentinels: &BTreeSet<String>,
    sentinel_after_peers: bool,
) -> Option<Status> {
    let mut state = previous.cloned().unwrap_or_default();
    let activity = event.activity;
    let actor = event.actor;
    let author = pr.actor.as_str();
    let since = event.ts;

    let enlist = |state: &mut Status, person: &str| {
        if !person.is_empty() && person != author {
            state.reviewers.insert(person.to_string());
            state
                .status
                .entry(person.to_string())
                .or_insert_with(|| String::from(STATUS_NONE));
        }
    };

    if activity == "reviewer_changed" {
        let people: Vec<String> = event
            .people
            .iter()
            .filter(|person| !person.is_empty() && **person != author)
            .map(|person| person.to_string())
            .collect();
        match event.attr_str("change") {
            Some("added") => {
                for person in &people {
                    enlist(&mut state, person);
                }
            }
            Some("removed") => {
                for person in &people {
                    state.reviewers.remove(person);
                    state.status.remove(person);
                    state.debt.remove(person);
                    state.answered.remove(person);
                }
            }
            Some("reviewed") if actor != author => {
                enlist(&mut state, actor);
                state.status.insert(actor.to_string(), String::from(STATUS_REVIEWED));
                state.answered.insert(actor.to_string());
            }
            _ => {}
        }
    } else if activity == "pr_approved" && actor != author {
        enlist(&mut state, actor);
        state.status.insert(actor.to_string(), String::from(STATUS_APPROVED));
        state.answered.insert(actor.to_string());
        state.debt.remove(actor);
    } else if activity == "pr_needs_work" && actor != author {
        enlist(&mut state, actor);
        state.status.insert(actor.to_string(), String::from(STATUS_NEEDS_WORK));
        state.answered.insert(actor.to_string());
        state.debt.insert(actor.to_string());
    } else if activity == "pr_unapproved" && actor != author {
        enlist(&mut state, actor);
        state.answered.insert(actor.to_string());
        if event.attr_str("cause") == Some("push") {
            state.status.insert(actor.to_string(), String::from(STATUS_NONE));
        } else {
            state.status.insert(actor.to_string(), String::from(STATUS_NEEDS_WORK));
            state.debt.insert(actor.to_string());
        }
    }

    if in_list(&TERMINAL, activity) {
        return None;
    }

    let kind: String;
    if activity == "pr_opened" {
        for person in state.reviewers.clone() {
            state.status.insert(person, String::from(STATUS_NONE));
        }
        state.debt.clear();
        state.ci = false;
        kind = String::from(activity);
    } else if activity == "pr_pushed" || activity == "rebased" {
        let push_class = event
            .attr_str("push_class")
            .map(|text| text.to_string())
            .unwrap_or_else(|| {
                String::from(if activity == "rebased" { "pure_rebase" } else { "other" })
            });
        let approvals_lost = event.attr_bool("approvals_lost");
        if !(push_class == "pure_rebase" && !approvals_lost) {
            state.debt.clear();
            for person in state.reviewers.clone() {
                let stale = state
                    .status
                    .get(&person)
                    .map(|value| in_list(&STALE_ON_PUSH, value))
                    .unwrap_or(false);
                if approvals_lost || stale {
                    state.status.insert(person, String::from(STATUS_NONE));
                }
            }
        }
        kind = if activity == "pr_pushed" {
            format!(
                "push:{}",
                event.attr_str("push_class").unwrap_or("other")
            )
        } else {
            String::from("rebase")
        };
    } else if activity == "comment_added" {
        if actor == author {
            state.debt.clear();
            for person in state.reviewers.clone() {
                let stale = state
                    .status
                    .get(&person)
                    .map(|value| in_list(&STALE_ON_PUSH, value))
                    .unwrap_or(false);
                if stale {
                    state.status.insert(person, String::from(STATUS_NONE));
                }
            }
            kind = String::from("author_reply");
        } else if event.attr_str("severity") == Some("mandatory") {
            enlist(&mut state, actor);
            state.answered.insert(actor.to_string());
            if event.thread_outcome == Some("walked_back") {
                state.status.insert(actor.to_string(), String::from(STATUS_NONE));
                state.debt.remove(actor);
                kind = String::from("blocker_comment_withdrawn");
            } else {
                state.status.insert(actor.to_string(), String::from(STATUS_NEEDS_WORK));
                state.debt.insert(actor.to_string());
                kind = String::from("blocker_comment");
            }
        } else {
            kind = String::from("comment");
        }
    } else if activity == "build_status" {
        let result = event
            .attr_str("result")
            .or_else(|| event.attr_str("state"))
            .unwrap_or("")
            .trim()
            .to_lowercase();
        state.ci = !in_list(&BUILD_RESULTS, &result);
        kind = String::from("ci");
    } else if in_list(
        &["pr_approved", "pr_needs_work", "pr_unapproved", "reviewer_changed"],
        activity,
    ) || activity == "question_raised"
        || activity == "question_answered"
    {
        kind = String::from(activity);
    } else {
        let by = if state.by.is_empty() {
            actor.to_string()
        } else {
            state.by.clone()
        };
        let previous_kind = if state.kind.is_empty() {
            activity.to_string()
        } else {
            state.kind.clone()
        };
        let previous_since = if state.since == 0 { since } else { state.since };
        derive(&mut state, sentinels, sentinel_after_peers);
        state.by = by;
        state.kind = previous_kind;
        state.since = previous_since;
        state.activity = activity.to_string();
        return Some(state);
    }

    derive(&mut state, sentinels, sentinel_after_peers);
    state.by = actor.to_string();
    state.kind = kind;
    state.since = since;
    state.activity = activity.to_string();
    Some(state)
}

fn phase_for(state: &Status, pr_author: &str, next: &Event, commits_in: i64) -> (String, String) {
    if state.ci && !state.author_open && state.pending.is_empty() {
        return (String::from("ci"), String::from("build status"));
    }
    let activity = next.activity;
    let actor = next.actor;
    if activity == "pr_pushed" {
        let push_class = next.attr_str("push_class").unwrap_or("other");
        let phase = if push_class == "pure_rebase" || push_class == "rebase_conflict" {
            "rebasing"
        } else {
            "active"
        };
        return (
            String::from(phase),
            format!("{} push", push_class.replace('_', " ")),
        );
    }
    if activity == "rebased" {
        return (String::from("rebasing"), String::from("rebase"));
    }
    if activity == "pr_merged" || activity == "pr_declined" {
        return (
            String::from("review"),
            String::from("final approval → close"),
        );
    }
    if state.author_open {
        if in_list(&AUTHOR_ACTIONS, activity) || actor == pr_author {
            return (String::from("active"), String::from("author responded"));
        }
        if commits_in > 0 {
            return (
                String::from("active"),
                format!("{commits_in} commit{}", if commits_in != 1 { "s" } else { "" }),
            );
        }
        return (String::from("waiting"), String::from("no commits"));
    }
    if in_list(&REVIEWER_ACTIONS, activity) || activity == "comment_added" {
        return (String::from("review"), activity.replace('_', " "));
    }
    if commits_in > 0 {
        return (
            String::from("active"),
            format!("{commits_in} commit{}", if commits_in != 1 { "s" } else { "" }),
        );
    }
    (String::from("review"), String::from("no reviewer action"))
}

fn person_for(pr: &Pr, state: &Status, next: &Event, bots: &HashSet<String>) -> Option<String> {
    let ball = state.ball.as_str();
    if ball == "author" {
        return if bots.contains(&pr.actor) {
            None
        } else {
            Some(pr.actor.to_string())
        };
    }
    if ball == CI {
        return None;
    }
    if ball == REVIEW || ball == CALENDAR {
        let actor = next.actor;
        if bots.contains(actor) {
            return None;
        }
        if actor != pr.actor && in_list(&REVIEWER_ACTIONS, next.activity) {
            return Some(actor.to_string());
        }
        if next.activity == "comment_added" && actor != pr.actor {
            return Some(actor.to_string());
        }
        return None;
    }
    if ball.is_empty() {
        None
    } else {
        Some(ball.to_string())
    }
}

fn holders_of(
    pr: &Pr,
    state: &Status,
    next: Option<&Event>,
    bots: &HashSet<String>,
    interner: &mut Interner,
) -> Vec<&'static str> {
    if let Some(event) = next {
        if event.activity == "pr_declined" && bots.contains(event.actor) {
            return Vec::new();
        }
    }
    let author = pr.actor.as_str();
    let mut people: BTreeSet<String> = state
        .pending
        .iter()
        .filter(|person| !person.is_empty() && person.as_str() != author && !bots.contains(*person))
        .cloned()
        .collect();
    if state.author_open && !bots.contains(author) {
        people.insert(author.to_string());
    }
    if state.reviewers.is_empty() {
        if let Some(event) = next {
            let actor = event.actor;
            if actor != author
                && !bots.contains(actor)
                && (in_list(&REVIEWER_ACTIONS, event.activity)
                    || event.activity == "comment_added")
            {
                people.insert(actor.to_string());
            }
        }
    }
    people
        .into_iter()
        .map(|person| interner.intern(&person))
        .collect()
}

struct Facts {
    roster: Vec<&'static str>,
    pending_all: Vec<&'static str>,
    approved: Vec<&'static str>,
    author_open: bool,
    ready: bool,
    ci: bool,
}

fn facts(state: &Status, bots: &HashSet<String>, interner: &mut Interner) -> Facts {
    Facts {
        roster: state
            .reviewers
            .iter()
            .map(|person| interner.intern(person))
            .collect(),
        pending_all: state
            .pending_all
            .iter()
            .filter(|person| !bots.contains(*person))
            .map(|person| interner.intern(person))
            .collect(),
        approved: state
            .status
            .iter()
            .filter(|(person, value)| {
                value.as_str() == STATUS_APPROVED && !bots.contains(*person)
            })
            .map(|(person, _)| interner.intern(person))
            .collect(),
        author_open: state.author_open,
        ready: state.ready,
        ci: state.ci,
    }
}

/// One table for the short strings an interval carries: the closed sets
/// (phases, balls, kinds, repos, activities, evidence labels, people) are
/// interned once and every interval holds a shared `&'static str` instead of
/// its own `String` allocation.
#[derive(Default)]
struct Interner {
    seen: HashMap<Box<str>, &'static str>,
}

impl Interner {
    fn intern(&mut self, text: &str) -> &'static str {
        if text.is_empty() {
            return "";
        }
        if let Some(value) = self.seen.get(text) {
            return value;
        }
        let leaked: &'static str = Box::leak(text.to_string().into_boxed_str());
        self.seen.insert(leaked.into(), leaked);
        leaked
    }
}

/// The per-PR facts both interval builders share, so their signatures stay
/// about the one stretch of time they build.
struct IntervalCtx<'a> {
    pr: &'a Pr,
    object_id: &'static str,
    author: &'a str,
    open_pr: bool,
    bots: &'a HashSet<String>,
    declined_ts: Option<i64>,
}

impl IntervalCtx<'_> {
    fn bound(
        &self,
        state: &Status,
        interner: &mut Interner,
        next: &Event,
        commits: &[i64],
    ) -> Interval {
        let pr = self.pr;
        let object_id = self.object_id;
        let author = self.author;
        let open_pr = self.open_pr;
        let bots = self.bots;
        let start = state.since;
        let end = next.ts;
        let commits_in = commits
            .iter()
            .filter(|stamp| **stamp > start && **stamp <= end)
            .count() as i64;
        let (phase, evidence) = phase_for(state, author, next, commits_in);
        let ball_person = person_for(pr, state, next, bots);
        let ball_people = holders_of(pr, state, Some(next), bots, interner);
        let facts = facts(state, bots, interner);
        Interval {
            object_id,
            author: interner.intern(author),
            start,
            end,
            phase: interner.intern(&phase),
            ball: interner.intern(&state.ball),
            ball_person: ball_person.as_deref().map(|person| interner.intern(person)),
            by: interner.intern(&state.by),
            kind: interner.intern(&state.kind),
            evidence: Some(interner.intern(&evidence)),
            commits: commits_in,
            open: open_pr,
            ball_people,
            roster: facts.roster,
            pending_all: facts.pending_all,
            approved: facts.approved,
            author_open: facts.author_open,
            ready: facts.ready,
            ci: facts.ci,
            business_seconds: None,
            hours: crate::metrics::hours_of(((end - start) as f64 / 1e6).max(0.0)),
            holder_hours: Vec::new(),
            abandoned: self.declined_ts.map(|declined| end >= declined).unwrap_or(false),
            activity: interner.intern(&state.activity),
        }
    }

    fn tail(
        &self,
        state: &Status,
        interner: &mut Interner,
        start: i64,
        end: i64,
    ) -> Interval {
        let pr = self.pr;
        let object_id = self.object_id;
        let author = self.author;
        let open_pr = self.open_pr;
        let bots = self.bots;
        let (phase, evidence) = if !open_pr {
            (
                String::from("closed"),
                String::from("closed after the last event"),
            )
        } else {
            (
                String::from(SNAPSHOT_PHASE),
                String::from("no events since"),
            )
        };
        let ball_people = holders_of(pr, state, None, bots, interner);
        let facts = facts(state, bots, interner);
        let phase = interner.intern(&phase);
        let evidence = interner.intern(&evidence);
        Interval {
            object_id,
            author: interner.intern(author),
            start,
            end,
            phase,
            ball: interner.intern(&state.ball),
            ball_person: None,
            by: interner.intern(&state.by),
            kind: interner.intern(&state.kind),
            evidence: Some(evidence),
            commits: 0,
            open: open_pr,
            ball_people,
            roster: facts.roster,
            pending_all: facts.pending_all,
            approved: facts.approved,
            author_open: facts.author_open,
            ready: facts.ready,
            ci: facts.ci,
            business_seconds: None,
            hours: crate::metrics::hours_of(((end - start) as f64 / 1e6).max(0.0)),
            holder_hours: Vec::new(),
            abandoned: self.declined_ts.is_some(),
            activity: interner.intern(&state.activity),
        }
    }
}

/// The store-level facts one PR's timeline walk carries through every event.
struct TimelineScene<'a> {
    object_id: &'static str,
    snapshot: i64,
    open_pr: bool,
    sentinels: &'a BTreeSet<String>,
    sentinel_after_peers: bool,
    bots: &'a HashSet<String>,
}

fn timeline(
    state: &mut PrState,
    intervals: &mut Vec<Interval>,
    interner: &mut Interner,
    scene: &TimelineScene<'_>,
) {
    let pr = state.pr.clone();
    let author = pr.actor.to_string();
    let person_events: Vec<Event> = state
        .events
        .iter()
        .filter(|event| event.ts >= pr.created_ts)
        .cloned()
        .collect();
    if person_events.is_empty() {
        return;
    }
    let declined_ts = person_events
        .iter()
        .filter(|event| event.activity == "pr_declined" && scene.bots.contains(event.actor))
        .map(|event| event.ts)
        .min();
    let interval_ctx = IntervalCtx {
        pr: &pr,
        object_id: scene.object_id,
        author: &author,
        open_pr: scene.open_pr,
        bots: scene.bots,
        declined_ts,
    };

    let mut current: Option<Status> = None;
    for event in &person_events {
        if let Some(previous) = current.as_ref() {
            if event.ts > previous.since {
                let bound = interval_ctx.bound(previous, interner, event, &state.commits);
                intervals.push(bound);
            }
        }
        current = state_after(
            &pr,
            current.as_ref(),
            event,
            scene.sentinels,
            scene.sentinel_after_peers,
        );
    }

    let current = match current {
        Some(current) => current,
        None => return,
    };
    let tail_start = current.since;
    let end = pr.closed_ts.unwrap_or(scene.snapshot);
    if end > tail_start {
        let tail = interval_ctx.tail(&current, interner, tail_start, end);
        intervals.push(tail);
    }
}

/// Reviews, rounds and the pending set at close: the three functions every
/// metric block shares (analysis/ballcourt.py).
pub fn counts_as_review(event: &Event, pr: &Pr, bots: &HashSet<String>) -> bool {
    let actor = event.actor;
    if actor == pr.actor || bots.contains(actor) {
        return false;
    }
    if event.activity == "pr_approved" {
        return true;
    }
    event.activity == "comment_added" && event.comment_kind == Some("review")
}

pub fn first_review<'a>(state: &'a PrState, bots: &HashSet<String>) -> Option<&'a Event> {
    state.events.iter().find(|event| {
        event.ts >= state.pr.created_ts && counts_as_review(event, &state.pr, bots)
    })
}

pub fn review_round_events<'a>(
    state: &'a PrState,
    bots: &HashSet<String>,
) -> (Vec<&'a Event>, Vec<&'a Event>) {
    let first = match first_review(state, bots) {
        Some(event) => event,
        None => return (Vec::new(), Vec::new()),
    };
    let cutoff = first.ts;
    let mut pushes: Vec<&Event> = Vec::new();
    for event in &state.events {
        if event.activity != "pr_pushed" || event.ts < cutoff {
            continue;
        }
        if event.attr_str("push_class") == Some("pure_rebase") && !event.attr_bool("approvals_lost")
        {
            continue;
        }
        pushes.push(event);
    }
    let unapprovals: Vec<&Event> = state
        .events
        .iter()
        .filter(|event| {
            event.activity == "pr_unapproved"
                && event.ts >= cutoff
                && event.attr_str("cause") != Some("push")
        })
        .collect();
    (pushes, unapprovals)
}

pub fn pending_at_close(court: &Court) -> HashMap<String, BTreeSet<String>> {
    let mut last: HashMap<String, &Interval> = HashMap::new();
    for interval in court.ordered() {
        let replace = match last.get(interval.object_id) {
            Some(previous) => interval.end >= previous.end,
            None => true,
        };
        if replace {
            last.insert(interval.object_id.to_string(), interval);
        }
    }
    let mut out: HashMap<String, BTreeSet<String>> = HashMap::new();
    for state in &court.prs {
        if state.pr.state != "merged" || state.pr.closed_ts.is_none() {
            continue;
        }
        let tail = match last.get(&state.pr.object_id) {
            Some(tail) => *tail,
            None => continue,
        };
        out.insert(
            state.pr.object_id.clone(),
            tail.person_holders()
                .into_iter()
                .filter(|person| *person != state.pr.actor)
                .collect(),
        );
    }
    out
}
