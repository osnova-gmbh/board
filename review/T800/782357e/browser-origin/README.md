# Initiating-exception browser rerun (decision nqjuzp6k)

Target is 782357ecc19343116ac610001713daec09722d39 in the same dedicated review worktree; implementation/static/browser-test diff against that target is empty. No assertion, timeout or implementation change. The original test fixture uses temporary tmp_path as BOARD_DATA, temporary settings/authority/policy, and an ephemeral loopback port (tests/browser/test_ui_e2e.py:26-56), not live Board.

Quoted source: `tests/browser/test_ui_e2e.py:456: except Exception:`; :457 prints diagnostics; :458 calls `page.screenshot(...)`; :459 re-raises. `page.set_default_timeout(6000)` is unchanged at :403. Retained browser.txt shows a screenshot timeout at :458, obscuring the initiating exception in its short traceback.

run.py observes the unchanged test frame. On entering :457 it fsyncs the active original exception and traceback before :458 can raise; screenshot-handler exceptions are separately retained. It does not force an error, mock browser/server behavior or relax thresholds. Trace observation adds some Python overhead, so this is a diagnostic rerun, not a clean performance certification. Full traceback output is requested. If the scenario passes, no initiating exception can be reconstructed from that pass and the old failure remains unresolved.

Command:

```
BOARD_CHROMIUM=/usr/bin/chromium PLAYWRIGHT_BROWSERS_PATH=/tmp/t800-playwright-complete BOARD_UAT_OUT=review/T800/782357e/browser-origin/captures /tmp/t800-review-venv/bin/python -I review/T800/782357e/browser-origin/run.py
```
