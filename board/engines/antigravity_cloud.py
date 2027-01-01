"""Google subscription Remote Agents, created natively and driven through ACP."""
import functools
import importlib.util
import json
import os
import pathlib
import re
import subprocess
from typing import Any

from .. import agents, agy_vm_limit
from ..core import config
from .base import RunContext, RunPlan


@functools.lru_cache(maxsize=8)
def _supports(exe: str, modified: float) -> bool:
    del modified
    try:
        version = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=10)
        match = re.search(r"\b(\d+)\.(\d+)\.(\d+)\b", (version.stdout or "") + "\n" + (version.stderr or ""))
        help_ = subprocess.run([exe, "--help"], capture_output=True, text=True, timeout=10)
        acp = subprocess.run([exe, "acp", "--help"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    return bool(match and tuple(map(int, match.groups())) >= (1, 5, 30) and help_.returncode == acp.returncode == 0
                and "--remote-agent" in (help_.stdout or "") + "\n" + (help_.stderr or "")
                and "--stdio" in (acp.stdout or "") + "\n" + (acp.stderr or ""))


def missing() -> str:
    exe = config.agy_command()
    if not exe:
        return "install Antigravity CLI 1.5.30 or newer to use subscription Remote Agents"
    why = config.refused_exe(exe)
    if why:
        return why
    if os.name == "nt" and importlib.util.find_spec("winpty") is None:
        return "install the board's Windows terminal dependency (pywinpty) to start Antigravity cloud sessions"
    try:
        modified = pathlib.Path(exe).stat().st_mtime
    except OSError:
        modified = 0.0
    return "" if _supports(exe, modified) else "Antigravity subscription cloud requires CLI 1.5.30 or newer with Remote Agents and ACP"


def model(thread: dict[str, Any]) -> str:
    return str(thread.get("cloudPick") or config.agy_model(thread) or "")


def environment(thread: dict[str, Any]) -> str:
    return str(thread.get("cloudEnv") or config.setting("antigravity_cloud_project", "") or "")


def effort(thread: dict[str, Any]) -> str:
    suffix = re.search(r"-(none|low|medium|high|xhigh|max)$", model(thread))
    value = suffix[1] if suffix else str(thread.get("effort") or "").strip() or agents.default_effort(str(thread.get("id") or ""), thread)
    return "max" if value == "ultra" else value


def plan_run(ctx: RunContext) -> RunPlan:
    from .. import cloud
    why = missing()
    if why:
        raise RuntimeError(why)
    thread = ctx.thread
    session = cloud.session(thread)
    if not session:
        # a new session launches a new cloud VM: past the daily VM limit, route around it instead of a blind retry
        decision = agy_vm_limit.decide()
        if decision["target"] != "cloud_agy":
            raise agy_vm_limit.AgyVmLimitError(decision)
    read_only = agents.read_only(thread)
    text = cloud.native_text(ctx.tid, thread, ctx.text, session, read_only)
    folder = ctx.run_dir()
    folder.mkdir(parents=True, exist_ok=True)
    cfg = {"agy": config.agy_command(), "cwd": thread["cwd"], "session": session, "model": model(thread),
           "environment": environment(thread), "text": text, "effort": effort(thread),
           "read_only": read_only, "stop_file": str(folder / "stop"),
           "vm_usage_file": str(agy_vm_limit.usage_file())}
    if not read_only:
        from .. import ownbranches
        ownbranches.assign_branch(cfg, ctx.tid, ctx.run_id)
    (folder / "run.json").write_text(json.dumps(cfg), encoding="utf-8")
    return RunPlan(ctx.runner_args("antigravity_cloud_runner.py", folder / "run.json"),
                   exe=cfg["agy"], stop_file=cfg["stop_file"])
