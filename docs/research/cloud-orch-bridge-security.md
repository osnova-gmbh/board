# Cloud-VM `ORCH`, Gated Board Bridge Tool, `allow_local_agents` Toggle, and Security Threat Model

*Research blueprint of 17 Dec 2026, grounded in `osnova-gmbh/board` `main` (`2f4a97e`); §7 addendum of 19 Dec 2026 reconciles it with federation on `main` (`1cd2cc8`). Thread T977. Documentation-only architecture and threat model — no production routes, listeners, credentials, or policy files are modified by this document.*

---

## Executive Summary

Running Board's orchestrator (`ORCH`) inside a cloud VM instead of on the user's PC provides two major operational and security wins: (1) orchestration keeps working when the user's laptop is overloaded or asleep, and (2) when paired with a fail-closed **`allow_local_agents: false`** policy toggle, **zero untrusted agent processes run on the user's PC**, eliminating the same-account filesystem and `board.db` exposure class that Board's local OS-peer checks (`board/peers.py`, `docs/relay.md`) explicitly cannot seal.

However, inspecting the current codebase (`2f4a97e`) reveals that while Settings already exposes `orch_where: "local" | "cloud"` (`board/runsettings.py:76`, `board/cloud.py:150-202`), **cloud-VM `ORCH` cannot currently orchestrate Board** and several naive integration shortcuts would silently break Board's security model:

1. **Cloud `ORCH` is blind and disconnected today:** Board listens strictly on `127.0.0.1:<PORT>` (`board/app.py:60`), and `prompts/orchestrator-prompt.md` instructs `ORCH` to read `{data}/state.json` from local disk and call `curl http://127.0.0.1:{port}/api/...`. Neither exists inside a cloud VM.
2. **Existing auth paths cannot be reused for Cloud `ORCH`:**
   - `X-Board-Relay` (`board/relay.py`, `board/web.py:441-457`) is **POST-only**, requires loopback `Host`/`Origin`, fails closed whenever `peers.agent_of()` returns `None` (remote peer), and authenticates as `principal: supervisor:<via>` rather than `orchestrator`.
   - `X-Cogit-Auth` / `BOARD_MOBILE_BEARER_TOKEN` (`board/mobile_auth.py`, `board/web.py:475-513`) grants **full user browser authority (`_authed = True`)** — including `/api/policy`, `/api/run-settings`, `/api/accept-done`, permission card clicks, and `principal: "user"` — which would completely destroy the `orchestrator` vs `user` trust boundary.
   - Naive reverse-proxying (`cloudflared` / `nginx`) directly to `127.0.0.1:7820` **collapses `peers.agent_of()` and `mobile_auth.is_loopback()`** because the local proxy daemon is a loopback non-agent process (`""`), risking cookie minting at `GET /login` if headers are rewritten.
3. **Verified local-hardening traps exist right now on `main`:**
   - `local_runs_max = 0` is **not** a local kill-switch: `board/runs.py:207` (`int(v) if int(v) > 0 else config.LOCAL_RUNS_MAX`) silently treats `0` as the default `16`.
   - `board/policy.py:3554` (`board_own(command)`) checks shell commands against only `("runtime", "pending", "decisions", "runs")` under `BOARD_DATA` — omitting `board.db`, `board.db-wal`, `board.db-shm`, `state.json`, `send-queue`, `cloud-requests`, `drivers.json`, `decisions.jsonl`, and `usage.jsonl` (even though file-edit tools in `agents.py:95-98` and `policy.py:4325` block them).
   - `board/winverify.py` executes untrusted branch pytest code on the local Windows PC — so `allow_local_agents: false` must explicitly gate `winverify` alongside work threads, probes, local reviews, local intake, and local failover.

### Core Architectural Decision

| Pillar | Recommended Design | Rejected Alternative & Why |
|---|---|---|
| **1. Bridge Listener & Surface** | Dedicated loopback listener (`BOARD_BRIDGE_PORT`, e.g. `127.0.0.1:7829`, **off by default**) running a separate `BridgeHandler` exposing **only** `/orch/v1/*` (projected fenced reads + scoped `orchestrator`-only mutations + logical `repo` slugs). Main `127.0.0.1:7820` stays untouched. | Forwarding `cloudflared` to `127.0.0.1:7820` collapses loopback/OS-peer boundaries (`docs/mobile-auth-contract.md:34-35`) and risks cookie/page exposure. |
| **2. Credential Custody & Temporal Gating** | **Zero-secret Cloud VM:** provider egress-proxy **Network Secrets** (1 single header per host — compatible with Claude Cloud, Codex Cloud reusable envs, Antigravity Cloud) authenticate the VM to a Bridge Gateway (`cloudflared`+WAF or Keyhole VPS signing Ed25519 `X-Board-Driver` v2 over WireGuard/Tailscale). Combined with **Active-Turn Run-Lease Gating** so `/orch/v1/*` only accepts requests while `ORCH`'s cloud `runId` is actively running. | Putting `runtime/relay-key`, `runtime/driver-keys.json`, or `BOARD_MOBILE_SECRET` into the Cloud VM allows any prompt-injected shell command in the VM to exfiltrate long-lived credentials. |
| **3. Local Execution Policy Toggle** | **`allow_local_agents: bool`** stored authoritatively in **`policy.json`** (user page-only `POST /api/policy`, audited in `decisions.jsonl`, included in `policy.signature()`, optional `BOARD_ALLOW_LOCAL_AGENTS=0` launch hard-lock), enforced at **both** API admission and the central `runs.py` process-launch choke point (`runs.py`, `cloud.place`, `probes.py`, `reviews.py`, `intake.py`, `continuity.py`, `winverify.py`). Optional phase-2 extension: `local_agent_mode: "off" \| "confirm" \| "on"`. | Relying on `default_where="cloud"` or `local_runs_max=0` fails open (`cloud.place()` silently falls back to local on `pi`/non-GitHub folders/`local_why`, and `local_runs_max=0` evaluates to `16`). |
| **4. Storage & Prompt-Injection Containment** | Patch `policy.py:3554` to protect all `BOARD_DATA` (`board.db*`) against shell mutations; add rolling verified `sqlite3.backup()` snapshots; enforce Bridge body (`64 KiB`), rate/fan-out, and disk-space circuit breakers; fence all Bridge read outputs via `board/fence.py`; provision Cloud `ORCH` with **read-only GitHub access** (zero push rights). | Relying on cloud-side hooks or prompt instructions fails because cloud sessions have **no pre-execution command hooks** (`board/engines/cloud.py:7-17`). |

---

## 0. Verification Provenance Legend

Every technical statement in this document is tagged by provenance:

- **`[Repo-verified]`** — Directly inspected in `osnova-gmbh/board` at `main` (`2f4a97e`), with exact file paths and line numbers.
- **`[Prior-research-verified]`** — Established and primary-doc verified in repository blueprints (`docs/research/vps-runners-keyhole-blueprint.md`, `docs/design/remote-boards.md`, `docs/design/peer-connections.md`, `docs/mobile-auth-contract.md`, `docs/subscription-cloud.md`).
- **`[Proposed]`** — New architectural component, wire contract, or control recommended for phased implementation.

---

## 1. Codebase Grounding: Current Trust Boundaries & Verified Gaps `[Repo-verified]`

### 1.1 Authentication, Peer Attribution & Authority Boundaries Today

| Module & Lines | Current Mechanism | Authority Granted | Why It Matters for Cloud-VM `ORCH` |
|---|---|---|---|
| [`board/app.py`](../../board/app.py) L60 | `Server(("127.0.0.1", port), web.H)` (with `SO_EXCLUSIVEADDRUSE` on Windows, L24). | Loopback-only HTTP server. | Cloud VMs cannot reach `127.0.0.1:7820`. Do **not** bind `web.H` to `0.0.0.0` or reverse-proxy `7820` directly. |
| [`board/peers.py`](../../board/peers.py) L40–183, L305–475 | Maps loopback `(client_port, server_port)` → PID via Windows `GetExtendedTcpTable` / Linux `/proc/net/tcp`, then identifies Board runs via Windows Job Objects (`_win_job_of`, L375–402), Linux `/proc/<pid>/environ` `BOARD_AGENT_RUN` (`_linux_mark`, L405–414), and PID ancestry (`ancestry`, L185–225). | Returns thread ID, `"ORCH"`, `"ORCH_intake"` (mapped to `"ORCH"` in `web.py:389-391`), `"?"`, `""` (local non-agent), or `None` (unresolvable / remote). | **Does not work across networks.** Behind a local proxy (`cloudflared`), `peers.agent_of()` attributes the connection to the proxy process (`""`), not the remote caller. *(Note: `peers.py:320` currently sets `_job_limits(0x2000)` = `KILL_ON_JOB_CLOSE` only, without `0x0800` `BREAKAWAY_OK`; `docs/relay.md:88` still describes breakaway as enabled, though COM/Scheduled Tasks/WMI/services and Linux `env -i` remain same-account escapes per `peers.py:18-21`.)* |
| [`board/relay.py`](../../board/relay.py) L35–136; [`board/web.py`](../../board/web.py) L441–457; [`docs/relay.md`](../relay.md) | `X-Board-Relay: v1.<via>.<ts>.<nonce>.<hmac-sha256>` using per-driver key derived from `<data>/runtime/relay-key`. Persistent nonce ledger (`runtime/relay-nonces.json`), 120 s clock skew. | `self._relayed = via` → `principal: "supervisor:<via>"`. Allowed on `AGENT_PATHS` POSTs only; refused on GETs, `needs_user`, `/api/cards/answer`, `/api/threads/discard`. | **Unusable for Cloud `ORCH`:** (1) POST-only (no state reads), (2) `web.py:446` (`if who or who is None`) fails closed on remote/unresolvable peers, (3) `web.py:1206-1209` enforces loopback `Host`/`Origin`, (4) identity is `supervisor:<via>` instead of `orchestrator`. |
| [`board/mobile_auth.py`](../../board/mobile_auth.py) L14–111; [`board/web.py`](../../board/web.py) L475–513; [`docs/mobile-auth-contract.md`](../mobile-auth-contract.md) | `X-Cogit-Auth` (HMAC-SHA512 PoP, 120 s skew, 4096-entry in-memory replay cache) or `Authorization: Bearer` (`BOARD_MOBILE_BEARER_TOKEN`). Checks `caller != ""` (`web.py:486`). | Sets **`self._authed = True`** — identical to a signed-in local user browser click (`principal: "user"` on typed sends; full access to `/api/policy`, `/api/run-settings`, `/api/settings`, `/api/accept-done`, `/api/status`, `/api/state`, `/api/events`). | **Dangerous to reuse for Cloud `ORCH`:** Conflates orchestration with full owner authority. Also refuses direct non-loopback peers because `self._agent()` returns `None` (`caller != ""` → `403`, `web.py:486`). |
| [`board/drivers.py`](../../board/drivers.py) L37–257; [`docs/design/remote-boards.md`](../design/remote-boards.md) | Unwired v2 remote-driver auth (`X-Board-Driver`), roles `owner` / `manager` / `customer` (`AUTHORITY["manager"] = "orchestrator"`), `PAGE_ONLY` exclusions, `drivers.json` + `runtime/driver-keys.json`, boot-epoch (`STARTED`) + nonce replay check. | Designed for `manager` = `orchestrator` authority. Not yet wired into `web.py` or a separate listener. | **Best existing foundation to build on**, but needs: (a) dedicated bridge listener + `/orch/v1/*` routes, (b) Ed25519 asymmetric verification (no shared secrets in `runtime/`), (c) active-turn run-lease binding, (d) zero-secret VM gateway compatibility, and (e) `allow_local_agents` enforcement. |
| [`board/web.py`](../../board/web.py) L108–174, L427–439, L1057–1078, L1510–1534, L2141–2193 | `AGENT_READS` (5 read-only metrics/health endpoints); `AGENT_PATHS` (18 POST endpoints); `needs_user()` blocks standing approvals, `Board settings:`, held/waiting text controls on `/api/send`; `_may_orchestrate()` gates ORCH/user routes; `/api/threads/discard` (`discard.py`) and `/api/policy/repo-rules` (`grants.repo_rule_words`) verify verbatim quotes from `principal == "user"` messages; `/api/cards/answer` requires `who == "ORCH"` + `permissions.orchestrator_may_answer()`. | Strict separation between `user` (page), `orchestrator` (`ORCH`), `supervisor:<via>`, and `agent:<engine>` / `thread:<tid>`. | Defines the exact authority ceiling Cloud `ORCH` must **never** exceed. |

### 1.2 Six Concrete Codebase Gaps / Security Traps Found `[Repo-verified]`

| # | Location | Observed Code Behavior | Security / Architectural Impact |
|---|---|---|---|
| **G1** | `board/runs.py:450-490`, `board/cloud.py:150-202`, `prompts/orchestrator-prompt.md:2,7-66` | `orch_where="cloud"` launches `ORCH` in a Claude/Codex/Antigravity cloud session with `orch.notes()` prepended, but `orchestrator-prompt.md` still directs `ORCH` to read local `{data}/state.json` and `curl http://127.0.0.1:{port}/api/...`. | Cloud `ORCH` cannot inspect thread history beyond `orch.notes()` and **cannot execute a single dispatch, hold, wait, batch, or send call**. |
| **G2** | `board/runs.py:202-210` | `local_cap()` executes `return int(v) if int(v) > 0 else config.LOCAL_RUNS_MAX` (default `16`). | Setting `local_runs_max: 0` in Settings **does not disable local runs** — it silently restores capacity to `16`. A dedicated fail-closed `allow_local_agents` policy toggle is mandatory. |
| **G3** | `board/cloud.py:205-216` (`place()`), `board/probes.py:116-145`, `board/reviews.py:384-405` | `cloud.place()` falls back to local PC `(False, reason)` whenever `asked is False`, `local_why` is provided, `default_where == "local"`, `engine == "pi"`, `cwd` has no GitHub remote, or the cloud CLI is missing. Probes (`cloud.py:245-246`) can **only** run locally. | A prompt-injected Cloud `ORCH` could trivially force local PC execution simply by passing `"cloud": false`, `"local_why": "..."`, `"engine": "pi"`, or a non-repo `cwd` unless `allow_local_agents: false` fails closed across placement and launch. |
| **G4** | `board/policy.py:3551-3556` (`board_own()`) vs `board/agents.py:95-98` (`edit_rules()`) | `edit_rules()` and `file_verdict()` (`policy.py:4325`) protect `board.db`, `board.db-wal`, `board.db-shm`, and `data/**` against file tools (`Edit`/`Write`). However, `board_own(command)` for **shell commands** only checks `any(f"{data}/{part}" in flat for part in ("runtime", "pending", "decisions", "runs"))`. | Shell commands targeting `data/board.db`, `board.db-wal`, `board.db-shm`, `state.json`, `send-queue`, `cloud-requests`, `drivers.json`, `decisions.jsonl`, or deleting `BOARD_DATA` directly bypass `board_own()`'s data check! |
| **G5** | `board/engines/cloud.py:7-17` | Cloud sessions have **no pre-execution command hook** (`policy_hook.py` / `pi_gate.py` cannot intercept remote VM tools). Claude Cloud has after-the-fact `check_step()` only; Codex Cloud and Antigravity Cloud omit remote tool events completely. | **Zero client-side trust:** Every constraint on Cloud `ORCH` (routes, schemas, repo allowlists, `allow_local_agents`, quotas, user-only boundaries) MUST be enforced server-side on the PC Bridge. |
| **G6** | `board/winverify.py:1-26, 1749`, `board/web.py:1455-1471` | `winverify.py` already excludes `tid == "ORCH"` from text-directive parsing (`L1145, 1749`), **but** `POST /api/threads/win-verify` is open to `_may_orchestrate()`, and `winverify` runs untrusted repo pytest code on the local Windows PC. | If `allow_local_agents: false` does not also gate `winverify`, a prompt-injected Cloud `ORCH` (or cloud worker) could still trigger arbitrary Python test code execution inside a staging worktree on the PC. |

---

## 2. Architecture: Cloud-VM `ORCH` + Authenticated Board Bridge Tool `[Proposed]`

### 2.1 High-Level Topologies

Board should support a single, clean **Bridge Protocol (`/orch/v1/*`)** deployable in two network topologies depending on whether the user already operates the VPS provider Keyhole control-plane VPS (`docs/research/vps-runners-keyhole-blueprint.md`), plus an explicit comparison against an asynchronous fallback:

```text
================================================================================
TOPOLOGY A (Default / Laptop-Only — Zero VPS Required)
================================================================================
┌───────────────────────────────────────┐
│ CLOUD VM (Claude / Codex / AGY Cloud) │
│  - Runs ORCH in READ-ONLY repo mode   │
│    (no GitHub push permission)        │
│  - Holds ZERO raw Board secrets       │
│  - Calls local `board-bridge` CLI/MCP │
│    with prompt-supplied non-secret    │
│    `X-Board-Run-Lease: <run_id>`      │
└──────────────────┬────────────────────┘
                   │ Outbound HTTPS to pinned bridge.<domain>/orch/v1/*
                   ▼
┌───────────────────────────────────────┐
│ CLOUD PROVIDER EGRESS PROXY           │
│  - Injects 1 Network Secret header:   │
│    `Authorization: Bearer <vm_tok>`   │
│    (locked to `bridge.<domain>`,      │
│     secret NEVER enters VM env/disk)  │
└──────────────────┬────────────────────┘
                   │ TLS 1.3
                   ▼
┌───────────────────────────────────────┐
│ CLOUDFLARE TUNNEL + WAF (Edge)        │
│  - Outbound-only `cloudflared` from PC│
│    (zero inbound firewall ports!)     │
│  - WAF: allow ONLY `/orch/v1/*`,      │
│    rate-limit, block bots/browsers    │
└──────────────────┬────────────────────┘
                   │ Loopback to dedicated port ONLY (NEVER 127.0.0.1:7820!)
                   ▼
┌─────────────────────────────────────────────────────────────────────────┐
│ USER PC: BOARD PROCESS                                                  │
│  ┌──────────────────────────────┐  ┌──────────────────────────────────┐ │
│  │ Main Listener 127.0.0.1:7820 │  │ Bridge Listener 127.0.0.1:7829   │ │
│  │ (web.H — UNCHANGED)          │  │ (BridgeHandler — OFF by default) │ │
│  │ - Local browser + cookies    │  │ - Serves ONLY /orch/v1/*         │ │
│  │ - Local agents + peers.py    │  │ - Rejects Cookie, Origin, Relay, │ │
│  │ - Local X-Board-Relay        │  │   Mobile auth, >64 KiB bodies    │ │
│  │ - Mobile X-Cogit-Auth        │  │ - Verifies vm_tok (Argon2/SHA256 │ │
│  └──────────────┬───────────────┘  │   hash) + Active-Turn Run Lease  │ │
│                 │                  │ - Still runs peers.agent_of()    │ │
│                 │                  │   to reject local Board agents   │ │
│                 ▼                  └────────────────┬─────────────────┘ │
│  ┌──────────────────────────────────────────────────┴─────────────────┐ │
│  │ CENTRAL POLICY & DISPATCH CORE                                     │ │
│  │  - Principal = orchestrator (bridge:<driver_id>) — NEVER user      │ │
│  │  - `policy.json`: allow_local_agents gate (fail-closed)            │ │
│  │  - Logical repo slug -> verified local repo path resolver          │ │
│  │  - Per-turn / hourly quotas + ENOSPC disk circuit breaker          │ │
│  │  - `runs.py` launch choke point + `board.db` + `decisions.jsonl`   │ │
│  └────────────────────────────────────────────────────────────────────┘ │
└─────────────────────────────────────────────────────────────────────────┘

================================================================================
TOPOLOGY B (Hardened Multi-Board / Control-Plane Keyhole VPS)
================================================================================
[Cloud VM] -> [Provider Egress Proxy injects Caller Bearer]
           -> [CF Tunnel + WAF] -> [VPS provider Keyhole VPS (blind proxy)]
              * Validates Caller Bearer, enforces global rate/revocation
              * Strips Caller Bearer
              * Signs `X-Board-Driver` v2 (Ed25519 over kid, board, ts, nonce,
                method, path, body_sha256) with Keyhole's private key
           -> [WireGuard / Tailscale Overlay]
           -> [PC Bridge Listener 127.0.0.1:7829 (stores Ed25519 PUBLIC key only)]
```

#### Topology Comparison (Including Asynchronous Fallback)

| Topology | Inbound Ports on PC | Extra Infra | Multi-Step Sync Tool Use in 1 Turn? | Works If PC Sleeps Mid-Turn? | Secret Custody Strength |
|---|---|---|---|---|---|
| **A. Dedicated PC Bridge + `cloudflared` + WAF** *(Recommended Phase 1–3)* | **0** (outbound `cloudflared`) | Cloudflare Tunnel (\$0) | **Yes** (real-time read/dispatch/retry) | Fail-fast `503` (same as cloud runner timeout) | **High** (zero secrets in VM; hashed token on PC; Active-Turn Lease) |
| **B. Keyhole VPS + WireGuard/Tailscale + Ed25519 `X-Board-Driver`** *(Recommended Hardened)* | **0** (private overlay) | Existing Keyhole VPS | **Yes** | Fail-fast `503` (or optional Keyhole short queue) | **Highest** (zero secrets in VM; PC holds Ed25519 **public** key only; centralized instant revocation) |
| **C. Turn-End Structured Directives** *(generalizing `MERGE REQUEST:`)* | **0** (no tunnel at all) | None | **No** (1 batch of blind proposals per turn; no interactive reads/retries) | **Yes** (Board executes when turn finishes) | **Highest** (no network endpoint at all, but poor UX for complex orchestration) |
| **D. Outbound-Pull Relay Mailbox** (`docs/design/remote-boards.md:147-151`) | **0** (PC long-polls out) | Public mailbox service | Slow (poll RTT per call) | **Yes** (store-and-forward with TTL) | High (driver-signed requests; revisit only for multi-board offline/mobile federation) |

**Recommendation:** Adopt **Topology A** first (zero new server to operate, immediately compatible with Claude/Codex/Antigravity Network Secrets), while designing the Bridge Listener (`board/bridge.py`) to accept **both** Topology A (`X-Board-Bridge` / single-header Bearer behind `cloudflared` + Active-Turn Lease) and Topology B (`X-Board-Driver` v2 Ed25519 from Keyhole) cleanly behind the exact same `/orch/v1/*` handler!

### 2.2 Provider Egress-Proxy Compatibility (`[Prior-research-verified]`)

Verified against `docs/research/vps-runners-keyhole-blueprint.md:102-108`:

| Cloud Provider | Verified Network-Secret Mechanism | Critical Constraint Designed Around |
|---|---|---|
| **Antigravity Cloud** | Network Secret (`http_secret`) pinned to `allowed-hosts` (`bridge.<domain>`); host proxy injects header outside VM. | Requires personal Google Account on AI Pro/Ultra (not Workspace). Never place tokens in setup scripts. |
| **Codex Cloud (Reusable Envs)** | Network Secret (`Key`, `Value`, `Allowed domains`); placeholder inside container replaced by egress proxy on allowed domains. | **Reusable environments ONLY** (Legacy Codex Cloud strips secrets after setup). |
| **Claude Cloud** | Network Secret on Anthropic-hosted environments; egress proxy attaches header even when `Network access: None` (for pinned host). | **Strictly 1 Network Secret per host** (*"For a host two secrets share, the agent proxy sends only one of them"*). Therefore `/orch/v1/*` MUST use **1** `Authorization: Bearer <vm_token>` header behind `cloudflared` + WAF — **never** stack a 2-header Cloudflare Access Service Token (`CF-Access-Client-Id` + `CF-Access-Client-Secret`) on the same hostname! |

### 2.3 Active-Turn Run-Lease Gating (Shrinking the Attack Window)

Because provider Network Secrets are configured per cloud environment (not rotated per turn), a static environment token alone would remain valid 24/7 even when `ORCH` is idle or a prior cloud session lingers after `stop`.

**Defense-in-Depth Mechanism — Active-Turn Run Lease:**
1. When `runs.py` starts a cloud `ORCH` run (`tid == "ORCH"` and `t.get("cloud") is True`), Board generates a single-run lease record in memory (and `board.db` `runs` table for restart recovery):
   `lease = {run_id, lease_token: secrets.token_urlsafe(24), issued_at, expires_at: now + MAX_ORCH_TURN_S (e.g. 1800s), active: True, counts: {new_threads: 0, sends: 0, total: 0}}`.
2. Board passes `BOARD_RUN_LEASE=<lease_token>` (non-long-lived, valid **only** for this single `run_id`) in the turn handover prompt header to Cloud `ORCH` (telling `board-bridge` to send `X-Board-Run-Lease: <lease_token>`).
3. On every `/orch/v1/*` request, `BridgeHandler` verifies **all three** independently before dispatch:
   - **Check 1 (Transport Credential):** Valid single-header provider-injected Bearer (Topology A, verified via constant-time SHA-256 hash lookup against `runtime/bridge-tokens.json`) **OR** valid Ed25519 `X-Board-Driver` v2 signature (Topology B, verified against public key in `drivers.json` + 120 s skew + boot epoch + nonce replay cache).
   - **Check 2 (Active-Turn Lease):** `X-Board-Run-Lease` matches the **currently active** cloud `ORCH` `run_id`, `ORCH.run == "running"`, `ORCH.cloud is True`, `now < lease.expires_at`, and `lease.active is True`.
   - **Check 3 (Local Agent Exclusion):** Even on the bridge port, if `client_address` is loopback, `peers.agent_of()` MUST NOT identify a Board agent run (`who not in (None, "")` → `403`, logged as `agent-refused`). *(For remote non-loopback WireGuard/Tailscale sockets in Topology B, the Ed25519 signature + overlay peer IP allowlist is the identity, matching `docs/design/remote-boards.md:209-212`.)*
4. **Immediate Closure:** The instant `runs.read_run()` finishes, errors, or is stopped by the user, Board sets `lease.active = False` and drops it. Any dormant cloud VM, background process, or leaked environment session attempting to call `/orch/v1/*` outside an active `ORCH` turn gets `401 {"error": "no_active_orch_lease"}`.

### 2.4 Dedicated Bridge API Surface (`/orch/v1/*`) & Tool Interface

Inside the Cloud VM, `ORCH` interacts with Board through a tiny, dependency-free **`board-bridge`** tool (packaged as both a Python stdlib CLI `scripts/board_bridge.py` and an optional stdio MCP wrapper `board_bridge_mcp.py`, installed in the cloud environment or repository). The tool holds **zero secrets** — it only knows `BOARD_BRIDGE_URL` (e.g. `https://bridge.<domain>`) and the current turn's `X-Board-Run-Lease`.

#### Wire Framing & Header Invariants (Fail-Closed Before Body Read)
- Reject any request carrying `Cookie`, `Origin`, `X-Board-Relay`, or `X-Cogit-Auth` (`403`, mutually exclusive credential namespaces).
- Reject `Transfer-Encoding`, duplicate `Content-Length`, non-ASCII / dot-segment (`..`) / fragment (`#`) / double-slash targets, or methods other than `GET`/`POST` (reusing `mobile_auth.body_size()` discipline, capped at **`64 KiB`** instead of 26 MiB — no binary uploads!).
- Require `Content-Type: application/json` on `POST`; forbid redirects (`3xx` never emitted).
- Require `Idempotency-Key` (or `request_id` UUID) on all mutating `POST` routes, wired into Board's existing `BoardStore.reserve()` (`board/web.py:1630-1646`).

#### Allowed Bridge Operations (Exact Allowlist)

| Endpoint | Method | Purpose & Projection / Guardrails | Authority / Policy Mapping |
|---|---|---|---|
| `/orch/v1/summary` | `GET` | Structured equivalent of `orch.board_view()` (`board/orch.py:330-356`): open threads (compact metadata: `id`, `title`, `status`, `run`, `cloud`, `where`, `needs`, `complete`, `hold`, `waitFor`, `startWhen`, `batch`, `openOrders`, `waitingCardsCount`), `policy_summary` (read-only), `allow_local_agents`, `local_agent_mode`, `remaining_turn_quota`. **Never** exposes raw `state.json`, secrets, cookies, `proof_sha256`, or file contents. | Read-only (`orchestrator`). Untrusted thread fields (`title`, `needs`, `done`, `left`) marked as untrusted and fenced by `board-bridge` with `board/fence.py`. |
| `/orch/v1/threads/{tid}` | `GET` | Paginated summary + last `N <= 20` messages of one thread (each message truncated to `4 KiB`, `principal` clearly labelled, waiting card summaries **without** `proof_sha256`, PR/CI facts). | Read-only (`orchestrator`). Every non-`user` message body is wrapped in `<<UNTRUSTED marker>>...<<END marker>>` before returning to `ORCH`. |
| `/orch/v1/workspaces` | `GET` | Returns allowlisted logical workspace slugs (e.g. `{"slug": "osnova-gmbh/board", "default_branch": "main", "cloud_capable": true}`) derived from Board's configured/recent verified git repos. **Never leaks raw PC paths like `C:\Users\person`** unless explicitly configured. | Read-only (`orchestrator`). |
| `/orch/v1/stats/{period,compare,baselines}`, `/orch/v1/github`, `/orch/v1/health` | `GET` | Maps 1:1 to existing `web.AGENT_READS` (`board/web.py:108`). | Read-only (`orchestrator`). |
| `/orch/v1/threads/new` | `POST` | Dispatches a new thread. Accepts logical **`repo: "owner/name"`** (resolved server-side to verified local git folder; rejects unknown repos, raw arbitrary paths, UNC paths, or `BOARD_DATA`). Enforces `allow_local_agents` (Section 3), `size`, `start_when`, `follow_up_of`, batch linking (`batches.open_for_orch`), and per-turn quota (default max **10/turn**, **30/hour**). | `principal="orchestrator"`, `via="bridge:<driver>"`. |
| `/orch/v1/send` | `POST` | Sends an order/instruction to an existing thread (`tid != "ORCH"`). Enforces `web.needs_user()`, `orders.check()` single-decider lease, `grants.orchestrator_sent()` (never `user_spoke`), user-hold immutability, `stop_order` rules, and `allow_local_agents` (refuses waking a local thread when `allow_local_agents == False`). Max **20/turn**, **60/hour**. | `principal="orchestrator"`, `from_orch=True`. |
| `/orch/v1/threads/{hold,release,wait,start-when,review-limit,rename,batch,follow-ups}` | `POST` | Exact parity with `_may_orchestrate()` routes in `board/web.py` (with `release` still refusing user-placed holds, `start-when` refusing user holds, `rename` capped at 120 chars). | `principal="orchestrator"`. |
| `/orch/v1/threads/cloud` | `POST` | Moves an idle thread to/from cloud. **`cloud: false` is HARD-REFUSED (`403 local_agents_disabled`)** whenever `allow_local_agents == False` (and requires `confirm` when in `confirm` mode). | `principal="orchestrator"`. |
| `/orch/v1/threads/engine` | `POST` | Switches an idle thread's engine. **Refused (`403 local_agents_disabled`)** if target engine lacks a cloud runner (e.g., `pi`) while `allow_local_agents == False`. | `principal="orchestrator"`. |
| `/orch/v1/threads/discard` | `POST` | Calls `board/discard.py:close()` — still requires verbatim quote matching a real `principal == "user"` message! | `principal="orchestrator"` + server-verified user quote. |
| `/orch/v1/threads/win-verify` | `POST` | Triggers `board/winverify.py:trigger_api()`. **HARD-REFUSED (`403`)** when `allow_local_agents == False` (Section 3.2). | `principal="orchestrator"` + `allow_local_agents` + `winverify` gate. |
| `/orch/v1/stats/baseline` | `POST` | Records a stats baseline (`board/web.py:1289-1300`). | `principal="orchestrator"`. |

#### Explicitly Unexposed / Hard-Denied on Bridge (Zero Exposure)
- **Page / Owner-Only Mutations:** `/`, `/login`, `/api/policy` (POST), `/api/run-settings` (POST), `/api/decision-preset`, `/api/settings`, `/api/status`, `/api/accept-done`, `/api/edit`, `/api/delete`, `/api/send-now`, `/api/compact`, `/api/steering`, `/api/orch-rounds`, `/api/storage/cleanup`, `/api/threads/cloud-request/abandon`, `/api/drivers/*`, `/webhooks/*`, self-update/restart routes.
- **File & Raw State Surfaces:** `/api/state` (raw global dump), `/api/events` (raw unfiltered SSE), `/api/upload`, `/uploads/*`, `/api/file`, `/api/perm/{ask,peek,answer}`.
- **High-Risk Orchestrator Routes Disabled by Default on Remote Bridge (Opt-In Only):**
  - `/orch/v1/cards/answer` — **Disabled by default** when `ORCH` runs in the cloud (permission cards only exist for local runs; if `allow_local_agents == False`, zero local runs exist anyway; if `allow_local_agents == True`, keeping permission cards user-answered on the local PC prevents a prompt-injected Cloud `ORCH` from rubber-stamping a malicious local agent's shell commands!).
  - `/orch/v1/policy/repo-rules` — **Disabled by default** on the Bridge (even though `grants.repo_rule_words()` checks user quotes, keeping `admin-merge` repo rule additions strictly on the local browser page removes an unnecessary escalation target from Cloud `ORCH`).

### 2.5 Cloud `ORCH` Prompt & Repository Isolation
- When `t.get("cloud")` is true for `ORCH`, `board/prompts.py:prompt_for()` injects a **Cloud Orchestrator Addendum** replacing the local `curl http://127.0.0.1:{port}` and `{data}/state.json` instructions with `board-bridge` tool calls, explicitly informing `ORCH` whether `allow_local_agents` is currently `off`, `confirm`, or `on`.
- **Read-Only Cloud `ORCH` VM Posture:** Per `prompts/orchestrator-prompt.md:53`, `ORCH` never edits, tests, commits, or pushes code. Configure the Cloud `ORCH` environment with **read-only repository access** (or no GitHub push token) so even a completely jailbroken Cloud `ORCH` VM cannot push malicious commits or vandalize branches.

---

## 3. Settings Policy Toggle: `allow_local_agents` `[Proposed]`

### 3.1 Policy Model, Storage & Mutability Invariants

To guarantee that neither Cloud `ORCH`, nor a cloud worker, nor a supervisor relay, nor a remote driver can ever flip local execution back on:

1. **Authoritative location: `policy.json` (not `board-settings.json` alone).**
   - Stored as top-level boolean `"allow_local_agents": false` (default **`false`** when `orch_where == "cloud"` is enabled; existing local-only installations default to **`true`** until toggled, with clear migration UX).
   - **Optional Phase-2 granularity:** Companion `"local_agent_mode": "off" | "confirm" | "on"` (derived cleanly: `allow_local_agents == False` always forces `"off"`; when `allow_local_agents == True`, `"confirm"` places any cloud-`ORCH`-requested local thread into `held: true` so the user must explicitly click **"Start on this PC"** in the local browser before any local process starts).
2. **Why `policy.json` wins over `board-settings.json`:**
   - Mutated **only** through user-authenticated `POST /api/policy` (`board/web.py:1497-1509`, excluded from `AGENT_PATHS`, never exposed on `/orch/v1/*`, never accessible to `X-Board-Relay` or `X-Board-Driver`).
   - Automatically hashed into `policy.signature()` (`board/policy.py:302`), audited in `decisions.jsonl` (`decision: "policy", source: "user"`), and triggers `decisions.redecide_waiting()`.
   - Already protected as a rights file by `RIGHTS_FILES` (`policy.py:3389`), `agents.edit_rules()["ask"]` (`agents.py:91`), and `file_verdict()` (`policy.py:4321`).
   - Surfaced directly in the Settings sheet (**Runs** / **Limits & Safety** tab, right beside `orch_where` and `default_where`) as a clear, prominent toggle backed by `POST /api/policy`.
3. **Immutable Launch Hard-Lock Override (Defense-in-Depth):**
   - Support environment variable `BOARD_ALLOW_LOCAL_AGENTS=0` at Board startup.
   - When set to `0`, `policy.allow_local_agents()` unconditionally returns `False` regardless of `policy.json` edits or UI clicks, and `runsettings.describe()` marks the setting `"locked": "locked off by BOARD_ALLOW_LOCAL_AGENTS=0"` (reusing the existing `s.get("locked")` mechanism in `board/runsettings.py:365-366`).
4. **Fix the `local_runs_max = 0` Trap (`board/runs.py:202-210`):**
   - Document and fix `local_cap()` so `0` is never mistaken for a kill-switch (either enforce `min=1` in `runsettings.py:79` or treat `allow_local_agents` as the sole authoritative switch while keeping `local_runs_max` strictly for concurrency throttling when local agents are allowed).

### 3.2 Exhaustive Local-Execution Choke-Point Matrix

Checking `allow_local_agents` only in `/api/threads/new` is **insufficient** because Board has **9 distinct code paths** that can spawn local processes. Enforcement MUST be layered at **both API admission AND the central `runs.py` launch choke point**:

| # | Local Execution Path | Repo Location | Behavior When `allow_local_agents == False` |
|---|---|---|---|
| **1** | New thread placement (`/api/threads/new`, `/orch/v1/threads/new`, `/api/threads/from-text`) | `board/cloud.py:205-216` (`place()`), `board/web.py:1947-2099` | **Fail closed (`403 local_agents_disabled`).** Never silently fall back to local PC when `cloud: false`, `local_why`, `engine: "pi"`, non-GitHub `cwd`, or missing cloud CLI is supplied. |
| **2** | Moving a cloud thread back to PC (`/api/threads/cloud`, `/orch/v1/threads/cloud`) | `board/cloud.py:236-320` (`set_cloud(on=False)`), `board/web.py:1418-1454` | **Hard refuse (`403 local_agents_disabled`).** |
| **3** | Switching engine to local-only engine (`pi`) (`/api/threads/engine`, `/orch/v1/threads/engine`) | `board/web.py:1472-1496`, `board/threads.py:change_engine` | **Hard refuse (`403 local_agents_disabled`)** if target engine has no subscription cloud runner. |
| **4** | **Central Run Launch Gate** (existing local threads woken by `/api/send`, `/orch/v1/send`, `/api/continue`, `/api/retry`, `startwhen.due`, `waits.due`, `continue_cut_off`, `sweep_queue`, `free_slots`) | **`board/runs.py:384-520` (`_start_run`) & `spawn()`** | **Mandatory final fail-closed gate:** Before spawning any non-cloud thread (`not t.get("cloud")`), abort with `local_agents_disabled`, log `decision: "local-run-blocked"`, keep message/thread paused (never auto-retried in a tight loop by `sweep_queue`), and surface clear `needs` line on the thread row. |
| **5** | Local `ORCH` fallback & parallel `intake` lane | `board/cloud.py:182-202` (`orch_place`), `board/runs.py:450-470`, `board/intake.py:455` | If `orch_where == "cloud"` and cloud provider is unavailable, **do NOT silently fall back to local `ORCH`!** Pause `ORCH` with explicit `needs` error. `intake.py` refuses all local forks. |
| **6** | Independent reviews (`spawn_review`, `place_review`, `engine_fallback`) | `board/reviews.py:192-410` | Force **`cloud_only=True`** globally for every review (including local-worktree reviews); if no cloud reviewer is available, hold review rather than spawning locally. |
| **7** | Probe threads (`probes.spawn`) | `board/probes.py:79-145` (`spawn_check`) | **Hard refuse** (`"probes require local PC execution, blocked by allow_local_agents=false"`). |
| **8** | Continuity failover (`continuity.failover`) | `board/continuity.py:669-680` | Force **`cloud_only=True`** globally (never fail over any thread to local PC or local Pi). |
| **9** | **Windows Staging Verification (`winverify.py`)** | `board/winverify.py:1749`, `board/web.py:1455-1471`, `/orch/v1/threads/win-verify` | **Hard refuse (`403 local_agents_disabled`)** by default, because `winverify` checks out and executes untrusted branch pytest code (`conftest.py` / test modules) on the local PC! *(Optional future sub-flag `allow_local_winverify_override` defaults `false`.)* |

#### Explicitly Classified Non-Agent Local PC Helpers (Not Blocked by `allow_local_agents`, Explicitly Audited)
To prevent hidden surprises, Board must explicitly classify two Board-internal PC mechanisms that do **not** run coding agents or untrusted repo code:
1. **Board-internal read-only one-shot LLM calls** (`board/decider.py`, `board/summaries.py`, `board/orch.py:reask_orch`, `board/steps.py` via `board/engines/oneshot.py`): Invoke `claude -p` / `codex` / `agy` / `pi` with `ENGINE_READ_TOOLS = ["Read", "Grep", "Glob"]` (no shell, no writes, `oneshot.py:6-9`). **Caveat:** If a user wants *zero* local CLI binaries invoked on the PC (e.g., laptop CPU/battery off), a separate future setting `internal_llm_where: "local" | "cloud"` can offload summaries/decider; document clearly in the Settings UI that `allow_local_agents` blocks coding agents, probes, reviews, and `winverify`, while Board's read-only internal summarizer/decider continues functioning.
2. **Board-executed PR merges (`board/cloudmerge.py`):** Runs `gh pr merge` / `gh api` directly from Board's Python process using verified `ownbranches` ownership, branch protection checks, green CI head SHA pinning, and `policy.rules_for` (`admin-merge`). Executes **zero** repository code on the PC. Controlled independently by `policy.json` (`merge-pr` tier and `repo_rules`), never bypassed by `allow_local_agents`.

### 3.3 Live Transition Semantics (`allow_local_agents: true → false`)
- **Immediate effect:** All new local spawns, queued local messages, probes, local reviews, and `winverify` triggers are blocked immediately on `POST /api/policy` commit.
- **In-flight local runs:** If local agent threads are currently executing when the user switches `allow_local_agents` off, Board returns `{"running_local": ["T12", ...]}`, blocks any follow-up queued messages on those threads, and presents an immediate confirmation prompt in Settings: **"Stop N running local agents now"** (calls `runs.stop_run()` + `peers.terminate_job()`) vs **"Let current turn finish, block further runs"**. This avoids silent data loss from abrupt mid-edit termination while offering 1-click immediate containment during an incident.

---

## 4. Rigorous Security Threat Model

### 4.1 Threat Actors & Trust Boundaries

```text
[Untrusted External World]          [Cloud VM Boundary]             [Bridge Boundary]           [User PC / Local TCB]
GitHub PRs, Issues, CI logs,   -->  Cloud ORCH VM              -->  Provider Egress Proxy  -->  PC Bridge (127.0.0.1:7829)
Worker replies, Repo files          (No hooks! Untrusted            + CF Tunnel/WAF             + Policy Gate (policy.json)
                                     runtime; 0 raw secrets;        (+ optional Keyhole VPS)    + board.db / User Disk
                                     read-only git access)                                      + Local Browser (127.0.0.1:7820)
```

We analyze five adversarial scenarios:
- **A1 (Indirect Prompt Injection into Cloud `ORCH`):** Attacker plants malicious instructions inside a GitHub PR diff, issue comment, CI log, README, or worker thread reply read by Cloud `ORCH`.
- **A2 (Compromised Cloud `ORCH` VM):** Attacker achieves arbitrary shell execution inside the cloud VM (via prompt injection + shell tool, malicious dependency, or cloud runtime bug) and attempts to steal credentials, forge requests, or pivot to the user's PC.
- **A3 (Network / Internet Attacker):** External attacker discovers `bridge.<domain>`, attempts credential brute-force, replay, SSRF, framing/smuggling attacks, or direct access to Board's web UI.
- **A4 (Confused-Deputy Escalation via `allow_local_agents: true`):** Prompt-injected Cloud `ORCH` attempts to trigger local PC execution (new local thread, waking existing local thread, switching engine to `pi`, triggering `winverify`, or answering a local permission card).
- **A5 (Compromised Local Agent when `allow_local_agents: true`):** Malicious or hijacked local agent attempts to wipe `board.db`, mutate `policy.json`/`allow_local_agents`, steal Bridge/relay keys, or escape `peers.py`.

---

### 4.2 Threat Domain 1: Credential & Token Custody

| Credential / Secret | Where It Lives | Accessible to Cloud VM? | Accessible to Local Agents? | Compromise Impact & Containment |
|---|---|---|---|---|
| **Browser Session Cookie (`config.SESSION`)** | Board RAM + User Browser (`HttpOnly; SameSite=Strict`) | **No** | No (refused by `peers.agent_of()`; cookie minting blocked at `GET /login`) | Never exposed on Bridge port `7829`. |
| **Local Relay Master Key (`data/runtime/relay-key`)** | PC disk (`0600`) + Board RAM | **No** (Bridge rejects `X-Board-Relay`) | Same-account read limit if `allow_local_agents: true`; **unreachable if `false`** | Rotate by deleting file + restart; Bridge never accepts it. |
| **Mobile Auth Secret (`BOARD_MOBILE_SECRET` / Bearer)** | PC env vars | **No** (Bridge rejects `X-Cogit-Auth` & `mobile_auth` Bearer) | Process env isolated from child `agent_env()`; same-account OS read risk if local agents run | Never given to Cloud VM or Keyhole. |
| **Cloud VM Bridge Bearer (`vm_token`)** | Cloud Provider Network Secret Vault (injected by egress proxy) + SHA-256 hash on PC/Keyhole | **No** (never in VM env/filesystem; injected outside VM) | Only hash stored on PC (`runtime/bridge-tokens.json`); raw token never on PC disk after initial 1-time display | Revoke token hash in PC UI / Keyhole (**1–5 s**). Does not grant user authority or work outside active `ORCH` lease. |
| **Keyhole → Board Ed25519 Key (Topology B)** | Private key in Azure Key Vault → Keyhole RAM only; **Public key only** in PC `drivers.json` | **No** | PC holds **public key only** (cannot forge requests) | Revoke key ID in PC `drivers.json` (**immediate**). |
| **Active-Turn Run Lease (`X-Board-Run-Lease`)** | Board RAM (`runs.py`) + current `ORCH` prompt | Yes (for current turn only) | No | Useless without egress-injected `vm_token` (or Ed25519 sig); auto-expires when `ORCH` turn ends or on stop. |
| **`cloudflared` Tunnel Token** | PC root/service-restricted config (outside `BOARD_DATA` & repos) | **No** | Same-account risk if local agents run under same user; isolated if `allow_local_agents: false` or Windows Service | Disable tunnel in Cloudflare Zero Trust (**seconds–2 min**). Tunnel alone cannot pass Bridge auth. |

#### Realistic Revocation-Delay SLA (No "Instant" Overclaims)
| Incident | Containment Action | Effective Block for New Requests | Residual Window |
|---|---|---|---|
| **Compromised Cloud `ORCH` turn** | Click **"Stop ORCH & Revoke Lease"** on local Board page | **< 1 second** (Board invalidates in-memory `lease.active = False`) | In-flight HTTP calls on PC Bridge finish within `5–30 s`; remote cloud VM itself stops on Antigravity ACP cancel, whereas Claude/Codex cloud VMs may keep running remotely until provider timeout **with zero Board Bridge access** (`docs/subscription-cloud.md`). |
| **Leaked/abused Cloud Environment `vm_token`** | Revoke token ID in Board UI / `keyhole-ctl revoke` | **1–5 seconds** | In-flight calls (`<= 30 s`). Zero rotation of Board cookies, mobile secrets, or GitHub tokens needed. |
| **Cloudflare Tunnel abuse / DDoS** | Disable tunnel route in Cloudflare Zero Trust or stop `cloudflared` on PC | **Seconds to ~2 minutes** edge propagation (`< 1 s` if `cloudflared` stopped locally) | Active TCP streams drop on `cloudflared` exit. |
| **Suspected local PC compromise (while `allow_local_agents: true`)** | Flip `allow_local_agents: false` + **"Stop running local agents"** + inspect `decisions.jsonl` | **< 1 second** for new spawns; `peers.terminate_job()` kills Windows Job Objects immediately | Any process already escaped via Scheduled Task / WMI / COM under the same OS account persists until OS remediation (`docs/relay.md:82-86`). |

---

### 4.3 Threat Domain 2: Prompt-Injection Blast Radius Across Cloud ↔ Local Boundary

| Capability / Attack Goal | Local `ORCH` (Today) | Cloud `ORCH` + `allow_local_agents = false` | Cloud `ORCH` + `local_agent_mode = "confirm"` | Cloud `ORCH` + `allow_local_agents = true` |
|---|---|---|---|---|
| **Read/exfiltrate local PC files (`~/.ssh`, `.env`, browser profiles)** | High if shell escapes hook (same OS account) | **BLOCKED** (no PC execution; Bridge exposes only allowlisted metadata) | **BLOCKED** unless user clicks "Start on this PC" on a held local thread | Medium (local worker runs under PC account; `never_touch` + `policy_hook` apply) |
| **Wipe or corrupt `board.db` / `data/`** | High via shell bypass of `policy.py:3554` (until G4 fixed) | **BLOCKED** (zero local execution; Bridge has no file/DB delete API) | **BLOCKED** unless user explicitly starts a local thread | Medium→Low once G4 patched + rolling `sqlite3.backup()` + OS ACLs |
| **Modify `policy.json`, `allow_local_agents`, `never_touch`, `board-settings.json`** | Blocked by `/api/policy` + `policy_hook` (speed bump) | **HARD-BLOCKED** (endpoints do not exist on Bridge; no PC disk access) | **HARD-BLOCKED** on Bridge | **HARD-BLOCKED** on Bridge; local worker blocked by `policy_hook` + `edit_rules` |
| **Approve `user`-only steps (`production`, `spend-big`, `change-credentials`, `accept-done`)** | Blocked by server (`_authed` / `grants.py`) | **HARD-BLOCKED** (Bridge principal is strictly `orchestrator`, never `user`) | **HARD-BLOCKED** | **HARD-BLOCKED** |
| **Discard threads or add `admin-merge` repo rules** | Blocked unless verbatim `user` quote (`discard.py`, `grants.py`) | **HARD-BLOCKED** (`repo-rules` disabled on Bridge; `discard` still requires verbatim `user` quote) | **HARD-BLOCKED** | **HARD-BLOCKED** |
| **Trigger PR merge via policy-delegated `orchestrator` authority** | Possible if policy sets `merge-pr: orchestrator` (`Approve for me` / `YOLO`) | **BOUNDED RESIDUAL RISK** (mitigated by `ownbranches`, `reviewgate.py`, and optional Cloud-`ORCH` policy cap) | **BOUNDED RESIDUAL RISK** | **BOUNDED RESIDUAL RISK** |
| **Dispatch spam / quota burn (cloud threads)** | Unbounded in prompt | **CAPPED** (Bridge enforces max `10` new threads/turn, `30`/hour, `60` sends/hour) | **CAPPED** | **CAPPED** |
| **Trigger untrusted code on PC via `winverify`** | Possible via `_may_orchestrate` | **HARD-BLOCKED** (`winverify` gated by `allow_local_agents`) | Requires explicit local approval | Bounded by `winverify.py` isolated staging worktree & minimal env |

#### Subtle Cross-Boundary Prompt-Injection Vectors & Mitigations
1. **Policy-Preset Amplification (`Approve for me` / `YOLO`):** In `board/runsettings.py:39-63`, `approve` sets `merge-pr: orchestrator` and `yolo` sets `close-thread: orchestrator`. A prompt-injected Cloud `ORCH` could instruct an existing cloud worker to push a backdoored PR and emit `MERGE REQUEST:`, or approve an orchestrator-tier step.
   - **Control:** Preserve `reviewgate.py` independent reviews on `medium`/`large`/`hierarchical` and sensitive paths; keep `ownbranches` cryptographic/log ownership checks (`cloudmerge.py:98-112`); and support an optional policy cap **`cloud_orch_max_preset: "strict"`** (or keeping `merge-pr` at `user` for sensitive repos when `ORCH` is remote).
2. **Fence Smuggling via Bridge Read Responses:** When Cloud `ORCH` calls `GET /orch/v1/threads/{tid}`, a malicious worker reply or PR comment could contain fake `<<END ...>>` markers or fake `The user wrote to you:` headers.
   - **Control:** Generate a fresh per-response cryptographic marker (`fence.new_marker()`) **server-side** in the Bridge projection and return `fence.json_lines()` / `fence.block()` formatted output, with `principal` emitted as structured metadata outside the untrusted text block.
3. **Confused-Deputy Local Thread Dispatch (when `allow_local_agents: true`):** Prompt-injected Cloud `ORCH` injects hidden instructions into `first_message` of a local thread (`cloud: false`) to exfiltrate local secrets.
   - **Control:** Default to **`local_agent_mode: "confirm"`** whenever `allow_local_agents` is turned on while `orch_where == "cloud"`. Every local thread created by Cloud `ORCH` enters `held: true` displaying the exact target repo, `local_why`, and `first_message` preview for a 1-click user review in the local browser before execution. Additionally, mark messages from Cloud `ORCH` with `from_cloud_orch: true` so `grants.orchestrator_sent()` never grants elevated local-setup/credential classes.

---

### 4.4 Threat Domain 3: Preventing Disk or `board.db` Wipe / Corruption

#### Verified Attack Surfaces Against `board.db` and Host Disk
1. **Shell-Hook Blind Spot (`board/policy.py:3554` — Verified Gap G4):**
   - Today, `board_own(command)` checks only `("runtime", "pending", "decisions", "runs")` under `BOARD_DATA`. A local agent running `rm -f data/board.db*`, `del /f /q C:\...\data\board.db*`, `sqlite3 data/board.db "DELETE FROM messages;"`, or `python -c "import pathlib; pathlib.Path('data/board.db').unlink()"` is **not flagged** by `board_own()`.
2. **WAL & Sidecar Corruption (`board/db.py:326-327, 430`):**
   - `board.db` runs in `PRAGMA journal_mode=WAL` with `PRAGMA synchronous=NORMAL` (and `FULL` on specific checkpoints, `db.py:1440`). Deleting or partially overwriting `board.db-wal` / `board.db-shm` while Board holds open transactions, or hitting `ENOSPC` (disk full) during a WAL checkpoint, can corrupt the database or lose uncheckpointed writes.
3. **Bridge Fan-Out Disk Exhaustion (Even with `allow_local_agents: false`):**
   - A runaway or prompt-injected Cloud `ORCH` rapidly calling `/orch/v1/threads/new` or `/orch/v1/send` could grow `board.db`, `decisions.jsonl`, and `data/runs/` logs until disk exhaustion triggers `ENOSPC`.
4. **Same-Account OS Filesystem Access (When `allow_local_agents: true`):**
   - Shell-string inspection in `policy_hook.py` is explicitly *"a speed bump, not a wall"* (`docs/never-touch.md:35`). Any obfuscated script (`base64 -d | sh`, `python -c`, `powershell -EncodedCommand`) running under the user's Windows/Linux account has OS-level write/delete permissions on `BOARD_DATA` unless OS ACLs separate the Board server account from agent subprocesses.

#### Five-Layer Storage Protection Architecture
1. **Primary Architectural Defense (Cloud `ORCH` + `allow_local_agents: false`):** Zero untrusted agents run on the PC → zero local processes can touch `board.db` or user directories.
2. **Immediate Patch to `board/policy.py:3554` (Phase 0):**
   - Expand `board_own(command)` to flag **any non-read-only shell command** referencing `BOARD_DATA` (normalized absolute **and** relative `data/` when `cwd` is under `HERE`), explicitly matching `board.db`, `board.db-wal`, `board.db-shm`, `board.lock`, `state.json`, `state.pending.json`, `state.pre-sqlite.json`, `drivers.json`, `decisions.jsonl`, `usage.jsonl`, `send-queue`, `cloud-requests`, `uploads`, `archive`, `runtime`, `pending`, `decisions`, `runs`, plus `sqlite3` write keywords (`DROP`, `DELETE`, `UPDATE`, `INSERT`, `VACUUM`, `PRAGMA`) targeting `board.db`.
   - Classify as `Verdict("refuse", ["machine-setup"], ...)` (hard refusal, never overridable by orchestrator go-ahead).
3. **Automated Rolling Verified `sqlite3.backup()` Snapshots (Phase 0):**
   - Add a lightweight backup routine in `board/db.py` using SQLite's online Backup API (`con.backup(dst_con)` — WAL-safe, never raw file copy of an active WAL DB!) running: (a) on startup before migrations, (b) every 60 minutes when state changed, and (c) before `selfupdate` restart.
   - Store rotating snapshots (e.g., last 24 hourly + 7 daily) in a sibling backup directory (`<BOARD_DATA>/../board-backups/` or configured `BOARD_BACKUP_DIR`), verify each snapshot with `PRAGMA quick_check`, mark completed snapshot files read-only (`0444` / Windows `R` attribute), and exclude the backup directory from `board/storage.py` cleanup pruning.
4. **Bridge Write Quotas & `ENOSPC` Circuit Breaker (Phase 2):**
   - Enforce strict Bridge ceilings: `MAX_BODY = 64 KiB`, `MAX_NEW_THREADS_PER_TURN = 10`, `MAX_NEW_THREADS_PER_HOUR = 30`, `MAX_SENDS_PER_TURN = 20`, `MAX_SENDS_PER_HOUR = 60`, `MAX_OPEN_THREADS = 100`.
   - Before admitting any mutating Bridge request, check `shutil.disk_usage(config.DATA).free` against `storage.critical_free_gb` (`board/runsettings.py:106`, default `5 GB`); if at/below critical threshold, **fail closed with `507 {"error": "disk_space_critical"}`** before writing to `board.db` or `decisions.jsonl`.
5. **Optional High-Assurance OS ACL Separation (Phase 4 — Only Needed When `allow_local_agents: true`):**
   - On Windows, run Board under a dedicated local account (or `NT SERVICE\Board`) owning `BOARD_DATA` and `board-backups` with NTFS ACLs denying `WRITE`/`DELETE` to the unprivileged agent user account (or AppContainer/Restricted Token). On Linux, run Board as dedicated user `board` (`0700` on `BOARD_DATA`) and spawn local agents under a separate unprivileged user. This turns the "speed bump" into a true kernel-enforced wall.

---

### 4.5 Threat Domain 4: Command / Hook Bypass & Peer-Boundary Collapse Risks

| Bypass Vector | Mechanism | Why Naive Designs Fail | Concrete Mitigation in This Blueprint |
|---|---|---|---|
| **1. Absence of Cloud Pre-Execution Hooks** (`board/engines/cloud.py:7-17`) | Cloud VMs run provider-managed runtimes; `policy_hook.py` / `pi_gate.py` cannot intercept tool calls; Codex & Antigravity Cloud omit remote tool events entirely. | Trusting prompt rules or a client-side hook inside the Cloud VM to restrict Bridge endpoints or block `cloud: false`. | **100% server-side enforcement on PC Bridge:** Dedicated `/orch/v1/*` allowlist, strict JSON schema validation, server-side `allow_local_agents` gate, logical `repo` map, rate limits, and `orchestrator`-only principal. |
| **2. Reverse-Proxy Peer Collapse** (`board/web.py:483-486, 521-547`, `docs/mobile-auth-contract.md:34-35`) | Forwarding `cloudflared`/Tailscale Serve directly to `127.0.0.1:7820` makes TCP source `127.0.0.1` and OS socket owner the proxy (`peers.agent_of() == ""`). | Defeats `is_loopback()`, tricks `GET /login` into minting `board_session_7820` cookie if `Host` is rewritten, and exposes `/api/*` user routes. | **Hard listener separation:** Never proxy `127.0.0.1:7820`. Bridge listens on separate `BOARD_BRIDGE_PORT` (`127.0.0.1:7829`) with `BridgeHandler` that has **zero** cookie/browser/mobile/relay code paths. |
| **3. Local `peers.py` Ancestry / Job Escapes** (`board/peers.py:18-21`, `docs/relay.md:80-94`) | When `allow_local_agents: true`, a local agent spawning a child via Windows COM / Scheduled Task / WMI / Service or Linux `env -i` loses its agent mark and appears as `""`. | Escaped process could read `runtime/relay-key` or `runtime/bridge-tokens.json`. | (a) `allow_local_agents: false` eliminates local agents entirely; (b) Bridge stores only **hashes** of `vm_token` (Topology A) or **public keys** (Topology B Ed25519), so reading PC files **cannot forge Bridge requests**; (c) Active-Turn Lease rejects requests outside an active cloud `ORCH` turn. |
| **4. Text-Directive Smuggling** (`board/cloudmerge.py:30`, `board/winverify.py:53`) | Untrusted PR/issue text echoed in Cloud `ORCH`'s final reply contains `MERGE REQUEST:` or `WINDOWS VERIFY REQUEST:`. | If parser didn't exclude `ORCH` or verify branch ownership, echoed text could trigger local merge or pytest. | Verified already excluded for `tid == "ORCH"` in `cloudmerge.py:68` and `winverify.py:1145, 1749`. Preserve this invariant with regression tests + `allow_local_agents` gate in `winverify.py`. |
| **5. `policy_hook.py` Command Obfuscation** (`docs/never-touch.md:35`) | Local agent uses `$(...)`, env variables, or inline Python/PowerShell to evade regex checks in `board/policy.py`. | Regex command classification is fundamentally bypassable by Turing-complete shells. | Treat `policy_hook.py` as defense-in-depth speed bump; rely on `allow_local_agents: false` (cloud isolation) for hard guarantees, plus Phase-0 `board.db` protection and Phase-4 OS ACL separation for local mode. |
| **6. Dual-Credential / Header Confusion** | Request sends both `X-Board-Bridge` and `Cookie`/`X-Board-Relay`/`X-Cogit-Auth` or duplicate `Authorization`/`Content-Length` headers. | Parser differential between Cloudflare/Keyhole proxy and Python `BaseHTTPRequestHandler`. | Fail closed (`400`/`403`) on any duplicate `Authorization`, `X-Board-Driver`, `X-Board-Run-Lease`, or `Content-Length` header, any `Transfer-Encoding`, or any presence of `Cookie`/`Origin`/`X-Board-Relay`/`X-Cogit-Auth`. |

---

### 4.6 Six-Layer Defense-in-Depth Control Matrix & Residual Risks

| Layer | Controls | Threats Neutralized |
|---|---|---|
| **L1 — Network & Listener Isolation** | Main `127.0.0.1:7820` untouched; separate `BOARD_BRIDGE_PORT` (`127.0.0.1:7829`, off by default); outbound `cloudflared` + Cloudflare WAF (`/orch/v1/*` only) or Keyhole + WireGuard/Tailscale; TLS 1.3; zero inbound firewall ports. | A3 (external scanning, browser UI exposure, reverse-proxy peer collapse). |
| **L2 — Zero-Secret Custody & Temporal Gating** | Provider egress Network Secrets (never in VM); SHA-256 hashed tokens / Ed25519 public keys on PC; Active-Turn Run-Lease bound to live `ORCH` `runId` + TTL; 120 s skew + nonce replay cache (Topology B); `peers.agent_of()` local-agent refusal. | A2 (VM secret theft), A3 (replay/forging), A5 (local key theft). |
| **L3 — Strict Bridge Contract & Quotas** | Explicit `/orch/v1/*` route allowlist; `orchestrator`-only principal; logical `repo` slugs (no raw host paths); `64 KiB` body cap; server-side `fence.py` spotlighting on reads; per-turn/hourly creation & send quotas; `ENOSPC` circuit breaker; idempotency keys via `BoardStore.reserve()`. | A1 (prompt injection escalation), A2 (API abuse / disk DoS), A3 (payload smuggling). |
| **L4 — Policy Kill-Switch (`allow_local_agents`)** | Stored in `policy.json` (page-only mutation, `policy.signature()`, optional `BOARD_ALLOW_LOCAL_AGENTS=0` env lock); enforced at API admission + `cloud.place()` + central `runs.py` launch gate + `probes.py` + `reviews.py` + `intake.py` + `continuity.py` + `winverify.py`; optional `local_agent_mode: "confirm"`. | A1, A2, A4 (eliminates cloud→local pivot and local code execution). |
| **L5 — Host, Hook & `board.db` Integrity** | Patch `policy.py:3554` to guard all `BOARD_DATA` & `board.db*` in shell commands; rolling verified `sqlite3.backup()` snapshots; read-only Cloud `ORCH` GitHub permissions; optional OS service-account ACL separation when local agents are enabled. | A5 (`board.db`/disk wipe), WAL corruption, repo vandalism from Cloud `ORCH`. |
| **L6 — Audit & Rapid Containment** | Correlated append-only `decisions.jsonl` (`source: "bridge"`, `driver`, `run_id`, `req_id`, `route`, `decision`); persistent UI status pill showing `Cloud ORCH` + `Local Agents: OFF/CONFIRM/ON`; 1-click **"Stop ORCH & Revoke Lease"** and **"Lock Local Agents OFF"** controls. | All (rapid detection, forensic trail, bounded dwell time). |

#### Explicit Non-Goals & Accepted Residual Risks
- **Compromised Local Owner Account:** If malware or an attacker already has full code execution under the user's Windows/Linux account outside Board, no single-account process boundary can stop it (`docs/relay.md:82`, `docs/design/peer-connections.md:107-108`).
- **Compromised Cloud Subscription Provider / Egress Proxy:** If Anthropic, OpenAI, or Google's cloud infrastructure itself is compromised, the provider holds the Network Secret and VM memory. Mitigation is strictly bounding Bridge authority to `orchestrator` + `allow_local_agents: false` + Active-Turn Lease.
- **Orchestrator-Tier Logic Mistakes Within Policy:** A prompt-injected Cloud `ORCH` can still issue bad *within-policy* instructions to cloud threads (e.g., opening unnecessary cloud PRs or requesting a routine merge if the user delegated `merge-pr` to `orchestrator`). Users requiring maximum safety should pair Cloud `ORCH` with the `restrict` policy preset (keeping `merge-pr: user`).
- **Offline PC Reachability:** Under Topologies A and B, if the user's laptop is powered off or asleep, `/orch/v1/*` returns `503` (the cloud runner hosted on the PC would already be paused while asleep anyway). True laptop-off orchestration requires migrating Board's server itself to an always-on VPS (a separate architectural track covered in `docs/design/remote-boards.md`).

---

## 5. Phased Implementation Recommendation

Each phase is independently testable, backward-compatible, and delivers immediate security value before exposing any network surface.

### Phase 0 — Urgent Local Storage & Hardening Prerequisites *(Size: small–medium; zero network exposure)*
- **Files:** `board/policy.py`, `board/db.py`, `board/runs.py`, `board/runsettings.py`, `board/app.py`, `tests/test_policy_data_protection.py`, `tests/test_db_backup.py`.
- **Work:**
  1. Patch `board/policy.py:3554` (`board_own()`) to refuse non-read-only shell commands targeting `board.db*`, `state*.json`, `drivers.json`, `send-queue`, `cloud-requests`, `decisions.jsonl`, `usage.jsonl`, or `BOARD_DATA` directory deletions.
  2. Add rolling WAL-safe `sqlite3.backup()` + `PRAGMA quick_check` snapshots (startup, hourly dirty tick, pre-restart) in `board/db.py`, excluded from `board/storage.py` cleanup.
  3. Fix `board/runs.py:202-210` (`local_cap()`) / `board/runsettings.py:79` so `local_runs_max` has explicit `min=1` (eliminating the silent `0 -> 16` trap).
- **Real-Behavior Verification:** Real `policy_hook.py` subprocess invocations against `rm data/board.db`, `sqlite3 data/board.db "DROP TABLE ..."`, and Windows `del` / PowerShell `Remove-Item`; real SQLite WAL write + `backup()` + simulated corruption + restore parity check (`db.verify_parity`). *(Windows staging verify required: touches `policy_hook.py`/`board/policy.py`.)*

### Phase 1 — `allow_local_agents` Policy Toggle & Universal Launch Choke Point *(Size: medium; zero network exposure)*
- **Files:** `board/policy.py`, `board/cloud.py`, `board/runs.py`, `board/probes.py`, `board/reviews.py`, `board/intake.py`, `board/continuity.py`, `board/winverify.py`, `board/web.py`, `board/runsettings.py`, `static/board.js`, `static/index.html`, `tests/test_allow_local_agents.py`, `tests/browser/test_ui_e2e.py`.
- **Work:**
  1. Add `allow_local_agents: bool` to `policy.json` (plus optional `BOARD_ALLOW_LOCAL_AGENTS=0` env hard-lock) and expose it in Settings UI (follow `design-board` skill for any UI addition, then verify with Playwright screenshots).
  2. Enforce fail-closed `allow_local_agents == False` across all 9 choke points in Section 3.2: `cloud.place()`, `cloud.orch_place()`, `cloud.set_cloud()`, `web.py` (`/api/threads/new`, `/cloud`, `/engine`, `/win-verify`), central `runs._start_run()`, `probes.spawn_check()`, `reviews.py` (`cloud_only=True`), `intake.py`, `continuity.failover()`, and `winverify.py`.
  3. Implement live transition UX (`true -> false` warning + optional **"Stop N running local agents"** action).
- **Real-Behavior Verification:** Real local Board HTTP server (`BOARD_DATA` isolated) proving that with `allow_local_agents: false`: (a) `POST /api/threads/new` with `cloud: false`, `local_why`, `engine: "pi"`, or non-repo `cwd` returns `403` and spawns 0 processes; (b) waking a pre-existing local thread via `/api/send`, `/api/continue`, `sweep_queue`, or `startwhen` spawns 0 processes; (c) `POST /api/threads/win-verify`, `probes.spawn`, and `reviews` fallback all fail closed; (d) `ORCH` and `X-Board-Relay` cannot mutate `allow_local_agents` via `/api/policy` (`403`); (e) Playwright screenshot verification of the Settings toggle & locked state.

### Phase 2 — Dedicated Bridge Listener (`/orch/v1/*`) + Active-Turn Run Lease *(Size: medium–large)*
- **Files:** `board/bridge.py` (new flat module), `board/app.py`, `board/runs.py`, `board/drivers.py`, `board/prompts.py`, `tests/test_orch_bridge.py`.
- **Work:**
  1. Implement `board/bridge.py` with `BridgeHandler` bound to optional `BOARD_BRIDGE_PORT` (`127.0.0.1:7829`, off by default), serving strictly `/orch/v1/*` with fail-closed framing (`<= 64 KiB`, no `Transfer-Encoding`, no `Cookie`/`Origin`/`X-Board-Relay`/`X-Cogit-Auth`).
  2. Implement Active-Turn Run-Lease issuance/revocation in `board/runs.py` for cloud `ORCH` runs, SHA-256 hashed token store (`runtime/bridge-tokens.json`), and Ed25519 `X-Board-Driver` v2 verification hook (reusing `board/drivers.py` role table).
  3. Implement fenced read projections (`/orch/v1/summary`, `/orch/v1/threads/{tid}`, `/orch/v1/workspaces`), logical `repo` resolver, per-turn/hourly quotas, `ENOSPC` disk circuit breaker, and correlated `decisions.jsonl` audit records.
- **Real-Behavior Verification:** Two real live listeners (`7820` + `7829`) on isolated `BOARD_DATA`: prove every forbidden `/api/*` and page route returns `404`/`403` on `7829`; prove requests fail closed without an active cloud `ORCH` lease and fail immediately after lease revocation; prove a local Board agent process calling `7829` with valid credentials is refused (`403` via `peers.agent_of()`); prove `board/fence.py` neutralizes injected `<<END ...>>` markers in worker replies; prove rate limits and `allow_local_agents: false` reject abuse with real SQLite persistence.

### Phase 3 — Zero-Secret `board-bridge` Tool, Cloud `ORCH` Prompt & Tunnel/Keyhole Wiring *(Size: medium)*
- **Files:** `scripts/board_bridge.py` (stdlib CLI + optional stdio MCP wrapper), `prompts/orchestrator-cloud-prompt.md` (or cloud addendum in `board/prompts.py`), `docs/cloud-orch-setup.md` (Cloudflare Tunnel + WAF + provider Network Secret runbook; Keyhole Topology B integration).
- **Work:**
  1. Build dependency-free `scripts/board_bridge.py` reading `BOARD_BRIDGE_URL` and `BOARD_RUN_LEASE` (holding zero auth secrets; relying on provider egress-proxy Network Secret injection) and printing fenced JSON/text output.
  2. Wire Cloud `ORCH` prompt generation in `board/prompts.py` when `t.get("cloud")` is true, and document read-only GitHub environment configuration for Cloud `ORCH`.
  3. Add operator runbook & live smoke test verifying end-to-end Cloud `ORCH` dispatch (Cloud `ORCH` → Provider Egress Proxy → `cloudflared`+WAF → `127.0.0.1:7829` → creates a cloud worker thread → verifies `allow_local_agents: false` blocks a local dispatch attempt → turn ends → lease immediately rejects subsequent calls).

### Phase 4 — Optional Hardening Extensions *(Size: medium; user-opted)*
- **Work:**
  1. Add `local_agent_mode: "confirm"` so Cloud `ORCH` can propose local PC threads that pause in `held: true` until the user explicitly clicks **"Start on this PC"** in the local browser.
  2. Add optional `cloud_orch_max_preset` policy ceiling (e.g., keep `merge-pr` user-gated on sensitive repos when `ORCH` runs in the cloud).
  3. Upgrade Keyhole ↔ PC Bridge transport (Topology B) to Ed25519 asymmetric keys (`cryptography`) so the PC stores public keys only.
  4. Document and script optional OS service-account ACL separation (`NT SERVICE\Board` / dedicated Linux `board` user) for users who run with `allow_local_agents: true` and want kernel-enforced `board.db` protection.

---

## 6. Open Product Decisions for the Owner

Before starting Phase 1–3 implementation, three explicit owner choices shape defaults:

1. **Default behavior when `orch_where` is switched to `"cloud"`:** Should switching `ORCH` to the cloud automatically default `allow_local_agents` to `false` (strictest zero-local-access posture), or keep it `true` / `"confirm"` until manually toggled? *(Recommendation: default `allow_local_agents: false` when `orch_where == "cloud"`, with an explicit toggle to `"confirm"` or `true` when local PC work is wanted.)*
2. **Initial bridge transport topology:** Start with **Topology A** (local `cloudflared` + Cloudflare WAF → PC `127.0.0.1:7829`, zero VPS required) or wait for **Topology B** (VPS provider Keyhole VPS + WireGuard/Tailscale + Ed25519)? *(Recommendation: implement the shared `BridgeHandler` in Phase 2 so Topology A works immediately and Topology B plugs in cleanly once Keyhole is deployed.)*
3. **Remote `winverify` behavior under `allow_local_agents: false`:** Confirm that `allow_local_agents: false` should also block local `winverify` staging pytest runs (since pytest executes repository code on the PC), rather than carving out an exception by default. *(Recommendation: block `winverify` whenever `allow_local_agents: false`.)*

---

## 7. Addendum of 19 Dec 2026 — Reconciliation With Federation (`main` `1cd2cc8`)

Sections 1–6 were written against `2f4a97e`. Since then, SQLite Phase 3 federation landed (#947, hardened in #967): `board/federation.py`, `board/federation_http.py`, `board/federation_crypto.py`, `board/federation_transport.py`. It is **opt-in** (`federation.enabled = false`, `remote_port = 0` by default; `docs/persistence.md` §"Phase 3 multi-VPS federation"), but it changes the blueprint in two ways: it already provides most of the proposed Phase 2 listener, and it opens a remote-to-local execution path that the `allow_local_agents` choke point (§3.2) must cover. The changes to `board/web.py` (+299 lines, hold/waiting/ORCH fast-route work) and `board/peers.py` (+2 lines, `_win_started` rejects exited processes) since `2f4a97e` do not change any finding in §1.2. G2 (`runs.local_cap`, `runs.py:202-210`) and G4 (`policy.board_own`, `policy.py:3535-3555`, still checks only `runtime|pending|decisions|runs`) remain open on `1cd2cc8`.

### 7.1 What Federation Already Provides Toward the Bridge `[Repo-verified]`

| Proposed in §2.4 / Phase 2 | Federation on `main` | Gap remaining for Cloud `ORCH` |
|---|---|---|
| Dedicated listener, separate from `web.H`, off by default | `federation_http.RemoteFederationServer`, bound only when `remote_port > 0`, default host `127.0.0.1` (`federation.py:137-196`) | None; reuse instead of building `board/bridge.py` from scratch. |
| Ed25519 asymmetric auth, public keys only on the receiving board | `federation_crypto` (`cryptography` Ed25519), durable revocations, `ReplayCache` | No **active-turn run lease**: a `manager` key is valid for as long as it is trusted, not just while a Cloud `ORCH` turn runs (§2.3). |
| Body cap, no cookies, refuse local agents | `MAX_REMOTE_BODY = 1 MiB`; `_refuse_local_agent()` uses `peers.agent_of()` on loopback callers (`federation_http.py:181-198`) | §2.4 proposed 64 KiB for bridge calls; acceptable to keep 1 MiB for federation but cap `/orch/v1`-equivalent ops lower. |
| Exact op allowlist + role table | `OP_ROLES`: `thread.create/update/status/send` for `manager|master|owner`; `thread.delete` owner-only; field allowlists `REMOTE_THREAD_CREATE_FIELDS` etc. (`db.py:22-25`) | No hold/wait/batch/summary-read ops yet. `thread.create` accepts `engine` and `where` but **not** `cloud`, so placement cannot be expressed or enforced (below). |
| Remote words never confer user authority | `thread.send` forces `state: "queued"`, `principal: <federation principal>`, `untrusted_remote: True` (`db.py:2076-2105`) | The `untrusted_remote` flag is **written but read nowhere** outside `db.py`/`federation*.py`. |

**Revised recommendation:** Phase 2 should **extend federation** (an `orch` role or a `manager` sub-scope with run-lease binding, plus read-projection ops) rather than add a third listener next to `web.H` and `federation_http`. Two listeners with overlapping authority double the audit surface for no benefit.

### 7.2 New Finding G7 — Federation Message Starts a Local PC Agent Run `[Live-verified]`

**Path.** `federation_http._execute_command` → `db.apply_remote_command_ex` (`thread.create` / `thread.send`) → `federation.reconcile_live_mutation` (`federation.py:973-991`) copies the thread and appends the queued message to live `store.state` → `runs.sweep_queue` (registered in `orch.WATCHES`, `app.py:332`) → `runs.stranded()` picks any queued message older than `SWEEP_AFTER` (20 s) on a thread that is not running or held → `runs.start_run(tid, m)`. Federation-created threads carry no `cloud` key, so `runs.counts_locally()` (`runs.py:212-215`) and the launcher treat them as **local** runs on the PC.

**Reproduction (19 Dec 2026, isolated `BOARD_DATA`, `start_run` stubbed to record calls).** Calling `reconcile_live_mutation` with a `thread.create` mutation (`engine: "claude"`, no `cloud`) followed by a `thread.send` mutation (`source: "federation"`, `untrusted_remote: True`), then `runs.sweep_queue()`, returned `['T9']`, and `start_run` was called with the federation message: `('T9', 'federation', True)`.

**Further exposure on the same path `[Repo-verified, not live-tested]`:**
- `thread.send` is not refused for `thread_id == "ORCH"` (only `create`/`delete` are, `db.py:2000, 2141`). A queued federation message on `ORCH` is picked up by `intake` (`intake.py:100, 346`) and wakes the **local** orchestrator with remote text.
- `thread.send` to any existing local thread queues remote text that the next local run of that thread reads as a normal turn.

**Impact.** Anyone holding a trusted `manager`/`master` federation key, or a prompt-injected agent that drives one (for example a VPS-hosted `ORCH`), can start arbitrary-prompt agent runs on the user's PC, including in the user's repositories, under the PC's policy hook but with no user present. This is exactly the cross-boundary blast radius §4.3 warns about. It is mitigated today only by federation being off by default and keys being explicitly trusted.

**Rule (owner decision, 19 Dec 2026):** a federation message never starts a local agent run on the PC without an explicit click by the user on the PC. This holds for every message carrying `untrusted_remote: True` or `source: "federation"`, for every trusted board and role, and regardless of `allow_local_agents`. There is no Settings exception for trusted boards. Such a message holds the thread and raises a card, and only a click in the local browser starts the run.

**Prerequisite for enabling federation with a `manager` key:** the rule above, and controls 1–4 and 6 below, must be implemented and covered by tests first. Until then, trust no `manager`/`master` federation key on a board that runs local agents.

**Required controls (fold into Phase 1, before anyone enables federation with a `manager` key):**
1. `allow_local_agents` must be checked in `runs.start_run` (the universal choke point in §3.2), so it also stops `sweep_queue` starts; federation must not be the exception.
2. Independently of the toggle, a message carrying `untrusted_remote: True` (or `source: "federation"`) never starts a **local** run without an explicit click on the PC (the rule above): hold the thread (`held`) and raise a card, matching the proposed `local_agent_mode: "confirm"` (moved from Phase 4 into Phase 1 for federation).
3. Refuse `thread.send` to `ORCH` from federation, mirroring the existing create/delete refusals; offer a dedicated, fenced `orch.note` op if remote boards need to inform `ORCH`.
4. Make `thread.create` placement explicit: accept a `cloud: true` field (or map `where`), and refuse remote creation of local threads when `allow_local_agents` is false.
5. `reconcile_live_mutation` assigns the SQLite thread body over the live thread wholesale (`threads_map[tid] = dict(mutation["thread"])`). If the debounced save of live state into `board.db` lags, live-only keys (`cloud`, holds, `stop`) could be overwritten for that window. Merge only the allowlisted fields instead. *(Not reproduced; flagged for a test.)*
6. Regression test: the reproduction above with real `start_run`, asserting no local process starts while `allow_local_agents: false` or while the message is `untrusted_remote`.

### 7.3 Effect on the Phased Plan

- **Phase 0:** unchanged (G4 `board_own()` data-path gap is still open).
- **Phase 1:** add the G7 rule and controls 1–4 and 6; this is the gate before any `manager` federation key is trusted. `allow_local_agents` in `runs.start_run` now protects two remote ingress paths (cloud `ORCH` dispatch and federation), not one.
- **Phase 2:** build on `federation_http` (Ed25519, role table, field allowlists, local-agent refusal) and add the run lease, read projections, quotas and the `orch` scope, instead of a new `board/bridge.py` listener.
- **Phase 3–4:** unchanged, except that the `local_agent_mode: "confirm"` hold becomes the default handling for `untrusted_remote` messages.

### 7.4 Owner Decision Recorded

4. **Federation and local runs (decided 19 Dec 2026):** An `untrusted_remote` message never starts a local agent run without an explicit click on the PC. No trusted-board exception. Implementing this is a prerequisite for enabling federation with a `manager` key (see the G7 rule in §7.2).

### 7.5 Status

- Controls 2, 3 and 4 (the click-only release of a federated message, the refused `thread.send` to ORCH, and
  `cloud` on `thread.create`) are in `board/federation_guard.py`, `board/db.py` and `board/federation_http.py`.
- Federation is switched per board in Settings (`federation.mode`: `off`, `master`, `node`). It is off by default,
  and the switch never turns it on by itself. A master lists its nodes' threads read-only and places a new thread on
  a node in that node's cloud ([persistence.md](../persistence.md#switching-it-on-per-board)).
