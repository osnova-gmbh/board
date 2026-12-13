"""Steps Claude Code's own safety check (the auto-mode classifier) refused, which the board never decided.

A thread's agent runs under Claude Code's auto mode. The board's command hook answers first (policy_hook.py: "allow" for a
step the policy or a go-ahead approves), but for everything the board has no word on, the classifier decides, and its "no"
reaches only the agent. Seen from the run's own stream (a system event "permission_denied" with decision_reason_type
"classifier", and the final result's permission_denials), such a refusal is now:
  - a decision in decisions.jsonl ("classifier-denied"), so it is on record where the board's own decisions are;
  - kept on the thread for the orchestrator's next decision (lines()): which step, which reason, and what the board's
    policy says about the same step, so that it decides: give the go-ahead the step needs, send the agent another way, or
    leave it. It is never ordered again unchanged.
Only the last run's refusals are kept."""
from typing import Any
from . import policy, store, textrules
from .shapes import Thread

KEEP = 6                    # refusals kept per run
STEP_CHARS = 300


def is_denial(ev: dict[str, Any]) -> bool:
    """A stream event that says the classifier refused a tool call."""
    return (ev.get("type") == "system" and ev.get("subtype") == "permission_denied"
            and ev.get("decision_reason_type") == "classifier")


def see(ev: dict[str, Any], seen: dict[str, str]) -> None:
    """Note a refusal: tool_use id -> the classifier's reason ("[Destructive or Unwanted Actions]")."""
    if is_denial(ev) and ev.get("tool_use_id"):
        seen[str(ev["tool_use_id"])] = str(ev.get("decision_reason") or "")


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


def record(tid: str, run: str, seen: dict[str, str], result_denials: Any) -> int:
    """At the end of a run: its classifier refusals become decisions on record and the thread's notes for the
    orchestrator. seen: see(); result_denials: the result event's permission_denials (the steps themselves).
    Returns how many were recorded. Not under the lock."""
    steps: list[dict[str, str]] = []
    cwd = ""
    with store.lock:
        cwd = str((store.state["threads"].get(tid) or {}).get("cwd") or "")
    for d in result_denials if isinstance(result_denials, list) else []:
        if not isinstance(d, dict) or str(d.get("tool_use_id") or "") not in seen:
            continue                                     # a refusal by the board's own bridge is on the card, not here
        tool = str(d.get("tool_name") or "")
        steps.append({"tool": tool, "step": _step(tool, d.get("tool_input")), "why": seen[str(d["tool_use_id"])],
                      "board": _board_says(tool, d.get("tool_input"), cwd)})
    steps = steps[-KEEP:]
    for s in steps:
        store.log_decision({"thread": tid, "decision": "classifier-denied", "source": "classifier", "run": run, **s,
                            "reason": f"Claude Code's own safety check refused this step {s['why']}; the board did not decide it"})
    with store.lock:
        t = store.state["threads"].get(tid)
        if t is not None:
            if steps:
                t["classifierDenied"] = {"run": run, "at": store.now(), "steps": steps}
            else:
                t.pop("classifierDenied", None)
    return len(steps)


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
