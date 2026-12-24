//! analysis/stack.py: the stacked-PR cascade (prd/22).
//!
//! A PR is *stacked* when its source branch is another PR's target branch, and
//! the store holds those as one-way ref digests. The DAG, the depth and the
//! re-review a lower-PR update forced up-stack are all derived from those
//! digests (never branch names), with the same two guards the Python applies:
//! the trunk is not a parent, and a parent must exist before its child.

use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};

use crate::calendar::Calendar;
use crate::json::*;
use crate::metrics::{self, py_sum, pyr};
use crate::model::{Court, Pr, PrState};

/// A lower-PR update that moves the branches above it.
pub const REBASE_CLASSES: [&str; 2] = ["pure_rebase", "rebase_conflict"];
pub const TRIGGER_PUSHES: [&str; 2] = ["pr_pushed", "rebased"];
/// One business day: how long after a lower-PR update a child's rebase still
/// counts as the cascade.
pub const DEFAULT_BUSINESS_DAY_HOURS: f64 = 24.0;
/// A stack deeper than this is a chain of waits, not a review.
pub const MAX_STACK_DEPTH: i64 = 2;
pub const DEEP_STACK: i64 = MAX_STACK_DEPTH + 1;

struct StackGraph<'a> {
    prs: Vec<(&'a str, &'a Pr)>,
    index: HashMap<&'a str, usize>,
    children: HashMap<&'a str, Vec<&'a str>>,
    parents: HashMap<&'a str, Vec<&'a str>>,
    depth: HashMap<&'a str, i64>,
    refs: i64,
    edges: Vec<(&'a str, &'a str)>,
    ignored_shared_branch_edges: i64,
    ignored_temporal_edges: i64,
}

impl<'a> StackGraph<'a> {
    fn pr(&self, object_id: &str) -> Option<&'a Pr> {
        self.index.get(object_id).map(|index| self.prs[*index].1)
    }

    /// analysis.stack.StackGraph.components: connected stacks, sorted by depth
    /// then id, each only when it has more than one PR.
    fn components(&self) -> Vec<Vec<&'a str>> {
        let mut seen: HashSet<&str> = HashSet::new();
        let mut stacks: Vec<Vec<&'a str>> = Vec::new();
        let mut roots: Vec<&str> = self.children.keys().copied().collect();
        roots.sort_unstable();
        for object_id in roots {
            if seen.contains(object_id) {
                continue;
            }
            let mut group: Vec<&'a str> = Vec::new();
            let mut queue: Vec<&'a str> = vec![object_id];
            while let Some(current) = queue.pop() {
                if !seen.insert(current) {
                    continue;
                }
                group.push(current);
                if let Some(children) = self.children.get(current) {
                    queue.extend(children.iter().copied());
                }
                if let Some(parents) = self.parents.get(current) {
                    queue.extend(parents.iter().copied());
                }
            }
            if group.len() > 1 {
                group.sort_by(|left, right| {
                    let depth = |id: &str| self.depth.get(id).copied().unwrap_or(0);
                    (depth(left), *left).cmp(&(depth(right), *right))
                });
                stacks.push(group);
            }
        }
        stacks
    }

    /// analysis.stack._descendants: transitive children per PR, computed once.
    fn descendants(&self) -> HashMap<&'a str, Vec<&'a str>> {
        fn walk<'a>(
            node: &'a str,
            graph: &StackGraph<'a>,
            memo: &mut HashMap<&'a str, BTreeSet<&'a str>>,
            path: &mut Vec<&'a str>,
        ) -> BTreeSet<&'a str> {
            if let Some(hit) = memo.get(node) {
                return hit.clone();
            }
            let mut out: BTreeSet<&'a str> = BTreeSet::new();
            if let Some(children) = graph.children.get(node) {
                for child in children {
                    if path.contains(child) {
                        continue;
                    }
                    out.insert(child);
                    path.push(*child);
                    out.extend(walk(child, graph, memo, path));
                    path.pop();
                }
            }
            memo.insert(node, out.clone());
            out
        }
        let mut memo: HashMap<&'a str, BTreeSet<&'a str>> = HashMap::new();
        let mut out: HashMap<&'a str, Vec<&'a str>> = HashMap::new();
        let mut objects: Vec<&'a str> = self.children.keys().copied().collect();
        objects.sort_unstable();
        for object_id in objects {
            let mut path: Vec<&'a str> = vec![object_id];
            let found = walk(object_id, self, &mut memo, &mut path);
            out.insert(object_id, found.into_iter().collect());
        }
        out
    }
}

/// analysis.stack._trunk_refs: a branch two or more PRs target is a shared base.
fn trunk_refs(states: &[PrState]) -> HashMap<String, HashSet<String>> {
    let mut counts: HashMap<String, BTreeMap<String, i64>> = HashMap::new();
    for state in states {
        if let Some(target) = &state.pr.target_ref {
            *counts
                .entry(state.pr.repo.clone())
                .or_default()
                .entry(target.clone())
                .or_insert(0) += 1;
        }
    }
    counts
        .into_iter()
        .map(|(repo, counter)| {
            (
                repo,
                counter
                    .into_iter()
                    .filter(|(_ref, count)| *count >= 2)
                    .map(|(name, _count)| name)
                    .collect(),
            )
        })
        .collect()
}

fn can_be_parent(parent: &Pr, child: &Pr) -> bool {
    if parent.created_ts > child.created_ts {
        return false;
    }
    match parent.closed_ts {
        Some(closed) if closed <= child.created_ts => false,
        _ => true,
    }
}

fn build<'a>(court: &'a Court) -> StackGraph<'a> {
    let prs: Vec<(&'a str, &'a Pr)> = court
        .prs
        .iter()
        .map(|state| (state.pr.object_id.as_str(), &state.pr))
        .collect();
    let index: HashMap<&'a str, usize> = prs
        .iter()
        .enumerate()
        .map(|(position, (object_id, _pr))| (*object_id, position))
        .collect();
    let trunk = trunk_refs(&court.prs);
    let mut by_source: HashMap<&'a str, Vec<&'a str>> = HashMap::new();
    let mut refs = 0i64;
    for (object_id, pr) in &prs {
        if pr.source_ref.is_some() || pr.target_ref.is_some() {
            refs += 1;
        }
        if let Some(source) = &pr.source_ref {
            by_source.entry(source.as_str()).or_default().push(*object_id);
        }
    }
    let mut children: HashMap<&'a str, Vec<&'a str>> = HashMap::new();
    let mut parents: HashMap<&'a str, Vec<&'a str>> = HashMap::new();
    let mut edges: Vec<(&'a str, &'a str)> = Vec::new();
    let mut ignored_shared = 0i64;
    let mut ignored_temporal = 0i64;
    // The Python iterates a dict (insertion order); the edges list is sorted at
    // the end either way, and the per-parent child lists are ordered by the
    // sorted source lookups, so iteration order cannot reach the payload.
    for (object_id, pr) in &prs {
        let target = match &pr.target_ref {
            Some(target) => target.as_str(),
            None => continue,
        };
        let mut candidates: Vec<&'a str> = by_source
            .get(target)
            .map(|list| list.clone())
            .unwrap_or_default();
        candidates.sort_unstable();
        for parent in candidates {
            if parent == *object_id {
                continue;
            }
            let parent_pr = prs[*index.get(parent).unwrap()].1;
            let repo = if parent_pr.repo.is_empty() {
                pr.repo.as_str()
            } else {
                parent_pr.repo.as_str()
            };
            if let Some(source) = &parent_pr.source_ref {
                if trunk
                    .get(repo)
                    .map(|set| set.contains(source))
                    .unwrap_or(false)
                {
                    ignored_shared += 1;
                    continue;
                }
            }
            if !can_be_parent(parent_pr, pr) {
                ignored_temporal += 1;
                continue;
            }
            children.entry(parent).or_default().push(*object_id);
            parents.entry(*object_id).or_default().push(parent);
            edges.push((parent, *object_id));
        }
    }
    edges.sort_unstable();
    // analysis.stack._depth: the longest chain below each PR, cycle-safe.
    fn walk_depth<'a>(
        object_id: &'a str,
        parents: &HashMap<&'a str, Vec<&'a str>>,
        memo: &mut HashMap<&'a str, i64>,
        path: &mut Vec<&'a str>,
    ) -> i64 {
        if let Some(hit) = memo.get(object_id) {
            return *hit;
        }
        let mut best = 0;
        if let Some(list) = parents.get(object_id) {
            for parent in list {
                if path.contains(parent) {
                    continue;
                }
                path.push(*parent);
                best = best.max(walk_depth(parent, parents, memo, path) + 1);
                path.pop();
            }
        }
        memo.insert(object_id, best);
        best
    }
    let mut depth: HashMap<&'a str, i64> = HashMap::new();
    for (object_id, _pr) in &prs {
        let mut path: Vec<&'a str> = vec![*object_id];
        walk_depth(object_id, &parents, &mut depth, &mut path);
    }
    StackGraph {
        prs,
        index,
        children,
        parents,
        depth,
        refs,
        edges,
        ignored_shared_branch_edges: ignored_shared,
        ignored_temporal_edges: ignored_temporal,
    }
}

/// analysis.stack._trigger: `"merge"` / `"rebase"` for a lower-PR update.
fn trigger(event: &crate::model::Event) -> Option<&'static str> {
    if event.activity == "pr_merged" {
        return Some("merge");
    }
    if TRIGGER_PUSHES.contains(&event.activity.as_str()) {
        if event.activity == "rebased" {
            return Some("rebase");
        }
        if let Some(class) = event.attr_str("push_class") {
            if REBASE_CLASSES.contains(&class) {
                return Some("rebase");
            }
        }
    }
    None
}

fn business_day_hours(calendar: Option<&Calendar>) -> f64 {
    // The calendar's default window, as the Python reads it.
    match calendar {
        Some(calendar) => {
            let window = calendar.default_window_hours();
            window.map(|hours| hours.max(0.5)).unwrap_or(DEFAULT_BUSINESS_DAY_HOURS)
        }
        None => DEFAULT_BUSINESS_DAY_HOURS,
    }
}

/// One attributed up-stack rebase. `pr`/`hours`/`depth` are what the block
/// reports (the rows and the critical path); the trigger that caused it is not
/// part of the metric's payload, so it is not carried.
struct Pair<'a> {
    pr: &'a str,
    hours: f64,
}

/// analysis.stack.metrics: the `stacked_cascade` block.
/// One stacked PR's drill row source.
struct StackSource<'a> {
    pr: &'a Pr,
    depth: i64,
    re_review: f64,
    rebases: i64,
    hours: f64,
    /// The unrounded hours the block sorts by (the emitted field is rounded).
    order_hours: f64,
    affected: bool,
}

fn compute<'a>(
    court: &'a Court,
    calendar: Option<&Calendar>,
    window: (i64, i64),
) -> (Json, Vec<StackSource<'a>>) {
    let (start, end) = window;
    let graph = build(court);
    let descendants = graph.descendants();
    let mut intervals: HashMap<&str, Vec<&crate::model::Interval>> = HashMap::new();
    for interval in &court.intervals {
        intervals
            .entry(interval.object_id.as_str())
            .or_default()
            .push(interval);
    }
    let states: HashMap<&str, &PrState> = court
        .prs
        .iter()
        .map(|state| (state.pr.object_id.as_str(), state))
        .collect();

    // Every lower-PR update with a PR above it open at that moment, in time
    // order, so an upper PR's first push after two close triggers is one rebase.
    let mut found: Vec<(i64, &str, &'static str, Vec<&str>)> = Vec::new();
    let _ = &graph.depth;
    for state in &court.prs {
        let object_id = state.pr.object_id.as_str();
        let above = match descendants.get(object_id) {
            Some(above) if !above.is_empty() => above,
            _ => continue,
        };
        for event in &state.events {
            let kind = match trigger(event) {
                Some(kind) => kind,
                None => continue,
            };
            if event.ts < start || event.ts > end {
                continue;
            }
            let open_above: Vec<&str> = above
                .iter()
                .copied()
                .filter(|child| {
                    let pr = graph.pr(*child).unwrap();
                    pr.created_ts <= event.ts
                        && pr.closed_ts.map(|closed| closed > event.ts).unwrap_or(true)
                })
                .collect();
            if !open_above.is_empty() {
                found.push((event.ts, object_id, kind, open_above));
            }
        }
    }
    found.sort_by(|left, right| {
        (left.0, left.1, left.2)
            .cmp(&(right.0, right.1, right.2))
            .then(left.3.cmp(&right.3))
    });

    let day_hours = business_day_hours(calendar);
    let mut triggers = 0i64;
    let mut pairs: Vec<Pair> = Vec::new();
    let mut unfinished = 0i64;
    let mut attributed: HashSet<(&str, i64)> = HashSet::new();
    let mut late: HashSet<(&str, i64)> = HashSet::new();
    for (at, object_id, _kind, open_above) in &found {
        let mut caused = 0i64;
        for child in open_above {
            let child_state = match states.get(child) {
                Some(state) => *state,
                None => continue,
            };
            let push = child_state
                .events
                .iter()
                .find(|event| {
                    event.ts >= *at && TRIGGER_PUSHES.contains(&event.activity.as_str())
                });
            let push = match push {
                Some(push) => push,
                None => continue,
            };
            if attributed.contains(&(child, push.ts)) {
                continue;
            }
            let is_rebase = push.activity == "rebased"
                || push
                    .attr_str("push_class")
                    .map(|class| REBASE_CLASSES.contains(&class))
                    .unwrap_or(false);
            if !is_rebase {
                continue;
            }
            if push.ts < *at
                || crate::cycle::raw_hours(
                    calendar,
                    Some(child_state.pr.actor.as_str()),
                    *at,
                    push.ts,
                ) > day_hours
            {
                late.insert((object_id, *at));
                continue;
            }
            attributed.insert((child, push.ts));
            let (hours, finished) = match intervals.get(child) {
                Some(list) => match list.iter().find(|interval| interval.start == push.ts) {
                    Some(interval) if interval.phase == "review" => (interval.hours(), true),
                    _ => (0.0, false),
                },
                None => (0.0, false),
            };
            if !finished {
                unfinished += 1;
            }
            caused += 1;
            pairs.push(Pair { pr: child, hours });
        }
        if caused != 0 {
            triggers += 1;
        }
    }
    let mut hours_by_pr: BTreeMap<&str, f64> = BTreeMap::new();
    let mut rebases_by_pr: BTreeMap<&str, i64> = BTreeMap::new();
    for pair in &pairs {
        *hours_by_pr.entry(pair.pr).or_insert(0.0) += pair.hours;
        *rebases_by_pr.entry(pair.pr).or_insert(0) += 1;
    }

    // analysis.stack._critical_path: the longest root-to-leaf chain of cost.
    fn down<'a>(
        object_id: &'a str,
        graph: &StackGraph<'a>,
        hours_by_pr: &BTreeMap<&'a str, f64>,
        rebases_by_pr: &BTreeMap<&'a str, i64>,
        memo: &mut HashMap<&'a str, (f64, i64, Vec<&'a str>)>,
    ) -> (f64, i64, Vec<&'a str>) {
        if let Some(hit) = memo.get(object_id) {
            return hit.clone();
        }
        let mut best: (f64, i64, Vec<&'a str>) = (0.0, 0, Vec::new());
        if let Some(children) = graph.children.get(object_id) {
            let mut sorted: Vec<&'a str> = children.clone();
            sorted.sort_unstable();
            for child in sorted {
                let candidate = down(child, graph, hours_by_pr, rebases_by_pr, memo);
                let better = candidate.0 > best.0
                    || (candidate.0 == best.0
                        && !candidate.2.is_empty()
                        && candidate.2 < best.2);
                if better {
                    best = candidate;
                }
            }
        }
        let result = (
            pyr(hours_by_pr.get(object_id).copied().unwrap_or(0.0) + best.0, 2),
            rebases_by_pr.get(object_id).copied().unwrap_or(0) + best.1,
            {
                let mut chain = vec![object_id];
                chain.extend(best.2.iter().copied());
                chain
            },
        );
        memo.insert(object_id, result.clone());
        result
    }
    let mut memo: HashMap<&str, (f64, i64, Vec<&str>)> = HashMap::new();
    let mut best_hours = 0.0f64;
    let mut best_rebases = 0i64;
    let mut best_ids: Vec<&str> = Vec::new();
    for stack in graph.components() {
        for root in stack.iter().copied().filter(|oid| {
            graph
                .parents
                .get(oid)
                .map(|parents| parents.is_empty())
                .unwrap_or(true)
        }) {
            let (hours, rebases, chain) =
                down(root, &graph, &hours_by_pr, &rebases_by_pr, &mut memo);
            let better = hours > best_hours
                || (hours == best_hours
                    && !chain.is_empty()
                    && (best_ids.is_empty() || chain < best_ids));
            if better {
                best_hours = hours;
                best_rebases = rebases;
                best_ids = chain;
            }
        }
    }

    // The window's cohort, and the stacks that carry one of its stacked PRs.
    let mut cohort = 0i64;
    let mut cohort_ids: HashSet<&str> = HashSet::new();
    for state in &court.prs {
        if state.pr.created_ts >= start && state.pr.created_ts <= end {
            cohort += 1;
            cohort_ids.insert(state.pr.object_id.as_str());
        }
    }
    let mut stacked: Vec<&str> = cohort_ids
        .iter()
        .copied()
        .filter(|object_id| graph.depth.get(object_id).copied().unwrap_or(0) > 0)
        .collect();
    stacked.sort_unstable();
    let components = graph.components();
    let mut component_of: HashMap<&str, usize> = HashMap::new();
    for (position, component) in components.iter().enumerate() {
        for object_id in component {
            component_of.insert(object_id, position);
        }
    }
    let mut stack_positions: BTreeSet<usize> = BTreeSet::new();
    for object_id in &stacked {
        if let Some(position) = component_of.get(object_id) {
            stack_positions.insert(*position);
        }
    }
    let stack_count = stack_positions.len();
    let depths: Vec<f64> = stacked
        .iter()
        .map(|object_id| graph.depth.get(object_id).copied().unwrap_or(0) as f64)
        .collect();
    let rebases = pairs.len() as i64;
    // Python's sum([]) is the int 0 and round(0, 2) keeps it an int.
    let hours = if pairs.is_empty() {
        Json::from(0)
    } else {
        Json::from(pyr(py_sum(pairs.iter().map(|pair| pair.hours)), 2))
    };
    let available = graph.refs > 0;
    let mut note = if !available {
        String::from(
            "no PR carries source/target ref digests: this store predates the stack \
             measurement, so the stack DAG cannot be derived (re-ingest to measure it)",
        )
    } else if stack_count == 0 {
        String::from("every PR targets its own branch (or main): the corpus has no stacked PRs")
    } else if rebases == 0 {
        String::from(
            "stacks exist, but no lower-PR update was observed to force a rebase \
             up-stack inside this window",
        )
    } else {
        String::from(
            "one re-review round is priced from the rebase push to the next reviewer \
             action; a round that had not ended at the snapshot is reported as \
             unfinished, never as zero",
        )
    };
    if !late.is_empty() {
        note.push_str(&format!(
            "; {} trigger(s) had a rebase outside the {} business-hour attribution \
             window and were not priced",
            late.len(),
            metrics::py_g(day_hours)
        ));
    }
    let critical_repo = best_ids.last().and_then(|object_id| graph.pr(*object_id)).map(|pr| pr.repo.clone());
    let mut critical = jobject();
    critical
        .set("repo", jopt_str(critical_repo))
        .set(
            "chain",
            Json::Array(
                best_ids
                    .iter()
                    .filter_map(|object_id| graph.pr(object_id))
                    .map(|pr| Json::from(pr.pr_id))
                    .collect(),
            ),
        )
        .set("hours", Json::from(best_hours))
        .set("rebases", Json::from(best_rebases));

    let mut histogram = jobject();
    let levels: BTreeSet<i64> = depths.iter().map(|value| *value as i64).collect();
    for level in levels {
        histogram.set(
            &level.to_string(),
            Json::from(depths.iter().filter(|value| **value == level as f64).count() as i64),
        );
    }
    let mut depth_block = jobject();
    depth_block
        .set("n", Json::from(depths.len() as i64))
        .set("median", jopt_float(metrics::median(&depths)))
        .set(
            "max",
            Json::from(
                depths
                    .iter()
                    .copied()
                    .reduce(f64::max)
                    .map(|value| value as i64)
                    .unwrap_or(0),
            ),
        )
        .set("p90", jopt_float(metrics::p90(&depths)))
        .set(
            "deep_prs",
            Json::from(depths.iter().filter(|value| **value >= DEEP_STACK as f64).count() as i64),
        )
        .set("histogram", histogram);

    let mut rows_order = stacked.clone();
    rows_order.sort_by(|left, right| {
        let hours = |object_id: &str| hours_by_pr.get(object_id).copied().unwrap_or(0.0);
        let depth = |object_id: &str| graph.depth.get(object_id).copied().unwrap_or(0);
        (-hours(left))
            .partial_cmp(&-hours(right))
            .unwrap_or(std::cmp::Ordering::Equal)
            .then((-depth(left)).cmp(&-depth(right)))
            .then(left.cmp(right))
    });
    let mut sources: Vec<StackSource<'a>> = Vec::new();
    for object_id in &rows_order {
        let pr = match graph.pr(object_id) {
            Some(pr) => pr,
            None => continue,
        };
        let order_hours = hours_by_pr.get(*object_id).copied().unwrap_or(0.0);
        let hours = pyr(order_hours, 2);
        sources.push(StackSource {
            pr,
            depth: graph.depth.get(*object_id).copied().unwrap_or(0),
            re_review: hours,
            rebases: rebases_by_pr.get(*object_id).copied().unwrap_or(0),
            hours,
            order_hours,
            affected: hours_by_pr.contains_key(*object_id),
        });
    }
    let mut stacks_detail: Vec<Json> = Vec::new();
    for position in &stack_positions {
        let component = &components[*position];
        let repo = component
            .last()
            .and_then(|object_id| graph.pr(object_id))
            .map(|pr| pr.repo.clone());
        let mut detail = jobject();
        detail
            .set("repo", jopt_str(repo))
            .set(
                "prs",
                Json::Array(
                    component
                        .iter()
                        .filter_map(|object_id| graph.pr(object_id))
                        .map(|pr| Json::from(pr.pr_id))
                        .collect(),
                ),
            )
            .set(
                "depth",
                Json::from(
                    component
                        .iter()
                        .map(|object_id| graph.depth.get(object_id).copied().unwrap_or(0))
                        .max()
                        .unwrap_or(0),
                ),
            );
        stacks_detail.push(detail);
    }
    let edges = graph
        .edges
        .iter()
        .filter(|(_parent, child)| cohort_ids.contains(child))
        .count() as i64;
    let mut out = jobject();
    out.set("available", Json::from(available))
        .set("prs_with_refs", Json::from(graph.refs))
        .set("prs", Json::from(cohort))
        .set("stacks", Json::from(stack_count as i64))
        .set("stacked_prs", Json::from(stacked.len() as i64))
        .set("edges", Json::from(edges))
        .set(
            "ignored_shared_branch_edges",
            Json::from(graph.ignored_shared_branch_edges),
        )
        .set(
            "ignored_temporal_edges",
            Json::from(graph.ignored_temporal_edges),
        )
        .set("depth", depth_block)
        .set("triggers", Json::from(triggers))
        .set("cascaded_rebases", Json::from(rebases))
        .set("re_review_hours", hours)
        .set("unfinished_rounds", Json::from(unfinished))
        .set("unattributed_triggers", Json::from(late.len() as i64))
        .set("critical_path", critical)
        .set("stacks_detail", Json::Array(stacks_detail))
        .set("note", Json::from(note));
    // `pairs` is the assert that the fold priced what it counted; kept alive
    // for a debug build's sanity check rather than a second walk.
    debug_assert_eq!(pairs.len() as i64, rebases);
    (out, sources)
}

fn stack_rows(sources: &[StackSource<'_>]) -> Json {
    let mut rows: Vec<Json> = Vec::new();
    for source in sources {
        let pr = source.pr;
        let repo_short = pr.repo.rsplit('/').next().unwrap_or(&pr.repo);
        let mut row = jobject();
        row.set("kind", jstr("pr"))
            .set("object_id", Json::from(pr.object_id.clone()))
            .set("repo", Json::from(pr.repo.clone()))
            .set("number", Json::from(pr.pr_id))
            .set("id", Json::from(format!("{repo_short}#{}", pr.pr_id)))
            .set(
                "tickets",
                Json::Array(pr.ticket_keys.iter().cloned().map(Json::from).collect()),
            )
            .set(
                "state",
                Json::from(match pr.closed_ts {
                    Some(_) => pr.state.clone(),
                    None => String::from("open"),
                }),
            )
            .set("depth", Json::from(source.depth))
            .set("re_review_hours", Json::from(source.re_review))
            .set("rebases", Json::from(source.rebases))
            .set("hours", Json::from(source.hours))
            .set("affected", Json::from(source.affected));
        rows.push(row);
    }
    Json::Array(rows)
}

pub fn metrics(court: &Court, calendar: Option<&Calendar>, window: (i64, i64)) -> Json {
    let (mut out, sources) = compute(court, calendar, window);
    out.set("rows", stack_rows(&sources));
    out
}

/// The push producer: one PR item per stacked PR, in the block's own
/// (hours, depth, object id) order.
pub fn metrics_streamed(
    court: &Court,
    calendar: Option<&Calendar>,
    window: (i64, i64),
    cap: usize,
) -> (Json, crate::rowpipe::RowSet) {
    let (out, sources) = compute(court, calendar, window);
    let mut rows = crate::rowpipe::RowSet::new(cap);
    let mut fields: Vec<(crate::rowpipe::FieldId, crate::rowpipe::Scalar<'_>)> =
        Vec::with_capacity(4);
    let mut wire: Vec<crate::rowpipe::SortTerm<'_>> = Vec::with_capacity(3);
    for (seq, source) in sources.iter().enumerate() {
        let id = crate::rowpipe::pr_label(source.pr);
        fields.clear();
        fields.push((
            crate::rowpipe::FieldId::Depth,
            crate::rowpipe::Scalar::I64(source.depth),
        ));
        fields.push((
            crate::rowpipe::FieldId::ReReviewHours,
            crate::rowpipe::Scalar::F64(source.re_review),
        ));
        fields.push((
            crate::rowpipe::FieldId::Rebases,
            crate::rowpipe::Scalar::I64(source.rebases),
        ));
        fields.push((
            crate::rowpipe::FieldId::Hours,
            crate::rowpipe::Scalar::F64(source.hours),
        ));
        wire.clear();
        wire.push(crate::rowpipe::SortTerm::F64(-source.order_hours));
        wire.push(crate::rowpipe::SortTerm::I64(-source.depth));
        wire.push(crate::rowpipe::SortTerm::Str(&source.pr.object_id));
        crate::rowpipe::feed_pr_ordered(
            &mut rows,
            source.pr,
            &id,
            source.hours,
            source.re_review,
            source.affected,
            crate::rowpipe::Order::Tuple,
            0.0,
            &wire,
            &fields,
            seq as u64,
        );
    }
    (out, rows)
}
