//! The reconstructed timeline: intervals with a phase and a holder, and the
//! PR states they came from (analysis/ballcourt.py).

use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};

use serde_json::Value;

pub const SNAPSHOT_PHASE: &str = "unobserved";
pub const REVIEW: &str = "review";
pub const CI: &str = "CI";
pub const READY: &str = "ready";
pub const CALENDAR: &str = "calendar";
pub const STATUS_NONE: &str = "none";
pub const STATUS_APPROVED: &str = "approved";
pub const STATUS_NEEDS_WORK: &str = "needs_work";
pub const STATUS_REVIEWED: &str = "reviewed";

pub const REVIEWER_ACTIONS: [&str; 4] =
    ["pr_approved", "pr_unapproved", "pr_needs_work", "reviewer_changed"];
pub const RESPONSE_ACTIONS: [&str; 4] =
    ["pr_approved", "pr_needs_work", "pr_unapproved", "comment_added"];
pub const AUTHOR_ACTIONS: [&str; 2] = ["pr_pushed", "rebased"];
pub const TERMINAL: [&str; 2] = ["pr_merged", "pr_declined"];
pub const STALE_ON_PUSH: [&str; 2] = [STATUS_NEEDS_WORK, STATUS_REVIEWED];
pub const BUILD_RESULTS: [&str; 5] = ["success", "failed", "passed", "green", "red"];
pub const BUSINESS_HOURS_PER_DAY: f64 = 8.0;

pub fn in_list(list: &[&str], value: &str) -> bool {
    list.contains(&value)
}

#[derive(Clone, Debug)]
pub struct Event {
    pub key: String,
    pub ts: i64,
    pub activity: String,
    pub actor: String,
    pub repo: String,
    pub pr_id: Option<i64>,
    pub attributes: Value,
    pub people: Vec<String>,
    pub thread_outcome: Option<String>,
    pub comment_kind: Option<String>,
}

impl Event {
    pub fn attr_str(&self, key: &str) -> Option<&str> {
        self.attributes.get(key).and_then(|value| value.as_str())
    }

    pub fn attr_bool(&self, key: &str) -> bool {
        match self.attributes.get(key) {
            Some(Value::Bool(flag)) => *flag,
            Some(Value::String(text)) => !text.is_empty() && text != "false",
            Some(Value::Number(number)) => number.as_f64().map(|v| v != 0.0).unwrap_or(false),
            _ => false,
        }
    }
}

#[derive(Clone, Debug)]
pub struct Pr {
    pub object_id: String,
    pub repo: String,
    pub pr_id: i64,
    pub ticket_keys: Vec<String>,
    pub actor: String,
    pub state: String,
    pub created_ts: i64,
    pub closed_ts: Option<i64>,
    pub source_ref: Option<String>,
    pub target_ref: Option<String>,
    pub lines_added: Option<i64>,
    pub lines_removed: Option<i64>,
}

#[derive(Clone, Debug, Default)]
pub struct Interval {
    pub object_id: String,
    pub repo: String,
    pub number: i64,
    pub tickets: Vec<String>,
    pub author: String,
    pub start: i64,
    pub end: i64,
    pub phase: String,
    pub ball: String,
    pub ball_person: Option<String>,
    pub by: String,
    pub kind: String,
    pub evidence: Option<String>,
    pub commits: i64,
    pub open: bool,
    pub ball_people: Vec<String>,
    pub roster: Vec<String>,
    pub pending_all: Vec<String>,
    pub approved: Vec<String>,
    pub author_open: bool,
    pub ready: bool,
    pub ci: bool,
    pub business_seconds: Option<f64>,
    pub holder_hours: BTreeMap<String, f64>,
    pub abandoned: bool,
    pub activity: String,
}

impl Interval {
    pub fn seconds(&self) -> f64 {
        ((self.end - self.start) as f64 / 1e6).max(0.0)
    }

    pub fn hours(&self) -> f64 {
        match self.business_seconds {
            Some(seconds) => crate::metrics::hours_of(seconds),
            None => crate::metrics::hours_of(self.seconds()),
        }
    }

    pub fn hours_for(&self, person: &str) -> f64 {
        match self.holder_hours.get(person) {
            Some(hours) => *hours,
            None => self.hours(),
        }
    }

    pub fn measured(&self) -> bool {
        self.phase != SNAPSHOT_PHASE
    }

    pub fn waited_on(&self) -> Option<String> {
        if let Some(person) = &self.ball_person {
            return Some(person.clone());
        }
        if self.ball == "author" {
            return Some(self.author.clone());
        }
        if self.ball == REVIEW || self.ball == "sentinel" {
            return Some(String::from(REVIEW));
        }
        if self.ball.is_empty() {
            return None;
        }
        Some(self.ball.clone())
    }

    /// holders: every party the ball was concurrently with (person resolution).
    pub fn holders(&self) -> Vec<String> {
        if self.abandoned {
            return Vec::new();
        }
        if !self.ball_people.is_empty() || !self.roster.is_empty() {
            return self.ball_people.clone();
        }
        match self.waited_on() {
            Some(person) => vec![person],
            None => Vec::new(),
        }
    }

    pub fn person_holders(&self) -> Vec<String> {
        self.holders()
            .into_iter()
            .filter(|person| !is_synthetic(person))
            .collect()
    }

    pub fn owner(&self) -> Option<String> {
        let people = self.person_holders();
        if people.len() == 1 {
            people.first().cloned()
        } else {
            None
        }
    }

    pub fn solo(&self) -> bool {
        self.holders().len() == 1
    }

    pub fn ball_label(&self) -> String {
        if let Some(owner) = self.owner() {
            if self.holders().len() == 1 || self.ball == "author" {
                return owner;
            }
        }
        if self.ball == REVIEW || self.ball == "sentinel" {
            return String::from(REVIEW);
        }
        self.ball.clone()
    }
}

pub fn is_synthetic(person: &str) -> bool {
    matches!(person, REVIEW | CI | CALENDAR | READY)
}

#[derive(Clone, Debug)]
pub struct PrState {
    pub pr: Pr,
    pub events: Vec<Event>,
    pub commits: Vec<i64>,
    /// The PR's intervals are the contiguous range
    /// `court.intervals[start .. start + len]`; the court owns them.
    pub interval_start: u32,
    pub interval_len: u32,
    pub bots: HashSet<String>,
}

impl PrState {
    pub fn interval_range(&self) -> std::ops::Range<usize> {
        let start = self.interval_start as usize;
        start..start + self.interval_len as usize
    }
}

#[derive(Clone, Debug, Default)]
pub struct Court {
    /// The only owner of the intervals, grouped by PR in build order.
    pub intervals: Vec<Interval>,
    /// Positions into `intervals`, sorted by `(start, object_id)`: the time
    /// order the blocks used to get by sorting the interval list itself.
    pub order: Vec<u32>,
    pub prs: Vec<PrState>,
    pub snapshot: i64,
    pub sentinels: BTreeSet<String>,
    pub bots: HashSet<String>,
    /// prd/40: does the sentinel's gate open only after every peer answered?
    pub sentinel_after_peers: bool,
}

impl Court {
    pub fn hours_mode(&self) -> &'static str {
        "business"
    }

    pub fn first_pr_created(&self) -> Option<i64> {
        self.prs.iter().map(|state| state.pr.created_ts).min()
    }

    pub fn first_interval_start(&self) -> Option<i64> {
        self.intervals.iter().map(|interval| interval.start).min()
    }

    /// One PR's intervals, in the order the walk produced them (start order).
    pub fn intervals_of<'a>(&'a self, state: &PrState) -> &'a [Interval] {
        &self.intervals[state.interval_range()]
    }

    /// Every interval in time order `(start, object_id)`.
    pub fn ordered(&self) -> impl Iterator<Item = &Interval> {
        self.order
            .iter()
            .map(move |index| &self.intervals[*index as usize])
    }

    pub fn open_prs(&self) -> Vec<&PrState> {
        self.prs
            .iter()
            .filter(|state| state.pr.closed_ts.is_none())
            .collect()
    }
}

/// The reconstructed participant status after one event.
#[derive(Clone, Debug, Default)]
pub struct Status {
    pub reviewers: BTreeSet<String>,
    pub status: BTreeMap<String, String>,
    pub debt: BTreeSet<String>,
    pub answered: BTreeSet<String>,
    pub ci: bool,
    pub pending: BTreeSet<String>,
    pub pending_all: BTreeSet<String>,
    pub author_open: bool,
    pub ready: bool,
    pub ball: String,
    pub by: String,
    pub kind: String,
    pub since: i64,
    pub activity: String,
}

pub fn attr_of(value: &Value, key: &str) -> Option<String> {
    match value.get(key) {
        Some(Value::String(text)) => Some(text.clone()),
        Some(Value::Bool(flag)) => Some(flag.to_string()),
        Some(Value::Number(number)) => Some(number.to_string()),
        _ => None,
    }
}

pub fn json_str(value: &Value, key: &str) -> Option<String> {
    value.get(key).and_then(|item| item.as_str()).map(|text| text.to_string())
}

pub fn json_i64(value: &Value, key: &str) -> Option<i64> {
    value.get(key).and_then(|item| item.as_i64())
}

pub fn json_bool(value: &Value, key: &str) -> bool {
    match value.get(key) {
        Some(Value::Bool(flag)) => *flag,
        _ => false,
    }
}

/// Court plus the store-level facts the payload quotes (sources, event count).
#[derive(Clone, Debug, Default)]
pub struct Dataset {
    pub events: usize,
}

/// Helper used by the timeline: the map key of a PR.
pub fn pr_key(repo: &str, pr_id: i64) -> String {
    format!("PR:{repo}#{pr_id}")
}

pub fn map_get<'a, V>(map: &'a HashMap<String, V>, key: &str) -> Option<&'a V> {
    map.get(key)
}
