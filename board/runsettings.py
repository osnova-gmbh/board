"""How the board runs, for the page's Settings page: every setting with its current value, what it does in one line,
its default, and when a change takes effect. GET /api/run-settings describes them (describe()); POST /api/run-settings
changes one ({"key": ..., "value": ...}, or "reset": true for the default) and answers with the new description.

The values live in board-settings.json (config.SETTINGS_FILE), the file the board reads fresh for every run and every
decision, so most changes apply at once, without a restart. Two live in the state file, where the page set them before:
the review round's on/off and its interval (board/rounds.py). Who may decide what, the limits and the repository rules
are policies: they stay on the "who decides" page (board/policy.py, policy.json).

A save rewrites board-settings.json with the one value changed and every other key kept (comments, "_about" texts,
settings the page doesn't show). While there is no file yet, it starts from the shipped example, which was in force until
then; a file that is there but can't be read is never written over."""
from __future__ import annotations

import json
import os
import re
import tempfile
import threading
from typing import Any

from . import agents, config, rounds, runs, store

ENGINES = ["codex", "claude", "antigravity", "pi"]
_save_lock = threading.Lock()


def _s(key: str, group: str, title: str, kind: str, default: Any, **extra: Any) -> dict[str, Any]:
    return {"key": key, "group": group, "title": title, "type": kind, "default": default, **extra}


def catalog() -> list[dict[str, Any]]:
    out = [
        _s("agents", "Runs", "Primary engine", "choice", "claude", options=ENGINES),
        _s("default_where", "Runs", "Default run location", "choice", "cloud", options=["cloud", "local"]),
        _s("local_runs_max", "Runs", "Local concurrency cap", "int", config.LOCAL_RUNS_MAX, min=0, max=256),
        _s("antigravity_cloud_project", "Runs", "Antigravity cloud project", "text", "board"),
        _s("self_update.mode", "Runs", "Board self-update", "choice", "manual", options=["off", "manual", "auto"]),
        _s("merge_queue.default", "Runs", "Merge queue", "choice", "direct", options=["direct", "trunk", "auto"]),
        _s("merge_queue.repos", "Runs", "Per-repository merge queue overrides", "mapping", {}),
    ]
    for key, title, default in [
        ("models.small", "Claude · small / normal (Sonnet)", agents.CLAUDE_SONNET),
        ("models.medium", "Claude · medium (Sonnet)", agents.CLAUDE_SONNET),
        ("models.large", "Claude · large (Opus)", agents.CLAUDE_OPUS),
        ("models.hierarchical", "Claude · complex (Opus)", agents.CLAUDE_OPUS),
        ("codex_model_small", "Codex · small / normal (Sol)", "gpt-6.1-sol"),
        ("codex_model_large", "Codex · large / complex (Astra)", "gpt-6.3-astra"),
        ("antigravity_model", "Antigravity / Gemini · default (Neon)", "gemini-4-neon"),
        ("antigravity_model_large", "Antigravity / Gemini · optional large tier", ""),
        ("pi_model", "Pi · default (DeepSeek, both tiers)", config.PI_MODEL),
    ]:
        out.append(_s(key, "Runs", title, "model", default))
    out += [
        _s("review_routing.mode", "Reviews", "Reviewer routing", "choice", "auto", options=["auto", "matrix"]),
        _s("review_routing.matrix", "Reviews", "From → to", "routes", {"codex": "claude", "claude": "antigravity", "antigravity": "codex", "pi": "codex"}),
        _s("vision_order", "Reviews", "Vision critic priority", "order", ["antigravity", "claude", "codex"], options=ENGINES[:-1]),
        _s("continuity.cost_caps_usd.pi.per_thread", "Limits & Safety", "Pi per-thread cap (USD)", "number", 5, min=0),
        _s("continuity.cost_caps_usd.pi.per_day", "Limits & Safety", "Pi per-day cap (USD)", "number", 20, min=0),
    ]
    for level in ("now", "soon", "digest"):
        out.append(_s(f"events.levels.{level}.delay_s", "Decisions", f"{level} notification delay (seconds)", "int", config.DEFAULT_EVENTS["levels"][level]["delay_s"], min=0, max=86400))
    return out


def by_key(key: str) -> dict[str, Any] | None:
    return next((s for s in catalog() if s["key"] == key), None)


def _read() -> tuple[dict[str, Any], str]:
    """board-settings.json as an object, and why it can't be used ('' when it can). Its example while it is missing."""
    src = config.SETTINGS_FILE if config.SETTINGS_FILE.exists() else config._FOLDER / "board-settings.example.json"
    try:
        raw = json.loads(src.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}, ""
    except (OSError, ValueError) as e:
        return {}, f"board-settings.json can't be read ({type(e).__name__}): fix or remove it first"
    if not isinstance(raw, dict):
        return {}, "board-settings.json is not an object: fix or remove it first"
    return raw, ""


def _get(d: Any, path: list[str]) -> Any:
    for p in path:
        if not isinstance(d, dict):
            return None
        d = d.get(p)
    return d


def _state_value(key: str) -> Any:
    with store.lock:
        v = rounds.page_view()
    return v["on"] if key == "state:rounds.on" else v["every_min"]


def current(raw: dict[str, Any], s: dict[str, Any]) -> tuple[Any, bool]:
    """The value in force and whether it is set in the file (False: the default applies)."""
    if s["key"].startswith("state:"):
        v = _state_value(s["key"])
        return v, v != s["default"]
    v = _get(raw, s["key"].split("."))
    if s["key"].startswith("events.levels.") and v is None and isinstance(_get(raw, ["events", "levels"]), dict) \
            and _get(raw, ["events", "levels"]):
        return s["default"], False                   # the file names its own levels without this one
    if v is None or (s["type"] in ("model", "text") and v == "") or (s["type"] == "list" and v == []):
        return s["default"], False
    return v, True


def describe() -> dict[str, Any]:
    raw, why = _read()
    cat = catalog()
    items = []
    for s in cat:
        v, own = current(raw, s)
        items.append({**s, "value": v, "set": own})
    groups: list[dict[str, Any]] = []
    for it in items:
        if not groups or groups[-1]["name"] != it["group"]:
            groups.append({"name": it["group"], "items": []})
        groups[-1]["items"].append(it)
    with store.lock:
        active = runs.local_running()
    return {"file": str(config.SETTINGS_FILE), "problem": why, "groups": groups, "engines": ENGINES,
            "local_running": active}


def check(s: dict[str, Any], v: Any) -> tuple[Any, str]:
    """The value as it is written, or why it can't be."""
    t, title = s["type"], s["title"]
    if t == "bool":
        if not isinstance(v, bool):
            return None, f"{title}: on or off"
        return v, ""
    if t in ("int", "number"):
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            try:
                v = float(str(v).strip())
            except ValueError:
                return None, f"{title}: a number"
        if t == "int":
            if v != int(v):
                return None, f"{title}: a whole number"
            v = int(v)
        if v < s.get("min", 0) or ("max" in s and v > s["max"]):
            return None, f"{title}: from {s.get('min', 0)}" + (f" to {s['max']}" if "max" in s else " up")
        return v, ""
    if t == "choice":
        if v not in s["options"]:
            return None, f"{title}: one of " + ", ".join(map(str, s["options"]))
        return v, ""
    if t in ("mapping", "routes"):
        if not isinstance(v, dict) or len(v) > 100:
            return None, f"{title}: an object with at most 100 entries"
        if t == "routes" and any(k not in ENGINES or x not in ENGINES or k == x for k, x in v.items()):
            return None, "Review routes must name different engines"
        if t == "mapping" and any(not isinstance(k, str) or not re.fullmatch(r"[\w.-]+/[\w.-]+", k) or x not in ("direct", "trunk", "auto") for k, x in v.items()):
            return None, "Use owner/repo and direct, trunk or auto"
        return v, ""
    if t == "order":
        if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
            return None, f"{title}: a list of engines"
        seen: list[str] = []
        for x in v:
            if x not in s["options"]:
                return None, f"{title}: unknown engine {x}"
            if x not in seen:
                seen.append(x)
        return seen, ""
    if t == "model":
        v = " ".join(str(v or "").split())
        if len(v) > 120 or any(c in v for c in "\"'`;|&<>$\\"):
            return None, f"{title}: a model name (letters, digits, - . / :)"
        if v and s["key"].startswith(("models.", "review_tiers.claude")) and not (
                agents.claude_spelled(v) or v in ("opus", "sonnet", "haiku", "fable")):
            return None, f"{title}: a Claude model (opus, sonnet, haiku, opusplan or claude-...)"
        return v, ""
    if t == "text":
        v = " ".join(str(v or "").split())
        if len(v) > 300:
            return None, f"{title}: at most 300 characters"
        return v, ""
    if t == "list":
        items = v if isinstance(v, list) else str(v or "").split(";")
        out = [" ".join(str(x).split()) for x in items if str(x).strip()]
        if len(out) > 20 or any(len(x) > 300 for x in out):
            return None, f"{title}: at most 20 entries of 300 characters"
        return out, ""
    return None, f"{title} can't be changed here"


def _write(raw: dict[str, Any]) -> None:
    path = config.SETTINGS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".board-settings.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(raw, indent=1, ensure_ascii=False) + "\n")
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def save(key: Any, value: Any = None, reset: bool = False) -> str:
    """Change one setting (reset: back to its default). '' or why not."""
    s = by_key(str(key or ""))
    if not s:
        return "no such setting"
    if s.get("locked"):
        return f"{s['title']} is {s['locked']}"
    if s["key"].startswith("state:"):
        v = s["default"] if reset else value
        v, why = check(s, v)
        if why:
            return why
        with store.lock:
            if s["key"] == "state:rounds.on":
                rounds.set_rounds(on=v)
            else:
                rounds.set_rounds(every_min=v)
        store.save_and_push()
        return ""
    if not reset:
        value, why = check(s, value)
        if why:
            return why
    with _save_lock:
        raw, why = _read()                           # without a file of its own yet: the example, in force until now
        if why:
            return why
        path = s["key"].split(".")
        if path[:2] == ["events", "levels"]:
            # a level alone in the file would replace all three (events.event_settings): the levels go in whole,
            # and a reset writes the default back instead of taking the level out
            if not isinstance(raw.get("events"), dict):
                raw["events"] = {}
            if not isinstance(raw["events"].get("levels"), dict) or not raw["events"]["levels"]:
                raw["events"]["levels"] = json.loads(json.dumps(config.DEFAULT_EVENTS["levels"]))
            if reset:
                reset, value = False, s["default"]
        d = raw
        for p in path[:-1]:
            if not isinstance(d.get(p), dict):
                if reset:
                    return ""                        # nothing set there: the default is in force already
                d[p] = {}
            d = d[p]
        if reset:
            d.pop(path[-1], None)
        else:
            d[path[-1]] = value
        _write(raw)
    return ""
