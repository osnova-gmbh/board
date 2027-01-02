"""Regression tests for Cogit Messaging Gateway alignment:
- Promotion of CogitGatewayTransport (carrier: "cogit_gateway") + deploy/vps/ templates
- 7 interactive/mobile Ed25519-authenticated Gateway receiver operations in board/federation_http.py
- Strict owner-only RBAC on board.permission.decide
"""
from __future__ import annotations

import copy
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
from typing import Any
from unittest import mock
from urllib.parse import urlsplit

import pytest

_TMP_BOARD_DATA = Path(tempfile.mkdtemp(prefix="board-fed-gw-ops-"))
os.environ["BOARD_DATA"] = str(_TMP_BOARD_DATA)
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
for _mod in [k for k in sys.modules if k == "board" or k.startswith("board.")]:
    del sys.modules[_mod]

from board import federation_hpke as hpke
from board import config, federation, federation_http, store, super_agent, threadcontrol
from board.db import SqliteBoardStore, canonical
from board.federation_crypto import FederationKeyStore, generate_keypair, sign_envelope
from board.federation_transport import (
    CogitGatewayTransport,
    PRIMARY_VPS_CARRIER,
    PeerTarget,
)

_HPKE_PRIVATE, _HPKE_PUBLIC = hpke.generate_keys()


class _RelayServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, routes: dict[str, str], *, expected_token: str = "", downstream_token: str = "") -> None:
        self.routes = dict(routes)
        self.expected_token = expected_token
        self.downstream_token = downstream_token
        self.operations: list[str] = []
        super().__init__(("127.0.0.1", 0), _RelayHandler)


class _RelayHandler(BaseHTTPRequestHandler):
    server: _RelayServer  # type: ignore[assignment]

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _reply(self, code: int, body: dict[str, Any]) -> None:
        raw = json.dumps(body).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self) -> None:
        if self.server.expected_token and self.headers.get("Authorization") != f"Bearer {self.server.expected_token}":
            self._reply(401, {"error": "unauthorized"})
            return
        if not self.path.endswith("/message:send"):
            self._reply(404, {"error": "not_found"})
            return
        size = int(self.headers.get("Content-Length", "0"))
        msg = json.loads(self.rfile.read(size))["message"]
        mid = msg["messageId"]
        part = msg["parts"][0]["data"]
        recipient_id = self.path.split("/")[2]
        gw_msg = {
            "recipient_id": recipient_id,
            "operation": part["operation"],
            "idempotency_key": mid,
            "payload": json.loads(part["input"]["packet"]),
        }
        self.server.operations.append(str(gw_msg["operation"]))
        target_url = self.server.routes.get(recipient_id)
        if not target_url:
            self._reply(404, {"error": "unknown recipient"})
            return
        parsed = urlsplit(target_url)
        conn = http.client.HTTPConnection(parsed.hostname or "127.0.0.1", parsed.port or 80, timeout=5)
        try:
            body = canonical(gw_msg).encode("utf-8")
            headers = {"Content-Type": "application/json", "Content-Length": str(len(body))}
            if self.server.downstream_token:
                headers["Authorization"] = f"Bearer {self.server.downstream_token}"
            conn.request("POST", "/remote/v1/gateway/deliver", body=body, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            code = int(resp.status)
            data = json.loads(raw.decode("utf-8")) if raw else {}
        finally:
            conn.close()
        if code == 200:
            task = {
                "id": mid,
                "status": {"state": "TASK_STATE_COMPLETED"},
                "artifacts": [{"parts": [{"data": {"boardResult": canonical(data)}}]}],
            }
            self._reply(200, {"task": task})
        else:
            self._reply(code, data)


# ---- Item 1: Carrier promotion & deploy/vps/ templates -----------------------------------------------------------

def test_load_config_promotes_cogit_gateway_when_gateway_url_is_set_and_keeps_direct_compat(tmp_path):
    _, peer_priv, peer_pub = generate_keypair(issuer="vps-gw")
    del peer_priv
    creds_path = tmp_path / "federation-keys.json"
    federation.save_runtime_credentials(
        {"peers": {"vps-gw": {"private_key_b64": "a" * 43, "gateway_token": "jwt-tok"}}},
        path=creds_path,
    )
    cfg = federation.load_config(
        {
            "mode": "master",
            "board_id": "board-main",
            "peers": {
                "vps-gw": {
                    "gateway_url": "https://board-1.example.ts.net:8443",
                    "peer_public_key_b64": peer_pub,
                    "key_id": "board-main.11111111",
                },
                "vps-direct": {
                    "url": "https://board-2.example.ts.net:7825",
                    "peer_public_key_b64": peer_pub,
                    "key_id": "board-main.11111111",
                },
                "vps-gw-no-key": {
                    "gateway_url": "https://board-3.example.ts.net:8443",
                    "require_signed_receipts": False,  # gateway never allows unsigned receipts
                },
            },
        },
        credentials_path=creds_path,
    )
    assert PRIMARY_VPS_CARRIER == "cogit_gateway"
    assert cfg.peers["vps-gw"].carrier == "cogit_gateway"
    assert cfg.peers["vps-gw"].gateway_token == "jwt-tok"
    assert cfg.peers["vps-direct"].carrier == "direct"
    assert "vps-gw-no-key" not in cfg.peers


def test_deploy_vps_cogit_messaging_templates_and_docs():
    service_path = ROOT / "deploy" / "vps" / "cogit-messaging.service"
    example_path = ROOT / "deploy" / "vps" / "federation-gateway.example.json"
    settings_example_path = ROOT / "board-settings.example.json"
    vps_docs_path = ROOT / "docs" / "vps.md"

    service_text = service_path.read_text(encoding="utf-8")
    for required in (
        "[Unit]",
        "[Service]",
        "[Install]",
        "ExecStart=/usr/local/bin/cogit-messaging -config /etc/cogit-messaging/config.json",
        "NoNewPrivileges=true",
        "ProtectSystem=strict",
        "ProtectHome=true",
    ):
        assert required in service_text

    example_doc = json.loads(example_path.read_text(encoding="utf-8"))
    fed = example_doc["federation"]
    peer = fed["peers"]["board-1"]
    assert peer["carrier"] == "cogit_gateway"
    assert peer["gateway_url"].startswith("https://")
    assert peer["peer_public_key_b64"]
    assert peer["require_signed_receipts"] is True
    assert example_doc["_runtime_credentials_mode"] == "0600"
    assert "federation-keys.json" in example_doc["_runtime_credentials_path"]
    assert set(example_doc["gateway_operations"]) == set(federation_http.GATEWAY_OPERATIONS)

    settings_example = json.loads(settings_example_path.read_text(encoding="utf-8"))
    assert settings_example["federation"]["mode"] == "off"
    assert settings_example["federation"]["enabled"] is False
    assert "cogit_gateway" in settings_example["_federation"]

    vps_docs = vps_docs_path.read_text(encoding="utf-8")
    for token in (
        "cogit_gateway",
        "deploy/vps/cogit-messaging.service",
        "deploy/vps/federation-gateway.example.json",
        "federation-keys.json",
        "0600",
    ):
        assert token in vps_docs


# ---- Item 2: All 7 new interactive/mobile Gateway operations -----------------------------------------------------

@pytest.fixture()
def gateway_harness(tmp_path):
    """Real RemoteFederationServer + real A2A relay + Ed25519 keys for peer/manager/master/owner roles."""
    _, node_priv, node_pub = generate_keypair(issuer="vps-android")
    role_keys: dict[str, tuple[str, str, str]] = {}
    repo = SqliteBoardStore(tmp_path / "vps-android.db")
    ks = FederationKeyStore(repo)
    for role in ("peer", "manager", "master", "owner"):
        kid, priv, pub = generate_keypair(issuer=f"caller-{role}")
        ks.register(kid, f"caller-{role}", pub, role=role)
        role_keys[role] = (kid, priv, pub)

    srv = federation_http.start_server(
        "127.0.0.1",
        0, hpke_private_key=_HPKE_PRIVATE,
        board_id="vps-android",
        repository=repo,
        key_store=ks,
        node_private_key_b64=node_priv,
        gateway_auth_token="gw-backend-tok",
        enforce_start_time=False,
    )
    vps_url = f"http://127.0.0.1:{srv.server_address[1]}"
    relay = _RelayServer(
        {"board:vps-android": vps_url},
        expected_token="client-gw-tok",
        downstream_token="gw-backend-tok",
    )
    threading.Thread(target=relay.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    gw_url = f"http://127.0.0.1:{relay.server_address[1]}"
    transport = CogitGatewayTransport(async_poll_attempts=0)

    def target_for(role: str) -> PeerTarget:
        kid, priv, _ = role_keys[role]
        return PeerTarget(
            hpke_public_key=_HPKE_PUBLIC,
            board_id="vps-android",
            carrier="cogit_gateway",
            gateway_url=gw_url,
            gateway_token="client-gw-tok",
            recipient_id="board:vps-android",
            peer_public_key_b64=node_pub,
            key_id=kid,
            private_key_b64=priv,
        )

    saved_state = copy.deepcopy(store.state)
    try:
        yield {
            "tmp_path": tmp_path,
            "srv": srv,
            "relay": relay,
            "vps_url": vps_url,
            "gw_url": gw_url,
            "transport": transport,
            "target_for": target_for,
            "role_keys": role_keys,
        }
    finally:
        with store.lock:
            store.state.clear()
            store.state.update(saved_state)
        relay.shutdown()
        relay.server_close()
        srv.shutdown()
        srv.server_close()


def test_gateway_state_snapshot_engines_super_feed_and_stats_summary(gateway_harness):
    transport: CogitGatewayTransport = gateway_harness["transport"]
    peer_target = gateway_harness["target_for"]("peer")

    with store.lock:
        store.state["threads"] = {
            "ORCH": {"id": "ORCH", "title": "Orchestrator", "status": "need", "run": "idle"},
            "T1": {"id": "T1", "title": "Active build", "status": "working", "run": "running", "updated": "2026-12-30T10:00:00Z"},
            "T2": {"id": "T2", "title": "Done task", "status": "done", "run": "idle", "updated": "2026-12-30T09:00:00Z"},
        }
        store.state["messages"] = []
        store.state["permissions"] = []

    # 1) board.state.snapshot (full, lazy, tab, single thread, invalid tab, missing thread)
    code, snap = transport.invoke_operation(
        peer_target,
        operation="board.state.snapshot",
        inner_envelope={"op": "state.snapshot", "lazy": True},
    )
    assert code == 200
    assert snap["board_id"] == "vps-android"
    assert snap["tabs"]["working"] == 1
    assert snap["tabs"]["done"] == 1
    assert snap["tabs"]["all"] == 2
    assert "T1" in snap["state"]["threads"]
    assert "T2" not in snap["state"]["threads"]  # lazy omits done threads

    code_tab, snap_done = transport.invoke_operation(
        peer_target,
        operation="board.state.snapshot",
        inner_envelope={"op": "state.snapshot", "tab": "done"},
    )
    assert code_tab == 200
    assert "T2" in snap_done["state"]["threads"]

    code_404, err_404 = transport.invoke_operation(
        peer_target,
        operation="board.state.snapshot",
        inner_envelope={"op": "state.snapshot", "thread_id": "NOPE"},
    )
    assert code_404 == 404 and "not found" in err_404["error"]

    code_400, _ = transport.invoke_operation(
        peer_target,
        operation="board.state.snapshot",
        inner_envelope={"op": "state.snapshot", "tab": "invalid-tab"},
    )
    assert code_400 == 400

    # 2) board.engines.list
    code_eng, eng = transport.invoke_operation(
        peer_target,
        operation="board.engines.list",
        inner_envelope={"op": "engines.list"},
    )
    assert code_eng == 200
    assert eng["board_id"] == "vps-android"
    assert isinstance(eng["default"], str) and eng["default"]
    assert isinstance(eng["engines"], list) and len(eng["engines"]) >= 1
    assert all("name" in row and "missing" in row for row in eng["engines"])

    # 3) board.super.feed
    super_agent.set_mode("shadow", actor="user")
    code_sf, sf = transport.invoke_operation(
        peer_target,
        operation="board.super.feed",
        inner_envelope={"op": "super.feed", "limit": 10, "include_counterfactuals": True},
    )
    assert code_sf == 200
    assert sf["mode"] == "shadow"
    assert isinstance(sf["feed"], list)
    assert "summary" in sf

    code_sf_bad, _ = transport.invoke_operation(
        peer_target,
        operation="board.super.feed",
        inner_envelope={"op": "super.feed", "tier": 9},
    )
    assert code_sf_bad == 400

    # 4) board.stats.summary
    code_st, st = transport.invoke_operation(
        peer_target,
        operation="board.stats.summary",
        inner_envelope={"op": "stats.summary", "period": "week", "by": "engine"},
    )
    assert code_st == 200
    assert st["period"] == "week"
    assert st["by"] == "engine"
    assert "metrics" in st["stats"] and "usage" in st["stats"]

    code_st_bad, _ = transport.invoke_operation(
        peer_target,
        operation="board.stats.summary",
        inner_envelope={"op": "stats.summary", "period": "decade"},
    )
    assert code_st_bad == 400


def test_gateway_folders_list_and_scoped_browse(gateway_harness):
    tmp_path: Path = gateway_harness["tmp_path"]
    transport: CogitGatewayTransport = gateway_harness["transport"]
    peer_target = gateway_harness["target_for"]("peer")

    work_root = tmp_path / "work"
    repo_a = work_root / "repo-a"
    repo_a.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()

    with store.lock:
        store.state["threads"] = {"ORCH": {"id": "ORCH", "title": "Orchestrator"}}
        store.state["messages"] = []
        store.state["permissions"] = []

    with mock.patch.object(config, "settings", return_value={"codex_dirs": [str(work_root)]}):
        code, res = transport.invoke_operation(
            peer_target,
            operation="board.folders.list",
            inner_envelope={"op": "folders.list"},
        )
        assert code == 200
        assert res["folders"] == [str(work_root)]
        assert res["default"] == str(work_root)

        code_b, browsed = transport.invoke_operation(
            peer_target,
            operation="board.folders.list",
            inner_envelope={"op": "folders.list", "browse": str(work_root)},
        )
        assert code_b == 200
        assert browsed["browse"] == str(work_root.resolve())
        assert [e["name"] for e in browsed["entries"]] == ["repo-a"]

        code_out, err_out = transport.invoke_operation(
            peer_target,
            operation="board.folders.list",
            inner_envelope={"op": "folders.list", "browse": str(outside)},
        )
        assert code_out == 403 and "outside" in err_out["error"]

        code_trav, _ = transport.invoke_operation(
            peer_target,
            operation="board.folders.list",
            inner_envelope={"op": "folders.list", "browse": str(work_root / ".." / "outside")},
        )
        assert code_trav == 403


def test_gateway_permission_decide_enforces_owner_only_and_updates_card(gateway_harness):
    transport: CogitGatewayTransport = gateway_harness["transport"]
    pending_dir = gateway_harness["tmp_path"] / "pending"
    decisions_dir = gateway_harness["tmp_path"] / "decisions"
    pending_dir.mkdir()
    decisions_dir.mkdir()

    def _seed_card(pid: str = "perm-1") -> None:
        with store.lock:
            store.state["threads"] = {"T1": {"id": "T1", "title": "Task", "status": "need", "run": "idle"}}
            store.state["permissions"] = [
                {
                    "id": pid,
                    "thread": "T1",
                    "tool": "Bash",
                    "input": {"command": "git push origin feat"},
                    "state": "waiting",
                    "at": "2026-12-30T10:00:00Z",
                }
            ]
        (pending_dir / f"{pid}.json").write_text("{}", encoding="utf-8")

    _seed_card("perm-1")

    with mock.patch.multiple(config, PENDING=pending_dir, DECISIONS=decisions_dir), \
            mock.patch.object(store, "save_and_push"):
        # Non-owner roles (peer, manager, AND master) MUST be refused with 403!
        for non_owner_role in ("peer", "manager", "master"):
            code, body = transport.invoke_operation(
                gateway_harness["target_for"](non_owner_role),
                operation="board.permission.decide",
                inner_envelope={"op": "permission.decide", "id": "perm-1", "allow": True},
            )
            assert code == 403, f"expected 403 for role={non_owner_role}, got {code}: {body}"
            assert store.state["permissions"][0]["state"] == "waiting"

        # Untrusted/agent principal issuer MUST also be refused even if role were spoofed!
        owner_target = gateway_harness["target_for"]("owner")
        for bad_issuer in ("peer", "agent", "relay", "local"):
            fake_agent_key = mock.Mock(role="owner", principal=mock.Mock(issuer=bad_issuer, id=f"{bad_issuer}:T9"))
            handler_cls = federation_http.RemoteFederationHandler
            dummy = mock.Mock(server=gateway_harness["srv"])
            code_ag, body_ag = handler_cls._gateway_permission_decide(
                dummy, fake_agent_key, {"op": "permission.decide", "id": "perm-1", "allow": True}
            )
            assert code_ag == 403 and "owner-role" in body_ag["error"]

        # Malformed allow (missing / non-bool) fails closed with 400
        code_bad, _ = transport.invoke_operation(
            owner_target,
            operation="board.permission.decide",
            inner_envelope={"op": "permission.decide", "id": "perm-1", "allow": "yes"},
        )
        assert code_bad == 400
        assert store.state["permissions"][0]["state"] == "waiting"

        # Owner-role signed request succeeds and signs receipt
        code_ok, receipt = transport.invoke_operation(
            owner_target,
            operation="board.permission.decide",
            inner_envelope={"op": "permission.decide", "id": "perm-1", "allow": True, "message": "approved"},
        )
        assert code_ok == 200
        assert receipt["ok"] is True
        assert receipt["state"] == "allowed"
        assert store.state["permissions"][0]["state"] == "allowed"
        assert not (pending_dir / "perm-1.json").exists()
        assert (decisions_dir / "perm-1.json").is_file()

        # Re-deciding an already-answered card returns 409 conflict
        code_dup, err_dup = transport.invoke_operation(
            owner_target,
            operation="board.permission.decide",
            inner_envelope={"op": "permission.decide", "id": "perm-1", "allow": False},
        )
        assert code_dup == 409 and "already answered" in err_dup["error"]


def test_gateway_thread_stop_rbac_and_force_flag(gateway_harness):
    transport: CogitGatewayTransport = gateway_harness["transport"]
    peer_target = gateway_harness["target_for"]("peer")
    master_target = gateway_harness["target_for"]("master")
    owner_target = gateway_harness["target_for"]("owner")

    with store.lock:
        store.state["threads"] = {
            "T7": {"id": "T7", "title": "Running job", "status": "working", "run": "running"},
        }
        store.state["messages"] = []
        store.state["permissions"] = []

    with mock.patch.object(store, "save_and_push"):
        # Read-only peer cannot stop threads
        code_peer, _ = transport.invoke_operation(
            peer_target,
            operation="board.thread.stop",
            inner_envelope={"op": "thread.stop", "thread_id": "T7", "force": True},
        )
        assert code_peer == 403

        # Unknown thread -> 404
        code_missing, _ = transport.invoke_operation(
            master_target,
            operation="board.thread.stop",
            inner_envelope={"op": "thread.stop", "thread_id": "NOPE", "force": True},
        )
        assert code_missing == 404

        # force: true forwards directly to threadcontrol.stop_one(..., force=True)
        with mock.patch.object(
            threadcontrol,
            "stop_one",
            return_value={"stopped": True, "dropped": 1, "hold": {"by": "user", "stop": True}},
        ) as stop_mock:
            code_ok, receipt = transport.invoke_operation(
                owner_target,
                operation="board.thread.stop",
                inner_envelope={"op": "thread.stop", "thread_id": "T7", "force": True, "why": "urgent stop"},
            )
            assert code_ok == 200
            assert receipt["ok"] is True
            assert receipt["thread_id"] == "T7"
            assert receipt["force"] is True
            assert receipt["stopped"] is True
            stop_mock.assert_called_once_with("T7", "urgent stop", "user", force=True)


def test_gateway_new_ops_preserve_operation_binding_and_replay_protection(gateway_harness):
    kid, priv, _ = gateway_harness["role_keys"]["owner"]
    vps_url = gateway_harness["vps_url"]
    parsed = urlsplit(vps_url)

    def _deliver(body_dict: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        body = canonical(body_dict).encode("utf-8")
        conn = http.client.HTTPConnection(parsed.hostname or "127.0.0.1", parsed.port or 80, timeout=5)
        try:
            conn.request(
                "POST",
                "/remote/v1/gateway/deliver",
                body=body,
                headers={
                    "Content-Type": "application/json",
                    "Content-Length": str(len(body)),
                    "Authorization": "Bearer gw-backend-tok",
                },
            )
            resp = conn.getresponse()
            return int(resp.status), json.loads(resp.read().decode("utf-8"))
        finally:
            conn.close()

    packet = sign_envelope(
        priv,
        kid,
        "vps-android",
        hpke.request(_HPKE_PUBLIC, priv, "vps-android", {"op": "engines.list"}),
        operation="board.engines.list",
        recipient_id="board:vps-android",
        idempotency_key="eng-replay-1",
    )
    gw_body = {
        "operation": "board.engines.list",
        "recipient_id": "board:vps-android",
        "idempotency_key": "eng-replay-1",
        "payload": packet,
    }
    # First delivery succeeds
    code1, data1 = _deliver(gw_body)
    context = canonical(["gateway", "board:vps-android", "board.engines.list", "eng-replay-1"])
    assert code1 == 200 and hpke.unseal(hpke.reply_key(priv), data1, context)["status"] == "delivered"

    # Replaying exact same signed packet fails closed with 401
    code2, data2 = _deliver(gw_body)
    assert code2 == 401 and "replay" in data2["error"]

    # Swapping outer operation fails signature binding with 401
    swapped = {**gw_body, "operation": "board.folders.list"}
    code3, data3 = _deliver(swapped)
    assert code3 == 401 and "mismatch" in data3["error"]

    # Inner op mismatch (signed with wrong inner op) fails closed with 400
    bad_inner = sign_envelope(
        priv,
        kid,
        "vps-android",
        hpke.request(_HPKE_PUBLIC, priv, "vps-android", {"op": "folders.list"}),
        operation="board.engines.list",
        recipient_id="board:vps-android",
        idempotency_key="eng-mismatch-1",
    )
    code4, data4 = _deliver({
        "operation": "board.engines.list",
        "recipient_id": "board:vps-android",
        "idempotency_key": "eng-mismatch-1",
        "payload": bad_inner,
    })
    assert code4 == 400 and "disagrees" in data4["error"]
