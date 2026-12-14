# Board Recovery Plan of Action (v2 — Ready for Cloud Execution)

> [!IMPORTANT]
> **Mandatory Rule Across Every Stage (Waves 1–7):**
> Every cloud agent working on any wave **MUST run the relevant `unittest` suite locally inside its cloud VM** (`python -I tests/test_<name>.py`, plus the full non-live `test_*.py` suite at wave completion) **and verify 100% green BEFORE pushing to GitHub CI**. Do not use GitHub CI as the first test runner.

---

## 1. Branch Topology (Zero Data Loss)

| Branch / Tag | Base | Purpose |
|---|---|---|
| **`archive/dec14-before-rollback`** (+ tag `pre-rollback-20261214`) | `688c978` (current `main`) | Complete untouched archive of all 178 PRs (including `#516`, `#457`, UI churn, `reader.py`, `remote.py`). Nothing is lost. |
| **`codex/cloud-codex-antigravity`** | `aef72d0` (`f1749c7`, clean) | Pushed to `origin` untouched as the source for Wave 2. |
| **`recovery/clean-main`** *(target new `main`)* | **`60403d5`** (Dec 13 20:50, PR `#328`) | Clean flat-layout recovery branch built up in exact validated waves below (NO `#516` 66-module split, NO `#457` `archive-messages`, NO 24h expiry clocks, NO unwanted UI chrome). Carries this plan at `docs/recovery-plan-20261214.md` and the Dec 11 audit at `docs/experiments/dec11-experiments-audit.md`. |
| **`feature/stats`** *(next step after recovery)* | `recovery/clean-main` | Isolates the 10 Stats/Token PRs (`#308`, `#335`, `#375`, `#397`, `#421`, `#441`, `#442`, `#446`, `#464`, `#465`) for adaptation to the clean UI & trimmed copy. |
| **`feature/restart-survival`** *(later validation)* | `recovery/clean-main` | Isolates the 10 restart-survival PRs (`#323`, `#338`, `#339`, `#355`, `#372`, `#373`, `#400`, `#420`, `#423`, `#447`, minus `#upd-now`/`#upd-hold` buttons) for dedicated verification. |

---

## 2. Exact Wave-by-Wave Merge & Cherry-Pick Order (`recovery/clean-main`)

### Wave 0 — Snapshot, Docs Seed & Push (Executed Locally)
1. Create `archive/dec14-before-rollback` + tag `pre-rollback-20261214` at `688c978`.
2. Create `recovery/clean-main` at `60403d5` and commit `docs/recovery-plan-20261214.md` + `docs/experiments/dec11-experiments-audit.md`.
3. Push `archive/dec14-before-rollback`, `pre-rollback-20261214`, `codex/cloud-codex-antigravity`, and `recovery/clean-main` to `origin` (`osnova-gmbh/board`).

---

### Wave 1 — Engine Drivers, Windows Codex Stability & Dynamic Failover (Cloud VM)
*Why first:* `codex/cloud-codex-antigravity` depends directly on the engine driver interface (`board/engines/*`). Flat `board/` layout is preserved (NO `#516`).

**1A. Engine interface (exact dependency order):**
1. `#315` (`a01b989`) — `feat/engine-antigravity`
2. `#346` (`1c114fc`) — `feat/engine-gate`
3. `#353` (`9c5e003`) — `feat/engine-claude`
4. `#392` (`e85ebf4`) — `feat/engine-events` *(verify `doing` does not hide readable summaries)*
5. `#395` (`2def42c`) — `feat/engine-codex`
6. `#417` (`26ce4eb`) — `feat/engine-oneshot`
7. `#440` (`2224fa7`) — `feat/engine-limits`
8. `#454` (`93eb26a`) — `feat/engine-readers`
9. `#467` (`4cbf57c`) — `feat/engine-callers`
10. `#470` (`30cb798`) — `feat/engine-cloud`

**1B. Windows Codex fixes (exact order):**
11. `#313` (`dc9750e`) — `fix/engine-proof`
12. `#410` (`60cb836`) — `feat/codex-app-cli-model-map`
13. `#419` (`1e0b78c`) — `fix/codex-newest-cli`
14. `#429` (`88e5adf`) — `fix/codex-mapped-no-catalog-reject`
15. `#444` (`021205f`) — `feat/codex-approvals`
16. `#490` (`2ea6580`) — `fix/codex-helper-integrity`
17. `#519` (`d8423a5`) — `fix/codex-stdin-and-chat-titles`
18. `#520` (`70dbb97`) — `codex/fix-windows-codex-helper` *(adapted onto flat `board/agents.py` + `board/engines/codex_paths.py`)*
19. `#522` (`688c978`) — `codex/command-approval-failover-20261214` *(adapted onto flat `board/` paths; omit its `static/` chunk or adapt cleanly to `60403d5`)*

**1C. Mandatory Wave 1 patches:**
- **Dynamic engine failover (zero Claude hardcoding):**
  - `board/intake.py`: stop hardcoding `agents.claude_args(...)`; route `ORCH` intake dynamically through `ORCH`'s active available engine (or skip parallel intake when `ORCH`'s engine cannot fork so user messages flow cleanly into `ORCH` instead of stalling on `you · waiting`).
  - `board/summaries.py`: stop hardcoding `engines.get(engines.CLAUDE)` (`claude-haiku-5-5`); fall back dynamically across available engines (Codex / Pi / Antigravity / Claude) and ensure UI displays raw answer text whenever a summary fails or is pending.
- **Local concurrency cap = 16 (DROP `#331`):**
  - Set default `local_runs_max = 16` (never `0` unlimited), and audit `codex_runner.py` cleanup so `codex-windows-sandbox-setup.exe` child processes cannot accumulate.
- **VM-Local Test Gate (REQUIRED before push):** Run `test_engine_table.py`, `test_engine_gate.py`, `test_engine_events.py`, `test_codex_gate.py`, `test_codex_by_size.py`, `test_step_failover.py`, `test_continuity.py`, plus new regression tests for dynamic `intake.py` & `summaries.py` failover when Claude is out of quota.

---

### Wave 2 — Cloud Codex & Antigravity Integration (Cloud VM)
Cherry-pick directly from `origin/codex/cloud-codex-antigravity` onto Wave 1:
1. `69a2e34` — `feat(cloud): route eligible Codex chats through ChatGPT subscription`
2. `f1749c7` — `feat(cloud): add Antigravity subscription sessions and isolate native Codex client`
- Adapt the ~17 lines of `static/` diff cleanly onto `60403d5`'s `static/index.html` & `static/board.js` (cloud engine selector only).
- **VM-Local Test Gate (REQUIRED before push):** Run `test_codex_cloud.py`, `test_antigravity_cloud.py`, `test_codex_cloud_build.py`, `test_cloud_transport_encoding.py`, `test_cloud_default.py`, `test_cloud_threads.py`, `test_engine_table.py`.

---

### Wave 3 — Security (`never_touch`, Fencing) & Pre-Merge Hook Audit (Cloud VM)
**3A. Approved security foundations (apply in order):**
1. `never_touch` (all 5 PRs form 1 feature + 4 Windows/symlink bugfixes): `#356` → `#368` → `#381` → `#403` → `#443`.
2. Prompt-injection fencing: `#360` → `#362`.
- **VM-Local Test Gate:** Run `test_never_touch.py`, `test_fence.py`, `test_policy.py`, `test_security.py`.

**3B. Mandatory Audit Gate BEFORE Merging the 18 Hook / Permission PRs:**
A dedicated cloud audit worker inspects all 18 PRs for **execution latency, false-positive blocks, and unwanted side effects** and produces a pass/fail table before any are cherry-picked:
- High-priority fixes: `#451` (fixes 286 `ghcalls.py` `ImportError` crashes), `#448` (stops merge check from locking board), `#312` & `#352` (hook failure asks instead of silently passing), `#330` (repo rules need user's words), `#430` + `#518` (shell payload rights), `#481` (permission check survives restart).
- Latency/side-effect scrutiny: `#414` (file-tool hooks & unread network commands), `#357`, `#287`, `#298`, `#311`, `#327`, `#340`, `#349`, `#361`, `#363`, `#378`, `#385`, `#471`.
- **VM-Local Test Gate (REQUIRED before push):** Run `test_policy_hook.py`, `test_hook_runtime_imports.py`, `test_hook_on_failure.py`, `test_hook_allows_go_aheads.py`, `test_merge_question_lock.py`, `test_rights_shell_wrappers.py`, `test_repo_rules.py`, `test_caller_check.py`.

---

### Wave 4 — Orchestrator Reliability, ChatGPT Relay, Review Failover, Follow-Ups & Cleanup (Cloud VM)
**4A. Approved backend PRs (in order):**
1. **Signed ChatGPT / Assistant User Relay:** `#325` (backend `board/relay.py` + minimal UI hook) → `#365`.
2. **Thread & Queue Reliability:**
   - `#341` (`fix/one-run-per-thread` — prevents duplicate simultaneous processes for the same thread ID; multi-agent orchestration across threads remains unrestricted)
   - `#342` (`fix/save-when-state-is-held` — backend lock-safe save; omit noisy UI chrome)
   - `#354` → `#401` (wait on CI instead of polling + continue streak limit 10)
   - `#359` (continuity determinism)
   - `#374` (cap every rest)
   - `#380` (H3 deterministic streak)
   - `#382` → `#396` (cloud PR merge via PC)
   - `#408` (never re-run thread waiting on user question)
   - `#450` (re-decide finished answers whose decision never ran)
   - `#305` (intake fork locked-copy retry, keeping Wave 1 dynamic non-Claude fallback)
3. **Review Engine Failover (Approved):**
   - **`#324`** (`b2ac613`, `fix/review-engine-fallback` — independent reviews fail over to Codex/Pi when Claude hits its limit and don't burn the review cap).
   - *(Also include small polish fix in `board/reviews.py` so review titles include parent thread title & repo instead of bare `"quality review of T114"`.)*
4. **Research Follow-Up Digests:** `#314` (backend `board/followups.py`) → `#351` → `#369` (verify zero regressions).
5. **Windows Self-Cleanup (Category 10):** `#344` (backend `board/cleanup.py`) → `#388` → `#416` → `#455` → `#456`.

**4B. Audit-Gated Before Merging in Wave 4:**
- `#319` (`told.py`): audit whether anything in Waves 1–4 needs it; skip if unneeded.
- `#321`, `#333`, `#376`, `#449`, `#468` (`clearcheck.py` + approval-button synonym matching): audit for false bounces and latency before merging.
- `#318` / `#336` / `#337`: skip (`#318` deleted an obsolete `held` flag, `#337` renamed hold keys, `#336` optionally shows who a waiting chain waits on).
- **VM-Local Test Gate (REQUIRED before push):** Run `test_relay.py`, `test_save_when_state_is_held.py`, `test_waits.py`, `test_cloud_merge.py`, `test_review_engine_fallback.py`, `test_followups.py`, `test_self_cleanup.py`, `test_undecided_answers.py`, `test_queue_delivery.py`.

---

### Wave 5 — Clean UI Polish on `60403d5` (Cloud VM)
Starting from pure **`60403d5` `static/`** (zero `send log`, zero `#undo-bar`, zero `#out-ind`, zero `restart now`/`hold`, zero `#bulk-bar`/`#scr-bulk`, zero broken Settings page, zero floating ORCH):
1. `#329` (`5f7f910`) — new green favicon
2. `#343` (`8715f05`) — first-sight tooltips
3. `#391` (`a623913`) — screen snap physics
4. `#407` (`0591dc9`) — hover full titles
5. **One minimal "Accept done" button near Settings:** Clean, single button in one place (reusing safe accept-done backend logic without `#bulk-bar` and without `#scr-bulk`).
- **VM-Local Test Gate (REQUIRED before push):** Run `test_index_ui.py`, `test_screen_snap.py`, `test_truncated_titles.py`, `test_board_menu.py`, plus full non-live `tests/test_*.py` regression sweep inside the cloud VM!

---

### Wave 6 — Architecture & Future Specification Docs (Cloud VM — Can Run in Parallel!)
Write **6 focused specs** in `docs/specs/` (dropping unattached docs & `#474` layer test):
1. `docs/specs/detachable-orchestrator.md` — Detachable ORCH window concept & state-sync requirements (from `#332`/`#405`).
2. `docs/specs/settings-ux-redesign.md` — Backend effort/token/review-tier settings worth preserving + UX redesign principles replacing `#348`'s dense wall of controls.
3. `docs/specs/experimental-engine.md` — Metric-driven **Experimental Engine** architecture covering `reader.py` (`#371`), Sonnet vs. Opus / skills vs. no-skills benchmarks, Invoice 2 (`cogit.core` vs. non-`cogit.core`), mandatory **pre-flight invariant abort gates** (so invalid experiments like Dec 11 Skills abort on turn 1!), and strict worktree isolation (never land on `main` unvalidated). Links to `docs/experiments/dec11-experiments-audit.md`.
4. `docs/specs/remote-boards-driving.md` — Future specification for driving multiple remote VPS boards from one master board (synthesizing `#427` `remote.py` + `docs/design/remote-boards.md` without merging `remote.py`).
5. `docs/specs/review-gate-next.md` — Specification for deferred review gate work (`#297`, `#425`, `#433`, eliminating duplicate review re-dispatch loops).
6. `docs/specs/fast-send-and-file-links.md` — Follow-up PR specs for backend non-blocking `fast-send` (`#345`, without client outbox chrome) and clickable `file-links` (`#434`).
- **VM-Local Test Gate (REQUIRED before push):** Verify Markdown links, `ruff` / `mypy` / full `tests/test_*.py` stay green before pushing.

---

### Wave 7 — Separate Feature Branches (Cloud VM — Can Run in Parallel After Wave 5!)
1. **`feature/stats`** *(immediate next step after recovery)*: Branch from `recovery/clean-main`, port `#308`, `#335`, `#375`, `#397`, `#421`, `#441`, `#442`, `#446`, `#464`, `#465` cleanly onto the `60403d5` UI, trim verbose text, and run all stats tests locally inside the VM before pushing.
2. **`feature/restart-survival`**: Branch from `recovery/clean-main`, isolate `#323`, `#338`, `#339`, `#355`, `#372`, `#373`, `#400`, `#420`, `#423`, `#447` (without `#upd-now`/`#upd-hold` UI buttons), and run restart/adopt/quiet tests locally inside the VM before pushing.

---

### Wave 8 — Local Windows PC Cutover (Runs Locally After Cloud Branches Are Green)
1. Back up `C:\ai\_experiments\board\data\` completely.
2. **Hydrate `data/archive-messages/*.json` back into `data/state.json`** *(mandatory since `#457` is dropped — prevents `KeyError: 'thread'` on boot!)*.
3. Clean `data/state.json`:
   - Reset all 54 `run="running"` flags to `idle`.
   - Mark the **34 documented Dec 11–13 experiment & duplicate threads** as **`done`** (`T171`, `T176`–`T195`, `T237`–`T241`, `T245`, `T265`, `T451`–`T452`, `T455`–`T459` — all recorded in `docs/experiments/dec11-experiments-audit.md`).
   - Leave active non-experiment threads untouched (`T112`, `T114`, `T116`, `T154`, `T196`–`T199`; `T198`/`T199`/`T482` return to clean `working / waiting to start`).
4. Copy pre-built `.scratch/cloud-engines-20261214/.cloud-clients/codex-exec.exe` into live `.cloud-clients/` and install `pywinpty` in `.venv`.
5. Fast-forward/switch live checkout to validated `recovery/clean-main`, boot with `BOARD_SELF_UPDATE=0`, and run live smoke test (`ORCH` chat + screen mode, clean UI check, deferred tabs, Codex Cloud + Antigravity Cloud dispatch, `local_runs_max = 16`).

---

## 3. Explicitly Dropped PRs (Preserved Only in `archive/dec14-before-rollback`)
- **Unwanted UI / outbox / screen churn:** `#326`, `#332`, `#334`, `#345` *(spec in Wave 6)*, `#366`, `#379`, `#399`, `#405`, `#406`, `#418`, `#422`, `#428`, `#431`, `#434` *(spec in Wave 6)*, `#439`, `#459`, `#466`, `#487`.
- **24h expiry clocks & dual bulk banners:** `#358`, `#364`, `#383`, `#389`, `#411`, `#303` *(replaced by single button)*, `#386`, `#398`.
- **Local cap removal:** `#331` (`fix/no-local-run-cap`).
- **Horrible Settings UI:** `#348`, `#409` *(spec in Wave 6)*.
- **Experiments & remote listener:** `#371` (`reader.py`), `#427` (`remote.py`) *(specs in Wave 6)*.
- **66-module split & Dec 14 18:54 avalanche:** `#516`, `#457`, `#302`, `#436`, `#445`, `#453`, `#458`, `#476`, `#477`, `#478`, `#479`, `#483`, `#488`, `#521`.
- **Broken CI / unattached test & doc PRs:** `#474`, `#517`, and test/doc PRs whose feature is not merged.
