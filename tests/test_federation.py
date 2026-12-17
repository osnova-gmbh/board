"""Real-HTTP, real-SQLite, and fault-injection tests for SQLite Phase 3 multi-VPS federation."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
import sys
import threading
import time
from typing import Any
from urllib.parse import urlsplit

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from board import federation, federation_http
from board.db import IdempotencyConflict, SqliteBoardStore, canonical
from board.federation import FleetMirror, OutboxWorker, QuotaDigestConfig, QuotaDigestManager
from board.federation_crypto import (
    HAS_CRYPTOGRAPHY,
    HEADER,
    FederationKeyStore,
    ed25519_sign,
    ed25519_verify,
    generate_keypair,
    public_key_from_seed,
    sign_request,
)
from board.federation_transport import (
    CogitGatewayTransport,
    CompositeTransport,
    DirectHttpsTransport,
    PeerTarget,
)


# ---- Real HTTP cogit.core Go Messaging Gateway test relay (real ThreadingHTTPServer) ------------------------------

class _GatewayRelayServer(ThreadingHTTPServer):
    """Minimal real HTTP implementation of cogit.core's /v1/messages gateway protocol for integration tests."""

    daemon_threads = True

    def __init__(
        self,
        routes: dict[str, str],
        *,
        expected_token: str = "",
        downstream_token: str = "",
        async_mode: bool = False,
        tamper_payload: bool = False,
    ) -> None:
        self.routes = dict(routes)  # recipient_id -> VPS base URL
        self.expected_token = expected_token
        self.downstream_token = downstream_token
        self.async_mode = async_mode
        self.tamper_payload = tamper_payload
        self.messages: dict[str, dict[str, Any]] = {}
        self.received_operations: list[str] = []
        super().__init__(("127.0.0.1", 0), _GatewayRelayHandler)


class _GatewayRelayHandler(BaseHTTPRequestHandler):
    server: _GatewayRelayServer  # type: ignore[assignment]

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _reply(self, code: int, body: dict[str, Any]) -> None:
        raw = json.dumps(body).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _forward_to_vps(self, recipient_url: str, gw_msg: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        parsed = urlsplit(recipient_url)
        conn = http.client.HTTPConnection(parsed.hostname or "127.0.0.1", parsed.port or 80, timeout=5)
        try:
            body = canonical(gw_msg).encode("utf-8")
            headers = {"Content-Type": "application/json", "Content-Length": str(len(body))}
            if self.server.downstream_token:
                headers["Authorization"] = f"Bearer {self.server.downstream_token}"
            conn.request("POST", "/remote/v1/gateway/deliver", body=body, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            return int(resp.status), json.loads(raw.decode("utf-8")) if raw else {}
        except OSError as exc:
            return 503, {"status": "retry", "error": f"gateway_upstream_unreachable: {exc}"}
        finally:
            conn.close()

    def do_GET(self) -> None:
        if self.server.expected_token and self.headers.get("Authorization") != f"Bearer {self.server.expected_token}":
            self._reply(401, {"error": "unauthorized"})
            return
        if self.path.startswith("/v1/messages/"):
            mid = self.path.removeprefix("/v1/messages/")
            rec = self.server.messages.get(mid)
            if rec is None:
                self._reply(404, {"error": "not_found"})
                return
            self._reply(200, rec)
            return
        self._reply(404, {"error": "not_found"})

    def do_POST(self) -> None:
        if self.server.expected_token and self.headers.get("Authorization") != f"Bearer {self.server.expected_token}":
            self._reply(401, {"error": "unauthorized"})
            return
        if self.path != "/v1/messages":
            self._reply(404, {"error": "not_found"})
            return
        size = int(self.headers.get("Content-Length", "0"))
        gw_msg = json.loads(self.rfile.read(size).decode("utf-8"))
        self.server.received_operations.append(str(gw_msg.get("operation") or ""))
        recipient_id = str(gw_msg.get("recipient_id") or "")
        recipient_url = self.server.routes.get(recipient_id)
        if not recipient_url:
            self._reply(404, {"error": f"unknown recipient {recipient_id}"})
            return
        if self.server.tamper_payload and isinstance(gw_msg.get("payload"), dict):
            env = gw_msg["payload"].get("envelope")
            if isinstance(env, dict) and isinstance(env.get("payload"), dict):
                env["payload"]["text"] = "TAMPERED BY HOSTILE GATEWAY"
        if self.server.async_mode:
            mid = f"gw-{len(self.server.messages) + 1}"
            self.server.messages[mid] = {"message_id": mid, "status": "queued"}

            def _deliver_async() -> None:
                code, data = self._forward_to_vps(recipient_url, gw_msg)
                if code == 200:
                    self.server.messages[mid] = {"message_id": mid, **data}
                else:
                    self.server.messages[mid] = {
                        "message_id": mid,
                        "status": "rejected" if code in (400, 401, 403, 404) else "retry",
                        "recipient_http_status": code,
                        "receipt": data,
                    }

            threading.Thread(target=_deliver_async, daemon=True).start()
            self._reply(202, {"message_id": mid, "status": "queued"})
            return

        code, data = self._forward_to_vps(recipient_url, gw_msg)
        if code == 200:
            self._reply(200, data)
        else:
            self._reply(code, data)


def _start_vps_node(
    tmp_path: Path,
    board_id: str,
    master_kid: str,
    master_pub: str,
    *,
    enable_quota: bool = False,
    budget_1h_usd: float = 0.0,
    max_active_runs: int = 8,
    gateway_auth_token: str = "",
    post_commit_hook: Any = None,
) -> tuple[SqliteBoardStore, federation_http.RemoteFederationServer, QuotaDigestManager | None, str]:
    db_path = tmp_path / f"{board_id}.db"
    repo = SqliteBoardStore(db_path)
    ks = FederationKeyStore(repo)
    ks.register(master_kid, "master", master_pub, role="master")
    qm = QuotaDigestManager(
        repo,
        board_id,
        QuotaDigestConfig(enabled=enable_quota, budget_1h_usd=budget_1h_usd, max_active_runs=max_active_runs),
    ) if enable_quota else None
    srv = federation_http.start_server(
        "127.0.0.1",
        0,
        board_id=board_id,
        repository=repo,
        key_store=ks,
        quota_manager=qm,
        gateway_auth_token=gateway_auth_token,
        enforce_start_time=False,
        post_commit_hook=post_commit_hook,
    )
    url = f"http://127.0.0.1:{srv.server_address[1]}"
    return repo, srv, qm, url


# ---- 1. Standalone default behavior & schema parity ---------------------------------------------------------------

def test_standalone_mode_disabled_by_default_and_identical_schema(tmp_path, monkeypatch):
    monkeypatch.delenv("BOARD_FEDERATION_ENABLED", raising=False)
    monkeypatch.delenv("BOARD_REMOTE_PORT", raising=False)
    cfg = federation.load_config({})
    assert cfg.enabled is False
    assert cfg.role == "standalone"
    assert cfg.serves_remote is False
    assert cfg.runs_master is False
    assert cfg.emits_changes is False

    master_db = SqliteBoardStore(tmp_path / "master.db")
    vps_db = SqliteBoardStore(tmp_path / "vps1.db")
    master_db.write_state({"threads": {"T1": {"title": "local only", "status": "open"}}, "messages": [], "permissions": []})

    with sqlite3.connect(master_db.path) as mcon, sqlite3.connect(vps_db.path) as vcon:
        m_tables = {r[0] for r in mcon.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        v_tables = {r[0] for r in vcon.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert m_tables == v_tables
        assert mcon.execute("PRAGMA user_version").fetchone()[0] == vcon.execute("PRAGMA user_version").fetchone()[0] == 2
        # Standalone saves do not populate federation tables when federation is disabled.
        assert mcon.execute("SELECT COUNT(*) FROM changes").fetchone()[0] == 0
        assert mcon.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 0
        assert mcon.execute("SELECT COUNT(*) FROM remote_threads").fetchone()[0] == 0


# ---- 2. RFC 8032 Ed25519 vectors, pure-Python/cryptography parity, and HTTP auth checks --------------------------

def test_ed25519_rfc8032_vectors_and_cross_backend_compatibility():
    # Official RFC 8032 Section 7.1 Test Vectors 1, 2, 3.
    vectors = [
        (
            "9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60",
            "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a",
            b"",
            "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155"
            "5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b",
        ),
        (
            "4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb",
            "3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c",
            b"\x72",
            "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da"
            "085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00",
        ),
        (
            "c5aa8df43f9f837bedb7442f31dcb7b166d38535076f094b85ce3a2e0b4458f7",
            "fc51cd8e6218a1a38da47ed00230f0580816ed13ba3303ac5deb911548908025",
            b"\xaf\x82",
            "6291d657deec24024827e69c3abe01a30ce548a284743a445e3680d7db5ac3ac"
            "18ff9b538d16f290ae67f760984dc6594a7c15e9716ed28dc027beceea1ec40a",
        ),
    ]
    for seed_hex, pub_hex, msg, sig_hex in vectors:
        seed = bytes.fromhex(seed_hex)
        expected_pub = bytes.fromhex(pub_hex)
        expected_sig = bytes.fromhex(sig_hex)

        assert public_key_from_seed(seed, use_pure=True) == expected_pub
        pure_sig = ed25519_sign(seed, msg, use_pure=True)
        assert pure_sig == expected_sig
        assert ed25519_verify(expected_pub, msg, pure_sig, use_pure=True)
        assert not ed25519_verify(expected_pub, msg + b"x", pure_sig, use_pure=True)

        if HAS_CRYPTOGRAPHY:
            assert public_key_from_seed(seed, use_pure=False) == expected_pub
            crypto_sig = ed25519_sign(seed, msg, use_pure=False)
            assert crypto_sig == expected_sig
            assert ed25519_verify(expected_pub, msg, pure_sig, use_pure=False)
            assert ed25519_verify(expected_pub, msg, crypto_sig, use_pure=True)


def test_remote_http_auth_fail_closed_and_key_revocation(tmp_path):
    kid, priv, pub = generate_keypair(issuer="master")
    peer_kid, peer_priv, peer_pub = generate_keypair(issuer="observer")
    repo, srv, _, url = _start_vps_node(tmp_path, "vps-auth", kid, pub)
    srv.key_store.register(peer_kid, "observer", peer_pub, role="peer")
    try:
        parsed = urlsplit(url)

        def _req(method: str, path: str, body: bytes = b"", headers: dict[str, str] | None = None) -> tuple[int, dict[str, Any]]:
            conn = http.client.HTTPConnection(parsed.hostname or "127.0.0.1", parsed.port or 80, timeout=5)
            try:
                h = dict(headers or {})
                if body:
                    h["Content-Type"] = "application/json"
                    h["Content-Length"] = str(len(body))
                conn.request(method, path, body=body if body else None, headers=h)
                resp = conn.getresponse()
                return int(resp.status), json.loads(resp.read().decode("utf-8"))
            finally:
                conn.close()

        # Missing signature -> 401
        code, _ = _req("GET", "/remote/v1/health")
        assert code == 401

        # Signature meant for another board -> 401
        wrong_board_sig = sign_request(priv, kid, "vps-other", "GET", "/remote/v1/health", b"")
        code, data = _req("GET", "/remote/v1/health", headers={HEADER: wrong_board_sig})
        assert code == 401 and "mismatch" in data["error"]

        # Valid signature succeeds once, then replaying exact header fails with 401
        good_sig = sign_request(priv, kid, "vps-auth", "GET", "/remote/v1/health", b"")
        assert _req("GET", "/remote/v1/health", headers={HEADER: good_sig})[0] == 200
        code, data = _req("GET", "/remote/v1/health", headers={HEADER: good_sig})
        assert code == 401 and "replay" in data["error"]

        # Read-only peer role cannot execute write commands (403)
        cmd_body = canonical({"op": "thread.create", "thread_id": "T1", "request_id": "r1", "payload": {"title": "x"}}).encode()
        peer_sig = sign_request(peer_priv, peer_kid, "vps-auth", "POST", "/remote/v1/commands", cmd_body)
        assert _req("POST", "/remote/v1/commands", cmd_body, headers={HEADER: peer_sig})[0] == 403

        # Revoking key persists in SQLite principals and immediately blocks requests
        assert srv.key_store.revoke(kid) is True
        reopened_ks = FederationKeyStore(SqliteBoardStore(repo.path))
        resolved = reopened_ks.resolve(kid)
        assert resolved is not None and resolved.revoked is True
        fresh_sig = sign_request(priv, kid, "vps-auth", "GET", "/remote/v1/health", b"")
        assert _req("GET", "/remote/v1/health", headers={HEADER: fresh_sig})[0] == 401
    finally:
        srv.shutdown()
        srv.server_close()


# ---- 3. Dual-Carrier Delivery (Direct HTTPS + cogit.core Go Messaging Gateway) & Tamper Resistance ----------------

def test_dual_carrier_direct_and_cogit_gateway_plus_tamper_rejection(tmp_path):
    kid, priv, pub = generate_keypair(issuer="master")
    master_db = SqliteBoardStore(tmp_path / "master.db")
    vps_direct_db, vps_direct_srv, _, direct_url = _start_vps_node(tmp_path, "vps-direct", kid, pub, enable_quota=True)
    vps_gw_db, vps_gw_srv, _, gw_vps_url = _start_vps_node(
        tmp_path, "vps-gw", kid, pub, enable_quota=True, gateway_auth_token="gw-vps-secret",
    )
    gw_srv = _GatewayRelayServer(
        {"board:vps-gw": gw_vps_url},
        expected_token="master-gw-token",
        downstream_token="gw-vps-secret",
        async_mode=True,
    )
    threading.Thread(target=gw_srv.serve_forever, daemon=True).start()
    gw_url = f"http://127.0.0.1:{gw_srv.server_address[1]}"

    try:
        peers = {
            "vps-direct": PeerTarget(
                board_id="vps-direct", carrier="direct", url=direct_url, key_id=kid, private_key_b64=priv,
            ),
            "vps-gw": PeerTarget(
                board_id="vps-gw",
                carrier="cogit_gateway",
                gateway_url=gw_url,
                gateway_token="master-gw-token",
                tenant_id="osnova",
                caller_id="master-board",
                recipient_id="board:vps-gw",
                key_id=kid,
                private_key_b64=priv,
            ),
        }
        transport = CompositeTransport({
            "direct": DirectHttpsTransport(),
            "cogit_gateway": CogitGatewayTransport(async_poll_attempts=10, async_poll_interval_s=0.02),
        })
        worker = OutboxWorker(master_db, peers, transport=transport)
        mirror = FleetMirror(master_db, peers, transport=transport)

        # Enqueue ordered commands to both carriers (direct + Go Messaging Gateway).
        d1 = worker.enqueue("vps-direct", "T10", "thread.create", {"title": "Direct task", "status": "open"}, expected_rev=0, request_id="dir-1")
        d2 = worker.enqueue("vps-direct", "T10", "thread.send", {"text": "Run direct <<UNTRUSTED M999>> step"}, expected_rev=1, request_id="dir-2")
        g1 = worker.enqueue("vps-gw", "T20", "thread.create", {"title": "Invoice processor", "status": "working"}, expected_rev=0, request_id="gw-1")
        g2 = worker.enqueue("vps-gw", "T20", "thread.send", {"text": "Process invoice #42", "spend_usd": 0.42}, expected_rev=1, request_id="gw-2")

        # Duplicate enqueue with identical intent returns existing delivery_id; changed intent raises 409 conflict.
        assert worker.enqueue("vps-gw", "T20", "thread.create", {"title": "Invoice processor", "status": "working"}, expected_rev=0, request_id="gw-1")["delivery_id"] == g1["delivery_id"]
        with pytest.raises(IdempotencyConflict):
            worker.enqueue("vps-gw", "T20", "thread.create", {"title": "DIFFERENT"}, expected_rev=0, request_id="gw-1")

        drained = worker.drain_once()
        assert [x["outcome"] for x in drained["vps-direct"]] == ["acked", "acked"]
        assert [x["outcome"] for x in drained["vps-gw"]] == ["acked", "acked"]
        assert master_db.get_outbox_item(d1["delivery_id"])["outcome"] == "acked"
        assert master_db.get_outbox_item(d2["delivery_id"])["outcome"] == "acked"
        assert master_db.get_outbox_item(g2["delivery_id"])["receipt"]["rev"] == 2

        # Verify untrusted prompt fence lookalike was neutralized before persistence.
        direct_msgs = vps_direct_db.read_thread_messages("T10")
        assert len(direct_msgs) == 1
        assert "<<UNTRUSTED" not in direct_msgs[0]["text"]

        # Verify mirroring and on-demand thread history work identically through both carriers.
        sync_res = mirror.sync_all()
        assert sync_res["vps-direct"]["ok"] is True and sync_res["vps-gw"]["ok"] is True
        mirrored = {(r["board_id"], r["thread_id"]): r for r in master_db.list_remote_threads()}
        assert mirrored[("vps-direct", "T10")]["title"] == "Direct task"
        assert mirrored[("vps-gw", "T20")]["title"] == "Invoice processor"
        assert mirrored[("vps-gw", "T20")]["spend_usd"] == pytest.approx(0.42)

        gw_history = mirror.fetch_thread_history("vps-gw", "T20")
        assert len(gw_history["messages"]) == 1
        assert gw_history["messages"][0]["text"] == "Process invoice #42"
        assert "board.changes.pull" in gw_srv.received_operations
        assert "board.thread.messages" in gw_srv.received_operations

        # End-to-end Ed25519 tamper resistance: a compromised gateway tampering with payload is rejected (401).
        gw_srv.tamper_payload = True
        g3 = worker.enqueue("vps-gw", "T20", "thread.send", {"text": "Legit command"}, expected_rev=2, request_id="gw-tamper")
        res = worker.deliver_target_once("vps-gw")
        assert res is not None and res["outcome"] == "rejected"
        assert master_db.get_outbox_item(g3["delivery_id"])["outcome"] == "rejected"
        assert len(vps_gw_db.read_thread_messages("T20")) == 1  # tampered message never committed
    finally:
        gw_srv.shutdown()
        gw_srv.server_close()
        vps_direct_srv.shutdown()
        vps_direct_srv.server_close()
        vps_gw_srv.shutdown()
        vps_gw_srv.server_close()


# ---- 4. Coalesced changes feed + 5+ VPS remote_threads mirror + on-demand history + opt-in quota digests ---------

def test_five_vps_coalesced_mirror_no_stdout_and_quota_rebalancing(tmp_path):
    kid, priv, pub = generate_keypair(issuer="master")
    master_db = SqliteBoardStore(tmp_path / "master.db")
    nodes: dict[str, tuple[SqliteBoardStore, federation_http.RemoteFederationServer, QuotaDigestManager, str]] = {}
    peers: dict[str, PeerTarget] = {}

    for idx in range(1, 6):
        bid = f"vps-{idx}"
        repo, srv, qm, url = _start_vps_node(
            tmp_path,
            bid,
            kid,
            pub,
            enable_quota=True,
            budget_1h_usd=10.0,
            max_active_runs=4,
        )
        assert qm is not None
        nodes[bid] = (repo, srv, qm, url)
        peers[bid] = PeerTarget(
            board_id=bid,
            carrier="direct",
            url=url,
            key_id=kid,
            private_key_b64=priv,
            quota_budget_usd=10.0,
        )

    try:
        # Simulate heavy activity + huge raw agent stdout on all 5 VPS boards.
        raw_stdout_sentinel = "RAW_AGENT_STDOUT_CHUNK_" + ("X" * 4000)
        for idx in range(1, 6):
            bid = f"vps-{idx}"
            repo, _, qm, _ = nodes[bid]
            state: dict[str, Any] = {
                "threads": {
                    f"T{idx}A": {"id": f"T{idx}A", "status": "working", "title": f"Job {idx} v1", "needs": "", "run": "running", "engine": "claude"},
                    f"T{idx}B": {"id": f"T{idx}B", "status": "need", "title": f"Review {idx}", "needs": "approve PR", "run": "idle", "engine": "codex"},
                },
                "messages": [
                    {"id": f"m{idx}-1", "thread": f"T{idx}A", "state": "answered", "text": "start", "answer": raw_stdout_sentinel, "spend_usd": 1.25 * idx, "at": datetime.now(UTC).isoformat().replace("+00:00", "Z")},
                ],
                "permissions": [
                    {"id": f"p{idx}-1", "thread": f"T{idx}B", "state": "pending"},
                ],
            }
            repo.write_state(state)
            repo.sync_changes_from_state(state, None, bid)
            # Mutate T{idx}A 4 more times: changes table must coalesce to ONE latest row per thread with monotonic seq.
            for step in range(2, 6):
                state["threads"][f"T{idx}A"]["title"] = f"Job {idx} v{step}"
                repo.write_state(state)
                repo.sync_changes_from_state(state, None, bid)

            rows, latest = repo.read_changes(after_seq=0)
            thread_rows = [r for r in rows if r["kind"] == "thread.summary"]
            assert len(thread_rows) == 2  # coalesced to 1 per thread, not 6
            assert latest >= 6
            # Zero raw stdout ever enters the coalesced changes feed.
            assert raw_stdout_sentinel not in canonical(rows)

            # Publish 1-minute quota digests with distinct load/pressure profiles per VPS.
            spend_profiles = {1: 9.8, 2: 8.5, 3: 1.0, 4: 4.0, 5: 12.0}  # vps-1 red, vps-2 yellow, vps-3 best green, vps-4 green, vps-5 over-budget
            qm.publish_local_digest(state=state, spend_1m_override=0.5, spend_1h_override=spend_profiles[idx])

        mirror = FleetMirror(master_db, peers)
        sync_res = mirror.sync_all()
        assert all(sync_res[f"vps-{i}"]["ok"] for i in range(1, 6))

        # Master mirrors all 10 threads across 5 VPS boards in remote_threads without cross-VPS SQL joins.
        mirrored = master_db.list_remote_threads()
        assert len(mirrored) == 10
        by_key = {(r["board_id"], r["thread_id"]): r for r in mirrored}
        assert by_key[("vps-3", "T3A")]["title"] == "Job 3 v5"
        assert by_key[("vps-3", "T3B")]["waiting_cards"] == 1
        assert by_key[("vps-3", "T3A")]["spend_usd"] == pytest.approx(3.75)

        summary = mirror.fleet_summary()
        assert summary["boards_total"] == 5
        assert summary["boards_healthy"] == 5
        assert summary["threads_total"] == 10
        assert summary["waiting_cards_total"] == 5

        # Incremental poll after=<cursor> returns zero redundant changes when nothing changed.
        second_sync = mirror.sync_all()
        assert all(second_sync[f"vps-{i}"]["fetched"] == 0 for i in range(1, 6))

        # On-demand fetch retrieves full message history ONLY when explicitly opened.
        hist = mirror.fetch_thread_history("vps-3", "T3A")
        assert hist["thread_id"] == "T3A"
        assert len(hist["messages"]) == 1
        assert hist["messages"][0]["answer"] == raw_stdout_sentinel

        # Fleet quota digests automatically ingested via changes enable throttling & rebalancing.
        master_quota = QuotaDigestManager(master_db, "master", QuotaDigestConfig(enabled=True))
        pick = master_quota.select_dispatch_target(peers, mirror=mirror)
        assert pick["throttled"] is False
        assert pick["board_id"] == "vps-3"  # lowest pressure green VPS!
        by_eval = {c["board_id"]: c for c in pick["candidates"]}
        assert by_eval["vps-1"]["eligible"] is False and by_eval["vps-1"]["reason"] == "throttled_red"
        assert by_eval["vps-5"]["eligible"] is False and by_eval["vps-5"]["reason"] == "over_quota_budget"
        assert by_eval["vps-2"]["throttle_state"] == "yellow"

        # Excluding green peers falls back to yellow (vps-2); excluding yellow too throttles dispatch.
        fallback = master_quota.select_dispatch_target(peers, mirror=mirror, exclude={"vps-3", "vps-4"})
        assert fallback["board_id"] == "vps-2" and fallback["degraded"] is True
        throttled = master_quota.select_dispatch_target(peers, mirror=mirror, exclude={"vps-2", "vps-3", "vps-4"})
        assert throttled["throttled"] is True and throttled["board_id"] is None
    finally:
        for _, srv, _, _ in nodes.values():
            srv.shutdown()
            srv.server_close()


# ---- 5. Fault-Injection Federation Tests --------------------------------------------------------------------------

def test_fault_injection_disconnect_one_vps_zero_stall_to_healthy_and_ordered_recovery(tmp_path):
    kid, priv, pub = generate_keypair(issuer="master")
    master_db = SqliteBoardStore(tmp_path / "master.db")
    nodes: dict[str, tuple[SqliteBoardStore, federation_http.RemoteFederationServer, str]] = {}
    peers: dict[str, PeerTarget] = {}

    for idx in range(1, 5):
        bid = f"vps-{idx}"
        repo, srv, _, url = _start_vps_node(tmp_path, bid, kid, pub)
        nodes[bid] = (repo, srv, url)
        peers[bid] = PeerTarget(board_id=bid, carrier="direct", url=url, key_id=kid, private_key_b64=priv, timeout_s=1.0)

    restarted_srv: federation_http.RemoteFederationServer | None = None
    try:
        # Disconnect vps-2 completely (close its listening socket).
        vps2_repo, vps2_srv, _vps2_url = nodes["vps-2"]
        vps2_port = int(vps2_srv.server_address[1])
        vps2_srv.shutdown()
        vps2_srv.server_close()

        worker = OutboxWorker(master_db, peers, base_backoff_s=2.0, max_backoff_s=30.0)
        mirror = FleetMirror(master_db, peers)
        t0 = datetime.now(UTC)

        # Enqueue work across ALL 4 VPS boards (including 2 ordered commands for disconnected vps-2).
        for bid in ("vps-1", "vps-3", "vps-4"):
            worker.enqueue(bid, "T-ok", "thread.create", {"title": f"Healthy {bid}", "status": "open"}, expected_rev=0, request_id=f"{bid}-1", now=t0)
        d_down_1 = worker.enqueue("vps-2", "T-down", "thread.create", {"title": "Queued while down", "status": "open"}, expected_rev=0, request_id="down-1", now=t0)
        d_down_2 = worker.enqueue("vps-2", "T-down", "thread.send", {"text": "Second ordered command"}, expected_rev=1, request_id="down-2", now=t0)

        # Drain all targets concurrently: healthy vps-1, vps-3, vps-4 settle immediately with ZERO stall!
        started = time.monotonic()
        drained = worker.drain_once(now=t0)
        elapsed = time.monotonic() - started
        assert elapsed < 3.0
        for bid in ("vps-1", "vps-3", "vps-4"):
            assert drained[bid][0]["outcome"] == "acked"
            assert nodes[bid][0].get_thread("T-ok") is not None

        # Disconnected vps-2 backs off head-of-line; second command strictly waits behind it.
        assert drained["vps-2"][0]["outcome"] == "retry"
        assert master_db.get_outbox_item(d_down_1["delivery_id"])["attempts"] == 1
        assert master_db.get_outbox_item(d_down_2["delivery_id"])["outcome"] == "pending"
        assert master_db.get_outbox_item(d_down_2["delivery_id"])["attempts"] == 0

        # Before backoff expires (t0 + 1s), vps-2 stays in backoff without hammering.
        still_backed = worker.deliver_target_once("vps-2", now=t0 + timedelta(seconds=1))
        assert still_backed is not None and still_backed["outcome"] == "backoff"

        # Exponential backoff doubles on 2nd failure (t0 + 2s -> next backoff = 4s).
        second_fail = worker.deliver_target_once("vps-2", now=t0 + timedelta(seconds=2))
        assert second_fail is not None and second_fail["outcome"] == "retry"
        assert second_fail["attempts"] == 2
        assert second_fail["receipt"]["backoff_s"] == pytest.approx(4.0)

        # Mirroring also never stalls healthy peers when vps-2 is disconnected.
        sync_res = mirror.sync_all()
        assert sync_res["vps-1"]["ok"] is True
        assert sync_res["vps-3"]["ok"] is True
        assert sync_res["vps-4"]["ok"] is True
        assert sync_res["vps-2"]["ok"] is False
        assert mirror.peer_health("vps-2")["healthy"] is False

        # Reconnect vps-2 on the same database and advance past exponential backoff (t0 + 7s).
        restarted_srv = federation_http.start_server(
            "127.0.0.1",
            vps2_port,
            board_id="vps-2",
            repository=vps2_repo,
            key_store=FederationKeyStore(vps2_repo),
            enforce_start_time=False,
        )
        restarted_srv.key_store.register(kid, "master", pub, role="master")
        recovered = worker.drain_target("vps-2", now=t0 + timedelta(seconds=7))
        assert [x["outcome"] for x in recovered] == ["acked", "acked"]
        assert vps2_repo.get_thread("T-down")[1] == 2
        assert len(vps2_repo.read_thread_messages("T-down")) == 1
        assert mirror.sync_peer("vps-2")["ok"] is True
        assert master_db.get_remote_thread("vps-2", "T-down")["rev"] == 2
    finally:
        for bid, (_, srv, _) in nodes.items():
            if bid != "vps-2":
                srv.shutdown()
                srv.server_close()
        if restarted_srv is not None:
            restarted_srv.shutdown()
            restarted_srv.server_close()


def test_fault_injection_crash_after_commit_before_ack_replays_idempotently(tmp_path):
    kid, priv, pub = generate_keypair(issuer="master")
    master_db = SqliteBoardStore(tmp_path / "master.db")
    drop_once = {"armed": True, "dropped": 0}

    def crash_before_ack(handler: federation_http.RemoteFederationHandler, receipt: dict[str, Any], replayed: bool) -> None:
        if drop_once["armed"] and receipt.get("op") == "thread.send" and not replayed:
            drop_once["armed"] = False
            drop_once["dropped"] += 1
            # Simulate real crash AFTER SQLite commit and BEFORE HTTP 200 ACK reaches Master.
            handler.connection.close()
            raise ConnectionResetError("simulated crash after commit before ack")

    vps_db, vps_srv, _, url = _start_vps_node(tmp_path, "vps-crash", kid, pub, post_commit_hook=crash_before_ack)
    try:
        peers = {"vps-crash": PeerTarget(board_id="vps-crash", carrier="direct", url=url, key_id=kid, private_key_b64=priv)}
        worker = OutboxWorker(master_db, peers, base_backoff_s=1.0)
        t0 = datetime.now(UTC)

        worker.enqueue("vps-crash", "T-crash", "thread.create", {"title": "Crash test", "status": "open"}, expected_rev=0, request_id="create-1", now=t0)
        d_send = worker.enqueue("vps-crash", "T-crash", "thread.send", {"text": "Exactly once"}, expected_rev=1, request_id="send-once-1", now=t0)

        # First drain: create succeeds (rev=1), send commits on VPS then drops TCP socket before ACK!
        first_run = worker.drain_target("vps-crash", now=t0)
        assert [x["outcome"] for x in first_run] == ["acked", "retry"]
        assert drop_once["dropped"] == 1
        # Confirm VPS ALREADY committed rev=2 and the message durably before crashing!
        assert vps_db.get_thread("T-crash")[1] == 2
        committed_msgs = vps_db.read_thread_messages("T-crash")
        assert len(committed_msgs) == 1
        first_msg_id = committed_msgs[0]["id"]

        # Master retries exact same outbox delivery (same request_id, expected_rev=1) after backoff:
        # VPS must replay the committed receipt with ZERO duplicate message and ZERO false 409 conflict!
        retry_res = worker.deliver_target_once("vps-crash", now=t0 + timedelta(seconds=2))
        assert retry_res is not None
        assert retry_res["outcome"] == "acked"
        assert retry_res["replayed"] is True
        assert retry_res["receipt"]["rev"] == 2
        assert retry_res["receipt"]["message_id"] == first_msg_id

        # Still strictly ONE message on VPS (no duplicate side effect) and Master outbox is acked!
        assert len(vps_db.read_thread_messages("T-crash")) == 1
        out_row = master_db.get_outbox_item(d_send["delivery_id"])
        assert out_row is not None and out_row["outcome"] == "acked" and out_row["attempts"] == 2
    finally:
        vps_srv.shutdown()
        vps_srv.server_close()


def test_fault_injection_stale_expected_rev_rejected_and_expired_command_dropped(tmp_path):
    kid, priv, pub = generate_keypair(issuer="master")
    master_db = SqliteBoardStore(tmp_path / "master.db")
    vps_db, vps_srv, _, url = _start_vps_node(tmp_path, "vps-cas", kid, pub)
    try:
        peers = {"vps-cas": PeerTarget(board_id="vps-cas", carrier="direct", url=url, key_id=kid, private_key_b64=priv)}
        worker = OutboxWorker(master_db, peers)
        t0 = datetime.now(UTC)

        # Create thread (rev=1) and advance it locally on VPS to rev=3.
        assert vps_db.put_thread("T-cas", {"id": "T-cas", "title": "v1", "status": "open"}, 0) == 1
        assert vps_db.put_thread("T-cas", {"id": "T-cas", "title": "v2", "status": "open"}, 1) == 2
        assert vps_db.put_thread("T-cas", {"id": "T-cas", "title": "v3", "status": "open"}, 2) == 3

        # 1) Stale expected_rev=1 command -> rejected with 409 revision_conflict (terminal, unblocks queue).
        stale = worker.enqueue("vps-cas", "T-cas", "thread.update", {"title": "stale overwrite"}, expected_rev=1, request_id="cas-stale", now=t0)
        # 2) Expired command -> marked expired without executing on VPS.
        expired = worker.enqueue(
            "vps-cas", "T-cas", "thread.update", {"title": "too late"}, expected_rev=3, request_id="cas-expired",
            expires_at=(t0 - timedelta(seconds=5)).isoformat().replace("+00:00", "Z"), now=t0,
        )
        # 3) Fresh valid expected_rev=3 command -> succeeds (rev=4)!
        valid = worker.enqueue("vps-cas", "T-cas", "thread.update", {"title": "v4 clean"}, expected_rev=3, request_id="cas-valid", now=t0)

        results = worker.drain_target("vps-cas", now=t0)
        assert [r["outcome"] for r in results] == ["conflict", "expired", "acked"]

        stale_row = master_db.get_outbox_item(stale["delivery_id"])
        assert stale_row is not None and stale_row["receipt"]["error"] == "revision_conflict"
        assert stale_row["receipt"]["expected_rev"] == 1 and stale_row["receipt"]["actual_rev"] == 3

        expired_row = master_db.get_outbox_item(expired["delivery_id"])
        assert expired_row is not None and expired_row["outcome"] == "expired"

        valid_row = master_db.get_outbox_item(valid["delivery_id"])
        assert valid_row is not None and valid_row["outcome"] == "acked" and valid_row["receipt"]["rev"] == 4

        final_body, final_rev = vps_db.get_thread("T-cas")
        assert final_rev == 4 and final_body["title"] == "v4 clean"
    finally:
        vps_srv.shutdown()
        vps_srv.server_close()


def test_federation_runtime_lifecycle_and_deletion_propagation(tmp_path):
    kid, priv, pub = generate_keypair(issuer="master")
    master_db = SqliteBoardStore(tmp_path / "master.db")
    node_db = SqliteBoardStore(tmp_path / "node-del.db")
    node_cfg = federation.load_config({
        "enabled": True,
        "role": "node",
        "board_id": "vps-del",
        "remote_host": "127.0.0.1",
        "remote_port": 0,
        "trusted_keys": [{"key_id": kid, "issuer_board": "master", "public_key_b64": pub, "role": "master"}],
        "quota_digest": {"enabled": True, "interval_s": 60.0},
    })
    # Start node runtime with ephemeral port (serves_remote requires remote_port > 0, so bind via start_server).
    srv = federation_http.start_server(
        "127.0.0.1", 0, board_id="vps-del", repository=node_db,
        key_store=FederationKeyStore(node_db), enforce_start_time=False,
    )
    srv.key_store.register(kid, "master", pub, role="master")
    url = f"http://127.0.0.1:{srv.server_address[1]}"
    rt = federation.FederationRuntime(node_cfg, node_db)
    rt.start()
    try:
        peers = {"vps-del": PeerTarget(board_id="vps-del", carrier="direct", url=url, key_id=kid, private_key_b64=priv)}
        worker = OutboxWorker(master_db, peers)
        mirror = FleetMirror(master_db, peers)

        worker.enqueue("vps-del", "T-del", "thread.create", {"title": "Ephemeral", "status": "open"}, expected_rev=0, request_id="del-1")
        assert [x["outcome"] for x in worker.drain_target("vps-del")] == ["acked"]
        assert mirror.sync_peer("vps-del")["upserted"] == 1
        assert master_db.get_remote_thread("vps-del", "T-del") is not None

        # Delete thread on VPS and mirror deletion to Master remote_threads.
        worker.enqueue("vps-del", "T-del", "thread.delete", {}, expected_rev=1, request_id="del-2")
        assert [x["outcome"] for x in worker.drain_target("vps-del")] == ["acked"]
        sync_after_del = mirror.sync_peer("vps-del")
        assert sync_after_del["ok"] is True and sync_after_del["deleted"] == 1
        assert master_db.get_remote_thread("vps-del", "T-del") is None
    finally:
        rt.stop()
        srv.shutdown()
        srv.server_close()


def test_fault_injection_gateway_crash_before_ack_replays_idempotently(tmp_path):
    kid, priv, pub = generate_keypair(issuer="master")
    master_db = SqliteBoardStore(tmp_path / "master.db")
    drop_once = {"armed": True}

    def drop_after_commit(handler: federation_http.RemoteFederationHandler, receipt: dict[str, Any], replayed: bool) -> None:
        if drop_once["armed"] and receipt.get("op") == "thread.send" and not replayed:
            drop_once["armed"] = False
            handler.connection.close()
            raise ConnectionResetError("simulated crash after commit on gateway delivery")

    vps_db, vps_srv, _, vps_url = _start_vps_node(
        tmp_path, "vps-gw-crash", kid, pub, gateway_auth_token="gw-tok", post_commit_hook=drop_after_commit,
    )
    gw_srv = _GatewayRelayServer(
        {"board:vps-gw-crash": vps_url},
        expected_token="master-tok",
        downstream_token="gw-tok",
        async_mode=False,
    )
    threading.Thread(target=gw_srv.serve_forever, daemon=True).start()
    gw_url = f"http://127.0.0.1:{gw_srv.server_address[1]}"
    try:
        peers = {
            "vps-gw-crash": PeerTarget(
                board_id="vps-gw-crash",
                carrier="cogit_gateway",
                gateway_url=gw_url,
                gateway_token="master-tok",
                recipient_id="board:vps-gw-crash",
                key_id=kid,
                private_key_b64=priv,
            ),
        }
        worker = OutboxWorker(master_db, peers, base_backoff_s=1.0)
        t0 = datetime.now(UTC)

        worker.enqueue("vps-gw-crash", "T-gwc", "thread.create", {"title": "GW crash", "status": "open"}, expected_rev=0, request_id="gwc-1", now=t0)
        d_send = worker.enqueue("vps-gw-crash", "T-gwc", "thread.send", {"text": "Idempotent via gateway"}, expected_rev=1, request_id="gwc-2", now=t0)

        first = worker.drain_target("vps-gw-crash", now=t0)
        assert [r["outcome"] for r in first] == ["acked", "retry"]
        assert len(vps_db.read_thread_messages("T-gwc")) == 1

        second = worker.deliver_target_once("vps-gw-crash", now=t0 + timedelta(seconds=2))
        assert second is not None and second["outcome"] == "acked" and second["replayed"] is True
        assert len(vps_db.read_thread_messages("T-gwc")) == 1
        assert master_db.get_outbox_item(d_send["delivery_id"])["outcome"] == "acked"
    finally:
        gw_srv.shutdown()
        gw_srv.server_close()
        vps_srv.shutdown()
        vps_srv.server_close()

