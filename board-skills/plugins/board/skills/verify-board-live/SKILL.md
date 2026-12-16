---
name: verify-board-live
description: Verify a real running Board end to end using Playwright desktop/mobile screenshots, full interaction video, vision critique, live API, restart and queue checks. Use when running live end-to-end UAT, Playwright visual checks, or restart and merge-queue verification on Board.
---

# Live verification

Run independently or from [recover-board](../recover-board/SKILL.md). Obtain or
reconstruct the finding/acceptance ledger and intended regression baseline.
Record the exact running revision, URL, effective settings, dependencies and
rollback anchors. Start at `server.py`; inspect `tests/browser/test_ui_e2e.py`
for the supported server fixture and recording conventions. Use isolated
`BOARD_DATA` and a free non-system port for destructive/restart checks. Do not
restart a shared owner's instance without authorization.

1. Run a real Board server with its actual backend and disk persistence. Exercise
   real HTTP APIs and applicable cloud runner integrations. Test doubles can
   isolate unit cases but cannot substitute for live acceptance evidence.
2. Use Playwright at **1440px desktop and 390px phone**. Record **video of the full
   interaction sequence** for both contexts (enable recording before navigation,
   close contexts to finalize). Capture screenshots of each relevant view/modal,
   intermediate state and completed action. Exercise navigation, thread lifecycle,
   settings persistence, permission handling and every affected flow supported
   by the current revision, including loading/error/empty states where applicable.
3. Perform mandatory direct vision inspection: open and visually inspect every
   relevant screenshot PNG (via your vision/image-reading capability) and review
   the recorded interactions yourself—never rely solely on DOM assertions or
   subagent text summaries. Check clipping, hierarchy, density, composer/button
   spacing, contrast, focus, bottom-anchoring and mobile usability against Board's
   warm editorial light design and approved sketches. Record concrete image/time
   references and findings. If visual inspection cannot be performed directly,
   mark the visual gate blocked rather than claiming pass.
4. Check real API responses against browser state and disk. Change isolated state,
   restart the actual process, then verify settings/thread continuity and absence
   of duplicate execution. Exercise the real dispatch/merge queue's success and
   failure/retry behavior with authorized disposable work. Verify observed queue
   transitions and resulting PR/commit state; do not fake a merge or mutate a
   production queue merely to get a green result. Missing safe access blocks that
   criterion and must be reported.
5. Run required repository checks and the regression checklist from the audit/
   plan. Compare before/after observable results, browser console, server logs
   and network failures. Reproduce and fix any regression through the recovery
   loop; repeat affected live flows after fixes.

Publish a manifest of revision, commands/results, test authenticity, screenshot
paths/viewports, video paths, visual critique and API/restart/queue evidence.
Mark each criterion pass/fail/blocked. Claim **zero observed regressions** only
when all required criteria passed on the recorded revision; never promise zero
regressions for untested behavior. Route failures to
[audit-board](../audit-board/SKILL.md) and
[plan-board-recovery](../plan-board-recovery/SKILL.md). A standalone UAT request
ends with this evidence report, without automatically starting implementation.
