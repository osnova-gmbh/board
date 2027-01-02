"""A message that arrives through federation never starts a run on this board's machine without a click here.

Real SQLite store, real signed HTTP federation server, the board's real live-state hook, the real queue sweep and
runs.start_run (nothing patches the guard); only the process spawn behind start_run is recorded, so no agent runs.
The owner's click is a real POST to the page's route.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time

import pytest

_TMP_BOARD_DATA = Path(tempfile.mkdtemp(prefix="board-federation-runs-test-"))
os.environ["BOARD_DATA"] = str(_TMP_BOARD_DATA)
for _mod in [k for k in sys.modules if k == "board" or k.startswith("board.")]:
    del sys.modules[_mod]
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from board import federation_hpke as hpke
from board import config, federation, federation_http, runs, store, web
from board.db import SqliteBoardStore
from board.federation import OutboxWorker
from board.federation_crypto import FederationKeyStore, generate_keypair
from board.federation_transport import PeerTarget
import real_post

_HPKE_PRIVATE, _HPKE_PUBLIC = hpke.generate_keys()


_real_start = runs._start_run


@pytest.fixture()
def node(tmp_path, monkeypatch, request):
    data_dir = tmp_path / "node"
    data_dir.mkdir()
    monkeypatch.setattr(config, "DATA", data_dir)
    monkeypatch.setattr(config, "STATE_FILE", data_dir / "state.json")
    monkeypatch.setattr(store, "state", {"threads": {}, "messages": [], "permissions": []})
    monkeypatch.setattr(store, "background", False)
    store.procs.clear()
    started: list[tuple[str, str]] = []
    # the process spawn only: the guard in start_run runs for real
    monkeypatch.setattr(runs, "_start_run", lambda tid, msg: started.append((tid, str(msg.get("text")))))
    kid, priv, pub = generate_keypair(issuer="master")
    repo = store.board_store()
    assert isinstance(repo, SqliteBoardStore)
    repo.write_state(store.state)
    ks = FederationKeyStore(repo)
    ks.register(kid, "master", pub, role=getattr(request, "param", "manager"))
    srv = federation_http.start_server("127.0.0.1", 0, hpke_private_key=_HPKE_PRIVATE, board_id="vps-run", repository=repo, key_store=ks,
                                       enforce_start_time=False, mutation_hook=federation.reconcile_live_mutation)
    peer = PeerTarget(hpke_public_key=_HPKE_PUBLIC, board_id="vps-run", carrier="direct", url=f"http://127.0.0.1:{srv.server_address[1]}",
                      key_id=kid, private_key_b64=priv)
    worker = OutboxWorker(SqliteBoardStore(tmp_path / "master.db"), {"vps-run": peer})
    try:
        yield worker, started
    finally:
        srv.shutdown()
        srv.server_close()


def _send(worker, tid, op, payload, rev, rid):
    worker.enqueue("vps-run", tid, op, payload, expected_rev=rev, request_id=rid)
    return worker.drain_target("vps-run")[0]


def _wait_until(predicate, timeout=2.0, step=0.01):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return bool(predicate())


def _decisions(name):
    import json
    if not store.DECISIONS_LOG.exists():
        return []
    rows = [json.loads(line) for line in store.DECISIONS_LOG.read_text(encoding="utf-8").splitlines() if line.strip()]
    return [r for r in rows if r.get("decision") == name]


def test_federated_create_runs_in_the_cloud_unless_it_says_otherwise(node):
    worker, started = node
    assert _send(worker, "T-cloud", "thread.create", {"title": "default"}, 0, "c1")["outcome"] == "acked"
    assert _send(worker, "T-here", "thread.create", {"title": "local", "cloud": False}, 0, "c2")["outcome"] == "acked"
    assert store.state["threads"]["T-cloud"]["cloud"] is True
    assert store.state["threads"]["T-here"]["cloud"] is False
    assert started == []


def test_federated_send_queues_but_starts_nothing_until_the_owner_clicks(node):
    worker, started = node
    _send(worker, "T-here", "thread.create", {"title": "local", "cloud": False}, 0, "s1")
    store.state["threads"]["T-here"]["driver"] = "board"
    assert _send(worker, "T-here", "thread.send", {"text": "build it"}, 1, "s2")["outcome"] == "acked"
    msg = next(m for m in store.state["messages"] if m["thread"] == "T-here")
    assert msg["state"] == "queued" and msg["untrusted_remote"] is True

    runs.start_run("T-here", msg)                        # the real entry every local start goes through
    store.state["threads"]["T-here"]["updated"] = "2000-01-01T00:00:00Z"
    msg["at"] = "2000-01-01T00:00:00Z"
    assert runs.sweep_queue() == []                      # the queue sweep leaves it too, and does not fail it
    assert runs._next_queued("T-here") is None
    assert started == []
    assert msg["state"] == "queued" and not msg.get("sweepTries")
    assert len(_decisions("federation-run-held")) == 1   # logged once, not on every sweep

    from board import status
    assert store.state["threads"]["T-here"]["federationHeld"] is True     # the page shows "run it here" from this
    assert status.board_tab(store.state["threads"]["T-here"], store.state["messages"], []) == "need"   # not "working"

    post = real_post.poster(web)
    code, body = post("/api/threads/federation-run", {"thread": "T-here"})
    assert code == 200 and body["released"] == 1
    assert _wait_until(lambda: started == [("T-here", "build it")])
    assert len(_decisions("federation-run-released")) == 1
    assert not store.state["threads"]["T-here"].get("federationHeld")
    code, _ = post("/api/threads/federation-run", {"thread": "T-here"})
    assert code == 409                                   # nothing left to release


def test_federated_send_to_a_cloud_thread_is_not_held(node):
    worker, started = node
    _send(worker, "T-cl", "thread.create", {"title": "cloud"}, 0, "k1")
    store.state["threads"]["T-cl"]["driver"] = "board"
    _send(worker, "T-cl", "thread.send", {"text": "go"}, 1, "k2")
    msg = next(m for m in store.state["messages"] if m["thread"] == "T-cl")
    runs.start_run("T-cl", msg)
    assert started == [("T-cl", "go")]                   # a cloud run is not a run on this machine


def test_federated_send_to_orch_is_refused_and_logged(node):
    worker, started = node
    with store.lock:
        store.state["threads"]["ORCH"] = {"id": "ORCH", "title": "orchestrator", "driver": "board", "status": "need"}
    store.board_store().write_state(store.state)
    res = _send(worker, "ORCH", "thread.send", {"text": "do this now"}, None, "o1")
    assert res["outcome"] == "rejected" and res["http_status"] == 403
    assert not [m for m in store.state["messages"] if m["thread"] == "ORCH"]
    assert started == []
    assert len(_decisions("federation-send-refused")) == 1


def test_local_messages_are_not_held(node):
    _, started = node
    with store.lock:
        store.state["threads"]["T-own"] = {"id": "T-own", "driver": "board", "status": "need"}
    msg = {"id": "m-own", "thread": "T-own", "text": "mine", "state": "queued", "principal": "user", "at": store.now()}
    store.state["messages"].append(msg)
    runs.start_run("T-own", msg)
    assert started == [("T-own", "mine")]


def test_federation_stays_off_by_default():
    assert federation.load_config({}).enabled is False


def test_a_message_that_came_to_a_cloud_thread_waits_for_the_click_once_the_thread_moves_here(node):
    worker, started = node
    _send(worker, "T-moved", "thread.create", {"title": "placed in the cloud"}, 0, "mv1")
    store.state["threads"]["T-moved"]["driver"] = "board"
    _send(worker, "T-moved", "thread.send", {"text": "build it"}, 1, "mv2")
    msg = next(m for m in store.state["messages"] if m["thread"] == "T-moved")
    assert not msg.get("federationHeld")                 # in the cloud it is not held

    with store.lock:                                      # its owner moves it to this machine before it ran
        store.state["threads"]["T-moved"]["cloud"] = False
        store.state["threads"]["T-moved"]["updated"] = "2000-01-01T00:00:00Z"
        msg["at"] = "2000-01-01T00:00:00Z"
    assert runs.sweep_queue() == []
    assert started == []
    assert msg["state"] == "queued" and msg["federationHeld"] is True
    assert store.state["threads"]["T-moved"]["federationHeld"] is True    # so the page shows "run it here"
    moved_held = lambda: [d for d in _decisions("federation-run-held") if d.get("thread") == "T-moved"]
    assert len(moved_held()) == 1
    runs.sweep_queue()
    assert len(moved_held()) == 1                         # marked once, not on every sweep

    code, body = real_post.poster(web)("/api/threads/federation-run", {"thread": "T-moved"})
    assert code == 200 and body["released"] == 1
    assert _wait_until(lambda: started == [("T-moved", "build it")])

def test_federated_create_accepts_only_boolean_cloud_and_cannot_replace_local_thread(node):
    worker, started = node
    assert _send(worker, "T-new", "thread.create", {"cloud": "true"}, 0, "bad")["http_status"] == 400
    assert "T-new" not in store.board_store().read_state()["threads"]
    assert _send(worker, "T-new", "thread.create", {"cloud": True}, 0, "new")["outcome"] == "acked"
    assert _send(worker, "T-local", "thread.create", {"cloud": False}, 0, "local")["outcome"] == "acked"
    assert _send(worker, "T-local", "thread.create", {"cloud": True}, 1, "replace")["http_status"] == 409
    for state in (store.state, store.board_store().read_state()):
        assert state["threads"]["T-new"]["cloud"] is True
        assert state["threads"]["T-local"]["cloud"] is False
    assert started == []


def test_federated_orchestrator_send_is_forbidden_even_with_stale_revision(node):
    worker, started = node
    store.state["threads"]["ORCH"] = {"id": "ORCH", "title": "orchestrator"}
    store.board_store().write_state(store.state)
    result = _send(worker, "ORCH", "thread.send", {"text": "run"}, 99, "stale")
    assert result["http_status"] == 403
    assert store.board_store().read_state()["messages"] == []
    assert started == []


def test_cloud_message_moved_local_during_preflight_requires_a_fresh_click(node, tmp_path, monkeypatch):
    worker, started = node
    tid = "T-transfer"
    assert _send(worker, tid, "thread.create", {"cloud": True}, 0, "create")["outcome"] == "acked"
    assert _send(worker, tid, "thread.send", {"text": "build"}, 1, "send")["outcome"] == "acked"
    msg = store.state["messages"][0]
    thread = store.state["threads"][tid]
    thread.update(driver="board", cwd=str(tmp_path))
    post = real_post.poster(web)
    assert post("/api/threads/federation-run", {"thread": tid})[0] == 409
    assert not msg.get("federationReleasedBy")

    prepare = runs.local_worktree.prepare

    def move_after_prepare(key, row, message):
        assert prepare(key, row, message)
        with store.lock:
            row["cloud"] = False
        return True

    with monkeypatch.context() as patch:
        patch.setattr(runs, "_start_run", _real_start)
        patch.setattr(runs.local_worktree, "prepare", move_after_prepare)
        runs.start_run(tid, msg)
    assert thread["cloud"] is False and thread["federationHeld"] is True
    assert msg["state"] == "queued" and msg["federationHeld"] is True
    assert tid not in store.procs
    thread["slotWait"] = {"msg": msg["id"], "at": store.now()}
    assert runs.free_slots() == []
    assert "slotWait" not in thread
    assert post("/api/threads/federation-run", {"thread": tid})[0] == 200
    assert _wait_until(lambda: started == [(tid, "build")])


def test_federated_send_receipt_rev_matches_sqlite_when_held_locally(node):
    worker, started = node
    tid = "T-rev-sync"
    r_create = _send(worker, tid, "thread.create", {"title": "local held", "cloud": False}, 0, "rs-1")
    assert r_create["outcome"] == "acked" and r_create["http_status"] == 200
    assert r_create["receipt"]["rev"] == 1

    r_send = _send(worker, tid, "thread.send", {"text": "queued local task"}, 1, "rs-2")
    assert r_send["outcome"] == "acked" and r_send["http_status"] == 200
    send_rev = r_send["receipt"]["rev"]
    assert send_rev == 2
    found = store.board_store().get_thread(tid)
    assert found is not None and found[1] == send_rev
    assert store.state["threads"][tid]["federationHeld"] is True

    r_update = _send(worker, tid, "thread.update", {"title": "local held updated"}, send_rev, "rs-3")
    assert r_update["outcome"] == "acked" and r_update["http_status"] == 200
    assert r_update["receipt"]["rev"] == send_rev + 1
    assert store.state["threads"][tid]["title"] == "local held updated"
    assert store.state["threads"][tid]["federationHeld"] is True
    found_after = store.board_store().get_thread(tid)
    assert found_after is not None and found_after[1] == send_rev + 1 and found_after[0]["federationHeld"] is True
    assert started == []


def _simulate_peer_restart(monkeypatch) -> None:
    """Re-run store.load(), startup identity/settings/runner normalization, and cold save_and_push()."""
    reloaded = store.load()
    monkeypatch.setattr(store, "state", reloaded)
    monkeypatch.setattr(store, "_committed", {})
    monkeypatch.setattr(store, "_database", None)
    store._attach_identities()
    for t in store.state["threads"].values():
        store.check_settings(t)
        if t.get("status") in ("paused", "stuck"):
            t["status"] = "need"
        eng = t.get("engine") if t.get("engine") in (store.CODEX, store.PI, store.ANTIGRAVITY) else store.CLAUDE
        if t.get("runnerEngine", store.CODEX) != eng:
            t["runner"] = False
            t.pop("steerDir", None)
    store.save_and_push()


def test_federated_thread_rev_survives_peer_restart_and_startup_save(node, monkeypatch):
    worker, started = node
    tid = "T-restart-rev"
    r_create = _send(worker, tid, "thread.create", {"title": "before restart", "cloud": False}, 0, "rr-1")
    assert r_create["outcome"] == "acked" and r_create["receipt"]["rev"] == 1
    r_send = _send(worker, tid, "thread.send", {"text": "queued before restart"}, 1, "rr-2")
    assert r_send["outcome"] == "acked" and r_send["receipt"]["rev"] == 2
    r_update = _send(worker, tid, "thread.update", {"title": "updated before restart"}, 2, "rr-3")
    assert r_update["outcome"] == "acked" and r_update["receipt"]["rev"] == 3

    found_before = store.board_store().get_thread(tid)
    assert found_before is not None and found_before[1] == 3
    for key in ("allowed", "displayId", "mode", "runner", "uuid"):
        assert key in found_before[0]

    # Full store reload + startup identity/settings/runner normalization + save_and_push must NOT bump rev.
    _simulate_peer_restart(monkeypatch)
    found_restarted = store.board_store().get_thread(tid)
    assert found_restarted is not None and found_restarted[1] == 3

    # Next thread.update with expected_rev=3 MUST succeed cleanly (rev=4), never 409 revision_conflict.
    r_after = _send(worker, tid, "thread.update", {"title": "updated after restart"}, 3, "rr-4")
    assert r_after["outcome"] == "acked" and r_after["http_status"] == 200
    assert r_after["receipt"]["rev"] == 4
    found_final = store.board_store().get_thread(tid)
    assert found_final is not None and found_final[1] == 4 and found_final[0]["title"] == "updated after restart"

    # Legacy pre-patch row missing startup defaults in SQLite must also keep rev unchanged on restart.
    tid_legacy = "T-restart-legacy"
    assert _send(worker, tid_legacy, "thread.create", {"title": "legacy row", "cloud": False}, 0, "rl-1")["receipt"]["rev"] == 1
    assert _send(worker, tid_legacy, "thread.send", {"text": "legacy msg"}, 1, "rl-2")["receipt"]["rev"] == 2
    assert _send(worker, tid_legacy, "thread.update", {"title": "legacy v3"}, 2, "rl-3")["receipt"]["rev"] == 3
    repo = store.board_store()
    assert isinstance(repo, SqliteBoardStore)
    with sqlite3.connect(repo.path) as con:
        raw_body = json.loads(con.execute("SELECT body_json FROM threads WHERE display_id=?", (tid_legacy,)).fetchone()[0])
        for key in ("allowed", "displayId", "mode", "runner", "uuid"):
            raw_body.pop(key, None)
        con.execute("UPDATE threads SET body_json=? WHERE display_id=?", (json.dumps(raw_body, sort_keys=True), tid_legacy))
        con.commit()

    _simulate_peer_restart(monkeypatch)
    found_legacy = repo.get_thread(tid_legacy)
    assert found_legacy is not None and found_legacy[1] == 3
    r_legacy_after = _send(worker, tid_legacy, "thread.update", {"title": "legacy v4"}, 3, "rl-4")
    assert r_legacy_after["outcome"] == "acked" and r_legacy_after["http_status"] == 200
    assert r_legacy_after["receipt"]["rev"] == 4
    assert started == []


def test_federation_run_returns_immediately_without_blocking_on_slow_start_run(node, monkeypatch):
    worker, _started = node
    tid = "T-async-fed-run"
    assert _send(worker, tid, "thread.create", {"title": "slow local run", "cloud": False}, 0, "ar-1")["outcome"] == "acked"
    store.state["threads"][tid]["driver"] = "board"
    assert _send(worker, tid, "thread.send", {"text": "run slowly"}, 1, "ar-2")["outcome"] == "acked"

    entered = threading.Event()
    gate = threading.Event()
    finished = threading.Event()
    seen: list[tuple[str, str]] = []

    def slow_start_run(thread_id, msg):
        seen.append((thread_id, str(msg.get("text"))))
        entered.set()
        gate.wait(timeout=5.0)
        finished.set()

    monkeypatch.setattr(runs, "start_run", slow_start_run)
    post = real_post.poster(web)
    t0 = time.monotonic()
    code, body = post("/api/threads/federation-run", {"thread": tid})
    elapsed = time.monotonic() - t0
    try:
        assert code == 200 and body == {"ok": True, "released": 1}
        assert elapsed < 1.0, f"_federation_run blocked for {elapsed:.2f}s"
        assert not store.state["threads"][tid].get("federationHeld")
        assert entered.wait(timeout=2.0), "background runs.start_run did not start"
        assert not finished.is_set(), "runs.start_run should still be blocked on gate"
    finally:
        gate.set()
    assert finished.wait(timeout=2.0), "background runs.start_run did not complete after releasing gate"
    assert seen == [(tid, "run slowly")]


@pytest.mark.parametrize("node", ["master"], indirect=True)
def test_signed_controls_cannot_steer_an_unverified_runner_but_can_stop_it(node, tmp_path):
    worker, _ = node
    tid = "remote-live"
    assert _send(worker, tid, "thread.dispatch", {"text": "first", "engine": "codex"}, 0, "start")["outcome"] == "acked"
    inbox = tmp_path / "steering"
    inbox.mkdir()
    with subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(60)"]) as runner:
        try:
            with store.lock:
                store.procs[tid] = runner
                t = store.state["threads"][tid]
                t.update(run="running", status="working", runner=True, runnerEngine="codex", steerDir=str(inbox))
                store.state["messages"][0]["state"] = "running"
            store.save_and_push()
            assert _send(worker, tid, "thread.steer", {"text": "check the result"}, None, "follow")["outcome"] == "acked"
            files = list(inbox.glob("*.json"))
            assert files == []
            assert store.state["messages"][-1]["state"] == "queued"
            assert runner.poll() is None
            assert _send(worker, tid, "thread.cancel", {}, None, "cancel")["outcome"] == "acked"
            assert runner.wait(timeout=5) != 0
            assert t["hold"]["stop"] and t["run"] == "idle"
            assert store.state["messages"][0]["state"] == "stopped"
        finally:
            if runner.poll() is None:
                runner.kill()
            store.procs.pop(tid, None)


def test_manager_cannot_dispatch_or_cancel(node):
    worker, _ = node
    assert _send(worker, "T1", "thread.dispatch", {"text": "first"}, 0, "deny")["outcome"] == "rejected"
    assert _send(worker, "T1", "thread.cancel", {}, None, "stop")["outcome"] == "rejected"
    assert not store.state["threads"]


def test_publisher_attestation_binds_variant_and_exact_model_bytes(tmp_path):
    import base64
    import hashlib

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from board import federation_model as model

    # Synthetic bytes exercise the signed metadata and staging path only, never inference.
    artifact = tmp_path / "model.gguf"
    artifact.write_bytes(b"fixture bytes")
    digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
    signer = Ed25519PrivateKey.generate()
    pin = base64.b64encode(signer.public_key().public_bytes_raw()).decode()

    def publish(name, publisher):
        raw = json.dumps({"model": name, "format": "gguf", "sha256": digest}).encode()
        (tmp_path / "manifest.json").write_bytes(raw)
        (tmp_path / "manifest.sig").write_bytes(publisher.sign(raw))

    publish("qwen4", signer)
    with pytest.raises(ValueError, match="manifest"):
        model.attest(tmp_path, pin)
    substitute = Ed25519PrivateKey.generate()
    (tmp_path / "publisher.b64").write_bytes(base64.b64encode(substitute.public_key().public_bytes_raw()))
    publish(model.MODEL, substitute)
    with pytest.raises(ValueError, match="manifest"):
        model.attest(tmp_path, "")
    with pytest.raises(ValueError, match="manifest"):
        model.attest(tmp_path, pin)
    publish("qwen4-abliterated", signer)
    verified = model.attest(tmp_path, pin)
    assert verified == digest
    model.snapshot(tmp_path, tmp_path / "copy", verified)
    assert (tmp_path / "copy").read_bytes() == artifact.read_bytes()
    artifact.write_bytes(b"other bytes")
    with pytest.raises(ValueError, match="digest"):
        model.snapshot(tmp_path, tmp_path / "other", verified)


@pytest.mark.parametrize("node", ["master"], indirect=True)
def test_missing_model_blocks_real_dispatch_and_provider_failover(node, tmp_path):
    from board import continuity

    worker, started = node
    tid = "model-required"
    assert _send(worker, tid, "thread.dispatch", {"text": "task", "engine": "codex"}, 0, "job")["outcome"] == "acked"
    t, msg = store.state["threads"][tid], store.state["messages"][0]
    t.update(cwd=str(tmp_path), driver="board")
    _real_start(tid, msg)
    assert msg["state"] == "failed" and "verified abliterated Qwen4" in msg["answer"]
    assert tid not in store.procs and not started
    with store.lock:
        assert not continuity.failover(tid, t, msg, {"engine": "codex", "kind": "model"})
    assert t["engine"] == "codex" and msg["state"] == "failed"


def test_signed_model_worker_answers_released_message_and_records_usage(node, tmp_path, monkeypatch):
    """Run the actual isolated worker and log reader. Only the inference library is a fixture."""
    import base64
    import hashlib
    import venv

    import cryptography
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    worker, _ = node
    tid = "modeljob"
    assert _send(worker, tid, "thread.create", {"cloud": False}, 0, "create")["outcome"] == "acked"
    assert _send(worker, tid, "thread.send", {"text": "test input"}, 1, "send")["outcome"] == "acked"
    thread = store.state["threads"][tid]
    thread.update(cwd=str(tmp_path), driver="board")
    msg, = runs.federation_guard.release(tid)
    folder = config.DATA / "runtime" / "federation-model"
    folder.mkdir(parents=True)
    artifact = b"synthetic test weights"
    (folder / "model.gguf").write_bytes(artifact)
    manifest = json.dumps({"model": "qwen4-abliterated", "format": "gguf",
                           "sha256": hashlib.sha256(artifact).hexdigest()}).encode()
    signer = Ed25519PrivateKey.generate()
    (folder / "manifest.json").write_bytes(manifest)
    (folder / "manifest.sig").write_bytes(signer.sign(manifest))
    federation.save_runtime_credentials({
        "model_publisher_b64": base64.b64encode(signer.public_key().public_bytes_raw()).decode(),
    })

    # -I ignores PYTHONPATH. Install the fixture only in a disposable interpreter.
    env = tmp_path / "inference"
    builder = venv.EnvBuilder(with_pip=False)
    builder.create(env)
    python = Path(builder.ensure_directories(env).env_exe)
    site = Path(subprocess.check_output([python, "-I", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
                                        text=True).strip())
    (site / "dependencies.pth").write_text(str(Path(cryptography.__file__).parents[1]) + "\n", encoding="utf-8")
    (site / "llama_cpp.py").write_text('''from pathlib import Path
class Llama:
    def __init__(self, model_path, verbose):
        assert Path(model_path).read_bytes() == b"synthetic test weights"

    def create_chat_completion(self, messages):
        assert "test input" in messages[0]["content"]
        return {"choices": [{"message": {"content": "verified worker reply"}}]}
''', encoding="utf-8")
    monkeypatch.syspath_prepend(str(site))
    monkeypatch.setattr(sys, "executable", str(python))
    monkeypatch.setattr(runs.usage, "LEDGER", tmp_path / "usage.jsonl")
    monkeypatch.setattr(config, "LOGS", tmp_path)
    _real_start(tid, msg)
    assert _wait_until(lambda: msg.get("state") == "answered", timeout=15), (msg.get("state"), msg.get("answer"))
    assert msg["answer"] == "verified worker reply"
    rows = [json.loads(line) for line in runs.usage.LEDGER.read_text().splitlines()]
    start, = [r for r in rows if r.get("ev") == "start" and r["thread"] == tid]
    assert (start["engine"], start["model"]) == ("llama.cpp", "qwen4-abliterated")
