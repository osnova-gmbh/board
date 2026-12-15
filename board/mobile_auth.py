"""Opt-in native credentials. Raw runtime keys only; no pairing or hash-only HMAC verification."""
import hashlib
import hmac
import ipaddress
import os
import re
import threading
import time
from collections import OrderedDict
from collections.abc import Mapping
from email.message import Message
from typing import Any

HEADER = "X-Cogit-Auth"
MAX_BODY = 26 * 1024 * 1024
MAX_SKEW = 120
# A future-dated signature can remain valid for 240 seconds after first receipt.
REPLAY_TTL = 241
REPLAY_LIMIT = 4096
_ID = r"[A-Za-z0-9_-]{1,64}"
_POP = re.compile(rf"v1\.({_ID})\.([1-9][0-9]{{0,11}})\.([A-Za-z0-9_-]{{16,128}})\.([0-9a-f]{{128}})")
_BEARER = re.compile(r"Bearer ([A-Za-z0-9._~+/-]{1,2048}=*)", re.ASCII)
_seen: OrderedDict[tuple[str, str], float] = OrderedDict()
_lock = threading.Lock()


def values(headers: Message | Mapping[str, str], name: str) -> list[str]:
    if isinstance(headers, Message):
        return headers.get_all(name, [])
    return [v for k, v in headers.items() if k.lower() == name.lower()]


def presented(headers: Message | Mapping[str, str]) -> bool:
    return bool(values(headers, HEADER) or values(headers, "Authorization"))


def is_loopback(client_address: Any) -> bool:
    """True for loopback peers (127.0.0.0/8, ::1, ::ffff:127.0.0.0/8) or synthetic non-socket handlers."""
    if not isinstance(client_address, tuple) or not client_address or not isinstance(client_address[0], str):
        return True
    host = client_address[0].split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped.is_loopback
    return ip.is_loopback


def body_size(headers: Message | Mapping[str, str], method: str) -> int:
    """Reject ambiguous framing before reading any credentialed body."""
    lengths = values(headers, "Content-Length")
    if values(headers, "Transfer-Encoding") or len(lengths) > 1:
        raise ValueError("ambiguous framing")
    length = lengths[0] if lengths else "0"
    if not re.fullmatch(r"0|[1-9][0-9]{0,8}", length):
        raise ValueError("invalid length")
    size = int(length)
    if size > MAX_BODY or (method == "GET" and size):
        raise ValueError("invalid size")
    return size


def device_key(device: str) -> bytes | None:
    """Single explicit device in v1; replace this resolver for a future per-device key store."""
    allowed = os.environ.get("BOARD_MOBILE_DEVICE_ID", "primary")
    revoked = os.environ.get("BOARD_MOBILE_REVOKED_DEVICE_IDS", "").split(",")
    secret = os.environ.get("BOARD_MOBILE_SECRET", "")
    if not secret or device != allowed or device in revoked:
        return None
    return secret.encode("utf-8")


def verify(headers: Message | Mapping[str, str], method: str, target: str, body: bytes) -> str:
    """Return a safe audit identity or empty string. Caller must check peer identity first."""
    pop, bearer = values(headers, HEADER), values(headers, "Authorization")
    if len(pop) + len(bearer) != 1 or len(body) > MAX_BODY:
        return ""
    # Origin-form ASCII wire targets (Unicode must be percent encoded); no normalization.
    if not target.startswith("/") or target.startswith("//") or not all(33 <= ord(c) <= 126 for c in target) or "#" in target:
        return ""
    if method not in ("GET", "POST"):
        return ""
    if bearer:
        match = _BEARER.fullmatch(bearer[0])
        token = os.environ.get("BOARD_MOBILE_BEARER_TOKEN", "")
        if match and len(match[1]) <= 2048 and token and hmac.compare_digest(match[1].encode(), token.encode("utf-8")):
            return "bearer"
        return ""
    match = _POP.fullmatch(pop[0])
    if not match:
        return ""
    device, ts, nonce, mac = match.groups()
    key = device_key(device)
    if key is None or abs(int(time.time()) - int(ts)) > MAX_SKEW:
        return ""
    canonical = "\n".join((method, target, ts, nonce, hashlib.sha512(body).hexdigest())).encode("utf-8")
    if not hmac.compare_digest(hmac.new(key, canonical, hashlib.sha512).hexdigest(), mac):
        return ""
    # Claim only after verification, atomically. Never evict a still-valid nonce on overflow.
    with _lock:
        now = time.monotonic()
        while _seen and next(iter(_seen.values())) <= now:
            _seen.popitem(last=False)
        identity = (device, nonce)
        if identity in _seen or len(_seen) >= REPLAY_LIMIT:
            return ""
        _seen[identity] = now + REPLAY_TTL
    return device
