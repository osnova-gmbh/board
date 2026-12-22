# Subscription cloud execution

Cloud execution uses the user's signed-in subscriptions. The board does not use OpenAI's metered Agents API, Gemini's metered Interactions API, or API keys for this feature.

## Default placement

`default_where` remains `cloud`. Eligible new Claude, Codex and Antigravity chats use their existing subscriptions. Native clients check account access. Codex and Antigravity cloud failures stay failed on their selected provider: they never authorize automatic paid API use or a restart on this PC. The existing Claude integration retains its configured continuity behavior.

The following work stays local:

- The board's live folder or data.
- A folder without a GitHub remote.
- An explicit `cloud: false` request.
- A task with a declared `local_why`, including local files, devices, browser sessions, Windows-only programs, local servers or unpushed work.
- An engine whose subscription cloud cannot be driven by the board's supported interface.

The orchestrator must declare PC dependencies before dispatch. The board cannot infer every hardware or file dependency from the folder alone. Existing local chats are not silently migrated.

## Claude

A Claude cloud thread runs in a Claude Code session on claude.ai. Its run on this PC (`board/runners/cloud_runner.py`) puts the message in with `claude --cloud` and reads the session's log about every 45 seconds through Claude Code's `RemoteTrigger` tool.

One process per board makes those reads for all its cloud runs (`board/runners/cloud_helper.py`, kept by `board/cloudhelper.py`). It holds one `claude mcp serve` and calls the tool there directly: no Claude Code start, no model call and no start-up hooks per read. The board starts it with its first Claude cloud run, starts it again when it ends, and it ends with the board. Only a run that was given the same Claude Code as the helper asks it.

Anthropic documents [running Claude Code as an MCP server](https://code.claude.com/docs/en/mcp#use-claude-code-as-an-mcp-server). Board discovers `RemoteTrigger` through `tools/list` and uses `tools/call` with `get_run_log`. The server command is documented. We have no published guarantee that every version or account exposes this tool or that manually archiving a session produces a particular HTTP status or event. Each runner requests its own log through the shared server.

- **Archive detection.** A 4xx or 5xx log response explicitly saying the watched cloud session is archived ends the watch on that read. A successful log can quote the same text without ending the watch. The HTTP 410 test uses wording observed on a refused send. It simulates a read refusal. If the provider only stops adding events, the silence watchdog still applies.
- **Fallback.** If the helper is unavailable, the tool is missing, or a log call loses its answer, the affected runner starts its own `claude -p` model call. This consumes model usage per fallback request. The runner tries the shared helper again on its next read. The one exception is a new session whose answer was lost: it is not made a second time, and the run ends with an error.
- **Usage limit.** A read through the helper still works while the account is out, so it no longer tells. Before a new session is made, and when a session has shown nothing new for five minutes, the helper asks the account with one small model call, at most once in five minutes for all runs together. A limit notice there ends the run as before, and continuity moves the thread on.
- **Silence.** The run writes a line only when its session shows something, or while the session's last event is under an hour old. A session silent for longer is closed by the run watchdog after its usual quiet time.
- **Off switch.** `"cloud_helper": false` in `board-settings.json` makes every read start its own `claude -p` again.

## Codex

Codex uses `exec --cloud --json`, or the equivalent standalone `codex-exec --cloud --json`. A saved ChatGPT login with Codex Cloud access is required.

The native client selects a cloud project from the local repository. `codex_cloud_env` optionally selects a saved cloud environment for new sessions. A thread may override it with `cloud_env` on creation or `env` when moved. Configure repository access, tools and credentials in Codex Cloud using the existing ChatGPT account.

The relay sends the prompt on stdin, preserves UTF-8 and line endings, reads JSONL events, and records the remote UUID in `cloudSid`. It never places that UUID in `codex_sid`, so returning to local work cannot attach to a remote conversation. Follow-up messages use `exec --cloud --json resume <UUID> -`. Changing provider, cloud model or environment does not reuse an incompatible remote conversation.

The native client owns cloud permissions. Local sandbox flags, hooks, approval bypass flags and API-key authentication are not passed to it. The existing grant restriction and after-the-fact cloud command checking still apply. API keys inherited by the board are removed from the relay child's environment.

Stopping the relay requests interruption on platforms with the native signal channel. On Windows it detaches the watcher; this is **not confirmation that remote execution stopped**. The session remains on the provider. This limitation also exists for the Claude cloud integration. No local or remote task is restarted automatically by the relay after a submission failure.

The live Codex Cloud JSON stream returned commentary and final answers but omitted the individual terminal steps, and reported zero token counts. Those counts do not establish that no subscription quota was used. The board records `cloudToolEvents: false`; its after-the-fact audit cannot inspect omitted commands. An acknowledged pending remote request receives the tool-wait deadline, without a fabricated heartbeat. Its final protocol event closes that wait. Commentary is treated as progress, so a client that disappears after a progress message is not mistaken for a completed answer.

### Cloud-only compatibility client

The installed Codex CLI 0.177.4 refused the live probe with:

> Cloud cannot enforce managed execution requirements

The machine's requirements file contains `features.in_app_updates = false`. OpenAI's cloud device-policy validator treats this client updater flag as an unsupported execution requirement. Windows selects the machine policy through the system known-folder API; changing a child environment variable does not provide a per-cloud exception.

The separate cloud client uses pinned OpenAI source commit `50c90d2e9294930c2a5ee77eb106498f1e2a096e` and [the reviewed patch](../patches/codex-cloud-updater-policy.patch). The patch exempts **only the false updater flag** from the cloud compatibility check. It retains that flag for client policy comparison and continues to reject other unsupported execution requirements. The machine's requirements file and installed local Codex executable are never edited.

Build with `python tools/build_codex_cloud_client.py`. This verifies the source archive, normalizes its stale workspace package versions without changing external dependency pins, builds with two workers, runs the three Rust policy regression tests, then installs only `.cloud-clients/codex-exec.exe` (or `codex-exec` on Unix). The cloud launcher prefers this separate client; local sessions continue to use their existing executable. `codex_cloud_executable` or `BOARD_CODEX_CLOUD` can select an explicit cloud-only client.

This is a maintained compatibility patch, not an upstream OpenAI release. The native source patch and tests must be reviewed again when updating its pinned version. Sources: [OpenAI's cloud policy check](https://github.com/openai/codex/blob/50c90d2e9294930c2a5ee77eb106498f1e2a096e/codex-rs/app-server-client/src/cloud_backend/auth.rs), [Windows machine-policy selection](https://github.com/openai/codex/blob/50c90d2e9294930c2a5ee77eb106498f1e2a096e/codex-rs/config/src/loader/mod.rs).

## Antigravity

Google provides subscription Remote Agents. This is different from Remote Control, which continues to execute on the user's own computer.

Antigravity CLI 1.5.30 explicitly rejects the old print transport:

> error: --remote-agent does not support --print yet

The new adapter creates a remote conversation using a private native terminal and a disposable no-tools handshake. Its first diagnostic UUID is provisional and cannot be resumed. The adapter waits for the handshake to finish, exits through the native handler and reads the actual exported resume command. Only then does ACP load that cloud conversation and send the real task over UTF-8 JSON-RPC. Follow-up messages use that same remote ID. `cloudSid` never overwrites the local `agy_sid`.

The adapter checks the remote backend identity and the replayed handshake nonce before sending work. It never uses ACP `session/new`, which creates a local session, or ignores a failed cloud load. Folder trust and sign-in are never approved automatically. Windows requires the board's `pywinpty` dependency. `antigravity_cloud_project` optionally selects an existing remote project; absent a setting, Antigravity uses the machine's default remote project. Native project/repository access and cloud tools must be configured through the user's Google account.

Remote session creation through the terminal plus cloud resumption through ACP is a compatibility bridge verified against CLI 1.5.30, not a documented end-to-end remote ACP API. Native output changes fail before the actual task is submitted. The board does not parse terminal screens for the task's replies or completion: ACP supplies those.

Important limits found in live testing:

- The account reported a maximum of five running cloud environments. Completing or cancelling a turn does not delete its environment. A capacity rejection is shown explicitly; there is no paid API or local execution fallback. Test conversations are removed after verification.
- This CLI version returns remote replies and turn status through ACP but omits remote tool-call events. The native CLI history confirmed `pwd` and `uname -s` ran, although ACP did not report their steps. Consequently the board's after-the-fact command audit cannot inspect those omitted steps. Provider permissions apply; permission requests received by the adapter are declined rather than silently approved. The board records `cloudToolEvents: false`.
- Pending remote turns receive the existing tool-wait deadline instead of the short thinking deadline. No observer heartbeat is fabricated. A remote request can still time out; a disconnected watcher does not establish that its remote task stopped.
- Stop sends ACP `session/cancel`. Cancellation is confirmed only when the outstanding turn returns `stopReason: cancelled`. A timeout or disconnected client does not count as confirmed cancellation. Stopping a turn does not stop or delete its environment.

Sources: [Codex with a ChatGPT plan](https://help.openai.com/en/articles/11369540-using-codex-with-your-chatgpt-plan), installed native help, [official Codex cloud execution source](https://github.com/openai/codex/blob/main/codex-rs/exec/src/remote.rs), [Antigravity Remote Agents](https://antigravity.google/docs/remote-agents/), [Antigravity ACP](https://antigravity.google/docs/ide/extensions/acp/) and [ACP tool calls and permissions](https://agentclientprotocol.com/protocol/v1/tool-calls).

## Validation scope

Regression coverage uses isolated temporary data and deterministic CLI stand-ins. It checks placement, provider identity, incompatible session changes, launch/resume arguments, large Unicode messages, subscription-only authentication, failure reporting and pre-launch stopping. Live subscription execution requires the user's account and environment; stand-ins do not establish that a particular account currently has provider access.

Live Antigravity verification on Windows on 14 December 2026 established new cloud creation, a returned reply, a follow-up command turn (`/home/person`, `Linux`), and confirmed cancellation. The native history independently confirmed the remote terminal commands and interruption. Disposable Antigravity cloud environments were removed; the two local test records were kept at the user's request.

Live Codex verification established cloud creation (`BOARD_CODEX_CLOUD_OK`) and a follow-up on the same cloud UUID returning `Linux` and `/workspace/osnova-gmbh/board`. The separate native client built successfully and all three Rust cloud-policy regression tests passed. The local requirements file was verified byte-for-byte unchanged, with `in_app_updates = false` still present. No separately billed API request was used.

The implementation and tested native client are preserved on an isolated local branch. They have not been merged, deployed to the running board or used to migrate existing chats. Integration must copy the tested cloud-only binary into the live board's `.cloud-clients` folder (or configure its explicit path) and install the Windows `pywinpty` dependency in the board's Python environment.

## Branch ownership evidence (T630)

Native cloud merging requires GitHub's own record of the push plus evidence from the requesting thread's run. The
latest update of the PR branch in GitHub's repository activity must be a push or branch creation by the signed-in
account (which also authored the PR), on the exact ref, with the PR head as its result, inside one of this thread's
native runs (between its recorded start and end, after the thread was created). Together with that record, one of
these must hold for the same run:

- a saved successful origin-push command for the branch, as below; or
- the branch is the one Board assigned in that run's saved `run.json` before launch (`feature/<32 hex>`), and the
  native session completed, reported that head and failed nowhere. Live native streams omit command steps (see
  below), so this is how a native thread normally proves its push.

PR authorship, commit/PR dates, branch names, a branch the agent chose itself, answers and green checks do not prove
the push on their own. For the command path, the check reads Board's recorded `usage.jsonl` launch row (exact thread,
run and repository, no guessed or backfilled context), then the corresponding `logs/<thread>-<run>.jsonl`. A command
start and its matching successful completion must occur in that same log. Explicit cwd/`git -C` context must resolve
to the recorded repository. A fork push URL, force push, dry run, compound command, missing completion or
quoted/nested event cannot grant it.
The existing trusted Board launch/log storage is the boundary; no arbitrary log upload or provider-history importer
is introduced. This does not authenticate files forged by someone who can modify Board's trusted storage.

Two recording failures are covered. An existing empty or legacy ownership cache previously stopped log backfill;
native verification now reads the saved receipt even when the cache exists. Native verification also previously
overrode observed command ownership using PR metadata, which could reject real pushes involving older commits or
accept unrelated work from the same GitHub account. It now uses the saved command evidence instead of those heuristics.
Verified recovery persists through the normal ownership writer and records the source run, log and tool ID. Repeated
verification is idempotent. Non-native Claude/Pi/Antigravity command recording and the landing/CI/head gates remain.

Investigation of the pinned [native source](https://github.com/openai/codex/tree/50c90d2e9294930c2a5ee77eb106498f1e2a096e/codex-rs)
also found that `exec/src/remote.rs::run_turn` prints only the thread ID at startup and resumes with
`exclude_turns: true`. `cloud-client/src/activation.rs` excludes turns from activation. Although
`cloud-client/src/items.rs::CommandSummary` contains real command and result fields,
`app-server-client/src/cloud_backend/events.rs::item_summary` explicitly drops `CommandExecution(_)` with
`return None`. A stream containing only commentary cannot be reconstructed into command evidence. Saved `run.json`
launch configuration contains no remote execution receipt.

This isolated checkout contains no saved creation/push runs for T584 (board-app PR 11) or T911 (cogit-core PR 243).
Their ownership remains an explicit evidence gap; neither is attributed by this repair. On the machine holding the
trusted data, the normal native ownership check can recover matching saved receipts after this code is deployed.
If neither proof matches, it fails closed: continue the same thread, push the task commits to the fresh feature
branch Board assigns to its run (or use a command-reporting runner), then open its PR and wait for green.
Selecting local execution remains the user's choice. Do not replay commands or edit ownership files to claim a branch.

Behavioral verification uses actual Git creation and successful pushes to disposable bare repositories, with a
network-free transport mapping for the test GitHub origin. Tests serialize the executed commands and real results,
then exercise saved recovery, stale caches, replay/mismatch rejection, thread/run/repository binding, protected/shared
branches, forks and the existing HTTP landing gate. No live registry or blocked PR is modified. Code scope is ownership
provenance and diagnostics; no prompts, cloud resume, permission matching, repository rules or landing routes change.

Native relays pass on every command step their provider reports. The Codex relay opens Codex's plain
`/bin/bash -lc '<command>'` wrapper (kept as `shell_command`) and moves the remote workspace path to `remote_cwd`.
That path does not exist on the PC, so the command is bound to the thread's folder from its launch row, as a Claude
cloud session's commands are. The Antigravity relay counts a completed tool call with a non-zero `rawOutput` exit
code as failed. `cloudToolEvents` stays `false`: the live streams above omitted steps, and only reported steps can
prove a push.
