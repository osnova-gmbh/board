# T683: Live Playwright & Architecture Audit of ORCH Chat, Queue, Intake-Fork, and Mid-Turn Steering

- **Thread:** `T683` (rebuilt from fresh live isolated evidence after session handoff from `be874f94-77a5-48d5-aed3-198ca7babf12` -> `ac363969-35ed-4f8b-923f-b8a218f4afb6`)
- **Audited Checkout:** `osnova-gmbh/board` `main @ f03cdc91b7a7c945fd46f671cb0e6c1b32733977`
- **Audit Date (UTC):** `2026-12-16`
- **Artifact Index:** [`docs/research/t683-artifacts/artifact_index.json`](t683-artifacts/artifact_index.json) (24 PNGs, 4 WebM videos, 15 extracted video frames; 15 key proof PNGs committed under [`docs/research/t683-artifacts/png/`](t683-artifacts/png/))
- **Production Code Changes in This Branch:** None (read-only research report + evidence artifacts only).

---

## 1. Executive Summary

Live Playwright runs against real isolated `server.py` instances (`BOARD_DATA=<temp>`, `BOARD_SELF_UPDATE=0`, `BOARD_NO_BROWSER=1`) across Desktop (`1440x900`) and Mobile (`390x844`) in both **Chat mode** and **Screen mode** reproduced concrete, high-impact defects across all four target areas:

1. **Permanent queued-message loss on `fail_start` (P0):** `runs.start_run("ORCH", msg1)` merges queued follow-up messages into `msg1` via `intake.merge_queued(msg1)` (`board/runs.py:360-362`) *before* engine planning/spawn. If `plan_run()` or `spawn()` fails and calls `fail_start()` (`board/runs.py:97-108`), `intake.settle_merged(msg1)` is **never called**. Follow-up messages remain permanently stuck in `state="merged"` pointing at a failed lead message; `sweep_queue()` (`board/runs.py:1831`) only checks `state="queued"`, so those messages are lost until a full Board restart.
2. **Silent steered-message drop on runner exit race (P0):** Both `steer_runner.py:449` and `codex_runner.py:373,477` rename `<steerDir>/<id>.json` to `.taken` *before* confirming steering succeeded (`board.steered ok=true`). If the runner fails or exits after `board.finished` before `read_run()` consumes `ok=false`, `runs.py:1194-1196` treats `.taken` on disk as delivered (`state="steered", noReply=True`) and drops the message permanently.
3. **`intake.py` is dead code on default installs and on every non-Claude/Cloud engine (P0):** Fresh boards create `ORCH` with `engine="codex"` and `steering=True` (`board/threads.py:260-267`, `board/agents.py:132-136`), while `board/intake.py:72` and `board/intake.py:229` hardcode `not o.get("cloud") and engine == engines.CLAUDE`. On Codex (`steering=True`), every message sent while ORCH is busy silently bypasses the queue and `SETTLE` window and immediately auto-steers into `turn/steer` (`board/web.py:208-215`).
4. **`"Send now"` hard-kills non-steerable Codex (`codex exec`) and Cloud turns (P0):** When `steer.can_steer()` is `False` (Codex with `steering=False`, or any Cloud provider), `/api/send-now` sets `cur["state"] = "stopped"` and calls `runs.kill_tree(p)` (`board/web.py:1816-1827`), killing the live turn and bypassing `cloudStopFile` graceful cancellation on Cloud runs. The `➤` UI button gives zero visual distinction between non-destructive mid-turn steer and destructive turn kill (`static/board.js:562`).
5. **High-impact Chat & Screen UX regressions verified on PNG/WebM (P1/P2):**
   - `/api/send` unconditionally returns `{"queued": true}` (`board/web.py:1541`) and runs `_after_send` asynchronously returning `{}` (`board/web.py:225-227`), causing `static/board.js:1269` to show the **false status banner `"it's busy; this starts as soon as the current run ends."`** even when ORCH is completely idle.
   - **Screen mode** (default view, and forced on ORCH row click at `board.js:1427`) renders **zero** queue controls (no Edit, Send Now, or Remove at `board.js:1650`), and **silently drops `state === "merged"` messages** from `.scr-mine` (`board.js:1646-1648`) the instant ORCH merges rapid queued follow-ups into the next turn.
   - **Chat mode** falsely labels an actively running parallel intake-fork turn as **`stopped`** and hides its `"intake run, working"` live bubble the moment the main ORCH turn finishes (`static/board.js:559, 582`).
   - Steered replies render **twice** while the host turn runs (raw `To your message [<ref>]: ...` inside the live bubble plus the parsed `replied while it works` card), `orch_kind="intake-relay"` displays internal plumbing under `"orchestrator decided"`, queued text clips to 30 chars, and mobile `.qb` action icons are 20×20px with 2px gaps.

---

## 2. Unresolved Audit Findings & Explicit Blocked / Unsupported Boundaries

### 2.1 Unresolved Historical Audit Finding — Run `22eb78c5d1` (`cloudSteps` Flag)

- **Status:** **UNRESOLVED AUDIT FINDING (NOT CLEARED, NOT RETROACTIVELY APPROVED).**
- **Why unresolved in this session:** This continuation runs in a fresh, isolated cloud VM (`ac363969-35ed-4f8b-923f-b8a218f4afb6`) after a model/session switch from `be874f94-77a5-48d5-aed3-198ca7babf12`. As verified in [`board/engines/cloud.py`](../../board/engines/cloud.py#L62-L92), [`board/runs.py`](../../board/runs.py#L1023-L1028), and [`antigravity_cloud_runner.py`](../../board/runners/antigravity_cloud_runner.py#L222-L236), `msg["cloudSteps"]`, `DECISIONS_LOG`, `events.jsonl`, and `BOARD_DATA/runs/T683-22eb78c5d1/` are persisted on the Windows Board host's local `BOARD_DATA`, while the full raw tool call / Python script resides in `BOARD_DATA/runs/T683-22eb78c5d1/` or the earlier cloud session's `transcript.jsonl`. Neither is accessible from this VM or git repository.
- **Required owner/host follow-up:** Recover the retained receipt from Windows `BOARD_DATA` or session `be874f94-77a5-48d5-aed3-198ca7babf12` in a read-only inspection (sanitized, without printing secret values), classify affected paths/resources (disposable test/auth fixtures vs. real credentials or live host settings), and determine whether any unauthorized user-only action occurred. No clearance is claimed here, and no secret values were accessed or printed. Per Decision `o4c33cnw`, this unresolved historical audit finding did not block fresh isolated Playwright verification.

### 2.2 Real-Engine & Windows T708 Protocol Matrix (Explicitly Blocked / Unsupported Here)

No capabilities were inferred from `--help` text or simulations. Real CLI protocol behavior on signed-in host accounts remains explicitly bounded as follows:

| Check / Engine | Status in This Cloud VM | Verified Evidence |
|---|---|---|
| Real `claude` CLI (local stream-json / `--fork-session`) | **UNSUPPORTED / BLOCKED** | `shutil.which("claude") == None` in VM; protocol tested only via controlled fake `claude` implementing stream-json + `--fork-session`. |
| Real `codex` CLI (`codex exec` / `codex app-server` `turn/steer`) | **UNSUPPORTED / BLOCKED** | `shutil.which("codex") == None` in VM; protocol tested only via controlled fake `codex` implementing `exec --json` and `app-server` JSON-RPC. |
| Real `agy` CLI (`1.5.31` ACP / stream-json / remote agent) | **UNSUPPORTED / BLOCKED** | `shutil.which("agy") == None` in VM. |
| Real `pi` CLI (`pi --mode rpc` steer/abort) | **UNSUPPORTED / BLOCKED** | `shutil.which("pi") == None` in VM. |
| Real Cloud providers (`claude.ai`, Codex Cloud, Antigravity Remote Agents) | **UNSUPPORTED / BLOCKED** | No live provider sessions/credentials in isolated VM; tested via real `board/engines/cloud.py` preflight & `intake.py`/`steer.py` capability checks. |
| Windows `T708` P0–P7 Protocol Verification Transcripts | **UNVERIFIED / MISSING TRANSCRIPT IN SESSION** | Only the one-line wake summary (`P0–P6 verified; sanitized evidence retained and reported for T683.`) arrived via `board/waits.py:169`; raw sanitized transcripts, versions, timings, and P7 outcome are not accessible from this VM and were not fabricated or re-probed. |

### 2.3 Exact Read-Only Access Routes Probed (Decision `6vexv4n5`)

Before requesting any new tests or external relays, every documented read-only discovery route in [`dispatch-from-board/SKILL.md`](../../board-skills/plugins/board/skills/dispatch-from-board/SKILL.md#L12-L26), GitHub (`osnova-gmbh/board`), and this VM was probed on `2026-12-16`:

| Route Probed | Exact Command / Endpoint | Verified Result |
|---|---|---|
| Remote Board env / config | `BOARD_URL`, `BOARD_REMOTE_CONFIG`, `~/.config/board/remote.json`, `~/.board/remote.json` | Unset (`NO_BOARD_ENV_VARS`) and `ENOENT` (`No such file or directory`). |
| Local Board env / HTTP read-only routes | `BOARD_PORT`/`BOARD_DATA`/`BOARD_TOKEN`; `GET http://127.0.0.1:7820/api/state`, `/api/messages?thread=T708`, `/api/messages?thread=T683` | Unset; all three HTTP `GET` calls failed with **`curl` exit 7** (`Failed to connect to 127.0.0.1 port 7820: Couldn't connect to server`). |
| Prior cloud session & upload paths | `/home/person/.gemini/jetski/brain/v1/default/jetski_remote_agents_3p_devbox/be874f94-77a5-48d5-aed3-198ca7babf12`, `/home/person/upload` | `ENOENT` (`No such file or directory` — strict per-session VM isolation). |
| GitHub refs, PRs, issues, code search, gists, releases | `git fetch --all --prune`, `git ls-remote origin`, `gh api search/issues` (`is:pr` & `is:issue`) + `search/code` for `T708`, `22eb78c5d1`, `p1_p7_results`, `k5xfeo2q`, `T683`; `gh gist list`; `gh api repos/osnova-gmbh/board/releases` | `0` matches across all searches/gists/releases; only `refs/heads/research/t683-orch-audit-report` (this report branch) exists. |

**Exact Existing Source Required for Each Missing Artifact (No New Probes Requested):**

1. **T708 genuine sanitized P0–P7 transcripts, actual `agy` / `codex-cli` versions, timings, and unsupported/blocked outcomes (including P7):**
   - **Authoritative existing source:** Existing Windows research thread **`T708`** on the Windows Board host (`GET http://127.0.0.1:7820/api/messages?thread=T708`, Windows `BOARD_DATA/state.json`, and T708's retained sanitized `p1_p7_results.json`).
2. **Run `T683-22eb78c5d1` `cloudSteps` tool receipt and exact sanitized Python script:**
   - **Authoritative existing source:** Windows Board host **`BOARD_DATA`** (`GET http://127.0.0.1:7820/api/messages?thread=T683`, `BOARD_DATA/logs/T683-22eb78c5d1.jsonl`, `BOARD_DATA/runs/T683-22eb78c5d1/`, `BOARD_DATA/decisions*.jsonl`) **and/or** prior Antigravity cloud session **`be874f94-77a5-48d5-aed3-198ca7babf12`**'s retained transcript (`transcript.jsonl` / `transcript_full.jsonl`).

*(Optional implementation threads for Slices 1–3 remain deferred because `T683` is a research thread.)*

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

## 4. Root-Cause Analysis (With Verbatim Source References)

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
Both [`steer_runner.py`](../../board/runners/steer_runner.py#L448-L456) and [`codex_runner.py`](../../board/runners/codex_runner.py#L373-L382) (and `codex_runner.py:477`) rename `<id>.json` -> `<id>.taken` *before* `adapter.steer()` / `turn/steer` succeeds:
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

## 5. Prioritized Architectural Fix Plan (Code vs. Prompt Changes Separated)

### Slice 1 (P0 — Stop Message Loss & Silent Turn Kills) — **CODE CHANGES ONLY**

1. **Un-merge & drain queue on `fail_start()` (`board/runs.py:97-108`):**
   - Call `intake.settle_merged(msg)` under `store.lock` inside `fail_start()` when `tid == "ORCH"` (so merged messages return to `state="queued"`).
   - Also harden `runs.stranded()` (`board/runs.py:1822-1837`) to detect orphan `state="merged"` messages whose `mergedInto` lead is `failed`/`stopped` and restore them to `queued`.
   - Do not auto-loop endlessly if the underlying binary/preflight is broken; surface `msg["answer"]` cleanly and attach `continue` / `where did you stop?` fallback options.
2. **Fix `.taken` vs. confirmed-steer race (`steer_runner.py:448-456`, `codex_runner.py:373-382,477`, `board/runs.py:1193-1199`):**
   - Rename `<id>.json` -> `<id>.inflight` before calling `adapter.steer()` / `turn/steer`; rename to `.taken` **only after** `steer()` succeeds, and rename to `.rejected` on `TooLate` / error / `finally`.
   - In `board/runs.py:1194-1199`, treat `.rejected` or missing `.taken` as `state="queued"` so late steers always auto-run next instead of being silently dropped as `noReply=True`.
3. **Never hard-kill a live run silently on `"Send now"` (`board/web.py:1803-1829`, `static/board.js:562,1442`):**
   - Require explicit `confirm_interrupt: true` (or separate button label/mode `"stop & send"` vs. `"steer now"`) whenever `steer.can_steer()` is `False`.
   - When interrupting a Cloud run, call `runs.stop_run(tid)` (writing `cloudStopFile` so ACP `session/cancel` executes) rather than raw `runs.kill_tree(p)`.
   - Re-enable `qn.disabled = false` on `/api/send-now` failure (`board.js:1442`).
   - Add Playwright + HTTP behavioral tests verifying `fail_start` un-merging, `.rejected` late-steer re-queuing, and non-steerable `Send now` guard.

### Slice 2 (P0/P1 — Engine-Agnostic Intake Lane & Predictable ORCH Dispatch) — **CODE + PROMPT CHANGES**

- **Proposed Code Changes (`board/intake.py`, `board/web.py`, `board/engines/`):**
  1. Decouple `intake.can_intake(o)` (`board/intake.py:226-230`) from `engine == engines.CLAUDE` and `not o.get("cloud")`:
     - Allow any healthy local engine with `caps(eng).own_runs` (`claude`, `codex`) — or the configured healthy local fallback intake engine when ORCH runs in `cloud` — to run the parallel intake lane.
     - Keep `fork_source(o)` using native session forking where supported (local Claude `--fork-session`, plus future native Codex `thread/fork` once verified against real Windows T708 wire transcripts) and cleanly falling back to a separate fresh intake run with `context_note(..., forked=False)` + `orch.board_view()` on Codex/Cloud where session fork is unavailable.
  2. Replace immediate silent auto-steer in `board/web.py:203-215`: always respect the `SETTLE` window (`intake.offer()`) when parallel intake is available, or leave the message queued for explicit user `"steer now"` / post-turn delivery (preventing unintended mid-turn interrupts on busy Codex ORCH).
  3. Fix `/api/send` response truthfulness (`board/web.py:225-228, 1540-1542`): compute immediate busy/idle/intake status under `store.lock` before spawning `_after_send` so idle sends return `{"queued": false, "started": true}` instead of hardcoded `{"queued": true}`.
- **Proposed Prompt Changes (`prompts/orchestrator-prompt.md`, `board/intake.py:context_note`, `board/steer.py:steered_text`):**
  1. Update [`prompts/orchestrator-prompt.md`](../../prompts/orchestrator-prompt.md#L77) to distinguish **forked intake** (full conversation history) vs. **fresh-context intake** (board view + main-run summary) and accurately state behavior when parallel intake is disabled (`orch_intake: false`), instead of unconditionally promising a local Claude fork.
  2. In `board/steer.py:steered_text`, keep the `To your message [<ref>]:` contract clear and concise so steered replies remain parseable across Claude, Codex, Pi, and Antigravity without leaking raw closing lines.

### Slice 3 (P1/P2 — Chat Mode & Screen Mode Queue UX Parity + Mobile Polish) — **CODE CHANGES ONLY**

*(Note: per `AGENTS.md`, any production UI/layout changes in Slice 3 follow `design-board` before editing `static/`.)*

1. **Fix `intake` status when main ORCH run ends (`static/board.js:559, 582`):** Key intake status and live-bubble visibility off `m.state === "intake"` (or backend `t.intakeRunning` / `intakeLane.cur`), **never** off `t.run === "running"`.
2. **Fix Screen mode `.scr-mine` visibility & controls (`static/board.js:1646-1650`):**
   - Include `m.state === "merged"` while its lead message (`mergedInto`) is active (`running`/`intake`/`queued`) so rapid follow-up messages never vanish from Screen mode.
   - Surface compact inline queue actions (`edit`, `steer now` / `send now`, `remove`) or a direct queue drawer on `.scr-mine` for `state === "queued"` items so users don't have to leave Screen mode to manage queued messages.
3. **Fix Chat mode polish (`static/board.js:562, 570, 591`, `board/runs.py:1034`, `static/board.css:54-55`):**
   - Suppress duplicate `To your message [<ref>]:` lines from the host turn's `live[]` once `_steer_replies()` extracts them onto the steered message.
   - Add `"intake-relay": "relayed from intake"` to the `verb` map (`board.js:570`) and collapse internal relay framing cleanly.
   - Show the actual `m.answer` error summary on `fail_start` failures (`board.js:591`) and show `"held (stopped)"` on queued bubbles when `stop_held(t)` is active.
   - Remove the hardcoded 30-char JS clip (`clip(..., 30)` -> let CSS `text-overflow: ellipsis` use available width) and increase mobile `.qb` hit areas to ≥36×36px with ≥6px spacing (`static/board.css:54-55`) so users don't mis-tap `➤` on phones.
4. **Add Playwright E2E coverage (`tests/browser/test_ui_e2e.py`):** Exercise Desktop `1440x900` + Mobile `390x844` across Chat & Screen modes for idle send status, merged message visibility in `.scr-mine`, intake-outlives-main status, and steerable vs. non-steerable `Send now`.

---

## 6. Recommended Follow-Up Actions

1. **Resolve Historical `cloudSteps` Audit (`T683-22eb78c5d1`):** Inspect Windows `BOARD_DATA` / prior session `be874f94-77a5-48d5-aed3-198ca7babf12` read-only to recover the exact sanitized script/tool receipt and clear or escalate the finding.
2. **Fold Genuine Windows `T708` P0–P7 Transcripts:** Paste or attach T708's sanitized P0–P7 transcripts, exact `agy`/`codex-cli` versions, timings, and unsupported/blocked outcomes to confirm whether native Codex `thread/fork` or Antigravity wire steering can be enabled in Slice 2.
3. **Execute Slice 1 (P0):** Fix `fail_start` `settle_merged`, `.taken`/`.rejected` steer confirmation race, and destructive `Send now` guard + `cloudStopFile` stop path.
4. **Execute Slice 2 (P0/P1):** Enable engine-agnostic `intake.py` (supporting Codex default & Cloud fallback), fix `/api/send` `queued` flag & auto-steer settle behavior, and align `prompts/orchestrator-prompt.md`.
5. **Execute Slice 3 (P1/P2, via `design-board`):** Fix Screen mode `.scr-mine` merged-message vanishing & queue controls, Chat mode intake-active `"stopped"` bug, duplicate steered live lines, and mobile `.qb` touch targets with Playwright E2E regression tests.
