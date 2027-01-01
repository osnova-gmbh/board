"""Paths, the port and the tunable limits. Other modules read them as config.NAME, so a test patches one place."""
import importlib.resources as _ilr
import importlib.util as _ilu
import json
import os
import pathlib
import re
import secrets
import shutil
import socket
import stat
import subprocess
import sys
import time
from collections.abc import Mapping
from typing import Any

from . import appdata, hostmem
from .engines import git as _engine_git
from .engines.caps import ANTIGRAVITY as _ANTIGRAVITY, CLAUDE as _CLAUDE, CODEX as _CODEX, PI as _PI

# Windows: a process without a console (the board after a menu restart, agents) gives every console program it starts
# a window of its own, which flashes up and closes (4 Dec: dozens of them). CREATE_NO_WINDOW gives the process a hidden
# console that its own children share, and every program the board starts gets it unless the call chose flags itself.
NO_WINDOW = 0x08000000
if os.name == "nt" and not getattr(subprocess.Popen, "_board_no_window", False):
    _popen_init = subprocess.Popen.__init__

    def _quiet_init(self, *args, **kw):
        if len(args) < 13 and not kw.get("creationflags"):   # creationflags is Popen's 13th positional argument
            kw["creationflags"] = NO_WINDOW
        _popen_init(self, *args, **kw)
    subprocess.Popen.__init__ = _quiet_init  # type: ignore[method-assign]
    subprocess.Popen._board_no_window = True  # type: ignore[attr-defined]

# The decision engine's brakes and budget (see decide_next). Every finished run goes through the engine. These three
# are the values of the strict preset; the limits in force come from the user's policy (policy.json, "limits":
# agent_cost_per_hour, decisions_per_hour, continues_without_you; see policy.limit).
SPEND_CAP_PER_HOUR = 40.0     # USD per thread per hour, summed from each run's total_cost_usd; over it the thread rests
DECISIONS_PER_HOUR = 12       # engine decisions per thread per hour; then the thread rests until the hour frees up
CONTINUE_LIMIT = 5            # engine "continue" decisions in a row without the user; then the thread rests a while
# a brake is no question for the user: the thread rests and the board goes on by itself (brakes.free_at)
STREAK_REST_SECS = 1200       # after CONTINUE_LIMIT continues in a row: this long, then the count starts again
BUDGET_REST_SECS = 900        # over the spend cap: looked at again this often, until the hour's spend is under it
STUCK_REST_SECS = 3600        # no progress after an approach review: this long before it is decided again
# when the engine call itself fails (no reply, no DECISION line, a crash or timeout), the board asks it again after
# these pauses (seconds), in the same background thread, before it tells the user the engine is failing
ENGINE_RETRY_WAITS = (20, 60, 180)
SLEEP = time.sleep            # tests replace it
# Probe threads (the engine's "spawn" decision): limits the server enforces, whatever the engine says
PROBE_COST_CAP = 2.0          # USD per probe run (claude --max-budget-usd); over it the probe stops and reports what it has
PROBES_PER_PARENT = 1         # open probes per parent thread
PROBES_AT_ONCE = 2            # open probes across the board
PROBES_PER_DAY = 5            # probes created in the last 24 hours
# probes run on Claude, not Codex: Codex reports no dollar cost, so only Claude's --max-budget-usd can hold the cap
PROBE_ENGINE: dict[str, Any] = {"engine": _CLAUDE, "steering": False}
# Events to ORCH: how fast ORCH hears about an ask-user / pause / complete decision depends on its importance.
# The levels and the rules (derived from authority.md) live in board-settings.json, read fresh each time;
# these defaults only apply when that file is missing or broken.
# env BOARD_SETTINGS / BOARD_AUTHORITY name other files (the tests: a path that doesn't exist, so the examples apply).
_PKG_DIR = pathlib.Path(__file__).resolve().parent
_FOLDER = _PKG_DIR.parent
_PACKAGED_ASSETS = _PKG_DIR / "_assets"
IS_PACKAGED_INSTALL = not (_FOLDER / "server.py").is_file() and not (_FOLDER / ".git").exists() and _PACKAGED_ASSETS.is_dir()


def _default_data_dir() -> pathlib.Path:
    """Default data folder: repo/data in a checkout, or a user-writable app dir when installed from a wheel."""
    if not IS_PACKAGED_INSTALL:
        return _FOLDER / "data"
    if sys.platform == "win32":
        base = pathlib.Path(os.environ.get("LOCALAPPDATA") or pathlib.Path.home() / "AppData" / "Local")
        return base / "board"
    base = pathlib.Path(os.environ.get("XDG_DATA_HOME") or pathlib.Path.home() / ".local" / "share")
    return base / "board"


def _normalize_asset_rel(rel: str) -> tuple[str, ...]:
    parts = [p for p in str(rel).replace("\\", "/").split("/") if p and p != "."]
    if not parts or any(p == ".." for p in parts):
        raise ValueError(f"invalid asset path: {rel!r}")
    return tuple(parts)


def asset_path(rel: str, *, base: pathlib.Path | None = None) -> pathlib.Path:
    """Resolve a bundled runtime asset (static/, prompts/, *.example.*, deploy/vps/).

    Checks the repo/checkout folder first (preserving editable installs and test patches to config.HERE),
    then falls back to the packaged wheel assets under ``board/_assets`` via ``importlib.resources``.
    """
    parts = _normalize_asset_rel(rel)
    root = _FOLDER if base is None else base
    direct = root.joinpath(*parts)
    if direct.exists():
        return direct
    if base is None or base == _FOLDER:
        try:
            traversable = _ilr.files("board").joinpath("_assets", *parts)
            if traversable.is_file() or traversable.is_dir():
                return pathlib.Path(str(traversable))
        except (ModuleNotFoundError, TypeError, ValueError, OSError):
            pass
        packaged = _PACKAGED_ASSETS.joinpath(*parts)
        if packaged.exists():
            return packaged
    return direct


def asset_dir(rel: str, *, base: pathlib.Path | None = None) -> pathlib.Path:
    """Resolve a bundled directory (such as ``static``, ``prompts``, or ``deploy/vps``)."""
    return asset_path(rel, base=base)


def read_asset_bytes(rel: str, *, base: pathlib.Path | None = None) -> bytes:
    """Read a bundled asset as bytes, supporting both editable checkouts and installed wheels."""
    parts = _normalize_asset_rel(rel)
    root = _FOLDER if base is None else base
    direct = root.joinpath(*parts)
    if direct.is_file():
        return direct.read_bytes()
    if base is None or base == _FOLDER:
        try:
            traversable = _ilr.files("board").joinpath("_assets", *parts)
            if traversable.is_file():
                return traversable.read_bytes()
        except (ModuleNotFoundError, TypeError, ValueError, OSError):
            pass
        packaged = _PACKAGED_ASSETS.joinpath(*parts)
        if packaged.is_file():
            return packaged.read_bytes()
    return direct.read_bytes()


def read_asset_text(rel: str, *, encoding: str = "utf-8", base: pathlib.Path | None = None) -> str:
    """Read a bundled UTF-8 text asset."""
    return read_asset_bytes(rel, base=base).decode(encoding)


DOTENV_FILE = _FOLDER / ".env"
_ENV_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_ESCAPES = {"n": "\n", "r": "\r", "t": "\t", '"': '"', "\\": "\\"}


def _parse_dotenv_value(raw: str) -> str:
    """Parse one .env value: quoted (single or double) or unquoted with optional inline # comment."""
    val = raw.lstrip()
    if not val:
        return ""
    if val[0] == "'":
        end = val.find("'", 1)
        return val[1:end] if end != -1 else val[1:].rstrip()
    if val[0] == '"':
        out: list[str] = []
        i = 1
        while i < len(val):
            ch = val[i]
            if ch == "\\" and i + 1 < len(val) and val[i + 1] in _ESCAPES:
                out.append(_ESCAPES[val[i + 1]])
                i += 2
                continue
            if ch == '"':
                return "".join(out)
            out.append(ch)
            i += 1
        return "".join(out)
    # Unquoted: strip trailing inline comment preceded by whitespace.
    for i, ch in enumerate(val):
        if ch == "#" and i > 0 and val[i - 1].isspace():
            val = val[:i]
            break
    return val.strip()


def parse_dotenv(text: str) -> dict[str, str]:
    """Stdlib-only .env parser. Skips comments/blank lines and handles optional `export` and quotes."""
    parsed: dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("export") and len(stripped) > 6 and stripped[6].isspace():
            stripped = stripped[6:].lstrip()
        if "=" not in stripped:
            continue
        key, raw_val = stripped.split("=", 1)
        key = key.strip()
        if not _ENV_KEY.match(key):
            continue
        parsed[key] = _parse_dotenv_value(raw_val)
    return parsed


def load_dotenv(path: pathlib.Path | None = None, environ: Any = None) -> dict[str, str]:
    """Load key=value pairs from repo-root .env without overwriting explicit OS environment variables.

    Precedence: OS env vars -> .env file (if present) -> hardcoded defaults.
    Returns only the keys actually applied.
    """
    target = os.environ if environ is None else environ
    src = DOTENV_FILE if path is None else pathlib.Path(path)
    try:
        text = src.read_text(encoding="utf-8-sig")
    except OSError:
        return {}
    loaded: dict[str, str] = {}
    for key, val in parse_dotenv(text).items():
        if key not in target:
            target[key] = val
            loaded[key] = val
    return loaded


# BOARD_DOTENV=0: the folder's .env is not read (the test suite sets it, so a live board's own .env in the checkout,
# such as Staging's BOARD_PAGE_FROM_DISK=1, never changes a test's result; 22 Dec: four page tests failed there only)
if os.environ.get("BOARD_DOTENV") != "0":
    load_dotenv()

_EXPLICIT_DATA = (os.environ.get("BOARD_DATA") or "").strip()
# The folders the board writes to (board/appdata.py, docs/appdata-layout.md): BOARD_DATA when set (tests point it at a
# throwaway folder; VPS services name theirs), else the per-user AppData root (~/.board, %APPDATA%\board) once
# server.py's appdata.prepare() has copied a checkout's legacy data/ there.
# Only the server's own start (server.py sets appdata.PREPARE) copies and creates folders; every other import just reads.
# This runs after load_dotenv above, so a BOARD_DATA written only in the checkout's .env (Staging's) still wins.
LAYOUT = (appdata.prepare if appdata.PREPARE else appdata.resolve)(
    _FOLDER, packaged_data=_default_data_dir() if IS_PACKAGED_INSTALL and not _EXPLICIT_DATA else None)
DATA = LAYOUT.data
CONTEXT_DIR = LAYOUT.context      # index.md, master-profile.md (board/context_layer.py)
PROFILES_DIR = LAYOUT.profiles    # capability profiles and custom presets
THREADS_DIR = LAYOUT.threads      # <thread id>/ artifacts and by-date.json
_USER_CONFIG_BASE = DATA if IS_PACKAGED_INSTALL else _FOLDER
SETTINGS_FILE = pathlib.Path(os.environ.get("BOARD_SETTINGS") or _USER_CONFIG_BASE / "board-settings.json")
# The user's own files stay out of the repository: the repository ships *.example versions, copied on first start.
AUTHORITY_FILE = pathlib.Path(os.environ.get("BOARD_AUTHORITY") or _USER_CONFIG_BASE / "authority.md")
LOCAL_FILES = ((SETTINGS_FILE, asset_path("board-settings.example.json")),
               (AUTHORITY_FILE, asset_path("authority.example.md")))


def copy_examples() -> list[str]:
    """First start: board-settings.json and authority.md from their examples, where they don't exist yet."""
    made = []
    for real, example in LOCAL_FILES:
        if not real.exists() and example.exists():
            real.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(example, real)
            made.append(real.name)
    return made


def local_file(real: pathlib.Path) -> pathlib.Path:
    """The user's copy, or its example while there is none yet (a fresh checkout, the tests)."""
    return real if real.exists() else dict(LOCAL_FILES).get(real, real)


def authority_text() -> str:
    """authority.md: the user's rules for what the orchestrator may decide."""
    return local_file(AUTHORITY_FILE).read_text(encoding="utf-8")


def settings_text() -> str:
    return local_file(SETTINGS_FILE).read_text(encoding="utf-8")


def settings() -> dict[str, Any]:
    """Read the current board settings, tolerating a missing or incomplete file."""
    try:
        data = json.loads(settings_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def setting(name: str, default: Any = None) -> Any:
    """One value from board-settings.json, read fresh (the user edits it while the board runs); default when the
    file or the value is missing. Personal values live there, not in the code:
      board_name       public GitHub repair lease holder (default hostname)
      codex_model      the last-resort model Codex threads use ("" or missing: CODEX_MODEL)
      codex_model_large, codex_effort_large, codex_model_small   Codex's model by the work's size (codex_pick)
      claude_routing   false: Claude work threads default to Opus (a thread's own model still wins); true or missing: its model by its size (agents.CLAUDE_ROUTES)
      models           {"small", "medium", "large", "hierarchical"}: Claude's model by the work's size; "large" also for the orchestrator, reviews, probes and threads without a size
      effort           {"opus", "sonnet", "haiku"}: Claude's effort by the model a work thread runs on (agents.thread_effort); "orch" (the orchestrator), "work" (probes, and any run whose model is none of these), "decider", "summary"
      cloud_ultracode  true: a brief's ultracode also goes into the cloud session's context (else the session runs at xhigh)
      antigravity_model  the model Antigravity threads use (a slug `agy models` lists; "": agy's own default)
      codex_dirs       extra folders Codex threads may write in (besides the thread's own)
      ledger           a file with the history of all threads, named to agents taking a thread over ("" = none)
      default_where    where a new work thread runs when its request doesn't say: "cloud" (missing too) or "local" (cloud.place)
      orch_where       where ORCH runs: "local" (default) or "cloud", independent of default_where (cloud.orch_place)
      auto_accept_complete  true to allow guarded auto-accept (immediate when auto_accept_complete_after_minutes is 0)
      auto_accept_complete_after_minutes  minutes before guarded auto-accept closes a verified complete thread (0 = off unless auto_accept_complete is true)
      local_worktree  true: fetch origin and isolate new local Git work threads; false/missing: existing checkout
      local_runs_max   agent runs at once on this PC; more wait in their queue for a free slot (LOCAL_RUNS_MAX; 0: use default)
      local_free_mb_min  no further local run starts while free memory is under this many MB; the first always may (LOCAL_FREE_MB_MIN; 0: off)
      cloud_helper     false: every look at a Claude cloud session starts a `claude -p` of its own; true or missing: one process per board makes them all (cloudhelper.py)
      default_folder   where a new thread works when no thread has used a folder yet ("" = the folder above the board)
      github_owner     the GitHub owner (organisation) new repositories, forks and packages go under ("" = ask)
      protected_setup  machine setup agents never change, e.g. "the Ubuntu setup" ("" = none beyond the usual)
      windows_staging_verify  dict configuring bounded local Windows staging verification for cloud branches (staging_dir, enabled, auto_trigger, require_pass_for_merge, timeout_s, max_tests)"""
    v = settings().get(name)
    return default if v is None else v


def repair_name(value: Any = "") -> str:
    """The public identity shared by settings, GitHub comments and thread titles."""
    name = value.strip() if isinstance(value, str) else ""
    return re.sub(r"[^\w.-]", "-", name or socket.gethostname() or "board")[:48]


def board_name() -> str:
    return repair_name(setting("board_name"))


def own_model(t: dict[str, Any] | None, engine: str) -> Any:
    """The thread's own model when it is one of this engine's: a review on another engine (a Codex reviewer of an
    Antigravity thread) never gets a model name its CLI doesn't know."""
    t = t or {}
    return t.get("model") if t.get("engine") in (None, "", engine) else ""


def per_kind(section: str, kind: str, default: str) -> str:
    values = setting(section, {})
    value = values.get(kind) if isinstance(values, dict) else None
    return value.strip() if isinstance(value, str) and value.strip() else default


LOCAL_RUNS_MAX = 16                  # agent runs at once on this PC (setting local_runs_max; the orchestrator and cloud runs don't count)
LOCAL_FREE_MB_MIN = 2048             # no further local run starts while free memory is under this (setting local_free_mb_min; 0: no floor)
CODEX_MODEL = "gpt-6-luna"          # the newest model the ChatGPT account takes (a real run of each, 12 Dec)
CODEX_NOT_WORK = ("codex-auto-review",)   # in Codex's list, but its approval reviewer, not a model for work


def codex_catalog() -> list[str]:
    """The models Codex offers this account, from its own cache (~/.codex/models_cache.json, which Codex refreshes
    from the account): [] when there is none to read, and then no model is refused for it. A model the cache doesn't
    name is one the account refuses (12 Dec: gpt-6-astra and gpt-6.3-astra, "not supported when using Codex with a
    ChatGPT account"; every model in the cache answered a real run)."""
    try:
        raw = (pathlib.Path.home() / ".codex" / "models_cache.json").read_text(encoding="utf-8")
        models = json.loads(raw).get("models") or []
    except (OSError, ValueError, AttributeError):
        return []
    return [str(m["slug"]) for m in models if isinstance(m, dict) and m.get("slug") and m["slug"] not in CODEX_NOT_WORK]


def _codex_model_info(model: str) -> dict[str, Any] | None:
    """The entry of Codex's own model list (~/.codex/models_cache.json) for one model, or None."""
    try:
        models = json.loads((pathlib.Path.home() / ".codex" / "models_cache.json").read_text(encoding="utf-8")).get("models")
    except (OSError, ValueError, AttributeError):
        return None
    return next((m for m in models or [] if isinstance(m, dict) and m.get("slug") == model), None)


def _ids(items: Any, key: str) -> set[str] | None:
    if not isinstance(items, list):
        return None
    return {str(x.get(key) if isinstance(x, dict) else x).lower() for x in items if x}


def codex_efforts(model: str) -> set[str] | None:
    """The reasoning efforts the model advertises (its "supported_reasoning_levels"); None when the list doesn't say."""
    info = _codex_model_info(model)
    return _ids(info.get("supported_reasoning_levels"), "effort") if info else None


def codex_tiers(model: str) -> set[str] | None:
    """The service tiers the model advertises (its "service_tiers" ids); None when the list doesn't say."""
    info = _codex_model_info(model)
    return _ids(info.get("service_tiers"), "id") if info and "service_tiers" in info else None


CODEX_MODEL_LARGE = "gpt-6.3-astra"     # Codex's counterpart of Opus work (the orchestrator, reviews, large and hierarchical threads)
CODEX_EFFORT_LARGE = "medium"
CODEX_MODEL_SMALL = "gpt-6.1-sol"       # ... and of Sonnet work (small and medium threads)
# the Claude model a run takes while the account refuses the newer one of its family
CLAUDE_BEFORE = {"claude-opus-5-6": "claude-opus-5-5", "claude-sonnet-5-6": "claude-sonnet-5-5"}
_refused: dict[str, float] = {}         # mapped Codex and Claude models the account refused in a real run -> when to try them again
REFUSED_SECS = 6 * 3600


def _refused_file() -> pathlib.Path:
    return DATA / "refused-models.json"


def load_refused() -> None:
    """The refusals a board before this start saw and that have not expired (REFUSED_SECS): a restart no longer asks the
    account for a refused model again. Called once when this module loads."""
    try:
        raw = json.loads(_refused_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    now = time.time()
    if isinstance(raw, dict):
        for model, until in raw.items():
            if isinstance(model, str) and isinstance(until, (int, float)) and not isinstance(until, bool) \
                    and now < until <= now + REFUSED_SECS:
                _refused[model] = float(until)


def _save_refused() -> None:
    now = time.time()
    live = {m: u for m, u in list(_refused.items()) if u > now}
    path = _refused_file()
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(live), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass                                 # the refusal still holds in this process


def refuse_codex_model(model: str) -> None:
    """A real run said the account refuses this model: codex_pick takes the last-resort model until REFUSED_SECS pass."""
    _refused[model] = time.time() + REFUSED_SECS
    _save_refused()


def refuse_claude_model(model: str) -> bool:
    """A real run said the account refuses this Claude model: claude_in takes the one before it until REFUSED_SECS
    pass. True when that is news."""
    news = _refused.get(model, 0) <= time.time()
    _refused[model] = time.time() + REFUSED_SECS
    _save_refused()
    return news


def claude_in(model: str) -> str:
    """The Claude model itself, or the one before it in its family while the account refuses it."""
    return CLAUDE_BEFORE.get(model, model) if _refused.get(model, 0) > time.time() else model


def codex_mapped_models() -> set[str]:
    """The models chosen by size (codex_model_large, codex_model_small, or their defaults)."""
    out = set()
    for key, default in (("codex_model_large", CODEX_MODEL_LARGE), ("codex_model_small", CODEX_MODEL_SMALL)):
        v = setting(key, "")
        out.add(v if isinstance(v, str) and v else default)
    return out


def codex_model_last() -> str:
    """The last-resort Codex model: the setting codex_model, else CODEX_MODEL."""
    last = setting("codex_model", "")
    return last if isinstance(last, str) and last else CODEX_MODEL


def codex_pick(t: dict[str, Any] | None = None) -> tuple[str, str]:
    """(model, effort) of a Codex run for this thread. The thread's own model wins (effort "": the thread's own). Else
    by the work's size, the way Claude's is (agents.claude_route): Opus-style work (the orchestrator, reviews, large
    and hierarchical threads) on codex_model_large at codex_effort_large; the rest on codex_model_small. A mapped model
    a run found refused gives way to codex_model (then CODEX_MODEL): Codex itself
    stays in. No thread: the small one."""
    own = own_model(t, _CODEX)
    if isinstance(own, str) and own:
        return own, ""
    last = codex_model_last()
    from . import agents                      # (agents imports this module)
    big = bool(t) and agents.opus_style(str((t or {}).get("id") or ""), t or {})
    model = setting("codex_model_large" if big else "codex_model_small", "")
    model = model if isinstance(model, str) and model else (CODEX_MODEL_LARGE if big else CODEX_MODEL_SMALL)
    # not checked against the account's list: it is written by whichever Codex client fetched last, an older one
    # than the board runs lacks newer models. A refusal in a real run is what gives way (refuse_codex_model)
    if _refused.get(model, 0) > time.time():
        return last, ""
    effort = setting("codex_effort_large", "") if big else ""
    return model, (effort if isinstance(effort, str) and effort else CODEX_EFFORT_LARGE) if big else ""


def codex_model(t: dict[str, Any] | None = None) -> str:
    """The Codex model for a thread (codex_pick). Never '': Codex's own default can be a model the account refuses
    (11 Dec: gpt-6-astra, "not supported when using Codex with a ChatGPT account")."""
    return codex_pick(t)[0]


PI_MODEL = "openrouter/deepseek/deepseek-v4.1-flash"     # Pi's model when the setting names none


def pi_model(t: dict[str, Any] | None = None) -> str:
    """The Pi model for a thread ("provider/id"): its own, else the setting, else DeepSeek V4.1 Flash (PI_MODEL)."""
    m = own_model(t, _PI) or setting("pi_model", "")
    return m if isinstance(m, str) and m else PI_MODEL


def codex_dirs(t: dict[str, Any] | None = None) -> list[str]:
    """Extra folders a Codex thread may write in: its own list, else the setting."""
    d = (t or {}).get("dirs") or setting("codex_dirs", [])
    return [x for x in d if isinstance(x, str) and x and not is_unc(x)] if isinstance(d, list) else []
DEFAULT_EVENTS = {
    "levels": {"now": {"delay_s": 0, "meaning": "blocked on something only the user may decide, and waiting costs something"},
               "soon": {"delay_s": 600, "meaning": "the user must decide, but nothing gets worse while it waits"},
               "digest": {"delay_s": 3600, "meaning": "for the user's overview only: nothing is blocked on them"}},
    "rules": ["now: credentials, secrets, sign-ins, spending, live systems, real email or customers, deleting data, security",
              "soon: push, merge, deploy or publishing; business choices; a pause or a brake; a thread that is not "
              "finished and that the board can't take further on its own (park)",
              "digest: the goal looks reached; information only"],
    "defaults": {"ask-user": "soon", "pause": "soon", "complete": "digest", "park": "soon", "rest": "digest", "handoff": "soon", "waits": "digest",
                 "batch": "soon", "followups": "soon"},
}

HERE = pathlib.Path(__file__).resolve().parent.parent   # the board's own folder , above this package
RUNNERS = _PKG_DIR / "runners"   # the scripts a run starts by path (python -I board/runners/<name>.py)
# skills.py by path, as before it moved into board/ (standard library only, no board imports)
_spec = _ilu.spec_from_file_location("board_skills", _PKG_DIR / "skills.py")
if _spec is None or _spec.loader is None:
    raise ImportError(f"can't load {_PKG_DIR / 'skills.py'}")
skills = _ilu.module_from_spec(_spec)
_spec.loader.exec_module(skills)
PENDING, DECISIONS, LOGS = DATA / "pending", DATA / "decisions", DATA / "logs"


def _is_readonly_cli() -> bool:
    """True when invoked as a read-only CLI command (dry-run, list, --check-assets) that must not mutate DATA."""
    if os.environ.get("BOARD_READONLY") == "1":
        return True
    argv = sys.argv or []
    if len(argv) >= 2 and argv[1] in ("dry-run", "list", "--check-assets", "--help", "-h", "--version"):
        prog = pathlib.Path(argv[0]).name.lower() if argv[0] else ""
        if prog in ("housekeeping.py", "cli.py", "board", "board.exe", "-m"):
            return True
    return False


if not _is_readonly_cli():
    for d in (DATA, PENDING, DECISIONS, LOGS):
        d.mkdir(parents=True, exist_ok=True)
STATE_FILE = DATA / "state.json"
PORT = int(os.environ.get("BOARD_PORT", "7820"))


def is_unc(path: object) -> bool:
    """A network path (\\\\server\\share or //server/share). Even a look at one makes Windows sign in to that
    server with the user's credentials, so the board never touches one: no thread folder, no file link."""
    s = str(path or "").strip().strip('"')
    return s.replace("/", "\\").lower().startswith(("\\\\", "\\??\\unc"))


def read_session_env() -> str:
    """Consume the restart handoff before any subprocess can inherit it."""
    path = os.environ.pop("BOARD_SESSION_FILE", "")
    legacy = os.environ.pop("BOARD_SESSION", "")
    if not path:
        return legacy
    try:
        if is_unc(path) or is_unc(os.path.realpath(path)):
            return ""
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(path, flags), encoding="utf-8") as f:
            info = os.fstat(f.fileno())
            if not stat.S_ISREG(info.st_mode):
                return ""
            if sys.platform != "win32" and (info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600):
                return ""
            session = f.read().strip()
        os.unlink(path)
        return session
    except (OSError, ValueError):
        return ""


_INHERITED = read_session_env()
os.environ.pop("BOARD_AGENT_RUN", None)       # a board started from an agent run's shell: neither it nor its browser is one
# Strip inherited Codex Desktop / agent sandbox markers at Board startup so child runs and restarts stay isolated.
INHERITED_AGENT_ENV = (
    "CLAUDE_CODE_CHILD_SESSION",
    "CLAUDECODE",
    "CLAUDE_CODE_ENTRYPOINT",
    "CODEX_WINDOWS_REGISTERED_CORE",
    "CODEX_WINDOWS_SANDBOX_PACKAGE_FAMILY",
    "CODEX_SANDBOX",
    "CODEX_SANDBOX_NETWORK_DISABLED",
    "CODEX_THREAD_ID",
    "CODEX_SESSION_ID",
    "CODEX_INTERNAL_ORIGINATOR_OVERRIDE",
    "CODEX_WORK_DESKTOP",
)
for _k in INHERITED_AGENT_ENV:
    if _k.startswith("CODEX_"):
        os.environ.pop(_k, None)


TEST_WORKERS = hostmem.MAX_DEFAULT_WORKERS  # most pytest workers by default (-n auto meant 32 on the owner's PC, ~10 GB a run); fewer on a small host
# Git Bash rewrites an argument that starts with / into a Windows path ("/trunk merge" -> "C:/Program Files/Git/trunk
# merge" in a PR comment): these prefixes are left alone in every agent the board starts
MSYS_KEEP = ("/trunk", "/api/")


def test_workers() -> int:
    """How many pytest workers local checks use: BOARD_TEST_WORKERS (the OS env or .env), else board-settings.json
    "test_workers" (the Settings sheet), else what this host's RAM fits (hostmem.default_workers: one per 4 GB, at
    most TEST_WORKERS). Always 1..64. Agents get it as PYTEST_XDIST_AUTO_NUM_WORKERS, so their -n auto follows it."""
    raw = os.environ.get("BOARD_TEST_WORKERS") or setting("test_workers", None)
    if raw in (None, "", 0, "0"):
        return hostmem.default_workers()
    try:
        return max(1, min(64, int(raw)))
    except (TypeError, ValueError):
        return hostmem.default_workers()


def agent_defaults(env: dict[str, str]) -> dict[str, str]:
    """What every agent the board starts gets, whatever the user's own environment holds: its test worker count and
    the Git Bash prefixes kept as written."""
    n = str(test_workers())
    env["BOARD_TEST_WORKERS"] = env["PYTEST_XDIST_AUTO_NUM_WORKERS"] = n
    have = [x for x in (env.get("MSYS2_ARG_CONV_EXCL") or "").split(";") if x]
    env["MSYS2_ARG_CONV_EXCL"] = ";".join(have + [k for k in MSYS_KEEP if k not in have])
    return env


def clean_env(base: Mapping[str, str] | None = None, *, strip_session: bool = False, **extra: str) -> dict[str, str]:
    """Copy an environment without parent agent/desktop sandbox markers (and optionally Board session secrets)."""
    env = dict(os.environ if base is None else base)
    env.update(extra)
    for key in INHERITED_AGENT_ENV:
        env.pop(key, None)
    if strip_session:
        env.pop("BOARD_SESSION", None)
        env.pop("BOARD_SESSION_FILE", None)
    return env


SESSION = _INHERITED or secrets.token_urlsafe(32)
RESTARTED = bool(_INHERITED)                        # started from the board's menu: browsers are signed in already
CLAUDE = os.environ.get("BOARD_CLAUDE") or shutil.which(_CLAUDE) or _CLAUDE
# the shim npm and pnpm write for a node program on Windows (pi.CMD): its script, from the shim's own folder
_SHIM_JS = re.compile(r'"%~dp0\\?([^"%]+\.(?:c|m)?js)"', re.I)


def pi_command() -> list[str]:
    """How the board starts Pi: BOARD_PI (a program, or Pi's cli.js), else `pi` on PATH. On Windows `pi` is a .cmd
    shim, which the board never runs (cmd.exe reads its own meaning into the arguments): the shim's node script is
    started with node instead. [] when Pi can't be found."""
    raw = os.environ.get("BOARD_PI") or shutil.which(_PI) or ""
    if not raw:
        return []
    p = pathlib.Path(raw)
    if p.suffix.lower() in (".js", ".cjs", ".mjs"):
        return [shutil.which("node") or "node", str(p)]
    if p.suffix.lower() in (".cmd", ".bat") or (os.name == "nt" and not p.suffix and p.with_suffix(".CMD").is_file()):
        shim = p if p.suffix else p.with_suffix(".CMD")
        try:
            m = _SHIM_JS.search(shim.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            m = None
        if not m:
            return [str(p)]                         # refused at start (refused_exe), with the reason
        js = (shim.parent / m.group(1).replace("\\", "/")).resolve()
        node = shim.parent / "node.exe"
        return [str(node) if node.is_file() else (shutil.which("node") or "node"), str(js)]
    return [str(p)]


def agy_command() -> str:
    """The Antigravity CLI (agy.exe): BOARD_AGY, else `agy` on PATH, else where its installers put it (winget's package
    folder, the install script's %LOCALAPPDATA%\\agy\\bin): a board started before the install has the old PATH.
    '' when it isn't on this PC."""
    raw = os.environ.get("BOARD_AGY") or shutil.which("agy") or ""
    if raw:
        return raw
    local = pathlib.Path(os.environ.get("LOCALAPPDATA") or pathlib.Path.home() / "AppData" / "Local")
    places = [local / "agy" / "bin" / "agy.exe", *sorted((local / "Microsoft" / "WinGet" / "Packages").glob("Google.AntigravityCLI_*/agy.exe"))]
    return next((str(p) for p in places if p.is_file()), "")


def agy_model(t: dict[str, Any] | None = None) -> str:
    """The Antigravity model for a thread (a slug `agy models` lists): its own, else the setting, else '' (agy's own)."""
    big = (t or {}).get("size") in ("large", "hierarchical", "complex")
    m = own_model(t, _ANTIGRAVITY) or (setting("antigravity_model_large", "") if big else "") or setting("antigravity_model", "") or "gemini-4-neon"
    return m if isinstance(m, str) else ""
# a thread's permission mode: only these (state.json is checked at load, and every run checks again)
SETTING_MODES = ("default", "plan", "acceptEdits", "auto")


def refused_exe(exe: str) -> str:
    """Why an agent program can't be started ('' when it can). A .cmd or .bat file runs through cmd.exe, which reads
    its own meaning into the arguments (& | % ^): a message or a path could start another command."""
    if pathlib.Path(str(exe or "")).suffix.lower() in (".cmd", ".bat"):
        return (f"{exe} is a .cmd/.bat script, which the board won't start (cmd.exe would read the message as commands). "
                "Install the program's .exe, or set BOARD_CLAUDE to it.")
    return ""
GIT_SAFE = list(_engine_git.GIT_SAFE)   # one list, defined in engines/git.py (see the options there)


NO_FAST = '{"fastMode": false}'   # never fast mode on board runs: it bills extra credits beyond the subscription (user, 3 Dec)


load_refused()
