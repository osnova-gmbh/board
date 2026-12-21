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
