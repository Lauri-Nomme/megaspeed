# The court, the flatten, and the folds

Three questions about the substrate the metrics read: what the court is, whether
the flatten should happen during the build, and whether the 27 metric folds can
be one fold. The answers are measured where a measurement exists and marked as
estimates where one does not.

## 1. What the court is

The ball court is the **reconstructed PR review timeline**. For each PR the
loader walks its events in time order as a state machine — who holds the ball
(author, review, rework, CI, sentinel), which reviewers are pending or approved,
whether the author still owes something — and closes one **interval** every time
the state changes.

On this store (v0.57.1, days=1882):

| | |
|---|---:|
| PRs | 2,758 |
| events read (replies excluded) | 79,626 |
| intervals | 34,721 |
| court, resident in the Rust binary | ~237 MB (was 313 before the interval owner) |
| court, Python (`_analysis_bundle` peak minus interpreter) | ~200 MB |

It holds, per PR: the PR row, its events (raw attributes), its commits, its
intervals. Globally: the flat interval list, the snapshot, the sentinel and bot
sets. It is cached per store version on both sides (Python's `_analysis_bundle`,
Rust's `payload::Inputs`), because a warm request must not pay 0.44 s to rebuild
it.

## 2. Why the court is not a push pipeline

```
store tables → group events per PR, sort → per-PR state-machine walk →
price in business hours → flatten + sort → Court → 27 metric folds
```

Three properties make it a **shared working set** rather than a stream:

1. **The walk is sequential inside a PR.** Interval *n+1* is a function of the
   state after interval *n*; there is no fan-out inside a PR.
2. **The consumers need global aggregates.** Medians and nearest-rank
   percentiles across all PRs, a fully sorted interval list, a parent-key census
   over the whole store. No consumer can say "enough" before the end.
3. **The consumers need random access and re-reads.** `by_pr`, episodes, facts,
   cycles and survival all go back over the same PR timelines, in different
   orders, several times.

A push design is possible only as **one producer per PR** feeding per-PR
consumers, with the global aggregates handled separately — that is a real
redesign, and it would trade memory for recomputation on every request. The row
pipeline fits the *derived* data (rows are produced once and consumed by a
prefix selector); the court is the opposite shape.

What it does mean is that the court's memory is **representation, not flow**:
retained events and retained intervals. The two contained levers:

* **project event attributes at load** — **done** (`976db55`): `Attributes` is a
  closed struct, and a test scans the crate for attribute-key literals so a new
  read fails loudly instead of silently returning `None`. Measured **−38 MB**
  (293 → 255 MB peak, load 0.419 → 0.380 s), not the 60–85 MB estimated: the
  5.6 MB of raw JSON is ~71 B/event over 79,626 events, and the `Value` overhead
  being removed is ~330 B/event, not a multiple of the payload.
* **one owner for intervals.** See §3: the flat list is a full copy of every
  interval.

## 3. Q1 — can the flatten happen during the build? Would it help?

What the flatten is:

```rust
for state in prs.iter_mut() { price(&mut state.intervals, calendar); }   // per PR
let mut intervals = Vec::new();
for state in &prs { intervals.extend(state.intervals.iter().cloned()); } // the copy
intervals.sort_by(|l, r| (l.start, &l.object_id).cmp(&(r.start, &r.object_id)));
```

**Flattening earlier does not avoid the sort.** The sort is over intervals from
every PR, so it cannot start before the last PR is walked — whether the
intervals were pushed as each PR finished or collected at the end, the sort is
still a barrier and still 34,721 elements.

**It does not remove the copy either, as long as both views are owned.** The
per-PR lists are needed (seven call sites iterate `state.intervals`), and the
flat list is needed by the blocks that walk all intervals. Two owners of the
same data means one clone, and that clone is ~50 MB and ~0.04 s
(`flatten + sort` in the phase trace).

What *would* help, and is worth doing with the same change:

* **make the flat list the only owner** and let each PR keep **indices** into
  it (`Vec<u32>`): 34,721 indices are 139 KB instead of a second copy of ~50 MB
  of intervals. The sort then reorders the flat list, so the per-PR index lists
  must be rebuilt after it (one pass) or replaced by a sorted *view*
  (`Vec<u32>` of positions) that blocks iterate instead.
* the per-PR interval lists are read in start order, which the flat list's sort
  already provides; a per-PR index list can be produced in the same pass that
  groups `by_pr` in the substrate.

**Verdict:** flatten-as-you-build is not a win by itself; **one owner + indices**
is ~50 MB and removes a 0.04 s copy. It is a model change across ~7 call sites,
gated by the court dump and every block diff.

**Done** (`0993568`). `Court.intervals` is the only owner; a PR records
`interval_start`/`interval_len` and the walk pushes straight into the flat
vector, so a per-PR slice is contiguous and needs no vector at all. Time order is
`Court.order: Vec<u32>`, sorted by `(start, object_id)`.

| | before | after |
|---|---:|---:|
| `--json` peak RSS | 348.5 MB | **293.1 MB** |
| `--load` peak RSS | 300.7 MB | **236.6 MB** |
| load | 0.497 s | **0.419 s** |
| flatten + sort | 0.047 s | **0.001 s** |

The court dump is byte-identical to the parent, all 31 block names diff 0 at both
windows, and the body diff is 0 in all four configurations. Two order-sensitive
sites (`vacation_blocking`'s per-object accumulation, `delivery`'s benchmark
cohorts) deliberately still walk `court.ordered()` rather than the build order,
so their sums stay bit-identical rather than merely equal.

## 4. Q2 — are the metrics one fold or 27? Could they be one?

Today: **27 separate folds over a shared substrate.** What is already shared is
the expensive part — the events are grouped once (`by_pr`), the review and author
episodes are built once, per-PR facts once, stories' cycles once, and the
survival fit once. What is *not* shared is each block's own walk of those
structures and the rows it builds: the 27 folds are 0.225 s of the body at
days=1882, and each PR-row metric (eight of them) walks the same cohort of 2,758
PRs on its own.

**Could it be one fold?** For metrics that iterate the same collection with
independent state, yes — this is loop fusion, and the shapes group naturally:

| source shape | metrics |
|---|---|
| PR (cohort) | time_to_first_review, cycle_time, flow_efficiency, survival, rework_loops, pr_size, rebase_waste, conformance |
| interval | flow_efficiency's share, sentinel_tail, delivery elapsed |
| story (Jira) | wtd, sprint_delivery, carry_over, jira_conformance, point_churn, worklog |
| thread | comment_tax |

The eight PR-row metrics are the obvious first fusion: one walk of the cohort
feeding eight sinks (the row pipeline already has the sinks; only the producer
is per-metric today).

**What it buys, honestly:** fewer traversals, but the traversals are cheap
relative to row building and JSON — expect allocation and code savings more than
time. The measured substrate is 0.029 s; the folds are 0.225 s and most of that
is per-row work that a fused loop still does, once per metric.

**What it costs:** metric state becomes coupled in one loop; ordering
requirements multiply (sentinel tail walks intervals in reverse; the PR metrics
sort by different keys; a fused loop must not change any of them); and the
"one producer per metric" shape is what makes the current gates tractable. Do it
**per source shape**, not as one giant fold, and keep each metric's sink
independent: producer per source, consumer per metric.

## 5. Done: what the court costs now

The five steps were taken, each gated on the byte-identical court dump, all 60
block diffs and the four body configurations:

| step | lever | peak | load |
|---|---|---:|---:|
| — | before | 349 MB | 0.419 s |
| 1 | one owner for the intervals (`0993568`) | 293 MB | 0.380 s |
| 2 | event attributes projected (`976db55`) | 255 MB | 0.380 s |
| 3 | interned interval strings, one identity per PR (`dbb838e`) | 225 MB | 0.378 s |
| 4 | events parsed straight into their PR (`868f7b9`) | 225 MB | 0.378 s |
| 5 | objects, threads and people streamed (`35cfcb0`) | 220 MB | 0.326 s |

The request peak is now ~220 MB against Python's 400 MB, and the warm body is
0.152 s against 0.574 s. What remains is a single copy of 79,626 events (each
still owning `key`/`activity`/`actor`/`repo` strings and a `people` vector) and
the intervals' person lists. The one material lever left is dropping the
loader-only event fields (`repo`, `pr_id` are read nowhere outside `load.rs`) and
interning the repeated event strings — a small closed table, like the interval
interner, worth perhaps 20-30 MB.

## 6. Recommended order

1. finish the row-pipeline rollout (PR family done; story family and the
   `delivery_list → stale_prs` pair remain);
2. **one owner + per-PR indices** — removes the interval copy (~50 MB, 0.04 s);
3. **project event attributes** — the largest retained term (~60–85 MB,
   estimate);
4. **fuse the PR-row folds** — one cohort walk, eight sinks (time/allocation,
   small);
5. **interval compaction** — **done** (`dbb838e`): interned `&'static str` for
   every closed-set field (`phase`, `ball`, `kind`, `activity`, `evidence`,
   `by`, `author`, `ball_person`, `repo`), the PR's `object_id` as an interned
   handle and its `tickets` as one shared slice, the four person lists as
   `Vec<&'static str>` and `holder_hours` as a sorted vector. Peak 250 → 217 MB,
   load 0.410 → 0.408 s, court dump identical, all 60 block diffs and the four
   body configurations at 0. The remaining per-interval heap is the four person
   lists and the holder vector (a few MB); a bitset or a PR index would buy
   single-digit MB for an order-sensitive remap, which is not worth it.

The load-time peak (`--load` 201 MB) is a **transient**, not the court: every
parsed event is held before grouping, then the court is built. Streaming the
parse into the per-PR vectors is the next step, not another interval packing.

## 7. Gates

Everything above keeps the same contract, so every step is gated the same way:

* `--court-dump` byte-identical (34,721 intervals) for load changes;
* every block diff 0 at days=28 and 1882;
* the body diff 0 at four configurations (28/1882 × team/person);
* peak RSS before/after, and body time before/after (a memory change that costs
  the port's time advantage is not a win).

## 8. What is *not* on this list, and why

* **Streaming the court away** (rebuild per request instead of caching): trades
  0.44 s per request for ~313 MB; the warm path is the product, so no.
* **A single global fold over everything**: coupling without a measured win, and
  the ordering requirements differ per metric.
* **Approximate statistics** (sketches for medians/p90): changes answers; the
  Python is exact and so is the port.
