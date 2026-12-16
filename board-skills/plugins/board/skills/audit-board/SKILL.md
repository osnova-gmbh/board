---
name: audit-board
description: Audit Board settings, backend, state, runners, test authenticity and live UI for evidence-backed bugs or drift, independently or as recovery phase one. Use when asked to audit Board or gather an evidence ledger without implementing fixes.
---

# Evidence-based audit

Run independently or from [recover-board](../recover-board/SKILL.md). Start with
`server.py`, `AGENTS.md`, settings examples, relevant `board/` modules and tests.
Record revision, branch, runtime URL, environment and audit scope. Use temporary
`BOARD_DATA` for experiments and redact secrets. Keep review engines read-only.

Inspect all four areas:

- Settings: compare effective values, defaults, persistence and documented behavior;
  exercise HTTP reads/writes on isolated state and verify reload behavior.
- Backend/state/runners: trace real requests through persistence, dispatch,
  subprocess/network boundaries and cloud runners. Check lock release before I/O,
  restart recovery, failures, duplicate dispatch and queue transitions.
- Test authenticity: run relevant tests; identify what uses fixtures, mocks,
  stubs or real services. Map each behavioral claim to observable HTTP, disk,
  browser or real function evidence. Mock-only coverage cannot prove a live flow.
- Live UI/UX: use a real running Board and Playwright at 1440px and 390px;
  exercise actual navigation, thread actions and settings. Open and visually
  inspect the captured screenshots directly with your own vision (never rely on
  DOM checks or text summaries alone), checking errors, spacing, bottom-anchoring,
  and accessibility/focus behavior against the intended warm light UI.

Maintain a ledger with ID, area, expected/observed behavior, reproducible steps,
revision, evidence paths, impact/severity and test authenticity. Distinguish bugs
from hypotheses and access limitations. Report **clean** explicitly for every
area with no observed bugs/drift; do not invent cleanup tasks or busywork.
An untested area is **blocked/unverified**, not clean. Preserve logs and captures.

Hand the ledger to [plan-board-recovery](../plan-board-recovery/SKILL.md), or
return it directly when only an audit was requested. Do not implement fixes as
part of a standalone audit.
