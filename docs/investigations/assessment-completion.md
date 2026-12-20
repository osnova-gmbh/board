# Delivered assessments and operational readiness

T1539 continues from staging. No remote T1539 branch or PR was found; the old
provider's unpushed VM files are unavailable. Existing investigations T733 and
T859 describe related predicates but deliberately changed no production guard.

## Diagnosis before implementation

On staging, a sanitized offline report with ten discovered skills, seven valid
receipt pairs, 25 files matching pinned source, 76 passing tests and one evidence
identifier failure returns `has_live_verification_proof == False`. Adding the
honest sentence `Live queue trial was not run: this is a read-only assessment.`
makes both `verification_gap` and `not_finished` return that sentence.

The predicates have no assignment context. Guarded auto-accept additionally
requires a wholly successful execution report: any failed evidence check vetoes
even independently reported successful checks. Decision application converts the
gap to an operational trial instruction; late summary withdrawal independently
enqueues the same instruction. Neither path distinguishes completion of an
assessment from readiness of the system being assessed. Rewording summaries or
raising retry limits would leave both causes intact.

These are sanitized reproductions from the task brief, not exact replays of T1241
or T1233. Their actual messages and decision snapshots are not available here.
All experiments use isolated BOARD_DATA; no production state is read or changed.
