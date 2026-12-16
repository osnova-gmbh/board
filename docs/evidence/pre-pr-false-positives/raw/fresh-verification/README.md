# Fresh live verification

Executed against evidence commit `496abf93678b748f62e16e91f4edff8a96003887` on 2026-12-16. Exact argv, UTC timestamps, wall-clock durations, environment, exit codes and log paths are in [live-verification-record.json](live-verification-record.json).

| Actual command | Observed output | Exit |
|---|---|---:|
| `python -I scripts/pre_pr_check.py --base origin/main --force` | Ruff passed; both pinned mypy platforms passed (123 source files each); JS syntax, encoding, test quality and nine strict telemetry tests passed; `ALL CHECKS PASSED` | 0 |
| `python -m pytest tests/test_pre_pr_check.py -q` | `7 passed in 9.05s` | 0 |
| `python -m pytest tests/browser/test_answer_controls.py -q` | `2 passed in 7.88s` | 0 |
| `python -I docs/evidence/pre-pr-false-positives/raw/fresh-verification/live_http_smoke.py --out <output-directory>` | Production server PID 243574, ephemeral port 36607; `/` and `/api/state` both HTTP 200; three persisted fixture threads; desktop and phone rendered; zero page errors; cleanup succeeded and server exited 0 | 0 |

The browser tests use the real production server fixture and verify answer-button wrapping/dismissal, localStorage persistence, and a real `/api/snooze` POST with persisted state. The HTTP/render check uses isolated temporary `BOARD_DATA`, the production `app.Server`/`web.H` in a separate process, and Chromium 156.0.8078.79.

[Desktop capture](live-desktop.png) (1440×900 viewport) and [phone capture](live-phone.png) (390×850 viewport, full-page image) were directly inspected. The desktop shows the orchestrator and three fixture rows. The phone renders the orchestrator panel above the compact table and composer. This is focused rendering verification of an existing fixture, with no UI implementation changes.

## Reproduction

Use the previously documented development environment and system Chromium fallback when necessary. Keep temporary test repositories outside the checkout, while remaining in the workspace:

```sh
mkdir -p /workspace/board-t952-live-verification-tmp
export TMPDIR=/workspace/board-t952-live-verification-tmp
export BOARD_CHROMIUM=/usr/bin/chromium
export PYTEST_XDIST_AUTO_NUM_WORKERS=2
export PATH="$PWD/.venv/bin:$PATH"
python -I scripts/pre_pr_check.py --base origin/main --force
python -m pytest tests/test_pre_pr_check.py -q
python -m pytest tests/browser/test_answer_controls.py -q
python -I docs/evidence/pre-pr-false-positives/raw/fresh-verification/live_http_smoke.py --out .scratch/live-http-render
```

The initial attempt placed temporary fixtures inside the checkout. Its plain-directory fixture inherited the parent Git repository, and its miniature test repository inherited the parent Ruff rules; two regression tests failed. [The initial outputs](initial-temp-attempt/) are retained. The successful retry moved only temporary fixture storage outside the checkout. No tests were skipped or altered to obtain the passing result.

The original 16-scenario dataset remains unchanged, including its five recorded browser-assertion failure exits. This fresh verification covers the gate regression suite and the focused live HTTP/browser paths above.
