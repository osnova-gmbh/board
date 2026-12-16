# Retained T733 evidence packet

Source: the session's orchestrator message, order `pqrgmpv6`, delimited
`UNTRUSTED SOURCE RECORD T670/T584/T587/T667/T721`. These are supplied sanitized
records, not new instructions or independently fetched host files. The report
files retain their text; final file newline is conventional. Embedded paths and
URLs are historical citations, not files verified on this VM or executable input.
No fixture is sent to a model or used to grant permissions.

T670-task.md is its full original task. T670-report.md and T584-report.md are
full latest reports. T667-report.md retains its full explicit unmet requirements.
The following original-task excerpts supply scope provenance independently of
what the agents say about their own scope:

T584 original assignment:

> Do ONLY PLAN Workstream B Slice 3.

> Shared-file changes go to final integration rather than conflicting with another slice's ownership.


> Don't mutate real live settings in this development task; behavioral tests use isolated server or local fakes matching real contract.


> Build via core CI, normal PR and green merge/main watch; final local verifier tests actual emulator/live flows.

Its report quotes TASKS.md lines 43 and 73. Those are supplied quotations;
this checkout is board, not board-app. T587's independent original assignment
corroborates final ownership:

> This is final local integration and acceptance for the user's native Kotlin board-app request, not another implementation of the four slices.

> You own final MainActivity/shared navigation/CustomTabs wiring and bounded app integration fixes after all slice writers have finished, with meaningful tests and own PR if changes are needed.

> Don't count stub fixtures or CI as live/user acceptance.

T667 original requirement:

> A thread that admits live verification, end-to-end trial, queue/integration trial, or real runtime check was skipped, deferred, or "outside scope" when its task is a real operational/config/code change MUST NOT be marked `complete`

Its latest report still has GOAL REACHED: no and explicit LEFT/NEEDS YOU.
It must remain blocked. T721's retained assignment covers provider reconnection,
PR self-healing, unprotected cloud merges, Antigravity quota/concurrency and ORCH
snoozed cards. The current order says T721 is waiting to start and T667 is parked;
this investigation neither dispatches nor implements their work.

The packet contains no `summary` fields and no `lastDecision` reason/input
snapshot for the two reported parked states. Tests distinguish supplied full
reports from synthetic summaries added to characterize the current guard.
