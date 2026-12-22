"""The brief of a new thread (POST /api/threads/new, and the relay that posts to it): a typed object, checked before
anything is made. Required: title, first_message, engine, size, cloud. Optional: model, effort, ultracode, speed, goal,
cwd or repo (or neither: the thread gets its own scratch folder), research, repos, start_when, and the board's
other dispatch fields (FIELDS). An unknown field or a value of the wrong type is refused with an error that names the field.

The page's own new-thread form is no brief: it sends the user's message and the board fills in the rest (web.py).

ultracode and speed are mapped per engine (ENGINE_FEATURES): an engine without the feature runs the thread anyway and
the board writes one decision-log line that it ignored the field (ignored())."""
from typing import Any

from . import engines

SIZES = ("small", "medium", "large", "hierarchical")
EFFORTS = ("low", "medium", "high", "xhigh", "max")
SPEEDS = ("normal", "fast")

# field: (the type it must have, required, the values it may take or None, what the error says it is)
FIELDS: dict[str, tuple[Any, bool, tuple[str, ...] | None, str]] = {
    "title": (str, True, None, "a short title"),
    "first_message": (str, True, None, "the full task"),
    "engine": (str, True, None, "claude, codex, pi or antigravity"),        # which ones run here: agents.pick_engine
    "size": (str, True, SIZES, "the triage size"),
    "cloud": (bool, True, None, "true or false"),
    "model": (str, False, None, "that engine's model"),
    "effort": (str, False, (*EFFORTS, "ultracode"), "the reasoning effort"),
    "ultracode": (bool, False, None, "true or false"),
    "speed": (str, False, SPEEDS, "normal or fast"),
    "goal": (str, False, None, "one sentence: what done looks like"),
    "cwd": (str, False, None, "an existing folder"),
    "research": (bool, False, None, "true or false"),
    "repo": (str, False, None, "a GitHub repository, owner/name, instead of cwd"),
    "repos": (list, False, None, "a list of GitHub repositories"),
    "start_when": ((list, dict), False, None, "a start condition or a list of them"),
    # the board's other dispatch fields (orchestrator prompt): where it runs, batches, follow-ups, Pi's model
    "local_why": (str, False, None, "why it needs this PC"),
    "cloud_model": (str, False, None, "the cloud session's model"),
    "cloud_env": (str, False, None, "a cloud environment id"),
    "skills": (list, False, None, "a list of skill plugins"),
    "pi_model": (str, False, None, "Pi's provider/model"),
    "topic": (str, False, None, "the batch's topic"),
    "follow_up_of": (dict, False, None, "{\"thread\", \"action\"}"),
    "otherwise": (str, False, ("ask", "discard"), "ask or discard"),
    "where": (str, False, None, "where, in plain words"),
    "via": (str, False, None, "how the message came in"),
}
REQUIRED = tuple(k for k, v in FIELDS.items() if v[1])

# What each engine does with a brief's effort, ultracode and speed. effort: how the engine takes it (Claude --effort,
# Codex model_reasoning_effort as agents.codex_effort maps it today); ultracode, speed: whether the engine has it.
# Codex, Antigravity and Pi are left as they run today until the research note on their options lands.
ENGINE_FEATURES: dict[str, dict[str, Any]] = {
    engines.CLAUDE: {"effort": "claude --effort (agents.thread_effort)", "ultracode": True,
                     "speed": True},          # fast: "fastMode" in --settings, local runs only
    engines.CODEX: {"effort": "model_reasoning_effort (agents.codex_effort: max -> xhigh)", "ultracode": False, "speed": False},
    engines.ANTIGRAVITY: {"effort": "agy --effort (engines/antigravity.py EFFORT)", "ultracode": False, "speed": False},
    engines.PI: {"effort": "pi --thinking (engines/pi.py THINKING)", "ultracode": False, "speed": False},
}


def _type_name(kind: Any) -> str:
    names = {str: "a string", bool: "true or false", list: "a list", dict: "an object"}
    return " or ".join(names[k] for k in kind) if isinstance(kind, tuple) else names[kind]


def check(body: Any) -> str:
    """'' when the body is a valid brief, else the error, naming the field."""
    if not isinstance(body, dict):
        return "the brief is a JSON object"
    unknown = sorted(k for k in body if k not in FIELDS)
    if unknown:
        return (f"unknown field{'s' if len(unknown) > 1 else ''} {', '.join(unknown)}: a brief takes "
                + ", ".join(FIELDS))
    missing = [k for k in REQUIRED if body.get(k) is None or body.get(k) == ""]
    if missing:
        return (f"{', '.join(missing)} {'is' if len(missing) == 1 else 'are'} required: every brief gives "
                + ", ".join(REQUIRED) + f" (size is {', '.join(SIZES)})")
    for key, value in body.items():
        kind, _, allowed, what = FIELDS[key]
        if value is None:
            continue
        if not isinstance(value, kind) or (kind is not bool and isinstance(value, bool)):
            return f"{key} must be {_type_name(kind)} ({what})"
        if kind is list and not all(isinstance(x, (str, dict)) for x in value):
            return f"{key} must be {_type_name(kind)} ({what})"
        if allowed and isinstance(value, str) and value.strip().lower() not in allowed:
            return f"{key} is {', '.join(allowed)}"
        if kind is str and key in ("title", "first_message") and not value.strip():
            return f"{key} is required: it can't be empty"
    return ""


def ignored(engine: str, body: dict[str, Any], cloud: bool = False) -> list[str]:
    """The brief's fields the engine has no feature for (ultracode, speed fast): the thread runs without them. A
    Claude cloud session has ultracode (at xhigh) but no fast mode."""
    have = dict(ENGINE_FEATURES.get(engine, {}))
    if cloud:
        have["speed"] = False
    out = []
    if body.get("ultracode") is True or str(body.get("effort") or "").lower() == "ultracode":
        if not have.get("ultracode"):
            out.append("ultracode")
    if str(body.get("speed") or "").lower() == "fast" and not have.get("speed"):
        out.append("speed")
    return out
