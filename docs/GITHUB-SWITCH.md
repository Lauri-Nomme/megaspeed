# Switching the repo ingest to GitHub

Operator runbook for the day the source changes. Written to be executed once,
in order, with a checkpoint after each step. Replace the bracketed placeholders
with the real values **in the shell**, never in a committed file.

```
OLD=PROJECT/repo          # the label the store already holds
NEW=owner/repo            # the label GitHub uses
DB=/path/to/store.duckdb
STATE=/path/to/state                 # the Jira/PR scrape state dir
IDENTITY=$STATE/identity.json
```

Everything below assumes `v0.53.0+` (the airgap tool) and the PRD-104 build.

---

## 0. Before the switch

- [ ] **Export the ticket projects first**: `export MEGASPEED_TICKET_PROJECTS=<the key prefixes the store holds>`.
      Without it both `--verify` and every verb below fall back to the fixture
      prefixes and report a healthy store as "contract VIOLATED". This is the one
      setting that makes the difference between a green pre-flight and a
      confusing refusal.
- [ ] `ingest --db "$DB" --verify` is green. A red store must not be carried into
      a forge change.
- [ ] A backup exists: `cp "$DB" "$DB.bak-pre-github"`.
- [ ] The state dir and the identity map are backed up (they are raw zone).
- [ ] The new CLI verbs exist: `ingest rename-repo --help`,
      `ingest cursor-adopt --help`, `ingest pseudonym-rebind --help`.
- [ ] **The GraphQL query is legal against today's schema**:
      `python tools/gh_probe.py --schema` must print `"ok": true`.
- [ ] **A live smoke passes against a real repository that names tickets**:
      `MEGASPEED_GH_SMOKE_REPO=owner/repo MEGASPEED_TICKET_PROJECTS=<prefix>
       python tools/gh_smoke.py --limit 200` — it scrapes, imports into a
      throwaway store, verifies the contract, and asserts the run read
      something, produced events, failed nothing and reconciled its counters.
            `--limit` bounds the PR **rows examined** (not the number kept), so a
      repository whose newest PRs carry no key needs a larger bound.
      Measured on a public repository with three keyed PRs: `prs_kept=3`,
      `events=31`, `13` requests, `pushes_force=4`, `pushes_inferred=2`,
      `contract OK`. A recorded
      fixture answers whatever the query asks, so this one request is the only
      check that the query may ask it — validation runs even when the PR does
      not exist, so the repository's contents do not matter.

## 1. Rename the repo in the store (one transaction)

```bash
ingest rename-repo --from "$OLD" --to "$NEW" --db "$DB" --dry-run
```

Read the plan: per-table counts, plus the collision check. **A collision is a
stop** — it means a number exists on both sides with different histories.
Investigate before using `--force`.

```bash
ingest rename-repo --from "$OLD" --to "$NEW" --db "$DB"
```

Accept when:

- [ ] every count is non-zero except the ones that legitimately are (`COMMIT`
      ids carry no repo, so they are untouched);
- [ ] the command's own `--verify` is green;
- [ ] `curl '…/api/insights?repo=$NEW'` and `curl '…/api/queues?repo=$NEW'`
      return the same cycle and throughput numbers as the `$OLD` calls did
      before, and the old label now returns nothing. (There is no `/api/flow`:
      the cycle is `/api/insights`, the throughput series is `/api/queues`, and
      the tool-facing summary is `/api/digest/flow`, which takes no `repo`.)

Rollback: restore the backup taken in step 0.

## 2. Hand the per-PR cursor to the new source

```bash
ingest cursor-adopt --from bitbucket-dc --to github --state-dir "$STATE"
```

Accept when:

- [ ] the entry count equals the number of PRs the last run settled or updated;
- [ ] the timestamp range printed matches the last run's window;
- [ ] `prs.json` still holds the old source's entries unchanged;
- [ ] no watermark was copied (the command refuses to: the two cursors are not
      comparable).

## 3. Rebind identities

Gather the users the new source will name — the operator's own extract, a JSON
list of `{id, login, name?, emails?}` — then:

```bash
ingest pseudonym-rebind --identity "$IDENTITY" --users github-users.json \
  --report /tmp/rebind.md
```

Accept when:

- [ ] `matched` is the expected majority;
- [ ] every `ambiguous` row has been resolved **by hand** (edit the users file or
      accept a new person — never let the tool guess);
- [ ] `new` is only people who genuinely never appeared before (joiners), not
      reviewers the store already knows under another key.

Then apply:

```bash
ingest pseudonym-rebind --identity "$IDENTITY" --users github-users.json --apply
```

Check one human end to end before moving on: their ticket, PR and review history
must all sit under the same pseudonym in `person("…")`.

## 4. First GitHub run

```bash
python tools/airgap.py check -c airgap.toml
python tools/airgap.py run -c airgap.toml --only github --dry-run   # see the commands
python tools/airgap.py run -c airgap.toml --only github
```

Accept when the report says:

- [ ] `prs_kept` is the post-cursor delta, not the whole repo;
- [ ] **the counters reconcile**: `prs_seen == prs_kept + prs_dropped +
      prs_skipped_settled + prs_skipped_watermark + prs_skipped_resumed +
      prs_failed`;
- [ ] **if anything was kept, events is non-zero** — a run with `prs_kept > 0`
      and `events == 0` read nothing it could not understand, and `prs_failed`
      says why (the run must not have advanced the watermark in that case);
- [ ] `pushes_force` + `pushes_inferred` are both reported (the fidelity split);
- [ ] `not_read` is present (it is the count of what the scrape chose not to
      read, so the omission is visible);
- [ ] the request count is inside the budget the dry run predicted.

## 5. Import and verify

```bash
python tools/airgap.py apply <transfer-dir> --db "$DB" --service megaspeed
```

Accept when:

- [ ] the import reports `verified: true` and the store verify is green;
- [ ] no event key changed shape (`--verify` covers it);
- [ ] `ingest_runs` shows the new source with the expected `as_of`, and the
      Sources view lists both the old and the new run (that is also where the
      mixed-forge caveat comes from);
- [ ] if the run used `--since`, the report says how many open PRs it skipped
      for being older than the bound — a cross-boundary PR belongs to the cursor
      handover, not to that filter;
- [ ] a PR that existed before the switch and moved after it has **both** its
      old and new events, with no duplicates (`select count(*) … group by
      event_key having count(*) > 1` is empty).

## 6. Post-switch checks

- [ ] `/api/insights?repo=$NEW` and `/api/queues?repo=$NEW` — cycle and
      throughput unchanged in population, one repo.
- [ ] `/api/digest/sprints` — the current sprint still resolves its PRs.
- [ ] `what_next` — no person duplicated; no blocker reading "no live PR" for a
      PR that is open on the new forge.
- [ ] `person("<a reviewer>")` — both directions populated, `turn_h` sane.
- [ ] One digest carries the source caveat about observed pushes.

## 6a. If the first run read nothing

Symptom: `prs_kept > 0` but `events == 0`, or `prs_failed > 0`. The cause is
almost always a query or payload change the adapter does not understand.

- [ ] `python tools/gh_probe.py --schema` — a schema error names the field.
- [ ] A run with failures must **not** have advanced the watermark (check
      `watermark.json` and the report's `partial`); if it did, that is a bug to
      report, not a state to fix by hand.
- [ ] After fixing the cause, delete the conditional cache for that source
      (`github-etags.json`) and re-run; the cache and the watermark together
      will otherwise make the next run answer "unchanged" to every page.
- [ ] `ingest scrape --github --full` is the documented escape hatch: it must
      bypass the conditional requests, not just the cursors. If it does not
      re-read, that is a bug — do not trust a `--full` run that reports zero.

## 7. Rollback

Steps 1–2 are store/state edits; steps 4–5 are an import.

- Before step 5: `cp "$DB.bak-pre-github" "$DB"` and restore the state dir.
- After step 5: the import is additive; restoring the pre-import backup is the
  clean undo, and the transfer dir can simply be re-applied once the cause is
  fixed.

## 8. What not to do

- Do not run `rename-repo` twice, and do not run it after the GitHub import
  (the import writes the new label; a second rename would target its own output).
- Do not delete the old state dir or the identity map: they are the only record
  of the pseudonyms the store already holds.
- Do not `--force` a collision without diffing the two PRs by hand.
- Do not let two scrapes share a state dir; the cursor is not locked.
