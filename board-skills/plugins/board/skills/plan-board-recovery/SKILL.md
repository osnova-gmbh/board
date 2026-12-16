---
name: plan-board-recovery
description: Plan Board recovery from verified findings with rollback anchors, severity priorities, conflict-free cloud waves and explicit live-verification criteria. Use when turning verified Board findings into rollback anchors, severity rankings, and conflict-free cloud recovery waves.
---

# Recovery plan

Run independently or from [recover-board](../recover-board/SKILL.md). Require an
evidence ledger; reconstruct missing reproduction evidence with
[audit-board](../audit-board/SKILL.md) before scheduling speculative fixes.
Read `docs/merge-queue.md` and the current repository rules.

1. Record rollback anchors before execution: full base/main and working head SHAs,
   branch, dirty state, PRs, runtime revision, settings/state backup location and
   restore procedure. Back up sensitive state securely, never commit it. Preserve
   other work. Describe rollback validation and who may authorize disruptive restores.
2. Rank verified findings by severity (critical data loss/security/unavailable;
   high broken primary flow; medium partial failure; low limited impact), blast
   radius and dependencies. Separate blocked evidence from confirmed defects.
3. Build ordered waves. Each work item must name finding IDs, cloud VM/Board cloud
   thread owner, isolated branch/worktree, owned files/state/services, dependencies,
   behavioral tests, live acceptance criteria, rollback anchor and PR scope.
   Parallelize only disjoint file and runtime/state ownership. Serialize shared
   files, migrations, restarts and dependent contracts; resolve conflicts before
   dispatch. Bound concurrency to available cloud capacity, never the owner's PC.
4. Define observable pass/fail criteria per finding and regression flow: request
   and persisted result, restart survival, queue progression, desktop/mobile
   interactions and expected logs. Name required live services and credentials;
   unavailable prerequisites block sign-off, not silently reduce coverage.
5. Require [design-board](../design-board/SKILL.md) and owner option selection
   before significant production UI changes. Include that gate in dependencies.

Output the rollback register, prioritized ledger, wave/ownership matrix and
verification checklist. A clean ledger produces a no-fix plan plus live sweep.
Hand to [execute-board-recovery](../execute-board-recovery/SKILL.md) or return
this plan for a standalone planning request. Do not dispatch during planning.
