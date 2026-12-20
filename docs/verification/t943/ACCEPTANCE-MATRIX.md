# T943 acceptance matrix: original task vs retained evidence

Scope split used throughout: **A. this thread's scope** (local behavioural acceptance on isolated servers) and **B. T896's wider acceptance gap** (things this thread could not and was not allowed to establish). Original restrictions remain in force: no shared-Board pages/routes, no restarts of it, no `state.json` of it, no product edits, no merging, no messages to other threads. Merging #1124/#1131 is excluded by the task and is not counted as unfinished work.

Evidence sets (paths under `docs/verification/t943/`):
* **E1** `artifacts/<combo>/` — main `2cbdad1a`, `acceptance.py` (REPORT.md).
* **E2** `artifacts-staging-f3f2814e/` + `artifacts-live/<combo>/` — staging `f3f2814e` / `e1c07d09` (docs only on top): chat+Screens phases, then SSE-append/keyboard/genuine-409 phases.
* **E3** `artifacts-staging-c7087122/` (Screens+chat, `acceptance.py`) and `artifacts-live-c7087122/` (`acceptance_live.py`) — staging `c7087122`, current-revision re-proof with the fixture that survives the settle watch (PR #1131). Each has `MANIFEST.json` (sizes, sha256, video seconds) and per-combination `results.json`. `<combo>` = `1440-light|1440-dark|390-light|390-dark`.
Commands: `python3 acceptance.py <1440|390> <light|dark>`, `python3 acceptance_live.py <1440|390> <light|dark>`; related suites `pytest -q tests/test_index_ui.py tests/test_screen_snap.py tests/test_screens_end.py tests/test_orch_lands_at_bottom.py tests/test_queued_message_and_card.py` → 189 passed, 7 skipped (on `2cbdad1a` and `f3f2814e`).

## A. This thread's scope

| # | Original-task requirement | Evidence (results.json step names are exact) | Result |
|---|---|---|---|
| A1 | Own branch from origin/main (`verify/local-screens-acceptance-20261216`); Windows worktree path | Branch created from origin/main in the cloud checkout; `C:/ai/...` path does not exist in the Linux cloud | Pass with deviation (path) |
| A2 | Apply verify-board-live to relevant flows | Skill read; steps 1–3 and 5 applied; merge-queue/restart-queue parts not relevant | Pass |
| A3 | Own real server, isolated `BOARD_DATA`, free port, shared Board untouched | `common.py:server()`; port≠7820; E3 runs all four combos | Pass |
| A4 | Desktop 1440 and phone 390, light and dark | All four combos in E1, E2, E3 | Pass |
| A5 | Chosen Screens/chat mode survives switches across ≥5 varied thread types, hash navigation, reload | E3 `*/results.json` steps "mode screens/chat survives switching… (click)", "…hash navigation", "…reload (on each of 3 hashes)"; 6 types need/working/paused/waiting-snoozed/done/ORCH; keyboard Enter variant in `artifacts-live-c7087122/*/results.json` ("keyboard Enter on focused row…"); screenshots `*/chat-after-switches.png`, `*/screens-after-switches.png`, `artifacts-live-c7087122/*/keyboard-switch-{chat,screens}.png` | Pass (29/29 + 13/13 per combo) |
| A6 | Chat with ≥60 messages opens at bottom through history load, SSE, switching away/back, reload | 65 messages. E3 steps "chat >=60 msgs opens at bottom", "bottom after reload", "…switching away and back", "…survives real SSE (status done->need->done)", "history load…"; live phase: new user message + real agent reply appended over SSE to a second client without reload, stays at bottom; screenshots `chat-bottom-open.png`, `chat-after-history-load.png`, `chat-bottom-final.png`, live `chat-A-after-sse-append.png` | Pass |
| A7 | Deliberate upward scrolling preserves reading position | E3 step "deliberate upward scrolling preserves reading position across real SSE updates" (±1 px); live step "A deliberately scrolled up keeps reading position while a second message arrives over SSE": measured scrollTop 2272→2272 (1440), 2291→2291 (390) in `artifacts-live/*/results.json` (E2 revision); screenshots `chat-reading-preserved.png`, live `chat-A-reading-preserved-during-append.png` | Pass |
| A8 | Screens shows newest answer at top | step "screens: newest answer at top of T1 card, reload keeps it" (Result 64, scrollTop 0); `screens-newest-top.png` | Pass |
| A9 | Screens follows actual table/pinned order | step "screens cards follow actual table order incl. pinned (ORCH,T2,T5,T4,T3,T1)" + "card order matches server table order"; `screens-table-order.png` | Pass |
| A10 | Active card preserved on SSE | step "real SSE (pin T1 via API) inserts a row before the active card: active card stays T5"; `screens-sse-active-preserved.png` | Pass |
| A11 | Actions advance deterministically | steps "accept advances deterministically T5->T4->T3 (real /api/status…)" and "unpin T2 after both accepts + delayed-advance window: active still T3" | Pass |
| A12 | Rejected row/card actions visibly reported | injected 409 (backend not reached): step "rejected row+card actions visibly reported (409 injected…)", `screens-rejected-action-injected-409.png`; killed-server real transport failure ("failed to fetch" row, "t3: not sent: no board connection" card): step "REAL backend failure…", `screens-rejected-action-backend-down.png`; **genuine backend HTTP 409** `{"error":"it's still running"}` on stale row (T5) and card (T4) reopen: live steps "ROW action (reopen)…" and "CARD action (reopen)…", `reject-row-real-backend-409.png`, `reject-card-real-backend-409.png` | Pass (genuine 4xx for row AND card on the reopen path; none reachable for accept/done — see "Real-backend rejection evidence") |
| A13 | Genuine backend and disk behaviour | real HTTP/SSE throughout; after the accepts a fresh server process on the same `BOARD_DATA` reports T5,T4 done and T3 need (`restart_check`, in the "REAL backend failure…" step) | Pass |
| A14 | Screenshots recorded and directly inspected | Viewed directly: E1 (REPORT.md list); E2/E3: 1440-dark `screens-table-order`, 390-light `screens-sse-active-preserved`, 390-dark `chat-reading-preserved`, live 390-light `chat-A-after-sse-append`, `reject-card-real-backend-409`, 1440-dark `reject-row-real-backend-409` | Pass; not every one of the 480+ PNGs was opened individually |
| A15 | Full interaction videos recorded and inspected | Recorded for every combination in E1–E3 (durations in each `MANIFEST.json`). **Inspection coverage after this round: every retained current-revision (E3) video was viewed** as 2 fps frame sequences — see table "Video inspection coverage" below; earlier-revision videos (E1, E2) were viewed in earlier rounds. Headless recording shows no pointer; videos were never played at real time | Pass with stated sampling limit |
| A16 | Behavioural assertions, exact revision/runtime, commands, results | `results.json` per combo records revision; runtime: Python 3.13, Chromium 1243, Playwright 1.63.0, Linux cloud; commands above; counts: E3 29 pass/0 fail ×4 (+1 info row) and 13/13 ×4. Of each 29, 25 are behavioural and 4 are hygiene rows (console/stderr) | Pass |
| A17 | No product edits, merges, deploys, receipts, resumes, messages to other threads | Only `docs/verification/t943/**` changed. Housekeeping note: four pip wheel files (47 MB) were committed by mistake in #1114 (accidental `pip download`); removed in this PR (they remain in git history) | Pass; note recorded |
| A18 | Newest staging after the done-check change | E3 on `c7087122` after `settle_routine:false` fixture fix; before the fix 20/29 on `c90406cf` (`artifacts-staging-c90406cf/`, PR #1124) due to the board's settle watch acting on goal-reached fixture threads | Pass on current revision; harness issue recorded |

## B. T896's wider acceptance gap (explicit limitations; not work this thread can do)
1. **T896 original task text and retained reports: unavailable.** They live in the owner's thread/board data on the PC. `git grep T896` over every remote branch tip, PR bodies and comments of #794/#833/#1063, commit messages, and GitHub search yield only the PR descriptions and tests. Requirements were reconciled against those, so any wording or criterion that exists only in the original text/reports is **unverified**.
2. **Owner-instance trial: unproven.** The shared Windows Board (`127.0.0.1:7820`/`7821`) is unreachable from the cloud (connection refused) and its pages/routes may not be driven. No running-version, navigation or scroll measurement from it exists. The statement that it runs main `2cbdad1a` (containing #794/#833) is ORCH-supplied; ancestry of those commits in `origin/main` was confirmed here, but **source ancestry does not prove owner-instance behaviour**. All evidence above is from isolated cloud test servers with seeded data.
3. Not exercised even locally: late layout changes (#794 text), batch-grouped table order, a genuine backend 4xx on accept/done, touch emulation, non-Chromium browsers, Windows.

## What remains
* **Within this thread's scope:** nothing — A1–A18 are retained and reconciled (A14/A15 carry the sampling limits above).
* **T896's wider gap (B1–B3):** open and reported for ORCH; closing it needs the original text and a permitted run on the owner's PC.

## Update (decision vblz6f5q): video inspection coverage and rejection evidence

### Video inspection coverage (revision `c7087122`; every retained current-revision video was viewed as 2 fps frame sequences, 24 videos in total)
| Videos (each of `1440-light`, `1440-dark`, `390-light`, `390-dark`) | Sheet path | Viewed |
|---|---|---|
| Screens phase `video-screens.webm` (5.4–5.8 s) | `artifacts-staging-c7087122/contact-sheets/<combo>-video-screens.png` | all four (1440-light, 390-dark in the previous round; 1440-dark, 390-light this round) |
| Chat phase `video-chat.webm` (8–18 s) | `artifacts-staging-c7087122/contact-sheets/<combo>-chat.png` (+ `-chat-detail.png`) | all four (1440-dark, 390-light previous round; 1440-light, 390-dark this round) |
| Live phase chat, two clients (`video-chat-0/1.webm`, stacked) | `artifacts-live-c7087122/contact-sheets/<combo>-live-chat-both-clients.png` | all four this round |
| Live phase reject, two clients (`video-reject-0/1.webm`, stacked) | `artifacts-live-c7087122/contact-sheets/<combo>-live-reject-both-clients.png` | all four this round |
Limits: frames were sampled (2 fps), never played at real time; headless recording shows no pointer; the stacked live sheets use small tiles (100–230 px), so message text is legible only in the retained full-size screenshots. Earlier-revision videos (E1, E2) were viewed in earlier rounds.

Observed in the live-phase sheets: A's chat stays on the same thread while B's message and the agent reply ("Agent reply to the live message.") appear without a reload, a second message arrives while A is scrolled up (A's frames keep the same older messages in view), A's done-tab view stays stale (rows still "done", `reopen` buttons present) while B's frames show "running since …", then the error line appears on A. Sheets are low resolution (tiles of 100–230 px), so text is readable only in the retained full-size screenshots.

### Real-backend rejection evidence (row and card both covered)
| Action | Setup | Result | Artifacts (c7087122 unless noted) |
|---|---|---|---|
| **Row** reopen on stale done row T5 | A closes its own SSE stream; B starts a real fake-provider run on T5 (`status=working run=running` in `/api/state`) | genuine HTTP **409** `{"error":"it's still running"}`; status line `it's still running`, in viewport, button re-enabled | `artifacts-live-c7087122/<combo>/reject-row-real-backend-409.png`; `results.json` step "ROW action (reopen) on stale T5…" (HTTP code and body in `detail`) |
| **Card** reopen on stale active card T4 | same, T4 | genuine HTTP **409** `it's still running`; status line `t4: not sent: it's still running`, card stays active, button enabled | `artifacts-live-c7087122/<combo>/reject-card-real-backend-409.png`; step "CARD action (reopen)…" |
| Row+card, real transport failure | own server killed | `failed to fetch` (row) / `t3: not sent: no board connection` (card) | `artifacts-staging-c7087122/<combo>/screens-rejected-action-backend-down.png` |
| Row+card, injected 409 | `page.route` fulfils 409 | UI display path only; backend not reached | `…/screens-rejected-action-injected-409.png` |
All four combinations passed these steps (13/13 live, 29/29 staging). Row and card errors differ in wording: the row shows the bare server message, the card prefixes the thread id and `not sent:`.

**Missing case investigated:** a genuine backend rejection of **accept/done**. Not reachable through the UI on this revision: `board/web.py::_status_result` rejects `done` only for ORCH while it runs (no done control exists for ORCH) or for an unknown thread; user-initiated done on a running thread stops it and succeeds; the only delete route refuses started threads (observed real response `409 already started; use stop instead`), so a stale view cannot be made to point at a missing thread. The accept/done rejection display is therefore evidenced by injected 409 and by the killed-server transport failure only.

### Remaining after these checks
* **Within this thread's scope:** nothing.
* **T896 wider gap (unchanged, explicit):** the original T896 task text and retained reports are not retrievable; the owner-instance trial on the real Windows Board is **unproven** (unreachable from the cloud, restricted pages/routes, source ancestry is not behavioural proof); genuine backend 4xx on accept/done is unreachable (above); late-layout-change and grouped-table cases untested.
