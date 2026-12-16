# T733: verification task scope investigation (incomplete)

Cloud baseline: origin/main `3010dac`; isolated worktree
`.worktrees/verification-task-scope`, branch `fix/verification-task-scope`.
No application or prompt changes have been made. No live Board data was accessed.

## Required behavior

Operational changes and originally required live trials must retain the real
behavioral verification requirement. A title, agent self-scoping, clean closing
fields or a future-thread reference cannot waive it. Actual user/plan delegation
and read-only evidence limits must be evaluated against original requirements.
Closing fields and the user's acceptance decision must remain intact.

## Current source and provenance

`board/textrules.py::verification_gap(answer, summary)` says:

> An explicit admission of missing operational proof cannot be scoped away.

It splits `answer + "\n" + summary` into sentences, applies live/skipped and
mock-only patterns, and returns the first matching sentence. It receives no
original task or change ownership. `not_finished` invokes it before `_open_items`.
Other callers are decision application, auto-accept guards/proof, and late-summary
withdrawal. A safe implementation must cover all those entry points consistently.

`prompts/decision-engine.md` says:

> Operational code/config changes require live behavioral verification.

The code's unconditional scan is broader than that quoted prompt requirement.
This observation alone does not establish that either reported real thread should
be considered complete.

PR #574 (merged as `e6e5f1e`) introduced the guard, late-summary continuation and
cloud ownership attribution together. PR #563 documents the earlier missing native
command ownership evidence. Their ownership gates are outside this task's fix
scope. Repository history and PR title/body lookup did not expose T721's work;
absence from these sources is not proof no concurrent work exists.

`status.first_task` returns only a shortened first message (3000 characters).
Completion must not infer the absence of an original live requirement from such
a truncated view. `ownbranches.of` can backfill persisted ownership from logs;
absence of ownership records alone is not proof of no operational changes.

## Reproduction on baseline

These are synthetic real-function observations, not reconstructed thread reports.
Each answer included `GOAL REACHED: yes`, `LEFT: nothing`, `NEEDS YOU: nothing`.
Both `verification_gap` and `not_finished` returned the matching admission:

| Current answer / summary | Result |
| --- | --- |
| Read-only source audit complete. The live runtime check was not performed. | Blocked: The live runtime check was not performed. |
| Implemented the runtime change. Live verification was skipped. | Blocked: Live verification was skipped. |
| Implemented the queue change. Tests are mock-only. | Blocked: Tests are mock-only. |
| Live runtime check passed. / summary: Live runtime check was not performed. | Blocked by summary |
| Previous report: blockquote Live verification was skipped. Current live runtime check passed. | Blocked by blockquote |
| Live runtime check passed. / no summary | No unfinished reason |

Reproduce by calling the two functions with the table's strings plus the closing
fields. This establishes current scan behavior, not whether the original task's
proof requirements have been met.

## Missing evidence and unfinished verification

The checkout contains neither T670's original task and actual latest report nor
T584's original task, authoritative plan assigning acceptance to T587 and actual
latest report. The user describes them but explicitly requires inspection rather
than assumption. T721's current work is also unavailable here. Requested those
sources in-session before choosing exemptions or editing application code.

The focused command `pytest tests/test_t667_cloud_verification.py -q -p
no:cacheprovider` could not start: `pytest: command not found`. No tests passed by
virtue of that command. No isolated real-server/disposable-repository verification,
full required suite, PR CI or main CI has been performed. No completion fix is
claimed. Next work needs the original records/plan and T721 context, followed by
a narrowly scoped implementation, positive/negative behavioral tests and real
server/repository verification. Do not waive proof requirements using this note.

## Decision i44azjzd: configured-source lookup and dependency recovery

The following follow-up observations supersede the earlier unattempted discovery
and unavailable-pytest statements. Application code and prompts remain unchanged.

### Record source provenance and exact lookup results

At baseline `3010dac`, the documented discovery procedure is
`board-skills/plugins/board/skills/dispatch-from-board/SKILL.md:17-25`:

> Check the `BOARD_URL` environment variable
>
> Otherwise check a remote config JSON file (`BOARD_REMOTE_CONFIG`,
> `~/.config/board/remote.json`, or `~/.board/remote.json`)
>
> Check `BOARD_PORT`, then read `data/runtime/port` (or
> `$BOARD_DATA/runtime/port`) if present and numeric, otherwise default to `7820`.

`docs/persistence.md:3` identifies the persisted source:

> Board uses a local `BOARD_DATA/board.db` through `BoardStore` in `board/db.py`.

Its line 22 clarifies:

> After the first successful database commit, **the database is authoritative**.

Read-only discovery in this Cloud environment found:

- No environment keys starting with `BOARD_`; specifically `BOARD_URL`,
  `BOARD_REMOTE_CONFIG`, `BOARD_DATA` and `BOARD_PORT` are unset.
- `/home/agent/.config/board/remote.json` and
  `/home/agent/.board/remote.json` do not exist. Additional repository-local
  `board.remote.json` and `.board/remote.json` do not exist.
- The original checkout has no `.env`, `board-settings.json`, `data` directory,
  `runtime/port`, `data/runtime/port`, `data/state.json` or `data/board.db`.
  These checks read only path existence; no original-checkout files were changed.
- Before tests, the task worktree likewise had no runtime port or persisted data.
- `urllib.request.urlopen('http://127.0.0.1:7820/api/update', timeout=5)` failed
  with `URLError: <urlopen error [Errno 111] Connection refused>`.
- The same read-only GET to `http://127.0.0.1:7820/api/state` failed identically.
  No authentication bypass, policy change, remote dispatch or live write was tried.
- `rg --files --hidden --no-ignore /workspace`, filtered to `board.db`,
  `state.json`, `remote.json` and filenames containing T670/T584/T587/T721,
  found only the task worktree's newly test-generated `data/state.json` and
  `data/board.db`. Reading that JSON showed only the synthetic T667 fixture from
  `tests/test_t667_cloud_verification.py`, not a live T667 record. Those files
  did not exist before the test run and are not original-task evidence.

Thus no configured live Board source was located here. T670/T584 original tasks,
actual reports, T584's authoritative T587 delegation plan and current T721 work
remain inaccessible. Existing T667 code/PR evidence is available, but its live
thread record is not. Do not treat this absence as proof of source-only work or
an exemption from a required trial.

### Overlap checks

Read-only GitHub lookups used the environment's configured repository access:

- `gh pr list --repo osnova-gmbh/board --state all --search T721 --limit 30
  --json number,title,headRefName,state` returned `[]`; T670 and T584 queries
  also returned `[]`.
- `gh api search/issues -X GET -f 'q=repo:osnova-gmbh/board is:issue T721'`
  returned `total_count: 0`; equivalent T670 and T584 queries also returned 0.
  The initial queries without `is:issue` failed HTTP 422 with `Query must include
  'is:issue' or 'is:pull-request'`; they were corrected, not interpreted as empty.
- `git log --all --oneline --grep='T667\|T721\|verification' -25`, plus
  path history for textrules/summaries/decisions, found the already merged #574
  guard and #637 guarded-auto-accept additions. #563 remains the preceding
  missing-ownership diagnostic investigation. These are relevant existing work,
  not authorization to change attribution or auto-accept settings.
- `gh pr list ... --search verification` identified those existing PRs and no
  specifically named task-scope fix; search results cannot establish absence of
  unnamed concurrent work.
- `git ls-remote --heads origin '*721*' '*667*' '*verification*'` returned
  `fix/t667-cloud-ownership` at `2d40869cea1bee0606f0e92dcc0e4b8621a1b533`,
  this task branch, and `trunk-merge/t644-verification-vvdx3tzq` at
  `2f27ad3627251ed9076db293c289431c28efda95`. The latter was fetched for
  inspection without another worktree. Its tip is the historical merge of #568,
  not an identified T721 task-scope fix. The first fetch failed because the
  sandbox was read-only; the authorized escalated retry succeeded.

Exact PR sources:
https://github.com/osnova-gmbh/board/pull/563,
https://github.com/osnova-gmbh/board/pull/574,
https://github.com/osnova-gmbh/board/pull/637.
#574 describes its completion change as:

> Operational reports admitting skipped/deferred/out-of-scope live trials or
> mock-only testing now receive a live-verification continuation

Its source and prompt changes must be distinguished from the still-unimplemented
scope correction described above.

### Dependency recovery and validation

`README.md:235` documents:

```sh
uv run --python 3.11 --with pytest python -m pytest tests -q -p no:cacheprovider
```

Used that setup with a focused test target. It downloaded CPython 3.11.18,
created `.venv` only in this worktree and resolved project dependencies plus pytest.
`tests/test_t667_cloud_verification.py`: **20 passed in 1.50s**.
This suite includes real disposable Git repository and local HTTP transport
checks, but its HTTP server impersonates GitHub; it is **not** the required real
Board server proof of a new completion fix. A subsequent baseline run explicitly
sets temporary `BOARD_DATA` to avoid imports persisting fixture state in the
worktree's default data directory.

No application change is justified yet by the missing original-task evidence.
No claim is made that the real T670/T584 decisions are false positives, and no
PR or merge request is appropriate for this incomplete investigation. The next
required input is a Cloud-reachable read-only Board source or authoritative
export of the named records/plan; pytest is no longer the blocker.

The explicit-isolation baseline finished: `tests/test_t667_cloud_verification.py`
and `tests/test_status_and_routing.py` together **57 passed in 53.10s**, with
`BOARD_DATA=/tmp/board-t733-baseline-fcs71r1_` supplied before imports (the
routing suite additionally creates its own temporary data). Encoding and
`git diff --check` passed for this documentation update. Full repository checks,
real Board server completion scenarios and CI remain unrun; there is no code fix
to validate or submit for acceptance. The original checkout remains at `8f04deb`
on `work`; this worktree remains the only added worktree.
