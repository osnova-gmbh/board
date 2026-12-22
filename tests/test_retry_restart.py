"""Run each queue turn in a fresh interpreter on the same isolated SQLite store."""

import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time


def test_silence_cloud_error_and_crash_share_one_budget_across_restarts(tmp_path):
    env = dict(
        os.environ,
        BOARD_DATA=str(tmp_path / "data"),
        BOARD_SETTINGS=str(tmp_path / "settings.json"),
        BOARD_AUTHORITY=str(tmp_path / "authority.json"),
        BOARD_POLICY=str(tmp_path / "policy.json"),
        BOARD_CANARY="0",
        BOARD_SELF_UPDATE="0",
        BOARD_WATCH_EVERY_S=".1",
        BOARD_CLAUDE=str(tmp_path / "missing"),
    )
    for turn in range(5):
        # Only the two silence turns use a compressed watchdog. A slow
        # process exit check must not turn a crash or error into a stall.
        env["BOARD_STALL_QUIET_S"] = "5" if turn in (0, 3) else "60"
        subprocess.run(
            [sys.executable, "-I", __file__, str(turn)], cwd=Path(__file__).resolve().parents[1], env=env, check=True, timeout=90
        )


def run_turn():
    # Keep admission in the real queue until the fixture provider takes the message.
    sys.path.insert(0, str(Path.cwd()))
    from board import config, store, runs, threads, limits, rounds

    d = Path(os.environ["BOARD_DATA"]).parent
    assert config.DATA == d / "data"
    i = int(sys.argv[1])
    tid = "T1"
    if not i:
        t = dict(
            id=tid,
            engine="claude",
            cloud=True,
            cloudProvider="claude",
            status="working",
            driver="board",
            title="test",
            run="idle",
            cwd=str(d),
            options=[],
            waitingProbe="reserved",
        )
        store.state.update(threads={tid: t}, messages=[], permissions=[])
        threads.enqueue(tid, "Check the isolated fixture.", auto=True, by_orch=True)
    else:
        t = store.state["threads"][tid]
        r = t["retry"]
        assert r == json.loads((d / "observed").read_text()) and r["attempts"] == i
        print("reload", os.getpid(), r, flush=True)
        t["waitingProbe"] = "reserved"

        def sweep(now):
            return limits.resume_due(now) + runs.auto_continue_due(now)

        assert not sweep("2000-01-01T00:00:00Z")
        if i == 4:
            for _ in range(2):
                assert not sweep("2099-01-01T00:00:00Z")
            pending = store.state["orchEvents"]["pending"]
            print("pending", pending)
            assert len([e for e in pending if e["decision"] == "handoff"]) == 1 and not t.get("needs") and len(store.state["messages"]) == 4
            # Completed ORCH rounds with no response must not turn a retry into an owner question.
            store.state["messages"].append(dict(id="round", thread="ORCH", state="answered", at=store.now()))
            with store.lock:
                rounds.box()["seen"][tid] = dict(misses=2, msg="round", handoff=dict(t["handoff"]))
                rounds.reconcile_handoffs(time.time(), available_cloud=frozenset())
            assert t.get("handoff") and not t.get("needs")
            sys.exit()
        assert sweep(r["nextTry"]) == [tid]
        assert sweep(r["nextTry"]) == []
    (m,) = [m for m in store.state["messages"] if m["state"] == "queued"]
    t.pop("waitingProbe")
    m.update(state="running", startedAt=store.now())
    t["run"] = "running"
    log = d / f"{i}.log"
    writer = """
import sys,json,time
def emit(**event): print(json.dumps(event),flush=True)
i=int(sys.argv[1])
emit(type='system',subtype='init')
if i!=2: emit(type='assistant',message={'content':[{'type':'text','text':'fixture progress'}]})
if i==1: emit(type='result',is_error=True,subtype='error',result='transient relay error')
if i in (0,3):
 for n in range(200):
  for k in ('board.call','board.usage','board.call_end'): emit(type=k,kind='cloud-helper',callId=str(n),facts={'engine':'claude'})
  time.sleep(.15)
"""
    with log.open("wb") as out:
        p = subprocess.Popen(
            [sys.executable, "-I", "-c", writer, str(i)], stdout=out, stderr=subprocess.STDOUT, start_new_session=os.name != "nt"
        )
    store.procs[tid] = p
    threading.Thread(target=p.wait).start()
    try:
        runs.read_run(tid, m, p.pid, log)
    finally:
        if p.poll() is None:
            p.kill()
        p.wait()
    r = t.get("retry", {})
    print("round", i + 1, m["state"], m.get("stalled"), len(log.read_text().splitlines()), p.returncode, r, t.get("needs"), flush=True)
    assert m["state"] == "failed" and r["attempts"] == i + 1 and r["lastFailure"] == ["silence", "cloud", "crash", "silence"][i], (m, t)
    if i in (0, 3):
        # The stall stopped the silent run before its 200 rounds were through (all of them would be 602 lines). Not
        # p.returncode: the board's own liveness check reaps its child with waitpid, and when it gets there first
        # Popen can no longer read the status and reports 0 (22 Dec: under the pre-push hook's load it did).
        lines = log.read_text().splitlines()
        assert m["stalled"] and p.poll() is not None and len(lines) < 602, (m, len(lines), p.returncode)
        assert log.read_text().count("board.call_end") > 5
    if i < 3:
        assert r["nextTry"] == (t["limit"]["until"] if i != 2 else t["autoContinue"]["due"])
    else:
        assert r["exhausted"] == "run" and not r["nextTry"] and t["handoff"]
    store.flush()
    (d / "observed").write_text(json.dumps(r))


if __name__ == "__main__":
    run_turn()
