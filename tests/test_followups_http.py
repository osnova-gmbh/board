"""Real HTTP, scheduled scans, disk writes and process reloads for recorded results."""
import contextlib
import http.cookiejar
import json
import os
import pathlib
import socket
import subprocess
import sys
import time
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from board.db import SqliteBoardStore
# A passive observer runs after the production followups.watch in orch.events_loop.
# No HTTP handler, watcher or persistence implementation is replaced.
BOOT = '''
import json, pathlib, sys
sys.path.insert(0, sys.argv[1])
from board import app, config, orch, store
count = 0
def checkpoint():
    global count
    store.save_and_push()
    store.flush()
    count += 1
    with store.lock:
        snapshot = {"cycles": count, "followups": store.state["threads"]["T05"].get("followups")}
    target = config.DATA / "cycles.json"
    temporary = target.with_suffix(".tmp")
    temporary.write_text(json.dumps(snapshot), encoding="utf-8")
    temporary.replace(target)
orch.WATCHES.append(checkpoint)
app.main()
'''


def wait_for(check, log, timeout=35):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        result = check()
        if result:
            return result
        time.sleep(0.1)
    raise AssertionError(log.read_text(encoding="utf-8", errors="replace"))


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


@contextlib.contextmanager
def running(data):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    assert port != 7820
    env = {k: v for k, v in os.environ.items() if not k.startswith("BOARD_")}
    env.update(BOARD_PORT=str(port), BOARD_DATA=str(data), BOARD_SETTINGS=str(data / "settings.json"),
               BOARD_AUTHORITY=str(data / "authority.md"), BOARD_SELF_UPDATE="0", BOARD_CLEANUP="0",
               BOARD_NO_BROWSER="1", BOARD_POLICY="strict")
    (data / "cycles.json").unlink(missing_ok=True)
    log = data / "server.log"
    with log.open("w", encoding="utf-8") as output, subprocess.Popen(
        [sys.executable, "-I", "-c", BOOT, str(ROOT)], cwd=ROOT, env=env, stdout=output, stderr=output,
    ) as proc:
        try:
            wait_for(lambda: read_json(data / "cycles.json"), log)
            yield f"http://127.0.0.1:{port}", log
        finally:
            proc.terminate()
            proc.wait(timeout=10)
    assert "Traceback" not in log.read_text(encoding="utf-8")
    assert "followups:" not in log.read_text(encoding="utf-8")


def request(url, path, body=None):
    raw = json.dumps(body).encode() if body is not None else None
    assert url.startswith("http://127.0.0.1:")
    req = urllib.request.Request(url + path, data=raw, headers={"Origin": url, "Content-Type": "application/json"})  # noqa: S310
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    if body is None:
        with opener.open(url + "/login", timeout=5) as login:
            assert login.status == 200
    with opener.open(req, timeout=5) as response:
        assert response.status == 200
        return json.load(response)


def test_record_survives_http_scans_persistence_restart_and_new_report(tmp_path):
    data = tmp_path
    thread = dict(id="T05", title="research: synthetic durability", research=True, status="done", run="idle",
                  goal="synthetic", cwd=str(data), driver="board", options=[], needs="")
    child = dict(id="T30", title="existing action", status="done", run="idle", cwd=str(data), driver="board",
                 followUpOf={"thread": "T05", "action": "2"})
    state = {"threads": {"T05": thread, "T30": child}, "messages": [
        dict(id="m0", thread="T05", state="answered", text="synthetic research", subtitle="finished report",
             answer="Research complete without a follow-ups block.")], "permissions": []}
    (data / "state.json").write_text(json.dumps(state), encoding="utf-8")
    # Delay external orchestration beyond the test; production event collection still runs.
    (data / "settings.json").write_text(json.dumps({"ci_watch": False, "events": {
        "levels": {"test": {"delay_s": 86400}}, "defaults": {"followups": "test"}}}), encoding="utf-8")
    digest = dict(thread="T05", found="Synthetic findings", recommends="Preserve both links", costs="small",
                  actions=[dict(id="1", title="local implementation", goal="Implement locally", size="small"),
                           dict(id="2", title="production deploy", goal="Deploy to production", after=["1"])])
    with running(data) as (url, log):
        result = request(url, "/api/threads/follow-ups", digest)
        print("POST /api/threads/follow-ups", json.dumps(result))
        assert result["ok"] is True
        recorded = request(url, "/api/state")["threads"]["T05"]["followups"]
        assert [a["where"] for a in recorded["actions"]] == ["starts", "user"]
        assert recorded["actions"][1]["thread"] == "T30"
        start = read_json(data / "cycles.json")["cycles"]
        checkpoint = wait_for(lambda: (v if (v := read_json(data / "cycles.json")).get("cycles", 0) >= start + 2 else None), log)
        assert checkpoint["followups"] == recorded
        persisted = SqliteBoardStore(data / "board.db").read_state()
        assert persisted is not None and persisted["threads"]["T05"]["followups"] == recorded
        assert request(url, "/api/state")["threads"]["T05"]["followups"] == recorded
        print("scheduled scans after POST:", checkpoint["cycles"] - start, "disk and HTTP digest preserved")
    with running(data) as (url, log):
        checkpoint = wait_for(lambda: (v if (v := read_json(data / "cycles.json")).get("cycles", 0) >= 2 else None), log)
        assert checkpoint["followups"] == recorded
        assert request(url, "/api/state")["threads"]["T05"]["followups"] == recorded
        disk = SqliteBoardStore(data / "board.db").read_state()
        assert disk is not None
        assert disk["threads"]["T05"]["followups"] == recorded
        assert disk["threads"]["T30"]["followUpOf"] == {"thread": "T05", "action": "2"}
        assert disk["threads"]["T05"]["status"] == "done"
        print("restart/reload: 2 scheduled scans; classifications, action/thread link and closure preserved")
    # A genuinely new valid report arrives while the isolated process is stopped.
    disk["messages"].append(dict(id="m1", thread="T05", state="answered", text="updated synthetic report",
        subtitle="updated report", answer='```follow-ups\n' + json.dumps({**digest, "found": "New valid report"}) + '\n```'))
    SqliteBoardStore(data / "board.db").write_state(disk)
    with running(data) as (url, log):
        fresh = request(url, "/api/state")["threads"]["T05"]["followups"]
        assert fresh["found"] == "New valid report" and fresh["sig"] != "recorded"
        assert fresh["actions"][1]["thread"] == "T30"
        assert [a["where"] for a in fresh["actions"]] == ["starts", "user"]
        wait_for(lambda: read_json(data / "cycles.json").get("cycles", 0) >= 2, log)
        assert request(url, "/api/state")["threads"]["T05"]["followups"] == fresh
        latest = SqliteBoardStore(data / "board.db").read_state()
        assert latest is not None and latest["threads"]["T05"]["followups"] == fresh
        print("new valid report: superseded once; repeated scan and persistence preserved link/classifications")
