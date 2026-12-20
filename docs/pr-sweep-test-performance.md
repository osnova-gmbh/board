# Sweep test performance

The measured test is
`tests/test_pr_sweep.py::test_sweep_owned_idle_parked_checks_and_modes`.
Measurements below are from Linux with CPython 3.11.18. Windows timings require
separate verification; these numbers do not estimate Windows performance.

## Baseline and cause

The unchanged staging test initially took 2.88 seconds without tracing. Three
further runs took 3.04, 3.04, and 3.08 seconds (median 3.04 seconds).

A process trace counted 83 subprocesses beneath pytest: one isolated Board
scenario, 50 executable CLI fixtures, and 32 Git processes. On Windows the CLI
fixture also passes through its existing command wrapper; that overhead was not
measured here. The Linux subprocess counts remain unchanged. The final Windows
fixture avoids the command shell and virtual-environment interpreter redirector.

A separate cProfile run of the unchanged scenario measured these steps. Profile
times include instrumentation overhead and nested work; they are not additive:

| Step | Calls | Cumulative seconds |
| --- | ---: | ---: |
| Scenario | 1 | 3.721 |
| Module imports | | 0.943 |
| Record branch ownership | 10 | 0.012 |
| Explicit review-gate preconditions | 2 | 0.031 |
| CI watch, including both repository sweeps | 1 | 2.276 |
| Final sweep with budget one | 1 | 0.482 |
| All subprocess calls | 82 | 2.712 |

Subprocess communication spent 2.613 seconds waiting in selector polling. The
Board waits for serial CLI invocations to import their modules, POST to the
loopback HTTP fixture, read the response, and exit. Git invocations and the
parent's bounded child-process wait account for additional waits. There is no
intentional scenario sleep or remote network delay to remove. The 90-second
scenario timeout remains unchanged.

## Change

The executable fixture uses a minimal HTTP/1.0 client instead of importing
`urllib.request` and `pathlib` for every invocation. It uses the native socket
module, retains five-second socket timeouts, validates the response status, reads
until EOF, and closes the socket even on failure. NUL-delimited UTF-8 transports
argv without importing JSON in each client; OS arguments cannot contain NUL.
Responses retain their original CLI text, JSON, multiline diffs, and optional
ETag header output. Both launchers skip unnecessary site initialization with
`-S`; the fixture needs only the standard library. On Windows, a native console
launcher uses the base interpreter directly, avoiding `cmd.exe` and the virtual
environment redirector for every CLI call. The launcher comes from the existing
`distlib` development dependency and embeds the same fixture code.

All 30 original assertion ASTs are unchanged. Board remains isolated in a real
process, every CLI invocation remains a real executable process, Git remains
real, and requests still reach the live loopback HTTP server. Production code,
policy, sweep budgets, and timeouts are unchanged.

## Results

The optimized test took 1.32 seconds alone: **2.30 times faster** than the
3.04-second baseline median.

Equivalent process traces confirm the source of the improvement. Tracing adds
substantial overhead, so compare these columns only with each other:

| Measurement | Before | After |
| --- | ---: | ---: |
| Test call, traced | 6.69 s | 2.96 s |
| CLI fixture process count | 50 | 50 |
| Total CLI fixture process lifetime | 4.769 s | 1.397 s |
| CLI fixture lifetime range | 0.079–0.129 s | 0.023–0.034 s |
| Git process count | 32 | 32 |
| Total Git process lifetime | 0.322 s | 0.373 s |

Five consecutive invocations of
`uv run pytest tests/test_pr_sweep.py -n 4 -q --durations=0` ran the target alongside
the other two scenarios. All fifteen test executions passed:

| Run | Target call | Entire pytest run | Result |
| --- | ---: | ---: | --- |
| 1 | 1.29 s | 1.73 s | 3 passed |
| 2 | 1.13 s | 1.55 s | 3 passed |
| 3 | 1.23 s | 1.67 s | 3 passed |
| 4 | 1.39 s | 1.88 s | 3 passed |
| 5 | 1.24 s | 1.68 s | 3 passed |

The parallel target median is 1.24 seconds. Even the slowest parallel target run
is more than twice as fast as the unchanged standalone median.

Reproduce the verification with the locked environment:

```sh
uv sync
uv run pytest tests/test_pr_sweep.py::test_sweep_owned_idle_parked_checks_and_modes -q --durations=0
uv run pytest tests/test_pr_sweep.py -n 4 -q --durations=0
uv run python -I scripts/pre_pr_check.py --base origin/staging
```

## Reproducible Windows verification

The existing `Nightly Windows tests` workflow accepts an optional
`sweep_performance=true` dispatch. Scheduled and ordinary manual runs retain the
full Windows suite. The targeted job uses a hosted `windows-latest` runner and
`scripts/benchmark_pr_sweep.py` to:

1. Check that every assertion matches the selected baseline commit.
2. Create and later remove a detached baseline worktree.
3. Run three baseline and three optimized standalone measurements using pytest's
   call durations from JUnit XML.
4. Run the entire file five consecutive times with `-n 4`, rejecting skipped or
   failed tests.
5. Require at least a twofold reduction in the median standalone duration.

The job records the platform, exact commits, timings, assertion count, and test
counts in its summary, a check annotation, and a JSON artifact. It uses the same
locked Python environment for both revisions. The test's own subprocess timeout
is unchanged.

```sh
gh workflow run nightly-windows.yml --ref <feature-branch> \
  -f sweep_performance=true -f baseline_ref=<unchanged-commit>
```

This produces actual Windows execution evidence independently of the local Board
helper. It does not enable that helper or manufacture a local verification
receipt. The helper's effective enablement is the conjunction of its enabled
flag and a nonempty staging directory; a generic disabled receipt cannot identify
which underlying setting or environment override caused it.


The first hosted Windows comparison verified all 30 unchanged assertions and all
five parallel runs, but measured only a 1.68-fold standalone improvement (median
9.317 seconds before and 5.546 seconds after). This exposed additional Windows
launch overhead that Linux measurements did not cover. The native launcher and
base-interpreter change addresses that remaining overhead; it requires another
hosted measurement before the Windows performance goal can be considered met.
