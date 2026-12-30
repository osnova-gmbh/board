"""The orchestrator closes threads as discarded, only on the user's own words.

Only the user closes a thread: "accept as done" on its row. One exception, for the orchestrator alone: when the user's
own message tells it to drop or close threads (12 Dec: "stop and drop T237-T241 and T245"; they were stopped and
cleaned up, but the orchestrator had no way to move them to done), it calls POST /api/threads/discard with the user's
words quoted. The board checks the words itself, as for every "the user's own words" ground:
- the quote stands word for word (spaces and case aside) in one of the user's own messages (never an agent's message,
  a thread's note or anything the board made), to the orchestrator or to that thread;
- it asks to drop, close or discard, and does not rule that out ("don't close T05");
- it is an order: a question ("Did you close T237?") or a description ("T237 is close to done", "I closed T237")
  orders nothing; a polite request ("Could you close T237?") does;
- all of this is judged on the user's whole sentence the quote stands in, never on the quoted cut alone ("drop T237"
  quoted from "Don't drop T237 yet" is refused), and a part anywhere in their message that keeps a thread wins;
- the sentence ties the drop to each thread: it names the thread (T05, or a range T237-T241 that holds it) in the same
  instruction as a drop word that is not negated, and no "except" / "but keep" / "not" part leaves it out ("Drop T237,
  but keep T238" closes T237 only). Only in a thread's own chat may the quote name no thread ("close this one").
A discarded thread goes to done without being accepted: "discarded", never "complete". Its queued messages are
dropped, its go-aheads end, and its history logs the close with the quote. A running thread is refused: hold or stop
it first. A thread agent can never call this; the user closes threads on their rows as before.
"""
from __future__ import annotations

import re
from typing import Any

from . import grants, startwhen, store, textrules

MIN_QUOTE = 12
# an order to drop: the verb itself ("drop T5", "close it", "move T5 to done"), or "can / should ... be dropped". Past
# forms and descriptions are no order ("I closed T5", "T5 is closed", "T5 is close to done", "the drop in T5")
DROP = re.compile(r"(?i)\b(?:drop|discard|close(?!\s+(?:to|by|enough|call)\b)|abandon|cancel|bin|scrap|kill|"
                  r"(?:throw|chuck)\s+(?:\S+\s+){0,3}?away|get\s+rid\s+of|"
                  r"(?:move|mark|put|set)\s+(?:\S+\s+){0,8}?(?:to|as)\s+done|"
                  r"(?:can|could|should|may|must|might|will|shall)\s+(?:\S+\s+){0,3}?be\s+"
                  r"(?:dropped|discarded|closed|abandoned|cancell?ed|binned|scrapped|killed|moved\s+to\s+done))\b")
# right before the verb, a word that makes it a description or a noun: "is close", "the drop", "it's closed"
DESCRIBES = re.compile(r"(?i)(?:\b(?:is|are|was|were|be|been|being|am|looks?|seems?|got|getting|gets|the|a|an|this|that|"
                       r"so|very|too|quite|pretty|how|already|almost|nearly|fairly|really)|'s|'re)\s+$")
# a question is no order, unless it is a polite request ("could you close T5?")
REQUEST = re.compile(r"(?i)^\W*(?:(?:can|could|would|will)\s+you\b|please\b)")
NOT_BEFORE = re.compile(r"(?i)\b(?:don'?t|do\s+not|never|not|no\s+need\s+to|stop\s+dropping|wait\s+before|"
                        r"before\s+you)\b[^.!?;]*$")
DROP_WORD = r"(?:drop|discard|close|abandon|cancel|bin|scrap|throw|get\s+rid|kill|move|mark|put|set)"
# where one instruction ends and the next begins inside a sentence: a contrast or a negation starts a new part, and so
# does "and" / "," / "then" right before another drop word ("keep T238 and drop T239": two parts)
PART = re.compile(r"(?i)(?=\b(?:but|except|keep|leave|however|apart\s+from|other\s+than|not|never|don'?t|do\s+not|"
                  r"no\s+need)\b)|(?:\band\b|,|\bthen\b)\s*(?=" + DROP_WORD + r"\b)")
CONTRAST = re.compile(r"(?i)\s*(?:but|except|keep|leave|however|apart\s+from|other\s+than|not|never|don'?t|do\s+not|"
                      r"no\s+need)\b")
TNUM = re.compile(r"(?<![A-Za-z0-9])T\d{1,4}(?![0-9])", re.I)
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
    """The quoted words ask to drop or close, and no negation stands before that word in its part of the sentence
    ("don't close T239, drop T240" still asks to drop: T240)."""
    for s in parts(quote):
        for m in DROP.finditer(s):
            before = s[:m.start()]
            if not NOT_BEFORE.search(before) and not DESCRIBES.search(before):
                return True
    return False


def parts(text: str) -> list[str]:
    """The text cut into single instructions: sentences, then contrasts and negations, then "and"/","/"then" before
    a new drop word. A question is left out ("Did you close T237?" orders nothing), unless it is a polite request
    ("Could you close T237?")."""
    out: list[str] = []
    for sentence in re.findall(r"[^.!?;\n]+[.!?;]*", text or ""):
        if sentence.rstrip().endswith("?") and not REQUEST.match(sentence):
            continue
        out += [p for p in PART.split(sentence.rstrip(".!?; ")) if p and p.strip()]
    return out


def tied(text: str, tid: str) -> bool:
    """The text tells to drop thread tid itself: some part of it names tid (or a range that holds it) and asks to
    drop it, without a negation. "Drop T237, but keep T238" ties T237 only; so does "don't close T238, drop T237"."""
    return not kept(text, tid) and any(asks_to_drop(p) for p in parts(text) if names(p, tid))


def kept(text: str, tid: str) -> bool:
    """Some part of the text leaves thread tid out or rules its drop out ("drop T237-T241 except T239", "... but keep
    T239", "don't drop T239"): that wins over a range or another sentence that holds it."""
    return any(CONTRAST.match(p) and not asks_to_drop(p) for p in parts(text) if names(p, tid))


def sentences_of(text: str, quote: str) -> str:
    """The user's whole sentences the quote stands in (spaces and case aside): the words are judged there, never cut
    out of them ("drop T237" quoted from "Don't drop T237 yet" is the user's no). '' when the quote isn't there."""
    flat, want = _flat(text), _flat(quote).strip("\"'“”‘’<> ")
    at = flat.find(want)
    if not want or at < 0:
        return ""
    ends = [m.end() for m in re.finditer(r"[.!?;]+(?=\s|$)", flat)]
    start = max((e for e in ends if e <= at), default=0)
    end = min((e for e in ends if e >= at + len(want)), default=len(flat))
    return flat[start:end].strip()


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
    # judged on the user's whole sentences, never on the quoted cut: every thread must be named there in the same
    # instruction as a drop word that is not negated, and nothing in the whole message may keep it or rule its drop
    # out. Only in a thread's own chat may the sentence name no thread at all ("close this one").
    text = str(said.get("text") or "")
    full = sentences_of(text, quote)
    if not asks_to_drop(full):
        return "in the user's whole sentence the words don't ask to drop anything (read it in full: " \
               f"\"{textrules.short(full, 160)}\")", None
    own = said.get("thread") if said.get("thread") != "ORCH" and not TNUM.search(full) else None
    missing = [k for k in tids if (k != own and not tied(full, k)) or kept(text, k)]
    if missing:
        return (f"the quoted words don't tell to drop {', '.join(missing)} itself: quote the user's sentence that names "
                "each thread together with its drop (only those threads are closed)"), None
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
            from . import cycle
            cycle.close(k, t, "discard", False, rejected=True)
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
    from . import local_worktree, scratch
    for k in todo:
        local_worktree.cleanup(k)
        scratch.cleanup(k)
        store.log_decision({"thread": k, "decision": "discarded-on-user-words", "source": "orchestrator",
                            "quote": textrules.short(quote, 300), "user_message": said.get("id"),
                            "reason": why or "the user's own message told the orchestrator to drop it"})
    store.save_and_push()
    return 200, {"ok": True, "discarded": todo, "already_done": already}
