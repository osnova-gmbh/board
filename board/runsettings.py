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
import tempfile
import threading
from typing import Any

from . import agents, config, continuity, rounds, selfupdate, store

EFFORTS = list(agents.CLAUDE_EFFORTS)
CLAUDE_MODELS = ["claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5", "claude-fable-5-2", agents.OPUS_PLANS]
ORDER_KINDS = {"work": "work threads", "orch": "the orchestrator", "decider": "the decider",
               "review": "reviews", "probe": "probes"}
_save_lock = threading.Lock()


def _s(key: str, group: str, title: str, about: str, kind: str, default: Any, applies: str = "at once",
       **extra: Any) -> dict[str, Any]:
    return {"key": key, "group": group, "title": title, "about": about, "type": kind, "default": default,
            "applies": applies, **extra}


def catalog() -> list[dict[str, Any]]:
    """Every setting the page shows, in its order. key: the dotted path in board-settings.json ("state:" for the two
    in the state file). type: bool, int, number, choice (options), order (engines in order), model (a free name with
    suggestions), text. applies: at once, from the next run, or after a restart."""
    engines = list(agents.ENGINES)
    g1, g2, g3, g4, g5, g6, g7 = ("engines", "models", "effort and thinking", "review round", "where threads run",
                                  "self-update", "what agents are told, and how fast the orchestrator hears")
    out = [
        _s("agents", g1, "default engine", "which CLI new threads run on, and the board's own runs (decider, reviews)",
           "choice", agents.AGENTS_DEFAULT, options=engines),
        _s("continuity.enabled", g1, "switch engines when an account runs out",
           "on: a thread whose engine hits its usage limit, quota or sign-in moves to the next engine of its order",
           "bool", False),
    ]
    for k, who in ORDER_KINDS.items():
        out.append(_s(f"continuity.order.{k}", g1, f"fallback order: {k}",
                      f"the engines {who} try, first to last, when one runs out", "order", [], options=engines))
    out += [
        _s("continuity.wait_minutes", g1, "wait before switching",
           "minutes: a limit that resets within this long is waited for instead of switching engines", "int",
           continuity.WAIT_MINUTES, min=0, max=24 * 60),
        _s("continuity.return", g1, "after the reset",
           "stay: a moved thread stays on its new engine; return: it goes back (the orchestrator always goes back)",
           "choice", "stay", options=["stay", "return"]),
        _s("continuity.cost_caps_usd.pi.per_thread", g1, "Pi cost cap per thread",
           "US dollars Pi may spend on one thread; over it the thread stops on Pi", "number", None, min=0),
        _s("continuity.cost_caps_usd.pi.per_day", g1, "Pi cost cap per day",
           "US dollars Pi may spend in a day across all threads", "number", None, min=0),

        _s("claude_routing", g2, "pick the model by the work's size",
           "on: Claude work threads run on the model below for their size; off: Opus for every one", "bool", True,
           applies="from the next run"),
    ]
    for size, what in (("small", "small work"), ("medium", "medium work"),
                       ("large", "large work (opusplan: Opus plans, Sonnet executes)"),
                       ("hierarchical", "hierarchical work (a plan of sub-threads)")):
        out.append(_s(f"models.{size}", g2, f"model: {size}", f"the Claude model for {what}", "model",
                      agents.CLAUDE_ROUTES[size], options=CLAUDE_MODELS, applies="from the next run"))
    out += [
        _s("models.orch", g2, "model: orchestrator", "the Claude model the orchestrator runs on", "model",
           agents.CLAUDE_OPUS, options=CLAUDE_MODELS, applies="from the next run"),
        _s("models.decider", g2, "model: decider", "the Claude model the decider runs on (when it runs on Claude)",
           "model", "claude-sonnet-5-5", options=CLAUDE_MODELS, applies="from the next decision"),
        _s("review_tiers.claude.deep.model", g2, "model: reviews", "the Claude model independent reviews run on",
           "model", "opus", options=["opus", "sonnet", *CLAUDE_MODELS[:-1]], applies="from the next review"),
        _s("models.summary", g2, "model: summaries", "the Claude model that writes the short summary of each answer",
           "model", "claude-haiku-5-5", options=CLAUDE_MODELS, applies="from the next summary"),
        _s("review_tiers.codex.deep.model", g2, "model: reviews on Codex",
           "the model reviews on Codex run on; empty: the Codex model below", "model", "",
           options=list(config.codex_catalog() or [config.CODEX_MODEL]), applies="from the next review"),
        _s("review_tiers.pi.deep.model", g2, "model: reviews on Pi",
           "the model reviews on Pi run on, as provider/id; empty: the Pi model below", "model", "",
           options=[config.PI_MODEL], applies="from the next review"),
        _s("codex_model", g2, "model: Codex threads (last resort)", "the model Codex threads use when the one by size is not available",
           "model", config.CODEX_MODEL, options=list(config.codex_catalog() or [config.CODEX_MODEL]),
           applies="from the next run"),
        _s("codex_model_large", g2, "model: Codex, large work", "the Codex model for the orchestrator, reviews and large threads",
           "model", config.CODEX_MODEL_LARGE, options=list(config.codex_catalog() or [config.CODEX_MODEL_LARGE]),
           applies="from the next run"),
        _s("codex_model_small", g2, "model: Codex, small work", "the Codex model for small and medium threads",
           "model", config.CODEX_MODEL_SMALL, options=list(config.codex_catalog() or [config.CODEX_MODEL_SMALL]),
           applies="from the next run"),
        _s("pi_model", g2, "model: Pi threads",
           "the model Pi threads without one of their own use, as provider/id; a thread that has its own keeps it",
           "model", config.PI_MODEL, options=[config.PI_MODEL], applies="from the next run"),
        _s("antigravity_model", g2, "model: Antigravity threads",
           "a slug `agy models` lists, for threads without one of their own; empty: agy's own default",
           "model", "", options=[], applies="from the next run"),

        _s("reader.mode", g2, "text reader (shadow)",
           "shadow: a small model reads each text next to the rules and both are logged (data/readings.jsonl); off: nothing",
           "choice", "off", options=["off", "shadow"]),
        _s("reader.timeout_s", g2, "text reader timeout", "seconds one reading may take", "number", 3.0, min=0, max=60),

        _s("effort.work", g3, "effort: work threads",
           "how hard a work thread thinks when it names no effort of its own (Codex: max is xhigh)", "choice", "high",
           options=EFFORTS, applies="from the next run"),
        _s("effort.orch", g3, "effort: orchestrator", "how hard the orchestrator thinks", "choice", "high",
           options=EFFORTS, applies="from the next run"),
        _s("effort.decider", g3, "effort: decider", "how hard the decider thinks (Claude effort, Codex reasoning, Pi thinking)",
           "choice", "low", options=EFFORTS, applies="from the next decision"),
        _s("review_tiers.claude.deep.effort", g3, "effort: reviews", "how hard an independent review on Claude thinks",
           "choice", "high", options=EFFORTS, applies="from the next review"),
        _s("review_tiers.codex.deep.effort", g3, "effort: reviews on Codex", "how hard a review on Codex reasons (max is xhigh)",
           "choice", "high", options=EFFORTS, applies="from the next review"),
        _s("review_tiers.pi.deep.effort", g3, "effort: reviews on Pi", "how hard a review on Pi thinks (max is xhigh)",
           "choice", "high", options=EFFORTS, applies="from the next review"),
        _s("effort.summary", g3, "effort: summaries", "how hard the summary run thinks", "choice", "low",
           options=EFFORTS, applies="from the next summary"),

        _s("state:rounds.on", g4, "review round", "the orchestrator looks over the threads that need attention and acts",
           "bool", True),
        _s("state:rounds.every_min", g4, "review round interval", "minutes between two review rounds", "int",
           rounds.EVERY_MIN, min=rounds.MIN_EVERY, max=rounds.MAX_EVERY),
        _s("rounds_relist_minutes", g4, "re-list unchanged threads",
           "minutes after which a round lists a thread again that hasn't changed; 0: never (each change is listed once)",
           "int", 0, min=0, max=7 * 24 * 60),

        _s("default_where", g5, "where new threads run",
           "cloud: eligible Claude and Codex chats use their subscriptions; PC work and unsupported remote interfaces stay local",
           "choice", "cloud", options=["cloud", "local"]),
        _s("codex_cloud_env", g5, "Codex cloud environment",
           "saved environment ID; empty: Codex selects the cloud project from the repository", "text", "",
           applies="from the next new cloud session"),
        _s("local_runs_max", g5, "runs at once on this PC",
           "agent runs that may go at once here; more wait for a free slot (0: no cap)", "int", 0, min=0, max=100),
        _s("default_folder", g5, "default folder",
           "where a new thread works when no thread has used a folder yet; empty: the folder above the board", "text", ""),
        _s("codex_dirs", g5, "extra folders for Codex",
           "folders Codex threads may write in besides their own, separated by ;", "list", []),

        _s("events.levels.soon.delay_s", g7, "\"soon\" reaches the orchestrator after",
           "seconds: an engine decision the user must make, but nothing gets worse while it waits", "int", 600,
           min=0, max=24 * 3600),
        _s("events.levels.digest.delay_s", g7, "\"digest\" reaches the orchestrator after",
           "seconds: something for the user's overview only, nothing is blocked on them", "int", 3600,
           min=0, max=24 * 3600),
        _s("ledger", g7, "ledger", "a file with the history of all threads, named to the orchestrator and to agents taking "
           "a thread over; empty: none", "text", "", applies="from the next run"),
        _s("github_owner", g7, "GitHub owner", "the organisation new repositories, forks and packages go under; empty: "
           "agents ask", "text", "", applies="from the next run"),
        _s("protected_setup", g7, "protected machine setup", "machine setup agents must never change, in plain words "
           "(e.g. the Ubuntu setup); empty: none beyond the usual", "text", "", applies="from the next run"),
    ]
    for key, title, about, attr in (
            ("check_min", "look for updates every", "minutes between two looks at origin/main", "CHECK_EVERY"),
            ("settle_min", "let new commits settle", "minutes after main last moved: a burst of merges is one update", "SETTLE"),
            ("gap_min", "least time between updates", "minutes between two updates of the board", "MIN_GAP"),
            ("quiet_min", "wait for you to be idle", "minutes without a click or key on the page before an update", "QUIET")):
        env = os.environ.get(selfupdate.TIMINGS[attr][1])
        out.append(_s(f"self_update.{key}", g6, title, about, "number",
                      round(float(getattr(selfupdate, attr)) / 60, 2), min=0,
                      **({"locked": f"set by {selfupdate.TIMINGS[attr][1]} for this board"} if env else {})))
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
    return {"file": str(config.SETTINGS_FILE), "problem": why, "groups": groups, "engines": list(agents.ENGINES)}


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
