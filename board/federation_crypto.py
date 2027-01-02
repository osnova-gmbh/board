"""Ed25519 cryptography, request/envelope/receipt signing, and public-key trust for Board federation.

Uses the maintained ``cryptography`` library (OpenSSL Ed25519) exclusively — no custom elliptic-curve
arithmetic. Target VPS boards store only public keys in ``principals``; revocations are durable
across restarts and key removals from configuration.
"""
from __future__ import annotations

import base64
from collections.abc import Callable, Iterable
from dataclasses import dataclass
import hashlib
import re
import secrets
import threading
import time
from typing import Any
from urllib.parse import quote

from .actor import Principal
from .db import canonical, utc_stamp

try:
    from cryptography.exceptions import InvalidSignature as _CryptoInvalidSignature
    from cryptography.hazmat.primitives import serialization as _crypto_serialization
    from cryptography.hazmat.primitives.asymmetric import ed25519 as _crypto_ed25519
    HAS_CRYPTOGRAPHY = True
except ImportError:  # pragma: no cover
    _CryptoInvalidSignature = Exception  # type: ignore[misc,assignment]
    _crypto_serialization = None  # type: ignore[assignment]
    _crypto_ed25519 = None  # type: ignore[assignment]
    HAS_CRYPTOGRAPHY = False


VERSION = "v3"
HEADER = "X-Board-Federation"
MAX_SKEW = 120
REPLAY_TTL = 241
REPLAY_PRUNE_INTERVAL = 30.0
DEFAULT_ROLE = "peer"
ROLES = ("peer", "manager", "master", "owner")
BOARD_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
KID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}\.[0-9a-f]{8}$")
NONCE_RE = re.compile(r"^[A-Za-z0-9_-]{16,128}$")
GATEWAY_OP_RE = re.compile(r"^[a-z][a-z0-9._-]{0,95}$")


def _require_cryptography() -> None:
    if not HAS_CRYPTOGRAPHY or _crypto_ed25519 is None or _crypto_serialization is None:
        raise RuntimeError("the maintained 'cryptography' package is required for Ed25519 federation signing")


def b64u_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def b64u_decode(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def generate_keypair(*, issuer: str = "master") -> tuple[str, str, str]:
    """Generate a new Ed25519 keypair: returns (key_id, private_seed_b64u, public_key_b64u)."""
    _require_cryptography()
    clean_issuer = issuer.strip().lower()
    if not BOARD_ID_RE.match(clean_issuer):
        raise ValueError(f"invalid key issuer: {issuer!r}")
    seed = secrets.token_bytes(32)
    pub = public_key_from_seed(seed)
    kid = f"{clean_issuer}.{secrets.token_hex(4)}"
    return kid, b64u_encode(seed), b64u_encode(pub)


def public_key_from_seed(seed: bytes) -> bytes:
    _require_cryptography()
    if len(seed) != 32:
        raise ValueError("Ed25519 private key seed must be 32 bytes")
    key = _crypto_ed25519.Ed25519PrivateKey.from_private_bytes(seed)
    return key.public_key().public_bytes(
        encoding=_crypto_serialization.Encoding.Raw,
        format=_crypto_serialization.PublicFormat.Raw,
    )


def ed25519_sign(seed: bytes, message: bytes) -> bytes:
    _require_cryptography()
    if len(seed) != 32:
        raise ValueError("Ed25519 private key seed must be 32 bytes")
    key = _crypto_ed25519.Ed25519PrivateKey.from_private_bytes(seed)
    return key.sign(message)


def ed25519_verify(public_key: bytes, message: bytes, signature: bytes) -> bool:
    _require_cryptography()
    if len(public_key) != 32 or len(signature) != 64:
        return False
    try:
        key = _crypto_ed25519.Ed25519PublicKey.from_public_bytes(public_key)
        key.verify(signature, message)
        return True
    except (_CryptoInvalidSignature, ValueError):
        return False


# ---- Request, Gateway-Envelope, and Receipt Signing ---------------------------------------------------------------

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
    """Thread-safe single-use (sender, message) cache with TTL eviction.

    With a store the claim is a durable atomic upsert into ``federation_replay_cache``, so replay
    protection survives restarts and is shared by every thread. Without one it is a process-local
    fallback. There is no entry-count ceiling: rows live for ``ttl`` seconds and are pruned in the
    background, never on the request path.
    """

    def __init__(
        self,
        store: Any = None,
        *,
        ttl: float = REPLAY_TTL,
        prune_interval: float = REPLAY_PRUNE_INTERVAL,
    ) -> None:
        self._store = store
        self._ttl = float(ttl)
        self._prune_interval = float(prune_interval)
        self._lock = threading.Lock()
        self._seen: dict[tuple[str, str], float] = {}
        self._next_prune = 0.0
        self._pruning = False

    def claim(self, key_id: str, nonce: str, now: float | None = None) -> bool:
        """Atomically record (key_id, nonce); return False on replay (or an unreadable store)."""
        ts = time.time() if now is None else float(now)
        self._maybe_prune(ts)
        if self._store is not None:
            try:
                return bool(self._store.claim_federation_replay(key_id, nonce, ts, self._ttl))
            except OSError:
                return False  # fail closed: never accept what cannot be recorded
        with self._lock:
            token = (key_id, nonce)
            if self._seen.get(token, 0.0) > ts:
                return False
            self._seen[token] = ts + self._ttl
            return True

    def prune(self, now: float | None = None) -> int:
        """Delete expired entries now; return how many were removed."""
        ts = time.time() if now is None else float(now)
        if self._store is not None:
            return int(self._store.prune_federation_replay(ts))
        with self._lock:
            expired = [k for k, exp in self._seen.items() if exp <= ts]
            for k in expired:
                del self._seen[k]
            return len(expired)

    def _maybe_prune(self, ts: float) -> None:
        with self._lock:
            if self._pruning or ts < self._next_prune:
                return
            self._pruning = True
            self._next_prune = ts + self._prune_interval
        if self._store is None:
            try:
                self.prune(ts)
            finally:
                self._pruning = False
            return
        threading.Thread(target=self._prune_bg, args=(ts,), name="federation-replay-prune", daemon=True).start()

    def _prune_bg(self, ts: float) -> None:
        try:
            self.prune(ts)
        except OSError:  # best effort: claim() reclaims expired rows regardless
            return
        finally:
            self._pruning = False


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
    if not KID_RE.match(kid) or not BOARD_ID_RE.match(target) or not re.fullmatch(r"[0-9]{1,20}", stamp) or not NONCE_RE.match(nonce):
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
    if replay_cache is not None and not replay_cache.claim(kid, nonce, now=clock):
        return None, "replayed federation nonce"
    return key, ""


def _gateway_sig_path(operation: str, recipient_id: str, idempotency_key: str) -> str:
    return (
        f"/remote/v1/gateway/{quote(operation, safe='.')}"
        f"?recipient={quote(recipient_id, safe=':')}"
        f"&key={quote(idempotency_key, safe='')}"
    )


def sign_envelope(
    private_key_b64: str,
    key_id: str,
    target_board: str,
    envelope: dict[str, Any],
    *,
    operation: str = "board.command",
    recipient_id: str = "",
    idempotency_key: str = "",
    ts: float | None = None,
    nonce: str | None = None,
) -> dict[str, Any]:
    """Create a carrier-agnostic end-to-end Ed25519-signed packet binding gateway operation, recipient, and key."""
    if not GATEWAY_OP_RE.match(operation):
        raise ValueError(f"invalid gateway operation: {operation!r}")
    eff_recipient = recipient_id or f"board:{target_board}"
    raw = canonical(envelope).encode("utf-8")
    sig_path = _gateway_sig_path(operation, eff_recipient, idempotency_key)
    header = sign_request(private_key_b64, key_id, target_board, "ENVELOPE", sig_path, raw, ts=ts, nonce=nonce)
    return {
        "envelope": envelope,
        "operation": operation,
        "recipient_id": eff_recipient,
        "idempotency_key": idempotency_key,
        "signature": header,
    }


def verify_envelope(
    packet: dict[str, Any],
    target_board: str,
    key_resolver: Callable[[str], FederationKey | None],
    *,
    expected_operation: str,
    expected_recipient_id: str,
    expected_idempotency_key: str,
    now: float | None = None,
    replay_cache: ReplayCache | None = None,
    min_ts: float | None = None,
) -> tuple[FederationKey | None, dict[str, Any] | None, str]:
    """Verify an end-to-end signed packet ensuring outer gateway operation, recipient, and key match the signature."""
    if not isinstance(packet, dict):
        return None, None, "invalid packet"
    envelope = packet.get("envelope")
    signature = packet.get("signature")
    if not isinstance(envelope, dict) or not isinstance(signature, str):
        return None, None, "missing envelope or signature"
    if not expected_operation or not GATEWAY_OP_RE.match(expected_operation):
        return None, None, "invalid gateway operation"
    if str(packet.get("operation") or "") != expected_operation:
        return None, None, "gateway operation binding mismatch"
    if str(packet.get("recipient_id") or "") != expected_recipient_id:
        return None, None, "gateway recipient binding mismatch"
    if str(packet.get("idempotency_key") or "") != expected_idempotency_key:
        return None, None, "gateway idempotency key binding mismatch"
    raw = canonical(envelope).encode("utf-8")
    sig_path = _gateway_sig_path(expected_operation, expected_recipient_id, expected_idempotency_key)
    key, err = verify_request(
        signature,
        target_board,
        "ENVELOPE",
        sig_path,
        raw,
        key_resolver,
        now=now,
        replay_cache=replay_cache,
        min_ts=min_ts,
    )
    if key is None:
        return None, None, err
    return key, envelope, ""


def _receipt_signing_bytes(board_id: str, receipt: dict[str, Any]) -> bytes:
    payload = {k: v for k, v in receipt.items() if k != "receipt_signature"}
    digest = hashlib.sha256(canonical(payload).encode("utf-8")).hexdigest()
    return f"{VERSION}\nRECEIPT\n{board_id}\n{digest}".encode()


def sign_receipt(private_key_b64: str, board_id: str, receipt: dict[str, Any]) -> str:
    """Sign a peer response receipt with the VPS board's Ed25519 private key."""
    seed = b64u_decode(private_key_b64)
    sig = ed25519_sign(seed, _receipt_signing_bytes(board_id, receipt))
    return f"{VERSION}.{board_id}.{b64u_encode(sig)}"


def verify_receipt(
    receipt: dict[str, Any],
    signature: str,
    peer_public_key_b64: str,
    expected_board_id: str,
) -> tuple[bool, str]:
    """Verify a peer's Ed25519 receipt signature over canonical receipt contents."""
    parts = (signature or "").strip().split(".")
    if len(parts) != 3 or parts[0] != VERSION:
        return False, "invalid receipt signature format"
    _v, signer_board, sig_b64 = parts
    if signer_board != expected_board_id:
        return False, "receipt signer board mismatch"
    try:
        pub = b64u_decode(peer_public_key_b64)
        sig = b64u_decode(sig_b64)
    except ValueError:
        return False, "invalid receipt key or signature encoding"
    if not ed25519_verify(pub, _receipt_signing_bytes(expected_board_id, receipt), sig):
        return False, "receipt signature verification failed"
    return True, ""


# ---- Public-Key Trust Store (Durable Revocations + Least Privilege) -----------------------------------------------

class FederationKeyStore:
    """Public-key trust store backed by an in-memory map and SqliteBoardStore principals table.

    Security invariants:
    - Defaults to least privilege ('peer' read-only) whenever role is omitted.
    - Never un-revokes a previously revoked key on restart or re-registration.
    - Removing a key from configured trusted_keys revokes it durably in principals.
    """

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
        role: str = DEFAULT_ROLE,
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

        # Never un-revoke a key already revoked in memory or persisted in SQLite principals.
        already_revoked = False
        with self._lock:
            existing_mem = self._keys.get(key_id)
            if existing_mem is not None and existing_mem.revoked:
                already_revoked = True
        if not already_revoked and self._repo is not None and hasattr(self._repo, "get_principal"):
            persisted = self._repo.get_principal("federation-key", key_id)
            if persisted is not None and (persisted.get("revoked_at") or persisted.get("status") == "revoked"):
                already_revoked = True

        entry = FederationKey(
            key_id=key_id,
            issuer_board=issuer_board,
            role=role,
            public_key_b64=public_key_b64,
            revoked=already_revoked,
            expires_at=expires_at,
        )
        with self._lock:
            self._keys[key_id] = entry
        if self._repo is not None and hasattr(self._repo, "upsert_principal") and not already_revoked:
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

    def sync_trusted_keys(self, configured_entries: Iterable[dict[str, Any]]) -> None:
        """Reconcile configured trusted_keys with persisted principals.

        - Preserves any prior revocation for keys still listed in config.
        - Durably revokes any active DB key that was removed from configured_entries.
        - Defaults omitted role to least privilege ('peer').
        """
        configured_ids: set[str] = set()
        for entry in configured_entries:
            if not isinstance(entry, dict):
                continue
            kid = str(entry.get("key_id") or "").strip()
            issuer = str(entry.get("issuer_board") or "").strip().lower()
            pub = str(entry.get("public_key_b64") or "").strip()
            role = str(entry.get("role") or DEFAULT_ROLE).strip().lower()
            exp = float(entry["expires_at"]) if entry.get("expires_at") is not None else None
            if kid and issuer and pub:
                configured_ids.add(kid)
                self.register(kid, issuer, pub, role=role, expires_at=exp)

        if self._repo is not None and hasattr(self._repo, "list_principals"):
            for row in self._repo.list_principals("federation-key"):
                kid = str(row.get("subject") or "")
                if kid and kid not in configured_ids and not row.get("revoked_at") and row.get("status") != "revoked":
                    self.revoke(kid)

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
                    revoked_at=row.get("revoked_at") or utc_stamp(),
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
                raw_meta = row.get("meta")
                meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
                pub = str(meta.get("public_key_b64") or "")
                issuer = str(meta.get("issuer_board") or "")
                if pub and issuer:
                    return FederationKey(
                        key_id=key_id,
                        issuer_board=issuer,
                        role=str(row.get("role") or DEFAULT_ROLE),
                        public_key_b64=pub,
                        revoked=bool(row.get("revoked_at")) or row.get("status") == "revoked",
                        expires_at=float(meta["expires_at"]) if meta.get("expires_at") is not None else None,
                    )
        return None
