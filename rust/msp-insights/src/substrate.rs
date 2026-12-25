//! The shared substrate: one pass over the court producing the facts every
//! block folds over.
//!
//! The Python calls ~20 block functions, each taking `(court, window)` and each
//! walking the same 34,723 intervals to rebuild its own grouping. That walk is
//! paid once here and read by every ported block, which is where the multiplier
//! against the Python comes from — a block that rebuilds its own walk cannot
//! beat it by much, however fast the fold is.

use std::collections::BTreeMap;
use std::collections::HashMap;
use std::collections::HashSet;
use std::cell::OnceCell;
use std::sync::Arc;
use std::time::Instant;

use crate::calendar::Calendar;
use crate::cycle::{self, Cycle};
use crate::facts::{self, PrFacts};
use crate::jira::JiraData;
use crate::load;
use crate::model::{Court, Interval, Pr, PrState};

/// analysis.ballcourt._parent_keys: a key on most PRs is a parent/epic link.
pub const PARENT_KEY_SHARE: f64 = 0.25;
pub const PARENT_KEY_MIN_PRS: i64 = 3;

pub fn parent_keys(states: &[PrState]) -> HashSet<String> {
    // The Python builds {object_id: pr} first, so a repeated object id counts
    // once -- both in the corpus size and in every key's tally.
    let mut seen: HashMap<&str, &Pr> = HashMap::new();
    for state in states {
        seen.entry(state.pr.object_id.as_str()).or_insert(&state.pr);
    }
    let mut counts: HashMap<String, i64> = HashMap::new();
    let total = seen.len() as i64;
    for pr in seen.values() {
        for key in &pr.ticket_keys {
            *counts.entry(key.clone()).or_insert(0) += 1;
        }
    }
    if total <= PARENT_KEY_MIN_PRS {
        return HashSet::new();
    }
    let threshold = PARENT_KEY_MIN_PRS.max((total as f64 * PARENT_KEY_SHARE + 0.999) as i64);
    counts
        .into_iter()
        .filter(|(_key, count)| *count >= threshold)
        .map(|(key, _count)| key)
        .collect()
}

/// One sample per run of intervals in which the same person held the ball on
/// the same PR (analysis.rules._episodes).
#[derive(Clone, Debug)]
pub struct Episode {
    pub person: String,
    pub object_id: String,
    pub hours: f64,
    pub first_ts: i64,
    pub last_ts: i64,
}

#[derive(Clone, Copy, PartialEq)]
pub enum EpisodeKind {
    // (variant bodies follow)

    Review,
    Author,
}

pub struct Substrate<'a> {
    /// PR object id -> its measured intervals, in start order.
    pub by_pr: HashMap<&'a str, Vec<&'a Interval>>,
    pub review_episodes: Vec<Episode>,
    pub author_episodes: Vec<Episode>,
    /// PR object id -> reviewers still pending at merge (rules: S7), built on
    /// first use: it walks the store's stock of PRs, so a block that does not
    /// read it must not pay for it (a days=28 request is the common case).
    pending: OnceCell<HashMap<String, std::collections::BTreeSet<String>>>,
    /// PR object id -> the PR, for the row builders.
    pub pr_meta: HashMap<&'a str, &'a crate::model::Pr>,
    /// Ticket keys that are parent/epic links, not work items — store-scoped,
    /// so it is built when a store-scoped block asks for it.
    parents: OnceCell<HashSet<String>>,
    /// Per-PR facts (first review, rounds, approvals, the two hour spans),
    /// built once and read by every rules block that needs them.
    facts: OnceCell<HashMap<String, PrFacts>>,
    /// Story key -> its cycle, when the substrate was built with the ticket
    /// layer. One derivation per story, read by every ticket block.
    pub cycles: HashMap<String, Cycle>,
    /// Every story's cycle, built on first use: `rework` and the aging
    /// thresholds read the whole store, not the window's cohort. A caller that
    /// keeps a store-wide derivation (the extension's handle) hands it in with
    /// `with_cycles`, so a Jira-only request is not rebuilt per call.
    all_cycles: OnceCell<Arc<HashMap<String, Cycle>>>,
    /// time_to_merge, built once: cycle_time quotes its median (the Python's
    /// `_CourtPass.survival`), so a request that reads both pays for one fit.
    survival: OnceCell<crate::json::Json>,
    pub window: (i64, i64),
    pub build_seconds: f64,
}

/// analysis.rules._overlap: a measured interval that intersects the window.
pub fn overlaps(interval: &Interval, window: (i64, i64)) -> bool {
    interval.measured() && interval.start < window.1 && interval.end > window.0
}

impl<'a> Substrate<'a> {
    /// The by-PR index and the PR meta only: `cycle`, `in_flight_age`,
    /// `segment_hours` and `throughput` read the window and the cycles, never
    /// the episode runs, so they must not pay for two walks they do not read.
    pub fn build_shallow(
        court: &'a Court,
        window: (i64, i64),
        jira: Option<&JiraData>,
    ) -> Substrate<'a> {
        let started = Instant::now();
        let mut by_pr: HashMap<&'a str, Vec<&'a Interval>> = HashMap::new();
        for interval in court.ordered() {
            by_pr.entry(interval.object_id).or_default().push(interval);
        }
        let pr_meta: HashMap<&'a str, &'a crate::model::Pr> = court
            .prs
            .iter()
            .map(|state| (state.pr.object_id.as_str(), &state.pr))
            .collect();
        let _ = jira;
        Substrate {
            by_pr,
            review_episodes: Vec::new(),
            author_episodes: Vec::new(),
            pending: OnceCell::new(),
            pr_meta,
            parents: OnceCell::new(),
            facts: OnceCell::new(),
            cycles: HashMap::new(),
            all_cycles: OnceCell::new(),
            survival: OnceCell::new(),
            window,
            build_seconds: started.elapsed().as_secs_f64(),
        }
    }

    pub fn build(court: &'a Court, window: (i64, i64), jira: Option<&JiraData>) -> Substrate<'a> {
        let started = Instant::now();
        // Pass 1: group the intervals by PR. court.ordered() walks the flat
        // list in (start, object_id) order, so each PR's list comes out in
        // start order.
        let mut by_pr: HashMap<&'a str, Vec<&'a Interval>> = HashMap::new();
        let mut order: Vec<&'a str> = Vec::new();
        for interval in court.ordered() {
            let entry = by_pr.entry(interval.object_id).or_default();
            if entry.is_empty() {
                order.push(interval.object_id);
            }
            entry.push(interval);
        }
        // Pass 2: the episode runs, for both resolutions, once.
        let review_episodes = episodes(&by_pr, &order, court, window, EpisodeKind::Review);
        let author_episodes = episodes(&by_pr, &order, court, window, EpisodeKind::Author);
        // Pass 3: the row builders' PR index.
        let pr_meta: HashMap<&'a str, &'a crate::model::Pr> = court
            .prs
            .iter()
            .map(|state| (state.pr.object_id.as_str(), &state.pr))
            .collect();
        // Cycles are built for the window's cohort only, the same scope the
        // Python's lazy _cycle gets asked for: building all 1,315 stories made
        // a days=28 request pay the whole store's derivation.
        let cycles: HashMap<String, Cycle> = match jira {
            Some(data) => data
                .stories
                .iter()
                .filter(|story| match story.start() {
                    Some(start) => start >= window.0 && start <= window.1,
                    None => false,
                })
                .map(|story| (story.key.clone(), cycle::build(story, court)))
                .collect(),
            None => HashMap::new(),
        };
        let build_seconds = started.elapsed().as_secs_f64();
        Substrate {
            by_pr,
            review_episodes,
            author_episodes,
            pending: OnceCell::new(),
            pr_meta,
            parents: OnceCell::new(),
            facts: OnceCell::new(),
            cycles,
            all_cycles: OnceCell::new(),
            survival: OnceCell::new(),
            window,
            build_seconds,
        }
    }

    /// Every story's cycle, built once (store-scoped, lazily).
    pub fn all_cycles(
        &self,
        court: &Court,
        data: &JiraData,
    ) -> &HashMap<String, Cycle> {
        self.all_cycles
            .get_or_init(|| {
                Arc::new(
                    data.stories
                        .iter()
                        .map(|story| (story.key.clone(), cycle::build(story, court)))
                        .collect(),
                )
            })
            .as_ref()
    }

    /// Hand in a store-wide cycle map (the handle's cache) instead of building
    /// one per request. The map must have been built on this same court.
    pub fn with_cycles(self, cycles: Arc<HashMap<String, Cycle>>) -> Self {
        let _ = self.all_cycles.set(cycles);
        self
    }

    /// One story's cycle, from whichever map carries it.
    pub fn cycle(
        &self,
        court: &Court,
        data: &JiraData,
        story: &crate::jira::Story,
    ) -> Option<&Cycle> {
        match self.cycles.get(&story.key) {
            Some(cycle) => Some(cycle),
            None => self.all_cycles(court, data).get(&story.key),
        }
    }

    /// Reviewers still pending when each PR merged (store-scoped, lazily).
    pub fn pending_at_close(
        &self,
        court: &Court,
    ) -> &HashMap<String, std::collections::BTreeSet<String>> {
        self.pending.get_or_init(|| load::pending_at_close(court))
    }

    /// The store's parent/epic key set (store-scoped, lazily).
    pub fn parents(&self, court: &Court) -> &HashSet<String> {
        self.parents.get_or_init(|| parent_keys(&court.prs))
    }

    /// The Kaplan-Meier fit for this window, built on first use.
    pub fn survival(
        &self,
        court: &Court,
        calendar: Option<&Calendar>,
    ) -> &crate::json::Json {
        self.survival
            .get_or_init(|| crate::survival::compute(court, self, calendar, self.window))
    }

    /// Per-PR facts for every PR on the court, built on first use: the first
    /// human review, the rounds, the approvals and the two hour spans are one
    /// event scan per PR instead of one per block.
    pub fn facts_for(
        &self,
        court: &Court,
        calendar: Option<&Calendar>,
    ) -> &HashMap<String, PrFacts> {
        self.facts.get_or_init(|| facts::build(court, calendar))
    }


    /// The waiting breakdown a block may want: phase -> hours, over the court.
    pub fn phase_hours(&self) -> BTreeMap<String, f64> {
        let mut out: BTreeMap<String, f64> = BTreeMap::new();
        for interval in self.by_pr.values().flatten() {
            *out.entry(interval.phase.to_string()).or_insert(0.0) += interval.hours();
        }
        out
    }
}

fn episodes<'a>(
    by_pr: &HashMap<&'a str, Vec<&'a Interval>>,
    order: &[&'a str],
    court: &Court,
    window: (i64, i64),
    kind: EpisodeKind,
) -> Vec<Episode> {
    let mut out: Vec<Episode> = Vec::new();
    // The Python groups `by_pr_window` by walking the global interval list and
    // keeping only the overlapping ones, so a PR enters at the position of its
    // **first overlapping** interval — not its first interval overall. At a
    // narrow window the two orders differ, and the episode list order with it.
    let mut window_order: Vec<&str> = Vec::new();
    let mut seen: std::collections::HashSet<&str> = std::collections::HashSet::new();
    for interval in court.ordered() {
        if !overlaps(interval, window) {
            continue;
        }
        if seen.insert(interval.object_id) {
            window_order.push(interval.object_id);
        }
    }
    for object_id in &window_order {
        let intervals = match by_pr.get(*object_id) {
            Some(intervals) => intervals,
            None => continue,
        };
        let mut open: Vec<Episode> = Vec::new();
        for interval in intervals {
            if !overlaps(interval, window) {
                continue;
            }
            let people: Vec<String> = match kind {
                EpisodeKind::Author => {
                    if interval.author_open && !court.bots.contains(interval.author) {
                        vec![interval.author.to_string()]
                    } else {
                        Vec::new()
                    }
                }
                EpisodeKind::Review => interval
                    .person_holders()
                    .into_iter()
                    .filter(|person| *person != interval.author)
                    .collect(),
            };
            open.retain(|episode| {
                let keep = people.iter().any(|person| *person == episode.person);
                if !keep {
                    out.push(episode.clone());
                }
                keep
            });
            for person in people {
                let hours = interval.hours_for(&person);
                match open.iter_mut().find(|episode| episode.person == person) {
                    Some(episode) => {
                        episode.hours += hours;
                        episode.last_ts = interval.end;
                    }
                    None => open.push(Episode {
                        person,
                        object_id: object_id.to_string(),
                        hours,
                        first_ts: interval.start,
                        last_ts: interval.end,
                    }),
                }
            }
        }
        out.extend(open);
    }
    out
}
