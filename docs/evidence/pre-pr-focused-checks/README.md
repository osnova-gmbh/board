# Focused pre-PR checks: evidence format

`scripts/pre_pr_check.py` now prints, and with `--list --json` publishes, a `pre-pr-evidence/1` document before it runs or trusts anything. Examples next to this file are checked by `tests/test_pre_pr_check.py`; [examples.json](examples.json) indexes them.

## Document

| Field | Meaning |
|---|---|
| `result` | `passed`, `failed` or `rejected` (below) |
| `reason` | One sentence naming why |
| `base`, `head`, `key` | Merge-base, HEAD, and the coverage key |
| `changed_files` | Every file in the diff against the merge-base |
| `selected_tests` | Each unit test file with `blob` (its git blob at HEAD) and `why` it was selected |
| `browser_tests` | Each browser test file with the reason the UI contract is affected |
| `deferred_risks` | What the run did not prove: unclear dependencies, Windows-only files, capped tests, warnings, earlier failed runs of the same tree |
| `docs_only`, `docs_problems` | Docs-only edits run no tests; relative Markdown links are validated and a broken one fails |
| `observations` | Counts and failed ids from pytest, recorded per step |

Coverage key: tree, base (merge-base), OS, Python, dependency files, selector version, workflow files (`checks.yml`, the hook) and the pinned mypy. A receipt in `.git/pre-pr-pass.json` also stores the blob of every test file it covered.

## The three results

- **passed**: every requested test ran, or a receipt covering every requested test was accepted. Deferred risks are still listed. See `passed-narrow-edit.json`.
- **failed**: a step failed. The attempt is kept in `.git/pre-pr-failures.json` for that tree and base; a later passing run of the same tree reports it as a deferred risk and stores it in the receipt, so a passing rerun does not explain it away. See `failed-first-run.json`.
- **rejected**: a proof was offered and refused. See `rejected-zero-file.json` (a receipt covering 0 of 5 files, offered for the full suite) and `rejected-stale-base.json`.

The three results are written from the task text; the CONTEXT.md the plan names is not in the repository, so reconcile the names with it when it lands.

## Reuse rules

The requested tests are resolved first (`--full` means every unit file), then the receipt is judged against them. A receipt is reused only when its schema is current, its scope is local, it passed, is complete, was not cancelled, skipped no required test, every key field matches and every requested test file has the same blob in it. A partial run never sets `full_unit`, so it never authorizes `--full`. `--gate remote` never accepts a local receipt. Legacy receipts (no `schema`) prove nothing.

## Legacy check mapping

| Legacy check | Evidence |
|---|---|
| `lint` | static checks of the run; unchanged in `checks.yml` |
| `ui-gate` | `browser_tests` |
| `pydantic-compat` | `selected_tests` containing `tests/test_start_when.py` or `tests/test_waits.py`; the job stays the proof |
| `tests (ubuntu-latest)` | full unit coverage; only the remote shards prove it |
| `tests (windows-latest)` | the Windows deferred risk; only the Windows job or the board's Windows verification proves it |

The workflow only adds the evidence to the `lint` job's step summary (`--list`, nothing is re-run). Every required job keeps its name.

## Selection for a cloud launch fix (#1226)

Eight changed files: `board/cloud.py`, `board/engines/cloud.py`, `board/runs.py`, `cloud_runner.py`, `scripts/test_shard.py` and three tests. Base `920e24da`, head `e61c8160`; lists in [before](selection-1226-before.txt) and [after](selection-1226-after.txt).

- The reported "3,258 affected tests and 87 browser tests" were test cases, not files. Today's selection is 206 unit files (3,292 cases by `pytest --collect-only`) and 13 browser files (87 cases).
- Why 206: `board/runs.py` is imported widely: of the 206 files, 57 are selected only by importing a changed module, 45 only through a module that imports one, and 62 by both. The rest come from changed symbols, references and the three edited tests. The reason is in the "after" list; the old list printed the same reasons without a summary.
- Why 13 browser files: the changed code reaches `board.web`, `board.pagefiles` or `board.payload` through `board.adopt`, `board.cleanup`, `board.cloudturns`, `board.continuity`, `board.intake` and `board.local_worktree`. The evidence now says so for each browser file; before it said nothing.
- After also flags that `board/engines/cloud.py`, `cloud_runner.py` and `scripts/test_shard.py` are Windows-specific paths this Linux run cannot verify.
- The selection is not narrowed. Narrowing a change to `board/runs.py` needs a reason class (direct import versus transitive importer) the tests do not yet support; this change explains it first.
- The save warning (`FinishedMessageConflict` from `board/db.py`) and the first-run failure of the decision-prompt concurrency test (`tests/test_continuity.py::FallbackBudget::test_the_decision_prompt_survives_threads_added_while_it_is_built`, selected through `board.runs`) were not reproduced: that test passed 3 of 3 alone. Nothing here claims their cause. What changed is that pytest failures, warning counts and failed ids are recorded per run, an earlier failed run of the same tree is kept, and the next passing run says "an earlier run of this same tree failed" and "N pytest warning(s) were raised" instead of showing only green.
