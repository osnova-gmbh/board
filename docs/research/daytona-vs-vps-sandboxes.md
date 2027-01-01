# Daytona sandboxes vs a VPS vs Claude / Codex cloud, as the backend of `new board`

*1 Jan 2027. Research note. No code changes; the interface in section 7 is a proposal.*

Repository rule: the VPS provider, its CLI, machine-type codes and locations are named only in the adapter under
`deploy/vps/` (`tests/test_vps_provider_neutrality.py` enforces it). This note therefore says "the VPS" and uses the
size names of `docs/vps.md` (small 2 vCPU / 4 GB, medium 4 / 8, large 8 / 16 in the task's three tiers). Daytona is
named because the task asks about it.

## 0. How to read the evidence

| Mark | Meaning |
|---|---|
| **[S]** | Sourced: a public page, read on 1 Jan 2027 (links in section 9). |
| **[R]** | From this repository (`docs/vps.md`, `docs/fleet.md`, `board/keyhole.py`). |
| **[U]** | Unverified: could not be confirmed from this session. Measure before relying on it. |

Limits of this run, stated plainly: the session's network allowed search and `code.claude.com`, but `daytona.io`
did not resolve. Daytona facts below come from search snippets and third-party mirrors of its docs, not from its
own pages. No sandbox was created, so **no latency number here is measured**. Section 8 gives the measurement protocol.

## 1. Summary

- For **one board that runs all day**, the VPS wins on cost by about 20x (section 3.1) and on isolation simplicity
  (it is the design `docs/vps.md` already ships).
- For **bursty or one-shot boards** (a few hours a day, or 15-minute tasks), Daytona's per-second billing and
  auto-stop beat a VPS that is created and deleted per session, mainly on **start time**, not on price: a deleted
  VPS is cheap too (section 3.2, 3.3). Break-even against an always-on small VPS is about 36 running hours a month.
- **Claude / Codex cloud** are not a host for Board. They run an agent task for a thread and bill against the
  subscription, not per second. Keep them as the existing cloud-thread engines.
- Recommendation: keep the VPS as the long-lived board, add Daytona only as an opt-in *burst* backend behind one
  `BoardProvisioner` interface, and gate the Daytona path on the measurements in section 8.

## 2. The three options

| | Daytona sandbox | VPS | Claude / Codex cloud |
|---|---|---|---|
| Unit | sandbox from a snapshot (default 1 vCPU, 1 GiB, 3 GiB disk; up to 4 / 8 / 10 unless raised) **[S]** | whole server, 2 / 4 / 8 vCPU shared **[R]** | one agent task in a managed VM |
| Billing | per second: vCPU 0.0504 $/h, memory 0.0162 $/GiB-h, disk 0.000108 $/GiB-h after 5 GiB free **[S]** | per hour, capped at the monthly price; small 5.49 EUR, medium 8.49 EUR/month, IPv4 0.50 EUR **[R]** | no separate VM charge; counts against plan usage limits **[S]** |
| Stopped state | stopped sandbox starts fast; archived moves to object storage, slower **[S]** | a stopped server still bills, so the fleet deletes it after a snapshot **[R]** | VM pauses after inactivity and can be reclaimed **[S]** |
| Runs Board itself | yes, as a process in a sandbox (section 6) | yes, shipped (`docs/vps.md`) | no: a task, not a daemon |

## 3. Exact pricing math

Assumptions, applied to every row: a board sandbox of **2 vCPU, 4 GiB, 10 GiB disk**, the same shape as the small
VPS. 730 hours per month, 30 days. EUR and USD are compared at parity (a 10 % rate move does not change any
ranking below). Disk is billed for the whole month, even stopped, which is the conservative reading because the
stopped-state rate is **[U]**.

Daytona running rate per hour: 2 x 0.0504 + 4 x 0.0162 = 0.1008 + 0.0648 = **0.1656 $/h**.
Disk per hour: (10 - 5) x 0.000108 = 0.00054 $/h, 0.39 $/month.

### 3.1 One board, 24/7

| Backend | Calculation | Per month |
|---|---|---|
| Daytona, never stopped | 730 x 0.1656 + 0.39 | **121.28 $** |
| VPS small | 5.49 + 0.50 IPv4 | **5.99 EUR** |
| VPS medium | 8.49 + 0.50 | **8.99 EUR** |

Daytona costs about 20 times the small VPS for an always-on board. Do not host the primary board there.

### 3.2 Ten burst boards, 2 hours a day

Running hours: 10 x 2 x 30 = 600.

| Backend | Calculation | Per month |
|---|---|---|
| Daytona, auto-stop after use | 600 x 0.1656 = 99.36; disk 10 x 0.39 = 3.94 | **103.30 $** |
| VPS small, kept always on | 10 x 5.99 | **59.90 EUR** |
| VPS small, created per session and deleted | hourly share 5.49 / 730 = 0.0075; 600 x 0.0075 = 4.51; plus IPv4 hours | **about 5 to 6 EUR**, but each board needs the full boot in section 4 |

So for 10 boards a day, an always-on VPS fleet is cheaper than Daytona, and create-and-delete is far cheaper.
What Daytona buys here is start time and no server lifecycle to run, not money.

### 3.3 One hundred ephemeral sandboxes, 15 minutes each

Sandbox-hours: 100 x 0.25 = 25.

| Backend | Calculation | Cost |
|---|---|---|
| Daytona 2 / 4 / 10 | 25 x 0.1656 | **4.14 $** |
| Daytona default 1 / 1 / 3 | 25 x (0.0504 + 0.0162) | **1.67 $** |
| VPS small, one server each | hourly billing rounds up to 1 hour: 100 x 0.0075 | **0.75 EUR** |

Per day, multiply by 30. The VPS is cheaper per task in money but pays minutes of boot per task (section 4) and
has per-account server limits **[U]**; at 15 minutes per task, boot time is a large share of the task.

### 3.4 Idle auto-stop and archive economics

Docs defaults **[S]** (third-party mirrors disagree once: one shows 30 minutes, one 30 days for archive; confirm):
auto-stop after 15 minutes idle (0 disables), auto-archive after 7 days stopped, auto-delete off.

- One idle tail before auto-stop: 0.25 h x 0.1656 = **0.041 $** per board per session. Ten boards a day for a
  month: 300 x 0.041 = **12.42 $**. Set auto-stop to 5 minutes for burst boards to cut it to 4.14 $.
- Stopped: no compute; disk only, at most 0.39 $/month per 10 GiB sandbox **[U]**.
- Archived: object storage, frees quota; restore time grows with size and has no published number **[S]**.
- Break-even against the always-on small VPS: 5.99 / 0.1656 = **36.2 running hours a month**, about 1.2 hours a day.
  Below that, Daytona is cheaper than an always-on VPS; above it, the VPS is.

## 4. Cold start and warm resume (seconds until a usable Board / agent)

No number below is measured in this session.

| Path | Evidence | Expected to ready |
|---|---|---|
| Daytona, create from a prepared snapshot | vendor claims sub-90 ms from create to first command **[S]**, for a minimal image | 1 to 10 s once Board is baked into the snapshot and started by an entrypoint **[U]** |
| Daytona, resume a stopped sandbox | "can be started instantly" **[S]** | a few seconds plus Board's own start **[U]** |
| Daytona, restore an archived sandbox | slower, grows with size, no figure **[S]** | tens of seconds **[U]** |
| VPS, create from a base image | server create plus cloud-init, install, checkout, service start | minutes **[U]** |
| VPS, recreate from a fleet snapshot | `docs/fleet.md` recreate path **[R]** | faster than base image, still server boot plus tailnet join **[U]** |
| Claude cloud session | setup script is cached only if it finishes in about five minutes **[S]** | seconds to a minute for a cached environment **[U]** |
| Codex cloud | not researched in this session | **[U]** |

The 90 ms claim is a minimum-image figure. What decides "ready Board" is what the snapshot contains: the Python
environment (`uv sync`), the checkout, and a first-run database. Bake all three into the snapshot.

## 5. Isolation and security

| Topic | Daytona | VPS | Claude / Codex cloud |
|---|---|---|---|
| Boundary | container-style sandbox; the exact runtime (gVisor / Kata / Firecracker) is **[U]**, I found no confirmation and no Sysbox link | one VM per board; the strongest boundary of the three | Anthropic-managed VM per session **[S]** |
| Docker-in-Docker | supported through a snapshot that runs a Docker daemon **[S]** (`docker-dind` style); inner daemon privileges depend on the runtime **[U]** | a normal daemon in the VM | not offered to the user |
| Egress | per-sandbox allow list (CIDR; domain lists exist); tiers 1-2 restricted, 3-4 open **[S]**; a block-all switch exists **[S]** | the firewall in `docs/vps.md`: no inbound SSH, Tailscale only **[R]** | access levels per environment; secrets kept outside the VM and attached to matching requests **[S]** |
| Private network | Tailscale inside the sandbox needs a tun device or userspace mode **[U]** | Tailscale Serve, shipped **[R]** | none |
| Post-quantum TLS | not documented **[U]**; terminate at the tailnet or at Keyhole | the tailnet's own transport **[R]** | vendor-managed |

**Keyhole** (`board/keyhole.py`) is the right mediation for every backend: the worker holds an opaque lease token
and never an upstream key, and Keyhole injects the real credential for allow-listed hosts only **[R]**. In a Daytona
sandbox Keyhole must run *outside* the sandbox (on the board that asked for it) and the sandbox's allow list must
permit only that address and the git host. Never put the API key in the snapshot, the sandbox environment, or a
`sandbox.process.exec` argument: Daytona's own logs and the snapshot would then hold it.

## 6. Running `fatt` or Board inside a sandbox

- Build one snapshot per Board commit: base image, Python toolchain, `uv sync`, the repository at that commit,
  `BOARD_DATA` on the sandbox disk. Start Board as the snapshot entrypoint on loopback only, exactly as on the VPS.
- Reach it from the supervisor through Daytona's authenticated preview link or a tailnet node, never a public URL.
- `fatt` (the agent harness) runs as a child of Board, as on the VPS. With Docker-in-Docker it would run inner
  containers; without it, run it directly. Decide per task whether DinD is worth the larger attack surface.
- State is disposable: push branches before auto-stop, because an archived or deleted sandbox loses unpushed work.
  The fleet's busy check (`docs/fleet.md`, unpushed work in any git folder) must run before `stop`.

## 7. Proposed interface: `BoardProvisioner`

New module: `board/provisioner.py`, layer **orchestration** (it calls the fleet lifecycle, which is core). When
implemented it must be added to `LAYER` in `tests/test_layers.py`. The VPS implementation wraps the existing
`deploy/vps/` scripts so no provider name leaves the adapter; the Daytona implementation is a separate adapter file
and needs the same neutrality treatment before it ships (the neutrality test discovers adapters by their `CLI`
constant, so a second adapter shape needs a test change first).

```python
from dataclasses import dataclass
from typing import Literal, Protocol

State = Literal["creating", "running", "stopped", "archived", "deleted", "failed"]

@dataclass(frozen=True)
class BoardSpec:
    name: str                 # board name, unique
    commit: str               # Board commit the image/snapshot was built from
    vcpu: int = 2
    memory_gib: int = 4
    disk_gib: int = 10
    lifetime: Literal["long", "burst"] = "long"
    idle_stop_minutes: int = 0       # 0 = never (long); burst default 5
    egress_allow: tuple[str, ...] = ()   # hosts/CIDRs; always includes the Keyhole address

@dataclass(frozen=True)
class BoardHandle:
    name: str
    backend: str              # "vps" | "sandbox"
    state: State
    reach: str                # tailnet name; never a token or key

class BoardProvisioner(Protocol):
    def create(self, spec: BoardSpec) -> BoardHandle: ...
    def status(self, name: str) -> BoardHandle: ...
    def stop(self, name: str) -> BoardHandle: ...          # refuses with unpushed work or a running thread
    def resume(self, name: str) -> BoardHandle: ...
    def delete(self, name: str, *, snapshot: bool = False) -> None: ...
    def ready(self, name: str, *, timeout_s: int) -> bool: ...   # Board answers /api/health
```

Two implementations: `VpsProvisioner` (long, wraps `fleet_lifecycle`: drain, snapshot, delete, recreate) and
`SandboxProvisioner` (burst, wraps the Daytona SDK). The `new board` button picks by `spec.lifetime`: `long` goes to
the VPS, `burst` to a sandbox. One error type (`ProvisionError`) and one decision line per step in
`fleet-decisions.jsonl`, never an address, key or token, as `board/fleet_lifecycle.py` already does.
Tests must run against real processes (AGENTS.md): a fake adapter script like `NEUTRAL_ADAPTER_NO_DEFAULTS` in
`tests/test_vps_provider_neutrality.py` is the pattern for the sandbox adapter.

## 8. Measurement protocol (to close every **[U]**)

Run once, with a throwaway Daytona key held in the environment and not in the repository:

1. Build the Board snapshot. Record build time and size.
2. 20 times: create from the snapshot, poll `/api/health`, record seconds. Report median and p95.
3. 20 times: stop, wait 1 minute, start, record seconds to healthy. Repeat after archiving.
4. Same three timings on the VPS (create, recreate from snapshot) and on a Claude cloud task.
5. Confirm the stopped-sandbox disk rate, the auto-stop and auto-archive defaults, the isolation runtime, and
   whether a tun device exists for Tailscale, directly from the vendor's pages (allow `daytona.io` in the session).
6. Re-run section 3 with the confirmed rates.

## 9. Sources

- Daytona rates and free credit, repeated by several sites: [pricing page](https://www.daytona.io/pricing),
  [Orb pricing atlas](https://www.withorb.com/pricing-atlas/daytona),
  [Daytona support article](https://support.daytona.io/articles/7604001034-understanding-daytona-pricing-and-custom-tier-options).
- Lifecycle defaults (auto-stop, auto-archive, auto-delete): [Daytona sandboxes](https://daytona.io/docs/en/sandboxes.md),
  [persistence](https://www.daytona.io/docs/en/persistence.md), [mirror](https://www.mintlify.com/daytonaio/daytona/advanced/auto-lifecycle).
- Network allow list and tiers: [network limits](https://www.daytona.io/docs/en/network-limits).
- Isolation page (not read in full): [isolation](https://www.daytona.io/docs/en/isolation).
- Start-time claim and comparisons: [fly.io comparison](https://fly.io/learn/fly-vs-daytona/),
  [Upstash comparison](https://upstash.com/blog/upstash-box-vs-daytona).
- Claude cloud: [cloud sessions](https://code.claude.com/docs/en/claude-code-on-the-web.md),
  [cloud environments](https://code.claude.com/docs/en/cloud-environments.md).
- This repository: `docs/vps.md`, `docs/fleet.md`, `board/keyhole.py`, `board/fleet_lifecycle.py`.
