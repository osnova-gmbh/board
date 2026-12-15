# T620 / PR #556 final-head review evidence

Repository: osnova-gmbh/board. Deliverable: https://github.com/osnova-gmbh/board/pull/556 (open PR against main; no merge requested).

Tested source: `ca8c4f040e5c49740f82b9c8643f0d9e040c3b89`.
Merged main: `9941432ba3b7b6b8fa85cd0e8291e42419c24506`.
Previous reviewed head: `f300f9e6c90ad8184dca06cc55ed4f36ed46f378`.

This evidence commit is separate from the deliverable PR head. Its branch starts at the tested source commit and adds only this evidence directory. The PR source was unchanged throughout the recorded final-head runs. No new PR or merge is needed.

## Retained material

- `source.tar.gz`: complete canonical tracked source (425 files), including all tests and workflows, at the exact tested commit. This is generated from Git blobs, without checkout CRLF conversions. `archive-verification.log` records verification of every archived file against its Git blob.
- `source-tree.txt` and `source-identifiers.json`: complete Git tree and immutable identifiers.
- `changes.patch`: complete binary-capable diff from the merged main commit to the tested head.
- `merge-resolution.patch`: remerge diff showing the actual conflict and resolution.
- `logs/`: complete local test/check output, including recovered browser setup failures rather than hiding them.
- `ci-ubuntu.json` / `ci-windows.json`: final-head run status, exact job IDs, URLs and step conclusions.
- `results.json`: commands, exit results and summaries. `SHA256SUMS`: integrity hashes for the bundle.
- `browser/`: final-head browser screenshots, videos and manifest.

## Requirement-by-requirement audit

1. Current main inspected and merged on the feature branch. `server.py` remains the entry point; `board/agents.py:claude_settings` delegates Claude registration to `board/engines/claude.py`. The merge retains upstream permission refusals, per-step grants, run/caller authentication, cwd semantics and Trunk protections. Only conflict: `policy_hook.py:board_approves`; the resolution sends cwd for shells AND files while file requests contain path metadata only. Main's existing tests in `tests/test_hook_allows_go_aheads.py` assert shell cwd transmission; its permission/grant tests are included in the full suite.
2. `board/engines/claude.py:162` registers Bash, PowerShell, Write, Edit, MultiEdit and NotebookEdit. `board/policy.py:file_verdict` checks lexical/resolved containment, never-touch, board rights/live data and protected dot/key files. `policy_hook.py` asks on protected/outside paths, explicitly allows safe local work or actual board approval, and never peeks around refusals. `board/permissions.py:_route/peek` enforces these rules at the real board boundary.
3. `policy_hook.py:cli_programs`, `sensitive_cli` and fallback decision logic ask for unclassified listed CLIs (including parse errors, none/pass) and recursively inspect launchers/shells/find/parallel. `additional_read` preserves plain safe reads, with pager/browser/output/chained variants still requiring decisions.
4. `tests/test_policy_hook.py:FileAndCliTools` covers all four file tools, protected/never-touch/outside paths, actual symlink/junction escapes, aliases, broken commands and listed CLI/wrapper matrices in real isolated hook subprocesses. `tests/test_agent_boundaries.py:FileHookApprovals` exercises authenticated real HTTP handlers and hook subprocesses using temporary BOARD_DATA, including direct route denial and persisted state.json privacy. `tests/test_bridge_restart.py:TheBridgeWaitsOutARestart.test_file_tool_cards_send_paths_and_return_original_inputs` preserves original approved edit input while sending only path metadata.
5. Final-head local checks, full VM pytest, browser suite and Ubuntu/Windows CI are recorded in results.json, logs and CI JSON. Work is committed/pushed on t620-policy-file-tools; PR #556 remains open against main.

## T636 recheck

- Dotted/key-named ancestors: `test_parent_folder_names_do_not_protect_ordinary_project_files` exercises .worktrees/.hidden/.ssh/id_project/project.key parents across all file tools. Protection checks use paths relative to the execution folder, not absolute ancestors.
- Inert approval: FileHookApprovals uses the actual board HTTP route, not a stand-in approving everything. It covers each tool's actual allow, no approval, stale run and never-touch denial despite standing permissions.
- Wrappers: `test_listed_clis_behind_additional_wrappers_ask` covers env -i/-u/-S, watch, doas, su, runuser and builtin; the later recursive tests cover nested payloads.
- Read-only fast paths: `test_additional_safe_reads_stay_fast_and_writes_still_ask` and `test_safe_reads_keep_fast_passthrough` cover git worktree list/git grep/gh issue view/curl -sI and unsafe near misses.
- Privacy: board_approves sends only the file path plus execution context; request_fields independently sanitizes direct callers.

## T652 recheck

- `test_shell_payloads_and_command_launchers_are_read_recursively` includes env -i sh -c, env -u X sh -c, zsh/dash/ksh/fish/busybox sh, find -exec and parallel, plus nested/chained variants; real python -I hook subprocesses must answer ask in Bash and PowerShell. Companion tests cover every listed CLI, unknown launchers, harmless text operands and bounded recursion fail-closed behavior.
- `test_id_prefixed_source_files_are_not_private_key_files` allows src/id_project.py and board/id_gen.py but still asks for known/custom private keys, key extensions and .ssh paths. The exception is file-specific; global shell secret detection is unchanged.
- Card path privacy: perm_mcp.permission_input and permissions.request_fields sanitize before transport/persistence. Actual /api/perm/ask tests inspect temporary data/state.json and verify contents/edits are absent. Approved updatedInput remains complete.
- Reported Ruff 0.15.10 S310 and Windows-target mypy diagnostics were pre-existing in unchanged main files; they are outside T620 and do not block its required checks. Standard local/CI checks pass. No unrelated maintenance is counted as work remaining here.

## Browser workflow condition and local environment

At the tested head `.github/workflows/checks.yml` sets ui=true only for changed paths matching `^(static/|tests/browser/|board/(web|pagefiles|payload)\.py)`. ui-gate runs on non-PR events, ui=true, or trunk-merge PRs. This PR changes none of those paths, so the recorded CI skip is expected. All three final-head browser tests were run locally, including desktop/mobile settings persistence added by main.

The initial Playwright launch found no downloaded Chromium; the CDN download was denied HTTP 403 by the environment. The successful run used the installed /usr/bin/chromium via the test suite's BOARD_CHROMIUM setting and the installed /usr/bin/ffmpeg at Playwright's expected ffmpeg path. No product code, permission policy or assertions were changed to accommodate this. All setup attempts and the successful result are retained.

Current main separates Windows tests into .github/workflows/nightly-windows.yml. That existing workflow was explicitly dispatched on the exact feature head to retain fresh Windows validation, in addition to the Ubuntu PR run.

## Reproduction

Fetch t620-policy-file-tools and checkout the exact source SHA above. Alternatively extract source.tar.gz into an empty directory (install dependencies; initialize a repository at the correct feature branch if exercising git-branch tests). Read results.json for exact commands. Test modules isolate mutable state in temporary BOARD_DATA directories. Do not execute commands copied from untrusted test payloads; the hook tests only classify them.

CI runs: https://github.com/osnova-gmbh/board/actions/runs/49661517554 (Ubuntu/lint) and https://github.com/osnova-gmbh/board/actions/runs/49661927006 (Windows).

This is the implementing agent's final-head verification, not a claim that the separate T690 reviewer ran independently. The board handles that review's access. All material needed to fetch/inspect/test this exact head is retained here; no reviewer-access handoff is an outstanding T620 requirement.

## Final results

- Full VM suite: **3336 passed, 2 skipped, 6 xfailed; 4644 subtests passed** (451.90s).
- Focused real HTTP/hook/filesystem/permission suites: **284 passed; 625 subtests passed** (70.99s).
- Browser: **3 passed** (18.57s). Strict signal suite: **9 passed**. Ruff, mypy (87 files), Node syntax and encoding: passed.
- Ubuntu run **49661517554**, lint job **152961104752**, tests job **152961315124**: success.
- Windows run **49661927006**, tests job **152962584066**: success. Both run records identify exact source head ca8c4f040e5c49740f82b9c8643f0d9e040c3b89.
- PR #556: open against main, mergeable (no conflicts), source branch fully pushed. No merge requested.

DONE: Original requirements and in-scope T636/T652 findings verified at the updated head; complete source/diff/results/CI identifiers retained.
LEFT: None within T620.
NEEDS YOU: None.
GOAL REACHED: Yes.
CHECKPOINT: Source ca8c4f040e5c49740f82b9c8643f0d9e040c3b89; evidence retained on t620-review-evidence-ca8c4f0.

## Skipped-test follow-up

See [skip-audit.md](skip-audit.md) for both named Windows-only VM skips, exact reasons, the 4-pass/2-skip targeted replay and the complete final-head Windows CI log confirming existing applicable coverage. No T620 coverage is missing.

## T704 follow-up

See [t704-audit.md](t704-audit.md): actual remote head fetched; both none/pass fallback paths, matcher and file-verdict regressions passed (27 tests / 524 subtests), plus 72 real SSH-key hook cases. No source defect or missing T620 work was found.
