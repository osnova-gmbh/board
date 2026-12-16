# Initiating-exception browser rerun (decision nqjuzp6k)

Target is 782357ecc19343116ac610001713daec09722d39 in the same dedicated review worktree; implementation/static/browser-test diff against that target is empty. No assertion, timeout or implementation change. The original test fixture uses temporary tmp_path as BOARD_DATA, temporary settings/authority/policy, and an ephemeral loopback port (tests/browser/test_ui_e2e.py:26-56), not live Board.

Quoted source: `tests/browser/test_ui_e2e.py:456: except Exception:`; :457 prints diagnostics; :458 calls `page.screenshot(...)`; :459 re-raises. `page.set_default_timeout(6000)` is unchanged at :403. Retained browser.txt shows a screenshot timeout at :458, obscuring the initiating exception in its short traceback.

run.py observes the unchanged test frame. On entering :457 it fsyncs the active original exception and traceback before :458 can raise; screenshot-handler exceptions are separately retained. It does not force an error, mock browser/server behavior or relax thresholds. Trace observation adds some Python overhead, so this is a diagnostic rerun, not a clean performance certification. Full traceback output is requested. If the scenario passes, no initiating exception can be reconstructed from that pass and the old failure remains unresolved.

Command:

```
BOARD_CHROMIUM=/usr/bin/chromium PLAYWRIGHT_BROWSERS_PATH=/tmp/t800-playwright-complete BOARD_UAT_OUT=review/T800/782357e/browser-origin/captures /tmp/t800-review-venv/bin/python -I review/T800/782357e/browser-origin/run.py
```

## Observed outcome and comparison

**1 passed in 37.60s**; actual Chromium, original server subprocess and upstream test fixture. Cold samples 3079.2 / 2054.7 / 1564.2ms (median 2054.7ms); warm stats 52.2ms. Result.json records zero initiating exceptions and zero screenshot-handler exceptions. The passing run never entered the error handler, so no original exception existed in this rerun to preserve. Its empty exceptions.jsonl is not evidence that the earlier initiating cause has been resolved or recovered.

A separate synthetic observer self-check verifies that the diagnostic mechanism fsyncs a ValueError before a subsequent RuntimeError at the screenshot line, in that order. It runs only in a temporary directory, forces no error in the actual browser test and is not evidence of a real browser failure (observer-selfcheck.json).

Compare retained ../browser.txt: full run 35 passed / 1 failed in 622.55s, `tests/browser/test_ui_e2e.py::test_board`, line 458: `Page.screenshot: Timeout 6000ms exceeded` in the exception handler, with the initiating exception absent from the short traceback. Earlier standalone ../browser-recheck.txt passed in 30.06s. This new instrumented pass adds a properly observed isolated trial; it does not erase the old failure or prove concurrent load caused it. **Neither original full suite is clean.**

Classification: no reproducible failure in this trial and **no new implementation finding**. Retain **VL2 as a verification limitation**: original failure and initiating cause remain unresolved. Existing T793 implementation/PR validation ownership and ORCH/authorized landing readiness ownership remain unchanged; this is not T798/T799's symlink/long-worktree issue and no replacement fix task is created. VL1 remains separately recorded and was not rerun by this browser-only instruction.

No new finding therefore requires /api/send delivery in this decision; no Board discovery, duplicate F1/F2 message or alternate route was attempted. Previously accepted F1/F2 routing and unverified caveat receipt retain their separate provenance. No live model semantics, Windows behavior or upstream opaque-input restoration is certified by this browser pass.
