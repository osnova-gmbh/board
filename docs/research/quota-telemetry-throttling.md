# Subscription Quota Telemetry and Yellow/Red Engine Throttling

*Research of 16 Dec 2026, on `main` (`768541c`). Thread T968. Goal: establish what real subscription allowance / remaining quota Board can inspect safely across Antigravity, Codex, Claude, and Pi without violating auth/ToS or bypassing access controls, and design a two-threshold Yellow/Red throttling and handover controller.*

---

## Executive Summary

**Can Board reliably inspect real remaining subscription quota across all 4 engines without violating ToS or scraping credentials?**

**Yes for 3.5 of 4 engines via official, zero-credential-scraping interfaces — with clear, plan-dependent fallback rules where a provider exposes no numeric percentage:**

| Engine | Primary ToS-Safe Direct Source | Real % / Remaining + Reset? | Extra API/Token Cost | Key Caveat |
|---|---|---|---|---|
| **Antigravity (`agy` + Cloud)** | `agy usage --json` (CLI v1.5.22+; Board already requires >= 1.5.30) | **Yes** on Personal Pro/Ultra (`remaining_fraction`, `reset_time` per pool: `gemini-5h`, `gemini-weekly`, `3p-5h`, `3p-weekly`) | **0 tokens** (subprocess ~2.5s; poll every 5–10m) | Workspace Team/PAYG accounts have no 5h/weekly countdown bars (informational summary only); BYOK API keys unsupported; Cloud also has a separate 5-env concurrency cap |
| **Codex (`codex` + Cloud)** | 1) `account/rateLimits/updated` push in `codex_runner.py` (`app-server`)<br>2) `~/.codex/sessions/**/rollout-*.jsonl` `token_count.rate_limits`<br>3) `account/rateLimits/read` RPC when idle/stale | **Yes** (`primary`/`secondary` with `usedPercent`, `windowDurationMins`, `resetsAt`, `credits.balance`, `planType`) | **0 tokens** (push & disk read are free; idle RPC ~3–5s) | Pro plans may omit the 5h bucket (`primary=10080m`, `secondary=null`) — always key by `windowDurationMins`; `codex exec --cloud --json` omits `rate_limits` in stdout, so Cloud relies on the shared ChatGPT account's `app-server` read |
| **Claude (`claude` + Cloud)** | Passive capture of `rate_limit_event` frames already emitted by `claude -p --output-format stream-json` (local `steer_runner.py` **and** `cloud_runner.py`'s `RemoteTrigger` helper!) | **Yes** during/after runs (`rate_limit_info.unifiedWindows.{five_hour,seven_day}.{utilization,resetsAt}` + top-level `status`/`utilization`/`resetsAt`) | **0 tokens** (piggybacks on existing runs & 45s cloud polls!) | No documented zero-token idle CLI probe; `statusLine` JSON does not run in headless `claude -p`; some builds/orgs omit `unifiedWindows` below warning threshold; **never** scrape OAuth tokens to call private `/api/oauth/usage` |
| **Pi (OpenRouter / multi-provider)** | 1) Local `usage.jsonl` vs `continuity.cost_caps_usd.pi` (already measured via `usage.cost.total`)<br>2) OpenRouter `GET /api/v1/key` (`limit`, `limit_remaining`, `limit_reset`, `usage_daily/weekly/monthly`)<br>3) Optional `GET /api/v1/credits` (Management key only: `total_credits - total_usage`) | **Yes** (exact USD remaining vs key cap, account credits, and Board daily/thread USD caps) | **0 tokens** (lightweight HTTPS GET, cached >= 60s) | Standard OpenRouter key cannot call `/api/v1/credits` (HTTP 403); if Pi routes through a ChatGPT/Claude OAuth provider instead of OpenRouter, map its account to `codex`/`claude` rather than scraping Pi OAuth tokens |

**Recommendation:** Deliver this as a **research report only** in this PR (no speculative production parser code while this cloud VM lacks live `agy`/`codex`/`claude`/`pi` binaries to capture real payloads), followed by a **5-phase rollout** starting with shadow-mode passive telemetry (`board/quota.py` + `GET /api/quota`) verified against live captures from the user's Windows PC, then active probers, Code Yellow dispatch/review gating, Code Red turn-boundary commit-push + handover/takeover, and finally minimal UI indicators gated by `design-board`.

---

## 0. Verification Scope & Source Provenance

To keep directly observed facts strictly separate from external documentation:

- **Directly verified in `osnova-gmbh/board` (`768541c`):** All file paths, line numbers, data shapes, runner protocols, SQLite tables, and continuity/review/cloud behaviors cited below were read directly from the repository.
- **Remote VM environment check:** `which agy codex claude pi` confirmed none of the four agent CLIs are installed in this cloud Linux VM, and no user subscription credentials are present. Live CLI probes therefore could not be executed here.
- **External CLI & API evidence:** Verified from bundled Antigravity skill references (`/opt/antigravity/builtin/skills/antigravity_guide/references/{plans-and-billing.md,cli.md}`), official OpenRouter API documentation (`openrouter.ai/docs/api_reference/limits`), official Antigravity CLI docs (`antigravity.google/docs/cli/commands/usage/`, `statusline/`), official Claude Code docs (`code.claude.com/docs/en/statusline`), and dated late-2026 upstream engineering issues (`openai/codex` #22054, #24080, #32707, #36432, #43136, #56370, #59690; `anthropics/claude-code` #20636, #31021, #31637, #50518, #113447; `google-antigravity/antigravity-cli` #1045; `pingdotgg/t3code` #30310, #43343; `stablyai/orca` #5494, #35497).
- **Pre-implementation requirement:** Before enabling enforcement in Phase 1/2, capture one real fixture per CLI on the user's Windows PC using the read-only commands in [Appendix A](#appendix-a-pc-side-live-schema-capture-checklist).

---

## 1. Where Board Stands Today (Codebase Baseline)

Board already has a mature **reactive** continuity and token-ledger subsystem, but zero **proactive** subscription-headroom telemetry:

| Capability | Current Location | What It Does Today | Gap for Yellow/Red Throttling |
|---|---|---|---|
| **Account outage tracking** | [`board/continuity.py`](../board/continuity.py) (`mark_out`, `is_out`, `clear`, L233–266) | Binary board-wide `store.state["accounts"][eng] = {kind, until, at, when}`. Marks an engine **out** only *after* a run fails with a limit/quota/auth/model notice. | No utilization %, no remaining headroom, no multi-window tracking (`5h` vs `7d`), no Yellow warning state, no proactive Red handover. |
| **Error & trailing-banner classification** | [`board/engines/wording.py`](../board/engines/wording.py) (L20–75), [`board/continuity.py`](../board/continuity.py) (L86–169), [`board/limits.py`](../board/limits.py) (L41–95) | Regex signatures per engine for post-failure notices, Codex `error`/`turn.failed` log events, and Antigravity's `is_error=False` trailing `Individual quota reached` banner. | Purely reactive (fires at 100% exhaustion, after a turn is already cut off or rejected). |
| **Token & API-list-price ledger** | [`board/usage.py`](../board/usage.py) (`TokenCount`, L599–717), [`board/tokenstats.py`](../board/tokenstats.py) | Records per-run tokens (`in`, `cw`, `out`, `cr`) and estimated API list-price USD (`spend`) in `data/usage.jsonl`. | Measures token volume / list-price estimates, **not** remaining subscription allowance. Codex Cloud reports zero tokens (`docs/subscription-cloud.md:31`). |
| **Paid engine USD caps** | [`board/continuity.py`](../board/continuity.py) (`spent`, `over_cap`, L269–307), [`board/engines/caps.py`](../board/engines/caps.py) (L19, L33) | Enforces `continuity.cost_caps_usd.pi.{per_thread, per_day}` (`$5` / `$20` defaults) before starting a Pi run. | Hard 100% cliff only; no Yellow warning threshold, no OpenRouter remote balance sync, and not applicable to flat-rate subscriptions (`paid=False`). |
| **Claude stream-json logs** | [`steer_runner.py`](../steer_runner.py) (`ClaudeAdapter.on_line`, L137–170), [`cloud_runner.py`](../cloud_runner.py) (`remote`, L199–233), [`board/runs.py`](../board/runs.py) (L1198–1310) | `steer_runner.py` already writes every Claude `stream-json` line verbatim to `data/logs/<tid>-<run>.jsonl`; `cloud_runner.py` invokes a `claude -p --output-format stream-json` helper every ~45s poll. | **Both drop `rate_limit_event` frames!** `board/engines/events.py` and `board/runs.py` ignore `type == "rate_limit_event"`, and `cloud_runner.py` only inspects `result` and `tool_use`/`tool_result`. |
| **Codex app-server & rollout logs** | [`codex_runner.py`](../codex_runner.py) (`read_messages`, L396–479), [`board/usage.py`](../board/usage.py) (`codex_reported`, L541–564) | `codex_runner.py` already runs `codex app-server` JSON-RPC; `usage.py` already parses `~/.codex/sessions` JSONL for `turn_context`. | `codex_runner.py` never handles `account/rateLimits/updated` and never calls `account/rateLimits/read`; `codex_reported()` ignores `event_msg` `token_count.rate_limits`. |
| **Antigravity CLI & Cloud** | [`board/engines/antigravity.py`](../board/engines/antigravity.py), [`board/engines/antigravity_cloud.py`](../board/engines/antigravity_cloud.py) (L17–28), [`antigravity_cloud_runner.py`](../antigravity_cloud_runner.py) | Already requires `agy >= 1.5.30` for Remote Agents; reads `transcript_full.jsonl` for model/effort (`usage.py:513-538`). | Never calls `agy usage --json` (available since `agy 1.5.22`). |
| **Work & review routing** | [`board/threads.py`](../board/threads.py) (`new_thread`, L451–516), [`board/web.py`](../board/web.py) (L1930–2005), [`board/reviews.py`](../board/reviews.py) (`review_candidates`, `reviewer_engine`, L72–145) | Work threads default to `agents.threads_engine()`; reviews skip `continuity.is_out(e)` and prefer independent subscription engines before paid Pi. | Neither checks quota pressure (Yellow/Red); new work threads keep launching on an 85%-full engine until it hits 100%. |
| **Handover, WIP commit & DB persistence** | [`board/continuity.py`](../board/continuity.py) (`wip_commit`, `record_turn`, `handover_note`, `failover`, L428–682), [`board/db.py`](../board/db.py), [`board/cloud.py`](../board/cloud.py) (`PUSH_RULE`, L460–462) | Durable SQLite state (`board.db`), portable transcripts (`data/transcripts/<tid>.jsonl`), local `wip_commit` on own branches, cloud `PUSH_RULE`, and `failover` preserving cloud-only safety boundary. | `failover()` only runs on post-error `msg["limit"]`/`msg["account"]`; local `wip_commit` does not push; cloud failover does not verify/run a bounded push handover step before switching. |

---

## 2. Per-Engine Quota Telemetry Investigation

Every mechanism below is evaluated against two strict criteria: **(1) reliability of remaining-allowance & reset-window data**, and **(2) auth/ToS safety** (no credential theft, no private undocumented HTTP endpoints, no MITM/proxying of subscription traffic, no access-control bypasses).

### 2.1 Antigravity (`agy` CLI & Antigravity Cloud / ACP)

#### A. CLI Status Commands
- **Official subcommand (`agy >= 1.5.22`): `agy usage --json`** (also accepts `--output-format json|stream-json|text`; equivalent to `agy -p "/usage" --output-format json`).
  - Board already enforces `agy >= 1.5.30` in `board/engines/antigravity_cloud.py:26`.
  - **Zero quota consumption:** Fetches the signed-in account's quota summary directly through the official `agy` binary without sending a model prompt, consuming tokens, or creating a conversation.
  - **Observed JSON structure** (from `antigravity.google/docs/cli/commands/usage/`, `google-antigravity/antigravity-cli#1045`, and public CLI captures):
    ```json
    {
      "command": {
        "data": {
          "groups": [
            {
              "name": "Gemini Models",
              "buckets": [
                {
                  "id": "gemini-5h",
                  "window": "five_hour",
                  "remaining_fraction": 0.8245,
                  "reset_time": "2026-12-16T23:10:00Z"
                },
                {
                  "id": "gemini-weekly",
                  "window": "weekly",
                  "remaining_fraction": 0.6120,
                  "reset_time": "2026-12-21T14:00:00Z"
                }
              ]
            },
            {
              "name": "Claude and GPT Models",
              "buckets": [
                { "id": "3p-5h", "window": "five_hour", "remaining_fraction": 1.0, "reset_time": "..." },
                { "id": "3p-weekly", "window": "weekly", "remaining_fraction": 1.0, "reset_time": "..." }
              ]
            }
          ]
        }
      }
    }
    ```
  - **Unit conversion warning:** `agy` reports **`remaining_fraction`** (`0.0..1.0`, higher = more headroom), the **inverse** of Codex's `usedPercent` and Claude's `utilization`! Board must normalize immediately: `used_pct = round((1.0 - remaining_fraction) * 100.0, 2)`. Also guard against sentinel timestamps like `"1970-01-01T00:00:00Z"` when a bucket is untouched (`remaining_fraction == 1.0`).
  - **Invocation hygiene:** Always pass `AGY_CLI_DISABLE_AUTO_UPDATE=1` in the subprocess environment (prevents background self-updates during probes), pass `--log-file <temp_or_null>` so probes don't spam default log directories, enforce a 20s timeout, and **never** invoke `/credits` unconditionally (exits non-zero when no consumer AI credits exist, and is invalid for Google Workspace accounts).

#### B. Plan-Type Differences (Critical Operational Guardrail)
Per bundled `antigravity_guide/references/plans-and-billing.md`:
- **Personal Google Accounts (Google AI Pro / AI Ultra):** Expose real 5-hour and weekly buckets per model group (Free / AI Plus expose weekly only). Optional Google One AI Credit overages (`useG1Credits` in `~/.gemini/antigravity-cli/settings.json`, off by default) draw credits after baseline quota exhaustion.
- **Google Workspace Team Standard / Team Premium / Workspace PAYG:** Do **not** use consumer 5-hour or weekly reset buckets. `/usage` returns an informational Team quota or Workspace AI Credits summary without numeric 5h/weekly countdown bars. Board's parser must treat absent numeric `remaining_fraction` buckets as `availability: "unknown"` (never `0%` or `100%`).
- **BYOK (`modelProvider: "gemini"` + `GEMINI_API_KEY`) and GCP Vertex PAYG:** `agy usage` is unavailable; usage is billed per token in AI Studio / Cloud Billing.

#### C. JSONL / Stream-JSON / ACP Event Fields & Local Caches
- **Local `agy --output-format stream-json`** (`steer_runner.py:422-437`): `result.usage` reports `input_tokens`, `cache_read_tokens`, `output_tokens`, `thinking_tokens` (and `num_turns`), **not** plan quota percentages.
- **Antigravity Cloud via ACP (`agy acp --stdio`, `antigravity_cloud_runner.py:314-317`):** `session/prompt` response carries `usage` (`inputTokens`, `outputTokens`, `cachedReadTokens`, `thoughtTokens`), **not** plan quota (upstream feature request `google-antigravity/antigravity-cli#1045`). However, Remote Agents share the same signed-in Google subscription as `agy usage --json`, so polling `agy usage --json` reflects cloud consumption too.
- **Antigravity Cloud Concurrency Limit (separate from token quota):** Verified live in `docs/subscription-cloud.md:63` and `antigravity_cloud_runner.py:120-121`: accounts have a hard cap on concurrent running cloud environments (e.g. max 5), returning `resource_exhausted:` on bootstrap even when token quota is plentiful. Track this separately from Yellow/Red token quota so a 5-environment cap does not falsely mark the entire Antigravity subscription Red for local threads.
- **Local files:** `~/.gemini/antigravity-cli/brain/<sid>/.system_generated/logs/transcript_full.jsonl` (already read by `board/engines/antigravity.py:106-112`) contains model/turn history, not quota bars. Internal SQLite files under `~/.gemini/antigravity-cli/conversations/` are undocumented internals and must not be parsed.
- **Status line payload (interactive only):** Since `agy 1.5.28`, custom `statusLine` receives `remaining_fraction` per bucket and estimated list-price session cost — interactive TUI only, not emitted in `-p` print mode.

#### D. Auth / ToS Safety Boundary
- **Safe & Supported:** `agy usage --json` via the official signed-in `agy` binary + stream-json/ACP token usage + reactive `wording.py` signatures (including `TRAILING_SIGNATURES` for `Individual quota reached` on `is_error=False`).
- **Forbidden:** Directly calling internal Google RPC endpoints (`cloudcode-pa.googleapis.com` / `v1internal:retrieveUserQuotaSummary`), reading OS keyring OAuth tokens, or routing `agy` traffic through a MITM/LiteLLM proxy (explicitly flagged as a ToS violation on Google AI Developers Forum).

---

### 2.2 Codex (`codex` CLI, `codex app-server`, & Codex Cloud)

#### A. JSON-RPC App-Server Protocol (Best Direct Signal)
Board already drives steerable Codex runs via `codex app-server` in [`codex_runner.py`](../codex_runner.py) and already performs one-shot `app-server` calls in `Codex.set_title()` (`board/engines/codex.py:71-114`). The official Codex app-server protocol (`codex-rs/app-server-protocol/src/protocol/v2/account.rs`) exposes two read-only rate-limit interfaces:

1. **Server push notification: `account/rateLimits/updated`**
   - Emitted automatically on every `EventMsg::TokenCount` during any active `codex app-server` turn (`openai/codex#22054`) — **zero extra subprocess, zero extra API calls**.
   - `codex_runner.py:read_messages()` currently ignores this method; forwarding it as `{"type": "board.quota", "engine": "codex", "source": "codex_app_server", "raw": p}` gives Board real-time per-turn quota telemetry on every steerable Codex run.
2. **Read-only RPC request: `account/rateLimits/read`**
   - Can be called once right after `initialized` inside `codex_runner.py` (piggybacking on the already-running server at ~0ms extra process cost) **and** from a cached standalone probe (like `Codex.set_title()`) when Codex is idle or a reset timestamp has just passed (~3–5s cold start; cache >= 5 minutes).
   - **Documented response shape** (`openai/codex` #24080, #32707, #36432):
     ```json
     {
       "rateLimits": {
         "limitId": "codex",
         "planType": "plus",
         "primary": {
           "usedPercent": 42.0,
           "windowDurationMins": 300,
           "resetsAt": 1797450000
         },
         "secondary": {
           "usedPercent": 28.0,
           "windowDurationMins": 10080,
           "resetsAt": 1797950000
         },
         "credits": {
           "hasCredits": true,
           "unlimited": false,
           "balance": "12.50"
         }
       },
       "rateLimitsByLimitId": {
         "codex": { "...": "..." },
         "codex_bengalfox": { "...": "..." }
       }
     }
     ```

#### B. Local Session Rollout Logs (Zero-Cost Passive Signal for `codex exec`)
- Every local Codex invocation (`codex exec` and `codex app-server`) writes `event_msg` records into `~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl` containing `payload.type == "token_count"` with `payload.rate_limits` (`primary.{used_percent, window_minutes, resets_at}`, `secondary.*`, `plan_type`, `credits`, `limit_id`).
- Board **already locates and parses these exact files** in `board/usage.py:541-564` (`codex_reported(sid)`). Extending that tail-scan (or adding `quota.codex_from_session(sid)`) captures real quota snapshots after every `codex exec` run (decider, reviews, probes, non-steerable work) with **zero subprocess cost**.

#### C. Critical Codex Quirks & Edge Cases (Must Handle in Parser)
1. **`usedPercent` vs remaining:** The API reports **percent used** (`0..100`), whereas Codex's TUI displays `100 - usedPercent` remaining (`openai/codex#24080`). Board should store both `used_pct` and `remaining_pct = max(0.0, 100.0 - used_pct)`.
2. **Never hardcode `primary == 5h`:** On ChatGPT Pro tiers, OpenAI may collapse the two windows into a single weekly bucket (`primary.windowDurationMins == 10080`, `secondary: null`; `openai/codex#32707`). Always classify windows by `windowDurationMins` (e.g., `<= 360 -> "5h"`, `<= 1500 -> "1d"`, `<= 11520 -> "7d"`, else `f"{mins}m"`).
3. **Sparse rolling updates:** `account/rateLimits/updated` is a sparse update — omitted/null nullable metadata must not erase previously observed fields, and values freeze when idle until the next prompt or `account/rateLimits/read` poll. Once `now > resetsAt`, Board must treat the window as expired/stale and trigger an active `account/rateLimits/read` refresh rather than keeping Codex locked in Yellow/Red.
4. **Model-specific bucket quirk (`limit_id`):** `openai/codex#43136` documented cases where a session emitted an inactive model-specific bucket (e.g., `codex_bengalfox`) showing `used_percent: 0.0` with a drifting `resets_at` alongside the real `codex` bucket. Board should prefer the primary `"codex"` bucket (or track per-`limit_id` buckets and ignore buckets whose `used_percent == 0` while `resets_at` advances on every call when another bucket is active).
5. **Banked resets:** Newer Codex CLI versions expose banked/available resets (`openai/codex` / `orca#5494`). Board should **never** auto-redeem a banked reset (that consumes a one-time user benefit); surface availability in telemetry only.

#### D. Codex Cloud (`exec --cloud --json`)
- Verified in `docs/subscription-cloud.md:31`: live `codex exec --cloud --json` streams commentary and final answers only, omits tool steps, reports `0` tokens, and does **not** emit `rate_limits` events on stdout.
- However, Codex Cloud tasks draw from the **same ChatGPT subscription quota** as local Codex. Therefore, Board tracks Codex Cloud quota accurately by running a single read-only `account/rateLimits/read` via local `codex app-server` on completion of Codex Cloud turns (and on `quota.tick` cadence), plus passive ingestion from any local Codex decider/review runs sharing the account.

#### E. Auth / ToS Safety Boundary
- **Safe & Supported:** `codex app-server` `account/rateLimits/read` and `account/rateLimits/updated` + reading local `~/.codex/sessions/**/*.jsonl` + reactive `wording.py` signatures.
- **Forbidden:** Reading OAuth tokens out of `~/.codex/auth.json` to call undocumented `chatgpt.com/backend-api/wham/usage` directly (violates `codex_runner.py:15` "The runner never touches credentials" and risks auth breakage/ToS issues).

---

### 2.3 Claude (`claude` CLI & Claude Code Cloud)

#### A. Stream-JSON `rate_limit_event` (Primary ToS-Safe Signal — Already in Board's Logs!)
Every local Claude Code run driven by [`steer_runner.py`](../steer_runner.py) already passes `--output-format stream-json --verbose` (`board/engines/claude.py:191`), and `ClaudeAdapter.on_line()` already writes every line verbatim to `data/logs/<tid>-<run>.jsonl`.

On Claude Pro / Max / Team subscription logins, Claude Code emits a `rate_limit_event` frame on stdout after API responses:
```json
{
  "type": "rate_limit_event",
  "rate_limit_info": {
    "status": "allowed",
    "resetsAt": 1793736600,
    "rateLimitType": "five_hour",
    "overageStatus": "rejected",
    "overageDisabledReason": "org_level_disabled",
    "isUsingOverage": false,
    "unifiedWindows": {
      "five_hour": { "utilization": 0.49, "resetsAt": 1793736600 },
      "seven_day": { "utilization": 0.11, "resetsAt": 1793768400 }
    }
  }
}
```
**Critical schema nuances (verified across `t3code#30310`, `orca#35497`, `claude-code#50518`, `claude-code#113447`):**
1. **Read `unifiedWindows` first, then flat fields:** In Claude Code >= 2.1.306, normal `"status": "allowed"` events place `0.0..1.0` utilization fractions inside `rate_limit_info.unifiedWindows.{five_hour, seven_day, seven_day_opus, seven_day_sonnet}` and **omit** top-level `utilization`. Top-level `utilization` is often populated only once a warning or rejection threshold is crossed (`allowed_warning` / `rejected`). Parsers that check only top-level `utilization` will miss all below-warning readings!
2. **Scale normalization:** `utilization` is a `0.0..1.0` fraction (`0.49` = `49%`), whereas `statusLine` JSON uses `used_percentage` (`0..100`). Normalize explicitly (`<= 1.0` fraction vs `0..100` percentage by field name, never by guessing!).
3. **Graceful handling of partial windows:** Some headless CLI builds or org-managed configs (`CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1`) emit only `seven_day` or omit numeric utilization when `status == "allowed"` (`claude-code#113447`). Treat `status == "allowed_warning"` as an automatic **Yellow** signal even if `utilization` is missing, and `status == "rejected"` as immediate `100%` **Out**.
4. **One-shot `claude.ask()` (`board/engines/claude.py:81-84`):** Currently uses `--output-format json`, which emits only the final `result` JSON object and drops `rate_limit_event` frames. Switching `ask()` (or keeping `stream-json` for decider calls if low-risk) lets decider/summary calls also refresh Claude's quota snapshot.

#### B. Claude Code Cloud (`cloud_runner.py`) — High-Leverage Piggyback
In [`cloud_runner.py`](../cloud_runner.py) (L199–233), every `RemoteTrigger` poll (`get_run_log` every ~45s) spawns a short `claude -p ... --model claude-haiku-5-5 --output-format stream-json --verbose` helper on the user's PC using the **same Claude subscription**.
- Today, `cloud_runner.py:210-230` ignores `rate_limit_event` lines on that helper's stdout.
- Forwarding `rate_limit_event` from `remote()` as `{"type": "board.quota", "engine": "claude", "source": "claude_cloud_helper", "raw": ev["rate_limit_info"]}` gives Board **live, every-45-second 5-hour and 7-day subscription telemetry throughout every Claude Cloud run at zero extra API cost!**

#### C. What Does *Not* Work (or Is Forbidden) for Claude
- **Interactive `statusLine` JSON (`code.claude.com/docs/en/statusline`):** Officially exposes `rate_limits.{five_hour, seven_day, spend_limit}.{used_percentage, resets_at}`, **but `claude -p` headless mode does not execute `statusLine` scripts**. (Optional bonus: if the user already runs interactive Claude Code on the same PC, an opt-in user-installed statusLine script could drop snapshots into a local file Board reads, but Board must not depend on it.)
- **No documented zero-token idle CLI probe:** Unlike `agy usage --json` or Codex `account/rateLimits/read`, Claude Code has no documented zero-token standalone CLI command returning JSON quota; the internal `get_usage` control request frequently returns `rate_limits: null` on headless/managed builds (`t3code#30310`), and sending a throwaway `claude -p "ok"` prompt burns quota and should **never** be polled in a loop.
  - **Consequence for idle recovery after reset:** When a Claude window's `resetsAt` passes, Board marks the expired window `probation` (eligible for 1 normal turn/helper call), and the very first API response immediately streams a fresh `rate_limit_event`.
- **FORBIDDEN — Direct `GET https://api.anthropic.com/api/oauth/usage`:** Community tools extract `~/.claude/.credentials.json` / Keychain OAuth tokens and spoof `User-Agent: claude-code/...` + `anthropic-beta: oauth-2025-04-20` to hit Anthropic's private `/api/oauth/usage` endpoint. Board MUST NOT do this:
  1. It is undocumented, bypasses CLI auth ownership, and reads raw OAuth credentials.
  2. Anthropic aggressively rate-limits it (~5 requests per access token -> persistent HTTP 429; `anthropics/claude-code#31021`, `#31637`).
  3. It breaks completely on `claude setup-token` (`user:inference`-scoped) sessions (`orca#35497`), whereas `rate_limit_event` still works!

---

### 2.4 Pi (`@mariozechner/pi-coding-agent` / OpenRouter & Multi-Provider)

Pi is a **multi-provider client** (`provider/model` in `config.pi_model()`). In Board's default configuration, Pi runs metered models via **OpenRouter** (`paid=True` in `board/engines/caps.py:33`), though a user may also sign Pi into a subscription provider (`openai-codex/*`, `anthropic/*`).

#### A. OpenRouter Documented Endpoints (Primary Metered Path)
OpenRouter explicitly documents two read-only quota/credit endpoints (`openrouter.ai/docs/api_reference/limits`):

1. **`GET https://openrouter.ai/api/v1/key`** (works with **any standard `OPENROUTER_API_KEY`**):
   ```json
   {
     "data": {
       "label": "board-key",
       "limit": 50.0,
       "limit_remaining": 11.42,
       "limit_reset": "monthly",
       "usage": 38.58,
       "usage_daily": 4.15,
       "usage_weekly": 18.90,
       "usage_monthly": 38.58,
       "is_free_tier": false,
       "free_model_daily_requests": 0
     }
   }
   ```
   - Gives exact per-key spend cap utilization: `used_pct = ((limit - limit_remaining) / limit) * 100` whenever `limit` is non-null, plus `usage_daily` / `usage_weekly` / `usage_monthly` and org `budgets` / `effective_budget`.
   - Does **not** return account-wide prepaid balance if `limit` is `null`.

2. **`GET https://openrouter.ai/api/v1/credits`** (requires an **OpenRouter Management / Provisioning key**; standard inference keys return HTTP `403`):
   ```json
   {
     "data": {
       "total_credits": 100.0,
       "total_usage": 84.20
     }
   }
   ```
   - Gives exact account-wide prepaid remaining USD: `remaining_usd = total_credits - total_usage`.
   - Should be **strictly opt-in** (only polled if the user explicitly configures a management key via env var e.g. `BOARD_OPENROUTER_MANAGEMENT_KEY`, never logged or persisted in `state.json`).

#### B. Local Ledger + Pi RPC Telemetry (Already Live in Board!)
- `steer_runner.py` (`PiAdapter._usage`, L260–273) and `board/engines/oneshot.py` (L34–36) already capture exact provider-billed `usage.cost.total` on every assistant message and append it to `data/usage.jsonl`.
- `board/continuity.py:272-307` (`spent()`, `over_cap()`) already sums rolling 24h and per-thread USD spend against `continuity.cost_caps_usd.pi.{per_day, per_thread}`.
- **Immediate win:** Even with zero OpenRouter HTTP calls (e.g. uncapped key + no management key), Board already has an exact denominator for Yellow/Red on Pi: `used_pct = max(day_usd / per_day_cap, thread_usd / per_thread_cap) * 100`!
- When `GET /api/v1/key` (and optionally `/credits`) *is* available, Board computes the **most constraining ratio** across:
  1. Board's local `per_day` USD cap,
  2. OpenRouter key `limit` / `limit_remaining` (if configured),
  3. OpenRouter account prepaid credit floor (if management key configured, e.g., Yellow when remaining < `$5` or 20% of threshold, Red when remaining < `$1`).

#### C. HTTP Headers & Non-OpenRouter Pi Providers
- **HTTP Headers:** OpenRouter returns `X-RateLimit-Remaining` / `X-RateLimit-Reset` / `Retry-After` only on `:free` model and key-management 429 errors, not on standard paid inference responses; Pi's `--mode rpc` does not surface raw HTTP headers to stdout anyway.
- **Pi with Subscription Providers (`openai-codex/*`, `anthropic/*`):** If `config.pi_model()` points at a subscription provider rather than OpenRouter, Pi's RPC emits tokens and `429`/limit errors (`wording.py:41`), not subscription percentages. Board should map that provider to the corresponding subscription account (`codex` or `claude`) and reuse its telemetry — **never** read `~/.pi/agent/auth.json` OAuth tokens to call private vendor endpoints.

---

## 3. Directly Measurable vs. Reactive/Estimated Matrix

| Engine & Mode | (a) Directly Measurable Right Now (Authoritative) | (b) Reactive / Estimated Only | Honest-Unknown Cases (Never Fabricate %) |
|---|---|---|---|
| **Antigravity Local (`agy`)** | `agy usage --json` -> `remaining_fraction`, `reset_time` per pool (`gemini-5h`, `gemini-weekly`, `3p-5h`, `3p-weekly`). Per-turn tokens in `stream-json` `result.usage`. | Intra-interval burn estimate between polls (`delta_pct / delta_tokens` calibrated from prior readings); reactive error strings in `wording.py:49-74`. | Google Workspace Team/PAYG (no 5h/7d % bars); BYOK `GEMINI_API_KEY`; GCP Vertex PAYG. Report `unknown` and rely on reactive `continuity.py`. |
| **Antigravity Cloud (ACP)** | Same subscription pool measured via `agy usage --json`; per-turn tokens via ACP `session/prompt` `usage`. | ACP `session/prompt` omits plan quota (`antigravity-cli#1045`); 5-env concurrency cap (`resource_exhausted:`) is reactive unless Board tracks active Board-owned cloud env count. | Same Workspace/PAYG caveats as local; external non-Board cloud envs can still trigger `resource_exhausted:`. |
| **Codex Local (`app-server` & `exec`)** | Live `account/rateLimits/updated` push in `codex_runner.py`; `account/rateLimits/read` RPC; trailing `token_count.rate_limits` in `~/.codex/sessions/**/rollout-*.jsonl` (`usedPercent`, `windowDurationMins`, `resetsAt`, `credits.balance`, `planType`). | Burn-rate projection (`pct_per_1m_tokens` / `est_turns_remaining`); reactive `wording.py:29-38` and `CODEX_TRY_AGAIN` regex. | API-key mode (`OPENAI_API_KEY`, not used by Board subscription flows); plans where backend omits a window (`secondary: null`). |
| **Codex Cloud (`exec --cloud --json`)** | Account-level quota via local `codex app-server` `account/rateLimits/read` (shared ChatGPT subscription). | `exec --cloud --json` stdout emits 0 tokens and no `rate_limits` frames (`docs/subscription-cloud.md:31`); per-turn attribution on Cloud is reactive/estimated from before/after `account/rateLimits/read` deltas. | If local `codex` CLI is missing or signed into a different account than `codex-exec`, report `unknown`. |
| **Claude Local (`claude -p`)** | `rate_limit_event` in `stream-json` stdout (`rate_limit_info.unifiedWindows.{five_hour,seven_day}.{utilization,resetsAt}` + flat `status`/`utilization`/`resetsAt`). Exact per-turn tokens & API-list-price USD via `model_usage_since_last_result`. | Idle recovery (no zero-token idle probe — relies on `resetsAt` expiry + first-turn refresh); velocity estimate (`% per $1 list-price` calibrated from observed `rate_limit_event` deltas); reactive `wording.py:21-28`. | API-key billing without spend limit; CLI builds/org policies (`CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1`) that omit `unifiedWindows` while `status == "allowed"` (falls back to `allowed_warning` = Yellow, `rejected` = Out). |
| **Claude Cloud (`cloud_runner.py`)** | `rate_limit_event` piggybacked on every ~45s `RemoteTrigger` `claude -p --output-format stream-json` helper call! Per-turn tokens via `BOARD_USAGE` script (`cloud_runner.py:83-100`). | If the cloud session stalls/errors before a helper poll returns `rate_limit_event`, falls back to `ACCOUNT_OUT` (`cloud_runner.py:70-73`). | Same as local Claude when `unifiedWindows` is omitted by org policy. |
| **Pi (OpenRouter)** | Exact per-call USD in `message_end` -> `usage.jsonl` vs `continuity.cost_caps_usd.pi`; OpenRouter `GET /api/v1/key` (`limit_remaining`, `usage_daily/weekly/monthly`, `limit_reset`); optional `GET /api/v1/credits` (management key). | Rate-limit burst 429s (`X-RateLimit-*` on `:free` models); in-flight estimated spend before `message_end` completes; reactive `402:`/`401:`/`404:` in `wording.py:40-47`. | Uncapped OpenRouter key (`limit: null`) with no management key -> cannot see remote account balance; enforce Board's local `cost_caps_usd.pi` only (`confidence: "budget_cap"`). |

---

## 4. Two-Threshold Throttling Controller Design (Yellow / Red)

### 4.1 Account State Machine & Hysteresis

Each **account** (`claude`, `codex`, `antigravity`, `pi` — resolved via `continuity.account(engine)` so `cloud:claude` shares `claude`, `cloud:codex` shares `codex`, `cloud:antigravity` shares `antigravity`) has one computed throttle level:

```text
  GREEN (< 80%)  ──[used >= yellow_pct (80%) or allowed_warning]──▶  YELLOW (80%..96.9%)
      ▲                                                                 │       ▲
      │  [used <= yellow_exit_pct (75%) or window reset verified]       │       │ [used <= red_exit_pct (90%) or reset]
      └─────────────────────────────────────────────────────────────────┘       │
                                                                                │
                                  [used >= red_pct (97%)] ──────────────────────▼
                                                                           RED (97%..99.9%)
                                                                                │
                                                 [used >= 100% or status == "rejected" or continuity.mark_out()]
                                                                                ▼
                                                                           OUT (100% / blocked)
```

**Core evaluation rules:**
1. **Multi-window max severity:** An account's `effective_used_pct` is the maximum `used_pct` across all **active, non-expired** quota windows (e.g. `5h` and `7d`). The window achieving that maximum is recorded as `limiting_window` (with its `resets_at`).
2. **Hysteresis (anti-flap):** Separate enter/exit thresholds (`yellow_enter: 80%`, `yellow_exit: 75%`; `red_enter: 97%`, `red_exit: 90%`) prevent oscillating between states when minor provider accounting corrections happen (as observed in `openai/codex#58128`).
3. **Overage protection:** If a provider reports `isUsingOverage: true` (Claude) or paid credit overage drawdown (Antigravity `useG1Credits` / Codex credits after 100% base quota), configurable flag `treat_overage_as_red: true` (default) treats overage entry as **RED** so Board does not silently spend paid overage credits without consent.
4. **Window reset expiry & probation:** When `now >= window.resets_at + MARGIN_SECS (90s)`:
   - That window is marked `expired_awaiting_refresh` and **no longer holds the account in Yellow/Red**.
   - For engines with active zero-token probes (`antigravity`, `codex`, `pi/openrouter`), `quota.tick` runs one bounded refresh immediately (outside `store.lock`).
   - For passive-only `claude`, the expired window transitions to `probation` (treated as **GREEN** with `stale: true`), allowing the next normal turn/helper call to stream a fresh `rate_limit_event`.
5. **Unknown confidence never falsely blocks:** If an account's telemetry is `unknown` (e.g. Antigravity Workspace Team plan without % bars, or probe failed transiently), its throttle level is `unknown` (behaves as **GREEN** for routing, while existing reactive `continuity.py` + `limits.py` still protect on hard 100% limits). Never fail-closed on a missing quota probe!

---

### 4.2 Code Yellow Behavior (Default: `>= 80%` used)

**Goal:** Protect the last ~20% of the subscription window for in-flight work and prevent starting fresh multi-turn threads that will crash into 100%, **without leaving usable capacity stranded on the table**.

| Surface | Behavior on a YELLOW Account | Rationale & Edge Cases |
|---|---|---|
| **New work threads (default / ORCH dispatch)** | **Block launch on the Yellow engine** and automatically route to the first **GREEN** eligible engine in `continuity.order.work` (respecting `cloud_only`, `read_only`, `model_unavailable`, `over_cap`). | Prevents launching new 10–30 turn tasks onto a nearly full window. If *all* subscription engines are Yellow (none Green), pick the Yellow engine with the **most remaining headroom** (or shortest time-to-reset) rather than prematurely spilling onto paid Pi! |
| **New work threads (explicit user engine pin)** | If the user manually picks a Yellow engine on the web UI / API (`POST /api/threads` with explicit `engine`), return a non-blocking warning metadata field (`quotaWarning`) unless `yellow.block_explicit_user_pick: true` (default `false`). | Honors explicit user intent while keeping ORCH and default dispatches automatically protected. |
| **New review threads (`reviews.py`)** | `reviews.review_candidates()` partitions subscription candidates into `[green_independent, green_own, yellow_independent, yellow_own, paid_pi]`. Reviews are always fresh conversations, so routing them away from Yellow engines is **zero-cost** and preserves Yellow headroom for active work threads. | Never forces paid Pi just because a subscription engine is Yellow; prefers any Green independent subscription engine first. |
| **Already-running threads** | **Continue uninterrupted.** Never killed, never steered to stop, never moved mid-turn. | Lets work finish cleanly inside the remaining 80%→97% band so subscription capacity isn't wasted. |
| **Idle existing threads receiving follow-ups** | **Allowed to continue** on their current engine while Yellow (`yellow.allow_continuations: true` default). | Moving an existing thread mid-task discards its native conversation cache and incurs a handover penalty; continuing uses the 80%→97% buffer productively. |
| **Decider & summaries (`decider.py`, `summaries.py`)** | Reorder `order("decider")` dynamically to try Green engines before Yellow engines (skipping Red/Out). | Lightweight one-shot calls have no session affinity, so shifting them off Yellow is free. |
| **Near-reset smart allowance** | If the *only* Yellow window is a short window (`<= 6h`) with `resets_at - now <= near_reset_minutes` (default `20m`) AND weekly window is Green (`< 80%`), mark `yellow_near_reset: true`: allow continuations and optionally short/small tasks, and surface `"84% (5h resets in 14m)"` in telemetry. | Avoids leaving 15–20% of an expiring 5-hour window unused right before it resets! |
| **Telemetry surfacing** | Surface per-account `remaining_pct`, `used_pct`, `limiting_window`, `resets_at`, `reset_in_min`, and `est_turns_remaining` in `GET /api/quota`, SSE state, and `orch.notes()`. | Enables ORCH and the user to see exact remaining runway and burn unused capacity intentionally before reset. |

---

### 4.3 Code Red Behavior (Default: `>= 97%` used)

**Goal:** Guarantee zero lost work and seamless continuation across engines *before* the hard 100% cliff cuts a turn off mid-edit or locks out a cloud VM.

**Strict invariant — Turn-boundary execution only:** Board **never** kills an in-flight turn upon crossing 97% (a running turn may be mid-patch, mid-test, or mid-commit). Instead, Code Red triggers deterministically at the **turn boundary** inside `runs.py` right after the current turn finishes.

#### Step-by-Step Code Red Turn-Boundary Sequence

```text
Turn finishes on engine E (runs.py:read_run)
  │
  ├─ 1. Ingest final quota telemetry from run (stream rate_limit_event / codex rollout / agy usage)
  │     Recompute account level(E). Is level(E) == RED (and not already handled for this turn)?
  │
  ├─ 2. DURABLE SAVE FIRST (mandatory before any handover):
  │     • usage.record_end(run_id, msg, tokens)
  │     • continuity.record_turn(tid, msg, eng, run_id)  ──▶ data/transcripts/<tid>.jsonl
  │     • store.save_and_push()                          ──▶ SQLite board.db commit (committed finished row)
  │
  ├─ 3. Check eligibility for Red handover:
  │     • Skip if thread is closed (`status == "done"`), on `hold`/`held`, `adoptedPr`,
  │       or just cleanly completed (`complete == True`) with no queued follow-ups.
  │     • For reviews/probes: reviews have no WIP to commit — simply mark engine RED so
  │       any retry/next review uses a non-Red engine.
  │
  ├─ 4. OPTIONAL BOUNDED COMMIT-AND-PUSH HANDOVER STEP (`red.handover_commit_push`):
  │     │
  │     ├─ [Local thread: cloud == False]
  │     │    • Outside store.lock: run deterministic `continuity.wip_commit(tid, t, "quota red")`
  │     │      (stages only changed/untracked files on `ownbranches.of(tid)`, NEVER protected branches).
  │     │    • If `red.push_local_wip` is enabled AND branch is in `ownbranches.of(tid)` AND
  │     │      `policy.command_verdict("git push -u origin <branch>", ...)` is allowed (never bypasses
  │     │      user push policy!): run ONE bounded `git push -u origin <branch>` (timeout 30s,
  │     │      `["git", *config.GIT_SAFE, ...]`, never `--force`).
  │     │    • Cost: 0 LLM tokens!
  │     │
  │     └─ [Cloud thread: cloud == True]
  │          • Check `push_tracker` (runs.py:1212) + `ownbranches.pushed_newest(tid)`:
  │            Did this turn ALREADY push its latest work to origin?
  │            ├─ YES ──▶ Skip extra turn (0 tokens)! Record pushed branch for handover.
  │            └─ NO  ──▶ Only if ALL hold:
  │                       (a) `red.cloud_handover_turn` is true,
  │                       (b) `not agents.read_only(t)`,
  │                       (c) `not t.get("redPushAttemptedForRun") == run_id`,
  │                       (d) account is RED (< 100%, not OUT/rejected):
  │                       Enqueue ONE bounded handover turn (`handoverPushTurn=True`, `noRetry=True`,
  │                       short timeout 180s):
  │                       "Board Code Red handover: quota is >=97%. Do NOT make code edits or run tests.
  │                        Run `git status`, commit any WIP on your feature branch, `git push -u origin <branch>`,
  │                        and report the branch name and commit SHA."
  │                       When that single turn finishes (whether pushed or 100%-failed),
  │                       proceed immediately to Step 5 without ever looping!
  │
  ├─ 5. PAUSE ON EXHAUSTED ENGINE + AUTOMATIC TRANSFER:
  │     • Account E stays marked RED (`accounts[E]` / `quota_snapshots[E]`).
  │     • Probe next eligible engine via `continuity.next_engine(t, failed=E, kind=kind, tid=tid,
  │       cloud_only=from_cloud, available_cloud=cloud_ready)` with quota filter:
  │       prefer GREEN first, then YELLOW (if `red.allow_transfer_to_yellow: true`), NEVER RED/OUT.
  │       Hard safety invariant preserved: subscription cloud threads NEVER fall back to paid Pi or local PC!
  │     │
  │     ├─ [Fallback engine N found AND continuity.enabled()]
  │     │    • Execute `continuity.proactive_handover(tid, t, old=E, new=N, why="quota red (97%+)", wip=wip_sha, branch=branch)`:
  │     │      - Keep old engine's session ID (`ccid` / `codex_sid` / `agy_sid` / `pi_sid`) for optional `return_due()`.
  │     │      - Clear target engine's old session ID (`t.pop(SIDS[N], None)`) so it starts clean with full handover.
  │     │      - Set `t["engine"] = N`, `t["model"] = default_model(N)`, update `cloudProvider = N` if cloud.
  │     │      - Write `t["handoverNote"]` containing: goal, all user messages, last 8 portable transcript turns,
  │     │        WIP commit SHA / pushed branch, and "quota red handover from E to N".
  │     │      - Record `t["movedFrom"]`, append to `t["failovers"]` (`kind: "quota_red"`), log decision `quota-red-handover`.
  │     │      - Emit ONE board-wide ORCH event when E enters RED (not per-thread spam).
  │     │      - If the thread has a queued follow-up message, start it on N; otherwise let `decide_next`
  │     │        run normally so any continuation goes straight to N (and if the user had just gotten an
  │     │        answer with `LEFT:` open, the next continue runs cleanly on N!).
  │     │
  │     └─ [No eligible fallback engine OR continuity disabled OR `wait_instead(resets_at)` is true]
  │          • Pause the thread cleanly on engine E via `limits.hold(tid, t, msg, what="quota_red", when=resets_at)`
  │            with clear status `"paused: <engine> at 97%+ quota; resumes automatically at <reset>"`.
  │          • `limits.resume_due()` wakes it automatically after `resets_at + MARGIN_SECS`.
```

#### Subtle Race Conditions Explicitly Prevented
1. **Lock discipline (`store.lock`):** All `git` subprocesses (`wip_commit`, `git push`), `agy usage --json`, `codex app-server`, and OpenRouter HTTPS requests MUST run **outside** `store.lock` (matching Board's strict lock rule in `AGENTS.md`). Re-check thread state (`run`, `status`, `hold`, `decisionRevision`) after re-acquiring `store.lock`.
2. **No double-handover loop:** Tag `t["redHandoverRun"] = run_id` and `t["redPushAttemptedForRun"] = run_id` so neither the bounded push turn nor the transfer can trigger twice for the same turn, and never bounce a thread back to an engine that is still in `t["failovers"]` with an unexpired `until`.
3. **Committed finished-message immutability (`board/db.py:50-82`):** Because Code Red runs *after* a successful turn finishes (unlike reactive failover where a failed message is retried), the finished message `msg` is **never** mutated or reverted to `"queued"`. It stays permanently committed in `board.db`; only the thread's engine/provider and `handoverNote` change for the *next* turn!
4. **ORCH safety:** When `ORCH`'s own engine hits Red, ORCH transfers via `continuity.order.orch` after its current turn saves, and automatically fails back via `continuity.return_due()` once its primary engine resets (preserving ORCH's existing return invariant in `continuity.py:724`).
5. **Cloud threads where `cloud_handover_turn` fails with 100%:** If that 1 bounded push turn hits 100% (`is_error=True` or trailing quota banner), `continuity.failover()` recognizes `handoverPushTurn=True` and transfers using the last previously pushed branch (`_cloud_branch(tid, t)`) rather than retrying the push prompt on the new engine!

---

## 5. Architecture, Data Schema & API Contract

### 5.1 Module Architecture (Flat in `board/`)

Following Board's convention ("Keep new application modules flat in `board/`"):

- **`board/quota.py`** (new module, ~350–450 lines across Phases 1–4):
  - **Normalizers (pure functions, unit-tested against real fixtures):**
    - `parse_claude_rate_limit(info: dict) -> list[QuotaWindow]` (handles both `unifiedWindows` and flat `utilization`/`status`).
    - `parse_codex_rate_limits(payload: dict) -> tuple[list[QuotaWindow], dict | None]` (handles both camelCase `app-server` RPC and snake_case `rollout-*.jsonl`, keying by `windowDurationMins`/`window_minutes`, filtering inactive `0%` drifting buckets).
    - `parse_agy_usage(payload: dict) -> list[QuotaWindow]` (converts `remaining_fraction -> used_pct`, handles Workspace non-numeric summaries cleanly as `unknown`).
    - `parse_openrouter_key(payload: dict)` and `parse_openrouter_credits(payload: dict)`.
  - **State & Policy Evaluator:**
    - `ingest(account: str, source: str, windows: list[QuotaWindow], ...)` — updates `store.state["quota"][account]` and persists snapshot to SQLite `quota_snapshots`.
    - `evaluate(account: str, now: float | None = None) -> AccountQuota` — computes `level` (`green` | `yellow` | `red` | `out` | `unknown`) with hysteresis, reset expiry, near-reset check, and Pi local USD cap integration.
    - `pick_work_engine(requested: str, *, explicit: bool, cloud_only: bool, read_only: bool, available_cloud: ...) -> tuple[str, str]` — implements Yellow work-thread routing.
    - `prefer_non_yellow(candidates: list[str]) -> list[str]` — plug-in filter for `reviews.review_candidates()` and `decider.ask_engine()`.
  - **Bounded Active Probers (run strictly outside `store.lock`, single-flight per engine):**
    - `probe_agy()`, `probe_codex()`, `probe_openrouter()` — cached by `poll_interval_s` (default 300s), triggered on `quota.tick` (wired into `orch.WATCHES` in `board/app.py:331`) or on demand when an expired `resets_at` boundary passes.
- **Minimal surgical hooks in existing modules:**
  - `codex_runner.py`: forward `account/rateLimits/updated` as `{"type": "board.quota", ...}` + 1 `account/rateLimits/read` after `initialized`.
  - `cloud_runner.py`: forward `rate_limit_event` from `remote()` as `{"type": "board.quota", ...}`.
  - `board/runs.py`: ingest `rate_limit_event` / `board.quota` in `read_run()`; tail-read `~/.codex/sessions` `token_count.rate_limits` after `codex exec`; invoke `quota.on_turn_complete(tid, t, msg, run_id, ...)` after `store.save_and_push()` for Code Red handover.
  - `board/continuity.py`: unify `is_out()` with `quota.level(e) in ("out", "red")`; add `proactive_handover()` reusing `handover_note()`, `wip_commit()`, and `next_engine()`.
  - `board/reviews.py` & `board/decider.py`: prefer Green over Yellow, skip Red/Out.
  - `board/orch.py`: append a compact 1-line-per-engine quota summary to `orch.notes()` when quota telemetry is available.
  - `board/web.py` & `board/payload.py`: expose `GET /api/quota` and include compact per-account quota status in SSE updates; apply Yellow routing in `POST /api/threads`.

### 5.2 Data Schema

#### A. Normalized Account Snapshot (`store.state["quota"][account]` & `GET /api/quota`)

```json
{
  "account": "claude",
  "level": "yellow",
  "previousLevel": "green",
  "confidence": "measured",
  "source": "claude_stream",
  "observedAt": "2026-12-16T19:40:12Z",
  "staleAfterSecs": 900,
  "stale": false,
  "planType": "max",
  "overageActive": false,
  "limitingWindow": "five_hour",
  "effectiveUsedPct": 82.4,
  "effectiveRemainingPct": 17.6,
  "nearReset": false,
  "windows": [
    {
      "id": "five_hour",
      "pool": "default",
      "durationMins": 300,
      "usedPct": 82.4,
      "remainingPct": 17.6,
      "resetsAt": "2026-12-16T22:15:00Z",
      "status": "allowed_warning",
      "expired": false
    },
    {
      "id": "seven_day",
      "pool": "default",
      "durationMins": 10080,
      "usedPct": 34.0,
      "remainingPct": 66.0,
      "resetsAt": "2026-12-21T08:00:00Z",
      "status": "allowed",
      "expired": false
    }
  ],
  "credits": {
    "currency": "USD",
    "limit": null,
    "remaining": null,
    "usedDaily": null,
    "resetPeriod": null
  },
  "burnRate": {
    "windowId": "five_hour",
    "pctPerHour": 18.5,
    "pctPer1mTokens": 1.42,
    "estMinutesToRed": 47,
    "estTurnsRemaining": 6
  },
  "lastError": ""
}
```

#### B. SQLite Schema Additions (`board/db.py`)

Keep `board.db` additive and compatible with `export_json` / `rollback_json` (`board/db.py:238-242`):
- Mirror the latest per-account summary in `kv` (via `store.state["quota"]`), so existing state snapshots and JSON rollback remain lossless.
- Add one rolling telemetry table for historical burn-rate calibration and dashboard charts (pruned to 14 days during cleanup):

```sql
CREATE TABLE IF NOT EXISTS quota_samples (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    account         TEXT    NOT NULL,          -- 'claude' | 'codex' | 'antigravity' | 'pi'
    source          TEXT    NOT NULL,          -- 'claude_stream' | 'codex_app_server' | 'codex_rollout' | 'agy_usage' | 'openrouter_key' | 'local_cap'
    window_id       TEXT    NOT NULL,          -- 'five_hour' | 'seven_day' | 'gemini-5h' | 'daily_usd' | ...
    pool            TEXT    NOT NULL DEFAULT 'default',
    duration_mins   INTEGER,
    used_pct        REAL,                      -- NULL when unknown/unmeasured
    remaining_usd   REAL,                      -- populated for Pi/OpenRouter or credit balances
    resets_at       TEXT,                      -- RFC 3339 UTC timestamp or NULL
    level           TEXT    NOT NULL,          -- 'green' | 'yellow' | 'red' | 'out' | 'unknown'
    observed_at     TEXT    NOT NULL           -- RFC 3339 UTC timestamp
);
CREATE INDEX IF NOT EXISTS idx_quota_samples_account_time
    ON quota_samples(account, window_id, observed_at DESC);
```

#### C. Configuration Schema (`board-settings.json` & `board/runsettings.py`)

Ships **observe-only (`enforce: false`) by default** so users can validate real readings on their PC before turning on automatic Yellow gating and Red transfers:

```json
"quota": {
  "enabled": true,
  "enforce": false,
  "yellow_pct": 80,
  "yellow_exit_pct": 75,
  "red_pct": 97,
  "red_exit_pct": 90,
  "near_reset_minutes": 20,
  "poll_interval_s": 300,
  "treat_overage_as_red": true,
  "per_engine": {
    "claude":      {"yellow_pct": 80, "red_pct": 97},
    "codex":       {"yellow_pct": 80, "red_pct": 97},
    "antigravity": {"yellow_pct": 80, "red_pct": 97, "pool": "gemini"},
    "pi":          {"yellow_pct": 80, "red_pct": 97, "min_remaining_usd": 1.0}
  },
  "yellow": {
    "block_new_work": true,
    "reroute_new_work": true,
    "reroute_reviews": true,
    "allow_continuations": true,
    "block_explicit_user_pick": false
  },
  "red": {
    "handover_commit_push": true,
    "push_local_wip": true,
    "cloud_handover_turn": true,
    "cloud_handover_timeout_s": 180,
    "auto_transfer": true,
    "allow_transfer_to_yellow": true
  },
  "openrouter": {
    "poll_key_endpoint": true,
    "poll_credits_endpoint": false
  }
}
```

---

## 6. Why This PR Is Research-Only (No Speculative Helper Yet)

The task specified: *"research report only unless a clear bounded telemetry helper is warranted"*. Writing a production parser/prober module inside this PR was intentionally deferred for two concrete reasons:
1. **No live CLI binaries in this cloud VM:** None of `agy`, `codex`, `claude`, or `pi` exist in this Linux sandbox, so any prober/parser written here could only be tested against synthesized JSON rather than observed payloads from the user's Windows PC (`agy 1.5.30`, `codex 0.177.x`, `claude 2.1.3xx`).
2. **Real-world schema drift risk:** As documented in Sections 2.1–2.3, small CLI version differences materially affect exact field names (`unifiedWindows` vs flat `utilization`, `remaining_fraction` vs `usedPercent`, Workspace vs Personal Antigravity responses, Codex `rateLimitsByLimitId` bucket IDs). Running the 4-command capture in Appendix A on the PC first guarantees Phase 1 ships with real, verified fixtures in `tests/fixtures/quota/` (mirroring `tests/fixtures/continuity/`).

---

## 7. Recommended Follow-Up Implementation Plan

1. **Phase 1 — Passive Telemetry Ingestion & `GET /api/quota` (small, observe-only):**
   - Capture real PC fixtures (`tests/fixtures/quota/`) via Appendix A.
   - Add `board/quota.py` with pure parsers + `quota_samples` table + `GET /api/quota`.
   - Forward `rate_limit_event` in `runs.py` & `cloud_runner.py`, forward `account/rateLimits/updated` (+ initial `account/rateLimits/read`) in `codex_runner.py`, and read trailing `token_count.rate_limits` from `~/.codex/sessions` after `codex exec`.
   - Ship with `quota.enforce: false` (zero behavioral risk; lets user verify accuracy on real runs).
2. **Phase 2 — Bounded Active Probers & Burn-Rate Calibration (small):**
   - Add `probe_agy()` (`agy usage --json` with `AGY_CLI_DISABLE_AUTO_UPDATE=1`), idle `probe_codex()` (`app-server` `account/rateLimits/read`), and opt-in `probe_openrouter()` (`GET /api/v1/key`, optional `/credits`).
   - Wire single-flight `quota.tick` into `orch.WATCHES` (`board/app.py`) with staleness and `resets_at` expiry/probation handling.
3. **Phase 3 — Code Yellow Controller (medium):**
   - Add Yellow work-thread gating/rerouting (`board/web.py`, `board/threads.py`), review preference (`board/reviews.py`), decider preference (`board/decider.py`), near-reset allowance, `orch.notes()` quota header, and validated settings in `board/runsettings.py`.
   - Behavioral tests via live HTTP + temporary `BOARD_DATA` proving: new work threads reroute off Yellow, reviews avoid Yellow, running threads finish uninterrupted, and `unknown` confidence never blocks.
4. **Phase 4 — Code Red Controller & Bounded Handover (medium):**
   - Implement turn-boundary Red handling in `board/runs.py` + `continuity.proactive_handover()`: durable DB/transcript save -> local `wip_commit` + policy-checked `git push` -> cloud `push_tracker` check + at-most-one bounded handover push turn -> pause on exhausted engine + automatic transfer along `continuity.order` (preserving `cloud_only` and `read_only` safety boundaries).
   - Concurrency & race tests (including `handoverPushTurn` hitting 100%, lock-free git/subprocess execution, no double-handover loops, and committed-finished row immutability).
5. **Phase 5 — Minimal UI & Mobile Visibility (small, gated by `design-board`):**
   - Run `design-board` (three SVG/HTML options + owner selection) for compact quota badges/runway display in Board web UI (`static/`) and `board-app` Settings, plus Playwright desktop/mobile screenshot verification.

---

## Appendix A: PC-Side Live Schema Capture Checklist (Read-Only, 0 Tokens)

Run these 4 read-only checks once on the Windows PC before starting Phase 1, redact account emails/IDs, and commit the sanitized samples to `tests/fixtures/quota/`:

1. **Antigravity (`agy >= 1.5.22`):**
   ```powershell
   $env:AGY_CLI_DISABLE_AUTO_UPDATE = "1"
   agy usage --json
   ```
   Confirm whether your account returns `groups[].buckets[].{id, window, remaining_fraction, reset_time}` (Personal) or an informational Workspace summary.

2. **Codex (`codex app-server`):**
   Send `initialize`, `initialized`, and `{"jsonrpc":"2.0","id":2,"method":"account/rateLimits/read","params":{}}` to `codex app-server` (same transport as `Codex.set_title` in `board/engines/codex.py:71-114`), and inspect one recent `~/.codex/sessions/**/rollout-*.jsonl` line matching `"token_count"`. Confirm `primary`/`secondary` `windowDurationMins` and active `limitId`.

3. **Claude (`data/logs/` — zero commands needed!):**
   Search existing Board logs on the PC for `"rate_limit_event"`:
   ```powershell
   rg -m 5 '"rate_limit_event"' data\logs\*.jsonl
   ```
   Confirm whether your installed `claude --version` populates `rate_limit_info.unifiedWindows.{five_hour,seven_day}` on `"status": "allowed"` events.

4. **Pi / OpenRouter (optional, standard API key):**
   ```powershell
   curl.exe -s -H "Authorization: Bearer $env:OPENROUTER_API_KEY" https://openrouter.ai/api/v1/key
   ```
   Confirm whether your key has a numeric `limit` / `limit_remaining` or `limit: null`.
