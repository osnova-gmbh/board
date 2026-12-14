"""Which thread the user is looking at, for the orchestrator's chat in its own window.

The user reads a thread in the board's main window and talks to the orchestrator in a separate, floating one. The
page says which thread is open (POST /api/looking: from the chat or the screens); state["looking"] keeps that
one thread, and the live feed carries it to every open page (payload.page_state). A message the user writes to the
orchestrator names it (msg["looking"], set by POST /api/send), and the run reads one line before the user's words, so
"this", "here" or "it" can be resolved. The words themselves stay exactly what the user typed.
"""
from __future__ import annotations

from typing import Any

VIA = ("chat", "screen")      # where the page saw the user open the thread: its chat, or its card in the screens


def target(state: dict[str, Any], tid: Any) -> dict[str, Any] | None:
    """The thread tid names, when the user can be looking at it: an existing thread other than the orchestrator's."""
    if not isinstance(tid, str) or not tid or tid == "ORCH":
        return None
    t = (state.get("threads") or {}).get(tid)
    return t if isinstance(t, dict) else None


def title_of(t: dict[str, Any]) -> str:
    return " ".join(str(t.get("title") or "").split())


def put(state: dict[str, Any], tid: str, via: str, at: str) -> bool:
    """The user looks at tid now ("" clears it). True when that changed (the thread or how it was opened, so the stored via is never stale)."""
    cur = state.get("looking")
    if not tid:
        state.pop("looking", None)
        return isinstance(cur, dict)
    if isinstance(cur, dict) and cur.get("thread") == tid and cur.get("via") == via:
        return False
    state["looking"] = {"thread": tid, "via": via, "at": at}
    return True


def view(state: dict[str, Any]) -> dict[str, Any] | None:
    """What the page gets: the thread, how it was opened, when, and its title; None when unset or the thread is gone."""
    cur = state.get("looking")
    t = target(state, cur.get("thread")) if isinstance(cur, dict) else None
    if not isinstance(cur, dict) or t is None:
        return None
    return {"thread": cur["thread"], "via": str(cur.get("via") or ""), "at": str(cur.get("at") or ""), "title": title_of(t)}


def attach(state: dict[str, Any], msg: dict[str, Any], tid: Any) -> None:
    """The user's message to the orchestrator, written while tid was open: msg["looking"] names it (with its title as
    it was then). Anything else is left out."""
    t = target(state, tid)
    if t is not None:
        msg["looking"] = {"thread": tid, "title": title_of(t)}


def context_line(msg: dict[str, Any]) -> str:
    """The line the orchestrator's run reads before the user's words; "" when the message names no thread."""
    lk = msg.get("looking")
    if not isinstance(lk, dict) or not isinstance(lk.get("thread"), str) or not lk["thread"]:
        return ""
    title = " ".join(str(lk.get("title") or "").split())
    name = f'{lk["thread"]} "{title}"' if title else lk["thread"]
    return (f"(The user is looking at {name} on the board while writing this; \"this\", \"here\" or \"it\" most likely "
            "mean that thread.)")


def prefixed(msg: dict[str, Any], text: str) -> str:
    """text with the message's context line before it (text unchanged when there is none)."""
    line = context_line(msg)
    return f"{line}\n\n{text}" if line else text
