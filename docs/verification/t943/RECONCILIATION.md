# T943 evidence audit and requirement reconciliation

Latest retained run: `artifacts-staging-f3f2814e/` (revision `f3f2814e148bc367673a2a678b08c3e0101f8cc0` = origin/staging at run time; Python 3.13, Chromium 1243 headless, Playwright 1.63.0, Linux cloud container). Earlier run on origin/main `2cbdad1a`: `artifacts/` (same driver, same results).
Commands: `cd docs/verification/t943 && T943_OUT=<dir> python3 acceptance.py <1440|390> <light|dark>` (four runs); `pytest -q tests/test_index_ui.py tests/test_screen_snap.py tests/test_screens_end.py tests/test_orch_lands_at_bottom.py tests/test_queued_message_and_card.py` → 189 passed, 7 skipped.
Integrity: `artifacts-staging-f3f2814e/MANIFEST.json` lists size/sha256 of every file; per combination 12 PNG, 2 videos (`video-chat.webm` 7.9–18.0 s, `video-screens.webm` 5.4–5.7 s, real-time), `results.json`. Every claim below has a matching named step in `results.json`; no claim lacks one.

## Count correction
Each combination has 29 passing rows: 25 behavioural/UI steps plus 4 hygiene rows (browser console clean and server stderr free of Traceback, in each of the chat and screens phases), and 1 informational row (captured error text). Earlier replies called all 29 "behavioural"; 25 is the accurate behavioural count.

## Video review (all 8 videos × 2 viewports × 2 themes)
Each video was reviewed as a 12-frame contact sheet (`contact-sheets/<combo>-video-<phase>.png`, ~1.5 fps), not played back continuously. Observed: thread switches in both modes; reload frames ("loading the threads"); chat ending on the final answer plus "done" notice; Screens card "Export N ready" with row highlight following; error line frames. Headless recording shows no pointer, so clicks are inferred from state changes. Individual screenshots opened: see REPORT.md plus the 390 light Screens "Result 64" frame in this run.

## Rejected actions: intercepted vs genuine
* Injected: `page.route("**/api/status")` fulfils HTTP 409 with `user message pending` (row button) and `pending review` (card accept). The backend is not reached. Frame in 390 videos shows `t3: not sent: pending review`. This proves only the UI's display and recovery path.
* Genuine: my own server process is killed (`proc.kill()`), then row and card actions are clicked. Observed texts differ by control: the row button shows `failed to fetch` and the card accept shows `t3: not sent: no board connection` (both visible in the 390 screens videos); card stays active, button re-enabled. This is a real transport failure, not an HTTP rejection from the backend.
* Not obtained: a genuine backend HTTP 4xx from `/api/status` through the UI (user-initiated done always dismisses pending delivery; startup normalises waiting/done states).

## Original requirement → evidence
| Requirement | Evidence / source | Status |
|---|---|---|
| Own worktree `C:/ai/_experiments/board/.worktrees/...`, branch `verify/local-screens-acceptance-20261216` from origin/main | Windows path not available in the Linux cloud; same-named branch created from origin/main in the cloud checkout | Deviation (path) |
| Read original T896 requirements and retained reports read-only | Not accessible from the cloud; requirements were taken from the T943 task text and the merged tests of #794/#833 (`tests/browser/test_ui_e2e.py`) | Not done as stated |
| Apply verify-board-live to relevant flows only | Skill read and followed (steps 1–3, 5 for the relevant flows); queue/merge-queue checks not relevant | Done |
| Own real server, isolated `BOARD_DATA`, free port, shared Board untouched | `common.py:server()`; port ≠ 7820; no calls to shared Board | Pass |
| 1440 and 390, light and dark | four runs, `results.json` | Pass |
| Chosen mode survives switches over ≥5 varied thread types, hash navigation, reload | steps "mode screens/chat survives switching/hash/reload": 6 types (need, working, paused/held, waiting/snoozed, done, ORCH) | Pass |
| Chat ≥60 messages opens at bottom through history load, SSE, switching, reload; upward scroll preserved | 65 messages; steps "opens at bottom", "after reload", "switching away and back", "history load", "upward scrolling preserves" (±1 px). SSE events used were real status changes (done↔need) re-rendering the chat, not newly appended messages | Pass (SSE scope noted) |
| Screens newest answer at top | step "newest answer at top" (Result 64, scrollTop 0, after reload) | Pass |
| Follows table/pinned order; active card preserved on SSE; deterministic advance | steps "follow actual table order", "active card stays T5", "accept advances deterministically", unpin step | Pass |
| Visible report of rejected row/card actions | injected 409 and killed-server steps above | Pass for display; genuine backend 4xx not obtained |
| Genuine backend and disk | real HTTP/SSE; accepted threads verified done after a fresh server process on the same `BOARD_DATA` (`restart_check`) | Pass |
| Screenshots, full videos, assertions, revision/runtime, commands | this directory, `MANIFEST.json` | Pass |
| Owner-instance evidence from permitted read-only source/runtime evidence | ORCH-supplied, not verified here: owner board on main `2cbdad1a` containing #794 and #833; confirmed here only that both are ancestors of origin/main | Partial |
| Owner-instance visual/behavioural trial | Not run (restricted pages/routes). Per the task this criterion **remains unproven** and T896 is **not** claimed fully accepted. Retained as a finding for T896; no access is requested here | Unproven (permitted outcome) |
| No product edits, merges, deploys, receipts, resumes, messages to other threads | only `docs/verification/t943/**` changed; PRs merged by the board | Pass |

## Remaining
Nothing is outstanding for this thread. The unproven owner-instance criterion is a documented result for T896, not pending work here.
