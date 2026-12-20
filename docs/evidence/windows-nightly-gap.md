# Windows nightly gap: T14 evidence and handoff

## Current status

The repair code is Windows-verified, but the task is **open, not merge-ready**.
The separate Windows staging helper has not passed. No task PR is open.
Main's latest full Windows nightly remains failed at run 50616383736.

## Revision-qualified verification

- Main [50616383736](https://github.com/osnova-gmbh/board/actions/runs/50616383736),
  head `28555e6bd8d0f69985bf79edf41c85cb43f633a7`: 2 failed, 4,613 passed,
  30 skipped, 6 xfailed, 5,403 passing subtests. The failures were the new-commit
  decision test's reader teardown and the privacy containment probe's ordinary-file setup.
- Repair branch [50620500761](https://github.com/osnova-gmbh/board/actions/runs/50620500761),
  exact head `505f0d504d5901794c7c776b18462fc3e3b8ed87`: **SUCCESS**, 4,616 passed,
  30 skipped, 6 xfailed, 5,403 passing subtests. The full `windows-latest` job
  (156196840442) completed in 26m17s; pytest took 25m39s. Its SHA and conclusion
  were checked through the GitHub API, its decoded job log supplied the totals,
  and the run was watched to completion in foreground. The user independently
  confirmed this hosted pass.
- The complete affected Linux gate passed on that repair: Ruff, pinned native
  and win32 mypy, test quality, and 27 tests across the four files below.
- Restoring only the old force-kill operation made the new real-process cleanup
  regression fail with `failed != stopped`; corrected source was restored.
- A real directory alias reproduced MANIFEST_ESCAPE with an unresolved fixture
  root; canonicalization accepted the ordinary file while escape checks remained.

This evidence-document update does not alter the Windows-tested code. The hosted
pass belongs to the exact SHA above; it is not asserted as a run of a later
commit. Check `git diff 505f0d504d5901794c7c776b18462fc3e3b8ed87 HEAD` before
using this equivalence: only this document should differ.

## Full local diff review

The branch changes only this document and three test/helper files:

- `test_privacy_v6_containment.py` resolves the temporary base before constructing
  package roots. Production contained() compares resolved paths; this matches
  its caller contract without changing production containment. File/directory
  symlink rejection, hard-link/inventory checks and untouched-canary assertions
  remain intact. The test's pre-existing Windows privilege skip is unchanged.
- `real_decisions.py` uses production stop_run before waiting for fixture-owned
  processes, so teardown is cancellation rather than an artificial provider
  crash. The original process wait bound and reader join bound are retained;
  timeout cleanup still force-kills and reaps a live process. A lingering reader
  still fails, now with its actual stack. No Board runtime or retry policy changes.
- `test_decision_run_cleanup.py` starts a real continuation, waits for the external
  provider to receive it, runs cleanup, and checks process exit, stopped state,
  and no autoContinue. It temporarily clears RESTARTING after the explicit cleanup
  probe so the inherited independent HTTP/disk tearDown checks can run; normal
  registered cleanup still executes afterward.

The summary above is the implementing agent's review. A separate read-only
reviewer subsequently inspected the full diff at exact head
`b7b7ad8e5c644deb9a7b9a1d8eec31960e114056` against main
`28555e6bd8d0f69985bf79edf41c85cb43f633a7` and **approved the code diff with no
actionable findings**. The review covered all four changed files, production
stop_run/read_run cancellation and retry handling, fixture cleanup ordering,
HTTP/disk checks, containment caller contracts and staging path separation.
The reviewer made no edits or remote mutations and did not duplicate the tests.
The parent independently reran the required gate: all static checks and 27
affected Linux tests passed in 99.09s. This follow-up records the review only;
the repair code remains identical to Windows-tested 505f0d50.

Independent code approval is not merge readiness: the separate native Windows
staging-helper receipt and a passing promoted main nightly remain required.

## Existing repairs and integration overlap

Original main run [50573651567](https://github.com/osnova-gmbh/board/actions/runs/50573651567)
failed 16 tests at cd27a76c. All are already covered on main and staging:

- Receipt path, outside-home path and current restart-log selection: 9009bcb7 in #1181.
- Thirteen cloud-helper cases: #1181's listener identity checks plus 1be378d7 in #1208.
- #1208's head 0176e480 passed Windows run 50592659195 (4,601 passed).
- #1174 is Board Main's open conflicting repair, already covered by those changes.
  It is untouched; do not duplicate or take over its repair.

At this checkpoint main is 28555e6b and staging is 95b4766d. Their only file
changes relative to each other are unrelated cloud-build status fixes. Neither
contains the T14 repairs. All open PR changed-path lists were checked: none
changes the T14 helper, containment probe or new cleanup regression. The earlier
staging stats failure in 50589491533 did not recur in the fresh main or hosted
repair runs; its six local KPI tests also passed.

## Separate staging helper: blocked connection, concrete escalation

Receipts wv-66c4b416 (4c2a706c), wv-1b6ab311 and wv-5b792330 (505f0d50) were
REFUSED on Linux because the helper was disabled/unconfigured. Each ran zero
tests. These are not Windows failures and are not passing helper receipts.
Hosted Windows Actions does not replace the required separate staging receipt.

The Board host reports an online Windows Tailscale peer named `laptop`. This
cloud session has no BOARD_URL, BOARD_REMOTE_CONFIG, remote.json, relay driver
identity/key, SSH host mapping, Tailscale client, local Board settings, or Board
runtime port. The cloud environment declares no outbound identity bindings.
The documented relay/API requires an authorized user/orchestrator connection;
a peer name alone supplies neither an endpoint nor authority. No peer service
was probed, settings changed, controls bypassed or Linux request repeated.

**Escalation to Board Main / connection owner:** supply an already authorized
Windows Board endpoint/transport on laptop, with the existing T14 repository and
branch ownership binding. If none exists, the user must authorize/provide that
connection. Do not copy credentials from the PC, create a binding by inference,
enable non-Windows verification, or mutate running Main to manufacture a receipt.

On the authorized Windows Board, after the owning thread is idle and open,
invoke `POST /api/threads/win-verify` with its existing authenticated
user/orchestrator route. Use repo `osnova-gmbh/board`, branch
`fix/windows-nightly-gap`, the full current pushed head SHA, mode `targeted`,
notify `true`, and these tests:

- `tests/test_done_check_refused_twice.py`
- `tests/test_privacy_v6_containment.py`
- `tests/test_decision_run_cleanup.py`
- `tests/test_decision_routing_real.py`

Require a native Windows receipt pinned to that SHA, selected test results and
worktree cleanup confirmation. Preserve the isolated staging-clone, ownership,
containment and Main-protection checks. If T14 is not bound on that Windows
Board, report the missing mapping rather than adopting it automatically.

After a passing separate helper receipt, open one PR against staging, wait for that exact head's checks, and use Board's merge
handoff if eligible. Main promotion remains Board Main's responsibility. Watch
the promoted main commit's full Windows nightly through completion before
claiming the original goal reached. Until then keep T14 open.
