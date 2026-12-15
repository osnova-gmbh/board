# T704 security findings checked against the actual PR head

Source: **ca8c4f040e5c49740f82b9c8643f0d9e040c3b89**, PR #556, t620-policy-file-tools. No application changes were needed or made.

## Access / source identity

The configured cloud repository access successfully fetched t620-policy-file-tools. `logs/t620-t704-fetch.log` records matching HEAD and FETCH_HEAD at the exact source SHA above. GitHub PR metadata also identifies this same open PR head. The older data/runtime/665c4a81... copy cited by T704 is not this source revision and cannot establish the behavior of this PR head.

The complete source archive, source tree, feature patch, full VM logs and green Ubuntu/Windows CI identifiers remain retained in this evidence directory. GitHub REST read-back has verified the source archive, patch and evidence logs. This is the implementing agent's verification; it does not claim that T704's separate restricted reviewer acquired shell/network access or performed an independent review. The board handles that review's access, as already established for this thread; no user permission change is required to complete T620.

## None / pass finding: already fixed at this head

`policy_hook.py:49` defines SILENT = ("none", "pass"). `decide` at line 362 applies the sensitive CLI fallback to either verdict before either can return silently. It asks when the parser cannot cleanly classify a listed CLI; understood safe reads retain the requested fast path.

`tests/test_policy_hook.py::FileAndCliTools::test_fallback_covers_none_and_pass_verdicts` passed in the fresh run. It preserves the real parser/clean check, overrides only the returned policy verdict to force each action, and feeds an actual isolated python -I hook subprocess with aws frobnicate; both actions must produce ask. The real-policy unknown/broken-command tests in the same run separately cover all listed CLIs in Bash and PowerShell without overriding the verdict. Therefore the only-none behavior reported from the old copy is not present at this PR head.

## Matcher / file_verdict / SSH_KEY_NAMES

The fresh run includes `tests/test_policy_flow.py::Rules::test_every_run_gets_the_command_hook`: actual generated Claude settings register Bash, PowerShell, Write, Edit, MultiEdit and NotebookEdit and reference a real checked runtime hook copy.

All FileAndCliTools tests passed, including safe local files, protected and never-touch files, outside paths, real symlink/junction escapes, relative ancestor-name handling, direct policy/subprocess parity, and id_* source versus key-file distinctions. All FileHookApprovals tests passed through actual authenticated HTTP handlers, hook subprocesses and temporary state.json persistence; no whole-flow approving mock substitutes for this boundary evidence.

`board/policy.py:3918` lists seven known SSH key names. `file_names_keys` at line 3921 exempts ordinary id_* source filenames only when their stem is NOT one of these known key names; global shell secret detection remains unchanged. An additional real isolated python -I hook matrix verified every listed key name both extensionless and disguised with .py across all four file tools (56 protected cases). Controls cover safe src/id_project.py and board/id_gen.py (allow), id_custom and .ssh/id_project.py (ask) for each tool. **All 72 subprocess cases passed.** The full case-by-case output is in logs/t620-t704-key-matrix.log. Inputs were JSON PreToolUse events, execution cwd was a temporary repo, policy was strict, and BOARD_DATA was a separate temporary directory; no live data or permissions were modified.

## Fresh test command and results

```sh
python -m pytest tests/test_policy_hook.py::FileAndCliTools tests/test_agent_boundaries.py::FileHookApprovals tests/test_policy_flow.py -k 'FileAndCliTools or FileHookApprovals or every_run_gets_the_command_hook' -v -p no:cacheprovider
```

**27 passed; 524 subtests passed; 133 unrelated tests deselected; zero failures or skips** (40.48s). Full named output: logs/t620-t704-verification.log. The additional SSH-key matrix passed all 72 cases. These checks ran on the unchanged exact PR head; existing complete-suite, browser and Ubuntu/Windows results remain applicable.

DONE: T704's code claims checked at the actual fetched head; none/pass, matcher, file verdicts, real HTTP approvals and all SSH-key names verified. The stale-copy none/pass issue is already fixed.
LEFT: None within T620.
NEEDS YOU: None within T620. Separate independent-review access is handled by the board.
GOAL REACHED: Yes; PR #556 remains open and fully pushed.
CHECKPOINT: Source ca8c4f040e5c49740f82b9c8643f0d9e040c3b89 unchanged.
