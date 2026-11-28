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
| Jira field | **`MEGASPEED_JIRA_DUE_FIELD`, a comma-separated list, first non-empty wins** (ids or names, resolved like the epic-link/points fields). Probed on the live site: `duedate` exists but is **null**, and the real value lives in **`customfield_17803` ("Target end")**. Deployment default for this tenant: `customfield_17803,duedate` |
| source | the attribute `due_field` records which field supplied the date (`customfield_17803` vs `duedate`), so a view can say where the target came from — and a mixed dataset is visible instead of silently merged |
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

## 8b. Nothing may crash without the data

The ingest lands now; the store only gains the fields on **Monday's re-scrape**.
Until then every consumer reads a store with no `due`, no `assignee` and no
`owner_kind`, so:

- the reducer **omits** absent fields (never `null`, never `""`);
- a store written before this PRD still passes `--verify` (the new attributes are
  optional, not required);
- every consumer feature-detects: absent `due` ⇒ no target line and no empty
  column; absent `assignee` ⇒ the owner cell says `unassigned` **only** when
  `owner_kind` exists, otherwise it falls back to `actor` with the honest label
  "owner (assignee or reporter)";
- a test builds the API payload from a **pre-86 fixture** and asserts the page
  output is byte-identical to today's.

The same rule applies to prd/87's `links`: no `blocks` column, no empty panel,
no "0 dependencies" invented for a store that has never seen a link.

## 8c. Probed on the live site (2026-11-29)

| candidate | id | result |
|---|---|---|
| Due date | `duedate` | field exists, **`null`** on the sample story |
| **Target end** | **`customfield_17803`** | **`"2026-08-07"`** — this is the target end |
| Target start | `customfield_17802` | `null` (out of scope now, but a planned-start for the Gantt later) |
| Baseline end date | `customfield_16006` | `null` — a different concept (baseline, not target) |

So the code default stays `duedate` (portable), and **this tenant's config is
`customfield_17803,duedate`**. Still unanswered: whether **epics** carry a value
in `17803` — the probe ran on a story. If they do not, the epic page derives
"latest child target" and **labels it derived** (never presents it as the epic's
own field).

## 9. Open questions

1. ~~Is it `duedate` or a custom field?~~ **Answered: `customfield_17803`
   ("Target end")**; `duedate` is unused on this site. Config:
   `customfield_17803,duedate`.
2. **Still open:** do epics carry `customfield_17803` too? One more run of the
   probe on an epic key answers it. If not, the epic page derives "latest child
   target" and says so.
3. Should `due_changed` also fire when the field is *cleared*? (Proposed: yes,
   `to: null` — a cleared deadline is a fact.)

## 10. Probing your site before the build

Two ways, both read-only and both safe to run against production.

**A. The URL** (open it in a Jira tab while signed in — the session cookie is
enough for a GET):

```
https://<your-site>.atlassian.net/rest/api/3/issue/<KEY>?fields=duedate,issuelinks,summary,issuetype
```

A JSON body proves the field exists and shows the shape. Swap `/3/` for `/2/` on
Data Center.

**B. The console snippet** (paste with the issue open; it also finds a custom
"target end" field if `duedate` is not the one you use):

```js
(async () => {
  const key = (location.pathname.match(/([A-Z][A-Z0-9_]+-\d+)/) || [])[1];
  if (!key) return console.warn('open a Jira issue first');
  const api = async (p) => {
    for (const v of ['3', '2']) {
      const r = await fetch(`${location.origin}/rest/api/${v}${p}`,
        { headers: { Accept: 'application/json' }, credentials: 'same-origin' });
      if (r.ok) return r.json();
      if (r.status !== 404) throw new Error(`${r.status} ${v}${p}`);
    }
    throw new Error('no REST API answered');
  };
  const fields = await api('/field');
  const dateish = fields.filter((f) => /target|due|deadline|end date|eta/i.test(f.name));
  const ids = dateish.map((f) => f.id).join(',');
  const issue = await api(`/issue/${key}?fields=duedate,issuelinks,summary,issuetype${ids ? ',' + ids : ''}`);
  const links = issue.fields.issuelinks || [];
  console.log(JSON.stringify({
    key,
    duedate: issue.fields.duedate ?? null,
    dateish_fields: dateish.map((f) => ({ name: f.name, id: f.id, value: issue.fields[f.id] ?? null })),
    link_types: [...new Map(links.map((l) => [l.type.id, l.type])).values()]
      .map((t) => ({ id: t.id, name: t.name, inward: t.inward, outward: t.outward })),
    link_count: links.length,
    sample_link: links[0] ? { type: links[0].type.name,
      out: links[0].outwardIssue?.key ?? null, in: links[0].inwardIssue?.key ?? null } : null,
  }, null, 2));
})()
```

Paste its output back and §9 Q1–Q3 are answered in one shot: which field holds the
target end, whether epics carry it, and which link type names exist.

## 11. Non-goals

No UI, no "on time" metric, no target-vs-forecast verdict (prd/84/85 own the
display; a slip metric is a later PRD), and no Jira write-back.
