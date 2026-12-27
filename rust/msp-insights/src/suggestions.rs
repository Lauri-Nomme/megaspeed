//! analysis/rules.py's `templates`: metric values -> concrete rules
//! (threshold + severity + impact), in the Python's order.
//!
//! Every suggestion reads the `metrics` dict the way the Python reads `m["…"]`,
//! so the evidence is the same number the block computed and a rule cannot
//! quote a second derivation.

use std::collections::{BTreeMap, BTreeSet, HashSet};

use crate::delivery::human_hours;
use crate::insights::suggestion;
use crate::json::*;
use crate::metrics::{py_g, pyr};
use crate::model::BUSINESS_HOURS_PER_DAY;
use crate::thresholds::{CARRY_OVER_SHARE_TARGET, MAX_STACK_DEPTH, POINT_CHURN_SHARE_TARGET, REVIEW_ROUND_CAP_TARGET, SEGMENT_SHARE_CRITICAL, SEGMENT_SHARE_TARGET, SENTINEL_TAIL_HOURS, TARGET_CYCLE_HOURS, TARGET_FIRST_REVIEW_HOURS, WAITING_WEEK_HOURS, WORKLOG_LATE_SHARE_TARGET, WORKLOG_RATIO_HIGH, WORKLOG_RATIO_LOW};

/// analysis.rules._count: `1 PR` / `2 PRs`.
fn count(n: i64, noun: &str) -> String {
    format!("{n} {noun}{}", if n == 1 { "" } else { "s" })
}

/// analysis.jira.human_hours over a required number.
fn human(value: f64) -> String {
    human_hours(Some(value))
}

/// Python's `round(x)` printed as an integer.
fn round_int(value: f64) -> i64 {
    pyr(value, 0) as i64
}

fn fnum(value: &Json) -> Option<f64> {
    num(value)
}

fn fin(value: &Json) -> i64 {
    int(value).unwrap_or(0)
}

fn fstr(value: &Json) -> String {
    value.as_str().unwrap_or("").to_string()
}

/// analysis.rules._iso_dt plus `_cohort_in_window`: does a rule's cohort reach
/// into the analysis window?
fn cohort_in_window(cohort_end: &Json, window: Option<(i64, i64)>) -> bool {
    let window = match window {
        Some(window) => window,
        None => return true,
    };
    let text = match window_text(cohort_end) {
        Some(text) => text,
        None => return true,
    };
    text >= window.0
}

fn window_text(value: &Json) -> Option<i64> {
    let text = value.as_str()?;
    chrono::DateTime::parse_from_rfc3339(text)
        .ok()
        .map(|stamp| stamp.timestamp_micros())
}

fn object() -> Json {
    jobject()
}

fn scope_person(person: &str) -> Json {
    let mut scope = jobject();
    scope
        .set("kind", jstr("person"))
        .set("person", Json::from(person.to_string()));
    scope
}

fn scope_sprint(sprint: i64) -> Json {
    let mut scope = jobject();
    scope
        .set("kind", jstr("sprint"))
        .set("sprint", Json::from(sprint));
    scope
}

fn scope_role(role: &str) -> Json {
    let mut scope = jobject();
    scope.set("kind", jstr("role")).set("role", jstr(role));
    scope
}

/// analysis.rules.templates.
pub fn templates(
    m: &Json,
    level: &str,
    round_hours: f64,
    bots: &HashSet<String>,
    window: Option<(i64, i64)>,
    example_keys: &BTreeMap<String, Vec<String>>,
    flow_excess: Option<f64>,
) -> Vec<Json> {
    let mut out: Vec<Json> = Vec::new();

    // 1. time_to_first_review — the strongest single predictor of velocity.
    let tfr = at(m, "time_to_first_review");
    let median = fnum(at(tfr, "median_hours"));
    let p90 = fnum(at(tfr, "p90_hours"));
    let mut fired = false;
    if let Some(median) = median {
        if median > TARGET_FIRST_REVIEW_HOURS {
            fired = true;
            let severity = if median >= 3.0 * TARGET_FIRST_REVIEW_HOURS {
                "critical"
            } else {
                "warning"
            };
            let mut evidence = object();
            evidence
                .set("median_hours", Json::from(median))
                .set("p90_hours", at(tfr, "p90_hours").clone())
                .set("target_hours", Json::from(TARGET_FIRST_REVIEW_HOURS))
                .set("prs", at(tfr, "n").clone())
                .set("over_target", at(tfr, "over_target").clone())
                .set("no_review_yet", at(tfr, "missing").clone());
            out.push(suggestion(
                "review-sla",
                "time_to_first_review",
                format!(
                    "Time to first review is {} (target < 24 h)",
                    human(median)
                ),
                evidence,
                String::from(
                    "Adopt a review SLA: every PR gets a first human review remark within \
                     24 h. Triage the review queue each morning so nothing waits a full \
                     day for a first look.",
                ),
                severity,
                (median - TARGET_FIRST_REVIEW_HOURS) * fin(at(tfr, "n")) as f64,
                fin(at(tfr, "n")),
                None,
            ));
        }
    }
    if !fired {
        if let Some(p90) = p90 {
            if p90 > 2.0 * TARGET_FIRST_REVIEW_HOURS {
                let mut evidence = object();
                evidence
                    .set("median_hours", at(tfr, "median_hours").clone())
                    .set("p90_hours", Json::from(p90))
                    .set("target_hours", Json::from(TARGET_FIRST_REVIEW_HOURS))
                    .set("prs", at(tfr, "n").clone())
                    .set("over_target", at(tfr, "over_target").clone());
                out.push(suggestion(
                    "review-tail",
                    "time_to_first_review",
                    format!(
                        "The median first review meets 24 h, but the slowest 10% wait {}",
                        human(p90)
                    ),
                    evidence,
                    String::from(
                        "Triage the stragglers: the median is healthy, so a daily pass \
                         over PRs older than a day removes the long tail without \
                         changing the process.",
                    ),
                    "info",
                    (p90 - TARGET_FIRST_REVIEW_HOURS)
                        * fin(at(tfr, "over_target")) as f64
                        * 0.5,
                    fin(at(tfr, "n")),
                    None,
                ));
            }
        }
    }

    // 2. cycle_time / time_to_merge.
    let cyc = at(m, "cycle_time");
    if let Some(median) = fnum(at(cyc, "median_hours")) {
        if median > TARGET_CYCLE_HOURS {
            let severity = if median >= WAITING_WEEK_HOURS {
                "critical"
            } else {
                "warning"
            };
            let censored = at(cyc, "censored");
            let mut evidence = object();
            evidence
                .set("median_hours", Json::from(median))
                .set("p90_hours", at(cyc, "p90_hours").clone())
                .set("target_hours", Json::from(TARGET_CYCLE_HOURS))
                .set("merged_prs", at(cyc, "n").clone())
                .set("over_target", at(cyc, "over_target").clone())
                .set("cohort_prs", at(cyc, "cohort").clone())
                .set("open_censored_prs", at(censored, "open").clone())
                .set(
                    "open_censored_over_target",
                    at(censored, "open_over_target").clone(),
                )
                .set(
                    "censoring",
                    jstr(
                        "merged-only; open PRs are right-censored — metrics.survival is \
                         the Kaplan–Meier estimate over the full cohort",
                    ),
                )
                .set(
                    "survival_median_hours",
                    at(cyc, "survival_median_hours").clone(),
                );
            out.push(suggestion(
                "cycle-time",
                "cycle_time",
                format!(
                    "Cycle time is {} median (target < {})",
                    human(median),
                    human(TARGET_CYCLE_HOURS)
                ),
                evidence,
                String::from(
                    "Cap work in progress and split large PRs: a PR that opens and merges \
                     inside 72 h stops review and rebase waits from compounding.",
                ),
                severity,
                (median - TARGET_CYCLE_HOURS) * fin(at(cyc, "n")) as f64,
                fin(at(cyc, "n")),
                None,
            ));
        }
    }

    // 2b. flow_efficiency — the waiting-time decomposition's headline (prd/05).
    let fe = at(m, "flow_efficiency");
    let process_efficiency = fnum(at(fe, "aggregate_efficiency"));
    if flag(at(fe, "available")) {
        if let Some(process_efficiency) = process_efficiency {
            if process_efficiency < 0.25 {
                let percent = round_int(process_efficiency * 100.0);
                let waiting_percent = 100 - percent;
                let severity = if process_efficiency < 0.10 {
                    "critical"
                } else {
                    "warning"
                };
                // The largest bucket, ties broken by the bucket's name.
                let mut bucket = String::new();
                if let Some(map) = at(fe, "waiting_breakdown").as_object() {
                    let mut best = f64::NEG_INFINITY;
                    for (name, entry) in map {
                        let value = num_or(at(entry, "hours"), 0.0);
                        if value > best || (value == best && *name > bucket) {
                            best = value;
                            bucket = name.clone();
                        }
                    }
                }
                let bucket_label = match bucket.as_str() {
                    "review" => String::from("the review queue"),
                    "ci" => String::from("CI"),
                    "waiting" => String::from("an idle author"),
                    "unobserved" => String::from("the unobserved tail"),
                    "closed" => String::from("the close tail"),
                    other => other.to_string(),
                };
                let bucket_entry = at(at(fe, "waiting_breakdown"), &bucket);
                // The body path supplies the excess from the fold: the push
                // pipeline has already taken the per-PR rows out of this block,
                // so summing `prs` here would price an empty list (a `--block
                // templates` dump still carries them, hence the fallback).
                let excess = match flow_excess {
                    Some(value) => value,
                    None => crate::metrics::py_sum(
                        list(at(fe, "prs"))
                            .iter()
                            .filter(|row| num_or(at(row, "elapsed_hours"), 0.0) > 0.0)
                            .map(|row| {
                                (num_or(at(row, "waiting_hours"), 0.0)
                                    - num_or(at(row, "elapsed_hours"), 0.0) * (1.0 - 0.25))
                                .max(0.0)
                            }),
                    ),
                };
                let median_percent = round_int(num_or(at(fe, "median_efficiency"), 0.0) * 100.0);
                let gap = if fnum(at(fe, "median_efficiency"))
                    .map(|value| value >= 0.25)
                    .unwrap_or(false)
                {
                    format!(
                        " The median PR is at {median_percent}%, so the gap to the \
                         process number is the long PRs: split or close those first."
                    )
                } else {
                    String::new()
                };
                let mut evidence = object();
                evidence
                    .set("aggregate_efficiency", Json::from(process_efficiency))
                    .set("median_efficiency", at(fe, "median_efficiency").clone())
                    .set(
                        "waiting_share",
                        Json::from(pyr(1.0 - process_efficiency, 2)),
                    )
                    .set(
                        "median_elapsed_hours",
                        at(fe, "median_elapsed_hours").clone(),
                    )
                    .set(
                        "median_waiting_hours",
                        at(fe, "median_waiting_hours").clone(),
                    )
                    .set("largest_waiting_bucket", Json::from(bucket_label.clone()))
                    .set(
                        "largest_waiting_share",
                        at(bucket_entry, "share").clone(),
                    )
                    .set("prs", at(fe, "n").clone())
                    .set("target_efficiency", Json::from(0.25))
                    .set("touch_hours_per_touch", Json::from(0.5));
                out.push(suggestion(
                    "flow-efficiency",
                    "flow_efficiency",
                    format!(
                        "Flow efficiency is {percent}% — the process spends \
                         {waiting_percent}% of cycle time waiting"
                    ),
                    evidence,
                    format!(
                        "Only {percent}% of a PR's life is hands-on time and \
                         {waiting_percent}% is queue, mostly {bucket_label}. Shrink the \
                         queue rather than speeding up the work: a first-response SLA, \
                         smaller PRs, and a daily review block move flow efficiency more \
                         than asking people to type faster.{gap}"
                    ),
                    severity,
                    excess,
                    fin(at(fe, "n")),
                    None,
                ));
            }
        }
    }

    // 2c. survival / time-to-merge — the censoring-aware estimate.
    let sv = at(m, "survival");
    let censored = at(sv, "censored");
    if let Some(median) = fnum(at(sv, "median_hours")) {
        if median > TARGET_CYCLE_HOURS {
            let severity = if median >= WAITING_WEEK_HOURS {
                "critical"
            } else {
                "warning"
            };
            let quantiles = at(sv, "quantiles");
            let mut evidence = object();
            evidence
                .set("survival_median_hours", Json::from(median))
                .set(
                    "merged_only_median_hours",
                    at(sv, "merged_only_median_hours").clone(),
                )
                .set("open_censored_prs", at(censored, "open").clone())
                .set(
                    "declined_censored_prs",
                    at(censored, "declined").clone(),
                )
                .set("cohort_prs", at(sv, "cohort").clone())
                .set("merged_prs", at(sv, "events").clone())
                .set("p25_hours", at(quantiles, "p25").clone())
                .set("p75_hours", at(quantiles, "p75").clone())
                .set("target_hours", Json::from(TARGET_CYCLE_HOURS))
                .set("estimator", at(sv, "estimator").clone());
            out.push(suggestion(
                "time-to-merge",
                "survival",
                format!(
                    "Time to merge is {} median with open and declined PRs censored in \
                     (target < {})",
                    human(median),
                    human(TARGET_CYCLE_HOURS)
                ),
                evidence,
                String::from(
                    "Plan against the survival estimate, not the merged-only median: the \
                     PRs that linger are exactly the ones a merged-only number cannot \
                     see. Close, split, or decline the ones that sit open, and treat \
                     'still open after 3 days' as a queue rather than as work in progress.",
                ),
                severity,
                (median - TARGET_CYCLE_HOURS) * fin(at(sv, "n")) as f64,
                fin(at(sv, "n")),
                None,
            ));
        }
    }

    // 2d. cycle-time-censoring — a merged-only median that hides the open tail.
    let open_over_target = fin(at(censored, "open_over_target"));
    let merged_only = fnum(at(sv, "merged_only_median_hours"));
    if open_over_target > 0 {
        if let Some(merged_only) = merged_only {
            if merged_only <= TARGET_CYCLE_HOURS {
                let oldest = fnum(at(censored, "oldest_open_age_hours"));
                let severity = if oldest
                    .map(|value| value >= 3.0 * TARGET_CYCLE_HOURS)
                    .unwrap_or(false)
                {
                    "critical"
                } else {
                    "warning"
                };
                let mut evidence = object();
                evidence
                    .set("merged_only_median_hours", Json::from(merged_only))
                    .set("survival_median_hours", at(sv, "median_hours").clone())
                    .set("open_censored_prs", at(censored, "open").clone())
                    .set("open_over_target", Json::from(open_over_target))
                    .set("oldest_open_age_hours", jopt_float(oldest))
                    .set("cohort_prs", at(sv, "cohort").clone())
                    .set("target_hours", Json::from(TARGET_CYCLE_HOURS))
                    .set("estimator", at(sv, "estimator").clone());
                out.push(suggestion(
                    "cycle-time-censoring",
                    "survival",
                    format!(
                        "The merged-only median ({}) meets {}, but {} already waited \
                         past it",
                        human(merged_only),
                        human(TARGET_CYCLE_HOURS),
                        count(open_over_target, "open PR")
                    ),
                    evidence,
                    String::from(
                        "Do not read the merged-only median as the team's cycle time: a \
                         PR that has not merged cannot enter it, so the items that linger \
                         are invisible. Close, split, or decline the open PRs past the \
                         target — an open PR is a wait with no end yet — and track \
                         time-to-merge with the survival estimate.",
                    ),
                    severity,
                    num_or(at(censored, "open_excess_hours"), 0.0),
                    fin(at(censored, "open")).max(1),
                    None,
                ));
            }
        }
    }

    // 3. reviewer_responsiveness — pseudonyms only, team or person granularity.
    let resp = at(m, "reviewer_responsiveness");
    if level == "person" {
        for person in list(at(resp, "people")) {
            if !flag(at(person, "flagged")) {
                continue;
            }
            let name = fstr(at(person, "person"));
            if bots.contains(&name) {
                continue;
            }
            let review_median = num_or(at(person, "review_median_hours"), 0.0);
            let author_median = num_or(at(person, "author_median_hours"), 0.0);
            let severity = if review_median >= 3.0 * TARGET_FIRST_REVIEW_HOURS {
                "critical"
            } else {
                "warning"
            };
            let review_n = fin(at(person, "review_n"));
            let mut evidence = object();
            evidence
                .set("person", Json::from(name.clone()))
                .set("review_median_hours", Json::from(review_median))
                .set("review_intervals", Json::from(review_n))
                .set("author_median_hours", Json::from(author_median))
                .set("author_intervals", at(person, "author_n").clone())
                .set("target_hours", Json::from(TARGET_FIRST_REVIEW_HOURS));
            out.push(suggestion(
                &format!("reviewer-{name}"),
                "reviewer_responsiveness",
                format!(
                    "Review waits on {name} run {} vs {} on their own PRs",
                    human(review_median),
                    human(author_median)
                ),
                evidence,
                format!(
                    "Give {name} a review block before new work: their own PRs cycle in \
                     {}, while items wait {} for their first look. Review before \
                     starting, not after finishing.",
                    human(author_median),
                    human(review_median)
                ),
                severity,
                (review_median - TARGET_FIRST_REVIEW_HOURS) * review_n as f64,
                review_n,
                Some(scope_person(&name)),
            ));
        }
    } else {
        let flagged: Vec<&Json> = list(at(resp, "people"))
            .iter()
            .filter(|person| {
                flag(at(person, "flagged"))
                    && !bots.contains(fstr(at(person, "person")).as_str())
            })
            .collect();
        if flagged.len() >= 2 && fin(at(resp, "review_n")) != 0 {
            // max(flagged, key=(review_median_hours, person))
            let mut worst = flagged[0];
            for person in &flagged {
                let key = |row: &Json| {
                    (
                        num_or(at(row, "review_median_hours"), 0.0),
                        fstr(at(row, "person")),
                    )
                };
                if key(person) > key(worst) {
                    worst = person;
                }
            }
            let mut fastest: Option<&Json> = None;
            for person in list(at(resp, "people")) {
                if fnum(at(person, "review_median_hours")).is_none() {
                    continue;
                }
                if bots.contains(fstr(at(person, "person")).as_str()) {
                    continue;
                }
                let key = |row: &Json| {
                    (
                        num_or(at(row, "review_median_hours"), 0.0),
                        fstr(at(row, "person")),
                    )
                };
                fastest = Some(match fastest {
                    Some(current) if key(current) <= key(person) => current,
                    _ => person,
                });
            }
            let excess = crate::metrics::py_sum(flagged.iter().map(|person| {
                (num_or(at(person, "review_median_hours"), 0.0)
                    - TARGET_FIRST_REVIEW_HOURS)
                    * fin(at(person, "review_n")) as f64
            }));
            let mut evidence = object();
            evidence
                .set("flagged_reviewers", Json::from(flagged.len() as i64))
                .set("reviewers", at(resp, "reviewers").clone())
                .set(
                    "worst_median_hours",
                    at(worst, "review_median_hours").clone(),
                )
                .set(
                    "fastest_median_hours",
                    match fastest {
                        Some(fastest) => at(fastest, "review_median_hours").clone(),
                        None => Json::Null,
                    },
                )
                .set("spread_hours", at(resp, "spread_hours").clone())
                .set("review_intervals", at(resp, "review_n").clone())
                .set("target_hours", Json::from(TARGET_FIRST_REVIEW_HOURS));
            out.push(suggestion(
                "reviewer-spread",
                "reviewer_responsiveness",
                format!(
                    "{} reviewers hold review waits above 24 h (worst {})",
                    flagged.len(),
                    human(num_or(at(worst, "review_median_hours"), 0.0))
                ),
                evidence,
                String::from(
                    "Balance the reviewer roster and give the slowest queues a daily \
                     review block: review latency is concentrated in a few people, so \
                     rotating the roster moves it more than asking everyone to review \
                     faster.",
                ),
                "warning",
                excess,
                fin(at(resp, "review_n")),
                None,
            ));
        }
    }

    // 4. rework_loops — the review-round cap (prd/43 §1).
    let rw = at(m, "rework_loops");
    let correlation = fnum(at(rw, "rounds_cycle_correlation"));
    let correlation_n = fin(at(rw, "rounds_cycle_n"));
    let lever = correlation
        .map(|value| value >= 0.4 && correlation_n >= 5)
        .unwrap_or(false);
    if fin(at(rw, "excess_rounds")) > 0 || lever {
        let slope = fnum(at(rw, "rounds_cycle_slope_hours"));
        let measured_slope = slope.filter(|value| {
            *value > 0.0 && correlation.map(|r| r >= 0.3).unwrap_or(false)
        });
        let hours_per_round = measured_slope.unwrap_or(round_hours);
        let title = match correlation {
            Some(correlation) if correlation_n >= 5 => format!(
                "Review rounds track cycle time (r = {correlation:.2}) — cap them at \
                 {REVIEW_ROUND_CAP_TARGET}"
            ),
            _ => format!(
                "Review loops run to {} rounds at p90 (target {REVIEW_ROUND_CAP_TARGET} \
                 max)",
                round_int(num_or(at(rw, "p90_rounds"), 0.0))
            ),
        };
        let evidence_text = match correlation {
            Some(correlation) if correlation_n >= 3 => format!(
                " Each extra round adds ≈{} of cycle in this store (r = {correlation:.2} \
                 over {correlation_n} merged PRs). That is a correlation, not a proven \
                 cause — rounds and cycle co-vary by construction, so treat the cap as \
                 the lever the data supports rather than a measured one.",
                human(hours_per_round)
            ),
            _ => String::new(),
        };
        let mut evidence = object();
        evidence
            .set("prs", at(rw, "n").clone())
            .set("median_rounds_merged", at(rw, "median_rounds_merged").clone())
            .set("median_rounds_all", at(rw, "median_rounds_all").clone())
            .set("p90_rounds", at(rw, "p90_rounds").clone())
            .set("prs_over_target", at(rw, "prs_over_target").clone())
            .set("excess_rounds", at(rw, "excess_rounds").clone())
            .set("round_cap", Json::from(REVIEW_ROUND_CAP_TARGET))
            .set(
                "hours_per_extra_round",
                if correlation.is_some() {
                    Json::from(hours_per_round)
                } else {
                    Json::Null
                },
            )
            .set(
                "rounds_cycle_correlation",
                at(rw, "rounds_cycle_correlation").clone(),
            )
            .set("rounds_cycle_n", Json::from(correlation_n))
            .set("relationship", jstr("correlation"));
        out.push(suggestion(
            "round-cap",
            "rework_loops",
            title,
            evidence,
            format!(
                "Cap review rounds at {REVIEW_ROUND_CAP_TARGET}: if a PR needs one more \
                 round, the owner and reviewer agree the remaining blockers in one pass \
                 instead of another comment round.{evidence_text}"
            ),
            "warning",
            fin(at(rw, "excess_rounds")) as f64 * hours_per_round,
            fin(at(rw, "n")),
            None,
        ));
    }

    // 5. rebase_waste.
    let rb = at(m, "rebase_waste");
    let lost = fin(at(rb, "lost_on_pure_rebase"));
    if lost > 0 {
        let share = num_or(at(rb, "share_pure_rebase"), 0.0);
        let severity = if lost >= 5 || share >= 0.5 {
            "critical"
        } else {
            "warning"
        };
        let mut evidence = object();
        evidence
            .set("approvals_lost", Json::from(lost))
            .set("unapprovals", at(rb, "n").clone())
            .set("share_of_unapprovals", Json::from(share))
            .set(
                "rebase_conflict_lost",
                at(rb, "lost_on_rebase_conflict").clone(),
            )
            .set("prs_affected", at(rb, "prs_affected").clone())
            .set("hours_per_round", Json::from(round_hours));
        out.push(suggestion(
            "rebase-waste",
            "rebase_waste",
            format!(
                "{lost} approval{} lost on pure rebases",
                if lost != 1 { "s" } else { "" }
            ),
            evidence,
            String::from(
                "Don't rebase approved PRs unless the target moved in a conflicting \
                 file; tie auto-unapprove to a content change (patch-id), not to any \
                 push.",
            ),
            severity,
            lost as f64 * round_hours,
            fin(at(rb, "prs")),
            None,
        ));
    }

    // 5b. stacked_cascade (prd/22) — the rebase cost a stack walks up.
    let sc = at(m, "stacked_cascade");
    if flag(at(sc, "available")) && num_or(at(sc, "re_review_hours"), 0.0) > 0.0 {
        let rebases = fin(at(sc, "cascaded_rebases"));
        let sc_hours = num_or(at(sc, "re_review_hours"), 0.0);
        let severity = if sc_hours >= 3.0 * round_hours {
            "critical"
        } else if sc_hours >= round_hours {
            "warning"
        } else {
            "info"
        };
        let critical = at(sc, "critical_path");
        let deepest = fin(at(at(sc, "depth"), "max"));
        let stacked_prs = fin(at(sc, "stacked_prs"));
        let triggers = fin(at(sc, "triggers"));
        let mut evidence = object();
        evidence
            .set("stacked_prs", Json::from(stacked_prs))
            .set("stacks", at(sc, "stacks").clone())
            .set("triggers", Json::from(triggers))
            .set("rebases", Json::from(rebases))
            .set("re_review_hours", Json::from(sc_hours))
            .set("depth_median", at(at(sc, "depth"), "median").clone())
            .set("depth_max", Json::from(deepest))
            .set("critical_path_hours", at(critical, "hours").clone())
            .set("unfinished_rounds", at(sc, "unfinished_rounds").clone())
            .set("hours_per_round", Json::from(round_hours));
        out.push(suggestion(
            "stacked-cascade",
            "stacked_cascade",
            format!(
                "{}; a lower-PR update triggered {} and {} of re-review up-stack",
                count(stacked_prs, "stacked PR"),
                count(rebases, "rebase"),
                human(sc_hours)
            ),
            evidence,
            format!(
                "Merge stacks bottom-up: land the bottom PR first and retarget or rebase \
                 the ones above it in the same pass, and cap stack depth at \
                 {MAX_STACK_DEPTH}. Every update to a lower PR reopens review on \
                 everything above it, so a tall stack turns one merge into a chain of \
                 rebases and re-reviews."
            ),
            severity,
            sc_hours,
            if stacked_prs != 0 { stacked_prs } else { triggers },
            None,
        ));
    }

    // 6. comment_tax.
    let ct = at(m, "comment_tax");
    if flag(at(ct, "available")) && fin(at(ct, "wasted")) >= 3 {
        let share = num_or(at(ct, "wasted_share"), 0.0);
        if share >= 0.1 {
            let wasted = fin(at(ct, "wasted"));
            let severity = if wasted >= 5 && share >= 0.3 {
                "critical"
            } else {
                "warning"
            };
            // max(by_type.items(), key=(wasted, type name))
            let mut top_type = String::new();
            let mut top = (i64::MIN, String::new());
            if let Some(map) = at(ct, "by_type").as_object() {
                for (name, entry) in map {
                    let wasted = fin(at(entry, "wasted"));
                    if (wasted, name.clone()) > top {
                        top = (wasted, name.clone());
                        top_type = name.clone();
                    }
                }
            }
            let mut evidence = object();
            evidence
                .set("threads", at(ct, "classified").clone())
                .set("wasted", Json::from(wasted))
                .set("share", Json::from(share))
                .set("rejected", at(ct, "rejected").clone())
                .set("walked_back", at(ct, "walked_back").clone())
                .set("top_type", Json::from(top_type))
                .set("hours_per_round", Json::from(round_hours));
            out.push(suggestion(
                "comment-tax",
                "comment_tax",
                format!(
                    "{}% of review threads were rejected or walked back",
                    round_int(share * 100.0)
                ),
                evidence,
                String::from(
                    "Move nits and out-of-scope comments to the ticket and settle \
                     questions in refinement: a rejected or walked-back thread costs a \
                     full review round for no change.",
                ),
                severity,
                wasted as f64 * round_hours,
                fin(at(ct, "classified")),
                None,
            ));
        }
    }

    // 7. conformance.
    let cf = at(m, "conformance");
    let unapproved = fin(at(cf, "merged_without_approval"));
    if unapproved > 0 {
        let mut evidence = object();
        evidence
            .set("merged", at(cf, "merged").clone())
            .set("merged_without_approval", Json::from(unapproved))
            .set("prs", at(cf, "n").clone())
            .set("hours_per_round", Json::from(round_hours));
        out.push(suggestion(
            "conformance-unapproved",
            "conformance",
            format!("{} merged with no approval", count(unapproved, "PR")),
            evidence,
            String::from(
                "Enforce the +1 rule in branch permissions: no merge without an \
                 approving review, hotfixes included. A follow-up review is fine; a \
                 missing one is not.",
            ),
            "critical",
            unapproved as f64 * round_hours,
            fin(at(cf, "merged")).max(1),
            None,
        ));
    }
    let over_rounds = fin(at(cf, "prs_over_max_rounds"));
    if over_rounds > 0 {
        let max_rounds = fin(at(cf, "max_rounds"));
        let mut evidence = object();
        evidence
            .set("prs", at(cf, "n").clone())
            .set("prs_over_max_rounds", Json::from(over_rounds))
            .set("max_rounds", Json::from(max_rounds))
            .set("excess_rounds", at(cf, "excess_rounds").clone())
            .set("hours_per_round", Json::from(round_hours));
        out.push(suggestion(
            "conformance-rounds",
            "conformance",
            format!(
                "{} ran past {max_rounds} review rounds",
                count(over_rounds, "PR")
            ),
            evidence,
            format!(
                "Escalate after {max_rounds} rounds: the owner and reviewer agree the \
                 remaining blockers in one pass instead of another comment round."
            ),
            "warning",
            fin(at(cf, "excess_rounds")) as f64 * round_hours,
            fin(at(cf, "n")),
            None,
        ));
    }

    // 7b. stale_prs — zombie PRs.
    let sp = at(m, "stale_prs");
    let stale = fin(at(sp, "stale_prs"));
    if stale > 0 && cohort_in_window(at(sp, "cohort_end"), window) {
        let oldest = num_or(at(sp, "oldest_age_hours"), 0.0);
        let ticket_done_open = fin(at(sp, "ticket_done_open"));
        let limit_hours = num_or(at(sp, "limit_hours"), 40.0);
        let severity = if ticket_done_open > 0 || oldest >= 2.0 * limit_hours {
            "critical"
        } else {
            "warning"
        };
        let mut reasons: Vec<String> = Vec::new();
        let over_age = fin(at(sp, "over_age"));
        if over_age != 0 {
            reasons.push(format!(
                "{over_age} open past {}",
                human(num_or(at(sp, "limit_days"), 0.0) * BUSINESS_HOURS_PER_DAY)
            ));
        }
        if ticket_done_open != 0 {
            reasons.push(format!("{ticket_done_open} with the ticket already Done"));
        }
        let examples = match example_keys.get("stale_prs") {
            Some(values) => values.join(", "),
            None => list(at(sp, "rows"))
                .iter()
                .filter(|row| flag(at(row, "affected")))
                .map(|row| {
                    let tickets = list(at(row, "tickets"));
                    match tickets.last() {
                        Some(ticket) => format!(
                            "{} {}",
                            ticket.as_str().unwrap_or(""),
                            fstr(at(row, "id"))
                        ),
                        None => fstr(at(row, "id")),
                    }
                })
                .collect::<Vec<String>>()
                .join(", "),
        };
        let mut evidence = object();
        evidence
            .set("stale_prs", Json::from(stale))
            .set("open_prs", at(sp, "open_prs").clone())
            .set("over_age", Json::from(over_age))
            .set("ticket_done_open", Json::from(ticket_done_open))
            .set("limit_days", at(sp, "limit_days").clone())
            .set("limit_hours", at(sp, "limit_hours").clone())
            .set("threshold_source", at(sp, "threshold_source").clone())
            .set("oldest_age_hours", Json::from(oldest))
            .set("recoverable_hours", at(sp, "hours").clone())
            .set("live_state", Json::from(true))
            .set("examples", Json::from(examples));
        out.push(suggestion(
            "stale-prs",
            "stale_prs",
            format!("{} — {}", count(stale, "stale PR"), reasons.join(" and ")),
            evidence,
            String::from(
                "Close, land, or decline stale PRs in the weekly review: a PR open \
                 longer than a working week is a wait with no end, and one whose ticket \
                 is already Done is finished work the team cannot deliver or count. Both \
                 cost cycle time every day they stay open.",
            ),
            severity,
            num_or(at(sp, "hours"), 0.0),
            stale.max(1),
            None,
        ));
    }

    // 8. sentinel_queue — only when role data exists.
    let sq = at(m, "sentinel_queue");
    if flag(at(sq, "available")) {
        if let Some(median) = fnum(at(sq, "median_hours")) {
            if median > TARGET_FIRST_REVIEW_HOURS {
                let severity = if median >= 3.0 * TARGET_FIRST_REVIEW_HOURS {
                    "critical"
                } else {
                    "warning"
                };
                let n = fin(at(sq, "n"));
                let mut evidence = object();
                evidence
                    .set("sentinels", Json::from(list(at(sq, "sentinels")).len() as i64))
                    .set("waits", Json::from(n))
                    .set("median_hours", Json::from(median))
                    .set("p90_hours", at(sq, "p90_hours").clone())
                    .set("target_hours", Json::from(TARGET_FIRST_REVIEW_HOURS))
                    .set("clock", jstr("last peer answer → first response"))
                    .set("never_open", at(sq, "never").clone());
                out.push(suggestion(
                    "sentinel-queue",
                    "sentinel_queue",
                    format!(
                        "The mandatory-approval queue waits {} median",
                        human(median)
                    ),
                    evidence,
                    String::from(
                        "Rotate or add sentinels: the mandatory approval is the longest \
                         single wait, so one more sentinel shortens the tail of every PR \
                         that needs one.",
                    ),
                    severity,
                    (median - TARGET_FIRST_REVIEW_HOURS) * n as f64,
                    n,
                    None,
                ));
            }
        }
    }

    // 8b. sentinel_tail — the items waiting *only* on the sentinel.
    let st = at(m, "sentinel_tail");
    let tail_items = fin(at(st, "tail_items"));
    if flag(at(st, "available"))
        && tail_items > 0
        && cohort_in_window(at(st, "cohort_end"), window)
    {
        let longest = num_or(at(st, "longest_hours"), 0.0);
        let threshold_hours = num_or(at(st, "threshold_hours"), SENTINEL_TAIL_HOURS);
        let severity = if longest >= 3.0 * threshold_hours {
            "critical"
        } else {
            "warning"
        };
        let names = list(at(st, "sentinels"))
            .iter()
            .filter_map(|name| name.as_str().map(|text| text.to_string()))
            .collect::<Vec<String>>()
            .join(", ");
        let examples = list(at(st, "rows"))
            .iter()
            .filter(|row| flag(at(row, "affected")))
            .map(|row| {
                let tickets = list(at(row, "tickets"));
                match tickets.last() {
                    Some(ticket) => format!(
                        "{} {}",
                        ticket.as_str().unwrap_or(""),
                        fstr(at(row, "id"))
                    ),
                    None => fstr(at(row, "id")),
                }
            })
            .collect::<Vec<String>>()
            .join(", ");
        let mut evidence = object();
        evidence
            .set("sentinels", Json::from(list(at(st, "sentinels")).len() as i64))
            .set("tail_items", Json::from(tail_items))
            .set("open_items_waiting_on_a_sentinel", at(st, "n").clone())
            .set("hours", at(st, "hours").clone())
            .set("excess_hours", at(st, "excess_hours").clone())
            .set("median_hours", at(st, "median_hours").clone())
            .set("longest_hours", Json::from(longest))
            .set("threshold_hours", Json::from(threshold_hours))
            .set("threshold_source", at(st, "threshold_source").clone())
            .set("person", Json::from(names.clone()))
            .set(
                "clock",
                jstr("current wait on the sentinel, not their response time"),
            )
            .set("live_state", Json::from(true))
            .set("examples", Json::from(examples));
        out.push(suggestion(
            "sentinel-tail",
            "sentinel_tail",
            format!(
                "{} waiting only on {names} for up to {} (threshold {})",
                count(tail_items, "item"),
                human(longest),
                human(threshold_hours)
            ),
            evidence,
            String::from(
                "Add a second sentinel or a rotation: these items have no other holder, \
                 so nobody else can move them. A mandatory approval that sits on one \
                 person past a day of work is capacity, not latency — another approver \
                 shortens every one of them at once.",
            ),
            severity,
            num_or(at(st, "excess_hours"), 0.0),
            tail_items,
            Some(scope_role("sentinel")),
        ));
    }

    // 9. pr_size — commits (+ diff size when captured) vs review latency.
    let ps = at(m, "pr_size");
    let large_prs = fin(at(ps, "large_prs"));
    let small_prs = fin(at(ps, "small_prs"));
    if large_prs >= 2 && small_prs >= 2 {
        let large_latency = fnum(at(ps, "large_median_first_review_hours"));
        let small_latency = fnum(at(ps, "small_median_first_review_hours"));
        if let (Some(large_latency), Some(small_latency)) = (large_latency, small_latency) {
            if large_latency > small_latency {
                let impact = (large_latency - small_latency) * large_prs as f64;
                if impact > 0.0 {
                    let pending = flag(at(at(ps, "diff_size"), "pending"));
                    let commits_cap = fin(at(ps, "commits_cap"));
                    let lines_cap = fin(at(ps, "lines_cap"));
                    let cap = if pending {
                        format!(
                            "{commits_cap} commit{}",
                            if commits_cap != 1 { "s" } else { "" }
                        )
                    } else {
                        format!(
                            "{lines_cap} changed lines or {commits_cap} commit{}",
                            if commits_cap != 1 { "s" } else { "" }
                        )
                    };
                    let title = format!(
                        "PRs over {cap} get first reviews in {} vs {} for smaller ones",
                        human(large_latency),
                        human(small_latency)
                    );
                    let severity = if small_latency > 0.0
                        && large_latency >= 3.0 * small_latency
                        && large_prs >= 3
                    {
                        "critical"
                    } else {
                        "warning"
                    };
                    let advice = format!(
                        "Adopt a PR size cap: split work so a PR stays under \
                         {commits_cap} commit{}{}. Large PRs wait longer for a first \
                         review; a smaller diff is easier to pick up and finish.{}",
                        if commits_cap != 1 { "s" } else { "" },
                        if pending {
                            String::new()
                        } else {
                            format!(" and {lines_cap} changed lines")
                        },
                        if pending {
                            " Diff size is not captured yet, so the cap is on commits \
                             for now."
                        } else {
                            ""
                        }
                    );
                    let mut evidence = object();
                    evidence
                        .set("commits_cap", Json::from(commits_cap))
                        .set("lines_cap", Json::from(lines_cap))
                        .set("large_prs", Json::from(large_prs))
                        .set("small_prs", Json::from(small_prs))
                        .set(
                            "large_median_first_review_hours",
                            Json::from(large_latency),
                        )
                        .set(
                            "small_median_first_review_hours",
                            Json::from(small_latency),
                        )
                        .set(
                            "large_median_rounds",
                            at(ps, "large_median_rounds").clone(),
                        )
                        .set(
                            "small_median_rounds",
                            at(ps, "small_median_rounds").clone(),
                        )
                        .set("median_commits", at(at(ps, "commits"), "median").clone())
                        .set("p90_commits", at(at(ps, "commits"), "p90").clone())
                        .set("diff_size_pending", Json::from(pending))
                        .set("hours_per_round", Json::from(round_hours));
                    out.push(suggestion(
                        "pr-size",
                        "pr_size",
                        title,
                        evidence,
                        advice,
                        severity,
                        impact,
                        large_prs,
                        None,
                    ));
                }
            }
        }
    }

    // 10. vacation_blocking.
    let vb = at(m, "vacation_blocking");
    if flag(at(vb, "available")) && fin(at(vb, "blocked_items")) > 0 {
        if level == "person" {
            for vacation in list(at(vb, "vacations")) {
                let blocked_items = fin(at(vacation, "blocked_items"));
                if blocked_items <= 0 {
                    continue;
                }
                let person = fstr(at(vacation, "person"));
                if bots.contains(&person) {
                    continue;
                }
                let blocked_hours = num_or(at(vacation, "blocked_hours"), 0.0);
                let severity = if blocked_hours >= 40.0 || blocked_items >= 5 {
                    "critical"
                } else {
                    "warning"
                };
                let id = format!(
                    "vacation-{person}-{}",
                    fstr(at(vacation, "start"))
                );
                let start = fstr(at(vacation, "start"));
                let end = fstr(at(vacation, "end"));
                let mut evidence = object();
                evidence
                    .set("person", Json::from(person.clone()))
                    .set("start", Json::from(start.clone()))
                    .set("end", Json::from(end.clone()))
                    .set("business_days", at(vacation, "business_days").clone())
                    .set("items", at(vacation, "items").clone())
                    .set("blocked_items", Json::from(blocked_items))
                    .set("blocked_hours", Json::from(blocked_hours))
                    .set("delegated_items", at(vacation, "delegated_items").clone());
                out.push(suggestion(
                    &id,
                    "vacation_blocking",
                    format!(
                        "{person} on vacation {start} → {end}: {blocked_items} item{} \
                         waited {} with no delegation",
                        if blocked_items != 1 { "s" } else { "" },
                        human(blocked_hours)
                    ),
                    evidence,
                    format!(
                        "Name a delegate before {person} goes away: hand open review \
                         requests to a backup reviewer on the last working day, and add \
                         the backup to the PR's reviewers so the ball moves while they \
                         are on vacation."
                    ),
                    severity,
                    blocked_hours,
                    fin(at(vacation, "items")),
                    Some(scope_person(&person)),
                ));
            }
        } else {
            let mut worst: Option<&Json> = None;
            for vacation in list(at(vb, "vacations")) {
                if fin(at(vacation, "blocked_items")) <= 0 {
                    continue;
                }
                let key = |row: &Json| {
                    (
                        num_or(at(row, "blocked_hours"), 0.0),
                        fstr(at(row, "person")),
                    )
                };
                worst = Some(match worst {
                    Some(current) if key(current) >= key(vacation) => current,
                    _ => vacation,
                });
            }
            let worst = match worst {
                Some(worst) => worst,
                None => return out,
            };
            let blocked_hours = num_or(at(vb, "blocked_hours"), 0.0);
            let blocked_items = fin(at(vb, "blocked_items"));
            let severity = if blocked_hours >= 40.0 || blocked_items >= 5 {
                "critical"
            } else {
                "warning"
            };
            let mut evidence = object();
            evidence
                .set("vacations", at(vb, "n").clone())
                .set("blocked_items", Json::from(blocked_items))
                .set("blocked_hours", Json::from(blocked_hours))
                .set("delegated_items", at(vb, "delegated_items").clone())
                .set("worst_business_days", at(worst, "business_days").clone())
                .set("worst_blocked_hours", at(worst, "blocked_hours").clone())
                .set("worst_blocked_items", at(worst, "blocked_items").clone());
            out.push(suggestion(
                "vacation-blocking",
                "vacation_blocking",
                format!(
                    "{blocked_items} items waited {} on someone on vacation with no \
                     delegation",
                    human(blocked_hours)
                ),
                evidence,
                String::from(
                    "Make delegation part of taking leave: before a vacation, hand open \
                     review requests to a named backup and add them to the PR's \
                     reviewers. An item whose ball sits with someone who is away waits \
                     for their return, not for a decision.",
                ),
                severity,
                blocked_hours,
                blocked_items,
                None,
            ));
        }
    }

    // 11. waiting_time_decomposition — where the ticket's time goes.
    let wtd = at(m, "waiting_time_decomposition");
    if flag(at(wtd, "available")) && num_or(at(wtd, "largest_share"), 0.0) >= SEGMENT_SHARE_TARGET
    {
        let segment = fstr(at(wtd, "largest"));
        let segment_hours = num_or(at(wtd, "largest_hours"), 0.0);
        let share = num_or(at(wtd, "largest_share"), 0.0);
        let percent = round_int(share * 100.0);
        let severity = if share >= SEGMENT_SHARE_CRITICAL {
            "critical"
        } else {
            "warning"
        };
        let advice = segment_advice(&segment);
        let per_story = fnum(at(wtd, "largest_per_story_hours"));
        let label = fstr(at(wtd, "largest_label"));
        let per_story_text = match per_story {
            Some(per_story) => format!(
                "The median story waits {} in the {label} segment",
                human(per_story)
            ),
            None => format!(
                "The largest wait is {} in the {label} segment",
                human(segment_hours)
            ),
        };
        let tied = flag(at(wtd, "tied"));
        let runner_up_label = fstr(at(wtd, "runner_up_label"));
        let tie_note = if tied && !runner_up_label.is_empty() {
            format!(
                " {label} and {runner_up_label} are statistically tied ({:.1}% vs {:.1}%, \
                 within {} point): treat them as one problem, not as a first and a \
                 second.",
                share * 100.0,
                num_or(at(wtd, "runner_up_share"), 0.0) * 100.0,
                py_g(num_or(at(wtd, "tie_threshold_points"), 1.0))
            )
        } else {
            String::new()
        };
        let segment_entry = at(at(wtd, "segments"), &segment);
        let no_pr_hours = num_or(at(segment_entry, "no_pr_open_hours"), 0.0);
        let no_pr_share = num_or(at(segment_entry, "no_pr_open_share"), 0.0);
        let gap_note = if no_pr_hours > 0.0 {
            format!(
                " {} of it ({}%) had no PR open at all — that is a missing PR, not a \
                 review round.",
                human(no_pr_hours),
                round_int(no_pr_share * 100.0)
            )
        } else {
            String::new()
        };
        let closing = if !tie_note.is_empty() {
            "Fix both together — the ranking between them is inside the noise."
        } else {
            "Fix that phase first: it is the cheapest hour to remove, because nothing \
             is being worked on during it."
        };
        let examples = list(at(wtd, "largest_examples"))
            .iter()
            .filter_map(|item| item.as_str().map(|text| text.to_string()))
            .collect::<Vec<String>>()
            .join(", ");
        let mut evidence = object();
        evidence
            .set("segment", Json::from(label.clone()))
            .set("segment_key", Json::from(segment.clone()))
            .set("segment_hours", Json::from(segment_hours))
            .set(
                "per_story_hours",
                jopt_float(per_story),
            )
            .set("per_story_basis", at(wtd, "largest_per_story_basis").clone())
            .set("share", Json::from(share))
            .set("cycle_hours", at(wtd, "total_hours").clone())
            .set("stories", at(wtd, "stories_decomposed").clone())
            .set("flow_efficiency", at(wtd, "largest_efficiency").clone())
            .set("no_pr_open_hours", Json::from(no_pr_hours))
            .set("no_pr_open_share", Json::from(no_pr_share))
            .set("runner_up", at(wtd, "runner_up_label").clone())
            .set("runner_up_share", at(wtd, "runner_up_share").clone())
            .set("tied", Json::from(tied))
            .set("tie_points", at(wtd, "tie_points").clone())
            .set(
                "impact_basis",
                jstr(
                    "assumption: half the largest segment's hours — not a measured \
                     saving",
                ),
            )
            .set("impact_assumed", Json::from(true))
            .set("examples", Json::from(examples));
        out.push(suggestion(
            "jira-waiting-time",
            "waiting_time_decomposition",
            format!(
                "The team spends {percent}% of ticket cycle time in the {label} segment{}",
                if tie_note.is_empty() {
                    String::new()
                } else {
                    format!(" (tied with {runner_up_label})")
                }
            ),
            evidence,
            format!(
                "{advice} {per_story_text}, {percent}% of the measured ticket \
                 cycle.{gap_note}{tie_note} {closing}"
            ),
            severity,
            segment_hours / 2.0,
            fin(at(wtd, "stories_decomposed")),
            None,
        ));
    }

    // 12. carry_over — "the sprint plan isn't honest".
    let co = at(m, "carry_over");
    let carried = fin(at(co, "carried_over"));
    let co_share = num_or(at(co, "share"), 0.0);
    if flag(at(co, "available"))
        && carried > 0
        && (co_share >= CARRY_OVER_SHARE_TARGET || carried >= 3)
    {
        let stories_in_sprint = fin(at(co, "stories_in_a_sprint"));
        let severity = if co_share >= 0.25 || carried >= 5 {
            "critical"
        } else {
            "warning"
        };
        let cohort_window = at(co, "window");
        let days = fnum(at(cohort_window, "days"));
        let window_sprints = fin(at(co, "window_sprints"));
        let store_carried = fnum(at(co, "store_carried_over"));
        let store_sprints = fnum(at(co, "store_sprints"));
        let scope_subject = match days {
            Some(days) if window_sprints != 0 => format!(
                "the {window_sprints} sprint{} closed in this {}-day window",
                if window_sprints != 1 { "s" } else { "" },
                py_f(days)
            ),
            Some(days) => format!("this {}-day window", py_f(days)),
            None => String::from("the sprints"),
        };
        let store_fact = match (store_carried, store_sprints) {
            (Some(carried_store), Some(sprints)) => format!(
                " The whole store carries {} across {} closed sprint{}; this count is \
                 only the window's cohort.",
                metrics_num(carried_store),
                metrics_num(sprints),
                if sprints != 1.0 { "s" } else { "" }
            ),
            _ => String::new(),
        };
        let examples = match example_keys.get("carry_over") {
            Some(keys) => keys.join(", "),
            None => list(at(co, "rows"))
                .iter()
                .take(5)
                .map(|row| fstr(at(row, "key")))
                .collect::<Vec<String>>()
                .join(", "),
        };
        let mut evidence = object();
        evidence
            .set("carried_over", Json::from(carried))
            .set("stories_in_a_sprint", Json::from(stories_in_sprint))
            .set("window_sprints", Json::from(window_sprints))
            .set("store_carried_over", at(co, "store_carried_over").clone())
            .set("store_sprints", at(co, "store_sprints").clone())
            .set("late", at(co, "late").clone())
            .set("never", at(co, "never").clone())
            .set("share", Json::from(co_share))
            .set("sprints", at(co, "sprints_involved").clone())
            .set("late_hours", at(co, "late_hours").clone())
            .set("wait_hours", at(co, "wait_hours").clone())
            .set("median_wait_hours", at(co, "median_wait_hours").clone())
            .set("target_share", at(co, "target_share").clone())
            .set("window_days", jopt_float(days))
            .set("window_start", at(cohort_window, "start").clone())
            .set("window_end", at(cohort_window, "end").clone())
            .set("examples", Json::from(examples));
        let advice = format!(
            "Plan from a refined backlog and finish what you commit: a story that \
             misses its sprint's close is late (it still cost the slip) or still open \
             (it takes capacity from the next plan). Split the story until it fits one \
             sprint, and leave it in the backlog until it does — a carry-over is a \
             commitment the team already knew it would break.{}{}",
            match days {
                Some(days) => format!(
                    " This count is the stories created in the {}-day window; the \
                     sprint lens counts every story in the store, so it can be larger.",
                    py_f(days)
                ),
                None => String::new(),
            },
            store_fact
        );
        out.push(suggestion(
            "jira-carry-over",
            "carry_over",
            format!(
                "{carried} of {stories_in_sprint} stor{} committed in {scope_subject} \
                 {} not done by {} close",
                if stories_in_sprint == 1 { "y" } else { "ies" },
                if carried == 1 { "was" } else { "were" },
                if window_sprints == 1 { "its" } else { "their" }
            ),
            evidence,
            advice,
            severity,
            num_or(at(co, "late_hours"), 0.0),
            if stories_in_sprint != 0 {
                stories_in_sprint
            } else {
                carried
            },
            None,
        ));
    }

    // 13. point_churn — the estimate moved after the work started.
    let pc = at(m, "point_churn");
    let rc = at(m, "refinement_cost");
    let ref_hours = num_or(at(rc, "hours"), 0.0);
    let churned = fin(at(pc, "churned"));
    let pc_share = num_or(at(pc, "share"), 0.0);
    if churned > 0 && (pc_share >= POINT_CHURN_SHARE_TARGET || churned >= 3) {
        let severity = if pc_share >= 0.25 {
            "critical"
        } else {
            "warning"
        };
        let examples = match example_keys.get("point_churn") {
            Some(keys) => keys.join(", "),
            None => list(at(pc, "rows"))
                .iter()
                .take(5)
                .map(|row| fstr(at(row, "key")))
                .collect::<Vec<String>>()
                .join(", "),
        };
        let stories_pointed = fin(at(pc, "stories_pointed"));
        let mut evidence = object();
        evidence
            .set("churned", Json::from(churned))
            .set("stories_pointed", Json::from(stories_pointed))
            .set("share", Json::from(pc_share))
            .set("repoint_events", at(pc, "churned_events").clone())
            .set("hours_per_refinement", at(rc, "hours").clone())
            .set("refinement_basis", at(rc, "basis").clone())
            .set("examples", Json::from(examples));
        out.push(suggestion(
            "jira-point-churn",
            "point_churn",
            format!(
                "{churned} stor{} re-pointed after work started",
                if churned == 1 { "y" } else { "ies" }
            ),
            evidence,
            String::from(
                "Settle the estimate in refinement: a re-point after work starts means \
                 the sprint was planned on a number that was not final, so the \
                 burn-down and the capacity both lie. If the story is bigger than the \
                 estimate, split it rather than re-pointing it mid-flight.",
            ),
            severity,
            churned as f64 * ref_hours,
            if stories_pointed != 0 {
                stories_pointed
            } else {
                churned
            },
            None,
        ));
    }

    // 14. worklog_cross_check — how much to trust the logged hours.
    let wc = at(m, "worklog_cross_check");
    if flag(at(wc, "available")) {
        let delay = fnum(at(wc, "mean_delay_days"));
        let ratio = fnum(at(wc, "logged_to_active_ratio"));
        let correlation = fnum(at(wc, "points_logged_correlation"));
        let weak = correlation.map(|value| value.abs() < 0.3).unwrap_or(false);
        let out_of_band = ratio
            .map(|value| value >= WORKLOG_RATIO_HIGH || value <= WORKLOG_RATIO_LOW)
            .unwrap_or(false);
        let late_share = num_or(at(wc, "late_share"), 0.0);
        let lateness = delay.map(|delay| {
            format!(
                "{} d mean delay · {}% more than a week late (secondary)",
                py_f(pyr(delay, 1)),
                round_int(late_share * 100.0)
            )
        });
        if weak || out_of_band {
            let severity = if ratio
                .map(|value| value >= 5.0 || value <= 0.2)
                .unwrap_or(false)
            {
                "critical"
            } else {
                "warning"
            };
            let mut title = if weak {
                format!(
                    "Logged hours don't track story points (r = {})",
                    py_g(correlation.unwrap_or(0.0))
                )
            } else {
                String::new()
            };
            if weak && out_of_band {
                if let Some(ratio) = ratio {
                    if ratio > 0.0 && ratio < 1.0 {
                        title.push_str(&format!(
                            " and are {} % of active PR time",
                            round_int(ratio * 100.0)
                        ));
                    }
                }
            }
            if !weak {
                if let Some(ratio) = ratio {
                    title = if ratio < 1.0 {
                        format!(
                            "Logged hours are {} % of active PR time ({}×) — the team \
                             logs about {} % less than the PRs show",
                            round_int(ratio * 100.0),
                            py_g(ratio),
                            round_int((1.0 - ratio) * 100.0)
                        )
                    } else {
                        format!("Logged hours are {}× the active PR time", py_g(ratio))
                    };
                }
            }
            let mut evidence = object();
            evidence
                .set("worklogs", at(wc, "worklogs").clone())
                .set(
                    "stories_with_worklogs",
                    at(wc, "stories_with_worklogs").clone(),
                )
                .set("logged_hours", at(wc, "logged_hours").clone())
                .set("active_hours", at(wc, "active_hours").clone())
                .set("ratio", at(wc, "logged_to_active_ratio").clone())
                .set(
                    "points_logged_correlation",
                    at(wc, "points_logged_correlation").clone(),
                )
                .set("points_logged_n", at(wc, "points_logged_n").clone())
                .set(
                    "points_active_correlation",
                    at(wc, "points_active_correlation").clone(),
                )
                .set(
                    "median_logged_hours",
                    at(wc, "median_logged_hours").clone(),
                )
                .set(
                    "median_hours_per_point",
                    at(wc, "median_hours_per_point").clone(),
                );
            if let Some(lateness) = &lateness {
                evidence.set("lateness", Json::from(lateness.clone()));
            }
            out.push(suggestion(
                "jira-worklog-mismatch",
                "worklog_cross_check",
                title,
                evidence,
                String::from(
                    "Treat logged hours as a note, not a measure of effort: a worklog \
                     that is flat across 1–13 point stories cannot size, forecast or \
                     compare work, and the active PR time is a different clock. Agree \
                     what a worklog means (time spent? effort? attendance?) before \
                     either is used for planning. Logging is mostly timely, which is \
                     why lateness is the minor problem.",
                ),
                severity,
                0.0,
                fin(at(wc, "worklogs")),
                None,
            ));
        } else if let Some(delay) = delay {
            if delay >= 7.0 || late_share >= WORKLOG_LATE_SHARE_TARGET {
                let severity = if delay >= 7.0 { "critical" } else { "warning" };
                let mut evidence = object();
                evidence
                    .set("mean_delay_days", Json::from(delay))
                    .set("median_delay_days", at(wc, "median_delay_days").clone())
                    .set("p90_delay_days", at(wc, "p90_delay_days").clone())
                    .set("late_share", Json::from(late_share))
                    .set("untrusted_hours", at(wc, "untrusted_hours").clone())
                    .set("worklogs", at(wc, "worklogs").clone())
                    .set("logged_hours", at(wc, "logged_hours").clone())
                    .set("target_days", at(wc, "delay_target_days").clone());
                out.push(suggestion(
                    "jira-worklog-noise",
                    "worklog_cross_check",
                    format!("Logging is {} days late on average", py_f(pyr(delay, 1))),
                    evidence,
                    String::from(
                        "Log the hours on the day they are worked: a worklog written a \
                         week later is reconstructed from memory, so it can support a \
                         total but never a timeline.",
                    ),
                    severity,
                    0.0,
                    fin(at(wc, "worklogs")),
                    None,
                ));
            }
        }
    }

    // 15. jira_conformance — did the process happen in the order it claims?
    let jc = at(m, "jira_conformance");
    let started_before = fin(at(jc, "started_before_refined"));
    let repointed = fin(at(jc, "points_changed_after_start"));
    if flag(at(jc, "available")) && (started_before > 0 || repointed > 0) {
        let mut parts: Vec<String> = Vec::new();
        if started_before != 0 {
            parts.push(format!(
                "{started_before} stor{} started before refinement",
                if started_before == 1 { "y" } else { "ies" }
            ));
        }
        if repointed != 0 {
            parts.push(format!("{repointed} re-pointed after start"));
        }
        let violations = started_before + repointed;
        let severity = if num_or(at(jc, "started_before_refined_share"), 0.0) >= 0.25
            || violations >= 5
        {
            "critical"
        } else if violations >= 2 {
            "warning"
        } else {
            "info"
        };
        let mut combined: BTreeSet<String> = BTreeSet::new();
        for key in ["examples", "unrefined_examples"] {
            for item in list(at(jc, key)) {
                if let Some(text) = item.as_str() {
                    combined.insert(text.to_string());
                }
            }
        }
        let stories_started = fin(at(jc, "stories_started"));
        let mut evidence = object();
        evidence
            .set("stories", at(jc, "stories").clone())
            .set("stories_started", Json::from(stories_started))
            .set("started_before_refined", Json::from(started_before))
            .set("started_unrefined", at(jc, "started_unrefined").clone())
            .set("points_changed_after_start", Json::from(repointed))
            .set("carried_over", at(jc, "carried_over").clone())
            .set("pr_opened_before_start", at(jc, "pr_opened_before_start").clone())
            .set("in_review_without_pr", at(jc, "in_review_without_pr").clone())
            .set("hours_per_refinement", at(rc, "hours").clone())
            .set(
                "examples",
                Json::from(combined.into_iter().collect::<Vec<String>>().join(", ")),
            );
        out.push(suggestion(
            "jira-conformance",
            "jira_conformance",
            parts.join("; "),
            evidence,
            String::from(
                "Run the ticket in the order the process describes: refine and \
                 estimate, then start. Work that begins on an unestimated story cannot \
                 be forecast, and a re-point after the start invalidates the sprint plan \
                 it was built on. If the story is not ready, leave it in the backlog — \
                 starting it is what makes the plan wrong.",
            ),
            severity,
            violations as f64 * ref_hours,
            if stories_started != 0 { stories_started } else { 1 },
            None,
        ));
    }

    // 16. sprint on-time delivery (prd/37 §1).
    let sd = at(m, "sprint_delivery");
    let mut worst = if flag(at(sd, "available")) {
        at(sd, "worst").clone()
    } else {
        Json::Null
    };
    if !worst.is_null() && !cohort_in_window(at(&worst, "end"), window) {
        worst = Json::Null;
    }
    if !worst.is_null() {
        let done_share = num_or(at(&worst, "done_share"), 0.0);
        let target_share = num_or(at(sd, "target_share"), 0.0);
        if done_share < target_share {
            let committed = fin(at(&worst, "stories"));
            let delivered = fin(at(&worst, "done_by_end"));
            let late = fin(at(&worst, "done_late"));
            let severity = if done_share < 0.6 || late >= 5 {
                "critical"
            } else {
                "warning"
            };
            let never = fin(at(&worst, "never_done"));
            let unmerged = fin(at(&worst, "unmerged"));
            let committed_at_start = fin(at(&worst, "committed"));
            let adopted = fin(at(&worst, "adopted"));
            let points_share = fnum(at(&worst, "points_share"));
            let sprint_id = fin(at(&worst, "sprint_id"));
            let mut title = format!(
                "S{sprint_id} delivered {delivered} of {committed} {}stories ({}%) by \
                 its close",
                if adopted == 0 { "committed " } else { "" },
                round_int(done_share * 100.0)
            );
            if adopted != 0 {
                title.push_str(&format!(
                    " — only {committed_at_start} were committed at the start, \
                     {adopted} adopted mid-sprint"
                ));
            }
            if let Some(points_share) = points_share {
                if (points_share - done_share).abs() >= 0.02 {
                    title.push_str(&format!(
                        " ({}% of points delivered)",
                        round_int(points_share * 100.0)
                    ));
                }
            }
            if late != 0 {
                title.push_str(&format!(" — {late} finished late"));
            }
            if unmerged != 0 {
                title.push_str(&format!(", {unmerged} Done in Jira with an unmerged PR"));
            }
            if never != 0 {
                title.push_str(&format!(", {never} still open"));
            }
            let window_done = fin(at(&worst, "window_done"));
            if window_done > delivered {
                let carried_in = fin(at(&worst, "window_carry_in"));
                title.push_str(&format!(
                    "; the team finished {window_done} stories ({} pts) in its dates{}",
                    fin(at(&worst, "window_points")),
                    if carried_in != 0 {
                        format!(", {carried_in} carried in from an earlier sprint")
                    } else {
                        String::new()
                    }
                ));
            }
            let length_outlier = flag(at(&worst, "length_outlier"));
            if length_outlier {
                title.push_str(&format!(
                    " — a {}-day sprint, not comparable with its 24–26-day neighbours",
                    py_g(num_or(at(&worst, "planned_days"), 0.0))
                ));
            }
            let mut evidence = object();
            evidence
                .set("sprint", Json::from(format!("S{sprint_id}")))
                .set("stories", Json::from(committed))
                .set("points", at(&worst, "points").clone())
                .set("committed", Json::from(committed_at_start))
                .set("adopted", Json::from(adopted))
                .set(
                    "committed_points",
                    jopt_int(int(at(&worst, "committed_points")).or(Some(0))),
                )
                .set(
                    "adopted_points",
                    jopt_int(int(at(&worst, "adopted_points")).or(Some(0))),
                )
                .set("points_share", jopt_float(points_share))
                .set("done_by_end", Json::from(delivered))
                .set("window_done", at(&worst, "window_done").clone())
                .set("window_points", at(&worst, "window_points").clone())
                .set("window_carry_in", at(&worst, "window_carry_in").clone())
                .set("window_own", at(&worst, "window_own").clone())
                .set(
                    "done_by_end_jira",
                    int(at(&worst, "done_by_end_jira"))
                        .map(Json::from)
                        .unwrap_or(Json::from(delivered)),
                )
                .set("unmerged", at(&worst, "unmerged").clone())
                .set("done_late", Json::from(late))
                .set("never_done", Json::from(never))
                .set("done_share", Json::from(done_share))
                .set("target_share", Json::from(target_share))
                .set("late_hours", at(&worst, "late_hours").clone())
                .set("closed_sprints", at(sd, "closed_sprints").clone())
                .set("measured_sprints", at(sd, "measured_sprints").clone())
                .set("on_time_sprints", at(sd, "on_time_sprints").clone())
                .set(
                    "sprint_length_days",
                    if length_outlier {
                        at(&worst, "planned_days").clone()
                    } else {
                        Json::Null
                    },
                )
                .set(
                    "sprint_length_outlier",
                    if length_outlier {
                        Json::from(true)
                    } else {
                        Json::Null
                    },
                )
                .set(
                    "sprint_length_note",
                    if length_outlier {
                        at(&worst, "length_note").clone()
                    } else {
                        Json::Null
                    },
                );
            out.push(suggestion(
                "sprint-on-time",
                "sprint_delivery",
                title,
                evidence,
                format!(
                    "Size the sprint to what the team finishes, not what it starts: \
                     measure scope at the close (done by end, not done by now) and carry \
                     the unfinished stories back to the backlog instead of silently \
                     re-committing them. A sprint that closes at {}% teaches the team \
                     to distrust every plan it makes.",
                    round_int(done_share * 100.0)
                ),
                severity,
                num_or(at(sd, "late_hours"), 0.0),
                committed,
                Some(scope_sprint(sprint_id)),
            ));
        }
    }

    out
}

/// Python's float rendering: `.0` kept for an integral value.
fn py_f(value: f64) -> String {
    if value == value.trunc() && value.abs() < 1e16 {
        format!("{value:.1}")
    } else {
        format!("{value}")
    }
}

/// Python's `f"{value:g}"` for a value already formatted as an integer.
fn metrics_num(value: f64) -> String {
    py_g(value)
}

/// analysis.rules.SEGMENT_ADVICE.
fn segment_advice(segment: &str) -> &'static str {
    match segment {
        "created_ready" => {
            "Refine before the sprint, not during it: a story that waits for a \
             refinement slot is not ready to be committed, so the wait turns into a \
             carry-over. Refine a story only when the team is ready to size it and \
             write its acceptance criteria in one sitting."
        }
        "ready_sprint" => {
            "Plan the sprint from the refined backlog: a pointed story that waits weeks \
             for a sprint is a scheduling problem, not a work problem. Keep the refined \
             queue short enough that a story enters the next sprint after it is refined."
        }
        "sprint_in_progress" => {
            "Start committed work on day one. A story that enters a sprint and then \
             waits is queue, not progress: cap the sprint's work in progress and pull \
             the next story only when one finishes."
        }
        "in_progress_pr_open" => {
            "Open the PR early (as a draft) as soon as the approach is settled, so \
             review and CI can start while the work continues. A story in progress with \
             no PR is invisible to the reviewers who could unblock it."
        }
        "pr_open_reviewer_added" => {
            "Name the reviewers when the PR opens: a PR with an empty roster waits for \
             someone to notice it, and that wait is invisible in a first-review median. \
             Make 'reviewers requested' part of the open checklist (or the PR template), \
             and triage the unassigned PRs each morning."
        }
        "pr_open_first_review" => {
            "Adopt a first-review target: every PR gets a human review remark inside a \
             day, and the review queue is triaged each morning. The wait for the first \
             look, not the review itself, is what this segment measures."
        }
        "review_rounds" => {
            "Cap review rounds: if a PR needs a fourth pass, the author and reviewer \
             agree the remaining blockers in one conversation instead of another \
             comment round. Nits and out-of-scope notes belong on the ticket."
        }
        "final_approval_merge" => {
            "Merge on approval: enable auto-merge, or make merging part of the \
             reviewer's action. An approved PR that waits is finished work the team \
             cannot deliver or count."
        }
        "merge_done" => {
            "Close the ticket when the PR merges: the story is done at the merge, and a \
             stale open ticket distorts every cycle-time number after it."
        }
        "merge_verification" => {
            "Hand the merge straight to verification: a merged PR with no QA owner waits \
             for someone to notice it. Put the QA item in the verifier's queue at merge \
             time, with the build to check and what 'verified' means."
        }
        "verification_done" => {
            "Give verification a service level: a ticket in QA for longer than the change \
             takes to test means the QA queue, not the test, is the bottleneck. Cap the \
             queue in verification and test against the acceptance criteria the \
             refinement already wrote."
        }
        _ => "Shrink the biggest queue.",
    }
}


#[cfg(test)]
mod tests {
    use super::*;

    /// Python's template quotes the ratio with a times sign (`({ratio:g}×)`);
    /// the engine omitted it, so a repo-scoped 28-day body differed on the
    /// worklog title alone. `0.2` is kept as Python's `:g` renders it.
    #[test]
    fn the_worklog_title_quotes_the_ratio_with_a_times_sign() {
        let mut wc = jobject();
        wc.set("available", Json::from(true))
            .set("mean_delay_days", Json::from(1.0))
            .set("logged_to_active_ratio", Json::from(0.2))
            .set("points_logged_correlation", Json::from(0.9))
            .set("late_share", Json::from(0.0))
            .set("worklogs", Json::from(10))
            .set("stories_with_worklogs", Json::from(10))
            .set("logged_hours", Json::from(20.0))
            .set("active_hours", Json::from(100.0))
            .set("points_logged_n", Json::from(10));
        let mut m = jobject();
        m.set("worklog_cross_check", wc);
        let out = templates(
            &m, "team", 24.0, &HashSet::new(), None, &BTreeMap::new(), None,
        );
        let suggestion = out
            .iter()
            .find(|s| text(at(s, "metric")) == Some("worklog_cross_check"))
            .expect("the worklog suggestion fires at ratio 0.2");
        assert_eq!(
            text(at(suggestion, "title")),
            Some(
                "Logged hours are 20 % of active PR time (0.2×) — the team logs \
                 about 80 % less than the PRs show"
            )
        );
    }
}
