import sys; sys.path.insert(0, sys.argv[1]); from sim import *
a = new("fan-out left", "Left half. FAKE_SLEEP=3 FAKE_RESULT=VALUE=5")
b = new("fan-out right", "Right half. FAKE_SLEEP=8 FAKE_RESULT=VALUE=7")
c = new("fan-in", "Join both halves. FAKE_RESULT=joined", [{"thread": a, "is": "goal_reached"}, {"thread": b, "is": "goal_reached"}])
ids = [a, b, c]
for i in range(8):
    time.sleep(3); show(ids, f"t+{3*(i+1)}s")
print(json.dumps(ids))
