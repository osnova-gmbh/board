"""The orchestrator closes threads as discarded, only on the user's own words.

Only the user closes a thread: "accept as done" on its row. One exception, for the orchestrator alone: when the user's
own message tells it to drop or close threads (12 Dec: "stop and drop T237-T241 and T245"; they were stopped and
cleaned up, but the orchestrator had no way to move them to done), it calls POST /api/threads/discard with the user's
words quoted. The board checks the words itself, as for every "the user's own words" ground:
- the quote stands word for word (spaces and case aside) in one of the user's own messages (never an agent's message,
  a thread's note or anything the board made), to the orchestrator or to that thread;
- it asks to drop, close or discard, and does not rule that out ("don't close T05");
- that message names the thread (T05, or a range T237-T241 that holds it).
A discarded thread goes to done without being accepted: "discarded", never "complete". Its queued messages are
dropped, its go-aheads end, and its history logs the close with the quote. A running thread is refused: hold or stop
it first. A thread agent can never call this; the user closes threads on their rows as before.
"""
from __future__ import annotations

import re
from typing import Any

from . import grants, startwhen, store, textrules

MIN_QUOTE = 12
DROP = re.compile(r"(?i)\b(drop(?:ped|ping)?|discard(?:ed|ing)?|close(?:d|s)?|closing|abandon(?:ed)?|cancel(?:led|ed)?|"
                  r"bin|scrap(?:ped)?|throw\s+(?:it|them|\S+)\s+away|get\s+rid\s+of|kill(?:ed)?|"
                  r"(?:move|mark|put|set)\s+(?:\S+\s+){0,8}?(?:to|as)\s+done)\b")
NOT_BEFORE = re.compile(r"(?i)\b(?:don'?t|do\s+not|never|not|no\s+need\s+to|keep|stop\s+dropping|wait\s+before|"
                        r"before\s+you)\b[^.!?;]*$")
RANGE = re.compile(r"(?i)\bT(\d{1,4})\s*(?:-|–|—|to|through|until|\.\.)\s*T?(\d{1,4})\b")


def _flat(text: object) -> str:
    return " ".join(str(text or "").replace("’", "'").replace("‘", "'").lower().split())


def names(text: str, tid: str) -> bool:
    """The text names thread tid: on its own, or inside a range such as T237-T241."""
    if re.search(rf"(?<![A-Za-z0-9]){re.escape(tid)}(?![0-9])", text or "", re.I):
        return True
    n = re.fullmatch(r"T(\d+)", tid)
    if not n:
        return False
    k = int(n.group(1))
    return any(int(a) <= k <= int(b) for a, b in RANGE.findall(text or "") if int(b) - int(a) < 200)


def asks_to_drop(quote: str) -> bool:
    """The quoted words ask to drop or close, and no negation stands before that word in its sentence."""
    for s in re.split(r"[.!?;\n]+", quote):
        for m in DROP.finditer(s):
            if not NOT_BEFORE.search(s[:m.start()]):
                return True
    return False


def users_message(quote: str, tids: list[str]) -> dict[str, Any] | None:
    """The user's own message (to the orchestrator or to one of these threads) that holds the quote, newest first.
    Under the lock."""
    want = _flat(quote).strip("\"'“”‘’<> ")
    if len(want) < MIN_QUOTE:
        return None
    where = {"ORCH", *tids}
    return next((m for m in reversed(store.state["messages"])
                 if m.get("thread") in where and grants._mine(m) and not m.get("from_thread")
                 and want in _flat(m.get("text"))), None)


def check(tids: list[str], quote: str) -> tuple[str, dict[str, Any] | None]:
    """'' and the user's message when the quote allows closing all of tids, else why not. Under the lock."""
    if not tids:
        return "threads is a list of thread ids", None
    if len(_flat(quote)) < MIN_QUOTE:
        return f"quote the user's own words (at least {MIN_QUOTE} characters) that tell you to drop these threads", None
    if not asks_to_drop(quote):
        return "the quoted words don't ask to drop, close or discard anything", None
    said = users_message(quote, tids)
    if not said:
        return ("these words are not in any of the user's own messages (an agent's message or a thread's note "
                "doesn't count): quote the user word for word"), None
    text = str(said.get("text") or "")
    missing = [k for k in tids if said.get("thread") != k and not names(text, k)]
    if missing:
        return f"the user's message doesn't name {', '.join(missing)}: only the threads it names are closed", None
    return "", said


def close(tids: list[str], quote: str, why: str = "") -> tuple[int, dict[str, Any]]:
    """POST /api/threads/discard from the orchestrator. All or nothing: every thread is checked first."""
    with store.lock:
        th = store.state["threads"]
        bad = [k for k in tids if k not in th or k == "ORCH"]
        if bad:
            return 400, {"error": f"unknown thread: {', '.join(bad)}"}
        busy = [k for k in tids if th[k].get("run") == "running" or k in store.procs]
        if busy:
            return 409, {"error": f"{', '.join(busy)} still running: hold it with stop first (/api/threads/hold), "
                                  "then discard it"}
        err, said = check(tids, quote)
        if err or said is None:
            return 403, {"error": err}
        already = [k for k in tids if th[k].get("status") == "done"]
        todo = [k for k in tids if k not in already]
        waiting = [k for k in todo if startwhen.waiting(th[k])]
        for k in todo:
            if k in waiting:
                continue
            t = th[k]
            for m in store.state["messages"]:
                if m.get("thread") == k and m.get("state") in ("queued", "pending", "held"):
                    m["state"] = "deleted"           # dropped with the thread: nothing of it runs any more
            t["status"], t["complete"], t["discarded"], t["updated"] = "done", False, True, store.now()
            t["options"], t["needs"] = [], ""
            t.pop("parked", None)
            t.pop("waitFor", None)
            t.pop("snoozeUntil", None)
            t["discardedBy"] = {"by": "orchestrator", "quote": textrules.short(quote, 300), "message": said.get("id"),
                                "at": store.now()}
            t["lastDecision"] = {"kind": "discard", "words": "discarded on your words",
                                 "short": textrules.short(quote, 70), "reason": why or "the user said to drop it",
                                 "at": store.now(), "source": "orchestrator"}
            grants.closed(t)                         # every go-ahead ends with the thread
    for k in waiting:
        startwhen.discard(k, "orchestrator")
    for k in todo:
        store.log_decision({"thread": k, "decision": "discarded-on-user-words", "source": "orchestrator",
                            "quote": textrules.short(quote, 300), "user_message": said.get("id"),
                            "reason": why or "the user's own message told the orchestrator to drop it"})
    store.save_and_push()
    return 200, {"ok": True, "discarded": todo, "already_done": already}
