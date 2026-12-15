# T669 expanded Decisions live verification

Application under test: `21e7fe3437dc368cabaea9b15739331a0c5e89d7`, PR #575, merged as `db53cfe4a9b8d0d4e66f6a3aa45ebb69b6a7fbe4`. This checkpoint adds evidence only. No application, owner policy, remote repository or production system was changed.

**Functional trial PASS; visual gate FAIL; original goal remains incomplete.**

Run: `python -B /tmp/t669_decisions_live.py > /tmp/t669-decisions-live.log 2>&1` (replay copy: `python -B uat-artifacts/decisions-live/trial.py.txt`). Exit 0. See `command-output.txt` and `report.json`. Chromium `/usr/bin/chromium`, real `python -I server.py` processes from the repository browser fixture, isolated BOARD_DATA/settings/policy/authority files, real disposable Git repositories with configured origins. No mocked HTTP, policy store or command classifier.

| Viewport | Authority classes | Fixed classes | HTTP mutations | Reload | New server process |
|---|---:|---:|---:|---|---|
| 1440 × 1000 | 34: all three tiers and each reset | 3 disabled | 202 | PASS | PASS |
| 390 × 844 | 34: all three tiers and each reset | 3 disabled | 202 | PASS | PASS |

Every class was checked against GET /api/policy and the actual policy file. Also exercised: all three preset preview/cancel/confirm flows, all five policy limit change/reset controls, all three notification delays, synthetic production-name add/duplicate/remove, invalid repository input, admin-merge rule add/duplicate rejection/note edit/last-permission protection/remove cancel/remove confirm/re-add, and the real redecide endpoint. Real Git-origin lookup scoped the saved rule to its repository and excluded unrelated or explicitly mismatched repositories. The actual command classifier, reading browser-saved policy, returned user/orchestrator/pass for a global-install command according to its authority. The command was classified, never executed. No remote merge was attempted or simulated.

Both browser page-error lists are empty. Server fixture log checks passed. Policy and settings digests for owner files were unchanged. Final isolated policy files and restart server stderr are included. Note: the server fixture overwrites stderr on restart; these are restart logs, not the initial server's complete request log. The report retains the browser-observed HTTP mutation statuses, including expected duplicate-rule 409 responses.

Visual review opened all 18 final trial PNGs plus the independent overflow-probe PNG and sampled both complete recordings: desktop 59.04s and mobile 48.4s, full viewport resolution, no audio. Authority tiers, groups, changed/reset markers and sticky four-tab navigation are readable. Mobile authority rows stack. Two findings prevent a clean visual gate:

1. **Mobile repository row overflow:** `390-repository-added.png`, `390-overflow-probe.png`, mobile video 43s. The real DOM probe (`python -B /tmp/t669_overflow_probe.py`) measured who-body clientWidth 332 / scrollWidth 411 and its scroll ancestor clientWidth 340 / scrollWidth 415 / scrollLeft 75. Focusing the add control shifts content left and clips labels. Source: `.who-add{display:inline-flex;gap:6px}` and `.who-add input{width:170px}` at `static/board.css:370-371`; the repository editor puts two inputs and a long add button in that row at `static/board.js:1036-1038`. Existing names-only trials did not expose this repository-row case.
2. **Error feedback visibility:** repository rejection text is asserted in `#who-foot`, but can remain below the scroll viewport while the fixed Settings footer still says “settings saved”; see repository-invalid and last-permission-protected captures. Functional rejection and disk preservation passed; no claim that error feedback was clearly visible at the action point.

The preceding all-requirements audit's four implementation gaps remain: paid caps do not guard all paid launches; required typography/theme is inconsistent; cloud review effort is not propagated; displayed defaults can differ from effective defaults. This verification does not fix them. The original task is not DONE merely because this additional functional trial passed.

Existing evidence reused: four-tab real-server desktop/mobile save/path-matcher/reviewer-routing/restart trials in the parent `uat-artifacts/manifest.json`; local non-browser suite 3256 passed, 2 skipped, 6 xfailed, 4061 subtests passed; browser suite 3 passed. These were not rerun here. Main CI remains successful: https://github.com/osnova-gmbh/board/actions/runs/49644954540 (artifact 16931427516). PR #575 is already merged. No new PR or merge request is needed for this evidence checkpoint.

Earlier harness attempts corrected a non-classified ordinary npm command, a reset selector, and Playwright's uncheck postcondition (the UI intentionally restores the sole permission). The final run has exit 0; application source was not changed to make the trial pass.
