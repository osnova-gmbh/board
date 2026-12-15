"""The user's own relay: how a message from the user's assistant session (a Claude desktop session, a terminal the user
started) reaches the board as the user's words, without opening the door to the agents the board started.

Why it is needed. The board names a caller by the process behind the connection (board/peers.py): a thread's agent,
the orchestrator, or "" for a process no agent run started. Since the caller guard that "" is a sender the board can't
name, and it gets no authority: a message the user relays through their own assistant session came in labelled as
a stranger's, and was not obeyed. The guard must stay: a thread's agent, or text an agent read, may never become the
user's or the orchestrator's go-ahead.

How it works. The board keeps a relay key in its data folder (runtime/relay-key, made on first use); each driver (who relays: "via")
has a key of its own derived from it. scripts/relay.py, which the user's assistant session runs, signs each request with
its driver's key: HMAC-SHA256 over who relays (via), the time, a
nonce, the method, the path and the hash of the body. The board accepts the request as the user's relay only when
  1. the signature is right, fresh (two minutes) and has not been seen before, and
  2. the caller is not an agent run the board started (a thread's agent, the orchestrator and its intake run: peers.py
     names them by job object and process ancestry, whatever they carry), and the lookup worked.
So the key alone is not enough: an agent that read the key file is still named as an agent and refused, and the board's
command hook cards the data folder's runtime part for agent commands. A process no agent run started and that has no
key (a stray one, a script an agent started through the shell's own services) stays a sender the board can't name.

What it carries. The user's authority on the routes open to callers without the page's session (board/web.py
AGENT_PATHS): their words to a thread or the orchestrator (the steps they name are their go-ahead), new threads, and
the routes of the user or the orchestrator (hold, wait, start-when, cloud, stop orders, rename, batch, ...). What the
page's click alone does stays the page's: thread settings, standing approvals, the buttons of a held or waiting thread,
"accept as done" in words, permission cards. Every relayed message is marked (message["relay"] = via), shown as "you,
through your assistant session (via)" on the page, told to the agent as "The user, relayed by their assistant session",
and logged ("relayed").

What it does not protect against. The board asks before a direct read of the runtime key. Attribution remains necessary.
Where the board can't name callers at all (neither Windows
nor Linux), the relay is off. Agents run under the same Windows account as the user's assistant session, so a
file is no secret from a process that is allowed to read it: a program an agent starts outside the board's job objects
(a scheduled task, a service, WMI, a parent-spoofing CreateProcess) can read the key and is not named as an agent. This
is the same limit as the agent marks (board/peers.py, "Known limits"); the key makes it deliberate work instead of a
mistake or a stray text. Nothing here is a wall against an agent set on getting round the board."""
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from . import config

VERSION = "v1"
HEADER = "X-Board-Relay"
MAX_AGE = 120                       # seconds a signed request stays good (either side of the board's clock)
VIA_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")        # who relays, as the assistant names itself: "claude-desktop"
_key: dict[str, str] = {}           # data folder -> key, read once
_seen: dict[str, float] = {}        # nonce -> signature expiry, for the replay check
_lock = threading.Lock()


def key_file():
    return config.DATA / "runtime" / "relay-key"


def key() -> str:
    """This board's relay key (kept in its data folder, so it outlives a restart): made on first use."""
    with _lock:
        got = _key.get(str(config.DATA))
        if got:
            return got
        f = key_file()
        try:
            got = f.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            got = ""
        except OSError:
            got = secrets.token_hex(32)                # unreadable now: a key for this run only, never over the file
            _key[str(config.DATA)] = got
            return got
        if len(got) < 32:
            got = secrets.token_hex(32)
            try:
                f.parent.mkdir(parents=True, exist_ok=True)
                try:
                    fd = os.open(f, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)     # never readable by others, even briefly
                except FileExistsError:                                               # empty or short: replace it
                    fd = os.open(f, os.O_WRONLY | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as out:
                    out.write(got)
            except OSError:
                pass                                   # a key that can't be kept: relays work until the next restart
        _key[str(config.DATA)] = got
        return got


def driver_key(via: str) -> str:
    """The key of one driver (one assistant session, one remote agent): derived from the board's key and its name, so
    each driver holds a credential of its own that shows nothing of the board's key or of another driver's. A key
    vault can hand a remote driver exactly this value; the board only ever checks a signature against it."""
    return hmac.new(key().encode(), b"relay-driver:" + via.encode(), hashlib.sha256).hexdigest()


def payload(via: str, ts: str, nonce: str, method: str, path: str, body: bytes) -> bytes:
    return "\n".join([VERSION, via, ts, nonce, method.upper(), path, hashlib.sha256(body).hexdigest()]).encode()


def sign(secret: str, via: str, method: str, path: str, body: bytes, ts: float | None = None,
         nonce: str | None = None) -> str:
    """The header value for a request: v1.<via>.<unix time>.<nonce>.<signature>, signed with secret, the driver's
    own key (driver_key). (scripts/relay.py has the same few lines, so that it needs nothing of the board.)"""
    stamp, once = str(int(ts if ts is not None else time.time())), nonce or secrets.token_hex(8)
    sig = hmac.new(secret.encode(), payload(via, stamp, once, method, path, body), hashlib.sha256).hexdigest()
    return f"{VERSION}.{via}.{stamp}.{once}.{sig}"


def verify(header: str, method: str, path: str, body: bytes, now: float | None = None) -> tuple[str, str]:
    """(via, "") when the header is a good signature for this request, else ("", why). A good one is used up: the same
    nonce counts once."""
    parts = (header or "").strip().split(".")
    if len(parts) != 5 or parts[0] != VERSION:
        return "", "not a relay signature"
    _v, via, stamp, nonce, sig = parts
    if not VIA_RE.fullmatch(via) or not (stamp.isascii() and stamp.isdigit() and len(stamp) <= 12)             or not re.fullmatch(r"[0-9a-f]{8,64}", nonce) or not re.fullmatch(r"[0-9a-fA-F]{64}", sig):
        return "", "not a relay signature"             # (any other signature text would also fail the comparison below)
    clock = now if now is not None else time.time()
    if abs(clock - int(stamp)) > MAX_AGE:
        return "", "the signature is out of date (check the clocks)"
    want = hmac.new(driver_key(via).encode(), payload(via, stamp, nonce, method, path, body), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(want, sig.lower()):
        return "", "the signature does not match this request"
    with _lock:
        ledger = key_file().with_name("relay-nonces.json")
        try:
            try:
                saved = json.loads(ledger.read_text(encoding="utf-8"))
            except FileNotFoundError:
                saved = {}
            if not isinstance(saved, dict):
                raise ValueError("invalid nonce ledger")
            # A future-dated signature stays valid until its signed timestamp + MAX_AGE.
            recent = {n: expiry for n, expiry in saved.items() if expiry >= clock}
            if nonce in recent or (nonce in _seen and _seen[nonce] >= clock):
                return "", "this signature was used before"
            recent[nonce] = int(stamp) + MAX_AGE
            tmp = ledger.with_suffix(f".{secrets.token_hex(8)}.tmp")
            with tmp.open("x", encoding="utf-8") as out:
                json.dump(recent, out)
            tmp.replace(ledger)
            _seen.clear()
            _seen.update(recent)
        except (OSError, ValueError, TypeError):
            return "", "cannot verify the relay nonce ledger"
    return via, ""
