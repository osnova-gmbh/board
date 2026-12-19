"""Scratch driver: torn-guard menu eligibility with adverse controls. Run from a board checkout: pytest -c /dev/null <this> --rootdir=."""
import hashlib, json, os, subprocess, sys, time
from pathlib import Path
import pytest
ROOT = Path(os.environ["PROBE_ROOT"]); sys.path[:0] = [str(ROOT), str(ROOT / "tests"), str(ROOT / "tests" / "browser")]
from playwright.sync_api import expect, sync_playwright
import test_ui_e2e as T
from scale_state_500 import build
FILT = "need" if (ROOT / "board" / "db.py").read_text().find("get_active_cloud_guard") > 0 else "waiting"
SQL = (ROOT / "board" / "db.py").read_text().find("get_active_cloud_guard") > 0

def setup(tmp, variant):
    build(tmp); p = tmp / "state.json"; st = json.loads(p.read_text()); t = st["threads"]["T509"]
    t.update(cloud=True, cloudProvider="codex", cloudSid="remote", cloudPick="m", cloudModel="m", cloudEnv="e", cloudSessionEnv="e",
             run="idle", runId="r1", status="need", cwd=str(tmp))
    t["hold"] = {"by": "user", "why": "wait", "at": t["updated"], "stop": True}
    st["messages"] += [{"id": "q", "thread": "T509", "state": "queued", "text": "w", "at": t["updated"]},
                       {"id": "native-request", "thread": "T509", "state": "failed", "text": "w", "answer": "x", "at": t["updated"]}]
    p.write_text(json.dumps(st))
    th = hashlib.sha256(b"T509").hexdigest()
    cfg = {"thread": "T509", "message": "native-request", "run": "r1", "session": "remote", "model": "m", "environment": "e",
           "request_guard": str(tmp / "cloud-requests" / th)}
    c = subprocess.run([sys.executable, "-c", "import json,sys; from board import cloudturns; cloudturns.claim(json.loads(sys.argv[1]))", json.dumps(cfg)],
                       cwd=ROOT, env={**os.environ, "BOARD_DATA": str(tmp)}, capture_output=True, text=True, timeout=30)
    assert c.returncode == 0, c.stderr
    g = Path(cfg["request_guard"]); launch = tmp / "runs" / "T509-r1"; launch.mkdir(parents=True, exist_ok=True)
    rg = cfg["request_guard"] if variant != "foreign" else str(tmp / "cloud-requests" / ("f" * 64))
    (launch / "run.json").write_text(json.dumps({**cfg, "request_guard": rg, "codex": "u", "standalone": False, "cwd": str(tmp), "text": "w", "stop_file": str(launch / "stop")}))
    (tmp / "logs").mkdir(exist_ok=True); lp = tmp / "logs" / "T509-r1.jsonl"; lp.write_text("")
    if SQL:
        import sqlite3; db = tmp / "board.db"
        pid = json.loads(T.SqliteBoardStore(db).get_active_cloud_guard(th)["payload_json"])["watcher_pid"]
    else:
        pid = json.loads((g / "request.json").read_text())["watcher_pid"]
    sleeper = None
    if variant == "live_pid":
        sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"]); pid = sleeper.pid
    t.update(pid=pid, log=str(lp))
    if variant == "done": t["status"] = "done"
    if variant == "noncloud": t["cloud"] = False
    p.write_text(json.dumps(st))
    if variant == "absent":
        import shutil
        if SQL:
            import sqlite3
            with sqlite3.connect(tmp / "board.db") as con: con.execute("DELETE FROM runs WHERE thread_hash=?", (th,))
        else: shutil.rmtree(g)
        (launch / "run.json").unlink()
    elif variant in ("torn", "live_pid", "foreign", "done", "noncloud"):
        if SQL:
            import sqlite3
            with sqlite3.connect(tmp / "board.db") as con:
                con.execute("UPDATE runs SET payload_json='{' WHERE thread_hash=? AND kind='guard' AND state='active'", (th,))
        else: (g / "request.json").write_text("{")
    return sleeper

# variant -> (menu item expected, can_abandon expected)
CASES = {"torn": (True, True), "live_pid": (True, False), "foreign": (True, False), "absent": (False, False), "done": (False, False), "noncloud": (False, False)}
@pytest.mark.parametrize("variant", list(CASES))
def test_menu(tmp_path, variant):
    sl = setup(tmp_path, variant)
    try:
        with T.server(tmp_path) as (url, _), sync_playwright() as pw:
            b = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM")); page = b.new_context().new_page(); page.goto(url)
            infos = []
            page.on("response", lambda r: infos.append(r.url) if "cloud-request" in r.url else None)
            page.locator('[data-f="%s"]' % ("done" if variant == "done" else FILT)).click()
            t0 = time.time(); page.locator('tr[data-t="T509"]').click(button="right")
            item = page.get_by_role("menuitem", name="abandon local cloud wait", exact=True)
            want, can = CASES[variant]
            if want:
                expect(item).to_be_visible(timeout=5000); lat = time.time() - t0
            else:
                expect(page.get_by_role("menuitem", name="rename", exact=True)).to_be_visible(); page.wait_for_timeout(1500); expect(item).to_have_count(0); lat = -1
            info = page.evaluate("fetch('/api/threads/cloud-request?thread=T509').then(r=>r.json())")
            print(f"PROBE {variant}: item={want} latency={lat:.3f}s info={json.dumps(info)} menu={page.locator('.ctx').inner_text()!r}")
            assert bool(info.get("can_abandon")) is can
            if want and not can:   # abandon must be refused by the server too
                r = page.context.request.post(url + "/api/threads/cloud-request/abandon", data={"thread": "T509", "run": "r1", "version": info.get("version", ""), "reason": "x", "acknowledge_remote_unknown": True}, headers={"Origin": url})
                print(f"PROBE {variant}: abandon->{r.status} {r.text()[:140]}"); assert r.status == 409
            b.close()
    finally:
        if sl: sl.kill()
