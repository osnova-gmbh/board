# T673 replacement progress

The complete T672 reports 5687, 5716, 5760, 5765, 5790, 6968, 6987 and 6996
were read before test edits. Report 5765's reconciled inventory supersedes the
original counts: 170 modules, 3,336 named functions, 3,547 collected cases at
`4d399242c9fa84ef244cbc2398fee03617738b35`. The corrected folder-discovery
classification from reports 5716/5760 is retained.

Implementation started from current main
`4d8c7a5f28feba4b29ec0a479e8cc3ede0fef73e`. Main's intervening additions and
changes are outside the pinned audit; no old receipt is presented as current
execution evidence.

## Completed replacements

- `test_thread_rename.py`: real production HTTP, registered child processes,
  actual decision logs, SQLite persistence, normalized titles and authorization.
  The menu interaction moved to `browser/test_rename.py` with real Playwright
  clicks, dialog acceptance and page reload, without intercepting requests.
- `test_unnamed_callers.py`: production route refusals for unregistered and
  registered work processes, with and without a browser cookie; real batch and
  rename effects; actual words-to-grants admission while a real process is busy.
- `test_cards_answer.py`: real temporary Git repositories, recovered waiting
  cards/proof files, actual permission admission, request answers and SQLite
  reads. Credential, mixed-command, changed/staged/CRLF and unsafe Git config
  boundaries are retained. The test only describes commands; it never executes
  credential reads or remote mutations.
- `test_cloud_merge.py`: real temporary Git repository and bare remote, actual
  ownership records, repository policy, head/check evaluation, worker dispatch,
  durable outcome queue and HTTP lock-availability check. Only GitHub reads and
  mutations are doubled at their external transport boundaries.
- `test_one_run_per_thread.py`: actual simultaneous HTTP requests, real spawned
  provider-boundary processes, queued work, request replay, cancellation and
  reloaded PID/run identity. The existing external Claude stand-in is the only
  double in these new tests.

The shared fixture runs `web.H` in a separate process with temporary BOARD_DATA,
real store persistence and OS process lookup. Setup seeds persisted scenarios;
it does not override production functions. Snapshot assertions do not flush or
save state, so they cannot conceal missing persistence. Processes and reader
threads have bounded cleanup. No production application code changed.

## Mutation evidence

The five rename mutations ran after the initial rename/caller replacements.
The two additional checks ran in a detached worktree at `3b640f3b`, then that
worktree was restored, checked with `git diff --exit-code` and removed. The main
checkout was never mutated while its full suite was running.

Each recorded mutant exited 1 with an assertion failure:

| Mutation | Observable failure |
| --- | --- |
| Rename caller identity always ORCH | Unregistered caller's rename returned 200 instead of 403 |
| Rename persistence omitted | Fresh SQLite read retained the old title |
| Title normalization omitted | Whitespace was retained in the saved title |
| Orchestrator guard bypassed | Registered work agents renamed with/without cookie |
| Title length boundary increased | A 121-character title was accepted |
| `_start_run` becomes no-op | No real provider process appeared after concurrent admission |
| `save_and_push` becomes no-op | Answered permission cards remained waiting in SQLite |

See `mutations/*.json` and their individual logs. All production mutations were
reverted before commits. These checks cover the listed replacements only.

## Remaining task scope

This is a work-in-progress subset, not completion of the 131 fragile-module
plan. Remaining work includes the large decision/policy/review flows, remaining merge
and webhook ownership/dispatch, broader security/relay routes, intake, restart and
handoff lifecycle, remaining synthetic HTTP modules, UI/source-contract pruning,
and reconciliation of tests added since the audit pin. Retain all demonstrated
R/E coverage and keep doubles at paid-provider/remote-GitHub boundaries.

Full-suite execution and Ubuntu/Windows CI receipts will be recorded separately;
the audit's historical passes and mutation receipts do not substitute for them.
