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

The old provider path /home/person/work/board is absent and /home/person is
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

## Additional comparison: main run 50616383736 (order mpngami7)

Reused the same completed full Windows run 50863312680; no duplicate run or
repair was started. Main run 50616383736 tested
28555e6bd8d0f69985bf79edf41c85cb43f633a7 (job 156184065958). Its final log
records exactly these two failures:

- `tests/test_done_check_refused_twice.py::RefusedTwice::test_new_commit_between_reports_allows_the_engine_to_continue`:
  `AssertionError: True is not false : Board thread leaked: Thread-2294 (read_run)`.
- `tests/test_privacy_v6_containment.py::test_symlink_file_and_directory_escapes_are_rejected_and_the_canary_is_untouched`:
  `ValueError: MANIFEST_ESCAPE`.

That main run ended with 2 failed, 4613 passed, 30 skipped, 6 xfailed and
5403 passing subtests in 1525.03s.

Full Windows job 156990613328 from run 50863312680, tested head
217de59a5db8c80f7765a32ca573e0a76017f668, explicitly records:

- **PASSED** new-commit-after-two-refusals at `2026-12-21T18:09:44.0956178Z`
  (`gw3`, 32%).
- **PASSED** symlink containment at `2026-12-21T18:16:18.0334588Z`
  (`gw3`, 66%). This is a pass, not a privilege skip.

PR #1228 merge 28fb40a665443b1438f6c9ea570a16ea89d4eb54 is an ancestor of
the tested full-run head. Its three repaired test/helper files
(`tests/real_decisions.py`, `tests/test_decision_run_cleanup.py`, and
`tests/test_privacy_v6_containment.py`) have no diff between that merge and
the tested head. Thus the same full-suite run verifies both failures with
#1228's fixes present. This documentation update does not change tested code.
The overall full run remains failed for the five separate failures listed
above; these two passes do not establish green main or complete the task.

## Windows helper refusal wv-e63a246a

The requested verification at 346aca8de8a4b3ec9a5691a65012c256ef9a7309 was
REFUSED on Linux, targeted mode, zero tests and zero duration, with worktree
cleanup confirmed. The receipt reports that Windows staging verification is
disabled and staging_dir is not configured. This is a configuration/routing
blocker, not a failing Windows test and not a passing receipt.

The helper checks its enabled setting before checking its native platform
(board/winverify.py). Enabling it on the current Linux host would next refuse
because the host is not win32; it would not supply Windows verification. Do
not enable allow_non_windows or weaken require_pass_for_merge to get past it.

The selected cloud machine is Linux and currently exposes no configured
Windows Board endpoint, BOARD_REMOTE/BOARD_URL/BOARD_STAGING/BOARD_WIN_VERIFY
environment bindings, outbound identity bindings, or secret bindings. The
Windows PC's settings are not available in this repository. No runtime
settings or running Main instance were changed.

Required action on the actual Windows Board host: preserve its existing
board-settings.json entries and set windows_staging_verify.enabled=true and
windows_staging_verify.staging_dir to the actual dedicated, isolated clone of
osnova-gmbh/board on that Windows machine (not Main and not a worktree sharing
Main's Git storage). Retain auto_trigger=true and require_pass_for_merge=true.
Use docs/two-environments.md's Cloud-to-Staging Windows Verification Helper
procedure, and confirm GET /api/threads/win-verify reports the intended host
and staging checkout through the existing authenticated Board connection.
Supply that authorized connection if this cloud thread is expected to do the
configuration itself; no such connection is currently configured here.

After the Windows owner confirms native routing and configuration, issue a
fresh request pinned to this branch's then-current pushed full SHA, selecting
tests/test_cloud_shared_reads.py, tests/test_cloud_launch_wait.py, and
tests/test_live_request_path_at_scale.py. Include the two #1228 regression
files if a native receipt is wanted for them as well; their existing full
hosted Windows passes are already recorded above and need no duplicate hosted
run. Do not retry the same disabled Linux helper before this condition changes.

## Native Windows route discovery (decision qtotuo2k)

Read-only discovery rechecked the refusal recorded in 6a2290bf, the repository
entry point, dispatch-from-board's connection-discovery instructions,
docs/relay.md, docs/two-environments.md, and board/winverify.py. No credential
values were printed, no supervisor key was created, no settings were changed,
and no verification or relay POST was sent.

Observed local routing evidence:

- BOARD_URL, BOARD_REMOTE_CONFIG, BOARD_DATA, BOARD_PORT, BOARD_SETTINGS,
  BOARD_STAGING_DIR, BOARD_WIN_VERIFY_ENABLED, BOARD_RELAY_VIA,
  BOARD_RELAY_DRIVER_KEY, BOARD_TOKEN, and SSH_AUTH_SOCK are all absent.
- Both documented connection files are absent:
  /home/person/.config/board/remote.json and /home/person/.board/remote.json.
  Neither parent Board configuration directory exists.
- board-settings.json and data/runtime/port are absent in both the configured
  repository root and this thread's worktree. The repository root has no data
  directory, so no local runtime/relay-key or stored Board connection record
  is available there. Only shipped examples/instructions were found.
- A filename-only scan of /home/person and /workspace visited 510 directories
  with no unreadable paths and found no remote.json, board-settings.json,
  .env, SSH config, or known_hosts records. Dependency/cache/Git directories
  were excluded (.cache, .cargo, .git, .local, .mypy_cache, .npm, .ruff_cache,
  .rustup, .venv, __pycache__, node_modules, site-packages); this is a bounded
  configuration search, not a claim about every file on the machine.
- /home/person/.ssh, /workspace/osnova-gmbh/board-staging, and the old provider
  path /home/person/work/board are absent. Shared downloads and the mounted
  library/scratch directories are empty. ssh is installed but has no local
  SSH config/agent binding; tailscale is not installed.
- Direct connection checks to the documented local Board ports, 127.0.0.1:7820
  and :7821, both returned ConnectionRefusedError. No local Board API could
  therefore expose verification status or route this request.
- Cloud environment status reports current observations with network policy
  enforced, and no outbound identity bindings, secret bindings, runtime
  variable bindings, or inbound portals. No Windows host route was declared.

Observed result: no configured native Windows endpoint or authenticated
transport could be found locally, so reachability of the Windows staging
clone and its effective merge-gate setting cannot be verified from this
session. No inferred hostname, peer IP, or network scan was used.

The supported route is the existing authenticated user/orchestrator connection
to the actual Windows Board host, whose native winverify worker owns a
separate staging clone. GET /api/threads/win-verify?thread=T20 can report its
platform, configured flag, stagingDir, and receipts; it cannot be called here
without that endpoint and appropriate read authentication. Verification must
retain require_pass_for_merge=true and the existing branch/repository/thread
ownership binding. validate_staging_dir rejects Main, shared Git storage,
UNC paths, and staging .env configured for Main's port 7820.

Exact missing inputs: the native Windows Board URL plus its existing authorized
connection/authentication binding (or an already configured SSH/relay route),
and confirmation on that host of enabled=true, the real isolated staging_dir,
require_pass_for_merge=true, and T20's repository/branch ownership mapping.
The Linux REFUSED receipt establishes the disabled setting on the responding
Linux host only; it does not establish the settings or health of an unseen
Windows host. A fresh request should wait until this routing/configuration
condition changes, avoiding a repeated zero-test Linux refusal.

Additional connection-record cross-check: docs/evidence/windows-nightly-gap.md
contains a historical report of an online Windows Tailscale peer named
`laptop`. This is a candidate machine identity, not a configured Board URL,
SSH mapping, staging path, or authenticated connection in this environment.
Its current availability was not observed here; no peer IP was inferred or
probed. /home/person/.local/share/board is also absent, neither XDG_CONFIG_HOME
nor XDG_DATA_HOME overrides the normal discovery locations, and this worktree
has no data directory. These checks cover the Board-specific user-data path
without searching unrelated cached credentials.
