# T673 replacement progress

The complete T672 reports 5687, 5716, 5760, 5765, 5790, 6968, 6987 and 6996
were read before test edits. Report 5765's reconciled inventory supersedes the
original counts: 170 modules, 3,336 named functions, 3,547 collected cases at
`4d399242c9fa84ef244cbc2398fee03617738b35`. The corrected folder-discovery
classification from reports 5716/5760 is retained.

Implementation started from current main
`4d8c7a5f28feba4b29ec0a479e8cc3ede0fef73e`. Main's intervening additions and
changes are outside the pinned audit; no old receipt is presented as current
execution evidence.

## Completed replacements

- `test_thread_rename.py`: real production HTTP, registered child processes,
  actual decision logs, SQLite persistence, normalized titles and authorization.
  The menu interaction moved to `browser/test_rename.py` with real Playwright
  clicks, dialog acceptance and page reload, without intercepting requests.
- `test_unnamed_callers.py`: production route refusals for unregistered and
  registered work processes, with and without a browser cookie; real batch and
  rename effects; actual words-to-grants admission while a real process is busy.
- `test_cards_answer.py`: real temporary Git repositories, recovered waiting
  cards/proof files, actual permission admission, request answers and SQLite
  reads. Credential, mixed-command, changed/staged/CRLF and unsafe Git config
  boundaries are retained. The test only describes commands; it never executes
  credential reads or remote mutations.
- `test_cloud_merge.py`: real temporary Git repository and bare remote, actual
  ownership records, repository policy, head/check evaluation, worker dispatch,
  durable outcome queue and HTTP lock-availability check. Only GitHub reads and
  mutations are doubled at their external transport boundaries.
- `test_one_run_per_thread.py`: actual simultaneous HTTP requests, real spawned
  provider-boundary processes, queued work, request replay, cancellation and
  reloaded PID/run identity. The existing external Claude stand-in is the only
  double in these new tests.

The shared fixture runs `web.H` in a separate process with temporary BOARD_DATA,
real store persistence and OS process lookup. Setup seeds persisted scenarios;
it does not override production functions. Snapshot assertions do not flush or
save state, so they cannot conceal missing persistence. Processes and reader
threads have bounded cleanup. No production application code changed.

## Mutation evidence

The five rename mutations ran after the initial rename/caller replacements.
The two additional checks ran in a detached worktree at `3b640f3b`, then that
worktree was restored, checked with `git diff --exit-code` and removed. The main
checkout was never mutated while its full suite was running.

Each recorded mutant exited 1 with an assertion failure:

| Mutation | Observable failure |
| --- | --- |
| Rename caller identity always ORCH | Unregistered caller's rename returned 200 instead of 403 |
| Rename persistence omitted | Fresh SQLite read retained the old title |
| Title normalization omitted | Whitespace was retained in the saved title |
| Orchestrator guard bypassed | Registered work agents renamed with/without cookie |
| Title length boundary increased | A 121-character title was accepted |
| `_start_run` becomes no-op | No real provider process appeared after concurrent admission |
| `save_and_push` becomes no-op | Answered permission cards remained waiting in SQLite |

See `mutations/*.json` and their individual logs. All production mutations were
reverted before commits. These checks cover the listed replacements only.

## Remaining task scope

This is a work-in-progress subset, not completion of the 131 fragile-module
plan. Remaining work includes the large decision/policy/review flows, remaining merge
and webhook ownership/dispatch, broader security/relay routes, intake, restart and
handoff lifecycle, remaining synthetic HTTP modules, UI/source-contract pruning,
and reconciliation of tests added since the audit pin. Retain all demonstrated
R/E coverage and keep doubles at paid-provider/remote-GitHub boundaries.

Full-suite execution and Ubuntu/Windows CI receipts will be recorded separately;
the audit's historical passes and mutation receipts do not substitute for them.

## Local execution receipts

The full-suite runs started at checkpoint `74cf58f9` and loaded that checkpoint's
test modules before later replacements were edited:

- Core: `3971 passed, 21 skipped, 6 xfailed, 4819 subtests passed in 496.20s`.
  Command: `BOARD_POLICY=strict python -B -m pytest tests --ignore=tests/browser
  -n 2 --dist loadfile -q -p no:cacheprovider`.
- Browser: `44 passed in 354.20s`, using installed `/usr/bin/chromium` and
  `/usr/bin/ffmpeg` because the Playwright CDN download was denied by network
  policy. Command: `python -B -m pytest tests/browser -vs -p no:cacheprovider`.
- Later cloud-merge replacement: `9 passed, 9 subtests passed in 6.27s`.
- Later browser resume replacement: `1 passed in 25.22s`. Its send interception
  was removed: the actual UI request now launches a provider-boundary executable
  and persists the request ID and run ID. No production request is replaced by
  a release request.

The platform skips and expected failures above belong to the existing suite;
these replacements add no skips. CI must validate the final branch head after
all changes; the earlier full run is not a claim about a later untested head.

Three further mutations ran in a detached worktree at `e2ddeb8e` after the
cloud-merge replacements passed (`9 passed, 9 subtests passed in 4.11s`):

- Empty real ownership lookup: the positive merge assertion failed with
  "not this thread's own".
- Unconditionally green production head/check evaluator: failing and pending
  remote check responses were incorrectly accepted and the refusal assertions failed.
- No-op real merge worker: no outcome reached the persisted queue and the test failed.

All three exited 1. Their sources were restored, the worktree diff was verified
empty, and the worktree was removed. The evidence now contains ten mutation
checks, covering specific behavior rather than claiming exhaustive mutation coverage.

## Full Windows CI findings and follow-up

At head `3dde1bcad20f1e2c31b524fae2f9dc887c53eae0`, the full Ubuntu job passed:
`3953 passed, 21 skipped, 6 xfailed, 4833 subtests passed`, then `44` browser tests.
The full Windows job failed: real Git/process work exceeded the fixture's
10-second socket deadlines, a timed-out server left a provider executable held
open, and a legacy scenario reused the ID `m0` for different finished answers.
This was a genuine failed run, not a green Windows receipt.

Follow-up changes give integration I/O a bounded 60-second deadline, retain
30-second server stack diagnostics, contain fixture processes in Windows jobs
before resuming them, wait for in-flight handlers before killing their children,
and reap descendants even on errors. The legacy scenario now uses unique message
identities; the production immutable-history guard remains unchanged. Full CI
uses two workers to bound process contention and first runs the replacement
modules separately for quicker diagnostic feedback. No failing cases are skipped.

At head `939bcd6a`, the Windows diagnostic step confirmed that the run/process
and cleanup replacements passed, but five card scenarios still stalled. Stack
dumps showed production Git reads waiting in Windows subprocess pipe-reader
joins while the fixture's main thread waited on its stdin control pipe. Raising
deadlines did not resolve that failure. The fixture now uses atomic files for
setup/control traffic and starts the server with `stdin=DEVNULL`, matching a
headless Board launch and keeping the control pipe out of Git descendants.
Production HTTP, Git, permission logic and persistence remain unchanged.

## Main reconciliation during implementation

Main advanced to `b8be5ea8fd620dc1df35a7feeffe3dba350edc0b` while CI ran,
including incremental SQLite persistence and additional PR/recovery coverage.
The branch includes those upstream changes. The cloud-merge test conflict was
resolved by retaining the replacement integrations and expressing main's new
30-second GH memo guarantee through the actual transport timeout argument.
The merged replacement/isolation checks passed: `75 passed, 79 subtests passed
in 40.58s`. Upstream production changes are retained without task-authored
application edits. Earlier receipts retain their original revision labels.

All ten mutation checks were freshly repeated against merged head
`412304fdc3c5368f815174aaa4891bbc61797a41`, including the upstream incremental
SQLite changes. Every mutant failed its intended behavioral assertion. See
`current-mutations/receipts.json` and the ten corresponding logs; these supersede
historical execution claims for current-main sensitivity. Production files were
restored, the detached worktree diff was verified empty, and that worktree was
removed before this evidence commit. The ordinary merged baseline had passed
75 tests and 79 subtests. The Windows replacement-test step also passed after
the fixture's null-stdin control-channel fix.


## Full-run isolation repair

The merged local browser suite passed all 49 cases. The merged core run found
one failure (3966 passed): an Antigravity test globally replaced subprocess.Popen,
and an unrelated background summary crossed that patch and inflated its launch
count. That failure is retained as a failed run, not hidden by a retry.
The ACP scenarios now execute the actual runner process with a portable external
provider executable, record its launches and protocol traffic on disk, and assert
actual output/exit/cancellation behavior. CLI capability discovery also runs a
real external executable. No shared subprocess implementation is replaced.
The focused Antigravity and continuity-runner checks passed: 18 tests and 16
subtests. Ruff and mypy passed. Other internally substituted Antigravity scenarios
remain in the outstanding inventory; this is not a whole-module completion claim.


## Rendered answer and bottom-row controls

Two actual Playwright/server scenarios replace the four source assertions and
one hand-built HTML/browser case formerly in test_answer_button_row.py and
 test_list_bottom_space.py. Both passed in 9.93s. They exercise the shipped chat
at 390/970 pixels, populated button geometry, browser-local dismiss/reload with
no message admission, and the final row's real snooze menu click/persistence.
The old source/regex and synthetic HTML tests were removed only after these
observable checks passed.

A disposable worktree initially served the unchanged committed stylesheet, so
working-tree CSS mutations survived; those attempts were not detecting receipts.
Board deliberately serves committed assets. A detached disposable mutant commit
then changed the dismiss width to 20px; the actual browser test failed with
`AssertionError: 20 not greater than 40` (control-mutations/dismiss-width.log).
The worktree was reset to 20f9c523, its production diff verified empty, and removed
before committing task evidence. No mutant was pushed or added to task history.


## Permission caller and intake replacements

`test_caller_check.py` now uses actual child/grandchild TCP callers, real
PID/start-time identity records, the production permission routes and persisted
SQLite/refusal logs. Retry, changed-proof, cross-thread, stale-run, main/intake
identity and restart-style process-record guarantees no longer stub persistence.
The former synthetic intake-start test is replaced by actual HTTP admission while
ORCH is busy: two provider-boundary executables make startup permission requests,
production intake launches a distinct child, and both process/run identities are
persisted. Actual stop-all cancels both. No native provider session/fork lineage
is claimed. Fixture cleanup also stops/reaps an intake child after assertion
failure. The combined caller/rename/refusal run passed 17 tests and 69 subtests
in 63.91s; lint, typing, JavaScript and encoding checks passed.

Removing intake's production PID/start-time registration in a detached worktree
caused the startup scenario to fail because its real durable intake identity was
missing. Both startup HTTP requests still returned 200 via the alternate live
process lookup: the receipt demonstrates a persistence blind spot, not rejection
of both requests. See caller-mutations/intake-pid.log. All mutated/copied files
were restored, the production diff verified empty, and the worktree removed
before committing task changes.

The preceding complete local core run after the ACP isolation repair passed:
3967 tests, 4839 subtests, 21 existing skips and six expected failures in 523.69s.
It predates these caller replacements and collected the five subsequently removed
source/HTML checks; it is not a full-suite receipt for this new head.


Windows CI at 16c1feb0 passed 38 replacement checks but failed the new intake
scenario's exact PID equality assertion. Its portable console-launcher executable
starts a Python child on Windows; the recorded production PID correctly named
the launcher, while startup TCP traffic correctly came from that child. The test
now checks real OS ancestry by run identity, including exclusion of the other
lane's root, rather than assuming Linux exec semantics. This is a test portability
repair; the authentication and persisted root-identity checks remain intact.
The preceding complete browser run passed 51 cases in 527.69s; it predates the
latest caller-fixture change and is retained with that qualification.


## Sensitive HTTP action replacement

The remaining restart_board function stub in test_real_http_lifecycle.py was
removed. Its replacement sends actual unauthorized protected requests and checks
that canonical database state is unchanged, then exercises real revocation,
archiving/clear, policy-file persistence and fail-closed restart admission for a
run missing its recoverable PID. The module passed 10 tests and five subtests in
9.99s. This establishes protected-route effects and refusal, not successful
whole-Board restart; the broader restart plan remains outstanding.


## Save/recovery replacements

`test_save_when_state_is_held.py` no longer replaces Path.replace, sleep, holder
lookup, decision logging or orchestrator-note internals. Portable fresh-process
cases exercise actual recovery-file timestamps, truncated copies, tie ordering
and the authoritative SQLite database. The Windows case starts a real reader
without share-delete, checks pending snapshots and canonical recovery, waits for
the actual retry/warning deadline, reads actual orchestrator notes and decision
logs, closes the reader, and observes automatic recovery. Its only platform skip
is explicit Windows file-sharing behavior; it is added to the early Windows CI
step and has not yet been claimed as executed successfully.

Fixture production diagnostics now go to the server log, with control replies
kept on their own stdout stream. The notes query calls the actual production
function in the server process. The portable recovery/caller/rename selection
passed 16 tests and 12 subtests in 40.95s; its one Windows-sharing case is skipped
on Linux. Ruff passed.

The preceding full local core rerun passed 3960 tests and 4841 subtests, with
21 existing skips and six expected failures in 570.40s. That run began before
the protected-route and held-save replacements; it is not a full receipt for
the newest head. The new production-root ancestry assertion also passed its
separate actual intake run in 19.32s.


## Decision budget and actual dispatch

The synthetic Routing.test_continue scenario in test_decision_engine.py was
replaced by real decision admission at/over the spending cap. The actual engine
calls a provider-boundary executable, its real reply flows through production
policy/dispatch, and an actual child runs only when admitted. Assertions retain
the original prompt content, decision provenance, message reference and durable
last-decision guarantees, adding real PID/run lifecycle and cancellation. The
remaining 171 legacy decision tests are retained pending their own replacements.
The combined run passed 173 tests and 16 subtests in 39.56s.

A fresh isolated `_start_run` no-op mutation failed the new admission test:
no provider run appeared (decision-mutations/actual-child-launch.log). The mutant
and copied fixture were restored, the production diff verified empty, and the
worktree removed before committing evidence. This directly detects the historical
T672 dispatch blind spot; it is not a claim that the full decision module is done.

Windows CI at 85392452 passed 52 early checks but failed the real-reader warning
assertion: the Windows virtual-environment Python redirector was the Popen root,
while its Python child actually held the file. The reader now reports its actual
OS PID and the test checks its real ancestry before comparing Restart Manager's
reported holder. No production holder lookup or warning output is replaced.
Native retry/recovery still requires the subsequent successful Windows receipt.


## Isolated brake boundary computations

All 14 arithmetic/brake scenarios were moved out of the decision module's fake
Base. The new test_brakes_behavior.py uses fresh real modules and temporary
BOARD_DATA for each case, actual decision-log files and production computations.
It does not replace dispatch, summaries, clocks, settings functions or providers.
Distinct budget, running-total, out-of-order answer, hourly decision, streak/reset
and unlimited fix-round boundaries are retained. The redundant old source-absence
assertions in the fix-round case were removed after preserving its real computation.
The two actual admission tests separately prove that these brakes gate real launch.

The combined relocated/legacy/admission selection passed 173 tests and 16
subtests in 44.71s. A final fixture cleanup keeps real modules on each case's
instance; all 14 relocated cases passed again in 3.98s. Ruff passed. The old
module still contains 157 scenarios and remains an incomplete replacement target.


## Isolated grant boundary computations

All 17 GoAheads scenarios moved out of the policy-flow fake Base into
 test_grant_computations_real.py. Each case loads a real hands-off policy file,
fresh production modules and temporary state, exercises the actual grant
functions, commits through the real store and checks the canonical SQLite grant
records. No file_request_ok, dispatch, summary, settings or clock function is
replaced. User-word/quotation boundaries, per-run use, production revocation,
user-only classes, orchestrator scope and close behavior are retained.
This is computation/serialization coverage; it does not claim to replace the
remaining proof-file and HTTP approval flows. Those remain explicit targets.

The relocated and remaining policy-flow selection passed all 134 tests and six
subtests in 12.81s. Ruff passed. The old policy-flow module retains 117 scenarios
pending their own replacements; no additional test scenarios were silently lost.


Three additional policy-command scenarios now use fresh real policy functions
and policy files; production-repository detection uses actual initialized,
committed Git repositories and configured origin/submodule remotes. Fabricated
.git directories and policy.FORCED are removed from these scenarios. Remote
command and compound-command boundaries retain their original assertions; the
command strings are classified, never executed. The combined relocated and
remaining policy selection still passes 134 tests and six subtests (23.78s).
The old policy-flow module now retains 114 scenarios.

Windows job 153476911634 at head 867ce486 completed the early replacement step:
55 passed and 92 subtests passed in 128.80s. This includes the actual share-delete
reader, real warning deadline/holder identification, orchestrator notes and
automatic recovery after release, with no skipped Windows-reader case. The whole
job was subsequently cancelled by a newer WIP push: this is a successful targeted
Windows receipt, not a green full Windows suite claim.


## Permission HTTP replacement in progress

The new permission-policy HTTP module exercises actual descendant callers,
secret-bearing answer delivery, real policy files, actual external step-model
processes, real run transitions, step-count exhaustion and rejection of forged
new file-bridge requests. Model receipts use atomic per-process files. The first
run passed 14 cases and exposed one test-input mismatch: the production second
look was enabled, while the old fixture had disabled it. User-card scenarios now
supply the corresponding external model `user` reply instead of overriding the
second-look implementation. This revised run is pending; old matching classes
remain until validated replacements are complete.

CI also caught an unused useronly import after relocating its last users. That
stale import is removed and local Ruff passes. No lint failure is being skipped.


## Completed permission/step replacement slice

All 15 real HTTP permission cases passed in 30.20s. The 24 matching scenarios
from PermissionPath, PermissionPathStrict and StepDecisions were retired only
after their routing, standing-grant, user-only, per-run production consent,
compound-command, secret-file, retry, explicit denial, raised-user-class,
malformed-response, provider-crash and step-budget contracts were exercised.
The step budget now makes all actual model calls up to the real cap, instead of
pre-filling an internal counter. Actual policy second-look behavior stays enabled.
The genuine step parser assertions moved to the isolated computation module.
The combined selection passed 126 tests and six subtests in 44.41s; Ruff passed.
The legacy policy-flow module retains 90 scenarios and is still incomplete.

An isolated file_request_ok-always-true mutation made the new replay/injection
test fail: a forged new file request was admitted as `orchestrator` instead of
being refused. See proof-mutations/new-file-request-admission.log. The genuine
baseline rejected/deleted that file, persisted only one retried HTTP request and
refused the wrong answer secret. The production mutation was restored, its diff
verified empty and the worktree removed before this evidence commit.


## Second main reconciliation

Main advanced to ec6a4f15 while this slice was being validated. Integration is
prepared in an isolated worktree so the running full local suites retain their
original 1a321722 source revision. Upstream restart recovery, stagnant-thread
projection, finished-message writer isolation and watch-health changes are kept,
including the three added regression modules. Their coverage is not silently
relabeled as part of the frozen T672 census.

The sole content conflict is in the waiting-tab browser helper. Main's surfaced
Needs You membership and real waitFor fixture are retained; the synthetic send
interception is not reintroduced. Resume still completes via the actual send,
provider executable and durable admission checks. The new AGENTS requirement
for direct screenshot vision is read and will be included in merged UI validation.


The merged Linux replacement/upstream selection passed 119 tests and 108
subtests, with one Windows-sharing skip, in 218.39s; strict standalone signals
passed nine tests. On Windows, the merged head passed 104 early cases but its
server exited with native access violation 0xC0000005 during the expected
30-second timed faulthandler dump in the held-reader case. The captured dump
ended midway through a subprocess frame. This failed run is retained as a
failure. The fixture now snapshots Python thread frames under the interpreter
instead of using the native timed dump, retaining 30-second diagnostics and all
real warning/holder/retry behavior. Windows confirmation is pending.

Actual merged desktop/phone and final-row-menu screenshots were directly
inspected: buttons wrap as whole controls, dismiss text stays on one line and
all menu choices remain visible and hittable. Vision also found an invalid-date
label caused by the fixture missing answeredAt; that seed now supplies the same
valid completion timestamp as real answered records. No production UI changed.

The shell GitHub API credential expired; configured HTTPS Git access and the
connected GitHub API still work. CI monitoring continues through the connected
API in this turn, without requesting PC credentials or ending on a monitor task.


## Merged mutation and rendered evidence

All eleven production mutation checks were freshly repeated at a9894e88 after
integrating main. Every mutant failed its intended assertion: real caller and
orchestrator guards, normalization/length, rename/card persistence, actual
decision child launch, Git ownership/head checks, durable merge-worker outcome
and forged request-file rejection. See merged-mutations/receipts.json and all
individual logs. The worktree was restored after every mutation, verified clean
and removed before this evidence commit.

The corrected desktop/phone and final-row-menu captures are retained in screens/,
with source revision, dimensions, hashes and successful fixture-cleanup metadata.
They were directly inspected; the previous invalid-date label is gone, answer
buttons stay whole, and every snooze choice is visible.

The current CI UI gate exposed a race in the new snooze test: the page closes
its menu optimistically before its POST commits. The test now pins the original
row identity, waits for the actual snooze HTTP response, checks its payload and
success, then reads canonical persistence. No request interception or forced
save is added. A fresh browser rerun is pending; this is a synchronization repair,
not a retry of the failing assertion without a change.


The synchronized browser-control selection passed both cases in 18.62s and
Ruff passed. On the preceding a9894e88 CI head, Windows completed the replacement
step and advanced to the full core suite, confirming the native-dump repair at
that step; the full Windows job is still pending. Its ordinary Ubuntu UI gate
failed only the optimistic-menu race described above (51 other browser cases
passed). That failure is preserved, not reclassified as a pass.


## Native ownership and proposal-main reconciliation

Main advanced again to 2edf9f11, including native cloud push-evidence recovery,
proposal/shortcut behavior, ORCH steering and closing-format changes. These
upstream changes and their added regression modules are preserved. The sole
content conflict is the rewritten cloud-merge test module. Both new upstream
negative guarantees are retained through real tests: a local pushed-branch record
without native launch/completion binding gives the actionable refusal, and real
protected/shared branches with persisted stale/duplicate claims remain refused.
No internal ownership or authorization function is substituted.

### Native ownership integration and provider lifetime

Integrated main `2edf9f11` into task head `1a714ffa`. The cloud-merge
replacement retains the new native-binding remedy and protected/shared-branch
refusals using actual Git refs, bare remote pushes and persisted ownership
records. All 12 cases and 17 subtests passed locally.

At that head ordinary CI lint and all Ubuntu core shards passed. The browser
gate reported 52 passes and one failure in the existing offline-worktree case:
its `sys.executable` provider exited immediately, allowing legitimate worktree
cleanup before observation. The replacement uses the external Claude executable
boundary with a bounded slow reply, observes its actual working-directory
receipt and cancels through production HTTP after Git assertions. It passed
locally in 8.75 seconds. This is a provider-lifetime correction, not an internal
launch substitute. The preceding snooze synchronization passed in CI.

The seven button-grant cases now use the actual policy file and on-disk decision
log instead of `policy.FORCED` and a replaced `store.log_decision`. Canonical
SQLite persistence is checked after every case. All seven passed in 3.31 seconds.
The broader inventory remains incomplete; this draft is not a completion claim.

### Security HTTP replacement

Replaced the five synthetic `LiveHTTP` scenarios in `test_security_wave2b.py`
with seven real-server cases in `test_security_http.py`. These cover malformed
requests with unchanged canonical DB state, actual browser cookies, actual
registered T5/T6/ORCH callers refused browser cookies, registered caller route
restrictions and durable provenance, user-held delivery refusal, spelled network
path rejection, and unique uploads with actual disk content, response headers,
traversal refusal and an oversized sparse file. No handler/peer/launch/save/log
function is replaced. A normal unregistered local program is treated as a user
program by production identity logic; it is not misrepresented as a marked
unknown agent. The historical injected lookup exception is not claimed as a
new live OS-failure execution. The remaining `Security` class still needs its
mixed flow replacements.

The new security file plus caller checks passed: 14 tests and 5 subtests in
33.87 seconds. Combined remaining wave2b and new HTTP cases passed: 19 tests in
10.14 seconds. Ruff passed. The subprocess protocol now supports actual GETs
with response headers, and the HTTP client supports raw upload bytes.

### Policy dispatch replacement

Seven new `test_policy_decisions_real.py` cases exercise actual external decider
processes, real continuation child processes and canonical SQLite state. They
cover explicit/implicit merge grants, historical mentions versus orders, absent
grants for undeclared/unraised steps, fenced untrusted reports, a production
instruction held as one user question followed by actual HTTP consent, and a
mixed publish/local instruction returned to the decider before only local work
launches. External model replies come from a disk queue; no internal decisions,
grants, policy, enqueue, persistence or launch functions are replaced. Each
actual launched child is cancelled through HTTP. The seven cases plus the two
existing real admission cases passed in 14.87 seconds. Eight matched synthetic
`EngineUnderPolicy` cases were removed after those passes; the explicit-class
pair is consolidated into one behavioral case. Remaining policy scenarios are
retained pending replacement.

The first production-question attempt supplied only one external reply although
production legitimately asks the classifier again before showing the card. That
attempt exhausted the reply queue and failed. Supplying the two explicit
external replies exercises the real retry/hold path; the corrected case passed
in 1.45 seconds and in the complete nine-case run.

At `85a17111`, removing the actual button-drop decision-log write caused the
newly unmocked button case to fail with `[] != ['button-dropped',
'button-dropped']`. Receipt: `button-mutations/decision-log.log`. The mutation
was restored, the detached worktree diff verified empty, and the worktree removed
before committing this evidence. No production mutation is retained.

### Real review measurements and isolated guard computations

Moved 20 parser/rights/shell-boundary cases from the decision-engine module's
stubbed Base to fresh actual production modules under temporary BOARD_DATA.
Their distinct security input boundaries remain, including real Git config and
file-extension computations; there are no internal flow substitutes. Combined
new and remaining decision-engine cases passed: 157 tests, 16 subtests in 41.01s.

Replaced the 15 `Assess` cases and five matched `OpenReviewItems` cases in the
review-gate module with `test_review_assessment_real.py`. All measurements now
come from actual owned Git worktrees and actual file contents, report history
and canonical DB persistence. Cases cover measured size overriding claimed size,
code-only thresholds, docs/tests/data, check evidence, every risk category,
benign lookalikes, gate exclusions and actual settings-file disablement. No
`diff_of`, ownership, CI, settings or launch function is substituted. The initial
15 cases and nine subtests passed in 6.78 seconds. Combined remaining review,
decision and new computation suites passed before the five added risk/report
replacements; expanded assessment results are retained in the local run log.
Workflow dispatch/review lifecycle scenarios in the old module remain pending.

### Expanded review verification and subsequent main integration

The complete twenty-case actual-worktree assessment suite passed with 56
subtests in 11.47 seconds. The remaining review and decision-engine suites plus
the new guard and initial assessment cases passed: 230 tests, 83 subtests in
53.18 seconds. Ruff and mypy passed.

At `2c077a9b`, making production `reviewgate.diff_of` return no measured change
caused the replacement medium-change case to fail: actual `[]` versus required
`[('quality', 'deep')]`. Receipt: `review-mutations/measured-diff.log`. The mutation
was restored, the detached worktree diff verified empty, and that worktree
removed. No production mutation is retained.

Main then advanced to `9aab1f1e`, including SQLite inbox/principal resolution,
cloud-run persistence and removal of routine `state.json` writes. This caused
a merge conflict with the task's real held-file tests and prevented PR checks
from starting on `2c077a9b`; it was not a CI pass. Integration is performed in
a separate checkout so the already-running full local suites remain pinned to
`2c077a9b`. The held-reader test follows the new production contract: an actual
separate reader (Windows share-delete disabled, ordinary open on Linux) holds
legacy `state.json` while real HTTP updates commit to SQLite. Legacy content
must stay unchanged, no pending JSON copy may appear, and update/notes must
report no save fault. The legacy newest-valid-copy and truncated-copy migration
checks remain. No former 30-second cache-write warning is claimed after main
removed that write path.

### Relay replacement in progress

The seven `test_relay_live.py` scenarios now use a separate production server,
real standalone relay CLI, registered parent/child processes, actual signature
keys/nonces and durable SQLite/decision records. The registration handshake
precedes the child request, removing the former spawn/registration race. The
send case observes an actual external-provider child receipt and cancels it
through HTTP instead of replacing start_run. All seven passed in 14.08 seconds.

Eleven new relay HTTP cases plus those seven passed: 18 tests, 7 subtests in
33.68 seconds. They cover signature refusal/reuse, authenticated browser
precedence, page-only route boundaries, real repository-rule refusal, actual
user grant/provenance, stop controls and spoofed labels. Four further route,
digest, new-thread and ORCH-provenance cases are currently under validation;
no passing outcome is claimed yet. Matched synthetic `test_relay.py` cases
remain until this expanded replacement validation completes. The RPC client
accepts explicit HTTP headers; no production identity/verdict is replaced.

### Relay pruning and live DOM provenance

The expanded relay HTTP suite passed 18 tests and 43 subtests in 57.28 seconds.
A separate actual signed-user controls scenario passed in 5.14 seconds, checking
all eight formerly synthetic program routes with durable hold/release, wait
cancellation, cloud selection, rename, batch, waiting-thread discard and stop
artifacts. Cloud selection is changed without launching a remote session; no
native cloud behavior is claimed. The inspection-failure case restricts its own
actual child process with Linux dumpability or a native Windows process DACL,
then verifies inaccessible process attribution and refusal of its valid relay
signature. Linux execution passed; Windows execution remains a CI requirement.
The real card-clear and ORCH grant cases also passed. After porting the remaining
cryptographic cases to per-case temporary state, nine primitive cases plus the
inspection case passed: 10 tests, 21 subtests in 6.23 seconds.

The 26 fragile cases, FakeRequest, launch/save/log substitutes and source-text
UI assertion are now removed from `test_relay.py`; its nine real cryptographic
boundaries remain. Actual Playwright replaces the source check with two real
HTTP/provider cases: the phone labels running relay words as the user through
their assistant, while an agent's forged user wording keeps the agent label on
desktop, also after reload. Both passed in 23.71 seconds. Both saved screenshots
were directly inspected with the image viewer; labels are readable and
unclipped. Evidence and hashes are in `screens/relay-provenance.json`. This
covers running chat provenance; queued rendering is not claimed. No application
UI or other production function was edited by this task.

The full local suites pinned to `2c077a9b` completed successfully: 4,033 core
passes, 4,898 subtests, 21 existing platform/optional skips and six expected
failures in 697.63 seconds; all 53 browser cases passed in 661.13 seconds. Those
receipts precede the subsequent SQLite-main integration and relay changes.
Full suites on the newer integrated head are running separately and are not
reported as passed yet. The broader T672 inventory is still incomplete.

### Final relay slice and replay mutation

All three relay modules now pass together: 35 tests, 64 subtests in 87.78
seconds. The actual uninspectable-process fixture emits its own Python PID so
Windows venv launcher indirection cannot invalidate the native ACL precondition.
No process identity or OS query function is replaced. Windows execution remains
required before claiming native ACL validation.

At `7f5dd73d`, disabling the production nonce-reuse check caused the real HTTP
replay test to fail: a repeated signed request returned 200 instead of 403.
Receipt: `relay-mutations/replay-rejection.log`. Production source was restored,
the detached worktree diff verified empty, and that worktree removed before
this evidence commit. No mutant is retained or pushed in the task history.

### Native CI findings, navigation and further routing replacement

Windows at `c129057b`'s merge head completed the replacement step with 192
passes, 205 subtests and two failures. The worktree path assertion compared
Windows 8.3 and long spellings of the same directory; it now verifies actual
filesystem identity with samefile. The process-inspection fixture's OWNER
RIGHTS ACE did not deny querying on that runner; the real child DACL now denies
Everyone the actual query/VM-read rights. Its inaccessible-attribution
precondition is retained, not skipped. Linux checks for both fixes passed in
2.29 seconds; native Windows must rerun before claiming that ACL result.

The full local run pinned to `6a401170` passed 4,065 core tests and 4,941
subtests, with 20 existing skips and six expected failures in 799.17 seconds.
Its browser run had 52 passes and one load-event navigation timeout in the stop
projection case. That case now waits for DOMContentLoaded and its actual
existing page/API assertions instead of unrelated resource completion. Both
viewport/restart cases passed on retry in 20.91 seconds; no full newer browser
pass is claimed.

Fifteen further decision-routing cases now use actual decision functions,
production HTTP views, canonical SQLite and real child processes. Only paid
model transport and the external CLI are doubled. The fixture records actual
external child receipts instead of replacing start_run. It joins production
watchdogs through their actual polling period and seeds the canonical baseline
before non-mutating refusal checks. Initial validation caught those cleanup and
baseline mistakes (12 pass/3 fail); after correction all 15 passed in 60.57
seconds. Matched synthetic cases are removed only after those passes. Remaining
retries, probes, review lifecycle and other decision cases are still pending.

### Complete Linux checkpoint and native inspector context

Full local validation at `3d64f2e0` passed: 4,053 core tests, 4,980 subtests,
20 existing platform/optional skips and six expected failures in 823.40 seconds;
all 55 browser cases passed in 787.20 seconds. Ruff, mypy (119 application files),
JavaScript syntax, encoding and strict-policy signal checks passed. Ordinary PR
checks also passed, including all Ubuntu shards, lint, the three Pydantic
versions and the complete browser gate. The full Windows job is not green.

Windows' replacement step passed 208 tests and 205 subtests; its sole remaining
failure was the process-inspection fault precondition. Even the explicit target
DACL did not make the process inaccessible to that inspector. The fixture now
runs its disposable Board inspector without SeDebugPrivilege, which can bypass
process DACLs, and records actual before/after token observations. The query
precondition is executed in that same real Board process through fixture RPC;
no peers, token or HTTP function is replaced. Only this test's server token is
changed, never the pytest parent or user account. Its actual inaccessible-process
precondition and required signed-request 403 remain. A short native fault step
runs before the complete replacement step, with non-secret token observations
visible in CI. Linux fault validation passed in 2.88 seconds; Windows must rerun.

At `3d64f2e0`, the new routing baseline passed in 18.04 seconds. Making the real
`runs._start_run` a no-op then failed the same case in 2.02 seconds with `0 != 1`
actual started messages. Receipts are in `routing-mutations/`. The mutation was
restored, detached-worktree diff verified empty, and that worktree removed before
this evidence commit. No production mutation is retained.

### Actual inbox capacity (after 31ec39af)

Replaced the patched zero sender/global quota scenario in `test_send_never_hangs.py` with two production HTTP/SQLite cases in `test_send_capacity_http.py`. Actual public-store reservations fill the configured sender/global capacities; replay, conflicting reuse, Retry-After, unchanged canonical state and successful admission after releasing reservations are observed through HTTP and fresh database reads. The accepted queued message itself occupies one sender slot (the initial baseline correctly failed when the fixture tried to reserve all 64 additional slots; corrected to 63). Both replacement cases pass, as do Ruff and mypy. Mutation verification of these two new cases remains pending. Other blocked-launch/write and JavaScript send scenarios in the old module remain to be replaced.

At the preceding pushed head 31ec39af, the full Ubuntu authenticity workflow passed; Windows passed the native security preflight and replacement stage and was still in its core suite at this checkpoint. The authenticity workflow now preserves running validation across required checkpoint pushes instead of cancelling a long Windows run. PR remains draft and the full audit inventory is not yet replaced.

### Native server suspension and timeout recovery

The new browser `SendTimeout` case in `test_ui_e2e.py` starts a real paid-boundary child, suspends only its owned disposable Board interpreter using native OS process suspension, submits through the shipped page and waits for the real HTTP timeout. It checks retained text and identity in the actual browser outbox, usable controls, recovery/reload, one canonical message and replay of the same HTTP receipt. No fetch, timer, send handler or launch function is replaced. The server is always resumed before teardown. HTTPBoard now uses production `app.Server` and reports its real interpreter PID, including Windows launcher indirection. Linux browser plus both capacity cases passed: 3 passed in 34.83s. An initial run correctly rejected the test's nonexistent message `request_id` assumption and malformed hold cleanup; the assertions now use the actual HTTP replay receipt and production hold inputs. The matching synthetic send-button scenario was retired; other old timeout/source scenarios remain pending. Ruff and mypy passed before retirement. Native Windows suspension validation remains pending.

Both capacity mutations at 72828e13 were killed: bypassed sender limit returned HTTP 200 instead of 429; bypassed global limit returned 200 instead of 503. Restored baseline: 2 passed in 12.95s. Logs are in `capacity-mutations/`; production source was restored and the disposable worktree removed before this commit.

### Permission caller and browser authority replacement

Expanded the real descendant/HTTP/SQLite caller tests with execution-folder/command retry binding, malformed execution metadata, forged approval fields, missing proof and unknown/other/stale/idle request refusals. Expanded actual cookie tests with private GET and browser-only POST matrices plus separate browser authority while a registered process is busy. The cross-thread agent send now presents the actual browser cookie and still persists agent provenance. Retired matching PermissionQuestions (9) and WhoAsks browser/agent (7) scenarios. Removed Base's internal runs.start_run replacement entirely; retained real file-hook cases now read their actual policy file. New caller/security tests: 21 passed, 9 subtests; retained boundary module plus cookie send: 38 passed, 27 subtests. Ruff passed.

The preceding full Windows run at 31ec39af completed with 3 failures, 4068 passes, 12 skips, 6 xfails and 4980 passing subtests (1061.63s). Its replacement and native security stages passed; browser execution was blocked by the core failures. Failures are in the newer T919 owner-access/cache and cleanup-lock scenarios (POSIX-only executable shims), and T913 legacy SQLite migration (a fixture connection remains open after its transaction context). These are being investigated and replaced/fixed; no Windows-green or complete-task claim is made.

### Windows failures: native replacement and migration handle lifetime

Replaced the two T919 POSIX executable shims instead of porting internal system-utility doubles. Owner access now uses the native current-user SID/ACL utilities on Windows, real writable folders and aliases, and actual production cache keys; Linux verifies its real non-Windows path. Cleanup now blocks a legitimate Git clean-filter process during real `git status`, checks store.lock from another thread while Git is actually blocked, releases the filter, and verifies actual worktree removal. Git is not replaced. The T913 migration seed now closes its SQLite connection explicitly after committing, before production migration removes the legacy index (transaction context managers alone do not close sqlite3 connections). The three targeted cases pass locally in 3.00s. Ruff, mypy (119 files), JavaScript syntax and encoding checks pass. The combined six-module regression is running at this checkpoint. CI now runs native migration/utility checks and the actual browser timeout case early on each OS; Windows results for these changes remain pending.

Native regression follow-up: the combined six-module slice passed 70 tests and 36 subtests in 92.38s. The real Git-filter test kills an intentional production mutation that holds store.lock during git status: `AssertionError: real git I/O holds store.lock` (4.75s). Restored baseline passes; mutation checkout was clean and removed before evidence commit. Receipts are in `git-lock-mutations/`.

Integrated origin/main 7469c6e1 (merge d5c7a5f2), retaining both timeout and Screens browser additions. Main independently fixed the same migration connection lifetime and renamed T919's module to `test_writer_lock_health.py`; CI paths follow the rename. Task-authored application source remains unchanged relative to main. Static checks passed (mypy now 120 files). Fresh Windows preflight passed migration and real Git-filter cleanup; its sole failure was the cache-key assertion after main added the actual elevated-token component. Updated that assertion to use the real token computation, with diagnostics; Linux targeted baseline passes. No native utility/function is replaced and no failure is skipped.

### Whole Board restart HTTP handoff

`test_server_restart_http.py` now launches the actual server.py entrypoint under an owned supervisor, restarts through production HTTP, observes a different OS-owned listening process, reuses the actual browser cookie, reloads canonical SQLite state and persists a post-restart write. It verifies consumption of the temporary session handoff and actual old-process exit, then starts a real paid-boundary child and checks only boolean secret-presence metadata from its inherited environment (no secret values are recorded). Linux descendant cleanup uses a real subreaper with bounded reaping; Windows uses the existing contain-before-resume job fixture. No Popen, exit, save or restart function is substituted. The complete case passes locally in 4.88s; native Windows validation is pending. Retired the two corresponding SessionCookie restart/environment scenarios, including the Popen/os._exit/save stub. Initial fixture development exposed and corrected a stale TCP connection retry and this runtime's lack of /proc task/children, retaining actual OS identity and cleanup checks.

The prior merged native/boundary/browser slice at d5c7a5f2 passed 34 tests and 9 subtests in 97.89s. Current main independently carries the same SQLite migration close repair; no task-authored production application changes were introduced.

### Busy send, actual writer contention and replay backpressure

Extended the actual capacity/HTTP fixture with a separate SQLite process holding BEGIN IMMEDIATE: WAL reads remain available, send returns durable-failure 503/Retry-After with no admission, and release permits exactly one send. A real slow TCP reader with a constrained receive window stalls a 10 MiB replay response while an independent HTTP rename and fresh database read succeed; replay still returns the same ID. Both cases passed alongside the prior two capacity cases. No end_headers, snapshot writer, quota or launch function is replaced.

Expanded actual busy ORCH intake to two sequential accepted follow-ups plus replay, one real parallel child, native PID ancestry, durable coalesced IDs and the real external-provider prompt containing the correction once. Initial expected two intake rows correctly failed because current production preserves one lead plus a merged row; assertions now check the actual merge relationship and prompt. Corrected case passed in 17.55s. The former BusyThreadSend fixture and its five remaining internal-handler/launcher/writer/intake scenarios are retired after matching these checks and existing real single-run admission coverage. Its global unmanaged temp directory is removed; six Node-only timeout scenarios remain explicitly pending.

CI timeout is now 45 minutes because the observed native Windows core alone took 17m41s, before replacement preflights and the browser suite. No check is removed or skipped.

### Browser timeout follow-up checkpoint

The actual menu-restart browser case now suspends the real replacement server, observes a genuine aborted /api/state check, resumes it, and verifies actual navigation, retained draft, cookie access and no sent message. It and the full-server backend case passed together (2 passed in 21.76s). Shared FullBoard setup has no test methods, avoiding inherited duplicate cases. Renamed the former lifecycle restart-blocker test to describe its actual update-now endpoint following the concurrent fix.

A phone upload-timeout/retry case is in progress: real drag/drop File data, native server suspension, normal POST timeout note and real upload timeout, followed by actual retry bytes on disk. Its initial run did not observe an upload request; added explicit waiting for the shipped live-connection indicator before suspension, and retained the actual network assertions. The rerun is pending at this checkpoint, so no passing upload claim is made. Six Node-only timeout scenarios remain until the matched real browser coverage passes.

Upload fixture follow-up: the real 15-second POST warning, minute-long upload timeout, cleared busy tray and usable composer assertions passed. Screenshot capture then exposed pending font downloads while the server was intentionally paused. The fixture now waits for actual font readiness before suspension and actual SSE reconnection before retry. This is synchronization of real resources, not timer/fetch replacement. Final rerun and screenshots remain pending.
