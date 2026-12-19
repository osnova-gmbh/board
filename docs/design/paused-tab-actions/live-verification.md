# Live acceptance evidence

Verified code revision: `c303d9bc` (continues PR #963; production UI unchanged in this verification pass).

## Commands and observed results

- `BOARD_CHROMIUM=/usr/bin/chromium BOARD_PAUSED_SHOT_DIR="$PWD/uat-artifacts/paused-live" .venv/bin/python -m pytest tests/browser/test_paused_tab_ui.py -v --basetemp=uat-artifacts/paused-data-4`
  - **8 passed in 65.65s**: layout plus full lifecycle, each at 1440×900 / 390×844, light / dark.
  - The recorded run used the same pytest command through a Python launcher that supplied `record_video_dir` to `Browser.new_page` before navigation. Installed system Chromium and ffmpeg were used; no provider credentials were required.
- Required release gate: `PATH="$PWD/.venv/bin:$PATH" BOARD_CHROMIUM=/usr/bin/chromium .venv/bin/python -I scripts/pre_pr_check.py --base origin/main`. Final result is retained in `uat-artifacts/paused-live/final-pre-pr.log` and the PR check results.

Each test starts `python -I server.py` on a dynamically allocated localhost port with an isolated `BOARD_DATA`, actual SQLite store and actual provider subprocess. Settings: `ci_watch=false`, `agents=claude`, strict policy; self-update and cleanup disabled by the supported browser server fixture. The previous pushed revision `49b75c68f33fd6f9a7fbf69080f71f1b7868f89a` is the rollback anchor.

## Acceptance ledger

| Criterion | Result / observed evidence |
| --- | --- |
| Six tabs and membership | PASS: Need 3, Working 1, Paused 2, Waiting 4, Done 1, All 11; pinned ORCH excluded from counts. Held work is in Paused; schedule, dependency, slot and snooze work is in Waiting. |
| Accept | PASS: HTTP 200; closed exactly T101/T102; permission thread T103 remains open. |
| Stop | PASS: real process receives KEEP_RUNNING via stdin; child PID observed alive, then dead after Stop; HTTP 200, stopped T104; Working 0, Paused 3 after process shutdown. |
| Resume | PASS: HTTP 200; resumes exactly user-held T104/T105; orchestrator-held T106 remains Paused. |
| Start | PASS: HTTP 200; started T107, woke T110; T108 slotWait and T109 dependency wait remain. Button becomes disabled when no safe candidates remain. |
| Disk and restart | PASS: SQLite readback confirms accepted/scheduled outcomes; after terminating and restarting the server on the same database, accepted threads stay Done, orchestrator hold stays Paused, slot/dependency work stays Waiting, cleared schedule/snooze fields stay cleared. |
| Layout and contrast | PASS: 20 screenshots directly inspected; no observed action/confirmation clipping, readable orange buttons in both themes, no document overflow, desktop utilities remain anchored on Done/All. Phone tabs scroll horizontally; composer overlays the lower viewport as in the existing design. |
| Video review | PASS: directly inspected 1-second frame sequences from all four complete lifecycle recordings; loading, stop-in-progress, Paused and final Waiting states observed. |
| External cloud execution | NOT EXERCISED: seeded cloud work is protected by a real SQLite cloud guard, preventing accidental external submission. This verifies safe preservation, not actual subscription slot saturation. |
| Production merge queue / Windows execution | NOT EXERCISED: neither is changed by this test-only continuation. No production queue was mutated. |

## Artifacts (workspace-relative, ignored by Git)

- `uat-artifacts/paused-live/browser.log`: complete 8-test result.
- `uat-artifacts/paused-live/live-{1440,390}-{light,dark}-{need,working-confirm,paused,waiting,done}.png`: inspected rendered matrix.
- `uat-artifacts/paused-live/{desktop,phone}-{light,dark}-sequence.png`: inspected recordings sampled at 1-second intervals, left to right then top to bottom.
- Full lifecycle videos in `uat-artifacts/paused-live/videos/`:
  - Desktop light: `page@6476b1653f66ccf0a4a6615f20da00c8.webm` (8.60s).
  - Desktop dark: `page@58652426f3b9c4f69660e1d4f3160bc4.webm` (8.52s).
  - Phone light: `page@287d9fcafbfd0af8156e12abbf82a770.webm` (8.40s).
  - Phone dark: `page@8f41bbd9f4da231c62515e28bd781850.webm` (9.00s).
- `uat-artifacts/paused-data-4/`: isolated databases, provider `.calls` PID/input audit and stderr logs. One separate desktop-dark restart recording is empty; the full desktop-dark lifecycle video above is intact, and restart assertions passed.

## Problems found and corrected

The previous provider fixture searched argv even though Board sends messages through stdin. It could exit immediately without keeping a real run alive. The fixture now implements stream-json input/replay acknowledgement and audits child PIDs. The previously artificial slot-wait fixture could be drained by startup recovery because no cloud pool was occupied; a durable guard now keeps that seeded cloud request safely unresolved. Stop takes approximately five seconds to finish terminating the runner, so the final-state assertion allows 15 seconds and additionally verifies the child actually died. Full lifecycle and real restart assertions now run in all four viewport/theme combinations.
