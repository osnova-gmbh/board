# Zero-Copy-Paste Credential Broker & Hetzner Private-Repo CI Runners (`osnova-gmbh`)

*15 Dec 2026 — Read-only architecture and evidence blueprint. Nothing in this document has been provisioned or deployed; no workflows have been migrated; no raw credentials are stored or requested.*

Companion runnable artifacts in [`docs/research/hetzner-runners/`](./hetzner-runners/):
- [`cloud-init.yaml`](./hetzner-runners/cloud-init.yaml) — Ubuntu 24.04 runner host bootstrap (GPG-pinned APT repos, per-slot Docker bridges, reboot-persistent netfilter rules, secret-free stdin JIT launcher, ownership-scoped cleanup).
- [`provision-hetzner-runner.sh`](./hetzner-runners/provision-hetzner-runner.sh) — Operator workstation script using `hcloud` CLI with Azure Key Vault token lookup, fail-closed existing firewall verification, and stockout fallback.
- [`inventory-private-repos.sh`](./hetzner-runners/inventory-private-repos.sh) — Read-only `gh api` helper for an owner session with org read access to complete the 5-repo workflow, Trunk, org-plan, and billing inventory.

---

## 1. GitHub Read-Access Audit & Workflow Inventory

### 1.1 Authenticated Read-Only Probe Results (Cloud VM Scope)

Read-only `gh api` probes against the five named private repositories and organization settings (without printing tokens or modifying sign-ins) returned:

| Target | Endpoints Probed | HTTP | Exact Response |
|---|---|---|---|
| `osnova-gmbh/agent-db` | `repos/...`, `contents/.github/workflows`, `contents/.trunk/trunk.yaml` | **403** | `{"message":"Resource not accessible by integration","status":"403"}` |
| `osnova-gmbh/cogit-library` | `repos/...`, `contents/.github/workflows`, `contents/.trunk/trunk.yaml` | **403** | `{"message":"Resource not accessible by integration","status":"403"}` |
| `osnova-gmbh/cogit-saas-migrate` | `repos/...`, `contents/.github/workflows`, `contents/.trunk/trunk.yaml` | **403** | `{"message":"Resource not accessible by integration","status":"403"}` |
| `osnova-gmbh/cogit-core` | `repos/...`, `contents/.github/workflows`, `contents/.trunk/trunk.yaml` | **403** | `{"message":"Resource not accessible by integration","status":"403"}` |
| `osnova-gmbh/cogit-app` | `repos/...`, `contents/.github/workflows`, `contents/.trunk/trunk.yaml` | **403** | `{"message":"Resource not accessible by integration","status":"403"}` |
| `osnova-gmbh` org metadata | `GET /orgs/osnova-gmbh` | **200** | `plan: null`, `owned_private_repos: null`, `public_repos: 3` |
| `osnova-gmbh` org admin/billing | `actions/runner-groups`, `settings/billing/actions`, `actions/permissions` | **403** | `{"message":"Resource not accessible by integration","status":"403"}` |

**Unverified items requiring owner-side read access (run [`inventory-private-repos.sh`](./hetzner-runners/inventory-private-repos.sh)):**
1. Per-repo `runs-on`, OS matrices, `sudo`/`apt-get`/Playwright dependencies, Docker-in-Docker/service container usage, artifact/cache sizes, and `.trunk/trunk.yaml` `required_statuses` across the 5 private repos.
2. `osnova-gmbh` GitHub organization plan tier (Free vs. Team).
3. SKU breakdown of the supplied \$73.33 Dec 2026 net billing baseline (Linux compute vs. Windows/macOS compute vs. Copilot review compute vs. Actions artifact/cache storage).

### 1.2 Accessible Public Baseline (`osnova-gmbh/board` — Stays on Free GitHub-Hosted Runners)

Verified directly against `main` (commit `41de9fe`, PR `#584`) in [`.github/workflows/checks.yml`](../../.github/workflows/checks.yml), [`.github/workflows/nightly-fuzz-mutation.yml`](../../.github/workflows/nightly-fuzz-mutation.yml), and [`.trunk/trunk.yaml`](../../.trunk/trunk.yaml):

- **Runners & Matrix:** `ubuntu-latest` (`lint`, `ui-gate`, `tests`, nightly `fuzz`/`mutation`/`uat`) and `windows-latest` (`tests` matrix).
- **Exact Concurrency & Trigger Semantics (`.github/workflows/checks.yml`, lines 3–18, 35–44, 55, 79):**
  - Triggers: `push.branches: [main]` (intentionally omits `trunk-merge/**` so Trunk draft PRs do not trigger duplicate `push` + `pull_request` runs), `pull_request`, `merge_group`, `workflow_dispatch`.
  - Concurrency group: `checks-${{ github.event.pull_request.number || github.ref }}`.
  - `cancel-in-progress: ${{ github.event_name == 'pull_request' && !startsWith(github.head_ref, 'trunk-merge/') }}`:
    - Regular `pull_request`: `cancel-in-progress = true` (a new push to the same PR cancels its earlier in-progress run; note that if Trunk Dynamic CI "Run Before Queue" were ever enabled, Trunk warns `cancel-in-progress: true` on PRs cancels RBQ runs on push).
    - Trunk draft PR (`pull_request` where `head_ref` starts with `trunk-merge/`): each draft PR gets its own `checks-<draft-pr-number>` group with `cancel-in-progress = false` (parallel across queued draft PRs, never cancels an in-progress queue run), **and** bypasses path filtering (`paths` step skipped; full `ui-gate` and both `ubuntu-latest` + `windows-latest` matrix jobs run).
    - `push` to `main`: `group = checks-refs/heads/main`, `cancel-in-progress = false` (serializes `main` runs; never cancels an active `main` run, queueing only the newest pending run).
    - `merge_group` / `workflow_dispatch`: `cancel-in-progress = false`.
- **Host / OS-Package Pattern to Watch in Private Repos:** `ui-gate` and nightly `uat` run `playwright install --with-deps chromium` (invokes `apt-get` as root/`sudo`). Under hardened containers (`--cap-drop=ALL --security-opt=no-new-privileges:true`), `sudo` is blocked, so any private repo using `sudo` or Playwright system deps must use a pre-baked derived runner image.
- **Trunk Required Statuses (`.trunk/trunk.yaml`):** `lint`, `ui-gate`, `tests (ubuntu-latest)`, `tests (windows-latest)`.

---

## 2. Reconciled Architecture Across All Five VM Providers

### Decision: **Option A — Azure Key Vault Standard (Root Store) + Native Identity / Azure Arc Free Core MI + Keyhole Blind Header-Injecting Proxy + Host-Supervised Ephemeral JIT Docker Runners**

Option B (self-hosted OpenBao) and Option C (hybrid AKV + OpenBao) are rejected at current scale (consistent with [`docs/design/remote-boards.md`](../design/remote-boards.md)): OpenBao adds unseal-key custody, Raft/Postgres backups, upgrades, and an availability dependency without preventing untrusted LLM VMs from seeing secrets better than a blind proxy. Revisit OpenBao only when issuing dozens of per-customer PKI certificates or dynamic DB credentials.

```text
                       ┌───────────────────────────────────────────────┐
                       │        AZURE KEY VAULT STANDARD (Root)        │
                       │  RBAC + Soft-Delete + Purge Protection + Logs │
                       │  1 copy of each secret: hetzner-api-token,    │
                       │  gh-runner-app-pem, openrouter-key, etc.      │
                       └───────────┬──────────────────────┬────────────┘
                                   │                      │
                 Native Managed ID │                      │ Azure Arc Free Core Plane
                 / GitHub OIDC WIF │                      │ (himds 2-step challenge auth)
                                   ▼                      ▼
                ┌──────────────────────┐   ┌─────────────────────────────────────────────┐
                │  1. AZURE WORKLOADS  │   │  5a. HETZNER CONTROL-PLANE VPS (Dedicated)  │
                │  Direct AKV RBAC     │   │  ┌───────────────────────────────────────┐  │
                │  (0 static secrets)  │   │  │ KEYHOLE BLIND CREDENTIAL PROXY        │  │
                └──────────────────────┘   │  │ - RAM-only 5m AKV cache (no disk)     │  │
                                           │  │ - Strict (caller, svc, method, path)  │  │
       ┌───────────────────────────────────┤  │   allowlist + pinned upstream origins │  │
       │ Private Overlay Mesh              │  │ - Server-side runner-group & label    │  │
       │ WireGuard ($0) OR                 │  │   pinning (checks allows_public=false)│  │
       │ Tailscale Standard ($8/user/mo)   │  │ - Daily spend/rate caps + JSONL audit │  │
       ▼                                   │  └────────┬─────────────────────┬────────┘  │
┌─────────────────────────────┐            │           │ Outbound HTTPS      │ CF Tunnel │
│ 5b. HETZNER RUNNER HOST(S)  │            │           │ (Injected real      │ + WAF     │
│ Host systemd supervisor:    │            │           │  Authorization hdr) │ (no 2-hdr │
│ - /etc/gha-runner/env (0600)│            │           ▼                     │ CF Access │
│ - curl --config <FD> (no    │            │  [OpenRouter, GitHub API,       │ on /svc/*)│
│   Bearer in argv)           │            │   Telemetry, Registries]        │           │
│ - Sends ONLY {hostname,slot}│            └─────────────────────────────────┼───────────┘
│ - Stdin pipe -> runner env  │                                              │
│   (no JIT in argv/inspect)  │               Single-Header Bearer Auth      │
│ - Per-slot /29 bridge nets  │               (keyhole.<domain>/svc/*)       │
│   (br-gha1..12, icc=false)  │    ┌─────────────────────────┬───────────────┴────────────────┐
└─────────────────────────────┘    ▼                         ▼                                ▼
                     ┌────────────────────────┐ ┌─────────────────────────┐ ┌──────────────────────────┐
                     │ 2. ANTIGRAVITY CLOUD   │ │ 3. CODEX CLOUD (Current)│ │ 4. CLAUDE CLOUD          │
                     │ - Native GitHub plugin │ │ - Reusable env ONLY     │ │ - Dedicated GitHub proxy │
                     │ - 1 Network secret     │ │   (NOT Legacy)          │ │   (REST only; no GraphQL)│
                     │   locked to keyhole    │ │ - 1 Network secret      │ │ - 1 Network secret       │
                     │   host (Bearer hdr)    │ │   placeholder->proxy    │ │   locked to keyhole host │
                     └────────────────────────┘ └─────────────────────────┘ └──────────────────────────┘
```

### 2.1 Per-Provider Credential Injection Matrix (Primary-Doc Verified)

| # | Provider | Verified Credential Injection Mechanism | Verified Constraints |
|---|---|---|---|
| **1** | **Azure** (VMs, ACA, Functions) | Native System/User-Assigned Managed Identity + Entra RBAC to AKV; GitHub Actions OIDC → Entra WIF. | Native MI is Azure-only; WIF requires exact OIDC `iss`/`sub`/`aud` claims. |
| **2** | **Antigravity Cloud** | **Network secrets** (global or per-project): host proxy injects Bearer/custom header/Basic/cookie/query param only on outbound requests to `allowed-hosts` (secret never enters VM). Built-in OAuth plugins swap stand-in token files (`/opt/antigravity/tokens`, live-observed in this VM). | Requires personal Google Account on Google AI Pro/Ultra (not Google Workspace/Cloud business accounts). Do not place secrets in setup scripts. |
| **3** | **Codex Cloud** | **Current Codex Cloud (reusable environments):** **Network secrets** (`Key`, `Value`, `Allowed domains`) supply a placeholder inside the container and substitute the real value in the egress proxy for allowed domains (auto-adding environment-owned destinations to restricted internet access). | **Codex Cloud (Legacy)** (being deprecated, still used for Code Review & Linear/GitHub integrations) exposes secrets at setup time only and strips them before the agent phase — incompatible with runtime Keyhole calls. |
| **4** | **Claude Cloud** | **Network secrets** (Anthropic-hosted environments on Pro/Max/Ultra/Team/Enterprise): proxy attaches header after request leaves VM; hosts on network secrets remain reachable even at `Network access: None`. GitHub uses a separate GitHub proxy. | • **1 secret per host:** *"For a host two secrets share, the agent proxy sends only one of them"* — so `/svc/*` uses **1** `Authorization: Bearer` header behind `cloudflared` + Cloudflare WAF (no 2-header CF Access Service Token on the same host).<br>• Never injected during setup scripts, for GitHub, `api.anthropic.com`, or public registries.<br>• GitHub proxy blocks GraphQL (`gh pr`/`gh issue` → `403`; use REST `gh api`).<br>• Unavailable on self-hosted Claude environments or orgs with CMEK. |
| **5** | **Hetzner Cloud VPSs** | **Control-plane VPS:** Azure Arc-enabled Servers (free core plane) System-Assigned Managed Identity → AKV (`himds` group + 2-step `/var/opt/azcmagent/tokens/` challenge file).<br>**Runner VPS:** Root-only Keyhole token over WireGuard/Tailscale (`curl --config <FD>`) requesting a server-pinned JIT config. | Arc requires one-time interactive login or `Azure Connected Machine Onboarding` SP (discarded post-enroll) and paid Arc add-ons kept **disabled**. Runner VPS never holds AKV or GitHub App credentials. |

### 2.2 Trust Tiers (Never Inside Untrusted LLM VMs)

- **Tier 0 (Owner PC / Control-Plane VPS ONLY — never in LLM VMs, never behind a wildcard proxy):** Hetzner Cloud API token, Azure Subscription/AKV admin creds, GitHub App private key / org admin PAT, Cloudflare admin/DNS tokens, SSH private keys, Tailscale reusable auth keys, production DB admin credentials.
- **Tier 1 (Blind-Proxied via Keyhole `/svc/*`):** OpenRouter/LLM eval keys (with per-caller daily spend caps), read-only telemetry/observability APIs, private package read tokens.
- **Tier 2 (Native Scoped OAuth / Ephemeral CI Tokens):** Provider GitHub connectors, GitHub Actions `GITHUB_TOKEN`, GitHub Actions OIDC → Entra WIF.

---

## 3. Security Model, Broker Policy, Explicit Assumptions & Realistic Revocation Delays

### 3.1 Broker-Side Runner-Group Restriction (Defense Against Compromised Runner Host)

`gha-jit-runner.sh` sends **only** `{"hostname": "<host>", "slot": <1..12>}` to Keyhole's overlay-only endpoint `POST /ops/v1/github/jitconfig`. The future Keyhole implementation must enforce all policy server-side (no production broker implementation is delivered by these artifacts):
1. Maps the authenticated `KEYHOLE_HOST_TOKEN` to a static host record: `{org: "osnova-gmbh", allowed_slots: 1..12, runner_group_id: <pinned-private-id>, labels: ["self-hosted","linux","x64","hetzner-private"], work_folder: "_work"}`. Any extra client fields (`runner_group_id`, `labels`, `org`) are **rejected (`400`)**.
2. Before each mint, read the pinned group and its complete selected-repository list from GitHub. Require `allows_public_repositories == false`, `visibility == "selected"`, and an exact match to the approved private repository IDs owned by `osnova-gmbh`. Reject missing fields, incomplete pagination, visibility changes and API errors. Never reuse a cached allow decision. GitHub enforces scheduling after minting, including for previously registered runners. The broker cannot revoke running jobs by denying new requests.
3. Keyhole signs a short-lived GitHub App JWT from the AKV-stored PEM (`Self-hosted runners: write` org permission only), exchanges it for an installation token, calls `POST /orgs/osnova-gmbh/actions/runners/generate-jitconfig`, and returns only `{"runner_name": "...", "encoded_jit_config": "..."}`.

The host token authorizes only the pinned host and slot. Enforce one active lease per slot and rate-limit minting. A compromised host can use its own lease. The launcher checks the HTTPS route and token syntax, ignores curl startup configuration and skips ambient proxies. The owner controls the destination hostname through the trusted root-only configuration. On the public service listener, deny `/ops/*`, authenticate each caller separately, allow only fixed service methods and paths, discard caller-supplied upstream credentials and forbid redirects. Log route templates without query strings.

### 3.2 Security Controls & Explicit Assumptions

| Guarantee | Enforcing Controls | Explicit Assumptions Required |
|---|---|---|
| **No bearer/JIT secrets in process arguments or `docker inspect`** | `curl --config <(printf ...)` (Bash builtin FD) for `KEYHOLE_HOST_TOKEN`; stdin pipe `< <(printf ...)` into `ACTIONS_RUNNER_INPUT_JITCONFIG` (`actions/runner` `CommandSettings.cs:110-127` reads, masks, and unsets `ACTIONS_RUNNER_INPUT_*` before job steps). | Assumes Bash builtin `printf` (never `/usr/bin/printf`), root-only `/etc/gha-runner/env` (`0600`, `0:0`), and upstream `actions/runner` continues unsetting `ACTIONS_RUNNER_INPUT_*` on startup. |
| **LLM VMs never see raw upstream secrets** | Provider egress proxy injects 1 Keyhole Bearer token; Keyhole injects real upstream `Authorization` to pinned origins and strips echoed auth headers. | Assumes upstream APIs do not echo request `Authorization` headers in response bodies/errors; assumes Keyhole follows no redirects to unpinned hosts; assumes raw keys are never placed in plain env vars. |
| **Cross-job disk and network isolation** | Single-use GitHub JIT config + `docker run --rm` + `--tmpfs /tmp:rw,nosuid,nodev,size=2g` + **per-slot `/29` bridge networks** (`gha-slot-1..12`, `br-gha1..12`, `enable_icc=false`, `EnableIPv6=false`, `br_netfilter` enforced fail-closed) + existing-network isolation validation in both `gha-runner-net.sh` and pre-launch `gha-jit-runner.sh` requiring **exact single IPAM subnet** (`172.30.<N>.0/29`, rejecting extra/unexpected subnets or IPv6) + canonical slot check (`^([1-9]\|1[0-2])$`, rejecting leading zeros) + `DOCKER-USER` & `INPUT` IPv4/IPv6 drop rules + `--cap-drop=ALL --security-opt=no-new-privileges:true` + no `/var/run/docker.sock`. | Assumes no Linux kernel or container-runtime escape vulnerability; assumes no host volumes or Docker socket are mounted; assumes workflows needing OS packages use a pre-baked derived runner image rather than re-enabling `sudo`. |
| **Pinned, signature-verified host & runner software** | Zero `curl \| sh`; `install-pinned-repos.sh` parses raw packets AND imports into an isolated `GNUPGHOME` to require **exact 1 primary `pub` key** matching the pinned Docker (`9DC858229FC7DD38854AE2D88D81803C0EBFCD88`) or Tailscale (`2596A99EAAB33821893C0A79458CA832957F5868`) fingerprint (rejecting any keyring with additional signing keys); `gha-jit-runner.sh` enforces immutable `@sha256:<64-hex>` image digest (verified pre-rollout via `gh attestation verify --owner actions`). | Assumes pinned fingerprints are verified against vendor docs on key rotation and operator runs `gh attestation verify` before updating `RUNNER_IMAGE` in `/etc/gha-runner/env`. |
| **Strict deny-all-inbound Hetzner Firewall** | `provision-hetzner-runner.sh` checks the named `osnova-gha-runner-fw`: zero inbound rules and presence of outbound TCP/UDP ports 1–65535 and ICMP. It rejects inbound drift unless explicitly reconciled. It does not validate exact rule count, destination CIDRs, other attached firewalls, or later console changes. | Assumes no out-of-band Hetzner Console edits after provisioning (or periodic audit runs). |
| **Ownership-scoped cleanup only** | Runner containers tagged `managed-by=osnova-gha-runner` & `osnova.slot=<N>`; both `gha-jit-runner.sh` and `gha-runner@.service` `ExecStopPost` call `/usr/local/sbin/gha-runner-rm-owned.sh` which verifies both ownership labels and valid hex container ID before calling `docker rm -f "${CID}"` **by verified immutable container ID** (never by mutable name; fails closed on non-"No such container" inspect errors); daily cron prunes only containers matching `label=managed-by=osnova-gha-runner` & `until=24h`. | Assumes non-runner containers on the host do not forge `managed-by=osnova-gha-runner` + `osnova.slot=<N>`. |
| **Private repository scheduling policy** | GitHub org runner group policy (`Allow public repositories` UNCHECKED; `Selected repositories` on Team) + Keyhole fail-closed `allows_public_repositories == false` assertion + repo-level self-hosted runners disabled on public repos. | Assumes org owner keeps repo-level self-hosted runners disabled on public repos (`osnova-gmbh/board` stays on `ubuntu-latest`). |

### 3.3 Realistic Revocation Delays (No "Instant" Overclaims)

| Compromised Component | Action Taken | Effective Delay for New Requests | Residual Window for Already-Active Sessions / Tokens |
|---|---|---|---|
| **Single LLM cloud caller token** (`antigravity-cloud` / `codex-cloud` / `claude-cloud`) | `keyhole-ctl revoke <caller_id>` | **1–5 seconds** (in-memory revocation table reload) | Already in-flight upstream HTTP calls run to completion/timeout (typically **30–120 seconds**, or up to the proxy's configured upstream request/stream timeout). No upstream key rotation required. |
| **Runner host `KEYHOLE_HOST_TOKEN`** | Revoke host token in Keyhole + remove WireGuard peer / Tailscale node | **1–5 seconds** for new JIT mints | Currently executing ephemeral job container continues until job completion, GitHub workflow cancel, `docker rm -f`, or `hcloud server delete` — **up to the workflow's `timeout-minutes` (default 360 minutes / 6 hours; up to 5 days if configured on self-hosted runners)** unless explicitly cancelled or the container/host is killed. |
| **GitHub App installation token** (if leaked from Keyhole RAM) | `DELETE /installation/token` + rotate GitHub App PEM in GitHub & AKV | Immediate for the token successfully revoked by `DELETE` | Unrevoked GitHub App installation tokens carry a **1-hour TTL**; rotating the PEM prevents future signing with that key but does not revoke already-issued installation tokens. Any JIT config already minted remains valid until used or expired (up to **1 hour**), and an already-started job runs until workflow timeout unless cancelled/killed. |
| **Cloudflare Tunnel route** (`/svc/*`) | Disable/delete tunnel route in Cloudflare Zero Trust | **Seconds to ~2 minutes** edge propagation | Existing long-lived HTTPS connections may persist briefly until dropped by `cloudflared` shutdown on VPS or idle timeout. |
| **Keyhole control-plane VPS root compromise** | (1) Power off / delete VPS immediately, (2) delete Azure Arc resource & remove AKV RBAC (and restrict Vault network ACLs if needed), (3) **rotate every upstream secret at each vendor + AKV** | VPS kill stops local proxy in **< 1 minute** | **Critical reality:** Removing Azure RBAC or deleting the Arc resource does **not** revoke already-issued Microsoft Entra Managed Identity access tokens, which are valid and cached per resource URI for **up to 24 hours** (not force-refreshable before expiry); Keyhole also caches AKV secrets for **5 minutes** in RAM. Full containment **requires** rotating all upstream vendor keys (Hetzner, OpenRouter, GitHub App PEM, etc.) and revoking/restricting AKV access. |

### 3.4 Audit Trail

- Keyhole writes append-only structured JSONL (`/var/log/keyhole/audit.jsonl`, matching Board's `decisions.jsonl`): `{ts, req_id, caller_id, provider, service, method, path, upstream_status, latency_ms, decision, deny_reason}` (never logs `Authorization` headers or request/response bodies).
- Azure Key Vault Diagnostic Logs record every `SecretGet` with Entra Principal ID, secret version, IP, and timestamp.

---

## 4. Plan-Conditioned Costs, Explicit Billing Assumptions & Savings Recalculation

### 4.1 Explicit Billing Assumptions

1. **Unverified SKU split in \$73.33 baseline:** `settings/billing/actions` returned `HTTP 403`. The \$73.33 mid-December 2026 figure may include Linux compute (\$0.006/min 2-core x64), Windows/macOS compute (\$0.010/\$0.062/min), Copilot code review compute, and/or Actions artifact (\$0.25/GB-mo) and cache (\$0.07/GB-mo) storage. Moving Linux jobs to Hetzner eliminates **only** private-repo Linux compute.
2. **Unknown GitHub org plan tier:** Included monthly compute allowance is **\$12/mo** (Free for orgs, 500 MB shared artifact/Packages storage) vs. **\$18/mo** (Team, 2 GB shared storage). Any custom private runner image hosted on GHCR consumes that shared storage allowance.
3. **Non-linear monthly projection caveat:** Linear projection (`\$73.33 × 31 / 15 ≈ \$151.55/mo`) assumes constant daily CI volume; December holidays or sprint bursts can shift actual full-month spend significantly higher or lower.
4. **FX & German VAT:** EUR-to-USD figures use a **1.09 USD/EUR** reference rate (subject to ±5–10% FX variance). Hetzner EU prices are shown **excl. 19% German VAT** (recoverable input VAT / *Vorsteuer* for `osnova-gmbh`, though gross cashflow is `1.19×`) and **incl. Primary IPv4 (€0.50/mo)** + 20 TB/mo EU egress.
5. **Hetzner billing & live stockouts:** Hetzner bills servers hourly up to the monthly cap **even while powered off** until deleted. On 15 Dec 2026, all Cost-Optimized `CX*`/`CAX*` plans show `not available` on Hetzner's site; Regular Performance `CPX22`/`CPX32` (`HEL1` cheaper than `NBG1`) are the realistic immediate fallback.
6. **Control-plane VPS & overlay licensing:** Assumes Keyhole co-locates on an existing trusted control-plane VPS (€0 incremental; add €5.99–€16.99/mo if a dedicated VPS is bought). Tailscale Personal (\$0) is **non-commercial only**; commercial GmbH use requires **Tailscale Standard (\$8.00/user/mo)** or self-managed **WireGuard (\$0.00/mo)**.

### 4.2 Savings Table Against the Supplied \$73.33 Baseline

| Scenario (Runner Host + Overlay + AKV/CF) | Monthly Infra Cost (excl. VAT) | Upper-Bound Savings vs. Literal **\$73.33** Baseline* | Upper-Bound Savings vs. Linear **\$151.55/mo** Projection* |
|---|---:|---:|---:|
| **A1. Target `CX33` (when in stock) + WireGuard** | €8.99 + \$0.03 ≈ **\$9.83/mo** | **\$63.50/mo (86.6%)** | **\$141.72/mo (93.5%)** |
| **A2. Target `CX33` (when in stock) + Tailscale Std (1 seat)** | €8.99 + \$8.03 ≈ **\$17.83/mo** | **\$55.50/mo (75.7%)** | **\$133.72/mo (88.2%)** |
| **B1. Target `CX43` (8–12 slots, when in stock) + Tailscale Std** | €16.49 + \$8.03 ≈ **\$26.00/mo** | **\$47.33/mo (64.5%)** | **\$125.55/mo (82.8%)** |
| **C1. In-Stock Fallback `CPX22` (`HEL1`) + WireGuard** | €16.99 + \$0.03 ≈ **\$18.55/mo** | **\$54.78/mo (74.7%)** | **\$133.00/mo (87.8%)** |
| **C2. In-Stock Fallback `CPX32` (`HEL1`, 4 vCPU/8 GB) + Tailscale Std** | €30.49 + \$8.03 ≈ **\$41.26/mo** | **\$32.07/mo (43.7%)** | **\$110.29/mo (72.8%)** |

*\*Upper bound assumes 100% of \$73.33 is Linux compute; subtract actual Windows/macOS compute and Actions storage once the GitHub billing CSV is inspected.*

---

## 5. Validation Record: What Was Proven Locally vs. What Requires Live Deployment

### 5.1 Source-Reported Historical Trials (PR `#612` Pre-Hardening Snapshot — Not Deployed Acceptance)

The following historical records are retained from PR `#612` at source head `a7473e301e639354b1ea6bd0aeed4f814fdef76f` (prior to T809/T820 script hardening). T718 independently read the source and GitHub merge/CI metadata, but did not reproduce or independently attest these earlier trials. The local TLS broker and SQLite-backed CLI trial are isolated test substitutes, not deployed Keyhole, GitHub JIT registration, Azure, or Hetzner behavior. Truncated historical command records cannot establish their full effects or authorization. See §9 for independently retained CI receipts and reproducible CLI-shim regression tests covering the current hardened scripts.

- **Live upstream supply-chain verification (15 Dec 2026):**
  - Downloaded live APT signing keys from `https://download.docker.com/linux/ubuntu/gpg` and `https://pkgs.tailscale.com/stable/ubuntu/noble.noarmor.gpg` and verified exact primary GPG fingerprint matches (`9DC858229FC7DD38854AE2D88D81803C0EBFCD88` and `2596A99EAAB33821893C0A79458CA832957F5868`, `match=YES`).
  - Resolved `ghcr.io/actions/actions-runner:2.339.0` multi-arch OCI index digest (`sha256:10b27a808cadac719f97ba54e0aad3f97de2809fae33a9d7c0e7173147952359`) and passed `gh attestation verify --owner actions oci://ghcr.io/actions/actions-runner@sha256:10b27a808cadac719f97ba54e0aad3f97de2809fae33a9d7c0e7173147952359` (`exit 0`). *(Live catch: per-arch child manifest digest `sha256:f785cf...` returns `HTTP 404`; always pin and verify the top-level multi-arch OCI index digest.)*
  - Executed `./docs/research/hetzner-runners/inventory-private-repos.sh osnova-gmbh` live against GitHub — confirmed exact `HTTP 403 Resource not accessible by integration` on all 5 private repos and org endpoints (and hardened script to exit `1` on access failure).
- **Live local TLS Keyhole + SQLite + Docker E2E trial (extracted `gha-jit-runner.sh` verbatim):**
  - Started a real local TLS 1.2+ HTTPS Keyhole server (`127.0.0.1`, self-signed cert via `CURL_CA_BUNDLE`) backed by SQLite (`callers`, `runner_groups`) + append-only `audit.jsonl`, running against real Docker (`alpine@sha256:bc2148...` on per-slot `/29` network `gha-slot-1`):
    - Fail-closed checks: rejected `0644` env file, mutable tag `alpine:3.21`, and out-of-range slot `99`.
    - Broker-side enforcement: rejected client-supplied `runner_group_id` (`HTTP 400`) and failed closed (`HTTP 403`) when `runner_groups.allows_public = 1`.
    - Full E2E execution: minted 52-char `JIT_*` blob over TLS with Bearer sent via `--config <(printf ...)` FD, delivered `ACTIONS_RUNNER_INPUT_JITCONFIG` via stdin pipe `< <(printf ...)`, verified `CapEff=0000000000000000`, `NoNewPrivs=1`, no `/var/run/docker.sock`, zero `KEYHOLE_HOST_TOKEN`/`JIT_` in `ps -eo pid,args` or `docker inspect`, container auto-removed (`--rm`), and live SQLite revocation denied the next request (`HTTP 401`) with JSONL audit entry.
- **Stateful SQLite-backed CLI integration trial (`provision-hetzner-runner.sh`):** Exercised fresh firewall creation, `nbg1` `resource_unavailable` stockout fallthrough to `hel1`, fail-closed rejection on drifted inbound SSH port 22 firewall, and `--reconcile-firewall` rule replacement + re-verification (`PASS`).
- **Bounded Docker sandbox isolation proofs (`alpine:3.21`, labeled `board.thread=T692`, cleaned up afterwards):**
  1. **Sequential cross-job isolation (`PASS`):** Job 1 wrote `/tmp/work/leak` and `/root_leak` and exited; Job 2 confirmed neither file existed, `/var/run/docker.sock` absent, `CapEff=0000000000000000`, `NoNewPrivs=1`.
  2. **Concurrent container isolation (`PASS`):** Slot 1 (`t692-slot1-net`, `172.31.240.0/28`) listened on TCP `:8888`; concurrent Slot 2 (`t692-slot2-net`, `172.31.240.16/28`) timed out and was blocked from reaching Slot 1. *(Live catch: kernels without `br_netfilter` loaded fail `docker network create -o enable_icc=false` — fixed in `cloud-init.yaml` via `/etc/modules-load.d/br_netfilter.conf` + `99-gha-runner-bridge.conf` AND upgraded to per-slot bridges so isolation holds at both L2 and L3.)*
  3. **Ownership-scoped cleanup (`PASS`):** `docker container prune -f --filter "label=managed-by=osnova-gha-runner"` deleted only the owned exited container and left an unrelated `managed-by=other-service` container intact.
- **Static & repo checks:** `bash -n`, PyYAML `safe_load`, `json.loads`, `--dry-run`, `node --check static/board.js`, `scripts/check_encoding.py`, `ruff check .`, `mypy`, `BOARD_POLICY=strict tests/test_signals_telemetry_review_wave5b.py`, and `pytest tests --ignore=tests/browser` (3280 passed).

### 5.2 Documented Compatibility Only (Requires Post-Deployment Acceptance Testing)

- Live self-hosted GitHub Actions execution + Trunk Merge Queue merge on a private `osnova-gmbh` repo.
- Live Keyhole network-secret injection from Antigravity Cloud, Current Codex Cloud, and Claude Cloud.
- Live Azure Arc `azcmagent connect` + Linux `himds` 2-step challenge handshake on the Hetzner control-plane VPS.
- Live post-reboot `br_netfilter` + `DOCKER-USER`/`INPUT` blocking of Hetzner metadata (`169.254.169.254`), Tailscale CGNAT (`100.64.0.0/10`), and host bridge gateway on an actual Hetzner Ubuntu 24.04 VPS.

---

## 6. Rollout, Recovery & Post-Deployment Acceptance Playbook

### 6.1 Phased Rollout Checklist

1. **Pre-Flight Inventory (Owner Workstation, Read-Only):** Run `./docs/research/hetzner-runners/inventory-private-repos.sh` and export the Dec 2026 GitHub billing CSV. Confirm org plan (Free vs. Team), exact Linux compute share of \$73.33, and whether any private repo uses `sudo`/Playwright/Docker builds or matrix Check Run names tied to `.trunk/trunk.yaml`.
2. **Phase 1 — Azure Key Vault & Control-Plane Identity:** Enable AKV RBAC, soft-delete (90d), purge protection, and diagnostic logs; vault Tier 0/1 secrets once; onboard dedicated Hetzner control-plane VPS to Azure Arc free core plane (`azcmagent connect` with all paid add-ons disabled); assign `Key Vault Secrets User` to its Managed Identity; discard the onboarding SP secret.
3. **Phase 2 — Keyhole Proxy & LLM Cloud Wiring:** Deploy Keyhole (`/ops/v1/github/jitconfig` overlay-only with server-side `runner_group_id`/`labels` pinning and `allows_public_repositories == false` check; `/svc/*` behind `cloudflared` + Cloudflare WAF using single-header `Authorization: Bearer`); configure 1 network secret per provider in Antigravity, Current Codex Cloud, and Claude Cloud; run live injection + revocation + JSONL audit checks.
4. **Phase 3 — GitHub Isolation & Runner Host Provisioning:** Verify private-only runner group (`Allow public repositories` UNCHECKED; `Selected repositories` if Team), disable repo-level self-hosted runners on public repos, create least-privilege GitHub App (`Self-hosted runners: write`), store PEM in AKV. Resolve & verify runner image digest (`gh attestation verify --owner actions oci://ghcr.io/actions/actions-runner@sha256:<digest>`). Run `provision-hetzner-runner.sh` from trusted PC (set `OVERLAY_MODE=wireguard` in `cloud-init.yaml` beforehand if using WireGuard instead of default `tailscale`). **Console bootstrap prerequisite:** because `osnova-gha-runner-fw` denies all inbound TCP/22 and SSH-key-only Hetzner Ubuntu 24.04 images ship with a locked root password, either (a) trigger a one-time **Reset Root Password** in Hetzner Web Console, wait for `cloud-init status --wait`, enroll Tailscale/WireGuard, verify overlay SSH, and immediately lock root (`passwd -l root`), or (b) temporarily attach a single-IP `/32` inbound SSH rule for the operator's IP during enrollment and immediately reconcile back with `--reconcile-firewall`. Over overlay SSH, write `0600` `root:root` `/etc/gha-runner/env`, then start `gha-runner@{1..4}`.
5. **Phase 4 — Post-Deployment Isolation & Trunk Canary:**
   - Reboot runner host; verify `systemctl is-active gha-runner-net.service`, `iptables -S DOCKER-USER`, `iptables -S INPUT`, and `ip6tables -S DOCKER-USER`.
   - From a live container on `gha-slot-1`: verify `curl -I https://api.github.com` succeeds while `169.254.169.254`, Keyhole's overlay IP, `172.30.1.1`, a concurrent container on `gha-slot-2`, and `sudo true` all fail.
   - Verify public `osnova-gmbh/board` cannot see or schedule onto `hetzner-private`.
   - Migrate 1 private canary repo (e.g., `cogit-library`), preserve `.trunk/trunk.yaml` Check Run names, enqueue via `/trunk merge`, verify container exit/removal, JIT replacement, and green Trunk merge; then migrate remaining 4 repos and verify GitHub daily Linux charges drop to \$0.00/day.

### 6.2 Concrete Recovery Procedures

- **Scenario 1 — Runner Host Outage / Stuck Slots (RTO ~2–5 min):**
  - Immediate CI relief: open & merge a 1-line PR reverting `runs-on` to `ubuntu-latest` on affected repo(s) (or switch to backup runner host).
  - Rebuild host from scratch: `hcloud server delete <host>` → re-run `provision-hetzner-runner.sh` → re-enroll overlay + write `/etc/gha-runner/env` → `systemctl enable --now gha-runner@{1..4}`. Zero persistent state lives on runner hosts.
- **Scenario 2 — Keyhole Control-Plane VPS Outage (RTO ~15–20 min):**
  - Existing Azure workloads are unaffected (direct AKV). Rebuild stateless Keyhole VPS from IaC, run `azcmagent connect` + grant `Key Vault Secrets User` to the new Arc Managed Identity, reconnect `cloudflared` tunnel, restore encrypted caller-token hash table (no upstream keys need backup since AKV is master).
- **Scenario 3 — Suspected Compromise:**
  - *Single LLM Cloud VM:* `keyhole-ctl revoke <caller_id>`, inspect `/var/log/keyhole/audit.jsonl` for in-flight calls during the 30–120s tail window; issue fresh caller token.
  - *Single CI Job Container:* Cancel workflow in GitHub, run `/usr/local/sbin/gha-runner-rm-owned.sh <N>` (ownership-verified removal), inspect job logs and host netfilter drop counters; verify no host breakout.
  - *Runner Host Root Compromise:* Revoke `KEYHOLE_HOST_TOKEN` in Keyhole, remove WireGuard peer / Tailscale node, `hcloud server delete <runner-host>` (kills active jobs immediately rather than waiting up to workflow `timeout-minutes`), audit GitHub Actions job logs for the window.
  - *Control-Plane VPS Root Compromise (Worst Case):* Immediately power off/delete control-plane VPS (`hcloud server delete` from owner PC), delete Azure Arc machine & remove AKV RBAC assignment (prevents new Entra token refreshes; note already-issued Managed Identity tokens remain valid/cached for **up to 24 hours**), restrict Vault network ACLs if needed, revoke `cloudflared` tunnel token, **rotate every upstream secret at each upstream provider AND in Azure Key Vault**, then rebuild on a clean VPS.

---

## 7. Future Owner-Authorized Rollout Options (Not Handover Requirements)

This table is a design backlog only. T718 neither authorizes nor launches these actions; deploying the design is not required to complete the report reconciliation.

| ID | Action | Classification | Dependencies | Est. Monthly Cost |
|---|---|---|---|---|
| **F1** | Run [`inventory-private-repos.sh`](./hetzner-runners/inventory-private-repos.sh) & export Dec 2026 GitHub billing CSV | **Read-only check** (needs org/private-repo read access) | None | \$0.00 |
| **F2** | Harden Azure Key Vault RBAC + diagnostic logs; store Tier 0/1 secrets once in AKV | **Credential / sign-in** (owner-only) | None | ~\$0.01–\$0.03/mo |
| **F3** | Pick overlay (`WireGuard` vs. `Tailscale Standard`) & onboard control-plane VPS to Azure Arc free core plane | **Spend / credential / production** | F2 | \$0.00 or \$8.00/mo |
| **F4** | Build & deploy Keyhole blind proxy (with server-side runner-group/label pinning) + configure 1 network secret per LLM cloud | **New goal / build + credential + production** | F2, F3 | \$0.00 (existing VPS) or €5.99–€16.99/mo |
| **F5** | Create org GitHub App (`Self-hosted runners: write`), lock private-only runner group, verify/pin runner image digest (+ pre-bake custom image if F1 requires `sudo`/Playwright/Docker) | **Credential + new goal / build** | F1, F2 | \$0.00 |
| **F6** | Provision Hetzner runner host (`CX33`/`CX43` or `CPX22`/`CPX32` `HEL1`), run reboot + live `br-gha+` isolation tests | **Spend / procurement + production** | F3, F4, F5 | €8.99–€30.49/mo (~\$9.80–\$33.25/mo, excl. VAT) |
| **F7** | Migrate canary private repo (`cogit-library`) & run live Trunk Merge Queue trial; then migrate remaining 4 repos | **Production change** | F1, F6 | Net reduction up to ~\$32–\$142/mo (SKU-dependent) |

---

## 8. Primary Sources

- Azure Key Vault Pricing: https://azure.microsoft.com/en-us/pricing/details/key-vault/
- Azure Arc Managed Identity Authentication & Managed Identity 24h Token Lifetime: https://learn.microsoft.com/en-us/azure/azure-arc/servers/managed-identity-authentication , https://learn.microsoft.com/en-us/entra/identity/managed-identities-azure-resources/overview-for-developers
- Azure Arc Service Principal Onboarding: https://learn.microsoft.com/en-us/azure/azure-arc/servers/onboard-service-principal
- Azure Arc Pricing: https://azure.microsoft.com/en-us/pricing/details/azure-arc/core-control-plane/
- Google Antigravity Remote Agents: https://antigravity.google/docs/remote-agents/
- OpenAI Codex Cloud Environments: https://learn.chatgpt.com/docs/environments/cloud-environments
- OpenAI Codex Security Cookbook: https://learn.chatgpt.com/docs/enterprise/security-cookbook
- Claude Code Cloud Environments: https://code.claude.com/docs/en/cloud-environments
- Hetzner Cost-Optimized & Regular Performance Pricing: https://www.hetzner.com/cloud/cost-optimized/ , https://www.hetzner.com/cloud/regular-performance/
- Hetzner Primary IPv4 Pricing & Cloud API Changelog: https://docs.hetzner.com/cloud/servers/primary-ips/overview/ , https://docs.hetzner.cloud/changelog
- GitHub Actions Billing & Runner Pricing: https://docs.github.com/en/billing/managing-billing-for-github-actions/about-billing-for-github-actions , https://docs.github.com/en/billing/reference/actions-runner-pricing
- GitHub Self-Hosted Runner Groups, JIT API & App Permissions: https://docs.github.com/en/actions/how-tos/manage-runners/self-hosted-runners/manage-access , https://docs.github.com/en/rest/actions/self-hosted-runners?apiVersion=2026-03-10 , https://docs.github.com/en/rest/authentication/permissions-required-for-github-apps
- GitHub `actions/runner` Dockerfile & `CommandSettings.cs`: https://github.com/actions/runner/blob/main/images/Dockerfile , https://github.com/actions/runner/blob/main/src/Runner.Listener/CommandSettings.cs
- Trunk Merge Queue Getting Started & Draft PR Support: https://docs.trunk.io/merge-queue/getting-started , https://docs.trunk.io/changelog/2024-05-26-testing-using-draft-prs
- Tailscale Pricing & Signed APT Packages: https://tailscale.com/pricing , https://pkgs.tailscale.com/stable/
- Cloudflare Zero Trust Pricing: https://www.cloudflare.com/plans/zero-trust-services/
- Docker Engine Ubuntu Signed APT Install: https://docs.docker.com/engine/install/ubuntu/


## 9. T718 Report Reconciliation and Acceptance Mapping

### Independently read-back repository evidence

- [Source PR #612](https://github.com/osnova-gmbh/board/pull/612): merged; exact source head `a7473e301e639354b1ea6bd0aeed4f814fdef76f`.
- [Queue PR #622](https://github.com/osnova-gmbh/board/pull/622): closed, not itself merged; body identifies #612 and base `1f5b1812a71aedc779b72d854013540c667218e7`. Queue head `2ae816aa5e6431769f42db6ef7efd1853b943067` has four successful checks in [run 49665720205](https://github.com/osnova-gmbh/board/actions/runs/49665720205).
- [Actual main commit](https://github.com/osnova-gmbh/board/commit/8b73dbce4ebe9e752c0d5e5c4fcbda97d9fe1ace): PR #612 merge result, parent is the queue base above, exactly this report and its three companion artifacts changed.
- [Main push run 49666885940](https://github.com/osnova-gmbh/board/actions/runs/49666885940): completed successfully on that exact merge SHA; `lint`, `ui-gate`, `tests (ubuntu-latest)`, and `tests (windows-latest)` all succeeded. These are Board repository checks, not a Hetzner runner acceptance test.
- Follow-up merged receipts on `main`:
  - T718 [PR #664](https://github.com/osnova-gmbh/board/pull/664) (`79fbb2b6e941a839fe32c635238a841df0c3af2f`, docs-only; historical `main` [run 49686654209](https://github.com/osnova-gmbh/board/actions/runs/49686654209) failed) and [PR #688](https://github.com/osnova-gmbh/board/pull/688) (`f45ca5034a159d8ef2a4c3a2ea06a290daad9ad9`, docs-only CX43 arithmetic fix; `main` [run 49690160902](https://github.com/osnova-gmbh/board/actions/runs/49690160902) succeeded).
  - T809 security hardening [PR #734](https://github.com/osnova-gmbh/board/pull/734) (`7d68f9f6b98253b8fcc0bbca284de3779fc41590`; `main` [run 49725400203](https://github.com/osnova-gmbh/board/actions/runs/49725400203) succeeded across all 10 jobs) and docs reconciliation [PR #739](https://github.com/osnova-gmbh/board/pull/739) (`f066587a1f71ae210542b83bb58b951e956ddc0c`; `main` [run 49727599373](https://github.com/osnova-gmbh/board/actions/runs/49727599373) succeeded across all 10 jobs).
  - T820 security follow-up (PR #744): tightened `gha-runner-rm-owned.sh` to delete by verified immutable container ID and fail closed on inspect errors, tightened `gha-runner-net.sh` & `gha-jit-runner.sh` to reject extra/unexpected IPAM subnets and IPv6, tightened `inventory-private-repos.sh` to reject ambiguous denied reads (requiring verified root `contents` readability before subpath `404`) and redact bare credential-shaped status labels & job IDs, expanded [`tests/test_hetzner_runner_scripts.py`](../../tests/test_hetzner_runner_scripts.py) to 8 tests, and corrected the validation-scope wording below. No application runtime code (`board/`, `static/`, `server.py`, `.github/`) or prompts (`prompts/`) changed.

| Original required deliverable | Acceptance / retained location | Evidence & scope boundary |
|---|---|---|
| Unified Azure, Antigravity, Codex, Claude, Hetzner credential plane (Option A vs. B/C) | §2 decision, diagram & §2.1 provider matrix (aligned with [`docs/design/remote-boards.md`](../design/remote-boards.md)) | **Met as read-only architecture.** AKV + Native/Arc MI + Keyhole blind proxy selected; OpenBao/hybrid explicitly evaluated and deferred. Provider mechanisms are primary-doc design evidence, not live deployments. |
| Architecture diagram, untrusted-VM trust tiers, security model, revocation & audit trail | §2 diagram; §2.2 & §3.1–§3.4 | **Met as read-only design + hardened controls.** Broker policy, revocation TTL bounds (up to 24h Entra MI, 1h GitHub App/JIT, workflow `timeout-minutes` default 360m / up to 5d self-hosted), and RTO targets are architectural requirements/estimates, not production measurements. |
| Cost & savings table anchored to owner-reported Dec 2026 baseline (\$0.00 `board` / \$73.33 5 private repos) | §1.1, §4.1–§4.2 (CX43 fixed in PR `#688`) | **Met as dated upper-bound estimates (NOT measured savings).** Baseline is owner-reported; Linux vs. Windows/macOS/Copilot/storage SKU split, org Free/Team tier, FX/VAT, live stock/pricing, and 8–12 slot capacity ceilings are unverified estimates, not observed charges or realized savings. |
| Private-only ephemeral Docker runner blueprint & concrete provisioning script | [`cloud-init.yaml`](./hetzner-runners/cloud-init.yaml), [`provision-hetzner-runner.sh`](./hetzner-runners/provision-hetzner-runner.sh), [`inventory-private-repos.sh`](./hetzner-runners/inventory-private-repos.sh), [`tests/test_hetzner_runner_scripts.py`](../../tests/test_hetzner_runner_scripts.py), §3, §9 workflow contract | **Met as hardened unexecuted artifacts + reproducible CLI-shim regression tests (Ubuntu CI).** Keyhole service implementation, real Docker/kernel netfilter reboot tests, and live org runner-group creation are future rollout work. |
| Trunk Merge Queue compatibility (`runs-on: self-hosted`) | §1.2 trigger/concurrency/status contract; §9 private-canary workflow contract below | **Met as architectural Trunk compatibility (NOT demonstrated private-runner compatibility).** Trunk gates on Check Run names via `trunk-merge/pr-*` draft PRs independent of `runs-on`, conditional on preserving exact required status names, `cancel-in-progress: false` on `trunk-merge/`, pre-baked OS deps, and keeping Windows/Docker-socket jobs off the socketless Linux launcher. Public `board` hosted-runner queue runs do not prove private Hetzner runner execution. |
| Rollout checklist & concrete recovery playbook | §6.1–§6.2 (with console bootstrap prerequisites); optional backlog in §7 | **Met as read-only operational playbook.** No live provisioning, credential read, or rollout performed or authorized here. |

### Concrete private-repository workflow contract (design example)

Apply only in an owner-authorized private canary, with a pre-baked pinned runner image containing its dependencies. The group name `hetzner-private` below is an operator-chosen example: create a private-only group with this name and pin its numeric ID in the broker. Labels alone do not enforce repository privacy. Keep each existing required check name unchanged in the real workflow and Trunk configuration; do not copy this example as a replacement for an uninspected private workflow.

```yaml
name: private-canary
on:
  push:
    branches: [main]
  pull_request:
  merge_group:
  workflow_dispatch:
permissions:
  contents: read
concurrency:
  group: canary-${{ github.event.pull_request.number || github.ref }}
  cancel-in-progress: ${{ github.event_name == 'pull_request' && !startsWith(github.head_ref, 'trunk-merge/') }}
jobs:
  canary:
    name: private-runner-canary
    if: ${{ github.event.repository.private == true }}
    runs-on:
      group: hetzner-private
      labels: [self-hosted, linux, x64, hetzner-private]
    timeout-minutes: 10
    steps:
      - name: Confirm isolated Linux runtime
        run: |
          test "$(uname -s)" = Linux
          test ! -S /var/run/docker.sock
          test -z "${ACTIONS_RUNNER_INPUT_JITCONFIG:-}"
```

This probe performs no checkout or private application build. A real canary must additionally run its existing build/test steps, preserve all Trunk required statuses (including any Windows jobs on their existing runner), and bypass changed-path filtering for `trunk-merge/` draft PRs. Docker builds and service-container jobs cannot use the supplied no-socket launcher unchanged; merely pre-installing Docker in an image is insufficient. Workflows needing `sudo` or system packages must pre-bake those dependencies. Select slot count from measured CPU/RAM needs rather than assuming 8–12 default 2 GiB slots fit a chosen host.

### Validation Summary (Read-Only Research & Reproducible Shim-Based Script Regression Tests)

- **Inventory security review:** Synthetic responses reproduced disclosure of arbitrary private names and a successful zero count for a malformed workflow listing. The helper now requires Python 3 with PyYAML, emits counts, fixed categories and flags, and suppresses private paths and parser diagnostics. Compare exact check names locally on the trusted machine. A valid empty directory yields zero. Invalid listings, contradictory 404s and denied reads fail closed. Discard partial output on any nonzero exit.
- **Runner and broker review:** Network setup and launch require explicit disabled IPv6. Tests reject missing IPv6 state, malformed bearer tokens and incorrect JIT paths before contacting the broker. Shared-kernel containers assume trusted workflows and intact host firewall rules. A network inspection alone cannot establish firewall rule ordering or isolation after reboot. The broker policy in §3.1 is a design requirement.

- **T718 reconciliation (PRs `#664`/`#688`):** Documentation-only reconciliation and exact Decimal CX43 arithmetic verification (`main` [run 49690160902](https://github.com/osnova-gmbh/board/actions/runs/49690160902) `success`).
- **T809 + T820 script regression suite ([`tests/test_hetzner_runner_scripts.py`](../../tests/test_hetzner_runner_scripts.py), 8 tests):**
  - **What is exercised natively:** `yaml.safe_load`, `json.loads`, `bash -n`, real `gpg` key generation/packet inspection/isolated `GNUPGHOME` import, `bash`, `jq`, and `python3` summarizers on **Ubuntu CI** (`tests-ubuntu-shard`; the 7 POSIX shell tests are skipped on Windows via `POSIX_ONLY`, while YAML/JSON parsing runs on all platforms).
  - **What uses stateful CLI shims (not live infrastructure):** `docker`, `iptables`, `ip6tables`, `modprobe`, `sysctl`, `gh`, `az`, `hcloud`, `curl`, and `stat` are exercised via stateful temporary shims in `tmp_path`—these tests verify script logic, fail-closed predicates, container-ID deletion, subnet/IPv6 checks, ambiguous-error handling, credential-label redaction, and firewall reconciliation **without** exercising a live Docker daemon, real Linux kernel netfilter, real GitHub API, Azure Key Vault, or Hetzner Cloud API.
  - **Live read-only supply-chain check:** `verify_and_install_key()` also passed against live upstream Docker (`9DC858229FC7DD38854AE2D88D81803C0EBFCD88`) and Tailscale (`2596A99EAAB33821893C0A79458CA832957F5868`) APT signing keys, and `inventory-private-repos.sh osnova-gmbh` failed closed (`exit 1`) against live GitHub `HTTP 403`/redacted responses.
- **Read-only boundary preserved:** No raw Hetzner API keys or private credentials were requested or stored; no cloud infrastructure was provisioned, billed, or deployed.

### Future Owner-Authorized Rollout Acceptance Checklist (Outside Read-Only Research Scope)

All original read-only research and blueprint deliverables are complete. Execute the following production acceptance checks only in a future, separately authorized rollout (never inside an untrusted LLM VM):

- [ ] **Secret injection & revocation:** Verify live egress-proxied network-secret injection from Antigravity Cloud, Current Codex Cloud, and Claude Cloud to deployed Keyhole `/svc/*`, plus live `keyhole-ctl revoke` enforcement and `/var/log/keyhole/audit.jsonl` logging.
- [ ] **Azure Arc identity:** Verify `azcmagent connect` (free core plane, paid add-ons disabled) and live Linux `himds` 2-step challenge token exchange against Azure Key Vault RBAC on the Hetzner control-plane VPS.
- [ ] **Private GitHub JIT jobs & Trunk Merge Queue canary:** Verify private-only org runner-group restriction (`allows_public_repositories == false`), single-use JIT execution on a private `osnova-gmbh` canary repo, and a green live `/trunk merge` preserving all required check names.
- [ ] **Post-reboot isolation:** Reboot a provisioned Hetzner Ubuntu 24.04 runner host and confirm `gha-runner-net.service` + `br_netfilter` + `DOCKER-USER`/`INPUT` IPv4/IPv6 rules block `169.254.169.254`, `100.64.0.0/10`, RFC1918 cross-slot traffic, host gateway, and `sudo` from inside a live slot container.
- [ ] **Measured billing savings:** Run [`inventory-private-repos.sh`](./hetzner-runners/inventory-private-repos.sh) and inspect the GitHub billing CSV from the owner's trusted workstation to verify the actual Linux vs. Windows/macOS/storage SKU split, then confirm post-migration daily GitHub Linux charges drop after migrating private repos.
- [ ] **Timed recovery & revocation drills:** Time a clean stateless runner-host rebuild, control-plane VPS recovery, and caller/host token revocation against the §3.3 residual bounds and §6.2 recovery procedures.
