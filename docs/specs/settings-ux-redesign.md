# Settings people can predict

## What to preserve

#348 (`c0c393c`) introduced `board/runsettings.py` and `/api/run-settings`. Keep the typed description of value, default, allowed range, lock reason and effective time. #409 (`1faa37a`) connected work and orchestrator effort to runs and extended review settings across engines. Verify effective launch arguments for every exposed option.

| User decision | Backend contract |
| --- | --- |
| How hard should agents think? | Keep `effort.work`, `effort.orch`, `effort.decider` and `effort.summary`. Show thread overrides and engine-specific mappings. |
| Who reviews changes? | Pair model and effort under `review_tiers.<engine>.deep` for Claude, Codex and Pi. Show inherited models and the Codex/Pi maximum mapping to `xhigh`. Keep periodic ORCH rounds and interval separate from independent review. |
| What can I spend? | Show measured input, output and cached tokens alongside cost estimates. Keep `continuity.cost_caps_usd.pi.per_thread` and `.per_day` with USD units. A token warning threshold would be new. Label warnings separately from enforced caps and mark missing usage unknown. |
| How much runs here? | Use the [recovery default](../recovery-plan-20261214.md) of 16 for `local_runs_max`. Require a positive integer. Excess local work queues. Explain that ORCH and cloud runs are excluded. |

## Replace the wall of controls

In #409, `rsHtml` rendered every group at once. Five fallback orders repeated add, remove and move buttons even with switching off. Radio choices, reset actions and repeated value/default/timing text competed for attention. Model and effort for one review lived in separate groups.

Open on a short summary of **Runs**, **Reviews** and **Usage & limits**. Show the active engine, next review configuration and remaining budget. Open one section at a time. Show fallback ordering only when enabled, with per-role overrides under Advanced. Keep permissions in “Who decides”. Hide unsupported experiments.

Edit one setting at a time with a labelled control, plain-language consequence, effective time, Save, Cancel and Reset to default. Validate on the server, preserve unrelated keys and refuse to overwrite unreadable settings. On error retain input and focus. On success refresh the effective value.

**Acceptance.** On phone and keyboard, change only Codex review effort, predict when it applies and verify the next review. Reset it without changing work effort. Reject a zero local cap and show why the seventeenth local job waits.
