"""ORCH's intake lane: messages to the orchestrator never wait for its long turn.

The orchestrator has one main conversation, and a message sent while its run goes used to wait in its queue until
the run ended (12 Dec: a request and two corrections waited for many minutes while the orchestrator watched a long
step, and the user's unrelated work could not be dispatched). Now:

- A message to ORCH that is the user's own, or a thread's note, and that comes while ORCH's main run is busy, waits a
  few seconds (SETTLE: a correction typed right after it joins it) and then goes to an intake run: a short, separate
  Claude run with the orchestrator's own rules and permissions, that triages, creates threads, answers and sends to
  threads, in parallel with the main run. It reads the board's state itself; it never waits on long steps.
- Everything that waits when an intake run starts goes into that one run, read as one request: a later message
  corrects or adds to an earlier one. The same holds for the main lane: when ORCH's next queued message starts, the
  user's and threads' messages queued behind it go into the same run (merge_queued), never one by one.
- Intake runs follow each other in one conversation of their own while the same main run goes (so a correction finds
  what the earlier intake run did); once the main run has ended, the next intake run starts fresh.
- What an intake run did comes to the main run with its next message (note()), once: which messages it took, what it
  answered, which threads it made. A message that is about the main run's own work is handed into the main run (its
  "FOR THE MAIN RUN:" line, steered into the live turn).
- Board-made messages (events, review rounds, CI watch, check-ins, continues) stay in the main lane, as before.

Guarantees kept: every call of an intake run goes through the same board routes and checks as the main run's (the
policy hook, the permission bridge, /api/threads/new); the user's words are labelled as theirs and a thread's note as
the thread's; the threads an intake run makes form the batch of the messages it took (batches.open_for_orch).
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from typing import Any

from . import agents, config, orch, peers, runs, steer, store, summaries, textrules, usage

LANE = "ORCH_intake"          # its runs' mark (board/peers.py); the board's routes read it as the orchestrator
SETTLE = float(os.environ.get("BOARD_INTAKE_SETTLE") or 12)     # s after the last message before the run starts
MAX_S = float(os.environ.get("BOARD_INTAKE_MAX_S") or 900)    # an intake run is short: ended after this
KEEP_LOG = 12                 # intake results kept for the main run's note
MAIN_LINE = re.compile(r"(?im)^\W*FOR THE MAIN RUN:\s*(.+)$")

_timer: dict[str, Any] = {"t": None}
_proc: dict[str, Any] = {}     # the running intake process, if any: {"p": Popen}


def enabled() -> bool:
    """board-settings.json "orch_intake": false switches the lane off (on by default)."""
    return config.setting("orch_intake", True) is not False


def source_of(m: dict[str, Any]) -> str:
    """Who wrote a message to ORCH, as its label in a merged run."""
    if m.get("from_thread"):
        return f"a note from thread {m['from_thread']}, not the user's words"
    if m.get("from_agent"):
        return "an agent's message, not the user's words"
    return "the user's own words"


def eligible(m: dict[str, Any]) -> bool:
    """A queued message to ORCH that may go to the intake lane or be merged: the user's own, a thread's note or an
    agent's message. Board-made ones (events, rounds, check-ins, continues), compactions, reviews and stop orders
    keep their own way, one by one."""
    return (m.get("thread") == "ORCH" and m.get("state") == "queued" and not m.get("by_orch") and not m.get("event")
            and not m.get("orch_kind") and not m.get("compact") and not m.get("review") and not m.get("auto")
            and not m.get("stop_order") and not m.get("intakeFailed"))


def joined_text(msgs: list[dict[str, Any]]) -> str:
    """Several messages as one request, each labelled with who wrote it."""
    if len(msgs) == 1:
        return str(msgs[0].get("text") or "")
    parts = [f"[{i}] {time.strftime('%H:%M', time.localtime(store.ts(m.get('at'))))}, {source_of(m)}:\n{m.get('text') or ''}"
             for i, m in enumerate(msgs, 1)]
    return (f"{len(msgs)} messages came in one after the other. Read them together as ONE request: a later message "
            "corrects, narrows or adds to an earlier one, and where they differ the later one wins. Act once on the "
            "result: never a thread for an earlier version and another for its correction. Only a message labelled "
            "the user's own words is the user's.\n\n" + "\n\n".join(parts))


def members(m: dict[str, Any]) -> list[dict[str, Any]]:
    """The lead message and the messages merged into it, in order. Under the lock."""
    ids = m.get("merged") or []
    by_id = {x["id"]: x for x in store.state["messages"] if x.get("id") in ids}
    return [m] + [by_id[i] for i in ids if i in by_id]


def run_text(m: dict[str, Any]) -> str:
    """The text a run reads for message m (with the ones merged into it). Under the lock."""
    return joined_text(members(m)) if m.get("merged") else str(m.get("text") or "")


def plan_from_user(m: dict[str, Any]) -> bool:
    """Only when every message of a merged run is the user's own is its plan the user's request."""
    return all(source_of(x) == "the user's own words" for x in members(m))


def merge_queued(lead: dict[str, Any]) -> list[str]:
    """ORCH's main lane starts lead: the user's and threads' messages queued behind it go into the same run. Returns
    the ids merged. Under the lock."""
    if lead.get("thread") != "ORCH" or lead.get("merged") or lead.get("by_orch") or lead.get("orch_kind") \
            or lead.get("event") or lead.get("compact") or lead.get("review") or lead.get("auto"):
        return []
    rest = [m for m in store.state["messages"] if m is not lead and eligible(m)]
    for m in rest:
        m.update(state="merged", mergedInto=lead["id"])
    if rest:
        lead["merged"] = [m["id"] for m in rest]
        store.log_decision({"thread": "ORCH", "decision": "messages-merged", "source": "rule", "lane": "main",
                            "lead": lead["id"], "merged": lead["merged"],
                            "reason": "messages queued for the orchestrator go into one run, read as one request"})
    return [m["id"] for m in rest]


def settle_merged(lead: dict[str, Any]) -> None:
    """The run of lead ended: answered, the messages merged into it are answered with it; otherwise (stopped, failed,
    broke off) they wait in the queue again, so a correction is never lost with a failed run. Under the lock."""
    for m in members(lead)[1:]:
        if m.get("state") != "merged":
            continue
        if lead.get("state") == "answered":
            m.update(answeredAt=store.now())
        else:
            m.update(state="queued")
            m.pop("mergedInto", None)
    if lead.get("state") != "answered":
        lead.pop("merged", None)


# ---------------------------------------------------------------------------------------------------- the lane

def box() -> dict[str, Any]:
    """ORCH's intake record. Under the lock."""
    o = store.state["threads"].setdefault("ORCH", {})
    return o.setdefault("intakeLane", {"log": []})


def running() -> dict[str, Any] | None:
    """The intake run going now ({"run", "pid", "msgs", ...}), or None. Under the lock."""
    o = store.state["threads"].get("ORCH") or {}
    cur = (o.get("intakeLane") or {}).get("cur")
    return cur if isinstance(cur, dict) else None


def run_id() -> str:
    cur = running()
    return str(cur.get("run") or "") if cur else ""


def pid() -> int | None:
    cur = running()
    return cur.get("pid") if cur and isinstance(cur.get("pid"), int) else None


def lead_message() -> dict[str, Any] | None:
    """The message the running intake run answers (the first it took). Under the lock."""
    cur = running()
    if not cur or not cur.get("msgs"):
        return None
    return next((m for m in store.state["messages"] if m.get("id") == cur["msgs"][0]), None)


def made_thread(tid: str) -> None:
    """The running intake run made thread tid. Under the lock."""
    cur = running()
    if cur is not None:
        cur.setdefault("made", []).append(tid)


def main_busy() -> bool:
    """ORCH's main run goes. Under the lock."""
    o = store.state["threads"].get("ORCH") or {}
    return "ORCH" in store.procs or o.get("run") == "running"


def offer() -> None:
    """A message for ORCH came while its main run is busy: start the intake lane once it settled."""
    t = threading.Timer(SETTLE + 0.2, tick)
    t.daemon = True
    old, _timer["t"] = _timer.get("t"), t
    if old:
        old.cancel()
    t.start()


def due(now_s: float | None = None) -> list[dict[str, Any]]:
    """The messages an intake run takes now, or []. Under the lock."""
    now_s = time.time() if now_s is None else now_s
    if not enabled() or not main_busy() or running():
        return []
    o = store.state["threads"].get("ORCH") or {}
    if o.get("hold"):
        return []
    pend = [m for m in store.state["messages"] if eligible(m)]
    if not pend or max(store.ts(m.get("at")) for m in pend) > now_s - SETTLE:
        return []                                   # nothing, or the last one is too fresh: a correction may follow
    return pend


def tick() -> bool:
    """Start an intake run when messages wait for a busy orchestrator. True when one started."""
    with store.lock:
        msgs = due()
        if not msgs:
            return False
        rid = uuid.uuid4().hex[:8]
        for m in msgs:
            m.update(state="intake", startedAt=store.now(), live="", lane="intake")
        box()["cur"] = {"run": rid, "msgs": [m["id"] for m in msgs], "at": store.now(), "made": []}
    store.log_decision({"thread": "ORCH", "decision": "intake", "source": "rule", "lane": "intake",
                        "messages": [m["id"] for m in msgs],
                        "reason": "the orchestrator's main run is busy: these go to a parallel intake run"})
    try:
        start(rid, msgs)
    except Exception as e:                      # couldn't start: back to the main lane's queue, nothing lost
        give_back(msgs, f"the intake run could not start: {type(e).__name__}: {textrules.short(str(e), 160)}")
        return False
    return True


def stop(why: str = "stopped by you.") -> bool:
    """The user's stop (the row's stop, "stop all agents", a hold with stop) ends the intake run too: its process is
    ended, and what it took is stopped, never given back to run again. True when an intake run was going."""
    with store.lock:
        cur = running()
        if not cur:
            return False
        cur["stopped"] = why
        p = _proc.get("p")
        pid_ = cur.get("pid")
    store.log_decision({"thread": "ORCH", "decision": "intake-stopped", "source": "user", "run": cur.get("run"),
                        "reason": why})
    if p is None and isinstance(pid_, int):
        p = type("Proc", (), {"pid": pid_})()
    if p is not None:
        runs.kill_tree(p)
    else:                                        # it never started a process: nothing will read it, close it here
        with store.lock:
            ids = list(cur.get("msgs") or [])
            msgs = [m for m in store.state["messages"] if m.get("id") in ids]
        ended_by_stop(str(cur.get("run") or ""), msgs)
    return True


def ended_by_stop(rid: str, msgs: list[dict[str, Any]]) -> None:
    """The intake run ended on the user's stop: its messages are stopped (the user decides what comes next)."""
    with store.lock:
        cur = running()
        why = str((cur or {}).get("stopped") or "stopped by you.")
        if cur and cur.get("run") == rid:
            box().pop("cur", None)
        _proc.pop("p", None)
        for m in msgs:
            if m.get("state") in ("intake", "merged"):
                m.update(state="stopped", answer=why, answeredAt=store.now(), live="")
                for k in ("lane", "mergedInto"):
                    m.pop(k, None)
        if msgs:
            msgs[0].pop("merged", None)
        for p in store.state["permissions"]:
            if p.get("thread") == "ORCH" and str(p.get("run") or "") == rid and p.get("state") in ("waiting", "deciding"):
                p.update(state="expired", message="The run that asked this is over.", endedAt=store.now())
    store.save_and_push()


def give_back(msgs: list[dict[str, Any]], why: str) -> None:
    """The intake run failed: its messages wait for the main run again (never sent to an intake run twice)."""
    with store.lock:
        for m in msgs:
            if m.get("state") in ("intake", "merged"):
                m.update(state="queued", intakeFailed=True, live="")
                for k in ("lane", "merged", "mergedInto"):
                    m.pop(k, None)
        box().pop("cur", None)
        _proc.pop("p", None)
        idle = not main_busy()
        nxt = next((m for m in store.state["messages"] if m.get("thread") == "ORCH" and m.get("state") == "queued"), None)
    store.log_decision({"thread": "ORCH", "decision": "intake-failed", "source": "rule", "reason": why,
                        "messages": [m["id"] for m in msgs]})
    store.save_and_push()
    if idle and nxt:                            # the main run ended meanwhile: they start there now
        runs.start_run("ORCH", nxt)


def context_note(o: dict[str, Any], main_msg: dict[str, Any] | None) -> str:
    """What an intake run is told about the board's orchestrator: what its main run works on, and what earlier intake
    runs did. Under the lock."""
    log = box().get("log") or []
    lines = ["You are the orchestrator's INTAKE run. The orchestrator's main run is busy with a long turn, and these new "
             "messages must not wait for it. Handle them now, with the same rules as always: triage and size them, make "
             "the threads (one per task, never a second thread for a request that already has one: check state.json and "
             "the threads named below first), answer questions, send to threads, answer what is yours to decide.",
             "Keep this run short: never watch CI, wait for a pull request, sleep or poll, and never do the main run's work. "
             "When a message is about the main run's own current work (a correction of it, a stop, a change to it), do "
             "nothing about it yourself; put one line FOR THE MAIN RUN: <what the main run must know, with the user's "
             "words> before your closing lines, and the board hands it into the main run's turn."]
    if main_msg is not None:
        lines.append("The main run works on: " + textrules.short(run_text(main_msg), 600))
    if log:
        lines.append("Earlier intake runs during this main run (newest last):")
        for e in log[-6:]:
            lines.append(f"- {e.get('at', '')}: took {textrules.short(e.get('took'), 200)} -> {textrules.short(e.get('done'), 200)}"
                         + (f"; made {', '.join(e['made'])}" if e.get("made") else ""))
    return "\n".join(lines)


def start(rid: str, msgs: list[dict[str, Any]]) -> None:
    with store.lock:
        o = store.state["threads"]["ORCH"]
        lane = box()
        main_run = str(o.get("runId") or "")
        if lane.get("mainRun") != main_run:     # a new main run: the intake conversation starts fresh
            lane.update(mainRun=main_run, ccid="", log=[])
        main_msg = next((m for m in store.state["messages"] if m.get("thread") == "ORCH" and m.get("state") == "running"), None)
        lead = msgs[0]
        if len(msgs) > 1:
            lead["merged"] = [m["id"] for m in msgs[1:]]
            for m in msgs[1:]:
                m.update(state="merged", mergedInto=lead["id"])
        text = context_note(o, main_msg) + "\n\n" + orch.board_view() + "The new messages:\n\n" + run_text(lead)
        t = dict(o, ccid=lane.get("ccid") or "")
    args = agents.claude_args("ORCH", t, text, rid, resume=bool(t["ccid"]))
    log_path = config.LOGS / f"{LANE}-{rid}.jsonl"
    facts = runs.launch_facts(args)
    p = runs.spawn(args, o.get("cwd") or str(config.HERE), log_path,
                   runs.agent_env(MCP_TOOL_TIMEOUT=str(7 * 24 * 3600 * 1000)), text)
    _proc["p"] = p
    usage.record_start(LANE, rid, o, kind="orchestrator", **facts)     # the run ledger: what its command line asks for
    with store.lock:
        cur = running()
        if cur is not None:
            cur.update(pid=p.pid, pidStarted=peers.started(p.pid), log=str(log_path))
    store.save_and_push()
    guard = threading.Timer(MAX_S, overdue, args=(rid, p))     # a run that hangs never keeps its messages
    guard.daemon = True
    guard.start()
    threading.Thread(target=read, args=(rid, msgs, p.pid, log_path), daemon=True).start()


def overdue(rid: str, p: Any) -> None:
    """The intake run went on longer than MAX_S: it is ended; what it took goes back to the main lane (read/finish)."""
    with store.lock:
        if run_id() != rid:
            return
    store.log_decision({"thread": "ORCH", "decision": "intake-overdue", "source": "rule", "run": rid,
                        "reason": f"an intake run is short; this one went on for {int(MAX_S)} s and was ended"})
    runs.kill_tree(p)


def read(rid: str, msgs: list[dict[str, Any]], pid_: int, log_path: Any) -> None:
    final, live, cost, sid, errored = None, [], None, "", False
    lead = msgs[0]
    for line in runs.tail(log_path, pid_):
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        if ev.get("type") == "assistant" and not ev.get("parent_tool_use_id"):
            for c in (ev.get("message", {}).get("content") or []):
                if c.get("type") == "text" and c.get("text"):
                    live.append(c["text"])
                elif c.get("type") == "tool_use":
                    live.append("· " + textrules.describe_tool(c))
            with store.lock:
                lead["live"] = "\n".join(live)[-4000:]
            store.save_and_push()
        elif ev.get("type") == "result":
            final, cost, sid = ev.get("result") or "", ev.get("total_cost_usd"), str(ev.get("session_id") or "")
            errored = bool(ev.get("is_error"))
        elif ev.get("type") == "system" and ev.get("subtype") == "init":
            usage.seen(rid, ev)                          # the model Claude says it runs on
    usage.record_end(rid, {"state": "failed" if final is None or errored else "answered", "cost": cost})
    finish(rid, msgs, final, cost, sid, errored)


def finish(rid: str, msgs: list[dict[str, Any]], final: str | None, cost: Any, sid: str, errored: bool) -> None:
    """The intake run ended: its answer goes under the first message it took, the rest are answered with it."""
    lead = msgs[0]
    with store.lock:
        cur = running()
        by_user = bool(cur and cur.get("run") == rid and cur.get("stopped"))
    if by_user:
        ended_by_stop(rid, msgs)
        return
    if final is None or errored or not final.strip():
        why = "it ended without an answer" if final is None else "it ended with an error: " + textrules.short(final, 160)
        with store.lock:
            for p in store.state["permissions"]:         # its open cards have nobody waiting for them
                if p.get("thread") == "ORCH" and str(p.get("run") or "") == rid and p.get("state") in ("waiting", "deciding"):
                    p.update(state="expired", message="The run that asked this is over.", endedAt=store.now())
            lead.pop("merged", None)
        give_back(msgs, why)
        return
    relay = None
    with store.lock:
        o = store.state["threads"]["ORCH"]
        lane = box()
        cur = lane.pop("cur", None) or {}
        _proc.pop("p", None)
        if sid:
            lane["ccid"] = sid                           # the next intake run during this main run goes on from here
        lead.update(state="answered", answer=textrules.split_closing(final), answeredAt=store.now(), cost=cost, live="")
        lead.pop("lane", None)
        for m in msgs[1:]:
            m.update(state="merged", mergedInto=lead["id"], answeredAt=store.now(), live="")
            m.pop("lane", None)
        settle_merged(lead)
        summ = textrules.parse_summary(lead["answer"])
        made = list(cur.get("made") or [])
        lane.setdefault("log", []).append({"at": time.strftime("%H:%M"), "took": run_text(lead),
                                           "done": summ.get("done") or textrules.short(final, 200), "made": made})
        lane["log"] = lane["log"][-KEEP_LOG:]
        lane.setdefault("unseen", []).append(lane["log"][-1])     # for the main run's next message (note())
        lane["unseen"] = lane["unseen"][-KEEP_LOG:]
        if not textrules.is_none(summ.get("needs")):
            # its question shows on ORCH's row now; the main run's report keeps it unless it asks something itself
            lane["ask"] = {"needs": summ["needs"], "options": summ.get("options") or []}
            o["needs"], o["options"] = summ["needs"], summ.get("options") or []
            if not main_busy():
                o["status"] = "need"
        for p in store.state["permissions"]:
            if p.get("thread") == "ORCH" and str(p.get("run") or "") == rid and p.get("state") in ("waiting", "deciding"):
                p.update(state="expired", message="The run that asked this is over.", endedAt=store.now())
        hand = MAIN_LINE.search(final)
        if hand and not textrules.is_none(hand.group(1)):
            words = "\n\n".join(f"({source_of(m)}): {m.get('text') or ''}" for m in members(lead))
            relay = {"id": uuid.uuid4().hex[:10], "thread": "ORCH", "at": store.now(), "state": "queued", "now": True,
                     "by_orch": True, "orch_kind": "intake-relay",
                     "text": ("Your intake run (your parallel lane, which took these messages while you worked) hands "
                              f"this to you: {hand.group(1).strip()}\n\nThe messages, word for word:\n\n{words}")}
            store.state["messages"].append(relay)
            if steer.can_steer("ORCH", o, relay):
                steer.steer_into(o, relay)                  # into the main run's live turn
        idle = not main_busy()
        nxt = next((m for m in store.state["messages"] if m.get("thread") == "ORCH" and m.get("state") == "queued"), None)
    store.log_decision({"thread": "ORCH", "decision": "intake-answered", "source": "rule", "lane": "intake", "run": rid,
                        "messages": [m["id"] for m in msgs], "made": made, "relayed": bool(relay),
                        "message": textrules.short(summ.get("done") or final, 300)})
    store.save_and_push()
    threading.Thread(target=summaries.summarize, args=(lead,), daemon=True).start()
    if idle and nxt:                                         # the main run ended meanwhile and something waits
        runs.start_run("ORCH", nxt)
    else:
        tick()                                               # more came in meanwhile: their own intake run


def note() -> str:
    """Once, with the main run's next message: what the intake lane did meanwhile."""
    with store.lock:
        o = store.state["threads"].get("ORCH") or {}
        lane = o.get("intakeLane") or {}
        seen = lane.pop("unseen", None) or []
    if not seen:
        return ""
    return ("(board: while your main run worked, your intake run handled these messages in parallel, with your rules; "
            "they are done, don't do them again: " + "; ".join(
                f"{e.get('at')}: {textrules.short(e.get('took'), 240)} -> {textrules.short(e.get('done'), 200)}"
                + (f" (made {', '.join(e['made'])})" if e.get("made") else "") for e in seen) + ")\n\n")


def main_ended(o: dict[str, Any]) -> None:
    """ORCH's main run ended (runs.read_run, under the lock): a question the intake run left on the row stays when
    the main run's report asks nothing itself."""
    lane = o.get("intakeLane") or {}
    ask = lane.pop("ask", None)
    if ask and textrules.is_none(o.get("needs")):
        o["needs"], o["options"] = ask["needs"], ask.get("options") or []


def recover_at_start() -> None:
    """At the board's start: an intake run from before is not re-attached (its process may still finish, but its
    answer has nobody reading it); its messages go back to the main lane's queue. Messages merged into a main run that
    did not come back wait in the queue again. Under the lock."""
    o = store.state["threads"].get("ORCH")
    if not o:
        return
    (o.get("intakeLane") or {}).pop("cur", None)
    by_id = {m.get("id"): m for m in store.state["messages"]}
    for m in store.state["messages"]:
        if m.get("thread") != "ORCH":
            continue
        lead = by_id.get(m.get("mergedInto")) if m.get("state") == "merged" else None
        if m.get("state") == "intake" or (m.get("state") == "merged" and (m.get("lane") == "intake" or not lead
                                                                         or lead.get("state") not in ("running", "answered"))):
            m.update(state="queued", live="")
            for k in ("lane", "merged", "mergedInto"):
                m.pop(k, None)
