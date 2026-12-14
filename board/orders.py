"""Orders, decisions, and one decider at a time for a thread.

Two kinds of thing reach a work thread from the board's own deciders, and they are named apart everywhere (code, logs,
page, prompts):
  ORDER     a message of the orchestrator (its main run or its intake run), sent with /api/send
  DECISION  an output of the decision engine (continue, review, ...), logged in decisions.jsonl and, for a continue, sent
Both get a short id (8 base32 characters, `ref` on the message, `id` on the logged decision). The agent reads it in a line
under the message ("order 7f3a9kq2", "decision 7f3a9kq2") and starts its reply with it, so the board can tell which
message an answer belongs to, and drops a re-delivery of a message the agent already answered. Every other message (the
user's, a review's findings, the board's own resumes) is a plain "message" with an id.

Each side looks at the other's open items before it sends anything (13 Dec: 64 times in one day one decider's message
followed another's within ten minutes, and one message reached a thread up to four times): the engine's prompt and the
orchestrator's note list the thread's open orders and decisions, and the board refuses what would be a second one on a
thread whose open item belongs to the other, or a repeat of the sender's own. The open item is the lease: waiting, running
or steered, and not older than LEASE_SECS. The user's own messages, a review's findings and the board's mechanical resumes
are never held back.
"""
from __future__ import annotations

import re
import secrets
from typing import Any

ALPHABET = "abcdefghijklmnopqrstuvwxyz234567"        # base32, lower case: no digits that look like letters, no 0/1/8/9
ID_LEN = 8
OPEN = ("queued", "running", "steering", "pending")   # a message that was not answered yet
LEASE_SECS = 30 * 60                                  # an open item older than this holds nobody
ORDERERS = ("orchestrator", "intake")                 # the senders of ORDERS
ENGINE = "engine"                                     # the sender of DECISIONS
LEASED = (*ORDERERS, ENGINE)                          # the deciders that take turns on a thread
ENGINE_KINDS = ("continue", "approve", "answer", "notify")
GATE_KINDS = ("review", "review-fix", "review-findings")

REF_WORDS = "order|decision|message"
QUOTE = re.compile(rf"(?i)\b(?:{REF_WORDS}) ([a-z2-7]{{{ID_LEN}}})\b")
FOOTER = re.compile(rf"\n*\((?:{REF_WORDS}) [a-z2-7]{{{ID_LEN}}}[^)\n]*\)\s*$")
PREFIX = re.compile(r"(?i)^\s*(?:orchestrator|decision|board)(?: \(from [^)]*\))?:\s*")
VARYING = re.compile(r"\b[0-9a-f]{7,}\b|\d+")


def new_id() -> str:
    return "".join(secrets.choice(ALPHABET) for _ in range(ID_LEN))


def kind_of(decider: Any) -> str:
    """What the sender's message is called: an order (orchestrator), a decision (engine), else a plain message."""
    d = str(decider or "")
    return "order" if d in ORDERERS else "decision" if d == ENGINE else "message"


def ensure(m: dict[str, Any]) -> str:
    """The message's id; made now when it has none yet (a message from before ids)."""
    if not m.get("ref"):
        m["ref"] = new_id()
    return str(m["ref"])


def footer(m: dict[str, Any]) -> str:
    """The line the agent reads under a message: its kind and id, and what to do with it."""
    word, ref = kind_of(m.get("decider")), ensure(m)
    return f"\n\n({word} {ref}: begin your reply with \"{word.capitalize()} {ref}:\")"


def ref_line(msgs: list[dict[str, Any]]) -> str:
    """For the orchestrator's own row: the ids of the messages its run reads (the lead and the ones merged into it), as
    information. It is not asked to quote them: its replies are read as the answer to the whole run."""
    refs = [ensure(m) for m in msgs]
    return f"\n\n({'message' if len(refs) == 1 else 'messages'} {', '.join(refs)})"


def quoted(text: Any, ref: Any) -> bool:
    """The agent's text names this id, as an order, a decision or a message."""
    return bool(ref) and any(x.lower() == str(ref).lower() for x in QUOTE.findall(str(text or "")))


def norm(text: Any) -> str:
    """A message's words for comparing: no id line, no sender prefix, no numbers or times, lower case, one space."""
    s = FOOTER.sub("", str(text or ""))
    s = PREFIX.sub("", s)
    return " ".join(VARYING.sub("#", s.lower()).split())[:200]


def decider_of(flags: dict[str, Any]) -> str:
    """Who made a message the board sends: "engine", "orchestrator", "intake", "gate" or "rule"; "" for the user's own,
    a review thread's start and another thread's note (never held back)."""
    given = str(flags.get("decider") or "")
    if given:
        return given
    kind = str(flags.get("orch_kind") or "")
    if flags.get("review") or kind in GATE_KINDS:
        return "gate"
    if flags.get("by_orch"):
        return ENGINE if kind in ENGINE_KINDS else "rule"
    return "rule" if flags.get("auto") else ""


def open_items(messages: list[dict[str, Any]], tid: str) -> list[dict[str, Any]]:
    """The thread's board-made messages that wait or run: no answer yet, and no review (a review runs on its own)."""
    return [m for m in messages if m.get("thread") == tid and m.get("state") in OPEN and m.get("decider") and not m.get("review")]


def check(messages: list[dict[str, Any]], tid: str, text: str, who: str, now_s: float, ts: Any) -> tuple[str, dict[str, Any] | None]:
    """What to do with a new message from decider `who` to a work thread: ("ok", None) send it; ("merge", m) it repeats
    the open item m of the same sender; ("held", m) the open item m of the other kind (an open order holds the engine, an
    open decision or order of the other sender holds an orderer) holds the thread. Not for a message of the review gate
    or a board rule: findings and resumes are always delivered. Call with the lock held."""
    if not who:
        return "ok", None
    live = open_items(messages, tid)
    mine = norm(text)
    for m in live:
        if m["decider"] == who and norm(m.get("text")) == mine:
            return "merge", m
    if who in LEASED:
        for m in live:
            if m["decider"] in LEASED and m["decider"] != who and now_s - ts(m.get("at")) < LEASE_SECS:
                return "held", m
    return "ok", None


def describe(m: dict[str, Any], short: Any) -> str:
    """One open item, named by its kind and id: for the engine's prompt and the orchestrator's note."""
    kind = kind_of(m.get("decider"))
    by = {"orchestrator": "the orchestrator's main run", "intake": "the orchestrator's intake run",
          ENGINE: "the decision engine"}.get(str(m.get("decider")), str(m.get("decider")))
    return f"{kind} {m.get('ref') or '?'} ({by}, {m.get('state')} since {m.get('at')}): {short(m.get('text'), 200)}"


def held_entry(tid: str, who: str, verdict: str, other: dict[str, Any], text: str, short: Any) -> dict[str, Any]:
    """The decision-log entry of a message the board did not send: "order-held", "order-merged", "decision-held" or
    "decision-merged" (named by what was not sent), with the open item that stopped it."""
    return {"thread": tid, "decision": f"{kind_of(who)}-{'merged' if verdict == 'merge' else 'held'}", "source": "rule",
            "by": who, "open": f"{kind_of(other.get('decider'))} {other.get('ref')}", "open_ref": other.get("ref"),
            "open_decider": other.get("decider"), "message": short(text, 200)}


def refusal(tid: str, verdict: str, other: dict[str, Any]) -> str:
    """What /api/send tells the orchestrator when its order was not sent."""
    kind = kind_of(other.get("decider"))
    if verdict == "merge":
        return (f"{kind} {other.get('ref')} says the same and is still open ({other.get('state')}): it is not sent twice.")
    return (f"{tid} has an open {kind} {other.get('ref')} from {other.get('decider')} ({other.get('state')} since "
            f"{other.get('at')}): it is answered first, then decide again.")


def answered_in(messages: list[dict[str, Any]], m: dict[str, Any]) -> bool:
    """The thread's agent already answered message m: a later answer of the thread quotes its id."""
    ref = m.get("ref")
    if not ref:
        return False
    return any(o is not m and o.get("thread") == m.get("thread") and o.get("state") == "answered"
               and str(o.get("answeredAt") or "") >= str(m.get("at") or "") and quoted(o.get("answer"), ref)
               for o in messages)
