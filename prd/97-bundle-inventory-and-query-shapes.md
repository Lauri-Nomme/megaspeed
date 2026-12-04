# 97 — What the bundle already holds, and which query shapes that unlocks

Status: **analysis / draft. No implementation.** Companion to prd/96 (the query
layer). This asks a narrower question: *is the vocabulary in 96 enough for the
data the service already has in memory?*

## 1. The bundle is much bigger than the first registry

`_analysis_bundle` is built once per (tenant, store stamp, calendar) and shared by
every request. Its slots are not just "the pages' inputs"; they are facts:

| slot | what it is | live size (this store) |
|---|---|---|
| `court.intervals` | one row per **holder × PR × phase × time span**: phase, ball, holder set, roster, pending, approved, author-debt, ready, CI, abandoned, per-holder business hours, kind/evidence | **32,237** |
| `court.prs` | PR header + its events + commit timestamps + intervals | 2,574 PRs, 16,605 commits, 5,545 pushes |
| `jira.stories` | STORY header + events + PR links + cycle memo: state, created/closed, points, epic, issue type, target window, assignee/reporter split, links in/out | 2,320 stories |
| `jira.sprints` | sprint band: dates, length, goal class, committed/adopted, done by close, carry, outcomes | 106 sprints |
| `jira.epic_objects` | EPIC key/state/timestamps | 71 epics |
| `threads` | review threads with `comment_kind`, `thread_outcome`, classifier version, severity, anchor, PR/repo/times | 12,938 threads |
| worklogs | `worklogged` events (14,368) with seconds and logger | inside story events |
| `sizes` | diff size / lines added/removed when the scrape captured them | optional, partial |
| `benchmarks` | per-segment cohort medians/p85 (the ticket view's thresholds) | derived |
| calendar, bots, sentinels | business-hour clocks, actor kind, sentinel gate | config |

Not in the bundle: titles (browser-only), comment text (never), annotations (read
separately), and the two pending ingest fields (targets, dependencies) which are
present as fields but empty on this store.

The fact grain matters more than the count. The interval table alone can answer
"who held this, when, for how long, with whom, and were they still required" —
which is most of the per-person question that started this.

## 2. Fact families and the questions they unlock

| family | grain | what it enables | registry has it? |
|---|---|---|---|
| holder interval | PR × holder × phase × span | waits, WIP over time, queue length, point-in-time holders, concurrency, handovers, review load, per-holder business hours | partly (`review_wait`) |
| PR header | PR | cycle, size, commits, state, repo, author, tickets | partly (`cycle`) |
| PR event | event | first review, rounds, pushes, approvals, rebases, abandoned, event timelines | no |
| story | story | segments, censoring, cycle, points, issue type, owner split, target, links | no |
| story event | event | status/sprint/assignment/refinement history, worklogs | no |
| sprint | sprint | commitment, adoption, done-by-close, carry, goal class, on-time share | no |
| epic | epic | children roll-up, state, target, dependency graph | no |
| thread | thread | comment tax, review/CI/admin/bot classes, outcomes, first-review candidates | no |
| worklog | event | logged vs active, delay buckets, per-person/per-week trust | no |
| benchmarks | segment cohort | "over p85" thresholds, band membership | no |
| annotation | window | before/after comparisons | no |

Approximately **ten of the thirty-plus fact families** are first-class metrics in
the prd/96 registry draft. The rest are reachable only through bespoke digests, or
not at all.

## 3. The shapes these facts unlock

Ten shapes cover what the bundle can answer. "96" is the coverage in the current
design.

| # | shape | example from this bundle | 96 |
|---|---|---|---|
| S1 | aggregate by dimension | median wait by person/repo | **yes** |
| S2 | distribution / quantiles | one person's p50/p75/p85 wait | **yes** |
| S3 | bucketed series | weekly p85 wait, sprint-on-sprint delivery | **partly** — `group_by: day` implies it, but no bucket/gap/business-day contract |
| S4 | point-in-time / overlap | who held PR X on date D; WIP at 14:00; pending set at merge | **no** |
| S5 | entity rows / timeline | PRs waiting > 40 h with owner and ticket; a story's event trail | open question only |
| S6 | compare / cohort | this window vs previous; before/after an annotation; sprint N vs N−1 | **no** |
| S7 | joined dimensions / graph | wait by epic (PR → ticket → epic); story → sprint → goal class | **no** — dimensions listed, no join or fan-out policy |
| S8 | absence / negative predicate | stories with no PR; Done with an open PR; epics with no target; never reviewed | **no** — filters are equality only |
| S9 | correlation / histogram / threshold | size vs wait; rounds histogram; share over p85 | **no** |
| S10 | survival / censoring | time-to-merge including open PRs; story cycle with right-censoring | **no** (a digest concern, see §7) |

So: **the core of 96 is right (S1+S2), one shape is half-specified (S3), and six
shapes the bundle fully supports are missing.** That is the honest answer to "is
everything covered?" — no. It is not a different protocol; it is a wider
vocabulary.

## 4. What each missing shape needs, concretely

### S4 — point-in-time and overlap

The interval table is the reason this is cheap: `start ≤ t < end`, and the row
carries `ball_people`, `roster`, `pending_all`, `approved`, `author_open` already.
Needed in the query document:

```json
{"shape": "point", "at": "2026-11-20T14:00:00Z",
 "fact": "holder", "filters": {"pr": ["DEMO/widget#123"]}}
```

This is not "WIP as a metric": it is a *filter on time*, not a window over
samples. The current WIP gauge (`sample: day`) approximates it; a real point
query answers "who is holding it right now", "how many were pending when it
merged", "what was the roster on the 14th".

### S5 — rows and timelines

The bundle already holds every event the pages render. A row shape needs:

- a declared row **entity** (`pr`, `story`, `thread`, `sprint`, `epic`,
  `worklog`, `handover`), not a free table;
- an **allowlisted field set** per entity (no comment text, no titles);
- `order_by` a metric, `limit` bounded, `fields` optional;
- for timelines, `order_by: ["ts"]` plus the allowlisted event fields.

This is how "which PRs are waiting > 40 h" and "what happened to this ticket"
stop being digests and become one query.

### S6 — compare

The data supports at least three comparisons, and they are different:

- **previous window** (the flow digest already computes this by hand);
- **paired cohorts** (sprint N vs N−1, repo A vs B);
- **before/after an annotation** (the intervention table carries the window).

The response must carry both populations and their `n`; a delta without its two
samples is the B1 bug from round 1 in a new place.

### S7 — joins without fan-out lies

A PR names **many** tickets (`ticket_keys` is a list); a story names one epic; a
ticket names one sprint. `group_by: ["epic"]` on PR waits therefore has a
**fan-out policy** to declare:

- `explode` — a PR appears once per ticket (hours double-count across tickets);
- `primary` — the first/owning ticket only (may undercount);
- `all` — attribute to every ticket but divide hours (a new convention).

96 lists dimensions but not their join path or multiplicity. Without that, the
query layer can silently double a number — the exact class of bug the last two QA
rounds were about.

### S8 — absence predicates

Half of the hygiene digest is a negative: no PR, no target, no links, no boundary,
Done with an open PR. Equality filters cannot say "has no related row". Two clean
options:

- declare **boolean dimensions** on the fact (`has_pr`, `has_target`,
  `has_links`, `merged_open`, `boundary_missing`, `unobserved`) computed by the
  same functions the hygiene page uses;
- support `exists` / `not_exists` over a declared relation.

The first is smaller, testable and matches the page definitions; the second is
more general but invites join complexity. Prefer boolean dimensions first.

### S9 — correlation, histogram, threshold

The bundle has both sides of each pair (size vs wait, rounds vs cycle, points vs
cycle), and `rules.histogram`/`pr_size_distribution` already compute shapes the
query layer does not expose. Three additions, each with a stricter `min_n`:

- `agg: "corr"` (and maybe `slope`) on a declared pair;
- `agg: "histogram"` with declared edges (the page's bins, not model-chosen);
- `reference: {metric, quantile}` so "share over p85" is a threshold count, not a
  model-side comparison of two calls.

### S10 — censoring

Open PRs and open stories are **not** samples of completed cycle time; they are
censored. The current digests say so in caveats, but a generic quantile query
would silently drop them. The registry needs a `cohort` field on each metric
(`completed` vs `opened`, `merged` vs `open`) and the query must state which;
survival curves themselves stay a digest (they are inference, not a slice).

## 5. The registry already exists three times

An important finding: this repo does not start from zero.

- `analysis/trend.py` has a **metric catalogue**: id, label, unit,
  `higher_is_better`, definition, `min_n`, bucket kinds, and a per-metric ×
  bucket floor (`min_n_rule`, with the sprint special case). It is a series
  registry.
- `rules.metrics()` returns ~27 metric blocks with `available`, `n`, basis notes
  and rows — a metric catalogue with definitions.
- `jira.metrics()` returns the Jira-side metrics with their populations.

The query registry should be **the unification of these three**, not a fourth
list. Concretely: every metric in the registry names the function that computes
it (as `trend.METRICS[*].definition` already does), so agreement is structural
rather than re-tested field by field.

The corollary: adding a metric to the query layer should mean *adding one
definition*, not a new endpoint, a new digest, a new plugin tool and a new test
file.

## 6. Materialisation map (only if latency demands it)

The warm bundle already makes this cheap: 32k intervals, 8.9k review episodes in
0.04 s. If a fact family needs DuckDB execution, the tables are:

| table | rows | grain |
|---|---:|---|
| `fact_holder_interval` | 32,237 | PR × holder × phase × span |
| `fact_wait_episode` | ~9,000 | person × PR × contiguous wait |
| `fact_pr` | 2,574 | PR |
| `fact_story` | 2,320 | story |
| `fact_story_segment` | ~10 × stories | story × segment |
| `fact_sprint` | 106 | sprint |
| `fact_thread` | 12,938 | thread |
| `fact_worklog` | 14,368 | worklog |
| `gauge_wip_daily` | people × days | person × day |

All small. `group by` + `quantile_cont` over this is milliseconds; the
materialisation is for persistence across processes and for keeping the query
path independent of the Python loaders, not for raw speed today.

## 7. What should still be a digest

The query layer returns **slices**. These are not slices and should stay fixed:

- the constraint verdict and the lever ranking (choosing the population is the
  analysis);
- the sprint forecast and its refusal (a model, not an aggregate);
- the policy-lab simulation (expensive, inferential);
- before/after **inference** (bootstrap CI, Mann-Whitney) — the comparison table
  can come from S6, the verdict cannot;
- narrative compositions (epic's stuck story, hygiene's four lists, "why late")
  where the digest decides which five rows matter.

Rule: if the answer needs a *decision about what matters*, it is a digest; if it
needs a *slice of a declared fact*, it is a query.

## 8. Revised corpus by shape

Add to the flex corpus one or two questions per shape:

| shape | question |
|---|---|
| S1 | "median wait by repo, 28 d" |
| S2 | "one person's wait at p50/p75/p85" |
| S3 | "weekly p85 wait, last 12 weeks" |
| S4 | "who is holding PR #123 right now" / "WIP at the sprint's midpoint" |
| S5 | "PRs waiting > 40 h, with owner and ticket" |
| S6 | "wait this sprint vs last" / "before and after the annotation" |
| S7 | "wait by epic, exploding multi-ticket PRs" |
| S8 | "stories with no PR, by epic" / "epics with no target" |
| S9 | "PR size vs first-review wait" / "share of reviews over p85" |
| S10 | "time to merge, completed and censored, stated" |

## 9. Design deltas to prd/96

1. Add `shape` to the document: `aggregate | distribution | series | rows |
   point | compare` (S1/S2 are the current default).
2. Add `bucket` with an explicit contract: `day | week | sprint | month`,
   business-calendar alignment, gap policy, and the trend catalogue's `min_n`
   floors.
3. Filters: `eq/in`, `range` (numeric/time), and declared `boolean` dimensions
   for absence. No expressions.
4. `order_by` + `limit` for `rows`, with per-entity field allowlists.
5. `compare: {mode: previous | cohort | annotation, …}` returning both
   populations and their `n`.
6. Dimensions catalogue with **join path, cardinality and fan-out policy**.
7. `reference` for threshold counts, and `corr`/`histogram` aggregates with
   their own `min_n`.
8. `cohort` on each metric (`opened` vs `completed`, `merged` vs `open`) so
   censoring is a declared choice, not a silent drop.
9. Build the registry by unifying `trend.METRICS`, `rules.metrics`,
   `jira.metrics`; each metric names its function.
10. Keep `describe` + `query` as the only new tools; the vocabulary grows, the
    tool surface does not.

## 10. Phases

| phase | what | effort |
|---|---|---|
| 0 | unify the three catalogues; add `shape`/`cohort` to the document | ½ day |
| 1 | S1/S2/S3 over holder intervals + PR/story facts | 1½ days |
| 2 | S8 boolean dimensions + S5 rows with allowlists | 1 day |
| 3 | S4 point/overlap + S7 join policy | 1 day |
| 4 | S6 compare + S9 reference/histogram/corr | 1 day |
| 5 | materialised facts only if p95 latency misses | 1 day |

## 11. Open questions

1. **Point queries after a store reload**: the intervals are in memory; is
   "now" always the store snapshot, or the wall clock? (It must be the snapshot,
   and the response must say so.)
2. **Fan-out default** for multi-ticket PRs: `primary` is the least surprising
   for per-ticket reporting, `explode` for per-ticket workload; the metric may
   need to declare one rather than the query.
3. **Rows and privacy**: which fields are allowlisted, and is a row list a
   product surface or an agent-only convenience?
4. **Histogram bins**: reuse the page's bins (and version them) rather than
   accepting edges from the model.
5. **Do queries run against the bundle or materialised tables?** Start with the
   bundle (measured cheap); keep the fact tables as the fallback.
6. **One document or named queries** for repeated shapes: the corpus should
   decide.

## 12. One incidental finding

While inventorying: `BallCourt.open_prs` checks `pr.get("closed_at")`, but PR
dicts carry `closed_ts` — so the property returns every PR as open. It appears
unused today (nothing calls `.open_prs`), which is why it has not mattered; a new
fact table must not copy it. Worth a one-line fix in a later change, not here.

## Decision

**prd/96 is the right protocol and the wrong-sized vocabulary.** Keep the JSON
document + registry + `describe`/`query`. Extend it with the six missing shapes,
declared join/fan-out and absence dimensions, cohorts for censoring, and a
unified registry built from the three catalogues that already exist. The bundle
already holds the facts; the work is vocabulary and execution, not collection.
