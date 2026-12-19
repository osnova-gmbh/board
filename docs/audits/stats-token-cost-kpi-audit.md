# Audit: Board Stats Token/Cost Accounting, Missing Claude Rows, Helper Attribution, and Owner KPIs

**Revision audited:** `fc051fd` (`main`; follow-up verification update to initial `2f4a97e` audit merged in PR #938)
**Date:** 2026-12-17
**Audit scope:** Read-only code audit, upstream CLI contract verification, and isolated empirical module reproduction of `board/stats.py`, `board/usage.py`, `board/tokenstats.py`, `board/scorecard.py`, `board/measurements.py`, `board/periods.py`, `board/statscache.py`, `board/runs.py`, `board/intake.py`, `board/reviews.py`, `codex_runner.py`, `codex_cloud_runner.py`, `steer_runner.py`, `cloud_runner.py`, `antigravity_cloud_runner.py`, `board/engines/{codex,claude,pi,antigravity,events}.py`, `board/web.py`, and `static/board.js`.
**Deliverable boundary:** This audit thread delivers **documentation and concrete fix specifications only**. No production code or prompts were modified; all proposed code changes belong to the follow-up redesign thread.
**Environment boundary (honesty check):** Conducted in a remote Linux cloud VM without access to the user's private Windows `BOARD_DATA` (`usage.jsonl`, `decisions.jsonl`, `data/logs/*.jsonl`, `state.json`). Verified directly in the VM that no `data/` directory, no `/home/antigravity/upload/`, no `BOARD_*` environment variables, and no `agy`/`codex`/`claude`/`pi` binaries are present. Every bug claim below is proven from inspected repository code, executed against real `board/` modules on isolated temporary `BOARD_DATA`, and cross-checked against official upstream CLI documentation and real captured traces. Specifically:
- **Resolved:** Antigravity `stream-json` `result.usage` cache semantics (`input_tokens` **excludes** `cache_read_tokens`, confirming `steer_runner.py:435` cache math) AND a newly confirmed `AgyAdapter` cumulative-session overcounting bug (`A1-5b`) proven from official Antigravity CLI docs and real traces.
- **Remaining PC-only evidence limitation:** Sampling the user's private historical Windows `BOARD_DATA/usage.jsonl` to measure the exact live percentage split between Codex `turn.completed` cumulative-total inflation (`A1-1`) vs `codex_runner.py` subagent oscillation spikes (`A1-2`) cannot be executed from this cloud VM; a ready-to-run read-only PC sampler command is provided in Section 1.3.

---

## Executive Summary & Evidence Ledger

| ID | Area | Severity | Proven Root Cause | Status / Test Authenticity |
|---|---|---|---|---|
| **A1-1** | Codex `exec` / `exec --cloud` token accounting (`board/usage.py:680-685, 709-716`) | **Critical** | `codex exec resume --json` and `codex exec --cloud --json` emit **cumulative session lifetime totals** in `turn.completed.usage` (`ThreadTokenUsage.total`, upstream `openai/codex#49574` & `#16213`), but `TokenCount.see()` stamps `cum=False` and writes the raw cumulative total into `use[""]`. Every aggregation (`tokenstats.window`, `usage._build_summary`, `stats.gather`) sums all $N$ runs without differencing → **quadratic $\frac{N(N+1)}{2}$ blowup** (reproduced: 40-turn thread = **20.5×** overcount; 100–200 turns across active threads turns ~0.5B real tokens into **26B–27B**). | **Proven bug** (real `TokenCount` + `tokenstats.window` + `usage._build_summary` replay). Existing `tests/test_token_counts.py:81-85` only tests a single fresh turn. |
| **A1-2** | Codex `app-server` subagent token oscillation (`codex_runner.py:450-465`) | **Critical** | `thread/tokenUsage/updated` handler never filters by `p.get("threadId") == state["thread"]`. When Codex spawns native subagents on the same app-server pipe (`t3code#5793`), child updates with smaller `total` trigger `now < prev` and overwrite `state["usage_total"] = child_total`. The next parent update computes `step = parent_total - child_total`, **re-emitting the parent's entire cumulative history on every interleaved step** (reproduced: 11 calls → **45.5×** primary blowup, **34.2×** cached blowup). | **Proven bug** (exact handler reproduction). Existing `tests/test_token_counts.py:338-376` (`FAKE_SERVER`) tests only one single-thread turn with no subagents. |
| **A1-3** | Codex `app-server` resumed first-frame double count (`codex_runner.py:456-461`) | **High** | On `thread/resume`, if the server replays the prior turn's last `thread/tokenUsage/updated` before new model calls, `prev is None` falls back to `step = last`, re-counting the previous run's last model call. | **Proven code gap** (`codex_runner.py:457-458`). |
| **A1-4** | Antigravity Cloud tokens 100% dropped (`antigravity_cloud_runner.py:314-317`, `board/usage.py:648-698, 753`) | **Critical** | `antigravity_cloud_runner.py` emits `{"type": "result", "usage": {"input_tokens", "output_tokens", "cache_read_input_tokens"}}`. `TokenCount.see()` only reads `modelUsage` or `board_usage` on `type == "result"` and ignores `usage`; `log_tokens()` line filter doesn't even match `"usage"`. Result: **`TokenCount.fields()` returns `{}` — 0 tokens recorded for every Antigravity Cloud run**, and ACP `thoughtTokens` is also dropped by the runner. Directly explains why Antigravity stays `<1B` while Codex hits `26B–27B`. | **Proven bug** (real `TokenCount` replay returns `{}`). Zero tests cover Antigravity Cloud usage ingestion. |
| **A1-5** | Antigravity local helper usage dropped (`board/engines/antigravity.py:142`) & `AgyAdapter` cumulative-session bug (`steer_runner.py:434-437`, `board/engines/antigravity.py:53-54`) | **High** | (a) `Antigravity.ask()` calls `usage.record_call()` and discards `call_id`, never parsing `result.usage` or calling `record_call_use()` (0% of Antigravity decider/summary tokens recorded). (b) **Cache math verified correct:** real `agy` `stream-json` traces confirm `input_tokens` **excludes** `cache_read_tokens`, so `steer_runner.py:435` + `usage.py:683` cleanly recovers exact `in = input_tokens`, `cr = cache_read_tokens`. (c) **Newly confirmed cumulative-session bug (`A1-5b`):** official `agy` headless docs state `result.usage` tracks the **entire cumulative session**, not just the active turn; `AgyAdapter` emits raw cumulative `result.usage` as `turn.completed` on every steered/resumed (`--conversation`) turn and `usage.py:712` stamps `cum=False` → $\frac{N(N+1)}{2}$ overcount (reproduced: 10-turn run = **5.5×** overcount). | (a) **Proven bug**. (b) **Verified correct** (real `agy` traces + `TokenCount` replay). (c) **Proven bug** (official `agy` docs + `TokenCount`/`tokenstats.window` replay). |
| **A2-1** | Claude rows dropped from Stats token table when `@internal` field is absent (`board/usage.py:650-665, 710-715`, `board/tokenstats.py:98-101`, `board/runs.py:1125`) | **Critical** | `TokenCount.see()` only populates `use` if **every** `result` event carries Claude Code's undocumented `@internal` field `model_usage_since_last_result` (which is absent on `--output-format json`, older/newer CLI builds, or any multi-result run missing it once → `self.use_ok = False`). `runs.py:1125` never sets `fresh=True` even on unresumed sessions or reviews, and `TokenCount` completely ignores per-run `result.usage`. Runs without `use` are **skipped by `tokenstats.window()`** (`runsWithoutFigures += 1`), making Claude disappear from the table even when `tokens`/`spend` exist. | **Proven bug** (real `TokenCount` + `tokenstats.window` replay yields `rows: []`, `runsWithoutFigures: 1`, `totals.spend: None`). |
| **A2-2** | Claude ORCH intake & compaction runs record zero tokens (`board/intake.py:534`, `board/runs.py:1901`) | **High** | Both call `usage.record_end(rid, ...)` with `tokens=None` (no `TokenCount` instantiated), dropping 100% of Claude ORCH intake and compaction runs into `runsWithoutFigures`. | **Proven bug** (`intake.py:482-534`, `runs.py:1901`). |
| **A2-3** | Claude Cloud prompt-dependent usage (`cloud_runner.py:83-104, 165-178, 518-528`), missing `PRICES` (`usage.py:569`), and UI/cache delay (`tokenstats.py:93`, `statscache.py:225, 322`, `static/board.js:2524, 2538`) | **Medium–High** | (a) Claude Cloud relies on the model running a Bash python snippet (`USAGE_SCRIPT`) alone at turn end; errors, limits, plan mode, or parallel tool calls emit zero usage. (b) `usage.py:569` `PRICES` omits `haiku` and `fable` (present in `cloud_runner.py:80`). (c) `tokenstats.py:93` excludes in-flight/crashed runs (no `end`), `statscache.ensure()` serves the previous cached snapshot immediately while rebuilding asynchronously, `_fill_use` runs only once ever, and both `Tokens & generation` and `Run breakdown` (`usageHtml`) start collapsed in closed `<details>`. | **Proven code behavior** across `cloud_runner.py`, `usage.py`, `statscache.py`, `board.js`. |
| **A3-1** | `"3,000 helpers without matched figures"` / `"12,000 help"` inflation & total USD wipeout (`board/tokenstats.py:107-136`, `cloud_runner.py:204-218`, `board/runs.py:1294-1309`, `board/engines/antigravity.py:142`) | **Critical** | (a) Volume: `cloud_runner.py:204` spawns a Haiku `claude -p` helper (`kind="cloud-helper"`) on **every 45s `get_run_log` poll** (and 20s `list_runs` poll) → a few active Claude Cloud threads produce ~3,000 helper calls/24h and ~12,000+/7d. (b) Unmatched causes: legacy `ev="call"` rows without `callId` can never match `reported`; `Antigravity.ask()` never writes `call-use`; failed/rate-limited/non-`total_cost_usd` helper calls write `ev="call"` before execution and write no `call-use`; `runs.py:1299` writes `callId=""` on mismatch/restart (so tokens ARE counted AND the call is ALSO flagged unmatched!). (c) Any single `absent > 0` sets `total["spend"] = None` (`tokenstats.py:135-136`), wiping total USD to `—`. | **Proven bug** (real `tokenstats.window` replay: 3 calls, 2 with figures → `helpersWithoutFigures: 3`, `totals.spend: None`). |
| **A3-2** | Helper & review attribution bugs (`board/runs.py:1298`, `board/reviews.py:489-492`, `board/scorecard.py:26-27`, `board/periods.py:124-127, 146, 229`, `board/tokenstats.py:97-106`) | **High** | (a) `runs.py:1298` attributes `cloud-helper` `call-use` to the thread's *current* engine instead of `ev["facts"]["engine"]`. (b) `reviews.py:489-492` never logs `headSha` on `review-result`, so `scorecard.py:27` deduplicating by `(rid, headSha)` collapses multi-round verdicts into 1 (reproduced: 2 verdicts → `1/1`). (c) `periods.py:229` adds full `review_spend[rtid]` per verdict, double-counting multi-round review threads (reproduced: `$2.50` reported as `$5.00`). (d) `periods.py:124-127` assigns review model/effort from all-time latest run (even after `hi`), and `periods.py:146` treats unpriced Codex/Antigravity review cost as `$0.00`. (e) Three separate helper-cost pipelines (`decisions.jsonl` `cost_usd`, `usage.jsonl` `call-cost` Pi-only, `usage.jsonl` `call-use`) disagree. (f) `tokenstats.py` lumps work/review/orchestrator/probe/compact runs together without `kind`. | **Proven bugs** (real `periods.period` + `scorecard.window` replay). |
| **A4-1** | `cost per clean merged PR` and `first pass green` always show `—` / `Not measured` (`board/measurements.py:152-277`, `board/statsimport.py`) | **High** | **Zero live production producers** emit `firstPassGreenRate`, `merge`, `allocation`, or `hotfix` into `quality.jsonl` (Board only emits `created`, `state`, `thread-accepted-done`, `closed`, `statsLatencyMs`, `ssePayloadKB` live). Everything else requires manual `python -m board.statsimport`. Furthermore, `costPerCleanMergedPR` (1) has a 24h maturity gate that mathematically guarantees `None` for any PR merged inside the 24h window, (2) requires explicit `hotfixThrough >= merge_at + 86400`, and (3) fails closed to `None` whenever any linked run (e.g., Codex/Antigravity subscription) lacks `basis="api"` USD. | **Proven design/wiring gap** (exhaustive repo grep + real `measurements.audit`/`delivery` replay). |
| **A4-2** | Owner's two primary KPIs (`decisions per thread` / `decisions per day` & `Power of the Swarm`) | **High** | `stats.py:312-336` and `scorecard.py:76-77` disagree on `decisionsPerThread` (reproduced: `3.0` vs `1.0` on identical data because `stats.py` includes ORCH + stale-thread decisions in numerator while dividing by active work threads). `decisionsPerDay` is omitted from the scorecard. `Power of the Swarm` (threads + merged PRs weighted by task difficulty/complexity per `docs/levers.md` & `docs/ideas.md`) is not computed anywhere yet, and `stats.prsMerged` relies on fragile answer-text regex instead of canonical `cloudmerge`/`trunk_webhooks` merges. | **Proven discrepancy & missing KPI spec** (real `stats.report` vs `scorecard.window` replay). |

---

## Anomaly 1: Codex `gpt-6.1-sol` Reports `26B–27B` Tokens While Antigravity Reports `<1B`

### 1.1 Exact Root Causes

#### Root Cause 1A — Codex `exec` / `exec --cloud` Cumulative Totals Summed as Per-Turn Deltas (Quadratic Blowup)
Board runs Codex in two ways:
1. **Non-steerable local runs, read-only runs, reviews (`board/engines/codex.py:188-197`)**: `codex exec resume <codex_sid> --json ...`
2. **All Codex Cloud runs (`codex_cloud_runner.py:30-38`)**: `codex exec --cloud --json [--model gpt-6.1-sol] resume <session> -`

Both paths emit `{"type": "turn.completed", "usage": {"input_tokens": ..., "cached_input_tokens": ..., "output_tokens": ...}}`.
In OpenAI Codex CLI (`openai/codex#49574`, `#16213`, verified in `delega#115`), `exec` JSONL conversion (`usage_from_last_total()`) populates `turn.completed.usage` directly from `ThreadTokenUsage.total` — **the cumulative lifetime token total across all prior turns in the session**, NOT the current turn's delta.

However, `board/usage.py:680-685` and `709-716` parse `turn.completed` as if it were an incremental per-turn delta:
```python
# board/usage.py:680-685
elif t == "turn.completed" and isinstance(ev.get("usage"), dict):
    u = ev["usage"]
    cached = int(u.get("cached_input_tokens") or 0)
    self.turns += max(0, int(u.get("input_tokens") or 0) - cached) + int(u.get("output_tokens") or 0)
    if ev.get("source") != "board-usage":
        self.add("", max(0, int(u.get("input_tokens") or 0) - cached), 0, int(u.get("output_tokens") or 0), cached, None)

# board/usage.py:710-713
if self.use_ok and self.use:
    tokens = sum(r["in"] + r["cw"] + r["out"] for r in self.use.values())
    return {"tokens": tokens, "cum": False, "use": ...}
```
Because `"cum"` is hardcoded to `False`:
- `usage._build_summary()` (`board/usage.py:1140-1144`) and `stats.gather()` (`board/stats.py:179-183`) only difference consecutive runs when `r.get("cum")` is `True`, so they sum raw cumulative totals directly.
- `tokenstats.window()` (`board/tokenstats.py:98-106`) never differences `r["use"]` at all; it sums `in`, `out`, and `cr` directly across every run.

**Sample calculation (reproduced on real `board.usage.TokenCount` + `board.tokenstats.window` + `board.usage._build_summary`):**
Suppose a `gpt-6.1-sol` thread executes $N = 40$ resumed turns, each actually adding $200{,}000$ uncached input, $50{,}000$ output ($u = 250{,}000$ primary tokens/turn), and $2{,}500{,}000$ cached read tokens/turn:
- **True thread total:** $40 \times 250{,}000 = \mathbf{10{,}000{,}000}$ primary tokens; $40 \times 2{,}500{,}000 = \mathbf{100{,}000{,}000}$ cache reads.
- **Board reported total:** $\sum_{k=1}^{40} k \cdot u = \frac{40 \times 41}{2} \cdot u = 820 \cdot u = \mathbf{205{,}000{,}000}$ primary tokens (**20.5× overcount**) and **2,050,000,000** cache reads (**20.5× overcount**).
- Across 100 active resumed threads (or long-running 150–250 turn threads where $\frac{N(N+1)}{2} \approx 11{,}000\text{–}31{,}000$), a realistic ~300M–600M real weekly token volume inflates directly into **`26B–27B` tokens**.

#### Root Cause 1B — Codex `app-server` (`codex_runner.py:450-465`) Baseline Oscillation Across Native Subagent Threads
In steerable local Codex runs, `codex_runner.py:450-465` tracks `thread/tokenUsage/updated`:
```python
elif m == "thread/tokenUsage/updated":
    tu = p.get("tokenUsage") or {}
    last, total = tu.get("last") or {}, tu.get("total") or {}
    now = {k: int(total.get(k) or 0) for k in ("inputTokens", "cachedInputTokens", "cacheWriteInputTokens", "outputTokens")}
    prev = state.get("usage_total")
    if prev is None or any(now[k] < prev[k] for k in now):
        step = {k: int(last.get(k) or 0) for k in now}       # the first update, or the total began again
    else:
        step = {k: now[k] - prev[k] for k in now}
    state["usage_total"] = now
```
**Two bugs in these 16 lines:**
1. **No `threadId` partitioning:** `p.get("threadId")` is never checked or keyed in a per-thread dict. When Codex spawns native subagents on the same `app-server` connection (`pingdotgg/t3code#5793`), parent and child `thread/tokenUsage/updated` notifications interleave on one stream. When a child emits `total = 2M` while `prev` holds parent `total = 80M`, `now < prev` triggers `step = last` AND **overwrites `state["usage_total"] = 2M`**. The very next parent update (`total = 81M`) computes `now - prev = 81M - 2M = 79M`, **re-adding the parent's entire cumulative history on every oscillation**.
   - **Sample calculation (reproduced with exact `codex_runner.py` logic):** Parent at 80M cumulative input (60M cached) / 1M output interleaves 5 steps with a child starting at 1M input (800K cached) / 10K output, each step adding 200K new input + 10K output + 800K cached (11 total calls).
   - **True tokens:** `2,310,000` primary (`2,200,000` in + `110,000` out), `8,800,000` cached.
   - **`codex_runner.py` emitted:** `105,210,000` primary (**45.5× overcount**) and `300,800,000` cached (**34.2× overcount**).
2. **Resumed first-frame replay:** On `thread/resume`, if the server emits a replayed `thread/tokenUsage/updated` before the new turn's first model call, `prev is None` emits `last` from the prior turn a second time.

#### Root Cause 1C — Antigravity Cloud Tokens Are 100% Dropped (Why Antigravity Reports `<1B`)
`antigravity_cloud_runner.py:314-317` emits:
```python
usage = result.get("usage") or {}
emit({"type": "result", "is_error": False, "result": acp.answer,
      "usage": {"input_tokens": usage.get("inputTokens", 0), "output_tokens": usage.get("outputTokens", 0),
                "cache_read_input_tokens": usage.get("cachedReadTokens", 0)}})
```
Look at `board/usage.py:648-698` (`TokenCount.see`) and `board/usage.py:753` (`log_tokens`):
- `TokenCount.see()` only handles `t == "result"` when `ev.get("modelUsage")` is a dict OR `ev.get("board_usage")` is a dict. It **never reads `ev.get("usage")` on `type == "result"`**.
- `log_tokens()` line pre-filter (`if '"modelUsage"' in line or "turn.completed" in line or '"board.usage"' in line or "board_usage" in line:`) skips the line completely.
- Additionally, `antigravity_cloud_runner.py:316` omits `thoughtTokens` from ACP's `PromptResponse.usage` (`google-antigravity/antigravity-cli#1045`), unlike local `steer_runner.py:437` which includes `thinking_tokens` in `output_tokens`.
- **Reproduced result:** Feeding `antigravity_cloud_runner.py`'s exact `result` event to `usage.TokenCount` produces **`{}` (0 tokens, no `use`)**. Every Antigravity Cloud run falls into `runsWithoutFigures`.
- On top of that, `board/engines/antigravity.py:142` (`Antigravity.ask()`) never records `call-use`, dropping 100% of Antigravity decider/summary helper tokens.

#### Root Cause 1D — Antigravity Local `AgyAdapter`: Cache Semantics Verified Correct, **Cumulative-Session Bug Newly Confirmed (`A1-5b`)**
`steer_runner.py:422-437` translates each `agy` `stream-json` `result` event as:
```python
elif kind == "result":
    u = body.get("usage") or {}
    ...
    emit({"type": "turn.completed", "usage": {
        "input_tokens": int(u.get("input_tokens") or 0) + int(u.get("cache_read_tokens") or 0),
        "cached_input_tokens": int(u.get("cache_read_tokens") or 0),
        "output_tokens": int(u.get("output_tokens") or 0) + int(u.get("thinking_tokens") or 0)}})
```
Two separate questions were audited against official Antigravity CLI documentation and real captured `agy` traces:

1. **Cache semantics — VERIFIED CORRECT (`input_tokens` excludes `cache_read_tokens`, no cache double-counting in `steer_runner.py:435`):**
   - **Sanitized real `agy` traces:**
     - `google-antigravity/antigravity-cli#1633` (`agy 1.5.10`, `gemini-pro-orchestrator`, Repro B):
       - Turn 1 Step 9 (warm): `input_tokens = 5,607`, `cache_read_tokens = 49,823` (`89.9%` hit; total prompt = $5{,}607 + 49{,}823 = 55{,}430$).
       - Turn 1 Step 13 (after `exit_plan_mode` cache reset): `input_tokens = 57,342`, `cache_read_tokens = 0`.
       - Turn 2 Step 23 (warm): `input_tokens = 9,305`, `cache_read_tokens = 53,381` (`85.2%` hit; total prompt = `62,686`).
     - `discuss.ai.google.dev/t/.../198137` (Nov 2026 Antigravity telemetry traces):
       - Conversation `56c28778`: Step 758 warm (`input_tokens = 3,669`, `cache_read_tokens = 323,111`, sum = `326,780`) → Step 761 cache reset (`input_tokens = 318,636`, `cache_read_tokens = 0`).
       - Conversation `47f18f97`: Step 370 warm (`input_tokens = 2,558`, `cache_read_tokens = 505,667`, sum = `508,225`) → Step 373 cache reset (`input_tokens = 532,755`, `cache_read_tokens = 0`).
   - Because `input_tokens << cache_read_tokens` on warm steps and jumps to `~prev_input + prev_cache_read` on cache resets (`cache_read_tokens = 0`), `agy`'s `input_tokens` is **uncached input only**.
   - **Sample calculation (reproduced on real `board.usage.TokenCount`):** Feeding Step 9 (`input_tokens=5607`, `cache_read_tokens=49823`, `output_tokens=300`, `thinking_tokens=100`) through `steer_runner.py:434-437` emits `{"input_tokens": 55430, "cached_input_tokens": 49823, "output_tokens": 400}`. `TokenCount.see()` (`board/usage.py:683-685`) computes `max(0, 55430 - 49823) = 5607` and stores `use[""] = {"in": 5607, "cw": 0, "out": 400, "cr": 49823, "usd": None}`, `tokens = 6007`. **Exact match — zero cache double-counting.**

2. **Cumulative-session totals — NEWLY CONFIRMED BUG (`A1-5b`):**
   - **Official source quotation (`https://antigravity.google/docs/cli/headless/`, *Common mistakes*):**
     > *"Treating `num_turns` as a per-turn count — Metadata counters (like turns, duration, and usage) track the entire cumulative session, not just the active turn. Use the `response` field to get the text for the current turn."*
   - **Exact Board code path:**
     - Multi-turn steered runs inside one process (`steer_runner.py:381-385, 422-441`): `--input-format stream-json --output-format stream-json` emits **one `result` event per turn**, each carrying cumulative session `result.usage`. `AgyAdapter.on_line()` emits raw cumulative `u` as `turn.completed` on every `result`, and `TokenCount.see()` (`board/usage.py:680-685`) sums every `turn.completed` in the run.
     - Resumed runs across processes (`board/engines/antigravity.py:53-54`): passes `--conversation <agy_sid>`, so every resumed run emits the session's cumulative `result.usage` as `turn.completed`, which `TokenCount.fields()` (`board/usage.py:712`) stamps **`"cum": False`**.
   - **Sample calculation (reproduced on real `board.usage.TokenCount` + `board.tokenstats.window`):** Suppose a local `agy` conversation executes $N = 10$ turns (either 10 steered turns in 1 run OR 10 resumed `--conversation` runs), each truly adding `10,000` uncached input, `1,500` output + `500` thinking (`12,000` primary), and `50,000` cache read:
     - **True 10-turn total:** `100,000` new in + `20,000` out = **`120,000` primary**, **`500,000` cache read**.
     - **Board reported (identical in both 10-turn steered run and 10 resumed runs):** $\sum_{k=1}^{10} k = 55\times$ per-turn = **`550,000` new in + `110,000` out = `660,000` primary** and **`2,750,000` cache read** (**5.5× overcount**; quadratic $\frac{N(N+1)}{2}$ growth).
   - *(Note: Even with `A1-5b` inflating local resumed `agy` threads, aggregate Antigravity totals stayed `<1B` while Codex hit `26B–27B` because Antigravity Cloud runs drop 100% of tokens via `A1-4` and `Antigravity.ask()` drops 100% of helper tokens via `A1-5a`, whereas Codex compounded `A1-1` quadratic cloud/resume totals with `A1-2` 45.5× subagent oscillations.)*

### 1.2 Corrected Formulas & Concrete Fix Spec (Anomaly 1)

1. **`codex_runner.py` (`thread/tokenUsage/updated`, lines 450–465):**
   - Key cumulative baselines **per `threadId`**: `state.setdefault("usage_by_thread", {})[tid_key]`.
   - Record baseline on `thread/resume` / before `turn/start` (ignore any notification arriving before `turn/started` except to seed `usage_by_thread[tid_key] = now` without emitting `board.usage`).
   - Only emit deltas for `now - prev` when `tid_key` has a prior baseline and `now[k] >= prev[k]` for all $k$; on reset/compaction (`now[k] < prev[k]`), use `last` only if `turn` is active, and update `usage_by_thread[tid_key] = now`.
   - Tag emitted `board.usage` with `"thread_id": tid_key` and `"scope": "delta"` so downstream consumers can verify provenance.
2. **Codex `exec` / `exec --cloud` (`board/engines/codex.py`, `codex_cloud_runner.py`, `board/usage.py`):**
   - For resumed `codex exec` / `codex exec --cloud` runs, **do NOT stamp `cum=False` on raw `turn.completed.usage`**.
   - Preferred fix at source:
     - **Local `codex exec resume`**: snapshot the last `token_count.info.total_token_usage` from `agents.codex_session_file(t["codex_sid"])` *before* spawning, emit `{"type": "board.usage_baseline", ...}` to the log, and subtract it from final `turn.completed.usage` (with negative/reset guard marking `cum=True` fallback).
     - **Codex Cloud (`codex_cloud_runner.py`) & `codex exec` without baseline**: mark `turn.completed` runs that resume a session (`session` / `codex_sid` non-empty) as `"cum": True` with a session key `"session": sid` (`usage_scope: "session_cumulative"`), storing the raw cumulative snapshot in `sessionUse` rather than additive `use`.
   - In `usage._build_summary()`, `stats.gather()`, and `tokenstats.window()`: derive per-run own `use` for `cum=True` runs by differencing consecutive runs **grouped by `(engine, session_id or thread)`** sorted by `at` (using per-field `max(0, cur[k] - prev[k])`, resetting baseline if any counter drops by $>5\%$ indicating a new session or compaction; treating overlapping concurrent runs on the same session as `unattributed/ambiguous` rather than adding full cumulative totals).
3. **`antigravity_cloud_runner.py` (lines 314–318) & `board/usage.py` (`TokenCount.see`, `log_tokens`):**
   - Have `antigravity_cloud_runner.py` emit a standard `board.usage` line (matching `codex_runner.py` / `steer_runner.py` Pi) with `"model": cfg.get("model") or ""`, `"in": max(0, inputTokens - cachedReadTokens)` (verified against ACP semantics), `"cw": 0`, `"out": outputTokens + thoughtTokens`, `"cr": cachedReadTokens`, `"usd": None`.
   - Also teach `TokenCount.see()` and `log_tokens()` to parse `type == "result"` with `usage` (for historical Antigravity Cloud logs already on disk!) when neither `modelUsage` nor `board_usage` is present.
4. **`steer_runner.py` (`AgyAdapter`, lines 422–441) & `board/usage.py`:**
   - Preserve the verified uncached/cached split (`in = input_tokens`, `cr = cache_read_tokens`, `out = output_tokens + thinking_tokens`), preferably emitting `board.usage` directly (avoiding the fragile add-then-subtract round-trip through `turn.completed`).
   - Within one `steer_runner` process, store `self.prev_usage` on `AgyAdapter` and emit **per-turn deltas** (`now[k] - prev[k]` when monotonic; fallback `now` on reset) so multi-turn steered runs do not sum cumulative `result.usage` $N$ times.
   - Across resumed `--conversation <agy_sid>` runs, either emit `{"type": "board.usage", "scope": "session_cumulative", "session": self.sid, ...}` (stored as `cum=True` and differenced by `(engine, session_id or thread)` via the same rule as Item 2 above) or subtract the prior run's recorded cumulative snapshot for `agy_sid`.
5. **Historical ledger repair (one-time migration `ev: "usage-reconcile-v2"`):**
   - Do **not** mutate old lines in place; append correcting `{"ev": "update", "run": rid, ...}` lines (or re-aggregate from `data/logs/*.jsonl` with a versioned marker) that:
     - Re-parse historical Antigravity Cloud logs (`result.usage`) into `use`.
     - Flag historical `codex` `turn.completed` resumed runs (`kind != "review"` and no `board.usage` lines in log) AND historical local `antigravity` resumed/multi-result runs as `cum=True` and recompute deltas by `(engine, session_id or thread)` continuity.
     - Detect & cap/re-derive historical `codex_runner.py` runs whose log contains oscillating `board.usage` spikes (e.g., single-step `in` or `cr` jumping by $>10\times$ typical context window), marking unrecoverable historical rows as `"suspect": True` so they don't pollute 7d/all-time totals.

### 1.3 Remaining Evidence Limitation (Private Windows `BOARD_DATA/usage.jsonl` Split)

Because this remote Linux cloud VM has no filesystem access to the user's Windows PC `BOARD_DATA` (`C:\...\data\usage.jsonl` and `data\logs\*.jsonl`), **the exact historical percentage split on the live PC between `A1-1` (`turn.completed` cumulative-total inflation) and `A1-2` (`codex_runner.py` subagent oscillation spikes) cannot be measured from this cloud environment**. Both mechanisms are independently proven in source code and empirically reproduced against live `board/` modules above, and PR 1 fixes both regardless of their relative share.

To measure the exact historical split read-only on the PC before running `usage-reconcile-v2`, run the following non-mutating diagnostic from the local `board` checkout (point `BOARD_DATA` at the live data directory):
```python
# Read-only PC diagnostic: separates Codex turn.completed cumulative inflation vs codex_runner.py board.usage spikes
import json, os
from collections import defaultdict
from pathlib import Path
from board import usage

data = Path(os.environ.get("BOARD_DATA", "data"))
runs, _ = usage.load(data / "usage.jsonl")
by_thread = defaultdict(list)
for r in runs.values():
    if r.get("engine") == "codex" and r.get("end") and r.get("use"):
        by_thread[r.get("thread") or ""].append(r)

out = {"turn_completed_runs": 0, "turn_completed_reported": 0, "turn_completed_diffed": 0,
       "board_usage_runs": 0, "board_usage_reported": 0, "board_usage_spike_runs": 0}
for tid, truns in by_thread.items():
    truns.sort(key=lambda x: x.get("at", 0))
    prev_cum = None
    for r in truns:
        tot = sum(u.get("in", 0) + u.get("cw", 0) + u.get("out", 0) + u.get("cr", 0) for u in r["use"].values())
        log = data / "logs" / f"{tid}-{r['run']}.jsonl"
        has_bu = has_tc = False
        max_step = 0
        if log.is_file():
            for ln in log.read_text(encoding="utf-8", errors="replace").splitlines():
                if '"board.usage"' in ln:
                    has_bu = True
                    ev = json.loads(ln)
                    max_step = max(max_step, int(ev.get("in") or 0) + int(ev.get("cr") or 0))
                elif '"turn.completed"' in ln:
                    has_tc = True
        if has_bu and not has_tc:
            out["board_usage_runs"] += 1
            out["board_usage_reported"] += tot
            if max_step > 5_000_000:
                out["board_usage_spike_runs"] += 1
        else:
            out["turn_completed_runs"] += 1
            out["turn_completed_reported"] += tot
            out["turn_completed_diffed"] += (tot - prev_cum) if (prev_cum is not None and tot >= prev_cum) else tot
            prev_cum = tot
print(json.dumps(out, indent=2))
```

---

## Anomaly 2: Why Claude Usage Was Missing, Delayed, or Hidden in the Stats Table

### 2.1 Exact Root Causes

1. **Fragile dependency on Claude Code's `@internal` `model_usage_since_last_result` field (`board/usage.py:650-665`, `board/tokenstats.py:98-101`):**
   - `TokenCount.see()` only populates `self.use` when `ev.get("model_usage_since_last_result")` is a dict (or `self.fresh` is `True`). If **any** `result` line lacks it, `self.use_ok = False` permanently discards `self.use` for the entire run, leaving only `{"tokens": self.claude, "cum": True, "spend": ...}`.
   - Upstream Claude Code marks `model_usage_since_last_result` as `@internal` and omits it on `--output-format json` runs (`Containarium#3467`, `crichter.io` Nov 2026).
   - Meanwhile, **`board/runs.py:1125` always instantiates `usage.TokenCount()` with `fresh=False`**, even for brand-new sessions (`not t.get("ccid")`) and independent reviews (`kind == "review"`), which are never resumed!
   - And `TokenCount.see()` **ignores `ev["usage"]` on `type == "result"`**, even though Claude Code's `result.usage` (`input_tokens`, `cache_creation_input_tokens`, `cache_read_input_tokens`, `output_tokens`) is **always per-run/per-turn** (`delega#115`).
   - Downstream, `board/tokenstats.py:98-101` skips every run where `not r.get("use")`, incrementing `runsWithoutFigures` and **omitting Claude from the Tokens & generation table completely** (reproduced: 1 Claude run with `tokens=6800, spend=$1.25` → `rows: []`, `runsWithoutFigures: 1`, `totals.spend: None`).

2. **ORCH intake and compaction runs never pass `tokens` to `usage.record_end()` (`board/intake.py:534`, `board/runs.py:1901`):**
   - `intake.read()` (`board/intake.py:482-534`) records `usage.record_start(LANE, rid, ...)` and `usage.record_end(rid, {"state": ..., "cost": cost})` with **`tokens=None`**.
   - `runs.py:1901` (compaction) similarly calls `usage.record_end(rid, msg)` with **`tokens=None`**.
   - Result: 100% of Claude ORCH intake runs and compaction runs have zero tokens, zero `use`, and zero `spend` in `usage.jsonl`.

3. **Claude Cloud (`cloud_runner.py`) relies on prompt-driven Bash bookkeeping (`USAGE_SCRIPT`):**
   - `cloud_runner.py:83-104, 165-178, 518-528` appends a prompt instruction asking Claude to run a Python script in Bash as its very last step, and only accepts its output if `len(waiting) == 1` (no parallel tool calls).
   - Any run that errors, hits a limit, stops early, runs in plan/read-only mode without Bash, forgets the bookkeeping step, or executes a parallel tool call produces `usage_seen = None` → **0 tokens, no `use`, skipped in `tokenstats`**.

4. **Missing models in `usage.py:569` `PRICES` + sort order:**
   - `board/usage.py:569` only defines `opus` and `sonnet` (missing `haiku` and `fable`, which ARE defined in `cloud_runner.py:80`). Any Claude Haiku/Fable run lacking `costUSD` yields `usd = None` (`unpriced = True`), setting `row["spend"] = None` and sorting below unpriced high-token rows (`tokenstats.py:83`).

5. **Delayed visibility & UI hiding:**
   - `board/tokenstats.py:93` filters runs strictly by `r.get("end")` (active/in-flight Claude runs and runs killed before `record_end` are invisible).
   - `board/statscache.py:321-323` returns the *previous* `_facts` immediately while the background thread polls every `WATCH_S = 4.0` s (`statscache.py:32`) and skips rebuilds for up to 60s when `msgSig`/`inSig` match (`statscache.py:225`), so newly completed runs appear delayed until a later refresh.
   - `board/usage.py:994-1009` (`_fill_use`) writes a permanent `"use-filled"` marker after one run, so runs that ended after backfill or lacked `model_usage_since_last_result` are never re-parsed.
   - `static/board.js:2524, 2538` renders both `Tokens & generation` and `Run breakdown & custom comparisons` (which houses `usageHtml(d.usage)`, the only panel that falls back to `cum=True` runs!) inside **closed `<details>` disclosures**.

### 2.2 Concrete Fix Spec (Anomaly 2)

1. **`board/usage.py` (`TokenCount.see`, `PRICES`):**
   - Sync `PRICES` with `cloud_runner.py:80` (add `haiku` and `fable`, and expose one shared pricing table).
   - In `TokenCount.see()` for `t == "result"`:
     - Priority 1: `model_usage_since_last_result` (exact per-model own share).
     - Priority 2: if `self.fresh` (new non-resumed session, review, or one-shot call), use `modelUsage` directly.
     - Priority 3: if `model_usage_since_last_result` is absent on a resumed session, **fall back to per-run `ev["usage"]`** (`input_tokens`, `cache_creation_input_tokens`, `cache_read_input_tokens`, `output_tokens`) attributed to the run's reported model (from `system/init` or single key of `modelUsage`), pricing via `usage_usd()`, and marking `"useSource": "result.usage"` (instead of setting `self.use_ok = False` and throwing away the run!).
     - Priority 4: only if `ev["usage"]` is also missing, store `cum=True` + `last_cum` and let `tokenstats.window()` include differenced `cum=True` runs in a clearly labeled `"estimatedDelta"` bucket rather than silently dropping Claude rows!
2. **`board/runs.py` (`_read_run`, compaction) & `board/intake.py` (`read`):**
   - Pass `fresh=not bool(t.get("ccid")) or t.get("kind") == "review"` to `usage.TokenCount(fresh=...)` at `runs.py:1125` (persisting `fresh` in `_carry`/`_restore`).
   - Instantiate `tokens = usage.TokenCount(fresh=not forked)` in `board/intake.py:482`, call `tokens.see(ev)` on every event, and pass `tokens` to `usage.record_end(rid, ..., tokens)` at line 534.
   - Instantiate `tokens = usage.TokenCount()` in compaction (`runs.py:1852-1901`) and pass it to `usage.record_end(rid, msg, tokens)`.
3. **`board/statscache.py` & `static/board.js`:**
   - Trigger an immediate background rebuild (`_wake.set()`) inside `usage.record_end()` so Stats refreshes within milliseconds of run completion rather than waiting for `WATCH_S`.
   - In `tokenstats.window()`, break out `runsWithoutFigures` **by engine** (`runsWithoutFiguresByEngine: {"claude": ..., "antigravity": ...}`) so missing telemetry is immediately visible per engine instead of silently hiding rows.

---

## Anomaly 3: What `"3,000 helpers without matched figures"` / `"12,000 help"` Counts & Broken Helper/Review Attribution

### 3.1 What Actually Produces `3,000` (24h) / `12,000` (7d) Helpers

In `static/board.js:2498-2499`, the Stats page renders **two stacked token tables** (`last 24 hours` and `last 7 days`), each with:
```js
<p>${t.runsWithoutFigures} runs without figures · ${t.helpersWithoutFigures} helpers without matched figures</p>
```
`helpersWithoutFigures` (`absent` in `board/tokenstats.py:116-117`) counts every `ev: "call"` line in `usage.jsonl` inside `[lo, hi)` whose `callId` does not appear in `reported` (`ev: "call-use"` lines with a truthy `callId` and non-empty `use`).

Only **three** code paths emit `ev: "call"` (reviews are **NOT** helpers; reviews are `kind: "review"` runs in `runs`):
1. **`cloud-helper`** (`cloud_runner.py:204` → `board/runs.py:1304-1307`): **Every single `RemoteTrigger` poll** (`get_run_log` every 45s while watching a Claude Cloud session, `list_runs` every 20s during startup, `create`) spawns a `claude -p --model claude-haiku-5-5` helper and emits `{"type": "board.call", "kind": "cloud-helper", ...}`.
   - **Volume math:** Just 2–3 concurrent Claude Cloud sessions polling every 45s emit $2.5 \times 80 \text{ calls/hr} \times 24\text{h} = \mathbf{4{,}800}$ `cloud-helper` calls/day (easily `3,000` in 24h and `12,000+` in 7d!).
2. **`decider`** (`board/decider.py` → `{codex,claude,pi,antigravity}.ask()`): every decision-engine call.
3. **`summary`** (`board/summaries.py` → `driver.ask(..., summary_thread=tid)`): every answer summary call.

### 3.2 Five Exact Bugs Causing Thousands of Unmatched Helpers & Wiping Total Spend

1. **Legacy `ev: "call"` rows with no `callId` (`board/tokenstats.py:116-117`):**
   ```python
   reported = {c["callId"] for c in uses if c.get("callId") and c.get("use")}
   absent = sum(1 for c in calls if lo <= c.get("at", 0) < hi and c.get("callId") not in reported)
   ```
   When `c.get("callId")` is `None` or `""`, it can **never** be in `reported` — so 100% of pre-`callId` calls count as `helpersWithoutFigures` even when their `call-use` row is present.
2. **`Antigravity.ask()` (`board/engines/antigravity.py:142`) never calls `usage.record_call_use()`:**
   Every Antigravity `decider` and `summary` call writes `ev: "call"` and discards `call_id`, guaranteeing 100% unmatched helpers.
3. **`cloud_runner.py:204-218` + `board/runs.py:1294-1309` (`cloud-helper` correlation & failure bugs):**
   - `board.call` is emitted *before* `subprocess.run`; if the poll fails, times out, hits a rate limit, or returns a `result` without numeric `total_cost_usd` (line 215 gates `board.usage` behind `isinstance(ev.get("total_cost_usd"), (int, float))`!), no `board.usage` is emitted.
   - `board/runs.py:1299` passes `call_id if call_kind == ev["kind"] else ""` to `record_call_use()`. If a restart dropped `helperCallId` or two `board.call` events overlapped, `call-use` is written with `callId=""` — so **its tokens ARE added to `helpers` AND the call is ALSO counted as `"without matched figures"`**!
   - **Wrong engine attribution (`board/runs.py:1298`):** `record_call_use` records `"engine": usage.engine_of(store.state["threads"].get(tid) or {})` instead of the helper's own engine (`"claude"` from `ev["facts"]["engine"]`). If the thread failed over to Codex/Antigravity, Claude Haiku helper usage is misattributed to the wrong engine.
4. **Pre-execution `record_call()` on failed/limited helper calls (`claude.py:86`, `pi.py:108`, `codex.py:173`):**
   Failed, timed-out, refused, or rate-limited helper calls write `ev: "call"` while `record_call_use()` (`usage.py:337`) skips writing `ev: "call-use"` when `use` is empty — creating permanent unmatched `call` rows for zero-token failures.
5. **Cascading USD wipeout (`board/tokenstats.py:135-136`):**
   ```python
   if no_figures or absent:
       total["spend"] = None
   ```
   A single unmatched `cloud-helper` poll or failed `decider` call wipes `totals["spend"]` to `None` (`—`) across the entire 24h and 7d tables.

**Reproduced on real `tokenstats.window()`:** 3 calls (1 legacy `cloud-helper` with matching `call-use`, 1 `antigravity` decider with no `call-use`, 1 `cloud-helper` whose `call-use` had `callId=""`) → `helperCalls=3, helperCallsWithFigures=2, helpersWithoutFigures=3, totals.spend=None` (despite `knownUSD=0.002`).

### 3.3 Five Broken Review & Helper-Cost Attribution Paths

1. **`board/reviews.py:489-492` omits `headSha` → `board/scorecard.py:26-27` collapses multi-round verdicts:**
   `scorecard.py:27` deduplicates verdicts via `results.setdefault((rid, d.get("headSha")), d)`. Because `reviews.py` never logs `"headSha"`, every verdict on review thread `rid` hashes to `(rid, None)` — silently discarding round 2+ verdicts (reproduced: 2 verdicts on `T9` → `reviewMustFixCatchRate = 1/1` instead of `1/2`).
2. **`board/periods.py:229` double-counts review spend on multi-round review threads:**
   `periods.py:191` deduplicates review thread IDs (`{str(d.get("from")) for d in rv}` → `$2.50`), whereas `periods.py:229` adds `review_spend.get(str(d.get("from")), 0.0)` inside `for d in results:` (reproduced: 2 verdicts on `T9` with `$2.50` total spend → `reviewers[0].cost = $5.00`).
3. **`board/periods.py:124-127` assigns reviewer model/effort from all-time latest run:**
   Iterates over all `runs` (not even bounded by `< hi`, unlike work threads on line 116!), so a later run on another model retroactively rewrites historical period attribution.
4. **`board/periods.py:146, 174` treats unpriced Codex/Antigravity review runs as `$0.00`:**
   `float(r.get("spend") or 0)` mixes priced Claude reviews with `$0.00` Codex/Antigravity reviews, biasing `reviewCost` downward.
5. **Three disconnected helper-cost pipelines:**
   - `board/periods.py:138-141` sums `cost_usd` from `decisions.jsonl` (Claude/Pi decider only).
   - `board/usage.py:406-407` (`paid_calls()`) reads `ev in {"call", "call-cost"}` with `cost` (written ONLY by Pi at `board/engines/pi.py:130`).
   - `board/tokenstats.py:51-54` reads `ev == "call-use"` (`use[m]["usd"]`).
   - Meanwhile `tokenstats.py:97-106` lumps `work`, `review`, `orchestrator`, `probe`, and `compact` runs into one undifferentiated `rows` table.

### 3.4 Concrete Fix Spec (Anomaly 3)

1. **Deterministic `callId` end-to-end:**
   - Generate `call_id` inside `cloud_runner.py:remote()` and pass it on BOTH `board.call` and `board.usage` (removing `board/runs.py`'s fragile single-slot `call_id`/`call_kind` matching and reading `engine` from `board.call`'s `facts["engine"]`, never `store.state["threads"][tid]`).
   - Remove the `isinstance(ev.get("total_cost_usd"), (int, float))` guard on `cloud_runner.py:215` before emitting `board.usage` when `modelUsage` is present.
   - Add `record_call_use()` to `board/engines/antigravity.py:142-164` parsing `body.get("usage")` from `ev.get("event") == "result"`.
   - Emit an explicit `{"ev": "call-end", "callId": call_id, "outcome": "ok"|"error"|"limit", "noUsageReason": ...}` when a helper call ends without token telemetry, so failed/zero-token calls are counted as `failedHelpers`, NOT `helpersWithoutFigures`.
2. **Legacy compatibility & non-destructive `totals.spend` in `tokenstats.py`:**
   - Do not count legacy `ev: "call"` rows with `callId is None` in `helpersWithoutFigures` when a same-`(kind, engine)` `call-use` exists within $\pm 30\text{s}$ (or track `legacyUnkeyedHelpers` separately).
   - Separate `cloud-helper` relay polling into its own sub-row / collapsible group (`poll helpers`) so `decider` and `summary` helper stats aren't drowned by 12,000 `get_run_log` polls.
   - Always render `knownUSD` alongside coverage (e.g., `$42.10 known · 3 unpriced/missing`), instead of wiping `totals.spend` to `—`.
   - Add `kind` breakdown (at minimum `work` vs `review` vs `orchestrator`) to `tokenstats` rows.
3. **Fix review attribution:**
   - Log `"headSha"` (and `"run": msg.get("id")`) on `review-result` in `board/reviews.py:489-492`, and fall back to `(rid, d.get("headSha") or d.get("run") or periods._at(d))` in `board/scorecard.py:27`.
   - Deduplicate `review_spend` per `from` thread (or attribute per-run spend between verdicts) in `board/periods.py:229`, bound `review_group` by `r["at"] < hi`, and expose `unpricedReviewRuns` alongside `reviewCost`.

---

## Anomaly 4: Why `cost per clean merged PR` and `first pass green` Show Unmeasured, and How to Compute the Owner's Two Primary KPIs

### 4.1 Why `cost per clean merged PR` and `first pass green` Are Always `—` / `Not measured`

An exhaustive grep across the repository proves that **only 6 schema-2 `quality.jsonl` event types have live producers in Board**:
- `created` (`board/threads.py:178, 504`, `board/web.py:938, 1898`)
- `state` (`board/cycle.py:42`)
- `thread-accepted-done` & `closed` (`board/cycle.py:51`)
- `statsLatencyMs` (`board/web.py:319`)
- `ssePayloadKB` (`board/web.py:838`)

**Zero live production code** emits `firstPassGreenRate`, `merge`, `allocation`, `hotfix`, `pr`, `green`, `ciRedMinutes`, `defect`, or `quota`. Those can currently enter `quality.jsonl` **only** via manual stdin import (`python -m board.statsimport < reports.jsonl`).

Even if `statsimport` were run, **`costPerCleanMergedPR` (`board/measurements.py:213-277`) has three additional structural blockers** (all reproduced against `measurements.delivery()`):
1. **24h maturity gate breaks the 24h view:** `mature = {k: r for k, r in merges.items() if r["at"] + 86400 <= now}` (`measurements.py:222`). Every PR merged inside `[now - 86400, now)` satisfies `r["at"] + 86400 > now`, so `len(mature) == 0` **mathematically guarantees `value = None` in the 24-hour scorecard view**.
2. **Explicit `hotfixThrough` horizon gate:** `covered` requires `r["hotfixThrough"] >= r["at"] + 86400` (`measurements.py:223`), which requires a post-maturity follow-up write 24h after every merge.
3. **Subscription-engine fail-closed poison:** Every mature merge requires `allocationComplete=True` and every allocation line must have `basis == "api"`, non-empty `priceSource`, and numeric `usd` (`measurements.py:245-260`). Because Codex and Antigravity are subscription engines with `usd=None`, **a single Codex or Antigravity run on any merged PR increments `missing += 1` and forces `costPerCleanMergedPR = None`**!

#### Concrete Fix Spec to Make `firstPassGreenRate` and `costPerCleanMergedPR` Live
1. **Live canonical PR & check emitters (outside `store.lock`, idempotent `eventId`):**
   - **`board/pr_recovery.py` / `board/trunk_webhooks.py` / `board/cloudmerge.py`**:
     - On first observed PR link for a thread (`pr_recovery.track()` / `cloudmerge` / `trunk_webhooks`): emit `metric="pr"` with `eventId=f"{repo}#{pr}"`, `at=store.ts(info["createdAt"])`, `firstHead=first_commit_or_head_sha`, `thread=tid`, `episodeId=t.get("episodeId", tid)`.
     - On first completed `statusCheckRollup` for `firstHead` (all required checks in `{SUCCESS, FAILURE, TIMED_OUT, ACTION_REQUIRED}`): emit `metric="firstPassGreenRate"` (`eventId=f"{repo}#{pr}"`, `numerator=int(all_green)`, `denominator=1`, `headSha=firstHead`, `required=...`, `source="GitHub"`). Never overwrite on subsequent heads/reruns.
     - On confirmed merge (`cloudmerge.land_verified` where `res["ok"] and not res["queued"]`, AND `trunk_webhooks` `pull_request.merged` / reconciler `state == "MERGED"`): emit `metric="merge"` (`eventId=f"{repo}#{pr}"`, `at=merged_at`, `commit=merge_sha`, `thread=tid`, `episodeId=...`).
   - **24h hotfix horizon sweep** (daily/hourly lightweight check in `pr_recovery` / `pr_sweep` for merges with `at + 86400 <= now` and no `hotfixThrough` yet): check repo default-branch commits in `[merge_at, merge_at + 86400)` for `Revert "<merge>"` or linked hotfix PRs, emit `hotfix` if found, and supersede the `merge` event with `hotfixThrough = now`.
2. **Fix `costPerCleanMergedPR` for hybrid API + subscription boards:**
   - Auto-emit `allocation` rows at merge time from `usage.jsonl` runs (`thread == tid` or `budget_thread == tid`) + attributed `call-use` rows (with explicit `basis="api"` for priced API/list-price runs and `basis="subscription_unpriced"` for Codex/Antigravity runs without list prices, OR price via an explicit `list_price_equivalent` table clearly labeled **"API-equivalent list price"**).
   - Separate **two headline numbers** instead of returning `None`:
     - `apiEquivalentCostPerCleanMergedPR`: uses list-price table for all priced engines + displays `coverage` (`e.g. 8/10 merges fully priced · 2 subscription-only`).
     - In the 24h view, explicitly shift the mature cohort window by 24h (`[lo - 86400, hi - 86400)`) or label the card `"mature 7d cohort"` (matching `escapedDefectRate`'s explicit maturation rule in `docs/sketches/stats/metrics-spec.md:36`).

---

### 4.2 Computing the Owner's Two Primary KPIs (Grounded in Board Docs)

From `docs/levers.md:9-14`, `docs/ideas.md:18-22`, and `docs/self-evolving-workspace.md:29, 254-264`, the Board's two North Star KPIs are:
1. **Autonomy (minimize):** `Decisions per Thread` and `Decisions per Day` (how often a decision still reaches the user).
2. **Output — `Power of the Swarm` (maximize):** threads + merged PRs weighted by task difficulty/complexity (so splitting work into trivial slivers cannot game throughput).

#### KPI 1: `Decisions per Thread` & `Decisions per Day`

**Existing discrepancy reproduced (`2f4a97e`):**
On identical fixture data (1 active work thread `T1`, 1 `ask-user` on `T1`, 1 `ask-user` on stale thread `T_OLD`, 1 `ORCH` question):
- `board/stats.py:312-336` returns `decisionsPerThread = 3.0` (`3 / 1`, because unfiltered `keep` includes `ORCH` and `T_OLD` in the numerator while dividing by `wt = {"T1"}`).
- `board/scorecard.py:76-77` returns `decisionsPerThread = 1.0` (`1 / 1`, because it filters `e["thread"] in work`, excluding both `ORCH` and `T_OLD`).
- `board/scorecard.py` does **not** expose `decisionsPerDay` at all.

**Corrected Canonical Formulas (for UTC window $[lo, hi)$ of duration $D = (hi - lo)/86400$ days):**
Let $E_{\text{user}}(lo, hi)$ be deduplicated user-reaching events from `stats.gather()["events"]` (already excluding `park_on in ("outside", "report")`, duplicate `(thread, decision, run)`, restated ORCH asks within 30s, limit-triggered failures, and auto-policy permissions):
- Partition $E_{\text{user}}$ cleanly into:
  - $E_{\text{work}} = \{e \in E_{\text{user}} \mid e.\text{thread} \in W\}$ where $W$ = distinct work threads with $\ge 1$ non-review/non-probe/non-ORCH run in $[lo, hi)$.
  - $E_{\text{orch}} = \{e \in E_{\text{user}} \mid e.\text{thread} = \text{"ORCH"}\}$.
  - $E_{\text{stale}} = \{e \in E_{\text{user}} \mid e.\text{thread} \notin W \cup \{\text{"ORCH"}\}\}$ (e.g., user accepting or answering an older thread whose runs ended before `lo`).
- **Headline Autonomy Metrics (single source of truth shared by `stats.py` and `scorecard.py`):**
  1. **Decisions per Day (total user attention load):**
     $$\text{decisionsPerDay} = \frac{|E_{\text{user}}|}{D}$$
     with breakdown `decisionsBy = {engine, orchestrator, card, failed, done}` and `decisionsScope = {work, orch, stale}` (plus `decisionsPerWorkHour = |E_user| / agentHours`).
  2. **Decisions per Active Work Thread (per-thread autonomy):**
     $$\text{decisionsPerThread} = \begin{cases} \dfrac{|E_{\text{work}}|}{|W|} & \text{if } |W| > 0 \\ \text{null} & \text{if } |W| = 0 \end{cases}$$
     (Wait: keep `ORCH` and `stale` visible in the subtext / `decisionsPerDay`, never silently folded into the work-thread numerator where they blow up the per-thread ratio when $|W|$ is small!)
  3. **Hardening note:** Persist a durable `permissionId` event in `quality.jsonl` (or `decisions.jsonl`) when a human permission card is raised/answered so clearing `state.json` never erases historical `card` decisions.

#### KPI 2: `Power of the Swarm` (Complexity-Weighted Threads + Merged PRs)

**Design invariants from Board docs (`docs/levers.md:13`, `docs/ideas.md:19-22`, `docs/self-evolving-workspace.md:29, 264`):**
- Must count **successful completions / merged deliveries**, not raw thread creation or sliver-splitting.
- Must weight by **task difficulty/complexity** $w(t)$ using Board's canonical triage tiers (`board/stats.py:38`):
  $$w(t) = \begin{cases} 1 & \text{small} \\ 2 & \text{medium} \\ 3 & \text{large} \\ 4 & \text{hierarchical} \end{cases}$$
- Must expose **triage provenance** (`triagedShare` vs `estimatedShare`) because `docs/self-evolving-workspace.md:29` observed 111 of 117 threads using text-length `sizeEstimate` instead of orchestrator triage `size`.
- Must be **fully decomposable** (never an opaque composite number) and **avoid silent double-counting** between a completed thread and its own merged PR unless explicitly weighted.

**Recommended Exact Formula (UTC window $[lo, hi)$, $D = (hi - lo)/86400$ days):**

1. **Canonical Sets in $[lo, hi)$:**
   - **Completed work threads ($T_{\text{done}}$):** distinct work threads (`tid != "ORCH"`, `kind not in ("review", "probe")`) that achieved verified completion in $[lo, hi)$:
     - Primary source: `thread-accepted-done` in `quality.jsonl` (`board/cycle.py:51`) **union** `decision == "complete"` in `decisions.jsonl` (`board/periods.py:135`), deduplicated by `(thread, episodeId)`.
   - **Canonical merged PRs ($P_{\text{merged}}$):** distinct `(repo, pr)` merged in $[lo, hi)$:
     - Primary source (once live emitter lands): `metric == "merge"` in `quality.jsonl` **union** `decision == "cloud-merge"` in `decisions.jsonl` (`board/cloudmerge.py:164`) **union** `trunk_webhooks` merged receipts.
     - Fallback for historical pre-emitter windows: `stats.gather()["prs"]` (answer-text heuristic), explicitly flagged `prSource: "heuristic"` vs `"canonical"`.
     - Each PR $p \in P_{\text{merged}}$ inherits its owning work thread's complexity weight $w(p) = w(\text{owner}(p))$ (defaulting to `1` with `unweightedPRs += 1` if owner is unknown).

2. **Two Additive, Non-Overlapping Delivery Components (Zero Double-Counting) + Combined Score:**
   - Partition $T_{\text{done}}$ into threads that merged $\ge 1$ PR ($T_{\text{withPR}}$) and non-PR completed threads such as research/audits/ops ($T_{\text{noPR}} = T_{\text{done}} \setminus T_{\text{withPR}}$):
     - **Option 1 (Recommended — Additive Swarm Points, no double-count on the same deliverable):**
       - Each **merged PR** $p \in P_{\text{merged}}$ scores $w(p)$ points (crediting every merged PR on multi-PR threads, and crediting PRs merged even before the user clicks "accept as done").
       - Each **non-PR completed thread** $t \in T_{\text{noPR}}$ scores $w(t)$ points (so research, audits, docs, and ops threads that produce no PR still count!).
       - Optional **clean-merge quality bonus / penalty transparency**: keep raw `Power of the Swarm` clean and linear, and display `reworkShare` / `revertOrHotfix24hRate` alongside it rather than multiplying by an opaque fudge factor:
         $$\text{SwarmPoints}(lo, hi) = \sum_{p \in P_{\text{merged}}} w(p) + \sum_{t \in T_{\text{noPR}}} w(t)$$
         $$\text{PowerOfSwarm}_{\text{day}} = \frac{\text{SwarmPoints}(lo, hi)}{D}$$
     - **Option 2 (Literal Thread + PR Sum, if the owner wants both completed threads AND merged PRs to contribute):**
       $$\text{SwarmPoints}_{\text{sum}}(lo, hi) = \sum_{t \in T_{\text{done}}} w(t) + \sum_{p \in P_{\text{merged}}} w(p), \qquad \text{PowerOfSwarm}_{\text{day}} = \frac{\text{SwarmPoints}_{\text{sum}}}{D}$$
       *(Caution: Option 2 awards $2 \cdot w(t)$ to a thread that merges 1 PR and gets accepted vs $1 \cdot w(t)$ for a non-PR thread; Option 1 awards $1 \cdot w(t)$ per distinct shipped artifact — PR or non-PR completed thread — and $k \cdot w(t)$ for a thread shipping $k$ merged PRs. Recommend **Option 1** as default, exposing both raw components `weightedMergedPRsPerDay` and `weightedCompletedThreadsPerDay` in the API payload so either view is trivial.)*

3. **Required Accompanying Guardrail Fields in API Response (`scorecard.current.metrics.powerOfSwarm`):**
   ```json
   {
     "value": 5.71,
     "unit": "pts/day",
     "swarmPoints": 40,
     "days": 7.0,
     "components": {
       "mergedPRs": 12,
       "weightedMergedPRs": 26,
       "completedThreadsTotal": 16,
       "completedThreadsWithoutPR": 7,
       "weightedCompletedThreadsWithoutPR": 14,
       "weightedCompletedThreadsTotal": 34,
       "activeWorkThreads": 22
     },
     "complexity": {
       "mean": 2.11,
       "triagedCount": 14,
       "estimatedCount": 5,
       "triagedShare": 0.737
     },
     "prSource": "canonical",
     "status": "measured"
   }
   ```
   **Worked 7-day example (Option 1):**
   - 12 merged PRs: 4 small ($4 \times 1$), 3 medium ($3 \times 2$), 4 large ($4 \times 3$), 1 hierarchical ($1 \times 4$) → $4 + 6 + 12 + 4 = \mathbf{26}$ pts.
   - 7 non-PR completed threads (audits/investigations): 2 small ($2$), 3 medium ($6$), 2 large ($6$) → **14 pts**.
   - $\text{SwarmPoints} = 26 + 14 = 40$ pts over $7$ days → **`Power of the Swarm = 5.71 pts/day`** (`avg complexity = 40/19 = 2.11`, `12 merged PRs`, `7 non-PR completions`, `14/19 = 73.7% triaged`).
   - Compare with sliver-gaming: splitting 1 `large` PR (3 pts) into 3 `small` PRs gives $3 \times 1 = 3$ pts — **zero score inflation**, while `avg complexity` drops from `3.0` to `1.0` and `decisionsPerThread` exposes the coordination overhead!

---

## Sequenced Implementation Plan for Follow-Up Redesign Thread

Execute in four clean, testable PRs (each with real HTTP/disk/subprocess tests and zero mocks on core accounting):

1. **PR 1 — Accurate Token & Helper Telemetry (`codex_runner.py`, `codex_cloud_runner.py`, `steer_runner.py`, `antigravity_cloud_runner.py`, `board/usage.py`, `board/runs.py`, `board/intake.py`, `board/engines/antigravity.py`, `board/tokenstats.py`):**
   - Fix `codex_runner.py` per-`threadId` delta tracking & resume baseline seeding.
   - Mark resumed `codex exec` / `codex exec --cloud` `turn.completed` runs as `cum=True` (or subtract pre-run session baseline) and difference `cum=True` runs by `(engine, session_id or thread)` across `usage._build_summary`, `stats.gather`, and `tokenstats.window`.
   - Fix `steer_runner.py` (`AgyAdapter`) cumulative-session overcounting (`A1-5b`): preserve verified `in = input_tokens`, `cr = cache_read_tokens`, `out = output_tokens + thinking_tokens`, emit per-turn `board.usage` deltas via `self.prev_usage` within multi-turn steered runs, and emit `cum=True` + `"session": self.sid` (or subtract prior-run baseline) on resumed `--conversation <agy_sid>` runs.
   - Emit `board.usage` from `antigravity_cloud_runner.py` (including `thoughtTokens`) and support `result.usage` fallback in `TokenCount.see()` & `log_tokens()` (fixing both Antigravity Cloud AND Claude runs without `model_usage_since_last_result`).
   - Pass `fresh=True` for unresumed/review Claude runs; add `TokenCount` to `intake.py` and compaction; sync `PRICES` (`haiku`, `fable`); add `record_call_use` to `Antigravity.ask()`.
   - End-to-end `callId` correlation for `cloud-helper` + `call-end` for failed/zero-usage helpers + fix `runs.py:1298` engine attribution + separate `cloud-helper` poll rows + stop wiping `totals.spend` to `None`.
   - Add one-time idempotent ledger reconciliation (`usage-reconcile-v2`) to repair poisoned historical Codex & local Antigravity rows and backfill Antigravity Cloud / Claude logs (optionally run the read-only PC sampler in Section 1.3 first to record the exact live pre-migration Codex split).

2. **PR 2 — Review Attribution & Canonical PR/CI/Merge Emitters (`board/reviews.py`, `board/scorecard.py`, `board/periods.py`, `board/cloudmerge.py`, `board/trunk_webhooks.py`, `board/pr_recovery.py`, `board/measurements.py`):**
   - Add `headSha` & `run` to `review-result` (`reviews.py:489`); fix `scorecard.py:27` dedup key and `periods.py:124-127, 146, 229` review spend & model attribution.
   - Emit canonical `pr`, `firstPassGreenRate`, `green`, `merge`, `hotfix` (via 24h post-merge check), and `allocation` (with explicit `api` vs `subscription_unpriced` basis) into `quality.jsonl`.
   - Fix 24h view maturation semantics for `costPerCleanMergedPR` and show `knownUSD` + coverage instead of failing closed on subscription engines.

3. **PR 3 — Owner Primary KPIs Backend (`board/stats.py`, `board/scorecard.py`, `board/statscache.py`):**
   - Unify `decisionsPerThread` and expose `decisionsPerDay` + `decisionsBy` on `scorecard.window()` (resolving the `stats.py` vs `scorecard.py` discrepancy).
   - Implement `powerOfSwarm` (`pts/day`, raw PR + non-PR completion components, complexity mean & `triagedShare`, `prSource`) in `scorecard.window()` and `stats.window()` with 7-day rolling series.
   - Wake `statscache` immediately on `usage.record_end()`.

4. **PR 4 — Stats UI Redesign (follow `design-board` skill: 3 SVG/HTML options + owner selection first!):**
   - Elevate the Owner's two primary KPIs (**Power of the Swarm** and **Decisions per Thread / per Day**) to top-line prominence.
   - Surface corrected per-engine/model token table (with `work`/`review`/`orchestrator` and separate `cloud-helper` poll disclosure, `knownUSD` + coverage, and per-engine `runsWithoutFigures`).
   - Verify rendered desktop (`1440px`) and mobile (`390px`) Playwright captures with vision inspection.
