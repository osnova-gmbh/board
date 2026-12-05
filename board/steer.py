"""One way to pass a message into a running agent, whatever its engine. A message sent while a thread works waits in
the thread's queue; only the user's "send now" delivers it early: steered into the live run where the engine can take
input mid-run, otherwise the run is stopped and the message starts (as before). Nothing queued is delivered on its own.

Every steerable run is a small runner process that owns the agent's input (it outlives a board restart):
  claude  steer_runner.py  -> `claude -p --input-format stream-json`: read at the next tool boundary, same turn
  pi      steer_runner.py  -> `pi --mode rpc` "steer": delivered after the current tool calls, before the next model call
  codex   codex_runner.py  -> `codex app-server` "turn/steer": appended to the running turn
The board hands a message over by writing <steerDir>/<id>.json; the runner answers with a "board.steered" line in the
run's log (runs.read_run). Runs that can't take input: a plain `codex exec` run, a compaction, a probe.
"""
import json
import pathlib

from . import agents, store

LIVE = {"claude": "steer_runner.py", "pi": "steer_runner.py", "codex": "codex_runner.py"}


def engine_of(t) -> str:
    e = t.get("engine")
    return e if e in ("codex", "pi") else "claude"


def can_steer(tid, t, m=None) -> bool:
    """A run is going, it was started by a runner for this thread's engine, and the message is not a review."""
    return (tid in store.procs and bool(t.get("runner")) and bool(t.get("steerDir"))
            and t.get("runnerEngine", "codex") == engine_of(t) and not (m or {}).get("review"))


def steer_into(t, m):
    """Hand a message to the running runner (it picks it up within half a second)."""
    m["state"] = "steering"
    f = pathlib.Path(t["steerDir"]) / f"{m['id']}.json"
    f.write_text(json.dumps({"id": m["id"], "text": m["text"], "skills": agents.skill_refs(t, m["text"])}),
                 encoding="utf-8")


def send_now(tid, t, m) -> bool:
    """The user's "send now" on a queued message (call with store.lock held): steered into the live run when it takes
    input; False when it can't, and the caller keeps the old behaviour (stop the run, start this message)."""
    if can_steer(tid, t, m):
        steer_into(t, m)
        return True
    return False
