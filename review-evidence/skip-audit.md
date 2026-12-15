# Final-head skipped-test audit (Decision fgna23ht)

PR #556 source head: `ca8c4f040e5c49740f82b9c8643f0d9e040c3b89`. Application source remains unchanged.

The original full VM log (`logs/t620-sync-full.log`) was produced with pytest -q without -rs. It records **3336 passed, 2 skipped, 6 xfailed; 4644 subtests passed**, but does not print individual skipped node IDs/reasons. The focused replay below identifies both skips at the same unchanged head and Linux platform; it does not pretend the original quiet log contained names.

| Test node ID | Exact reason | Definition and applicability |
| --- | --- | --- |
| `tests/test_continuity.py::CodexDefaults::test_a_folder_codex_writes_in_names_this_user` | `Windows access lists` | tests/test_continuity.py:458 uses unittest.skipUnless(sys.platform == "win32", ...). It exercises agents.owner_access on a real temporary folder and checks Windows icacls output for the user's SID/name. Linux lacks these Windows ACL semantics. It is unrelated to Claude file-tool path verdicts or unreadable CLI classification. |
| `tests/test_save_when_state_is_held.py::Held::test_a_real_reader_without_share_delete` | `Windows file sharing` | tests/test_save_when_state_is_held.py:98 uses the same Windows platform guard. It opens STATE_FILE with kernel32.CreateFileW without FILE_SHARE_DELETE, using ctypes.WinDLL and msvcrt.open_osfhandle, then verifies pending-save persistence and recovery. POSIX does not implement that Windows sharing restriction. It exercises store save/retry behavior, not T620 path permissions. |

## Observed replay

Command at the exact PR head:

```sh
python -m pytest tests/test_continuity.py::CodexDefaults::test_a_folder_codex_writes_in_names_this_user tests/test_save_when_state_is_held.py -v -rs -p no:cacheprovider
```

Result: **4 passed, 2 skipped**, exit 0, 1.83s. `logs/t620-skip-audit.log` retains the full output, each named node outcome and both exact reasons. The four portable state-save/recovery tests passed. No platform guard was disabled, no Windows behavior was simulated as a substitute, and no permission was changed.

## Existing passing Windows coverage

Existing final-head Windows workflow run **49661927006**, job **152962584066**, is green:
https://github.com/osnova-gmbh/board/actions/runs/49661927006/job/152962584066

`ci-windows.json` records exact head and job success. Newly retained `logs/t620-final-windows-ci.log` is the complete job log fetched through configured GitHub access. It confirms checkout of **ca8c4f040e5c49740f82b9c8643f0d9e040c3b89** and this command:

```sh
uv run --python 3.11 --with pytest --with pytest-xdist --with pip --with pyyaml python -m pytest tests --ignore=tests/browser -n auto --dist loadfile -q -p no:cacheprovider
```

Result: **3333 passed, 5 skipped, 6 xfailed; 4644 subtests passed** (356.06s). The complete tests tree is included; neither file/node is excluded. On windows-latest both decorators are enabled (sys.platform == "win32"), and neither test body contains a further skip. The all-passing Windows suite therefore covers both actual Windows-only tests. The quiet CI output does not list passing node IDs individually; this conclusion is supported by its exact command, platform guards, test bodies and successful complete-suite result, rather than a fabricated named CI line.

Neither test nor board/store.py changed in the feature diff against merged main 9941432. The Windows owner_access/user_sid helpers are unchanged as well (the only agent-registration change is board/engines/claude.py). These skips establish no missing T620 coverage.

## Direct T620 coverage

The existing exact-head focused suites (policy hook, real authenticated HTTP boundaries, bridge, approvals and policy flow) have **284 passed and 625 subtests passed, zero skipped** (`logs/t620-sync-focused.log`). They cover all four file tools, protected/never-touch/outside targets, real symlink/junction behavior, HTTP approval paths, persisted file-input privacy, and unreadable/nested CLI commands. Windows CI covers their Windows implementations too. The full local result and the three browser passes remain valid and unchanged.

DONE: Both VM skips identified and reasons reproduced; existing final-head Windows coverage substantiated from definitions, workflow command and retained real CI log.
LEFT: None within T620.
NEEDS YOU: None.
GOAL REACHED: Yes.
CHECKPOINT: Source ca8c4f040e5c49740f82b9c8643f0d9e040c3b89 remains the PR head.
