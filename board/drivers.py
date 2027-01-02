"""Remote drivers: who may drive this board from another machine, with which key, in which role and on which threads
(docs/design/remote-boards.md).

A driver is a program that acts on this board from elsewhere: the user's assistant session on another machine,
another board that manages this one, a coding agent (Claude, Codex, Pi) through the board's remote client, or later a
customer's client. Each driver has its own key; the key never says more than the driver's entry here.

Roles, from the most to the least:
  owner     the user's own assistant session elsewhere: the user's words, with the user's authority, minus what only
            the page's click does (thread settings, standing approvals, permission cards, "accept as done")
  manager   a board or an agent that manages this board for the user: the orchestrator's authority, never the
            user's. Its words decide what the orchestrator may decide; a step that needs the user still asks the user
  customer  a request on its own threads only: it starts threads in the folders it was given, writes to and reads its
            own threads. Its words are never a go-ahead for any step

A request is signed with the driver's key (HMAC-SHA256, standard library only) over the version, the key id, the
board it is meant for, the time, a nonce, the method, the path and the hash of the body. The board it is meant for is
in the signature, so a request for one board is refused on every other, also when a driver uses one key for several.
A signature counts once (nonce), for MAX_AGE seconds either side of the board's clock, and never from before this
board started: a restart forgets the nonces, so a request signed before it is refused instead of replayed.

The format is the user's local relay's (X-Board-Relay, v1) with a key id and the board's name added: v2.

Kept in the data folder: drivers.json holds the entries (no secrets), runtime/driver-keys.json the keys. Adding,
rotating and revoking a driver is the user's, on the page; nothing here decides who calls."""
import hashlib
import hmac
import json
import re
import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Any
from . import config

VERSION = "v2"
HEADER = "X-Board-Driver"
MAX_AGE = 120                       # seconds a signed request stays good (either side of the board's clock)
ROLES = ("owner", "manager", "customer")
AUTHORITY = {"owner": "user", "manager": "orchestrator", "customer": "customer"}
ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")          # a driver's id and a board's name: "laptop-claude", "vps-1"
KID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}\.[0-9a-f]{8}$")   # <driver>.<8 hex>
NONCE_RE = re.compile(r"^[0-9a-f]{16,64}$")

# What each role may do. The page's own actions (thread settings, standing approvals, permission cards, accept as done,
# adding or revoking drivers) are in no role: a driver never does them.
ACTIONS = {
    "owner": {"read", "send", "new-thread", "stop", "orchestrate"},
    "manager": {"read", "send", "new-thread", "stop", "orchestrate"},
    "customer": {"read", "send", "new-thread"},
}
PAGE_ONLY = {"settings", "standing-approval", "card", "accept-done", "start-waiting", "drivers"}

_lock = threading.Lock()
_seen: dict[str, float] = {}        # "<kid>:<nonce>" -> when it was used, for the replay check
STARTED = time.time()               # a signature from before this board started is never taken (its nonces are gone)


def registry_file():
    return config.DATA / "drivers.json"


def keys_file():
    return config.DATA / "runtime" / "driver-keys.json"


def _read(f) -> dict[str, Any]:
    try:
        got = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return got if isinstance(got, dict) else {}


def _write(f, obj: dict[str, Any], secret: bool = False) -> None:
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_name(f.name + ".tmp")
    tmp.write_text(json.dumps(obj, indent=1), encoding="utf-8")
    if secret:
        try:
            tmp.chmod(0o600)
        except OSError:
            pass
    tmp.replace(f)


def board_name() -> str:
    """This board's name, as drivers address it: the BOARD_NAME setting, else a name made once and kept."""
    want = str(config.setting("BOARD_NAME", "") or "").strip().lower()
    if ID_RE.match(want):
        return want
    with _lock:
        reg = _read(registry_file())
        got = str(reg.get("board") or "")
        if not ID_RE.match(got):
            got = "board-" + secrets.token_hex(3)
            reg["board"] = got
            _write(registry_file(), reg)
        return got


@dataclass
class Principal:
    """Who a good signature names."""
    driver: str
    kid: str
    role: str
    label: str = ""
    threads: list[str] = field(default_factory=list)      # customer: the threads it may see and write to
    folders: list[str] = field(default_factory=list)      # customer: where it may start threads

    @property
    def identity(self):
        from . import actor
        return actor.resolve(driver=self)

    @property
    def authority(self) -> str:
        """What its words are on this board: "user", "orchestrator" or "customer" (never a go-ahead)."""
        return AUTHORITY[self.role]

    def log(self) -> dict[str, Any]:
        """How the decisions log names it."""
        return {"source": "driver", "driver": self.driver, "role": self.role, "kid": self.kid}


def add(driver: str, role: str, label: str = "", threads: list[str] | None = None, folders: list[str] | None = None,
        expires: float | None = None, now: float | None = None) -> tuple[str, str]:
    """A new driver with its first key. Returns (key id, secret): the secret is shown once, to be handed to the driver.
    The user's, from the page."""
    if not ID_RE.match(driver):
        raise ValueError("a driver's id is lowercase letters, digits and dashes (at most 32)")
    if role not in ROLES:
        raise ValueError(f"role is one of {', '.join(ROLES)}")
    with _lock:
        reg = _read(registry_file())
        ds = reg.setdefault("drivers", {})
        if driver in ds and not ds[driver].get("revoked"):
            raise ValueError("that driver is already there: rotate its key instead")
        ds[driver] = {"role": role, "label": " ".join(str(label).split())[:80], "threads": list(threads or []),
                      "folders": list(folders or []), "created": now or time.time(), "expires": expires, "keys": []}
        _write(registry_file(), reg)
    return rotate(driver, now=now)


def rotate(driver: str, keep_old: bool = False, now: float | None = None) -> tuple[str, str]:
    """A new key for driver; the old ones stop working unless keep_old (then revoke them once the driver uses the new)."""
    with _lock:
        reg = _read(registry_file())
        d = (reg.get("drivers") or {}).get(driver)
        if not d or d.get("revoked"):
            raise ValueError("no such driver")
        keys = _read(keys_file())
        if not keep_old:
            for k in d["keys"]:
                k["revoked"] = now or time.time()
                keys.pop(k["kid"], None)
        kid, secret = f"{driver}.{secrets.token_hex(4)}", secrets.token_hex(32)
        d["keys"].append({"kid": kid, "created": now or time.time()})
        keys[kid] = secret
        _write(keys_file(), keys, secret=True)
        _write(registry_file(), reg)
    return kid, secret


def revoke(driver: str, now: float | None = None) -> bool:
    """driver can do nothing any more (its entry stays, for the log)."""
    with _lock:
        reg = _read(registry_file())
        d = (reg.get("drivers") or {}).get(driver)
        if not d:
            return False
        d["revoked"] = now or time.time()
        keys = _read(keys_file())
        for k in d["keys"]:
            k.setdefault("revoked", d["revoked"])
            keys.pop(k["kid"], None)
        _write(keys_file(), keys, secret=True)
        _write(registry_file(), reg)
    return True


def payload(kid: str, board: str, ts: str, nonce: str, method: str, path: str, body: bytes) -> bytes:
    return "\n".join([VERSION, kid, board, ts, nonce, method.upper(), path, hashlib.sha256(body).hexdigest()]).encode()


def sign(secret: str, kid: str, board: str, method: str, path: str, body: bytes, ts: float | None = None,
         nonce: str | None = None) -> str:
    """The header value for a request to board: v2.<key id>.<board>.<unix time>.<nonce>.<signature>. The remote client
    has the same few lines, so that it needs nothing of the board but its key."""
    stamp, once = str(int(ts if ts is not None else time.time())), nonce or secrets.token_hex(16)
    sig = hmac.new(secret.encode(), payload(kid, board, stamp, once, method, path, body), hashlib.sha256).hexdigest()
    return f"{VERSION}.{kid}.{board}.{stamp}.{once}.{sig}"


def verify(header: str, method: str, path: str, body: bytes, now: float | None = None) -> tuple[Principal | None, str]:
    """(the driver, "") when the header is a good, fresh, first-time signature for this request on this board, from a
    driver that is neither revoked nor expired; else (None, why). A good one is used up."""
    parts = (header or "").strip().split(".")
    if len(parts) != 7 or parts[0] != VERSION:            # v2 . <driver> . <8 hex> . board . time . nonce . sig
        return None, "not a driver signature"
    _v, drv, short, board, stamp, nonce, sig = parts
    kid = f"{drv}.{short}"
    if not KID_RE.match(kid) or not ID_RE.match(board) or not stamp.isdigit() or not NONCE_RE.match(nonce):
        return None, "not a driver signature"
    if board != board_name():
        return None, "the signature is for another board"
    clock = now if now is not None else time.time()
    if abs(clock - int(stamp)) > MAX_AGE:
        return None, "the signature is out of date (check the clocks)"
    if int(stamp) < STARTED - 1:
        return None, "the signature is from before this board started: sign again"
    with _lock:
        secret = _read(keys_file()).get(kid)
        d = (_read(registry_file()).get("drivers") or {}).get(drv) or {}
    if not secret or not d or d.get("revoked"):
        return None, "unknown or revoked key"
    if d.get("expires") and clock > float(d["expires"]):
        return None, "this driver's access has expired"
    want = hmac.new(str(secret).encode(), payload(kid, board, stamp, nonce, method, path, body), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(want, sig.lower()):
        return None, "the signature does not match this request"
    with _lock:
        for n in [n for n, at in _seen.items() if clock - at > 2 * MAX_AGE]:
            _seen.pop(n, None)
        if f"{kid}:{nonce}" in _seen:
            return None, "this signature was used before"
        _seen[f"{kid}:{nonce}"] = clock
    return Principal(drv, kid, str(d.get("role")), str(d.get("label") or ""), list(d.get("threads") or []),
                     list(d.get("folders") or [])), ""


def _under(folder: str, roots: list[str]) -> bool:
    norm = lambda p: str(p).replace("\\", "/").rstrip("/").lower()
    f = norm(folder)
    return any(f == norm(r) or f.startswith(norm(r) + "/") for r in roots if norm(r))


def allowed(p: Principal, action: str, thread: str = "", thread_driver: str = "", folder: str = "") -> tuple[bool, str]:
    """May driver p do action (on thread, made by thread_driver; or in folder for a new thread)? (True, "") or
    (False, why). A customer sees and writes to the threads it was given and the ones it started, nothing else; it
    starts threads only in its folders and never writes to the orchestrator."""
    if action in PAGE_ONLY:
        return False, "only the user's page does this"
    if action not in ACTIONS.get(p.role, set()):
        return False, f"a {p.role} may not {action}"
    if p.role != "customer":
        return True, ""
    if action == "new-thread":
        return (True, "") if folder and _under(folder, p.folders) else (False, "not a folder this customer works in")
    if not thread or thread in config.ORCH_LIKE:
        return False, "a customer writes to and reads only its own threads"
    if thread in p.threads or (thread_driver and thread_driver == p.driver):
        return True, ""
    return False, "not one of this customer's threads"
