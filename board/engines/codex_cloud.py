"""Codex Cloud through the signed-in ChatGPT subscription, never the metered Agents API."""
import functools
import json
import os
import pathlib
import subprocess
import sys
from typing import Any

from .. import agents, cloudturns, config, store
from .base import RunContext, RunPlan


def check_login() -> None:
    """Warn once per Board launch. Other credential stores may still work."""
    home = pathlib.Path(os.environ.get("CODEX_HOME") or pathlib.Path.home() / ".codex")
    try:
        tokens = json.loads((home / "auth.json").read_text(encoding="utf-8")).get("tokens") or {}
        if tokens.get("account_id"):
            return
    except (OSError, ValueError, AttributeError):
        pass
    reason = "Codex Cloud history may be unavailable: missing ChatGPT account ID. Refresh the subscription login."
    print(reason, file=sys.stderr, flush=True)
    store.log_decision({"decision": "native-auth-account-id-missing", "reason": reason})


def executable() -> str:
    """The cloud-only client, when installed, never changes agents.find_codex() for local sessions."""
    selected = os.environ.get("BOARD_CODEX_CLOUD") or config.setting("codex_cloud_executable", "")
    if selected:
        return str(selected)
    own = config.HERE / ".cloud-clients" / ("codex-exec.exe" if os.name == "nt" else "codex-exec")
    return str(own) if own.is_file() else agents.find_codex()


def standalone(exe: str) -> bool:
    return pathlib.Path(exe).stem.lower() == "codex-exec"


@functools.lru_cache(maxsize=8)
def _supports(exe: str, modified: float) -> bool:
    del modified                         # part of the cache key: upgrading the CLI refreshes the capability check
    try:
        result = subprocess.run([exe, *([] if standalone(exe) else ["exec"]), "--help"], capture_output=True, text=True, encoding="utf-8",
                                errors="replace", timeout=60)    # a new Windows build may need its first antivirus scan
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0 and "--cloud" in result.stdout and "--json" in result.stdout


def missing() -> str:
    """Check the installed interface without signing in, starting a chat, or making a model request."""
    exe = executable()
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
    from .. import cloud, fence, threads
    with store.lock:
        blocked = cloudturns.reason(ctx.tid, ctx.thread, str(ctx.message.get("id") or ""))
    if blocked:
        raise RuntimeError(blocked)
    why = missing()
    if why:
        raise RuntimeError(why)
    thread = ctx.thread
    session = cloud.session(thread)
    text = cloud.native_text(ctx.tid, thread, ctx.text, session, agents.read_only(thread))
    if not session:
        # exec --cloud takes its first prompt on stdin and has no chat-name flag.
        # Only put the user's own task in plain text. A row can also be named by an agent.
        task = threads.title_from(ctx.message.get("text", ""))
        title = threads.title_from(thread.get("title", ""))
        external = ctx.message.get("principal") != "user" or ctx.tid == "ORCH" or any(ctx.message.get(k) for k in ("from_agent", "by_orch", "review", "auto"))
        heading = ctx.tid if external else task or ctx.tid
        if title and title != heading:
            text = fence.block("Thread title", title, fence.new_marker()) + "\n\n" + text
        text = heading + "\n\n" + text
    folder = config.DATA / "runs" / f"{ctx.tid}-{ctx.run_id}"
    folder.mkdir(parents=True, exist_ok=True)
    exe = executable()
    cfg = {"codex": exe, "standalone": standalone(exe), "cwd": thread["cwd"], "session": session, "model": model(thread),
           "environment": environment(thread), "text": text,
           "request_guard": str(cloudturns.guard(ctx.tid)), "thread": ctx.tid, "message": ctx.message["id"], "run": ctx.run_id, "stop_file": str(folder / "stop")}
    (folder / "run.json").write_text(json.dumps(cfg), encoding="utf-8")
    # Native cloud uses the saved ChatGPT login and server-managed permissions. Never pass local gate/sandbox flags.
    return RunPlan([sys.executable, "-I", str(config.HERE / "codex_cloud_runner.py"), str(folder / "run.json")],
                   exe=cfg["codex"], stop_file=cfg["stop_file"])
