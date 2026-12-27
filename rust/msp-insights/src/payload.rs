//! The /api/insights body, written key by key as each value is finished.
//!
//! The Python builds a dict; this writes the object straight into the response
//! writer, so the body is never resident as one tree. Key order follows the
//! Python's construction order for everything the pipeline produces together
//! and is otherwise free (the semantic comparison reads parsed values).
//!
//! Every key is added by the same name, with the same value the Python
//! computes; a block that is not ported is *absent* and named by
//! `Built::missing`, because a placeholder that happens to compare equal
//! would make the comparison meaningless.

use std::collections::HashMap;
use std::fs;
use std::path::Path;

use sha2::{Digest, Sha256};

use crate::blocks;
use crate::calendar::Calendar;
use crate::duck::Duckdb;
use crate::insights;
use crate::jira;
use crate::json::*;
use crate::metrics;
use crate::model::Court;
use crate::rules;
use crate::sprint;
use crate::substrate::Substrate;
use crate::threads;
use crate::thresholds;

pub struct Options {
    pub tenant: String,
    pub level: String,
    pub days: Option<f64>,
    pub now: String,
    pub service_root: String,
    pub data_dir: String,
    /// The calendar config path the advice-cache key is built from. The
    /// service may point `MEGASPEED_CALENDAR_CONFIG` somewhere else, so the
    /// caller passes the effective path rather than letting it be derived.
    pub calendar_config: Option<String>,
    pub repo: Option<String>,
    /// The requested PR-size caps (prd/39), or `None` for the v1 defaults.
    pub caps: (Option<i64>, Option<i64>),
}

impl Options {
    pub fn calendar_config(&self) -> String {
        match &self.calendar_config {
            Some(path) => path.clone(),
            None => format!("{}/config/calendar.default.yaml", self.service_root),
        }
    }
    pub fn tenant_calendar(&self) -> String {
        format!("{}/{}/calendar.yaml", self.data_dir, self.tenant)
    }
    pub fn advice_dir(&self) -> String {
        format!("{}/.cache/advice", self.data_dir)
    }
}

/// Python's str(datetime) for a naive UTC instant ("2021-10-12 19:47:47.896222").
fn py_datetime(micros: i64) -> String {
    let naive = metrics::naive(micros);
    let mut out = naive.format("%Y-%m-%d %H:%M:%S").to_string();
    let micros = naive.and_utc().timestamp_subsec_micros();
    if micros > 0 {
        out.push_str(&format!(".{micros:06}"));
    }
    out
}

fn file_stamp(path: &str) -> String {
    match fs::metadata(path) {
        Ok(meta) => {
            use std::os::unix::fs::MetadataExt;
            let modified = meta.mtime() * 1_000_000_000 + meta.mtime_nsec();
            format!("[{modified}, {}]", meta.len())
        }
        Err(_) => String::from("null"),
    }
}

/// server.app._advice_disk_path: sha256 of the key list, truncated to 32 hex.
fn advice_path(options: &Options, store: &str, window: (i64, i64)) -> String {
    let tenant_calendar = options.tenant_calendar();
    let tenant_stamp = if Path::new(&tenant_calendar).exists() {
        file_stamp(&tenant_calendar)
    } else {
        String::from("null")
    };
    let calendar_key = format!(
        "[\"{}\", {}, \"{}\", {}]",
        options.calendar_config(),
        file_stamp(&options.calendar_config()),
        tenant_calendar,
        tenant_stamp
    );
    let payload = format!(
        "[\"v1\", \"{}\", \"{}\", {}, {}, \"{}\", \"{}\", \"{}\"]",
        options.tenant,
        store,
        file_stamp(store),
        calendar_key,
        py_datetime(window.0),
        py_datetime(window.1),
        options.repo.clone().unwrap_or_default(),
    );
    if std::env::var("MSP_DEBUG_KEY").is_ok() {
        eprintln!("advice key payload: {payload}");
    }
    let mut hasher = Sha256::new();
    hasher.update(payload.as_bytes());
    let digest = format!("{:x}", hasher.finalize());
    format!("{}/{}.json", options.advice_dir(), &digest[..32])
}

/// Read a JSON document, keeping the file's object order (the Python re-emits
/// the dict it loaded, and Python dicts keep insertion order).
pub fn load_ordered(path: &str) -> Result<Option<Json>, String> {
    let text = match fs::read_to_string(path) {
        Ok(text) => text,
        Err(_) => return Ok(None),
    };
    let value: Json = serde_json::from_str(&text).map_err(|error| error.to_string())?;
    Ok(Some(value))
}

/// The store-scoped inputs a request reads but never changes: the ticket layer,
/// the thread rows and the PR sizes. The Python's `_AnalysisBundle` caches them
/// per store version, so a warm request never pays for them; loading them once
/// here is the same split (and the reason `--repeat` measures the request, not
/// the store read).
pub struct Inputs {
    /// The same `JiraData` the ticket layer's own cache holds: the batched
    /// metrics and the delivery/aging reads must not each build it.
    pub data: std::sync::Arc<jira::JiraData>,
    pub threads: std::sync::Arc<Vec<threads::Thread>>,
    pub sizes: std::sync::Arc<std::collections::HashMap<String, rules::SizeInfo>>,
}

impl Inputs {
    /// One connection, all three reads: the binary's path (the PyO3 handle
    /// composes them from its own per-store caches instead, so a route that
    /// reads the metrics and the ticket layer builds the Jira data once).
    pub fn load(db: &mut Duckdb, court: &Court) -> Result<Inputs, String> {
        Ok(Inputs {
            data: std::sync::Arc::new(jira::load(db, court)?),
            threads: std::sync::Arc::new(threads::load(db)?),
            sizes: std::sync::Arc::new(rules::load_pr_sizes(db)?),
        })
    }
}

pub struct Built {
    pub missing: Vec<&'static str>,
}

/// analysis.rules.insights' `sample` block.
fn sample_block(
    court: &Court,
    window: (i64, i64),
    days: f64,
    computed: &Json,
) -> Json {
    let cycle = at(computed, "cycle_time");
    let censored = at(cycle, "censored");
    let wtd = at(computed, "waiting_time_decomposition");
    let mut out = jobject();
    out.set(
        "prs",
        Json::from(metrics::cohort(court, window).len() as i64),
    )
    .set("days", Json::from(days))
    .set("merged", at(cycle, "n").clone())
    .set("open_censored", at(censored, "open").clone())
    .set(
        "declined_censored",
        at(censored, "declined").clone(),
    )
    .set(
        "reviewed",
        at(at(computed, "time_to_first_review"), "n").clone(),
    )
    .set(
        "threads",
        at(at(computed, "comment_tax"), "classified").clone(),
    )
    .set(
        "flow_efficiency",
        at(at(computed, "flow_efficiency"), "n").clone(),
    )
    .set(
        "survival",
        at(at(computed, "survival"), "n").clone(),
    )
    .set(
        "stacked_prs",
        at(
            at(computed, "stacked_cascade"),
            "stacked_prs",
        )
        .clone(),
    )
    .set("stories", at(wtd, "stories").clone())
    .set(
        "stories_decomposed",
        at(wtd, "stories_decomposed").clone(),
    )
    .set(
        "jira_available",
        at(at(computed, "jira"), "available").clone(),
    );
    out
}

/// analysis.rules.insights' `targets` block.
fn targets_block(calendar: Option<&Calendar>, computed: &Json, caps: (i64, i64)) -> Json {
    let _ = calendar;
    let review_cost = at(computed, "review_cost");
    let mut out = jobject();
    out.set(
        "first_review_hours",
        Json::from(thresholds::TARGET_FIRST_REVIEW_HOURS),
    )
    .set("cycle_hours", Json::from(thresholds::TARGET_CYCLE_HOURS))
    .set("max_review_rounds", Json::from(rules::MAX_REVIEW_ROUNDS))
    .set("size_commit_cap", Json::from(caps.0))
    .set("size_line_cap", Json::from(caps.1))
    .set("size_default_commit_cap", Json::from(rules::SIZE_COMMIT_CAP))
    .set("size_default_line_cap", Json::from(rules::SIZE_LINE_CAP))
    .set(
        "flow_efficiency",
        Json::from(blocks::TARGET_FLOW_EFFICIENCY),
    )
    .set(
        "flow_efficiency_touch_hours",
        Json::from(thresholds::TOUCH_HOURS),
    )
    .set(
        "hours_per_round",
        at(review_cost, "hours_per_round").clone(),
    )
    .set(
        "hours_per_round_basis",
        match review_cost.get("basis") {
            Some(value) => value.clone(),
            None => jstr(rules::ROUND_COST_BASIS),
        },
    )
    .set("max_stack_depth", Json::from(thresholds::MAX_STACK_DEPTH))
    .set(
        "jira_carry_over_share",
        Json::from(thresholds::CARRY_OVER_SHARE_TARGET),
    )
    .set(
        "jira_point_churn_share",
        Json::from(thresholds::POINT_CHURN_SHARE_TARGET),
    )
    .set("jira_segment_share", Json::from(thresholds::SEGMENT_SHARE_TARGET))
    .set(
        "jira_segment_share_critical",
        Json::from(thresholds::SEGMENT_SHARE_CRITICAL),
    )
    .set(
        "jira_worklog_delay_days",
        Json::from(thresholds::WORKLOG_DELAY_TARGET_DAYS),
    )
    .set(
        "jira_worklog_late_share",
        Json::from(thresholds::WORKLOG_LATE_SHARE_TARGET),
    )
    .set(
        "jira_worklog_ratio",
        Json::Array(vec![
            Json::from(thresholds::WORKLOG_RATIO_LOW),
            Json::from(thresholds::WORKLOG_RATIO_HIGH),
        ]),
    );
    out
}

/// analysis.rules.insights' `note`.
fn note_text(calendar: Option<&Calendar>) -> String {
    let hours_mode = if calendar.is_some() {
        "business"
    } else {
        "wall-clock"
    };
    format!(
        "impact_hours estimates the wait the rule would remove, in {hours_mode} \
         hours, using the measured review-round cost in this window; ranking is \
         impact × confidence (sample size). Person rules carry pseudonyms only. The \
         ticket rules price ticket waits with the same calendar and report \
         available: false when the store has no ticket layer. The stacked-PR rule \
         derives the stack from ref digests -- never branch names -- and reports \
         available: false when the store predates them. At-stake hours are additive: \
         each cost pool is counted once, allocated from its most specific rule, so \
         the per-rule estimates are not meant to be summed; the pool list shows the \
         allocation."
    )
}

pub fn build<W: std::io::Write>(
    out: &mut Out<W>,
    court: &Court,
    calendar: Option<&Calendar>,
    inputs: &Inputs,
    options: &Options,
    store: &str,
) -> Result<Built, String> {
    build_parts(
        out,
        court,
        calendar,
        &inputs.data,
        &inputs.threads,
        &inputs.sizes,
        options,
        store,
    )
}

/// The body from already-scoped inputs: the extension passes a repo-scoped
/// court and ticket layer with the store-wide threads and sizes.
#[allow(clippy::too_many_arguments)]
pub fn build_parts<W: std::io::Write>(
    out: &mut Out<W>,
    court: &Court,
    calendar: Option<&Calendar>,
    data: &jira::JiraData,
    threads: &[threads::Thread],
    sizes: &HashMap<String, rules::SizeInfo>,
    options: &Options,
    store: &str,
) -> Result<Built, String> {
    let first_story = data
        .stories
        .iter()
        .filter_map(|story| story.start())
        .min();
    let window = metrics::window_for(court, options.days, first_story);
    let days = metrics::pyr(metrics::days_between(window.0, window.1), 1);

    // policy_lab: the lab's own report, read from the same artefact the server
    // persists keyed by (store, calendar, window, repo) — prd/43 §1, prd/77.
    // Read before the body starts so a refusal is not a truncated object.
    let path = advice_path(options, store, window);
    let policy_lab = match load_ordered(&path) {
        Ok(Some(report)) => report,
        Ok(None) => {
            return Err(format!(
                "no policy-lab artefact at {path}; the Python would compute it (a \
                 calibrated simulation), which this binary does not port"
            ))
        }
        Err(error) => {
            // A corrupt artefact is repaired like a missing one: the same
            // refusal marker sends the server to `_ensure_policy_lab`, which
            // re-reads/re-writes the file and asks again. The parse detail is
            // not part of the answer.
            return Err(format!(
                "no policy-lab artefact at {path} (unreadable: {error}); the \
                 Python would compute it (a calibrated simulation), which this \
                 binary does not port"
            ));
        }
    };
    let body = BodyInputs {
        court,
        calendar,
        data,
        threads,
        sizes,
        options,
    };
    write_body(out, &body, window, days, first_story, policy_lab)
        .map_err(|error| error.to_string())?;
    Ok(Built {
        missing: Vec::new(),
    })
}

/// Emit the body key by key.
///
/// Every value is written the moment it is finished and dropped before the next
/// one is built. The `metrics` map and the `suggestions` list cannot be produced
/// piecemeal — the suggestion templates read the whole metrics tree, `cap_drill_
/// down` rewrites its row lists from the suggestions' scopes, and `at_stake`
/// stamps every suggestion — so those two stay materialised until the pipeline
/// returns; they are still written entry by entry and dropped before `rework`
/// and `legend` are computed.
/// The store-scoped inputs every body section reads, bundled so `write_body`
/// does not repeat the eight-argument prefix at its one call site.
#[derive(Clone, Copy)]
struct BodyInputs<'a> {
    court: &'a Court,
    calendar: Option<&'a Calendar>,
    data: &'a jira::JiraData,
    threads: &'a [threads::Thread],
    sizes: &'a HashMap<String, rules::SizeInfo>,
    options: &'a Options,
}

fn write_body<W: std::io::Write>(
    out: &mut Out<W>,
    inputs: &BodyInputs<'_>,
    window: (i64, i64),
    days: f64,
    first_story: Option<i64>,
    policy_lab: Json,
) -> std::io::Result<()> {
    let BodyInputs {
        court,
        calendar,
        data,
        threads,
        sizes,
        options,
    } = *inputs;
    out.begin_object()?;
    out.key("ok")?.bool(true)?;
    out.key("generated_at")?.string(&options.now)?;
    out.key("as_of")?.string(&metrics::iso(court.snapshot))?;
    out.key("hours_mode")?
        .string(if calendar.is_some() {
            "business"
        } else {
            "wall-clock"
        })?;
    out.key("assumption")?.string(&match calendar {
        Some(calendar) => calendar.describe(),
        None => String::from("wall-clock hours (no working-hours calendar configured)"),
    })?;
    if let Some(error) = &court.calendar_error {
        out.key("calendar_error")?.string(error)?;
    }
    out.key("level")?.string(&options.level)?;
    out.key("policy_lab")?.value(&policy_lab)?;

    let sub = Substrate::build(court, window, Some(data));
    let facts = sprint::SprintFacts::build(data, court);
    let caps = rules::size_caps(options.caps.0, options.caps.1);
    let pipeline = insights::run(insights::RunInput {
        court,
        sub: &sub,
        calendar,
        data,
        threads,
        sizes,
        caps,
        window,
        sprint_facts: &facts,
        level: &options.level,
        bots: &court.bots,
        policy_lab: &policy_lab,
    });
    drop(policy_lab);
    let insights::Pipeline {
        metrics: computed,
        suggestions,
        at_stake,
        mut rows,
        scopes,
    } = pipeline;

    // prd/21: the ticket layer's availability travels next to the numbers.
    out.key("jira")?.value(at(&computed, "jira"))?;
    out.key("window")?
        .begin_object()?
        .key("start")?
        .string(&metrics::iso(window.0))?
        .key("end")?
        .string(&metrics::iso(window.1))?
        .key("days")?
        .number(days)?
        .end_object()?;

    // prd/70 F-10: which classifier produced the review-thread labels.
    let classifier = at(at(&computed, "comment_tax"), "classifier");
    let labels = match classifier {
        Json::Object(map) if !map.is_empty() => classifier.clone(),
        _ => threads::thread_label_disclosure(&std::collections::BTreeMap::new()),
    };
    out.key("thread_labels")?.value(&labels)?;
    drop(labels);

    // prd/55 §6: the window is not the dataset. Its floor is the first
    // observation, including a story when the ticket side is older.
    let dataset = blocks::dataset(court, window, first_story);
    out.key("dataset")?.value(&dataset)?;
    drop(dataset);

    let sample = sample_block(court, window, days, &computed);
    out.key("sample")?.value(&sample)?;
    drop(sample);
    let targets = targets_block(calendar, &computed, caps);
    out.key("targets")?.value(&targets)?;
    drop(targets);

    // The 27 metrics read each other only inside `metrics()`, which has already
    // returned: writing them one at a time lets the writer hand its buffer on
    // and lets each block's tree go as soon as it is encoded.
    //
    // A metric migrated to the push pipeline has no `rows` array in `metrics`:
    // its block's numbers are written here and its retained rows stream out of
    // the sinks, so the drill list is never a second tree.
    match computed {
        Json::Object(map) => {
            out.key("metrics")?.begin_object()?;
            for (name, value) in map {
                out.key(&name)?;
                match rows.remove(&name) {
                    Some(row_set) => {
                        out.begin_object()?;
                        if let Json::Object(fields) = &value {
                            for (field, field_value) in fields {
                                out.key(field)?.value(field_value)?;
                            }
                        }
                        row_set.write(out, scopes.get(&name))?;
                        out.end_object()?;
                    }
                    None => {
                        out.value(&value)?;
                    }
                }
            }
            out.end_object()?;
        }
        other => {
            out.key("metrics")?.value(&other)?;
        }
    }

    out.key("suggestions")?.begin_array()?;
    for suggestion in suggestions {
        out.value(&suggestion)?;
    }
    out.end_array()?;
    out.key("at_stake")?.value(&at_stake)?;
    drop(at_stake);

    out.key("note")?.string(&note_text(calendar))?;
    out.key("tenant")?.string(&options.tenant)?;
    let calendar_id = match calendar {
        Some(calendar) => calendar.calendar_id(),
        None => String::from("none"),
    };
    out.key("calendar_id")?.string(&calendar_id)?;
    out.key("repo")?;
    match &options.repo {
        Some(repo) => out.string(repo)?,
        None => out.null()?,
    };

    // The two store-wide lists are independent of `metrics`, so they are built
    // only after the metrics tree has been written and dropped.
    let rework = jira::rework(court, data, &sub, calendar);
    out.key("rework")?.value(&rework)?;
    drop(rework);
    let legend = crate::legend::person_legend(court, data, window);
    out.key("legend")?.value(&legend)?;

    out.end_object()?;
    Ok(())
}


#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn py_datetime_matches_str_of_a_naive_utc_datetime() {
        // CPython: str(datetime.fromtimestamp(us/1e6, tz=utc).replace(tzinfo=None)).
        assert_eq!(py_datetime(0), "1970-01-01 00:00:00");
        assert_eq!(py_datetime(1_500_000), "1970-01-01 00:00:01.500000");
        assert_eq!(py_datetime(-1), "1969-12-31 23:59:59.999999");
    }
}
