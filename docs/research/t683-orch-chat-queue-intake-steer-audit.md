> T765 consolidated edition. Sections 1–6 below are the retained historical T683 report,
> unchanged from `a59540284d8c558c031b450523940bade111ddef`. Their present-tense
> access/engine limitations describe that earlier VM, not this integration session.
> The byte-identical [historical original](t683-orch-chat-queue-intake-steer-audit.original.md)
> is preserved separately. Section 7 supersedes the earlier missing-T708-evidence
> status, without upgrading historical trials or clearing the unresolved audit finding.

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

## 7. T765 evidence integration and requirement mapping

### Current evidence and recommendations

Report and test evidence only. No application or prompt changes. Sections 1–6
describe an earlier build. The Windows findings below supersede older access
statements in this section. The [scenario ledger](t683-replay/README.md)
separates controlled S1–S6 runs from authenticated trials.

| Recommendation | Source at PR baseline 0ae4c58a | Evidence and limit |
|---|---|---|
| O1 preserve active work and prioritize one queued request | [web.py](../../board/web.py#L2563) calls `runs.kill_tree(p)`. [intake.py](../../board/intake.py#L265) checks `if not enabled() or not main_busy() or running():`. | [Occupied intake](t683-replay/host/occupied2/timeline.jsonl) ends stopped, answered, queued. Keep monitoring the remote turn until its outcome is known. |
| O2 distinguish steering, fresh intake, waiting and explicit stop | [steer.py](../../board/steer.py#L35) requires `bool(t.get("runner")) and bool(t.get("steerDir"))`. [board.js](../../static/board.js#L2114) uses one `[data-qnow]` handler. | [Local steering](t683-replay/host/codex/end1440.png) answered both messages. The [cloud click](t683-replay/host/occupied2/click.json) returned stopped. |
| O3 share queue actions and expose the reason for waiting | [board.js](../../static/board.js#L2328) renders `class="scr-mine" role="status"` with paragraphs. Chat has `data-qedit`, `data-qnow` and `data-del`. | Compare [Chat](t683-replay/host/occupied2/before1440.png) and [Screen](t683-replay/host/occupied2/before390.png). The [final warning](t683-replay/host/occupied2/settled390.png) coexists with a generic wait message. |
| O4 enlarge phone controls and test wrapping | [board.css](../../static/board.css#L58) sets `.qb{width:20px;height:20px;`. | [Mobile sample](t683-replay/off/observations.json) supplies the baseline. The proposed 36 px is a design target. |
| Describe actual context sharing in the prompt | [Prompt](../../prompts/orchestrator-prompt.md#L79) promises “as a fork of your conversation as it stands”. [intake.py](../../board/intake.py#L74) excludes `o.get("cloud") or engines.caps(eng).sid_field != "ccid"`. | [Cloud events](t683-replay/host/cloud1/events.json) show fresh intake. [Claude events](t683-replay/host/claude/events.json) show the attempted fork and failed fallback. No successful Claude answer was observed. |

**Recovery limits.** None of 197 WebM paths scanned in the Board workspace
matched any of the four original SHA-256 values. The count includes copies.
The scan excluded Git internals, other worktrees, data, dependencies and
type caches and encountered one directory access error. No filename matched
the historical run ID in the scanned paths or local Git path history.
Both expected run directory and log probes returned false at the paths tested.
No unabridged command or result was recovered. This search cannot establish
global absence, a harmless command, or remote cancellation. Keep the four
original recordings and command receipt classified as unavailable. Claude
access worked up to the quota response. No credential change is indicated.

### Windows host supplement, 2026-12-20

Observed on local checkout `d0bf5cff`, separate from the historical runs below.
Two isolated server.py processes used fresh BOARD_DATA, local execution,
intake and fork enabled, CI watching and self-update off. Playwright recorded
1440×900 Chat and 390×844 Screen together. Send PINE42 in Chat, then request
1–80 in words ending MAPLE43. While busy send BIRCH44 from Screen and CEDAR45
from Chat. Times below are elapsed API observations from the first send,
including polling delay. Both test servers were terminated after capture.

* **Codex, loopback 49285.** Queued at 0.9 s, running by 17.4 s, answered
  “PINE42” by 38.5 s. Both follow-ups went from steering to steered by
  48.1 s. Chat showed separate replies “BIRCH44” and “CEDAR45” and the
  main answer ending “eighty” and “MAPLE43”. Idle by 81 s. Screen showed
  both replies with internal message IDs while the summary was pending.
  This reproduces a startup delay and successful automatic steering.
  No permanent stall, fork or forced interruption observed in this run.
* **Claude, loopback 61488.** “You've hit your weekly limit · resets Dec 26,
  11am (Europe/Berlin)”. At 12.5 s the main request was running, BIRCH44
  in intake and CEDAR45 queued. CEDAR45 ran ahead of the retried BIRCH44,
  which was queued at 28.4 s and running at 32.4 s. All four failed by
  41.9 s. Intake assignment proves neither session inheritance nor success.
  Screen listed three pending messages with no per-message controls while
  Chat offered edit, send and remove on the waiting item. Both composers
  remained visible. All eight PNGs inspected.

Visual review sampled all four videos at ten-second intervals. The Codex
phone view still shows the earlier PINE42 summary while the next requests
are pending near 65 s. The pending list stays above the composer.
Local evidence under `.host683/{claude,codex}/` includes busy and end PNGs
at both widths and one WebM in each width directory. Keep private test data
out of commits. WebM SHA-256 prefixes in desktop then phone order are
`e0da885278dd1379`, `9a93ee69522e04d7` for Claude and
`40d5ad6bfefd6dc3`, `095b2e61b458b562` for Codex.

**Implications for sections 4–5.** In board/intake.py, fork_source rejects
`o.get("cloud") or engines.caps(eng).sid_field != "ccid"`. A local Codex
turn can accept live input independently of that Claude transcript check.
Select delivery by active transport capability. Persist each message until
acknowledged, use a separate fresh intake when forking is unavailable and
safe, otherwise retain queue order. Require explicit interruption before
stopping a turn. Show the same actions in both views. Only promise a fork
in the prompt after the runner confirms one. These are recommendations.

#### Authenticated Codex Cloud follow-up, 2026-12-20

The two earlier permission timeouts cleared. Both commands below returned
exit 0. The installed client advertises “--cloud” and “--env <ENV_ID>”.
The diagnostic found the isolated database and recordings, a 64-byte
Claude log and no matching error lines. No sign-in material was exported.

```powershell
.\.cloud-clients\codex-exec.exe cloud --help
Get-ChildItem .host683 -Recurse -File | Select-Object -First 25 Name,Length; Get-Content .host683/claude/log -Tail 10 | ForEach-Object { if ($_ -match 'Error|Traceback|Serving|listening') { $_.Substring(0,[Math]::Min(100,$_.Length)) } }; git status -sb
uv run python .host683/host683.py codex
Get-Content .host683/cloud1/timeline.jsonl
uv run python .host683/evidence.py
foreach ($w in '1440','390') { $folder=".host683/cloud1/$w"; $video=(Get-Item "$folder/*.webm").FullName; ffmpeg -loglevel error -i $video -vf "fps=1/5,scale=-2:180,tile=4x4" -frames:v 1 "$folder/review.jpg" }
```

The last four commands also exited 0. The local harness now targets Cloud.
It used fresh data at `.host683/cloud1/` (all paths below relative to it),
http://127.0.0.1:56472, agents=codex, orch_where=cloud, default_where=local,
both intake switches on, no explicit environment, no client provisioning.
The test instance stopped after capture. Keep its private logs local.

Both messages began “Read-only UI test. No tools, file access, dispatch, or actions. ”
Chat sent “Write the numbers 1 to 30 in English then finish with MAPLE43.”
Screen sent “Reply exactly BIRCH44.” during the main turn. Exact response
strings from the two item.completed events, with JSON newline escapes:

```json
["One\nTwo\nThree\nFour\nFive\nSix\nSeven\nEight\nNine\nTen\nEleven\nTwelve\nThirteen\nFourteen\nFifteen\nSixteen\nSeventeen\nEighteen\nNineteen\nTwenty\nTwenty-one\nTwenty-two\nTwenty-three\nTwenty-four\nTwenty-five\nTwenty-six\nTwenty-seven\nTwenty-eight\nTwenty-nine\nThirty\n\nMAPLE43","BIRCH44"]
```

* **Main cloud turn verified.** `logs/ORCH-2c072644.jsonl` records
  board.cloud with provider codex and a nonempty session, board.remote-request
  pending true then false, turn.completed and board.finished. The launch
  record is `runs/ORCH-2c072644/run.json`. These events do not prove a
  remote shell command ran. None was requested.
* **Fresh intake verified.** `decisions.jsonl` records intake-fork-fallback,
  “the main run is not a local Claude run (cloud): the intake run is a
  separate fresh run”, then intake-answered with fork=false.
  `logs/ORCH_intake-3bcca2ff.jsonl` records Codex thread.started and
  turn.completed without a board.cloud event. Do not count this as a second
  authenticated cloud reply or steering into the original turn.
* **Queue drained.** `timeline.jsonl` shows cloud=true throughout. Main queued
  at 0.8 s, running by 3.7 s. Follow-up queued at 5.2 s, in intake by
  12.8 s. Main idle and answered at 16.9 s with intake still active.
  Both answered at 40.0 s. No permanent stall or cancellation here.
* **Visual evidence.** `busy1440.png` shows three queue controls absent from
  `busy390.png`. At completion `end1440.png` shows both answers and
  “summarizing…” while `end390.png` still says “working now” and echoes the
  request. Duration of that discrepancy unknown. Inspected all four PNGs
  and five-second samples in `1440/review.jpg` and `390/review.jpg` from
  `1440/page@0c4df48121e869cc1c3a136007671f1c.webm` and
  `390/page@c7f87c23dd76fcb2cc85f5c7f8a356d3.webm`. `manifest.txt` lists
  SHA-256 for both recordings, four PNGs and the API timeline.

**Separate permission timeout.** The following supplemental repository
inspection never executed. Class 1 local reads under the supplied policy.
The PreToolUse hook reported “Nobody answered this step's card in time”.
No denial reason or internal policy category was returned. No retry.
This did not block the independently authorized cloud trial.

```powershell
(Get-Content board/cloud.py)[186..203]; (Get-Content board/runs.py)[532..552]; (Get-Content board/intake.py)[250..280]; rg -n 'cloud|--env' codex_cloud_runner.py | Select-Object -First 24; git diff --stat HEAD origin/research/t683-orch-replay -- docs/research/*audit.md; git ls-tree -r --name-only origin/research/t683-orch-replay docs/research/t683-replay | Select-Object -First 10; Get-ChildItem .host683 -Recurse -Filter *.webm | Resolve-Path -Relative; git remote | Select-Object -First 3
```

#### Authenticated Cloud interruption with occupied intake

The supplemental source inspection above subsequently succeeded in parts.
No new account access was needed. The earlier S5B archive failed before a
provider session began. Use the [Windows evidence](t683-replay/host/manifest.json)
for the signed-in runs. Paths in this subsection are relative to that manifest.
The host checkout moved from d0bf5cff to 66c45ac9 during the investigation.
The exact commit at interruption launch was not captured.

Run `uv run python .host683/interrupt.py codex` from the repository root.
The first attempt in `.host683/occupied` timed out looking for data-now
before any click. The retained successful harness uses the visible Send now
button. It asserts running, intake and queued immediately before the click.
The isolated instance at http://127.0.0.1:57119 used the preceding Cloud
settings. Test prompts had the same read-only prefix and these suffixes.

1. Chat sent “Write the numbers 1 to 500 in English on separate lines then finish with PINE91.”
2. Screen sent “Reply exactly BIRCH92.” The fresh intake began by 13.6 s.
3. Chat sent “Reply exactly CEDAR93.” It was queued at 14.7 s.
   The click returned HTTP 200 `{"ok":true,"stopped":true}`.
   By 19.4 s the main run was idle and its message stopped.
   Intake answered “BIRCH92” by 39.2 s. CEDAR93 stayed queued through
   300 polls spaced at least 0.6 s apart and a further 20 s observation.

See [click](t683-replay/host/occupied2/click.json),
[transitions](t683-replay/host/occupied2/timeline.jsonl),
[Chat](t683-replay/host/occupied2/1440.webm) and
[Screen](t683-replay/host/occupied2/390.webm). Compare before, busy, end
and settled PNGs at both widths. Screen says “Cloud request unresolved:
the remote turn may still be running.” Chat attributes the stop to the user.
Board stopped watching the remote task. Provider cancellation remains
unproven. The unresolved request blocks resubmission, so “waits for the
current run” hides the actual reason. Preserve this protection against
duplicate work. The separate cloud1/end390.png “working now” observation
was during summarization and establishes no lasting stale status.

**Reproduction and limits.** Copy the harnesses from `t683-replay/host/`
to a fresh `.host683/` under the test checkout and remove the final .txt
extension. Use `uv sync --locked` with installed Playwright Chromium, signed-in
clients and the Board cloud executable. Run each once with unused output
folders. Recording begins before navigation. The Cloud harnesses are the exact
successful scripts. The local script reconstructs the original prompts,
settings and timing with the later sanitized timeline logger. The original
local script was edited in place. Earlier Linux fixture harnesses were not
recovered. The videos use width-based names and unchanged bytes.

```powershell
uv run python .host683/local_trial.py claude codex
uv run python .host683/host683.py codex
uv run python .host683/interrupt.py codex
uv run python .host683/evidence.py
uv run python .host683/pack.py
```

The [Claude events](t683-replay/host/claude/events.json) show six error
results including both intake attempts. The decision log reports
intake-fork, intake-fork-fallback and intake-failed. The weekly limit
blocked both the fork and fresh retry. See [Screen](t683-replay/host/claude/390.webm).
No additional login is required. Successful Claude generation is unverified.
The earlier truncated cloudSteps command still lacks a complete receipt.
`Test-Path -LiteralPath "$env:BOARD_DATA/logs/T683-22eb78c5d1.jsonl"`
returned False. This establishes only absence at the tested path. The four
historical WebMs remain missing. New recordings cannot establish the old
command's effects or recover those bytes. No separate charge was reported.

### Provenance and passive verification

This report-only integration starts from Board `70252d47` on branch
`research/protocol-audit-evidence-handover`. The historical report, artifact index
and 15 committed proof PNGs come from T683 commit
`a59540284d8c558c031b450523940bade111ddef`; capture receipt
`ae7b03b17103aad23147ee1ee369d19586074baa` remains their earlier provenance.
Original timings, scenario measurements and architecture findings above are
historical observations of Board `f03cdc91`, not retests of current main.

The actual T764 receipt resolves to private repository
[osnova-gmbh/board-protocol-evidence](https://github.com/osnova-gmbh/board-protocol-evidence/commit/987794031915eb227b376b4c4132ee951cd55acc),
branch `evidence/windows-protocol-20261216`, exact commit
`987794031915eb227b376b4c4132ee951cd55acc`. Supported configured HTTPS access
succeeded. The missing private checkout was retrieved under the user's later
explicit repository instruction; Board was reused without a new clone. No
Windows discovery, private Board endpoint, credential inspection or sign-in
change was performed.

[The safe verification receipt](t765-private-evidence-receipt.json) lists logical
private paths, byte counts and SHA-256 values for all 190 committed files.
Every disk file was compared with its exact committed blob. The baseline
`manifest.json` hashes to
`b8031fcc496a98bf880c2a5aa599ab0c554051bd8194e0979851e0ea23de9214`;
all 63 baseline entries passed path, byte-size and SHA-256 checks. Six applicable
additive manifests also passed for every available entry (4, 70, 8, 23, 5 and 6
entries respectively). Two originals explicitly withheld from the incomplete
review remain absent; their sanitized historical derivatives are separately
indexed, never substituted as independent review output. The derived privacy-v2
package uses `manifest.privacy-v2.json`, not its retained historical baseline
`manifest.json`. The sanitized source-manifest is historical provenance data;
its Windows paths were not followed.

Historical and fresh wire indices were checked against actual transcript line
numbers, request IDs and UTC timestamps: 51 historical and 25 fresh request
records. All 15 transcript event counts matched their metadata receipts. Metadata
digest values are authenticated by the verified manifests; this session did not
execute the source canonicalizer to claim an independent digest recomputation.
No included trial, finalizer, validator, runtime verifier or reviewer launcher
was executed or imported. These checks authenticate retained evidence; they do
not create new model trials or independent privacy clearance.

### Requirement-to-evidence ledger for the original interactive audit

| Original required work | Concrete retained evidence | Scope / remaining limit |
|---|---|---|
| Inspect intake, steer, ORCH, runs, web routes, runners and browser queue rendering | Historical sections 1–6, source quotations and prioritized architecture slices; artifact index revision `f03cdc91` | Source inspection is historical, separate from actual UI runs and native endpoint trials. No current-main regression verdict. |
| Isolated live server, idle and rapid busy messages, untouched queue delivery | S1–S3 in the retained artifact index and measured timings above; actual temporary-state Board server with controlled slow runner | Real Board HTTP/browser behavior with controlled runner; successful settled queue delivery does not erase the separately reproduced fail-start merged-message loss. |
| Send now on steerable and non-steerable routes | S4/S7, proof PNGs 22/23/24; historical route and queue observations | Isolated Board behavior; native P6 establishes endpoint steering separately, not end-to-end production adapter routing. |
| Chat/Screen switching, desktop 1440×900 and mobile 390×844 | S1–S7 PNGs and extracted-video observations; 15 committed proof PNGs and artifact hashes | Capture receipt records 24 PNGs, 4 WebMs and 15 extracted frames. Only the 15 committed PNGs were retrieved here. Full videos and other original captures remain former-VM evidence, unavailable for fresh inspection. |
| Inspect visual evidence with frame observations and metrics | Historical screenshot/frame observations, timings and artifact index retained byte-for-byte | Earlier inspection is attributed to T683. This integration does not claim it downloaded or newly inspected the full WebMs. Full-video inspection beyond extracted frames is not authenticated here. |
| Compare Codex, local Claude and Cloud ORCH routes | Historical isolated route scenarios and source tracing; private native protocol results below | Real signed-in local Claude and live cloud-provider ORCH routing were not demonstrated in T683's VM. Native Windows ACP/Codex tests do not fill that end-to-end gap. |
| Root causes and prioritized fix plan with focused follow-up acceptance tests | Historical queue recovery, atomic steer acknowledgement, explicit interrupt, portable intake and Chat/Screen slices | Recommendations only. No production code, prompt, rollout or new implementation task is delivered or authorized here. |
| Integrate genuine protocol records, quality/privacy receipts and exact provenance | Private report sections 8–10, manifests, indices, metadata, actual result files; safe receipt and this section | Integration supplied here. Fresh Antigravity P2–P5 remain quota-blocked and separately owned by T708. |
| Resolve historical cloudSteps audit obligation | Private historical-closure report/assessment and retained source limit | The `22eb78c5d1` prefix is incomplete. Full command effects and a credentials audit cannot be reconstructed or cleared. Original obligation remains open. |

### Historical versus hardened native P0–P7

All paths in this subsection are relative to the private commit above. Consult
`report.md`, `p0_p7_results.json`, `wire-index.json`, `redaction_metadata.json`,
`p7-supported-route/p0_p7_results.json`, and
`rerun-gpkzmxil/{results.json,wire-index.json,transcript-metadata.json}` together.
Exact protocol identities remain in those private records; they are not copied
into this public report. Each source file's hash is in the safe receipt.

| Check | Historical evidence | Hardened replay and exact limit |
|---|---|---|
| P0 versions/routes | Installed native versions and private stdio children recorded | Passed; installed versions and binary hashes remain in private primary results. Version/help output is not generation proof. |
| P1 ACP setup | Authenticated setup and synthetic nonce generation succeeded | Passed setup only: initialize/authenticate/new session. Quota response is not successful model generation. |
| P2 concurrent delivery | Passed overlap and independent-session delivery, qualified: earlier prompt completion did not end its streaming output or establish output ownership | BLOCKED by quota before overlap/independent prompts were sent. Neither unsupported nor freshly proven. |
| P3 cancel/continuity | Passed same-process cancellation, terminal cancelled result then nonce recall | BLOCKED by quota before a valid active generation existed; no fresh cancel/continuity exchange. |
| P4 ACP fork | Passed distinct idle-session fork and nonce recall | Fork transport response observed in 25.696 ms; continuity prompt quota-blocked. No active snapshot or cross-process sharing proof. |
| P5 hook/permission rejection | Passed actual deny-hook failed tool and separate force-ask advertised reject-once callback; default-mode disposable write also succeeded without client permission callback | BLOCKED by quota before tools/hook/callbacks. Unchanged bytes and parent exit 0 do not establish rejection. |
| P6 Codex fork/steer | Passed active steering and corrected idle fork recall; invalid initial fork arguments remain historical failures | Passed wrong-turn negative control (error -32600, 1.988 ms), matching active steering (2.041 ms), same-turn output and distinct idle fork continuity. No reconnect/shared-live-session test. |
| P7 read-only enforcement | Initial patch validation and pre-spawn runner errors proved no enforcement; later supported native route recorded a real denied write | Passed exactly one actual Set-Content command: UnauthorizedAccessException, command exit 1, 349 ms; completed model turn, unchanged bytes and owned-fixture cleanup. No denied target retry. |

The hardened exchange ran **2026-12-16 01:56:05.159187Z–01:56:44.403680Z**,
39.25 seconds within a 900-second bound; native phase bound 180 seconds. First
quota response was **01:56:07.596770Z**. This provider response remains a blocker,
not an upgrade instruction or reason for a retry loop. All five owned endpoint
children ultimately exited 0; command exit 1 is the distinct actual P7 denial.
Three owned fixture roots were removed. The P7 fixture digest before and after is
`1029646b3e6dd0fc34774409dc968baf81197354f67daf242cc67b30795dd066`.
Freshness/no historical identity overlap is a retained source-validator finding.
The output-recovery receipt preserves an initial bookkeeping-blocked P7 verdict,
the fresh transcript recovery and hash-checked restoration of historical outputs;
no extra model exchange was used to repair output placement.

Earlier blocked outcomes are preserved, not silently replaced: initial ACP
session creation required authentication; initial Codex transport hit socket
error 10013; the ephemeral fork needed excludeTurns; patch validation failed
before enforcement; a later runner failed before spawning a command. Private
`additive-collection-20261216/packages/historical-closure/assessment.json` maps
all 22 blocked rows, including copied aliases, to dated causal evidence. They
are not 22 independent trials. No unsupported-method result is inferred.

### Quality, privacy and harness changes

Private `report.md` section 8 and `review-checks.json` retain typing/loader checks,
redirected-temp validator negative/positive tests, and 38 split-boundary controls.
Two agent display chunks were sanitized while preserving order/counts and
protected metadata. Section 9 and `security-checks.json` retain inert-import,
trusted task-owned cleanup and sensitive-field controls. Four historical Codex
status notifications now redact installationId/serverName (eight fields); new
wire persistence applies the filter before writing. Retained metadata distinguishes
pre-correction digests from current canonical digests. Section 11 and
`user-root-correction.json` further document five historical root corrections
across two files, preserved CRLF presentation and unchanged non-root bytes.

These are harness/validator and artifact sanitization changes. Synthetic model
prompts were unchanged; executed-source snapshots and AST prompt fingerprints
are retained in `rerun-gpkzmxil/source-used/` and `prompt-provenance.json`.
Production Board code and prompts were not changed. Stored Ruff/mypy, security,
quality, historical-validator and replay-validator passes are prior source
receipts, not tests rerun here.

The six additive packages have distinct authority: historical closure assessment;
historical privacy review **COMPLETE WITH FINDINGS** (five low-severity generic
filter issues); derived privacy-v2 code; 22 real child/disk/disposable-Git runtime
outcomes with zero model trials; incomplete independent privacy-v2 review; and
sanitized historical review derivatives. Privacy-v2 is **not independently
approved**. Neither incomplete review nor quota failure supplies a clean verdict.
The upstream opaque effective-invocation boundary remains unresolved; separate
JSON preservation fixes do not establish an authenticated mapping to readable
authoring. No opaque instructions were decoded or reviewer route retried.
Capture-time no-upload notes in README/HANDOFF are historical; T764's exact pushed
snapshot and this session's committed-blob checks establish current preservation,
without broadening any review verdict or publication permission.

### Remaining obligations and ORCH integration receipt

**T765 report/evidence integration is delivered; T683 is not globally complete.**
Original obligations still open are the unresolved truncated cloudSteps audit,
unavailable full-video evidence/fresh inspection, and real local-Claude/cloud
provider ORCH end-to-end comparisons not established by the retained isolated
runs. Do not label these clean or infer a credentials audit from the prefix.

T708 alone owns source corrections and any later bounded native Antigravity
P2–P5 replay after ordinary quota recovery. This is separate from the missing
original interactive deliverables. Optional architecture implementation slices
and their proposed live-video acceptance tests remain recommendations, not new
work items opened by this task. No rollout, release, account or billing action
is requested. No quota retry, model exchange or Windows helper execution occurred.

ORCH receipt: verified private source commit `987794031915eb227b376b4c4132ee951cd55acc`,
190 exact committed blobs, all applicable available manifest entries and indexed
request references; retained original report/15 PNGs/index; consolidated genuine
historical and hardened outcomes with safe path/hash references. P0/P1/P6/P7
passed the retained hardened replay; P2–P5 remain quota-blocked. Keep T683 open
for the original obligations above and route native replay exclusively to T708.
This receipt is delivered through T765's report and final response for Board/ORCH
reconciliation; no private endpoint discovery or separate message dispatch was used.

### Integration validation in this cloud session

Passive checks passed for all private committed blobs/manifests as scoped above,
76 indexed request records and 15 transcript event counts. The historical original,
artifact index and 15 proof PNGs match the retained T683 Git blobs exactly;
available PNG sizes and SHA-256 values match the original artifact index.
`node --check static/board.js`, `python -I scripts/check_encoding.py` and the
strict telemetry review script passed (9 tests). Ruff, mypy and both pytest
suites could not run because Ruff/pytest executables and the mypy module are
absent in this environment. No tools were installed under this report-only scope.
CI results are reported separately in the delivery receipt; unavailable local
checks are not counted as passes. No fresh native/model/browser trial was run.

Decision 43gmms22 adds [live Git/disk/HTTP/SQLite verification](t765-live-verification.md), including exact executed scripts and outputs. The report delivery path passed; real isolated Board startup/restart returned HTTP 401, so authorized UI/queue/engine behavior remains blocked. The initial readiness timeout is retained as a failed harness attempt. No mock result or process availability is counted as a model trial.

---

## 8. Staging re-check, 2026-12-19 (cloud continuation)

Sections 1–7 audited `main @ f03cdc9` (2026-12-16). This section re-checks every P0/P1 finding against
`staging @ 877b569` by reading the current code and driving a live isolated `server.py` (temp `BOARD_DATA`,
`BOARD_SELF_UPDATE=0`, `BOARD_NO_BROWSER=1`) in Chromium, Desktop `1440x900` and Mobile `390x844`, Chat and
Screen mode. The engines are controlled fakes (no real `claude`/`codex`/`agy` CLI or cloud account exists in
this VM); the board, its runners, queue, intake lane and UI are real. Evidence lives in
[`t683-artifacts/staging-2026-12-19/`](t683-artifacts/staging-2026-12-19/). The probe script is
[`probe_staging_recheck.py.txt`](t683-artifacts/staging-2026-12-19/probe_staging_recheck.py.txt) (copy to `.py`;
it reuses `live_board()` from `tests/browser/test_concurrency_steering_ui.py` and swaps in a 12 s
`codex exec` fake). The raw per-step state dumps are `intake-on/observations.json` and `intake-off/observations.json`.

### 8.1 Status of each finding on staging

| Finding | Status on `staging @ 877b569` | Evidence |
|---|---|---|
| A1 `fail_start` strands merged messages | **Fixed.** `fail_start` now calls `intake.settle_merged(msg)` for ORCH (`board/runs.py:100-101`), and `settle_merged` puts merged follow-ups back to `queued` when the lead did not answer (`board/intake.py:157-170`). | code |
| A2 `.taken` rename before steer confirmed | **Fixed.** Both runners rename to `.inflight` first and to `.taken` only after `adapter.steer()` returned; failures go to `.rejected` (`steer_runner.py:540-557`, `codex_runner.py:510-522`). | code |
| A3 false "it's busy" banner while idle | **Fixed.** The banner now needs `j.queued && run==="running"` (`static/board.js:1792`); `/api/send` reports `queued: busy` on the fast path (`board/web.py:1560`). Live: an idle send shows `started.` (`intake-on/s1_idle_send_running.png`). | live |
| C1 intake only on local Claude | **Fixed for the fallback.** `_local_engine()` now runs a fresh intake run for a non-steerable local Codex/Antigravity/Pi ORCH and for a cloud ORCH with a local working folder (`board/intake.py:236-252`). The `--fork-session` path is still Claude-only (`board/intake.py:74`), which is by design (no other CLI can fork a session). Live, non-steerable Codex ORCH: the 2nd busy message went `intake` ("taken by parallel intake."), the 3rd waited `queued`, and all three were answered 12.4 s after the main turn ended (`intake-on/s2_busy_two_more.png`, `intake-on/observations.json` `s3_idle_after_s`). | live |
| (a) queued messages never auto-send | **Not reproduced.** In every run, intake on and off, queued messages started by themselves when the turn ended. With intake off, the two busy messages were merged into one follow-up run ("read together with the message of 07:01 pm: one answer for both") and answered. Note: a merged message keeps `state="merged"` plus `answeredAt` when its lead is answered (`board/intake.py:163-164`); that is its terminal state, and the probe's idle check counted it as pending, hence `s*_idle_after_s: null` in `intake-off/observations.json`. | live |
| B1 "Send now" kills non-steerable runs | **Still open (P0).** `/api/send-now` still marks the running message `stopped` and calls `runs.kill_tree(p)` when `steer.send_now()` returns False (`board/web.py:2486-2512`). It does not try the intake lane, which now exists for exactly this case. Live, Codex `exec` ORCH, intake off: clicking ➤ on the waiting `TAG5` turned the 12 s `SLOW TAG4` turn into `stopped`, with the chat card reading **"you stopped this run. pick continue below, or ask where it stood."** The user never pressed stop. `TAG5` then ran with `now=true` and was answered; `TAG4` stays `stopped` and is not resumed (`intake-off/s4a_before_send_now.png` → `intake-off/s4b_after_send_now.png`). The ➤ control looks identical whether it will steer or kill. | live |
| B2 auto-steer on busy steerable ORCH | **Behaves as designed.** `tests/browser/test_concurrency_steering_ui.py` (both tests) passes on staging: a busy steerable Codex ORCH takes typed messages live ("sent into the running turn."), and Claude intake survives the main turn ending (`01_desktop_codex_orch_concurrent_steer.png`, `05_desktop_claude_intake_after_main_finishes.png`). | live |
| Screen mode drops `merged` messages | **Fixed.** `scrMine()` keeps a merged message while its lead is still queued, running, intake or steering (`static/board.js:2217-2221`). | code |
| Screen mode has no queue controls | **Still open (P2).** `.scr-mine` lists "your 2 messages wait for an answer" with their states but has 0 buttons (no edit, send now or remove) (`intake-off/s5a_screen_mode_midturn.png`, `s5_screen_queue_controls: 0`). | live |
| Mobile `.qb` touch targets | **Still open (P2).** Edit, send now and remove measure 20×20 px with 2 px gaps at 390×844 (`s6_mobile_qb_sizes`, `intake-off/s6a_mobile_chat_queued.png`). | live |

### 8.2 New observation: browser tests fail in this cloud VM's default Chromium

On staging, `tests/browser/test_concurrency_steering_ui.py` fails with Playwright's default `chromium.launch()`.
Every typed ORCH message is then stored as `principal="unknown"`, `from_agent=True` and rendered as
**"From an agent (a thread's note, not the user's words)"**, so it is never auto-steered. The cause is the
environment, not production: `peers.browser_peer()` (`board/peers.py:473-475`) accepts only known browser
executable basenames, and this VM's headless shell runs as `chrome-headless-shell.real` (a wrapper renames the
binary). With `BOARD_CHROMIUM=/opt/pw-browsers/chromium-1243/chrome-linux64/chrome` both tests pass (2 passed,
35.4 s). Accepting a `.real` suffix in that allow-list, or setting `BOARD_CHROMIUM` in cloud test setup, would
make cloud test runs match local ones.

### 8.3 Revised fix plan (what is left)

1. **Send now, non-steerable ORCH (P0, code):** in `/api/send-now`, when `steer.send_now()` is False and the
   thread is ORCH, start the message in the intake lane (`intake.can_intake()` / the same path `_after_send`
   uses) instead of stopping the run. Kill only when no intake lane exists, behind a confirmation that says the
   current run will be stopped. For a cloud run, stop it through `cloudStopFile`, not `kill_tree`. A stop caused
   by Send now should say so on the stopped card instead of "you stopped this run".
2. **Show which ➤ you get (P1, UI, through `design-board`):** a different title and icon for "send into the
   running turn" vs. "stop the run and send this".
3. **Screen mode queue controls and mobile touch targets (P2, UI, through `design-board`):** add edit, send now and
   remove to `.scr-mine`, and grow `.qb` to at least 32 px targets on touch screens.
4. **Cloud test harness (P3):** accept `chrome-headless-shell.real` in `peers.browser_peer()` or set
   `BOARD_CHROMIUM` for cloud runs, so the browser suite does not fail in cloud VMs for a reason unrelated to the change.

Real-engine checks (actual Codex `turn/steer`, Antigravity, cloud providers) remain outside what this VM can run;
section 2.2 still applies.

### 8.3a Root cause, fix and verification for each open item

All line numbers are on `staging @ 877b569` (unchanged on this branch, which only adds documents).
None of these fixes is built in this PR; T683 is a research thread.

#### O1 (P0): "Send now" stops a non-steerable ORCH run instead of trying the intake lane

- **Root cause.** `/api/send-now` (`board/web.py:2486-2512`) has only two outcomes. Either
  `steer.send_now()` steers (`board/steer.py:217-223`, true only when `can_steer()` holds, `board/steer.py:33-37`),
  or the handler marks the running message `stopped` (`board/web.py:2505-2506`) and calls `runs.kill_tree(p)`
  (`board/web.py:2507-2508`). It never asks `intake.can_intake()`. The intake path that `/api/send` uses for the
  same situation (`_orch_fast_route`, `board/web.py:251-275`: `intake.enabled() and intake.eligible(msg)` →
  `intake.can_intake(snap)` → `intake.offer(...)`) is skipped. Two side effects follow. First, the kill goes
  straight to `kill_tree` and bypasses `runs.stop_run()` (`board/runs.py:2097-2129`). For a cloud run, that means
  no `cloudStopFile` soft stop, no `t["stopping"]` flag and no 20 s grace. Second, the stopped card always reads
  "you stopped this run." because the renderer keys only on `m.state==="stopped"` (`static/board.js:928`). It has no
  reason field to say Send now caused it.
- **Proposed fix.**
  1. After steering fails for ORCH, check capability outside the lock. Revalidate
     message, run ID and hold under the lock. If intake is free, reserve the
     target once and launch outside the lock. Report intake only after the
     claim succeeds. Roll a failed launch back to queued with its reason.
  2. **Occupied intake.** `board/intake.py` returns an empty list when
     `not enabled() or not main_busy() or running()`. Persist the queued ID
     with `intakeNow` and return HTTP 202 `{"queued":true,"reason":"intake_busy"}`.
     Show “Next after intake” in both views. Never kill either run or create
     a second intake. On release, failure or restart, recheck holds and
     eligibility under lock. Claim the oldest prioritized ID once, without
     merging unrelated messages. If the main turn already ended, use the
     ordinary queue when safe. Preserve any unresolved remote request and
     show the block until matching terminal evidence arrives. Honor deletion,
     deduplicate repeated clicks and clear priority on claim or cancellation.
  3. Only when intake is unavailable: return `409 {"needs_confirm": "stop"}` unless the body carries
     `"confirm": "stop"`. With confirmation, call `runs.stop_run(tid)` (soft stop and cloud stop file) instead of
     `kill_tree`, and set `cur["stopReason"] = "send-now"`.
  4. In `static/board.js:928`, render `stopReason==="send-now"` as "stopped to send your next message now".
- **How to verify.**
  - Server test in `tests/test_steering.py`, next to `test_send_now_on_a_run_that_cant_take_input_keeps_the_old_way`
    (`tests/test_steering.py:120`). Use an ORCH `codex` run without a runner and a healthy local engine. Send now must
    return `intake: true`, leave the running message `running` and call `kill_tree` 0 times. A second case with intake
    disabled must return 409 without a kill, and with `confirm` must go through `stop_run`. For a cloud thread, the
    stop file must be written and `kill_tree` not called within the grace period.
  - Live: rerun `t683-artifacts/staging-2026-12-19/probe_staging_recheck.py.txt` with `{"orch_intake": true}` and
    with `false`. With TAG4b already in intake, expect TAG4 running, TAG4b
    in intake, TAG5 queued with priority and no stop. After release expect
    exactly one TAG5 delivery, including a double click and a restart case.
    With intake disabled expect confirmation and no stop until confirmed.

#### O2 (P1): one ➤ for two different actions

- **Root cause.** The queued row is always drawn with the same button, `data-qnow`, the ➤ glyph and one fixed
  title ("send now: steer it into the running turn (where that can't be done: stop the run and start this)")
  (`static/board.js:894`). The click handler posts `/api/send-now` without asking (`static/board.js:2009`). The page
  never learns whether the run can take steering: nothing in `/api/state` exposes `steer.can_steer()`.
- **Proposed fix.**
  1. Publish a per-thread `canSteer` boolean (from `steer.can_steer(tid, t)`) and `canIntake` for ORCH in the
     thread snapshot.
  2. In `board.js:894`, draw ➤ "send into the running turn" when `canSteer`, and ➤ "answer now in a second run"
     when `canIntake`. Otherwise draw a distinct stop-and-send icon whose title says the current run will be
     stopped. On `409 needs_confirm` from O1, ask before re-posting with `confirm: "stop"`.
  3. The icon and wording go through `design-board` (`AGENTS.md`).
- **How to verify.** A Playwright test in `tests/browser/test_concurrency_steering_ui.py` with three ORCH setups:
  steerable Codex app-server, non-steerable Codex exec with intake, and non-steerable with intake off. Assert the
  button's `title` and `aria-label` per case. Assert that clicking in the third case shows a confirmation and stops
  nothing until it is accepted. Check the three PNGs by eye.

#### O3 (P2): Screen mode has no queue controls

- **Root cause.** `scrMineHtml` (`static/board.js:2223`) prints each waiting message as plain text with its state
  and no buttons. The only control under the box is the card's `stop`. The edit, send now and remove buttons exist
  only in the Chat renderer (`static/board.js:894`), and the delegated click handler for them
  (`static/board.js:2009`) only sees buttons that carry `data-qnow`, `data-qedit` or `data-del`.
- **Proposed fix.** For `m.state==="queued"`, append the same three buttons, with the same `data-qedit`,
  `data-qnow` and `data-del` attributes and the O2 titles, to each `.scr-mine` `<p>`. The existing delegated handler
  then works unchanged. No buttons for `merged`, `intake`, `running` or `steering` items, which can no longer be
  edited. Layout through `design-board`.
- **How to verify.** In Screen mode with a running ORCH and a queued message, Playwright asserts
  `.scr-mine [data-qnow]` is visible. It clicks ✎ and checks the edited text reaches `/api/state`, clicks ✕ and
  checks `state="deleted"`, and clicks ➤ with the O1 expectations. Run at 1440×900 and 390×844 and inspect the PNGs.
  The live probe's `s5_screen_queue_controls` must become 3 per queued message instead of 0.

#### O4 (P2): queue buttons are 20×20 px on phones

- **Root cause.** `.qb{width:20px;height:20px;...}` (`static/board.css:58`) has no touch or narrow-screen override.
  The `@media (max-width:820px)` block (`static/board.css:184`) leaves `.qb` alone. Only `.who-head .qb` gets 28 px
  (`static/board.css:331`).
- **Proposed fix.** Add `@media (pointer:coarse){.q-btns .qb{width:36px;height:36px;font-size:16px}.q-btns{gap:6px}}`.
  Shorten or wrap `.q-line` so the row still fits at 390 px. The current 30-character clip is at
  `static/board.js:894`.
- **How to verify.** The live probe's `s6_mobile_qb_sizes` (Playwright `bounding_box()` with `is_mobile`,
  `has_touch`) must report width and height of at least 36 for each button, and the desktop size must stay 20×20.
  Add the same assertion to `tests/browser/test_ui_e2e.py` scale checks, and inspect the 390×844 PNG for overflow.

### 8.4 Videos (not committed, 0.6–6.5 MB each, kept in the session scratchpad)

- intake on: desktop `out2/video_desktop/*.webm` (3.1 MB), mobile `out2/video_mobile/*.webm` (0.6 MB)
- intake off: desktop `out3/video_desktop/*.webm` (6.5 MB), mobile `out3/video_mobile/*.webm` (0.9 MB)

What the desktop intake-off video shows, step by step (matching the PNGs): (1) `SLOW TAG1` running, "working on it…";
(2) two quick messages appear as waiting rows with ✎ ➤ ✕, banner "it's busy; this starts as soon as the current
run ends."; (3) the turn ends, `TAG2` starts by itself with `TAG3` merged into it; (4) `SLOW TAG4` running, `TAG5`
waiting; (5) after ➤, `TAG4` flips to "stopped" with "you stopped this run…" and `TAG5` shows "running since";
(6) Screen mode mid-turn shows the dashed "your 2 messages wait for an answer" box with only a `stop` button under it.

### 8.5 Live acceptance baseline for O1–O4 on `staging @ c9e6d0a` (after #1042 merged)

I reran the section 8 probe on `staging @ c9e6d0a`. It now also records the ➤ title, and it adds an intake-on Send now case: a busy
main turn, one message already in intake and a second one queued. The fixes are not built, so every acceptance check below
**fails as expected** and is the baseline the fix PRs must turn green. Evidence:
[`acceptance-c9e6d0a/`](t683-artifacts/staging-2026-12-19/acceptance-c9e6d0a/).

Commands (the server is a real isolated `server.py` with temp `BOARD_DATA` and the real board DB; engines are fakes):

```sh
cp docs/research/t683-artifacts/staging-2026-12-19/probe_staging_recheck.py.txt probe.py   # plus the title capture and TAG4b step
python probe.py out-off '{"agents":"codex","orch_intake":false}'   # exit 0
python probe.py out-on  '{"agents":"codex"}'                       # exit 0
BOARD_CHROMIUM=/opt/pw-browsers/chromium-1243/chrome-linux64/chrome \
  python -m pytest tests/test_steering.py tests/browser/test_concurrency_steering_ui.py -q   # 37 passed, 7 subtests passed in 41.59s
```

| Check | Pass criterion after the fix | Observed on `c9e6d0a` | Result |
|---|---|---|---|
| O1, intake off | Send now on a queued message must not stop `SLOW TAG4` without confirmation | `SLOW TAG4` `running` → `stopped`; `TAG5` `running` with `now=true`, then answered; the card reads "you stopped this run." (`intake-off/s4b_after_send_now.png`) | **fails (defect present)** |
| O1, intake on | Send now goes to the intake lane; the main turn keeps running | `TAG4b` was in `intake`, yet Send now on `TAG5` still stopped `SLOW TAG4` and started `TAG5` as a main run (`intake-on/s4a_before_send_now.png` → `intake-on/s4b_after_send_now.png`) | **fails (defect present)** |
| O2 | ➤ title differs between steer, intake and stop | Single fixed title: "send now: steer it into the running turn (where that can't be done: stop the run and start this)" (`s4_qnow_title`) | **fails** |
| O3 | Screen mode shows 3 controls per queued message | `s5_screen_queue_controls: 0` (`intake-off/s5a_screen_mode_midturn.png`) | **fails** |
| O4 | Mobile `.qb` targets of at least 36×36 | `[(20,20),(20,20),(20,20)]` at 390×844 (`intake-off/s6a_mobile_chat_queued.png`) | **fails** |
| Regression | No page errors, no server traceback, repo suites green | `pageerrors: []`, `server_traceback: false`, 37 passed | passes |

The intake-on O1 row is new. It shows the P0 even when the intake lane is already running: `/api/send-now` never
consults it (`board/web.py:2486-2512`).

## 9. Replacement recordings and recovery checks

See the [live replay ledger](t683-replay/README.md) for historical and staging videos, screenshots, state observations and the remaining access limits from section 7.
