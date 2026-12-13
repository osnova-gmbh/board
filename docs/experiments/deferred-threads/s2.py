import sys; sys.path.insert(0, sys.argv[1]); from sim import *
# A's PR: osnova-gmbh/board#250 is merged, #178 was closed without a merge
for pr, name in (("osnova-gmbh/board#250", "merged"), ("osnova-gmbh/board#178", "closed")):
    b = new(f"branch B ({name})", "B: the PR merged, go on. FAKE_RESULT=B", [{"pr": pr}])
    r = post("/api/threads/new", {"title": f"branch C ({name})", "first_message": "C: the PR failed, repair. FAKE_RESULT=C",
             "cwd": W, "engine": "claude", "size": "small", "start_when": [{"pr": pr, "is": "closed"}]})
    print(name, "C refused:", r)
    r2 = post("/api/threads/new", {"title": f"branch C2 ({name})", "first_message": "C2", "cwd": W, "engine": "claude",
              "size": "small", "start_when": [{"pr": pr, "is": "failed"}]})
    print(name, "C2 refused:", r2)
    print(name, "B =", b)
time.sleep(20)
st = show([k for k in state()["threads"] if k not in ("ORCH", "T01", "T02", "T03", "T04")], "after 20s")
