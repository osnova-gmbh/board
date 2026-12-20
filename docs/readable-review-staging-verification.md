# Readable review boundary: cloud staging verification

Decision `276a6w6n` requests a fresh run of the existing synthetic boundary suite,
without retrying T764 or running a model. The assigned thread branch was
fast-forwarded to the fetched `origin/staging` commit
`c7087122156b1d901738d7a981b2fabbda9a96ef` before testing. This is the tested
application and test revision, rather than the earlier `c90406cf` revision.

The run used Linux x86_64, CPython 3.11.18 and pytest 9.2.0 from the worktree's
`.venv`, installed with `uv sync --locked`. From the assigned worktree:

```sh
mkdir -p .scratch/readable-verification/tmp .scratch/readable-verification/data
set -o pipefail
BOARD_DATA="$PWD/.scratch/readable-verification/data" TMPDIR="$PWD/.scratch/readable-verification/tmp" uv run pytest tests/test_readable_tool_boundary.py tests/test_approval_metadata_boundary.py tests/test_approval_shape_boundary.py -v -p no:cacheprovider 2>&1 | tee .scratch/readable-verification/boundary.log
```

Result: **18 passed, 68 subtests passed in 8.32s**, exit 0. No failures or skips.
The fixture additionally assigns each test its own temporary `BOARD_DATA`,
settings and authority paths. The temporary root is under this worktree.

The tests launched actual integrity-checked gate subprocesses and the real
permission bridge against the production HTTP handler on ephemeral loopback
ports. They exercised process identity/proofs, pending cards, answer retrieval,
SQLite/file persistence, SSE admission and resumed decisions. Readable scope and
ordinary JSON escaping survived intact. Opaque/nested/external instruction text
and claimed authority did not grant permission; synthetic denials kept them
blocked. Malformed/oversized inputs were refused without an engine call, and a
user-only mutation still required a decision. Controlled engine responses capture
prompts and enforce synthetic denials; these results do not prove a live model's
semantic classification. No proposed task or command was executed by those gates.

The supplementary existing approval/receipt run used the same tested revision
and isolation variables:

```sh
BOARD_DATA="$PWD/.scratch/readable-verification/data" TMPDIR="$PWD/.scratch/readable-verification/tmp" uv run pytest tests/test_codex_gate.py tests/test_caller_check.py tests/test_user_only_gates.py tests/test_hook_allows_go_aheads.py tests/test_script_step_go_ahead.py tests/test_remembered_yes.py -q -p no:cacheprovider 2>&1 | tee .scratch/readable-verification/regressions.log
```

Result: **85 passed, 73 subtests passed in 24.33s**, exit 0. No failures or skips.
This includes the existing exact worktree receipt/cwd and one-use receipt cases;
no receipt generation or matching code was changed.

`uv run python -I scripts/pre_pr_check.py --base origin/staging` passed, as did
the enabled `.githooks/pre-push` check. For this documentation-only delta, the
checker selected zero affected test files and zero static checks; the explicit
behavioral runs above supply the verification evidence. Raw console logs remain
under the ignored `.scratch/readable-verification/` directory, with no host or
captured review evidence uploaded. No fixes were needed.

This verification changes documentation only: no application code, generated
prompt or static prompt changes. No regression has been confirmed. T619 receipt
matching is unchanged. No T764 retry, live-model trial, captured-call execution,
source/snapshot upload, running-Board restart, shared-checkout source edit or
state/policy/settings/permission edit occurred. T764's independent review,
commit/upload and separate Git-hook permission card remain unresolved. The
previous implementation takes effect only on the next normal Board restart;
this test run does not activate it in a running Board.

## Quality-review follow-up

The cloud recheck at application/test revision
`f5d89519456a2db24fadc6d8a325156b0ddd4876` used the same `uv run` environment
and isolated data/temp roots:

```sh
BOARD_DATA="$PWD/.scratch/readable-verification/data" TMPDIR="$PWD/.scratch/readable-verification/tmp" uv run pytest tests/test_readable_tool_boundary.py tests/test_approval_metadata_boundary.py tests/test_approval_shape_boundary.py tests/test_bridge_restart.py -q -p no:cacheprovider 2>&1 | tee .scratch/readable-verification/review-recheck.log
```

Result: **41 passed, 68 subtests passed in 11.69s**, exit 0. This adds the real
bridge restart/retry suite to the original three boundary files, including its
same-ID/same-proof retry and changed-proof rejection checks. No timeout or
functional failure reproduced in this serial run. The separate 85-test result
above remains evidence for its original tested commit, not a fresh 85-test run
on this later revision. The boundary document now names both original file sets,
the existing 400/413 admission split and retry-preservation guard, and the fixed
fixture deadlines/load limitations. No gate/HTTP/receipt implementation changed.

The reported uncommitted `tests/browser/test_ui_e2e.py` edit cannot be verified
from the configured repository: the assigned worktree was clean before this
follow-up, PR #1129 changed only this report, and original implementation PR #721
also has no browser/UI file. The quoted sentence about current-main integration
and final validation is absent from the fetched boundary document. A reviewed
PR/head and the missing diff are needed to identify that browser change; it has
not been invented, committed or declared fixed here. This follow-up changes two
documents and does not change browser fixtures or UI. The host PC worktree is
unavailable in this cloud environment.
