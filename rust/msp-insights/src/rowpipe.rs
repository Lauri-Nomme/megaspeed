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

/// One typed extra field of a row, borrowed from the producer.
#[derive(Clone, Copy)]
pub enum Scalar<'a> {
    Str(&'a str),
    I64(i64),
    F64(f64),
    Bool(bool),
    Null,
    StrArray(&'a [String]),
    StrRefs(&'a [&'a str]),
    I64Array(&'a [i64]),
    /// A nested JSON value (rebase_waste's `lost` map, wtd's segments).
    Value(&'a Json),
}

/// The closed set of extras the PR-row metrics carry beyond `_pr_row`'s common
/// fields. `affected` is not here: every PR row carries it, and the emitter
/// writes it from the key. A new metric adds an id here, not a new sink stack.
#[allow(dead_code)]
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum FieldId {
    Reviewer,
    FirstReviewHours,
    OverTarget,
    MissingReview,
    Hours,
    Censored,
    Declined,
    Merged,
    Event,
    Author,
    ElapsedHours,
    ActiveHours,
    ReworkHours,
    TouchHours,
    WorkingHours,
    WaitingHours,
    Efficiency,
    MeasuredEfficiency,
    Touches,
    CreditedTouches,
    Commits,
    Rounds,
    Pushes,
    Unapprovals,
    PushClasses,
    OverMaxRounds,
    DiffSize,
    Large,
    Lost,
    LostOnPureRebase,
    Approvals,
    MergedWithoutApproval,
    // story/Jira family
    Kind,
    ObjectId,
    Key,
    Tickets,
    State,
    Sprints,
    SprintNos,
    MissedSprints,
    Status,
    DoneAt,
    AddedEvents,
    FirstAdded,
    Started,
    WaitHours,
    SlipHours,
    Points,
    ObjectPoints,
    Segments,
    NoPrOpen,
    LargestHours,
    CycleHours,
    Events,
    LastPointed,
    InReview,
    Refined,
    Violations,
    Worklogs,
    LoggedHours,
    LateWorklogs,
    MeanDelayDays,
    SprintId,
    SprintNo,
    UnmergedPrs,
    Affected,
    Depth,
    ReReviewHours,
    Rebases,
    Person,
    Waits,
    LongestHours,
    FromTs,
    ToTs,
    AgeHours,
    AgeBusinessDays,
    LimitDays,
    TicketDone,
    Reasons,
    Repo,
    Number,
    Id,
}

impl FieldId {
    pub fn key(self) -> &'static str {
        match self {
            FieldId::Reviewer => "reviewer",
            FieldId::FirstReviewHours => "first_review_hours",
            FieldId::OverTarget => "over_target",
            FieldId::MissingReview => "missing_review",
            FieldId::Hours => "hours",
            FieldId::Censored => "censored",
            FieldId::Declined => "declined",
            FieldId::Merged => "merged",
            FieldId::Event => "event",
            FieldId::Author => "author",
            FieldId::ElapsedHours => "elapsed_hours",
            FieldId::ActiveHours => "active_hours",
            FieldId::ReworkHours => "rework_hours",
            FieldId::TouchHours => "touch_hours",
            FieldId::WorkingHours => "working_hours",
            FieldId::WaitingHours => "waiting_hours",
            FieldId::Efficiency => "efficiency",
            FieldId::MeasuredEfficiency => "measured_efficiency",
            FieldId::Touches => "touches",
            FieldId::CreditedTouches => "credited_touches",
            FieldId::Commits => "commits",
            FieldId::Rounds => "rounds",
            FieldId::Pushes => "pushes",
            FieldId::Unapprovals => "unapprovals",
            FieldId::PushClasses => "push_classes",
            FieldId::OverMaxRounds => "over_max_rounds",
            FieldId::DiffSize => "diff_size",
            FieldId::Large => "large",
            FieldId::Lost => "lost",
            FieldId::LostOnPureRebase => "lost_on_pure_rebase",
            FieldId::Approvals => "approvals",
            FieldId::MergedWithoutApproval => "merged_without_approval",
            FieldId::Kind => "kind",
            FieldId::ObjectId => "object_id",
            FieldId::Key => "key",
            FieldId::Tickets => "tickets",
            FieldId::State => "state",
            FieldId::Sprints => "sprints",
            FieldId::SprintNos => "sprint_nos",
            FieldId::MissedSprints => "missed_sprints",
            FieldId::Status => "status",
            FieldId::DoneAt => "done_at",
            FieldId::AddedEvents => "added_events",
            FieldId::FirstAdded => "first_added",
            FieldId::Started => "started",
            FieldId::WaitHours => "wait_hours",
            FieldId::SlipHours => "slip_hours",
            FieldId::Points => "points",
            FieldId::ObjectPoints => "object_points",
            FieldId::Segments => "segments",
            FieldId::NoPrOpen => "no_pr_open",
            FieldId::LargestHours => "largest_hours",
            FieldId::CycleHours => "cycle_hours",
            FieldId::Events => "events",
            FieldId::LastPointed => "last_pointed",
            FieldId::InReview => "in_review",
            FieldId::Refined => "refined",
            FieldId::Violations => "violations",
            FieldId::Worklogs => "worklogs",
            FieldId::LoggedHours => "logged_hours",
            FieldId::LateWorklogs => "late_worklogs",
            FieldId::MeanDelayDays => "mean_delay_days",
            FieldId::SprintId => "sprint_id",
            FieldId::SprintNo => "sprint_no",
            FieldId::UnmergedPrs => "unmerged_prs",
            FieldId::Affected => "affected",
            FieldId::Depth => "depth",
            FieldId::ReReviewHours => "re_review_hours",
            FieldId::Rebases => "rebases",
            FieldId::Person => "person",
            FieldId::Waits => "waits",
            FieldId::LongestHours => "longest_hours",
            FieldId::FromTs => "from_ts",
            FieldId::ToTs => "to_ts",
            FieldId::AgeHours => "age_hours",
            FieldId::AgeBusinessDays => "age_business_days",
            FieldId::LimitDays => "limit_days",
            FieldId::TicketDone => "ticket_done",
            FieldId::Reasons => "reasons",
            FieldId::Repo => "repo",
            FieldId::Number => "number",
            FieldId::Id => "id",
        }
    }
}

/// The body of a PR-family row: `_pr_row`'s PR plus this metric's extras.
pub struct PrBody<'a> {
    pub pr: &'a Pr,
    pub fields: &'a [(FieldId, Scalar<'a>)],
}

/// A fields-only body: every emitted field is explicit. The story rows have no
/// shared prefix (wtd has no `kind`/`object_id`, conformance's groups carry
/// different fields), so the field list is the whole row.
pub struct FieldsBody<'a> {
    pub fields: &'a [(FieldId, Scalar<'a>)],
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

/// The typed body of a `comment_tax` row (a review thread). It borrows the
/// thread and the PR the thread belongs to; only a retained row clones.
pub struct CommentBody<'a> {
    pub object_id: &'a str,
    pub repo: &'a str,
    pub number: Option<i64>,
    pub tickets: &'a [String],
    pub comment_type: &'a str,
    pub outcome: &'a str,
    pub wasted: bool,
    pub created_at: Option<i64>,
}

/// The metric-specific part of an item. A new metric adds a variant; the sinks
/// and the sequence tiebreak are shared.
pub enum ItemBody<'a> {
    Review(ReviewBody<'a>),
    Comment(CommentBody<'a>),
    Pr(PrBody<'a>),
    Fields(FieldsBody<'a>),
}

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
    pub body: ItemBody<'a>,
}

/// A row a sink retained, owning everything it needs to be emitted later. The
/// keys are the same for every metric; the body is the metric's typed variant.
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
    body: KeptBody,
}

enum KeptBody {
    Review(KeptReview),
    Comment(KeptComment),
    Pr(KeptPr),
    Fields(Vec<(FieldId, OwnedScalar)>),
}

struct KeptPr {
    object_id: String,
    repo: String,
    number: i64,
    tickets: Vec<String>,
    state: String,
    fields: Vec<(FieldId, OwnedScalar)>,
}

/// A retained scalar; the borrowed form is cloned only when a row is kept.
enum OwnedScalar {
    Str(String),
    I64(i64),
    F64(f64),
    Bool(bool),
    Null,
    StrArray(Vec<String>),
    I64Array(Vec<i64>),
    Value(Json),
}

impl OwnedScalar {
    fn from(scalar: &Scalar<'_>) -> OwnedScalar {
        match scalar {
            Scalar::Str(text) => OwnedScalar::Str(text.to_string()),
            Scalar::I64(value) => OwnedScalar::I64(*value),
            Scalar::F64(value) => OwnedScalar::F64(*value),
            Scalar::Bool(value) => OwnedScalar::Bool(*value),
            Scalar::Null => OwnedScalar::Null,
            Scalar::StrArray(items) => OwnedScalar::StrArray(items.to_vec()),
            Scalar::StrRefs(items) => {
                OwnedScalar::StrArray(items.iter().map(|item| item.to_string()).collect())
            }
            Scalar::I64Array(items) => OwnedScalar::I64Array(items.to_vec()),
            Scalar::Value(value) => OwnedScalar::Value((*value).clone()),
        }
    }

    fn write<W: io::Write>(&self, out: &mut Out<W>) -> io::Result<()> {
        match self {
            OwnedScalar::Str(text) => {
                out.string(text)?;
            }
            OwnedScalar::I64(value) => {
                out.int(*value)?;
            }
            OwnedScalar::F64(value) => {
                out.number(*value)?;
            }
            OwnedScalar::Bool(value) => {
                out.bool(*value)?;
            }
            OwnedScalar::Null => {
                out.null()?;
            }
            OwnedScalar::StrArray(items) => {
                out.begin_array()?;
                for item in items {
                    out.string(item)?;
                }
                out.end_array()?;
            }
            OwnedScalar::I64Array(items) => {
                out.begin_array()?;
                for item in items {
                    out.int(*item)?;
                }
                out.end_array()?;
            }
            OwnedScalar::Value(value) => {
                out.value(value)?;
            }
        }
        Ok(())
    }

    fn to_json(&self) -> Json {
        match self {
            OwnedScalar::Str(text) => Json::from(text.clone()),
            OwnedScalar::I64(value) => Json::from(*value),
            OwnedScalar::F64(value) => Json::from(*value),
            OwnedScalar::Bool(value) => Json::from(*value),
            OwnedScalar::Null => Json::Null,
            OwnedScalar::StrArray(items) => {
                Json::Array(items.iter().cloned().map(Json::from).collect())
            }
            OwnedScalar::I64Array(items) => {
                Json::Array(items.iter().cloned().map(Json::from).collect())
            }
            OwnedScalar::Value(value) => value.clone(),
        }
    }
}

struct KeptReview {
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

struct KeptComment {
    object_id: String,
    repo: String,
    number: Option<i64>,
    tickets: Vec<String>,
    comment_type: String,
    outcome: String,
    wasted: bool,
    created_at: Option<i64>,
}

impl KeptRow {
    fn from(item: &Item<'_>) -> KeptRow {
        let body = match &item.body {
            ItemBody::Review(body) => {
                let pr = body.pr;
                KeptBody::Review(KeptReview {
                    object_id: pr.object_id.clone(),
                    repo: pr.repo.clone(),
                    number: pr.pr_id,
                    tickets: pr.ticket_keys.clone(),
                    state: if pr.closed_ts.is_some() {
                        pr.state.clone()
                    } else {
                        String::from("open")
                    },
                    waits: body.waits,
                    required_hours: body.required_hours,
                    unrequired_hours: body.unrequired_hours,
                    unrequired: body.unrequired,
                    longest_hours: body.longest_hours,
                    from_ts: iso(body.first_ts),
                    to_ts: iso(body.last_ts),
                })
            }
            ItemBody::Comment(body) => KeptBody::Comment(KeptComment {
                object_id: body.object_id.to_string(),
                repo: body.repo.to_string(),
                number: body.number,
                tickets: body.tickets.to_vec(),
                comment_type: body.comment_type.to_string(),
                outcome: body.outcome.to_string(),
                wasted: body.wasted,
                created_at: body.created_at,
            }),
            ItemBody::Fields(body) => KeptBody::Fields(
                body.fields
                    .iter()
                    .map(|(field, scalar)| (*field, OwnedScalar::from(scalar)))
                    .collect(),
            ),
            ItemBody::Pr(body) => {
                let pr = body.pr;
                KeptBody::Pr(KeptPr {
                    object_id: pr.object_id.clone(),
                    repo: pr.repo.clone(),
                    number: pr.pr_id,
                    tickets: pr.ticket_keys.clone(),
                    state: if pr.closed_ts.is_some() {
                        pr.state.clone()
                    } else {
                        String::from("open")
                    },
                    fields: body
                        .fields
                        .iter()
                        .map(|(field, scalar)| (*field, OwnedScalar::from(scalar)))
                        .collect(),
                })
            }
        };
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
            body,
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
        match &self.body {
            KeptBody::Review(row) => &row.object_id,
            KeptBody::Comment(row) => &row.object_id,
            KeptBody::Pr(row) => &row.object_id,
            KeptBody::Fields(_) => "",
        }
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
                .then(self.object_id().cmp(item_object_id(item))),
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

    fn write<W: io::Write>(&self, out: &mut Out<W>) -> io::Result<()> {
        match &self.body {
            KeptBody::Review(row) => {
                out.begin_object()?;
                out.key("kind")?.string("pr")?;
                out.key("object_id")?.string(&row.object_id)?;
                out.key("repo")?.string(&row.repo)?;
                out.key("number")?.int(row.number)?;
                out.key("id")?.string(&self.id)?;
                out.key("tickets")?.begin_array()?;
                for ticket in &row.tickets {
                    out.string(ticket)?;
                }
                out.end_array()?;
                out.key("state")?.string(&row.state)?;
                out.key("person")?.string(&self.person)?;
                out.key("ball")?.string(crate::model::REVIEW)?;
                out.key("hours")?.number(self.hours)?;
                out.key("waits")?.int(row.waits)?;
                out.key("required_hours")?.number(row.required_hours)?;
                out.key("unrequired_hours")?.number(row.unrequired_hours)?;
                out.key("unrequired")?.bool(row.unrequired)?;
                out.key("longest_hours")?.number(row.longest_hours)?;
                out.key("from_ts")?.string(&row.from_ts)?;
                out.key("to_ts")?.string(&row.to_ts)?;
                out.key("affected")?.bool(self.affected)?;
                out.end_object()?;
            }
            KeptBody::Comment(row) => {
                out.begin_object()?;
                out.key("kind")?.string("thread")?;
                out.key("object_id")?.string(&row.object_id)?;
                out.key("repo")?.string(&row.repo)?;
                out.key("number")?;
                match row.number {
                    Some(number) => out.int(number)?,
                    None => out.null()?,
                };
                out.key("id")?.string(&self.id)?;
                out.key("tickets")?.begin_array()?;
                for ticket in &row.tickets {
                    out.string(ticket)?;
                }
                out.end_array()?;
                out.key("comment_type")?.string(&row.comment_type)?;
                out.key("outcome")?.string(&row.outcome)?;
                out.key("wasted")?.bool(row.wasted)?;
                out.key("affected")?.bool(self.affected)?;
                out.key("created_at")?;
                match row.created_at {
                    Some(created) => out.string(&iso(created))?,
                    None => out.null()?,
                };
                out.end_object()?;
            }
            KeptBody::Pr(row) => {
                out.begin_object()?;
                out.key("kind")?.string("pr")?;
                out.key("object_id")?.string(&row.object_id)?;
                out.key("repo")?.string(&row.repo)?;
                out.key("number")?.int(row.number)?;
                out.key("id")?.string(&self.id)?;
                out.key("tickets")?.begin_array()?;
                for ticket in &row.tickets {
                    out.string(ticket)?;
                }
                out.end_array()?;
                out.key("state")?.string(&row.state)?;
                for (field, value) in &row.fields {
                    out.key(field.key())?;
                    value.write(out)?;
                }
                out.key("affected")?.bool(self.affected)?;
                out.end_object()?;
            }
            KeptBody::Fields(fields) => {
                out.begin_object()?;
                for (field, value) in fields {
                    out.key(field.key())?;
                    value.write(out)?;
                }
                out.end_object()?;
            }
        }
        Ok(())
    }

    pub fn to_json(&self) -> Json {
        let mut out = crate::json::jobject();
        match &self.body {
            KeptBody::Review(row) => {
                out.set("kind", Json::from("pr"))
                    .set("object_id", Json::from(row.object_id.clone()))
                    .set("repo", Json::from(row.repo.clone()))
                    .set("number", Json::from(row.number))
                    .set("id", Json::from(self.id.clone()))
                    .set(
                        "tickets",
                        Json::Array(row.tickets.iter().cloned().map(Json::from).collect()),
                    )
                    .set("state", Json::from(row.state.clone()))
                    .set("person", Json::from(self.person.clone()))
                    .set("ball", Json::from(crate::model::REVIEW))
                    .set("hours", Json::from(self.hours))
                    .set("waits", Json::from(row.waits))
                    .set("required_hours", Json::from(row.required_hours))
                    .set("unrequired_hours", Json::from(row.unrequired_hours))
                    .set("unrequired", Json::from(row.unrequired))
                    .set("longest_hours", Json::from(row.longest_hours))
                    .set("from_ts", Json::from(row.from_ts.clone()))
                    .set("to_ts", Json::from(row.to_ts.clone()))
                    .set("affected", Json::from(self.affected));
            }
            KeptBody::Comment(row) => {
                out.set("kind", Json::from("thread"))
                    .set("object_id", Json::from(row.object_id.clone()))
                    .set("repo", Json::from(row.repo.clone()))
                    .set(
                        "number",
                        match row.number {
                            Some(number) => Json::from(number),
                            None => Json::Null,
                        },
                    )
                    .set("id", Json::from(self.id.clone()))
                    .set(
                        "tickets",
                        Json::Array(row.tickets.iter().cloned().map(Json::from).collect()),
                    )
                    .set("comment_type", Json::from(row.comment_type.clone()))
                    .set("outcome", Json::from(row.outcome.clone()))
                    .set("wasted", Json::from(row.wasted))
                    .set("affected", Json::from(self.affected))
                    .set(
                        "created_at",
                        match row.created_at {
                            Some(created) => Json::from(iso(created)),
                            None => Json::Null,
                        },
                    );
            }
            KeptBody::Pr(row) => {
                out.set("kind", Json::from("pr"))
                    .set("object_id", Json::from(row.object_id.clone()))
                    .set("repo", Json::from(row.repo.clone()))
                    .set("number", Json::from(row.number))
                    .set("id", Json::from(self.id.clone()))
                    .set(
                        "tickets",
                        Json::Array(row.tickets.iter().cloned().map(Json::from).collect()),
                    )
                    .set("state", Json::from(row.state.clone()));
                for (field, value) in &row.fields {
                    out.set(field.key(), value.to_json());
                }
                out.set("affected", Json::from(self.affected));
            }
            KeptBody::Fields(fields) => {
                for (field, value) in fields {
                    out.set(field.key(), value.to_json());
                }
            }
        }
        out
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

fn item_object_id<'a>(item: &'a Item<'_>) -> &'a str {
    match &item.body {
        ItemBody::Review(body) => &body.pr.object_id,
        ItemBody::Comment(body) => body.object_id,
        ItemBody::Pr(body) => &body.pr.object_id,
        ItemBody::Fields(_) => "",
    }
}

/// Feed one PR-family row. `wire_hours` is the `hours` term of the reference's
/// `_drill_order` (0.0 when the row has no hours field); `impact` is the
/// metric's `_drill_impact`; `rank` is the block's own order key when `order`
/// is `Order::Ranked`.
#[allow(clippy::too_many_arguments)]
pub fn feed_pr(
    rows: &mut RowSet,
    pr: &Pr,
    id: &str,
    wire_hours: f64,
    impact: f64,
    affected: bool,
    order: Order,
    rank: f64,
    fields: &[(FieldId, Scalar<'_>)],
    seq: u64,
) -> Flow {
    feed_pr_ordered(
        rows, pr, id, wire_hours, impact, affected, order, rank, &[], fields, seq,
    )
}

/// `feed_pr` with the block's own sort tuple, for a PR-shaped metric whose
/// block sorts its rows itself (`stacked_cascade`).
#[allow(clippy::too_many_arguments)]
pub fn feed_pr_ordered(
    rows: &mut RowSet,
    pr: &Pr,
    id: &str,
    wire_hours: f64,
    impact: f64,
    affected: bool,
    order: Order,
    rank: f64,
    wire: &[SortTerm<'_>],
    fields: &[(FieldId, Scalar<'_>)],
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
        body: ItemBody::Pr(PrBody { pr, fields }),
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
    fields: &[(FieldId, Scalar<'_>)],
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
        body: ItemBody::Fields(FieldsBody { fields }),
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
            out.set(self.key, Json::Array(Vec::new()));
            return out;
        }
        out.set(
            &format!("{}_total", self.key),
            Json::from(total),
        )
        .set(
            &format!("{}_affected", self.key),
            Json::from(self.counts.total.affected),
        )
        .set(
            self.key,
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
            body: ItemBody::Review(ReviewBody {
                pr,
                waits: 1,
                required_hours: hours,
                unrequired_hours: 0.0,
                unrequired: false,
                longest_hours: hours,
                first_ts: 0,
                last_ts: 1,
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
            body: ItemBody::Comment(CommentBody {
                object_id,
                repo: "demo/widget",
                number: pr_id,
                tickets: &[],
                comment_type: "question",
                outcome: if wasted { "rejected" } else { "acted_on" },
                wasted,
                created_at: Some(1),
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
            body: ItemBody::Review(ReviewBody {
                pr: &prs[0],
                waits: 1,
                required_hours: 1.0,
                unrequired_hours: 0.0,
                unrequired: false,
                longest_hours: 1.0,
                first_ts: 0,
                last_ts: 1,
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
        let mut fields: Vec<(FieldId, Scalar<'_>)> = Vec::new();
        for (seq, pr) in prs.iter().enumerate() {
            let id = pr_label(pr);
            fields.clear();
            fields.push((FieldId::Hours, Scalar::F64((seq + 1) as f64)));
            fields.push((FieldId::Censored, Scalar::Bool(false)));
            feed_pr(
                &mut rows,
                pr,
                &id,
                (seq + 1) as f64,
                (seq + 1) as f64,
                seq == 2,
                Order::Drill,
                0.0,
                &fields,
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
        let mut fields: Vec<(FieldId, Scalar<'_>)> = Vec::new();
        for (seq, pr) in prs.iter().enumerate() {
            let id = pr_label(pr);
            fields.clear();
            fields.push((FieldId::WaitingHours, Scalar::F64(1.0)));
            feed_pr(
                &mut rows,
                pr,
                &id,
                0.0,
                1.0,
                false,
                Order::Ranked,
                ranks[seq],
                &fields,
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
        let mut fields: Vec<(FieldId, Scalar<'_>)> = Vec::new();
        let mut wire: Vec<SortTerm<'_>> = Vec::new();
        let plan = [(0u64, "a", 10.0, 0i64), (1, "b", 9.0, 0), (2, "c", 1.0, 7)];
        for (seq, key, impact, sid) in plan {
            let sid_text = sid.to_string();
            fields.clear();
            fields.push((FieldId::Key, Scalar::Str(key)));
            wire.clear();
            wire.push(SortTerm::I64(seq as i64));
            feed_fields(
                &mut rows,
                key,
                impact,
                false,
                Scope::Sprint(&sid_text),
                &wire,
                &fields,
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
        let mut fields: Vec<(FieldId, Scalar<'_>)> = Vec::new();
        let mut wire: Vec<SortTerm<'_>> = Vec::new();
        let plan = [(0u64, "a", "p1", 10.0), (1, "b", "p2", 9.0)];
        for (seq, key, person, impact) in plan {
            fields.clear();
            fields.push((FieldId::Key, Scalar::Str(key)));
            wire.clear();
            wire.push(SortTerm::I64(seq as i64));
            feed_fields(
                &mut rows,
                key,
                impact,
                false,
                Scope::Person(person),
                &wire,
                &fields,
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
