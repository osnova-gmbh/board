"""One event shape for the lines of a run's log (docs/engines.md, section 5).

The board reads two shapes of lines: Claude's stream-json (`assistant`, `user`, `result`) and the shape of `codex exec
--json` (`item.started`, `item.completed`, `turn.completed`). The runners already write Pi, Antigravity and the Codex
app-server as the second, and a cloud session as the first, so these two are all there are. read() turns one line of
either into the same few events, so a reader of a run's activity does not branch on the engine.

Only what the board's readers share is here: tool calls starting and ending, the shell commands among them, and the end
of a turn. What each reader does with the rest (the text, the cost, the session id) stays with it until it moves too.
Pure: no board imports."""
from dataclasses import dataclass, field
from typing import Any

from .. import textrules

CLAUDE, CODEX = "claude", "codex"                           # the two shapes (shape() names them)
SHELL_TOOLS = ("Bash", "PowerShell")                       # Claude's tools that run a command
CODEX_TOOLS = ("command_execution", "mcp_tool_call", "web_search", "file_change")   # Codex items that are tool calls


@dataclass(frozen=True)
class Event:
    kind: str            # "tool_start" | "tool_end" | "turn_end" | "turn_usage" | "init" | "say" | "work" | "think"
    id: str = ""         # the tool call's id ("" for the others)
    is_command: bool = False  # tool_start only: a shell command (Claude Bash/PowerShell, Codex command_execution)
    command: str = ""    # tool_start only, shell only: the command line ("" when the line gave none)
    text: str = ""       # say: what the agent wrote; work: the live line that says what it does ("" for none); think: ""
    data: dict[str, Any] = field(default_factory=dict)   # turn_end (Claude's result), turn_usage (Codex's turn), init: see below


def read(ev: Any) -> list[Event]:
    """The events one log line says; [] for a line that says none of them."""
    if not isinstance(ev, dict):
        return []
    ty = ev.get("type")
    out: list[Event] = []
    if ty == "assistant":
        main = not ev.get("parent_tool_use_id")          # a sub-agent's steps are not the agent's own replies
        for c in (ev.get("message") or {}).get("content") or []:
            if not isinstance(c, dict):
                continue
            if c.get("type") == "text" and c.get("text"):
                out.append(Event("say", text=c["text"], data={"main": main, "final": False}))
            elif c.get("type") == "thinking":
                out.append(Event("think", data={"main": main}))
            elif c.get("type") == "tool_use":
                cmd = (c.get("input") or {}).get("command") if c.get("name") in SHELL_TOOLS else None
                out.append(Event("tool_start", str(c.get("id") or ""), is_command=isinstance(cmd, str), command=cmd if isinstance(cmd, str) else ""))
                out.append(Event("work", text="· " + textrules.describe_tool(c), data={"main": main}))
    elif ty == "user":
        c = (ev.get("message") or {}).get("content")
        for x in c if isinstance(c, list) else []:
            if isinstance(x, dict) and x.get("type") == "tool_result":
                out.append(Event("tool_end", str(x.get("tool_use_id") or "")))
    elif ty in ("item.started", "item.completed") and isinstance(ev.get("item"), dict):
        it = ev["item"]
        iid = str(it.get("id") or it.get("command") or "")
        is_command = it.get("type") == "command_execution"
        if ty == "item.completed":
            if it.get("type") in CODEX_TOOLS and iid:
                out.append(Event("tool_end", iid))
            if it.get("type") == "agent_message" and it.get("text"):
                out.append(Event("say", text=str(it["text"]).strip(),
                                 data={"main": True, "final": it.get("phase") != "commentary"}))
            elif it.get("type") == "file_change":
                out.append(Event("work", text="· changing files", data={"main": True}))
        elif it.get("type") in CODEX_TOOLS and (iid or is_command):
            # a command with neither id nor text still started (the check's sign of life is looked for from then on)
            cmd = it.get("command") if is_command and isinstance(it.get("command"), str) else ""
            out.append(Event("tool_start", iid, is_command=is_command, command=cmd))
            if is_command:
                out.append(Event("work", text="· running: " + " ".join(str(it.get("command", "")).split())[:120], data={"main": True}))
            elif it.get("type") in ("mcp_tool_call", "web_search"):
                out.append(Event("work", data={"main": True}))        # no line of its own, but the agent is working
    elif ty == "result":
        # a Claude turn ends with its result line: the reply, the cost, the conversation's id, what it used
        out.append(Event("turn_end", data={
            "final": ev.get("result") or "", "cost": ev.get("total_cost_usd"), "session": str(ev.get("session_id") or ""),
            "is_error": bool(ev.get("is_error")), "subtype": ev.get("subtype"),
            "errors": ev.get("errors") if isinstance(ev.get("errors"), list) else [],
            "usage": ev.get("usage") if isinstance(ev.get("usage"), dict) else None,
            "model_usage": ev.get("modelUsage") if isinstance(ev.get("modelUsage"), dict) else None,
            "since": ev.get("model_usage_since_last_result") if isinstance(ev.get("model_usage_since_last_result"), dict) else None,
            "turns": ev.get("num_turns") if isinstance(ev.get("num_turns"), int) else None,
            "denials": ev.get("permission_denials"),
            # cloud_runner.py: the reply is cut and its rest could not be read ({"why", "shown", "missing"})
            "incomplete": ev.get("board_incomplete") if isinstance(ev.get("board_incomplete"), dict) else None}))
    elif ty == "turn.completed" and (isinstance(ev.get("usage"), dict) or isinstance(ev.get("total_cost_usd"), (int, float))):
        # a Codex-shaped turn reports its own tokens (Pi's runner also gives its cost, with or without the tokens)
        out.append(Event("turn_usage", data={"usage": ev["usage"] if isinstance(ev.get("usage"), dict) else None,
                                             "cost": ev.get("total_cost_usd")}))
    elif ty == "system" and ev.get("subtype") == "init":
        out.append(Event("init", data={"model": ev.get("model"), "cwd": ev.get("cwd"), "session": str(ev.get("session_id") or "")}))
    return out


def shape(ev: Any) -> str:
    """Which shape a line is in: "claude" (a Claude Code stream line), "codex" (the shape of `codex exec --json`, which the
    runners also write Pi, Antigravity and the Codex app-server in), or "" for a line of the board's own (board.*) or none."""
    ty = ev.get("type") if isinstance(ev, dict) else None
    if ty in ("assistant", "result") or (ty == "system" and ev.get("subtype") == "init"):
        return CLAUDE
    if ty in ("thread.started", "turn.started", "item.started", "item.completed"):
        return CODEX
    return ""
