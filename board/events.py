"""Events for ORCH: how important each engine decision is (board-settings.json), and the pending events in the state."""
import json
import re
import time
from typing import Any
from . import config, store, textrules

DETAIL_MAX = 6000            # the characters of an event's detail kept (a batch report of up to ~50 threads)
EVENT_WORDS = {"ask-user": "asks you", "pause": "paused", "complete": "complete", "park": "asks you",
               "rest": "rests (a board event, nothing for the user: the board goes on by itself)",
               "handoff": "hands you an open item to do or route (a board event, not for the user)",
               "waits": "waits on something outside the board (a board event, not for the user)",
               "blocked": "can't start", "batch": "batch finished",
               "followups": "research finished: its recommended actions wait to become threads",
               "review-no-verdict": "had independent reviews end without a verdict; the board stopped retrying (a board event, nothing for the user)",
               "pr-recovery": "PR repair needs judgement or exhausted its retries",
               "trunk-ejection": "PR ejected from Trunk Merge Queue (needs rebase/fix or a fresh thread)",
               "disk-pressure": "low disk space on board storage"}


PLUGIN_KIND_RE = re.compile(r"^plugin:[A-Za-z0-9][A-Za-z0-9_.-]{0,63}:[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")
PLUGIN_EVENT_RE = PLUGIN_KIND_RE


def known_kind(kind: str) -> bool:
    """A built-in event word, or a plugin's own plugin:<id>:<kind> (safe characters, bounded length)."""
    return kind in EVENT_WORDS or bool(PLUGIN_KIND_RE.fullmatch(kind))


is_valid_kind = known_kind


def event_settings() -> dict[str, Any]:
    """The events part of board-settings.json (read fresh each time), on top of the built-in defaults."""
    cfg = json.loads(json.dumps(config.DEFAULT_EVENTS))
    try:
        user = json.loads(config.settings_text()).get("events") or {}
    except Exception:
        user = {}
    levels = user.get("levels")
    if isinstance(levels, dict) and levels and all(isinstance(v, dict) for v in levels.values()):
        cfg["levels"] = {str(k).lower(): {"delay_s": max(0, float(v.get("delay_s") or 0)), "meaning": str(v.get("meaning") or "")}
                         for k, v in levels.items()}
    if isinstance(user.get("rules"), list) and user["rules"]:
        cfg["rules"] = [str(r) for r in user["rules"]]
    if isinstance(user.get("defaults"), dict):
        cfg["defaults"].update({k: str(v).lower() for k, v in user["defaults"].items()})
    return cfg


def event_level(kind: str, raw: str | None, source: str = "engine", reason: str = "") -> str:
    """The level the engine chose, if it is a known one; otherwise the default for the decision kind.
    A spend-cap pause is about money, which authority.md always passes to the user: the most urgent level."""
    cfg = event_settings()
    levels = list(cfg["levels"])
    w = (raw or "").strip().strip("*`<>[] ").lower().split()
    lvl = w[0].rstrip(".,:;|") if w else ""
    if lvl in levels:
        return lvl
    if source == "brake" and reason.startswith("budget"):
        return min(levels, key=lambda k: cfg["levels"][k]["delay_s"])
    own = config.DEFAULT_EVENTS["defaults"]
    d = cfg["defaults"].get(kind) or (own.get(kind) if isinstance(own, dict) else None)   # a kind the user's file doesn't name
    return str(d) if d in levels else max(levels, key=lambda k: cfg["levels"][k]["delay_s"])


def event_prompt_lines() -> list[str]:
    """The importance rules for the engine's prompt, filled from board-settings.json."""
    cfg = event_settings()
    return (["EVENT IMPORTANCE (for ask-user, pause and complete: how fast the orchestrator must hear about it;"
             " the user's rules, from board-settings.json, derived from the authority above):"]
            + [f"- {k}: {v['meaning']}" for k, v in cfg["levels"].items()]
            + [f"  rule: {r}" for r in cfg["rules"]])


def events_box() -> dict[str, Any]:
    """Pending events live in the state file, so a board restart doesn't lose them."""
    return store.state.setdefault("orchEvents", {"pending": [], "sent": []})


def resolve_target(tid: str, line: str) -> tuple[str, str]:
    """A probe's event counts under its parent thread (idempotent: a parent is never a probe)."""
    with store.lock:
        t = store.state["threads"].get(tid) or {}
        if t.get("kind") == "probe" and t.get("spawned_by"):
            return t["spawned_by"], f"probe {tid}: {line}"
    return tid, line


def record_event(tid: str, kind: str, line: str, level: str | None = None, now_s: float | None = None,
                 detail: str = "", batch: str = "", *, respect_scope: bool = True) -> bool:
    """An engine decision the orchestrator should hear about. Never about ORCH or Super (config.ORCH_LIKE); only
    ORCH receives them (orch.flush_events), never Super. A probe counts under its parent.
    detail: lines the board gathered for it (a finished batch's report), sent below the event lines.
    When respect_scope is True, threads owned by an active scoped batch orchestrator route to that orchestrator's
    inbox instead of Base ORCH."""
    if not known_kind(kind) or tid in config.ORCH_LIKE:
        return False
    now_s = now_s or time.time()
    level = level or event_level(kind, "")
    tid, line = resolve_target(tid, line)
    if tid in config.ORCH_LIKE:
        return False
    if respect_scope:
        from . import multi_orch
        # a scoped inbox keeps its own copy and mirrors the event into this box, so Base ORCH still hears it
        if multi_orch.route_event_if_scoped(tid, kind, line, level, now_s=now_s, detail=detail, batch=batch) is not None:
            return True
    with store.lock:
        t = store.state["threads"].get(tid) or {}
        box = events_box()
        ev = {"thread": tid, "title": t.get("title", ""), "decision": kind, "line": textrules.short(line, 160), "at": now_s, "level": level}
        if detail:
            ev["detail"] = detail[:DETAIL_MAX]
        if batch:
            ev["batch"] = batch                # a follow-up thread the orchestrator makes for it joins this batch
        same = next((e for e in box["pending"] if e["thread"] == tid and e["decision"] == kind and e["line"] == ev["line"]), None)
        if same:
            same["level"] = min((same.get("level"), level), key=level_delay)   # a repeat can only make it more urgent
        else:
            box["pending"].append(ev)
    store.save_and_push()
    return True


def level_delay(level: str | None) -> float:
    lv = event_settings()["levels"]
    return lv[level]["delay_s"] if level in lv else max(v["delay_s"] for v in lv.values())
