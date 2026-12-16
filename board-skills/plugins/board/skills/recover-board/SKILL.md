---
name: recover-board
description: Run end-to-end Board emergency recovery or periodic full-stack health sweeps through audit, planning, cloud execution and live verification. Use when Board needs emergency recovery or a periodic full-stack health sweep across settings, backend, runners, tests, and live UI.
---

# Recovery router

Use for emergency recovery and periodic health sweeps across settings, backend,
state/runners, test authenticity and live UI. Follow repository safety and merge
rules. Like core-skillplane's `build-and-merge-feature`, delegate detailed work to
phase skills and repeat the fix/verify loop until evidence supports completion.

1. Run [audit-board](../audit-board/SKILL.md). Preserve its evidence ledger.
2. Run [plan-board-recovery](../plan-board-recovery/SKILL.md) with that ledger.
   A clean sweep needs no manufactured fixes or implementation waves.
3. Run [execute-board-recovery](../execute-board-recovery/SKILL.md) for approved
   findings, using isolated cloud workers and explicit ownership per wave.
4. Run [verify-board-live](../verify-board-live/SKILL.md) against the resulting
   running revision, even for a clean sweep. Feed failures back into audit/plan
   and repeat execution and verification before declaring recovery complete.

Each child is independently runnable: load it directly for an audit, plan,
execution or live-UAT request. Supply its required inputs or reconstruct them
from repository/runtime evidence; never assume a previous phase ran.
Significant UI work must also follow [design-board](../design-board/SKILL.md).
Report clean areas, resolved/open findings, rollback anchors, PR/head and live
artifact links. Missing access or untested behavior is blocked, never clean.
