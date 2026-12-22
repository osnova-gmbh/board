"""Federation switched per board in Settings: a master places a thread on a node and lists the node's threads.

Two real boards on loopback. The master is this process (real SQLite, the real Settings route, the real page routes over
HTTP with the page's cookie, the production FederationRuntime started from its settings file and 0600 runtime keys).
The node is a separate board process (server.py) whose settings switch it to "node": the master reaches it over its
signed federation listener only. Nothing is stubbed between the two.
"""
from __future__ import annotations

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

from board import config, federation, runsettings, store, web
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


def _start_node(data: Path, master_kid: str, master_pub: str, node_priv: str):
    """A whole board in its own process, switched to "node" in its settings file, its signing key in runtime/."""
    data.mkdir(parents=True)
    port, fed_port = _free_port(), _free_port()
    (data / "settings.json").write_text(json.dumps({
        "ci_watch": False, "settle_routine": False,
        "federation": {"mode": "node", "board_id": NODE, "remote_port": fed_port,
                       "trusted_keys": [{"key_id": master_kid, "issuer_board": "main", "public_key_b64": master_pub,
                                         "role": "master"}]},
    }), encoding="utf-8")
    (data / "policy.json").write_text(json.dumps({"preset": "strict"}), encoding="utf-8")
    (data / "runtime").mkdir()
    (data / "runtime" / "federation-keys.json").write_text(json.dumps({"node_private_key_b64": node_priv}),
                                                           encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith("BOARD_")}
    isolate_provider_discovery(env, data)
    env.update(BOARD_PORT=str(port), BOARD_DATA=str(data), BOARD_SETTINGS=str(data / "settings.json"),
               BOARD_AUTHORITY=str(data / "authority.md"), BOARD_SELF_UPDATE="0", BOARD_CLEANUP="0",
               BOARD_NO_BROWSER="1", BOARD_POLICY=str(data / "policy.json"), BOARD_SWEEP_AFTER_S="3600")
    log = (data / "stderr.log").open("wb")
    proc = subprocess.Popen([sys.executable, "-I", "server.py"], cwd=ROOT, env=env, stderr=log)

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
    return proc, log, fed_port


def _node_db(data: Path) -> SqliteBoardStore:
    return SqliteBoardStore(data / "board.db")


@pytest.fixture()
def fleet(tmp_path, monkeypatch):
    master = tmp_path / "master"
    master.mkdir()
    monkeypatch.setattr(config, "DATA", master)
    monkeypatch.setattr(config, "STATE_FILE", master / "state.json")
    monkeypatch.setattr(config, "SETTINGS_FILE", master / "settings.json")
    monkeypatch.setattr(store, "state", {"threads": {}, "messages": [], "permissions": []})
    monkeypatch.setattr(store, "background", False)
    store.board_store().write_state(store.state)
    mk, mpriv, mpub = generate_keypair(issuer="main")
    _, node_priv, node_pub = generate_keypair(issuer=NODE)
    node_data = tmp_path / "node"
    proc, log, fed_port = _start_node(node_data, mk, mpub, node_priv)
    # the master's settings name its node but leave the switch off, as on every board until its owner turns it on
    (master / "settings.json").write_text(json.dumps({"federation": {
        "board_id": "main", "outbox_interval_s": 0.2, "poll_interval_s": 0.3, "base_backoff_s": 0.2,
        "peers": {NODE: {"url": f"http://127.0.0.1:{fed_port}", "key_id": mk, "peer_public_key_b64": node_pub,
                         "timeout_s": 3}},
    }}), encoding="utf-8")
    federation.save_runtime_credentials({"peers": {NODE: {"private_key_b64": mpriv}}})
    post = real_post.poster(web)
    try:
        yield post, node_data
    finally:
        federation.stop_active()
        post.stop()
        proc.terminate()
        proc.wait(timeout=10)
        log.close()
        text = (node_data / "stderr.log").read_text(errors="replace")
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

    # made on the node: in its cloud, its first message queued and marked as another board's
    def on_node():
        state = _node_db(node_data).read_state()
        msgs = [m for m in state["messages"] if m.get("thread") == tid]
        return (state["threads"].get(tid), msgs) if msgs else None
    got = _wait(on_node, 15)
    assert got, "the placed thread never reached the node"
    thread, msgs = got
    assert thread["cloud"] is True and thread["createdByFederation"]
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
