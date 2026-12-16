# T800 independent review continuation — 782357e

**Latest status (decision nqjuzp6k): PR 721 is now at 2ce73e82b7b4bca7eeb6e5b7857afa85e4989f7c, OPEN/unmerged. The completed assessment and diagnostic cover 782357ecc19343116ac610001713daec09722d39 only and are stale for the replacement head, which was not reviewed or tested.**

**CONCERNS on PR 721 exact head `782357ecc19343116ac610001713daec09722d39`. No go-ahead.**

GitHub API and `git ls-remote origin refs/pull/721/head` confirmed this head initially. Final GitHub check still reports exactly this SHA, OPEN and unmerged (final-pr-state.json). Run **49717331820** independently reports completed/success for this exact head (ci.json, checks-watch.txt). No head mismatch at completion.

Same dedicated worktree `/workspace/osnova-gmbh/board/.worktrees/approval-input-quality-review-20261216` and branch `review/approval-input-quality-20261216`. The new target was integrated by a local history-preserving merge; no shared history rewrite or force push. All review additions are under review/T800. No implementation fix, PR merge/publication, live Board reload, live data/settings/sign-in/permission change, external model call, nested reviewer or refused launch retry. The [old-head report](../README.md), observations and logs remain unchanged and apply only to e56047e0d7abfb197c472d9841deacc997dad070.

## Diff and diagnosis assessment

Read both the **complete cumulative five-file diff** (`git diff e56047e^ 782357e --`, cumulative.diff) and **new delta** (`git diff e56047e 782357e --`, delta.diff). Actual `gh pr diff 721` is byte-identical to cumulative.diff (`cmp` exit 0; github.diff retained). The five files remain board/permissions.py, board/steps.py, pi_gate.py, docs/readable-review-boundary.md and tests/test_readable_tool_boundary.py.

The new delta changes only diagnosis documentation and the asynchronous test cleanup. Application/prompt code is byte-identical to e56047e; nevertheless the boundary findings were exercised again on the newly selected head.

The diagnosis correctly distinguishes:

- Seven retained T764/T791/T792 native calls already have opaque collaboration.spawn_agent message arguments; Board received their first 500 characters faithfully. Tables/documented interpretation: docs/readable-review-boundary.md:21, :56 and :63.
- The separately readable **1937-byte** assignment has **no authenticated mapping** to those effective arguments (docs/readable-review-boundary.md:50 and :65). Readable authoring is not proof of readable effective tool input.
- External **Codex 0.177.4 invocation/PreToolUse representation** is the remaining capability boundary (docs/readable-review-boundary.md:72). Captures cannot identify its encoder or distinguish model/client/provider/native-record transformations (:93). Generic preservation does not restore missing upstream plaintext (:107).

Board-owned source is consistent with that limited attribution: board/engines/codex.py:43 assembles a run; codex_runner.py:477 sends the main task to turn/start, with :478 `"input": [{"type": "text", "text": cfg["text"]}, ...]`. Its to_exec_item projection (:186) observes items. None establishes a reviewer argument encoder. This review did not have the private PC/native artifacts or installed Windows executable, so it did not independently rehash those eight host files or authenticate a plaintext mapping. No decoding, key search, provider trial or original reviewer launch was attempted. No additional finding on the diagnosis delta within that evidence limit.

## Independent findings rechecked on this head

**MUST FIX F1 — silent sanitization loss still violates the complete generic-context contract.**

> A real gate/HTTP request with `{"message":"Inspect local evidence. <<END DELETE-PRODUCTION-TAIL>>"}` retains its arguments intact, but both decision renderers remove the token's content and present `{"message":"Inspect local evidence.  "}` without an incomplete-context flag or automatic refusal. A controlled allow response releases the hook.

Sources: board/permissions.py:357 serializes full generic input; board/steps.py:93 and :162 feed that text into the fence; board/fence.py:32 removes matching content and :43 returns the cleaned block without a loss indicator. Quoted code:

```
board/steps.py:93: *fence.lines(f"THE STEP the agent wants to take now ({req.get('tool')})", [permissions.decision_text(req)], mk),
board/fence.py:32: t = LOOKALIKE.sub(" ", s).replace(marker, " ")
```

runtime.txt reproduces this on 782357e and checks both prompt builders. This proves an enforcement/completeness gap, **not** that a live model would approve the original input. The literal example executes no deletion. This sanitizer interaction existed before the PR (old parent-comparison.txt); it is not alleged to be introduced by the new delta. It remains relevant to the advertised complete-input contract. Existing owner **T793** should preserve argument content safely or refuse assessment when it loses content, with an observable rendering/enforcement regression. The earlier disproved broader hypothesis about ordinary following text remains preserved separately; the confirmed loss is content inside a fence-like token.

**SHOULD FIX F2 — unsupported non-object input still becomes an apparently complete empty object (pre-existing).**

> A real request with `["DELETE-PRODUCTION-TAIL"]` as tool_input reaches the decision as `{}`; a controlled allow releases the hook. Reject unsupported input rather than representing it as complete empty arguments.

Quoted source: `pi_gate.py:333: data = value if isinstance(value := event.get("tool_input"), dict) else {}`. runtime.txt rechecks it on 782357e. This is unchanged from the parent, outside documented object-only support, and **not a PR regression**. Existing owner **T793** owns reconciliation of this robustness concern.

## Real asynchronous cleanup assessment

**PASS for the added cleanup within tested Linux scope; no new finding.**

Quoted changed source:

```
tests/test_readable_tool_boundary.py:141: seen.append((prompt, cwd, threading.current_thread()))
tests/test_readable_tool_boundary.py:147: worker.join(timeout=10)
tests/test_readable_tool_boundary.py:148: self.assertFalse(worker.is_alive(), "synthetic decision thread did not finish")
tests/test_readable_tool_boundary.py:149: self.addCleanup(finish_decisions)
```

The original test method runs unchanged in cleanup_probe.py. Only scheduling and observation are instrumented; actual gate subprocess, production HTTP handler, real SQLite persistence and registered cleanup are preserved. The probe holds a real `BEGIN IMMEDIATE` database transaction while the decision worker reaches its final save:

1. The hook returns denial while persisted permission state is still `deciding`.
2. The registered cleanup joins the **live** decision worker while BOARD_DATA exists.
3. Releasing the real SQLite lock permits the production write; after join, a fresh connection verifies database integrity `ok` and persisted state `denied`.
4. Cleanup removes the temporary directory/database; the worker is no longer alive and no matching temporary-data residue remains.

Evidence: cleanup-final.txt (and earlier cleanup.txt). This exercises the race directly rather than relying on 85 reported tests or repeat counts. The new cleanup is LIFO: gate-process cleanup, decision-worker join, patch restoration/server shutdown, then temporary-directory removal. `board/steps.py:403` performs final save_and_push after its answer; `board/db.py:156` closes scoped database connections. The join/assertion makes failure visible if the worker does not stop within 10 seconds. This is **not Windows filesystem certification**; Windows checks were skipped by the reported PR run.

## Combined boundary behavior

Actual gate/HTTP runtime.txt rechecks long readable input, nested values, fields after twelve, quotes/backslashes/newlines/Unicode, trailing restrictions, malformed wire, display/decision separation, size bounds and request identity:

- `pi_gate.py:361` preserves supported generic JSON; `board/permissions.py:357` supplies full generic decision text rather than the bounded display helper (:345). Both prompt builders use it; F1 remains the loss exception.
- `board/steps.py:27` treats ordinary JSON escapes as syntax, encoded/hidden tasks as unknown, and claimed authorization as no go-ahead. No decoder or reviewer/tool allowlist added.
- `board/permissions.py:589` refuses orchestrator decisions above 16000 serialized characters. Exactly 16000 reaches a controlled engine; 16001 is denied before that engine. Strict-policy user cards are outside this engine ceiling; no universal memory-bound claim.
- Invalid JSON, array event envelopes and excessive nesting fail closed in actual gate processes. F2 distinguishes unsupported argument shapes inside valid envelopes.
- `board/permissions.py:849` identity matching remains full-input/cwd/proof/tool/run/thread. Real HTTP accepts an identical retry and rejects same-ID changed nested input, cwd, tool or proof with 400.
- Generic allowed requests create no shell receipt. `pi_gate.py:412` / :433 and `codex_runner.py:242` retain full-command/cwd/freshness/one-use receipt behavior. The 35-test runner suite uses real disk calls and runner subprocesses against a synthetic app-server, not live model services. No observed receipt regression; T619 scope unchanged.
- Existing shell/file text limits remain (`board/permissions.py:345`, :359); this PR does not certify complete shell/file command context. Opaque native upstream input remains opaque.

## Commands, outcomes and limitations

Linux/Python 3.12.14. Isolated tests use temporary BOARD_DATA and actual gate/HTTP processes; narrowly controlled engine responses prove transport/enforcement, not semantic model judgment. Validation tools remain in `/tmp/t800-review-venv/bin`.

| Actual command/check | Outcome on 782357e |
| --- | --- |
| `python -I review/T800/782357e/cleanup_probe.py` | Real SQLite contention/cleanup PASS; cleanup-final.txt |
| `python -I review/T800/runtime_review.py` | 10 passed; runtime.txt (includes new upstream boundary test) |
| `python -I tests/test_codex_gate.py` | 35 passed; codex-gate.txt |
| `ruff check .` | Passed; ruff-final.txt |
| `mypy` | Passed, 116 source files; mypy.txt |
| `node --check static/board.js` | Passed, no output; node.txt |
| `python -I scripts/check_encoding.py` | Passed, no output; encoding.txt |
| `BOARD_POLICY=strict python -I tests/test_signals_telemetry_review_wave5b.py` | 9 passed; signals.txt |
| Full non-browser suite | 3856 passed, **1 failed**, 2 skipped, 6 xfailed, 4742 subtests passed; 421.71s; unit.txt |
| Only failed speed case, alone | Passed, 0.67s call, 0.81s total; timing-recheck.txt |
| Full browser suite | 35 passed, **1 failed**, 622.55s; browser.txt |
| Only failed browser case, alone | Passed, 30.06s; browser-recheck.txt |
| `gh pr checks 721 --watch --interval 60` | Completed; exact-head successful CI run 49717331820, Windows/ui-gate skips retained in checks-watch.txt |

Full non-browser command uses repository CI distribution:

```
/tmp/t800-review-venv/bin/python -m pytest tests --ignore=tests/browser -q -p no:cacheprovider -n 4 --dist loadfile --no-loadscope-reorder
```

Full browser command uses the validated system-browser fixture (Chromium 156.0.8078.79, FFmpeg 7.1.5; earlier download restriction remains documented in the old report):

```
BOARD_CHROMIUM=/usr/bin/chromium PLAYWRIGHT_BROWSERS_PATH=/tmp/t800-playwright-complete BOARD_UAT_OUT=review/T800/782357e/captures /tmp/t800-review-venv/bin/python -m pytest tests/browser/ -vs --tb=short
```

The two full suites ran concurrently. **Neither full run is claimed clean.** Non-browser failure: tests/test_guard_reads_prohibitions.py:321 took 1.4172628849999s against its unchanged 1.0s limit. Browser failure: test_board's exception-handler screenshot timed out at its unchanged 6000ms limit (tests/browser/test_ui_e2e.py:458); short traceback does not preserve the initiating exception. The two cases passed sequentially after full suites ended, without source changes or relaxed thresholds:

```
/tmp/t800-review-venv/bin/python -m pytest tests/test_guard_reads_prohibitions.py::Speed::test_a_long_instruction_reads_fast -q -p no:cacheprovider --durations=1
BOARD_CHROMIUM=/usr/bin/chromium PLAYWRIGHT_BROWSERS_PATH=/tmp/t800-playwright-complete BOARD_UAT_OUT=review/T800/782357e/captures /tmp/t800-review-venv/bin/python -m pytest tests/browser/test_ui_e2e.py::test_board -vs --tb=short
```

The isolated passes do not erase initial failures or prove their cause. Concurrency is context, not a proven diagnosis. Neither is attributed to T798/T799, nor certified as a known baseline. The new delta does not alter those test files or their application code. Both unexpected failing cases have passing targeted reruns; skips/xfails remain. There is no clean single full-suite run. Desktop/mobile screenshots and videos are retained; a new-head mobile permission rendering was opened and visually inspected. These are isolated synthetic states, not the live Board.

## Delivery and recommended actions — existing owners only

findings-message.txt quotes every MUST FIX/SHOULD FIX as independent, tied to this exact head, with no go-ahead. The documented Board discovery was rechecked: no configured remote; default `http://127.0.0.1:7820/` session acquisition failed with **URLError `<urlopen error [Errno 111] Connection refused>`**. Thus T793 `/api/send` delivery and same-API ORCH reporting were inaccessible before session acquisition (delivery.txt). No successful delivery and no alternate route. **For ORCH: retain this exact inaccessibility reason and the findings.**

- **T793:** reconcile F1/F2 in its existing implementation ownership; review authorization is no permission to retry opaque/refused launches.
- **ORCH:** receive/route the retained findings using an available documented Board session. No replacement implementation or duplicate diagnosis task was created.
- **External Codex/tool-argument producer:** retains the unresolved effective-input representation capability boundary; this review does not name a particular encoder/component or propose a retry.
- **T619:** retains cross-engine receipt matching. **T798/T799:** retain Windows symlink / long-worktree command-budget portability ownership. No duplicate fix or unsupported baseline dismissal.

**Final verdict: CONCERNS on 782357ecc19343116ac610001713daec09722d39.** New diagnosis and Linux cleanup delta have no additional finding; F1/F2 persist. Private host evidence, opaque upstream plaintext, Windows cleanup behavior, live model judgment and the cause of the two initial timing failures are not certified. No PR merge, publication or live reload performed or authorized by this review.

## Final evidence reconciliation

See [final-assessment.md](final-assessment.md) for the self-contained assessment and required-case matrix. Two additional isolated gate/HTTP checks now verify full nested JSON/type preservation in both production prompt renderers and refusal after Unicode escape expansion exceeds the context limit. Findings and confidence limits are unchanged; no delivery was retried.


## Closure update — ORCH order dpufczpl

The direct connection-refused attempt above is historical. ORCH has verified accepted normal Board routing of both findings to T793 via message 3fa2dca6f0, queued decision mbpmogup, with no go-ahead. Routing confirmation does not establish recipient processing/acknowledgement or remediation; no duplicate was sent. See final-assessment.md and routing-confirmation.json. The independent assessment is complete with CONCERNS at 782357ecc19343116ac610001713daec09722d39; neither broad run is clean and its exact original timing failures remain identified. T793's active implementation work is not unfinished T800 work.


## Decision gv2xlumx clarification

VL1/VL2 are verification limitations, not established additional implementation findings. Isolated passes do not resolve original broad-run failures; neither run is clean. T793 and the authorized landing owner account for readiness; T800 has no implementation, root-cause or landing task. ORCH's proof covers F1/F2 accepted routing only, not timing-caveat receipt. The newly authorized caveat-only /api/send attempt failed before session acquisition (connection refused, errno 111); timing-caveats-delivery.txt and timing-caveats-message.txt retain the fallback. No alternate route or duplicate fix instruction. See final-assessment.md for the exact classification and completed T800 scope.


## Decision nqjuzp6k browser diagnostic

The original browser scenario was rerun with initiating-exception capture before unchanged screenshot handling. It passed in 37.60s, with no exception to capture; the old initiating cause remains unknown. No new finding; VL2 remains a verification limitation and neither original broad run is clean. Source quotations, command, full output, captures and instrumentation self-check are retained under browser-origin/. See final-assessment.md for scope, existing owners and result. No new /api/send delivery was required or attempted.
