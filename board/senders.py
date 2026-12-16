"""Authenticated request authorship. Only migration may consult historical text."""
import re
from typing import Any

_NOTE = re.compile(r"^From (T\d+) \((?:a thread's note, not the user's words|another thread's message:)")


def internal(m: dict[str, Any]) -> str:
    decider = m.get("decider")
    if decider == "engine":
        return "decision-engine"
    if decider in ("orchestrator", "intake") or m.get("from_orch"):
        return "orchestrator"
    if decider in ("rule", "gate") or m.get("auto") or m.get("event"):
        return "board"
    return "orchestrator" if m.get("by_orch") else "board"


def legacy(m: dict[str, Any]) -> str:
    if m.get("relay"):
        return f"supervisor:{m['relay']}"
    thread = m.get("from_thread") or m.get("reviewFix")
    if re.fullmatch(r"T\d+", str(thread)):
        return f"thread:{thread}"
    if any(m.get(k) for k in ("decider", "from_orch", "by_orch", "auto", "event", "review")):
        return internal(m)
    if note := _NOTE.match(str(m.get("text") or "")):
        return "thread:" + note[1]
    if m.get("from_agent"):
        return "agent:unknown"
    return "unknown"
