"""Authenticated request authorship. Only migration may consult historical text."""
import re
from typing import Any

_NOTE = re.compile(r"^From (T\d+) \((?:a thread's note, not the user's words|another thread's message:)")


def reopens_closed(m: dict[str, Any]) -> bool:
    """A message may start a closed thread when its authorship is the owner's or a verified supervisor's, or when the
    board saved `reopens` at acceptance: a fresh send, click, retry or continue that arrived while the thread was done.
    A notice queued before the close, and any internal automatic event, carries none of these."""
    principal = str(m.get("principal") or "")
    return m.get("reopens") is True or principal == "user" or bool(re.fullmatch(r"supervisor:[a-z0-9][a-z0-9-]{0,31}", principal))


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
