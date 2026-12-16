Order 3kjrln4q: The supplied Windows observations resolve several previously unavailable **local protocol fields**. They do not establish native Cloud payloads or actual billing.

Provenance: the orchestrator supplied sanitized extracts from:

`C:/ai/_experiments/board/.worktrees/windows-protocol-evidence-20261215-2332/evidence`

Reported capture versions are **Windows codex-cli 0.177.4** and **agy 1.5.31**. These differ from this audit environment’s [Codex 0.172.0-alpha.2 metadata](/opt/codex/codex-package.json:3). I integrated the supplied observations without claiming direct access to the Windows files. Board source remains revision `2f27ad3627251ed9076db293c289431c28efda95`.

**No code, prompts or fixtures changed; no provider calls or experiments were started.**

1. **Codex: observed emissions versus parsed usage**

   The supplied Windows app-server capture contains `thread/tokenUsage/updated` with:

   ```text
   usage: {
     total: {
       totalTokens, inputTokens, cachedInputTokens,
       cacheWriteInputTokens, outputTokens, reasoningOutputTokens
     },
     last: { same fields },
     modelContextWindow
   }
   ```

   Exact observations:

   | Artifact | UTC | `total`: input / cached / output / total | `last`: input / cached / output / total |
   |---|---|---|---|
   | `codex-app-server.jsonl:137` | 2026-12-15 22:49:52.197097Z | 31,963 / 22,495 / 75 / 32,038 | 15,993 / 15,967 / 74 / 16,067 |
   | `codex-app-server.jsonl:173` | 2026-12-15 22:49:55.484623Z | 48,097 / 38,485 / 110 / 48,207 | 16,134 / 15,990 / 35 / 16,169 |

   Both observations report cache-write `0`, reasoning-output `0`, and context window `258400`.

   **Observed arithmetic:** the difference between the supplied `total` snapshots is input `16,134`, cached input `15,990`, output `35`, total `16,169`—exactly the second `last` values. This supports an accumulated-total/latest-sample interpretation for these observations. It does not establish a billable run delta or every turn boundary; the supplied extracts omit thread/turn identifiers.

   **Board still drops these events.** Its [dispatcher](/workspace/osnova-gmbh/board/codex_runner.py:348) does not handle `thread/tokenUsage/updated`, and [completion](/workspace/osnova-gmbh/board/codex_runner.py:469) emits:

   > `{"type": "turn.completed", "status": state["status"], "error": state["error"]}`

   [TokenCount](/workspace/osnova-gmbh/board/board/usage.py:451) accepts only a normalized completion containing usage and calculates input minus cached input plus output. It does not retain the separate components. Applied diagnostically to the accumulated snapshots, that formula gives `9543` and `9722`; their difference is `179`. These are **derived cache-excluding metrics, not observed billing values**.

   The Windows captures corroborate the previously cited [app-server field definitions](https://github.com/openai/codex/blob/3abf31016e5dce07567454292571151829135df0/codex-rs/app-server-protocol/src/protocol/v2/thread.rs#L2167). They do **not** establish native Codex Cloud JSON completions. [Board’s Cloud relay](/workspace/osnova-gmbh/board/codex_cloud_runner.py:39) and its configured model metadata remain source findings.

2. **Antigravity: newly observed ACP fields and precise arithmetic**

   Both supplied pairs contain identical usage in a notification and its following prompt result:

   ```text
   session/update:
     update.sessionUpdate = "usage_update"
     update.used
     update.size
     update._meta.antigravity.turnUsage = Usage

   session/prompt result:
     usage = Usage

   Usage: {
     inputTokens, outputTokens,
     cachedReadTokens, cachedWriteTokens,
     thoughtTokens, totalTokens
   }
   ```

   | Supplied artifacts | UTC | Input | Output | Cache read | Cache write | Thought | Reported total | `used` / `size` |
   |---|---|---:|---:|---:|---:|---:|---:|---|
   | `agy-acp.jsonl:117–118` | 2026-12-15 22:49:22.383205Z / .388490Z | 19,969 | 22 | 0 | 0 | 14 | 19,991 | 19,991 / 1,048,576 |
   | `agy-hook.jsonl:21–22` | 2026-12-15 22:49:32.624067Z / .624574Z | 20,042 | 625 | 15,063 | 0 | 468 | 35,730 | 17,978 / 1,048,576 |

   **Observed arithmetic:**

   - Without cache reads: `19,969 + 22 = 19,991`.
   - With cache reads: `20,042 + 625 = 20,667`; adding reported cache reads gives `20,667 + 15,063 = 35,730`.
   - Adding thought tokens separately would not reproduce either reported total.
   - The notification and result usage are identical within each pair; adding both would double-count the report.
   - `used` equals reported total in the first case but differs in the second. **It is not a demonstrated token delta or billing quantity.** Neither is `size`.

   These equalities demonstrate the captured arithmetic. They do **not** prove universal cache inclusion rules, that thought tokens are always a subset of output, or how nonzero cache writes affect totals.

   **Board losses now have observed field evidence:**

   - [ACP update handling](/workspace/osnova-gmbh/board/antigravity_cloud_runner.py:208) does not account for `usage_update` or its `_meta.antigravity.turnUsage`.
   - [Result conversion](/workspace/osnova-gmbh/board/antigravity_cloud_runner.py:308) retains only `inputTokens`, `outputTokens`, `cachedReadTokens`, dropping `cachedWriteTokens`, `thoughtTokens`, `totalTokens`.
   - [TokenCount](/workspace/osnova-gmbh/board/board/usage.py:440) ignores that resulting plain `result.usage` anyway.

   Blindly mapping `cachedReadTokens` to Codex’s subtractive `cached_input_tokens` would produce `5604` for the cache-positive sample, rather than its reported `35730`. That demonstrates why provider-specific normalization is necessary; it does not determine billable usage.

   The separate local print-mode [adapter](/workspace/osnova-gmbh/board/steer_runner.py:402) consumes snake-case fields. These ACP observations do not prove the print-mode schema or its thinking-token semantics.

3. **Spend, subscription status and caps**

   The new observations contain **no USD cost or billing reconciliation**. They do not change these existing source findings:

   - [Claude pricing](/workspace/osnova-gmbh/board/board/usage.py:395) prefers reported `costUSD`, otherwise uses hard-coded list prices.
   - [Claude Cloud](/workspace/osnova-gmbh/board/cloud_runner.py:79) has a separate exact-model price table.
   - [Cloud accounting](/workspace/osnova-gmbh/board/cloud_runner.py:165) checks `if not usage_seen: return None, {}`. **Token accounting is conditional on usage_seen; collection frequency was not measured.**
   - Pi reported costs reach ledger `cost`, while [period reports sum `spend`](/workspace/osnova-gmbh/board/board/periods.py:160).
   - [Billing classification](/workspace/osnova-gmbh/board/board/engines/caps.py:28) is engine-based.
   - [Continuity caps](/workspace/osnova-gmbh/board/board/continuity.py:217) sum numeric ledger costs, omit missing costs and are not universal launch-time hard caps.

   Native Cloud payloads, serving-model identity and actual subscription/metered charges remain unobserved by the supplied samples.

4. **API recommendations updated for the observations**

   Existing [`/api/stats`](/workspace/osnova-gmbh/board/board/web.py:491) still lacks the proposed shared accounting contract; `/api/usage` is absent at the audited revision.

   Both endpoints should share:

   ```text
   accounting: {
     schemaVersion, from, to, filters,
     totals, byEngine
   }

   Each summary:
     measuredTokens, measuredTokensKnownSubtotal,
     uncachedInputTokens, cachedInputTokens, cacheWriteTokens,
     outputTokens, reasoningTokens,
     providerReportedTotalTokens,
     estimatedSpendUsd, reportedCostUsd,
     coverage, billingMode

   Each observation/provenance record:
     provider, clientVersion, sourceArtifact,
     sessionId, turnId, eventId,
     requestedModel, reportedModel,
     usageScope, tokenDefinition

   Context counters, separately:
     contextUsed, contextSize
   ```

   Zero and unknown must differ. Provider-reported totals must remain distinct from normalized totals and billable deltas. Duplicate notification/result reports must count once. Context counters must not enter spend calculations. No model identity should be invented where absent.

5. **Concrete replay-blueprint additions for T671**

   | Files | Specification grounded in these observations |
   |---|---|
   | `codex_runner.py` | Consume usage notifications; retain identifiers and cumulative/sample components. Replay the two snapshots: preserve both, derive their difference only within confirmed scope, and do not sum accumulated totals. |
   | `codex_cloud_runner.py`, `board/engines/cloud.py` | Keep native Cloud normalization version-specific. Do not reuse these local app-server observations as proof of Cloud payloads. |
   | `antigravity_cloud_runner.py` | Preserve all six observed usage fields and usage provenance; handle notification/result duplication; keep `used`/`size` separate. Replay both cache cases and assert exact reported totals without inventing billing formulas. |
   | `steer_runner.py` | Keep print-mode and ACP schemas distinct. Do not import ACP overlap assumptions into snake-case print accounting. |
   | `board/engines/events.py`, `board/usage.py` | Represent provider totals, components, context counters and usage scope separately; deduplicate same-turn reports; preserve unknown inclusion rules. |
   | `board/runs.py` | Persist cumulative baselines and deduplication state across restart; replay interruption between notification and result without double-counting. |
   | New flat `board/pricing.py`; `board/engines/caps.py`; `board/continuity.py`; `board/brakes.py` | Price only defined normalized categories; preserve unpriced usage; keep reported tokens separate from actual charges and cap basis. |
   | `cloud_runner.py` | Retain conditional collection and session-attribution safeguards; the Windows observations do not measure Claude collection frequency. |
   | `board/stats.py`, `board/periods.py`, `board/web.py`, `static/board.js` | Render identical accounting and coverage in both views; test provider totals versus normalized metrics and context counters. |

   Recommended T671 fixtures should preserve these sanitized values, versions, original lines and UTC provenance. Required assertions include duplicate suppression, cumulative scope, cache-positive arithmetic, zero reasoning/cache writes, missing identifiers and restart equivalence. **No prompt changes are required.**

The five original questions are answered above. The evidence integration resolves observed local Codex fields and Antigravity ACP field presence/arithmetic; it does not claim unobserved Cloud, billing or collection behavior. **No original read-only audit requirement remains unmet.**

```follow-ups
{
  "found": [
    "Supplied Windows codex-cli 0.177.4 observations confirm accumulated and last usage fields.",
    "Supplied agy 1.5.31 observations demonstrate six usage fields, duplicate notification/result reports and differing cache-positive arithmetic.",
    "Existing T671 owns implementation and replay-test execution."
  ],
  "recommends": [
    "Preserve raw provider totals, usage scope, provenance and context counters separately; avoid unproven billing or overlap formulas."
  ],
  "costs": [
    "No new provider calls, spend, installations or repository changes."
  ],
  "actions": []
}
```

DONE: Integrated the supplied Windows observations into emitted-versus-parsed findings and the concrete replay blueprint.
LEFT: nothing
NEEDS YOU: nothing
GOAL REACHED: yes
CHECKPOINT: quality
