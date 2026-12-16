# T800 independent quality review (in progress)

Reviewed target: osnova-gmbh/board PR 721, exact head e56047e0d7abfb197c472d9841deacc997dad070.
Dedicated worktree: .worktrees/approval-input-quality-review-20261216; branch review/approval-input-quality-20261216.
No implementation changes. No nested reviewer, live model, production request or retry of T793's refused preparation.

STALE REVIEW: Initially GitHub API and git ls-remote both confirmed the requested head, OPEN and unmerged. During review GitHub changed to 782357ecc19343116ac610001713daec09722d39. Findings and tests here apply ONLY to e56047e0d7abfb197c472d9841deacc997dad070. The new head is not reviewed.

Provisional verdict: CONCERNS on the requested exact head; INCOMPLETE for the current PR head. See findings-message.txt for quoted MUST FIX F1 and SHOULD FIX F2, including their pre-existing aspects. See runtime.txt and runtime_review.py for actual gate subprocess/HTTP evidence. Initial-hypothesis.txt retains a disproved broader hypothesis: an ordinary fence followed by tail text DOES preserve the tail. The confirmed case removes content WITHIN the fence-like token, not arbitrary following text.

Delivery blocked: documented Board discovery found no configured remote; default http://127.0.0.1:7820 refused connection during session acquisition (URLError, errno 111). T793 /api/send and ORCH reporting are inaccessible at that target. No alternate routes attempted. findings-message.txt retained for the existing owners.

Validation still in progress. Original 5 boundary tests and 35 Codex gate/runner tests passed. Independent run: 9 tests passed, including inherited boundary cases. Required tools initially absent; isolated dependency installation underway. Static JS and encoding checks passed; strict telemetry tests 9 passed. Exact-head GitHub run 49714840617 was completed/success; Windows and ui-gate jobs were skipped. This is not a Windows verification claim.

## Source review and interpretation

Read the entire five-file diff (`git diff e56047e^ e56047e --`), docs/readable-review-boundary.md, the request bridge, HTTP permission handler, fence sanitizer and receipt writer/reader. No original private PC evidence is accessible here; the upstream opacity account is a documented limitation, not independently revalidated host evidence.

- pi_gate.py:328-361 retains the complete supported generic JSON object; known shell, patch and pass translations are unchanged. Fields after twelve, nested types and long readable restrictions survive (actual bridge/HTTP tests).
- board/permissions.py:345-361 separates short display/refusal text from generic decision JSON. board/steps.py:93 and :162 use the new helper in both ordinary and second-look decision prompts. The rule at board/steps.py:27-29 distinguishes ordinary JSON escaping from opaque tasks and claimed authority. No decoder or reviewer allowlist was added.
- board/permissions.py:589-592 refuses orchestrator decisions over 16000 serialized characters. Runtime boundary tests verify exactly 16000 reaches a controlled decision and 16001 is denied before that engine. Strict-policy user cards do not use that engine ceiling; the documented claim is specifically before orchestrator assessment, not a universal transport-memory bound.
- board/permissions.py:837-852 keeps full generic input and compares thread/run/proof/tool/input/cwd for retries. No identity-matching change in the PR. pi_gate.py:412-419 writes shell receipts with command/cwd, and :433-434 restricts generation to allowed shell calls; generic allowed requests produce no shell receipt. codex_runner.py:242-267 requires full command, matching cwd, freshness and one use. The 35-test gate/runner suite includes real receipt disk writer/reader calls and runner subprocesses against a synthetic app-server. It does not use a live Codex/model service.
- Known shell/file decision text still uses the existing 3000/400-character display limits (permissions.py:345-360). This review does not claim complete shell/file command context, a new regression there, or a repair to upstream opaque reviewer instructions. The change is the separate generic representation-loss fix.

F1 is a completeness blocker for that supported generic contract even though fence cleaning existed before this PR. F2 is a robustness concern outside the documented object-only support and is demonstrably pre-existing (`git show e56047e^:pi_gate.py`, line 333); it is not alleged to be a regression. No observed test failure has been assigned to T798 or T799 without evidence.

## Reproduction commands

Run in the dedicated worktree:

```
python -I tests/test_readable_tool_boundary.py
python -I tests/test_codex_gate.py
python -I review/T800/runtime_review.py
ruff check .
mypy
node --check static/board.js
python -I scripts/check_encoding.py
BOARD_POLICY=strict python -I tests/test_signals_telemetry_review_wave5b.py
pytest tests --ignore=tests/browser -q -p no:cacheprovider
pytest tests/browser/ -vs
```

The installed validation tools live in /tmp/t800-review-venv/bin; subsequent runs use that environment's Python/tools. Initial missing tools and failed editable installation are retained in separate logs. Explicit CI-style dependency installation succeeded. Chromium installation failed with HTTP 403 `Domain forbidden` from cdn.playwright.dev. No network-policy or permission changes were made.

Validation update: lint passes; mypy passes (116 source files). The first full non-browser collection stopped on missing PyYAML (3 collection errors); installed PyYAML and pytest-xdist, then started the complete suite using the repository's CI loadfile distribution with four workers. The first browser run had 36 failures because Playwright's downloaded executable was absent after the blocked download; this is an environment limitation, not attributed to T798/T799 or this PR. System Chromium exists at /usr/bin/chromium, so a second actual browser run uses a temporary PLAYWRIGHT_BROWSERS_PATH fixture pointing to that executable, without application or test-source changes.

Additional actual HTTP verification: an identical request retry is accepted, but changes to nested input, cwd, tool or proof with the same request ID are rejected (400). System Chromium now exercises actual pages; some tests pass and others fail. Those failures remain unclassified pending suite completion and are not dismissed as T798/T799 baselines.

Browser diagnosis: isolated repeat of the Markdown failure stops at `BrowserContext.new_page: Executable doesn't exist at /tmp/t800-playwright/ffmpeg-1013/ffmpeg-linux` (markdown-diagnostic.txt). Installed system media tools are Chromium 156.0.8078.79 and FFmpeg 7.1.5. A separate complete temporary fixture now uses the tests' supported BOARD_CHROMIUM=/usr/bin/chromium and a temporary FFmpeg path. This tests the dependency explanation; it is not an assertion that all browser failures share that cause.

The complete system-media fixture passed both real Markdown browser tests (1440px and 390px), 2 passed in 78.09s. Screenshots/videos are retained under uat-complete; the desktop light screenshot was opened and visually inspected. This confirms the missing FFmpeg explanation for those two prior failures. Other browser failures are still pending diagnosis from their actual tracebacks.

Completed non-browser regression suite: **3857 passed, 2 skipped, 6 xfailed, 4742 subtests passed in 493.34s**. Exact command used the temporary venv Python with `-m pytest tests --ignore=tests/browser -q -p no:cacheprovider -n 4 --dist loadfile --no-loadscope-reorder` (repository CI distribution). No unexpected failures. The skipped/expected-failure counts are retained explicitly; this is Linux/Python 3.12 validation, not Windows portability verification. Neither T798 nor T799 files were changed.

First system-Chromium full browser run completed: **27 passed, 9 failed in 517.15s**. Eight failures explicitly report absent FFmpeg; the remaining `test_board` failure is a 6000ms Page.goto timeout while the full non-browser suite was also running (concurrency is context, not a proven cause). Both Markdown failures subsequently passed with the complete media fixture. Rechecking only the other seven failed cases with complete media and without the non-browser suite, without relaxing any assertion or timeout. No failure is assigned to T798/T799.
