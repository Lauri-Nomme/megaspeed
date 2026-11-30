# Agent rules (megaspeed)

Follow these on every task in this repo.

1. **Every feature ships with automated tests.** No functionality merges without tests covering it.
   Run `.venv/bin/python -m pytest tests -q -n 8 --dist loadfile` (and `scrape/tests`) and keep
   them green. On a box without the dev deps, `tests/run_parallel.py -j 8` runs the same suite
   with the stdlib; `unittest discover -s tests` stays the reference for one failing test.
   Fixing a bug adds a regression test that fails without the fix.
2. **Pseudonymisation contract (prd/02) is non-negotiable.** No raw ticket/commit/diff/comment text
   in the store or any API response; `--verify` must pass.
3. **Read the design docs** in `prd/` before implementing; follow the closed-vocabulary event model
   and the design language (prd/10).
4. **Scoped commits.** `git add <paths>` only, never `git add -A`. Do not push to origin unless asked
   (the orchestrator pushes).
5. **UI work starts at `docs/ui-rules.md`.** Those are the cross-cutting requirements every page owes
   (titles beside keys, one YAH location bar, values on every visual, toggleable typed sorts, visible
   toggle state, stated-once environment). A PRD for a page cannot override them; cite the rules you
   touch in the dispatch, and add the test each rule names.
6. **Every implementation subagent works in its own worktree on its own branch.**
   Two agents must never write the same tree: they overwrite each other's files and the merge is
   worse than the wait. Spawn one per unit, from the repo, on a distinct branch:

   ```bash
   git -C /vokk/home/lauri/dev/megaspeed worktree add -b <unit>        ~/.local/share/opencode/worktree/<session>/<unit> main
   ```

   - The dispatch **states the worktree path and the branch**; the agent works and commits there
     only. Its tests run from the worktree with the repo's interpreter, e.g.
     `/vokk/home/lauri/dev/megaspeed/.venv/bin/python -m pytest tests -n 8 --dist loadfile`
     (a worktree has no `.venv` of its own).
   - Do **not** create the worktree with the generic worktree tool: it resolves against the session's
     parent repo, not megaspeed. Use `git -C <repo> worktree add`, as above.
   - The **orchestrator** merges (`git merge --no-ff <unit>`), resolves conflicts, runs the full
     suite **after the merge**, then removes the worktree and deletes the branch:

     ```bash
     git worktree remove ~/.local/share/opencode/worktree/<session>/<unit>
     git branch -d <unit>
     ```

   - The live server serves the main tree, so a worktree change is not live until it is merged and
     the unit restarted. Tags and pushes belong to the orchestrator.
   - Read-only agents (QA, exploration) may read the main tree, but they must name the commit they
     measured: a worktree being written next door makes an unqualified reading stale.
7. **A cache key includes everything that changes the value.** A fallback, a mock and a deterministic
   "no result" are never stored under the identity of a success (history: a fallback label cached as
   the model's, a no-result not cached, stale assets after a release).
8. **Parse at ingest, label from the parsed value.** The same field is not re-derived in the UI on a
   second surface (history: a sprint number labelled three different ways).
9. **Validate at the boundary; respect the API's batch size.** One name per concept (`--limit` and
   `--n` both capping something is a bug), and a batch is as large as the API accepts, no larger.
10. **The safety copy precedes the destructive step.** A backup, a checkpoint or a dry run happens
    before the thing that can lose data is opened or written (history: a backup taken *after* the
    DuckDB file was opened; an import that wrote before its gate).
