"""End-to-end tests for Keyhole Blind Proxy v1 (real loopback HTTP upstream + proxy)."""
from __future__ import annotations

import logging
import os
import secrets
import shutil
import subprocess
import time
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


def test_keyhole_forces_identity_encoding_and_redacts_gzip_deflate_responses(tmp_path):
    import gzip
    import zlib

    recorded: list[dict] = []

    class _EncodedUpstream(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args):
            return

        def do_GET(self) -> None:
            hdrs = {k.lower(): v for k, v in self.headers.items()}
            recorded.append({"path": self.path, "headers": hdrs})
            auth = hdrs.get("authorization") or ""
            token = auth.removeprefix("Bearer ")
            plain = json.dumps({"ok": True, "leaked": token, "note": "visible"}).encode("utf-8")

            if self.path == "/v1/gzip-echo":
                body = gzip.compress(plain)
                encoding = "gzip"
            elif self.path == "/v1/deflate-echo":
                body = zlib.compress(plain)
                encoding = "deflate"
            elif self.path == "/v1/raw-deflate-echo":
                comp = zlib.compressobj(wbits=-zlib.MAX_WBITS)
                body = comp.compress(plain) + comp.flush()
                encoding = "deflate"
            elif self.path == "/v1/gzip-bomb":
                body = gzip.compress(b"A" * (keyhole.MAX_RESPONSE_BODY_BYTES + 4096))
                encoding = "gzip"
            elif self.path == "/v1/unsupported-enc":
                body = b"opaque-brotli-payload-" + token.encode("utf-8")
                encoding = "br"
            else:
                body = plain
                encoding = ""

            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            if encoding:
                self.send_header("Content-Encoding", encoding)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _EncodedUpstream)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    real_secret = "compressed-secret-value-884422"
    st = db.SqliteBoardStore(tmp_path / "board.db")
    resources.upsert_resource(st, {
        "resource_id": "enc-api",
        "kind": "api_service",
        "name": "Encoded Upstream",
        "uri": f"http://127.0.0.1:{port}",
        "secret_ref": "env://ENC_SECRET",
        "allowed_hosts": [f"127.0.0.1:{port}"],
    })
    _, lease = resources.issue_grant(st, principal_id="w-enc", resource_id="enc-api")
    resolver = keyhole.SecretResolver(environ={"ENC_SECRET": real_secret})
    proxy = keyhole.KeyholeProxy(st, resolver)

    try:
        with keyhole.KeyholeServer(proxy, host="127.0.0.1", port=0) as kh:
            # Client tries to request gzip/deflate/br -> Keyhole forces Accept-Encoding: identity.
            for path in ("/svc/enc-api/v1/gzip-echo", "/svc/enc-api/v1/deflate-echo", "/svc/enc-api/v1/raw-deflate-echo"):
                status, hdrs, raw = _proxy_request(
                    kh.port,
                    "GET",
                    path,
                    headers={"X-Keyhole-Lease": lease, "Accept-Encoding": "gzip, deflate, br"},
                )
                assert status == 200
                assert recorded[-1]["headers"].get("accept-encoding") == "identity"
                assert "content-encoding" not in hdrs
                text = raw.decode("utf-8")
                assert real_secret not in text
                assert "<secret>" in text
                assert "visible" in text

            # Decompression bomb exceeding MAX_RESPONSE_BODY_BYTES fails closed with 502.
            status, _hdrs, raw = _proxy_request(
                kh.port,
                "GET",
                "/svc/enc-api/v1/gzip-bomb",
                headers={"X-Keyhole-Lease": lease},
            )
            assert status == 502
            assert json.loads(raw)["error"] == "upstream_response_too_large"

            # Unsupported Content-Encoding (e.g., br) fails closed with 502 so secrets cannot leak.
            status, _hdrs, raw = _proxy_request(
                kh.port,
                "GET",
                "/svc/enc-api/v1/unsupported-enc",
                headers={"X-Keyhole-Lease": lease},
            )
            assert status == 502
            assert json.loads(raw)["error"] == "upstream_encoding_error"
            assert real_secret.encode("utf-8") not in raw
    finally:
        srv.shutdown()
        srv.server_close()


def test_keyhole_enforces_tls_default_and_preserves_resource_uri_constraints(tmp_path):
    st = db.SqliteBoardStore(tmp_path / "board.db")
    fake_vault = _FakeVault("tls-vault", {"k": "super-secret-tls-token-1234"})
    resolver = keyhole.SecretResolver(vault_factory=lambda _v: fake_vault)

    # 1. HTTPS resource with bare allowed_hosts must NEVER allow cleartext http:// downgrade.
    resources.upsert_resource(st, {
        "resource_id": "https-only",
        "kind": "api_service",
        "name": "HTTPS API",
        "uri": "https://api.example.com",
        "secret_ref": "akv://tls-vault/k",
        "allowed_hosts": ["api.example.com"],
    })
    _, lease_https = resources.issue_grant(st, principal_id="w1", resource_id="https-only")

    # 2. Loopback HTTPS resource must NEVER downgrade to http:// even though host is loopback.
    resources.upsert_resource(st, {
        "resource_id": "loopback-https",
        "kind": "api_service",
        "name": "Loopback HTTPS",
        "uri": "https://127.0.0.1:8443",
        "secret_ref": "akv://tls-vault/k",
        "allowed_hosts": ["127.0.0.1:8443"],
    })
    _, lease_lb_https = resources.issue_grant(st, principal_id="w2", resource_id="loopback-https")

    # 3. HTTPS resource pinned to non-default port must preserve port constraint.
    resources.upsert_resource(st, {
        "resource_id": "https-port",
        "kind": "api_service",
        "name": "HTTPS Custom Port",
        "uri": "https://api.example.com:8443",
        "secret_ref": "akv://tls-vault/k",
        "allowed_hosts": ["api.example.com"],
    })
    _, lease_port = resources.issue_grant(st, principal_id="w3", resource_id="https-port")

    # 4. Non-loopback resource without HTTPS uri still blocks plaintext http:// by default.
    resources.upsert_resource(st, {
        "resource_id": "remote-no-uri",
        "kind": "api_service",
        "name": "Remote No URI",
        "secret_ref": "akv://tls-vault/k",
        "allowed_hosts": ["api.example.com"],
    })
    _, lease_remote = resources.issue_grant(st, principal_id="w4", resource_id="remote-no-uri")

    proxy = keyhole.KeyholeProxy(st, resolver)

    res_http = proxy.handle_request(
        method="GET",
        request_path="/proxy",
        headers={"X-Keyhole-Lease": lease_https, "X-Keyhole-Target": "http://api.example.com/v1/secret"},
    )
    assert res_http.status == 403
    assert res_http.deny_reason == "insecure_scheme"

    res_http_443 = proxy.handle_request(
        method="GET",
        request_path="/proxy",
        headers={"X-Keyhole-Lease": lease_https, "X-Keyhole-Target": "http://api.example.com:443/v1/secret"},
    )
    assert res_http_443.status == 403
    assert res_http_443.deny_reason in ("host_not_allowlisted", "insecure_scheme")

    res_lb = proxy.handle_request(
        method="GET",
        request_path="/proxy",
        headers={"X-Keyhole-Lease": lease_lb_https, "X-Keyhole-Target": "http://127.0.0.1:8443/v1/secret"},
    )
    assert res_lb.status == 403
    assert res_lb.deny_reason == "insecure_scheme"

    res_port = proxy.handle_request(
        method="GET",
        request_path="/proxy",
        headers={"X-Keyhole-Lease": lease_port, "X-Keyhole-Target": "https://api.example.com/v1/secret"},
    )
    assert res_port.status == 403
    assert res_port.deny_reason == "port_mismatch"

    res_remote = proxy.handle_request(
        method="GET",
        request_path="/proxy",
        headers={"X-Keyhole-Lease": lease_remote, "X-Keyhole-Target": "http://api.example.com/v1/secret"},
    )
    assert res_remote.status == 403
    assert res_remote.deny_reason == "insecure_scheme"

    # Secret was NEVER resolved on any denied cleartext/port-mismatch request.
    assert fake_vault.calls == []


def test_keyhole_policy_rules_bare_host_and_percent_encoded_path_enforcement(tmp_path):
    upstream_srv, upstream_port, recorded = _start_upstream()
    st = db.SqliteBoardStore(tmp_path / "board.db")
    fake_vault = _FakeVault("pol-vault", {"k": "policy-secret-token-9999"})
    resolver = keyhole.SecretResolver(vault_factory=lambda _v: fake_vault)

    # 1. Bare-host deny & escalate rules against HTTPS default port :443 never fail open.
    resources.upsert_resource(st, {
        "resource_id": "remote-api",
        "kind": "api_service",
        "name": "Remote API",
        "uri": "https://api.example.com",
        "secret_ref": "akv://pol-vault/k",
        "allowed_hosts": ["api.example.com"],
    })
    _, lease_remote = resources.issue_grant(st, principal_id="w-pol", resource_id="remote-api")
    resources.upsert_policy_rule(st, {
        "rule_id": "deny-bare-host",
        "name": "Deny bare host",
        "scope_type": "resource",
        "scope_value": "remote-api",
        "resource_id": "remote-api",
        "action": "keyhole:proxy",
        "effect": "deny",
        "priority": 1,
        "conditions": {"allowed_hosts": ["api.example.com"]},
    })
    proxy = keyhole.KeyholeProxy(st, resolver)
    res_deny = proxy.handle_request(
        method="GET",
        request_path="/proxy",
        headers={"X-Keyhole-Lease": lease_remote, "X-Keyhole-Target": "https://api.example.com/v1/items"},
    )
    assert res_deny.status == 403
    assert res_deny.deny_reason == "policy_denied"
    assert fake_vault.calls == []

    # Same for escalate on bare host.
    resources.upsert_policy_rule(st, {
        "rule_id": "deny-bare-host",
        "name": "Escalate bare host",
        "scope_type": "resource",
        "scope_value": "remote-api",
        "resource_id": "remote-api",
        "action": "keyhole:proxy",
        "effect": "escalate",
        "priority": 1,
        "conditions": {"allowed_hosts": ["api.example.com"]},
    })
    res_esc = proxy.handle_request(
        method="GET",
        request_path="/proxy",
        headers={"X-Keyhole-Lease": lease_remote, "X-Keyhole-Target": "https://api.example.com/v1/items"},
    )
    assert res_esc.status == 403
    assert res_esc.deny_reason == "policy_denied"
    assert fake_vault.calls == []

    # 2. Percent-encoded path & double-slash cannot bypass /admin/* deny rule; allowed paths forward normalized.
    resources.upsert_resource(st, {
        "resource_id": "local-api",
        "kind": "api_service",
        "name": "Local API",
        "uri": f"http://127.0.0.1:{upstream_port}",
        "secret_ref": "akv://pol-vault/k",
        "allowed_hosts": [f"127.0.0.1:{upstream_port}"],
    })
    _, lease_local = resources.issue_grant(st, principal_id="w-path", resource_id="local-api")
    resources.upsert_policy_rule(st, {
        "rule_id": "deny-admin-paths",
        "name": "Deny admin endpoints",
        "scope_type": "resource",
        "scope_value": "local-api",
        "resource_id": "local-api",
        "action": "keyhole:proxy",
        "effect": "deny",
        "priority": 1,
        "conditions": {"allowed_paths": ["/admin/*"]},
    })

    try:
        for bypass_path in (
            "/svc/local-api/%61dmin/keys",
            "/svc/local-api//admin/keys",
            "/svc/local-api/./admin/keys",
            "/svc/local-api/admin%2fkeys",
            "/svc/local-api/admin;x/keys",
            "/svc/local-api/admin%3bx/keys",
        ):
            r = proxy.handle_request(method="GET", request_path=bypass_path, headers={"X-Keyhole-Lease": lease_local})
            assert r.status == 403, f"expected 403 for {bypass_path}, got {r.status} ({r.deny_reason})"
            assert r.deny_reason == "policy_denied"

        for bad_path in (
            "/svc/local-api/v1/%2e%2e/admin/keys",
            "/svc/local-api/v1/%252e%252e/admin/keys",
            "/svc/local-api/v1/..;foo/admin/keys",
            "/svc/local-api/admin%00/keys",
            "/svc/local-api/admin%5ckeys",
        ):
            r = proxy.handle_request(method="GET", request_path=bad_path, headers={"X-Keyhole-Lease": lease_local})
            assert r.status == 400, f"expected 400 for {bad_path}, got {r.status}"
            assert r.deny_reason == "invalid_target"

        assert fake_vault.calls == []

        # Allowed path with percent-encoded unreserved char is forwarded normalized.
        ok = proxy.handle_request(
            method="GET",
            request_path="/svc/local-api/v1/%69tems/list",
            headers={"X-Keyhole-Lease": lease_local},
        )
        assert ok.status == 200
        assert recorded[-1]["path"] == "/v1/items/list"
    finally:
        upstream_srv.shutdown()
        upstream_srv.server_close()


def test_keyhole_symlink_secret_rejection_grant_budget_and_unix_permissions(tmp_path, monkeypatch):
    import os
    import stat

    # 1. SecretResolver._get_file rejects direct symlinks AND symlinked parent directories.
    real_dir = tmp_path / "real_secrets"
    real_dir.mkdir()
    real_file = real_dir / "api.key"
    real_file.write_text("file-secret-safe-1234\n", encoding="utf-8")

    direct_link = tmp_path / "link.key"
    link_dir = tmp_path / "link_dir"
    resolver = keyhole.SecretResolver()
    assert resolver.resolve(f"file://{real_file.resolve()}").reveal() == "file-secret-safe-1234"
    try:
        os.symlink(real_file, direct_link)
        os.symlink(real_dir, link_dir, target_is_directory=True)
    except (OSError, NotImplementedError):
        pass
    else:
        with pytest.raises(keyhole.SecretResolutionError, match="symlink"):
            resolver.resolve(f"file://{direct_link}")
        with pytest.raises(keyhole.SecretResolutionError, match="symlink"):
            resolver.resolve(f"file://{link_dir / 'api.key'}")

    # 2. Grant budget_cap_eur enforcement (spent_eur >= budget_cap_eur -> 403 grant_budget_exhausted).
    upstream_srv, upstream_port, _recorded = _start_upstream()
    st = db.SqliteBoardStore(tmp_path / "board.db")
    resources.upsert_resource(st, {
        "resource_id": "budget-api",
        "kind": "api_service",
        "name": "Budget API",
        "uri": f"http://127.0.0.1:{upstream_port}",
        "secret_ref": "env://BUDGET_KEY",
        "allowed_hosts": [f"127.0.0.1:{upstream_port}"],
    })
    grant, lease = resources.issue_grant(
        st,
        principal_id="w-budget",
        resource_id="budget-api",
        budget_cap_eur=5.0,
    )
    proxy = keyhole.KeyholeProxy(st, keyhole.SecretResolver(environ={"BUDGET_KEY": "budget-secret-1234"}))
    try:
        # Under cap -> allowed.
        ok = proxy.handle_request(method="GET", request_path="/svc/budget-api/v1/ok", headers={"X-Keyhole-Lease": lease})
        assert ok.status == 200

        # At cap (spent_eur == budget_cap_eur) -> denied!
        with sqlite3.connect(st.path) as con:
            con.execute("UPDATE resource_grants SET spent_eur = 5.0 WHERE grant_id = ?", (grant["grant_id"],))
            con.commit()
        at_cap = proxy.handle_request(method="GET", request_path="/svc/budget-api/v1/ok", headers={"X-Keyhole-Lease": lease})
        assert at_cap.status == 403
        assert at_cap.deny_reason == "grant_budget_exhausted"

        # Over cap -> denied!
        with sqlite3.connect(st.path) as con:
            con.execute("UPDATE resource_grants SET spent_eur = 9.5 WHERE grant_id = ?", (grant["grant_id"],))
            con.commit()
        over_cap = proxy.handle_request(method="GET", request_path="/svc/budget-api/v1/ok", headers={"X-Keyhole-Lease": lease})
        assert over_cap.status == 403
        assert over_cap.deny_reason == "grant_budget_exhausted"
    finally:
        upstream_srv.shutdown()
        upstream_srv.server_close()

    # 3. AF_UNIX parent dir 0o700, socket 0o600, umask restored, and fail-closed on chmod error.
    if hasattr(socket, "AF_UNIX") and keyhole._ThreadingUnixKeyholeServer is not None:
        from pathlib import Path
        import tempfile

        with tempfile.TemporaryDirectory(prefix="kh-sock-") as short_tmp:
            sock_dir = Path(short_tmp) / "d"
            sock_path = sock_dir / "k.sock"
            before_umask = os.umask(0o022)
            os.umask(before_umask)
            srv = keyhole.KeyholeServer(proxy, unix_socket_path=sock_path)
            try:
                after_umask = os.umask(0o022)
                os.umask(after_umask)
                assert after_umask == before_umask
                assert stat.S_IMODE(sock_dir.stat().st_mode) == 0o700
                assert stat.S_IMODE(sock_path.stat().st_mode) == 0o600
            finally:
                srv.stop()

            # If chmod on the socket fails, KeyholeServer must fail closed and clean up the socket.
            fail_sock = Path(short_tmp) / "f" / "k.sock"
            real_chmod = os.chmod

            def _fail_sock_chmod(target, mode):
                if str(target) == str(fail_sock):
                    raise PermissionError("simulated chmod failure")
                return real_chmod(target, mode)

            monkeypatch.setattr(os, "chmod", _fail_sock_chmod)
            with pytest.raises(PermissionError, match="simulated chmod failure"):
                keyhole.KeyholeServer(proxy, unix_socket_path=fail_sock)
            assert not fail_sock.exists()



# ---- opt-in lifecycle: board/app.py calls start_if_enabled() at startup and stop_active() before a restart -------------

@pytest.fixture
def keyhole_board(monkeypatch):
    """A throwaway board folder and settings file; nothing of the real data folder is touched. Its path is kept short:
    a Unix socket path may not pass about 100 characters."""
    import json
    import pathlib
    import shutil
    import tempfile

    from board import config

    root = pathlib.Path(tempfile.mkdtemp(prefix="kh"))
    data = root / "data"
    data.mkdir()
    settings = root / "board-settings.json"
    monkeypatch.setattr(config, "DATA", data)
    monkeypatch.setattr(config, "STATE_FILE", data / "state.json")
    monkeypatch.setattr(config, "SETTINGS_FILE", settings)
    keyhole.stop_active()

    def write(cfg):
        settings.write_text(json.dumps({"keyhole": cfg} if cfg is not None else {}), encoding="utf-8")

    yield data, write
    keyhole.stop_active()
    shutil.rmtree(root, ignore_errors=True)


def _tree(root):
    return sorted(str(p.relative_to(root)) for p in root.rglob("*"))


@pytest.mark.parametrize("cfg", [None, {}, {"enabled": False}, {"enabled": "true"}, {"enabled": 1}, {"port": 4001}, "on"])
def test_keyhole_is_off_by_default_and_opens_nothing(keyhole_board, cfg):
    data, write = keyhole_board
    write(cfg)
    assert keyhole.enabled() is False
    assert keyhole.start_if_enabled() is None
    assert keyhole.active_server() is None
    assert _tree(data) == [], "a disabled keyhole creates no folder and no file"
    keyhole.stop_active()                                           # a stop with nothing running is harmless
    assert _tree(data) == []


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX") or keyhole._ThreadingUnixKeyholeServer is None, reason="no Unix sockets here")
def test_enabled_keyhole_listens_on_a_private_unix_socket_and_stops_cleanly(keyhole_board):
    import os
    import stat

    data, write = keyhole_board
    write({"enabled": True})
    server = keyhole.start_if_enabled()
    assert server is not None and keyhole.active_server() is server
    assert keyhole.start_if_enabled() is server, "a second start returns the running server"
    sock = data / "runtime" / "keyhole.sock"
    assert server.unix_socket_path == sock
    assert stat.S_IMODE(os.stat(sock).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(sock.parent).st_mode) == 0o700
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(5)
        s.connect(str(sock))
        s.sendall(b"GET /svc/nothing/v1/x HTTP/1.1\r\nHost: keyhole\r\nConnection: close\r\n\r\n")
        reply = s.recv(4096)
    assert reply.startswith(b"HTTP/1.1 4"), "no lease: the proxy answers a refusal"
    keyhole.stop_active()
    assert keyhole.active_server() is None
    assert not sock.exists()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s, pytest.raises(OSError):
        s.connect(str(sock))


def test_enabled_keyhole_with_a_port_binds_loopback_tcp_only(keyhole_board):
    _data, write = keyhole_board
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    write({"enabled": True, "port": port})
    server = keyhole.start_if_enabled()
    assert server is not None
    assert (server.host, server.port, server.unix_socket_path) == ("127.0.0.1", port, None)
    status, _hdrs, _body = _proxy_request(port, "GET", "/svc/nothing/v1/x")
    assert 400 <= status < 500
    keyhole.stop_active()
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", port), timeout=1).close()


def test_a_keyhole_that_cannot_start_never_stops_the_board(keyhole_board):
    _data, write = keyhole_board
    write({"enabled": True, "host": "192.0.2.1", "port": 4999})      # not loopback: refused
    assert keyhole.start_if_enabled() is None
    assert keyhole.active_server() is None


def test_the_board_starts_and_stops_the_keyhole_with_its_own_lifecycle():
    import inspect

    from board import app

    assert "keyhole.stop_active()" in inspect.getsource(app.release_for_restart)
    assert "keyhole.start_if_enabled()" in inspect.getsource(app.main)



@pytest.fixture
def live_openbao(tmp_path):
    """Run with BOARD_TEST_OPENBAO=1 and bao on PATH. Never use an existing vault."""
    if os.environ.get("BOARD_TEST_OPENBAO") != "1":
        pytest.skip("set BOARD_TEST_OPENBAO=1 to launch a disposable OpenBao dev server")
    binary = shutil.which("bao")
    if not binary:
        pytest.fail("BOARD_TEST_OPENBAO requires bao on PATH")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        addr = f"127.0.0.1:{sock.getsockname()[1]}"
    token = secrets.token_hex(24)
    env = {"BAO_ADDR": f"https://{addr}", "BAO_TOKEN": token, "BAO_CACERT": str(tmp_path / "vault-ca.pem")}
    with subprocess.Popen(
        [binary, "server", "-dev", "-dev-tls", "-dev-no-store-token",
         f"-dev-tls-cert-dir={tmp_path}", f"-dev-listen-address={addr}"],
        env={"HOME": str(tmp_path), "BAO_DEV_ROOT_TOKEN_ID": token, "PATH": os.defpath},
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    ) as server:
        try:
            def cli(*args, data=None):
                return subprocess.run(
                    [binary, *args], input=data, capture_output=True, timeout=5,
                    env={**env, "HOME": str(tmp_path), "PATH": os.defpath},
                ).returncode

            deadline = time.monotonic() + 15
            while cli("status") != 0:
                if server.poll() is not None or time.monotonic() >= deadline:
                    pytest.fail("OpenBao dev TLS server did not become ready")
                time.sleep(0.1)
            yield env, cli
        finally:
            server.terminate()
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()


def test_keyhole_live_openbao_kv2(live_openbao, tmp_path, caplog, capfd, monkeypatch):
    env, cli = live_openbao
    data = tmp_path / "board-data"
    data.mkdir()
    monkeypatch.setenv("BOARD_DATA", str(data))
    caplog.set_level(logging.DEBUG)
    secret = secrets.token_hex(32)
    assert cli("kv", "put", "secret/apps/service", "-", data=json.dumps({"api_key": secret}).encode()) == 0
    store = db.SqliteBoardStore(data / "board.db")
    audit = data / "audit.jsonl"
    resolver = keyhole.SecretResolver(environ=env)
    upstream, port, recorded = _start_upstream()
    try:
        host = f"127.0.0.1:{port}"
        resources.upsert_resource(store, {
            "resource_id": "svc-live", "kind": "api_service", "name": "Local service",
            "uri": f"http://{host}", "allowed_hosts": [host],
            "secret_ref": "openbao://secret/apps/service#api_key",
        })
        proxy = keyhole.KeyholeProxy(store, resolver, audit_log_path=audit)
        with keyhole.KeyholeServer(proxy, host="127.0.0.1", port=0) as server:
            _, lease = resources.issue_grant(
                store, principal_id="worker", resource_id="svc-live", capability="keyhole:proxy",
                allowed_hosts=[host], allowed_methods=["GET"], allowed_paths=["/v1/*"], ttl_seconds=3,
            )

            def request():
                return _proxy_request(server.port, "GET", "/svc/svc-live/v1/echo-secret",
                                      headers={"X-Keyhole-Lease": lease})

            ok = request()
            assert ok[0] == 200
            assert b"visible-data" in ok[2] and b"<secret>" in ok[2]
            assert "<secret>" in ok[1]["x-debug-echo"]
            headers = recorded[0]["headers"]
            assert secrets.compare_digest(headers["authorization"], f"Bearer {secret}")
            assert "x-keyhole-lease" not in headers
            # Force an actual failed KV read, then let the same grant expire.
            assert cli("kv", "delete", "secret/apps/service") == 0
            resolver.clear_cache()
            missing = request()
            assert missing[0] == 502 and b"secret_resolution_failed" in missing[2]
            time.sleep(3)
            expired = request()
            assert expired[0] == 401 and b"lease_expired" in expired[2]
            assert len(recorded) == 1
    finally:
        upstream.shutdown()
        upstream.server_close()

    events = [json.loads(line) for line in audit.read_text().splitlines()]
    assert len(events) == 3
    assert events[0]["decision"] == "allow" and events[0]["redactions"] >= 2
    assert events[1]["deny_reason"].startswith("secret_resolution_failed")
    assert events[2]["deny_reason"] == "lease_expired"
    output = capfd.readouterr()
    surfaces = [repr((ok, missing, expired)).encode(), caplog.text.encode(), output.out.encode(), output.err.encode()]
    surfaces.extend(path.read_bytes() for path in data.rglob("*") if path.is_file())
    for value in (secret, env["BAO_TOKEN"], lease):
        if any(value.encode() in surface for surface in surfaces):
            pytest.fail("plaintext credential in worker response, logs or Board storage")
