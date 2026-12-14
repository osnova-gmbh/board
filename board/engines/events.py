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
from collections.abc import Callable

from .. import textrules

CLAUDE, CODEX = "claude", "codex"                           # the two shapes (shape() names them)
SHELL_TOOLS = ("Bash", "PowerShell")                       # Claude's tools that run a command
CODEX_TOOLS = ("command_execution", "mcp_tool_call", "web_search", "file_change")   # Codex items that are tool calls


@dataclass(frozen=True)
class Event:
    kind: str            # activity/session events below; usage=True also emits normalized accounting facts
                         # "tool_start" | "tool_end" | "turn_end" | "turn_usage" | "init" | "say" | "work" | "think" | "session" | "replay"
    id: str = ""         # the tool call's id ("" for the others)
    is_command: bool = False  # tool_start only: a shell command (Claude Bash/PowerShell, Codex command_execution)
    command: str = ""    # tool_start only, shell only: the command line ("" when the line gave none)
    text: str = ""       # say: what the agent wrote; work: the live line that says what it does ("" for none); think: ""
    data: dict[str, Any] = field(default_factory=dict)   # turn_end (Claude's result), turn_usage (Codex's turn), init: see below


Price = Callable[[str, dict[str, Any]], float | None]


def read(ev: Any, *, usage: bool = False, fresh: bool = False, price: Price | None = None) -> list[Event]:
    """Normalize activity, or (usage=True) token accounting. price supplies list prices without a ledger dependency."""
    if not isinstance(ev, dict):
        return []
    if usage:
        return _read_usage(ev, fresh=fresh, price=price)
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
                out.append(Event("say", text=str(it["text"]).strip(), data={"main": True, "final": True}))    # Codex: the last one is the answer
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
            "denials": ev.get("permission_denials")}))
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


def carries_usage_line(line: str) -> bool:
    """The usage-bearing lines selected by the existing ledger backfill."""
    return '"modelUsage"' in line or "turn.completed" in line or '"board.usage"' in line or "board_usage" in line


def _read_usage(ev: dict[str, Any], *, fresh: bool, price: Price | None) -> list[Event]:
    out: list[Event] = []

    def cost(model: str, row: dict[str, Any]) -> float | None:
        if price is not None:
            return price(model, row)
        return float(row["costUSD"]) if isinstance(row.get("costUSD"), (int, float)) else None

    def costs(mu: dict[str, Any]) -> dict[str, float]:
        by: dict[str, float] = {}
        for model, row in mu.items():
            usd = cost(model, row) if isinstance(row, dict) else None
            if usd is not None:
                by[model] = by.get(model, 0.0) + usd
        return by

    def add(model: str, n_in: Any, cw: Any, n_out: Any, cr: Any, usd: float | None) -> None:
        out.append(Event("usage", data={"model": model, "in": n_in, "cw": cw, "out": n_out, "cr": cr, "usd": usd}))

    def model_rows(mu: dict[str, Any]) -> None:
        for model, row in mu.items():
            if isinstance(row, dict):
                add(str(model), row.get("inputTokens") or 0, row.get("cacheCreationInputTokens") or 0,
                    row.get("outputTokens") or 0, row.get("cacheReadInputTokens") or 0, cost(model, row))

    tag = ev.get("type")
    if tag == "result" and isinstance(ev.get("modelUsage"), dict):
        mu = ev["modelUsage"]
        total = sum(sum(int(row.get(key) or 0) for key in ("inputTokens", "cacheCreationInputTokens", "outputTokens"))
                    for row in mu.values() if isinstance(row, dict))
        out.append(Event("usage_snapshot", data={"tokens": total, "costs": costs(mu)}))
        delta = ev.get("model_usage_since_last_result")
        if isinstance(delta, dict):
            out.append(Event("usage_costs", data={"by": costs(delta)}))
            model_rows(delta)
        elif fresh:
            model_rows(mu)
        else:
            out.append(Event("usage_missing"))
    elif tag == "result" and isinstance(ev.get("board_usage"), dict):
        bu = ev["board_usage"]
        by = bu.get("cost_by_model") if isinstance(bu.get("cost_by_model"), dict) else {}
        turn = bu.get("turn") if isinstance(bu.get("turn"), dict) else {}
        unpriced = set(bu.get("unpriced") or [])
        for model, row in turn.items():
            if isinstance(row, list) and len(row) >= 4:
                usd = None if model in unpriced else by.get(model)
                if usd is None and model not in unpriced and len(turn) == 1 and isinstance(bu.get("model_cost_usd"), (int, float)):
                    usd = bu["model_cost_usd"]
                if usd is None and model not in unpriced:
                    usd = cost(str(model), {"inputTokens": row[0], "outputTokens": row[1], "cacheCreationInputTokens": row[2],
                                            "cacheReadInputTokens": row[3]})
                add(str(model), row[0], row[2], row[1], row[3], float(usd) if isinstance(usd, (int, float)) else None)
    elif tag == "turn.completed" and isinstance(ev.get("usage"), dict):
        row = ev["usage"]
        cached = int(row.get("cached_input_tokens") or 0)
        n_in, n_out = max(0, int(row.get("input_tokens") or 0) - cached), int(row.get("output_tokens") or 0)
        out.append(Event("turn_tokens", data={"tokens": n_in + n_out}))
        if ev.get("source") != "board-usage":
            add("", n_in, 0, n_out, cached, None)
    elif tag == "board.usage" and not ev.get("kind"):
        add(str(ev.get("model") or ""), ev.get("in") or 0, ev.get("cw") or 0, ev.get("out") or 0, ev.get("cr") or 0,
            ev["usd"] if isinstance(ev.get("usd"), (int, float)) else None)
    elif tag == "message_end" and isinstance(ev.get("message"), dict) and ev["message"].get("role") == "assistant":
        message = ev["message"]
        row = message.get("usage") if isinstance(message.get("usage"), dict) else {}
        usd = (row.get("cost") or {}).get("total") if isinstance(row.get("cost"), dict) else None
        if row:
            add("/".join(x for x in (str(message.get("provider") or ""), str(message.get("model") or "")) if x),
                row.get("input") or 0, row.get("cacheWrite") or 0, row.get("output") or 0, row.get("cacheRead") or 0,
                float(usd) if isinstance(usd, (int, float)) else None)
    if tag == "result" and isinstance(ev.get("num_turns"), int):
        out.append(Event("agent_turns", data={"turns": ev["num_turns"]}))
    return out
