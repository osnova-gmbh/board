"""The brief of a new thread (POST /api/threads/new, and the relay that posts to it): a typed object, checked before
anything is made. Required: title, first_message, engine, size, cloud. Optional: model, effort, ultracode, speed, goal,
cwd or repo (or neither: the thread gets its own scratch folder), research, repos, start_when, and the board's
other dispatch fields (FIELDS). An unknown field or a value of the wrong type is refused with an error that names the field.

The page's own new-thread form is no brief: it sends the user's message and the board fills in the rest (web.py).

ultracode and speed are mapped per engine (ENGINE_FEATURES): an engine without the feature runs the thread anyway and
the board writes one decision-log line that it ignored the field (ignored())."""
import re
from typing import Any

from . import capabilities, engines

SIZES = ("tiny", "small", "medium", "large", "hierarchical")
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
    "capability_profile": (str, False, capabilities.PROFILE_NAMES,
                           "agent capability profile (minimal, code, review, ops, web, comms)"),
    "tags": (list, False, None, "project tags (list of short lowercase strings)"),
    "confirm_bundled": (bool, False, None, "true: dispatch a large or multi-deliverable brief as one thread"),
    "parent_orch_conversation_id": (str, False, None, "the orchestrator conversation that makes this thread"),
    "parent_orch_turn_id": (str, False, None, "the turn of that conversation that makes it"),
}
REQUIRED = tuple(k for k, v in FIELDS.items() if v[1])

# What each engine does with a brief's effort, ultracode and speed, locally and in its cloud (docs/relay.md has the
# table). effort: how the engine takes it; ultracode, speed: whether it has the feature there.
ENGINE_FEATURES: dict[str, dict[str, Any]] = {
    engines.CLAUDE: {"effort": "--effort / session_context.effort", "ultracode": "--settings ultracode / xhigh in the cloud",
                     "speed": "--settings fastMode on Opus 5.5 and Fable 5.2, local runs only"},
    engines.CODEX: {"effort": "model_reasoning_effort locally / --effort on Codex Cloud with CLI 0.180.0+",
                    "ultracode": "effort ultra where the model advertises it",
                    "speed": "service_tier: ultrafast where the model advertises it, else priority (local only)"},
    engines.ANTIGRAVITY: {"effort": "agy --effort / ACP thought_level", "ultracode": "", "speed": ""},
    engines.PI: {"effort": "pi --thinking (Pi clamps it)", "ultracode": "", "speed": ""},
}
# Claude models without the xhigh effort ultracode needs (Haiku 4.5 has no effort levels at all)
CLAUDE_NO_XHIGH = re.compile(r"claude-(haiku|sonnet|opus)-[1-4]\b|claude-[1-4]")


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


def plan(engine: str, cloud: bool, body: dict[str, Any], model: str = "") -> tuple[str, dict[str, Any], list[str]]:
    """What the engine makes of the brief's effort, ultracode and speed: (why it is refused, '' when it is not; the
    thread's fields; notes for the decision log and the run's ledger row). Refused: ultracode where the model can't take
    it. Ignored with a note: what the engine (or its cloud) has no control for. model: the one the thread will start on,
    '' when unknown."""
    effort = str(body.get("effort") or "").strip().lower()
    ultracode = body.get("ultracode") is True or effort == "ultracode"
    effort = "" if effort == "ultracode" else effort
    speed = str(body.get("speed") or "").strip().lower()
    fields: dict[str, Any] = {}
    notes: list[str] = []
    where = f"{engine} {'cloud' if cloud else 'local'}"
    if effort:
        fields["effort"], fields["briefEffort"] = effort, True     # (older threads all carry a written "high")
    if ultracode:
        if engine == engines.CLAUDE:
            if CLAUDE_NO_XHIGH.search(model):
                return f"ultracode needs a model with xhigh effort, and {model} has none", {}, []
            fields["ultracode"] = True
            if cloud:
                notes.append("ultracode in a cloud session runs at xhigh (the cloud documents no ultracode)")
        elif engine == engines.CODEX:
            from . import config
            efforts = config.codex_efforts(model) if model else None
            if efforts is not None and "ultra" not in efforts:
                return f"ultracode on Codex runs at effort ultra, and {model} doesn't offer it", {}, []
            fields["ultracode"] = True
            note = "ultracode runs as Codex effort ultra" + (f" (in place of effort {effort})" if effort else "")
            notes.append(note + (" when the cloud client supports --effort" if cloud else ""))
        else:
            notes.append(f"ultracode left out: {where} has no ultracode")
    if speed:
        if speed == "fast" and cloud and engine == engines.CODEX:
            notes.append("speed fast left out: Codex service tier is local only")
        elif speed == "fast" and (cloud or engine in (engines.PI, engines.ANTIGRAVITY)):
            notes.append(f"speed fast left out: {where} has no speed control")
        elif speed == "normal" and engine in (engines.PI, engines.ANTIGRAVITY):
            pass
        else:
            fields["speed"] = speed
    return "", fields, notes
