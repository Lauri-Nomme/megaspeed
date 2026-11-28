# 82 — Segment labels state their boundaries

Status: **implemented (v0.25.3).**

## Problem

`docs/concepts.md` §5 (label honesty) already says it:

> The first segment's **UI label is `created → ready`**, *not* `ready → refined`
> — refinement is the *work* that happens inside it, not its name.

The analysis layer obeys this (`analysis/jira.py:SEGMENT_LABEL`: `created →
ready`, `ready → sprint`, …) and the ticket page **renders** the payload's
`row.label`, so the visible UI was already honest. But `app/ticket.js` carried a
parallel, unused label map — `SEGMENT_PHASE[key].label` — with the old
vocabulary:

| key | dead label | actual measurement |
|---|---|---|
| `created_ready` | `refinement` | created → ready (wait **until** refinement) |
| `ready_sprint` | `unscheduled` | ready → sprint |
| `sprint_in_progress` | `committed` | sprint → in progress |

Nothing renders that map's `label`, but it is what a reader of the source (and a
reviewer of this analysis) reads first. It produced a concrete wrong conclusion:
a two-to-three-week *wait for triage* was reported as work "sitting unrefined",
and a recommendation was drawn from it that the data did not support.

A dead constant is a claim with no test. That is the defect.

## Change

1. `app/ticket.js:SEGMENT_PHASE[].label` now carries the **same** boundary
   labels as `analysis/jira.py:SEGMENT_LABEL` (all eleven keys), with a comment
   that says why: the segment is named by its boundaries, never by the work that
   may happen inside them.
2. `tests/test_app_ui.py` gains a conformance test: parse every
   `SEGMENT_PHASE` label out of `app/ticket.js` and compare it to
   `analysis.jira.SEGMENT_LABEL`. A new or re-worded segment on either side
   fails the suite instead of drifting silently.

No behaviour change: the rendered legend and the bar's tooltips already used
`row.label`; the colour/phase vocabulary (`waiting | active | review | closed`)
is untouched.

## Acceptance

- Every `SEGMENT_PHASE` key's label equals `SEGMENT_LABEL[key]` (asserted).
- The strings `refinement`, `unscheduled` and `committed` no longer appear as
  segment labels in `app/`.
- `tests/`, `app/test`, `scrape/tests` green; no API, analysis or store change.
