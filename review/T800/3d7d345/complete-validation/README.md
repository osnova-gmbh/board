# Complete replacement-head validation — decision cf2rhesr

Target 3d7d34599ad4e707eea7b355d763ceac8ebbfedb confirmed OPEN/unmerged at dispatch. Same dedicated review branch/worktree, no implementation changes. Full local non-browser suite uses temporary BOARD_DATA and repository CI loadfile distribution; full browser suite uses the original temporary-state/server fixtures and pre-screenshot exception preservation. No assertion/timeout changes.

Windows plan: the existing `.github/workflows/nightly-windows.yml` supports workflow_dispatch and runs a full non-browser suite on a fresh windows-latest runner, not the normally filtered PR smoke job. Dispatched `gh workflow run nightly-windows.yml --ref fix/readable-review-approval-20261216` after confirming that branch points to exact target. No new workflow, repository setting, permission or source edit. Runtime head must match before crediting any result; selected green Linux CI or Win32 mypy is not Windows runtime evidence. Dispatch response and discovered runs retained; pending until observed completion/log inspection.

Commands started:

```
BOARD_DATA=$(mktemp -d /tmp/t800-3d7-full-XXXXXX) /tmp/t800-review-venv/bin/python -m pytest tests --ignore=tests/browser -q -p no:cacheprovider -n 4 --dist loadfile --no-loadscope-reorder
BOARD_CHROMIUM=/usr/bin/chromium PLAYWRIGHT_BROWSERS_PATH=/tmp/t800-playwright-complete BOARD_UAT_OUT=review/T800/3d7d345/complete-validation/captures /tmp/t800-review-venv/bin/python -I review/T800/3d7d345/complete-validation/browser_runner.py
/tmp/t800-review-venv/bin/ruff check .
/tmp/t800-review-venv/bin/mypy
/tmp/t800-review-venv/bin/mypy --platform win32
node --check static/board.js
python -I scripts/check_encoding.py
BOARD_POLICY=strict /tmp/t800-review-venv/bin/python -I tests/test_signals_telemetry_review_wave5b.py
```

The browser runner executes all tests/browser with `-vs --tb=long -p no:cacheprovider`; observes only test_board at line 457 to fsync its initiating exception before unchanged screenshot line 458, and separately retains screenshot-handler exceptions. It adds diagnostic Python overhead and does not fabricate an initiating exception if no failure occurs.

Native Windows run discovered and head-bound: **49728065054**, workflow_dispatch on fix/readable-review-approval-20261216, head **3d7d34599ad4e707eea7b355d763ceac8ebbfedb**, in progress on the existing windows-latest full-backend workflow. windows-runs.json/windows-status.json retain actual metadata. No Windows claim is credited until completion/log review. The workflow command is `uv run --python 3.11 --with pytest --with pytest-xdist --with pip --with pyyaml python -m pytest tests --ignore=tests/browser -n auto --dist loadfile --no-loadscope-reorder -q -p no:cacheprovider`.

Native full Windows run 49728065054 completed **failure** at exact head: 1 failed, 3857 passed, 5 skipped, 6 xfailed, 4767 subtests passed (346.97s). The failure is tests/test_self_cleanup.py::TestBoards::test_a_server_whose_launcher_has_ended_is_still_stopped_and_its_folder_kept_while_it_runs, line 329: stopped server's data directory still exists. No environment cause is established; it is not assigned to T798/T799 or dismissed as a baseline. Log retained in windows.log via configured GitHub job-log connector after shell redirect download was network-forbidden; network policy was not changed.

Local full results now completed: backend 3861 passed, 2 skipped, 6 xfailed, 4767 subtests passed (356.37s); browser 36 passed (527.75s). Original-exception observer recorded zero initiating/screenshot-handler exceptions in this browser run. Historical failed runs remain unchanged.

Next isolated native check uses a review-branch-only CI test harness, checks out immutable 3d7d345 as tested source, explicitly runs the changed boundary module and receipt module verbosely, and reruns the one failed cleanup case separately. Existing implementation/tests, workflow settings and permissions are not changed; the review-branch workflow override is restored after dispatch. Harness definition retained as a review artifact; runner metadata and tested-source SHA are distinguished.
