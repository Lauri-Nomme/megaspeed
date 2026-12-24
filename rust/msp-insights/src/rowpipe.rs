//! The push row pipeline: typed items, bounded sinks, emit at the cap.
//!
//! The old shape built every metric's full drill-down list as `Json` and then
//! threw away ~90 % of it in `cap_drill_down`. This module keeps the same
//! selection semantics but never holds the list: a producer feeds typed items
//! into sinks, the sinks retain only what a rendered prefix can need, and the
//! emit step writes the survivors straight through `json::Out`.
//!
//! Step 1 wires only `reviewer_responsiveness`; other metrics still use the
//! value pass until their producers are migrated (docs/row-pipeline.md).
//!
//! The three invariants from the reference (`analysis/rules.py` v0.57.1) live
//! here, in one place:
//!
//! * selection is `(not affected, -impact)` ascending, ties broken by the
//!   total wire key (the reference keeps the earliest row in the drill-sorted
//!   list, whose order for equal selection keys is exactly the wire key);
//! * the wire order is `(-hours, not affected, id, person)`, total;
//! * totals are counted over the full stream, never over the survivors.

use std::cmp::Ordering;
use std::collections::{BTreeMap, BTreeSet, BinaryHeap};
use std::io;

use crate::json::{Json, JsonSet, Out};
use crate::metrics::iso;
use crate::model::Pr;

/// What a sink says about one item: keep feeding it (`Continue`), or do not
/// retain this item (`Enough`). It is a retention signal, not a traversal
/// signal — an already-attached aggregate sink wants every item, so a producer
/// never stops on `Enough`.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Flow {
    Continue,
    Enough,
}

pub trait Sink {
    fn feed(&mut self, item: &Item<'_>) -> Flow;

    /// Aggregates answer `true`: they need every item, so a producer's scan
    /// always runs to completion. Nothing reads it in step 1 because the one
    /// streamed metric always attaches its count sink; it is the contract a
    /// future producer reads before it considers stopping.
    #[allow(dead_code)]
    fn wants_all(&self) -> bool {
        true
    }
}

/// The page's selection key: `(not affected, -impact)` ascending.
#[derive(Clone, Copy, Debug)]
pub struct RenderKey {
    pub affected: bool,
    pub impact: f64,
}

impl RenderKey {
    pub fn cmp(&self, other: &RenderKey) -> Ordering {
        (!self.affected)
            .cmp(&(!other.affected))
            .then(
                other
                    .impact
                    .partial_cmp(&self.impact)
                    .unwrap_or(Ordering::Equal),
            )
    }
}

/// The wire key: `(-hours, not affected, id, person)` ascending. Total: the
/// `person` term is the last resort for a per-(person, PR) row.
#[derive(Clone, Copy, Debug)]
pub struct DrillKey<'a> {
    pub hours: f64,
    pub affected: bool,
    pub id: &'a str,
    pub person: &'a str,
}

impl DrillKey<'_> {
    pub fn cmp(&self, other: &DrillKey<'_>) -> Ordering {
        other
            .hours
            .partial_cmp(&self.hours)
            .unwrap_or(Ordering::Equal)
            .then((!self.affected).cmp(&(!other.affected)))
            .then(self.id.cmp(other.id))
            .then(self.person.cmp(other.person))
    }
}

/// The scope a row belongs to, as a rule's `scope` names it. Step 1 uses
/// `Person`; `Team` and `Sprint` are the other two shapes the design names.
#[allow(dead_code)]
#[derive(Clone, Copy, Debug)]
pub enum Scope<'a> {
    Team,
    Person(&'a str),
    Sprint(&'a str),
}

impl Scope<'_> {
    /// The reference's `rows_scopes` key (`"person:x"`), or `None` for team.
    pub fn key(&self) -> Option<String> {
        match self {
            Scope::Team => None,
            Scope::Person(person) => Some(format!("person:{person}")),
            Scope::Sprint(sprint) => Some(format!("sprint:{sprint}")),
        }
    }
}

/// The typed body of a `reviewer_responsiveness` row: everything the wire row
/// carries beyond the keys. It borrows the PR and the folded episode; only a
/// retained row clones.
pub struct ReviewBody<'a> {
    pub pr: &'a Pr,
    pub waits: i64,
    pub required_hours: f64,
    pub unrequired_hours: f64,
    pub unrequired: bool,
    pub longest_hours: f64,
    pub first_ts: i64,
    pub last_ts: i64,
}

/// One drill-down item: the row's data plus the keys, computed once by the
/// producer (never once per comparison).
pub struct Item<'a> {
    pub render: RenderKey,
    pub drill: DrillKey<'a>,
    pub scope: Scope<'a>,
    pub body: ReviewBody<'a>,
}

/// A row a sink retained, owning everything it needs to be emitted later.
pub struct KeptReview {
    render: RenderKey,
    hours: f64,
    affected: bool,
    id: String,
    person: String,
    object_id: String,
    repo: String,
    number: i64,
    tickets: Vec<String>,
    state: String,
    waits: i64,
    required_hours: f64,
    unrequired_hours: f64,
    unrequired: bool,
    longest_hours: f64,
    from_ts: String,
    to_ts: String,
}

impl KeptReview {
    fn from(item: &Item<'_>) -> KeptReview {
        let pr = item.body.pr;
        KeptReview {
            render: item.render,
            hours: item.drill.hours,
            affected: item.drill.affected,
            id: item.drill.id.to_string(),
            person: item.drill.person.to_string(),
            object_id: pr.object_id.clone(),
            repo: pr.repo.clone(),
            number: pr.pr_id,
            tickets: pr.ticket_keys.clone(),
            state: if pr.closed_ts.is_some() {
                pr.state.clone()
            } else {
                String::from("open")
            },
            waits: item.body.waits,
            required_hours: item.body.required_hours,
            unrequired_hours: item.body.unrequired_hours,
            unrequired: item.body.unrequired,
            longest_hours: item.body.longest_hours,
            from_ts: iso(item.body.first_ts),
            to_ts: iso(item.body.last_ts),
        }
    }

    fn drill(&self) -> DrillKey<'_> {
        DrillKey {
            hours: self.hours,
            affected: self.affected,
            id: &self.id,
            person: &self.person,
        }
    }

    fn identity(&self) -> (&str, &str) {
        (&self.object_id, &self.person)
    }

    /// Compare a retained row with a candidate without materialising the
    /// candidate (the common case is a rejected item).
    fn cmp_item(&self, item: &Item<'_>) -> Ordering {
        self.render
            .cmp(&item.render)
            .then(self.drill().cmp(&item.drill))
    }

    fn write<W: io::Write>(&self, out: &mut Out<W>) -> io::Result<()> {
        out.begin_object()?;
        out.key("kind")?.string("pr")?;
        out.key("object_id")?.string(&self.object_id)?;
        out.key("repo")?.string(&self.repo)?;
        out.key("number")?.int(self.number)?;
        out.key("id")?.string(&self.id)?;
        out.key("tickets")?.begin_array()?;
        for ticket in &self.tickets {
            out.string(ticket)?;
        }
        out.end_array()?;
        out.key("state")?.string(&self.state)?;
        out.key("person")?.string(&self.person)?;
        out.key("ball")?.string(crate::model::REVIEW)?;
        out.key("hours")?.number(self.hours)?;
        out.key("waits")?.int(self.waits)?;
        out.key("required_hours")?.number(self.required_hours)?;
        out.key("unrequired_hours")?.number(self.unrequired_hours)?;
        out.key("unrequired")?.bool(self.unrequired)?;
        out.key("longest_hours")?.number(self.longest_hours)?;
        out.key("from_ts")?.string(&self.from_ts)?;
        out.key("to_ts")?.string(&self.to_ts)?;
        out.key("affected")?.bool(self.affected)?;
        out.end_object()?;
        Ok(())
    }

    fn to_json(&self) -> Json {
        let mut out = crate::json::jobject();
        out.set("kind", Json::from("pr"))
            .set("object_id", Json::from(self.object_id.clone()))
            .set("repo", Json::from(self.repo.clone()))
            .set("number", Json::from(self.number))
            .set("id", Json::from(self.id.clone()))
            .set(
                "tickets",
                Json::Array(self.tickets.iter().cloned().map(Json::from).collect()),
            )
            .set("state", Json::from(self.state.clone()))
            .set("person", Json::from(self.person.clone()))
            .set("ball", Json::from(crate::model::REVIEW))
            .set("hours", Json::from(self.hours))
            .set("waits", Json::from(self.waits))
            .set("required_hours", Json::from(self.required_hours))
            .set("unrequired_hours", Json::from(self.unrequired_hours))
            .set("unrequired", Json::from(self.unrequired))
            .set("longest_hours", Json::from(self.longest_hours))
            .set("from_ts", Json::from(self.from_ts.clone()))
            .set("to_ts", Json::from(self.to_ts.clone()))
            .set("affected", Json::from(self.affected));
        out
    }
}

impl PartialEq for KeptReview {
    fn eq(&self, other: &KeptReview) -> bool {
        self.cmp(other) == Ordering::Equal
    }
}

impl Eq for KeptReview {}

impl PartialOrd for KeptReview {
    fn partial_cmp(&self, other: &KeptReview) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

/// Ascending selection order: `BinaryHeap`'s greatest element is the worst row,
/// which is the one a new item competes with.
impl Ord for KeptReview {
    fn cmp(&self, other: &KeptReview) -> Ordering {
        self.render
            .cmp(&other.render)
            .then(self.drill().cmp(&other.drill()))
    }
}

/// Counts over the whole stream (never over the survivors).
#[derive(Default)]
pub struct AggregateSink {
    pub n: i64,
    pub affected: i64,
}

impl Sink for AggregateSink {
    fn feed(&mut self, item: &Item<'_>) -> Flow {
        self.n += 1;
        if item.render.affected {
            self.affected += 1;
        }
        Flow::Continue
    }

    fn wants_all(&self) -> bool {
        true
    }
}

/// The team-wide totals plus the same totals for every scope seen.
#[derive(Default)]
pub struct CountSink {
    pub total: AggregateSink,
    pub scopes: BTreeMap<String, AggregateSink>,
}

impl Sink for CountSink {
    fn feed(&mut self, item: &Item<'_>) -> Flow {
        self.total.feed(item);
        if let Some(key) = item.scope.key() {
            self.scopes.entry(key).or_default().feed(item);
        }
        Flow::Continue
    }

    fn wants_all(&self) -> bool {
        true
    }
}

/// The team-scope drill: a bounded heap under the selection key.
pub struct TopKSink {
    cap: usize,
    heap: BinaryHeap<KeptReview>,
}

impl TopKSink {
    pub fn new(cap: usize) -> TopKSink {
        TopKSink {
            cap,
            heap: BinaryHeap::new(),
        }
    }

    pub fn rows(&self) -> impl Iterator<Item = &KeptReview> {
        self.heap.iter()
    }

}

impl Sink for TopKSink {
    fn feed(&mut self, item: &Item<'_>) -> Flow {
        if self.cap == 0 {
            return Flow::Enough;
        }
        if self.heap.len() < self.cap {
            self.heap.push(KeptReview::from(item));
            return Flow::Continue;
        }
        let worst = self.heap.peek().expect("a full heap is not empty");
        match worst.cmp_item(item) {
            // A new row that outranks the worst replaces it. A tie keeps the
            // earlier row, which is what the reference's stable prefix does.
            Ordering::Greater => {
                self.heap.pop();
                self.heap.push(KeptReview::from(item));
                Flow::Continue
            }
            Ordering::Equal | Ordering::Less => Flow::Enough,
        }
    }

    fn wants_all(&self) -> bool {
        false
    }
}

/// One bounded heap per scope seen on the way; the emit step reads only the
/// scopes a suggestion names, so the rest are bounded, not unbounded.
pub struct TopKPerScopeSink {
    cap: usize,
    heaps: BTreeMap<String, TopKSink>,
}

impl TopKPerScopeSink {
    pub fn new(cap: usize) -> TopKPerScopeSink {
        TopKPerScopeSink {
            cap,
            heaps: BTreeMap::new(),
        }
    }

    pub fn get(&self, key: &str) -> Option<&TopKSink> {
        self.heaps.get(key)
    }

}

impl Sink for TopKPerScopeSink {
    fn feed(&mut self, item: &Item<'_>) -> Flow {
        match item.scope.key() {
            Some(key) => self
                .heaps
                .entry(key)
                .or_insert_with(|| TopKSink::new(self.cap))
                .feed(item),
            None => Flow::Continue,
        }
    }

    fn wants_all(&self) -> bool {
        false
    }
}

/// The registered sinks for one metric, fed one item at a time.
pub struct RowSet {
    pub team: TopKSink,
    pub per_scope: TopKPerScopeSink,
    pub counts: CountSink,
}

impl RowSet {
    pub fn new(cap: usize) -> RowSet {
        RowSet {
            team: TopKSink::new(cap),
            per_scope: TopKPerScopeSink::new(cap),
            counts: CountSink::default(),
        }
    }

    /// Feed every registered sink. The result is `Enough` only when every sink
    /// refuses retention; the count sink never does, so the scan always runs to
    /// the end.
    pub fn feed(&mut self, item: &Item<'_>) -> Flow {
        let team = self.team.feed(item);
        let scoped = self.per_scope.feed(item);
        let counted = self.counts.feed(item);
        if team == Flow::Enough && scoped == Flow::Enough && counted == Flow::Enough {
            Flow::Enough
        } else {
            Flow::Continue
        }
    }

    /// The kept set: the team prefix union every named scope's prefix, in wire
    /// order. `names` are the `rows_scopes` keys a suggestion actually drills
    /// into; an unnamed scope's heap never reaches the wire.
    fn kept(&self, names: Option<&BTreeSet<String>>) -> Vec<&KeptReview> {
        fn keep<'a>(
            kept: &mut Vec<&'a KeptReview>,
            seen: &mut BTreeSet<(String, String)>,
            row: &'a KeptReview,
        ) {
            let (object_id, person) = row.identity();
            if seen.insert((object_id.to_string(), person.to_string())) {
                kept.push(row);
            }
        }
        let mut seen: BTreeSet<(String, String)> = BTreeSet::new();
        let mut kept: Vec<&KeptReview> = Vec::new();
        for row in self.team.rows() {
            keep(&mut kept, &mut seen, row);
        }
        if let Some(names) = names {
            for name in names {
                if let Some(heap) = self.per_scope.get(name) {
                    for row in heap.rows() {
                        keep(&mut kept, &mut seen, row);
                    }
                }
            }
        }
        // The reference re-sorts the survivors by their position in the
        // drill-sorted list, i.e. by the wire key -- not by the selection key.
        kept.sort_by(|left, right| left.drill().cmp(&right.drill()));
        kept
    }

    fn named_scopes<'a>(&'a self, names: Option<&'a BTreeSet<String>>) -> Vec<(&'a String, &'a AggregateSink)> {
        let mut scopes: Vec<(&String, &AggregateSink)> = Vec::new();
        if let Some(names) = names {
            for name in names {
                if let Some(counts) = self.counts.scopes.get(name) {
                    if counts.n > 0 {
                        scopes.push((name, counts));
                    }
                }
            }
        }
        scopes
    }

    /// Write the rows block: totals, the kept rows, and the named scope counts.
    /// Keys are written inside the caller's `metrics.<name>` object.
    pub fn write<W: io::Write>(
        &self,
        out: &mut Out<W>,
        names: Option<&BTreeSet<String>>,
    ) -> io::Result<()> {
        let total = self.counts.total.n;
        if total == 0 {
            // The reference skips an empty row list entirely in cap_drill_down,
            // leaving the block's own empty array and no totals.
            out.key("rows")?.begin_array()?.end_array()?;
            return Ok(());
        }
        out.key("rows_total")?.int(total)?;
        out.key("rows_affected")?
            .int(self.counts.total.affected)?;
        out.key("rows")?.begin_array()?;
        for row in self.kept(names) {
            row.write(out)?;
        }
        out.end_array()?;
        let scopes = self.named_scopes(names);
        if !scopes.is_empty() {
            out.key("rows_scopes")?.begin_object()?;
            for (name, counts) in scopes {
                out.key(name)?
                    .begin_object()?
                    .key("total")?
                    .int(counts.n)?
                    .key("affected")?
                    .int(counts.affected)?
                    .end_object()?;
            }
            out.end_object()?;
        }
        Ok(())
    }

    /// The same values as `write`, materialised (used by `--block insights`,
    /// which prints one JSON value rather than streaming a body).
    pub fn to_json(&self, names: Option<&BTreeSet<String>>) -> Json {
        let mut out = crate::json::jobject();
        let total = self.counts.total.n;
        if total == 0 {
            out.set("rows", Json::Array(Vec::new()));
            return out;
        }
        out.set("rows_total", Json::from(total))
            .set("rows_affected", Json::from(self.counts.total.affected))
            .set(
                "rows",
                Json::Array(self.kept(names).iter().map(|row| row.to_json()).collect()),
            );
        let scopes = self.named_scopes(names);
        if !scopes.is_empty() {
            let mut block = crate::json::jobject();
            for (name, counts) in scopes {
                let mut entry = crate::json::jobject();
                entry
                    .set("total", Json::from(counts.n))
                    .set("affected", Json::from(counts.affected));
                block.set(name, entry);
            }
            out.set("rows_scopes", block);
        }
        out
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn pr(object_id: &str, number: i64) -> Pr {
        Pr {
            object_id: object_id.to_string(),
            repo: String::from("demo/widget"),
            pr_id: number,
            ticket_keys: vec![format!("DEMO-{number}")],
            actor: String::from("author"),
            state: String::from("merged"),
            created_ts: 0,
            closed_ts: Some(1),
            source_ref: None,
            target_ref: None,
            lines_added: None,
            lines_removed: None,
        }
    }

    fn feed(
        rows: &mut RowSet,
        pr: &Pr,
        id: String,
        person: &str,
        hours: f64,
        affected: bool,
    ) {
        let item = Item {
            render: RenderKey {
                affected,
                impact: hours,
            },
            drill: DrillKey {
                hours,
                affected,
                id: &id,
                person,
            },
            scope: Scope::Person(person),
            body: ReviewBody {
                pr,
                waits: 1,
                required_hours: hours,
                unrequired_hours: 0.0,
                unrequired: false,
                longest_hours: hours,
                first_ts: 0,
                last_ts: 1,
            },
        };
        rows.feed(&item);
    }

    /// The kept set is the team prefix union each *named* scope's prefix, in
    /// wire order: a row outside the team's top 2 is still emitted for its own
    /// person, and an unnamed scope contributes nothing.
    #[test]
    fn kept_set_is_the_union_of_named_scope_heaps() {
        let prs: Vec<Pr> = (0..5).map(|n| pr(&format!("PR:{n}"), n)).collect();
        let mut rows = RowSet::new(2);
        let plan = [
            (0usize, "p1", 10.0, true),
            (1, "p1", 9.0, false),
            (2, "p2", 8.0, false),
            (3, "p2", 7.0, false),
            (4, "p1", 6.0, false),
        ];
        for (n, person, hours, affected) in plan {
            let id = format!("widget#{n}");
            feed(&mut rows, &prs[n], id, person, hours, affected);
        }

        let team_only = rows.to_json(None);
        let ids = |value: &Json| -> Vec<String> {
            value["rows"]
                .as_array()
                .unwrap()
                .iter()
                .map(|row| row["id"].as_str().unwrap().to_string())
                .collect()
        };
        assert_eq!(ids(&team_only), vec!["widget#0", "widget#1"]);

        let mut names = BTreeSet::new();
        names.insert(String::from("person:p2"));
        let with_scope = rows.to_json(Some(&names));
        assert_eq!(
            ids(&with_scope),
            vec!["widget#0", "widget#1", "widget#2", "widget#3"],
            "p2's prefix joins the team's, sorted by wire order"
        );
        assert_eq!(with_scope["rows_total"], Json::from(5));
        assert_eq!(with_scope["rows_affected"], Json::from(1));
        assert_eq!(
            with_scope["rows_scopes"]["person:p2"],
            crate::json::jobject_of(vec![
                (String::from("total"), Json::from(2)),
                (String::from("affected"), Json::from(0)),
            ])
        );
        // Unnamed scopes are counted but never emitted.
        assert!(with_scope["rows_scopes"].get("person:p1").is_none());
    }

    /// Equal selection keys keep the earlier row; the wire order is total, so
    /// the kept set and its order do not depend on feed order beyond that.
    #[test]
    fn ties_follow_the_total_wire_key() {
        let prs: Vec<Pr> = (0..3).map(|n| pr(&format!("PR:{n}"), n)).collect();
        let mut rows = RowSet::new(2);
        feed(&mut rows, &prs[0], String::from("widget#2"), "p1", 5.0, false);
        feed(&mut rows, &prs[1], String::from("widget#10"), "p1", 5.0, false);
        feed(&mut rows, &prs[2], String::from("widget#1"), "p1", 4.0, false);
        let value = rows.to_json(None);
        let ids: Vec<&str> = value["rows"]
            .as_array()
            .unwrap()
            .iter()
            .map(|row| row["id"].as_str().unwrap())
            .collect();
        // "widget#10" sorts before "widget#2"; the 4 h row does not make the cap.
        assert_eq!(ids, vec!["widget#10", "widget#2"]);
    }

    /// Totals and per-scope counts are taken over the full stream, never over
    /// the survivors; the aggregate sink never asks the producer to stop.
    #[test]
    fn counts_cover_every_item_and_aggregates_never_stop() {
        let prs: Vec<Pr> = (0..6).map(|n| pr(&format!("PR:{n}"), n)).collect();
        let mut rows = RowSet::new(1);
        for (n, pr) in prs.iter().enumerate() {
            let id = format!("widget#{n}");
            feed(&mut rows, pr, id, "p1", n as f64, n == 0);
        }
        let value = rows.to_json(None);
        assert_eq!(value["rows_total"], Json::from(6));
        assert_eq!(value["rows_affected"], Json::from(1));
        assert_eq!(value["rows"].as_array().unwrap().len(), 1);
        let mut aggregate = AggregateSink::default();
        let item = Item {
            render: RenderKey { affected: false, impact: 1.0 },
            drill: DrillKey { hours: 1.0, affected: false, id: "widget#0", person: "p1" },
            scope: Scope::Person("p1"),
            body: ReviewBody {
                pr: &prs[0],
                waits: 1,
                required_hours: 1.0,
                unrequired_hours: 0.0,
                unrequired: false,
                longest_hours: 1.0,
                first_ts: 0,
                last_ts: 1,
            },
        };
        assert_eq!(aggregate.feed(&item), Flow::Continue);
        assert!(aggregate.wants_all());
        assert_eq!(rows.feed(&item), Flow::Continue, "the count sink always continues");
    }

    /// The streaming emit and the materialised value are the same document.
    #[test]
    fn write_and_to_json_agree() {
        let prs: Vec<Pr> = (0..4).map(|n| pr(&format!("PR:{n}"), n)).collect();
        let mut rows = RowSet::new(2);
        for (n, pr) in prs.iter().enumerate() {
            let id = format!("widget#{n}");
            feed(&mut rows, pr, id, if n % 2 == 0 { "p1" } else { "p2" }, n as f64, n == 3);
        }
        let mut names = BTreeSet::new();
        names.insert(String::from("person:p2"));
        let mut buf: Vec<u8> = Vec::new();
        {
            let mut out = Out::new(&mut buf);
            out.begin_object().unwrap();
            rows.write(&mut out, Some(&names)).unwrap();
            out.end_object().unwrap();
        }
        let streamed: Json = serde_json::from_slice(&buf).unwrap();
        assert_eq!(streamed, rows.to_json(Some(&names)));
    }
}
