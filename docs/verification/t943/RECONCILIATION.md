> Decision b5yo4uje: the earlier sections are historical run snapshots. [LIMITATIONS-AUDIT.md](LIMITATIONS-AUDIT.md) maps every documented limitation to the supplied original task and retained sources. Late-layout/grouped-order cases are now verified by E4; “genuine backend 4xx not obtained” was already superseded by the live reopen evidence. The owner-instance trial is an explicitly permitted unproven outcome, not unfinished T943 work.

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

---
# Addendum: original-requirement sources and additional live checks (`acceptance_live.py`, `artifacts-live/`)

## Where the T896 requirements could and could not be read
* **Not accessible:** the original T896 task message and its retained reports live in the owner's thread/board data on the PC. They are not in the repository (`grep -r T896` finds only this directory), not on any branch, and not in PR comments (#794 and #833 carry only `/trunk merge`). No permitted read-only source for them exists in the cloud, so they could not be read and **this reconciliation is against the PR bodies, not the original text**.
* **Read (permitted, `gh api repos/osnova-gmbh/board/pulls/{794,833,1063}`):** the bodies state the requirement as implemented/tested:
  * #794: keep the chosen view and reload target; explicitly opened snoozed threads use the existing answer card; returning to a card resets its scroll; chat follows the bottom through first-page history, live updates and late layout changes; scrolling up pauses following and reveals older messages without losing the reading position; six thread types and a 65-message thread with reload, SSE and cursor paging; post-merge verification on the owner's Board "remains pending".
  * #833: Screens uses the filtered and grouped table order; keeps the selected card through SSE reorders; advances by following thread IDs after successful actions; no delayed smooth-scroll; errors on the existing status line and brought into view on phones; a scoped HTTP 409 covers row and card failures.
  * #1063: thread switches by keyboard (Enter on a focused row) and `#T###` hash links keep the chosen view, across six thread kinds.

| PR-body requirement | Evidence | Status |
|---|---|---|
| Chosen view kept across switches/reload (6 kinds) | `artifacts-staging-f3f2814e` steps (click, hash, reload) | Pass |
| Keyboard Enter and hash switching keep the view (#1063) | click+hash earlier; **new:** `keyboard Enter on focused row … screens/chat` steps in `artifacts-live` | Pass |
| Snoozed thread opens the existing answer card; returning to a card resets scroll | T508 (snoozed) in Screens switching; `screens-card-scrolled` then reopen → scrollTop 0 | Pass |
| Chat opens at bottom through history load, reload, switching | earlier run | Pass |
| **Live updates: newly appended messages** | **new:** client B sends through the real UI; client A (open at bottom) shows B's message and the real agent reply (fake provider process) without reload and stays at bottom; with A scrolled up, a second message arrives and A's scrollTop is unchanged (2272→2272 at 1440, 2291→2291 at 390) while the message is present in its DOM | Pass |
| Late layout changes | not separately exercised | Not tested |
| Screens follows table order incl. pinned; active card kept through SSE reorder; deterministic advance | earlier run | Pass |
| Table order for *grouped* (batch) mode and filtered tabs | pinned order and need/done filters exercised; batch grouping toggle not exercised | Partly tested |
| Error shown on status line, in view on phones, row and card | injected 409 and killed server (earlier run); **new, genuine:** below | Pass |

## Genuine backend-rejected row and card actions (new)
Method (no response is faked): client A loads the Done tab in Screens mode and closes its own SSE stream (`EventSource.close()`), so its view goes stale. Client B (second real browser page) sends a message through the UI to done threads T5 and T4; the real server starts the fake provider (`KEEP_RUNNING`), giving `status=working run=running` (verified through `/api/state`). A, still showing both as done, clicks:
* the **row** "reopen" on T5 → the real `/api/status` returns **HTTP 409 `{"error":"it's still running"}`**; status line shows `it's still running`, in viewport, button re-enabled;
* the **card** dock "reopen" on active T4 → real **HTTP 409** `it's still running`; status line `t4: not sent: it's still running`, card stays active, button enabled.
The server state is unchanged afterwards (both still running). All four viewport/theme combinations: 13/13 steps pass (`artifacts-live/<combo>/results.json`; the 13 include stderr-free rows). This supersedes the "genuine backend 4xx not obtained" limitation for the row/card reopen path. Still not exercised by this method: a genuine 4xx on the *accept/done* action.
Note: the `codex` engine on odd-numbered seeded threads cannot start in the cloud (no login), so the live-message run pins the seeded threads to the `claude` engine with a fake provider; an earlier attempt without that failed at the engine, not in the page. One earlier run had the agent reply arrive after the 15 s wait; the timeout was raised to 40 s and later runs passed 5/5.

## Video inspection (continuous)
Both clients' recordings per phase and combination are retained (`video-chat-{0,1}.webm`, `video-reject-{0,1}.webm`; file index is arbitrary). They were reviewed as 1.8–2 fps frame sequences (contact sheets in `artifacts-live/contact-sheets/`), not played back at real time: sheets of 1440-light chat/reject, 390-dark reject and the other combinations show A's chat growing while B sends, A's view staying put, B's "running since" state, A's stale done view and the error line `it's still running` appearing after each click. Headless recordings show no pointer.

## Runtime and what remains
Revision of the run: `e1c07d09` (staging `f3f2814e` plus docs only), Python 3.13, Chromium 1243, Playwright 1.63.0, Linux cloud container, isolated `BOARD_DATA`, ports ≠ 7820/7821, shared Board untouched, no restricted routes called.
Not available / not done: the original T896 task text and retained reports (inaccessible); the owner-instance visual/behavioural trial (unproven, finding for T896); late-layout-change and grouped-table-order cases; genuine 4xx on accept/done.

---
# Addendum 2: re-run on newer staging `c90406cf` (2026-12-20)
Commands: worktree of `origin/staging` (`c90406cf`), `python3 acceptance.py 390 dark` and `python3 acceptance_live.py 390 dark`; result files `artifacts-staging-c90406cf/acceptance-390-dark-results.json` (and the live phase output below). The shared Board on 7820/7821 is still unreachable from the cloud (connection refused); no owner-instance evidence was added.
* `acceptance_live.py` (appended-message SSE, keyboard switching, genuine 409s): **13/13 pass** on `c90406cf`.
* `acceptance.py`: chat phase passes; the **Screens phase fails 9 checks (20/29)** because its fixture no longer survives startup on this revision. Cause found: newer staging code (`board/decisions.py` guarded auto-accept / done-check, `auto_accept_guard_violation` → "report does not prove live execution or verification") re-evaluates the fixture's "complete" threads within ~1 s of startup: with a plain "Verified" report they are sent back to verify (tab `waiting`, `complete` cleared, run fails with "no working folder"); with a report containing a test result they are auto-accepted to `done`. The repository's own `test_screens_table_order_actions_and_errors` still passes (2 passed) on `c90406cf`, because it asserts before that reaction happens; my recording context renders slower and sees the changed state.
* This is a fixture/harness incompatibility with intentionally new product behaviour, not evidence of a T896 regression, but it means the Screens-order/advance/accept checks are **not re-proven on `c90406cf`**; they remain proven on `2cbdad1a` and `f3f2814e` (artifacts above). Re-proving needs a fixture that keeps goal-reached threads in "needs you" under the new done-check (not found within this pass: adding a `needs` question, a hold, a working folder or a verification line each changed the outcome differently).
# Addendum 3: Screens checks re-proven on current staging `c7087122` with a fixture that survives the done-check

## Fixture change (acceptance harness only, no product code)
Cause recorded in Addendum 2: `board/settle.py` (routine "needs you" endings are settled by the decision engine) acts on the fixture's goal-reached threads about a second after startup; without verification proof it sends them back ("sent back to verify"), with proof it closes them ("accepted as done: tests green"). Tried and rejected: adding `needs`, `cwd`+`engine`, `answeredAt`, `lastDecision`, or a test line to the reports (each only changed which way the board settled them). Fix used: the isolated test server's own `settings.json` sets `"settle_routine": false` (documented user setting read by `settle.enabled()`), for the Screens phase of `acceptance.py` and for the post-accept restart check (`common.server(..., settings=...)`, `SETTINGS` in `acceptance.py`). Nothing else in the fixture changed; the shared Board is not involved.

## Commands and results (current revision `c7087122`, isolated server per phase, Linux cloud, Chromium 1243, Playwright 1.63.0)
* `cd docs/verification/t943 && T943_OUT=<dir> python3 acceptance.py <1440|390> <light|dark>` → 1440-light, 1440-dark, 390-light, 390-dark: each **29 pass, 0 fail** (+1 informational row). Retained in `artifacts-staging-c7087122/` (12 PNG, 2 videos, `results.json` per combination, `MANIFEST.json`, `contact-sheets/`).
* `T943_LIVE_OUT=<dir> python3 acceptance_live.py <w> <theme>` → all four **13/13 pass**. Retained in `artifacts-live-c7087122/` (10 PNG, 4 videos — two clients per phase — and `results.json` per combination, `MANIFEST.json`).
* Covered by the passing steps: Screens cards follow the real table/pinned order (ORCH,T2,T5,T4,T3,T1); active card preserved when a real SSE event (pin via API) inserts a row; deterministic advance T5→T4→T3 through real `/api/status` calls; unpin after both accepts keeps T3 active past the old delayed-advance window; rejected row+card actions visibly reported — injected 409 (backend not reached), killed-server (real transport failure: `failed to fetch` on the row button, `t3: not sent: no board connection` on the card accept) and, in the live phase, genuine backend HTTP 409 `it's still running`.
* **Disk/backend:** every accept goes through the real `/api/status`; after the run the server process is killed and a fresh process on the same `BOARD_DATA` is started; `/api/state` then shows T5 and T4 `done`, T3 `need` (step "REAL backend failure … restart_check"; board state lives in `board.db`).
* **Inspection:** screenshots opened and viewed: 1440-dark `screens-table-order` (active row T2, order ORCH,T2,T5,T4,T3,T1, `accept (5)`), 390-light `screens-sse-active-preserved` (card T5 with accept dock). Videos: the four Screens-phase videos (5.4–5.8 s) were viewed as 2 fps contact sheets (all frames, 12–16 per video; e.g. 1440-light and 390-dark sheets: card advancing T5→T3, then the error line `t3: not sent: pending review`, `failed to fetch`, `t3: not sent: no board connection`); the chat-phase and live-phase videos were reviewed the same way in earlier rounds and are retained, not re-viewed in full this round. Headless video shows no pointer; videos are played as sampled frames, not at real time.

## Requirement sources: what could and could not be retrieved
Retrieved (permitted, read-only): PR bodies of #794, #833, #1063; their comments (only `/trunk merge`); commit messages (`2f39bea8`, `7631e349`, branch `t896-*`); tests `tests/browser/test_ui_e2e.py::test_thread_view_and_latest_message`, `::test_screens_table_order_actions_and_errors`; `gh search` for T896.
**Not retrievable:** the original T896 task message and its retained reports (they live in the owner's thread/board data on the PC; `git grep T896` over every remote branch tip finds only this directory and an unrelated screenshot filename). The reconciliation therefore rests on the PR descriptions, not on the original wording; any requirement present only in the original text or reports is unverified here.

## Owner instance (restrictions unchanged)
Not run: the shared Board on 7820/7821 is unreachable from the cloud (connection refused) and its pages/routes may not be called. Running-revision statement (main `2cbdad1a` containing #794/#833) is ORCH-supplied and unverified here. **The owner-instance trial remains unproven.** The evidence above is from isolated cloud test servers with seeded data and is not evidence about the owner's instance.

---
# Addendum 4: each limitation reconciled to the supplied original task

The full audit is [LIMITATIONS-AUDIT.md](LIMITATIONS-AUDIT.md); exact supplied T943 wording and the cloud PC-path restriction are in [ORIGINAL-TASK.md](ORIGINAL-TASK.md), with read-only snapshots of PR #794 and #833. The unknown historical T896 task/report files remain inaccessible: that source-reading deviation is disclosed, and no unknown requirements are inferred or claimed accepted.

The two missing local cases from the source PR descriptions—late layout and grouped/filtered order—now pass at **1440/390 × light/dark**, revision `a3f5b614540abe144ab1450cb509d890bfab85a5`, product baseline `1da43b13`, Python 3.11.18, Chromium 156.0.8078.79, Playwright 1.66.1. Command: `BOARD_CHROMIUM=/usr/bin/chromium BOARD_UAT_OUT="$PWD/docs/verification/t943/artifacts-layout-groups-a3f5b614" uv run --no-sync pytest -xq docs/verification/t943/layout_and_groups.py --basetemp=uat-artifacts/layout-groups-runtime -s` → **4 passed in 71.37 s**; 12 recorded passing rows per combo (6 behavior, 2 order observations, 4 hygiene). [Results/media/hashes](artifacts-layout-groups-a3f5b614/MANIFEST.json). Full numeric reading-anchor measurements, actual grouped pre-action orders, screenshot inventory and video time references are in the audit. All 32 new screenshots were individually opened; all 8 complete recordings were viewed as 2 fps timestamped frame sequences, with that sampling limit retained. No product/shared-Board changes, restricted owner calls, merges, synthetic receipts or inter-thread messages.

Other limitations are classified, not left as a blanket outstanding list: real row/card reopen 409s already satisfy rejected-action behavior, while extra accept/done 4xx, touch emulation, other browsers and Windows execution are not explicit T943 gates. The Windows worktree-path deviation follows the cloud continuation instruction. Earlier fixture and status-only SSE gaps were superseded by E3.

**LEFT within required local T943 scope: nothing.** Historical T896 source access remains unavailable. **Owner-instance trial: unproven (the explicitly permitted T896 acceptance gap).** The original says “If the owner-instance trial remains inaccessible under those restrictions, say that criterion remains unproven; do not claim T896 fully accepted.” The permitted source evidence proves repository ancestry only; the owner-running revision is ORCH-supplied and owner behavior was not measured. That is a documented outcome, not an instruction to break the restrictions or obtain PC browser evidence. **GOAL REACHED: yes for T943 local scope; T896 is not claimed fully accepted.**

---
# Addendum 5: historical-source recovery (decision y7yupjdh)

See [HISTORICAL-SOURCES.md](HISTORICAL-SOURCES.md) and its machine-readable command/output archive. All 727 advertised repository heads / 714 distinct tips and reachable history were searched read-only. The T896 primary task, Screens addition and own reports were not recovered. Secondary PRs #794/#833/#1063, exact original test spans at 2f39bea8/7631e349/c106082f, and retained T943 report versions were recovered and compared individually with A5–A16 and E3/E4. No additional missing local acceptance check was identified; no completed live test was repeated for this source-only audit.

The requested conditional outcome is therefore an exact documented source-access limit: the missing artifact is a provenance-bearing read-only export of the original T896 user task, later Screens-order/error request and T896 reports (not another PR summary). Unknown source-only requirements cannot be assessed or claimed accepted. This source limitation is distinct from the expressly permitted **unproven T896 owner-instance acceptance criterion**. No owner routes, state, processes or permissions were accessed or changed; no owner trial is left as pending T943 work. The supplied-scope local acceptance is complete; T896 is not claimed fully accepted.
