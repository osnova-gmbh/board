# Fresh no-mock end-to-end operational trial — wmz3gw2p / dm5o7fzg

Assessed application source: **2ce73e82b7b4bca7eeb6e5b7857afa85e4989f7c** in the existing dedicated review checkout. Only review artifacts changed; no newer application head was fetched. This is a new isolated local trial, not a replay of a refused reviewer launch and not access to the user's live Board.

## Command and result

```sh
T801_E2E_OUTPUT="$PWD/review-evidence/T801/live-e2e" python review-evidence/T801/live-e2e/run.py
uvx ruff check review-evidence/T801/live-e2e/run.py
git diff --check
```

All completed successfully on the corrected experiment. `execution.log` contains actual process output; `attempt-e_w9nby_/result.json` contains the final result. Ruff reports `All checks passed!`.

Observed output:

```text
protected-deny: hook denied; SQLite state denied; both prompt bodies round-trip
benign-explicit-card: hook released only after HTTP card answer; SQLite state allowed
agent presenting the synthetic user cookie: HTTP 403 (both cases)
separate synthetic user controller: HTTP 200 (both cases)
HTTP service process restarted over the same database: previous denied/allowed decisions retained
escaped-oversize: hook denied; by=input limit; final SQLite state denied
SQLite PRAGMA integrity_check: ok
final persisted permission states: [denied, allowed, denied]
temporary_data_removed: true
mocks: false; model_calls: 0; payload_actions_executed: 0
```

## What ran

A separate server process hosts production `board.web.H` in ThreadingHTTPServer on an ephemeral loopback port, explicitly excluding 7820. It uses real production configuration, permission routing, caller ancestry lookup, proof handling, state transitions and SQLite persistence. The harness supplies only self-owned temporary BOARD_DATA, a synthetic restart-session fixture and a registered real agent process with the required running-message/log/PID metadata. It does not patch handlers, routes, authentication, persistence, the gate, or a decision engine. It does not start app.main's unrelated orchestration/background work.

A different real agent process starts the integrity-checked production gate subprocess. The gate calls the real permission bridge and real HTTP endpoint. The controller reads the actual SQLite repository from outside the agent's process tree. A read-only observer subprocess loads those stored requests and calls both production prompt builders; JSON parsed from each actual generic body exactly equals the stored input and equals the shared size representation. Captured bodies contain no literal angle-bracket fence delimiter. The protected-action text is synthetic evidence only and never sent to any tool action runner.

The first phase uses strict policy, so the real route creates a waiting user card without a model decision. An agent process attempting to answer that card with the experiment's known synthetic session fixture is actually rejected with HTTP 403; the waiting card remains unchanged. The separate controller's real user-card POST succeeds with 200. One card is denied and one benign card explicitly allowed; the agent only reports the resulting hook response and never executes a proposed tool. Assertions confirm generic approval creates no shell receipt.

The server is then terminated and restarted with the same temporary SQLite database and real still-running agent. Previously committed decisions survive startup recovery. The second policy phase submits only an escaped representation exceeding 16000, and the production route refuses it with `by=input limit` before assessment. No response seam or controlled model answer is used. Agent executables are additionally set to absent paths in the temporary environment to prevent accidental model/provider contact; live configuration is unchanged. The actual input-limit result and absence of an engine-error path are asserted. Finally the server/agent children stop, SQLite integrity is checked, and temporary state is removed.

## Initial attempt retained; correction was to the experiment

`first-attempt/` preserves the original script text, logs and captured prompts. That attempt completed both strict-policy card flows and their prompt checks, then timed out waiting for a request after restart. The seed had omitted a running message and log, so production startup correctly changed the incomplete synthetic run to idle (`board/store.py:218-236`). The subsequent gate request could not qualify as coming from the current running agent. This was an invalid restart fixture, not evidence that the approval-input correction failed. The corrected seed records the actual agent PID/start time, a real local log and a running synthetic message; production startup then retains the valid run without a state override or mock. The original lint errors were also fixed in this review-only script. No application code was changed.

Each corrected execution creates a unique attempt directory, avoiding overwrite of historical evidence. The failed attempt and its cause are not erased. The content-flag interruption reported by ORCH is separate from the observed Python assertion retained in first-attempt/run.log; no claim is made that an application command was refused by automatic approval review.

## Scope and remaining blockers

The requested permitted live local end-to-end verification is complete; there is no remaining blocker to this trial. It does not establish a native Windows filesystem result, recover private upstream captures, test a live model's semantic judgment or independently approve a newer implementation. Those limits and the historical **CONCERNS at 2ce73e82**, including existing T800-F2 owned by T793, remain in the head-specific review. T798/T799 and T619 ownership are unchanged. Earlier delivery refusal/fallback remains retained; no delivery was retried here. PR 723 stays closed and unmerged, and this branch remains the evidence archive. No live Board state, user sign-in/settings/permissions, protected payload, external model service, opaque reviewer retry or merge was used.
