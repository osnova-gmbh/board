"""The short note for each answer (a small model run), and withdrawing "complete" when it still names something open."""
import json
import os
import re
import subprocess
import threading
from typing import Any
from . import buttons, config, prompts, status, store, textrules
from .shapes import Message

def summary_landed(msg: Message) -> None:
    """The summary for msg is written (or failed): a thread that only waited for it moves to "needs you"."""
    tid = str(msg.get("thread") or "")
    with store.lock:
        msg.pop("summarizing", None)
        t = store.state["threads"].get(tid)
        if not t or t.get("needAfterSummary") != msg.get("id"):
            return
        t.pop("needAfterSummary", None)
        if (t.get("status") == "working" and not t.get("deciding") and t.get("run") != "running"
                and not t.get("waitingProbe") and not t.get("waitingReview") and status.is_latest(tid, msg)):
            t["status"] = "need"
    store.save_and_push()


def summarize_then_settle(msg: Message) -> None:
    try:
        summarize(msg)
    finally:
        summary_landed(msg)


def summarize(msg):
    """Short, human-readable version of an answer (title + 2-4 lines), made by a small tool-free model run."""
    text = "\n".join(ln for ln in (msg.get("answer") or "").splitlines()
                     if not re.match(r"\s*[*-]*\s*(OPTION|GOAL REACHED|CHECKPOINT):", ln, re.I))
    if not text.strip():
        return
    asked = " ".join((msg.get("text") or "").split())[:1500]
    if asked.lower().startswith(("keep going toward the goal", "continue")):
        asked = ""                                   # an automatic nudge: there's no question to answer
    facts = buttons.release_facts((store.state["threads"].get(msg.get("thread")) or {}).get("cwd") or "")
    prompt = (prompts.SUMMARY_PROMPT + f"Board facts: {facts}\n\n" + (f"The owner's message:\n{asked}\n\n" if asked else "")
              + "Report:\n" + text[:14000])
    args = [config.CLAUDE, "-p", "--model", "claude-haiku-5-5", "--output-format", "json",
            "--tools", "", "--no-session-persistence", "--strict-mcp-config", "--max-turns", "1"]
    env = dict(os.environ)
    for k in ("CLAUDE_CODE_CHILD_SESSION", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT"):
        env.pop(k, None)
    try:
        if config.refused_exe(args[0]):
            raise RuntimeError(config.refused_exe(args[0]))
        r = subprocess.run(args, cwd=str(config.DATA), capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=180, env=env, input=prompt)       # the prompt on stdin, never in the arguments
        res = json.loads(r.stdout or "{}").get("result") or ""
        j = json.loads(res[res.index("{"):res.rindex("}") + 1])
        with store.lock:
            msg["title"] = str(j.get("title") or "").strip()[:120]
            msg["subtitle"] = str(j.get("subtitle") or "").strip()[:220]
            msg["summary"] = str(j.get("summary") or "").replace("\\n", "\n").strip()[:1200]
        uncomplete_if_open(msg)
        buttons.match_decision_buttons(msg.get("thread"))
        store.save_and_push()
    except Exception as e:
        with store.lock:
            msg["summaryError"] = type(e).__name__


def recheck_complete_at_start(wait: bool = False):
    """At startup: every thread still marked complete whose latest answer (or its summary) asks the user or lists
    open work loses the mark, also while it runs (its next result is judged fresh anyway)."""
    for tid, t in list(store.state["threads"].items()):
        if t.get("complete"):
            last = next((m for m in reversed(store.state["messages"]) if m["thread"] == tid and m.get("answer") and not m.get("review")), None)
            if last:
                uncomplete_if_open(last, at_start=True)
    # text from before this check existed: give it its buttons, or drop it. The git checks run side by side in the
    # background, so a slow folder never holds up the board's start.
    def match_all() -> None:
        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(buttons.match_decision_buttons, list(store.state["threads"])))
    worker = threading.Thread(target=match_all, daemon=True)
    worker.start()
    if wait:
        worker.join()


RELEASE_WORDS = re.compile(r"(?i)\b(push|pushed|pushing|merge|merged|deploy|deployed|publish|published|release)\b")


def summary_adds_release(found: str, answer: str) -> bool:
    """A push/merge/deploy question only the summary writer raised, from "nothing was pushed" (T58, 4 Dec). It doesn't
    reopen a finished thread: work kept local is finished under the hard limits. It isn't hidden either:
    match_decision_buttons gives it its button when the action is possible, and drops it from the text when not."""
    if not RELEASE_WORDS.search(found):
        return False
    summ = textrules.parse_summary(answer)
    if not textrules.is_none(summ.get("needs") or "") or (summ.get("goal_reached") or "").strip().lower().startswith("no"):
        return False
    body = "\n".join(ln for ln in answer.splitlines() if not textrules.SUMMARY_LINE.match(ln))
    return not any(RELEASE_WORDS.search(s) and textrules.OPEN_IN_PROSE.search(s) for s in re.split(r"(?<=[.!?])\s+|\n", body))


def uncomplete_if_open(msg, at_start=False):
    """The summary often arrives after the decision: a thread already judged complete whose summary still names
    something open or asks the user goes back to asking the user, without the move-to-done button."""
    tid = str(msg.get("thread") or "")
    with store.lock:
        t = store.state["threads"].get(tid)
        last: Any = next((m for m in reversed(store.state["messages"]) if m["thread"] == tid and m.get("answer") and not m.get("review")), None)
        if not t or not t.get("complete") or last is not msg or (t.get("run") == "running" and not at_start):
            return
        if not at_start and not status.is_latest(tid, msg):     # a newer turn has started: its own result decides
            return
        if (t.get("lastDecision") or {}).get("waived"):
            return                                    # the engine named what's left optional or deferred (B9, B13)
        # optional extras and items the user put off never withdraw complete: only required items count
        found = textrules.self_says_open(msg.get("answer") or "") or textrules.open_in_prose(textrules.blocking_part(
            (msg.get("answer") or "") + "\n" + (msg.get("summary") or "") if at_start else (msg.get("summary") or "")))
        if found and summary_adds_release(found, msg.get("answer") or ""):
            found = ""
        if not found:
            return
        if t.get("run") == "running":                 # only the stale mark goes: the running turn keeps its status
            t["complete"] = False
            t["options"] = [o for o in (t.get("options") or []) if (o.get("label") or "").strip().lower() != "move to done"]
            return
        t["complete"] = False
        status.show_need(tid, t, msg, check_latest=False)
        t["needs"] = textrules.short(found, 240)
        t["options"] = [o for o in (t.get("options") or []) if (o.get("label") or "").strip().lower() != "move to done"]
        t["options"] = t["options"] or status.fallback_options(t)
        ld = t.get("lastDecision") or {}
        t["lastDecision"] = dict(ld, kind="ask-user", words="asks you", short=textrules.short(t["needs"], 70), at=store.now(),
                                 reason=(ld.get("reason") or "") + " · the board kept this for you: its summary still asks you")
    store.log_decision({"thread": tid, "decision": "ask-user", "reason": "complete withdrawn: the summary still lists something open",
                  "ask_user": t["needs"], "source": "summary"})
