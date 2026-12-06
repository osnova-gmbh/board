"""Which agent CLI runs, with which arguments: Claude and Codex command lines, handovers between them, skill links."""
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
from typing import Any
from . import config, grants, permissions, policy, prompts, status, store

CARD_LIMIT_MS = 7 * 24 * 3600 * 1000       # Claude Code's own limits for one question to the bridge: a week


def mcp_config(tid, run_id):
    """The run's permission bridge (perm_mcp.py), as Claude Code's MCP settings. "timeout" sets both of Claude Code's
    limits for one call of this server far out: the hard one, and the one for a call that says nothing (30 minutes
    otherwise, after which the agent only hears that the tool hung). So the one clock on a card is the bridge's own,
    BOARD_CARD_WAIT, which is handed on as it is set for the board."""
    env = {"BOARD_DIR": str(config.DATA), "BOARD_THREAD": tid, "BOARD_RUN": run_id, "BOARD_PORT": str(config.PORT)}
    if os.environ.get("BOARD_CARD_WAIT"):
        env["BOARD_CARD_WAIT"] = os.environ["BOARD_CARD_WAIT"]
    cfg = {"mcpServers": {"board": {"command": sys.executable, "args": ["-I", str(config.HERE / "perm_mcp.py")],
                                    "env": env, "timeout": CARD_LIMIT_MS}}}
    p = config.DATA / f"mcp-{tid}.json"
    p.write_text(json.dumps(cfg), encoding="utf-8")
    return str(p)


def agents_engine() -> str:
    """Which CLI the board's own runs use (decider, reviews, new threads): board-settings.json "agents",
    "codex" (default) or "claude" (the fallback when Codex usage runs out). Existing threads keep their own engine."""
    try:
        v = json.loads(config.settings_text()).get("agents")
    except Exception:
        v = None
    return "claude" if v == "claude" else "codex"


def tier_of(t):
    """Codex speed tier: every Codex agent runs on ultrafast (the user's choice, 3 Dec); "fast" means ultrafast now."""
    tier = t.get("tier") or "ultrafast"
    return "ultrafast" if tier == "fast" else tier


def find_codex():
    """The Codex desktop app's own codex.exe: the PATH copy can be older than its command runner."""
    global _CODEX
    if _CODEX:
        return _CODEX
    try:   # the WindowsApps folder can't be listed, so ask Windows where the Codex app lives
        loc = subprocess.run(["powershell", "-NoProfile", "-Command", "(Get-AppxPackage -Name OpenAI.Codex).InstallLocation"],
                             capture_output=True, text=True, timeout=20).stdout.strip().splitlines()
        exe = pathlib.Path(loc[-1]) / "app" / "resources" / "codex.exe" if loc else None
        if exe and exe.exists():
            _CODEX = str(exe)
            return _CODEX
    except Exception:
        pass
    return shutil.which("codex") or "codex"


_CODEX: str | None = None


def claude_transcript(ccid):
    if not ccid:
        return ""
    hits = list(pathlib.Path.home().joinpath(".claude", "projects").glob(f"*/{ccid}.jsonl"))
    return str(hits[0]) if hits else ""


def codex_handover(tid, t):
    """First Codex run of a thread: what it is, where it stands, and where the full history is."""
    last = next((m for m in reversed(store.state["messages"]) if m["thread"] == tid and m.get("answer")), None)
    parts = [f"You are taking over board thread {tid}: {t.get('title', '')}.",
             f"Goal: {t.get('goal', '')}",
             f"Where: {t.get('where') or t.get('cwd', '')}",
             f"Done so far: {t.get('done') or t.get('now', '')}",
             f"Left: {t.get('left', '')}",
             f"Open question for the user: {t.get('needs', '') or 'none'}"]
    if last:
        parts.append("Last answer (summary): " + (last.get("summary") or last["answer"][:1500]))
    tr = claude_transcript(t.get("ccid"))
    if tr:
        parts.append(f"Until now a Claude agent worked on this thread. Its full history is in {tr} (JSONL). "
                     "Read its last part before acting, so you don't redo or undo work.")
    ledger = config.setting("ledger", "")
    if ledger and isinstance(ledger, str):
        parts.append(f"Ledger of all threads: {ledger}")
    return "\n".join(parts)


def claude_settings(hook: bool = True) -> str:
    """--settings for every Claude run the board starts: never fast mode, and a question before reading secret files
    (an "ask" rule wins over the CLI's free reads inside the folder and over allowed tools). For runs that have a
    shell (hook=True): the board's command hook, which checks every shell command against the user's policy before
    it runs (policy_hook.py), and what the policy leaves to the agent, told to Claude's own safety check."""
    s: dict[str, Any] = {"fastMode": False, "permissions": {"ask": permissions.ASK_RULES}}
    if hook:
        cmd = {"type": "command", "command": sys.executable, "args": ["-I", str(config.HERE / "policy_hook.py")]}
        s["hooks"] = {"PreToolUse": [{"matcher": m, "hooks": [cmd]} for m in ("Bash", "PowerShell")]}
        env = policy.auto_mode_environment()
        if env:
            s["autoMode"] = {"environment": ["$defaults", *env]}
    return json.dumps(s)


def thread_mode(t) -> str:
    """The thread's permission mode for the CLI: one of config.SETTING_MODES ("default" runs as "auto"), never more."""
    m = t.get("mode")
    if m not in config.SETTING_MODES or m == "default":
        return "auto"
    return m


def claude_args(tid, t, text, run_id, resume=True):
    """A Claude agent run on the board: its conversation, permission cards through the board, the board's rules.
    The message (text) is NOT in the arguments: the caller gives it on stdin (runs.spawn), so no message can turn into
    options, and no other program sees it in the process list."""
    args = [config.CLAUDE, "-p", "--settings", claude_settings()]
    if resume and t.get("ccid"):
        args += ["--resume", t["ccid"]]          # no conversation yet: the first run starts one
    args += ["--output-format", "stream-json", "--verbose",
             "--permission-mode", thread_mode(t), "--permission-prompts", "host",
             "--permission-prompt-tool", "mcp__board__approve", "--mcp-config", mcp_config(tid, run_id),
             "--append-system-prompt", prompts.rules() + ("\n\n" + prompts.prompt_for(tid, t) if prompts.prompt_for(tid, t) else "")]
    for d in (config.codex_dirs(t) if t.get("codex_sid") else []):
        if pathlib.Path(d).is_dir():
            args += ["--add-dir", d]             # the folders it could reach as a Codex thread
    with store.lock:                                  # the thread's own "always", and the user's for every thread
        mine = [*(t.get("allowed") or []), *grants.everywhere()["tools"]]
    allowed = list(dict.fromkeys(x for x in mine if isinstance(x, str) and x and "," not in x and x not in permissions.SAFE_TOOLS))
    args += ["--allowedTools", ",".join(permissions.SAFE_TOOLS + permissions.allow_patterns() + allowed)]
    no_tools = ["SendMessage", "ListAgents"]                   # board agents talk to the user only through the board
    if t.get("kind") == "probe":
        args += ["--max-budget-usd", f"{config.PROBE_COST_CAP:.2f}"]    # the probe's cost cap, held by the CLI itself
        if not t.get("probeScratch"):                            # in the parent's folder a probe only reads:
            no_tools += ["Edit", "MultiEdit", "Write", "NotebookEdit", "ExitPlanMode"]   # plan mode, and it can't leave it
    args += ["--disallowedTools", ",".join(no_tools)]
    return args


def codex_session_file(sid):
    """The Codex rollout log for a session id (~/.codex/sessions/YYYY/MM/DD/rollout-…-<sid>.jsonl), or ''."""
    if not sid or not re.fullmatch(r"[0-9a-fA-F-]{8,64}", sid):
        return ""
    hits = sorted((pathlib.Path.home() / ".codex" / "sessions").glob(f"**/*{sid}*.jsonl"))
    return str(hits[-1]) if hits else ""


def claude_handover(tid, t):
    """First Claude run of a thread a Codex agent worked on: what it is, where it stands, where the history is."""
    last = next((m for m in reversed(store.state["messages"]) if m["thread"] == tid and m.get("answer") and not m.get("review")), None)
    parts = [f"You are taking over board thread {tid}: {t.get('title', '')}. A Codex agent worked on it until now;",
             "its usage ran out, so you continue the same work. Don't redo or undo what it did: check the files first.",
             "ORIGINAL TASK (the thread's first message):\n" + (status.first_task(tid) or "(none recorded)"),
             f"Where: {t.get('where') or t.get('cwd', '')}",
             f"Done so far: {t.get('done') or ''}", f"Left: {t.get('left') or ''}",
             f"Open question for the user: {t.get('needs') or 'none'}"]
    if last:
        parts.append("Its last answer:\n" + last["answer"][-4000:])
    log = codex_session_file(t.get("codex_sid"))
    if log:
        parts.append(f"The Codex agent's full history is in {log} (JSONL). Read its last part before acting.")
    return "\n".join(parts)


def skill_refs(t, text):
    """Skills named in a message with /name or $name, as Codex skill inputs ({name, path}). Never fails a send."""
    if "/" not in (text or "") and "$" not in (text or ""):
        return []
    try:
        return config.skills.find_refs(text, config.skills.list_skills(find_codex(), t.get("cwd") or str(config.HERE)))
    except Exception:
        return []
