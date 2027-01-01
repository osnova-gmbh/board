"""Threads that run through the user's Claude, Codex or Antigravity subscription cloud.

Claude runs go to one Claude Code cloud session on claude.ai, made with every repository the thread needs:
the GitHub repository of its folder, and any others the user names. Its first cloud run is told where the thread
stands. What the board can't do for a cloud run: show its permission questions (they are asked on claude.ai) or stop
the session itself (stop only stops watching it; the next message goes into the same session).
Codex uses its native non-interactive cloud client, with a separate cloud ID and no API-key billing path.
Antigravity uses a native remote handshake and ACP; its current remote protocol omits individual tool events.
"""
import json
import os
import pathlib
import re
import subprocess
import time
from typing import Any

from . import fence, ownbranches, status, store
from .core import config
from .engines.caps import ANTIGRAVITY, CLAUDE, CODEX, engine_of

ENV_ID = "env_01PrfCEs3aMLR9pYArJu2M9q"          # the account's default cloud environment (Anthropic's cloud)
ENV_SHAPE = re.compile(r"env_[A-Za-z0-9]{8,64}")  # a cloud environment id; a thread may name its own (cloudEnv)
# Skill plugins a cloud thread may ask for ("skills": ["core"]). Claude Code loads plugins only when a session starts,
# so they must come with the cloud environment: a plugin installed inside the session stays an "Unknown skill"
# (Dec 2026: every run of the skills experiment). A thread that asks for one is checked before its task is sent.
SKILLS = ("core", "board")
SKILL_CHECK = "core:review-work"
SKILL_PLUGINS: dict[str, dict[str, str]] = {
    "core": {"marketplace": "core-skillplane", "check": SKILL_CHECK, "env": "BOARD_CORE_PLUGIN"},
    "board": {"marketplace": "board-skills", "check": "board:audit-board", "env": "BOARD_BOARD_PLUGIN"},
}
# the session settings of a cloud thread: all go when it comes back to this PC (set_cloud off, continuity.failover)
KEYS = ("cloud", "cloudProvider", "cloudSid", "cloudUrl", "cloudTrigger", "cloudModel", "cloudPick", "cloudNamed", "cloudEnv", "cloudSkills",
        "cloudSessionEnv", "cloudToolEvents", "cloudSessionSkills", "cloudEffort")
MODEL = "claude-opus-5-5"                        # what a local Claude run of the board uses when the thread names none
LEGACY = "claude-sonnet-5-5"                     # the model of a session made before the board noted it (11 Dec)
ALIASES = {"opus": "claude-opus-5-5", "sonnet": "claude-sonnet-5-5", "haiku": "claude-haiku-5-5", "fable": "claude-fable-5-2"}
GITHUB = re.compile(r"github\.com[:/]([\w.-]+)/([\w.-]+?)(?:\.git)?/?$")


def github_url(remote: str) -> str:
    """https://github.com/owner/repo for a GitHub remote (https or ssh) or a bare owner/repo, else ''."""
    remote = (remote or "").strip()
    if re.fullmatch(r"[A-Za-z0-9][\w.-]{0,99}/[\w.-]{1,100}", remote):
        remote = "https://github.com/" + remote
    m = GITHUB.search(remote)
    return f"https://github.com/{m.group(1)}/{m.group(2)}" if m else ""


def _git(cwd: str, *args: str) -> str:
    # a PC under load (a dozen agents, a scan) can keep git past 15 s once: a start that reads "no remote" from that
    # fails a thread whose remote exists, so a timed-out read is tried again with more time
    for secs in (15, 60):
        try:
            p = subprocess.run(["git", *config.GIT_SAFE, "-C", cwd, *args], capture_output=True, text=True, timeout=secs,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except subprocess.TimeoutExpired:
            continue
        except OSError:
            return ""
        return p.stdout.strip() if p.returncode == 0 else ""
    return ""


def ensure_hooks(cwd: str) -> bool:
    """Configure local `core.hooksPath = .githooks` when `cwd` is in a git repo with `.githooks/` and no existing hooks config. Non-fatal."""
    if not cwd:
        return False
    root = _git(cwd, "rev-parse", "--show-toplevel")
    if not root or not (pathlib.Path(root) / ".githooks").is_dir():
        return False
    for scope in ("--worktree", "--local"):
        existing = _git(root, "config", scope, "--get", "core.hooksPath")
        if existing:
            return existing == ".githooks"
    git_common = _git(root, "rev-parse", "--git-common-dir")
    if git_common:
        common_dir = pathlib.Path(git_common)
        if not common_dir.is_absolute():
            common_dir = pathlib.Path(root) / common_dir
        hooks_dir = common_dir / "hooks"
        try:
            if hooks_dir.is_dir() and any(
                entry.is_file() and not entry.name.endswith(".sample") for entry in hooks_dir.iterdir()
            ):
                return False
        except OSError:
            return False
    try:
        p = subprocess.run(
            ["git", *config.GIT_SAFE, "-C", root, "config", "--local", "core.hooksPath", ".githooks"],
            capture_output=True, text=True, timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return p.returncode == 0


def repos(t: dict[str, Any]) -> list[str]:
    """Every repository the thread's cloud session gets: its folder's own first, then the user's extra ones."""
    own = github_url(_git(str(t.get("cwd") or ""), "remote", "get-url", "origin")) if t.get("cwd") else ""
    extra = [github_url(u) or u for u in (t.get("cloudRepos") or [])]
    return list(dict.fromkeys(u for u in [own, *extra] if u))


def has_history(tid: str, t: dict[str, Any]) -> bool:
    """Whether the thread ran before (an earlier cloud session, an answer, a branch of its own). A brand-new thread has none:
    its first message is the whole task, so a handover in front of it would only repeat it and wrongly say it ran on the
    user's PC (22 Dec: a 22,079-character brief went out as 48,353 characters, in two parts)."""
    if t.get("cloudSid") or ownbranches.of(tid):
        return True
    with store.lock:
        return any(m["thread"] == tid and m.get("answer") and not m.get("review") for m in store.state["messages"])


def opening(tid: str, t: dict[str, Any], *, read_only: bool | None = None) -> str:
    """What goes in front of the message of a new cloud session: the handover when the thread ran before, else nothing
    (the thread's folder still gets its hooks)."""
    if has_history(tid, t):
        return handover(tid, t, read_only=read_only)
    from . import agents
    cwd = str(t.get("cwd") or "")
    if cwd and not (agents.read_only(t) if read_only is None else bool(read_only)):
        ensure_hooks(cwd)
    return ""


def handover(tid: str, t: dict[str, Any], *, read_only: bool | None = None) -> str:
    """The first cloud run's start: what the thread is and where it stands (the PC's files are out of its reach)."""
    from . import agents
    is_read_only = agents.read_only(t) if read_only is None else bool(read_only)
    cwd = str(t.get("cwd") or "")
    if cwd and not is_read_only:
        ensure_hooks(cwd)
    # the folder's checked-out branch only when the thread made it: a thread working in a worktree of that folder
    # leaves the folder on some other branch, which must never be named as its own (11 Dec: T118 was told one)
    current = _git(cwd, "branch", "--show-current") if cwd and not is_read_only else ""
    own = [] if is_read_only else sorted(ownbranches.of(tid))
    where = (f"Branch: {current} (check it out; its work so far is pushed there)" if current in own else
             "Branches this thread made (its work so far is pushed there): " + ", ".join(own[:8]) if own else "")
    with store.lock:
        last = next((m for m in reversed(store.state["messages"])
                     if m["thread"] == tid and m.get("answer") and not m.get("review") and not m.get("launchRefused")), None)
    before = (f"Until now it ran in an earlier cloud session ({t.get('cloudUrl') or t.get('cloudSid')}) on another "
              "model; from now on it runs here." if t.get("cloudSid") else
              "Until now it ran on the user's PC; from now on it runs here, in the cloud.")
    title = t.get("title", "")
    task = status.first_task(tid, whole=True) or "(none recorded)"   # whole: the session works from it
    answer = last["answer"] if last else "(no answer yet)"
    if len(answer) > 3000:                        # its end: where it stands; the cut is said, never hidden
        answer = f"(its first {len(answer) - 3000} characters are left out here)\n…" + answer[-3000:]
    heading = f"You continue board thread {tid}: {title}."
    if provider(t) == CODEX:
        marker = fence.new_marker()
        heading = f"You continue board thread {tid}."
        task = fence.block("Original message", task, marker)
        answer = fence.block("Earlier answer", answer, marker)
        if where:
            where = fence.block("Branch information", where, marker)
    closing = (
        "Files on the user's PC (paths like C:\\...) are out of reach here: work from the repositories. "
        "This request is read-only: inspect and report only; do not edit files, commit, push, or open a pull request."
        if is_read_only else
        "Files on the user's PC (paths like C:\\...) are out of reach here: work from the repositories. Commit "
        "and push your work to the branch; one pull request per task. You can't merge it from here: the board merges it for "
        "you when the repository allows it (see the merge rule at the end of this message)."
    )
    parts = [f"{heading} {before} Use the session's configured repositories "
             "and repository access.",
             where,
             "ORIGINAL TASK (the thread's first message):\n" + task,
             "WHERE IT STANDS (its last answer):\n" + answer,
             closing]
    return "\n\n".join(p for p in parts if p)


def default_where() -> str:
    """Where a new work thread runs when its request doesn't say (board-settings.json "default_where"): "cloud" unless the
    setting says "local". The user's call (13 Dec): the PC is overloaded and the lid goes shut, so work goes to the cloud."""
    return "local" if str(config.setting("default_where", "cloud") or "").strip().lower() == "local" else "cloud"


def orch_where() -> str:
    """Where ORCH runs (board-settings.json "orch_where"): "local" unless the setting says "cloud".
    Independent of default_where so ORCH can run locally while work threads run in the cloud, or vice versa."""
    return "cloud" if str(config.setting("orch_where", "local") or "").strip().lower() == "cloud" else "local"


def _inside(path: str, base: pathlib.Path) -> bool:
    a, b = os.path.normcase(os.path.abspath(path)), os.path.normcase(os.path.abspath(str(base)))
    return a == b or a.startswith(b.rstrip("\\/") + os.sep)


def needs_this_pc(cwd: str, engine: str, repo: str = "") -> str:
    """Why a new thread must stay on this PC, or '' when its native subscription cloud can do it: an unsupported
    remote interface, the board's own data, or a folder with no GitHub remote the
    cloud can clone (the cloud session gets only that repository, never the PC's files). repo: the brief names a GitHub
    repository and no folder, so there is no folder to look at; with neither, the thread has only its scratch folder."""
    actual = engine_of({"engine": engine})
    if actual not in (CLAUDE, CODEX, ANTIGRAVITY):
        return f"the board has no subscription cloud runner for {engine}"
    if not cwd and not repo:
        return "it names no folder or repository: it works in its own scratch folder on this PC"
    if cwd and _inside(cwd, config.DATA):
        return "its folder is the board's data on this PC"
    if cwd and not github_url(_git(cwd, "remote", "get-url", "origin")):
        return (f"its folder {pathlib.Path(cwd).name or cwd} is no git repository with a GitHub remote the cloud can "
                "clone")
    if actual == CODEX:
        from .engines import codex_cloud
        return codex_cloud.missing()
    if actual == ANTIGRAVITY:
        from .engines import antigravity_cloud
        return antigravity_cloud.missing()
    return ""


def orch_place(t: dict[str, Any]) -> tuple[bool, str]:
    """Where ORCH runs: (True, '') in the cloud when orch_where is 'cloud' and its engine/repo support it, else (False, why).
    Never hold store.lock while calling this: it may probe git remotes or cloud CLI readiness."""
    if orch_where() != "cloud":
        return False, "the board's setting orch_where is local"
    actual = engine_of(t)
    if actual not in (CLAUDE, CODEX, ANTIGRAVITY):
        return False, f"the board has no subscription cloud runner for {actual}"
    if not repos(t):
        return False, "ORCH's folder has no GitHub remote the cloud can clone"
    if actual == CODEX:
        from .engines import codex_cloud
        why = codex_cloud.missing()
        if why:
            return False, why
    if actual == ANTIGRAVITY:
        from .engines import antigravity_cloud
        why = antigravity_cloud.missing()
        if why:
            return False, why
    return True, ""


def place(asked: Any, cwd: str, engine: str, why: Any = "", repo: str = "") -> tuple[bool, str]:
    """Where a new thread runs: (True, '') in the cloud, else (False, why it stays on this PC). asked: the request's
    "cloud" (None when it doesn't say: then the setting, and the cloud unless the work needs this PC); why: the
    caller's words for a request that says this PC."""
    if asked is not None:
        return (True, "") if asked else (False, " ".join(str(why or "").split())[:200] or "the request asked for this PC")
    if why:
        return False, " ".join(str(why).split())[:200]       # a declared PC dependency overrides the default
    if default_where() == "local":
        return False, "the board's setting default_where is local"
    reason = needs_this_pc(cwd, engine, repo)
    return (False, reason) if reason else (True, "")


def check_options(env: Any = None, skill_list: Any = None, engine: str = CLAUDE) -> str:
    """Why a cloud environment id or a list of skill plugins can't be taken, or ''. None means "not given"."""
    if engine == ANTIGRAVITY:
        if env not in (None, "") and not (isinstance(env, str) and len(env) <= 160 and all(ord(c) >= 32 for c in env)):
            return "env is an Antigravity remote project ID or name"
        return "Antigravity cloud uses its project's skills, not Claude skill plugins" if skill_list not in (None, []) else ""
    if engine == CODEX:
        if env not in (None, "") and not (isinstance(env, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,160}", env)):
            return "env is a saved Codex Cloud environment ID"
        return "Codex cloud uses its environment's skills, not Claude skill plugins" if skill_list not in (None, []) else ""
    if env not in (None, "") and not (isinstance(env, str) and ENV_SHAPE.fullmatch(env)):
        return "env is a cloud environment id like env_01AbC…"
    if skill_list is not None and not (isinstance(skill_list, list) and all(x in SKILLS for x in skill_list)):
        return "skills is a list of skill plugins: " + ", ".join(SKILLS)
    return ""


def set_cloud(tid: str, on: bool, extra: list[str] | None = None, pick: str | None = None,
              while_running: bool = False, env: str | None = None, skill_list: list[str] | None = None,
              source: str = "user") -> str:
    """The user's "run in the cloud" / "run on this PC" for an idle supported thread. '' when done, else why not.
    env: the cloud environment its session is made in ('' back to the default); skill_list: skill plugins it needs
    there ([] none). None leaves either as it is. Under the lock."""
    t = store.state["threads"].get(tid)
    if not t or tid == "ORCH":
        return "unknown thread"
    if t.get("kind") == "probe":
        return "a probe cannot run in the cloud"
    running = tid in store.procs or t.get("run") == "running"
    if any(m["thread"] == tid and m.get("remoteWait") and not m.get("dropped") and not store.message_finished(m)
           for m in store.state["messages"]):
        return "waiting for remote turn"
    already = on and bool(t.get("cloud"))          # in the cloud already: a new model or repository counts from its next run
    if running and not already and not (while_running and on):
        return "it's working; change where it runs when this run has finished"
    if running and not already:
        # an agent moving its thread while it runs (the user asked it to): what this run works on goes to the cloud
        # session again once the run ends (runs.read_run)
        m = next((m for m in store.state["messages"] if m["thread"] == tid and m["state"] == "running"), None)
        if m:
            m["toCloud"] = True
    actual = engine_of(t)
    if on and actual not in (CLAUDE, CODEX, ANTIGRAVITY):
        return needs_this_pc(str(t.get("cwd") or ""), actual)
    if on and actual == CODEX:
        from .engines import codex_cloud
        why = codex_cloud.missing()
        if why:
            return why
    if on and actual == ANTIGRAVITY:
        from .engines import antigravity_cloud
        why = antigravity_cloud.missing()
        if why:
            return why
    if on and not t.get("cloud"):
        from . import grants          # (grants imports modules that import this one)
        yes = [g["title"] for g in grants.describe(t) if g["by"] != "orchestrator"]   # also an approver's yes
        if yes:
            # a cloud session has no command check in front of it (board/engines/cloud.py): it would use the user's yes
            # with nothing between it and the step
            return ("it holds your yes for " + ", ".join(yes[:3]) + ": a cloud session has no command check of the board in "
                    "front of it, so the yes stays here. Let the thread use it up, or move it to the cloud when it holds none")
    if actual == CLAUDE and pick and not spelled(pick):
        return "not a Claude model: " + str(pick)[:40] + " (opus, sonnet, haiku or a claude-… id)"
    if actual in (CODEX, ANTIGRAVITY) and pick and not re.fullmatch(r"[A-Za-z0-9._:/-]{1,120}", pick):
        return "model is a model name of the selected engine"
    bad_option = check_options(env, skill_list, actual)
    if bad_option:
        return bad_option
    if extra is not None:
        bad = [u for u in extra if not github_url(u)]
        if bad:
            return "not a GitHub repository: " + ", ".join(bad[:3])
        t["cloudRepos"] = [github_url(u) for u in extra]
    if on:
        if pick:
            t["cloudNamed"] = True             # somebody's choice, not the board's: it is kept (continuity.keep_named)
        if not pick and not t.get("cloud") and not t.get("cloudPick"):
            # no model named: the one a local run would take by the thread's size (agents.claude_route; small and
            # medium Sonnet, the rest Opus: a session keeps its model, so "Opus plans, Sonnet executes" is Opus here),
            # fixed when it goes to the cloud so its session isn't remade if the routing changes later
            from . import agents          # (agents imports modules that import this one)
            pick = ((spelled(agents.claude_route(tid, t)) or MODEL) if actual == CLAUDE else
                    config.agy_model(t) if actual == ANTIGRAVITY else config.codex_model(t))
        t["cloud"] = True
        t["cloudProvider"] = actual
        t.pop("localWhy", None)
        if pick:
            t["cloudPick"] = spelled(pick) if actual == CLAUDE else pick
        if env is not None:
            t["cloudEnv"] = env
            if not env:
                t.pop("cloudEnv")
        if actual != CLAUDE:
            t.pop("cloudSkills", None)
        elif skill_list is not None:
            t["cloudSkills"] = list(dict.fromkeys(skill_list))
            if not skill_list:
                t.pop("cloudSkills")
    else:
        for k in KEYS:
            t.pop(k, None)                      # back on this PC; turning the cloud on again starts a new session
    store.log_decision({"thread": tid, "decision": "cloud", "on": on, "source": source})
    return ""


def spelled(m: Any) -> str:
    """A model name as the cloud takes it (opus, sonnet, haiku, fable spelled out), or '' when it names no Claude model."""
    m = str(m or "").strip().lower()
    return ALIASES.get(m) or (m if re.fullmatch(r"claude-[a-z0-9.-]{1,60}", m) else "")


def model(t: dict[str, Any]) -> str:
    """The model of the thread's cloud session: the one the user picked for the cloud, else the thread's own, else the
    board's (agents.claude_default)."""
    if provider(t) == CODEX:
        from .engines import codex_cloud
        return codex_cloud.model(t)
    if provider(t) == ANTIGRAVITY:
        from .engines import antigravity_cloud
        return antigravity_cloud.model(t)
    from . import agents
    return spelled(t.get("cloudPick")) or spelled(t.get("model")) or agents.claude_default()


def off_refused(t: dict[str, Any]) -> bool:
    """The account refuses the thread's Claude model: its next session gets the one before it (config.claude_in). A
    session keeps its model, so the thread keeps this one too, as its pick. True when it changed."""
    now = config.claude_in(model(t))
    if now == model(t):
        return False
    t["cloudPick"] = now
    return True


PROVIDERS = (CLAUDE, CODEX, ANTIGRAVITY)


# What a stopped Claude cloud thread's session is told. The CLI has no call that interrupts or archives a cloud session
# (Claude Code 2.1.345: RemoteTrigger offers list, get, create, update, run, list_runs and get_run_log), but a message
# sent while the session works reaches its model at the next step, like a message typed during a turn.
STOP_ORDER = ("BOARD STOP: this thread was stopped. Stop now: start no further tool call, command, commit, push or pull "
              "request, and do not finish the task. Reply with one line, STOPPED, and the state you left.")


def stop_session(tid: str, sid: str, by: str = "user") -> bool:
    """Send the stop into a Claude cloud thread's running session at once (`claude -p ... --cloud <session>`, the route
    every board message to a cloud session takes) and record whether the session took it."""
    said, ok = "", False
    try:
        p = subprocess.run([config.CLAUDE, "-p", STOP_ORDER, "--cloud", sid, "--output-format", "json"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
                           env=config.clean_env(strip_session=True))
        said = (p.stdout + p.stderr)[-300:].strip()
        try:
            ok = bool(json.loads(p.stdout.strip().splitlines()[-1]).get("ok"))
        except (ValueError, IndexError, AttributeError):
            ok = False
    except (OSError, subprocess.SubprocessError) as e:
        said = f"{type(e).__name__}: {e}"[:300]
    store.log_decision({"thread": tid, "decision": "cloud-stop", "source": by, "session": sid, "sent": ok,
                        "message": STOP_ORDER if ok else "the stop did not reach the cloud session: " + said})
    return ok


def provider(t: dict[str, Any]) -> str:
    """The native subscription a remote session belongs to. Older cloud sessions are Claude's."""
    return str(t.get("cloudProvider") or engine_of(t))


def missing(provider_name: str) -> str:
    """Why this subscription cloud provider can't run from this PC, or '' when it can."""
    if provider_name == CODEX:
        from .engines import codex_cloud
        return codex_cloud.missing()
    if provider_name == ANTIGRAVITY:
        from .engines import antigravity_cloud
        return antigravity_cloud.missing()
    if provider_name == CLAUDE:
        from . import agents
        return agents.engine_missing(CLAUDE)
    return f"the board has no subscription cloud runner for {provider_name}"


def available(provider_name: str) -> bool:
    """True when `provider_name` is a supported subscription cloud provider available on this PC."""
    return provider_name in PROVIDERS and not missing(provider_name)


def available_providers() -> frozenset[str]:
    """Probe subscription cloud providers (may run CLI subprocess checks). Call outside store.lock."""
    return frozenset(p for p in PROVIDERS if available(p))


def env_id(t: dict[str, Any]) -> str:
    """The cloud environment of the thread's session: the one its settings name, else the account's default."""
    if provider(t) == CODEX:
        from .engines import codex_cloud
        return codex_cloud.environment(t)
    if provider(t) == ANTIGRAVITY:
        from .engines import antigravity_cloud
        return antigravity_cloud.environment(t)
    env = str(t.get("cloudEnv") or "")
    return env if ENV_SHAPE.fullmatch(env) else ENV_ID


def session(t: dict[str, Any]) -> str:
    """The cloud session the next run goes into, or '' for a new one. A session keeps the model and the environment it
    was made with (a message can't change them), so a thread whose model or environment differs gets a new session."""
    if provider(t) in (CODEX, ANTIGRAVITY):
        same = t.get("cloudModel") == model(t) and str(t.get("cloudSessionEnv") or "") == env_id(t)
        return str(t.get("cloudSid") or "") if same else ""
    from . import agents
    if t.get("cloudEffort") and t["cloudEffort"] != agents.thread_effort(str(t.get("id") or ""), t):
        return ""   # a session keeps the effort it was made with: another effort (a brief's, the size's) is a new one
    if t.get("cloudSkills") and t["cloudSkills"] != t.get("cloudSessionSkills"):
        return ""  # the existing session never passed this plugin opener
    same = (t.get("cloudModel") or LEGACY) == model(t) and (t.get("cloudSessionEnv") or ENV_ID) == env_id(t)
    return str(t.get("cloudSid") or "") if same else ""


def plugin_env(name: str = "core") -> str:
    """Environment variable that pins the local copy of skill plugin `name`."""
    return (SKILL_PLUGINS.get(name) or SKILL_PLUGINS["core"])["env"]


def plugin_dirs(name: str = "core") -> list[pathlib.Path]:
    """Local copies of the skill plugin a cloud environment has preinstalled, the one to trust first: its env override
    (BOARD_CORE_PLUGIN / BOARD_BOARD_PLUGIN) alone when set, else every version Claude Code installed on this PC from
    the plugin's marketplace (core-skillplane / board-skills), newest first (plus the bundled repo plugin for board).
    The environment may hold an older or newer version than this PC's newest, so the check accepts the sentence of any."""
    meta = SKILL_PLUGINS.get(name)
    if not meta:
        return []
    own = os.environ.get(meta["env"], "").strip()
    if own:
        return [pathlib.Path(own).expanduser()]
    base = (pathlib.Path(os.getenv("CLAUDE_CONFIG_DIR") or pathlib.Path.home() / ".claude")
            / "plugins" / "cache" / meta["marketplace"] / name)
    try:
        versions = [p for p in base.iterdir() if (p / "skills").is_dir()]
    except OSError:
        versions = []

    def order(p: pathlib.Path) -> tuple[int, ...]:
        return tuple(int(x) if x.isdigit() else -1 for x in re.split(r"[.-]", p.name))

    out = sorted(versions, key=order, reverse=True)
    if name == "board":
        bundled = config.HERE / "board-skills" / "plugins" / "board"
        if (bundled / "skills").is_dir() and bundled not in out:
            out.append(bundled)
    return out


def first_sentence(skill_md: str) -> str:
    """The first sentence of a SKILL.md's body (after its front matter, headings skipped)."""
    body = re.sub(r"\A---\r?\n.*?\r?\n---\r?\n", "", skill_md, count=1, flags=re.S)
    para = next((b for b in re.split(r"\r?\n\s*\r?\n", body) if b.strip() and not b.lstrip().startswith("#")), "")
    para = " ".join(para.split())
    m = re.match(r"(.+?[.!?])(?:\s|$)", para)
    return m.group(1) if m else para


def skill_check(t: dict[str, Any]) -> dict[str, Any] | None:
    """What cloud_runner.py checks before a skills thread's task goes in: the skill to call and the sentence its reply
    must hold ("expect", from the copy trusted first; "also": the other sentences the local versions have, any of which
    passes). None for a thread that asks for no skills; an empty "expect" when the plugin isn't found here (the runner
    then fails at once: an unchecked session would only follow the SKILL.md files by hand)."""
    requested = [s for s in (t.get("cloudSkills") or []) if s in SKILL_PLUGINS]
    if not requested:
        return None
    plugin = requested[0]
    check_skill = SKILL_PLUGINS[plugin]["check"]
    skill_dir = check_skill.split(":", 1)[1]
    sentences: list[str] = []
    for folder in plugin_dirs(plugin):
        try:
            s = first_sentence((folder / "skills" / skill_dir / "SKILL.md").read_text(encoding="utf-8"))
        except (OSError, UnicodeError):
            continue
        if s and s not in sentences:
            sentences.append(s)
    return {"skill": check_skill, "expect": sentences[0] if sentences else "", "also": sentences[1:]}


# A cloud turn that ends on a background wait (Monitor, a background command) reads to the board as a finished
# answer, and the orchestrator then nudged the thread every minute (11 Dec: T114 and T116, about 40 nudges each
# while CI ran). Every message to a cloud session says so.
WAIT_RULE = ("(board: in this session wait in the foreground, inside this turn: `gh pr checks <n> --watch` or a "
             "sleep loop in one Bash call of up to 10 minutes, repeated. Never end the turn on Monitor or a background "
             "command: the board reads an ended turn as your answer.)")


# A cloud session that runs out (the account's limit) can't hand its conversation or its unpushed files to anyone:
# the board then continues the thread on this PC from the pushed branch (continuity.failover). So every message says
# to push the work in progress at every report: a cut-off session loses at most its last step.
PUSH_RULE = ("(board: at every report, and before any long wait, commit your work in progress and push it to the "
             "thread's branch, even when it isn't finished: if this session is cut off, the work continues from that "
             "branch. Never push to main.)")


# The "no attribution" setting lives only in this PC's local agent settings; a cloud session has none, and its tool
# added Co-Authored-By, Claude-Session and "Generated with" lines to commits and pull request text (22 Dec: six pull
# requests rebuilt by hand). The cloud session takes no such setting from the board (its session context has no
# attribution field), so the rule travels in the payload, for every cloud provider.
ATTRIBUTION_RULE = ("(board: no attribution lines. Never put `Co-Authored-By:`, `Claude-Session:` or "
                    "\"Generated with ...\" lines, or any other generated-by footer, into a commit message or a pull "
                    "request title or body. If your tool adds one by itself, remove it before you push: amend a commit "
                    "that is not pushed yet; on a branch that is already pushed, add a new commit or edit the pull "
                    "request text instead, and never force-push a shared branch.)")


def _target_branch_note(thread: dict[str, Any]) -> str:
    from . import prompts
    cwd = str(thread.get("cwd") or "")
    rule = prompts.pr_target_rule(cwd)
    if rule:
        return f"(board: {rule})"
    return ""


def native_text(tid: str, thread: dict[str, Any], text: str, session_id: str, read_only: bool) -> str:
    """The shared native-provider payload: handover, repository access and all cloud turn and commit rules."""
    if not session_id:
        start = opening(tid, thread, read_only=read_only)
        if start:
            text = start + "\n\nThe user's message:\n" + text
    text += ("\n\nRequired repositories: " + ", ".join(repos(thread)) + ". Use this cloud environment's configured repository "
             "access; clone a missing repository there. Report missing access rather than using credentials from this PC.")
    text += "\n\n" + WAIT_RULE
    if read_only:
        text += "\n\nThis request is read-only: inspect and report only. Do not edit files, commit, push or publish."
    else:
        target_note = _target_branch_note(thread)
        text += ("\n\n" + PUSH_RULE + "\n\n" + ATTRIBUTION_RULE + "\n\n" + WIN_VERIFY_RULE + "\n\n" + MERGE_RULE) + (f"\n\n{target_note}" if target_note else "")
    return text

# A cloud session can't merge (13 Dec: nine pull requests of eight threads were merged by hand from the PC):
# `gh pr merge --admin` needs GraphQL, which the cloud blocks (403), and the REST merge is refused with 405 because the
# ruleset requires an approving review. The board merges from the PC when asked (board/cloudmerge.py).
MERGE_RULE = ("(board: merging. Never merge with `gh pr merge`, the GraphQL API, `PUT /pulls/<n>/merge`, or by posting "
              "`/trunk merge` (including `--direct`) on a PR comment: direct merges fail from the cloud (403, 405) and "
              "`/trunk merge` bypasses the board's merge pipeline on protected branches. Open feature and fix pull requests "
              "against the repository's configured target branch (`staging` when configured, otherwise the default branch). "
              "When your pull request is green and a merge is yours to do (the repository's unprotected target branch, "
              "admin-merge rule or a go-ahead), write the one line "
              "`MERGE REQUEST: <owner/repo>#<n> <full head sha>` in your reply, on a line of its own above your closing "
              "lines, which stay last (the sha from `gh pr view <n> --json headRefOid`, the head the checks went green on). "
              "The board merges it from the PC when the pull request is your own and goes into the repository's target branch, "
              "every check of that head is green and the head contains the current target branch or touches no file it changed "
              "since, and tells you the merge commit in its next message, or why it refused. Then watch that target branch's "
              "run for the merge commit through REST, as that message says, and report its result. Before you push, run only the "
              "tests of the files you changed or created and the tests that cover the files you touched, not the whole suite, "
              "and put the command and its result in the pull request. CI into staging runs only lint, type checks and those "
              "unit tests; the full suite runs only for main.)")

# A Linux cloud session cannot run Windows-only checks (win32/nt, ACLs, restart scripts, board_env, cmd/ps1).
# The board runs a bounded verification helper in a clean detached staging worktree when requested (board/winverify.py).
WIN_VERIFY_RULE = (
    "(board: Windows staging verification. When your branch touches Windows-specific paths or code "
    "(win32/nt, Windows ACLs, restart scripts, scripts/board_env.py, *.cmd/*.ps1, board/local_worktree.py, "
    "board/engines/, *_runner.py) or needs Windows verification before opening/merging a PR, commit and push "
    "your feature branch and write the one line `WINDOWS VERIFY REQUEST: <owner/repo>@<branch> <full head sha>` "
    "(optionally adding `tests=<path1>,<path2>` or `mode=smoke`) above your closing lines. The board runs "
    "targeted Windows tests in a clean detached staging worktree without mutating Main, cleans up the worktree, "
    "and sends back a structured WINDOWS VERIFY RECEIPT (PASS/FAIL).)"
)


def run_config(tid: str, t: dict[str, Any], text: str) -> dict[str, Any]:
    """What cloud_runner.py gets for one run."""
    from . import agents, cloudhelper, cloudoverflow, continuity            # (they import this module)
    target_note = _target_branch_note(t)
    rules = ("This request is read-only: inspect and report only. Do not edit files, commit, push or publish."
             if agents.read_only(t) else f"{PUSH_RULE}\n\n{ATTRIBUTION_RULE}\n\n{WIN_VERIFY_RULE}\n\n{MERGE_RULE}" + (f"\n\n{target_note}" if target_note else ""))
    return {"claude": config.CLAUDE, "name": f"board {tid}: {t.get('title', '')}", "repos": repos(t),
            "model": model(t), "effort": agents.thread_effort(tid, t), "env_id": env_id(t),
            # a brief's ultracode: the session runs at xhigh with the Workflow tool; "ultracode" goes into its
            # session_context only with the setting cloud_ultracode (not documented for cloud sessions yet)
            **({"ultracode": True, "ultracode_context": config.setting("cloud_ultracode", False) is True}
               if agents.thread_ultracode(t) else {}), "text": f"{text}\n\n{WAIT_RULE}\n\n{rules}", "session": session(t),
            "poll": 45, "skills_check": skill_check(t), "launch_file": str(config.DATA / "cloud-launches.json"),
            # the thread's place in the board's launch queue: a run started again for it (a restart) keeps it
            "queue_key": tid,
            # the board's one process for the runs' RemoteTrigger calls (cloudhelper.py); '' when it is turned off
            "helper_file": cloudhelper.ensure(),
            # a session the account's limit makes unreadable ends the run, so continuity can move the thread on
            "end_on_limit": continuity.enabled(),
            # a refusal as busy ends the run at once: the board starts the thread on Codex cloud (board/cloudoverflow.py)
            "overflow": cloudoverflow.allowed(tid, t)}


# The launch file cloud_runner.py spaces session creations with (run_config's launch_file): {"slots": {token: epoch},
# "limited": epoch, "next": epoch}. A run waiting for its slot says so ("board.waiting"); when the board closes such a
# run before its slot came, its slot is freed here, so a retry never queues behind its own dead claim (19 Dec: runs
# closed while waiting for a slot left their slots taken and every retry claimed one more, ~53 min of queue). The same
# lock as the runner's: <file>.lock made exclusively, taken over when older than LAUNCH_STALE_LOCK.
LAUNCH_GAP = float(os.environ.get("BOARD_CLOUD_LAUNCH_GAP") or 0.25)   # cloud_runner.LAUNCH_GAP
LAUNCH_STALE_LOCK = 180          # cloud_runner.STALE_LOCK


def launch_file() -> pathlib.Path:
    return config.DATA / "cloud-launches.json"


def launch_queue_until(path: str | os.PathLike[str] | None = None) -> float:
    """When the next cloud session may be created (epoch seconds; 0 when nothing is queued or the file is unreadable).
    Read without the lock: a glance, never a claim."""
    try:
        state = json.loads(pathlib.Path(path or launch_file()).read_text(encoding="utf-8"))
        return float(state.get("next") or 0) if isinstance(state, dict) else 0.0
    except (OSError, ValueError, TypeError):
        return 0.0


def release_launch(path: str | os.PathLike[str] | None, token: str) -> bool:
    """Free a closed run's claimed launch slot (call without store.lock: it may wait for the file's lock). True when
    the slot was there."""
    if not path or not token:
        return False
    target = pathlib.Path(path)
    if target.resolve().parent != launch_file().resolve().parent:
        return False                                   # only the board's own launch file, whatever a log says
    lock = str(target) + ".lock"
    waited, held = 0.0, False
    while waited <= LAUNCH_STALE_LOCK:
        try:
            os.close(os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            held = True
            break
        except FileExistsError:
            try:
                if time.time() - os.path.getmtime(lock) > LAUNCH_STALE_LOCK:
                    os.remove(lock)
                    continue
            except OSError:
                pass
            time.sleep(0.2)
            waited += 0.2
        except OSError:
            break
    if not held:
        return False
    try:
        try:
            state = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        slots = state.get("slots") if isinstance(state, dict) else None
        if not isinstance(slots, dict) or token not in slots:
            return False
        slots.pop(token)
        limited = float(state.get("limited") or 0)
        state["next"] = max([limited] + [float(at) + LAUNCH_GAP for at in slots.values() if isinstance(at, (int, float))])
        target.write_text(json.dumps(state), encoding="utf-8")
        return True
    finally:
        try:
            os.remove(lock)
        except OSError:
            pass
