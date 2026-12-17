"""Pluggable transport carriers behind one RemoteTransport interface.

Two carriers are supported out of the box:
1. DirectHttpsTransport: Ed25519-signed direct HTTPS/HTTP calls to /remote/v1/*
   (e.g., over Tailscale or WireGuard).
2. CogitGatewayTransport: adapter for the cogit.core Go Messaging Gateway
   (packages/agent-messaging HTTP envelope API), wrapping end-to-end Ed25519-signed
   Board envelopes so boards and Cogit SDK resident agents reuse one gateway.
"""
from __future__ import annotations

from dataclasses import dataclass
import http.client
import json
import ssl
import time
from typing import Any, Protocol
from urllib.parse import quote, urlsplit
import uuid

from .db import canonical
from .federation_crypto import HEADER, sign_envelope, sign_request

MAX_RESPONSE_BYTES = 16 * 1024 * 1024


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

    @property
    def effective_recipient_id(self) -> str:
        return self.recipient_id or f"board:{self.board_id}"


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
    """One page of coalesced change roll-ups returned from a peer board."""
    board_id: str
    changes: list[dict[str, Any]]
    latest_seq: int


class RemoteTransport(Protocol):
    """Carrier-agnostic interface used by Master's OutboxWorker and FleetMirror."""

    def deliver(self, target: PeerTarget, outbox_item: dict[str, Any]) -> TransportResult: ...
    def pull_changes(self, target: PeerTarget, after_seq: int, limit: int = 200) -> ChangesPage: ...
    def fetch_thread_messages(self, target: PeerTarget, thread_id: str, limit: int = 100) -> dict[str, Any]: ...
    def fetch_quota_digest(self, target: PeerTarget) -> dict[str, Any] | None: ...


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
    """Send one HTTP/HTTPS request with bounded timeout and body size; returns (status, parsed_json)."""
    parsed = urlsplit(base_url)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https") or not parsed.hostname:
        raise TransportError(f"invalid remote URL: {base_url!r}", retryable=False)
    host = parsed.hostname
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


def _classify_command_response(status: int, data: dict[str, Any]) -> TransportResult:
    if status in (200, 201):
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
    """Direct Ed25519-signed HTTPS/HTTP carrier talking to a peer board's /remote/v1/* listener."""

    def _signed_request(
        self,
        target: PeerTarget,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        if not target.url:
            raise TransportError(f"peer {target.board_id} has no direct url configured", retryable=False)
        body = canonical(payload).encode("utf-8") if payload is not None else b""
        sig = sign_request(
            target.private_key_b64,
            target.key_id,
            target.board_id,
            method,
            path,
            body,
        )
        return _http_json(target.url, method, path, body, {HEADER: sig}, target)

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
        return _classify_command_response(status, data)

    def pull_changes(self, target: PeerTarget, after_seq: int, limit: int = 200) -> ChangesPage:
        path = f"/remote/v1/changes?after={int(after_seq)}&limit={max(1, int(limit))}"
        status, data = self._signed_request(target, "GET", path)
        if status != 200:
            raise TransportError(
                str(data.get("error") or f"changes pull failed ({status})"),
                http_status=status,
                retryable=status >= 500 or status in (408, 429),
            )
        raw_changes = data.get("changes")
        changes = [c for c in raw_changes if isinstance(c, dict)] if isinstance(raw_changes, list) else []
        latest = int(data.get("latest_seq") or after_seq)
        return ChangesPage(board_id=target.board_id, changes=changes, latest_seq=latest)

    def fetch_thread_messages(self, target: PeerTarget, thread_id: str, limit: int = 100) -> dict[str, Any]:
        encoded_tid = quote(str(thread_id), safe="")
        path = f"/remote/v1/threads/{encoded_tid}/messages?limit={max(1, int(limit))}"
        status, data = self._signed_request(target, "GET", path)
        if status != 200:
            raise TransportError(
                str(data.get("error") or f"thread history fetch failed ({status})"),
                http_status=status,
                retryable=status >= 500 or status in (408, 429),
            )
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
        digest = data.get("digest")
        return digest if isinstance(digest, dict) else data


class CogitGatewayTransport:
    """Adapter for the cogit.core Go Messaging Gateway (packages/agent-messaging).

    Wraps every Board request in an end-to-end Ed25519-signed packet inside the gateway's
    standard A2A/MCP message envelope (tenant_id, caller_id, recipient_id, operation,
    idempotency_key, expires_at, payload) so boards and Cogit SDK resident agents reuse one
    messaging gateway without granting the gateway signing authority over Board orders.
    """

    def __init__(self, *, async_poll_attempts: int = 3, async_poll_interval_s: float = 0.05) -> None:
        self._poll_attempts = max(0, int(async_poll_attempts))
        self._poll_interval_s = max(0.0, float(async_poll_interval_s))

    def _gateway_headers(self, target: PeerTarget) -> dict[str, str]:
        headers = {"X-Cogit-Tenant": target.tenant_id, "X-Cogit-Caller": target.caller_id}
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
        signed_packet = sign_envelope(
            target.private_key_b64,
            target.key_id,
            target.board_id,
            inner_envelope,
        )
        gw_envelope: dict[str, Any] = {
            "tenant_id": target.tenant_id,
            "caller_id": target.caller_id,
            "recipient_id": target.effective_recipient_id,
            "operation": operation,
            "idempotency_key": idempotency_key,
            "payload": signed_packet,
        }
        if expires_at:
            gw_envelope["expires_at"] = expires_at
        body = canonical(gw_envelope).encode("utf-8")
        status, data = _http_json(target.gateway_url, "POST", "/v1/messages", body, self._gateway_headers(target), target)

        # Support gateways that return 202 Accepted with a message_id for receipt polling.
        if status == 202 and isinstance(data.get("message_id"), str):
            msg_id = quote(data["message_id"], safe="")
            for _ in range(self._poll_attempts):
                if self._poll_interval_s:
                    time.sleep(self._poll_interval_s)
                p_status, p_data = _http_json(
                    target.gateway_url,
                    "GET",
                    f"/v1/messages/{msg_id}",
                    b"",
                    self._gateway_headers(target),
                    target,
                )
                if p_status == 200:
                    gw_state = str(p_data.get("status") or "").lower()
                    if gw_state in ("delivered", "acked", "completed", "failed", "expired", "rejected", "conflict"):
                        return p_status, p_data
            return 503, {"error": "gateway_delivery_pending", "message_id": data["message_id"]}
        return status, data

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
            return TransportResult(
                status="acked",
                http_status=inner_http,
                receipt=receipt,
                replayed=bool(receipt.get("replayed") or data.get("replayed")),
            )
        return _classify_command_response(status, data)

    def pull_changes(self, target: PeerTarget, after_seq: int, limit: int = 200) -> ChangesPage:
        status, data = self._send_gateway_message(
            target,
            operation="board.changes.pull",
            idempotency_key=f"changes-{target.board_id}-{after_seq}-{uuid.uuid4().hex[:8]}",
            inner_envelope={"op": "changes.pull", "after": int(after_seq), "limit": max(1, int(limit))},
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
        raw_changes = receipt.get("changes")
        changes = [c for c in raw_changes if isinstance(c, dict)] if isinstance(raw_changes, list) else []
        latest = int(receipt.get("latest_seq") or after_seq)
        return ChangesPage(board_id=target.board_id, changes=changes, latest_seq=latest)

    def fetch_thread_messages(self, target: PeerTarget, thread_id: str, limit: int = 100) -> dict[str, Any]:
        status, data = self._send_gateway_message(
            target,
            operation="board.thread.messages",
            idempotency_key=f"history-{target.board_id}-{thread_id}-{uuid.uuid4().hex[:8]}",
            inner_envelope={"op": "thread.messages", "thread_id": str(thread_id), "limit": max(1, int(limit))},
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
        digest = receipt.get("digest")
        return digest if isinstance(digest, dict) else receipt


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

    def fetch_thread_messages(self, target: PeerTarget, thread_id: str, limit: int = 100) -> dict[str, Any]:
        return self._carrier_for(target).fetch_thread_messages(target, thread_id, limit=limit)

    def fetch_quota_digest(self, target: PeerTarget) -> dict[str, Any] | None:
        return self._carrier_for(target).fetch_quota_digest(target)
