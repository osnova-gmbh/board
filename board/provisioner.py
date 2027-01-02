"""What `new board` asks for, and the contract a provisioner keeps (docs/research/daytona-vs-vps-sandboxes.md, section 7).

A request from the page is parsed into a frozen BoardSpec (parse_spec) and turned into the setup thread's first message
(setup_message); nothing here does I/O, takes a lock or names a provider. A VPS is asked for by a size tier (small,
medium, large); the adapter in deploy/vps/ maps a tier to the provider's machine type. A sandbox is a burst board that
stops itself when idle. Keys and tokens never travel in a spec: the setup thread asks the user for what it needs."""
from dataclasses import dataclass
from typing import Literal, Protocol

State = Literal["creating", "running", "stopped", "archived", "deleted", "failed"]
BACKENDS = ("vps", "sandbox")
ROLES = ("standalone", "peer")
VPS_TIERS = {"small": "2 vCPU, 4 GB", "medium": "4 vCPU, 8 GB", "large": "8 vCPU, 16 GB"}
SANDBOX_LIMITS = {"vcpu": (1, 4), "memory_gib": (1, 8), "idle_stop_minutes": (0, 240)}
SANDBOX_DEFAULTS = {"vcpu": 2, "memory_gib": 4, "idle_stop_minutes": 5}


class ProvisionError(ValueError):
    """A request that cannot become a board; the text is safe to show the user."""


@dataclass(frozen=True)
class BoardSpec:
    name: str
    backend: str = "vps"
    role: str = "standalone"
    cwd: str = ""
    notes: str = ""
    size: str = "small"                # vps: a tier of VPS_TIERS
    vcpu: int = 0                      # sandbox only (0 for a vps)
    memory_gib: int = 0
    idle_stop_minutes: int = 0         # sandbox: stops itself after this many idle minutes (0 = never)

    @property
    def lifetime(self) -> str:
        return "burst" if self.backend == "sandbox" else "long"


@dataclass(frozen=True)
class BoardHandle:
    name: str
    backend: str
    state: State
    reach: str = ""                    # a tailnet name; never a token or key


class BoardProvisioner(Protocol):
    def create(self, spec: BoardSpec) -> BoardHandle: ...
    def status(self, name: str) -> BoardHandle: ...
    def stop(self, name: str) -> BoardHandle: ...       # refuses with unpushed work or a running thread
    def resume(self, name: str) -> BoardHandle: ...
    def delete(self, name: str, *, snapshot: bool = False) -> None: ...
    def ready(self, name: str, *, timeout_s: int) -> bool: ...   # the board answers /api/health


def _whole(raw: object, field: str, lo: int, hi: int, default: int) -> int:
    if raw in (None, ""):
        return default
    if isinstance(raw, bool) or not isinstance(raw, (int, str)) or not str(raw).strip().lstrip("-").isdigit():
        raise ProvisionError(f"{field} is a whole number from {lo} to {hi}")
    n = int(raw)
    if not lo <= n <= hi:
        raise ProvisionError(f"{field} is a whole number from {lo} to {hi}")
    return n


def parse_spec(raw: object) -> BoardSpec:
    """A BoardSpec from the page's (or an agent's) request object, or ProvisionError with the reason."""
    if not isinstance(raw, dict):
        raise ProvisionError("provision is an object")
    name = " ".join(str(raw.get("name") or "").split())
    if not name:
        raise ProvisionError("give the board a name")
    if len(name) > 40 or any(c in name for c in '"\\`$<>'):
        raise ProvisionError("the name is at most 40 characters, without quotes or shell characters")
    backend = str(raw.get("backend") or "vps")
    if backend not in BACKENDS:
        raise ProvisionError(f"backend is one of {', '.join(BACKENDS)}")
    role = str(raw.get("role") or "standalone")
    if role not in ROLES:
        raise ProvisionError(f"role is one of {', '.join(ROLES)}")
    cwd, notes = str(raw.get("cwd") or "").strip(), str(raw.get("notes") or "").strip()[:1000]
    if backend == "vps":
        size = str(raw.get("size") or "small")
        if size not in VPS_TIERS:
            raise ProvisionError(f"size is one of {', '.join(VPS_TIERS)}")
        return BoardSpec(name, backend, role, cwd, notes, size)
    fields = {k: _whole(raw.get(k), k, *SANDBOX_LIMITS[k], SANDBOX_DEFAULTS[k]) for k in SANDBOX_LIMITS}
    return BoardSpec(name, backend, role, cwd, notes, "", **fields)


def setup_message(spec: BoardSpec) -> str:
    """The first message of the setup thread that creates this board."""
    where = f" in the folder {spec.cwd}" if spec.cwd else ""
    join = "joined to this board's fleet as a peer (federation)" if spec.role == "peer" else "as a standalone board"
    if spec.backend == "vps":
        host = (f"on a VPS of size tier {spec.size} ({VPS_TIERS[spec.size]}): run deploy/vps/create_board_server.py with "
                f"--type {spec.size} (the adapter maps the tier to its machine type; docs/vps.md)")
    else:
        idle = f"stops after {spec.idle_stop_minutes} idle minutes" if spec.idle_stop_minutes else "never stops by itself"
        host = (f"in a burst sandbox of {spec.vcpu} vCPU and {spec.memory_gib} GiB that {idle} (preview; "
                "docs/research/daytona-vs-vps-sandboxes.md)")
    text = (f'set up a new board named "{spec.name}"{where}, {join}, {host}. use the board\'s own setup and federation '
            "docs, never put a key or token into a file in git, and ask me for anything you need.")
    return text + (f"\n\nwhat it is for: {spec.notes}" if spec.notes else "")
