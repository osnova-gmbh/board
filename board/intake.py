"""ORCH's intake lane: parallel triage for an available local Claude session.

The orchestrator has one main conversation, and a message sent while its run goes used to wait in its queue until
the run ended (12 Dec: a request and two corrections waited for many minutes while the orchestrator watched a long
step, and the user's unrelated work could not be dispatched). Now:

- Other engines, cloud runs and unavailable Claude sessions use the main run's steering or queue.
- User messages wake available intake immediately. Thread notes settle for a few seconds (SETTLE) so that
  corrections join them. Both go to an intake run: a short, separate
  Claude run with the orchestrator's own rules and permissions, that triages, creates threads, answers and sends to
  threads, in parallel with the main run. It reads the board's state itself; it never waits on long steps.
- Everything that waits when an intake run starts goes into that one run, read as one request: a later message
  corrects or adds to an earlier one. The same holds for the main lane: when ORCH's next queued message starts, the
  user's and threads' messages queued behind it go into the same run (merge_queued), never one by one.
- An intake run is the orchestrator itself, in a second lane: it starts as a FORK of the main run's current
  conversation (`claude --resume <the main run's session> --fork-session`), so it has the whole history and the same
  decision power, runs beside the main run for a short time and is then dropped; its conversation is never resumed. The
  prompt cache of the main run carries the history (same model, effort, system prompt and tools), so the history is
  read, not paid for again. Where the session can't be forked (the main run's first message has no saved conversation
  yet, its file is gone, "orch_intake_fork": false in board-settings.json, or the fork failed), the
  intake run is a separate fresh Claude run with a short summary of the main run's work, as before; that is logged
  ("intake-fork-fallback"). A later intake run finds what the earlier ones did in the one-line notes it is given.
- What an intake run did comes to the main run with its next message (note()), once: which messages it took, what it
  answered, which threads it made. A message that is about the main run's own work is handed into the main run (its
  "FOR THE MAIN RUN:" line, steered into the live turn).
- Board events, review rounds and CI-watch notes (BOARD_KINDS) also go to the intake lane while the main run is busy
  (W2.4: before, they waited for the end of the main run's long turn). One lane per thread at a time: such a message
  goes to the intake lane only when every thread it names is free of the main run's current message, and while the
  intake run holds them (its "claims"), the main lane does not start a board message about those threads (claimed()).
  A board message that names no thread stays in the main lane. "orch_intake_board": false in board-settings.json
  keeps them all in the main lane again. Other board-made messages (check-ins, continues, retries) stay there always.

Guarantees kept: every call of an intake run goes through the same board routes and checks as the main run's (the
policy hook, the permission bridge, /api/threads/new); the user's words are labelled as theirs and a thread's note as
the thread's; the threads an intake run makes form the batch of the messages it took (batches.open_for_orch).
"""
from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
import subprocess
import threading
import time
import uuid
from typing import Any

from . import agents, config, continuity, engines, fence, peers, runs, steer, store, summaries, textrules, usage
from .engines import events

LANE = "ORCH_intake"          # its runs' mark (board/peers.py); the board's routes read it as the orchestrator
# An explicit settle interval opts user messages into the same correction window as thread notes.
USER_SETTLE = float(os.environ.get("BOARD_INTAKE_SETTLE") or 0)
SETTLE = float(os.environ.get("BOARD_INTAKE_SETTLE") or 12)
MAX_S = float(os.environ.get("BOARD_INTAKE_MAX_S") or 900)    # an intake run is short: ended after this
KEEP_LOG = 12                 # intake results kept for the main run's note
MAIN_LINE = re.compile(r"(?im)^\W*FOR THE MAIN RUN:\s*(.+)$")

_timer: dict[str, Any] = {"t": None}
_proc: dict[str, Any] = {}     # the running intake process, if any: {"p": Popen}


def enabled() -> bool:
    """board-settings.json "orch_intake": false switches the lane off (on by default)."""
    return config.setting("orch_intake", True) is not False


def fork_enabled() -> bool:
    """board-settings.json "orch_intake_fork": false makes every intake run a separate fresh run again (on by default)."""
    return config.setting("orch_intake_fork", True) is not False


def fork_source(o: dict[str, Any]) -> tuple[str, str]:
    """(session id, '') of the main run's conversation an intake run can fork, or ('', why not). Under the lock."""
    if not fork_enabled():
        return "", "forking is switched off (orch_intake_fork)"
    eng = engines.engine_of(o)
    if o.get("cloud") or engines.caps_of(eng).sid_field != "ccid":         # only Claude Code's own session can be forked
        return "", f"the main run is not a local Claude run ({'cloud' if o.get('cloud') else eng})"
    ccid = str(o.get("ccid") or "")
    if not ccid:
        return "", "the main run has no saved conversation yet (its first message)"
    if not agents.claude_transcript(ccid):
        return "", f"the main run's conversation {ccid[:8]} is not on disk"
    return ccid, ""


RELAYED = "supervisor"
# Board-made messages to ORCH that may take the parallel lane: they name the threads they are about.
BOARD_KINDS = frozenset({"events", "review-round", "ci-watch", "review-findings"})


def source_of(m: dict[str, Any]) -> str:
    """Who wrote a message to ORCH, as its label in a merged run."""
    if m.get("from_thread"):
        return f"a note from thread {m['from_thread']}, not the user's words"
    if m.get("from_agent"):
        return "an agent's message, not the user's words"
    if m.get("orch_kind") in BOARD_KINDS:
        return f"the board's own {m['orch_kind']} note, not the user's words"
    if m.get("relay"):
        return f"{RELAYED} ({m['relay']})"
    return "the user's own words" if m.get("principal") == "user" else str(m.get("principal") or "unknown")


def eligible(m: dict[str, Any]) -> bool:
    """A queued message to ORCH that may go to the intake lane or be merged: the user's own, a thread's note or an
    agent's message. Board-made ones (events, rounds, check-ins, continues), compactions, reviews and stop orders
    keep their own way, one by one."""
    return (m.get("thread") == "ORCH" and m.get("state") == "queued" and not m.get("by_orch") and not m.get("event")
            and not m.get("orch_kind") and not m.get("compact") and not m.get("review") and not m.get("auto")
            and not m.get("stop_order") and not m.get("intakeFailed"))


def board_enabled() -> bool:
    """board-settings.json "orch_intake_board": false keeps board events, rounds and CI-watch notes in the main lane."""
    return config.setting("orch_intake_board", True) is not False


def board_kind(m: dict[str, Any]) -> bool:
    """A board event, review round or CI-watch note to ORCH, as it waits in the queue."""
    return (m.get("thread") == "ORCH" and m.get("state") == "queued" and m.get("orch_kind") in BOARD_KINDS
            and not m.get("compact") and not m.get("review") and not m.get("stop_order") and not m.get("intakeFailed"))


def threads_of(m: dict[str, Any] | None) -> set[str]:
    """The board's threads a message to ORCH is about: its "about" list, else the thread ids its text names. Under the
    lock."""
    from .plugins.core.orchestration import orch
    if not m:
        return set()
    known = store.state["threads"]
    if isinstance(m.get("about"), list):
        return {str(x) for x in m["about"] if str(x) in known and x != "ORCH"}
    text = str(m.get("text") or "")
    return {k for k in known if k != "ORCH" and orch.mentions(text, k)}


def main_claims() -> set[str]:
    """The threads ORCH's main run acts on now: those its running message (and what is merged into it) names."""
    lead = next((m for m in store.state["messages"] if m.get("thread") == "ORCH" and m.get("state") == "running"), None)
    out: set[str] = set()
    for m in members(lead) if lead else []:
        out |= threads_of(m)
    return out


def takes_board(o: dict[str, Any]) -> bool:
    """The intake lane is free to take a board note for a busy main run now (orch.flush_events sends its events then,
    instead of holding them for the main run's end). Under the lock."""
    return (enabled() and board_enabled() and main_busy() and not running() and not o.get("hold")
            and not o.get("stopping") and can_intake(o))


def claimed(m: dict[str, Any]) -> bool:
    """A board message the main lane must not start now: the running intake run holds a thread it names (one lane
    per thread at a time). Under the lock."""
    cur = running()
    if not cur or m.get("orch_kind") not in BOARD_KINDS:
        return False
    return bool(threads_of(m) & set(cur.get("claims") or []))


def joined_text(msgs: list[dict[str, Any]]) -> str:
    """Several messages as one request, each labelled with who wrote it."""
    if len(msgs) == 1:
        return run_text(msgs[0]) if not msgs[0].get("merged") else str(msgs[0].get("text") or "")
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
    if m.get("merged"):
        return joined_text(members(m))
    if m.get("relay"):         # one message, but not typed on the page: said so, as in a merged run
        body = fence.clean(m.get("text"), fence.new_marker())
        return f"Supervisor ({m['relay']}), no user consent:\n\n{body}"
    return str(m.get("text") or "")

def plan_from_user(m: dict[str, Any]) -> bool:
    """Only when every message of a merged run is the user's own is its plan the user's request."""
    return all(x.get("principal") == "user" for x in members(m))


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


def _active(rid: str) -> dict[str, Any] | None:
    """Only the current, uncancelled run may publish anything. Caller holds store.lock."""
    cur = running()
    return cur if cur and cur.get("run") == rid and not cur.get("stopped") else None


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


def offer(*, immediate: bool = False) -> None:
    """Wake intake outside the send lock. A later note must never postpone a user's wake."""
    if immediate:
        threading.Thread(target=tick, daemon=True, name="orch-intake").start()
        return
    t = threading.Timer(SETTLE + 0.2, tick)
    t.daemon = True
    old, _timer["t"] = _timer.get("t"), t
    if old:
        old.cancel()
    t.start()


def _local_engine(o: dict[str, Any]) -> str:
    """Healthy local engine for a parallel intake run, or '' when none can run."""
    engine = engines.engine_of(o)
    if o.get("cloud"):
        cwd = str(o.get("cwd") or "")
        if not cwd or not pathlib.Path(cwd).is_dir():
            return ""
        candidates = (engine, agents.agents_engine())
        for cand in dict.fromkeys(candidates):
            if not continuity.is_out(cand) and not agents.engine_missing(cand):
                return cand
        return ""
    if engine != engines.CLAUDE:
        if engine not in (engines.CODEX, engines.ANTIGRAVITY, engines.PI) or steer.can_steer("ORCH", o):
            return ""
    return engine if not continuity.is_out(engine) and not agents.engine_missing(engine) else ""


def can_intake(o: dict[str, Any]) -> bool:
    """Parallel intake runs for a healthy local Claude session (forked or fresh), for a healthy local Codex,
    Antigravity or Pi ORCH run when the main run cannot take live steering, and as an independent local fresh run
    when ORCH's main run is in the cloud."""
    return bool(_local_engine(o))


def due(now_s: float | None = None) -> list[dict[str, Any]]:
    """The messages an intake run takes now, or []. Under the lock."""
    now_s = time.time() if now_s is None else now_s
    if not enabled() or not main_busy() or running():
        return []
    o = store.state["threads"].get("ORCH") or {}
    if o.get("hold") or o.get("stopping") or not can_intake(o):
        return []
    pend = [m for m in store.state["messages"] if eligible(m)]
    board: list[dict[str, Any]] = []
    if board_enabled():
        busy_on = main_claims()
        board = [m for m in store.state["messages"] if board_kind(m) and threads_of(m) and not threads_of(m) & busy_on]
    if pend and not any(m.get("now") or m.get("intakeNow") for m in pend) \
            and max(store.ts(m.get("at")) for m in pend) > now_s - SETTLE:
        return []                                   # the last one is too fresh: a correction may follow (board ones wait with it)
    return sorted(pend + board, key=lambda m: store.ts(m.get("at")))


def drop_orphans() -> None:
    """Copies of forks that could not be removed yet (the board restarted while the fork ran, or the file was locked for
    a moment when it ended): dropped once their process has let go of the file; until then they stay on the list. Called
    on every pass of the board's loop (tick)."""
    with store.lock:
        todo = list((store.state["threads"].get("ORCH") or {}).get("intakeLane", {}).get("orphans") or [])
    left = [sid for sid in todo if agents.claude_transcript(sid) and not drop_fork(sid)]
    if todo:
        with store.lock:
            lane = (store.state["threads"].get("ORCH") or {}).get("intakeLane")
            if lane is not None:
                lane["orphans"] = left


def tick() -> bool:
    """Start an intake run when messages wait for a busy orchestrator. True when one started."""
    drop_orphans()
    with store.lock:
        msgs = due()
        if not msgs:
            return False
        rid = uuid.uuid4().hex[:8]
        for m in msgs:
            m.update(state="intake", startedAt=store.now(), live="", lane="intake")
        claims = sorted(set().union(*(threads_of(m) for m in msgs if m.get("orch_kind") in BOARD_KINDS)))
        box()["cur"] = {"run": rid, "msgs": [m["id"] for m in msgs], "at": store.now(), "made": [], "claims": claims}
    store.log_decision({"thread": "ORCH", "decision": "intake", "source": "rule", "lane": "intake",
                        "messages": [m["id"] for m in msgs], "claims": claims,
                        "reason": "the orchestrator's main run is busy: these go to a parallel intake run"})
    try:
        return start(rid, msgs)
    except Exception as e:                      # couldn't start: back to the main lane's queue, nothing lost
        give_back(rid, msgs, f"the intake run could not start: {type(e).__name__}: {textrules.short(str(e), 160)}")
        return False


def stop(why: str = "stopped by you.") -> bool:
    """The user's stop (the row's stop, "stop all agents", a hold with stop) ends the intake run too: its process is
    ended, and what it took is stopped, never given back to run again. True when an intake run was going."""
    with store.lock:
        cur = running()
        if not cur:
            return False
        cur["stopped"] = why
        pid_ = cur.get("pid")
        p = _proc.get("p") if pid_ is not None else None
        ids = set(cur.get("msgs") or [])
        msgs = [m for m in store.state["messages"] if m.get("id") in ids]
    store.log_decision({"thread": "ORCH", "decision": "intake-stopped", "source": "user", "run": cur.get("run"),
                        "reason": why})
    if p is None and isinstance(pid_, int):
        p = type("Proc", (), {"pid": pid_})()
    # Stop owns cleanup even if no reader ever starts. A late reader cannot publish an answer.
    try:
        if p is not None:
            runs.kill_tree(p)
    finally:
        ended_by_stop(str(cur["run"]), msgs)
    return True


def ended_by_stop(rid: str, msgs: list[dict[str, Any]]) -> None:
    """The intake run ended on the user's stop: its messages are stopped (the user decides what comes next)."""
    with store.lock:
        cur = running()
        if not cur or cur.get("run") != rid:
            return
        why = str(cur.get("stopped") or "stopped by you.")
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
        o = store.state["threads"].get("ORCH") or {}
        # Only the main run can clear its stop while it is still draining.
        idle = not main_busy()
        if idle:
            o.pop("stopping", None)
        idle = idle and not runs.stop_held(o)
        nxt = next((m for m in store.state["messages"] if m.get("thread") == "ORCH" and m.get("state") == "queued"), None)
    store.save_and_push()
    if idle and nxt:
        runs.start_run("ORCH", nxt)


def give_back(rid: str, msgs: list[dict[str, Any]], why: str) -> bool:
    """The intake run failed: its messages wait for the main run again (never sent to an intake run twice)."""
    with store.lock:
        if not _active(rid):
            return False
        for p in store.state["permissions"]:
            if p.get("thread") == "ORCH" and p.get("run") == rid and p.get("state") in ("waiting", "deciding"):
                p.update(state="expired", message="The run that asked this is over.", endedAt=store.now())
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
    return True


def context_note(o: dict[str, Any], main_msg: dict[str, Any] | None, forked: bool = False) -> str:
    """What an intake run is told about the board's orchestrator. A fork has the main run's history already: it is
    told what it is, and what earlier intake runs did. A separate run is also told what the main run works on. Under
    the lock."""
    log = box().get("log") or []
    if forked:
        lines = ["You are the orchestrator's INTAKE run: a fork of your own conversation above, as it stands now. Your main "
                 "run is busy with a long turn and goes on in parallel; it does not see this conversation. You have its "
                 "whole history and the same rules, permissions and decision power. New messages must not wait for the "
                 "main run: handle them now. Triage and size them, make the threads (one per task, never a second thread "
                 "for a request that already has one: check state.json and the threads named in the board's note below "
                 "first), answer questions, send to threads, answer what is yours to decide. What happened in the main "
                 "run after this fork is not in your history: the board's note below is read now."]
    else:
        lines = ["You are the orchestrator's INTAKE run. The orchestrator's main run is busy with a long turn, and these new "
                 "messages must not wait for it. Handle them now, with the same rules as always: triage and size them, make "
                 "the threads (one per task, never a second thread for a request that already has one: check state.json and "
                 "the threads named below first), answer questions, send to threads, answer what is yours to decide."]
    lines.append("Keep this run short: never watch CI, wait for a pull request, sleep or poll, and never do the main run's work. "
                 "When a message is about the main run's own current work (a correction of it, a stop, a change to it), do "
                 "nothing about it yourself; put one line FOR THE MAIN RUN: <what the main run must know, with the user's "
                 "words> before your closing lines, and the board hands it into the main run's turn.")
    claims = (running() or {}).get("claims") or []
    if claims:
        lines.append("Board events, review rounds and CI-watch notes among the messages are yours to act on now, by the "
                     "same rules as in the main run, for the threads they name (" + ", ".join(claims) + "): the main run "
                     "leaves those threads to you until you end, and is working on other threads. Act on each item once "
                     "and reply with one short line per item.")
    if main_msg is not None and not forked:
        lines.append("The main run works on: " + textrules.short(run_text(main_msg), 600))
    if log:
        lines.append("Earlier intake runs during this main run (newest last)" +
                     (", done after your history above ends; the main run is told too:" if forked else ":"))
        for e in log[-6:]:
            lines.append(f"- {e.get('at', '')}: took {textrules.short(e.get('took'), 200)} -> {textrules.short(e.get('done'), 200)}"
                         + (f"; made {', '.join(e['made'])}" if e.get("made") else ""))
    return "\n".join(lines)


def start(rid: str, msgs: list[dict[str, Any]], fork: bool = True) -> bool:
    from .plugins.core.orchestration import orch
    with store.lock:
        cur = _active(rid)
        if not cur:
            return False
        o = store.state["threads"]["ORCH"]
        eng = _local_engine(o)
        if not eng:
            raise RuntimeError("ORCH no longer supports parallel intake")
        driver = engines.get(eng)
        lane = box()
        main_run = str(o.get("runId") or "")
        if lane.get("mainRun") != main_run:     # a new main run: the earlier intake notes start fresh
            lane.update(mainRun=main_run, ccid="", log=[])
        main_msg = next((m for m in store.state["messages"] if m.get("thread") == "ORCH" and m.get("state") == "running"), None)
        lead = msgs[0]
        if len(msgs) > 1:
            lead["merged"] = [m["id"] for m in msgs[1:]]
            for m in msgs[1:]:
                m.update(state="merged", mergedInto=lead["id"])
        src, why = fork_source(o) if fork else ("", "the fork failed before")
        text = (context_note(o, main_msg, forked=bool(src)) + "\n\n" + orch.board_view() + "The new messages:\n\n"
                + run_text(lead))
        # a fallback run goes on in the intake conversation of the main run it started in (as before the fork)
        t = dict(o, ccid="" if (src or eng != engines.CLAUDE) else lane.get("ccid") or "", steering=False, engine=eng)
        for sf in ("codex_sid", "agy_sid", "pi_sid", "cloud", "cloudProvider", "cloudSid", "cloudUrl",
                   "cloudTrigger", "cloudModel", "cloudPick", "cloudEnv", "cloudSkills", "cloudSessionEnv",
                   "cloudToolEvents", "cloudSessionSkills", "cloudEffort"):
            t.pop(sf, None)
        cur["fork"] = src[:8] if src else ""
        cur["engine"] = eng
    env = runs.agent_env(MCP_TOOL_TIMEOUT=str(7 * 24 * 3600 * 1000))
    prompt: str | None = text
    if eng == engines.CLAUDE:
        if src:
            store.log_decision({"thread": "ORCH", "decision": "intake-fork", "source": "rule", "lane": "intake", "run": rid,
                                "from": src, "reason": "the intake run starts as a fork of the main run's conversation"})
            args = driver.args("ORCH", t, text, rid, resume=False, fork_from=src)
        else:
            if fork:
                store.log_decision({"thread": "ORCH", "decision": "intake-fork-fallback", "source": "rule", "lane": "intake",
                                    "run": rid, "reason": why + ": the intake run is a separate fresh run"})
            args = driver.args("ORCH", t, text, rid, resume=bool(t["ccid"]))
    else:
        if fork:
            store.log_decision({"thread": "ORCH", "decision": "intake-fork-fallback", "source": "rule", "lane": "intake",
                                "run": rid, "reason": why + ": the intake run is a separate fresh run"})
        from .engines.base import RunContext
        rules = "" if engines.caps_of(eng).system_prompt else runs.rules_in_message("ORCH", t)
        plan = driver.plan_run(RunContext("ORCH", t, lead, rid, text, rules=rules))
        if plan.exe:
            refused = config.refused_exe(plan.exe)
            if refused:
                raise RuntimeError(refused)
        args, prompt = plan.args, plan.prompt
        env.update(plan.env)
    log_path = config.LOGS / f"{LANE}-{rid}.jsonl"
    facts = runs.launch_facts(args)
    # Planning and process creation both release the lock. Stop may have already freed the lane
    # for another run at either boundary. Never register the old child against that replacement.
    with store.lock:
        if not _active(rid):
            return False
    p = runs.spawn(args, o.get("cwd") or str(config.HERE), log_path, env, prompt)
    with store.lock:
        cur = _active(rid)
        if cur:
            _proc["p"] = p
            cur.update(pid=p.pid, pidStarted=peers.started(p.pid), log=str(log_path))
    if cur is None:
        runs.kill_tree(p)
        return False
    usage.record_start(LANE, rid, t, kind="orchestrator", **facts)     # the run ledger: what its command line asks for
    store.save_and_push()
    guard = threading.Timer(MAX_S, overdue, args=(rid, p))     # a run that hangs never keeps its messages
    guard.daemon = True
    guard.start()
    threading.Thread(target=read, args=(rid, msgs, p.pid, log_path, p), daemon=True, name=f"intake-read-{rid}").start()
    return True


def overdue(rid: str, p: Any) -> None:
    """The intake run went on longer than MAX_S: it is ended; what it took goes back to the main lane (read/finish)."""
    with store.lock:
        if run_id() != rid:
            return
        cur = running()
        if cur is not None:
            cur["overdue"] = True          # a fork that ran out its time is not run again as a second run (finish)
    store.log_decision({"thread": "ORCH", "decision": "intake-overdue", "source": "rule", "run": rid,
                        "reason": f"an intake run is short; this one went on for {int(MAX_S)} s and was ended"})
    runs.kill_tree(p)


def read(rid: str, msgs: list[dict[str, Any]], pid_: int, log_path: Any,
         process: subprocess.Popen[Any] | None = None) -> None:
    final, live, cost, sid, errored, used = None, [], None, "", False, None
    lead, seen = msgs[0], ""
    with store.lock:
        cur = running()
        forked = bool(cur and cur.get("run") == rid and cur.get("fork"))
    tokens = usage.TokenCount(fresh=not forked)
    lines = runs.tail(log_path, pid_, process=process) if process is not None else runs.tail(log_path, pid_)
    for line in lines:
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        tokens.see(ev)
        ty = ev.get("type")
        if ty == "board.finished":
            break
        if ty == "thread.started" and ev.get("thread_id"):
            seen = str(ev["thread_id"])
            continue
        if ty == "turn.failed":
            errored = True
            if not final and ev.get("error"):
                final = str(ev["error"])
            continue
        parsed = events.read(ev)
        said = [e for e in parsed if e.kind in ("say", "work") and e.data.get("main") and e.text]
        if (ty == "assistant" and not ev.get("parent_tool_use_id")) or said:
            for e in said:
                live.append(e.text)
                if e.kind == "say" and e.data.get("final"):
                    final = e.text
            with store.lock:
                if not _active(rid):
                    continue
                lead["live"] = "\n".join(live)[-4000:]
            store.save_soon("ORCH")
        for e in parsed:                    # the same for every engine's lines (board/engines/events.py)
            if e.kind == "turn_end":
                final, cost, sid = e.data["final"], e.data["cost"], e.data["session"]
                errored, used = e.data["is_error"], e.data["usage"]
            elif e.kind == "turn_usage":
                if e.data.get("usage") is not None:
                    used = e.data["usage"]
                if e.data.get("cost") is not None:
                    cost = e.data["cost"]
            elif e.kind == "init":
                usage.seen(rid, ev)                  # the model Claude says it runs on
                seen = e.data["session"]
                if forked and seen:
                    with store.lock:                 # kept, so a restart of the board can still drop its copy
                        cur = running()
                        if cur is not None and cur.get("run") == rid:
                            cur["forkSid"] = seen
    sid = sid or seen
    try:
        outcome = finish(rid, msgs, final, cost, sid, errored, used)
        usage.record_end(rid, {"state": outcome, "cost": cost}, tokens)
    finally:
        if forked:
            drop_fork(sid or seen)


def own_cost(reported: float, lead: dict[str, Any]) -> float:
    """What a forked run itself cost. Claude Code starts a fork's running total at its parent's total as of the
    parent's last finished run, so the reported figure is that plus the fork's own spend: the board's per-answer costs
    are "the increase over the total before", and a fork must not book the whole main session again. The base is the
    last total a main-lane answer of ORCH reported (the latest one, not the highest: after a session reset an older
    answer's total belongs to a conversation that is gone). Under the lock."""
    mains = [m for m in store.state["messages"]
             if m is not lead and m.get("thread") == "ORCH" and isinstance(m.get("cost"), (int, float))
             and not m.get("viaFork") and m.get("lane") != "intake" and m.get("state") == "answered"]
    base = float(max(mains, key=lambda m: store.ts(m.get("answeredAt")))["cost"]) if mains else 0.0
    return round(reported - base, 6) if 0 <= base <= reported else reported


def drop_fork(sid: str) -> bool:
    """A forked intake run is dropped: its conversation (a copy of the main run's whole history, saved by Claude Code as
    a file of its own) is removed, so intake runs don't pile up copies of it on disk. Never the main run's own."""
    with store.lock:
        main = str((store.state["threads"].get("ORCH") or {}).get("ccid") or "")
        old = [str(x) for x in (store.state["threads"].get("ORCH") or {}).get("oldCcids") or []]
    if not re.fullmatch(r"[0-9a-fA-F-]{8,64}", sid or "") or sid == main or sid in old:
        return False
    path = agents.claude_transcript(sid)
    if not path:
        return False
    try:
        os.remove(path)
        sub = pathlib.Path(path).with_suffix("")             # its folder (sub-agents' files, tool results), if any
        if sub.is_dir():
            shutil.rmtree(sub, ignore_errors=True)
    except OSError:                                   # its process may still hold the file: tried again by drop_orphans
        with store.lock:
            lane = box()
            if sid not in (lane.get("orphans") or []):
                lane.setdefault("orphans", []).append(sid)
        return False
    return True


def tokens(used: Any) -> dict[str, int]:
    """What a run's result line says it read and wrote, as plain numbers: the cache's share of the history."""
    u = used if isinstance(used, dict) else {}
    return {k: int(u.get(k) or 0) for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens",
                                             "output_tokens")}


def finish(rid: str, msgs: list[dict[str, Any]], final: str | None, cost: Any, sid: str, errored: bool,
           used: Any = None) -> str:
    """Commit the result only for the owning run and return its outcome for the ledger."""
    lead = msgs[0]
    if final is None or errored or not final.strip():
        why = "it ended without an answer" if final is None else "it ended with an error: " + textrules.short(final, 160)
        if retry_plain(rid, msgs, why) or give_back(rid, msgs, why):
            return "failed"
        return "stopped"
    relay = None
    with store.lock:
        cur = _active(rid)
        if not cur:
            return "stopped"
        o = store.state["threads"]["ORCH"]
        lane = box()
        lane.pop("cur")
        _proc.pop("p", None)
        if sid and not cur.get("fork") and cur.get("engine", engines.CLAUDE) == engines.CLAUDE:
            lane["ccid"] = sid                           # a separate run: the next one goes on from here (a fork is dropped)
        reported = cost
        if cur.get("fork") and isinstance(cost, (int, float)):
            cost = own_cost(float(cost), lead)
        lead.update(state="answered", answer=textrules.split_closing(final), answeredAt=store.now(), cost=cost, live="")
        if cur.get("fork"):
            lead.update(viaFork=True, costReported=reported)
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
                     "principal": "orchestrator", "by_orch": True, "orch_kind": "intake-relay",
                     "text": ("Your intake run (your parallel lane, which took these messages while you worked) hands "
                              f"this to you: {hand.group(1).strip()}\n\nThe messages, word for word:\n\n{words}")}
            store.state["messages"].append(relay)
            if steer.can_steer("ORCH", o, relay):
                steer.steer_into(o, relay)                  # into the main run's live turn
        idle = not main_busy()
        nxt = next((m for m in store.state["messages"] if m.get("thread") == "ORCH" and m.get("state") == "queued"), None)
    store.log_decision({"thread": "ORCH", "decision": "intake-answered", "source": "rule", "lane": "intake", "run": rid,
                        "messages": [m["id"] for m in msgs], "made": made, "relayed": bool(relay),
                        "fork": bool(cur.get("fork")), "cost": cost, "costReported": reported, "tokens": tokens(used),
                        "message": textrules.short(summ.get("done") or final, 300)})
    store.save_and_push()
    threading.Thread(target=summaries.summarize, args=(lead,), daemon=True).start()
    if idle and nxt:                                         # the main run ended meanwhile and something waits
        runs.start_run("ORCH", nxt)
    else:
        tick()                                               # more came in meanwhile: their own intake run
    return "answered"


def retry_plain(rid: str, msgs: list[dict[str, Any]], why: str) -> bool:
    """A forked intake run ended without an answer (the session could not be forked after all): its messages go to one
    separate fresh run at once, logged, never a second fork. True when that run started."""
    with store.lock:
        cur = _active(rid)
        if not cur or not cur.get("fork") or cur.get("overdue"):
            return False
        new = uuid.uuid4().hex[:8]
        made = list(cur.get("made") or [])
        for p in store.state["permissions"]:             # the failed run's open cards have nobody waiting for them
            if p.get("thread") == "ORCH" and str(p.get("run") or "") == rid and p.get("state") in ("waiting", "deciding"):
                p.update(state="expired", message="The run that asked this is over.", endedAt=store.now())
        _proc.pop("p", None)
        box()["cur"] = {"run": new, "msgs": [m["id"] for m in msgs], "at": store.now(), "made": made, "retryOf": rid,
                        "claims": list(cur.get("claims") or [])}
    store.log_decision({"thread": "ORCH", "decision": "intake-fork-fallback", "source": "rule", "lane": "intake",
                        "run": rid, "next": new, "reason": f"the forked intake run failed ({why}): once more as a "
                                                           "separate fresh run"})
    try:
        start(new, msgs, fork=False)
    except Exception as e:
        log = f"the separate intake run could not start: {type(e).__name__}: {textrules.short(str(e), 160)}"
        give_back(new, msgs, log)
    return True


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
    lane = o.get("intakeLane") or {}
    gone = lane.pop("cur", None) or {}
    if gone.get("fork") and gone.get("forkSid"):          # its process may still be running: dropped when it can be
        lane.setdefault("orphans", []).append(gone["forkSid"])
    by_id = {m.get("id"): m for m in store.state["messages"]}
    for m in store.state["messages"]:
        if m.get("thread") != "ORCH":
            continue
        lead = by_id.get(m.get("mergedInto")) if m.get("state") == "merged" else None
        if m.get("state") == "intake" and m.get("id") in (gone.get("msgs") or []) and gone.get("made"):
            # the intake run had already made threads from it: read again, it would make them a second time
            made = ", ".join(str(x) for x in gone["made"])
            m.update(state="answered", answeredAt=store.now(), live="",
                     answer=f"The board restarted while the intake run worked on this; it had already made {made}. "
                            "It is not read again: look at those threads, and write again what is missing.")
            store.log_decision({"thread": "ORCH", "decision": "intake-recovered", "source": "rule", "message": m.get("id"),
                                "reason": f"the intake run had made {made} before the restart: its messages are not read twice"})
            continue
        if m.get("state") == "intake" or (m.get("state") == "merged" and (m.get("lane") == "intake" or not lead
                                                                         or lead.get("state") not in ("running", "answered"))):
            m.update(state="queued", live="")
            for k in ("lane", "merged", "mergedInto"):
                m.pop(k, None)


def __getattr__(name: str) -> Any:
    """Preserve access to the shared collaborators without loading them at startup."""
    if name == "orch":
        from importlib import import_module
        return import_module(f".plugins.core.orchestration.{name}", __package__)
    raise AttributeError(name)
