# ORCH evidence replay

This supplements [the T683 evidence ledger](../t683-orch-chat-queue-intake-steer-audit.md#remaining-obligations-and-orch-integration-receipt). The staging replay uses f3f70490a4335d47385ec34c9ead94aab49c1a3c. Historical reproduction targets f03cdc91b7a7c945fd46f671cb0e6c1b32733977. These are new captures.

## Authenticated Windows follow-up

See [section 7](../t683-orch-chat-queue-intake-steer-audit.md#windows-host-supplement-2026-12-20) and the [host manifest](host/manifest.json). The historical S5B video below stops at preflight. Use [the authenticated Cloud trial](host/cloud1/1440.webm) and [the occupied intake trial](host/occupied2/1440.webm) for actual provider behavior. The [local Claude recording](host/claude/1440.webm) shows the quota error on the signed-in client. No successful Claude response is claimed.

## Evidence boundaries of the earlier Linux replay

The private protocol repository at 987794031915eb227b376b4c4132ee951cd55acc contains no tracked match for 22eb78c5d1. Its historical-closure assessment addresses protocol trials. It cannot establish the Python command's effects. Board's tracked matches for the run ID are report references. The Windows host's sanitized full command, affected paths and result or the equivalent prior session transcript are still needed.

Board's cloud.available returned false for Claude, Codex and Antigravity with client provisioning disabled. No Claude or agy CLI was present. Codex CLI 0.172.0-alpha.2 reported ChatGPT login but its exec interface lacks the --cloud option required by board/engines/codex_cloud.py. No account change was made. Controlled subprocesses verify Board routing only.

## Recovery checks

- The [original index](../t683-artifacts/artifact_index.json) names 24 screenshots, 15 frame extracts and four WebMs. All 15 retained proof PNGs matched the indexed SHA-256 values. None of the 114 WebMs checked under /workspace, /tmp, /mnt and /home/agent at search time matched the four video hashes. The original session directory under /home/antigravity was unavailable.
- Checked local Git history and object paths, GitHub trees at ae7b03b1 and a5954028 and the research branch tips 6a5b25a5, b30e7083 and d99c24d2. The older branch also has a T708 protocol packet. No T683 recording or full tool receipt surfaced. Organization code search for the run ID and original queue video name returned report/index references. Board issue and PR searches for the run ID, Actions artifact names and release asset names yielded no relevant source. These are metadata searches, not a byte search inside generic CI archives.
- No host Board state or earlier session transcript surfaced in the mounted paths. No remote Board configuration or local listener on 7820 was available. The [private assessment](https://github.com/osnova-gmbh/board-protocol-evidence/blob/987794031915eb227b376b4c4132ee951cd55acc/additive-collection-20261216/packages/historical-closure/assessment.json) and companion report cover Windows protocol evidence. A search of the 190-file private tree found no run ID. [Historical command recording](https://github.com/osnova-gmbh/board/blob/f03cdc91b7a7c945fd46f671cb0e6c1b32733977/board/engines/cloud.py#L81-L93) shortens the command to 160 characters before storing it and logging the decision. Repeating the prefix cannot establish effects. Only a sanitized unabridged tool input and result from BOARD_DATA/runs/T683-22eb78c5d1/, BOARD_DATA/logs/T683-22eb78c5d1.jsonl or session be874f94-77a5-48d5-aed3-198ca7babf12 can settle which resources were touched. No clearance inferred.
- Codex cloud list and a read-only ephemeral Codex exec asking only for BLUE both failed with HTTP 403. No authenticated model result was obtained. Real comparisons require an already signed-in Claude Code environment and a Board-compatible provider client authorized for a disposable cloud session with repository access. Do not send tokens or raw account files.

## Replacement evidence

[Manifest](manifest.json) records every path, byte count and SHA-256. All 17 videos decoded, totaling 11,550 frames over 462 seconds. I visually checked the 76 PNGs and sampled video frames around the transitions, including a half-second sequence for queue. The 15 observations.json files record local URLs, settings, API samples and screenshot names. Historical files also contain selected final disk fields. Time values in JSON are elapsed wall seconds after starting a browser page, which can differ from video playback time. Times below refer to sampled WebM frames. PNG paths are relative to the linked video's folder.

### Historical Board at f03cdc91

| Case and video | Observed behavior |
|---|---|
| S1–2 [queue](queue/desktop.webm) | At about 3 s the sole idle send waits, then runs. At 4.5 s Chat still says busy before M2 is sent. At 6.5 s two waiting rows have controls. At 9.34 s Screen shows three messages, at about 10 s just M2. Compare screen.png, merged.png and back.png. Chat retains the M3 merge explanation. The untouched M2 answered and M3 points to it on disk. |
| S3A [edit](edit/desktop.webm) | editing.png shows the draft. By 10.43 s removal is acknowledged. At 23.48 s the edited TAG2 has answered. TAG3 disappears from the waiting list. Its record persists as `state: deleted` in [the disk sample](edit/observations.json). |
| S3B [steer](steer/desktop.webm) | Send Now returned steered=true. At 8.18 s the follow-up awaits a reply. At 10.55 s Confirmed blue appears both in the live text and under the message. At 19.55 s the main task has answered. See progress.png and end.png. |
| S3C [interrupt](interrupt/desktop.webm) | Codex exec returned stopped=true. At 10.57 s TAG1 is stopped and TAG2 runs. By 17.88 s TAG2 has answered. See waiting.png and finished.png. |
| S3D [app](app/desktop.webm) | Normal send to Codex app-server auto-steered. At 6.89 s a busy banner coexists with the live reply and its duplicate. At 22.72 s the host has answered. See busy.png and end.png. |
| S4 [fork](fork/desktop.webm) | At 9.13 s intake is working. At 12.10 s progress.png shows stopped while the state is intake and the main turn is idle. At 25.8 s the relay text and answer appear. The disk record has viaFork=true. [Default settle control](slow-settle/desktop.webm) shows the short main turn finishing before intake starts, then ordinary delivery. |
| S5A [stop](stop/desktop.webm) | At 12.53 s after Stop All the queued row still says waiting. held.png and resume.png show the queue. At 16.36 s a new send also waits. The hold has stop=true. |
| S5B [cloud](cloud/desktop.webm) | Two HTTP 200 sends. Preflight found no GitHub remote in the historical archive. At 4.59 and 12.96 s alpha is failed and beta still promises one combined answer. later.png and disk show merged into a failed lead. This is bounded evidence. Staging now calls settle_merged in board/runs.py at line 108. |
| S5B [dying](dying/desktop.webm) | With Claude absent and the second send delayed 240 ms, pair.png and 3.14 s show passing it into the running turn. Both ultimately fail. [Simultaneous control](missing/desktop.webm) with intake disabled queues beta first. |
| S6 [phone](phone/mobile.webm) | At 11.58 s Screen has three entries and no per-message buttons. At 17.34 s Chat explains the merge. busy.png shows the clipped long label, merged.png shows M3 missing in Screen. Final state answered, answered, merged. [Short capture](phone-short/mobile.webm) ends before M2 completes despite the filename settled.png. |

### Staging at f3f70490

- [Intake off](off/desktop.webm) at 38.69 s shows the waiting target and at 41.95 s the stopped lead. [Intake on](on/desktop.webm) at 25.77 s shows TAG4b in intake and TAG5 queued. At 28.96 s TAG4 is stopped while intake continues. Compare s4a_before_send_now.png and s4b_after_send_now.png in each folder. Both used the same Send Now tooltip and a real button click. Codex intake recorded intake-fork-fallback and intake-answered. It used the local fallback, without a Claude transcript fork.
- The intake-off wait helper counted even a completed merged follower as pending. Its null idle timings indicate a 24 s polling timeout. The answered lead and mergedInto reference explain why this is not evidence of failed delivery. No desktop or mobile page errors or server tracebacks were recorded. Stub runs logged chat-naming warnings.
- [Mobile off](off/mobile.webm) at 9.81 s shows waiting with only Stop. Chat's s6a_mobile_chat_queued.png has three 20×20 targets at x=284,306,328. [Mobile on](on/mobile.webm) at 11.41 s instead describes a second run. Both finish with the two mobile messages answered. Both desktop Screen samples counted zero per-message controls.

## Reproduction scope

Python 3.11.18, Playwright 1.66.1, Chromium 156.0.8078.79, Linux, system FFmpeg. Each run used the staging tests/browser/test_concurrency_steering_ui.py live_board fixture, a temporary port, separate BOARD_DATA, BOARD_SELF_UPDATE=0, BOARD_NO_BROWSER=1 and disabled auto-provisioning. Browser recording started before navigation at 1440×900 or 390×844. No production service was restarted.

For historical cases the fixture launched server.py in a git archive of f03cdc91. Controlled CLI processes supplied Claude stream events, Codex app-server steering and slow exec output. The fork used a synthetic saved Claude transcript, 1.2 s intake settle, 5.5 s main and 7 s intake. The cloud case seeded cloud=true in disposable ORCH state. No provider session started. For staging use the [probe](../t683-artifacts/staging-2026-12-19/probe_staging_recheck.py.txt) with local import and Chromium paths, exec sleep 8 s for SLOW and 5 s for intake, steering off, orch_intake false then true. For true send TAG4b before TAG5. The probe's intake boolean looks for a lane-level run field. Use the message states, decisions and viaFork to determine actual intake activity.

The independent staging regression command with BOARD_CHROMIUM=/usr/bin/chromium and temporary BOARD_DATA and BOARD_UAT_OUT was `uv run pytest tests/test_steering.py tests/browser/test_concurrency_steering_ui.py -q`. Result was 37 passed and 7 subtests passed in 70.79 s. These tests use controlled engines. The original files, command audit and signed-in routing remain distinct from this replacement evidence.

## Host evidence index

The [historical and staging manifest](manifest.json) covers 108 entries.
The [host manifest](host/manifest.json) adds 40. Compare SHA-256 against
Git blob bytes because Windows can convert line endings in text files.
All 148 matched before submission and all 25 WebMs decoded. The original
four missing WebMs are outside both counts.

| Trial | Chat | Screen | What the recording establishes |
|---|---|---|---|
| Local Codex | [desktop](host/codex/1440.webm) | [phone](host/codex/390.webm) | MAPLE43 completes with separate BIRCH44 and CEDAR45 replies. |
| Local Claude | [desktop](host/claude/1440.webm) | [phone](host/claude/390.webm) | Weekly limit. Fork and retry failed. |
| Cloud with ordinary follow-up | [desktop](host/cloud1/1440.webm) | [phone](host/cloud1/390.webm) | MAPLE43 then BIRCH44 through fresh intake. Screen still says working during summarization. |
| Cloud with Send now | [desktop](host/occupied2/1440.webm) | [phone](host/occupied2/390.webm) | Monitoring stopped, BIRCH92 answered, CEDAR93 remained queued. |

Use the [ordinary Cloud harness](host/host683.py.txt), [interruption harness](host/interrupt.py.txt)
and [reconstructed local harness](host/local_trial.py.txt) as described in section 7.
