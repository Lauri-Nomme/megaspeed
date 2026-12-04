# Delta verification — prd/96 revision 4

Status: **confirmed with nits; the wording nits are closed on `main` (revision 4 final).**

Delta only: `prd/96-flexible-query-layer.md` at `d28360a` (revision 4), read as
the diff from `589ef16` plus the touched sections in full. No code or store
was exercised. Checks that were re-run: all 11 complete `json` blocks parse and
the schema block exposes `metrics[].window_kind`; all 12 `§` references resolve
to an existing section.

## Verdict

**Confirmed with nits.** A–D and all seven nits are closed in the body. One
wording ambiguity in the new compare rule should be fixed before implementing,
because a literal reading refuses legitimate gauge compares (new issue 1). It
is a two-word change, not a design gap. No blocker remains.

## A–D and nits

| item | status | evidence |
|---|---|---|
| A summary vs its block | fixed | §6.3: summary "review_wait for DEMO/widget: n=241, mean 4.10 h, p50 1.20 h, p85 8.00 h"; the only row carries the same repo, `n`, `mean`, `p50`, `p85` |
| B compare window kind | fixed | `window_kinds` per metric (§5.1 table, §5.2 record) and `metrics[].window_kind` in the schema (§6.2 l.304); compare "defaults to the metric's `closed_in` window kind when it has one" (§7.6); `created` + `completed` is `immature_compare` unless the window ends one p85 before the snapshot; a `closed_in` compare is "labelled non-page-equal, exactly like `clip: true`"; the `cycle` row reads `created, closed_in`, matching the record's form |
| C gauge `min_n` | fixed | "`count` and `last` are exact and exempt from `min_n`; `mean` and the quantiles use the metric's floor" (§5.6); `wip` declares `min_n: 5` (§5.2); a one-point `snapshot` "still returns its current value while its quantiles are null" |
| D left/right | fixed | §7.6: "`left` is always the older/before side and `right` the newer/after side"; `previous` = previous left, current right; annotation = before left, after right; "`delta` is `right − left`". No response example in §7.6 contradicts this |
| Nit 1 `mean_wait` | fixed | the `wip` row names its `mean` (§5.1) |
| Nit 2 `closed_in` labelling | fixed | see B |
| Nit 3 `story_count` gating | fixed | "`cohort: open` is a current-state count gated by the window: it means 'open stories created in the window'", with the 3,650-day note (§7.8) |
| Nit 4 `field_pending` comment | fixed | "default; the server detects the real value per store" (§5.3) |
| Nit 5 `where` scope | fixed | `compare` now forbids `where`; `rows` forbids `window_kind` (§7.1) |
| Nit 6 §17 M3 order | fixed | the row now reads "omit titles before numbers, then drop tail rows only if the payload alone exceeds budget" |
| Nit 7 series + groups | fixed | "the byte cap binds before the point cap (about five groups fit at 60 points each)" and the server returns `budget` (§7.3) |

## New issues

**Minor — 1. The compare refusal is not limited to completion metrics.** §7.6
says: "A metric without `closed_in`, or an explicit `created` choice with a
`completed` cohort, is refused with `immature_compare`". Read literally, the
first clause refuses every compare of `wip`, `in_flight_age` and `story_count`,
none of which declares `closed_in` (§5.1). A WIP or arrival compare ("this
sprint vs last") has no completion bias and should be allowed. §7.1 adds to the
confusion by giving `compare` the unconditional default `window_kind:
closed_in`, which those metrics do not have. *Fix:* qualify the clause — "a
metric with a `completed` cohort and no `closed_in` kind" — and make the §7.1
default read "`closed_in` when the metric has it, else the metric default".

**Nits**

- §11.2 still opens "`window_kind` per metric" (l.809) and §3 says it "is a
  metric property, not a capability" (l.76). It is now one of the metric's
  `window_kinds`, chosen per query; both sentences predate the change.
- `count_distinct` is not named with `count` and `last` in the `min_n`
  exemption (§5.6). It is exact too and should be listed.

## Remaining blockers

None. The original 30 findings and N1–N11 are intact in every area revision 4
touched (metric table, record, schema, §6.3, §7.1, §7.3, §7.6, §7.8, §17).
