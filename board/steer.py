"""One way to pass a message into a running agent, whatever its engine. A message sent while a thread works waits in
the thread's queue; only the user's "send now" delivers it early: steered into the live run where the engine can take
input mid-run, otherwise the run is stopped and the message starts (as before). Nothing queued is delivered on its own.

Every steerable run is a small runner process that owns the agent's input (it outlives a board restart):
  claude  steer_runner.py  -> `claude -p --input-format stream-json`: read at the next tool boundary, same turn
  pi      steer_runner.py  -> `pi --mode rpc` "steer": delivered after the current tool calls, before the next model call
  codex   codex_runner.py  -> `codex app-server` "turn/steer": appended to the running turn
The board hands a message over by writing <steerDir>/<id>.json; the runner answers with a "board.steered" line in the
run's log (runs.read_run). Runs that can't take input: a plain `codex exec` run, a compaction, a probe.

Delivered is not answered (10 Dec: three of seven questions steered into Claude runs were never answered; the agent
read them between two tool calls and went on with its plan, and the steered row in the chat stayed without a reply).
So every steered message asks for a reply that starts with REPLY_MARK, and ReplyWatch follows the run's log: the
reply is shown under the steered row; an agent that goes on working without it is reminded (twice at most); a
message still unanswered when the run ends is sent again as the thread's very next message.
"""
import json
import pathlib
import re

from . import agents, store

LIVE = {"claude": "steer_runner.py", "pi": "steer_runner.py", "codex": "codex_runner.py"}


def engine_of(t) -> str:
    e = t.get("engine")
    return e if e in ("codex", "pi") else "claude"


def can_steer(tid, t, m=None) -> bool:
    """A run is going, it was started by a runner for this thread's engine, and the message is not a review."""
    return (tid in store.procs and bool(t.get("runner")) and bool(t.get("steerDir"))
            and t.get("runnerEngine", "codex") == engine_of(t) and not (m or {}).get("review"))


REPLY_MARK = "To your message:"
REPLY_RE = re.compile(r"(?im)^[\s>*_#-]*To your message:")
NUDGE_AFTER = (2, 6)          # tool calls after delivery without a reply: remind the agent then (twice at most)


def steered_text(text: str, while_working: bool = True) -> str:
    """What the agent reads of the user's own message: said to be theirs and to want a reply now. (8 Dec: "what is
    ECB", sent with "send now" into a run that waited on six invoices, came in as bare words between two tool calls;
    the agent took it for context and went on waiting. Then "what is route-5" started a run of its own, but the
    resumed session first reported its stopped background wait, and the agent re-armed the wait and wrote its report
    without answering. Both times the user got no answer.) while_working=False: the message starts the run."""
    if not while_working:
        return ("The user wrote to you (sent from the board, word for word):\n\n"
                f"{text}\n\n"
                "Reply to it first, in your very next message: answer a question, and say what you do about a request. "
                "Then carry on with your work; this message does not stop or replace it unless it says so. Repeat that "
                "reply in your final report as well: the board keeps only the final report once the run ends.")
    return ("The user wrote to you while you work (sent from the board, word for word):\n\n"
            f"{text}\n\n"
            "Reply to it first, before your next tool call: write a short message to the user that starts with "
            f'"{REPLY_MARK}", answers a question, and says what you do about a request (do what it asks now, before '
            "the rest of your plan, unless it says otherwise). The board shows that message under theirs; a message "
            "without a reply is sent to you again. Then carry on with your work; this message does not stop or "
            "replace it unless it says so. Repeat that reply in your final report as well: the board keeps only the "
            "final report once the run ends.")


def nudge_text(text: str) -> str:
    """The reminder for an agent that went on working without replying to a steered message."""
    return ("Reminder from the board: the user's message below is still without your reply, and the user is waiting "
            f'for it. Stop and reply now, in a message that starts with "{REPLY_MARK}", before any other tool call; '
            "then carry on.\n\nThe user's message, word for word:\n\n" + text)


def reply_in(text: str) -> str:
    """The agent's reply to a steered message in an assistant text: from REPLY_MARK on, or "" when there is none."""
    m = REPLY_RE.search(text or "")
    return text[m.start():].strip().lstrip(">*_#- ").strip()[:4000] if m else ""


class ReplyWatch:
    """Follows one run's log for the replies to the messages steered into it (engine-agnostic: runs.read_run feeds it
    what it reads). Claude says when it took a message in (its replayed user line); for Codex and Pi the runner's ok
    is the delivery: the message reaches the model at its next call."""

    def __init__(self):
        self.pending = {}         # message id -> {"text", "delivered", "tools", "nudges"}

    def steered(self, mid, text, delivered=True):
        self.pending[mid] = {"text": text, "delivered": delivered, "tools": 0, "nudges": 0}

    def took_in(self, line_text):
        """Claude replayed a user message into the conversation: the steered message it carries is delivered."""
        for p in self.pending.values():
            if not p["delivered"] and p["text"] and p["text"] in (line_text or ""):
                p["delivered"] = True

    def text(self, said):
        """An assistant message: [(message id, reply)] for the delivered messages it replies to."""
        r = reply_in(said)
        if not r:
            return []
        done = [mid for mid, p in self.pending.items() if p["delivered"]]
        for mid in done:
            del self.pending[mid]
        return [(mid, r) for mid in done]

    def tool(self):
        """A tool call: [(message id, reminder text)] for the messages the agent went past without a reply."""
        out = []
        for mid, p in self.pending.items():
            if not p["delivered"]:
                continue
            p["tools"] += 1
            if p["nudges"] < len(NUDGE_AFTER) and p["tools"] >= NUDGE_AFTER[p["nudges"]]:
                p["nudges"] += 1
                out.append((mid, nudge_text(p["text"])))
        return out

    def unanswered(self):
        return list(self.pending)


def nudge(t, mid, text, n):
    """Hand the runner a reminder for message mid (its "board.steered" answer names an id no message has)."""
    d = t.get("steerDir")
    if not d:
        return
    f = pathlib.Path(d) / f"{mid}-r{n}.json"
    f.write_text(json.dumps({"id": f"{mid}-r{n}", "text": text}), encoding="utf-8")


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
