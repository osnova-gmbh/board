# Experiment engine addendum

These requirements extend `board-docs/experiment-engine.md` for comparative runs. **Never merge unvalidated experiments to main.**

## Isolation comes first

Create a disposable branch and worktree per experiment, arm, task and repetition from the recorded base SHA. Give each a fresh session, private state, logs and outputs. Exclude live board data, production credentials, cross-arm caches, automatic merges and ordinary ORCH re-dispatch. Archive evidence outside the worktree before cleanup. Promotion requires a reproducible result, passing regression checks and a separately reviewed PR.

For example, #371 (`4f4d347`, `board/reader.py`) ran a background reader beside the deciding rules and logged both to `data/readings.jsonl`. Keep that code in the experiment worktree even in shadow mode. Leave decisions with the rules. Count timeouts, missing providers and rule fallbacks separately from actual model readings.

## Turn 1 is a hard stop

The [December audit](../experiments/dec11-experiments-audit.md) records 20 tasks completed or attempted despite `Unknown skill` in all 10 skills runs. The plugin arrived after session startup. Manual file reads did not establish native loading. T171 retracted the tie.

1. Before launch, freeze a manifest with hypothesis, single variable, task pairs, base and dependency hashes, tool versions, prompts, effort, seeds, repetition count, budgets, rubric and decision threshold. Install prerequisites before opening sessions.
2. Start one probe per arm before scheduling the batch. Repeat the gate on turn 1 of **every** session before task work. Capture tool receipts for actual model, worktree SHA, configuration and arm-specific checks below. Disable automatic model failover.
3. On any mismatch, timeout or missing proof, atomically mark the whole experiment invalid, block dispatch, cancel queued and active siblings and retain evidence. No scoring, winner or automatic resume. Fix setup and start a new ID. Test by injecting `Unknown skill` in the first probe and asserting zero task starts.

| Comparison | Required evidence and fixed inputs |
| --- | --- |
| Sonnet vs Opus | Verify exact served model IDs. Use matching effort, tools, skill set and task budgets. |
| Skills vs no skills | Require successful native Skill invocation at the pinned version in treatment and verified absence in control. Forbid manual substitutes in both. |
| Invoice 2 with vs without `cogit.core` | Verify a traced core call versus an independent path with core unavailable. Use the same frozen business rules, invoice golden set and output schema. |

Randomize order within pairs. Run identical acceptance tests and blind reviewers to arm labels. Report paired pass-rate differences, rubric scores, wall time, tokens, cost and failures with sample counts and uncertainty. For Invoice 2 include field accuracy and totals reconciliation. Publish the manifest, receipts, diffs and raw scores. Declare inconclusive if the predefined threshold is unmet.
