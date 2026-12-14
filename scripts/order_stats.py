"""Orders sent to threads and repeats, per day and per review round, from a copy of the board's data.

    python -I scripts/order_stats.py <state.json> <decisions.jsonl> [YYYY-MM-DD] [--replay]

A board message to a work thread is an ORDER when the orchestrator sent it (its main run or its intake run) and a
DECISION when the decision engine did ("engine" and "orchestrator" in the output); the review gate ("gate") and board
rules ("rule") send plain messages. Reviews, other threads' notes and the user's own messages are none of these.
A repeat is an order whose text, with numbers and times left out, equals an earlier order to the same thread within
24 hours. A double is an order that follows another decider's order to the same thread within 10 minutes.
Per review round: the threads it listed, the orders sent to them in the hour after it, and the listed threads that
only the user can move (complete and not accepted).
--replay feeds the day's orders and decisions, in order, through the board's own guard (board/orders.py: the open item
of the other kind holds the thread, a repeat of an open one is merged) and says how many it would have sent, merged and held back.
Read the live files only with a copy taken in share mode; this script reads what it is given.
"""
from __future__ import annotations

import collections
import json
import re
import sys
from datetime import UTC, datetime
from typing import Any

WINDOW_REPEAT = 24 * 3600
WINDOW_DOUBLE = 600
ROUND_WINDOW = 3600


def when(s: Any) -> float:
    try:
        return datetime.strptime(str(s)[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=UTC).timestamp()
    except ValueError:
        return 0.0


def decider(m: dict[str, Any]) -> str:
    """Who made the message, "" when it is no order."""
    if m.get("review") or m.get("thread") == "ORCH" or m.get("state") == "deleted":
        return ""
    kind = m.get("orch_kind")
    if m.get("decider"):                       # recorded since the order ids: the sender as the board named it
        return str(m["decider"]) if m["decider"] in ("engine", "orchestrator", "intake", "gate", "rule") else ""
    if m.get("by_orch"):
        return {"continue": "engine", "approve": "engine", "answer": "engine", "notify": "engine", "review-fix": "gate",
                "review-findings": "gate"}.get(str(kind), "rule")
    if m.get("from_thread"):
        return ""
    if m.get("from_agent"):
        text = str(m.get("text") or "")
        return "" if text.startswith("From ") else "orchestrator"
    return ""


def key(m: dict[str, Any]) -> str:
    text = re.sub(r"(?i)^(?:orchestrator|decision|board)(?: \(from [^)]*\))?:\s*", "", str(m.get("text") or ""))
    text = re.sub(r"\b[0-9a-f]{7,}\b|\d+", "#", text.lower())
    return " ".join(text.split())[:120]


def stats(state: dict[str, Any], decisions: list[dict[str, Any]], day: str) -> dict[str, Any]:
    orders = sorted(((when(m.get("at")), decider(m), m) for m in state.get("messages") or []
                     if str(m.get("at") or "").startswith(day) and decider(m)), key=lambda x: x[0])
    by_thread: dict[str, list[tuple[float, str, str]]] = collections.defaultdict(list)
    repeats = doubles = 0
    for at, who, m in orders:
        prev = by_thread[m["thread"]]
        if any(k == key(m) and at - a <= WINDOW_REPEAT for a, _, k in prev):
            repeats += 1
        if any(w != who and at - a <= WINDOW_DOUBLE for a, w, _ in prev):
            doubles += 1
        prev.append((at, who, key(m)))
    complete = {tid for tid, t in (state.get("threads") or {}).items() if t.get("complete")}
    rounds = []
    for d in decisions:
        if d.get("decision") == "review-round" and str(d.get("at") or "").startswith(day):
            at, listed = when(d["at"]), list(d.get("threads") or [])
            sent = [m for a, _, m in orders if at <= a < at + ROUND_WINDOW and m["thread"] in listed]
            rounds.append({"at": str(d["at"])[11:16], "listed": len(listed), "orders_to_listed": len(sent),
                           "listed_only_user_can_move": len([t for t in listed if t in complete])})
    big = [r for r in rounds if r["listed"] > 30]
    return {"day": day, "orders": len(orders), "by_decider": dict(collections.Counter(w for _, w, _ in orders)),
            "repeats": repeats, "doubles": doubles, "rounds": len(rounds),
            "threads_listed_total": sum(r["listed"] for r in rounds),
            "orders_to_listed_total": sum(r["orders_to_listed"] for r in rounds),
            "large_rounds(>30)": [(r["at"], r["listed"], r["orders_to_listed"]) for r in big]}


def replay(state: dict[str, Any], day: str) -> dict[str, Any]:
    """The day's orders through board.orders.check, each one open from its time until its answer's time."""
    import pathlib
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
    from board import orders
    todo = sorted(((when(m.get("at")), decider(m), m) for m in state.get("messages") or []
                   if str(m.get("at") or "").startswith(day) and decider(m)), key=lambda x: x[0])
    sent: list[dict[str, Any]] = []
    out = collections.Counter()
    for at, who, m in todo:
        view = [dict(x, state="queued" if (not x.get("answeredAt") or when(x["answeredAt"]) > at) else "answered") for x in sent]
        if who:
            verdict, _other = orders.check(view, m["thread"], str(m.get("text") or ""), who, at, when)
        else:
            verdict = "ok"
        out[verdict] += 1
        if verdict == "ok":
            sent.append({"thread": m["thread"], "text": m.get("text"), "at": m.get("at"), "answeredAt": m.get("answeredAt"),
                         "decider": who})
    return {"orders_recorded": len(todo), "sent": out["ok"], "merged": out["merge"], "held_back": out["held"]}


def main(argv: list[str]) -> int:
    flags = [a for a in argv if a.startswith("--")]
    argv = [a for a in argv if not a.startswith("--")]
    if len(argv) < 3:
        print(__doc__)
        return 2
    with open(argv[1], encoding="utf-8") as f:
        state = json.load(f)
    with open(argv[2], encoding="utf-8") as f:
        decisions = [json.loads(line) for line in f if line.strip()]
    day = argv[3] if len(argv) > 3 else datetime.now(UTC).strftime("%Y-%m-%d")
    for k, v in stats(state, decisions, day).items():
        print(f"{k}: {v}")
    if "--replay" in flags:
        for k, v in replay(state, day).items():
            print(f"replay {k}: {v}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
