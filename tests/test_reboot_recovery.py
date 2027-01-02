"""After the machine restarts, runs saved as running count as cut off and go on by themselves, even when their saved
process id now belongs to another live process; a thread waiting to start on such a run starts once it has answered;
a pull request wait whose last check lies in the future (a clock that ran ahead) is asked again.
Each board loads in its own process on its own BOARD_DATA: no agent is ever started."""
import json
import os
import pathlib
import subprocess
import sys

import pytest

HERE = pathlib.Path(__file__).resolve().parent.parent
pytestmark = pytest.mark.skipif(not pathlib.Path("/proc/sys/kernel/random/boot_id").is_file(),
                                reason="needs a Linux boot id")

CHILD = r"""
import json, sys
sys.path.insert(0, sys.argv[1])
from board import app, config, runs, startwhen, store
assert str(config.DATA) == sys.argv[2], "tests must never touch the real data folder"
started = []
runs.start_run = lambda tid, m: started.append((tid, m["text"]))
out = {"reattach": sorted(r[0] for r in store.REATTACH), "rebooted": getattr(store, "REBOOTED_RUNS", None),
       "bootId": store.state.get("bootId"),
       "threads": {tid: {k: t.get(k) for k in ("run", "pid", "cutOff")} for tid, t in store.state["threads"].items()}}
startwhen.PR_BACKGROUND = False
out["due"] = startwhen.due()
out["continued"] = sorted(app.continue_cut_off())
out["started"] = started
now = 1_800_000_000.0
out["askDue"] = [getattr(startwhen, "_ask_due", lambda c, n, e: None)(c, now, startwhen.PR_EVERY) for c in
                 ({"checked": now - 10}, {"checked": now - startwhen.PR_EVERY}, {}, {"checked": now + 365 * 86400})]
print("RESULT" + json.dumps(out))
"""


def _ticks(pid: int) -> int:
    raw = pathlib.Path(f"/proc/{pid}/stat").read_text()
    return int(raw[raw.rfind(")") + 2:].split()[19])


def _board(tmp_path: pathlib.Path, boot: str) -> dict:
    """Load a board whose saved state came from the boot `boot`, with runs whose process ids are live now."""
    live = os.getpid()                       # a live process: after a reboot, the id a run had may be taken again

    def thread(tid, **kw):
        return {"id": tid, "title": tid, "goal": "g", "cwd": str(tmp_path), "driver": "board", "status": "working",
                "run": "running", "pid": live, "pidStarted": _ticks(live), "log": str(tmp_path / f"{tid}.jsonl"),
                "options": [], **kw}

    def msg(mid, tid, state, **kw):
        return {"id": mid, "thread": tid, "text": "do it", "at": "2026-12-09T13:00:00Z", "state": state,
                "startedAt": "2026-12-09T13:00:00Z", **kw}

    for tid in ("T1", "T2", "T3"):
        (tmp_path / f"{tid}.jsonl").write_text("", encoding="utf-8")
    state = {
        "bootId": boot,
        "threads": {
            "T1": thread("T1"),                                  # cut off by the reboot: goes on
            "T2": thread("T2", pidStarted=None),                 # its start time was never saved: goes on as well
            "T3": thread("T3", claimsDone=True),                 # it had answered, reporting its goal reached
            "T4": {"id": "T4", "title": "T4", "goal": "g", "cwd": str(tmp_path), "driver": "board", "status": "need",
                   "run": "idle", "options": [],
                   "startWhen": {"conds": [{"thread": "T3", "is": "goal_reached"}], "by": "user",
                                 "set": "2026-12-09T12:00:00Z", "text": "T3 reports its goal reached"}},
        },
        "messages": [msg("m1", "T1", "running"), msg("m2", "T2", "running"),
                     msg("m3", "T3", "running", answer="Done.\nGOAL REACHED: yes"),
                     {"id": "p4", "thread": "T4", "text": "next step", "at": "2026-12-09T12:00:00Z", "state": "pending"}],
        "permissions": []}
    (tmp_path / "state.json").write_text(json.dumps(state), encoding="utf-8")
    env = {**os.environ, "BOARD_DATA": str(tmp_path)}
    env.pop("BOARD_SPLIT_DAEMONS", None)
    got = subprocess.run([sys.executable, "-I", "-c", CHILD, str(HERE), str(tmp_path)], env=env, cwd=tmp_path,
                         capture_output=True, text=True, timeout=120)
    assert got.returncode == 0, got.stderr[-4000:]
    line = next(x for x in got.stdout.splitlines() if x.startswith("RESULT"))
    return json.loads(line.removeprefix("RESULT"))


def test_runs_from_before_a_reboot_are_cut_off_and_go_on(tmp_path):
    now = pathlib.Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    out = _board(tmp_path, "00000000-0000-0000-0000-000000000000")
    assert out["reattach"] == [], "no run from another boot is watched as live"
    assert sorted(out["rebooted"]) == ["T1", "T2", "T3"]
    assert out["bootId"] == now, "the new boot is kept for the next start"
    for tid in ("T1", "T2"):
        assert out["threads"][tid]["run"] == "idle" and out["threads"][tid]["pid"] is None
    assert out["threads"]["T1"]["cutOff"] == "m1" and out["threads"]["T2"]["cutOff"] == "m2"
    assert out["due"] == ["T4"], "the thread waiting on T3's goal starts: T3 is no longer seen as running"
    assert out["continued"] == ["T1", "T2"], "the cut-off runs go on by themselves"
    assert ["T4", "next step"] in out["started"]


def test_the_same_boot_still_reattaches_live_runs(tmp_path):
    now = pathlib.Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    out = _board(tmp_path, now)
    assert out["rebooted"] == []
    assert "T1" in out["reattach"] and "T3" in out["reattach"], "a board restart alone keeps watching live runs"
    assert out["due"] == [], "T3's run is still going: the chain waits"
    assert out["continued"] == []


def test_a_pr_check_time_in_the_future_is_asked_again(tmp_path):
    out = _board(tmp_path, pathlib.Path("/proc/sys/kernel/random/boot_id").read_text().strip())
    # asked 10 s ago: not yet; PR_EVERY ago: again; never: now; a year ahead (a clock that ran ahead before the
    # reboot): again now, not in a year
    assert out["askDue"] == [False, True, True, True]


CLOUD_CHILD = r"""
import json, sys
sys.path.insert(0, sys.argv[1])
from board import app, cloud, config, engines, runs, store
from board.engines.base import RunContext
assert str(config.DATA) == sys.argv[2], "tests must never touch the real data folder"
sent = []
runs.start_run = lambda tid, m: sent.append(dict(m))
t = store.state["threads"]["TC"]
out = {"reattach": [r[0] for r in store.REATTACH], "rebooted": getattr(store, "REBOOTED_RUNS", None), "cutOff": t.get("cutOff"),
       "sid": t.get("cloudSid")}
out["first"] = app.continue_cut_off()
app._relaunched_at = 0.0                     # no spacing between rounds: only the marker decides a second continue
out["second"] = app.continue_cut_off()
out["sent"] = [(m["text"] == app.CONTINUE, m.get("attachSince"), bool(m.get("auto"))) for m in sent]
if not sent:
    print("RESULT" + json.dumps(out))
    raise SystemExit(0)
msg = sent[0]
with store.lock:
    t["cloudModel"] = cloud.model(t)         # the saved session was made with the thread's own model
    plan_thread = dict(t)
ctx = RunContext("TC", plan_thread, msg, "r1", msg["text"])
engines.get(engines.CLOUD).plan_run(ctx)
cfg = json.loads((ctx.run_dir() / "run.json").read_text(encoding="utf-8"))
out["session"], out["attach_since"] = cfg.get("session"), cfg.get("attach_since")
print("RESULT" + json.dumps(out))
"""


def test_a_cloud_run_from_before_a_reboot_reattaches_to_its_session_once(tmp_path):
    """A cloud thread whose run was going when the machine restarted goes on once: its continuation goes into the same
    saved session and looks at it from when the cut-off run began, before sending anything."""
    live = os.getpid()
    work = tmp_path / "work"
    work.mkdir()
    subprocess.run(["git", "init", "-q", str(work)], check=True)
    subprocess.run(["git", "-C", str(work), "remote", "add", "origin", "https://github.com/example/app.git"], check=True)
    began = "2026-12-09T13:00:00Z"
    sid = "session_01RebootTrialAbc"
    state = {"bootId": "00000000-0000-0000-0000-000000000000",
             "threads": {"TC": {"id": "TC", "title": "TC", "goal": "g", "cwd": str(work), "driver": "board",
                                "engine": "claude", "cloud": True, "cloudProvider": "claude", "cloudSid": sid,
                                "status": "working", "run": "running", "pid": live, "pidStarted": _ticks(live),
                                "log": str(tmp_path / "TC.jsonl"), "options": []}},
             "messages": [{"id": "mc", "thread": "TC", "text": "do it", "at": began, "state": "running",
                           "startedAt": began}],
             "permissions": []}
    (tmp_path / "TC.jsonl").write_text("", encoding="utf-8")
    data = tmp_path / "data"
    data.mkdir()
    (data / "state.json").write_text(json.dumps(state), encoding="utf-8")
    env = {**os.environ, "BOARD_DATA": str(data)}
    env.pop("BOARD_SPLIT_DAEMONS", None)
    got = subprocess.run([sys.executable, "-I", "-c", CLOUD_CHILD, str(HERE), str(data)], env=env, cwd=tmp_path,
                         capture_output=True, text=True, timeout=120)
    assert got.returncode == 0, got.stderr[-4000:]
    out = json.loads(next(x for x in got.stdout.splitlines() if x.startswith("RESULT")).removeprefix("RESULT"))
    assert out["reattach"] == [] and out["rebooted"] == ["TC"], "the reused process id is not watched as the run"
    assert out["cutOff"] == "mc" and out["sid"] == sid, "the run counts as cut off and its session is kept"
    assert out["first"] == ["TC"] and out["second"] == [], "continued exactly once"
    assert out["sent"] == [[True, began, True]], "one board continuation, watching from when the cut-off run began"
    assert out["session"] == sid and out["attach_since"] == began, "into the same session, looking before sending"
