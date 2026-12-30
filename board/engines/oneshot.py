"""Pieces of the read-only one-shot calls (Engine.ask) that more than one reader needs. Pure: no board imports at module
level, so the decision engine can read them without importing a driver."""
import json
from typing import Any

# the decision engine runs on Claude in -p mode: anything not allowed here is refused. No shell at all: even an exact
# `git status` runs the repository's core.fsmonitor program
ENGINE_READ_TOOLS: list[str] = ["Read", "Grep", "Glob"]
PI_READ_TOOLS = "read,grep,find,ls"     # no shell, no edits: Pi answers the decision like the others, read-only


def thinking(e: str) -> str:
    """An effort as pi --thinking takes it (off, minimal, low, medium, high, xhigh, max: pi 1.6 takes max and clamps
    it to what the model has)."""
    e = str(e or "").strip().lower()
    return {"ultra": "max", "none": "off"}.get(e, e) if e else "low"




def reply(stdout: str) -> tuple[str, dict[str, Any]]:
    """(final text, info) from `pi -p --mode json` output: the last assistant message's text, the run's cost, and a
    model error (stopReason "error") as the error, read as an account notice when it is one."""
    from .limits import classify                  # pure sibling: no board module is needed to read an account notice
    final, cost = "", 0.0
    info: dict[str, Any] = {}
    for line in (stdout or "").splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        m = ev.get("message") if isinstance(ev, dict) and ev.get("type") == "message_end" else None
        if not isinstance(m, dict) or m.get("role") != "assistant":
            continue
        c = ((m.get("usage") or {}).get("cost") or {}).get("total")
        if isinstance(c, (int, float)):
            cost += float(c)
        if m.get("stopReason") == "error":
            final, info["error"] = "", str(m.get("errorMessage") or "pi model error")[:300]
            continue
        text = "".join(p.get("text") or "" for p in m.get("content") or [] if isinstance(p, dict) and p.get("type") == "text")
        if text.strip():
            final = text.strip()
    if cost:
        info["cost_usd"] = round(cost, 8)
    sig = classify("pi", info.get("error")) if info.get("error") else {}
    if sig.get("kind") in ("limit", "quota"):
        info["usage_limit"], info["error"] = sig.get("when") or "unknown time", "usage limit"
    elif sig:
        info["account"] = sig["kind"]
    return final, info
