"""One way to pass a message into a running agent, whatever its engine. A message sent while a work thread works waits in
the thread's queue until the user clicks "send now" (steered into the live run where the engine can take input mid-run,
otherwise the run is stopped and the message starts). For ORCH, real user messages sent while ORCH's main run is busy
are routed immediately — either to parallel intake or auto-steered into ORCH's live turn — while internal machine events
(Events, Review round) and agent notes stay queued for the main lane.

Every steerable run is a small runner process that owns the agent's input (it outlives a board restart):
  claude       steer_runner.py  -> `claude -p --input-format stream-json`: read at the next tool boundary, same turn
  pi           steer_runner.py  -> `pi --mode rpc` "steer": delivered after the current tool calls, before the next model call
  antigravity  steer_runner.py  -> `agy --input-format stream-json`: delivered to the running agy process
  codex        codex_runner.py  -> `codex app-server` "turn/steer": appended to the running turn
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
from typing import Any

from . import agents, engines, federation_model, fence, orders, store


def engine_of(t) -> str:
    return engines.engine_of(t)


def can_steer(tid, t, m=None) -> bool:
    """A run is going, not already stopping, started by a runner for this thread's engine, and the message is not a review."""
    if federation_model.required(t, m or {}) and not getattr(store.procs.get(tid), "federated_run", False):
        return False
    return (tid in store.procs and not t.get("stopping") and bool(t.get("runner")) and bool(t.get("steerDir"))
            and t.get("runnerEngine", engines.CODEX) == engine_of(t) and not (m or {}).get("review")
            and not (m or {}).get("compact"))          # a "/compact" item is never text for the agent


def is_user_message(m: dict[str, Any] | None) -> bool:
    """A real user message (typed on the page or relayed for the user): never an internal event or agent message."""
    if not isinstance(m, dict):
        return False
    return not any(m.get(k) for k in ("by_orch", "event", "orch_kind", "from_agent", "from_thread",
                                      "compact", "review", "auto", "stop_order"))


REPLY_MARK = "To your message"
# "To your message [<id>]:" says which message it answers; a plain "To your message:" answers the oldest one waiting.
# Markdown around the mark ("**To your message [ab12]:**") is allowed and is not part of the reply
REPLY_RE = re.compile(r"(?im)^[ \t>*_#-]*To your message(?:[ \t]*\[([0-9A-Za-z_-]{1,40})\])?[ \t*_]*:[*_]*[ \t]*")
NUDGE_AFTER = (2, 6)          # tool calls after delivery without a reply: remind the agent then (twice at most)
GRACE = 2                     # Codex, Pi: tool calls already under way when the message came in (the model reads it
                              # only at its next call, after them); they don't count until the model spoke again


def mark(mid: str) -> str:
    """How the agent starts its reply to message mid."""
    return f"{REPLY_MARK} [{mid}]:" if mid else f"{REPLY_MARK}:"


def steered_text(text: str, while_working: bool = True, mid: str = "", relay: str = "") -> str:
    """What the agent reads of the user's own message: said to be theirs and to want a reply now. (8 Dec: "what is
    ECB", sent with "send now" into a run that waited on six invoices, came in as bare words between two tool calls;
    the agent took it for context and went on waiting. Then "what is route-5" started a run of its own, but the
    resumed session first reported its stopped background wait, and the agent re-armed the wait and wrote its report
    without answering. Both times the user got no answer.) while_working=False: the message starts the run.
    relay: who relayed it (the user's own assistant session, board/relay.py): identified separately."""
    if relay:
        return f"Supervisor ({relay}), no user consent:\n\n{text}"
    how = "sent from the board, word for word"
    if not while_working:
        return (f"The user wrote to you ({how}):\n\n"
                f"{text}\n\n"
                "Reply to it first, in your very next message: answer a question, and say what you do about a request. "
                "Then carry on with your work; this message does not stop or replace it unless it says so. Repeat that "
                "reply in your final report as well: the board keeps only the final report once the run ends.")
    return (f"The user wrote to you while you work ({how}):\n\n"
            f"{text}\n\n"
            "Reply to it first, before your next tool call: write a short message to the user that starts with "
            f'"{mark(mid)}", answers a question, and says what you do about a request (do what it asks now, before '
            "the rest of your plan, unless it says otherwise). The board shows that message under theirs; a message "
            "without a reply is sent to you again. Then carry on with your work; this message does not stop or "
            "replace it unless it says so. Repeat that reply in your final report as well: the board keeps only the "
            "final report once the run ends.")


def nudge_text(text: str, mid: str = "") -> str:
    """The reminder for an agent that went on working without replying to a steered message."""
    return ("Reminder from the board: the message below is still without your reply, and the user is waiting "
            f'for it. Stop and reply now, in a message that starts with "{mark(mid)}", before any other tool call; '
            "then carry on.\n\nMessage, word for word:\n\n" + text)


# the closing lines of a run's report (DONE / LEFT / NEEDS YOU / ...): they belong to the report, not to a reply
CLOSING_RE = re.compile(r"(?im)^[ \t>*_#-]*(?:DONE|LEFT|NEEDS YOU|GOAL REACHED|CHECKPOINT|OPTION):")


def reply_in(text: str):
    """The agent's reply to a steered message in an assistant text: (message id or "", the reply without the mark),
    or None when the text has no mark. A reply that runs on into the report's closing lines ends before them (11 Dec:
    the orchestrator wrote its whole report as "To your message [..]:", and the steered row showed it raw, closing
    lines and all, as the last thing on the page, while the report's summary sat above it)."""
    m = REPLY_RE.search(text or "")
    if not m:
        return None
    body = text[m.end():]
    c = CLOSING_RE.search(body)
    body = (body[:c.start()] if c else body).strip()[:4000]
    return (m.group(1) or "", body or text[m.start():].strip()[:4000])


def reply_is_report(text: str) -> bool:
    """The reply came as the run's report: its closing lines follow the mark."""
    m = REPLY_RE.search(text or "")
    return bool(m and CLOSING_RE.search(text[m.end():]))


class ReplyWatch:
    """Follows one run's log for the replies to the messages steered into it (engine-agnostic: runs.read_run feeds it
    what it reads). Claude says when it took a message in (its replayed user line, which carries the message's mark);
    for Codex and Pi the runner's ok is the delivery, and the model reads it at its next call."""

    def __init__(self):
        self.pending = {}         # message id -> {"delivered", "grace", "tools", "nudges", "text"}, oldest first
        self.in_report = set()    # message ids whose reply came as the run's report (with its closing lines)

    def steered(self, mid, text, delivered=True, grace=0, ref=""):
        """ref: the message's id as an order or a decision (board/orders.py); the agent's mark carries it, not the message id."""
        self.pending[mid] = {"text": text, "delivered": delivered, "grace": grace, "tools": 0, "nudges": 0, "ref": ref}

    def took_in(self, line_text):
        """Claude replayed a user message into the conversation: the steered message whose mark it carries is in."""
        for mid, p in self.pending.items():
            if not p["delivered"] and (f"[{mid}]" in (line_text or "") or (p.get("ref") and f"[{p['ref']}]" in (line_text or ""))):
                p["delivered"] = True

    def deliver_next(self) -> bool:
        """Antigravity finished a turn: its next queued stream-json user message is now entering the model."""
        for p in self.pending.values():
            if not p["delivered"]:
                p["delivered"] = True
                return True
        return False

    def spoke(self):
        """The model wrote after the message was handed over: it has read it, every tool call from here counts."""
        for p in self.pending.values():
            if p["delivered"]:
                p["grace"] = 0

    def text(self, said):
        """An assistant message: [(message id, reply)] for the one message it replies to. A reply naming an id answers
        that message (a repeat for one answered already answers nothing); a reply without one, the oldest delivered."""
        r = reply_in(said)
        if not r:
            return []
        rid, body = r
        if rid:
            mid = rid if rid in self.pending else next((k for k, p in self.pending.items() if p.get("ref") == rid), None)
        else:
            mid = next((k for k, p in self.pending.items() if p["delivered"]), None)
        if not mid:
            return []
        del self.pending[mid]
        if reply_is_report(said):
            self.in_report.add(mid)
        return [(mid, body)]

    def tool(self):
        """A tool call: [(message id, reminder number, reminder text)] for the messages the agent went past."""
        out = []
        for mid, p in self.pending.items():
            if not p["delivered"]:
                continue
            if p["grace"] > 0:
                p["grace"] -= 1
                continue
            p["tools"] += 1
            if p["nudges"] < len(NUDGE_AFTER) and p["tools"] >= NUDGE_AFTER[p["nudges"]]:
                p["nudges"] += 1
                out.append((mid, p["nudges"], nudge_text(p["text"], p.get("ref") or mid)))
        return out

    def unanswered(self):
        return list(self.pending)


def nudge(t, mid, text, n) -> bool:
    """Hand the runner reminder n for message mid (its "board.steered" answer names an id no message has)."""
    d = t.get("steerDir")
    if not d:
        return False
    try:
        (pathlib.Path(d) / f"{mid}-r{n}.json").write_text(json.dumps({"id": f"{mid}-r{n}", "text": text}),
                                                          encoding="utf-8")
        return True
    except OSError:
        return False                  # the run's folder is gone: the run is ending, the message goes again then


def steer_into(t, m):
    """Hand a message to the running runner (it picks it up within half a second)."""
    m["state"] = "steering"
    f = pathlib.Path(t["steerDir"]) / f"{m['id']}.json"
    ref = orders.ensure(m)
    principal = m.get("principal") or "unknown"
    if principal == "user":
        text = steered_text(m["text"], mid=ref)
    else:
        body = fence.clean(m["text"], fence.new_marker())
        text = f"From {principal} (no user consent). Reply with {mark(ref)}\n\n{body}"
    f.write_text(json.dumps({"id": m["id"], "text": text,
                             "skills": agents.skill_refs(t, m["text"])}), encoding="utf-8")


def send_now(tid, t, m) -> bool:
    """The user's "send now" on a queued message (call with store.lock held): steered into the live run when it takes
    input; False when it can't, and the caller keeps the old behaviour (stop the run, start this message)."""
    if can_steer(tid, t, m):
        steer_into(t, m)
        return True
    return False


def auto_steer_orch(t: dict[str, Any], m: dict[str, Any]) -> bool:
    """Auto-steer a real user message into ORCH's live run immediately (call with store.lock held).
    Never steers internal machine events (Events, Review round) or agent/thread notes."""
    if m.get("thread") != "ORCH" or m.get("state") != "queued" or not is_user_message(m):
        return False
    if not can_steer("ORCH", t, m):
        return False
    try:
        steer_into(t, m)
    except OSError:
        m["state"] = "queued"
        return False
    return m.get("state") == "steering"
