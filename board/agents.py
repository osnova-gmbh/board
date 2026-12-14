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
from .engines import gate as launcher
from . import config, engines, grants, permissions, policy, prompts, status, store

CARD_LIMIT_MS = 7 * 24 * 3600 * 1000       # Claude Code's own limits for one question to the bridge: a week

# The code an agent run starts by itself: the command hook (with the policy it loads) and the permission bridge. Runs
# start them from a copy the board makes when it starts, never from the working folder: agents may edit the board's
# code, and their change takes effect when the user restarts the board, like every other change to it.
# board/ghcalls.py is there because policy.py loads it by its path (merge check), the one board file it uses.
RUNTIME_FILES = ("policy_hook.py", "perm_mcp.py", "board/policy.py", "board/ghcalls.py", "pi_gate.py", "pi_gate.ts")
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
_CHECKED = launcher.CHECKED
LAUNCH = launcher.CLAUDE
# the permission bridge the same way (an MCP server's args are passed without a shell): a changed copy doesn't start,
# so the run's permission questions get no answer from it and are refused
LAUNCH_BRIDGE = _CHECKED.replace("ON_CHANGE", "sys.exit(1)")
# Pi's gate the same way: a changed copy blocks the tool call it was asked about (pi_gate.ts reads the answer)
LAUNCH_GATE = launcher.PI
# seconds Claude Code waits for the command hook. The hook answers ask by itself before that (policy_hook.DEADLINE);
# a hook that still has no answer then (it did not start, hangs or was killed) blocks the command ("onFailure":
# "block"), as does one that exits 2: a failed check never lets a command through on the agent's own mode
HOOK_TIMEOUT = 30
# -S: no site-packages either (their .pth files run code at start); the hook and the bridge need the standard library only
PY_FLAGS = ["-I", "-S"]


def runtime_sha(name: str) -> str:
    """sha256 of one runtime file as the board read it at its start."""
    runtime()
    return str(_runtime["sha"][name])


def edit_rules(never: bool = True) -> dict[str, list[str]]:
    """Claude's own permission rules for the board's files. Its rights files get a question (the user allows a meant
    change on its card); the board's live data (state, cards, the runtime copy) is never edited by an agent, which may
    still read it. The board's code stays free to edit. never: the user's never-touch paths (policy.json) as deny rules too
    (Edit, and Read where the list says so); Pi's gate holds them on its own (pi_gate()) and asks for them off."""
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
            (config.DATA, "/mcp-*.json"), (config.DATA / "runs", "/**"),
            (config.DATA / "archive-messages", "/**")]     # finished threads' messages (store.archive_dir)
    deny = [rule(p, tail) for p, tail in live]
    if never:
        deny += policy.never_claude_rules(policy.load()["never_touch"])
    return {"ask": [rule(p) for p in rights], "deny": deny}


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


AGENTS_DEFAULT = "codex"               # the "agents" setting when board-settings.json names none


def agents_setting() -> str:
    """board-settings.json "agents": "codex" (default), "claude", "pi" or "antigravity"."""
    try:
        v = json.loads(config.settings_text()).get("agents")
    except Exception:
        v = None
    return v if v in ("claude", *WORK_ONLY) else AGENTS_DEFAULT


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
        return engines.get("pi").missing()
    if engine == "antigravity":
        return engines.get("antigravity").missing()
    if engine == "codex":
        return engines.get("codex").missing()
    return engines.get("claude").missing()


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


WINDOWSAPPS = pathlib.Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "WindowsApps"
CODEX_APP_EXE = pathlib.Path("app") / "resources" / "codex.exe"


def _version_key(name: str) -> tuple[int, ...]:
    m = re.match(r"OpenAI\.Codex_(\d+(?:\.\d+)*)_", name)
    return tuple(int(x) for x in m.group(1).split(".")) if m else ()


def codex_app_exe() -> str:
    """The Codex desktop app's own codex.exe ('' when not found): the newest OpenAI.Codex_* folder of WindowsApps (its
    name changes with every app update), else where Windows says the package lives (that folder often can't be listed)."""
    try:
        for d in sorted((p for p in WINDOWSAPPS.glob("OpenAI.Codex_*") if _version_key(p.name)),
                        key=lambda p: _version_key(p.name), reverse=True):
            if (d / CODEX_APP_EXE).is_file():
                return str(d / CODEX_APP_EXE)
    except OSError:
        pass
    try:
        loc = subprocess.run(["powershell", "-NoProfile", "-Command", "(Get-AppxPackage -Name OpenAI.Codex).InstallLocation"],
                             capture_output=True, text=True, timeout=20,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.strip().splitlines()
        exe = pathlib.Path(loc[-1]) / CODEX_APP_EXE if loc else None
        if exe and exe.is_file():
            return str(exe)
    except Exception:
        pass
    return ""


def _npm_native(shim_dir: pathlib.Path) -> str:
    """The native codex.exe inside an npm install of @openai/codex whose shim (codex.cmd) is in shim_dir ('' when none)."""
    pkg = shim_dir / "node_modules" / "@openai" / "codex" / "node_modules" / "@openai" / "codex-win32-x64"
    try:
        return next((str(h) for h in sorted(pkg.rglob("codex.exe")) if h.is_file()), "")
    except OSError:
        return ""


def _as_exe(path: str) -> str:
    """A codex program the board can start: an .exe as it is, an npm shim (codex.cmd) as the native .exe next to it."""
    if not path:
        return ""
    p = pathlib.Path(path)
    if p.suffix.lower() in (".cmd", ".bat", ".ps1", ""):
        native = _npm_native(p.parent)
        return native or (path if p.suffix.lower() == ".exe" else "")
    return path


def codex_candidates() -> list[str]:
    """Every codex program this PC has that the board can start, in the old order of preference: the desktop app's, the
    npm global install's, the one in %APPDATA%\\npm, the one on PATH."""
    found: list[str] = [codex_app_exe()]
    npm = shutil.which("npm")
    if npm:
        try:
            out = subprocess.run([npm, "prefix", "-g"], capture_output=True, text=True, timeout=20,
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.strip()
            if out:
                found.append(_as_exe(str(pathlib.Path(out) / "codex.cmd")))
        except (OSError, subprocess.TimeoutExpired):
            pass
    if os.environ.get("APPDATA"):
        found.append(_as_exe(str(pathlib.Path(os.environ["APPDATA"]) / "npm" / "codex.cmd")))
    found.append(_as_exe(shutil.which(CODEX_PROGRAM) or ""))
    out_list: list[str] = []
    for f in found:
        if f and f not in out_list and pathlib.Path(f).is_file():
            out_list.append(f)
    return out_list


_VERSIONS: dict[tuple[str, float], tuple[int, ...] | None] = {}
CODEX_VERSION = re.compile(r"codex-cli\s+(\d+)\.(\d+)\.(\d+)(-[0-9A-Za-z.-]+)?")


def codex_version(exe: str) -> tuple[int, int, int, int] | None:
    """(major, minor, patch, 1 for a release / 0 for a pre-release) from `exe --version`; None when it can't say.
    Kept until the file changes."""
    try:
        key = (exe, pathlib.Path(exe).stat().st_mtime)
    except OSError:
        return None
    if key not in _VERSIONS:
        ver = None
        try:
            out = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=15, stdin=subprocess.DEVNULL,
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
            m = CODEX_VERSION.search(out or "")
            if m:
                ver = (int(m.group(1)), int(m.group(2)), int(m.group(3)), 0 if m.group(4) else 1)
        except (OSError, subprocess.TimeoutExpired):
            pass
        _VERSIONS[key] = ver
    return _VERSIONS[key]  # type: ignore[return-value]


def newest_codex() -> str:
    """The newest of this PC's codex programs (a pre-release ranks below its release); the old order breaks a tie and
    decides alone when no version can be read ('' when there is none)."""
    cands = codex_candidates()
    best, best_v = "", None
    for c in cands:
        v = codex_version(c)
        if v and (best_v is None or v > best_v):
            best, best_v = c, v
    return best or (cands[0] if cands else "")


def find_codex():
    """The newest codex program on this PC (newest_codex): the desktop app's bundled CLI can be older than the npm one
    (Codex models need a minimum version). Kept for CODEX_KEEP_SECS."""
    global _CODEX, _CODEX_AT
    if _CODEX and time.time() - _CODEX_AT < CODEX_KEEP_SECS:
        return _CODEX
    exe = newest_codex()
    if exe:
        _CODEX, _CODEX_AT = exe, time.time()
        return _CODEX
    return shutil.which(CODEX_PROGRAM) or CODEX_PROGRAM


CODEX_PROGRAM = "codex"
CODEX_KEEP_SECS = 600
_CODEX_AT = 0.0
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


HOOK_ON_FAILURE_FROM = (2, 1, 295)     # first Claude Code with "onFailure" on command hooks (its hooks documentation)
VERSION_TTL = 3600                      # seconds a version read stands: a CLI upgraded while the board runs is seen within the hour
_version: dict[str, tuple[float, tuple[int, ...] | None]] = {}


def claude_version() -> tuple[int, ...] | None:
    """The installed Claude Code's version as a tuple, or None where it can't be read. Asked again after VERSION_TTL."""
    exe = config.CLAUDE
    if exe not in _version or time.time() - _version[exe][0] > VERSION_TTL:
        try:
            out = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=20,
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
            m = re.search(r"(\d+)\.(\d+)\.(\d+)", out)
            _version[exe] = (time.time(), tuple(int(x) for x in m.groups()) if m else None)
        except Exception:      # a version that can't be read never stops a run: the field is left out
            _version[exe] = (time.time(), None)
    return _version[exe][1]


def hook_fails_closed() -> bool:
    """The installed Claude Code knows "onFailure" on command hooks. Where it can't be told (no version), the field is
    left out: an older CLI would not block on a failed hook anyway, and today's settings stay as they are."""
    v = claude_version()
    return v is not None and v >= HOOK_ON_FAILURE_FROM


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
                        *(["--board-thread", tid, "--board-run", run] if tid and run else [])],
               "timeout": HOOK_TIMEOUT,
               # a hook that times out or crashes blocks the command instead of letting it through (Claude Code 2.1.295 on)
               **({"onFailure": "block"} if hook_fails_closed() else {})}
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


def codex_read_only(t) -> bool:
    """Codex has no per-path deny: a thread whose folder holds a path of the user's never-touch list (policy.json) runs
    read-only, whatever else its mode says."""
    return read_only(t) or bool(policy.never_folder_holds(policy.load()["never_touch"], str(t.get("cwd") or "")))


CODEX_READ_ONLY = ["-c", "sandbox_mode=read-only"]     # Codex's own sandbox: no writes, no network, on every run


def codex_exec_args(t, model: str, text: str, gate: list[str] | None = None) -> list[str]:
    """`codex exec` for a thread's run. The board is the one decider of what a step may do, so Codex's own layers are
    set to ask nothing and overrule nothing: approval_policy=never (no approval question, and no reviewer model deciding
    one), the sandbox the board picks (read-only for a read-only thread, also when it resumes, and without extra writable
    folders: moved to Codex (continuity) it must stay read-only; workspace-write otherwise), and --ignore-rules (a user's
    own execpolicy .rules never loosen or tighten what the board decided). What needs more than the sandbox gives fails
    inside it: `codex exec` cannot ask anybody, and a thread that is steerable runs through codex_runner.py instead, which
    answers such a request through the board's check.
    gate: the board's command check for the run (codex_gate()["args"]); every run of a thread has it."""
    ro = codex_read_only(t)
    args = [find_codex(), "exec"] + (["resume", t["codex_sid"]] if t.get("codex_sid") else [])
    args += ["--json", *(["-m", model] if model else []),
             "-c", f"model_reasoning_effort={codex_effort(thread_codex_effort(t, model))}", "-c", f"service_tier={tier_of(t)}",
             "--skip-git-repo-check", *(gate or []), "-c", "approval_policy=never", "--ignore-rules",
             *(CODEX_READ_ONLY if ro else ["-c", "sandbox_mode=workspace-write"])]
    if not t.get("codex_sid"):
        args += ["-s", "read-only" if ro else "workspace-write", "-C", t["cwd"]]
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


def default_effort(tid: str, t: dict[str, Any]) -> str:
    """A run's effort when its thread names none: the Settings page's (board-settings.json "effort": "orch" for the
    orchestrator, "work" for every other thread), else high."""
    return config.per_kind("effort", "orch" if tid == "ORCH" else "work", "high")


def thread_codex_effort(t: dict[str, Any], model: str = "") -> Any:
    """The effort of a Codex run: codex_effort_large when the model is the one chosen by the work's size for Opus-style
    work, else the thread's own."""
    pick_model, pick_effort = config.codex_pick(t)
    if pick_effort and model == pick_model:
        return pick_effort
    return t.get("effort") or default_effort('', t)


def codex_effort(effort: Any) -> str:
    """An effort as codex model_reasoning_effort takes it (max is Claude's word for Codex's xhigh)."""
    e = str(effort or "").strip().lower()
    return {"max": "xhigh", "ultra": "xhigh"}.get(e, e) or "high"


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
        return claude_spelled(config.per_kind("models", "orch", "")) or CLAUDE_OPUS
    own = claude_spelled(config.own_model(t, "claude"))      # never another engine's model name
    if own:
        return own
    if t.get("kind") in ("review", "probe") or config.setting("claude_routing", True) is False:
        return CLAUDE_OPUS
    size = str(t.get("size") or "").strip().lower()
    if size not in CLAUDE_ROUTES:
        return CLAUDE_OPUS
    return claude_spelled(config.per_kind("models", size, "")) or CLAUDE_ROUTES[size]   # the Settings page may change it


def opus_style(tid: str, t: dict[str, Any]) -> bool:
    """Work that Claude routing puts on Opus (the orchestrator, reviews, large and hierarchical threads): what Codex
    takes its large model for (config.codex_pick)."""
    m = "opus" if tid == "ORCH" else claude_route(tid, t)
    return not re.search(r"sonnet|haiku", m)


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


def claude_args(tid, t, text, run_id, resume=True, fork_from=""):
    """A Claude agent run on the board: its conversation, permission cards through the board, the board's rules.
    The message (text) is NOT in the arguments: the caller gives it on stdin (runs.spawn), so no message can turn into
    options, and no other program sees it in the process list.
    fork_from: the id of a saved conversation to start from as a COPY (--resume <id> --fork-session): the run has its
    whole history, and what it adds never lands in the original (the orchestrator's intake runs, board/intake.py)."""
    with store.lock:
        go_aheads = grants.describe(t)                 # what holds for this run: told to Claude's own safety check
    args = [config.CLAUDE, "-p", "--settings", claude_settings(cwd=str(t.get("cwd") or ""), tid=str(tid), run=str(run_id),
                                                               go_aheads=go_aheads)]
    if resume and not fork_from and t.get("ccid") and not claude_transcript(t["ccid"]):
        # its conversation was never saved (older review runs) or is gone: resuming it ends the run at once, every time;
        # the run starts a fresh one instead, and the old id stays on record
        with store.lock:
            t.setdefault("oldCcids", []).append(t["ccid"])
            t["ccid"] = ""
    if fork_from:
        args += ["--resume", fork_from, "--fork-session"]
    elif resume and t.get("ccid"):
        args += ["--resume", t["ccid"]]          # no conversation yet: the first run starts one
    args += ["--model", claude_model(tid, t), "--effort", claude_effort(t.get("effort") or default_effort(tid, t))]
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
    edits = edit_rules(never=False)

    def path(rule: str) -> str:                 # "Edit(//c/x/y)" -> "c:/x/y"; "Edit(///home/x)" -> "/home/x"
        s = rule[rule.index("(") + 1:-1]
        s = s[1:] if s.startswith("//") else s
        m = re.match(r"^/([a-z])/(.*)$", s)
        return f"{m.group(1)}:/{m.group(2)}" if m and os.name == "nt" else s
    rules = {"home": str(config.HERE), "port": config.PORT, "data": str(config.DATA), "expect": policy_sha,
             "thread": tid, "run": run_id, "card_wait": os.environ.get("BOARD_CARD_WAIT", ""),
             "ask_edit": [path(r) for r in edits["ask"]],
             "deny_edit": [path(r) for r in edits["deny"]],            # patterns: a file, folder/**, folder/mcp-*.json
             "never_touch": policy.never_gate_rules(policy.load()["never_touch"]),   # the user's list: writes, reads where it says
             "ask_read": [r[r.index("(") + 1:-1] for r in permissions.ASK_RULES],
             "sha": {n: runtime_sha(n) for n in ("policy_hook.py", "perm_mcp.py")}}
    argv = [sys.executable, *PY_FLAGS, "-c", LAUNCH_GATE, str(folder / "pi_gate.py"), runtime_sha("pi_gate.py")]
    return {"BOARD_PI_GATE": json.dumps({"argv": argv, "rules": rules})}


# Codex's hook the same way (PowerShell runs the command; the code holds no double quote and the reason no apostrophe):
# a changed copy denies the call. Codex reads nothing from a hook that prints nothing, so this prints the deny.
LAUNCH_CODEX_GATE = launcher.CODEX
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


def history_logs(t, but: str = "") -> list[str]:
    """The full logs of the agents that worked on the thread before (every engine but `but`), the ones that exist."""
    logs = {"claude": claude_transcript(t.get("ccid")), "codex": codex_session_file(t.get("codex_sid")),
            "antigravity": engines.get("antigravity").transcript(t.get("agy_sid"))}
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


def codex_session_file(sid):
    """The Codex rollout log for a session id (~/.codex/sessions/YYYY/MM/DD/rollout-…-<sid>.jsonl), or ''."""
    if not sid or not re.fullmatch(r"[0-9a-fA-F-]{8,64}", sid):
        return ""
    hits = sorted((pathlib.Path.home() / ".codex" / "sessions").glob(f"**/*{sid}*.jsonl"))
    return str(hits[-1]) if hits else ""


def skill_refs(t, text):
    """Skills named in a message with /name or $name, as Codex skill inputs ({name, path}). Never fails a send."""
    if "/" not in (text or "") and "$" not in (text or ""):
        return []
    try:
        return config.skills.find_refs(text, config.skills.list_skills(find_codex(), t.get("cwd") or str(config.HERE)))
    except Exception:
        return []
