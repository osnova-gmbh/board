# T805 independent read-only review

Verdict: **INCOMPLETE** for exact head `8648b55e9f0f6d21e169110f0edd00c2127112dd` of osnova-gmbh/board PR #724. Examined code and independent Linux behavior support the fixture correction; native Windows execution evidence cannot be independently verified here. No implementation MUST FIX found. No go-ahead or merge recommendation is given.

## Revision and scope

Created dedicated `.worktrees/windows-command-budget-review-20261216`, branch `review/windows-command-budget-20261216`, directly at the requested commit before reading the changed test. Parent checkout was clean and preserved. `gh pr diff 724` showed only `tests/test_settings.py` changes; application code, prompt sources, T798's file-link tests and T803's browser lifecycle files are unchanged. Review artifacts alone are added on this review branch. Linux CPython 3.12.14; no Windows executor available. No live Board started or settings changed. Broader live UI/backend/settings audits are outside this review and unverified.

## Contract review

- `tests/test_settings.py:115-144` uses a real `TemporaryDirectory(prefix="b-")`, itself as the short home; separate child `"long checkout " + "x" * 90` provides spaces and length. It copies `(*agents.RUNTIME_FILES, "prompts/orchestrator-prompt.md")`, patches installation/data locations and resets only the runtime cache. It calls the real `agents.claude_args`, not a reduced builder.
- The original `assertNotIn("--append-system-prompt", args)` and short-only `assertLess(sum(len(a) + 3 for a in args), 12000)` remain. Nothing slices arguments, truncates prompt text or substitutes small hook strings. The long fixture deliberately has no 12000 cap; it uses the Windows platform limit.
- `board/agents.py:25-59` copies/checks all six runtime source files by content hashes; the trial verified every runtime copy byte-for-byte against the exact-head source. `system_file` at line 436 writes rules plus the prompt. `board/prompts.py:194-218` reads the real orchestrator source, expands paths, adds policy and authority. The trial verified generated text equals the complete real rules plus prompt, and the copied source equals the repository bytes. Normal ledger omission and path expansion are production behavior, not new trimming.
- `board/engines/claude.py:146-170` supplies all six matchers: Bash, PowerShell, Write, Edit, MultiEdit, NotebookEdit. The trial checked them and full hook flags (`--board-home`, `--board-port`, `--board-data`, `--expect`, `--expect-ghcalls`, `--board-thread`, `--board-run`), isolation flags and real runtime bytes. The entire 25-element argv, including settings JSON, MCP config, allowed/disallowed tools and prompt-file argument, reaches the child unchanged.
- `tests/test_settings.py:136-144`: `subprocess.list2cmdline(args)` is the Windows Popen list serializer; `len(serialized.encode("utf-16-le")) // 2 + 1` correctly includes the terminating NUL, with `<= 32767`. The Windows-only child adds its own interpreter/`-I`/`-c` prefix; subprocess failure is surfaced by `check=True`, so prefix overflow would fail, not silently pass. Child parsing validates complete outer argv when run natively; it does not execute the inner hook commands or Claude.
- Fixture paths contain spaces but no non-BMP characters, and the test checks current prompt only for `ORCHESTRATOR`; it does not assert all six hooks itself. These are limits on future regression detection, not observed losses in this change. The independent trial checked the stronger contract for this head.
- `tests/run_tmp.py:11-15` changes the process temp root and inherited TMP variables. Directly importing it before the trial reproduced the suite's extra nesting. Both fixture budgets passed; arbitrary longer system temp roots can still consume the fixed short budget, as expected for a path-dependent estimate.

## Own commands and results

Initial `python -m pytest ...` could not run: system Python had no pytest. Then:

```
uv run --with pytest --with pydantic --with tzdata python -m pytest tests/test_settings.py -q -p no:cacheprovider
# 14 passed, 2 subtests passed in 1.54s
uv run --with pydantic --with tzdata python review/T805/trial.py
uv run --with pydantic --with tzdata python review/T805/trial.py --shared
```

Retained harness and outputs are adjacent. Real temporary files were used throughout. Short/long standalone estimates: 9344/13229; serialized UTF-16 including NUL: 9784/13671. Shared-root estimates: 10195/14080; UTF-16: 10635/14522. Prompt lengths: 70579/70789 standalone, 70625/70835 shared. Each had six hooks and six intact runtime copies. Both runs round-tripped every argument through a real **POSIX** Python child. Both negative controls replaced the prompt-file pair with the full generated inline prompt and were rejected by the unchanged forbidden-option assertion. The inline mutation was in-memory only. These POSIX child results do **not** prove Windows CreateProcess behavior. Windows serialization accounting was computed, not natively launched.

No application change was made, so unrelated full browser and repository suites were not rerun. The 214/132/36 counts in the PR body are not my results.

## CI and inspected native claims

`gh pr view 724 --json headRefOid,state,mergedAt,body,statusCheckRollup` confirmed OPEN, unmerged, exact requested head. `gh api repos/osnova-gmbh/board/actions/runs/49718553100` identifies that exact head and pull_request event, conclusion success. Jobs API confirms lint, three Ubuntu shards, Pydantic compatibility and Ubuntu aggregate succeeded. Windows and UI gate are skipped, with no Windows steps executed.

`.github/workflows/checks.yml` says `if: github.event_name != 'pull_request' || startsWith(github.head_ref, 'trunk-merge/')` for Windows. Its configured command is:

```
uv run --python 3.11 --with pydantic --with tzdata --with pytest --with pytest-xdist --with pip --with pyyaml python scripts/test_shard.py --windows-smoke --run -- -n auto --dist loadfile --no-loadscope-reorder -q -p no:cacheprovider
```

`scripts/test_shard.py:35-55` Windows smoke list omits `tests/test_settings.py`; even a later green smoke run would not establish these cases executed. No workflow changes are in PR #724.

Inspected PR body reports native Windows short/long UTF-16 counts 11394/15301 and shared 12307/16214, inline mutation 83915 rejected, intact prompts and six hooks, 214 relevant tests/132 subtests and 36 browser tests. It discloses broad Windows symlink privilege and Chromium profile lock failures. These are author-reported measurements, not independently inspected raw logs. `gh api .../actions/runs/49718553100/artifacts` returned `total_count: 0`; issue comments supplied no native measurement attachments. User-PC retained logs are inaccessible in cloud. I cannot authenticate those counts or classify the broad native failures from raw traces.

## Independent findings and existing-owner actions

**SHOULD FIX E1 (validation evidence):** "Retain inspectable native Windows output for this exact head, including explicit execution of `tests/test_settings.py` with the shared `run_tmp` nesting and the inline negative control. Current PR Windows CI is skipped, and the configured Windows smoke selection omits this file; PR-body measurements alone cannot independently establish native execution." Owner: T799 to attach existing native logs/measurements or supply an explicit native rerun. This is a validation request, not a replacement implementation task or authorization to change CI.

No MUST FIX implementation finding. T798 retains ownership of file-link/symlink results; T803 retains browser profile cleanup failures. ORCH should reconcile their native evidence before treating broad Windows status as established. No duplicate tasks created.

## Delivery

Board discovery per dispatch-from-board: BOARD_URL/BOARD_REMOTE_CONFIG unset; standard remote config files absent; no port override. Default `http://127.0.0.1:7820/api/update` failed `URLError: [Errno 111] Connection refused`. The authorized /api/send delivery and ORCH notification were attempted at that same documented endpoint; exact results are retained in delivery.txt. No alternate messaging route used. ORCH is notified in the final thread response if the local service is unavailable.
