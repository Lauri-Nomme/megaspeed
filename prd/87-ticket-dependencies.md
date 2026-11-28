# 87 — Ingest and store ticket dependencies (issue links with a type)

Status: **implemented (v0.26.0); live ingest pending the Monday re-scrape.**

## Problem

The store has no notion of one ticket depending on another. `/api/blocking`
answers "who is blocking whom" from **people and roles** — it is a wait-graph over
PR holders, not a work-item graph. `level=ticket` is rejected. So:

- an epic page cannot show that story A waits on story B (prd/84 had to omit a
  "blocks" column and refuse a critical path);
- a sprint cannot answer "which of these 39 at-risk stories are waiting on
  something *outside* the sprint";
- the Blocking map cannot show a ticket edge even when Jira has one.

Jira holds exactly this: `issuelinks`, each with a **link type** (`blocks`,
`is blocked by`, `relates to`, `duplicates`, `clones`, custom) and the other
issue's key.

## What is ingested

From the issue payload (the scrape already fetches `expand=changelog`; add
`issuelinks` to the requested fields):

```json
{"type": {"id": "10000", "name": "Blocks", "inward": "is blocked by", "outward": "blocks"},
 "outwardIssue": {"key": "DEMO-123"}}
```

and the changelog item `field: "Link"` with `fromString`/`toString` for links
added or removed after creation.

## Rules

| item | decision |
|---|---|
| **class** | map the type **and the direction** to a closed set: `blocks`, `blocked_by`, `relates`, `duplicates`, `clones`, `other`. Config `MEGASPEED_JIRA_LINK_CLASSES` = `Type=outward/inward` per type, e.g. `Depend=blocked_by/blocks,Relations=relates/relates`. Direction matters because sites orient a type either way (see §Probed) |
| **what is stored** | **the exact type name too** (`link_type`: `"Blocks"`, `"Cloners"`, a site's custom name), because a link type is *configuration*, not scraped content — it is not a comment, a description or a person's text. Plus `link_class` (closed, for grouping and cross-site comparability), `link_type_id` (Jira's numeric id, stable across a rename), `direction`, `other_key` |
| **symmetry** | the scrape sees both issues, so the same link arrives twice (`A blocks B`, `B is blocked by A`). Canonicalise to **one event pair** keyed by the sorted key pair + type, so the history is not duplicated |
| **direction** | materialise **both sides** in the ticket attributes using the configured outward/inward class (see §Performance); the events record the direction as reported |
| **inverse** | the inverse of a `blocks` edge is `blocked_by` and vice versa; `relates`, `duplicates`, `clones` are symmetric |
| **events** | `link_added` / `link_removed`, one per canonical pair, with `{link_class, direction, other_key, link_type_id}`; natural key = `changelog:<history id>:link:<index>` for changelog items and `<key>:link:<class>:<other>` for the current-state set |
| **cap** | 200 links per issue; extras dropped **and counted** in stats (a silent truncation would make a dependency graph look complete when it is not) |
| **vocabulary** | `link_added`, `link_removed` added to `ingest/taxonomy.py:ACTIVITIES` |
| **missing link target** | the other key is stored even when that ticket is outside the configured key set (a dependency on a ticket we do not analyse is a real fact); the API marks it `known: false` |

## Storage

No schema migration. Two homes, deliberately:

1. **Current state** — the ticket's attributes: `links_out` and `links_in`, each
   a list of `{class, type, type_id, other}`. This is what a page reads in one
   call.
2. **History** — the `link_added`/`link_removed` events, so "this dependency was
   added after planning" is answerable.

### Performance: materialise both directions

Deriving the inverse at read time means, for one ticket, scanning every other
ticket's links to find those pointing at it — an O(n) scan per page and a second
implementation of the graph. Materialising the pair at write time costs two small
attribute entries and makes every read **one object**: `links_out` on A,
`links_in` on B. The events stay one pair (no duplicated history), so the audit
path does not grow.

`--verify` asserts the two representations agree — every attribute pair has a
`link_added` event and no later `link_removed`, and every surviving event pair is
present on both tickets. A disagreement fails the verify, which is how the next
reader finds a reducer bug instead of a DM finding a missing edge.

## API

- `/api/ticket/{key}`: `links: {out: [...], in: [...]}`, each entry
  `{class, other, type_id, known, since}` (`since` = the `link_added` timestamp).
- `/api/objects`: attributes pass through.
- **Not in this PRD:** a ticket-level `/api/blocking`. It becomes possible the
  moment the data lands, and it is the natural next consumer (prd/84's "blocks"
  column, prd/85's "waiting outside the sprint"), but it is a metric change and
  gets its own unit.

## Backfill

A re-scrape of the same ticket scope: attributes are rewritten from the current
`issuelinks`; the changelog adds the historical add/remove events where Jira
still reports them. Idempotent by the canonical natural key.

## Tests

Reducer fixtures (`tests/test_jira_pipeline.py`, `test_jira_client.py`):
- a `blocks` link → one `link_added` with `class: blocks`, `direction: out`,
  `other_key`; the inverse is **not** stored on the other ticket when it is also
  scraped (dedupe asserted by scraping both sides in the fixture);
- a `relates to` link reported on both sides → one row, `class: relates`;
- a custom type the config does not map → `class: other`, `link_type` **and**
  `type_id` preserved (the exact name is config, not content);
- a changelog `Link` item → `link_added` at its timestamp; a removal →
  `link_removed`; a re-run writes none;
- 201 links → 200 stored, 1 counted as dropped;
- a link to a key outside the ticket scope → stored, exposed with
  `known: false`, and **not** turned into an object;
- attributes and events agree (`--verify` passes; a hand-broken fixture fails).

API: `/api/ticket` exposes `links.out` / `links.in` with the derived inverse and
`since`; a ticket with no links has empty lists, not absent keys.

## Probed on the live site (2026-11-29)

Two link types are in use, and **one of them is oriented the opposite way from a
naive mapping**:

| id | name | inward (on A, about B) | outward (on A, about B) | class on A |
|---|---|---|---|---|
| **10040** | **`Depend`** | "is prerequisite for" | **"depends on"** | outward ⇒ **`blocked_by`**; inward ⇒ `blocks` |
| 10021 | `Relations` | "relates to" | "relates to" | `relates` (both) |

A sample: `DEMO-54265 --Depend(outward)--> DEMO-53025` means **54265 depends on
53025** — so 54265 is `blocked_by` 53025, and 53025 `blocks` 54265. Mapping
`Depend` outward to `blocks` (the way a type literally named "Blocks" would) would
have produced **a graph pointing the wrong way**: the dependent ticket would look
like the blocker.

Hence the config is per type **and per direction**, not per type alone:

```
MEGASPEED_JIRA_LINK_CLASSES="Depend=blocked_by/blocks,Relations=relates/relates"
```

Defaults when unset: `Blocks` = `blocks/blocked_by`, `Relates|Relations` =
`relates/relates`, `Duplicate(s)` = `duplicates/duplicates`, `Cloners|Clones` =
`clones/clones`, anything else `other/other`. Volume is modest (15 links on one
sampled issue), so the 200 cap is a guard, not a limit in practice.

## Resolved (2026-11-28)

1. **Exact types are imported as well as the class** — a link type name is
   configuration, not content, so `link_type` carries it verbatim and
   `link_class` stays for grouping. The mapping is per type **and direction**
   (`Depend=blocked_by/blocks`), and an unmapped type is `other` — never a false
   dependency.
2. **Inverse edges are materialised at write time** (both directions in the
   attributes, one event pair). Read cost is one object per ticket; the derive
   alternative is an O(n) scan per page.
3. Whether a "depends on" custom field exists on your site is the one thing still
   open — the console probe in prd/86 §10 would show it alongside the link types.

## Nothing may crash without the data

Monday's re-scrape is the first store that has links; until then the API returns
`links: {out: [], in: []}` for every ticket and **no consumer may treat that as
"this ticket has no dependencies"** in a way that changes a layout or a metric.
Concretely: no `blocks` column, no empty dependency panel, no `0` rendered for a
store that has never ingested a link — the epic page (prd/84) and sprint page
(prd/85) gate on a payload-level capability flag, and a test renders both from a
pre-87 fixture and asserts the output is byte-identical to today.

## Non-goals

No critical-path computation, no ticket-level blocking map, no UI change in this
PRD. Those are consumers, and they get their own units once the data is verified
in a store.
