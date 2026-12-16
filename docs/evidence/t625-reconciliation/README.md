# T625 reconciliation — order rtmnyveu

This checkpoint changes evidence/documentation only. It does not change application code,
product prompts, settings, ownership records or retained historical review outcomes.

## Post-merge verification

PR #560 merged as `489cba3d031ea429bae671a0a07bd03079a8e886`.
GitHub REST reports main run [49823186924](https://github.com/osnova-gmbh/board/actions/runs/49823186924)
completed successfully at `2edf9f11a97fcd1fff9a15db915f8071662e3798`.
The compare from #560's merge to that commit reports `status=ahead`, `behind_by=0`,
and merge base `489cba3d031ea429bae671a0a07bd03079a8e886`.
This is the accepted containing-green post-merge receipt. The obsolete exact-merge
run's cancellation and later mypy failure remain historical facts; no further rerun was made.
Merge status and CI establish no historical branch attribution.

## Code and prompt scope

Original source instruction: “Run independent reviews in cloud VMs by default”; its explicit
API requirement was “whenever `cloud.place(None, cwd, engine)` allows cloud placement”.
At #560, review creation uses `cloud.place` and `cloud.set_cloud` before launch; the run path
honors cloud dispatch and clears obsolete provider/session fields on cross-vendor failover.
Antigravity has `review=True`, a hooked read-only/plan review path, and participates in
selection/failover. UI reviews prefer Gemini, Claude and Codex ahead of Pi. The workflow adds
the exact requested UI regex/output and uses `needs: lint` plus a PR-only path condition;
main/trunk pushes, merge-group and manual events were present in that delivered version.

The visual fallback is prompt scope inside Python, not executable media extraction:
“If your engine cannot play WebM natively, use ffmpeg or Python to extract evenly spaced
PNG keyframes throughout each recording before judging motion/timing”. This instruction
and capability/argument tests do not establish that a provider actually viewed a recording.
No `prompts/` file changed in #560. Its application changes are in `board/reviews.py`,
`board/runs.py`, `board/cloud.py`, engine capability/Antigravity modules and `board/visual_review.py`,
plus workflow/tests.

Current source inspected: `52a4f796` (detached isolated worktree `/tmp/t625-reconcile`).
The capability and keyframe instruction remain. Selection now uses configurable `vision_order`
(default Gemini/Claude/Codex), excludes Pi from visual reviews, and preserves cloud-only
subscription failover. Later PR #798 explicitly pins local snapshots to their original
worktrees (`reviewLocal`); this deliberately narrows the original cloud default for local work.
Later PR #853 explicitly removes push-triggered checks for CI cost, retaining PR path filtering,
merge-group/manual coverage and nightly coverage. Thus the original “always on main/trunk push”
event requirement is no longer current policy. These later changes were identified, not reverted.

## Actual isolated launcher/server trial

`live-probe.py.txt` is the executed driver, not a mocked engine test. It starts the real
`board.app.Server`/HTTP handler, uses an isolated SQLite `BOARD_DATA`, a disposable Git repository
with a GitHub origin, and invokes real `runs.start_run` for a plan-mode Codex quality-review thread.
It does not replace runner, subprocess, readiness or transport functions. The parent stays held;
no live owner Board is mutated. See `runtime-receipt.json`, `usage.jsonl` and `reviewer-process.jsonl`.

Observed HTTP `/api/health`: 200. Actual reviewer process: PID 1482, run `c90b5c1c`,
`/opt/codex/bin/codex exec`, `-s read-only`, cwd `/tmp/t625-runtime/repo`.
The real launch ledger records `where: local`; the review uses the later local-worktree rule.
The source file remained byte-for-byte unchanged. The process exited with a terminal
`turn.failed`: `403 Forbidden: Domain forbidden` from the ordinary Codex Responses endpoint.
Board retained the trial as `failed`/`brokeOff`, not PASS. No review verdict, model tool execution,
cloud VM execution or visual inspection is claimed. The CLI's own reconnect notices are retained;
this driver submitted only one review.

Only Codex is installed. Claude, Pi and Antigravity/Gemini executables are absent. The installed
Codex CLI lacks the Board native `exec --cloud --json` interface. Actual placement/readiness
results are retained separately in the receipt. A theoretical `cloud.place` success for Claude
does not mean its absent executable ran. Authentication alone supplies no execution evidence.

## Observation and retained outcomes

One supported read-only `codex cloud list --json --limit 20` observation was attempted; it returned
403 Domain forbidden. No exec resume, replacement native submission, guard removal, ownership
claim or state reconstruction was attempted. This workspace has no owner Board data/receipts
binding an unresolved T625 native session/message/turn; an exact history observation cannot be
performed without that binding and a supported observer client. Current documented Board recovery
uses `codex-exec --board-observe` with `board-history-v1`, `thread/turns/list` and `thread/items/list`;
it is not exec resume. Missing history is unresolved, never evidence of remote completion.

The earlier #560 test logs and screenshot artifacts in `/tmp/t625-*` remain untouched. Their final
non-browser receipt is 3213 passed, 2 skipped, 6 xfailed and 4047 subtests; the browser receipt is one
passed. PR #560's GitHub review-submission and inline-review lists were empty; the issue timeline
contains queue/merge notices, not an independent provider verdict. No substantive historical
review verdict or owner-instance runtime trial was found here. Their location was requested;
absence in this checkout does not invalidate or supersede outcomes retained elsewhere.

## Concrete remaining requirements

- Retrieve the original retained runtime/review receipts and any exact unresolved native
  session/message/turn binding from the owner Board. Preserve each prior outcome and quota/error.
- To prove a review actually ran in its selected cloud environment, use the authorized owner
  instance with a functioning native client/provider and retain bound launch, terminal result,
  execution-environment identity and review verdict. This VM cannot supply that proof.
- To prove Gemini multimedia review, use an available Antigravity/Gemini reviewer with actual
  PNG/WebM evidence; retain the media-inspection/keyframe record and final verdict. Source
  selection and prompt text alone are insufficient.
- If the original unconditional cloud/local and push-trigger policies are to be restored,
  reconcile that instruction with the later explicit local-snapshot and CI-cost policies first.
  No demonstrated application defect requiring a patch was established by this trial.

## Focused current-source regression validation

The unmodified detached source at `52a4f796` passed **88 tests and 4 subtests** in
10.55 seconds: cloud-review placement, reviewer failover, Antigravity arguments,
visual critic behavior and local Codex worktree/gate behavior. The exact command was:

```sh
uv run --with pydantic --with pytest --with pyyaml python -m pytest tests/test_cloud_reviews_t625.py tests/test_review_engine_fallback.py tests/test_antigravity_engine.py tests/test_visual_review_wave6a.py tests/test_codex_local_work.py -q -p no:cacheprovider
```

`current-regressions.log` retains its result. These regressions include controlled seams;
they are not substituted for the separate real-process failure receipt. Encoding validation
passed on this evidence-only checkpoint. No unchanged full suite, obsolete merge CI, or
native model submission was repeated after the isolated trial.
