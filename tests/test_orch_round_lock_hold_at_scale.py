"""The orchestrator's review round and the watchdog's PR recovery hold store.lock briefly on a big board.

rounds.attention() went over every open thread and, per thread, scanned all messages several times (queued?, last
message, failed review, last change, the pull requests its answer names): 2.3 s under store.lock on a 1,200-thread /
50,000-message board, every round, and the watchdog's check_pr_recovery did the same each minute (0.6 s). Every request
that needs the lock (the page, sends, the cookie handoff) waited that long. Runs the real board code in a fresh
interpreter with an isolated BOARD_DATA; the grouped pass must give the same items as the per-thread scans.
"""
import json
import os
from pathlib import Path
import subprocess
import sys

SCRIPT = r"""
import json, sys, time
sys.path.insert(0, sys.argv[1])
from board import rounds, settle, store, watchdog
old = "2026-11-02T10:00:00Z"
threads = {"ORCH": {"id": "ORCH", "title": "orchestrator", "status": "need", "driver": "board", "run": "idle"}}
messages = []
for i in range(1, 1201):
    tid = f"T{i:04d}"
    status = "done" if i <= 960 else ("working" if i % 10 == 0 else "need")
    threads[tid] = {"id": tid, "title": f"thread {i}", "status": status, "driver": "board", "run": "idle",
                    "updated": old, "cwd": sys.argv[2], "needs": "" if i % 3 else "check the branch"}
for k in range(50000):
    i = 1 + k % 1200
    tid = f"T{i:04d}"
    m = {"id": f"m{k:06d}", "thread": tid, "principal": "user", "state": "answered", "text": "do it",
         "at": old, "answeredAt": old, "answer": f"DONE: step {k}\nLEFT: none"}
    if k >= 48800 and i % 7 == 0:
        m.update(reviewThread="R" + tid, answer="VERDICT: concerns\nMUST FIX: the test")
    if k >= 48800 and i % 11 == 0:
        m["answer"] += f"\nhttps://github.com/osnova-gmbh/board/pull/{i}"
    if k >= 48800 and i % 13 == 0:
        m["state"] = "stopped"
    messages.append(m)
messages.append({"id": "q1", "thread": "T1001", "principal": "user", "state": "queued", "text": "next", "at": old})
store.state.update(threads=threads, messages=messages)
rounds.PR_CHECK = lambda pr: ""          # no gh: the lock hold is what is measured
now = time.time()

def per_thread():
    with store.lock:
        return {tid: [rounds.thread_items(tid, t, now), rounds.prs_of(tid, t), rounds.last_message(tid)]
                for tid, t in store.state["threads"].items() if tid != "ORCH"}

def grouped():
    with store.lock, rounds.indexed():
        return {tid: [rounds.thread_items(tid, t, now), rounds.prs_of(tid, t), rounds.last_message(tid)]
                for tid, t in store.state["threads"].items() if tid != "ORCH"}

plain, fast = per_thread(), grouped()
times = []
for _ in range(3):
    t = time.perf_counter()
    items = rounds.attention(now, [])
    times.append((time.perf_counter() - t) * 1e3)
# Only the queued thread asks for a routine verify. Losing its queued message would dispatch it.
for tid, thread in threads.items():
    thread["needs"] = "verify" if tid == "T1001" else "Deploy to production?"
sweeps = []
assert settle.enabled()
for _ in range(3):
    t = time.perf_counter()
    assert settle.sweep(now_s=now) == []
    sweeps.append((time.perf_counter() - t) * 1e3)
wd = []
for _ in range(3):
    t = time.perf_counter()
    watchdog.check_pr_recovery(now_s=now, limit=1)
    wd.append((time.perf_counter() - t) * 1e3)
print("RESULT " + json.dumps({"same": plain == fast, "listed": sum(1 for v in fast.values() if v[0]),
                              "prs": sum(len(v[1]) for v in fast.values()), "items": len(items),
                              "sweep_ms": sorted(sweeps), "attention_ms": sorted(times), "watchdog_ms": sorted(wd)}, default=str))
"""


def test_review_round_and_pr_recovery_group_messages_once_per_pass(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    (data / "settings.json").write_text("{}", encoding="utf-8")
    env = dict(os.environ, BOARD_DATA=str(data), BOARD_SETTINGS=str(data / "settings.json"), BOARD_CANARY="0",
               BOARD_SELF_UPDATE="0", BOARD_CLEANUP="0")
    root = Path(__file__).resolve().parents[1]
    out = subprocess.run([sys.executable, "-I", "-c", SCRIPT, str(root), str(tmp_path)], cwd=root, env=env,
                         check=True, capture_output=True, text=True, timeout=600).stdout
    got = json.loads([ln for ln in out.splitlines() if ln.startswith("RESULT ")][-1][len("RESULT "):])
    assert got["same"], "the grouped pass must list exactly what the per-thread scans list"
    assert got["listed"] > 100 and got["prs"] > 10 and got["items"] > 100, got
    # 2.3 s before; the grouped pass is ~0.15 s here
    assert got["attention_ms"][1] < 600, got
    assert got["watchdog_ms"][1] < 300, got
    assert got["sweep_ms"][1] < 300, got
