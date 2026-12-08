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


def steered_text(text: str, while_working: bool = True) -> str:
    """What the agent reads of the user's own message: said to be theirs and to want a reply now. (8 Dec: "what is
    ECB", sent with "send now" into a run that waited on six invoices, came in as bare words between two tool calls;
    the agent took it for context and went on waiting. Then "what is route-5" started a run of its own, but the
    resumed session first reported its stopped background wait, and the agent re-armed the wait and wrote its report
    without answering. Both times the user got no answer.) while_working=False: the message starts the run."""
    return (("The user wrote to you while you work" if while_working else "The user wrote to you")
            + " (sent from the board, word for word):\n\n"
            f"{text}\n\n"
            "Reply to it first, in your very next message: answer a question, and say what you do about a request. "
            "Then carry on with your work; this message does not stop or replace it unless it says so. Repeat that "
            "reply in your final report as well: the board keeps only the final report once the run ends.")


def steer_into(t, m):
    """Hand a message to the running runner (it picks it up within half a second)."""
    m["state"] = "steering"
    f = pathlib.Path(t["steerDir"]) / f"{m['id']}.json"
    f.write_text(json.dumps({"id": m["id"], "text": steered_text(m["text"]), "skills": agents.skill_refs(t, m["text"])}),
                 encoding="utf-8")


def send_now(tid, t, m) -> bool:
    """The user's "send now" on a queued message (call with store.lock held): steered into the live run when it takes
    input; False when it can't, and the caller keeps the old behaviour (stop the run, start this message)."""
    if can_steer(tid, t, m):
        steer_into(t, m)
        return True
    return False
