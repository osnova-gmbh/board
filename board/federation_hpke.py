"""Board v1 hybrid HPKE. Keep the existing Ed25519 signatures over the sealed requests."""
from __future__ import annotations

import json
import secrets
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, hpke
from cryptography.hazmat.primitives.asymmetric import mlkem, x25519
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from .db import canonical
from .federation_crypto import b64u_decode, b64u_encode

_SUITE = hpke.Suite(hpke.KEM.MLKEM768_X25519, hpke.KDF.HKDF_SHA256, hpke.AEAD.AES_256_GCM)


def generate_keys() -> tuple[str, str]:
    """Return private material for the runtime store and its public pin for the sender."""
    private = b64u_encode(secrets.token_bytes(96))
    return private, public_pin(private)


def _keys(private: str) -> tuple[mlkem.MLKEM768PrivateKey, x25519.X25519PrivateKey]:
    raw = b64u_decode(private)
    if len(raw) != 96:
        raise ValueError("invalid federation HPKE private key")
    return mlkem.MLKEM768PrivateKey.from_seed_bytes(raw[:64]), x25519.X25519PrivateKey.from_private_bytes(raw[64:])


def public_pin(private: str) -> str:
    pq, dh = _keys(private)
    return b64u_encode(pq.public_key().public_bytes_raw() + dh.public_key().public_bytes_raw())


def reply_key(signing_seed: str) -> str:
    # Stable across restarts so retried submissions can read the original encrypted gateway receipt.
    seed = b64u_decode(signing_seed)
    if len(seed) != 32:
        raise ValueError("missing signing key")
    return b64u_encode(HKDF(algorithm=hashes.SHA256(), length=96, salt=None,
                           info=b"board/hpke/v1/reply-key").derive(seed))


def _public(pin: str) -> hpke.MLKEM768X25519PublicKey:
    raw = b64u_decode(pin)
    return hpke.MLKEM768X25519PublicKey(mlkem.MLKEM768PublicKey.from_public_bytes(raw[:1184]),
                                        x25519.X25519PublicKey.from_public_bytes(raw[1184:]))


def seal(pin: str, data: dict[str, Any], context: str) -> dict[str, str]:
    encrypted = _SUITE.encrypt(canonical(data).encode(), _public(pin), context.encode())
    return {"board_hpke_v1": b64u_encode(encrypted)}


def unseal(private: str, packet: dict[str, Any], context: str) -> dict[str, Any]:
    value = packet.get("board_hpke_v1")
    if len(packet) != 1 or not isinstance(value, str):
        raise ValueError("encrypted federation packet required")
    try:
        key = hpke.MLKEM768X25519PrivateKey(*_keys(private))
        data = json.loads(_SUITE.decrypt(b64u_decode(value), key, context.encode()))
    except (ValueError, InvalidTag) as exc:
        raise ValueError("invalid federation packet") from exc
    if not isinstance(data, dict):
        raise ValueError("invalid federation data")
    return data


def request(pin: str, signing_seed: str, board: str, body: dict[str, Any]) -> dict[str, str]:
    return seal(pin, {"body": body, "reply": public_pin(reply_key(signing_seed))}, "request:" + board)


def receive(private: str, board: str, packet: dict[str, Any]) -> tuple[dict[str, Any], str]:
    data = unseal(private, packet, "request:" + board)
    body, reply = data.get("body"), data.get("reply")
    if not isinstance(body, dict) or not isinstance(reply, str):
        raise ValueError("invalid federation request")
    _public(reply)
    return body, reply
