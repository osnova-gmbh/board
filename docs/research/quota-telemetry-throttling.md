# Subscription Quota Telemetry and Yellow/Red Engine Throttling

*Research of 16 Dec 2026, on `main` (`768541c`). Thread T968. Goal: establish what real subscription allowance / remaining quota Board can inspect safely across Antigravity, Codex, Claude, and Pi without violating auth/ToS or bypassing access controls, and design a two-threshold Yellow/Red throttling and handover controller.*

---

## Executive Summary

**Can Board reliably inspect real remaining subscription allowance across all 4 engines without violating ToS or scraping credentials?**

**Yes across documented, zero-credential-scraping interfaces for all 4 engines — subject to explicit plan-tier limits where a provider omits numeric percentages, and pending live PC capture (Appendix A) to confirm exact field shapes on the user's installed Windows CLIs:**

| Engine | Primary ToS-Safe Direct Source | Verification Grade | Real Allowance / Remaining + Reset? | Extra Token Cost | Key Caveat / Unavailable Capability |
|---|---|---|---|---|---|
| **Antigravity (`agy` + Cloud)** | `agy usage --json` (CLI `>= 1.5.22`; Board requires `>= 1.5.30` for Cloud) | Command **primary-doc verified** (`antigravity.google/docs/cli/commands/usage/`); JSON key paths **secondary / pending PC capture** | **Personal Pro/Ultra:** yes (per-group 5h & weekly remaining + reset). **Workspace Team/PAYG:** no 5h/weekly countdown bars (`unknown`). **Gemini API key:** unavailable. | **0 tokens** (subprocess) | Exact JSON field paths (`remaining_fraction`, `reset_time`) are not printed on the official docs page and must be confirmed via live PC capture; ACP `session/prompt` omits plan quota (`antigravity-cli#1045`); Cloud has a separate running-environment concurrency cap (`resource_exhausted:`). |
| **Codex (`codex` + Cloud)** | 1) `account/rateLimits/updated` push in `codex app-server` (`codex_runner.py`)<br>2) `account/rateLimits/read` RPC (`GetAccountRateLimitsResponse`)<br>3) `~/.codex/sessions/**/rollout-*.jsonl` `token_count` | App-server RPC & notification **primary-schema verified** (`openai/codex` JSON Schema); rollout JSONL snake_case **secondary / pending PC capture** | **Yes:** `primary`/`secondary` (`usedPercent`, `windowDurationMins`, `resetsAt`), `ordinaryUsageAllowed`, `credits`, `individualLimit`, `rateLimitReachedType`, `planType`. | **0 tokens** (push & disk read free; idle RPC subprocess) | Pro tiers may omit 5h (`primary=10080m`, `secondary=null`) — always key by `windowDurationMins`. `codex exec --cloud --json` emits 0 tokens and no `rate_limits` frames (`docs/subscription-cloud.md:31`), so Cloud must rely on the shared ChatGPT account's `app-server` read. |
| **Claude (`claude` + Cloud)** | Passive capture of `rate_limit_event` frames emitted by `claude -p --output-format stream-json` (local `steer_runner.py` **and** `cloud_runner.py` `RemoteTrigger` helper) | `RateLimitEvent` / `RateLimitInfo` **primary-SDK verified** (`claude-agent-sdk-python`); `unifiedWindows` sub-object **secondary / pending PC capture** | **During/after runs:** `status` (`allowed` \| `allowed_warning` \| `rejected`), `rateLimitType`, `resetsAt`, `utilization` (`0..1`), plus `unifiedWindows` on newer CLIs. **Idle:** no documented zero-token CLI probe. | **0 tokens** (piggybacks on runs & 45s cloud polls) | `statusLine` JSON (`rate_limits.{five_hour,seven_day}.{used_percentage,resets_at}`) is **primary-doc verified** (`code.claude.com/docs/en/statusline`) but does **not** run in headless `claude -p`. Never scrape OAuth tokens to call undocumented `/api/oauth/usage`. |
| **Pi (OpenRouter / multi-provider)** | 1) Local `usage.jsonl` vs `continuity.cost_caps_usd.pi` (already measured via `usage.cost.total`)<br>2) OpenRouter `GET /api/v1/key`<br>3) Optional `GET /api/v1/credits` (Account Management key or org-admin/owner personal key) | Local ledger **repo-verified**; OpenRouter endpoints **primary-doc verified** (`OpenRouterTeam/docs/api_reference/limits.mdx`) | **Yes (metered USD):** `limit`, `limit_remaining`, `limit_reset`, `effective_budget`, `usage_daily/weekly/monthly` via `/key`; `total_credits - total_usage` via `/credits`. | **0 tokens** (HTTPS GET, cached `>= 60s`) | `/api/v1/key` does **not** return total account balance; `/api/v1/credits` returns HTTP `403` for non-admin inference keys and workspace-scoped management keys. If Pi uses a subscription OAuth provider (`openai-codex/*`, `anthropic/*`), map its account to `codex`/`claude`. |

**Status of PC Telemetry Capture (Important Scope Boundary):**
This thread ran in a remote Linux cloud environment without access to the user's Windows PC. None of `agy`, `codex`, `claude`, or `pi`, nor `~/.codex/sessions`, `data/logs/*.jsonl`, or `$env:OPENROUTER_API_KEY`, exist in this VM. Every claim below is explicitly tagged by verification grade, and **live PC capture of Appendix A remains required on the Windows PC** before this report can record observed PC outputs or serve as a verified fixture baseline. The five implementation phases in Section 7 are **non-blocking follow-up recommendations**, not deliverables of this research thread.

---

## 0. Verification Scope & Provenance Legend

Every technical fact in this report is classified into one of four provenance tiers:

1. **`[Repo-verified]`** — Read directly from `osnova-gmbh/board` commit `768541c` (exact file paths and line ranges cited).
2. **`[Primary-verified]`** — Fetched and verified directly in this session (16 Dec 2026) from official provider docs, generated protocol schemas, official SDK source, or bundled Antigravity reference docs (all cited in [Section 8](#8-source-citations)).
3. **`[Secondary / unverified on this PC]`** — Derived from upstream GitHub issue discussions or community captures where the official doc does not publish the exact JSON key hierarchy. Must be confirmed on the user's PC via Appendix A before writing parsers.
4. **`[Blocked on PC access]`** — Live CLI invocation and local log inspection on the user's Windows PC (`which agy codex claude pi` all empty in this cloud Linux VM; `/home/antigravity/.{codex,claude,pi}` absent; `C:\...` unreachable from the cloud sandbox).

---

## 1. Three Distinct Cost/Quota Bases (Never Conflate Them)

A central requirement of reliable quota protection is separating **subscription allowance**, **API list-price spend estimates**, and **actual metered USD spend**. Board already documents part of this separation in [`docs/stats-evidence.md`](../stats-evidence.md) (L70–78) and [`board/usage.py`](../../board/usage.py) (L1156–1157):

| Basis | What It Measures | Where It Applies in Board | Can Drive Yellow/Red Throttling? |
|---|---|---|---|
| **1. Subscription Allowance** *(entitlement utilization % + reset window)* | Provider-computed share consumed of an opaque rolling entitlement window (`5h`, `7d`, model-group pool), e.g., `usedPercent` / `utilization` / `1 - remaining_fraction` plus `resetsAt`. | Flat-rate subscriptions: **Claude Pro/Max/Ultra/Team**, **Codex Plus/Pro/Business**, **Antigravity Personal Pro/Ultra** (and existing `quota` metric in `board/statsimport.py:145` & `board/cycle.py:266-286`). | **Yes — authoritative.** Non-linear provider weighting (model tier, thinking/effort, cache hit rate, custom-agent multipliers) means token counts **cannot** be converted into subscription % (`docs/stats-evidence.md:78`: *"No credentials or token-to-entitlement conversions"*). |
| **2. API List-Price Spend Estimates** *(diagnostic proxy only)* | Client-side token counts multiplied by public API list prices: `board/usage.py:569` (`PRICES`), `cloud_runner.py:80-81`, `board/tokenstats.py:7-8` (`knownUSD`), Claude Code `cost.total_cost_usd` (`code.claude.com/docs/en/statusline`: *"computed client-side at list price... May differ from your actual bill"*), and Antigravity statusLine estimated session cost. | Local/Cloud Claude runs, diagnostic comparisons across threads/models in `GET /api/stats/tokens`. **Not** a subscription invoice (`board/usage.py:1157`, `docs/stats-evidence.md:70-71`). | **No — never as a hard Yellow/Red trigger for subscriptions.** Useful only for relative workload ranking and (when combined with >= 2 authoritative allowance readings in the same reset window) estimating local burn velocity. |
| **3. Actual Metered / Prepaid Spend** *(billed USD vs. cap/balance)* | Real provider-billed USD (`message_end` `usage.cost.total` in `steer_runner.py:267-271` & `oneshot.py:34-36`), OpenRouter per-key `limit_remaining` (`GET /api/v1/key`), OpenRouter account credits (`GET /api/v1/credits`), and Board's local `continuity.cost_caps_usd.pi.{per_thread, per_day}`. | **Pi via OpenRouter** (`paid=True` in `board/engines/caps.py:33`), or any future pay-as-you-go API backend. | **Yes — authoritative for paid/metered engines**, because USD spend *is* the real budget denominator. |

**Anti-fabrication invariant:** When a provider plan has no numeric allowance bar (e.g., Antigravity Google Workspace Team/PAYG, Codex/Claude API-key mode without spend limit, or an uncapped OpenRouter key without a management key), Board must record `confidence: "unknown"` (or `"budget_cap"` for Pi's local USD cap) — **never** `0% used`, **never** a guessed reset clock, and **never** a fabricated token-to-subscription-% conversion.

---

## 2. Where Board Stands Today (Codebase Baseline `[Repo-verified]`)

| Capability | Repo Location | Current Behavior | Gap for Yellow/Red Throttling |
|---|---|---|---|
| **Account outage tracking** | [`board/continuity.py`](../../board/continuity.py) (`mark_out`, `is_out`, `clear`, L233–266) | Binary `store.state["accounts"][eng] = {kind, until, at, when}`. Marks an engine **out** only *after* a run fails with a limit/quota/auth/model notice. | No utilization %, no multi-window tracking (`5h` vs `7d`), no Yellow state, no proactive Red handover. |
| **Post-failure & trailing-banner detection** | [`board/engines/wording.py`](../../board/engines/wording.py) (L20–75), [`board/continuity.py`](../../board/continuity.py) (L86–169), [`board/limits.py`](../../board/limits.py) (L41–95) | Per-engine regexes + Codex log `error`/`turn.failed` parser + Antigravity `TRAILING_SIGNATURES` (`Individual quota reached` closing with `is_error=False`; real PC fixtures in `tests/fixtures/continuity/antigravity-limit-individual*.json`). | Purely reactive — fires at 100% exhaustion after a turn is already rejected or cut off. |
| **Existing scorecard `quota` evidence metric** | [`board/statsimport.py`](../../board/statsimport.py) (L142–154), [`board/cycle.py`](../../board/cycle.py) (L266–286), [`docs/stats-evidence.md`](../stats-evidence.md) (L43, L72–78) | Accepts imported `{"metric":"quota","provider":"Claude|Codex|Gemini","pool":...,"family":...,"start":...,"reset":...,"used":0..1}` and computes elapsed burn rate within a single reset window (`cycle.py:284`). | Manual import only (`python -m board.statsimport`); not fed by live runners and not wired into routing/throttling. |
| **Token & API list-price ledger** | [`board/usage.py`](../../board/usage.py) (`TokenCount`, L599–717), [`board/tokenstats.py`](../../board/tokenstats.py) | Records per-run tokens and API list-price USD estimates in `data/usage.jsonl`. Explicitly notes *"subscription · no enforced USD tracking"* for non-Pi engines (`usage.py:1156`). | Measures token volume / list-price estimates, **not** subscription allowance. Codex Cloud reports 0 tokens (`docs/subscription-cloud.md:31`). |
| **Paid engine USD caps** | [`board/continuity.py`](../../board/continuity.py) (`spent`, `over_cap`, L269–307), [`board/engines/caps.py`](../../board/engines/caps.py) (L19, L33) | Enforces `continuity.cost_caps_usd.pi.{per_thread, per_day}` (`$5` / `$20` defaults) before starting a Pi run. | Hard 100% cliff only; no Yellow threshold, no OpenRouter `/api/v1/key` sync. |
| **Claude stream-json logs** | [`steer_runner.py`](../../steer_runner.py) (`ClaudeAdapter.on_line`, L137–170), [`cloud_runner.py`](../../cloud_runner.py) (`remote`, L199–233), [`board/runs.py`](../../board/runs.py) (L1198–1310) | `steer_runner.py` already writes every Claude `stream-json` line verbatim into `data/logs/<tid>-<run>.jsonl`; `cloud_runner.py` spawns a `claude -p --output-format stream-json` helper every ~45s poll. | Both ignore `type == "rate_limit_event"`; `board/engines/events.py` does not parse it. |
| **Codex app-server & rollout logs** | [`codex_runner.py`](../../codex_runner.py) (`read_messages`, L396–479), [`board/usage.py`](../../board/usage.py) (`codex_reported`, L541–564) | `codex_runner.py` runs `codex app-server` JSON-RPC; `usage.py` reads `~/.codex/sessions` JSONL for `turn_context`; `Codex.set_title` (`board/engines/codex.py:71-114`) already demonstrates bounded one-shot `app-server` RPC. | `codex_runner.py` ignores `account/rateLimits/updated` and never calls `account/rateLimits/read`; `codex_reported()` ignores `event_msg` `token_count`. |
| **Antigravity CLI & Cloud** | [`board/engines/antigravity.py`](../../board/engines/antigravity.py), [`board/engines/antigravity_cloud.py`](../../board/engines/antigravity_cloud.py) (L17–28), [`antigravity_cloud_runner.py`](../../antigravity_cloud_runner.py) | Enforces `agy >= 1.5.30` for Cloud; reads `transcript_full.jsonl` for model/effort (`usage.py:513-538`). | Never calls `agy usage --json`. |
| **Work & review routing** | [`board/threads.py`](../../board/threads.py) (L451–516), [`board/web.py`](../../board/web.py) (L1930–2005), [`board/reviews.py`](../../board/reviews.py) (L72–145) | Work threads default to `agents.threads_engine()`; reviews skip `continuity.is_out(e)` and prefer independent subscription engines before paid Pi. | No quota-pressure awareness (Yellow/Red). |
| **Handover, WIP commit & DB persistence** | [`board/continuity.py`](../../board/continuity.py) (`wip_commit`, `record_turn`, `handover_note`, `failover`, L428–682), [`board/db.py`](../../board/db.py), [`board/cloud.py`](../../board/cloud.py) (`PUSH_RULE`, L460–462) | Durable SQLite `board.db`, portable transcripts (`data/transcripts/<tid>.jsonl`), local `wip_commit` on `ownbranches.of(tid)`, cloud `PUSH_RULE`, and `cloud_only` failover safety boundary. | `failover()` runs only on post-error failures; local `wip_commit` does not push; cloud handover has no turn-boundary Red check. |

---

## 3. Per-Engine Quota Telemetry Investigation

Each engine is analyzed across: (i) CLI status commands, (ii) local config/usage caches, (iii) JSONL / stream-json / RPC events, (iv) HTTP/provider headers & documented endpoints, (v) local vs. cloud parity, and (vi) Auth/ToS boundaries.

### 3.1 Antigravity (`agy` CLI & Antigravity Cloud / ACP)

- **CLI status command — `[Primary-verified]` (`https://antigravity.google/docs/cli/commands/usage/`, retrieved 16 Dec 2026):**
  - Verbatim from Google's official Antigravity CLI docs:
    > *"In Antigravity CLI v1.5.22 and later, run `agy usage` to check your quota without starting an interactive session. It prints one row per quota limit, showing the model group, the limit, how much is left (a percentage or a count), and when it resets: `agy usage`. For scripts, add `--json` or `--output-format` (`text`, `json`, or `stream-json`): `agy usage --json`. This produces the same output as `agy -p "/usage"`. The `agy usage` command isn't available when you sign in with a Gemini API key. Check your key's usage in Google AI Studio instead."*
  - Board already requires `agy >= 1.5.30` for Remote Agents (`board/engines/antigravity_cloud.py:26`).
  - **What is `[Secondary / unverified on this PC]`:** The official docs page does **not** publish the exact JSON key names. Upstream issue `google-antigravity/antigravity-cli#1045` and community captures report `command.data.groups[].buckets[]` with `{id, window, remaining_fraction, reset_time}` (where `remaining_fraction` is `0.0..1.0` *remaining*, i.e., `used_pct = (1.0 - remaining_fraction) * 100`, and untouched buckets may emit `"1970-01-01T00:00:00Z"`). **Exact JSON keys must be confirmed on the user's PC via Appendix A before implementing the parser.**
  - **Invocation guardrails:** Set `AGY_CLI_DISABLE_AUTO_UPDATE=1`, pass `--log-file <temp_path>`, bound timeout to `20s`, and **never** invoke `/credits` unconditionally (fails when consumer AI credits are absent and is invalid for Workspace accounts).
- **Plan-tier constraints — `[Primary-verified]` (bundled `antigravity_guide/references/plans-and-billing.md`):**
  - **Personal Google Accounts (AI Pro / AI Ultra):** Per-user 5-hour and weekly quotas per model group (Free / AI Plus: weekly only). Optional Google One AI credit overages (`useG1Credits` in `~/.gemini/antigravity-cli/settings.json`).
  - **Google Workspace Team Standard / Team Premium / Workspace PAYG:** Consumer 5-hour and weekly reset buckets **do not apply** (`plans-and-billing.md:101-112`). `/usage` displays an informational Team quota or Workspace AI Credits summary rather than countdown bars — Board must treat non-numeric responses as `confidence: "unknown"`.
  - **BYOK (`modelProvider: "gemini"` + `GEMINI_API_KEY`) and GCP Vertex PAYG:** `agy usage` is unavailable; usage is billed per token in AI Studio / Cloud Billing.
- **Stream-JSON, ACP & Cloud parity — `[Repo-verified]` + `[Secondary]`:**
  - Local `agy --output-format stream-json` (`steer_runner.py:422-437`) emits per-turn token counts (`input_tokens`, `cache_read_tokens`, `output_tokens`, `thinking_tokens`), **not** plan quota %.
  - Antigravity Cloud ACP (`antigravity_cloud_runner.py:314-317`) returns `usage` (`inputTokens`, `outputTokens`, `cachedReadTokens`), **not** plan quota (open upstream request `google-antigravity/antigravity-cli#1045`). Because Remote Agents share the signed-in Google subscription, `agy usage --json` reflects cloud consumption too.
  - **Separate Cloud concurrency cap `[Repo-verified]`:** `docs/subscription-cloud.md:63` and `antigravity_cloud_runner.py:120-121` confirm a running-environment concurrency limit (observed as 5 environments -> `resource_exhausted:`). Track this separately from token/model quota so an environment cap does not mark Antigravity Red for local threads.
  - **Local files:** `~/.gemini/antigravity-cli/brain/<sid>/.system_generated/logs/transcript_full.jsonl` (`board/engines/antigravity.py:106-112`) holds model/turn transcripts, not quota bars. Internal SQLite conversation DBs are undocumented and must not be parsed.
- **Auth / ToS safety boundary:**
  - **Allowed:** Official `agy usage --json` CLI subcommand + per-turn tokens + reactive `wording.py:49-74` (including `TRAILING_SIGNATURES` verified against real 15 Dec 2026 ACP runs in `tests/fixtures/continuity/antigravity-limit-individual*.json`).
  - **Forbidden:** Calling internal Google RPCs (`cloudcode-pa.googleapis.com` / `v1internal:retrieveUserQuotaSummary`) directly, extracting OS keyring tokens, or proxying/MITM-ing `agy` traffic (flagged as ToS violation on Google AI Developers Forum).

---

### 3.2 Codex (`codex` CLI, `codex app-server`, & Codex Cloud)

- **Official `codex app-server` JSON-RPC schema — `[Primary-verified]` (`openai/codex` `GetAccountRateLimitsResponse.json` & `AccountRateLimitsUpdatedNotification.json`, fetched 16 Dec 2026):**
  Board already runs `codex app-server` in [`codex_runner.py`](../../codex_runner.py) and one-shot `app-server` calls in `Codex.set_title` (`board/engines/codex.py:71-114`). Two official protocol surfaces exist:
  1. **Push notification `account/rateLimits/updated`:** Emitted during active `app-server` runs (`codex_runner.py:read_messages()` currently ignores it). Schema description: *"Sparse rolling rate-limit update. Clients should merge available values into the most recent `account/rateLimits/read` response or refetch that snapshot. Nullable account metadata may be unavailable in a rolling update and does not clear a previously observed value."*
  2. **Read-only RPC `account/rateLimits/read`:** Returns `GetAccountRateLimitsResponse`:
     - `rateLimits` (`RateLimitSnapshot`, required) and `rateLimitsByLimitId` (`map<string, RateLimitSnapshot> | null`, multi-bucket view keyed by metered `limit_id`, e.g., `"codex"`).
     - `ordinaryUsageAllowed` (`boolean | null`): *"Backend permission for ordinary included usage, validated against the active account. Null means unavailable; clients must not infer recovery from percentages or reset times."*
     - `accountId` (`string | null`), `rateLimitResetCredits` (`{availableCount, credits[]}` — **never** auto-redeem user banked resets).
     - Inside each `RateLimitSnapshot`:
       - `primary`, `secondary`: `RateLimitWindow = {usedPercent: int32 (required), windowDurationMins: int64|null, resetsAt: int64|null}` (Unix epoch seconds).
       - `limitId`, `limitName`, `normalModelSlug`, `planType` (`free|go|plus|pro|prolite|promax|team|business|enterprise|...`).
       - `credits`: `{hasCredits: bool, unlimited: bool, balance: string|null}`.
       - `individualLimit`: `{limit: string ("unlimited" or decimal), used: string, remainingPercent: int32, resetsAt: int64, unit: "credit"|"usd"}` (*ignore `remainingPercent` when `limit == "unlimited"`*).
       - `rateLimitReachedType`: `"rate_limit_reached" | "workspace_owner_credits_depleted" | "workspace_member_credits_depleted" | "workspace_owner_usage_limit_reached" | "workspace_member_usage_limit_reached" | null`.
       - `spendControlReached`: `boolean | null` (*`null` is unavailable, not sparse-update recovery*).
- **Local rollout logs — `[Secondary / unverified on this PC]`:**
  - Local `codex exec` and `codex app-server` sessions write `event_msg` lines (`payload.type == "token_count"`) with `payload.rate_limits` (`primary.{used_percent, window_minutes, resets_at}`, `secondary.*`, `plan_type`, `credits`, `limit_id`) into `~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl` (`openai/codex` #28879, #43136, #59690).
  - Board already reads these files for `turn_context` in `board/usage.py:541-564` (`codex_reported`). Confirming one real `token_count` line on the PC (Appendix A) unlocks zero-cost passive telemetry for non-steerable `codex exec` runs (decider, reviews, probes).
- **Codex Cloud (`exec --cloud --json`) — `[Repo-verified]`:**
  - `docs/subscription-cloud.md:31` verifies that live `codex exec --cloud --json` emits commentary and final answer only, reports `0` tokens, and omits `rate_limits` frames. Because Codex Cloud shares the signed-in ChatGPT subscription quota, Board tracks it via bounded `account/rateLimits/read` calls on local `codex app-server` (and passive ingestion from concurrent local Codex runs).
- **Critical parser rules:**
  - **`usedPercent` is percent USED (0–100):** Compute `remaining_pct = max(0, 100 - usedPercent)` (Codex TUI displays remaining, API sends used; `openai/codex#24080`).
  - **Key windows by `windowDurationMins`, never by slot name:** Pro tiers can collapse to a single weekly window (`primary.windowDurationMins == 10080`, `secondary: null`; `openai/codex#32707`).
  - **Respect `ordinaryUsageAllowed` and `spendControlReached`:** Per the official schema, `ordinaryUsageAllowed == false` or non-null `rateLimitReachedType` overrides percentage checks as **OUT**; `null` never clears a prior outage on its own.
  - **Guard against inactive model-specific buckets:** Prefer `rateLimitsByLimitId["codex"]` (or default `rateLimits`) and ignore auxiliary buckets pinned at `usedPercent == 0` with advancing `resetsAt` (`openai/codex#43136`).
- **Auth / ToS safety boundary:**
  - **Allowed:** `codex app-server` `account/rateLimits/read` & `account/rateLimits/updated` + local `~/.codex/sessions/**/*.jsonl` + reactive `wording.py:29-38`.
  - **Forbidden:** Extracting OAuth tokens from `~/.codex/auth.json` to call undocumented `chatgpt.com/backend-api/wham/usage` (violates `codex_runner.py:15`: *"The runner never touches credentials"*).

---

### 3.3 Claude (`claude` CLI & Claude Code Cloud)

- **Stream-JSON `rate_limit_event` — `[Primary-verified]` (`anthropics/claude-agent-sdk-python` `types.py:2041-2084`, fetched 16 Dec 2026) + `[Secondary]` for `unifiedWindows`:**
  - Official Python Agent SDK models `RateLimitEvent` (`type == "rate_limit_event"`) carrying `RateLimitInfo`:
    - `status`: `"allowed" | "allowed_warning" | "rejected"`
    - `resets_at` (`resetsAt`): `int | None` (Unix epoch seconds)
    - `rate_limit_type` (`rateLimitType`): `"five_hour" | "seven_day" | "seven_day_opus" | "seven_day_sonnet" | "overage" | None`
    - `utilization`: `float | None` (`0.0..1.0` fraction)
    - `overage_status`, `overage_resets_at`, `overage_disabled_reason`, plus `raw: dict[str, Any]` for additional CLI fields.
  - **Important `[Secondary / unverified on this PC]` nuance (`pingdotgg/t3code#30310`, `stablyai/orca#35497`, `anthropics/claude-code#50518`, `#113447`):** On Claude Code `>= 2.1.306`, below-warning `"status": "allowed"` events may omit top-level `utilization` and instead place continuous `0.0..1.0` fractions in `rate_limit_info.unifiedWindows.{five_hour,seven_day}.{utilization,resetsAt}`, while some headless builds/managed orgs (`CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1`) omit `five_hour` or `unifiedWindows` until a warning threshold is crossed.
    - **Parser rule:** Read `unifiedWindows` first if present, then merge top-level `{rateLimitType, utilization, resetsAt, status}`; treat `status == "allowed_warning"` as an automatic **Yellow** floor even without numeric `utilization`, and `status == "rejected"` as **Out**. Confirm exact observed lines in `data\logs\*.jsonl` on the user's PC (Appendix A).
- **Local & Claude Cloud piggyback — `[Repo-verified]`:**
  - Local `steer_runner.py` (`board/engines/claude.py:191`) already runs `claude -p --output-format stream-json --verbose` and writes every frame to `data/logs/<tid>-<run>.jsonl`.
  - [`cloud_runner.py`](../../cloud_runner.py) (`remote()`, L206–208) already spawns `claude -p ... --model claude-haiku-5-5 --output-format stream-json --verbose` on the user's PC for every ~45s `RemoteTrigger` poll. Forwarding `rate_limit_event` from `remote()` yields **live subscription telemetry throughout every Claude Cloud run at zero extra API cost**.
  - Note: one-shot `Claude.ask()` (`board/engines/claude.py:81-84`) currently passes `--output-format json` (returning only the final `result` object, omitting `rate_limit_event`).
- **Official `statusLine` JSON & unavailable headless capabilities — `[Primary-verified]` (`https://code.claude.com/docs/en/statusline`, retrieved 16 Dec 2026):**
  - Claude Code's interactive `statusLine` officially documents `rate_limits.five_hour.{used_percentage (0..100), resets_at}`, `rate_limits.seven_day.{used_percentage, resets_at}`, and gateway `rate_limits.spend_limit.{used_percentage, resets_at, used_usd, limit_usd, period}` (noting `used_usd` is a token-derived estimate and `cost.total_cost_usd` is a client-side list-price estimate).
  - **Unavailable in Board's headless path:** `claude -p` does **not** run `statusLine` scripts, and Claude Code provides **no documented zero-token standalone CLI command** to poll remaining subscription quota while idle (`get_usage` control requests return `rate_limits: null` on headless/managed setups per `t3code#30310`; sending dummy prompts burns quota and must never be polled). When `resetsAt` passes while idle, Board moves the expired window to `probation` so the next real turn refreshes it.
- **Auth / ToS safety boundary:**
  - **Allowed:** Capturing `rate_limit_event` from `claude -p --output-format stream-json` (local + `cloud_runner.py`), optional user-installed interactive `statusLine` mirror file, and reactive `wording.py:21-28`.
  - **Forbidden:** Reading `~/.claude/.credentials.json` or OS Keychain OAuth tokens to poll Anthropic's undocumented `GET https://api.anthropic.com/api/oauth/usage` (bypasses CLI auth ownership, hits aggressive ~5-req/token HTTP 429 limits per `claude-code#31021` & `#31637`, and fails on `setup-token` logins per `orca#35497`).

---

### 3.4 Pi (`@mariozechner/pi-coding-agent` / OpenRouter & Multi-Provider)

- **Documented OpenRouter endpoints — `[Primary-verified]` (`OpenRouterTeam/docs/api_reference/limits.mdx`, fetched 16 Dec 2026):**
  1. **`GET https://openrouter.ai/api/v1/key`** *(any standard API key; `$1 USD = 1 credit`)*:
     - Returns `data.limit` (per-key USD cap or `null`), `data.limit_remaining` (USD remaining in the active `limit_reset` window: `"daily" | "weekly" | "monthly" | null`), `data.budgets`, `data.effective_budget` (`{scope, limit_usd, spend_usd, remaining_usd, reset_interval, resets_at, include_byok}`), `data.usage`, `data.usage_daily`, `data.usage_weekly`, `data.usage_monthly`, `data.byok_usage*`, `data.is_free_tier`, and `data.free_model_daily_requests`.
     - **Explicitly unavailable here:** Does **not** return total account credit balance (`limits.mdx` table).
  2. **`GET https://openrouter.ai/api/v1/credits`** *(requires Account-level Management API key OR org-admin/owner-created personal key; returns HTTP `403` for workspace-scoped management keys and non-admin inference keys)*:
     - Returns `data.total_credits` and `data.total_usage` -> exact account remaining balance `total_credits - total_usage` in USD. Strictly opt-in via a dedicated env var (never stored in `state.json` or logs).
- **Local real-spend ledger — `[Repo-verified]`:**
  - `steer_runner.py:260-273` (`PiAdapter._usage`) and `board/engines/oneshot.py:34-36` already parse actual provider-billed `usage.cost.total` on every assistant message into `data/usage.jsonl`.
  - `board/continuity.py:272-307` (`spent`, `over_cap`) already enforces `continuity.cost_caps_usd.pi.{per_thread, per_day}` (`$5` / `$20` defaults).
  - For Yellow/Red on Pi, Board takes the **most constraining utilization** across: (a) local `per_day` / `per_thread` cap, (b) `effective_budget` / `limit_remaining` from `GET /api/v1/key` when non-null, and (c) opt-in account balance floor from `GET /api/v1/credits`.
- **HTTP headers & non-OpenRouter Pi providers:**
  - OpenRouter emits `X-RateLimit-*` only on `:free`-model and key-management 429 responses (not paid inference balance), and Pi's `--mode rpc` does not surface raw HTTP headers.
  - If `config.pi_model()` routes through a subscription OAuth provider (`openai-codex/*`, `anthropic/*`), map that provider to the corresponding subscription account (`codex`/`claude`) rather than scraping `~/.pi/agent/auth.json` tokens.

---

## 4. Directly Measurable vs. Reactive / Estimated Matrix

| Engine & Mode | (a) Directly Measurable Allowance / Budget (Authoritative) | (b) Reactive / Estimated Only | Honest-Unknown Cases |
|---|---|---|---|
| **Antigravity Local (`agy`)** | `agy usage --json` *(command primary-verified; exact JSON field layout pending PC capture)* -> per-group remaining + reset on Personal Pro/Ultra. | Intra-poll burn estimate; per-turn token counts (`result.usage`); reactive `wording.py:49-74`. | Workspace Team/PAYG (no 5h/7d % bars); BYOK `GEMINI_API_KEY`; GCP Vertex PAYG. |
| **Antigravity Cloud (ACP)** | Shared subscription via `agy usage --json`. | ACP omits plan quota (`antigravity-cli#1045`); 5-env concurrency cap (`resource_exhausted:`); trailing `Individual quota reached` (`is_error=False`). | Same Workspace/PAYG limits; non-Board cloud environments consuming concurrency slots. |
| **Codex Local (`app-server` & `exec`)** | `account/rateLimits/updated` push & `account/rateLimits/read` RPC *(primary-schema verified)*: `usedPercent`, `windowDurationMins`, `resetsAt`, `ordinaryUsageAllowed`, `credits`, `individualLimit`; rollout JSONL `token_count.rate_limits` *(pending PC capture)*. | Burn velocity (`pct/hr` within same window); reactive `wording.py:29-38` & `CODEX_TRY_AGAIN`. | API-key mode; plans returning `secondary: null` or `ordinaryUsageAllowed: null`. |
| **Codex Cloud (`exec --cloud --json`)** | Shared ChatGPT account via local `codex app-server` `account/rateLimits/read`. | Cloud stdout emits 0 tokens and no `rate_limits` (`docs/subscription-cloud.md:31`); per-turn attribution estimated from before/after RPC deltas. | Local `codex` missing or signed into a different account than `codex-exec`. |
| **Claude Local (`claude -p`)** | `rate_limit_event` in `stream-json` (`status`, `rateLimitType`, `resetsAt`, `utilization` *primary-SDK verified*; `unifiedWindows` *pending PC capture*). | No zero-token idle CLI probe (`statusLine` does not run in `-p`); post-reset `probation`; list-price `cost.total_cost_usd` / `usage.py` `PRICES` (diagnostic only); reactive `wording.py:21-28`. | API-key billing without spend limit; managed orgs omitting `unifiedWindows` below warning threshold. |
| **Claude Cloud (`cloud_runner.py`)** | `rate_limit_event` piggybacked on every ~45s `RemoteTrigger` `claude -p --output-format stream-json` helper call. | `BOARD_USAGE` token counts + list-price estimate (not subscription %); reactive `ACCOUNT_OUT` (`cloud_runner.py:70-73`). | Same as local Claude when `unifiedWindows` is absent. |
| **Pi (OpenRouter)** | Exact billed USD in `usage.jsonl` vs `continuity.cost_caps_usd.pi`; `GET /api/v1/key` (`limit_remaining`, `effective_budget`, `usage_*`); opt-in `GET /api/v1/credits` (`total_credits - total_usage`) *(all primary-verified)*. | `:free` model 429 `X-RateLimit-*` headers; in-flight unbilled request cost; reactive `402:`/`401:`/`404:` in `wording.py:40-47`. | Uncapped key (`limit: null`) with no management key -> enforce local `cost_caps_usd.pi` (`confidence: "budget_cap"`). |

---

## 5. Two-Threshold Throttling Controller Design (Yellow / Red)

### 5.1 State Machine, Hysteresis & Reset Handling

Each **account** (`claude`, `codex`, `antigravity`, `pi`, resolved via `continuity.account(engine)` so cloud providers share their subscription account) evaluates to one of 5 states: `green`, `yellow`, `red`, `out`, or `unknown`:

- **Thresholds with hysteresis (preventing oscillation around boundaries):**
  - **Enter YELLOW:** `effective_used_pct >= yellow_pct` (default `80%`) OR Claude `status == "allowed_warning"`.
  - **Exit YELLOW -> GREEN:** `effective_used_pct <= yellow_exit_pct` (default `75%`) OR limiting window reset verified.
  - **Enter RED:** `effective_used_pct >= red_pct` (default `97%`) OR `overageActive == True` (when `treat_overage_as_red: true`, default) OR Pi remaining USD `<= min_remaining_usd`.
  - **Exit RED -> YELLOW/GREEN:** `effective_used_pct <= red_exit_pct` (default `90%`) OR limiting window reset verified.
  - **OUT:** `effective_used_pct >= 100%` OR Claude `status == "rejected"` OR Codex `ordinaryUsageAllowed is False` / `rateLimitReachedType is not None` OR reactive `continuity.mark_out()`.
- **Multi-window rule:** `effective_used_pct = max(w.used_pct for w in active_non_expired_windows)`; the maximizing window is recorded as `limiting_window`.
- **Reset expiry & probation:** Once `now >= window.resets_at + MARGIN_SECS (90s)`, mark that window expired and do not hold the engine blocked forever: trigger one rate-limited refresh for active-probe engines (`agy`, `codex`, `openrouter`), or mark passive-only `claude` as `probation` (admits 1 normal turn/helper call to stream a fresh `rate_limit_event`). Note for Codex: per official schema, do not infer recovery if `ordinaryUsageAllowed is False` until a fresh `account/rateLimits/read` confirms `ordinaryUsageAllowed is True`.
- **Fail-open on `unknown`:** If telemetry is unavailable (`confidence == "unknown"`), treat routing as `green` and let existing reactive `continuity.py` + `limits.py` handle hard limits.

### 5.2 Code Yellow (~80% Used)

| Surface | Behavior When Account Is YELLOW | Why |
|---|---|---|
| **New work threads (default / ORCH dispatch)** | Block launch on the Yellow engine; auto-route to the first **GREEN** eligible engine in `continuity.order.work` (respecting `cloud_only`, `read_only`, `model_unavailable`, `over_cap`). If all subscription engines are Yellow, pick the Yellow subscription with the most remaining headroom (never prematurely spill onto paid Pi). | Avoids starting fresh multi-turn work on a near-full window while preserving paid-engine budget. |
| **New work threads (explicit user engine pick)** | Surface a `quotaWarning` payload without hard-blocking unless `yellow.block_explicit_user_pick: true` (default `false`). | Respects deliberate user overrides while protecting automated dispatch. |
| **New review threads (`reviews.py`)** | `reviews.review_candidates()` orders candidates as `[green_independent, green_own, yellow_independent, yellow_own, paid_pi]`. | Reviews are fresh sessions with zero handover penalty, so routing them off Yellow is free. |
| **Already-running threads & active continuations** | **Continue uninterrupted** (`yellow.allow_continuations: true` default). | Uses the 80%–97% band productively so subscription capacity isn't left wasted on the table. |
| **Decider & summaries** | Prefer Green engines over Yellow in `continuity.order.decider` (skipping Red/Out). | One-shot calls have no conversation affinity. |
| **Near-reset smart allowance** | If the *only* Yellow window is a short window (`<= 6h`) resetting within `near_reset_minutes` (default `20m`) and the weekly window is Green, flag `nearReset: true` and allow short continuations/tasks so expiring 5h capacity is utilized. | Prevents stranding 15–20% of an expiring 5h bucket. |
| **Telemetry surfacing** | Expose `remainingPct`, `usedPct`, `limitingWindow`, `resetsAt`, `resetInMins`, and `estTurnsRemaining` in `GET /api/quota`, SSE payload, and `orch.notes()`. | Gives ORCH and the user clear visibility into usable runway. |

### 5.3 Code Red (~97% Used)

**Strict invariant:** Never kill a running turn mid-flight. Execute Code Red at the **turn boundary** in `board/runs.py` immediately after the active turn completes:

1. **Durable Board DB & transcript save FIRST:**
   - Complete `usage.record_end(run_id, msg, tokens)`, `continuity.record_turn(tid, msg, eng, run_id)` (`data/transcripts/<tid>.jsonl`), and `store.save_and_push()` (SQLite `board.db` commit). Finished messages remain immutable (`board/db.py:50-82`).
2. **Eligibility check:**
   - Skip closed threads (`status == "done"`), `hold`/`held`, `adoptedPr`, or cleanly completed threads with no pending work. Reviews simply mark the engine Red for future retries/reviews.
3. **Optional bounded commit-and-push handover step (`red.handover_commit_push`, executed outside `store.lock`):**
   - **Local threads (`cloud == False`):** Run deterministic, zero-token `continuity.wip_commit(tid, t, "quota red")` (own branch in `ownbranches.of(tid)` only, never protected branches). If `red.push_local_wip: true` AND `policy.command_verdict("git push -u origin <branch>", ...)` allows it (never bypassing user push policy), execute one bounded `["git", *config.GIT_SAFE, "-C", cwd, "push", "-u", "origin", branch]` (30s timeout, never `--force`).
   - **Cloud threads (`cloud == True`):** Check `push_tracker` (`runs.py:1212`) + `ownbranches.pushed_newest(tid)`. If the turn already pushed (per `cloud.PUSH_RULE`), skip extra turns (0 tokens). Otherwise, only if `red.cloud_handover_turn: true`, writable (`not read_only`), `t.get("redPushAttemptedForRun") != run_id`, and account is `< 100%` (not `out`/`rejected`), enqueue **at most one** bounded, non-retrying turn (`handoverPushTurn=True`, `noRetry=True`, 180s timeout) instructing only `git status`, WIP commit on feature branch, `git push -u origin <branch>`, and reporting branch + SHA. Whether it succeeds or hits 100%, never loop — proceed straight to Step 4 (and if it hits 100%, `continuity.failover()` transfers with the last pushed branch rather than replaying the push prompt on the new engine).
4. **Pause on exhausted engine & automatic transfer:**
   - Mark the account `red`.
   - Pick the next eligible engine via `continuity.next_engine(t, failed=E, kind=kind, tid=tid, cloud_only=from_cloud, available_cloud=cloud_ready)` preferring `green` then `yellow` (if `red.allow_transfer_to_yellow: true`), never `red`/`out`, strictly preserving the `cloud_only` boundary (subscription cloud never falls back to paid Pi or local PC) and `read_only` boundary.
   - **If fallback engine `N` exists & `continuity.enabled()`:** Execute `continuity.proactive_handover()`: keep old session ID (`ccid`/`codex_sid`/`agy_sid`/`pi_sid`) for optional `return_due()`, clear `SIDS[N]`, update `engine`/`model`/`cloudProvider`, write `t["handoverNote"]` (goal, user messages, last 8 portable transcript turns, WIP commit SHA / pushed branch), record `movedFrom`/`failovers` (`kind: "quota_red"`), log `quota-red-handover`, emit one board-wide ORCH event per engine entering Red, and route the next queued/decided turn onto `N`.
   - **If no fallback exists (or `wait_instead(resets_at)` holds):** Pause cleanly on `E` via `limits.hold(tid, t, msg, what="quota_red", when=resets_at)` so `limits.resume_due()` resumes automatically after reset.

---

## 6. Architecture, Data Schema & Settings Contract

### 6.1 Flat Module Layout (`board/quota.py`)

Keeping new modules flat in `board/` (per `AGENTS.md`):
- **`board/quota.py`:** Pure per-engine parsers, unified `AccountQuota` state evaluator, burn-rate calculator (compatible with `board/cycle.py:266-286` `0..1` entitlement windows — never spanning a reset), lock-free single-flight active probers (`probe_agy`, `probe_codex`, `probe_openrouter`), `quota.tick` watch callback for `orch.WATCHES` (`board/app.py`), and routing helpers (`pick_work_engine`, `prefer_non_yellow`).
- **Surgical hooks:** `codex_runner.py` (`account/rateLimits/updated` + initial `read`), `cloud_runner.py` (`rate_limit_event` relay), `board/runs.py` (passive event ingestion + `codex exec` rollout tail read + turn-boundary Red handover), `board/continuity.py` (`proactive_handover` + unified `is_out`), `board/reviews.py`, `board/decider.py`, `board/orch.py`, `board/web.py` (`GET /api/quota`, Yellow dispatch gate), `board/payload.py`, and `board/runsettings.py`.

### 6.2 Normalized Snapshot Schema (`store.state["quota"][account]` & `GET /api/quota`)

```json
{
  "account": "codex",
  "level": "yellow",
  "previousLevel": "green",
  "confidence": "measured",
  "basis": "subscription_allowance",
  "source": "codex_app_server",
  "observedAt": "2026-12-16T19:40:12Z",
  "staleAfterSecs": 900,
  "stale": false,
  "planType": "plus",
  "ordinaryUsageAllowed": true,
  "overageActive": false,
  "limitingWindow": "5h",
  "effectiveUsedPct": 82.0,
  "effectiveRemainingPct": 18.0,
  "nearReset": false,
  "windows": [
    {
      "id": "5h",
      "pool": "codex",
      "durationMins": 300,
      "usedPct": 82.0,
      "remainingPct": 18.0,
      "resetsAt": "2026-12-16T22:15:00Z",
      "status": "allowed_warning",
      "expired": false
    },
    {
      "id": "7d",
      "pool": "codex",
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
    "windowId": "5h",
    "pctPerHour": 18.5,
    "estMinutesToRed": 48,
    "estTurnsRemaining": 6
  },
  "lastError": ""
}
```

### 6.3 SQLite Storage (`board/db.py`) & Scorecard Compatibility

- Persist latest per-account snapshots inside `store.state["quota"]` (stored via existing `kv` / state snapshot path so `export_json` and `rollback_json` remain lossless).
- Add one additive rolling table (pruned to 14 days) that can also project directly into Board's existing `quota` scorecard format (`board/cycle.py:266-286`, `used` in `0..1`):

```sql
CREATE TABLE IF NOT EXISTS quota_samples (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    account         TEXT    NOT NULL,          -- 'claude' | 'codex' | 'antigravity' | 'pi'
    basis           TEXT    NOT NULL,          -- 'subscription_allowance' | 'metered_usd'
    source          TEXT    NOT NULL,          -- 'claude_stream' | 'codex_app_server' | 'codex_rollout' | 'agy_usage' | 'openrouter_key' | 'local_cap'
    window_id       TEXT    NOT NULL,          -- '5h' | '7d' | 'gemini-5h' | 'daily_usd' | ...
    pool            TEXT    NOT NULL DEFAULT 'default',
    duration_mins   INTEGER,
    used_pct        REAL,                      -- 0..100 or NULL when unknown
    remaining_usd   REAL,                      -- populated for metered_usd / credits
    resets_at       TEXT,                      -- RFC 3339 UTC timestamp or NULL
    level           TEXT    NOT NULL,          -- 'green' | 'yellow' | 'red' | 'out' | 'unknown'
    observed_at     TEXT    NOT NULL           -- RFC 3339 UTC timestamp
);
CREATE INDEX IF NOT EXISTS idx_quota_samples_account_time
    ON quota_samples(account, window_id, observed_at DESC);
```

### 6.4 Settings Schema (`board-settings.json` & `board/runsettings.py`)

Ships **observe-only (`enforce: false`) by default** until live PC readings are validated:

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

## 7. Recommended Follow-Up Implementation Phases (Non-Blocking Recommendations)

*Per thread scope, these five phases are future recommendations — not outstanding work for research thread T968:*

1. **Phase 1 — Passive Telemetry Ingestion & `GET /api/quota` (small, observe-only):** Commit sanitized PC fixtures under `tests/fixtures/quota/`, add `board/quota.py` parsers + `quota_samples` table + `GET /api/quota`, forward `rate_limit_event` in `runs.py`/`cloud_runner.py` and `account/rateLimits/updated` (+ initial `read`) in `codex_runner.py`, and tail-read `~/.codex/sessions` `token_count` after `codex exec`. Ship with `enforce: false`.
2. **Phase 2 — Bounded Active Probers & Burn-Rate Watch (small):** Add lock-free `probe_agy()`, idle `probe_codex()`, and opt-in `probe_openrouter()`; wire single-flight `quota.tick` into `orch.WATCHES` with reset-expiry probation and same-window burn-rate calculation.
3. **Phase 3 — Code Yellow Controller (medium):** Enforce Yellow dispatch gating/rerouting (`web.py`, `threads.py`), review/decider preference (`reviews.py`, `decider.py`), near-reset allowance, `orch.notes()` summary, and `runsettings.py` entries with live-HTTP behavioral tests.
4. **Phase 4 — Code Red Controller & Bounded Handover (medium):** Implement turn-boundary Red handling in `runs.py` + `continuity.proactive_handover()` (durable DB/transcript save -> local `wip_commit` + policy-checked push or single guarded cloud handover push turn -> transfer along `continuity.order` or pause-until-reset) with concurrency/race tests.
5. **Phase 5 — Minimal UI & Mobile Visibility (small, requires `design-board`):** Run `design-board` (3 SVG/HTML options + owner pick) before adding compact quota runway pills to `static/` and `board-app` Settings, verified via Playwright desktop/mobile screenshots.

---

## 8. Source Citations

All external sources retrieved / verified on **16 Dec 2026**:

### Primary Official Documentation & Protocol Schemas
1. **Google Antigravity CLI `/usage` & `agy usage --json` docs:** `https://antigravity.google/docs/cli/commands/usage/` (verified verbatim via direct page retrieval).
2. **Google Antigravity Plans, Workspace & Billing reference:** Bundled `/opt/antigravity/builtin/skills/antigravity_guide/references/plans-and-billing.md` (L21–32, L97–138, L177–192) and `cli.md`.
3. **OpenAI Codex App-Server `account/rateLimits/read` JSON Schema:** `https://github.com/openai/codex/blob/main/codex-rs/app-server-protocol/schema/json/v2/GetAccountRateLimitsResponse.json` (fetched directly via GitHub API).
4. **OpenAI Codex App-Server `account/rateLimits/updated` JSON Schema:** `https://github.com/openai/codex/blob/main/codex-rs/app-server-protocol/schema/json/v2/AccountRateLimitsUpdatedNotification.json` (fetched directly via GitHub API).
5. **Anthropic Claude Agent SDK (Python) `RateLimitEvent` & `RateLimitInfo`:** `https://github.com/anthropics/claude-agent-sdk-python/blob/main/src/claude_agent_sdk/types.py` (L2041–2084, fetched directly via GitHub API).
6. **Anthropic Claude Code Status Line Docs (`rate_limits` & client-side list-price `cost.total_cost_usd`):** `https://code.claude.com/docs/en/statusline` (verified verbatim via direct page retrieval).
7. **OpenRouter Official Credit & Rate Limits Docs (`/api/v1/key`, `/api/v1/credits`, `X-RateLimit-*`):** `https://github.com/OpenRouterTeam/docs/blob/main/api_reference/limits.mdx` (fetched directly via GitHub API; mirrors `https://openrouter.ai/docs/api_reference/limits`).

### Secondary / Upstream Issue Reports (Marked Pending PC Confirmation Where Used)
8. **Antigravity ACP quota gap & `agy --print /usage --output-format json` structure:** `https://github.com/google-antigravity/antigravity-cli/issues/1045` (open issue, verified via GitHub API).
9. **Codex `usedPercent` vs remaining, single-window Pro collapse, rollout `token_count.rate_limits`, and inactive `limit_id` bucket quirk:** `https://github.com/openai/codex/issues/24080`, `#22054`, `#28879`, `#32707`, `#36432`, `#43136`, `#56370`, `#58128`, `#59690`.
10. **Claude Code `rate_limit_event` `unifiedWindows`, headless `five_hour` omission, and `/api/oauth/usage` 429 limits:** `https://github.com/anthropics/claude-code/issues/20636`, `#31021`, `#31637`, `#50518`, `#113447`; `https://github.com/pingdotgg/t3code/issues/30310`; `https://github.com/stablyai/orca/issues/35497`.

### Repository References (`osnova-gmbh/board` @ `768541c`)
- [`board/continuity.py`](../../board/continuity.py), [`board/limits.py`](../../board/limits.py), [`board/usage.py`](../../board/usage.py), [`board/tokenstats.py`](../../board/tokenstats.py), [`board/statsimport.py`](../../board/statsimport.py), [`board/cycle.py`](../../board/cycle.py), [`board/runs.py`](../../board/runs.py), [`board/reviews.py`](../../board/reviews.py), [`board/threads.py`](../../board/threads.py), [`board/cloud.py`](../../board/cloud.py), [`board/db.py`](../../board/db.py), [`board/runsettings.py`](../../board/runsettings.py)
- [`board/engines/antigravity.py`](../../board/engines/antigravity.py), [`board/engines/antigravity_cloud.py`](../../board/engines/antigravity_cloud.py), [`board/engines/codex.py`](../../board/engines/codex.py), [`board/engines/codex_cloud.py`](../../board/engines/codex_cloud.py), [`board/engines/claude.py`](../../board/engines/claude.py), [`board/engines/pi.py`](../../board/engines/pi.py), [`board/engines/wording.py`](../../board/engines/wording.py), [`board/engines/events.py`](../../board/engines/events.py), [`board/engines/caps.py`](../../board/engines/caps.py), [`board/engines/oneshot.py`](../../board/engines/oneshot.py)
- [`steer_runner.py`](../../steer_runner.py), [`codex_runner.py`](../../codex_runner.py), [`cloud_runner.py`](../../cloud_runner.py), [`codex_cloud_runner.py`](../../codex_cloud_runner.py), [`antigravity_cloud_runner.py`](../../antigravity_cloud_runner.py)
- [`docs/continuity.md`](../continuity.md), [`docs/subscription-cloud.md`](../subscription-cloud.md), [`docs/stats-evidence.md`](../stats-evidence.md), [`tests/fixtures/continuity/`](../../tests/fixtures/continuity/)

---

## Appendix A: PC Telemetry Evidence Record (Read-Only, 0 Tokens, Credential-Safe)

**Cloud environment status (`2026-12-16`):** Executed `which agy codex claude pi`, checked `/home/antigravity/.{codex,claude,pi,gemini}`, and checked environment variables in this remote Linux cloud VM -> **all four CLIs, `C:\ai\_experiments\board`, local PC session/log directories, and Board's local HTTP server (`127.0.0.1`) are unreachable from this cloud session (`[Blocked on PC access]`)**. No live PC telemetry was fabricated or simulated.

**Credential-safety audit of capture commands (completed 16 Dec 2026):**
- Removed `curl.exe -H "Authorization: Bearer $env:OPENROUTER_API_KEY"` because command-line expansion exposes the bearer token in Windows process listings/logs and raw `/api/v1/key` responses include `label` (key prefix/suffix), `organization_id`, `workspace_id`, and `creator_user_id`.
- Replaced raw `rg` / CLI dumps with allowlist-sanitized, read-only `python -I` one-liners that read env vars strictly in-process (never on argv, never printed), strip emails/account IDs/session UUIDs/org IDs/upsell banners, and never read `~/.pi/agent/auth.json` or OAuth token files.

### Local Windows Runner Capture Commands (Run in `C:\ai\_experiments\board`)

1. **Antigravity (`agy` — zero tokens, auto-update disabled, PII-stripped):**
   ```powershell
   $env:AGY_CLI_DISABLE_AUTO_UPDATE = "1"
   python -I -c "import json,re,subprocess,tempfile; p=tempfile.NamedTemporaryFile(delete=False); p.close(); v=subprocess.run(['agy','--version'],capture_output=True,text=True,timeout=15); r=subprocess.run(['agy','usage','--json','--log-file',p.name],capture_output=True,text=True,timeout=25); REDACT=re.compile(r'email|account|user|token|secret|key|auth|org|project',re.I); clean=lambda x: {k:('<redacted>' if REDACT.search(k) else clean(val)) for k,val in x.items()} if isinstance(x,dict) else ([clean(i) for i in x] if isinstance(x,list) else x); print('version:', (v.stdout or v.stderr).strip()); print('rc:', r.returncode); raw=r.stdout.strip(); print(json.dumps(clean(json.loads(raw)),indent=2) if raw.startswith('{') else (r.stderr or raw)[:400])"
   ```

2. **Codex (`codex app-server` `account/rateLimits/read` + newest rollout `token_count.rate_limits` — zero tokens, `accountId` dropped):**
   ```powershell
   python -I -c "import glob,json,os,pathlib,subprocess; v=subprocess.run(['codex','--version'],capture_output=True,text=True,timeout=15); print('version:',(v.stdout or v.stderr).strip()); p=subprocess.Popen(['codex','app-server'],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,text=True); req=lambda i,m,par:(p.stdin.write(json.dumps({'jsonrpc':'2.0','id':i,'method':m,'params':par})+'\n'),p.stdin.flush()); req(1,'initialize',{'clientInfo':{'name':'board-audit','version':'1'}}); [None for l in p.stdout if json.loads(l).get('id')==1 and 'method' not in json.loads(l) and (p.stdin.write(json.dumps({'jsonrpc':'2.0','method':'initialized'})+'\n'),p.stdin.flush(),req(2,'account/rateLimits/read',{})) and False]; res=next((json.loads(l).get('result') for l in p.stdout if json.loads(l).get('id')==2 and 'method' not in json.loads(l)),{}); p.terminate(); print('rpc:',json.dumps({k:res.get(k) for k in ('ordinaryUsageAllowed','rateLimits','rateLimitsByLimitId') if k in res},indent=2)); files=sorted(glob.glob(str(pathlib.Path.home()/'.codex'/'sessions'/'**'/'*.jsonl'),recursive=True),key=os.path.getmtime,reverse=True); rl=None
   for f in files[:10]:
     for line in reversed(open(f,encoding='utf-8',errors='replace').readlines()):
       if 'token_count' in line:
         ev=json.loads(line); pl=ev.get('payload') or {}
         if pl.get('type')=='token_count' and pl.get('rate_limits'): rl=pl['rate_limits']; break
     if rl: break
   print('rollout_rate_limits:',json.dumps(rl,indent=2))"
   ```

3. **Claude (`claude --version` + strict JSON scan of `data\logs\*.jsonl` for `rate_limit_event` — zero tokens, `session_id`/`uuid` dropped):**
   ```powershell
   python -I -c "import glob,json,os,subprocess; v=subprocess.run(['claude','--version'],capture_output=True,text=True,timeout=15); print('version:',(v.stdout or v.stderr).strip()); files=sorted(glob.glob('data/logs/*.jsonl'),key=os.path.getmtime,reverse=True); out=[]
   for f in files[:200]:
     for line in open(f,encoding='utf-8',errors='replace'):
       if 'rate_limit_event' not in line: continue
       try: ev=json.loads(line)
       except ValueError: continue
       if ev.get('type')=='rate_limit_event' and isinstance(ev.get('rate_limit_info'),dict):
         out.append(ev['rate_limit_info'])
         if len(out)>=3: break
     if len(out)>=3: break
   print('files_scanned:',min(len(files),200),'events_found:',len(out)); print(json.dumps(out,indent=2))"
   ```

4. **Pi / OpenRouter (`pi --version` + in-process `GET /api/v1/key` — key read strictly in-process, never on argv, allowlist output only):**
   ```powershell
   python -I -c "import json,os,shutil,subprocess,urllib.request; exe=shutil.which('pi'); print('pi_version:',subprocess.run([exe,'--version'],capture_output=True,text=True,timeout=15).stdout.strip() if exe else 'not found'); key=os.environ.get('OPENROUTER_API_KEY',''); print('openrouter_key_env:',bool(key)); KEEP=('limit','limit_remaining','limit_reset','include_byok_in_limit','is_free_tier','usage','usage_daily','usage_weekly','usage_monthly','free_model_daily_requests');
   if key:
     req=urllib.request.Request('https://openrouter.ai/api/v1/key',headers={'Authorization':'Bearer '+key})
     d=(json.loads(urllib.request.urlopen(req,timeout=15).read().decode()).get('data') or {})
     eb=d.get('effective_budget') if isinstance(d.get('effective_budget'),dict) else None
     safe={k:d.get(k) for k in KEEP if k in d}
     if eb: safe['effective_budget']={k:eb.get(k) for k in ('scope','limit_usd','spend_usd','remaining_usd','reset_interval','resets_at','include_byok') if k in eb}
     print(json.dumps(safe,indent=2))"
   ```

### Evidence Capture Table (To Be Populated by Local Windows Handoff Before PR #914 Merge)

| Engine | Capture Status (Cloud VM) | Observed Version & Fields (From Windows PC) | Observed Reset Windows | Unavailable Capabilities |
|---|---|---|---|---|
| **1. Antigravity (`agy`)** | **PENDING — requires local Windows runner in `C:\ai\_experiments\board`** | *(pending live PC capture)* | *(pending live PC capture)* | Unavailable with Gemini API key; no 5h/weekly countdown bars on Workspace Team/PAYG; ACP `session/prompt` omits plan quota. |
| **2. Codex (`codex`)** | **PENDING — requires local Windows runner in `C:\ai\_experiments\board`** | *(pending live PC capture)* | *(pending live PC capture)* | `codex exec --cloud --json` emits 0 tokens and no `rate_limits` frames; Pro plans may omit 5h bucket (`secondary: null`). |
| **3. Claude (`claude`)** | **PENDING — requires local Windows runner in `C:\ai\_experiments\board`** | *(pending live PC capture)* | *(pending live PC capture)* | No zero-token idle CLI probe; `statusLine` JSON does not run in headless `claude -p`; `/api/oauth/usage` is undocumented/forbidden. |
| **4. Pi / OpenRouter** | **PENDING — requires local Windows runner in `C:\ai\_experiments\board`** | *(pending live PC capture)* | *(pending live PC capture)* | `/api/v1/key` omits total account prepaid credit balance; `/api/v1/credits` returns HTTP `403` for non-admin inference keys & workspace management keys; Pi RPC omits raw HTTP headers. |
