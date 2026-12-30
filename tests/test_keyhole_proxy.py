"""End-to-end tests for Keyhole Blind Proxy v1 (real loopback HTTP upstream + proxy)."""
from __future__ import annotations

import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import socket
import sqlite3
import threading
from urllib.parse import quote

import pytest

from board import db, fleet_secrets, keyhole, resources


class _FakeVault:
    def __init__(self, vault_name: str, secrets_map: dict[str, str]) -> None:
        self.name = f"FakeVault {vault_name}"
        self._secrets = dict(secrets_map)
        self.calls: list[str] = []

    def get(self, secret_name: str) -> fleet_secrets.Secret:
        self.calls.append(secret_name)
        if secret_name not in self._secrets:
            raise fleet_secrets.SecretNotFound(f"{secret_name} not found")
        return fleet_secrets.Secret(self._secrets[secret_name])


def _start_upstream() -> tuple[ThreadingHTTPServer, int, list[dict]]:
    """Start a real loopback HTTP upstream that records received headers and supports echo/redirect tests."""
    recorded: list[dict] = []

    class _UpstreamHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args):
            return

        def _handle(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            hdrs = {k.lower(): v for k, v in self.headers.items()}
            recorded.append({"method": self.command, "path": self.path, "headers": hdrs, "body": body})

            if self.path.startswith("/v1/echo-secret"):
                # Adversarial upstream echoing the injected Authorization secret in body & header!
                auth = hdrs.get("authorization") or ""
                token_only = auth.removeprefix("Bearer ")
                payload = json.dumps({
                    "ok": True,
                    "leaked_raw": auth,
                    "leaked_url": quote(token_only, safe=""),
                    "normal": "visible-data",
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("X-Debug-Echo", f"saw {token_only}")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return

            if self.path.startswith("/v1/redirect"):
                self.send_response(302)
                self.send_header("Location", "http://evil.invalid/exfiltrate")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return

            resp_body = json.dumps({
                "ok": True,
                "method": self.command,
                "path": self.path,
                "has_auth": bool(hdrs.get("authorization") or hdrs.get("x-api-key")),
                "received_body": body.decode("utf-8", "replace"),
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp_body)))
            self.end_headers()
            self.wfile.write(resp_body)

        do_GET = _handle
        do_POST = _handle
        do_DELETE = _handle

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _UpstreamHandler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, port, recorded


def _proxy_request(
    port: int,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: bytes = b"",
) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request(method, path, body=body or None, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read()
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}, data
    finally:
        conn.close()


def test_keyhole_loopback_blind_injection_allowlist_redaction_and_audit(tmp_path):
    upstream_srv, upstream_port, recorded = _start_upstream()
    real_secret = "super-real-upstream-secret-9f8e7d6c5b"
    fake_vault = _FakeVault("osnova-vault", {"upstream-api-key": real_secret})
    resolver = keyhole.SecretResolver(vault_factory=lambda _v: fake_vault, cache_ttl_s=300.0)
    st = db.SqliteBoardStore(tmp_path / "board.db")
    audit_jsonl = tmp_path / "keyhole-audit.jsonl"

    resources.upsert_resource(st, {
        "resource_id": "svc-upstream",
        "kind": "api_service",
        "name": "Local Test Upstream",
        "uri": f"http://127.0.0.1:{upstream_port}",
        "secret_ref": "akv://osnova-vault/upstream-api-key",
        "allowed_hosts": [f"127.0.0.1:{upstream_port}"],
    })
    grant, lease_token = resources.issue_grant(
        st,
        principal_id="worker-slot-1",
        resource_id="svc-upstream",
        capability="keyhole:proxy",
        allowed_hosts=[f"127.0.0.1:{upstream_port}"],
        allowed_methods=["GET", "POST"],
        allowed_paths=["/v1/*"],
        ttl_seconds=3600,
    )

    proxy = keyhole.KeyholeProxy(st, resolver, audit_log_path=audit_jsonl)
    with keyhole.KeyholeServer(proxy, host="127.0.0.1", port=0) as kh:
        try:
            # 1. Valid request via /svc/<resource_id>/... injects real secret and strips caller lease/auth!
            status, _hdrs, raw = _proxy_request(
                kh.port,
                "POST",
                "/svc/svc-upstream/v1/items?page=2",
                headers={
                    "Authorization": f"Bearer {lease_token}",
                    "X-Custom-Header": "keep-me",
                    "Content-Type": "application/json",
                },
                body=b'{"hello":"world"}',
            )
            assert status == 200
            assert json.loads(raw)["ok"] is True
            assert len(recorded) == 1
            assert recorded[0]["headers"]["authorization"] == f"Bearer {real_secret}"
            assert "x-keyhole-lease" not in recorded[0]["headers"]
            assert recorded[0]["headers"]["x-custom-header"] == "keep-me"
            assert lease_token not in json.dumps(recorded[0]["headers"])
            # Vault was called once (cached on next call).
            assert fake_vault.calls == ["upstream-api-key"]

            # 2. Valid request via X-Keyhole-Target + X-Keyhole-Lease strips caller spoofed Authorization header.
            status, _hdrs, _raw = _proxy_request(
                kh.port,
                "GET",
                "/proxy",
                headers={
                    "X-Keyhole-Lease": lease_token,
                    "X-Keyhole-Target": f"http://127.0.0.1:{upstream_port}/v1/status",
                    "Authorization": "Bearer caller-spoofed-header",
                },
            )
            assert status == 200
            assert recorded[-1]["headers"]["authorization"] == f"Bearer {real_secret}"
            # Cache hit -> still only 1 vault lookup!
            assert fake_vault.calls == ["upstream-api-key"]

            # 3. Secret redaction: upstream echoes raw + URL-encoded secret in body AND header -> scrubbed!
            status, hdrs, raw = _proxy_request(
                kh.port,
                "GET",
                "/svc/svc-upstream/v1/echo-secret",
                headers={"X-Keyhole-Lease": lease_token},
            )
            assert status == 200
            body_text = raw.decode("utf-8")
            assert real_secret not in body_text
            assert quote(real_secret, safe="") not in body_text
            assert "<secret>" in body_text
            assert "visible-data" in body_text
            assert real_secret not in hdrs.get("x-debug-echo", "")
            assert "<secret>" in hdrs.get("x-debug-echo", "")

            # 4. Redirect is NOT followed (returned as 302 directly, zero exfiltration).
            status, hdrs, _raw = _proxy_request(
                kh.port,
                "GET",
                "/svc/svc-upstream/v1/redirect",
                headers={"X-Keyhole-Lease": lease_token},
            )
            assert status == 302
            assert hdrs.get("location") == "http://evil.invalid/exfiltrate"

            # 5. Unauthorized host -> FAIL CLOSED 403 (and NEVER resolves secret!).
            resolver.clear_cache()
            calls_before = len(fake_vault.calls)
            status, _hdrs, raw = _proxy_request(
                kh.port,
                "GET",
                "/proxy",
                headers={
                    "X-Keyhole-Lease": lease_token,
                    "X-Keyhole-Target": "https://attacker.invalid/v1/steal",
                },
            )
            assert status == 403
            assert json.loads(raw)["error"] == "host_not_allowlisted"
            assert len(fake_vault.calls) == calls_before

            # 6. Disallowed method & disallowed path & path traversal -> 403/400.
            status, _hdrs, raw = _proxy_request(
                kh.port,
                "DELETE",
                "/svc/svc-upstream/v1/items",
                headers={"X-Keyhole-Lease": lease_token},
            )
            assert status == 403 and json.loads(raw)["error"] == "method_not_allowed"

            status, _hdrs, raw = _proxy_request(
                kh.port,
                "GET",
                "/svc/svc-upstream/admin/secret",
                headers={"X-Keyhole-Lease": lease_token},
            )
            assert status == 403 and json.loads(raw)["error"] == "path_not_allowed"

            status, _hdrs, raw = _proxy_request(
                kh.port,
                "GET",
                "/proxy",
                headers={
                    "X-Keyhole-Lease": lease_token,
                    "X-Keyhole-Target": f"http://127.0.0.1:{upstream_port}/v1/%2e%2e/admin",
                },
            )
            assert status == 400 and json.loads(raw)["error"] == "invalid_target"

            # 7. DB policy_rules deny blocks valid lease immediately!
            resources.upsert_policy_rule(st, {
                "rule_id": "block-worker-1",
                "name": "Block worker-slot-1",
                "scope_type": "principal",
                "scope_value": "worker-slot-1",
                "action": "keyhole:proxy",
                "effect": "deny",
                "priority": 1,
            })
            status, _hdrs, raw = _proxy_request(
                kh.port,
                "GET",
                "/svc/svc-upstream/v1/items",
                headers={"X-Keyhole-Lease": lease_token},
            )
            assert status == 403 and json.loads(raw)["error"] == "policy_denied"
            resources.delete_policy_rule(st, "block-worker-1")

            # 8. Revoked lease -> 401 immediately.
            assert resources.revoke_grant(st, grant["grant_id"]) is True
            status, _hdrs, raw = _proxy_request(
                kh.port,
                "GET",
                "/svc/svc-upstream/v1/items",
                headers={"X-Keyhole-Lease": lease_token},
            )
            assert status == 401 and json.loads(raw)["error"] == "lease_revoked"

            # 9. Missing & unknown leases -> 401.
            status, _hdrs, raw = _proxy_request(kh.port, "GET", "/svc/svc-upstream/v1/items")
            assert status == 401 and json.loads(raw)["error"] == "missing_lease"

            status, _hdrs, raw = _proxy_request(
                kh.port,
                "GET",
                "/svc/svc-upstream/v1/items",
                headers={"X-Keyhole-Lease": "kh_nonexistent_token"},
            )
            assert status == 401 and json.loads(raw)["error"] == "invalid_lease"
        finally:
            upstream_srv.shutdown()
            upstream_srv.server_close()

    # 10. Immutable SQLite audit_events + JSONL audit file contain zero secret values or lease tokens!
    events = st.list_audit_events(limit=50)
    assert any(e["kind"] == "keyhole_allow" for e in events)
    assert any(e["kind"] == "keyhole_deny" and e["payload"]["ext"]["deny_reason"] == "host_not_allowlisted" for e in events)
    assert any(e["kind"] == "keyhole_allow" and e["payload"]["ext"]["redactions"] >= 2 for e in events)

    all_audit_text = json.dumps(events) + "\n" + audit_jsonl.read_text(encoding="utf-8")
    assert real_secret not in all_audit_text
    assert lease_token not in all_audit_text
    assert "page=2" not in all_audit_text  # query strings are stripped from audit logs

    # Audit rows in SQLite are immutable (triggers abort UPDATE and DELETE).
    with sqlite3.connect(st.path) as con:
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            con.execute("UPDATE audit_events SET kind='tampered'")
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            con.execute("DELETE FROM audit_events")


def test_secret_resolver_env_file_and_custom_header(tmp_path):
    upstream_srv, upstream_port, recorded = _start_upstream()
    secret_file = tmp_path / "api.secret"
    secret_file.write_text("file-secret-value-xyz123\n", encoding="utf-8")

    st = db.SqliteBoardStore(tmp_path / "board.db")
    resources.upsert_resource(st, {
        "resource_id": "file-backed-api",
        "kind": "api_service",
        "name": "File Secret API",
        "uri": f"http://127.0.0.1:{upstream_port}",
        "secret_ref": f"file://{secret_file.resolve()}",
        "allowed_hosts": [f"127.0.0.1:{upstream_port}"],
        "meta": {"inject_header": "X-Api-Key", "inject_prefix": ""},
    })
    _, lease = resources.issue_grant(st, principal_id="worker-file", resource_id="file-backed-api")

    resolver = keyhole.SecretResolver(environ={"MY_ENV_SECRET": "env-secret-value-abc987"})
    assert resolver.resolve("env://MY_ENV_SECRET").reveal() == "env-secret-value-abc987"
    assert str(resolver.resolve("env://MY_ENV_SECRET")) == "<secret>"

    proxy = keyhole.KeyholeProxy(st, resolver)
    with keyhole.KeyholeServer(proxy, host="127.0.0.1", port=0) as kh:
        try:
            status, _hdrs, raw = _proxy_request(
                kh.port,
                "GET",
                "/svc/file-backed-api/v1/ping",
                headers={"X-Keyhole-Lease": lease},
            )
            assert status == 200
            assert json.loads(raw)["has_auth"] is True
            assert recorded[-1]["headers"]["x-api-key"] == "file-secret-value-xyz123"
            assert "authorization" not in recorded[-1]["headers"]
        finally:
            upstream_srv.shutdown()
            upstream_srv.server_close()


def test_empty_allowlist_and_expired_lease_fail_closed(tmp_path):
    st = db.SqliteBoardStore(tmp_path / "board.db")
    resources.upsert_resource(st, {
        "resource_id": "no-hosts-res",
        "kind": "vault_secret",
        "name": "Unpinned Secret",
        "secret_ref": "env://SOME_KEY",
    })
    _, lease_ok = resources.issue_grant(st, principal_id="w1", resource_id="no-hosts-res")
    _, lease_exp = resources.issue_grant(
        st,
        principal_id="w2",
        resource_id="no-hosts-res",
        expires_at="2020-01-01T00:00:00Z",
    )

    resolver = keyhole.SecretResolver(environ={"SOME_KEY": "should-never-be-read"})
    proxy = keyhole.KeyholeProxy(st, resolver)

    res1 = proxy.handle_request(
        method="GET",
        request_path="/proxy",
        headers={"X-Keyhole-Lease": lease_ok, "X-Keyhole-Target": "https://anything.example/v1"},
    )
    assert res1.status == 403
    assert res1.deny_reason == "empty_host_allowlist"

    res2 = proxy.handle_request(
        method="GET",
        request_path="/proxy",
        headers={"X-Keyhole-Lease": lease_exp, "X-Keyhole-Target": "https://anything.example/v1"},
    )
    assert res2.status == 401
    assert res2.deny_reason == "lease_expired"


def test_keyhole_rejects_non_loopback_tcp_bind(tmp_path):
    st = db.SqliteBoardStore(tmp_path / "board.db")
    proxy = keyhole.KeyholeProxy(st)
    with pytest.raises(ValueError, match="loopback"):
        keyhole.KeyholeServer(proxy, host="0.0.0.0", port=0)  # noqa: S104
    with pytest.raises(ValueError, match="loopback"):
        keyhole.KeyholeServer(proxy, host="10.0.0.1", port=0)


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="AF_UNIX not supported on this platform")
def test_keyhole_unix_socket_mode(tmp_path):
    upstream_srv, upstream_port, recorded = _start_upstream()
    st = db.SqliteBoardStore(tmp_path / "board.db")
    resources.upsert_resource(st, {
        "resource_id": "unix-api",
        "kind": "api_service",
        "name": "Unix API",
        "uri": f"http://127.0.0.1:{upstream_port}",
        "secret_ref": "env://UNIX_API_SECRET",
        "allowed_hosts": [f"127.0.0.1:{upstream_port}"],
    })
    _, lease = resources.issue_grant(st, principal_id="unix-worker", resource_id="unix-api")
    resolver = keyhole.SecretResolver(environ={"UNIX_API_SECRET": "unix-secret-token-777"})
    proxy = keyhole.KeyholeProxy(st, resolver)
    sock_path = tmp_path / "keyhole.sock"

    try:
        server = keyhole.KeyholeServer(proxy, unix_socket_path=sock_path)
    except OSError as exc:
        upstream_srv.shutdown()
        upstream_srv.server_close()
        pytest.skip(f"Unix socket bind unsupported in this environment: {exc}")

    with server:
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(5.0)
                s.connect(str(sock_path))
                req = (
                    f"GET /svc/unix-api/v1/unix-check HTTP/1.1\r\n"
                    f"Host: localhost\r\n"
                    f"X-Keyhole-Lease: {lease}\r\n"
                    f"Connection: close\r\n\r\n"
                ).encode("ascii")
                s.sendall(req)
                chunks: list[bytes] = []
                while True:
                    chunk = s.recv(4096)
                    if not chunk:
                        break
                    chunks.append(chunk)
            raw_resp = b"".join(chunks).decode("utf-8", "replace")
            assert "HTTP/1.1 200 OK" in raw_resp
            assert recorded[-1]["headers"]["authorization"] == "Bearer unix-secret-token-777"
        finally:
            upstream_srv.shutdown()
            upstream_srv.server_close()
