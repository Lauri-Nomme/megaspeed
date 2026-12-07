# 101 — Operations that must prove their effect

Status: **design, not implemented.** From three failures in one ingest weekend;
each is an instance of a general rule, and the rule is what this PRD writes down.

## Problem

Three operations reported success while doing nothing, or failed while the data
was fine.

1. **A corrector rewrote a bundle to itself.** `tools/fix_push_class.py` read a
   bundle, re-ran the classifier, and wrote a new `.tgz` whose bytes and SHA-256
   were **identical to the input** — exit 0, "wrote …". The classifier had
   silently failed for every PR (a cache path bug), so no attribute changed. The
   operator's next step was to scp and import it.

2. **A validator scoped the store to the incoming bundle.** The import audit
   checked *every row in the store* against the *incoming bundle's* declared
   ticket-key set. A store that already held a legitimate, differently-scoped
   run (a repo capture) was rejected wholesale, thousands of rows named, and the
   merge rolled back. The bundle's own rows were fine; the check's scope was
   wrong.

3. **A path was resolved twice.** A component took a relative state directory
   and ran `git -C <state>/git init --bare <state>/git/<repo>.git`. Git resolved
   the second path *inside* the first, so the cache was built at
   `<state>/git/<state>/git/<repo>.git` and every later command addressed a
   directory that did not exist. Every test used absolute paths.

Two more, smaller, same family: `--verify` on a box with a second store silently
loaded a default config and reported "contract VIOLATED" for a database the
operator had not touched; and a resumed scrape could advance cursors past rows
that existed only in a staging file (already fixed in v0.49.2/v0.49.3 — the same
"success without evidence" shape).

## Principles

- **P1 — A transform must report its delta, or fail.** "Rewrote N rows" without
  N > 0 is not success; it is an unverified no-op.
- **P2 — Every check names its scope.** A validator that cannot say *what it
  covered* is not a validator. Scope is per operation, and a whole-store check
  may only use a criterion the whole store agreed to.
- **P3 — Resolve paths once, at the boundary.** A component must never hand a
  subprocess a path relative to a directory it is also about to change into.
- **P4 — Commands announce their provenance.** Config file, database, tenant and
  the resolved values of every "default" are printed (or in `--json`) before the
  work, so a wrong target is visible before it is expensive.
- **P5 — Irreversible or staging-heavy work has an evidence trail.** The row is
  durable before the cursor that claims it (v0.49.2/3), and the count of staged,
  written and skipped rows is in the report.

## Decisions

### 1. Corrector/rewriter contract

Applies to `tools/fix_push_class.py` and to any future `fix-*`, `relabel`,
`rekey`, `migrate`, `repair` command.

| requirement | rule |
|---|---|
| input | read-only; never modified in place |
| output | refuses an existing path before any network or compute work |
| delta | counts what it changed (`labels_applied`, `sizes_measured`, `rows_rewritten`) and prints them |
| empty delta | prints the reasons it collected (e.g. `repo_unavailable: 191`), **removes the output**, exits non-zero |
| partial | writes the artifact but exits non-zero, listing what failed, so the operator cannot import it by accident |
| verify | re-reads what it wrote and asserts the changed rows are present |

The last row matters: "we wrote it" and "it contains what we measured" are two
claims.

### 2. Validator scope

- A pre-merge gate validates **the incoming artifact** against the artifact's
  own declared scope. It must never read rows the artifact does not carry.
- A post-merge audit validates **the store** against the criterion the store's
  runs agreed on (intersection when they agree, the broad criterion when they
  do not — e.g. project prefixes). The audit reports which criterion it used.
- Every report gains `scope: {criterion, source, n}`. `n` is the number of rows
  actually checked — a check that examined zero rows is a failure, not a pass.
- Multi-run stores are the normal case, not the exception: scope resolution is a
  documented function (per-run scopes → effective scope), not an inline `or`.

### 3. Paths

- Any path used by a subprocess is made absolute at construction, once.
- A helper that changes directory (`-C`, `cwd=`) may only receive *names*
  relative to the new directory, never a path that already contains the prefix.
- Tests must exercise the relative form: a temp `cwd` plus a relative
  `--state-dir` is the regression that would have caught this, and it is cheap.

### 4. Command provenance

Every command's first output (prose and `--json`) includes:

```json
{"config": "/path/to/config.toml", "db": "/path/to/store.duckdb",
 "tenant": "…", "identity": "…", "state_dir": "…",
 "defaults": {"page_limit": 25, "checkpoint_every": 10}}
```

and refuses with a clear message when the resolved database is not the one the
config/tenant names. `--verify` in particular must print the store path in its
first line, because "the store is violated" is a sentence an operator will act
on.

### 5. Staging and cursors (restated as a rule)

Any work that advances a durable cursor must first make the row it depends on
durable, in the same ordering, and must be able to *prove* the row is readable
before the cursor moves. On resume with a missing/torn staging area, rewind the
advance and reprocess; never "repair" by deleting the staging file. (Implemented
for both sources in v0.49.2/v0.49.3 — this PRD records the invariant so new
sources inherit it.)

## Not in scope

- No change to what a correction computes; this is about evidence.
- No generic transaction framework; the existing per-command handling is kept.
- No new config format; provenance is printed from what is already loaded.

## Acceptance

| test | expectation |
|---|---|
| corrector on a bundle where the classifier fails | non-zero exit, output removed, reasons printed |
| corrector on a real bundle | non-zero only on partial failure; delta > 0; output re-read and asserted |
| corrector with an existing `--out` | exits before any network call; file unchanged byte-for-byte |
| import into a mixed-scope store | succeeds; audit reports the broad criterion and the row count |
| import of an out-of-scope row | rejected by the *pre-merge* gate with the attribute path |
| relative `--state-dir` | cache built under `<state>/git/<repo>.git`; no nested copy |
| `--verify` against the wrong store | prints the resolved db/config and refuses |
| any command, first line | names config, db, tenant |

## Open questions

- Should `--json` provenance be a separate `meta` object or flat keys? Recommend
  `meta`, so the existing report fields do not move.
- Do correctors keep a `.reasons` sidecar for the failures they dropped? Prefer
  stdout only; a sidecar is a second artifact to keep honest.
