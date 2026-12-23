# Subscription Quota Telemetry and Yellow/Red Engine Throttling

*Research of 16 Dec 2026, on `main` (`768541c`). Thread T968. Goal: establish what real subscription allowance / remaining quota Board can inspect safely across Antigravity, Codex, Claude, and Pi without violating auth/ToS or bypassing access controls, and design a two-threshold Yellow/Red throttling and handover controller.*

---

## Executive Summary

**Can Board reliably inspect real remaining subscription allowance across all 4 engines without violating ToS or scraping credentials?**

**Partially — direct, zero-credential-scraping inspection works well on Codex local and OpenRouter key budgets, while Antigravity is tier-restricted (with JSON schema unverified on this PC), Claude is passive-only during active runs with no zero-token idle CLI probe, and Cloud-to-local quota parity remains unverified until live PC capture (Appendix A):**

| Engine | Primary ToS-Safe Direct Source | Verification Grade | Real Allowance / Remaining + Reset? | Extra Token Cost | Key Caveat / Unavailable Capability |
|---|---|---|---|---|---|
| **Antigravity (`agy` + Cloud)** | `agy usage --json` (CLI `>= 1.5.22`; Board requires `>= 1.5.30` for Cloud) | Command **primary-doc verified** (`antigravity.google/docs/cli/commands/usage/`); JSON key paths & Cloud parity **secondary / unverified on this PC** | **Personal Pro/Ultra:** yes (per-group 5h & weekly remaining + reset). **Workspace Team/PAYG:** no 5h/weekly countdown bars (`unknown`). **Gemini API key:** unavailable. | **0 tokens** (subprocess) | Exact JSON field paths (`remaining_fraction`, `reset_time`) are not printed on the official docs page; ACP `session/prompt` omits plan quota (`antigravity-cli#1045`); whether Remote Agents decrement the exact same `agy usage --json` buckets is **unverified on live PC runs**; Cloud also has a separate running-environment concurrency cap (`resource_exhausted:`). |
| **Codex (`codex` + Cloud)** | 1) `account/rateLimits/updated` push in `codex app-server` (`codex_runner.py`)<br>2) `account/rateLimits/read` RPC (`GetAccountRateLimitsResponse`)<br>3) `~/.codex/sessions/**/rollout-*.jsonl` `token_count` | App-server RPC & notification **primary-schema verified** (`openai/codex` JSON Schema); rollout JSONL snake_case & Cloud bucket parity **secondary / unverified on this PC** | **Yes (local `app-server`):** `primary`/`secondary` (`usedPercent`, `windowDurationMins`, `resetsAt`), `ordinaryUsageAllowed`, `credits`, `individualLimit`, `rateLimitReachedType`, `planType`. | **0 tokens** (push & disk read free; idle RPC subprocess) | Pro tiers may omit 5h (`primary=10080m`, `secondary=null`) — always key by `windowDurationMins`. `codex exec --cloud --json` emits 0 tokens and no `rate_limits` frames (`docs/subscription-cloud.md:31`); whether Codex Cloud updates `rateLimits` / `rateLimitsByLimitId["codex"]` in real time is **unverified on live PC runs**. |
| **Claude (`claude` + Cloud)** | Passive capture of `rate_limit_event` frames emitted by local `claude -p --output-format stream-json` (`steer_runner.py`); `cloud_runner.py` `RemoteTrigger` helper forwarding is a **hypothesis pending PC verification** | `RateLimitEvent` / `RateLimitInfo` **primary-SDK verified** (`claude-agent-sdk-python`); `unifiedWindows` sub-object & Cloud helper emission **secondary / unverified on this PC** | **During/after active local runs:** `status` (`allowed` \| `allowed_warning` \| `rejected`), `rateLimitType`, `resetsAt`, `utilization` (`0..1`), plus `unifiedWindows` on newer CLIs. **Idle:** no documented zero-token CLI probe. | **0 tokens** (passive on active local runs) | `statusLine` JSON (`rate_limits.{five_hour,seven_day}.{used_percentage,resets_at}`) is **primary-doc verified** (`code.claude.com/docs/en/statusline`) but does **not** run in headless `claude -p`. `cloud_runner.py` does not currently log or verify `rate_limit_event` from its Haiku `RemoteTrigger` helper, nor is it verified whether that helper reflects remote Cloud execution quota. Never scrape OAuth tokens to call undocumented `/api/oauth/usage`. |
| **Pi (OpenRouter / multi-provider)** | 1) **Provider-confirmed:** OpenRouter `GET /api/v1/key` + optional `GET /api/v1/credits` (Account Management key or org-admin/owner personal key)<br>2) **Client-estimated local guardrail:** `usage.jsonl` (`usage.cost.total`) vs `continuity.cost_caps_usd.pi` | Local ledger **repo-verified** (estimated USD); OpenRouter endpoints **primary-doc verified** (`OpenRouterTeam/docs/api_reference/limits.mdx`) | **Provider-confirmed USD:** `limit`, `limit_remaining`, `limit_reset`, `effective_budget`, `usage_daily/weekly/monthly` via `/key`; `total_credits - total_usage` via `/credits`. **Local `usage.jsonl`:** Pi-calculated cost estimate only. | **0 tokens** (HTTPS GET, cached `>= 60s`) | `/api/v1/key` does **not** return total account balance; `/api/v1/credits` returns HTTP `403` for non-admin inference keys and workspace-scoped management keys. Pi's `usage.cost.total` is a client/adapter estimate (not a reconciled provider invoice) and can drift from OpenRouter's billed charges. If Pi uses a subscription OAuth provider (`openai-codex/*`, `anthropic/*`), map its account to `codex`/`claude`. |

**Status of PC Telemetry Capture (Important Scope Boundary):**
This thread ran in a remote Linux cloud environment without access to the user's Windows PC. None of `agy`, `codex`, `claude`, or `pi`, nor `~/.codex/sessions`, `data/logs/*.jsonl`, or `$env:OPENROUTER_API_KEY`, exist in this VM. Every claim below is explicitly tagged by verification grade, and **live PC capture of Appendix A remains required on the Windows PC** before this report can record observed PC outputs or serve as a verified fixture baseline. The five implementation phases in Section 7 are **non-blocking follow-up recommendations**, not deliverables of this research thread.

---

## 0. Verification Scope & Provenance Legend

Every technical fact in this report is classified into one of four provenance tiers:

1. **`[Repo-verified]`** — Read directly from `osnova-gmbh/board` commit `768541c` (exact file paths and line ranges cited).
2. **`[Primary-verified]`** — Fetched and verified directly in this session (16 Dec 2026) from official provider docs, generated protocol schemas, official SDK source, or bundled Antigravity reference docs (all cited in [Section 8](#8-source-citations)).
3. **`[Secondary / unverified on this PC]`** — Derived from upstream GitHub issue discussions, community captures, or architectural hypotheses (such as cloud-to-local bucket parity or `cloud_runner.py` helper `rate_limit_event` emission) where official docs do not confirm the behavior or exact JSON key hierarchy. Must be confirmed on the user's PC via Appendix A before writing parsers.
4. **`[Blocked on PC access]`** — Live CLI invocation and local log inspection on the user's Windows PC (`which agy codex claude pi` all empty in this cloud Linux VM; `/home/person/.{codex,claude,pi}` absent; `C:\...` unreachable from the cloud sandbox).

---

## 1. Four Distinct Cost/Quota Bases (Never Conflate Them)

A central requirement of reliable quota protection is separating **subscription allowance**, **API list-price spend estimates**, **Pi client-estimated local spend**, and **provider-confirmed metered USD charges**. Board already documents part of this separation in [`docs/stats-evidence.md`](../stats-evidence.md) (L70–78) and [`board/usage.py`](../../board/usage.py) (L1156–1157):

| Basis | What It Measures | Where It Applies in Board | Can Drive Yellow/Red Throttling? |
|---|---|---|---|
| **1. Subscription Allowance** *(entitlement utilization % + reset window)* | Provider-computed share consumed of an opaque rolling entitlement window (`5h`, `7d`, model-group pool), e.g., `usedPercent` / `utilization` / `1 - remaining_fraction` plus `resetsAt`. | Flat-rate subscriptions: **Claude Pro/Max/Ultra/Team**, **Codex Plus/Pro/Business**, **Antigravity Personal Pro/Ultra** (and existing `quota` metric in `board/statsimport.py:145` & `board/cycle.py:266-286`). | **Yes — authoritative (`confidence: "measured"`).** Non-linear provider weighting (model tier, thinking/effort, cache hit rate, custom-agent multipliers) means token counts **cannot** be converted into subscription % (`docs/stats-evidence.md:78`: *"No credentials or token-to-entitlement conversions"*). |
| **2. API List-Price Spend Estimates** *(diagnostic proxy only)* | Client-side token counts multiplied by public API list prices: `board/usage.py:569` (`PRICES`), `cloud_runner.py:80-81`, `board/tokenstats.py:7-8` (`knownUSD`), and Claude Code `cost.total_cost_usd` (`code.claude.com/docs/en/statusline`: *"computed client-side at list price... May differ from your actual bill"*). | Local/Cloud Claude runs, diagnostic comparisons across threads/models in `GET /api/stats/tokens`. **Not** a subscription invoice (`board/usage.py:1157`, `docs/stats-evidence.md:70-71`). | **No — never as a hard Yellow/Red trigger for subscriptions.** Useful only for relative workload ranking and (when combined with >= 2 authoritative allowance readings in the same reset window) estimating local burn velocity. |
| **3. Pi Client-Estimated Local Spend** *(local budget guardrail, not a provider invoice)* | Client/adapter-computed USD from Pi's `message_end` `usage.cost.total` (`steer_runner.py:267-271`, `board/engines/oneshot.py:34-36`), summed in `data/usage.jsonl` against `continuity.cost_caps_usd.pi.{per_thread, per_day}` (`board/continuity.py:272-307`). Because Pi calculates cost from its model-pricing catalog rather than a reconciled billing ledger, it can drift from actual OpenRouter charges (routing/provider variance, cache discounts, BYOK fees, or stale catalog prices). | **Pi local spend caps** (`paid=True` in `board/engines/caps.py:33`) when OpenRouter endpoints are unconfigured or uncapped. | **Local guardrail only (`confidence: "budget_cap"`).** Must always be labeled as estimated local spend against Board's USD cap — never reported as provider-confirmed billed USD. |
| **4. Provider-Confirmed Metered / Prepaid Charges** *(authoritative billed USD vs. cap/balance)* | Reconciled provider accounting: OpenRouter per-key `usage`, `usage_daily/weekly/monthly`, `limit_remaining`, and `effective_budget.{spend_usd, remaining_usd}` (`GET /api/v1/key`), plus opt-in account balance `total_credits - total_usage` (`GET /api/v1/credits`). | **Pi via OpenRouter** (and any future metered API backend with a documented accounting endpoint). | **Yes — authoritative (`confidence: "measured"`).** Takes precedence over Pi's client-estimated `usage.cost.total` for provider balance/limit checks; local `cost_caps_usd.pi` still acts as an additional local spend ceiling. |

**Anti-fabrication invariant:** When a provider plan has no numeric allowance bar (e.g., Antigravity Google Workspace Team/PAYG, Codex/Claude API-key mode without spend limit, or an uncapped OpenRouter key without a management key), Board must record `confidence: "unknown"` (or `"budget_cap"` for Pi's estimated local USD cap) — **never** `0% used`, **never** a guessed reset clock, and **never** a fabricated token-to-subscription-% conversion.

---

## 2. Where Board Stands Today (Codebase Baseline `[Repo-verified]`)

| Capability | Repo Location | Current Behavior | Gap for Yellow/Red Throttling |
|---|---|---|---|
| **Account outage tracking** | [`board/continuity.py`](../../board/continuity.py) (`mark_out`, `is_out`, `clear`, L233–266) | Binary `store.state["accounts"][eng] = {kind, until, at, when}`. Marks an engine **out** only *after* a run fails with a limit/quota/auth/model notice. | No utilization %, no multi-window tracking (`5h` vs `7d`), no Yellow state, no proactive Red handover. |
| **Post-failure & trailing-banner detection** | [`board/engines/wording.py`](../../board/engines/wording.py) (L20–75), [`board/continuity.py`](../../board/continuity.py) (L86–169), [`board/limits.py`](../../board/limits.py) (L41–95) | Per-engine regexes + Codex log `error`/`turn.failed` parser + Antigravity `TRAILING_SIGNATURES` (`Individual quota reached` closing with `is_error=False`; real PC fixtures in `tests/fixtures/continuity/antigravity-limit-individual*.json`). | Purely reactive — fires at 100% exhaustion after a turn is already rejected or cut off. |
| **Existing scorecard `quota` evidence metric** | [`board/statsimport.py`](../../board/statsimport.py) (L142–154), [`board/cycle.py`](../../board/cycle.py) (L266–286), [`docs/stats-evidence.md`](../stats-evidence.md) (L43, L72–78) | Accepts imported `{"metric":"quota","provider":"Claude|Codex|Gemini","pool":...,"family":...,"start":...,"reset":...,"used":0..1}` and computes elapsed burn rate within a single reset window (`cycle.py:284`). | Manual import only (`python -m board.statsimport`); not fed by live runners and not wired into routing/throttling. |
| **Token & API list-price ledger** | [`board/usage.py`](../../board/usage.py) (`TokenCount`, L599–717), [`board/tokenstats.py`](../../board/tokenstats.py) | Records per-run tokens and API list-price USD estimates in `data/usage.jsonl`. Explicitly notes *"subscription · no enforced USD tracking"* for non-Pi engines (`usage.py:1156`). | Measures token volume / list-price estimates, **not** subscription allowance. Codex Cloud reports 0 tokens (`docs/subscription-cloud.md:31`). |
| **Paid engine USD caps** | [`board/continuity.py`](../../board/continuity.py) (`spent`, `over_cap`, L269–307), [`board/engines/caps.py`](../../board/engines/caps.py) (L19, L33) | Enforces `continuity.cost_caps_usd.pi.{per_thread, per_day}` (`$5` / `$20` defaults) before starting a Pi run using Pi-estimated `usage.cost.total` summed from `usage.jsonl`. | Hard 100% cliff only; no Yellow threshold, no reconciliation against OpenRouter provider-confirmed `/api/v1/key` charges. |
| **Claude stream-json logs** | [`steer_runner.py`](../../board/runners/steer_runner.py) (`ClaudeAdapter.on_line`, L137–170), [`cloud_runner.py`](../../board/runners/cloud_runner.py) (`remote`, L199–233), [`board/runs.py`](../../board/runs.py) (L1198–1310) | `steer_runner.py` already writes every Claude `stream-json` line verbatim into `data/logs/<tid>-<run>.jsonl`; `cloud_runner.py` spawns a `claude -p --output-format stream-json` Haiku helper (`remote()`) and discards non-`result`/non-`RemoteTrigger` lines. | Neither parses `type == "rate_limit_event"`; `board/engines/events.py` ignores it; `cloud_runner.py` does not log raw helper frames or confirm whether `RemoteTrigger` emits subscription quota events. |
| **Codex app-server & rollout logs** | [`codex_runner.py`](../../board/runners/codex_runner.py) (`read_messages`, L396–479), [`board/usage.py`](../../board/usage.py) (`codex_reported`, L541–564) | `codex_runner.py` runs `codex app-server` JSON-RPC; `usage.py` reads `~/.codex/sessions` JSONL for `turn_context`; `Codex.set_title` (`board/engines/codex.py:71-114`) already demonstrates bounded one-shot `app-server` RPC. | `codex_runner.py` ignores `account/rateLimits/updated` and never calls `account/rateLimits/read`; `codex_reported()` ignores `event_msg` `token_count`. |
| **Antigravity CLI & Cloud** | [`board/engines/antigravity.py`](../../board/engines/antigravity.py), [`board/engines/antigravity_cloud.py`](../../board/engines/antigravity_cloud.py) (L17–28), [`antigravity_cloud_runner.py`](../../board/runners/antigravity_cloud_runner.py) | Enforces `agy >= 1.5.30` for Cloud; reads `transcript_full.jsonl` for model/effort (`usage.py:513-538`). | Never calls `agy usage --json`. |
| **Work & review routing** | [`board/threads.py`](../../board/threads.py) (L451–516), [`board/web.py`](../../board/web.py) (L1930–2005), [`board/reviews.py`](../../board/reviews.py) (L72–145) | Work threads default to `agents.threads_engine()`; reviews skip `continuity.is_out(e)` and prefer independent subscription engines before paid Pi (using `matrix` or hash-indexing over `independent`). | No quota-pressure awareness (Yellow/Red); `reviewer_engine()` does not exclude Yellow engines before matrix/hash selection. |
| **Handover, WIP commit & DB persistence** | [`board/continuity.py`](../../board/continuity.py) (`wip_commit`, `record_turn`, `handover_note`, `failover`, L428–682), [`board/store.py`](../../board/store.py) (`save_and_push`, `flush`, `is_committed_finished`, `save_fault_view`), [`board/db.py`](../../board/db.py), [`board/cloud.py`](../../board/cloud.py) (`PUSH_RULE`, L460–462) | Durable SQLite `board.db` (coalesced async saves via `store.background = True` unless `store.flush(cache=False)` is called explicitly), portable transcripts (`data/transcripts/<tid>.jsonl`), local `wip_commit` on `ownbranches.of(tid)`, cloud `PUSH_RULE`, and `cloud_only` failover safety boundary. | `failover()` runs only on post-error failures; `save_and_push()` is asynchronous when `store.background=True`; `wip_commit()` does not check `read_only` or commit/push policy; local `wip_commit` does not push; cloud handover has no turn-boundary Red check. |

---

## 3. Per-Engine Quota Telemetry Investigation

Each engine is analyzed across: (i) CLI status commands, (ii) local config/usage caches, (iii) JSONL / stream-json / RPC events, (iv) HTTP/provider headers & documented endpoints, (v) local vs. cloud parity, and (vi) Auth/ToS boundaries.

### 3.1 Antigravity (`agy` CLI & Antigravity Cloud / ACP)

- **CLI status command — `[Primary-verified]` (`https://antigravity.google/docs/cli/commands/usage/`, retrieved 16 Dec 2026):**
  - Verbatim from Google's official Antigravity CLI docs:
    > *"In Antigravity CLI v1.5.22 and later, run `agy usage` to check your quota without starting an interactive session. It prints one row per quota limit, showing the model group, the limit, how much is left (a percentage or a count), and when it resets: `agy usage`. For scripts, add `--json` or `--output-format` (`text`, `json`, or `stream-json`): `agy usage --json`. This produces the same output as `agy -p "/usage"`. The `agy usage` command isn't available when you sign in with a Gemini API key. Check your key's usage in Google AI Studio instead."*
  - Board already requires `agy >= 1.5.30` for Remote Agents (`board/engines/antigravity_cloud.py:26`).
  - **What is `[Secondary / unverified on this PC]`:** The official docs page does **not** publish the exact JSON key names. Upstream issue `google-antigravity/antigravity-cli#1045` and community captures report `command.data.groups[].buckets[]` with `{id, window, remaining_fraction, reset_time}` (where `remaining_fraction` is `0.0..1.0` *remaining*, i.e., `used_pct = (1.0 - remaining_fraction) * 100`, and untouched buckets may emit `"1970-01-01T00:00:00Z"`). **Exact JSON keys must be confirmed on the user's PC via Appendix A before implementing the parser.**
  - **Invocation guardrails:** Set `AGY_CLI_DISABLE_AUTO_UPDATE=1`, pass `--log-file <temp_path>` inside a `tempfile.TemporaryDirectory()` that is always deleted on exit, bound timeout to `20s`, and **never** invoke `/credits` unconditionally (fails when consumer AI credits are absent and is invalid for Workspace accounts).
- **Plan-tier constraints — `[Primary-verified]` (bundled `antigravity_guide/references/plans-and-billing.md`):**
  - **Personal Google Accounts (AI Pro / AI Ultra):** Per-user 5-hour and weekly quotas per model group (Free / AI Plus: weekly only). Optional Google One AI credit overages (`useG1Credits` in `~/.gemini/antigravity-cli/settings.json`).
  - **Google Workspace Team Standard / Team Premium / Workspace PAYG:** Consumer 5-hour and weekly reset buckets **do not apply** (`plans-and-billing.md:101-112`). `/usage` displays an informational Team quota or Workspace AI Credits summary rather than countdown bars — Board must treat non-numeric responses as `confidence: "unknown"`.
  - **BYOK (`modelProvider: "gemini"` + `GEMINI_API_KEY`) and GCP Vertex PAYG:** `agy usage` is unavailable; usage is billed per token in AI Studio / Cloud Billing.
- **Stream-JSON, ACP & Cloud parity — `[Repo-verified]` + `[Secondary / unverified on this PC]`:**
  - Local `agy --output-format stream-json` (`steer_runner.py:422-437`) emits per-turn token counts (`input_tokens`, `cache_read_tokens`, `output_tokens`, `thinking_tokens`), **not** plan quota %.
  - Antigravity Cloud ACP (`antigravity_cloud_runner.py:314-317`) returns `usage` (`inputTokens`, `outputTokens`, `cachedReadTokens`), **not** plan quota (open upstream request `google-antigravity/antigravity-cli#1045`). While Remote Agents run under the signed-in Google subscription (`docs/subscription-cloud.md:3`), **neither official docs nor live tests here confirm whether Remote Agent usage decrements the same `agy usage --json` buckets or updates them in real time** — treat Antigravity Cloud quota reflection in `agy usage --json` as `[Secondary / unverified on this PC]` until verified by a before/after cloud run on the PC.
  - **Separate Cloud concurrency cap `[Repo-verified]`:** `docs/subscription-cloud.md:63` and `antigravity_cloud_runner.py:120-121` confirm a running-environment concurrency limit (observed as 5 environments -> `resource_exhausted:`). Track this separately from token/model quota so an environment cap does not mark Antigravity Red for local threads.
  - **Local files:** `~/.gemini/antigravity-cli/brain/<sid>/.system_generated/logs/transcript_full.jsonl` (`board/engines/antigravity.py:106-112`) holds model/turn transcripts, not quota bars. Internal SQLite conversation DBs are undocumented and must not be parsed.
- **Auth / ToS safety boundary:**
  - **Allowed:** Official `agy usage --json` CLI subcommand + per-turn tokens + reactive `wording.py:49-74` (including `TRAILING_SIGNATURES` verified against real 15 Dec 2026 ACP runs in `tests/fixtures/continuity/antigravity-limit-individual*.json`).
  - **Forbidden:** Calling internal Google RPCs (`cloudcode-pa.googleapis.com` / `v1internal:retrieveUserQuotaSummary`) directly, extracting OS keyring tokens, or proxying/MITM-ing `agy` traffic (flagged as ToS violation on Google AI Developers Forum).

---

### 3.2 Codex (`codex` CLI, `codex app-server`, & Codex Cloud)

- **Official `codex app-server` JSON-RPC schema — `[Primary-verified]` (`openai/codex` `GetAccountRateLimitsResponse.json` & `AccountRateLimitsUpdatedNotification.json`, fetched 16 Dec 2026):**
  Board already runs `codex app-server` in [`codex_runner.py`](../../board/runners/codex_runner.py) and one-shot `app-server` calls in `Codex.set_title` (`board/engines/codex.py:71-114`). Two official protocol surfaces exist:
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
- **Codex Cloud (`exec --cloud --json`) — `[Repo-verified]` + `[Secondary / unverified on this PC]`:**
  - `docs/subscription-cloud.md:31` verifies that live `codex exec --cloud --json` emits commentary and final answers only, reports `0` tokens, and omits `rate_limits` frames.
  - **Unverified cloud-bucket assumption:** While Codex Cloud uses the signed-in ChatGPT account (`docs/subscription-cloud.md:3,21`), **neither the app-server schema nor live tests here verify whether Codex Cloud consumption updates `rateLimits` / `rateLimitsByLimitId["codex"]` in real time or uses a separate cloud bucket/limit ID**. Until verified by a before/after `account/rateLimits/read` check around a live Codex Cloud turn on the PC, Codex Cloud has **no directly verified in-stream quota telemetry** and relies on reactive `wording.py` plus local account reads as a **shared-account hypothesis**.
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
- **Local streaming vs. Claude Cloud (`cloud_runner.py`) — `[Repo-verified]` + `[Secondary / unverified on this PC]`:**
  - Local `steer_runner.py` (`board/engines/claude.py:191`) already runs `claude -p --output-format stream-json --verbose` and writes every frame to `data/logs/<tid>-<run>.jsonl`.
  - [`cloud_runner.py`](../../board/runners/cloud_runner.py) (`remote()`, L199–233) spawns a local `claude -p ... --model claude-haiku-5-5 --output-format stream-json --verbose` helper for `RemoteTrigger` calls, but **currently discards all non-`result`/non-`RemoteTrigger` lines** and does **not** persist raw helper stdout to `data/logs/`. Whether `remote()`'s Haiku helper actually emits `rate_limit_event` frames on every poll — and whether those frames reflect remote Claude Cloud execution consumption — is an **unverified hypothesis (`[Secondary / unverified on this PC]`)**, not an observed telemetry channel today.
  - Note: one-shot `Claude.ask()` (`board/engines/claude.py:81-84`) currently passes `--output-format json` (returning only the final `result` object, omitting `rate_limit_event`).
- **Official `statusLine` JSON & unavailable headless capabilities — `[Primary-verified]` (`https://code.claude.com/docs/en/statusline`, retrieved 16 Dec 2026):**
  - Claude Code's interactive `statusLine` officially documents `rate_limits.five_hour.{used_percentage (0..100), resets_at}`, `rate_limits.seven_day.{used_percentage, resets_at}`, and gateway `rate_limits.spend_limit.{used_percentage, resets_at, used_usd, limit_usd, period}` (noting `used_usd` is a token-derived estimate and `cost.total_cost_usd` is a client-side list-price estimate).
  - **Unavailable in Board's headless path:** `claude -p` does **not** run `statusLine` scripts, and Claude Code provides **no documented zero-token standalone CLI command** to poll remaining subscription quota while idle (`get_usage` control requests return `rate_limits: null` on headless/managed setups per `t3code#30310`; sending dummy prompts burns quota and must never be polled). When `resetsAt` passes while idle, Board moves the expired window to `probation` so the next real turn refreshes it.
- **Auth / ToS safety boundary:**
  - **Allowed:** Capturing `rate_limit_event` from `claude -p --output-format stream-json` (local `steer_runner.py`, and `cloud_runner.py` only if PC capture confirms emission), optional user-installed interactive `statusLine` mirror file, and reactive `wording.py:21-28`.
  - **Forbidden:** Reading `~/.claude/.credentials.json` or OS Keychain OAuth tokens to poll Anthropic's undocumented `GET https://api.anthropic.com/api/oauth/usage` (bypasses CLI auth ownership, hits aggressive ~5-req/token HTTP 429 limits per `claude-code#31021` & `#31637`, and fails on `setup-token` logins per `orca#35497`).

---

### 3.4 Pi (`@mariozechner/pi-coding-agent` / OpenRouter & Multi-Provider)

- **Documented OpenRouter provider-confirmed endpoints — `[Primary-verified]` (`OpenRouterTeam/docs/api_reference/limits.mdx`, fetched 16 Dec 2026):**
  1. **`GET https://openrouter.ai/api/v1/key`** *(any standard API key; `$1 USD = 1 credit`; **provider-confirmed charges & key limits**)*:
     - Returns `data.limit` (per-key USD cap or `null`), `data.limit_remaining` (USD remaining in the active `limit_reset` window: `"daily" | "weekly" | "monthly" | null`), `data.budgets`, `data.effective_budget` (`{scope, limit_usd, spend_usd, remaining_usd, reset_interval, resets_at, include_byok}`), `data.usage`, `data.usage_daily`, `data.usage_weekly`, `data.usage_monthly`, `data.byok_usage*`, `data.is_free_tier`, and `data.free_model_daily_requests`.
     - **Explicitly unavailable here:** Does **not** return total account credit balance (`limits.mdx` table).
  2. **`GET https://openrouter.ai/api/v1/credits`** *(requires Account-level Management API key OR org-admin/owner-created personal key; returns HTTP `403` for workspace-scoped management keys and non-admin inference keys; **provider-confirmed account balance**)*:
     - Returns `data.total_credits` and `data.total_usage` -> exact account remaining balance `total_credits - total_usage` in USD. Strictly opt-in via a dedicated env var (never stored in `state.json` or logs).
- **Local client-estimated spend ledger (distinct from provider-confirmed charges) — `[Repo-verified]`:**
  - `steer_runner.py:260-273` (`PiAdapter._usage`) and `board/engines/oneshot.py:34-36` parse Pi's `message_end` `usage.cost.total` into `data/usage.jsonl`, and `board/continuity.py:272-307` (`spent`, `over_cap`) enforces `continuity.cost_caps_usd.pi.{per_thread, per_day}` (`$5` / `$20` defaults).
  - **Important basis distinction:** Pi's `usage.cost.total` is **client/adapter-estimated USD** (computed by Pi's model-pricing catalog from token counts) — **not** a provider-confirmed billing ledger. It can diverge from actual OpenRouter charges when upstream routing selects different providers, cache read/write discounts apply, BYOK surcharges occur, or catalog prices lag.
  - **Precedence & labeling rule for Pi:**
    - Report OpenRouter `/api/v1/key` (`usage_daily`, `limit_remaining`, `effective_budget`) and opt-in `/api/v1/credits` with `basis: "metered_usd_confirmed"`, `confidence: "measured"`.
    - Report local `usage.jsonl` vs `continuity.cost_caps_usd.pi` separately with `basis: "local_cost_estimate"`, `confidence: "budget_cap"`.
    - For Yellow/Red gating on Pi, take the **most constraining utilization** across confirmed provider caps (`effective_budget` / `limit_remaining` / opt-in account balance floor) and local `continuity.cost_caps_usd.pi` — while keeping both numbers visibly separate in `/api/quota` so estimated local spend is never mistaken for provider-confirmed charges.
- **HTTP headers & non-OpenRouter Pi providers:**
  - OpenRouter emits `X-RateLimit-*` only on `:free`-model and key-management 429 responses (not paid inference balance), and Pi's `--mode rpc` does not surface raw HTTP headers.
  - If `config.pi_model()` routes through a subscription OAuth provider (`openai-codex/*`, `anthropic/*`), map that provider to the corresponding subscription account (`codex`/`claude`) rather than scraping `~/.pi/agent/auth.json` tokens.

---

## 4. Directly Measurable vs. Reactive / Estimated Matrix

| Engine & Mode | (a) Directly Measurable Allowance / Budget (Authoritative) | (b) Reactive / Estimated / Unverified | Honest-Unknown Cases |
|---|---|---|---|
| **Antigravity Local (`agy`)** | `agy usage --json` *(command primary-verified; exact JSON field layout pending PC capture)* -> per-group remaining + reset on Personal Pro/Ultra. | Intra-poll burn estimate; per-turn token counts (`result.usage`); reactive `wording.py:49-74`. | Workspace Team/PAYG (no 5h/7d % bars); BYOK `GEMINI_API_KEY`; GCP Vertex PAYG. |
| **Antigravity Cloud (ACP)** | *(None directly verified in ACP stream; `agy usage --json` cloud reflection is unverified.)* | **Unverified hypothesis:** whether Remote Agents decrement local `agy usage --json` buckets in real time. **Verified reactive/omitted:** ACP omits plan quota (`antigravity-cli#1045`); 5-env concurrency cap (`resource_exhausted:`); trailing `Individual quota reached` (`is_error=False`). | Same Workspace/PAYG limits; non-Board cloud environments consuming concurrency slots; cloud-vs-local bucket split until live PC check. |
| **Codex Local (`app-server` & `exec`)** | `account/rateLimits/updated` push & `account/rateLimits/read` RPC *(primary-schema verified)*: `usedPercent`, `windowDurationMins`, `resetsAt`, `ordinaryUsageAllowed`, `credits`, `individualLimit`; rollout JSONL `token_count.rate_limits` *(pending PC capture)*. | Burn velocity (`pct/hr` within same window); reactive `wording.py:29-38` & `CODEX_TRY_AGAIN`. | API-key mode; plans returning `secondary: null` or `ordinaryUsageAllowed: null`. |
| **Codex Cloud (`exec --cloud --json`)** | *(None in cloud stream: `docs/subscription-cloud.md:31` verifies 0 tokens and no `rate_limits` frames.)* | **Unverified hypothesis:** whether local `codex app-server` `account/rateLimits/read` reflects Codex Cloud turns under `"codex"` or another `limitId` in real time. Reactive `wording.py` / error notices only until verified on live PC runs. | Local `codex` missing, signed into a different account than `codex-exec`, or separate cloud quota bucket. |
| **Claude Local (`claude -p`)** | `rate_limit_event` in `stream-json` during active runs (`status`, `rateLimitType`, `resetsAt`, `utilization` *primary-SDK verified*; `unifiedWindows` *pending PC capture*). | No zero-token idle CLI probe (`statusLine` does not run in `-p`); post-reset `probation`; list-price `cost.total_cost_usd` / `usage.py` `PRICES` (diagnostic only); reactive `wording.py:21-28`. | API-key billing without spend limit; idle periods before first turn; managed orgs omitting `unifiedWindows` below warning threshold. |
| **Claude Cloud (`cloud_runner.py`)** | *(None directly verified today: `cloud_runner.py` currently discards non-`result`/non-`RemoteTrigger` lines from `remote()`.)* | **Unverified hypothesis:** whether the local Haiku `RemoteTrigger` `claude -p --output-format stream-json` helper emits `rate_limit_event` reflecting remote Cloud usage. **Verified today:** `BOARD_USAGE` token counts + list-price estimate (not subscription %) and reactive `ACCOUNT_OUT` (`cloud_runner.py:70-73`). | Same as local Claude, plus unverified remote-to-local quota coupling until live PC verification. |
| **Pi (OpenRouter)** | **Provider-confirmed USD:** OpenRouter `GET /api/v1/key` (`limit_remaining`, `effective_budget`, `usage_*`) and opt-in `GET /api/v1/credits` (`total_credits - total_usage`) *(primary-verified)*. | **Client-estimated local ledger:** Pi `usage.cost.total` in `data/usage.jsonl` vs `continuity.cost_caps_usd.pi` (`confidence: "budget_cap"`, not a provider invoice); `:free` model 429 `X-RateLimit-*` headers; in-flight unbilled request cost; reactive `402:`/`401:`/`404:` in `wording.py:40-47`. | Uncapped key (`limit: null`) with no management key -> enforce local `cost_caps_usd.pi` (`confidence: "budget_cap"`) without claiming confirmed account balance. |

---

## 5. Two-Threshold Throttling Controller Design (Yellow / Red)

### 5.1 State Machine, Hysteresis, Stale Telemetry & Reset Handling

Each **account** (`claude`, `codex`, `antigravity`, `pi`, resolved via `continuity.account(engine)` so cloud providers share their subscription account where applicable) evaluates to one of 5 states: `green`, `yellow`, `red`, `out`, or `unknown`:

- **Thresholds with hysteresis (preventing oscillation around boundaries):**
  - **Enter YELLOW:** `effective_used_pct >= yellow_pct` (default `80%`) OR Claude `status == "allowed_warning"`.
  - **Exit YELLOW -> GREEN:** `effective_used_pct <= yellow_exit_pct` (default `75%`) OR limiting window reset verified.
  - **Enter RED:** `effective_used_pct >= red_pct` (default `97%`) OR `overageActive == True` (when `treat_overage_as_red: true`, default) OR Pi confirmed remaining USD `<= min_remaining_usd`.
  - **Exit RED -> YELLOW/GREEN:** `effective_used_pct <= red_exit_pct` (default `90%`) OR limiting window reset verified.
  - **OUT:** `effective_used_pct >= 100%` OR Claude `status == "rejected"` OR Codex `ordinaryUsageAllowed is False` / `rateLimitReachedType is not None` OR reactive `continuity.mark_out()`.
- **Multi-window rule:** `effective_used_pct = max(w.used_pct for w in active_non_expired_windows)`; the maximizing window is recorded as `limiting_window`.
- **Stale telemetry & probe-failure policy:**
  - **Freshness TTL (`staleAfterSecs`):** Active-probe engines (`codex_app_server`, `agy_usage`, `openrouter_key`) default to `staleAfterSecs = 900` (15m) idle / `300` (5m) while a run is active on that account. Passive-only `claude_stream` marks `stale = true` after `staleAfterSecs = 1800` (30m) without a new `rate_limit_event`, or immediately once `now >= window.resets_at + MARGIN_SECS (90s)`.
  - **Never trigger new Code Red / handover from stale data:** If `stale == true`, suppress new proactive Red transfers until a fresh sample confirms `>= red_pct` (preventing false handovers on stale pre-reset readings or paused probes).
  - **Never clear hard `out` on staleness or probe failure:** Keep `out` until either `resets_at + MARGIN_SECS` passes or a fresh probe confirms recovery (and for Codex, per official schema, `ordinaryUsageAllowed is True`).
  - **Active-prober refresh & backoff:** When an active-probe snapshot is stale, run one single-flight bounded refresh before routing decisions. On probe error/timeout, record `lastError` and increment `consecutiveFailures` with exponential backoff (`60s -> 300s -> 900s`). After `>= 3` consecutive probe failures, degrade `confidence` to `"stale"` (or `"unknown"` if `resets_at` has passed), fail open to routing with reactive `continuity.py` + `limits.py` intact, and surface a telemetry-health warning in `GET /api/quota`.
  - **Passive-only `claude` staleness:** While `stale == true` and `now < resets_at`, preserve an observed `yellow` exclusion conservatively (do not downgrade `yellow -> green` before reset without fresh evidence), while suppressing new Red transfers until a fresh `rate_limit_event` arrives.
  - **Reset expiry & probation:** Once `now >= window.resets_at + MARGIN_SECS (90s)`, mark that window expired and never hold the engine blocked indefinitely: trigger one rate-limited refresh for active-probe engines, or move passive-only `claude` into `probation` (admitting 1 normal turn to stream a fresh `rate_limit_event`).
  - **Burn-rate suppression:** Never compute or extrapolate `estMinutesToRed` / `estTurnsRemaining` from stale snapshots or across a reset boundary (`docs/stats-evidence.md:74-76`).
- **Fail-open on `unknown`:** If telemetry is unavailable (`confidence == "unknown"`), treat routing as `green` and let existing reactive `continuity.py` + `limits.py` handle hard limits.

### 5.2 Code Yellow (~80% Used — Strict Exclusion for New Work & Reviews)

When `quota.enforce: true`, Code Yellow **strictly excludes** the Yellow account from new work launches and routes new reviews to non-Yellow engines while allowing already-running work threads to finish:

| Surface | Behavior When Account Is YELLOW | Why |
|---|---|---|
| **New work threads (default / ORCH / automated dispatch)** | **Strictly block launch on the Yellow engine** (`yellow.block_new_work: true`). Auto-route to the first **GREEN** eligible engine in `continuity.order.work` (respecting `cloud_only`, `read_only`, `model_unavailable`, `over_cap`). If **no** Green eligible engine exists (all eligible engines are Yellow/Red/Out), **block and hold/defer launch** (`deferred: "quota_yellow"`, returning `resetInMins` and earliest recovery time) rather than silently launching new work on a Yellow engine or spilling subscription work onto paid Pi. | Enforces the hard Yellow new-work exclusion while protecting paid-engine caps. |
| **New work threads (explicit user engine pick)** | When `enforce: true` and `yellow.block_new_work: true`, **reject by default** with structured `quotaBlocked` + `quotaWarning` (`remainingPct`, `resetInMins`, suggested Green engine), requiring an explicit per-request override (`forceYellow: true`) to bypass (`yellow.allow_explicit_user_override: true` default; never silent pass-through). | Enforces Yellow exclusion consistently while still permitting deliberate, explicit user overrides. |
| **New review threads (`board/reviews.py`)** | Filter **out** Yellow (alongside Red/Out) engines **before** both `review_routing.matrix` lookup and hash selection (`independent[index]` in `board/reviews.py:125-144`), so neither matrix pinning nor modulo indexing can ever select a Yellow engine while any non-Yellow engine is available. Candidate pass order: (1) non-Yellow independent subscription engines, (2) non-Yellow own subscription engine (only if no non-Yellow independent exists), (3) non-Yellow paid Pi only if `not cloud_only and not visual` and `yellow.spill_reviews_to_paid_pi: true` (default `false`). If **zero** non-Yellow eligible engines exist, **defer/park** the review until the earliest `resetsAt` (`hold: "quota_yellow"`) rather than launching on Yellow. | Reviews are fresh sessions with zero handover penalty; excluding Yellow before matrix/hash selection guarantees non-Yellow routing. |
| **Already-running threads & active continuations** | **Continue uninterrupted** (`yellow.allow_continuations: true` default). | Uses the 80%–97% band productively so remaining subscription capacity isn't left stranded. |
| **Decider & summaries** | Exclude Yellow in `continuity.order.decider` whenever any Green engine is available (never Red/Out). | One-shot calls have no conversation affinity. |
| **Near-reset continuation headroom** | If the *only* Yellow window is a short window (`<= 6h`) resetting within `near_reset_minutes` (default `20m`) and the weekly window is Green, flag `nearReset: true` in telemetry to inform ORCH/UI that active continuations have an imminent reset; **never** relax the Yellow exclusion for new work or new reviews. | Surfaces expiring 5h capacity without weakening Yellow new-work/review exclusions. |
| **Telemetry surfacing** | Expose `remainingPct`, `usedPct`, `limitingWindow`, `resetsAt`, `resetInMins`, `stale`, and `estTurnsRemaining` in `GET /api/quota`, SSE payload, and `orch.notes()`. | Gives ORCH and the user clear visibility into usable runway. |

### 5.3 Code Red (~97% Used — Confirmed Persistence & Read-Only-Safe Handover)

**Strict invariants:** (a) Never kill a running turn mid-flight; execute Code Red at the **turn boundary** in `board/runs.py` immediately after the active turn completes. (b) **Never transfer a thread until SQLite `board.db` and transcript persistence are synchronously confirmed.** (c) **Never run WIP commits or pushes on read-only threads or without policy authorization.**

1. **Confirmed synchronous SQLite DB & transcript persistence FIRST (blocking gate):**
   - Complete `usage.record_end(run_id, msg, tokens)` and `continuity.record_turn(tid, msg, eng, run_id)` (append, `flush()`, and `os.fsync()` on `data/transcripts/<tid>.jsonl`, returning explicit `bool` success rather than swallowing `OSError`).
   - Because `store.save_and_push()` only sets `_dirty.set()` asynchronously when `store.background = True` (`board/store.py:418-427`), call `store.save_and_push()` followed by an explicit synchronous **`store.flush(cache=False)`** outside `store.lock` (serialized by `store._disk`, `board/store.py:694-732`).
   - Verify **all three** before proceeding to Steps 2–4:
     1. `store.is_committed_finished(msg)` (`board/store.py:138-143`) is `True` (or `SqliteBoardStore.read_message_row()` confirms the finished message row is committed in `board.db`),
     2. `store.save_fault_view()` (`board/store.py:685-688`) reports no active transient or `finished_message_conflict` fault for this thread/message, and
     3. `continuity.record_turn()` succeeded.
   - **Fail-closed on unconfirmed persistence:** If SQLite commit confirmation or transcript durability fails, **abort Red transfer**, keep the thread paused in place (`limits.hold(tid, t, msg, what="quota_red_save_pending")`), and surface the save fault to ORCH/UI so conversation state is never lost across engines.
2. **Eligibility check:**
   - Skip closed threads (`status == "done"`), `hold`/`held`, `adoptedPr`, or cleanly completed threads with no pending work. Reviews simply mark the engine Red for future retries/reviews.
3. **Optional bounded commit-and-push handover step (`red.handover_commit_push`, executed outside `store.lock`, strictly forbidden for read-only threads):**
   - **Mandatory writability & policy precheck (applies to BOTH local and cloud threads):** Skip Step 3 entirely and proceed straight to Step 4 if **any** of the following hold:
     - Thread is read-only (`t.get("read_only")`, `t.get("readOnly")`, or `msg.get("read_only")`),
     - Thread/message is a review, probe, or read-only audit (`msg.get("review")`, `t.get("reviewThread")`, `t.get("kind") in ("review", "probe")`),
     - Current branch is protected (`continuity.PROTECTED`) or not owned by the thread (`branch not in ownbranches.of(tid)` for local threads).
   - **Local writable threads (`cloud == False`):** Verify `policy.command_verdict("git commit ...", ...)` allows committing before calling `continuity.wip_commit(tid, t, "quota red")` (zero-token, deterministic, own branch only). Only if `red.push_local_wip: true` AND `policy.command_verdict("git push -u origin <branch>", ...)` explicitly allows pushing (never bypassing user push policy or `--force`), execute one bounded `["git", *config.GIT_SAFE, "-C", cwd, "push", "-u", "origin", branch]` (30s timeout). If policy disallows commit or push, skip cleanly without error and record `"wip_commit_skipped_by_policy"` in the handover note.
   - **Cloud writable threads (`cloud == True`):** Check `push_tracker` (`runs.py:1212`) + `ownbranches.pushed_newest(tid)`. If the turn already pushed (per `cloud.PUSH_RULE`), skip extra turns (0 tokens). Otherwise, only if `red.cloud_handover_turn: true`, writable (passed precheck above), `t.get("redPushAttemptedForRun") != run_id`, and account is `< 100%` (not `out`/`rejected`), enqueue **at most one** bounded, non-retrying turn (`handoverPushTurn=True`, `noRetry=True`, 180s timeout) instructing only `git status`, WIP commit on feature branch, `git push -u origin <branch>`, and reporting branch + SHA. Whether it succeeds or hits 100%, never loop — proceed straight to Step 4 (and if it hits 100%, `continuity.failover()` transfers with the last pushed branch rather than replaying the push prompt on the new engine).
4. **Pause on exhausted engine & automatic transfer:**
   - Mark the account `red`.
   - Pick the next eligible engine via `continuity.next_engine(t, failed=E, kind=kind, tid=tid, cloud_only=from_cloud, available_cloud=cloud_ready)` preferring `green` then `yellow` (only if `red.allow_transfer_to_yellow: true`), never `red`/`out`, strictly preserving the `cloud_only` boundary (subscription cloud never falls back to paid Pi or local PC) and `read_only` boundary.
   - **If fallback engine `N` exists & `continuity.enabled()`:** Execute `continuity.proactive_handover()`: keep old session ID (`ccid`/`codex_sid`/`agy_sid`/`pi_sid`) for optional `return_due()`, clear `SIDS[N]`, update `engine`/`model`/`cloudProvider`, write `t["handoverNote"]` (goal, user messages, last 8 portable transcript turns, WIP commit SHA / pushed branch, or explicit read-only / no-WIP note), record `movedFrom`/`failovers` (`kind: "quota_red"`), log `quota-red-handover`, confirm synchronous `store.flush(cache=False)` of the handover mutation, emit one board-wide ORCH event per engine entering Red, and route the next queued/decided turn onto `N`.
   - **If no fallback exists (or `wait_instead(resets_at)` holds):** Pause cleanly on `E` via `limits.hold(tid, t, msg, what="quota_red", when=resets_at)` so `limits.resume_due()` resumes automatically after reset.

---

## 6. Architecture, Data Schema & Settings Contract

### 6.1 Flat Module Layout (`board/quota.py`)

Keeping new modules flat in `board/` (per `AGENTS.md`):
- **`board/quota.py`:** Pure per-engine parsers, unified `AccountQuota` state evaluator with staleness & backoff tracking, burn-rate calculator (compatible with `board/cycle.py:266-286` `0..1` entitlement windows — never spanning a reset or using stale samples), lock-free single-flight active probers (`probe_agy`, `probe_codex`, `probe_openrouter`), `quota.tick` watch callback for `orch.WATCHES` (`board/app.py`), and routing helpers (`pick_work_engine`, `exclude_yellow`).
- **Surgical hooks:** `codex_runner.py` (`account/rateLimits/updated` + initial `read`), `cloud_runner.py` (optional `rate_limit_event` relay only after PC capture confirms emission), `board/runs.py` (passive event ingestion + `codex exec` rollout tail read + turn-boundary Red handover with synchronous `store.flush(cache=False)` confirmation), `board/continuity.py` (`proactive_handover` + read-only guard on `wip_commit` + unified `is_out`), `board/reviews.py` (pre-matrix/pre-hash Yellow exclusion), `board/decider.py`, `board/orch.py`, `board/web.py` (`GET /api/quota`, Yellow dispatch gate), `board/payload.py`, and `board/runsettings.py`.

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
  "consecutiveFailures": 0,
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
    "confirmedProviderLimit": null,
    "confirmedProviderRemaining": null,
    "confirmedProviderUsedDaily": null,
    "localEstimatedUsedDaily": null,
    "localDailyCap": null,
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
    basis           TEXT    NOT NULL,          -- 'subscription_allowance' | 'metered_usd_confirmed' | 'local_cost_estimate'
    source          TEXT    NOT NULL,          -- 'claude_stream' | 'codex_app_server' | 'codex_rollout' | 'agy_usage' | 'openrouter_key' | 'local_cap'
    window_id       TEXT    NOT NULL,          -- '5h' | '7d' | 'gemini-5h' | 'daily_usd' | ...
    pool            TEXT    NOT NULL DEFAULT 'default',
    duration_mins   INTEGER,
    used_pct        REAL,                      -- 0..100 or NULL when unknown
    remaining_usd   REAL,                      -- populated for metered_usd_confirmed / local_cost_estimate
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
  "stale_after_s": 900,
  "passive_stale_after_s": 1800,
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
    "spill_reviews_to_paid_pi": false,
    "allow_continuations": true,
    "allow_explicit_user_override": true
  },
  "red": {
    "require_confirmed_sqlite_flush": true,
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

1. **Phase 1 — Passive Telemetry Ingestion & `GET /api/quota` (small, observe-only):** Commit sanitized PC fixtures under `tests/fixtures/quota/`, add `board/quota.py` parsers + `quota_samples` table + `GET /api/quota` (separating `subscription_allowance`, `metered_usd_confirmed`, and `local_cost_estimate`), forward `rate_limit_event` in `runs.py` (and `cloud_runner.py` only after live PC capture confirms emission), forward `account/rateLimits/updated` (+ initial `read`) in `codex_runner.py`, and tail-read `~/.codex/sessions` `token_count` after `codex exec`. Ship with `enforce: false`.
2. **Phase 2 — Bounded Active Probers, Staleness & Burn-Rate Watch (small):** Add lock-free `probe_agy()` (with cleaned-up `TemporaryDirectory` log files), idle `probe_codex()`, and opt-in `probe_openrouter()`; wire single-flight `quota.tick` into `orch.WATCHES` with `staleAfterSecs` handling, exponential backoff, reset-expiry probation, and same-window non-stale burn-rate calculation.
3. **Phase 3 — Code Yellow Controller (medium):** Enforce strict Yellow exclusions for new work launches (`web.py`, `threads.py`) and pre-matrix/pre-hash non-Yellow review routing (`reviews.py`, `decider.py`), `orch.notes()` summary, and `runsettings.py` entries with live-HTTP behavioral tests.
4. **Phase 4 — Code Red Controller & Confirmed-Persistence Handover (medium):** Implement turn-boundary Red handling in `runs.py` + `continuity.proactive_handover()` (synchronous `store.flush(cache=False)` + `is_committed_finished()` + `save_fault_view()` + `fsync`ed transcript gate -> strict read-only & policy precheck before optional local `wip_commit`/push or single guarded cloud handover push turn -> transfer along `continuity.order` or pause-until-reset) with concurrency/race tests.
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
- [`board/continuity.py`](../../board/continuity.py), [`board/limits.py`](../../board/limits.py), [`board/usage.py`](../../board/usage.py), [`board/tokenstats.py`](../../board/tokenstats.py), [`board/statsimport.py`](../../board/statsimport.py), [`board/cycle.py`](../../board/cycle.py), [`board/runs.py`](../../board/runs.py), [`board/reviews.py`](../../board/reviews.py), [`board/threads.py`](../../board/threads.py), [`board/cloud.py`](../../board/cloud.py), [`board/db.py`](../../board/db.py), [`board/store.py`](../../board/store.py), [`board/runsettings.py`](../../board/runsettings.py)
- [`board/engines/antigravity.py`](../../board/engines/antigravity.py), [`board/engines/antigravity_cloud.py`](../../board/engines/antigravity_cloud.py), [`board/engines/codex.py`](../../board/engines/codex.py), [`board/engines/codex_cloud.py`](../../board/engines/codex_cloud.py), [`board/engines/claude.py`](../../board/engines/claude.py), [`board/engines/pi.py`](../../board/engines/pi.py), [`board/engines/wording.py`](../../board/engines/wording.py), [`board/engines/events.py`](../../board/engines/events.py), [`board/engines/caps.py`](../../board/engines/caps.py), [`board/engines/oneshot.py`](../../board/engines/oneshot.py)
- [`steer_runner.py`](../../board/runners/steer_runner.py), [`codex_runner.py`](../../board/runners/codex_runner.py), [`cloud_runner.py`](../../board/runners/cloud_runner.py), [`codex_cloud_runner.py`](../../board/runners/codex_cloud_runner.py), [`antigravity_cloud_runner.py`](../../board/runners/antigravity_cloud_runner.py)
- [`docs/continuity.md`](../continuity.md), [`docs/subscription-cloud.md`](../subscription-cloud.md), [`docs/stats-evidence.md`](../stats-evidence.md), [`tests/fixtures/continuity/`](../../tests/fixtures/continuity/)

---

## Appendix A: PC Telemetry Evidence Record (Read-Only, 0 Tokens, Credential-Safe)

**Cloud environment status (`2026-12-16`):** Re-verified in `/home/person/osnova-gmbh/board` (`data/logs` absent, `agy`/`codex`/`claude`/`pi` absent, `~/.{codex,claude,pi}` absent, `OPENROUTER_API_KEY` unset, `C:\ai\_experiments\board` and Board's PC HTTP server `127.0.0.1` unreachable -> `[Blocked on PC access]`). No live PC telemetry was fabricated or simulated.

**Scope:** This research is complete without live PC captures; the commands below are an optional follow-up that verifies field layouts marked "pending PC capture" before Phase 1 implementation.

**Credential-safety, non-blocking & cleanup audit of capture commands (hardened 16 Dec 2026 after T972 review):**
- Uses PowerShell verbatim here-strings (`@' ... '@ | python -I -`) so no variable expansion, quote escaping, or secret token ever appears on `argv` or in process listings.
- **Antigravity (#1):** Allocates `--log-file` inside `tempfile.TemporaryDirectory(ignore_cleanup_errors=True)` so temporary logs are always deleted on exit; scrubs **both** sensitive keys and string values (emails, URLs, Bearer/API/JWT/hex tokens, local home paths); never prints raw unredacted stderr/stdout on non-JSON output.
- **Codex (#2):** Uses a bounded `read_response()` loop that breaks immediately upon matching JSON-RPC `id` (fixing the blocking EOF comprehension deadlock), guarded by a 20s `threading.Timer` kill watchdog and `try/finally` process cleanup; applies a strict schema allowlist (`keep_snap`) to both RPC and rollout `token_count.rate_limits` output so `accountId` and unknown fields are never printed.
- **Claude (#3):** Applies a strict field allowlist (`keep_info`) to `rate_limit_event.rate_limit_info` and `unifiedWindows`, dropping `raw`, `session_id`, `uuid`, and any unknown values while reporting only `omitted_extra_keys`.
- **Pi / OpenRouter (#4):** Reads `OPENROUTER_API_KEY` strictly in-process (never on `argv`, never printed), applies a strict field allowlist to `GET /api/v1/key`, and catches `HTTPError` by status code only (never printing response bodies or headers). Never reads `~/.pi/agent/auth.json` or OAuth token files.

### Local Windows Runner Capture Commands (Run in `C:\ai\_experiments\board`)

#### 1. Antigravity (`agy` — zero tokens, auto-update disabled, temp log cleaned up, key+value scrubbed)

```powershell
@'
import json, os, re, shutil, subprocess, tempfile

REDACT_KEY = re.compile(
    r"email|account|user|token|secret|key|auth|org|project|session|cookie|header|billing|customer|tenant|workspace|url|path",
    re.I,
)
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
URL_RE = re.compile(r"https?://\S+", re.I)
SECRET_RE = re.compile(
    r"(?:Bearer\s+\S+|sk-[A-Za-z0-9_-]{8,}|AIza[0-9A-Za-z_-]{10,}|ya29\.[0-9A-Za-z_-]{10,}|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}|[A-Fa-f0-9]{32,})"
)
PATH_RE = re.compile(r"(?:[A-Za-z]:\\Users\\[^\s\"']+|/(?:Users|home)/[^\s\"']+)")

def scrub_str(s):
    s = EMAIL_RE.sub("<redacted-email>", s)
    s = URL_RE.sub("<redacted-url>", s)
    s = SECRET_RE.sub("<redacted-secret>", s)
    s = PATH_RE.sub("<redacted-path>", s)
    return s

def scrub(x):
    if isinstance(x, dict):
        return {k: ("<redacted>" if REDACT_KEY.search(str(k)) else scrub(v)) for k, v in x.items()}
    if isinstance(x, list):
        return [scrub(i) for i in x]
    if isinstance(x, str):
        return scrub_str(x)
    return x

exe = shutil.which("agy")
if not exe:
    print(json.dumps({"available": False}, indent=2))
else:
    env = dict(os.environ, AGY_CLI_DISABLE_AUTO_UPDATE="1")
    with tempfile.TemporaryDirectory(prefix="board-agy-audit-", ignore_cleanup_errors=True) as td:
        log_path = os.path.join(td, "agy.log")
        try:
            v = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=15, env=env)
            r = subprocess.run([exe, "usage", "--json", "--log-file", log_path], capture_output=True, text=True, timeout=25, env=env)
        except subprocess.TimeoutExpired as exc:
            print(json.dumps({"available": True, "timeout_cmd": exc.cmd[1] if len(exc.cmd) > 1 else "agy"}, indent=2))
        else:
            ver_txt = (v.stdout or v.stderr or "").strip()
            out = {"available": True, "version": scrub_str(ver_txt.splitlines()[0]) if ver_txt else "", "rc": r.returncode}
            raw = (r.stdout or "").strip()
            try:
                out["json"] = scrub(json.loads(raw))
            except ValueError:
                out["non_json"] = True
                out["stdout_len"] = len(raw)
                out["stderr_len"] = len(r.stderr or "")
            print(json.dumps(out, indent=2))
'@ | python -I -
```

#### 2. Codex (`codex app-server` `account/rateLimits/read` + newest rollout `token_count.rate_limits` — non-blocking, timeout-guarded, strict allowlist)

```powershell
@'
import glob, json, os, pathlib, shutil, subprocess, threading

WIN_KEYS = ("usedPercent", "used_percent", "windowDurationMins", "window_minutes", "resetsAt", "resets_at")
CRED_KEYS = ("hasCredits", "has_credits", "unlimited", "balance")
IND_KEYS = ("limit", "used", "remainingPercent", "resetsAt", "unit")
SNAP_SCALARS = (
    "limitId", "limit_id", "limitName", "limit_name", "normalModelSlug",
    "planType", "plan_type", "rateLimitReachedType", "spendControlReached",
)

def keep_dict(d, keys):
    return {k: d[k] for k in keys if k in d} if isinstance(d, dict) else None

def keep_snap(s):
    if not isinstance(s, dict):
        return None
    out = {k: s[k] for k in SNAP_SCALARS if k in s}
    for wk in ("primary", "secondary"):
        if wk in s:
            out[wk] = keep_dict(s[wk], WIN_KEYS)
    if "credits" in s:
        out["credits"] = keep_dict(s["credits"], CRED_KEYS)
    if "individualLimit" in s:
        out["individualLimit"] = keep_dict(s["individualLimit"], IND_KEYS)
    return out

def read_response(stream, target_id):
    for line in stream:
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if isinstance(msg, dict) and msg.get("id") == target_id and "method" not in msg:
            return msg
    return None

exe = shutil.which("codex")
if not exe:
    print(json.dumps({"available": False}, indent=2))
else:
    v = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=15)
    p = subprocess.Popen([exe, "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    timer = threading.Timer(20.0, p.kill)
    timer.start()
    rpc_safe = {}
    rpc_error = None
    try:
        def send(obj):
            p.stdin.write(json.dumps(obj) + "\n")
            p.stdin.flush()
        send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"clientInfo": {"name": "board-audit", "version": "1"}}})
        init_msg = read_response(p.stdout, 1)
        if init_msg and "error" not in init_msg:
            send({"jsonrpc": "2.0", "method": "initialized"})
            send({"jsonrpc": "2.0", "id": 2, "method": "account/rateLimits/read", "params": {}})
            rl_msg = read_response(p.stdout, 2)
            res = (rl_msg or {}).get("result") if isinstance(rl_msg, dict) else None
            if isinstance(res, dict):
                if "ordinaryUsageAllowed" in res:
                    rpc_safe["ordinaryUsageAllowed"] = res["ordinaryUsageAllowed"]
                if "rateLimits" in res:
                    rpc_safe["rateLimits"] = keep_snap(res["rateLimits"])
                if isinstance(res.get("rateLimitsByLimitId"), dict):
                    rpc_safe["rateLimitsByLimitId"] = {str(k): keep_snap(val) for k, val in res["rateLimitsByLimitId"].items()}
            elif isinstance(rl_msg, dict) and "error" in rl_msg:
                rpc_error = {"code": (rl_msg["error"] or {}).get("code")}
            else:
                rpc_error = "no_response_or_timeout"
        else:
            rpc_error = "init_failed_or_timeout"
    finally:
        timer.cancel()
        for pipe in (p.stdin, p.stdout):
            try:
                if pipe:
                    pipe.close()
            except OSError:
                pass
        try:
            p.terminate()
            p.wait(timeout=5)
        except Exception:
            p.kill()

    files = sorted(glob.glob(str(pathlib.Path.home() / ".codex" / "sessions" / "**" / "*.jsonl"), recursive=True), key=os.path.getmtime, reverse=True)
    rl_rollout = None
    for f in files[:10]:
        with open(f, encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()
        for line in reversed(lines):
            if "token_count" not in line:
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            pl = ev.get("payload") if isinstance(ev, dict) else None
            if isinstance(pl, dict) and pl.get("type") == "token_count" and isinstance(pl.get("rate_limits"), dict):
                rl_rollout = keep_snap(pl["rate_limits"])
                break
        if rl_rollout:
            break

    ver_txt = (v.stdout or v.stderr or "").strip()
    print(json.dumps({
        "available": True,
        "version": ver_txt.splitlines()[0] if ver_txt else "",
        "rpc": rpc_safe,
        "rpc_error": rpc_error,
        "rollout_rate_limits": rl_rollout,
    }, indent=2))
'@ | python -I -
```

#### 3. Claude (`claude --version` + strict allowlist scan of `data\logs\*.jsonl` for `rate_limit_event` — zero tokens, `raw`/`session_id`/`uuid` dropped)

```powershell
@'
import glob, json, os, shutil, subprocess

INFO_KEYS = (
    "status", "resetsAt", "resets_at", "rateLimitType", "rate_limit_type", "utilization",
    "overageStatus", "overage_status", "overageResetsAt", "overage_resets_at",
    "overageDisabledReason", "overage_disabled_reason", "isUsingOverage", "is_using_overage",
)
UW_KEYS = ("utilization", "resetsAt", "resets_at", "status")

def keep_info(info):
    out = {k: info[k] for k in INFO_KEYS if k in info}
    uw = info.get("unifiedWindows")
    if isinstance(uw, dict):
        out["unifiedWindows"] = {
            str(wk): {k: wv[k] for k in UW_KEYS if k in wv}
            for wk, wv in uw.items() if isinstance(wv, dict)
        }
    extra = sorted(k for k in info.keys() if k not in INFO_KEYS and k != "unifiedWindows")
    if extra:
        out["omitted_extra_keys"] = extra
    return out

exe = shutil.which("claude")
ver = ""
if exe:
    v = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=15)
    ver_txt = (v.stdout or v.stderr or "").strip()
    ver = ver_txt.splitlines()[0] if ver_txt else ""

files = sorted(glob.glob(os.path.join("data", "logs", "*.jsonl")), key=os.path.getmtime, reverse=True)
events = []
for f in files[:200]:
    with open(f, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if "rate_limit_event" not in line:
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if isinstance(ev, dict) and ev.get("type") == "rate_limit_event" and isinstance(ev.get("rate_limit_info"), dict):
                events.append(keep_info(ev["rate_limit_info"]))
                if len(events) >= 3:
                    break
    if len(events) >= 3:
        break

print(json.dumps({
    "available": bool(exe),
    "version": ver,
    "files_scanned": min(len(files), 200),
    "events_found": len(events),
    "events": events,
}, indent=2))
'@ | python -I -
```

#### 4. Pi / OpenRouter (`pi --version` + in-process `GET /api/v1/key` — key never on argv, strict allowlist, status-only error handling)

```powershell
@'
import json, os, shutil, subprocess, urllib.error, urllib.request

KEEP = (
    "limit", "limit_remaining", "limit_reset", "include_byok_in_limit", "is_free_tier",
    "usage", "usage_daily", "usage_weekly", "usage_monthly", "free_model_daily_requests",
)
EB_KEEP = ("scope", "limit_usd", "spend_usd", "remaining_usd", "reset_interval", "resets_at", "include_byok")

exe = shutil.which("pi")
ver = ""
if exe:
    v = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=15)
    ver_txt = (v.stdout or v.stderr or "").strip()
    ver = ver_txt.splitlines()[0] if ver_txt else ""

key = os.environ.get("OPENROUTER_API_KEY", "")
out = {"pi_available": bool(exe), "pi_version": ver, "openrouter_key_env": bool(key)}
if key:
    req = urllib.request.Request("https://openrouter.ai/api/v1/key", headers={"Authorization": "Bearer " + key})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            d = (json.loads(resp.read().decode("utf-8", "replace")).get("data") or {})
        safe = {k: d[k] for k in KEEP if k in d}
        eb = d.get("effective_budget")
        if isinstance(eb, dict):
            safe["effective_budget"] = {k: eb[k] for k in EB_KEEP if k in eb}
        out["openrouter_key"] = safe
    except urllib.error.HTTPError as e:
        out["openrouter_http_error"] = e.code
    except (OSError, ValueError) as e:
        out["openrouter_error"] = type(e).__name__

print(json.dumps(out, indent=2))
'@ | python -I -
```

### Evidence Capture Table (To Be Populated by Local Windows Handoff Before PR #914 Merge)

| Engine | Capture Status (Cloud VM) | Observed Version & Fields (From Windows PC) | Observed Reset Windows | Unavailable Capabilities |
|---|---|---|---|---|
| **1. Antigravity (`agy`)** | **PENDING — requires local Windows runner in `C:\ai\_experiments\board`** | *(pending live PC capture)* | *(pending live PC capture)* | Unavailable with Gemini API key; no 5h/weekly countdown bars on Workspace Team/PAYG; ACP `session/prompt` omits plan quota; Remote Agent bucket parity unverified. |
| **2. Codex (`codex`)** | **PENDING — requires local Windows runner in `C:\ai\_experiments\board`** | *(pending live PC capture)* | *(pending live PC capture)* | `codex exec --cloud --json` emits 0 tokens and no `rate_limits` frames; Pro plans may omit 5h bucket (`secondary: null`); Codex Cloud bucket parity unverified. |
| **3. Claude (`claude`)** | **PENDING — requires local Windows runner in `C:\ai\_experiments\board`** | *(pending live PC capture)* | *(pending live PC capture)* | No zero-token idle CLI probe; `statusLine` JSON does not run in headless `claude -p`; `cloud_runner.py` helper `rate_limit_event` emission unverified; `/api/oauth/usage` is undocumented/forbidden. |
| **4. Pi / OpenRouter** | **PENDING — requires local Windows runner in `C:\ai\_experiments\board`** | *(pending live PC capture)* | *(pending live PC capture)* | `/api/v1/key` omits total account prepaid credit balance; `/api/v1/credits` returns HTTP `403` for non-admin inference keys & workspace management keys; Pi `usage.cost.total` is client-estimated (not provider-confirmed); Pi RPC omits raw HTTP headers. |
