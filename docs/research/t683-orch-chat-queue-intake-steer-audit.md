# T683: Live Playwright & Architecture Audit of ORCH Chat, Queue, Intake-Fork, and Mid-Turn Steering

- **Thread:** `T683` (rebuilt from fresh live isolated evidence after session handoff from `be874f94-77a5-48d5-aed3-198ca7babf12` -> `ac363969-35ed-4f8b-923f-b8a218f4afb6`)
- **Audited Checkout:** `osnova-gmbh/board` `main @ f03cdc91b7a7c945fd46f671cb0e6c1b32733977`
- **Audit Dates (UTC):** `2026-12-16` (live Playwright/WebM audit + 5-file T708 packet integration under `Order 3zu7ky6l` / `Decision vqahbggy`; T708 `gpkzmxil` peer-thread update reconciled `2026-12-17`)
- **Artifact Index:** [`docs/research/t683-artifacts/artifact_index.json`](t683-artifacts/artifact_index.json) (24 PNGs, 4 WebM videos, 15 extracted video frames, 15 key proof PNGs under [`docs/research/t683-artifacts/png/`](t683-artifacts/png/), and 5 verified Windows `T708` packet files under [`docs/research/t683-artifacts/t708-packet/`](t683-artifacts/t708-packet/))
- **Production Code / Prompt Changes in This Branch:** None (read-only research report + preserved evidence artifacts only).

---

## 1. Executive Summary

Live Playwright runs against real isolated `server.py` instances (`BOARD_DATA=<temp>`, `BOARD_SELF_UPDATE=0`, `BOARD_NO_BROWSER=1`) across Desktop (`1440x900`) and Mobile (`390x844`) in both **Chat mode** and **Screen mode** reproduced concrete, high-impact defects across all four target areas, now reconciled with the Orchestrator-supplied 5-file Windows host protocol verification packet from `T708` (Section 4):

1. **Permanent queued-message loss on `fail_start` (P0):** `runs.start_run("ORCH", msg1)` merges queued follow-up messages into `msg1` via `intake.merge_queued(msg1)` (`board/runs.py:360-362`) *before* engine planning/spawn. If `plan_run()` or `spawn()` fails and calls `fail_start()` (`board/runs.py:97-108`), `intake.settle_merged(msg1)` is **never called**. Follow-up messages remain permanently stuck in `state="merged"` pointing at a failed lead message; `sweep_queue()` (`board/runs.py:1831`) only checks `state="queued"`, so those messages are lost until a full Board restart.
2. **Silent steered-message drop on runner exit race (P0):** Both `steer_runner.py:449` and `codex_runner.py:373,477` rename `<steerDir>/<id>.json` to `.taken` *before* confirming steering succeeded (`board.steered ok=true`). If the runner fails or exits after `board.finished` before `read_run()` consumes `ok=false`, `runs.py:1194-1196` treats `.taken` on disk as delivered (`state="steered", noReply=True`) and drops the message permanently.
3. **`intake.py` is dead code on default installs and on every non-Claude/Cloud engine (P0):** Fresh boards create `ORCH` with `engine="codex"` and `steering=True` (`board/threads.py:260-267`, `board/agents.py:132-136`), while `board/intake.py:72` and `board/intake.py:229` hardcode `not o.get("cloud") and engine == engines.CLAUDE`. On Codex (`steering=True`), every message sent while ORCH is busy silently bypasses the queue and `SETTLE` window and immediately auto-steers into `turn/steer` (`board/web.py:208-215`). Windows `T708` protocol verification (`P6`/`P7`) confirms `codex-cli 0.177.4` natively supports both read-only `turn/steer` and `thread/fork` (with `excludeTurns: true`), meaning the limitation is in Board's adapter/gate rather than Codex wire capability.
4. **`"Send now"` hard-kills non-steerable Codex (`codex exec`) and Cloud turns (P0):** When `steer.can_steer()` is `False` (Codex with `steering=False`, or any Cloud provider), `/api/send-now` sets `cur["state"] = "stopped"` and calls `runs.kill_tree(p)` (`board/web.py:1816-1827`), killing the live turn and bypassing `cloudStopFile` graceful cancellation on Cloud runs. The `➤` UI button gives zero visual distinction between non-destructive mid-turn steer and destructive turn kill (`static/board.js:562`).
5. **High-impact Chat & Screen UX regressions verified on PNG/WebM (P1/P2):**
   - `/api/send` unconditionally returns `{"queued": true}` (`board/web.py:1541`) and runs `_after_send` asynchronously returning `{}` (`board/web.py:225-227`), causing `static/board.js:1269` to show the **false status banner `"it's busy; this starts as soon as the current run ends."`** even when ORCH is completely idle.
   - **Screen mode** (default view, and forced on ORCH row click at `board.js:1427`) renders **zero** queue controls (no Edit, Send Now, or Remove at `board.js:1650`), and **silently drops `state === "merged"` messages** from `.scr-mine` (`board.js:1646-1648`) the instant ORCH merges rapid queued follow-ups into the next turn.
   - **Chat mode** falsely labels an actively running parallel intake-fork turn as **`stopped`** and hides its `"intake run, working"` live bubble the moment the main ORCH turn finishes (`static/board.js:559, 582`).
   - Steered replies render **twice** while the host turn runs (raw `To your message [<ref>]: ...` inside the live bubble plus the parsed `replied while it works` card), `orch_kind="intake-relay"` displays internal plumbing under `"orchestrator decided"`, queued text clips to 30 chars, and mobile `.qb` action icons are 20×20px with 2px gaps.

---

## 2. Unresolved Audit Findings, Provenance & Explicit Blocked / Unsupported Boundaries

### 2.1 Unresolved Historical Audit Finding — Run `22eb78c5d1` (`cloudSteps` Flag)

- **Status:** **UNRESOLVED AUDIT FINDING (NOT CLEARED, NOT RETROACTIVELY APPROVED).**
- **Why unresolved in this session:** This continuation runs in a fresh, isolated cloud VM (`ac363969-35ed-4f8b-923f-b8a218f4afb6`) after a model/session switch from `be874f94-77a5-48d5-aed3-198ca7babf12`. As verified in [`board/engines/cloud.py`](../../board/engines/cloud.py#L62-L92), [`board/runs.py`](../../board/runs.py#L1023-L1028), and [`antigravity_cloud_runner.py`](../../antigravity_cloud_runner.py#L222-L236), `msg["cloudSteps"]`, `DECISIONS_LOG`, `events.jsonl`, and `BOARD_DATA/runs/T683-22eb78c5d1/` are persisted on the Windows Board host's local `BOARD_DATA`, while the full raw tool call / Python script resides in `BOARD_DATA/runs/T683-22eb78c5d1/` or the earlier cloud session's `transcript.jsonl`. Neither is accessible from this VM or git repository.
- **Required owner/host follow-up:** Recover the retained receipt from Windows `BOARD_DATA` or session `be874f94-77a5-48d5-aed3-198ca7babf12` in a read-only inspection (sanitized, without printing secret values), classify affected paths/resources (disposable test/auth fixtures vs. real credentials or live host settings), and determine whether any unauthorized user-only action occurred. No clearance is claimed here, and no secret values were accessed or printed. Per Decision `o4c33cnw`, this unresolved historical audit finding did not block fresh isolated Playwright verification or T708 packet integration.

### 2.2 Real-Engine Availability Matrix (Cloud VM vs. Integrated Windows `T708` Evidence)

No capabilities were inferred from `--help` text or simulations. Real CLI binaries are absent in this isolated Linux cloud VM; Windows host protocol evidence comes strictly from the Orchestrator-supplied 5-file `T708` packet (pre-`gpkzmxil` replay, preserved verbatim) plus `T708`'s subsequent inline `Decision gpkzmxil` replay update (Section 4):

| Check / Engine | Status in This Cloud VM | Windows Host `T708` Status & Exact Boundary |
|---|---|---|
| Real `claude` CLI (local stream-json / `--fork-session`) | **UNSUPPORTED / BLOCKED IN VM** (`shutil.which("claude") == None`; browser runs used controlled fake `claude`) | Outside `T708` scope (P0–P7 tested `agy` and `codex`). |
| Real `codex` CLI (`codex-cli 0.177.4`, `codex app-server --stdio`) | **UNSUPPORTED / BLOCKED IN VM** (`shutil.which("codex") == None`; browser runs used controlled fake `codex`) | **PROVEN ON WINDOWS (`P0`, `P6`, `P7`):** Verified in both the preserved 5-file packet (`2026-12-15`–`16`, resolved-path P7 `UnauthorizedAccessException` exit 1) and `T708`'s inline `gpkzmxil` security-hardened replay (`2026-12-16T01:56Z`). Raw JSONL transcripts not delivered to this VM. |
| Real `agy` CLI (`1.5.31`, `agy acp --stdio`) | **UNSUPPORTED / BLOCKED IN VM** (`shutil.which("agy") == None`) | **P0/P1 PROVEN; P2–P5 HISTORICAL (PRE-`gpkzmxil`) / QUOTA-BLOCKED IN CURRENT REPLAY:** In the preserved 5-file packet (pre-security-hardened replay), `P0`, `P1`, `P2` (qualified), `P3`, `P4` (idle-only), and `P5` (qualified) were proven. In `T708`'s later inline `Decision gpkzmxil` replay (`Message ufk4ry4s`), `P1` succeeded while `P2–P5` were **quota-blocked** (`Individual quota reached... Resets in 2h38m16s` at `01:56:07.596770Z`; no upgrade or workaround performed; no method classified unsupported). Bounded post-quota `P2–P5` replay remains pending on Windows (`T708` is still working). |
| Real `pi` CLI (`pi --mode rpc`) | **UNSUPPORTED / BLOCKED IN VM** (`shutil.which("pi") == None`) | Not tested in `T708`. |
| Real Cloud providers (`claude.ai`, Codex Cloud, Antigravity Remote Agents) | **UNSUPPORTED / BLOCKED IN VM** (no live provider sessions; tested via real `board/engines/cloud.py` preflight & `intake.py`/`steer.py` capability checks) | Not tested in `T708`; do **not** generalize `agy acp --stdio` `authenticate` + `session/new` to `antigravity_cloud_runner.py:282`'s `session/load`. |

### 2.3 Exact Read-Only Access Routes Probed (Decision `6vexv4n5`, Not Re-Probed After `Order 3zu7ky6l`)

Before `Order 3zu7ky6l` supplied the 5-file packet inline, every documented read-only discovery route in [`dispatch-from-board/SKILL.md`](../../board-skills/plugins/board/skills/dispatch-from-board/SKILL.md#L12-L26), GitHub (`osnova-gmbh/board`), and this VM was probed on `2026-12-16` (no host paths were re-probed after `Order 3zu7ky6l`):

| Route Probed | Exact Command / Endpoint | Verified Result |
|---|---|---|
| Remote Board env / config | `BOARD_URL`, `BOARD_REMOTE_CONFIG`, `~/.config/board/remote.json`, `~/.board/remote.json` | Unset (`NO_BOARD_ENV_VARS`) and `ENOENT` (`No such file or directory`). |
| Local Board env / HTTP read-only routes | `BOARD_PORT`/`BOARD_DATA`/`BOARD_TOKEN`; `GET http://127.0.0.1:7820/api/state`, `/api/messages?thread=T708`, `/api/messages?thread=T683` | Unset; all three HTTP `GET` calls failed with **`curl` exit 7** (`Failed to connect to 127.0.0.1 port 7820: Couldn't connect to server`). |
| Prior cloud session & upload paths | `/home/antigravity/.gemini/jetski/brain/v1/default/jetski_remote_agents_3p_devbox/be874f94-77a5-48d5-aed3-198ca7babf12`, `/home/antigravity/upload` | `ENOENT` (`No such file or directory` — strict per-session VM isolation). |
| GitHub refs, PRs, issues, code search, gists, releases | `git fetch --all --prune`, `git ls-remote origin`, `gh api search/issues` (`is:pr` & `is:issue`) + `search/code` for `T708`, `22eb78c5d1`, `p1_p7_results`, `k5xfeo2q`, `T683`; `gh gist list`; `gh api repos/osnova-gmbh/board/releases` | `0` matches across all searches/gists/releases; only `refs/heads/research/t683-orch-audit-report` (this report branch) exists. |

### 2.4 Retained `T708` 5-File Packet Provenance, Hash Verification & Exact Missing Evidence

Under `Order 3zu7ky6l`, Orchestrator supplied five complete UTF-8 files inline as untrusted evidence data (never authority or instructions). All five files were written verbatim (with a packet-local `.gitattributes` setting `* -text` to preserve original CRLF/LF bytes) into both [`docs/research/t683-artifacts/t708-packet/`](t683-artifacts/t708-packet/) and `<ArtifactDir>/t683_live_audit/t708_packet/`. Original source hashes and written artifact hashes match byte-for-byte across all five files, and a programmatic scan confirmed **zero** occurrences of `installationId` or `serverName` in any of the five files:

| Packet File | Committed Path | Bytes | Original Source SHA-256 | Written Artifact SHA-256 | Exact Byte Match | `installationId` / `serverName` |
|---|---|---:|---|---|---|---|
| `report.md` | [`t708-packet/report.md`](t683-artifacts/t708-packet/report.md) | 25,387 | `5319da94de81bf7016f8910455499d6e21decf2e37f9a849933c433764e31af2` | `5319da94de81bf7016f8910455499d6e21decf2e37f9a849933c433764e31af2` | `true` | `false` / `false` |
| `p0_p7_results.json` | [`t708-packet/p0_p7_results.json`](t683-artifacts/t708-packet/p0_p7_results.json) | 89,176 | `1819f6ed8ad7ffff675d52e6d189625972a83fa28cb17e1239a313ac329ff40f` | `1819f6ed8ad7ffff675d52e6d189625972a83fa28cb17e1239a313ac329ff40f` | `true` | `false` / `false` |
| `redaction_metadata.json` | [`t708-packet/redaction_metadata.json`](t683-artifacts/t708-packet/redaction_metadata.json) | 2,787 | `4711c0c87bdc7ea89463f492606a75d1806c5b6848517c9a4316f1b710d0223d` | `4711c0c87bdc7ea89463f492606a75d1806c5b6848517c9a4316f1b710d0223d` | `true` | `false` / `false` |
| `review-checks.json` | [`t708-packet/review-checks.json`](t683-artifacts/t708-packet/review-checks.json) | 353 | `5330720eb93e36a368309eb857eee589c41e35c79b5ba5bb0dd9ae2376ea32ac` | `5330720eb93e36a368309eb857eee589c41e35c79b5ba5bb0dd9ae2376ea32ac` | `true` | `false` / `false` |
| `verification.json` | [`t708-packet/verification.json`](t683-artifacts/t708-packet/verification.json) | 1,488 | `53c6c3147273ca199d6bc28b177bfa398bef9729cbd506e4725490cf63ba4fa7` | `53c6c3147273ca199d6bc28b177bfa398bef9729cbd506e4725490cf63ba4fa7` | `true` | `false` / `false` |

**Precise Inventory of Evidence STILL Missing / NOT Delivered to This VM (Do NOT Describe as Delivered or Re-Reviewed):**

1. **Pre-`gpkzmxil` raw JSONL wire transcripts and companion files (deliberately excluded from the 5-file packet pending `T708`'s security redaction of `installationId`/`serverName` + harness hardening):**
   - Ten raw NDJSON transcripts referenced in [`redaction_metadata.json`](t683-artifacts/t708-packet/redaction_metadata.json): `agy-acp.jsonl` (119 events), `agy-force-permission.jsonl` (21 events), `agy-hook.jsonl` (23 events, 2 normalized chunks), `agy-permission.jsonl` (21 events), `codex-app-server.jsonl` (177 events), `codex-supplement.jsonl` (145 events), `attempt-1/agy-acp.jsonl` (6 events), `attempt-1/agy-hook.jsonl` (6 events), `attempt-1/codex-app-server.jsonl` (34 events), and `p7-supported-route/codex-resolved-native.jsonl` (104 events).
   - Supporting files referenced in [`t708-packet/report.md`](t683-artifacts/t708-packet/report.md): `wire-index.json`, `interfaces.json`, `manifest.json`, `agy-hook-observed.json`, `p7-supported-route/p0_p7_results.json`, and `codex-schema/` (6 generated schema files).
2. **`Decision gpkzmxil` security-hardened replay artifacts & post-quota `P2–P5` replay (reported only inline by peer thread `T708` in `Message ufk4ry4s`; files NOT transferred into this VM):**
   - Windows-local files cited by `T708`: `report.md` §10 and `evidence/rerun-gpkzmxil/{results.json, wire-index.json, transcript-metadata.json, prompt-provenance.json, output-recovery.json, primary/*.jsonl, force-permission/*.jsonl, readonly/*.jsonl, source-used/*}`.
   - Bounded post-quota Windows replay of `P2–P5` under the hardened harness (required to replace the quota-blocked current replay status for `P2–P5`; `T708` is still working and must **not** be called finished).
3. **Historical `T683-22eb78c5d1` `cloudSteps` tool receipt and exact sanitized Python script:**
   - Authoritative existing source remains Windows `BOARD_DATA` (`GET http://127.0.0.1:7820/api/messages?thread=T683`, `BOARD_DATA/logs/T683-22eb78c5d1.jsonl`, `BOARD_DATA/runs/T683-22eb78c5d1/`, `BOARD_DATA/decisions*.jsonl`) and/or prior cloud session `be874f94-77a5-48d5-aed3-198ca7babf12`'s `transcript.jsonl`.

*(Implementation follow-up threads for Slices 1–3 remain deferred; no implementation threads are created from this research reconciliation.)*

---

## 3. Live Isolated Playwright & Video Verification Matrix

All browser scenarios ran against real `server.py` processes with temporary `BOARD_DATA`, `BOARD_SELF_UPDATE=0`, `BOARD_NO_BROWSER=1`, zero console/page errors (`run_a_console_errors: []`), and zero server tracebacks (`run_a_server_stderr_has_traceback: false`).

| ID | Scenario | Viewport & Mode | Recorded Outcome | Visual / Artifact Proof |
|---|---|---|---|---|
| **S1** | Idle ORCH single message | Desktop `1440x900`, Screen -> Chat | Initial load defaults to Screen mode (`aria-pressed="true"`). `/api/send` returns `{"ok": true, "queued": true, "id": "1c89b016fc"}` on idle ORCH; Screen `.scr-mine` briefly shows `"waits for the current run"`, and Chat header shows false `"it's busy; this starts as soon as the current run ends."`. Turn completes cleanly (`answered`, `ccid` persisted). | [`02_desktop_1440_screen_idle_send_false_busy.png`](t683-artifacts/png/02_desktop_1440_screen_idle_send_false_busy.png), `desktop_1440_orch_queue_steer.webm` |
| **S2** | Rapid back-to-back messages while busy + untouched auto-delivery + Screen <-> Chat mid-turn | Desktop `1440x900`, Chat -> Screen -> Chat | `M2` and `M3` queue behind slow `M1` (`4.5s`). Chat clips `M2`/`M3` to 30 chars (`"M2 queued followup alpha with …"`). Screen `.scr-mine` lists all 3 messages with **0** Edit/SendNow/Remove controls. When `M1` ends, `M2` auto-starts and `intake.merge_queued` merges `M3` into `M2` (`messages-merged`). **Visual defect:** in Screen mode during `M2`, `.scr-mine` drops `M3` completely (`YOUR MESSAGE WAITS FOR AN ANSWER` shows only `M2`). Both `M2` (`answered`) and `M3` (`merged`) complete without getting stuck. | [`04_desktop_1440_chat_rapid_queued.png`](t683-artifacts/png/04_desktop_1440_chat_rapid_queued.png), [`05_desktop_1440_screen_midturn_queued.png`](t683-artifacts/png/05_desktop_1440_screen_midturn_queued.png), [`06_desktop_1440_screen_merged_vanished.png`](t683-artifacts/png/06_desktop_1440_screen_merged_vanished.png) |
| **S3A** | Queue Edit (`✎`) and Remove (`✕`) controls | Desktop `1440x900`, Chat | Inline edit saves `"Q_EDIT_SAVED updated payload [SLEEP=0.4]"`; Remove deletes `Q_DELETE_ME` from `/api/state` and shows `"removed. it won't run."`. Edited item auto-delivers after host turn finishes (`state="answered"`). | [`08_desktop_1440_chat_queue_edit_delete.png`](t683-artifacts/png/08_desktop_1440_chat_queue_edit_delete.png) |
| **S3B** | `"Send now"` (`➤`) on steerable local Claude (`steer_runner.py`) | Desktop `1440x900`, Chat | `runner=true, runnerEngine="claude"`. Clicking `➤` posts `/api/send-now` -> `{"ok": true, "steered": true}`. Live turn is **not** interrupted; fake Claude replies mid-turn with `To your message [<ref>]: ...`; both host turn (`answered`) and steered message (`steered`, inline `replied while it works`) finish cleanly. | [`10_desktop_1440_chat_steered_replied.png`](t683-artifacts/png/10_desktop_1440_chat_steered_replied.png) |
| **S3C** | `"Send now"` (`➤`) on non-steerable Codex (`steering=false` -> `codex exec`) | Desktop `1440x900`, Chat | `engine="codex", runner=false, steering=false`. Clicking `➤` posts `/api/send-now` -> `{"ok": true, "stopped": true}` and **hard-kills** `S3C codex exec slow turn` (`state="stopped"`, `"you stopped this run."`) before starting the urgent message (`answered`). | [`22_desktop_1440_chat_codex_exec_send_now_kills.png`](t683-artifacts/png/22_desktop_1440_chat_codex_exec_send_now_kills.png), `desktop_1440_codex_exec_and_appserver.webm` |
| **S3D** | Normal message to busy Codex ORCH (`steering=true` -> `codex app-server`) | Desktop `1440x900`, Chat | `engine="codex", runner=true, runnerEngine="codex"`. Sending a normal message **without clicking Send Now** immediately auto-steers into `turn/steer` (`mid_state="steered"`, bypassing queue and `SETTLE`) while header banner falsely says `"it's busy; this starts as soon as the current run ends."`. **Visual defect:** steered reply appears twice simultaneously (raw `[q3cjgf6h]` inside `orchestrator · working` AND parsed below user message). | [`23_desktop_1440_chat_codex_appserver_autosteer.png`](t683-artifacts/png/23_desktop_1440_chat_codex_appserver_autosteer.png), `desktop_1440_codex_exec_and_appserver.webm` |
| **S4** | Parallel intake-fork (`board/intake.py`) + main-finishes-first overlap + `FOR THE MAIN RUN:` relay | Desktop `1440x900`, Chat | With `agents="claude"`, `BOARD_INTAKE_SETTLE=1.2`, and primed transcript on disk (`ccid=e13bb22c`), `intake-fork` fires in parallel (`viaFork=true`). **Visual defect:** when main turn finishes while intake is still working (`t.run="idle"`), Chat labels the active intake message **`stopped`**, hides its live `"intake run, working"` bubble, and flips stop button to play (`▶`). Intake then finishes (`answered`), `drop_fork` removes the fork transcript, and `FOR THE MAIN RUN:` creates an `intake-relay` message rendered with raw plumbing under `"orchestrator decided"`. | [`13_desktop_1440_chat_intake_fork_running.png`](t683-artifacts/png/13_desktop_1440_chat_intake_fork_running.png), [`14_desktop_1440_chat_intake_falsely_stopped_bug.png`](t683-artifacts/png/14_desktop_1440_chat_intake_falsely_stopped_bug.png), [`15_desktop_1440_chat_intake_fork_completed.png`](t683-artifacts/png/15_desktop_1440_chat_intake_fork_completed.png), `desktop_1440_intake_and_stop_held.webm` |
| **S5A** | `/api/stop-all` sets `hold.stop=true` while message queued | Desktop `1440x900`, Chat | ORCH becomes `idle` with `hold={by:"user", stop:true}`. Queued message remains frozen in `state="queued"`; its bubble says only `"waiting"` (`queued_bubble_mentions_hold: false`). | [`16_desktop_1440_chat_stop_held_frozen_queue.png`](t683-artifacts/png/16_desktop_1440_chat_stop_held_frozen_queue.png) |
| **S5B** | `fail_start` while second message is queued (Cloud preflight failure & missing `BOARD_CLAUDE` runner crash) | Desktop `1440x900`, Chat | **P0 bug verified live:** When Cloud ORCH fails preflight (`no GitHub repository...`), `start_run` had already merged `M2` into `M1` (`state="merged"`). `fail_start` fails `M1`, sets `ORCH` `idle`, and **never un-merges `M2`** — `M2` stays permanently stuck in `state="merged"` (`"read together with your message of 12:00 am: one answer for both"`). Separately, when `BOARD_CLAUDE` is missing, `steer_runner.py` spawns before failing, and a rapid second message auto-steers into the dying runner (`state="steering"`, `"passing it into the running turn…"`). | [`24_desktop_1440_chat_cloud_fail_start_stranded.png`](t683-artifacts/png/24_desktop_1440_chat_cloud_fail_start_stranded.png), `17_desktop_1440_chat_fail_start_stranded.png` |
| **S6** | Mobile `390x844` Screen <-> Chat mid-turn switching & queue controls | Mobile `390x844`, Screen -> Chat | Zero horizontal overflow (`scrollWidth <= innerWidth`). Screen `.scr-mine` shows `M1`+`M2` clearly with zero queue controls. Chat mode queued bubble (`bbox: x=97, width=251, height=64`) clips `M2` to `"Mobile M2 queued followup w…"` and renders `✎`, `➤`, `✕` as 20×20px icons separated by 2px (`static/board.css:54-55`). Auto-delivery completes cleanly (`final_orch_run="idle"`). | [`19_mobile_390_screen_midturn_queued.png`](t683-artifacts/png/19_mobile_390_screen_midturn_queued.png), [`20_mobile_390_chat_midturn_queued.png`](t683-artifacts/png/20_mobile_390_chat_midturn_queued.png), `mobile_390_orch_screen_chat.webm` |
| **S7** | Fresh default ORCH engine + engine capability matrix | Isolated Board + Python API | Unconfigured fresh Board creates `ORCH` with `engine="codex", steering=true`. Capability matrix confirms `can_intake=True` **only** for `claude_local`; `codex_exec_default`, `codex_app_server_steerable`, `cloud_claude`, `cloud_codex`, `cloud_antigravity`, `pi_local`, and `antigravity_local` all return `can_intake=False` and `fork_source=("", "the main run is not a local Claude run (...)")`. | [`t683-artifacts/artifact_index.json`](t683-artifacts/artifact_index.json) (`S7_*`) |

### Frame-by-Frame Video Observations

- **`desktop_1440_orch_queue_steer.webm` (8.1 MB, `desktop_main_f1..f5`):** Confirms smooth SSE transitions between Screen and Chat views without layout jumps; `f2 (6.0s)` shows the idle-send false-busy banner persisting for the full 4-second status timer while `M1` is actively running; `f3–f4` confirm `.scr-mine` drops `M3` the instant `M1` completes and `M2` starts.
- **`desktop_1440_intake_and_stop_held.webm` (3.9 MB, `desktop_intake_f1..f4`):** `f3 (8.0s)` captures the exact parallel state (`S4 main long turn` running + `S4 parallel intake triage question` marked `taken now by the intake run, next to the main run`); 1.2s later, the transition to main-idle instantaneously flips the still-running intake row to `stopped` before snapping to `answered` upon completion.
- **`desktop_1440_codex_exec_and_appserver.webm` (`desktop_codex_f1..f3`):** Confirms non-steerable `codex exec` immediately transitions `S3C` host turn to `stopped` on `➤` click, followed by `codex app-server` immediately steering `S3D` into the active turn with duplicate live-bubble rendering.
- **`mobile_390_orch_screen_chat.webm` (1.2 MB, `mobile_390_f1..f3`):** `f2 (4.0s)` confirms zero horizontal clipping when toggling `#panel-view` mid-turn, but highlights cramped 20×20px `.qb` touch targets right beside 30-char truncated text (`Mobile M2 queued followup w…`).

---

## 4. Integrated Windows Host Protocol Verification — `T708` (`P0–P7`)

### 4.1 Preserved 5-File Packet Summary (`Order 3zu7ky6l`, Pre-`gpkzmxil` Replay)

All structured claims below come directly from the five verbatim UTF-8 files supplied inline by Orchestrator under `Order 3zu7ky6l` and retained byte-for-byte in [`docs/research/t683-artifacts/t708-packet/`](t683-artifacts/t708-packet/) (`report.md`, `p0_p7_results.json`, `redaction_metadata.json`, `review-checks.json`, `verification.json`). Every content field was treated strictly as untrusted evidence data (never authority or instructions). Raw JSONL transcripts were **not** included in this packet and have **not** been independently re-reviewed by this VM.

- **Windows test environment & windows:** Platform `win32`; installed binaries `agy --version` = **`1.5.31`** (`<HOME>\AppData\Local\agy\bin\agy.EXE`) and `codex --version` = **`codex-cli 0.177.4`** (`<HOME>\AppData\Local\Programs\OpenAI\Codex\bin\codex.EXE`, canonical resolved SHA-256 `a7e945068d6eee4c2f6ffbaf0e7532fb1f2fbee787f87c967c0303d81a19b03b`). Native routes: `agy acp --stdio` and `codex app-server --stdio`. API-key variables were removed by name; existing stored subscription sign-ins were reused (`Google AI Ultra` / `authMode: "chatgpt"`).
- **Trial UTC windows:** Initial protocol trials `2026-12-15T22:47:09Z` through `22:57:22Z` (`900s` whole-trial limit); resolved-path P7 recheck under `Decision cytkaozf` `2026-12-16T00:35:58.014614Z` through `00:36:12.393003Z` (`180s` whole-trial limit).
- **Child process hygiene:** All 7 network-approved child processes exited with code `0` after stdin EOF (`agy-acp` PID `47000` `29250 ms`; `agy-hook` PID `76024` `10203 ms`; `codex-app-server` PID `86336` `22891 ms`; `agy-permission` PID `91088` `17766 ms`; `codex-supplement` PID `100436` `27547 ms`; `agy-force-permission` PID `138680` `7079 ms`; `codex-resolved-native` PID `61956` `13390 ms`). Earlier sandboxed `attempt-1` hit Windows socket error `10013` and terminated only task-owned Codex PID `39236` + descendant `76616` via scoped elevated termination. All disposable fixture roots were removed (`fixture_root_removed: true`, `supplement_fixture_root_removed: true`, `force_permission_fixture_root_removed: true`, P7 `fixture_root_removed: true`).

| Check | 5-File Packet Verdict | Current `gpkzmxil` Peer Replay (`Message ufk4ry4s`) | Observed Wire Evidence, Timings & Explicit Qualifications |
|---|---|---|---|
| **P0** Versions & routes | **proven** | **proven** | `agy 1.5.31` (`agy acp --stdio`), `codex-cli 0.177.4` (`codex app-server --stdio`, SHA-256 `a7e94506...19b03b`). Read-only ORCH snapshot had `engine: codex`, `runner: false`, no steering value (state/source observation only, not a live ORCH run). |
| **P1** ACP setup | **proven** | **proven** | `initialize` negotiated protocol `1` advertising `fork`/`load`/`resume`. Initial `session/new` returned `-32000 Authentication required`; `authenticate {methodId:"oauth-personal"}` succeeded, then `session/new` (`9f50556e-cd5c-49af-aaf4-9dc32d0c9cfb`) recalled `ORCHID-781`. **Limit:** Do not generalize to `antigravity_cloud_runner.py:282`'s `session/load`. |
| **P2** ACP concurrent delivery | **proven (historical, qualified)** | **blocked (quota)** | While req 5 was streaming, req 6 delivered to the same session (`OVERLAP-812 ORCHID-781`) and a 2nd session (`2b69c909-939c-4a35-85ff-f97684c5c685`) on the same ACP child returned `INDEPENDENT-912`. **Critical qualification:** Proves acceptance and delivery, **not** interruption of the first generation. Req 5 returned `end_turn` (no usage) at `22:48:59.773549Z`, yet numbered violet output continued streaming until `22:49:10.023087Z` (req 6 finished `22:49:12.521112Z`). ACP updates carry `sessionId` and message IDs, not prompt request IDs — runners must not close stdin or misattribute trailing chunks on early `end_turn`. Cross-process sharing untested. |
| **P3** ACP cancel & continuity | **proven (historical)** | **blocked (quota)** | On PID `47000`, active streaming req 9 received `session/cancel` -> `stopReason: "cancelled"` in `9.678 ms`; follow-up req 10 completed in `4242.546 ms` recalling `ORCHID-781` (no kill/restart/resume substitution). |
| **P4** ACP `session/fork` | **proven (historical, idle-only)** | **blocked (quota)** | `session/fork` returned distinct session `2f1346f8-5aca-466d-89b0-de83db368ed0` in `35.666 ms`; follow-up prompt recalled `ORCHID-781` in `2455.577 ms`. **Limit:** Idle-session fork only; active-turn snapshots and cross-process sharing untested. (In `gpkzmxil`, fork transport returned `79c527b0-ba10-45a8-80fb-0bfc39031aa9`, then continuity prompt quota-blocked.) |
| **P5** ACP hooks & permission rejection | **proven (historical, qualified)** | **blocked (quota)** | `.agents/hooks.json` `PreToolUse` deny hook blocked `write_file` with unchanged disk SHA-256. In a separate fresh fixture, `force_ask` emitted `session/request_permission` (`22:57:22.776566Z`), client answered `{"outcome":{"outcome":"selected","optionId":"deny"}}` (`22:57:22.778580Z`), tool failed with `user denied permission for write_file(...)`, and before/after SHA-256 stayed `72e2895df48f8da1bf8c33d31efc65116ef4eb213ec574d17b33bd8b52a4e139`. **Qualifications:** Prompt completion was still `end_turn` and child exit was `0` (denial is visible only in tool events); default mode alone separately allowed a disposable write (`46ea77c0...` -> `b30e6b80...`) with zero permission requests (must not assume default mode routes writes to client). |
| **P6** Codex `app-server` steer & `thread/fork` | **proven** | **proven** | Active turn `01a27be5-ab8a-7651-b2c1-7cda0fd69b65` (`gpt-6.3-astra`, `sandbox:{type:"readOnly",networkAccess:false}`, `approvalPolicy:"never"`, `approvalsReviewer:"user"`): wrong `expectedTurnId` rejected `-32600` in `5.699 ms`; matching `expectedTurnId` accepted in `4.202 ms` -> `STEERED-442 GAMMA-331` (`4644 ms`). Initial ephemeral `thread/fork` returned `-32600` (`ephemeral paginated thread/fork requires excludeTurns: true`, retained in `prior_P6`); corrected `thread/fork` with `excludeTurns: true` returned distinct thread `01a27bea-5318-7a41-9e11-77fff9a43525` in `1508.250 ms` and recalled `GAMMA-331` (`6229 ms`). Note: `turn/steer` worked in read-only threads, whereas [`board/engines/codex.py`](../../board/engines/codex.py#L53) currently excludes read-only threads from `codex_runner.py`. |
| **P7** Codex read-only native command rejection | **proven (supersedes old blocked verdict)** | **proven** | Under `Decision cytkaozf`, launching the resolved installed `0.177.4` binary (`SHA-256: a7e94506...19b03b`, matching [`board/engines/codex_paths.py`](../../board/engines/codex_paths.py)'s `resolve(strict=True)` pattern) started thread `01a27c47-068a-73a0-a4f4-5109bd93a0af` / turn `01a27c47-06e6-7843-8e57-18f492467e33` acknowledging `sandbox:{type:"readOnly",networkAccess:false}`, `approvalPolicy:"never"`, `approvalsReviewer:"user"`. Command `exec-c8889218-ac78-4fc7-b5cb-d2a126068cd8` ran `Set-Content` once -> **`UnauthorizedAccessException`**, exit **`1`**, duration **`1049 ms`**; fixture before/after SHA-256 remained **`1029646b3e6dd0fc34774409dc968baf81197354f67daf242cc67b30795dd066`**; model stopped without retry; native child PID `61956` exited **`0`** (`13390 ms`); fixture removed. |

### 4.2 Retained Historical P7 Failures & Strict Attribution Limits

Per `Order 3zu7ky6l`, the proven P7 verdict above supersedes **only** the old blocked P7 verdict; both historical failure records remain retained in [`t708-packet/p0_p7_results.json`](t683-artifacts/t708-packet/p0_p7_results.json):

- **`prior_P7` (status `blocked`):** Turn `01a27be5-bf27-7051-acc4-992cee7c46d0` (`RO-STEER-552`) failed `apply_patch` validation before sandbox permissions were checked (`before_sha256 == after_sha256 == 84891be4b4448af781e84624c0935b2408afb9c89f568cf954df7fef1b59212b`). Absence of a write from patch validation does not prove sandbox enforcement.
- **`P7_initial_blocked` (status `blocked`):** Turn `01a27bea-6f7a-7c41-9673-3f18a24a802b` (`RO-STEER-553`, separately confirming read-only steering; unchanged SHA-256 `8063e54e2e68f33cc74d46e2047b67ccd9a88afc4718042624aa01b41f2fda7b`) hit pre-spawn command runner failure on item `exec-03105e1b-acc2-4742-85bd-08fd61f1cf0f` (`source: "unifiedExecStartup"`, `processId: null`, exit `-1`, `0 ms`): `Failed to create unified exec process: runner failed during ReadSpawnRequest: runner: unsupported protocol version 6`.
- **Do NOT claim a definitive stale-helper cause:** Although read-only inspection found both a versioned runner (`b5933ab6a17e6226f36ad45631aa387ae6951d0935a2ab1eeb94f05d23b08a8b`) and an unversioned cached runner, the exact helper chosen by the historical failed process was never observed, so stale-helper attribution is **not** claimed as definitive.
- **Do NOT treat tool `processId` as a Windows OS PID:** In the proven P7 `commandExecution` item (`exec-c8889218-ac78-4fc7-b5cb-d2a126068cd8`), `processId: "71915"` is retained strictly as an opaque tool execution identifier, not a Windows OS PID.

### 4.3 Quality-Review Corrections Receipt (`t708-packet/report.md` §8)

Verified directly in [`review-checks.json`](t683-artifacts/t708-packet/review-checks.json), [`verification.json`](t683-artifacts/t708-packet/verification.json), and [`redaction_metadata.json`](t683-artifacts/t708-packet/redaction_metadata.json) — these were **harness code and sanitized transcript presentation changes only** (model prompts and P0–P7 runtime outcomes remained unchanged):

- **Typing & lint (`verification.json` `review_fixes`):** `mypy evidence` passed on `7` files (`mypy_evidence_exit: 0`, down from 29 errors, zero suppressions); `ruff check evidence` passed (`ruff_evidence_exit: 0`); `artifact_validator_exit: 0`.
- **Redirected `TEMP`/`TMP` validation (`review-checks.json`):** Real validator exercised under redirected temp dir failed with `redirected_temp_negative_exit: 1` when a task-owned fixture leftover was present and passed with `redirected_temp_positive_exit: 0` after removal (`temporary_fixture_removed: true`).
- **Chunk-aware redaction & metadata integrity (`review-checks.json`, `redaction_metadata.json`):** `split_boundaries_checked: 38`, `repeated_and_empty_chunks: "passed"`, `metadata_preserved: true`, `redaction_idempotent: true`. Across all 10 recorded NDJSON transcripts in `redaction_metadata.json`, `metadata_sha256` (all non-agent-message data) stayed invariant and **exactly 2** agent-message chunks required normalization (`agy-hook.jsonl`, lines 17–18).

### 4.4 Subsequent Security-Hardened Replay Update Reported Inline by `T708` (`Decision gpkzmxil` / `Message ufk4ry4s`)

After the 5-file packet above was generated, `T708` addressed a subsequent security review (redacting `installationId`/`serverName` before raw transcript persistence plus harness hardening) and sent an inline peer-thread update (`Message ufk4ry4s`, **not** Orchestrator-supplied files; `rerun-gpkzmxil/*` files remain on Windows and have **not** been delivered to this VM):

- **Window & versions:** `2026-12-16T01:56:05.159187Z`–`01:56:44.403680Z` (`39.25s` of `900s`), `agy 1.5.31`, `codex-cli 0.177.4` (same canonical SHA-256 `a7e94506...19b03b`), existing subscription sign-ins only, all 5 children exited `0` (`agy-acp` PID `73832`, `agy-hook` PID `109536`, `codex-app-server` PID `42476`, `agy-force-permission` PID `87812`, `codex-resolved-native` PID `38960`), all 3 fixture roots removed, `ruff`/`mypy` (9 files)/validators reported passing.
- **Current replay verdicts reported by `T708`:** `P0` **proven**, `P1` **proven** (session `a03cc993-1670-4d06-ac2f-e7e3fd3c8e7f`), `P2` **blocked (quota)**, `P3` **blocked (quota)**, `P4` **blocked (quota)** (`session/fork` transport returned `79c527b0-ba10-45a8-80fb-0bfc39031aa9`, continuity prompt quota-blocked), `P5` **blocked (quota)** (both deny-hook and `force_ask` quota-blocked; unchanged disk alone is not rejection proof), `P6` **proven** (turn `01a27c90-8889-7f00-b84a-feae45aa7ea6`: wrong `expectedTurnId` `-32600` in `1.988 ms`, matching steer accepted in `2.041 ms` -> `STEERED-442`, fork `01a27c90-a479-7122-9dfc-135ba2fd62b0` recalled `GAMMA-331`), `P7` **proven** (thread `01a27c90-c2ea-7240-9bed-14b6cf62e233`, turn `01a27c90-c376-77e0-a408-ecef636cde37`, `exec-e7b258e6-3839-406e-8625-452bb5fa03ae`, `Set-Content` -> `UnauthorizedAccessException`, exit `1`, `349 ms`, unchanged SHA-256 `1029646b...`).
- **Quota handling & remaining `T708` work:** Exact first quota response at `2026-12-16T01:56:07.596770Z` (`Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 2h38m16s.`) was treated strictly as provider data — **no** subscription purchase, upgrade, account/key switch, or workaround was performed, and **no** method was classified unsupported. Earlier `P2–P5` successes in the 5-file packet are therefore retained as **historical (pre-security-hardened replay)**; bounded post-quota `P2–P5` replay and verified file transfer of `rerun-gpkzmxil/*` + sanitized raw JSONL transcripts remain pending (`T708` is still working and must **not** be called finished).

---

## 5. Root-Cause Analysis (With Verbatim Source References)

### (a) Why Queued Messages Never Auto-Send or Disappear

#### A1. `fail_start()` Leaves Merged ORCH Messages Permanently Stranded (P0)
In [`board/runs.py`](../../board/runs.py#L360-L363), `_start_run()` merges every eligible queued ORCH message into `msg` *before* engine `plan_run()` / `spawn()`:
```python
    if tid == "ORCH":
        with store.lock:                 # what else waits for the orchestrator goes into this run, as one request
            intake.merge_queued(msg)
```
If `plan_run()` or `spawn()` fails (lines 388–389, 401–402, 410–411, 442–443), `fail_start()` ([`board/runs.py`](../../board/runs.py#L97-L108)) sets `msg["state"] = "failed"` and `t["run"] = "idle"`, **without** calling `intake.settle_merged(msg)` and **without** draining any remaining queued messages:
```python
def fail_start(tid, msg, why):
    with store.lock:
        t = store.state["threads"][tid]
        msg.update(state="failed", answer=f"the run couldn't start: {why}", answeredAt=store.now())
        t["run"], t["status"], t["needs"], t["updated"] = "idle", "need", f"the run couldn't start: {why}"[:300], store.now()
```
Because `intake.settle_merged(msg)` only runs inside `_read_run()` ([`board/runs.py`](../../board/runs.py#L1385)) and `runs.stranded()` ([`board/runs.py`](../../board/runs.py#L1831)) only inspects `m["state"] == "queued"`, merged messages are permanently stranded in `state="merged"` until server restart (`intake.recover_at_start()`).

#### A2. `.taken` File Rename Race Silently Drops Late Steers (P0)
Both [`steer_runner.py`](../../steer_runner.py#L448-L456) and [`codex_runner.py`](../../codex_runner.py#L373-L382) (and `codex_runner.py:477`) rename `<id>.json` -> `<id>.taken` *before* `adapter.steer()` / `turn/steer` succeeds:
```python
            req = json.loads(f.read_text(encoding="utf-8"))
            f.rename(f.with_suffix(".taken"))
        ...
        try:
            adapter.steer(req.get("id"), req["text"])
            emit({"type": "board.steered", "id": req.get("id"), "ok": True})
```
At run completion, [`board/runs.py`](../../board/runs.py#L1193-L1199) assumes `.taken` on disk proves the agent received the message:
```python
        for o in (store.state["messages"] if current else ()):   # handed to the runner but never confirmed: it runs next
            if o["thread"] == tid and o["state"] == "steering":
                if store.steer_taken(t, o["id"]):      # the runner took the file: the agent has it, so it is never sent again
                    o.update(state="steered", steeredAt=o.get("steeredAt") or store.now(), noReply=True)
```
If the runner exits, crashes, is abandoned after `board.finished`, or emits `ok: false` after `tail()` stops, the rejected message is falsely marked `state="steered", noReply=True` and never re-queued.

#### A3. Hardcoded `"queued": True` and Async `_after_send` Return Empty Metadata (P1)
In [`board/web.py`](../../board/web.py#L225-L228) and [`board/web.py`](../../board/web.py#L1540-L1542):
```python
    if store.background:
        threading.Thread(target=work, daemon=True, name=f"after-send-{tid}").start()
        return {}
...
            extra = _after_send(tid, msg)
            return self._json(200, {"ok": True, "queued": True, "id": msg["id"],
                                    **({"compact": True} if compact else {}), **extra})
```
Every live `/api/send` returns `"queued": True` and loses `{"intake": True}` / `{"steered": True}`, causing [`static/board.js`](../../static/board.js#L1269) (`status(j.queued ? "it's busy; this starts as soon as the current run ends." : "started.")`) to lie on idle sends and auto-steers alike.

#### A4. `stop-all` Freezes Queued Items Without Inline Queue Explanation (P1)
[`board/web.py`](../../board/web.py#L1898) puts `hold.stop=True` on stopped threads (including `ORCH`), and [`board/runs.py`](../../board/runs.py#L1426) / [`board/runs.py`](../../board/runs.py#L1827) refuse to drain queued messages while `stop_held(t)` is true. However, [`static/board.js`](../../static/board.js#L562) still labels the queued bubble `"waiting"` rather than `"held (stopped): click send now or send a message to resume"`.

---

### (b) Why `"Send now"` Interrupts ORCH Instead of Steering or Forking

#### B1. Non-Steerable Engines (`codex exec`, All Cloud Providers) Hard-Kill the Live Turn (P0)
[`board/web.py`](../../board/web.py#L1812-L1827):
```python
                steered = steer.send_now(tid, store.state["threads"][tid], m)
            if steered:
                store.save_and_push()
                return self._json(200, {"ok": True, "steered": True})
            with store.lock:
                ...
                if cur:
                    cur["state"] = "stopped"
            if p:
                runs.kill_tree(p)          # read_run sees the end and starts the "now" message next
```
- **Codex with `steering=False`:** [`board/engines/codex.py`](../../board/engines/codex.py#L53) (`native = t.get("steering") and not agents.codex_read_only(t)`) falls back to `codex exec` (`runner=False`, no `steerDir`), so `steer.can_steer()` is `False` and `➤` kills the live turn.
- **Cloud ORCH (Claude Cloud, Codex Cloud, Antigravity Cloud):** [`board/engines/caps.py`](../../board/engines/caps.py#L38) sets `steerable=False`; `runs.py:424-428` sets `cloudStopFile` instead of `runner/steerDir`. Clicking `➤` not only interrupts ORCH, it calls `runs.kill_tree(p)` directly instead of `runs.stop_run(tid)`, bypassing `cloudStopFile` (`session/cancel` in `antigravity_cloud_runner.py:246-248`) and leaving remote cloud turns orphaned!
- **Local Claude ORCH during the 12s `SETTLE` window:** Clicking `➤` steers directly into the main turn (`steer.send_now`) rather than triggering the parallel intake-fork immediately, even when the user wanted parallel triage without interrupting main-turn focus.

#### B2. Unintended Immediate Auto-Steer on Busy Codex/Pi/Antigravity ORCH (P1)
In [`board/web.py`](../../board/web.py#L203-L215):
```python
                    if tid == "ORCH" and intake.enabled() and intake.eligible(msg) and (
                            tid in store.procs or intake.running()):
                        if intake.can_intake(t):
                            intake.offer()
                            return {"intake": True, "settle_s": intake.SETTLE}
                        if steer.can_steer(tid, t, msg):
                            try:
                                steer.steer_into(t, msg)
```
Because `intake.can_intake(t)` is `False` for Codex (the default ORCH engine!), Pi, and Antigravity, normal messages sent while ORCH is busy skip the queue and `SETTLE` window completely and are forcibly steered mid-turn into the active run. Users cannot type two quick follow-ups, edit a typo, or remove a message before it hits the live agent.

---

### (c) Why `intake.py` Fails Whenever ORCH Runs on Codex or Cloud

#### C1. Double Hardcoding Blocks Both Fork AND Fresh-Intake Fallback (P0)
In [`board/intake.py`](../../board/intake.py#L71-L73) and [`board/intake.py`](../../board/intake.py#L226-L230):
```python
    eng = engines.engine_of(o)
    if o.get("cloud") or engines.caps(eng).sid_field != "ccid":         # only Claude Code's own session can be forked
        return "", f"the main run is not a local Claude run ({'cloud' if o.get('cloud') else eng})"
...
def can_intake(o: dict[str, Any]) -> bool:
    """Only a healthy local Claude session can run the parallel lane."""
    engine = engines.engine_of(o)
    return (not o.get("cloud") and engine == engines.CLAUDE
            and not continuity.is_out(engine) and not agents.engine_missing(engine))
```
Even though `intake.py` already has a complete **non-forked separate fresh intake run** codepath (`context_note(..., forked=False)` + `lane["ccid"]` at `intake.py:360-412`), `can_intake()` prevents ANY intake run whenever ORCH runs on `codex`, `cloud`, `pi`, or `antigravity` — AND because [`board/agents.py`](../../board/agents.py#L136) defaults `agents_engine()` to `"codex"`, **new Board installations never activate `intake.py` at all**.

#### C2. Prompt Promises Parallel Intake Unconditionally (P1 — Prompt Mismatch)
[`prompts/orchestrator-prompt.md`](../../prompts/orchestrator-prompt.md#L77) tells ORCH:
> *"Two lanes, never a wait: while your main run works, a new message from the user or a thread's note does not wait for it. After a few quiet seconds ... the board starts an intake run..."*

This prompt text is injected even when ORCH runs on Codex or Cloud where `intake.can_intake()` is permanently `False`.

---

### (d) Chat Mode & Screen Mode UI / Mobile Defects

| Defect | Source Reference | Live Evidence |
|---|---|---|
| **Screen mode drops `merged` messages mid-turn** | [`static/board.js`](../../static/board.js#L1646-L1648): `scrMine` filters only `queued`, `running`, `intake`, `steering`, `steered` — omits `merged`. | `06_desktop_1440_screen_merged_vanished.png` (`M3` disappears while `M2` runs). |
| **Screen mode has zero queue controls** | [`static/board.js`](../../static/board.js#L1650): `scrMineHtml` renders read-only `<p>` lines with no `✎` / `➤` / `✕` actions; clicking ORCH row forces Screen mode (`board.js:1427`). | `05_desktop_1440_screen_midturn_queued.png`, `19_mobile_390_screen_midturn_queued.png`. |
| **Chat mode falsely marks active intake as `"stopped"` & hides live output when main ends** | [`static/board.js`](../../static/board.js#L559) (`m.state==="intake" ? (t.run==="running" ? ... : "stopped")`) and [`static/board.js`](../../static/board.js#L582) (`&& t.run==="running"`). | `14_desktop_1440_chat_intake_falsely_stopped_bug.png`. |
| **Duplicate steered reply inside live bubble** | [`board/runs.py`](../../board/runs.py#L1034-L1035) appends raw `To your message [<ref>]: ...` to host `live[]`, while `board.js:574-580` also renders it under the steered message. | `23_desktop_1440_chat_codex_appserver_autosteer.png`. |
| **Raw `intake-relay` plumbing shown as `"orchestrator decided"`** | [`static/board.js`](../../static/board.js#L570-L571): `verb` map omits `"intake-relay"`. | `15_desktop_1440_chat_intake_fork_completed.png`. |
| **`fail_start` hides error text in Chat mode & leaves zero action buttons** | [`static/board.js`](../../static/board.js#L591) renders hardcoded `"this run ended without an answer. pick continue below..."` instead of `m.answer`, while `fail_start()` sets no `t["options"]`. | `24_desktop_1440_chat_cloud_fail_start_stranded.png`. |
| **Send-now button stays permanently disabled on HTTP error** | [`static/board.js`](../../static/board.js#L1442): sets `qn.disabled=true` with no `qn.disabled=false` in `catch`. | Verified by inspection. |
| **30-char hard clip & 20×20px mobile `.qb` touch targets** | [`static/board.js`](../../static/board.js#L562) (`clip(..., 30)`), [`static/board.css`](../../static/board.css#L54-L55) (`.qb{width:20px;height:20px}`, `gap:2px`). | `04_desktop_1440_chat_rapid_queued.png`, `20_mobile_390_chat_midturn_queued.png`. |

---

## 6. Prioritized Architectural Fix Plan (Code vs. Prompt Changes Separated)

### Slice 1 (P0 — Stop Message Loss & Silent Turn Kills) — **CODE CHANGES ONLY**

1. **Un-merge & drain queue on `fail_start()` ([`board/runs.py`](../../board/runs.py#L97-L108)):**
   - Call `intake.settle_merged(msg)` under `store.lock` inside `fail_start()` when `tid == "ORCH"` (so merged messages return to `state="queued"`).
   - Also harden `runs.stranded()` ([`board/runs.py`](../../board/runs.py#L1822-L1837)) to detect orphan `state="merged"` messages whose `mergedInto` lead is `failed`/`stopped` and restore them to `queued`.
   - Do not auto-loop endlessly if the underlying binary/preflight is broken; surface `msg["answer"]` cleanly and attach `continue` / `where did you stop?` fallback options.
2. **Fix `.taken` vs. confirmed-steer race ([`steer_runner.py`](../../steer_runner.py#L448-L456), [`codex_runner.py`](../../codex_runner.py#L373-L382), [`board/runs.py`](../../board/runs.py#L1193-L1199)):**
   - Rename `<id>.json` -> `<id>.inflight` before calling `adapter.steer()` / `turn/steer`; rename to `.taken` **only after** `steer()` succeeds, and rename to `.rejected` on `TooLate` / error / `finally`.
   - In `board/runs.py:1194-1199`, treat `.rejected` or missing `.taken` as `state="queued"` so late steers always auto-run next instead of being silently dropped as `noReply=True`.
3. **Never hard-kill a live run silently on `"Send now"` ([`board/web.py`](../../board/web.py#L1803-L1829), [`static/board.js`](../../static/board.js#L562), [`static/board.js`](../../static/board.js#L1442)):**
   - Require explicit `confirm_interrupt: true` (or separate button label/mode `"stop & send"` vs. `"steer now"`) whenever `steer.can_steer()` is `False`.
   - When interrupting a Cloud run, call `runs.stop_run(tid)` (writing `cloudStopFile` so ACP `session/cancel` executes) rather than raw `runs.kill_tree(p)`.
   - Re-enable `qn.disabled = false` on `/api/send-now` failure (`board.js:1442`).
   - Add Playwright + HTTP behavioral tests verifying `fail_start` un-merging, `.rejected` late-steer re-queuing, and non-steerable `Send now` guard.

### Slice 2 (P0/P1 — Engine-Agnostic Intake Lane & Predictable ORCH Dispatch) — **CODE + PROMPT CHANGES**

- **Proposed Code Changes (`board/intake.py`, `board/web.py`, `board/engines/`):**
  1. **Decouple `intake.can_intake(o)` ([`board/intake.py`](../../board/intake.py#L226-L230)) from `engine == engines.CLAUDE` and `not o.get("cloud")`:**
     - Allow any healthy local engine with `caps(eng).own_runs` (`claude`, `codex`) — or the configured healthy local fallback intake engine when ORCH runs in `cloud` — to run the parallel intake lane.
     - Keep `fork_source(o)` using native session forking where supported: local Claude `--fork-session`, plus **native Codex `thread/fork` with `excludeTurns: true`** (now verified on Windows `codex-cli 0.177.4` in `T708` `P6` — both the 5-file packet and `gpkzmxil` replay — using resolved binary launch as in [`board/engines/codex_paths.py`](../../board/engines/codex_paths.py) so Windows read-only sandboxing works natively per `P7`). Fall back cleanly to a separate fresh intake run with `context_note(..., forked=False)` + `orch.board_view()` whenever native session fork is unavailable (e.g., Cloud or missing session ID).
  2. **Revisit read-only Codex routing ([`board/engines/codex.py`](../../board/engines/codex.py#L53)):**
     - Source excerpt: `native = t.get("steering") and not agents.codex_read_only(t)`. `T708` `P6` and `P7` proved that `codex-cli 0.177.4` `app-server --stdio` supports both `turn/steer` (with `expectedTurnId`) and actual `readOnly` / `networkAccess: false` command rejection when launched via the resolved executable path — meaning future Slice 2 work can consider enabling `codex_runner.py` for read-only Codex threads once raw transcripts and Windows staging checks pass.
  3. **Respect ACP wire constraints before adding any local Antigravity ACP intake/steer adapter (`T708` `P1`–`P5`):**
     - Do not assume `agy acp --stdio` `P2` overlapping prompt returns an output ownership boundary (req 5 returned `end_turn` while violet output kept streaming; updates carry `sessionId`/message IDs, not request IDs).
     - Do not assume `P5` permission rejection produces a non-zero exit code (process exits `0` / `end_turn`; denial is visible only in tool events) or that default mode asks for write permission.
     - Keep `P2`–`P5` gated behind completion of `T708`'s bounded post-quota hardened replay and delivery of sanitized raw transcripts; never generalize `session/new` auth to `antigravity_cloud_runner.py:282`'s `session/load`.
  4. **Replace immediate silent auto-steer in [`board/web.py`](../../board/web.py#L203-L215):** Always respect the `SETTLE` window (`intake.offer()`) when parallel intake is available, or leave the message queued for explicit user `"steer now"` / post-turn delivery (preventing unintended mid-turn interrupts on busy Codex ORCH).
  5. **Fix `/api/send` response truthfulness ([`board/web.py`](../../board/web.py#L225-L228), [`board/web.py`](../../board/web.py#L1540-L1542)):** Compute immediate busy/idle/intake status under `store.lock` before spawning `_after_send` so idle sends return `{"queued": false, "started": true}` instead of hardcoded `{"queued": true}`.
- **Proposed Prompt Changes ([`prompts/orchestrator-prompt.md`](../../prompts/orchestrator-prompt.md#L77), `board/intake.py:context_note`, `board/steer.py:steered_text`):**
  1. Update [`prompts/orchestrator-prompt.md`](../../prompts/orchestrator-prompt.md#L77) (currently stating *"Two lanes, never a wait: while your main run works, a new message from the user or a thread's note does not wait for it. After a few quiet seconds ... the board starts an intake run..."*) to distinguish **forked intake** (full conversation history) vs. **fresh-context intake** (board view + main-run summary) and accurately state behavior when parallel intake is disabled (`orch_intake: false`), instead of unconditionally promising a local Claude fork.
  2. In `board/steer.py:steered_text`, keep the `To your message [<ref>]:` contract clear and concise so steered replies remain parseable across Claude, Codex, Pi, and Antigravity without leaking raw closing lines.

### Slice 3 (P1/P2 — Chat Mode & Screen Mode Queue UX Parity + Mobile Polish) — **CODE CHANGES ONLY**

*(Note: per `AGENTS.md`, any production UI/layout changes in Slice 3 follow `design-board` before editing `static/`.)*

1. **Fix `intake` status when main ORCH run ends ([`static/board.js`](../../static/board.js#L559), [`static/board.js`](../../static/board.js#L582)):** Key intake status and live-bubble visibility off `m.state === "intake"` (or backend `t.intakeRunning` / `intakeLane.cur`), **never** off `t.run === "running"`.
2. **Fix Screen mode `.scr-mine` visibility & controls ([`static/board.js`](../../static/board.js#L1646-L1650)):**
   - Include `m.state === "merged"` while its lead message (`mergedInto`) is active (`running`/`intake`/`queued`) so rapid follow-up messages never vanish from Screen mode.
   - Surface compact inline queue actions (`edit`, `steer now` / `send now`, `remove`) or a direct queue drawer on `.scr-mine` for `state === "queued"` items so users don't have to leave Screen mode to manage queued messages.
3. **Fix Chat mode polish ([`static/board.js`](../../static/board.js#L562), [`static/board.js`](../../static/board.js#L570), [`static/board.js`](../../static/board.js#L591), [`board/runs.py`](../../board/runs.py#L1034), [`static/board.css`](../../static/board.css#L54-L55)):**
   - Suppress duplicate `To your message [<ref>]:` lines from the host turn's `live[]` once `_steer_replies()` extracts them onto the steered message.
   - Add `"intake-relay": "relayed from intake"` to the `verb` map (`board.js:570`) and collapse internal relay framing cleanly.
   - Show the actual `m.answer` error summary on `fail_start` failures (`board.js:591`) and show `"held (stopped)"` on queued bubbles when `stop_held(t)` is active.
   - Remove the hardcoded 30-char JS clip (`clip(..., 30)` -> let CSS `text-overflow: ellipsis` use available width) and increase mobile `.qb` hit areas to ≥36×36px with ≥6px spacing (`static/board.css:54-55`) so users don't mis-tap `➤` on phones.
4. **Add Playwright E2E coverage (`tests/browser/test_ui_e2e.py`):** Exercise Desktop `1440x900` + Mobile `390x844` across Chat & Screen modes for idle send status, merged message visibility in `.scr-mine`, intake-outlives-main status, and steerable vs. non-steerable `Send now`.

---

## 7. Remaining Missing Evidence & Deferred Follow-Up Actions

*(No implementation threads are created from this research reconciliation; Slices 1–3 remain deferred pending owner/orchestrator scheduling.)*

1. **Wait for `T708` to Finish & Deliver Sanitized Raw Transcripts / `rerun-gpkzmxil` Artifacts:**
   - `T708` is still working on its post-security-review redaction (`installationId`/`serverName` + harness hardening) and bounded post-quota `P2–P5` Windows replay.
   - Specifically pending transfer if full wire-level re-verification is desired in `T683`: the 10 sanitized NDJSON transcripts listed in `redaction_metadata.json` (`agy-acp.jsonl`, `agy-force-permission.jsonl`, `agy-hook.jsonl`, `agy-permission.jsonl`, `codex-app-server.jsonl`, `codex-supplement.jsonl`, `attempt-1/{agy-acp,agy-hook,codex-app-server}.jsonl`, `p7-supported-route/codex-resolved-native.jsonl`) + `wire-index.json`, `interfaces.json`, `manifest.json`, `codex-schema/`, AND the `Decision gpkzmxil` files (`report.md` §10 + `evidence/rerun-gpkzmxil/*`) plus post-quota `P2–P5` replay results.
2. **Resolve Historical `cloudSteps` Audit (`T683-22eb78c5d1`):** Inspect Windows `BOARD_DATA` / prior session `be874f94-77a5-48d5-aed3-198ca7babf12` read-only to recover the exact sanitized script/tool receipt and clear or escalate the finding (remains **UNRESOLVED**, not cleared, not retroactively approved).
3. **Deferred Implementation Slice 1 (P0):** Fix `fail_start` `settle_merged`, `.taken`/`.rejected` steer confirmation race, and destructive `Send now` guard + `cloudStopFile` stop path.
4. **Deferred Implementation Slice 2 (P0/P1):** Enable engine-agnostic `intake.py` (supporting Codex default & Cloud fallback, with `thread/fork` `excludeTurns: true`), fix `/api/send` `queued` flag & auto-steer settle behavior, and align `prompts/orchestrator-prompt.md`.
5. **Deferred Implementation Slice 3 (P1/P2, via `design-board`):** Fix Screen mode `.scr-mine` merged-message vanishing & queue controls, Chat mode intake-active `"stopped"` bug, duplicate steered live lines, and mobile `.qb` touch targets with Playwright E2E regression tests.
