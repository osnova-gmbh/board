"""Declarative capability profiles: which MCP servers, tools and skills an agent run gets (board-owned, board-enforced).

Every thread carries one profile ("capability_profile"). The orchestrator (or the user) picks it when it makes the
thread (POST /api/threads/new) or later for an idle thread (POST /api/threads/profile); the board enforces it at every
launch (engines/claude.py, agents.mcp_config, engines/pi.py, engines/codex.py). With no profile named a thread runs
"minimal": the board's own MCP server only (--strict-mcp-config keeps the user's ambient servers from ~/.claude.json and
.mcp.json out), no web tools and no auto-loaded skills, so an ordinary thread spends no context on tools it never uses.
Local read, edit and shell tools stay on, governed as always by the board's policy and permission hooks.

board-settings.json may extend the built-ins, never loosen the always-blocked tools:
  "mcp_servers": {"<name>": {"command": "...", "args": [...], "env": {...}}}      the board-managed MCP catalog
  "capability_profiles": {"<profile>": {"mcp_servers": [...], "allowed_tools": [...],
                                        "disallowed_tools": [...], "skills": [...]}}
A profile's "mcp_servers" names entries of that catalog; "allowed_tools" lifts a built-in block of that profile (it
never approves a tool: permission cards still decide), "disallowed_tools" adds blocks, "skills" names skills the
profile may load. A catalog entry whose env looks like a raw credential is refused: an MCP definition is passed on
the command line, where other programs can read it (route credentials through a board-managed broker instead)."""
from __future__ import annotations

import copy
import re
from collections.abc import Mapping
from typing import Any

PROFILE_NAMES = ("minimal", "code", "review", "ops", "web", "comms")
DEFAULT_PROFILE = "minimal"
BOARD_SERVER = "board"                                   # the permission bridge: every profile has it
ALWAYS_BLOCKED = ("SendMessage", "ListAgents")           # board agents talk to the user only through the board
WEB_TOOLS = ("WebFetch", "WebSearch")
EDIT_TOOLS = ("Edit", "MultiEdit", "Write", "NotebookEdit")
ORCH = "ORCH"                                            # the board's own orchestrator keeps its launch as it is

BUILTIN_PROFILES: dict[str, dict[str, Any]] = {
    "minimal": {"agent_reads": ["read:own_thread"], "description": "default: local read, edit and shell tools under the board's policy; board MCP only, "
                               "no web tools, no auto-loaded skills",
                "mcp_servers": [], "strict_mcp": True, "disallowed_tools": [*WEB_TOOLS], "skills": [],
                "read_only": False},
    "code": {"agent_reads": ["read:own_thread"], "description": "coding: the full local toolset plus configured coding MCP servers and skills",
             "mcp_servers": [], "strict_mcp": True, "disallowed_tools": [*WEB_TOOLS], "skills": [], "read_only": False},
    "review": {"agent_reads": ["read:own_thread"], "description": "read-only inspection: no edits, no web, no extra MCP servers or skills",
               "mcp_servers": [], "strict_mcp": True, "disallowed_tools": [*EDIT_TOOLS, *WEB_TOOLS], "skills": [],
               "read_only": True},
    "ops": {"agent_reads": ["read:own_thread"], "description": "operations: coding tools plus configured ops MCP servers and skills",
            "mcp_servers": [], "strict_mcp": True, "disallowed_tools": [*WEB_TOOLS], "skills": [], "read_only": False},
    "web": {"agent_reads": ["read:own_thread"], "description": "web research: WebFetch and WebSearch under the board's policy, configured web MCP servers",
            "mcp_servers": [], "strict_mcp": True, "disallowed_tools": [], "skills": [], "read_only": False},
    "comms": {"agent_reads": ["read:own_thread"], "description": "communication through configured board-managed comms MCP servers; no direct file edits",
              "mcp_servers": [], "strict_mcp": True, "disallowed_tools": [*EDIT_TOOLS, *WEB_TOOLS], "skills": [],
              "read_only": False},
}

_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_SECRETISH = re.compile(r"(?i)(token|secret|passw|api[_-]?key|private[_-]?key|credential|auth|bearer|cookie"
                        r"|(?:^|[_-])(?:key|pat|session)(?:$|[_-]))")
_SECRET_FLAG = re.compile(r"(?i)^--?[a-z0-9_-]*(token|secret|passw|api[_-]?key|private[_-]?key|credential|auth|bearer"
                          r"|cookie|(?:^|[_-])(?:key|pat)(?:$|[_-]))[a-z0-9_-]*(=.+)?$")


def normalize_profile(raw: Any) -> str:
    """The profile's name, lower-cased; DEFAULT_PROFILE for None or ''. ValueError for anything else unknown."""
    if raw is None:
        return DEFAULT_PROFILE
    if not isinstance(raw, str):
        raise ValueError("capability_profile is " + ", ".join(PROFILE_NAMES))
    name = raw.strip().lower()
    if not name:
        return DEFAULT_PROFILE
    if name not in PROFILE_NAMES:
        raise ValueError(f"unknown capability_profile {raw!r}: it is " + ", ".join(PROFILE_NAMES))
    return name


def profile_of(t: Mapping[str, Any]) -> str:
    """The thread's profile: its own, else "review" for a review thread, else the default. An unreadable stored
    value falls back the same way (never a wider profile)."""
    try:
        if t.get("capability_profile"):
            return normalize_profile(t.get("capability_profile"))
    except ValueError:
        pass
    return "review" if t.get("kind") == "review" else DEFAULT_PROFILE


def enforced(tid: str, t: Mapping[str, Any] | None) -> bool:
    """Whether the board enforces a profile on this run: every thread's run but the orchestrator's own."""
    return t is not None and str(tid) != ORCH


def _settings(settings: Mapping[str, Any] | None) -> Mapping[str, Any]:
    if settings is not None:
        return settings
    from . import config
    return {"mcp_servers": config.setting("mcp_servers", {}),
            "capability_profiles": config.setting("capability_profiles", {})}


def _names(raw: Any) -> list[str]:
    return [x for x in raw if isinstance(x, str) and _NAME.match(x)] if isinstance(raw, list) else []


def _override(profile_name: str, settings: Mapping[str, Any]) -> Mapping[str, Any]:
    profiles = settings.get("capability_profiles")
    own = profiles.get(profile_name) if isinstance(profiles, Mapping) else None
    return own if isinstance(own, Mapping) else {}


def server_problem(definition: Any) -> str:
    """Why a board-managed MCP catalog entry is refused ('' when it is good)."""
    if not isinstance(definition, Mapping):
        return "an MCP server is an object with command, args and env"
    if not isinstance(definition.get("command"), str) or not definition["command"].strip():
        return "command is needed"
    args = definition.get("args", [])
    if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
        return "args is a list of strings"
    env = definition.get("env", {})
    if not isinstance(env, Mapping) or not all(isinstance(k, str) and isinstance(v, str) for k, v in env.items()):
        return "env maps names to strings"
    from .resources import _looks_like_raw_secret
    leaked = sorted(k for k, v in env.items() if _SECRETISH.search(k) or _looks_like_raw_secret(v))
    if leaked:
        return "env holds what looks like a raw credential (" + ", ".join(leaked) + "): use a board-managed broker"
    # the definition reaches the agent's command line (--mcp-config), where every local user's ps sees it
    if any(_SECRET_FLAG.match(a) or _looks_like_raw_secret(a) for a in args):
        return "args hold what looks like a raw credential: use a board-managed broker"
    return ""


def resolve(profile_name: str, *, settings: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """The profile with the user's overrides applied: {name, description, mcp_servers (board first), strict_mcp,
    disallowed_tools (always-blocked first), skills, read_only}."""
    name = normalize_profile(profile_name)
    base = copy.deepcopy(BUILTIN_PROFILES[name])
    own = _override(name, _settings(settings))
    lifted = set(_names(own.get("allowed_tools"))) - set(ALWAYS_BLOCKED)     # never lifted
    blocked = [*ALWAYS_BLOCKED, *(x for x in base["disallowed_tools"] if x not in lifted), *_names(own.get("disallowed_tools"))]
    servers = [BOARD_SERVER, *base["mcp_servers"], *_names(own.get("mcp_servers"))]
    return {"name": name, "description": base["description"],
            "mcp_servers": list(dict.fromkeys(servers)), "strict_mcp": True,
            "disallowed_tools": list(dict.fromkeys(x for x in blocked if x not in lifted)),
            "allowed_tools": sorted(lifted),
            "skills": list(dict.fromkeys([*base["skills"], *_names(own.get("skills"))])),
            "read_only": bool(base["read_only"])}


def mcp_servers_for(profile_name: str, base_servers: dict[str, Any], *,
                    settings: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """The MCP servers a run of this profile gets: the board's own (from base_servers) and the profile's allowlisted
    entries of the board-managed catalog. A name the catalog lacks, or an entry it refuses, is left out."""
    cfg = _settings(settings)
    catalog = cfg.get("mcp_servers")
    catalog = catalog if isinstance(catalog, Mapping) else {}
    out: dict[str, Any] = {}
    for name in resolve(profile_name, settings=cfg)["mcp_servers"]:
        if name == BOARD_SERVER:
            if BOARD_SERVER in base_servers:
                out[BOARD_SERVER] = base_servers[BOARD_SERVER]
            continue
        definition = catalog.get(name)
        if not isinstance(definition, Mapping) or server_problem(definition):
            continue
        out[name] = {"command": definition["command"], "args": list(definition.get("args") or []),
                     "env": dict(definition.get("env") or {})}
    return out


def disallowed_tools_for(profile_name: str, *, settings: Mapping[str, Any] | None = None) -> list[str]:
    """The tools a run of this profile never gets (--disallowedTools on Claude)."""
    return list(resolve(profile_name, settings=settings)["disallowed_tools"])


def skills_allowed(profile_name: str, refs: list[dict[str, Any]], *,
                   settings: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
    """The skill inputs a run of this profile may load. refs are the skills the message itself links (/name): every
    profile keeps those, except read-only review, which keeps only skills its profile names."""
    prof = resolve(profile_name, settings=settings)
    if not prof["read_only"]:
        return [r for r in refs if isinstance(r, dict)]
    named = set(prof["skills"])
    return [r for r in refs if isinstance(r, dict) and str(r.get("name") or "") in named]


def loads_no_skills(profile_name: str, *, settings: Mapping[str, Any] | None = None) -> bool:
    """The profile names no skills: engines that load skills by themselves (Pi) are told to load none."""
    return not resolve(profile_name, settings=settings)["skills"]


def catalog_view(*, settings: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """GET /api/capabilities: every profile as the board enforces it, and the catalog's server names (never their
    definitions: those may name local paths)."""
    cfg = _settings(settings)
    catalog = cfg.get("mcp_servers")
    catalog = catalog if isinstance(catalog, Mapping) else {}
    servers = {str(k): {"ok": not server_problem(v), **({"refused": server_problem(v)} if server_problem(v) else {})}
               for k, v in catalog.items() if isinstance(k, str) and _NAME.match(k) and k != BOARD_SERVER}
    return {"default": DEFAULT_PROFILE, "names": list(PROFILE_NAMES),
            "profiles": {n: resolve(n, settings=cfg) for n in PROFILE_NAMES}, "mcp_servers": servers}
