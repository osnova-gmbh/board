import sys, subprocess; sys.path.insert(0, sys.argv[1]); from sim import *
mode = sys.argv[2]
a = new(f"restart chain 1 {mode}", f"R{mode}1: first. FAKE_SLEEP=4 FAKE_RESULT=VALUE=1")
b = new(f"restart chain 2 {mode}", f"R{mode}2: second. FAKE_SLEEP=15 FAKE_RESULT=VALUE=2", [{"thread": a, "is": "goal_reached"}])
c = new(f"restart chain 3 {mode}", f"R{mode}3: third. FAKE_SLEEP=4 FAKE_RESULT=VALUE=3", [{"thread": b, "is": "goal_reached"}])
d = new(f"restart chain 4 {mode}", f"R{mode}4: fourth. FAKE_RESULT=VALUE=4", [{"thread": c, "is": "goal_reached"}])
ids = [a, b, c, d]
wait_for(lambda st: st["threads"][b].get("run") == "running", 40)
show(ids, "B running: restart now")
print(subprocess.run([sys.argv[1] + "/restart.sh", mode], capture_output=True, text=True).stdout)
show(ids, "after restart")
for i in range(12):
    time.sleep(5); st = show(ids, f"+{5*(i+1)}s")
    if all(st["threads"][k].get("complete") for k in ids): break
