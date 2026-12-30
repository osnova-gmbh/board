# Read-only native Cloud recovery

Rebuild the pinned standalone client with `python tools/build_codex_cloud_client.py`. Check that
`codex-exec --board-observe` prints `board-history-v1`. The unmodified exec client lacks this capability.
The relay records the client user-message ID immediately before submission and the turn ID after acknowledgement.
Neither event includes prompt text.

After a watcher exits, Board checks up to eight eligible sessions per pass, at least 30 seconds apart.
The observer calls only `thread/turns/list` and `thread/items/list` using the subscription login. It examines the
latest five turns and at most 50 recent items per turn. It never uses exec resume to inspect state.
It accepts one terminal final answer bound to the saved session and exact turn ID, or to the client message
ID when acknowledgement was lost. Board persists the recovered answer before retiring the submission guard.
History probes use closed stdin and can run from Board's folder if the original worktree is missing.

On a user or orchestrator hold, Board can save a completed answer with an exact session and turn or
client-message match for the current run. It clears the unresolved-request banner and preserves the hold,
its controls and the queued instructions.
Queued native Codex Cloud turns stay queued until the hold is lifted.
Prompt-text similarity and older receipts without a turn or client-message ID cannot recover a held answer.
The observer leaves unknown and refused requests guarded while held. Windows verification and merge handling
for an answer collected on hold are deferred until release. Closed threads, proposed work and messages
explicitly stopped by the user remain outside recovery.

## Active-turn refusals and delivery

The pinned client's exact stderr preflight error, before any native event on resume, establishes that
the client did not call TurnStart. The relay records `refused-active` on the existing guard. Board keeps
the original message ID, send key, text and attachment markers in the queue. SQLite projects that message
into inbox and outbox in the same transaction. The messages table remains the source for dispatch.

The observer waits for terminal history from the same session, including the blocking turn ID if seen.
It retires only the refused run. The ordinary queue then starts the oldest owner message, ahead of
automatic continues. Board never assigns another turn's answer to the refused message. Uncertain
acknowledgements, partial streams and quoted errors still require T721's matching result or explicit
abandonment. There is no timer-based resume or guarantee of remote exactly-once execution after an
ambiguous provider response.

After two minutes without usable history for a proven refusal, the observer checks subscription-cloud
continuity. If there is no eligible alternative it records a single warning and keeps observing.
A known running turn stays guarded. Startup checks the Codex auth file for a ChatGPT account ID and
logs `native-auth-account-id-missing` once per launch if unavailable. Refresh the ChatGPT subscription
login for the account running Board and ensure the patched standalone client is installed. File checks
cannot verify keyring-only credentials. No token is logged.

Startup also surfaces failed owner instructions mentioning active turns or thread/resume failure unless
a later answer to identical text exists. It reopens completed threads for attention and never resends
historical failures on the strength of an error string alone.

## Baseline guard and unmodified client investigation

### Native Codex Cloud unresolved turns (T635)

This change is code, not a prompt workaround. Board refuses another native submission while the previous
request is active or uncertain. It does not implement a private HTTP client or change the native Rust client.
No live tasks, data, credentials, settings or running Board instances were changed during investigation.

## Verified protocol boundary

Board's native subscription client (`codex-exec 0.177.4`, built from the pinned compatibility source below)
supports `--cloud` and `--json`; the equivalent full-CLI invocation is `codex exec --cloud --json`.
The limitation is the absence of a read-only native-thread status or attach-only command in that exec interface,
not an absence of cloud execution support. The cloud workspace's separate `codex-cli 0.172.0-alpha.2`
was inspected during investigation; its version/help do not describe the live Board's cloud-only client.

No supported read-only operation was established for T544 or T608's saved native thread
`6b215f18-cfd8-83eb-8f22-c95b23159041`, message `01a27ac7-180b-7c91-a415-12628287c42f`.
Their current remote state is unknown. Neither task was submitted, resumed, cancelled or changed for diagnosis.

There is a separate legacy `codex cloud status <TASK_ID>` command, whose help says **"Show the status of a
Codex Cloud task"**. The matching cloud-workspace CLI source
[`rust-v0.172.0-alpha.2/cloud-tasks/src/lib.rs::run_status_command`](https://github.com/openai/codex/blob/rust-v0.172.0-alpha.2/codex-rs/cloud-tasks/src/lib.rs)
uses `CloudBackend::get_task_summary`; its
[`backend-client/src/client.rs::get_task_details_with_body`](https://github.com/openai/codex/blob/rust-v0.172.0-alpha.2/codex-rs/backend-client/src/client.rs)
performs `GET` on `/wham/tasks/{task_id}` (or `/api/codex/tasks/{task_id}`). That legacy task interface does not
provide a documented mapping from the native thread UUID and client user-message id saved by exec. Board has
neither a legacy task id nor such a mapping for T544/T608. No UUID was guessed to be a legacy task id, and no
legacy task submission, apply or private HTTP request was attempted.

Board's separate compatibility client is pinned to OpenAI source
[`50c90d2e9294930c2a5ee77eb106498f1e2a096e`](https://github.com/openai/codex/tree/50c90d2e9294930c2a5ee77eb106498f1e2a096e).
The following source was read directly at that revision:

- [`exec/src/remote.rs::run_turn`](https://github.com/openai/codex/blob/50c90d2e9294930c2a5ee77eb106498f1e2a096e/codex-rs/exec/src/remote.rs)
  resumes with `exclude_turns: true`, then rejects `ThreadStatus::Active` with
  **"remote thread already has an active turn"**. It next issues `ClientRequest::TurnStart`, with a newly
  generated `client_user_message_id`. Thus `exec --cloud --json resume <UUID> -` submits a new turn; it is
  not a read-only status or reconnection operation. Board cannot supply a stable native message id for a retry.
- The same function deliberately wraps uncertain turn-start failures with
  **"Check Cloud thread {} (message {id}) before retrying submission"**. Only server invalid-params
  preflight errors bypass this wrapper. A local watcher exit is not evidence that the remote request failed.
- [`app-server-client/src/cloud_backend/mod.rs`](https://github.com/openai/codex/blob/50c90d2e9294930c2a5ee77eb106498f1e2a096e/codex-rs/app-server-client/src/cloud_backend/mod.rs)
  contains **"Cloud stream ended. Reopen the conversation to reconnect."**, retains `latest_status` through
  EOF, and supports attachment/recovery internally. These library operations are not an exec status/attach command.
- [`exec/src/lib.rs::should_process_notification`](https://github.com/openai/codex/blob/50c90d2e9294930c2a5ee77eb106498f1e2a096e/codex-rs/exec/src/lib.rs)
  admits completion only when `notification.thread_id == thread_id && notification.turn.id == turn_id`.
  Board relies on that native binding for its single child stream. Exec JSONL omits the native turn id.
- [`exec/src/exec_events.rs::ThreadErrorEvent`](https://github.com/openai/codex/blob/50c90d2e9294930c2a5ee77eb106498f1e2a096e/codex-rs/exec/src/exec_events.rs)
  exposes only `message`. The JSONL processor drops richer error metadata; Board cannot assume an error is
  retryable or that it proves remote termination.

## Implemented behavior and limits

Before launching native exec, the relay atomically claims a per-Board-thread directory under
`BOARD_DATA/cloud-requests/`. Its fsynced receipt binds Board thread/message/run, saved native session,
provider, model and environment. Thread-start events and uncertain-submit diagnostics update the receipt;
empty, torn or abandoned guards still block. Competing relays cannot both claim admission. Changing model or
environment cannot evade the unresolved guard and create a replacement session. Provider selection uses
`cloud.provider(thread)`, including the saved-engine fallback for an empty or null `cloudProvider`.

Collected request receipts remain on disk by Board message id, so replaying a completed message cannot submit it twice.
Only matching stream completion followed by a successful child exit and no reported error releases admission.
Stop, EOF, unknown errors, uncertain acknowledgement and active-turn rejection keep it blocked. A mismatched
native thread stops collection before another turn's output can be attributed. An error or local stop no longer
emits a false `board.finished`/remote-request-finished receipt. Even a known preflight rejection conservatively
retains the guard: availability is sacrificed where exec supplies no dependable acceptance receipt.

Run admission, retry scheduling and expired retries respect the blocked wait. Legacy runs block only when
Board's own `runs/<thread>-<run>/run.json` identifies a native Codex launch and its matching run log lacks a
successful terminal stream. The configuration, thread, run and log path must agree. Arbitrary past answers,
quoted errors, `launchSkills` alone and unrelated local/provider runs are never admission evidence. User stop
holds and closed (`status: done`) threads are preserved. No local execution, new session or paid API fallback
is introduced. T614's saved model/environment selection remains intact. T630 PR #563 at
`37df3763325c73712c3330bc8ebb5ea3e9cdf188` was inspected: it changes `board/cloudmerge.py`,
`docs/subscription-cloud.md`, `tests/test_cloud_branch_evidence.py` and `tests/test_cloud_merge.py`.
Those ownership rules and evidence paths are untouched.

There is no timed automatic resubmit. This CLI cannot safely collect an already disconnected turn's result.
Remote completion still requires a supported interface binding the original request and terminal result.

### Explicit local abandonment

For an idle native Codex cloud thread with an unresolved request, right-click its table row and choose
**abandon local cloud wait**. The page reads `/api/threads/cloud-request?thread=<id>`, asks for a reason, and
requires confirmation that remote work may still be running, old messages cannot be retried, and the thread
will remain on hold. Healthy threads do not acquire a new menu control.

The authenticated page POSTs `/api/threads/cloud-request/abandon` with the run and exact guard snapshot
`version`, the reason, and `acknowledge_remote_unknown: true`. This is a local abandonment decision, not a
provider terminal-status receipt. Agents, the orchestrator and a forged `source: "user"` cannot authorize it.
The expected run must match and the local watcher must be verifiably gone. Running/closed/proposed work and
stale requests remain blocked. No live request was abandoned during development.

A torn JSON receipt or an empty guard directory can be recovered through this same page control when Board's
saved native launch configuration identifies that exact guard/thread/run and its saved local watcher PID is
verifiably gone. The original damaged bytes are retained; the audit records reconstruction from the native
launch, and remote status remains unknown. Damaged guards require their exact freshly inspected snapshot.
A guard with no trustworthy native launch/PID evidence still fails closed: silently erasing an unidentifiable
request would lose duplicate-execution protection. The page explains that refusal instead of claiming recovery.

Abandonment records a `cloud-request-abandoned` user decision and archives the receipt/guard under
`BOARD_DATA/cloud-requests/abandoned/`. It retains permanent message replay identities, stops queued
messages, and persists a user stop hold before releasing the guard. If saving fails, the guard stays blocked.
The audit and tombstones are saved first, in their own board.db transaction; a failed save of the hold or the
board ending before the release leaves that audit in `abandoning` with the guard still active. Board finishes such
an abandonment at its next start (the hold is put and saved again first), and repeating the page's request on it
completes it while keeping the first request's audit (who, why, the hold before it). An abandonment staged by a
party that may not retire a request (the decision engine, before that was taken back) is not finished at start; the
page's or a supervisor's repeat finishes it in that party's name and keeps the first party as `staged_by`. Only the abandoned run's own
guard is ever released: a guard of a newer run stays active.
Existing user holds and provider/model/environment/session settings are preserved; an orchestrator hold is
superseded by the user stop hold, with the previous hold retained in the audit. No remote request is submitted,
resumed or cancelled, no session is replaced, and remote status remains **unknown**. Old message IDs cannot run
again. The user must separately release the hold and give fresh instructions before new work can start; this
may still encounter the provider's active-turn rejection.

### Receipt retention

The existing hourly cleanup loop runs a bounded compaction pass. Full collected receipts and released abandonment
archives older than **30 days** are migrated into `cloud-requests/history.sqlite3`, then their owned full payload
files/directories are removed, up to 500 receipts per pass. The SQLite transaction commits with full synchronization
before deletion. Recent records, active guards, unreleased/partially saved abandonment records, malformed records,
links/junctions and archives containing unknown files are left untouched.

The compact index permanently retains message replay keys and the run's minimal user-decision audit (who, reason,
time, session and unknown remote status). Replay checks and legacy-run retirement consult this index, so cleanup
cannot make an old request executable or turn a retired run back into a blocked legacy run. Minimal replay keys
cannot safely have a time-to-live: removing them would permit old requests to execute twice. This bounds full
receipt retention and filesystem growth while retaining the small safety ledger. A missing/unreadable index
never authorizes replay: a separately retained `history.required` identity fence detects a missing/replaced
index and prevents cleanup from recreating an empty ledger. Restore that ledger before continuing if it is lost.
Compaction failure keeps full records. No live receipt cleanup was performed here.

Synthetic subprocess regressions cover active turns, uncertain acknowledgement, matching result collection,
wrong-thread rejection, EOF/unknown status, stop-before-launch, legacy failures, held/closed work, concurrent
claims and expired retry races. They do not prove live provider access or live reconnection support.

Validation counts describe the environment of each run, not a cross-platform invariant. The earlier 3,210 passed /
2 skipped result was from this Linux cloud workspace. T661 reports 3,202 passed / 10 skipped on Windows;
platform-dependent skips explain why both numbers must retain their platform labels. Browser validation here
uses the installed Playwright environment and `/usr/bin/chromium`; reviewer tooling availability is separate.
