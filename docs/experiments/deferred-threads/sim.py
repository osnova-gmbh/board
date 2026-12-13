"""Drives the test board on port 7931 as the user."""
import json, sys, time, urllib.request
P = 7931
H = {"Origin": f"http://127.0.0.1:{P}", "Content-Type": "application/json", "Cookie": f"board_session_{P}=simsession"}
W = "/tmp/claude-0/-home-user-board/770c90e1-3dc1-5ddc-bed2-088a1772ad3f/scratchpad/sim/work"

def post(path, body):
    r = urllib.request.Request(f"http://127.0.0.1:{P}{path}", json.dumps(body).encode(), H)
    try:
        return json.loads(urllib.request.urlopen(r, timeout=30).read() or b"{}")
    except urllib.error.HTTPError as e:
        return {"http": e.code, **json.loads(e.read() or b"{}")}

def state():
    r = urllib.request.Request(f"http://127.0.0.1:{P}/api/state", headers=H)
    return json.loads(urllib.request.urlopen(r, timeout=30).read())

def new(title, first, sw=None):
    b = {"title": title, "first_message": first, "cwd": W, "engine": "claude", "size": "small"}
    if sw:
        b["start_when"] = sw
    r = post("/api/threads/new", b)
    assert r.get("ok"), r
    return r["thread"]

def row(st, tid):
    t = st["threads"][tid]
    sw = t.get("startWhen") or {}
    return (f"{tid} status={t.get('status')} run={t.get('run')} complete={t.get('complete')} "
            f"claims={t.get('claimsDone')} disc={t.get('discarded')} done={str(t.get('done') or '')[:40]!r} "
            f"sw={sw.get('text')!r} blocked={sw.get('blocked')!r} needs={str(t.get('needs') or '')[:70]!r}")

def show(tids, title=""):
    st = state()
    print("--", title, time.strftime("%H:%M:%S"))
    for k in tids:
        print("  ", row(st, k))
    return st

def wait_for(pred, secs=60, step=1):
    end = time.time() + secs
    while time.time() < end:
        st = state()
        if pred(st):
            return st
        time.sleep(step)
    return None
