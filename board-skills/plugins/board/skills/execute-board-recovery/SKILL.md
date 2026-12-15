---
name: execute-board-recovery
description: Execute and supervise Board recovery waves exclusively on cloud VMs or Board cloud threads, require real behavior tests and land PRs through repository merge policy. Use when executing or supervising approved Board recovery waves in the cloud.
---

# Execute cloud recovery

Run independently or from [recover-board](../recover-board/SKILL.md). Require a
verified ledger, rollback register and ownership/wave plan; reconstruct them via
[plan-board-recovery](../plan-board-recovery/SKILL.md) when absent. Check current
repository instructions and `docs/merge-queue.md` before dispatch or landing.

1. Dispatch workers **exclusively through cloud VMs / Board cloud threads** (see
   [dispatch-from-board](../dispatch-from-board/SKILL.md)). Never run recovery
   workers on or saturate the owner's local PC. Use bounded cloud concurrency,
   isolated branches/worktrees and temporary `BOARD_DATA`. If cloud dispatch is
   unavailable, report the block; do not fall back locally.
2. Give each worker finding evidence, owned files/state, base SHA, acceptance
   checks, rollback anchor and required artifacts. Supervise status and collect
   commits, logs and reproduction results. Stop overlap; serialize conflicting
   changes and shared runtime operations. Do not hold `store.lock` over I/O.
3. Require real behavioral tests through HTTP, disk, browser or actual function
   calls, plus live integrations for service-dependent claims. Reject mock-only
   success, silent skips and "out of scope" sign-offs for assigned acceptance
   criteria. Missing access remains blocked. Require the
   [design-board](../design-board/SKILL.md) approval gate for significant UI work.
4. Review minimal changes, rerun failed reproductions, integrate each wave and
   execute the repository's lint, typing, encoding, policy, pytest and browser
   checks. Resolve regressions before releasing dependent waves.
5. Commit and push progress to task branches; open one PR per task. Use the
   configured merge queue and repository landing rules without bypasses or force
   pushes. In Board cloud sessions never call `gh pr merge` or a merge API:
   wait in the foreground for all checks on the full head SHA, then emit
   `MERGE REQUEST: owner/repo#number <40-char-head-sha>` when authorized. Board
   performs the configured landing. Do not claim merged until confirmed; after
   confirmation watch main CI for that merge commit and report its result.
6. Run [verify-board-live](../verify-board-live/SKILL.md) against the resulting
   running revision. Return failures to planning and execution, retaining anchors
   and evidence. Do not declare recovery finished on unit tests alone.

For standalone execution, report wave outcomes, exact heads, PR/check status,
landing state, live-verification handoff and unresolved blocks. Never restore
state or roll back unrelated work without the applicable authorization.
