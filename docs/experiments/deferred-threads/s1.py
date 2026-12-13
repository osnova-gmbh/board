import sys; sys.path.insert(0, sys.argv[1]); from sim import *
a = new("chain step 1", "Step 1: start the count. FAKE_RESULT=VALUE=1")
b = new("chain step 2", "Step 2: take the previous step's VALUE and add 10. FAKE_ADD=10", [{"thread": a, "is": "goal_reached"}])
c = new("chain step 3", "Step 3: take the previous step's VALUE and add 100. FAKE_ADD=100", [{"thread": b, "is": "goal_reached"}])
d = new("chain step 4", "Step 4: take the previous step's VALUE and add 1000. FAKE_ADD=1000", [{"thread": c, "is": "goal_reached"}])
ids = [a, b, c, d]
show(ids, "made")
for i in range(12):
    time.sleep(5); show(ids, f"t+{5*(i+1)}s")
print(json.dumps(ids))
