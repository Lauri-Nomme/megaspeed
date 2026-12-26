//! prd/104: which forges built this store, and what each run measured.
//!
//! `analysis.ballcourt.load`'s `sources` / `source_facts` block: one GROUP BY
//! over `ingest_runs`. The phase-2 counters are additive, so an older store
//! does not have them; the schema is asked first and only the present columns
//! are selected (an unconditional select made the whole query fail there, and
//! the caveats this exists for vanished exactly where they matter).

use std::collections::HashMap;

use crate::duck::{Col, Duckdb};
use crate::json::*;
use crate::metrics;

pub struct SourceFacts {
    pub sources: Vec<String>,
    /// source -> the facts the run measured (the payload's shape).
    pub facts: HashMap<String, Json>,
}

pub fn load(db: &mut Duckdb) -> Result<SourceFacts, String> {
    // The C API wrapper builds the SQL text directly; the column probe is one
    // information_schema read with the table name inlined from a constant.
    let counters = {
        let mut query = db.query(
            "select column_name from information_schema.columns \
             where table_schema = 'main' and table_name = 'ingest_runs'",
            &[Col::Text],
        )?;
        let mut found = false;
        while let Some(row) = query.next() {
            if row[0].text() == "pushes_without_dismissal" {
                found = true;
            }
        }
        found
    };
    let mut out = SourceFacts {
        sources: Vec::new(),
        facts: HashMap::new(),
    };
    // `case ... then 1 else 0 end` is INTEGER and `sum(...)` is HUGEINT; the
    // reader's `Col::Int` reads an i64, so both are cast to BIGINT here. The
    // un-cast INTEGER read the neighbouring 4 bytes on every read, which read
    // as `true` on a store whose only run had no dismissal setting (found by
    // tests/test_rust_large_fixture.py, docs/port-review.md §6.6).
    let sql = if counters {
        "select source, epoch_us(max(as_of)) as last_as_of, \
         sum(pushes_without_dismissal) as pushes_without_dismissal, \
         cast(max(case when dismissal_setting_unknown then 1 else 0 end) as bigint) as unknown, \
         cast(sum(case when pushes_without_dismissal is not null then 1 else 0 end) as bigint) as measured_runs, \
         count(*) as runs from ingest_runs group by source order by source"
    } else {
        "select source, epoch_us(max(as_of)) as last_as_of, \
         count(*) as runs from ingest_runs group by source order by source"
    };
    let types: &[Col] = if counters {
        &[Col::Text, Col::Int, Col::Int, Col::Int, Col::Int, Col::Int]
    } else {
        &[Col::Text, Col::Int, Col::Int]
    };
    let mut query = match db.query(sql, types) {
        Ok(query) => query,
        // a store predating `ingest_runs`: no sources, no facts
        Err(_) => return Ok(out),
    };
    while let Some(row) = query.next() {
        let source = row[0].text();
        if source.is_empty() {
            continue;
        }
        out.sources.push(source.clone());
        let mut fact = jobject();
        let last = row[1].opt_int();
        fact.set(
            "last_as_of",
            match last {
                Some(micros) => jopt_str(Some(metrics::iso(micros))),
                None => Json::Null,
            },
        );
        if counters {
            fact.set(
                "pushes_without_dismissal",
                jopt_int(row[2].opt_int()),
            )
            .set("dismissal_setting_unknown", Json::from(row[3].int() != 0))
            .set("measured_runs", Json::from(row[4].int()))
            .set("runs", Json::from(row[5].int()));
        } else {
            fact.set("pushes_without_dismissal", Json::Null)
                .set("dismissal_setting_unknown", Json::from(false))
                .set("measured_runs", Json::from(0i64))
                .set("runs", Json::from(row[2].int()));
        }
        out.facts.insert(source, fact);
    }
    Ok(out)
}
