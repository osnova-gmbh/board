# Native Codex Cloud unresolved turns (T635)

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

Run admission, retry scheduling and expired retries respect the blocked wait. Legacy active/uncertain errors,
unconfirmed remote stops and saved cloud disconnections also block without altering their saved messages. User stop
holds and closed (`status: done`) threads are preserved. No local execution, new session or paid API fallback
is introduced. T614's saved model/environment selection remains intact. T630 PR #563 at
`37df3763325c73712c3330bc8ebb5ea3e9cdf188` was inspected: it changes `board/cloudmerge.py`,
`docs/subscription-cloud.md`, `tests/test_cloud_branch_evidence.py` and `tests/test_cloud_merge.py`.
Those ownership rules and evidence paths are untouched.

There is deliberately no timed automatic resubmit or guard-clear button. This CLI cannot safely collect an
already disconnected turn's result. Reconnection requires a future supported attach/status interface that binds
the original request and terminal result; a human merely seeing an idle thread is insufficient to deduplicate
an uncertain submission. Existing guards remain until verified recovery is implemented. No live guard was cleared.

Synthetic subprocess regressions cover active turns, uncertain acknowledgement, matching result collection,
wrong-thread rejection, EOF/unknown status, stop-before-launch, legacy failures, held/closed work, concurrent
claims and expired retry races. They do not prove live provider access or live reconnection support.
