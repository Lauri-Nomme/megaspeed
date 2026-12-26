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

/// The closed set of event-attribute keys the analysis reads, projected at
/// load. A `serde_json::Value` map per event is ~1.5 KB of map/index overhead
/// for what the blocks read as at most a handful of scalars; this is the same
/// accessor surface over named fields.
#[derive(Clone, Debug, Default)]
pub struct Attributes {
    pub to_status: Option<Box<str>>,
    pub from_status: Option<Box<str>>,
    pub change: Option<Box<str>>,
    pub push_class: Option<Box<str>>,
    pub cause: Option<Box<str>>,
    pub severity: Option<Box<str>>,
    pub result: Option<Box<str>>,
    pub state: Option<Box<str>>,
    pub log_delay_bucket: Option<Box<str>>,
    /// `attr_bool`'s coercion, applied once at load: a bool, a non-empty
    /// string other than "false", or a non-zero number.
    pub approvals_lost: bool,
    pub sentinel: Option<bool>,
    pub at_start: Option<bool>,
    pub points: Option<i64>,
    pub sprint_id: Option<i64>,
    pub time_spent_seconds: Option<i64>,
    pub log_delay_seconds: Option<i64>,
}

impl Attributes {
    /// Every key the projection carries; the closed-set test compares the
    /// crate's read literals against this list.
    #[cfg(test)]
    pub const KEYS: [&'static str; 16] = [
        "to_status",
        "from_status",
        "change",
        "push_class",
        "cause",
        "severity",
        "result",
        "state",
        "log_delay_bucket",
        "approvals_lost",
        "sentinel",
        "at_start",
        "points",
        "sprint_id",
        "time_spent_seconds",
        "log_delay_seconds",
    ];

    /// Project one parsed attribute object. Missing and null keys both read as
    /// absent, and a key of the wrong JSON type reads as absent, exactly as
    /// the old `Value::get` + `as_str`/`as_i64`/`as_bool` helpers did.
    pub fn from_value(value: &Value) -> Attributes {
        let map = match value {
            Value::Object(map) => map,
            _ => return Attributes::default(),
        };
        let text = |key: &str| -> Option<Box<str>> {
            match map.get(key) {
                Some(Value::String(text)) => Some(text.as_str().into()),
                _ => None,
            }
        };
        let int = |key: &str| -> Option<i64> {
            match map.get(key) {
                Some(Value::Number(number)) => number.as_i64(),
                _ => None,
            }
        };
        let flag = |key: &str| -> Option<bool> {
            match map.get(key) {
                Some(Value::Bool(flag)) => Some(*flag),
                _ => None,
            }
        };
        Attributes {
            to_status: text("to_status"),
            from_status: text("from_status"),
            change: text("change"),
            push_class: text("push_class"),
            cause: text("cause"),
            severity: text("severity"),
            result: text("result"),
            state: text("state"),
            log_delay_bucket: text("log_delay_bucket"),
            approvals_lost: map
                .get("approvals_lost")
                .map(bool_like)
                .unwrap_or(false),
            sentinel: flag("sentinel"),
            at_start: flag("at_start"),
            points: int("points"),
            // The sprint id was read as a number or a numeric string.
            sprint_id: match map.get("sprint_id") {
                Some(Value::Number(number)) => number.as_i64(),
                Some(Value::String(text)) => text.parse::<i64>().ok(),
                _ => None,
            },
            time_spent_seconds: int("time_spent_seconds"),
            log_delay_seconds: int("log_delay_seconds"),
        }
    }

    pub fn attr_str(&self, key: &str) -> Option<&str> {
        match key {
            "to_status" => self.to_status.as_deref(),
            "from_status" => self.from_status.as_deref(),
            "change" => self.change.as_deref(),
            "push_class" => self.push_class.as_deref(),
            "cause" => self.cause.as_deref(),
            "severity" => self.severity.as_deref(),
            "result" => self.result.as_deref(),
            "state" => self.state.as_deref(),
            "log_delay_bucket" => self.log_delay_bucket.as_deref(),
            _ => None,
        }
    }

    pub fn attr_i64(&self, key: &str) -> Option<i64> {
        match key {
            "points" => self.points,
            "sprint_id" => self.sprint_id,
            "time_spent_seconds" => self.time_spent_seconds,
            "log_delay_seconds" => self.log_delay_seconds,
            _ => None,
        }
    }

    pub fn attr_bool(&self, key: &str) -> bool {
        match key {
            "approvals_lost" => self.approvals_lost,
            _ => false,
        }
    }

}

/// The old `attr_bool` coercion, kept for `approvals_lost`.
fn bool_like(value: &Value) -> bool {
    match value {
        Value::Bool(flag) => *flag,
        Value::String(text) => !text.is_empty() && text != "false",
        Value::Number(number) => number.as_f64().map(|v| v != 0.0).unwrap_or(false),
        _ => false,
    }
}

#[derive(Clone, Debug)]
pub struct Event {
    /// The event's store key, needed only for the per-PR ordering during load;
    /// the loader clears it once the PR's events are sorted.
    pub key: String,
    pub ts: i64,
    pub activity: &'static str,
    pub actor: &'static str,
    pub attributes: Attributes,
    pub people: Vec<&'static str>,
    pub thread_outcome: Option<&'static str>,
    pub comment_kind: Option<&'static str>,
}

impl Event {
    pub fn attr_str(&self, key: &str) -> Option<&str> {
        self.attributes.attr_str(key)
    }

    pub fn attr_bool(&self, key: &str) -> bool {
        self.attributes.attr_bool(key)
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
    pub object_id: &'static str,
    pub author: &'static str,
    pub start: i64,
    pub end: i64,
    pub phase: &'static str,
    pub ball: &'static str,
    pub ball_person: Option<&'static str>,
    pub by: &'static str,
    pub kind: &'static str,
    pub evidence: Option<&'static str>,
    pub commits: i64,
    pub open: bool,
    pub ball_people: Vec<&'static str>,
    pub roster: Vec<&'static str>,
    pub pending_all: Vec<&'static str>,
    pub approved: Vec<&'static str>,
    pub author_open: bool,
    pub ready: bool,
    pub ci: bool,
    pub business_seconds: Option<f64>,
    /// The interval's hours, rounded once at load (`metrics::hours_of` over
    /// the priced seconds). `hours()` is read ~100k times per request and
    /// `hours_of` is a format-and-parse, not arithmetic; the value is a pure
    /// function of `business_seconds`/the span, both final before it is set.
    pub hours: f64,
    /// (person, business hours) in person order; a BTreeMap's iteration order
    /// without the per-entry map node and key allocation.
    pub holder_hours: Vec<(&'static str, f64)>,
    pub abandoned: bool,
    pub activity: &'static str,
}

impl Interval {
    pub fn seconds(&self) -> f64 {
        ((self.end - self.start) as f64 / 1e6).max(0.0)
    }

    pub fn hours(&self) -> f64 {
        self.hours
    }

    pub fn hours_for(&self, person: &str) -> f64 {
        match self
            .holder_hours
            .iter()
            .find(|(name, _hours)| *name == person)
        {
            Some((_name, hours)) => *hours,
            None => self.hours(),
        }
    }

    pub fn measured(&self) -> bool {
        self.phase != SNAPSHOT_PHASE
    }

    pub fn waited_on(&self) -> Option<String> {
        if let Some(person) = self.ball_person {
            return Some(person.to_string());
        }
        if self.ball == "author" {
            return Some(self.author.to_string());
        }
        if self.ball == REVIEW || self.ball == "sentinel" {
            return Some(String::from(REVIEW));
        }
        if self.ball.is_empty() {
            return None;
        }
        Some(self.ball.to_string())
    }

    /// holders: every party the ball was concurrently with (person resolution).
    pub fn holders(&self) -> Vec<String> {
        if self.abandoned {
            return Vec::new();
        }
        if !self.ball_people.is_empty() || !self.roster.is_empty() {
            return self
                .ball_people
                .iter()
                .map(|person| person.to_string())
                .collect();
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
        self.ball.to_string()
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
    /// The whole live event log's size (`BallCourt.events`): a row no PR claims
    /// still counts. Read by the blocking graph's totals.
    pub events: i64,
    pub sentinels: BTreeSet<String>,
    pub bots: HashSet<String>,
    /// prd/40: does the sentinel's gate open only after every peer answered?
    pub sentinel_after_peers: bool,
    /// Why a configured calendar was ignored (a broken config), if it was:
    /// the analysis then runs wall-clock and the payloads say so.
    pub calendar_error: Option<String>,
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

    /// The PR repositories this store holds, sorted (analysis.ballcourt's
    /// `BallCourt.repos`): the set `?repo=` validates against.
    pub fn repos(&self) -> Vec<&str> {
        let mut repos: Vec<&str> = self
            .prs
            .iter()
            .map(|state| state.pr.repo.as_str())
            .filter(|repo| !repo.is_empty())
            .collect();
        repos.sort_unstable();
        repos.dedup();
        repos
    }

    /// analysis.ballcourt.scope_to_repo: the same reconstruction narrowed to
    /// one repo's PRs, their intervals and their PR-side events. Roles do not
    /// narrow (sentinels and bots are store-wide identities), and the Jira
    /// side is scoped separately (`jira::scope_to_repo`).
    pub fn scope_to_repo(&self, repo: &str) -> Court {
        let mut prs: Vec<PrState> = Vec::new();
        let mut intervals: Vec<Interval> = Vec::new();
        for state in &self.prs {
            if state.pr.repo != repo {
                continue;
            }
            let start = intervals.len();
            intervals.extend_from_slice(self.intervals_of(state));
            let mut scoped = state.clone();
            scoped.interval_start = start as u32;
            scoped.interval_len = (intervals.len() - start) as u32;
            prs.push(scoped);
        }
        let mut order: Vec<u32> = (0..intervals.len() as u32).collect();
        order.sort_by(|left, right| {
            let left = &intervals[*left as usize];
            let right = &intervals[*right as usize];
            (left.start, &left.object_id).cmp(&(right.start, &right.object_id))
        });
        // analysis.ballcourt.scope_to_repo re-counts the scoped event log as
        // the sum of its PRs' events, not the store's total.
        let events = prs.iter().map(|state| state.events.len() as i64).sum();
        Court {
            intervals,
            order,
            prs,
            snapshot: self.snapshot,
            events,
            sentinels: self.sentinels.clone(),
            bots: self.bots.clone(),
            sentinel_after_peers: self.sentinel_after_peers,
            calendar_error: self.calendar_error.clone(),
        }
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

#[cfg(test)]
mod tests {
    use super::*;

    fn object(json: &str) -> Attributes {
        Attributes::from_value(&serde_json::from_str(json).unwrap())
    }

    /// The loader's projection has the same read semantics as the old
    /// `Value` helpers: missing and null are absent, wrong-typed keys are
    /// absent, and `approvals_lost` keeps `attr_bool`'s coercion.
    #[test]
    fn attribute_projection_preserves_helper_semantics() {
        let attrs = object(
            r#"{"to_status":"done","from_status":null,"change":"added",
                "points":2,"sprint_id":"17","time_spent_seconds":90,
                "approvals_lost":"true","sentinel":true,"at_start":false,
                "severity":3,"result":"passed"}"#,
        );
        assert_eq!(attrs.attr_str("to_status"), Some("done"));
        assert_eq!(attrs.attr_str("from_status"), None);
        assert_eq!(attrs.attr_str("change"), Some("added"));
        assert_eq!(attrs.attr_str("severity"), None);
        assert_eq!(attrs.attr_str("result"), Some("passed"));
        assert_eq!(attrs.attr_i64("points"), Some(2));
        assert_eq!(attrs.attr_i64("sprint_id"), Some(17));
        assert_eq!(attrs.attr_i64("time_spent_seconds"), Some(90));
        assert_eq!(attrs.attr_i64("log_delay_seconds"), None);
        assert!(attrs.attr_bool("approvals_lost"));
        assert_eq!(attrs.sentinel, Some(true));
        assert_eq!(attrs.at_start, Some(false));
        assert!(!attrs.attr_bool("sentinel"));

        let empty = Attributes::default();
        assert_eq!(empty.attr_str("to_status"), None);
        assert!(!empty.attr_bool("approvals_lost"));
        assert_eq!(empty.sentinel, None);
        // A non-object payload reads as all-absent.
        let scalar = Attributes::from_value(&Value::from(1));
        assert_eq!(scalar.attr_i64("points"), None);
    }

    /// Every attribute key the crate reads must be in `Attributes::KEYS`.
    /// A block that starts reading a new key fails here instead of silently
    /// getting `None`.
    #[test]
    fn attribute_reads_are_a_closed_set() {
        let known: std::collections::BTreeSet<&str> = Attributes::KEYS.iter().copied().collect();
        let mut read: std::collections::BTreeSet<String> = std::collections::BTreeSet::new();
        let dir = format!("{}/src", env!("CARGO_MANIFEST_DIR"));
        let mut files = 0;
        for entry in std::fs::read_dir(&dir).expect("src/ is readable") {
            let path = entry.unwrap().path();
            if path.extension().and_then(|ext| ext.to_str()) != Some("rs") {
                continue;
            }
            files += 1;
            let text = std::fs::read_to_string(&path).unwrap();
            // Built at runtime so this test's own needles are not in the source.
            let needles = [
                format!("attr_{}(", "str") + "\"",
                format!("attr_{}(", "i64") + "\"",
                format!("attr_{}(", "bool") + "\"",
                format!("event.attributes.{}(", "get") + "\"",
            ];
            for needle in &needles {
                let mut rest = text.as_str();
                while let Some(position) = rest.find(needle.as_str()) {
                    rest = &rest[position + needle.len()..];
                    match rest.find('"') {
                        Some(end) => {
                            read.insert(rest[..end].to_string());
                        }
                        None => break,
                    }
                }
            }
        }
        assert!(files > 10, "scanned {files} source files");
        let unexpected: Vec<&String> = read
            .iter()
            .filter(|key| !known.contains(key.as_str()))
            .collect();
        assert!(
            unexpected.is_empty(),
            "attribute keys read but not projected: {unexpected:?}"
        );
        // The scan must actually see the reads it exists for.
        assert!(read.contains("to_status"));
        assert!(read.contains("push_class"));
        assert!(read.contains("approvals_lost"));
    }
}
