"""Filesystem inventory, launch preflight and native first-turn evidence are separate checks."""
import json
import os
import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from . import cloud
from .core import config
from .engines import ANTIGRAVITY, CLAUDE, CODEX, PI


def claude_plugins(text: str) -> list[str]:
    """An explicit /plugin:skill must not silently resolve to a same-named local file."""
    return list(dict.fromkeys(m[1].rstrip(".") for m in config.skills.REF.finditer(text or "") if ":" in m[1]))


def _roots() -> dict[str, list[Path]]:
    home = Path.home()
    claude = Path(os.getenv("CLAUDE_CONFIG_DIR") or home / ".claude")
    codex = Path(os.getenv("CODEX_HOME") or home / ".codex") / "skills"
    shared = home / ".agents" / "skills"
    return {
        CLAUDE: [claude / "skills"],
        CODEX: [shared, codex, codex / ".system"],
        PI: [Path(os.getenv("PI_CODING_AGENT_DIR") or home / ".pi" / "agent") / "skills", shared],
        ANTIGRAVITY: [home / ".gemini" / ANTIGRAVITY / "skills", home / ".gemini" / "skills", shared],
    }


def link_text(engine: str, text: str, refs: list[dict[str, str]]) -> str:
    """Supplement Codex's project links with the other CLIs' private skill directories."""
    native = claude_plugins(text) if engine == CLAUDE else []
    reserved = {name.split(":")[1].casefold() for name in native}
    links = [ref for ref in refs if ref["name"].casefold() not in reserved]
    seen = {ref["name"].casefold() for ref in links} | reserved
    for match in config.skills.REF.finditer(text or ""):
        name = match[1].rstrip(".")
        if ":" in name or name.casefold() in seen:
            continue
        for root in _roots()[engine]:
            path = root / name / "SKILL.md"
            if path.is_file():
                links.append({"name": name, "path": str(path)})
                seen.add(name.casefold())
                break
    prompt = config.skills.link_text(links)
    if native:
        prompt += "\nUse the native Skill tool for " + ", ".join(native) + ". Report any loading error and stop."
    return prompt


def local_skills_status() -> dict[str, dict[str, Any]]:
    """Inspect installed files without running a CLI or claiming a plugin is enabled."""
    roots = _roots()
    cache = roots[CLAUDE][0].parent / "plugins" / "cache"
    plugins = sorted(p for p in cache.glob("*/*/*") if p.is_dir() or p.is_symlink())
    pinned: dict[Path, str] = {}
    for plugin_name, meta in cloud.SKILL_PLUGINS.items():
        if os.getenv(meta["env"]):
            for folder in cloud.plugin_dirs(plugin_name):
                pinned[folder] = plugin_name
                plugins.append(folder)
    roots[CLAUDE].extend(p / "skills" for p in plugins)
    result = {}
    for engine, folders in roots.items():
        issues, names = [], set()
        for folder in dict.fromkeys(folders):
            if not folder.is_dir():
                issues.append(f"missing or broken root: {folder}")
                continue
            try:
                for entry in folder.iterdir():
                    if entry.name.startswith("."):
                        continue
                    if entry.is_dir() or entry.is_symlink():
                        if (entry / "SKILL.md").is_file():
                            if folder.parent in plugins:
                                if folder.parent in pinned:
                                    plugin = pinned[folder.parent]
                                elif cache in folder.parents:
                                    plugin = folder.parent.parent.name
                                else:
                                    plugin = "core"
                                names.add(f"{plugin}:{entry.name}")
                            else:
                                names.add(entry.name)
                        else:
                            issues.append(f"unlinked or missing SKILL.md: {entry}")
            except OSError as exc:
                issues.append(str(exc))
        if engine == CLAUDE and not plugins:
            issues.append(f"no cached plugins: {cache}")
        result[engine] = {"roots": list(map(str, folders)), "plugins": list(map(str, plugins)) if engine == CLAUDE else [],
                          "skills": sorted(names), "count": len(names), "issues": issues}
    return result


def cloud_skills_status(t: dict[str, Any]) -> dict[str, Any]:
    """Only Claude exposes an opener test. A remote environment ID alone proves no skill loaded."""
    provider = cloud.provider(t)
    requested = t.get("cloudSkills") or []
    source = {CODEX: "environment", ANTIGRAVITY: "project"}.get(provider, "plugin")
    reason = cloud.check_options(t.get("cloudEnv"), requested, provider) if requested else ""
    check = cloud.skill_check(t) if requested and not reason and provider == CLAUDE else None
    if check and not check["expect"]:
        env_var = cloud.plugin_env(str(check["skill"]).split(":", 1)[0])
        reason = f"Missing local reference for {check['skill']} ({env_var})"
    return {"provider": provider, "source": source, "environment": cloud.env_id(t), "requested": requested,
            "ok": not reason, "verifiable": bool(check and check["expect"]), "check": check,
            "reason": reason or ("Remote skill inventory and tool receipts unavailable" if provider != CLAUDE else "")}


def _blocks(event: Any) -> Iterable[dict[str, Any]]:
    # Claude cloud log_lines uses (timestamp, kind, text). Local Claude uses content blocks.
    if isinstance(event, (tuple, list)) and len(event) == 3:
        _, kind, text = event
        if str(kind).startswith("tool_use "):
            try:
                args = json.loads(text)
            except (TypeError, ValueError):
                args = {}
            yield {"type": "tool_use", "name": kind[9:], "input": args}
        else:
            yield {"type": kind, "text": text}
    elif isinstance(event, dict):
        yield event
        if event.get("type") in ("assistant", "user", "message", "tool_result"):
            message = event.get("message") or event
            content = message.get("content") if isinstance(message, dict) else None
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and (event.get("type") == "assistant" or block.get("type") in ("tool_result", "text")):
                        yield from _blocks(block)
        elif event.get("type") in ("item.started", "item.completed") and isinstance(event.get("item"), dict):
            yield event["item"]


class TurnOne:
    """Track only native calls and their outcomes, without retaining tool payloads."""
    def __init__(self) -> None:
        self.called: set[str] = set()
        self.ids: set[str] = set()
        self.failed = self.ended = False

    def see(self, event: Any) -> None:
        if self.ended or self.failed:
            return
        if isinstance(event, str):
            try:
                event = json.loads(event)
            except ValueError:
                self.failed = bool(re.search(r"unknown\s+skill", event, re.I))
                return
        for block in _blocks(event):
            kind = block.get("type")
            target = str(block.get("tool_use_id") or "")
            if kind in ("turn.failed", "turn/failed") or (block.get("is_error") and (
                    kind != "tool_result" or not target or target in self.ids)):
                self.failed = True
                return
            for key in ("text", "content", "error", "result", "output", "message"):
                value = block.get(key)
                if isinstance(value, str) and re.search(r"\bunknown\s+skill\b", value, re.I):
                    self.failed = True
                    return
            if kind in ("result", "turn.completed", "turn/completed", "turn_end"):
                self.ended = True
                return
            if kind in ("tool_use", "tool_call", "toolCall") and block.get("name") == "Skill":
                args = block.get("input") or block.get("arguments")
                if isinstance(args, dict) and isinstance(args.get("skill"), str):
                    self.called.add(args["skill"])
                    self.ids.add(str(block.get("id")))
            elif kind in ("skill_invocation", "skillInvocation", "skill_invoked"):
                name = block.get("skill") or block.get("name")
                if isinstance(name, str):
                    self.called.add(name)

    def verified(self, expected: str) -> bool:
        return bool(expected) and not self.failed and expected in self.called


def verify_turn1_skill_receipt(events: Iterable[Any], expected_skill: str) -> bool:
    """Require the exact native invocation. Neither a prompt, an input attachment nor Read is evidence."""
    turn = TurnOne()
    for event in events:
        turn.see(event)
        if turn.ended or turn.failed:
            break
    return turn.verified(expected_skill)
