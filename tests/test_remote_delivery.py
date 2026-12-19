"""Real Board HTTP, durable receipts and queue recovery across interpreter restarts."""
import http.client
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import threading
from http.server import ThreadingHTTPServer

ROOT = pathlib.Path(__file__).resolve().parents[1]
TEXT = "  ONLY the top header · green\n[attached: header.png]\n"


def test_rejected_then_recovered(tmp_path):
    for phase in ("queue", "observe", "deliver", "historical"):
        subprocess.run([sys.executable, "-I", __file__, phase], check=True, cwd=ROOT, timeout=40,
                       env={**os.environ, "BOARD_DATA": str(tmp_path)})


def post(server, path, **body):
    from board import config
    host = f"127.0.0.1:{config.PORT}"
    connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
    if path == "/api/send":
        body["via"] = "typed"
    connection.request("POST", path, json.dumps({"thread": "T886", **body}),
                       {"Host": host, "Authorization": "Bearer " + os.environ["BOARD_MOBILE_BEARER_TOKEN"],
                        "Content-Type": "application/json"})
    response = connection.getresponse()
    result = response.status, json.loads(response.read())
    connection.close()
    return result


def exercise(phase):
    sys.path.insert(0, str(ROOT))
    from board import cloudturns, config, decisions, delivery, runs, store, web
    os.environ["BOARD_MOBILE_BEARER_TOKEN"] = os.urandom(24).hex()
    tid = "T886"
    if phase == "historical":
        historical()
        return
    path = cloudturns.guard(tid)
    with ThreadingHTTPServer(("127.0.0.1", 0), web.H) as server:
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        if phase == "queue":
            t = store.state["threads"][tid] = dict(id=tid, driver="board", cloud=True, cloudProvider="codex",
                                                  engine="codex", run="idle", runId="r1", status="working",
                                                  title="header", cloudSid="native", cwd=str(config.DATA))
            # An actual relay process holds the guard before the HTTP request is admitted.
            cfg = dict(thread=tid, run="r1", message="prior", request_guard=str(path), session="native")
            child = subprocess.run([sys.executable, "-c", "import json,sys; from board import cloudturns; "
                                    "cloudturns.claim(json.loads(sys.argv[1]))", json.dumps(cfg)], check=True)
            assert child.returncode == 0
            status, body = post(server, "/api/send", text=TEXT, request_id="first")
            assert status == 200, body
            msg = store.state["messages"][-1]
            assert msg["id"] == body["id"] and msg["principal"] == "user"
            cloudturns.receipt(path, message=msg["id"], status="refused-active")
            t.update(run="running", log=str(config.LOGS / "T886-r1.jsonl"))
            msg["state"] = "running"
            pathlib.Path(t["log"]).write_text(json.dumps({"type": "result", "is_error": True,
                                                         "result": delivery.REFUSAL}) + "\n")
            runs.read_run(tid, msg, cloudturns.get_guard(tid)["watcher_pid"], t["log"])
            assert not (path / "request.json").exists()
            assert msg["state"] == "queued" and "answer" not in msg, msg
            assert t["needs"] == delivery.WAIT
            assert post(server, "/api/continue")[0] == 200
            assert store.state["messages"][-1]["principal"] == "board"
            assert post(server, "/api/send", text="second", request_id="second")[0] == 200
            store.flush()
        else:
            t = store.state["threads"][tid]
            queued = [m for m in store.state["messages"] if m["thread"] == tid]
            msg = delivery.next_message(queued)
            assert msg["text"] == TEXT and msg["remoteWait"]
            assert post(server, "/api/send", text=TEXT, request_id="first")[1]["id"] == msg["id"]
            assert post(server, "/api/status", status="done")[0] == 409
            assert decisions.auto_accept_guard_violation(tid, t, "")[0] == "user_pending"
            with sqlite3.connect(config.DATA / "board.db") as db:
                assert db.execute("SELECT outcome FROM outbox").fetchall() == [("waiting for remote turn",)]
                assert db.execute("SELECT idempotency_key FROM inbox WHERE op='deliver'").fetchall() == [(msg["id"],)]
                assert db.execute("SELECT idempotency_key FROM inbox WHERE op='send' ORDER BY seq").fetchall() == [("first",), ("second",)]
                assert db.execute("SELECT count(*) FROM inbox WHERE op='continue'").fetchone() == (1,)
            info = cloudturns.request_info(tid)
            assert info["can_abandon"], info
            record = delivery.rejected(tid, t, msg)
            turn = {"id": "other", "status": "inProgress" if phase == "observe" else "completed"}
            with store.lock:
                delivery.resolve(tid, info, record, {"session": "native", "history": [{"turn": turn}]}, None)
            if phase == "observe":
                assert cloudturns.has_guard(tid) and msg["blockingTurn"] == "other" and not runs.stranded()
            else:
                assert not cloudturns.has_guard(tid) and not cloudturns.reason(tid, t, msg["id"])
                assert TEXT in runs.opening(tid, msg)
                cfg = dict(thread=tid, message=msg["id"], request_guard=str(path), session="native")
                cloudturns.completed(cloudturns.claim(dict(cfg, run="r2")))
                assert cloudturns.reason(tid, t, msg["id"])
                msg.update(state="answered", answer="done")
                assert delivery.next_message(queued[1:])["text"] == "second"
                store.save_and_push()
                with sqlite3.connect(config.DATA / "board.db") as db:
                    assert db.execute("SELECT outcome FROM outbox").fetchall() == [("answered",)]
        server.shutdown()


def historical():
    from board import cloudturns, config, delivery, runs, store, web
    for tid, status in (("T623", "done"), ("T640", "working"), ("T722", "done")):
        store.state["threads"][tid] = dict(id=tid, status=status, complete=True)
        store.state["messages"].extend([
            dict(thread=tid, id=tid + "-5580", state="failed", principal="user", text=TEXT, answer="thread/resume failed"),
            dict(thread=tid, id=tid + "-5633", state="answered", principal="user" if tid == "T722" else "board",
                 text=TEXT if tid == "T722" else "continue", answer="done")])
    store.save_and_push()
    delivery.backfill()
    delivery.backfill()
    assert store.state["threads"]["T623"]["status"] == "need"
    assert "Undelivered instruction" in store.state["threads"]["T623"]["needs"]
    assert store.state["threads"]["T640"]["status"] == "working"
    assert delivery.pending("T623") and not delivery.pending("T722")
    assert store.state["threads"]["T722"]["status"] == "done"
    # Manual user close ("by=you") takes precedence: dismisses historical undelivered instructions and closes.
    with ThreadingHTTPServer(("127.0.0.1", 0), web.H) as server:
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        host = f"127.0.0.1:{config.PORT}"
        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
        conn.request("POST", "/api/status", json.dumps({"thread": "T623", "status": "done", "by": "you"}),
                     {"Host": host, "Origin": "http://" + host, "Cookie": f"{web.COOKIE}={config.SESSION}",
                      "Content-Type": "application/json"})
        resp = conn.getresponse()
        assert resp.status == 200 and json.loads(resp.read()) == {"ok": True}
        conn.close()
        assert store.state["threads"]["T623"]["status"] == "done"
        assert not delivery.pending("T623")
        assert "undelivered" not in store.state["threads"]["T623"]
        # Running thread: user Done stops the run, drops pending messages, and keeps status=done.
        t_run = store.state["threads"]["T624"] = dict(id="T624", driver="board", status="working", run="running", runId="r9")
        m_run = dict(thread="T624", id="m624", principal="user", text="do work", state="running")
        m_q = dict(thread="T624", id="m624q", principal="user", text="queued work", state="queued")
        note = dict(thread="T624", id="m624n", principal="thread:T832", text="thread note", state="queued")
        store.state["messages"].extend([m_run, m_q, note])
        assert delivery.pending("T624")
        stopped = []
        orig_stop = runs.stop_run
        runs.stop_run = lambda tid: stopped.append(tid)
        try:
            conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
            conn.request("POST", "/api/status", json.dumps({"thread": "T624", "status": "done", "by": "you"}),
                         {"Host": host, "Origin": "http://" + host, "Cookie": f"{web.COOKIE}={config.SESSION}",
                          "Content-Type": "application/json"})
            resp = conn.getresponse()
            assert resp.status == 200 and json.loads(resp.read()) == {"ok": True}
            conn.close()
        finally:
            runs.stop_run = orig_stop
        assert stopped == ["T624"]
        assert t_run["status"] == "done" and not delivery.pending("T624")
        assert m_q["state"] == "stopped" and m_q["dropped"] is True
        assert m_run["dropped"] is True and not note.get("dropped")
        server.shutdown()
    store.save_and_push()
    tid = "T723"
    t = store.state["threads"][tid] = dict(id=tid, cloud=True, cloudProvider="codex", engine="codex",
                                           cloudSid="native", runId="r3", cwd=str(config.DATA), status="working")
    msg = dict(thread=tid, id="third", principal="user", text=TEXT, state="queued", remoteWait=1, deliveryId="third")
    store.state["messages"].append(msg)
    path = cloudturns.guard(tid)
    cloudturns.claim(dict(thread=tid, run="r3", message="third", request_guard=str(path), session="native"))
    cloudturns.receipt(path, status="refused-active")
    record = delivery.rejected(tid, t, msg)
    config.SETTINGS_FILE = config.DATA / "continuity.json"
    config.SETTINGS_FILE.write_text(json.dumps({"continuity": {"enabled": True, "order": {"work": ["codex", "pi", "claude"]}}}))
    with store.lock:
        delivery.resolve(tid, {"run": "r3"}, record, {}, {"pi"})
        assert cloudturns.has_guard(tid) and msg["alerted"] and t["cloudProvider"] == "codex"
        delivery.resolve(tid, {"run": "r3"}, record, {}, {"pi", "claude"})
        assert not cloudturns.has_guard(tid) and t["cloud"] and t["cloudProvider"] == "claude"
        assert msg["text"] == TEXT and msg["state"] == "queued"


if __name__ == "__main__":
    exercise(sys.argv[1])
