"""Pluggable transport carriers behind one RemoteTransport interface.

Two carriers are supported out of the box:
1. CogitGatewayTransport (carrier: "cogit_gateway" — primary VPS federation carrier):
   adapter for the cogit.core Go Messaging Gateway (packages/agent-messaging A2A 1.0 API),
   wrapping end-to-end Ed25519-signed Board envelopes (binding gateway operation, recipient,
   and idempotency key) and verifying matching, peer-signed receipts so the gateway cannot
   forge or swap commands/acks.
2. DirectHttpsTransport (carrier: "direct" — backward-compatible local dev / direct Tailscale):
   Ed25519-signed direct HTTPS requests to /remote/v1/* (plaintext http:// is allowed only for
   loopback unless explicitly opted in).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import http.client
import ipaddress
import json
import sqlite3
import ssl
from contextlib import closing
from collections.abc import Callable
import time
from typing import Any, Protocol
from urllib.parse import quote, urlsplit
import uuid

from . import federation_hpke as hpke
from .db import canonical
from .federation_crypto import HEADER, sign_envelope, sign_request, verify_receipt

MAX_RESPONSE_BYTES = 16 * 1024 * 1024
PRIMARY_VPS_CARRIER = "cogit_gateway"
DIRECT_CARRIER = "direct"


class MasterLease:
    """One trusted SQLite authority per fleet. Never cache a successful read."""

    def __init__(self, path: str, clock: Callable[[], float] = time.time) -> None:
        self.path = path
        self.clock = clock

    def current(self, candidate: str = "") -> tuple[str, int]:
        with closing(sqlite3.connect(self.path, timeout=0, isolation_level=None)) as db:
            if candidate:
                db.execute("BEGIN IMMEDIATE")
                db.execute("CREATE TABLE IF NOT EXISTS leader (slot INTEGER PRIMARY KEY, owner TEXT, "
                           "epoch INTEGER, expires REAL)")
            row = db.execute("SELECT owner, epoch, expires FROM leader WHERE slot=1").fetchone()
            now = self.clock()
            owner, epoch, expires = row or ("", 0, 0)
            if expires <= now:
                owner = ""
            if candidate and owner in ("", candidate):
                if not owner:
                    epoch += 1
                owner = candidate
                db.execute("INSERT OR REPLACE INTO leader VALUES (1, ?, ?, ?)", (owner, epoch, now + 6))
            if candidate:
                db.commit()
            return owner, epoch


class TransportError(OSError):
    """Raised on failed remote read operations (change feed, thread history, quota)."""

    def __init__(self, message: str, *, http_status: int = 0, retryable: bool = True) -> None:
        super().__init__(message)
        self.http_status = int(http_status)
        self.retryable = bool(retryable)


@dataclass(frozen=True)
class PeerTarget:
    """Addressing, carrier selection, and credentials for one remote peer board."""
    board_id: str
    carrier: str = "direct"
    url: str = ""
    key_id: str = ""
    private_key_b64: str = ""
    peer_public_key_b64: str = ""
    require_signed_receipts: bool = False
    allow_insecure_http: bool = False
    gateway_url: str = ""
    gateway_token: str = ""
    tenant_id: str = "default"
    caller_id: str = "master"
    recipient_id: str = ""
    timeout_s: float = 10.0
    ca_file: str = ""
    client_cert_file: str = ""
    client_key_file: str = ""
    max_inflight_threads: int = 8
    quota_budget_usd: float = 0.0
    master_urls: tuple[tuple[str, str], ...] = ()
    lease: MasterLease | None = None
    candidate: str = ""
    epoch: int = 0
    hpke_public_key: str = ""

    @property
    def effective_recipient_id(self) -> str:
        return self.recipient_id or f"board:{self.board_id}"

    @property
    def verifies_receipts(self) -> bool:
        return bool(self.require_signed_receipts or self.peer_public_key_b64)


@dataclass(frozen=True)
class TransportResult:
    """Normalized outcome of delivering one outbox command to a remote board."""
    status: str  # "acked" | "conflict" | "expired" | "rejected" | "retry"
    http_status: int
    receipt: dict[str, Any]
    error: str = ""
    replayed: bool = False


@dataclass(frozen=True)
class ChangesPage:
    """One paginated slice of coalesced change roll-ups returned from a peer board."""
    board_id: str
    changes: list[dict[str, Any]]
    latest_seq: int
    has_more: bool = False


class RemoteTransport(Protocol):
    """Carrier-agnostic interface used by Master's OutboxWorker and FleetMirror."""

    def deliver(self, target: PeerTarget, outbox_item: dict[str, Any]) -> TransportResult: ...
    def pull_changes(self, target: PeerTarget, after_seq: int, limit: int = 200) -> ChangesPage: ...
    def fetch_thread_messages(
        self, target: PeerTarget, thread_id: str, limit: int = 100, before: int | None = None,
    ) -> dict[str, Any]: ...
    def fetch_quota_digest(self, target: PeerTarget) -> dict[str, Any] | None: ...


def _is_loopback_host(hostname: str) -> bool:
    host = hostname.strip().lower().rstrip(".")
    if host == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped.is_loopback
    return ip.is_loopback


def _build_ssl_context(target: PeerTarget) -> ssl.SSLContext:
    ctx = ssl.create_default_context(cafile=target.ca_file or None)
    if target.client_cert_file:
        ctx.load_cert_chain(certfile=target.client_cert_file, keyfile=target.client_key_file or None)
    return ctx


def _http_json(
    base_url: str,
    method: str,
    path: str,
    body: bytes,
    headers: dict[str, str],
    target: PeerTarget,
) -> tuple[int, dict[str, Any]]:
    """Send one HTTP/HTTPS request with bounded timeout, TLS enforcement on remote hosts, and bounded response size."""
    parsed = urlsplit(base_url)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https") or not parsed.hostname:
        raise TransportError(f"invalid remote URL: {base_url!r}", retryable=False)
    host = parsed.hostname
    if scheme == "http" and not _is_loopback_host(host) and not target.allow_insecure_http:
        raise TransportError(
            f"https is required for non-loopback federation URL: {base_url!r}",
            retryable=False,
        )
    port = parsed.port or (443 if scheme == "https" else 80)
    prefix = parsed.path.rstrip("/")
    full_path = f"{prefix}{path}" if prefix else path
    timeout = max(0.2, float(target.timeout_s))
    conn: http.client.HTTPConnection
    if scheme == "https":
        conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=_build_ssl_context(target))
    else:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        req_headers = {
            "Accept": "application/json",
            "Connection": "close",
            **headers,
        }
        if body:
            req_headers.setdefault("Content-Type", "application/json")
            req_headers["Content-Length"] = str(len(body))
        conn.request(method.upper(), full_path, body=body if body else None, headers=req_headers)
        resp = conn.getresponse()
        raw = resp.read(MAX_RESPONSE_BYTES + 1)
        if len(raw) > MAX_RESPONSE_BYTES:
            raise TransportError("remote response exceeded maximum size", http_status=resp.status, retryable=False)
        data: dict[str, Any]
        if not raw:
            data = {}
        else:
            try:
                loaded = json.loads(raw.decode("utf-8"))
                data = loaded if isinstance(loaded, dict) else {"data": loaded}
            except (UnicodeDecodeError, ValueError):
                data = {"error": raw.decode("utf-8", errors="replace")[:500]}
        return int(resp.status), data
    except (OSError, http.client.HTTPException, TimeoutError) as exc:
        raise TransportError(f"{type(exc).__name__}: {exc}", retryable=True) from exc
    finally:
        conn.close()


def _check_history_page(page: dict[str, Any], before: int | None) -> None:
    """The signed page must answer the cursor that was asked for, so a replayed page cannot pass."""
    if page.get("before") != before:
        raise TransportError("thread history page cursor mismatch", retryable=False)
    nxt = page.get("next_before")
    if nxt is not None and (isinstance(nxt, bool) or not isinstance(nxt, int) or (before is not None and nxt >= before)):
        raise TransportError("thread history next_before invalid", retryable=False)


def _verify_peer_response_signature(target: PeerTarget, payload: dict[str, Any]) -> tuple[bool, str]:
    if not target.verifies_receipts:
        return True, ""
    if not target.peer_public_key_b64:
        return False, "peer_public_key_b64 required for signed receipt verification"
    sig = payload.get("receipt_signature")
    if not isinstance(sig, str) or not sig:
        return False, "missing peer receipt signature"
    return verify_receipt(payload, sig, target.peer_public_key_b64, target.board_id)


def _validate_command_receipt(
    target: PeerTarget,
    cmd: dict[str, Any],
    receipt: dict[str, Any],
) -> tuple[bool, str]:
    if not receipt.get("ok"):
        return False, "receipt missing ok=true"
    if str(receipt.get("board_id") or "") != target.board_id:
        return False, f"receipt board_id mismatch: got {receipt.get('board_id')!r}, expected {target.board_id!r}"
    if str(receipt.get("request_id") or "") != cmd["request_id"]:
        return False, f"receipt request_id mismatch: got {receipt.get('request_id')!r}, expected {cmd['request_id']!r}"
    if str(receipt.get("thread_id") or "") != cmd["thread_id"]:
        return False, f"receipt thread_id mismatch: got {receipt.get('thread_id')!r}, expected {cmd['thread_id']!r}"
    if str(receipt.get("op") or "") != cmd["op"]:
        return False, f"receipt op mismatch: got {receipt.get('op')!r}, expected {cmd['op']!r}"
    return _verify_peer_response_signature(target, receipt)


def _classify_command_response(
    target: PeerTarget,
    cmd: dict[str, Any],
    status: int,
    data: dict[str, Any],
) -> TransportResult:
    if status in (200, 201):
        valid, reason = _validate_command_receipt(target, cmd, data)
        if not valid:
            return TransportResult(
                status="rejected",
                http_status=status,
                receipt={"error": "unauthenticated_or_mismatched_receipt", "detail": reason, "raw": data},
                error=reason,
            )
        return TransportResult(
            status="acked",
            http_status=status,
            receipt=data,
            replayed=bool(data.get("replayed")),
        )
    err = str(data.get("error") or f"http_{status}")
    if status == 409:
        return TransportResult(status="conflict", http_status=409, receipt=data, error=err)
    if status == 410 or err == "expired":
        return TransportResult(status="expired", http_status=status or 410, receipt=data, error=err)
    if status in (400, 401, 403, 404, 422):
        return TransportResult(status="rejected", http_status=status, receipt=data, error=err)
    return TransportResult(status="retry", http_status=status, receipt=data, error=err)


def _outbox_command_body(outbox_item: dict[str, Any]) -> dict[str, Any]:
    raw_env = outbox_item.get("envelope")
    env: dict[str, Any] = raw_env if isinstance(raw_env, dict) else {}
    raw_payload = env.get("payload")
    payload: dict[str, Any] = raw_payload if isinstance(raw_payload, dict) else {}
    return {
        "delivery_id": str(outbox_item.get("delivery_id") or ""),
        "request_id": str(outbox_item.get("request_id") or env.get("request_id") or ""),
        "thread_id": str(outbox_item.get("thread_id") or env.get("thread_id") or ""),
        "op": str(env.get("op") or ""),
        "expected_rev": outbox_item.get("expected_rev"),
        "expires_at": outbox_item.get("expires_at"),
        "payload": payload,
    }


class DirectHttpsTransport:
    """Direct Ed25519-signed HTTPS carrier talking to a peer board's /remote/v1/* listener."""

    def _signed_request(
        self,
        target: PeerTarget,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        url = target.url
        # Both candidates poll mirrors. Only writes need leadership, while routed reads still resolve the owner.
        needs_leader = bool(target.candidate) and method != "GET"
        if target.lease and (target.master_urls or needs_leader):
            try:
                owner, epoch = target.lease.current()
            except sqlite3.Error as exc:
                raise TransportError("lease unavailable") from exc
            if target.master_urls:
                url = dict(target.master_urls).get(owner, "")
                if not url:
                    raise TransportError("no configured leader")

            if needs_leader:
                if (owner, epoch) != (target.candidate, target.epoch):
                    raise TransportError("leadership lost")
                if payload is not None:
                    payload = dict(payload, leader_epoch=epoch)
        if not url:
            raise TransportError(f"peer {target.board_id} has no direct url configured", retryable=False)
        try:
            reply = hpke.reply_key(target.private_key_b64)
            if method == "GET":
                path += ("&" if "?" in path else "?") + "reply=" + hpke.public_pin(reply)
                body = b""
            else:
                if payload is None:
                    raise ValueError("missing command")
                body = canonical(hpke.request(target.hpke_public_key, target.private_key_b64,
                                              target.board_id, payload)).encode()
        except ValueError as exc:
            raise TransportError("invalid federation HPKE configuration", retryable=False) from exc
        sig = sign_request(
            target.private_key_b64,
            target.key_id,
            target.board_id,
            method,
            path,
            body,
        )
        status, data = _http_json(url, method, path, body, {HEADER: sig}, target)
        if 200 <= status < 300 or "board_hpke_v1" in data:
            try:
                data = hpke.unseal(reply, data, "direct:" + sig)
            except ValueError as exc:
                raise TransportError("invalid encrypted reply", retryable=False) from exc
        return status, data

    def deliver(self, target: PeerTarget, outbox_item: dict[str, Any]) -> TransportResult:
        cmd = _outbox_command_body(outbox_item)
        try:
            status, data = self._signed_request(target, "POST", "/remote/v1/commands", cmd)
        except TransportError as exc:
            return TransportResult(
                status="retry" if exc.retryable else "rejected",
                http_status=exc.http_status,
                receipt={"error": str(exc)},
                error=str(exc),
            )
        return _classify_command_response(target, cmd, status, data)

    def pull_changes(self, target: PeerTarget, after_seq: int, limit: int = 200) -> ChangesPage:
        lim = max(1, int(limit))
        path = f"/remote/v1/changes?after={int(after_seq)}&limit={lim}"
        status, data = self._signed_request(target, "GET", path)
        if status != 200:
            raise TransportError(
                str(data.get("error") or f"changes pull failed ({status})"),
                http_status=status,
                retryable=status >= 500 or status in (408, 429),
            )
        if str(data.get("board_id") or "") != target.board_id:
            raise TransportError("changes response board_id mismatch", http_status=status, retryable=False)
        ok_sig, sig_err = _verify_peer_response_signature(target, data)
        if not ok_sig:
            raise TransportError(f"changes response receipt invalid: {sig_err}", http_status=status, retryable=False)
        raw_changes = data.get("changes")
        changes = [c for c in raw_changes if isinstance(c, dict)] if isinstance(raw_changes, list) else []
        latest = int(data.get("latest_seq") or after_seq)
        has_more = bool(data.get("has_more")) if "has_more" in data else (len(changes) >= lim)
        return ChangesPage(board_id=target.board_id, changes=changes, latest_seq=latest, has_more=has_more)

    def fetch_thread_messages(
        self, target: PeerTarget, thread_id: str, limit: int = 100, before: int | None = None,
    ) -> dict[str, Any]:
        encoded_tid = quote(str(thread_id), safe="")
        path = f"/remote/v1/threads/{encoded_tid}/messages?limit={max(1, int(limit))}"
        if before is not None:
            path += f"&before={int(before)}"
        status, data = self._signed_request(target, "GET", path)
        if status != 200:
            raise TransportError(
                str(data.get("error") or f"thread history fetch failed ({status})"),
                http_status=status,
                retryable=status >= 500 or status in (408, 429),
            )
        if str(data.get("board_id") or "") != target.board_id or str(data.get("thread_id") or "") != str(thread_id):
            raise TransportError("thread history response identity mismatch", http_status=status, retryable=False)
        ok_sig, sig_err = _verify_peer_response_signature(target, data)
        if not ok_sig:
            raise TransportError(f"thread history receipt invalid: {sig_err}", http_status=status, retryable=False)
        _check_history_page(data, before)
        return data

    def fetch_quota_digest(self, target: PeerTarget) -> dict[str, Any] | None:
        status, data = self._signed_request(target, "GET", "/remote/v1/quota")
        if status == 404:
            return None
        if status != 200:
            raise TransportError(
                str(data.get("error") or f"quota digest fetch failed ({status})"),
                http_status=status,
                retryable=status >= 500 or status in (408, 429),
            )
        if str(data.get("board_id") or "") != target.board_id:
            raise TransportError("quota response board_id mismatch", http_status=status, retryable=False)
        ok_sig, sig_err = _verify_peer_response_signature(target, data)
        if not ok_sig:
            raise TransportError(f"quota response receipt invalid: {sig_err}", http_status=status, retryable=False)
        digest = data.get("digest")
        return digest if isinstance(digest, dict) else data


    def fetch_metrics(self, target: PeerTarget, lo: float, hi: float) -> dict[str, Any]:
        """The peer's metric counts of [lo, hi) (/remote/v1/metrics), for the master's federated aggregation."""
        status, data = self._signed_request(target, "GET", f"/remote/v1/metrics?from={int(lo)}&to={int(hi)}")
        if status != 200:
            raise TransportError(
                str(data.get("error") or f"metrics fetch failed ({status})"),
                http_status=status,
                retryable=status >= 500 or status in (408, 429),
            )
        if str(data.get("board_id") or "") != target.board_id:
            raise TransportError("metrics response board_id mismatch", http_status=status, retryable=False)
        ok_sig, sig_err = _verify_peer_response_signature(target, data)
        if not ok_sig:
            raise TransportError(f"metrics response receipt invalid: {sig_err}", http_status=status, retryable=False)
        return data


class CogitGatewayTransport:
    """Adapter for the cogit.core Go Messaging Gateway (packages/agent-messaging).

    Wraps every Board request in an end-to-end Ed25519-signed packet binding the gateway
    operation, recipient_id, and idempotency_key, and verifies matching peer-signed receipts so
    the gateway cannot forge, swap, or spoof commands or acknowledgements.
    """

    def __init__(self, *, async_poll_attempts: int = 3, async_poll_interval_s: float = 0.05) -> None:
        self._poll_attempts = max(0, int(async_poll_attempts))
        self._poll_interval_s = max(0.0, float(async_poll_interval_s))

    def _gateway_headers(self, target: PeerTarget) -> dict[str, str]:
        headers = {"A2A-Extensions": "urn:cogit:agent-messaging:durable-submission:v1"}
        if target.gateway_token:
            headers["Authorization"] = f"Bearer {target.gateway_token}"
        return headers

    def _send_gateway_message(
        self,
        target: PeerTarget,
        *,
        operation: str,
        idempotency_key: str,
        inner_envelope: dict[str, Any],
        expires_at: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        if not target.gateway_url:
            raise TransportError(f"peer {target.board_id} has no gateway_url configured", retryable=False)
        if not target.peer_public_key_b64:
            raise TransportError("gateway requires peer_public_key_b64", retryable=False)
        recipient = target.effective_recipient_id
        try:
            encrypted = hpke.request(target.hpke_public_key, target.private_key_b64, target.board_id, inner_envelope)
        except ValueError as exc:
            raise TransportError("invalid federation HPKE configuration", retryable=False) from exc
        signed_packet = sign_envelope(
            target.private_key_b64,
            target.key_id,
            target.board_id,
            encrypted,
            operation=operation,
            recipient_id=recipient,
            idempotency_key=idempotency_key,
        )
        # The gateway bounds submission lifetime independently of the signed
        # Board command TTL. Preserve exact JSON numbers across Go's float64 codec.
        deadline = datetime.now(UTC) + timedelta(seconds=60)
        if expires_at:
            deadline = min(deadline, datetime.fromisoformat(expires_at))
        part = {
            "operation": operation,
            "input": {"packet": canonical(signed_packet)},
            "expiresAt": deadline.isoformat(),
        }
        request = {
            "message": {"messageId": idempotency_key, "role": "ROLE_USER", "parts": [{"data": part}]},
            "configuration": {"returnImmediately": True},
        }
        route = "/agents/" + quote(recipient, safe=":")
        headers = self._gateway_headers(target)
        status, data = _http_json(
            target.gateway_url, "POST", route + "/message:send", canonical(request).encode(), headers, target,
        )
        if status != 200:
            if 200 <= status < 300:
                raise TransportError("expected encrypted gateway task", retryable=False)
            return status, data
        task = data.get("task")
        for attempt in range(self._poll_attempts + 1):
            if not isinstance(task, dict) or task.get("id") != idempotency_key:
                raise TransportError("gateway task identity mismatch", retryable=False)
            try:
                state = task["status"]["state"]
                if state == "TASK_STATE_COMPLETED":
                    result = json.loads(task["artifacts"][0]["parts"][0]["data"]["boardResult"])
                    if isinstance(result, dict):
                        context = canonical(["gateway", recipient, operation, idempotency_key])
                        return 200, hpke.unseal(hpke.reply_key(target.private_key_b64), result, context)
                    raise ValueError
            except (KeyError, IndexError, TypeError, ValueError) as exc:
                raise TransportError("invalid gateway task result", retryable=False) from exc
            if state not in ("TASK_STATE_SUBMITTED", "TASK_STATE_WORKING"):
                return 503, {"error": f"gateway task state: {state}"}
            if attempt == self._poll_attempts:
                # Still delivering when polling gives up: retry, the idempotency key dedupes.
                return 503, {"error": f"gateway_delivery_pending: {state}", "message_id": idempotency_key}
            time.sleep(self._poll_interval_s)
            status, task = _http_json(
                target.gateway_url, "GET", route + "/tasks/" + quote(idempotency_key, safe=":"), b"", headers, target,
            )
            if status != 200:
                if 200 <= status < 300:
                    raise TransportError("expected encrypted gateway task", retryable=False)
                return status, task
        raise TransportError("gateway delivery pending")

    def deliver(self, target: PeerTarget, outbox_item: dict[str, Any]) -> TransportResult:
        cmd = _outbox_command_body(outbox_item)
        op = cmd["op"] or "command"
        try:
            status, data = self._send_gateway_message(
                target,
                operation=f"board.command.{op}",
                idempotency_key=cmd["request_id"] or cmd["delivery_id"],
                inner_envelope=cmd,
                expires_at=cmd.get("expires_at"),
            )
        except TransportError as exc:
            return TransportResult(
                status="retry" if exc.retryable else "rejected",
                http_status=exc.http_status,
                receipt={"error": str(exc)},
                error=str(exc),
            )
        if status in (200, 201):
            gw_status = str(data.get("status") or "delivered").lower()
            inner_http = int(data.get("recipient_http_status") or 200)
            raw_receipt = data.get("receipt")
            receipt: dict[str, Any] = raw_receipt if isinstance(raw_receipt, dict) else data
            if gw_status == "expired":
                return TransportResult(status="expired", http_status=410, receipt=receipt, error=str(receipt.get("error") or "expired"))
            if gw_status == "conflict" or inner_http == 409:
                return TransportResult(status="conflict", http_status=409, receipt=receipt, error=str(receipt.get("error") or "conflict"))
            if gw_status in ("rejected", "denied") or inner_http in (400, 401, 403, 404, 422):
                return TransportResult(status="rejected", http_status=inner_http or 403, receipt=receipt, error=str(receipt.get("error") or "rejected"))
            if gw_status in ("retry", "failed", "queued", "pending") or inner_http >= 500:
                return TransportResult(status="retry", http_status=inner_http or 503, receipt=receipt, error=str(receipt.get("error") or "gateway_retry"))
            valid, reason = _validate_command_receipt(target, cmd, receipt)
            if not valid:
                return TransportResult(
                    status="rejected",
                    http_status=inner_http,
                    receipt={"error": "unauthenticated_or_mismatched_receipt", "detail": reason, "raw": receipt},
                    error=reason,
                )
            return TransportResult(
                status="acked",
                http_status=inner_http,
                receipt=receipt,
                replayed=bool(receipt.get("replayed") or data.get("replayed")),
            )
        return _classify_command_response(target, cmd, status, data)

    def pull_changes(self, target: PeerTarget, after_seq: int, limit: int = 200) -> ChangesPage:
        lim = max(1, int(limit))
        status, data = self._send_gateway_message(
            target,
            operation="board.changes.pull",
            idempotency_key=f"changes-{target.board_id}-{after_seq}-{uuid.uuid4().hex[:8]}",
            inner_envelope={"op": "changes.pull", "after": int(after_seq), "limit": lim},
        )
        if status != 200:
            raise TransportError(
                str(data.get("error") or f"gateway changes pull failed ({status})"),
                http_status=status,
                retryable=status >= 500 or status in (408, 429),
            )
        raw_receipt = data.get("receipt")
        receipt: dict[str, Any] = raw_receipt if isinstance(raw_receipt, dict) else data
        inner_http = int(data.get("recipient_http_status") or 200)
        if inner_http != 200:
            raise TransportError(
                str(receipt.get("error") or f"gateway peer changes failed ({inner_http})"),
                http_status=inner_http,
                retryable=inner_http >= 500 or inner_http in (408, 429),
            )
        if str(receipt.get("board_id") or "") != target.board_id:
            raise TransportError("gateway changes receipt board_id mismatch", http_status=inner_http, retryable=False)
        ok_sig, sig_err = _verify_peer_response_signature(target, receipt)
        if not ok_sig:
            raise TransportError(f"gateway changes receipt invalid: {sig_err}", http_status=inner_http, retryable=False)
        raw_changes = receipt.get("changes")
        changes = [c for c in raw_changes if isinstance(c, dict)] if isinstance(raw_changes, list) else []
        latest = int(receipt.get("latest_seq") or after_seq)
        has_more = bool(receipt.get("has_more")) if "has_more" in receipt else (len(changes) >= lim)
        return ChangesPage(board_id=target.board_id, changes=changes, latest_seq=latest, has_more=has_more)

    def fetch_thread_messages(
        self, target: PeerTarget, thread_id: str, limit: int = 100, before: int | None = None,
    ) -> dict[str, Any]:
        inner: dict[str, Any] = {"op": "thread.messages", "thread_id": str(thread_id), "limit": max(1, int(limit))}
        if before is not None:
            inner["before"] = int(before)
        status, data = self._send_gateway_message(
            target,
            operation="board.thread.messages",
            idempotency_key=f"history-{target.board_id}-{thread_id}-{uuid.uuid4().hex[:8]}",
            inner_envelope=inner,
        )
        if status != 200:
            raise TransportError(
                str(data.get("error") or f"gateway thread history failed ({status})"),
                http_status=status,
                retryable=status >= 500 or status in (408, 429),
            )
        raw_receipt = data.get("receipt")
        receipt: dict[str, Any] = raw_receipt if isinstance(raw_receipt, dict) else data
        inner_http = int(data.get("recipient_http_status") or 200)
        if inner_http != 200:
            raise TransportError(
                str(receipt.get("error") or f"gateway peer thread history failed ({inner_http})"),
                http_status=inner_http,
                retryable=inner_http >= 500 or inner_http in (408, 429),
            )
        if str(receipt.get("board_id") or "") != target.board_id or str(receipt.get("thread_id") or "") != str(thread_id):
            raise TransportError("gateway thread history identity mismatch", http_status=inner_http, retryable=False)
        ok_sig, sig_err = _verify_peer_response_signature(target, receipt)
        if not ok_sig:
            raise TransportError(f"gateway thread history receipt invalid: {sig_err}", http_status=inner_http, retryable=False)
        _check_history_page(receipt, before)
        return receipt

    def fetch_quota_digest(self, target: PeerTarget) -> dict[str, Any] | None:
        status, data = self._send_gateway_message(
            target,
            operation="board.quota.digest",
            idempotency_key=f"quota-{target.board_id}-{uuid.uuid4().hex[:8]}",
            inner_envelope={"op": "quota.digest"},
        )
        if status == 404:
            return None
        if status != 200:
            raise TransportError(
                str(data.get("error") or f"gateway quota digest failed ({status})"),
                http_status=status,
                retryable=status >= 500 or status in (408, 429),
            )
        raw_receipt = data.get("receipt")
        receipt: dict[str, Any] = raw_receipt if isinstance(raw_receipt, dict) else data
        inner_http = int(data.get("recipient_http_status") or 200)
        if inner_http == 404:
            return None
        if inner_http != 200:
            raise TransportError(
                str(receipt.get("error") or f"gateway peer quota failed ({inner_http})"),
                http_status=inner_http,
                retryable=inner_http >= 500 or inner_http in (408, 429),
            )
        if str(receipt.get("board_id") or "") != target.board_id:
            raise TransportError("gateway quota receipt board_id mismatch", http_status=inner_http, retryable=False)
        ok_sig, sig_err = _verify_peer_response_signature(target, receipt)
        if not ok_sig:
            raise TransportError(f"gateway quota receipt invalid: {sig_err}", http_status=inner_http, retryable=False)
        digest = receipt.get("digest")
        return digest if isinstance(digest, dict) else receipt

    def invoke_operation(
        self,
        target: PeerTarget,
        *,
        operation: str,
        inner_envelope: dict[str, Any],
        idempotency_key: str | None = None,
        expires_at: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """Invoke any signed Board gateway operation (including interactive/mobile operations) and verify the peer receipt."""
        key = idempotency_key or f"{operation}-{target.board_id}-{uuid.uuid4().hex[:10]}"
        status, data = self._send_gateway_message(
            target,
            operation=operation,
            idempotency_key=key,
            inner_envelope=inner_envelope,
            expires_at=expires_at,
        )
        if status != 200:
            return status, data
        raw_receipt = data.get("receipt")
        receipt: dict[str, Any] = raw_receipt if isinstance(raw_receipt, dict) else data
        inner_http = int(data.get("recipient_http_status") or 200)
        if inner_http == 200:
            if str(receipt.get("board_id") or "") != target.board_id:
                raise TransportError(f"gateway {operation} receipt board_id mismatch", http_status=inner_http, retryable=False)
            ok_sig, sig_err = _verify_peer_response_signature(target, receipt)
            if not ok_sig:
                raise TransportError(f"gateway {operation} receipt invalid: {sig_err}", http_status=inner_http, retryable=False)
        return inner_http, receipt


class CompositeTransport:
    """Routes each peer operation to its configured carrier ('direct' or 'cogit_gateway')."""

    def __init__(self, carriers: dict[str, RemoteTransport] | None = None) -> None:
        self._carriers: dict[str, RemoteTransport] = {
            "direct": DirectHttpsTransport(),
            "cogit_gateway": CogitGatewayTransport(),
        }
        if carriers:
            self._carriers.update(carriers)

    def _carrier_for(self, target: PeerTarget) -> RemoteTransport:
        carrier = self._carriers.get(target.carrier)
        if carrier is None:
            raise TransportError(f"unknown federation carrier: {target.carrier!r}", retryable=False)
        return carrier

    def deliver(self, target: PeerTarget, outbox_item: dict[str, Any]) -> TransportResult:
        return self._carrier_for(target).deliver(target, outbox_item)

    def pull_changes(self, target: PeerTarget, after_seq: int, limit: int = 200) -> ChangesPage:
        return self._carrier_for(target).pull_changes(target, after_seq, limit=limit)

    def fetch_thread_messages(
        self, target: PeerTarget, thread_id: str, limit: int = 100, before: int | None = None,
    ) -> dict[str, Any]:
        return self._carrier_for(target).fetch_thread_messages(target, thread_id, limit=limit, before=before)

    def fetch_quota_digest(self, target: PeerTarget) -> dict[str, Any] | None:
        return self._carrier_for(target).fetch_quota_digest(target)

    def fetch_metrics(self, target: PeerTarget, lo: float, hi: float) -> dict[str, Any]:
        fetch = getattr(self._carrier_for(target), "fetch_metrics", None)
        if fetch is None:
            raise TransportError(f"carrier {target.carrier} can't read metrics", retryable=False)
        result: dict[str, Any] = fetch(target, lo, hi)
        return result
