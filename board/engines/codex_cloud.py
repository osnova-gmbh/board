"""Codex Cloud through the signed-in ChatGPT subscription, never the metered Agents API."""
import functools
import json
import pathlib
import subprocess
import sys
from typing import Any

from .. import agents, config
from .base import RunContext, RunPlan


@functools.lru_cache(maxsize=8)
def _supports(exe: str, modified: float) -> bool:
    del modified                         # part of the cache key: upgrading the CLI refreshes the capability check
    try:
        result = subprocess.run([exe, "exec", "--help"], capture_output=True, text=True, encoding="utf-8",
                                errors="replace", timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0 and "--cloud" in result.stdout and "--json" in result.stdout


def missing() -> str:
    """Check the installed interface without signing in, starting a chat, or making a model request."""
    exe = agents.find_codex()
    if config.refused_exe(exe):
        return config.refused_exe(exe)
    try:
        modified = pathlib.Path(exe).stat().st_mtime
    except OSError:
        modified = 0.0
    if not _supports(exe, modified):
        return "the installed Codex CLI has no non-interactive subscription cloud support (exec --cloud --json)"
    return ""


def model(thread: dict[str, Any]) -> str:
    return str(thread.get("cloudPick") or config.codex_model(thread) or "")


def environment(thread: dict[str, Any]) -> str:
    return str(thread.get("cloudEnv") or config.setting("codex_cloud_env", "") or "")


def plan_run(ctx: RunContext) -> RunPlan:
    """Use native exec's JSONL stream and stdin, keeping remote and local conversation IDs separate."""
    from .. import cloud
    why = missing()
    if why:
        raise RuntimeError(why)
    thread = ctx.thread
    session = cloud.session(thread)
    text = ctx.text
    if not session:
        text = cloud.handover(ctx.tid, thread) + "\n\nThe user's message:\n" + text
    requested = cloud.repos(thread)
    text += ("\n\nRequired repositories: " + ", ".join(requested) + ". Use the cloud environment's configured repository "
             "access; clone a missing repository there. Report missing access rather than using credentials from this PC.")
    text += "\n\n" + cloud.PUSH_RULE + "\n\n" + cloud.MERGE_RULE
    folder = config.DATA / "runs" / f"{ctx.tid}-{ctx.run_id}"
    folder.mkdir(parents=True, exist_ok=True)
    cfg = {"codex": agents.find_codex(), "cwd": thread["cwd"], "session": session, "model": model(thread),
           "environment": environment(thread), "text": text, "stop_file": str(folder / "stop")}
    (folder / "run.json").write_text(json.dumps(cfg), encoding="utf-8")
    # Native cloud uses the saved ChatGPT login and server-managed permissions. Never pass local gate/sandbox flags.
    return RunPlan([sys.executable, "-I", str(config.HERE / "codex_cloud_runner.py"), str(folder / "run.json")],
                   exe=cfg["codex"], stop_file=cfg["stop_file"])
