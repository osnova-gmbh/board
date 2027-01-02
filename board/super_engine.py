"""Super's read-only model and policy-bound control tools."""
from __future__ import annotations

import json
import logging
from typing import Any

from . import agents, config, continuity, engines, fence, store, super_playbook

CONTROL_SECONDS = 900
ROUTINE = {"tests": ("pytest", "uv run pytest", "python -m pytest", "npm test"),
           "builds": ("npm run build", "uv build"), "starts": ("./start-agent.sh",)}
RESERVED = {"spend", "production", "history", "publishing", "credentials", "messages", "wording", "design"}


def assumption(t: dict[str, Any], command: str) -> str:
    """Called under store.lock only after refusal, secret and command policy checks."""
    from . import policy, taint

    kind = next((k for k, commands in ROUTINE.items() if command in commands), "")
    box = store.state.get("superAgent") or {}
    if not kind or box.get("mode", "active") != "active" or taint.active_taint(t):
        return ""
    repo = policy.repo_identity(str(t.get("cwd") or ""))
    if not repo or repo.split("/")[0] not in {o.lower() for o in policy.load()["own_orgs"]}:
        return ""
    if policy.is_production_repo(repo) or box.get("delegations", {}).get(repo, {}).get(kind) is False:
        return ""
    return f"Assumption: {kind} in {repo} are delegated ({command})."


class SupervisorEngine:
    """The driver can propose one tool. It never supplies a shell command or a new task body."""

    def think(self, snapshot: dict[str, Any], *, message: str = "", history: list[Any] | None = None,
              memory: dict[str, Any] | None = None) -> tuple[str, str]:
        try:
            name = config.per_kind("engines", "super", "") or agents.own_engine("super")
            driver = engines.get(name)
            if driver.missing() or (continuity.enabled() and continuity.is_out(name)):
                return "", ""
            marker = fence.new_marker()
            tools = ("answer, delegate (original request to ORCH), steer (original correction to ORCH), "
                     "or ask (only for a reserved decision, include category from " + ", ".join(sorted(RESERVED)) + ")"
                     if message else "recover, merge, refill, or quiet. Choose the highest priority tool first")
            prompt = "\n".join([super_playbook.prompt_text(), fence.RULE,
                                f"Return only JSON with tool and text. Allowed tools: {tools}. "
                                "Never ask in an answer. Do not claim tool results.",
                                fence.block("State, prior turns and delegation overrides",
                                            fence.json_text([snapshot, history, memory]), marker),
                                "Current owner request: " + message if message else "Run one control round."])
            kwargs: dict[str, Any] = {"effort": config.per_kind("effort", "super", "low")}
            if name != engines.ANTIGRAVITY:
                kwargs["model"] = config.per_kind("models", "super", "")
            raw, info = driver.ask(prompt, str(config.HERE), **kwargs)
            if info.get("error") or info.get("usage_limit"):
                return "", ""
            return parse_reply(raw, chat=bool(message))
        except Exception as exc:
            logging.warning("Super model unavailable: %s", type(exc).__name__)
            return "", ""


def parse_reply(raw: str, *, chat: bool) -> tuple[str, str]:
    try:
        row = json.loads(raw)
    except ValueError:
        return "", ""
    if not isinstance(row, dict) or not isinstance(row.get("tool"), str):
        return "", ""
    tool = row["tool"]
    if not chat:
        return (tool, "") if tool in ("recover", "merge", "refill", "quiet") else ("", "")
    if tool in ("delegate", "steer"):
        return tool, ""
    text = row.get("text")
    if isinstance(text, str) and text.strip():
        if tool == "ask" and str(row.get("category")) in RESERVED:
            return tool, text.strip()
        if tool == "answer" and not any(q in text for q in "?？"):
            return tool, text.strip()
    return "", ""


ENGINE = SupervisorEngine()


def recover() -> list[str]:
    from . import rounds, runs
    rounds.tick()
    return [*continuity.rehome_due(), *runs.auto_continue_due()]


def merge() -> list[str]:
    from . import ciwatch, pr_recovery
    # Both own their leases and eligibility checks. Scheduling is never a merge receipt.
    ciwatch.tick()
    pr_recovery.tick()
    return []


def refill() -> list[str]:
    from . import runs
    return runs.sweep_queue()


def sweep(priority: str) -> dict[str, list[str]]:
    from . import super_agent
    tools = {"recover": recover, "merge": merge, "refill": refill}
    receipts = {}
    for key in sorted(tools, key=lambda k: k != priority):
        if super_agent.get_mode() != "active":
            break
        try:
            if tids := tools[key]():
                receipts[key] = tids
        except Exception as exc:
            store.log_decision({"thread": "BOARD", "decision": "super-tool-error", "source": "super",
                                "tool": key, "reason": type(exc).__name__})
    return receipts
