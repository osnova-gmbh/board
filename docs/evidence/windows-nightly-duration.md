# Full Windows nightly duration

## Baseline and existing repairs

Investigation starts from main e669f06a401128c8c6386c0eb8bc1c82dc410cf8.
Staging b03d44e80e801f9a0636440d6e022c72d57ad1de is merged into this
feature branch so #1227 and #1228 are reused, not reimplemented. Promotion
#1230 remains owned by the existing promotion thread.

Historical run 49964498477 failed five tests: Antigravity native decider,
restart durable state, Codex cloud provisioning, send capacity cleanup, and
structural watchdog orphan recovery (4178 passed, 12 skipped, 6 xfailed,
5301 passing subtests). All five domains subsequently passed in the full
Windows run 50620500761 at 505f0d504d5901794c7c776b18462fc3e3b8ed87:
4616 passed, 30 skipped, 6 xfailed, 5403 passing subtests in 1539.22 seconds.
These are historical results, not evidence that current main is green.

Main run 50718591730 and staging run 50722666511 both have the explicit
GitHub check annotation `The job has exceeded the maximum execution time
of 30m0s`. Main logged 99% at 03:31:09 and was cancelled at 03:34:56;
staging logged 98% at 04:08:25, continued output until 04:09:38, then was
cancelled. Both logs also contain failure markers before cancellation;
their quiet output never printed final tracebacks or totals. Timeout is a
confirmed completion blocker, not proof that increasing it fixes all tests.

## Minimal workflow repair

The full-suite job gets a bounded 60-minute budget, verbose test names,
short tracebacks, slow-test timings, and an always-uploaded JUnit result.
The selection, worker count, distribution, existing skips/xfails, and
separate performance mode remain unchanged. Named results make failures
identifiable even if another timeout occurs. No product or test assertions
are relaxed.

## Continuation requirements

Run required local gates, push this branch, obtain the Board Windows staging
receipt, and verify an actual hosted full suite before requesting the
staging PR merge. Preserve normal checked promotion #1230 and verify the
promoted main full nightly before claiming completion.

The old provider path /home/board/work/board is absent and /home/board is
not writable in this cloud environment. The isolated worktree is therefore
/workspace/osnova-gmbh/board/.worktrees/windows-nightly-duration.

## Completed verification at 217de59a5db8c80f7765a32ca573e0a76017f668

Full hosted Windows run [50863312680](https://github.com/osnova-gmbh/board/actions/runs/50863312680)
completed rather than timing out: job 156990613328 took 36m46s; pytest took
2165.52s (36m05s). Result: **5 failed, 4762 passed, 49 skipped, 7 xfailed,
5524 passing subtests**, one background-thread warning. All five historical
49964498477 failures passed by name in this run. The JUnit artifact was
successfully uploaded as `windows-full-suite-results`, artifact 17467658665.
This establishes full-suite completion, NOT a green run or main verification.

Remaining Windows failures, with assertions preserved:

- `test_cloud_shared_reads.py::test_runs_keep_working_when_the_shared_helper_dies_under_them`:
  Stage.records fails decoding calls.jsonl (JSONDecodeError). The fixture's
  records are appended by concurrent real processes. Investigate record
  integrity; do not silently discard malformed records to manufacture a pass.
- `test_cloud_launch_wait.py::WaitingForTheLaunchSlot::test_a_run_waiting_for_its_slot_stays_open_then_starts_once_with_no_extra_launch`:
  the session starts, then the Board marks the run stalled. The fixture uses
  short quiet bounds but runner startup polling defaults to 20 seconds.
  Determine the actual fixture/runner timing before changing production policy.
- `test_live_request_path_at_scale.py`: spaced health max 75.2 ms against
  50 ms; loaded health p95 102.1 ms against 50 ms; send median 1503 ms
  against 500 ms. Preserve budgets and coverage. Verify under a clean native
  run and distinguish request-path cost from competing full-suite load.

Local validation at the same source revision:

- Ruff and native/win32 mypy: passed (154 source files each).
- Required pre-PR gate: 23 passed, 18 passing subtests.
- Historical failure domains plus prior repair tests: 63 passed, 23 passing subtests.
- Full Linux non-browser suite: 2 failed, 4764 passed, 39 skipped, 7 xfailed,
  5545 passing subtests in 641.33s. Both failures also reproduced alone:
  permission-policy fixture subprocess PATH cannot find curl (exit 127), and
  standing PR sweep expects a Trunk comment but records none. Their production
  and test source is identical to origin/staging. No merge policy was changed.

No PR is opened yet: AGENTS.md requires a Linux-cloud Windows fix to stop for
native Staging verification before opening a PR. Request the three Windows
failure files above against the pushed current head. Keep promotion #1230 and
T17 cloud merge work with their existing owners. Main remains unverified/red;
completion requires repairing the remaining failures, passing the Windows
handoff, one checked staging PR, normal promotion, and a green main full run.
