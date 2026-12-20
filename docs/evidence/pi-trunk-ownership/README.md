# Pi Trunk ownership evidence

Scope: code and regression tests; no prompts changed. Baseline staging is
`fb24bb1337ead3f74b3552a90b730f5872ce54a1`. T792 and its merged PR #1177
were not modified. No earlier T1551 branch or PR was found remotely.

## Existing behavior and remaining gaps

Staging already includes saved successful-origin-push ownership evidence from
PR #821 (`2edf9f11`), and the Trunk green/head/base guard introduced in
`e0ae447f`. Those protections remain in place.

Staging `board/agents.py:pi_gate` supplies `"thread": tid, "run": run_id` in
its captured rules. `pi_gate.py:gate` forwards these as `"--board-thread"`
and `"--board-run"` to the hash-checked hook. That wiring needed no change.
However, staging `policy_hook.py:decide` calls
`verdict = policy.command_verdict(cmd, cwd)`, so the local guard has no trusted
ownership fact when the launch folder is on another branch. The staging guard
then tests `_on_branch(info.get("headRefName") or "", cwd)`.

The first hook-level trial also exposed a second refusal after ownership passed:
`the rule parser cannot fully classify this network or CLI command`. The new
syntax recognizer handles only a standalone literal Trunk comment after the
complete policy verdict; compound commands still take the normal path.

Native Pi needed an additional evidence fix: staging `steer_runner.py` handles
`elif ty == "tool_execution_start":` by emitting a command without a tool ID,
and has no `tool_execution_end` case. Such a stream cannot prove a successful
push. The runner now correlates native bash tool IDs and emits a successful
completion only for explicit `ev.get("isError") is False`. Missing, error,
wrong-tool, orphan and duplicated results cannot establish ownership.

## Trusted boundary

The new `/api/perm/trunk-ownership` lookup uses the existing permission bridge's
current-run and OS process-ancestry authentication. It reads Board-owned launch
metadata, the current run's exact correlated command log, repository origin and
push destination, the branch registry and conflicting claims. Its response is
bound to the requested thread, run, repository and branch and is rechecked after
reading evidence outside `store.lock`.

Source quotations from the fix:

- `trunk_ownership`: "Bare registry branch names and caller-supplied evidence are insufficient."
- `trunk_owned`: "This is only evidence for the Trunk guard. The complete command still goes through classification, green/head/base checks and all ordinary permissions."
- `TRUNK_OWNER`: "Only the Trunk guard consults this Board lookup; cleanup rights never consume it."

The lookup never populates `OWN_BRANCHES`; delete and force-push permissions keep
their existing rules. A caller-supplied `own_branches` list does not satisfy the
Trunk guard. Neither queue submission nor a merge comment is performed by tests.

## Observed trial

Run `uv run pytest tests/test_pi_trunk_ownership.py -q -s`.
The test launches the production Python Pi hook through `agents.pi_gate`'s actual
integrity-checked launcher and serves production `board.web.H` on loopback. Git
uses separate disposable staging and feature worktrees plus a disposable bare
mirror. A controlled Pi RPC process performs a real Git push; the production
`steer_runner.py` translates its native tool events into Board's persisted log.
The bare mirror's branch SHA is checked against the actual pushed HEAD.

GitHub observations for green/red/pending/fork/moved-head/base-conflict cases
come from an explicitly read-only `gh` executable fixture. These are controlled
external-service inputs, not claims of live GitHub CI/Trunk execution. All Board
routing, peer authentication, Git, disk evidence, runner and hook processes are
real. No model is called and no real merge comment is posted. The fixture fails
on any GitHub invocation except PR reads and comparison reads.

The baseline staging hook, with the same evidence and worktrees, refuses the
request. The fixed hook accepts current thread/run/repository ownership and
accepts it again after restoring evidence. See [hook-outcomes.json](hook-outcomes.json)
for every observed outcome and the zero-mutation count.

The focused existing hook/engine/queue suite passed 89 tests and 623 subtests.
The native-runner/ownership/steering/evidence suite passed 78 tests and 41 subtests
before adding the additional native-completion and moved-head negative cases;
the expanded worktree trial then passed separately.

The existing 500-thread Playwright `tests/browser/test_ui_e2e.py::test_board`
passed. Desktop 1440px and mobile 390px captures were visually inspected: controls,
thread columns and mobile composer rendered correctly. The cloud has system
Chromium 156; `BOARD_CHROMIUM=/usr/bin/chromium` selected it for that trial.
The unmodified pre-PR gate's expected local browser executable paths were mapped
to the same installed Chromium after the browser download domain returned 403.

The pre-push gate's first attempt passed all six static gates and 1,781 tests,
but refused publication because the new internal permission-bridge route was
missing from the existing route-boundary test's bridge exception list. That list
was corrected; the policy's shell allowlist was not expanded. Final full-check
results and Windows verification are reported with the branch delivery.

The required sibling smoke also passed through `scripts/board_env.py`: an empty
Main checkout on port 7820 reported `selfUpdateMode: manual`, and the sibling
Staging checkout on port 7821 reported `selfUpdateMode: auto`. Both returned HTTP
200 and healthy storage, and both were stopped after the trial. Their data was
isolated; PR watching and cloud auto-provisioning were disabled for this smoke.
The GitHub CLI fixture has a Windows `.cmd` launcher as well as a POSIX executable.

A subsequent full gate reached 1,659 passing tests before an unrelated ORCH
steering test observed `state == answered` before its `answer` field existed
(`test_release_resume_held_send_and_startup_all_clear_stale_orch_hold`). This is
being checked separately before rerunning the required gate; no ORCH production
code was changed for this task.
