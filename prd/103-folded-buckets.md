# 103 — Folded buckets: `monthday` and `monthweek`

Status: **implemented (v0.52.0).** Extends prd/96's series grammar with two
**folded** axes. Answers the question that produced it: "does the team slow down
towards the end of each month?"

## Problem

A real question — *"LLM quotas are small and reset monthly; does output fall
towards month end?"* — cannot be asked of the query layer. `series` buckets by
`day | week | sprint | month`, all of which are **contiguous time intervals**. The
analysis needed the same statistic in every month:

1. the distribution of work by **day of month** (1..31), and
2. a coarser **week of month** (1..5),

then a rate per business day and a weekday control. None of that is expressible:
`bucket: "month"` gives one number per month, `bucket: "day"` gives a time series
whose points are dates, and a client has to fetch every day across four years,
fold it, and rebuild the calendar. The question is a one-liner in every BI tool
and impossible here.

The missing concept is a **folded bucket**: many disjoint intervals (one per
month) collapsed onto one axis position ("the 1st", "week 2"). It is not a coarser
time bucket, and this PRD is careful not to pretend it is.

## What a folded axis is (and is not)

| | contiguous bucket (`day`, `week`, `month`, `sprint`) | folded bucket (`monthday`, `monthweek`) |
|---|---|---|
| point is | one half-open interval | one position on a recurring axis |
| covers | `[start, end)` | every date in the window with that position |
| points | one per interval in order | one per position, in position order |
| sum of points | the window | the window (each sample lands in exactly one position) |
| `start`/`end` | present | absent — a fold has no single interval |
| partial edges | `partial: true` on the first/last bucket | `days` / `months` counts say how much of the fold the window held |

The invariant that makes it safe: **every sample lands in exactly one bucket**, so
the series still sums to the metric's window total, and `n` reconciles.

## Decisions

### 1. Grammar

`bucket` gains two values:

- `monthday` — calendar day of month, 1..31.
- `monthweek` — week of month, 1..5, `1 + (day-1)//7`. Day 29 starts week 5 and
  no month reaches day 36, so five positions cover every real month; the axis
  declares five, not six.

Both are legal only for `shape: "series"`, like the existing buckets. Nothing
else in the grammar changes (`gap`, `group_by`, `window`, cohorts, `window_kind`,
`min_n`, `order_by` all apply).

### 2. Point shape, and the axis block

A contiguous series is unchanged. A folded series adds an axis block to the
block and uses folded points:

```json
{"bucket": "monthday",
 "bucket_axis": {"kind": "folded", "unit": "monthday", "positions": 31,
                 "folded_over": "month", "business_days": true},
 "series": [{"group": {…},
   "points": [
     {"monthday": 1, "label": "day 1", "days": 3, "business_days": 2,
      "months": 3, "n": 27, "p50": 6.1, "p85": 31.0}
   ]}]}
```

- `monthday` / `monthweek` — the position (the key a client sorts and draws by).
- `days` — how many calendar days in the window carry that position. This is the
  denominator for a per-day rate, and it is what makes the fold honest: a window
  of 10 weeks has `days: 2` or `3` for most positions, not 10.
- `business_days` — the same count, weekdays only. (Holidays are not subtracted
  here; the point says `calendar: "weekdays"` in `bucket_axis` so nobody mistakes
  it for the team calendar.)
- `months` — how many distinct months contributed, so a client can see that a
  position rests on 3 observations rather than 30.
- `label` — human text (`"day 1"`, `"week 2"`).
- **No `start`/`end`.** A folded point has no interval; emitting a synthetic one
  would invite a client to draw it as time.
- `partial` does not exist for folded points; `days`/`months` supersede it.

### 3. Aggregation and ordering

- A sample enters position `p` iff its timestamp for the metric's `window_kind`
  falls inside the window **and** `position_of(timestamp) == p`. One predicate,
  one pass — no interval list.
- Positions are emitted only when `days > 0` (the window actually contained such
  a day), in ascending order. A position with days but zero samples follows
  `gap`: `null` (default), `zero`, or dropped.
- `order_by` on a folded series may name the position key (`monthday`) and any
  aggregate; the default is position order, never "bucket start".
- `group_by` works unchanged: positions are outer, groups inner.
- Suppression (`min_n`), cohorts, `window_kind`, `explode` and the `page_equal`
  note are unchanged and apply per position.

### 4. Caps and versions

- `monthday` ≤ 31 points, `monthweek` ≤ 5, so the 60-point cap can never trip;
  the budget error stays for the contiguous axes.
- **Folded series are exempt from the 3,584 B wire *guidance*.** Measured: a
  10-year `monthday` count returns 3,630 B through the API, and count+mean with
  many groups 4,123 B — a 31-position fold has nowhere to trim without dropping
  positions the axis exists to show. The server returns it whole; the plugin's
  8 KB wire cap and the 16 KB tool budget (v0.51.1) are the backstop. A
  contiguous series still gets the refusal it always had; that path is pinned by
  a test.
- Adding an enum value is additive: `document_version` stays **2**; old documents
  remain valid and never see a folded block. `CATALOG_VERSION` is bumped because
  `bucket` is catalogue metadata.
- `registry.BUCKETS` gains the two names; `describe` (index and `shapes`) lists
  them with `kind: folded` and the positions.

### 5. Tool surface

- The plugin's closed query schema accepts `monthday` and `monthweek` (a
  misspelling still fails with `invalid_value` and the valid list — prd/99 P1).
- The mechanical summary says `series: 31 folded points (monthday)`, not
  "31 of 31 points", so a reader knows the axis is not time.
- `describe what=shapes` documents the axis block; `bucket_axis` is part of the
  response contract, so a client can branch without sniffing point keys.

## Not in scope

- **No "nth business day of month" fold.** That is a different axis (it depends on
  the calendar, and its positions shift with holidays), and `business_days` per
  point is enough to rate-normalise. Open question below.
- No change to `entity` rows, `point`, `aggregate` or `compare`; no UI.
- No timezone option: positions use the same UTC timestamps the rest of the query
  layer uses.
- No "hour of day" fold — same machinery, but no question has asked for it yet.

## Implementation sketch

| where | change |
|---|---|
| `analysis/query_registry.py` | `BUCKETS` gains the names; catalogue metadata (`kind`, positions) |
| `server/query_layer.py` | `_folded_buckets` + a `position_of(stamp)` per axis; `_series_block` selects via one predicate, not intervals; point builder emits `monthday`/`monthweek`, `days`, `business_days`, `months`; `bucket_axis` on the block; `_coarser`/budget path untouched for contiguous axes |
| `deploy/opencode-plugin/lib/query.js` | bucket enum, summary wording, `bucket_axis` passthrough |
| `tests/` | see below |

## Acceptance

| test | expectation |
|---|---|
| a fixture with a known within-month ramp (days 1–5 high, 25–end low) | `monthday` shows it; `day` does not |
| the same data bucketed `monthweek` | week 1 > week 4, monotone in the fixture |
| a 3-month window | `monthday` 1 has `days: 3`, `months: 3`; a 30-day-only position has `days: 2` |
| `business_days` | equals the weekday count of that position in the window |
| sums | the sum of `n` over folded points equals the metric's window total |
| `gap: null / zero / drop` | a no-sample position is `null`, `0`, or absent |
| `group_by` | positions outer, groups inner; counts reconcile per group |
| `order_by: ["monthday"]` | ascending; `start` never appears |
| plugin | `monthday` accepted; `monthDay` rejected with `valid`; summary says "folded" |
| versions | an old `v:2` document with `bucket: "month"` answers byte-identically |
| budget | `monthday` on a 10-year window still returns 31 points, no budget error |

## Open questions

1. **Nth business day of month.** The quota question is better answered on a
   *business-day index* (1st working day, 2nd, …, last), because months have
   20–23 of them and holiday weeks shift the calendar positions. Propose a
   separate follow-up (`bucket: "business_monthday"`) once this ships, with the
   team calendar as the source of truth — the fold machinery would be reused.
2. **Weekday control.** `days`/`business_days` lets a client compute a rate, but
   the first of a month is a different weekday each time. Is a
   `split: "weekday"` secondary axis worth it, or is per-position `n` plus a
   client-side control enough? Recommend the latter until someone asks twice.
3. **Timezone.** UTC positions for now; a team-local calendar day would shift the
   fold by 2–3 hours and belongs with the calendar work, not this.
