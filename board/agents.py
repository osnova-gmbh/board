"""Which agent CLI runs, with which arguments: Claude, Codex, Pi and Antigravity command lines, handovers between them,
skill links."""
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import threading
import time
from typing import Any
from . import config, engines, grants, permissions, policy, prompts, status, store

CARD_LIMIT_MS = 7 * 24 * 3600 * 1000       # Claude Code's own limits for one question to the bridge: a week

# The code an agent run starts by itself: the command hook (with the policy it loads) and the permission bridge. Runs
# start them from a copy the board makes when it starts, never from the working folder: agents may edit the board's
# code, and their change takes effect when the user restarts the board, like every other change to it.
RUNTIME_FILES = ("policy_hook.py", "perm_mcp.py", "board/policy.py", "pi_gate.py", "pi_gate.ts")
_runtime: dict[str, Any] = {}
_runtime_lock = threading.Lock()


def runtime() -> tuple[pathlib.Path, str]:
    """(the copy's folder, sha256 of its board/policy.py). The code is read once per board process; every call (every
    run's start) checks the copy against it and writes back any file that was changed since."""
    with _runtime_lock:
        if not _runtime:
            raw = {name: (config.HERE / name).read_bytes() for name in RUNTIME_FILES}
            tag = hashlib.sha256(b"".join(raw[n] for n in RUNTIME_FILES)).hexdigest()[:16]
            base = config.DATA / "runtime"
            for old in base.iterdir() if base.is_dir() else []:      # copies nobody has used for a month
                try:
                    if old.is_dir() and old.name != tag and time.time() - old.stat().st_mtime > 30 * 86400:
                        shutil.rmtree(old)
                except OSError:
                    pass
            _runtime.update(raw=raw, folder=base / tag, policy=hashlib.sha256(raw["board/policy.py"]).hexdigest(),
                            sha={n: hashlib.sha256(b).hexdigest() for n, b in raw.items()})
        for name, data in _runtime["raw"].items():
            p = _runtime["folder"] / name
            p.parent.mkdir(parents=True, exist_ok=True)
            try:
                same = p.read_bytes() == data
            except OSError:
                same = False
            if not same:
                p.write_bytes(data)
        return _runtime["folder"], _runtime["policy"]


# How a run starts the command hook: Python checks the copy's sha256 and runs exactly the bytes it checked, so a copy
# changed while the run goes (by any agent, with any tool) is never run: the command then gets a question instead.
# One line without double quotes, passed as one argument (a hook with "args" runs without a shell).
HOOK_CHANGED = "the command check of the board was changed on disk since this run started: the user decides this command"
_CHECKED = ("import hashlib,json,pathlib,sys;p,w=sys.argv[1:3];q=pathlib.Path(p);"
            "b=q.read_bytes() if q.is_file() else b'';sys.argv=[p]+sys.argv[3:];"
            "hashlib.sha256(b).hexdigest()==w or (ON_CHANGE);"
            "exec(compile(b,p,'exec'),{'__name__':'__main__','__file__':p})")
LAUNCH = _CHECKED.replace("ON_CHANGE", "sys.stdout.write(json.dumps({'hookSpecificOutput':{'hookEventName':'PreToolUse',"
                          "'permissionDecision':'ask','permissionDecisionReason':" + repr(HOOK_CHANGED) + "}})),sys.exit(0)")
# the permission bridge the same way (an MCP server's args are passed without a shell): a changed copy doesn't start,
# so the run's permission questions get no answer from it and are refused
LAUNCH_BRIDGE = _CHECKED.replace("ON_CHANGE", "sys.exit(1)")
# Pi's gate the same way: a changed copy blocks the tool call it was asked about (pi_gate.ts reads the answer)
LAUNCH_GATE = _CHECKED.replace("ON_CHANGE", "sys.stdout.write(json.dumps({'block':True,'reason':" + repr(
    "the board's check was changed on disk since this run started: the step was not run; name it under NEEDS YOU")
    + "})),sys.exit(0)")
# -S: no site-packages either (their .pth files run code at start); the hook and the bridge need the standard library only
PY_FLAGS = ["-I", "-S"]


def runtime_sha(name: str) -> str:
    """sha256 of one runtime file as the board read it at its start."""
    runtime()
    return str(_runtime["sha"][name])


def edit_rules() -> dict[str, list[str]]:
    """Claude's own permission rules for the board's files. Its rights files get a question (the user allows a meant
    change on its card); the board's live data (state, cards, the runtime copy) is never edited by an agent, which may
    still read it. The board's code stays free to edit."""
    def rule(p: pathlib.Path, tail: str = "") -> str:
        # an absolute path is written from the root with "//"; on Windows C:\x becomes //c/x (Claude Code's own form).
        # An Edit rule covers every tool that writes files (Write, MultiEdit, NotebookEdit)
        s = p.resolve().as_posix()
        if re.match(r"^[A-Za-z]:/", s):
            s = "/" + s[0].lower() + s[2:]
        return f"Edit(/{s}{tail})"
    rights = [config.HERE / "policy.json", config.HERE / "authority.md", config.HERE / "board-settings.json"]
    pfile = os.environ.get("BOARD_POLICY") or ""
    if pfile and pfile not in policy.PRESETS:
        rights.append(pathlib.Path(pfile))
    live = [(config.STATE_FILE, ""), (config.DATA / "runtime", "/**"), (config.PENDING, "/**"), (config.DECISIONS, "/**"),
            (config.DATA, "/mcp-*.json"), (config.DATA / "runs", "/**")]
    return {"ask": [rule(p) for p in rights], "deny": [rule(p, tail) for p, tail in live]}


def mcp_config(tid, run_id):
    """The run's permission bridge (perm_mcp.py), as Claude Code's MCP settings. "timeout" sets both of Claude Code's
    limits for one call of this server far out: the hard one, and the one for a call that says nothing (30 minutes
    otherwise, after which the agent only hears that the tool hung). So the one clock on a card is the bridge's own,
    BOARD_CARD_WAIT, which is handed on as it is set for the board."""
    env = {"BOARD_DIR": str(config.DATA), "BOARD_THREAD": tid, "BOARD_RUN": run_id, "BOARD_PORT": str(config.PORT)}
    if os.environ.get("BOARD_CARD_WAIT"):
        env["BOARD_CARD_WAIT"] = os.environ["BOARD_CARD_WAIT"]
    folder = runtime()[0]
    cfg = {"mcpServers": {"board": {"command": sys.executable,
                                    "args": [*PY_FLAGS, "-c", LAUNCH_BRIDGE, str(folder / "perm_mcp.py"), runtime_sha("perm_mcp.py")],
                                    "env": env, "timeout": CARD_LIMIT_MS}}}
    return json.dumps(cfg)          # given inline (--mcp-config takes JSON text): no file another program could swap


WORK_ONLY = engines.names(work=True, own_runs=False)   # engines that run work threads only: the board's own runs use Claude then (engines/caps.py)


def agents_setting() -> str:
    """board-settings.json "agents": "codex" (default), "claude", "pi" or "antigravity"."""
    try:
        v = json.loads(config.settings_text()).get("agents")
    except Exception:
        v = None
    return v if v in ("claude", *WORK_ONLY) else "codex"


def agents_engine() -> str:
    """Which CLI the board's own runs use (decider, reviews, the orchestrator): "codex" (default) or "claude" (the
    fallback when Codex usage runs out). With "pi" or "antigravity" the board's own runs use Claude: those engines run
    the work threads only."""
    return "claude" if agents_setting() in ("claude", *WORK_ONLY) else "codex"


def threads_engine() -> str:
    """Which CLI new work threads run on: the "agents" setting, Pi and Antigravity included. Existing threads keep
    their own engine."""
    s = agents_setting()
    return s if s in WORK_ONLY else agents_engine()


ENGINES = engines.names(work=True)      # the agent CLIs a work thread can run on (engines/caps.py)
ENGINE_MODEL_MAX = 120


def engine_missing(engine: str) -> str:
    """Why a thread can't run on this engine on this PC ('' when it can): its program isn't found, or is one the board
    won't start (a .cmd/.bat script)."""
    if engine == "pi":
        cmd = config.pi_command()
        if not cmd:
            return "pi was not found on this PC: install it, or set BOARD_PI to the pi program or its cli.js"
        exe = cmd[-1] if len(cmd) > 1 else cmd[0]        # [node, cli.js]: the script must be there
        if not (pathlib.Path(exe).is_file() or shutil.which(exe)):
            return f"pi was not found on this PC ({exe})"
        return config.refused_exe(cmd[0])
    if engine == "antigravity":
        agy = config.agy_command()
        if not agy:
            return "agy (the Antigravity CLI) was not found on this PC: install it, or set BOARD_AGY to agy.exe"
        return config.refused_exe(agy)
    exe = find_codex() if engine == "codex" else config.CLAUDE
    if not (pathlib.Path(exe).is_file() or shutil.which(exe)):
        return f"{engine} was not found on this PC" + (": set BOARD_CLAUDE to the claude program" if engine == "claude" else "")
    return config.refused_exe(exe)


def pick_engine(engine: Any, model: Any = None) -> tuple[str, str, str]:
    """(engine, model, why not) for a new thread or an engine change. A missing engine is the board's default for
    new threads (not checked here, as before); anything but claude, codex, pi or antigravity is refused, and so is a
    chosen engine this PC can't run. The model is the engine's own ("provider/id" for Pi, a Codex model name, an
    Antigravity slug, for Claude opus, sonnet, opusplan or a claude-... name)."""
    eng = threads_engine() if engine in (None, "") else str(engine).strip().lower()
    if eng not in ENGINES:
        return "", "", f"engine must be one of {', '.join(ENGINES)} (got {str(engine)[:40]!r})"
    m = "" if model is None else " ".join(str(model).split())
    if m and eng == "claude":
        # its default follows the work's size (claude_route): a model given here overrides that for this thread
        c = claude_spelled(m)
        if not c:
            return "", "", "a Claude thread's model is opus, sonnet, haiku, fable, opusplan (Opus plans, Sonnet executes) or a claude-... name"
        m = c
    if len(m) > ENGINE_MODEL_MAX or (m and not re.fullmatch(r"[A-Za-z0-9._:/@+-]+", m)):
        return "", "", "model must be one name like provider/model-id (letters, digits, . _ : / @ + -)"
    offered = config.codex_catalog() if m and eng == "codex" else []
    if offered and m not in offered:
        # Codex would start and fail at once ("not supported when using Codex with a ChatGPT account")
        return "", "", f"Codex on this PC doesn't offer {m} to its account: pick one of {', '.join(offered)}"
    why = engine_missing(eng) if engine not in (None, "") else ""     # the default is run as before: its start reports a missing program
    if why:
        return "", "", f"the {eng} engine isn't available on this PC: {why}"
    if not m and eng == "codex":
        m = config.codex_model()
    return eng, m, ""


def tier_of(t):
    """Codex speed tier: every Codex agent runs on ultrafast (the user's choice, 3 Dec); "fast" means ultrafast now."""
    tier = t.get("tier") or "ultrafast"
    return "ultrafast" if tier == "fast" else tier


_SID: list[str] = []


def user_sid() -> str:
    """This PC user's SID (S-1-5-21-…), '' off Windows or when whoami doesn't say."""
    if sys.platform != "win32":
        return ""
    if not _SID:
        try:
            out = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"], capture_output=True, text=True, timeout=10,
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
            m = re.search(r"S-1-5-[\d-]+", out or "")
            _SID.append(m.group(0) if m else "")
        except (OSError, subprocess.TimeoutExpired):
            _SID.append("")
    return _SID[0]


def owner_access(folder: str) -> bool:
    """Codex runs its commands as a sandbox user (windows.sandbox = "elevated"): a file it makes belongs to that user,
    and in a folder whose access list names only OWNER RIGHTS (Python's temporary folders, 11 Dec) the board's own
    user can't even read it. Before a Codex run the folder gets this user's inheritable access when it has none of its
    own; a folder that already names the user (the usual case) is left as it is. True when the user has it now."""
    sid = user_sid()
    if not sid or not folder or not pathlib.Path(folder).is_dir():
        return True
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        acl = subprocess.run(["icacls", folder], capture_output=True, text=True, timeout=15, creationflags=flags).stdout
        name = os.environ.get("USERNAME", "")
        if sid in acl or (name and re.search(rf"\\{re.escape(name)}:", acl, re.I)):
            return True
        r = subprocess.run(["icacls", folder, "/grant", f"*{sid}:(OI)(CI)(M)"], capture_output=True, text=True,
                           timeout=30, creationflags=flags)
        return r.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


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
    for tr in history_logs(t, but="codex"):
        parts.append(f"Until now another agent worked on this thread. Its full history is in {tr} (JSONL). "
                     "Read its last part before acting, so you don't redo or undo work.")
    ledger = config.setting("ledger", "")
    if ledger and isinstance(ledger, str):
        parts.append(f"Ledger of all threads: {ledger}")
    return "\n".join(parts)


def claude_settings(hook: bool = True, cwd: str = "", tid: str = "", run: str = "", go_aheads: list[dict[str, Any]] | None = None) -> str:
    """--settings for every Claude run the board starts: never fast mode, and a question before reading secret files
    (an "ask" rule wins over the CLI's free reads inside the folder and over allowed tools). For runs that have a
    shell (hook=True): the board's command hook, which checks every shell command against the user's policy before
    it runs (policy_hook.py), and what the policy leaves to the agent, told to Claude's own safety check.
    tid, run: the thread and run the hook asks the board about (what a go-ahead in force approves is let through with
    an explicit "allow", so Claude's own safety check does not second-guess it). go_aheads: the go-aheads in force for
    the run (grants.describe), told to that safety check too."""
    own = edit_rules()
    s: dict[str, Any] = {"fastMode": False, "permissions": {"ask": [*permissions.ASK_RULES, *own["ask"]], "deny": own["deny"]}}
    if hook:
        folder, policy_sha = runtime()
        cmd = {"type": "command", "command": sys.executable,
               "args": [*PY_FLAGS, "-c", LAUNCH, str(folder / "policy_hook.py"), runtime_sha("policy_hook.py"), "--board-home", str(config.HERE), "--board-port", str(config.PORT),
                        "--board-data", str(config.DATA), "--expect", policy_sha,
                        *(["--board-thread", tid, "--board-run", run] if tid and run else [])]}
        s["hooks"] = {"PreToolUse": [{"matcher": m, "hooks": [cmd]} for m in ("Bash", "PowerShell")]}
        env = policy.auto_mode_environment(cwd, go_aheads)
        if env:
            s["autoMode"] = {"environment": ["$defaults", *env]}
    return json.dumps(s)


def thread_mode(t) -> str:
    """The thread's permission mode for the CLI: one of config.SETTING_MODES ("default" runs as "auto"), never more."""
    m = t.get("mode")
    if m not in config.SETTING_MODES or m == "default":
        return "auto"
    return m


def read_only(t) -> bool:
    """The thread only reads, whatever engine runs it: plan mode, or a probe in its parent's folder."""
    return thread_mode(t) == "plan" or (t.get("kind") == "probe" and not t.get("probeScratch"))


CODEX_READ_ONLY = ["-c", "sandbox_mode=read-only"]     # Codex's own sandbox: no writes, no network, on every run


def codex_exec_args(t, model: str, text: str, gate: list[str] | None = None) -> list[str]:
    """`codex exec` for a thread's run. A read-only thread runs in Codex's read-only sandbox (also when it resumes),
    without --approve-for-me and without extra writable folders: moved to Codex (continuity) it must stay read-only.
    gate: the board's command check for the run (codex_gate()["args"]); every run of a thread has it."""
    ro = read_only(t)
    args = [find_codex(), "exec"] + (["resume", t["codex_sid"]] if t.get("codex_sid") else [])
    args += ["--json", *(["-m", model] if model else []),
             "-c", f"model_reasoning_effort={t.get('effort', 'high')}", "-c", f"service_tier={tier_of(t)}",
             "--skip-git-repo-check", *(gate or []), *(CODEX_READ_ONLY if ro else [])]
    if not t.get("codex_sid"):
        args += (["-s", "read-only"] if ro else ["--approve-for-me"]) + ["-C", t["cwd"]]
        for d in ([] if ro else config.codex_dirs(t)):
            args += ["--add-dir", d]
    return [*args, text]


def system_file(tid, t, run_id) -> str:
    """The board's rules and the thread's own prompt, written to a file of the run's: Claude reads it with
    --append-system-prompt-file. On the command line they ended every orchestrator run at its start on 9 Dec (28,000
    characters of prompt, 33,400 in all: Windows takes 32,767, "The filename or extension is too long")."""
    extra = prompts.prompt_for(tid, t)
    folder = config.DATA / "runs" / f"{tid}-{run_id}"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "system-prompt.md"
    if plan_switch(tid, t):
        extra = (extra + "\n\n" if extra else "") + CLAUDE_PLAN_NOTE
    path.write_text(prompts.rules() + ("\n\n" + extra if extra else ""), encoding="utf-8")
    return str(path)


CLAUDE_OPUS, CLAUDE_SONNET = "claude-opus-5-5", "claude-sonnet-5-5"
CLAUDE_ALIASES = {"opus": CLAUDE_OPUS, "sonnet": CLAUDE_SONNET, "haiku": "claude-haiku-5-5", "fable": "claude-fable-5-2"}
CLAUDE_EFFORTS = ("low", "medium", "high", "xhigh", "max")      # what claude --effort takes


def claude_effort(effort: Any) -> str:
    """The thread's effort as claude --effort takes it: always one, so the run (and its ledger row) says it."""
    e = str(effort or "").strip().lower()
    return e if e in CLAUDE_EFFORTS else {"ultra": "max", "minimal": "low", "none": "low", "off": "low"}.get(e, "high")


# Opus plans, Sonnet executes: a run starts on Opus and goes on on Sonnet from its first file edit (steer_runner.py
# sends Claude Code's set_model then); the thread's later runs start on Sonnet. A thread's model may name it too.
OPUS_PLANS = "opusplan"
CLAUDE_EDIT_TOOLS = ("Edit", "MultiEdit", "Write", "NotebookEdit")
# A shell command that changes files ends the planning too. SHELL_WRITES is matched against the command with its
# quoted text blanked out (steer_runner.shell_writes), so a ">" inside a pattern or a script ("->", "a > b") is no
# write: sed -i / --in-place, perl -i, a redirect into a file (after a space or a separator; not to /dev/null, $null
# or nul, not 2>&1), a heredoc, tee, cp, mv, PowerShell's writers, git [-C dir] apply/commit/am, patch, curl -o,
# wget. SHELL_WRITES_RAW is matched against the whole command: a script that opens a file to write. What both miss
# is bounded by the one-run cap (runs.start_run marks the thread planned).
CLAUDE_SHELL_TOOLS = ("Bash", "PowerShell")
SHELL_WRITES = (r"(?i)\bsed\b[^|;&\n]*\s(-i|--in-place)|\bperl\s+-[a-z]*i"
                r"|(?:^|[\s;|&(])[0-9]?>>?(?!&)\s*(?!/dev/null\b|\$null\b|nul\b)[^\s&|;>]"
                r"|(?<!<)<<-?(?!<)\s*\w|\btee\b|\b(cp|mv)\s|\b(Set-Content|Add-Content|Out-File|New-Item|Copy-Item|Move-Item)\b"
                r"|\bgit\b(\s+-C\s+\S+)*\s+(apply|commit|am)\b|\bpatch\s+-|\bcurl\b[^|;&\n]*\s(-o|--output)\b|\bwget\b")
SHELL_WRITES_RAW = r"""\bopen\s*\([^)]*['"][wax]b?\+?['"]|\.write_(text|bytes)\s*\("""
# The default model of a Claude work thread by the work's difficulty: the orchestrator's triage size (low and medium:
# small, medium; high: large; extra-high: hierarchical). Behind the setting "claude_routing" (false: Opus by default; a
# thread's own model still wins).
# A thread with no triage size (one the user made, a probe) and the orchestrator stay on Opus.
CLAUDE_ROUTES = {"small": CLAUDE_SONNET, "medium": CLAUDE_SONNET, "large": OPUS_PLANS, "hierarchical": CLAUDE_OPUS}
CLAUDE_PLAN_NOTE = ("(board: this run starts on Opus to plan and goes on on Sonnet from your first file edit. Before "
                    "that edit, write your plan as a message: the files, the steps, how you will test it, so the rest "
                    "of the work follows it.)")


def claude_spelled(m: Any) -> str:
    """A Claude model as the board passes it: opus, sonnet, haiku, fable spelled out, opusplan, a claude-... name; else ''."""
    m = " ".join(str(m or "").split()).lower()
    m = CLAUDE_ALIASES.get(m, m)
    return m if m == OPUS_PLANS or re.fullmatch(r"claude-[a-z0-9.-]{1,60}", m) else ""


def claude_route(tid: str, t: dict[str, Any]) -> str:
    """The thread's Claude model: its own when it names one (the orchestrator's or the user's choice), else the
    board's default by its triage size (CLAUDE_ROUTES), else Opus. A claude-... name or OPUS_PLANS."""
    if tid == "ORCH":
        return CLAUDE_OPUS
    own = claude_spelled(config.own_model(t, "claude"))      # never another engine's model name
    if own:
        return own
    if t.get("kind") in ("review", "probe") or config.setting("claude_routing", True) is False:
        return CLAUDE_OPUS
    return CLAUDE_ROUTES.get(str(t.get("size") or "").strip().lower(), CLAUDE_OPUS)


def claude_model(tid: str, t: dict[str, Any]) -> str:
    """The model a local Claude run starts on (--model). Never left to the CLI, so every run's command line says it."""
    m = claude_route(tid, t)
    if m == OPUS_PLANS:
        return CLAUDE_SONNET if t.get("planned") else CLAUDE_OPUS
    return m


def plan_switch(tid: str, t: dict[str, Any]) -> str:
    """The model a Claude run of the thread goes on with from its first file edit ('' none): Sonnet while an
    "Opus plans, Sonnet executes" thread has not planned yet."""
    if t.get("engine") not in (None, "", "claude") or t.get("cloud"):
        return ""
    return CLAUDE_SONNET if claude_route(tid, t) == OPUS_PLANS and not t.get("planned") else ""


def claude_args(tid, t, text, run_id, resume=True):
    """A Claude agent run on the board: its conversation, permission cards through the board, the board's rules.
    The message (text) is NOT in the arguments: the caller gives it on stdin (runs.spawn), so no message can turn into
    options, and no other program sees it in the process list."""
    with store.lock:
        go_aheads = grants.describe(t)                 # what holds for this run: told to Claude's own safety check
    args = [config.CLAUDE, "-p", "--settings", claude_settings(cwd=str(t.get("cwd") or ""), tid=str(tid), run=str(run_id),
                                                               go_aheads=go_aheads)]
    if resume and t.get("ccid") and not claude_transcript(t["ccid"]):
        # its conversation was never saved (older review runs) or is gone: resuming it ends the run at once, every time;
        # the run starts a fresh one instead, and the old id stays on record
        with store.lock:
            t.setdefault("oldCcids", []).append(t["ccid"])
            t["ccid"] = ""
    if resume and t.get("ccid"):
        args += ["--resume", t["ccid"]]          # no conversation yet: the first run starts one
    args += ["--model", claude_model(tid, t), "--effort", claude_effort(t.get("effort"))]
    args += ["--output-format", "stream-json", "--verbose",
             "--permission-mode", thread_mode(t), "--permission-prompts", "host",
             "--permission-prompt-tool", "mcp__board__approve", "--mcp-config", mcp_config(tid, run_id),
             "--append-system-prompt-file", system_file(tid, t, run_id)]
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


def pi_gate(tid: str, run_id: str) -> dict[str, str]:
    """The environment a Pi run gets for its gate (pi_gate.ts, pi_gate.py): how to start the gate, and its rules.
    What Claude's own permission rules hold for the board's files (edit_rules) and secrets (permissions.ASK_RULES),
    as paths; the command check and the bridge are the same code as for Claude, checked by their sha256."""
    folder, policy_sha = runtime()
    edits = edit_rules()

    def path(rule: str) -> str:                 # "Edit(//c/x/y)" -> "c:/x/y"; "Edit(///home/x)" -> "/home/x"
        s = rule[rule.index("(") + 1:-1]
        s = s[1:] if s.startswith("//") else s
        m = re.match(r"^/([a-z])/(.*)$", s)
        return f"{m.group(1)}:/{m.group(2)}" if m and os.name == "nt" else s
    rules = {"home": str(config.HERE), "port": config.PORT, "data": str(config.DATA), "expect": policy_sha,
             "thread": tid, "run": run_id, "card_wait": os.environ.get("BOARD_CARD_WAIT", ""),
             "ask_edit": [path(r) for r in edits["ask"]],
             "deny_edit": [path(r) for r in edits["deny"]],            # patterns: a file, folder/**, folder/mcp-*.json
             "ask_read": [r[r.index("(") + 1:-1] for r in permissions.ASK_RULES],
             "sha": {n: runtime_sha(n) for n in ("policy_hook.py", "perm_mcp.py")}}
    argv = [sys.executable, *PY_FLAGS, "-c", LAUNCH_GATE, str(folder / "pi_gate.py"), runtime_sha("pi_gate.py")]
    return {"BOARD_PI_GATE": json.dumps({"argv": argv, "rules": rules})}


PI_READ_TOOLS = ("read", "grep", "find", "ls")
PI_THINKING = {"low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh", "ultra": "max", "max": "max"}


def pi_args(tid, t, run_id):
    """A Pi agent run on the board, driven by steer_runner.py (`--mode rpc`): the thread's own session (one id per
    thread, kept in pi_sid), the board's rules as an appended system prompt, the board's gate as an extension, and no
    project-local Pi resources (a folder could load an extension of its own). The message goes over rpc, never here."""
    cmd = config.pi_command()
    if not cmd:
        raise RuntimeError("pi was not found: install it, or set BOARD_PI to the pi program or its cli.js")
    args = [*cmd, "--mode", "rpc", "--session-id", t["pi_sid"], "--no-approve",
            "--append-system-prompt", system_file(tid, t, run_id), "-e", str(runtime()[0] / "pi_gate.ts"),
            "--thinking", PI_THINKING.get(str(t.get("effort") or "high"), "high")]
    if config.pi_model(t):
        args += ["--model", config.pi_model(t)]
    if thread_mode(t) == "plan" or (t.get("kind") == "probe" and not t.get("probeScratch")):
        args += ["--tools", ",".join(PI_READ_TOOLS)]      # it only reads: no shell, no edits
    return args


AGY_EFFORT = {"low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh", "ultra": "max", "max": "max"}
AGY_MODEL_EFFORT = re.compile(r"-(?:none|low|medium|high|xhigh|max)$")
AGY_GATE_DIR = "agy-gate"          # the run's folder that holds the board's hook for agy (.agents/hooks.json)
# How agy starts the board's check: like Pi's gate, Python runs the runtime copy of pi_gate.py only when its sha256 is
# the one the board started with; a changed copy denies the call. agy reads the hook's command as one command line, so
# the code holds no double quotes, and the reason no apostrophe.
LAUNCH_AGY_GATE = _CHECKED.replace("ON_CHANGE", "sys.stdout.write(json.dumps({'decision':'deny','reason':" + repr(
    "The check of the board was changed on disk since this run started: the step was not run. Name it under NEEDS YOU.")
    + "})),sys.exit(0)")


def agy_gate(tid: str, run_id: str) -> str:
    """Write the run's hook file for agy and return its folder. agy loads hooks from every folder of its workspace
    (.agents/hooks.json): the board hands this folder over with --add-dir, so nothing is written into the thread's own
    project. Every tool call goes to pi_gate.py (its agy form), which reads its rules from BOARD_PI_GATE (pi_gate())."""
    folder, _ = runtime()
    gate = config.DATA / "runs" / f"{tid}-{run_id}" / AGY_GATE_DIR
    (gate / ".agents").mkdir(parents=True, exist_ok=True)
    cmd = (f'"{sys.executable}" {" ".join(PY_FLAGS)} -c "{LAUNCH_AGY_GATE}" "{folder / "pi_gate.py"}" '
           f'{runtime_sha("pi_gate.py")} --agy')
    hooks = {"board": {"PreToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": cmd,
                                                                  "timeout": CARD_LIMIT_MS // 1000}]}]}}
    (gate / ".agents" / "hooks.json").write_text(json.dumps(hooks, indent=1), encoding="utf-8")
    return str(gate)


# Codex's hook the same way (PowerShell runs the command; the code holds no double quote and the reason no apostrophe):
# a changed copy denies the call. Codex reads nothing from a hook that prints nothing, so this prints the deny.
LAUNCH_CODEX_GATE = _CHECKED.replace("ON_CHANGE", "sys.stdout.write(json.dumps({'hookSpecificOutput':{'hookEventName':'PreToolUse',"
                                     "'permissionDecision':'deny','permissionDecisionReason':" + repr(
    "The check of the board was changed on disk since this run started: the step was not run. Name it under NEEDS YOU.")
    + "}})),sys.exit(0)")
CODEX_ALIVE = "codex-gate-alive"           # the file the check touches at every call (pi_gate.CODEX_ALIVE)
CODEX_EXPECTED = "codex-gate-expected"     # the run's folder has it when the run was started with the check


def codex_gate(tid: str, run_id: str) -> dict[str, Any]:
    """What a Codex run needs for the board's command check: {"args": the options for `codex exec` and `codex app-server`,
    "env": the rules (BOARD_PI_GATE, as for Pi), "alive": the file the check touches at every call}. Codex's own hook
    (hooks.PreToolUse, given with -c for this run only, never saved) starts pi_gate.py with --codex before every shell
    command and every patch: the same command check and file checks as Pi's and Antigravity's, and a step someone else
    decides goes to the board through the permission bridge. The hook can only say no, so the check asks for itself.
    --dangerously-bypass-hook-trust: Codex runs only hooks it was told to trust, and this one is the board's own, named
    by the command line; features.hooks is set because the user's own config may switch hooks off."""
    folder, _ = runtime()
    run_folder = config.DATA / "runs" / f"{tid}-{run_id}"
    run_folder.mkdir(parents=True, exist_ok=True)
    (run_folder / CODEX_EXPECTED).write_text("1", encoding="utf-8")      # the board watches this run for the check's sign of life
    cmd = (f'"{sys.executable}" {" ".join(PY_FLAGS)} -c "{LAUNCH_CODEX_GATE}" "{folder / "pi_gate.py"}" '
           f'{runtime_sha("pi_gate.py")} --codex')
    if os.name == "nt":
        cmd = "& " + cmd                       # Codex starts a hook's command in PowerShell there
    hook = f"hooks.PreToolUse=[{{hooks=[{{type=\"command\",command={json.dumps(cmd)},timeout={CARD_LIMIT_MS // 1000}}}]}}]"
    return {"args": ["-c", "features.hooks=true", "--dangerously-bypass-hook-trust", "-c", hook],
            "env": pi_gate(tid, run_id), "alive": str(config.DATA / "runs" / f"{tid}-{run_id}" / CODEX_ALIVE)}


def agy_args(tid, t, run_id):
    """An Antigravity agent run on the board, driven by steer_runner.py: agy in print mode with stream-json in and out
    (one user line per message, one result per turn), the thread's conversation (agy_sid) resumed, and the board's gate
    as a hook on every tool call. No --dangerously-skip-permissions: the gate approves what the user's policy allows.
    The board's rules go with the message (agy has no system-prompt flag); the message goes on stdin, never here."""
    agy = config.agy_command()
    if not agy:
        raise RuntimeError("agy (the Antigravity CLI) was not found: install it, or set BOARD_AGY to agy.exe")
    args = [agy, "--input-format", "stream-json", "--output-format", "stream-json", "--disable-slash-commands",
            "--add-dir", agy_gate(tid, run_id)]
    if t.get("agy_sid"):
        args += ["--conversation", t["agy_sid"]]
    model = config.agy_model(t)
    if model:
        args += ["--model", model]
    if not AGY_MODEL_EFFORT.search(model):
        # a slug that ends in its effort ("gemini-4-hydrogen-low") takes no --effort: agy refuses the two together
        args += ["--effort", AGY_EFFORT.get(str(t.get("effort") or "high"), "high")]
    if thread_mode(t) == "plan" or (t.get("kind") == "probe" and not t.get("probeScratch")):
        args += ["--mode", "plan"]                         # it only reads and plans
    else:
        dirs = git_dirs(str(t.get("cwd") or ""))
        if dirs:
            # agy's terminal sandbox (when the user turned it on) keeps commands out of .git, so a thread could not
            # commit (agy 1.5.30, 12 Dec). This run, and only this run, may write the git folders of its own folder:
            # a session setting, never saved to the user's agy settings; the sandbox stays on for everything else.
            # Never the parts of them that make git run a program (hooks, and config: core.hooksPath, aliases,
            # fsmonitor): agy's deny wins over its allow (a real run: commit worked, both writes "Access denied")
            rules = {"permissions": {"allow": [f"write_file({d})" for d in dirs],
                                     "deny": [f"write_file({d}/{part})" for d in dirs for part in GIT_RUNS_PROGRAMS]}}
            args += ["--settings", json.dumps(rules)]
    return [*args, "-p="]           # print mode, the prompt on stdin ("-p" alone would take the next flag as its prompt)


GIT_RUNS_PROGRAMS = ("hooks", "config", "config.worktree")   # in a git folder: what makes git run a program


def git_dirs(cwd: str) -> list[str]:
    """The git folders a thread's folder commits into: its own (.git, or .git/worktrees/<name> for a worktree) and the
    repository's shared one, as absolute paths with forward slashes; [] when the folder is no git repository."""
    if not cwd or not pathlib.Path(cwd).is_dir():
        return []
    try:
        r = subprocess.run(["git", "-C", cwd, *config.GIT_SAFE, "rev-parse", "--absolute-git-dir", "--git-common-dir"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20)
    except (OSError, subprocess.SubprocessError):
        return []
    lines = [x.strip() for x in r.stdout.splitlines() if x.strip()] if r.returncode == 0 else []
    out: list[str] = []
    for x in lines[:2]:
        p = pathlib.Path(x) if pathlib.Path(x).is_absolute() else pathlib.Path(cwd) / x
        s = str(p.resolve()).replace("\\", "/")
        if s not in out:
            out.append(s)
    return out


def agy_transcript(sid):
    """agy's full log of a conversation (~/.gemini/antigravity-cli/brain/<id>/.system_generated/logs/), or ''."""
    if not sid or not re.fullmatch(r"[0-9a-fA-F-]{8,64}", sid):
        return ""
    p = (pathlib.Path.home() / ".gemini" / "antigravity-cli" / "brain" / sid / ".system_generated" / "logs"
         / "transcript_full.jsonl")
    return str(p) if p.is_file() else ""


def history_logs(t, but: str = "") -> list[str]:
    """The full logs of the agents that worked on the thread before (every engine but `but`), the ones that exist."""
    logs = {"claude": claude_transcript(t.get("ccid")), "codex": codex_session_file(t.get("codex_sid")),
            "antigravity": agy_transcript(t.get("agy_sid"))}
    return [v for k, v in logs.items() if v and k != but]


def takeover(tid, t, engine):
    """First run on `engine` of a thread another agent worked on: what it is, where it stands, where the history is."""
    last = next((m for m in reversed(store.state["messages"]) if m["thread"] == tid and m.get("answer") and not m.get("review")), None)
    parts = [f"You are taking over board thread {tid}: {t.get('title', '')}. Another agent worked on it until now;",
             "you continue the same work. Don't redo or undo what it did: check the files first.",
             "ORIGINAL TASK (the thread's first message):\n" + (status.first_task(tid) or "(none recorded)"),
             f"Where: {t.get('where') or t.get('cwd', '')}",
             f"Done so far: {t.get('done') or ''}", f"Left: {t.get('left') or ''}",
             f"Open question for the user: {t.get('needs') or 'none'}"]
    if last:
        parts.append("Its last answer:\n" + last["answer"][-4000:])
    for log in history_logs(t, but=engine):
        parts.append(f"The agent's full history is in {log} (JSONL). Read its last part before acting.")
    return "\n".join(parts)


def pi_handover(tid, t):
    """First Pi run of a thread a Claude, Codex or Antigravity agent worked on."""
    return takeover(tid, t, "pi")


def agy_handover(tid, t):
    """First Antigravity run of a thread a Claude, Codex or Pi agent worked on."""
    return takeover(tid, t, "antigravity")


def codex_session_file(sid):
    """The Codex rollout log for a session id (~/.codex/sessions/YYYY/MM/DD/rollout-…-<sid>.jsonl), or ''."""
    if not sid or not re.fullmatch(r"[0-9a-fA-F-]{8,64}", sid):
        return ""
    hits = sorted((pathlib.Path.home() / ".codex" / "sessions").glob(f"**/*{sid}*.jsonl"))
    return str(hits[-1]) if hits else ""


def claude_handover(tid, t):
    """First Claude run of a thread a Codex, Pi or Antigravity agent worked on."""
    return takeover(tid, t, "claude")


def skill_refs(t, text):
    """Skills named in a message with /name or $name, as Codex skill inputs ({name, path}). Never fails a send."""
    if "/" not in (text or "") and "$" not in (text or ""):
        return []
    try:
        return config.skills.find_refs(text, config.skills.list_skills(find_codex(), t.get("cwd") or str(config.HERE)))
    except Exception:
        return []
