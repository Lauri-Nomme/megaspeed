# 87 — Ingest and store ticket dependencies (issue links with a type)

Status: **draft; needs §8 Q1 answered.**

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
| **class** | map the type to a closed set: `blocks`, `blocked_by`, `relates`, `duplicates`, `clones`, `other`. The mapping is config (`[jira.link_classes]` / `MEGASPEED_JIRA_LINK_CLASSES`), with `other` as the fallback — exactly the `summary_class` pattern |
| **what is stored** | never the raw type name (a site can rename it, and a custom name is free text). Store `link_class`, `direction` (`in`/`out`), `other_key`, and `link_type_id` (Jira's numeric id — a number is not content, and it disambiguates two custom types that both map to `other`) |
| **symmetry** | the scrape sees both issues, so the same link arrives twice (`A blocks B`, `B is blocked by A`). Canonicalise to **one** row keyed by the sorted pair + class; the inverse direction is derived by the analysis, never stored twice |
| **direction** | store the direction **as reported by the issue that carries the link**; the payload exposes both `out` and `in` by inverting the classes (`blocks` ↔ `blocked_by`) |
| **events** | `link_added` / `link_removed`, one per canonical pair, with `{link_class, direction, other_key, link_type_id}`; natural key = `changelog:<history id>:link:<index>` for changelog items and `<key>:link:<class>:<other>` for the current-state set |
| **cap** | 200 links per issue; extras dropped **and counted** in stats (a silent truncation would make a dependency graph look complete when it is not) |
| **vocabulary** | `link_added`, `link_removed` added to `ingest/taxonomy.py:ACTIVITIES` |
| **missing link target** | the other key is stored even when that ticket is outside the configured key set (a dependency on a ticket we do not analyse is a real fact); the API marks it `known: false` |

## Storage

No schema migration. Two homes, deliberately:

1. **Current state** — the ticket's attributes: `links_out` and `links_in`, each
   a list of `{class, other, type_id}`. This is what a page reads in one call.
2. **History** — the `link_added`/`link_removed` events, so "this dependency was
   added after planning" is answerable.

The duplicate is intentional: attributes are the snapshot, events are the audit.
`--verify` asserts they agree (every attribute pair has a `link_added` event and
no `link_removed` after it); a disagreement fails the verify, which is how the
next reader finds a reducer bug.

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
- a custom type the config does not map → `class: other`, `type_id` preserved,
  and the raw name is **absent from the store** (asserted);
- a changelog `Link` item → `link_added` at its timestamp; a removal →
  `link_removed`; a re-run writes none;
- 201 links → 200 stored, 1 counted as dropped;
- a link to a key outside the ticket scope → stored, exposed with
  `known: false`, and **not** turned into an object;
- attributes and events agree (`--verify` passes; a hand-broken fixture fails).

API: `/api/ticket` exposes `links.out` / `links.in` with the derived inverse and
`since`; a ticket with no links has empty lists, not absent keys.

## Open questions

1. **Which link types does your Jira actually use**, and which of them mean
   "dependency" for planning? (Proposed default mapping: `Blocks` →
   `blocks`/`blocked_by`; `Relates` → `relates`; `Duplicate` → `duplicates`;
   `Cloners` → `clones`; everything else `other`.) A link type people use
   informally ("see also") should stay `other`, not become a false dependency.
2. Is dependency ever expressed as an **epic link** or a custom field on your
   site rather than an issue link? (The epic link is already stored as
   `epic_key`; a custom "depends on" field would be a second source.)
3. Do you want the **inverse edges materialised** in the store, or derived at
   read time? (Proposed: derived — one row per canonical pair is the smaller
   truth, and the derivation is a five-line function.)

## Non-goals

No critical-path computation, no ticket-level blocking map, no UI change in this
PRD. Those are consumers, and they get their own units once the data is verified
in a store.
