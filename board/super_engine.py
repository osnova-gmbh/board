"""Super's read-only model and policy-bound control tools."""
from __future__ import annotations

import json
import logging
import re
from typing import Any

from . import agents, config, continuity, engines, fence, store, super_playbook

CONTROL_SECONDS = 900
SUPER_MODEL = "qwen4-abliterated"
_HOME_PATH = re.compile(r"(?i)(?<![\w./-])(?:[a-z]:[\\/]+users[\\/]+|/(?:users|home)/)[^\s\\/]+")


def mask_home(text: str) -> str:
    """Replace local home prefixes while preserving report context and profile URLs."""
    return _HOME_PATH.sub("~", text)


def private_text(text: str) -> bool:
    from .decision_models import SECRETS
    return bool(SECRETS.search(text) or _HOME_PATH.search(text))


def model_allowed(name: str, model: str) -> bool:
    """Only the explicit model selector is eligible. A fixture is a test process."""
    if name == engines.FIXTURE:
        return agents.fixture_enabled()
    return name == engines.PI and model == SUPER_MODEL


ROUTINE = {"tests": ("pytest", "uv run pytest", "python -m pytest", "npm test"),
           "builds": ("npm run build", "uv build"), "starts": ("./start-agent.sh",)}
RESERVED = {"spend", "production", "history", "publishing", "credentials", "messages", "wording", "design"}


def assumption(t: dict[str, Any], command: str, cwd: str) -> str:
    """Called under store.lock only after refusal, secret and command policy checks."""
    from . import policy, taint

    kind = next((k for k, commands in ROUTINE.items() if command in commands), "")
    box = store.state.get("superAgent") or {}
    if not kind or box.get("mode", "active") != "active" or taint.active_taint(t):
        return ""
    # Match the exact-folder rule for immediate decisions and resumed cards alike.
    if not cwd or cwd != t.get("cwd"):
        return ""
    repo = policy.repo_identity(cwd)
    if not repo or repo.split("/")[0] not in {o.lower() for o in policy.load()["own_orgs"]}:
        return ""
    if policy.is_production_repo(repo) or box.get("delegations", {}).get(repo, {}).get(kind) is False:
        return ""
    return f"Assumption: {kind} in {repo} are delegated ({command})."


class SupervisorEngine:
    """The driver can propose one tool. It never supplies a shell command or a new task body."""

    def think(self, snapshot: dict[str, Any], *, message: str = "", history: list[Any] | None = None,
              memory: dict[str, Any] | None = None) -> tuple[str, str]:
        attempted = False
        try:
            name = config.per_kind("engines", "super", "")
            model = config.per_kind("models", "super", "")
            if not model_allowed(name, model):
                return "unavailable", ""
            driver = engines.get(name)
            if driver.missing() or (continuity.enabled() and continuity.is_out(name)):
                return "unavailable", ""
            if private_text(json.dumps([snapshot, history, memory, message], ensure_ascii=False)):
                return "unavailable", ""
            marker = fence.new_marker()
            tools = ("answer, delegate (original request to ORCH), steer (original correction to ORCH), "
                     "or ask (only for a reserved decision, include category from " + ", ".join(sorted(RESERVED)) + ")"
                     if message else "recover, merge, refill, or quiet. Choose exactly one extra action, or quiet to do nothing")
            prompt = "\n".join([super_playbook.prompt_text(), fence.RULE,
                                f"Return only JSON with tool and text. Allowed tools: {tools}. "
                                "Never ask in an answer. Do not claim tool results.",
                                fence.block("State, prior turns and delegation overrides",
                                            fence.json_text([snapshot, history, memory]), marker),
                                "Current owner request: " + message if message else "Run one control round."])
            attempted = True
            raw, info = driver.ask(prompt, str(config.HERE), effort=config.per_kind("effort", "super", "low"),
                                   model=model)
            if info.get("error") or info.get("usage_limit"):
                return "", ""
            return parse_reply(raw, chat=bool(message))
        except Exception as exc:
            logging.warning("Super model unavailable: %s", type(exc).__name__)
            return ("", "") if attempted else ("unavailable", "")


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
    if isinstance(text, str) and text.strip() and not private_text(text):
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


def sweep(choice: str) -> dict[str, list[str]]:
    """One optional extra pass. The independent Board watches own routine recovery."""
    from . import super_agent
    tool = {"recover": recover, "merge": merge, "refill": refill}.get(choice)
    if tool is None or super_agent.get_mode() != "active":
        return {}
    try:
        tids = tool()
        return {choice: tids} if tids else {}
    except Exception as exc:
        store.log_decision({"thread": "BOARD", "decision": "super-tool-error", "source": "super",
                            "tool": choice, "reason": type(exc).__name__})
        return {}


def settle_waiting() -> list[dict[str, Any]]:
    """Resume a live bridge after delegation changes. Never grant a standing permission."""
    from . import permissions, policy

    settled = []
    with store.lock:
        for card in store.state.get("permissions") or []:
            if card.get("state") != "waiting" or card.get("tool") != "Bash" or not card.get("proof_sha256"):
                continue
            tid = card.get("thread")
            t = store.state["threads"].get(tid)
            pol = card.get("policy") or {}
            if (not t or t.get("run") != "running" or not card.get("run") or card["run"] != t.get("runId")
                    or t.get("hold") or card.get("taintDowngraded") or pol.get("taintDowngraded")
                    or any(policy.tier(c) == policy.U for c in pol.get("classes", []))):
                continue
            inp = card.get("input")
            cwd = str(card.get("cwd") or t.get("cwd") or "")
            if not isinstance(inp, dict) or not assumption(t, inp.get("command", ""), cwd):
                continue
            action, detail = permissions.route(t, card)
            why = str(detail.get("why", ""))
            if action != "allow" or not why.startswith("Assumption:"):
                continue
            card.update(state="allowed", auto=True, by="super")
            permissions.orchestrator_answered(card, True)
            permissions.engine_step_ran(card)
            settled.append({"action": "settle_permission", "target": card["id"], "thread": tid,
                            "reason": why, "executed": True, "at": store.now()})
    for item in settled:
        store.log_decision({"thread": item["thread"], "decision": "card-answered", "source": "super",
                            "verdict": "allow", "reason": item["reason"]})
    return settled


def compact(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Mirror clocks advance even on an idle fleet. Compare operational facts only."""
    fleet = snapshot["fleet"]
    nodes = [{"board": n["board"], "healthy": n["healthy"], "working": n.get("working"),
              "slots": (n.get("quota") or {}).get("capacity_available")}
             for n in fleet.get("federated_nodes", [])]
    # Sample only for the model. The watchdog and owner ledger need the full candidate lists.
    cards, permissions = snapshot["cards"], snapshot["permissions"]
    return {**{k: snapshot[k] for k in ("threads", "orchestrators", "quota")},
            "cards": {**cards, "escalation_items": cards["escalation_items"][:12]},
            "permissions": {**permissions, "waiting": permissions["waiting"][:12]},
            "working_ids": snapshot["working_ids"][:24],
            "stalled": snapshot["stalled"][:24], "merged": snapshot["merged"][-12:],
            "fleet": {"unhealthy": fleet["unhealthy"], "nodes": nodes}}


def delta(snapshot: dict[str, Any], previous: dict[str, Any], executed: list[dict[str, Any]],
          alerts: int) -> tuple[dict[str, Any], list[str]]:
    facts = {"Working": snapshot["threads"]["working"], "Marked done": snapshot["threads"]["done"],
             "Waiting": snapshot["threads"]["need"], "Capacity": snapshot["quota"]["worst_level"],
             "Unhealthy boards": len(snapshot["fleet"]["unhealthy"])}
    changes = [f"{key}: {value}" for key, value in facts.items() if previous.get(key) != value]
    for label, key in (("Merged", "merged"), ("Started", "working_ids"), ("Stuck", "stalled")):
        values = snapshot[key]
        fresh = sorted(set(values) - set(previous[label])) if label in previous else []
        if fresh:
            sample = fresh[:6]
            if label == "Started":
                sample = [f"/#{tid}" for tid in sample]
            suffix = f" (+{len(fresh) - 6} more)" if len(fresh) > 6 else ""
            changes.append(f"{label}: " + ", ".join(sample) + suffix)
        facts[label] = values
    if executed:
        changes.append(f"Settled: {len(executed)}")
    if alerts:
        changes.append(f"Needs you: {alerts} new")
    return facts, changes
