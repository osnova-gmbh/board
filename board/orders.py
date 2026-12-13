"""Order ids, and one decider at a time for a thread.

Every message sent to a thread gets a short id (8 base32 characters, "order 7f3a9kq2"). The agent reads it in a line
under the message and quotes it in its reply, so the board can tell which message an answer belongs to, and drops a
re-delivery of a message the agent already answered.

Three deciders send orders to a work thread on their own: the decision engine, the orchestrator's main run and its
intake run. Their orders used to meet in the same thread (13 Dec: 64 times in a day one decider's order followed
another's within ten minutes, and one order reached a thread up to four times). Now a thread has one decider at a
time: the one whose order is still open (waiting, running or steered, and not older than LEASE_SECS). Another decider's
order to that thread is not sent; the same decider's repeat of an open order is merged into it. The user's own
messages, a review's findings and the board's mechanical resumes are never held back.
"""
from __future__ import annotations

import re
import secrets
from typing import Any

ALPHABET = "abcdefghijklmnopqrstuvwxyz234567"        # base32, lower case: no digits that look like letters, no 0/1/8/9
ID_LEN = 8
OPEN = ("queued", "running", "steering", "pending")   # a message that was not answered yet
LEASE_SECS = 30 * 60                                  # an order open longer than this holds nobody
LEASED = ("engine", "orchestrator", "intake")          # the deciders that take turns on a thread
ENGINE_KINDS = ("continue", "approve", "answer", "notify")
GATE_KINDS = ("review", "review-fix", "review-findings")

ORDER_ID = re.compile(rf"(?i)\border ([a-z2-7]{{{ID_LEN}}})\b")
FOOTER = re.compile(rf"\n*\(order [a-z2-7]{{{ID_LEN}}}[^)\n]*\)\s*$")
PREFIX = re.compile(r"(?i)^\s*orchestrator(?: \(from \w+\))?:\s*")
VARYING = re.compile(r"\b[0-9a-f]{7,}\b|\d+")


def new_id() -> str:
    return "".join(secrets.choice(ALPHABET) for _ in range(ID_LEN))


def ensure(m: dict[str, Any]) -> str:
    """The message's order id; made now when it has none yet (a message from before ids)."""
    if not m.get("order"):
        m["order"] = new_id()
    return str(m["order"])


def footer(m: dict[str, Any]) -> str:
    """The line the agent reads under a message: its id, and what to do with it."""
    oid = ensure(m)
    return f"\n\n(order {oid}: begin your reply with \"Order {oid}:\")"


def quoted(text: Any, oid: str) -> bool:
    """The agent's text names this order id."""
    return any(x.lower() == str(oid).lower() for x in ORDER_ID.findall(str(text or "")))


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
        return "engine" if kind in ENGINE_KINDS else "rule"
    return "rule" if flags.get("auto") else ""


def open_orders(messages: list[dict[str, Any]], tid: str) -> list[dict[str, Any]]:
    """The thread's board-made messages that wait or run: no answer yet, and no review (a review runs on its own)."""
    return [m for m in messages if m.get("thread") == tid and m.get("state") in OPEN and m.get("decider") and not m.get("review")]


def check(messages: list[dict[str, Any]], tid: str, text: str, who: str, now_s: float, ts: Any) -> tuple[str, dict[str, Any] | None]:
    """What to do with a new order from decider `who` to a work thread: ("ok", None) send it; ("merge", m) it repeats
    the open order m of the same decider; ("held", m) the open order m of another of the three leased deciders holds
    the thread (not for an order from the review gate or a board rule: findings and resumes are always delivered).
    Call with the lock held."""
    if not who:
        return "ok", None
    live = open_orders(messages, tid)
    mine = norm(text)
    for m in live:
        if m["decider"] == who and norm(m.get("text")) == mine:
            return "merge", m
    if who in LEASED:
        for m in live:
            if m["decider"] in LEASED and m["decider"] != who and now_s - ts(m.get("at")) < LEASE_SECS:
                return "held", m
    return "ok", None


def answered_in(messages: list[dict[str, Any]], m: dict[str, Any]) -> bool:
    """The thread's agent already answered message m: a later answer of the thread quotes its order id."""
    oid = m.get("order")
    if not oid:
        return False
    return any(o is not m and o.get("thread") == m.get("thread") and o.get("state") == "answered"
               and str(o.get("answeredAt") or "") >= str(m.get("at") or "") and quoted(o.get("answer"), oid)
               for o in messages)
