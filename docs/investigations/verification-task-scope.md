# T733: verification task scope investigation (incomplete)

Cloud baseline: origin/main `3010dac`; isolated worktree
`.worktrees/verification-task-scope`, branch `fix/verification-task-scope`.
No application or prompt changes have been made. No live Board data was accessed.

## Required behavior

Operational changes and originally required live trials must retain the real
behavioral verification requirement. A title, agent self-scoping, clean closing
fields or a future-thread reference cannot waive it. Actual user/plan delegation
and read-only evidence limits must be evaluated against original requirements.
Closing fields and the user's acceptance decision must remain intact.

## Current source and provenance

`board/textrules.py::verification_gap(answer, summary)` says:

> An explicit admission of missing operational proof cannot be scoped away.

It splits `answer + "\n" + summary` into sentences, applies live/skipped and
mock-only patterns, and returns the first matching sentence. It receives no
original task or change ownership. `not_finished` invokes it before `_open_items`.
Other callers are decision application, auto-accept guards/proof, and late-summary
withdrawal. A safe implementation must cover all those entry points consistently.

`prompts/decision-engine.md` says:

> Operational code/config changes require live behavioral verification.

The code's unconditional scan is broader than that quoted prompt requirement.
This observation alone does not establish that either reported real thread should
be considered complete.

PR #574 (merged as `e6e5f1e`) introduced the guard, late-summary continuation and
cloud ownership attribution together. PR #563 documents the earlier missing native
command ownership evidence. Their ownership gates are outside this task's fix
scope. Repository history and PR title/body lookup did not expose T721's work;
absence from these sources is not proof no concurrent work exists.

`status.first_task` returns only a shortened first message (3000 characters).
Completion must not infer the absence of an original live requirement from such
a truncated view. `ownbranches.of` can backfill persisted ownership from logs;
absence of ownership records alone is not proof of no operational changes.

## Reproduction on baseline

These are synthetic real-function observations, not reconstructed thread reports.
Each answer included `GOAL REACHED: yes`, `LEFT: nothing`, `NEEDS YOU: nothing`.
Both `verification_gap` and `not_finished` returned the matching admission:

| Current answer / summary | Result |
| --- | --- |
| Read-only source audit complete. The live runtime check was not performed. | Blocked: The live runtime check was not performed. |
| Implemented the runtime change. Live verification was skipped. | Blocked: Live verification was skipped. |
| Implemented the queue change. Tests are mock-only. | Blocked: Tests are mock-only. |
| Live runtime check passed. / summary: Live runtime check was not performed. | Blocked by summary |
| Previous report: blockquote Live verification was skipped. Current live runtime check passed. | Blocked by blockquote |
| Live runtime check passed. / no summary | No unfinished reason |

Reproduce by calling the two functions with the table's strings plus the closing
fields. This establishes current scan behavior, not whether the original task's
proof requirements have been met.

## Missing evidence and unfinished verification

The checkout contains neither T670's original task and actual latest report nor
T584's original task, authoritative plan assigning acceptance to T587 and actual
latest report. The user describes them but explicitly requires inspection rather
than assumption. T721's current work is also unavailable here. Requested those
sources in-session before choosing exemptions or editing application code.

The focused command `pytest tests/test_t667_cloud_verification.py -q -p
no:cacheprovider` could not start: `pytest: command not found`. No tests passed by
virtue of that command. No isolated real-server/disposable-repository verification,
full required suite, PR CI or main CI has been performed. No completion fix is
claimed. Next work needs the original records/plan and T721 context, followed by
a narrowly scoped implementation, positive/negative behavioral tests and real
server/repository verification. Do not waive proof requirements using this note.
