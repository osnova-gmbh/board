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
