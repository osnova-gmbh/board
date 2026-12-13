import sys; sys.path.insert(0, sys.argv[1]); from sim import *
a = new("fail chain 1", "F1: this step crashes. FAKE_FAIL")
b = new("fail chain 2", "F2: FAKE_RESULT=x", [{"thread": a, "is": "goal_reached"}])
c = new("fail chain 3", "F3: FAKE_RESULT=y", [{"thread": b, "is": "goal_reached"}])
x = new("discard chain 1", "D1: waits for a date far away. FAKE_RESULT=x", [{"at": "2030-01-01T00:00"}])
y = new("discard chain 2", "D2: FAKE_RESULT=y", [{"thread": x}])
z = new("discard chain 3", "D3: FAKE_RESULT=z", [{"thread": y}])
time.sleep(3)
print(post("/api/threads/start-when", {"thread": x, "action": "discard"}))
time.sleep(25)
show([a, b, c, x, y, z], "after 28s")
st = state()
for k in (a, b, c, x, y, z):
    t = st["threads"][k]; print(k, "options:", [o.get("label") for o in t.get("options") or []], "| lastDecision:", (t.get("lastDecision") or {}).get("short"))
