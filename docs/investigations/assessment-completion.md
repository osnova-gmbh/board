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

## Runtime reproduction and fix

The recorded [before](../evidence/assessment-completion/before.json) run uses an
archive of staging `06f7dd4f1583`. Both sanitized reports become `continue` and two
operational-trial instructions are persisted in the real queue. The final
[after](../evidence/assessment-completion/after.json) run offers completion for both
and persists no queued retries after eight late-summary/startup scans. HTTP 200
state agrees with a separate SQLite store read; the report text, including release
HOLD, is unchanged. Neither thread is closed or auto-accepted by the experiment.

The numbers about skills, receipts, source files and assessment tests are fixture
inputs from the task brief. They are not measurements of this Cloud computer.
The measured behavior here is Board's decisions, HTTP state, queue and SQLite.
The [cases](../evidence/assessment-completion/cases.json) and
[runtime harness](../evidence/assessment-completion/runtime.py.txt) are retained.
Run the harness with the project Python, passing source checkout, cases JSON and
a fresh output directory. It creates an independent committed Git repository and
starts production `app.Server`/`web.H` on an ephemeral loopback port. An actual
helper dependency keeps negative-case continuations queued without starting a
provider. No completion, queue, storage or HTTP function is replaced. No provider
or semantic model verdict is claimed by this run.

An initial harness attempt put its assessed directory below the feature checkout
without an independent Git repository. Git found the parent implementation diff
and the review gate started a reviewer; that attempt is excluded from evidence.
The reviewer was stopped and all recorded final runs use an independent repository.

`board/assessments.py` now derives a narrow contract from the full, user-authored
assignment, not from titles, research labels, agent assertions or quoted examples.
It requires an explicit read-only audit/assessment/review and permission for adverse
results. Operational instructions (including quoted requests), substantive later
user instructions and operational report claims deny the exception. Branch
ownership locates the work to measure; a branch holding only delivered documentation
does not itself establish an operational change. Unknown/mixed wording retains
the old operational guards.

Concrete performed evidence in the report is required; a summary cannot mint it.
Ordinary prose and measured test output work without a special Evidence label;
unresolved findings and readiness HOLD do not require a special heading either.
Documented assessment findings can be adverse, including a failed measured scan.
Missing reports/artifacts, unsupported report evidence, explicit requested report
counts and the ordinary closing fields still block completion. Semantic validation
of arbitrary claims and task-specific citations remains the decision engine's job,
as for the existing operational text guards; this is not artifact attestation.

Every decision/startup/late-summary path uses the same policy. Guarded acceptance
also measures actual Git work: non-document changes and non-green CI state restore the
original operational guards even when there is no ownership record or reported
change. A real runtime.py edit and a real board-settings.json edit are negative
tests. The same measurement protects manual proposals when auto-accept is off.
A real report branch is a positive case; green documentation CI does not turn an
assessment finding into an unfinished implementation check. The review gate retains
measured-code/non-green-CI and independent-review requirements;
only an assessment subject's inferred pending-check label ceases to be a veto.
Default manual acceptance, pending user messages, active probes, permission cards,
user holds and already-closed threads retain their existing handling.

The real stale-note reproduction initially withdrew completion for
`Still open: live queue verification was not performed`:
[before](../evidence/assessment-completion/stale-summary-before.json).
The [final run](../evidence/assessment-completion/stale-summary-after.json) retains
completion. A clause that also names missing required reports remains a blocker.
Summary/decision prompts now distinguish delivery from subject readiness, keep
findings visible, and receive the full assessment assignment/report in data fences.

## Validation and boundaries

- Final assessment regressions: **14 passed, 23 subtests passed**, plus five architecture
  tests. These include
  real HTTP/SQLite, real Git runtime/settings mutations, the actual acceptance
  timer, stale notes, unlabelled prose, unsupported/hypothetical evidence, quoted
  trial requirements and a requirement beyond the old 3,000-character task limit.
  Incomplete closing fields still block completion; their repair does not invent an
  operational trial absent from the original assessment contract.
- The complete local Python gate on application head `3343f9b5` passed **3,645
  tests, 1,203 subtests**, with five existing skips, plus all six static gates.
  The first full browser phase passed 84 cases and hit two navigation/screenshot
  timeouts under three workers; the browser phase is retried serially without
  source or timeout changes. CI's full UI gate passed on that same application head.
- The serial browser phase subsequently passed **86 tests** with the original
  timeouts. Its attempted cache receipt was correctly rejected because follow-up
  changes occurred during that run; it is not represented as a complete gate
  receipt for a later head. Fresh CI checks bind the final commit.
- CI additionally found that the new module needed an entry in the existing
  architecture inventory. `assessments` belongs to orchestration (it consumes
  authority/core helpers and is consumed by decisions/summaries). Registering it
  changes only test inventory and this record; application source stays identical.
- Assessment, runtime/settings mutation, stale-note and bridge tests: 33 passed,
  22 subtests passed before the additional acceptance-timer regression.
- The first broad gate used its default six workers on this four-CPU instance:
  3,462 passed, five skipped, 1,101 subtests passed; one existing bridge timing
  assertion failed (1.477 seconds against 0.4). The complete bridge suite passed
  in the isolated targeted rerun. No timing threshold or test was changed.
- The final required gate uses the supported `BOARD_TEST_WORKERS=3` override:
  `uv run python -I scripts/pre_pr_check.py --base origin/staging`. Its final status
  is reported with the PR and CI for the pushed head, not inferred from the partial run.
  An early rerun was explicitly interrupted for the final evidence-format correction
  and is not counted as a pass. An ad hoc unsharded prompt-test combination also
  exposed a legacy fixture replacing `summaries.summarize` across files; the
  failover file passed alone (two tests, three subtests). Existing tests were not edited.
- Real Chromium scale/navigation test `tests/browser/test_ui_e2e.py::test_board`:
  one passed in 79.61 seconds. Desktop and phone screenshots were visually inspected:
  [desktop](../evidence/assessment-completion/desktop.png),
  [phone](../evidence/assessment-completion/phone.png).
  [Output](../evidence/assessment-completion/browser.txt) retains measured cold load,
  state payload and warm stats results. This is UI regression coverage, not a new UI design.

The exact historical T1241/T1233 reports/decision snapshots are unavailable here;
the sanitized reproduction establishes these failure mechanisms, not their complete
historical timelines. No production thread, live state, settings, approval, release
or closure was edited. Source changes are proposed through one staging PR.
