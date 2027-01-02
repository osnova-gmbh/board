"""Federation switched per board in Settings: a master places a thread on a node and lists the node's threads.

Two or three real boards on loopback. The master is this process (real SQLite, the real Settings route, the real page routes over
HTTP with the page's cookie, the production FederationRuntime started from its settings file and 0600 runtime keys).
Each peer runs Board in a separate process. The live runner case installs a fixture cloud engine before app.main().
Master uses the signed federation listener. The test also acts as a peer owner to accept a finished thread.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time

import pytest

_TMP_BOARD_DATA = Path(tempfile.mkdtemp(prefix="board-federation-fleet-test-"))
os.environ["BOARD_DATA"] = str(_TMP_BOARD_DATA)
for _mod in [k for k in sys.modules if k == "board" or k.startswith("board.")]:
    del sys.modules[_mod]
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from board import federation_hpke as hpke
from board import config, federation, runs, runsettings, store, web
from board.db import SqliteBoardStore
from board.federation_crypto import generate_keypair
from provider_environment import isolate_provider_discovery
import real_post

NODE = "node-a"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait(fn, timeout=30.0, step=0.1):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        got = fn()
        if got:
            return got
        time.sleep(step)
    return fn()


def _listening(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


def _start_node(data: Path, master_kid: str, master_pub: str, node_priv: str, node=NODE, *, live=False, entry="server.py"):
    """A whole board in its own process, switched to "node" in its settings file, its signing key in runtime/."""
    data.mkdir(parents=True)
    if node == "node-b" and not live:
        pr = {"repo": "example/project", "number": 12, "state": "MERGED", "notes": "internal"}
        _node_db(data).write_state({"threads": {"T9": {"id": "T9", "status": "done", "pr": pr}},
                                    "messages": [], "permissions": []})
    port, fed_port = _free_port(), _free_port()
    (data / "settings.json").write_text(json.dumps({
        "ci_watch": False, "settle_routine": False,
        "federation": {"mode": "node", "board_id": node, "remote_port": fed_port,
                       "trusted_keys": [{"key_id": master_kid, "issuer_board": "main", "public_key_b64": master_pub,
                                         "role": "master"}]},
    }), encoding="utf-8")
    (data / "policy.json").write_text(json.dumps({"preset": "strict"}), encoding="utf-8")
    (data / "runtime").mkdir()
    private, pin = hpke.generate_keys()
    (data / "runtime" / "federation-keys.json").write_text(json.dumps({"node_private_key_b64": node_priv, "hpke_private_key": private}),
                                                           encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith("BOARD_")}
    isolate_provider_discovery(env, data)
    env.update(BOARD_PORT=str(port), BOARD_DATA=str(data), BOARD_SETTINGS=str(data / "settings.json"),
               BOARD_AUTHORITY=str(data / "authority.md"), BOARD_SELF_UPDATE="0", BOARD_CLEANUP="0",
               BOARD_NO_BROWSER="1", BOARD_POLICY=str(data / "policy.json"), BOARD_SWEEP_AFTER_S="3600")
    log = (data / "stderr.log").open("wb")
    if live:
        entry = "tests/fixtures/federation_cloud.py"
        env["BOARD_SWEEP_AFTER_S"] = "0.1"
    proc = subprocess.Popen([sys.executable, "-I", entry], cwd=ROOT, env=env, stderr=log)

    def healthy():
        if proc.poll() is not None:
            raise AssertionError((data / "stderr.log").read_text(errors="replace"))
        try:
            with closing(HTTPConnection("127.0.0.1", port, timeout=1)) as conn:
                conn.request("GET", "/api/health")
                return conn.getresponse().status == 200 and _listening(fed_port)
        except (OSError, HTTPException):
            return False
    assert _wait(healthy, 60), (data / "stderr.log").read_text(errors="replace")
    return proc, log, fed_port, port, pin


def _node_db(data: Path) -> SqliteBoardStore:
    return SqliteBoardStore(data / "board.db")


@pytest.fixture()
def peer_ports():
    return {}


@pytest.fixture()
def fleet(tmp_path, monkeypatch, request, peer_ports):
    master = tmp_path / "master"
    master.mkdir()
    monkeypatch.setattr(config, "DATA", master)
    monkeypatch.setattr(config, "STATE_FILE", master / "state.json")
    monkeypatch.setattr(config, "SETTINGS_FILE", master / "settings.json")
    monkeypatch.setattr(store, "state", {"threads": {}, "messages": [], "permissions": []})
    monkeypatch.setattr(store, "background", False)
    store.board_store().write_state(store.state)
    mk, mpriv, mpub = generate_keypair(issuer="main")
    nodes = getattr(request, "param", [NODE])
    live = nodes == "live"
    if live:
        nodes = [NODE, "node-b"]
    running = []
    peers = {}
    post = real_post.poster(web)
    try:
        for node in nodes:
            _, node_priv, node_pub = generate_keypair(issuer=node)
            data = tmp_path / node
            proc, log, port, peer_ports[node], pin = _start_node(
                data, mk, mpub, node_priv, node, live=live, entry=getattr(request.module, "NODE_ENTRY", "server.py")
            )
            running.append((proc, log, data))
            peers[node] = {"hpke_public_key": pin, "url": f"http://127.0.0.1:{port}", "key_id": mk,
                           "peer_public_key_b64": node_pub, "timeout_s": 3}
        (master / "settings.json").write_text(json.dumps({"federation": {
            "board_id": "main", "outbox_interval_s": 0.2, "poll_interval_s": 0.3, "base_backoff_s": 0.2,
            "peers": peers,
        }}), encoding="utf-8")
        federation.save_runtime_credentials({"peers": {n: {"private_key_b64": mpriv} for n in nodes}})
        yield post, tmp_path / NODE
    finally:
        federation.stop_active()
        post.stop()
        if live:
            for _, _, data in running:
                (data / "end-trial").touch()
        for proc, log, _data in running:
            proc.terminate()
            proc.wait(timeout=10)
            log.close()
        for _, _, data in running:
            text = (data / "stderr.log").read_text(errors="replace")
            assert "Traceback" not in text, text


def _switch(post, mode):
    code, body = post("/api/settings", {"key": "federation.mode", "value": mode})
    assert code == 200, body
    item = next(i for g in body["groups"] for i in g["items"] if i["key"] == "federation.mode")
    assert item["value"] == mode
    return item


def _fleet_view(post):
    code, body, _ = post.request("/api/fleet/threads")
    assert code == 200
    return body


def test_federation_is_off_by_default_and_then_sends_nothing(fleet):
    post, node_data = fleet
    item = next(i for i in runsettings.describe()["groups"][0]["items"] if i["key"] == "federation.mode")
    assert item["value"] == "off" and item["options"] == ["off", "master", "node"]
    assert federation.active_runtime() is None
    assert _fleet_view(post) == {"role": "off", "nodes": [], "threads": []}

    code, body = post("/api/threads/place", {"board": NODE, "first_message": "write the report"})
    assert code == 409 and "off" in body["error"]
    assert store.board_store().list_outbox() == []                  # nothing waits to go out either
    time.sleep(1.0)
    assert [t for t in _node_db(node_data).read_state()["threads"] if t != "ORCH"] == []

    # on, then off again from Settings: the runtime stops at once and placing is refused again
    _switch(post, "master")
    assert federation.active_runtime() is not None
    _switch(post, "off")
    assert federation.active_runtime() is None
    code, _ = post("/api/threads/place", {"board": NODE, "first_message": "write the report"})
    assert code == 409
    assert store.board_store().list_outbox() == []
    assert json.loads(config.SETTINGS_FILE.read_text())["federation"]["mode"] == "off"


def test_placement_refuses_execution_overrides_before_delivery(fleet):
    post, node_data = fleet
    _switch(post, "master")
    runtime = federation.active_runtime()
    assert runtime is not None
    before = _node_db(node_data).read_state()["threads"]
    task = {"board": NODE, "first_message": "write a report"}
    for override in ({"engine": "claude"}, {"engine": "codex"}, {"cloud": True},
                     {"provider": "external"}, {"cloudProvider": "external"}, {"model": "other"}):
        code, reply = post("/api/threads/place", {**task, **override})
        assert code == 409 and "local inference" in reply["error"]
    with pytest.raises(federation.PlacementError, match="local inference"):
        federation.place_on_node(NODE, "report", task["first_message"], engine="claude")
    assert runtime.repository.list_outbox() == []
    assert _node_db(node_data).read_state()["threads"] == before


def test_master_places_a_thread_on_its_node_and_lists_it_with_its_place_and_mirror_age(fleet):
    post, node_data = fleet
    _switch(post, "master")
    rt = federation.active_runtime()
    assert rt is not None and rt.cfg.runs_master and not rt.cfg.serves_remote

    # only the page places a thread: another thread's agent is refused before anything is sent
    code, _ = post("/api/threads/place", {"board": NODE, "first_message": "x"}, agent="T5")
    assert code == 403
    # the page's cookie alone is not enough: the request must come from the owner's own browser (same-origin fetch)
    code, _, _ = post.request("/api/threads/place", {"board": NODE, "first_message": "x"},
                              headers={"Sec-Fetch-Site": "cross-site"})
    assert code == 403
    assert rt.repository.list_outbox() == []
    code, body = post("/api/threads/place", {"board": "node-z", "first_message": "x"})
    assert code == 409 and "node-z" in body["error"]

    code, placed = post("/api/threads/place", {"board": NODE, "first_message": "write the quarterly report"})
    assert code == 200, placed
    assert placed["board"] == NODE and placed["delivered"] is True and placed["outcomes"] == ["acked", "acked"]
    tid = placed["thread"]
    assert tid.startswith("main-")

    # Receipt confirms delivery. The peer must still wait for its owner.
    def on_node():
        state = _node_db(node_data).read_state()
        msgs = [m for m in state["messages"] if m.get("thread") == tid]
        return (state["threads"].get(tid), msgs) if msgs else None
    got = _wait(on_node, 15)
    assert got, "the placed thread never reached the node"
    thread, msgs = got
    assert thread["cloud"] is False and thread["createdByFederation"]
    assert thread["federationHeld"] is True
    assert len(msgs) == 1 and msgs[0]["federationHeld"] is True
    assert not msgs[0].get("federationReleasedBy")
    # the node drives it in a folder of its own, so its run can start there (the master's paths mean nothing there)
    assert thread["driver"] == "board" and thread["cwd"] and Path(thread["cwd"]).is_dir()
    assert msgs[0]["text"] == "write the quarterly report"
    assert msgs[0]["state"] == "queued" and msgs[0]["untrusted_remote"] is True

    # listed on the master, read-only, tagged with its board and the age of the master's copy
    view = _fleet_view(post)
    assert view["role"] == "master" and view["board"] == "main"
    node = next(n for n in view["nodes"] if n["board"] == NODE)
    assert node["healthy"] is True and node["mirror_age_s"] is not None and node["mirror_age_s"] < 30
    row = next(r for r in view["threads"] if r["thread"] == tid)
    assert row["board"] == NODE and row["title"] == "write the quarterly report"
    assert row["mirror_age_s"] is not None and row["mirror_age_s"] < 30
    assert tid not in store.state["threads"]                         # not a thread of the master's own
    assert not [r for r in view["threads"] if r["thread"].upper() == "ORCH"]   # the node's orchestrator is its own

    # the age is the master's last good copy of that node: a minute without one shows a minute-old mirror
    later = federation.fleet_view(now=datetime.now(UTC) + timedelta(seconds=60))
    assert next(r for r in later["threads"] if r["thread"] == tid)["mirror_age_s"] >= 60


def test_a_node_holds_a_local_run_for_a_click_and_refuses_the_orchestrator(fleet):
    post, node_data = fleet
    _switch(post, "master")
    rt = federation.active_runtime()
    assert rt is not None
    # a thread the master asks to run on the node's own machine: it is made, but its message waits for a click there
    rt.outbox.enqueue(NODE, "main-local1", "thread.create", {"title": "on that machine", "cloud": False},
                      expected_rev=0, request_id="local-create")
    rt.outbox.enqueue(NODE, "main-local1", "thread.send", {"text": "run the build here"}, expected_rev=1,
                      request_id="local-send")
    refused = rt.outbox.enqueue(NODE, "ORCH", "thread.send", {"text": "do this now"}, request_id="orch-send")

    def settled():
        rows = [rt.repository.get_outbox_item(d["delivery_id"]) for d in rt.repository.list_outbox(target_board=NODE)]
        return rows if all(r and r["outcome"] not in ("pending", "retry") for r in rows) else None
    rows = _wait(settled, 15)
    assert rows
    by_rid = {r["request_id"]: r for r in rows}
    assert by_rid["local-create"]["outcome"] == "acked" and by_rid["local-send"]["outcome"] == "acked"
    assert by_rid["orch-send"]["outcome"] == "rejected"
    assert (rt.repository.get_outbox_item(refused["delivery_id"]) or {})["outcome"] == "rejected"

    def held():
        state = _node_db(node_data).read_state()
        msg = next((m for m in state["messages"] if m.get("thread") == "main-local1"), None)
        return (state, msg) if msg and msg.get("federationHeld") else None
    got = _wait(held, 15)
    assert got, "the node did not hold the message for its owner's click"
    state, msg = got
    assert msg["state"] == "queued"
    assert state["threads"]["main-local1"]["cloud"] is False
    assert state["threads"]["main-local1"].get("run") != "running"
    assert not [m for m in state["messages"] if m.get("thread") == "ORCH" and "do this now" in str(m.get("text"))]


def test_master_lists_itself_first_with_local_counts_and_a_fleet_summary(fleet):
    post, _node_data = fleet
    with store.lock:
        store.state["threads"]["T1"] = {"id": "T1", "title": "local one", "status": "working", "run": "running"}
        store.state["threads"]["T2"] = {"id": "T2", "title": "local two", "status": "done"}
        store.state["threads"]["T3"] = {"id": "T3", "title": "local three", "status": "need"}
        store.state["threads"]["ORCH"] = {"id": "ORCH", "title": "orchestrator", "status": "working"}
    store.board_store().write_state(store.state)
    _switch(post, "master")
    rt = federation.active_runtime()
    assert rt is not None
    view = _wait(lambda: (lambda v: v if next(n for n in v["nodes"] if n["board"] == NODE)["healthy"] else None)(
        _fleet_view(post)), 20)
    assert view, "the node was never mirrored"
    me, peer = view["nodes"][0], view["nodes"][1]
    assert me["self"] is True and me["board"] == "main" and me["carrier"] == "local" and me["healthy"] is True
    assert me["mirror_age_s"] == 0.0 and me["error"] == "" and me["role"] == "master"
    assert (me["threads"], me["working"], me["need"], me["done"]) == (3, 1, 1, 1), "ORCH is not a counted thread"
    assert peer["board"] == NODE and peer["self"] is False and peer["carrier"] == rt.cfg.peers[NODE].carrier
    for key in ("threads", "working", "need", "done", "waiting_cards", "spend_usd", "quota"):
        assert key in peer
    s = view["summary"]
    assert s["boards_total"] == 2 and s["boards_healthy"] == 2 and s["boards_unreachable"] == 0
    assert s["threads_total"] == me["threads"] + peer["threads"]
    assert s["done_total"] == me["done"] + peer["done"]
    assert set(s) == {"boards_total", "boards_healthy", "boards_unreachable", "threads_total", "working_total",
                      "need_total", "done_total", "waiting_cards_total", "spend_usd_total"}


def test_a_node_seeds_its_existing_threads_as_changes_once(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "background", False)
    repo = SqliteBoardStore(tmp_path / "board.db")
    monkeypatch.setattr(store, "state", {"threads": {"T9": {"id": "T9", "title": "already here", "status": "working"}},
                                         "messages": [], "permissions": []})
    cfg = federation.FederationConfig(enabled=True, role="node", board_id="seed-node")
    rt = federation.FederationRuntime(cfg, repo)
    assert repo.latest_change_seq() == 0
    try:
        rt.start()
        seeded = repo.latest_change_seq()
        assert seeded > 0
        rows, _ = repo.read_changes(0)
        assert any("T9" in json.dumps(r) for r in rows)
        rt.stop()
        rt.start()                                                  # a restart does not seed a second time
        assert repo.latest_change_seq() == seeded
    finally:
        rt.stop()


def test_role_switch_reloads_directory_and_excludes_self(fleet):
    post, _ = fleet
    path = "/api/federation/role"
    raw = json.loads(config.SETTINGS_FILE.read_text())
    section = raw["federation"]
    section["board_id"] = "other"
    section["peers"]["other"] = section["peers"].pop(NODE)
    config.SETTINGS_FILE.write_text(json.dumps(raw))
    assert post(path, {"role": "master"})[0] == 400
    assert post(path, {"role": "invalid"})[0] == 400
    assert post(path, {"role": "master"}, agent="T5")[0] == 403
    assert federation.active_runtime() is None
    section["peers"][NODE] = section["peers"]["other"]
    config.SETTINGS_FILE.write_text(json.dumps(raw))
    assert post(path, {"role": "master"}) == (200, {"role": "master"})
    rt = federation.active_runtime()
    assert rt.cfg.board_id == "other" and set(rt.cfg.peers) == {NODE}
    assert post(path, {"role": "peer"}) == (200, {"role": "node"})
    assert federation.active_runtime().cfg.emits_changes
    assert federation.load_config().role == "node"
    assert post("/api/threads/place", {"board": NODE, "first_message": "x"})[0] == 409


@pytest.mark.parametrize("fleet", [[]], indirect=True)
def test_promotion_is_local_and_peer_polling_recovers_after_demotion(fleet, tmp_path):
    """A directory is not a leader lease. A master stops listening until explicitly demoted."""
    post, _ = fleet
    path = "/api/federation/role"
    port = _free_port()
    other_kid, other_priv, other_pub = generate_keypair(issuer=NODE)
    kid, private, public = generate_keypair(issuer="main")
    raw = json.loads(config.SETTINGS_FILE.read_text())
    raw["federation"].update(remote_port=port, remote_host="127.0.0.1", trusted_keys=[
        {"key_id": other_kid, "issuer_board": NODE, "public_key_b64": other_pub, "role": "master"},
    ])
    raw["federation"]["peers"][NODE] = {
        "url": f"http://127.0.0.1:{_free_port()}", "key_id": kid, "peer_public_key_b64": other_pub,
    }
    config.SETTINGS_FILE.write_text(json.dumps(raw))
    federation.save_runtime_credentials({
        "node_private_key_b64": private, "peers": {NODE: {"private_key_b64": private}},
    })
    target = federation.PeerTarget(board_id="main", url=f"http://127.0.0.1:{port}", key_id=other_kid,
                                   private_key_b64=other_priv, peer_public_key_b64=public, require_signed_receipts=True)
    other = federation.FederationRuntime(
        federation.FederationConfig(enabled=True, role="master", board_id=NODE, peers={"main": target},
                                    poll_interval_s=0.3),
        SqliteBoardStore(tmp_path / "other.db"), reconcile_live_state=False,
    )
    other.start()
    try:
        assert post(path, {"role": "peer"}) == (200, {"role": "node"})
        assert _wait(lambda: other.mirror.peer_health("main").get("last_ok_at"))
        assert other.mirror.peer_health("main")["healthy"]
        assert post(path, {"role": "master"}) == (200, {"role": "master"})
        rt = federation.active_runtime()
        assert rt is not None and rt.cfg.runs_master and other.cfg.runs_master
        assert not _listening(port)
        assert _wait(lambda: other.mirror.peer_health("main").get("healthy") is False)
        assert post(path, {"role": "peer"}) == (200, {"role": "node"})
        assert _fleet_view(post)["nodes"] == []
        assert _wait(lambda: other.mirror.peer_health("main")["healthy"])
    finally:
        other.stop()


def test_role_rejects_bad_port_without_replacing_master(fleet):
    post, _ = fleet
    path = "/api/federation/role"
    assert post(path, {"role": "master"})[0] == 200
    rt = federation.active_runtime()
    assert post(path, {"role": "master"})[0] == 200
    assert federation.active_runtime() is rt
    raw = json.loads(config.SETTINGS_FILE.read_text())
    raw["federation"]["remote_port"] = 65536
    config.SETTINGS_FILE.write_text(json.dumps(raw))
    assert post(path, {"role": "peer"})[0] == 400
    assert federation.active_runtime() is rt
    assert federation.load_config().runs_master

@pytest.mark.parametrize("fleet", [[NODE, "node-b"]], indirect=True)
def test_signed_dispatch_retry_load_steer_and_cancel(fleet, tmp_path):
    post, first = fleet
    _switch(post, "master")
    assert _wait(lambda: _fleet_view(post)["summary"]["boards_healthy"] == 3)
    seeded = next(r for r in _fleet_view(post)["threads"] if r["board"] == "node-b" and r["thread"] == "T9")
    assert seeded["pr"] == {"repo": "example/project", "number": 12, "state": "MERGED"}
    path = "/api/federation/dispatch"
    task = {"request_id": "work-1", "text": "check the build"}
    assert post(path, task, agent="T5")[0] == 403
    assert post(path, {"text": "missing id"})[0] == 400
    with ThreadPoolExecutor(max_workers=4) as pool:
        replies = list(pool.map(lambda _: post(path, task), range(4)))
    assert all(code == 202 for code, _ in replies), replies
    assert len({r["delivery_id"] for _, r in replies}) == 1
    placed = replies[0][1]
    tid = placed["thread"]
    assert placed["board"] == NODE
    assert post(path, dict(task, text="different"))[0] == 409
    peer = f"/api/federation/peers/{NODE}/threads"

    def mirrored():
        return next((r for r in post.request(peer)[1]["threads"] if r["thread"] == tid), None)

    assert _wait(mirrored)["status"] == "open"
    # Re-send over signed HTTP as if the first response was lost after commit.
    rt = federation.active_runtime()
    item = rt.repository.get_outbox_item(placed["delivery_id"])
    replay = rt.transport.deliver(rt.cfg.peers[NODE], item)
    assert replay.status == "acked" and replay.replayed
    assert post(path, task)[1]["delivery_id"] == placed["delivery_id"]
    assert post(path, dict(task, peer="node-b"))[0] == 409
    other = post(path, dict(task, request_id="work-2"))[1]
    assert other["board"] == "node-b"
    assert _wait(lambda: other["thread"] in _node_db(tmp_path / "node-b").read_state()["threads"])
    assert tid not in _node_db(tmp_path / "node-b").read_state()["threads"]
    control = f"{peer}/{tid}"
    for _ in range(2):
        assert post(control + "/steer", {"request_id": "follow", "text": "also check lint"})[0] == 202

    def messages():
        return [m for m in _node_db(first).read_state()["messages"] if m["thread"] == tid]

    assert _wait(lambda: len(messages()) == 2)
    assert [m["text"] for m in messages()] == ["check the build", "also check lint"]
    assert all(m["untrusted_remote"] and m["state"] == "queued" for m in messages())
    assert post(control + "/cancel", {"request_id": "stop"})[0] == 202
    assert _wait(lambda: mirrored()["stopped"])
    row = next(r for r in _fleet_view(post)["threads"] if r["thread"] == tid)
    assert row["status"] == "need" and row["stopped"]
    assert _node_db(first).read_state()["threads"][tid]["hold"]["stop"]
    assert not any(m["state"] == "queued" for m in messages())


@pytest.mark.parametrize("fleet", [[NODE, "node-b"]], indirect=True)
def test_explicit_peer_dispatch_retry_and_force_stop(fleet, tmp_path):
    post, first = fleet
    _switch(post, "master")
    assert _wait(lambda: _fleet_view(post)["summary"]["boards_healthy"] == 3)
    path = "/api/federation/peers/node-b/threads"
    task = {"request_id": "explicit", "text": "inspect the build"}
    code, placed = post(path, task)
    assert code == 202 and placed["board"] == "node-b"
    tid = placed["thread"]
    code, retry = post(path, task)
    assert code == 202 and retry["delivery_id"] == placed["delivery_id"]
    assert retry["thread"] == tid

    def mirrored():
        return next((r for r in post.request(path)[1]["threads"] if r["thread"] == tid), None)

    assert _wait(mirrored)["status"] == "open"
    target = _node_db(tmp_path / "node-b")
    state = target.read_state()
    assert [m["text"] for m in state["messages"] if m["thread"] == tid] == [task["text"]]
    assert tid not in _node_db(first).read_state()["threads"]
    assert post(f"{path}/{tid}/force-stop", {"request_id": "explicit-stop"})[0] == 202
    assert _wait(lambda: mirrored()["stopped"])
    assert target.read_state()["threads"][tid]["hold"]["stop"]


def test_failed_cloud_probe_is_visible_and_does_not_block_local_placement(fleet):
    post, _ = fleet
    _switch(post, "master")
    runtime = federation.active_runtime()
    assert runtime is not None
    probe = {"healthy": False, "diagnostic": "Refresh OAuth"}
    runtime.quota.ingest_peer_digest(NODE, {"cloud_claude": probe})
    code, body, _ = post.request("/api/federation/health")
    assert code == 200
    local = body["cloud_claude"]
    assert local["healthy"] is None or isinstance(local["healthy"], bool)
    assert isinstance(local["diagnostic"], str)
    node = next(n for n in body["fleet"]["nodes"] if n["board"] == NODE)
    assert node["quota"]["cloud_claude"] == probe
    placed = federation.place_on_node(NODE, "report", "write a report")
    assert placed["delivered"] is True


def _accept_on_peer(port, tid, path="/api/status"):
    """Exercise an owner action via the normal page route."""
    with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as conn:
        conn.request("GET", "/login")
        with conn.getresponse() as response:
            assert response.status == 303
            cookie = response.getheader("Set-Cookie").split(";", 1)[0]
            response.read()
        body = {"thread": tid} if path != "/api/status" else {"thread": tid, "status": "done", "by": "you"}
        conn.request("POST", path, json.dumps(body),
                     {"Origin": f"http://127.0.0.1:{port}", "Cookie": cookie, "Content-Type": "application/json"})
        with conn.getresponse() as response:
            assert response.status == 200, response.read()


@pytest.mark.parametrize("fleet", ["live"], indirect=True)
def test_dispatched_runners_complete_and_take_live_controls(fleet, peer_ports, tmp_path):
    post, first = fleet
    _switch(post, "master")
    assert _wait(lambda: _fleet_view(post)["summary"]["boards_healthy"] == 3)

    def dispatch(path, rid):
        code, result = post(path, {"request_id": rid, "text": "inspect build " + rid})
        assert code == 202, result
        return result["board"], result["thread"]

    def row(node, tid):
        return next((r for r in _fleet_view(post)["threads"] if (r["board"], r["thread"]) == (node, tid)), {})

    a, finished = dispatch("/api/federation/dispatch", "finish")
    assert a == NODE
    b, controlled = dispatch("/api/federation/peers/node-b/threads", "control")
    assert b == "node-b"
    second = tmp_path / b
    for node, tid in ((a, finished), (b, controlled)):
        assert _wait(lambda node=node, tid=tid: row(node, tid).get("run") == "running")
        assert row(node, tid)["status"] == "working"
        assert _wait((tmp_path / node / tid / "steer").is_dir)

    db = _node_db(second)
    thread = db.get_thread(controlled)[0]
    pid, started = thread["pid"], thread["pidStarted"]
    assert runs.pid_alive(pid, started)
    path = f"/api/federation/peers/{b}/threads/{controlled}"
    assert post(path + "/steer", {"request_id": "adjust", "text": "include lint"})[0] == 202
    assert _wait(lambda: any(m["state"] == "steered" and m["thread"] == controlled
                             for m in db.read_state()["messages"]))
    received = (second / controlled / "received").read_text(encoding="utf-8")
    assert "include lint" in received and "no user consent" in received
    assert runs.pid_alive(pid, started)
    assert post(path + "/cancel", {"request_id": "cancel"})[0] == 202
    assert _wait(lambda: not runs.pid_alive(pid, started))
    assert _wait(lambda: row(b, controlled).get("stopped") and row(b, controlled)["run"] == "idle")
    assert row(b, controlled)["status"] == "need"

    assert "inspect build finish" in (first / finished / "prompt").read_text(encoding="utf-8")
    (first / finished / "finish").touch()
    assert _wait(lambda: row(a, finished).get("run") == "idle" and row(a, finished).get("pr"))
    pr = _node_db(first).get_thread(finished)[0]["pr"]
    assert (pr["repo"], pr["number"]) == ("example/project", 42)
    _accept_on_peer(peer_ports[a], finished)
    assert _wait(lambda: row(a, finished).get("status") == "done")
    mirrored = row(a, finished)["pr"]
    assert (mirrored["repo"], mirrored["number"], mirrored["url"]) == (pr["repo"], pr["number"], pr["url"])


@pytest.mark.parametrize("fleet", [[NODE, "node-b"]], indirect=True)
def test_dispatch_refuses_provider_overrides_before_enqueue_and_ignores_cloud_health(fleet, peer_ports):
    post, _ = fleet
    _switch(post, "master")
    assert _wait(lambda: _fleet_view(post)["summary"]["boards_healthy"] == 3)
    runtime = federation.active_runtime()
    assert runtime is not None
    failed = {"generated_at": datetime.now(UTC).isoformat(), "cloud_claude": {"healthy": False}}
    runtime.quota.ingest_peer_digest(NODE, failed)
    path = "/api/federation/dispatch"
    task = {"request_id": "ready", "text": "inspect build"}
    peer = f"/api/federation/peers/{NODE}/threads"
    for route in (path, peer):
        for override in ({"engine": "claude"}, {"engine": "codex"}, {"cloud": True},
                         {"cloudProvider": "codex"}, {"provider": "external"}, {"model": "other"}):
            code, reply = post(route, {**task, **override})
            assert code == 409 and "local inference" in reply["error"]
            assert not runtime.repository.federation_target("fleet:ready")
    runtime.quota.ingest_peer_digest("node-b", failed)
    code, placed = post(path, task)
    assert code == 202 and placed["board"] == NODE
    code, retry = post(path, task)
    assert code == 202 and retry["delivery_id"] == placed["delivery_id"]
    tid = placed["thread"]
    db = _node_db(fleet[1])
    assert _wait(lambda: db.read_state()["threads"].get(tid, {}).get("federationHeld"))
    _accept_on_peer(peer_ports[NODE], tid, "/api/threads/federation-run")
    assert _wait(lambda: not db.read_state()["threads"][tid]["cloud"])
