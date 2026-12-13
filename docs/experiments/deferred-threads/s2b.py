import sys, json, subprocess; sys.path.insert(0, sys.argv[1]); from sim import *
def nw(title, first, sw, otherwise=None):
    b = {"title": title, "first_message": first, "cwd": W, "engine": "claude", "size": "small", "start_when": sw}
    if otherwise: b["otherwise"] = otherwise
    r = post("/api/threads/new", b); assert r.get("ok"), r; return r["thread"]
b1 = nw("branch B: PR 1 merged", "B1 FAKE_RESULT=b1", [{"pr": "sim/repo#1"}], "discard")
c1 = nw("branch C: PR 1 closed", "C1 FAKE_RESULT=c1", [{"pr": "sim/repo#1", "is": "closed"}], "discard")
b2 = nw("branch B: PR 2 merged", "B2 FAKE_RESULT=b2", [{"pr": "sim/repo#2"}], "discard")
c2 = nw("branch C: PR 2 closed", "C2 FAKE_RESULT=c2", [{"pr": "sim/repo#2", "is": "closed"}], "discard")
x = new("dead chain 1", "X FAKE_RESULT=x", [{"at": "2030-01-01T00:00"}])
y = new("dead chain 2", "Y FAKE_RESULT=y", [{"thread": x}])
z = new("dead chain 3", "Z FAKE_RESULT=z", [{"thread": y}])
ids = [b1, c1, b2, c2, x, y, z]
time.sleep(12)
subprocess.run(["node", sys.argv[1] + "/shot.js", sys.argv[1] + "/page2.png"], capture_output=True)
p = json.load(open(sys.argv[1] + "/prs.json")); p["sim/repo#1"]["state"] = "MERGED"; p["sim/repo#2"]["state"] = "CLOSED"
json.dump(p, open(sys.argv[1] + "/prs.json", "w")); print("PR 1 merged, PR 2 closed")
print(post("/api/threads/start-when", {"thread": x, "action": "discard"}))
time.sleep(25); show(ids, "after discard")
wait_for(lambda st: all(not st["threads"][k].get("startWhen") for k in (b1, c1, b2, c2)), 230, 5)
time.sleep(8); show(ids, "after the PR checks")
st = state(); print("events:", [(e["thread"], e["decision"]) for e in (st.get("events") or {}).get("pending", [])] if isinstance(st.get("events"), dict) else "?")
