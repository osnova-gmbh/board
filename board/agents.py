"""Which agent CLI runs, with which arguments: Claude, Codex, Pi and Antigravity command lines, handovers between them,
skill links."""
import logging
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
from .engines import codex_paths, gate as launcher
from . import capabilities, engines, permissions, policy, prompts, status, store
from .core import config

HOOK_TIMEOUT = 30
CARD_LIMIT_MS = 7 * 24 * 3600 * 1000       # Claude Code's own limits for one question to the bridge: a week

# The code an agent run starts by itself: the command hook (with the policy it loads) and the permission bridge. Runs
# start them from a copy the board makes when it starts, never from the working folder: agents may edit the board's
# code, and their change takes effect when the user restarts the board, like every other change to it.
# board/ghcalls.py is there because policy.py loads it by its path (merge check), the one board file it uses.
# The copy keeps each file's place in the repository (board/gates/, board/), so the gates find each other and the policy
# by the same relative paths in both.
HOOK, BRIDGE, GATE, GATE_TS = "board/gates/policy_hook.py", "board/gates/perm_mcp.py", "board/gates/pi_gate.py", "board/gates/pi_gate.ts"
# The adapter file in deploy/vps is there because policy.py reads the provider CLI's name from it (the only place that names it).
_ADAPTER_DIR = config.asset_dir("deploy/vps", base=config.HERE)
ADAPTER_FILES = tuple(sorted(f"deploy/vps/{p.name}" for p in _ADAPTER_DIR.glob("*.py")
                             if re.search(r'^CLI = "', p.read_text(encoding="utf-8"), re.M))) if _ADAPTER_DIR.is_dir() else ()
RUNTIME_FILES = (HOOK, BRIDGE, "board/policy.py", "board/ghcalls.py", GATE, GATE_TS, *ADAPTER_FILES)
_runtime: dict[str, Any] = {}
_runtime_lock = threading.Lock()


def _read_runtime_file(name: str) -> bytes:
    direct = config.HERE / name
    if direct.is_file():
        return direct.read_bytes()
    return config.read_asset_bytes(name, base=config.HERE)


def runtime() -> tuple[pathlib.Path, str]:
    """(the copy's folder, sha256 of its board/policy.py). The code is read once per board process; every call (every
    run's start) checks the copy against it and writes back any file that was changed since."""
    with _runtime_lock:
        if not _runtime:
            raw = {name: _read_runtime_file(name) for name in RUNTIME_FILES}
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
    raw_rights = [
        policy.POLICY_FILE,
        config.AUTHORITY_FILE,
        config.SETTINGS_FILE,
        config.HERE / "policy.json",
        config.HERE / "authority.md",
        config.HERE / "board-settings.json",
    ]
    pfile = os.environ.get("BOARD_POLICY") or ""
    if pfile and pfile not in policy.PRESETS:
        raw_rights.append(pathlib.Path(pfile))
    rights: list[pathlib.Path] = []
    seen_rights: set[str] = set()
    for rp in raw_rights:
        key = rule(rp)
        if key not in seen_rights:
            seen_rights.add(key)
            rights.append(rp)
    live = [(config.DATA / name, "") for name in ("board.db", "board.db-wal", "board.db-shm", "state.pre-sqlite.json")]
    live += [(config.STATE_FILE, ""), (config.DATA / "runtime", "/**"), (config.PENDING, "/**"), (config.DECISIONS, "/**"),
            (config.DATA, "/mcp-*.json"), (config.DATA / "runs", "/**")]
    live += [(config.DATA, "/**"), (config.HERE / ".git", "/config"), (config.HERE / ".git", "/hooks/**")]
    deny = [rule(p, tail) for p, tail in live]
    # Claude can work in any repository. Pi also checks these paths itself (GIT_PROGRAMS).
    deny += ["Edit(//**/.git/config)", "Edit(//**/.git/hooks/**)"]
    if never:
        deny += policy.never_claude_rules(policy.load()["never_touch"])
    return {"ask": [rule(p) for p in rights], "deny": deny}


def mcp_config(tid, run_id, t=None):
    """The run's permission bridge (perm_mcp.py), as Claude Code's MCP settings. "timeout" sets both of Claude Code's
    limits for one call of this server far out: the hard one, and the one for a call that says nothing (30 minutes
    otherwise, after which the agent only hears that the tool hung). So the one clock on a card is the bridge's own,
    BOARD_CARD_WAIT, which is handed on as it is set for the board.
    t: the thread; given, its capability profile picks the servers besides the board's own (board/capabilities.py)."""
    env = {"BOARD_DIR": str(config.DATA), "BOARD_THREAD": tid, "BOARD_RUN": run_id, "BOARD_PORT": str(config.PORT)}
    env["BOARD_GIT_SAFE"] = " ".join(config.GIT_SAFE)
    if os.environ.get("BOARD_CARD_WAIT"):
        env["BOARD_CARD_WAIT"] = os.environ["BOARD_CARD_WAIT"]
    folder = runtime()[0]
    cfg = {"mcpServers": {"board": {"command": sys.executable,
                                    "args": [*PY_FLAGS, "-c", LAUNCH_BRIDGE, str(folder / BRIDGE), runtime_sha(BRIDGE)],
                                    "env": env, "timeout": CARD_LIMIT_MS}}}
    if capabilities.enforced(tid, t):
        cfg["mcpServers"] = capabilities.mcp_servers_for(capabilities.profile_of(t), cfg["mcpServers"])
    return json.dumps(cfg)          # given inline (--mcp-config takes JSON text): no file another program could swap


WORK_ONLY = engines.names(work=True, own_runs=False)   # engines that run work threads only: the board's own runs use Claude then (engines/caps.py)
OWN_RUNS = engines.names(work=True, own_runs=True)     # engines that may run the board's own runs (ORCH, decider, reviews, probes)
ENGINES = engines.names(work=True)                     # the agent CLIs a work thread can run on (engines/caps.py)
ENGINE_MODEL_MAX = 120


def fixture_enabled() -> bool:
    """True when the zero-cost fixture-agent benchmark engine is explicitly enabled."""
    from .engines import fixture_agent
    return fixture_agent.enabled()


def work_engines() -> tuple[str, ...]:
    return engines.names(work=True, include_synthetic=fixture_enabled())


def _own_run_engines() -> tuple[str, ...]:
    return engines.names(work=True, own_runs=True, include_synthetic=fixture_enabled())


def _continuity_own_order(kind: str = "") -> list[str]:
    """Own-run engines configured in continuity.order when continuity is active (not explicitly disabled)."""
    cont = config.setting("continuity", {})
    if not isinstance(cont, dict) or cont.get("enabled") is False:
        return []
    order = cont.get("order")
    if not isinstance(order, dict):
        return []
    allowed = _own_run_engines()
    kinds = (kind,) if kind else ("orch", "decider", "review", "probe")
    for k in kinds:
        items = order.get(k)
        if isinstance(items, list):
            found = [e for e in items if isinstance(e, str) and e in allowed]
            if found:
                return found
    return []


def orch_engines() -> list[str]:
    """The engines the settings let the orchestrator run on, best first: continuity.order.orch, else the "agents"
    engine, else any own-run order. [] when the settings name none (the orchestrator then stays where it is)."""
    cont = _continuity_own_order("orch")
    if cont:
        return cont
    explicit = config.settings().get("agents")
    if isinstance(explicit, str) and explicit in _own_run_engines():
        return [explicit]
    return _continuity_own_order()


def agents_setting() -> str:
    """board-settings.json "agents": an engine name (Codex by default), or "fixture-agent" when enabled."""
    v = config.settings().get("agents")
    return v if isinstance(v, str) and v in work_engines() else engines.CODEX


def agents_engine() -> str:
    """Which CLI the board's own runs use (decider, reviews, probes, the orchestrator): Codex by default,
    else Claude or Antigravity. Honors active continuity.order (orch first, or other own-run kinds when "agents" is unset or
    work-only) and "agents" when it supports own runs; falls back to Claude for work-only engines (Pi)."""
    cont_orch = _continuity_own_order("orch")
    if cont_orch:
        return cont_orch[0]
    explicit = config.settings().get("agents")
    if isinstance(explicit, str) and explicit in _own_run_engines():
        return explicit
    cont_any = _continuity_own_order()
    if cont_any:
        return cont_any[0]
    s = agents_setting()
    return s if engines.caps_of(s).own_runs else engines.CLAUDE


_DEFAULT_AGENTS_ENGINE = agents_engine


def own_engine(kind: str) -> str:
    """Engine for a specific board-owned run kind ("orch", "decider", "review", "probe"): respects active
    continuity.order[kind], falling back to agents_engine() (and honoring monkeypatched agents_engine in tests)."""
    if agents_engine is not _DEFAULT_AGENTS_ENGINE:
        return agents_engine()
    cont = _continuity_own_order(kind)
    if cont:
        return cont[0]
    return agents_engine()


def threads_engine() -> str:
    """Which CLI new work threads run on: the "agents" setting, Pi and Antigravity included. Existing threads keep
    their own engine."""
    return agents_setting()


def engine_missing(engine: str) -> str:
    """Why a thread can't run on this engine on this PC ('' when it can): its program isn't found, or is one the board
    won't start (a .cmd/.bat script)."""
    if engine in engines.CAPS and engines.caps_of(engine).work:
        return str(engines.get(engine).missing())
    return str(engines.get(engines.CLAUDE).missing())


def pick_engine(engine: Any, model: Any = None) -> tuple[str, str, str]:
    """(engine, model, why not) for a new thread or an engine change. A missing engine is the board's default for
    new threads (not checked here, as before); anything outside known work engines is refused, and so is a
    chosen engine this PC can't run. The model is the engine's own ("provider/id" for Pi, a Codex model name, an
    Antigravity slug, for Claude opus, sonnet, opusplan or a claude-... name)."""
    eng = threads_engine() if engine in (None, "") else str(engine).strip().lower()
    allowed = engines.names(work=True, include_synthetic=True)
    if eng not in allowed:
        return "", "", f"engine must be one of {', '.join(work_engines())} (got {str(engine)[:40]!r})"
    m = "" if model is None else " ".join(str(model).split())
    if m and eng == engines.CLAUDE:
        # its default follows the work's size (claude_route): a model given here overrides that for this thread
        c = claude_spelled(m)
        if not c:
            return "", "", "a Claude thread's model is opus, sonnet, haiku, fable, opusplan (Opus plans, Sonnet executes) or a claude-... name"
        m = c
    if len(m) > ENGINE_MODEL_MAX or (m and not re.fullmatch(r"[A-Za-z0-9._:/@+-]+", m)):
        return "", "", "model must be one name like provider/model-id (letters, digits, . _ : / @ + -)"
    offered = config.codex_catalog() if m and eng == engines.CODEX else []
    if offered and m not in offered:
        # Codex would start and fail at once ("not supported when using Codex with a ChatGPT account")
        return "", "", f"Codex on this PC doesn't offer {m} to its account: pick one of {', '.join(offered)}"
    why = engine_missing(eng) if engine not in (None, "") else ""     # the default is run as before: its start reports a missing program
    if why:
        return "", "", f"the {eng} engine isn't available on this PC: {why}"
    return eng, m, ""


SPEEDS = ("normal", "fast")
# Claude's fast mode (--settings "fastMode"): Claude Code runs it on these models only; any other runs at normal speed
CLAUDE_FAST_MODELS = ("claude-opus-5-5", "claude-fable-5-2")


def thread_speed(t: dict[str, Any]) -> str:
    """Brief speed wins, then legacy Codex tier, then local engine/global settings.
    Cloud runs never inherit speed settings; Claude's model support is checked by its engine.
    """
    speed = str(t.get("speed") or "").strip().lower()
    if speed in SPEEDS:
        return speed
    engine = t.get("engine") or engines.CLAUDE
    saved = str(t.get("tier") or "").strip().lower()
    if engine == engines.CODEX and saved:
        return "fast" if saved in ("ultrafast", "fast") else "normal"
    if not t.get("cloud") and engine in (engines.CODEX, engines.CLAUDE):
        settings = config.settings()
        keys = ("codex_speed", "default_speed") if engine == engines.CODEX else ("default_speed",)
        for key in keys:
            speed = str(settings.get(key) or "").strip().lower()
            if speed in SPEEDS:
                return speed
    return "normal"


def tier_of(t):
    """Codex's service_tier for the thread's run: ultrafast while it runs fast (thread_speed), '' (none sent) at
    normal speed. Which models take ultrafast is read from Codex's own model list (config.codex_tiers)."""
    if thread_speed(t) != "fast":
        return ""
    tiers = config.codex_tiers(str(config.codex_model(t) or ""))
    return "ultrafast" if tiers is None or "ultrafast" in tiers else "priority"


_SID: list[str] = []
_ELEVATED: list[bool] = []
_OWNER_ACCESS_CACHE: dict[tuple[str, str, bool], tuple[float, bool]] = {}
_owner_access_lock = threading.Lock()
OWNER_ACCESS_OK_TTL = 600.0
OWNER_ACCESS_FAIL_TTL = 60.0
_ACL_ACE = re.compile(r"([^\r\n:]+):((?:\([^()\r\n]+\))+)\s*$")
_ACL_DENY = re.compile(r"\((?:N|DENY)\)", re.I)
_ACL_MODIFY = re.compile(r"\((?:[^()]*,)?(?:F|M)(?:,[^()]*)?\)", re.I)
_ACL_BROAD_GROUP = re.compile(
    r"(?:^|[\s\\])(?:"
    r"Authenticated Users|Authentifizierte Benutzer|S-1-5-11|"
    r"Everyone|Jeder|S-1-1-0"
    r")$",
    re.I,
)
_ACL_ADMIN_GROUP = re.compile(
    r"(?:^|[\s\\])(?:"
    r"Administrators|Administratoren|S-1-5-32-544"
    r")$",
    re.I,
)


def _is_elevated_admin() -> bool:
    """True when the current Windows process holds an enabled Administrators group (not UAC deny-only)."""
    if sys.platform != "win32":
        return False
    if not _ELEVATED:
        try:
            import ctypes
            _ELEVATED.append(bool(ctypes.windll.shell32.IsUserAnAdmin()))  # type: ignore[attr-defined]
        except Exception:
            _ELEVATED.append(False)
    return _ELEVATED[0]


def _acl_grants_access(acl: str, sid: str, username: str, *, admin_enabled: bool | None = None) -> bool:
    """True when `icacls <folder>` output already grants this user effective modify/full access (directly, via
    Authenticated Users / Everyone, or via Administrators when elevated) without a matching deny ACE."""
    elevated = _is_elevated_admin() if admin_enabled is None else bool(admin_enabled)
    granted = False
    sid_re = re.compile(rf"(?:^|[\s\\*]){re.escape(sid)}$", re.I) if sid else None
    user_re = re.compile(rf"(?:^|[\s\\]){re.escape(username)}$", re.I) if username else None
    for raw in (acl or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        m = _ACL_ACE.search(line)
        if not m:
            continue
        principal, rights = m.group(1).strip(), m.group(2)
        is_user = bool((sid_re and sid_re.search(principal)) or (user_re and user_re.search(principal)))
        is_broad = bool(_ACL_BROAD_GROUP.search(principal))
        is_admin = bool(_ACL_ADMIN_GROUP.search(principal))
        if not (is_user or is_broad or is_admin):
            continue
        if _ACL_DENY.search(rights):
            # Under UAC, even an unelevated admin token keeps Administrators as USE_FOR_DENY_ONLY.
            return False
        tokens = {part.strip().upper() for grp in re.findall(r"\(([^)]+)\)", rights) for part in grp.split(",")}
        has_modify = bool(
            _ACL_MODIFY.search(rights) or "GA" in tokens
            or {"W", "R"} <= tokens or {"WD", "RD"} <= tokens or {"GW", "GR"} <= tokens
        )
        if (is_user or is_broad or (is_admin and elevated)) and has_modify:
            granted = True
    return granted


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


def owner_access(folder: str, *, sid: str = "", admin_enabled: bool | None = None) -> bool:
    """Codex runs its commands as a sandbox user (windows.sandbox = "elevated"): a file it makes belongs to that user,
    and in a folder whose access list names only OWNER RIGHTS (Python's temporary folders, 11 Dec) the board's own
    user can't even read it. Before a Codex run the folder gets this user's inheritable access only when the current
    user does not already have effective modify/full access (directly, via Authenticated Users / Everyone, or via
    Administrators when elevated), and checked folders are cached per (resolved_folder, sid, elevated) so launches
    never block on repeated icacls walks. True when the user has it now."""
    sid = sid or user_sid()
    if not sid or not folder:
        return True
    path = pathlib.Path(folder)
    if not path.is_dir():
        return True
    elevated = _is_elevated_admin() if admin_enabled is None else bool(admin_enabled)
    try:
        resolved = os.path.normcase(str(path.resolve()))
    except OSError:
        resolved = os.path.normcase(os.path.abspath(folder))
    key = (resolved, sid, elevated)
    now = time.monotonic()
    with _owner_access_lock:
        cached = _OWNER_ACCESS_CACHE.get(key)
        if cached is not None and now < cached[0]:
            return cached[1]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    ok = False
    try:
        acl = subprocess.run(["icacls", folder], capture_output=True, text=True, timeout=15, creationflags=flags).stdout
        name = os.environ.get("USERNAME", "")
        if _acl_grants_access(acl, sid, name, admin_enabled=elevated):
            ok = True
        else:
            r = subprocess.run(["icacls", folder, "/grant", f"*{sid}:(OI)(CI)(M)"], capture_output=True, text=True,
                               timeout=30, creationflags=flags)
            ok = r.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        ok = False
    ttl = OWNER_ACCESS_OK_TTL if ok else OWNER_ACCESS_FAIL_TTL
    with _owner_access_lock:
        _OWNER_ACCESS_CACHE[key] = (time.monotonic() + ttl, ok)
    return ok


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
    except (OSError, subprocess.SubprocessError) as error:
        logging.getLogger(__name__).debug("Codex desktop discovery unavailable (%s)", type(error).__name__)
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
    """Installed native Codex programs: desktop, standalone, npm, then PATH. Resolve junctions to their real bundles."""
    found: list[str] = [codex_app_exe(), codex_paths.standalone_exe()]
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
        f = codex_paths.resolve_executable(f)
        if f and f not in out_list:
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
    """The newest complete, launchable Codex bundle. Preserve discovery's fallback when no bundle can be validated."""
    cands = codex_candidates()
    ready = [c for c in cands if codex_paths.helpers_launchable(c)]
    cands = ready or cands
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


CODEX_PROGRAM = engines.CODEX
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
    for tr in history_logs(t, but=engines.CODEX):
        parts.append(f"Until now another agent worked on this thread. Its full history is in {tr} (JSONL). "
                     "Read its last part before acting, so you don't redo or undo work.")
    ledger = config.setting("ledger", "")
    if ledger and isinstance(ledger, str):
        parts.append(f"Ledger of all threads: {ledger}")
    return "\n".join(parts)


def claude_version() -> tuple[int, ...] | None:
    """The installed Claude Code's version (board/engines/claude.py)."""
    return engines.get(engines.CLAUDE).version()


def hook_fails_closed() -> bool:
    """The installed Claude Code knows "onFailure" on command hooks (board/engines/claude.py)."""
    return engines.get(engines.CLAUDE).hook_fails_closed()


def claude_settings(hook: bool = True, cwd: str = "", tid: str = "", run: str = "", go_aheads: list[dict[str, Any]] | None = None) -> str:
    """--settings for every Claude run the board starts (board/engines/claude.py)."""
    return engines.get(engines.CLAUDE).settings(hook=hook, cwd=cwd, tid=tid, run=run, go_aheads=go_aheads)


def thread_mode(t) -> str:
    """The thread's permission mode for the CLI: one of config.SETTING_MODES ("default" runs as "auto"), never more."""
    m = t.get("mode")
    if m not in config.SETTING_MODES or m == "default":
        return "auto"
    return m


def read_only(t) -> bool:
    """The thread only reads, whatever engine runs it: plan mode, or a probe in its parent's folder."""
    return thread_mode(t) == "plan" or t.get("kind") == "review" or (t.get("kind") == "probe" and not t.get("probeScratch")) \
        or t.get("capability_profile") == "review"      # the read-only capability profile (board/capabilities.py)


def codex_read_only(t) -> bool:
    """Codex has no per-path deny: a thread whose folder holds a path of the user's never-touch list (policy.json) runs
    read-only, whatever else its mode says."""
    return read_only(t) or bool(policy.never_folder_holds(policy.load()["never_touch"], str(t.get("cwd") or "")))


CODEX_READ_ONLY = ["-c", "sandbox_mode=read-only"]     # Codex's own sandbox: no writes, no network, on every run


def codex_exec_args(t, model: str, text: str, gate: list[str] | None = None) -> list[str]:
    """`codex exec` for a thread's run (board/engines/codex.py)."""
    return engines.get(engines.CODEX).exec_args(t, model, text, gate)


def system_file(tid, t, run_id, *, rules_only: bool = False) -> str:
    """The board's rules and the thread's own prompt, written to a file of the run's: Claude reads it with
    --append-system-prompt-file. On the command line they ended every orchestrator run at its start on 9 Dec (28,000
    characters of prompt, 33,400 in all: Windows takes 32,767, "The filename or extension is too long")."""
    extra = "" if rules_only else prompts.prompt_for(tid, t)
    folder = config.DATA / "runs" / f"{tid}-{run_id}"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "system-prompt.md"
    if not rules_only and plan_switch(tid, t):
        extra = (extra + "\n\n" if extra else "") + CLAUDE_PLAN_NOTE
    path.write_text(prompts.rules() + ("\n\n" + extra if extra else ""), encoding="utf-8")
    return str(path)


CLAUDE_OPUS, CLAUDE_SONNET, CLAUDE_HAIKU = "claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"
CLAUDE_ALIASES = {"opus": CLAUDE_OPUS, "sonnet": CLAUDE_SONNET, "haiku": CLAUDE_HAIKU, "fable": "claude-fable-5-2"}
CLAUDE_EFFORTS = ("low", "medium", "high", "xhigh", "max")      # what claude --effort takes
ULTRACODE = "ultracode"            # a brief's effort word: xhigh with ultracode on (thread_ultracode)
# The effort of a Claude work thread by the model it runs on, when its brief names none (the setting "effort".<family>
# wins: "opus", "sonnet", "haiku"). Reviews and the decider keep their own scaling (reviewgate.tier, the decider's own).
CLAUDE_MODEL_EFFORT = {"opus": "medium", "sonnet": "high", "haiku": "high"}


def default_effort(tid: str, t: dict[str, Any]) -> str:
    """A run's effort when its thread names none: the Settings page's (board-settings.json "effort": "orch" for the
    orchestrator, "work" for every other thread), else high."""
    return config.per_kind("effort", "orch" if tid == "ORCH" else "work", "high")


def triage_size(t: dict[str, Any]) -> str:
    """The thread's triage size as the routes name it ('' when it has none: an estimate is no triage size)."""
    size = str(t.get("size") or "").strip().lower()
    return {"normal": "medium", "complex": "hierarchical"}.get(size, size)


def model_family(model: str) -> str:
    """opus, sonnet or haiku for a Claude model name (opusplan starts on Opus); '' for any other."""
    m = str(model or "").lower()
    return "opus" if m == OPUS_PLANS else next((f for f in CLAUDE_MODEL_EFFORT if f in m), "")


def thread_ultracode(t: dict[str, Any]) -> bool:
    """The thread's brief asked for ultracode ("ultracode": true, or "effort": "ultracode"). Never on by size."""
    return t.get("ultracode") is True or str(t.get("effort") or "").strip().lower() == ULTRACODE


def thread_effort(tid: str, t: dict[str, Any]) -> str:
    """A Claude run's effort, as claude --effort takes it: the brief's own ("effort"; ultracode runs at xhigh), else
    the setting "effort".<family> of the model it runs on (opus, sonnet, haiku), else CLAUDE_MODEL_EFFORT; the
    orchestrator, reviews and probes take default_effort. Always one, so the run's command line and ledger row say it."""
    own = str(t.get("effort") or "").strip().lower()
    if thread_ultracode(t):             # ultracode needs xhigh: a brief's lower effort gives way to it
        return "max" if claude_effort(own) == "max" else "xhigh"
    if own:
        return claude_effort(own)
    family = model_family(claude_route(tid, t))
    if tid == "ORCH" or t.get("kind") in ("review", "probe") or not family:
        return claude_effort(default_effort(tid, t))
    return claude_effort(config.per_kind("effort", family, CLAUDE_MODEL_EFFORT[family]))


def thread_codex_effort(t: dict[str, Any], model: str = "") -> Any:
    """The effort of a Codex run: the brief's own (ultracode: "ultra", which the brief's check allowed only on a model
    that advertises it; "briefEffort" marks an effort a brief named, as older threads all carry a written "high"),
    else codex_effort_large when the model is the one chosen by the work's size for Opus-style work, else the
    thread's effort or the board's default (high)."""
    if thread_ultracode(t):
        return "ultra"
    if t.get("briefEffort") and t.get("effort"):
        return t["effort"]
    pick_model, pick_effort = config.codex_pick(t)
    if pick_effort and model == pick_model:
        return pick_effort
    return t.get("effort") or default_effort('', t)


CODEX_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")   # model_reasoning_effort


def codex_effort(effort: Any) -> str:
    """An effort as codex model_reasoning_effort takes it: passed through (today's models take max, most take ultra;
    the model clamps what it lacks), "high" for anything else."""
    e = str(effort or "").strip().lower()
    return e if e in CODEX_EFFORTS else "high"


def claude_effort(effort: Any) -> str:
    """The thread's effort as claude --effort takes it: always one, so the run (and its ledger row) says it."""
    e = str(effort or "").strip().lower()
    return e if e in CLAUDE_EFFORTS else {ULTRACODE: "xhigh", "ultra": "max", "minimal": "low", "none": "low", "off": "low"}.get(e, "high")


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
# small, medium; high: large; extra-high: hierarchical). Haiku is never forced: a brief names it ("model": "haiku")
# for really small work. Behind the setting "claude_routing" (false: Opus by default; a
# thread's own model still wins).
# A thread with no triage size (one the user made, a probe) and the orchestrator stay on Opus (claude_default).
CLAUDE_ROUTES = {"tiny": CLAUDE_SONNET, "small": CLAUDE_SONNET, "medium": CLAUDE_SONNET, "large": CLAUDE_OPUS, "hierarchical": CLAUDE_OPUS}
CLAUDE_PLAN_NOTE = ("(board: this run starts on Opus to plan and goes on on Sonnet from your first file edit. Before "
                    "that edit, write your plan as a message: the files, the steps, how you will test it, so the rest "
                    "of the work follows it.)")


def claude_spelled(m: Any) -> str:
    """A Claude model as the board passes it: opus, sonnet, haiku, fable spelled out, opusplan, a claude-... name; else ''."""
    m = " ".join(str(m or "").split()).lower()
    m = CLAUDE_ALIASES.get(m, m)
    return m if m == OPUS_PLANS or re.fullmatch(r"claude-[a-z0-9.-]{1,60}", m) else ""


def claude_default() -> str:
    """The Claude model of the orchestrator, reviews, probes and threads without a size: the setting "models"."large",
    else Opus. "Opus plans, Sonnet executes" is for a sized work thread: here it means Opus."""
    named = claude_spelled(config.per_kind("models", "large", ""))
    return CLAUDE_OPUS if named in ("", OPUS_PLANS) else named


def claude_route(tid: str, t: dict[str, Any], default: str = "") -> str:
    """The thread's Claude model: its own when it names one (the orchestrator's or the user's choice), else the
    board's by its triage size (the setting "models", else CLAUDE_ROUTES), else `default` (claude_default()).
    A claude-... name or OPUS_PLANS."""
    if tid == "ORCH":
        return default or claude_default()
    own = claude_spelled(config.own_model(t, engines.CLAUDE))      # never another engine's model name
    if own:
        return own
    if t.get("kind") in ("review", "probe") or config.setting("claude_routing", True) is False:
        return default or claude_default()
    size = triage_size(t)
    models = config.setting("models", {})
    named = models.get(size) if isinstance(models, dict) else None
    return claude_spelled(named) or CLAUDE_ROUTES.get(size) or default or claude_default()


def opus_style(tid: str, t: dict[str, Any]) -> bool:
    """Work that Claude routing puts on Opus (the orchestrator, reviews, large and hierarchical threads): what Codex
    takes its large model for (config.codex_pick)."""
    m = claude_route(tid, t, CLAUDE_OPUS)      # (the setting names Claude's model, it says nothing about the work)
    return not re.search(r"sonnet|haiku", m)


def claude_model(tid: str, t: dict[str, Any]) -> str:
    """The model a local Claude run starts on (--model). Never left to the CLI, so every run's command line says it.
    While the account refuses it, the one before it (config.claude_in)."""
    m = claude_route(tid, t)
    if m == OPUS_PLANS:
        return CLAUDE_SONNET if t.get("planned") else CLAUDE_OPUS
    return config.claude_in(m)


def plan_switch(tid: str, t: dict[str, Any]) -> str:
    """The model a Claude run of the thread goes on with from its first file edit ('' none): Sonnet while an
    "Opus plans, Sonnet executes" thread has not planned yet."""
    if t.get("engine") not in (None, "", engines.CLAUDE) or t.get("cloud"):
        return ""
    return CLAUDE_SONNET if claude_route(tid, t) == OPUS_PLANS and not t.get("planned") else ""


def claude_args(tid, t, text, run_id, resume=True, fork_from=""):
    """A Claude agent run's command line (board/engines/claude.py)."""
    return engines.get(engines.CLAUDE).args(tid, t, text, run_id, resume=resume, fork_from=fork_from)


def pi_gate(tid: str, run_id: str) -> dict[str, str]:
    """The environment a Pi run gets for its gate (pi_gate.ts, pi_gate.py): how to start the gate, and its rules.
    What Claude's own permission rules hold for the board's files (edit_rules) and secrets (permissions.ASK_RULES),
    as paths; the command check and the bridge are the same code as for Claude, checked by their sha256."""
    folder, policy_sha = runtime()
    edits = edit_rules(never=False)

    def path(rule: str) -> str:                 # "Edit(//c/x/y)" -> "c:/x/y"; "Edit(///home/person)" -> "/home/person"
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
             "sha": {n: runtime_sha(n) for n in (HOOK, BRIDGE, "board/ghcalls.py")}}
    argv = [sys.executable, *PY_FLAGS, "-c", LAUNCH_GATE, str(folder / GATE), runtime_sha(GATE)]
    return {"BOARD_PI_GATE": json.dumps({"argv": argv, "rules": rules})}


# Codex's hook the same way (PowerShell runs the command; the code holds no double quote and the reason no apostrophe):
# a changed copy denies the call. Codex reads nothing from a hook that prints nothing, so this prints the deny.
LAUNCH_CODEX_GATE = launcher.CODEX
CODEX_ALIVE = "codex-gate-alive"           # the file the check touches at every call (pi_gate.CODEX_ALIVE)
CODEX_EXPECTED = "codex-gate-expected"     # the run's folder has it when the run was started with the check


def codex_gate(tid: str, run_id: str) -> dict[str, Any]:
    """The board's command check for a Codex run (board/engines/codex.py)."""
    return engines.get(engines.CODEX).gate(tid, run_id)


def history_logs(t, but: str = "") -> list[str]:
    """The full logs of the agents that worked on the thread before (every engine but `but`), the ones that exist."""
    logs = {engines.CLAUDE: claude_transcript(t.get("ccid")), engines.CODEX: codex_session_file(t.get("codex_sid")),
            engines.ANTIGRAVITY: engines.get(engines.ANTIGRAVITY).transcript(t.get("agy_sid"))}
    return [v for k, v in logs.items() if v and k != but]


def takeover(tid, t, engine):
    """First run on `engine` of a thread another agent worked on: what it is, where it stands, where the history is."""
    last = next((m for m in reversed(store.state["messages"]) if m["thread"] == tid and m.get("answer") and not m.get("review")), None)
    parts = [f"You are taking over board thread {tid}: {t.get('title', '')}. Another agent worked on it until now;",
             "you continue the same work. Don't redo or undo what it did: check the files first.",
             "ORIGINAL TASK (the thread's first message):\n" + (status.first_task(tid, whole=True) or "(none recorded)"),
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
    if not config.skills.REF.search(text or ""):
        return []
    try:
        return config.skills.find_refs(text, config.skills.list_skills(find_codex(), t.get("cwd") or str(config.HERE)))
    except Exception:
        return []
