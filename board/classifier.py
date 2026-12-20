"""Steps Claude Code's own safety check (the auto-mode classifier) refused, which the board never decided.

A thread's agent runs under Claude Code's auto mode. The board's command hook answers first (policy_hook.py: "allow" for a
step the policy or a go-ahead approves), but for everything the board has no word on, the classifier decides, and its "no"
reaches only the agent. Such a refusal is now:
  - a decision in decisions.jsonl ("classifier-denied"), so it is on record where the board's own decisions are;
  - kept on the thread for the orchestrator's next decision (lines()): which step, which reason, and what the board's
    policy says about the same step, so that it decides: give the go-ahead the step needs, send the agent another way, or
    leave it. It is never ordered again unchanged.
The current run is shown separately from bounded history since the user last spoke.

How a refusal shows in a run's stream (read from 54 real ones in the board's own run logs, 13 Dec): always as the tool's
result, an error text "Permission for this action was denied by the Claude Code auto mode classifier. Reason: [..]"
(54 of 54); 47 of them are also in the final result's permission_denials; one had a system event "permission_denied"
with decision_reason_type "classifier" (a run started without the board's permission bridge shows that event, the
board's own runs mostly do not). So the text of the tool result is what is read, and the step itself is taken from the
tool_use it answers."""
import re
from typing import Any
from . import fence, policy, retries, store, textrules
from .shapes import Thread

KEEP = 6                    # refusals kept per run
STEP_CHARS = 300
# the result text Claude Code gives the agent when its classifier refuses a step
DENIED = re.compile(r"denied by the Claude Code auto mode classifier\.\s*Reason:\s*(?P<why>\[[^\]]*\])")


class Seen:
    """What one run's stream showed: the tool calls (id -> tool, input) and the ones the classifier refused (id -> reason)."""

    def __init__(self) -> None:
        self.uses: dict[str, tuple[str, Any]] = {}
        self.refused: dict[str, str] = {}

    def __bool__(self) -> bool:
        return bool(self.refused)


def _blocks(ev: dict[str, Any]) -> list[dict[str, Any]]:
    msg = ev.get("message")
    content = msg.get("content") if isinstance(msg, dict) else None
    return [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(str(b.get("text") or "") for b in content if isinstance(b, dict))
    return ""


def see(ev: dict[str, Any], seen: Seen) -> None:
    """Take one stream event: a tool call is remembered; a tool result that says the classifier refused it, or the
    system event that says so, is a refusal."""
    if ev.get("type") == "assistant":
        for b in _blocks(ev):
            if b.get("type") == "tool_use" and b.get("id"):
                seen.uses[str(b["id"])] = (str(b.get("name") or ""), b.get("input"))
    elif ev.get("type") == "user":
        for b in _blocks(ev):
            m = DENIED.search(_text(b.get("content"))) if b.get("is_error") is True and b.get("type") == "tool_result" and b.get("tool_use_id") else None
            if m:
                seen.refused[str(b["tool_use_id"])] = m.group("why")
    elif (ev.get("type") == "system" and ev.get("subtype") == "permission_denied"
          and ev.get("decision_reason_type") == "classifier" and ev.get("tool_use_id")):
        seen.refused.setdefault(str(ev["tool_use_id"]), str(ev.get("decision_reason") or ""))


def _step(tool: str, inp: Any) -> str:
    if isinstance(inp, dict):
        for key in ("command", "url", "file_path", "path", "prompt", "description"):
            if isinstance(inp.get(key), str) and inp[key].strip():
                return textrules.short(" ".join(inp[key].split()), STEP_CHARS)
    return textrules.short(str(inp), STEP_CHARS)


def _board_says(tool: str, inp: Any, cwd: str) -> str:
    """What the board's own policy says about the same step, for the orchestrator."""
    if tool not in ("Bash", "PowerShell") or not isinstance(inp, dict) or not isinstance(inp.get("command"), str):
        return "not a shell command: the board's policy does not look at this tool"
    try:
        v = policy.command_verdict(inp["command"], cwd)
    except Exception:
        return "the board's policy could not read it"
    if v.action == "none":
        return "the policy has no kind for this step (nobody's business but the agent's)"
    titles = "; ".join(policy.BY_ID[c].title for c in v.classes if c in policy.BY_ID)
    who = {"allow": "the policy lets the agent take it", "pass": "the policy lets the agent take it",
           "orchestrator": "the orchestrator's to approve", "user": "the user's to approve",
           "refuse": "the board refuses it"}.get(v.action, v.action)
    return f"{who} ({titles})" if titles else who


def record(tid: str, run: str, seen: Seen, result_denials: Any = None) -> int:
    """At the end of a run: its classifier refusals become decisions on record and the thread's notes for the
    orchestrator. seen: what see() took from the stream; result_denials: the result event's permission_denials, which
    give a step the stream's own tool call did not. Returns how many were recorded. Not under the lock."""
    inputs = {k: v for k, v in seen.uses.items()}
    for d in result_denials if isinstance(result_denials, list) else []:
        if isinstance(d, dict) and d.get("tool_use_id"):
            inputs.setdefault(str(d["tool_use_id"]), (str(d.get("tool_name") or ""), d.get("tool_input")))
    with store.lock:
        cwd = str((store.state["threads"].get(tid) or {}).get("cwd") or "")
    steps: list[dict[str, str]] = []
    for use_id, why in list(seen.refused.items())[-KEEP:]:
        tool, inp = inputs.get(use_id, ("", None))
        steps.append({"tool": tool or "?", "step": _step(tool, inp) if inp is not None else "(the step was not in the stream)",
                      "why": why, "board": _board_says(tool, inp, cwd)})
    steps = steps[-KEEP:]
    for s in steps:
        store.log_decision({"thread": tid, "decision": "classifier-denied", "source": "classifier", "run": run, **s,
                            "reason": f"Claude Code's own safety check refused this step {s['why']}; the board did not decide it"})
    with store.lock:
        t = store.state["threads"].get(tid)
        if t is not None:
            if steps:
                r = retries.state(t)
                history = r.get("refusals", [])
                for step in steps:
                    history = [s for s in history if (s["tool"], s["step"]) != (step["tool"], step["step"])]
                    history.append(step)
                r["refusals"] = history[-KEEP:]
                t["classifierDenied"] = {"run": run, "at": store.now(), "steps": steps}
            else:
                t.pop("classifierDenied", None)
    return len(steps)


def earlier(t: Thread, marker: str) -> list[str]:
    current = (t.get("classifierDenied") or {}).get("steps", [])
    old = [s for s in t.get("retry", {}).get("refusals", []) if s not in current]
    if not old:
        return []
    return fence.lines("Earlier classifier refusals. Do not repeat unchanged or infer consent",
                       [f"{s['tool']}: {s['step']} ({s['why']})" for s in old], marker)


def lines(t: Thread | None) -> list[str]:
    """What the orchestrator's decision engine is told about the last run's classifier refusals. Under the lock."""
    got = (t or {}).get("classifierDenied")
    if not isinstance(got, dict) or not got.get("steps"):
        return []
    return ["CLAUDE CODE'S OWN SAFETY CHECK REFUSED THESE STEPS in the thread's last run (it is no decision of the board's: "
            "the board's command hook lets a step through only when the policy or a go-ahead approves it, and the safety "
            "check decides the rest):",
            *[f"- {s['tool']}: {s['step']}  ({s['why']}; the board's policy: {s['board']})" for s in got["steps"]],
            "Decide each: when it is a step the policy gives to the agent or to you, name that step in your order as the "
            "go-ahead (then the board lets it through itself); when it is the user's, ask them once; when it is not needed, "
            "send the agent on another way. Never send the agent to the same command again unchanged."]
