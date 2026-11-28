# 86 — Ingest and store the target end (due date), and split assignee from reporter

Status: **draft; needs one answer (§8 Q1) before dispatch.**

## Problem

Two facts a delivery manager asks for on every ticket are not in the store:

1. **The target end** ("when is this due"). Jira holds it on the ticket; the
   scrape does not read the field, so no view can show it and no metric can
   compare it against a forecast. prd/84 had to design an epic page with no
   target line because of this.
2. **Who owns it, as opposed to who reported it.** The reducer stores
   `actor = assignee or reporter` (`ingest/jira_pipeline.py::_reduce_story`
   and `_reduce_epic`). That is fine for "who touched this" but it makes
   **unassigned tickets look owned by their reporter**. The epic page (prd/84)
   would print a reporter as the epic owner, and "unassigned" — the one state
   where the action is *assign it*, not *chase someone* — cannot be expressed.

Both are cheap to fix in one pass over the same reducer, and both are
prerequisites for the epic and sprint surfaces to be honest.

## Scope

Ingest, store and expose. **No UI in this PRD** — prd/84 and prd/85 consume the
fields once they exist. No metric, no target-vs-forecast rule.

## 2. Target end

| item | decision |
|---|---|
| Jira field | `duedate` (date-only, `YYYY-MM-DD`). Configurable for a site whose "target end" is a custom field: `MEGASPEED_JIRA_DUE_FIELD` (a field id or name, resolved the way the epic-link and points fields already are) |
| stored form | ISO date string `YYYY-MM-DD`, **no time, no timezone** — inventing an end-of-day time would make it a timestamp and invite a false "hours late" |
| where | `STORY` and `EPIC` object attributes: `due` (string or absent) |
| history | changelog items on `duedate` become a **`due_changed`** event: `{from, to}` (both `YYYY-MM-DD`), natural key `changelog:<history id>:duedate:<index>` — the same pattern as `status`/`assignee`/`points` |
| emptiness | absent field ⇒ attribute omitted, never `null`, never `""` (the store's existing convention) |
| vocabulary | `due_changed` added to `ingest/taxonomy.py:ACTIVITIES` (the closed set the API's `?activity=` filter validates) |

Why the event matters: a target that moved has a *date it moved*, and "the
target slipped twice" is a different fact from "the target is in three weeks".
Storing only the final value loses it.

## 3. Assignee vs reporter

| item | decision |
|---|---|
| attributes | `assignee` (pseudonym or omitted) and `reporter` (pseudonym or omitted) on `STORY` and `EPIC` |
| `actor` | unchanged (`assignee or reporter`), because every existing metric keys on it; it stays "who this belongs to" |
| new field | `owner_kind`: `assignee` \| `reporter` — says which one `actor` came from, so a view can render *owner* vs *reported by* and can say **unassigned** |
| unassigned | `assignee` omitted **and** `owner_kind: reporter`; a view reads that as "unassigned (reporter X)" |
| events | unchanged: `assigned` events already record reassignment from the changelog |

## 4. Reducer changes

- `_reduce_story` / `_reduce_epic`: read `duedate`, `assignee`, `reporter`;
  write `due`, `assignee`, `reporter`, `owner_kind`.
- `_field_token`: map `duedate` → `due`; add `_due_change` alongside
  `_status_change` / `_assignee_change` / `_points_change`.
- Nothing else in the reducer changes; the epic and story branches must produce
  the same four fields (they currently share the `assignee or reporter` line).

## 5. Store and contract

- `objects.attributes` is JSON, so **no schema migration**: the four keys are
  added to existing rows on the next scrape of that issue.
- `--verify` / `object_shape_problems`: a due date must be
  `^\d{4}-\d{2}-\d{2}$`, `owner_kind` ∈ {`assignee`, `reporter`}, and the
  pseudonyms must match `ACTOR_RE`. A custom due field that returns free text is
  **dropped and counted**, not stored (prd/02's closed-vocabulary rule).
- The canary ("no scraped raw text in the store") must still pass: a date and a
  pseudonym are not text.

## 6. API

- `/api/ticket/{key}`: the `story` and `epic` objects gain `due`, `assignee`,
  `reporter`, `owner_kind` (all optional keys, absent when unknown).
- `/api/objects`: attributes already pass through; no change.
- `/api/epics` (prd/84's index): includes `due` and `assignee` once this lands.
- No new endpoint.

## 7. Backfill

The data is only in Jira, so an existing store needs a **re-scrape of the same
ticket scope**; the changelog walk adds the historical `due_changed` events and
the attributes. `--verify` and the contract gate must be re-run; the re-scrape is
idempotent by natural key, so a second run writes no new events.

## 8. Tests

Reducer (fixtures, no live Jira):
- a ticket with `duedate` → attribute set, `owner_kind` = `assignee` when an
  assignee exists;
- a ticket with no assignee → `assignee` absent, `owner_kind` = `reporter`,
  `actor` = the reporter (the existing behaviour, now explained);
- a `duedate` changelog item → one `due_changed` event with `from`/`to`, and a
  re-run writes none;
- a `duedate` in a non-ISO shape (a custom field returning a sentence) → dropped,
  counted in stats, not stored;
- an epic and a story produce identical field shapes.

Verify/contract: a store with the new attributes passes `--verify`; a due value
that is not ISO fails it.

API: `/api/ticket` exposes the four keys; an absent due date is absent, not
`null`.

## 9. Open questions

1. **Is "target end" Jira's `duedate`, or a custom field on your site?** (The
   design defaults to `duedate` with an override; if it is custom, name the
   field.) 
2. Do epic due dates exist on your site as the same field, or only on stories?
   (If only stories, the epic page derives "target = latest child target" and
   says that it is derived.)
3. Should `due_changed` also fire when the field is *cleared*? (Proposed: yes,
   `to: null` — a cleared deadline is a fact.)

## 10. Non-goals

No UI, no "on time" metric, no target-vs-forecast verdict (prd/84/85 own the
display; a slip metric is a later PRD), and no Jira write-back.
