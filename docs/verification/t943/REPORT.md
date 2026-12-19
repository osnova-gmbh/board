# T943 – local Screens / chat acceptance (T896 behavioural portion)

Revision under test: `2cbdad1a1993d221eefa448910cdc21f96eee451` (origin/main; contains #794 `2f39bea8` and #833 `7631e349`, both ancestors).
Runtime: `python3 -I server.py` (Python 3.13), real isolated `BOARD_DATA` (temp dir per run), free port (never 7820/7821), `BOARD_SELF_UPDATE=0`, Chromium 1243 via Playwright 1.63.0 (headless, Linux cloud container). Driver: `acceptance.py` (+ `common.py`); no product code edited, no mocks of the backend.
Commands: `cd docs/verification/t943 && python3 acceptance.py <1440|390> <light|dark>` for the four combinations. Each run executes two phases (chat, screens), each with its own server, 1 video, screenshots, `results.json`.

## Result: 4/4 combinations pass (29 behavioural checks each; the 30th row is an informational text capture)

| Criterion | 1440 light | 1440 dark | 390 light | 390 dark |
|---|---|---|---|---|
| Screens/chat mode survives clicks across 6 thread types (need, working, paused/held, waiting/snoozed, done, ORCH) | pass | pass | pass | pass |
| …survives hash navigation and reload | pass | pass | pass | pass |
| Chat with 65 msgs opens at bottom; after reload; switch away/back (click + hash) | pass | pass | pass | pass |
| …stays at bottom through real SSE (status done→need→done) | pass | pass | pass | pass |
| History load (scroll to top → `/api/history?before=`) keeps reading place | pass | pass | pass | pass |
| Deliberate upward scroll keeps position across real SSE updates (±1px) | pass | pass | pass | pass |
| Screens card shows newest answer at top (scrollTop 0), incl. after reload | pass | pass | pass | pass |
| Cards follow actual table/pinned order (ORCH,T2,T5,T4,T3,T1) | pass | pass | pass | pass |
| Active card preserved when real SSE (pin via API) inserts a row before it | pass | pass | pass | pass |
| accept advances deterministically T5→T4→T3; real `/api/status`; persisted across restart of the process on the same BOARD_DATA | pass | pass | pass | pass |
| Rejected actions visibly reported, row + card, card stays active, button re-enabled: injected HTTP 409 (backend not reached) | pass | pass | pass | pass |
| Same with a REAL backend failure (own server process killed): message "t3: not sent: no board connection", in viewport, T3 not closed | pass | pass | pass | pass |
| Browser console clean (deliberate 409 / refused-connection resource errors excluded); server stderr free of Traceback | pass | pass | pass | pass |

Artifacts (`artifacts/<width>-<theme>/`): screenshots (`chat-bottom-open`, `chat-after-history-load`, `chat-reading-preserved`, `chat-bottom-final`, `screens-newest-top`, `screens-table-order`, `screens-sse-active-preserved`, `screens-rejected-action-injected-409`, `screens-rejected-action-backend-down`, …), `video-chat.webm`, `video-screens.webm`, `results.json`.

## Direct visual inspection (images opened and viewed)
1440-light `chat-reading-preserved.png`, `screens-sse-active-preserved.png`; 1440-dark `screens-newest-top.png`; 390-light `chat-bottom-open.png`, `screens-rejected-action-injected-409.png`; 390-dark `screens-rejected-action-backend-down.png`. Findings: newest answer ("Result 64") at top of card with "earlier messages (40)" folded; error line is red/orange text directly under the thread header, visible on phone without scrolling; active row highlighted and matches card; chat ends on the final answer plus done notice with composer clear. Observations (not T896 regressions): at 390 the tab strip is cramped ("wait…" clipped beside the theme/settings buttons) in chat view; "unknown sender / answered invalid date" labels come from the fixture messages lacking timestamps/sender. Videos were recorded for every context but not frame-reviewed beyond the screenshots above; the visual gate rests on the screenshots.

## Limits – what is NOT proved
* Real rejection by the backend itself (HTTP 409 from `/api/status`) was not reachable through the UI without injection: user-initiated "done" always dismisses pending delivery, and startup normalises waiting/done states. The 409 case is therefore proved only with an intercepted response (same technique as the repo's own browser test) plus a genuine transport failure (killed server). Both go through the same `status(err.message,true)` path.
* No mobile device emulation (touch/is_mobile); 390px is a plain viewport. Chromium only. Linux only (no Windows verification).
* **Owner instance: revision evidence supplied by ORCH; visual check not run.** The owner's shared Board runs on the user's PC; this cloud container has no listener on 7820/7821 and no access to it, and restricted pages/routes were not called. ORCH reported (not independently checked here) that the running owner board is on main `2cbdad1a` (restarted about 22:03) and that its git log contains #794 (`2f39bea8`) and #833 (`7631e349`); that is the same revision tested in the isolated local server above. In this thread I confirmed only that both commits are ancestors of origin/main `2cbdad1a` (follow-up test-only PR #1063 merged into staging). The visual Screens and chat check on the owner's own page was **not run** (the owner's pages may not be driven by agents), so T896 is **not** claimed as visually accepted on the owner instance.
* Existing suites run on this revision: `tests/test_index_ui.py test_screen_snap.py test_screens_end.py test_orch_lands_at_bottom.py test_queued_message_and_card.py` → 189 passed, 7 skipped.

## Status of this evidence
Verification only: no product code was changed. This evidence shipped as PR #1086 into `staging` (merged by the board, not by this thread; merge commit `22d87bf1`). The owner-instance revision evidence above is ORCH-supplied and unverified here; the visual check on the owner page remains not run. ORCH reconciles this with T896.
