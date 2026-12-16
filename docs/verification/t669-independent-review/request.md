# Independent subscription-engine review request — decision xo4r2utb

## Read-only review instructions

Decision lx2fkk3v supersedes the earlier different-engine restriction: a fresh Codex/GPT reviewer is accepted for independence. Use a separate reviewer context with no implementation role; record its identity, available model information and reviewed revision. Do not impersonate a reviewer or invent a model identity.

Review application revision **a628a3b644009502b1e85f96748e29347f22a6f7** (merged PR #617). Its tree equals tested head **fe058fe7f4e266f1083e2247f9dcc43df2176b51**. Review the full original task below against actual source and behavioral evidence, independently of prior completion claims. This is a read-only quality review, not implementation authorization. Do not change application files, owner settings, production systems or remote queues. Do not retry the previously failed native-provider launch. Optional experiments must use isolated BOARD_DATA.

Required output:

1. `VERDICT: PASS | PASS WITH FINDINGS | FAIL | BLOCKED`.
2. Engine/model, exact application revision, evidence inspected and any access limits.
3. A requirement-by-requirement reconciliation covering the entire task below.
4. Findings with severity, file:line citations, exact source excerpts, observed/expected behavior and reproducible evidence. Separate genuine implementation defects from evidence limitations, hypotheses and optional improvements.
5. Explicit remaining implementation/verification work, or `None` when justified. Distinguish application code changes from prompt changes and later evidence-only commits.

Review routing availability/transport tests honestly: they control provider boundaries while real routing/tier/fallback functions execute. Real local HTTP, browser, subprocess, SQLite and restart trials are also present. The original task requires local live behavior; it does not require deployment, an owner-instance reload, or spending a real external provider subscription. Do not invent these as acceptance requirements. Conversely, do not claim a provider-service job was executed.

## Full original owner task

Implement the owner-approved **Option A Settings UX redesign** in `board` (`static/`, `board/web.py`, `board/config.py`, `board/settings` / `board/policy.py`, `tests/`).

### Aesthetic & Layout Contract (Strict)
- Preserve Dec 12 Board warm editorial light aesthetic (`#faf9f5` canvas, `#f3f1ea` surfaces, `#181a18` ink, `#2f4f3e` primary forest accent, `DM Sans`, `JetBrains Mono`, `Newsreader`). Clean, spacious, human-comprehensible layout — NO giant field of inscrutable checkboxes!
- **4 Tabs in the Settings sheet (Desktop + responsive 390px mobile):**
  1. **`Runs`**
     - Primary Engine (`codex`, `claude`, `antigravity`, `pi`) & Default Run Location (`cloud` vs `this pc`).
     - Local Concurrency Cap — display the **REAL live count** of active local runs on this PC (computed from actual running local threads, NEVER a hardcoded placeholder!).
     - Antigravity Cloud Project (`antigravity_cloud_project`, e.g. `board`).
     - **Size Routing generalized across ALL engines** (NOT "Claude size routing"!):
       * Claude: small/normal -> `Sonnet`, large/complex -> `Opus`
       * Codex: small/normal -> `Sol` (`gpt-6.1-sol`), large/complex -> `Astra` (`gpt-6.3-astra`)
       * Gemini / Antigravity: `Neon` (configurable default + optional large tier for future)
       * Pi: `DeepSeek` (configurable default for both tiers for now)
     - Board Self-Update mode (`off` | `manual — Update & Restart` | `auto with canary`) + Merge Queue mode (`direct` | `trunk` | `auto` + per-repo overrides).
  2. **`Reviews`**
     - Cross-vendor Reviewer routing supporting BOTH:
       * **`Auto`** mode: automatically picks a DIFFERENT active subscription engine from whoever authored the thread (e.g., Codex -> Claude, Claude -> Antigravity/Gemini or Codex, mixing it up across active subscriptions).
       * Editable **`from -> to`** matrix where BOTH `from` and `to` engines can be edited.
     - **Subscription-first Failover Chain** for reviews: if the chosen reviewer's subscription hits quota/unavailable (e.g., Codex -> Claude while Claude is out of quota), automatically fail over to another subscription engine (Antigravity/Gemini -> back to Codex) rather than failing hard; **Pi is strictly LAST resort** (pay-per-token, more expensive than subscriptions).
     - **Size-matched review model & effort**: match review tier to the task's coding tier (e.g., a small `Sol` task is reviewed on `Sol`-tier / `Sonnet`-tier, not forced onto `Astra`/`Opus`).
     - **Vision Critic engine preference**: clear ordered priority list (`Antigravity/Gemini` -> `Claude` -> `Codex`, with `Pi` last/disabled unless vision-capable) making it unmistakable which engine runs first and what the fallback chain is.
  3. **`Limits & Safety`**
     - **Measured Tokens, Estimated Spend & Subscription Engines** card wired to real live ledger data (`/api/usage`, `/api/stats`) — and ensure the same breakdown is consistently visible/linked on the Stats view too.
     - **Enforced Caps** (per-thread / per-day USD caps) with honest status indicators showing which engines have enforced tracking vs. subscription-only.
     - **Redesigned `Never Touch Paths` editor**: make adding and verifying paths genuinely intuitive — clear input with inline glob examples, one-click preset chips (`.env*`, `secrets/`, `*.pem`, `prod/`), live path-matcher test box ("Test a path against your rules"), and clean removable rule chips.
  4. **`Decisions`** (NEW 4th Tab!)
     - **Move `Who decides` OUT of the main top bar / overflow menu and INTO this 4th Settings tab called `Decisions`!**
     - Keep all existing `Who decides` functionality (`/api/policy`, repository rules / `admin-merge`, authority classes, event notification levels `now` / `soon` / `digest`) cleanly organized inside the `Decisions` tab.
     - Remove the standalone `Who decides` button/entry from the main interface menu (keep Review Round, Restart Board, Update Now, Stop All Agents tidy).

### Explicit Exclusions (Owner Rejected — DO NOT BUILD)
- **DO NOT** include any `Live Predicted Effects` section.
- **DO NOT** include any `Spec Acceptance Checks` section.

### Live Verification Required (NO mock-only completion!)
- Update Playwright UI gate (`tests/ui_gate.py` / browser tests) to launch a real local Board server, open Settings, navigate all 4 tabs (`Runs`, `Reviews`, `Limits & Safety`, `Decisions`), edit & save real settings (including `Never Touch Paths` live test + `Decisions` policy + reviewer routing), reload the page and assert persistence, and capture clean desktop (1440px) + mobile (390px) screenshots.
- Run pytest, ruff/lint, and Playwright UI tests locally in the VM, push branch, open PR, wait for green CI, and end with `MERGE REQUEST: osnova-gmbh/board#<pr> <40-char-sha>`.

## Application source and test entry points

Start at server.py. Review static/index.html, static/board.css, static/board.js, board/runsettings.py, board/config.py, board/runs.py, board/reviews.py, board/reviewgate.py, board/policy.py, board/continuity.py, board/usage.py, board/selfupdate.py, board/cloud.py, board/engines/pi.py, board/engines/codex_cloud.py, cloud_runner.py and codex_cloud_runner.py.

Tests: tests/test_settings_sheet.py; tests/test_signals_telemetry_review_wave5b.py; tests/test_cloud_threads.py; tests/test_codex_cloud.py; tests/browser/test_ui_e2e.py. The optional tests/ui_gate.py path is absent; the workflow runs tests/browser directly, as allowed by the original alternative wording.

Merged source: https://github.com/osnova-gmbh/board/tree/a628a3b644009502b1e85f96748e29347f22a6f7

## Evidence available for independent scrutiny

- Fresh evidence-only checkpoint **fa1b04a34b23da0d11b1a46d90ec2b5d1a57d4de**, docs/verification/t669-pkph3w7n/{README.md,report.json,manifest.json,command-output.log,verify.py.txt}. Its application under test is the exact merge revision above. Four real-server trials pass: desktop/mobile settings edit/save/reload/fresh-process persistence plus per-thread/per-day cap HTTP/SQLite/restart trials. Both rejected sections are absent at 14 live DOM checkpoints (28 assertions); browser errors are empty. Current local screenshots, videos, isolated databases and logs are under /tmp/t669-pkph3w7n/ if reviewing in this VM. The evidence report contains artifact hashes.
- Fresh evidence URL: https://github.com/osnova-gmbh/board/tree/fa1b04a34b23da0d11b1a46d90ec2b5d1a57d4de/docs/verification/t669-pkph3w7n
- Main push run **49692151241**, exact head a628a3b644009502b1e85f96748e29347f22a6f7: completed success. Includes Windows, Ubuntu, lint, Pydantic compatibility and real-server browser gate.
- Tested head fe058fe7f4e266f1083e2247f9dcc43df2176b51: run **49691586693** succeeded; **board-uat artifact 16951061283** contains desktop/mobile browser evidence.
- Historical expanded Decisions evidence at commit **33f0377a9a39ca361c850b1d4bbdd15b3dbe8747**, uat-artifacts/decisions-live/README.md and report.json. It exercised all 34 editable authority classes at all tiers/resets, three fixed classes, all notification delays and repository/admin-merge controls, with real Git-origin scoping, HTTP and policy files at both widths. Its original visual FAIL findings were mobile overflow and hidden validation feedback; do not treat them as resolved without inspecting the subsequent fixes/evidence.
- Follow-up defect evidence at that same historical commit, uat-artifacts/settings-fixes/README.md. Subsequent code fixes address overflow, hidden feedback, cap admission/accounting, fonts/theme, cloud reviewer effort and effective defaults. Later fresh tests cover repository geometry, visible errors, SQLite caps and persistence on the merged revision.
- Retained local complete run before the last cloud-turn integration: 3,784 passed, 2 skipped, 6 xfailed, 4,714 subtests; 17 browser tests passed. After final cloud-turn integration: 110 focused tests/25 subtests plus five Settings/cloud-abandonment browser trials passed. In this VM logs are /tmp/t669-stats-final-full.log, /tmp/t669-stats-final-browser.log, /tmp/t669-cloudturn-integration.log and /tmp/t669-cloudturn-browser.log.

## Current dispatch status

A fresh, read-only Codex reviewer was dispatched for decision lx2fkk3v as /root/independent_settings_review, with no inherited conversation or implementation role. The prior availability diagnostics are historical: only Codex is available locally, and the user now explicitly accepts this GPT route. The completed independent verdict is PASS; see verdict.md and assessment.md. No implementation or required verification work was identified.
