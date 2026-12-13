"""One event shape for the lines of a run's log (docs/engines.md, section 5).

The board reads two shapes of lines: Claude's stream-json (`assistant`, `user`, `result`) and the shape of `codex exec
--json` (`item.started`, `item.completed`, `turn.completed`). The runners already write Pi, Antigravity and the Codex
app-server as the second, and a cloud session as the first, so these two are all there are. read() turns one line of
either into the same few events, so a reader of a run's activity does not branch on the engine.

Only what the board's readers share is here: tool calls starting and ending, the shell commands among them, and the end
of a turn. What each reader does with the rest (the text, the cost, the session id) stays with it until it moves too.
Pure: no board imports."""
from dataclasses import dataclass
from typing import Any

SHELL_TOOLS = ("Bash", "PowerShell")                       # Claude's tools that run a command
CODEX_TOOLS = ("command_execution", "mcp_tool_call", "web_search", "file_change")   # Codex items that are tool calls


@dataclass(frozen=True)
class Event:
    kind: str            # "tool_start" | "tool_end" | "turn_end"
    id: str = ""         # the tool call's id ("" for turn_end)
    is_command: bool = False  # tool_start only: a shell command (Claude Bash/PowerShell, Codex command_execution)
    command: str = ""    # tool_start only, shell only: the command line ("" when the line gave none)


def read(ev: Any) -> list[Event]:
    """The events one log line says; [] for a line that says none of them."""
    if not isinstance(ev, dict):
        return []
    ty = ev.get("type")
    out: list[Event] = []
    if ty == "assistant":
        for c in (ev.get("message") or {}).get("content") or []:
            if isinstance(c, dict) and c.get("type") == "tool_use" and c.get("id"):
                cmd = (c.get("input") or {}).get("command") if c.get("name") in SHELL_TOOLS else None
                out.append(Event("tool_start", str(c["id"]), is_command=isinstance(cmd, str), command=cmd if isinstance(cmd, str) else ""))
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
        elif it.get("type") in CODEX_TOOLS and (iid or is_command):
            # a command with neither id nor text still started (the check's sign of life is looked for from then on)
            cmd = it.get("command") if is_command and isinstance(it.get("command"), str) else ""
            out.append(Event("tool_start", iid, is_command=is_command, command=cmd))
    elif ty == "result":
        out.append(Event("turn_end"))
    return out
