# Engine golden expectations

These files pin the extension's parsed answers on deterministic fixtures.
They were recorded **from the Python reference implementations** while they
still existed on branch `python-cleanup` (base `96fcad4`, the v0.66.0
release): `tests/support/insights_reference.py`,
`tests/support/aging_reference.py`, `tests/support/query_reference.py`,
`tests/support/jira_reference.py`,
`tests/support/sprint_portfolio_reference.py`, and the shipped Python views
(`analysis/rules.py`, `analysis/jira.py`, `analysis/aging.py`,
`analysis/tickets.py`, `analysis/stability.py`). No golden was recorded from
the Rust extension. The Python reference files were deleted afterwards;
these goldens are the regression contract.

## Files

* `large_store.json` — the generated 720-PR / 400-story store
  (`tests/support/large_store_fixture.py`, fixed seed, no clock):
  fixture sizes, court identities, the court dump (canonical SHA-256 of the
  line dump + line count), all 17 batched blocks (SHA-256 + bytes), the
  22-key insights body for 28/1882 days × team/person and the three size-cap
  cases (SHA-256 + bytes + key/metric counts), one ticket page (SHA-256 +
  bytes), the repo-scoped bodies (every repo × 28/1882 × team/person) and a
  repo-scoped court dump. Bodies and dumps are digests because the verbatim
  payloads are megabytes. The repo-scoped bodies were recorded from the
  retired Python reference after two engine divergences they exposed were
  fixed (`review_cost`'s falsy-zero fallback and the worklog title's `×`).
* `small_store.json` — the `test_rust_compute.py` fixture: the insights body
  for 28/1882 × team/person, repo scope, caps, a PR-only store and a slow
  store, plus the slow store's flow-efficiency rule impact.
* `query_samples.json` — `query_reference.emit` column blocks for all ten
  metrics at 28 and 1882 days on the `store_fixture` store (SHA-256 + bytes +
  sample count + availability/reason), and full canonical envelopes for the
  three ported document cases (rounds/first_review/story_count, team/person,
  empty window, no-Jira).
* `small_parity.json` — the `store_fixture` payloads: queue series (digests +
  top-level keys), people digest (digest), delivery list pages and filter
  cases, aging cases (full payloads), stability strip (digest) and flow
  digest, sprint lens/portfolio/digest page, batched blocks and digest bodies,
  and the ticket/epic/epics payloads.

## Format

All files are JSON (keys sorted, UTF-8, `indent=2`). A *full* entry is the
canonical value; a *digest* entry is
`{"sha256": ..., "bytes": ...}` over the canonical JSON
(`json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)`).

Normalisation (`tests/support/golden.py`) is applied identically to the
recorded value and the engine answer:

* datetimes/dates become ISO strings; tuples/lists become lists; sets become
  sorted lists;
* integral floats become ints, because Python's `==` treats `0` and `0.0` as
  the same answer (the old parity tests used `assertEqual`);
* `generated_at` is dropped (the request clock), and the wall-clock
  `snapshot age` KPI in digest bodies is dropped (it moves with the UTC date;
  `tools/parity_sweep.py` drops the same two fields).

The test comparisons use `tests/support/golden.py` (`entry`, `normalise`,
`load`). Re-record only for a deliberate behaviour change, from the engine's
reviewed output, with the parity baseline in the same commit.
