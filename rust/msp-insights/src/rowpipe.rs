//! The push row pipeline: typed items, bounded sinks, emit at the cap.
//!
//! The old shape built every metric's full drill-down list as `Json` and then
//! threw away ~90 % of it in `cap_drill_down`. This module keeps the same
//! selection semantics but never holds the list: a producer feeds typed items
//! into sinks, the sinks retain only what a rendered prefix can need, and the
//! emit step writes the survivors straight through `json::Out`.
//!
//! Steps 1 and 2 wire `reviewer_responsiveness` and `comment_tax`; the next
//! unit added the PR-row family (`time_to_first_review`, `cycle_time`,
//! `flow_efficiency`, `survival`, `rework_loops`, `pr_size`, `rebase_waste`,
//! `conformance`); this one adds the story/Jira family. Only the cross-metric
//! `delivery_list`/`stale_prs` pair still uses the value pass
//! (docs/row-pipeline.md).
//!
//! The invariants from the reference (`analysis/rules.py` v0.57.1) live here,
//! in one place:
//!
//! * selection is `(not affected, -impact)` ascending, ties broken by the wire
//!   key (the reference keeps the earliest row in the drill-sorted list, whose
//!   order for equal selection keys is exactly the wire key);
//! * the wire order is `(-hours, not affected, id, person)` and, because it is
//!   not always total (thread rows share the PR's `id` and have no `person`),
//!   the row's sequence number is the final tiebreak — the reference's sort is
//!   stable, so a tie keeps insertion order;
//! * totals are counted over the full stream, never over the survivors.

use std::cmp::Ordering;
use std::collections::{BTreeMap, BTreeSet, BinaryHeap};
use std::io;

use crate::json::{Json, Out};
use crate::model::Pr;
use crate::rows::Row;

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
    pub fn cmp_key(&self, other: &RenderKey) -> Ordering {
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

/// The wire key: `(-hours, not affected, id, person, sequence)` ascending.
///
/// Total by construction. `person` is the last identity term for a
/// per-(person, PR) row; `seq` is the row's position in the producer's
/// traversal, which is what the reference's stable sort keeps when even `id`
/// and `person` tie (thread rows carry the PR's `id` and have no `person`).
#[derive(Clone, Copy, Debug)]
pub struct DrillKey<'a> {
    pub hours: f64,
    pub affected: bool,
    pub id: &'a str,
    pub person: &'a str,
    pub seq: u64,
}

impl DrillKey<'_> {
    pub fn cmp_drill(&self, other: &DrillKey<'_>) -> Ordering {
        other
            .hours
            .partial_cmp(&self.hours)
            .unwrap_or(Ordering::Equal)
            .then((!self.affected).cmp(&(!other.affected)))
            .then(self.id.cmp(other.id))
            .then(self.person.cmp(other.person))
            .then(self.seq.cmp(&other.seq))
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

/// How the metric's block orders the rows it returns.
///
/// Most blocks return `_drill_order(rows)`; `flow_efficiency` returns its own
/// `(efficiency or 2.0, object_id)` sort, so its wire order and its selection
/// tiebreak are that key, not the drill key.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Order {
    Drill,
    Ranked,
    /// The block sorts its rows by its own tuple; the item carries that tuple
    /// (a sequence number for blocks that return insertion order).
    Tuple,
}

/// One term of a block's own row order, ascending. Descending terms are the
/// producer's negated numbers, exactly as the reference writes them.
#[derive(Clone, Copy)]
pub enum SortTerm<'a> {
    F64(f64),
    I64(i64),
    Str(&'a str),
    Bool(bool),
}

enum OwnedSortTerm {
    F64(f64),
    I64(i64),
    Str(String),
    Bool(bool),
}

impl OwnedSortTerm {
    fn from(term: &SortTerm<'_>) -> OwnedSortTerm {
        match term {
            SortTerm::F64(value) => OwnedSortTerm::F64(*value),
            SortTerm::I64(value) => OwnedSortTerm::I64(*value),
            SortTerm::Str(value) => OwnedSortTerm::Str(value.to_string()),
            SortTerm::Bool(value) => OwnedSortTerm::Bool(*value),
        }
    }

    fn cmp_term(&self, other: &SortTerm<'_>) -> Ordering {
        match (self, other) {
            (OwnedSortTerm::F64(a), SortTerm::F64(b)) => {
                a.partial_cmp(b).unwrap_or(Ordering::Equal)
            }
            (OwnedSortTerm::I64(a), SortTerm::I64(b)) => a.cmp(b),
            (OwnedSortTerm::Str(a), SortTerm::Str(b)) => a.as_str().cmp(b),
            (OwnedSortTerm::Bool(a), SortTerm::Bool(b)) => a.cmp(b),
            _ => Ordering::Equal,
        }
    }

    fn cmp_owned(&self, other: &OwnedSortTerm) -> Ordering {
        match (self, other) {
            (OwnedSortTerm::F64(a), OwnedSortTerm::F64(b)) => {
                a.partial_cmp(b).unwrap_or(Ordering::Equal)
            }
            (OwnedSortTerm::I64(a), OwnedSortTerm::I64(b)) => a.cmp(b),
            (OwnedSortTerm::Str(a), OwnedSortTerm::Str(b)) => a.as_str().cmp(b.as_str()),
            (OwnedSortTerm::Bool(a), OwnedSortTerm::Bool(b)) => a.cmp(b),
            _ => Ordering::Equal,
        }
    }
}

fn cmp_terms(left: &[OwnedSortTerm], right: &[OwnedSortTerm]) -> Ordering {
    for (a, b) in left.iter().zip(right.iter()) {
        let order = a.cmp_owned(b);
        if order != Ordering::Equal {
            return order;
        }
    }
    left.len().cmp(&right.len())
}

/// A typed row body: the metric's schema from `rows`, built by the producer.
pub type RowBody = Row;

/// One drill-down item: the row's data plus the keys, computed once by the
/// producer (never once per comparison).
pub struct Item<'a> {
    pub render: RenderKey,
    pub drill: DrillKey<'a>,
    pub scope: Scope<'a>,
    pub order: Order,
    /// The block's own order key when `order` is `Ranked`.
    pub rank: f64,
    /// The block's own sort tuple when `order` is `Tuple`.
    pub wire: &'a [SortTerm<'a>],
    pub body: RowBody,
}

/// A row a sink retained, owning everything it needs to be emitted later. The
/// keys are the same for every metric; the body is the metric's typed row.
pub struct KeptRow {
    render: RenderKey,
    hours: f64,
    affected: bool,
    id: String,
    person: String,
    seq: u64,
    order: Order,
    rank: f64,
    wire: Vec<OwnedSortTerm>,
    body: RowBody,
}

impl KeptRow {
    fn from(item: &Item<'_>) -> KeptRow {
        KeptRow {
            render: item.render,
            hours: item.drill.hours,
            affected: item.drill.affected,
            id: item.drill.id.to_string(),
            person: item.drill.person.to_string(),
            seq: item.drill.seq,
            order: item.order,
            rank: item.rank,
            wire: item.wire.iter().map(OwnedSortTerm::from).collect(),
            body: item.body.clone(),
        }
    }

    fn drill(&self) -> DrillKey<'_> {
        DrillKey {
            hours: self.hours,
            affected: self.affected,
            id: &self.id,
            person: &self.person,
            seq: self.seq,
        }
    }

    fn object_id(&self) -> &str {
        self.body.object_id()
    }

    /// The block's own row order, used for the emit sort and for selection
    /// ties (the reference's sorts are stable).
    fn wire_cmp(&self, other: &KeptRow) -> Ordering {
        match (self.order, other.order) {
            (Order::Ranked, Order::Ranked) => self
                .rank
                .partial_cmp(&other.rank)
                .unwrap_or(Ordering::Equal)
                .then(self.object_id().cmp(other.object_id())),
            (Order::Tuple, Order::Tuple) => cmp_terms(&self.wire, &other.wire),
            _ => self.drill().cmp_drill(&other.drill()),
        }
    }

    /// Compare a retained row with a candidate without materialising the
    /// candidate (the common case is a rejected item).
    fn cmp_item(&self, item: &Item<'_>) -> Ordering {
        let order = match (self.order, item.order) {
            (Order::Ranked, Order::Ranked) => self
                .rank
                .partial_cmp(&item.rank)
                .unwrap_or(Ordering::Equal)
                .then(self.object_id().cmp(item.body.object_id())),
            (Order::Tuple, Order::Tuple) => {
                let mut order = Ordering::Equal;
                for (a, b) in self.wire.iter().zip(item.wire.iter()) {
                    order = a.cmp_term(b);
                    if order != Ordering::Equal {
                        break;
                    }
                }
                if order == Ordering::Equal {
                    order = self.wire.len().cmp(&item.wire.len());
                }
                order
            }
            _ => self.drill().cmp_drill(&item.drill),
        };
        self.render.cmp_key(&item.render).then(order)
    }

    pub fn to_json(&self) -> Json {
        self.body.to_json()
    }
}

impl PartialEq for KeptRow {
    fn eq(&self, other: &KeptRow) -> bool {
        self.cmp(other) == Ordering::Equal
    }
}

impl Eq for KeptRow {}

impl PartialOrd for KeptRow {
    fn partial_cmp(&self, other: &KeptRow) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

/// Ascending selection order: `BinaryHeap`'s greatest element is the worst row,
/// which is the one a new item competes with.
impl Ord for KeptRow {
    fn cmp(&self, other: &KeptRow) -> Ordering {
        self.render
            .cmp_key(&other.render)
            .then(self.wire_cmp(other))
    }
}

/// The label `_pr_row` gives a PR: `short-repo#number`.
pub fn pr_label(pr: &Pr) -> String {
    let short = pr.repo.rsplit('/').next().unwrap_or(&pr.repo);
    format!("{short}#{}", pr.pr_id)
}

/// Feed one PR-family row. `wire_hours` is the `hours` term of the reference's
/// `_drill_order` (0.0 when the row has no hours field); `impact` is the
/// metric's `_drill_impact`; `rank` is the block's own order key when `order`
/// is `Order::Ranked`.
#[allow(clippy::too_many_arguments)]
pub fn feed_pr(
    rows: &mut RowSet,
    id: &str,
    wire_hours: f64,
    impact: f64,
    affected: bool,
    order: Order,
    rank: f64,
    body: RowBody,
    seq: u64,
) -> Flow {
    feed_pr_ordered(
        rows, id, wire_hours, impact, affected, order, rank, &[], body, seq,
    )
}

/// `feed_pr` with the block's own sort tuple, for a PR-shaped metric whose
/// block sorts its rows itself (`stacked_cascade`).
#[allow(clippy::too_many_arguments)]
pub fn feed_pr_ordered(
    rows: &mut RowSet,
    id: &str,
    wire_hours: f64,
    impact: f64,
    affected: bool,
    order: Order,
    rank: f64,
    wire: &[SortTerm<'_>],
    body: RowBody,
    seq: u64,
) -> Flow {
    let item = Item {
        render: RenderKey { affected, impact },
        drill: DrillKey {
            hours: wire_hours,
            affected,
            id,
            person: "",
            seq,
        },
        scope: Scope::Team,
        order,
        rank,
        wire,
        body,
    };
    rows.feed(&item)
}

/// Feed one fields-only (story) row. `wire` is the block's own row order when
/// the metric returns a custom or insertion order.
#[allow(clippy::too_many_arguments)]
pub fn feed_fields(
    rows: &mut RowSet,
    id: &str,
    impact: f64,
    affected: bool,
    scope: Scope<'_>,
    wire: &[SortTerm<'_>],
    body: RowBody,
    seq: u64,
) -> Flow {
    let item = Item {
        render: RenderKey { affected, impact },
        drill: DrillKey {
            hours: 0.0,
            affected,
            id,
            person: "",
            seq,
        },
        scope,
        order: Order::Tuple,
        rank: 0.0,
        wire,
        body,
    };
    rows.feed(&item)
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
    heap: BinaryHeap<KeptRow>,
}

impl TopKSink {
    pub fn new(cap: usize) -> TopKSink {
        TopKSink {
            cap,
            heap: BinaryHeap::new(),
        }
    }

    pub fn rows(&self) -> impl Iterator<Item = &KeptRow> {
        self.heap.iter()
    }

}

impl Sink for TopKSink {
    fn feed(&mut self, item: &Item<'_>) -> Flow {
        if self.cap == 0 {
            return Flow::Enough;
        }
        if self.heap.len() < self.cap {
            self.heap.push(KeptRow::from(item));
            return Flow::Continue;
        }
        let worst = self.heap.peek().expect("a full heap is not empty");
        match worst.cmp_item(item) {
            // A new row that outranks the worst replaces it. A tie keeps the
            // earlier row, which is what the reference's stable prefix does.
            Ordering::Greater => {
                self.heap.pop();
                self.heap.push(KeptRow::from(item));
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
    /// The block's array key: `"rows"` or, for `flow_efficiency`, `"prs"`.
    key: &'static str,
    pub team: TopKSink,
    pub per_scope: TopKPerScopeSink,
    pub counts: CountSink,
    /// Unbounded collect mode (the batched/`--block` value path): every row
    /// retained, sorted by the same wire order at emit time, no cap.
    collected: Option<Vec<KeptRow>>,
}

impl RowSet {
    pub fn new(cap: usize) -> RowSet {
        RowSet::with_key(cap, "rows")
    }

    pub fn prs(cap: usize) -> RowSet {
        RowSet::with_key(cap, "prs")
    }

    fn with_key(cap: usize, key: &'static str) -> RowSet {
        RowSet {
            key,
            team: TopKSink::new(cap),
            per_scope: TopKPerScopeSink::new(cap),
            counts: CountSink::default(),
            collected: None,
        }
    }

    /// An unbounded collection (the value path): the same row definition and
    /// wire order, every row retained, and no cap or scope heaps.
    pub fn collect() -> RowSet {
        RowSet {
            key: "rows",
            team: TopKSink::new(0),
            per_scope: TopKPerScopeSink::new(0),
            counts: CountSink::default(),
            collected: Some(Vec::new()),
        }
    }

    /// Feed every registered sink. The result is `Enough` only when every sink
    /// refuses retention; the count sink never does, so the scan always runs to
    /// the end.
    pub fn feed(&mut self, item: &Item<'_>) -> Flow {
        if let Some(collected) = &mut self.collected {
            collected.push(KeptRow::from(item));
            return Flow::Continue;
        }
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
    fn kept(&self, names: Option<&BTreeSet<String>>) -> Vec<&KeptRow> {
        // One sequence number per fed item, so the same row retained by the
        // team heap and by its scope heap is deduped exactly once.
        fn keep<'a>(kept: &mut Vec<&'a KeptRow>, seen: &mut BTreeSet<u64>, row: &'a KeptRow) {
            if seen.insert(row.seq) {
                kept.push(row);
            }
        }
        let mut seen: BTreeSet<u64> = BTreeSet::new();
        let mut kept: Vec<&KeptRow> = Vec::new();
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
        // block's own row order -- not by the selection key.
        kept.sort_by(|left, right| left.wire_cmp(right));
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

    /// The unbounded collection as the block's row array, sorted by the same
    /// wire order the capped path emits.
    pub fn collected_json(&self) -> Json {
        let mut rows: Vec<&KeptRow> = self
            .collected
            .as_ref()
            .map(|rows| rows.iter().collect())
            .unwrap_or_default();
        rows.sort_by(|left, right| left.wire_cmp(right));
        Json::Array(rows.into_iter().map(KeptRow::to_json).collect())
    }

    /// The kept rows in the block's own order (for a rule layer that needs
    /// evidence examples now that the block ships no row list).
    pub fn rows_in_order(&self, names: Option<&BTreeSet<String>>) -> Vec<&KeptRow> {
        self.kept(names)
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
            out.key(self.key)?.begin_array()?.end_array()?;
            return Ok(());
        }
        out.key(&format!("{}_total", self.key))?.int(total)?;
        out.key(&format!("{}_affected", self.key))?
            .int(self.counts.total.affected)?;
        out.key(self.key)?.begin_array()?;
        for row in self.kept(names) {
            out.serialize(&row.body)?;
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
        let mut buf: Vec<u8> = Vec::new();
        {
            let mut out = Out::new(&mut buf);
            out.begin_object()
                .and_then(|out| {
                    self.write(out, names)?;
                    out.end_object()
                })
                .expect("writing a Value to memory cannot fail");
        }
        serde_json::from_slice(&buf).expect("the writer emits valid JSON")
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::rows;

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
        seq: u64,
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
                seq,
            },
            scope: Scope::Person(person),
            order: Order::Drill,
            rank: 0.0,
            wire: &[],
            body: rows::Row::Review(rows::ReviewRow {
                kind: "pr",
                object_id: pr.object_id.clone(),
                repo: pr.repo.clone(),
                number: pr.pr_id,
                id: id.clone(),
                tickets: pr.ticket_keys.clone(),
                state: rows::pr_state(pr),
                person: person.to_string(),
                ball: crate::model::REVIEW,
                hours,
                waits: 1,
                required_hours: hours,
                unrequired_hours: 0.0,
                unrequired: false,
                longest_hours: hours,
                from_ts: crate::metrics::iso(0),
                to_ts: crate::metrics::iso(1),
                affected,
            }),
        };
        rows.feed(&item);
    }

    fn feed_comment(
        rows: &mut RowSet,
        seq: u64,
        object_id: &str,
        pr_id: Option<i64>,
        id: &str,
        wasted: bool,
    ) {
        let item = Item {
            render: RenderKey {
                affected: wasted,
                impact: if wasted { 1.0 } else { 0.0 },
            },
            drill: DrillKey {
                hours: 0.0,
                affected: wasted,
                id,
                person: "",
                seq,
            },
            scope: Scope::Team,
            order: Order::Drill,
            rank: 0.0,
            wire: &[],
            body: rows::Row::Comment(rows::CommentRow {
                kind: "thread",
                object_id: object_id.to_string(),
                repo: String::from("demo/widget"),
                number: pr_id,
                id: id.to_string(),
                tickets: Vec::new(),
                comment_type: String::from("question"),
                outcome: String::from(if wasted { "rejected" } else { "acted_on" }),
                wasted,
                affected: wasted,
                created_at: Some(crate::metrics::iso(1)),
            }),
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
        for (seq, (n, person, hours, affected)) in plan.into_iter().enumerate() {
            let id = format!("widget#{n}");
            feed(&mut rows, &prs[n], id, person, hours, affected, seq as u64);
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
        feed(&mut rows, &prs[0], String::from("widget#2"), "p1", 5.0, false, 0);
        feed(&mut rows, &prs[1], String::from("widget#10"), "p1", 5.0, false, 1);
        feed(&mut rows, &prs[2], String::from("widget#1"), "p1", 4.0, false, 2);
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
            feed(&mut rows, pr, id, "p1", n as f64, n == 0, n as u64);
        }
        let value = rows.to_json(None);
        assert_eq!(value["rows_total"], Json::from(6));
        assert_eq!(value["rows_affected"], Json::from(1));
        assert_eq!(value["rows"].as_array().unwrap().len(), 1);
        let mut aggregate = AggregateSink::default();
        let item = Item {
            render: RenderKey { affected: false, impact: 1.0 },
            drill: DrillKey {
                hours: 1.0,
                affected: false,
                id: "widget#0",
                person: "p1",
                seq: 0,
            },
            scope: Scope::Person("p1"),
            order: Order::Drill,
            rank: 0.0,
            wire: &[],
            body: rows::Row::Review(rows::ReviewRow {
                kind: "pr",
                object_id: prs[0].object_id.clone(),
                repo: prs[0].repo.clone(),
                number: prs[0].pr_id,
                id: String::from("widget#0"),
                tickets: prs[0].ticket_keys.clone(),
                state: rows::pr_state(&prs[0]),
                person: String::from("p1"),
                ball: crate::model::REVIEW,
                hours: 1.0,
                waits: 1,
                required_hours: 1.0,
                unrequired_hours: 0.0,
                unrequired: false,
                longest_hours: 1.0,
                from_ts: crate::metrics::iso(0),
                to_ts: crate::metrics::iso(1),
                affected: false,
            }),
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
            feed(
                &mut rows,
                pr,
                id,
                if n % 2 == 0 { "p1" } else { "p2" },
                n as f64,
                n == 3,
                n as u64,
            );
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

    /// Thread rows share the PR's `id` and have no `person`: rows with
    /// identical wire keys must keep insertion order, as the reference's stable
    /// sort does, both in the kept set and on the wire.
    #[test]
    fn identical_wire_keys_keep_insertion_order() {
        let mut rows = RowSet::new(2);
        for (seq, object_id) in ["THREAD:a", "THREAD:b", "THREAD:c"].iter().enumerate() {
            feed_comment(
                &mut rows,
                seq as u64,
                object_id,
                Some(7),
                "widget#7",
                true,
            );
        }
        let value = rows.to_json(None);
        let objects: Vec<&str> = value["rows"]
            .as_array()
            .unwrap()
            .iter()
            .map(|row| row["object_id"].as_str().unwrap())
            .collect();
        assert_eq!(
            objects,
            vec!["THREAD:a", "THREAD:b"],
            "the cap keeps the earliest two of three identical keys"
        );
        assert_eq!(value["rows_total"], Json::from(3));
    }

    /// Pins comment_tax's kept set: affected rows first, then insertion order
    /// within a tie, counted over every row — never over the survivors.
    #[test]
    fn comment_tax_kept_set_is_affected_then_insertion_order() {
        let mut rows = RowSet::new(2);
        // A and B are unaffected and share the PR label; C is wasted (affected).
        feed_comment(&mut rows, 0, "THREAD:a", Some(7), "widget#7", false);
        feed_comment(&mut rows, 1, "THREAD:b", Some(7), "widget#7", false);
        feed_comment(&mut rows, 2, "THREAD:c", Some(7), "widget#7", true);
        feed_comment(&mut rows, 3, "THREAD:d", Some(7), "widget#7", false);
        let value = rows.to_json(None);
        let objects: Vec<&str> = value["rows"]
            .as_array()
            .unwrap()
            .iter()
            .map(|row| row["object_id"].as_str().unwrap())
            .collect();
        assert_eq!(objects, vec!["THREAD:c", "THREAD:a"]);
        assert_eq!(value["rows_total"], Json::from(4));
        assert_eq!(value["rows_affected"], Json::from(1));
        assert_eq!(value["rows"][0]["wasted"], Json::from(true));
        assert_eq!(value["rows"][0]["kind"], Json::from("thread"));
    }

    /// Pins the PR item shape: the selection key is the metric's impact,
    /// affected rows lead, the team prefix keeps the cap, and every field is
    /// emitted from its `FieldId`.
    #[test]
    fn pr_item_keeps_the_team_prefix_and_writes_its_fields() {
        let prs: Vec<Pr> = (0..3).map(|n| pr(&format!("PR:{n}"), n)).collect();
        let mut rows = RowSet::new(2);
        for (seq, pr) in prs.iter().enumerate() {
            let id = pr_label(pr);
            let body = rows::Row::Cycle(rows::CycleRow {
                kind: "pr",
                object_id: pr.object_id.clone(),
                repo: pr.repo.clone(),
                number: pr.pr_id,
                id: id.clone(),
                tickets: pr.ticket_keys.clone(),
                state: rows::pr_state(pr),
                hours: (seq + 1) as f64,
                censored: false,
                declined: false,
                merged: true,
                over_target: seq == 2,
                affected: seq == 2,
            });
            feed_pr(
                &mut rows,
                &id,
                (seq + 1) as f64,
                (seq + 1) as f64,
                seq == 2,
                Order::Drill,
                0.0,
                body,
                seq as u64,
            );
        }
        let value = rows.to_json(None);
        let ids: Vec<&str> = value["rows"]
            .as_array()
            .unwrap()
            .iter()
            .map(|row| row["id"].as_str().unwrap())
            .collect();
        assert_eq!(
            ids,
            vec!["widget#2", "widget#1"],
            "the affected row leads, then the larger impact"
        );
        assert_eq!(value["rows_total"], Json::from(3));
        assert_eq!(value["rows_affected"], Json::from(1));
        assert_eq!(value["rows"][0]["kind"], Json::from("pr"));
        assert_eq!(value["rows"][0]["hours"], Json::from(3.0));
        assert_eq!(value["rows"][0]["censored"], Json::from(false));
        assert_eq!(value["rows"][0]["affected"], Json::from(true));
        assert_eq!(value["rows"][1]["hours"], Json::from(2.0));
    }

    /// Pins the `Ranked` order (flow_efficiency): the block's own sort is the
    /// wire order and the selection tiebreak, and the array key is `prs`.
    #[test]
    fn ranked_order_uses_the_blocks_own_sort_and_the_prs_key() {
        let prs: Vec<Pr> = (0..3).map(|n| pr(&format!("PR:{n}"), n)).collect();
        let mut rows = RowSet::prs(2);
        let ranks = [0.5, 0.1, 0.9];
        for (seq, pr) in prs.iter().enumerate() {
            let id = pr_label(pr);
            let body = rows::Row::Flow(rows::FlowRow {
                kind: "pr",
                object_id: pr.object_id.clone(),
                repo: pr.repo.clone(),
                number: pr.pr_id,
                id: id.clone(),
                tickets: pr.ticket_keys.clone(),
                state: rows::pr_state(pr),
                author: pr.actor.clone(),
                elapsed_hours: 1.0,
                active_hours: 1.0,
                rework_hours: 0.0,
                touch_hours: 0.0,
                working_hours: 1.0,
                waiting_hours: 1.0,
                efficiency: Some(1.0),
                measured_efficiency: Some(1.0),
                touches: 0,
                credited_touches: 0,
                commits: 0,
                affected: false,
            });
            feed_pr(
                &mut rows,
                &id,
                0.0,
                1.0,
                false,
                Order::Ranked,
                ranks[seq],
                body,
                seq as u64,
            );
        }
        let value = rows.to_json(None);
        let ids: Vec<&str> = value["prs"]
            .as_array()
            .unwrap()
            .iter()
            .map(|row| row["id"].as_str().unwrap())
            .collect();
        assert_eq!(ids, vec!["widget#1", "widget#0"]);
        assert_eq!(value["prs_total"], Json::from(3));
        assert_eq!(value["prs_affected"], Json::from(0));
        assert!(value.get("rows").is_none());
    }

    /// A sprint-scoped row outside the team's prefix still ships, and its
    /// scope's counts reach `rows_scopes`.
    #[test]
    fn sprint_scope_rows_outside_the_team_prefix_ship() {
        let mut rows = RowSet::new(1);
        let mut wire: Vec<SortTerm<'_>> = Vec::new();
        let plan = [(0u64, "a", 10.0, 0i64), (1, "b", 9.0, 0), (2, "c", 1.0, 7)];
        for (seq, key, impact, sid) in plan {
            let sid_text = sid.to_string();
            let body = rows::Row::Wtd(rows::WtdRow {
                key: key.to_string(),
                cycle_hours: 0.0,
                segments: Json::Null,
                no_pr_open: None,
                largest_hours: None,
                affected: false,
            });
            wire.clear();
            wire.push(SortTerm::I64(seq as i64));
            feed_fields(
                &mut rows,
                key,
                impact,
                false,
                Scope::Sprint(&sid_text),
                &wire,
                body,
                seq,
            );
        }
        let mut names = BTreeSet::new();
        names.insert(String::from("sprint:7"));
        let value = rows.to_json(Some(&names));
        let keys: Vec<&str> = value["rows"]
            .as_array()
            .unwrap()
            .iter()
            .map(|row| row["key"].as_str().unwrap())
            .collect();
        assert_eq!(
            keys,
            vec!["a", "c"],
            "the team prefix plus sprint 7's row, in the block's order"
        );
        assert_eq!(value["rows_total"], Json::from(3));
        assert_eq!(
            value["rows_scopes"]["sprint:7"],
            crate::json::jobject_of(vec![
                (String::from("total"), Json::from(1)),
                (String::from("affected"), Json::from(0)),
            ])
        );
    }

    /// The same for a person scope on the fields-only body.
    #[test]
    fn person_scope_rows_outside_the_team_prefix_ship() {
        let mut rows = RowSet::new(1);
        let mut wire: Vec<SortTerm<'_>> = Vec::new();
        let plan = [(0u64, "a", "p1", 10.0), (1, "b", "p2", 9.0)];
        for (seq, key, person, impact) in plan {
            let body = rows::Row::Wtd(rows::WtdRow {
                key: key.to_string(),
                cycle_hours: 0.0,
                segments: Json::Null,
                no_pr_open: None,
                largest_hours: None,
                affected: false,
            });
            wire.clear();
            wire.push(SortTerm::I64(seq as i64));
            feed_fields(
                &mut rows,
                key,
                impact,
                false,
                Scope::Person(person),
                &wire,
                body,
                seq,
            );
        }
        let mut names = BTreeSet::new();
        names.insert(String::from("person:p2"));
        let value = rows.to_json(Some(&names));
        let keys: Vec<&str> = value["rows"]
            .as_array()
            .unwrap()
            .iter()
            .map(|row| row["key"].as_str().unwrap())
            .collect();
        assert_eq!(keys, vec!["a", "b"]);
        assert_eq!(
            value["rows_scopes"]["person:p2"]["total"],
            Json::from(1)
        );
    }
}
