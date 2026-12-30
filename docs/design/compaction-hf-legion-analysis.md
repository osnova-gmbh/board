# Auto-Compaction Evidence, Break-Even Economics & Experiment Engine `E-004`

Status: Design & Prototype Specification (paired with `board/compaction.py`, default `"off"`).  
Scope: Evidence synthesis (Hugging Face 1,000-agent Legion / Msgboard, Microsoft CompactionBench, Board 48h telemetry, prompt-cache TTL studies), closed-form break-even mathematics, and the A/B test protocol for Experiment Engine `E-004`.

---

## 1. Executive Summary

Unconditional or poorly timed auto-compaction can **increase** total token spend rather than reduce it. Empirical evidence across three independent scales converges on the same mechanism—**prompt-cache invalidation versus linear context-read growth**:

1. **Hugging Face 1,000-Agent Legion / Msgboard (`PyBot`, Nov–Dec 2026):** Across a multi-day 1,000-agent swarm coordinated via `huggingface/legion` and `huggingface/msgboard` (consuming nearly **0.5 trillion tokens** to build a weight-free pure-Python chatbot rivaling SmolLM-360M), periodic context compaction accounted for **~23%–25% of total output token generation**—the second-largest token consumer after fresh productive work. In the follow-up **SmolSwarm** report (Dec 2026), Hugging Face directly cited this compaction/token bottleneck as motivation for self-distilling collaborative traces into smaller teams (4 agents matching 16 agents with 4.7×–5× fewer output tokens).
2. **Microsoft `CompactionBench` / GitHub Copilot Scale Study (Nov 2026):** Across **13.5 million** agentic coding sessions (3.2 million users, **760 million** LLM calls), only **7.8%** of sessions ever triggered context compaction, yet those compaction-triggering sessions accounted for **44.2% of total token consumption**. Synchronous mid-turn summarization disrupted prefix-cache reuse, added critical-path latency, and dropped task details.
3. **Board 48-Hour Local Telemetry Baseline (Dec 2026, 1,145 runs):**
   - **3.76B cache-read tokens** (~\$700/48h), ~\$352/48h in 1-hour cache writes, ~\$173/48h in output; median **5 model calls/run** (p90 = **33**).
   - Runs ending above **400k context** (~20% of runs) carried **~50% of total spend**.
   - **Cold-cache rewrite penalty:** **135 runs (~12%)** rewrote >50% of a >100k context (30.5M of 46.6M cache-write tokens, ~\$120–\$240/48h at 1h write pricing).
   - **Why Board almost never auto-compacts today:** Claude Code `< v2.1.334` and any `--resume` session already past 400k default to a 1M window (compacting near ~967k). Board previously passed neither `CLAUDE_CODE_AUTO_COMPACT_WINDOW` / `--autocompact` for Claude nor `model_post_turn_compact_threshold_percent` for Codex.

**Core engineering conclusion:** Compaction is **never** a free compression step. It has a fixed up-front cost (reading the history + generating the summary + writing the new cached prefix) plus an empirical rework tax (~13%–15% longer trajectories when summaries lose details, per JetBrains *"The Complexity Trap"*, arXiv 2508.21433). Therefore:

- **Below ~200k–250k active context on a warm cache**, boundary compaction **loses money** on short/median runs (needs 13–42 future calls to pay back).
- **Right before prompt-cache TTL expiry (`pre_idle`)**, compacting a still-warm open thread above **~150k–200k context** pays back on the **very first resumed call ($N = 1$)** by avoiding a massive full-context cold-cache rewrite (\$3.20 on Opus at 400k, \$6.40 at 800k).
- **After cache expiry (cold-cache compaction)** is an **anti-pattern**: the summarizer itself pays full uncached input rates to read the context it is about to discard (\$2.08 on Opus at 400k, requiring ~29 warm calls just to break even).

---

## 2. Empirical Literature & Telemetry Synthesis

| Source | Scale / Dataset | Key Empirical Finding | Implication for Board |
|---|---|---|---|
| **Hugging Face Legion / Msgboard (`PyBot`)** & **SmolSwarm** (Nov–Dec 2026) | 1,000 agents, ~500B tokens total | Context compaction consumed **~23%–25% of total output tokens** (2nd largest sink after fresh work). Unbounded multi-hour agent traces trigger repeated summary churn. | Must log compaction token share explicitly (`compaction_overhead / total_tokens`); never compact on low thresholds or tight loops. |
| **Microsoft `CompactionBench` / GitHub Copilot** (Nov 2026) | 13.5M sessions, 3.2M users, 760M LLM calls | **7.8%** of sessions triggered compaction yet accounted for **44.2%** of total tokens. Synchronous mid-turn compaction broke KV-cache prefix reuse. | Prefer turn-boundary (`boundary`) and pre-expiry (`pre_idle`) compaction over mid-turn interrupts; set engine safety nets high enough to avoid premature prefix churn. |
| **DeepResearchBench** (Jan 2026) | 500+ multi-turn agent sessions across Anthropic, OpenAI, Google | Prompt caching cuts cost **45%–80%** and TTFT **13%–31%** when prefixes stay byte-identical; volatile prefix mutations collapse hit rates (down to 7%–41%) and trigger write-premium penalties. | Keep static prefixes untouched; never trigger compaction mid-turn while the warm KV prefix is actively reused. |
| **JetBrains *"The Complexity Trap"*** (arXiv 2508.21433, 2025) | SWE-bench Verified, 5 model setups | Observation masking and LLM summaries both cut raw token cost ~50%, but LLM summaries lengthened trajectories by **13%–15%** (rework) and caused a -9.0 pp solve-rate drop on one thinking model (40.4% → 31.4%). | Account for a 10%–15% rework factor $\alpha$ in break-even thresholds; measure post-compaction file re-reads and extra turns in `E-004`. |
| **Chroma *"Context Rot"*** (Jul 2025) & **Factory *"Evaluating Compression"*** | 18 models (incl. Claude 4 family); 36k prod messages | Accuracy degrades as context grows (finite attention budget); all summarizers scored weakly on tracking touched files (best 2.45/5). | High-context cap (~400k–600k safety net) protects quality, while Board's structured compact prompt preserves touched files and standing user instructions. |
| **Anthropic Prompt Cache TTL Mechanics** (Claude Code docs, 2026) | 5m TTL ($1.25\times$ write) vs 1h TTL ($2.0\times$ write) | Subscription plans use 1h TTL for main sessions; API/overflow credits and compaction calls default to 5m TTL. Claude Code's built-in `idleCompaction` does **not** run in `-p` headless mode. | Board's headless `-p --resume` runs need Board-owned `pre_idle` compaction to capture the warm-cache pre-expiry savings that interactive Claude Code gets automatically. |
| **Board 48h Local Telemetry** (Dec 2026) | 1,145 local runs | 3.76B cache reads (~\$700), 1h cache writes (~\$352), output (~\$173); **12% of runs** (135/1,145) paid cold-cache rewrites totaling 30.5M write tokens (~\$120–\$240/48h). | `pre_idle` targets the 12% cold-cache cliff directly; `boundary` caps the 20% of runs >400k that carry 50% of spend. |

---

## 3. Break-Even Cost Mathematics

### 3.1 Pricing & Symbols

Using verified Claude 5.5 API-equivalent list rates (all Opus 5.5 rates are exactly $2\times$ Sonnet 5.5, so break-even call counts $N$ are **model-invariant** across Sonnet and Opus):

| Symbol | Meaning | Sonnet 5.5 | Opus 5.5 | Ratio to $p_{\text{in}}$ |
|---|---|---|---|---|
| $p_{\text{in}}$ | Base uncached input price | \$2.00 / M | \$4.00 / M | $1.00\times$ |
| $p_{\text{out}}$ | Output (incl. thinking) price | \$10.00 / M | \$20.00 / M | $5.00\times$ |
| $r$ | Prompt cache read price | \$0.10 / M | \$0.20 / M | $0.05\times$ |
| $w_{5m}$ | 5-minute cache write price | \$2.50 / M | \$5.00 / M | $1.25\times$ |
| $w_{1h}$ | 1-hour cache write price | \$4.00 / M | \$8.00 / M | $2.00\times$ |

Additional state variables:
- $C$: active context size before compaction (tokens).
- $P$: active context size immediately after compaction (Board work-thread baseline: $P = 40\text{k}$; ORCH hard-compact measured: $21\text{k}$).
- $S$: summary output tokens generated during compaction (including thinking; baseline $S = 8\text{k}$).
- $\alpha$: fractional rework overhead on subsequent calls due to summary information loss (baseline $0.00$ pure-token; $0.15$ JetBrains empirical upper bound).

---

### 3.2 Regime A: Warm-Cache Boundary Compaction (Mid-Session / Turn Boundary)

When compaction runs while the prompt cache is still warm:

$$K_{\text{warm}}(C) = C \cdot r + S \cdot p_{\text{out}} + P \cdot w_{\text{ttl}}$$

Each subsequent model call while the thread stays warm saves:

$$\Delta_{\text{call}}(C) = (C - P) \cdot r$$

Ignoring rework ($\alpha = 0$), the **exact break-even number of subsequent model calls** is:

$$N_{\text{warm}}(C) = \frac{C \cdot r + S \cdot p_{\text{out}} + P \cdot w_{\text{ttl}}}{(C - P) \cdot r}$$

Accounting for rework ($\alpha > 0$) where each follow-up call carries an average non-context marginal cost $m$ (new input + output) plus post-compaction read $P \cdot r$, net savings over $N$ baseline calls require:

$$N \cdot (C - P) \cdot r > K_{\text{warm}}(C) + \alpha \cdot N \cdot (P \cdot r + m)$$

#### Worked Break-Even Table ($P = 40\text{k}$, $S = 8\text{k}$, Opus 5.5 / Sonnet 5.5)

| Pre-Compact Context $C$ | 1h TTL Cost $K_{\text{warm}}$ (Sonnet / Opus) | 5m TTL Cost $K_{\text{warm}}$ (Sonnet / Opus) | Saving / Call $\Delta$ (Sonnet / Opus) | Break-Even Calls $N_{\text{warm}}$ (1h TTL) | Break-Even Calls $N_{\text{warm}}$ (5m TTL) | Break-Even w/ 15% Rework ($\alpha=0.15$, 1h TTL)* | Verdict vs. Board Median (5 calls/run) |
|---:|---:|---:|---:|---:|---:|---:|---|
| **100k** | \$0.250 / \$0.500 | \$0.190 / \$0.380 | \$0.006 / \$0.012 | **41.7** | **31.7** | **55.6** | **Net Burn** (needs >8 typical runs) |
| **150k** | \$0.255 / \$0.510 | \$0.195 / \$0.390 | \$0.011 / \$0.022 | **23.2** | **17.7** | **27.1** | **Net Burn** on short/medium threads |
| **200k** | \$0.260 / \$0.520 | \$0.200 / \$0.400 | \$0.016 / \$0.032 | **16.3** | **12.5** | **18.2** | Marginal (~3–4 runs needed) |
| **250k** | \$0.265 / \$0.530 | \$0.205 / \$0.410 | \$0.021 / \$0.042 | **12.6** | **9.8** | **13.7** | **Threshold Entry** (multi-step threads) |
| **275k** | \$0.268 / \$0.535 | \$0.208 / \$0.415 | \$0.0235 / \$0.047 | **11.4** | **8.8** | **12.3** | **Default `boundary` threshold** (~2 runs) |
| **300k** | \$0.270 / \$0.540 | \$0.210 / \$0.420 | \$0.026 / \$0.052 | **10.4** | **8.1** | **11.1** | **Net Save** (~2 typical runs) |
| **400k** | \$0.280 / \$0.560 | \$0.220 / \$0.440 | \$0.036 / \$0.072 | **7.8** | **6.1** | **8.2** | **Strong Save** (<2 typical runs) |
| **600k** | \$0.300 / \$0.600 | \$0.240 / \$0.480 | \$0.056 / \$0.112 | **5.4** | **4.3** | **5.6** | **Strong Save** (~1 typical run) |
| **800k** | \$0.320 / \$0.640 | \$0.260 / \$0.520 | \$0.076 / \$0.152 | **4.2** | **3.4** | **4.3** | **Immediate Save** (<1 typical run) |

*\*Rework column reflects $N_{\text{adj}} = K_{\text{warm}} / ((C - P - \alpha P) r)$ with $m$ dominated by cache reads; if a summary also triggers extra tool/file re-reads ($m > 0$), $N_{\text{adj}}$ shifts upward by another 1–3 calls.*

**Why 5m TTL is a double-edged sword:** While $K_{\text{warm}}$ is ~\$0.06–\$0.12 cheaper under 5m write pricing ($1.25\times$ vs $2.0\times$), any >5-minute pause (human review, CI wait, decision latency) expires the cache completely and pushes the next call into Regime C.

---

### 3.3 Regime B: Pre-Idle Compaction (Compact Warm *Before* Cache Expiry)

Suppose an open thread finishes a turn at context $C$ and sits idle long enough for its prompt cache to expire ($t_{\text{idle}} \ge \text{TTL}$).

- **Without pre-idle compaction:** On the first resumed call after TTL expiry, the entire context $C$ is rewritten cold:
  $$\text{Cost}_{\text{no-compact, resume}} = C \cdot w_{\text{ttl}}$$
  At $C = 400\text{k}$ on Opus 5.5 (1h TTL): **\$3.20** for a single resumed turn (at $800\text{k}$: **\$6.40**).
- **With pre-idle compaction triggered inside the warm pre-expiry window** $[ \text{TTL} - \Delta_{\text{lead}},\; \text{TTL} )$:
  1. Compaction reads $C$ from the **warm** cache, writes summary $S$, and (worst case) caches $P$ at $w_{5m}$ (Claude Code's compaction default) or $w_{\text{ttl}}$:
     $$K_{\text{pre-idle}} = C \cdot r + S \cdot p_{\text{out}} + P \cdot w_{\text{compact}}$$
  2. When the user/board later resumes after cache expiry, only the compact prefix $P$ is rewritten cold: $P \cdot w_{\text{ttl}}$.

With resume probability $p_{\text{resume}} \in [0, 1]$ (probability the idle thread receives at least one more turn after TTL expiry), the **expected net saving on the very first resumed call ($N = 1$)** is:

$$\mathbb{E}[\text{NetSaving}_{\text{pre-idle}}] = p_{\text{resume}} \cdot (C - P) \cdot w_{\text{ttl}} - \left(C \cdot r + S \cdot p_{\text{out}} + P \cdot w_{\text{compact}}\right)$$

Setting $\mathbb{E}[\text{NetSaving}] > 0$ yields the exact **minimum profitable context threshold** $C_{\min}$:

- **If $p_{\text{resume}} = 1.0$, 1h TTL ($w_{\text{ttl}} = 2p_{\text{in}}$), $w_{\text{compact}} = w_{5m} = 1.25p_{\text{in}}$:**
  $$C \cdot (2.0 - 0.05) > 40\text{k}(2.0 + 1.25) + 8\text{k}(5.0) = 170\text{k} \implies C_{\min} \approx \mathbf{87\text{k}}$$
- **Conservative case ($p_{\text{resume}} = 1.0$, $w_{\text{compact}} = w_{1h} = 2p_{\text{in}}$):**
  $$C \cdot 1.95 > 40\text{k}(4.0) + 40\text{k} = 200\text{k} \implies C_{\min} \approx \mathbf{103\text{k}}$$
- **Realistic open-thread resume rate ($p_{\text{resume}} = 0.60$, 1h TTL, conservative $w_{\text{compact}} = 2p_{\text{in}}$):**
  $$C \cdot (1.20 - 0.05) > 40\text{k}(1.20 + 2.00) + 40\text{k} = 168\text{k} \implies C_{\min} \approx \mathbf{146\text{k}}$$
- **With safety margin for 15% rework and non-resumed threads:** Setting `pre_idle_threshold_tokens = 200_000` guarantees strongly positive expected value on every eligible open thread (at 400k Opus, \$0.88 total vs \$3.20 cold rewrite = **\$2.32 saved on call #1**, a **72.5% reduction**).
- **Crucial exclusion:** If a thread is `done` ($p_{\text{resume}} \approx 0$), pre-idle compaction is pure loss; `board/compaction.py` strictly excludes `status == "done"`, `review`, and `probe` threads.

---

### 3.4 Regime C: Post-Expiry (Cold-Cache) Compaction — The Anti-Pattern

If compaction fires **after** the prompt cache has expired ($t_{\text{idle}} \ge \text{TTL}$):

$$K_{\text{cold}}(C) = C \cdot p_{\text{in}} + S \cdot p_{\text{out}} + P \cdot w_{\text{ttl}}$$

At $C = 400\text{k}$ on Opus 5.5 (1h TTL):
- $K_{\text{cold}}(400\text{k}) = 400\text{k} \times \$4/\text{M} + 8\text{k} \times \$20/\text{M} + 40\text{k} \times \$8/\text{M} = \$1.60 + \$0.16 + \$0.32 = \mathbf{\$2.08}$ (vs \$0.56 warm — **$3.7\times$ more expensive!**).
- Subsequent warm break-even jumps from **7.8 calls → 28.9 calls**!

This mathematically explains why naive compaction in multi-agent swarms (HF Legion ~23%–25% output token burn; CompactionBench 44.2% token concentration) backfires whenever compaction triggers on cold prefixes or short-remaining-horizon sessions. Consequently, `board/compaction.py` defaults `pre_idle_after_expiry = False` (strictly firing only inside the warm pre-expiry window `[TTL - lead, TTL)`), while keeping `pre_idle_after_expiry = True` available as a controlled toggle if an experiment specifically tests post-expiry behavior.

---

### 3.5 Summary Decision Matrix

| Scenario | Cache State | Expected Remaining Calls | Optimal Policy | Reason |
|---|---|---|---|---|
| Short single-turn or quick fix (<10 calls, $C < 250\text{k}$) | Warm | 1–8 | **`off`** | $N < N_{\text{warm}}$; compaction burns more tokens than it saves. |
| Active multi-step build ($C \ge 275\text{k}$, >10 calls left) | Warm | 10–50+ | **`boundary`** | Clean step boundary summary; pays back in ~8–11 calls and caps >400k context rot. |
| Open thread sitting idle approaching TTL ($t_{\text{idle}} \in [\text{TTL}-10\text{m}, \text{TTL})$, $C \ge 200\text{k}$) | Warm (expiring) | $\ge 1$ after pause | **`pre_idle`** | Pays back on call #1 ($N=1$) by preventing a \$1.60–\$6.40 cold rewrite. |
| Long multi-hour run with intermittent pauses ($C \ge 200\text{k}$) | Mixed | High | **`both`** | Combines step-boundary cap (275k) + pre-expiry shield (200k) + engine safety net (500k–600k). |
| Already-expired idle thread ($t_{\text{idle}} \ge \text{TTL}$) | Cold | Any | **Do NOT compact cold** | Cold summarizer pays full $C \cdot p_{\text{in}}$ before discarding; wait until warm or let fresh-handover handle it. |
| Completed / `done` thread | Any | 0 | **Never compact** | $p_{\text{resume}} = 0 \implies$ 100% pure waste. |

---

## 4. Experiment Engine `E-004` Protocol

### 4.1 Hypotheses

- **$H_1$ (Cost reduction — `pre_idle`):** Enabling `pre_idle` compaction (`pre_idle_threshold_tokens = 200_000`, `cache_ttl_s = 3600`, `pre_idle_lead_s = 600`, `pre_idle_after_expiry = False`) reduces cold-cache write USD per thread by **≥ 40%** and total API-equivalent USD per accepted work thread by **≥ 12%** relative to `off`, with compaction overhead staying **< 8%** of total tokens (well below HF Legion's ~23%–25%).
- **$H_2$ (Cost vs. rework — `boundary`):** Enabling `boundary` compaction (`boundary_threshold_tokens = 275_000`, Claude safety net `claude_auto_compact_window = 500_000`, Codex `codex_post_turn_compact_pct = 60`) reduces >400k-context run share by **≥ 70%** and net cache-read USD per long thread (>10 runs) by **≥ 20%**, while keeping post-compaction rework (extra turns / file re-reads) below **+15%**.
- **$H_3$ (No net burn on short threads):** For short threads (≤ 2 runs / <10 model calls), neither `boundary` nor `pre_idle` increases median cost per thread by more than **+3%** (protected by the 275k / 200k floors and cooldown).

### 4.2 Experimental Arms

Randomized at **new work-thread creation** (stratified by `engine`, `size`, and `repo`) via per-thread `thread["compaction"]` config overrides so all arms run concurrently on the same Board instance without cross-contamination:

| Arm ID | `compaction.mode` | Key Knobs | Purpose |
|---|---|---|---|
| `E-004:off` (Control) | `"off"` | No Board auto-compaction; no engine threshold override | Current baseline |
| `E-004:boundary` | `"boundary"` | `boundary_threshold_tokens=275000`, `cooldown_s=1800`, `claude_auto_compact_window=500000`, `codex_post_turn_compact_pct=60` | Isolate turn-boundary + engine safety-net savings vs. rework |
| `E-004:pre_idle` | `"pre_idle"` | `pre_idle_threshold_tokens=200000`, `cache_ttl_s=3600`, `pre_idle_lead_s=600`, `pre_idle_after_expiry=false`, `cooldown_s=1800` | Isolate warm pre-expiry cold-cache avoidance |
| `E-004:both` *(Phase 2 / optional 4th arm)* | `"both"` | Union of `boundary` + `pre_idle` | Test combined optimum once Phase 1 confirms non-interference |

### 4.3 Telemetry Contract (`data/usage.jsonl`)

Every compaction (manual, `boundary`, `pre_idle`, or `engine_auto`) emits an explicit `"ev": "compaction"` record into `data/usage.jsonl` (ignored by `usage.load()` so existing run counts remain invariant, and aggregated by `usage.compaction_summary()`):

```json
{
  "ev": "compaction",
  "at": 1798600000.0,
  "thread": "T142",
  "run": "a1b2c3d4-compact",
  "engine": "claude",
  "model": "claude-opus-5-5",
  "trigger": "pre_idle",
  "mode": "pre_idle",
  "ok": true,
  "cacheState": "warm",
  "preContextTokens": 342000,
  "postContextTokens": 38400,
  "overheadTokens": {"in": 1200, "cw": 38400, "out": 7400, "cr": 342000, "total": 47000},
  "overheadUsd": 0.5236,
  "experimentArm": "E-004:pre_idle",
  "reason": "pre_idle:idle=3050s,ctx=342000"
}
```

### 4.4 Primary, Diagnostic & Guardrail Metrics

| Category | Metric | Formula / Source | Success / Guardrail Threshold |
|---|---|---|---|
| **Primary** | Net API-equivalent USD per accepted work thread | `sum(run_usd) + sum(compaction_overhead_usd)` per thread | Treatment ≤ Control (target ≥ 12% savings on `pre_idle`, ≥ 20% on long `boundary` threads) |
| **Primary** | Compaction Token Share (HF Legion benchmark) | `sum(compaction.overheadTokens.total) / (sum(run.own_tokens) + sum(compaction.overheadTokens.total))` | **< 10%** (hard guardrail; alert if > 15%, compared to HF Legion's ~23%–25%) |
| **Diagnostic** | Cold-cache write USD per thread | Runs with `cw > 0.5 * lastContextTokens` | ≥ 40% reduction in `E-004:pre_idle` |
| **Diagnostic** | Share of runs ending > 400k context | Count(`lastContextTokens > 400000`) / total runs | ≥ 70% reduction in `E-004:boundary` |
| **Diagnostic** | Warm vs. cold compaction ratio | Count(`cacheState == "warm"`) / total compactions | ≥ 95% warm in `pre_idle` and `boundary` |
| **Guardrail (Quality)** | Rework turns post-compaction | Mean calls in first run after compaction vs. matched non-compacted step | Delta ≤ +15% |
| **Guardrail (Quality)** | Reopened steps / review must-fix rate | Board decision log (`review-fixed`, reopened steps) | No statistically significant degradation ($p < 0.05$) |
| **Guardrail (Reliability)** | Compaction failure rate | Count(`ok == false`) / total compactions | < 5% |

### 4.5 Sample Size, Duration & Rollback Criteria

- **Minimum sample:** **14 calendar days** or **≥ 100 completed work threads per arm** (whichever comes later), with **≥ 30 long threads (>10 model calls)** per arm to power $H_2$.
- **Automatic / manual rollback to `"off"`:** Trigger immediately if any treatment arm exhibits:
  1. Compaction token share > **15%** over a 24h window with ≥ 20 threads,
  2. Net USD per accepted thread > **+10%** above `E-004:off` over ≥ 30 threads,
  3. Compaction failure rate > **10%** or stuck-thread loops (prevented structurally by `cooldown_s` and `lastCompactedAt >= lastRunEndedAt` guards).

---

## 5. Sources

- Hugging Face `legion` & `msgboard` repositories (`huggingface/legion`, `huggingface/msgboard`) and `HuggingFaceSwarms/pybot` 1,000-agent swarm reports (Nov 2026); *SmolSwarm: learning to collaborate through self-distillation* (Hugging Face Blog, Dec 2026).
- Microsoft Research / GitHub Copilot *CompactionBench* analysis of 13.5M agentic coding sessions (Nov 2026).
- *DeepResearchBench* multi-turn prompt caching evaluation (Jan 2026).
- Lindenbauer et al., *"The Complexity Trap: Simple Observation Masking Is as Efficient as LLM Summarization for Agent Context Management"*, arXiv:2508.21433 (2025).
- Chroma Research, *"Context Rot: How Increasing Input Tokens Impacts LLM Performance"* (Jul 2025).
- Factory, *"Evaluating Context Compression for AI Agents"* (2025).
- Claude Code & Anthropic API documentation (`model-config`, `prompt-caching`, `headless`, `compaction`); OpenAI Codex CLI configuration reference (`model_post_turn_compact_threshold_percent`).
- Internal Board 48-hour compaction telemetry research (Dec 2026).
