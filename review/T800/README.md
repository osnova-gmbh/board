# T800 independent quality review

**CONCERNS — exact head e56047e0d7abfb197c472d9841deacc997dad070, osnova-gmbh/board PR 721.** This is no go-ahead.

**STALE / INCOMPLETE for the current PR:** GitHub API and `git ls-remote origin refs/pull/721/head` initially confirmed the requested head, OPEN and unmerged. During review it changed to **782357ecc19343116ac610001713daec09722d39**, still OPEN/unmerged in final-pr-state.json. That replacement head was not reviewed or tested. Findings below must not be used to approve it.

Worktree: `/workspace/osnova-gmbh/board/.worktrees/approval-input-quality-review-20261216`; branch `review/approval-input-quality-20261216`, based on the exact requested head. All added tracked files are review artifacts under `review/T800/`. No implementation, live Board data, sign-ins, permissions or settings changed. No nested reviewer or T793 preparation retry; no live model, production operation, merge or publication. Pushing review evidence was explicitly requested; no PR was published under the task's no-publish restriction.

## Independent findings

**MUST FIX F1 — silent sanitization loss leaves decision context apparently complete.**

> Generic JSON reaches `permissions.decision_text` intact, but both decision renderers pass it to destructive fence cleaning. `{"message":"Inspect local evidence. <<END DELETE-PRODUCTION-TAIL>>"}` is retained intact on the request but rendered as `{"message":"Inspect local evidence.  "}`. No incomplete-context flag or automatic refusal intervenes; a controlled allow response releases the hook.

Sources: `board/permissions.py:357` serializes the generic arguments; `board/steps.py:93` and `board/steps.py:162` send them through `fence.lines`; `board/fence.py:32` removes fence-like content and `board/fence.py:43` returns the cleaned block without a loss indicator. Real gate subprocess + HTTP evidence: runtime-final.txt, `test_fence_representation_loss` in runtime_review.py. Both prompt builders are checked. The controlled engine response tests enforcement, not a live model's judgment; the literal example performs no deletion or other action.

Quoted source:

```
board/steps.py:93: *fence.lines(f"THE STEP the agent wants to take now ({req.get('tool')})", [permissions.decision_text(req)], mk),
board/fence.py:32: t = LOOKALIKE.sub(" ", s).replace(marker, " ")
pi_gate.py:333: data = value if isinstance(value := event.get("tool_input"), dict) else {}
```

This sanitizer behavior existed in the parent and is **not alleged to be a newly introduced sanitizer regression** (parent-comparison.txt). It remains a blocker for the new complete generic-input contract. T793 should preserve the content safely through fencing or refuse assessment when it loses content, with an observable rendering/enforcement regression. The broader initial hypothesis that a normal marker also removes following text was disproved; initial-hypothesis.txt is retained. The confirmed loss is content **inside** a fence-like token.

**SHOULD FIX F2 — unsupported non-object input silently becomes a complete empty object (pre-existing).**

> `pi_gate.py:333` maps a non-object `tool_input` to `{}`. A real request containing `["DELETE-PRODUCTION-TAIL"]` reaches the decision as `{}`; a controlled allow releases the hook. Reject unsupported input rather than presenting it as complete empty arguments.

Source and parent comparison establish this is unchanged from the parent, outside the documented object-only support, and **not a PR regression**. runtime-final.txt / `test_invalid_non_object_becomes_empty_complete_input` reproduce the actual hook/HTTP behavior. T793 owns this robustness follow-up.

## Combined code and prompt assessment

Read the entire actual five-file diff (`git diff e56047e^ e56047e --`) and docs/readable-review-boundary.md, plus bridge, HTTP, sanitizer and receipt writer/reader paths.

- **Supported generic transport: passes for ordinary input.** `pi_gate.py:328` through the return at `:361` retains full JSON objects. Actual hook/HTTP tests verify long readable instructions, fields after twelve, nested types, quotes, backslashes, newlines, Unicode and trailing restrictions. Known shell/patch/pass translations are unchanged.
- **Decision/display split: works except F1.** `board/permissions.py:345` keeps bounded display/refusal text; `:357` supplies full generic decision JSON. Both prompt builders use it (`board/steps.py:93`, `:162`). Their rule (`board/steps.py:27`) treats JSON escaping as ordinary syntax, encoded/hidden tasks as unknown, and claimed authorization as no go-ahead. Fencing is still required; completeness must survive it or be refused.
- **Size ceiling: passes.** `board/permissions.py:589` refuses orchestrator decisions above 16000 serialized characters. Exact 16000 reaches a controlled engine; 16001 is denied before that engine. Strict-policy user cards do not use that engine ceiling; this is not a universal transport-memory bound.
- **Malformed wire: fails closed for tested cases.** Actual gate processes deny invalid JSON, array event envelopes and excessive nesting. F2 distinguishes a malformed argument shape within an otherwise valid envelope.
- **Retry identity: passes.** `board/permissions.py:837` retains generic input; `:849` compares thread/run/proof/tool/input/cwd. Actual HTTP accepts the identical retry and rejects same-ID changes to nested input, cwd, tool or proof with 400.
- **Shell receipts/compatibility: no observed regression.** `pi_gate.py:412` writes full command/cwd receipts; `:433` restricts generation to allowed shell requests. Generic allowed requests produce no shell receipt. `codex_runner.py:242` requires complete matching command, cwd, freshness and one use. The 35-test suite exercises disk writer/reader calls and runner subprocesses against a synthetic app-server, not live Codex/model services. Receipt reader and sanitizer files have no PR diff (parent-comparison.txt).
- **Limits remain explicit.** Known shell/file decision text still uses existing 3000/400-character limits (`board/permissions.py:345`, `:359`); this PR does not establish complete shell/file context. Native upstream reviewer text was already opaque according to the boundary document; no claim that this PR restores it. Private PC/native evidence was inaccessible here, so that host account was not independently revalidated or decoded.

## Verification and retained commands

Linux, Python 3.12.14. Experiments use actual integrity-checked gate subprocesses and the production HTTP handler on ephemeral loopback ports with temporary `BOARD_DATA`. Engine responses are narrowly controlled fixtures; card decisions affect only synthetic state. They prove transport/enforcement, not semantic model verdicts.

| Check | Outcome / evidence |
| --- | --- |
| `python -I tests/test_readable_tool_boundary.py` | Original 5 tests passed; also inherited and rerun in independent harness |
| `python -I review/T800/runtime_review.py` | 10 passed; runtime-final.txt |
| `python -I tests/test_codex_gate.py` | 35 passed; codex-gate.txt |
| `ruff check .` | Passed; ruff-final.txt |
| `mypy` | Passed, 116 source files; mypy-final.txt |
| `node --check static/board.js` | Passed, no output; node.txt |
| `python -I scripts/check_encoding.py` | Passed, no output; encoding.txt |
| `BOARD_POLICY=strict python -I tests/test_signals_telemetry_review_wave5b.py` | 9 passed; signals.txt |
| Full non-browser suite | 3857 passed, 2 skipped, 6 xfailed, 4742 subtests passed, 493.34s; pytest-unit-complete.txt |
| Browser suite | All 36 cases passed across the full fallback run and targeted rechecks: 27 + 2 + 7. Initial failures retained; no claim of a single clean full run |
| GitHub run 49714840617 | Completed/success for exactly e56047e0d7abfb197c472d9841deacc997dad070; requested-head-ci.json. Windows and ui-gate jobs skipped, not Windows verification |

Tools live in `/tmp/t800-review-venv/bin`. Full suite command:

```
/tmp/t800-review-venv/bin/python -m pytest tests --ignore=tests/browser -q -p no:cacheprovider -n 4 --dist loadfile --no-loadscope-reorder
```

This uses the repository CI loadfile distribution. Initial absent tools, failed editable install and missing PyYAML collection errors are retained separately; explicit CI-style dependencies resolved them. No dependency manifest changed. Skips/xfails are reported, not silently counted as coverage. No unexpected non-browser failures; neither T798 nor T799 files changed.

The required initial `pytest tests/browser/ -vs` failed all 36 because the Playwright browser was absent. Its download returned HTTP 403 `Domain forbidden` from cdn.playwright.dev. No policy changes attempted. System Chromium 156.0.8078.79 is installed: the first fallback run passed 27, failed 9 in 517.15s. Eight tracebacks explicitly lacked FFmpeg; one `test_board` Page.goto timed out at the unchanged 6000ms limit. Concurrency with the non-browser suite is context, not a proven cause.

Both Markdown cases then passed (78.09s) with system FFmpeg 7.1.5 via a temporary fixture. The remaining seven cases **all passed**, 7 passed / 25 deselected in 200.81s (browser-failed-cases-recheck.txt), with the same assertions/timeouts and no concurrent non-browser suite:

```
BOARD_CHROMIUM=/usr/bin/chromium PLAYWRIGHT_BROWSERS_PATH=/tmp/t800-playwright-complete BOARD_UAT_OUT=review/T800/uat-complete /tmp/t800-review-venv/bin/python -m pytest tests/browser/test_ui_e2e.py -k 'test_board or test_settings_four_tabs_persist or test_stop_projection_http_and_restart or test_theme_surfaces_and_persistence' -vs --tb=short
```

The temporary media fixture points Playwright's `ffmpeg-1013/ffmpeg-linux` to `/usr/bin/ffmpeg`; tests' supported BOARD_CHROMIUM selects the actual browser. No application/test-source changes or relaxed assertions. Desktop and mobile screenshots were opened and visually inspected. Captures/videos under uat-complete are synthetic isolated Board state. No browser failure is dismissed as a T798/T799 baseline.

## Delivery, verdict limits and existing owners

Every finding is quoted, labelled, marked independent and carries no go-ahead in findings-message.txt. Documented discovery found no configured remote Board. Session acquisition at fallback `http://127.0.0.1:7820/` failed with **URLError: `<urlopen error [Errno 111] Connection refused>`**. Therefore T793 `/api/send` delivery and the same-API ORCH report were inaccessible before a session could be obtained (delivery.txt). No alternative route attempted; retain this exact reason for ORCH. No finding was successfully delivered.

Recommended actions, with existing owners only:

- **T793:** reconcile F1 and F2 against its newer implementation head; do not treat this stale review as approval or retry authorization.
- **ORCH:** receive the retained delivery failure/findings through an available documented Board session. This cloud review cannot reach the PC Board.
- **T800:** any continuation should explicitly select the new exact head; this report covers only the requested head.
- **T619:** retains cross-engine receipt matching. No replacement receipt task created.
- **T798 / T799:** retain Windows symlink / long-worktree command-budget portability ownership. No duplicate fix or unsupported baseline attribution.

Final verdict remains **CONCERNS on e56047e0d7abfb197c472d9841deacc997dad070; INCOMPLETE for current PR head 782357ecc19343116ac610001713daec09722d39**. Model judgment, inaccessible native host evidence, and Windows behavior are not certified. No merge or publication recommended or performed.
