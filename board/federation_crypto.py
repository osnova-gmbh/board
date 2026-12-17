"""Ed25519 cryptography, request/envelope signing, and public-key trust for Board federation.

Uses ``cryptography`` (OpenSSL) when available and falls back to a verified RFC 8032 pure-Python
Ed25519 implementation so standalone/minimal Python 3.11 environments work with identical wire
bytes (32-byte raw seeds, 32-byte raw public keys, 64-byte raw signatures).

Target VPS boards hold only public keys; a compromised VPS cannot forge signed commands to peers.
"""
from __future__ import annotations

import base64
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
import hashlib
import re
import secrets
import threading
import time
from typing import Any

from .actor import Principal
from .db import canonical, utc_stamp

try:
    from cryptography.exceptions import InvalidSignature as _CryptoInvalidSignature
    from cryptography.hazmat.primitives import serialization as _crypto_serialization
    from cryptography.hazmat.primitives.asymmetric import ed25519 as _crypto_ed25519
    HAS_CRYPTOGRAPHY = True
except ImportError:  # pragma: no cover - exercised in zero-dependency CI
    _CryptoInvalidSignature = Exception  # type: ignore[misc,assignment]
    _crypto_serialization = None  # type: ignore[assignment]
    _crypto_ed25519 = None  # type: ignore[assignment]
    HAS_CRYPTOGRAPHY = False


VERSION = "v3"
HEADER = "X-Board-Federation"
MAX_SKEW = 120
REPLAY_TTL = 241
REPLAY_LIMIT = 8192
ROLES = ("master", "manager", "owner", "peer")
BOARD_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
KID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}\.[0-9a-f]{8}$")
NONCE_RE = re.compile(r"^[A-Za-z0-9_-]{16,128}$")

# ---- Pure-Python RFC 8032 Ed25519 (exact curve25519 twisted Edwards) ----------------------------------------------

_P = (1 << 255) - 19
_L = (1 << 252) + 27742317777372353535851937790883648493
_D = (-121665 * pow(121666, _P - 2, _P)) % _P
_I = pow(2, (_P - 1) // 4, _P)
_BY = (4 * pow(5, _P - 2, _P)) % _P


def _recover_x(y: int, sign: int) -> int | None:
    if y >= _P:
        return None
    x2 = ((y * y - 1) * pow((_D * y * y + 1) % _P, _P - 2, _P)) % _P
    if x2 == 0:
        return 0 if sign == 0 else None
    x = pow(x2, (_P + 3) // 8, _P)
    if (x * x - x2) % _P != 0:
        x = (x * _I) % _P
    if (x * x - x2) % _P != 0:
        return None
    if (x & 1) != sign:
        x = _P - x
    return x


_BX_OPT = _recover_x(_BY, 0)
if _BX_OPT is None:  # pragma: no cover - constant curve basepoint
    raise RuntimeError("invalid Ed25519 basepoint")
_BX: int = _BX_OPT
_BASE = (_BX, _BY, 1, (_BX * _BY) % _P)
_NEUTRAL = (0, 1, 1, 0)


def _point_add(p: tuple[int, int, int, int], q: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    x1, y1, z1, t1 = p
    x2, y2, z2, t2 = q
    a = ((y1 - x1) * (y2 - x2)) % _P
    b = ((y1 + x1) * (y2 + x2)) % _P
    c = (t1 * 2 * _D * t2) % _P
    d = (z1 * 2 * z2) % _P
    e = (b - a) % _P
    f = (d - c) % _P
    g = (d + c) % _P
    h = (b + a) % _P
    return ((e * f) % _P, (g * h) % _P, (f * g) % _P, (e * h) % _P)


def _point_mul(scalar: int, point: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    acc = _NEUTRAL
    cur = point
    s = scalar
    while s > 0:
        if s & 1:
            acc = _point_add(acc, cur)
        cur = _point_add(cur, cur)
        s >>= 1
    return acc


def _point_encode(point: tuple[int, int, int, int]) -> bytes:
    x, y, z, _ = point
    zinv = pow(z, _P - 2, _P)
    px = (x * zinv) % _P
    py = (y * zinv) % _P
    encoded = bytearray(py.to_bytes(32, "little"))
    encoded[31] |= (px & 1) << 7
    return bytes(encoded)


def _point_decode(data: bytes) -> tuple[int, int, int, int] | None:
    if len(data) != 32:
        return None
    raw = int.from_bytes(data, "little")
    y = raw & ((1 << 255) - 1)
    sign = (raw >> 255) & 1
    x = _recover_x(y, sign)
    if x is None:
        return None
    return (x, y, 1, (x * y) % _P)


def _point_equal(p: tuple[int, int, int, int], q: tuple[int, int, int, int]) -> bool:
    x1, y1, z1, _ = p
    x2, y2, z2, _ = q
    return ((x1 * z2 - x2 * z1) % _P == 0) and ((y1 * z2 - y2 * z1) % _P == 0)


def _clamp_scalar(seed: bytes) -> tuple[int, bytes]:
    digest = hashlib.sha512(seed).digest()
    a_bytes = bytearray(digest[:32])
    a_bytes[0] &= 248
    a_bytes[31] &= 127
    a_bytes[31] |= 64
    return int.from_bytes(a_bytes, "little"), digest[32:]


def _pure_public_key(seed: bytes) -> bytes:
    if len(seed) != 32:
        raise ValueError("Ed25519 private key seed must be 32 bytes")
    a, _ = _clamp_scalar(seed)
    return _point_encode(_point_mul(a, _BASE))


def _pure_sign(seed: bytes, message: bytes) -> bytes:
    if len(seed) != 32:
        raise ValueError("Ed25519 private key seed must be 32 bytes")
    a, prefix = _clamp_scalar(seed)
    pub = _point_encode(_point_mul(a, _BASE))
    r = int.from_bytes(hashlib.sha512(prefix + message).digest(), "little") % _L
    r_bytes = _point_encode(_point_mul(r, _BASE))
    k = int.from_bytes(hashlib.sha512(r_bytes + pub + message).digest(), "little") % _L
    s = (r + k * a) % _L
    return r_bytes + s.to_bytes(32, "little")


def _pure_verify(public_key: bytes, message: bytes, signature: bytes) -> bool:
    if len(public_key) != 32 or len(signature) != 64:
        return False
    a_point = _point_decode(public_key)
    r_point = _point_decode(signature[:32])
    if a_point is None or r_point is None:
        return False
    s = int.from_bytes(signature[32:], "little")
    if s >= _L:
        return False
    k = int.from_bytes(hashlib.sha512(signature[:32] + public_key + message).digest(), "little") % _L
    lhs = _point_mul(s, _BASE)
    rhs = _point_add(r_point, _point_mul(k, a_point))
    return _point_equal(lhs, rhs)


# ---- Public Ed25519 API -------------------------------------------------------------------------------------------

def b64u_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def b64u_decode(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def generate_keypair(*, issuer: str = "master", use_pure: bool = False) -> tuple[str, str, str]:
    """Generate a new Ed25519 keypair: returns (key_id, private_seed_b64u, public_key_b64u)."""
    clean_issuer = issuer.strip().lower()
    if not BOARD_ID_RE.match(clean_issuer):
        raise ValueError(f"invalid key issuer: {issuer!r}")
    seed = secrets.token_bytes(32)
    pub = public_key_from_seed(seed, use_pure=use_pure)
    kid = f"{clean_issuer}.{secrets.token_hex(4)}"
    return kid, b64u_encode(seed), b64u_encode(pub)


def public_key_from_seed(seed: bytes, *, use_pure: bool = False) -> bytes:
    if len(seed) != 32:
        raise ValueError("Ed25519 private key seed must be 32 bytes")
    if HAS_CRYPTOGRAPHY and not use_pure:
        key = _crypto_ed25519.Ed25519PrivateKey.from_private_bytes(seed)
        return key.public_key().public_bytes(
            encoding=_crypto_serialization.Encoding.Raw,
            format=_crypto_serialization.PublicFormat.Raw,
        )
    return _pure_public_key(seed)


def ed25519_sign(seed: bytes, message: bytes, *, use_pure: bool = False) -> bytes:
    if len(seed) != 32:
        raise ValueError("Ed25519 private key seed must be 32 bytes")
    if HAS_CRYPTOGRAPHY and not use_pure:
        key = _crypto_ed25519.Ed25519PrivateKey.from_private_bytes(seed)
        return key.sign(message)
    return _pure_sign(seed, message)


def ed25519_verify(public_key: bytes, message: bytes, signature: bytes, *, use_pure: bool = False) -> bool:
    if len(public_key) != 32 or len(signature) != 64:
        return False
    if HAS_CRYPTOGRAPHY and not use_pure:
        try:
            key = _crypto_ed25519.Ed25519PublicKey.from_public_bytes(public_key)
            key.verify(signature, message)
            return True
        except (_CryptoInvalidSignature, ValueError):
            return False
    return _pure_verify(public_key, message, signature)


# ---- Request & Envelope Signing -----------------------------------------------------------------------------------

@dataclass(frozen=True)
class FederationKey:
    """Public key metadata stored on a target board (never contains a private key)."""
    key_id: str
    issuer_board: str
    role: str
    public_key_b64: str
    revoked: bool = False
    expires_at: float | None = None

    @property
    def principal(self) -> Principal:
        return Principal("federation", self.issuer_board)


class ReplayCache:
    """Bounded thread-safe single-use nonce cache with TTL eviction."""

    def __init__(self, *, ttl: float = REPLAY_TTL, limit: int = REPLAY_LIMIT) -> None:
        self._ttl = float(ttl)
        self._limit = int(limit)
        self._lock = threading.Lock()
        self._seen: OrderedDict[tuple[str, str], float] = OrderedDict()

    def claim(self, key_id: str, nonce: str, now: float | None = None) -> bool:
        """Atomically record (key_id, nonce); return False on replay or cache saturation."""
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            while self._seen and next(iter(self._seen.values())) <= ts:
                self._seen.popitem(last=False)
            token = (key_id, nonce)
            if token in self._seen or len(self._seen) >= self._limit:
                return False
            self._seen[token] = ts + self._ttl
            return True


def signing_payload(
    key_id: str,
    target_board: str,
    ts: str,
    nonce: str,
    method: str,
    path: str,
    body: bytes,
) -> bytes:
    body_hash = hashlib.sha256(body).hexdigest()
    return "\n".join((VERSION, key_id, target_board, ts, nonce, method.upper(), path, body_hash)).encode("utf-8")


def sign_request(
    private_key_b64: str,
    key_id: str,
    target_board: str,
    method: str,
    path: str,
    body: bytes,
    *,
    ts: float | None = None,
    nonce: str | None = None,
) -> str:
    """Sign an HTTP request targeting target_board; returns the X-Board-Federation header value."""
    stamp = str(int(time.time() if ts is None else ts))
    once = nonce or secrets.token_hex(16)
    seed = b64u_decode(private_key_b64)
    msg = signing_payload(key_id, target_board, stamp, once, method, path, body)
    sig = b64u_encode(ed25519_sign(seed, msg))
    return f"{VERSION}.{key_id}.{target_board}.{stamp}.{once}.{sig}"


def verify_request(
    header: str,
    target_board: str,
    method: str,
    path: str,
    body: bytes,
    key_resolver: Callable[[str], FederationKey | None],
    *,
    now: float | None = None,
    replay_cache: ReplayCache | None = None,
    min_ts: float | None = None,
) -> tuple[FederationKey | None, str]:
    """Verify an X-Board-Federation Ed25519 header against target_board and key_resolver."""
    parts = (header or "").strip().split(".")
    # Format: v3.<issuer>.<8hex>.<target_board>.<ts>.<nonce>.<sig>
    if len(parts) != 7 or parts[0] != VERSION:
        return None, "invalid federation signature format"
    _v, issuer, short, target, stamp, nonce, sig_b64 = parts
    kid = f"{issuer}.{short}"
    if not KID_RE.match(kid) or not BOARD_ID_RE.match(target) or not stamp.isdigit() or not NONCE_RE.match(nonce):
        return None, "malformed federation signature fields"
    if target != target_board:
        return None, "signature target board mismatch"
    clock = time.time() if now is None else float(now)
    ts_val = int(stamp)
    if abs(clock - ts_val) > MAX_SKEW:
        return None, "signature timestamp outside allowed skew"
    if min_ts is not None and ts_val < int(min_ts) - 1:
        return None, "signature predates server start"
    key = key_resolver(kid)
    if key is None or key.revoked:
        return None, "unknown or revoked federation key"
    if key.role not in ROLES:
        return None, "invalid federation key role"
    if key.expires_at is not None and clock > float(key.expires_at):
        return None, "federation key expired"
    try:
        pub = b64u_decode(key.public_key_b64)
        sig = b64u_decode(sig_b64)
    except ValueError:
        return None, "invalid base64 key or signature"
    msg = signing_payload(kid, target, stamp, nonce, method, path, body)
    if not ed25519_verify(pub, msg, sig):
        return None, "signature verification failed"
    if replay_cache is not None and not replay_cache.claim(kid, nonce):
        return None, "replayed federation nonce"
    return key, ""


def sign_envelope(
    private_key_b64: str,
    key_id: str,
    target_board: str,
    envelope: dict[str, Any],
    *,
    ts: float | None = None,
    nonce: str | None = None,
) -> dict[str, Any]:
    """Create a carrier-agnostic end-to-end Ed25519-signed command packet (e.g., for Go Messaging Gateway)."""
    raw = canonical(envelope).encode("utf-8")
    header = sign_request(private_key_b64, key_id, target_board, "ENVELOPE", "/remote/v1/commands", raw, ts=ts, nonce=nonce)
    return {"envelope": envelope, "signature": header}


def verify_envelope(
    packet: dict[str, Any],
    target_board: str,
    key_resolver: Callable[[str], FederationKey | None],
    *,
    now: float | None = None,
    replay_cache: ReplayCache | None = None,
    min_ts: float | None = None,
) -> tuple[FederationKey | None, dict[str, Any] | None, str]:
    """Verify an end-to-end signed packet delivered via any carrier (direct or Go Messaging Gateway)."""
    if not isinstance(packet, dict):
        return None, None, "invalid packet"
    envelope = packet.get("envelope")
    signature = packet.get("signature")
    if not isinstance(envelope, dict) or not isinstance(signature, str):
        return None, None, "missing envelope or signature"
    raw = canonical(envelope).encode("utf-8")
    key, err = verify_request(
        signature,
        target_board,
        "ENVELOPE",
        "/remote/v1/commands",
        raw,
        key_resolver,
        now=now,
        replay_cache=replay_cache,
        min_ts=min_ts,
    )
    if key is None:
        return None, None, err
    return key, envelope, ""


class FederationKeyStore:
    """Public-key trust store backed by an in-memory map and optional SqliteBoardStore principals table."""

    def __init__(self, repository: Any = None) -> None:
        self._repo = repository
        self._lock = threading.Lock()
        self._keys: dict[str, FederationKey] = {}

    def register(
        self,
        key_id: str,
        issuer_board: str,
        public_key_b64: str,
        *,
        role: str = "master",
        expires_at: float | None = None,
    ) -> FederationKey:
        if not KID_RE.match(key_id):
            raise ValueError(f"invalid federation key_id: {key_id!r}")
        if not BOARD_ID_RE.match(issuer_board):
            raise ValueError(f"invalid issuer_board: {issuer_board!r}")
        if role not in ROLES:
            raise ValueError(f"unsupported federation role: {role!r}")
        if len(b64u_decode(public_key_b64)) != 32:
            raise ValueError("Ed25519 public key must decode to 32 bytes")
        entry = FederationKey(
            key_id=key_id,
            issuer_board=issuer_board,
            role=role,
            public_key_b64=public_key_b64,
            revoked=False,
            expires_at=expires_at,
        )
        with self._lock:
            self._keys[key_id] = entry
        if self._repo is not None and hasattr(self._repo, "upsert_principal"):
            self._repo.upsert_principal(
                f"fedkey:{key_id}",
                "federation-key",
                key_id,
                kind="board",
                role=role,
                status="active",
                meta={"issuer_board": issuer_board, "public_key_b64": public_key_b64, "expires_at": expires_at},
                revoked_at=None,
            )
        return entry

    def revoke(self, key_id: str) -> bool:
        with self._lock:
            existing = self._keys.get(key_id)
            if existing is not None:
                self._keys[key_id] = FederationKey(
                    key_id=existing.key_id,
                    issuer_board=existing.issuer_board,
                    role=existing.role,
                    public_key_b64=existing.public_key_b64,
                    revoked=True,
                    expires_at=existing.expires_at,
                )
        if self._repo is not None and hasattr(self._repo, "get_principal"):
            row = self._repo.get_principal("federation-key", key_id)
            if row is not None:
                self._repo.upsert_principal(
                    row["principal_id"],
                    "federation-key",
                    key_id,
                    kind=row["kind"],
                    role=row["role"],
                    status="revoked",
                    meta=row["meta"],
                    revoked_at=utc_stamp(),
                )
                return True
        return existing is not None

    def resolve(self, key_id: str) -> FederationKey | None:
        with self._lock:
            found = self._keys.get(key_id)
        if found is not None:
            return found
        if self._repo is not None and hasattr(self._repo, "get_principal"):
            row = self._repo.get_principal("federation-key", key_id)
            if row is not None:
                meta = row.get("meta") if isinstance(row.get("meta"), dict) else {}
                pub = str(meta.get("public_key_b64") or "")
                issuer = str(meta.get("issuer_board") or "")
                if pub and issuer:
                    return FederationKey(
                        key_id=key_id,
                        issuer_board=issuer,
                        role=str(row.get("role") or "peer"),
                        public_key_b64=pub,
                        revoked=bool(row.get("revoked_at")) or row.get("status") == "revoked",
                        expires_at=float(meta["expires_at"]) if meta.get("expires_at") is not None else None,
                    )
        return None
