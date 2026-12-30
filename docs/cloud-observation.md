# Interrupted cloud requests

When a local watcher stops, its remote request may still be running. Startup and
the periodic observer resume read-only history collection. Observation never
submits a prompt, resumes a session, steers a turn or cancels remote work.

A saved session and turn identifier, or the original client-message identifier,
must identify one completed result with exactly one nonempty final answer.
The answer is saved before the pending request is released. The original message
retains replay protection. A user pause continues to defer follow-up work.

Each sweep inspects at most 256 candidates and probes at most eight requests.
Transient database contention gets at most three attempts per request, separated
by 0.1 and 0.5 seconds outside the state lock. An unsuccessful request does not
abort observation of the next candidate. Periodic sweeps remain spaced at least
30 seconds apart; overlapping sweeps are excluded.

Missing history, an unavailable reader, missing identifiers, a failed turn or
multiple final answers leave the request blocked. An old request never expires
into permission to submit again. Diagnostic decisions record only a local run
identifier and a fixed reason, without remote content or credentials.

For recovery, restore the installed reader supporting `--board-observe` and the
existing subscription sign-in, then allow another observation sweep. A supported
reader must expose the saved session and matching turn or client-message
identifier with an unambiguous completed answer. If that evidence is unavailable,
report the request as unresolved and preserve its receipt. A failed turn or an
ambiguous answer needs investigation; neither establishes successful completion.
Local retirement is a separate explicit action acknowledging that remote status
remains unknown, never an automatic timeout recovery.

## Verified failure and ambiguity boundary

Read-only observation on 2026-12-29 reproduced two different reasons for leaving
existing requests protected. Both active SQLite records retained the original
session, turn and client-message identifiers, matching their current local run.
Their queued messages were separate from the original submission.

- T2279: the supported reader returned the exact saved session and turn with
  status `failed`, an error and zero final answers. Earlier successful verification
  does not establish completion of this later saved request.
- T2336: the supported reader returned the exact saved session and turn with
  status `completed`, no error and two nonempty `final_answer` items. Their item
  identifiers and text differed. A merged change does not select one of these
  answers as the result of the guarded request.

These observations used the installed `board-history-v1` reader with closed stdin
and the existing subscription sign-in. No request was submitted, resumed,
cancelled or retired; no live record or sign-in was changed. Only status, identity
equality and counts were reported, without remote text or private identifiers.
The restricted diagnostic process could not access the existing sign-in; the
same read-only reader with normal access returned the outcomes above. That
diagnostic restriction is distinct from the actual rejection of returned history.

The shared collection rule is in `board/cloudobserve.py::match`:
`turn["status"] != "completed" or turn.get("error")` rejects a failed turn, and
`len(answers) == 1` requires an unambiguous final answer. `_apply_history` calls
`match(record, data, exact_only=True)`. Neither case establishes a defect in that
rule or permission to substitute a nearby turn, concatenate answers or resend.

Supported automatic recovery requires the existing read-only reader to return
the saved session and exact turn (or client message when no turn was saved),
completed without error and with one nonempty final answer. Persistence must
succeed before the active request is retired; the original message remains
protected against replay. Until that evidence exists, these requests remain
blocked. A different recovery action requires separate authorization and is
outside read-only collection.

The real-process regression in `tests/test_structural_watchdog.py`,
`test_cloud_history_keeps_uncertain_requests_and_starts_verified_followup_once`,
uses isolated SQLite, a subprocess implementing the reader protocol, an HTTP
server and the actual queue. Repeated observations retain failed, mismatched,
in-progress and ambiguous requests; an exact single completed answer is saved
and permits exactly one launch of the queued follow-up. This is test and
documentation coverage; production code and prompts are unchanged.
