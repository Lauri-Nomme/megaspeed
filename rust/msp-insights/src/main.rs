//! msp-insights: the /api/insights payload, reimplemented over the store.
//!
//! Modes:
//!   --probe       open the store read-only and count the tables
//!   --court-dump  one line per interval, for diffing the reconstruction
//!   --json        the response body, byte for byte

use msp_insights::{aging, blocks, calendar, cycle, delivery, duck, facts, insights, jira, json, legend, load, metrics, payload, prpass, rowpipe, rules, sentinels, sprint, stack, suggestions, substrate, survival, threads, worklog, wtd, yield_block};

use std::env;
use std::io::Write;
use std::process::ExitCode;
use std::time::Instant;

use msp_insights::duck::{Col, Duckdb};
use msp_insights::json::{jobject, Json, JsonSet};
use msp_insights::model::Court;

/// Write one document through serde_json, buffered.
fn emit(value: &Json) -> Result<(), String> {
    let bytes = json::to_bytes(value);
    let mut out = std::io::BufWriter::new(std::io::stdout().lock());
    out.write_all(&bytes).map_err(|error| error.to_string())?;
    out.write_all(b"\n").map_err(|error| error.to_string())?;
    out.flush().map_err(|error| error.to_string())
}

/// A writer that records how long its `write`/`flush` calls took, so the
/// streamed body can report the emit cost apart from the build cost.
struct TimedWriter<W: Write> {
    inner: W,
    elapsed: std::time::Duration,
}

impl<W: Write> TimedWriter<W> {
    fn new(inner: W) -> TimedWriter<W> {
        TimedWriter {
            inner,
            elapsed: std::time::Duration::ZERO,
        }
    }
}

impl<W: Write> Write for TimedWriter<W> {
    fn write(&mut self, buf: &[u8]) -> std::io::Result<usize> {
        let started = Instant::now();
        let result = self.inner.write(buf);
        self.elapsed += started.elapsed();
        result
    }

    fn flush(&mut self) -> std::io::Result<()> {
        let started = Instant::now();
        let result = self.inner.flush();
        self.elapsed += started.elapsed();
        result
    }
}

struct Args {
    store: String,
    tenant: String,
    days: Option<f64>,
    level: String,
    day_string: String,
    json: bool,
    probe: bool,
    load_only: bool,
    court_dump: bool,
    check_calendar: bool,
    calendar_id: bool,
    timing: bool,
    repeat: usize,
    block: Option<String>,
    metrics_file: Option<String>,
    blocks: bool,
    debug_pr: Option<String>,
    repo: Option<String>,
    now: Option<String>,
    service_root: String,
    data_dir: String,
}

fn parse_args() -> Result<Args, String> {
    let mut args = Args {
        store: String::new(),
        tenant: String::new(),
        days: Some(1882.0),
        day_string: String::from("1882"),
        level: String::from("team"),
        json: false,
        probe: false,
        load_only: false,
        court_dump: false,
        check_calendar: false,
        calendar_id: false,
        timing: false,
        repeat: 1,
        block: None,
        metrics_file: None,
        blocks: false,
        debug_pr: None,
        repo: None,
        now: None,
        service_root: env::var("MSP_SERVICE_ROOT").unwrap_or_else(|_| {
            let manifest = std::path::Path::new(env!("CARGO_MANIFEST_DIR"));
            manifest
                .parent()
                .and_then(std::path::Path::parent)
                .map(|root| root.to_string_lossy().into_owned())
                .unwrap_or_else(|| String::from("."))
        }),
        data_dir: String::new(),
    };
    let argv: Vec<String> = env::args().skip(1).collect();
    let mut index = 0;
    while index < argv.len() {
        let flag = argv[index].clone();
        let mut take = |name: &str| -> Result<String, String> {
            index += 1;
            argv.get(index)
                .cloned()
                .ok_or_else(|| format!("{name} needs a value"))
        };
        match flag.as_str() {
            "--store" => args.store = take("--store")?,
            "--tenant" => args.tenant = take("--tenant")?,
            "--days" => {
                let text = take("--days")?;
                args.days = Some(text.parse().map_err(|_| "--days must be a number".to_string())?);
                args.day_string = text;
            }
            "--level" => args.level = take("--level")?,
            // The request's wall clock, supplied by the caller. Defaults to now;
            // the comparison harness passes the reference body's own value,
            // because that is the same input the Python got.
            "--generated-at" | "--now" => args.now = Some(take("--generated-at")?),
            "--service-root" => args.service_root = take("--service-root")?,
            "--data-dir" => args.data_dir = take("--data-dir")?,
            "--repeat" => {
                args.repeat = take("--repeat")?
                    .parse()
                    .map_err(|_| "--repeat must be an integer".to_string())?
            }
            "--block" => args.block = Some(take("--block")?),
            "--metrics-file" => args.metrics_file = Some(take("--metrics-file")?),
            "--blocks" => args.blocks = true,
            "--debug-pr" => {
                let id = take("--debug-pr")?;
                args.debug_pr = Some(id);
            }
            // Accepted so the refusal is a stated one: a repo-scoped request
            // needs _repo_scope, which this binary does not port.
            "--repo" => args.repo = Some(take("--repo")?),
            "--json" => args.json = true,
            "--probe" => args.probe = true,
            "--load" => args.load_only = true,
            "--court-dump" => args.court_dump = true,
            "--check-calendar" => args.check_calendar = true,
            "--calendar-id" => args.calendar_id = true,
            "--timing" => args.timing = true,
            other => return Err(format!("unknown flag {other}")),
        }
        index += 1;
    }
    if args.store.is_empty() {
        return Err("--store is required".into());
    }
    if args.tenant.is_empty() {
        let stem = args
            .store
            .rsplit('/')
            .next()
            .unwrap_or(&args.store)
            .trim_end_matches(".duckdb");
        args.tenant = stem.to_string();
    }
    if args.data_dir.is_empty() {
        // server.app.TENANTS_DIR is the store's own directory: the tenant's
        // calendar layer and the advice cache live beside the stores.
        args.data_dir = store_dir(&args.store);
    }
    Ok(args)
}

fn probe(args: &Args) -> Result<(), String> {
    let started = Instant::now();
    let mut db = Duckdb::open_read_only(&args.store)?;
    println!("duckdb library  {}", duck::library_version());
    println!("store           {}", args.store);
    println!("opened in       {:.3}s", started.elapsed().as_secs_f64());
    for (sql, column) in [
        ("select count(*) from events", Col::Int),
        ("select count(*) from objects", Col::Int),
        ("select count(*) from event_objects", Col::Int),
        ("select count(*) from ingest_runs", Col::Int),
        ("select count(*) from objects where object_type = 'THREAD'", Col::Int),
        ("select version()", Col::Text),
    ] {
        let mut query = db.query(sql, &[column])?;
        let rows = query.by_ref().map(|row| row[0].text()).collect::<Vec<_>>();
        println!("{sql:52} {}", rows.join(", "));
    }
    Ok(())
}

/// The committed default calendar, resolved from the repo root this binary was
/// built in, so the result does not depend on the caller's cwd, plus the
/// tenant's own file beside the store when there is one.
fn calendar_for(args: &Args) -> Result<Option<calendar::Calendar>, String> {
    let calendar_path = env::var("MSP_CALENDAR").unwrap_or_else(|_| {
        let root = option_env!("CARGO_MANIFEST_DIR").unwrap_or(".");
        format!("{root}/../../config/calendar.default.yaml")
    });
    let tenant_path = format!("{}/{}/calendar.yaml", store_dir(&args.store), args.tenant);
    if std::path::Path::new(&calendar_path).exists() {
        Ok(Some(calendar::Calendar::load(
            &calendar_path,
            Some(&tenant_path),
        )?))
    } else {
        Ok(None)
    }
}

/// The load on its own: open the store, reconstruct every PR's timeline, stop.
/// No request, no blocks, no JSON, so this is the number a Python loader has to
/// beat to be worth keeping. Set MSP_LOAD_TIMING=1 for the phase split.
fn load_only(args: &Args) -> Result<(), String> {
    let calendar = calendar_for(args)?;
    let open_started = Instant::now();
    let mut db = Duckdb::open_read_only(&args.store)?;
    let open_seconds = open_started.elapsed().as_secs_f64();
    let load_started = Instant::now();
    let court = load::load(&mut db, &args.store, &args.tenant, calendar.as_ref(), true)?;
    let load_seconds = load_started.elapsed().as_secs_f64();
    println!(
        "prs {} intervals {} snapshot {}",
        court.prs.len(),
        court.intervals.len(),
        metrics::iso(court.snapshot)
    );
    println!("open   {open_seconds:8.4}s");
    println!("load   {load_seconds:8.4}s");
    println!("total  {:8.4}s", open_seconds + load_seconds);
    Ok(())
}

fn court(args: &Args) -> Result<(Court, Option<calendar::Calendar>), String> {
    let calendar = calendar_for(args)?;
    let mut db = Duckdb::open_read_only(&args.store)?;
    let court = load::load(&mut db, &args.store, &args.tenant, calendar.as_ref(), true)?;
    Ok((court, calendar))
}

fn store_dir(store: &str) -> String {
    match store.rsplit_once('/') {
        Some((dir, _file)) => dir.to_string(),
        None => String::from("."),
    }
}

fn court_dump(args: &Args) -> Result<(), String> {
    let (court, _calendar) = court(args)?;
    println!("# snapshot {}", metrics::iso(court.snapshot));
    println!("# prs {} intervals {}", court.prs.len(), court.intervals.len());
    for interval in court.ordered() {
        let holders: Vec<String> = interval
            .holder_hours
            .iter()
            .map(|(person, hours)| format!("{person}={hours:.6}"))
            .collect();
        println!(
            "{}\t{}\t{}\t{}\t{}\t{}\t{}\t{}\t{}\t{}\t{}\t{}\t{}\t{}\t{}\t{}\t{}\t{}\t{}\t{}\t{}\t{}\t{}",
            interval.object_id,
            metrics::iso(interval.start),
            metrics::iso(interval.end),
            interval.phase,
            interval.ball,
            interval.ball_person.clone().unwrap_or_default(),
            interval.by,
            interval.kind,
            interval.evidence.clone().unwrap_or_default(),
            interval.commits,
            interval.open,
            interval.ball_people.join(","),
            interval.roster.join(","),
            interval.pending_all.join(","),
            interval.approved.join(","),
            interval.author_open,
            interval.ready,
            interval.ci,
            interval.abandoned,
            interval.activity,
            format!("{:.6}", interval.hours()),
            interval.person_holders().join(","),
            holders.join(","),
        );
    }
    Ok(())
}

/// Print one ported block on its own, for comparing it with the Python
/// function's return value (the semantic comparison, not the payload).
fn one_block(args: &Args, name: &str) -> Result<(), String> {
    let (court, calendar) = court(args)?;
    let mut db = Duckdb::open_read_only(&args.store)?;
    let data = jira::load(&mut db, &court)?;
    // analysis.aging.window_for: the window's floor includes the first story,
    // so a Jira-only store still has one.
    let first_story = data.stories.iter().filter_map(|story| story.start()).min();
    let window = metrics::window_for(&court, args.days, first_story);
    let mut block = Json::Null;
    let mut seconds: Vec<f64> = Vec::new();
    for run in 0..args.repeat.max(1) {
        let started = Instant::now();
        block = match name {
            "point_churn" => jira::point_churn(&data, window),
            "refinement_cost" => jira::refinement_cost(&data, window, calendar.as_ref()),
            "reviewer_responsiveness" => {
            let sub = substrate::Substrate::build(&court, window, Some(&data));
            blocks::reviewer_responsiveness(&court, &sub)
        }
        "flow_efficiency" => {
            let sub = substrate::Substrate::build(&court, window, Some(&data));
            blocks::flow_efficiency(&court, &sub, calendar.as_ref(), window)
        }
            "stale_prs" => {
                let sub = substrate::Substrate::build(&court, window, Some(&data));
                let done = jira::done_keys(&data);
                delivery::stale_prs(&court, &sub, calendar.as_ref(), &done, None, window)
            }
            "delivery_list" => {
                let sub = substrate::Substrate::build(&court, window, Some(&data));
                let done = jira::done_keys(&data);
                delivery::delivery_list(
                    &court,
                    &sub,
                    calendar.as_ref(),
                    window,
                    delivery::STALE_BUSINESS_DAYS,
                    &done,
                    None,
                    "owes",
                )
            }
            "sprint_delivery" => {
                let facts = sprint::SprintFacts::build(&data, &court);
                sprint::sprint_delivery(&court, calendar.as_ref(), &data, &facts)
            }
            "carry_over" => {
                let facts = sprint::SprintFacts::build(&data, &court);
                let delivery = sprint::sprint_delivery(&court, calendar.as_ref(), &data, &facts);
                sprint::carry_over(&court, calendar.as_ref(), &data, &facts, window, Some(&delivery))
            }
            "jira_conformance" => {
                let facts = sprint::SprintFacts::build(&data, &court);
                let carry = sprint::fold_carry_over(
                    &court,
                    calendar.as_ref(),
                    &data,
                    &facts,
                    window,
                );
                let churn = jira::fold_point_churn(&data, window);
                let sub = substrate::Substrate::build(&court, window, Some(&data));
                sprint::conformance(&court, &sub, &data, window, &carry, &churn)
            }
            "waiting_time_decomposition" => {
                let sub = substrate::Substrate::build(&court, window, Some(&data));
                wtd::waiting_time_decomposition(
                    &court,
                    &sub,
                    calendar.as_ref(),
                    &data,
                    window,
                )
            }
            "rework_loops" => {
                let sub = substrate::Substrate::build(&court, window, Some(&data));
                rules::rework_loops(&court, &sub, calendar.as_ref(), window)
            }
            "rebase_waste" => rules::rebase_waste(&court, window),
            "conformance" => {
                let sub = substrate::Substrate::build(&court, window, Some(&data));
                rules::conformance(&court, &sub, calendar.as_ref(), window)
            }
            "review_cost" => {
                let sub = substrate::Substrate::build(&court, window, Some(&data));
                rules::review_cost(&court, &sub, calendar.as_ref(), window)
            }
            "cycle_time" => {
                let sub = substrate::Substrate::build(&court, window, Some(&data));
                rules::cycle_time(&court, &sub, calendar.as_ref(), window)
            }
            "survival" => {
                let sub = substrate::Substrate::build(&court, window, Some(&data));
                survival::time_to_merge(&court, &sub, calendar.as_ref())
            }
            "pr_size" => {
                let sub = substrate::Substrate::build(&court, window, Some(&data));
                let sizes = rules::load_pr_sizes(&mut db)?;
                rules::pr_size(
                    &court,
                    &sub,
                    calendar.as_ref(),
                    window,
                    &sizes,
                    (None, None),
                )
            }
            "time_to_first_review" => {
                blocks::time_to_first_review(&court, calendar.as_ref(), window)
            }
            "worklog_cross_check" => {
                let sub = substrate::Substrate::build(&court, window, Some(&data));
                worklog::worklog_cross_check(
                    &court,
                    &data,
                    &sub,
                    calendar.as_ref(),
                    window,
                )
            }
            "yield" => {
                let sub = substrate::Substrate::build(&court, window, Some(&data));
                yield_block::first_pass_yield(
                    &court,
                    &sub,
                    &data,
                    calendar.as_ref(),
                    window,
                    &Json::Null,
                )
            }
            "comment_tax" => {
                let threads = threads::load(&mut db)?;
                rules::comment_tax(&court, &threads, window)
            }
            "stability" => {
                let sub = substrate::Substrate::build(&court, window, Some(&data));
                jira::stability(&court, &data, &sub, window)
            }
            "sentinel_queue" => {
                let sub = substrate::Substrate::build(&court, window, Some(&data));
                sentinels::sentinel_queue(&court, &sub, calendar.as_ref(), window)
            }
            "sentinel_tail" => {
                let sub = substrate::Substrate::build(&court, window, Some(&data));
                sentinels::sentinel_tail(&court, &sub, calendar.as_ref(), window, None)
            }
            "vacation_blocking" => sentinels::vacation_blocking(&court, calendar.as_ref(), window),
            "stacked_cascade" => stack::metrics(&court, calendar.as_ref(), window),
            "aging" => {
                let sub = substrate::Substrate::build(&court, window, Some(&data));
                aging::rule_thresholds(&court, &sub, calendar.as_ref(), &data, window)
            }
            "legend" => legend::person_legend(&court, &data, window),
            "templates" => {
                let path = args
                    .metrics_file
                    .clone()
                    .ok_or_else(|| String::from("--block templates needs --metrics-file"))?;
                let metrics = payload::load_ordered(&path)?
                    .ok_or_else(|| format!("no metrics at {path}"))?;
                let round_hours = insights::num_or(
                    insights::at(insights::at(&metrics, "review_cost"), "hours_per_round"),
                    24.0,
                );
                Json::Array(suggestions::templates(
                    &metrics,
                    &args.level,
                    round_hours,
                    &court.bots,
                    Some(window),
                    &std::collections::BTreeMap::new(),
                    None,
                ))
            }
            "insights" => {
                let threads = threads::load(&mut db)?;
                let sizes = rules::load_pr_sizes(&mut db)?;
                let sub = substrate::Substrate::build(&court, window, Some(&data));
                let facts = sprint::SprintFacts::build(&data, &court);
                let caps = rules::size_caps(None, None);
                let mut pipeline = insights::run(
                    &court,
                    &sub,
                    calendar.as_ref(),
                    &data,
                    &threads,
                    &sizes,
                    caps,
                    window,
                    &facts,
                    &args.level,
                    &court.bots,
                    &Json::Null,
                );
                pipeline.materialise_rows();
                let mut out = jobject();
                out.set("metrics", pipeline.metrics)
                    .set("suggestions", Json::Array(pipeline.suggestions))
                    .set("at_stake", pipeline.at_stake);
                out
            }
            "jira" => jira::summary(&data),
            "rework" => {
                let sub = substrate::Substrate::build(&court, window, Some(&data));
                jira::rework(&court, &data, &sub, calendar.as_ref())
            }
            other => return Err(format!("unknown or unported block {other}")),
        };
        let elapsed = started.elapsed().as_secs_f64();
        seconds.push(elapsed);
        if args.timing && run > 0 {
            eprintln!("run {run} {elapsed:.4}s");
        }
    }
    let emit_started = Instant::now();
    emit(&block)?;
    let emit_seconds = emit_started.elapsed().as_secs_f64();
    if args.timing {
        eprintln!("emit                {emit_seconds:7.3}s");
    }
    if args.timing {
        let mut sorted = seconds.clone();
        sorted.sort_by(|left, right| left.partial_cmp(right).unwrap());
        eprintln!(
            "block {name}: median {:.4}s over {} runs (run 0 includes lazy state)",
            sorted[sorted.len() / 2],
            seconds.len()
        );
    }
    Ok(())
}

/// Every ported block, reading one shared substrate. This is the aggregate the
/// per-block ratios cannot show: the Python pays the same interval walk once per
/// block, this pays it once.
fn all_blocks(args: &Args) -> Result<(), String> {
    let load_started = Instant::now();
    let (court, calendar) = court(args)?;
    let window = metrics::window_for(&court, args.days, None);
    let mut db = Duckdb::open_read_only(&args.store)?;
    let data = jira::load(&mut db, &court)?;
    let threads = threads::load(&mut db)?;
    let sizes = rules::load_pr_sizes(&mut db)?;
    let load_seconds = load_started.elapsed().as_secs_f64();

    let sub_started = Instant::now();
    let sub = substrate::Substrate::build(&court, window, Some(&data));
    let sub_seconds = sub_started.elapsed().as_secs_f64();

    let mut total = 0.0;
    let run = |name: &str, started: Instant, seconds: &mut f64| {
        let elapsed = started.elapsed().as_secs_f64();
        *seconds += elapsed;
        eprintln!("{name:28} {elapsed:8.4}s");
    };
    // point_churn and refinement_cost stay in Python: at 1-4 ms the constant
    // per-call overhead is the whole signal, and a Rust fold there is slower
    // than the Python one. A hybrid is the honest result, not a failure.
    let mut block_seconds = 0.0;
    let started = Instant::now();
    let responsiveness = blocks::reviewer_responsiveness(&court, &sub);
    run("reviewer_responsiveness", started, &mut block_seconds);
    let started = Instant::now();
    let flow = blocks::flow_efficiency(&court, &sub, calendar.as_ref(), window);
    run("flow_efficiency", started, &mut block_seconds);
    let started = Instant::now();
    let done = jira::done_keys(&data);
    let stale = delivery::stale_prs(&court, &sub, calendar.as_ref(), &done, None, window);
    run("stale_prs", started, &mut block_seconds);
    let started = Instant::now();
    let decomposition =
        wtd::waiting_time_decomposition(&court, &sub, calendar.as_ref(), &data, window);
    run("waiting_time_decomposition", started, &mut block_seconds);
    let started = Instant::now();
    let facts_started = Instant::now();
    let sprint_facts = sprint::SprintFacts::build(&data, &court);
    run("sprint_outcomes", facts_started, &mut block_seconds);
    let _ = started;
    let started = Instant::now();
    let delivery = sprint::sprint_delivery(&court, calendar.as_ref(), &data, &sprint_facts);
    run("sprint_delivery", started, &mut block_seconds);
    let started = Instant::now();
    let carry = sprint::carry_over(
        &court,
        calendar.as_ref(),
        &data,
        &sprint_facts,
        window,
        Some(&delivery),
    );
    run("carry_over", started, &mut block_seconds);
    let started = Instant::now();
    let _churn = jira::point_churn(&data, window);
    run("point_churn", started, &mut block_seconds);
    let churn_fold = jira::fold_point_churn(&data, window);
    let started = Instant::now();
    let carry_fold = sprint::fold_carry_over(
        &court,
        calendar.as_ref(),
        &data,
        &sprint_facts,
        window,
    );
    let conformance = sprint::conformance(&court, &sub, &data, window, &carry_fold, &churn_fold);
    run("jira_conformance", started, &mut block_seconds);
    // The per-PR facts the rules blocks share: one scan per PR, paid once.
    let started = Instant::now();
    let _ = sub.facts_for(&court, calendar.as_ref());
    run("facts (per PR)", started, &mut block_seconds);
    let started = Instant::now();
    let first_review = blocks::time_to_first_review(&court, calendar.as_ref(), window);
    run("time_to_first_review", started, &mut block_seconds);
    let started = Instant::now();
    let rework = rules::rework_loops(&court, &sub, calendar.as_ref(), window);
    run("rework_loops", started, &mut block_seconds);
    let started = Instant::now();
    let rebase = rules::rebase_waste(&court, window);
    run("rebase_waste", started, &mut block_seconds);
    let started = Instant::now();
    let approval_conformance = rules::conformance(&court, &sub, calendar.as_ref(), window);
    run("conformance", started, &mut block_seconds);
    let started = Instant::now();
    let tax = rules::comment_tax(&court, &threads, window);
    run("comment_tax", started, &mut block_seconds);
    let started = Instant::now();
    let cost = rules::review_cost(&court, &sub, calendar.as_ref(), window);
    run("review_cost", started, &mut block_seconds);
    let started = Instant::now();
    let cycle = rules::cycle_time(&court, &sub, calendar.as_ref(), window);
    run("cycle_time", started, &mut block_seconds);
    let started = Instant::now();
    let survival_block = survival::time_to_merge(&court, &sub, calendar.as_ref());
    run("survival", started, &mut block_seconds);
    let started = Instant::now();
    let size_block = rules::pr_size(
        &court,
        &sub,
        calendar.as_ref(),
        window,
        &sizes,
        (None, None),
    );
    run("pr_size", started, &mut block_seconds);
    let started = Instant::now();
    let yield_block_json = yield_block::first_pass_yield(
        &court,
        &sub,
        &data,
        calendar.as_ref(),
        window,
        &Json::Null,
    );
    run("yield", started, &mut block_seconds);
    let started = Instant::now();
    let worklog = worklog::worklog_cross_check(
        &court,
        &data,
        &sub,
        calendar.as_ref(),
        window,
    );
    run("worklog_cross_check", started, &mut block_seconds);
    // The keys this port added last: the ticket aggregates, the sentinel
    // clocks, the stack DAG and the aging thresholds. `aging` and `rework`
    // share the substrate's store-wide cycle map, so the second one is cheap.
    let started = Instant::now();
    let thresholds = aging::rule_thresholds(&court, &sub, calendar.as_ref(), &data, window);
    run("aging", started, &mut block_seconds);
    let started = Instant::now();
    let stability_block = jira::stability(&court, &data, &sub, window);
    run("stability", started, &mut block_seconds);
    let started = Instant::now();
    let stack_block = stack::metrics(&court, calendar.as_ref(), window);
    run("stacked_cascade", started, &mut block_seconds);
    let started = Instant::now();
    let queue = sentinels::sentinel_queue(&court, &sub, calendar.as_ref(), window);
    run("sentinel_queue", started, &mut block_seconds);
    let started = Instant::now();
    let tail = sentinels::sentinel_tail(
        &court,
        &sub,
        calendar.as_ref(),
        window,
        thresholds.get("sentinel_tail"),
    );
    run("sentinel_tail", started, &mut block_seconds);
    let started = Instant::now();
    let vacations = sentinels::vacation_blocking(&court, calendar.as_ref(), window);
    run("vacation_blocking", started, &mut block_seconds);
    let started = Instant::now();
    let rework_block = jira::rework(&court, &data, &sub, calendar.as_ref());
    run("rework", started, &mut block_seconds);
    let started = Instant::now();
    let legend_block = legend::person_legend(&court, &data, window);
    run("legend", started, &mut block_seconds);
    total += block_seconds;

    eprintln!("{:-<28} {:>8}", "", "--------");
    eprintln!("{}{:8.4}s", "blocks (shared substrate)   ", block_seconds);
    eprintln!("{}{:8.4}s", "substrate build             ", sub_seconds);
    eprintln!("{}{:8.4}s", "court + jira load           ", load_seconds);
    eprintln!("{}{:8.4}s", "blocks + substrate          ", total + sub_seconds);

    let mut out = jobject();
    out.set("reviewer_responsiveness", responsiveness)
        .set("flow_efficiency", flow)
        .set("stale_prs", stale)
        .set("waiting_time_decomposition", decomposition)
        .set("sprint_delivery", delivery)
        .set("carry_over", carry)
        .set("jira_conformance", conformance)
        .set("time_to_first_review", first_review)
        .set("rework_loops", rework)
        .set("rebase_waste", rebase)
        .set("conformance", approval_conformance)
        .set("comment_tax", tax)
        .set("review_cost", cost)
        .set("cycle_time", cycle)
        .set("survival", survival_block)
        .set("pr_size", size_block)
        .set("yield", yield_block_json)
        .set("worklog_cross_check", worklog)
        .set("aging", thresholds)
        .set("stability", stability_block)
        .set("stacked_cascade", stack_block)
        .set("sentinel_queue", queue)
        .set("sentinel_tail", tail)
        .set("vacation_blocking", vacations)
        .set("rework", rework_block)
        .set("legend", legend_block)
        .set("jira", jira::summary(&data));
    let emit_started = Instant::now();
    emit(&out)?;
    eprintln!(
        "emit                          {:5.3}s",
        emit_started.elapsed().as_secs_f64()
    );
    Ok(())
}

fn calendar_id(args: &Args) -> Result<(), String> {
    match calendar_for(args)? {
        Some(calendar) => {
            println!("{}", calendar.calendar_id());
            println!("{}", calendar.describe());
            Ok(())
        }
        None => Err(String::from("no calendar configured")),
    }
}

fn check_calendar(args: &Args) -> Result<(), String> {
    let (court, calendar) = court(args)?;
    let calendar = calendar.ok_or_else(|| String::from("no calendar configured"))?;
    let (mismatches, worst) = calendar.check_day_index(20_000);
    println!(
        "day table vs day walk: {mismatches} mismatches over 20,000 random spans (worst {worst:e} h); {} intervals at snapshot {}",
        court.intervals.len(),
        metrics::iso(court.snapshot)
    );
    if mismatches == 0 {
        Ok(())
    } else {
        Err(format!("{mismatches} calendar mismatches"))
    }
}

/// Print one PR's intervals at full float precision, to settle a rounding
/// difference against the Python term by term.
fn debug_pr(args: &Args, object_id: &str) -> Result<(), String> {
    let (court, _calendar) = court(args)?;
    for state in &court.prs {
        if state.pr.object_id != object_id {
            continue;
        }
        for interval in court.intervals_of(state) {
            println!(
                "{} {} {:.17} {}",
                metrics::iso(interval.start),
                metrics::iso(interval.end),
                interval.hours(),
                interval.phase
            );
        }
        let elapsed: f64 = court.intervals_of(state).iter().map(|i| i.hours()).sum();
        let active: f64 = court
            .intervals_of(state)
            .iter()
            .filter(|i| i.phase == "active" || i.phase == "rebasing")
            .map(|i| i.hours())
            .sum();
        let working = active + 17.0 * 0.5;
        println!("elapsed {elapsed:.17} active {active:.17} working {working:.17} ratio {:.17}", working / elapsed);
    }
    Ok(())
}

fn json_body(args: &Args) -> Result<(), String> {
    let started = Instant::now();
    let (court, calendar) = court(args)?;
    let load_seconds = started.elapsed().as_secs_f64();
    let mut db = Duckdb::open_read_only(&args.store)?;
    let now = match &args.now {
        Some(now) => now.clone(),
        None => metrics::iso(chrono::Utc::now().timestamp_micros()),
    };
    let options = payload::Options {
        tenant: args.tenant.clone(),
        level: args.level.clone(),
        days: args.days,
        now,
        service_root: args.service_root.clone(),
        data_dir: args.data_dir.clone(),
        calendar_config: None,
        repo: args.repo.clone(),
        caps: (None, None),
    };
    // A warm run is a second request in this process: the reconstructed court
    // stays in memory, the request-dependent blocks are rebuilt. That is the
    // same split the Python's per-store bundle cache gives it. The body is
    // written as it is built, so every run before the last writes to the sink
    // (build cost) and the last one streams to stdout (build + emit).
    let inputs_started = Instant::now();
    let inputs = payload::Inputs::load(&mut db, &court)?;
    let inputs_seconds = inputs_started.elapsed().as_secs_f64();
    let repeat = args.repeat.max(1);
    let stdout = std::io::stdout();
    let mut timed = TimedWriter::new(stdout.lock());
    let mut writer = std::io::BufWriter::with_capacity(1 << 20, &mut timed);
    let mut payload_seconds = 0.0;
    let mut stream_seconds = 0.0;
    let mut built = None;
    for run in 0..repeat {
        let last = run + 1 == repeat;
        let build_started = Instant::now();
        let result = if last {
            let mut out = json::Out::new(&mut writer);
            payload::build(
                &mut out,
                &court,
                calendar.as_ref(),
                &inputs,
                &options,
                &args.store,
            )
        } else {
            let mut out = json::Out::new(std::io::sink());
            payload::build(
                &mut out,
                &court,
                calendar.as_ref(),
                &inputs,
                &options,
                &args.store,
            )
        };
        let elapsed = build_started.elapsed().as_secs_f64();
        built = Some(result?);
        if last {
            stream_seconds = elapsed;
        } else {
            payload_seconds = elapsed;
        }
        if args.timing && run > 0 {
            eprintln!("warm request {run}      {elapsed:7.3}s");
        }
    }
    writer
        .write_all(b"\n")
        .map_err(|error| error.to_string())?;
    writer.flush().map_err(|error| error.to_string())?;
    drop(writer);
    let emit_seconds = timed.elapsed.as_secs_f64();
    let built = built.ok_or_else(|| String::from("no payload built"))?;
    if args.timing {
        eprintln!("court load          {load_seconds:7.3}s");
        eprintln!("store inputs        {inputs_seconds:7.3}s");
        if repeat > 1 {
            eprintln!("payload blocks      {payload_seconds:7.3}s   (sink, build only)");
        }
        eprintln!("stream + emit       {stream_seconds:7.3}s");
        eprintln!("emit                {emit_seconds:7.3}s   (writer calls + flush)");
        eprintln!("cold (process)      {:7.3}s", started.elapsed().as_secs_f64());
    }
    if !built.missing.is_empty() {
        return Err(format!(
            "body is INCOMPLETE: not ported yet: {}",
            built.missing.join(", ")
        ));
    }
    Ok(())
}

fn main() -> ExitCode {
    let args = match parse_args() {
        Ok(args) => args,
        Err(err) => {
            eprintln!("{err}");
            return ExitCode::from(2);
        }
    };
    let result = if args.probe {
        probe(&args)
    } else if args.load_only {
        load_only(&args)
    } else if args.check_calendar {
        check_calendar(&args)
    } else if args.calendar_id {
        calendar_id(&args)
    } else if args.court_dump {
        court_dump(&args)
    } else if let Some(object_id) = args.debug_pr.clone() {
        debug_pr(&args, &object_id)
    } else if args.blocks {
        all_blocks(&args)
    } else if let Some(name) = args.block.clone() {
        one_block(&args, &name)
    } else if args.json {
        json_body(&args)
    } else {
        Err(String::from(
            "nothing to do: pass --probe, --load, --court-dump, --blocks, --block or --json",
        ))
    };
    match result {
        Ok(()) => ExitCode::SUCCESS,
        Err(err) => {
            eprintln!("{err}");
            ExitCode::FAILURE
        }
    }
}
